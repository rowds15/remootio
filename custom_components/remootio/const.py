"""Constants for the Remootio integration."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DOMAIN = "remootio"

CONF_API_SECRET_KEY = "api_secret_key"
CONF_API_AUTH_KEY = "api_auth_key"

# Options of the config entry.
CONF_EXTERNAL_LOG = "external_log"  # bool: also write the spool for the external recorder
CONF_KEYS = "keys"  # dict: key number (as text) -> holder name, active keys only

DEFAULT_NAME = "Remootio Garage Door"
DEFAULT_PORT = 8080

MANUFACTURER = "Remootio"
MODEL = "Garage Door Controller"

SIGNAL_REMOOTIO_STATE_CHANGED = "remootio_state_changed"

# Event fired on the Home Assistant bus for every device event.
EVENT_REMOOTIO = "remootio_event"

# hass.data key: entry_id -> EventLogCollector (only while the external log is on).
DATA_EVENT_LOG = "remootio_event_log"

# Where the key changes are recorded.
CONF_LOG_MODE = "log_mode"
MODE_NONE = "none"  # only the key map
MODE_SQLITE = "sqlite"  # local history (SQLite file inside Home Assistant)
MODE_EXTERNAL = "external"  # spool for the external writer (PostgreSQL)
LOG_MODES = (MODE_NONE, MODE_SQLITE, MODE_EXTERNAL)

# hass.data key: entry_id -> KeyHistory (only in sqlite mode).
DATA_KEY_HISTORY = "remootio_key_history"


def log_mode(options: Mapping[str, Any]) -> str:
    """Return the log mode of these entry options.

    Without ``log_mode`` the older ``external_log`` flag is read; with neither,
    nothing is recorded. Entries of earlier builds of this code that relied on the
    old default are detected at setup (see async_setup_entry).
    """
    mode = options.get(CONF_LOG_MODE)
    if mode in LOG_MODES:
        return mode
    return MODE_EXTERNAL if options.get(CONF_EXTERNAL_LOG, False) else MODE_NONE


def external_log_enabled(options: Mapping[str, Any]) -> bool:
    """Return whether the external log (spool) is on for these entry options."""
    return log_mode(options) == MODE_EXTERNAL
