"""The Still Water samples (SPEC §22): they load cleanly, their prompts build
with the pinned cards, Open sample copies them, and the script that makes
them is up to date."""

import json
import subprocess
import sys
from pathlib import Path

from tale_buffet.chronicle import Chronicle
from tale_buffet.chronicle_prompt import build_scene_prompt
from tale_buffet.prompt import Budget, build_prompt
from tale_buffet.storage import JsonFileStore
from tale_buffet.story_summary import migrate_document
from tale_buffet.tale import Tale

from test_chronicle_session import make

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"


def load(kind):
    return json.loads((SAMPLES / f"still-water.{kind}.json").read_text(encoding="utf-8"))


def test_the_samples_load_without_notes(tmp_path):
    for kind, loader, noun in (("tale", Tale.from_dict, "tale"), ("chronicle", Chronicle.from_dict, "chronicle")):
        folder = tmp_path / kind
        folder.mkdir()
        (folder / "Still Water.json").write_text(json.dumps(load(kind)), encoding="utf-8")
        store = JsonFileStore(folder, loader, noun, migrate=migrate_document, backups=tmp_path / "backups")
        doc = store.load("Still Water")
        assert doc.title == "Still Water" and store.notes == []


def test_the_tale_prompt_sends_the_pinned_cards_and_clem_once_named():
    tale = Tale.from_dict(load("tale"))
    ctx = tale.context
    assert ctx.pov.mode == "third" and ctx.pov.card_id == next(c.id for c in ctx.world_info if c.title == "Bethany Harper")
    assert [c.title for c in ctx.world_info if c.always_on] == ["The truth (narrator only)", "Bethany Harper", "The Keeping"]
    assert len(ctx.world_info) == 11 and ctx.summary.startswith("Bethany came back to Bridgeburn")
    (turn,) = tale.tree.path()
    assert turn.role == "assistant" and turn.content.endswith('"Where did you get that?"')
    built = build_prompt(tale, tale.tree.path(), None, "chat", Budget(32768, 1024), pending_input="I fold the letter.")
    sys_msg = built.messages[0]["content"]
    for text in ("Lydia Cooper, driving drunk", "Bethany \"Beth\" Harper, 34", "Bridgeburn Lake gives back what it takes",
                 "Clementine \"Clem\" Harper, 31"):
        assert text in sys_msg, text
    assert "Scott Lowry, early 60s" not in sys_msg  # not named in the recent story


def test_the_chronicle_scene_prompt_builds():
    chron = Chronicle.from_dict(load("chronicle"))
    scene = chron.current
    assert scene.title == "Homecoming" and scene.mode == "player" and scene.status != "finished"
    assert len(scene.context.outline) == 4 and "Funeral's at ten" in scene.tree.path()[0].content
    assert "Don't skip ahead in time unless the outline's current beat calls for it." in chron.instructions
    assert "— Later —" not in chron.instructions
    built = build_scene_prompt(chron, scene, scene.tree.path(), None, "chat", Budget(32768, 1024),
                               pending_input="I take the key.")
    sys_msg = built.messages[0]["content"]
    assert "Bethany means to bury her father and leave." in sys_msg and "Clementine \"Clem\" Harper" in sys_msg


def test_open_sample_copies_never_overwrites_and_names_the_copy(tmp_path):
    s, fake = make(tmp_path)
    assert s.open_sample("tale") == "Still Water"
    assert s.view_mode == "story" and s.tale_name == "Still Water" and s.tale.title == "Still Water"
    s.tale.context.plot_essentials = "MY EDIT"
    s._tale_changed()
    assert s.open_sample("tale") == "Still Water (2)"
    first = json.loads((tmp_path / "tales" / "Still Water.json").read_text(encoding="utf-8"))
    assert first["context"]["plot_essentials"] == "MY EDIT"  # the first copy is untouched
    assert s.open_sample("chronicle") == "Still Water" and s.view_mode == "chronicle"
    assert s.chronicle.current.title == "Homecoming"
    original = load("tale")
    assert original["context"]["plot_essentials"] != "MY EDIT"  # the app folder's file never changes


def test_the_script_regenerates_identical_files():
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "make_samples.py"), "--check"],
                       capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stdout + r.stderr


def test_http_route(tmp_path):
    from fastapi.testclient import TestClient
    from tale_buffet.server import create_app
    s, fake = make(tmp_path)
    r = TestClient(create_app(s)).post("/api/sample/open", json={"kind": "chronicle"})
    assert r.status_code == 200 and r.json()["saved_as"] == "Still Water"
