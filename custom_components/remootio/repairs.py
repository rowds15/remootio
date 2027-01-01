"""Fix flow of the "key without a known holder" repair: add the key from Repairs.

The Fix button asks for the holder name and the confirmations (the same checks
and the same effect as "Add a key" in the options: a declaration to the
external log when it is on, then the key map).
"""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector

from .const import CONF_KEYS, external_log_enabled
from .key_log import record_change
from .key_map import KeyMapError, add_key

F_NAME = "name"
F_CONFIRM = "confirm"
F_CONFIRM_LEDGER = "confirm_ledger"
_NAME_ERRORS = {"invalid_name", "duplicate_name"}


class UnknownKeyRepairFlow(RepairsFlow):
    """Ask for the holder of a key the map does not know and add it."""

    def __init__(self, entry_id: str, key_nr: int) -> None:
        self._entry_id = entry_id
        self._key_nr = key_nr

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_create_entry(data={})
        keys = dict(entry.options.get(CONF_KEYS, {}))
        if str(self._key_nr) in keys:  # added meanwhile
            return self.async_create_entry(data={})
        external = external_log_enabled(entry.options)
        errors: dict[str, str] = {}

        if user_input is not None:
            if not user_input.get(F_CONFIRM) or (
                external and not user_input.get(F_CONFIRM_LEDGER)
            ):
                errors["base"] = "confirm_required"
            else:
                try:
                    change = add_key(keys, self._key_nr, user_input[F_NAME])
                except KeyMapError as err:
                    code = err.args[0]
                    errors[F_NAME if code in _NAME_ERRORS else "base"] = code
                else:
                    try:
                        record_change(
                            self.hass, entry, change.key_nr, change.action, change.name, None
                        )
                    except RuntimeError:
                        errors["base"] = "event_log_unavailable"
                    except ValueError:
                        errors["base"] = "unknown"
                    if not errors:
                        options = {**entry.options, CONF_KEYS: change.keys}
                        self.hass.config_entries.async_update_entry(entry, options=options)
                        return self.async_create_entry(data={})

        fields: dict[Any, Any] = {
            vol.Required(F_NAME): selector.TextSelector(),
            vol.Required(F_CONFIRM, default=False): bool,
        }
        if external:
            fields[vol.Required(F_CONFIRM_LEDGER, default=False)] = bool
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(fields), user_input
            ),
            errors=errors,
            description_placeholders={"key_nr": str(self._key_nr)},
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Create the fix flow of an unknown-key issue."""
    assert data is not None
    return UnknownKeyRepairFlow(str(data["entry_id"]), int(data["key_nr"]))
