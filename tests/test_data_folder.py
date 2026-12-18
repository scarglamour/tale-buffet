"""The data folder (docs/SPEC.md section 4.3, docs/plans/2026-11-29-data-folder.md):
where it is, the safety rule, the move of data found in the app folder, and
that the app never writes into the app folder."""

import json
import os
import shutil
from pathlib import Path

import pytest

from tale_buffet.__main__ import start_session
from tale_buffet.paths import (
    MARKER,
    DataFolderError,
    DataPaths,
    app_dir,
    legacy_items,
    migrate_legacy,
    per_user_dir,
    prepare,
    resolve,
)

from test_packages import make_repo, needs_git
from test_session import PROFILE, FakeClient, collect, run

SEED_DIR = Path(__file__).resolve().parent.parent / "presets"
HOME = Path("/home/me")


def where(data=None, app=Path("/nowhere/app"), env=None, platform="linux", cwd=Path("/work")):
    return resolve(data, app, env=env or {}, platform=platform, home=HOME, cwd=cwd)


# --------------------------------------------------------------------------- #
# Where the data folder is
# --------------------------------------------------------------------------- #


def test_data_option_wins_and_resolves_against_the_current_directory(tmp_path):
    (tmp_path / "app" / "data").mkdir(parents=True)  # portable would apply otherwise
    p = where("mine", app=tmp_path / "app", cwd=tmp_path)
    assert (p.root, p.how) == ((tmp_path / "mine").resolve(), "--data")
    p = where(str(tmp_path / "abs"), app=tmp_path / "app")
    assert p.root == (tmp_path / "abs").resolve()


def test_portable_when_the_app_folder_has_data(tmp_path):
    (tmp_path / "data").mkdir()
    p = where(app=tmp_path)
    assert (p.root, p.how) == (tmp_path / "data", "portable")


def test_portable_when_the_app_folder_holds_old_data(tmp_path):
    (tmp_path / "tales").mkdir()
    assert where(app=tmp_path).how == "portable"


@pytest.mark.parametrize("platform, env, expected", [
    ("win32", {"APPDATA": r"C:\Users\me\AppData\Roaming"}, Path(r"C:\Users\me\AppData\Roaming") / "Tale Buffet"),
    ("darwin", {}, HOME / "Library" / "Application Support" / "Tale Buffet"),
    ("linux", {}, HOME / ".local" / "share" / "tale-buffet"),
    ("linux", {"XDG_DATA_HOME": str(Path("/xdg").resolve())}, Path("/xdg").resolve() / "tale-buffet"),
    ("freebsd14", {"XDG_DATA_HOME": ""}, HOME / ".local" / "share" / "tale-buffet"),
])
def test_per_user_folder(tmp_path, platform, env, expected):
    assert per_user_dir(platform, env, HOME) == expected
    p = where(app=tmp_path, env=env, platform=platform)
    assert (p.root, p.how) == (expected, "per-user")


def test_app_dir_for_a_clone_and_a_frozen_build(tmp_path):
    assert (app_dir(frozen=False) / "tale_buffet" / "paths.py").is_file()
    assert app_dir(frozen=True, executable=str(tmp_path / "TaleBuffet.exe")) == tmp_path.resolve()


def test_paths_inside_the_data_folder(tmp_path):
    p = DataPaths(tmp_path / "d", tmp_path / "app", "--data")
    assert p.tales == tmp_path / "d" / "tales" and p.env == tmp_path / "d" / ".env"
    assert p.presets == tmp_path / "d" / "presets" and p.builtin_presets == tmp_path / "app" / "presets"
    assert not p.is_git_checkout
    (tmp_path / "app" / ".git").mkdir(parents=True)
    assert p.is_git_checkout


# --------------------------------------------------------------------------- #
# Safety rule
# --------------------------------------------------------------------------- #


def marker(root):
    return json.loads((root / MARKER).read_text(encoding="utf-8"))


def test_a_missing_folder_is_created_with_the_marker(tmp_path):
    root = tmp_path / "a" / "b"
    prepare(DataPaths(root, tmp_path, "--data"))
    assert marker(root)["format"] == 1 and "created" in marker(root)


def test_an_empty_folder_is_taken(tmp_path):
    (tmp_path / "empty").mkdir()
    prepare(DataPaths(tmp_path / "empty", tmp_path, "--data"))
    assert (tmp_path / "empty" / MARKER).is_file()


def test_a_folder_with_the_marker_is_used_as_it_is(tmp_path):
    root = tmp_path / "d"
    prepare(DataPaths(root, tmp_path, "--data"))
    (root / "tales").mkdir()
    before = marker(root)
    prepare(DataPaths(root, tmp_path, "--data"))
    assert marker(root) == before


def test_another_folder_with_files_is_refused(tmp_path):
    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "Documents.txt").write_text("x", encoding="utf-8")
    with pytest.raises(DataFolderError, match="home"):
        prepare(DataPaths(tmp_path / "home", tmp_path, "--data"))
    assert sorted(os.listdir(tmp_path / "home")) == ["Documents.txt"]  # nothing written


def test_a_file_is_refused(tmp_path):
    (tmp_path / "f").write_text("x", encoding="utf-8")
    with pytest.raises(DataFolderError):
        prepare(DataPaths(tmp_path / "f", tmp_path, "--data"))


# --------------------------------------------------------------------------- #
# Moving data found in the app folder
# --------------------------------------------------------------------------- #

def old_app_folder(app: Path) -> Path:
    """An app folder as it was before 2026-11-29, with every kind of item."""
    app.mkdir(parents=True, exist_ok=True)
    (app / "presets").mkdir()
    (app / "presets" / "mine.json").write_text(json.dumps({"id": "mine"}), encoding="utf-8")
    for d in ("tales", "chronicles", "chats", "logs", "scripts"):
        (app / d).mkdir()
        (app / d / f"{d}.json").write_text("{}", encoding="utf-8")
    (app / "logs" / "old~adventure").mkdir()
    for f in ("config.json", "config.json.unreadable", ".env", "app_state.json"):
        (app / f).write_text(f, encoding="utf-8")
    return app


def portable(app):
    paths = resolve(None, app, env={}, platform="linux", home=HOME, cwd=app)
    assert paths.how == "portable"
    prepare(paths)
    return paths


def test_old_data_moves_into_data(tmp_path):
    app = old_app_folder(tmp_path / "app")
    paths = portable(app)
    assert migrate_legacy(paths) == []
    assert legacy_items(app) == []
    for d in ("tales", "chronicles", "chats", "logs", "scripts"):
        assert (paths.root / d / f"{d}.json").is_file()
    for f in ("config.json", "config.json.unreadable", ".env", "app_state.json"):
        assert (paths.root / f).read_text(encoding="utf-8") == f
    assert (paths.root / MARKER).is_file()
    assert (app / "presets" / "mine.json").is_file() and not (paths.root / "presets").exists()  # presets stay built-in


def test_adventures_and_script_packages_end_up_as_tales_and_scripts(tmp_path):
    app = tmp_path / "app"
    (app / "adventures").mkdir(parents=True)
    (app / "adventures" / "a.json").write_text("{}", encoding="utf-8")
    (app / "script_packages" / "p").mkdir(parents=True)
    (app / "logs" / "x~adventure").mkdir(parents=True)
    paths = portable(app)
    session = start_session(paths, client_factory=FakeClient)
    assert session.startup_notes == []
    assert (paths.tales / "a.json").is_file() and (paths.scripts / "p").is_dir()
    assert (paths.logs / "x~tale").is_dir()
    assert not (paths.root / "adventures").exists() and not (paths.root / "script_packages").exists()
    assert legacy_items(app) == []


def test_an_interrupted_move_resumes(tmp_path):
    app = old_app_folder(tmp_path / "app")
    paths = portable(app)
    os.replace(app / "tales", paths.root / "tales")  # the first start stopped after one item
    os.replace(app / ".env", paths.root / ".env")
    assert migrate_legacy(paths) == []
    assert legacy_items(app) == [] and (paths.root / "chats" / "chats.json").is_file()


def test_a_collision_is_left_in_place_with_a_note(tmp_path):
    app = old_app_folder(tmp_path / "app")
    paths = portable(app)
    (paths.root / "chats").mkdir()
    notes = migrate_legacy(paths)
    assert len(notes) == 1 and "chats" in notes[0] and "exists too" in notes[0]
    assert legacy_items(app) == ["chats"]
    assert (app / "chats" / "chats.json").is_file() and not (paths.root / "chats" / "chats.json").exists()
    assert (paths.root / "tales" / "tales.json").is_file()


def test_with_data_old_data_stays_with_a_note(tmp_path):
    app = old_app_folder(tmp_path / "app")
    paths = resolve(str(tmp_path / "elsewhere"), app, env={}, platform="linux", home=HOME, cwd=tmp_path)
    prepare(paths)
    notes = migrate_legacy(paths)
    assert len(notes) == 1 and "tales" in notes[0] and str(paths.root) in notes[0]
    assert len(legacy_items(app)) == 9
    assert sorted(os.listdir(paths.root)) == [MARKER]


def snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(folder)): (p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted(folder.rglob("*")) if p.is_file()}


def test_running_the_move_twice_changes_nothing(tmp_path):
    app = old_app_folder(tmp_path / "app")
    paths = portable(app)
    migrate_legacy(paths)
    before = snapshot(tmp_path)
    assert migrate_legacy(paths) == []
    assert snapshot(tmp_path) == before


# --------------------------------------------------------------------------- #
# No writes to the app folder
# --------------------------------------------------------------------------- #


@needs_git
def test_nothing_is_written_into_the_app_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("LOCAL_API_KEY", raising=False)
    app = tmp_path / "app"
    shutil.copytree(SEED_DIR, app / "presets")
    (app / ".git").mkdir()  # a checkout: Copy to built-in is offered, but not used here
    paths = DataPaths(tmp_path / "data", app, "portable")
    prepare(paths)
    repo = make_repo(tmp_path)
    before = snapshot(app)

    fake = FakeClient(PROFILE)
    s = start_session(paths, client_factory=lambda p: fake)
    run(s.save_connection({"id": "local", "name": "Local", "base_url": "http://localhost:5001/v1"}))
    s.configure(connection="local", model="deepseek-ai/DeepSeek-V4-Pro")  # app state
    run(s.set_api_key("local", "secret-key-123"))
    s.set_write_logs(True)
    run(collect(s.generate("send", "hello")))
    s.save_tale("Story")
    base = s.presets.get("deepseek-v4")
    s.save_preset(dict(base, notes="mine"), replace_id="deepseek-v4")  # an edited built-in
    s.save_preset({"id": "own", "match": ["own"]})
    s.move_preset("own", -1)
    s.install_package(str(repo))
    s.new_chat(attach=False)
    run(collect(s.generate("send", "a chat")))
    s.new_chronicle("Saga")
    run(collect(s.generate("send", "plan")))

    assert snapshot(app) == before
    for f in ("config.json", ".env", "app_state.json", "tales/Story.json", "presets/deepseek-v4.json",
              "presets/own.json", "presets/_order.json", "chronicles/Saga.json"):
        assert (paths.root / f).is_file(), f
    assert any(paths.chats.glob("*.json")) and any(paths.logs.rglob("*.jsonl")) and any(paths.scripts.iterdir())


def test_copy_to_builtin_is_the_one_write_into_the_app_folder(tmp_path):
    app = tmp_path / "app"
    (app / "presets").mkdir(parents=True)
    (app / ".git").mkdir()
    paths = DataPaths(tmp_path / "data", app, "portable")
    prepare(paths)
    s = start_session(paths, client_factory=FakeClient)
    s.save_preset({"id": "tuned", "match": ["x"], "notes": "good"})
    s.copy_preset_to_builtin("tuned")
    assert json.loads((app / "presets" / "tuned.json").read_text(encoding="utf-8"))["notes"] == "good"
    assert "based_on_builtin" not in json.loads((app / "presets" / "tuned.json").read_text(encoding="utf-8"))
    assert s.presets_view()["sources"]["tuned"] == {"source": "edited built-in", "builtin_changed": False}
    s.delete_preset("tuned")
    assert s.presets_view()["sources"]["tuned"]["source"] == "built-in"


def test_the_connections_view_names_the_data_folder(tmp_path):
    from fastapi.testclient import TestClient

    from tale_buffet.server import create_app

    paths = DataPaths(tmp_path / "data", tmp_path / "app", "per-user")
    prepare(paths)
    s = start_session(paths, client_factory=FakeClient)
    r = TestClient(create_app(s)).get("/api/connections").json()
    assert r["data_folder"] == {"path": str(paths.root), "how": "per-user"}
