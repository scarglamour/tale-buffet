"""Point of view and protagonist (SPEC section 5.1, plan docs/plans/2026-11-30-pov-setting.md). Pure: no I/O.

POV (how the narrator tells the story) and the protagonist (whom it follows)
are settings, `context.pov`, not text in the fields. The fields are
POV-neutral: written in the third person about the named protagonist. The
app adds one line (`line_for`, source `pov`) and never edits the user's text;
`conflicts` lists what in the fields contradicts the setting (warnings only).

    Pov                          the setting (mode, protagonist name, card id)
    protagonist(pov, cards)      -> Protagonist (the name to show and send)
    line_for(pov, name, lines)   -> the POV line, or None
    neutral_note(name, template) -> the one-off requests' extra line, or ""
    conflicts(context, pov, ...) -> [Conflict]
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

MODES = ("fields", "adventure", "second", "third", "first")
MODE_NAMES = {
    "fields": "From the fields",
    "adventure": "Adventure",
    "second": "Second person",
    "third": "Third person",
    "first": "First person",
}
# Modes the line cannot be written for without a protagonist's name.
NEEDS_NAME = ("adventure", "second", "first")

DEFAULT_LINES: dict[str, str] = {
    "adventure": '[Point of view: the player writes as {name} in the first person ("I"); narrate in the second '
                 'person, addressing {name} as "you".]',
    "second": '[Point of view: second person. "You" is {name}, in the player\'s turns and in the narration.]',
    "third": '[Point of view: third person, following {name}. Never address {name} or the reader as "you".]',
    "third_unnamed": '[Point of view: third person. Never address the reader as "you".]',
    "first": "[Point of view: first person. The narration is {name}'s own voice (\"I\").]",
}
DEFAULT_NEUTRAL_NOTE = 'Write in the third person; the protagonist is {name}. Never call {name} "you".'
CARD_DELETED_NOTE = "The protagonist's card was deleted"


@dataclass
class Pov:
    mode: str = "fields"
    name: str = ""  # the protagonist's name (kept updated to the card's title)
    card_id: str | None = None  # the protagonist's World Info card

    def is_default(self) -> bool:
        """Saved only when not: the mode is `fields` and no protagonist is set."""
        return self.mode == "fields" and not self.name.strip() and self.card_id is None

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "protagonist": {"name": self.name, "card_id": self.card_id}}

    @classmethod
    def from_dict(cls, d: Any, where: str = "pov") -> Pov:
        from .model import ModelError, as_object, as_optional_text, as_text

        d = as_object(d, where, optional=True)
        mode = d.get("mode", "fields")
        if mode not in MODES:
            raise ModelError(f"{where}.mode must be one of {', '.join(MODES)}")
        p = as_object(d.get("protagonist"), f"{where}.protagonist", optional=True)
        return cls(mode=mode, name=as_text(p.get("name"), f"{where}.protagonist.name"),
                   card_id=as_optional_text(p.get("card_id"), f"{where}.protagonist.card_id") or None)

    def copy(self) -> Pov:
        return Pov(self.mode, self.name, self.card_id)


@dataclass
class Protagonist:
    name: str  # what is shown and sent ("" : none)
    card_deleted: bool = False  # linked to a card that is gone: the stored name is used


def _card(cards: Sequence[Any], card_id: str | None) -> Any:
    return next((c for c in cards if c.id == card_id), None) if card_id else None


def protagonist(pov: Pov, cards: Sequence[Any]) -> Protagonist:
    """The protagonist's name: the linked card's current title (renaming the
    card renames the protagonist), else the stored name."""
    if pov.card_id:
        card = _card(cards, pov.card_id)
        if card is None:
            return Protagonist(" ".join(pov.name.split()), card_deleted=True)
        title = " ".join(card.title.split())
        return Protagonist(title or " ".join(pov.name.split()))
    return Protagonist(" ".join(pov.name.split()))


def normalized(pov: Pov, cards: Sequence[Any]) -> Pov:
    """`pov` as saved: the name updated to the linked card's title."""
    out = pov.copy()
    out.name = protagonist(pov, cards).name
    return out


def check(pov: Pov, cards: Sequence[Any]) -> str | None:
    """Why `pov` cannot be saved (a mode that needs a name has none), or None."""
    if pov.mode in NEEDS_NAME and not protagonist(pov, cards).name:
        return f"{MODE_NAMES[pov.mode]} needs the protagonist's name"
    return None


def line_for(pov: Pov, name: str, lines: Mapping[str, str] | None = None) -> str | None:
    """The POV line for the prompt, or None (`fields`, or no name for a mode that needs one)."""
    lines = DEFAULT_LINES if lines is None else lines
    if pov.mode == "fields":
        return None
    name = name.strip()
    if not name:
        if pov.mode != "third":
            return None
        key = "third_unnamed"
    else:
        key = pov.mode
    text = lines.get(key, DEFAULT_LINES[key]).replace("{name}", name)
    return text if text.strip() else None


def neutral_note(name: str, template: str = DEFAULT_NEUTRAL_NOTE) -> str:
    """The line added to one-off requests that write into the fields, when a protagonist is set."""
    return template.replace("{name}", name.strip()) if name.strip() and template.strip() else ""


def neutral_part(context: Any, template: str = DEFAULT_NEUTRAL_NOTE) -> list[tuple[str, str]]:
    """The neutral note as a request part (source `pov_neutral_note`) for
    `context` (its `pov` and cards), after a one-off request's template; [] without a protagonist."""
    pov = getattr(context, "pov", None)
    if pov is None:
        return []
    note = neutral_note(protagonist(pov, context.world_info).name, template)
    return [("\n" + note, "pov_neutral_note")] if note else []


def describe(pov: Pov, name: str) -> str:
    """The setting in words (the Plan reference's `## POINT OF VIEW`)."""
    text = MODE_NAMES[pov.mode]
    return f"{text}. Protagonist: {name}." if name.strip() else f"{text}."


# --------------------------------------------------------------------------- #
# Conflict check (warnings only). The rules are here and only here, so the
# field guide can quote them (RULES).
# --------------------------------------------------------------------------- #

POV_WORDING = re.compile(
    r"\b(?:(first|second|third)[- ]person|point of view|POV|address(?:es|ing)? (?:the player|the user|me|them) as)\b",
    re.I,
)
YOU_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:you are|you're|you’re|your)\b", re.I | re.M)
YOU_WORD = re.compile(r"\b(?:you|your|yourself)\b", re.I)
YOU_WORD_LIMIT = 3
YOU_TITLES = ("you", "player", "me")
YOU_KEY = "you"
# Each mode's narration person: wording that names it does not contradict it.
_MODE_PERSON = {"adventure": "second", "second": "second", "third": "third", "first": "first"}

RULES = (
    "Point-of-view wording in AI Instructions, Plot Essentials or the Author's Note "
    "(\"first/second/third person\", \"point of view\", \"POV\", \"address the player/user/me/them as\") "
    "that is not the chosen person; for Third and First person, Plot Essentials or a card addressing \"you\" "
    "(a line starting with \"You are\", \"You're\" or \"Your\", or 3 or more \"you\", \"your\" or \"yourself\"); "
    "cards titled You, Player or Me, or with the key \"you\"."
)


@dataclass
class Conflict:
    field: str  # instructions | plot_essentials | authors_note | world_info:<id>
    label: str  # the field in words
    match: str  # the matched text
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"field": self.field, "label": self.label, "match": self.match, "message": self.message}


def _addresses_you(text: str) -> str | None:
    m = YOU_LINE.search(text)
    if m:
        return m.group(0).strip()
    words = YOU_WORD.findall(text)
    if len(words) >= YOU_WORD_LIMIT:
        return f"{len(words)}× “you”"
    return None


def addresses_you(card: Any) -> str | None:
    """What makes an enabled card read as written in the second person (the
    flag in the POV notes), or None. The one check for the flags and for the
    second-person card run (2026-12-15)."""
    return _addresses_you(card.content) if card.enabled else None


def second_person_cards(cards: Sequence[Any], pov: Pov) -> list[Any]:
    """The cards the World Info card run converts (2026-12-15): those flagged
    as addressing "you" on a Third or First person story, without the
    protagonist's card (the main conversion rewrites that one). `cards`: the
    user's cards (script cards are not in the context)."""
    if pov.mode not in ("third", "first"):
        return []
    return [c for c in cards if c.id != pov.card_id and addresses_you(c)]


def has_you_key(card: Any) -> bool:
    return any(k.strip().casefold() == YOU_KEY for k in card.keys)


def conflicts(context: Any, pov: Pov, *, instructions: str | None = None, name: str | None = None) -> list[Conflict]:
    """What in the fields contradicts `pov`. `context`: a tale's Context or a
    scene's SceneContext (its `instructions`, when it has none, come from
    the argument). `name`: the protagonist's name (default: resolved from
    the context's cards). Empty for `fields`."""
    if pov.mode == "fields":
        return []
    cards = list(getattr(context, "world_info", []) or [])
    if name is None:
        name = protagonist(pov, cards).name
    who = name or "the protagonist"
    an = getattr(context, "authors_note", None)
    texts = [
        ("instructions", "AI Instructions",
         instructions if instructions is not None else getattr(context, "instructions", "")),
        ("plot_essentials", "Plot Essentials", getattr(context, "plot_essentials", "")),
        ("authors_note", "The Author's Note", an.text if an is not None else ""),
    ]
    person = _MODE_PERSON[pov.mode]
    out: list[Conflict] = []
    for key, label, text in texts:
        for m in POV_WORDING.finditer(text or ""):
            if m.group(1) and m.group(1).lower() == person:
                continue
            out.append(Conflict(key, label, m.group(0),
                                f"{label} mention{'s' if key == 'authors_note' else ''} “{m.group(0)}”. "
                                f"Remove it: the Point of view setting decides it ({MODE_NAMES[pov.mode]})."))
            break  # one per field
    if pov.mode in ("third", "first"):
        found = _addresses_you(texts[1][2] or "")
        if found:
            out.append(Conflict("plot_essentials", "Plot Essentials", found,
                                f"Plot Essentials address “you”. Rewrite them about {who} "
                                f"(the fields are written in the third person)."))
        for c in cards:
            found = addresses_you(c)
            if found:
                title = c.title.strip() or "Untitled"
                out.append(Conflict(f"world_info:{c.id}", f"Card “{title}”", found,
                                    f"The card “{title}” addresses “you”. Rewrite it about {who} "
                                    f"(the fields are written in the third person)."))
    for c in cards:
        if not c.enabled:
            continue
        title = c.title.strip()
        if title.casefold() in YOU_TITLES or has_you_key(c):
            what = f"is titled “{title}”" if title.casefold() in YOU_TITLES else "has the key “you”"
            out.append(Conflict(f"world_info:{c.id}", f"Card “{title or 'Untitled'}”", title or YOU_KEY,
                                f"The card “{title or 'Untitled'}” {what}. Name it after {who} "
                                f"and key it by {'their name' if name else 'name'}."))
    return out


def you_card(cards: Sequence[Any]) -> Any:
    """The card to preselect as the protagonist on import: one keyed `you`."""
    return next((c for c in cards if has_you_key(c)), None)


__all__ = [
    "MODES", "MODE_NAMES", "NEEDS_NAME", "DEFAULT_LINES", "DEFAULT_NEUTRAL_NOTE", "CARD_DELETED_NOTE", "RULES",
    "Pov", "Protagonist", "Conflict", "protagonist", "normalized", "check", "line_for", "neutral_note", "neutral_part", "describe",
    "conflicts", "you_card", "has_you_key", "addresses_you", "second_person_cards",
]
