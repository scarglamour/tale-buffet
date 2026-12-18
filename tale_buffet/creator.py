"""The Creator (docs/SPEC.md section 22). Pure: no I/O.

A Creator chat is a chat (`role: "creator"`, section 16) whose system prompt
carries the field guide. **Propose changes** asks the model for every field
of the story's setup in one reply; `parse_proposal` turns that reply into
rows the user reviews, and `apply_proposal` writes the accepted rows into a
context dict (the Context / Scene tabs' shape), as the user's own edits.
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .chronicle import WIEdit, beats_from_text
from .chronicle_prompt import parse_sections, parse_wi_edits
from .model import WorldInfoEntry
from .summarize_prompt import split_notes

ROLE = "creator"

DEFAULT_CREATOR_SYSTEM_TEMPLATE = (
    "You help the user set up an interactive story in Tale Buffet. The field guide below is the authority on what "
    "goes where: follow it, and point to it when you explain a choice. Ask a few questions at a time; draft concrete "
    "text when the user is ready. Write every field POV-neutral, in the third person, about the protagonist by name. "
    "When a story has a mystery or a secret, make sure the truth is decided and written down (principle 6). You never "
    "change the story yourself: when the user wants the drafts applied, they press Propose changes."
)

DEFAULT_CREATOR_REVIEW_TEMPLATE = (
    "Review the current setup against the field guide's rules and checklist. Also look for habits carried over from "
    "AI Dungeon: point of view written into the fields; a \"You\" card; a character sheet in Plot Essentials; "
    "starting conditions stated as permanent facts; a heavy Author's Note with facts or rules; keys with leading "
    "spaces or common words; \"uncensored\" identity framing; a mystery or secret with no answer written down; the "
    "Story summary used as a second Plot Essentials; the same fact repeated in several fields.\n"
    "For each problem: the field, what is wrong, and the fix in one line. Then list what is missing. Don't rewrite "
    "anything yet."
)

DEFAULT_CREATOR_PROPOSE_TEMPLATE = (
    "[Request — not part of the discussion] Turn what we agreed on into the story's fields. Reply with exactly these "
    "sections, each either \"None.\" (keep the current text) or the full new text:\n"
    "## AI Instructions\n"
    "## Plot Essentials\n"
    "## Author's Note\n"
    "## Story summary\n"
    "## Point of view\n"
    "(one line: Adventure, Second person, Third person, First person or From the fields, then "
    "\"Protagonist: <name>\")\n"
    "## Outline\n"
    "(chronicle scenes only: one beat per line starting with \"- \")\n"
    "## World Info changes\n"
    "(card blocks in this format, one per new or changed card; \"Remove: <title>\" for a card to delete; "
    "\"None.\" if no change)\n"
    "### Card: <title>\n"
    "Keys: <key>, <key>\n"
    "Pinned: yes | no\n"
    "<entry>"
)

GUIDE_LABEL = "## FIELD GUIDE"
# The system message alone above this share of the context size: the chat warns (section 22).
GUIDE_WARN_SHARE = 0.6

# The text fields a proposal may replace, in the order of the request.
TEXT_FIELDS = ("instructions", "plot_essentials", "authors_note", "summary")
FIELD_NAMES = {"instructions": "AI Instructions", "plot_essentials": "Plot Essentials",
               "authors_note": "Author's Note", "summary": "Opening summary", "pov": "Point of view",
               "outline": "Outline"}
SECTIONS = {"instructions": "ai instructions", "plot_essentials": "plot essentials", "authors_note": "author",
            "summary": "story summary", "pov": "point of view", "outline": "outline", "world_info": "world info"}

_NONE = re.compile(r"^\W*(none|no change|unchanged)\W*$", re.I)
_POV_MODES = (("from the fields", "fields"), ("fields", "fields"), ("adventure", "adventure"),
              ("second person", "second"), ("second-person", "second"), ("third person", "third"),
              ("third-person", "third"), ("first person", "first"), ("first-person", "first"))
_PROTAGONIST = re.compile(r"\**protagonist\**\s*:\**\s*(.+?)\s*$", re.I | re.M)


def _value(text: str | None) -> str | None:
    """A section's text, None for "None." / empty (keep the current text)."""
    if text is None:
        return None
    t = text.strip()
    return None if not t or _NONE.match(t) else t


def parse_pov(text: str) -> dict[str, Any] | None:
    """`## Point of view`: {"mode": a POV mode or None (not said), "name":
    the protagonist's name ("" when not given)}; None when the section says
    nothing (None. / empty / neither a mode nor a name)."""
    t = _value(text)
    if t is None:
        return None
    m = _PROTAGONIST.search(t)
    name = m.group(1).strip().strip("*\"'“”.").strip() if m else ""
    head = (t[: m.start()] if m else t).casefold()
    mode = None
    best = len(head) + 1
    for word, key in _POV_MODES:
        i = head.find(word)
        if i != -1 and i < best:
            best, mode = i, key
    if mode is None and not name:
        return None
    return {"mode": mode, "name": name}


def parse_proposal(text: str, cards: Sequence[WorldInfoEntry], *, chronicle: bool = False) -> dict[str, Any]:
    """The Propose changes reply as review rows:

        {"fields": {key: new text or None (keep)}, "pov": {mode, name} | None,
         "outline": [beat dicts] | None, "wi_edits": [WIEdit], "notes": [{text, title, content}]}

    `cards`: the World Info the edits match against (by title). Without any
    of the headings, nothing is proposed and the whole reply is one note.
    An outline for a tale (which has none) is kept as a note."""
    found = parse_sections(text, SECTIONS)
    if found is None:
        t = text.strip()
        return {"fields": {k: None for k in TEXT_FIELDS}, "pov": None, "outline": None, "wi_edits": [],
                "notes": [{"text": t, "title": "", "content": t}] if t else []}
    fields = {k: _value(found.get(k)) for k in TEXT_FIELDS}
    pov = parse_pov(found["pov"]) if "pov" in found else None
    notes: list[dict[str, str]] = []
    outline = None
    raw_outline = _value(found.get("outline"))
    if raw_outline is not None:
        if chronicle:
            outline = beats_from_text(raw_outline) or None
        else:
            notes.append({"text": raw_outline, "title": "Outline", "content": raw_outline})
    edits: list[WIEdit] = []
    wi = found.get("world_info", "")
    if wi.strip():
        edits, leftover = parse_wi_edits(wi, cards)
        notes += split_notes(leftover)
    return {"fields": fields, "pov": pov, "outline": outline, "wi_edits": edits, "notes": notes}


def has_changes(proposal: Mapping[str, Any]) -> bool:
    return (any(v is not None for v in proposal["fields"].values()) or proposal["pov"] is not None
            or proposal["outline"] is not None or bool(proposal["wi_edits"]))


def _norm(title: str) -> str:
    return " ".join((title or "").split()).casefold()


def apply_proposal(ctx: dict[str, Any], accepted: Mapping[str, Any], *, id_factory: Any = None,
                   now: Any = None) -> dict[str, Any]:
    """Apply the accepted rows to a context dict (the Context tab's shape:
    `instructions`, `plot_essentials`, `summary`, `authors_note` {text…},
    `world_info` [card dicts], `pov`, and for a scene `outline`). Returns a
    new dict. `accepted`:

        {"fields": {key: text}, "wi_edits": [edit dicts], "pov": {mode, name} | None,
         "outline": [beat dicts] | None}

    Card edits come first, so the protagonist can be linked to a card the
    same Accept adds: the card titled like the name (an enabled one first).
    A POV without a mode keeps the current mode."""
    from .chronicle import apply_wi_edits, as_wi_edit  # local: keeps the import list short
    from .model import card_time, new_id

    out = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in ctx.items()}
    for key, text in (accepted.get("fields") or {}).items():
        if key not in TEXT_FIELDS or text is None:
            continue
        if key == "authors_note":
            out["authors_note"] = {**(out.get("authors_note") or {}), "text": text}
        else:
            out[key] = text
    edits = [as_wi_edit(e) for e in accepted.get("wi_edits") or []]
    if edits:
        cards = [WorldInfoEntry.from_dict(c) for c in out.get("world_info") or []]
        apply_wi_edits(cards, edits, now=now or card_time, id_factory=id_factory or new_id)
        out["world_info"] = [c.to_dict() for c in cards]
    pov = accepted.get("pov")
    if pov:
        current = dict(out.get("pov") or {"mode": "fields", "protagonist": {"name": "", "card_id": None}})
        mode = pov.get("mode") or current.get("mode") or "fields"
        name = (pov.get("name") or "").strip()
        protagonist = dict(current.get("protagonist") or {"name": "", "card_id": None})
        if name:
            cards = out.get("world_info") or []
            match = next((c for c in sorted(cards, key=lambda c: not c.get("enabled", True))
                          if _norm(c.get("title", "")) == _norm(name)), None)
            protagonist = {"name": name, "card_id": match["id"] if match else None}
        out["pov"] = {"mode": mode, "protagonist": protagonist}
    if accepted.get("outline") is not None:
        out["outline"] = [{"text": b["text"], "status": b.get("status", "pending")} for b in accepted["outline"]]
    return out


__all__ = ["DEFAULT_CREATOR_PROPOSE_TEMPLATE", "DEFAULT_CREATOR_REVIEW_TEMPLATE", "DEFAULT_CREATOR_SYSTEM_TEMPLATE",
           "FIELD_NAMES", "GUIDE_LABEL", "GUIDE_WARN_SHARE", "ROLE", "TEXT_FIELDS", "apply_proposal", "has_changes",
           "parse_pov", "parse_proposal"]
