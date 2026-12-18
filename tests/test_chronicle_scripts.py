"""Chronicles: AI Dungeon scripts across scenes (docs/plans/2026-11-23-chronicle-scripts-branches.md,
SPEC section 20, SCRIPTS section 18)."""

import json

import pytest

from tale_buffet.chronicle import Chronicle
from tale_buffet.chronicle_prompt import DEFAULT_MODE_LINE_COAUTHOR, DEFAULT_PREVIOUS_SCENE_NOTE
from tale_buffet.model import PackageRef, Script, Scripts
from tale_buffet.session import SessionError

from test_chronicle_session import END_REPLY, gen, started
from test_script_session import ENGINE, modifier
from test_session import chunk

SID = "s1"


def scripted(tmp_path, **hooks):
    s, fake = started(tmp_path)
    s.script_engine = ENGINE
    s.chronicle.scripts = Scripts(items=[
        Script(id=SID, name="Test", **{k: modifier(v) if k != "library" else v for k, v in hooks.items()})])
    return s, fake


def play(s, *texts, **kw):
    s.set_scene_tab("play")
    for t in texts:
        gen(s, "send", t, **kw)


def end(s, title=""):
    scene = s.scene
    return s.accept_end_scene(scene.id, scene.tree.cursor, f"{scene.title} ended.", "", title)


def state(s, scene=None, node_id=None, sid=SID):
    """A script's state, without the `memory` the sandbox adds to every state."""
    st = dict(s.chronicle.snapshot_in(scene or s.scene, node_id).state_of(sid))
    st.pop("memory", None)
    return st


def logs(s, hook):
    return [line for r in s.last_scripts if r.get("hook", "").endswith(hook) for line in r.get("logs", [])]


COUNT = "state.n = (state.n ?? 0) + 1;"


# --------------------------------------------------------------------------- #
# Scene base, history, the opening
# --------------------------------------------------------------------------- #


def test_a_new_scene_starts_from_the_data_at_the_parents_ending(tmp_path):
    s, fake = scripted(tmp_path, input=COUNT)
    play(s, "One.", "Two.")
    first = s.scene
    leaf = first.tree.cursor
    assert state(s) == {"n": 2}
    end(s)
    second = s.scene
    play(s, "Three.")
    assert state(s) == {"n": 3}
    # Another next scene from the same ending starts from n = 2 and diverges.
    other_id = s.new_next_scene(first.id, leaf, "Other")
    play(s, "Elsewhere.", "Again.")
    assert state(s) == {"n": 4}
    assert state(s, second) == {"n": 3}
    # Later turns in the parent scene do not change a started scene's base.
    s.open_scene(first.id)
    s.new_branch("", first.tree.path()[1].id)  # a fixed turn: changed only in a branch forked there
    gen(s, "send", "Rewritten.")
    assert state(s, s.chronicle.scene(other_id), s.chronicle.scene(other_id).tree.path()[0].id) == {"n": 3}


def test_history_is_the_whole_chain_and_the_opening_is_the_root_scenes_only(tmp_path):
    s, fake = scripted(tmp_path, input="log(JSON.stringify(history.map(h => [h.type, h.text]))); "
                                       "log(JSON.stringify(state.placeholders ?? null));")
    play(s, "Root one.")
    assert json.loads(logs(s, "input")[0]) == []  # the opening
    assert json.loads(logs(s, "input")[1]) == []
    gen(s, "send", "Root two.")
    end(s)
    play(s, "Second one.")
    end(s)
    play(s, "Third one.")
    hist = json.loads(logs(s, "input")[0])
    assert [t for _, t in hist] == ["Root one.", "ok", "Root two.", "ok", "Second one.", "ok"]
    assert [k for k, _ in hist] == ["start", "continue", "story", "continue", "story", "continue"]
    assert json.loads(logs(s, "input")[1]) is None  # no placeholders after the opening


# --------------------------------------------------------------------------- #
# Where no hooks run
# --------------------------------------------------------------------------- #


def test_plan_end_scene_and_new_next_scene_run_no_hooks(tmp_path):
    s, fake = scripted(tmp_path, input=COUNT, output=COUNT)
    gen(s, "send", "Let us plan.")  # Plan tab
    assert s.last_scripts == []
    play(s, "Go.")
    assert state(s) == {"n": 2}
    leaf = s.scene.tree.cursor
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    events = gen(s, "end_scene")
    assert events[-1]["end_scene"] and s.last_scripts == []
    first = s.scene
    end(s)
    nxt = s.new_next_scene(first.id, leaf)
    assert s.chronicle.scene(nxt).tree.path() == [] and state(s) == {"n": 2}  # unchanged


# --------------------------------------------------------------------------- #
# The context hook's text
# --------------------------------------------------------------------------- #


def second_scene(tmp_path, context):
    s, fake = scripted(tmp_path, context=context)
    s.update_scene(s.scene.id, context={"outline": "- arrival", "plot_essentials": "Mara smuggles."})
    s.chronicle.scripts.enabled = False
    play(s, "Mara lands.")
    end(s)
    s.update_scene(s.scene.id, context={**s.scene.context.to_dict(), "outline": "- market"})
    s.chronicle.scripts.enabled = True
    s.set_scene_tab("play")
    return s, fake


def sent(fake):
    return "\n".join(m["content"] for m in fake.requests[-1]["messages"])


def test_context_text_has_the_outline_and_continuity_turns_but_no_mode_line_note_or_direction(tmp_path):
    s, fake = second_scene(tmp_path, "log(text);")
    gen(s, "send", "She walks on.", direction="Keep it quiet.")
    text = logs(s, "context")[0]
    head, story = text.split("Recent Story:")
    assert "1. market [next]" in head and "Mara smuggles." in head
    assert story.strip().startswith("Mara lands.\n\nok\n\nShe walks on.")
    assert DEFAULT_MODE_LINE_COAUTHOR not in text and DEFAULT_PREVIOUS_SCENE_NOTE not in text
    assert "Keep it quiet." not in text
    # The request has them all, once.
    out = sent(fake)
    for piece in (DEFAULT_MODE_LINE_COAUTHOR, DEFAULT_PREVIOUS_SCENE_NOTE, "Keep it quiet."):
        assert out.count(piece) == 1


@pytest.mark.parametrize("hook", [
    # Toolbox-style: the text rebuilt around the same turns.
    "text = text.replace('Recent Story:', 'Recent Story:\\n[weather: rain]');",
    # The whole prompt replaced.
    "text = 'Everything, my way.';",
])
def test_after_a_rebuild_the_mode_line_note_and_direction_are_back_once(tmp_path, hook):
    s, fake = second_scene(tmp_path, hook)
    gen(s, "send", "She walks on.", direction="Keep it quiet.")
    out = sent(fake)
    for piece in (DEFAULT_MODE_LINE_COAUTHOR, DEFAULT_PREVIOUS_SCENE_NOTE, "Keep it quiet."):
        assert out.count(piece) == 1, piece
    if "my way" not in hook:
        assert out.index(DEFAULT_PREVIOUS_SCENE_NOTE) < out.index("Mara lands.")


@pytest.mark.parametrize("old,new,index", [
    ("Mara lands.", "Mara lands at night.", 0),  # the first block of the story
    ("ok", "The harbour is silent.", 1),  # one between two others
])
def test_an_edited_continuity_turn_maps_back_to_its_source(tmp_path, old, new, index):
    hook = (f"text = text.replace('Recent Story:\\n{old}', 'Recent Story:\\n{new}');" if index == 0
            else f"text = text.replace('\\n\\n{old}\\n\\n', '\\n\\n{new}\\n\\n');")
    s, fake = second_scene(tmp_path, hook)
    gen(s, "send", "She walks on.")
    turn = s.chronicle.scene(s.scene.parent["scene"]).tree.path()[index]
    sources = {sp["source"] for sp in s.last_record["prompt"]["source_map"]}
    assert f"script:edit:continuity:{turn.id}" in sources
    assert new in sent(fake)
    assert turn.content == old  # the stored turn is not changed


# --------------------------------------------------------------------------- #
# Script cards across a boundary; Take over; deleted cards
# --------------------------------------------------------------------------- #


OVERRIDE = "const c = storyCards.find(c => c.title === 'Tessa'); if (c) c.entry = 'Tessa (script) ' + (state.n = (state.n ?? 0) + 1);"


def card_chain(tmp_path):
    s, fake = scripted(tmp_path, output=OVERRIDE)
    s.update_scene(s.scene.id, context={"world_info": [{"id": "w1", "title": "Tessa", "keys": ["Tessa"],
                                                        "content": "Tessa runs the deli."}]})
    play(s, "Tessa waves.")
    first = s.scene
    end(s)
    s.set_scene_tab("play")
    return s, fake, first


def test_an_override_of_a_user_card_carries_into_the_next_scene(tmp_path):
    s, fake, first = card_chain(tmp_path)
    cards = s.script_cards_view()["cards"]
    assert [(c["id"], c["content"]) for c in cards] == [("w1", "Tessa (script) 1")]
    gen(s, "send", "Tessa again.")
    assert "Tessa (script) 1" in fake.requests[-1]["messages"][0]["content"]


def test_take_over_in_a_scene_changes_that_scene_only(tmp_path):
    s, fake, first = card_chain(tmp_path)
    second = s.scene
    gen(s, "send", "Tessa again.")  # scene 2's own snapshot: n = 2
    third_id = end(s)  # a next scene already started from scene 2
    s.open_scene(second.id)
    entry = s.adopt_script_card("w1")
    assert entry.content == "Tessa (script) 2"
    assert [e.content for e in second.context.world_info] == ["Tessa (script) 2"]
    assert s.script_cards_view()["cards"] == []  # the scripts' version left this scene
    # Scene 1 is not changed: its user card and the scripts' version at its end.
    assert [e.content for e in first.context.world_info] == ["Tessa runs the deli."]
    assert s.chronicle.snapshot_in(first).cards["w1"].content == "Tessa (script) 1"
    # The scene started before keeps the data it started from.
    third = s.chronicle.scene(third_id)
    assert s.chronicle.snapshot_in(third).cards["w1"].content == "Tessa (script) 2"
    assert [e.content for e in third.context.world_info] == ["Tessa runs the deli."]
    # Saved and loaded, all of it stays.
    back = Chronicle.from_dict(json.loads(json.dumps(s.chronicle.to_dict())))
    assert back.snapshot_in(back.scene(second.id)).cards.get("w1") is None
    assert back.snapshot_in(back.scene(third_id)).cards["w1"].content == "Tessa (script) 2"


def test_take_over_when_the_card_comes_from_the_parents_ending(tmp_path):
    s, fake, first = card_chain(tmp_path)
    second = s.scene  # no turns of its own yet: the card is the scene base's
    s.adopt_script_card("w1")
    assert [e.content for e in second.context.world_info] == ["Tessa (script) 1"]
    assert s.script_cards_view()["cards"] == []
    assert s.chronicle.snapshot_in(first).cards["w1"].content == "Tessa (script) 1"


def test_a_card_deleted_in_a_scene_does_not_come_back_from_the_parent(tmp_path):
    s, fake, first = card_chain(tmp_path)
    ctx = s.scene.context.to_dict()
    ctx["world_info"] = []
    s.update_scene(s.scene.id, context=ctx)
    assert s.script_cards_view()["cards"] == []
    assert s.chronicle.snapshot_in(first).cards["w1"].content == "Tessa (script) 1"


# --------------------------------------------------------------------------- #
# Scripts tab: removing a script, missing packages, saving
# --------------------------------------------------------------------------- #


def test_removing_a_script_clears_its_state_in_every_scene(tmp_path):
    s, fake = scripted(tmp_path, input=COUNT)
    s.chronicle.scripts.items.append(Script(id="s2", name="Other", input=modifier("state.k = 1;")))
    play(s, "One.")
    first = s.scene
    end(s)
    play(s, "Two.")
    view = s.scripts_view()
    assert view["of"] == "chronicle" and [i["name"] for i in view["scripts"]["items"]] == ["Test", "Other"]
    data = s.chronicle.scripts.to_dict()
    data["items"] = data["items"][1:]
    s.set_scripts(data, guard=view["guard"])
    for scene in (first, s.scene):
        for node in scene.tree.nodes.values():
            assert node.script is None or SID not in node.script.states
    assert state(s, sid="s2") == {"k": 1}


def test_a_missing_package_refuses_play_but_not_plan(tmp_path):
    s, fake = started(tmp_path)
    s.chronicle.scripts = Scripts(items=[Script(id=SID, name="Gone", package=PackageRef(
        id="pkg", commit="c0ffee", sha256="0" * 64, source={"type": "git", "url": "https://example.invalid/r"}),
        missing="its package is not installed")])
    gen(s, "send", "Plan this.")  # Plan runs no scripts
    s.set_scene_tab("play")
    with pytest.raises(SessionError, match="Gone") as e:
        gen(s, "send", "Go.")
    assert e.value.status == 409 and s.scene.tree.path() == []
    assert s.view()["scripts"]["missing"] == ["Gone"]


def test_scripts_and_their_data_are_saved_with_the_chronicle(tmp_path):
    s, fake = scripted(tmp_path, input=COUNT)
    play(s, "One.")
    end(s)
    play(s, "Two.")
    saved = json.loads((tmp_path / "chronicles" / "Deli nights.json").read_text(encoding="utf-8"))
    assert saved["version"] == 3 and saved["scripts"]["items"][0]["name"] == "Test"
    back = Chronicle.from_dict(saved)
    assert back.snapshot_in(back.current).state_of(SID)["n"] == 2


# --------------------------------------------------------------------------- #
# Export for discussion, library, Convert with packages
# --------------------------------------------------------------------------- #


def test_discussion_export_has_script_cards_state_and_a_branch_choice(tmp_path):
    s, fake, first = card_chain(tmp_path)
    gen(s, "send", "Tessa again.")
    text = s.export_chronicle_text()["text"]
    assert "## Script cards (at S2·T2)" in text and "Tessa (script) 2" in text and "(script)" in text
    assert "## Script state" not in text  # off by default
    text = s.export_chronicle_text(options={"script_state": True})["text"]
    assert '"n": 2' in text.split("## Script state (at S2·T2)")[1]
    # A named branch of the current scene: its story to the branch's head.
    s.new_branch("Short", s.scene.tree.path()[0].id)
    short = s.scene.tree.active_branch
    main = next(b["id"] for b in s.view()["branches"] if b["name"] == "Main")
    s.switch_branch(short)
    r = s.export_chronicle_text({"kind": "scene", "branch": main})
    assert "branch “Main”" in r["text"] and "(at S2·T2)" in r["text"] and r["turn_count"] == 2
    r = s.export_chronicle_text({"kind": "scene"})  # the active branch, Short: it ends at the player's turn
    assert "branch “Short”" in r["text"] and "(at S2·T1)" in r["text"] and r["turn_count"] == 1


def test_library_and_export_warn_about_chronicle_packages_other_pcs_cannot_install(tmp_path):
    s, fake = started(tmp_path)
    s.chronicle.scripts = Scripts(items=[Script(id=SID, name="Mine", package=PackageRef(
        id="lib-snapshot", commit="c0ffee", sha256="0" * 64, source={"type": "snapshot"}))])
    s._chronicle_changed()
    assert any("Deli nights / Mine" in w for w in s.export_library().get("warnings", []))
    assert any("Mine" in w for w in s.export_chronicle()["warnings"])


def test_a_converted_tale_runs_its_package_scripts_in_the_chronicle(tmp_path):
    from test_packages import CODE, tale_with_code
    from tale_buffet.chat import Chat
    from tale_buffet.packages import PackageStore
    from tale_buffet.session import Session
    from tale_buffet.storage import JsonFileStore
    from test_session import PROFILE, FakeClient

    packages = PackageStore(tmp_path / "scripts")
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, packages=packages,
                store=JsonFileStore(tmp_path / "tales", packages=packages),
                chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
                chronicle_store=JsonFileStore(tmp_path / "chronicles", Chronicle.from_dict, "chronicle",
                                              packages=packages))
    s.configure(model="alpha-7b")
    s.script_engine = ENGINE
    s.store.save("Tale", tale_with_code())
    s.open_tale("Tale")
    s.convert_tale_to_chronicle()
    assert s.view_mode == "chronicle" and s.chronicle.scripts.items[0].code() == CODE
    saved = json.loads((tmp_path / "chronicles" / "Tale.json").read_text(encoding="utf-8"))
    assert set(saved["scripts"]["items"][0]) == {"id", "name", "enabled", "package"}  # references only
    gen(s, "send", "Go.")
    assert [n.content for n in s.scene.tree.path()][-2:] == ["Go. [in]", "ok [out]"]
    assert "Tale (chronicle)" in s.packages_view()["packages"][0]["used_by"]
