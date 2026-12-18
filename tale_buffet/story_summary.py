"""The Story summary and summarized turns (SPEC sections 5, 6.1, 10.1; plan
docs/plans/2026-11-27-story-summary.md). Pure: no I/O.

The Story summary replaces Memory: the user's opening text
(`context.summary`), then the summaries of older turns on the current path.
A summary is stored on the **last** turn it covers (`meta.summary`:
{"text", "first", "wi_edits", "created"}), so it follows Undo, Retry and
branches. On a path, each summary covers the turns after the previous
summary's turn (or from the path's first turn) up to its own turn. The
covered turns are still sent while there is room and are the first to be
dropped when it runs out (prompt._fit_budget); the turns after the last
summary are the **unsummarized** ones, which the next summary covers.

    summary_ranges(path)                  the summaries on a path, in order
    split_path(path)                      (ranges, unsummarized turns)
    story_summary_parts(opening, ranges)  (text, source) parts of the Story summary
    covered_by(path)                      node id -> the summary node covering it
    summarize_range(path, estimate, ...)  the default range and its limits
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

SUMMARY_SOURCE = "summary"  # the opening text; a path summary is "summary:<node id>"

# The summary first; Plot Essentials and cards only for lasting changes (the user, 2026-11-27).
DEFAULT_SUMMARIZE_TEMPLATE = """[OOC — not part of the story] Summarize the turns above for the story summary. Reply with exactly three sections:
## Summary
What happened in these turns: events, decisions, what the characters learned or now know, and how things stand at the end. Past tense, concise; keep names and details that will matter later. Everything that happened belongs here, also what happened to characters who have cards.
## Plot Essentials
Write "None." unless a lasting fact of the current situation changed (where the story stands, who is with whom, a goal reached or given up). Only then write the full revised Plot Essentials: keep what still holds, change what changed, remove what no longer applies.
## World Info changes
Write "None." in most cases. Add a card block only when a card's text is no longer true because of a lasting change (someone died, moved away, changed sides, gained or lost something for good, a relationship changed for good), or when a new character, place, object or group appears that will matter later and has no card. Events and the latest situation go in the Summary, not in cards. For each such card:
### Card: <title> (new | changed | remove)
Keys: <comma-separated keys>
<the full entry text: lasting facts only>"""
DEFAULT_SUMMARIZE_WARN_TOKENS = 1500  # offer to summarize under this much room in the budget
DEFAULT_SUMMARIZE_FRACTION = 0.5  # a summary covers about this share of the sent history
MIN_SUMMARIZED_TURNS = 2


def node_summary(turn: Any) -> dict[str, Any] | None:
    meta = getattr(turn, "meta", None)
    return getattr(meta, "summary", None) if meta is not None else None


@dataclass(frozen=True)
class SummaryRange:
    node_id: str  # the last turn it covers, where it is stored
    first: int  # index in the path of the first turn it covers
    last: int  # index in the path of its own turn
    text: str

    @property
    def source(self) -> str:
        return f"{SUMMARY_SOURCE}:{self.node_id}"


def summary_ranges(path: Sequence[Any]) -> list[SummaryRange]:
    """The summaries on `path` (story turns, root excluded), oldest first."""
    out: list[SummaryRange] = []
    start = 0
    for i, turn in enumerate(path):
        s = node_summary(turn)
        if s is not None:
            out.append(SummaryRange(turn.id, start, i, s.get("text", "")))
            start = i + 1
    return out


def split_path(path: Sequence[Any]) -> tuple[list[SummaryRange], list[Any]]:
    """The summaries on `path` and the turns after the last of them (not summarized yet)."""
    ranges = summary_ranges(path)
    start = ranges[-1].last + 1 if ranges else 0
    return ranges, list(path[start:])


def story_summary_parts(opening: str, ranges: Sequence[SummaryRange]) -> list[tuple[str, str]]:
    """The Story summary as (text, source) paragraphs: the opening text, then
    each summary on the path. Empty ones are left out."""
    parts = [(opening, SUMMARY_SOURCE)] if opening.strip() else []
    parts += [(r.text, r.source) for r in ranges if r.text.strip()]
    return parts


def story_summary_text(opening: str, path: Sequence[Any]) -> str:
    """The Story summary as one text (the chat reference, exports)."""
    return "\n\n".join(t.strip() for t, _ in story_summary_parts(opening, summary_ranges(path)))


def covered_by(path: Sequence[Any]) -> dict[str, str]:
    """Node id -> the id of the summary node whose range covers it."""
    out: dict[str, str] = {}
    for r in summary_ranges(path):
        for turn in path[r.first:r.last + 1]:
            out[turn.id] = r.node_id
    return out


def summarize_range(
    path: Sequence[Any], estimate: Callable[[str], int], *, end_id: str | None = None,
    fraction: float = DEFAULT_SUMMARIZE_FRACTION,
) -> dict[str, Any]:
    """The turns "Summarize older turns" would cover now: the oldest turns
    not summarized yet until their tokens reach `fraction` of all of those, at least
    MIN_SUMMARIZED_TURNS, never the latest user turn or the last turn (the
    cursor) or anything after them. `end_id` picks another last turn among
    the allowed ones.

    Returns {"available", "reason", "first", "last", "turns": [{id, n, role,
    tokens, allowed}], "tokens", "sent_tokens"}; `n` is the turn's number on
    the path (from 1)."""
    ranges, sent = split_path(path)
    offset = len(path) - len(sent)
    tokens = [estimate(t.content or "") for t in sent]
    total = sum(tokens)
    user = [i for i, t in enumerate(sent) if t.role == "user"]
    limit = len(sent) - 2  # never the cursor
    if user:
        limit = min(limit, user[-1] - 1)  # never the latest user turn
    rows = [{"id": t.id, "n": offset + i + 1, "role": t.role, "tokens": tokens[i],
             "allowed": MIN_SUMMARIZED_TURNS - 1 <= i <= limit} for i, t in enumerate(sent)]
    out: dict[str, Any] = {"available": False, "reason": "", "first": None, "last": None, "turns": rows,
                           "tokens": 0, "sent_tokens": total}
    if limit < MIN_SUMMARIZED_TURNS - 1:
        out["reason"] = (f"Summarize needs at least {MIN_SUMMARIZED_TURNS} turns before the latest player turn and "
                         f"the last turn that are not summarized yet.")
        return out
    if end_id is not None:
        idx = next((i for i, t in enumerate(sent) if t.id == end_id), None)
        if idx is None or not rows[idx]["allowed"]:
            out["reason"] = "That turn cannot end the summarized range (it must be an older, not yet summarized turn)."
            return out
    else:
        target, run, idx = total * fraction, 0, limit
        for i, n in enumerate(tokens):
            run += n
            if i >= MIN_SUMMARIZED_TURNS - 1 and run >= target:
                idx = min(i, limit)
                break
    out.update(available=True, first=sent[0].id, last=sent[idx].id, tokens=sum(tokens[:idx + 1]))
    return out


def summary_meta(text: str, first: str, wi_edits: Sequence[dict[str, Any]], created: str, *,
                 plot_essentials: dict[str, str] | None = None, layer: bool = True) -> dict[str, Any]:
    """A turn's `meta.summary`. `wi_edits`: the card edits, each with
    `card_id` (the card it changes or makes) and `before` (the card as it was;
    None: a new card); `plot_essentials`: {"before", "after"} when it changed.
    `layer`: the changes are in the summary layer (below), not in the global fields."""
    out = {"text": text, "first": first, "wi_edits": [dict(e) for e in wi_edits], "created": created,
           "layer": layer}
    if plot_essentials is not None:
        out["plot_essentials"] = dict(plot_essentials)
    return out


# --------------------------------------------------------------------------- #
# The summary layer (docs/plans/2026-11-27-summary-context-layer.md)
#
# The Plot Essentials and World Info changes of an accepted summary stay on
# its turn (`meta.summary.wi_edits`, `meta.summary.plot_essentials`) instead
# of being written into the context's own (global) fields. `layer_at` gives
# the values in effect at the end of a path: the global fields, then the
# changes of each summary on the path, in order. A summary carries
# `"layer": true` when its changes are in the layer; `"layer": false` marks
# one accepted before the layer whose changes stayed in the global fields
# (`migrate_layer`); one without the key was not migrated yet. Both are left
# out of the layer.
#
# Rows of `wi_edits` (each with `card_id`):
#   new      a card the summary made: {title, keys, content} and, optionally,
#            the card's other fields {enabled, always_on, type, notes}
#   changed  replaces the card's title, keys and entry
#   remove   disables the card
# `before` is the card as the summary found it (None for `new`); a row may
# carry `updated_at` (the card's change time, for scripts).
# --------------------------------------------------------------------------- #

CARD_EXTRA = ("enabled", "always_on", "type", "notes")  # a `new` row's fields besides its text


def is_layered(s: Any) -> bool:
    """A summary whose changes are in the layer (not in the global fields)."""
    return isinstance(s, dict) and s.get("layer") is True


def _has_changes(s: dict[str, Any]) -> bool:
    return bool(s.get("wi_edits")) or s.get("plot_essentials") is not None


def card_state(card: Any) -> dict[str, Any]:
    """A card as a summary's change found it (title, keys, entry, on/off)."""
    return {"title": card.title, "keys": list(card.keys), "content": card.content, "enabled": card.enabled}


def _text_of(card: Any) -> tuple[str, list[str], str]:
    return card.title, list(card.keys), card.content


@dataclass
class CardOrigin:
    """Where a card in effect comes from, for the tabs' badges."""

    made_by: str | None = None  # the summary that made it (a `new` row); None: the user's card
    text_node: str | None = None  # the summary whose title, keys and entry show; None: the card's own
    off_node: str | None = None  # the latest summary that disabled it
    conflict: bool = False  # the card changed under `text_node`'s change since that was made

    @property
    def node(self) -> str:
        """The latest summary on the path that touches the card."""
        return self.off_node or self.text_node or self.made_by or ""


@dataclass
class Layer:
    plot_essentials: str
    world_info: list[Any]  # WorldInfoEntry; the cards the layer does not touch are the global objects
    pe_node: str | None = None  # the summary whose Plot Essentials show
    pe_conflict: bool = False
    cards: dict[str, CardOrigin] = field(default_factory=dict)
    nodes: list[str] = field(default_factory=list)  # the layered summaries with changes on the path


def layer_at(plot_essentials: str, world_info: Sequence[Any], path: Sequence[Any]) -> Layer:
    """The Plot Essentials and World Info in effect at the end of `path`."""
    from .model import WorldInfoEntry  # local: this module needs nothing else from model

    cards = list(world_info)
    index = {c.id: i for i, c in enumerate(cards)}
    copied: set[str] = set()

    def own(cid: str) -> Any:  # copy on write: the global cards are never changed
        i = index[cid]
        if cid not in copied:
            cards[i] = WorldInfoEntry.from_dict(cards[i].to_dict())
            copied.add(cid)
        return cards[i]

    out = Layer(plot_essentials, cards)
    for turn in path:
        s = node_summary(turn)
        if not is_layered(s) or not _has_changes(s):
            continue
        out.nodes.append(turn.id)
        for row in s.get("wi_edits") or []:
            cid = row.get("card_id")
            if not cid:
                continue
            kind = row.get("kind", "new")
            if kind == "remove":
                if cid in index:
                    card = own(cid)
                    card.enabled = False
                    card.updated_at = row.get("updated_at") or card.updated_at
                    out.cards.setdefault(cid, CardOrigin()).off_node = turn.id
                continue
            if cid not in index:
                if kind == "changed" and row.get("before") is not None:
                    continue  # the card it changed was deleted
                card = WorldInfoEntry(id=cid, title=row.get("title", ""), keys=list(row.get("keys") or []),
                                      content=row.get("content", ""), enabled=bool(row.get("enabled", True)),
                                      always_on=bool(row.get("always_on", False)), type=row.get("type") or "",
                                      notes=row.get("notes") or "", updated_at=row.get("updated_at") or "")
                cards.append(card)
                index[cid] = len(cards) - 1
                copied.add(cid)
                out.cards[cid] = CardOrigin(made_by=turn.id, text_node=turn.id)
                continue
            card = own(cid)
            before = row.get("before")
            origin = out.cards.setdefault(cid, CardOrigin())
            origin.conflict = before is not None and _text_of(card) != (
                before.get("title", ""), list(before.get("keys") or []), before.get("content", ""))
            card.title = row.get("title", "")
            card.keys = list(row.get("keys") or [])
            card.content = row.get("content", "")
            card.updated_at = row.get("updated_at") or card.updated_at
            origin.text_node = turn.id
        pe = s.get("plot_essentials")
        if pe is not None:
            out.pe_conflict = pe.get("before", "") != out.plot_essentials
            out.plot_essentials = pe.get("after", "")
            out.pe_node = turn.id
    return out


def context_at(context: Any, path: Sequence[Any]) -> Any:
    """`context` (a tale's Context or a scene's SceneContext) with the Plot
    Essentials and World Info in effect at the end of `path`: a shallow copy,
    or `context` itself when no summary on the path changes them. Read-only:
    the context itself is never changed through it."""
    layer = layer_at(context.plot_essentials, context.world_info, path)
    if not layer.nodes:
        return context
    out = copy.copy(context)
    out.plot_essentials = layer.plot_essentials
    out.world_info = layer.world_info
    return out


def layer_key(path: Sequence[Any]) -> str:
    """Names the layer at the end of `path` (the layered summaries with
    changes on it): the page reloads its copy of the context when it changes."""
    return ",".join(t.id for t in path if is_layered(node_summary(t)) and _has_changes(node_summary(t)))


@dataclass
class LayerChange:
    """A change to the layer and the global fields, checked before it is
    made: `nodes` are the summary turns whose changes it edits (the session
    refuses it where one of them is on a fixed path); `apply()` makes it."""

    nodes: set[str] = field(default_factory=set)
    deleted: list[str] = field(default_factory=list)  # the user's cards deleted (purged by the session)
    ops: list[Callable[[], None]] = field(default_factory=list)

    def apply(self) -> None:
        for op in self.ops:
            op()


ALL_KINDS = ("new", "changed", "remove")


def _rows_without(turn: Any, cid: str, kinds: Sequence[str] = ALL_KINDS) -> None:
    s = turn.meta.summary
    turn.meta.summary = {**s, "wi_edits": [r for r in s.get("wi_edits") or []
                                          if not (r.get("card_id") == cid and r.get("kind", "new") in kinds)]}


def _pe_without(turn: Any) -> None:
    turn.meta.summary = {k: v for k, v in turn.meta.summary.items() if k != "plot_essentials"}


def _row(turn: Any, cid: str, kinds: Sequence[str]) -> dict[str, Any] | None:
    """The last row of the summary on `turn` for card `cid` (the dict inside
    the summary: changing it changes the summary)."""
    rows = [r for r in (turn.meta.summary.get("wi_edits") or [])
            if r.get("card_id") == cid and r.get("kind", "new") in kinds]
    return rows[-1] if rows else None


def route_edit(context: Any, path: Sequence[Any], new_pe: str, new_cards: Sequence[Any], *,
               stamp: str = "") -> LayerChange:
    """A save of the Context / Scene / World Info tabs, whose copy shows the
    values in effect at the end of `path`. A value a summary on the path set
    goes to that summary's version; anything else goes to the global field,
    as before the layer. A card a summary made is not global: its other
    fields go to that summary's row, and deleting it removes the summaries'
    rows for it on the path. `new_cards`: the cards as the tab has them (the
    global cards keep that order). `stamp`: the time of the change, for the
    cards it changes (scripts read it)."""
    layer = layer_at(context.plot_essentials, context.world_info, path)
    turns = {t.id: t for t in path}
    eff = {c.id: c for c in layer.world_info}
    mine = {c.id: c for c in context.world_info}
    change = LayerChange()
    ops = change.ops

    def edit_row(node: str, cid: str, kinds: Sequence[str], values: dict[str, Any]) -> None:
        change.nodes.add(node)
        ops.append(lambda: _row(turns[node], cid, kinds).update(values))

    def drop_rows(node: str, cid: str, kinds: Sequence[str] = ALL_KINDS) -> None:
        change.nodes.add(node)
        ops.append(lambda: _rows_without(turns[node], cid, kinds))

    global_pe = context.plot_essentials
    if new_pe != layer.plot_essentials:
        if layer.pe_node:
            pe_node = layer.pe_node
            change.nodes.add(pe_node)
            ops.append(lambda: turns[pe_node].meta.summary["plot_essentials"].update(after=new_pe))
        else:
            global_pe = new_pe

    new_global: list[Any] = []
    for card in new_cards:
        origin = layer.cards.get(card.id)
        if origin is None or card.id not in eff:
            new_global.append(card)  # a card of the user's the layer does not touch, or a new one
            continue
        was = eff[card.id]
        if _text_of(card) != _text_of(was) and origin.text_node:
            edit_row(origin.text_node, card.id, ("new", "changed"),
                     {"title": card.title, "keys": list(card.keys), "content": card.content,
                      **({"updated_at": stamp} if stamp else {})})
        if origin.off_node and card.enabled and not was.enabled:
            # Switched back on where summaries disabled it: their `remove` rows go.
            for t in path:
                if t.id in layer.nodes and _row(t, card.id, ("remove",)) is not None:
                    drop_rows(t.id, card.id, ("remove",))
        if card.id not in mine:
            # A card a summary made: its other fields are in that summary's row.
            extra = {k: getattr(card, k) for k in CARD_EXTRA}
            if origin.off_node and not card.enabled:
                del extra["enabled"]  # off because a summary disabled it, not changed here
            if any(extra[k] != getattr(was, k) for k in extra):
                edit_row(origin.made_by, card.id, ("new",), extra)
            continue
        own = mine[card.id]
        kept = copy.copy(card)
        if origin.text_node:  # the global text stays the user's own (hidden here)
            kept.title, kept.keys, kept.content = own.title, list(own.keys), own.content
        if origin.off_node and not card.enabled:
            kept.enabled = own.enabled
        kept.updated_at = own.updated_at if kept.same_card(own) else (stamp or card.updated_at)
        new_global.append(kept)

    kept_ids = {c.id for c in new_cards}
    for cid in eff:
        if cid in kept_ids:
            continue
        if cid in mine:
            change.deleted.append(cid)  # the user's own card: gone everywhere
            continue
        for t in path:  # a card a summary made: the rows for it on the path go
            if t.id in layer.nodes and _row(t, cid, ALL_KINDS) is not None:
                drop_rows(t.id, cid)

    def set_global() -> None:
        context.plot_essentials = global_pe
        context.world_info = new_global

    ops.append(set_global)
    return change


def make_permanent(context: Any, path: Sequence[Any], what: str) -> LayerChange:
    """Make permanent: the value in effect at the end of `path` (`what`:
    "plot_essentials" or a card id) goes into the global field, for every
    branch, and the changes to it of the summaries on the path are removed."""
    from .model import WorldInfoEntry

    layer = layer_at(context.plot_essentials, context.world_info, path)
    change = LayerChange()
    on_path = [t for t in path if t.id in layer.nodes]
    if what == "plot_essentials":
        if layer.pe_node is None:
            raise ValueError("no summary changes the Plot Essentials here")
        value = layer.plot_essentials
        for t in on_path:
            if t.meta.summary.get("plot_essentials") is not None:
                change.nodes.add(t.id)
                change.ops.append(lambda t=t: _pe_without(t))
        change.ops.append(lambda: setattr(context, "plot_essentials", value))
        return change
    if what not in layer.cards:
        raise ValueError("no summary changes this card here")
    card = WorldInfoEntry.from_dict(next(c for c in layer.world_info if c.id == what).to_dict())
    for t in on_path:
        if _row(t, what, ALL_KINDS) is not None:
            change.nodes.add(t.id)
            change.ops.append(lambda t=t: _rows_without(t, what))

    def put() -> None:
        for i, c in enumerate(context.world_info):
            if c.id == what:
                context.world_info[i] = card
                return
        context.world_info.append(card)

    change.ops.append(put)
    return change


def drop_change(context: Any, path: Sequence[Any], what: str) -> LayerChange:
    """Drop the summary's version: the latest summary on the path that changes
    `what` ("plot_essentials" or a card id) no longer changes it. A card that
    summary made goes with it."""
    layer = layer_at(context.plot_essentials, context.world_info, path)
    turns = {t.id: t for t in path}
    change = LayerChange()
    if what == "plot_essentials":
        if layer.pe_node is None:
            raise ValueError("no summary changes the Plot Essentials here")
        node = layer.pe_node
        change.nodes.add(node)
        change.ops.append(lambda: _pe_without(turns[node]))
        return change
    origin = layer.cards.get(what)
    if origin is None:
        raise ValueError("no summary changes this card here")
    node = origin.node
    change.nodes.add(node)
    change.ops.append(lambda: _rows_without(turns[node], what))
    return change


def purge_layer_card(turns: Any, card_id: str) -> int:
    """The user deleted their card: no summary's change may bring it back
    (`turns`: every turn of the tree, all branches). Returns the number of
    summaries changed."""
    n = 0
    for turn in turns:
        s = node_summary(turn)
        if s and any(r.get("card_id") == card_id for r in s.get("wi_edits") or []):
            _rows_without(turn, card_id)
            n += 1
    return n


def layer_view(context: Any, path: Sequence[Any], fixed: Callable[[str], str | None] = lambda _n: None
               ) -> dict[str, Any]:
    """For the Context / Scene / World Info tabs: what the layer sets at the
    end of `path`, each with the summary it comes from (its turns
    T`from`–T`to`) and why it cannot change there (`fixed`, section 20)."""
    layer = layer_at(context.plot_essentials, context.world_info, path)
    spans = {r.node_id: (r.first + 1, r.last + 1) for r in summary_ranges(path)}

    def where(node: str | None) -> dict[str, Any] | None:
        if not node:
            return None
        a, b = spans.get(node, (None, None))
        return {"node": node, "from": a, "to": b, "fixed": fixed(node)}

    mine = {c.id: c for c in context.world_info}
    cards = {}
    for cid, o in layer.cards.items():
        own = mine.get(cid)
        cards[cid] = {
            "made": where(o.made_by) if own is None else None,
            "text": where(o.text_node), "off": where(o.off_node), "latest": where(o.node),
            "conflict": o.conflict,
            # The user's own version, hidden here (None: a card a summary made).
            "own": card_state(own) if own is not None else None,
        }
    pe = where(layer.pe_node)
    return {
        "key": layer_key(path),
        "at": path[-1].id if path else None,
        "plot_essentials": {**pe, "conflict": layer.pe_conflict, "own": context.plot_essentials} if pe else None,
        "cards": cards,
    }


# ---- Migration: summaries accepted before the layer ------------------------ #


def migrate_document(doc: Any) -> str | None:
    """`migrate_layer` for a whole tale (its context and turn tree) or
    chronicle (each scene's); for `storage.JsonFileStore(migrate=...)`.
    Returns a note for the user, or None when nothing changed."""
    parts = [(s.context, s.tree) for s in doc.scenes.values()] if hasattr(doc, "scenes") else [(doc.context, doc.tree)]
    moved = kept = 0
    for context, tree in parts:
        done = migrate_layer(context, tree)
        if done:
            moved += done["moved"]
            kept += done["kept"]
    if not moved and not kept:
        return None
    out = []
    if moved:
        out.append(f"the Plot Essentials and World Info changes of {moved} summar{'y' if moved == 1 else 'ies'} "
                   f"now follow the story's path (the summary layer)")
    if kept:
        out.append(f"{kept} older summar{'y' if kept == 1 else 'ies'} without the values their changes replaced "
                   f"keep{'s' if kept == 1 else ''} its changes in the global fields")
    return "; ".join(out)


def migrate_layer(context: Any, tree: Any) -> dict[str, int] | None:
    """Summaries accepted before the layer (no `layer` key) wrote their
    changes into the global fields. Where every change has its `before`, the
    global fields are rolled back and the changes move into the layer;
    otherwise they stay global (`"layer": false`). The value a change shows
    now (the global one, the user's edits since included) becomes the
    summary's version, so the story reads the same at its end. Returns
    {"moved", "kept"}, or None when there was nothing to migrate."""
    todo = [n for n in tree.nodes.values() if isinstance(node_summary(n), dict) and "layer" not in n.meta.summary]
    if not todo:
        return None
    cards = {c.id: c for c in context.world_info}
    moved, kept = [], 0
    # The latest first: each rollback restores what the summary found.
    for turn in sorted(todo, key=lambda n: n.meta.summary.get("created") or "", reverse=True):
        s = dict(turn.meta.summary)
        rows = [dict(r) for r in s.get("wi_edits") or []]
        if not all("before" in r and r.get("card_id") for r in rows):
            turn.meta.summary = {**s, "layer": False}
            kept += 1
            continue
        out = []
        for row in reversed(rows):
            card = cards.get(row["card_id"])
            if card is None:
                continue  # the user deleted the card since: deleting is global
            kind, before = row.get("kind", "new"), row.get("before")
            if kind == "remove":
                if card.enabled:
                    continue  # switched back on since: the user's choice stays
                card.enabled = bool((before or {}).get("enabled", True))
            elif before is None:  # a card the summary made: it leaves the global list
                row.update(kind="new", title=card.title, keys=list(card.keys), content=card.content,
                           **{k: getattr(card, k) for k in CARD_EXTRA})
                if card.updated_at:
                    row["updated_at"] = card.updated_at
                context.world_info.remove(card)
                del cards[card.id]
            else:
                row.update(kind="changed", title=card.title, keys=list(card.keys), content=card.content)
                card.title = before.get("title", card.title)
                card.keys = list(before.get("keys") or [])
                card.content = before.get("content", "")
            out.append(row)
        s["wi_edits"] = list(reversed(out))
        pe = s.get("plot_essentials")
        if pe is not None:
            s["plot_essentials"] = {"before": pe.get("before", ""), "after": context.plot_essentials}
            context.plot_essentials = pe.get("before", "")
        s["layer"] = True
        turn.meta.summary = s
        moved.append(turn)
    # What each change replaced, as the layer sees it now (a summary on another
    # branch may have found other values than the global fields held then).
    for turn in moved:
        layer = layer_at(context.plot_essentials, context.world_info, tree.path(turn.id)[:-1])
        found = {c.id: c for c in layer.world_info}
        for row in turn.meta.summary["wi_edits"]:
            card = found.get(row["card_id"])
            row["before"] = card_state(card) if card is not None and row.get("kind") != "new" else None
        if turn.meta.summary.get("plot_essentials") is not None:
            turn.meta.summary["plot_essentials"]["before"] = layer.plot_essentials
    return {"moved": len(moved), "kept": kept}
