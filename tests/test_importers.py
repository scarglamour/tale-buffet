"""Importing KoboldAI Lite saves and AI Dungeon exports.

The fixtures are small invented saves in the shapes of real ones (a Lite
"Chat"-mode save without role markers, and the user's AI Dungeon export
template), not copies of real stories.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.importers import AID, AID_LITE, LITE, ImportError_, import_save
from tale_buffet.prompt import build_prompt
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError

from test_session import PROFILE, FakeClient


def aid_export(**extra):
    return {
        "gamestarted": True,
        "prompt": "The evening sun hangs low over the backyard.",
        "memory": "## AI ROLE\nA narrator.\n\n{Background:\nYou are Sam.}\n\n",
        "authorsnote": "Keep it grounded.",
        "anotetemplate": "[Author's note: <|>]",
        "actions": [
            "\n\nTessa turns a burger on the grill.",
            "\n\n\"You forgot the corn,\" someone calls.",
            "\n\n> You hand Tessa the corn.",
            "You hand over the corn. She grins.",
        ],
        "actions_metadata": {"0": {"Selected Text": "", "Alternative Text": []}},
        "worldinfo": [
            {"key": "Tessa,you", "keysecondary": "", "keyanti": "", "content": "{Name: Tessa}",
             "comment": "[character] Tessa", "constant": True, "probability": "100", "widisabled": False},
            {"key": "deli", "keysecondary": "kitchen", "keyanti": "", "content": "The deli.",
             "comment": "[location] The Deli\nOpened in 1990.", "constant": False, "probability": "50", "widisabled": True},
        ],
        "anotestr": "320",
        "personal_notes": "AID adventure:\nA Seat at the Grill\n\nDescription:\nA summer story.\n\nImage style:\nWatercolor",
        "altbranches": [],
        **extra,
    }


def test_aid_export_basics():
    r = import_save(aid_export(), "A Seat at the Grill.json")
    tale, ctx = r.tale, r.tale.context
    assert r.kind == AID_LITE and tale.title == "A Seat at the Grill"
    assert ctx.notes.startswith("AID adventure:\nA Seat at the Grill") and "Watercolor" in ctx.notes
    assert ctx.authors_note.text == "Keep it grounded." and ctx.authors_note.depth == 1 and ctx.authors_note.enabled
    assert ctx.summary.startswith("## AI ROLE") and ctx.instructions == "" and ctx.plot_essentials == ""
    assert any("move the parts to Instructions" in w for w in r.warnings)


def test_roles_from_opening_and_player_actions():
    r = import_save(aid_export())
    turns = [(n.role, n.content) for n in r.tale.tree.path()]
    assert turns == [
        ("user", "The evening sun hangs low over the backyard."),
        ("assistant", "Tessa turns a burger on the grill.\n\n\"You forgot the corn,\" someone calls."),
        ("user", "> You hand Tessa the corn."),
        ("assistant", "You hand over the corn. She grins."),
    ]
    assert r.turns == 4


def test_story_cards():
    r = import_save(aid_export())
    tessa, deli = r.tale.context.world_info
    assert (tessa.title, tessa.keys, tessa.always_on, tessa.enabled) == ("Tessa", ["Tessa", "you"], True, True)
    assert (tessa.type, tessa.notes, tessa.content) == ("character", "", "{Name: Tessa}")
    assert (deli.title, deli.enabled, deli.always_on) == ("The Deli", False, False)
    assert (deli.type, deli.notes) == ("location", "Opened in 1990.")
    assert any("Secondary and excluded" in w and "The Deli" in w for w in r.warnings)
    assert any("probabilities" in w and "50%" in w for w in r.warnings)


def test_plain_lite_save_without_markers():
    data = {
        "prompt": "Once upon a time",
        "memory": "A fairy tale.",
        "authorsnote": "",
        "actions": [", there was a deli.", " It sold pickles."],
        "worldinfo": [{"key": "deli", "content": "A deli.", "comment": "The deli\nmy note"}],
    }
    r = import_save(data, "tale.json")
    assert r.kind == LITE and r.tale.title == "tale"
    turns = [(n.role, n.content) for n in r.tale.tree.path()]
    assert turns == [("user", "Once upon a time"), ("assistant", ", there was a deli. It sold pickles.")]
    assert any("No player turns" in w for w in r.warnings)
    entry = r.tale.context.world_info[0]
    assert (entry.title, entry.notes) == ("The deli", "my note")
    assert r.tale.context.summary == "A fairy tale." and not r.tale.context.authors_note.enabled


def test_a_player_action_right_after_the_opening_counts_as_a_player_turn():
    # It merges into the opening's turn; the "No player turns" warning must not fire.
    r = import_save(aid_export(actions=["\n> You wave from the gallery.\n", "Someone waved back."]))
    turns = [(n.role, n.content) for n in r.tale.tree.path()]
    assert [t[0] for t in turns] == ["user", "assistant"] and "> You wave" in turns[0][1]
    assert not any("No player turns" in w for w in r.warnings)


def test_lite_input_output_markers_decide_roles():
    data = {
        "prompt": "Setting the scene.",
        "memory": "",
        "actions": ["{{[INPUT]}}Hello there", "{{[OUTPUT]}}Hi! How can I help?", "{{[INPUT]}}Tell me a story", "{{[OUTPUT]}}Once"],
    }
    turns = [(n.role, n.content) for n in import_save(data).tale.tree.path()]
    assert turns == [
        ("user", "Setting the scene.Hello there"),
        ("assistant", "Hi! How can I help?"),
        ("user", "Tell me a story"),
        ("assistant", "Once"),
    ]


def test_alternatives_are_reported():
    data = aid_export(actions_metadata={"1": {"Selected Text": "x", "Alternative Text": ["a", "b"]}})
    assert any("alternative version" in w for w in import_save(data).warnings)


@pytest.mark.parametrize("wi", [1.5, 3, "deli", {"key": "deli"}])
def test_a_lite_world_info_that_is_not_a_list_is_skipped(wi):
    r = import_save({"prompt": "Once", "actions": [" upon a time."], "worldinfo": wi}, "tale.json")
    assert r.kind == LITE and r.tale.context.world_info == []


def test_not_a_save():
    with pytest.raises(ImportError_):
        import_save({"hello": "world"})
    with pytest.raises(ImportError_):
        import_save([1, 2])


def test_imported_notes_never_reach_the_prompt():
    r = import_save(aid_export())
    tale = r.tale
    built = build_prompt(tale, tale.tree.path())
    sent = str(built.messages)
    assert "Watercolor" not in sent and "character" not in sent and "Opened in 1990" not in sent
    assert "{Name: Tessa}" in sent  # the always-on card itself is sent


def test_session_and_http_import(tmp_path):
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake)
    c = TestClient(create_app(s))
    r = c.post("/api/tale/import", json={"filename": "x.json", "data": aid_export()}).json()
    assert r["import"]["kind"] == AID_LITE and r["import"]["turns"] == 4 and r["import"]["warnings"]
    st = r["state"]
    assert st["title"] == "A Seat at the Grill" and st["tale"]["name"] is None and st["tale"]["dirty"]
    assert len(st["turns"]) == 4 and st["view"] == "story"
    assert c.post("/api/tale/import", json={"data": {"nope": 1}}).status_code == 400
    with pytest.raises(SessionError):
        s.import_tale("not json")


# --------------------------------------------------------------------------- #
# AI Dungeon export, native layout ("format": "aid-adventure-export")
# --------------------------------------------------------------------------- #


def aid_native(**extra):
    return {
        "format": "aid-adventure-export",
        "version": 1,
        "source": {"platform": "AI Dungeon", "url": "https://play.aidungeon.com/tale/abc"},
        "metadata": {"title": "A Seat at the Grill (🎭)", "description": "A summer story.", "tags": ["drama", "slice of life"]},
        "context": {
            "aiInstructions": "## AI ROLE\nA narrator.",
            "plotEssentials": "{Background:\nYou are ${character.name}.}",
            "authorsNote": "Keep it grounded.",
            "storySummary": "",
            "imageStyle": "",
            "storyCardInstructions": "",
            "storyCardStoryInformation": "",
        },
        "placeholders": [{"answer": "Sam", "question": "character.name"}],
        "memories": [],
        "storyCards": [
            {"title": "Tessa", "type": "character", "keys": ["Tessa", "you"], "entry": "{Name: Tessa}",
             "notes": "", "pinned": True, "deletedAt": None},
            {"title": "Configure \nInner Self", "type": "class", "keys": ["example.com/mod"], "entry": "> Enable: false",
             "notes": "> Please read the guide.", "pinned": False, "deletedAt": None},
            {"title": "Gone", "type": "location", "keys": ["gone"], "entry": "x", "notes": "", "pinned": False,
             "deletedAt": "2026-11-10T00:00:00Z"},
        ],
        "actions": [
            {"id": "0", "type": "start", "text": "The evening sun hangs low.\n\n\"You forgot the corn,\" someone calls.\n\n"},
            {"id": "1", "type": "continue", "text": "Tessa turns a burger."},
            {"id": "2", "type": "continue", "text": " She grins at ${character.name}."},
            {"id": "3", "type": "do", "text": "\n> You hand Tessa the corn.\n"},
            {"id": "4", "type": "say", "text": "\n> You say \"Here.\"\n"},
            {"id": "5", "type": "continue", "text": "She takes it."},
        ],
        "discardedActions": [{"id": "9", "type": "continue", "text": "an old retry"}],
        **extra,
    }


def test_native_aid_export_context_and_notes():
    r = import_save(aid_native(), "whatever.json")
    ctx = r.tale.context
    assert r.kind == AID and r.tale.title == "A Seat at the Grill (🎭)"
    assert ctx.instructions == "## AI ROLE\nA narrator."
    assert ctx.plot_essentials == "{Background:\nYou are Sam.}"  # placeholder filled
    assert ctx.summary == "" and ctx.authors_note.text == "Keep it grounded." and ctx.authors_note.depth == 1
    assert ctx.notes == "A summer story.\n\nSource: https://play.aidungeon.com/tale/abc\nTags: drama, slice of life"


def test_native_aid_export_story_cards():
    cards = import_save(aid_native()).tale.context.world_info
    # Deleted card skipped; the title kept exactly: Inner-Self finds its card as "Configure \nInner Self".
    assert [c.title for c in cards] == ["Tessa", "Configure \nInner Self"]
    tessa, config = cards
    assert (tessa.keys, tessa.always_on, tessa.type, tessa.notes, tessa.content) == (
        ["Tessa", "you"], True, "character", "", "{Name: Tessa}")
    assert (config.type, config.notes) == ("class", "> Please read the guide.") and not config.always_on


def test_native_aid_export_card_times():
    data = aid_native()
    data["storyCards"][0].update(createdAt="2026-11-01T10:00:00.000Z", updatedAt="2026-11-02T11:00:00.000Z")
    data["storyCards"][1].update(createdAt="2026-11-03T12:00:00.000Z")
    tessa, config = import_save(data).tale.context.world_info
    assert tessa.updated_at == "2026-11-02T11:00:00.000Z"
    assert config.updated_at == "2026-11-03T12:00:00.000Z"  # no update time: the creation time


def aid_script(**fields):
    return {"shortId": "abc", "title": "Toolbox", "author": "FaraC", "version": 2, "enabled": True,
            "localEnabled": True, "hooks": ["onInput", "onModelContext", "onOutput"], "source": None, **fields}


def test_native_aid_export_one_script_keeps_its_state_on_the_last_turn():
    state = {"memory": {"context": ""}, "settings": {"protagonist": "Sam"}}
    r = import_save(aid_native(scripts=[aid_script(state=state)]))
    path = r.tale.tree.path()
    [script] = r.tale.scripts.items
    assert (script.name, script.enabled, script.is_empty()) == ("Toolbox", True, True)  # code loaded later
    assert path[-1].script.states == {script.id: state} and path[-1].script.cards == {}
    assert all(n.script is None for n in path[:-1])
    assert "Scripts on AI Dungeon:\n- Toolbox by FaraC, version 2; hooks: onInput, onModelContext, onOutput" in r.tale.context.notes
    assert any("Scripts tab" in w for w in r.warnings) and any("state was imported" in w for w in r.warnings)
    again = Tale.from_dict(r.tale.to_dict())  # survives saving
    assert again.tree.path()[-1].script.state_of(script.id) == state
    assert [s.name for s in again.scripts.items] == ["Toolbox"]  # kept without code


def test_native_aid_export_several_scripts_keep_their_order_and_states():
    r = import_save(aid_native(scripts=[aid_script(state={"a": 1}), aid_script(title="Other", state={"b": 2}, enabled=False)]))
    one, other = r.tale.scripts.items
    assert [(s.name, s.enabled) for s in (one, other)] == [("Toolbox", True), ("Other", False)]
    assert r.tale.tree.path()[-1].script.states == {one.id: {"a": 1}, other.id: {"b": 2}}
    assert "- Other by FaraC, version 2 (disabled)" in r.tale.context.notes
    assert any("saved states were imported" in w for w in r.warnings)


def test_native_aid_export_without_scripts_or_state():
    r = import_save(aid_native())
    assert "Scripts on AI Dungeon" not in r.tale.context.notes and not any("script" in w for w in r.warnings)
    r = import_save(aid_native(scripts=[aid_script(state=None)]))
    assert all(n.script is None for n in r.tale.tree.path())
    r = import_save(aid_native(scripts=[aid_script(state="broken")]))
    assert all(n.script is None for n in r.tale.tree.path()) and any("not an object" in w for w in r.warnings)


def test_native_aid_export_warns_about_comment_lines_in_the_opening():
    data = aid_native()
    data["actions"][0]["text"] = "// Optimized Context must be OFF\n\nThe evening sun hangs low."
    assert any("'//' comment lines" in w for w in import_save(data).warnings)
    assert not any("'//'" in w for w in import_save(aid_native()).warnings)


# Real AI Dungeon exports, kept locally only: tests/fixtures/local/ is git-ignored
# (but for its .gitkeep) and never published. Each *.aid.json there is imported.
LOCAL_EXPORTS = sorted((Path(__file__).resolve().parent / "fixtures" / "local").glob("*.aid.json"))


@pytest.mark.skipif(not LOCAL_EXPORTS, reason="no local AI Dungeon exports in tests/fixtures/local/")
@pytest.mark.parametrize("path", LOCAL_EXPORTS or [None], ids=lambda p: p.name if p else "none")
def test_local_real_exports(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    r = import_save(data, path.name)
    wi = r.tale.context.world_info
    assert r.tale.tree.path(), "the story imports"
    assert all(e.updated_at for e in wi)
    if data.get("scripts"):  # the script's state rides on the last turn
        last = r.tale.tree.path()[-1]
        [script] = r.tale.scripts.items
        assert last.script is not None and last.script.state_of(script.id) == data["scripts"][0]["state"]


def test_native_aid_export_actions_and_roles():
    r = import_save(aid_native())
    turns = [(n.role, n.content) for n in r.tale.tree.path()]
    assert turns == [
        ("user", 'The evening sun hangs low.\n\n"You forgot the corn," someone calls.'),
        ("assistant", "Tessa turns a burger. She grins at Sam."),
        ("user", '> You hand Tessa the corn.\n\n> You say "Here."'),
        ("assistant", "She takes it."),
    ]
    assert any("1 discarded action" in w for w in r.warnings)


def test_native_aid_export_memory_bank_and_unknown_actions():
    data = aid_native(memories=[{"text": "Sam met Tessa last week."}, "Tessa owes Sam money."])
    data["context"]["storySummary"] = "A quiet summer."
    data["actions"].append({"id": "6", "type": "see", "text": "an image prompt"})
    data["version"] = 2
    r = import_save(data)
    assert r.tale.context.summary == "A quiet summer.\n\n- Sam met Tessa last week.\n- Tessa owes Sam money."
    assert any("Unknown action types" in w and "see (1)" in w for w in r.warnings)
    assert any("Unknown export version" in w for w in r.warnings)


def test_native_aid_export_notes_never_reach_the_prompt():
    tale = import_save(aid_native()).tale
    sent = str(build_prompt(tale, tale.tree.path()).messages)
    assert "A summer story" not in sent and "character" not in sent and "Please read the guide" not in sent
    assert "{Name: Tessa}" in sent and "## AI ROLE" in sent
