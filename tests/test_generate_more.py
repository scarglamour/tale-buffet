"""Step 8: Text Completions mode, Generate More, continuing a cut-off reasoning."""

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.client import StreamChunk
from tale_buffet.config import ConnectionProfile
from tale_buffet.presets import PresetStore
from tale_buffet.server import create_app, sse_stream
from tale_buffet.session import NO_REASONING_FLAG, NO_TEXT_TEMPLATE_WARNING, Session, SessionError

from test_presets import copy_seeds
from test_session import PROFILE, FakeClient, chunk, collect, path, run

DEEPSEEK = "deepseek-ai/DeepSeek-V4-Pro"
FEATHERLESS = ConnectionProfile("featherless", "Featherless", "https://api.featherless.ai/v1", None)
PREFILL = ConnectionProfile("prefill", "Prefill", "http://localhost:1/v1", supports_prefill="true")


def text_chunk(text=None, finish=None, reasoning=None):
    """A Text Completions stream chunk (choices[0].text, optionally a reasoning field)."""
    choice = {"text": text or "", "finish_reason": finish}
    if reasoning is not None:
        choice["reasoning"] = reasoning
    data = {"choices": [choice]}
    return StreamChunk(data=data, raw=json.dumps(data))


# A thinking model whose preset has no text_mode template (Chat Completions only).
NO_TEXT = "acme/NoText-1"
NO_TEXT_PRESET = {
    "id": "no-text", "match": ["(?i)notext"],
    "reasoning": {"supported": True, "can_disable": True, "default_thinking": True,
                  "think_open": "<think>", "think_close": "</think>"},
    "text_mode": None,
    "chat_mode": {"thinking_on": {}, "thinking_off": {}},
}


def make(tmp_path, model=DEEPSEEK, profiles=(FEATHERLESS,)):
    fake = FakeClient(profiles[0])
    folder = copy_seeds(tmp_path / "presets")
    (folder / "no-text.json").write_text(json.dumps(NO_TEXT_PRESET), encoding="utf-8")
    s = Session(list(profiles), client_factory=lambda p: fake, presets=PresetStore(folder))
    s.configure(model=model)
    return s, fake


def cut_off_thinking(s, fake):
    """Send; the model only thinks and hits max output."""
    fake.scripts.append([chunk(reasoning="Let me think about the deli", finish="length")])
    return run(collect(s.generate("send", "Go")))


# --------------------------------------------------------------------------- #
# A thinking-only reply is held aside, not thrown away
# --------------------------------------------------------------------------- #


def test_cut_off_thinking_is_held_as_a_partial(tmp_path):
    s, fake = make(tmp_path)
    events = cut_off_thinking(s, fake)
    done = events[-1]
    assert done["status"] == "reasoning_only"
    assert any("output limit" in f for f in done["flags"])
    assert path(s) == []  # the story is unchanged until the user decides
    p = s.view()["pending_partial"]
    assert p["kind"] == "cutoff" and p["reasoning"] == "Let me think about the deli" and p["can_continue"]

    s.resolve_partial(keep=True)
    turns = s.tale.tree.path()
    assert [(n.role, n.content) for n in turns] == [("user", "Go"), ("assistant", "")]
    assert turns[-1].reasoning == "Let me think about the deli"
    assert s.view()["continue"] == {
        "available": True, "reason": "via Text Completions with the preset's template", "mode": "text", "reasoning": True,
    }


def test_thinking_only_without_length_is_reasoning_only_kind(tmp_path):
    s, fake = make(tmp_path)
    fake.scripts.append([chunk(reasoning="hmm", finish="stop")])
    run(collect(s.generate("send", "Go")))
    assert s.view()["pending_partial"]["kind"] == "reasoning_only"


def test_discarding_the_cut_off_leaves_the_story_unchanged(tmp_path):
    s, fake = make(tmp_path)
    cut_off_thinking(s, fake)
    s.resolve_partial(keep=False)
    assert path(s) == [] and s.pending_partial is None


# --------------------------------------------------------------------------- #
# Continuing the reasoning
# --------------------------------------------------------------------------- #


def test_continue_reasoning_uses_text_completions_and_appends(tmp_path):
    s, fake = make(tmp_path)
    cut_off_thinking(s, fake)
    s.resolve_partial(keep=True)
    node_id = s.tale.tree.cursor

    fake.scripts.append([text_chunk(" counter. Done."), text_chunk("</think>\n\nShe smiled."), text_chunk(finish="stop")])
    events = run(collect(s.generate("continue")))
    assert events[0]["type"] == "start" and events[0]["mode"] == "text"
    assert events[0]["base"]["reasoning"] == "Let me think about the deli"
    assert events[-1]["status"] == "completed" and events[-1]["node_id"] == node_id

    assert fake.endpoints[-1] == "completions"
    body = fake.requests[-1]
    assert "messages" not in body and "chat_template_kwargs" not in body
    assert body["prompt"].endswith("<｜User｜>Go<｜Assistant｜><think>Let me think about the deli")
    assert body["stop"] == ["<｜end▁of▁sentence｜>", "<｜User｜>"]
    assert body["temperature"] == 1.0 and body["max_tokens"] == s.max_tokens

    node = s.tale.tree.get(node_id)
    assert node.reasoning == "Let me think about the deli counter. Done."
    assert node.content == "She smiled."
    assert len(s.tale.tree.path()) == 2  # same node, no new turn
    assert s.last_record["mode"] == "text" and s.last_record["url"].endswith("/completions")
    assert s.last_record["action"] == "continue"


def test_continue_reasoning_with_server_side_split(tmp_path):
    """The shape Featherless actually streams on /completions (recorded 2026-11-10)."""
    s, fake = make(tmp_path)
    cut_off_thinking(s, fake)
    s.resolve_partial(keep=True)
    fake.scripts.append([
        text_chunk(reasoning=" counter."), text_chunk(reasoning=" Done."),
        text_chunk("She "), text_chunk("smiled."), text_chunk(finish="stop"),
    ])
    run(collect(s.generate("continue")))
    node = s.tale.tree.cursor_node
    assert node.reasoning == "Let me think about the deli counter. Done."
    assert node.content == "She smiled."


def test_continue_reasoning_cut_off_again_still_appends(tmp_path):
    s, fake = make(tmp_path)
    cut_off_thinking(s, fake)
    s.resolve_partial(keep=True)
    fake.scripts.append([text_chunk(" and more", finish="length")])
    events = run(collect(s.generate("continue")))
    assert events[-1]["status"] == "completed"
    node = s.tale.tree.cursor_node
    assert node.reasoning == "Let me think about the deli and more" and node.content == ""
    assert s.view()["continue"]["reasoning"] is True


def test_continue_reasoning_needs_a_text_template(tmp_path):
    s, fake = make(tmp_path, model=NO_TEXT)
    cut_off_thinking(s, fake)
    assert s.view()["pending_partial"]["can_continue"] is False
    s.resolve_partial(keep=True)
    info = s.view()["continue"]
    assert info["available"] is False and "text_mode" in info["reason"]
    with pytest.raises(SessionError, match="Text Completions"):
        run(collect(s.generate("continue")))


# --------------------------------------------------------------------------- #
# Generate More on reply text
# --------------------------------------------------------------------------- #


def test_generate_more_appends_reply_text_via_text_mode(tmp_path):
    s, fake = make(tmp_path)
    fake.scripts.append([chunk("She opened the door", finish="length")])
    run(collect(s.generate("send", "Go")))
    node_id = s.tale.tree.cursor

    fake.scripts.append([text_chunk(" and stepped out."), text_chunk(finish="stop")])
    run(collect(s.generate("continue")))
    assert fake.requests[-1]["prompt"].endswith("<｜User｜>Go<｜Assistant｜></think>She opened the door")
    node = s.tale.tree.get(node_id)
    assert node.content == "She opened the door and stepped out."
    assert not node.meta.edited


def test_generate_more_runaway_trims_relative_to_whole_turn(tmp_path):
    s, fake = make(tmp_path)
    fake.scripts.append([chunk("Start.", finish="length")])
    run(collect(s.generate("send", "Go")))
    fake.scripts.append([text_chunk(" More.<think>new turn", finish="stop")])
    run(collect(s.generate("continue")))
    assert s.runaway["trimmed"] == "Start. More."
    s.trim_runaway()
    assert s.tale.tree.cursor_node.content == "Start. More."


def test_generate_more_aborted_keep_partial_appends(tmp_path):
    s, fake = make(tmp_path)
    fake.scripts.append([chunk("Start.", finish="length")])
    run(collect(s.generate("send", "Go")))

    async def continue_then_abort():
        fake.hang = asyncio.Event()
        fake.scripts.append([text_chunk(" Partial")])
        events = []

        async def consume():
            async for ev in s.generate("continue"):
                events.append(ev)

        task = asyncio.create_task(consume())
        while not any(e["type"] == "content" for e in events):
            assert not task.done(), "the generation ended before any text arrived"
            await asyncio.sleep(0.005)
        s.abort()
        await asyncio.wait_for(task, 2)
        return events

    events = run(continue_then_abort())
    assert events[-1]["status"] == "aborted"
    assert s.tale.tree.cursor_node.content == "Start."  # untouched until kept
    assert s.view()["pending_partial"]["action"] == "continue"
    s.resolve_partial(keep=True)
    assert s.tale.tree.cursor_node.content == "Start. Partial"
    assert len(s.tale.tree.path()) == 2


def test_generate_more_unavailable_in_chat_without_prefill_support(tmp_path):
    s, fake = make(tmp_path, model="some/unknown-model")  # no preset: no text template
    fake.scripts.append([chunk("Cut", finish="length")])
    run(collect(s.generate("send", "Go")))
    info = s.view()["continue"]
    assert info["available"] is False and "supports_prefill" in info["reason"]
    with pytest.raises(SessionError):
        run(collect(s.generate("continue")))


def test_generate_more_uses_chat_prefill_when_supported(tmp_path):
    s, fake = make(tmp_path, model="some/unknown-model", profiles=(PREFILL,))
    fake.scripts.append([chunk("Start", finish="length")])
    run(collect(s.generate("send", "Go")))
    assert s.view()["continue"]["mode"] == "chat"
    fake.scripts.append([chunk(" here.", finish="stop")])
    run(collect(s.generate("continue")))
    assert fake.endpoints[-1] == "chat/completions"
    assert fake.requests[-1]["messages"][-1] == {"role": "assistant", "content": "Start"}
    assert s.tale.tree.cursor_node.content == "Start here."


def test_generate_more_needs_an_assistant_turn(tmp_path):
    s, _ = make(tmp_path)
    assert s.view()["continue"]["available"] is False
    with pytest.raises(SessionError, match="cut off"):
        run(collect(s.generate("continue")))


# --------------------------------------------------------------------------- #
# Text Completions for Send
# --------------------------------------------------------------------------- #


def test_text_mode_send_uses_the_preset_template(tmp_path):
    s, fake = make(tmp_path)
    s.configure(mode="text")
    s.set_thinking(True)
    fake.scripts.append([text_chunk("Pondering.</think>\n\nThe reply."), text_chunk(finish="stop")])
    events = run(collect(s.generate("send", "Go")))
    assert fake.endpoints[-1] == "completions"
    body = fake.requests[-1]
    assert body["prompt"].endswith("<｜User｜>Go<｜Assistant｜><think>")
    assert "chat_template_kwargs" not in body
    # the prefix opened the reasoning, so the output starts inside it
    node = s.tale.tree.cursor_node
    assert node.reasoning == "Pondering." and node.content == "The reply."
    assert events[-1]["state"]["api_mode"] == "text" and events[-1]["state"]["send_mode"] == "text"


def test_text_mode_without_template_falls_back_to_chat_with_warning(tmp_path):
    s, fake = make(tmp_path, model=NO_TEXT)
    s.configure(mode="text")
    v = s.view()
    assert v["send_mode"] == "chat" and NO_TEXT_TEMPLATE_WARNING in v["warnings"]
    events = run(collect(s.generate("send", "Go")))
    assert NO_TEXT_TEMPLATE_WARNING in events[0]["warnings"]
    assert fake.endpoints[-1] == "chat/completions"


def test_mode_setting(tmp_path):
    s, _ = make(tmp_path, profiles=(FEATHERLESS, PROFILE))
    assert s.api_mode == "chat"
    s.configure(mode="text")
    assert s.api_mode == "text"
    with pytest.raises(SessionError):
        s.configure(mode="banana")
    s.configure(connection="local")
    assert s.api_mode == "chat"  # the override belongs to the connection it was set on


def test_http_generate_more(tmp_path):
    s, fake = make(tmp_path)
    c = TestClient(create_app(s))
    assert c.post("/api/configure", json={"mode": "text"}).json()["api_mode"] == "text"
    fake.scripts.append([text_chunk("Hello", finish="length")])
    c.post("/api/generate", json={"action": "send", "input": "Go"})
    fake.scripts.append([text_chunk(" world.", finish="stop")])
    r = c.post("/api/generate", json={"action": "continue"})
    assert r.status_code == 200
    assert s.tale.tree.cursor_node.content == "Hello world."


def test_ui_files_are_not_cached_stale(tmp_path):
    s, _ = make(tmp_path)
    c = TestClient(create_app(s))
    for url in ("/", "/static/app.js", "/static/index.html"):
        assert c.get(url).headers["cache-control"] == "no-cache"
    assert "cache-control" not in c.get("/api/state").headers


def test_browser_disconnect_ends_the_generation(tmp_path):
    """Regression: a closed tab used to leave the session 'generating' forever."""
    s, fake = make(tmp_path)

    async def scenario():
        fake.hang = asyncio.Event()  # the model never finishes
        fake.scripts.append([chunk("Partial")])
        events = s.generate("send", "Go")
        stream = sse_stream(await events.__anext__(), events)
        assert (await stream.__anext__()).startswith("data:")  # start
        await stream.__anext__()  # first content
        assert s.generating
        await stream.aclose()  # what the server does when the client goes away

    run(scenario())
    assert not s.generating
    assert path(s) == []  # the story is untouched


def test_heartbeat_while_waiting_for_the_model(tmp_path, monkeypatch):
    import tale_buffet.session as session_mod

    monkeypatch.setattr(session_mod, "HEARTBEAT_S", 0.01)
    s, fake = make(tmp_path)

    class SlowFake(FakeClient):
        async def stream(self, endpoint, body):
            await asyncio.sleep(0.05)
            async for c in super().stream(endpoint, body):
                yield c

    slow = SlowFake(fake.profile)
    s.client_factory = lambda p: slow
    s._clients.clear()
    events = run(collect(s.generate("send", "Go")))
    types = [e["type"] for e in events]
    assert types[0] == "start" and "heartbeat" in types and types[-1] == "done"
    assert types.index("heartbeat") < types.index("content")
    assert s.tale.tree.cursor_node.content == "ok"


def test_resume_is_only_for_cut_off_replies(tmp_path):
    """Recorded 2026-11-10: on a finished reply DeepSeek V4 answered a Generate
    More with only its end-of-sentence token. Resume is now unavailable there."""
    s, fake = make(tmp_path)
    fake.scripts.append([chunk("She stood on the driveway, listening to you leave.", finish="stop")])
    run(collect(s.generate("send", "Go")))
    node = s.tale.tree.cursor_node
    assert node.meta.finish_reason == "stop"
    info = s.view()["continue"]
    assert info["available"] is False and "complete" in info["reason"] and "Continue" in info["reason"]
    with pytest.raises(SessionError, match="complete"):
        run(collect(s.generate("continue")))


def test_finish_reason_is_stored_and_drives_resume(tmp_path):
    s, fake = make(tmp_path)
    fake.scripts.append([chunk("Cut off mid", finish="length")])
    run(collect(s.generate("send", "Go")))
    node = s.tale.tree.cursor_node
    assert node.meta.finish_reason == "length" and s.view()["continue"]["available"]
    assert s.tale.to_dict()["tree"]["nodes"][node.id]["meta"]["finish_reason"] == "length"

    fake.scripts.append([text_chunk(" sentence. The end."), text_chunk(finish="stop")])
    run(collect(s.generate("continue")))
    assert node.meta.finish_reason == "stop"  # finished now: no more Resume
    assert s.view()["continue"]["available"] is False


def test_kept_aborted_or_broken_partials_are_resumable(tmp_path):
    from tale_buffet.client import ApiError

    s, fake = make(tmp_path)
    fake.scripts.append([chunk("Half a"), ApiError("error in stream: dropped")])
    run(collect(s.generate("send", "Go")))
    s.resolve_partial(keep=True)
    assert s.tale.tree.cursor_node.meta.finish_reason == "error"
    assert s.view()["continue"]["available"] is True


def test_old_files_without_finish_reason_are_not_resumable(tmp_path):
    s, _ = make(tmp_path)
    s.tale.tree.append("user", "U", origin="input")
    s.tale.tree.append("assistant", "Old reply", origin="generation")
    assert s.tale.tree.cursor_node.meta.finish_reason is None
    assert s.view()["continue"]["available"] is False


# --------------------------------------------------------------------------- #
# Thinking on, but no thinking returned
# --------------------------------------------------------------------------- #

GEMMA = "Gryphe/Gemma-4-31B-StyleTune"


def test_thinking_on_without_reasoning_is_flagged(tmp_path):
    # Featherless strips Gemma's channel tokens for some finetunes: the
    # thinking arrives as reply text with only a bare "thought" remnant.
    s, fake = make(tmp_path, model=GEMMA)
    s.set_thinking(True)
    fake.scripts.append([chunk("thought"), chunk("\nPlan the scene.\nThe door opens."), chunk(finish="stop")])
    events = run(collect(s.generate("send", "Go")))
    assert NO_REASONING_FLAG in events[-1]["flags"]
    assert NO_REASONING_FLAG in s.last_record["parsed"]["flags"]
    assert s.tale.tree.cursor_node.content == "Plan the scene.\nThe door opens."


def test_no_flag_when_reasoning_arrives_or_thinking_is_off(tmp_path):
    s, fake = make(tmp_path, model=GEMMA)
    s.set_thinking(True)
    fake.scripts.append([chunk(reasoning="Plan."), chunk("The door opens.", finish="stop")])
    events = run(collect(s.generate("send", "Go")))
    assert NO_REASONING_FLAG not in events[-1]["flags"]
    s.set_thinking(False)
    fake.scripts.append([chunk("thought\nThe door opens.", finish="stop")])
    events = run(collect(s.generate("retry")))
    assert NO_REASONING_FLAG not in events[-1]["flags"]


def test_no_flag_when_resuming_reply_text(tmp_path):
    s, fake = make(tmp_path, model=GEMMA)
    s.set_thinking(True)
    fake.scripts.append([chunk(reasoning="Plan."), chunk("The door", finish="length")])
    run(collect(s.generate("send", "Go")))
    fake.scripts.append([text_chunk(" opens."), text_chunk(finish="stop")])
    events = run(collect(s.generate("continue")))
    assert s.tale.tree.cursor_node.content == "The door opens."
    assert NO_REASONING_FLAG not in events[-1]["flags"]
