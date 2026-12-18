import asyncio
import json
import os

import httpx
import pytest

from tale_buffet.client import ApiClient, ApiError, clean_body, run_generation
from tale_buffet.config import ConfigError, ConnectionProfile, load_connections, load_connections_or_defaults, load_dotenv
from tale_buffet.thinking import ThinkingConfig

KEYED = ConnectionProfile("fl", "Featherless", "https://api.example/v1/", "TB_TEST_KEY")
LOCAL = ConnectionProfile("kc", "KoboldCpp", "http://localhost:5001/v1")


def run(coro):
    return asyncio.run(coro)


def sse(*events, done=True):
    lines = []
    for e in events:
        lines.append(e if isinstance(e, str) else "data: " + json.dumps(e))
        lines.append("")
    if done:
        lines += ["data: [DONE]", ""]
    return ("\n".join(lines) + "\n").encode()


def delta(content=None, reasoning=None, finish=None):
    d = {}
    if content is not None:
        d["content"] = content
    if reasoning is not None:
        d["reasoning_content"] = reasoning
    return {"choices": [{"index": 0, "delta": d, "finish_reason": finish}]}


def client_for(handler, profile=LOCAL):
    return ApiClient(profile, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.fixture
def api_key(monkeypatch):
    monkeypatch.setenv("TB_TEST_KEY", "sk-secret")


# --------------------------------------------------------------------------- #
# Requests
# --------------------------------------------------------------------------- #


def test_clean_body_drops_nulls_recursively():
    assert clean_body({"a": None, "b": 1, "c": {"d": None, "e": [1, None]}}) == {"b": 1, "c": {"e": [1]}}


def test_list_models_sends_key_and_parses(api_key):
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, json={"data": [{"id": "m1", "context_length": 32768}, {"id": "m2"}, {"x": 1}]})

    models = run(client_for(handler, KEYED).list_models())
    assert seen == {"url": "https://api.example/v1/models?all=true", "auth": "Bearer sk-secret"}
    assert [(m.id, m.context_length) for m in models] == [("m1", 32768), ("m2", None)]


def test_list_models_retries_without_all_when_rejected():
    urls = []

    def handler(req):
        urls.append(str(req.url))
        if req.url.params.get("all"):
            return httpx.Response(422, json={"error": "unknown parameter all"})
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    assert [m.id for m in run(client_for(handler).list_models())] == ["m1"]
    assert urls == ["http://localhost:5001/v1/models?all=true", "http://localhost:5001/v1/models"]


def test_local_connection_sends_no_auth():
    def handler(req):
        assert "authorization" not in req.headers
        return httpx.Response(200, json={"data": [{"id": "koboldcpp/x"}]})

    assert run(client_for(handler).list_models())[0].id == "koboldcpp/x"


def test_missing_key_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("TB_TEST_KEY", raising=False)
    # Says where to add the key in the page, without environment variables (2026-12-18).
    with pytest.raises(ApiError, match="has no API key yet: add it in Settings › Connections") as e:
        run(client_for(lambda r: httpx.Response(200, json={}), KEYED).list_models())
    assert "TB_TEST_KEY" not in str(e.value)
    assert KEYED.needs_key
    monkeypatch.setenv("TB_TEST_KEY", "k")
    assert not KEYED.needs_key


def test_http_error_message_extracted():
    def handler(req):
        return httpx.Response(401, json={"error": {"message": "invalid api key"}})

    with pytest.raises(ApiError) as e:
        run(client_for(handler).list_models())
    assert e.value.status == 401
    assert "invalid api key" in str(e.value)


def test_connection_refused_is_api_error():
    def handler(req):
        raise httpx.ConnectError("refused")

    with pytest.raises(ApiError, match="KoboldCpp"):
        run(client_for(handler).list_models())


def test_stream_request_body(api_key):
    seen = {}

    def handler(req):
        seen["body"] = json.loads(req.content)
        seen["url"] = str(req.url)
        return httpx.Response(200, content=sse(delta("Hi"), delta(finish="stop")))

    body = {"model": "m", "messages": [{"role": "user", "content": "x"}], "temperature": None, "top_p": 0.9}
    result = run(run_generation(client_for(handler, KEYED), body))
    assert seen["url"] == "https://api.example/v1/chat/completions"
    assert seen["body"] == {"model": "m", "messages": [{"role": "user", "content": "x"}], "top_p": 0.9, "stream": True}
    assert result.ok and result.parsed.content == "Hi" and result.finish_reason == "stop"


def test_curl_redacts_key(api_key):
    cmd = client_for(lambda r: None, KEYED).curl("chat/completions", {"model": "m", "x": None})
    assert "sk-secret" not in cmd
    assert "Bearer $TB_TEST_KEY" in cmd
    assert '"stream": true' in cmd and '"x"' not in cmd


# --------------------------------------------------------------------------- #
# Streaming + parsing
# --------------------------------------------------------------------------- #


def test_stream_with_reasoning_field_usage_and_comments():
    body = sse(
        ": OPENROUTER PROCESSING",
        delta(reasoning="Think"),
        delta(reasoning=" more."),
        delta(content="The door"),
        delta(content=" opens."),
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": {"completion_tokens": 7}},
    )
    events = []
    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=body)), {}, on_event=events.append))
    assert result.status == "completed"
    assert result.parsed.reasoning == "Think more."
    assert result.parsed.content == "The door opens."
    assert result.usage == {"completion_tokens": 7}
    assert len(result.raw_chunks) == 5
    assert result.first_token_s is not None
    assert [e.kind for e in events] == ["reasoning", "reasoning", "content", "content"]


def test_stream_inline_think_tags_split_across_chunks():
    pieces = ["<th", "ink>plan</th", "ink>\n\nRe", "ply."]
    body = sse(*[delta(p) for p in pieces])
    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=body)), {}, thinking=ThinkingConfig()))
    assert (result.parsed.reasoning, result.parsed.content) == ("plan", "Reply.")


def test_text_completion_chunks():
    body = sse({"choices": [{"text": "Once"}]}, {"choices": [{"text": " upon", "finish_reason": "length"}]})
    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=body)), {}, endpoint="completions"))
    assert result.parsed.content == "Once upon"
    assert result.finish_reason == "length"


def test_stream_without_done_marker_and_crlf():
    raw = b'data: {"choices":[{"delta":{"content":"a"}}]}\r\n\r\ndata: {"choices":[{"delta":{"content":"b"}}]}'
    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=raw)), {}))
    assert result.ok and result.parsed.content == "ab"


def test_http_error_on_stream_is_error_result_not_exception():
    handler = lambda r: httpx.Response(429, json={"error": {"message": "rate limited"}})
    result = run(run_generation(client_for(handler), {}))
    assert result.status == "error"
    assert result.error_status == 429
    assert "rate limited" in result.error
    assert result.parsed.content == ""


def test_broken_connection_is_marked_as_lost():
    async def broken():
        yield b'data: {"choices":[{"delta":{"content":"partial "}}]}\n\n'
        raise httpx.RemoteProtocolError("peer closed connection without sending complete message body")

    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=broken())), {}))
    assert result.status == "error" and result.connection_lost
    assert result.parsed.content.strip() == "partial"
    # An HTTP error or an error the server put in the stream is not a lost connection.
    assert not run(run_generation(client_for(lambda r: httpx.Response(429, json={})), {})).connection_lost


def test_error_object_inside_stream():
    body = sse(delta("partial "), {"error": {"message": "model crashed"}})
    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=body)), {}))
    assert result.status == "error"
    assert "model crashed" in result.error
    assert result.parsed.content == "partial"  # available, but the caller must not store it by default


def test_malformed_chunk_is_error():
    result = run(run_generation(client_for(lambda r: httpx.Response(200, content=b"data: {nope\n\n")), {}))
    assert result.status == "error"


# --------------------------------------------------------------------------- #
# Abort
# --------------------------------------------------------------------------- #


def test_abort_mid_stream_keeps_partial_and_closes_connection():
    closed = asyncio.Event()
    started = None

    class Hanging(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Partial text"}}]}\n\n'
            started.set()
            await asyncio.Event().wait()  # never sends more
            yield b""

        async def aclose(self):
            closed.set()

    async def scenario():
        nonlocal started
        started = asyncio.Event()
        abort = asyncio.Event()
        client = client_for(lambda r: httpx.Response(200, stream=Hanging()))
        task = asyncio.create_task(run_generation(client, {}, abort=abort))
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.sleep(0.01)
        abort.set()
        result = await asyncio.wait_for(task, 2)
        return result, closed.is_set()

    result, was_closed = run(scenario())
    assert result.status == "aborted"
    assert result.parsed.content == "Partial text"
    assert was_closed


def test_abort_before_start():
    async def scenario():
        abort = asyncio.Event()
        abort.set()
        body = sse(delta("never seen"))
        return await run_generation(client_for(lambda r: httpx.Response(200, content=body)), {}, abort=abort)

    result = run(scenario())
    assert result.status == "aborted"


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def test_default_connections_when_no_config(tmp_path):
    conns = load_connections(tmp_path / "missing.json")
    assert [c.id for c in conns] == ["featherless", "koboldcpp", "lmstudio"]
    assert conns[0].api_key_env == "FEATHERLESS_API_KEY"


def test_load_connections_from_file(tmp_path):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"connections": [{"id": "x", "base_url": "http://h:1/v1/", "mode": "text"}]}))
    (c,) = load_connections(p)
    assert (c.name, c.base_url, c.mode, c.supports_prefill) == ("x", "http://h:1/v1", "text", "unknown")


@pytest.mark.parametrize("text", ["{ broken", "[]", '{"connections": []}', '{"connections": [{"id": "x"}]}',
                                  '{"connections": [{"id": "x", "base_url": "http://h", "mode": "both"}]}',
                                  '{"connections": "x"}', "[" * 5000])
def test_an_unreadable_config_starts_with_the_defaults_and_says_why(tmp_path, text):
    """It used to stop the app at startup with a traceback."""
    p = tmp_path / "config.json"
    p.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_connections(p)
    conns, note = load_connections_or_defaults(p)
    assert [c.id for c in conns] == ["featherless", "koboldcpp", "lmstudio"]
    assert "could not be read" in note and "config.json.unreadable" in note
    assert p.read_text(encoding="utf-8") == text  # left as it is
    assert load_connections_or_defaults(tmp_path / "missing.json")[1] is None


def test_the_first_save_keeps_the_unreadable_config(tmp_path):
    import asyncio

    from tale_buffet.session import Session

    p = tmp_path / "config.json"
    p.write_text("{ broken", encoding="utf-8")
    (tmp_path / "config.json.unreadable").write_text("an older copy", encoding="utf-8")
    conns, note = load_connections_or_defaults(p)
    s = Session(conns, config_path=p)
    s.config_unreadable = note is not None
    asyncio.run(s.save_connection({"id": "mine", "name": "Mine", "base_url": "http://localhost:9/v1"}))
    assert (tmp_path / "config.json.unreadable-2").read_text(encoding="utf-8") == "{ broken"
    assert (tmp_path / "config.json.unreadable").read_text(encoding="utf-8") == "an older copy"
    assert "mine" in [c.id for c in load_connections(p)]
    asyncio.run(s.save_connection({"id": "mine2", "name": "Mine 2", "base_url": "http://localhost:9/v1"}))
    assert not (tmp_path / "config.json.unreadable-3").exists()  # only before the first save


def test_invalid_mode_rejected():
    with pytest.raises(ValueError):
        ConnectionProfile("x", "x", "http://h", mode="both")


def test_load_dotenv(tmp_path, monkeypatch):
    for k in ("TB_A", "TB_B", "TB_C", "TB_D"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TB_C", "from-env")
    p = tmp_path / ".env"
    p.write_text('# comment\nTB_A=plain\nexport TB_B="quoted value"\nTB_C=from-file\n\nnot a line\nTB_D=a=b\n')
    assert load_dotenv(p) == ["TB_A", "TB_B", "TB_D"]
    assert (os.environ["TB_A"], os.environ["TB_B"], os.environ["TB_C"], os.environ["TB_D"]) == (
        "plain", "quoted value", "from-env", "a=b",
    )


# Recorded from Featherless (deepseek-ai/DeepSeek-R1-Distill-Qwen-14B), 2026-11-05;
# ids shortened. Reasoning arrives in delta.reasoning, not inline tags.
FEATHERLESS_R1_RECORDED = rb"""data: {"id":"a25e","object":"chat.completion.chunk","created":1793862843,"model":"deepseek-ai/DeepSeek-R1-Distill-Qwen-14B","choices":[{"delta":{"reasoning":"Okay","role":"assistant"},"index":0,"finish_reason":null}]}

data: {"id":"a25e","object":"chat.completion.chunk","created":1793862843,"model":"deepseek-ai/DeepSeek-R1-Distill-Qwen-14B","choices":[{"delta":{"reasoning":", so"},"index":0,"finish_reason":null}]}

data: {"id":"a25e","object":"chat.completion.chunk","created":1793862843,"model":"deepseek-ai/DeepSeek-R1-Distill-Qwen-14B","choices":[{"delta":{"content":"\n\nHi"},"index":0,"finish_reason":null}]}

data: {"id":"a25e","object":"chat.completion.chunk","created":1793862843,"model":"deepseek-ai/DeepSeek-R1-Distill-Qwen-14B","choices":[{"delta":{"content":"!"},"index":0,"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":4,"total_tokens":12}}

data: [DONE]

"""


def test_recorded_featherless_reasoning_stream():
    handler = lambda r: httpx.Response(200, content=FEATHERLESS_R1_RECORDED)
    result = run(run_generation(client_for(handler), {}, thinking=ThinkingConfig()))
    assert result.status == "completed", result.error
    assert (result.parsed.reasoning, result.parsed.content) == ("Okay, so", "Hi!")
    assert result.finish_reason == "stop"
    assert result.usage["completion_tokens"] == 4
