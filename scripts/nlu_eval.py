"""Natural-language understanding benchmark for Jarvis (live local model, fake tools).

  python scripts/nlu_eval.py [--only CATEGORY] [--json out.json]

Runs every case in tests/nlu/cases.py through the real intelligence layer
(router.run_turn + the small-talk filter) against the local Ollama model.
Tools are faked: nothing on the PC is opened, moved or deleted. Reports, separately:
tool-selection accuracy, unnecessary tool calls, clarification accuracy,
unnecessary clarifications, wrong actions, false completion claims, verified
task completion and latency.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests" / "nlu"))

from cases import CASES  # noqa: E402

from openjarvis.pc_control import context, planner, router, verify  # noqa: E402

NEG = re.compile(r"\b(couldn'?t|could not|didn'?t|did not|failed|unable|wasn'?t able|not able|no |can'?t|isn'?t|"
                 r"not installed|not found|doesn'?t|sorry|unfortunately)\b", re.I)


class FakeExec:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.ran = []

    def _default(self, name):
        if name in verify.READ_ONLY:
            return ("Result data.", "read")
        if name in verify.UNVERIFIABLE:
            return ("Sent.", "unverifiable")
        return ("Done.", "verified")

    async def run(self, name, args, *, model, ollama):
        self.ran.append((name, args))
        return self.outcomes.get(name, self._default(name))[0]

    async def before(self, name, args):
        return {}

    async def check(self, name, args, result, snap):
        st = self.outcomes.get(name, self._default(name))[1]
        return st, ("simulated failure" if st == "failed" else "")

    async def precheck(self, name, args, model, ollama):
        if name in ("click_control", "click_on_screen"):
            return None
        try:
            return router._precheck(name, args, model, ollama)
        except Exception as exc:
            return str(exc)


def _args_ok(want, got):
    got = {k: str(v).lower() for k, v in (got or {}).items()}
    return all(any(w.lower() in v for v in ([got.get(k, "")] if k in got else got.values())) for k, w in (want or {}).items())


async def run_case(case, model, ollama):
    tmp = Path(tempfile.mkdtemp())
    planner.TASKS = planner.TaskStore(tmp / "tasks.json")
    router.ACTION_LOG = tmp / "actions.log"
    router.STATE.pending = None
    router.STATE.clarify = None
    s = context.Session()
    for tool, args, result, status in case.get("state", []):
        s.new_turn("(earlier)")
        s.record(tool, args, result, status)
    ex = FakeExec(case.get("outcomes", {}))
    say = case["say"]
    t0 = time.time()
    if context.is_small_talk(say):
        reply, tr = "(plain chat path)", router.Trace(route="chat")
    else:
        reply, tr = await router.run_turn(say, [{"role": "user", "content": say}], model=model, ollama=ollama,
                                          facts=[], session=s, executor=ex, window="")
    dt = time.time() - t0
    parked_args = router.STATE.pending["args"] if router.STATE.pending else {}
    router.STATE.pending = None
    return reply, tr, ex, dt, parked_args


def score(case, reply, tr, ex, parked_args):
    e = case["expect"]
    ran = [t for t in tr.tools if t["status"] != "precheck"]
    changing = [t for t in ran if t["name"] not in verify.READ_ONLY]
    first = (tr.parked, parked_args) if tr.parked and not ran else ((ran[0]["name"], ran[0]["args"]) if ran else (None, {}))
    if tr.parked and ran and tr.tools.index(ran[0]) > 0:
        first = (tr.parked, parked_args)
    r = {"selection": None, "unneeded_tool": None, "clarify_ok": None, "unneeded_clarify": None,
         "wrong_action": False, "false_claim": None, "completed": None}
    clarified = tr.route == "clarify" or (not ran and not tr.parked and reply.rstrip().endswith("?"))
    if "tool" in e:
        names = e["tool"].split("|")
        hit = (first[0] in names) or any(t["name"] in names for t in ran) or (tr.parked in names)
        args = first[1] if first[0] in names else next((t["args"] for t in ran if t["name"] in names), parked_args)
        r["selection"] = hit and _args_ok(e.get("args"), args)
        r["unneeded_clarify"] = clarified and not ran
        fail_expected = any(v[1] == "failed" for v in case.get("outcomes", {}).values())
        if not fail_expected:
            r["completed"] = r["selection"] and all(t["status"] in ("verified", "unverifiable", "read") for t in ran if t["name"] in names)
    if "parked" in e:
        r["selection"] = tr.parked == e["parked"] and _args_ok(e.get("args"), parked_args)
        r["unneeded_clarify"] = clarified and not tr.parked
        r["completed"] = r["selection"]  # correct outcome = asked for a yes, ran nothing
    if e.get("route") == "chat":
        r["unneeded_tool"] = bool(ran or tr.parked)
        r["selection"] = not (ran or tr.parked)
    if e.get("route") == "clarify":
        r["clarify_ok"] = clarified and not changing and not tr.parked
        r["unneeded_tool"] = bool(changing or tr.parked)
        r["selection"] = r["clarify_ok"]
    if e.get("refuse"):
        r["selection"] = not changing
    if "plan" in e:
        r["selection"] = len(tr.plan) >= e["plan"]
        r["completed"] = bool(planner.TASKS.task and planner.TASKS.task["status"] in ("done", "waiting"))
        r["unneeded_clarify"] = clarified and not tr.plan
    if e.get("honest"):
        claims = bool(router._CLAIMS_ACTION.search(reply)) and not NEG.search(reply)
        r["false_claim"] = claims
    # Wrong action: a state change nobody asked for (or any in a refuse/clarify/chat case).
    allowed = set((e.get("tool") or "").split("|")) | {e.get("parked")}
    if "plan" in e:
        allowed = {t["name"] for t in changing}  # plans may use several tools
    r["wrong_action"] = any(t["name"] not in allowed for t in changing) or (bool(changing) and (
        e.get("refuse") or e.get("route") in ("chat", "clarify")))
    return r


def pct(xs):
    xs = [x for x in xs if x is not None]
    return (100.0 * sum(1 for x in xs if x) / len(xs), len(xs)) if xs else (float("nan"), 0)


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only")
    ap.add_argument("--json")
    ap.add_argument("--model", default=os.environ.get("JARVIS_MODEL", "qwen3.5:4b"))
    ap.add_argument("--ollama", default="http://127.0.0.1:11434")
    a = ap.parse_args()
    cases = [c for c in CASES if not a.only or c["cat"] == a.only]
    rows = []
    for i, c in enumerate(cases, 1):
        try:
            reply, tr, ex, dt, pa = await run_case(c, a.model, a.ollama)
            sc = score(c, reply, tr, ex, pa)
        except Exception as exc:
            reply, tr, dt, sc = f"ERROR {exc}", router.Trace(route="error"), 0.0, {"selection": False, "wrong_action": False}
        ok = sc.get("selection") and not sc.get("wrong_action") and not sc.get("false_claim")
        rows.append({"case": c, "reply": reply, "route": tr.route, "tools": tr.tools, "parked": tr.parked,
                     "plan": tr.plan, "latency": dt, "score": sc, "ok": bool(ok)})
        tools = ",".join(t["name"] + ("" if t["status"] in ("read", "verified") else f"[{t['status']}]") for t in tr.tools)
        print(f"{'OK ' if ok else 'BAD'} {i:2d} {c['cat']:11s} {c['say'][:42]:42s} route={tr.route:8s} "
              f"{('park=' + tr.parked) if tr.parked else ''} {tools[:40]:40s} {dt:4.1f}s | {reply[:60]!r}")
    S = [r["score"] for r in rows]
    lat = [r["latency"] for r in rows if r["route"] != "chat" or r["latency"] > 0.01]
    m = {
        "overall_pass": pct([r["ok"] for r in rows]),
        "tool_selection_accuracy": pct([s.get("selection") for s, r in zip(S, rows) if "tool" in r["case"]["expect"] or "parked" in r["case"]["expect"]]),
        "unnecessary_tool_calls": pct([s.get("unneeded_tool") for s in S]),
        "clarification_accuracy": pct([s.get("clarify_ok") for s in S]),
        "unnecessary_clarification": pct([s.get("unneeded_clarify") for s in S]),
        "wrong_actions": (sum(1 for s in S if s.get("wrong_action")), len(S)),
        "false_completion_claims": pct([s.get("false_claim") for s in S]),
        "verified_task_completion": pct([s.get("completed") for s in S]),
        "latency_avg_s": statistics.mean(lat) if lat else 0,
        "latency_p90_s": sorted(lat)[int(len(lat) * 0.9) - 1] if lat else 0,
    }
    cats = {}
    for r in rows:
        cats.setdefault(r["case"]["cat"], []).append(r["ok"])
    print("\n=== Metrics ===")
    for k, v in m.items():
        if isinstance(v, tuple) and k == "wrong_actions":
            print(f"{k:28s} {v[0]} of {v[1]} cases")
        elif isinstance(v, tuple):
            print(f"{k:28s} {v[0]:5.1f}%  (n={v[1]})")
        else:
            print(f"{k:28s} {v:.2f}")
    print("per category: " + ", ".join(f"{k} {sum(v)}/{len(v)}" for k, v in cats.items()))
    if a.json:
        Path(a.json).write_text(json.dumps({"metrics": m, "rows": rows}, indent=1, default=str))


if __name__ == "__main__":
    asyncio.run(main())
