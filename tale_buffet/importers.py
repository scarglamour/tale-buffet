"""Import AI Dungeon exports and KoboldAI Lite saves (CLAUDE.md section 15). Pure: no I/O.

    import_save(data, filename=None) -> ImportResult(tale, kind, warnings)

AI Dungeon export (`"format": "aid-adventure-export"`, written by the user's
script with AI Dungeon's own layout), see `_import_aid`:
- context.aiInstructions / plotEssentials / storySummary -> Instructions /
  Plot Essentials / Memory; authorsNote -> Author's Note (depth 1).
- storyCards -> World Info: title (exactly, line breaks kept: scripts look
  cards up by it), keys, entry -> content, pinned -> always on, type, notes,
  updatedAt -> updated_at; deleted cards are skipped.
- scripts: names and authors -> tale notes (the code is never in an
  export); with exactly one script its saved `state` goes onto the last turn
  as the scripts' data (CLAUDE.md section 18).
- actions: "start" (the opening), "do" / "say" / "story" are the player's
  turns, "continue" is the model's; consecutive same-role actions are joined.
- metadata.description, image style, source URL, tags -> tale notes.
- placeholders: leftover ${question} markers are filled with the answers.

KoboldAI Lite save (`.json`): `prompt` (the opening), `actions` (the story,
as chunks), `memory`, `authorsnote`, `worldinfo`, ...
- memory -> the Story summary; authorsnote -> Author's Note (depth 1).
- worldinfo: key -> keys (comma separated), content, comment -> title (first
  line) + notes (the rest), constant -> always on, widisabled -> disabled.
  Secondary / excluded keys and probability are not supported (warned).

Older AI Dungeon exports in the Lite format (recognized by `personal_notes`
starting with "AID adventure:"):
- personal_notes: the title (line after "AID adventure:"), kept whole in the
  tale notes (never sent to the model).
- Story cards: comment "[type] Name\\nNotes" -> title Name, the card type, notes.
- memory holds AI Instructions, Plot Essentials and Story Summary in one
  text with no reliable boundary: it goes to Memory and a warning asks the
  user to split it (the native AI Dungeon export above has them separately).

Reasoning (2026-12-04): `<think>…</think>` blocks in Lite's text (its inline
reasoning) start a model turn and become its reasoning, never story text.
savedsettings.instruct_sysprompt (Lite's system prompt) -> AI Instructions.
Lite saves exported here (`personal_notes` starting with "Exported from Tale
Buffet:", export.py): title and card types as for AI Dungeon; `prompt` holds
the model's turns before the first player turn.

Roles (Lite stores no roles in story mode):
- If the text contains `{{[INPUT]}}` / `{{[OUTPUT]}}`, they decide: text after
  INPUT is the player's, after OUTPUT the model's (text before any tag counts
  as the player's opening).
- Otherwise: the opening (`prompt`) is the player's first turn; an action
  chunk starting with ">" is a player action (AI Dungeon convention);
  everything else is the model's text.
- Consecutive chunks of the same role are joined exactly as Lite joins them
  (raw concatenation) into one turn.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any

from .export import LITE_EXPORT_HEAD
from .tale import Tale
from .model import AuthorsNote, Context, Script, Scripts, ScriptSnapshot, WorldInfoEntry

LITE = "kobold_lite"
TALE_BUFFET = "tale_buffet"  # a tale file of this app (e.g. from Save as…)
AID = "aid_export"  # AI Dungeon, native export format
AID_LITE = "aid_lite"  # AI Dungeon, older export in the Lite format
AID_FORMAT = "aid-adventure-export"
AID_PLAYER_ACTIONS = ("start", "do", "say", "story")
AID_MODEL_ACTIONS = ("continue",)
INPUT_TAG = "{{[INPUT]}}"
OUTPUT_TAG = "{{[OUTPUT]}}"
_TAGS = re.compile(r"\{\{\[(INPUT|OUTPUT)\]\}\}")
_CARD = re.compile(r"^\s*\[([^\]\n]+)\]\s*(.*)$")

_THINK = re.compile(r"<think>(.*?)(?:</think>|$)", re.DOTALL)


class ImportError_(ValueError):
    """The data is not a save this importer understands."""


@dataclass
class ImportResult:
    tale: Tale
    kind: str  # LITE | AID
    warnings: list[str] = field(default_factory=list)
    turns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "warnings": list(self.warnings), "turns": self.turns, "title": self.tale.title}


def looks_like_aid(data: Any) -> bool:
    return isinstance(data, dict) and data.get("format") == AID_FORMAT


def looks_like_lite(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("actions"), list) and (
        "prompt" in data or "memory" in data or "worldinfo" in data
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


# --------------------------------------------------------------------------- #
# Turns
# --------------------------------------------------------------------------- #


def _chunks_with_roles(prompt: str, actions: list[str], opening: str = "user") -> list[tuple[str, str]]:
    """(role, raw text) per piece, before merging. `opening`: the role of the
    text before any tag / of `prompt` (the model's in a Lite save made here)."""
    if any(INPUT_TAG in a or OUTPUT_TAG in a for a in [prompt, *actions]):
        whole = prompt + "".join(actions)
        pieces: list[tuple[str, str]] = []
        role = opening
        pos = 0
        for m in _TAGS.finditer(whole):
            pieces.append((role, whole[pos : m.start()]))
            role = "user" if m.group(1) == "INPUT" else "assistant"
            pos = m.end()
        pieces.append((role, whole[pos:]))
        return pieces
    pieces = [(opening, prompt)] if prompt.strip() else []
    for a in actions:
        pieces.append(("user" if a.lstrip().startswith(">") else "assistant", a))
    return pieces


def _merge(pieces: list[tuple[str, str]]) -> list[tuple[str, str]]:
    turns: list[tuple[str, str]] = []
    for role, text in pieces:
        if not text.strip():
            continue
        if turns and turns[-1][0] == role:
            turns[-1] = (role, turns[-1][1] + text)
        else:
            turns.append((role, text))
    return [(role, text.strip()) for role, text in turns]


def _lite_turns(pieces: list[tuple[str, str]]) -> list[tuple[str, str, str | None]]:
    """(role, text, reasoning) turns from Lite's pieces, merged like `_merge`.
    Lite keeps a reply's reasoning inline, `<think>…</think>` before the reply
    (unclosed: the rest is reasoning): each such block starts a model turn and
    becomes its reasoning, never story text. Text before it keeps its role."""
    split: list[tuple[str, str, str | None]] = []
    for role, text in pieces:
        pos = 0
        for m in _THINK.finditer(text):
            split.append((role, text[pos : m.start()], None))
            role = "assistant"
            split.append((role, "", m.group(1)))
            pos = m.end()
        split.append((role, text[pos:], None))
    turns: list[list[Any]] = []
    for role, text, reasoning in split:
        if reasoning is not None:
            turns.append([role, "", reasoning])  # a reply of its own
        elif not text.strip():
            continue
        elif turns and turns[-1][0] == role:
            turns[-1][1] += text
        else:
            turns.append([role, text, None])
    out = []
    for role, text, reasoning in turns:
        reasoning = reasoning.strip() if reasoning else None
        if text.strip() or reasoning:
            out.append((role, text.strip(), reasoning or None))
    return out


# --------------------------------------------------------------------------- #
# World Info
# --------------------------------------------------------------------------- #


def _world_info(entries: list[Any], aid: bool, warnings: list[str]) -> list[WorldInfoEntry]:
    out: list[WorldInfoEntry] = []
    skipped_secondary: list[str] = []
    odd_probability: list[str] = []
    for raw in entries if isinstance(entries, list) else []:  # like an entry that is not an object: skipped
        if not isinstance(raw, dict):
            continue
        comment = _text(raw.get("comment")).strip()
        first, _, rest = comment.partition("\n")
        title, notes, card_type = first.strip(), rest.strip(), ""
        if aid:
            m = _CARD.match(first)
            if m:
                title, card_type = m.group(2).strip(), m.group(1).strip()
        keys = [k.strip() for k in _text(raw.get("key")).split(",") if k.strip()]
        name = title or (keys[0] if keys else "untitled")
        if _text(raw.get("keysecondary")).strip() or _text(raw.get("keyanti")).strip():
            skipped_secondary.append(name)
        prob = str(raw.get("probability", "100")).strip()
        if prob not in ("", "100"):
            odd_probability.append(f"{name} ({prob}%)")
        out.append(WorldInfoEntry(
            title=title,
            keys=keys,
            content=_text(raw.get("content")),
            always_on=bool(raw.get("constant")),
            enabled=not bool(raw.get("widisabled")),
            notes=notes,
            type=card_type,
        ))
    if skipped_secondary:
        warnings.append("Secondary and excluded trigger keys are not supported and were skipped: " + ", ".join(skipped_secondary))
    if odd_probability:
        warnings.append("Trigger probabilities are not supported; these entries now always fire when triggered: " + ", ".join(odd_probability))
    return out


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def looks_like_tale_buffet(data: Any) -> bool:
    return isinstance(data, dict) and isinstance(data.get("tree"), dict) and "nodes" in data["tree"] and "context" in data


def _import_tale_buffet(data: dict[str, Any], filename: str | None) -> ImportResult:
    try:
        tale = Tale.from_dict(data)
    except ValueError as e:  # ModelError / TreeError
        raise ImportError_(f"not a valid Tale Buffet tale file: {e}") from e
    if not tale.title and filename:
        tale.title = PurePath(filename).stem
    return ImportResult(tale=tale, kind=TALE_BUFFET, warnings=[], turns=len(tale.tree.path()))


def import_save(data: Any, filename: str | None = None) -> ImportResult:
    if isinstance(data, dict) and data.get("kind") == "chronicle":
        raise ImportError_("This is a chronicle: import it in the Chronicles view.")
    if looks_like_tale_buffet(data):
        return _import_tale_buffet(data, filename)
    if looks_like_aid(data):
        return _import_aid(data, filename)
    if not looks_like_lite(data):
        raise ImportError_(
            "not a Tale Buffet tale file, an AI Dungeon export ('format': 'aid-adventure-export') "
            "or a KoboldAI Lite save ('actions' plus 'prompt' / 'memory')"
        )
    warnings: list[str] = []
    notes_text = _text(data.get("personal_notes"))
    aid = notes_text.lstrip().startswith("AID adventure:")
    # A Lite save exported here (section 15): the title on the second line,
    # "[type] Title" card comments, the model's turns before the first input tag.
    ours = notes_text.lstrip().startswith(LITE_EXPORT_HEAD)
    kind = AID_LITE if aid else LITE

    # ---- title and notes --------------------------------------------------- #
    title = ""
    if aid or ours:
        lines = notes_text.strip().splitlines()
        title = lines[1].strip() if len(lines) > 1 else ""
    if not title and filename:
        title = PurePath(filename).stem
    title = title or "Imported story"

    # ---- context ------------------------------------------------------------- #
    memory = _text(data.get("memory")).strip()
    plot_essentials = ""
    # Lite keeps AI Instructions as its (instruct mode) system prompt, in the
    # settings saved with the story.
    settings = data.get("savedsettings") if isinstance(data.get("savedsettings"), dict) else {}
    instructions = _text(settings.get("instruct_sysprompt")).strip()
    if aid and memory:
        warnings.append(
            "The memory of this AI Dungeon export holds AI Instructions, Plot Essentials and Story Summary in one "
            "text. It was put into Memory: move the parts to Instructions and Plot Essentials in the Context tab "
            "(the newer 'aid-adventure-export' format has them separately)."
        )
    an_text = _text(data.get("authorsnote")).strip()
    context = Context(
        instructions=instructions,
        plot_essentials=plot_essentials,
        summary=memory,
        authors_note=AuthorsNote(text=an_text, depth=1, enabled=bool(an_text)),
        world_info=_world_info(data.get("worldinfo") or [], aid or ours, warnings),
        notes=notes_text.strip(),
    )
    if an_text and _text(data.get("anotetemplate")).strip() not in ("", "[Author's note: <|>]"):
        warnings.append("The Author's Note wrapper template was not imported; this app's own (labeled) wrapper is used.")

    # ---- story ---------------------------------------------------------------- #
    actions = [a for a in data.get("actions") or [] if isinstance(a, str)]
    pieces = _chunks_with_roles(_text(data.get("prompt")), actions, "assistant" if ours else "user")
    turns = _lite_turns(pieces)
    # Point of view (2026-11-30, section 5.1): the page offers Convert point of view….
    tale = Tale(title=title, context=context, import_pov_offer=True)
    for role, text, reasoning in turns:
        node = tale.tree.append(role, text, origin="input" if role == "user" else "generation")
        if reasoning:
            node.reasoning = reasoning
    # Judged on the pieces before merging: a player action right after the opening
    # merges into the opening's turn, but it is still a player turn.
    later = [role for role, text in pieces if text.strip()][1:]
    if not ours and "user" not in later and len(turns) > 1:
        warnings.append(
            "No player turns were found after the opening (no '>' actions or input tags): the story after the "
            "opening was imported as one model turn."
        )

    alternatives = sum(
        1 for m in (data.get("actions_metadata") or {}).values()
        if isinstance(m, dict) and m.get("Alternative Text")
    )
    if alternatives:
        warnings.append(f"{alternatives} alternative version(s) of story chunks were not imported.")
    if data.get("altbranches"):
        warnings.append("Alternative branches were not imported.")
    return ImportResult(tale=tale, kind=kind, warnings=warnings, turns=len(turns))


# --------------------------------------------------------------------------- #
# AI Dungeon export (native layout)
# --------------------------------------------------------------------------- #


def _fill_placeholders(text: str, answers: dict[str, str]) -> str:
    """Replace leftover ${question} markers with the player's answers."""
    if "${" not in text:
        return text
    return re.sub(r"\$\{([^}]+)\}", lambda m: answers.get(m.group(1).strip(), m.group(0)), text)


def _import_aid(data: dict[str, Any], filename: str | None) -> ImportResult:
    warnings: list[str] = []
    if data.get("version") not in (1, "1"):
        warnings.append(f"Unknown export version {data.get('version')!r}: imported as version 1.")
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    cx = data.get("context") if isinstance(data.get("context"), dict) else {}
    answers = {
        _text(p.get("question")).strip(): _text(p.get("answer"))
        for p in data.get("placeholders") or [] if isinstance(p, dict) and _text(p.get("question")).strip()
    }
    fill = lambda value: _fill_placeholders(_text(value), answers).strip()  # noqa: E731

    title = fill(meta.get("title")) or (PurePath(filename).stem if filename else "") or "Imported story"

    # ---- notes: everything useful that is never sent ------------------------ #
    note_parts = []
    if fill(meta.get("description")):
        note_parts.append(fill(meta.get("description")))
    extra = []
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    if _text(source.get("url")):
        extra.append(f"Source: {source['url']}")
    if isinstance(meta.get("tags"), list) and meta["tags"]:
        extra.append("Tags: " + ", ".join(str(t) for t in meta["tags"]))
    for key, label in (("imageStyle", "Image style"), ("storyCardInstructions", "Story card instructions"),
                       ("storyCardStoryInformation", "Story card story information")):
        if fill(cx.get(key)):
            extra.append(f"{label}: {fill(cx.get(key))}")
    if extra:
        note_parts.append("\n".join(extra))

    # ---- memory: story summary plus memory bank ------------------------------ #
    memory = fill(cx.get("storySummary"))
    bank = [fill(m.get("text") if isinstance(m, dict) else m) for m in data.get("memories") or []]
    bank = [m for m in bank if m]
    if bank:
        memory = "\n\n".join(x for x in (memory, "\n".join(f"- {m}" for m in bank)) if x)

    # ---- story cards --------------------------------------------------------- #
    entries: list[WorldInfoEntry] = []
    for card in data.get("storyCards") or []:
        if not isinstance(card, dict) or card.get("deletedAt"):
            continue
        # The title stays exactly as exported (line breaks included): scripts find
        # their settings cards by it ("Configure \nInner Self").
        card_title = _fill_placeholders(_text(card.get("title")), answers)
        keys = card.get("keys")
        if isinstance(keys, str):
            keys = keys.split(",")
        keys = [str(k).strip() for k in keys or [] if str(k).strip()]
        entries.append(WorldInfoEntry(
            title=card_title, keys=keys, content=fill(card.get("entry")), always_on=bool(card.get("pinned")),
            enabled=True, notes=fill(card.get("notes")), type=fill(card.get("type")),
            updated_at=_text(card.get("updatedAt")).strip() or _text(card.get("createdAt")).strip(),
        ))

    # ---- scripts: names into the notes, one script's state onto the last turn - #
    scripts = [s for s in data.get("scripts") or [] if isinstance(s, dict)]
    script_items, script_states = _script_states(scripts, note_parts, warnings)

    an_text = fill(cx.get("authorsNote"))
    context = Context(
        instructions=fill(cx.get("aiInstructions")),
        plot_essentials=fill(cx.get("plotEssentials")),
        summary=memory,
        authors_note=AuthorsNote(text=an_text, depth=1, enabled=bool(an_text)),
        world_info=entries,
        notes="\n\n".join(note_parts),
    )

    # ---- actions ----------------------------------------------------------- #
    pieces: list[tuple[str, str]] = []
    unknown: dict[str, int] = {}
    for action in data.get("actions") or []:
        if not isinstance(action, dict) or action.get("deletedAt") or action.get("undoneAt"):
            continue
        kind = _text(action.get("type"))
        text = _fill_placeholders(_text(action.get("text")), answers)
        if kind in AID_PLAYER_ACTIONS:
            pieces.append(("user", text))
        elif kind in AID_MODEL_ACTIONS:
            pieces.append(("assistant", text))
        elif text.strip():
            unknown[kind or "?"] = unknown.get(kind or "?", 0) + 1
            pieces.append(("assistant", text))
    turns = _merge(pieces)
    if unknown:
        warnings.append("Unknown action types were imported as model text: " + ", ".join(f"{k} ({n})" for k, n in unknown.items()))
    if data.get("discardedActions"):
        warnings.append(f"{len(data['discardedActions'])} discarded action(s) (retries / undos) were not imported.")

    if turns and turns[0][0] == "user" and re.search(r"(?m)^\s*//", turns[0][1]):
        warnings.append(
            "The opening has '//' comment lines (setup notes for the player). On AI Dungeon a script such as "
            "Toolbox removes them from the context; without that script they reach the model. Edit the opening "
            "to remove them if needed."
        )

    tale = Tale(title=title, context=context, scripts=Scripts(items=script_items), import_pov_offer=True)
    node = None
    for role, text in turns:
        node = tale.tree.append(role, text, origin="input" if role == "user" else "generation")
    if script_states:
        if node is None:
            warnings.append("The scripts' saved states were not imported: the tale has no turns to keep them on.")
        else:
            # Each script's state as AI Dungeon left it, after the last action.
            # Earlier turns have none (AI Dungeon kept no per-turn state either);
            # the imported cards are the user's World Info, so the scripts own none yet.
            node.script = ScriptSnapshot(states=script_states)
    return ImportResult(tale=tale, kind=AID, warnings=warnings, turns=len(turns))


def _script_states(
    scripts: list[dict[str, Any]], note_parts: list[str], warnings: list[str]
) -> tuple[list[Script], dict[str, dict[str, Any]]]:
    """The attached scripts as Tale Buffet scripts (named, in the export's
    order, switched on or off as on AI Dungeon, without code), each one's saved
    state by its new id, and a description in the notes.

    The export never holds a script's code (AI Dungeon does not send it to the
    browser), only its metadata and saved `state`; the code is loaded in the
    Scripts tab later, into the script of the same name.
    """
    items: list[Script] = []
    states: dict[str, dict[str, Any]] = {}
    if not scripts:
        return items, states
    lines = []
    bad_state = []
    for s in scripts:
        name = _text(s.get("title")).strip() or _text(s.get("shortId")).strip() or "untitled script"
        by = f" by {_text(s.get('author')).strip()}" if _text(s.get("author")).strip() else ""
        version = f", version {s['version']}" if s.get("version") not in (None, "") else ""
        on = bool(s.get("enabled", True)) and bool(s.get("localEnabled", True))
        hooks = ", ".join(str(h) for h in s.get("hooks") or [])
        lines.append(f"- {name}{by}{version}{'' if on else ' (disabled)'}{f'; hooks: {hooks}' if hooks else ''}")
        script = Script(name=name, enabled=on)
        items.append(script)
        state = s.get("state")
        if isinstance(state, dict):
            if state:
                states[script.id] = state
        elif state is not None:
            bad_state.append(name)
    note_parts.append("Scripts on AI Dungeon:\n" + "\n".join(lines))
    warnings.append(
        "The AI Dungeon adventure used " + ("a script" if len(scripts) == 1 else f"{len(scripts)} scripts")
        + " (listed in the tale notes and in the Scripts tab, without code). Exports never "
        "contain script code: in the Scripts tab, choose a package for the script of the same name (Change package…), or install it from its author's repository."
    )
    if bad_state:
        warnings.append(f"The saved state of {', '.join(bad_state)} is not an object and was not imported.")
    if states:
        warnings.append(
            ("The script's saved state was" if len(states) == 1 else "The scripts' saved states were")
            + " imported onto the last turn; each applies once its script's code is loaded."
        )
    return items, states


