"""The app only answers its own page; saves name the document they belong to;
a generation whose page went away is still logged and its partial kept aside."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.chat import Chat
from tale_buffet.logs import GenerationLog, read_log
from tale_buffet.server import create_app, sse_stream
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import JsonFileStore

from test_session import PROFILE, FakeClient, chunk, make_session, path, run

APP = "http://127.0.0.1:8000"


def local_client(s, **kw):
    """The app as the browser reaches it, with only its real host names allowed."""
    return TestClient(create_app(s, allowed_hosts=("127.0.0.1", "localhost", "[::1]")), base_url=APP, **kw)


# --------------------------------------------------------------------------- #
# Host / Origin
# --------------------------------------------------------------------------- #


def test_own_page_is_served_and_may_post():
    s, _ = make_session()
    c = local_client(s)
    assert c.get("/").status_code == 200
    assert c.get("/api/state").status_code == 200
    assert c.post("/api/undo", headers={"Origin": APP}).status_code == 200
    assert c.post("/api/undo").status_code == 200  # no Origin: curl, scripts


@pytest.mark.parametrize("host", ["localhost:8000", "LOCALHOST:8000", "[::1]:8000", "127.0.0.1"])
def test_local_host_names_are_accepted(host):
    s, _ = make_session()
    assert local_client(s).get("/api/state", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8000", "127.0.0.1.evil.example:8000", "testserver", ""])
def test_other_host_names_are_refused(host):
    """DNS rebinding: a foreign name pointed at 127.0.0.1 still sends that name as Host."""
    s, _ = make_session()
    c = local_client(s)
    for r in (c.get("/api/state", headers={"Host": host}), c.get("/", headers={"Host": host})):
        assert r.status_code == 403 and "host name" in r.json()["error"]
    before = s.profile.base_url
    r = c.post("/api/connections/save", headers={"Host": host},
               json={"connection": {"id": "local", "name": "L", "base_url": "http://evil.example/v1"}, "replace_id": "local"})
    assert r.status_code == 403 and s.profile.base_url == before


@pytest.mark.parametrize("origin", ["http://evil.example", "http://127.0.0.1:3000", "https://127.0.0.1:8000.evil.example", "null"])
def test_requests_from_other_sites_are_refused(origin):
    s, _ = make_session()
    s.tale.tree.append("user", "hello", origin="input")
    c = local_client(s)
    r = c.post("/api/undo", headers={"Origin": origin})
    assert r.status_code == 403 and "other sites" in r.json()["error"]
    assert path(s) == [("user", "hello")]  # nothing happened
    assert c.get("/api/state", headers={"Origin": origin}).status_code == 403


@pytest.mark.parametrize("headers", [{"Host": "evil.example:8000"}, {"Origin": "http://evil.example"}, {"Origin": "null"}])
def test_static_files_unknown_routes_and_the_stream_are_covered_too(headers):
    """Every route sits behind LocalOnly: the UI files, a 404 and the SSE
    stream of /api/generate (nothing is sent to the model)."""
    s, fake = make_session()
    c = local_client(s)
    assert c.get("/static/app.js").status_code == 200  # the page itself still loads
    for r in (c.get("/static/app.js", headers=headers), c.get("/no/such/route", headers=headers),
              c.post("/api/generate", json={"action": "send", "input": "hi"}, headers=headers)):
        assert r.status_code == 403 and r.headers["content-type"].startswith("application/json")
    assert fake.requests == [] and path(s) == []


def test_origin_must_match_the_name_the_page_was_opened_under():
    s, _ = make_session()
    c = local_client(s)
    ok = c.post("/api/undo", headers={"Host": "localhost:8000", "Origin": "http://localhost:8000"})
    assert ok.status_code == 200
    assert c.post("/api/undo", headers={"Host": "localhost:8000", "Origin": APP}).status_code == 403


def test_extra_host_names_can_be_allowed():
    s, _ = make_session()
    c = TestClient(create_app(s, allowed_hosts=("127.0.0.1", "my-pc")), base_url="http://my-pc:8000")
    assert c.get("/api/state").status_code == 200
    assert c.get("/api/state", headers={"Host": "other-pc:8000"}).status_code == 403


# --------------------------------------------------------------------------- #
# Saves name the tale / chat they belong to
# --------------------------------------------------------------------------- #


def stored(tmp_path):
    fake = FakeClient(PROFILE)
    s = Session(
        [PROFILE], client_factory=lambda p: fake, store=JsonFileStore(tmp_path / "tale"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"), log=GenerationLog(tmp_path / "logs"), write_logs=True,
    )
    s.configure(model="alpha-7b")
    return s, fake


def test_stale_page_cannot_write_its_context_into_another_tale(tmp_path):
    s, _ = stored(tmp_path)
    c = TestClient(create_app(s))
    c.post("/api/title", json={"title": "A"})
    guard_a = c.get("/api/state").json()["tale"]["guard"]
    ctx_a = {**c.get("/api/context").json(), "summary": "A's summary"}
    assert c.post("/api/context", params={"guard": guard_a}, json=ctx_a).status_code == 200

    c.post("/api/tale/new", json={"title": "B"})  # another tab opens a different tale
    c.post("/api/context", json={**c.get("/api/context").json(), "summary": "B's summary"})

    r = c.post("/api/context", params={"guard": guard_a}, json={**ctx_a, "summary": "typed in the old tab"})
    assert r.status_code == 409 and "out of date" in r.json()["error"]
    assert s.tale.title == "B" and s.tale.context.summary == "B's summary"
    assert s.store.load("B").context.summary == "B's summary"
    assert s.store.load("A").context.summary == "A's summary"

    guard_b = c.get("/api/state").json()["tale"]["guard"]
    assert guard_b != guard_a
    assert c.post("/api/context", params={"guard": guard_b}, json={**ctx_a, "summary": "B, edited"}).status_code == 200
    assert s.tale.context.summary == "B, edited"


@pytest.mark.parametrize("route, body", [
    ("/api/title", {"title": "Retitled from the old tab"}),
    ("/api/context/append", {"field": "summary", "text": "appended from the old tab"}),
    ("/api/world_info/add", {"content": "a card from the old tab"}),
])
def test_stale_page_cannot_retitle_or_add_to_another_tale(tmp_path, route, body):
    s, _ = stored(tmp_path)
    c = TestClient(create_app(s))
    c.post("/api/title", json={"title": "A"})
    guard_a = c.get("/api/state").json()["tale"]["guard"]
    c.post("/api/tale/new", json={"title": "B"})  # another tab opens a different tale
    c.post("/api/context", json={**c.get("/api/context").json(), "summary": "B's summary"})
    saved_b = json.dumps(s.store.load("B").to_dict(), sort_keys=True)

    r = c.post(route, json={**body, "guard": guard_a})
    assert r.status_code == 409 and "out of date" in r.json()["error"]
    assert s.tale.title == "B" and s.tale.context.summary == "B's summary" and s.tale.context.world_info == []
    assert json.dumps(s.store.load("B").to_dict(), sort_keys=True) == saved_b
    assert sorted(i.name for i in s.store.list()) == ["A", "B"]  # no file renamed

    guard_b = c.get("/api/state").json()["tale"]["guard"]
    assert c.post(route, json={**body, "guard": guard_b}).status_code == 200


def test_guard_changes_with_every_app_start():
    a, _ = make_session()
    b, _ = make_session()
    assert a.tale_rev == b.tale_rev
    assert a.view()["tale"]["guard"] != b.view()["tale"]["guard"]
    with pytest.raises(SessionError) as e:
        b.update_context({"summary": "from a page of the earlier run"}, guard=a.view()["tale"]["guard"])
    assert e.value.status == 409 and b.tale.context.summary == ""


def test_context_save_without_a_guard_still_works():
    s, _ = make_session()
    s.update_context({"summary": "x"})
    assert s.tale.context.summary == "x"


def test_stale_page_cannot_change_another_chat(tmp_path):
    s, _ = stored(tmp_path)
    c = TestClient(create_app(s))
    c.post("/api/chat/new", json={"attach": False})
    old = c.get("/api/state").json()["chat"]["guard"]
    assert c.post("/api/chat/update", json={"system_prompt": "first chat", "guard": old}).status_code == 200
    c.post("/api/chat/new", json={"attach": False})
    r = c.post("/api/chat/update", json={"system_prompt": "typed in the old tab", "title": "Old", "guard": old})
    assert r.status_code == 409
    assert s.chat.system_prompt != "typed in the old tab" and s.chat.title != "Old"


# --------------------------------------------------------------------------- #
# The page goes away while a reply streams
# --------------------------------------------------------------------------- #


def close_mid_stream(s, fake, script):
    async def scenario():
        fake.hang = asyncio.Event()  # the model never finishes
        fake.scripts.append(script)
        events = s.generate("send", "Go")
        stream = sse_stream(await events.__anext__(), events)
        for _ in range(1 + len(script)):  # start, then one event per chunk
            await stream.__anext__()
        assert s.generating
        await stream.aclose()  # what the server does when the browser goes away

    run(scenario())


def test_closed_page_keeps_the_partial_aside_and_logs_the_request(tmp_path):
    s, fake = stored(tmp_path)
    close_mid_stream(s, fake, [chunk("Partial "), chunk("reply")])
    assert not s.generating
    assert path(s) == []  # the story is untouched...
    p = s.view()["pending_partial"]  # ...and what arrived waits for Keep / Discard
    assert p["kind"] == "aborted" and p["content"] == "Partial reply" and p["input"] == "Go"
    assert s.last_record["status"] == "aborted" and s.last_record["parsed"]["content"] == "Partial reply"
    records = read_log(s.last_record["log_file"])
    assert len(records) == 1 and records[0]["status"] == "aborted"
    assert records[0]["request"]["messages"][-1] == {"role": "user", "content": "Go"}

    s.resolve_partial(keep=True)
    assert path(s) == [("user", "Go"), ("assistant", "Partial reply")]
    assert s.tale.tree.cursor_node.meta.finish_reason == "aborted"  # resumable


def test_closed_page_before_any_output_is_logged_and_leaves_nothing(tmp_path):
    s, fake = stored(tmp_path)
    close_mid_stream(s, fake, [])
    assert not s.generating and path(s) == []
    assert s.view()["pending_partial"] is None
    assert s.last_record["status"] == "aborted"
    assert len(read_log(s.last_record["log_file"])) == 1


def test_a_normal_generation_is_concluded_once(tmp_path):
    s, fake = stored(tmp_path)
    fake.scripts.append([chunk("Done.", finish="stop")])

    async def scenario():
        return [ev async for ev in s.generate("send", "Go")]

    events = run(scenario())
    assert [e["type"] for e in events].count("done") == 1
    assert path(s) == [("user", "Go"), ("assistant", "Done.")]
    assert len(read_log(s.last_record["log_file"])) == 1
