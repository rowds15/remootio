"""Config flow and options flow for the Remootio integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .api import CannotConnect, InvalidAuth, RemootioAPI
from .status_monitor import async_read_status
from .const import (
    CONF_API_AUTH_KEY,
    CONF_API_SECRET_KEY,
    CONF_EXTERNAL_LOG,
    CONF_KEYS,
    CONF_LOG_MODE,
    DATA_EVENT_LOG,
    DEFAULT_NAME,
    DOMAIN,
    LOG_MODES,
    MODE_EXTERNAL,
    MODE_NONE,
    MODE_SQLITE,
    external_log_enabled,
    log_mode,
)
from .event_log import DECLARATION_REASONS, SPOOL_DIR, SPOOL_FILE, append_mode_mark
from .key_log import record_change
from .texts import async_load_texts, text
from .writer_status import STATE_OK, minutes_since
from .key_map import (
    ImportResult,
    KeyChange,
    KeyMapError,
    add_key,
    merge_import,
    parse_key_list,
    reassign_key,
    remove_key,
    rename_key,
    sorted_keys,
)

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required(CONF_API_SECRET_KEY): str,
        vol.Required(CONF_API_AUTH_KEY): str,
        vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
    }
)


async def validate_input(data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect."""
    api = RemootioAPI(
        host=data[CONF_HOST],
        api_secret_key=data[CONF_API_SECRET_KEY],
        api_auth_key=data[CONF_API_AUTH_KEY],
    )
    await api.async_validate_connection()
    return {"title": data.get(CONF_NAME, DEFAULT_NAME)}


class RemootioConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Remootio."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RemootioOptionsFlow:
        """Return the options flow (key names and external log)."""
        return RemootioOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip().lower()

            await self.async_set_unique_id(user_input[CONF_HOST])
            self._abort_if_unique_id_configured()

            try:
                info = await validate_input(user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_create_entry(
                    title=info["title"],
                    data=user_input,
                    # New installations start without the external log.
                    options={CONF_LOG_MODE: MODE_NONE, CONF_KEYS: {}},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input[CONF_HOST] = user_input[CONF_HOST].strip().lower()

            try:
                info = await validate_input(user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidAuth:
                errors["base"] = "invalid_auth"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self.async_update_reload_and_abort(
                    self._get_reconfigure_entry(),
                    data_updates=user_input,
                )

        reconfigure_entry = self._get_reconfigure_entry()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_HOST, default=reconfigure_entry.data.get(CONF_HOST, "")
                    ): str,
                    vol.Required(CONF_API_SECRET_KEY): str,
                    vol.Required(CONF_API_AUTH_KEY): str,
                    vol.Optional(
                        CONF_NAME,
                        default=reconfigure_entry.data.get(CONF_NAME, DEFAULT_NAME),
                    ): str,
                }
            ),
            errors=errors,
        )


# Form fields of the options flow.
F_KEY_NR = "key_nr"
F_NAME = "name"
F_KEY = "key"
F_ACTION = "action"
F_REASON = "reason"
F_CONFIRM = "confirm"
F_CONFIRM_LEDGER = "confirm_ledger"
F_TEXT = "keys_text"
F_WORD = "word"

# Where each error code of key_map.py is shown in the forms.
_ERROR_FIELD = {
    "invalid_key_nr": F_KEY_NR,
    "reserved_key": F_KEY_NR,
    "key_exists": F_KEY_NR,
    "invalid_name": F_NAME,
    "duplicate_name": F_NAME,
    "same_name": F_NAME,
    "invalid_reason": F_REASON,
}

# Step that confirms each declaration action.
_CONFIRM_STEP = {
    "add": "confirm_add",
    "rename": "confirm_rename",
    "reassign": "confirm_reassign",
    "remove": "confirm_remove",
}


def _errors(code: str) -> dict[str, str]:
    return {_ERROR_FIELD.get(code, "base"): code}


def _lines(items: list[str]) -> str:
    """Markdown bullet list for a description (empty text if there is nothing)."""
    return "\n".join(f"- {item}" for item in items)


def _mode_steps(current: str, target: str) -> list[str]:
    """Confirmation steps needed to go from one log mode to another."""
    steps: list[str] = []
    if current == MODE_EXTERNAL:
        steps += ["mode_leave_external_1", "mode_leave_external_2"]
    if current == MODE_SQLITE:
        steps.append("mode_confirm_from_sqlite")
    if target == MODE_SQLITE:
        steps.append("mode_confirm_to_sqlite")
    return steps


class RemootioOptionsFlow(OptionsFlow):
    """Manage the key names and the external log.

    Every confirmed key change is saved at once and the menu is shown again, so
    several keys can be handled in one session. Closing the dialog loses
    nothing.
    """

    def __init__(self) -> None:
        self._key_nr: int | None = None
        self._pending: KeyChange | None = None
        self._old_name = ""
        self._import: ImportResult | None = None
        self._import_rejected: list[int] = []
        self._mode_target = MODE_NONE
        self._mode_steps: list[str] = []
        self._mode_error: str | None = None

    # ---------------------------------------------------------------- helpers

    @property
    def _keys(self) -> dict[str, str]:
        return dict(self.config_entry.options.get(CONF_KEYS, {}))

    def _apply(self, change: KeyChange) -> None:
        """Record the change (if a log is on) and save the map.

        The record goes first: if it cannot be made the map is left as it was,
        so the map never gets ahead of what was recorded.
        """
        options = dict(self.config_entry.options)
        record_change(
            self.hass, self.config_entry, change.key_nr, change.action,
            change.name, change.reason,
        )
        options[CONF_KEYS] = change.keys
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)

    # ------------------------------------------------------------------- menu

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the main menu."""
        keys = self._keys
        menu = ["add_key"]
        if keys:
            menu.append("manage_key")
        menu += ["import_keys", "log_mode", "done"]
        return self.async_show_menu(
            step_id="init",
            menu_options=menu,
            description_placeholders={"count": str(len(keys))},
        )

    async def async_step_done(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Close the dialog keeping the options as they are."""
        return self.async_create_entry(
            title="", data=dict(self.config_entry.options)
        )

    # ---------------------------------------------------------------- add key

    async def async_step_add_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the number and the holder of a new key."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                change = add_key(
                    self._keys, int(user_input[F_KEY_NR]), user_input[F_NAME]
                )
            except KeyMapError as err:
                errors = _errors(err.args[0])
            else:
                self._pending = change
                self._old_name = ""
                return await self.async_step_confirm_add()

        schema = vol.Schema(
            {
                vol.Required(F_KEY_NR): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=0, max=254, step=1, mode=selector.NumberSelectorMode.BOX
                    )
                ),
                vol.Required(F_NAME): selector.TextSelector(),
            }
        )
        return self.async_show_form(
            step_id="add_key",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    # -------------------------------------------------------------- manage key

    async def async_step_manage_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick one active key and what to do with it."""
        keys = self._keys
        if not keys:
            return await self.async_step_init()

        if user_input is not None:
            self._key_nr = int(user_input[F_KEY])
            self._old_name = keys.get(str(self._key_nr), "")
            action = user_input[F_ACTION]
            if action == "rename":
                return await self.async_step_rename()
            if action == "reassign":
                return await self.async_step_reassign()
            try:
                self._pending = remove_key(keys, self._key_nr)
            except KeyMapError:
                return await self.async_step_init()
            return await self.async_step_confirm_remove()

        schema = vol.Schema(
            {
                vol.Required(F_KEY): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value=str(nr), label=f"{nr} · {name}"
                            )
                            for nr, name in sorted_keys(keys)
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(F_ACTION, default="rename"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=["rename", "reassign", "remove"],
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="key_action",
                    )
                ),
            }
        )
        return self.async_show_form(step_id="manage_key", data_schema=schema)

    async def async_step_rename(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Same person: new name and the reason for the change."""
        errors: dict[str, str] = {}
        if user_input is not None and self._key_nr is not None:
            try:
                change = rename_key(
                    self._keys, self._key_nr, user_input[F_NAME], user_input[F_REASON]
                )
            except KeyMapError as err:
                if err.args[0] == "key_not_found":
                    return await self.async_step_init()
                errors = _errors(err.args[0])
            else:
                self._pending = change
                return await self.async_step_confirm_rename()

        schema = vol.Schema(
            {
                vol.Required(F_NAME): selector.TextSelector(),
                vol.Required(F_REASON): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(DECLARATION_REASONS),
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="rename_reason",
                    )
                ),
            }
        )
        suggested = user_input if user_input is not None else {F_NAME: self._old_name}
        return self.async_show_form(
            step_id="rename",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
            description_placeholders={
                "key_nr": str(self._key_nr),
                "old_name": self._old_name,
            },
        )

    async def async_step_reassign(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Another person: the name of the new holder."""
        errors: dict[str, str] = {}
        if user_input is not None and self._key_nr is not None:
            try:
                change = reassign_key(self._keys, self._key_nr, user_input[F_NAME])
            except KeyMapError as err:
                if err.args[0] == "key_not_found":
                    return await self.async_step_init()
                errors = _errors(err.args[0])
            else:
                self._pending = change
                return await self.async_step_confirm_reassign()

        schema = vol.Schema({vol.Required(F_NAME): selector.TextSelector()})
        return self.async_show_form(
            step_id="reassign",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
            description_placeholders={
                "key_nr": str(self._key_nr),
                "old_name": self._old_name,
            },
        )

    # ----------------------------------------------------------- confirmation

    async def _async_confirm(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        change = self._pending
        if change is None:
            return await self.async_step_init()
        external = external_log_enabled(self.config_entry.options)
        errors: dict[str, str] = {}

        if user_input is not None:
            if not user_input.get(F_CONFIRM) or (
                external and not user_input.get(F_CONFIRM_LEDGER)
            ):
                errors["base"] = "confirm_required"
            else:
                try:
                    self._apply(change)
                except RuntimeError:
                    errors["base"] = "event_log_unavailable"
                except Exception:
                    _LOGGER.exception("Could not apply the key change")
                    errors["base"] = "unknown"
                else:
                    self._pending = None
                    return await self.async_step_init()

        fields: dict[Any, Any] = {vol.Required(F_CONFIRM, default=False): bool}
        if external:
            fields[vol.Required(F_CONFIRM_LEDGER, default=False)] = bool
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={
                "key_nr": str(change.key_nr),
                "name": change.name or "",
                "old_name": self._old_name,
            },
        )

    async def async_step_confirm_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding a key."""
        return await self._async_confirm("confirm_add", user_input)

    async def async_step_confirm_rename(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a rename."""
        return await self._async_confirm("confirm_rename", user_input)

    async def async_step_confirm_reassign(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm a reassignment."""
        return await self._async_confirm("confirm_reassign", user_input)

    async def async_step_confirm_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm removing a key."""
        return await self._async_confirm("confirm_remove", user_input)

    # ----------------------------------------------------------------- import

    async def async_step_import_keys(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Paste a list of keys (one ``number|name`` per line)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            found, problems = parse_key_list(user_input.get(F_TEXT, ""))
            if not found:
                errors["base"] = "import_nothing"
            else:
                self._import = merge_import(self._keys, found)
                self._import_rejected = [line for line, _code in problems]
                return await self.async_step_import_confirm()

        schema = vol.Schema(
            {vol.Required(F_TEXT): selector.TextSelector(
                selector.TextSelectorConfig(multiline=True)
            )}
        )
        return self.async_show_form(
            step_id="import_keys",
            data_schema=self.add_suggested_values_to_schema(schema, user_input),
            errors=errors,
        )

    async def async_step_import_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show what the import would do and apply it on confirmation.

        Importing sends no declaration: the keys are assumed to be in the
        ledger already.
        """
        result = self._import
        if result is None:
            return await self.async_step_init()

        if user_input is not None:
            if result.added and user_input.get(F_CONFIRM):
                options = {**self.config_entry.options, CONF_KEYS: result.keys}
                self.hass.config_entries.async_update_entry(
                    self.config_entry, options=options
                )
            self._import = None
            return await self.async_step_init()

        fields: dict[Any, Any] = {}
        if result.added:
            fields[vol.Required(F_CONFIRM, default=True)] = bool
        return self.async_show_form(
            step_id="import_confirm",
            data_schema=vol.Schema(fields),
            description_placeholders={
                "added_count": str(len(result.added)),
                "added_list": _lines(
                    [f"{nr} · {result.keys[str(nr)]}" for nr in result.added]
                ),
                "unchanged_count": str(len(result.unchanged)),
                "conflict_count": str(len(result.conflicts)),
                "conflict_list": _lines(
                    [f"{nr}: {current} ≠ {new}" for nr, current, new in result.conflicts]
                ),
                "clash_count": str(len(result.clashes)),
                "clash_list": _lines(
                    [f"{nr} · {name} (= {other})" for nr, name, other in result.clashes]
                ),
                "rejected_count": str(len(self._import_rejected)),
                "rejected_lines": ", ".join(str(n) for n in self._import_rejected),
            },
        )

    # --------------------------------------------------------------- log mode

    def _mode_schema(self, current: str) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(CONF_LOG_MODE, default=current): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=list(LOG_MODES),
                        mode=selector.SelectSelectorMode.LIST,
                        translation_key="log_mode",
                    )
                )
            }
        )

    async def async_step_log_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose where the key changes are recorded: none, local or external.

        The external mode can only be turned on while the writer is
        confirming (see writer_status.py). Leaving it needs two confirmations.
        """
        current = log_mode(self.config_entry.options)
        errors: dict[str, str] = {}
        if self._mode_error:
            errors["base"], self._mode_error = self._mode_error, None
        status = await async_read_status(self.hass)
        await async_load_texts(self.hass)

        if user_input is not None:
            target = user_input[CONF_LOG_MODE]
            if target == current:
                return await self.async_step_init()
            if target == MODE_EXTERNAL:
                # Only now: the writer needs status/ to send its confirmation.
                status = await async_read_status(self.hass, create=True)
            if target == MODE_EXTERNAL and status.state != STATE_OK:
                errors["base"] = "writer_not_ready"
            else:
                self._mode_target = target
                self._mode_steps = _mode_steps(current, target)
                return await self._async_next_mode_step()

        return self.async_show_form(
            step_id="log_mode",
            data_schema=self._mode_schema(current),
            errors=errors,
            description_placeholders={
                "status": text(
                    self.hass,
                    f"writer_{status.state}",
                    m=minutes_since(status, dt_util.utcnow()),
                )
            },
        )

    async def _async_next_mode_step(self) -> ConfigFlowResult:
        if self._mode_steps:
            name = self._mode_steps.pop(0)
            return await getattr(self, f"async_step_{name}")()
        return await self._async_commit_mode()

    async def _async_mode_confirm(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(F_CONFIRM):
                return await self._async_next_mode_step()
            errors["base"] = "confirm_required"
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({vol.Required(F_CONFIRM, default=False): bool}),
            errors=errors,
        )

    async def async_step_mode_leave_external_1(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """First warning: the external history will be incomplete."""
        return await self._async_mode_confirm("mode_leave_external_1", user_input)

    async def async_step_mode_leave_external_2(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Second confirmation: type a word."""
        expected = text(self.hass, "confirm_word")
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(F_WORD, "").strip().upper() == expected:
                return await self._async_next_mode_step()
            errors[F_WORD] = "word_mismatch"
        return self.async_show_form(
            step_id="mode_leave_external_2",
            data_schema=vol.Schema({vol.Required(F_WORD): selector.TextSelector()}),
            errors=errors,
            description_placeholders={"word": expected},
        )

    async def async_step_mode_confirm_to_sqlite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Warn that a database is being turned on."""
        return await self._async_mode_confirm("mode_confirm_to_sqlite", user_input)

    async def async_step_mode_confirm_from_sqlite(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Warn that the local history stops growing."""
        return await self._async_mode_confirm("mode_confirm_from_sqlite", user_input)

    async def _async_mark_mode(self, current: str, target: str) -> None:
        """Write the mode change mark to the spool.

        Leaving the external mode goes through the live collector; entering it
        always writes (and may create the spool); changes between "none" and
        "sqlite" only write if the spool already exists.
        """
        if current == MODE_EXTERNAL:
            collector = self.hass.data.get(DATA_EVENT_LOG, {}).get(
                self.config_entry.entry_id
            )
            if collector is None:
                raise RuntimeError("event_log_unavailable")
            collector.mark_mode(current, target)
            return
        await self.hass.async_add_executor_job(
            append_mode_mark,
            self.hass.config.path(SPOOL_DIR, SPOOL_FILE),
            current,
            target,
            target != MODE_EXTERNAL,
        )

    async def _async_commit_mode(self) -> ConfigFlowResult:
        current = log_mode(self.config_entry.options)
        target = self._mode_target
        try:
            await self._async_mark_mode(current, target)
        except (OSError, ValueError, RuntimeError):
            _LOGGER.exception("Could not record the log mode change")
            self._mode_error = "mode_mark_failed"
            return await self.async_step_log_mode()
        options = {
            k: v for k, v in self.config_entry.options.items() if k != CONF_EXTERNAL_LOG
        }
        options[CONF_LOG_MODE] = target
        self.hass.config_entries.async_update_entry(self.config_entry, options=options)
        self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return await self.async_step_init()
