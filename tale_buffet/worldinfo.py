"""World Info keyword triggering (CLAUDE.md section 6.2). Pure functions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Iterable, Sequence

from .model import WorldInfoEntry


@dataclass(frozen=True)
class WIHit:
    entry_id: str
    title: str
    trigger: str  # the key that matched, or "always_on"
    found_in: str | None  # source of the matching text (e.g. "turn:<id>"), None for always_on

    def to_dict(self) -> dict:
        return {
            "entry_id": self.entry_id,
            "title": self.title,
            "trigger": self.trigger,
            "found_in": self.found_in,
        }


@lru_cache(maxsize=1024)
def key_pattern(key: str, whole_word: bool = True) -> re.Pattern[str]:
    escaped = re.escape(key.strip())
    if whole_word:
        # \w lookarounds instead of \b so keys starting/ending in punctuation still work.
        escaped = rf"(?<!\w){escaped}(?!\w)"
    return re.compile(escaped, re.IGNORECASE)


def trigger_world_info(
    entries: Iterable[WorldInfoEntry],
    scan_texts: Sequence[tuple[str, str]],
    *,
    whole_word: bool = True,
) -> list[WIHit]:
    """Return the entries to include, in tale-file order.

    `scan_texts` is a list of (source, text) pairs, oldest first. For each
    entry the reported trigger is its first key (in key order) that matches,
    located in the newest text containing it.
    """
    hits: list[WIHit] = []
    for entry in entries:
        if not entry.enabled or not entry.content.strip():
            continue
        if entry.always_on:
            hits.append(WIHit(entry.id, entry.title, "always_on", None))
            continue
        hit = _match_entry(entry, scan_texts, whole_word)
        if hit is not None:
            hits.append(hit)
    return hits


def _match_entry(
    entry: WorldInfoEntry, scan_texts: Sequence[tuple[str, str]], whole_word: bool
) -> WIHit | None:
    for key in entry.keys:
        if not key.strip():
            continue
        pattern = key_pattern(key, whole_word)
        for source, text in reversed(scan_texts):
            if pattern.search(text):
                return WIHit(entry.id, entry.title, key, source)
    return None
