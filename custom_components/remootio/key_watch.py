"""Detect keys the key map does not know, and keys removed on the device.

``KeyWatch`` is pure Python (no Home Assistant imports) and decides, for every
device event, what has to happen. ``KeyWatcher`` is the thin layer that does it
inside Home Assistant (Repairs, bus events, key map, declaration to the log).

Rules
-----
* Nothing happens while the key map is empty: whoever does not use key names
  gets no notices.
* An event of a key that is not in the map (``Connected``, ``RelayTrigger`` or
  a ``KeyManagement`` that is not a removal) raises one Repairs issue per key
  number. Key 255 (the API itself) is ignored.
* A removal (``KeyManagement`` with ``isRemoved``):
    - key in the map: it is deleted from the map, a ``remove`` change is
      recorded (external log or local history, only if one is on) and
      ``remootio_key_removed``
      is fired. If the change cannot be recorded, the map is NOT touched.
    - key not in the map: the pending issue of that number is cleared and
      ``remootio_key_removed`` is fired with ``name`` None (map and ledger
      untouched).
    Both removals also leave a persistent notification (the bell of the
    sidebar), one per key number, that the user dismisses.
* The issue of a key is cleared when the key enters the map (options flow).
* A removal never creates a Repairs issue.

No state survives a restart: the first event of an unknown key raises the
issue again, which is the wanted behaviour while it is not in the map.
"""
from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .const import CONF_KEYS, DOMAIN
from .key_log import record_change

_LOGGER = logging.getLogger(__name__)

EVENT_UNKNOWN_KEY = "remootio_unknown_key"
EVENT_KEY_REMOVED = "remootio_key_removed"

SYSTEM_KEY_NR = 255
SEEN_MAX = 200

REASON_CONNECTED = "connected"
REASON_RELAY_TRIGGER = "relay_trigger"
REASON_PERMISSIONS = "permissions_changed"
REASONS = (REASON_CONNECTED, REASON_RELAY_TRIGGER, REASON_PERMISSIONS)
_REASON_BY_TYPE = {
    "Connected": REASON_CONNECTED,
    "RelayTrigger": REASON_RELAY_TRIGGER,
    "KeyManagement": REASON_PERMISSIONS,
}

KIND_UNKNOWN = "unknown"
KIND_CLEAR_UNKNOWN = "clear_unknown"
KIND_REMOVED = "removed"


def issue_id(entry_id: str, key_nr: int) -> str:
    """Repairs issue id of an unknown key."""
    return f"unknown_key_{entry_id}_{key_nr}"


@dataclass(frozen=True)
class KeyAction:
    """Something to do about a key."""

    kind: str
    key_nr: int
    reason: str | None = None
    name: str | None = None


class KeyWatch:
    """Decide what an event means for the key map (pure, keeps no HA state)."""

    def __init__(self) -> None:
        self._unknown: set[int] = set()
        self._seen: set[tuple[Any, Any, Any]] = set()
        self._order: deque[tuple[Any, Any, Any]] = deque()

    @property
    def unknown(self) -> frozenset[int]:
        """Key numbers with a pending issue."""
        return frozenset(self._unknown)

    def _is_duplicate(self, event: dict) -> bool:
        cnt, t100 = event.get("cnt"), event.get("t100ms")
        if not isinstance(cnt, int) or not isinstance(t100, int):
            return False
        key = (cnt, t100, event.get("type"))
        if key in self._seen:
            return True
        self._seen.add(key)
        self._order.append(key)
        if len(self._order) > SEEN_MAX:
            self._seen.discard(self._order.popleft())
        return False

    def process(self, event: dict, keys: Mapping[str, str]) -> list[KeyAction]:
        """Return the actions for one device event (empty for most events)."""
        etype = event.get("type")
        if etype not in _REASON_BY_TYPE or not keys:
            return []
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        nr = data.get("keyNr")
        if isinstance(nr, bool) or not isinstance(nr, int) or not 0 <= nr <= 255:
            return []
        if nr == SYSTEM_KEY_NR or self._is_duplicate(event):
            return []

        in_map = str(nr) in keys
        removal = etype == "KeyManagement" and data.get("isRemoved") in ("true", True)

        if removal:
            self._unknown.discard(nr)
            if in_map:
                return [KeyAction(KIND_REMOVED, nr, name=keys[str(nr)])]
            return [KeyAction(KIND_CLEAR_UNKNOWN, nr)]

        if in_map:
            return []
        if nr in self._unknown:
            return []
        self._unknown.add(nr)
        return [KeyAction(KIND_UNKNOWN, nr, reason=_REASON_BY_TYPE[etype])]

    def resolved(self, keys: Mapping[str, str]) -> list[int]:
        """Pending numbers that are now in the map (forgotten, to be cleared)."""
        done = sorted(nr for nr in self._unknown if str(nr) in keys)
        self._unknown.difference_update(done)
        return done

    def forget_all(self) -> list[int]:
        """Forget every pending number (unloading); returns them."""
        pending = sorted(self._unknown)
        self._unknown.clear()
        return pending


class KeyWatcher:
    """Home Assistant side of KeyWatch: issues, bus events, map and ledger."""

    def __init__(
        self,
        hass: Any,
        entry: Any,
        entity_id_of: Callable[[], str | None],
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._entity_id_of = entity_id_of
        self._watch = KeyWatch()

    def _keys(self) -> dict[str, str]:
        return dict(self._entry.options.get(CONF_KEYS, {}))

    # ------------------------------------------------------------ events

    def handle(self, event: dict) -> None:
        """Process one device event. Never raises."""
        try:
            for action in self._watch.process(event, self._keys()):
                self._run(action)
        except Exception:  # must never break the listener
            _LOGGER.exception("Remootio key watch failed")

    def _run(self, action: KeyAction) -> None:
        from homeassistant.helpers import issue_registry as ir

        entry_id, nr = self._entry.entry_id, action.key_nr
        if action.kind == KIND_UNKNOWN:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                issue_id(entry_id, nr),
                is_fixable=True,  # repairs.py: "Fix" adds the key (name + confirmation)
                data={"entry_id": entry_id, "key_nr": nr},
                severity=ir.IssueSeverity.WARNING,
                translation_key=f"unknown_key_{action.reason}",
                translation_placeholders={"key_nr": str(nr)},
            )
            self._hass.bus.async_fire(
                EVENT_UNKNOWN_KEY,
                {"entry_id": entry_id, "key_nr": nr, "reason": action.reason},
            )
        elif action.kind == KIND_CLEAR_UNKNOWN:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id(entry_id, nr))
            # Removed on the device but never in the map: tell it (no holder),
            # without touching the map or the ledger.
            self._hass.bus.async_fire(
                EVENT_KEY_REMOVED,
                {
                    "entry_id": entry_id,
                    "entity_id": self._entity_id_of(),
                    "key_nr": nr,
                    "name": None,
                },
            )
            self._notify_removed(nr, None)
        elif action.kind == KIND_REMOVED:
            self._remove_from_map(nr, action.name)

    def _notify_removed(self, nr: int, name: str | None) -> None:
        """Persistent notification (the bell of the sidebar) for a removed key."""
        from homeassistant.components import persistent_notification

        from .texts import text

        title = text(self._hass, "removed_title")
        message = text(
            self._hass, "removed_known" if name else "removed_unknown", nr=nr, name=name
        )
        persistent_notification.async_create(
            self._hass,
            message,
            title=title,
            notification_id=f"remootio_key_removed_{self._entry.entry_id}_{nr}",
        )

    def _remove_from_map(self, nr: int, name: str | None) -> None:
        # The record first (external log or local history, if one is on): if
        # it cannot be made the map stays as it was, so the map never gets
        # ahead of what was recorded.
        try:
            record_change(self._hass, self._entry, nr, "remove", source="device")
        except (ValueError, RuntimeError) as err:
            _LOGGER.warning(
                "Key %s was removed on the device but the change could not be "
                "recorded (%s): the key map was left unchanged", nr, err
            )
            return
        options = dict(self._entry.options)
        options[CONF_KEYS] = {k: v for k, v in self._keys().items() if k != str(nr)}
        self._hass.config_entries.async_update_entry(self._entry, options=options)
        self._hass.bus.async_fire(
            EVENT_KEY_REMOVED,
            {
                "entry_id": self._entry.entry_id,
                "entity_id": self._entity_id_of(),
                "key_nr": nr,
                "name": name,
            },
        )
        self._notify_removed(nr, name)

    # ----------------------------------------------------------- lifecycle

    async def options_updated(self, hass: Any, entry: Any) -> None:
        """Update listener: clear the issues of keys that entered the map."""
        from homeassistant.helpers import issue_registry as ir

        for nr in self._watch.resolved(self._keys()):
            ir.async_delete_issue(self._hass, DOMAIN, issue_id(entry.entry_id, nr))

    def close(self) -> None:
        """Remove the pending issues (unloading or reloading)."""
        from homeassistant.helpers import issue_registry as ir

        for nr in self._watch.forget_all():
            ir.async_delete_issue(self._hass, DOMAIN, issue_id(self._entry.entry_id, nr))
