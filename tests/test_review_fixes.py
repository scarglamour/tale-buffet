"""Regressions from the code review of 2026-11-16: doubled reasoning, reserved log
folders, the log record of a request whose connection was switched mid-stream,
and malformed data answered with a message instead of a crash."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.chat import Chat
from tale_buffet.client import StreamChunk
from tale_buffet.config import ConnectionProfile
from tale_buffet.logs import GenerationLog, read_log
from tale_buffet.model import Context, ModelError
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import JsonFileStore, StorageError
from tale_buffet.thinking import ThinkingParser

from test_session import FakeClient, chunk, make_session, path, run

# --------------------------------------------------------------------------- #
# Reasoning sent under both field names
# --------------------------------------------------------------------------- #


def test_reasoning_sent_under_both_names_is_taken_once():
    p = ThinkingParser()
    p.feed_delta({"reasoning_content": "Let me ", "reasoning": "Let me "})
    p.feed_delta({"reasoning_content": "think.", "reasoning": "think."})
    p.feed_delta({"content": "Hello"})
    p.finish()
    out = p.result()
    assert out.reasoning == "Let me think." and out.content == "Hello"


@pytest.mark.parametrize("key", ["reasoning_content", "reasoning"])
def test_either_reasoning_field_alone_still_works(key):
    p = ThinkingParser()
    p.feed_delta({key: "hmm", "reasoning_content" if key == "reasoning" else "reasoning": ""})
    p.feed_delta({"content": "ok"})
    p.finish()
    assert p.result().reasoning == "hmm"


def test_text_completion_chunk_with_both_reasoning_fields():
    c = StreamChunk(data={"choices": [{"text": "", "reasoning": "x", "reasoning_content": "x"}]}, raw="")
    p = ThinkingParser()
    p.feed_delta(c.delta)
    p.finish()
    assert p.result().reasoning == "x"


# --------------------------------------------------------------------------- #
# Log folders: "chats" and "_unsaved" are not a tale's
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["chats", "Chats", "CHATS", "_unsaved"])
def test_tale_with_a_reserved_name_gets_its_own_log_folder(tmp_path, name):
    log = GenerationLog(tmp_path)
    assert log.path_for(name).parent == tmp_path / f"{name}~tale"
    assert log.path_for("chat-1", group="chats").parent == tmp_path / "chats" / "chat-1"
    assert log.path_for(None).parent == tmp_path / "_unsaved"
    assert log.path_for("Deli").parent == tmp_path / "Deli"  # everything else as before


def test_renaming_an_tale_called_chats_leaves_the_chat_logs_alone(tmp_path):
    log = GenerationLog(tmp_path)
    chat_file = log.write("chat-1", {"n": 1}, group="chats")
    own = log.write("Chats", {"n": 2})
    log.rename("Chats", "Deli")
    assert chat_file.exists()  # logs/chats/chat-1/ did not move
    assert not own.exists() and read_log(tmp_path / "Deli" / own.name) == [{"n": 2}]


# --------------------------------------------------------------------------- #
# The connection is switched while a reply streams
# --------------------------------------------------------------------------- #

KEY_A = "key-of-connection-a-123456"


def test_log_record_names_the_connection_the_request_went_to(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_A_API_KEY", KEY_A)
    a = ConnectionProfile("a", "A", "http://a.example/v1", "TB_A_API_KEY")
    b = ConnectionProfile("b", "B", "http://b.example/v1")
    fake = FakeClient(a)
    s = Session([a, b], client_factory=lambda p: fake, log=GenerationLog(tmp_path / "logs"), write_logs=True)
    s.configure(model="alpha-7b", max_tokens=300)

    async def scenario():
        fake.hang = asyncio.Event()
        # A server echoing the key back: the last guard must still catch it.
        fake.scripts.append([chunk(f"The key is {KEY_A}.", finish="length")])
        events = s.generate("send", "Go")
        await events.__anext__()  # start
        await events.__anext__()  # the content
        s.configure(connection="b", max_tokens=999)  # allowed while generating
        fake.hang.set()
        return [ev async for ev in events]

    done = run(scenario())[-1]
    rec = s.last_record
    assert rec["connection"] == "a" and rec["url"] == "http://a.example/v1/chat/completions"
    assert any("max output 300" in f for f in done["flags"])
    line = open(rec["log_file"], encoding="utf-8").read()
    assert KEY_A not in line and "<redacted>" in line


# --------------------------------------------------------------------------- #
# Malformed data: a message, not a crash
# --------------------------------------------------------------------------- #

BAD_CONTEXTS = [
    {"world_info": ["x"]},
    {"world_info": "x"},
    {"world_info": [{"keys": "Tessa"}]},
    {"world_info": [{"content": 5}]},
    {"memory": 5},
    {"instructions": ["a"]},
    {"authors_note": "note"},
    {"authors_note": {"depth": "deep"}},
    {"authors_note": {"depth": -1}},
    {"authors_note": {"text": 7}},
]


@pytest.mark.parametrize("data", BAD_CONTEXTS)
def test_malformed_context_is_refused_with_a_message(data):
    with pytest.raises(ModelError):
        Context.from_dict(data)
    s, _ = make_session()
    s.update_context({"summary": "kept"})
    c = TestClient(create_app(s), raise_server_exceptions=False)
    r = c.post("/api/context", json=data)
    assert r.status_code == 400 and r.json()["error"].startswith("invalid context")
    assert s.tale.context.summary == "kept"
    assert c.get("/api/state").status_code == 200  # the app still works


def test_context_from_the_browser_still_loads():
    ctx = Context.from_dict({
        "instructions": "i", "plot_essentials": None, "summary": "m", "notes": "n",
        "authors_note": {"text": "an", "depth": 2, "enabled": False},
        "world_info": [{"id": "w1", "title": "T", "keys": ["a", "b"], "content": "c", "always_on": True}],
    })
    assert ctx.plot_essentials == "" and ctx.authors_note.depth == 2 and not ctx.authors_note.enabled
    assert ctx.world_info[0].keys == ["a", "b"] and ctx.world_info[0].always_on
    assert Context.from_dict({}).authors_note.depth == 1 and Context.from_dict(None).summary == ""
    assert Context.from_dict(ctx.to_dict()).to_dict() == ctx.to_dict()


def good_tale():
    a = Tale(title="Deli")
    a.tree.append("user", "Hi", origin="input")
    a.tree.append("assistant", "Hello", origin="generation", reasoning="hm")
    return a.to_dict()


def break_node(d, **changes):
    node = next(n for n in d["tree"]["nodes"].values() if n["role"] == "assistant")
    node.update(changes)
    return d


BAD_TALES = [
    lambda d: {**d, "context": []},
    lambda d: {**d, "context": "x"},
    lambda d: {**d, "title": 5},
    lambda d: {**d, "tree": []},
    lambda d: {**d, "tree": {**d["tree"], "nodes": []}},
    lambda d: {**d, "tree": {**d["tree"], "nodes": {"x": "y"}}},
    lambda d: {**d, "tree": {**d["tree"], "branches": "main"}},
    lambda d: {**d, "tree": {**d["tree"], "root": ["r"]}},
    lambda d: {**d, "cursor": {"id": 1}},
    lambda d: {**d, "settings_override": ["preset"]},
    lambda d: break_node(d, content=5),
    lambda d: break_node(d, reasoning=["a"]),
    lambda d: break_node(d, children="abc"),
    lambda d: break_node(d, children=[["a"]]),
    lambda d: break_node(d, meta="m"),
    lambda d: break_node(d, role=["assistant"]),
]


@pytest.mark.parametrize("breaker", BAD_TALES)
def test_malformed_tale_file_is_reported_not_a_crash(tmp_path, breaker):
    import json

    data = breaker(good_tale())
    with pytest.raises(ValueError):  # ModelError / TreeError
        Tale.from_dict(data)
    store = JsonFileStore(tmp_path)
    tmp_path.joinpath("bad.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(StorageError):
        store.load("bad")
    s, _ = make_session()
    s.store = store
    with pytest.raises(SessionError):
        s.open_tale("bad")
    c = TestClient(create_app(s), raise_server_exceptions=False)
    assert c.post("/api/tale/open", json={"name": "bad"}).status_code == 400
    r = c.post("/api/tale/import", json={"filename": "bad.json", "data": data})
    assert r.status_code == 400
    assert c.post("/api/library/import", json={"data": {
        "format": "tale-buffet-library", "version": 1, "tales": {"bad": data}, "chats": {}}}).json()["import"]["errors"]
    assert path(s) == []  # the open tale is untouched


def test_tale_file_round_trips_through_the_checks():
    d = good_tale()
    assert Tale.from_dict(d).to_dict() == d


@pytest.mark.parametrize("change", [{"title": 5}, {"settings_override": "x"}, {"reference": "all"}, {"tree": "t"}])
def test_malformed_chat_file_is_reported(change):
    d = Chat().to_dict()
    assert Chat.from_dict(d).to_dict() == d
    with pytest.raises(ValueError):
        Chat.from_dict({**d, **change})
    with pytest.raises(ValueError):
        Chat.from_dict("not a chat")


# --------------------------------------------------------------------------- #
# Files: one atomic write; .env values survive a round trip
# --------------------------------------------------------------------------- #


def test_retry_save_writes_only_the_open_tales_own_file(tmp_path):
    s, _ = make_session()
    s.store = JsonFileStore(tmp_path)
    c = TestClient(create_app(s))
    c.post("/api/title", json={"title": "Deli"})
    c.post("/api/tale/new", json={"title": "B"})
    # A name in the request (the old "Save as") is ignored: no other file is written over.
    r = c.post("/api/tale/save", json={"name": "Deli", "overwrite": True})
    assert r.status_code == 200 and r.json()["tale"]["name"] == "B"
    assert JsonFileStore(tmp_path).load("Deli").title == "Deli"


def test_atomic_write_replaces_whole_files_and_leaves_no_temp_files(tmp_path):
    from tale_buffet.files import atomic_write_json, atomic_write_text

    target = tmp_path / "sub" / "a.json"
    atomic_write_json(target, {"k": "é"})
    assert target.read_bytes() == b'{\n  "k": "\xc3\xa9"\n}\n'
    atomic_write_text(target, "second")
    assert target.read_text(encoding="utf-8") == "second"
    assert [p.name for p in target.parent.iterdir()] == ["a.json"]


def test_failed_write_keeps_the_old_file(tmp_path, monkeypatch):
    import os

    from tale_buffet import files

    target = tmp_path / ".env"
    target.write_text("KEEP=1\n", encoding="utf-8")

    def refuse(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(files.os, "replace", refuse)
    with pytest.raises(OSError):
        files.atomic_write_text(target, "half")
    assert target.read_text(encoding="utf-8") == "KEEP=1\n"
    assert os.listdir(tmp_path) == [".env"]  # the temporary file is gone


@pytest.mark.parametrize("value", [
    "plain-key-123", "two words", 'say "hi"', r"back\slash value", 'both \\" of them', "hash # inside", "it's", "ends with \\",
])
def test_env_values_survive_writing_and_reading(tmp_path, monkeypatch, value):
    from tale_buffet.config import load_dotenv, set_env_value

    env = tmp_path / ".env"
    env.write_text("# my keys\nOTHER=1\n", encoding="utf-8")
    set_env_value(env, "TB_ROUND_TRIP", value)
    monkeypatch.delenv("TB_ROUND_TRIP")
    monkeypatch.delenv("OTHER", raising=False)
    assert "TB_ROUND_TRIP" in load_dotenv(env)
    import os

    assert os.environ["TB_ROUND_TRIP"] == value
    assert env.read_text(encoding="utf-8").startswith("# my keys\nOTHER=1\n")
    monkeypatch.delenv("OTHER", raising=False)


def test_store_reports_when_a_document_changed(tmp_path):
    store = JsonFileStore(tmp_path)
    assert store.modified("nope") is None and store.modified("../x") is None
    store.save("Deli", Tale(title="Deli"))
    assert isinstance(store.modified("Deli"), float)
