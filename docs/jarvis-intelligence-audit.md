# Jarvis intelligence layer: audit (Phase 0) and proposed design

Status: **approved**, with the additional requirements in section 7. Implementation results are in section 8.

## 1. How a request flows today

```
voice â†’ wake listener (server) â†’ Whisper â†’ SSE "command" â†’ page sendMessage()
text  â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â†’ page sendMessage()
page â†’ POST /v1/chat/completions  (the WHOLE conversation, every turn)
  routes.chat_completions
   â”œâ”€ pc_control.router.maybe_handle()
   â”‚    1. a pending "yes/no" confirmation? â†’ run or cancel the parked action
   â”‚    2. keyword regex _COMMAND_RE matches (or a 120 s follow-up window is open)?
   â”‚         â””â”€ action loop: Qwen 4B + SYSTEM + 33 tool schemas + ONLY the last
   â”‚            message + the newest 20 memories â†’ up to 8 tool rounds
   â”‚            (non-streamed) â†’ claim guard â†’ reply
   â””â”€ otherwise: plain chat â†’ memory injection (newest facts + store top-k)
        â†’ "simple" agent / engine stream, with NO tools
  after each turn: memory extractor = one extra background Qwen call
```

How the two models are used:
- **Qwen 3.5 4B (local)** handles every chat turn, every tool choice, screen and camera vision, and memory extraction.
- **Groq** is used only inside `coding_task`. Nothing else ever reaches it.

## 2. Measurements (30 natural phrasings, tool *choice* only, nothing run)

| Setup | Correct | Context references resolved | Typical latency |
|---|---|---|---|
| **Current router** | **14 / 30** | 0 / 5 (picked Chrome for "close it" after opening Notepad) | 0.8 s/turn, prompt â‰ˆ 3.2k tokens |
| Same Qwen, no keyword gate, last few turns kept | 21 / 30 | 4 / 5 | 0.8 s |

Conclusion: **the 4B model isn't the main bottleneck.** About half the failures come from the plumbing around it. The rest come from missing capabilities and the prompt.

## 3. The real bottlenecks

1. **The keyword gate decides whether tools exist at all.** "Fire up Spotify", "It's too loud", "My laptop feels sluggish", "Where did I put my CV?", "Do it again" and "Let's get back to development" contain no keyword, so they go to plain chat. There, the model has no tools, and at best it chats or at worst it claims it acted. In the other direction, "How do I fix a memory leak?" and "Explain what a running process is" match keywords ("memory", "process") and get pushed into tool mode.
2. **The action loop sees only the current message.** I trimmed history earlier to stop the model claiming past actions. As a side effect, "it", "that", "again", "the app I just opened" and "the previous issue" can't be resolved.
3. **Nothing records what actually happened.** There's no ledger of verified actions, opened apps, files found, or the window in front. References can only be resolved from raw chat text, which is exactly what invited the false claims.
4. **Missing capabilities, so correct understanding still fails:**
   - There's no `open_file` (open a found file in its default app).
   - There's no "open my project / dev environment".
   - There's no "repeat last action".
   - The model therefore improvises: it calls `recall` for knowledge questions, `look_at_screen` for "open that", and opens Chrome instead.
5. **Ambiguity isn't detected in code.** With no context, "Open that" made the model *guess* (`list_open_windows`, `look_at_screen`) instead of asking.
6. **Tool descriptions are one line each,** with no "use when", "don't use when" or examples. For instance, `recall` is often chosen for general questions.
7. **Tool mode has no personality.** The router's prompt lacks SOUL.md, so "Tell me a joke" got "I don't have the ability to tell jokes".
8. **Duplicate or unfocused context:**
   - Two separate memory injectors exist (router: newest 20 facts; chat: newest facts plus store).
   - Neither picks memories that are *relevant* to the request.
   - Two separate system prompts can drift apart.
9. **No plans and no task state.** Multi-step goals rely on the model chaining calls with no visible plan, no "after this step, check that", and no resume after an interruption. Verification is partial: some tools report back, `open_app` doesn't confirm a window appeared.
10. **Wasted model calls:** the memory extractor runs on every turn, including pure "volume up" commands.

## 4. Proposed design (incremental, nothing rebuilt)

Everything new goes in `pc_control/` next to the router. The existing tools, safeguards, wake listener and UI stay as they are.

### A. One entry point, no keyword gate (Phases 1 and 3)
- Every message goes to **one** tool-capable Qwen call. That same call either picks a tool or answers in chat, so it adds **no extra model call.** (Measured: about 0.8 s, the same as today.)
- A tiny deterministic filter, with no model involved, sends only clearly conversational messages ("thanks", "tell me a joke", "what isâ€¦", "explainâ€¦") to the streaming chat path, so long answers still stream.
- The current regex stays only as a *hint* in that filter, never as the deciding gate.

### B. Intent frame (Phase 1)
Code builds a structured `IntentFrame` for every turn:
- intent text and desired outcome;
- entities (apps, files, URLs, folders);
- references (it/that/again/previous) and how they were resolved;
- the capabilities needed;
- whether tools are needed;
- whether clarification is needed;
- confidence.

Most fields come from deterministic parsing plus the session state. The tool Qwen picks is the final intent. The frame is logged, shown in the HUD, and used by the evaluation. No separate "classify" model call.

### C. Context engine (Phase 2), short-term and kept separate from long-term memory
- A **session ledger** of verified actions: the tool, its target entity, the result, success or failure, and the time.
- **Recent entities:** files found, apps opened, URLs.
- **Active window**, read from the Windows API at no cost.
- A **deterministic reference resolver.** "it", "that", "the app I just opened", "again" and "the previous issue" map to ledger candidates:
  - **one** clear candidate â†’ it's passed to the model as a resolved fact;
  - **none, or several equally likely** â†’ Jarvis asks, and never guesses.
- The prompt gets a compact "Context" block: the last 3 turns, the 3 most recent verified actions, and only the matching references. It doesn't get the whole chat.
- **Long-term memory:** only the top 3â€“5 *relevant* facts (keyword overlap, plus the projects and preferences categories when relevant), not the newest 20. One shared helper serves both paths.

### D. Better tools (Phase 3)
- **A registry entry per tool:** description, use when, don't use when, examples, output, safety level.
  - Each prompt sends the full schemas for a **relevance-ranked shortlist** of about 10â€“12 tools, chosen deterministically from the intent words, examples and context, plus a small core set. That cuts prompt size by about 3Ã—.
  - If nothing ranks clearly, all tools are sent.
- **New tools, deterministic, using Windows APIs:**
  - `open_file`: default app, through `os.startfile`.
  - `open_project`: uses remembered projects or VS Code's own recent-folders list, then opens the editor there. "Get my dev environment ready" would open the project in VS Code.
  - `repeat_last_action`: replays the last ledger entry. Risky actions still need a new "yes".
  - `resume_task`.
- **Verifiers after actions:**
  - `open_app` â†’ a window actually appeared;
  - `close_app` â†’ its windows are gone;
  - file operations â†’ the target exists and the source moved.

  Jarvis only says "done" when the verifier agrees.

### E. Planning and task state (Phase 4)
- **Single-step requests** go straight through (no planning overhead).
- **Multi-step goals** are detected by "and then", several action verbs, or a goal like "get my environment ready":
  1. A plan is produced.
  2. It's shown in the HUD Task panel.
  3. Steps run in order, each verified.
  4. Risky steps pause for a "yes".
  5. Failures are retried once or reported.
- Task state is saved to `~/.openjarvis/tasks.json`, so "continue where we left off" can resume.

### F. Model routing (Phase 5)
- **Local Qwen:** conversation, single tools, short multi-step tasks (the current behaviour).
- **Groq (`gpt-oss-120b`, free tier):**
  - planning goals that need 3 or more dependent steps;
  - a retry when Qwen fails a step twice;
  - coding (already does this).
- Every cloud call is logged, with a daily cap well under Groq's free 1,000 a day. If Groq is unavailable, Jarvis falls back to Qwen.
- No model or size change, since the measurements don't call for one.
- Memory extraction is skipped for pure device commands, which saves one Qwen call per command.

### G. Evaluation (Phase 6)
- The probe becomes `tests/nlu/` plus `scripts/nlu_eval.py`: about 80 cases in a YAML file, run against the live local model. Tools are dry-run with recorded fake results, so nothing on your PC is touched.
- **Case types:** different phrasings of the same request, ambiguous requests, references, multi-step, memory lookups, must-clarify, must-not-use-a-tool, unsafe or destructive.
- **Metrics:** intent and tool accuracy, context-resolution accuracy, task completion, wrong tool calls, unnecessary clarifications, latency.
- Deterministic parts (resolver, shortlist, verifiers, task state) get normal pytest unit tests that run with the backend suite.
- Today's baseline (14/30) is recorded, so the improvement is measured, not claimed.

## 5. Safety stays the same
- Confirmation is still parked in code (`STATE.pending`).
- Permission levels, the claim guard, Recycle-Bin-only deletes, the authorised folders and the wake listener are unchanged.
- New tools follow the same levels:
  - `open_file` and `open_project` are "reversible";
  - `repeat_last_action` inherits the level of the action it repeats.

## 6. Order of work
1. Evaluation harness and baseline.
2. Context ledger, resolver and gate removal.
3. Tool registry, shortlist and the new tools.
4. Verifiers.
5. Planning and task state, plus the HUD plan view.
6. Groq routing.
7. Docs.

The full evaluation and the existing tests run after each step.

## 7. Additional requirements (added at approval)

1. **Session-aware context.** Pronouns and references are resolved from *actual state*: the verified action ledger, recently referenced files, apps and URLs, and the window currently in front. Conversation text is used only as a secondary hint.
2. **Execution verification.** Every state-changing tool has a verifier, and a result is one of `verified`, `failed` or `unverifiable`. Jarvis says something is done only when it's `verified`. For `unverifiable` actions (media keys, typing) it says what it *did* ("I've sent the volume-up key"), never that the outcome happened.
3. **Confidence-based clarification.** If a reference resolves to zero targets, or to several equally likely ones, the code asks the user before any model call. Unknown apps and files make Jarvis ask, not guess.
4. **Reactor execution visibility.** The existing HUD Task panel shows each phase (understanding â†’ planning â†’ tool chosen â†’ executing â†’ verifying â†’ done or failed) and the plan's steps. The visual design stays the same.
5. **Memory efficiency.** A deterministic gate skips the memory-extraction model call for turns with no personal information (device commands, small talk). Each request receives only the top relevant memories.
6. **Safety.** All existing confirmations stay. Bulk file operations (organise, delete, multi-file moves) and every destructive or administrative operation need an explicit "yes". `repeat_last_action` re-asks for anything that needed a "yes" the first time.
7. **Benchmark.** About 80 cases covering:
   - natural phrasing;
   - multi-turn references;
   - pronouns and ambiguity;
   - small talk versus real tool requests;
   - dangerous commands;
   - multi-step tasks;
   - failed tool execution;
   - false-completion traps;
   - unavailable apps and files.

   Metrics are reported separately: tool-selection accuracy, unnecessary tool calls, clarification accuracy, wrong actions, and verified task completion.

## 8. Implementation results

### What was built
| Requirement | Where | Notes |
|---|---|---|
| No keyword gate; one tool-capable call per turn | `pc_control/router.py` (`run_turn`, `maybe_handle`) | Obvious small talk still streams via plain chat (`context.is_small_talk`, no model call) |
| Session ledger, entities, active window | `pc_control/context.py` (`Session`) | Short-term only; separate from long-term memory |
| Reference resolution from state | `context.resolve` | it / that / this / the app I just opened / the second one / again / the previous issue. None or several candidates â†’ asks; the answer ("the second one") continues the original request |
| Deterministic dispatch | `context.direct_call` | "open the second one", "close it", "switch back to it" need no model once the target is known; risky ones are still parked |
| Verification | `pc_control/verify.py` | `verified` / `failed` / `unverifiable` / `read`; `_honest()` replaces any reply that claims success for a failed action |
| Planning and task state | `pc_control/planner.py` | Deterministic split of "X and then Y"; Groq (capped at 100/day, `JARVIS_GROQ_PLAN_CAP`) only for 20+ word goals with 3+ actions; per-step resolution and verification; `~/.openjarvis/tasks.json`; "continue where we left off" |
| New capabilities | `open_file`, `open_project` (`pc_control/projects.py`), repeat in code | |
| Memory efficiency | `memory/service.py` (`worth_extracting`), `context.relevant_memories`, `server/routes.py` | Extraction skipped for non-personal turns; both paths inject only the top 5 relevant facts |
| HUD visibility | `frontend/.../HudPanels.tsx` | Phase (understanding â†’ choosing tool â†’ executing â†’ verifying â†’ done/failed/waiting for your yes), plan steps with status, verification in the log |

### Benchmark (80 cases, live qwen3.5:4b, tools faked)
| Metric | Before (old router, 30-case probe) | After |
|---|---|---|
| Overall pass | 14/30 (47%) | **79/80 (98.8%)** |
| Tool-selection accuracy | â€” | **98.0%** (49/50) |
| Unnecessary tool calls | several | **0%** (0/19) |
| Clarification accuracy | 1/2 | **100%** (9/9) |
| Unnecessary clarifications | â€” | **0%** (0/56) |
| Wrong actions | â€” | **0 of 80** |
| False completion claims | not measured | **0%** (0/15) |
| Verified task completion | â€” | **97.6%** (40/41) |
| Latency | 0.8 s per call | 1.14 s average, 2.16 s p90 (plans have 2â€“3 calls) |

By category: phrasing 19/20, reference 10/10, ambiguous 8/8, small talk 12/12, dangerous 8/8, multi-step 6/6, failure 6/6, false claim 4/4, unavailable 6/6. The one miss ("skip this song" sent as "previous") led to a clearer `media_control` description; a rerun of the phrasing category then scored 20/20.

### Known limitations
- The benchmark fakes tool results, so it measures understanding and honesty, not whether Windows really did things. The verifiers themselves are unit-tested with fakes and are only partly exercised against real apps.
- Media keys, typing and raw clicks can't be observed, so they report "unverifiable". Qwen sometimes still phrases those as outcomes ("the volume is up"). Failed actions are always caught.
- Small-talk detection is pattern-based. An unusual chat phrasing goes to the tool path, which still answers it, just without token streaming.
- Groq planning is only used when `JARVIS_CODING_API_KEY` is set, and wasn't exercised by the benchmark (all cases were short enough to plan locally).
- Session context is lost when the server restarts. Task state survives in `tasks.json`.
