"""Remootio Integration for Home Assistant."""
from __future__ import annotations

import logging
import os

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .api import RemootioAPI
from .const import (
    CONF_API_AUTH_KEY,
    CONF_API_SECRET_KEY,
    CONF_KEYS,
    CONF_EXTERNAL_LOG,
    CONF_LOG_MODE,
    MODE_EXTERNAL,
    MODE_NONE,
    DATA_EVENT_LOG,
    DEFAULT_NAME,
    DOMAIN,
    EVENT_REMOOTIO,
    DATA_KEY_HISTORY,
    MODE_SQLITE,
    external_log_enabled,
    log_mode,
)
from .coordinator import RemootioCoordinator
from .event_log import SPOOL_DIR, SPOOL_FILE, EventLogCollector
from .key_history import KeyHistory
from .key_watch import KeyWatcher
from .operation_tracker import EVENT_CLOSED, EVENT_REMOOTIO_OPERATION, OperationTracker
from .texts import async_load_texts, default_key_name
from .status_monitor import DATA_STATUS_MONITOR, WriterStatusMonitor

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.COVER, Platform.BUTTON, Platform.SENSOR]

# False -> api.on_event stays None: no bus events and no extra drain on commands.
EVENT_BUS_ENABLED = True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Remootio from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    await async_load_texts(hass)

    # An entry without a saved log mode keeps the external log only if it was
    # already being written (the spool exists). Decided once and saved.
    if CONF_LOG_MODE not in entry.options and CONF_EXTERNAL_LOG not in entry.options:
        written = await hass.async_add_executor_job(
            os.path.exists, hass.config.path(SPOOL_DIR, SPOOL_FILE)
        )
        hass.config_entries.async_update_entry(
            entry,
            options={**entry.options, CONF_LOG_MODE: MODE_EXTERNAL if written else MODE_NONE},
        )

    api = RemootioAPI(
        host=entry.data[CONF_HOST],
        api_secret_key=entry.data[CONF_API_SECRET_KEY],
        api_auth_key=entry.data[CONF_API_AUTH_KEY],
    )

    if EVENT_BUS_ENABLED:
        collector: EventLogCollector | None = None
        # The external log (option of the entry) also appends every device
        # event and key declaration to /config/remootio_events/spool.jsonl.
        if external_log_enabled(entry.options):
            collector = EventLogCollector(hass)
            await collector.async_start()
            entry.async_on_unload(collector.async_stop)
            # Reachable from the options flow, which sends key declarations.
            collectors = hass.data.setdefault(DATA_EVENT_LOG, {})
            collectors[entry.entry_id] = collector
            entry.async_on_unload(lambda: collectors.pop(entry.entry_id, None))

            # Watch the writer that moves the spool to the database.
            monitor = WriterStatusMonitor(hass, entry.entry_id)
            await monitor.async_start()
            entry.async_on_unload(monitor.async_stop)
            monitors = hass.data.setdefault(DATA_STATUS_MONITOR, {})
            monitors[entry.entry_id] = monitor
            entry.async_on_unload(lambda: monitors.pop(entry.entry_id, None))

        if log_mode(entry.options) == MODE_SQLITE:
            # Local history of key changes (SQLite file inside Home Assistant).
            history = KeyHistory(hass)
            await history.async_start()
            entry.async_on_unload(history.async_stop)
            histories = hass.data.setdefault(DATA_KEY_HISTORY, {})
            histories[entry.entry_id] = history
            entry.async_on_unload(lambda: histories.pop(entry.entry_id, None))

        tracker = OperationTracker()
        cover_unique_id = f"remootio_{api.host.replace('.', '_')}_ch1"

        # Keys the map does not know and keys removed on the device.
        watcher = KeyWatcher(
            hass,
            entry,
            lambda: er.async_get(hass).async_get_entity_id(
                "cover", DOMAIN, cover_unique_id
            ),
        )
        entry.async_on_unload(watcher.close)
        entry.async_on_unload(entry.add_update_listener(watcher.options_updated))

        def _fire(event: dict, source: str) -> None:
            # Evidence first: a failure in the bus must not lose the record.
            if collector is not None:
                try:
                    collector.handle(event, source)
                except Exception:  # never break the listener
                    _LOGGER.exception("Remootio event log failed")
            # entry_id lets consumers ignore events of other devices.
            hass.bus.async_fire(
                EVENT_REMOOTIO,
                {"entry_id": entry.entry_id, "source": source, "event": event},
            )
            # One clean event per operation (who operated the door), attached
            # to the cover so the Logbook shows it next to open/closed. The key
            # name is resolved now, so a later rename does not change old lines.
            operation = tracker.process(
                event,
                entry.options.get(CONF_KEYS, {}),
                lambda nr: default_key_name(hass, nr),
            )
            if operation is not None:
                payload = {
                    "entry_id": entry.entry_id,
                    "entity_id": er.async_get(hass).async_get_entity_id(
                        "cover", DOMAIN, cover_unique_id
                    ),
                    "event_type": operation.event_type,
                    **operation.attributes,
                }
                if operation.event_type == EVENT_CLOSED:
                    # Fired a moment later so the Logbook lists it after "Closed".
                    hass.loop.call_later(
                        1, hass.bus.async_fire, EVENT_REMOOTIO_OPERATION, payload
                    )
                else:
                    hass.bus.async_fire(EVENT_REMOOTIO_OPERATION, payload)
            watcher.handle(event)

        api.on_event = _fire

    coordinator = RemootioCoordinator(
        hass,
        api,
        name=entry.data.get(CONF_NAME, DEFAULT_NAME),
    )
    await coordinator.async_config_entry_first_refresh()
    await coordinator.async_start_event_listener()
    entry.async_on_unload(coordinator.async_shutdown_event_listener)

    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        if DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
            hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok
