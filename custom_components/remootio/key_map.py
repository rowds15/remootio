"""Key map logic for the Remootio options flow (pure Python, no Home Assistant imports).

The key map is a dict ``{"5": "Mother", ...}`` stored in the options of the
config entry: key number (as text, because JSON object keys are text) to the
name of the holder. It only holds the *active* keys; a removed key is deleted
from the map (its number may be reused by the device later).

Every operation checks the request, returns a ``KeyChange`` with the new map
and the declaration that has to go to the event log, and never modifies its
input. Storing the map and sending the declaration is the caller's job, which
keeps this module testable on its own.

Names are unique among the active keys, ignoring case, like in the Remootio
app: that way a report of openings always shows who opened.

Errors are raised as ``KeyMapError``; ``args[0]`` is a stable code the options
flow turns into a translated message.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

from .event_log import DECLARATION_REASONS, validate_name

# Key number used by the Remootio API itself; it has no holder and is never
# part of the map.
SYSTEM_KEY_NR = 255

_LINE = re.compile(r"^\s*(\d{1,3})\s*[|=\t]\s*(.*?)\s*$")


class KeyMapError(ValueError):
    """A key operation was refused. ``args[0]`` is the error code."""


@dataclass(frozen=True)
class KeyChange:
    """New map plus the declaration to send to the event log."""

    keys: dict[str, str]
    key_nr: int
    action: str
    name: str | None
    reason: str | None


@dataclass(frozen=True)
class ImportResult:
    """Outcome of merging a pasted key list into the map."""

    keys: dict[str, str]
    added: list[int] = field(default_factory=list)
    unchanged: list[int] = field(default_factory=list)
    conflicts: list[tuple[int, str, str]] = field(default_factory=list)  # (nr, current, imported)
    clashes: list[tuple[int, str, int]] = field(default_factory=list)  # (nr, name, other nr)


def _check_nr(key_nr: object) -> int:
    if isinstance(key_nr, bool) or not isinstance(key_nr, int) or not 0 <= key_nr <= SYSTEM_KEY_NR:
        raise KeyMapError("invalid_key_nr")
    if key_nr == SYSTEM_KEY_NR:
        raise KeyMapError("reserved_key")
    return key_nr


def _clean_name(name: object) -> str:
    try:
        return validate_name(name)
    except ValueError as err:
        raise KeyMapError(err.args[0]) from None


def _current_name(keys: Mapping[str, str], key_nr: int) -> str:
    name = keys.get(str(key_nr))
    if name is None:
        raise KeyMapError("key_not_found")
    return name


def add_key(keys: Mapping[str, str], key_nr: int, name: str) -> KeyChange:
    """Add a key that is not active (never used, or previously removed)."""
    _check_nr(key_nr)
    if str(key_nr) in keys:
        raise KeyMapError("key_exists")
    clean = _clean_name(name)
    _check_unique(keys, clean, None)
    return KeyChange({**keys, str(key_nr): clean}, key_nr, "add", clean, None)


def rename_key(keys: Mapping[str, str], key_nr: int, name: str, reason: str) -> KeyChange:
    """Same person, new spelling or new name. The reason is mandatory."""
    _check_nr(key_nr)
    current = _current_name(keys, key_nr)
    clean = _clean_name(name)
    if clean == current:
        raise KeyMapError("same_name")
    _check_unique(keys, clean, key_nr)
    if reason not in DECLARATION_REASONS:
        raise KeyMapError("invalid_reason")
    return KeyChange({**keys, str(key_nr): clean}, key_nr, "rename", clean, reason)


def reassign_key(keys: Mapping[str, str], key_nr: int, name: str) -> KeyChange:
    """The key now belongs to another person."""
    _check_nr(key_nr)
    current = _current_name(keys, key_nr)
    clean = _clean_name(name)
    if clean == current:
        raise KeyMapError("same_name")
    _check_unique(keys, clean, key_nr)
    return KeyChange({**keys, str(key_nr): clean}, key_nr, "reassign", clean, None)


def remove_key(keys: Mapping[str, str], key_nr: int) -> KeyChange:
    """The key no longer exists on the device."""
    _check_nr(key_nr)
    _current_name(keys, key_nr)
    remaining = {nr: name for nr, name in keys.items() if nr != str(key_nr)}
    return KeyChange(remaining, key_nr, "remove", None, None)


def _fold(name: str) -> str:
    return name.strip().casefold()


def same_name_keys(keys: Mapping[str, str], name: str, exclude: int | None = None) -> list[int]:
    """Return the other active keys whose name is the same, ignoring case.

    Names must be unique among the active keys (the Remootio app enforces the
    same), so that a report of openings always shows who opened. The options
    flow uses this to say which key already has the name.
    """
    wanted = _fold(name)
    return sorted(
        int(nr)
        for nr, current in keys.items()
        if nr.isdigit() and _fold(current) == wanted and (exclude is None or int(nr) != exclude)
    )


def _check_unique(keys: Mapping[str, str], name: str, exclude: int | None) -> None:
    if same_name_keys(keys, name, exclude):
        raise KeyMapError("duplicate_name")


def sorted_keys(keys: Mapping[str, str]) -> list[tuple[int, str]]:
    """Return (number, name) pairs ordered by number, for the key selector."""
    return sorted((int(nr), name) for nr, name in keys.items() if nr.isdigit())


def parse_key_list(text: str) -> tuple[dict[str, str], list[tuple[int, str]]]:
    """Parse pasted text with one ``number|name`` per line.

    ``=`` or a tab also work as separator. Blank lines and lines starting with
    ``#`` are skipped. Returns the keys found and a list of
    ``(line number, error code)`` for the lines that were refused.
    """
    found: dict[str, str] = {}
    seen_names: set[str] = set()
    errors: list[tuple[int, str]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = _LINE.match(line)
        if match is None:
            errors.append((line_no, "bad_line"))
            continue
        try:
            key_nr = _check_nr(int(match.group(1)))
            name = _clean_name(match.group(2))
        except KeyMapError as err:
            errors.append((line_no, err.args[0]))
            continue
        if str(key_nr) in found:
            errors.append((line_no, "duplicate_key"))
            continue
        if _fold(name) in seen_names:
            errors.append((line_no, "duplicate_name"))
            continue
        seen_names.add(_fold(name))
        found[str(key_nr)] = name
    return found, errors


def merge_import(keys: Mapping[str, str], imported: Mapping[str, str]) -> ImportResult:
    """Merge imported keys into the map without overwriting anything.

    New keys are added; identical ones are left alone; a key that already has
    a different name is reported as a conflict and kept as it is; a new key
    whose name another active key already uses is reported as a clash and not
    added. Importing sends no declaration: the keys are assumed to be in the
    ledger already.
    """
    merged = dict(keys)
    added: list[int] = []
    unchanged: list[int] = []
    conflicts: list[tuple[int, str, str]] = []
    clashes: list[tuple[int, str, int]] = []
    for nr, name in sorted(imported.items(), key=lambda item: int(item[0])):
        if nr not in merged:
            others = same_name_keys(merged, name)
            if others:
                clashes.append((int(nr), name, others[0]))
                continue
            merged[nr] = name
            added.append(int(nr))
        elif merged[nr] == name:
            unchanged.append(int(nr))
        else:
            conflicts.append((int(nr), merged[nr], name))
    return ImportResult(merged, added, unchanged, conflicts, clashes)
