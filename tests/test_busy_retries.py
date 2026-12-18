"""The provider is busy (docs/SPEC.md section 7, Busy provider; plan 2026-12-11):
classifying provider errors, automatic retries, Keep retrying / Switch model."""

import asyncio
import json
from email.utils import format_datetime
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

import tale_buffet.session as session_mod
from tale_buffet.client import ApiClient, ApiError, run_generation
from tale_buffet.config import ConnectionProfile
from tale_buffet.errors import EXPLANATIONS, classify_provider_error, cold_message, explain
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError

from test_session import FakeClient, chunk, collect, path, run

PROFILE = ConnectionProfile("local", "Local", "http://localhost:5001/v1", supports_prefill="true")  # Resume too


# --------------------------------------------------------------------------- #
# errors.classify_provider_error (pure)
# --------------------------------------------------------------------------- #


def body(code=None, message="nope", retry_after=None, top_code=False):
    err = {"message": message, "type": "rate_limit_error"}
    if code and not top_code:
        err["code"] = code
    out = {"error": err}
    if code and top_code:
        out["code"] = code
    if retry_after is not None:
        err["retry_after"] = retry_after
    return json.dumps(out)


@pytest.mark.parametrize("code,kind", [
    ("capacity_exhausted", "capacity"), ("request_throttled", "capacity"),
    ("concurrency_limit_exceeded", "concurrency"), ("model_switching_limit_exceeded", "model_switching"),
])
def test_featherless_codes(code, kind):
    pe = classify_provider_error(429, {}, body(code))
    assert (pe.kind, pe.code, pe.message, pe.status) == (kind, code, "nope", 429)
    assert classify_provider_error(429, {}, body(code, top_code=True)).kind == kind  # a top-level code


def test_retry_after_header_and_body():
    assert classify_provider_error(429, {"Retry-After": "7"}, body("capacity_exhausted")).retry_after_s == 7.0
    assert classify_provider_error(429, {"retry-after": "4"}, body(None)).retry_after_s == 4.0
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    date = format_datetime(now + timedelta(seconds=20), usegmt=True)
    pe = classify_provider_error(429, {"Retry-After": date}, body("capacity_exhausted"), now=now.timestamp())
    assert pe.retry_after_s == pytest.approx(20.0)
    assert classify_provider_error(429, {}, body("capacity_exhausted", retry_after=12)).retry_after_s == 12.0
    # The header wins over the body; no hint at all is None.
    assert classify_provider_error(429, {"Retry-After": "3"}, body("x", retry_after=12)).retry_after_s == 3.0
    assert classify_provider_error(429, {}, body("capacity_exhausted")).retry_after_s is None


def test_busy_statuses_and_unknown_codes_are_capacity():
    for status in (503, 529):
        assert classify_provider_error(status, {}, "Service Unavailable").kind == "capacity"
    assert classify_provider_error(429, {}, "").kind == "capacity"
    assert classify_provider_error(429, {}, body("something_new")).kind == "capacity"


def test_cold_model_and_other_errors():
    assert classify_provider_error(400, {}, body(None, "Model is cold, loading")).kind == "cold"
    assert classify_provider_error(400, {}, body(None, "The model is not loaded yet")).kind == "cold"
    assert classify_provider_error(400, {}, body(None, "max_tokens too large")).kind == "other"
    for status in (401, 403, 404, 500):
        assert classify_provider_error(status, {}, body(None)).kind == "other"


def test_in_stream_error_classified_the_same_way():
    data = {"error": {"message": "This model is temporarily at capacity.", "code": "capacity_exhausted"}}
    pe = classify_provider_error(None, None, data)
    assert pe.kind == "capacity" and pe.status is None
    assert classify_provider_error(None, None, {"error": {"message": "boom"}}).kind == "other"


def test_explanations_per_kind():
    cases = {
        "capacity": classify_provider_error(429, {}, body("capacity_exhausted")),
        "concurrency": classify_provider_error(429, {}, body("concurrency_limit_exceeded")),
        "model_switching": classify_provider_error(429, {}, body("model_switching_limit_exceeded")),
        "cold": classify_provider_error(400, {}, body(None, "Model is cold")),
    }
    for kind, pe in cases.items():
        assert explain(pe) == " — " + EXPLANATIONS[kind]
    assert "concurrency" not in EXPLANATIONS["capacity"]
    assert explain(classify_provider_error(500, {}, "")) == ""


def test_client_attaches_the_classification():
    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "5"}, json=json.loads(body("capacity_exhausted")))

    client = ApiClient(PROFILE, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = asyncio.run(run_generation(client, {}))
    assert result.status == "error" and result.nothing_arrived
    assert result.provider_error.kind == "capacity" and result.provider_error.retry_after_s == 5.0

    stream = (b'data: {"error": {"message": "at capacity", "code": "capacity_exhausted"}}\n\n')
    client = ApiClient(PROFILE, http=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=stream))))
    result = asyncio.run(run_generation(client, {}))
    assert result.provider_error.kind == "capacity" and result.provider_error.status is None


# --------------------------------------------------------------------------- #
# The session: automatic retries
# --------------------------------------------------------------------------- #


def busy(code="capacity_exhausted", status=429, retry_after=None):
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else {}
    text = body(code, "This model is temporarily at capacity." if code == "capacity_exhausted" else code)
    return ApiError(f"HTTP {status}: busy", status=status, body=text,
                    provider=classify_provider_error(status, headers, text))


def plain_error(status, message="boom", code=None):
    text = body(code, message)
    return ApiError(f"HTTP {status}: {message}", status=status, body=text,
                    provider=classify_provider_error(status, {}, text))


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.waits: list[float] = []
        self.abort_on: int | None = None  # abort during this wait (1-based)

    def __call__(self):
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(session_mod, "_monotonic", c)

    async def sleep(seconds, abort):
        c.waits.append(seconds)
        if c.abort_on == len(c.waits) and abort is not None:
            abort.set()
        if abort is not None and abort.is_set():
            return True
        c.t += seconds
        return False

    monkeypatch.setattr(Session, "_busy_sleep", staticmethod(sleep))
    return c


def make(models=("alpha-7b", "beta-70b", "deepseek-ai/DeepSeek-V4-Pro")):
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake)
    s.configure(model="alpha-7b")
    s._model_ids[PROFILE.id] = set(models)
    s._models[PROFILE.id] = [{"id": m, "context_length": 8192} for m in models]
    return s, fake


def test_capacity_twice_then_success(clock):
    s, fake = make()
    fake.scripts += [busy(), busy(), [chunk("The door opens.", finish="stop")]]
    events = run(collect(s.generate("send", "I open the door.")))
    waits = [e for e in events if e["type"] == "retry_wait"]
    assert [w["attempt"] for w in waits] == [1, 2]
    # Each wait is followed by the next attempt going out (the page stops its counter).
    kinds = [e["type"] for e in events if e["type"] in ("retry_wait", "retry_sent")]
    assert kinds == ["retry_wait", "retry_sent", "retry_wait", "retry_sent"]
    assert [e["attempt"] for e in events if e["type"] == "retry_sent"] == [2, 3]
    assert waits[0]["kind"] == "capacity" and waits[0]["code"] == "capacity_exhausted"
    assert waits[0]["model"] == "alpha-7b" and waits[0]["window_s"] == 180
    assert waits[0]["fallback"] == "deepseek-ai/DeepSeek-V4-Pro"
    assert events[-1]["status"] == "completed"
    assert path(s) == [("user", "I open the door."), ("assistant", "The door opens.")]
    assert all(2.0 <= w <= 3.0 for w in clock.waits) and len(clock.waits) == 2
    rec = s.last_record
    assert len(rec["attempts"]) == 2 and rec["attempts"][0]["code"] == "capacity_exhausted"
    assert rec["attempt_totals"]["attempts"] == 3
    assert rec["attempts"][0]["waited_s"] == pytest.approx(clock.waits[0], abs=0.01)
    assert len(fake.requests) == 3 and fake.requests[0] == fake.requests[2]


def test_first_attempt_through_has_no_attempts_in_the_record(clock):
    s, fake = make()
    run(collect(s.generate("send", "go")))
    assert "attempts" not in s.last_record


def test_retry_after_wins_with_caps(clock):
    s, fake = make()
    fake.scripts += [busy(retry_after=5), busy(retry_after=90), busy("concurrency_limit_exceeded"),
                     busy("concurrency_limit_exceeded", retry_after=90),
                     busy("concurrency_limit_exceeded", retry_after=500)]
    s.user_settings.set("busy_retry_window_s", 1800)
    run(collect(s.generate("send", "go")))
    # Capacity: Retry-After 5 s; 90 s capped at 30 s. Concurrency: 60 s, a longer
    # Retry-After 90 s, capped at 120 s.
    assert clock.waits == [5.0, 30.0, 60.0, 90.0, 120.0]


def test_capacity_then_concurrency(clock):
    s, fake = make()
    fake.scripts += [busy(), busy("concurrency_limit_exceeded")]
    run(collect(s.generate("send", "go")))
    assert 2.0 <= clock.waits[0] <= 3.0 and clock.waits[1] == 60.0


def test_window_runs_out(clock):
    s, fake = make()
    fake.scripts += [busy() for _ in range(200)]
    events = run(collect(s.generate("send", "go")))
    done = events[-1]
    assert done["status"] == "error" and path(s) == []
    assert s.pending_partial is None
    r = done["retry"]
    assert r["exhausted"] and r["kind"] == "capacity" and r["model"] == "alpha-7b"
    assert r["fallback"] == "deepseek-ai/DeepSeek-V4-Pro" and not r["one_off"]
    assert r["attempts"] == len(fake.requests) == len(clock.waits) + 1
    # No attempt started after 3:00 from the first refusal.
    assert sum(clock.waits) <= 180 and sum(clock.waits) + 3.0 > 180 - 3.0
    assert "The model is busy at the provider" in done["error"] and "concurrency" not in done["error"]


def test_error_after_content_is_held_not_retried(clock):
    s, fake = make()
    fake.scripts.append([chunk("Half a"), ApiError("error in stream: at capacity", provider=classify_provider_error(
        None, None, {"error": {"message": "at capacity", "code": "capacity_exhausted"}}))])
    events = run(collect(s.generate("send", "go")))
    assert len(fake.requests) == 1 and clock.waits == []
    assert s.pending_partial is not None and "retry" not in events[-1]


@pytest.mark.parametrize("error", [
    busy("model_switching_limit_exceeded"),
    plain_error(400, "Model is cold"),
    plain_error(401, "unauthorized"),
    plain_error(500, "boom"),
])
def test_never_retried(clock, error):
    s, fake = make()
    fake.scripts.append(error)
    events = run(collect(s.generate("send", "go")))
    assert len(fake.requests) == 1 and clock.waits == []
    assert events[-1]["status"] == "error" and "retry" not in events[-1]


def test_model_switching_and_cold_explanations(clock):
    s, fake = make()
    fake.scripts.append(busy("model_switching_limit_exceeded"))
    assert "Too many different models" in run(collect(s.generate("send", "go")))[-1]["error"]
    fake.scripts.append(plain_error(400, "Model is cold"))
    assert "alpha-7b isn't ready on Local yet." in run(collect(s.generate("send", "go")))[-1]["error"]


# --------------------------------------------------------------------------- #
# A cold model (2026-12-18): explained in plain words, Try again / another model
# --------------------------------------------------------------------------- #

FEATHERLESS_COLD = "The model `meta/Muse-Glimmer-30B-Fable-Distill` is not available for inference."


def test_featherless_not_available_for_inference_is_a_cold_model():
    pe = classify_provider_error(400, {}, body(None, FEATHERLESS_COLD))
    assert (pe.kind, pe.message, pe.busy) == ("cold", FEATHERLESS_COLD, False)
    assert classify_provider_error(404, {}, body(None, FEATHERLESS_COLD)).kind == "other"  # a 400 only


def test_cold_message_names_the_model_and_the_connection():
    head, text = cold_message("meta/M", "Featherless", FEATHERLESS_COLD, featherless=True)
    assert head == "meta/M isn't ready on Featherless yet."
    assert text.startswith("Featherless loads less-used models on demand; this one is not loaded right now "
                           f'(Featherless says: "{FEATHERLESS_COLD[:-1]}").')
    assert "not a problem with your story or settings" in text and "after a few minutes" in text
    head, text = cold_message("m", "My vLLM", "Model is warming up", featherless=False)
    assert head == "m isn't ready on My vLLM yet."
    assert "on demand" not in text and '(My vLLM says: "Model is warming up")' in text
    assert "says" not in cold_message("m", "X", None)[1]


def test_a_cold_model_leaves_the_story_and_offers_try_again(clock):
    s, fake = make()
    run(collect(s.generate("send", "Hi")))
    before = path(s)
    fake.scripts.append(plain_error(400, FEATHERLESS_COLD))
    done = run(collect(s.generate("send", "I open the door.")))[-1]
    assert len(fake.requests) == 2 and clock.waits == []  # still not retried automatically
    assert done["status"] == "error" and path(s) == before  # principle 5
    assert done["cold"] == {"head": "alpha-7b isn't ready on Local yet.", "text": done["cold"]["text"],
                            "model": "alpha-7b", "one_off": False}
    assert done["error"] == f'{done["cold"]["head"]} {done["cold"]["text"]}' and "on demand" not in done["error"]
    assert s.last_record["error"] == f"HTTP 400: {FEATHERLESS_COLD}"  # the Inspector keeps the provider's text
    fake.scripts.append([chunk("It opens.", finish="stop")])
    assert run(collect(s.rerun_failed()))[-1]["status"] == "completed"  # Try again: the same request
    assert path(s) == before + [("user", "I open the door."), ("assistant", "It opens.")]


def test_a_cold_model_can_be_sent_to_another_model(clock):
    s, fake = make()
    fake.scripts.append(plain_error(400, FEATHERLESS_COLD))
    run(collect(s.generate("send", "go")))
    fake.scripts.append([chunk("ok", finish="stop")])
    run(collect(s.rerun_failed("beta-70b")))  # Choose another model…
    assert s.model == "beta-70b" and fake.requests[-1]["model"] == "beta-70b"


def test_the_cold_message_says_featherless_on_featherless(clock):
    fl = ConnectionProfile("featherless", "Featherless", "https://api.featherless.ai/v1")
    fake = FakeClient(fl)
    s = Session([fl], client_factory=lambda p: fake)
    s.configure(model="meta/M")
    fake.scripts.append(plain_error(400, FEATHERLESS_COLD))
    done = run(collect(s.generate("send", "go")))[-1]
    assert done["cold"]["head"] == "meta/M isn't ready on Featherless yet."
    assert "Featherless loads less-used models on demand" in done["error"]


def test_abort_during_a_wait(clock):
    s, fake = make()
    clock.abort_on = 2
    fake.scripts += [busy(), busy(), busy()]
    events = run(collect(s.generate("send", "go")))
    assert events[-1]["status"] == "aborted"
    assert len(fake.requests) == 2  # no attempt after the abort
    assert s.pending_partial is None and path(s) == []
    assert events[-1]["retry"]["aborted"]
    assert s.last_record["status"] == "aborted"


def test_retry_off(clock):
    s, fake = make()
    s.user_settings.set("busy_retry", False)
    fake.scripts.append(busy())
    events = run(collect(s.generate("send", "go")))
    assert len(fake.requests) == 1 and not [e for e in events if e["type"] == "retry_wait"]
    r = events[-1]["retry"]
    assert not r["exhausted"] and r["kind"] == "capacity"
    assert "The model is busy at the provider" in events[-1]["error"]


def test_capacity_then_other_error_offers_no_rerun(clock):
    s, fake = make()
    fake.scripts += [busy(), plain_error(500)]
    events = run(collect(s.generate("send", "go")))
    assert "retry" not in events[-1]
    with pytest.raises(SessionError):
        run(collect(s.rerun_failed()))


def test_test_connection_never_retries(clock, tmp_path):
    from tale_buffet.presets import PresetStore
    from test_presets import copy_seeds

    copy_seeds(tmp_path / "presets")
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, presets=PresetStore(tmp_path / "presets"))
    fake.scripts.append(busy())
    out = run(s.test_connection("local", model="zai-org/GLM-5.3"))  # a preset with thinking: one request
    assert len(fake.requests) == 1 and clock.waits == []
    assert out["thinking"]["result"] == "error"


# --------------------------------------------------------------------------- #
# Keep retrying / Switch model
# --------------------------------------------------------------------------- #


def exhaust(s, fake, action="send", **kw):
    s.user_settings.set("busy_retry", False)  # one refusal ends it, as a window running out would
    fake.scripts.append(busy())
    events = run(collect(s.generate(action, **kw)))
    s.user_settings.set("busy_retry", True)
    assert events[-1]["retry"]
    return events[-1]


def test_rerun_after_failed_send_with_text(clock):
    s, fake = make()
    exhaust(s, fake, user_input="I open the door.")
    assert path(s) == []  # a failed Send adds no user turn
    fake.scripts.append([chunk("It opens.", finish="stop")])
    events = run(collect(s.rerun_failed()))
    assert events[0]["type"] == "start" and events[0]["input"] == "I open the door."
    assert events[-1]["status"] == "completed"
    assert path(s) == [("user", "I open the door."), ("assistant", "It opens.")]
    with pytest.raises(SessionError):  # ran: nothing left to run again
        run(collect(s.rerun_failed()))


def test_keep_retrying_continues_the_attempts(clock):
    s, fake = make()
    first = exhaust(s, fake, user_input="go")
    first_ts = s.last_record["timestamp"]
    fake.scripts += [busy(), [chunk("ok", finish="stop")]]
    run(collect(s.rerun_failed()))
    rec = s.last_record
    assert rec["rerun_of"] == first_ts and len(rec["attempts"]) == 2
    assert rec["attempt_totals"]["attempts"] == 3 and first["retry"]["attempts"] == 1


def test_rerun_continue_retry_resume_guided(clock):
    s, fake = make()
    run(collect(s.generate("send", "Hi")))
    # Continue (empty Send): a new assistant turn.
    exhaust(s, fake, user_input="")
    fake.scripts.append([chunk("More.", finish="stop")])
    run(collect(s.rerun_failed()))
    assert path(s) == [("user", "Hi"), ("assistant", "ok"), ("assistant", "More.")]
    # Retry: a sibling of the last reply.
    exhaust(s, fake, action="retry")
    fake.scripts.append([chunk("Other.", finish="stop")])
    run(collect(s.rerun_failed()))
    assert path(s)[-1] == ("assistant", "Other.")
    assert s.tale.tree.sibling_position(s.tale.tree.cursor) == (1, 2)
    # Resume: the reply continued.
    s.tale.tree.cursor_node.meta.finish_reason = "length"
    exhaust(s, fake, action="continue")
    fake.scripts.append([chunk(" And on.", finish="stop")])
    run(collect(s.rerun_failed()))
    assert path(s)[-1] == ("assistant", "Other. And on.")
    # Guided Retry: a sibling, with the critique.
    exhaust(s, fake, action="guided_retry", critique="too short")
    fake.scripts.append([chunk("Longer.", finish="stop")])
    run(collect(s.rerun_failed()))
    node = s.tale.tree.cursor_node
    assert node.content == "Longer." and node.meta.guided_retry_critique == "too short"


def test_switch_model_on_a_story_action(clock):
    s, fake = make()
    exhaust(s, fake, user_input="go")
    fake.scripts.append([chunk("ok", finish="stop")])
    run(collect(s.rerun_failed("deepseek-ai/DeepSeek-V4-Pro")))
    assert s.model == "deepseek-ai/DeepSeek-V4-Pro"
    assert fake.requests[-1]["model"] == "deepseek-ai/DeepSeek-V4-Pro"
    assert "attempts" not in s.last_record  # fresh numbering
    assert path(s) == [("user", "go"), ("assistant", "ok")]


def test_switch_model_on_a_one_off_request(clock, monkeypatch):
    s, fake = make()
    captured = {}

    async def fake_generate(**kw):
        captured.update(kw)
        yield {"type": "done", "status": "completed"}

    s._failed_run = {"call": {"action": "summarize", "user_input": "", "critique": "", "notes": "",
                              "template": None, "direction": "", "node_id": "n1", "scene_id": None, "pov": None,
                              "run": None},
                     "view": "story", "tree": s.tale.tree, "cursor": s.tale.tree.cursor, "model": "alpha-7b",
                     "connection": "local", "one_off": True, "attempts": [], "record": None}
    monkeypatch.setattr(s, "generate", fake_generate)
    run(collect(s.rerun_failed("beta-70b")))
    assert captured["run"]["model"] == {"connection": "local", "model": "beta-70b"}
    assert captured["node_id"] == "n1"
    assert s.model == "alpha-7b"  # the top bar keeps its model


def test_one_off_request_offers_rerun(clock):
    s, fake = make()
    for i in range(4):
        run(collect(s.generate("send", f"turn {i}")))
    s.user_settings.set("busy_retry", False)
    fake.scripts.append(busy())
    info = s.summarize_info(None)
    if not info["available"]:
        pytest.skip(info["reason"])
    events = run(collect(s.generate("summarize")))
    assert events[-1]["retry"]["one_off"]
    assert s._failed_run["one_off"] and s._failed_run["call"]["action"] == "summarize"


def test_rerun_refused_when_the_story_moved(clock):
    s, fake = make()
    run(collect(s.generate("send", "Hi")))
    exhaust(s, fake, user_input="go")
    s.undo()
    with pytest.raises(SessionError):
        run(collect(s.rerun_failed()))


# --------------------------------------------------------------------------- #
# The fallback model
# --------------------------------------------------------------------------- #


def test_fallback_rules(clock):
    s, _ = make(models=("alpha-7b", "zai-org/GLM-5.3", "google/gemma-4-31B-it"))
    # DeepSeek V4 is not on this connection: GLM-5.3 is offered.
    assert s.busy_fallback("local", "alpha-7b") == "zai-org/GLM-5.3"
    # Not the failing model itself.
    assert s.busy_fallback("local", "zai-org/GLM-5.3") == "google/gemma-4-31B-it"
    # Not one that was busy in the last 3 minutes.
    s._busy_models[("local", "zai-org/GLM-5.3")] = clock.t - 60
    assert s.busy_fallback("local", "alpha-7b") == "google/gemma-4-31B-it"
    s._busy_models[("local", "zai-org/GLM-5.3")] = clock.t - 200
    assert s.busy_fallback("local", "alpha-7b") == "zai-org/GLM-5.3"
    # None qualifies.
    s.user_settings.set("busy_fallback_models", "nobody/none\nalpha-7b")
    assert s.busy_fallback("local", "alpha-7b") is None


def test_fallback_from_recent_models(clock, tmp_path):
    from tale_buffet.appstate import AppState

    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, app_state=AppState(tmp_path / "app_state.json"))
    assert s.busy_fallback("local", "alpha-7b") is None  # no list loaded, no recent models
    s._remember_recent_model("local", "zai-org/GLM-5.3")
    assert s.busy_fallback("local", "alpha-7b") == "zai-org/GLM-5.3"


# --------------------------------------------------------------------------- #
# The server
# --------------------------------------------------------------------------- #


def sse_events(resp):
    return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:")]


def test_rerun_endpoint(clock):
    s, fake = make()
    client = TestClient(create_app(s))
    s.user_settings.set("busy_retry", False)
    fake.scripts.append(busy())
    events = sse_events(client.post("/api/generate", json={"action": "send", "input": "go"}))
    assert events[-1]["retry"]["kind"] == "capacity"
    fake.scripts.append([chunk("ok", finish="stop")])
    events = sse_events(client.post("/api/rerun", json={"model": "beta-70b"}))
    assert events[-1]["status"] == "completed" and s.model == "beta-70b"
    resp = client.post("/api/rerun", json={})
    assert resp.status_code == 400
