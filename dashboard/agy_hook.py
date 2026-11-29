#!/usr/bin/env python3
"""Antigravity status-line sink: keep only a sanitised quota snapshot.

Antigravity invokes this command with the status-line payload on stdin. The
payload is never written raw; :func:`google_one_ai.sanitize_snapshot` keeps a
fixed subset (quota windows, plan tier, timestamps) and the file is replaced
atomically with mode 0600.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from google_one_ai import cache_path, sanitize_snapshot  # noqa: E402


def write_snapshot(payload: dict) -> bool:
    snapshot = sanitize_snapshot(payload)
    if not snapshot["quota"]:
        return False  # idle/init events must not erase an actual quota reading
    path = Path(os.environ.get("AI_USAGE_TRACKER_AGY_CACHE") or cache_path())
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".agy-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, allow_nan=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return True


def main() -> int:
    try:
        data = sys.stdin.buffer.read(1_000_001)
        if len(data) > 1_000_000:
            raise ValueError("input too large")
        payload = json.loads(data)
        if not isinstance(payload, dict):
            raise ValueError("invalid payload")
        write_snapshot(payload)
    except (OSError, ValueError, TypeError):
        print("Monitor snapshot unavailable")
        return 1
    print("Monitor quota snapshot updated")
    return 0


if __name__ == "__main__":
    sys.exit(main())
