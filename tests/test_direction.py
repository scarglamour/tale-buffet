"""Per-turn direction (docs/plans/2026-11-22-per-turn-direction.md): one-off
guidance for the next reply, sent at the generation point, stored on that reply."""

import itertools
import json

import pytest

from tale_buffet.tale import Tale
from tale_buffet.chat import Chat
from tale_buffet.export import ExportOptions, export_markdown
from tale_buffet.model import AuthorsNote, Context
from tale_buffet.prompt import (
    DEFAULT_BEGIN_NUDGE as BEGIN,
    DEFAULT_CONTINUE_NUDGE as NUDGE,
    DEFAULT_DIRECTION_TEMPLATE,
    Budget,
    BudgetError,
    PromptSettings,
    assemble_prompt,
    build_prompt,
    finish_prompt,
)
from tale_buffet.script_context import apply_script_text, script_view
from tale_buffet.tree import TurnTree

from test_generate_more import PREFILL, make
from test_session import chunk, collect, make_session, run

# Bare direction text, no labels: the messages are easy to compare.
PLAIN = PromptSettings(labels={"instructions": ""}, direction_template="")
D = "Tessa finds the letter.\nShe does not open it yet."
AN = "[Author's note — instruction, not part of the story: Keep it light.]"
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


def build(a, settings=PLAIN, direction=D, **kw):
    return build_prompt(a, a.tree.path(), settings=settings, direction=direction, **kw)


def roles(r):
    return [(m["role"], m["content"]) for m in r.messages]


# --------------------------------------------------------------------------- #
# Placement (6.1 step 4)
# --------------------------------------------------------------------------- #


def test_with_prose_after_the_user_turn_and_a_depth_0_authors_note():
    a = make_tale(("user", "U1"), ("assistant", "A1"), ("user", "U2"),
                  authors_note=AuthorsNote(text="Keep it light.", depth=0))
    r = build(a)
    assert roles(r)[-1] == ("user", f"U2\n\n{AN}\n\n{D}")
    span = r.spans_for("direction")
    assert len(span) == 1 and r.text_of(span[0]) == D and span[0].role == "user"
    assert r.direction == D


def test_alone_after_a_reply_before_the_continue_nudge():
    r = build(make_tale(("user", "U1"), ("assistant", "A1")))
    assert roles(r) == [("user", "U1"), ("assistant", "A1"), ("user", f"{D}\n\n{NUDGE}")]


def test_on_an_empty_story_before_the_begin_nudge():
    assert roles(build(make_tale())) == [("user", f"{D}\n\n{BEGIN}")]


def test_guided_retry_puts_it_before_the_revision_request():
    r = build(make_tale(("user", "U1"), ("assistant", "A1")), revision=[("Revise it.", "guided_retry")])
    assert roles(r)[-1] == ("user", f"{D}\n\nRevise it.")
    r = build(make_tale(("user", "U1")), revision=[("Revise it.", "guided_retry")])
    assert roles(r)[-1] == ("user", f"U1\n\n{D}\n\nRevise it.")


def test_never_in_an_assistant_message_and_before_the_prefill():
    preset = {"id": "p", "chat_mode": {"prefill_no_thinking": "<x>"}}
    for turns in ([("user", "U")], [("user", "U"), ("assistant", "A")], []):
        r = build(make_tale(*turns), preset=preset)
        assert r.messages[-1] == {"role": "assistant", "content": "<x>"}
        assert D in r.messages[-2]["content"] and r.messages[-2]["role"] == "user"
        assert all(D not in m["content"] for m in r.messages if m["role"] == "assistant")


def test_the_default_template_wraps_it():
    r = build(make_tale(("user", "U")), settings=PromptSettings())
    assert r.messages[-1]["content"] == "U\n\n" + DEFAULT_DIRECTION_TEMPLATE.replace("{direction}", D)
    assert DEFAULT_DIRECTION_TEMPLATE.startswith("[Direction for this reply")


def test_no_direction_no_block():
    for direction in (None, "", "  \n"):
        r = build(make_tale(("user", "U")), direction=direction)
        assert roles(r) == [("user", "U")] and r.direction is None and not r.spans_for("direction")


def test_text_mode_renders_it_inside_the_user_tags():
    r = build(make_tale(("user", "U")), preset=TEXT_PRESET, connection_mode="text")
    assert r.prompt == f"<s>[U]U\n\n{D}[/U][A]"
    r = build(make_tale(("user", "U"), ("assistant", "A")), preset=TEXT_PRESET, connection_mode="text")
    assert r.prompt == f"<s>[U]U[/U][A]A[/A][U]{D}\n\n{NUDGE}[/U][A]"


def test_resume_puts_it_before_the_continued_turn():
    a = make_tale(("user", "U"), ("assistant", "A cut"))
    assert roles(build(a, continue_last=True)) == [("user", f"U\n\n{D}"), ("assistant", "A cut")]
    a = make_tale(("user", "U"), ("assistant", "A1"), ("assistant", "A2 cut"))
    r = build(a, continue_last=True)  # after the history nudge before the continued reply
    assert roles(r) == [("user", "U"), ("assistant", "A1"), ("user", f"{NUDGE}\n\n{D}"), ("assistant", "A2 cut")]


def test_directions_of_earlier_replies_are_never_in_the_history():
    a = make_tale(("user", "U1"))
    a.tree.append("assistant", "A1", origin="generation", direction="OLD DIRECTION")
    a.tree.append("user", "U2", origin="input")
    a.tree.append("assistant", "A2", origin="generation")
    r = build(a, direction=None)
    assert all("OLD DIRECTION" not in m["content"] for m in r.messages)


# --------------------------------------------------------------------------- #
# Budget (6.5)
# --------------------------------------------------------------------------- #


def test_the_direction_is_never_dropped():
    a = make_tale(*[(r, f"{r} turn {i} " + "x" * 300) for i in range(6) for r in ("user", "assistant")])
    r = build(a, direction="plan " * 60, budget=Budget(context_size=600, max_output=100))
    assert r.dropped_turns and r.spans_for("direction")
    with pytest.raises(BudgetError, match="direction"):
        build(a, direction="plan " * 600, budget=Budget(context_size=600, max_output=100))


# --------------------------------------------------------------------------- #
# Scripts (section 18)
# --------------------------------------------------------------------------- #


def assembly(a):
    return assemble_prompt(a, a.tree.path(), settings=PLAIN, direction=D)


def test_the_context_hook_does_not_see_it():
    asm = assembly(make_tale(("user", "U1"), ("assistant", "A1"), ("user", "U2")))
    assert D.splitlines()[0] not in script_view(asm).text


def test_it_is_inserted_again_after_a_rebuild():
    asm = assembly(make_tale(("user", "U1"), ("assistant", "A1"), ("user", "U2"), instructions="Rules."))
    # Toolbox-style: the script writes its own layout around the turns.
    rebuilt = "Rules.\n\n<<story>>\nU1\n\nA1\n\n[note from a script]\n\nU2"
    new, _ = apply_script_text(asm, script_view(asm), rebuilt)
    r = finish_prompt(new)
    assert sum(m["content"].count(D) for m in r.messages) == 1
    assert r.messages[-1] == {"role": "user", "content": f"[note from a script]\n\nU2\n\n{D}"}


def test_whole_prompt_replacement_gets_it_appended():
    asm = assembly(make_tale(("user", "U1"), ("assistant", "A1")))
    new, notes = apply_script_text(asm, script_view(asm), "Something else entirely.")
    assert "replaced the whole prompt" in notes[0]
    assert roles(finish_prompt(new)) == [("user", f"Something else entirely.\n\n{D}")]


# --------------------------------------------------------------------------- #
# Session: Send, Retry, Guided Retry, Resume
# --------------------------------------------------------------------------- #


def last_user_message(fake):
    return [m for m in fake.requests[-1]["messages"] if m["role"] == "user"][-1]["content"]


def test_send_stores_it_on_the_reply_and_in_the_log_record():
    s, fake = make_session()
    run(collect(s.generate("send", "Go", direction="Make it rain.")))
    user, reply = s.tale.tree.path()
    assert "Make it rain." in last_user_message(fake)
    assert user.meta.direction is None and reply.meta.direction == "Make it rain."
    assert s.last_record["direction"] == "Make it rain."
    run(collect(s.generate("send", "Next.")))  # no direction: none sent, none stored, none in the record
    assert all("Make it rain." not in m["content"] for m in fake.requests[-1]["messages"])
    assert s.tale.tree.cursor_node.meta.direction is None and "direction" not in s.last_record


def test_direction_alone_creates_no_user_turn():
    s, fake = make_session()
    run(collect(s.generate("send", "", direction="Open on a storm.")))
    (reply,) = s.tale.tree.path()
    assert reply.role == "assistant" and reply.meta.direction == "Open on a storm."
    assert "Open on a storm." in last_user_message(fake) and BEGIN in last_user_message(fake)


def test_retry_reuses_the_replys_direction_or_takes_the_box():
    s, fake = make_session()
    run(collect(s.generate("send", "Go", direction="Plan A")))
    run(collect(s.generate("retry")))
    assert "Plan A" in last_user_message(fake) and s.tale.tree.cursor_node.meta.direction == "Plan A"
    run(collect(s.generate("retry", direction="Plan B")))
    assert "Plan B" in last_user_message(fake) and "Plan A" not in last_user_message(fake)
    assert s.tale.tree.cursor_node.meta.direction == "Plan B"
    run(collect(s.generate("send", "More.")))
    run(collect(s.generate("retry")))  # no direction anywhere
    assert s.tale.tree.cursor_node.meta.direction is None
    assert all("Plan" not in m["content"] for m in fake.requests[-1]["messages"])


def test_guided_retry_sends_the_replys_direction():
    s, fake = make_session()
    run(collect(s.generate("send", "Go", direction="Plan A")))
    run(collect(s.generate("guided_retry", critique="Too long.", direction="ignored")))
    assert "Plan A" in last_user_message(fake) and "ignored" not in json.dumps(fake.requests[-1])
    assert s.tale.tree.cursor_node.meta.direction == "Plan A"


def test_resume_sends_the_replys_direction(tmp_path):
    s, fake = make(tmp_path, model="some/unknown-model", profiles=(PREFILL,))
    fake.scripts.append([chunk("Start", finish="length")])
    run(collect(s.generate("send", "Go", direction="Plan A")))
    fake.scripts.append([chunk(" here.", finish="stop")])
    run(collect(s.generate("continue", direction="ignored")))
    msgs = fake.requests[-1]["messages"]
    assert msgs[-1] == {"role": "assistant", "content": "Start"} and "Plan A" in msgs[-2]["content"]
    node = s.tale.tree.cursor_node
    assert node.content == "Start here." and node.meta.direction == "Plan A"


def test_the_meter_counts_the_direction_box():
    s, _ = make_session()
    without = s.preview("Go")["tokens"]
    assert s.preview("Go", "plan " * 100)["tokens"] > without


# --------------------------------------------------------------------------- #
# Export, chat transcript, files
# --------------------------------------------------------------------------- #


def test_export_shows_a_direction_line_only_on_replies_with_one():
    a = make_tale(("user", "U1"))
    a.tree.append("assistant", "A1", origin="generation", direction="Plan A\nsecond line")
    a.tree.append("user", "U2", origin="input")
    a.tree.append("assistant", "A2", origin="generation")
    text = export_markdown(a, a.tree.path(), ExportOptions()).text
    assert text.count("> Direction:") == 1 and "> Direction: Plan A\n> second line\n\nA1" in text
    assert "Plan A" not in export_markdown(a, a.tree.path(), ExportOptions(metadata=False)).text


def test_the_chat_transcript_leaves_directions_out():
    from tale_buffet.chat_prompt import build_chat_prompt

    ref = make_tale(("user", "U"))
    ref.tree.append("assistant", "The reply.", origin="generation", direction="SECRET PLAN")
    r = build_chat_prompt(Chat(), [], ref)
    assert "The reply." in r.messages[0]["content"] and "SECRET PLAN" not in r.messages[0]["content"]


def test_files_without_a_direction_load_and_save_unchanged():
    a = make_tale(("user", "U"), ("assistant", "A"))
    d = a.to_dict()
    assert all("direction" not in n["meta"] for n in d["tree"]["nodes"].values())
    assert Tale.from_dict(d).to_dict() == d
    a.tree.cursor_node.meta.direction = "Plan"
    assert Tale.from_dict(a.to_dict()).tree.cursor_node.meta.direction == "Plan"


def test_the_old_plans_fields_are_dropped_on_load():
    a = make_tale(("user", "U"), ("assistant", "A"))
    d = a.to_dict()
    clean = json.loads(json.dumps(d))
    d["context"]["direction"] = {"text": "old", "enabled": True}
    d["directions"] = [{"id": 1, "text": "old"}]
    d["tree"]["nodes"][a.tree.cursor]["meta"]["direction_version"] = 1
    assert Tale.from_dict(d).to_dict() == clean
    chat = Chat.from_dict({**Chat().to_dict(), "reference": {"direction": True, "memory": False}})
    assert "direction" not in chat.reference and chat.reference["summary"] is False
