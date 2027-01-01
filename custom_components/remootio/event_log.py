"""Event log for Remootio: normalizes device events and key declarations into a JSONL spool.

Every device event (listener and command connection) is normalized,
deduplicated by (boot_id, cnt) and appended to a local JSONL file. A separate
writer (outside Home Assistant) later moves the lines into an external
database. This module uses neither the network nor the database and imports
nothing from Home Assistant at runtime.

The spool holds two kinds of line. Both go through the same queue and the same
writer task, so their order in the file is the order in which they happened:

1. Device events (no ``kind`` field). Fields:
       v, tier, source, boot_id, cnt, t100ms, event_type, door_state,
       key_nr, key_type, via, raw, ha_received[, notes]
   The fields of the ``INSERT`` into ``reg.events`` are: tier, source, boot_id,
   cnt, t100ms, event_type, door_state, key_nr, key_type, via, raw.
   ``ha_received`` and ``notes`` are informational (they do not go to the DB).

2. Key declarations (``"kind": "key_declaration"``), created with
   ``EventLogCollector.declare_key``. Fields:
       v, kind, decl_id, key_nr, action, name, reason, ha_received
   ``ha_received`` is the moment the user confirmed the change and becomes the
   ``effective_at`` of the key ledger row.

3. Log mode changes (``"kind": "log_mode"``), created with
   ``EventLogCollector.mark_mode`` or ``append_mode_mark``. Fields:
       v, kind, decl_id, from, to, ha_received
   ``from`` and ``to`` are one of none, sqlite, external. They tell the external
   database why there is a gap in what it received.

``boot_id`` criterion (documented in the Remootio API: the ``cnt`` counter
restarts at 0 when the device restarts and a ``Restart`` event is sent):
  - a ``Restart`` with cnt 0 opens a new boot;
  - an event whose ``cnt`` drops by NEW_BOOT_CNT_DROP or more while the device
    clock ``t100ms`` also drops opens a new boot, flagged ``boot_inferred``
    in ``notes`` (the Restart event may never arrive: it did not on 2026-12-03);
  - the first event seen with no known boot opens one;
  - any other case belongs to the current boot (and is flagged in ``notes`` if
    the counter goes backwards or jumps).
``boot_id`` is the estimated boot instant (reception time minus t100ms/10, UTC,
whole seconds), fixed the first time the boot is seen.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import unicodedata
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

SPOOL_DIR = "remootio_events"
SPOOL_FILE = "spool.jsonl"
SPOOL_VERSION = 1
# State and dedup window are rebuilt from the last N lines (of any kind).
TAIL_LINES = 1000
BATCH_MAX = 200
RETRY_SECONDS = 5
STOP_TIMEOUT = 10

KIND_KEY_DECLARATION = "key_declaration"
KIND_LOG_MODE = "log_mode"
LOG_MODES = ("none", "sqlite", "external")
# These values are defined by the key ledger schema (reg.key_ledger.action and
# reg.declara_clau) and must match it exactly.
DECLARATION_ACTIONS = ("add", "rename", "reassign", "remove")
DECLARATION_REASONS = ("mistake_correction", "name_change")
NAME_MAX_LENGTH = 60

# Literal that the writer recognises as "no boot known" (it quarantines it).
UNKNOWN_BOOT = "unknown"

# The device keeps its last 100 events and resends them after a reconnection, so a
# replayed event is never more than 99 counts behind the newest one seen. A counter
# that drops by this much (together with the device clock) is a restart whose
# Restart event never reached us.
NEW_BOOT_CNT_DROP = 100


def boot_id_from(now: datetime, t100ms: int) -> str:
    """Return the estimated boot instant (UTC, whole seconds) as an identifier."""
    boot = now - timedelta(milliseconds=t100ms * 100)
    return boot.strftime("%Y%m%dT%H%M%SZ")


def serialize_raw(event: dict) -> str:
    """Return the event as compact ASCII JSON without '|', CR or LF."""
    return json.dumps(event, ensure_ascii=True, separators=(",", ":")).replace(
        "|", "\\u007c"
    )


def validate_name(name: object) -> str:
    """Return the stripped holder name, or raise ValueError("invalid_name").

    Same rules as the database: not empty, at most NAME_MAX_LENGTH characters,
    no control characters and no '|'.
    """
    if not isinstance(name, str):
        raise ValueError("invalid_name")
    clean = name.strip()
    if (
        not clean
        or len(clean) > NAME_MAX_LENGTH
        or any(char == "|" or unicodedata.category(char) == "Cc" for char in clean)
    ):
        raise ValueError("invalid_name")
    return clean


def _stamp(moment: datetime) -> str:
    """Format a UTC datetime with millisecond precision and a trailing 'Z'."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _mode_record(from_mode: str, to_mode: str, moment: datetime) -> dict[str, Any]:
    """Build the spool line of a log mode change (raises ValueError if invalid)."""
    if from_mode not in LOG_MODES or to_mode not in LOG_MODES or from_mode == to_mode:
        raise ValueError("invalid_mode")
    return {
        "v": SPOOL_VERSION,
        "kind": KIND_LOG_MODE,
        "decl_id": uuid.uuid4().hex,
        "from": from_mode,
        "to": to_mode,
        "ha_received": _stamp(moment),
    }


def append_mode_mark(
    path: str,
    from_mode: str,
    to_mode: str,
    must_exist: bool,
    now: datetime | None = None,
) -> bool:
    """Append a log mode change to the spool without a collector (blocking).

    Used when there is no collector: entering the external mode, or changing
    between "none" and "sqlite". With ``must_exist`` nothing is written if the
    spool does not exist (so someone who never used the external log does not
    get a file). Returns whether a line was written.
    """
    record = _mode_record(from_mode, to_mode, now or datetime.now(timezone.utc))
    if must_exist and not os.path.exists(path):
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    line = json.dumps(record, ensure_ascii=True, separators=(",", ":"))
    with open(path, "ab") as handle:
        handle.write((line + "\n").encode("ascii"))
        handle.flush()
        os.fsync(handle.fileno())
    return True


class EventLogCollector:
    """Collect device events and key declarations into the local spool."""

    def __init__(
        self,
        hass: HomeAssistant,
        path: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._hass = hass
        self._path = path or hass.config.path(SPOOL_DIR, SPOOL_FILE)
        self._now = clock or (lambda: datetime.now(timezone.utc))
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._stopped = False
        # State, rebuilt from the spool tail at start.
        self._boot_id: str | None = None
        self._open_restart_t100: int | None = None
        self._last_cnt: int | None = None
        self._last_t100: int | None = None
        self._seen: dict[tuple[str, int], tuple[int, str | None]] = {}
        self._seen_order: deque[tuple[str, int]] = deque()

    # ------------------------------------------------------------------ state

    def _is_new_boot(self, cnt: int, t100: int, etype: str | None) -> bool:
        """Tell a restart whose Restart event was missed from a replay or reordering.

        Both the event counter and the device clock must go back, and the counter
        by at least NEW_BOOT_CNT_DROP (more than the device can replay). An event
        already seen in the current boot is a duplicate, never a restart.
        """
        if self._boot_id is None or self._last_cnt is None or self._last_t100 is None:
            return False
        if self._seen.get((self._boot_id, cnt)) == (t100, etype):
            return False
        return self._last_cnt - cnt >= NEW_BOOT_CNT_DROP and t100 < self._last_t100

    def _remember(self, boot_id: str, cnt: int, t100: int, etype: str | None) -> None:
        key = (boot_id, cnt)
        if key not in self._seen:
            self._seen_order.append(key)
            if len(self._seen_order) > TAIL_LINES:
                self._seen.pop(self._seen_order.popleft(), None)
        self._seen[key] = (t100, etype)

    def _prepare(self) -> None:
        """Create the spool directory and rebuild the state (executor thread)."""
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        if not os.path.exists(self._path):
            return
        tail: deque[str] = deque(maxlen=TAIL_LINES)
        with open(self._path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                tail.append(line)
        file_boot: str | None = None
        for line in tail:
            try:
                rec = json.loads(line)
                if isinstance(rec, dict) and "kind" in rec:
                    continue  # key declarations carry no event state
                boot, cnt, t100 = rec["boot_id"], rec["cnt"], rec["t100ms"]
            except (ValueError, KeyError, TypeError):
                _LOGGER.warning("Invalid spool line ignored while loading the state")
                continue
            etype = rec.get("event_type")
            if boot != file_boot:
                # The boot written in the file changed: take it as it is.
                file_boot = boot
                self._boot_id = boot
                self._open_restart_t100 = None
                self._last_cnt = None
                self._last_t100 = None
            elif isinstance(cnt, int) and isinstance(t100, int) and self._is_new_boot(cnt, t100, etype):
                # Lines written before restarts were inferred keep the old boot in
                # the file: apply the same rule here so the state is the same.
                try:
                    moment = datetime.strptime(
                        rec["ha_received"], "%Y-%m-%dT%H:%M:%S.%fZ"
                    ).replace(tzinfo=timezone.utc)
                except (ValueError, KeyError, TypeError):
                    moment = None
                if moment is not None:
                    self._boot_id = boot_id_from(moment, t100)
                    self._open_restart_t100 = None
                    self._last_cnt = None
                    self._last_t100 = None
            if etype == "Restart" and cnt == 0:
                self._open_restart_t100 = t100
            if isinstance(cnt, int):
                self._last_cnt = cnt if self._last_cnt is None else max(self._last_cnt, cnt)
                if isinstance(t100, int):
                    self._last_t100 = t100 if self._last_t100 is None else max(self._last_t100, t100)
                    self._remember(self._boot_id, cnt, t100, etype)

    # ------------------------------------------------------------- life cycle

    async def async_start(self) -> None:
        """Load the state and start the background writer."""
        await self._hass.async_add_executor_job(self._prepare)
        self._task = self._hass.async_create_background_task(
            self._run(), "remootio_event_log_spool"
        )

    async def async_stop(self) -> None:
        """Flush the queue and stop the writer."""
        self._stopped = True
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=STOP_TIMEOUT)
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "%d spool lines not saved when stopping the event log",
                self._queue.qsize(),
            )
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    # ----------------------------------------------------------------- intake

    def handle(self, event: dict, source: str) -> None:
        """Normalize one device event and queue it. Never blocks."""
        if self._stopped:
            return
        now = self._now()
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        cnt, t100, etype = event.get("cnt"), event.get("t100ms"), event.get("type")
        notes: list[str] = []

        # The note codes below are written to the spool as they are and the
        # external writer may act on them: keep them stable.
        valid = isinstance(cnt, int) and isinstance(t100, int)
        if not valid:
            notes.append("missing_cnt_or_t100ms")
            _LOGGER.warning("Event without integer cnt/t100ms: %s", serialize_raw(event))
        else:
            if etype == "Restart" and cnt == 0:
                if self._boot_id is None or self._open_restart_t100 != t100:
                    self._boot_id = boot_id_from(now, t100)
                    self._open_restart_t100 = t100
                    self._last_cnt = None
                    self._last_t100 = None
                # else: resend of the Restart that opened the current boot
            elif self._boot_id is None:
                self._boot_id = boot_id_from(now, t100)
                self._open_restart_t100 = None
            elif self._is_new_boot(cnt, t100, etype):
                # The device restarted and its Restart event never reached us.
                notes.append(f"boot_inferred:last_{self._last_cnt}")
                _LOGGER.warning(
                    "Device restart inferred (last cnt %s, received cnt %s with a lower "
                    "device clock): new boot",
                    self._last_cnt, cnt,
                )
                self._boot_id = boot_id_from(now, t100)
                self._open_restart_t100 = None
                self._last_cnt = None
                self._last_t100 = None

            previous = self._seen.get((self._boot_id, cnt))
            if previous is not None:
                if previous == (t100, etype):
                    _LOGGER.debug("Duplicate event dropped: cnt %s", cnt)
                    return
                notes.append(f"cnt_reused:{previous[0]}/{previous[1]}")
                _LOGGER.warning(
                    "cnt %s repeated with different data (t100ms %s/%s, type %s/%s)",
                    cnt, previous[0], t100, previous[1], etype,
                )
            if self._last_cnt is not None:
                if cnt > self._last_cnt + 1:
                    notes.append(f"cnt_gap:expected_{self._last_cnt + 1}")
                    _LOGGER.warning(
                        "cnt jump: expected %d, received %d", self._last_cnt + 1, cnt
                    )
                elif cnt < self._last_cnt:
                    notes.append(f"cnt_backwards:last_{self._last_cnt}")
                    _LOGGER.warning(
                        "cnt went backwards without a Restart: last %d, received %d",
                        self._last_cnt, cnt,
                    )
            self._remember(self._boot_id, cnt, t100, etype)
            self._last_cnt = cnt if self._last_cnt is None else max(self._last_cnt, cnt)
            self._last_t100 = t100 if self._last_t100 is None else max(self._last_t100, t100)

        record: dict[str, Any] = {
            "v": SPOOL_VERSION,
            "tier": "A",
            "source": source,
            "boot_id": self._boot_id if self._boot_id is not None else UNKNOWN_BOOT,
            "cnt": cnt if valid else None,
            "t100ms": t100 if valid else None,
            "event_type": etype,
            "door_state": event.get("state"),
            "key_nr": data.get("keyNr"),
            "key_type": data.get("keyType"),
            "via": data.get("via"),
            "raw": serialize_raw(event),
            "ha_received": _stamp(now),
        }
        if notes:
            record["notes"] = notes
        self._queue.put_nowait(
            json.dumps(record, ensure_ascii=True, separators=(",", ":"))
        )

    def declare_key(
        self,
        key_nr: int,
        action: str,
        name: str | None = None,
        reason: str | None = None,
    ) -> str:
        """Validate a key declaration and queue it. Return its ``decl_id``.

        Never blocks: the line is written to the spool (with fsync) by the
        background task, in order with the device events.

        Raises ``ValueError`` with a stable code (``invalid_key_nr``,
        ``invalid_action``, ``invalid_name``, ``invalid_reason``,
        ``reason_not_applicable``) so the caller can show a translated error,
        and ``RuntimeError`` if the event log is already stopped. The checks
        repeat the ones of the database, so a bad line is refused here instead
        of landing in the writer's quarantine.
        """
        if self._stopped:
            raise RuntimeError("event log is stopped")
        if isinstance(key_nr, bool) or not isinstance(key_nr, int) or not 0 <= key_nr <= 255:
            raise ValueError("invalid_key_nr")
        if action not in DECLARATION_ACTIONS:
            raise ValueError("invalid_action")
        clean_name = None if action == "remove" else validate_name(name)
        if action == "rename":
            if reason not in DECLARATION_REASONS:
                raise ValueError("invalid_reason")
        elif reason is not None:
            raise ValueError("reason_not_applicable")

        decl_id = uuid.uuid4().hex
        record = {
            "v": SPOOL_VERSION,
            "kind": KIND_KEY_DECLARATION,
            "decl_id": decl_id,
            "key_nr": key_nr,
            "action": action,
            "name": clean_name,
            "reason": reason,
            "ha_received": _stamp(self._now()),
        }
        self._queue.put_nowait(
            json.dumps(record, ensure_ascii=True, separators=(",", ":"))
        )
        return decl_id

    def mark_mode(self, from_mode: str, to_mode: str) -> str:
        """Queue a log mode change (used when leaving the external mode).

        Goes through the same queue as the events, so the order in the spool is
        the order in which things happened. Raises ``ValueError`` or
        ``RuntimeError`` like ``declare_key``. Returns the mark id.
        """
        if self._stopped:
            raise RuntimeError("event log is stopped")
        record = _mode_record(from_mode, to_mode, self._now())
        self._queue.put_nowait(
            json.dumps(record, ensure_ascii=True, separators=(",", ":"))
        )
        return record["decl_id"]

    # ----------------------------------------------------------------- writer

    def _append(self, lines: list[str]) -> None:
        """Append lines to the spool and force them to disk (executor thread)."""
        with open(self._path, "ab") as handle:
            handle.write(("\n".join(lines) + "\n").encode("ascii"))
            handle.flush()
            os.fsync(handle.fileno())

    async def _run(self) -> None:
        while True:
            batch = [await self._queue.get()]
            while len(batch) < BATCH_MAX and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            while True:
                try:
                    await self._hass.async_add_executor_job(self._append, batch)
                    break
                except Exception:  # disk full, permissions...: keep and retry
                    _LOGGER.exception(
                        "Could not write the spool (%d lines), retrying", len(batch)
                    )
                    await asyncio.sleep(RETRY_SECONDS)
            for _ in batch:
                self._queue.task_done()
