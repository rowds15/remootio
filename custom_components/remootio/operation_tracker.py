"""Turn raw Remootio device events into operation events (pure Python).

No Home Assistant imports, so it can be tested on its own, like key_map.py.

The bus event ``remootio_event`` carries every frame from the device, replays
and duplicates included (deduplication for the spool is done by the event log,
not by the bus). This module keeps the operations only:

* ``relay_trigger``: a command reached the door (``RelayTrigger``), with the
  key that sent it.
* ``manual_button``: the push button wired to the Remootio device was used
  (``ManualButtonPushed``).
* ``opened_without_key``: the door opened (``StateChange`` open) and no
  ``RelayTrigger`` came just before: motor remote, manual button, etc. The
  device does not say who, so there is no key.
* ``left_open``: the device reported the door left open (``LeftOpen``).

``Connected`` (a client session) and ``KeyManagement`` are not operations and
are ignored. A ``StateChange`` to closed is ignored too: the door closes by
itself and it carries no key.

The match between a ``RelayTrigger`` and the opening that follows uses the
device clock (``t100ms``), not the reception time, so a replay after a
reconnection does not break it.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

EVENT_RELAY_TRIGGER = "relay_trigger"
EVENT_OPENED_WITHOUT_KEY = "opened_without_key"
EVENT_LEFT_OPEN = "left_open"
EVENT_MANUAL_BUTTON = "manual_button"
# The door closed: how long it was open (completes a "left open" warning).
EVENT_CLOSED = "closed"
EVENT_TYPES = [EVENT_RELAY_TRIGGER, EVENT_OPENED_WITHOUT_KEY, EVENT_LEFT_OPEN, EVENT_MANUAL_BUTTON,
               EVENT_CLOSED]

# Bus event fired once per operation (clean: no duplicates, no Connected).
# The Logbook describes this one (see logbook.py).
EVENT_REMOOTIO_OPERATION = "remootio_operation"

# An opening this close (device ticks of 100 ms) after a RelayTrigger belongs
# to it. Observed: the command arrives 2-3 s before the open. Check against
# real data before relying on the value.
MATCH_WINDOW_TICKS = 100
SEEN_MAX = 200

# Display names for keys that are not in the map. Never stored anywhere.
SYSTEM_KEY_NR = 255
DEFAULT_NAMES = {0: "Administrator key", 1: "Guest key", SYSTEM_KEY_NR: "API"}


@dataclass(frozen=True)
class Operation:
    """An operation event ready to be shown by the entity."""

    event_type: str
    attributes: dict[str, Any]


def key_label(
    key_nr: object,
    keys: Mapping[str, str],
    default: Callable[[int], str | None] | None = None,
) -> str | None:
    """Return the name to show for a key, resolved right now."""
    if isinstance(key_nr, bool) or not isinstance(key_nr, int):
        return None
    name = keys.get(str(key_nr))
    if name:
        return name
    translated = default(key_nr) if default else None
    return translated or DEFAULT_NAMES.get(key_nr, f"Key {key_nr}")


class OperationTracker:
    """Keep the state needed to turn device events into operations."""

    def __init__(self) -> None:
        self._seen: set[tuple[Any, Any, Any]] = set()
        self._order: deque[tuple[Any, Any, Any]] = deque()
        self._pending_t100: int | None = None
        self._opened_t100: int | None = None  # device clock at the opening

    def _is_duplicate(self, event: dict) -> bool:
        cnt, t100 = event.get("cnt"), event.get("t100ms")
        if not isinstance(cnt, int) or not isinstance(t100, int):
            return False  # cannot be identified: let it through
        key = (cnt, t100, event.get("type"))
        if key in self._seen:
            return True
        self._seen.add(key)
        self._order.append(key)
        if len(self._order) > SEEN_MAX:
            self._seen.discard(self._order.popleft())
        return False

    def process(
        self,
        event: dict,
        keys: Mapping[str, str],
        default: Callable[[int], str | None] | None = None,
    ) -> Operation | None:
        """Return the operation this event represents, or None."""
        etype = event.get("type")
        if etype == "Restart":
            self._pending_t100 = None  # the device clock starts again
            self._opened_t100 = None
            return None
        if etype not in ("RelayTrigger", "StateChange", "LeftOpen", "ManualButtonPushed"):
            return None
        if self._is_duplicate(event):
            return None

        cnt, t100 = event.get("cnt"), event.get("t100ms")

        if etype == "RelayTrigger":
            data = event.get("data") if isinstance(event.get("data"), dict) else {}
            self._pending_t100 = t100 if isinstance(t100, int) else None
            return Operation(
                EVENT_RELAY_TRIGGER,
                {
                    "key_nr": data.get("keyNr"),
                    "key_name": key_label(data.get("keyNr"), keys, default),
                    "key_type": data.get("keyType"),
                    "via": data.get("via"),
                    "cnt": cnt,
                },
            )

        if etype == "ManualButtonPushed":
            # The opening that may follow belongs to the button.
            self._pending_t100 = t100 if isinstance(t100, int) else None
            return Operation(
                EVENT_MANUAL_BUTTON,
                {"key_nr": None, "key_name": None, "key_type": None, "via": None, "cnt": cnt},
            )

        if etype == "StateChange":
            if event.get("state") == "closed":
                opened, self._opened_t100 = self._opened_t100, None
                if opened is None or not isinstance(t100, int) or t100 < opened:
                    return None
                return Operation(
                    EVENT_CLOSED,
                    {"key_nr": None, "key_name": None, "key_type": None, "via": None,
                     "cnt": cnt, "seconds": round((t100 - opened) / 10),
                     "minutes": round((t100 - opened) / 600)},
                )
            if event.get("state") != "open":
                return None
            self._opened_t100 = t100 if isinstance(t100, int) else None
            pending, self._pending_t100 = self._pending_t100, None
            if (
                pending is not None
                and isinstance(t100, int)
                and 0 <= t100 - pending <= MATCH_WINDOW_TICKS
            ):
                return None  # already reported by its command or button
            return Operation(
                EVENT_OPENED_WITHOUT_KEY,
                {"key_nr": None, "key_name": None, "key_type": None, "via": None, "cnt": cnt},
            )

        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        ticks = data.get("timeOpen100ms")
        if self._opened_t100 is None and isinstance(ticks, int) and isinstance(t100, int):
            self._opened_t100 = t100 - ticks
        return Operation(
            EVENT_LEFT_OPEN,
            {"key_nr": None, "key_name": None, "key_type": None, "via": None, "cnt": cnt,
             "seconds": round(ticks / 10) if isinstance(ticks, int) else None,
             "minutes": round(ticks / 600) if isinstance(ticks, int) else None},
        )
