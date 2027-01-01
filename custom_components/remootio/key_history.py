"""Local history of key changes in a SQLite file (log mode "sqlite").

Stores only key changes (added, renamed, reassigned, removed), never door
operations. It is a management history, not tamper-proof evidence: the file
lives inside Home Assistant and anyone with access to it can edit it. UPDATE
and DELETE are blocked by triggers only to avoid accidents.

Uses only the standard library. Writes go through a queue and a background
task (like the event log), so nothing blocks the event loop.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .event_log import (
    DECLARATION_ACTIONS,
    DECLARATION_REASONS,
    SPOOL_DIR,
    STOP_TIMEOUT,
    RETRY_SECONDS,
    validate_name,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

HISTORY_FILE = "key_history.sqlite"

SOURCES = ("user", "device")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS key_changes (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  decl_id      TEXT    NOT NULL UNIQUE,
  key_nr       INTEGER NOT NULL CHECK (key_nr BETWEEN 0 AND 255),
  action       TEXT    NOT NULL CHECK (action IN ('add','rename','reassign','remove')),
  name         TEXT,
  reason       TEXT    CHECK (reason IN ('mistake_correction','name_change')),
  effective_at TEXT    NOT NULL,
  source       TEXT    NOT NULL CHECK (source IN ('user','device'))
);
CREATE TRIGGER IF NOT EXISTS key_changes_no_update BEFORE UPDATE ON key_changes
BEGIN SELECT RAISE(ABORT, 'key_changes is append only'); END;
CREATE TRIGGER IF NOT EXISTS key_changes_no_delete BEFORE DELETE ON key_changes
BEGIN SELECT RAISE(ABORT, 'key_changes is append only'); END;
"""

_INSERT = (
    "INSERT OR IGNORE INTO key_changes "
    "(decl_id, key_nr, action, name, reason, effective_at, source) VALUES (?,?,?,?,?,?,?)"
)


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class KeyHistory:
    """Queue key changes and append them to the SQLite file."""

    def __init__(self, hass: HomeAssistant, path: str | None = None, clock=None) -> None:
        self._hass = hass
        self._path = path or hass.config.path(SPOOL_DIR, HISTORY_FILE)
        self._now = clock or (lambda: datetime.now(timezone.utc))
        self._queue: asyncio.Queue[tuple] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._stopped = False

    def _prepare(self) -> None:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        with contextlib.closing(sqlite3.connect(self._path)) as conn:
            conn.executescript(_SCHEMA)
            conn.commit()

    async def async_start(self) -> None:
        await self._hass.async_add_executor_job(self._prepare)
        self._task = self._hass.async_create_background_task(
            self._run(), "remootio_key_history"
        )

    async def async_stop(self) -> None:
        self._stopped = True
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=STOP_TIMEOUT)
        except asyncio.TimeoutError:
            _LOGGER.warning("%d key changes not saved when stopping", self._queue.qsize())
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    def record(
        self,
        key_nr: int,
        action: str,
        name: str | None = None,
        reason: str | None = None,
        source: str = "user",
    ) -> str:
        """Validate a key change and queue it. Return its id.

        Same checks as the external log (``EventLogCollector.declare_key``) and
        the same error codes, so the callers handle both alike. Never blocks.
        """
        if self._stopped:
            raise RuntimeError("key history is stopped")
        if isinstance(key_nr, bool) or not isinstance(key_nr, int) or not 0 <= key_nr <= 255:
            raise ValueError("invalid_key_nr")
        if action not in DECLARATION_ACTIONS:
            raise ValueError("invalid_action")
        clean = None if action == "remove" else validate_name(name)
        if action == "rename":
            if reason not in DECLARATION_REASONS:
                raise ValueError("invalid_reason")
        elif reason is not None:
            raise ValueError("reason_not_applicable")
        if source not in SOURCES:
            raise ValueError("invalid_source")
        decl_id = uuid.uuid4().hex
        self._queue.put_nowait(
            (decl_id, key_nr, action, clean, reason,
             _stamp(self._now()), source)
        )
        return decl_id

    def _append(self, rows: list[tuple]) -> None:
        with contextlib.closing(sqlite3.connect(self._path)) as conn:
            conn.executemany(_INSERT, rows)
            conn.commit()

    async def _run(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < 200 and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            while True:
                try:
                    await self._hass.async_add_executor_job(self._append, batch)
                    break
                except Exception:  # disk full, locked file...: keep and retry
                    _LOGGER.exception("Could not write the key history (%d rows), retrying", len(batch))
                    await asyncio.sleep(RETRY_SECONDS)
            for _ in batch:
                self._queue.task_done()
