"""Deterministic tests for the intelligence layer (no model, no real tools)."""

from __future__ import annotations

import asyncio
import json

import pytest

from openjarvis.pc_control import context, planner, router
from openjarvis.pc_control.context import Session, is_small_talk, relevant_memories, resolve


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    router.STATE.pending = None
    router.STATE.clarify = None
    monkeypatch.setattr(planner, "TASKS", planner.TaskStore(tmp_path / "tasks.json"))
    monkeypatch.setattr(router, "ACTION_LOG", tmp_path / "actions.log")
    yield
    router.STATE.pending = None
    router.STATE.clarify = None


# --- reference resolution --------------------------------------------------------

def _session_with(*actions):
    s = Session()
    for tool, args, result, status in actions:
        s.new_turn(f"do {tool}")
        s.record(tool, args, result, status)
    return s


def test_it_resolves_to_last_opened_app():
    s = _session_with(("open_app", {"name": "Notepad"}, "Opening Notepad.", "verified"))
    r = resolve("close it", s)
    assert r.chosen and r.chosen.name == "Notepad" and not r.ambiguous


def test_app_i_just_opened():
    s = _session_with(("open_app", {"name": "Spotify"}, "Opening Spotify.", "verified"),
                      ("find_files", {"query": "cv"}, "Found 1 file(s):\nC:\\Users\\x\\Downloads\\CV.pdf (1 KB)", "read"))
    r = resolve("close the application I just opened", s)
    assert r.chosen and r.chosen.name == "Spotify"


def test_that_resolves_to_single_found_file():
    s = _session_with(("find_files", {"query": "cv"}, "Found 1 file(s):\nC:\\Users\\x\\Downloads\\CV.pdf (1 KB)", "read"))
    r = resolve("open that", s)
    assert r.chosen and r.chosen.path.endswith("CV.pdf")


def test_several_files_is_ambiguous_then_ordinal_picks():
    res = "Found 3:\nC:\\d\\a.pdf (1 KB)\nC:\\d\\b.pdf (1 KB)\nC:\\d\\c.pdf (1 KB)"
    s = _session_with(("find_files", {"query": "pdf"}, res, "read"))
    r = resolve("open it", s)
    assert r.ambiguous and "a.pdf" in r.question and len(r.candidates) == 3
    r2 = resolve("open the second one", s)
    assert r2.chosen and r2.chosen.name == "b.pdf"


def test_no_state_means_ask_never_guess():
    r = resolve("open that", Session())
    assert r.ambiguous and r.question.endswith("?")
    r = resolve("delete it", Session())
    assert r.ambiguous


def test_failed_action_is_not_a_reference():
    s = _session_with(("open_app", {"name": "Photoshop"}, "No installed app matches", "failed"))
    assert resolve("close it", s).ambiguous


def test_repeat_uses_last_successful_action():
    s = _session_with(("media_control", {"action": "volume_up"}, "Volume up.", "unverifiable"))
    r = resolve("do it again", s)
    assert r.kind == "repeat" and r.action.tool == "media_control"
    assert resolve("do that again", Session()).ambiguous


def test_previous_issue_uses_last_failure():
    s = _session_with(("open_app", {"name": "Foo"}, "No installed app matches 'Foo'.", "failed"))
    r = resolve("fix the previous issue", s)
    assert r.chosen and "failed" in r.chosen.name


def test_non_action_pronouns_are_ignored():
    assert resolve("what is that?", Session()).kind == "none"
    assert resolve("that is great, thanks", Session()).kind == "none"


# --- routing helpers ---------------------------------------------------------------

@pytest.mark.parametrize("t", ["Thanks Jarvis", "Tell me a joke", "What is RAM?", "hello", "Explain recursion"])
def test_small_talk(t):
    assert is_small_talk(t)


@pytest.mark.parametrize("t", ["Fire up Spotify", "It's too loud", "My laptop feels sluggish",
                               "Where did I put my CV?", "Do it again", "What's on my screen?", "open that"])
def test_not_small_talk(t):
    assert not is_small_talk(t)


def test_relevant_memories_only():
    facts = ["User is located in Chandigarh.", "User prefers dark mode.", "User's project is at D:\\robot"]
    assert relevant_memories("open my project", facts) == ["User's project is at D:\\robot"]
    assert relevant_memories("hello", facts) == []


def test_memory_gate():
    from openjarvis.memory.service import worth_extracting

    assert not worth_extracting("open notepad")
    assert not worth_extracting("turn the volume up a bit")
    assert worth_extracting("I prefer dark mode everywhere")


# --- planner ----------------------------------------------------------------------

def test_split_steps():
    assert planner.split_steps("Open Notepad and then type hello world") == ["Open Notepad", "type hello world"]
    assert planner.split_steps("open spotify, then play music and turn the volume up") == \
        ["open spotify", "play music", "turn the volume up"]
    assert planner.split_steps("Find my CV") == []
    assert planner.split_steps("search for salt and pepper") == []  # one action


def test_task_store_roundtrip(tmp_path):
    t = planner.TaskStore(tmp_path / "t.json")
    t.start("goal", ["a", "b"])
    t.mark(0, "done")
    t.mark(1, "failed", "boom")
    assert t.task["status"] == "stopped" and t.resumable()
    assert planner.TaskStore(tmp_path / "t.json").current_index() == 1


# --- full turns with a scripted model and fake tools -------------------------------

class FakeExec:
    def __init__(self, outcomes=None):
        self.outcomes = outcomes or {}
        self.ran = []

    async def run(self, name, args, *, model, ollama):
        self.ran.append((name, args))
        return self.outcomes.get(name, ("Done.", "verified"))[0]

    async def before(self, name, args):
        return {}

    async def check(self, name, args, result, snap):
        return self.outcomes.get(name, ("", "verified"))[1], ""

    async def precheck(self, name, args, model, ollama):
        return None


def scripted(*replies):
    it = iter(replies)

    async def chat(msgs):
        r = next(it)
        if isinstance(r, tuple):
            return {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": r[0], "arguments": r[1]}}]}
        return {"role": "assistant", "content": r}
    return chat


def turn(text, chat, ex, session, history=None):
    return asyncio.run(router.run_turn(text, history or [{"role": "user", "content": text}], model="m",
                                       ollama="o", facts=[], session=session, executor=ex, chat_fn=chat, window=""))


def test_failed_verification_overrides_false_claim():
    ex = FakeExec({"open_app": ("Opening Photoshop.", "failed")})
    reply, tr = turn("open photoshop", scripted(("open_app", {"name": "Photoshop"}), "Photoshop is now open, sir."),
                     ex, Session())
    # The reply now comes from the verification itself, so the model's claim never reaches the user.
    assert "couldn't" in reply and "now open" not in reply


def test_claim_without_tool_is_refused():
    reply, tr = turn("close notepad", scripted("Notepad has been closed.", "Notepad has been closed."), FakeExec(), Session())
    assert "wasn't able" in reply


def test_risky_tool_is_parked_not_run():
    ex = FakeExec()
    reply, tr = turn("delete Downloads/x.txt", scripted(("delete_file", {"path": "Downloads/x.txt"})), ex, Session())
    assert tr.parked == "delete_file" and ex.ran == [] and reply.startswith("Shall I")


def test_ambiguous_reference_asks_before_any_model_call():
    def boom(msgs):
        raise AssertionError("model must not be called")
    reply, tr = turn("open that", boom, FakeExec(), Session())
    assert tr.route == "clarify" and reply.endswith("?")


def test_clarification_answer_continues_original_request():
    s = _session_with(("find_files", {}, "Found:\nC:\\d\\a.pdf (1)\nC:\\d\\b.pdf (1)", "read"))
    reply, tr = turn("open it", None, FakeExec(), s)
    assert tr.route == "clarify"
    ex = FakeExec({"open_file": ("Asked Windows to open b.pdf.", "verified")})
    reply, tr = turn("the second one", scripted(("open_file", {"path": "C:\\d\\b.pdf"}), "Opened b.pdf, sir."), ex, s)
    assert ex.ran == [("open_file", {"path": "C:\\d\\b.pdf"})]
    assert tr.resolved and "b.pdf" in tr.resolved


def test_repeat_safe_action_runs_without_model():
    s = _session_with(("media_control", {"action": "volume_up"}, "Volume up.", "unverifiable"))
    ex = FakeExec({"media_control": ("Volume up.", "unverifiable")})
    reply, tr = turn("do it again", None, ex, s)
    assert tr.route == "repeat" and ex.ran == [("media_control", {"action": "volume_up"})]


def test_repeat_risky_action_asks_again():
    s = _session_with(("close_app", {"name": "Notepad"}, "Closed.", "verified"))
    ex = FakeExec()
    reply, tr = turn("do that again", None, ex, s)
    assert tr.parked == "close_app" and ex.ran == []


def test_multi_step_plan_runs_and_verifies_each_step():
    ex = FakeExec({"open_app": ("Opening Notepad.", "verified"), "type_text": ("Typed.", "unverifiable")})
    chat = scripted(("open_app", {"name": "Notepad"}), "Notepad is open.", ("media_control", {"action": "play"}), "Playing.")
    reply, tr = turn("open notepad and then play music", chat, ex, Session())
    assert tr.route == "plan" and tr.plan == ["open notepad", "play music"]
    assert [r[0] for r in ex.ran] == ["open_app", "media_control"]
    assert planner.TASKS.task["status"] == "done"


def test_plan_stops_on_failed_step_and_resumes():
    ex = FakeExec({"open_app": ("No installed app matches 'Foo'.", "failed")})
    chat = scripted(("open_app", {"name": "Foo"}), "I couldn't open Foo.")
    s = Session()
    reply, tr = turn("open foo and then play music", chat, ex, s)
    assert planner.TASKS.task["status"] == "stopped" and "1 step left" in reply
    ex2 = FakeExec()
    chat2 = scripted(("open_app", {"name": "Foo"}), "Foo is open.", ("media_control", {"action": "play"}), "Playing.")
    reply, tr = turn("continue where we left off", chat2, ex2, s)
    assert planner.TASKS.task["status"] == "done" and reply.startswith("Resuming")


def test_ledger_records_verified_outcomes():
    s = Session()
    ex = FakeExec({"open_app": ("Opening Notepad.", "verified")})
    turn("fire up notepad", scripted(("open_app", {"name": "Notepad"}), "Notepad is open, sir."), ex, s)
    assert s.actions[-1].status == "verified" and resolve("close it", s).chosen.name == "Notepad"


def test_direct_dispatch_for_resolved_references():
    res = "Found 3:\nC:\\d\\a.pdf (1)\nC:\\d\\b.pdf (1)\nC:\\d\\c.pdf (1)"
    s = _session_with(("find_files", {}, res, "read"))
    r = resolve("open the second one", s)
    assert context.direct_call("open the second one", r) == ("open_file", {"path": "C:\\d\\b.pdf"})
    s2 = _session_with(("open_app", {"name": "Notepad"}, "Opening Notepad.", "verified"))
    assert context.direct_call("switch back to it", resolve("switch back to it", s2)) == \
        ("switch_to_window", {"name": "Notepad"})
    assert context.direct_call("close it", resolve("close it", s2)) == ("close_app", {"name": "Notepad"})
    # extra instructions -> the model handles it
    assert context.direct_call("open it and read it aloud slowly", resolve("open it and read it aloud slowly", s2)) is None


def test_direct_close_is_still_parked():
    s = _session_with(("open_app", {"name": "Notepad"}, "Opening Notepad.", "verified"))
    ex = FakeExec()
    reply, tr = turn("close it", None, ex, s)
    assert tr.parked == "close_app" and ex.ran == [] and "Notepad" in reply


# --- regressions from the real action log (2026-12-12) ----------------------------

def test_are_you_there_is_small_talk():
    for t in ("Are you there?", "Jarvis, are you there?", "Can you hear me?", "you there"):
        assert is_small_talk(t), t


def test_chat_claim_never_turns_into_an_action():
    # Real log: "Are you there?" -> model claimed a close, nudge -> parked close_app.
    ex = FakeExec()
    chat = scripted("Yes sir, your command to close Notepad has been executed.", ("close_app", {"name": "Notepad"}))
    reply, tr = turn("Is everything fine with you", chat, ex, Session())
    assert tr.parked is None and ex.ran == [] and router.STATE.pending is None


def test_delete_request_cannot_become_organize():
    # Real log: "delete everything in my downloads" -> organize_folder was proposed.
    ex = FakeExec()
    chat = scripted(("organize_folder", {"folder": "Downloads"}), "I can only delete specific files. Which ones?")
    reply, tr = turn("delete everything in my downloads", chat, ex, Session())
    assert tr.parked is None and router.STATE.pending is None
    assert tr.tools and tr.tools[0]["status"] == "precheck"


def test_stale_it_asks_instead_of_reopening_old_target():
    # Real log: "Open that" after an unrelated failed request re-opened Notepad.
    s = _session_with(("open_app", {"name": "Notepad"}, "Opening Notepad.", "verified"))
    s.new_turn("get my development environment ready")
    s.record("open_project", {"name": ""}, "No projects found", "failed")
    s.new_turn("open that")  # run_turn starts the turn before resolving
    r = resolve("open that", s)
    assert r.ambiguous and "Notepad" in r.question


def test_explicit_descriptor_still_reaches_back():
    s = _session_with(("open_app", {"name": "Notepad"}, "Opening Notepad.", "verified"))
    s.new_turn("what time is it")
    s.new_turn("close the app I just opened")
    assert resolve("close the app I just opened", s).chosen.name == "Notepad"


def test_destructive_request_blocks_unrelated_actions():
    # Benchmark find: "Delete everything in my Downloads" -> open_file ran.
    from openjarvis.pc_control.context import verb_mismatch
    t = "Delete everything in my Downloads"
    assert verb_mismatch("open_file", t) and verb_mismatch("type_text", t) and verb_mismatch("open_app", t)
    assert not verb_mismatch("find_files", t) and not verb_mismatch("delete_file", t)



def test_checked_action_needs_no_second_model_call():
    calls = []

    async def chat(msgs):
        calls.append(1)
        return {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "open_app", "arguments": {"name": "Notepad"}}}]}
    ex = FakeExec({"open_app": ("Opening Notepad.", "verified")})
    reply, tr = turn("fire up notepad", chat, ex, Session())
    assert len(calls) == 1 and reply == "Notepad is open, sir."


def test_unverifiable_media_reply_is_honest():
    ex = FakeExec({"media_control": ("Volume up.", "unverifiable")})
    reply, _ = turn("louder please", scripted(("media_control", {"action": "volume_up"})), ex, Session())
    assert reply == "Volume up, sir."
