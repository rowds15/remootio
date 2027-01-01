"""User-facing texts used from code, taken from the translation files.

They live under "exceptions" in strings.json and translations/*.json, the
section of a custom integration that accepts free message keys. Loaded once in
the system language (English fills any missing key) and then read
synchronously, as the Logbook and the sensors need.
"""
from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN

DATA_TEXTS = "remootio_texts"
_PREFIX = f"component.{DOMAIN}.exceptions."


async def async_load_texts(hass: HomeAssistant) -> None:
    """Load the texts in the system language."""
    found = await async_get_translations(
        hass, hass.config.language, "exceptions", [DOMAIN]
    )
    hass.data[DATA_TEXTS] = {
        key[len(_PREFIX):].removesuffix(".message"): value
        for key, value in found.items()
        if key.startswith(_PREFIX)
    }


def text(hass: HomeAssistant, key: str, **values: object) -> str:
    """Return one text with its placeholders filled (the key if not loaded)."""
    template = hass.data.get(DATA_TEXTS, {}).get(key)
    return key if template is None else template.format(**values)


def default_key_name(hass: HomeAssistant, key_nr: int) -> str | None:
    """Name of a key that is not in the map, or None to keep the built-in one."""
    if DATA_TEXTS not in hass.data or key_nr == 255:
        return None
    if key_nr in (0, 1):
        return text(hass, f"key_name_{key_nr}")
    return text(hass, "key_name_other", nr=key_nr)
