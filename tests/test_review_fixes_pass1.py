"""Review pass 1, the remaining fixes (docs/plans/2026-11-30-review-fixes.md):
request size limits, API key variable names, Remove unused racing an install,
the log-folder migration note and old cache clones."""

import asyncio
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from tale_buffet import packages, server
from tale_buffet.__main__ import start_session
from tale_buffet.logs import GenerationLog
from tale_buffet.client import ApiClient, ApiError
from tale_buffet.config import ConnectionProfile, key_env_allowed, key_env_name, load_connections
from tale_buffet.packages import PackageError, PackageStore
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError

from test_packages import LIBRARY, INPUT, github_mock, make_repo, needs_git
from test_connections_files import make
from test_data_folder import portable
from test_session import FakeClient, make_session, run

APP = "http://127.0.0.1:8000"


# --------------------------------------------------------------------------- #
# 1. Request size limits
# --------------------------------------------------------------------------- #


@pytest.fixture
def small_limit(monkeypatch):
    monkeypatch.setattr(server, "MAX_BODY_BYTES", 1000)


def _append_body(n):
    return json.dumps({"field": "plot_essentials", "text": "x" * n}).encode()


@pytest.mark.parametrize("chunked", [False, True])
def test_an_oversized_body_gets_413_and_changes_nothing(small_limit, chunked):
    s, _ = make_session()
    before = s.tale.context.plot_essentials
    c = TestClient(create_app(s), base_url=APP)
    body = _append_body(5000)
    content = iter([body[i:i + 300] for i in range(0, len(body), 300)]) if chunked else body
    r = c.post("/api/context/append", content=content, headers={"Content-Type": "application/json"})
    assert r.status_code == 413
    assert "larger than 100 MB" in r.json()["error"]
    assert s.tale.context.plot_essentials == before


def test_a_body_under_the_limit_still_goes_through(small_limit):
    s, _ = make_session()
    c = TestClient(create_app(s), base_url=APP)
    r = c.post("/api/context/append", content=iter([_append_body(100)]),
               headers={"Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    assert "x" * 100 in s.tale.context.plot_essentials


def test_a_declared_length_over_the_limit_is_refused_before_reading(small_limit):
    s, _ = make_session()
    c = TestClient(create_app(s), base_url=APP)
    r = c.post("/api/context/append", content=_append_body(10),
               headers={"Content-Type": "application/json", "Content-Length": "999999"})
    assert r.status_code == 413


def test_an_oversized_github_file_refuses_the_install(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, "MAX_FILE_BYTES", 1000)
    files = {"Scripts/Library.js": LIBRARY + "//" + "x" * 2000, "Scripts/Input.js": INPUT}
    store = PackageStore(tmp_path / "pk", http=github_mock(files))
    with pytest.raises(PackageError, match=r"Scripts/Library\.js is .* MB.*nothing was installed"):
        store.install("https://github.com/o/r", "main")
    assert store.list() == [] and not any(p.is_file() for p in tmp_path.rglob("*"))


def test_an_oversized_github_file_without_a_length_is_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, "MAX_FILE_BYTES", 1000)
    big = (LIBRARY + "//" + "x" * 2000).encode()

    def handler(request):
        if "raw.githubusercontent.com" in str(request.url) and str(request.url).endswith("Library.js"):
            return httpx.Response(200, content=iter([big[:600], big[600:]]))  # streamed: no Content-Length
        return github_mock({"Scripts/Library.js": "", "Scripts/Input.js": INPUT})._transport.handle_request(request)

    store = PackageStore(tmp_path / "pk", http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(PackageError, match="nothing was installed"):
        store.install("https://github.com/o/r", "main")
    assert store.list() == []


@needs_git
def test_an_oversized_file_in_a_local_clone_refuses_the_install(tmp_path, monkeypatch):
    monkeypatch.setattr(packages, "MAX_FILE_BYTES", 1000)
    repo = make_repo(tmp_path, {"src/library.js": LIBRARY + "//" + "x" * 2000, "src/input.js": INPUT})
    store = PackageStore(tmp_path / "pk")
    with pytest.raises(PackageError, match=r"src/library\.js is .*nothing was installed"):
        store.install(str(repo))
    assert store.list() == [] and not (tmp_path / "pk").exists()


# --------------------------------------------------------------------------- #
# 2. API key variable names
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["PATH", "PYTHONPATH", "path_api_key", "MY-KEY", "MY_KEY_X", "_API_KEY",
                                  "1_API_KEY", "MY KEY", "ÄPFEL_API_KEY"])
def test_names_that_cannot_hold_a_key(tmp_path, name):
    assert not key_env_allowed(name)
    s = make(tmp_path)
    with pytest.raises(SessionError, match="must be upper-case letters, digits and _"):
        run(s.save_connection({"id": "mine", "base_url": "http://x/v1", "api_key_env": name}))
    assert "mine" not in s.connections and not (tmp_path / "config.json").exists()


@pytest.mark.parametrize("name", ["FEATHERLESS_API_KEY", "MY_KEY", "GITHUB_TOKEN", "A1_B2_KEY", "X_API_KEY"])
def test_names_that_can_hold_a_key(tmp_path, name):
    assert key_env_allowed(name)
    s = make(tmp_path)
    run(s.save_connection({"id": "mine", "base_url": "http://x/v1", "api_key_env": name}))
    assert s.connections["mine"].api_key_env == name


@pytest.mark.parametrize("cid, name", [("lm-studio", "LM_STUDIO_API_KEY"), ("my_box-2", "MY_BOX_2_API_KEY"),
                                       ("9router", "CONN_9ROUTER_API_KEY")])
def test_the_automatic_name_always_fits(cid, name):
    assert key_env_name(cid) == name and key_env_allowed(name)


def test_setting_a_key_on_a_new_connection_uses_the_automatic_name(tmp_path, monkeypatch):
    monkeypatch.delenv("MY_BOX_API_KEY", raising=False)
    s = make(tmp_path)
    run(s.save_connection({"id": "my-box", "base_url": "http://x/v1"}))
    run(s.set_api_key("my-box", "sk-123"))
    assert s.connections["my-box"].api_key_env == "MY_BOX_API_KEY" and os.environ["MY_BOX_API_KEY"] == "sk-123"
    monkeypatch.delenv("MY_BOX_API_KEY")


def test_a_loaded_profile_with_a_bad_name_never_sends_the_variable(tmp_path, monkeypatch):
    """A hand-edited config.json: the profile loads, its key is not read, and
    neither a request nor Test sends the variable's value."""
    monkeypatch.setenv("PATH", os.environ.get("PATH", "") or "/secret-path")
    (tmp_path / "config.json").write_text(json.dumps({"connections": [
        {"id": "odd", "name": "Odd", "base_url": "http://odd.example/v1", "api_key_env": "PATH"}]}), encoding="utf-8")
    [profile] = load_connections(tmp_path / "config.json")
    assert profile.api_key() is None
    assert profile.key_env_problem == "Key variable name not allowed: rename it (PATH)"

    seen = []

    def handler(request):
        seen.append(dict(request.headers))
        return httpx.Response(200, json={"data": [{"id": "m"}]})

    client = ApiClient(profile, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(ApiError, match="Key variable name not allowed"):
        asyncio.run(client.list_models())
    with pytest.raises(ApiError, match="Key variable name not allowed"):
        client.headers()
    assert seen == []
    assert os.environ["PATH"] not in client.curl("chat/completions", {"model": "m"})

    s = Session([profile], client_factory=lambda p: ApiClient(
        p, http=httpx.AsyncClient(transport=httpx.MockTransport(handler))), config_path=tmp_path / "config.json",
        env_path=tmp_path / ".env")
    r = run(s.test_connection("odd"))
    assert r == {"ok": False, "error": "Odd: Key variable name not allowed: rename it (PATH)"} and seen == []
    [view] = s.connections_view()
    assert view["key_env_problem"] and view["key_set"] is False
    # Setting a key would overwrite PATH: refused, and .env is not written.
    with pytest.raises(SessionError, match="Key variable name not allowed"):
        run(s.set_api_key("odd", "sk-1"))
    assert not (tmp_path / ".env").exists()
    # Saving it again with the bad name is refused too; with a good one it works.
    with pytest.raises(SessionError, match="cannot hold an API key"):
        run(s.save_connection({**profile.to_dict()}, replace_id="odd"))
    run(s.save_connection({**profile.to_dict(), "api_key_env": "ODD_API_KEY"}, replace_id="odd"))
    assert s.connections["odd"].key_env_problem is None


# --------------------------------------------------------------------------- #
# 3. Remove unused racing an install
# --------------------------------------------------------------------------- #


def _fake_package(root, pid, commit, *, broken=False):
    d = root / pid / commit
    d.mkdir(parents=True)
    (d / "package.json").write_text("{not json" if broken else json.dumps(
        {"id": pid, "name": pid, "source": {"type": "snapshot", "commit": commit}, "hooks": {}, "sha256": "x"}),
        encoding="utf-8")
    return d


def test_removal_leaves_a_folder_an_install_has_just_filled(tmp_path, monkeypatch):
    store = PackageStore(tmp_path / "scripts")
    d = _fake_package(store.root, "pkg", "a" * 12)
    real_rmdir = packages.Path.rmdir

    def install_in_between(self, *a, **kw):
        if self == d.parent:  # an install's thread creates its commit folder right now
            (self / ("b" * 12)).mkdir()
        return real_rmdir(self, *a, **kw)

    monkeypatch.setattr(packages.Path, "rmdir", install_in_between)
    store.remove("pkg", "a" * 12)  # no OSError
    assert not d.exists() and (d.parent / ("b" * 12)).is_dir()


def test_an_empty_package_folder_is_still_removed(tmp_path):
    store = PackageStore(tmp_path / "scripts")
    d = _fake_package(store.root, "pkg", "a" * 12)
    store.remove("pkg", "a" * 12)
    assert not d.parent.exists()


def test_list_reports_only_its_own_errors(tmp_path):
    one, two = PackageStore(tmp_path / "one"), PackageStore(tmp_path / "two")
    _fake_package(one.root, "bad-one", "1" * 12, broken=True)
    _fake_package(two.root, "bad-two", "2" * 12, broken=True)
    _fake_package(two.root, "good", "3" * 12)
    assert one.list() == [] and [m.id for m in two.list()] == ["good"]
    key_one, key_two = os.path.join("bad-one", "1" * 12), os.path.join("bad-two", "2" * 12)
    assert list(one.errors) == [key_one] and list(two.errors) == [key_two]
    first = one.errors
    one.list()
    assert list(first) == [key_one] and one.errors is not first  # a new dict each time, never one being filled


# --------------------------------------------------------------------------- #
# 4. The log-folder migration note
# --------------------------------------------------------------------------- #


def test_a_log_folder_left_by_the_suffix_migration_gets_a_note(tmp_path):
    old, new = tmp_path / "Deli~adventure", tmp_path / "Deli~tale"
    old.mkdir()
    new.mkdir()
    (old / "a.jsonl").write_text("old\n", encoding="utf-8")
    (new / "b.jsonl").write_text("new\n", encoding="utf-8")
    notes = []
    assert GenerationLog(tmp_path).migrate_suffixes(notes) == []
    assert len(notes) == 1 and str(old) in notes[0] and str(new) in notes[0]
    assert sorted(p.name for p in old.iterdir()) == ["a.jsonl"] and sorted(p.name for p in new.iterdir()) == ["b.jsonl"]


def test_the_note_reaches_the_startup_notes(tmp_path):
    app = tmp_path / "app"
    (app / "logs" / "x~adventure").mkdir(parents=True)
    (app / "logs" / "x~tale").mkdir(parents=True)
    paths = portable(app)
    session = start_session(paths, client_factory=FakeClient)
    [note] = session.startup_notes
    assert "x~adventure" in note and "x~tale" in note
    assert (paths.logs / "x~adventure").is_dir() and (paths.logs / "x~tale").is_dir()


# --------------------------------------------------------------------------- #
# 5. Old cache clones
# --------------------------------------------------------------------------- #

URL = "https://git.example.org/group/project.git"


def _git_package(root, pid, commit, url):
    d = root / pid / commit
    d.mkdir(parents=True)
    (d / "package.json").write_text(json.dumps(
        {"id": pid, "name": pid, "source": {"type": "git", "url": url, "ref": "", "commit": commit},
         "hooks": {}, "sha256": "x"}), encoding="utf-8")


def test_remove_unused_clears_cache_clones_no_package_uses(tmp_path):
    store = PackageStore(tmp_path / "scripts")
    _git_package(store.root, "project", "a" * 40, URL)
    cache = store.root / ".cache"
    current = cache / packages.cache_name(URL)
    old_style = cache / packages.slug(URL)  # named by the slug alone, before 5efd7a5
    unknown = cache / "something-else"
    for d in (current, old_style, unknown):
        (d / "objects").mkdir(parents=True)
        (d / "refs").mkdir()
        (d / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert sorted(store.remove_unused_cache()) == sorted([old_style.name, unknown.name])
    assert current.is_dir() and not old_style.exists() and not unknown.exists()


def test_a_clone_a_lookup_is_using_is_kept(tmp_path):
    store = PackageStore(tmp_path / "scripts")
    other = "https://git.example.org/group/other.git"
    busy = store.root / ".cache" / packages.cache_name(other)
    (busy / "objects").mkdir(parents=True)
    (busy / "refs").mkdir()
    (busy / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    store.source = lambda location: None  # stands in for the clone being fetched
    with store._using(other):
        assert store.remove_unused_cache() == []
    assert store.remove_unused_cache() == [busy.name]


def _bare(d):
    """The shape of a bare clone (HEAD, objects/, refs/): only such folders are removed."""
    (d / "objects").mkdir(parents=True)
    (d / "refs").mkdir()
    (d / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")


@needs_git
def test_the_packages_dialog_counts_the_clones_removed(tmp_path):
    from test_packages import session as package_session
    s, _ = package_session(tmp_path)
    _bare(s.packages.root / ".cache" / "old-slug-only")
    c = TestClient(create_app(s), base_url=APP)
    r = c.post("/api/packages/remove", json={"refs": None}).json()
    assert r["removed"] == [] and r["cache_removed"] == 1
    _bare(s.packages.root / ".cache" / "old-slug-only")
    r = c.post("/api/packages/remove", json={"refs": [{"id": "x", "commit": "a" * 40}]}).json()
    assert r["cache_removed"] == 0 and (s.packages.root / ".cache" / "old-slug-only").is_dir()  # Remove (one) only
