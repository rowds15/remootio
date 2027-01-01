"""Watch the external-log writer from inside Home Assistant.

Reads status.json every minute (see writer_status.py), keeps the result, raises
Repairs issues when the writer stops confirming or has lines in quarantine, and
feeds a diagnostic sensor. Only exists while the external log is on.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .event_log import SPOOL_DIR, SPOOL_FILE
from .writer_status import (
    STATE_MISSING,
    STATE_OK,
    STATE_STALE,
    STATUS_DIR,
    STATUS_FILE,
    StatusResult,
    ensure_status_dir,
    evaluate,
    last_confirmed_text,
    minutes_since,
)

_LOGGER = logging.getLogger(__name__)

# hass.data key: entry_id -> WriterStatusMonitor (only while the external log is on).
DATA_STATUS_MONITOR = "remootio_status_monitor"
SIGNAL_WRITER_STATUS = "remootio_writer_status"

CHECK_INTERVAL = timedelta(minutes=5)
# Right after an update the writer may not have confirmed yet: do not warn
# about "never confirmed" before this much time has passed.
MISSING_GRACE = timedelta(minutes=20)

ISSUE_STALE = "writer_stale"
ISSUE_QUARANTINE = "writer_quarantine"


def _read_blocking(spool_dir: str, now: datetime, create: bool) -> StatusResult:
    """Read status.json and the spool size.

    Runs in an executor thread. With ``create`` the status directory is made
    first (idempotent), so it exists before the writer's first confirmation.
    """
    status_dir = (
        ensure_status_dir(spool_dir) if create else os.path.join(spool_dir, STATUS_DIR)
    )
    try:
        spool_bytes: int | None = os.path.getsize(os.path.join(spool_dir, SPOOL_FILE))
    except OSError:
        spool_bytes = None
    try:
        with open(os.path.join(status_dir, STATUS_FILE), encoding="ascii") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        raw = None
    return evaluate(raw, now, spool_bytes)


async def async_read_status(hass: HomeAssistant, create: bool = False) -> StatusResult:
    """Return the state of the writer; ``create`` also makes status/ if missing."""
    return await hass.async_add_executor_job(
        _read_blocking, hass.config.path(SPOOL_DIR), dt_util.utcnow(), create
    )


class WriterStatusMonitor:
    """Poll status.json and keep the Repairs issues up to date."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._started = dt_util.utcnow()
        self._unsub = None
        self.result = StatusResult(STATE_MISSING)

    @property
    def signal(self) -> str:
        """Dispatcher signal sent after every refresh."""
        return f"{SIGNAL_WRITER_STATUS}_{self._entry_id}"

    async def async_start(self) -> None:
        """Read once and keep reading every minute."""
        await self.async_refresh()
        self._unsub = async_track_time_interval(
            self._hass, self._async_tick, CHECK_INTERVAL
        )

    @callback
    def async_stop(self) -> None:
        """Stop polling and remove the issues (the log is off or reloading)."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        for issue in (ISSUE_STALE, ISSUE_QUARANTINE):
            ir.async_delete_issue(self._hass, DOMAIN, f"{issue}_{self._entry_id}")

    async def _async_tick(self, _now: datetime) -> None:
        await self.async_refresh()

    async def async_refresh(self) -> None:
        """Read the status, update the issues and tell the sensor."""
        self.result = await async_read_status(self._hass, create=True)
        self._update_issues()
        async_dispatcher_send(self._hass, self.signal)

    def _set_issue(self, issue: str, active: bool, placeholders: dict[str, str]) -> None:
        issue_id = f"{issue}_{self._entry_id}"
        if not active:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders=placeholders,
        )

    def _update_issues(self) -> None:
        result, now = self.result, dt_util.utcnow()
        waiting = result.state == STATE_MISSING and now - self._started <= MISSING_GRACE
        self._set_issue(
            ISSUE_STALE,
            result.state != STATE_OK and not waiting,
            {"last": last_confirmed_text(result)},
        )
        self._set_issue(
            ISSUE_QUARANTINE,
            result.state != STATE_MISSING and result.quarantined > 0,
            {"count": str(result.quarantined)},
        )


class RemootioWriterStatusSensor(SensorEntity):
    """Diagnostic sensor: is the external-log writer confirming?

    The state is ok / stale / missing, so the history stays clean (it only
    changes when the situation changes). The details are attributes.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "external_log_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [STATE_OK, STATE_STALE, STATE_MISSING]
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, host: str, device_info: DeviceInfo, monitor: WriterStatusMonitor
    ) -> None:
        """Initialize the sensor."""
        self._monitor = monitor
        self._attr_unique_id = f"remootio_{host.replace('.', '_')}_external_log_status"
        self._attr_device_info = device_info

    @property
    def native_value(self) -> str:
        """Return ok, stale or missing."""
        return self._monitor.result.state

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        """Return the details of the last confirmation."""
        result = self._monitor.result
        return {
            "last_confirmed": result.acked_at.isoformat() if result.acked_at else None,
            "minutes_ago": minutes_since(result, dt_util.utcnow()),
            "pending_bytes": result.pending_bytes,
            "quarantined": result.quarantined,
        }

    async def async_added_to_hass(self) -> None:
        """Update whenever the monitor reads a new status."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._monitor.signal, self.async_write_ha_state
            )
        )
