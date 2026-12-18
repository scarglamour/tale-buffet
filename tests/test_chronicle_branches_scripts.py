"""Chronicles: named branches inside a scene, and script data across scenes
(docs/plans/2026-11-23-chronicle-scripts-branches.md, SPEC section 20)."""

import json

import pytest

from tale_buffet.chronicle import Chronicle, end_scene, new_chronicle, new_next_scene
from tale_buffet.model import ModelError, Script, Scripts, ScriptSnapshot, WorldInfoEntry
from tale_buffet.session import SessionError

from test_chronicle_session import gen, started


def play(s, *texts):
    s.set_scene_tab("play")
    for t in texts:
        gen(s, "send", t)


def names(s):
    return [b["name"] for b in s.view()["branches"]]


# --------------------------------------------------------------------------- #
# Named branches
# --------------------------------------------------------------------------- #


def test_branches_inside_a_scene_create_switch_rename_remove(tmp_path):
    s, _ = started(tmp_path)
    play(s, "One.", "Two.")
    s.new_branch("Dark")
    assert names(s) == ["Main", "Dark"]
    gen(s, "send", "Three dark.")
    dark = s.scene.tree.active_branch
    main = next(b["id"] for b in s.view()["branches"] if b["name"] == "Main")
    s.switch_branch(main)
    assert len(s.view()["turns"]) == 4
    s.switch_branch(dark)
    assert len(s.view()["turns"]) == 6  # the head followed the cursor
    s.rename_branch(dark, "Grim")
    assert names(s) == ["Main", "Grim"]
    s.delete_branch(dark)
    assert names(s) == ["Main"] and len(s.scene.tree.path()) == 6  # the turns stay
    saved = json.loads((tmp_path / "chronicles" / "Deli nights.json").read_text(encoding="utf-8"))
    assert saved["version"] == 3 and saved["scenes"][s.scene.id]["tree"]["branches"][0]["name"] == "Main"


def test_new_branch_here_and_deleting_turns_moves_heads(tmp_path):
    s, _ = started(tmp_path)
    play(s, "One.", "Two.")
    first_reply = s.scene.tree.path()[1].id
    s.new_branch("Early", first_reply)
    assert s.scene.tree.cursor == first_reply
    later = s.scene.tree.path()  # root -> first reply
    gen(s, "send", "Other.")
    head = s.scene.tree.get_branch(s.scene.tree.active_branch)["head"]
    s.delete(s.scene.tree.path()[-2].id)  # "Other." and its reply; "Two." (the other version) stays
    tree = s.scene.tree
    # The head moves as the cursor does (2026-12-13): to the remaining version's continuation.
    assert tree.get_branch(tree.active_branch)["head"] == tree.cursor != head
    assert [n.content for n in tree.path()][:3] == ["One.", later[-1].content, "Two."]


def test_no_branches_on_the_plan_tab_and_a_next_scene_starts_without(tmp_path):
    s, _ = started(tmp_path)
    with pytest.raises(SessionError, match="planning conversation"):
        s.new_branch("B")
    play(s, "One.")
    s.new_branch("B")
    first = s.scene
    s.accept_end_scene(first.id, first.tree.cursor, "Done.", "")
    assert s.scene.id != first.id and s.scene.tree.branches == []
    s.set_scene_tab("play")
    assert s.view()["branches"] == []
    s.open_scene(first.id)
    with pytest.raises(SessionError, match="scene ends"):
        s.delete(first.tree.path()[0].id)  # an ending turn still cannot be deleted


def test_branch_settings_layer_over_the_chronicles(tmp_path):
    s, _ = started(tmp_path)
    play(s, "One.")
    s.configure(context_size=4096)
    s.new_branch("Small")
    small = s.scene.tree.active_branch
    s.configure(context_size=9000)
    assert s.scene.tree.get_branch(small)["settings"]["context_size"] == 9000
    assert s.chronicle.settings_override["context_size"] == 9000  # written to both
    main = next(b["id"] for b in s.view()["branches"] if b["name"] == "Main")
    s.switch_branch(main)
    assert s.context_size == 4096
    s.switch_branch(small)
    assert s.context_size == 9000
    # Another scene without branches keeps the top bar; coming back restores the branch's.
    first = s.scene
    s.accept_end_scene(first.id, first.tree.cursor, "Done.", "")
    s.configure(context_size=5000)
    s.open_scene(first.id)
    assert s.context_size == 9000


def test_planning_trees_with_branches_are_refused_on_load():
    chron = new_chronicle("x")
    d = chron.to_dict()
    scene = d["scenes"][chron.root_scene]
    tree = scene["planning"]["tree"]
    tree["branches"] = [{"id": "b", "name": "B", "head": tree["root"]}]
    with pytest.raises(ModelError, match="planning conversation has no named branches"):
        Chronicle.from_dict(d)


# --------------------------------------------------------------------------- #
# Script data across scenes (file format; the hooks come later)
# --------------------------------------------------------------------------- #


def scripted_chain():
    """Scene 1 (two turns, a snapshot on the second) → Scene 2 (one turn without a snapshot) → Scene 3."""
    chron = new_chronicle("Chain")
    chron.scripts = Scripts(items=[Script(id="s1", name="Counter", input="x")])
    one = chron.current
    one.tree.append("user", "In.", origin="input")
    a = one.tree.append("assistant", "Out.", origin="generation")
    a.script = ScriptSnapshot(states={"s1": {"n": 1}}, cards={"w1": WorldInfoEntry(id="w1", content="script's Tessa")})
    two = end_scene(chron, one.id, a.id, "S1.", "")
    two.tree.append("assistant", "Two.", origin="generation")
    return chron, one, two, a


def test_a_scene_starts_from_the_data_at_its_parents_ending():
    chron, one, two, a = scripted_chain()
    assert chron.scene_base(one).to_dict() == ScriptSnapshot().to_dict()
    assert chron.scene_base(two).to_dict() == a.script.to_dict()
    assert chron.snapshot_in(two).state_of("s1") == {"n": 1}
    # Two next scenes from one ending start from the same data and diverge.
    other = new_next_scene(chron, one.id, a.id, "Other")
    b = other.tree.append("assistant", "Elsewhere.", origin="generation")
    b.script = ScriptSnapshot(states={"s1": {"n": 5}})
    assert chron.snapshot_in(other).state_of("s1") == {"n": 5}
    assert chron.snapshot_in(two).state_of("s1") == {"n": 1}
    # Later turns in the parent do not change a started scene's base.
    later = one.tree.append("assistant", "More.", origin="generation")
    later.script = ScriptSnapshot(states={"s1": {"n": 99}})
    assert chron.snapshot_in(two).state_of("s1") == {"n": 1}


def test_snapshots_are_keyframed_per_scene_and_survive_save_and_load():
    chron, one, two, a = scripted_chain()
    c = two.tree.append("assistant", "Two again.", origin="generation")
    c.script = ScriptSnapshot(states={"s1": {"n": 2}}, cards={"w1": WorldInfoEntry(id="w1", content="script's Tessa")})
    d = chron.to_dict()
    nodes2 = d["scenes"][two.id]["tree"]["nodes"]
    assert "script" in nodes2[c.id] and "script_delta" not in nodes2[c.id]  # the first in its scene: whole
    c2 = two.tree.append("assistant", "Three.", origin="generation")
    c2.script = ScriptSnapshot(states={"s1": {"n": 3}}, cards={"w1": WorldInfoEntry(id="w1", content="script's Tessa")})
    d = chron.to_dict()
    assert d["version"] == 3 and "script_delta" in d["scenes"][two.id]["tree"]["nodes"][c2.id]
    back = Chronicle.from_dict(json.loads(json.dumps(d)))
    assert back.to_dict() == d
    for scene in (one, two):
        for nid in scene.tree.nodes:
            assert back.snapshot_in(back.scenes[scene.id], nid).to_dict() == chron.snapshot_in(scene, nid).to_dict()


def test_a_broken_delta_names_the_scene_and_the_node():
    chron, one, two, a = scripted_chain()
    c = two.tree.append("assistant", "x", origin="generation")
    c.script = ScriptSnapshot(states={"s1": {"n": 2}})
    c2 = two.tree.append("assistant", "y", origin="generation")
    c2.script = ScriptSnapshot(states={"s1": {"n": 3}})
    d = chron.to_dict()
    d["scenes"][two.id]["tree"]["nodes"][c2.id]["script_delta"] = {"unset": [["states", "nope"]]}
    with pytest.raises(ModelError, match=f"scene {two.id}.*node {c2.id}"):
        Chronicle.from_dict(d)


def test_version_1_files_load_and_are_written_as_version_3():
    """Since 2026-11-26 every chronicle is written as version 3 (the outline
    is a beat list); files of versions 1 and 2 load."""
    chron = new_chronicle("Plain")
    chron.current.tree.append("assistant", "Hi.", origin="generation")
    d = chron.to_dict()
    assert d["version"] == 3 and "scripts" not in d
    assert Chronicle.from_dict(d).to_dict() == d
    old = {**d, "version": 1}
    old["scenes"] = {k: {**v, "context": {**v["context"], "outline": "- one\n- two"}} for k, v in d["scenes"].items()}
    assert Chronicle.from_dict(old).current.context.outline == [
        {"text": "one", "status": "pending"}, {"text": "two", "status": "pending"}]
    assert Chronicle.from_dict({**d, "version": 4}).newer == 4  # newer: read-only (SPEC section 4.5)
    with pytest.raises(ModelError, match="version"):
        Chronicle.from_dict({**d, "version": 0})


def test_packages_used_by_chronicles_count_as_used(tmp_path):
    from tale_buffet.model import PackageRef

    s, _ = started(tmp_path)
    s.chronicle.scripts = Scripts(items=[Script(id="s1", name="P", package=PackageRef(
        id="pkg", commit="c0ffee", sha256="0" * 64, source={"type": "git", "url": "https://example.invalid/r"}))])
    s._chronicle_changed()
    users = s._package_users()
    assert users[("pkg", "c0ffee")] == ["Deli nights (chronicle)"]
