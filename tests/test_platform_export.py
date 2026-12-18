"""Export to other platforms: KoboldAI Lite saves and AI Dungeon story cards
(SPEC §15, docs/plans/2026-12-04-exports.md).

`tests/fixtures/lite_reference.json` is a trimmed real Lite save (an AI
Dungeon adventure continued in Lite's instruct mode): the shape to follow.
"""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tale_buffet.export import (
    LITE_EXPORT_HEAD, LiteExportOptions, cards_at, to_aid_story_cards, to_kobold_lite,
)
from tale_buffet.importers import AID_LITE, LITE, import_save
from tale_buffet.model import AuthorsNote, Context, Script, Scripts, ScriptSnapshot, WorldInfoEntry
from tale_buffet.pov import Pov
from tale_buffet.server import create_app
from tale_buffet.story_summary import summary_meta
from tale_buffet.tale import Tale

from test_session import make_session

FIXTURE = Path(__file__).parent / "fixtures" / "lite_reference.json"
POV_LINE = '[Point of view: second person. "You" is Sam, in the player\'s turns and in the narration.]'


def reference():
    if not FIXTURE.exists():  # trimmed from the user's own save: not in the public repo
        pytest.skip("lite_reference.json is a local fixture")
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def tale():
    """A tale with everything an export has to leave out or carry over."""
    a = Tale(title="Deli nights", context=Context(
        instructions="Narrate in second person.", plot_essentials="Tessa runs the deli.",
        summary="You came to town.", authors_note=AuthorsNote(text="Keep it light.", depth=2),
        notes="my private note", pov=Pov(mode="second", name="Sam"),
        world_info=[
            WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa", "owner"], content="Tessa owns the deli.",
                           type="character", notes="Met in scene 1."),
            WorldInfoEntry(id="w2", title="Town", keys=["town"], content="A small town.", always_on=True),
            WorldInfoEntry(id="w3", title="Off", keys=["deli"], content="disabled", enabled=False),
            WorldInfoEntry(id="w4", title="Sam", keys=["Sam"], content="Sam is new in town.", type="character"),
        ]),
        scripts=Scripts(items=[Script(id="s1", name="Counter")]))
    t = a.tree
    t.append("assistant", "The bell over the door rings.", origin="generation")
    t.append("assistant", "Tessa looks up.", origin="generation", reasoning="Set the scene.")
    t.append("user", "You wave.", origin="input")
    first = t.append("assistant", "She waves back.", origin="generation", reasoning="Friendly.",
                     direction="Make her warm.")
    t.add_sibling(first.id, "She frowns.", origin="retry", move_cursor=False)
    t.append("user", "", origin="input")  # an empty turn
    t.append("user", "Ask about the letter.", origin="input")
    last = t.append("assistant", "She hides the letter.", origin="guided_retry",
                    guided_retry_critique="Too much.", guided_retry_notes="Tessa hides things.")
    # A summary on the path, changing a card in the summary layer.
    last.meta.summary = summary_meta(
        "Sam arrived and met Tessa.", t.path()[0].id,
        [{"kind": "changed", "card_id": "w1", "before": {"title": "Tessa", "keys": ["Tessa", "owner"],
                                                        "content": "Tessa owns the deli."},
          "title": "Tessa", "keys": ["Tessa", "owner"], "content": "Tessa owns the deli and hides a letter."}],
        "2026-12-04T10:00:00")
    # A script card and script data at the cursor.
    last.script = ScriptSnapshot(states={"s1": {"n": 1}},
                                 cards={"sc1": WorldInfoEntry(id="sc1", title="Counter", keys=["count"],
                                                              content="1", type="data")})
    t.create_branch("Side", at=t.path()[1].id)
    t.switch_branch(t.branches[0]["id"])  # back to Main, at its end
    return a


def lite(a=None, **kw):
    return to_kobold_lite(a or tale(), LiteExportOptions(**kw))


# --------------------------------------------------------------------------- #
# KoboldAI Lite: structure
# --------------------------------------------------------------------------- #


def test_lite_save_has_the_reference_top_level_keys_and_types():
    ref = reference()
    data, _ = lite()
    assert set(data) == set(ref) - {"savedsettings"}
    for key, value in data.items():
        assert type(value) is type(ref[key]), key
    for card in data["worldinfo"]:
        assert set(card) == set(ref["worldinfo"][0])
        for k, v in card.items():
            assert type(v) is type(ref["worldinfo"][0][k]), k
    # Lite's own fields, as in the real save.
    for key in ("anotetemplate", "anotestr", "wisearchdepth", "wiinsertlocation", "newlineaftermemory",
                "documentdb_provider", "documentdb_numresults", "altbranches", "wifolders_d"):
        assert data[key] == ref[key], key


def test_lite_actions_follow_the_reference_marker_pattern():
    ref = reference()
    data, _ = lite()
    player = re.compile(r"^\n\{\{\[INPUT\]\}\}\n.*\n\{\{\[OUTPUT\]\}\}\n$", re.DOTALL)
    assert any(player.match(a) for a in ref["actions"])  # the pattern is the real one
    assert data["prompt"] == "The bell over the door rings.\n\nTessa looks up."
    assert data["actions"] == [
        "\n{{[INPUT]}}\nYou wave.\n{{[OUTPUT]}}\n",
        "She waves back.",
        "\n{{[INPUT]}}\nAsk about the letter.\n{{[OUTPUT]}}\n",
        "She hides the letter.",
    ]
    assert data["actions_metadata"] == {str(i): {"Selected Text": "", "Alternative Text": []} for i in range(4)}
    text = json.dumps(data)
    assert "Friendly" not in text and "<think>" not in text and "Make her warm" not in text
    assert "Too much" not in text and "She frowns" not in text


def test_a_story_that_opens_with_a_player_turn_has_an_empty_prompt():
    a = Tale(title="x")
    a.tree.append("user", "Hello.", origin="input")
    a.tree.append("assistant", "Hi.", origin="generation")
    a.tree.append("assistant", "And more.", origin="generate_more")
    data, _ = lite(a)
    assert data["prompt"] == ""
    assert data["actions"] == ["\n{{[INPUT]}}\nHello.\n{{[OUTPUT]}}\n", "Hi.", "\n\nAnd more."]


def _keys_of(value, out):
    if isinstance(value, dict):
        for k, v in value.items():
            out.append(k)
            _keys_of(v, out)
    elif isinstance(value, list):
        for v in value:
            _keys_of(v, out)
    return out


def test_nothing_key_related_anywhere():
    for instructions in ("omit", "system"):
        data, _ = lite(instructions=instructions)
        keys = _keys_of(data, [])
        assert not [k for k in keys if re.search(r"api|secret|token|password|endpoint|url|connection", k, re.I)]


def test_instructions_as_lite_system_prompt_write_exactly_one_setting():
    data, warnings = lite(instructions="system")
    assert data["savedsettings"] == {"instruct_sysprompt": "Narrate in second person.\n\n" + POV_LINE}
    assert any("system prompt" in w for w in warnings)
    data, warnings = lite()
    assert "savedsettings" not in data
    assert "Narrate" not in json.dumps(data) and "Point of view" not in json.dumps(data)
    assert any("AI Instructions left out" in w for w in warnings)
    assert any("point of view" in w for w in warnings)


def test_the_session_passes_its_own_pov_line():
    data, _ = lite(instructions="system", pov_line="[My POV line.]")
    assert data["savedsettings"]["instruct_sysprompt"].endswith("[My POV line.]")


def test_memory_author_s_note_cards_and_notes():
    data, _ = lite()
    assert data["memory"] == "Tessa runs the deli.\n\nYou came to town.\n\nSam arrived and met Tessa."
    assert data["authorsnote"] == "Keep it light."
    cards = {c["comment"].split("\n")[0]: c for c in data["worldinfo"]}
    assert set(cards) == {"[character] Tessa", "Town", "[character] Sam"}  # no disabled, no script card
    tessa = cards["[character] Tessa"]
    assert tessa["key"] == "Tessa, owner" and tessa["comment"] == "[character] Tessa\nMet in scene 1."
    assert tessa["content"] == "Tessa owns the deli and hides a letter."  # the summary layer at the cursor
    assert cards["Town"]["constant"] is True and tessa["constant"] is False
    assert all(c["widisabled"] is False for c in data["worldinfo"])
    assert data["personal_notes"].startswith(f"{LITE_EXPORT_HEAD}\nDeli nights\n\nmy private note\n\nNot exported:")


def test_a_switched_off_author_s_note_is_left_out():
    a = tale()
    a.context.authors_note.enabled = False
    data, warnings = lite(a)
    assert data["authorsnote"] == "" and any("switched off" in w for w in warnings)


def test_lite_warnings_list_what_is_left_out():
    _, warnings = lite()
    text = "\n".join(warnings)
    for part in ("not on the current path", "1 other named branch", "Directions on 1 reply",
                 "Reasoning of 2 replies", "Guided Retry notes on 1 reply", "1 empty turn", "Scripts",
                 "1 script card", "1 disabled card skipped: Off", "AI Instructions left out",
                 "point of view", "Author's Note depth"):
        assert part in text, part


def test_lite_export_does_not_change_the_tale():
    a = tale()
    before = json.dumps(a.to_dict(), sort_keys=True)
    lite(a, instructions="system")
    assert json.dumps(a.to_dict(), sort_keys=True) == before


# --------------------------------------------------------------------------- #
# KoboldAI Lite: round trip through the importer
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("instructions", ["omit", "system"])
def test_lite_round_trip(instructions):
    a = tale()
    data, _ = lite(a, instructions=instructions)
    r = import_save(json.loads(json.dumps(data)), "whatever.json")
    back = r.tale
    assert r.kind == LITE and back.title == "Deli nights"
    # The two opening model turns come back as one (Lite has one prompt), roles kept.
    expected = [("assistant", "The bell over the door rings.\n\nTessa looks up."), ("user", "You wave."),
                ("assistant", "She waves back."), ("user", "Ask about the letter."),
                ("assistant", "She hides the letter.")]
    assert [(n.role, n.content) for n in back.tree.path()] == expected
    assert all(n.reasoning is None for n in back.tree.path())
    cx = back.context
    assert cx.summary == "Tessa runs the deli.\n\nYou came to town.\n\nSam arrived and met Tessa."
    assert cx.instructions == ("Narrate in second person.\n\n" + POV_LINE if instructions == "system" else "")
    assert (cx.authors_note.text, cx.authors_note.enabled) == ("Keep it light.", True)
    got = [(c.title, c.keys, c.content, c.notes, c.type, c.always_on, c.enabled) for c in cx.world_info]
    assert got == [
        ("Tessa", ["Tessa", "owner"], "Tessa owns the deli and hides a letter.", "Met in scene 1.", "character",
         False, True),
        ("Town", ["town"], "A small town.", "", "", True, True),
        ("Sam", ["Sam"], "Sam is new in town.", "", "character", False, True),
    ]
    assert not [w for w in r.warnings if "player turns" in w]


def test_the_reference_save_still_imports_with_reasoning_split_off():
    r = import_save(reference(), "ref.json")
    assert r.kind == AID_LITE and r.tale.title.startswith("A Place at the Table")
    path = r.tale.tree.path()
    assert [n.role for n in path] == ["user", "assistant", "user", "assistant", "user", "assistant"]
    for n in path:
        assert "<think>" not in n.content and "</think>" not in n.content
        assert "{{[" not in n.content
    replies = [n for n in path if n.role == "assistant"]
    assert all(n.reasoning for n in replies)
    assert replies[0].content.startswith("Ellie stands before you")
    assert path[0].content.endswith("What do you think?\"")
    assert r.tale.context.instructions.startswith("## AI ROLE")  # Lite's system prompt
    assert [c.type for c in r.tale.context.world_info] == ["character", "character"]


def test_think_blocks_in_plain_lite_actions():
    r = import_save({"prompt": "Once.", "actions": ["<think>plan</think> The end.", " <think>unclosed"]}, "t.json")
    assert [(n.role, n.content, n.reasoning) for n in r.tale.tree.path()] == [
        ("user", "Once.", None), ("assistant", "The end.", "plan"), ("assistant", "", "unclosed")]


# --------------------------------------------------------------------------- #
# AI Dungeon story cards
# --------------------------------------------------------------------------- #


def card_list(a):
    from tale_buffet.script_state import snapshot_at
    from tale_buffet.story_summary import context_at

    return cards_at(context_at(a.context, a.tree.path()).world_info, snapshot_at(a.tree))


def test_story_cards_shape():
    cards, warnings = to_aid_story_cards(card_list(tale()))
    assert cards == [
        {"keys": "Tessa,owner", "value": "Tessa owns the deli and hides a letter.", "type": "character",
         "title": "Tessa", "description": "Met in scene 1."},
        {"keys": "town", "value": "A small town.", "type": "custom", "title": "Town"},
        {"keys": "Sam", "value": "Sam is new in town.", "type": "character", "title": "Sam"},
    ]
    text = "\n".join(warnings)
    assert "1 disabled card skipped" in text and "1 script card left out" in text
    assert "1 pinned card (Town)" in text and "Pin them again" in text
    assert "Key matching differs" in text and "(Sam)" in text  # a short key


def test_script_cards_only_when_ticked():
    cards, warnings = to_aid_story_cards(card_list(tale()), include_script_cards=True)
    assert cards[-1] == {"keys": "count", "value": "1", "type": "data", "title": "Counter"}
    assert not any("script card" in w for w in warnings)


def test_duplicate_keys_and_type_are_reported_and_exported():
    a = [(WorldInfoEntry(title="A", keys=["x", "y"], content="1"), False),
         (WorldInfoEntry(title="B", keys=["x", "y"], content="2"), False),
         (WorldInfoEntry(title="C", keys=["x", "y"], content="3", type="place"), False)]
    cards, warnings = to_aid_story_cards(a)
    assert len(cards) == 3
    dupes = [w for w in warnings if "keeps only the first" in w]
    assert len(dupes) == 1 and "A, B (keys “x,y”, custom)" in dupes[0] and "C" not in dupes[0]


def test_chronicle_scene_cards_at_its_cursor(tmp_path):
    from test_chronicle_session import started

    s, _ = started(tmp_path)
    scene = s.chronicle.current
    scene.context.world_info = [
        WorldInfoEntry(id="c1", title="Harbor", keys=["harbor"], content="Old harbor."),
        WorldInfoEntry(id="c2", title="Gone", keys=["gone"], content="x", enabled=False),
    ]
    t = scene.tree
    t.append("user", "Go.", origin="input")
    last = t.append("assistant", "Gone.", origin="generation")
    last.meta.summary = summary_meta(
        "They went.", t.path()[0].id,
        [{"kind": "changed", "card_id": "c1", "before": {"title": "Harbor", "keys": ["harbor"],
                                                         "content": "Old harbor."},
          "title": "Harbor", "keys": ["harbor", "docks"], "content": "The harbor burned."}],
        "2026-12-04T10:00:00")
    r = s.export_chronicle_story_cards()
    assert r["data"] == [{"keys": "harbor,docks", "value": "The harbor burned.", "type": "custom",
                          "title": "Harbor"}]
    assert r["filename"] == f"Deli nights - {scene.title} story cards.json"
    assert any("1 disabled card skipped" in w for w in r["warnings"])


# --------------------------------------------------------------------------- #
# Session and HTTP
# --------------------------------------------------------------------------- #


def test_http_tale_exports():
    s, _ = make_session()
    s.tale = tale()
    c = TestClient(create_app(s))
    r = c.post("/api/tale/export_lite", json={"instructions": "system"})
    assert r.status_code == 200
    body = r.json()
    assert body["filename"] == "Deli nights (Lite).json" and body["turns"] == 5 and body["cards"] == 3
    assert body["data"]["savedsettings"]["instruct_sysprompt"].startswith("Narrate in second person.")
    assert c.post("/api/tale/export_lite", json={"instructions": "memory"}).status_code == 400
    r = c.post("/api/tale/export_story_cards", json={"script_cards": True}).json()
    assert r["filename"] == "Deli nights story cards.json" and r["cards"] == 4 and r["script_cards"] == 1
