import itertools
import json

import pytest

from tale_buffet.tale import Tale
from tale_buffet.model import (
    AuthorsNote,
    Context,
    ModelError,
    WorldInfoEntry,
)
from tale_buffet.tree import TreeError, TurnTree


def make_tree() -> TurnTree:
    counter = itertools.count()
    return TurnTree(id_factory=lambda: f"n{next(counter)}", clock=lambda: "2026-01-01T00:00:00+00:00")


def contents(tree: TurnTree) -> list[str]:
    return [n.content for n in tree.path()]


@pytest.fixture
def story():
    """root -> u1 (user) -> a1 (assistant), cursor at a1."""
    t = make_tree()
    u1 = t.append("user", "I open the door.", origin="input")
    a1 = t.append("assistant", "The hinges creak.", origin="generation", model="m", preset="p")
    return t, u1, a1


# --------------------------------------------------------------------------- #
# Creation
# --------------------------------------------------------------------------- #


def test_new_tree_has_only_root_and_empty_path():
    t = make_tree()
    assert list(t.nodes) == [t.root]
    assert t.cursor == t.root
    assert t.path() == []
    assert not t.can_undo
    assert not t.can_redo


def test_append_builds_path_and_moves_cursor(story):
    t, u1, a1 = story
    assert t.cursor == a1.id
    assert contents(t) == ["I open the door.", "The hinges creak."]
    assert [n.role for n in t.path()] == ["user", "assistant"]
    assert a1.parent == u1.id and u1.parent == t.root
    assert a1.meta.model == "m" and a1.meta.preset == "p"
    assert a1.meta.origin == "generation"
    assert a1.meta.edited is False


def test_append_rejects_bad_role_and_origin():
    t = make_tree()
    with pytest.raises(TreeError):
        t.append("system", "x", origin="input")
    with pytest.raises(TreeError):
        t.append("root", "x", origin="input")
    with pytest.raises(TreeError):
        t.append("user", "x", origin="magic")
    assert t.path() == []


def test_consecutive_same_role_turns_are_kept_separate():
    # Merging is the prompt builder's job; the tree preserves each turn.
    t = make_tree()
    t.append("user", "a", origin="input")
    t.append("user", "b", origin="input")
    assert contents(t) == ["a", "b"]


def test_reasoning_stored_on_node():
    t = make_tree()
    n = t.append("assistant", "Hi.", origin="generation", reasoning="thinking...")
    assert n.reasoning == "thinking..."


def test_add_child_without_moving_cursor(story):
    t, u1, a1 = story
    n = t.add_child(u1.id, "assistant", "alt", origin="retry", move_cursor=False)
    assert t.cursor == a1.id
    assert n.id in u1.children


# --------------------------------------------------------------------------- #
# Retry (siblings) and sibling switching
# --------------------------------------------------------------------------- #


def test_retry_creates_sibling_and_moves_cursor(story):
    t, u1, a1 = story
    a2 = t.add_sibling(a1.id, "The door is locked.")
    assert a2.parent == u1.id
    assert a2.role == "assistant"
    assert a2.meta.origin == "retry"
    assert u1.children == [a1.id, a2.id]
    assert t.cursor == a2.id
    assert contents(t) == ["I open the door.", "The door is locked."]
    assert t.sibling_position(a2.id) == (1, 2)
    assert t.sibling_position(a1.id) == (0, 2)


def test_guided_retry_sibling_keeps_critique(story):
    t, _, a1 = story
    g = t.add_sibling(a1.id, "Rewritten.", origin="guided_retry", guided_retry_critique="too fast")
    assert g.meta.origin == "guided_retry"
    assert g.meta.guided_retry_critique == "too fast"


def test_first_turn_can_have_siblings():
    t = make_tree()
    a1 = t.append("assistant", "Opening A", origin="generation")
    a2 = t.add_sibling(a1.id, "Opening B")
    assert t.nodes[t.root].children == [a1.id, a2.id]


def test_root_has_no_siblings():
    t = make_tree()
    with pytest.raises(TreeError):
        t.add_sibling(t.root, "x")


def test_select_sibling_switches_visible_reply(story):
    t, _, a1 = story
    a2 = t.add_sibling(a1.id, "B")
    a3 = t.add_sibling(a1.id, "C")
    t.select_sibling(a3.id, 0)
    assert t.cursor == a1.id
    t.select_sibling(a1.id, 1)
    assert t.cursor == a2.id
    with pytest.raises(TreeError):
        t.select_sibling(a1.id, 3)


def test_select_sibling_mid_path_restores_that_branch_continuation(story):
    t, u1, a1 = story
    u2 = t.append("user", "go on (A)", origin="input")
    a2 = t.add_sibling(a1.id, "B")
    u2b = t.append("user", "go on (B)", origin="input")
    # Switch back to A at the middle of the path: lands on A's continuation.
    t.select_sibling(a2.id, 0)
    assert t.cursor == u2.id
    # And back to B lands on B's continuation.
    t.select_sibling(a1.id, 1)
    assert t.cursor == u2b.id


# --------------------------------------------------------------------------- #
# Undo / Redo / Branch
# --------------------------------------------------------------------------- #


def test_undo_moves_to_parent_without_deleting(story):
    t, u1, a1 = story
    n_before = len(t.nodes)
    assert t.undo() is True
    assert t.cursor == u1.id
    assert t.undo() is True
    assert t.cursor == t.root
    assert t.undo() is False
    assert t.cursor == t.root
    assert len(t.nodes) == n_before


def test_redo_follows_most_recently_used_child(story):
    t, u1, a1 = story
    a2 = t.add_sibling(a1.id, "B")
    t.select_sibling(a2.id, 0)  # back to a1: now the most recently used
    t.undo()
    assert t.cursor == u1.id
    assert t.redo() is True
    assert t.cursor == a1.id

    t.select_sibling(a1.id, 1)  # a2 most recently used
    t.undo()
    t.redo()
    assert t.cursor == a2.id
    assert t.redo() is False  # leaf


def test_undo_redo_round_trip_restores_full_path(story):
    t, _, a1 = story
    t.append("user", "u2", origin="input")
    leaf = t.append("assistant", "a2", origin="generation")
    full = contents(t)
    for _ in range(4):
        t.undo()
    assert t.path() == []
    while t.redo():
        pass
    assert t.cursor == leaf.id
    assert contents(t) == full


def test_branch_from_earlier_node_keeps_old_path(story):
    t, u1, a1 = story
    t.append("user", "u2", origin="input")
    old_leaf = t.append("assistant", "a2", origin="generation")

    t.move_cursor(a1.id)  # "continue from here"
    new_user = t.append("user", "different choice", origin="input")
    assert contents(t) == ["I open the door.", "The hinges creak.", "different choice"]
    assert old_leaf.id in t.nodes  # old path still exists
    assert t.sibling_position(new_user.id) == (1, 2)

    # Going back to the old branch via the switcher restores it entirely.
    t.select_sibling(new_user.id, 0)
    assert t.cursor == old_leaf.id


def test_move_cursor_unknown_node_raises(story):
    t, _, _ = story
    with pytest.raises(TreeError):
        t.move_cursor("nope")


def test_can_undo_can_redo_flags(story):
    t, _, _ = story
    assert t.can_undo and not t.can_redo
    t.undo()
    assert t.can_redo


# --------------------------------------------------------------------------- #
# Edit
# --------------------------------------------------------------------------- #


def test_edit_changes_content_keeps_role_and_marks_edited(story):
    t, u1, a1 = story
    t.edit(a1.id, "Edited by the user, still the model's turn.")
    assert a1.role == "assistant"
    assert a1.meta.edited is True
    assert a1.meta.origin == "generation"  # origin records creation, not edits
    t.edit(u1.id, "I kick the door.")
    assert u1.role == "user"
    assert contents(t) == ["I kick the door.", "Edited by the user, still the model's turn."]


def test_edit_reasoning_optional(story):
    t, _, a1 = story
    a1.reasoning = "r"
    t.edit(a1.id, "x")
    assert a1.reasoning == "r"
    t.edit(a1.id, "x", reasoning=None)
    assert a1.reasoning is None


def test_edit_does_not_move_cursor_or_restructure(story):
    t, u1, a1 = story
    t.undo()
    t.edit(a1.id, "changed")
    assert t.cursor == u1.id
    assert u1.children == [a1.id]


def test_root_cannot_be_edited():
    t = make_tree()
    with pytest.raises(TreeError):
        t.edit(t.root, "x")


# --------------------------------------------------------------------------- #
# Delete (explicit)
# --------------------------------------------------------------------------- #


def test_delete_subtree_moves_cursor_to_parent(story):
    t, u1, a1 = story
    t.append("user", "u2", origin="input")
    t.append("assistant", "a2", origin="generation")
    removed = t.delete(a1.id)
    assert len(removed) == 3
    assert t.cursor == u1.id
    assert u1.children == []
    assert u1.active_child is None
    t.validate()


def test_delete_sibling_outside_path_leaves_cursor(story):
    t, u1, a1 = story
    a2 = t.add_sibling(a1.id, "B")
    t.select_sibling(a2.id, 0)
    t.delete(a2.id)
    assert t.cursor == a1.id
    assert u1.children == [a1.id]
    t.validate()


def test_delete_active_child_falls_back_to_remaining(story):
    t, u1, a1 = story
    a2 = t.add_sibling(a1.id, "B")
    t.undo()
    t.delete(a2.id)
    assert u1.active_child == a1.id
    assert t.redo() and t.cursor == a1.id


@pytest.fixture
def three_versions(story):
    """u1 has three versions of its reply: a1, b1 (shown), c1; each with a turn after it."""
    t, u1, a1 = story
    a1x = t.append("user", "after a1", origin="input")
    b1 = t.add_sibling(a1.id, "B")
    b1x = t.append("user", "after b1", origin="input")
    c1 = t.add_sibling(a1.id, "C")
    c1x = t.append("user", "after c1", origin="input")
    t.select_sibling(b1.id, 1)
    return t, u1, (a1, a1x), (b1, b1x), (c1, c1x)


def test_delete_a_middle_version_moves_the_cursor_to_its_neighbour(three_versions):
    t, u1, (a1, a1x), (b1, b1x), (c1, c1x) = three_versions
    assert t.cursor == b1x.id
    removed = t.delete(b1.id)
    assert sorted(removed) == sorted([b1.id, b1x.id])
    assert u1.children == [a1.id, c1.id]
    assert a1x.id in t and c1x.id in t
    assert t.cursor == a1x.id  # the previous version, on to its continuation
    assert u1.active_child == a1.id
    t.validate()


def test_delete_the_first_version_moves_to_the_next(three_versions):
    t, u1, (a1, a1x), (b1, b1x), (c1, c1x) = three_versions
    t.select_sibling(a1.id, 0)
    t.delete(a1.id)
    assert t.cursor == b1x.id


def test_delete_the_only_version_moves_the_cursor_to_the_parent(story):
    t, u1, a1 = story
    t.delete(a1.id)
    assert t.cursor == u1.id and not t.can_redo


def test_delete_a_version_off_the_cursor_leaves_the_cursor(three_versions):
    t, u1, (a1, a1x), (b1, b1x), (c1, c1x) = three_versions
    t.delete(c1.id)
    assert t.cursor == b1x.id and u1.children == [a1.id, b1.id]


def test_deleted_versions_do_not_come_back_with_undo_redo(three_versions):
    t, u1, (a1, a1x), (b1, b1x), (c1, c1x) = three_versions
    t.delete(b1.id)
    while t.undo():
        pass
    while t.redo():
        pass
    assert b1.id not in t and b1x.id not in t


def test_delete_moves_branch_heads_like_the_cursor_and_clears_forks(three_versions):
    t, u1, (a1, a1x), (b1, b1x), (c1, c1x) = three_versions
    forked = t.create_branch("Forked", at=b1.id)
    t.switch_branch(t.branches[0]["id"])  # Main, at b1x
    t.delete(b1.id)
    main = t.branches[0]
    assert main["head"] == a1x.id == t.cursor
    assert t.get_branch(forked["id"])["head"] == a1x.id and "fork" not in t.get_branch(forked["id"])
    t.validate()


def test_delete_removes_summaries_stored_on_the_removed_turns(three_versions):
    t, u1, (a1, a1x), (b1, b1x), (c1, c1x) = three_versions
    d = t.to_dict()
    d["nodes"][b1x.id]["meta"]["summary"] = {"text": "x"}
    tree = TurnTree.from_dict(d, b1x.id)
    assert tree.get(b1x.id).meta.summary
    tree.delete(b1.id)
    assert all("summary" not in (n.to_dict().get("meta") or {}) for n in tree.nodes.values())


def test_root_cannot_be_deleted():
    t = make_tree()
    with pytest.raises(TreeError):
        t.delete(t.root)


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #


def test_tree_round_trip(story):
    t, u1, a1 = story
    a2 = t.add_sibling(a1.id, "B", reasoning="why")
    t.edit(u1.id, "edited")
    t.undo()
    data = json.loads(json.dumps(t.to_dict()))
    t2 = TurnTree.from_dict(data, t.cursor)
    assert t2.to_dict() == t.to_dict()
    assert t2.cursor == u1.id
    assert t2.redo() and t2.cursor == a2.id
    assert t2.get(a2.id).reasoning == "why"
    assert t2.get(u1.id).meta.edited is True


def test_from_dict_defaults_cursor_to_root(story):
    t, _, _ = story
    t2 = TurnTree.from_dict(t.to_dict())
    assert t2.cursor == t2.root


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d, ids: d["nodes"].pop(ids["a1"]),  # dangling child reference
        lambda d, ids: d["nodes"][ids["a1"]].update(parent="n999"),
        lambda d, ids: d["nodes"][ids["a1"]].update(role="system"),
        lambda d, ids: d["nodes"][ids["u1"]].update(children=[]),  # orphan a1
        lambda d, ids: d["nodes"][ids["u1"]].update(active_child=ids["u1"]),
        lambda d, ids: d.update(root="nope"),
        lambda d, ids: d["nodes"][ids["a1"]]["children"].append(ids["u1"]),  # cycle
        lambda d, ids: d["nodes"][ids["a1"]]["meta"].update(origin="bogus"),
    ],
)
def test_from_dict_rejects_inconsistent_trees(story, corrupt):
    t, u1, a1 = story
    data = json.loads(json.dumps(t.to_dict()))
    corrupt(data, {"u1": u1.id, "a1": a1.id})
    with pytest.raises(TreeError):
        TurnTree.from_dict(data, None)


def test_from_dict_rejects_unknown_cursor(story):
    t, _, _ = story
    with pytest.raises(TreeError):
        TurnTree.from_dict(t.to_dict(), "nope")


def test_loaded_tree_generates_fresh_ids(story):
    t, _, _ = story
    t2 = TurnTree.from_dict(t.to_dict(), t.cursor)  # default uuid factory
    n = t2.append("user", "x", origin="input")
    assert n.id not in t.nodes


# --------------------------------------------------------------------------- #
# Tale container
# --------------------------------------------------------------------------- #


def test_tale_round_trip_matches_spec_layout(story):
    t, _, _ = story
    tale = Tale(
        title="Deli",
        context=Context(
            instructions="Write in second person.",
            plot_essentials="Tessa owes money.",
            summary="Tessa runs the deli.",
            authors_note=AuthorsNote(text="Keep it tense.", depth=0, enabled=True),
            world_info=[WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa", "the deli"], content="...")],
        ),
        tree=t,
        settings_override={"temperature": 0.8},
    )
    d = json.loads(json.dumps(tale.to_dict()))
    assert set(d) == {"version", "kind", "title", "context", "tree", "cursor", "settings_override"}
    assert set(d["tree"]) == {"nodes", "root"}
    assert d["cursor"] == t.cursor
    assert d["context"]["authors_note"] == {"text": "Keep it tense.", "depth": 0, "enabled": True}

    adv2 = Tale.from_dict(d)
    assert adv2.to_dict() == d
    assert adv2.tree.cursor == t.cursor


def test_tale_defaults_from_minimal_dict():
    t = make_tree()
    tale = Tale.from_dict({"version": 1, "tree": t.to_dict()})
    assert tale.title == ""
    assert tale.context.authors_note.depth == 1
    assert tale.context.world_info == []
    assert tale.tree.cursor == t.root


def test_tale_rejects_an_invalid_version_and_marks_a_newer_one():
    t = make_tree()
    for bad in (0, "2", 1.5, True):
        with pytest.raises(ModelError):
            Tale.from_dict({"version": bad, "tree": t.to_dict()})
    assert Tale.from_dict({"version": 9, "tree": t.to_dict()}).newer == 9  # read-only (SPEC section 4.5)


def test_tale_rejects_negative_an_depth():
    t = make_tree()
    with pytest.raises(ModelError):
        Tale.from_dict({"tree": t.to_dict(), "context": {"authors_note": {"depth": -1}}})


def test_new_tale_has_independent_trees():
    a, b = Tale(), Tale()
    a.tree.append("user", "x", origin="input")
    assert b.tree.path() == []
