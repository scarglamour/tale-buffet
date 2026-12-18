"""Data model: turn nodes, context fields and the tale container.

Serialization follows the tale file format in CLAUDE.md section 4.
Everything here is plain dataclasses + dicts; file I/O lives elsewhere.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from .formats import extra_of, with_extra
from .pov import Pov

FORMAT_VERSION = 1

# Roles a story turn may have. Roles are data and never change on edit.
ROLES = ("user", "assistant")
# The tree has one sentinel root node. It holds no text, is never shown and is
# never sent to the model; it exists so the first turns of a story can have
# siblings (e.g. retrying the opening reply).
ROOT_ROLE = "root"

ORIGINS = ("input", "generation", "generate_more", "retry", "guided_retry", "edit")

IdFactory = Callable[[], str]
Clock = Callable[[], str]


def new_id() -> str:
    return str(uuid.uuid4())


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def card_time() -> str:
    """A World Info entry's update time, as JavaScript's `toISOString()` and AI
    Dungeon write it ("2026-11-18T02:22:33.634Z"): scripts compare these
    stamps, so the user's edits and the scripts' must use one format."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ModelError(ValueError):
    """Raised when data does not match the tale format."""


# Checked readers for data that comes from files and from the browser: a wrong
# type is reported by name instead of failing later, somewhere in the prompt builder.


def as_object(value: Any, what: str, *, optional: bool = False) -> dict[str, Any]:
    if value is None and optional:
        return {}
    if not isinstance(value, dict):
        raise ModelError(f"{what} must be an object")
    return value


def as_list(value: Any, what: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ModelError(f"{what} must be a list")
    return value


def as_text(value: Any, what: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ModelError(f"{what} must be text")
    return value


def as_optional_text(value: Any, what: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ModelError(f"{what} must be text or null")
    return value


def as_view_settings(value: Any, what: str) -> dict[str, Any]:
    """A saved top bar settings object (a named branch's `settings`; the keys
    of `settings_override`, section 4.1). Null values mean "the default"."""
    d = as_object(value, what)
    for key in ("preset", "connection", "model", "effort"):
        as_optional_text(d.get(key), f"{what}.{key}")
    if d.get("mode") not in (None, "chat", "text"):
        raise ModelError(f"{what}.mode must be chat, text or null")
    for key in ("context_size", "max_output"):
        v = d.get(key)
        if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v <= 0):
            raise ModelError(f"{what}.{key} must be a positive whole number")
    if d.get("thinking") is not None and not isinstance(d["thinking"], bool):
        raise ModelError(f"{what}.thinking must be true, false or null")
    return dict(d)


# --------------------------------------------------------------------------- #
# Turn nodes
# --------------------------------------------------------------------------- #


@dataclass
class NodeMeta:
    created: str
    origin: str | None  # None only for the root sentinel
    model: str | None = None
    preset: str | None = None
    guided_retry_critique: str | None = None
    edited: bool = False
    # Why the generation of this turn stopped: "stop", "length" (max output),
    # "aborted" / "error" (a partial the user kept). None for user turns and
    # older files. "length" / "aborted" / "error" make the turn resumable.
    finish_reason: str | None = None
    # A player turn whose text the input script changed: what the player typed
    # (section 18). Saved only when set.
    script_input: str | None = None
    # Guided Retry (section 11): the knowledge notes sent with the critique,
    # and the reply that was revised (a sibling). Saved only when set.
    guided_retry_notes: str | None = None
    guided_retry_of: str | None = None
    # The direction sent for this reply (section 5): one-off guidance, never a
    # turn and never in later prompts. Saved only when set.
    direction: str | None = None
    # Chronicle scenes (section 20): the beat list from this turn on, where the
    # user changed it ([{"text", "status"}], 2026-11-26). Saved only when set.
    # Files of 2026-11-25 hold marks by beat number ({"2": "done"}) instead;
    # chronicle.py converts them on loading.
    beats: list[dict[str, str]] | dict[str, str] | None = None
    # The Story summary of the turns up to this one (2026-11-27, story_summary.py):
    # {"text", "first": node id, "wi_edits": [...], "created", "layer", "plot_essentials"?}.
    # Saved only when set.
    summary: dict[str, Any] | None = None
    # What the output scripts did to this reply (section 18, 2026-12-18):
    # {"removed": chars, "added": chars} against the model's text. Saved only when set.
    script_output: dict[str, int] | None = None
    # Keys this version does not know (a newer Tale Buffet's), written back
    # unchanged (SPEC section 4.5). The same in Node, Context, WorldInfoEntry.
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "created": self.created,
            "model": self.model,
            "preset": self.preset,
            "origin": self.origin,
            "guided_retry_critique": self.guided_retry_critique,
            "edited": self.edited,
            "finish_reason": self.finish_reason,
        }
        if self.script_input is not None:
            d["script_input"] = self.script_input
        if self.guided_retry_notes is not None:
            d["guided_retry_notes"] = self.guided_retry_notes
        if self.guided_retry_of is not None:
            d["guided_retry_of"] = self.guided_retry_of
        if self.direction is not None:
            d["direction"] = self.direction
        if self.beats is not None:
            d["beats"] = [dict(b) for b in self.beats] if isinstance(self.beats, list) else dict(self.beats)
        if self.summary is not None:
            d["summary"] = copy.deepcopy(self.summary)
        if self.script_output is not None:
            d["script_output"] = dict(self.script_output)
        return with_extra(d, self.extra)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> NodeMeta:
        d = as_object(d, "node meta", optional=True)
        origin = d.get("origin")
        if origin is not None and (not isinstance(origin, str) or origin not in ORIGINS):
            raise ModelError(f"unknown origin {origin!r}")
        return cls(
            created=as_text(d.get("created"), "meta.created"),
            origin=origin,
            model=as_optional_text(d.get("model"), "meta.model"),
            preset=as_optional_text(d.get("preset"), "meta.preset"),
            guided_retry_critique=as_optional_text(d.get("guided_retry_critique"), "meta.guided_retry_critique"),
            edited=bool(d.get("edited", False)),
            finish_reason=as_optional_text(d.get("finish_reason"), "meta.finish_reason"),
            script_input=as_optional_text(d.get("script_input"), "meta.script_input"),
            guided_retry_notes=as_optional_text(d.get("guided_retry_notes"), "meta.guided_retry_notes"),
            guided_retry_of=as_optional_text(d.get("guided_retry_of"), "meta.guided_retry_of"),
            # The 2026-11-21 direction document's `direction_version` (development
            # builds only) is dropped: it is simply not read.
            direction=as_optional_text(d.get("direction"), "meta.direction"),
            beats=_beat_marks(d.get("beats")),
            summary=_summary_meta(d.get("summary")),
            script_output=_script_output_meta(d.get("script_output")),
            extra=extra_of(d, META_KEYS),
        )


# The node meta keys this version reads. `direction_version` (development
# builds of 2026-11-21) is known so that it stays dropped.
META_KEYS = frozenset({
    "created", "origin", "model", "preset", "guided_retry_critique", "edited", "finish_reason", "script_input",
    "guided_retry_notes", "guided_retry_of", "direction", "direction_version", "beats", "summary",
    "script_output",
})


def _script_output_meta(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    d = as_object(value, "meta.script_output")
    out = {}
    for key in ("removed", "added"):
        v = d.get(key, 0)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ModelError(f"meta.script_output.{key} must be a whole number >= 0")
        out[key] = v
    return out


BEAT_STATUSES = ("pending", "done", "skipped")


def _summary_meta(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    d = as_object(value, "meta.summary")
    edits = []
    for i, e in enumerate(as_list(d.get("wi_edits"), "meta.summary.wi_edits")):
        e = as_object(e, f"meta.summary.wi_edits[{i}]")
        edits.append({**e, "title": as_text(e.get("title"), f"meta.summary.wi_edits[{i}].title"),
                      "content": as_text(e.get("content"), f"meta.summary.wi_edits[{i}].content")})
    out = {"text": as_text(d.get("text"), "meta.summary.text"), "first": as_text(d.get("first"), "meta.summary.first"),
           "wi_edits": edits, "created": as_text(d.get("created"), "meta.summary.created")}
    # The changes are in the summary layer (2026-11-30, story_summary.py): true;
    # false: they stayed in the global fields; missing: not migrated yet.
    if "layer" in d:
        if not isinstance(d["layer"], bool):
            raise ModelError("meta.summary.layer must be true or false")
        out["layer"] = d["layer"]
    pe = d.get("plot_essentials")
    if pe is not None:
        pe = as_object(pe, "meta.summary.plot_essentials")
        out["plot_essentials"] = {"before": as_text(pe.get("before"), "meta.summary.plot_essentials.before"),
                                  "after": as_text(pe.get("after"), "meta.summary.plot_essentials.after")}
    return out


def _beat_marks(value: Any) -> list[dict[str, str]] | dict[str, str] | None:
    if value is None:
        return None
    if isinstance(value, list):
        out = []
        for i, b in enumerate(value):
            b = as_object(b, f"meta.beats[{i}]")
            if b.get("status", "pending") not in BEAT_STATUSES:
                raise ModelError(f"meta.beats[{i}]: status must be one of {BEAT_STATUSES}")
            out.append({"text": as_text(b.get("text"), f"meta.beats[{i}].text"), "status": b.get("status", "pending")})
        return out
    marks = as_object(value, "meta.beats")
    for k, v in marks.items():
        if not k.isdigit() or int(k) < 1 or v not in BEAT_STATUSES:
            raise ModelError(f"meta.beats: {k!r}: {v!r} is not a beat number with one of {BEAT_STATUSES}")
    return dict(marks) or None


@dataclass
class Node:
    id: str
    parent: str | None
    role: str
    content: str
    meta: NodeMeta
    children: list[str] = field(default_factory=list)
    reasoning: str | None = None
    # The child Redo moves to: the most recently used child. Not in the spec's
    # node schema, but needed for "Redo -> most recently used child".
    active_child: str | None = None
    # The script data after this turn's hooks ran (CLAUDE.md section 18), or
    # None when it is the same as the parent's. Saved only when set.
    script: ScriptSnapshot | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def is_root(self) -> bool:
        return self.role == ROOT_ROLE

    def to_dict(self) -> dict[str, Any]:
        d = {
            "id": self.id,
            "parent": self.parent,
            "children": list(self.children),
            "role": self.role,
            "content": self.content,
            "reasoning": self.reasoning,
            "active_child": self.active_child,
            "meta": self.meta.to_dict(),
        }
        if self.script is not None:
            d["script"] = self.script.to_dict()
        return with_extra(d, self.extra)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Node:
        d = as_object(d, "a node")
        try:
            node_id = d["id"]
            role = d["role"]
        except KeyError as e:
            raise ModelError(f"node missing field {e}") from None
        if not isinstance(node_id, str) or not node_id:
            raise ModelError(f"node id {node_id!r} must be text")
        if not isinstance(role, str) or (role not in ROLES and role != ROOT_ROLE):
            raise ModelError(f"node {node_id}: unknown role {role!r}")
        where = f"node {node_id}"
        children = as_list(d.get("children"), f"{where}: children")
        if not all(isinstance(c, str) for c in children):
            raise ModelError(f"{where}: children must be node ids")
        return cls(
            id=node_id,
            parent=as_optional_text(d.get("parent"), f"{where}: parent"),
            role=role,
            content=as_text(d.get("content"), f"{where}: content"),
            meta=NodeMeta.from_dict(d.get("meta")),
            children=list(children),
            reasoning=as_optional_text(d.get("reasoning"), f"{where}: reasoning"),
            active_child=as_optional_text(d.get("active_child"), f"{where}: active_child"),
            script=None if d.get("script") is None else ScriptSnapshot.from_dict(d["script"], where),
            extra=extra_of(d, NODE_KEYS),
        )


# `script_delta`: a snapshot stored as a delta (script_state.decode_snapshots).
NODE_KEYS = frozenset({"id", "parent", "children", "role", "content", "reasoning", "active_child", "meta", "script",
                       "script_delta"})


# --------------------------------------------------------------------------- #
# Context fields
# --------------------------------------------------------------------------- #


@dataclass
class AuthorsNote:
    text: str = ""
    depth: int = 1
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "depth": self.depth, "enabled": self.enabled}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> AuthorsNote:
        d = as_object(d, "authors_note", optional=True)
        try:
            depth = 1 if d.get("depth") is None else int(d["depth"])
        except (TypeError, ValueError):
            raise ModelError("authors_note.depth must be a whole number") from None
        if depth < 0:
            raise ModelError("authors_note.depth must be >= 0")
        return cls(text=as_text(d.get("text"), "authors_note.text"), depth=depth, enabled=bool(d.get("enabled", True)))


@dataclass
class WorldInfoEntry:
    id: str = field(default_factory=new_id)
    title: str = ""
    keys: list[str] = field(default_factory=list)
    content: str = ""
    always_on: bool = False
    enabled: bool = True
    notes: str = ""  # for the user only: never sent to the model
    # Scripts (section 18): the card's type, as on AI Dungeon (scripts find their
    # settings cards by it), and when it last changed (ISO time; Auto-Cards uses
    # it to notice the player's edits). Saved only when set; never sent.
    type: str = ""
    updated_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "id": self.id,
            "title": self.title,
            "keys": list(self.keys),
            "content": self.content,
            "always_on": self.always_on,
            "enabled": self.enabled,
            "notes": self.notes,
        }
        if self.type:
            d["type"] = self.type
        if self.updated_at:
            d["updated_at"] = self.updated_at
        return with_extra(d, self.extra)

    def same_card(self, other: WorldInfoEntry) -> bool:
        """Equal apart from the update time."""
        return {**self.to_dict(), "updated_at": ""} == {**other.to_dict(), "updated_at": ""}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WorldInfoEntry:
        d = as_object(d, "a World Info entry")
        return cls(
            id=as_text(d.get("id"), "World Info entry id") or new_id(),
            title=as_text(d.get("title"), "World Info title"),
            keys=[str(k) for k in as_list(d.get("keys"), "World Info keys")],
            content=as_text(d.get("content"), "World Info content"),
            always_on=bool(d.get("always_on", False)),
            enabled=bool(d.get("enabled", True)),
            notes=as_text(d.get("notes"), "World Info notes"),
            type=as_text(d.get("type"), "World Info type"),
            updated_at=as_text(d.get("updated_at"), "World Info updated_at"),
            extra=extra_of(d, CARD_KEYS),
        )


CARD_KEYS = frozenset({"id", "title", "keys", "content", "always_on", "enabled", "notes", "type", "updated_at"})


@dataclass
class Context:
    instructions: str = ""
    plot_essentials: str = ""
    # The opening Story summary (2026-11-27, replacing Memory): the user's own
    # text; the summaries of older turns on the path follow it in the prompt.
    # Files before then call it `memory`.
    summary: str = ""
    authors_note: AuthorsNote = field(default_factory=AuthorsNote)
    world_info: list[WorldInfoEntry] = field(default_factory=list)
    notes: str = ""  # tale notes for the user only: never sent to the model
    # Point of view and protagonist (2026-11-30, section 5.1): saved only when
    # not the default (`fields`, no protagonist).
    pov: Pov = field(default_factory=Pov)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {
            "instructions": self.instructions,
            "plot_essentials": self.plot_essentials,
            "summary": self.summary,
            "authors_note": self.authors_note.to_dict(),
            "world_info": [e.to_dict() for e in self.world_info],
            "notes": self.notes,
        }
        if not self.pov.is_default():
            d["pov"] = self.pov.to_dict()
        return with_extra(d, self.extra)

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Context:
        d = as_object(d, "context", optional=True)
        return cls(
            instructions=as_text(d.get("instructions"), "instructions"),
            plot_essentials=as_text(d.get("plot_essentials"), "plot_essentials"),
            summary=as_text(d["summary"], "summary") if "summary" in d else as_text(d.get("memory"), "memory"),
            authors_note=AuthorsNote.from_dict(d.get("authors_note")),
            world_info=[WorldInfoEntry.from_dict(e) for e in as_list(d.get("world_info"), "world_info")],
            notes=as_text(d.get("notes"), "notes"),
            pov=Pov.from_dict(d.get("pov")),
            extra=extra_of(d, CONTEXT_KEYS),
        )


# `direction`: the 2026-11-21 direction document's field (development builds), known so that it stays dropped.
CONTEXT_KEYS = frozenset({"instructions", "plot_essentials", "summary", "memory", "authors_note", "world_info", "notes",
                          "pov", "direction"})


# --------------------------------------------------------------------------- #
# Scripts (CLAUDE.md section 18)
# --------------------------------------------------------------------------- #

HOOKS = ("library", "input", "context", "output")

# The id given to the one script of a tale saved before several scripts
# were possible (2026-11-18): its code and its per-turn state both get it.
LEGACY_SCRIPT_ID = "script-1"


PACKAGE_SOURCE_TYPES = ("git", "local", "snapshot")


@dataclass
class PackageRef:
    """Which script package, at which exact commit, a script runs (section 18,
    docs/plans/2026-11-20-script-packages.md). `sha256` is the hash of the
    package's hook code, checked when the code is loaded. `source` says where
    the package came from (`{type, url}` or `{type: "local", path}`), so a
    machine without it knows where to get it."""

    id: str
    commit: str
    sha256: str
    source: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "commit": self.commit, "sha256": self.sha256, "source": dict(self.source)}

    @classmethod
    def from_dict(cls, d: Any, where: str = "package") -> PackageRef:
        d = as_object(d, where)
        values = {k: as_text(d.get(k), f"{where}.{k}") for k in ("id", "commit", "sha256")}
        if not all(values.values()):
            raise ModelError(f"{where}: id, commit and sha256 are required")
        source = dict(as_object(d.get("source"), f"{where}.source", optional=True))
        if source.get("type") not in PACKAGE_SOURCE_TYPES:
            raise ModelError(f"{where}.source: unknown type {source.get('type')!r}")
        return cls(source=source, **values)

    def same(self, other: PackageRef | None) -> bool:
        return other is not None and (self.id, self.commit, self.sha256) == (other.id, other.commit, other.sha256)


@dataclass
class Script:
    """One script: a name, an on/off switch, and its code. `library` is the
    script's own shared code, put before each of its hooks.

    With a `package`, the code comes from that package (loaded by
    `packages.PackageStore.attach`) and the file holds only the reference;
    `missing` then says why the code could not be loaded (never saved).
    Without one, the code is written into the file (a tale that has
    not gone through a package store yet)."""

    id: str = field(default_factory=new_id)
    name: str = ""
    enabled: bool = True
    library: str = ""
    input: str = ""
    context: str = ""
    output: str = ""
    package: PackageRef | None = None
    missing: str | None = field(default=None, compare=False)

    def is_empty(self) -> bool:
        return not any(getattr(self, h).strip() for h in HOOKS)

    def has(self, hook: str) -> bool:
        return bool(getattr(self, hook).strip())

    def code(self) -> dict[str, str]:
        return {h: getattr(self, h) for h in HOOKS}

    def set_code(self, code: dict[str, str]) -> None:
        for h in HOOKS:
            setattr(self, h, code.get(h, ""))

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"id": self.id, "name": self.name, "enabled": self.enabled}
        if self.package is not None:
            d["package"] = self.package.to_dict()
        else:
            d.update(self.code())
        return d

    @classmethod
    def from_dict(cls, d: Any, where: str = "script") -> Script:
        d = as_object(d, where)
        unknown = sorted(set(d) - {"id", "name", "enabled", "package", *HOOKS})
        if unknown:
            raise ModelError(f"{where}: unknown field(s) {', '.join(unknown)}")
        package = None
        if d.get("package") is not None:
            package = PackageRef.from_dict(d["package"], f"{where}.package")
            if any(as_text(d.get(h), f"{where}.{h}") for h in HOOKS):
                raise ModelError(f"{where}: has both a package and its own code")
        return cls(
            id=as_text(d.get("id"), f"{where}.id") or new_id(),
            name=as_text(d.get("name"), f"{where}.name"),
            enabled=bool(d.get("enabled", True)),
            package=package,
            **{h: as_text(d.get(h), f"{where}.{h}") for h in HOOKS},
        )


@dataclass
class Scripts:
    """The tale's scripts, in the order they run (each hook runs script
    by script, each on the previous one's result). `enabled` switches them all."""

    enabled: bool = True
    items: list[Script] = field(default_factory=list)

    def is_empty(self) -> bool:
        """No code in any script."""
        return all(s.is_empty() for s in self.items)

    def active(self, hook: str) -> list[Script]:
        """The scripts that run this hook, in order."""
        if not self.enabled:
            return []
        return [s for s in self.items if s.enabled and s.has(hook)]

    def get(self, script_id: str) -> Script | None:
        return next((s for s in self.items if s.id == script_id), None)

    def name_of(self, script_id: str) -> str:
        """For messages: the script's name, else its place in the list."""
        for i, s in enumerate(self.items):
            if s.id == script_id:
                return s.name.strip() or f"Script {i + 1}"
        return "a removed script"

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "items": [s.to_dict() for s in self.items]}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Scripts:
        d = as_object(d, "scripts", optional=True)
        if any(h in d for h in HOOKS):
            # Saved before several scripts were possible: one script's code.
            unknown = sorted(set(d) - {"enabled", *HOOKS})
            if unknown:
                raise ModelError(f"scripts: unknown field(s) {', '.join(unknown)}")
            one = Script(id=LEGACY_SCRIPT_ID, name="Script", **{h: as_text(d.get(h), f"scripts.{h}") for h in HOOKS})
            return cls(enabled=bool(d.get("enabled", True)), items=[] if one.is_empty() else [one])
        unknown = sorted(set(d) - {"enabled", "items"})
        if unknown:
            raise ModelError(f"scripts: unknown field(s) {', '.join(unknown)}")
        items = [Script.from_dict(s, f"scripts.items[{i}]") for i, s in enumerate(as_list(d.get("items"), "scripts.items"))]
        ids = [s.id for s in items]
        if len(set(ids)) != len(ids):
            raise ModelError("scripts: two scripts have the same id")
        return cls(enabled=bool(d.get("enabled", True)), items=items)


@dataclass
class ScriptSnapshot:
    """What the scripts keep, as it is after one turn's hooks ran.

    The user's own fields (Instructions, Plot Essentials, Memory, Author's Note,
    World Info) are never here: scripts can read them but not write them.
    - `states`: each script's own `state` object (plain JSON), by script id.
      Scripts never see each other's state (as on AI Dungeon beta, which keeps
      one per attached script).
    - `cards`: the scripts' story cards, by id, shared by all scripts: a card
      the scripts added, or their version of one of the user's cards (shown in
      its place), or None for a user's card the scripts removed (hidden while
      this turn is on the path).
    """

    states: dict[str, dict[str, Any]] = field(default_factory=dict)
    cards: dict[str, WorldInfoEntry | None] = field(default_factory=dict)

    def state_of(self, script_id: str) -> dict[str, Any]:
        return self.states.get(script_id) or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "states": copy.deepcopy(self.states),
            "cards": {cid: None if c is None else c.to_dict() for cid, c in self.cards.items()},
        }

    @classmethod
    def from_dict(cls, d: Any, where: str = "script") -> ScriptSnapshot:
        d = as_object(d, f"{where}: script")
        states: dict[str, dict[str, Any]] = {}
        if "state" in d:  # saved before several scripts were possible
            state = as_object(d.get("state"), f"{where}: script.state", optional=True)
            if state:
                states[LEGACY_SCRIPT_ID] = state
        for sid, state in as_object(d.get("states"), f"{where}: script.states", optional=True).items():
            states[sid] = as_object(state, f"{where}: script.states.{sid}")
        cards: dict[str, WorldInfoEntry | None] = {}
        for cid, card in as_object(d.get("cards"), f"{where}: script.cards", optional=True).items():
            if card is None:
                cards[cid] = None
                continue
            entry = WorldInfoEntry.from_dict(card)
            if entry.id != cid:
                raise ModelError(f"{where}: script card {cid!r} has the id {entry.id!r}")
            cards[cid] = entry
        return cls(states=copy.deepcopy(states), cards=cards)

    def copy(self) -> ScriptSnapshot:
        return ScriptSnapshot.from_dict(self.to_dict())
