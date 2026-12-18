"""Chronicles (docs/plans/2026-11-22-chronicles-core.md, SPEC section 20).
Pure: no I/O.

A chronicle is a story told in scenes. Scenes form a tree: a scene starts
from an *ending* of its parent scene (a turn of the parent's story tree,
`parent.leaf`), and one ending can lead to several next scenes. Each scene
holds its own world state (`context`: outline, Plot Essentials, Memory,
World Info, Author's Note), a linear planning conversation (`planning`, a
turn tree used like a chat) and its story (`tree`, a turn tree used like a
tale's). AI Instructions are the chronicle's, shared by all scenes.

In the file, a non-root scene stores `context_delta` against its parent
scene's context instead of `context` (`make_context_delta`); in memory every
scene has a whole context.

Named branches live inside a scene's story tree, as in tales (section 4.2);
the planning conversation has none. Scripts belong to the chronicle (one
list for all scenes, section 18). A scene's turns carry script snapshots as
a tale's do; a turn without one inherits, inside its scene, the nearest
snapshot towards the scene's root, and past that the *scene base*: the data
in effect at the parent's ending (`snapshot_in`; computed, never stored).
In the file, snapshot deltas never cross into another scene: the first
snapshot on a path inside a scene is stored whole (2026-11-23). A snapshot
on a scene tree's root is the scene's own starting data and hides the base:
Take over and deleting a card in a scene write one there (`purge_card`), so
the parent's data cannot bring the card back in this scene only.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from typing import Any

from . import formats, textdelta
from .formats import extra_of, with_extra
from .model import (
    BEAT_STATUSES, AuthorsNote, Clock, IdFactory, ModelError, Script, Scripts, ScriptSnapshot, WorldInfoEntry, as_list, as_object,
    as_text, card_time, new_id, utc_now_iso,
)
from .pov import Pov
from .script_state import (
    _diff, _holder, decode_snapshots, encode_snapshots, purge_card, purge_script_states, snapshot_at,
)
from .story_summary import context_at
from .tree import TurnTree

FORMAT_VERSION = 1
# Version 2 (2026-11-23): scenes may have named branches and script data, the
# chronicle a script list. Written only when it has one of them.
SCRIPTS_VERSION = 2
# Version 3 (2026-11-26): the outline is a beat list ({"text", "status"}),
# and a turn's `meta.beats` the whole list there. Always written since.
OUTLINE_VERSION = 3
SUPPORTED_VERSIONS = (FORMAT_VERSION, SCRIPTS_VERSION, OUTLINE_VERSION)
assert formats.CURRENT["chronicle"] == OUTLINE_VERSION
KIND = "chronicle"
MODES = ("coauthor", "player")
TABS = ("plan", "play")
DEFAULT_PLANNING_PROMPT = (
    "You are helping the user plan the next scene of a story you co-write with them. Discuss, suggest and "
    "refine. When asked, write the scene outline as a short list of beats. Do not write the scene itself."
)
DEFAULT_CONTINUITY_TURNS = 4
DEFAULT_SCENE_SUMMARY_TEMPLATE = "[{title}]\n{summary}"
# Strings of the base longer than this are stored as line deltas when shorter.
TEXT_DELTA_MIN = 200


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #


@dataclass
class SceneContext:
    """A scene's world state; the tale's field shapes, and `outline`: the beat
    list at the scene's start ([{"text", "status"}], 2026-11-26)."""

    outline: list[dict[str, str]] = field(default_factory=list)
    plot_essentials: str = ""
    summary: str = ""  # the opening Story summary (`memory` before 2026-11-27)
    authors_note: AuthorsNote = field(default_factory=AuthorsNote)
    world_info: list[WorldInfoEntry] = field(default_factory=list)
    # Point of view and protagonist (2026-11-30, section 5.1): part of the
    # scene's world state; saved only when not the default.
    pov: Pov = field(default_factory=Pov)
    # Keys this version does not know, written back unchanged (SPEC section 4.5).
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "outline": copy.deepcopy(self.outline),
            "plot_essentials": self.plot_essentials,
            "summary": self.summary,
            "authors_note": self.authors_note.to_dict(),
            "world_info": [e.to_dict() for e in self.world_info],
        }
        if not self.pov.is_default():
            d["pov"] = self.pov.to_dict()
        return with_extra(d, self.extra)

    @classmethod
    def from_dict(cls, d: Any, where: str = "context") -> SceneContext:
        d = as_object(d, where, optional=True)
        if "memory" in d:  # before 2026-11-27 (also a page loaded before then)
            d = {k: v for k, v in d.items() if k != "memory"} | {"summary": d.get("summary", d["memory"])}
        return cls(
            outline=as_beats(d.get("outline") or [], f"{where}.outline"),
            plot_essentials=as_text(d.get("plot_essentials"), f"{where}.plot_essentials"),
            summary=as_text(d.get("summary"), f"{where}.summary"),
            authors_note=AuthorsNote.from_dict(d.get("authors_note")),
            world_info=[WorldInfoEntry.from_dict(e) for e in as_list(d.get("world_info"), f"{where}.world_info")],
            pov=Pov.from_dict(d.get("pov"), f"{where}.pov"),
            extra=extra_of(d, SCENE_CONTEXT_KEYS),
        )

    def copy(self) -> SceneContext:
        return SceneContext.from_dict(copy.deepcopy(self.to_dict()))


SCENE_CONTEXT_KEYS = frozenset({"outline", "plot_essentials", "summary", "authors_note", "world_info", "pov"})
WI_EDIT_KINDS = ("new", "changed", "remove")


@dataclass
class WIEdit:
    """A World Info card edit from End scene (2026-11-23): `new` adds a card,
    `changed` replaces the keys and entry of the card `card_id`, `remove`
    disables it. Applied to the next scene, never to the ended one."""

    kind: str = "new"
    title: str = ""
    keys: list[str] = field(default_factory=list)
    content: str = ""
    card_id: str | None = None  # changed / remove: the card it matched
    # A `Pinned: yes|no` line (the Creator's card blocks, section 22): the
    # card's `always_on`; None: not said (a new card is not pinned, a changed
    # one keeps its value).
    always_on: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"kind": self.kind, "title": self.title, "keys": list(self.keys), "content": self.content}
        if self.card_id:
            d["card_id"] = self.card_id
        if self.always_on is not None:
            d["always_on"] = self.always_on
        return d

    @classmethod
    def from_dict(cls, d: Any, where: str = "a World Info edit") -> WIEdit:
        d = as_object(d, where)
        kind = d.get("kind", "new")
        if kind not in WI_EDIT_KINDS:
            raise ModelError(f"{where}: kind must be one of {WI_EDIT_KINDS}")
        card_id = d.get("card_id")
        if card_id is not None and not isinstance(card_id, str):
            raise ModelError(f"{where}: card_id must be text")
        if kind != "new" and not card_id:
            raise ModelError(f"{where}: a {kind} edit names the card it changes (card_id)")
        always_on = d.get("always_on")
        if always_on is not None and not isinstance(always_on, bool):
            raise ModelError(f"{where}: always_on must be true or false")
        return cls(kind=kind, title=as_text(d.get("title"), f"{where}.title"),
                   keys=[str(k) for k in as_list(d.get("keys"), f"{where}.keys")],
                   content=as_text(d.get("content"), f"{where}.content"), card_id=card_id or None,
                   always_on=always_on)


@dataclass
class Ending:
    """A turn where its scene ended: the summary that went into the next
    scene's Memory, the World Info edits applied to it (`wi_edits`), the
    model's World Info text that was not a card edit (`wi_suggestions`; all of
    it in endings before 2026-11-23), and the beat list at the ending
    (`beats`: [{"text", "status"}]; endings of 2026-11-25 also had `n`).

    Its fields hold the latest version. `versions` (2026-11-30): the earlier
    ones, oldest first, kept when Redo summary made a new version while next
    scenes had started from them; version `i` is `versions[i]`, and version
    `len(versions)` the latest. A next scene records the version it started
    from (`parent.version`; missing: 0)."""

    summary: str = ""
    wi_suggestions: str = ""
    created: str = ""
    wi_edits: list[WIEdit] = field(default_factory=list)
    beats: list[dict[str, Any]] = field(default_factory=list)
    versions: list[Ending] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"summary": self.summary, "wi_suggestions": self.wi_suggestions, "created": self.created}
        if self.wi_edits:  # older endings stay as they were
            d["wi_edits"] = [e.to_dict() for e in self.wi_edits]
        if self.beats:
            d["beats"] = [dict(b) for b in self.beats]
        if self.versions:
            d["versions"] = [v.to_dict() for v in self.versions]
        return d

    @classmethod
    def from_dict(cls, d: Any, where: str, *, nested: bool = False) -> Ending:
        d = as_object(d, where)
        beats = as_beats(d.get("beats") or [], f"{where}.beats")
        if nested and "versions" in d:
            raise ModelError(f"{where}: a version has no versions of its own")
        return cls(summary=as_text(d.get("summary"), f"{where}.summary"),
                   wi_suggestions=as_text(d.get("wi_suggestions"), f"{where}.wi_suggestions"),
                   created=as_text(d.get("created"), f"{where}.created"),
                   wi_edits=[WIEdit.from_dict(e, f"{where}.wi_edits")
                             for e in as_list(d.get("wi_edits"), f"{where}.wi_edits")],
                   beats=beats,
                   versions=[cls.from_dict(v, f"{where}.versions[{i}]", nested=True)
                             for i, v in enumerate(as_list(d.get("versions"), f"{where}.versions"))])

    @property
    def latest(self) -> int:
        """The latest version's number."""
        return len(self.versions)

    def version(self, i: int | None = None) -> Ending:
        """Version `i` (None, or past the last: the latest)."""
        return self.versions[i] if i is not None and 0 <= i < len(self.versions) else self


@dataclass
class SceneStart:
    """Scene start snapshot (2026-11-30, plan docs/plans/2026-11-30-scene-start-snapshots.md):
    the scene's own world state (`context`: Plot Essentials, Story summary,
    Author's Note, World Info, and the beat list then) and the chronicle's AI
    Instructions as they were just before its first Play turn (`turn`: that
    turn's number; a later one for a scene that had turns before the
    snapshots). Written once, never updated; in the file a delta against the
    scene's own context (`instructions` only when they differ from the
    chronicle's)."""

    context: SceneContext
    instructions: str = ""
    turn: int = 1
    created: str = ""

    def to_dict(self, own: SceneContext, instructions: str) -> dict[str, Any]:
        d: dict[str, Any] = {"delta": make_context_delta(own, self.context), "turn": self.turn,
                             "created": self.created}
        if self.instructions != instructions:
            d["instructions"] = self.instructions
        return d

    @classmethod
    def from_dict(cls, d: Any, own: SceneContext, instructions: str, where: str) -> SceneStart:
        d = as_object(d, where)
        turn = d.get("turn", 1)
        if isinstance(turn, bool) or not isinstance(turn, int) or turn < 1:
            raise ModelError(f"{where}.turn must be a whole number >= 1")
        return cls(context=apply_context_delta(own, d.get("delta") or {}, f"{where}.delta"),
                   instructions=as_text(d["instructions"], f"{where}.instructions") if "instructions" in d
                   else instructions,
                   turn=turn, created=as_text(d.get("created"), f"{where}.created"))


@dataclass
class Scene:
    id: str = field(default_factory=new_id)
    title: str = "Scene 1"
    parent: dict[str, str] | None = None  # {"scene": id, "leaf": node id}; None for the root scene
    mode: str = "coauthor"
    context: SceneContext = field(default_factory=SceneContext)
    planning: TurnTree = field(default_factory=TurnTree)
    tree: TurnTree = field(default_factory=TurnTree)
    endings: dict[str, Ending] = field(default_factory=dict)
    tab: str = "plan"
    # The scene-start hint (Plot Essentials and Author's Note still the
    # parent's) was dismissed. Saved only when set.
    upkeep_hint_dismissed: bool = False
    # The scene start snapshot (2026-11-30); None until its first Play turn.
    start: SceneStart | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        """planning (no story turns yet) / playing / finished (has an ending)."""
        if self.endings:
            return "finished"
        return "playing" if len(self.tree.nodes) > 1 else "planning"

    def to_dict(self, *, base: SceneContext | None = None, instructions: str = "") -> dict[str, Any]:
        """`base`: the parent's context (the scene stores a delta against it);
        `instructions`: the chronicle's AI Instructions (the start snapshot
        stores its own only when they differ)."""
        d: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "parent": dict(self.parent) if self.parent else None,
            "mode": self.mode,
        }
        if base is None:
            d["context"] = self.context.to_dict()
        else:
            d["context_delta"] = make_context_delta(base, self.context)
        tree = self.tree.to_dict()
        encode_snapshots(self.tree, tree["nodes"])  # keyframes per scene: deltas stay inside it
        d.update({
            "planning": {"tree": self.planning.to_dict(), "cursor": self.planning.cursor},
            "tree": tree,
            "cursor": self.tree.cursor,
            "endings": {k: e.to_dict() for k, e in self.endings.items()},
            "tab": self.tab,
        })
        if self.upkeep_hint_dismissed:
            d["upkeep_hint_dismissed"] = True
        if self.start is not None:
            d["start"] = self.start.to_dict(self.context, instructions)
        return with_extra(d, self.extra)


@dataclass
class Chronicle:
    title: str = "Untitled chronicle"
    instructions: str = ""  # AI Instructions, global to the chronicle
    notes: str = ""  # for the user only: never sent
    continuity_turns: int = DEFAULT_CONTINUITY_TURNS
    scenes: dict[str, Scene] = field(default_factory=dict)
    root_scene: str = ""
    current_scene: str = ""
    settings_override: dict[str, Any] = field(default_factory=dict)
    scripts: Scripts = field(default_factory=Scripts)  # section 18: one list for all scenes
    # Top-level keys this version does not know, written back unchanged (SPEC section 4.5).
    extra: dict[str, Any] = field(default_factory=dict)
    # The file's version when newer than this build reads: open read-only. Never saved.
    newer: int | None = field(default=None, compare=False)

    # ---- access ---------------------------------------------------------- #

    def scene(self, scene_id: str | None = None) -> Scene:
        sid = scene_id or self.current_scene
        try:
            return self.scenes[sid]
        except KeyError:
            raise ModelError(f"no scene {sid!r} in this chronicle") from None

    @property
    def current(self) -> Scene:
        return self.scene()

    def parent_of(self, scene: Scene) -> Scene | None:
        return self.scenes.get(scene.parent["scene"]) if scene.parent else None

    def children_of(self, scene_id: str, leaf: str | None = None) -> list[Scene]:
        """The scenes that start from `scene_id` (from its ending `leaf`, if given), in creation order."""
        return [s for s in self.scenes.values()
                if s.parent and s.parent["scene"] == scene_id and (leaf is None or s.parent["leaf"] == leaf)]

    def descendants(self, scene_id: str) -> list[str]:
        out: list[str] = []
        stack = [scene_id]
        while stack:
            sid = stack.pop()
            for child in self.children_of(sid):
                out.append(child.id)
                stack.append(child.id)
        return out

    def order(self) -> list[Scene]:
        """Scenes root first, each followed by its descendants (depth first)."""
        out: list[Scene] = []

        def visit(s: Scene) -> None:
            out.append(s)
            for c in self.children_of(s.id):
                visit(c)

        if self.root_scene in self.scenes:
            visit(self.scenes[self.root_scene])
        return out

    def depth(self, scene: Scene) -> int:
        n = 0
        while scene.parent:
            scene = self.scenes[scene.parent["scene"]]
            n += 1
        return n

    def continuity(self, scene: Scene) -> list[Any]:
        """The last `continuity_turns` turns of the parent scene, root -> the ending."""
        parent = self.parent_of(scene)
        if parent is None or self.continuity_turns <= 0:
            return []
        return parent.tree.path(scene.parent["leaf"])[-self.continuity_turns:]

    def chain(self, scene: Scene) -> list[Scene]:
        """The scenes from the root to `scene`, in order."""
        out = [scene]
        while out[0].parent:
            out.insert(0, self.scenes[out[0].parent["scene"]])
        return out

    def earlier_turns(self, scene: Scene) -> list[Any]:
        """The story before `scene`, as one list: each earlier scene of the
        chain from its root to the ending the next one started from. With the
        scene's own path after it, this is the scripts' `history` (section 18
        in chronicles: the chronicle is one continuous story)."""
        out: list[Any] = []
        chain = self.chain(scene)
        for earlier, nxt in zip(chain, chain[1:]):
            out += earlier.tree.path(nxt.parent["leaf"])
        return out

    # ---- script data (section 18 in chronicles) ------------------------- #

    def scene_base(self, scene: Scene) -> ScriptSnapshot:
        """The script data a scene starts from: the data in effect at its
        parent's ending (empty for the root scene). Do not change the result in place."""
        parent = self.parent_of(scene)
        if parent is None:
            return ScriptSnapshot()
        return self.snapshot_in(parent, scene.parent["leaf"])

    def snapshot_in(self, scene: Scene, node_id: str | None = None) -> ScriptSnapshot:
        """The script data in effect at `node_id` of the scene's story (default:
        its cursor): the scene's own snapshots, else the scene base."""
        return snapshot_at(scene.tree, node_id, base=lambda: self.scene_base(scene))

    def base_of(self, scene: Scene) -> Any:
        """`scene_base` as the `base` argument of script_state's functions."""
        return lambda: self.scene_base(scene)

    def purge_card(self, scene: Scene, card_id: str) -> None:
        """The scripts' versions of a card leave the scene: the user deleted or
        took over one of the scene's cards (section 18 in chronicles). Only
        this scene changes:
        - the scene's turns lose the card (`script_state.purge_card`);
        - if its base (the parent's ending) has the card, the scene pins its
          base without it on its tree's root (a snapshot on the root is the
          data at the scene's start; it hides the parent's data);
        - next scenes already started from this one keep the base they had:
          it is pinned on their roots when it would change."""
        before = {c.id: self.scene_base(c).copy() for c in self.children_of(scene.id)}
        root = scene.tree.nodes[scene.tree.root]
        if root.script is None and card_id in self.scene_base(scene).cards:
            root.script = self.scene_base(scene).copy()
        purge_card(scene.tree, card_id, base=self.base_of(scene))
        self._pin_children(before)

    def adopt_card(self, scene: Scene, card_id: str, at: str | None = None) -> WorldInfoEntry:
        """Take over (section 18): the card as it is at `at` (default: the
        cursor) goes into the scene's World Info, in place of the user's
        version or at the end; the scripts' versions leave this scene only
        (`purge_card`). Raises KeyError if there is no such card there."""
        snap = self.snapshot_in(scene, at)
        world_info = scene.context.world_info
        card = snap.cards.get(card_id)
        if card is None:
            if card_id in snap.cards:
                raise KeyError(f"the scripts removed the card {card_id!r} at this point")
            existing = next((e for e in world_info if e.id == card_id), None)
            if existing is None:
                raise KeyError(f"no card {card_id!r}")
            return existing
        entry = WorldInfoEntry.from_dict(card.to_dict())
        for i, e in enumerate(world_info):
            if e.id == card_id:
                world_info[i] = entry
                break
        else:
            world_info.append(entry)
        self.purge_card(scene, card_id)
        return entry

    def purge_scripts(self, script_ids: Any) -> None:
        """A script removed from the chronicle takes its state with it, in
        every scene (root down, so each scene's base is final when it is tidied)."""
        ids = set(script_ids)
        for scene in self.order():
            purge_script_states(scene.tree, ids, base=self.base_of(scene))

    def _pin_children(self, before: dict[str, ScriptSnapshot]) -> None:
        for cid, old in before.items():
            child = self.scenes[cid]
            root = child.tree.nodes[child.tree.root]
            if root.script is None and self.scene_base(child).to_dict() != old.to_dict():
                root.script = old

    def has_script_data(self) -> bool:
        return any(n.script is not None for s in self.scenes.values() for n in s.tree.nodes.values())

    def adopt_orphan_states(self) -> None:
        """As `Tale.adopt_orphan_states`, over every scene."""
        known = {s.id for s in self.scripts.items}
        for scene in self.order():
            for node in scene.tree.nodes.values():
                for sid in node.script.states if node.script is not None else ():
                    if sid not in known:
                        self.scripts.items.append(Script(id=sid, name="Script"))
                        known.add(sid)

    # ---- file format ----------------------------------------------------- #

    def to_dict(self) -> dict[str, Any]:
        scenes = {}
        for s in self.order():
            parent = self.parent_of(s)
            scenes[s.id] = s.to_dict(base=parent.context if parent else None, instructions=self.instructions)
        d = {
            "version": self.newer or OUTLINE_VERSION,  # a newer file (read-only) keeps its version
            "kind": KIND,
            "title": self.title,
            "instructions": self.instructions,
            "notes": self.notes,
            "settings": {"continuity_turns": self.continuity_turns},
            "scenes": scenes,
            "root_scene": self.root_scene,
            "current_scene": self.current_scene,
            "settings_override": dict(self.settings_override),
        }
        if self.scripts.items:  # files without scripts stay as they were
            d["scripts"] = self.scripts.to_dict()
        return with_extra(d, self.extra)

    def drop_unknown(self) -> None:
        """Duplicate of a newer chronicle: a copy in this version's format."""
        from .tale import drop_context_unknown, drop_tree_unknown

        self.newer = None
        self.extra = {}
        for scene in self.scenes.values():
            scene.extra = {}
            drop_context_unknown(scene.context)
            if scene.start is not None:
                drop_context_unknown(scene.start.context)
            drop_tree_unknown(scene.tree)
            drop_tree_unknown(scene.planning)

    @classmethod
    def from_dict(cls, d: Any, *, id_factory: IdFactory | None = None, clock: Clock | None = None) -> Chronicle:
        d = as_object(d, "a chronicle")
        if d.get("kind") != KIND:
            raise ModelError("not a chronicle file (kind != 'chronicle')")
        try:
            newer = formats.check("chronicle", d)
        except formats.FormatError as e:
            raise ModelError(str(e)) from None
        if newer is not None:
            try:
                chron = cls._read({**d, "version": OUTLINE_VERSION}, id_factory, clock)
            except (ModelError, ValueError) as e:
                raise ModelError(f"{formats.newer_short('chronicle', newer)}, and this version cannot read it: "
                                 f"{e}") from None
            chron.newer = newer
            return chron
        if d.get("version", FORMAT_VERSION) not in SUPPORTED_VERSIONS:
            raise ModelError(f"unsupported chronicle format version {d.get('version')!r}")
        return cls._read(d, id_factory, clock)

    @classmethod
    def _read(cls, d: dict[str, Any], id_factory: IdFactory | None, clock: Clock | None) -> Chronicle:
        settings = as_object(d.get("settings"), "settings", optional=True)
        turns = settings.get("continuity_turns", DEFAULT_CONTINUITY_TURNS)
        if isinstance(turns, bool) or not isinstance(turns, int) or turns < 0:
            raise ModelError("settings.continuity_turns must be a whole number >= 0")
        raw_scenes = as_object(d.get("scenes"), "scenes")
        root = as_text(d.get("root_scene"), "root_scene")
        if root not in raw_scenes:
            raise ModelError("root_scene is not one of the scenes")
        if d.get("version", FORMAT_VERSION) < OUTLINE_VERSION:
            raw_scenes = copy.deepcopy(raw_scenes)  # the caller's data stays as it was
            _migrate_raw_outlines(raw_scenes, root)
        raw_scenes = _migrate_raw_memory(raw_scenes)
        chron = cls(
            title=as_text(d.get("title"), "title"),
            instructions=as_text(d.get("instructions"), "instructions"),
            notes=as_text(d.get("notes"), "notes"),
            # settings.planning_prompt (files of 2026-11-22) is dropped: the
            # planning prompt is one app-wide setting now.
            continuity_turns=turns,
            root_scene=root,
            settings_override=dict(as_object(d.get("settings_override"), "settings_override", optional=True)),
            scripts=Scripts.from_dict(d.get("scripts")),
            extra=extra_of(d, CHRONICLE_KEYS),
        )
        # Root down: a scene's context is rebuilt from its parent's.
        pending = dict(raw_scenes)
        done: dict[str, SceneContext] = {}
        while pending:
            ready = [sid for sid, raw in pending.items() if _parent_id(raw, sid) is None or _parent_id(raw, sid) in done]
            if not ready:
                raise ModelError(f"scenes {sorted(pending)!r}: their parent scenes are missing or form a loop")
            for sid in ready:
                raw = as_object(pending.pop(sid), f"scene {sid}")
                pid = _parent_id(raw, sid)
                if (pid is None) != (sid == root):
                    raise ModelError(f"scene {sid}: only the root scene has no parent")
                scene = _scene_from_dict(raw, sid, done.get(pid) if pid else None, id_factory, clock,
                                         instructions=chron.instructions)
                _migrate_marks(scene)
                chron.scenes[sid] = scene
                done[sid] = scene.context
        for s in chron.scenes.values():
            if s.parent:
                parent = chron.scenes[s.parent["scene"]]
                if s.parent["leaf"] not in parent.tree.nodes or s.parent["leaf"] not in parent.endings:
                    raise ModelError(f"scene {s.id}: its parent ending {s.parent['leaf']!r} is not an ending of "
                                     f"scene {parent.id}")
        current = as_text(d.get("current_scene"), "current_scene")
        chron.current_scene = current if current in chron.scenes else root
        chron.adopt_orphan_states()
        return chron


# `planning_prompt`: the app-wide planning prompt an export carries (split off before reading).
CHRONICLE_KEYS = frozenset({"version", "kind", "title", "instructions", "notes", "settings", "scenes", "root_scene",
                            "current_scene", "settings_override", "scripts", "planning_prompt"})
SCENE_KEYS = frozenset({"id", "title", "parent", "mode", "context", "context_delta", "planning", "tree", "cursor",
                        "endings", "tab", "upkeep_hint_dismissed", "start"})


def _parent_id(raw: Any, sid: str) -> str | None:
    p = raw.get("parent") if isinstance(raw, dict) else None
    if p is None:
        return None
    if not isinstance(p, dict) or not isinstance(p.get("scene"), str) or not isinstance(p.get("leaf"), str):
        raise ModelError(f"scene {sid}: parent must be {{scene, leaf}} or null")
    return p["scene"]


def _tree(raw: Any, cursor: Any, where: str, id_factory: IdFactory | None, clock: Clock | None, *,
          story: bool) -> TurnTree:
    """A scene's story tree (`story`: named branches and script data allowed)
    or its planning conversation (neither)."""
    try:
        tree = TurnTree.from_dict(raw, cursor, id_factory=id_factory, clock=clock)
    except ValueError as e:
        raise ModelError(f"{where}: {e}") from None
    nodes = raw["nodes"]
    if story:
        # Each scene's snapshots are encoded on their own (a keyframe at the
        # first snapshot on a path), so a delta's base is inside this tree.
        try:
            decode_snapshots(tree, nodes)
        except ModelError as e:
            raise ModelError(f"{where}: {e}") from None
        return tree
    if tree.branches:
        raise ModelError(f"{where}: the planning conversation has no named branches")
    if any(n.script is not None or (isinstance(nodes.get(n.id), dict) and "script_delta" in nodes[n.id])
           for n in tree.nodes.values()):
        raise ModelError(f"{where}: the planning conversation has no script data")
    return tree


def _scene_from_dict(raw: dict[str, Any], sid: str, base: SceneContext | None,
                     id_factory: IdFactory | None, clock: Clock | None, *, instructions: str = "") -> Scene:
    where = f"scene {sid}"
    if as_text(raw.get("id"), f"{where}.id") != sid:
        raise ModelError(f"{where}: its id does not match its key")
    mode = raw.get("mode", "coauthor")
    if mode not in MODES:
        raise ModelError(f"{where}: mode must be one of {MODES}")
    tab = raw.get("tab", "plan")
    if tab not in TABS:
        raise ModelError(f"{where}: tab must be one of {TABS}")
    if base is None:
        if "context_delta" in raw:
            raise ModelError(f"{where}: the root scene stores its whole context")
        context = SceneContext.from_dict(raw.get("context"), f"{where}.context")
    elif "context" in raw:
        context = SceneContext.from_dict(raw["context"], f"{where}.context")
    else:
        context = apply_context_delta(base, raw.get("context_delta") or {}, f"{where}: context_delta")
    planning = as_object(raw.get("planning"), f"{where}.planning", optional=True)
    tree_raw = raw.get("tree")
    scene = Scene(
        id=sid,
        title=as_text(raw.get("title"), f"{where}.title"),
        parent=dict(raw["parent"]) if raw.get("parent") else None,
        mode=mode,
        context=context,
        planning=_tree(planning["tree"], planning.get("cursor"), f"{where}.planning", id_factory, clock, story=False)
        if planning.get("tree") else TurnTree(id_factory=id_factory, clock=clock),
        tree=_tree(tree_raw, raw.get("cursor"), f"{where}.tree", id_factory, clock, story=True)
        if tree_raw else TurnTree(id_factory=id_factory, clock=clock),
        endings={},
        tab=tab,
        upkeep_hint_dismissed=bool(raw.get("upkeep_hint_dismissed", False)),
        extra=extra_of(raw, SCENE_KEYS),
    )
    for leaf, e in as_object(raw.get("endings"), f"{where}.endings", optional=True).items():
        if leaf not in scene.tree.nodes or leaf == scene.tree.root:
            raise ModelError(f"{where}: ending {leaf!r} is not a turn of the scene")
        scene.endings[leaf] = Ending.from_dict(e, f"{where}.endings.{leaf}")
    if scene.parent is not None and "version" in scene.parent:
        v = scene.parent["version"]
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ModelError(f"{where}: parent.version must be a whole number >= 0")
    if raw.get("start") is not None:
        scene.start = SceneStart.from_dict(raw["start"], context, instructions, f"{where}.start")
    return scene


# --------------------------------------------------------------------------- #
# Context deltas
#
# Form: {"set": [{"path", "value"} | {"path", "text_ops"}], "unset": [path],
#        "order": [{"path", "keys"}]} on the context with `world_info` keyed by
# entry id (so one changed card is one small change, and the order survives
# through `order`). `text_ops`: a line delta (textdelta) of a long string.
# --------------------------------------------------------------------------- #


def _keyed(ctx: SceneContext) -> dict[str, Any]:
    d = ctx.to_dict()
    d["world_info"] = {e["id"]: e for e in d["world_info"]}
    return d


def make_context_delta(base: SceneContext, ctx: SceneContext) -> dict[str, Any]:
    b, n = _keyed(base), _keyed(ctx)
    out: dict[str, list[Any]] = {"set": [], "unset": [], "order": []}
    _diff(b, n, ["context"], None, out)
    for path in out["unset"] + [s["path"] for s in out["set"]] + [o["path"] for o in out["order"]]:
        del path[0]  # the root name was only for _diff
    for item in out["set"]:
        old = _get(b, item["path"])
        new = item["value"]
        if isinstance(old, str) and isinstance(new, str) and len(old) > TEXT_DELTA_MIN:
            ops = textdelta.make(old, new)
            if len(json.dumps(ops, ensure_ascii=False)) < len(json.dumps(new, ensure_ascii=False)):
                del item["value"]
                item["text_ops"] = ops
    return {k: v for k, v in out.items() if v}


def _get(d: dict[str, Any], path: list[str]) -> Any:
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    return d


def _checked_path(value: Any, where: str, *, allow_empty: bool = False) -> list[str]:
    path = as_list(value, f"{where}: path")
    if (not path and not allow_empty) or not all(isinstance(p, str) for p in path):
        raise ModelError(f"{where}: invalid path {path!r}")
    return list(path)


def apply_context_delta(base: SceneContext, delta: Any, where: str) -> SceneContext:
    """`base` with `delta` applied (a new context). A delta that does not fit
    its base is a ModelError naming `where`."""
    delta = as_object(delta, where)
    unknown = set(delta) - {"set", "unset", "order"}
    if unknown:
        raise ModelError(f"{where}: unknown field(s) {', '.join(sorted(unknown))}")
    d = _keyed(base)
    for p in as_list(delta.get("unset"), f"{where}: unset"):
        path = _checked_path(p, where)
        holder = _holder(d, path, where)
        if path[-1] not in holder:
            raise ModelError(f"{where}: cannot unset {path!r}: not in the context this delta is based on")
        del holder[path[-1]]
    for item in as_list(delta.get("set"), f"{where}: set"):
        item = as_object(item, f"{where}: set")
        path = _checked_path(item.get("path"), where)
        holder = _holder(d, path, where)
        if "text_ops" in item:
            old = holder.get(path[-1])
            if not isinstance(old, str):
                raise ModelError(f"{where}: text_ops for {path!r}, which is not text in the base")
            try:
                holder[path[-1]] = textdelta.apply(old, item["text_ops"])
            except ValueError as e:
                raise ModelError(f"{where}: the text delta of {path!r} does not fit its base: {e}") from None
        elif "value" in item:
            holder[path[-1]] = copy.deepcopy(item["value"])
        else:
            raise ModelError(f"{where}: set without a value")
    for item in as_list(delta.get("order"), f"{where}: order"):
        item = as_object(item, f"{where}: order")
        path = _checked_path(item.get("path"), where, allow_empty=True)
        keys = as_list(item.get("keys"), f"{where}: order.keys")
        target = _get(d, path)
        if not isinstance(target, dict) or not all(isinstance(k, str) for k in keys) or sorted(keys) != sorted(target):
            raise ModelError(f"{where}: order of {path!r} does not list the keys it has")
        reordered = {k: target[k] for k in keys}
        target.clear()
        target.update(reordered)
    wi = d.get("world_info")
    if not isinstance(wi, dict):
        raise ModelError(f"{where}: world_info is not keyed by entry id")
    for cid, entry in wi.items():
        if not isinstance(entry, dict) or entry.get("id") != cid:
            raise ModelError(f"{where}: World Info entry {cid!r} does not have its own id")
    d["world_info"] = list(wi.values())
    try:
        return SceneContext.from_dict(d, where)
    except ModelError as e:
        raise ModelError(f"{where}: {e}") from None


# --------------------------------------------------------------------------- #
# Scene operations
# --------------------------------------------------------------------------- #


def new_chronicle(title: str = "", *, id_factory: IdFactory | None = None, clock: Clock | None = None) -> Chronicle:
    """A chronicle with its root scene "Scene 1" (co-author mode, empty context, Plan tab)."""
    scene = Scene(id=(id_factory or new_id)(), title="Scene 1",
                  planning=TurnTree(id_factory=id_factory, clock=clock), tree=TurnTree(id_factory=id_factory, clock=clock))
    return Chronicle(title=title.strip() or "Untitled chronicle", scenes={scene.id: scene},
                     root_scene=scene.id, current_scene=scene.id)


def next_scene_title(chron: Chronicle) -> str:
    n = len(chron.scenes) + 1
    taken = {s.title for s in chron.scenes.values()}
    while f"Scene {n}" in taken:
        n += 1
    return f"Scene {n}"


def _check_leaf(scene: Scene, leaf_id: str) -> None:
    if leaf_id not in scene.tree.nodes or leaf_id == scene.tree.root:
        raise ModelError(f"turn {leaf_id!r} is not a turn of scene “{scene.title}”")


def end_scene(chron: Chronicle, scene_id: str, leaf_id: str, summary: str, wi_suggestions: str,
              next_title: str = "", *, wi_edits: Any = (), now: Clock = utc_now_iso,
              id_factory: IdFactory | None = None, card_now: Clock = card_time,
              summary_template: str = DEFAULT_SCENE_SUMMARY_TEMPLATE) -> Scene:
    """Record the scene's ending at `leaf_id` (with the beats' statuses there
    and the World Info edits the user checked) and create the next scene from
    it, with those edits applied to its World Info."""
    scene = chron.scene(scene_id)
    _check_leaf(scene, leaf_id)
    if leaf_id in scene.endings:
        raise ModelError("the scene already ends at this turn: use New next scene to start another scene from it")
    edits = [as_wi_edit(e) for e in wi_edits]
    scene.endings[leaf_id] = Ending(summary=summary.strip(), wi_suggestions=wi_suggestions.strip(), created=now(),
                                    wi_edits=edits, beats=ending_beats(scene, leaf_id))
    return new_next_scene(chron, scene_id, leaf_id, next_title, wi_edits=edits, id_factory=id_factory,
                          card_now=card_now, summary_template=summary_template)


def render_summary(template: str, title: str, summary: str) -> str:
    """The block an ending's summary adds to the next scene's Memory."""
    return template.replace("{title}", title).replace("{summary}", summary.strip())


def new_next_scene(chron: Chronicle, scene_id: str, leaf_id: str, title: str = "", *,
                   wi_edits: Any = (), id_factory: IdFactory | None = None, card_now: Clock = card_time,
                   summary_template: str = DEFAULT_SCENE_SUMMARY_TEMPLATE) -> Scene:
    """A child scene starting from the ending `leaf_id`: the parent's context
    as in effect at the ending (its summaries' Plot Essentials and World Info
    changes on the path included, 2026-11-30) with the ending's summary
    appended to the Story summary and `wi_edits` applied to its World Info,
    an empty outline, the parent's mode, the Plan tab. The next scene keeps
    its own copy: nothing changed later in the parent reaches it."""
    parent = chron.scene(scene_id)
    ending = parent.endings.get(leaf_id)
    if ending is None:
        raise ModelError("the scene does not end at this turn: End scene first")
    ctx = context_at(parent.context, parent.tree.path(leaf_id)).copy()
    ctx.outline = []
    if ending.summary.strip():
        rendered = render_summary(summary_template, parent.title, ending.summary)
        ctx.summary = f"{ctx.summary.rstrip()}\n\n{rendered}" if ctx.summary.strip() else rendered
    apply_wi_edits(ctx.world_info, [as_wi_edit(e) for e in wi_edits], now=card_now, id_factory=id_factory)
    origin: dict[str, Any] = {"scene": parent.id, "leaf": leaf_id}
    if ending.versions:  # which version of the ending it starts from (missing: 0)
        origin["version"] = ending.latest
    scene = Scene(
        id=(id_factory or new_id)(), title=title.strip() or next_scene_title(chron),
        parent=origin, mode=parent.mode, context=ctx,
        planning=TurnTree(id_factory=id_factory), tree=TurnTree(id_factory=id_factory), tab="plan",
    )
    chron.scenes[scene.id] = scene
    return scene


def redo_ending(chron: Chronicle, scene_id: str, leaf_id: str, summary: str, wi_suggestions: str,
                wi_edits: Any = (), next_title: str = "", *, now: Clock = utc_now_iso,
                id_factory: IdFactory | None = None, card_now: Clock = card_time,
                summary_template: str = DEFAULT_SCENE_SUMMARY_TEMPLATE) -> Scene | None:
    """Redo summary (2026-11-23; revised 2026-11-30). An ending no next scene
    has started from is replaced in place (summary, World Info edits and
    text, the beats' statuses) and None is returned. An ending with next
    scenes keeps what they started from: the current version moves to
    `versions`, the redone one becomes the latest, and a new next scene
    starts from it (returned). Next scenes already started never change."""
    scene = chron.scene(scene_id)
    ending = scene.endings.get(leaf_id)
    if ending is None:
        raise ModelError("the scene does not end at this turn")
    edits = [as_wi_edit(e) for e in wi_edits]
    started = bool(chron.children_of(scene_id, leaf_id))
    if started:
        ending.versions.append(Ending(summary=ending.summary, wi_suggestions=ending.wi_suggestions,
                                      created=ending.created, wi_edits=list(ending.wi_edits),
                                      beats=[dict(b) for b in ending.beats]))
        ending.created = now()
    ending.summary = summary.strip()
    ending.wi_suggestions = wi_suggestions.strip()
    ending.wi_edits = edits
    ending.beats = ending_beats(scene, leaf_id)
    if not started:
        return None
    return new_next_scene(chron, scene_id, leaf_id, next_title, wi_edits=edits, id_factory=id_factory,
                          card_now=card_now, summary_template=summary_template)


def take_scene_start(chron: Chronicle, scene: Scene, before: str, *, now: Clock = utc_now_iso) -> bool:
    """The scene start snapshot, taken once: just before a Play turn is stored
    under the turn `before` (the story's root for its first turn), when the
    scene has none yet. Returns whether it was taken."""
    if scene.start is not None:
        return False
    ctx = scene.context.copy()
    ctx.outline = outline_at(scene, before)
    turn = len(scene.tree.path(before)) + 1 if before != scene.tree.root else 1
    scene.start = SceneStart(context=ctx, instructions=chron.instructions, turn=turn, created=now())
    return True


def delete_scene(chron: Chronicle, scene_id: str) -> list[str]:
    """Delete a scene with its descendants (not the root). Returns the ids removed."""
    if scene_id == chron.root_scene:
        raise ModelError("the first scene cannot be deleted")
    chron.scene(scene_id)
    gone = [scene_id, *chron.descendants(scene_id)]
    for sid in gone:
        del chron.scenes[sid]
    if chron.current_scene in gone:
        chron.current_scene = chron.root_scene
    return gone


def rename_scene(chron: Chronicle, scene_id: str, title: str) -> None:
    title = (title or "").strip()
    if not title:
        raise ModelError("a scene needs a title")
    chron.scene(scene_id).title = title


def check_turn_delete(scene: Scene, node_id: str) -> None:
    """Deleting a turn removes it and everything after it: refused when an ending is among them."""
    tree = scene.tree
    stack = [node_id]
    while stack:
        nid = stack.pop()
        if nid in scene.endings:
            raise ModelError("this would delete a turn where the scene ends (the next scenes start from it): "
                             "delete those scenes first, or keep this turn")
        stack.extend(tree.nodes[nid].children if nid in tree.nodes else [])


def fixed_by(chron: Chronicle, scene: Scene, node_id: str) -> list[Scene]:
    """Fixed paths (2026-11-29): the next scenes that make the turn `node_id`
    fixed, i.e. those starting from an ending at or after it. Empty: the turn
    is not fixed (also the root, and an ending whose next scenes were all
    deleted)."""
    tree = scene.tree
    if node_id == tree.root or node_id not in tree.nodes:
        return []
    out: list[Scene] = []
    for leaf in scene.endings:
        if leaf in tree.nodes and tree.is_ancestor(node_id, leaf):
            out += chron.children_of(scene.id, leaf)
    return out


def is_fixed(chron: Chronicle, scene: Scene, node_id: str) -> bool:
    """A turn on the path from the scene's first turn to an ending with a next scene."""
    return bool(fixed_by(chron, scene, node_id))


def fixed_reason(chron: Chronicle, scene: Scene, node_id: str) -> str | None:
    """Why an action is missing on a fixed turn (None: the turn is not fixed)."""
    nxt = fixed_by(chron, scene, node_id)
    if not nxt:
        return None
    titles = ", ".join(dict.fromkeys(f"“{s.title}”" for s in nxt))
    return f"This path has next scenes: {titles} · New branch here to change it"


def branches_reaching(scene: Scene, leaf_id: str) -> list[str]:
    """The names of the scene's branches whose head is at or after the turn `leaf_id`."""
    tree = scene.tree
    return [b["name"] for b in tree.branches
            if leaf_id in tree.nodes and b["head"] in tree.nodes and tree.is_ancestor(leaf_id, b["head"])]


def content_key(chron: Chronicle) -> str:
    """For "identical by content" (import, library): the chronicle with every
    scene's whole context, without `settings_override` (the file name and the
    planning prompt are not part of it either)."""
    d = chron.to_dict()
    d.pop("settings_override", None)
    for sid, raw in d["scenes"].items():
        raw.pop("context_delta", None)
        raw["context"] = chron.scenes[sid].context.to_dict()
    return json.dumps(d, sort_keys=True, ensure_ascii=False)


def split_planning_prompt(data: Any) -> tuple[Any, str | None]:
    """An exported chronicle may carry the app-wide planning prompt it was
    used with (`planning_prompt`, 2026-11-23). Returns (the file without it,
    the prompt or None); the stored chronicle never holds it."""
    if not isinstance(data, dict) or "planning_prompt" not in data:
        return data, None
    data = dict(data)
    prompt = data.pop("planning_prompt")
    return data, prompt if isinstance(prompt, str) else None


def from_tale(tale: Any, title: str = "", *, id_factory: IdFactory | None = None) -> tuple[Chronicle, list[str]]:
    """Convert a tale into a chronicle (2026-11-23): the whole tale (every
    version of every turn, and the cursor) becomes Scene 1, in Player mode,
    on its Play tab. The tale itself is not changed. Named branches (with
    their settings and the active one), the scripts (package references
    included) and every turn's script data are kept (2026-11-23); the
    snapshots are whole in memory and re-encoded per scene on saving. The
    warnings name anything that does not carry over (nothing, for now)."""
    warnings: list[str] = []
    tree = tale.tree.to_dict()  # nodes carry whole snapshots (`script`), branches their settings
    ctx = tale.context
    scene = Scene(
        id=(id_factory or new_id)(), title="Scene 1", mode="player",
        context=SceneContext(plot_essentials=ctx.plot_essentials, summary=ctx.summary,
                             authors_note=AuthorsNote.from_dict(ctx.authors_note.to_dict()),
                             world_info=[WorldInfoEntry.from_dict(e.to_dict()) for e in ctx.world_info],
                             pov=ctx.pov.copy()),
        planning=TurnTree(id_factory=id_factory),
        tree=TurnTree.from_dict(copy.deepcopy(tree), tale.tree.cursor, id_factory=id_factory),
        tab="play",
    )
    chron = Chronicle(
        title=(title or "").strip() or tale.title or "Untitled chronicle", instructions=ctx.instructions,
        notes=ctx.notes, scenes={scene.id: scene}, root_scene=scene.id, current_scene=scene.id,
        settings_override=copy.deepcopy(dict(tale.settings_override)),
        scripts=Scripts.from_dict(copy.deepcopy(tale.scripts.to_dict())),
    )
    chron.adopt_orphan_states()
    return chron, warnings


# --------------------------------------------------------------------------- #
# World Info edits (End scene, 2026-11-23)
# --------------------------------------------------------------------------- #


def as_wi_edit(e: Any) -> WIEdit:
    return e if isinstance(e, WIEdit) else WIEdit.from_dict(e)


def apply_wi_edits(world_info: list[WorldInfoEntry], edits: list[WIEdit], *, now: Clock = card_time,
                   id_factory: IdFactory | None = None) -> None:
    """Apply End scene's edits to a World Info list in place: `new` appends a
    card; `changed` gives the card `card_id` the edit's title, keys and entry
    (a new card if it is not there); `remove` disables it. An edit's
    `always_on` (when set) pins or unpins the card."""
    by_id = {e.id: e for e in world_info}
    stamp = now()
    for edit in edits:
        card = by_id.get(edit.card_id) if edit.card_id else None
        if edit.kind == "remove":
            if card is not None:
                card.enabled = False
                card.updated_at = stamp
            continue
        if card is None:
            card = WorldInfoEntry(id=(id_factory or new_id)(), title=edit.title.strip(), keys=_clean_keys(edit.keys),
                                  content=edit.content.strip(), always_on=bool(edit.always_on), updated_at=stamp)
            world_info.append(card)
            by_id[card.id] = card
            continue
        card.title = edit.title.strip() or card.title
        card.keys = _clean_keys(edit.keys)
        card.content = edit.content.strip()
        if edit.always_on is not None:
            card.always_on = edit.always_on
        card.updated_at = stamp


def _clean_keys(keys: list[str]) -> list[str]:
    return [k.strip() for k in keys if k.strip()]


# --------------------------------------------------------------------------- #
# The outline as a beat list (2026-11-26): the user's own list of beats, each
# {"text", "status"}. The scene's `context.outline` is the list at the
# scene's start; a story turn where the user changed it stores the whole list
# (`meta.beats`), so the list follows Undo, Retry and branches.
# --------------------------------------------------------------------------- #

_BEAT_MARKER = re.compile(r"^(\s*)(?:\d+[.)]|[-*])\s+(.*)$")
_BOLD_TITLE = re.compile(r"^\*\*(.+?)\*\*")


@dataclass(frozen=True)
class Beat:
    n: int  # its position, from 1
    title: str  # the bold title it starts with, else its first line
    text: str  # its lines, the marker removed from the first
    line: int  # the index of its first line in the text


def parse_beats(text: str) -> list[Beat] | None:
    """The list items of a text (a Plan reply copied → Outline, an outline of
    an older file): each line starting with `1.` / `1)` / `-` / `*` (after
    whitespace) at the outermost list level begins a beat; the lines after
    it, up to the next, belong to it (deeper list items too). None: no list."""
    lines = text.splitlines()
    found = []
    for i, line in enumerate(lines):
        m = _BEAT_MARKER.match(line)
        if m:
            found.append((i, len(m.group(1).expandtabs(4)), m.group(2)))
    if not found:
        return None
    top = min(indent for _, indent, _ in found)
    starts = [(i, first) for i, indent, first in found if indent == top]
    beats = []
    for k, (i, first) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(lines)
        body = "\n".join([first, *lines[i + 1 : end]]).strip()
        beats.append(Beat(n=k + 1, title=beat_title(body), text=body, line=i))
    return beats


def beat_title(text: str) -> str:
    """A beat's title for lists: its leading **bold** part, else its first line."""
    first = text.strip().split("\n", 1)[0].strip()
    bold = _BOLD_TITLE.match(first)
    return bold.group(1).strip() if bold else first


def beats_from_text(text: str) -> list[dict[str, str]]:
    """A text as a beat list (all pending): its list items, or without a list
    its paragraphs (blank-line separated)."""
    parsed = parse_beats(text)
    if parsed is not None:
        return [{"text": b.text, "status": "pending"} for b in parsed]
    return [{"text": p.strip(), "status": "pending"} for p in re.split(r"\n\s*\n", text) if p.strip()]


def as_beats(value: Any, where: str = "outline") -> list[dict[str, str]]:
    """A beat list checked (a copy). Text (an outline of a file before
    2026-11-26) is turned into one with `beats_from_text`."""
    if isinstance(value, str):
        return beats_from_text(value)
    out = []
    for i, b in enumerate(as_list(value, where)):
        b = as_object(b, f"{where}[{i}]")
        status = b.get("status", "pending")
        if status not in BEAT_STATUSES:
            raise ModelError(f"{where}[{i}]: status must be one of {BEAT_STATUSES}")
        out.append({"text": as_text(b.get("text"), f"{where}[{i}].text"), "status": status})
    return out


def outline_at(scene: Scene, node_id: str | None = None) -> list[dict[str, str]]:
    """The beat list in effect at a turn of the scene's story (default: its
    cursor): the last list stored on the path up to it, else the scene's
    starting list. A copy."""
    tree = scene.tree
    nid: str | None = tree.cursor if node_id is None else node_id
    while nid is not None:
        node = tree.nodes[nid]
        if isinstance(node.meta.beats, list):
            return copy.deepcopy(node.meta.beats)
        nid = node.parent
    return copy.deepcopy(scene.context.outline)


def outline_turn(scene: Scene, node_id: str | None = None) -> str | None:
    """Where a change of the list goes: the turn `node_id` (default: the
    cursor), or None (the scene's starting list) while the story has no turns."""
    nid = scene.tree.cursor if node_id is None else node_id
    return None if nid == scene.tree.root else nid


def set_outline(scene: Scene, beats: Any, node_id: str | None = None) -> None:
    """The user's beat list from a turn on (default: the cursor; the scene's
    starting list while the story has no turns). A list equal to the one the
    turn already inherits is not stored."""
    beats = as_beats(beats)
    nid = outline_turn(scene, node_id)
    if nid is None:
        scene.context.outline = beats
        return
    _check_leaf(scene, nid)
    node = scene.tree.nodes[nid]
    node.meta.beats = None if beats == outline_at(scene, node.parent) else beats


def mark_beat(scene: Scene, node_id: str | None, n: int, status: str) -> None:
    """Set beat `n`'s status (from 1) at a turn (default: the cursor)."""
    if status not in BEAT_STATUSES:
        raise ModelError(f"a beat's status is one of {BEAT_STATUSES}")
    beats = outline_at(scene, outline_turn(scene, node_id))
    _check_beat(beats, n)
    beats[n - 1]["status"] = status
    set_outline(scene, beats, node_id)


def mark_done_up_to(scene: Scene, node_id: str | None, n: int) -> None:
    """Done up to here: beat `n` is done; every earlier beat that is not done
    is skipped (the story continues from this beat)."""
    beats = outline_at(scene, outline_turn(scene, node_id))
    _check_beat(beats, n)
    for b in beats[: n - 1]:
        if b["status"] != "done":
            b["status"] = "skipped"
    beats[n - 1]["status"] = "done"
    set_outline(scene, beats, node_id)


def _check_beat(beats: list[dict[str, str]], n: Any) -> None:
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= len(beats):
        raise ModelError(f"the outline has no beat {n!r}")


def ending_beats(scene: Scene, leaf_id: str) -> list[dict[str, str]]:
    return outline_at(scene, leaf_id)


def render_outline(beats: list[dict[str, str]], marks: dict[str, str] | None = None) -> str:
    """The beat list as numbered text, as the model reads it. With `marks`:
    each beat's mark at the end of its first line (`marks["done"]`,
    `marks["skipped"]`, `marks["next"]` on the first pending beat; other
    pending beats have none)."""
    out = []
    next_given = False
    for i, b in enumerate(beats, start=1):
        text = b["text"].strip() or "(empty)"
        first, _, rest = text.partition("\n")
        mark = ""
        if marks is not None:
            if b["status"] == "pending":
                if not next_given:
                    next_given, mark = True, marks.get("next", "")
            else:
                mark = marks.get(b["status"], "")
        line = f"{i}. {first}" + (f" {mark}" if mark else "")
        out.append(line + (f"\n{rest}" if rest else ""))
    return "\n".join(out)


def _migrate_marks(scene: Scene) -> None:
    """Files of 2026-11-25: a turn's `meta.beats` held marks by beat number
    ({"2": "done"}) on the outline text; now it is the whole list. Root down,
    so each turn's parent is already converted."""
    tree = scene.tree
    stack = [tree.root]
    while stack:
        nid = stack.pop()
        node = tree.nodes[nid]
        if isinstance(node.meta.beats, dict):
            inherited = outline_at(scene, node.parent)
            beats = copy.deepcopy(inherited)
            for k, status in node.meta.beats.items():
                if 1 <= int(k) <= len(beats):
                    beats[int(k) - 1]["status"] = status
            node.meta.beats = None if beats == inherited else beats
        stack.extend(node.children)


def _migrate_raw_outlines(raw_scenes: dict[str, Any], root: str) -> None:
    """Files before version 3: each scene's outline was text, stored whole in
    the root scene's context and as a value or a line delta in the others'
    `context_delta`. Root down, the text of each scene is worked out and its
    stored outline replaced by the beat list (in place, on the raw file)."""
    texts: dict[str, str] = {}
    order = [root]
    children: dict[str, list[str]] = {}
    for sid, raw in raw_scenes.items():
        if sid != root:
            pid = _parent_id(raw, sid)
            children.setdefault(pid, []).append(sid)
    i = 0
    while i < len(order):
        order += children.get(order[i], [])
        i += 1
    for sid in order:
        raw = raw_scenes[sid]
        if not isinstance(raw, dict):
            continue
        pid = _parent_id(raw, sid)
        if isinstance(raw.get("context"), dict) or pid is None:
            ctx = raw.get("context") if isinstance(raw.get("context"), dict) else {}
            text = ctx.get("outline", "")
            texts[sid] = text if isinstance(text, str) else ""
            if isinstance(text, str):
                ctx["outline"] = beats_from_text(text)
            continue
        text = texts.get(pid, "")
        delta = raw.get("context_delta")
        for item in (delta.get("set") or []) if isinstance(delta, dict) else []:
            if not isinstance(item, dict) or item.get("path") != ["outline"]:
                continue
            if "text_ops" in item:
                try:
                    text = textdelta.apply(text, item.pop("text_ops"))
                except ValueError as e:
                    raise ModelError(f"scene {sid}: context_delta: the text delta of the outline does not fit: {e}") \
                        from None
            elif isinstance(item.get("value"), str):
                text = item["value"]
            item["value"] = beats_from_text(text)
        texts[sid] = text


def _migrate_raw_memory(raw_scenes: dict[str, Any]) -> dict[str, Any]:
    """Files before 2026-11-27 call the opening Story summary `memory`: in a
    scene's `context`, and as the first key of `context_delta` paths. Renamed
    on a copy (the caller's data stays as it was); no version change. Data of
    the wrong type is left as it is, for the loader to report."""
    def items(value: Any) -> list[Any]:
        return value if isinstance(value, list) else []

    def has_memory(raw: Any) -> bool:
        if not isinstance(raw, dict):
            return False
        if isinstance(raw.get("context"), dict) and "memory" in raw["context"]:
            return True
        delta = raw.get("context_delta")
        if not isinstance(delta, dict):
            return False
        paths = items(delta.get("unset")) + [
            (i.get("path") if isinstance(i, dict) else None) for k in ("set", "order") for i in items(delta.get(k))]
        return any(isinstance(p, list) and p[:1] == ["memory"] for p in paths)

    if not any(has_memory(r) for r in raw_scenes.values()):
        return raw_scenes
    out = copy.deepcopy(raw_scenes)
    for raw in out.values():
        if not has_memory(raw):
            continue
        ctx = raw.get("context")
        if isinstance(ctx, dict) and "memory" in ctx:
            value = ctx.pop("memory")
            ctx.setdefault("summary", value)
        delta = raw.get("context_delta")
        if isinstance(delta, dict):
            for p in items(delta.get("unset")):
                if isinstance(p, list) and p[:1] == ["memory"]:
                    p[0] = "summary"
            for k in ("set", "order"):
                for i in items(delta.get(k)):
                    p = i.get("path") if isinstance(i, dict) else None
                    if isinstance(p, list) and p[:1] == ["memory"]:
                        p[0] = "summary"
    return out


def upkeep_hint(chron: Chronicle, scene: Scene) -> bool:
    """The scene-start hint: a next scene not played yet whose Plot
    Essentials and Author's Note are still its parent's at the ending it
    starts from (not dismissed)."""
    parent = chron.parent_of(scene)
    if parent is None or scene.upkeep_hint_dismissed or len(scene.tree.nodes) > 1:
        return False
    leaf = scene.parent["leaf"]
    at_end = context_at(parent.context, parent.tree.path(leaf)) if leaf in parent.tree.nodes else parent.context
    return (scene.context.plot_essentials == at_end.plot_essentials
            and scene.context.authors_note.text == parent.context.authors_note.text)


def ending_number(chron: Chronicle, scene: Scene) -> int | None:
    """The turn number (T n) of the ending a scene starts from, on its parent's path."""
    parent = chron.parent_of(scene)
    if parent is None:
        return None
    return len(parent.tree.path(scene.parent["leaf"]))


__all__ = [
    "Chronicle", "Scene", "SceneContext", "Ending", "WIEdit", "Beat", "new_chronicle", "end_scene", "new_next_scene",
    "redo_ending", "take_scene_start", "SceneStart", "render_summary", "apply_wi_edits", "as_wi_edit", "parse_beats", "beat_title", "beats_from_text",
    "as_beats", "outline_at", "outline_turn", "set_outline", "ending_beats", "render_outline", "mark_beat",
    "mark_done_up_to", "upkeep_hint", "WI_EDIT_KINDS",
    "delete_scene", "rename_scene", "check_turn_delete", "fixed_by", "is_fixed", "fixed_reason", "branches_reaching", "make_context_delta", "apply_context_delta",
    "next_scene_title", "ending_number", "content_key", "split_planning_prompt", "from_tale", "MODES", "TABS", "KIND", "DEFAULT_PLANNING_PROMPT",
    "DEFAULT_SCENE_SUMMARY_TEMPLATE", "DEFAULT_CONTINUITY_TURNS",
]
