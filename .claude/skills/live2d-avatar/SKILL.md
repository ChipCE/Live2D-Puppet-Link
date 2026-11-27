---
name: live2d-avatar
description: Control a running Live2D-Puppet-Link avatar over its REST API — make it speak with synthesized audio, play animation scenes, and apply expression profiles. Use when asked to make the avatar talk, react, emote, perform a scene, or report what it is currently doing. Not for editing the project's code or its saved scene/profile definitions.
---

# Live2D avatar control

Drive a running avatar. The backend serves the API and the frontend page from the
same origin; the browser page must be open for anything to be visible.

**Base URL:** `http://localhost:8000` unless the user gives another host.

## Always discover before acting

Scene and profile names are specific to the loaded model. They are not guessable
and not stable across models. Fetch them before the first command of a session:

```bash
curl -s http://localhost:8000/api/scenes    # {"scene1": [{"profile": "happy", "duration": 1000}, ...], ...}
curl -s http://localhost:8000/api/profiles  # {"happy": {...}, "angry": {...}, ...}
```

Use only names that appear in those responses. If the name the user asked for
does not exist, say so and offer the closest available ones — do not substitute
silently, and do not create a new scene or profile to satisfy the request.

## Check there is somebody listening

```bash
curl -s http://localhost:8000/api/status
```

Returns `{"clients": {...}, "active_session_count": N}`. When
`active_session_count` is `0`, no browser page is open: commands return
`"targets": 0`, queue nowhere, and nothing is shown. Tell the user to open
`http://localhost:8000` rather than retrying.

Each client entry carries `model_state` — `current_profile`, `current_scene`,
`queue_size`, `is_looping`, `is_muted` — which is how you answer "what is it
doing right now".

## Make the avatar speak

`POST /api/speak` is the main verb. The backend synthesizes the text on its
configured TTS server, saves the audio, and plays it with a scene. Audio never
passes through you.

```bash
curl -X POST http://localhost:8000/api/speak \
  -H "Content-Type: application/json" \
  -d '{"scene": "scene1", "text": "Hello, I am your avatar."}'
```

| Field | Default | Notes |
| :--- | :--- | :--- |
| `scene` | *required* | Must exist in `GET /api/scenes`. |
| `text` | *required* | Synthesized, and shown as the subtitle. |
| `voice`, `model` | server default | Only set when the user names one. |
| `msg` | `text` | Overrides the subtitle. |
| `subtitle` | `true` | `false` with no `msg` means speak with no subtitle. |
| `loop` | `false` | Loops the animation, not the audio. |
| `interrupt` | `true` | Cuts off whatever is playing. |
| `client_id` | *(all)* | Omit to broadcast to every open page. |

Returns `{"status": "queued", "targets": N, "audio_url": "..."}`.

A `503` means TTS is not configured on that backend. Report it as a setup gap —
`TTS_BASE_URL` is unset — and fall back to `POST /api/playScene` with a `msg`
for a silent, subtitled response. Do not try to synthesize audio yourself.

Other failures: `404` scene not found · `502` TTS server unreachable or erroring
· `504` TTS timed out · `400` a voice is required but none is configured.

## Play a scene without speech

```bash
curl -X POST http://localhost:8000/api/playScene \
  -H "Content-Type: application/json" \
  -d '{"scene": "scene1", "msg": "optional subtitle", "loop": false, "interrupt": true}'
```

Same scene and targeting rules as `/api/speak`. `interrupt` defaults to `true`.

## Queue several scenes

```bash
curl -X POST http://localhost:8000/api/playScenes \
  -H "Content-Type: application/json" \
  -d '{"scenes": ["scene1", "scene2"], "interrupt": false}'
```

Three differences from `/api/playScene` worth knowing:

- `interrupt` defaults to **`false`** here, and applies only to the first scene.
- Unknown scene names are **skipped silently** with a `200`. Compare the
  `queued` array in the response against what you sent, and report anything
  dropped.
- Audio, subtitles and looping are ignored — queued scenes always play silent
  and once.

## Apply an expression profile

```bash
curl -X POST http://localhost:8000/api/applyProfile \
  -H "Content-Type: application/json" \
  -d '{"profile": "happy"}'
```

Holds the expression until something else changes it. Use this for a sustained
mood; use a scene for a timed sequence.

## Rules

- Prefer one `/api/speak` call over separate profile and audio commands. It is
  the path the API is built around.
- `interrupt: true` discards everything queued for the target. Use it for a
  fresh reply; use `false` to add to what is already playing.
- Omitting `client_id` broadcasts. Only target one client when the user is
  running several pages and says which.
- Report `targets: 0` to the user. It is not an error status, but nothing happened.
- Never invent a scene or profile name.

## Out of scope

Do not call these, even when a request seems to invite it. They change saved
project files or are frontend plumbing:

| Endpoint | Why not |
| :--- | :--- |
| `POST`/`DELETE /api/profiles` | Edits the model's saved profiles. The user maintains these in the web UI. |
| `POST`/`DELETE /api/scenes` | Edits the model's saved scenes. Same. |
| `POST /api/upload` | `/api/speak` already handles audio. |
| `POST /api/status` | Mute and sync are the user's own UI settings. |
| `GET /api/queue`, `POST /api/report` | The frontend's polling loop. Calling `/api/queue` consumes a command and the avatar never plays it. |
| `GET /api/proxy`, `GET /api/extrasProxy` | Unrestricted URL fetchers for the extras overlay. |

If the user wants a scene or profile changed, tell them it is done in the web UI
at `http://localhost:8000` — do not do it for them through the API.
