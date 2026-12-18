"""Export for discussion (docs/plans/2026-11-19-discussion-export.md), and
export to other platforms: KoboldAI Lite saves and AI Dungeon story cards
(section 15, docs/plans/2026-12-04-exports.md; at the end). Pure.

A readable, compact Markdown file of one stretch of a tale (a branch,
or a range of its turns), to attach to a chat about the story or the model's
replies. Not a save format: never imported back, and the tale is not
changed. Never included: script code, per-turn snapshots, connection details,
API keys, log records.

Turns are numbered along the exported path (T1 = the first turn), so a chat
can refer to "T23". Only the turn on the path is shown; a reply that has
other versions says so ("retry 2 of 3").
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from typing import Any, Sequence

from .tale import Tale
from .model import Node, WorldInfoEntry
from .prompt import estimate_tokens, pov_line_of
from .script_state import card_origin, effective_world_info, snapshot_at
from .story_summary import context_at, covered_by, story_summary_text, summary_ranges
from .worldinfo import trigger_world_info

WI_MODES = ("all", "triggered", "none")
# Same labels as the chat-mode transcript (section 16).
PLAYER, NARRATOR = "Player", "Narrator"
ORIGIN_LABEL = {"generate_more": "generate more", "edit": "added by editing"}


@dataclass
class ExportOptions:
    context: bool = True  # AI Instructions, Plot Essentials, Story summary, Author's Note
    world_info: str = "all"  # all enabled entries / only those triggered within the range / none
    script_cards: bool | None = None  # None: on when the tale has scripts
    reasoning: bool = True
    metadata: bool = True  # one line per turn: model, origin, versions, finish reason, edited
    guided: bool = True  # Guided Retry critique, knowledge notes, which reply it revised
    script_state: bool = False
    notes: bool = False  # tale notes and World Info notes (never sent to the model)
    # Turns covered by a summary (2026-11-27): shown, marked, before their
    # summary block; off: only the summary block.
    summarized: bool = True

    @classmethod
    def from_dict(cls, d: Any) -> ExportOptions:
        d = d if isinstance(d, dict) else {}
        out = cls()
        for f in fields(cls):
            if f.name not in d:
                continue
            v = d[f.name]
            if f.name == "world_info":
                if v in WI_MODES:
                    out.world_info = v
            elif f.name == "script_cards":
                out.script_cards = None if v is None else bool(v)
            else:
                setattr(out, f.name, bool(v))
        return out

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExportResult:
    text: str
    token_estimate: int
    turn_count: int  # turns exported
    total: int  # turns on the path
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _quote(label: str, text: str) -> str:
    """A labelled block quote; every line of `text` stays inside it."""
    lines = text.strip().splitlines() or [""]
    return "\n".join([f"> {label}: {lines[0]}", *(f"> {line}" if line else ">" for line in lines[1:])])


def _section(title: str, body: str) -> str:
    return f"## {title}\n{body.strip()}\n"


def _entry(e: WorldInfoEntry, *, script: bool, notes: bool) -> str:
    title = " ".join((e.title or "Untitled").split())  # titles may hold line breaks (section 15)
    head = f"### {title}"
    if e.type:
        head += f" [{e.type}]"
    bits = []
    if e.always_on:
        bits.append("always on")
    elif e.keys:
        bits.append("keys: " + ", ".join(e.keys))
    if script:
        bits.append("(script)")
    if bits:
        head += " · " + " · ".join(bits)
    out = [head, e.content.strip()]
    if notes and e.notes.strip():
        out.append(_quote("Notes (never sent to the model)", e.notes))
    return "\n".join(x for x in out if x) + "\n"


def _version(tree: Any, node: Node) -> str | None:
    index, count = tree.sibling_position(node.id)
    return f"retry {index + 1} of {count}" if count > 1 else None


def _turn(tree: Any, node: Node, number: int, opts: ExportOptions, *, user: str = PLAYER, prefix: str = "",
          summarized: bool = False) -> str:
    """One turn as Markdown. `user`: the label of the user's turns (chronicles:
    Co-author / Player); `prefix`: before the turn number (chronicles: "S2·");
    `summarized`: covered by a summary, no longer sent to the model."""
    who = user if node.role == "user" else NARRATOR
    meta = node.meta
    bits: list[str] = ["summarized"] if summarized else []
    if opts.metadata:
        if node.role == "assistant" and meta.model:
            bits.append(meta.model)
        if meta.origin == "guided_retry":
            revised = ""
            if opts.guided and meta.guided_retry_of:
                if meta.guided_retry_of in tree.nodes:
                    i, n = tree.sibling_position(meta.guided_retry_of)
                    revised = f" (revision of retry {i + 1} of {n})"
                else:
                    revised = " (revision of a deleted reply)"
            bits.append("guided retry" + revised)
        elif meta.origin in ORIGIN_LABEL:
            bits.append(ORIGIN_LABEL[meta.origin])
        version = _version(tree, node) if node.role == "assistant" else None
        if version:
            bits.append(version)
        if node.role == "assistant" and meta.finish_reason:
            bits.append(f"finish: {meta.finish_reason}")
        if meta.edited:
            bits.append("edited")
        if meta.script_input is not None and node.content.strip():
            bits.append("changed by a script")
    head = f"**{prefix}T{number} · {who}**" + "".join(f" · {b}" for b in bits)
    out = [head]
    if opts.guided and meta.origin == "guided_retry":
        if meta.guided_retry_critique:
            out.append(_quote("Critique", meta.guided_retry_critique))
        if meta.guided_retry_notes:
            out.append(_quote("Knowledge notes", meta.guided_retry_notes))
    if opts.metadata and meta.direction and meta.direction.strip():
        out.append(_quote("Direction", meta.direction))  # what the player asked of this reply (section 5)
    if opts.reasoning and node.reasoning and node.reasoning.strip():
        out.append(_quote("Reasoning", node.reasoning))
    if node.content.strip():
        if opts.metadata and meta.script_input is not None:
            out.append(_quote("Typed by the player", meta.script_input))
        out.append(node.content.strip())
    elif meta.script_input is not None:
        out.append(f"*(script command: {' '.join(meta.script_input.split())})*")
    elif node.reasoning:
        out.append("*(no reply text: the thinking stopped before the reply)*")
    else:
        out.append("*(empty turn)*")
    return "\n\n".join(out) + "\n"


def _summary_block(node: Node, first: int, last: int, opts: ExportOptions, prefix: str = "") -> str:
    """The summary stored on `node`, covering T`first`–T`last` (2026-11-27)."""
    s = node.meta.summary or {}
    out = [f"*Summary of {prefix}T{first}–{prefix}T{last}:* {(s.get('text') or '').strip() or '(empty)'}"]
    edits = s.get("wi_edits") or []
    if opts.metadata and edits:
        lines = []
        for e in edits:
            line = f"- {' '.join((e.get('title') or 'Untitled').split())} ({e.get('kind', 'new')})"
            if e.get("kind") != "remove":
                keys = ", ".join(e.get("keys") or [])
                line += (f" · keys: {keys}" if keys else "") + "\n  " + (e.get("content") or "").strip().replace("\n", "\n  ")
            lines.append(line)
        out.append("World Info edits from this summary:\n" + "\n".join(lines))
    pe = s.get("plot_essentials")
    if pe is not None:  # 2026-11-30: the summary's Plot Essentials change too
        out.append("Plot Essentials changed" + (":\n" + _quote_block(pe.get("after") or "") if opts.metadata else "."))
    return "\n\n".join(out) + "\n"


def _quote_block(text: str) -> str:
    return "\n".join(f"> {line}" if line else ">" for line in (text.strip() or "(empty)").splitlines())


def _story(tree: Any, full_path: Sequence[Node], turns: Sequence[Node], first: int, opts: ExportOptions, *,
           user: str = PLAYER, prefix: str = "") -> list[str]:
    """The exported turns (numbered from `first` along `full_path`), with a
    summary block after each summary's last turn; covered turns marked, or
    left out when `opts.summarized` is off."""
    ranges = {r.node_id: r for r in summary_ranges(full_path)}
    covered = covered_by(full_path)
    out: list[str] = []
    for i, t in enumerate(turns):
        if t.id not in covered or opts.summarized:
            out.append(_turn(tree, t, first + i, opts, user=user, prefix=prefix, summarized=t.id in covered))
        r = ranges.get(t.id)
        if r is not None:
            out.append(_summary_block(t, r.first + 1, r.last + 1, opts, prefix))
    return out


def export_markdown(
    tale: Tale,
    path: Sequence[Node],
    options: ExportOptions | None = None,
    *,
    start: int = 1,
    end: int | None = None,
    scope: str = "current branch",
    branch: str | None = None,
    exported: str = "",
    whole_word: bool = True,
) -> ExportResult:
    """Turns `start`..`end` (1-based, inclusive) of `path` (root excluded, as
    `TurnTree.path` gives it) as Markdown."""
    opts = options or ExportOptions()
    total = len(path)
    end = total if end is None else max(0, min(end, total))
    start = max(1, min(start, end or 1))
    turns = list(path[start - 1 : end])
    tree = tale.tree
    # Plot Essentials and World Info as in effect at the last exported turn
    # (the summaries' changes on the path, 2026-11-30).
    cx = context_at(tale.context, path[:end])
    parts: list[str] = []

    if opts.context:
        if cx.instructions.strip():
            parts.append(_section("AI Instructions", cx.instructions))
        if cx.plot_essentials.strip():
            parts.append(_section("Plot Essentials", cx.plot_essentials))
        if cx.summary.strip():  # the opening text; the path's summaries are in the story
            parts.append(_section("Story summary", cx.summary))
        an = cx.authors_note
        if an.text.strip():
            parts.append(_section(f"Author's Note (depth {an.depth}{'' if an.enabled else ', switched off'})", an.text))

    # World Info as it was at the end of the range: the scripts' cards come
    # from that turn's snapshot, not from the cursor's.
    show_cards = bool(tale.scripts.items) if opts.script_cards is None else opts.script_cards
    last = turns[-1] if turns else None
    snap = snapshot_at(tree, last.id if last else tree.root) if show_cards else None
    base = list(cx.world_info)
    entries = effective_world_info(base, snap) if snap is not None else base
    entries = [e for e in entries if e.enabled]
    if opts.world_info == "triggered":
        hits = trigger_world_info(entries, [(t.id, t.content) for t in turns], whole_word=whole_word)
        ids = {h.entry_id for h in hits}
        entries = [e for e in entries if e.id in ids]
    if opts.world_info != "none" and entries:
        what = "triggered within the range" if opts.world_info == "triggered" else "enabled entries"
        body = "\n".join(
            _entry(e, script=snap is not None and card_origin(base, snap, e.id) in ("script", "script_changed"),
                   notes=opts.notes)
            for e in entries)
        parts.append(f"## World Info ({len(entries)} {what})\n{body}")

    if opts.script_state and tale.scripts.items:
        snap_end = snapshot_at(tree, last.id if last else tree.root)
        blocks = []
        for s in tale.scripts.items:
            state = snap_end.state_of(s.id)
            blocks.append(f"### {tale.scripts.name_of(s.id)}\n```json\n"
                          f"{json.dumps(state, ensure_ascii=False, indent=2)}\n```\n")
        parts.append("## Script state (at the end of the range)\n" + "\n".join(blocks))

    if opts.notes and cx.notes.strip():
        parts.append(_section("Tale notes (never sent to the model)", cx.notes))

    story = []
    if start > 1:
        story.append(f"[… {start - 1} earlier turn{'s' if start > 2 else ''} omitted; see Story summary …]\n")
    story += _story(tree, path, turns, start, opts)
    parts.append("## Story\n" + "\n".join(story) if story else "## Story\n*(no turns)*\n")

    body = "\n".join(parts)
    where = f"T{start}–T{end} of {total}" if turns else f"no turns of {total}"
    if branch:
        where += f", branch “{branch}”"
    title = tale.title or "Untitled"
    tokens = estimate_tokens(body)
    head = f"# {title}: {scope} ({where})\n" + (f"Exported {exported} · " if exported else "") + \
        f"~{_k(tokens)} tokens (estimate)\n"
    text = head + "\n" + body
    return ExportResult(text=text, token_estimate=estimate_tokens(text), turn_count=len(turns), total=total,
                        start=start, end=end)


def _k(n: int) -> str:
    return f"{n / 1000:.0f}k" if n >= 10_000 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


# --------------------------------------------------------------------------- #
# Chronicles (section 20, docs/plans/2026-11-23-chronicle-export-convert.md)
# --------------------------------------------------------------------------- #

CHRONICLE_SCOPES = ("chain", "scene", "range")


@dataclass
class ChronicleExportOptions(ExportOptions):
    planning: bool = False  # each scene's planning conversation, before its turns


def _scene_fields(ctx: Any) -> list[tuple[str, str, str]]:
    """(key, heading, text) of a scene's world state, in export order (the
    outline: the scene's starting beat list, numbered)."""
    from .chronicle import render_outline

    an = ctx.authors_note
    an_head = f"Author's Note (depth {an.depth}{'' if an.enabled else ', switched off'})"
    return [("outline", "Outline", render_outline(ctx.outline)), ("plot_essentials", "Plot Essentials", ctx.plot_essentials),
            ("authors_note", an_head, an.text), ("summary", "Story summary", ctx.summary)]


_SHORT_NAMES = {"outline": "Outline", "plot_essentials": "Plot Essentials", "authors_note": "Author's Note",
                "summary": "Story summary"}
_STATUS_WORD = {"done": "done", "skipped": "skipped", "pending": "pending"}


def _changed_fields(ctx: Any, base: Any) -> set[str]:
    out = {k for (k, _, t), (_, _, b) in zip(_scene_fields(ctx), _scene_fields(base)) if t != b}
    if ctx.authors_note.to_dict() != base.authors_note.to_dict():
        out.add("authors_note")
    return out


def _card_title(e: WorldInfoEntry) -> str:
    return " ".join((e.title or "Untitled").split())


def export_chronicle(
    chronicle: Any,
    options: ChronicleExportOptions | None = None,
    *,
    scope: str = "chain",
    start: int = 1,
    end: int | None = None,
    exported: str = "",
    whole_word: bool = True,
    planning_prompt: str = "",
    head: str | None = None,
    branch: str | None = None,
) -> ExportResult:
    """A chronicle as Markdown: `chain` (every scene from the first to the
    current one: earlier scenes up to the ending the next one started from,
    the current one to the cursor), `scene` (the current scene to the
    cursor) or `range` (turns `start`..`end` of the current scene). Turn
    numbers restart in each scene (S2·T5). Later scenes show only what
    changed since the scene before them; continuity turns are not repeated.
    `head`: the current scene's story ends there instead of at the cursor (a
    named branch's head; `branch` its name, for the header).
    Scripts (section 18): the scripts' cards and (optionally) their state as
    they are at the last exported turn, after the scenes."""
    from .chronicle import beat_title, ending_number, outline_at, render_outline  # local: chronicle.py imports nothing from here
    from .chronicle_prompt import DEFAULT_BEAT_MARKS

    opts = options or ChronicleExportOptions()
    end_at = head  # `head` is reused below for each scene's heading
    if scope not in CHRONICLE_SCOPES:
        raise ValueError(f"scope must be one of {CHRONICLE_SCOPES}")
    current = chronicle.current
    chain = [current]
    if scope == "chain":
        while chain[0].parent:
            chain.insert(0, chronicle.scenes[chain[0].parent["scene"]])
    # (scene, its exported turns, the number of the first one)
    parts: list[tuple[Any, list[Any], int]] = []
    full: dict[str, list[Any]] = {}  # scene id -> its whole exported path (summary ranges)
    for i, sc in enumerate(chain):
        path = sc.tree.path(chain[i + 1].parent["leaf"]) if i + 1 < len(chain) else sc.tree.path(end_at)
        full[sc.id] = path
        first = 1
        if scope == "range":
            total = len(path)
            last = total if end is None else max(0, min(end, total))
            first = max(1, min(start, last or 1))
            path = path[first - 1 : last]
        parts.append((sc, path, first))

    out: list[str] = []
    if opts.context and chronicle.instructions.strip():
        out.append(_section("AI Instructions (narration)", chronicle.instructions))
    if opts.planning and planning_prompt.strip():
        out.append(_section("AI Instructions for planning", planning_prompt))
    if opts.notes and chronicle.notes.strip():
        out.append(_section("Chronicle notes (never sent to the model)", chronicle.notes))

    exported_ids = {sc.id for sc, _, _ in parts}
    # Each scene's Plot Essentials and World Info as in effect at its last
    # exported turn (the summaries' changes on its path, 2026-11-30).
    ctxs = {sc.id: context_at(sc.context, full[sc.id][:first - 1 + len(path)]) for sc, path, first in parts}
    prev = None  # the scene exported before this one (its parent, in a chain)
    since: dict[str, int] = {}  # field -> the number of the scene whose value it still has
    for i, (sc, path, first) in enumerate(parts):
        # Scenes are numbered by their depth in the scene tree (the first scene
        # is 1) in every scope, so S3 is the same scene in a chain export and
        # in a one-scene export; its parent is always S(n-1).
        n = chronicle.depth(sc) + 1
        mode = "Player" if sc.mode == "player" else "Co-author"
        # The title only when it is not the default one for its number.
        head = f"## Scene {n} · {mode}" if sc.title.strip() == f"Scene {n}" else f"## Scene {n}: {sc.title} · {mode}"
        if sc.parent:
            parent = chronicle.scenes.get(sc.parent["scene"])
            t = ending_number(chronicle, sc)
            if parent is not None:
                head += f" · from S{n - 1}·T{t}" + ("" if parent.id in exported_ids else f" (“{parent.title}”)")
        block = [head + "\n"]
        # ---- world state: in full for the first scene, then what changed --- #
        if opts.context:
            changed = _changed_fields(ctxs[sc.id], ctxs[prev.id]) if prev is not None else None
            unchanged: list[str] = []
            for key, label, text in _scene_fields(ctxs[sc.id]):
                shown = text
                if key == "outline":  # the list with its marks at the last exported turn of the scene
                    shown = render_outline(outline_at(sc, path[-1].id if path else sc.tree.root), DEFAULT_BEAT_MARKS)
                if changed is None:
                    since[key] = n
                    if text.strip():
                        block.append(f"### {label}\n{shown.strip()}\n")
                elif key in changed:
                    since[key] = n
                    block.append(f"### {label} (changed)\n{shown.strip() or '*(empty)*'}\n")
                else:
                    origin = since.get(key, n - 1)
                    unchanged.append(f"{_SHORT_NAMES[key]}: unchanged from S{origin}" if text.strip()
                                     else f"{_SHORT_NAMES[key]}: empty")
            if unchanged:
                block.append("\n".join(unchanged) + "\n")
        # ---- World Info: in full for the first scene, then the changes ----- #
        if opts.world_info != "none":
            entries = [e for e in ctxs[sc.id].world_info if e.enabled]
            if opts.world_info == "triggered":
                ids = {h.entry_id for h in trigger_world_info(entries, [(t.id, t.content) for t in path],
                                                              whole_word=whole_word)}
                entries = [e for e in entries if e.id in ids]
            if prev is None:
                if entries:
                    block.append(f"### World Info ({len(entries)})\n" + "\n".join(
                        _entry(e, script=False, notes=opts.notes).replace("### ", "#### ", 1) for e in entries))
            else:
                before = {e.id: e for e in ctxs[prev.id].world_info}
                now = {e.id for e in ctxs[sc.id].world_info}
                cards = [e for e in entries if e.id not in before or not e.same_card(before[e.id])]
                removed = [e for e in ctxs[prev.id].world_info if e.id not in now]
                if cards or removed:
                    lines = [_entry(e, script=False, notes=opts.notes).replace(
                        "### ", "#### " + ("(added) " if e.id not in before else "(changed) "), 1) for e in cards]
                    if removed:
                        lines.append("Removed: " + ", ".join(_card_title(e) for e in removed) + "\n")
                    block.append("### World Info changes\n" + "\n".join(lines))
        # ---- the planning conversation (optional) --------------------------- #
        if opts.planning:
            talk = [t for t in sc.planning.path() if t.content.strip()]
            if talk:
                block.append("### Planning\n" + "\n\n".join(
                    f"**{'User' if t.role == 'user' else 'Assistant'}:** {t.content.strip()}" for t in talk) + "\n")
        # ---- the story ------------------------------------------------------ #
        story: list[str] = []
        if first > 1:
            story.append(f"[… {first - 1} earlier turn{'s' if first > 2 else ''} of this scene omitted …]\n")
        story += _story(sc.tree, full[sc.id], path, first, opts, user=mode, prefix=f"S{n}·")
        block.append("### Story\n" + ("\n".join(story) if story else "*(no turns)*\n"))
        ending = sc.endings.get(path[-1].id) if path else None
        if ending is not None:
            # The version the next exported scene started from (Redo summary keeps earlier ones), else the latest.
            nxt = chain[i + 1] if i + 1 < len(chain) else None
            ending = ending.version(nxt.parent.get("version", 0) if nxt is not None else None)
            body = [ending.summary.strip() or "*(no summary)*"]
            if ending.beats:
                body.append("**Beats:**\n" + "\n".join(
                    f"{i}. {beat_title(b['text'])} — {_STATUS_WORD.get(b['status'], b['status'])}"
                    for i, b in enumerate(ending.beats, start=1)))
            if ending.wi_edits:
                lines = []
                for e in ending.wi_edits:
                    line = f"- {' '.join((e.title or 'Untitled').split())} ({e.kind})"
                    if opts.metadata and e.kind != "remove":
                        keys = ", ".join(e.keys)
                        line += (f" · keys: {keys}" if keys else "") + "\n  " + e.content.strip().replace("\n", "\n  ")
                    lines.append(line)
                body.append("**World Info edits applied to the next scene:**\n" + "\n".join(lines))
            if ending.wi_suggestions.strip():
                body.append(f"**World Info suggestions:**\n{ending.wi_suggestions.strip()}")
            block.append("### Scene ended\n" + "\n\n".join(body) + "\n")
        out.append("\n".join(block))
        prev = sc

    # ---- scripts: at the last exported turn --------------------------------- #
    last_scene, last_path, last_first = parts[-1]
    scripts = chronicle.scripts
    show_cards = bool(scripts.items) if opts.script_cards is None else opts.script_cards
    if show_cards or (opts.script_state and scripts.items):
        at = last_path[-1].id if last_path else last_scene.tree.root
        snap = chronicle.snapshot_in(last_scene, at)
        where = f"S{chronicle.depth(last_scene) + 1}·T{last_first + len(last_path) - 1}" if last_path else "its start"
        if show_cards and opts.world_info != "none":
            base = list(ctxs[last_scene.id].world_info)
            cards = [e for e in effective_world_info(base, snap)
                     if e.enabled and card_origin(base, snap, e.id) in ("script", "script_changed")]
            if cards:
                out.append(f"## Script cards (at {where})\n" + "\n".join(
                    _entry(e, script=True, notes=opts.notes) for e in cards))
        if opts.script_state and scripts.items:
            blocks = [f"### {scripts.name_of(x.id)}\n```json\n"
                      f"{json.dumps(snap.state_of(x.id), ensure_ascii=False, indent=2)}\n```\n" for x in scripts.items]
            out.append(f"## Script state (at {where})\n" + "\n".join(blocks))

    body = "\n".join(out)
    if scope == "chain":
        what = f"scenes 1–{len(parts)}, to “{current.title}”"
    elif scope == "scene":
        what = f"scene “{current.title}”"
    else:
        what = f"“{current.title}” T{last_first}–T{last_first + len(last_path) - 1}" if last_path else f"“{current.title}”"
    if branch:
        what += f", branch “{branch}”"
    tokens = estimate_tokens(body)
    header = f"# {chronicle.title or 'Untitled chronicle'}: {what}\n" + \
        (f"Exported {exported} · " if exported else "") + f"~{_k(tokens)} tokens (estimate)\n"
    text = header + "\n" + body
    return ExportResult(text=text, token_estimate=estimate_tokens(text), turn_count=sum(len(p) for _, p, _ in parts),
                        total=len(last_scene.tree.path(end_at)), start=last_first,
                        end=last_first + len(last_path) - 1 if last_path else 0)


# --------------------------------------------------------------------------- #
# Export to other platforms (section 15, docs/plans/2026-12-04-exports.md)
# --------------------------------------------------------------------------- #

# The first line of `personal_notes` in a Lite save made here; the importer
# reads the title from the line after it (like "AID adventure:").
LITE_EXPORT_HEAD = "Exported from Tale Buffet:"
LITE_INPUT = "\n{{[INPUT]}}\n"
LITE_OUTPUT = "\n{{[OUTPUT]}}\n"
LITE_AN_TEMPLATE = "[Author's note: <|>]"
LITE_AN_DISTANCE = "320"  # Lite's default insertion distance (characters, as a string)
LITE_INSTRUCTIONS = ("omit", "system")
# Lite's other top-level fields, with the values of a real save
# (tests/fixtures/lite_reference.json).
_LITE_TAIL: dict[str, Any] = {
    "wifolders_d": {},
    "wifolders_l": [],
    "completed_imgs_meta": {},
    "anotestr": LITE_AN_DISTANCE,
    "wisearchdepth": "0",
    "wiinsertlocation": "0",
}
_LITE_DOCUMENTDB: dict[str, Any] = {
    "newlineaftermemory": True,
    "documentdb_provider": "0",
    "documentdb_searchhistory": False,
    "documentdb_numresults": 3,
    "documentdb_searchrange": 300,
    "documentdb_chunksize": 800,
    "documentdb_data": "",
    "altbranches": [],
}


@dataclass
class LiteExportOptions:
    # AI Instructions and the POV line: "omit" (default) or "system" (Lite's
    # system prompt, `savedsettings.instruct_sysprompt`).
    instructions: str = "omit"
    # The POV line as the prompt sends it (section 5.1; the session passes the
    # one from the user's prompt texts). None: worked out with the default texts.
    pov_line: str | None = None


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def cards_at(world_info: Sequence[WorldInfoEntry], snap: Any) -> list[tuple[WorldInfoEntry, bool]]:
    """The cards in effect (the summary layer's `world_info` with the scripts'
    snapshot applied), each with True when the scripts added it (a script card).
    A user's card the scripts changed counts as the user's, in its changed form."""
    base = list(world_info)
    return [(e, card_origin(base, snap, e.id) == "script") for e in effective_world_info(base, snap)]


def _lite_comment(e: WorldInfoEntry) -> str:
    """Title (with "[type] " when typed), then the notes on the following lines:
    the convention the importer reads (section 15)."""
    head = f"[{e.type}] {e.title}" if e.type else e.title
    return head + (f"\n{e.notes.strip()}" if e.notes.strip() else "")


def _lite_card(e: WorldInfoEntry) -> dict[str, Any]:
    return {
        "key": ", ".join(e.keys),
        "keysecondary": "",
        "keyanti": "",
        "content": e.content,
        "comment": _lite_comment(e),
        "folder": None,
        "selective": False,
        "constant": bool(e.always_on),
        "probability": "100",
        "wigroup": "",
        "widisabled": False,
    }


def to_kobold_lite(tale: Tale, options: LiteExportOptions | None = None) -> tuple[dict[str, Any], list[str]]:
    """The tale as a KoboldAI Lite save, modeled on a real one
    (tests/fixtures/lite_reference.json), and the warnings for what is left out.
    The story is the current path (root to cursor): model turns before the
    first player turn in `prompt`, player turns as `{{[INPUT]}}` … `{{[OUTPUT]}}`
    actions, model turns as plain actions. Never exported: reasoning,
    directions, Guided Retry notes, scripts, script cards, disabled cards,
    other versions and branches, anything connection- or key-related."""
    opts = options or LiteExportOptions()
    if opts.instructions not in LITE_INSTRUCTIONS:
        raise ValueError(f"instructions must be one of {LITE_INSTRUCTIONS}")
    tree = tale.tree
    path = tree.path()
    cx = context_at(tale.context, path)
    warnings: list[str] = []

    # ---- the story ----------------------------------------------------------- #
    turns = [t for t in path if t.content.strip()]
    empty = len(path) - len(turns)
    opening: list[str] = []
    actions: list[str] = []
    for t in turns:
        text = t.content.strip()
        if t.role == "user":
            actions.append(LITE_INPUT + text + LITE_OUTPUT)
        elif not actions:
            opening.append(text)
        else:
            # A model turn after a model turn: a paragraph break, as the prompt joins them.
            actions.append(("\n\n" if not actions[-1].endswith(LITE_OUTPUT) else "") + text)

    # ---- AI Instructions and the POV line ------------------------------------ #
    pov_line = opts.pov_line if opts.pov_line is not None else pov_line_of(cx)
    pov_line = (pov_line or "").strip()
    instructions = "\n\n".join(x for x in (cx.instructions.strip(), pov_line) if x)

    # ---- Memory: Plot Essentials, then the Story summary at the cursor ------- #
    memory = "\n\n".join(x for x in (cx.plot_essentials.strip(), story_summary_text(cx.summary, path)) if x)

    # ---- World Info: the user's enabled cards at the cursor ------------------ #
    cards = cards_at(cx.world_info, snapshot_at(tree))
    user_cards = [e for e, script in cards if not script]
    script_cards = [e for e, script in cards if script and e.enabled]
    disabled = [e for e in user_cards if not e.enabled]
    exported_cards = [e for e in user_cards if e.enabled]

    an = cx.authors_note
    an_text = an.text.strip() if an.enabled else ""

    # ---- warnings ------------------------------------------------------------ #
    off_path = len(tree.nodes) - 1 - len(path)
    if off_path:
        warnings.append(f"{_plural(off_path, 'turn')} not on the current path (other versions, other branches, "
                        "turns after the current one) left out: only the current path is exported.")
    others = [b for b in tree.branches if b["id"] != tree.active_branch]
    if others:
        warnings.append(f"{_plural(len(others), 'other named branch', 'other named branches')} left out.")
    directions = sum(1 for t in path if t.meta.direction and t.meta.direction.strip())
    if directions:
        warnings.append(f"Directions on {_plural(directions, 'reply', 'replies')} left out.")
    reasoning = sum(1 for t in path if t.reasoning and t.reasoning.strip())
    if reasoning:
        warnings.append(f"Reasoning of {_plural(reasoning, 'reply', 'replies')} left out.")
    guided = sum(1 for t in path if t.meta.guided_retry_critique or t.meta.guided_retry_notes)
    if guided:
        warnings.append(f"Guided Retry notes on {_plural(guided, 'reply', 'replies')} left out.")
    if empty:
        warnings.append(f"{_plural(empty, 'empty turn')} left out.")
    if tale.scripts.items:
        warnings.append("Scripts and their data left out (Lite has no scripts).")
    if script_cards:
        warnings.append(f"{_plural(len(script_cards), 'script card')} left out.")
    if disabled:
        warnings.append(f"{_plural(len(disabled), 'disabled card')} skipped: "
                        + ", ".join(_card_title(e) for e in disabled) + ".")
    if opts.instructions == "omit":
        if cx.instructions.strip():
            warnings.append("AI Instructions left out.")
        if pov_line:
            warnings.append("The point of view line left out (it goes with the AI Instructions).")
    elif instructions:
        warnings.append("AI Instructions are in Lite's system prompt: Lite uses it only when the file is loaded "
                        "with its settings, and it replaces Lite's system prompt for all stories there.")
    if an_text:
        warnings.append(f"Author's Note depth is not carried over (Lite places it by distance: {LITE_AN_DISTANCE} "
                        "characters, its default).")
    elif an.text.strip():
        warnings.append("The Author's Note is switched off: left out.")

    # ---- the file ----------------------------------------------------------- #
    notes = [f"{LITE_EXPORT_HEAD}\n{tale.title or 'Untitled'}"]
    if cx.notes.strip():
        notes.append(cx.notes.strip())
    if warnings:
        notes.append("Not exported:\n" + "\n".join(f"- {w}" for w in warnings))
    data: dict[str, Any] = {
        "gamestarted": True,
        "prompt": "\n\n".join(opening),
        "memory": memory,
        "authorsnote": an_text,
        "anotetemplate": LITE_AN_TEMPLATE,
        "actions": actions,
        "actions_metadata": {str(i): {"Selected Text": "", "Alternative Text": []} for i in range(len(actions))},
        "worldinfo": [_lite_card(e) for e in exported_cards],
        **_LITE_TAIL,
        "personal_notes": "\n\n".join(notes),
        **_LITE_DOCUMENTDB,
    }
    if opts.instructions == "system" and instructions:
        data["savedsettings"] = {"instruct_sysprompt": instructions}  # never any other settings key
    return data, warnings


def to_aid_story_cards(
    cards: Sequence[tuple[WorldInfoEntry, bool]], include_script_cards: bool = False
) -> tuple[list[dict[str, Any]], list[str]]:
    """Cards (each with True for a script card, as `cards_at` gives them) as
    AI Dungeon's story-card import file: a JSON array of {keys, value, type,
    title, description}. Disabled cards are never exported; script cards only
    with `include_script_cards`."""
    out: list[dict[str, Any]] = []
    warnings: list[str] = []
    disabled = [e for e, _ in cards if not e.enabled]
    scripted = [e for e, script in cards if script and e.enabled]
    chosen = [e for e, script in cards if e.enabled and (include_script_cards or not script)]
    for e in chosen:
        card: dict[str, Any] = {"keys": ",".join(e.keys), "value": e.content, "type": e.type or "custom",
                                "title": e.title}
        if e.notes.strip():
            card["description"] = e.notes
        out.append(card)

    seen: dict[tuple[str, str], list[str]] = {}
    for e, c in zip(chosen, out):
        seen.setdefault((c["keys"], c["type"]), []).append(_card_title(e))
    dupes = [(k, names) for k, names in seen.items() if len(names) > 1]
    if dupes:
        warnings.append("AI Dungeon keeps only the first card for each identical keys + type; exported anyway: "
                        + "; ".join(f"{', '.join(names)} (keys “{k[0]}”, {k[1]})" for k, names in dupes) + ".")
    pinned = [e for e in chosen if e.always_on]
    if pinned:
        warnings.append(f"{_plural(len(pinned), 'pinned card')} ({', '.join(_card_title(e) for e in pinned)}): "
                        "AI Dungeon's card format has no pinned state. Pin them again in AI Dungeon, or move their "
                        "text to Plot Essentials there.")
    if chosen:
        short = sorted({k.strip() for e in chosen for k in e.keys if len(k.strip()) <= 3})
        warnings.append("Key matching differs: here keys match whole words; in AI Dungeon a key matches wherever "
                        "its text appears (a leading space means “start of a word”). Check short keys after import"
                        + (f" ({', '.join(short)})." if short else "."))
    if disabled:
        warnings.append(f"{_plural(len(disabled), 'disabled card')} skipped.")
    if scripted and not include_script_cards:
        warnings.append(f"{_plural(len(scripted), 'script card')} left out (tick Include script cards to add them).")
    return out, warnings
