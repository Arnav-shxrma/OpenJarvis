"""Local power control: shut the whole Jarvis stack down from the web UI.

POST /v1/system/shutdown runs the Stop-Jarvis script (UI, API server and the
Ollama model engine) in a detached process, so it survives the server it stops.

Only honoured for loopback clients that send ``X-Jarvis-Action: shutdown``.
The custom header forces a CORS preflight, so other websites open in the same
browser cannot trigger it with a "simple" cross-site POST.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

power_router = APIRouter(prefix="/v1/system", tags=["system"])

_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _stop_script() -> Path:
    override = os.environ.get("OPENJARVIS_STOP_SCRIPT")
    if override:
        return Path(override)
    # <install>/src/src/openjarvis/server/power_routes.py -> <install>/Stop-Jarvis.ps1
    return Path(__file__).resolve().parents[4] / "Stop-Jarvis.ps1"


@power_router.get("/shutdown")
async def shutdown_available() -> dict:
    script = _stop_script()
    return {"available": sys.platform == "win32" and script.is_file()}


@power_router.post("/shutdown")
async def shutdown(request: Request) -> dict:
    client = request.client.host if request.client else ""
    if client not in _LOOPBACK:
        raise HTTPException(status_code=403, detail="Shutdown is only allowed from this computer")
    if request.headers.get("x-jarvis-action") != "shutdown":
        raise HTTPException(status_code=400, detail="Missing X-Jarvis-Action header")

    script = _stop_script()
    if sys.platform != "win32" or not script.is_file():
        raise HTTPException(status_code=501, detail="Stop script not found")

    # The stop script kills this server's whole process tree, so it must not be
    # part of that tree: `cmd /c start` launches it and exits immediately,
    # orphaning the script (tree kills walk parent PIDs), and breakaway takes
    # it out of any job object the server runs in.
    command = (
        "Start-Sleep -Milliseconds 800; "  # let this response reach the browser
        f"& '{script}' -Quiet"
    )
    # Passed as one string: list-to-command-line quoting would mangle the
    # empty window title that `start` expects as its first quoted argument.
    args = (
        'cmd.exe /c start "" /min powershell.exe -NoProfile -WindowStyle Hidden '
        f'-ExecutionPolicy Bypass -Command "{command}"'
    )
    base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    breakaway = 0x01000000  # CREATE_BREAKAWAY_FROM_JOB
    kwargs = dict(
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        subprocess.Popen(args, creationflags=base | breakaway, **kwargs)
    except OSError:
        # The job doesn't allow breakaway; the orphaning above still applies.
        subprocess.Popen(args, creationflags=base, **kwargs)
    return {"status": "shutting_down"}
