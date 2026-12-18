"""Format versions of every document kind (SPEC section 4.5). Pure: no I/O.

Each kind keeps its own `version`. Files written by 1.0 open in every later
version (older formats are migrated at load). From 1.0 on, a change an older
reader could silently lose or misread bumps that kind's version; a purely
optional field may be added without a bump but is listed in SPEC section 4.5
with its date.

A file whose version is higher than this build knows is *newer*: tales,
chats and chronicles open read-only (`check` / `newer_note`), library import
skips such documents, settings, presets and config are used as far as they
are understood and not rewritten, and a newer package manifest does not run.

Changing a value here: never regenerate `tests/compat/<version>/`; add a
new folder for the new baseline (`tools/make_compat_fixtures.py`).
"""

from __future__ import annotations

import copy
from typing import Any

# The highest version of each kind this build reads and writes.
CURRENT: dict[str, int] = {
    "tale": 2,  # 1, or 2 when a turn's script data is stored as a delta (section 18)
    "chat": 2,
    "chronicle": 3,
    "library": 3,
    "settings": 1,
    "data_folder": 1,  # the marker file `tale-buffet-data.json`; its key is `format`
    "package": 1,  # a script package's `package.json`
    "preset": 1,
    "config": 1,
}

NOUNS: dict[str, str] = {
    "tale": "tale", "chat": "chat", "chronicle": "chronicle", "library": "library export",
    "settings": "settings file", "data_folder": "data folder marker", "package": "script package",
    "preset": "preset", "config": "connections file",
}

# The key the version is stored under (the data folder marker says `format`).
KEYS: dict[str, str] = {"data_folder": "format", "library": "version"}


class FormatError(ValueError):
    """A version that is not a whole number >= 1."""


def version_of(kind: str, data: Any) -> int:
    """The file's version: missing reads as 1 (files written before a kind had one)."""
    if not isinstance(data, dict):
        return 1
    v = data.get(KEYS.get(kind, "version"), 1)
    if v is None:
        return 1
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        raise FormatError(f"{NOUNS[kind]} format version {v!r} is not a whole number >= 1")
    return v


def check(kind: str, data: Any) -> int | None:
    """None when this build reads the file's version; else that (newer) version."""
    v = version_of(kind, data)
    return v if v > CURRENT[kind] else None


def newer_note(kind: str, version: int) -> str:
    """The read-only bar of a newer tale, chat or chronicle."""
    return (f"Made by a newer Tale Buffet (format {version}; this version reads up to {CURRENT[kind]}). "
            "Shown read-only so nothing is lost.")


def newer_short(kind: str, version: int) -> str:
    """For notes about settings, presets, config and packages."""
    return f"made by a newer Tale Buffet (format {version}; this version reads up to {CURRENT[kind]})"


READ_ONLY_REFUSAL = ("This {noun} was made by a newer Tale Buffet and is open read-only, so nothing is lost. "
                     "Duplicate it to get a copy you can change.")


def refusal(kind: str) -> str:
    return READ_ONLY_REFUSAL.format(noun=NOUNS[kind])


DUPLICATE_WARNING = ("The copy is saved in this version's format: anything this version does not know "
                     "(fields added by the newer Tale Buffet) is left out of it. The original file stays as it is.")


# --------------------------------------------------------------------------- #
# Unknown keys (kept through load and save in tales and chronicles)
# --------------------------------------------------------------------------- #


def extra_of(d: Any, known: Any) -> dict[str, Any]:
    """The keys of `d` this version does not know, deep-copied, to be written back unchanged."""
    if not isinstance(d, dict):
        return {}
    return {k: copy.deepcopy(v) for k, v in d.items() if k not in known}


def with_extra(d: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """`d` with the unknown keys added back (known keys win)."""
    if not extra:
        return d
    out = {k: copy.deepcopy(v) for k, v in extra.items() if k not in d}
    out.update(d)
    return out
