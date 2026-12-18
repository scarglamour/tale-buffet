"""Section 18: the context hook's text, and mapping a script's changes back."""

import pytest

from tale_buffet.tale import Tale
from tale_buffet.model import AuthorsNote, Context, WorldInfoEntry
from tale_buffet.prompt import assemble_prompt, build_prompt, finish_prompt
from tale_buffet.script_context import apply_script_text, script_view

PRESET_TEXT = {"id": "t", "text_mode": {"bos": "<s>", "system_open": "[S]", "system_close": "[/S]",
                                         "user_open": "[U]", "user_close": "[/U]", "assistant_open": "[A]",
                                         "assistant_close": "[/A]", "generation_prefix_no_thinking": "[A]"}}


def story(an=True):
    a = Tale(title="Deli", context=Context(
        instructions="Write in second person.",
        plot_essentials="Tessa runs a deli.",
        authors_note=AuthorsNote(text="Keep it cosy.", depth=1, enabled=an),
        world_info=[WorldInfoEntry(id="w1", title="Marco", keys=["Marco"], content="Marco bakes the bread.")],
    ))
    t = a.tree
    t.append("user", "You open the deli.", origin="input")
    t.append("assistant", "Marco waves from the counter.", origin="generation")
    t.append("user", "You ask Marco about the van.", origin="input")
    t.append("assistant", "\"The bridge is closed,\" he says.", origin="generation")
    return a


def assembled(a=None, **kw):
    a = a or story()
    return assemble_prompt(a, a.tree.path(), None, "chat", None, **kw)


def contents(result):
    return [(m["role"], m["content"]) for m in result.messages]


# --------------------------------------------------------------------------- #
# The text a script sees
# --------------------------------------------------------------------------- #


def test_the_view_has_ai_dungeons_layout():
    view = script_view(assembled(pending_input="You thank him."))
    assert view.text == (
        "## INSTRUCTIONS\nWrite in second person.\n\n## PLOT ESSENTIALS\nTessa runs a deli.\n\n"
        "World Lore:\nMarco bakes the bread.\n\n"
        "Recent Story:\nYou open the deli.\n\nMarco waves from the counter.\n\nYou ask Marco about the van.\n\n"
        "\"The bridge is closed,\" he says.\n\n[Author's note: Keep it cosy.]\n\nYou thank him."
    )


def test_the_generation_point_is_not_in_the_view():
    view = script_view(assembled())  # an empty Send: the continue nudge follows later
    # The Author's Note before that nudge (its anchor, 2026-11-27) is in the view.
    assert "Continue the story" not in view.text
    assert view.text.endswith("he says.\n\n[Author's note: Keep it cosy.]")
    # A script edit keeps the nudge after the Author's Note at the end.
    a = assembled()
    new, _ = apply_script_text(a, view, view.text.replace("he says.", "he says, frowning."))
    assert new.nudge_block is not None and new.blocks[-1].source == "authors_note"


def test_unchanged_text_changes_nothing():
    a = assembled(pending_input="You thank him.")
    view = script_view(a)
    same, notes = apply_script_text(a, view, view.text)
    assert same is a and notes == []
    assert contents(finish_prompt(same)) == contents(build_prompt(story(), story().tree.path(), pending_input="You thank him."))


# --------------------------------------------------------------------------- #
# Mapping changes back
# --------------------------------------------------------------------------- #


def test_whitespace_changes_alone_keep_the_structure():
    a = assembled(pending_input="You thank him.")
    view = script_view(a)
    squeezed = view.text.replace("\n\n", "\n").replace("Marco waves", " Marco  waves")
    b, notes = apply_script_text(a, view, squeezed)
    assert [blk.source for blk in b.blocks] == [blk.source for blk in a.blocks]
    assert b.system_parts is a.system_parts and notes == []


def test_auto_cards_style_edit_moves_the_note_and_trims_the_story():
    """Auto-Cards removes text and moves the Author's Note above "Recent Story:"."""
    a = assembled(pending_input="You thank him.")
    view = script_view(a)
    head, story_part = view.text.split("Recent Story:\n")
    new = (head + "[Author's note: Keep it cosy.]\n\nRecent Story:\n"
           + "Marco waves from the counter.\n\nYou ask Marco about the van.\n\n\"The bridge is closed,\" he says.\n\nYou thank him.")
    b, notes = apply_script_text(a, view, new)
    result = finish_prompt(b)
    system = result.messages[0]["content"]
    assert system.endswith("[Author's note: Keep it cosy.]") and "Recent Story" not in system
    assert [m["role"] for m in result.messages] == ["system", "assistant", "user", "assistant", "user"]
    assert result.messages[1]["content"] == "Marco waves from the counter."  # the first turn was left out
    assert result.messages[-1]["content"] == "You thank him."
    assert any("left out 1 turn" in n for n in notes) and any("Author's Note" in n for n in notes)
    assert any(s.source == "script:context" for s in result.source_map)


def test_toolbox_style_rebuild_with_its_own_markers():
    """Toolbox writes its own instructions and markers and puts the story last."""
    a = assembled(pending_input="You thank him.")
    view = script_view(a)
    new = ("[story begins here]\n[background information begins here]\nMarco bakes the bread.\n"
           "[core instructions begin here]\n# Echo Ban\n## Never repeat yourself.\n\n"
           "[recent story begins here]\nYou open the deli.\n Marco waves from the counter.\n"
           "You ask Marco about the van.\n\"The bridge is closed,\" he says.\n\nYou thank him.\n"
           "[Editor's note: end every reply with a question.]")
    b, notes = apply_script_text(a, view, new)
    result = finish_prompt(b)
    assert result.messages[0]["role"] == "system"
    assert result.messages[0]["content"].startswith("[story begins here]")
    assert result.messages[0]["content"].endswith("[recent story begins here]")
    roles = [m["role"] for m in result.messages]
    assert roles == ["system", "user", "assistant", "user", "assistant", "user"]
    # The Author's Note was left out by the script; the trailing editor's note joins the last user turn.
    assert result.messages[-1]["content"] == "You thank him.\n\n[Editor's note: end every reply with a question.]"
    assert any("system message" in n for n in notes) and any("added 1 text block" in n for n in notes)


def test_an_edited_turn_keeps_its_role():
    a = assembled()
    view = script_view(a)
    new = view.text.replace("Marco waves from the counter.", "Marco, flour on his apron, waves.")
    b, notes = apply_script_text(a, view, new)
    result = finish_prompt(b)
    assert result.messages[2] == {"role": "assistant", "content": "Marco, flour on his apron, waves."}
    assert any(s.source.startswith("script:edit:turn:") for s in result.source_map)
    assert any("changed 1 turn" in n for n in notes)


def test_text_inserted_between_turns_becomes_a_user_side_block():
    a = assembled(an=False) if False else assembled(story(an=False))
    view = script_view(a)
    new = view.text.replace("You ask Marco", "[Scene: the lights flicker.]\n\nYou ask Marco")
    b, _ = apply_script_text(a, view, new)
    msgs = contents(finish_prompt(b))
    assert ("user", "[Scene: the lights flicker.]\n\nYou ask Marco about the van.") in msgs  # merged with the turn


def test_a_replaced_prompt_is_one_user_message():
    a = assembled()
    view = script_view(a)
    b, notes = apply_script_text(a, view, "List three names for a bakery.")
    result = finish_prompt(b)
    assert contents(result) == [("user", "List three names for a bakery.")]
    assert "whole prompt" in notes[0]


def test_removing_the_latest_input_is_noted_and_gets_a_nudge():
    a = assembled(story(an=False), pending_input="You thank him.")
    view = script_view(a)
    b, notes = apply_script_text(a, view, view.text.replace("\n\nYou thank him.", ""))
    msgs = contents(finish_prompt(b))
    assert msgs[-1] == ("user", "[Continue the story from where it stopped.]")
    assert any("latest player turn" in n for n in notes)


def test_the_guided_retry_request_survives_any_change():
    a = assembled(revision=[("Rewrite it.", "guided_retry")])
    view = script_view(a)
    assert "Rewrite it." not in view.text
    b, _ = apply_script_text(a, view, "Something else entirely.")
    assert contents(finish_prompt(b))[-1] == ("user", "Something else entirely.\n\nRewrite it.")


def test_mapping_works_in_text_mode():
    a = assemble_prompt(story(), story().tree.path(), PRESET_TEXT, "text", None, pending_input="You thank him.")
    view = script_view(a)
    b, _ = apply_script_text(a, view, view.text.replace("Marco waves", "Marco, grinning, waves"))
    prompt = finish_prompt(b).prompt
    assert "[A]Marco, grinning, waves from the counter.[/A]" in prompt and prompt.endswith("[A]")


def test_short_turns_are_found_from_the_end():
    a = Tale(context=Context(instructions="Answer Yes. or No."))
    for role, text in (("user", "Yes."), ("assistant", "Yes."), ("user", "Yes.")):
        a.tree.append(role, text, origin="input" if role == "user" else "generation")
    asm = assemble_prompt(a, a.tree.path(), None, "chat", None)
    view = script_view(asm)
    b, notes = apply_script_text(asm, view, view.text.replace("## INSTRUCTIONS", "## RULES"))
    assert [blk.source for blk in b.blocks] == [blk.source for blk in asm.blocks] and "system message" in notes[0]


def test_a_note_before_the_first_turn_stays_in_place():
    a = story()
    a.context.authors_note.depth = 9  # clamped: just before the first player turn
    asm = assemble_prompt(a, a.tree.path(), None, "chat", None)
    view = script_view(asm)
    assert "Recent Story:\n[Author's note: Keep it cosy.]\n\nYou open the deli." in view.text
    b, notes = apply_script_text(asm, view, view.text.replace("## INSTRUCTIONS", "## RULES"))
    assert [blk.source for blk in b.blocks] == [blk.source for blk in asm.blocks]
    assert notes == ["the context script changed the system message"]
