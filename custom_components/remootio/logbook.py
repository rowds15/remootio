"""Describe the Remootio operation events in the Home Assistant Logbook."""
from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import Event, HomeAssistant, callback

from .const import DOMAIN
from .describe import activity_text
from .operation_tracker import EVENT_REMOOTIO_OPERATION
from .texts import text

# Keys of the dict the Logbook expects (LOGBOOK_ENTRY_NAME, _MESSAGE and
# _ENTITY_ID in homeassistant.components.logbook).
_NAME = "name"
_MESSAGE = "message"
_ENTITY_ID = "entity_id"


@callback
def async_describe_events(
    hass: HomeAssistant,
    async_describe_event: Callable[[str, str, Callable[[Event], dict[str, str]]], None],
) -> None:
    """Describe the Remootio operation event."""

    @callback
    def async_describe_logbook_event(event: Event) -> dict[str, str]:
        data = event.data
        entity_id = data.get("entity_id")
        state = hass.states.get(entity_id) if entity_id else None
        description = {
            _NAME: state.name if state else "Remootio",
            _MESSAGE: activity_text(lambda key, **kw: text(hass, key, **kw), data),
        }
        if entity_id:
            description[_ENTITY_ID] = entity_id
        return description

    async_describe_event(DOMAIN, EVENT_REMOOTIO_OPERATION, async_describe_logbook_event)
