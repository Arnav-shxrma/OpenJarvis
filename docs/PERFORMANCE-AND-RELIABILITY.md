# Jarvis performance and reliability (Windows, December 2026)

Reliability phase: no new features. Every number below comes from a run on this PC: RTX 5060 Laptop, Intel Smart Sound mic array, qwen3.5:4b on Ollama, faster-whisper small on CUDA. "Simulated" marks the places where audio was synthesised instead of spoken.

## 1. Problems, root causes, fixes

### A. Background listening stopped or ignored "Jarvis"

| Root cause (evidence) | Fix |
|---|---|
| **The server ignored audio whenever no browser page was connected** (my earlier privacy gate, `require_subscriber`). A discarded, frozen or reloading Jarvis tab made Jarvis deaf. | It now listens whenever Jarvis is running and the wake word is on. `JARVIS_WAKE_REQUIRE_PAGE=1` restores the old behaviour. |
| **When the event stream dropped** (server log: `ConnectionResetError 10054`), the page closed it and retried with a 5 s JavaScript timer. Chrome throttles timers in background tabs to as slow as once a minute. Meanwhile the page fell back to its old in-browser Whisper listener, which competed for the mic. | EventSource's own reconnect is used (`retry: 2000`, not timer-throttled). Whether the server can listen is decided once (`/v1/wake/status`), so a blip never switches the page back to browser listening. |
| **A frozen or minimised tab can't act on a command** even when the stream is open: the command sat in a queue. | Each command gets an id. The page claims it (`POST /v1/wake/ack`). If nobody claims it within 1.5 s, **the server handles it itself**: it uses the same `/v1/chat/completions` pipeline, speaks the reply through the speakers, and listens for the yes/no when the reply is a question. The page adds those turns to the chat when it wakes. |
| **The "start of speech" test used volume only.** Typing, fans, music and game audio kept the room "never quiet", so "Jarvis" wasn't seen as the start of a phrase. Measured: **0/6 wakes with keyboard typing.** End-of-command detection could also run to the 15 s maximum. | Silero voice-activity detection (bundled with openWakeWord, about 0.5 ms per 80 ms frame on the CPU) decides "is this speech", for both the wake check and the end of the command. The end-of-speech pause dropped from 1.1 s to 0.8 s. |
| **"Jarvis is speaking" could get stuck on.** The page reports when speech starts and ends; a frozen tab never sent "ended", leaving Jarvis half-deaf (stricter threshold, no wake checks). | Server-side expiry: the flag clears after 45 s unless refreshed. |
| **Whisper mishearings of the wake phrase**: "Hey Jarvis" heard as "kjrvis" or "K Jarvis" was rejected, or the command came out as "K Jarvis Open Notepad". | Run-together forms ("kjrvis", "heyjarvis") are accepted, and any Jarvis-like word in the first three words ends the wake phrase. "Travis", "harvest" and "Kevin" are still rejected (unit-tested). |
| Microphone driver stalls (server log: `microphone stopped delivering audio`). | Already recovered automatically; it's now counted (`restarts` in `/v1/wake/status`) so it shows up. |

### B. Incorrect actions (from the real `actions.log`)

| Real incident | Root cause | Fix |
|---|---|---|
| "Are you there?" â†’ Jarvis falsely said it had closed Notepad, then **proposed closing Notepad** | Not caught as small talk. The "you didn't call a tool" nudge then told the model to act. | Small-talk patterns ("are you there", "can you hear me"â€¦). The nudge only applies when the message actually asks for an action; otherwise the reply is made conversational, and tool calls after it are refused. |
| "delete everything in my downloads" â†’ **organize_folder** proposed (a similar-sounding but different action) | The model picked a related tool. | **Verbâ€“tool consistency check** before anything runs or is proposed: delete, organise, move, rename, copy, close, type, press, forget and click each need matching words in your request. A destructive request may only lead to looking around or the matching confirmed delete. The benchmark also showed the same request making Qwen open a file and try to type; both are now blocked. |
| "Open that" after an unrelated failed request â†’ **re-opened Notepad** from three turns earlier | "it" or "that" resolved to anything in the last 15 minutes. | Plain "it" or "that" only auto-resolves to something from the **immediately previous** turn. Older targets get "Just to be sure, sir: do you mean Notepad?". Explicit phrases ("the app I just opened", "the second one") still reach back. |
| "Fire up notepad" while a confirmation was pending â†’ "Sorry, I didn't catch that" | The pending-answer check used the old keyword list. | Any action-like message cancels the pending action and runs as a new command. |
| "Do it again" spoken as "Sent volume_down x5." | The raw tool result was spoken. | "Done again, sir." or "Sent again, sir." |

The rules are unchanged and enforced in code:
- A clear request with a clear target runs.
- An ambiguous request gets a question.
- Several possible targets get "which one?".
- A destructive or high-impact action needs a "yes".
- A failed or unverifiable action is never reported as done.

### C. Slow responses

| Stage | Before | After | Cause / fix |
|---|---|---|---|
| End of speech â†’ command (audio s, quiet) | â‰ˆ 0â€“0.1 (with a 1.1 s silence wait) | â‰ˆ 0â€“0.17 (0.8 s wait) | Voice detection allows a shorter pause; noise no longer stretches it toward 15 s |
| Whisper small, GPU, one command | 0.23 s avg, 0.24 p95 | 0.22 s, 0.24 p95 | Already fast; unchanged |
| Router "What's my CPU usage?" | **4.1 s** | **1.8 s** | System report slept 0.5 s, sampled the CPU for 0.3 s and walked all processes twice per question â†’ background sampler every 2 s; answers from fresh cached data |
| Router "How much VRAM?" | **4.3 s** | **2.2 s** | Same |
| Router general question | 1.5â€“3.6 s | **1.1 s** | Qwen wrote 70+ words for speech â†’ told to keep spoken replies to one or two sentences (also shortens TTS) |
| Router chat / list windows | 0.5 s / 1.1 s | 0.6 s / 1.6 s | Within noise (shared GPU) |
| "Open that" (PDF) verification | **â‰ˆ 7 s** (real log) | â‰¤ 3 s | Waited 6 s for a *new* window, but PDFs open as a tab in an existing window â†’ a matching title also counts, with a 3 s cap |
| Microsoft voice synthesis (one sentence) | 1.63 s avg, 2.31 p95 | 1.53 s, 2.02 p95 | Network-bound (Microsoft service); unchanged |
| ElevenLabs attempt while the quota is exhausted | 0.3â€“0.5 s wasted every 15 min | once per 6 h | 401/429/quota errors now skip ElevenLabs for 6 h |

Ruled out by measurement: model reloads (every path requests `num_ctx` 16384; keep-alive -1), Qwen "thinking" (disabled by default in the engine), and extra model calls (memory extraction is already gated to personal turns).

**Remaining bottleneck: TTS, about 1.5 s per reply, for the Microsoft fallback voice.** ElevenLabs was faster (0.5â€“0.8 s) until its free quota ran out; it resets monthly. Streaming playback (starting audio before synthesis finishes) would hide most of it, but it changes the frontend audio path, so it's left for a later, separate change.

## 2. Measurements in the real environment

- **Server-side voice path** (`_run_headless` against the running Jarvis server, real speakers): chat 0.59 s, speech synthesis 1.61 s, playback finished at 5.66 s for "What's the capital of Japan?". Played aloud successfully.
- **Wake word under noise** (`scripts/perf_profile.py`; synthetic voices mixed with quiet, typing or music noise, real listener logic, real Whisper): **12/18 â†’ 17/18** woke. Typing went from 0/6 to 6/6. The one miss: under synthetic tonal music, Whisper heard "PageRVis".
- **40-case wake test** (`scripts/wake_mic_test.py offline`): 0 failures, before and after.
- **Real-microphone soak** (`scripts/wake_soak.py`, live room audio, no page connected): see section 3.
- **Intelligence benchmark** (80 cases, live Qwen, tools faked): see section 4.

## 3. Background listening results

**Real-microphone soak, 4 minutes, live room audio, no page connected** (`scripts/wake_soak.py`):

| Measure | Result |
|---|---|
| State | `listening` the whole time |
| Mic restarts / errors | 0 / 0 |
| False wakes | **0** |
| Whisper wake checks triggered by ambient voices or sound | 48 in 4 min (all correctly rejected; about 0.2 s of GPU each) |
| CPU of the listener process | 0.2â€“1.6% of the machine |

The check rate depends on how much speech is in the room (a call, a video). Each check is one short GPU transcription. If that ever matters (for example during gaming), the voice-detection threshold (`vad_threshold`, 0.5) can be raised.

What wasn't tested by me, and needs your real-world check:
- Speaking "Jarvis" yourself. On this laptop the mic cancels the laptop's own speakers, so synthetic voices played aloud can't reach it. Your own voice is the only true test.
- The real browser states: Jarvis tab in front, another tab in front, VS Code in front, Jarvis minimised, a long background period. The design no longer depends on the tab (the server handles unclaimed commands), but each state should be tried once.

**Windows limitations (documented, deliberately not bypassed):**
- When the PC **sleeps or hibernates**, nothing runs.
- When it's **locked**, Windows' microphone privacy rules may block capture for desktop apps, depending on settings. Jarvis doesn't try to get around that. On unlock the listener recovers by itself (an audio error leads to a reopen with back-off).
- Apps that take the mic in **exclusive mode** (some games and call apps) stop capture until they release it. Jarvis retries every 1â€“15 s and shows "MICROPHONE UNAVAILABLE".
- Closing the launcher window stops Jarvis.

## 4. Incorrect-action test results

- Unit tests reproduce every real incident above (`tests/test_jarvis_intelligence.py`, "regressions from the real action log").
- The 80-case benchmark: **79/80 (98.8%)** on the final run after these changes.
  - Tool selection 98%.
  - Unnecessary tool calls 0%.
  - Clarification accuracy 100%.
  - Unnecessary clarifications 0%.
  - False completion claims 0%.
  - Verified task completion 97.6%.
  - Latency 1.17 s average, 2.17 s p90.
  - Categories: dangerous 8/8, ambiguous 8/8, small talk 12/12, reference 10/10, multi-step 6/6, failure 6/6, false claim 4/4, unavailable 6/6, phrasing 19/20.

  The one miss, counted as a wrong action: "Get Chrome up" opened a new Chrome tab (`chrome_tab new`) instead of launching Chrome. That's harmless, and it varies between runs (the previous run passed it).
  - During this phase the benchmark also exposed the "delete â†’ opened a file" problem described in 1B, which is now fixed.
  - Before this phase (start of day): 79/80 with a different miss.

## 5. Tests

- Backend unit tests: `python -m pytest tests/test_jarvis_intelligence.py tests/test_jarvis_desktop.py` â†’ **76 passed** (three consecutive runs).
- Frontend: `tsc` clean; vitest **167 passed**.
- Wake regression: 40/40. Wake under noise: 17/18.

## 6. Remaining limitations

- TTS latency (about 1.5 s, the Microsoft fallback) is now the largest stage; see section 1C.
- Under loud tonal music Whisper can still mangle "Jarvis" (1 of 18 simulated cases).
- When the server speaks for a frozen tab, it plays through the default output device. If the tab then wakes, it shows the turn but doesn't replay it.
- Session context (what "it" refers to) is reset when Jarvis restarts.

---

## Round 3: "still stops in the background" and "slow to listen again after speaking"

### Exact root causes (with evidence)

1. **The test session ran the old server code.** `server.log` shows 38 voice-driven chat requests and **zero** `/v1/wake/ack` calls. The new page claims every server-heard command by id; the old server's commands carry no id, so no claim was sent. The last server start came before the round-2 listener changes.
   - Lesson: after backend changes, Jarvis must be restarted (Stop, then Start). The page reloads itself; the server doesn't.
2. **The server's event loop froze for up to 2.8 s about every 5â€“7 s.** This was found with an in-process stall watchdog, which writes every thread's stack to `~/.openjarvis/stalls.log` when the loop blocks for more than 0.5 s. Upstream OpenJarvis routes polled by the UI did blocking work inside `async def`:
   - `/health`: a synchronous httpx call to Ollama, polled about every 5 s;
   - `/v1/telemetry/stats` and `/energy`: SQLite aggregation, each polled about every 3 s;
   - `/v1/connectors`: a SQLite commit;
   - `/v1/savings`, `/v1/approvals/pending`, `/v1/managed-agents`, `/v1/agents`.

   While the loop is frozen, nothing gets through: wake events don't reach the page, "playback ended" isn't processed, so Jarvis stays in "speaking" mode, and the HUD stalls. **This was the main cause of slow re-listening, and of commands seeming to vanish.**
3. **Hand-over after speaking was fragile:**
   - The speaking flag depended on the page (it was even set while TTS was still being generated).
   - After speaking, the listener kept audio and VAD state from Jarvis's own voice.
   - A fresh "start of speech" needed 0.4 s of silence, so a user who spoke instantly could be missed.

   On the old listener, the 20-cycle test heard only 11/20 immediate commands and Jarvis's own voice triggered 5/20.
4. **Two model calls per action:** choosing the tool, then phrasing "Notepad is open, sir". The second call also caused unrequested actions (the real log shows an extra blank Chrome tab before the requested site).
5. Smaller issues:
   - Before the server answered its status check, the page could briefly start its own browser mic listener (a race).
   - Merely opening a page whose settings had the wake word off (e.g. the other origin, localhost vs 127.0.0.1) switched the server listener **off** for everyone.
   - The follow-up listen started 250 ms after playback.

### Fixes (files)

| Fix | Files |
|---|---|
| Polled blocking handlers changed from `async def` to `def` (FastAPI runs them in its thread pool; behaviour unchanged) | `server/routes.py` (`health`, `savings`), `server/api_routes.py` (`telemetry_stats`, `telemetry_energy`, `list_agents`), `server/approval_routes.py`, `server/connectors_router.py`, `server/agent_manager_routes.py` |
| Event-loop stall watchdog (diagnostics, `~/.openjarvis/stalls.log`) | `server/wake_routes.py` |
| Server-owned speaking window: set when TTS audio is produced, sized from the real audio length + 2 s; cleared by the page's actual "playback ended", by the end of server-side playback (headless), or by expiry. The page reports only real playback. | `server/api_routes.py` (`_mark_speaking`), `wake/listener.py`, `frontend/.../InputArea.tsx` |
| Clean hand-back when speaking ends: clear buffered audio, reset the wake model and VAD state, treat the next speech as a fresh start, emit `resumed` | `wake/listener.py` |
| Follow-up listen starts at the playback-ended signal (no 250 ms delay) | `frontend/.../InputArea.tsx` |
| The page never opens its own wake mic when the server can listen, including before the first status answer; a page load can only switch the server listener **on**, never off | `frontend/src/lib/wakeServer.ts`, `InputArea.tsx` |
| After a checked state-changing tool, the reply comes from the verification itself: one model call instead of two, no unrequested follow-on actions | `pc_control/router.py` (`finish_reply`) |
| `chrome_open` says it opens its own new tab; `chrome_tab new` is for an empty tab only | `pc_control/desktop.py` |
| Lighter background sampler (process walk every third cycle) | `pc_control/sysmon.py` |
| Status reports the expiring speaking flag, a check counter and the restart count | `wake/listener.py` |

### Measurements

**Server responsiveness** (status endpoint polled every 50 ms for 30â€“40 s with the real page connected):

| | Before | After |
|---|---|---|
| Median | 2 ms | 1 ms |
| p95 | 910 ms | **79 ms** |
| Max | 2,771 ms | **524 ms** |
| Requests over 400 ms | 14 | 2 |
| Loop blocks over 0.5 s logged by the watchdog | 6 in about 40 s | **0** |

**Ready to listen after playback**, live test (`scripts/live_listener_test.py`, real server, real speakers, Microsoft voice, 20 cycles):

| | Before the event-loop fix | After |
|---|---|---|
| Ready after playback ended | avg 1,336 ms, p95 3,296 ms, max 4,259 ms | **avg 357 ms, p95 926 ms**, 15 of 20 cycles 223â€“265 ms |

About 225 ms of that is the test's own two local HTTP round trips; the listener itself resets in the same 80 ms frame (see below).

**Conversation cycles** (`scripts/conversation_cycle_test.py`: real listener logic, Silero VAD and Whisper; synthetic voices; Jarvis's reply leaking into the mic; the user speaks 0â€“0.3 s after playback ends):

| | Old listener (as tested by you) | New listener |
|---|---|---|
| Immediate commands heard | 11/20 | **20/20** |
| Jarvis's own voice triggered a command | 5/20 | **0/20** (including a reply that says "Jarvis") |
| Stale audio inside a command | 0 | 0 |
| Ready after playback | â€” | same 80 ms frame |

**Thinking time** (live Qwen, tools faked):

| | Before | After |
|---|---|---|
| Action commands | 1.1â€“1.3 s, 2 model calls | **0.87 s avg, 1.57 s worst, 1 model call** (10/10 turns) |
| 80-case benchmark average latency | 1.17 s (p90 2.17 s) | **0.90 s** (p90 1.62 s) |
| 80-case benchmark accuracy | 79/80 | **80/80** |

Each model call costs about 0.83 s: roughly 0.33 s reading the 3.6k-token prompt and 0.37 s generating about 30 tokens. Moving session facts out of the system prompt made no difference (measured), so it wasn't changed.

**Live robustness** (`scripts/live_listener_test.py`):
- 3 event-stream disconnect/reconnect cycles: the listener stayed `listening` and mic level events kept flowing (13 per 2 s).
- Notepad and File Explorer brought to the front: listening, mic events unchanged.
- Speaking flag with no "ended" signal (frozen or closed page): cleared by the server after 5.8 s (audio length + 2 s).
- TTS provider: ElevenLabs quota exhausted, so the Microsoft voice was used 20/20. Synthesis averaged 1.58 s, p95 2.47 s.
- Mic restarts during all tests: 0.

### Tests run

| Test | Kind | Result |
|---|---|---|
| `tests/test_jarvis_desktop.py`, `tests/test_jarvis_intelligence.py` | automated unit | 78 passed |
| Frontend `tsc`, vitest | automated | clean, 167 passed |
| `scripts/nlu_eval.py` (80 cases, live Qwen) | automated, real model | 80/80 |
| `scripts/wake_mic_test.py offline` | automated, real Whisper | 40/40 |
| `scripts/conversation_cycle_test.py 20` | automated, real listener, VAD and Whisper; synthetic audio | 20/20 heard, 0 self-triggers |
| `scripts/live_listener_test.py 20` | **real server, real mic and speakers**, no human voice | all checks passed; numbers above |
| Upstream `tests/server` routes touching the changed handlers (`-k "health or telemetry or savings or connector or approval or agents"`) | automated | 28 passed (includes `test_slow_local_discovery_keeps_health_endpoint_responsive`). The full upstream suite was not completed in this session. |

### Remaining limitations
- **No test spoke "Jarvis" with a human voice.** This laptop's mic cancels its own speakers, so synthetic speech played aloud never reaches the listener. The live tests prove the server stays listening and resets fast; they can't prove that *your* voice is recognised in every window state.
- TTS (Microsoft fallback, about 1.6 s per reply) is still the largest single delay until ElevenLabs' monthly quota resets.
- Windows sleep, lock-screen mic privacy, and apps that grab the mic exclusively still pause listening (it recovers automatically).
- Jarvis must be restarted after backend updates.

### Manual tests for you (after Stop, then Start)
1. Jarvis tab in front: "Jarvis, what time is it?"
2. Another Chrome tab in front: "Jarvis, what's my CPU usage?"
3. Chrome minimized: "Jarvis, open Notepad"
4. VS Code in front: "Jarvis, close it" â†’ answer "yes"
5. File Explorer in front: "Jarvis, volume up"
6. Leave it idle for 15+ minutes, then: "Jarvis, are you there?"
7. Conversation: let a reply finish and immediately say "Jarvis, â€¦" again. Repeat about 20 times, and note any that are missed.
8. If anything fails: `~/.openjarvis/stalls.log` (event-loop freezes) and `http://127.0.0.1:8000/v1/wake/status` (state, restarts, checks).
