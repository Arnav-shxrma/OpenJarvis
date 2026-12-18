"""Check that state-changing tools really did what they said.

``before(tool, args)`` snapshots the relevant state; ``check(tool, args,
result, snap)`` returns (status, note):

  verified      the change is observable (window appeared/closed, file moved...)
  failed        the tool reported an error, or the change is not observable
  unverifiable  the effect can't be observed (media keys, typing, raw clicks):
                Jarvis may say what it *did*, never that the outcome happened
  read          read-only tool, nothing to verify

A tool returning without an exception is never, by itself, "verified".
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

READ_ONLY = {"list_open_windows", "look_at_screen", "look_through_camera", "system_status",
             "list_controls", "find_files", "read_document", "file_info", "find_duplicates", "recall"}
UNVERIFIABLE = {"media_control", "press_keys", "type_text", "scroll", "mouse_click", "drag",
                "click_on_screen", "coding_task"}

_ERROR_RE = re.compile(
    r"^(no |couldn'?t|could not|i couldn'?t|unknown|bad arguments|failed|error|that name|"
    r"something called|nothing |not found|.*\bfailed:|.* is outside|.* is a system folder|i won'?t)",
    re.I,
)


def looks_failed(result: str) -> bool:
    return bool(_ERROR_RE.match((result or "").strip()))


def _wins():
    from openjarvis.pc_control import winapi

    return winapi.list_windows()


def _matches(w, name: str) -> bool:
    n = name.lower().strip()
    if not n:
        return False
    proc = w.process.lower().removesuffix(".exe")
    words = [x for x in re.split(r"\W+", n) if len(x) > 2] or [n]
    return n in w.title.lower() or n in proc or proc in n.replace(" ", "") or \
        all(x in (w.title.lower() + " " + proc) for x in words)


def _foreground() -> str:
    from openjarvis.pc_control import winapi

    return winapi.foreground_title()


def _poll(cond: Callable[[], bool], timeout: float, step: float = 0.4) -> bool:
    end = time.monotonic() + timeout
    while True:
        if cond():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(step)


def _path(p: Any) -> Optional[Path]:
    if not p:
        return None
    try:
        from openjarvis.pc_control import files

        return files.resolve(str(p))
    except Exception:
        return None


def before(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
    snap: Dict[str, Any] = {}
    try:
        if tool in ("open_app", "open_file", "open_project", "chrome_open"):
            snap["hwnds"] = {w.hwnd for w in _wins()}
        elif tool in ("chrome_tab", "switch_to_window", "window_action", "click_control"):
            snap["fg"] = _foreground()
        elif tool in ("move_file", "rename_file", "delete_file"):
            snap["src"] = _path(args.get("source") or args.get("path"))
        elif tool == "forget":
            from openjarvis.pc_control import memories

            snap["n"] = len(memories.list_facts())
    except Exception:
        pass
    return snap


def check(tool: str, args: Dict[str, Any], result: str, snap: Dict[str, Any],
          *, timeout: float = 6.0) -> Tuple[str, str]:
    if tool in READ_ONLY:
        return ("failed", result[:120]) if looks_failed(result) else ("read", "")
    if looks_failed(result):
        return "failed", result.strip()[:160]
    if tool in UNVERIFIABLE:
        return "unverifiable", "sent; the effect can't be observed directly"
    try:
        return _check(tool, args, result, snap, timeout)
    except Exception as exc:  # a verifier problem is never a success
        return "unverifiable", f"couldn't check ({type(exc).__name__})"


def _check(tool: str, args: Dict[str, Any], result: str, snap: Dict[str, Any], timeout: float) -> Tuple[str, str]:
    a = args
    if tool == "open_app":
        name = str(a.get("name", ""))
        m = re.search(r"Opening (.+?)\.?$", result)
        names = [name] + ([m.group(1)] if m else [])
        old = snap.get("hwnds", set())
        ok = _poll(lambda: any(w.hwnd not in old and any(_matches(w, n) for n in names) for w in _wins()), timeout)
        if ok:
            return "verified", "a new window appeared"
        if any(any(_matches(w, n) for n in names) for w in _wins()):
            return "verified", "it was already open"
        return "failed", f"no {name} window appeared within {timeout:.0f}s"
    if tool == "close_app":
        name = str(a.get("name", ""))
        ok = _poll(lambda: not any(_matches(w, name) for w in _wins()), timeout)
        if ok:
            return "verified", "its windows are gone"
        left = [w.title for w in _wins() if _matches(w, name)]
        return "failed", f"still open: {left[0][:60]}" + (" (it may be asking to save)" if left else "")
    if tool in ("open_file", "open_project"):
        old = snap.get("hwnds", set())
        stem = Path(str(a.get("path") or a.get("name") or "")).stem.lower()
        # A PDF often opens as a tab in an existing browser window: a title
        # containing the file name counts as well as a brand-new window.
        ok = _poll(lambda: any(w.hwnd not in old or (stem and stem in w.title.lower()) for w in _wins()),
                   min(timeout, 3.0), step=0.25)
        return ("verified", "it is open") if ok else ("unverifiable", "asked Windows to open it; no window seen yet")
    if tool == "chrome_open":
        ok = _poll(lambda: any(w.process.lower() == "chrome.exe" for w in _wins()), timeout)
        return ("verified", "Chrome is showing it") if ok else ("failed", "no Chrome window found")
    if tool in ("switch_to_window", "window_action"):
        name = str(a.get("name", ""))
        if tool == "window_action" and str(a.get("action", "")).lower() in ("minimize", "maximize", "restore"):
            return "verified" if "No open window" not in result else "failed", result[:80]
        ok = _poll(lambda: name.lower() in _foreground().lower() or any(
            _matches(w, name) and w.title == _foreground() for w in _wins()), 2.5)
        return ("verified", "it is in front") if ok else ("failed", "it didn't come to the front")
    if tool == "chrome_tab":
        changed = _poll(lambda: _foreground() != snap.get("fg"), 1.5)
        return ("verified", "the tab changed") if changed else ("unverifiable", "key sent; the title didn't change")
    if tool == "click_control":
        return ("verified", "the control accepted the click") if result.startswith(("Clicked", "Double", "Right")) \
            else ("unverifiable", "")
    if tool in ("move_file", "rename_file"):
        src = snap.get("src")
        m = re.search(r" to (.+?)\.?$", result.strip())
        dest = Path(m.group(1)) if m and tool == "move_file" else (src.with_name(str(a.get("new_name"))) if src else None)
        ok = (src is None or not src.exists()) and (dest is None or dest.exists())
        return ("verified", f"now at {dest}") if ok else ("failed", "the file isn't where it should be")
    if tool == "copy_file":
        m = re.search(r" to (.+?)\.?$", result.strip())
        ok = bool(m) and Path(m.group(1)).exists()
        return ("verified", "the copy exists") if ok else ("failed", "the copy isn't there")
    if tool == "create_folder":
        p = _path(a.get("path"))
        return ("verified", "") if p and p.is_dir() else ("failed", "the folder doesn't exist")
    if tool == "delete_file":
        src = snap.get("src")
        return ("verified", "it's in the Recycle Bin") if src and not src.exists() else ("failed", "it's still there")
    if tool == "organize_folder":
        p = _path(a.get("folder") or "Downloads")
        n = int(re.search(r"Organised (\d+)", result).group(1)) if re.search(r"Organised (\d+)", result) else 0
        return ("verified", f"{n} files sorted") if p and p.exists() else ("failed", "")
    if tool == "remember":
        from openjarvis.pc_control import memories

        fact = str(a.get("fact", "")).strip()[:40].lower()
        ok = any(fact in m["text"].lower() for m in memories.list_facts())
        return ("verified", "saved") if ok else ("failed", "not found in memory")
    if tool == "forget":
        from openjarvis.pc_control import memories

        ok = len(memories.list_facts()) < snap.get("n", 10**9)
        return ("verified", "removed") if ok else ("failed", "nothing was removed")
    return "unverifiable", ""


def open_path(path: str) -> str:
    """Open a file or folder with its default app (used by the open_file tool)."""
    from openjarvis.pc_control import files

    p = files.resolve(path)
    if not p.exists():
        return f"No such file or folder: {p}"
    os.startfile(str(p))  # type: ignore[attr-defined]
    return f"Asked Windows to open {p.name}."
