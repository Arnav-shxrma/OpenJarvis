"""Tests for the Windows desktop additions: wake word, files, memories, risk."""

from __future__ import annotations

import sys

import numpy as np
import pytest

from openjarvis.wake.detector import FRAME, WakeDetector, mentions_jarvis, sounds_like_jarvis
from openjarvis.wake.listener import WakeListener, _Endpointer, speech_gate, strip_wake


# --- wake word -------------------------------------------------------------------

@pytest.mark.parametrize("text", ["Jarvis", "Hey Jarvis, open notepad", "jar vis what time",
                                  "Garvis?", "Charvis play music", "ok jarvis"])
def test_mentions_jarvis_accepts(text):
    assert mentions_jarvis(text)


@pytest.mark.parametrize("text", ["Hey Travis, how are you?", "The service was good",
                                  "Let's harvest the garden", "I bought a jar of honey", "Thank you."])
def test_mentions_jarvis_rejects(text):
    assert not mentions_jarvis(text)


def test_sounds_like_jarvis_length_bounds():
    assert not sounds_like_jarvis("jar")
    assert not sounds_like_jarvis("jarvisssss")


@pytest.mark.parametrize("raw,cmd", [("Hey Jarvis, open Notepad.", "open Notepad."),
                                     ("Jarvis what's the time", "what's the time"),
                                     ("Jarvis.", ""), ("open notepad", "open notepad")])
def test_strip_wake(raw, cmd):
    assert strip_wake(raw) == cmd


def _detector(scores):
    it = iter(scores)
    return WakeDetector(threshold=0.8, scorer=lambda f: next(it), cooldown_s=2.0)


def test_detector_strong_and_cooldown():
    d = _detector([0.9, 0.95, 0.1, 0.9])
    z = np.zeros(FRAME, np.int16)
    assert d.process(z, now=0.0).kind == "strong"
    assert d.process(z, now=0.1) is None  # cooldown
    d.process(z, now=0.2)
    assert d.process(z, now=3.0).kind == "strong"


def test_detector_speaking_needs_higher_score():
    d = _detector([0.85, 0.85])
    z = np.zeros(FRAME, np.int16)
    assert d.process(z, speaking=True, now=0.0) is None
    assert d.process(z, speaking=False, now=5.0).kind == "strong"


def test_endpointer_ends_after_silence():
    ep = _Endpointer(0.001, end_silence_s=0.4, no_speech_s=2.0, max_s=10.0)
    assert all(ep.feed(0.05) is None for _ in range(5))
    results = [ep.feed(0.0) for _ in range(10)]
    assert "done" in results


def test_endpointer_no_speech():
    ep = _Endpointer(0.001, end_silence_s=0.4, no_speech_s=0.5, max_s=10.0)
    results = [ep.feed(0.0) for _ in range(10)]
    assert "no_speech" in results


def test_speech_gate_adapts_to_quiet_mics():
    assert speech_gate(0.0) == pytest.approx(0.0035)
    assert speech_gate(0.01) == pytest.approx(0.035)
    assert speech_gate(1.0) == 0.08


def _run_listener(audio: np.ndarray, transcribe):
    events = []
    lst = WakeListener(transcribe=transcribe,
                       detector_factory=lambda: WakeDetector(scorer=lambda f: 0.0))
    lst.require_subscriber = False
    lst._vad = None  # synthetic tones aren't voices; these tests cover the pipeline logic
    lst._emit = lambda e: events.append(e) if e["type"] != "level" else None
    for i in range(0, audio.size - FRAME, FRAME):
        lst._frames.put(audio[i:i + FRAME])
    lst._next_frame = lambda: lst._frames.get_nowait()
    with pytest.raises(Exception):
        lst._loop(lst._factory())
    return events


def _tone(seconds: float, amp: int = 3000) -> np.ndarray:
    t = np.arange(int(16000 * seconds)) / 16000
    return (np.sin(2 * np.pi * 220 * t) * amp).astype(np.int16)


def test_listener_wakes_on_utterance_starting_with_jarvis():
    audio = np.concatenate([np.zeros(16000, np.int16), _tone(1.2), np.zeros(16000 * 3, np.int16)])
    calls = []

    def transcribe(wav, hint=True):
        calls.append(hint)
        return "Jarvis, open Notepad"

    events = _run_listener(audio, transcribe)
    assert any(e["type"] == "wake" for e in events)
    cmds = [e for e in events if e["type"] == "command"]
    assert cmds and cmds[0]["text"] == "open Notepad"
    assert calls[0] is False  # the wake check never uses the "Jarvis" hint


def test_listener_ignores_other_speech():
    audio = np.concatenate([np.zeros(16000, np.int16), _tone(1.2), np.zeros(16000 * 2, np.int16)])
    events = _run_listener(audio, lambda wav, hint=True: "Hey Travis, how are you?")
    assert not any(e["type"] in ("wake", "command") for e in events)


def test_listener_is_silent_without_subscriber():
    lst = WakeListener(transcribe=lambda w, hint=True: "Jarvis",
                       detector_factory=lambda: WakeDetector(scorer=lambda f: 0.0))
    lst.require_subscriber = True  # opt-in privacy mode (JARVIS_WAKE_REQUIRE_PAGE=1)
    lst._vad = None
    events = []
    lst._emit = lambda e: events.append(e)
    audio = np.concatenate([np.zeros(16000, np.int16), _tone(1.2), np.zeros(16000, np.int16)])
    for i in range(0, audio.size - FRAME, FRAME):
        lst._frames.put(audio[i:i + FRAME])
    lst._next_frame = lambda: lst._frames.get_nowait()
    with pytest.raises(Exception):
        lst._loop(lst._factory())
    assert not any(e["type"] == "wake" for e in events)


# --- files -------------------------------------------------------------------------

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop tools")


@win_only
def test_files_refuse_outside_roots(tmp_path, monkeypatch):
    from openjarvis.pc_control import files

    monkeypatch.setenv("JARVIS_FILE_ROOTS", str(tmp_path))
    with pytest.raises(PermissionError):
        files.resolve("C:/Windows/System32")
    with pytest.raises(PermissionError):
        files.resolve(str(tmp_path.parent))
    assert files.resolve(str(tmp_path / "a.txt")) == (tmp_path / "a.txt").resolve()


@win_only
def test_files_move_never_overwrites_and_organize(tmp_path, monkeypatch):
    from openjarvis.pc_control import files

    monkeypatch.setattr(files, "_UNDO", tmp_path / "undo.log")
    tmp_path = tmp_path / "work"
    tmp_path.mkdir()
    monkeypatch.setenv("JARVIS_FILE_ROOTS", str(tmp_path))
    (tmp_path / "a.txt").write_text("1")
    (tmp_path / "dest").mkdir()
    (tmp_path / "dest" / "a.txt").write_text("existing")
    files.move_path(str(tmp_path / "a.txt"), str(tmp_path / "dest"))
    assert (tmp_path / "dest" / "a.txt").read_text() == "existing"
    assert (tmp_path / "dest" / "a (2).txt").read_text() == "1"

    (tmp_path / "pic.png").write_bytes(b"x")
    (tmp_path / "doc.pdf").write_bytes(b"x")
    assert "2 files" in files.describe_organize(str(tmp_path))
    files.organize_folder(str(tmp_path))
    assert (tmp_path / "Images" / "pic.png").exists()
    assert (tmp_path / "Documents" / "doc.pdf").exists()


@win_only
def test_find_duplicates(tmp_path, monkeypatch):
    from openjarvis.pc_control import files

    monkeypatch.setenv("JARVIS_FILE_ROOTS", str(tmp_path))
    data = b"z" * 20000
    (tmp_path / "x.bin").write_bytes(data)
    (tmp_path / "y.bin").write_bytes(data)
    (tmp_path / "z.bin").write_bytes(b"q" * 20000)
    out = files.find_duplicates(str(tmp_path))
    assert "1 sets" in out and "x.bin" in out and "z.bin" not in out


# --- memories ---------------------------------------------------------------------

def test_memories_crud(tmp_path, monkeypatch):
    from openjarvis.memory.store import LocalFactStore
    from openjarvis.pc_control import memories

    path = tmp_path / "facts.jsonl"
    monkeypatch.setattr(memories, "_store", lambda: LocalFactStore(path))
    memories.add_fact("Prefers dark mode", "preference")
    memories.add_fact("Working on a robotics project", "project")
    facts = memories.list_facts()
    assert [f["category"] for f in facts] == ["preference", "project"]
    assert memories.search("robotics")[0]["text"].startswith("Working")
    assert memories.edit_fact(0, "Prefers light mode", expected_text="Prefers dark mode")
    assert not memories.delete_fact(0, expected_text="stale text")
    assert "Forgot" in memories.forget("robotics")
    assert [f["text"] for f in memories.list_facts()] == ["Prefers light mode"]


# --- permission levels ------------------------------------------------------------

@win_only
def test_risk_levels():
    from openjarvis.pc_control import desktop

    assert not desktop.is_risky("system_status", {})
    assert not desktop.is_risky("find_files", {"query": "x"})
    assert not desktop.is_risky("click_control", {"target": "Play", "_label": "Play"})
    assert desktop.is_risky("click_control", {"target": "send", "_label": "Send message"})
    for name in ("delete_file", "move_file", "organize_folder", "click_on_screen", "forget", "drag"):
        assert desktop.is_risky(name, {})


def test_speaking_flag_expires():
    lst = WakeListener(transcribe=None, detector_factory=lambda: WakeDetector(scorer=lambda f: 0.0))
    lst.set_speaking(True, ttl=-1.0)  # already expired (Windows clock ticks are ~15 ms)
    assert lst.is_speaking is False  # a page that never says "done" can't keep Jarvis deaf


def test_strip_wake_handles_misheard_hey():
    assert strip_wake("K Jarvis Open Notepad") == "Open Notepad"
    assert strip_wake("A Jarvis, what time is it") == "what time is it"
    assert strip_wake("open the jar of honey") == "open the jar of honey"


def test_vad_rejects_typing_and_accepts_voice_onset():
    """Real Silero VAD: keyboard clicks are not speech."""
    lst = WakeListener(transcribe=None, detector_factory=lambda: WakeDetector(scorer=lambda f: 0.0))
    if lst._vad is None:
        pytest.skip("VAD model unavailable")
    rng = np.random.default_rng(0)
    clicks = rng.normal(0, 40, 16000 * 2)
    for i in rng.integers(0, clicks.size - 200, 16):
        clicks[i:i + 200] += rng.normal(0, 2500, 200) * np.exp(-np.arange(200) / 40)
    clicks = clicks.astype(np.int16)
    from openjarvis.wake.detector import rms
    hits = sum(lst._is_speech(clicks[i:i + FRAME], rms(clicks[i:i + FRAME])) for i in range(0, clicks.size - FRAME, FRAME))
    assert hits <= 2


def test_unclaimed_command_is_handled_by_server(monkeypatch):
    import asyncio as aio
    from types import SimpleNamespace

    from openjarvis.server import wake_routes as wr

    ran = []

    async def fake_headless(app, lst, text):
        ran.append(text)

    monkeypatch.setattr(wr, "_run_headless", fake_headless)
    monkeypatch.setattr(wr, "ACK_WAIT_S", 0.05)
    app = SimpleNamespace(state=SimpleNamespace(wake_pending={}))

    async def scenario():
        # 1) nobody claims it -> server handles it
        app.state.wake_pending["a"] = "waiting"
        await wr._maybe_handle_here(app, None, {"id": "a", "text": "open notepad"})
        # 2) a page claims it in time -> server leaves it alone
        app.state.wake_pending["b"] = "waiting"
        task = aio.create_task(wr._maybe_handle_here(app, None, {"id": "b", "text": "close it"}))
        app.state.wake_pending["b"] = "page"
        await task

    aio.run(scenario())
    assert ran == ["open notepad"]
    assert app.state.wake_pending == {}
