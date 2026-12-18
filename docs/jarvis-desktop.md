# J.A.R.V.I.S. desktop build: architecture audit and upgrade plan

This is the local Windows build of OpenJarvis (branch `jarvis-hud`). It is voice-controlled and local-first, with a reactor interface. This page records the audit, what changed, and what is still left to do.

## 1. Existing feature inventory (before this upgrade)

| Area | Implementation |
|---|---|
| Backend | FastAPI server (`openjarvis serve`, port 8000), agent `simple` |
| LLM | Ollama `qwen3.5:4b` (chat, tools, vision), `think:false`, `num_ctx` 16384, keep-alive -1 |
| Coding | `pc_control/coding_agent.py`: Groq free API (`openai/gpt-oss-120b`), sandboxed tool loop |
| Speech-to-text | faster-whisper `small` on CUDA (`speech/faster_whisper.py`) |
| Text-to-speech | ElevenLabs "Daniel" (`speech/elevenlabs_tts.py`) |
| UI | Vite + React reactor view (`frontend/src/components/Chat/*`), port 5173 |
| PC control | `pc_control/`: apps, windows, Chrome tabs, media keys, keys and typing, screen and webcam vision |
| Safety | Risky actions are parked and need a spoken "yes" (checked in code, not by the model); audit log in `~/.openjarvis/actions.log` |
| Memory | Background fact extractor writes to `~/.openjarvis/memory_facts.jsonl` |
| Power | `/v1/system/shutdown` runs `Stop-Jarvis.ps1` |

## 2. Bugs found

1. **The wake word ran in the browser and ran Whisper on every utterance.** The page recorded with `getUserMedia`, sent each utterance to Whisper, and matched "Jarvis" in the text. Three things followed from that:
   - It only worked while the tab was alive and unthrottled.
   - The browser's echo, noise and gain processing sometimes garbled speech; one log shows "Time let the charge be the model a worker letter".
   - It used a lot of GPU when people were talking nearby.
2. **The wake model can't do "Jarvis" on its own** (measured). The free openWakeWord `hey_jarvis` model scores "Hey Jarvis" at 1.00. A lone "Jarvis" scores 0.01–0.04 for several voices, and "Hey Travis" scores 0.90. It can't be the only gate.
3. **Whisper's "Jarvis" hotword makes it hallucinate the name** in noise or similar words. Using the hint for wake *checks* produced false wakes.
4. **Raw laptop-mic capture is very quiet.** The Intel Smart Sound array delivers speech at about 0.005–0.008 RMS without the browser's automatic gain, which is under a fixed 0.012 speech gate.
5. **ElevenLabs' free quota (10,000 credits a month) runs out**, and when it does every TTS request fails, so Jarvis goes silent.
6. **The action model had no file, mouse, system or memory tools**, so it could only describe the screen, not act on it.

## 3. What changed

### Wake word (Priority 1): `src/openjarvis/wake/`, `server/wake_routes.py`

- **The server owns the microphone** (`sounddevice`, 16 kHz mono, 80 ms frames).
  - It works with the Jarvis tab in the background.
  - It only acts while a Jarvis page is connected, because otherwise there would be nowhere to send the command, and it's better for privacy.
- **Two-stage detection.**
  - **Stage 1** runs on every frame and costs almost nothing. An energy gate based on the room's noise floor notices the *start* of each utterance, and the openWakeWord model scores every frame. Either one opens a check window.
  - **Stage 2** runs once per utterance on the GPU. Whisper reads the first ~1.6 s *without* the "Jarvis" hint, and we accept only if one of the first four words is "Jarvis" or a close mishearing of it ("Garvis", "Charvis", "jar vis"). "Travis", "service" and "harvest" are rejected.
  - Whisper never runs on silence or mid-sentence. While Jarvis is speaking, only a very confident model score (0.9 or higher) can trigger a check.
- After a wake, the command is recorded until 1.1 s of silence, normalised in volume, transcribed (with the hint), and the leading "Jarvis" is stripped off. "Jarvis" on its own leads to "awake", which waits for the command.
- **Recovery.** Any audio error is logged, the state goes to `error`, and the stream reopens with exponential back-off. The thread never dies.
- **Repeat activations are prevented** by a 2 s cooldown, a 0.8 s gap between checks, and pausing detection while a command is captured or transcribed.
- **States:** `listening → awake → transcribing → listening`, plus `error` and `off`. They are streamed over SSE to the reactor (core colour, a "Wake word armed" dot, and a waveform).
- **Interruption.** Saying "Jarvis" while Jarvis is talking stops the reply.
- **Hands-free follow-ups** use `POST /v1/wake/listen`, so the browser mic isn't needed.
- **Configuration** (environment variables, set from the "Wake word" toggle):
  - `JARVIS_WAKE=0` disables it.
  - `JARVIS_WAKE_THRESHOLD` sets the model's immediate-check level (default 0.8).
  - `JARVIS_MIC` picks the input device.
- **Porcupine was evaluated.** Its built-in "jarvis" keyword is accurate, but it needs a Picovoice account and AccessKey. The detector interface (`WakeDetector.scorer`) lets a Porcupine scorer drop in later if you create one.

### TTS fallback: `speech/edge_fallback.py`

- When ElevenLabs fails (for example, quota exceeded), `/v1/speech/synthesize` falls back to Microsoft's neural `en-GB-RyanNeural` voice through `edge-tts`. It needs no key and downloads no model.
- It then skips ElevenLabs for 15 minutes before trying again.
- `JARVIS_FALLBACK_VOICE` changes the voice.

### Desktop interaction (Priority 2): `pc_control/interact.py`

- **`click_control`** uses Windows UI Automation: it finds the control by its accessible name and calls Invoke, Toggle, Select or Expand, or clicks the control's exact bounding box. **`list_controls`** lists the names it can see.
- **`click_on_screen`** is the visual-grounding fallback. The vision model returns 0–1000 coordinates, the point is located *before* confirmation, and the confirmation states it.
- Also: `scroll`, `mouse_click`, `drag`, `window_action` (minimize, maximize, restore, focus). The process is DPI-aware.

### Files (Priority 3): `pc_control/files.py`

- **Where it can work:** Desktop, Documents, Downloads, Pictures, Music, Videos (including OneDrive-redirected ones) and `D:\`, or the list in `JARVIS_FILE_ROOTS`. Windows, Program Files, ProgramData and the Jarvis install folder are refused.
- **Tools:** `find_files` (name or pattern, extension, age, size), `read_document` (PDF, DOCX, text), `file_info`, `copy_file`, `move_file`, `rename_file`, `create_folder`, `delete_file`, `organize_folder`, `find_duplicates` (by size, then SHA-1; it only reports).
- **Safeguards:**
  - Nothing is ever overwritten: a name clash gets " (2)" added.
  - Deletes always go to the Recycle Bin (`SHFileOperationW` with `FOF_ALLOWUNDO`); there is no permanent delete.
  - Moves are logged to `~/.openjarvis/file_undo.log`.

### System intelligence (Priority 4): `pc_control/sysmon.py`

- Reports CPU, per-GPU utilisation, temperature, VRAM and the processes using VRAM (NVML), RAM, disks, network rates, battery, and the top processes by memory and CPU (same-named processes merged).
- `system_status` gives the model plain facts plus likely causes (RAM or CPU above 85%, system drive above 90%, GPU at 85 °C or hotter).
- `GET /v1/system/stats` feeds the HUD.

### Memory (Priority 5): `pc_control/memories.py`

- Uses the same JSONL file as the automatic extractor, under its locks.
- Facts you state yourself are categorised (preference, project, task, decision, app, workflow, person, other) and marked trusted.
- **Voice:** `remember`, `recall`, `forget` (forget needs a "yes").
- **API:** `GET`, `POST`, `PUT` and `DELETE` on `/v1/system/memories`. Writes need the `X-Jarvis-Action: memory` header, and edits check the old text to avoid overwriting a change.
- **UI:** Settings → "What Jarvis remembers" lets you search, add, edit and delete.

### Task execution (Priority 6): `pc_control/router.py`

- The action loop now allows 8 tool rounds.
- The system prompt tells the model to work one step at a time, check each result, adapt when a step fails, and prefer deterministic tools over clicking.
- Every tool runs through `_precheck`, which validates paths, resolves the real control label, and locates click points. A failure goes back to the model as a tool result so it can recover.
- `ACTIVITY` tracks the current step and recent history (`GET /v1/system/activity`).

### Reactor UI

- **Left panel:** CPU, RAM, GPU, VRAM and disk gauges (amber or red when hot), network, power, top app.
- **Right panel:** voice-link state, a live waveform, the current task or the pending confirmation, and the tool log.
- Wake-listener errors show as "MICROPHONE UNAVAILABLE".

### Intelligence layer (see `docs/jarvis-intelligence-audit.md`)

- **No keyword gate.** Every message except obvious small talk goes to one tool-capable Qwen call, which either acts, asks, or simply answers.
- **Session context** (`pc_control/context.py`) keeps:
  - a ledger of verified actions;
  - recent apps, files, folders and URLs;
  - the window in front.

  "it", "that", "again", "the app I just opened" and "the previous issue" are resolved from that state. If there are no candidates or several, Jarvis asks.
- **Verification** (`pc_control/verify.py`): every state-changing tool ends as `verified`, `failed` or `unverifiable`, and the reply can't claim success for a failure.
- **Planning** (`pc_control/planner.py`):
  - "X and then Y" requests run step by step, with the plan shown in the HUD;
  - a risky step waits for your "yes";
  - a failed step stops the plan;
  - "continue where we left off" resumes it (`~/.openjarvis/tasks.json`).
- **New tools:** `open_file`, `open_project` (VS Code's recent folders or remembered projects). "Do it again" is handled in code.

## 4. Permission levels

| Level | Examples | Behaviour |
|---|---|---|
| Read-only | system_status, look_at_screen, find_files, read_document, list_controls, recall | Run immediately |
| Reversible | open_app, switch, scroll, window_action, copy_file, create_folder, remember, click_control on a harmless label | Run immediately |
| Confirm | close_app, type_text, press_keys, click_on_screen, mouse_click, drag, move, rename, delete (Recycle Bin), organize, forget, coding_task, click_control on "Send", "Delete", "Buy"… | Parked; runs only after a spoken "yes" within 3 minutes |
| Never | Admin and system changes, registry, permanent deletion, system folders | No tool exists or the path is refused |

The model never gets administrator rights. Confirmation is enforced in code (`router.STATE.pending`), not left to the model.

## 5. Dependencies added

`openwakeword` (with scipy and scikit-learn; models about 5 MB), `edge-tts`, `uiautomation` (with comtypes), `pypdf`, `python-docx`, and `pytest` for development. No new local LLMs.

## 6. Testing

- `tests/test_jarvis_desktop.py` (29 tests) covers wake matching, detector cooldown and the speaking threshold, endpointing, the quiet-mic gate, the listener pipeline (it wakes on "Jarvis…", ignores other speech, stays silent with no page connected), file authorisation, no-overwrite moves, organise, duplicates, memory create/read/update/delete, and permission levels.
- `scripts/wake_mic_test.py`:
  - `offline` runs synthetic voices (UK, two Indian English, two US) through the real listener logic. The current result is 40/40: 20 wake phrases woke it, 20 near-misses stayed quiet.
  - `live 30` is for checking with your own voice.
  - `speaker` doesn't work on this laptop because the mic cancels the laptop's own speakers, which also means Jarvis's voice can't wake it.
- Frontend: `tsc` passes, and vitest runs 28 files and 167 tests.

## 7. Next phases

1. Confirm the wake word with your own voice, and tune `JARVIS_WAKE_THRESHOLD` or the gate if needed.
2. Optionally, a Porcupine scorer if you create a free Picovoice AccessKey.
3. Show richer task plans in the HUD (planned steps before execution).
4. "Undo last file move" from `file_undo.log`.
5. Apple/iCloud contacts and calendar, which were deferred.
