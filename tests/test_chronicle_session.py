"""Chronicles in the session and over HTTP (SPEC §20)."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.appstate import AppState
from tale_buffet.chat import Chat
from tale_buffet.chronicle import Chronicle
from tale_buffet.logs import GenerationLog, read_log
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import JsonFileStore

from test_session import PROFILE, FakeClient, chunk, collect, run

END_REPLY = "## Summary\nThey met at the deli.\n\n## World Info changes\n- Tessa: owns the deli"


def make(tmp_path):
    fake = FakeClient(PROFILE)
    s = Session(
        [PROFILE], client_factory=lambda p: fake,
        store=JsonFileStore(tmp_path / "tales"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
        chronicle_store=JsonFileStore(tmp_path / "chronicles", Chronicle.from_dict, "chronicle"),
        app_state=AppState(tmp_path / "app_state.json"),
        log=GenerationLog(tmp_path / "logs"), write_logs=True,
    )
    s.configure(model="alpha-7b")
    return s, fake


def started(tmp_path, title="Deli nights"):
    s, fake = make(tmp_path)
    s.new_chronicle(title)
    return s, fake


def gen(s, action="send", text="", **kw):
    return run(collect(s.generate(action, text, **kw)))


def test_plan_and_play_turns_go_to_their_own_trees(tmp_path):
    s, fake = started(tmp_path)
    assert s.view_mode == "chronicle" and s.scene.tab == "plan" and s.chronicle_name == "Deli nights"
    gen(s, "send", "What should happen?")
    assert [n.content for n in s.scene.planning.path()] == ["What should happen?", "ok"]
    assert fake.requests[-1]["messages"][0]["content"].startswith("You are helping the user plan")
    with pytest.raises(SessionError, match="Type a message"):
        gen(s, "send", "")
    s.set_scene_tab("play")
    assert s.view()["turns"] == []
    fake.scripts.append([chunk("The bell rings.", finish="stop")])
    gen(s, "send", "", direction="Open on the bell.")
    (reply,) = s.scene.tree.path()
    assert reply.content == "The bell rings." and reply.meta.direction == "Open on the bell."
    assert "[Begin the scene.]" in fake.requests[-1]["messages"][-1]["content"]
    saved = json.loads((tmp_path / "chronicles" / "Deli nights.json").read_text(encoding="utf-8"))
    assert saved["scenes"][s.scene.id]["tab"] == "play" and len(saved["scenes"][s.scene.id]["tree"]["nodes"]) == 2


def test_end_scene_then_accept_opens_the_next_scenes_plan(tmp_path):
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    gen(s, "send", "I open the deli.")
    first = s.scene
    leaf = first.tree.cursor
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    events = gen(s, "end_scene")
    done = events[-1]
    assert done["status"] == "completed" and done["end_scene"]["summary"] == "They met at the deli."
    assert done["end_scene"]["wi_suggestions"] == "- Tessa: owns the deli" and done["end_scene"]["leaf"] == leaf
    assert "[OOC" in fake.requests[-1]["messages"][-1]["content"]
    assert first.endings == {} and len(first.tree.path()) == 2  # nothing stored before Accept
    new_id = s.accept_end_scene(first.id, leaf, "They met.", "- Tessa", "At the docks", guard=s.view()["chronicle"]["guard"])
    assert s.scene.id == new_id and s.scene.tab == "plan" and s.scene.title == "At the docks"
    assert s.scene.context.summary == "[Scene 1]\nThey met." and first.status == "finished"
    v = s.view()["chronicle"]
    assert [r["title"] for r in v["scenes"]] == ["Scene 1", "At the docks"] and v["scenes"][1]["from_turn"] == 2
    assert v["scene"]["started_from"]["wi_suggestions"] == "- Tessa"
    with pytest.raises(SessionError, match="already ends"):
        s.open_scene(first.id)
        s.set_scene_tab("play")
        gen(s, "end_scene", node_id=leaf)
    other = s.new_next_scene(first.id, leaf, "Elsewhere")
    assert s.scene.id == other and len(s.chronicle.children_of(first.id, leaf)) == 2


def test_cancel_stores_nothing_and_a_failed_end_scene_changes_nothing(tmp_path):
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    before = json.dumps(s.chronicle.to_dict(), sort_keys=True)
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    gen(s, "end_scene")  # the page shows the result; Cancel simply never accepts
    fake.scripts.append(Exception("boom"))
    with pytest.raises(Exception):
        gen(s, "end_scene")
    assert json.dumps(s.chronicle.to_dict(), sort_keys=True) == before


def test_logs_go_to_the_chronicles_folder_with_scene_and_part(tmp_path):
    s, fake = started(tmp_path)
    gen(s, "send", "Plan with me.")
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    (path,) = (tmp_path / "logs" / "chronicles" / "Deli nights").glob("*.jsonl")
    records = read_log(path)
    assert [r["part"] for r in records] == ["plan", "play"]
    assert all(r["chronicle"] == "Deli nights" and r["scene"] == s.scene.id for r in records)


def test_deleting_an_ending_turn_is_refused_in_play(tmp_path):
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    first, leaf = s.scene, s.scene.tree.cursor
    s.accept_end_scene(first.id, leaf, "Done.", "")
    s.open_scene(first.id)
    with pytest.raises(SessionError, match="scene ends"):
        s.delete(first.tree.path()[0].id)


def test_stale_page_guard_refuses_a_save_from_another_chronicle(tmp_path):
    s, fake = started(tmp_path)
    guard = s.view()["chronicle"]["guard"]
    s.new_chronicle("Another")
    with pytest.raises(SessionError, match="out of date") as e:
        s.update_scene(s.scene.id, context={"summary": "from the old page"}, guard=guard)
    assert e.value.status == 409 and s.scene.context.summary == ""
    s.update_scene(s.scene.id, mode="player", context={"summary": "ok"}, guard=s.view()["chronicle"]["guard"])
    assert s.scene.mode == "player" and s.scene.context.summary == "ok"


def test_restore_last_reopens_the_chronicle_and_title_renames_the_file(tmp_path):
    s, fake = started(tmp_path)
    s.update_chronicle(title="Harbour nights", instructions="Narrate.")
    assert s.chronicle_name == "Harbour nights" and (tmp_path / "chronicles" / "Harbour nights.json").exists()
    s.set_view("chronicle")
    t, _ = make(tmp_path)
    t.restore_last()
    assert t.view_mode == "chronicle" and t.chronicle_name == "Harbour nights" and t.chronicle.instructions == "Narrate."


def test_the_planning_prompt_is_one_for_all_chronicles(tmp_path):
    s, fake = started(tmp_path)
    s.update_chronicle(planning_prompt="Plan tersely.", guard=s.view()["chronicle"]["guard"])
    s.new_chronicle("Another")
    gen(s, "send", "Ideas?")
    assert fake.requests[-1]["messages"][0]["content"] == "Plan tersely."
    saved = tmp_path / "settings.json"  # Settings' planning_instructions (section 21)
    assert json.loads(saved.read_text(encoding="utf-8"))["values"]["planning_instructions"] == "Plan tersely."
    t, _ = make(tmp_path)
    assert t.view()["chronicle"]["planning_prompt"] == "Plan tersely."
    t.set_planning_prompt(t.view()["chronicle"]["default_planning_prompt"])  # Reset: nothing saved
    assert "planning_instructions" not in json.loads(saved.read_text(encoding="utf-8"))["values"]


def test_each_view_keeps_its_own_settings(tmp_path):
    s, fake = started(tmp_path)
    s.configure(max_tokens=777)
    s.set_view("story")
    assert s.max_tokens != 777
    s.set_view("chronicle")
    assert s.max_tokens == 777 and s.chronicle.settings_override.get("max_output") == 777


def test_http_chronicle_routes(tmp_path):
    s, fake = make(tmp_path)
    c = TestClient(create_app(s), base_url="http://127.0.0.1")
    st = c.post("/api/chronicle/new", json={"title": "Web"}).json()
    assert st["view"] == "chronicle" and st["chronicle"]["title"] == "Web"
    sid = st["chronicle"]["scene"]["id"]
    st = c.post("/api/scene/tab", json={"tab": "play"}).json()
    assert st["chronicle"]["scene"]["tab"] == "play"
    st = c.post("/api/scene/rename", json={"id": sid, "title": "Opening"}).json()
    assert st["chronicle"]["scenes"][0]["title"] == "Opening"
    assert c.get("/api/chronicles").json()["chronicles"][0]["name"] == "Web"
    r = c.post("/api/scene/delete", json={"id": sid})
    assert r.status_code == 400 and "first scene" in r.json()["error"]
