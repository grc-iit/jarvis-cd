"""Minimal stop entry point invoked by ``jarvis_cd.submit.entry``.

Avoids importing the full CLI, registering all command menus, constructing
unused managers, or loading ``current_pipeline`` before calling ``Pipeline.stop()``.
"""

from __future__ import annotations

import sys

from jarvis_cd.core.config import Jarvis
from jarvis_cd.core.pipeline import Pipeline


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not args[0]:
        print("usage: python -m jarvis_cd.submit.stop <pipeline.yaml>", file=sys.stderr)
        return 2
    jarvis = Jarvis.get_instance()
    if not jarvis.is_initialized():
        print("Error: Jarvis not initialized. Run 'jarvis init' first.", file=sys.stderr)
        return 1
    pipeline = Pipeline()
    pipeline.load_for_stop("yaml", args[0])
    pipeline.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
