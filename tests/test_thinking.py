import random

import pytest

from tale_buffet.thinking import (
    ParseEvent,
    ThinkingConfig,
    ThinkingParser,
    parse_complete,
    replay,
)

THINK = ThinkingConfig()  # <think> / </think>, auto
GEMMA = ThinkingConfig(think_open="<|channel>thought", think_close="<channel|>", strip_prefixes=("thought\n",))


def run_chunks(chunks, config=THINK):
    p = ThinkingParser(config)
    events = []
    for c in chunks:
        events += p.feed(c)
    events += p.finish()
    return p.result(), events


def run_deltas(deltas, config=THINK):
    p = ThinkingParser(config)
    events = []
    for d in deltas:
        events += p.feed_delta(d)
    events += p.finish()
    return p.result(), events


def chunkings(text, seed=0, n=30):
    """Char-by-char, whole, and random splits of `text`."""
    yield [text]
    yield list(text)
    rng = random.Random(seed)
    for _ in range(n):
        cuts = sorted(rng.sample(range(1, len(text)), k=min(len(text) - 1, rng.randint(1, 6))))
        yield [text[a:b] for a, b in zip([0, *cuts], [*cuts, len(text)])]


def assert_chunking_invariant(text, config=THINK):
    """Any split of the stream gives the same result, and events replay to it."""
    expected = parse_complete(text, config)
    for chunks in chunkings(text):
        result, events = run_chunks(chunks, config)
        assert result == expected, chunks
        reasoning, content = replay(events)
        assert content.rstrip() == result.content
        assert (reasoning.strip() or None) == result.reasoning
    return expected


# --------------------------------------------------------------------------- #
# Case 1: reasoning in a separate field
# --------------------------------------------------------------------------- #

# Shape of DeepSeek-style streaming deltas (recorded form, shortened).
DEEPSEEK_DELTAS = [
    {"role": "assistant", "content": None, "reasoning_content": ""},
    {"content": None, "reasoning_content": "The user opens"},
    {"content": None, "reasoning_content": " the door. I should describe"},
    {"content": None, "reasoning_content": " the hinges."},
    {"content": "", "reasoning_content": None},
    {"content": "\n\nThe hinges"},
    {"content": " creak."},
]


def test_case1_reasoning_content_field():
    result, events = run_deltas(DEEPSEEK_DELTAS)
    assert result.reasoning == "The user opens the door. I should describe the hinges."
    assert result.content == "The hinges creak."
    assert result.flags == []
    assert events[0] == ParseEvent("reasoning", "The user opens")


def test_case1_reasoning_field_alias():
    # OpenRouter / some vLLM builds use "reasoning".
    result, _ = run_deltas([{"reasoning": "hmm"}, {"content": "Hi."}])
    assert (result.reasoning, result.content) == ("hmm", "Hi.")


# --------------------------------------------------------------------------- #
# Case 2: inline tags
# --------------------------------------------------------------------------- #


def test_case2_inline_think_tags():
    r = assert_chunking_invariant("<think>\nPlan the scene.\n</think>\n\nThe hinges creak.")
    assert (r.reasoning, r.content) == ("Plan the scene.", "The hinges creak.")
    assert r.flags == []


def test_case2_gemma_channel_tags():
    text = "<|channel>thought\nShe should hesitate.<channel|>Tessa hesitates."
    r = assert_chunking_invariant(text, GEMMA)
    assert (r.reasoning, r.content) == ("She should hesitate.", "Tessa hesitates.")


def test_case2_gemma_empty_thought_channel_when_thinking_off():
    r = assert_chunking_invariant("<|channel>thought\n<channel|>Tessa hesitates.", GEMMA)
    assert (r.reasoning, r.content) == (None, "Tessa hesitates.")


def test_case2_two_thinking_blocks_before_reply_are_joined():
    r = assert_chunking_invariant("<think>a</think>\n<think>b</think>Reply.")
    assert r.reasoning == "a\n\nb"
    assert r.content == "Reply."
    assert r.runaway_at is None


def test_case2_unterminated_reasoning_is_flagged():
    r = assert_chunking_invariant("<think>I keep thinking and run out of tokens")
    assert r.reasoning == "I keep thinking and run out of tokens"
    assert r.content == ""
    assert r.unterminated_reasoning


# --------------------------------------------------------------------------- #
# Case 3: only the close tag
# --------------------------------------------------------------------------- #


def test_case3_auto_detects_lone_close_tag():
    r = assert_chunking_invariant("Reasoning without an open tag.\n</think>\n\nThe reply.")
    assert (r.reasoning, r.content) == ("Reasoning without an open tag.", "The reply.")
    assert r.reclassified


def test_case3_auto_streaming_emits_reclassify_event():
    _, events = run_chunks(["Thinking", " more", "</think>", "Reply"])
    kinds = [e.kind for e in events]
    assert kinds == ["content", "content", "reclassify", "content"]
    assert events[2].text == "Thinking more"


def test_case3_always_starts_inside_reasoning():
    cfg = ThinkingConfig(implicit_open="always")
    r = assert_chunking_invariant("Thinking.</think>Reply.", cfg)
    assert (r.reasoning, r.content) == ("Thinking.", "Reply.")
    assert not r.reclassified
    _, events = run_chunks(["Thinking.", "</think>", "Reply."], cfg)
    assert [e.kind for e in events] == ["reasoning", "content"]


def test_case3_always_without_close_is_all_reasoning_and_flagged():
    cfg = ThinkingConfig(implicit_open="always")
    r = parse_complete("No close tag ever.", cfg)
    assert (r.reasoning, r.content) == ("No close tag ever.", "")
    assert r.unterminated_reasoning


def test_case3_never_does_not_infer():
    cfg = ThinkingConfig(implicit_open="never")
    r = assert_chunking_invariant("Some reply text.</think>more", cfg)
    assert r.reasoning is None
    assert r.runaway_at is not None  # a close tag after the reply started is suspicious


def test_from_preset_with_prefilled_open_tag():
    preset = {"reasoning": {"think_open": "<think>", "think_close": "</think>"}}
    cfg = ThinkingConfig.from_preset(preset, prefilled_open=True)
    assert cfg.implicit_open == "always"
    assert ThinkingConfig.from_preset(preset).implicit_open == "auto"
    assert ThinkingConfig.from_preset(None).think_open is None


# --------------------------------------------------------------------------- #
# Case 4: special tokens stripped by the server
# --------------------------------------------------------------------------- #


def test_case4_strip_gemma_thought_remnant():
    r = assert_chunking_invariant("thought\nTessa hesitates.", GEMMA)
    assert (r.reasoning, r.content) == (None, "Tessa hesitates.")


def test_case4_prefix_only_stripped_at_start():
    r = assert_chunking_invariant("Tessa had a thought\nabout it.", GEMMA)
    assert r.content == "Tessa had a thought\nabout it."


def test_case4_text_that_merely_starts_like_prefix_is_kept():
    r = assert_chunking_invariant("though it rained, she went.", GEMMA)
    assert r.content == "though it rained, she went."


def test_case4_prefix_shorter_than_stream_end():
    r = parse_complete("thou", GEMMA)
    assert r.content == "thou"


# --------------------------------------------------------------------------- #
# Case 5: no reasoning
# --------------------------------------------------------------------------- #


def test_case5_plain_text():
    r = assert_chunking_invariant("Just a reply.\n\nTwo paragraphs.\n")
    assert (r.reasoning, r.content, r.flags) == (None, "Just a reply.\n\nTwo paragraphs.", [])


def test_case5_no_tags_configured():
    cfg = ThinkingConfig(think_open=None, think_close=None)
    r = assert_chunking_invariant("Text with <think>literal</think> tags.", cfg)
    assert r.content == "Text with <think>literal</think> tags."


def test_partial_tag_at_stream_end_is_text():
    r = parse_complete("A reply that ends with </thi")
    assert r.content == "A reply that ends with </thi"


def test_lt_sign_in_story_text():
    r = assert_chunking_invariant("x < y and <b>bold</b>")
    assert r.content == "x < y and <b>bold</b>"


def test_empty_stream():
    r, events = run_chunks([])
    assert (r.content, r.reasoning, events) == ("", None, [])


# --------------------------------------------------------------------------- #
# Runaway second thinking section
# --------------------------------------------------------------------------- #


def test_runaway_after_reply_is_flagged_and_trimmable():
    text = "<think>plan</think>The reply.\n\n<think>Now the user says...</think>More."
    r = assert_chunking_invariant(text)
    assert r.reasoning == "plan"
    assert r.content == "The reply.\n\n<think>Now the user says...</think>More."
    assert r.content[r.runaway_at :].startswith("<think>")
    assert r.trimmed_content() == "The reply."
    assert any("runaway" in f for f in r.flags)


def test_runaway_gemma_new_turn():
    text = "<|channel>thought\nplan<channel|>Reply.<|channel>thought\nagain"
    r = assert_chunking_invariant(text, GEMMA)
    assert r.trimmed_content() == "Reply."


def test_runaway_event_emitted_once():
    _, events = run_chunks(["Reply. ", "<think>", "x</think><think>y"])
    assert [e.kind for e in events].count("runaway") == 1


def test_stray_close_before_reply_is_dropped():
    r = assert_chunking_invariant("<think>a</think></think>Reply.")
    assert (r.reasoning, r.content) == ("a", "Reply.")
    assert any("stray" in f for f in r.flags)


# --------------------------------------------------------------------------- #
# API misuse
# --------------------------------------------------------------------------- #


def test_feed_after_finish_raises():
    p = ThinkingParser()
    p.finish()
    with pytest.raises(RuntimeError):
        p.feed("x")


def test_invalid_implicit_open():
    with pytest.raises(ValueError):
        ThinkingConfig(implicit_open="sometimes")


# --------------------------------------------------------------------------- #
# Resume (Generate More)
# --------------------------------------------------------------------------- #


def resume_parse(text, resume, config=THINK):
    p = ThinkingParser(config, resume=resume)
    events = p.feed(text) + p.finish()
    return p.result(), events


def test_resume_content_keeps_leading_whitespace():
    out, _ = resume_parse(" and then she left.\n", "content")
    assert out.content == " and then she left." and out.reasoning is None


def test_resume_content_tags_are_runaway_not_reasoning():
    out, _ = resume_parse(" more text</think>new turn", "content")
    assert out.content.startswith(" more text") and out.runaway_at == len(" more text")
    assert not out.reclassified
    out2, _ = resume_parse(" more<think>again", "content")
    assert out2.runaway_at == len(" more")


def test_resume_content_does_not_strip_prefixes():
    out, _ = resume_parse("thought\nis what she had", "content", GEMMA)
    assert out.content == "thought\nis what she had"


def test_resume_reasoning_then_reply():
    out, events = resume_parse(" of the deli.\nDone.</think>\n\nShe smiled.", "reasoning")
    assert out.reasoning == " of the deli.\nDone."
    assert out.content == "She smiled."
    assert not out.unterminated_reasoning
    assert replay(events) == (" of the deli.\nDone.", "She smiled.")


def test_resume_reasoning_cut_off_again_is_flagged():
    out, _ = resume_parse(" still thinking", "reasoning")
    assert out.reasoning == " still thinking" and out.content == ""
    assert out.unterminated_reasoning


def test_resume_reasoning_when_server_splits_the_reasoning_out():
    """Featherless /completions (recorded 2026-11-10): the prompt ended inside
    <think>; the server sent the continued thought in `reasoning`, dropped
    </think>, and sent the reply as `text`."""
    p = ThinkingParser(THINK, resume="reasoning")
    events = []
    for d in [
        {"reasoning": " the ", "content": ""},
        {"reasoning": "neon sign.", "content": ""},
        {"content": "Unde"},
        {"content": "r the buzzing sign."},
    ]:
        events += p.feed_delta(d)
    events += p.finish()
    out = p.result()
    assert out.reasoning == " the neon sign." and out.content == "Under the buzzing sign."
    assert not out.unterminated_reasoning
    assert replay(events) == (" the neon sign.", "Under the buzzing sign.")


def test_prefilled_open_when_server_splits_the_reasoning_out():
    cfg = ThinkingConfig(implicit_open="always")  # text-mode prefix ended with <think>
    out, _ = run_deltas([{"reasoning": "Plan."}, {"content": "Reply."}], cfg)
    assert out.reasoning == "Plan." and out.content == "Reply."


def test_prefilled_open_without_server_split_still_starts_inside():
    cfg = ThinkingConfig(implicit_open="always")
    out, _ = run_deltas([{"content": "Plan.</think>Reply."}], cfg)
    assert out.reasoning == "Plan." and out.content == "Reply."


def test_resume_rejects_unknown_mode():
    with pytest.raises(ValueError):
        ThinkingParser(THINK, resume="sideways")


# --------------------------------------------------------------------------- #
# Muse-Glimmer: `to=self <thinking> assistant to=user <reply>` (2026-12-18),
# split by its preset's markers alone (no model names in the parser)
# --------------------------------------------------------------------------- #

def _muse_glimmer():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parent
    preset = json.loads((root.parent / "presets" / "muse-glimmer.json").read_text(encoding="utf-8"))
    path = root / "fixtures" / "muse_glimmer_stream.json"
    if not path.exists():  # a real stream from the user's own story: not in the public repo
        pytest.skip("muse_glimmer_stream.json is a local fixture")
    fixture = json.loads(path.read_text(encoding="utf-8"))
    return ThinkingConfig.from_preset(preset), fixture["deltas"]


def test_muse_glimmer_stream_splits_into_reasoning_and_reply():
    cfg, deltas = _muse_glimmer()
    out, events = run_deltas([{"content": d} for d in deltas], cfg)
    assert out.reasoning.startswith("[Point of view: third person")
    assert out.reasoning.endswith("Let's output.")
    assert out.content.startswith("The Great Hall falls quiet")
    assert "to=self" not in out.content and "assistant to=user" not in out.content
    assert out.flags == [] and not out.unterminated_reasoning
    assert replay(events) == (out.reasoning, out.content)


def test_muse_glimmer_markers_survive_any_split():
    cfg, deltas = _muse_glimmer()
    text = "".join(deltas)
    expected = assert_chunking_invariant(text, cfg)
    assert expected.content.startswith("The Great Hall") and expected.reasoning.endswith("Let's output.")
    # cuts inside each marker
    for cut in ("to=", "to=se", "Let's output.assi", "assistant to", "assistant to=us"):
        i = text.index(cut) + len(cut)
        assert run_chunks([text[:i], text[i:]], cfg)[0] == expected, cut
