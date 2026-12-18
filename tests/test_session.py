import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.client import ApiError, ModelInfo, StreamChunk
from tale_buffet.config import ConnectionProfile
from tale_buffet.errors import classify_provider_error
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError

PROFILE = ConnectionProfile("local", "Local", "http://localhost:5001/v1")


def chunk(content=None, reasoning=None, finish=None):
    d = {}
    if content is not None:
        d["content"] = content
    if reasoning is not None:
        d["reasoning"] = reasoning
    data = {"choices": [{"delta": d, "finish_reason": finish}]}
    return StreamChunk(data=data, raw=json.dumps(data))


class FakeClient:
    """Stands in for ApiClient: replays a script of chunks per request."""

    def __init__(self, profile):
        self.profile = profile
        self.scripts: list = []
        self.requests: list = []
        self.endpoints: list = []
        self.hang = None  # asyncio.Event to wait on after the script (for abort tests)

    async def stream(self, endpoint, body):
        self.requests.append(body)
        self.endpoints.append(endpoint)
        script = self.scripts.pop(0) if self.scripts else [chunk("ok", finish="stop")]
        if isinstance(script, Exception):
            raise script
        for c in script:
            if isinstance(c, Exception):
                raise c
            yield c
        if self.hang is not None:
            await self.hang.wait()

    async def list_models(self):
        return [ModelInfo("alpha-7b", 8192), ModelInfo("beta-70b", 32768)]

    def curl(self, endpoint, body):
        return "curl ..."

    async def aclose(self):
        pass


def concurrency_error():
    """Featherless's 429 for the concurrency limit (section 7, Busy provider)."""
    body = json.dumps({"error": {"message": "Concurrency limit exceeded", "type": "rate_limit_error",
                                 "code": "concurrency_limit_exceeded"}})
    return ApiError("HTTP 429: Concurrency limit exceeded", status=429, body=body,
                    provider=classify_provider_error(429, None, body))


def make_session():
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake)
    s.configure(model="alpha-7b")
    return s, fake


async def collect(agen):
    return [ev async for ev in agen]


def run(coro):
    return asyncio.run(coro)


def path(s):
    return [(n.role, n.content) for n in s.tale.tree.path()]


# --------------------------------------------------------------------------- #
# Send / continue / retry
# --------------------------------------------------------------------------- #


def test_send_creates_user_and_assistant_turns():
    s, fake = make_session()
    fake.scripts.append([chunk(reasoning="hmm"), chunk("The door "), chunk("opens.", finish="stop")])
    events = run(collect(s.generate("send", "I open the door.")))
    assert [e["type"] for e in events] == ["start", "reasoning", "content", "content", "done"]
    assert events[-1]["status"] == "completed"
    assert path(s) == [("user", "I open the door."), ("assistant", "The door opens.")]
    node = s.tale.tree.cursor_node
    assert node.reasoning == "hmm"
    assert node.meta.model == "alpha-7b" and node.meta.origin == "generation"
    # The request carried the user's input as the last user message, no nulls.
    body = fake.requests[0]
    assert body["messages"][-1] == {"role": "user", "content": "I open the door."}
    assert body["model"] == "alpha-7b" and body["temperature"] == 1.0


def test_empty_input_continues_with_new_assistant_turn():
    s, fake = make_session()
    run(collect(s.generate("send", "")))
    assert path(s) == [("assistant", "ok")]


def test_retry_creates_sibling_from_same_inputs():
    s, fake = make_session()
    run(collect(s.generate("send", "Hi")))
    fake.scripts.append([chunk("second", finish="stop")])
    run(collect(s.generate("retry")))
    assert path(s) == [("user", "Hi"), ("assistant", "second")]
    assert fake.requests[1]["messages"] == fake.requests[0]["messages"]
    node = s.tale.tree.cursor_node
    assert node.meta.origin == "retry"
    assert s.tale.tree.sibling_position(node.id) == (1, 2)


def test_retry_requires_assistant_turn():
    s, _ = make_session()
    with pytest.raises(SessionError):
        run(collect(s.generate("retry")))


def test_generate_requires_model():
    s, _ = make_session()
    s.model = None
    with pytest.raises(SessionError):
        run(collect(s.generate("send", "x")))


# --------------------------------------------------------------------------- #
# Errors never enter the story
# --------------------------------------------------------------------------- #


def test_http_error_leaves_story_untouched():
    s, fake = make_session()
    run(collect(s.generate("send", "first")))
    before = s.tale.to_dict()
    fake.scripts.append(ApiError("HTTP 500: boom", status=500))
    events = run(collect(s.generate("send", "second")))
    assert events[-1]["status"] == "error"
    assert "boom" in events[-1]["error"]
    assert s.tale.to_dict() == before
    assert not s.generating


def test_mid_stream_error_holds_partial_aside():
    s, fake = make_session()
    fake.scripts.append([chunk("partial text"), ApiError("error in stream: crashed")])
    events = run(collect(s.generate("send", "go")))
    assert events[-1]["status"] == "error"
    assert path(s) == []  # never enters the story by itself
    p = s.view()["pending_partial"]
    assert p["kind"] == "error" and p["content"] == "partial text" and "crashed" in p["error"]
    s.resolve_partial(keep=True)
    assert path(s) == [("user", "go"), ("assistant", "partial text")]


def test_error_before_any_output_holds_nothing():
    s, fake = make_session()
    fake.scripts.append([ApiError("HTTP 500: boom", status=500)])
    run(collect(s.generate("send", "go")))
    assert s.pending_partial is None and path(s) == []


def test_concurrency_limit_error_explains_itself():
    s, fake = make_session()
    s.user_settings.set("busy_retry", False)  # the explanation, without the automatic retries
    fake.scripts.append(concurrency_error())
    events = run(collect(s.generate("send", "go")))
    assert "still running on its side" in events[-1]["error"]


REMOTE = ConnectionProfile("remote", "Remote", "https://api.example.com/v1")


def dropped(message="peer closed connection"):
    """An ApiError as the client raises it when the connection breaks."""
    import httpx

    e = ApiError(f"Remote: RemoteProtocolError: {message}")
    e.__cause__ = httpx.RemoteProtocolError(message)
    return e


def remote_session(monkeypatch, seconds=170.0):
    import tale_buffet.session as session_mod

    monkeypatch.setattr(session_mod, "estimate_remaining_s", lambda received, stream_s, max_tokens: seconds)
    fake = FakeClient(REMOTE)
    s = Session([REMOTE, PROFILE], client_factory=lambda p: fake)
    s.configure(model="alpha-7b")
    return s, fake


def test_estimate_remaining_s():
    from tale_buffet.session import estimate_remaining_s

    # 3500 chars ≈ 1000 tokens in 50 s (20 tokens/s); 3096 tokens left ≈ 155 s.
    assert estimate_remaining_s("x" * 3500, 50.0, 4096) == pytest.approx(154.8)
    assert estimate_remaining_s("", 50.0, 4096) is None
    assert estimate_remaining_s("x" * 3500, 0.0, 4096) is None
    assert estimate_remaining_s("x" * 3500, 50.0, 900) is None  # already at max output


def test_dropped_connection_shows_how_long_the_provider_keeps_running(monkeypatch):
    s, fake = remote_session(monkeypatch)
    fake.scripts.append([chunk(reasoning="thinking…"), dropped()])
    run(collect(s.generate("send", "go")))
    busy = s.view()["provider_busy"]
    assert busy["connection"] == "remote" and 160 < busy["seconds_left"] <= 170
    assert s.view()["pending_partial"]["kind"] == "error"
    # Resuming right away is refused by the provider: the hint says how long to wait.
    s.resolve_partial(keep=True)
    s.user_settings.set("busy_retry", False)
    fake.scripts.append(concurrency_error())
    events = run(collect(s.generate("send", "again")))
    assert "about 2 min 50 s left" in events[-1]["error"]
    # Per connection: another one shows no countdown.
    s.configure(connection="local", model="alpha-7b")
    assert s.view()["provider_busy"] is None


def test_abort_also_starts_the_countdown(monkeypatch):
    s, fake = remote_session(monkeypatch)
    fake.scripts.append([chunk("Half a")])
    fake.hang = asyncio.Event()

    async def go():
        agen = s.generate("send", "go")
        events = []
        async for ev in agen:
            events.append(ev)
            if ev["type"] == "content":
                s.abort()
        return events

    run(go())
    assert s.view()["provider_busy"] is not None


def test_no_countdown_for_server_errors_local_servers_or_expired_estimates(monkeypatch):
    s, fake = remote_session(monkeypatch)
    fake.scripts.append([chunk("partial"), ApiError("error in stream: crashed")])  # the server ended it
    run(collect(s.generate("send", "go")))
    assert s.view()["provider_busy"] is None
    s.configure(connection="local", model="alpha-7b")
    fake.scripts.append([chunk("partial"), dropped()])
    run(collect(s.generate("send", "go")))
    assert s.view()["provider_busy"] is None  # localhost
    s.configure(connection="remote", model="alpha-7b")
    fake.scripts.append([chunk("partial"), dropped()])
    run(collect(s.generate("send", "go")))
    s.provider_busy["remote"]["until"] -= 1000
    assert s.view()["provider_busy"] is None and s.provider_busy == {}
    s.user_settings.set("busy_retry", False)
    fake.scripts.append(concurrency_error())
    events = run(collect(s.generate("send", "go")))
    assert "Try again in a minute or two" in events[-1]["error"]


def test_empty_reply_is_not_stored():
    s, fake = make_session()
    fake.scripts.append([chunk("  ", finish="stop")])
    events = run(collect(s.generate("send", "go")))
    assert events[-1]["status"] == "empty"
    assert path(s) == []
    assert s.pending_partial is None


def test_budget_error_sends_nothing():
    s, fake = make_session()
    s.tale.context.summary = "M" * 10_000
    s.configure(context_size=1000, max_tokens=100)
    events = run(collect(s.generate("send", "go")))
    assert events[-1]["status"] == "error"
    assert fake.requests == []


# --------------------------------------------------------------------------- #
# Abort / keep partial
# --------------------------------------------------------------------------- #


async def generate_then_abort(s, fake, user_input="go"):
    fake.hang = asyncio.Event()
    fake.scripts.append([chunk("Partial reply")])
    events = []

    async def consume():
        async for ev in s.generate("send", user_input):
            events.append(ev)

    task = asyncio.create_task(consume())
    while not any(e["type"] == "content" for e in events):
        await asyncio.sleep(0.005)
    assert s.generating
    with pytest.raises(SessionError):
        s.undo()  # tree actions are rejected while generating
    assert s.abort()
    await asyncio.wait_for(task, 2)
    return events


def test_abort_then_discard():
    s, fake = make_session()
    events = run(generate_then_abort(s, fake))
    assert events[-1]["status"] == "aborted"
    assert s.pending_partial is not None
    assert path(s) == []
    s.resolve_partial(keep=False)
    assert path(s) == [] and s.pending_partial is None


def test_abort_then_keep_partial():
    s, fake = make_session()
    run(generate_then_abort(s, fake, "my input"))
    assert s.view()["pending_partial"]["content"] == "Partial reply"
    s.resolve_partial(keep=True)
    assert path(s) == [("user", "my input"), ("assistant", "Partial reply")]


def test_new_action_discards_unresolved_partial():
    s, fake = make_session()
    run(generate_then_abort(s, fake))
    fake.hang = None
    s.undo()
    assert s.pending_partial is None


def test_resolve_without_partial_is_error():
    s, _ = make_session()
    with pytest.raises(SessionError):
        s.resolve_partial(True)


# --------------------------------------------------------------------------- #
# Runaway trim, tree actions, record
# --------------------------------------------------------------------------- #


def test_runaway_can_be_trimmed():
    s, fake = make_session()
    fake.scripts.append([chunk("Reply.\n\n<think>new turn"), chunk("...", finish="stop")])
    events = run(collect(s.generate("send", "go")))
    assert any("runaway" in f for f in events[-1]["flags"])
    assert s.view()["runaway"]["trimmed"] == "Reply."
    s.trim_runaway()
    assert path(s)[-1] == ("assistant", "Reply.")
    assert s.tale.tree.cursor_node.meta.edited is False


def test_tree_actions_and_view():
    s, fake = make_session()
    run(collect(s.generate("send", "a")))
    run(collect(s.generate("retry")))
    v = s.view()
    assert v["turns"][-1]["sibling_count"] == 2 and v["can_retry"]
    s.select_sibling(v["turns"][-1]["id"], 0)
    s.undo()
    assert path(s) == [("user", "a")]
    s.redo()
    s.edit(s.tale.tree.cursor, "edited")
    assert path(s)[-1] == ("assistant", "edited")
    with pytest.raises(SessionError):
        s.edit("missing", "x")


def test_inspector_record():
    s, fake = make_session()
    run(collect(s.generate("send", "hello")))
    r = s.last_record
    assert r["status"] == "completed"
    assert r["request"]["messages"][-1]["content"] == "hello"
    assert r["prompt"]["source_map"][-1]["source"] == "pending_input"
    assert r["raw_chunks"] and r["parsed"]["content"] == "ok"
    assert "Authorization" not in json.dumps(r) or "<redacted>" in json.dumps(r)


def test_switching_connection_clears_model():
    other = ConnectionProfile("other", "Other", "http://x/v1")
    s = Session([PROFILE, other], client_factory=FakeClient)
    s.configure(model="m")
    s.configure(connection="other")
    assert s.model is None
    with pytest.raises(SessionError):
        s.configure(connection="nope")


def test_models_search():
    s, _ = make_session()
    res = run(s.models("BETA"))
    assert res["total"] == 2 and [m["id"] for m in res["models"]] == ["beta-70b"]


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #


def sse_events(text):
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


def test_http_generate_streams_sse_and_updates_state():
    s, fake = make_session()
    with TestClient(create_app(s)) as http:
        assert http.get("/").status_code == 200
        assert http.get("/static/app.js").status_code == 200
        resp = http.post("/api/generate", json={"action": "send", "input": "hi"})
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = sse_events(resp.text)
        assert events[0]["type"] == "start" and events[-1]["type"] == "done"
        state = http.get("/api/state").json()
        assert [t["role"] for t in state["turns"]] == ["user", "assistant"]
        assert http.get("/api/inspector").json()["record"]["status"] == "completed"
        assert http.post("/api/undo").json()["can_redo"] is True


def test_http_errors_map_to_status_codes():
    s, _ = make_session()
    with TestClient(create_app(s)) as http:
        r = http.post("/api/generate", json={"action": "retry"})
        assert r.status_code == 400 and "Retry" in r.json()["error"]
        assert http.post("/api/partial", json={"keep": True}).status_code == 400
        assert http.post("/api/configure", json={"max_tokens": 0}).status_code == 400
        assert http.get("/api/models", params={"q": "alpha"}).json()["matching"] == 1
