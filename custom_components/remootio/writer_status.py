"""State of the external-log writer, read from status.json (pure Python).

The writer (outside Home Assistant) confirms after every cycle, through
spool_ack.sh, that it has processed the spool up to some position. That
writes ``remootio_events/status/status.json``. The subdirectory is writable by any user
(mode 1777, sticky) while the spool directory above it stays read-only for the
SSH user, so a login with that user cannot delete or alter the spool:

    {"v":1,"acked_at":"2026-11-12T21:10:00Z","offset":16464,"quarantined":0}

This module turns that file into a state. It has no Home Assistant imports so
it can be tested on its own; status_monitor.py does the reading and the
entities.

States:
  ok       the writer confirmed less than MAX_AGE ago
  stale    it did confirm once, but not recently
  missing  no usable status.json (the writer has never confirmed)
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

STATUS_DIR = "status"  # subdirectory of the spool directory (remootio_events/status)
STATUS_FILE = "status.json"
STATUS_VERSION = 1

STATE_OK = "ok"
STATE_STALE = "stale"
STATE_MISSING = "missing"

# The writer runs every 5 minutes; three missed cycles are a problem.
MAX_AGE = timedelta(minutes=15)


def ensure_status_dir(spool_dir: str) -> str:
    """Create ``<spool_dir>/status`` the first time and return its path.

    Mode 1777 (world-writable + sticky): the writer's SSH user may be any user,
    and the sticky bit keeps users from deleting each other's files. The mode
    is set only when the directory is created, so a stricter setup (owner = the
    SSH user, mode 755) is respected afterwards. The explicit chmod is needed
    because mkdir applies the umask. Blocking: call it in an executor thread.
    """
    status_dir = os.path.join(spool_dir, STATUS_DIR)
    os.makedirs(spool_dir, exist_ok=True)
    try:
        os.mkdir(status_dir)
    except FileExistsError:
        return status_dir
    os.chmod(status_dir, 0o1777)
    return status_dir


@dataclass(frozen=True)
class StatusResult:
    """What the writer last reported, and whether it is recent enough."""

    state: str
    acked_at: datetime | None = None
    offset: int | None = None
    quarantined: int = 0
    spool_bytes: int | None = None

    @property
    def pending_bytes(self) -> int | None:
        """Bytes of the spool the writer has not confirmed yet."""
        if self.offset is None or self.spool_bytes is None:
            return None
        return max(self.spool_bytes - self.offset, 0)


def _count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def evaluate(raw: object, now: datetime, spool_bytes: int | None = None) -> StatusResult:
    """Return the state for the parsed content of status.json (or None/garbage)."""
    missing = StatusResult(STATE_MISSING, spool_bytes=spool_bytes)
    if not isinstance(raw, dict) or raw.get("v") != STATUS_VERSION:
        return missing
    offset, quarantined = _count(raw.get("offset")), _count(raw.get("quarantined"))
    try:
        acked_at = datetime.strptime(str(raw.get("acked_at")), "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return missing
    if offset is None or quarantined is None:
        return missing
    acked_at = acked_at.replace(tzinfo=timezone.utc)
    state = STATE_OK if now - acked_at <= MAX_AGE else STATE_STALE
    return StatusResult(state, acked_at, offset, quarantined, spool_bytes)


def minutes_since(result: StatusResult, now: datetime) -> int | None:
    """Whole minutes since the last confirmation, or None if there is none."""
    if result.acked_at is None:
        return None
    return max(int((now - result.acked_at).total_seconds() // 60), 0)


def last_confirmed_text(result: StatusResult) -> str:
    """The time of the last confirmation as text for the repair issue."""
    if result.acked_at is None:
        return "-"
    return result.acked_at.strftime("%Y-%m-%d %H:%M UTC")
