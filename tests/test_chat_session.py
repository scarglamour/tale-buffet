"""Chat mode in the session and over HTTP."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.appstate import AppState
from tale_buffet.chat import DEFAULT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT_ATTACHED, Chat
from tale_buffet.client import ApiError
from tale_buffet.logs import GenerationLog, read_log
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import JsonFileStore

from test_session import PROFILE, FakeClient, chunk, collect, run


def make(tmp_path, *, state=True):
    fake = FakeClient(PROFILE)
    s = Session(
        [PROFILE],
        client_factory=lambda p: fake,
        store=JsonFileStore(tmp_path / "tales"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
        app_state=AppState(tmp_path / "app_state.json") if state else None,
        log=GenerationLog(tmp_path / "logs"), write_logs=True,
    )
    s.configure(model="alpha-7b")
    return s, fake


def with_story(s, fake):
    s.tale.title = "Night Deli"
    s.tale.context.summary = "Tessa runs the deli."
    s.save_tale("Deli")
    fake.scripts.append([chunk("Tessa looks up.", finish="stop")])
    run(collect(s.generate("send", "> You open the deli.")))


def chat_path(s):
    return [(n.role, n.content) for n in s.chat.tree.path()]


def test_chat_turns_go_to_the_chat_not_the_story(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    assert s.view()["view"] == "chat" and s.view()["turns"] == []
    fake.scripts.append([chunk("Three ideas: …", finish="stop")])
    run(collect(s.generate("send", "Give me ideas for Tessa's backstory.")))

    assert chat_path(s) == [("user", "Give me ideas for Tessa's backstory."), ("assistant", "Three ideas: …")]
    assert len(s.tale.tree.path()) == 2  # the story is untouched
    assert s.chat.title == "Give me ideas for Tessa's backstory."

    msgs = fake.requests[-1]["messages"]
    assert msgs[0]["role"] == "system" and msgs[0]["content"].startswith(DEFAULT_SYSTEM_PROMPT_ATTACHED)
    assert "### STORY SUMMARY (earlier events)\nTessa runs the deli." in msgs[0]["content"]
    assert "Player: > You open the deli.\n\nNarrator: Tessa looks up." in msgs[0]["content"]
    assert msgs[1:] == [{"role": "user", "content": "Give me ideas for Tessa's backstory."}]


def test_chat_is_saved_with_its_first_turn_only(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(title="Draft")
    assert s.list_chats() == [] and s.view()["chat"]["saved"] is False
    run(collect(s.generate("send", "Hello")))
    [info] = s.list_chats()
    assert info["name"] == s.chat_id and info["title"] == "Draft"
    data = json.loads((tmp_path / "chats" / f"{s.chat_id}.json").read_text(encoding="utf-8"))
    assert data["kind"] == "chat" and data["settings_override"]["model"] == "alpha-7b"


def test_the_attached_story_is_read_live(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    s.tale.context.summary = "Tessa sold the deli."  # an edit made in the story view
    run(collect(s.generate("send", "Q")))
    assert "Tessa sold the deli." in fake.requests[-1]["messages"][0]["content"]


def test_the_attached_story_is_read_from_its_file_when_not_open(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    s.set_view("story")
    s.new_tale("Other")
    s.set_view("chat")
    run(collect(s.generate("send", "Q")))
    assert "Tessa runs the deli." in fake.requests[-1]["messages"][0]["content"]
    assert s.view()["chat"]["attached_title"] == "Night Deli"


def test_missing_attached_story_is_reported(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    s.new_tale("Other")
    s.delete_tale("Deli")
    v = s.view()["chat"]
    assert v["attached"]["name"] == "Deli" and v["attached_missing"] is True
    events = run(collect(s.generate("send", "Q")))
    assert any("could not be read" in w for w in events[0]["warnings"])


def test_reference_switches_detach_and_attach(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    s.update_chat(reference={"transcript": False, "summary": False})
    run(collect(s.generate("send", "Q")))
    sys = fake.requests[-1]["messages"][0]["content"]
    assert "Tessa runs" not in sys and "Player:" not in sys
    with pytest.raises(SessionError):
        s.update_chat(reference={"bogus": True})
    s.update_chat(detach=True)
    assert s.chat.attached is None
    with pytest.raises(SessionError):
        s.update_chat(attached="Nope")
    s.update_chat(attached="Deli")
    assert s.chat.tale_name == "Deli"


def test_empty_send_in_a_chat_needs_a_user_turn(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    with pytest.raises(SessionError, match="Type a message"):
        run(collect(s.generate("send", "  ")))
    run(collect(s.generate("send", "Hi")))
    s.undo()  # back to the user turn
    fake.scripts.append([chunk("Again.", finish="stop")])
    run(collect(s.generate("send", "")))  # just generates the reply
    assert chat_path(s) == [("user", "Hi"), ("assistant", "Again.")]


def test_retry_guided_retry_and_versions_work_in_chats(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    run(collect(s.generate("send", "Name a deli.")))
    fake.scripts.append([chunk("Second.", finish="stop")])
    run(collect(s.generate("retry")))
    fake.scripts.append([chunk("Third.", finish="stop")])
    run(collect(s.generate("guided_retry", critique="Too short.")))
    v = s.view()
    assert v["turns"][-1]["sibling_count"] == 3 and v["turns"][-1]["meta"]["origin"] == "guided_retry"
    assert "revision request" in fake.requests[-1]["messages"][-1]["content"]


def test_partials_belong_to_their_view(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    fake.scripts.append([chunk("Half"), ApiError("error in stream: dropped")])
    run(collect(s.generate("send", "Q")))
    assert s.view()["pending_partial"]["kind"] == "error"
    s.set_view("story")
    assert s.view()["pending_partial"] is None
    s.set_view("chat")
    s.resolve_partial(keep=True)
    assert chat_path(s) == [("user", "Q"), ("assistant", "Half")]
    assert s.tale.tree.path() == []


def test_preset_override_and_model_belong_to_the_document(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    s.configure(model="beta-70b")
    assert s.chat.settings_override["model"] == "beta-70b"
    assert "model" not in s.tale.settings_override or s.tale.settings_override["model"] != "beta-70b"


def test_chat_logs_go_to_their_own_folder(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    run(collect(s.generate("send", "Q")))
    [rec] = read_log(GenerationLog(tmp_path / "logs").path_for(s.chat_id, group="chats"))
    assert rec["chat"] == s.chat_id and rec["action"] == "send"


def test_open_delete_and_list(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    run(collect(s.generate("send", "First chat")))
    first = s.chat_id
    s.new_chat(attach=False)
    run(collect(s.generate("send", "Second chat")))
    listed = {c["name"]: c for c in s.list_chats()}
    assert listed[first]["attached"] == "Deli" and "attached" not in listed[s.chat_id]

    s.open_chat(first)
    assert s.chat_id == first and chat_path(s)[0] == ("user", "First chat")
    s.delete_chat(first)
    assert s.chat_id != first and s.view()["turns"] == [] and s.chat.tale_name == "Deli"
    with pytest.raises(SessionError):
        s.open_chat(first)


def test_restore_last_reopens_chat_and_view(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    run(collect(s.generate("send", "Remember me")))
    chat_id = s.chat_id
    s.set_view("chat")

    fresh, _ = make(tmp_path)
    fresh.restore_last()
    assert fresh.view_mode == "chat" and fresh.chat_id == chat_id and fresh.tale_name == "Deli"
    assert fresh.view()["turns"][0]["content"] == "Remember me"


def test_meter_in_chat_view(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.new_chat()
    with_ref = s.preview("Q")["tokens"]
    s.update_chat(detach=True)
    assert s.preview("Q")["tokens"] < with_ref


def test_http_chat_endpoints(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    c = TestClient(create_app(s))
    v = c.post("/api/chat/new", json={"attach": True}).json()
    assert v["view"] == "chat" and v["chat"]["attached"]["name"] == "Deli"
    assert c.post("/api/generate", json={"action": "send", "input": "Hi"}).status_code == 200
    assert c.get("/api/chats").json()["chats"][0]["name"] == s.chat_id
    v = c.post("/api/chat/update", json={"system_prompt": "Be brief.", "reference": {"transcript": False}}).json()
    assert v["chat"]["system_prompt"] == "Be brief." and v["chat"]["reference"]["transcript"] is False
    assert c.post("/api/view", json={"view": "story"}).json()["view"] == "story"
    assert c.post("/api/view", json={"view": "nope"}).status_code == 400
    assert c.post("/api/chat/open", json={"id": "missing"}).status_code == 404
    assert c.post("/api/chat/delete", json={"id": s.chat_id}).status_code == 200


def test_the_first_chat_follows_the_open_tale(tmp_path):
    """Regression: switching to Chats used the chat made at startup, unattached."""
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.set_view("chat")
    assert s.chat.tale_name == "Deli" and s.chat.settings_override["model"] == "alpha-7b"
    run(collect(s.generate("send", "Q")))
    assert "Tessa runs the deli." in fake.requests[-1]["messages"][0]["content"]
    # a chat that already has turns is not re-attached
    s.set_view("story")
    s.new_tale("Other")
    s.save_tale("Other")
    s.set_view("chat")
    assert s.chat.tale_name == "Deli"


# --------------------------------------------------------------------------- #
# Copying chat text into the story
# --------------------------------------------------------------------------- #


def test_append_to_memory_and_plot_essentials(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    s.append_to_context("summary", "  Tessa hides a ledger.  ")
    assert s.tale.context.summary == "Tessa runs the deli.\n\nTessa hides a ledger."
    s.append_to_context("plot_essentials", "The deli closes at 2 a.m.")
    assert s.tale.context.plot_essentials == "The deli closes at 2 a.m."  # was empty: no leading gap
    assert JsonFileStore(tmp_path / "tales").load("Deli").context.summary.endswith("ledger.")  # autosaved
    with pytest.raises(SessionError):
        s.append_to_context("instructions", "x")
    with pytest.raises(SessionError):
        s.append_to_context("summary", "   ")


def test_add_world_info_entry_from_chat_text(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    entry = s.add_world_info("**The Ledger**: a notebook Tessa keeps under the counter, listing every regular.")
    assert entry.title == "The Ledger: a notebook Tessa keeps…"
    assert entry.keys == [] and entry.enabled and not entry.always_on
    assert s.tale.context.world_info[-1].content.startswith("**The Ledger**")
    assert s.add_world_info("x", title="Custom").title == "Custom"


def test_http_copy_endpoints(tmp_path):
    s, fake = make(tmp_path)
    with_story(s, fake)
    c = TestClient(create_app(s))
    r = c.post("/api/context/append", json={"field": "summary", "text": "More."}).json()
    assert r["context"]["summary"].endswith("\n\nMore.")
    r = c.post("/api/world_info/add", json={"content": "Route 9 diner rivalry."}).json()
    assert r["entry"]["title"] == "Route 9 diner rivalry" and r["context"]["world_info"][-1]["id"] == r["entry"]["id"]
    assert c.post("/api/context/append", json={"field": "title", "text": "x"}).status_code == 400
