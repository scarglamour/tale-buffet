"""textdelta: line deltas and version lists with keyframes. Not wired to
anything yet (kept from docs/plans/2026-11-21-direction-document.md for the
Chronicles world state, docs/plans/2026-11-22-per-turn-direction.md)."""

import pytest

from tale_buffet import textdelta
from tale_buffet.model import ModelError

CASES = [
    ("", ""),
    ("", "one\ntwo\n"),
    ("one\ntwo\n", ""),
    ("same\ntext\n", "same\ntext\n"),
    ("a\nb\n", "a\nb\nc\nd\n"),  # append only
    ("a\nb\n", "z\na\nb\n"),  # prepend
    ("a\nb\nc\nd\ne\n", "a\nB\nc\nx\ny\ne\n"),  # middle edits
    ("a\nlast", "a\nlast but changed"),  # last line without a newline
    ("a\nb", "a\nb\n"),
    ("a\r\nb\r\nc\r\n", "a\r\nB\r\nc\r\nd"),  # CRLF lines
]


@pytest.mark.parametrize("base,new", CASES)
def test_delta_round_trip(base, new):
    ops = textdelta.make(base, new)
    assert textdelta.apply(base, ops) == new


def test_append_is_one_insert_after_a_keep():
    assert textdelta.make("a\nb\n", "a\nb\nsummary\n") == [["=", 2], ["+", ["summary\n"]]]


@pytest.mark.parametrize("ops", [[["=", 3]], [["=", 1]], [["-", 5]], [["?", 1]], [["=", -1]], "x", [["+", [1]]]])
def test_apply_on_the_wrong_base_raises(ops):
    with pytest.raises(ValueError):
        textdelta.apply("a\nb\n", ops)


def test_versions_keyframes_at_1_20_40():
    versions = {i: "".join(f"line {j}\n" for j in range(i)) + f"v{i}" for i in range(1, 46)}
    raw = textdelta.encode_versions(versions)
    assert [v["id"] for v in raw if "text" in v] == [1, 20, 40]
    assert all(v["base"] == v["id"] - 1 for v in raw if "ops" in v)
    assert textdelta.decode_versions(raw) == versions


def test_a_broken_delta_names_the_version():
    raw = textdelta.encode_versions({1: "a\n", 2: "a\nb\n", 3: "a\nb\nc\n"})
    raw[2]["ops"] = [["=", 9]]
    with pytest.raises(ModelError, match="version 3"):
        textdelta.decode_versions(raw)
    with pytest.raises(ModelError, match="version 2"):
        textdelta.decode_versions([{"id": 2, "base": 1, "ops": []}])
