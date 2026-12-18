import dataclasses
import itertools
from pathlib import Path

import pytest

from tale_buffet.tale import Tale
from tale_buffet.model import AuthorsNote, Context, WorldInfoEntry
from tale_buffet.prompt import (
    MESSAGE_OVERHEAD,
    Budget,
    BudgetError,
    PromptError,
    PromptSettings,
    build_prompt,
    estimate_tokens,
)
from tale_buffet.presets import PresetStore
from tale_buffet.tree import TurnTree


def make_tale(**ctx) -> Tale:
    counter = itertools.count()
    tree = TurnTree(id_factory=lambda: f"n{next(counter)}", clock=lambda: "t")
    return Tale(title="test", context=Context(**ctx), tree=tree)


def add(tale: Tale, *turns: tuple[str, str]):
    for role, text in turns:
        tale.tree.append(role, text, origin="input" if role == "user" else "generation")


def build(tale: Tale, *, nudge: bool = False, **kw):
    """Build for the tale's path. The empty-Send nudge is off unless a
    test asks for it, so other tests see only the parts they are about."""
    if not nudge:
        kw["settings"] = dataclasses.replace(kw.get("settings") or PromptSettings(), continue_nudge="", begin_nudge="")
    return build_prompt(tale, tale.tree.path(), **kw)


def assert_source_map_consistent(result, tale=None):
    """Every span points at exactly the text its source produced."""
    by_source: dict[str, str] = {}
    for span in result.source_map:
        text = result.text_of(span)
        assert span.end - span.start == len(text)
        by_source[span.source] = by_source.get(span.source, "") + text
    if tale is not None:
        # A turn may be split around the AN, but its pieces add up to the turn.
        for source, text in by_source.items():
            if source.startswith("turn:"):
                assert text == tale.tree.get(source[5:]).content


# --------------------------------------------------------------------------- #
# System message
# --------------------------------------------------------------------------- #


def test_system_order_and_labels():
    tale = make_tale(instructions="INS", plot_essentials="PE", summary="MEM")
    add(tale, ("user", "hi"))
    r = build(tale)
    assert r.messages[0] == {
        "role": "system",
        "content": "## INSTRUCTIONS\nINS\n\n## PLOT ESSENTIALS\nPE\n\n## STORY SUMMARY (earlier events)\nMEM",
    }
    assert [s.source for s in r.source_map if s.message == 0] == [
        "label:instructions", "instructions",
        "label:plot_essentials", "plot_essentials",
        "label:summary", "summary",
    ]
    assert_source_map_consistent(r, tale)


def test_empty_fields_are_omitted_and_no_empty_system_message():
    tale = make_tale(instructions="  ", summary="MEM")
    add(tale, ("user", "hi"))
    r = build(tale)
    assert r.messages[0]["content"] == "## STORY SUMMARY (earlier events)\nMEM"

    adv2 = make_tale()
    add(adv2, ("user", "hi"))
    assert build(adv2).messages == [{"role": "user", "content": "hi"}]


def test_custom_and_empty_labels():
    tale = make_tale(instructions="INS", summary="MEM")
    add(tale, ("user", "hi"))
    s = PromptSettings(labels={"instructions": "<rules>", "summary": ""})
    r = build(tale, settings=s)
    assert r.messages[0]["content"] == "<rules>\nINS\n\nMEM"


def test_thinking_trigger_prepended_only_when_thinking_on():
    preset = {"reasoning": {"thinking_trigger_in_system": "<|think|>"}}
    tale = make_tale(instructions="INS")
    add(tale, ("user", "hi"))

    on = build(tale, preset=preset, settings=PromptSettings(thinking=True))
    assert on.messages[0]["content"] == "<|think|>## INSTRUCTIONS\nINS"
    assert on.source_map[0].source == "preset:think_trigger"

    off = build(tale, preset=preset, settings=PromptSettings(thinking=False))
    assert off.messages[0]["content"] == "## INSTRUCTIONS\nINS"

    no_trigger = build(tale, preset={"reasoning": {}}, settings=PromptSettings(thinking=True))
    assert no_trigger.messages[0]["content"] == "## INSTRUCTIONS\nINS"


def test_thinking_trigger_alone_creates_system_message():
    preset = {"reasoning": {"thinking_trigger_in_system": "<|think|>"}}
    tale = make_tale()
    add(tale, ("user", "hi"))
    r = build(tale, preset=preset, settings=PromptSettings(thinking=True))
    assert r.messages[0] == {"role": "system", "content": "<|think|>"}


# --------------------------------------------------------------------------- #
# History: roles, merging, no prefill
# --------------------------------------------------------------------------- #


def test_history_turns_keep_their_roles():
    tale = make_tale()
    add(tale, ("assistant", "Opening."), ("user", "I act."), ("assistant", "Result."), ("user", "Again."))
    r = build(tale)
    assert [(m["role"], m["content"]) for m in r.messages] == [
        ("assistant", "Opening."), ("user", "I act."), ("assistant", "Result."), ("user", "Again."),
    ]


def test_roles_preserved_after_edit():
    tale = make_tale()
    add(tale, ("user", "I act."), ("assistant", "Model text."))
    a = tale.tree.cursor_node
    tale.tree.edit(a.id, "Model text, rewritten by the user.")
    u = tale.tree.path()[0]
    tale.tree.edit(u.id, "I act differently.")
    r = build(tale)
    assert r.messages == [
        {"role": "user", "content": "I act differently."},
        {"role": "assistant", "content": "Model text, rewritten by the user."},
    ]


def test_same_role_merge_with_blank_line_and_spans():
    tale = make_tale()
    add(tale, ("user", "one"), ("user", "two"), ("assistant", "A"), ("assistant", "B"), ("user", "three"))
    r = build(tale)
    assert r.messages == [
        {"role": "user", "content": "one\n\ntwo"},
        {"role": "assistant", "content": "A\n\nB"},
        {"role": "user", "content": "three"},
    ]
    roles = [m["role"] for m in r.messages]
    assert all(a != b for a, b in zip(roles, roles[1:]))
    two = r.spans_for(f"turn:{tale.tree.path()[1].id}")[0]
    assert (two.message, two.start, two.end) == (0, 5, 8)
    assert_source_map_consistent(r, tale)


def test_no_prefill_by_default():
    tale = make_tale()
    add(tale, ("user", "go"))
    r = build(tale)
    assert r.messages[-1]["role"] == "user"


def test_continue_last_sends_assistant_turn_last():
    tale = make_tale()
    add(tale, ("user", "go"), ("assistant", "partial"))
    r = build(tale, continue_last=True)
    assert r.messages[-1] == {"role": "assistant", "content": "partial"}


def test_continue_last_requires_assistant_turn():
    tale = make_tale()
    add(tale, ("user", "go"))
    with pytest.raises(PromptError):
        build(tale, continue_last=True)


def test_pending_input_is_a_final_user_turn():
    tale = make_tale()
    add(tale, ("assistant", "Opening."))
    r = build(tale, pending_input="I wave.")
    assert r.messages[-1] == {"role": "user", "content": "I wave."}
    assert r.source_map[-1].source == "pending_input"


def test_pending_input_merges_with_trailing_user_turn():
    tale = make_tale()
    add(tale, ("user", "first"))
    r = build(tale, pending_input="second")
    assert r.messages == [{"role": "user", "content": "first\n\nsecond"}]


def test_root_sentinel_cannot_be_sent():
    tale = make_tale()
    with pytest.raises(PromptError):
        build_prompt(tale, [tale.tree.nodes[tale.tree.root]])


# --------------------------------------------------------------------------- #
# Author's Note
# --------------------------------------------------------------------------- #

HISTORIES = [
    [("user", "u1")],
    [("assistant", "a0")],
    [("assistant", "a0"), ("user", "u1")],
    [("user", "u1"), ("assistant", "a1")],
    [("user", "u1"), ("assistant", "a1"), ("user", "u2")],
    [("user", "u1"), ("assistant", "a1"), ("user", "u2"), ("assistant", "a2")],
    [("assistant", "a0"), ("assistant", "a1")],
    [("user", "u1"), ("user", "u2"), ("assistant", "a1"), ("assistant", "a2")],
    [],
]


AN_CASES = [
    (history, depth, continue_last)
    for history in HISTORIES
    for depth in (0, 1, 2, 3, 4, 10)
    for continue_last in (False, True)
    # continue_last needs a trailing assistant turn
    if not continue_last or (history and history[-1][0] == "assistant")
]


@pytest.mark.parametrize("history,depth,continue_last", AN_CASES)
def test_authors_note_never_lands_in_an_assistant_message(history, depth, continue_last):
    tale = make_tale(instructions="INS", authors_note=AuthorsNote(text="STEER", depth=depth))
    add(tale, *history)
    r = build(tale, continue_last=continue_last)

    an_spans = r.spans_for("authors_note")
    assert len(an_spans) == 1
    span = an_spans[0]
    assert r.messages[span.message]["role"] == "user"
    assert "STEER" in r.text_of(span)
    for m in r.messages:
        if m["role"] != "user":
            assert "STEER" not in m["content"]
    if continue_last:
        # The prefill is the very last message and the AN comes before it.
        assert r.messages[-1]["role"] == "assistant"
        assert span.message < len(r.messages) - 1
    roles = [m["role"] for m in r.messages]
    assert all(a != b for a, b in zip(roles, roles[1:]))
    assert_source_map_consistent(r, tale)


def test_an_default_wrapper_states_it_is_an_instruction():
    tale = make_tale(authors_note=AuthorsNote(text="Keep it tense.", depth=0))
    add(tale, ("user", "I wait."))
    r = build(tale)
    assert r.messages[-1]["content"] == (
        "I wait.\n\n[Author's note — instruction, not part of the story: Keep it tense.]"
    )


def test_an_depth_0_appends_to_latest_user_message_even_if_not_last():
    tale = make_tale(authors_note=AuthorsNote(text="X", depth=0))
    add(tale, ("user", "u1"), ("assistant", "a1"), ("user", "u2"), ("assistant", "a2"))
    r = build(tale)
    assert [m["content"] for m in r.messages] == [
        "u1", "a1", "u2\n\n[Author's note — instruction, not part of the story: X]", "a2",
    ]


AN = PromptSettings(an_template="[AN: {text}]")


def an_contents(depth, *history, settings=AN, **kw):
    tale = make_tale(authors_note=AuthorsNote(text="X", depth=depth))
    add(tale, *history)
    r = build(tale, settings=settings, **kw)
    assert_source_map_consistent(r, tale)
    return [(m["role"], m["content"]) for m in r.messages]


def test_an_depth_1_at_scenario_start_is_just_before_initial_prompt():
    assert an_contents(1, ("user", "u1")) == [("user", "[AN: X]\n\nu1")]
    # An opening assistant text does not count: depth counts user turns.
    assert an_contents(1, ("assistant", "a0"), ("user", "u1")) == [
        ("assistant", "a0"), ("user", "[AN: X]\n\nu1"),
    ]


def test_an_depth_1_in_ongoing_scenario_is_just_before_latest_user_turn():
    assert an_contents(1, ("user", "u1"), ("assistant", "a1"), ("user", "u2")) == [
        ("user", "u1"), ("assistant", "a1"), ("user", "[AN: X]\n\nu2"),
    ]
    # Also when the story ends with an assistant turn (continue with empty input).
    assert an_contents(1, ("user", "u1"), ("assistant", "a1"), ("user", "u2"), ("assistant", "a2")) == [
        ("user", "u1"), ("assistant", "a1"), ("user", "[AN: X]\n\nu2"), ("assistant", "a2"),
    ]


def test_an_depth_n_counts_user_turns_from_the_end():
    history = [("user", "u1"), ("assistant", "a1"), ("user", "u2"), ("assistant", "a2"), ("user", "u3")]
    assert an_contents(2, *history)[2] == ("user", "[AN: X]\n\nu2")
    assert an_contents(3, *history)[0] == ("user", "[AN: X]\n\nu1")


def test_an_depth_beyond_history_clamps_to_first_user_turn():
    assert an_contents(10, ("assistant", "a0"), ("user", "u1"), ("assistant", "a1"), ("user", "u2")) == [
        ("assistant", "a0"), ("user", "[AN: X]\n\nu1"), ("assistant", "a1"), ("user", "u2"),
    ]


def test_an_without_user_turns_goes_to_a_line_break_n_chars_before_end():
    s = PromptSettings(an_template="[AN: {text}]", an_fallback_chars=10)
    text = "line one\nline two\nline three is long\n"
    # Latest line start with >= 10 chars after it: "line three is long\n" (19 chars).
    assert an_contents(1, ("assistant", "opening"), ("assistant", text), settings=s) == [
        ("assistant", "opening\n\nline one\nline two\n"),
        ("user", "[AN: X]"),
        ("assistant", "line three is long\n"),
    ]


def test_an_fallback_uses_turn_boundary_when_no_line_break_fits():
    s = PromptSettings(an_template="[AN: {text}]", an_fallback_chars=10)
    assert an_contents(1, ("assistant", "first turn"), ("assistant", "second turn, no breaks"), settings=s) == [
        ("assistant", "first turn"), ("user", "[AN: X]"), ("assistant", "second turn, no breaks"),
    ]


def test_an_fallback_goes_to_start_when_history_is_short():
    s = PromptSettings(an_template="[AN: {text}]", an_fallback_chars=1000)
    assert an_contents(1, ("assistant", "short\ntext"), settings=s) == [
        ("user", "[AN: X]"), ("assistant", "short\ntext"),
    ]


def test_an_fallback_never_splits_a_line():
    s = PromptSettings(an_template="[AN: {text}]", an_fallback_chars=5)
    msgs = an_contents(0, ("assistant", "a sentence that continues\nend of it"), settings=s)
    assert msgs == [
        ("assistant", "a sentence that continues\n"), ("user", "[AN: X]"), ("assistant", "end of it"),
    ]


def test_an_fallback_with_continue_keeps_prefill_last():
    s = PromptSettings(an_template="[AN: {text}]", an_fallback_chars=5)
    msgs = an_contents(1, ("assistant", "para one\npara two"), settings=s, continue_last=True)
    assert msgs[-1] == ("assistant", "para two")
    assert msgs[-2] == ("user", "[AN: X]")


def test_an_disabled_or_empty_is_omitted():
    for an in (AuthorsNote(text="X", enabled=False), AuthorsNote(text="   ")):
        tale = make_tale(authors_note=an)
        add(tale, ("user", "u1"))
        r = build(tale)
        assert r.spans_for("authors_note") == []
        assert r.messages == [{"role": "user", "content": "u1"}]


def test_an_template_with_braces_is_literal():
    tale = make_tale(authors_note=AuthorsNote(text="a {b} c", depth=0))
    add(tale, ("user", "u"))
    r = build(tale, settings=PromptSettings(an_template="{{note}} {text}"))
    assert r.messages[-1]["content"] == "u\n\n{{note}} a {b} c"


# --------------------------------------------------------------------------- #
# World Info
# --------------------------------------------------------------------------- #


def wi(id, keys, content="c", **kw):
    return WorldInfoEntry(id=id, title=id.upper(), keys=keys, content=content, **kw)


def test_wi_triggered_case_insensitive_whole_word_in_file_order():
    tale = make_tale(
        world_info=[
            wi("deli", ["the deli"], "DELI"),
            wi("tessa", ["Tessa"], "TESSA"),
            wi("tess", ["Tess"], "TESS"),
        ]
    )
    add(tale, ("user", "I ask TESSA about The Deli."))
    r = build(tale)
    assert [h.entry_id for h in r.wi_fired] == ["deli", "tessa"]  # file order; "Tess" != "Tessa"
    assert r.messages[0]["content"] == "## REFERENCE: WORLD INFO\nDELI\n\nTESSA"
    hit = r.wi_fired[1]
    assert hit.trigger == "Tessa"
    assert hit.found_in == f"turn:{tale.tree.cursor}"
    assert [s.source for s in r.source_map if s.message == 0] == [
        "label:world_info", "world_info:deli", "world_info:tessa",
    ]


def test_wi_substring_matching_when_whole_word_off():
    tale = make_tale(world_info=[wi("tess", ["Tess"])])
    add(tale, ("user", "Tessa"))
    assert build(tale).wi_fired == []
    assert [h.entry_id for h in build(tale, settings=PromptSettings(wi_whole_word=False)).wi_fired] == ["tess"]


def test_wi_key_with_punctuation():
    tale = make_tale(world_info=[wi("dr", ["Dr. Vance"])])
    add(tale, ("user", "I call Dr. Vance."))
    assert [h.entry_id for h in build(tale).wi_fired] == ["dr"]


def test_wi_always_on_disabled_and_empty():
    tale = make_tale(
        world_info=[
            wi("always", [], "A", always_on=True),
            wi("off", ["x"], "B", enabled=False),
            wi("off_always", [], "C", always_on=True, enabled=False),
            wi("empty", ["x"], "  "),
        ]
    )
    add(tale, ("user", "x"))
    r = build(tale)
    assert [(h.entry_id, h.trigger) for h in r.wi_fired] == [("always", "always_on")]


def test_wi_scan_depth_limits_which_turns_are_scanned():
    tale = make_tale(world_info=[wi("old", ["dragon"])])
    add(tale, ("user", "a dragon"), ("assistant", "b"), ("user", "c"), ("assistant", "d"), ("user", "e"))
    assert build(tale, settings=PromptSettings(wi_scan_depth=4)).wi_fired == []
    assert len(build(tale, settings=PromptSettings(wi_scan_depth=5)).wi_fired) == 1


def test_wi_scans_pending_input_even_with_depth_zero():
    tale = make_tale(world_info=[wi("d", ["dragon"])])
    add(tale, ("user", "dragon"))
    r = build(tale, pending_input="I see a Dragon!", settings=PromptSettings(wi_scan_depth=0))
    assert [(h.entry_id, h.found_in) for h in r.wi_fired] == [("d", "pending_input")]


def test_wi_comes_after_memory():
    tale = make_tale(summary="MEM", world_info=[wi("a", [], "WI", always_on=True)])
    add(tale, ("user", "u"))
    assert build(tale).messages[0]["content"] == "## STORY SUMMARY (earlier events)\nMEM\n\n## REFERENCE: WORLD INFO\nWI"


# --------------------------------------------------------------------------- #
# Budget
# --------------------------------------------------------------------------- #


def chars(text: str) -> int:
    return len(text)


def test_budget_available():
    assert Budget(context_size=1000, max_output=200).available == 750
    assert Budget(context_size=1000, max_output=200, safety_margin=0).available == 800


def test_no_trimming_when_it_fits():
    tale = make_tale(instructions="INS")
    add(tale, ("user", "u1"), ("assistant", "a1"))
    r = build(tale, budget=Budget(10_000, 100))
    assert r.dropped_turns == []
    assert r.budget == 9400
    assert r.token_estimate > 0 and r.estimated


def test_drops_oldest_turns_first_and_reports_them():
    tale = make_tale(instructions="I" * 10)
    add(tale, *[("user" if i % 2 == 0 else "assistant", str(i) * 10) for i in range(6)])
    ids = [n.id for n in tale.tree.path()]
    # Each part costs 10 + overhead 4 = 14 with the char estimator; label too.
    sys_cost = len("## INSTRUCTIONS\n" + "I" * 10) + MESSAGE_OVERHEAD
    available = sys_cost + 3 * 14
    r = build(tale, budget=Budget(available, 0, 0), estimator=chars)
    assert r.dropped_turns == [f"turn:{i}" for i in ids[:3]]
    assert [m["content"] for m in r.messages[1:]] == ["3" * 10, "4" * 10, "5" * 10]
    assert any("dropped" in w for w in r.warnings)


def test_never_drops_latest_user_turn_or_an():
    tale = make_tale(authors_note=AuthorsNote(text="AN", depth=1))
    add(tale, ("user", "u" * 10), ("assistant", "a" * 10), ("user", "U" * 10), ("assistant", "A" * 50))
    an_cost = len("[Author's note — instruction, not part of the story: AN]") + MESSAGE_OVERHEAD
    available = an_cost + 14  # room for the latest user turn only
    r = build(tale, budget=Budget(available, 0, 0), estimator=chars)
    contents = [m["content"] for m in r.messages]
    assert len(r.dropped_turns) == 3
    assert any("U" * 10 in c for c in contents)
    assert r.spans_for("authors_note")


def test_continue_last_protects_the_prefill_turn():
    tale = make_tale()
    add(tale, ("user", "u" * 10), ("assistant", "a" * 10), ("user", "U" * 10), ("assistant", "A" * 10))
    r = build(tale, budget=Budget(28, 0, 0), estimator=chars, continue_last=True)
    assert [m["content"] for m in r.messages] == ["U" * 10, "A" * 10]


def test_refuses_when_system_alone_exceeds_budget():
    tale = make_tale(summary="M" * 500, world_info=[wi("w", [], "W" * 500, always_on=True)])
    add(tale, ("user", "u"))
    with pytest.raises(BudgetError):
        build(tale, budget=Budget(400, 0, 0), estimator=chars)


def test_default_estimator():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abc") == 1
    assert estimate_tokens("a" * 35) == 10


# --------------------------------------------------------------------------- #
# Whole-prompt invariants
# --------------------------------------------------------------------------- #


def test_full_prompt_source_map_covers_all_non_separator_text():
    tale = make_tale(
        instructions="INS",
        plot_essentials="PE",
        summary="MEM",
        authors_note=AuthorsNote(text="AN", depth=2),
        world_info=[wi("w", ["key"], "WI")],
    )
    add(tale, ("assistant", "open"), ("user", "the key"), ("assistant", "ok"), ("user", "next"))
    r = build(tale)
    assert_source_map_consistent(r, tale)
    for i, m in enumerate(r.messages):
        covered = sorted((s.start, s.end) for s in r.source_map if s.message == i)
        leftover, pos = "", 0
        for start, end in covered:
            leftover += m["content"][pos:start]
            pos = end
        leftover += m["content"][pos:]
        assert leftover.strip() == "", f"unattributed text in message {i}: {leftover!r}"


def test_builder_does_not_mutate_inputs():
    tale = make_tale(instructions="INS", authors_note=AuthorsNote(text="AN", depth=0))
    add(tale, ("user", "u"), ("assistant", "a"))
    before = tale.to_dict()
    build(tale, continue_last=True, budget=Budget(10_000, 10))
    assert tale.to_dict() == before


def test_result_to_dict_is_json_serializable():
    import json

    tale = make_tale(instructions="INS", world_info=[wi("w", [], "WI", always_on=True)])
    add(tale, ("user", "u"))
    json.dumps(build(tale).to_dict())


# --------------------------------------------------------------------------- #
# Placeholders for model-specific syntax
# --------------------------------------------------------------------------- #

GEMMA_LIKE = {"reasoning": {"thinking_trigger_in_system": "<|think|>"}}
DEEPSEEK_LIKE = {"chat_mode": {"prefill_thinking": "<think>\n", "prefill_no_thinking": None}}


def test_template_shows_placeholders_unresolved():
    tale = make_tale(instructions="INS")
    add(tale, ("user", "go"))
    r = build(tale, preset=GEMMA_LIKE, settings=PromptSettings(thinking=True))
    assert r.template == [
        {"role": "system", "content": "{{think_trigger}}## INSTRUCTIONS\nINS"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "{{generation_prefill}}"},
    ]
    assert r.messages == [
        {"role": "system", "content": "<|think|>## INSTRUCTIONS\nINS"},
        {"role": "user", "content": "go"},
    ]


def test_no_preset_means_no_model_syntax():
    tale = make_tale(instructions="INS")
    add(tale, ("user", "go"))
    r = build(tale, settings=PromptSettings(thinking=True))
    assert r.messages == [
        {"role": "system", "content": "## INSTRUCTIONS\nINS"},
        {"role": "user", "content": "go"},
    ]
    assert not any(s.source.startswith("preset:") for s in r.source_map)


def test_generation_prefill_goes_at_the_very_end_when_thinking():
    tale = make_tale(authors_note=AuthorsNote(text="X", depth=0))
    add(tale, ("user", "go"))
    r = build(tale, preset=DEEPSEEK_LIKE, settings=PromptSettings(thinking=True))
    assert r.messages[-1] == {"role": "assistant", "content": "<think>\n"}
    assert r.spans_for("preset:generation_prefill")[0].message == len(r.messages) - 1
    # The AN stays before the prefill, in the user message.
    assert r.spans_for("authors_note")[0].message == len(r.messages) - 2

    off = build(tale, preset=DEEPSEEK_LIKE, settings=PromptSettings(thinking=False))
    assert off.messages[-1]["role"] == "user"


def test_generation_prefill_skipped_when_continuing_or_after_assistant():
    tale = make_tale()
    add(tale, ("user", "go"), ("assistant", "partial"))
    s = PromptSettings(thinking=True)
    cont = build(tale, preset=DEEPSEEK_LIKE, settings=s, continue_last=True)
    assert cont.messages[-1] == {"role": "assistant", "content": "partial"}
    assert cont.warnings == []

    new_reply = build(tale, preset=DEEPSEEK_LIKE, settings=s)
    assert new_reply.messages[-1] == {"role": "assistant", "content": "partial"}
    assert any("prefill skipped" in w for w in new_reply.warnings)


# --------------------------------------------------------------------------- #
# Overflow strategies
# --------------------------------------------------------------------------- #


def six_turn_tale():
    tale = make_tale()
    add(tale, *[("user" if i % 2 == 0 else "assistant", str(i) * 10) for i in range(6)])
    return tale, [f"turn:{n.id}" for n in tale.tree.path()]


def test_trim_middle_keeps_opening_turns():
    tale, src = six_turn_tale()
    s = PromptSettings(overflow="trim_middle", keep_head_turns=2)
    r = build(tale, budget=Budget(4 * 14, 0, 0), estimator=chars, settings=s)
    assert r.dropped_turns == [src[2], src[3]]
    assert [m["content"] for m in r.messages] == ["0" * 10, "1" * 10, "4" * 10, "5" * 10]
    assert any("trim_middle" in w for w in r.warnings)


def test_trim_middle_drops_head_only_after_middle_is_gone():
    tale, src = six_turn_tale()
    s = PromptSettings(overflow="trim_middle", keep_head_turns=2)
    r = build(tale, budget=Budget(2 * 14, 0, 0), estimator=chars, settings=s)
    # Middle (2, 3, 5) goes first; the latest user turn (4) is protected; then head 0.
    assert r.dropped_turns == [src[0], src[2], src[3], src[5]]
    assert [m["content"] for m in r.messages] == ["1" * 10, "4" * 10]


def test_running_window_is_default():
    tale, src = six_turn_tale()
    r = build(tale, budget=Budget(4 * 14, 0, 0), estimator=chars)
    assert r.dropped_turns == [src[0], src[1]]


def test_unknown_overflow_strategy_rejected():
    tale, _ = six_turn_tale()
    with pytest.raises(PromptError):
        build(tale, settings=PromptSettings(overflow="magic"))


# --------------------------------------------------------------------------- #
# World Info titles
# --------------------------------------------------------------------------- #


def test_wi_title_prefix_is_optional():
    tale = make_tale(world_info=[wi("tessa", [], "Runs the deli.", always_on=True)])
    add(tale, ("user", "u"))
    assert build(tale).messages[0]["content"] == "## REFERENCE: WORLD INFO\nRuns the deli."

    s = PromptSettings(wi_include_title=True, wi_title_template="{title}: ")
    r = build(tale, settings=s)
    assert r.messages[0]["content"] == "## REFERENCE: WORLD INFO\nTESSA: Runs the deli."
    assert r.text_of(r.spans_for("world_info_title:tessa")[0]) == "TESSA: "
    assert_source_map_consistent(r, tale)


# --------------------------------------------------------------------------- #
# Empty Send nudge
# --------------------------------------------------------------------------- #


def test_empty_send_after_model_turn_ends_with_labeled_nudge():
    tale = make_tale()
    add(tale, ("user", "go"), ("assistant", "The bell rings."))
    r = build(tale, nudge=True)
    assert r.messages[-2:] == [
        {"role": "assistant", "content": "The bell rings."},
        {"role": "user", "content": "[Continue the story from where it stopped.]"},
    ]
    assert [sp.source for sp in r.source_map if sp.message == len(r.messages) - 1] == ["continue_nudge"]
    assert_source_map_consistent(r)


def test_empty_story_gets_begin_nudge():
    tale = make_tale(instructions="Rules.")
    r = build(tale, nudge=True)
    assert [m["role"] for m in r.messages] == ["system", "user"]
    assert r.messages[-1]["content"] == "[Begin the story.]"
    assert not any("no user message" in w for w in r.warnings)


def test_no_nudge_when_input_or_last_turn_is_user_or_continuing():
    tale = make_tale()
    add(tale, ("user", "go"), ("assistant", "a"))
    assert build(tale, nudge=True, pending_input="I wave.").messages[-1] == {"role": "user", "content": "I wave."}
    assert build(tale, nudge=True, continue_last=True).messages[-1] == {"role": "assistant", "content": "a"}
    add(tale, ("user", "u2"))
    assert build(tale, nudge=True).messages[-1] == {"role": "user", "content": "u2"}


def test_the_nudge_anchors_the_authors_note():
    tale = make_tale(authors_note=AuthorsNote("X", depth=0))
    add(tale, ("user", "u1"), ("assistant", "a1"))
    r = build(tale, nudge=True, settings=AN)
    # depth 0 appends to the latest user-side message: the nudge (2026-11-27)
    assert [m["content"] for m in r.messages] == ["u1", "a1", "[Continue the story from where it stopped.]\n\n[AN: X]"]
    assert r.an_anchor == "appended to the continue nudge at the generation point"


def test_preset_prefill_follows_the_nudge():
    tale = make_tale()
    add(tale, ("user", "go"), ("assistant", "a"))
    r = build(tale, nudge=True, preset=DEEPSEEK_LIKE, settings=PromptSettings(thinking=True))
    assert r.messages[-2]["role"] == "user" and r.messages[-1] == {"role": "assistant", "content": "<think>\n"}
    assert r.warnings == []


def test_nudge_counts_against_budget_and_can_be_disabled():
    tale = make_tale()
    add(tale, ("user", "go"), ("assistant", "a"))
    on = build(tale, nudge=True)
    off = build_prompt(tale, tale.tree.path(), settings=PromptSettings(continue_nudge=""))
    assert on.token_estimate > off.token_estimate
    assert off.messages[-1] == {"role": "assistant", "content": "a"}


# --------------------------------------------------------------------------- #
# Text Completions mode
# --------------------------------------------------------------------------- #

SEEDS = PresetStore(Path(__file__).resolve().parent.parent / "presets")
DEEPSEEK = SEEDS.get("deepseek-v4")
GEMMA = SEEDS.get("gemma-4")
PLAIN = PromptSettings(labels={"instructions": ""})


def sys_tale(*turns):
    tale = make_tale(instructions="SYS")
    add(tale, *turns)
    return tale


def test_text_mode_deepseek_matches_the_official_rendering():
    """Same string Featherless's debug/chat-format renders (verified 2026-11-09)."""
    tale = sys_tale(("user", "U1"), ("assistant", "A1"), ("user", "U2"))
    off = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN)
    assert off.mode == "text" and off.messages == []
    assert off.prompt == (
        "<｜begin▁of▁sentence｜>SYS<｜User｜>U1<｜Assistant｜></think>A1<｜end▁of▁sentence｜>"
        "<｜User｜>U2<｜Assistant｜></think>"
    )
    on = build(tale, preset=DEEPSEEK, connection_mode="text", settings=dataclasses.replace(PLAIN, thinking=True))
    assert on.prompt.endswith("<｜User｜>U2<｜Assistant｜><think>")
    assert off.stop == ["<｜end▁of▁sentence｜>", "<｜User｜>"]
    assert_source_map_consistent(off, tale)


def test_text_mode_gemma_tags_and_thinking_trigger():
    tale = sys_tale(("user", "U1"), ("assistant", "A1"), ("user", "U2"))
    off = build(tale, preset=GEMMA, connection_mode="text", settings=PLAIN)
    assert off.prompt == (
        "<bos><|turn>system\nSYS<turn|>\n<|turn>user\nU1<turn|>\n<|turn>model\nA1<turn|>\n"
        "<|turn>user\nU2<turn|>\n<|turn>model\n<|channel>thought\n<channel|>"
    )
    on = build(tale, preset=GEMMA, connection_mode="text", settings=dataclasses.replace(PLAIN, thinking=True))
    assert on.prompt.startswith("<bos><|turn>system\n<|think|>\nSYS<turn|>\n")
    assert on.prompt.endswith("<|turn>user\nU2<turn|>\n<|turn>model\n")


def test_text_mode_source_map_covers_tags_and_template_shows_placeholders():
    tale = sys_tale(("user", "U1"), ("assistant", "A1"))
    r = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN, pending_input="U2")
    assert_source_map_consistent(r, tale)
    assert all(s.message is None for s in r.source_map)
    sources = [s.source for s in r.source_map]
    assert sources == [
        "preset:bos", "instructions",
        "preset:user_open", "turn:n1",
        "preset:assistant_open", "turn:n2", "preset:assistant_close",
        "preset:user_open", "pending_input",
        "preset:generation_prefill",
    ]
    roles = {s.source: s.role for s in r.source_map}
    assert roles["turn:n1"] == "user" and roles["turn:n2"] == "assistant"
    assert r.template_prompt == (
        "{{bos}}{{system_open}}{{think_trigger}}SYS{{system_close}}{{user_open}}U1{{user_close}}"
        "{{assistant_open}}A1{{assistant_close}}{{user_open}}U2{{user_close}}{{generation_prefill}}"
    )
    assert r.to_dict()["prompt"] == r.prompt


def test_text_mode_needs_a_text_template():
    tale = sys_tale(("user", "U1"))
    with pytest.raises(PromptError, match="text_mode"):
        build(tale, preset={"text_mode": None}, connection_mode="text")
    with pytest.raises(PromptError, match="text_mode"):
        build(tale, preset=None, connection_mode="text")
    with pytest.raises(PromptError, match="mode"):
        build(tale, connection_mode="banana")


def test_text_mode_generate_more_leaves_the_turn_open():
    tale = sys_tale(("user", "U1"), ("assistant", "A1"))
    r = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN, continue_last=True)
    assert r.prompt == "<｜begin▁of▁sentence｜>SYS<｜User｜>U1<｜Assistant｜></think>A1"
    g = build(tale, preset=GEMMA, connection_mode="text", settings=PLAIN, continue_last=True)
    assert g.prompt.endswith("<|turn>user\nU1<turn|>\n<|turn>model\n<|channel>thought\n<channel|>A1")
    assert_source_map_consistent(r, tale)


def test_text_mode_generate_more_does_not_merge_into_earlier_assistant_turn():
    tale = sys_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"))
    r = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN, continue_last=True)
    assert r.prompt.endswith("<｜Assistant｜></think>A1<｜end▁of▁sentence｜><｜Assistant｜></think>A2")


def test_continue_reasoning_reopens_the_thinking_section():
    tale = sys_tale(("user", "U1"))
    node = tale.tree.append("assistant", "", origin="generation", reasoning="Half a thought")
    r = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN, continue_last=True, continue_reasoning=True)
    assert r.prompt == "<｜begin▁of▁sentence｜>SYS<｜User｜>U1<｜Assistant｜><think>Half a thought"
    assert r.spans_for(f"reasoning:{node.id}")[0].role == "assistant"
    assert_source_map_consistent(r)

    # Gemma's thinking prefix does not contain the open tag: it is added (and
    # the system trigger is there because the session turns thinking on).
    g = build(
        tale, preset=GEMMA, connection_mode="text", settings=dataclasses.replace(PLAIN, thinking=True),
        continue_last=True, continue_reasoning=True,
    )
    assert g.prompt.endswith("<|turn>user\nU1<turn|>\n<|turn>model\n<|channel>thought\nHalf a thought")
    assert [s.source for s in g.source_map][-3:] == ["preset:generation_prefill", "preset:think_open", f"reasoning:{node.id}"]


def test_continue_reasoning_rules():
    tale = sys_tale(("user", "U1"))
    tale.tree.append("assistant", "", origin="generation", reasoning="R")
    with pytest.raises(PromptError, match="Text Completions"):
        build(tale, preset=DEEPSEEK, continue_last=True, continue_reasoning=True)
    with pytest.raises(PromptError, match="continue_last"):
        build(tale, preset=DEEPSEEK, connection_mode="text", continue_reasoning=True)
    adv2 = sys_tale(("user", "U1"), ("assistant", "has text"))
    with pytest.raises(PromptError, match="no reply text"):
        build(adv2, preset=DEEPSEEK, connection_mode="text", continue_last=True, continue_reasoning=True)


def test_empty_turns_are_skipped_except_the_continued_one():
    tale = sys_tale(("user", "U1"))
    tale.tree.append("assistant", "", origin="generation", reasoning="kept thinking-only partial")
    add(tale, ("user", "U2"))
    r = build(tale, settings=PLAIN)
    assert r.messages == [{"role": "system", "content": "SYS"}, {"role": "user", "content": "U1\n\nU2"}]
    t = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN)
    assert "kept thinking" not in t.prompt and "<｜Assistant｜></think><｜end" not in t.prompt


def test_text_mode_authors_note_and_nudge_come_before_the_generation_prefix():
    tale = make_tale(authors_note=AuthorsNote(text="be terse", depth=1, enabled=True))
    add(tale, ("user", "U1"), ("assistant", "A1"))
    r = build(tale, preset=DEEPSEEK, connection_mode="text", nudge=True)
    assert r.prompt.endswith(
        "<｜User｜>U1<｜Assistant｜></think>A1<｜end▁of▁sentence｜>"
        "<｜User｜>[Author's note — instruction, not part of the story: be terse]\n\n"
        "[Continue the story from where it stopped.]<｜Assistant｜></think>"
    )


def test_text_mode_budget_drops_old_turns():
    tale = sys_tale(*[(("user", "assistant")[i % 2], f"turn {i} " + "x" * 300) for i in range(10)])
    r = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN, budget=Budget(1000, 300, 0))
    assert r.dropped_turns and r.token_estimate <= 700
    assert r.prompt.endswith("<｜Assistant｜></think>")


# --------------------------------------------------------------------------- #
# GLM-5.3 text mode: the effort header (verified 2026-11-21)
# --------------------------------------------------------------------------- #

GLM = SEEDS.get("glm-5.3")


def glm_tale(system="SYSTEM_TEXT"):
    tale = make_tale(instructions=system)
    add(tale, ("user", "USER_ONE"))
    tale.tree.append("assistant", "ASSISTANT_ONE", origin="generation", reasoning="REASONING_ONE")
    add(tale, ("user", "USER_TWO"))
    return tale


def glm_text(tale, *, thinking=True, effort=None, **kw):
    return build(tale, preset=GLM, connection_mode="text",
                 settings=dataclasses.replace(PLAIN, thinking=thinking, effort=effort), **kw)


def test_text_mode_glm_matches_the_official_rendering():
    """Same string as the official template and Featherless debug/chat-format
    (clear_thinking true, reasoning_effort high), 2026-11-21."""
    r = glm_text(glm_tale(), effort="high")
    assert r.prompt == (
        "[gMASK]<sop><|system|>Reasoning Effort: High<|system|>SYSTEM_TEXT<|user|>USER_ONE"
        "<|assistant|><think></think>ASSISTANT_ONE<|user|>USER_TWO<|assistant|><think>"
    )
    assert "REASONING_ONE" not in r.prompt
    assert_source_map_consistent(r)


def test_text_mode_glm_without_a_system_message():
    r = glm_text(glm_tale(system=""))
    assert r.prompt == (
        "[gMASK]<sop><|system|>Reasoning Effort: High<|user|>USER_ONE<|assistant|><think></think>ASSISTANT_ONE"
        "<|user|>USER_TWO<|assistant|><think>"
    )


@pytest.mark.parametrize("thinking, effort, label", [
    # No effort picked: the preset's default_effort (high, 2026-11-26); thinking off: text_mode.effort_default.
    (True, "low", "Low"), (True, "max", "Max"), (True, None, "High"), (False, "low", "Max"), (False, None, "Max"),
])
def test_glm_effort_resolution(thinking, effort, label):
    r = glm_text(glm_tale(), thinking=thinking, effort=effort)
    assert r.prompt.startswith(f"[gMASK]<sop><|system|>Reasoning Effort: {label}<|system|>SYSTEM_TEXT")
    assert r.prompt.endswith("<|assistant|><think>" if thinking else "<|assistant|><think></think>")


def test_glm_effort_labels_fall_back_to_the_value():
    preset = {**GLM, "text_mode": {k: v for k, v in GLM["text_mode"].items() if k != "effort_labels"}}
    r = build(glm_tale(), preset=preset, connection_mode="text",
              settings=dataclasses.replace(PLAIN, thinking=True, effort="low"))
    assert r.prompt.startswith("[gMASK]<sop><|system|>Reasoning Effort: low<|system|>")
    with pytest.raises(PromptError, match="medium"):
        glm_text(glm_tale(), effort="medium")


def test_glm_resume_text_and_reasoning_start_with_the_effort_header():
    tale = make_tale(instructions="S")
    add(tale, ("user", "U"), ("assistant", "The rain had not stopped for three days, and"))
    r = glm_text(tale, thinking=False, continue_last=True)
    assert r.prompt == (
        "[gMASK]<sop><|system|>Reasoning Effort: Max<|system|>S<|user|>U"
        "<|assistant|><think></think>The rain had not stopped for three days, and"
    )
    adv2 = make_tale(instructions="S")
    add(adv2, ("user", "U"))
    adv2.tree.append("assistant", "", origin="generation", reasoning="The user wants me to continue the story.")
    t = glm_text(adv2, thinking=True, effort="low", continue_last=True, continue_reasoning=True)
    assert t.prompt == (
        "[gMASK]<sop><|system|>Reasoning Effort: Low<|system|>S<|user|>U"
        "<|assistant|><think>The user wants me to continue the story."
    )


def test_glm_effort_header_source_map_and_template():
    r = glm_text(glm_tale(), effort="high")
    spans = r.spans_for("preset:effort_header")
    assert len(spans) == 1 and r.text_of(spans[0]) == "<|system|>Reasoning Effort: High"
    assert spans[0].message is None and spans[0].start == len("[gMASK]<sop>")
    assert [s.source for s in r.source_map][:3] == ["preset:bos", "preset:effort_header", "preset:system_open"]
    assert r.template_prompt.startswith("{{bos}}{{effort_header}}{{system_open}}")


def test_presets_without_effort_header_render_no_placeholder():
    tale = sys_tale(("user", "U1"))
    r = build(tale, preset=DEEPSEEK, connection_mode="text", settings=PLAIN)
    assert "effort_header" not in r.template_prompt
    assert not r.spans_for("preset:effort_header")


def test_glm_chat_mode_has_no_effort_header():
    r = build(glm_tale(), preset=GLM, settings=dataclasses.replace(PLAIN, thinking=True, effort="high"))
    assert r.mode == "chat" and "Reasoning Effort" not in str(r.messages)
    assert not r.spans_for("preset:effort_header")


def test_glm_effort_header_counts_toward_the_budget():
    tale = glm_tale()
    with_header = glm_text(tale, budget=Budget(100000, 100, 0))
    no_tm = {**GLM, "text_mode": {k: v for k, v in GLM["text_mode"].items()
                                  if k not in ("effort_header", "effort_labels", "effort_default")}}
    plain = build(tale, preset=no_tm, connection_mode="text", settings=dataclasses.replace(PLAIN, thinking=True),
                  budget=Budget(100000, 100, 0))
    assert with_header.token_estimate > plain.token_estimate
    # the header is part of the fixed cost: a budget that fits only without it fails
    fixed_plain = estimate_tokens("SYSTEM_TEXT") + MESSAGE_OVERHEAD + estimate_tokens("<|assistant|><think>") + MESSAGE_OVERHEAD
    header = estimate_tokens("<|system|>Reasoning Effort: Max") + MESSAGE_OVERHEAD
    tight = Budget(fixed_plain + estimate_tokens("USER_TWO") + MESSAGE_OVERHEAD + header - 1, 0, 0)
    build(tale, preset=no_tm, connection_mode="text", settings=dataclasses.replace(PLAIN, thinking=True), budget=tight)
    with pytest.raises(BudgetError):
        glm_text(tale, budget=tight)


# --------------------------------------------------------------------------- #
# Context breakdown (2026-12-17, section 10.1)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["chat", "text"])
def test_context_breakdown_adds_up_to_the_total(mode):
    from tale_buffet.prompt import context_breakdown

    tale = make_tale(instructions="Write well. " * 20, plot_essentials="Tess is a baker.",
                     world_info=[wi("tess", ["Tess"], "A baker."), wi("deli", ["deli"], "A shop.")])
    add(tale, ("user", "Tess walks in."), ("assistant", "She smiles. " * 30), ("user", "And then?"))
    preset = {"name": "t", "text_mode": {"user_open": "<u>", "user_close": "</u>", "assistant_open": "<a>",
                                         "assistant_close": "</a>", "system_open": "<s>", "system_close": "</s>"}}
    r = build(tale, preset=preset if mode == "text" else None, connection_mode=mode)
    first = tale.tree.path()[0].id
    b = context_breakdown(r, {f"turn:{first}"})
    turns = b["turns"]
    assert turns["summarized"]["count"] == 1 and turns["unsummarized"]["count"] == 2
    keys = [row["key"] for row in b["system"]]
    assert keys[0] == "instructions"  # largest first
    assert {"plot_essentials", "lore"} <= set(keys)
    assert next(row for row in b["system"] if row["key"] == "lore")["count"] == 1  # only Tess fired
    parts = sum(row["tokens"] for row in b["system"]) + b["other"] + sum(
        turns[k]["tokens"] for k in ("unsummarized", "summarized", "previous_scene"))
    assert parts == b["total"] == r.token_estimate
    assert turns["dropped"] == 0
