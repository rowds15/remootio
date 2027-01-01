"""One entry point for recording a key change, whatever the log mode is.

* external: a declaration line in the spool (for the external writer).
* sqlite:   a row in the local key history.
* none:     nothing (only the key map changes).

Raises ``ValueError`` (a refused value, stable code) or ``RuntimeError`` (the
recorder is not available): in both cases the caller must leave the key map
untouched, so the map never gets ahead of what was recorded.
"""
from __future__ import annotations

from typing import Any

from .const import (
    DATA_EVENT_LOG,
    DATA_KEY_HISTORY,
    MODE_EXTERNAL,
    MODE_SQLITE,
    log_mode,
)


def record_change(
    hass: Any,
    entry: Any,
    key_nr: int,
    action: str,
    name: str | None = None,
    reason: str | None = None,
    source: str = "user",
) -> None:
    """Record a key change in the active log, if any."""
    mode = log_mode(entry.options)
    if mode == MODE_EXTERNAL:
        collector = hass.data.get(DATA_EVENT_LOG, {}).get(entry.entry_id)
        if collector is None:
            raise RuntimeError("event_log_unavailable")
        collector.declare_key(key_nr, action, name, reason)
    elif mode == MODE_SQLITE:
        history = hass.data.get(DATA_KEY_HISTORY, {}).get(entry.entry_id)
        if history is None:
            raise RuntimeError("event_log_unavailable")
        history.record(key_nr, action, name, reason, source)
