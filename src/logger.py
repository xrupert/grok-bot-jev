from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def log_run(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON line. r2 (Vet M3): never follows a symlink and never blocks on a FIFO or other
    non-regular file; such a row is dropped instead of stalling the gate."""
    record = dict(record)
    record.setdefault("ts", datetime.now(timezone.utc).isoformat())
    line = json.dumps(record, ensure_ascii=False) + "\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
    except OSError:
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return
        os.write(fd, line.encode("utf-8"))
    except OSError:
        return
    finally:
        os.close(fd)
