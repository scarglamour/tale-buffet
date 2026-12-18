"""Saves stay readable (SPEC section 4.5): every frozen corpus under
tests/compat/<baseline>/ loads in this build with the facts it recorded,
builds its prompts, and saves and reloads unchanged in those facts. A file
of a newer format version opens read-only; unknown keys survive a load and
a save; the corpus itself is never regenerated."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tale_buffet import formats
from tale_buffet.chat import Chat
from tale_buffet.chronicle import Chronicle
from tale_buffet.chronicle_prompt import build_scene_prompt
from tale_buffet.config import config_newer, load_connections
from tale_buffet.packages import Manifest, PackageError, PackageStore
from tale_buffet.paths import marker_note
from tale_buffet.presets import PresetError, PresetStore
from tale_buffet.prompt import Budget, build_prompt
from tale_buffet.server import create_app
from tale_buffet.session import SessionError
from tale_buffet.settings import Settings, SettingsError
from tale_buffet.storage import JsonFileStore, ReadOnlyDocument
from tale_buffet.story_summary import migrate_document
from tale_buffet.tale import Tale

from compat_facts import chat_facts, chronicle_facts, tale_facts
from test_chronicle_session import make

ROOT = Path(__file__).resolve().parent.parent
COMPAT = Path(__file__).resolve().parent / "compat"
BASELINES = sorted(p for p in COMPAT.iterdir() if (p / "expected.json").is_file()) if COMPAT.is_dir() else []
BUDGET = Budget(32768, 1024)


def test_there_is_a_corpus_for_the_1_0_baseline():
    assert (COMPAT / "1.0" / "expected.json").is_file()


def plain(value):
    """As JSON has it (tuples are lists)."""
    return json.loads(json.dumps(value))


def builds(s) -> bool:
    """The prompt a Send would send now builds (the context meter's preview)."""
    p = s.preview("Next.")
    assert p["error"] is None, p["error"]
    return p["tokens"] > 0


def expected(base: Path) -> dict:
    return json.loads((base / "expected.json").read_text(encoding="utf-8"))


def read(base: Path, name: str) -> dict:
    return json.loads((base / name).read_text(encoding="utf-8"))


def store_with(tmp_path: Path, folder: str, name: str, data: dict, loader=Tale.from_dict, noun="tale"):
    d = tmp_path / folder
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return JsonFileStore(d, loader, noun, migrate=migrate_document if noun != "chat" else None,
                         backups=tmp_path / "backups")


def data_folder(tmp_path: Path, base: Path):
    """A session over a data folder holding the corpus's tale, chronicle and chats."""
    exp = expected(base)
    (tmp_path / "tales").mkdir()
    (tmp_path / "chronicles").mkdir()
    (tmp_path / "chats").mkdir()
    shutil.copyfile(base / exp["files"]["tale"], tmp_path / "tales" / f"{exp['tale']['title']}.json")
    shutil.copyfile(base / exp["files"]["chronicle"], tmp_path / "chronicles" / f"{exp['chronicle']['title']}.json")
    for name in exp["files"]["chat"]:
        shutil.copyfile(base / name, tmp_path / "chats" / name)
    return make(tmp_path)


# --------------------------------------------------------------------------- #
# Each kind of the corpus loads with its facts, builds, saves and reloads
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("base", BASELINES, ids=lambda p: p.name)
def test_the_tale_loads_builds_and_saves(base, tmp_path):
    exp = expected(base)["tale"]
    store = store_with(tmp_path, "tales", "T", read(base, "tale.json"))
    tale = store.load("T")
    assert store.notes == [] and tale.newer is None
    assert plain(tale_facts(tale)) == exp
    build_prompt(tale, tale.tree.path(), None, "chat", BUDGET, pending_input="Next.")
    for b in tale.tree.branches:  # every branch's path builds too
        build_prompt(tale, tale.tree.path(b["head"]), None, "chat", BUDGET)
    store.save("T", tale)
    again = store.load("T")
    assert store.notes == [] and plain(tale_facts(again)) == exp


@pytest.mark.parametrize("base", BASELINES, ids=lambda p: p.name)
def test_the_chronicle_loads_builds_and_saves(base, tmp_path):
    exp = expected(base)["chronicle"]
    store = store_with(tmp_path, "chronicles", "C", read(base, "chronicle.json"), Chronicle.from_dict, "chronicle")
    chron = store.load("C")
    assert store.notes == [] and chron.newer is None
    assert plain(chronicle_facts(chron)) == exp
    for scene in chron.order():
        build_scene_prompt(chron, scene, scene.tree.path(), None, "chat", BUDGET, pending_input="Next.")
    store.save("C", chron)
    assert plain(chronicle_facts(store.load("C"))) == exp


@pytest.mark.parametrize("base", BASELINES, ids=lambda p: p.name)
def test_the_chats_load_build_and_save(base, tmp_path):
    exp = expected(base)
    s, _ = data_folder(tmp_path, base)
    assert len(exp["chats"]) >= 5 and any(c["role"] == "creator" for c in exp["chats"].values())
    for name, facts in exp["chats"].items():
        chat = Chat.from_dict(read(base, name))
        assert chat.newer is None and plain(chat_facts(chat)) == facts, name
        s.open_chat(name.removesuffix(".json"))
        assert s.view()["chat"]["attached_missing"] is False, name  # its tale or chronicle is found
        assert builds(s), name  # the prompt builds, with its reference
        s.chat_store.save(s.chat_id, s.chat)
        assert plain(chat_facts(s.chat_store.load(s.chat_id))) == facts, name


@pytest.mark.parametrize("base", BASELINES, ids=lambda p: p.name)
def test_the_session_opens_the_tale_and_chronicle(base, tmp_path):
    exp = expected(base)
    s, _ = data_folder(tmp_path, base)
    s.open_tale(exp["tale"]["title"])
    assert s.view()["tale"]["read_only"] is None and builds(s)
    s.open_chronicle(exp["chronicle"]["title"])
    for scene in s.chronicle.order():
        s.open_scene(scene.id)
        assert builds(s)
    assert s.view()["chronicle"]["read_only"] is None


@pytest.mark.parametrize("base", BASELINES, ids=lambda p: p.name)
def test_the_library_imports(base, tmp_path):
    exp = expected(base)
    s, _ = make(tmp_path)
    report = s.import_library(read(base, "library.json"))
    assert report["errors"] == [] and report["newer"] == []
    added = len(report["added"]) + len(report["renamed"])
    assert added == len(exp["library"]["tales"]) + len(exp["library"]["chronicles"]) + exp["library"]["chats"]
    for name in exp["library"]["tales"]:
        assert s.store.load(name).newer is None
    s.open_tale(exp["tale"]["title"])
    assert plain(tale_facts(s.tale)) == exp["tale"]


@pytest.mark.parametrize("base", BASELINES, ids=lambda p: p.name)
def test_settings_presets_config_packages_and_marker(base, tmp_path):
    exp = expected(base)
    shutil.copyfile(base / exp["files"]["settings"], tmp_path / "settings.json")
    settings = Settings(tmp_path / "settings.json")
    assert settings.notes == [] and settings.newer is None
    for key, value in exp["settings"].items():
        assert settings[key] == value, key

    presets = tmp_path / "presets"
    presets.mkdir()
    for name in exp["files"]["preset"]:
        data = read(base, name)
        (presets / f"{data['id']}.json").write_text(json.dumps(data), encoding="utf-8")
    store = PresetStore(presets, builtin=ROOT / "presets")
    assert store.errors == {} and store.newer == {}
    assert store.get(exp["presets"]["mine"])["status"] == "verified"
    assert store.source(exp["presets"]["edited"]) == "edited built-in"

    shutil.copyfile(base / exp["files"]["config"], tmp_path / "config.json")
    assert [c.id for c in load_connections(tmp_path / "config.json")] == exp["config"]["connections"]
    assert config_newer(tmp_path / "config.json") is None

    kinds = set()
    for name in exp["files"]["package"]:
        m = Manifest.from_dict(read(base, name), tmp_path)
        assert m.newer is None and m.commit
        kinds.add("builtin" if "builtin" in name else m.kind)
    assert kinds == {"git", "local", "snapshot", "builtin"}

    marker = tmp_path / "marker"
    marker.mkdir()
    shutil.copyfile(base / exp["files"]["data_folder"], marker / "tale-buffet-data.json")
    assert marker_note(marker) is None


# --------------------------------------------------------------------------- #
# A newer file opens read-only
# --------------------------------------------------------------------------- #


def bumped(data: dict, kind: str, key: str = "version") -> dict:
    return {**copy.deepcopy(data), key: formats.version_of(kind, data) + 1}


def newest():
    return BASELINES[-1]


def test_a_newer_tale_opens_read_only_and_refuses_saves_and_sends(tmp_path):
    base = newest()
    exp = expected(base)
    s, fake = data_folder(tmp_path, base)
    name = exp["tale"]["title"]
    path = tmp_path / "tales" / f"{name}.json"
    newer = bumped(read(base, "tale.json"), "tale")
    newer["from_the_future"] = {"keep": True}
    path.write_text(json.dumps(newer), encoding="utf-8")
    before = path.read_bytes()
    s.open_tale(name)
    v = s.view()["tale"]
    assert s.tale.newer == formats.CURRENT["tale"] + 1
    assert v["read_only"] == formats.newer_note("tale", formats.CURRENT["tale"] + 1)
    assert "Shown read-only so nothing is lost." in v["read_only"]
    c = TestClient(create_app(s))
    for route, body in (("/api/tale/save", {}), ("/api/generate", {"action": "send", "input": "Hi"}),
                        ("/api/title", {"title": "Changed"}), ("/api/edit", {"node_id": s.tale.tree.cursor,
                                                                               "content": "x"})):
        r = c.post(route, json=body)
        assert r.status_code == 409 and "newer Tale Buffet" in r.json()["error"], route
    with pytest.raises(SessionError) as e:
        s.save_tale()
    assert e.value.status == 409
    with pytest.raises(ReadOnlyDocument):
        s.store.save(name, s.tale)
    # Viewing still works, and is not saved.
    assert c.post("/api/undo", json={}).status_code == 200
    s.select_sibling(s.tale.tree.path()[1].id, 0)
    assert path.read_bytes() == before and fake.requests == []
    # Duplicate: a normal copy in this version's format, without what this version does not know.
    r = c.post("/api/tale/duplicate", json={"title": "Copy"})
    assert r.status_code == 200 and r.json()["tale"]["read_only"] is None
    saved = json.loads((tmp_path / "tales" / "Copy.json").read_text(encoding="utf-8"))
    assert saved["version"] in (1, 2) and "from_the_future" not in saved
    assert plain(tale_facts(Tale.from_dict(saved)))["nodes"] == exp["tale"]["nodes"]  # every turn (the cursor moved)
    assert path.read_bytes() == before  # the original is untouched
    assert c.post("/api/title", json={"title": "Copy 2"}).status_code == 200  # the copy is writable


def test_a_newer_chronicle_and_chat_open_read_only(tmp_path):
    base = newest()
    exp = expected(base)
    s, _ = data_folder(tmp_path, base)
    cpath = tmp_path / "chronicles" / f"{exp['chronicle']['title']}.json"
    cpath.write_text(json.dumps(bumped(read(base, "chronicle.json"), "chronicle")), encoding="utf-8")
    chat_name = exp["files"]["chat"][0]
    hpath = tmp_path / "chats" / chat_name
    hpath.write_text(json.dumps(bumped(read(base, chat_name), "chat")), encoding="utf-8")
    before = (cpath.read_bytes(), hpath.read_bytes())
    c = TestClient(create_app(s))
    s.open_chronicle(exp["chronicle"]["title"])
    assert "newer Tale Buffet" in s.view()["chronicle"]["read_only"]
    scene = s.scene.id
    for route, body in (("/api/scene/rename", {"id": scene, "title": "X"}),
                        ("/api/chronicle/update", {"title": "X"}),
                        ("/api/generate", {"action": "send", "input": "Hi"})):
        assert c.post(route, json=body).status_code == 409, route
    assert c.post("/api/scene/open", json={"id": s.chronicle.root_scene}).status_code == 200
    s.open_chat(chat_name.removesuffix(".json"))
    assert "newer Tale Buffet" in s.view()["chat"]["read_only"]
    assert c.post("/api/generate", json={"action": "send", "input": "Hi"}).status_code == 409
    assert c.post("/api/chat/update", json={"title": "X"}).status_code == 409
    assert (cpath.read_bytes(), hpath.read_bytes()) == before
    r = c.post("/api/chat/duplicate", json={})
    assert r.status_code == 200 and r.json()["chat"]["read_only"] is None
    assert json.loads((tmp_path / "chats" / f"{s.chat_id}.json").read_text(encoding="utf-8"))["version"] == 2
    s.view_mode = "chronicle"
    s.duplicate_chronicle("Chronicle copy")
    assert s.chronicle.newer is None and s.chronicle_name == "Chronicle copy"


def test_library_import_skips_newer_documents(tmp_path):
    base = newest()
    lib = read(base, "library.json")
    name = next(iter(lib["tales"]))
    lib["tales"][name] = bumped(lib["tales"][name], "tale")
    s, _ = make(tmp_path)
    report = s.import_library(lib)
    assert report["errors"] == [] and len(report["newer"]) == 1 and report["newer"][0].startswith(f"tale {name}:")
    assert not (tmp_path / "tales" / f"{name}.json").exists()
    report = s.import_library(bumped(lib, "library"))
    assert "the library file was made by a newer Tale Buffet" in report["newer"][0]


def test_newer_settings_presets_config_and_packages(tmp_path):
    base = newest()
    exp = expected(base)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(bumped(read(base, "settings.json"), "settings")), encoding="utf-8")
    before = path.read_bytes()
    settings = Settings(path)
    assert settings.newer and "Reset to this version's format" in settings.newer_note()
    for key, value in exp["settings"].items():
        assert settings[key] == value  # used as far as understood
    with pytest.raises(SettingsError):
        settings.set("new_tale_an_depth", 4)
    assert path.read_bytes() == before
    settings.reset_format()
    assert (tmp_path / "settings.json.newer").read_bytes() == before
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1
    settings.set("new_tale_an_depth", 4)

    presets = tmp_path / "presets"
    presets.mkdir()
    data = bumped(read(base, "preset.json"), "preset")
    data["a_new_field"] = 1
    data["sampling"]["a_new_sampler"] = 0.5
    ppath = presets / f"{data['id']}.json"
    ppath.write_text(json.dumps(data), encoding="utf-8")
    store = PresetStore(presets, builtin=ROOT / "presets")
    assert store.errors == {} and store.newer == {data["id"]: 2} and store.get(data["id"])["sampling"]["min_p"] == 0.05
    with pytest.raises(PresetError):
        store.save(store.get(data["id"]), replace_id=data["id"])
    store.reset_format()
    assert (presets / f"{data['id']}.json.newer").exists() and store.newer == {}
    assert json.loads(ppath.read_text(encoding="utf-8"))["version"] == 1

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(bumped(read(base, "config.json"), "config")), encoding="utf-8")
    assert config_newer(cfg) == 2 and [c.id for c in load_connections(cfg)] == exp["config"]["connections"]

    pkg = read(base, next(n for n in exp["files"]["package"] if "snapshot" in n))
    m = Manifest.from_dict(bumped(pkg, "package"), tmp_path)
    assert m.newer == 2 and "made by a newer Tale Buffet" in m.summary()["newer"]
    with pytest.raises(PackageError, match="newer"):
        PackageStore(tmp_path / "scripts").code(m)

    marker = tmp_path / "marker"
    marker.mkdir()
    (marker / "tale-buffet-data.json").write_text(json.dumps(bumped(read(base, "tale-buffet-data.json"),
                                                                    "data_folder", "format")), encoding="utf-8")
    assert "newer Tale Buffet" in marker_note(marker)


def test_newer_config_refuses_connection_edits_until_reset(tmp_path):
    base = newest()
    s, _ = make(tmp_path)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(bumped(read(base, "config.json"), "config")), encoding="utf-8")
    s.config_path = cfg
    s.config_newer = config_newer(cfg)
    assert any("config.json" in n for n in s.format_notes())
    c = TestClient(create_app(s))
    r = c.post("/api/connections/delete", json={"id": "local"})
    assert r.status_code == 409
    r = c.post("/api/settings/reset_formats", json={})
    assert r.status_code == 200 and r.json()["copies"] == ["config.json.newer"] and r.json()["newer_formats"] == []
    assert json.loads(cfg.read_text(encoding="utf-8"))["version"] == 1


# --------------------------------------------------------------------------- #
# Unknown keys are kept through a load and a save
# --------------------------------------------------------------------------- #


def test_optional_meta_script_output_needs_no_bump(tmp_path):
    """2026-12-18: `meta.script_output` is optional (section 4.5): the baseline
    loads without it, it is saved only when set, and a 1.0 reader keeps it as
    an unknown key (the test above), so the tale version stays."""
    base = newest()
    data = read(base, "tale.json")
    node_id = data["cursor"]
    data["tree"]["nodes"][node_id]["meta"]["script_output"] = {"removed": 12, "added": 0}
    store = store_with(tmp_path, "tales", "T", data)
    tale = store.load("T")
    assert tale.tree.get(node_id).meta.script_output == {"removed": 12, "added": 0}
    tale.tree.append("user", "A new turn.", origin="input")
    store.save("T", tale)
    saved = json.loads((tmp_path / "tales" / "T.json").read_text(encoding="utf-8"))
    assert saved["tree"]["nodes"][node_id]["meta"]["script_output"] == {"removed": 12, "added": 0}
    assert saved["version"] == data["version"]
    assert all("script_output" not in n["meta"] for nid, n in saved["tree"]["nodes"].items() if nid != node_id)


def test_unknown_keys_survive_a_load_and_a_save_in_tales(tmp_path):
    base = newest()
    data = read(base, "tale.json")
    data["x_top"] = {"a": 1}
    data["context"]["x_context"] = [1, 2]
    data["context"]["world_info"][0]["x_card"] = "card"
    node_id = data["cursor"]
    data["tree"]["nodes"][node_id]["x_node"] = True
    data["tree"]["nodes"][node_id]["meta"]["x_meta"] = {"n": 3}
    data["tree"]["branches"][0]["x_branch"] = "b"
    store = store_with(tmp_path, "tales", "T", data)
    tale = store.load("T")
    tale.tree.append("user", "A new turn.", origin="input")  # a change, then a save
    store.save("T", tale)
    saved = json.loads((tmp_path / "tales" / "T.json").read_text(encoding="utf-8"))
    assert saved["x_top"] == {"a": 1} and saved["context"]["x_context"] == [1, 2]
    assert saved["context"]["world_info"][0]["x_card"] == "card"
    assert saved["tree"]["nodes"][node_id]["x_node"] is True
    assert saved["tree"]["nodes"][node_id]["meta"]["x_meta"] == {"n": 3}
    assert saved["tree"]["branches"][0]["x_branch"] == "b"
    # Duplicate of a file this version wrote keeps them; of a newer file, leaves them out.
    tale.drop_unknown()
    plain_dict = tale.to_dict()
    assert "x_top" not in plain_dict and "x_context" not in plain_dict["context"]
    assert "x_node" not in plain_dict["tree"]["nodes"][node_id]
    assert "x_branch" not in plain_dict["tree"]["branches"][0]


def test_unknown_keys_survive_a_load_and_a_save_in_chronicles(tmp_path):
    base = newest()
    data = read(base, "chronicle.json")
    root = data["root_scene"]
    child = next(sid for sid, sc in data["scenes"].items() if sc.get("parent"))
    data["x_top"] = 1
    data["scenes"][root]["x_scene"] = "s"
    data["scenes"][root]["context"]["x_context"] = "c"
    data["scenes"][root]["context"]["world_info"][0]["x_card"] = "w"
    node_id = data["scenes"][root]["cursor"]
    data["scenes"][root]["tree"]["nodes"][node_id]["x_node"] = 1
    data["scenes"][root]["tree"]["nodes"][node_id]["meta"]["x_meta"] = 2
    data["scenes"][child]["x_scene"] = "child"
    store = store_with(tmp_path, "chronicles", "C", data, Chronicle.from_dict, "chronicle")
    chron = store.load("C")
    chron.current.context.plot_essentials += " Changed."
    store.save("C", chron)
    saved = json.loads((tmp_path / "chronicles" / "C.json").read_text(encoding="utf-8"))
    sc = saved["scenes"][root]
    assert saved["x_top"] == 1 and sc["x_scene"] == "s" and sc["context"]["x_context"] == "c"
    assert sc["context"]["world_info"][0]["x_card"] == "w"
    assert sc["tree"]["nodes"][node_id]["x_node"] == 1 and sc["tree"]["nodes"][node_id]["meta"]["x_meta"] == 2
    assert saved["scenes"][child]["x_scene"] == "child"
    again = Chronicle.from_dict(saved)
    assert again.scenes[child].context.extra == {"x_context": "c"}  # inherited through the context delta


# --------------------------------------------------------------------------- #
# The corpus is frozen
# --------------------------------------------------------------------------- #


def _git(*args: str) -> str | None:
    try:
        r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _current_at(rev: str | None) -> str | None:
    """formats.CURRENT's text at `rev` (None: the working tree)."""
    if rev is None:
        text = (ROOT / "tale_buffet" / "formats.py").read_text(encoding="utf-8")
    else:
        text = _git("show", f"{rev}:tale_buffet/formats.py")
        if text is None:
            return None
    start = text.find("CURRENT")
    return text[start:text.find("}", start)] if start >= 0 else None


def test_the_corpus_is_not_changed_together_with_the_format_versions():
    """A frozen corpus never changes in the commit (or the uncommitted change)
    that changes `formats.CURRENT`: a new baseline gets a new folder."""
    if _git("rev-parse", "--is-inside-work-tree") is None:
        pytest.skip("not a git checkout")
    pairs = [("HEAD", None)]  # the change being made now
    if _git("rev-parse", "--verify", "HEAD~1") is not None:
        pairs.append(("HEAD~1", "HEAD"))  # the last commit
    for old, new in pairs:
        before, after = _current_at(old), _current_at(new)
        if before is None or before == after:
            continue
        diff = _git("diff", "--name-only", old, *([new] if new else []), "--", "tests/compat") or ""
        tracked_before = _git("ls-tree", "-r", "--name-only", old, "tests/compat") or ""
        changed = [f for f in diff.split() if f in tracked_before.split()]
        assert changed == [], f"frozen corpus files changed together with formats.CURRENT: {changed}"
