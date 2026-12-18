"""Script data along the turn tree (CLAUDE.md section 18). Pure: no I/O, no engine.

Each turn may carry a ScriptSnapshot: the scripts' `state` and story cards as
they were after that turn's hooks ran. A turn without one has the same data
as its parent. The data in effect is the snapshot at the cursor, so Undo,
Retry, branches and the "1 / 3" switcher need no revert logic: moving the
cursor is the revert. A failed or aborted generation stores no turn, so it
leaves no script changes behind.

The user's own World Info stays global (`Context.world_info`). The prompt
uses the user's entries with the scripts' cards laid over them
(`effective_world_info`).

In the tale file, snapshots are stored as deltas against the snapshot a
turn inherits (`encode_snapshots` / `decode_snapshots`); in memory they are
always whole, so nothing else here needs to know.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Iterable

from .model import ModelError, ScriptSnapshot, WorldInfoEntry, as_list, as_object
from .tree import TurnTree

# A snapshot is stored whole in the file (a keyframe) at least every this many
# snapshots along a path, so a damaged delta cannot spread far.
KEYFRAME_EVERY = 50


Base = Callable[[], ScriptSnapshot] | None


def snapshot_at(tree: TurnTree, node_id: str | None = None, *, base: Base = None) -> ScriptSnapshot:
    """The script data in effect at `node_id` (default: the cursor): the
    nearest snapshot on the way to the root, or else `base()` (a chronicle
    scene's base, section 20) or an empty one. Do not change the result in
    place: `copy()` it first."""
    node = tree.get(tree.cursor if node_id is None else node_id)
    while True:
        if node.script is not None:
            return node.script
        if node.parent is None:
            return base() if base is not None else ScriptSnapshot()
        node = tree.nodes[node.parent]


def store_snapshot(tree: TurnTree, node_id: str, snapshot: ScriptSnapshot, *, base: Base = None) -> bool:
    """Record the data after `node_id`'s hooks ran. Stored only when it differs
    from what the turn already has from its parent (keeps files small).
    Returns True if a snapshot was stored."""
    node = tree.get(node_id)
    before = snapshot_at(tree, node.parent, base=base) if node.parent is not None else ScriptSnapshot()
    node.script = None if snapshot.to_dict() == before.to_dict() else snapshot.copy()
    return node.script is not None


def effective_world_info(base: Iterable[WorldInfoEntry], snapshot: ScriptSnapshot) -> list[WorldInfoEntry]:
    """The World Info a prompt uses: the user's entries in their order, each
    replaced by the scripts' version if there is one (or left out if the
    scripts removed it), then the cards the scripts added, in the order added."""
    cards = snapshot.cards
    out: list[WorldInfoEntry] = []
    seen: set[str] = set()
    for entry in base:
        seen.add(entry.id)
        if entry.id in cards:
            if cards[entry.id] is not None:
                out.append(cards[entry.id])  # type: ignore[arg-type]
        else:
            out.append(entry)
    out.extend(c for cid, c in cards.items() if cid not in seen and c is not None)
    return out


def card_origin(base: Iterable[WorldInfoEntry], snapshot: ScriptSnapshot, card_id: str) -> str | None:
    """For the UI: "user", "script" (added by the scripts), "script_changed"
    (the scripts' version of a user's card), "script_removed", or None (no such card)."""
    in_base = any(e.id == card_id for e in base)
    if card_id not in snapshot.cards:
        return "user" if in_base else None
    if snapshot.cards[card_id] is None:
        return "script_removed" if in_base else None
    return "script_changed" if in_base else "script"


def purge_card(tree: TurnTree, card_id: str, *, base: Base = None) -> int:
    """Remove a card from the scripts' data on every turn (all branches).

    Used when the user deletes one of their cards (a script's version must not
    bring it back) and when the user takes a script card over (`adopt_card`).
    Snapshots left equal to their parent's are dropped. Returns the number of
    snapshots changed.
    """
    changed = 0
    for node in tree.nodes.values():
        if node.script is not None and card_id in node.script.cards:
            del node.script.cards[card_id]
            changed += 1
    if changed:
        _drop_redundant(tree, base)
    return changed


def adopt_card(world_info: list[WorldInfoEntry], tree: TurnTree, card_id: str, at: str | None = None) -> WorldInfoEntry:
    """The user edits a script card: it becomes theirs.

    The card as it is at `at` (default: the cursor) goes into the user's World
    Info (in place of their own version, or at the end), and the scripts'
    versions of it are removed from every turn, so it no longer changes with
    Undo or branches. Scripts may still change it later, like any user card.
    Returns the user's entry; the caller then applies the user's edit to it.
    Raises KeyError if there is no such card at that point.
    """
    snap = snapshot_at(tree, at)
    card = snap.cards.get(card_id)
    if card is None:
        if card_id in snap.cards:
            raise KeyError(f"the scripts removed the card {card_id!r} at this point")
        existing = next((e for e in world_info if e.id == card_id), None)
        if existing is None:
            raise KeyError(f"no card {card_id!r}")
        return existing  # already the user's
    entry = WorldInfoEntry.from_dict(card.to_dict())
    for i, e in enumerate(world_info):
        if e.id == card_id:
            world_info[i] = entry
            break
    else:
        world_info.append(entry)
    purge_card(tree, card_id)
    return entry


def _drop_redundant(tree: TurnTree, base: Base = None) -> None:
    """Drop snapshots that equal what their turn inherits (top-down, so each
    comparison sees the final state of the turns above it). The root's own
    snapshot (a chronicle scene's pinned base, section 20) is never dropped."""
    stack = [tree.root]
    while stack:
        nid = stack.pop()
        node = tree.nodes[nid]
        if node.script is not None and node.parent is not None:
            if node.script.to_dict() == snapshot_at(tree, node.parent, base=base).to_dict():
                node.script = None
        stack.extend(node.children)


def control_changes(
    base: Iterable[WorldInfoEntry], before: ScriptSnapshot, after: ScriptSnapshot
) -> list[dict[str, str]]:
    """Cards that came under the scripts' control in one action, for a notice:
    `took_over` (a user's card the scripts changed), `hid` (a user's card they
    removed), `added` (a new card of theirs). A card the scripts already
    controlled before the action is not listed, however often they rewrite it.
    Returns `[{id, title, change}]` in the order of the cards in effect."""
    base = list(base)
    titles = {e.id: e.title for e in base}
    out: list[dict[str, str]] = []
    for cid, card in after.cards.items():
        was = card_origin(base, before, cid)
        if was not in ("user", None):
            continue
        now = card_origin(base, after, cid)
        change = {"script_changed": "took_over", "script_removed": "hid", "script": "added"}.get(now or "")
        if change and now != was:
            title = card.title if card is not None else titles.get(cid, "")
            out.append({"id": cid, "title": title, "change": change})
    return out


def script_touched(tree: TurnTree) -> tuple[set[str], set[str]]:
    """The card ids the scripts have written on any turn (all branches), and the
    types of those cards (lower case). The UI warns before a title or type
    change on such a card: scripts find their cards by title and type."""
    ids: set[str] = set()
    types: set[str] = set()
    for node in tree.nodes.values():
        if node.script is None:
            continue
        for cid, card in node.script.cards.items():
            ids.add(cid)
            if card is not None and card.type:
                types.add(card.type.lower())
    return ids, types


def purge_script_states(tree: TurnTree, script_ids: Iterable[str], *, base: Base = None) -> int:
    """Remove scripts' states from every turn (all branches): used when the
    user removes a script. Snapshots left equal to their parent's are dropped.
    Returns the number of snapshots changed."""
    ids = set(script_ids)
    changed = 0
    for node in tree.nodes.values():
        if node.script is not None and ids & set(node.script.states):
            for sid in ids:
                node.script.states.pop(sid, None)
            changed += 1
    if changed:
        _drop_redundant(tree, base)
    return changed


# --------------------------------------------------------------------------- #
# Snapshots in the file: structural deltas (docs/plans/2026-11-19-snapshot-deltas.md)
#
# A delta works on the snapshot's `to_dict()` form:
#   {"set":   [{"path": [...], "value": <JSON>}, ...],
#    "unset": [[...], ...],
#    "order": [{"path": [...], "keys": [...]}, ...]}      (empty lists left out)
# Paths are lists, so script and card ids (and state keys) may contain any
# character:
#   ["states", <script id>]               the whole state of a script new to the snapshot
#   ["states", <script id>, <key>, ...]   a key in a script's state, at any depth
#                                         of objects (arrays are stored whole)
#   ["cards", <card id>]                  a whole card, or null (a user's card the
#                                         scripts removed); `unset` removes the card
#                                         from the snapshot altogether
#   ["cards", <card id>, <field>]         one field of a card
# State paths follow nested objects because some scripts keep everything under
# one key (Toolbox: `state.toolbox`, ~7 KB, a few values of which change per
# turn). Unsets are applied first, then sets, then `order`, which restores an
# object's key order where sets and unsets alone would not give it (cards are
# shown in order; scripts may iterate the keys of their state).
# --------------------------------------------------------------------------- #


def _same(a: Any, b: Any) -> bool:
    """Equal as JSON, strictly: 1, 1.0 and true differ, and so does key order."""
    return json.dumps(a, ensure_ascii=False) == json.dumps(b, ensure_ascii=False)


def _diff(base: dict[str, Any], new: dict[str, Any], path: list[str], depth: int | None, out: dict[str, list[Any]]) -> None:
    """Add the changes from `base` to `new` (the objects at `path`) to `out`.
    `depth`: how many object levels below this one are compared key by key
    (None: all)."""
    for k in base:
        if k not in new:
            out["unset"].append(path + [k])
    for k, v in new.items():
        if k not in base:
            out["set"].append({"path": path + [k], "value": copy.deepcopy(v)})
        elif (depth is None or depth > 0) and isinstance(v, dict) and isinstance(base[k], dict):
            _diff(base[k], v, path + [k], None if depth is None else depth - 1, out)
        elif not _same(base[k], v):
            out["set"].append({"path": path + [k], "value": copy.deepcopy(v)})
    if path[0] == "cards" and len(path) == 2:
        return  # a card's fields come from `to_dict` in a fixed order
    expected = [k for k in base if k in new] + [k for k in new if k not in base]
    if expected != list(new):
        out["order"].append({"path": list(path), "keys": list(new)})


def _view(snap: ScriptSnapshot) -> dict[str, Any]:
    """`snap` as `to_dict` gives it, without copying the states: `_diff` only
    reads them and copies each value it puts into a delta."""
    return {"states": snap.states, "cards": {cid: None if c is None else c.to_dict() for cid, c in snap.cards.items()}}


def make_delta(base: ScriptSnapshot, snap: ScriptSnapshot) -> dict[str, Any]:
    """The delta that turns `base` into `snap` ({} when they are the same)."""
    return _delta(_view(base), _view(snap))


def _delta(b: dict[str, Any], n: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, list[Any]] = {"set": [], "unset": [], "order": []}
    _diff(b["states"], n["states"], ["states"], None, out)
    _diff(b["cards"], n["cards"], ["cards"], 1, out)
    return {k: v for k, v in out.items() if v}


def _path(value: Any, where: str, *, order: bool = False) -> list[str]:
    """A checked path: of a value to set or unset, or (`order`) of an object to reorder."""
    path = as_list(value, f"{where}: path")
    if not path or not all(isinstance(p, str) for p in path):
        raise ModelError(f"{where}: invalid path {path!r}")
    n = len(path) + (1 if order else 0)  # the length of a path to one of its keys
    if not ((path[0] == "states" and n >= 2) or (path[0] == "cards" and (n == 2 or (n == 3 and not order)))):
        raise ModelError(f"{where}: invalid path {path!r}")
    return path


def _holder(d: dict[str, Any], path: list[str], where: str) -> dict[str, Any]:
    """The map that holds the last key of `path`."""
    for i, k in enumerate(path[:-1]):
        d = d.get(k)  # type: ignore[assignment]
        if not isinstance(d, dict):
            raise ModelError(f"{where}: {path[: i + 1]!r} is not in the snapshot this delta is based on")
    return d


def apply_delta(base: ScriptSnapshot, delta: Any, where: str = "script_delta") -> ScriptSnapshot:
    """`base` with `delta` applied, as a new snapshot (`base` is not changed).
    A delta that does not fit its base is a ModelError naming `where`."""
    delta = as_object(delta, where)
    unknown = set(delta) - {"set", "unset", "order"}
    if unknown:
        raise ModelError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    d = base.to_dict()
    for p in as_list(delta.get("unset"), f"{where}: unset"):
        path = _path(p, where)
        holder = _holder(d, path, where)
        if path[-1] not in holder:
            raise ModelError(f"{where}: cannot unset {path!r}: not in the snapshot this delta is based on")
        del holder[path[-1]]
    for item in as_list(delta.get("set"), f"{where}: set"):
        item = as_object(item, f"{where}: set")
        if "value" not in item:
            raise ModelError(f"{where}: set without a value")
        path = _path(item.get("path"), where)
        _holder(d, path, where)[path[-1]] = copy.deepcopy(item["value"])
    for item in as_list(delta.get("order"), f"{where}: order"):
        item = as_object(item, f"{where}: order")
        path = _path(item.get("path"), where, order=True)
        keys = as_list(item.get("keys"), f"{where}: order.keys")
        target = _holder(d, path + [""], where)
        if not all(isinstance(k, str) for k in keys) or sorted(keys) != sorted(target):
            raise ModelError(f"{where}: order of {path!r} does not list the keys it has")
        reordered = {k: target[k] for k in keys}
        target.clear()
        target.update(reordered)
    return ScriptSnapshot.from_dict(d, where)


def encode_snapshots(tree: TurnTree, nodes: dict[str, dict[str, Any]], keyframe_every: int = KEYFRAME_EVERY) -> bool:
    """For saving: in `nodes` (`tree.to_dict()["nodes"]`), replace each node's
    `script` by a `script_delta` against the snapshot it inherits, except
    keyframes: the first snapshot on a path, then every `keyframe_every`-th.
    A snapshot equal to the one it inherits is left out. Returns True if any
    delta was written."""
    wrote = False
    # (node id, the snapshot it inherits as a `_view` or None, deltas since the
    # last keyframe). Each snapshot's view is made once, for all its children.
    stack: list[tuple[str, dict[str, Any] | None, int]] = [(tree.root, None, 0)]
    while stack:
        nid, base, chain = stack.pop()
        node = tree.nodes[nid]
        if node.script is not None:
            view = _view(node.script)
            if base is None or chain + 1 >= keyframe_every:
                chain = 0
            else:
                delta = _delta(base, view)
                raw = nodes[nid]
                del raw["script"]
                if delta:
                    raw["script_delta"] = delta
                    wrote = True
                chain += 1
            base = view
        stack.extend((c, base, chain) for c in node.children)
    return wrote


def decode_snapshots(tree: TurnTree, nodes: dict[str, Any]) -> None:
    """For loading: rebuild whole snapshots from the `script_delta`s in `nodes`
    (the file's node objects), root down, so each delta's base is already whole."""
    stack = [tree.root]
    while stack:
        nid = stack.pop()
        node = tree.nodes[nid]
        raw = nodes.get(nid)
        if isinstance(raw, dict) and raw.get("script_delta") is not None:
            if raw.get("script") is not None:
                raise ModelError(f"node {nid}: has both script and script_delta")
            base = snapshot_at(tree, node.parent) if node.parent is not None else ScriptSnapshot()
            node.script = apply_delta(base, raw["script_delta"], f"node {nid}: script_delta")
        stack.extend(node.children)
