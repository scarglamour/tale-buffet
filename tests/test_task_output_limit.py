"""End scene, Redo summary, Propose updates: the output limit from the remaining context
(docs/plans/2026-11-27-task-output-limit.md, SPEC §20)."""

from tale_buffet.chronicle_prompt import task_output_limit
from tale_buffet.client import ApiError


from test_chronicle_session import gen, started
from test_presets import make as preset_session
from test_session import chunk

END_REPLY = "## Summary\nThey met.\n## World Info changes\nNone."


def test_task_output_limit():
    assert task_output_limit(131072, 3000, 8192) == 32768  # remaining above the cap: the cap
    assert task_output_limit(32768, 3000, 8192) == 32768 - 3000 - 3277  # between: the remaining context
    assert task_output_limit(16384, 12000, 4096) == 4096  # below Max output: Max output
    assert task_output_limit(10000, 1000, 512, margin=0.5) == 4000  # the margin is of the context size
    assert task_output_limit(200000, 1000, 65536) == 65536  # a top bar value above the cap is kept


def played(tmp_path, context=32768, max_tokens=1024):
    s, fake = started(tmp_path)
    s.configure(context_size=context, max_tokens=max_tokens)
    s.set_scene_tab("play")
    gen(s, "send", "I open the deli.")
    return s, fake


def expected(s, record):
    return task_output_limit(s.context_size, record["prompt_estimate"], s.max_tokens)


def test_end_scene_redo_and_propose_updates_get_the_remaining_context(tmp_path):
    s, fake = played(tmp_path)
    assert fake.requests[-1]["max_tokens"] == 1024  # a story turn: the top bar's
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    events = gen(s, "end_scene")
    body, rec = fake.requests[-1], s.last_record
    assert body["max_tokens"] == expected(s, rec) > 20000
    assert rec["max_tokens"] == body["max_tokens"] and rec["max_tokens_reason"] == "remaining_context"
    assert events[0]["output_limit"] == {"max_tokens": body["max_tokens"], "cap": 32768, "top_bar": 1024}
    first = s.scene
    leaf = events[-1]["end_scene"]["leaf"]
    s.accept_end_scene(first.id, leaf, "They met.", "")
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    gen(s, "redo_summary", node_id=leaf, scene_id=first.id)
    assert fake.requests[-1]["max_tokens"] == expected(s, s.last_record)
    gen(s, "send", "What next?")  # Plan: the top bar's
    assert fake.requests[-1]["max_tokens"] == 1024 and s.last_record["max_tokens_reason"] == "top_bar"
    fake.scripts.append([chunk("## Plot Essentials\nNew.", finish="stop")])
    gen(s, "scene_update")
    assert fake.requests[-1]["max_tokens"] == expected(s, s.last_record) > 1024
    # The top bar is never changed by these requests.
    assert (s.max_tokens, s.context_size, s.model) == (1024, 32768, "alpha-7b")


def test_a_chat_keeps_the_top_bar_limit(tmp_path):
    s, fake = started(tmp_path)
    s.set_view("chat")
    s.configure(max_tokens=700)  # the chat view's own top bar
    gen(s, "send", "Hello?")
    assert fake.requests[-1]["max_tokens"] == 700


def test_text_mode_end_scene_gets_the_raised_limit(tmp_path):
    s, fake = preset_session(tmp_path, model="zai-org/GLM-5.3")
    s.configure(mode="text", context_size=32768, max_tokens=2048)
    s.new_chronicle("T")
    s.configure(mode="text", context_size=32768, max_tokens=2048)  # the chronicle view's own top bar
    s.set_thinking(False)  # text mode can: the fake's replies have no thinking
    s.set_scene_tab("play")
    gen(s, "send", "Go.")
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    gen(s, "end_scene")
    body = fake.requests[-1]
    assert "prompt" in body and body["max_tokens"] == expected(s, s.last_record) > 2048


def test_over_budget_end_scene_leaves_turns_out_then_gets_the_raised_limit(tmp_path):
    s, fake = played(tmp_path, context=1200, max_tokens=300)
    for i in range(8):
        gen(s, "send", f"Turn {i}: " + "words " * 60)
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    done = gen(s, "end_scene")[-1]
    assert done["end_scene"]["left_out"] > 0
    rec = s.last_record
    assert fake.requests[-1]["max_tokens"] == expected(s, rec) and rec["prompt_estimate"] == rec["prompt"]["token_estimate"]


def test_a_refused_limit_is_sent_once_more_with_the_top_bar_value(tmp_path):
    s, fake = played(tmp_path)
    fake.scripts.append(ApiError("HTTP 400: max_tokens too large", status=400))
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    done = gen(s, "end_scene")[-1]
    assert [r["max_tokens"] for r in fake.requests[-2:]] == [expected(s, s.last_record), 1024]
    assert done["end_scene"]["summary"] == "They met."
    assert done["output_note"] == f"The server refused {fake.requests[-2]['max_tokens']:,} output tokens; sent with 1,024."
    assert s.last_record["output_retry"]["sent"] == 1024


def test_both_attempts_are_logged(tmp_path):
    s, fake = played(tmp_path)
    fake.scripts.append(ApiError("HTTP 422: bad max_tokens", status=422))
    fake.scripts.append([chunk(END_REPLY, finish="stop")])
    gen(s, "end_scene")
    lines = [ln for f in (tmp_path / "logs").rglob("*.jsonl") for ln in f.read_text(encoding="utf-8").splitlines()]
    import json
    ends = [json.loads(ln) for ln in lines if json.loads(ln)["action"] == "end_scene"]
    assert [(r["status"], r["max_tokens"]) for r in ends] == [("error", fake.requests[-2]["max_tokens"]), ("completed", 1024)]
    assert "output_retry" not in ends[0] and ends[1]["output_retry"]["refused"] == ends[0]["max_tokens"]


def test_no_retry_when_the_retry_fails_or_output_had_started(tmp_path):
    s, fake = played(tmp_path)
    n = len(fake.requests)
    fake.scripts.append(ApiError("HTTP 400: no", status=400))
    fake.scripts.append(ApiError("HTTP 400: still no", status=400))
    done = gen(s, "end_scene")[-1]
    assert len(fake.requests) == n + 2 and done["status"] == "error" and "still no" in done["error"]
    n = len(fake.requests)
    fake.scripts.append([chunk("## Summary\nPart"), ApiError("HTTP 400: mid-stream", status=400)])
    done = gen(s, "end_scene")[-1]
    assert len(fake.requests) == n + 1 and done["status"] == "error"
    fake.scripts.append(ApiError("HTTP 500: down", status=500))  # not a refusal of the limit
    n = len(fake.requests)
    gen(s, "end_scene")
    assert len(fake.requests) == n + 1


def test_all_output_on_reasoning_says_so_and_shows_the_reasoning(tmp_path):
    s, fake = played(tmp_path)
    fake.scripts.append([chunk(reasoning="Let me think. " * 20), chunk(finish="length")])
    done = gen(s, "end_scene")[-1]
    assert done["status"] == "empty" and done["error"].startswith("The model used all its output on reasoning (")
    assert "Lower the effort in the top bar" in done["error"] and done["reasoning"].startswith("Let me think.")
    # Propose updates cut off before its sections: the same.
    s.set_scene_tab("plan")
    fake.scripts.append([chunk(reasoning="Hmm. " * 5), chunk("Drafting", finish="length")])
    done = gen(s, "scene_update")[-1]
    assert done["error"].startswith("The model used all its output on reasoning") and done["reasoning"]
    # A finished reply without sections keeps today's message.
    fake.scripts.append([chunk(reasoning="Hmm."), chunk("Sure.", finish="stop")])
    done = gen(s, "scene_update")[-1]
    assert "has no “Plot Essentials”" in done["error"]
