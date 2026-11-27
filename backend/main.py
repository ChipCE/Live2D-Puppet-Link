from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from collections import deque
from typing import Optional, List, Dict, Any
import httpx
import json
import os
import shutil
from fastapi.responses import StreamingResponse
from fastapi import File, UploadFile, Query
import uuid
import time
import base64
import re
import asyncio
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Sweep stale generated audio once at startup, then periodically.
    cleanup_uploads()
    task = asyncio.create_task(upload_cleanup_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)

# CORS configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# In-memory stores
# In-memory stores
class ClientSession:
    def __init__(self):
        self.queue = deque()
        self.state = {
            "current_profile": None,
            "current_scene": None,
            "queue_size": 0,
            "is_looping": False,
            "last_report_ts": 0,
            "is_muted": False,
            "is_sync_enabled": True
        }
        self.last_seen = time.time()

sessions: Dict[str, ClientSession] = {}

def get_or_create_session(client_id: str) -> ClientSession:
    if client_id not in sessions:
        sessions[client_id] = ClientSession()
    sessions[client_id].last_seen = time.time()
    return sessions[client_id]

# Cleanup stale sessions (optional, can be called periodically)
def cleanup_sessions(timeout_seconds=300):
    now = time.time()
    to_remove = [cid for cid, sess in sessions.items() if now - sess.last_seen > timeout_seconds]
    for cid in to_remove:
        del sessions[cid]

# Ensure uploads directory exists
UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

AUDIO_FORMAT_ALLOWLIST = {"mp3", "wav", "ogg"}

# Retention for server-generated audio. 0 disables the sweep entirely.
UPLOAD_RETENTION_HOURS = float(os.environ.get("UPLOAD_RETENTION_HOURS", "24"))
UPLOAD_CLEANUP_INTERVAL = float(os.environ.get("UPLOAD_CLEANUP_INTERVAL", "3600"))

# Matches only filenames this server generates ({uuid4().hex}.{ext}), so files
# placed in uploads/ by hand (test.mp3, fixtures) are never swept.
GENERATED_UPLOAD_RE = re.compile(r"^[0-9a-f]{32}\.[A-Za-z0-9]+$")


def cleanup_uploads() -> int:
    """Delete generated audio files older than UPLOAD_RETENTION_HOURS. Returns the count removed."""
    if UPLOAD_RETENTION_HOURS <= 0:
        return 0

    cutoff = time.time() - UPLOAD_RETENTION_HOURS * 3600
    removed = 0

    try:
        names = os.listdir(UPLOAD_DIR)
    except OSError:
        return 0

    for name in names:
        if not GENERATED_UPLOAD_RE.match(name):
            continue
        path = os.path.join(UPLOAD_DIR, name)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed += 1
        except OSError:
            # File vanished or is locked; it will be retried on the next sweep.
            continue

    return removed


async def upload_cleanup_loop():
    while True:
        await asyncio.sleep(UPLOAD_CLEANUP_INTERVAL)
        cleanup_uploads()

# TTS relay configuration (backend-only; never put these in frontend/settings.json,
# which is served to the browser as a static file).
TTS_BASE_URL = os.environ.get("TTS_BASE_URL", "").rstrip("/")
TTS_API_STYLE = os.environ.get("TTS_API_STYLE", "openai").lower()
TTS_API_KEY = os.environ.get("TTS_API_KEY", "")
TTS_VOICE = os.environ.get("TTS_VOICE", "")
TTS_MODEL = os.environ.get("TTS_MODEL", "")
TTS_FORMAT = os.environ.get("TTS_FORMAT", "mp3").lower()
TTS_TIMEOUT = float(os.environ.get("TTS_TIMEOUT", "60"))


def load_scenes() -> Dict[str, Any]:
    """Load the scene definitions referenced by frontend/settings.json."""
    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    scenes_rel = settings.get("scenes_path", "scenes.json")
    scenes_path = os.path.join(os.path.dirname(__file__), "..", "frontend", scenes_rel)

    try:
        with open(scenes_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read scenes.json: {e}")

# Models
class Command(BaseModel):
    payload: Dict[str, Any] # Flexible payload
    interrupt: bool = False # If true, clear queue and stop current action

class StatusReport(BaseModel):
    client_id: str
    current_profile: Optional[str] = None
    current_scene: Optional[str] = None
    queue_size: int = 0
    is_looping: bool = False


# Endpoints

@app.get("/api/proxy")
async def proxy_audio(url: str):
    """Proxy remote audio files to bypass CORS."""
    async def stream_audio():
        async with httpx.AsyncClient() as client:
            try:
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        raise HTTPException(status_code=response.status_code, detail="Remote audio fetch failed")
                    async for chunk in response.aiter_bytes():
                        yield chunk
            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))

    media_type = "audio/mpeg"
    if url.lower().endswith(".wav"):
        media_type = "audio/wav"
    elif url.lower().endswith(".ogg"):
        media_type = "audio/ogg"

    return StreamingResponse(stream_audio(), media_type=media_type)

@app.get("/api/extrasProxy")
async def proxy_extras(url: str):
    """Proxy general GET requests to bypass CORS for extras."""
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(url)
            # Try to return JSON if it's JSON, otherwise return text
            try:
                return response.json()
            except ValueError:
                return {"_text": response.text, "_status": response.status_code}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/status")
async def get_status():
    # Return status of all active clients
    clients_data = {}
    for cid, sess in sessions.items():
        clients_data[cid] = {
            "queue_length": len(sess.queue),
            "model_state": sess.state,
            "last_seen_seconds_ago": int(time.time() - sess.last_seen)
        }
    return {
        "clients": clients_data,
        "active_session_count": len(sessions)
    }

class StatusUpdate(BaseModel):
    client_id: Optional[str] = None
    is_muted: Optional[bool] = None
    is_sync_enabled: Optional[bool] = None

@app.post("/api/status")
async def update_status(update: StatusUpdate):
    target_sessions = []
    if update.client_id:
        if update.client_id in sessions:
            target_sessions.append(sessions[update.client_id])
    else:
        target_sessions = list(sessions.values())
    
    for sess in target_sessions:
        if update.is_muted is not None:
            sess.state["is_muted"] = update.is_muted
        if update.is_sync_enabled is not None:
            sess.state["is_sync_enabled"] = update.is_sync_enabled
        
    return {
        "status": "updated",
        "targets": len(target_sessions)
    }

class CommandInput(BaseModel):
    profile: Optional[str] = None
    client_id: Optional[str] = None # Optional: if None, broadcast to all

@app.post("/api/applyProfile")
async def apply_profile(command_input: CommandInput):
    """Add a command to the queue."""
    
    # Construct internal command
    internal_command = Command(
        payload={
            "profile": command_input.profile
        },
        interrupt=False
    )
    
    target_sessions = []
    if command_input.client_id:
        # Target specific client
        if command_input.client_id in sessions:
            target_sessions.append(sessions[command_input.client_id])
    else:
        # Broadcast to all
        target_sessions = list(sessions.values())
    
    for sess in target_sessions:
        sess.queue.append(internal_command)
        
    return {"status": "queued", "targets": len(target_sessions)}

@app.get("/api/queue")
async def get_next_command(client_id: str = Query(..., description="Unique Client ID")):
    session = get_or_create_session(client_id)
    if session.queue:
        return session.queue.popleft()
    return None

@app.post("/api/upload")
async def upload_audio(file: UploadFile = File(...)):
    """Upload an audio file and return its URL."""
    ext = os.path.splitext(file.filename)[1]
    unique_filename = f"{uuid.uuid4().hex}{ext}"
    file_path = os.path.join(UPLOAD_DIR, unique_filename)
    with open(file_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)
    
    return {
        "status": "uploaded",
        "filename": unique_filename,
        "url": f"/api/uploads/{unique_filename}"
    }

@app.post("/api/report")
async def report_status(report: StatusReport):
    session = get_or_create_session(report.client_id)
    session.state["current_profile"] = report.current_profile
    session.state["current_scene"] = report.current_scene
    session.state["queue_size"] = report.queue_size
    session.state["is_looping"] = report.is_looping
    return {"status": "ok"}

# --- Play API ---
# --- Play API ---
class PlayRequest(BaseModel):
    scene: str
    loop: Optional[bool] = False
    audio_url: Optional[str] = None
    audio_base64: Optional[str] = None
    audio_format: Optional[str] = None
    msg: Optional[str] = None
    interrupt: Optional[bool] = True
    client_id: Optional[str] = None # Optional: if None, broadcast

@app.post("/api/playScene")
async def play_scene(request: PlayRequest):
    """Play a pre-defined scene."""
    
    # Process audio_base64 if provided
    if request.audio_base64:
        fmt = request.audio_format.lower() if request.audio_format else "mp3"
        if fmt not in AUDIO_FORMAT_ALLOWLIST:
            raise HTTPException(status_code=400, detail="Invalid audio_format. Allowed: mp3, wav, ogg")
        
        try:
            audio_bytes = base64.b64decode(request.audio_base64)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid audio_base64 encoding")
            
        unique_filename = f"{uuid.uuid4().hex}.{fmt}"
        file_path = os.path.join(UPLOAD_DIR, unique_filename)
        
        try:
            with open(file_path, "wb") as f:
                f.write(audio_bytes)
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to save decoded audio file: {e}")
            
        # Override audio_url with the saved file URL
        request.audio_url = f"/api/uploads/{unique_filename}"

    # Determine targets
    target_sessions = []
    if request.client_id:
        if request.client_id in sessions:
            target_sessions.append(sessions[request.client_id])
    else:
        target_sessions = list(sessions.values())

    # Handle interrupt
    if request.interrupt:
        for sess in target_sessions:
            sess.queue.clear()

    # Validate scene exists
    scenes = load_scenes()

    if request.scene not in scenes:
         raise HTTPException(status_code=404, detail=f"Scene '{request.scene}' not found")

    # Construct the command
    command = Command(
        payload={
            "scene": request.scene,
            "loop": request.loop,
            "audio_url": request.audio_url,
            "msg": request.msg
        },
        interrupt=request.interrupt # Pass the interrupt flag to the frontend
    )
    
    for sess in target_sessions:
        sess.queue.append(command)
        
    return {"status": "queued", "targets": len(target_sessions)}

# --- TTS Relay ---
class SpeakRequest(BaseModel):
    scene: str
    text: str
    voice: Optional[str] = None
    model: Optional[str] = None
    loop: Optional[bool] = False
    msg: Optional[str] = None
    subtitle: Optional[bool] = True
    interrupt: Optional[bool] = True
    client_id: Optional[str] = None # Optional: if None, broadcast


async def synthesize_speech(text: str, voice: Optional[str], model: Optional[str]) -> str:
    """Relay text to the configured TTS server and save the audio to UPLOAD_DIR.

    Supports both the OpenAI style (POST /v1/audio/speech) and the ElevenLabs
    style (POST /v1/text-to-speech/{voice_id}). Returns the local audio URL.
    """
    if not TTS_BASE_URL:
        raise HTTPException(
            status_code=503,
            detail="TTS is not configured. Set the TTS_BASE_URL environment variable."
        )

    if TTS_FORMAT not in AUDIO_FORMAT_ALLOWLIST:
        raise HTTPException(
            status_code=500,
            detail=f"Invalid TTS_FORMAT '{TTS_FORMAT}'. Allowed: mp3, wav, ogg"
        )

    voice = voice or TTS_VOICE
    model = model or TTS_MODEL

    if TTS_API_STYLE == "elevenlabs":
        if not voice:
            raise HTTPException(
                status_code=400,
                detail="A voice is required for the ElevenLabs style. Pass 'voice' or set TTS_VOICE."
            )
        url = f"{TTS_BASE_URL}/v1/text-to-speech/{voice}"
        headers = {"Accept": f"audio/{'mpeg' if TTS_FORMAT == 'mp3' else TTS_FORMAT}"}
        if TTS_API_KEY:
            headers["xi-api-key"] = TTS_API_KEY
        payload: Dict[str, Any] = {"text": text}
        if model:
            payload["model_id"] = model
    elif TTS_API_STYLE == "openai":
        url = f"{TTS_BASE_URL}/v1/audio/speech"
        headers = {}
        if TTS_API_KEY:
            headers["Authorization"] = f"Bearer {TTS_API_KEY}"
        payload = {"input": text, "response_format": TTS_FORMAT}
        if voice:
            payload["voice"] = voice
        if model:
            payload["model"] = model
    else:
        raise HTTPException(
            status_code=500,
            detail=f"Invalid TTS_API_STYLE '{TTS_API_STYLE}'. Allowed: openai, elevenlabs"
        )

    try:
        async with httpx.AsyncClient(timeout=TTS_TIMEOUT) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail=f"TTS server timed out after {TTS_TIMEOUT}s")
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Failed to reach TTS server: {e}")

    if response.status_code != 200:
        detail = response.text[:500]
        raise HTTPException(
            status_code=502,
            detail=f"TTS server returned {response.status_code}: {detail}"
        )

    if not response.content:
        raise HTTPException(status_code=502, detail="TTS server returned an empty response")

    unique_filename = f"{uuid.uuid4().hex}.{TTS_FORMAT}"
    file_path = os.path.join(UPLOAD_DIR, unique_filename)
    try:
        with open(file_path, "wb") as f:
            f.write(response.content)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save synthesized audio: {e}")

    return f"/api/uploads/{unique_filename}"


@app.post("/api/speak")
async def speak(request: SpeakRequest):
    """Synthesize text via the configured TTS server, then play it with a scene."""

    # Validate the scene before synthesizing so a bad name does not leave an orphan file.
    scenes = load_scenes()
    if request.scene not in scenes:
        raise HTTPException(status_code=404, detail=f"Scene '{request.scene}' not found")

    audio_url = await synthesize_speech(request.text, request.voice, request.model)

    msg = request.msg if request.msg is not None else (request.text if request.subtitle else None)

    result = await play_scene(PlayRequest(
        scene=request.scene,
        loop=request.loop,
        audio_url=audio_url,
        msg=msg,
        interrupt=request.interrupt,
        client_id=request.client_id
    ))

    return {**result, "audio_url": audio_url}

class PlayScenesRequest(BaseModel):
    scenes: List[str]
    interrupt: Optional[bool] = False
    client_id: Optional[str] = None

@app.post("/api/playScenes")
async def play_scenes(request: PlayScenesRequest):
    """Queue multiple scenes."""

    # Determine targets
    target_sessions = []
    if request.client_id:
        if request.client_id in sessions:
            target_sessions.append(sessions[request.client_id])
    else:
        target_sessions = list(sessions.values())

    # Handle interrupt
    if request.interrupt:
        for sess in target_sessions:
            sess.queue.clear()
    
    available_scenes = load_scenes()

    queued_scenes = []
    first_command = True
    
    for scene_name in request.scenes:
        if scene_name in available_scenes:
            # Check if this command should trigger an interrupt
            should_interrupt = False
            if first_command and request.interrupt:
                should_interrupt = True

            # Construct the command
            command = Command(
                payload={
                    "scene": scene_name,
                    "loop": False, # Explicitly false as per requirement
                    "audio_url": None,
                    "msg": None
                },
                interrupt=should_interrupt
            )
            
            for sess in target_sessions:
                sess.queue.append(command)
            
            queued_scenes.append(scene_name)
            first_command = False
            
    return {
        "status": "ok", 
        "queued": queued_scenes,
        "targets": len(target_sessions)
    }

# --- Save Profile ---
class ProfileSave(BaseModel):
    name: str
    scopes: List[str] = []
    parameters: Dict[str, Any] = {}

@app.get("/api/profiles")
async def list_profiles():
    """Return all profiles from profiles.json."""
    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    profiles_rel = settings.get("profiles_path", "profiles.json")
    profiles_path = os.path.join(os.path.dirname(__file__), "..", "frontend", profiles_rel)

    try:
        with open(profiles_path, "r", encoding="utf-8") as f:
            profiles = json.load(f)
    except FileNotFoundError:
        profiles = {}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read profiles.json: {e}")

    return profiles

@app.post("/api/profiles")
async def save_profile(profile: ProfileSave):
    """Save or update a profile in profiles.json."""
    import re
    if re.search(r'[\s\u3000"\'`/\\<>|:*?]', profile.name):
        raise HTTPException(status_code=400, detail="Profile name contains invalid characters")
    # Read profiles_path from settings.json
    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    profiles_rel = settings.get("profiles_path", "profiles.json")
    profiles_path = os.path.join(os.path.dirname(__file__), "..", "frontend", profiles_rel)

    # Load existing profiles
    try:
        with open(profiles_path, "r", encoding="utf-8") as f:
            profiles = json.load(f)
    except FileNotFoundError:
        profiles = {}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read profiles.json: {e}")

    # Upsert the profile
    profiles[profile.name] = {
        "scopes": profile.scopes,
        "parameters": profile.parameters
    }

    # Write back
    try:
        with open(profiles_path, "w", encoding="utf-8") as f:
            json.dump(profiles, f, indent=4, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write profiles.json: {e}")

    return {"status": "ok", "name": profile.name}

@app.delete("/api/profiles")
async def delete_profile(name: str):
    """Delete a profile from profiles.json."""
    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    profiles_rel = settings.get("profiles_path", "profiles.json")
    profiles_path = os.path.join(os.path.dirname(__file__), "..", "frontend", profiles_rel)

    try:
        with open(profiles_path, "r", encoding="utf-8") as f:
            profiles = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read profiles.json: {e}")

    if name not in profiles:
        raise HTTPException(status_code=404, detail=f"Profile '{name}' not found")

    del profiles[name]

    try:
        with open(profiles_path, "w", encoding="utf-8") as f:
            json.dump(profiles, f, indent=4, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write profiles.json: {e}")

    return {"status": "ok", "name": name}

# --- Save Scene ---
class SceneStep(BaseModel):
    profile: str
    duration: int

class SceneSave(BaseModel):
    name: str
    steps: List[SceneStep]

@app.post("/api/scenes")
async def save_scene(scene: SceneSave):
    """Save or update a scene in scenes.json."""
    import re
    if re.search(r'[\s\u3000"\'`/\\<>|:*?]', scene.name):
        raise HTTPException(status_code=400, detail="Scene name contains invalid characters")

    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    scenes_rel = settings.get("scenes_path", "scenes.json")
    scenes_path = os.path.join(os.path.dirname(__file__), "..", "frontend", scenes_rel)

    try:
        with open(scenes_path, "r", encoding="utf-8") as f:
            scenes_data = json.load(f)
    except FileNotFoundError:
        scenes_data = {}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read scenes.json: {e}")

    scenes_data[scene.name] = [{"profile": s.profile, "duration": s.duration} for s in scene.steps]

    try:
        with open(scenes_path, "w", encoding="utf-8") as f:
            json.dump(scenes_data, f, indent=4, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write scenes.json: {e}")

    return {"status": "ok", "name": scene.name}

# --- Delete Scene ---
@app.delete("/api/scenes")
async def delete_scene(name: str):
    """Delete a scene from scenes.json."""
    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    scenes_rel = settings.get("scenes_path", "scenes.json")
    scenes_path = os.path.join(os.path.dirname(__file__), "..", "frontend", scenes_rel)

    try:
        with open(scenes_path, "r", encoding="utf-8") as f:
            scenes = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read scenes.json: {e}")

    if name not in scenes:
        raise HTTPException(status_code=404, detail=f"Scene '{name}' not found")

    del scenes[name]

    try:
        with open(scenes_path, "w", encoding="utf-8") as f:
            json.dump(scenes, f, indent=4, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write scenes.json: {e}")

    return {"status": "ok", "name": name}

@app.get("/api/scenes")
async def list_scenes():
    """Return all scenes from scenes.json."""
    settings_path = os.path.join(os.path.dirname(__file__), "..", "frontend", "settings.json")
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            settings = json.load(f)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read settings.json: {e}")

    scenes_rel = settings.get("scenes_path", "scenes.json")
    scenes_path = os.path.join(os.path.dirname(__file__), "..", "frontend", scenes_rel)

    try:
        with open(scenes_path, "r", encoding="utf-8") as f:
            scenes = json.load(f)
    except FileNotFoundError:
        scenes = {}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read scenes.json: {e}")

    return scenes

# Serve Static Files
app.mount("/api/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")
app.mount("/", StaticFiles(directory="../frontend", html=True), name="frontend")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
