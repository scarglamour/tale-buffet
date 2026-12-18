"""Fixes from the code review, pass 2 (docs/plans/2026-12-05-review-pass-2.md):
one test per fix, each failing before it."""

import json

from fastapi.testclient import TestClient

from tale_buffet import formats
from tale_buffet.__main__ import LOCAL_HOSTS as MAIN_HOSTS  # the conftest adds "testserver" to server's only
from tale_buffet.server import WRITES, create_app

from test_builtin_packages import builtin  # noqa: F401 (a fixture)
from test_chronicle_chats import chronicle_session


# --------------------------------------------------------------------------- #
# Save compatibility: a chat's copy goes to its attached chronicle, which is
# the one checked for read-only (not the chronicle open before the copy)
# --------------------------------------------------------------------------- #


def _make_newer(s, name):
    path = s.chronicle_store.dir / f"{name}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = formats.CURRENT["chronicle"] + 1
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_chat_copy_into_a_newer_attached_chronicle_is_refused(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": second})
    s.new_chronicle("Other")  # the open chronicle is writable
    s.set_view("chat")
    path = _make_newer(s, "Deli nights")
    before = path.read_bytes()
    c = TestClient(create_app(s))
    r = c.post("/api/chat/copy", json={"field": "plot_essentials", "text": "Copied.",
                                       "guard": s.view()["chat"]["guard"]})
    assert r.status_code == 409 and "newer Tale Buffet" in r.json()["error"]
    assert path.read_bytes() == before


def test_chat_copy_is_not_refused_for_a_newer_chronicle_it_is_not_about(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": second})
    s.new_chronicle("Other")
    s.update_chronicle(title="Other")  # gets its file
    s.set_view("chat")
    _make_newer(s, s.chronicle_name)
    s.open_chronicle(s.chronicle_name, switch_view=False)
    assert s.chronicle.newer
    c = TestClient(create_app(s))
    r = c.post("/api/chat/copy", json={"field": "plot_essentials", "text": "Copied.",
                                       "guard": s.view()["chat"]["guard"]})
    assert r.status_code == 200, r.json()
    saved = json.loads((s.chronicle_store.dir / "Deli nights.json").read_text(encoding="utf-8"))
    assert "Copied." in json.dumps(saved)


# --------------------------------------------------------------------------- #
# Remove unused deletes only bare clones from `.cache`: `--packages` may name
# a folder whose `.cache` belongs to someone else (~ on Linux and macOS)
# --------------------------------------------------------------------------- #


def test_remove_unused_leaves_cache_folders_that_are_not_clones(tmp_path):
    from tale_buffet.packages import PackageStore

    home = tmp_path / "home"  # e.g. `--packages ~`
    foreign = home / ".cache" / "pip"
    (foreign / "objects").mkdir(parents=True)  # even one that looks a little like a clone
    (foreign / "wheels.db").write_text("x", encoding="utf-8")
    other = home / ".cache" / "fontconfig"
    other.mkdir()
    clone = home / ".cache" / "old-clone"
    (clone / "objects").mkdir(parents=True)
    (clone / "refs").mkdir()
    (clone / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    store = PackageStore(home)
    assert store.remove_unused_cache() == ["old-clone"]
    assert foreign.is_dir() and (foreign / "wheels.db").exists() and other.is_dir() and not clone.exists()


# --------------------------------------------------------------------------- #
# Untested paths from pass 1: JsonFileStore.load's write-back
# --------------------------------------------------------------------------- #


def _old_tale_with_code(tmp_path):
    from test_packages import tale_with_code

    (tmp_path / "tales").mkdir()
    old = tale_with_code().to_dict()  # written without a package store: code inside
    path = tmp_path / "tales" / "Old.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    return path


def test_load_keeps_working_when_the_write_back_fails(tmp_path, monkeypatch):
    from tale_buffet import storage
    from tale_buffet.packages import PackageStore
    from tale_buffet.storage import JsonFileStore
    from test_packages import CODE

    path = _old_tale_with_code(tmp_path)
    before = path.read_bytes()

    def fail(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "atomic_write_json", fail)
    files = JsonFileStore(tmp_path / "tales", packages=PackageStore(tmp_path / "pk"))
    tale = files.load("Old")
    assert tale.scripts.items[0].code() == CODE and tale.scripts.items[0].package is not None
    assert path.read_bytes() == before  # left as it was: tried again at the next load
    monkeypatch.undo()
    files.load("Old")
    assert "package" in json.loads(path.read_text(encoding="utf-8"))["scripts"]["items"][0]


def test_load_keeps_the_code_in_the_file_when_attach_fails(tmp_path, monkeypatch):
    from tale_buffet.packages import PackageStore
    from tale_buffet.storage import JsonFileStore
    from test_packages import CODE

    path = _old_tale_with_code(tmp_path)
    before = path.read_bytes()
    store = PackageStore(tmp_path / "pk")

    def fail(scripts):
        raise OSError("locked")

    monkeypatch.setattr(store, "attach", fail)
    tale = JsonFileStore(tmp_path / "tales", packages=store).load("Old")
    assert tale.scripts.items[0].code() == CODE and tale.scripts.items[0].package is None  # runs from the file
    assert path.read_bytes() == before


# --------------------------------------------------------------------------- #
# Untested paths from pass 1: __main__.main() argument handling
# --------------------------------------------------------------------------- #


def _run_main(monkeypatch, argv):
    """main() with `argv`, up to uvicorn.run: what it would serve."""
    import sys

    from tale_buffet import __main__ as entry

    seen = {}

    def fake_create_app(session, *, allowed_hosts=None):
        seen["session"], seen["hosts"] = session, allowed_hosts
        return "app"

    def fake_run(app, host, port, log_level):
        seen.update(app=app, host=host, port=port)

    monkeypatch.setattr(entry, "create_app", fake_create_app)
    monkeypatch.setattr(entry.uvicorn, "run", fake_run)
    monkeypatch.setattr(entry, "port_status", lambda host, port: "free")  # the real port may be in use
    monkeypatch.setattr(entry, "open_when_listening", lambda *a, **k: seen.setdefault("opened", a))
    monkeypatch.setattr(sys, "argv", ["tale_buffet", *argv])
    entry.main()
    return seen


def test_main_defaults_serve_on_localhost_only(tmp_path, monkeypatch, capsys):
    seen = _run_main(monkeypatch, ["--data", str(tmp_path / "d"), "--fresh"])
    assert seen["host"] == "127.0.0.1" and seen["port"] == 8000
    assert set(seen["hosts"]) == set(MAIN_HOSTS)
    assert (tmp_path / "d" / "tale-buffet-data.json").exists()
    out = capsys.readouterr().out
    assert f"Data folder: {tmp_path / 'd'} (--data)" in out


def test_main_host_port_and_allow_host(tmp_path, monkeypatch, capsys):
    seen = _run_main(monkeypatch, ["--data", str(tmp_path / "d"), "--fresh", "--host", "192.168.1.5",
                                   "--port", "8001", "--allow-host", "mybox", "--allow-host", "mybox.lan"])
    assert seen["host"] == "192.168.1.5" and seen["port"] == 8001
    assert set(seen["hosts"]) == {*MAIN_HOSTS, "mybox", "mybox.lan", "192.168.1.5"}
    seen = _run_main(monkeypatch, ["--data", str(tmp_path / "d"), "--fresh", "--host", "fe80::5"])
    assert "[fe80::5]" in seen["hosts"]
    seen = _run_main(monkeypatch, ["--data", str(tmp_path / "d"), "--fresh", "--host", "0.0.0.0"])
    assert set(seen["hosts"]) == set(MAIN_HOSTS)  # every interface, but only the local names
    assert "add --allow-host NAME" in capsys.readouterr().out


def test_main_refuses_a_folder_that_is_not_a_data_folder(tmp_path, monkeypatch):
    import pytest

    (tmp_path / "home").mkdir()
    (tmp_path / "home" / "letter.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        _run_main(monkeypatch, ["--data", str(tmp_path / "home")])
    assert "already holds other files" in str(e.value)
    assert sorted(p.name for p in (tmp_path / "home").iterdir()) == ["letter.txt"]


def test_main_open_and_fresh(tmp_path, monkeypatch):
    from tale_buffet.tale import Tale

    data = tmp_path / "d"
    _run_main(monkeypatch, ["--data", str(data), "--fresh"])  # creates the folder
    for title in ("First", "Second"):
        t = Tale(title=title)
        t.tree.append("user", "Hi", origin="input")
        (data / "tales").mkdir(exist_ok=True)
        (data / "tales" / f"{title}.json").write_text(json.dumps(t.to_dict()), encoding="utf-8")
    (data / "app_state.json").write_text(json.dumps({"last_tale": "Second"}), encoding="utf-8")
    assert _run_main(monkeypatch, ["--data", str(data)])["session"].tale_name == "Second"  # the last one used
    assert _run_main(monkeypatch, ["--data", str(data), "--open", "First"])["session"].tale_name == "First"
    assert _run_main(monkeypatch, ["--data", str(data), "--fresh"])["session"].tale_name is None


# --------------------------------------------------------------------------- #
# Settings › Data: a very long log retention ("keep forever") must not stop
# the app: the cutoff date would be before year 1
# --------------------------------------------------------------------------- #


def test_a_log_retention_longer_than_the_calendar_deletes_nothing_and_starts(tmp_path):
    from datetime import date

    from tale_buffet.__main__ import start_session
    from tale_buffet.logs import GenerationLog
    from tale_buffet.paths import DataPaths, app_dir, prepare
    from tale_buffet.settings import Settings

    log = GenerationLog(tmp_path / "logs")
    old = tmp_path / "logs" / "x" / "2001-01-01.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("{}\n", encoding="utf-8")
    log.keep_days = 1_000_000
    assert log.prune(today=date(2026, 12, 5)) == [] and old.exists()
    log.prune_daily(force=True)
    assert old.exists()

    paths = DataPaths(tmp_path / "d", app_dir(), "--data")
    prepare(paths)
    Settings(paths.settings).set("log_keep_days", 1_000_000)
    start_session(paths)  # starts


# --------------------------------------------------------------------------- #
# Keys: an error the server echoes the key in is redacted on its way to the
# page too (pass 1 redacted the Inspector record and the log line only)
# --------------------------------------------------------------------------- #


def test_an_error_echoing_the_key_reaches_the_page_redacted(tmp_path, monkeypatch):
    from tale_buffet.client import ApiError
    from test_logs import KEY, make
    from test_session import collect, run

    monkeypatch.setenv("TB_TEST_KEY", KEY)
    s, fake = make(tmp_path)
    fake.scripts.append(ApiError(f"HTTP 401: invalid key {KEY}", status=401))
    events = run(collect(s.generate("send", "go")))
    done = events[-1]
    assert done["type"] == "done" and done["status"] == "error" and "<redacted>" in done["error"]
    assert KEY not in json.dumps(events)


def test_connection_test_results_never_hold_the_key(tmp_path, monkeypatch):
    from tale_buffet.client import ApiError
    from test_logs import KEY, make
    from test_session import run

    monkeypatch.setenv("TB_TEST_KEY", KEY)
    s, fake = make(tmp_path)

    async def refuse():
        raise ApiError(f"HTTP 401: invalid key {KEY}", status=401)

    fake.list_models = refuse
    cid = next(iter(s.connections))
    result = run(s.test_connection(cid))
    assert result["ok"] is False and KEY not in json.dumps(result) and "<redacted>" in result["error"]


# --------------------------------------------------------------------------- #
# A model chosen for a fresh, empty tale is nothing to lose: opening another
# tale does not ask about unsaved changes (found by tests/page_smoke.py)
# --------------------------------------------------------------------------- #


def test_choosing_a_model_does_not_make_an_empty_tale_dirty(tmp_path):
    from test_session import collect, run
    from test_storage import make as make_stored

    for autosave in (True, False):
        s, _ = make_stored(tmp_path / str(autosave))
        s.set_autosave(autosave)
        s.configure(model="beta-7b")
        assert not s.dirty and s.tale_name is None
        run(collect(s.generate("send", "hi")))  # real content: with autosave it gets its file
        assert s.dirty is (not autosave)


# --------------------------------------------------------------------------- #
# The read-only check is plain ASGI inside LocalOnly: another site's POST is
# refused as such (403) before the document's read-only mark is looked at
# --------------------------------------------------------------------------- #


def test_read_only_refusal_sits_inside_local_only(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    _make_newer(s, s.chronicle_name)
    s.open_chronicle(s.chronicle_name)
    assert s.chronicle.newer
    c = TestClient(create_app(s))
    route = next(r for r, what in WRITES.items() if what == "chronicle")
    r = c.post(route, json={}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = c.post(route, json={})
    assert r.status_code == 409 and "newer Tale Buffet" in r.json()["error"]
    assert c.get("/api/state").status_code == 200


# --------------------------------------------------------------------------- #
# --packages, --config and --env follow the data folder's safety rule
# --------------------------------------------------------------------------- #


def test_packages_folder_must_be_new_empty_or_hold_packages(tmp_path, monkeypatch):
    import pytest

    data = ["--data", str(tmp_path / "d"), "--fresh"]
    home = tmp_path / "home"
    (home / ".cache" / "pip").mkdir(parents=True)
    (home / "letter.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        _run_main(monkeypatch, [*data, "--packages", str(home)])
    assert "already holds other files" in str(e.value)
    assert sorted(p.name for p in home.iterdir()) == [".cache", "letter.txt"]
    (tmp_path / "file").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, [*data, "--packages", str(tmp_path / "file")])

    empty = tmp_path / "empty"
    empty.mkdir()
    store = tmp_path / "store"
    (store / "demo" / "abc1234").mkdir(parents=True)
    (store / "demo" / "abc1234" / "package.json").write_text("{}", encoding="utf-8")
    clones = tmp_path / "clones"
    for d in ("objects", "refs"):
        (clones / ".cache" / "x" / d).mkdir(parents=True)
    (clones / ".cache" / "x" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    for ok in (tmp_path / "new", empty, store, clones):
        assert _run_main(monkeypatch, [*data, "--packages", str(ok)])["app"] == "app", ok


def test_config_file_must_be_new_or_a_config(tmp_path, monkeypatch):
    import pytest

    data = ["--data", str(tmp_path / "d"), "--fresh"]
    for name, text in (("notes.txt", "dear diary"), ("other.json", '{"name": "x"}'), ("list.json", "[]")):
        (tmp_path / name).write_text(text, encoding="utf-8")
        with pytest.raises(SystemExit) as e:
            _run_main(monkeypatch, [*data, "--config", str(tmp_path / name)])
        assert "--config" in str(e.value)
        assert (tmp_path / name).read_text(encoding="utf-8") == text
    with pytest.raises(SystemExit):
        _run_main(monkeypatch, [*data, "--config", str(tmp_path)])  # a folder
    (tmp_path / "config.json").write_text('{"version": 1, "connections": []}', encoding="utf-8")
    for ok in ("config.json", "missing.json"):
        assert _run_main(monkeypatch, [*data, "--config", str(tmp_path / ok)])["app"] == "app"


def test_env_file_must_be_new_or_hold_only_key_lines(tmp_path, monkeypatch):
    import pytest

    data = ["--data", str(tmp_path / "d"), "--fresh"]
    for var in ("TB_X_KEY", "TB_A_KEY", "TB_B_KEY"):  # removed again after the test
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)
    for name, raw in (("notes.txt", b"dear diary\n"), ("bad.env", b"TB_X_KEY=1\nnot a line\n"),
                      ("binary.env", b"\xff\xfe\x00junk")):
        (tmp_path / name).write_bytes(raw)
        with pytest.raises(SystemExit) as e:
            _run_main(monkeypatch, [*data, "--env", str(tmp_path / name)])
        assert "--env" in str(e.value) and (tmp_path / name).read_bytes() == raw
    (tmp_path / "keys.env").write_text("# keys\n\nexport TB_A_KEY=1\nTB_B_KEY = \"x y\"\n", encoding="utf-8")
    for ok in ("keys.env", "missing.env"):
        assert _run_main(monkeypatch, [*data, "--env", str(tmp_path / ok)])["app"] == "app"


# --------------------------------------------------------------------------- #
# The trimmed Lite fixture carries only the instruct and thinking settings
# --------------------------------------------------------------------------- #


def test_lite_fixture_keeps_only_instruct_and_thinking_settings():
    from pathlib import Path

    import pytest

    fixture = Path(__file__).parent / "fixtures" / "lite_reference.json"
    if not fixture.exists():  # trimmed from the user's own save: not in the public repo
        pytest.skip("lite_reference.json is a local fixture")
    ref = json.loads(fixture.read_text(encoding="utf-8"))
    thinking = {"thinking_action", "start_thinking_tag", "stop_thinking_tag", "strip_thinking_mode"}
    assert all(k.startswith("instruct_") or k in thinking for k in ref["savedsettings"])


# --------------------------------------------------------------------------- #
# Install… for a missing built-in package is refused on a read-only document,
# as Use package is (the code would load but never be saved)
# --------------------------------------------------------------------------- #


def test_install_missing_builtin_is_refused_on_a_read_only_tale(tmp_path, builtin):
    import shutil

    import pytest

    from tale_buffet.model import Script, Scripts
    from tale_buffet.packages import PackageStore
    from tale_buffet.session import SessionError
    from test_builtin_packages import COMMIT, offline
    from test_packages import session

    store = PackageStore(tmp_path / "scripts", http=offline(), builtin=builtin)
    s, _ = session(tmp_path, store)
    m = store.install_builtin("r-o", COMMIT)
    s.new_tale("Tale")
    s.tale.scripts = Scripts(items=[Script(id="s1", name="Lib")])
    s.tale.tree.append("user", "Hi", origin="input")
    s.use_package("s1", m.id, m.commit)
    name = s.tale_name
    s.new_tale("Other")
    shutil.rmtree(tmp_path / "scripts" / "r-o")
    path = s.store.dir / f"{name}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["version"] = formats.CURRENT["tale"] + 1
    path.write_text(json.dumps(data), encoding="utf-8")
    s.open_tale(name)
    assert s.tale.newer
    with pytest.raises(SessionError) as e:
        s.install_missing_builtin("s1")
    assert e.value.status == 409 and not (tmp_path / "scripts" / "r-o").exists()
    assert s.tale.scripts.items[0].missing
