"""Story and chat views keep their own generation settings (connection,
model, API mode, context size, max output, thinking, effort), each saved
with its document (section 16)."""

import json

import pytest

from tale_buffet.appstate import AppState
from tale_buffet.chat import Chat
from tale_buffet.config import ConnectionProfile
from tale_buffet.session import Session
from tale_buffet.storage import JsonFileStore

LOCAL = ConnectionProfile(id="local", name="Local", base_url="http://127.0.0.1:5001/v1", mode="chat")
REMOTE = ConnectionProfile(id="remote", name="Remote", base_url="https://example.invalid/v1", mode="chat")


class NoClient:
    def __init__(self, profile):
        self.profile = profile

    async def aclose(self):
        pass


def make(tmp_path):
    return Session(
        [LOCAL, REMOTE], client_factory=NoClient,
        store=JsonFileStore(tmp_path / "tales"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
        app_state=AppState(tmp_path / "app_state.json"),
    )


def top(s):
    v = s.view()
    return (v["connection"], v["model"], v["context_size"], v["max_tokens"], v["api_mode"])


def raw(tmp_path, kind, name):
    return json.loads((tmp_path / kind / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def s(tmp_path):
    s = make(tmp_path)
    s.configure(connection="remote", model="story-model", context_size=32768, max_tokens=2048)
    s.tale.context.summary = "x"
    s.save_tale("Deli")
    return s


def test_a_change_in_one_view_does_not_change_the_other(s):
    story = top(s)
    s.new_chat()  # the chat view has no model yet: it starts from the story's
    assert top(s)[:4] == story[:4]
    s.configure(connection="local", model="chat-model", context_size=8192, max_tokens=512, mode="text")
    chat = top(s)
    assert chat == ("local", "chat-model", 8192, 512, "text")
    s.set_view("story")
    assert top(s) == story
    s.configure(model="story-model-2", context_size=65536)
    s.set_view("chat")
    assert top(s) == chat


def test_each_document_saves_and_restores_its_settings(s, tmp_path):
    s.new_chat()
    s.configure(connection="local", model="chat-model", context_size=8192, max_tokens=768)
    s.chat.title = "Ideas"
    s._chat_changed()  # saved once it has content; force a file for the test
    s.chat_store.save(s.chat_id, s.chat)
    chat_id = s.chat_id
    so = raw(tmp_path, "tales", "Deli")["settings_override"]
    assert so == {"connection": "remote", "model": "story-model", "context_size": 32768, "max_output": 2048}
    assert raw(tmp_path, "chats", chat_id)["settings_override"]["max_output"] == 768

    other = make(tmp_path)
    other.configure(connection="local", model="something-else", context_size=4096, max_tokens=100)
    other.open_tale("Deli")
    assert top(other)[:4] == ("remote", "story-model", 32768, 2048)
    other.open_chat(chat_id)
    assert top(other)[:4] == ("local", "chat-model", 8192, 768)
    other.set_view("story")
    assert top(other)[:4] == ("remote", "story-model", 32768, 2048)


def test_opening_an_tale_from_the_chat_view_leaves_the_chat_settings(s):
    s.new_chat()
    s.configure(model="chat-model", context_size=8192)
    s.new_tale("Other")
    s.configure(model="placeholder")  # in the chat view: changes the chat's settings only
    s.open_tale("Deli")
    assert s.view_mode == "chat" and top(s)[1:3] == ("placeholder", 8192)
    s.set_view("story")
    assert top(s)[1:3] == ("story-model", 32768)


def test_older_files_with_connection_and_model_only(tmp_path):
    s = make(tmp_path)
    s.configure(connection="remote", model="m", context_size=12000, max_tokens=900)
    s.tale.context.summary = "x"
    s.save_tale("Old")
    data = raw(tmp_path, "tales", "Old")
    data["settings_override"] = {"connection": "remote", "model": "m"}
    (tmp_path / "tales" / "Old.json").write_text(json.dumps(data), encoding="utf-8")
    s.new_tale()
    s.open_tale("Old")
    assert top(s)[2:4] == (12000, 900)  # the view keeps what it had


def test_saving_in_the_chat_view_records_the_story_settings(s, tmp_path):
    s.new_chat()
    s.configure(connection="local", model="chat-model")
    s.save_tale()
    assert raw(tmp_path, "tales", "Deli")["settings_override"]["model"] == "story-model"
    assert s.export_tale()["data"]["settings_override"]["model"] == "story-model"


def test_deleting_a_connection_resets_every_view_that_used_it(s):
    s.new_chat()
    s.configure(connection="local", model="chat-model")
    import asyncio

    asyncio.run(s.delete_connection("remote"))
    assert top(s)[:2] == ("local", "chat-model")  # the chat did not use it
    s.set_view("story")
    assert top(s)[:2] == ("local", None)
