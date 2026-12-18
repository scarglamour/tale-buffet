"""World state upkeep at scene boundaries, beat tracking (docs/plans/2026-11-23-scene-upkeep.md, SPEC §20):
scene-start proposals, the outline as the user's beat list (2026-11-26), End scene card edits,
Redo summary, Export."""

import json

import pytest

from tale_buffet.chronicle import (
    Chronicle, WIEdit, apply_wi_edits, beats_from_text, end_scene, mark_beat, mark_done_up_to, new_chronicle,
    new_next_scene, outline_at, parse_beats, redo_ending, render_outline, set_outline, upkeep_hint,
)
from tale_buffet.chronicle_prompt import (
    DEFAULT_BEAT_MARKS, DEFAULT_SCENE_UPDATE_TEMPLATE, END_SCENE_WI_TRIMMED, build_end_scene_prompt,
    build_planning_prompt, build_scene_prompt, parse_scene_update, parse_wi_edits,
)
from tale_buffet.model import AuthorsNote, ModelError, WorldInfoEntry
from tale_buffet.prompt import Budget, PromptSettings
from tale_buffet.session import SessionError

from test_chronicle import PLAIN, ids, play
from test_chronicle_session import gen, started
from test_chronicle_scripts import logs, scripted
from test_session import chunk

OUTLINE = "Tonight:\n1. **Arrival** at the inn\n   - she is soaked\n2. The fight\n3. Sleep"


def scene_with_outline(outline=OUTLINE, *turns):
    c = new_chronicle("Inn", id_factory=ids())
    root = c.current
    root.context.outline = beats_from_text(outline)
    play(root, *(turns or [("user", "U1"), ("assistant", "A1"), ("user", "U2"), ("assistant", "A2")]))
    return c, root


def system(r):
    return r.messages[0]["content"]


def statuses(scene, node_id=None):
    return [b["status"] for b in outline_at(scene, node_id)]


# --------------------------------------------------------------------------- #
# B. The outline as the user's beat list
# --------------------------------------------------------------------------- #


def test_parse_beats_numbered_parens_bullets_multiline_and_bold_titles():
    beats = parse_beats(OUTLINE)
    assert [(b.n, b.title) for b in beats] == [(1, "Arrival"), (2, "The fight"), (3, "Sleep")]
    assert beats[0].text == "**Arrival** at the inn\n   - she is soaked"  # a sublist is text of its beat
    assert [b.title for b in parse_beats("1) One\n2) Two")] == ["One", "Two"]
    assert [b.title for b in parse_beats("- a\n  more of a\n* b")] == ["a", "b"]
    assert parse_beats("Just prose.\nNo list here.") is None
    assert parse_beats("**Bold** but not a list") is None


def test_text_becomes_beats_list_items_else_paragraphs():
    assert [b["text"] for b in beats_from_text(OUTLINE)] == [
        "**Arrival** at the inn\n   - she is soaked", "The fight", "Sleep"]
    assert beats_from_text("She arrives.\n\nThey fight.\n") == [
        {"text": "She arrives.", "status": "pending"}, {"text": "They fight.", "status": "pending"}]
    assert beats_from_text("  ") == []


def test_the_list_follows_the_path_undo_and_branches():
    c, root = scene_with_outline()
    t1, a1, t2, a2 = root.tree.path()
    mark_beat(root, a1.id, 1, "done")
    mark_beat(root, a2.id, 2, "skipped")
    assert statuses(root) == ["done", "skipped", "pending"]
    assert statuses(root, t2.id) == ["done", "pending", "pending"]  # Undo: back at T3
    assert statuses(root, root.tree.root) == ["pending"] * 3  # the scene's start
    root.tree.cursor = t2.id
    other = root.tree.append("assistant", "A2b", origin="generation")  # a sibling of A2
    assert statuses(root, other.id) == ["done", "pending", "pending"]
    # Each change stores the whole list on its turn; one equal to the inherited list stores nothing.
    assert a2.meta.beats == outline_at(root, a2.id) and t2.meta.beats is None
    mark_beat(root, other.id, 1, "pending")
    assert statuses(root, other.id) == ["pending"] * 3
    mark_beat(root, other.id, 1, "done")
    assert other.meta.beats is None
    with pytest.raises(ModelError):
        mark_beat(root, other.id, 1, "maybe")
    with pytest.raises(ModelError):
        mark_beat(root, other.id, 4, "done")


def test_the_user_edits_adds_and_removes_beats_from_a_turn_on():
    c, root = scene_with_outline("1. a\n2. b")
    t1, a1, t2, a2 = root.tree.path()
    set_outline(root, [{"text": "a, reworded", "status": "done"}, {"text": "c", "status": "pending"}], a1.id)
    assert [b["text"] for b in outline_at(root)] == ["a, reworded", "c"]  # A2 inherits A1's list
    assert [b["text"] for b in outline_at(root, t1.id)] == ["a", "b"]
    assert [b["text"] for b in root.context.outline] == ["a", "b"]  # the scene's start is unchanged
    fresh = new_chronicle("x", id_factory=ids()).current
    set_outline(fresh, [{"text": "only"}])  # no turns: the starting list
    assert fresh.context.outline == [{"text": "only", "status": "pending"}]


def test_done_up_to_here_skips_the_earlier_beats_not_done():
    c, root = scene_with_outline("1. a\n2. b\n3. c\n4. d")
    t1, a1, t2, a2 = root.tree.path()
    mark_beat(root, a1.id, 1, "done")
    mark_done_up_to(root, a2.id, 3)
    assert statuses(root) == ["done", "skipped", "done", "pending"]
    mark_done_up_to(root, a2.id, 1)  # done and skipped beats stay as they are
    assert statuses(root) == ["done", "skipped", "done", "pending"]
    with pytest.raises(ModelError):
        mark_done_up_to(root, a2.id, 5)


def test_lists_survive_a_round_trip():
    c, root = scene_with_outline()
    mark_beat(root, root.tree.cursor, 2, "done")
    back = Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))
    assert outline_at(back.current) == outline_at(root) and back.to_dict()["version"] == 3


def test_files_of_2026_11_25_convert_outline_text_and_marks():
    c, root = scene_with_outline("1. a\n2. b")
    t1, a1, t2, a2 = root.tree.path()
    d = json.loads(json.dumps(c.to_dict()))
    d["version"] = 2
    raw = d["scenes"][root.id]
    raw["context"]["outline"] = "1. a\n2. b"
    raw["tree"]["nodes"][a1.id]["meta"]["beats"] = {"1": "done"}
    raw["tree"]["nodes"][a2.id]["meta"]["beats"] = {"2": "skipped", "9": "done"}  # 9: past the outline
    back = Chronicle.from_dict(d)
    scene = back.current
    assert scene.context.outline == [{"text": "a", "status": "pending"}, {"text": "b", "status": "pending"}]
    assert statuses(scene, a1.id) == ["done", "pending"] and statuses(scene) == ["done", "skipped"]
    assert raw["context"]["outline"] == "1. a\n2. b"  # the caller's data is not changed


def test_files_before_version_3_convert_outline_deltas_of_next_scenes():
    c, root = scene_with_outline("1. a")
    nxt = end_scene(c, root.id, root.tree.cursor, "S.", "", id_factory=ids())
    nxt.context.outline = beats_from_text("x")
    d = json.loads(json.dumps(c.to_dict()))
    d["version"] = 1
    d["scenes"][root.id]["context"]["outline"] = "1. a"
    d["scenes"][nxt.id]["context_delta"] = {"set": [{"path": ["outline"], "value": "- x\n- y"}]}
    back = Chronicle.from_dict(d)
    assert [b["text"] for b in back.scene(nxt.id).context.outline] == ["x", "y"]


def test_play_prompt_shows_the_list_with_marks_and_only_the_first_pending_beat_is_next():
    c, root = scene_with_outline()
    mark_beat(root, root.tree.cursor, 1, "done")
    root.context.plot_essentials = "PE"
    sys = system(build_scene_prompt(c, root, root.tree.path(), settings=PromptSettings()))
    assert "1. **Arrival** at the inn [done]\n   - she is soaked\n2. The fight [next]\n3. Sleep" in sys
    assert sys.count("[next]") == 1
    assert "## SCENE OUTLINE (plan for this scene, with progress)" in sys
    assert sys.index("PE") < sys.index("## SCENE OUTLINE")  # still after Plot Essentials
    assert "Tonight:" not in sys  # text outside the list items is not a beat
    mark_beat(root, root.tree.cursor, 2, "skipped")
    sys = system(build_scene_prompt(c, root, root.tree.path(), settings=PLAIN))
    assert "2. The fight " + DEFAULT_BEAT_MARKS["skipped"] in sys and "3. Sleep [next]" in sys
    # Retry builds from the turn before: that turn's list.
    sys = system(build_scene_prompt(c, root, root.tree.path()[:-1], settings=PLAIN))
    assert "1. **Arrival** at the inn [next]" in sys


def test_an_empty_list_sends_no_outline():
    c, root = scene_with_outline("")
    assert "SCENE OUTLINE" not in system(build_scene_prompt(c, root, root.tree.path(), settings=PromptSettings()))


def test_render_outline():
    beats = [{"text": "a", "status": "pending"}, {"text": "b\n  more", "status": "pending"}]
    assert render_outline(beats) == "1. a\n2. b\n  more"
    assert render_outline(beats, DEFAULT_BEAT_MARKS) == "1. a [next]\n2. b\n  more"


def test_plan_reference_shows_the_previous_list_at_the_ending():
    c, root = scene_with_outline()
    mark_beat(root, root.tree.cursor, 1, "done")
    mark_beat(root, root.tree.cursor, 2, "skipped")
    nxt = end_scene(c, root.id, root.tree.cursor, "S.", "", id_factory=ids())
    later = root.tree.append("user", "after", origin="input")  # past the ending
    mark_beat(root, later.id, 3, "done")
    nxt.context.outline = beats_from_text("- new one")
    ref = build_planning_prompt(c, nxt, []).messages[1]["content"]
    assert "## PREVIOUS SCENE'S OUTLINE" in ref
    assert "2. The fight " + DEFAULT_BEAT_MARKS["skipped"] in ref and "3. Sleep [next]" in ref
    assert "## CURRENT OUTLINE DRAFT\n1. new one\n" in ref  # not played yet: no marks
    assert [b["status"] for b in root.endings[nxt.parent["leaf"]].beats] == ["done", "skipped", "pending"]


def test_session_outline_route_marks_and_view(tmp_path):
    s, fake = started(tmp_path)
    g = lambda: s.view()["chronicle"]["guard"]  # noqa: E731
    s.set_scene_outline(s.scene.id, text="Plan:\n1. **One** here\n2. Two", guard=g())
    v = s.view()["chronicle"]["scene"]
    assert v["beats_at_turn"] is None and [(b["n"], b["title"], b["status"]) for b in v["beats"]] == [
        (1, "One", "pending"), (2, "Two", "pending")]
    s.set_scene_outline(s.scene.id, text="- Three", how="append")
    assert [b["title"] for b in s.view()["chronicle"]["scene"]["beats"]] == ["One", "Two", "Three"]
    s.mark_beat(s.scene.id, 3, "skipped")  # before play: the starting list
    assert s.scene.context.outline[2]["status"] == "skipped"
    # A context save from the page (no outline in it) leaves the list.
    s.update_scene(s.scene.id, context={"plot_essentials": "PE"})
    assert len(s.scene.context.outline) == 3
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    s.mark_beat(s.scene.id, 1, "done", guard=g())
    assert s.view()["chronicle"]["scene"]["beats_at_turn"] == 2 and s.scene.context.outline[0]["status"] == "pending"
    gen(s, "send", "On.")
    assert "1. **One** here [done]\n2. Two [next]\n3. Three [skipped" in fake.requests[-1]["messages"][0]["content"]
    s.set_scene_outline(s.scene.id, [{"text": "Two", "status": "done"}])
    assert [b["text"] for b in s.view()["chronicle"]["scene"]["beats"]] == ["Two"]
    s.undo()
    s.undo()
    assert [b["status"] for b in s.view()["chronicle"]["scene"]["beats"]] == ["done", "pending", "skipped"]
    with pytest.raises(SessionError):
        s.set_scene_outline(s.scene.id, text="x", how="sideways")


def test_the_context_hook_text_has_the_marked_list(tmp_path):
    s, fake = scripted(tmp_path, context="log(text);")
    s.set_scene_outline(s.scene.id, text="1. One\n2. Two")
    s.set_scene_tab("play")
    s.chronicle.scripts.enabled = False
    gen(s, "send", "Go.")
    s.mark_beat(s.scene.id, 1, "done")
    s.chronicle.scripts.enabled = True
    gen(s, "send", "On.")
    assert "1. One [done]\n2. Two [next]" in logs(s, "context")[0]


# --------------------------------------------------------------------------- #
# A. Scene start: the hint and Propose updates
# --------------------------------------------------------------------------- #


def ended_once(tmp_path, pe="Tonight's state.", an="Slow, rainy."):
    s, fake = started(tmp_path)
    s.update_scene(s.scene.id, context={"plot_essentials": pe, "authors_note": {"text": an}})
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    first = s.scene
    s.accept_end_scene(first.id, first.tree.cursor, "It rained.", "")
    return s, fake, first


def test_the_hint_shows_only_on_an_unplayed_next_scene_with_the_parents_fields(tmp_path):
    s, fake, first = ended_once(tmp_path)
    c = s.chronicle
    assert not upkeep_hint(c, first)  # the root scene
    assert s.view()["chronicle"]["scene"]["upkeep_hint"]
    s.update_scene(s.scene.id, context={**s.scene.context.to_dict(), "plot_essentials": "The next day."})
    assert not s.view()["chronicle"]["scene"]["upkeep_hint"]
    s.update_scene(s.scene.id, context={**s.scene.context.to_dict(), "plot_essentials": "Tonight's state."})
    assert s.view()["chronicle"]["scene"]["upkeep_hint"]
    s.dismiss_upkeep_hint(s.scene.id)
    assert not s.view()["chronicle"]["scene"]["upkeep_hint"]
    back = Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))
    assert back.current.upkeep_hint_dismissed and not back.scene(first.id).upkeep_hint_dismissed
    # A scene with story turns has no hint.
    other = s.chronicle.scene(s.new_next_scene(first.id, first.tree.cursor, "Other"))
    assert upkeep_hint(c, other)
    play(other, ("user", "x"))
    assert not upkeep_hint(c, other)


def test_propose_updates_request_parsing_and_nothing_added_to_planning(tmp_path):
    s, fake, first = ended_once(tmp_path)
    gen(s, "send", "Make it the following day.")
    planning_before = [n.content for n in s.scene.planning.path()]
    fake.scripts.append([chunk("## Plot Essentials\nThe following day.\n\n### Author's note\nBright, brisk.",
                               finish="stop")])
    done = gen(s, "scene_update")[-1]
    msgs = fake.requests[-1]["messages"]
    assert msgs[-1]["role"] == "user" and msgs[-1]["content"].endswith(DEFAULT_SCENE_UPDATE_TEMPLATE)
    assert "Make it the following day." in msgs[-3]["content"]  # after the planning turns
    assert done["scene_update"]["proposed"] == {"plot_essentials": "The following day.", "authors_note": "Bright, brisk."}
    assert done["scene_update"]["current"] == {"plot_essentials": "Tonight's state.", "authors_note": "Slow, rainy."}
    assert [n.content for n in s.scene.planning.path()] == planning_before  # not a planning turn
    assert s.scene.context.plot_essentials == "Tonight's state."  # nothing until Accept
    assert s.last_record["action"] == "scene_update" and s.last_record["part"] == "scene_update"


def test_propose_updates_works_from_play_and_a_reply_without_sections_changes_nothing(tmp_path):
    s, fake, first = ended_once(tmp_path)
    s.set_scene_tab("play")
    fake.scripts.append([chunk("Sure, sounds good.", finish="stop")])
    done = gen(s, "scene_update")[-1]
    assert done["status"] == "empty" and "scene_update" not in done
    assert s.scene.tree.path() == [] and s.scene.planning.path() == []


def test_parse_scene_update_missing_section_is_no_change():
    assert parse_scene_update("# PLOT ESSENTIALS\nNew.") == {"plot_essentials": "New.", "authors_note": None}
    assert parse_scene_update("no headings") == {"plot_essentials": None, "authors_note": None}


def test_accepting_one_field_is_one_scene_update(tmp_path):
    s, fake, first = ended_once(tmp_path)
    ctx = s.scene.context.to_dict()
    ctx["plot_essentials"] = "The following day."
    s.update_scene(s.scene.id, context=ctx, guard=s.view()["chronicle"]["guard"])
    assert s.scene.context.plot_essentials == "The following day." and s.scene.context.authors_note.text == "Slow, rainy."


# --------------------------------------------------------------------------- #
# C. End scene: the cards in the request, card edits, Accept
# --------------------------------------------------------------------------- #


def cards():
    return [WorldInfoEntry(id="c1", title="Mara", keys=["Mara"], content="A smuggler."),
            WorldInfoEntry(id="c2", title="Dock", keys=["dock"], content="Wet."),
            WorldInfoEntry(id="c3", title="Old", keys=["old"], content="Gone.", enabled=False)]


def test_end_scene_request_has_all_enabled_user_cards_before_the_template():
    c, root = scene_with_outline()
    root.context.world_info = cards()
    r = build_end_scene_prompt(c, root, root.tree.cursor, settings=PLAIN)
    last = r.messages[-1]["content"]
    assert "## WORLD INFO (current cards)\n### Card: Mara\nKeys: Mara\nA smuggler.\n\n### Card: Dock" in last
    assert "Old" not in last and last.index("### Card: Dock") < last.index("[OOC")
    assert r.spans_for("end_scene_wi") and END_SCENE_WI_TRIMMED not in r.warnings


def test_end_scene_over_budget_sends_only_the_triggered_cards():
    c, root = scene_with_outline()
    root.context.world_info = cards() + [
        WorldInfoEntry(id=f"x{i}", title=f"Filler {i}", keys=[f"zz{i}"], content="lorem " * 200) for i in range(6)]
    root.tree.append("user", "Mara looks around.", origin="input")
    r = build_end_scene_prompt(c, root, root.tree.cursor, budget=Budget(2000, 200), settings=PLAIN)
    last = r.messages[-1]["content"]
    assert END_SCENE_WI_TRIMMED in r.warnings
    assert "### Card: Mara" in last and "Filler" not in last and "only those the scene mentions" in last


def test_parse_wi_edits_new_changed_remove_unmatched_and_leftover():
    text = ("Some notes first.\n"
            "### Card: Mara (changed)\nKeys: Mara, the smuggler\nA broke smuggler.\n\n"
            "### Card: Tessa (new)\nKeys: Tessa\nOwns the deli.\n\n"
            "### Card: Nobody (changed)\nKeys: nobody\nNew after all.\n\n"
            "### Card: dock (remove)\n\n"
            "### Card: Ghost (remove)\n")
    edits, leftover = parse_wi_edits(text, cards())
    assert [(e.kind, e.title, e.card_id) for e in edits] == [
        ("changed", "Mara", "c1"), ("new", "Tessa", None), ("new", "Nobody", None), ("remove", "Dock", "c2")]
    assert edits[0].keys == ["Mara", "the smuggler"] and edits[0].content == "A broke smuggler."
    assert "Some notes first." in leftover and "Ghost" in leftover
    assert parse_wi_edits("None.", cards()) == ([], "")
    assert parse_wi_edits("- Tessa: owns the deli", cards()) == ([], "- Tessa: owns the deli")


def test_accept_applies_only_the_checked_edits_to_the_next_scene():
    c, root = scene_with_outline()
    root.context.world_info = cards()
    edits = [WIEdit("changed", "Mara", ["Mara"], "Broke now.", "c1"), WIEdit("new", "Tessa", ["Tessa"], "Deli."),
             WIEdit("remove", "Dock", [], "", "c2")]
    nxt = end_scene(c, root.id, root.tree.cursor, "S.", "", wi_edits=edits, id_factory=ids(), card_now=lambda: "T")
    by = {e.title: e for e in nxt.context.world_info}
    assert by["Mara"].id == "c1" and by["Mara"].content == "Broke now." and by["Mara"].updated_at == "T"
    assert by["Tessa"].content == "Deli." and by["Tessa"].id not in {"c1", "c2", "c3"}
    assert by["Dock"].enabled is False
    assert [e.content for e in root.context.world_info] == ["A smuggler.", "Wet.", "Gone."]  # never the ended scene
    assert root.context.world_info[1].enabled
    ending = root.endings[root.tree.cursor]
    assert [e.kind for e in ending.wi_edits] == ["changed", "new", "remove"] and len(ending.beats) == 3
    back = Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))
    assert back.scene(root.id).endings[root.tree.cursor].wi_edits[0].card_id == "c1"
    assert [e.title for e in back.scene(nxt.id).context.world_info] == ["Mara", "Dock", "Old", "Tessa"]


def test_new_next_scene_from_an_ending_applies_the_stored_edits_it_is_given():
    c, root = scene_with_outline()
    root.context.world_info = cards()
    edits = [WIEdit("new", "Tessa", ["Tessa"], "Deli.")]
    end_scene(c, root.id, root.tree.cursor, "S.", "", wi_edits=edits, id_factory=ids())
    again = new_next_scene(c, root.id, root.tree.cursor, wi_edits=root.endings[root.tree.cursor].wi_edits,
                           id_factory=ids())
    plain = new_next_scene(c, root.id, root.tree.cursor, id_factory=ids())
    assert [e.title for e in again.context.world_info][-1] == "Tessa"
    assert "Tessa" not in [e.title for e in plain.context.world_info]


def test_end_scene_in_the_session_returns_card_edits_and_beats(tmp_path):
    s, fake = started(tmp_path)
    s.update_scene(s.scene.id, context={"outline": "1. Meet\n2. Leave", "world_info": [
        {"id": "c1", "title": "Tessa", "keys": ["Tessa"], "content": "Owns the deli."}]})
    s.set_scene_tab("play")
    gen(s, "send", "I meet Tessa.")
    s.mark_beat(s.scene.id, 1, "done")
    fake.scripts.append([chunk("## Summary\nThey met.\n## World Info changes\n### Card: Tessa (changed)\n"
                               "Keys: Tessa\nOwns the deli; likes Sam.", finish="stop")])
    r = gen(s, "end_scene")[-1]["end_scene"]
    assert "### Card: Tessa\nKeys: Tessa\nOwns the deli." in fake.requests[-1]["messages"][-1]["content"]
    assert r["wi_edits"] == [{"kind": "changed", "title": "Tessa", "keys": ["Tessa"], "content": "Owns the deli; likes Sam.",
                              "card_id": "c1", "current": {"title": "Tessa", "keys": ["Tessa"], "content": "Owns the deli."}}]
    assert r["beats"][0]["status"] == "done" and r["wi_suggestions"] == "" and not r["redo"]
    first = s.scene
    s.accept_end_scene(first.id, r["leaf"], r["summary"], "", wi_edits=[{k: v for k, v in r["wi_edits"][0].items()
                                                                          if k != "current"}])
    assert s.scene.context.world_info[0].content == "Owns the deli; likes Sam."
    assert first.context.world_info[0].content == "Owns the deli."


# --------------------------------------------------------------------------- #
# D. Redo summary
# --------------------------------------------------------------------------- #


def two_next_scenes():
    c, root = scene_with_outline()
    root.context.summary = "Earlier."
    leaf = root.tree.cursor
    a = end_scene(c, root.id, leaf, "Old summary.", "notes", "A", id_factory=ids())
    b = new_next_scene(c, root.id, leaf, "B", id_factory=ids())
    b.context.world_info.append(WorldInfoEntry(id="b1", title="Own", content="B's own."))
    return c, root, leaf, a, b


def test_redo_with_next_scenes_makes_a_version_and_a_sibling_scene_and_changes_no_scene():
    """2026-11-30: next scenes already started from the ending never change."""
    c, root, leaf, a, b = two_next_scenes()
    before = {s.id: s.context.to_dict() for s in (a, b)}
    new = redo_ending(c, root.id, leaf, "New summary.", "", [WIEdit("new", "T", [], "x")], "C", id_factory=ids())
    assert {s.id: s.context.to_dict() for s in (a, b)} == before
    e = root.endings[leaf]
    assert e.summary == "New summary." and e.wi_edits[0].title == "T" and e.beats
    assert [v.summary for v in e.versions] == ["Old summary."] and e.latest == 1
    assert new.title == "C" and new.parent == {"scene": root.id, "leaf": leaf, "version": 1}
    assert new.context.summary == "Earlier.\n\n[Scene 1]\nNew summary." and "T" in [x.title for x in new.context.world_info]
    assert e.version(a.parent.get("version", 0)).summary == "Old summary."  # what A and B started from
    back = Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))
    assert back.scenes[root.id].endings[leaf].versions[0].summary == "Old summary."
    assert back.scenes[new.id].parent["version"] == 1 and "version" not in back.scenes[a.id].parent
    # New next scene (no model call) starts from the latest version.
    d = new_next_scene(c, root.id, leaf, "D", id_factory=ids())
    assert d.parent["version"] == 1 and d.context.summary.endswith("New summary.")


def test_redo_without_next_scenes_replaces_the_ending_in_place():
    c, root, leaf, a, b = two_next_scenes()
    for sid in (a.id, b.id):
        del c.scenes[sid]
    assert redo_ending(c, root.id, leaf, "New.", "", ()) is None
    e = root.endings[leaf]
    assert e.summary == "New." and e.versions == [] and len(c.scenes) == 1


def test_redo_summary_in_the_session_from_the_next_scenes_plan(tmp_path):
    s, fake, first = ended_once(tmp_path)
    second = s.scene
    leaf = second.parent["leaf"]
    with pytest.raises(SessionError):
        gen(s, "redo_summary", node_id=first.tree.root, scene_id=first.id)
    fake.scripts.append([chunk("## Summary\nIt poured.\n## World Info changes\nNone.", finish="stop")])
    r = gen(s, "redo_summary", node_id=leaf, scene_id=first.id)[-1]["end_scene"]
    assert r["redo"] and r["summary"] == "It poured." and r["next"] == [{"id": second.id, "title": second.title}]
    assert first.endings[leaf].summary == "It rained."  # nothing until Accept
    new = s.accept_redo_summary(first.id, leaf, r["summary"], "", [], "Scene 2b")
    assert second.context.summary == "[Scene 1]\nIt rained."  # the scene already started stays as it is
    assert s.scene.id == new and s.scene.title == "Scene 2b" and s.scene.context.summary == "[Scene 1]\nIt poured."
    assert first.endings[leaf].summary == "It poured."
    s.open_scene(second.id)  # the Plan panel shows the version each scene started from
    assert s.view()["chronicle"]["scene"]["started_from"]["summary"] == "It rained."
    s.open_scene(new)
    assert s.view()["chronicle"]["scene"]["started_from"]["summary"] == "It poured."
    text = s.export_chronicle_text()["text"]
    assert "It poured." in text[text.index("### Scene ended"):]
    s.open_scene(second.id)
    text = s.export_chronicle_text()["text"]
    assert "It rained." in text[text.index("### Scene ended"):]


# --------------------------------------------------------------------------- #
# E. Export for discussion
# --------------------------------------------------------------------------- #


def test_export_unchanged_lines_default_titles_and_beat_marks(tmp_path):
    s, fake, first = ended_once(tmp_path)
    second = s.scene
    s.update_scene(second.id, context={**second.context.to_dict(), "outline": "1. Wake\n2. Walk"})
    s.set_scene_tab("play")
    gen(s, "send", "I wake.")
    s.mark_beat(second.id, 1, "done")
    text = s.export_chronicle_text()["text"]
    assert "## Scene 1 · Co-author" in text and "## Scene 2 · Co-author · from S1·T2" in text
    scene2 = text[text.index("## Scene 2"):]
    assert "Plot Essentials: unchanged from S1" in scene2 and "Author's Note: unchanged from S1" in scene2
    assert "### Outline (changed)\n1. Wake [done]\n2. Walk [next]" in scene2


def test_export_ending_lists_beats_and_applied_edits(tmp_path):
    s, fake = started(tmp_path)
    s.update_scene(s.scene.id, context={"outline": "1. Meet\n2. Leave"})
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    s.mark_beat(s.scene.id, 2, "skipped")
    first = s.scene
    s.accept_end_scene(first.id, first.tree.cursor, "Done.", "",
                       wi_edits=[{"kind": "new", "title": "Tessa", "keys": ["Tessa"], "content": "Owns the deli."}])
    s.open_scene(first.id)
    text = s.export_chronicle_text({"kind": "scene"})["text"]
    ended = text[text.index("### Scene ended"):]
    assert "**Beats:**\n1. Meet — pending\n2. Leave — skipped" in ended
    assert "- Tessa (new) · keys: Tessa\n  Owns the deli." in ended
    short = s.export_chronicle_text({"kind": "scene"}, {"metadata": False})["text"]
    assert "- Tessa (new)\n" in short and "Owns the deli." not in short[short.index("### Scene ended"):]


def test_http_routes_for_beats_hint_and_redo(tmp_path):
    from fastapi.testclient import TestClient
    from tale_buffet.server import create_app

    s, fake, first = ended_once(tmp_path)
    client = TestClient(create_app(s))
    assert client.post("/api/scene/hint_dismiss", json={"id": s.scene.id}).json()["chronicle"]["scene"]["upkeep_hint"] is False
    leaf = s.scene.parent["leaf"]
    r = client.post("/api/scene/redo_summary", json={"scene": first.id, "leaf": leaf, "summary": "New.",
                                                      "next_title": "Again"}).json()
    assert r["scene"] == s.scene.id and s.scene.title == "Again"
    s.open_scene(first.id)
    s.update_scene(first.id, context={**first.context.to_dict(), "outline": "- a"})
    # The ending has a next scene: its beats are fixed (section 20, 2026-11-29).
    r = client.post("/api/scene/beat", json={"scene": first.id, "n": 1, "status": "done", "node_id": leaf})
    assert r.status_code == 409 and "New branch here" in r.json()["error"]
    assert first.tree.nodes[leaf].meta.beats is None
    s.new_branch("", leaf)  # forked at the ending: a new turn after it is not fixed
    gen(s, "send", "More.")
    v = client.post("/api/scene/beat", json={"scene": first.id, "n": 1, "status": "done"}).json()
    assert first.tree.cursor_node.meta.beats == [{"text": "a", "status": "done"}]
    assert v["chronicle"]["scene"]["beats"][0]["status"] == "done"


def test_dialog_requests_say_when_thinking_hit_the_output_limit(tmp_path):
    s, fake, first = ended_once(tmp_path)
    fake.scripts.append([chunk(reasoning="Let me draft it. " * 50), chunk(finish="length")])
    done = gen(s, "scene_update")[-1]
    assert done["status"] == "empty" and done["error"].startswith("The model used all its output on reasoning")
    s.set_scene_tab("play")
    fake.scripts.append([chunk(reasoning="Hmm.", finish="stop")])
    done = gen(s, "redo_summary", node_id=s.scene.parent["leaf"], scene_id=first.id)[-1]
    assert "only thinking, no reply" in done["error"] and first.endings[s.scene.parent["leaf"]].summary == "It rained."


def test_http_done_up_to_here(tmp_path):
    from fastapi.testclient import TestClient
    from tale_buffet.server import create_app

    s, fake = started(tmp_path)
    s.update_scene(s.scene.id, context={"outline": "1. a\n2. b"})
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    v = TestClient(create_app(s)).post("/api/scene/beat", json={"scene": s.scene.id, "n": 2, "up_to": True}).json()
    assert [b["status"] for b in v["chronicle"]["scene"]["beats"]] == ["skipped", "done"]
