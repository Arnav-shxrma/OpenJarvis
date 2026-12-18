"""System intelligence: CPU, GPU, VRAM, RAM, disk, network, processes.

All read-only. Used by the voice tools ("why is my computer slow?") and by
the reactor's system dashboard (GET /v1/system/stats).
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

import psutil

_lock = threading.Lock()
_net_prev: tuple[float, int, int] | None = None
_nvml_ok: bool | None = None


def _nvml():
    global _nvml_ok
    if _nvml_ok is False:
        return None
    try:
        import pynvml

        if not _nvml_ok:
            pynvml.nvmlInit()
            _nvml_ok = True
        return pynvml
    except Exception:
        _nvml_ok = False
        return None


def gpu_stats() -> list[dict]:
    nv = _nvml()
    if nv is None:
        return []
    out = []
    for i in range(nv.nvmlDeviceGetCount()):
        h = nv.nvmlDeviceGetHandleByIndex(i)
        mem = nv.nvmlDeviceGetMemoryInfo(h)
        util = nv.nvmlDeviceGetUtilizationRates(h)
        try:
            temp = nv.nvmlDeviceGetTemperature(h, nv.NVML_TEMPERATURE_GPU)
        except Exception:
            temp = None
        procs = []
        try:
            for p in nv.nvmlDeviceGetGraphicsRunningProcesses(h) + nv.nvmlDeviceGetComputeRunningProcesses(h):
                used = getattr(p, "usedGpuMemory", None)
                if used:
                    procs.append({"pid": p.pid, "name": _pname(p.pid), "vram_mb": round(used / 2**20)})
        except Exception:
            pass
        name = nv.nvmlDeviceGetName(h)
        out.append({
            "name": name.decode() if isinstance(name, bytes) else name,
            "util_pct": util.gpu,
            "temp_c": temp,
            "vram_used_mb": round(mem.used / 2**20),
            "vram_total_mb": round(mem.total / 2**20),
            "processes": sorted(procs, key=lambda p: -p["vram_mb"])[:5],
        })
    return out


def _pname(pid: int) -> str:
    try:
        return psutil.Process(pid).name()
    except Exception:
        return f"pid {pid}"


def net_rates() -> dict:
    global _net_prev
    c = psutil.net_io_counters()
    now = time.monotonic()
    with _lock:
        prev, _net_prev = _net_prev, (now, c.bytes_sent, c.bytes_recv)
    if prev is None or now - prev[0] <= 0:
        return {"up_kbps": 0.0, "down_kbps": 0.0}
    dt = now - prev[0]
    return {
        "up_kbps": round((c.bytes_sent - prev[1]) / dt / 1024, 1),
        "down_kbps": round((c.bytes_recv - prev[2]) / dt / 1024, 1),
    }


def top_processes(n: int = 8, by: str = "memory") -> list[dict]:
    """Biggest processes, with same-named processes (e.g. chrome.exe) merged."""
    groups: dict[str, dict] = {}
    cores = psutil.cpu_count() or 1
    for p in psutil.process_iter(["name", "memory_info", "cpu_percent"]):
        try:
            name = p.info["name"] or "?"
            if name in ("System Idle Process", "Idle"):
                continue
            g = groups.setdefault(name, {"name": name, "count": 0, "memory_mb": 0.0, "cpu_pct": 0.0})
            g["count"] += 1
            g["memory_mb"] += (p.info["memory_info"].rss if p.info["memory_info"] else 0) / 2**20
            g["cpu_pct"] += (p.info["cpu_percent"] or 0.0) / cores
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    key = "cpu_pct" if by == "cpu" else "memory_mb"
    rows = sorted(groups.values(), key=lambda g: -g[key])[:n]
    for r in rows:
        r["memory_mb"] = round(r["memory_mb"])
        r["cpu_pct"] = round(r["cpu_pct"], 1)
    return rows


_cache: dict[str, Any] = {"at": 0.0, "snap": None}
_sampler: threading.Thread | None = None


def _sample_forever() -> None:
    psutil.cpu_percent(None)
    _prime_cpu()
    n = 0
    while True:
        time.sleep(2.0)
        try:
            prev = _cache["snap"]
            if prev is None or n % 3 == 0:
                snap = _snapshot(6, cpu_interval=None)  # full, incl. the ~1 s process walk
            else:  # cheap refresh (CPU/RAM/GPU/net); keep the last process lists
                vm = psutil.virtual_memory()
                snap = dict(prev, cpu_pct=psutil.cpu_percent(None), ram_pct=vm.percent,
                            ram_used_gb=round((vm.total - vm.available) / 2**30, 1),
                            gpus=gpu_stats(), net=net_rates())
            n += 1
            with _lock:
                _cache.update(at=time.monotonic(), snap=snap)
        except Exception:
            pass


def start_sampler() -> None:
    """Background sampling (every 2 s, ~1% of one core) so answers are instant."""
    global _sampler
    if _sampler is None or not _sampler.is_alive():
        _sampler = threading.Thread(target=_sample_forever, name="jarvis-sysmon", daemon=True)
        _sampler.start()


def snapshot(processes: int = 6, max_age: float = 10.0) -> dict[str, Any]:
    start_sampler()
    with _lock:
        snap, at = _cache["snap"], _cache["at"]
    if snap is not None and time.monotonic() - at <= max_age:
        return snap
    return _snapshot(processes, cpu_interval=0.3)


def _snapshot(processes: int = 6, cpu_interval: float | None = 0.3) -> dict[str, Any]:
    vm = psutil.virtual_memory()
    sysdrive = os.environ.get("SystemDrive", "C:") + "\\"
    disks = []
    for part in psutil.disk_partitions(all=False):
        if "cdrom" in part.opts or not part.fstype:
            continue
        try:
            u = psutil.disk_usage(part.mountpoint)
        except Exception:
            continue
        disks.append({"mount": part.mountpoint, "used_gb": round(u.used / 2**30, 1),
                      "total_gb": round(u.total / 2**30, 1), "pct": u.percent})
    batt = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    return {
        "cpu_pct": psutil.cpu_percent(interval=cpu_interval),
        "cpu_freq_mhz": round(psutil.cpu_freq().current) if psutil.cpu_freq() else None,
        "ram_used_gb": round((vm.total - vm.available) / 2**30, 1),
        "ram_total_gb": round(vm.total / 2**30, 1),
        "ram_pct": vm.percent,
        "gpus": gpu_stats(),
        "disks": disks,
        "system_drive": sysdrive,
        "net": net_rates(),
        "battery": {"pct": batt.percent, "plugged": batt.power_plugged} if batt else None,
        "top_memory": top_processes(processes, "memory"),
        "top_cpu": top_processes(processes, "cpu"),
        "uptime_h": round((time.time() - psutil.boot_time()) / 3600, 1),
    }


def _prime_cpu() -> None:
    # psutil's per-process cpu_percent needs a previous sample to compare to.
    for p in psutil.process_iter():
        try:
            p.cpu_percent(None)
        except Exception:
            pass


def system_report(question: str = "") -> str:
    """Plain-language facts for the model to phrase an answer from."""
    s = snapshot(5)
    lines = [
        f"CPU {s['cpu_pct']:.0f}% busy.",
        f"RAM {s['ram_used_gb']} of {s['ram_total_gb']} GB used ({s['ram_pct']:.0f}%).",
    ]
    for g in s["gpus"]:
        t = f", {g['temp_c']} C" if g["temp_c"] is not None else ""
        lines.append(f"GPU {g['name']}: {g['util_pct']}% busy{t}, VRAM {g['vram_used_mb']} of {g['vram_total_mb']} MB.")
        if g["processes"]:
            lines.append("VRAM users: " + ", ".join(f"{p['name']} {p['vram_mb']} MB" for p in g["processes"]))
    for d in s["disks"]:
        lines.append(f"Disk {d['mount']} {d['pct']:.0f}% full ({d['used_gb']} of {d['total_gb']} GB).")
    lines.append(f"Network: {s['net']['down_kbps']} KB/s down, {s['net']['up_kbps']} KB/s up.")
    lines.append("Most memory: " + ", ".join(
        f"{p['name']}{' x'+str(p['count']) if p['count'] > 1 else ''} {p['memory_mb']} MB" for p in s["top_memory"]))
    lines.append("Most CPU: " + ", ".join(f"{p['name']} {p['cpu_pct']}%" for p in s["top_cpu"]))
    if s["battery"]:
        lines.append(f"Battery {s['battery']['pct']:.0f}%{' (charging)' if s['battery']['plugged'] else ''}.")
    hints = []
    if s["ram_pct"] >= 85:
        hints.append("RAM is nearly full, which causes slowdowns (paging to disk).")
    if s["cpu_pct"] >= 85:
        hints.append("The CPU is near its limit.")
    for d in s["disks"]:
        if d["mount"].upper().startswith(s["system_drive"][:2].upper()) and d["pct"] >= 90:
            hints.append("The system drive is almost full.")
    for g in s["gpus"]:
        if g["temp_c"] and g["temp_c"] >= 85:
            hints.append("The GPU is running hot.")
    if hints:
        lines.append("Likely causes: " + " ".join(hints))
    return "\n".join(lines)
