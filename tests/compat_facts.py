"""The facts a compatibility corpus file must still show when loaded (SPEC
section 4.5). Shared by `tools/make_compat_fixtures.py`, which records them in
`tests/compat/<baseline>/expected.json` once, and `tests/test_compat.py`,
which checks every later build against them.

Change how a fact is read when the code changes, never what it is: a fact
of a frozen corpus must keep its recorded value."""

from __future__ import annotations

from typing import Any


def tale_facts(tale: Any) -> dict[str, Any]:
    tree = tale.tree
    ctx = tale.context
    return {
        "title": tale.title,
        "turns": len(tree.path()),
        "nodes": len(tree.nodes),
        "branches": {b["name"]: len(tree.path(b["head"])) for b in tree.branches},
        "forks": sorted(b["name"] for b in tree.branches if b.get("fork")),
        "active_branch": next((b["name"] for b in tree.branches if b["id"] == tree.active_branch), None),
        "versions": sorted(len(n.children) for n in tree.nodes.values() if len(n.children) > 1),
        "cards": [c.title for c in ctx.world_info],
        "pinned": [c.title for c in ctx.world_info if c.always_on],
        "disabled": [c.title for c in ctx.world_info if not c.enabled],
        "instructions": ctx.instructions,
        "plot_essentials": ctx.plot_essentials,
        "summary": ctx.summary,
        "authors_note": ctx.authors_note.to_dict(),
        "pov": {"mode": ctx.pov.mode, "name": ctx.pov.name,
                "card": next((c.title for c in ctx.world_info if c.id == ctx.pov.card_id), None)},
        "summaries": sorted((n.meta.summary["text"], bool(n.meta.summary.get("layer")),
                             len(n.meta.summary["wi_edits"]), "plot_essentials" in n.meta.summary)
                            for n in tree.nodes.values() if n.meta.summary),
        "directions": sorted(n.meta.direction for n in tree.nodes.values() if n.meta.direction),
        "reasoning": sorted(n.reasoning for n in tree.nodes.values() if n.reasoning),
        "scripts": [(sc.name, sc.package.id if sc.package else None) for sc in tale.scripts.items],
        "script_turns": sum(1 for n in tree.path() if n.script is not None),
        "script_cards": sorted({c.title for n in tree.path() if n.script for c in n.script.cards.values() if c}),
        "script_state": (tree.path()[-1].script.states if tree.path() and tree.path()[-1].script else None),
        "import_pov_offer": tale.import_pov_offer,
        "settings_override": dict(tale.settings_override),
        "branch_models": sorted((b["name"], (b.get("settings") or {}).get("model")) for b in tree.branches),
        "last": tree.cursor_node.content,
    }


def chronicle_facts(chron: Any) -> dict[str, Any]:
    scenes = []
    for sc in chron.order():
        scenes.append({
            "title": sc.title, "status": sc.status, "mode": sc.mode, "tab": sc.tab, "depth": chron.depth(sc),
            "parent_version": (sc.parent or {}).get("version"),
            "turns": len(sc.tree.path()), "planning": len(sc.planning.path()), "endings": len(sc.endings),
            "ending_summaries": sorted(e.summary for e in sc.endings.values()),
            "ending_versions": sorted(len(e.versions) for e in sc.endings.values()),
            "beats": [(b["text"], b["status"]) for b in sc.context.outline],
            "beat_marks": sum(1 for n in sc.tree.nodes.values() if n.meta.beats is not None),
            "plot_essentials": sc.context.plot_essentials,
            "summary": sc.context.summary,
            "pov": {"mode": sc.context.pov.mode, "name": sc.context.pov.name},
            "cards": [e.title for e in sc.context.world_info],
            "branches": sorted(b["name"] for b in sc.tree.branches),
            "start": sc.start.turn if sc.start is not None else None,
        })
    return {"title": chron.title, "instructions": chron.instructions, "notes": chron.notes,
            "continuity_turns": chron.continuity_turns, "current": chron.current.title, "scenes": scenes}


def chat_facts(chat: Any) -> dict[str, Any]:
    return {"title": chat.title, "turns": len(chat.tree.path()), "role": chat.role,
            "attached": chat.attached.to_dict() if chat.attached else None,
            "reference": dict(chat.reference), "last": chat.tree.cursor_node.content}
