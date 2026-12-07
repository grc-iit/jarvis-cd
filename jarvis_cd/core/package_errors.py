"""How JARVIS reports an exception a package raised.

``{e}`` alone loses the exception's type and where it was raised: a
``KeyError`` reads ``'nprocs'``. :func:`package_error_text` gives
``KeyError: 'nprocs' (at /repo/pkg/pkg.py:57 in start)``, naming the
innermost frame in the package's own directory, and
:func:`log_package_failure` also writes the full traceback to the job's log.
"""

from __future__ import annotations

import os
import traceback
from typing import Any, Mapping, Optional


def _package_frame(
    exc: BaseException, pkg_type: Optional[str]
) -> Optional[traceback.FrameSummary]:
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return None
    parts = str(pkg_type or "").split(".")
    if len(parts) >= 2:
        repo, name = parts[0], parts[-1]
        for frame in reversed(frames):
            path = os.path.normpath(frame.filename).split(os.sep)
            for index in range(len(path) - 1):
                if path[index] == repo and path[index + 1] == name:
                    return frame
    return frames[-1]


def package_error_text(exc: BaseException, pkg_type: Optional[str] = None) -> str:
    """``<Type>: <message> (at <file>:<line> in <function>)`` for one exception."""
    message = str(exc)
    text = f"{type(exc).__name__}: {message}" if message else type(exc).__name__
    frame = _package_frame(exc, pkg_type)
    if frame is not None:
        text += f" (at {frame.filename}:{frame.lineno} in {frame.name})"
    return text


def log_package_failure(
    action: str, pkg_def: Mapping[str, Any], exc: BaseException
) -> str:
    """Log ``Error <action> package <id>: <text>`` and the traceback; return the text."""
    from jarvis_cd.util.logger import logger

    text = package_error_text(exc, pkg_def.get("pkg_type"))
    logger.error(f"Error {action} package {pkg_def.get('pkg_id')}: {text}")
    logger.error(
        "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    )
    return text
