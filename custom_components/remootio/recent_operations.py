"""Sensor with the last operations of the door, for a dashboard card.

Fed by the ``remootio_operation`` bus event (the same one the Logbook shows),
so it needs neither the external log nor any database. The list is an
attribute that the recorder does not store, and it is restored after a restart
(or, when there is nothing to restore, rebuilt from the external-log spool).
The state is only the number of operations kept, so the history stays clean.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import CONF_KEYS, DOMAIN
from .describe import card_fields
from .open_time import add_operation, advance, stop_counting
from .event_log import SPOOL_DIR, SPOOL_FILE
from .operation_tracker import EVENT_REMOOTIO_OPERATION, OperationTracker
from .texts import default_key_name, text

_LOGGER = logging.getLogger(__name__)

MAX_OPERATIONS = 10


def operations_from_spool(
    path: str, keys: Mapping[str, str], limit: int = MAX_OPERATIONS, default=None
) -> list[dict[str, Any]]:
    """Rebuild the last operations from the external-log spool (blocking).

    The spool keeps every device event with the time Home Assistant received
    it. Replaying them in order through the same tracker as the live code gives
    the same operations, including the openings without a key. Names are
    resolved with the key map as it is now (the spool stores only numbers).
    Returns the newest first; an empty list if there is no spool.
    """
    tracker = OperationTracker()
    found: list[dict[str, Any]] = []
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                try:
                    rec = json.loads(line)
                    if not isinstance(rec, dict) or "kind" in rec:
                        continue  # key declarations are not device events
                    event = json.loads(rec["raw"])
                    moment = datetime.strptime(
                        rec["ha_received"], "%Y-%m-%dT%H:%M:%S.%fZ"
                    ).replace(tzinfo=timezone.utc)
                except (ValueError, KeyError, TypeError):
                    continue
                operation = tracker.process(event, keys, default)
                if operation is not None:
                    add_operation(
                        found,
                        {"at": moment.isoformat(), "event_type": operation.event_type}
                        | {k: operation.attributes.get(k)
                           for k in ("key_nr", "key_name", "key_type", "via", "minutes", "seconds")},
                        limit,
                    )
    except OSError:
        return []
    return found


class RemootioRecentOperationsSensor(RestoreEntity, SensorEntity):
    """The last MAX_OPERATIONS operations, newest first."""

    _attr_has_entity_name = True
    _attr_translation_key = "recent_operations"
    _attr_icon = "mdi:history"
    # Not stored by the recorder: it would copy the list on every operation.
    _unrecorded_attributes = frozenset({"operations"})

    def __init__(self, entry: ConfigEntry, host: str, device_info: DeviceInfo) -> None:
        """Initialize the sensor."""
        self._entry = entry
        self._entry_id = entry.entry_id
        self._cover_unique_id = f"remootio_{host.replace('.', '_')}_ch1"
        self._operations: list[dict[str, Any]] = []
        self._attr_unique_id = f"remootio_{host.replace('.', '_')}_recent_operations"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> int:
        """Return how many operations are kept."""
        return len(self._operations)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the operations, newest first."""
        # Texts are added when read, so restored entries are translated too.
        def tr(key: str, **values: object) -> str:
            return text(self.hass, key, **values)

        return {"operations": [op | card_fields(tr, op, dt_util.as_local) for op in self._operations]}

    async def async_added_to_hass(self) -> None:
        """Restore the list and listen to the operations."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        restored = last.attributes.get("operations") if last else None
        if isinstance(restored, list):
            self._operations = [op for op in restored if isinstance(op, dict)][
                :MAX_OPERATIONS
            ]
        if not self._operations:
            # First start (or nothing restored): fill the list from the spool
            # if the external log has one.
            self._operations = await self.hass.async_add_executor_job(
                operations_from_spool,
                self.hass.config.path(SPOOL_DIR, SPOOL_FILE),
                self._entry.options.get(CONF_KEYS, {}),
                MAX_OPERATIONS,
                lambda nr: default_key_name(self.hass, nr),
            )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_REMOOTIO_OPERATION, self._handle_operation)
        )
        self.async_on_remove(
            async_track_time_interval(self.hass, self._tick, timedelta(minutes=1))
        )

    @callback
    def _tick(self, now: datetime) -> None:
        """Move an open warning to the next threshold."""
        # A closed door without its event (lost, or HA was down): stop counting.
        cover = self._cover_state()
        changed = stop_counting(self._operations) if cover == "closed" else False
        if cover == "open":
            changed = advance(self._operations, now)
        if changed:
            self.async_write_ha_state()

    def _cover_state(self) -> str | None:
        entity_id = er.async_get(self.hass).async_get_entity_id(
            "cover", DOMAIN, self._cover_unique_id
        )
        state = self.hass.states.get(entity_id) if entity_id else None
        return state.state if state else None

    @callback
    def _handle_operation(self, event: Event) -> None:
        data = event.data
        if data.get("entry_id") != self._entry_id:
            return
        add_operation(
            self._operations,
            {
                "at": event.time_fired.isoformat(),
                "event_type": data.get("event_type"),
                "key_nr": data.get("key_nr"),
                "key_name": data.get("key_name"),
                "key_type": data.get("key_type"),
                "via": data.get("via"),
                "minutes": data.get("minutes"),
                "seconds": data.get("seconds"),
            },
            MAX_OPERATIONS,
        )
        self.async_write_ha_state()
