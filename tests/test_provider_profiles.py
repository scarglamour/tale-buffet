"""Provider profiles (docs/plans/2026-12-04-provider-profiles.md): connection
templates, thinking styles (template_kwargs / openrouter / openai_effort), text
mode per connection, and reasoning read from a separate response field."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tale_buffet.client import ApiClient, ApiError, StreamChunk, run_generation, thinking_body
from tale_buffet.config import (CONNECTION_TEMPLATES, ConnectionProfile, connection_template, load_connections,
                                save_connections)
from tale_buffet.logs import GenerationLog
from tale_buffet.presets import PresetError, PresetStore, match_preset, request_fields, thinking_state
from tale_buffet.server import create_app
from tale_buffet.session import NO_TEXT_MODE_WARNING, Session
from tale_buffet.thinking import ThinkingConfig, ThinkingParser, parse_message, replay

from test_session import FakeClient, chunk, collect, run

ROOT = Path(__file__).resolve().parent.parent
PINNED = Path(__file__).parent / "fixtures" / "thinking_body_template_kwargs.json"


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    s = PresetStore(tmp_path_factory.mktemp("user_presets"), builtin=ROOT / "presets")
    assert s.errors == {}
    return s


# --------------------------------------------------------------------------- #
# thinking_body
# --------------------------------------------------------------------------- #


def test_template_kwargs_output_is_unchanged_for_every_builtin(store):
    """Pinned before the thinking styles were added: the default style sends
    exactly what every built-in preset sent before."""
    pinned = json.loads(PINNED.read_text(encoding="utf-8"))
    now = {}
    for p in store.presets:
        efforts = [None] + list((p.get("reasoning") or {}).get("effort_values") or [])
        for on in (True, False):
            for e in efforts:
                key = f"{p['id']}|{'on' if on else 'off'}|{e}"
                now[key] = request_fields(p, thinking=on, effort=e)
                assert request_fields(p, thinking=on, effort=e, thinking_style="template_kwargs") == now[key]
    assert now == pinned


def test_glm_in_each_style(store):
    glm = store.get("glm-5.3")
    assert thinking_body(glm, True, "low", "template_kwargs") == {
        "chat_template_kwargs": {"clear_thinking": True, "reasoning_effort": "low"}}
    assert thinking_body(glm, True, None, "template_kwargs")["chat_template_kwargs"]["reasoning_effort"] == "high"
    assert thinking_body(glm, False, "low", "template_kwargs") == {"chat_template_kwargs": {"clear_thinking": True}}
    # OpenRouter: no template kwargs; effort low / high / max pass through
    assert thinking_body(glm, True, "max", "openrouter") == {"reasoning": {"enabled": True, "effort": "max"}}
    assert thinking_body(glm, True, None, "openrouter") == {"reasoning": {"enabled": True, "effort": "high"}}
    assert thinking_body(glm, False, "max", "openrouter") == {"reasoning": {"enabled": False}}
    # reasoning_effort APIs
    assert thinking_body(glm, True, "low", "openai_effort") == {"reasoning_effort": "low"}
    assert thinking_body(glm, True, None, "openai_effort") == {"reasoning_effort": "high"}
    assert thinking_body(glm, False, "low", "openai_effort") == {"reasoning_effort": "none"}
    with pytest.raises(PresetError):
        thinking_body(glm, True, "medium", "openrouter")


def test_deepseek_without_effort_values(store):
    ds = store.get("deepseek-v4")
    assert thinking_body(ds, True, None, "template_kwargs") == {"chat_template_kwargs": {"thinking": True}}
    assert thinking_body(ds, False, None, "template_kwargs") == {"chat_template_kwargs": {"thinking": False}}
    # effort only when the preset lists effort values
    assert thinking_body(ds, True, None, "openrouter") == {"reasoning": {"enabled": True}}
    assert thinking_body(ds, False, None, "openrouter") == {"reasoning": {"enabled": False}}
    assert thinking_body(ds, True, None, "openai_effort") == {"reasoning_effort": "medium"}
    assert thinking_body(ds, False, None, "openai_effort") == {"reasoning_effort": "none"}


def test_kimi_cannot_switch_off(store):
    kimi = store.get("kimi-k3.1")
    assert thinking_body(kimi, True, "max", "template_kwargs") == {"reasoning_effort": "max"}
    assert thinking_body(kimi, True, "low", "openrouter") == {"reasoning": {"enabled": True, "effort": "low"}}
    assert thinking_body(kimi, True, None, "openai_effort") == {"reasoning_effort": "high"}
    # can_disable false: nothing is sent for off (and the toggle stays locked on)
    assert thinking_body(kimi, False, None, "openai_effort") == {}
    assert thinking_body(kimi, False, None, "openrouter") == {}
    for style in ("template_kwargs", "openrouter", "openai_effort"):
        assert thinking_state(kimi, False, "chat", style) == (True, False)


def test_gemma_in_each_style(store):
    g = store.get("gemma-4")
    assert thinking_body(g, True, None, "template_kwargs") == {"chat_template_kwargs": {"enable_thinking": True}}
    assert thinking_body(g, True, None, "openrouter") == {"reasoning": {"enabled": True}}
    assert thinking_body(g, False, None, "openrouter") == {"reasoning": {"enabled": False}}
    assert thinking_body(g, True, None, "openai_effort") == {"reasoning_effort": "medium"}
    # the sampling values still come first in the whole body
    assert request_fields(g, thinking=False, thinking_style="openai_effort") == {
        "temperature": 1.0, "top_p": 0.95, "top_k": 64, "reasoning_effort": "none"}


def test_openrouter_effort_mapping_and_other_extra_body_keys():
    p = {"id": "x", "reasoning": {"supported": True, "effort_values": ["minimal", "medium", "xhigh", "odd"],
                                  "effort_param": "chat_template_kwargs.effort"},
         "chat_mode": {"extra_body": {"chat_template_kwargs": {"a": 1}, "top_a": 0.1},
                       "thinking_on": {"chat_template_kwargs": {"t": True}, "keep": 1}}}
    assert thinking_body(p, True, "minimal", "openrouter") == {"top_a": 0.1, "keep": 1,
                                                                "reasoning": {"enabled": True, "effort": "low"}}
    assert thinking_body(p, True, "xhigh", "openrouter")["reasoning"]["effort"] == "high"
    assert thinking_body(p, True, "medium", "openrouter")["reasoning"]["effort"] == "medium"
    assert thinking_body(p, True, "odd", "openrouter")["reasoning"] == {"enabled": True}  # no near value: not sent
    assert "chat_template_kwargs" not in json.dumps(thinking_body(p, True, "xhigh", "openai_effort"))
    assert thinking_body(p, True, "xhigh", "openai_effort")["reasoning_effort"] == "xhigh"


def test_a_preset_without_reasoning_or_none_sends_no_switch():
    p = {"id": "x", "reasoning": {}, "chat_mode": {"extra_body": {"chat_template_kwargs": {"a": 1}, "b": 2}}}
    assert thinking_body(p, True, None, "openrouter") == {"b": 2}
    assert thinking_body(p, True, None, "template_kwargs") == {"chat_template_kwargs": {"a": 1}, "b": 2}
    assert thinking_body(None, True, None, "openrouter") == {}


def test_text_mode_requests_carry_sampling_only(store):
    assert request_fields(store.get("glm-5.3"), thinking=True, mode="text", thinking_style="openrouter") == {
        "temperature": 1.0, "top_p": 0.95}


def test_chat_template_lock_applies_to_template_kwargs_only(store):
    """GLM's `chat_mode.can_disable_thinking: false` records that Featherless
    ignores the template switch; a gateway gets its own off request."""
    glm = store.get("glm-5.3")
    assert thinking_state(glm, False, "chat", "template_kwargs") == (True, False)
    assert thinking_state(glm, False, "chat", "openrouter") == (False, True)
    assert thinking_state(glm, False, "chat", "openai_effort") == (False, True)


# --------------------------------------------------------------------------- #
# Gateway model ids
# --------------------------------------------------------------------------- #

GATEWAY_IDS = {
    "deepseek/deepseek-v4-pro": "deepseek-v4",
    "deepseek/deepseek-v3.2": "deepseek-v3.2",
    "deepseek/deepseek-v3.2-speciale": None,
    "z-ai/glm-5.2": "glm-5.3",
    "z-ai/glm-5.3": "glm-5.3",
    "moonshotai/kimi-k3.1-pro": "kimi-k3.1",
    "google/gemma-4-31b-it": "gemma-4",
    # NanoGPT: ids vary, some with a :thinking variant
    "deepseek-ai/DeepSeek-V4-Pro": "deepseek-v4",
    "deepseek-v4-pro:thinking": "deepseek-v4",
    "zai-org/GLM-5.2:thinking": "glm-5.3",
    "moonshotai/Kimi-K3.1-Pro": "kimi-k3.1",
}


@pytest.mark.parametrize("model, expected", GATEWAY_IDS.items())
def test_gateway_ids_resolve(store, model, expected):
    assert match_preset(model, store.presets).id == expected


# --------------------------------------------------------------------------- #
# Reasoning from a field
# --------------------------------------------------------------------------- #

TAGS = ThinkingConfig(think_open="<think>", think_close="</think>")


@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
def test_streamed_reasoning_field(field):
    p = ThinkingParser(TAGS)
    events = []
    for d in ({field: "Plan the "}, {field: "scene."}, {"content": "The door opens."}):
        events += p.feed_delta(d)
    events += p.finish()
    out = p.result()
    assert (out.reasoning, out.content, out.flags) == ("Plan the scene.", "The door opens.", [])
    assert replay(events) == ("Plan the scene.", "The door opens.")


@pytest.mark.parametrize("field", ["reasoning", "reasoning_content"])
def test_non_streamed_message(field):
    msg = {"role": "assistant", "content": "The door opens.", field: "Plan."}
    out = parse_message(msg, TAGS)
    assert (out.reasoning, out.content) == ("Plan.", "The door opens.")
    data = {"choices": [{"message": msg, "finish_reason": "stop"}]}
    assert StreamChunk(data, json.dumps(data)).delta is msg


def test_field_wins_over_tags_and_the_tags_stay():
    out = parse_message({"reasoning": "Real plan.", "content": "<think>echo</think>The door opens."}, TAGS)
    assert out.reasoning == "Real plan."
    assert out.content == "<think>echo</think>The door opens."
    assert any("separate field" in f for f in out.flags)


def test_tags_alone_still_work_and_no_reasoning_is_none():
    out = parse_message({"content": "<think>plan</think>Reply."}, TAGS)
    assert (out.reasoning, out.content, out.flags) == ("plan", "Reply.", [])
    out = parse_message({"content": "Reply.", "reasoning": None}, TAGS)
    assert (out.reasoning, out.content) == (None, "Reply.")


def test_a_json_answer_to_a_streamed_request_is_read_whole():
    msg = {"role": "assistant", "content": "Hi.", "reasoning": "Greet."}

    def handler(request):
        return httpx.Response(200, json={"choices": [{"message": msg, "finish_reason": "stop"}]})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = ApiClient(ConnectionProfile("x", "X", "http://h/v1"), http=http)
            return await run_generation(client, {"model": "m", "messages": []}, thinking=TAGS)

    r = asyncio.run(go())
    assert r.ok and (r.parsed.reasoning, r.parsed.content, r.finish_reason) == ("Greet.", "Hi.", "stop")


# --------------------------------------------------------------------------- #
# Profiles and templates
# --------------------------------------------------------------------------- #


def test_templates_fill_the_expected_values():
    by = {t["template"]: t for t in CONNECTION_TEMPLATES}
    assert [t["label"] for t in CONNECTION_TEMPLATES] == [
        "Featherless", "OpenRouter", "NanoGPT", "KoboldCpp (local)", "LM Studio (local)", "Custom"]
    assert connection_template("openrouter") == {
        "id": "openrouter", "name": "OpenRouter", "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY", "thinking_style": "openrouter", "text_mode_allowed": False,
        "mode": "chat", "supports_prefill": "unknown"}
    nano = connection_template("nanogpt")
    assert (nano["base_url"], nano["api_key_env"], nano["thinking_style"], nano["text_mode_allowed"]) == (
        "https://nano-gpt.com/api/v1", "NANOGPT_API_KEY", "openai_effort", False)
    # the Featherless and local rows match the shipped defaults
    from tale_buffet.config import DEFAULT_CONNECTIONS
    for d in DEFAULT_CONNECTIONS:
        t = by[d.id]
        assert (t["base_url"], t["api_key_env"], t["thinking_style"], t["text_mode_allowed"]) == (
            d.base_url, d.api_key_env, d.thinking_style, d.text_mode_allowed)
    assert by["custom"]["api_key_env"] is None and by["custom"]["thinking_style"] == "template_kwargs"
    for t in CONNECTION_TEMPLATES:
        if t["base_url"]:
            ConnectionProfile.from_dict({k: v for k, v in t.items() if k not in ("template", "label")})
    with pytest.raises(ValueError):
        connection_template("nope")


def test_an_old_profile_reads_as_template_kwargs(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"connections": [{"id": "a", "base_url": "http://a/v1", "mode": "text"}]}))
    [p] = load_connections(cfg)
    assert (p.thinking_style, p.text_mode_allowed, p.mode) == ("template_kwargs", True, "text")
    p2 = ConnectionProfile("b", "B", "http://b/v1", thinking_style="openrouter", text_mode_allowed=False)
    save_connections(cfg, [p, p2])
    assert [(c.thinking_style, c.text_mode_allowed) for c in load_connections(cfg)] == [
        ("template_kwargs", True), ("openrouter", False)]


def test_profile_validation():
    with pytest.raises(ValueError):
        ConnectionProfile("x", "X", "http://h", thinking_style="anthropic")
    with pytest.raises(ValueError):
        ConnectionProfile("x", "X", "http://h", text_mode_allowed="no")
    # text mode not offered: the profile's default mode follows
    assert ConnectionProfile("x", "X", "http://h", mode="text", text_mode_allowed=False).mode == "chat"


# --------------------------------------------------------------------------- #
# Session
# --------------------------------------------------------------------------- #

KEY = "or-secret-key-1234567890"
ROUTER = ConnectionProfile("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "TB_OR_API_KEY",
                           thinking_style="openrouter", text_mode_allowed=False)


def make(tmp_path, profile=ROUTER, model="z-ai/glm-5.2"):
    fake = FakeClient(profile)
    s = Session([profile], client_factory=lambda p: fake,
                presets=PresetStore(tmp_path / "presets", builtin=ROOT / "presets"),
                log=GenerationLog(tmp_path / "logs"), write_logs=True)
    s.configure(model=model)
    return s, fake


def test_a_gateway_turn_sends_the_translated_body(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_OR_API_KEY", KEY)
    s, fake = make(tmp_path)
    assert s.view()["thinking"]["can_toggle"] and s.view()["thinking"]["locked"] is None
    fake.scripts.append([chunk(reasoning="Plan."), chunk("The door opens.", finish="stop")])
    run(collect(s.generate("send", "go")))
    body = fake.requests[-1]
    assert body["reasoning"] == {"enabled": True, "effort": "high"}
    assert "chat_template_kwargs" not in json.dumps(body)
    rec = s.last_record
    assert rec["thinking_style"] == "openrouter" and rec["parsed"]["reasoning"] == "Plan."
    s.set_thinking(False)
    run(collect(s.generate("send", "again")))
    assert fake.requests[-1]["reasoning"] == {"enabled": False}
    # no key in the record or the log
    assert KEY not in json.dumps(s.last_record)
    for f in (tmp_path / "logs").rglob("*.jsonl"):
        assert KEY not in f.read_text(encoding="utf-8")
    with TestClient(create_app(s)) as http:
        assert KEY not in http.get("/api/inspector").text


def test_text_mode_off_for_the_connection(tmp_path):
    s, fake = make(tmp_path)
    s.configure(mode="text")
    v = s.view()
    assert v["text_mode_allowed"] is False and v["send_mode"] == "chat"
    assert NO_TEXT_MODE_WARNING in v["warnings"]
    run(collect(s.generate("send", "go")))
    assert fake.endpoints[-1] == "chat/completions"
    # Resume does not route through Text Completions either
    assert s._continue_route(s.active_preset().preset, False)["mode"] != "text"
    assert "off for this connection" in s._continue_route(s.active_preset().preset, True)["reason"]


def test_connection_save_keeps_the_new_fields(tmp_path):
    s, _ = make(tmp_path)
    with TestClient(create_app(s)) as http:
        r = http.get("/api/connections").json()
        assert [t["template"] for t in r["templates"]][:3] == ["featherless", "openrouter", "nanogpt"]
        conn = {**connection_template("nanogpt")}
        r = http.post("/api/connections/save", json={"connection": conn}).json()
        saved = next(c for c in r["connections"] if c["id"] == "nanogpt")
        assert (saved["thinking_style"], saved["text_mode_allowed"]) == ("openai_effort", False)
        bad = http.post("/api/connections/save", json={"connection": {**conn, "id": "n2", "thinking_style": "x"}})
        assert bad.status_code == 400


class ThinkingFake(FakeClient):
    def __init__(self, profile, script):
        super().__init__(profile)
        self.scripts.append(script)


@pytest.mark.parametrize("script, result", [
    ([chunk(reasoning="Blue."), chunk("Blue", finish="stop")], ("works", "separate field")),
    ([chunk("<think>sky</think>Blue", finish="stop")], ("works", "tags")),
    ([chunk("Blue", finish="stop")], ("no_reasoning", "without reasoning")),
    (ApiError("HTTP 400: reasoning not supported", status=400), ("not_supported", "HTTP 400")),
])
def test_connection_test_reports_thinking(tmp_path, script, result):
    fake = ThinkingFake(ROUTER, script)
    s = Session([ROUTER], client_factory=lambda p: fake,
                presets=PresetStore(tmp_path / "presets", builtin=ROOT / "presets"))
    r = run(s.test_connection("openrouter", model="z-ai/glm-5.2"))
    assert r["ok"] and r["thinking"]["result"] == result[0] and result[1] in r["thinking"]["detail"]
    assert fake.requests[-1]["reasoning"]["enabled"] is True and fake.requests[-1]["max_tokens"] <= 1024
    assert r["thinking"]["thinking_style"] == "openrouter"


def test_connection_test_without_a_model_or_reasoning(tmp_path):
    fake = FakeClient(ROUTER)
    s = Session([ROUTER], client_factory=lambda p: fake,
                presets=PresetStore(tmp_path / "presets", builtin=ROOT / "presets"))
    assert "thinking" not in run(s.test_connection("openrouter"))
    assert run(s.test_connection("openrouter", model="meta-llama/llama-3.3-70b"))["thinking"]["result"] == "not_supported"
    assert fake.requests == []  # nothing was generated
