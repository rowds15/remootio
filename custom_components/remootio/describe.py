"""Build the Logbook and dashboard texts of an operation (pure Python).

``tr(key, **values)`` returns a translated text (see texts.py).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from .open_time import seconds_of
from .operation_tracker import EVENT_CLOSED, EVENT_LEFT_OPEN, EVENT_RELAY_TRIGGER, EVENT_TYPES

Translate = Callable[..., str]
Localize = Callable[[datetime], datetime]
_KEY_TYPES = {"master key": "card_key_master", "guest key": "card_key_guest",
              "api key": "card_key_api"}


def _parts(seconds: int) -> tuple[int, int, int]:
    """Hours, minutes, seconds; from one hour on, rounded to minutes."""
    if seconds >= 3600:
        hours, minutes = divmod(round(seconds / 60), 60)
        return hours, minutes, 0
    return 0, *divmod(seconds, 60)


def duration_text(tr: Translate, seconds: int) -> str:
    """"45 seconds", "7 minutes and 45 seconds", "1 hour and 30 minutes"."""
    parts = [
        tr(f"duration_{unit}" if value == 1 else f"duration_{unit}s", n=value)
        for unit, value in zip(("hour", "minute", "second"), _parts(seconds))
        if value
    ]
    if not parts:
        return tr("duration_seconds", n=0)
    if len(parts) == 2:
        return tr("duration_both", hours=parts[0], minutes=parts[1])
    return parts[0]


def short_duration(seconds: int) -> str:
    """Compact form for the card: "45 s", "7 min 45 s", "1 h 31 min"."""
    text = " ".join(
        f"{value} {unit}" for unit, value in zip(("h", "min", "s"), _parts(seconds)) if value
    )
    return text or "0 s"


def activity_text(tr: Translate, data: Mapping[str, Any]) -> str:
    """Sentence of the Logbook for one operation."""
    etype = data.get("event_type")
    if etype == EVENT_RELAY_TRIGGER:
        return tr("activity_relay_trigger",
                  who=data.get("key_name") or tr("activity_unknown_key"),
                  via=data.get("via") or "?")
    if etype == EVENT_LEFT_OPEN and seconds_of(data):
        return tr("activity_left_open_for", duration=duration_text(tr, seconds_of(data)))
    if etype == EVENT_CLOSED:
        return tr("activity_closed", duration=duration_text(tr, seconds_of(data)))
    if etype in EVENT_TYPES:
        return tr(f"activity_{etype}")
    return str(etype)


def _when_text(tr: Translate, op: Mapping[str, Any], local: Localize) -> str:
    """Second line of a "left open" entry: since when, or from-to, and how long."""
    if not op.get("started_at"):
        return ""
    start = local(datetime.fromisoformat(op["started_at"]))
    begin = start.strftime("%d/%m %H:%M")
    value = short_duration(seconds_of(op))
    if op.get("open"):
        return f'{tr("card_since", start=begin)} · {tr("card_duration", duration=value)}'
    if op.get("ended_at"):
        end = local(datetime.fromisoformat(op["ended_at"]))
        until = end.strftime("%H:%M" if end.date() == start.date() else "%d/%m %H:%M")
        return f'{begin} – {until} · {tr("card_duration", duration=value)}'
    # The closing was never seen: give no end time.
    return f'{begin} · {tr("card_duration", duration=tr("card_more_than", duration=value))}'


def card_fields(
    tr: Translate, op: Mapping[str, Any], local: Localize = lambda moment: moment
) -> dict[str, str]:
    """Short labels of one operation for a dashboard card."""
    etype, via, nr = op.get("event_type"), op.get("via"), op.get("key_nr")
    if etype == EVENT_RELAY_TRIGGER:
        name = op.get("key_name") or tr("activity_unknown_key")
        label = f"{name} (#{nr})"
    else:
        label = tr(f"card_{etype}") if etype in EVENT_TYPES else str(etype)
        if etype == EVENT_LEFT_OPEN and not op.get("open"):
            label = tr("card_was_left_open")
    key_type = _KEY_TYPES.get(op.get("key_type") or "")
    return {
        "when_text": _when_text(tr, op, local) if etype == EVENT_LEFT_OPEN else "",
        "text": label,
        "via_text": tr("card_via", via=via.capitalize()) if via else "",
        "key_type_text": tr(key_type) if key_type else "",
    }
