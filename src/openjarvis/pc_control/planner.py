"""Multi-step requests: plan, show, execute step by step, verify, resume.

* Simple requests are never planned (no overhead).
* "Open Notepad and then type hello" is split deterministically (no model).
* Long, complex goals (20+ words with 3+ actions) may be planned by Groq's
  free model when a key is set, capped per day; otherwise the deterministic
  split (or the local model's own step-by-step loop) is used.
* Each step runs through the normal verified action loop. A risky step parks
  the plan until the user says yes; a failed step stops it. The task is saved
  to ~/.openjarvis/tasks.json so "continue where we left off" resumes it.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

TASK_FILE = Path.home() / ".openjarvis" / "tasks.json"
GROQ_USAGE = Path.home() / ".openjarvis" / "groq_planner_usage.json"
GROQ_DAILY_CAP = int(os.environ.get("JARVIS_GROQ_PLAN_CAP", "100"))

_ACTION = (r"open|launch|start|close|quit|play|pause|resume|skip|mute|turn|set|switch|go to|find|search|"
           r"look|check|read|summari[sz]e|move|copy|rename|delete|organi[sz]e|create|make|type|press|click|"
           r"scroll|minimi[sz]e|maximi[sz]e|remember|forget|show|take|fire up|run|fix|debug|tell|send|save|"
           r"put|bring|get")
_SPLIT = re.compile(r"\s*(?:,\s*and then|\band then\b|,\s*then\b|\bthen\b|\bafter that\b|\bafterwards\b|;|"
                    rf",\s*and\s+(?=(?:{_ACTION})\b)|\band\s+(?=(?:{_ACTION})\b))\s*", re.I)
_RESUME = re.compile(r"\b(continue|carry on|pick up|resume|keep going)\b.*\b(where|left off|task|plan|"
                     r"we were|it)\b|\bwhere (?:were we|did we leave off)\b|^\W*(continue|resume)\W*$", re.I)


def split_steps(text: str) -> List[str]:
    parts = [p.strip(" ,.") for p in _SPLIT.split(text) if p and p.strip(" ,.")]
    steps = [p for p in parts if re.match(rf"^(?:please\s+|can you\s+|could you\s+|jarvis,?\s+)*(?:{_ACTION})\b", p, re.I)]
    return steps if len(steps) >= 2 and len(steps) == len(parts) else []


def is_resume(text: str) -> bool:
    return bool(_RESUME.search(text))


# --- task state ------------------------------------------------------------------

class TaskStore:
    def __init__(self, path: Path = TASK_FILE) -> None:
        self.path = path
        self.task: Optional[Dict[str, Any]] = self._load()

    def _load(self) -> Optional[Dict[str, Any]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.task, indent=1), encoding="utf-8")
        except OSError:
            pass
        _publish(self.task)

    def start(self, goal: str, steps: List[str]) -> None:
        self.task = {"goal": goal, "status": "running", "updated": time.time(),
                     "steps": [{"text": s, "status": "pending", "note": ""} for s in steps]}
        self.save()

    def current_index(self) -> Optional[int]:
        if not self.task:
            return None
        for i, s in enumerate(self.task["steps"]):
            if s["status"] != "done":
                return i
        return None

    def mark(self, i: int, status: str, note: str = "") -> None:
        if self.task and 0 <= i < len(self.task["steps"]):
            self.task["steps"][i].update(status=status, note=note[:120])
            self.task["updated"] = time.time()
            if status == "failed":
                self.task["status"] = "stopped"
            elif self.current_index() is None:
                self.task["status"] = "done"
            self.save()

    def step_done(self, ok: bool, note: str = "") -> None:
        """Called after a confirmed (parked) step ran."""
        if not self.task or self.task.get("status") != "waiting":
            return
        i = self.current_index()
        if i is None:
            return
        self.task["status"] = "running"
        self.mark(i, "done" if ok else "failed", note)

    def active(self) -> bool:
        return bool(self.task and self.task.get("status") == "running" and self.current_index() is not None)

    def resumable(self) -> bool:
        return bool(self.task and self.task.get("status") in ("running", "stopped", "waiting")
                    and self.current_index() is not None)

    def cancel(self) -> None:
        if self.task and self.task.get("status") in ("running", "waiting"):
            self.task["status"] = "cancelled"
            self.save()


TASKS = TaskStore()


def _publish(task: Optional[Dict[str, Any]]) -> None:
    try:
        from openjarvis.pc_control.router import ACTIVITY

        ACTIVITY.plan = [{"text": s["text"], "status": s["status"]} for s in (task or {}).get("steps", [])]
    except Exception:
        pass


# --- planning ----------------------------------------------------------------------

def _groq_allowed() -> bool:
    if not os.environ.get("JARVIS_CODING_API_KEY"):
        return False
    today = _dt.date.today().isoformat()
    try:
        u = json.loads(GROQ_USAGE.read_text())
    except Exception:
        u = {}
    if u.get("date") != today:
        u = {"date": today, "count": 0}
    if u["count"] >= GROQ_DAILY_CAP:
        return False
    u["count"] += 1
    try:
        GROQ_USAGE.write_text(json.dumps(u))
    except OSError:
        pass
    return True


async def _groq_plan(text: str) -> List[str]:
    import httpx

    base = os.environ.get("JARVIS_CODING_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
    model = os.environ.get("JARVIS_CODING_MODEL", "openai/gpt-oss-120b")
    prompt = ("Break this request to a Windows desktop assistant into 2-6 short imperative steps, each one a "
              "single action the assistant can do with tools (open apps or files, find files, browser, media, "
              "windows, system checks). Reply with JSON only: {\"steps\": [\"...\"]}.\nRequest: " + text)
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {os.environ['JARVIS_CODING_API_KEY']}"},
                         json={"model": model, "messages": [{"role": "user", "content": prompt}],
                               "temperature": 0, "max_completion_tokens": 400,
                               "response_format": {"type": "json_object"}})
        r.raise_for_status()
        steps = json.loads(r.json()["choices"][0]["message"]["content"]).get("steps", [])
    return [str(s).strip() for s in steps if str(s).strip()][:6]


async def make_plan(text: str, *, use_cloud: bool = True) -> List[str]:
    steps = split_steps(text)
    n_actions = len(re.findall(rf"\b(?:{_ACTION})\b", text, re.I))
    if use_cloud and len(text.split()) >= 20 and n_actions >= 3 and len(steps) < 3 and _groq_allowed():
        try:
            cloud = await _groq_plan(text)
            if len(cloud) >= 2:
                return cloud
        except Exception:
            pass  # offline / rate limited: local fallback
    return steps


# --- execution ----------------------------------------------------------------------

async def _run_steps(goal: str, *, system: str, turns: List[Dict[str, str]], model: str, ollama: str,
                     session: Any, executor: Any, trace: Any, chat_fn: Any = None,
                     memories: Optional[List[str]] = None, window: Optional[str] = None) -> str:
    from openjarvis.pc_control import context, router

    replies: List[str] = []
    while True:
        i = TASKS.current_index()
        if i is None:
            break
        if TASKS.task["steps"][i]["status"] == "failed" and TASKS.task.get("status") == "stopped":
            break
        step = TASKS.task["steps"][i]["text"]
        TASKS.mark(i, "running")
        router.ACTIVITY.phase(f"step {i + 1}: {step[:40]}")
        before = len(trace.tools)
        # References in a step ("open it") resolve against what earlier steps did.
        res = context.resolve(step, session)
        if res.ambiguous:
            TASKS.mark(i, "failed", "needs clarification")
            replies.append(res.question)
            break
        step_text = context.substitute(step, res)
        block = context.context_block(session, res, memories or [], window=window)
        messages = [{"role": "system", "content": system + ("\n\n" + block if block else "")}] + turns + [{
            "role": "user", "content": f"Overall request: {goal}\nDo only this step now: {step_text}"}]
        reply = await router._action_loop(messages, model=model, ollama=ollama, trace=trace,
                                          session=session, executor=executor, chat_fn=chat_fn,
                                          user_text=step_text)
        new = trace.tools[before:]
        if trace.parked and router.STATE.pending:
            TASKS.mark(i, "waiting")
            TASKS.task["status"] = "waiting"
            TASKS.save()
            replies.append(reply)
            break
        failed = [t for t in new if t["status"] == "failed"]
        if failed:
            TASKS.mark(i, "failed", failed[-1]["note"])
            replies.append(reply)
            rest = len(TASKS.task["steps"]) - i - 1
            if rest:
                replies.append(f"I've stopped there; {rest} step{'s' if rest > 1 else ''} left. Say 'continue' to retry.")
            break
        if not new:
            TASKS.mark(i, "failed", "no action taken")
            replies.append(reply)
            break
        TASKS.mark(i, "done", new[-1]["note"])
        replies.append(reply)
    router.ACTIVITY.phase("done" if TASKS.task and TASKS.task["status"] == "done" else
                          ("waiting for your yes" if router.STATE.pending else "failed"))
    return " ".join(r for r in replies if r).strip()


async def run_plan(goal: str, steps: List[str], **kw: Any) -> str:
    TASKS.start(goal, steps)
    return await _run_steps(goal, **kw)


_LAST_CTX: Dict[str, Any] = {}


async def continue_task(*, model: str, ollama: str, session: Any = None, executor: Any = None,
                        chat_fn: Any = None) -> str:
    from openjarvis.pc_control import router
    from openjarvis.pc_control.context import SESSION

    if not TASKS.task:
        return ""
    session = session if session is not None else SESSION
    system = router.PERSONA + router.SYSTEM
    return await _run_steps(TASKS.task["goal"], system=system, turns=[], model=model, ollama=ollama,
                            session=session, executor=executor, trace=router.Trace(), chat_fn=chat_fn)


async def resume(*, model: str, ollama: str, session: Any = None, executor: Any = None, trace: Any = None,
                 chat_fn: Any = None) -> str:
    if not TASKS.resumable():
        return "There's no unfinished task to pick up, sir."
    i = TASKS.current_index()
    TASKS.task["steps"][i]["status"] = "pending"
    TASKS.task["status"] = "running"
    TASKS.save()
    done = sum(1 for s in TASKS.task["steps"] if s["status"] == "done")
    lead = f"Resuming \"{TASKS.task['goal'][:60]}\" from step {done + 1}. "
    return lead + await continue_task(model=model, ollama=ollama, session=session, executor=executor, chat_fn=chat_fn)
