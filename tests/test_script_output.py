"""Section 18 (2026-12-18): the gaps a script's removed text leaves, and the mark."""

from tale_buffet.model import NodeMeta, ModelError
from tale_buffet.script_output import longest_blank_run, merge_marks, output_mark, tidy_gaps

import pytest

REPLY = "The door creaks.\n\nYou step inside.\n\nDust hangs in the air."


def test_a_removed_first_line_leaves_no_leading_empty_line():
    out = tidy_gaps(REPLY, "\n\nYou step inside.\n\nDust hangs in the air.")
    assert out == "You step inside.\n\nDust hangs in the air."


def test_a_removed_last_line_leaves_no_trailing_empty_line():
    assert tidy_gaps(REPLY, "The door creaks.\n\nYou step inside.\n\n") == "The door creaks.\n\nYou step inside."


def test_a_removed_middle_paragraph_leaves_one_empty_line():
    out = tidy_gaps(REPLY, "The door creaks.\n\n\n\nDust hangs in the air.")
    assert out == "The door creaks.\n\nDust hangs in the air."


def test_a_reply_with_single_line_breaks_gets_no_empty_line():
    reply = "The door creaks.\nYou step inside.\nDust hangs in the air."
    assert tidy_gaps(reply, "The door creaks.\n\nDust hangs in the air.") == "The door creaks.\nDust hangs in the air."
    assert longest_blank_run(reply) == 0


def test_whitespace_only_lines_count_as_empty():
    out = tidy_gaps(REPLY, "  \nThe door creaks.\n\n \t\n\nDust hangs in the air.")
    assert out == "The door creaks.\n\nDust hangs in the air."


def test_the_models_own_edges_stay():
    reply = "\nThe door creaks.\n\nYou step inside.\n"
    assert tidy_gaps(reply, "\nThe door creaks.\n\n\n") == "\nThe door creaks.\n"


def test_text_only_added_to_is_left_as_the_script_returned_it():
    added = REPLY + "\n\n\n\n[note]\n\n"
    assert tidy_gaps(REPLY, added) == added


def test_unchanged_text_is_untouched():
    odd = "\n\nThe door creaks.\n\n\n\nEnd.\n\n"
    assert tidy_gaps(odd, odd) == odd


def test_nothing_left_is_empty():
    assert tidy_gaps(REPLY, "\n\n  \n") == ""


def test_the_mark_counts_removed_and_added():
    final = tidy_gaps(REPLY, "The door creaks.\n\n\n\nDust hangs in the air.")
    assert output_mark(REPLY, final) == {"removed": len("You step inside.\n\n"), "added": 0}
    assert output_mark(REPLY, REPLY + " [ok]") == {"removed": 0, "added": 5}
    assert output_mark(REPLY, REPLY.replace("creaks", "!")) == {"removed": 6, "added": 1}
    assert output_mark(REPLY, REPLY) is None


def test_merge_marks():
    assert merge_marks(None, {"removed": 1, "added": 0}) == {"removed": 1, "added": 0}
    assert merge_marks({"removed": 1, "added": 2}, None) == {"removed": 1, "added": 2}
    assert merge_marks({"removed": 1, "added": 2}, {"removed": 3, "added": 4}) == {"removed": 4, "added": 6}


def test_the_mark_round_trips_in_turn_meta():
    meta = NodeMeta.from_dict({"created": "x", "origin": "generation", "script_output": {"removed": 3, "added": 0}})
    assert meta.script_output == {"removed": 3, "added": 0}
    assert meta.to_dict()["script_output"] == {"removed": 3, "added": 0}
    assert "script_output" not in NodeMeta.from_dict({"created": "x", "origin": "generation"}).to_dict()
    with pytest.raises(ModelError):
        NodeMeta.from_dict({"created": "x", "origin": "generation", "script_output": {"removed": -1}})
