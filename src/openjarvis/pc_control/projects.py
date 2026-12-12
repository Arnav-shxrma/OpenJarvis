"""Find and open the user's coding projects (deterministic, no model).

Sources, newest first: VS Code's own "recently opened" list (state.vscdb), then
folder paths found in memories of category "project". Opens the folder in VS
Code when installed, otherwise in File Explorer.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import urllib.parse
from pathlib import Path
from typing import List, Optional


def _vscode_recent() -> List[Path]:
    db = Path(os.environ.get("APPDATA", "")) / "Code" / "User" / "globalStorage" / "state.vscdb"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1)
        row = con.execute("SELECT value FROM ItemTable WHERE key='history.recentlyOpenedPathsList'").fetchone()
        con.close()
    except Exception:
        return []
    out = []
    for e in json.loads(row[0]).get("entries", []) if row else []:
        uri = e.get("folderUri") or ""
        if uri.startswith("file:///"):
            p = Path(urllib.parse.unquote(uri[8:]).replace("/", "\\"))
            if p.is_dir():
                out.append(p)
    return out


def _memory_projects() -> List[Path]:
    try:
        from openjarvis.pc_control import memories

        out = []
        for f in reversed(memories.list_facts()):
            for m in re.findall(r"[A-Za-z]:\\[^\s,;\"']+", f["text"]):
                p = Path(m.rstrip(".\\"))
                if p.is_dir():
                    out.append(p)
        return out
    except Exception:
        return []


def list_projects() -> List[Path]:
    seen, out = set(), []
    for p in _vscode_recent() + _memory_projects():
        k = str(p).lower()
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def match(name: str) -> tuple[Optional[Path], List[Path]]:
    """(chosen, candidates). Empty name = most recent project."""
    projects = list_projects()
    if not projects:
        return None, []
    n = name.lower().strip()
    if not n or re.fullmatch(r"(my )?(coding |current |last |latest |recent )?(project|code|work|environment|dev(elopment)?( environment)?)", n):
        return projects[0], projects[:3]
    scored = sorted(((difflib.SequenceMatcher(None, n, p.name.lower()).ratio() + (0.5 if n in p.name.lower() else 0), p)
                     for p in projects), key=lambda x: -x[0])
    good = [p for s, p in scored if s >= 0.6]
    if len(good) == 1 or (good and scored[0][0] - scored[1][0] > 0.25):
        return good[0], good
    return None, good or projects[:3]


def _code_cli() -> Optional[str]:
    c = shutil.which("code") or shutil.which("code.cmd")
    if c:
        return c
    for base in (os.environ.get("LOCALAPPDATA", ""), os.environ.get("ProgramFiles", "")):
        exe = Path(base) / ("Programs" if "Local" in base else "") / "Microsoft VS Code" / "Code.exe"
        if exe.exists():
            return str(exe)
    return None


def open_project(name: str = "") -> str:
    chosen, cands = match(name)
    if chosen is None:
        if not cands:
            return ("No projects found: I see no recent VS Code folders. Tell me the folder, or say "
                    "'remember my project is at D:\\path'.")
        return "Couldn't tell which project: " + ", ".join(p.name for p in cands[:4]) + ". Ask the user which one."
    code = _code_cli()
    if code:
        subprocess.Popen([code, str(chosen)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return f"Opening {chosen.name} ({chosen}) in VS Code."
    os.startfile(str(chosen))  # type: ignore[attr-defined]
    return f"Opening {chosen.name} ({chosen}) in File Explorer (VS Code isn't installed)."
