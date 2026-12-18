"""The tale container (CLAUDE.md section 4.1). No file I/O here."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import formats
from .formats import extra_of, with_extra
from .model import FORMAT_VERSION, Clock, Context, IdFactory, ModelError, Script, Scripts, as_object, as_text
from .script_state import decode_snapshots, encode_snapshots
from .tree import TurnTree

# Version 2: script snapshots may be stored as `script_delta`s (section 18).
# Written only when a delta is; files without one stay version 1.
DELTA_VERSION = 2
SUPPORTED_VERSIONS = (FORMAT_VERSION, DELTA_VERSION)
assert formats.CURRENT["tale"] == DELTA_VERSION
# Written since 2026-11-22 (like chats' "chat"); optional on read.
KIND = "tale"


@dataclass
class Tale:
    title: str = ""
    context: Context = field(default_factory=Context)
    tree: TurnTree = field(default_factory=TurnTree)
    settings_override: dict[str, Any] = field(default_factory=dict)
    scripts: Scripts = field(default_factory=Scripts)  # CLAUDE.md section 18
    # Set by the AI Dungeon and KoboldAI Lite importers (2026-11-30, section
    # 5.1), cleared by the first new story turn: Convert point of view… is offered.
    import_pov_offer: bool = False
    # Keys this version does not know, written back unchanged (SPEC section 4.5).
    extra: dict[str, Any] = field(default_factory=dict)
    # The file's version when it is newer than this build reads (section 4.5):
    # the tale is open read-only. Never saved.
    newer: int | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        tree = self.tree.to_dict()
        d = {
            # A newer file (read-only) keeps its version: its unknown keys travel with it (an export).
            "version": self.newer or (DELTA_VERSION if encode_snapshots(self.tree, tree["nodes"]) else FORMAT_VERSION),
            "kind": KIND,
            "title": self.title,
            "context": self.context.to_dict(),
            "tree": tree,
            "cursor": self.tree.cursor,
            "settings_override": dict(self.settings_override),
        }
        if self.scripts.items:  # files without scripts stay as they were
            d["scripts"] = self.scripts.to_dict()
        if self.import_pov_offer:
            d["import_pov_offer"] = True
        return with_extra(d, self.extra)

    def drop_unknown(self) -> None:
        """Leave out every key this version does not know (Duplicate of a newer
        file: the copy is in this version's format), and the read-only mark."""
        self.newer = None
        self.extra = {}
        drop_context_unknown(self.context)
        drop_tree_unknown(self.tree)

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        *,
        id_factory: IdFactory | None = None,
        clock: Clock | None = None,
    ) -> Tale:
        d = as_object(d, "a tale")
        if d.get("kind", KIND) != KIND:  # a file without `kind` is a tale (written before 2026-11-22)
            raise ModelError(f"not a tale file (kind {d.get('kind')!r})")
        try:
            newer = formats.check("tale", d)
        except formats.FormatError as e:
            raise ModelError(str(e)) from None
        if newer is None and d.get("version", FORMAT_VERSION) not in SUPPORTED_VERSIONS:
            raise ModelError(f"unsupported tale format version {d.get('version')!r}")
        if newer is not None:
            try:
                tale = cls._read(d, id_factory, clock)
            except (ModelError, ValueError) as e:
                raise ModelError(f"{formats.newer_short('tale', newer)}, and this version cannot read it: {e}") from None
            tale.newer = newer
            return tale
        return cls._read(d, id_factory, clock)

    @classmethod
    def _read(cls, d: dict[str, Any], id_factory: IdFactory | None, clock: Clock | None) -> Tale:
        if "tree" not in d:
            raise ModelError("tale missing 'tree'")
        if not isinstance(d.get("import_pov_offer", False), bool):
            raise ModelError("import_pov_offer must be true or false")
        tree = TurnTree.from_dict(d["tree"], d.get("cursor"), id_factory=id_factory, clock=clock)
        decode_snapshots(tree, d["tree"]["nodes"])  # the tree's structure is checked by now
        tale = cls(
            title=as_text(d.get("title"), "title"),
            context=Context.from_dict(d.get("context")),
            tree=tree,
            settings_override=dict(as_object(d.get("settings_override"), "settings_override", optional=True)),
            scripts=Scripts.from_dict(d.get("scripts")),
            import_pov_offer=d.get("import_pov_offer") is True,
            extra=extra_of(d, TALE_KEYS),
        )
        tale.adopt_orphan_states()
        return tale

    def adopt_orphan_states(self) -> None:
        """A turn's script state whose script is not in the list (an older file
        that had a state but no code) gets an empty script of its own, so the
        state is kept and is used once code is loaded into that script."""
        known = {s.id for s in self.scripts.items}
        for node in self.tree.nodes.values():
            for sid in node.script.states if node.script is not None else ():
                if sid not in known:
                    self.scripts.items.append(Script(id=sid, name="Script"))
                    known.add(sid)


# `directions`: development builds of 2026-11-21, known so that it stays dropped.
TALE_KEYS = frozenset({"version", "kind", "title", "context", "tree", "cursor", "settings_override", "scripts",
                       "import_pov_offer", "directions"})


def drop_context_unknown(context: Any) -> None:
    """A tale's Context or a scene's SceneContext without unknown keys, cards included."""
    context.extra = {}
    for card in context.world_info:
        card.extra = {}


def drop_tree_unknown(tree: TurnTree) -> None:
    from .tree import BRANCH_KEYS

    for node in tree.nodes.values():
        node.extra = {}
        node.meta.extra = {}
        if node.script is not None:
            for card in node.script.cards.values():
                if card is not None:
                    card.extra = {}
    tree.branches = [{k: v for k, v in b.items() if k in BRANCH_KEYS} for b in tree.branches]
