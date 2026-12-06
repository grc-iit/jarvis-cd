"""A stopping application's own end time: ``<runtime>/stop-windows.json``.

A package's ``stop()`` often only asks its application to end, and the
application knows how long a clean end takes (its next checkpoint, a flush
cadence it prints). ``Pkg.stopping_within(seconds, reason)`` says so from
``stop()``. ``Pipeline.stop`` writes each declared window here, in the runtime
snapshot the job entry shares with ``ppl stop``; the entry waits until the
latest one before it signals the pipeline (the job's own time limit still ends
it), and records the windows in ``termination.stop_window``. A package that
says nothing keeps ``scheduler.stop_wait``.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

STOP_WINDOWS_FILE = "stop-windows.json"
MAX_STOP_WINDOW_SECONDS = 86400


def _iso(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch, timezone.utc).replace(microsecond=0)
    return moment.isoformat().replace("+00:00", "Z")


def declared_window(seconds: Any, reason: Any = "") -> Dict[str, Any]:
    """One package's window, from the seconds and reason its ``stop()`` gave."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise TypeError("stopping_within needs a number of seconds")
    within = float(seconds)
    if not within >= 0:
        raise ValueError("stopping_within needs zero or more seconds")
    within = min(within, float(MAX_STOP_WINDOW_SECONDS))
    now = time.time()
    return {
        "within_s": round(within, 3),
        "until": _iso(now + within),
        "until_epoch": round(now + within, 3),
        "declared_at": _iso(now),
        "reason": str(reason or "")[:512],
    }


def write_stop_window(runtime_dir: Optional[Path], pipeline: str, package_id: str,
                      window: Mapping[str, Any]) -> bool:
    """Add one package's window to the file; False when there is no runtime snapshot."""
    if runtime_dir is None or not Path(runtime_dir).is_dir():
        return False
    path = Path(runtime_dir) / STOP_WINDOWS_FILE
    current = read_stop_windows(runtime_dir, pipeline)
    current[str(package_id)] = dict(window)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps({"pipeline": pipeline, "packages": current},
                                    sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)
    return True


def read_stop_windows(runtime_dir: Optional[Path],
                      pipeline: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Every declared window in the runtime (of ``pipeline``, when named), by package id."""
    if runtime_dir is None:
        return {}
    path = Path(runtime_dir) / STOP_WINDOWS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or (pipeline is not None and data.get("pipeline") != pipeline):
        return {}
    packages = data.get("packages")
    if not isinstance(packages, dict):
        return {}
    return {str(key): dict(value) for key, value in packages.items()
            if isinstance(value, dict) and isinstance(value.get("until_epoch"), (int, float))}


def stop_window_summary(windows: Mapping[str, Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """``{until, until_epoch, packages}``: the latest end any package declared."""
    if not windows:
        return None
    latest = max(float(window["until_epoch"]) for window in windows.values())
    return {
        "until": _iso(latest),
        "until_epoch": round(latest, 3),
        "packages": {key: dict(value) for key, value in windows.items()},
    }
