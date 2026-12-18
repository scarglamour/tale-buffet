"""Chat mode: the Chat document and its prompt builder."""

import itertools

import pytest

from tale_buffet.tale import Tale
from tale_buffet.chat import DEFAULT_REFERENCE, DEFAULT_SYSTEM_PROMPT, Attachment, Chat, new_chat_id, normalize_reference, title_from_message
from tale_buffet.chat_prompt import ChatPromptSettings, build_chat_prompt
from tale_buffet.guided import DEFAULT_TEMPLATE, render_revision
from tale_buffet.model import AuthorsNote, Context, ModelError, WorldInfoEntry
from tale_buffet.presets import PresetStore
from tale_buffet.prompt import Budget, BudgetError, PromptError
from tale_buffet.tree import TurnTree

from test_presets import SEED_DIR


def tree():
    counter = itertools.count()
    return TurnTree(id_factory=lambda: f"n{next(counter)}", clock=lambda: "t")


def make_chat(*turns, system="SYS", **kw):
    c = Chat(system_prompt=system, tree=tree(), **kw)
    for role, text in turns:
        c.tree.append(role, text, origin="input" if role == "user" else "generation")
    return c


def story(**ctx):
    counter = itertools.count(100)
    tale = Tale(title="Night Deli", context=Context(**ctx),
                    tree=TurnTree(id_factory=lambda: f"s{next(counter)}", clock=lambda: "t"))
    tale.tree.append("user", "> You open the deli.", origin="input")
    tale.tree.append("assistant", "Tessa looks up.", origin="generation")
    return tale


def build(chat, ref=None, **kw):
    return build_chat_prompt(chat, chat.tree.path(), ref, **kw)


def consistent(r):
    for span in r.source_map:
        assert span.end - span.start == len(r.text_of(span))


# --------------------------------------------------------------------------- #
# Chat document
# --------------------------------------------------------------------------- #


def test_chat_round_trip_and_defaults():
    c = make_chat(("user", "Hi"), ("assistant", "Hello"), attached="Night Deli")
    d = c.to_dict()
    assert d["kind"] == "chat" and d["reference"] == DEFAULT_REFERENCE and d["version"] == 2
    assert d["attached"] == {"kind": "tale", "name": "Night Deli", "scene": None}
    back = Chat.from_dict(d)
    assert back.to_dict() == d
    assert Chat().system_prompt == DEFAULT_SYSTEM_PROMPT and Chat().reference["instructions"] is False


def test_version_1_chat_attached_to_a_tale_by_name_still_reads():
    d = make_chat(("user", "Hi")).to_dict()
    old = {**d, "version": 1, "attached": "Night Deli",
           "reference": {"instructions": False, "plot_essentials": True, "summary": True,
                         "world_info": True, "transcript": True}}
    c = Chat.from_dict(old)
    assert c.attached == Attachment("tale", "Night Deli") and c.tale_name == "Night Deli" and c.chronicle_name is None
    assert c.reference == DEFAULT_REFERENCE  # the new parts get their defaults
    assert c.to_dict()["version"] == 2 and c.to_dict()["attached"]["kind"] == "tale"


def test_chronicle_attachment_and_reference_checks():
    c = Chat(attached={"kind": "chronicle", "name": "Saga", "scene": None})
    assert c.chronicle_name == "Saga" and c.tale_name is None
    assert Chat.from_dict(c.to_dict()).attached == Attachment("chronicle", "Saga", None)
    with pytest.raises(ModelError, match="attached.kind"):
        Chat(attached={"kind": "song", "name": "x"})
    with pytest.raises(ModelError, match="transcript_scope"):
        normalize_reference({"transcript_scope": "all"})
    assert normalize_reference({"transcript_scope": "chain"})["transcript_scope"] == "chain"


def test_chat_file_validation():
    d = make_chat().to_dict()
    with pytest.raises(ModelError, match="not a chat"):
        Chat.from_dict({**d, "kind": "tale"})
    with pytest.raises(ModelError, match="unknown reference"):
        Chat.from_dict({**d, "reference": {"secrets": True}})
    with pytest.raises(ModelError, match="true or false"):
        normalize_reference({"memory": "yes"})
    assert normalize_reference({"summary": False})["summary"] is False


def test_titles_and_ids():
    assert title_from_message("  How should   Tessa react?\nmore") == "How should Tessa react?"
    long = title_from_message("word " * 30)
    assert long.endswith("…") and len(long) <= 49
    assert title_from_message("") == "New chat"
    assert new_chat_id().startswith("chat-")


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #


def test_plain_chat_without_reference():
    c = make_chat(("user", "Give me three names for a deli."))
    r = build(c)
    assert r.messages == [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Give me three names for a deli."},
    ]
    assert not r.spans_for("authors_note") and not r.spans_for("continue_nudge")


def test_reference_section_order_and_labels():
    tale = story(
        instructions="Second person.", plot_essentials="PE text", summary="MEM text",
        authors_note=AuthorsNote(text="AN text", depth=1, enabled=True),
        world_info=[
            WorldInfoEntry(id="w1", title="Tessa", keys=["zzz-never-mentioned"], content="Runs the deli."),
            WorldInfoEntry(id="w2", title="Off", keys=[], content="Disabled entry.", enabled=False),
        ],
    )
    c = make_chat(("user", "What does Tessa want?"))
    r = build(c, tale)
    sys = r.messages[0]["content"]
    assert sys.startswith("SYS\n\n## REFERENCE: THE STORY \"Night Deli\"")
    assert "### PLOT ESSENTIALS\nPE text\n\n### STORY SUMMARY (earlier events)\nMEM text\n\n### WORLD INFO\nTessa\nRuns the deli." in sys
    assert sys.endswith("### THE STORY SO FAR\nPlayer: > You open the deli.\n\nNarrator: Tessa looks up.")
    assert "Second person." not in sys  # instructions are off by default
    assert "Disabled entry." not in sys  # disabled WI stays out
    assert "AN text" not in str(r.messages)  # never an Author's Note in chats
    assert r.spans_for("reference:world_info:w1")  # all entries, no keyword needed
    assert r.spans_for("transcript:s101") and r.messages[1] == {"role": "user", "content": "What does Tessa want?"}
    consistent(r)


def test_reference_parts_can_be_switched():
    tale = story(instructions="Second person.", plot_essentials="PE", summary="MEM")
    c = make_chat(("user", "Q"), reference={"instructions": True, "summary": False, "transcript": False})
    sys = build(c, tale).messages[0]["content"]
    assert "### THE STORYTELLER'S INSTRUCTIONS\nSecond person." in sys
    assert "MEM" not in sys and "STORY SO FAR" not in sys and "PE" in sys


def test_story_reasoning_and_empty_turns_are_not_in_the_transcript():
    tale = story()
    tale.tree.append("assistant", "", origin="generation", reasoning="secret thoughts")
    tale.tree.edit(tale.tree.path()[1].id, "Tessa looks up.", reasoning="more secret thoughts")
    sys = build(make_chat(("user", "Q")), tale).messages[0]["content"]
    assert "secret" not in sys and sys.count("Narrator:") == 1


def test_chat_turns_keep_roles_and_merge():
    c = make_chat(("user", "A"), ("user", "B"), ("assistant", "C"))
    r = build(c, pending_input="D")
    assert [m["role"] for m in r.messages] == ["system", "user", "assistant", "user"]
    assert r.messages[1]["content"] == "A\n\nB"


def test_budget_drops_transcript_first_then_chat_turns():
    tale = story()
    for i in range(30):
        tale.tree.append("user" if i % 2 == 0 else "assistant", f"story turn {i} " + "x" * 200, origin="input" if i % 2 == 0 else "generation")
    c = make_chat(*[("user" if i % 2 == 0 else "assistant", f"chat {i} " + "y" * 200) for i in range(6)], ("user", "latest"))
    r = build(c, tale, budget=Budget(2000, 500, 0))
    assert r.token_estimate <= 1500
    assert all(d.startswith("transcript:") for d in r.dropped_turns) and r.dropped_turns
    sys = r.messages[0]["content"]
    assert f"[… {len(r.dropped_turns)} earlier story turns omitted …]" in sys
    assert "story turn 29" in sys and "chat 0" in str(r.messages)  # newest story kept, chat untouched

    tight = build(c, tale, budget=Budget(500, 200, 0))
    kinds = {d.split(":")[0] for d in tight.dropped_turns}
    assert kinds == {"transcript", "turn"} and tight.token_estimate <= 300
    assert tight.messages[-1] == {"role": "user", "content": "latest"}  # never dropped
    consistent(tight)


def test_budget_error_when_the_fixed_parts_do_not_fit():
    tale = story(summary="M" * 10_000)
    with pytest.raises(BudgetError, match="reference material"):
        build(make_chat(("user", "Q")), tale, budget=Budget(1000, 100, 0))


def test_chat_text_mode_and_resume():
    preset = PresetStore(SEED_DIR).get("deepseek-v4")
    c = make_chat(("user", "Q"), ("assistant", "Half an ans"), system="SYS")
    r = build(c, preset=preset, connection_mode="text", continue_last=True)
    assert r.prompt == "<｜begin▁of▁sentence｜>SYS<｜User｜>Q<｜Assistant｜></think>Half an ans"


def test_chat_text_mode_glm_effort_header():
    glm = PresetStore(SEED_DIR).get("glm-5.3")
    c = make_chat(("user", "Q"), system="SYS")
    r = build(c, preset=glm, connection_mode="text", settings=ChatPromptSettings(thinking=True, effort="low"))
    assert r.prompt == "[gMASK]<sop><|system|>Reasoning Effort: Low<|system|>SYS<|user|>Q<|assistant|><think>"
    off = build(c, preset=glm, connection_mode="text", settings=ChatPromptSettings(thinking=False, effort="low"))
    assert off.prompt.startswith("[gMASK]<sop><|system|>Reasoning Effort: Max<|system|>")
    consistent(r)


def test_chat_guided_retry_and_thinking_trigger():
    gemma = PresetStore(SEED_DIR).get("gemma-4")
    c = make_chat(("user", "Q"))
    rev = render_revision(DEFAULT_TEMPLATE, "draft", "too vague")
    r = build(c, preset=gemma, connection_mode="text", settings=ChatPromptSettings(thinking=True), revision=rev)
    assert r.prompt.startswith("<bos><|turn>system\n<|think|>\nSYS<turn|>\n")
    assert "too vague" in r.prompt and r.prompt.endswith("<|turn>model\n")


def test_unreadable_attached_tale_is_a_warning():
    c = make_chat(("user", "Q"), attached="Gone")
    r = build(c, None)
    assert any("'Gone'" in w for w in r.warnings)


def test_invalid_combinations():
    c = make_chat(("user", "Q"), ("assistant", "A"))
    with pytest.raises(PromptError):
        build(c, continue_last=True, continue_reasoning=True)  # chat mode
    with pytest.raises(PromptError):
        build(c, connection_mode="banana")
