"""Chat documents (CLAUDE.md section 16). No file I/O here.

A chat is a plain assistant conversation with its own turn tree. It may be
attached to a tale or to a chronicle and one of its scenes (by storage name,
`Attachment`; 2026-11-30); the enabled `reference` parts are then given to
the model as reference material.

Files of version 1 store `attached` as a tale name (a string); version 2
(2026-11-30) as an object `{kind, name, scene}`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import formats
from .formats import extra_of, with_extra
from .model import Clock, IdFactory, ModelError, as_object, as_text
from .tree import TurnTree

KIND = "chat"
VERSION = 2  # 2026-11-30: `attached` is an object
SUPPORTED_VERSIONS = (1, 2)
assert formats.CURRENT["chat"] == VERSION
ATTACH_KINDS = ("tale", "chronicle")
# Two defaults by attachment (2026-12-13): the unattached one never mentions a
# story or reference material (thinking models then read plain requests as
# being about a story they could not see); the attached one explains the
# reference section.
DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful creative-writing assistant. Answer questions, brainstorm, and draft material on "
    "request. Be concrete and specific, and do exactly what is asked: when asked for a number of items, "
    "give that many."
)
DEFAULT_SYSTEM_PROMPT_ATTACHED = (
    "You are a helpful creative-writing assistant. Answer questions, brainstorm, and draft story material "
    "on request. Be concrete and specific. When reference material from a story is provided, it is "
    "established fact: stay consistent with it. When asked to invent or suggest something (a backstory, "
    "a secret, a name, a scene), invent freely within those facts. Only when asked what the story itself "
    "establishes, say plainly if something is not established there."
)
DEFAULT_REFERENCE: dict[str, Any] = {
    "instructions": False,  # rules for the storyteller, not for the assistant
    "plot_essentials": True,
    "summary": True,  # the Story summary (`memory` before 2026-11-27)
    "world_info": True,
    "pov": True,  # the POV line (2026-11-30; tales and chronicles)
    "transcript": True,
    # Chronicles only (2026-11-30):
    "outline": True,
    "authors_note": False,
    "transcript_scope": "scene",  # scene | chain (every scene from the first up to this one)
    "planning": False,
}
REFERENCE_PARTS = tuple(DEFAULT_REFERENCE)
ROLES = ("creator",)  # `role` (optional): a Creator chat (section 22); missing: a plain chat
# A Creator chat reads the setup, not the story so far (section 22).
CREATOR_REFERENCE: dict[str, Any] = {
    **DEFAULT_REFERENCE,
    "instructions": True, "plot_essentials": True, "summary": True, "world_info": True, "pov": True,
    "outline": True, "authors_note": True, "transcript": False, "planning": False,
}
TRANSCRIPT_SCOPES = ("scene", "chain")
DEFAULT_TITLE = "New chat"


def new_chat_id(now: datetime | None = None) -> str:
    """A storage name for a new chat (titles are separate and may repeat)."""
    return "chat-" + (now or datetime.now()).strftime("%Y%m%d-%H%M%S-%f")[:-3]


def title_from_message(text: str, limit: int = 48) -> str:
    """A chat title from its first message: the first line, shortened at a word."""
    line = " ".join((text or "").strip().splitlines()[0].split()) if (text or "").strip() else ""
    if len(line) <= limit:
        return line or DEFAULT_TITLE
    cut = line[:limit].rsplit(" ", 1)[0] or line[:limit]
    return cut.rstrip(",.;:-") + "…"


@dataclass
class Attachment:
    """What a chat is about: a tale, or a chronicle and its scene (`scene`
    None: follow the open scene; an id: that scene, fixed)."""

    kind: str = "tale"
    name: str = ""
    scene: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "name": self.name, "scene": self.scene}

    @classmethod
    def read(cls, value: Any) -> Attachment | None:
        """From a file or a request: null, a tale name (version 1), or the object."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            return cls("tale", value)
        if isinstance(value, Attachment):
            return cls(value.kind, value.name, value.scene)
        d = as_object(value, "attached")
        kind = d.get("kind", "tale")
        if kind not in ATTACH_KINDS:
            raise ModelError(f"attached.kind must be one of {', '.join(ATTACH_KINDS)}")
        name = as_text(d.get("name"), "attached.name")
        if not name:
            raise ModelError("attached.name is missing")
        scene = d.get("scene")
        if scene is not None and (not isinstance(scene, str) or not scene):
            raise ModelError("attached.scene must be a scene id or null")
        return cls(kind, name, scene if kind == "chronicle" else None)


@dataclass
class Chat:
    title: str = DEFAULT_TITLE
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    attached: Attachment | None = None  # a plain string is read as a tale name
    reference: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_REFERENCE))
    tree: TurnTree = field(default_factory=TurnTree)
    settings_override: dict[str, Any] = field(default_factory=dict)
    version: int = VERSION
    role: str | None = None  # "creator": a Creator chat (section 22)
    # Top-level keys this version does not know, written back unchanged (SPEC section 4.5).
    extra: dict[str, Any] = field(default_factory=dict)
    # The file's version when newer than this build reads: open read-only. Never saved.
    newer: int | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        self.attached = Attachment.read(self.attached)
        self.reference = normalize_reference(self.reference)
        if self.role is not None and self.role not in ROLES:
            raise ModelError(f"role must be one of {', '.join(ROLES)} (or missing)")

    @property
    def is_creator(self) -> bool:
        return self.role == "creator"

    @property
    def tale_name(self) -> str | None:
        """The attached tale's storage name (None: none, or a chronicle)."""
        return self.attached.name if self.attached and self.attached.kind == "tale" else None

    @property
    def chronicle_name(self) -> str | None:
        """The attached chronicle's storage name (None: none, or a tale)."""
        return self.attached.name if self.attached and self.attached.kind == "chronicle" else None

    def drop_unknown(self) -> None:
        """Duplicate of a newer chat: a copy in this version's format."""
        from .tale import drop_tree_unknown

        self.newer = None
        self.extra = {}
        drop_tree_unknown(self.tree)

    def to_dict(self) -> dict[str, Any]:
        return with_extra({
            "version": self.newer or VERSION,
            "kind": KIND,
            "title": self.title,
            "system_prompt": self.system_prompt,
            "attached": self.attached.to_dict() if self.attached else None,
            "reference": dict(self.reference),
            "tree": self.tree.to_dict(),
            "cursor": self.tree.cursor,
            "settings_override": dict(self.settings_override),
            **({"role": self.role} if self.role else {}),
        }, self.extra)

    @classmethod
    def from_dict(cls, d: dict[str, Any], *, id_factory: IdFactory | None = None, clock: Clock | None = None) -> Chat:
        d = as_object(d, "a chat")
        try:
            newer = formats.check("chat", d)
        except formats.FormatError as e:
            raise ModelError(str(e)) from None
        if newer is not None:
            try:
                chat = cls._read(d, VERSION, id_factory, clock, lenient=True)
            except (ModelError, ValueError) as e:
                raise ModelError(f"{formats.newer_short('chat', newer)}, and this version cannot read it: {e}") from None
            chat.newer = newer
            return chat
        version = d.get("version", 1)
        if version not in SUPPORTED_VERSIONS:
            raise ModelError(f"unsupported chat format version {version!r}")
        return cls._read(d, version, id_factory, clock)

    @classmethod
    def _read(cls, d: dict[str, Any], version: int, id_factory: IdFactory | None, clock: Clock | None, *,
              lenient: bool = False) -> Chat:
        if d.get("kind") != KIND:
            raise ModelError("not a chat file (kind != 'chat')")
        if "tree" not in d:
            raise ModelError("chat missing 'tree'")
        attached = d.get("attached")
        if version == 1 and not isinstance(attached, str):
            attached = None  # version 1: a tale name or nothing
        return cls(
            title=as_text(d.get("title"), "title") or DEFAULT_TITLE,
            system_prompt=d.get("system_prompt") if isinstance(d.get("system_prompt"), str) else DEFAULT_SYSTEM_PROMPT,
            attached=Attachment.read(attached),
            # A newer chat (read-only) may have reference parts this version does not know: not used.
            reference={k: v for k, v in (d.get("reference") or {}).items() if k in REFERENCE_PARTS or k == "memory"}
            if lenient and isinstance(d.get("reference"), dict) else d.get("reference") or {},
            tree=TurnTree.from_dict(d["tree"], d.get("cursor"), id_factory=id_factory, clock=clock),
            settings_override=dict(as_object(d.get("settings_override"), "settings_override", optional=True)),
            version=VERSION,
            role=d.get("role") or None,
            extra=extra_of(d, CHAT_KEYS),
        )


CHAT_KEYS = frozenset({"version", "kind", "title", "system_prompt", "attached", "reference", "tree", "cursor",
                       "settings_override", "role"})


def normalize_reference(ref: Any) -> dict[str, Any]:
    """Fill missing parts with defaults; reject unknown parts and wrong values
    (booleans; `transcript_scope` is scene or chain)."""
    if not isinstance(ref, dict):
        raise ModelError("reference must be an object")
    # `direction`: a part of development builds (2026-11-21 direction document), dropped.
    ref = {k: v for k, v in ref.items() if k != "direction"}
    if "memory" in ref:  # files before 2026-11-27
        value = ref.pop("memory")
        ref.setdefault("summary", value)
    unknown = set(ref) - set(REFERENCE_PARTS)
    if unknown:
        raise ModelError(f"unknown reference parts: {sorted(unknown)}")
    out = dict(DEFAULT_REFERENCE)
    for k, v in ref.items():
        if k == "transcript_scope":
            if v not in TRANSCRIPT_SCOPES:
                raise ModelError(f"reference.transcript_scope must be one of {', '.join(TRANSCRIPT_SCOPES)}")
        elif not isinstance(v, bool):
            raise ModelError(f"reference.{k} must be true or false")
        out[k] = v
    return out
