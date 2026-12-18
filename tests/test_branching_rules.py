"""Branching rules, version preview, fixed chronicle paths
(docs/plans/2026-11-29-branching-rules.md; SPEC §4.2, §20)."""

import json

import pytest

from tale_buffet.chronicle import end_scene, fixed_reason, is_fixed, new_chronicle, branches_reaching
from tale_buffet.session import SessionError
from tale_buffet.summary_session import SUMMARY_FIXED
from tale_buffet.tree import TreeError, TurnTree

from test_chronicle import ids, play
from test_chronicle_session import gen, started
from test_session import chunk


# --------------------------------------------------------------------------- #
# Tree layer
# --------------------------------------------------------------------------- #


def test_new_branch_records_its_fork_and_main_has_none():
    t = TurnTree()
    a = t.append("user", "a", origin="input")
    t.append("assistant", "b", origin="generation")
    br = t.create_branch("Try", a.id)
    main = next(b for b in t.branches if b["name"] == "Main")
    assert br["fork"] == a.id and "fork" not in main
    at_cursor = t.create_branch("Here")
    assert at_cursor["fork"] == a.id  # + New branch: at the cursor
    back = TurnTree.from_dict(json.loads(json.dumps(t.to_dict())), t.cursor)
    assert [b.get("fork") for b in back.branches] == [None, a.id, a.id]


def test_fork_is_type_checked_on_read_and_dropped_with_its_node():
    t = TurnTree()
    a = t.append("user", "a", origin="input")
    b = t.append("assistant", "b", origin="generation")
    t.create_branch("Try", b.id)
    d = t.to_dict()
    d["branches"][1]["fork"] = 7
    with pytest.raises(TreeError, match="fork"):
        TurnTree.from_dict(d, t.cursor)
    d["branches"][1]["fork"] = "nope"
    with pytest.raises(TreeError, match="fork"):
        TurnTree.from_dict(d, t.cursor)
    t.delete(b.id)
    assert "fork" not in t.branches[1] and t.branches[1]["head"] == a.id
    t.validate()


def test_can_add_child_only_off_fixed_nodes_or_at_the_active_fork():
    t = TurnTree()
    a = t.append("user", "a", origin="input")
    r = t.append("assistant", "r", origin="generation")
    fixed = {a.id, r.id}.__contains__
    assert not t.can_add_child(r.id, fixed)  # Send after a fixed turn
    assert not t.can_add_child(a.id, fixed)  # Retry of r (a child of its parent)
    t.create_branch("At r", r.id)
    assert t.can_add_child(r.id, fixed) and not t.can_add_child(a.id, fixed)
    t.create_branch("At a", a.id)
    assert t.can_add_child(a.id, fixed) and not t.can_add_child(r.id, fixed)
    assert t.can_add_child(t.root, fixed)


def fixed_chronicle():
    """A root scene played (U1 A1 U2 A2), ended at A2 with a next scene."""
    c = new_chronicle("Rain", id_factory=ids())
    root = c.current
    play(root, ("user", "U1"), ("assistant", "A1"), ("user", "U2"), ("assistant", "A2"))
    nxt = end_scene(c, root.id, root.tree.cursor, "It rained.", "", "Morning")
    return c, root, nxt


def test_turns_up_to_an_ending_with_next_scenes_are_fixed():
    c, root, nxt = fixed_chronicle()
    u1, a1, u2, a2 = root.tree.path()
    assert all(is_fixed(c, root, n.id) for n in (u1, a1, u2, a2))
    assert not is_fixed(c, root, root.tree.root)
    root.tree.cursor = u2.id
    other = root.tree.append("assistant", "A2b", origin="generation")  # off the fixed path
    assert not is_fixed(c, root, other.id)
    assert fixed_reason(c, root, a1.id) == "This path has next scenes: “Morning” · New branch here to change it"
    assert fixed_reason(c, root, other.id) is None


def test_an_ending_without_next_scenes_is_not_fixed():
    c, root, nxt = fixed_chronicle()
    leaf = root.tree.cursor
    del c.scenes[nxt.id]
    assert leaf in root.endings and not is_fixed(c, root, leaf)


def test_undo_redo_on_fixed_turns_still_move_the_cursor():
    c, root, nxt = fixed_chronicle()
    u1, a1, u2, a2 = root.tree.path()
    assert root.tree.undo() and root.tree.cursor == u2.id
    assert root.tree.redo() and root.tree.cursor == a2.id


def test_branches_reaching_an_ending():
    c, root, nxt = fixed_chronicle()
    u1, a1, u2, a2 = root.tree.path()
    assert branches_reaching(root, a2.id) == []
    root.tree.create_branch("Later", a2.id)
    root.tree.append("user", "U3", origin="input")
    root.tree.create_branch("Early", u1.id)
    assert branches_reaching(root, a2.id) == ["Main", "Later"]


# --------------------------------------------------------------------------- #
# Session rules
# --------------------------------------------------------------------------- #


def ended(tmp_path):
    """Session in a chronicle: the root scene's Play with U1 / ok, ended at the reply, its next scene made."""
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    gen(s, "send", "On.")
    first = s.scene
    leaf = first.tree.cursor
    s.accept_end_scene(first.id, leaf, "It rained.", "", "Morning")
    s.open_scene(first.id)
    s.set_scene_tab("play")
    return s, fake, first, leaf


def saved(tmp_path, s):
    return (tmp_path / "chronicles" / f"{s.chronicle_name}.json").read_text(encoding="utf-8")


def refused(fn, *a, **kw):
    with pytest.raises(SessionError) as e:
        fn(*a, **kw)
    assert e.value.status == 409 and "This path has next scenes: “Morning”" in str(e.value)


def test_actions_that_change_a_fixed_path_are_refused_and_change_nothing(tmp_path):
    s, fake, first, leaf = ended(tmp_path)
    before = saved(tmp_path, s)
    nodes = len(first.tree.nodes)
    v = s.view()
    assert v["fixed"]["reason"] and v["fixed"]["add_reason"] and not v["can_retry"]
    assert not v["continue"]["available"] and not v["guided_retry"]["available"]
    assert all(t["fixed"] for t in v["turns"])
    refused(gen, s, "send", "More.")
    refused(gen, s, "send", "")  # Continue
    refused(gen, s, "retry")
    refused(gen, s, "guided_retry", critique="Shorter.")
    first.tree.nodes[leaf].meta.finish_reason = "length"
    refused(gen, s, "continue")  # Resume
    first.tree.nodes[leaf].meta.finish_reason = "stop"
    s.update_scene(first.id, context={**first.context.to_dict(), "outline": "- a"})
    before = saved(tmp_path, s)
    refused(s.mark_beat, first.id, 1, "done")
    refused(s.set_scene_outline, first.id, [{"text": "b", "status": "pending"}])
    s.undo()  # Undo still works on fixed turns
    refused(gen, s, "end_scene")  # End scene here, on an earlier fixed turn
    refused(s.select_sibling, first.tree.cursor, 0)  # the switcher only previews here
    s.redo()
    assert len(first.tree.nodes) == nodes and saved(tmp_path, s) == before


def test_retry_is_allowed_in_a_branch_forked_at_the_replys_parent(tmp_path):
    s, fake, first, leaf = ended(tmp_path)
    parent = first.tree.nodes[leaf].parent
    s.new_branch("", leaf)
    refused(gen, s, "retry")  # the fork is the reply, not its parent
    s.new_branch("", parent)  # Redo stops at the new branch's head: the cursor stays on the parent
    gen(s, "send", "")  # a new reply under the fork
    reply = first.tree.cursor
    assert s.view()["can_retry"]
    gen(s, "retry")
    assert first.tree.cursor not in (leaf, reply) and first.tree.nodes[first.tree.cursor].parent == parent
    assert first.tree.nodes[parent].children == [leaf, reply, first.tree.cursor]


def test_a_branch_forked_at_the_ending_plays_on_and_can_end_later(tmp_path):
    s, fake, first, leaf = ended(tmp_path)
    s.new_branch("After", leaf)
    v = s.view()
    assert v["fixed"]["reason"] and v["fixed"]["add_reason"] is None  # input shown at the fork
    gen(s, "send", "Later.")
    assert first.tree.nodes[first.tree.cursor].parent != leaf  # the user turn is after the ending
    assert not s.view()["fixed"]["reason"]
    s.undo()
    s.undo()
    assert first.tree.cursor == leaf
    s.undo()  # before the fork: fixed and not forked here
    refused(gen, s, "send", "Other.")
    s.redo()
    s.redo()
    s.redo()
    fake.scripts.append([chunk("Summary: later.\n", finish="stop")])
    done = gen(s, "end_scene")[-1]
    assert done["status"] == "completed" and done["end_scene"]["leaf"] == first.tree.cursor
    s.accept_end_scene(first.id, first.tree.cursor, "Later.", "", "Night")
    s.open_scene(first.id)
    chron = s.view()["chronicle"]
    assert chron["scene"]["endings"][leaf]["branches"] == ["Main", "After"]
    row = next(r for r in chron["scenes"] if r["title"] == "Morning")
    assert row["from_branches"] == ["Main", "After"] and row["from_turn"] == 4


def test_edit_and_new_branch_still_work_on_a_fixed_turn(tmp_path):
    s, fake, first, leaf = ended(tmp_path)
    first_turn = first.tree.path()[0].id
    s.edit(first_turn, "Go, edited.")
    assert first.tree.nodes[first_turn].content == "Go, edited."
    nxt = next(sc for sc in s.chronicle.scenes.values() if sc.title == "Morning")
    assert "Go, edited." in [n.content for n in s.chronicle.continuity(nxt)]
    s.new_branch("Early", first_turn)
    assert first.tree.cursor == first_turn and first.tree.active_branch_data()["fork"] == first_turn
    s.new_next_scene(first.id, leaf, "Other")  # New next scene on the ending stays


def test_an_ending_without_next_scenes_behaves_like_any_turn(tmp_path):
    s, fake, first, leaf = ended(tmp_path)
    nxt = next(sc for sc in s.chronicle.scenes.values() if sc.title == "Morning")
    s.delete_scene(nxt.id)
    s.open_scene(first.id)
    s.set_scene_tab("play")
    assert s.view()["fixed"]["reason"] is None and s.view()["can_retry"]
    gen(s, "send", "More.")
    assert leaf in first.endings


def test_summaries_cannot_end_on_or_be_removed_from_a_fixed_turn(tmp_path):
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    for text in ("One.", "Two.", "Three.", "Four."):
        gen(s, "send", text)
    first = s.scene
    path = first.tree.path()
    s.accept_summary(path[0].id, path[1].id, "They met.")
    s.accept_end_scene(first.id, path[3].id, "It rained.", "", "Morning")
    s.open_scene(first.id)
    s.set_scene_tab("play")
    refused(s.remove_summary, path[1].id)
    info = s.summarize_info()
    assert not any(r["allowed"] for r in info["turns"] if r["id"] in {n.id for n in path[:4]})
    assert s.summarize_info(path[3].id)["reason"] == SUMMARY_FIXED
    with pytest.raises(SessionError, match="A summary can't end on a turn of a finished path") as e:
        gen(s, "summarize", node_id=path[3].id)
    assert e.value.status == 409
    assert info["available"] and info["last"] not in {n.id for n in path[:4]}  # the default end moves past them
    with pytest.raises(SessionError) as e:
        s.accept_summary(path[2].id, path[3].id, "More.")
    assert e.value.status == 409
    assert s.view()["summaries"]["ranges"][0]["fixed"]


# --------------------------------------------------------------------------- #
# Preview
# --------------------------------------------------------------------------- #


def test_the_preview_changes_nothing(tmp_path):
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    gen(s, "send", "On.")
    tree = s.scene.tree
    a1 = tree.path()[1]
    tree_cursor = tree.cursor
    s.undo()
    s.undo()
    s.undo()
    gen(s, "send", "Other way.")  # Undo + Send rewrites; the old continuation stays
    s.new_branch("B")
    before = saved(tmp_path, s)
    cursor, heads = tree.cursor, [b["head"] for b in tree.branches]
    p = s.version_preview(a1.id)
    assert [t["content"] for t in p["turns"]] == ["Go.", "ok", "On.", "ok"]
    assert p["turns"][-1]["id"] == tree_cursor and p["turns"][1]["sibling_count"] == 2
    assert tree.cursor == cursor and [b["head"] for b in tree.branches] == heads
    assert saved(tmp_path, s) == before
    from fastapi.testclient import TestClient
    from tale_buffet.server import create_app
    r = TestClient(create_app(s)).post("/api/version_preview", json={"node_id": a1.id})
    assert r.status_code == 200 and len(r.json()["turns"]) == 4
    assert tree.cursor == cursor and saved(tmp_path, s) == before
    with pytest.raises(SessionError):
        s.version_preview("missing")
