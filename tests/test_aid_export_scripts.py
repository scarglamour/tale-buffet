"""The shipped AI Dungeon export scripts (tools/aid-export/, SPEC §15): their
output for a small invented raw adventure imports as section 15 says.

The fixture `fixtures/aid_raw_adventure.json` is a raw `GetGameplayAdventure`
adventure object with invented text: a `start` action, two live actions, one
undone action, one story card, AI Instructions in `state.instructions`.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tale_buffet.importers import AID, AID_LITE, import_save

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "aid-export" / "aid2kobold.py"
RAW = Path(__file__).resolve().parent / "fixtures" / "aid_raw_adventure.json"


def convert(tmp_path: Path, fmt: str | None) -> dict:
    out = tmp_path / f"{fmt or 'default'}.json"
    args = [sys.executable, str(SCRIPT), str(RAW), "-o", str(out)] + (["--format", fmt] if fmt else [])
    done = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert done.returncode == 0, done.stderr
    assert "WARNING" not in done.stderr  # every live action was captured (actionCount 3)
    return json.loads(out.read_text(encoding="utf-8"))


def test_the_scripts_ship_with_a_readme():
    folder = ROOT / "tools" / "aid-export"
    assert {p.name for p in folder.iterdir()} >= {"aid2kobold.py", "aid2kobold.user.js", "README.md"}
    js = (folder / "aid2kobold.user.js").read_text(encoding="utf-8")
    assert "// @match        https://play.aidungeon.com/*" in js


def test_full_export_imports_into_separate_fields(tmp_path):
    data = convert(tmp_path, "full")
    assert data["format"] == "aid-adventure-export" and data["version"] == 1
    r = import_save(data, "The Lantern Keeper.aid.json")
    ctx = r.tale.context
    assert r.kind == AID and r.tale.title == "The Lantern Keeper"
    assert ctx.instructions == "Narrate in the past tense. Keep replies short."
    assert ctx.plot_essentials.startswith("Ivo Marsh keeps the lighthouse")
    # The opening Story summary, then the memories bank as a list.
    assert ctx.summary == "Ivo arrived on Gull Rock in the autumn.\n\n- Ivo found a gull with a broken wing."
    assert (ctx.authors_note.text, ctx.authors_note.depth) == ("Tone: quiet, salt-worn.", 1)
    [card] = ctx.world_info
    assert (card.title, card.keys, card.always_on, card.type, card.notes) == (
        "Ivo Marsh", ["Ivo", "keeper"], True, "character", "The protagonist.")
    assert "Ink wash" in ctx.notes and "play.aidungeon.com/adventure/testShortId" in ctx.notes
    turns = [(n.role, n.content) for n in r.tale.tree.path()]
    assert turns[0][0] == "user" and turns[0][1].startswith("The lamp turned all night.")
    assert "> You wave from the gallery." in turns[0][1]  # start and do: the player's
    assert turns[-1] == ("assistant", "Someone in the boat waved back.")
    assert "drifted past" not in json.dumps(turns)  # the undone action is not in the story
    assert any("discarded action" in w for w in r.warnings)


@pytest.mark.parametrize("fmt", [None, "kobold"])
def test_kobold_export_imports_with_memory_in_the_story_summary(tmp_path, fmt):
    data = convert(tmp_path, fmt)
    assert "format" not in data and isinstance(data["actions"], list)
    r = import_save(data, "The Lantern Keeper.kobold.json")
    ctx = r.tale.context
    assert r.kind == AID_LITE and r.tale.title == "The Lantern Keeper"
    # Lite has one Memory: AI Instructions, Plot Essentials and the Story summary arrive together.
    assert ctx.instructions == "" and ctx.plot_essentials == ""
    assert ctx.summary.startswith("Narrate in the past tense.") and "Ivo arrived on Gull Rock" in ctx.summary
    assert any("move the parts to Instructions" in w for w in r.warnings)
    assert not any("No player turns" in w for w in r.warnings)  # the `do` right after the opening counts
    assert (ctx.authors_note.text, ctx.authors_note.depth) == ("Tone: quiet, salt-worn.", 1)
    [card] = ctx.world_info
    assert (card.title, card.keys, card.always_on, card.type, card.notes) == (
        "Ivo Marsh", ["Ivo", "keeper"], True, "character", "The protagonist.")
    assert ctx.notes.startswith("AID adventure:\nThe Lantern Keeper")
    turns = [(n.role, n.content) for n in r.tale.tree.path()]
    assert turns[-1] == ("assistant", "Someone in the boat waved back.")
    assert "drifted past" not in json.dumps(turns)
