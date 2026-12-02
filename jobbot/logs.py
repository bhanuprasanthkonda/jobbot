"""Size-based rotation for launchd's StandardOutPath/StandardErrorPath log files (S4).
launchd has no native rotation — it just appends forever — so `jobbot run` calls `rotate()`
on both files before doing anything else.

ponytail: fixed `keep` rotated files, checked once per invocation rather than a real
`logging.handlers.RotatingFileHandler` — there's no persistent process to hold one across
launchd's per-invocation processes (one every 3h). Good enough at that cadence; revisit if
disk ever matters.
"""

from __future__ import annotations

from pathlib import Path

MAX_BYTES = 5_000_000
KEEP = 5


def rotate(path: Path, max_bytes: int = MAX_BYTES, keep: int = KEEP) -> None:
    if not path.exists() or path.stat().st_size < max_bytes:
        return
    for i in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i}")
        dst = path.with_name(f"{path.name}.{i + 1}")
        if src.exists():
            src.rename(dst)
    path.rename(path.with_name(f"{path.name}.1"))
