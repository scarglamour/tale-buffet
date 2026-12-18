"""Chronicles leave the app and come back (docs/plans/2026-11-23-chronicle-export-convert.md):
Export / Import, the library (version 3), Duplicate, Convert a tale, and
Export for discussion of a chronicle."""

import json

import pytest

from tale_buffet.chronicle import Chronicle, content_key, end_scene, from_tale
from tale_buffet.export import ChronicleExportOptions, export_chronicle, export_markdown
from tale_buffet.model import Script, Scripts, ScriptSnapshot, WorldInfoEntry
from tale_buffet.session import SessionError
from tale_buffet.tale import Tale

from test_chronicle_session import END_REPLY, gen, make, started
from test_session import chunk


def three_scenes(tmp_path):
    """Scene 1 → Scene 2 → Scene 3 with planning, directions and changed world state."""
    s, fake = started(tmp_path, "Harbour")
    s.update_chronicle(instructions="Narrate in third person.", guard=s.view()["chronicle"]["guard"])
    s.update_scene(s.scene.id, context={
        "outline": "- arrival", "plot_essentials": "Mara is a smuggler.", "memory": "",
        "world_info": [{"id": "w1", "title": "Mara", "keys": ["Mara"], "content": "A smuggler."},
                       {"id": "w2", "title": "Dock", "keys": ["dock"], "content": "Old dock."}]})
    gen(s, "send", "Where does she land?")
    s.set_scene_tab("play")
    gen(s, "send", "Mara ties up at the dock.", direction="Keep it quiet.")
    first = s.scene
    leaf1 = first.tree.cursor
    s.accept_end_scene(first.id, leaf1, "Mara arrived.", "- Mara: tired", "Market")
    second = s.scene
    ctx = second.context.to_dict()
    ctx["plot_essentials"] = "Mara is a smuggler, now broke."
    ctx["world_info"] = [ctx["world_info"][0], {"id": "w3", "title": "Market", "keys": ["market"], "content": "Busy."}]
    s.update_scene(second.id, context=ctx)
    s.set_scene_tab("play")
    gen(s, "send", "She walks to the market.")
    leaf2 = second.tree.cursor
    s.accept_end_scene(second.id, leaf2, "She sold the cargo.", "", "Night")
    s.set_scene_tab("play")
    gen(s, "send", "Night falls.")
    gen(s, "send", "She sleeps.")
    return s, fake


# --------------------------------------------------------------------------- #
# A. Export / Import / Duplicate / library
# --------------------------------------------------------------------------- #


def test_export_import_round_trip_identical_and_renamed(tmp_path):
    s, _ = three_scenes(tmp_path / "a")
    exported = s.export_chronicle()["data"]
    assert "planning_prompt" not in exported  # the built-in prompt does not travel
    t, _ = make(tmp_path / "b")
    r = t.import_chronicle(json.loads(json.dumps(exported)))
    assert r["saved_as"] == "Harbour" and t.chronicle_name == "Harbour" and t.view_mode == "chronicle"
    assert content_key(t.chronicle) == content_key(s.chronicle)
    assert t.import_chronicle(exported)["identical"] == "Harbour"
    changed = json.loads(json.dumps(exported))
    changed["notes"] = "different"
    assert t.import_chronicle(changed)["saved_as"] == "Harbour (2)"


def test_tale_and_chronicle_files_are_refused_in_the_other_view(tmp_path):
    s, _ = make(tmp_path)
    with pytest.raises(SessionError, match="This is a tale"):
        s.import_chronicle(Tale(title="T").to_dict())
    chron = three_scenes(tmp_path / "x")[0].export_chronicle()["data"]
    with pytest.raises(SessionError, match="This is a chronicle"):
        s.import_tale(chron)


def test_a_broken_delta_is_an_error_and_writes_nothing(tmp_path):
    s, _ = three_scenes(tmp_path / "a")
    data = s.export_chronicle()["data"]
    sid = next(k for k, v in data["scenes"].items() if "context_delta" in v)
    data["scenes"][sid]["context_delta"] = {"unset": [["world_info", "nope"]]}
    t, _ = make(tmp_path / "b")
    with pytest.raises(SessionError, match=f"scene {sid}"):
        t.import_chronicle(data)
    assert not (tmp_path / "b" / "chronicles").exists() or not list((tmp_path / "b" / "chronicles").iterdir())


def test_planning_prompt_travels_and_import_offers_it(tmp_path):
    s, _ = three_scenes(tmp_path / "a")
    s.set_planning_prompt("Plan in bullet points.")
    data = s.export_chronicle()["data"]
    assert data["planning_prompt"] == "Plan in bullet points."
    t, _ = make(tmp_path / "b")
    r = t.import_chronicle(data)
    assert r["planning_prompt"] == {"prompt": "Plan in bullet points.", "chronicles": ["Harbour"]}
    stored = json.loads((tmp_path / "b" / "chronicles" / "Harbour.json").read_text(encoding="utf-8"))
    assert "planning_prompt" not in stored
    settings = tmp_path / "b" / "settings.json"  # Settings' planning_instructions (section 21)
    assert not settings.exists()  # Keep mine: unchanged
    t.set_planning_prompt(r["planning_prompt"]["prompt"])  # Use the file's
    assert json.loads(settings.read_text(encoding="utf-8"))["values"]["planning_instructions"] == "Plan in bullet points."


def test_library_version_3_has_chronicles_and_imports_all_three(tmp_path):
    s, _ = three_scenes(tmp_path / "a")
    s.set_planning_prompt("Mine.")
    s.set_view("story")
    s.tale.title = "A tale"
    s.save_tale("A tale")
    lib = s.export_library()
    assert lib["version"] == 3 and "Harbour" in lib["chronicles"] and "A tale" in lib["tales"]
    assert lib["chronicles"]["Harbour"]["planning_prompt"] == "Mine."
    t, _ = make(tmp_path / "b")
    report = t.import_library(json.loads(json.dumps(lib)))
    assert "chronicle Harbour" in report["added"] and "tale A tale" in report["added"]
    assert report["planning_prompt"] == {"prompt": "Mine.", "chronicles": ["Harbour"]}
    assert "planning_prompt" not in json.loads((tmp_path / "b" / "chronicles" / "Harbour.json").read_text(encoding="utf-8"))
    again = t.import_library(lib)
    assert "chronicle Harbour" in again["identical"]
    old = {"format": "tale-buffet-library", "version": 2, "tales": {"Old": Tale(title="Old").to_dict()}, "chats": {}}
    assert t.import_library(old)["added"] == ["tale Old"]


def test_duplicate_opens_a_copy_with_identical_scenes(tmp_path):
    s, _ = three_scenes(tmp_path)
    before = content_key(s.chronicle)
    assert s.duplicate_chronicle("Harbour again") == "Harbour again"
    assert s.chronicle_name == "Harbour again" and s.chronicle.title == "Harbour again"
    assert content_key(s.chronicle) == before.replace('"title": "Harbour"', '"title": "Harbour again"')


# --------------------------------------------------------------------------- #
# C. Convert a tale into a chronicle
# --------------------------------------------------------------------------- #


def scripted_tale():
    tale = Tale(title="Deli")
    tale.context.instructions = "Second person."
    tale.context.plot_essentials = "Tessa runs the deli."
    tale.context.notes = "my notes"
    tale.context.world_info = [WorldInfoEntry(id="w1", title="Tessa", content="Owner.")]
    tale.settings_override = {"model": "m1"}
    tale.scripts = Scripts(items=[Script(id="s1", name="Toolbox", input="x")])
    t = tale.tree
    t.append("user", "I enter.", origin="input")
    a = t.append("assistant", "She waves.", origin="generation", direction="be warm")
    t.add_sibling(a.id, "She frowns.", origin="retry", move_cursor=False)
    a.script = ScriptSnapshot(states={"s1": {"n": 1}}, cards={"c9": WorldInfoEntry(id="c9", content="script card")})
    t.create_branch("Main")
    t.append("user", "I buy bread.", origin="input")
    return tale


def test_from_tale_copies_the_whole_tree_as_scene_1():
    tale = scripted_tale()
    chron, warnings = from_tale(tale, "Deli chronicle")
    (scene,) = chron.scenes.values()
    assert scene.mode == "player" and scene.tab == "play" and scene.title == "Scene 1"
    assert len(scene.tree.nodes) == len(tale.tree.nodes) and scene.tree.cursor == tale.tree.cursor
    assert scene.tree.path()[1].meta.direction == "be warm"
    assert [e.id for e in scene.context.world_info] == ["w1"] and scene.context.plot_essentials == "Tessa runs the deli."
    assert chron.instructions == "Second person." and chron.notes == "my notes" and chron.settings_override == {"model": "m1"}
    assert warnings == []  # branches and scripts are kept (2026-11-23)
    # Named branches, with their settings and the active one.
    assert [b["name"] for b in scene.tree.branches] == [b["name"] for b in tale.tree.branches]
    assert scene.tree.active_branch == tale.tree.active_branch
    assert [b.get("settings") for b in scene.tree.branches] == [b.get("settings") for b in tale.tree.branches]
    # Scripts, and the same effective snapshot at every node.
    assert [s.to_dict() for s in chron.scripts.items] == [s.to_dict() for s in tale.scripts.items]
    from tale_buffet.script_state import snapshot_at
    for nid in tale.tree.nodes:
        assert chron.snapshot_in(scene, nid).to_dict() == snapshot_at(tale.tree, nid).to_dict()
    d = chron.to_dict()
    assert d["version"] == 3 and d["scripts"]["items"][0]["name"] == "Toolbox"
    assert len(d["scenes"][scene.id]["tree"]["branches"]) == len(tale.tree.branches)
    back = Chronicle.from_dict(json.loads(json.dumps(d)))
    assert back.to_dict() == d
    for nid in tale.tree.nodes:
        assert back.snapshot_in(back.current, nid).to_dict() == snapshot_at(tale.tree, nid).to_dict()


def test_convert_saves_and_opens_and_leaves_the_tale_alone(tmp_path):
    s, _ = make(tmp_path)
    s.tale = scripted_tale()
    s.save_tale("Deli")
    before = (tmp_path / "tales" / "Deli.json").read_bytes()
    r = s.convert_tale_to_chronicle()
    assert r["saved_as"] == "Deli" and s.view_mode == "chronicle" and s.scene.tab == "play" and r["warnings"] == []
    assert s.view()["branches"] and s.chronicle.scripts.items
    assert (tmp_path / "tales" / "Deli.json").read_bytes() == before
    s.set_view("story")
    assert s.convert_tale_to_chronicle()["saved_as"] == "Deli (2)"


# --------------------------------------------------------------------------- #
# B. Export for discussion of a chronicle
# --------------------------------------------------------------------------- #


def test_chain_export_renders_each_scene_to_its_ending(tmp_path):
    s, _ = three_scenes(tmp_path)
    text = s.export_chronicle_text()["text"]
    # The default title "Scene 1" is not repeated (2026-11-23).
    assert text.index("## Scene 1 · Co-author") < text.index("## Scene 2: Market") < text.index("## Scene 3: Night")
    assert "## Scene 1: Scene 1" not in text
    assert "· from S1·T2" in text and "· from S2·T2" in text
    assert "**S1·T1 · Co-author**" in text and "**S3·T4 · Narrator**" in text
    assert "## AI Instructions (narration)\nNarrate in third person." in text
    scene2 = text[text.index("## Scene 2"):text.index("## Scene 3")]
    assert "### Plot Essentials (changed)\nMara is a smuggler, now broke." in scene2
    assert "### Outline (changed)\n*(empty)*" in scene2  # a next scene starts with an empty outline
    assert "### Author's Note" not in scene2  # unchanged: one line instead
    assert "Author's Note: empty" in scene2
    assert "### Story summary (changed)\n[Scene 1]\nMara arrived." in scene2
    assert "#### (added) Market" in scene2 and "Removed: Dock" in scene2 and "(changed) Mara" not in scene2
    assert ("### Scene ended\nMara arrived.\n\n**Beats:**\n1. arrival — pending\n\n"
            "**World Info suggestions:**\n- Mara: tired") in text
    assert text.count("Mara ties up at the dock.") == 1  # continuity turns are not repeated
    assert "### Planning" not in text and "> Direction: Keep it quiet." in text


def test_planning_option_scene_scope_and_turn_range(tmp_path):
    s, _ = three_scenes(tmp_path)
    with_plan = s.export_chronicle_text(options={"planning": True})["text"]
    assert "### Planning\n**User:** Where does she land?" in with_plan and "## AI Instructions for planning" in with_plan
    scene = s.export_chronicle_text({"kind": "scene"})
    # Numbered by depth in the scene tree in every scope (2026-11-23), like the file name.
    assert "## Scene 3: Night · Co-author · from S2·T2 (“Market”)" in scene["text"]
    assert "## Scene 1" not in scene["text"] and "**S3·T1 · Co-author**" in scene["text"]
    assert scene["filename"] == "Harbour - Night.md"
    r = s.export_chronicle_text({"kind": "range", "start": 3, "end": 4})
    assert "**S3·T3 · Co-author**" in r["text"] and "S3·T1 ·" not in r["text"] and "2 earlier turns" in r["text"]
    assert "## Scene 3: Night" in r["text"]
    assert r["filename"] == "Harbour - S3 T3-T4.md"
    with pytest.raises(SessionError, match="T1 to T4"):
        s.export_chronicle_text({"kind": "range", "start": 2, "end": 9})


def test_the_tale_export_is_unchanged_by_the_refactor():
    tale = Tale(title="T")
    tale.tree.append("user", "U", origin="input")
    tale.tree.append("assistant", "A", origin="generation")
    text = export_markdown(tale, tale.tree.path()).text
    assert "**T1 · Player**" in text and "**T2 · Narrator**" in text
    assert ChronicleExportOptions().planning is False
    _ = export_chronicle, END_REPLY, chunk, end_scene  # imported for the fixtures above
