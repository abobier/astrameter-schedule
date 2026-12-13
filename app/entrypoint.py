"""Container entrypoint handling PUID/PGID ownership and privilege drop."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from app.main import main as run_app

DEFAULT_UID = 10001
DEFAULT_GID = 10001


def parse_id(env_name: str, default: int) -> int:
    """Parse a non-negative integer UID/GID from the environment."""
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a non-negative integer, got {raw!r}") from exc
    if value < 0:
        raise ValueError(f"{env_name} must be a non-negative integer, got {raw!r}")
    return value


def ensure_data_permissions(schedule_file: Path, puid: int, pgid: int) -> None:
    """Ensure the schedule data directory and existing files belong to puid:pgid."""
    data_dir = schedule_file.parent
    data_dir.mkdir(parents=True, exist_ok=True)
    os.chown(data_dir, puid, pgid)
    for child in data_dir.iterdir():
        try:
            os.chown(child, puid, pgid)
        except OSError:
            pass


def drop_privileges_and_run() -> int:
    """Adjust /data ownership when started as root, drop to PUID:PGID, then run."""
    if os.geteuid() == 0:
        puid = parse_id("PUID", DEFAULT_UID)
        pgid = parse_id("PGID", DEFAULT_GID)
        schedule_file = Path(os.environ.get("SCHEDULE_FILE", "/data/schedule.json"))
        ensure_data_permissions(schedule_file, puid, pgid)
        if pgid != 0 or puid != 0:
            os.setgroups([])
            os.setgid(pgid)
            os.setuid(puid)
    return run_app()


if __name__ == "__main__":
    sys.exit(drop_privileges_and_run())
