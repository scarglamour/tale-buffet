"""Scene start snapshots (docs/plans/2026-11-30-scene-start-snapshots.md;
SPEC section 20): each chronicle scene keeps one copy of its world state from
just before its first Play turn, and Scene start… restores the checked parts."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.chronicle import Chronicle, from_tale
from tale_buffet.model import ModelError, WorldInfoEntry
from tale_buffet.server import create_app
from tale_buffet.session import SessionError
from tale_buffet.tale import Tale

from test_chronicle_session import gen, started


def cards():
    return [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="Tessa runs the deli."),
            WorldInfoEntry(id="w2", title="Van", keys=["van"], content="A blue van.")]


def planned(tmp_path):
    s, fake = started(tmp_path)
    sc = s.scene
    sc.context.plot_essentials = "One shop."
    sc.context.world_info = cards()
    s.chronicle.instructions = "Narrate."
    gen(s, "send", "Let's plan.")  # a Plan turn takes no snapshot
    assert sc.start is None
    s.set_scene_tab("play")
    return s, fake, sc


def reload(s):
    return Chronicle.from_dict(json.loads(json.dumps(s.chronicle.to_dict())))


def test_the_snapshot_is_taken_at_the_first_play_turn_and_never_updated(tmp_path):
    s, fake, sc = planned(tmp_path)
    gen(s, "send", "Open.")
    st = sc.start
    assert st is not None and st.turn == 1 and st.created and st.instructions == "Narrate."
    assert st.context.plot_essentials == "One shop." and [c.id for c in st.context.world_info] == ["w1", "w2"]
    sc.context.plot_essentials = "Two shops."
    gen(s, "send", "More.")
    assert sc.start is st and sc.start.context.plot_essentials == "One shop."
    assert s.view()["chronicle"]["scene"]["start"] == {"turn": 1, "created": st.created}


def test_the_snapshot_is_a_small_delta_in_the_file_and_round_trips(tmp_path):
    s, fake, sc = planned(tmp_path)
    gen(s, "send", "Open.")
    raw = s.chronicle.to_dict()["scenes"][sc.id]["start"]
    assert raw["delta"] == {} and "instructions" not in raw
    sc.context.plot_essentials = "Two shops."
    s.chronicle.instructions = "Narrate tersely."
    raw = s.chronicle.to_dict()["scenes"][sc.id]["start"]
    assert raw["instructions"] == "Narrate." and raw["delta"]["set"]
    back = reload(s).scenes[sc.id].start
    assert back.context.plot_essentials == "One shop." and back.instructions == "Narrate." and back.turn == 1
    bad = s.chronicle.to_dict()
    bad["scenes"][sc.id]["start"]["turn"] = 0
    with pytest.raises(ModelError, match=f"scene {sc.id}.start.turn"):
        Chronicle.from_dict(bad)


def test_a_scene_with_turns_but_no_snapshot_gets_it_at_the_next_play_turn(tmp_path):
    s, fake = started(tmp_path)
    tale = Tale(title="Deli")
    for i in range(3):
        tale.tree.append("user" if i % 2 == 0 else "assistant", f"T{i}", origin="input")
    chron, _ = from_tale(tale)
    s.import_chronicle(chron.to_dict())
    scene = s.scene
    assert scene.start is None and s.view()["chronicle"]["scene"]["start"] is None
    with pytest.raises(SessionError, match="no start snapshot"):
        s.scene_start_view(scene.id)
    gen(s, "send", "Go on.")
    assert scene.start.turn == 4  # as at T4: the turn about to be added


def test_the_view_lists_only_differences_and_restore_changes_only_the_checked_items(tmp_path):
    s, fake, sc = planned(tmp_path)
    gen(s, "send", "Open.")
    guard = s.view()["chronicle"]["guard"]
    sc.context.plot_essentials = "Two shops."
    sc.context.summary = "Edited summary."
    s.chronicle.instructions = "Narrate tersely."
    sc.context.world_info = [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="Tessa sold it."),
                             WorldInfoEntry(id="w3", title="Bell", keys=["bell"], content="A bell.")]
    v = s.scene_start_view(sc.id)
    assert {f["key"] for f in v["fields"]} == {"instructions", "plot_essentials", "summary"}
    assert {c["id"]: c["status"] for c in v["cards"]} == {"w1": "changed", "w2": "deleted", "w3": "added"}
    s.restore_scene_start(sc.id, ["plot_essentials", "instructions"], ["w2"], [], guard=guard)
    assert sc.context.plot_essentials == "One shop." and s.chronicle.instructions == "Narrate."
    assert sc.context.summary == "Edited summary."  # not checked
    got = {c.id: c for c in sc.context.world_info}
    assert set(got) == {"w1", "w2", "w3"} and got["w1"].content == "Tessa sold it." and got["w2"].updated_at
    s.restore_scene_start(sc.id, [], ["w1"], ["w3"], guard=guard)
    assert {c.id: c.content for c in sc.context.world_info} == {"w1": "Tessa runs the deli.", "w2": "A blue van."}
    assert {c["id"] for c in s.scene_start_view(sc.id)["cards"]} == set()
    with pytest.raises(SessionError, match="only cards added since"):
        s.restore_scene_start(sc.id, [], [], ["w1"], guard=guard)
    with pytest.raises(SessionError, match="unknown field"):
        s.restore_scene_start(sc.id, ["title"], guard=guard)


def test_the_outline_goes_to_the_cursor_and_is_refused_on_a_fixed_path(tmp_path):
    s, fake, sc = planned(tmp_path)
    s.set_scene_outline(sc.id, [{"text": "Meet", "status": "pending"}])
    gen(s, "send", "Open.")
    s.mark_beat(sc.id, 1, "done")
    v = s.scene_start_view(sc.id)
    (row,) = [f for f in v["fields"] if f["key"] == "outline"]
    assert row["start"][0]["status"] == "pending" and row["now"][0]["status"] == "done" and row["fixed"] is None
    s.restore_scene_start(sc.id, ["outline"])
    assert s.view()["chronicle"]["scene"]["beats"][0]["status"] == "pending"
    s.mark_beat(sc.id, 1, "done")
    s.accept_end_scene(sc.id, sc.tree.cursor, "Done.")
    s.open_scene(sc.id)
    sc.context.plot_essentials = "Changed."
    with pytest.raises(SessionError, match="This path has next scenes") as e:
        s.restore_scene_start(sc.id, ["outline", "plot_essentials"])
    assert e.value.status == 409 and sc.context.plot_essentials == "Changed."  # nothing changed
    s.restore_scene_start(sc.id, ["plot_essentials"])  # the scene's own fields stay editable there
    assert sc.context.plot_essentials == "One shop."


def test_a_value_a_summary_sets_is_marked_and_still_shows_the_summarys_version(tmp_path):
    s, fake, sc = planned(tmp_path)
    for i in range(4):
        gen(s, "send", f"Turn {i}: " + "words " * 30)
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "S.", [], plot_essentials="Two shops (summary).")
    sc.context.plot_essentials = "One shop, edited."
    (row,) = [f for f in s.scene_start_view(sc.id)["fields"] if f["key"] == "plot_essentials"]
    assert row["layered"] is True
    s.restore_scene_start(sc.id, ["plot_essentials"])
    assert sc.context.plot_essentials == "One shop."
    assert s.view()["chronicle"]["scene"]["context"]["plot_essentials"] == "Two shops (summary)."


def test_http_scene_start_routes(tmp_path):
    s, fake, sc = planned(tmp_path)
    c = TestClient(create_app(s))
    assert c.post("/api/scene/start", json={"scene": sc.id}).status_code == 404
    gen(s, "send", "Open.")
    sc.context.plot_essentials = "Two shops."
    v = c.post("/api/scene/start", json={"scene": sc.id}).json()
    assert [f["key"] for f in v["fields"]] == ["plot_essentials"] and v["turn"] == 1
    r = c.post("/api/scene/start/restore", json={"scene": sc.id, "fields": ["plot_essentials"],
                                                 "guard": s.view()["chronicle"]["guard"]})
    assert r.status_code == 200 and r.json()["chronicle"]["scene"]["context"]["plot_essentials"] == "One shop."
