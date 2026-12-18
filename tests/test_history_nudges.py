"""6.1 step 2: the continue nudge between consecutive assistant turns
(docs/plans/2026-11-20-continue-nudge-in-history.md). Every assistant message
in a prompt is exactly one generated reply."""

import dataclasses
import itertools

from tale_buffet.tale import Tale
from tale_buffet.model import AuthorsNote, Context
from tale_buffet.prompt import (
    DEFAULT_CONTINUE_NUDGE as NUDGE,
    HISTORY_NUDGE_SOURCE,
    Budget,
    PromptSettings,
    assemble_prompt,
    build_prompt,
    estimate_tokens,
    finish_prompt,
)
from tale_buffet.script_context import apply_script_text, script_view
from tale_buffet.tree import TurnTree

PLAIN = PromptSettings(labels={"instructions": ""})
TEXT_PRESET = {"id": "t", "text_mode": {"bos": "<s>", "system_open": "[S]", "system_close": "[/S]",
                                         "user_open": "[U]", "user_close": "[/U]", "assistant_open": "[A]",
                                         "assistant_close": "[/A]", "generation_prefix_no_thinking": "[A]"}}


def make_tale(*turns, **ctx):
    counter = itertools.count()
    a = Tale(title="t", context=Context(**ctx),
                  tree=TurnTree(id_factory=lambda: f"n{next(counter)}", clock=lambda: "t"))
    for role, text in turns:
        a.tree.append(role, text, origin="input" if role == "user" else "generation")
    return a


def build(a, settings=PLAIN, **kw):
    return build_prompt(a, a.tree.path(), settings=settings, **kw)


def roles(r):
    return [(m["role"], m["content"]) for m in r.messages]


def test_a_nudge_between_two_replies():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"), ("user", "U2"))
    r = build(a)
    assert roles(r) == [("user", "U1"), ("assistant", "A1"), ("user", NUDGE), ("assistant", "A2"), ("user", "U2")]
    span = r.spans_for(HISTORY_NUDGE_SOURCE)
    assert len(span) == 1 and (span[0].message, span[0].start, span[0].end, span[0].role) == (2, 0, len(NUDGE), "user")


def test_three_continues_in_a_row():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"), ("assistant", "A3"), ("assistant", "A4"))
    r = build(a)  # an empty Send after them: the generation-point nudge too
    assert roles(r) == [("user", "U1"), ("assistant", "A1"), ("user", NUDGE), ("assistant", "A2"),
                        ("user", NUDGE), ("assistant", "A3"), ("user", NUDGE), ("assistant", "A4"), ("user", NUDGE)]
    assert len(r.spans_for(HISTORY_NUDGE_SOURCE)) == 3 and len(r.spans_for("continue_nudge")) == 1
    assert all("\n\n" not in m["content"] for m in r.messages if m["role"] == "assistant")


def test_an_empty_nudge_merges_as_before():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"))
    r = build(a, settings=dataclasses.replace(PLAIN, continue_nudge=""))
    assert roles(r) == [("user", "U1"), ("assistant", "A1\n\nA2")]


def test_player_turns_are_still_merged():
    a = make_tale(("user", "U1"), ("user", "U2"), ("assistant", "A1"))
    assert roles(build(a))[:2] == [("user", "U1\n\nU2"), ("assistant", "A1")]


def test_only_model_text_and_the_fallback_authors_note():
    a = make_tale(("assistant", "Opening.\n" + "x" * 600), ("assistant", "More."), ("assistant", "Even more."),
                  authors_note=AuthorsNote(text="STEER", depth=1))
    settings = dataclasses.replace(PLAIN, an_template="[AN: {text}]")
    r = build(a, settings=settings)
    without = build(a, settings=dataclasses.replace(settings, continue_nudge=""))
    assert len(r.spans_for(HISTORY_NUDGE_SOURCE)) == 2
    # The nudges are anchors (2026-11-27): depth 1 is before the generation-point nudge.
    assert r.messages[-1] == {"role": "user", "content": f"[AN: STEER]\n\n{NUDGE}"}
    # Without nudges there is no anchor: inside the opening, as its own user part.
    an_msg = next(m for m in without.messages if "[AN: STEER]" in m["content"])
    assert an_msg["role"] == "user" and an_msg["content"] == "[AN: STEER]"
    assert without.messages[0]["content"].startswith("Opening.")


def test_the_authors_note_counts_the_continue_nudges():
    """2026-11-27: depth counts user-side messages, the continue nudges included,
    so the Author's Note stays near the end during runs of Continue."""
    turns = [("user", "U1"), ("assistant", "A1"), ("user", "U2"), ("assistant", "A2"), ("assistant", "A3")]
    settings = dataclasses.replace(PLAIN, an_template="[AN: {text}]")

    def at(depth, n=len(turns), **kw):
        r = build(make_tale(*turns[:n], authors_note=AuthorsNote(text="STEER", depth=depth)),
                  settings=dataclasses.replace(settings, **kw))
        return roles(r)

    # A user turn last (Send with text): before it, as before.
    assert at(1, 3) == [("user", "U1"), ("assistant", "A1"), ("user", "[AN: STEER]\n\nU2")]
    # Continue after a reply: before the generation-point nudge.
    assert at(1, 4)[-1] == ("user", f"[AN: STEER]\n\n{NUDGE}")
    # Two Continues in a row: depth 1 before the generation-point nudge, depth 2
    # before the history nudge between the replies, depth 3 before U2.
    assert at(1) == [("user", "U1"), ("assistant", "A1"), ("user", "U2"), ("assistant", "A2"),
                     ("user", NUDGE), ("assistant", "A3"), ("user", f"[AN: STEER]\n\n{NUDGE}")]
    assert at(2)[4:] == [("user", f"[AN: STEER]\n\n{NUDGE}"), ("assistant", "A3"), ("user", NUDGE)]
    assert at(3)[2] == ("user", "[AN: STEER]\n\nU2")
    # Depth 0: appended to the generation-point nudge.
    assert at(0)[-1] == ("user", f"{NUDGE}\n\n[AN: STEER]")
    # No nudges sent: only user turns count (the old rule).
    assert at(1, continue_nudge="") == [("user", "U1"), ("assistant", "A1"), ("user", "[AN: STEER]\n\nU2"),
                                        ("assistant", "A2\n\nA3")]


def test_guided_retry_direction_and_continuity_are_not_anchors():
    a = make_tale(("user", "U1"), ("assistant", "A1"), authors_note=AuthorsNote(text="STEER", depth=1))
    settings = dataclasses.replace(PLAIN, an_template="[AN: {text}]")
    r = build(a, settings=settings, revision=[("Shorter.", "guided_retry:request")])
    assert roles(r)[0] == ("user", "[AN: STEER]\n\nU1") and r.an_anchor == "before turn:n1"
    r = build(a, settings=settings, direction="Rain starts.")
    assert roles(r)[-1][1].startswith("[AN: STEER]\n\n") and r.an_anchor == "before the continue nudge at the generation point"
    assert "Rain starts." in roles(r)[-1][1]


def test_budget_drops_a_nudge_with_the_reply_after_it():
    turns = [("user", "U1"), ("assistant", "A" * 400), ("assistant", "B" * 400), ("assistant", "C" * 400),
             ("user", "U2")]
    a = make_tale(*turns)
    full = build(a)
    # Room for everything but the oldest two blocks (U1 and the first reply):
    need = full.token_estimate
    r = build(a, budget=Budget(context_size=need, max_output=0, safety_margin=0))
    assert r.dropped_turns == []
    small = Budget(context_size=need - estimate_tokens("A" * 400) - estimate_tokens("U1") - 8, max_output=0,
                   safety_margin=0)
    r = build(a, budget=small)
    assert r.dropped_turns == ["turn:n1", "turn:n2"]
    # The nudge before B stays: it is first in the history now (user -> assistant).
    assert roles(r) == [("user", NUDGE), ("assistant", "B" * 400), ("user", NUDGE), ("assistant", "C" * 400),
                        ("user", "U2")]
    smaller = Budget(context_size=small.context_size - estimate_tokens("B" * 400) - 4, max_output=0, safety_margin=0)
    r = build(a, budget=smaller)
    assert r.dropped_turns == ["turn:n1", "turn:n2", "turn:n3"]  # B went, and the nudge before it
    assert roles(r) == [("user", NUDGE), ("assistant", "C" * 400), ("user", "U2")]


def test_a_nudge_left_after_a_player_turn_is_removed():
    # The last player turn is protected; the reply after it is dropped first.
    a = make_tale(("user", "U1"), ("assistant", "A" * 400), ("assistant", "B" * 40))
    full = build(a)
    budget = Budget(context_size=full.token_estimate - estimate_tokens("A" * 400) - 4, max_output=0, safety_margin=0)
    r = build(a, budget=budget)
    assert r.dropped_turns == ["turn:n2"]
    assert roles(r)[:2] == [("user", "U1"), ("assistant", "B" * 40)]  # not "U1\n\n[nudge]"


def test_nudges_count_in_the_budget():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"), ("user", "U2"))
    with_nudge = build(a).token_estimate
    without = build(a, settings=dataclasses.replace(PLAIN, continue_nudge="")).token_estimate
    assert with_nudge > without


def test_text_mode_renders_nudges_as_user_turns():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"), ("user", "U2"))
    r = build(a, preset=TEXT_PRESET, connection_mode="text")
    assert r.prompt == f"<s>[U]U1[/U][A]A1[/A][U]{NUDGE}[/U][A]A2[/A][U]U2[/U][A]"
    span = r.spans_for(HISTORY_NUDGE_SOURCE)[0]
    assert r.text_of(span) == NUDGE and span.role == "user"


def test_resume_keeps_the_nudge_before_the_continued_reply():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("assistant", "A2 cut"))
    r = build(a, continue_last=True)
    assert roles(r) == [("user", "U1"), ("assistant", "A1"), ("user", NUDGE), ("assistant", "A2 cut")]
    t = build(a, preset=TEXT_PRESET, connection_mode="text", continue_last=True)
    assert t.prompt == f"<s>[U]U1[/U][A]A1[/A][U]{NUDGE}[/U][A]A2 cut"


def test_wi_scan_depth_counts_turns_not_nudges():
    from tale_buffet.model import WorldInfoEntry

    wi = [WorldInfoEntry(id="w", title="Van", keys=["van"], content="The van is blue.")]
    a = make_tale(("user", "The van."), ("assistant", "A1"), ("assistant", "A2"), ("assistant", "A3"),
                  world_info=wi)
    r = build(a, settings=dataclasses.replace(PLAIN, wi_scan_depth=4))
    assert [h.entry_id for h in r.wi_fired] == ["w"]


# --------------------------------------------------------------------------- #
# Scripts (section 18)
# --------------------------------------------------------------------------- #


def assembled(a):
    return assemble_prompt(a, a.tree.path(), None, "chat", None, settings=PLAIN)


def script_story():
    return make_tale(("user", "You open the deli."), ("assistant", "Marco waves."), ("assistant", "He smiles."),
                     ("user", "You ask about the van."))


def test_the_script_view_has_no_history_nudges():
    a = assembled(script_story())
    assert any(b.history_nudge for b in a.blocks)
    view = script_view(a)
    assert NUDGE not in view.text
    assert view.text.endswith("Recent Story:\nYou open the deli.\n\nMarco waves.\n\nHe smiles.\n\nYou ask about the van.")


def test_an_edited_reply_is_still_separated_by_a_nudge():
    a = assembled(script_story())
    view = script_view(a)
    new, notes = apply_script_text(a, view, view.text.replace("He smiles.", "He smiles widely."))
    r = finish_prompt(new)
    assert roles(r)[-4:] == [("assistant", "Marco waves."), ("user", NUDGE), ("assistant", "He smiles widely."),
                             ("user", "You ask about the van.")]
    assert any(s.source == "script:edit:turn:n3" for s in r.source_map)


def test_a_rebuilt_context_keeps_replies_apart():
    a = assembled(script_story())
    view = script_view(a)
    rebuilt = "My own instructions.\n\nRecent Story:\nYou open the deli.\n\nMarco waves.\n\nHe smiles.\n\nYou ask about the van."
    new, _ = apply_script_text(a, view, rebuilt)
    r = finish_prompt(new)
    assert [m["role"] for m in r.messages] == ["system", "user", "assistant", "user", "assistant", "user"]
    assert r.messages[3]["content"] == NUDGE


def test_a_script_line_between_replies_needs_no_nudge():
    a = assembled(script_story())
    view = script_view(a)
    new, _ = apply_script_text(a, view, view.text.replace("Marco waves.\n\n", "Marco waves.\n\n[A bell rings.]\n\n"))
    r = finish_prompt(new)
    assert NUDGE not in [m["content"] for m in r.messages]
    assert ("user", "[A bell rings.]") in roles(r)


def test_a_whole_prompt_replacement_is_one_user_message():
    a = assembled(script_story())
    new, _ = apply_script_text(a, script_view(a), "Nothing like the story.")
    assert roles(finish_prompt(new)) == [("user", "Nothing like the story.")]
