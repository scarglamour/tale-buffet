"""The packaged Windows build (docs/plans/2026-12-18-packaged-build.md): the
version number, where a frozen build finds its files and its data folder,
/api/ping, the launch checks (already running, port taken), --self-test and
the third-party notices."""

from __future__ import annotations

import email.message
import importlib.metadata
import re
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tale_buffet import __main__ as entry
from tale_buffet import __version__
from tale_buffet.paths import (DataPaths, app_dir, migrate_legacy, resolve, resolve_here, resource,
                               resource_root)
from tale_buffet.server import create_app

from test_session import make_session

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import make_notices  # noqa: E402


# --------------------------------------------------------------------------- #
# The version
# --------------------------------------------------------------------------- #


def test_one_version_number():
    from packaging.version import Version

    # 1.0.0, or a release candidate 1.0.0-rcN (docs/RELEASE.md §1); the release workflow
    # checks that the tag is exactly "v" + __version__.
    assert re.fullmatch(r"\d+\.\d+\.\d+(-rc\d+)?", __version__)
    # pyproject.toml reads it (pip records the normalized form, 1.0.0rc1)
    assert Version(importlib.metadata.version("tale-buffet")) == Version(__version__)
    assert 'dynamic = ["version"]' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_version_option(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["tale_buffet", "--version"])
    with pytest.raises(SystemExit) as e:
        entry.main()
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"Tale Buffet {__version__}"


# --------------------------------------------------------------------------- #
# Frozen mode: resources from the internal folder, data beside the exe
# --------------------------------------------------------------------------- #


def test_resource_root_in_a_clone_and_a_frozen_build(tmp_path):
    assert resource_root(frozen=False) == ROOT
    assert (resource("tale_buffet", "static") / "index.html").is_file()
    internal = tmp_path / "_internal"
    assert resource_root(frozen=True, meipass=str(internal)) == internal.resolve()


def _frozen(monkeypatch, tmp_path):
    """This process as a packaged build in tmp_path/app (Tale Buffet.exe, _internal/)."""
    app = tmp_path / "app"
    (app / "_internal").mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(app / "_internal"), raising=False)
    monkeypatch.setattr(sys, "executable", str(app / "Tale Buffet.exe"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    return app


def test_frozen_build_reads_resources_inside_and_looks_for_data_beside_the_exe(tmp_path, monkeypatch):
    app = _frozen(monkeypatch, tmp_path)
    paths = resolve_here(None)
    assert paths.app == app.resolve() and paths.frozen
    assert paths.builtin_presets == (app / "_internal" / "presets").resolve()
    assert paths.builtin_scripts == (app / "_internal" / "builtin_scripts").resolve()
    assert paths.samples == (app / "_internal" / "samples").resolve()
    if sys.platform.startswith("win"):
        assert paths.how == "per-user" and paths.root == tmp_path / "roaming" / "Tale Buffet"
    (app / "data").mkdir()
    paths = resolve_here(None)
    assert paths.how == "portable" and paths.root == app.resolve() / "data"


def test_frozen_build_skips_the_legacy_move_and_copy_to_builtin(tmp_path):
    app = tmp_path / "app"
    (app / "tales").mkdir(parents=True)  # looks like data from before the data folder
    (app / ".git").mkdir()
    env, home = {"APPDATA": str(tmp_path / "roaming")}, tmp_path
    clone = resolve(None, app, env=env, platform="win32", home=home, cwd=tmp_path)
    assert clone.how == "portable" and clone.is_git_checkout  # a clone moves it into data/
    frozen = resolve(None, app, env=env, platform="win32", home=home, cwd=tmp_path, frozen=True,
                     resources=app / "_internal")
    assert frozen.how == "per-user" and not frozen.is_git_checkout
    frozen.root.mkdir(parents=True)
    assert migrate_legacy(frozen) == [] and (app / "tales").is_dir()


def test_unfrozen_paths_are_unchanged(tmp_path):
    paths = DataPaths(tmp_path / "d", tmp_path / "app", "--data")
    assert paths.builtin_presets == tmp_path / "app" / "presets"
    assert paths.samples == tmp_path / "app" / "samples"
    assert app_dir(frozen=False) == ROOT


# --------------------------------------------------------------------------- #
# /api/ping
# --------------------------------------------------------------------------- #


def test_ping_names_the_app_and_its_version(tmp_path):
    s, _ = make_session()
    c = TestClient(create_app(s, allowed_hosts=("127.0.0.1",)), base_url="http://127.0.0.1:8000")
    assert c.get("/api/ping").json() == {"app": "tale-buffet", "version": __version__}
    assert c.post("/api/ping").status_code == 405  # GET only
    other = TestClient(create_app(s, allowed_hosts=("127.0.0.1",)), base_url="http://evil.example:8000")
    assert other.get("/api/ping").status_code == 403  # Local only
    assert c.get("/api/connections").json()["version"] == __version__  # Settings › Data


# --------------------------------------------------------------------------- #
# Launch: already running, port taken, opening the page, the banner
# --------------------------------------------------------------------------- #


def _launch(monkeypatch, argv, *, in_use, answer):
    seen: dict = {"opened": [], "served": False}
    monkeypatch.setattr(entry, "port_in_use", lambda host, port: in_use)
    monkeypatch.setattr(entry, "ping", lambda url: (seen.setdefault("asked", url), answer)[1])
    monkeypatch.setattr(entry, "open_page", seen["opened"].append)
    monkeypatch.setattr(entry, "open_when_listening", lambda host, port, url: seen["opened"].append(url))
    monkeypatch.setattr(entry, "create_app", lambda session, allowed_hosts=None: "app")
    monkeypatch.setattr(entry.uvicorn, "run", lambda *a, **k: seen.update(served=True))
    monkeypatch.setattr(sys, "argv", ["tale_buffet", *argv])
    entry.main()
    return seen


def test_a_second_start_opens_the_running_one(tmp_path, monkeypatch, capsys):
    seen = _launch(monkeypatch, ["--data", str(tmp_path / "d"), "--port", "8123"], in_use=True,
                   answer={"app": "tale-buffet", "version": "1.0.0"})
    assert seen["asked"] == "http://127.0.0.1:8123/"
    assert seen["opened"] == ["http://127.0.0.1:8123/"] and not seen["served"]
    assert "already running" in capsys.readouterr().out
    assert not (tmp_path / "d").exists()  # nothing prepared


@pytest.mark.parametrize("answer", [None, {"app": "something-else"}])
def test_a_port_held_by_another_program_stops_with_the_port_message(tmp_path, monkeypatch, answer):
    with pytest.raises(SystemExit) as e:
        _launch(monkeypatch, ["--data", str(tmp_path / "d"), "--port", "8123"], in_use=True, answer=answer)
    assert str(e.value) == "Port 8123 is used by another program. Start with --port <other number>."


def test_a_free_port_serves_and_opens_the_page_unless_no_browser(tmp_path, monkeypatch, capsys):
    seen = _launch(monkeypatch, ["--data", str(tmp_path / "d"), "--fresh"], in_use=False, answer=None)
    assert seen["served"] and seen["opened"] == ["http://127.0.0.1:8000/"]
    assert f"Tale Buffet {__version__} on http://127.0.0.1:8000" in capsys.readouterr().out
    seen = _launch(monkeypatch, ["--data", str(tmp_path / "d"), "--fresh", "--no-browser"], in_use=False, answer=None)
    assert seen["served"] and seen["opened"] == []


def test_frozen_errors_wait_for_enter_and_show_the_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(entry, "setup_console", lambda: None)
    monkeypatch.setattr(entry, "stdin_is_console", lambda: True)
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt="": asked.append(prompt) or "")
    with pytest.raises(SystemExit) as e:
        _launch(monkeypatch, ["--port", "8123"], in_use=True, answer=None)
    assert e.value.code == 1
    assert "Port 8123 is used by another program" in capsys.readouterr().err
    assert asked == ["Press Enter to close this window."]


def test_the_frozen_banner_says_where_the_data_is(tmp_path):
    url = "http://127.0.0.1:8000/"
    per_user = entry.banner(DataPaths(tmp_path / "Tale Buffet", tmp_path, "per-user"), url)
    assert per_user.splitlines()[:3] == [f"Tale Buffet {__version__}", f"Open in your browser: {url}",
                                         f"Your data: {tmp_path / 'Tale Buffet'}"]
    assert 'create a folder named "data" beside Tale Buffet.exe' in per_user
    assert per_user.endswith("Close this window to stop Tale Buffet.")
    assert "(portable: kept in the data folder next to Tale Buffet.exe)" in entry.banner(
        DataPaths(tmp_path / "data", tmp_path, "portable"), url)
    assert "(set with --data)" in entry.banner(DataPaths(tmp_path / "x", tmp_path, "--data"), url)


def test_page_url():
    assert entry.page_url("127.0.0.1", 8000) == "http://127.0.0.1:8000/"
    assert entry.page_url("0.0.0.0", 8001) == "http://127.0.0.1:8001/"
    assert entry.page_url("::1", 8000) == "http://[::1]:8000/"


# --------------------------------------------------------------------------- #
# --self-test
# --------------------------------------------------------------------------- #


def test_self_test_passes_from_a_clone(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["tale_buffet", "--self-test"])
    entry.main()
    assert capsys.readouterr().out.strip() == f"self-test OK (Tale Buffet {__version__})"


def test_self_test_names_what_failed(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(entry, "resource", lambda *parts: tmp_path.joinpath(*parts))  # an empty build
    monkeypatch.setattr(sys, "argv", ["tale_buffet", "--self-test"])
    with pytest.raises(SystemExit) as e:
        entry.main()
    assert e.value.code == 1
    out = capsys.readouterr().out
    assert "self-test FAILED: built-in presets" in out and "self-test FAILED: page" in out


# --------------------------------------------------------------------------- #
# THIRD_PARTY_NOTICES.txt
# --------------------------------------------------------------------------- #


class FakeDist:
    def __init__(self, name, version="1.0", license_="MIT", files=None):
        self.metadata = email.message.Message()
        self.metadata["Name"] = name
        if license_:
            self.metadata["License-Expression"] = license_
        self.version = version
        self._files = files or {}
        self.files = [f"{name}-{version}.dist-info/{n}" for n in self._files] + [f"{name}/__init__.py"]

    def read_text(self, name):
        return self._files.get(name)


def test_notices_fail_for_a_distribution_without_a_license_file(tmp_path):
    lic = tmp_path / "LICENSE.txt"
    lic.write_text("PSF", encoding="utf-8")
    dists = [FakeDist("good", files={"licenses/LICENSE": "MIT text"}), FakeDist("bare", files={"METADATA": "x"})]
    with pytest.raises(make_notices.NoticesError, match="bare"):
        make_notices.notices(dists, version="1.0.0", python_license_path=lic)


def test_notices_carry_every_license_text_and_certifis_source(tmp_path):
    lic = tmp_path / "LICENSE.txt"
    lic.write_text("PYTHON SOFTWARE FOUNDATION LICENSE", encoding="utf-8")
    dists = [FakeDist("certifi", license_="MPL-2.0", files={"licenses/LICENSE": "Mozilla Public License"}),
             FakeDist("thing", license_=None, files={"LICENSE": "MIT License\n\nPermission…", "NOTICE": "n"})]
    text = make_notices.notices(dists, version="1.0.0", python_license_path=lic)
    assert "github.com/certifi/python-certifi" in text
    assert "- thing 1.0: MIT License" in text
    for part in ("Mozilla Public License", "Permission…", "PYTHON SOFTWARE FOUNDATION LICENSE",
                 "SIL OPEN FONT LICENSE", "PyInstaller's bootloader", "builtin_scripts/inner-self-scarglamour"):
        assert part in text


def test_the_runtime_closure_covers_the_known_dependencies():
    """BACKLOG's Licenses line: a dependency listed there missing here means the walk is wrong."""
    names = {make_notices.canonicalize_name(d.metadata["Name"]) for d in make_notices.runtime_closure()}
    assert {"httpx", "fastapi", "uvicorn", "quickjs-ng", "starlette", "pydantic", "pydantic-core", "anyio", "h11",
            "httpcore", "idna", "certifi", "click", "typing-extensions", "annotated-types"} <= names
    assert "pytest" not in names and "pyinstaller" not in names and "tale-buffet" not in names
