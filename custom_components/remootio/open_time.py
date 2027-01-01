"""Keep the duration of a "left open" warning up to date (pure Python).

The device sends one LeftOpen. While the door stays open the same entry of the
list moves through THRESHOLDS; when it closes it gets the exact duration. These
values are only shown: nothing is added to the logs or the database.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .operation_tracker import EVENT_CLOSED, EVENT_LEFT_OPEN

THRESHOLDS = (15, 30, 60, 240, 480, 1440)  # minutes


def seconds_of(op: dict[str, Any]) -> int:
    """How long the door had been open, in seconds (0 if unknown)."""
    return op.get("seconds") or (op.get("minutes") or 0) * 60


def add_operation(operations: list[dict[str, Any]], op: dict[str, Any], limit: int) -> None:
    """Add an operation (newest first), or complete the open warning with a closing."""
    if op["event_type"] == EVENT_CLOSED:
        for old in operations:
            if old.get("open"):
                old["minutes"], old["seconds"] = op.get("minutes"), op.get("seconds")
                old["ended_at"] = op["at"]
                del old["open"]
                return
        return
    stop_counting(operations)  # a newer operation: an old warning is over
    if op["event_type"] == EVENT_LEFT_OPEN and seconds_of(op):
        since = datetime.fromisoformat(op["at"]) - timedelta(seconds=seconds_of(op))
        op = op | {"started_at": since.isoformat(), "open": True}
    operations.insert(0, op)
    del operations[limit:]


def stop_counting(operations: list[dict[str, Any]]) -> bool:
    """The door is no longer open (or we cannot know): freeze the value."""
    changed = False
    for op in operations:
        changed = op.pop("open", None) is not None or changed
    return changed


def advance(operations: list[dict[str, Any]], now: datetime) -> bool:
    """Move an open warning to the last threshold reached. True if it changed."""
    changed = False
    for op in operations:
        if not op.get("open"):
            continue
        elapsed = (now - datetime.fromisoformat(op["started_at"])).total_seconds() / 60
        reached = [m for m in THRESHOLDS if elapsed >= m]
        if reached and reached[-1] * 60 > seconds_of(op):
            op["minutes"], op["seconds"] = reached[-1], reached[-1] * 60
            changed = True
    return changed
