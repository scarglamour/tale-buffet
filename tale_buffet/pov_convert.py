"""Convert point of view on import (SPEC section 15, 5.1; plan docs/plans/2026-11-30-pov-setting.md). Pure: no I/O.

    build_pov_convert_prompt(context, target, ...) -> PromptResult
    parse_pov_convert(text) -> {"instructions", "plot_essentials", "authors_note", "card",
                                "opening", "summary", "missing"} (None: no change)
    apply_pov_convert(context, accepted) -> the converted Context
    build_pov_card_prompt(card, mode, name, ...) / parse_pov_card(text): one World Info entry

One request (action and log part `pov_convert`): `pov_convert_template` in
the system message ({name} is the protagonist's name), then one protected
user message (source `pov_convert`): the AI Instructions, Plot Essentials and
Author's Note as they are, the protagonist card when one was picked, and the
target. The reply has End scene's section format: four sections, the card's
as `Title:`, `Keys:` and the entry. With the dialog's ticks (2026-12-13) two
more sections go both ways: the opening turn (rewritten as prose in the
chosen point of view, not made neutral) and the Story summary.

Second-person World Info entries (2026-12-15) are converted one request per
card (action `pov_convert_card`, `pov_convert_card_template`): the card and
the target in, the entry rewritten POV-neutral out.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, Mapping

from .chat_prompt import build_reference_prompt
from .chronicle_prompt import parse_sections
from .model import Context, ModelError, WorldInfoEntry, as_object, as_text, card_time
from .pov import MODE_NAMES, MODES, Pov, check, protagonist
from .prompt import PH_THINK_TRIGGER, Budget, Estimator, PromptResult, _Part, estimate_tokens

DEFAULT_POV_CONVERT_TEMPLATE = """You are converting an interactive story's setup so that it no longer depends on a point of view. The app adds its own point-of-view rule; the fields must not contain one.

Rewrite the fields below:
1. AI Instructions: remove every rule about point of view or how to address the player (second person, "you", "I"). Keep every other rule word for word.
2. Plot Essentials: write them in the third person about {name}. Never use "you" for {name}. Move descriptions of {name} (appearance, background, abilities, personality) into the protagonist card; keep the situation, the world and the other characters here.
3. Author's Note: remove point-of-view instructions; keep the rest, in the third person.
4. Protagonist card: one entry in the third person about {name}, with what was in the old card and what you moved out of Plot Essentials. Title: {name}. Keys: {name} and short forms of it, not "you".
Do not invent facts and do not drop any. Keep each text about as long as before.

5. Opening (only when the request has an OPENING section): the story's first passage. Unlike the fields, it is story prose: rewrite it in the point of view named under TARGET, following {name}. Keep its content, length and formatting.
6. Story summary (only when the request has a STORY SUMMARY section): write it in the third person about {name}, like the Plot Essentials.

Reply with exactly these sections and nothing else (Opening and Story summary only when the request has them):
## AI Instructions
## Plot Essentials
## Author's Note
## Protagonist card
Title: ...
Keys: ..., ...
<entry>
## Opening
## Story summary"""

DEFAULT_POV_CONVERT_CARD_TEMPLATE = """You are converting one World Info entry of an interactive story so that it no longer depends on a point of view. The entry below is written in the second person ("you", "your"); "you" is the protagonist, {name}.

Rewrite the entry in the third person about {name}. Never use "you" for {name}. Keep every fact and do not invent any; keep it about as long as before and keep its formatting. The title and keys are given for context: do not change them.

Reply with the rewritten entry only, nothing else."""

LABELS = (
    ("instructions", "## AI INSTRUCTIONS"),
    ("plot_essentials", "## PLOT ESSENTIALS"),
    ("authors_note", "## AUTHOR'S NOTE"),
    ("card", "## PROTAGONIST CARD"),
    ("opening", "## OPENING"),
    ("summary", "## STORY SUMMARY"),
    ("target", "## TARGET"),
)
FIELDS = ("instructions", "plot_essentials", "authors_note")
# Optional parts (2026-12-13): sent and returned only when the dialog ticks them.
EXTRA = ("opening", "summary")
EXTRA_NAMES = {"opening": "Opening turn", "summary": "Opening summary"}
SECTIONS = {"instructions": "ai instructions", "plot_essentials": "plot essentials", "authors_note": "author",
            "card": "protagonist card", "opening": "opening", "summary": "story summary"}
_NONE = re.compile(r"^\W*none\W*$", re.I)
_TITLE_LINE = re.compile(r"^\s*\**title\**\s*:\**\s*(.*)$", re.I)
_KEYS_LINE = re.compile(r"^\s*\**keys\**\s*:\**\s*(.*)$", re.I)
SOURCE = "pov_convert"


def render_template(template: str, name: str) -> str:
    return template.replace("{name}", name.strip())


def template_lacks(template: str) -> list[str]:
    """The optional parts a (saved) template has no section for: a template
    from before 2026-12-13 does not ask for them."""
    found = parse_sections(template, {k: SECTIONS[k] for k in EXTRA}) or {}
    return [k for k in EXTRA if k not in found]


def _card_text(card: WorldInfoEntry) -> str:
    return f"Title: {card.title.strip()}\nKeys: {', '.join(k.strip() for k in card.keys if k.strip())}\n{card.content.strip()}"


def build_pov_convert_prompt(
    context: Context,
    name: str,
    card: WorldInfoEntry | None = None,
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    template: str = DEFAULT_POV_CONVERT_TEMPLATE,
    thinking: bool = False,
    effort: str | None = None,
    estimator: Estimator = estimate_tokens,
    mode: str | None = None,
    opening: str | None = None,
    summary: str | None = None,
) -> PromptResult:
    """The request: the template in the system message, the fields in one
    protected user message. `card`: the protagonist's card, when one was picked.
    `opening` / `summary` (None: not ticked): the first turn's text and the
    Story summary; with the opening, the target names the point of view (`mode`)."""
    target = f"Protagonist: {name.strip()}"
    if opening is not None and mode in MODE_NAMES:
        target = f"Point of view: {MODE_NAMES[mode]}\n{target}"
    texts = {
        "instructions": context.instructions,
        "plot_essentials": context.plot_essentials,
        "authors_note": context.authors_note.text,
        "card": "" if card is None else _card_text(card),
        "opening": opening or "",
        "summary": summary or "",
        "target": target,
    }
    given = {"card": card is not None, "opening": opening is not None, "summary": summary is not None}
    head: list[_Part] = [_Part(placeholder=PH_THINK_TRIGGER)]
    if template.strip():
        head.append(_Part(render_template(template, name), "pov_convert_template"))

    def sections(_kept: Any, _omitted: int) -> list[list[_Part]]:
        out: list[list[_Part]] = []
        for key, label in LABELS:
            text = texts[key]
            if not given.get(key, True):
                continue
            out.append([_Part(label, f"label:pov_convert_{key}"), _Part("\n"),
                        _Part(text.strip() or "(empty)", f"{SOURCE}:{key}")])
        return out

    return build_reference_prompt(
        head, sections, [], [], preset, connection_mode, budget, thinking=thinking, effort=effort,
        omitted_template="", estimator=estimator, reference_in_user=True, reference_source=SOURCE,
        fixed_what="the conversion request and the fields",
    )


def parse_card(text: str, default_title: str = "") -> dict[str, Any] | None:
    """The protagonist card section: `Title:`, `Keys:` (either may be missing)
    and the entry. None for an empty section or "None."."""
    if not text.strip() or _NONE.match(text.strip()):
        return None
    lines = text.strip().splitlines()
    title, keys = default_title, None
    while lines and (lines[0].strip() == "" or _TITLE_LINE.match(lines[0]) or _KEYS_LINE.match(lines[0])):
        line = lines.pop(0)
        if m := _TITLE_LINE.match(line):
            title = m.group(1).strip().strip("*").strip() or default_title
        elif m := _KEYS_LINE.match(line):
            keys = [k.strip() for k in m.group(1).split(",") if k.strip()]
    content = "\n".join(lines).strip()
    if not content:
        return None
    return {"title": title, "keys": keys if keys is not None else ([title] if title else []), "content": content}


def parse_pov_convert(text: str, name: str = "", requested: tuple[str, ...] | list[str] = ()) -> dict[str, Any] | None:
    """The reply's sections; a missing, empty or "None." section is None
    (no change for that field). None when the reply has none of the headings.
    `requested`: the optional parts sent (EXTRA); `missing` lists those the
    reply has no section for (a saved template that does not ask for them)."""
    found = parse_sections(text, SECTIONS)
    if found is None:
        return None
    out: dict[str, Any] = {}
    for key in (*FIELDS, *EXTRA):
        body = (found.get(key) or "").strip()
        out[key] = None if not body or _NONE.match(body) or (key in EXTRA and key not in requested) else body
    out["card"] = parse_card(found.get("card") or "", name)
    out["missing"] = [k for k in EXTRA if k in requested and k not in found]
    return out


def has_changes(reply: Mapping[str, Any]) -> bool:
    """Any section with a proposed change (not `missing`)."""
    return any(reply.get(k) is not None for k in (*FIELDS, *EXTRA, "card"))


@dataclass
class Accepted:
    """What the user accepted in the review: the checked fields' new texts
    (a field left out: unchanged), the card (None: unchanged), the mode and
    the protagonist (`card_id`: the picked card, changed in place; None: a new card)."""

    mode: str
    name: str
    card_id: str | None
    fields: dict[str, str]
    card: dict[str, Any] | None
    opening: str | None = None  # the first turn's new text (None: unchanged; the session edits the turn)

    @classmethod
    def from_dict(cls, d: Any) -> Accepted:
        d = as_object(d, "the accepted conversion")
        mode = d.get("mode", "third")
        if mode not in MODES:
            raise ModelError(f"mode must be one of {', '.join(MODES)}")
        fields = dict(as_object(d.get("fields"), "fields", optional=True))
        opening = fields.pop("opening", None)
        unknown = set(fields) - set(FIELDS) - {"summary"}
        if unknown:
            raise ModelError(f"fields: unknown field(s) {', '.join(sorted(unknown))}")
        card = d.get("card")
        if card is not None:
            card = as_object(card, "card")
            keys = card.get("keys") or []
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                raise ModelError("card.keys must be a list of text")
            card = {"title": as_text(card.get("title"), "card.title"), "keys": [k.strip() for k in keys if k.strip()],
                    "content": as_text(card.get("content"), "card.content")}
        return cls(mode=mode, name=as_text(d.get("name"), "name"),
                   card_id=as_text(d.get("card_id"), "card_id") or None,
                   fields={k: as_text(v, k) for k, v in fields.items()}, card=card,
                   opening=None if opening is None else as_text(opening, "opening"))


def apply_pov_convert(context: Context, accepted: Accepted, *, new_id: Any = None, now: Any = card_time) -> Context:
    """A copy of `context` with the accepted conversion: the checked fields
    replaced (`summary`: the opening Story summary), the card changed (or
    created) and pinned (`always_on`), and `pov` set with the protagonist
    linked to that card. The opening turn is not in the context: the session
    edits it (`accepted.opening`)."""
    ctx = Context.from_dict(copy.deepcopy(context.to_dict()))
    for key, text in accepted.fields.items():
        if key == "authors_note":
            ctx.authors_note.text = text
        else:
            setattr(ctx, key, text)
    card = next((c for c in ctx.world_info if c.id == accepted.card_id), None) if accepted.card_id else None
    if accepted.card is not None:
        if card is None:
            card = WorldInfoEntry() if new_id is None else WorldInfoEntry(id=new_id())
            ctx.world_info.append(card)
        card.title = accepted.card["title"].strip() or accepted.name.strip()
        card.keys = list(accepted.card["keys"])
        card.content = accepted.card["content"]
        card.updated_at = now()
    if card is not None:
        card.always_on = True
        card.enabled = True
    pov = Pov(mode=accepted.mode, name=accepted.name.strip(), card_id=card.id if card is not None else None)
    pov.name = protagonist(pov, ctx.world_info).name
    problem = check(pov, ctx.world_info)
    if problem:
        raise ModelError(problem)
    ctx.pov = pov
    return ctx


# --------------------------------------------------------------------------- #
# One World Info entry (2026-12-15): the sequential card run
# --------------------------------------------------------------------------- #

CARD_LABELS = (("card", "## WORLD INFO ENTRY"), ("target", "## TARGET"))
CARD_SOURCE = "pov_convert_card"
_ENTRY_HEADING = re.compile(r"^\s*#{1,6}\s*(?:world info )?entry\b.*$", re.I)


def build_pov_card_prompt(
    card: WorldInfoEntry,
    mode: str,
    name: str,
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    template: str = DEFAULT_POV_CONVERT_CARD_TEMPLATE,
    thinking: bool = False,
    effort: str | None = None,
    estimator: Estimator = estimate_tokens,
) -> PromptResult:
    """One card's request: the template in the system message ({name}), the
    card (title, keys, entry) and the target (the point of view, the
    protagonist) in one protected user message."""
    texts = {"card": _card_text(card),
             "target": f"Point of view: {MODE_NAMES.get(mode, mode)}\nProtagonist: {name.strip()}"}
    head: list[_Part] = [_Part(placeholder=PH_THINK_TRIGGER)]
    if template.strip():
        head.append(_Part(render_template(template, name), "pov_convert_card_template"))

    def sections(_kept: Any, _omitted: int) -> list[list[_Part]]:
        return [[_Part(label, f"label:pov_convert_card_{key}"), _Part("\n"), _Part(texts[key], f"{CARD_SOURCE}:{key}")]
                for key, label in CARD_LABELS]

    return build_reference_prompt(
        head, sections, [], [], preset, connection_mode, budget, thinking=thinking, effort=effort,
        omitted_template="", estimator=estimator, reference_in_user=True, reference_source=CARD_SOURCE,
        fixed_what="the conversion request and the entry",
    )


def parse_pov_card(text: str) -> str | None:
    """The rewritten entry: the reply, without a leading `## Entry` heading
    or `Title:` / `Keys:` lines a model may repeat. None: empty or "None."."""
    lines = text.strip().splitlines()
    while lines and (not lines[0].strip() or _ENTRY_HEADING.match(lines[0])
                     or _TITLE_LINE.match(lines[0]) or _KEYS_LINE.match(lines[0])):
        lines.pop(0)
    body = "\n".join(lines).strip()
    return None if not body or _NONE.match(body) else body


__all__ = ["DEFAULT_POV_CONVERT_TEMPLATE", "DEFAULT_POV_CONVERT_CARD_TEMPLATE", "build_pov_convert_prompt",
           "parse_pov_convert", "parse_card", "apply_pov_convert", "Accepted", "render_template", "template_lacks",
           "has_changes", "build_pov_card_prompt", "parse_pov_card", "EXTRA", "EXTRA_NAMES"]
