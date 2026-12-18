"""Adventures are tales (docs/plans/2026-11-22-rename-tales.md): what was
saved under the old names keeps working."""

import json

import pytest

from tale_buffet.appstate import AppState
from tale_buffet.logs import GenerationLog
from tale_buffet.model import ModelError
from tale_buffet.session import LIBRARY_VERSION
from tale_buffet.storage import JsonFileStore, migrate_folder, migrate_packages_folder
from tale_buffet.tale import Tale

import test_appstate
from test_branches_library import make as make_library_session


# --------------------------------------------------------------------------- #
# Data folder
# --------------------------------------------------------------------------- #


def test_only_the_old_folder_is_renamed(tmp_path):
    (tmp_path / "adventures").mkdir()
    (tmp_path / "adventures" / "Deli.json").write_text(json.dumps(Tale(title="Deli").to_dict()), encoding="utf-8")
    assert migrate_folder(tmp_path / "adventures", tmp_path / "tales") is None
    assert not (tmp_path / "adventures").exists()
    assert JsonFileStore(tmp_path / "tales").load("Deli").title == "Deli"


def test_both_folders_use_tales_and_warn(tmp_path):
    (tmp_path / "adventures").mkdir()
    (tmp_path / "adventures" / "Old.json").write_text("{}", encoding="utf-8")
    (tmp_path / "tales").mkdir()
    warning = migrate_folder(tmp_path / "adventures", tmp_path / "tales")
    assert warning and "adventures" in warning
    assert (tmp_path / "adventures" / "Old.json").exists() and not (tmp_path / "tales" / "Old.json").exists()


def test_neither_folder_tales_is_created_on_first_save(tmp_path):
    assert migrate_folder(tmp_path / "adventures", tmp_path / "tales") is None
    assert not (tmp_path / "tales").exists()
    JsonFileStore(tmp_path / "tales").save("Deli", Tale(title="Deli"))
    assert (tmp_path / "tales" / "Deli.json").exists()


# --------------------------------------------------------------------------- #
# Script packages: script_packages/ -> scripts/ (docs/plans/2026-11-22-folder-tidy.md)
# --------------------------------------------------------------------------- #


def _package(root):
    (root / "toolbox" / "abc123").mkdir(parents=True)
    (root / "toolbox" / "abc123" / "package.json").write_text("{}", encoding="utf-8")


def test_only_the_old_packages_folder_is_renamed(tmp_path):
    _package(tmp_path / "script_packages")
    assert migrate_packages_folder(tmp_path / "script_packages", tmp_path / "scripts") is None
    assert (tmp_path / "scripts" / "toolbox" / "abc123" / "package.json").exists()
    assert not (tmp_path / "script_packages").exists()


def test_an_empty_scripts_folder_does_not_block_the_move(tmp_path):
    _package(tmp_path / "script_packages")
    (tmp_path / "scripts").mkdir()  # left behind by git when smoke.py moved
    assert migrate_packages_folder(tmp_path / "script_packages", tmp_path / "scripts") is None
    assert (tmp_path / "scripts" / "toolbox").is_dir() and not (tmp_path / "script_packages").exists()


def test_both_packages_folders_use_scripts_and_warn(tmp_path):
    _package(tmp_path / "script_packages")
    _package(tmp_path / "scripts")
    warning = migrate_packages_folder(tmp_path / "script_packages", tmp_path / "scripts")
    assert warning and "script_packages" in warning
    assert (tmp_path / "script_packages" / "toolbox").is_dir()


def test_pytest_does_not_collect_the_smoke_test():
    import subprocess
    import sys
    out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "tests/"],
                         capture_output=True, text=True).stdout
    assert "smoke.py" not in out


# --------------------------------------------------------------------------- #
# Logs
# --------------------------------------------------------------------------- #


def test_adventure_suffix_log_folders_become_tale(tmp_path):
    (tmp_path / "chats~adventure").mkdir()
    (tmp_path / "_unsaved~adventure").mkdir()
    (tmp_path / "_unsaved~tale").mkdir()  # already there: left alone
    moved = GenerationLog(tmp_path).migrate_suffixes()
    assert moved == ["chats~tale"]
    assert (tmp_path / "chats~tale").is_dir() and (tmp_path / "_unsaved~adventure").is_dir()


def test_chronicles_is_a_reserved_log_name(tmp_path):
    log = GenerationLog(tmp_path)
    assert log.path_for("Chronicles").parent.name == "Chronicles~tale"
    assert log.path_for("Chats").parent.name == "Chats~tale"


# --------------------------------------------------------------------------- #
# Library export / import
# --------------------------------------------------------------------------- #


def test_library_version_1_with_adventures_imports(tmp_path):
    s, _ = make_library_session(tmp_path)
    lib = {"format": "tale-buffet-library", "version": 1,
           "adventures": {"Deli": Tale(title="Deli").to_dict()}, "chats": {}}
    report = s.import_library(lib)
    assert report["added"] == ["tale Deli"] and s.store.load("Deli").title == "Deli"


def test_library_export_writes_tales_and_round_trips(tmp_path):
    s, _ = make_library_session(tmp_path)
    s.store.save("Deli", Tale(title="Deli"))
    lib = s.export_library()
    assert lib["version"] == LIBRARY_VERSION == 3 and "Deli" in lib["tales"] and "adventures" not in lib
    t, _ = make_library_session(tmp_path / "other")
    assert t.import_library(lib)["added"] == ["tale Deli"]
    assert t.import_library(lib)["identical"] == ["tale Deli"]


# --------------------------------------------------------------------------- #
# app_state.json
# --------------------------------------------------------------------------- #


def test_old_app_state_keys_reopen_the_last_tale_and_are_rewritten(tmp_path):
    s = test_appstate.make(tmp_path)
    s.tale.title = "Deli"
    s.save_tale("Deli")
    path = tmp_path / "app_state.json"
    path.write_text(json.dumps({"last_adventure": "Deli", "model": "m"}), encoding="utf-8")
    t = test_appstate.make(tmp_path)
    t.restore_last()
    assert t.tale_name == "Deli"
    assert json.loads(path.read_text(encoding="utf-8")) == {"model": "m", "last_tale": "Deli"}


# --------------------------------------------------------------------------- #
# Tale files
# --------------------------------------------------------------------------- #


def test_a_file_without_kind_loads_and_saving_writes_kind():
    d = Tale(title="Old").to_dict()
    del d["kind"]
    tale = Tale.from_dict(d)
    assert tale.title == "Old" and tale.to_dict()["kind"] == "tale"


def test_another_kind_is_not_a_tale():
    with pytest.raises(ModelError, match="not a tale"):
        Tale.from_dict({**Tale().to_dict(), "kind": "chat"})
