"""The "Summarize older turns" request (SPEC section 10.1, plan
docs/plans/2026-11-27-story-summary.md). Pure: no I/O.

    build_summarize_prompt(tale, path, ...) -> PromptResult

The system message as built for the story (AI Instructions, Plot
Essentials, in chronicles the outline, the Story summary so far, triggered
World Info), then the turns to summarize as messages with their roles, then
one protected user block placed like a Guided Retry request: the current
World Info cards (`summarize_wi`; only the triggered ones when all of them
would push turns out of the budget) and the request (`summarize`, then
`pov_neutral_note` when a protagonist is set, section 5.1). No
Author's Note, no mode line, no POV line, no direction, no continuity turns: the request
is about the covered turns only. `path` ends at the range's last turn, and
the turns of earlier summaries are left out (`summarized_turns="omit"`), so
the history is exactly the covered turns.

The reply has three sections (`parse_summarize`): Summary, Plot Essentials
("None." or the full revised text) and World Info changes (End scene's card
blocks, `parse_wi_edits`); the text of the World Info section that is not a
card block comes back as separate notes (`split_notes`) for the user to
route (Story summary, Plot Essentials, a new card, or nowhere).
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Mapping, Sequence

from .chronicle_prompt import (
    DEFAULT_END_SCENE_WI_LABEL, DEFAULT_END_SCENE_WI_LABEL_TRIGGERED, end_scene_cards, parse_sections, parse_wi_edits,
)
from .model import WorldInfoEntry
from .pov import Pov, neutral_part
from .prompt import Budget, BudgetError, Estimator, PromptResult, PromptSettings, build_prompt, estimate_tokens
from .story_summary import DEFAULT_SUMMARIZE_TEMPLATE
from .tale import Tale

SUMMARIZE_WI_TRIMMED = "Summarize: not all World Info cards fit the context, so only the triggered cards were sent"


def build_summarize_prompt(
    tale: Tale,
    path: Sequence[Any],
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    settings: PromptSettings | None = None,
    template: str = DEFAULT_SUMMARIZE_TEMPLATE,
    cards: Sequence[WorldInfoEntry] = (),
    world_info: Sequence[WorldInfoEntry] | None = None,
    wi_label: str = DEFAULT_END_SCENE_WI_LABEL,
    wi_label_triggered: str = DEFAULT_END_SCENE_WI_LABEL_TRIGGERED,
    scene_kwargs: Mapping[str, Any] | None = None,
    estimator: Estimator = estimate_tokens,
) -> PromptResult:
    """`path`: the story path up to the last turn to summarize (root
    excluded). `cards`: the user's World Info to show in full (enabled ones
    with text). `scene_kwargs`: a chronicle scene's builder arguments
    (chronicle_prompt._scene_kwargs, without continuity turns); the mode line
    is left out."""
    # No Author's Note and no point of view line: the summary is written
    # POV-neutral (the neutral note, section 5.1), not narrated.
    ctx = dataclasses.replace(tale.context, authors_note=dataclasses.replace(tale.context.authors_note, enabled=False),
                              pov=Pov())
    note = neutral_part(tale.context, (settings or (scene_kwargs or {}).get("settings") or PromptSettings()).pov_neutral_note)
    quiet = Tale(title=tale.title, context=ctx)
    extra = {k: v for k, v in (scene_kwargs or {}).items() if k not in ("mode_line", "lead_turns", "lead_note", "lead_wrap")}
    extra.setdefault("settings", settings or PromptSettings())
    shown_cards = [e for e in cards if e.enabled and (e.content.strip() or e.title.strip())]

    def build(shown: list[WorldInfoEntry], label: str) -> PromptResult:
        block = [(end_scene_cards(shown, label), "summarize_wi"), ("\n\n", "summarize_wi")] if shown else []
        return build_prompt(quiet, path, preset, connection_mode, budget, **extra, summarized_turns="omit",
                            revision=[*block, (template, "summarize"), *note], world_info=world_info, estimator=estimator)

    try:
        result: PromptResult | None = build(shown_cards, wi_label)
    except BudgetError:
        if not shown_cards:
            raise
        result = None  # the cards alone do not fit
    over = result is not None and result.budget is not None and result.token_estimate > result.budget
    if shown_cards and (result is None or result.dropped_turns or over):
        fired = {h.entry_id for h in (result or build([], "")).wi_fired}
        trimmed = build([e for e in shown_cards if e.id in fired], wi_label_triggered)
        trimmed.warnings.append(SUMMARIZE_WI_TRIMMED)
        return trimmed
    return result


SUMMARIZE_SECTIONS = {"summary": "summary", "plot_essentials": "plot essentials", "world_info": "world info"}
_NONE = re.compile(r"^\W*none\W*$", re.I)
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_NOTE_TITLE = re.compile(r"^\**([^:*\n]{1,60}?)\**\s*:\s*(.+)$", re.S)


def parse_summarize(text: str, cards: Sequence[WorldInfoEntry]) -> dict[str, Any]:
    """The Summarize reply: {"summary", "plot_essentials" (None: no change),
    "wi_edits" (WIEdit list), "notes" ([{"text", "title", "content"}])}.
    Without any of its headings, all of it is the summary."""
    found = parse_sections(text, SUMMARIZE_SECTIONS)
    if found is None:
        return {"summary": text.strip(), "plot_essentials": None, "wi_edits": [], "notes": []}
    pe = found.get("plot_essentials", "").strip()
    edits, leftover = parse_wi_edits(found.get("world_info", ""), cards)
    return {"summary": found.get("summary", ""), "plot_essentials": None if not pe or _NONE.match(pe) else pe,
            "wi_edits": edits, "notes": split_notes(leftover)}


def split_notes(text: str) -> list[dict[str, str]]:
    """Loose World Info text as separate notes: each list item, or each
    paragraph. A note like "Marco: bakes the bread" suggests a card titled
    "Marco" with "bakes the bread"; otherwise the title is its first words."""
    notes: list[str] = []
    for para in re.split(r"\n\s*\n", text.strip()):
        lines = [ln for ln in para.splitlines() if ln.strip()]
        if not lines:
            continue
        if any(_LIST_ITEM.match(ln) for ln in lines):
            item: list[str] = []
            for ln in lines:
                if _LIST_ITEM.match(ln) and item:
                    notes.append("\n".join(item))
                    item = []
                item.append(_LIST_ITEM.sub("", ln, count=1) if _LIST_ITEM.match(ln) else ln.strip())
            if item:
                notes.append("\n".join(item))
        else:
            notes.append("\n".join(ln.strip() for ln in lines))
    out = []
    for n in notes:
        n = n.strip()
        if not n or _NONE.match(n):
            continue
        m = _NOTE_TITLE.match(n)
        title, content = (m.group(1).strip(), m.group(2).strip()) if m else (" ".join(n.split()[:4]), n)
        out.append({"text": n, "title": title, "content": content})
    return out
