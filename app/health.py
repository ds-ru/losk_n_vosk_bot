from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path


def write_heartbeat(path: Path | str) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")


def heartbeat_age_seconds(path: Path | str) -> float | None:
    target = Path(path)
    try:
        return max(0.0, time.time() - target.stat().st_mtime)
    except OSError:
        return None
