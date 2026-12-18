"""Script packages: shared, pinned script code (section 18,
docs/plans/2026-11-20-script-packages.md). No network: GitHub is a mock
transport, local clones are temporary git repositories."""

import json
import shutil
import subprocess

import httpx
import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.model import ModelError, PackageRef, Script, Scripts
from tale_buffet.packages import (
    GitHubSource,
    PackageError,
    PackageStore,
    code_hash,
    guess_hooks,
    source_for,
    standard_stub,
)
from tale_buffet.sandbox import QuickJSEngine
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import JsonFileStore

from test_session import PROFILE, FakeClient, collect, run

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
ENGINE = QuickJSEngine()

LIBRARY = "function Lib(hook) { state.runs = (state.runs ?? 0) + 1; state.last = hook; }\n"
INPUT = 'Lib("input");\nconst modifier = (text) => {\n  return { text: text + " [in]" };\n};\nmodifier(text);\n'
OUTPUT = 'Lib("output");\nconst modifier = (text) => {\n  return { text: text + " [out]" };\n};\nmodifier(text);\n'
CODE = {"library": LIBRARY, "input": INPUT, "context": "", "output": OUTPUT}


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def make_repo(tmp_path, files=None, name="lib-repo"):
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "t@example.invalid")
    git(repo, "config", "user.name", "T")
    git(repo, "config", "core.autocrlf", "false")
    for path, text in (files or {"src/library.js": LIBRARY, "src/input.js": INPUT, "src/output.js": OUTPUT,
                                  "LICENSE": "MIT", "assets/pic.txt": "x"}).items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8", newline="")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "first")
    return repo


def commit_change(repo, path, text, message="change"):
    (repo / path).write_text(text, encoding="utf-8", newline="")
    git(repo, "commit", "-q", "-am", message)


def head(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()


def session(tmp_path, packages=None):
    packages = packages or PackageStore(tmp_path / "scripts")
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, store=JsonFileStore(tmp_path / "tales", packages=packages),
                packages=packages)
    s.configure(model="alpha-7b")
    s.script_engine = ENGINE
    return s, fake


def raw(tmp_path, name):
    return json.loads((tmp_path / "tales" / f"{name}.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Pure parts
# --------------------------------------------------------------------------- #


def test_code_hash_ignores_line_endings_and_trailing_space_only():
    assert code_hash(CODE) == code_hash({**CODE, "library": LIBRARY.replace("\n", "\r\n") + "\n\n"})
    assert code_hash(CODE) != code_hash({**CODE, "library": LIBRARY + "x"})
    assert code_hash(CODE) != code_hash({**CODE, "input": CODE["output"], "output": CODE["input"]})  # hooks are kept apart


def test_guess_hooks_by_file_name():
    toolbox = ["README.md", "Scripts/Context.js", "Scripts/Input.js", "Scripts/Library.js", "Scripts/Output.js", "Stickers/x.png"]
    assert guess_hooks(toolbox) == {h: {"file": f"Scripts/{h.title()}.js"} for h in ("library", "input", "context", "output")}
    inner = ["LICENSE", "src/context.js", "src/input.js", "src/library.js", "src/output.js", "old/library.js"]
    assert guess_hooks(inner)["library"] == {"file": "src/library.js"}
    assert guess_hooks(["README.md", "main.js"]) == {}


def test_standard_stub_runs_one_call():
    assert standard_stub("InnerSelf", "context") == (
        'InnerSelf("context");\nconst modifier = (text) => {\n  return { text, stop };\n};\nmodifier(text);\n')


def test_package_references_in_the_file():
    ref = {"id": "lib-x", "commit": "a" * 40, "sha256": "f" * 64, "source": {"type": "git", "url": "https://github.com/o/r"}}
    s = Script.from_dict({"id": "s1", "name": "Lib", "package": ref})
    assert s.to_dict() == {"id": "s1", "name": "Lib", "enabled": True, "package": ref}
    assert s.is_empty()  # code is loaded from the package, never from the file
    with pytest.raises(ModelError, match="both"):
        Script.from_dict({"id": "s1", "package": ref, "library": "x"})
    with pytest.raises(ModelError):
        Script.from_dict({"id": "s1", "package": {**ref, "source": {"type": "ftp"}}})
    with pytest.raises(ModelError):
        Script.from_dict({"id": "s1", "package": {**ref, "commit": ""}})


def test_source_for_tells_github_local_and_other():
    assert isinstance(source_for("https://github.com/FaraC-scripts/Toolbox", cache=None), GitHubSource)
    src = source_for("github.com/scarglamour/Inner-Self/tree/tale-buffet-fixes", cache=None)
    assert (src.owner, src.repo, src.default_id) == ("scarglamour", "Inner-Self", "inner-self-scarglamour")
    with pytest.raises(PackageError, match="not a repository"):
        source_for("nothing here", cache=None)


# --------------------------------------------------------------------------- #
# Installing
# --------------------------------------------------------------------------- #


@needs_git
def test_install_from_a_local_clone(tmp_path):
    repo = make_repo(tmp_path)
    store = PackageStore(tmp_path / "pk")
    pv = store.preview(str(repo))
    assert pv["commit"] == head(repo) and pv["hooks"] == {
        "library": {"file": "src/library.js"}, "input": {"file": "src/input.js"}, "output": {"file": "src/output.js"}}
    m = store.install(str(repo))
    assert (m.id, m.kind, m.commit) == ("lib-repo-local", "local", head(repo))
    assert store.code(m) == CODE and m.sha256 == code_hash(CODE)
    kept = sorted(p.relative_to(m.dir).as_posix() for p in m.dir.rglob("*") if p.is_file())
    assert kept == ["files/LICENSE", "files/src/input.js", "files/src/library.js", "files/src/output.js", "package.json"]
    assert store.install(str(repo)).dir == m.dir  # the same commit again: nothing new


@needs_git
def test_a_local_clone_never_gives_uncommitted_changes(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "src/library.js").write_text("uncommitted();", encoding="utf-8")
    m = PackageStore(tmp_path / "pk").install(str(repo))
    assert PackageStore(tmp_path / "pk").code(m)["library"] == LIBRARY


@needs_git
def test_stubs_and_a_mapping_given_by_hand(tmp_path):
    repo = make_repo(tmp_path, {"lib/main.js": LIBRARY})
    store = PackageStore(tmp_path / "pk")
    assert store.preview(str(repo))["hooks"] == {}
    with pytest.raises(PackageError, match="no hook files"):
        store.install(str(repo))
    stub = standard_stub("Lib", "input")
    m = store.install(str(repo), hooks={"library": {"file": "lib/main.js"}, "input": {"stub": stub}}, name="Main")
    assert store.code(m) == {"library": LIBRARY, "input": stub, "context": "", "output": ""}
    assert m.name == "Main"
    with pytest.raises(PackageError, match="not in"):
        store.install(str(repo), hooks={"library": {"file": "../../etc/passwd"}})


@needs_git
def test_changed_package_files_are_caught(tmp_path):
    repo = make_repo(tmp_path)
    store = PackageStore(tmp_path / "pk")
    m = store.install(str(repo))
    (m.dir / "files/src/library.js").write_text("tampered();", encoding="utf-8")
    with pytest.raises(PackageError, match="changed"):
        store.code(m)


@needs_git
def test_updates_list_newer_commits_and_install_beside_the_old_one(tmp_path):
    repo = make_repo(tmp_path)
    store = PackageStore(tmp_path / "pk")
    old = store.install(str(repo), "main")
    commit_change(repo, "src/library.js", LIBRARY + "// v2\n", "second")
    commit_change(repo, "src/library.js", LIBRARY + "// v3\n", "third")
    newer = store.updates(old)
    assert [c["message"] for c in newer] == ["third", "second"]
    new = store.update(old, newer[0]["commit"])
    assert new.id == old.id and new.commit == head(repo) and new.hooks == old.hooks
    assert store.code(old)["library"] == LIBRARY  # the old commit is still there
    assert store.updates(new) == []


def github_mock(files, commit="c" * 40):
    def handler(request):
        url = str(request.url)
        if url.startswith("https://api.github.com/repos/o/r/commits/"):
            return httpx.Response(200, text=commit)
        if url.startswith("https://api.github.com/repos/o/r/git/trees/"):
            return httpx.Response(200, json={"tree": [{"path": p, "type": "blob"} for p in files]})
        if url.startswith("https://api.github.com/repos/o/r/commits?"):
            return httpx.Response(200, json=[{"sha": commit, "commit": {"committer": {"date": "2026-11-20"}, "message": "m"}}])
        prefix = f"https://raw.githubusercontent.com/o/r/{commit}/"
        if url.startswith(prefix) and url[len(prefix):] in files:
            return httpx.Response(200, content=files[url[len(prefix):]].encode())
        return httpx.Response(404)
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_install_from_github(tmp_path):
    files = {"Scripts/Library.js": LIBRARY, "Scripts/Input.js": INPUT, "Scripts/Output.js": OUTPUT, "README.md": "hi",
             "Stickers/big.png": "png"}
    store = PackageStore(tmp_path / "pk", http=github_mock(files))
    m = store.install("https://github.com/o/r", "main")
    assert (m.id, m.kind, m.source["url"], m.source["ref"], m.author) == ("r-o", "git", "https://github.com/o/r", "main", "o")
    assert store.code(m) == CODE
    assert not (m.dir / "files/Stickers").exists() and (m.dir / "files/README.md").exists()
    assert m.ref().to_dict() == {"id": "r-o", "commit": "c" * 40, "sha256": code_hash(CODE),
                                 "source": {"type": "git", "url": "https://github.com/o/r"}}
    assert store.updates(m) == []


@pytest.mark.parametrize("bad", ["..\\..\\..\\evil.js", "C:/evil.js", "src/../../../evil.js", "/evil.js",
                                 "src/./library.js", "src/library.js.", "src/library.js ", "src/lib:stream.js"])
def test_a_repository_file_name_cannot_write_outside_the_store(tmp_path, bad):
    """A repository decides its file names (a backslash is an ordinary
    character to git): a hook mapped to one that would leave `files/` on
    this PC is refused before anything is written."""
    files = {"Scripts/Library.js": LIBRARY, bad: INPUT}
    store = PackageStore(tmp_path / "store" / "pk", http=github_mock(files))
    with pytest.raises(PackageError, match="not a file name"):
        store.install("https://github.com/o/r", "main",
                      {"library": {"file": "Scripts/Library.js"}, "input": {"file": bad}})
    written = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert written == []


@needs_git
def test_a_ref_is_never_a_git_option(tmp_path):
    repo = make_repo(tmp_path)
    store = PackageStore(tmp_path / "pk")
    m = store.install(str(repo), "main")
    out = tmp_path / "written-by-git.txt"
    m.source["ref"] = f"--output={out}"  # as if typed in the install dialog
    with pytest.raises(PackageError, match="not a branch, tag or commit"):
        store.updates(m)
    assert not out.exists()
    with pytest.raises(PackageError, match="not a branch, tag or commit"):
        store.preview(str(repo), "--output=x")


def test_each_git_url_gets_its_own_cache_and_the_url_is_never_an_option(tmp_path, monkeypatch):
    import tale_buffet.packages as packages

    calls = []

    def fake_git(self, *args):
        calls.append(args)
        if args[0] == "clone":
            (tmp_path / "cache").mkdir(exist_ok=True)
        return b""

    monkeypatch.setattr(packages.GitSource, "_git", fake_git)
    long = "https://git.example.org/a-rather-long-group-name/another-long-subgroup/project"
    a = source_for(long + "-one.git", cache=tmp_path / "cache")
    b = source_for(long + "-two.git", cache=tmp_path / "cache")
    assert a.path != b.path  # the 60-character slug alone was the same for both
    clone = calls[0]
    assert clone[0] == "clone" and clone[clone.index("--") + 1] == long + "-one.git"


def test_github_errors_are_package_errors(tmp_path):
    store = PackageStore(tmp_path / "pk", http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))))
    with pytest.raises(PackageError, match="not found"):
        store.preview("https://github.com/o/r")


# --------------------------------------------------------------------------- #
# Tales: references instead of code
# --------------------------------------------------------------------------- #


def tale_with_code(title="Tale", code=CODE, sid="s1"):
    a = Tale(title=title, scripts=Scripts(items=[Script(id=sid, name="Lib", **code)]))
    a.tree.append("user", "Hi", origin="input")
    return a


def test_code_without_a_repository_becomes_a_snapshot_package(tmp_path):
    store = PackageStore(tmp_path / "pk")
    files = JsonFileStore(tmp_path / "tales", packages=store)
    files.save("Tale", tale_with_code())
    item = raw(tmp_path, "Tale")["scripts"]["items"][0]
    assert set(item) == {"id", "name", "enabled", "package"}  # no code in the file
    assert item["package"]["source"] == {"type": "snapshot"} and item["package"]["id"] == "lib-snapshot"
    loaded = files.load("Tale")
    assert loaded.scripts.items[0].code() == CODE and loaded.scripts.items[0].missing is None


@needs_git
def test_code_that_matches_an_installed_package_becomes_a_reference_to_it(tmp_path):
    repo = make_repo(tmp_path)
    store = PackageStore(tmp_path / "pk")
    m = store.install(str(repo))
    files = JsonFileStore(tmp_path / "tales", packages=store)
    crlf = {h: c.replace("\n", "\r\n") for h, c in CODE.items()}  # loaded by hand on Windows
    files.save("Tale", tale_with_code(code=crlf))
    assert raw(tmp_path, "Tale")["scripts"]["items"][0]["package"]["id"] == m.id
    assert [x.id for x in store.list()] == [m.id]  # no snapshot made


def test_an_old_file_with_code_is_migrated_when_loaded(tmp_path):
    (tmp_path / "tales").mkdir()
    old = tale_with_code().to_dict()  # written without a package store: code inside
    assert "library" in old["scripts"]["items"][0]
    (tmp_path / "tales" / "Old.json").write_text(json.dumps(old), encoding="utf-8")
    files = JsonFileStore(tmp_path / "tales", packages=PackageStore(tmp_path / "pk"))
    a = files.load("Old")
    assert a.scripts.items[0].code() == CODE
    assert "package" in raw(tmp_path, "Old")["scripts"]["items"][0]  # written back with the reference


def test_the_legacy_one_script_layout_migrates_too(tmp_path):
    (tmp_path / "tales").mkdir()
    old = tale_with_code().to_dict()
    old["scripts"] = {"enabled": True, **CODE}
    (tmp_path / "tales" / "Old.json").write_text(json.dumps(old), encoding="utf-8")
    a = JsonFileStore(tmp_path / "tales", packages=PackageStore(tmp_path / "pk")).load("Old")
    assert a.scripts.items[0].id == "script-1" and a.scripts.items[0].package is not None
    assert raw(tmp_path, "Old")["scripts"]["items"][0]["package"]["source"]["type"] == "snapshot"


def test_hooks_give_the_same_result_from_a_package(tmp_path):
    def play(s):
        run(collect(s.generate("send", "Go.")))
        return [(n.role, n.content) for n in s.tale.tree.path()], s.tale.tree.cursor_node.script.to_dict()

    plain, _ = session(tmp_path / "a")
    plain.packages = None
    plain.store = None
    plain.tale = tale_with_code()
    s, _ = session(tmp_path / "b")
    s.store.save("Tale", tale_with_code())
    s.open_tale("Tale")
    assert s.tale.scripts.items[0].package is not None
    assert play(plain) == play(s)


# --------------------------------------------------------------------------- #
# Missing packages
# --------------------------------------------------------------------------- #


def test_a_missing_package_refuses_generation_and_changes_nothing(tmp_path):
    s, fake = session(tmp_path)
    s.store.save("Tale", tale_with_code())
    ref = raw(tmp_path, "Tale")["scripts"]["items"][0]["package"]
    shutil.rmtree(tmp_path / "scripts" / ref["id"])
    s.open_tale("Tale")
    script = s.tale.scripts.items[0]
    assert "not installed" in script.missing and s.view()["scripts"]["missing"] == ["Lib"]
    before = s.tale.to_dict()
    with pytest.raises(SessionError, match="Lib.*cannot run.*lib-snapshot"):
        run(collect(s.generate("send", "Go.")))
    assert s.tale.to_dict() == before and fake.requests == []
    assert raw(tmp_path, "Tale")["scripts"]["items"][0]["package"] == ref  # the reference is kept
    # Switched off, the rest of the tale plays.
    s.set_scripts({"enabled": True, "items": [{"id": script.id, "name": "Lib", "enabled": False, "package": ref}]})
    assert run(collect(s.generate("send", "Go.")))[-1]["status"] == "completed"


def test_a_package_with_other_code_than_expected_does_not_run(tmp_path):
    s, _ = session(tmp_path)
    s.store.save("Tale", tale_with_code())
    data = raw(tmp_path, "Tale")
    data["scripts"]["items"][0]["package"]["sha256"] = "0" * 64
    (tmp_path / "tales" / "Tale.json").write_text(json.dumps(data), encoding="utf-8")
    s.open_tale("Tale")
    assert "other code" in s.tale.scripts.items[0].missing


# --------------------------------------------------------------------------- #
# Sharing, updating, removing
# --------------------------------------------------------------------------- #


@needs_git
def test_two_tales_share_a_package_and_update_separately(tmp_path):
    repo = make_repo(tmp_path)
    s, _ = session(tmp_path)
    m = s.packages.install(str(repo), "main")
    for title in ("One", "Two"):
        s.new_tale(title)
        s.tale.scripts = Scripts(items=[Script(id="s1", name="Lib")])
        s.tale.tree.append("user", "Hi", origin="input")
        s.use_package("s1", m.id, m.commit)
    assert raw(tmp_path, "One")["scripts"]["items"][0]["package"]["commit"] == m.commit
    commit_change(repo, "src/library.js", LIBRARY + "// v2\n")
    commits = s.package_updates("s1")["commits"]
    new = s.install_update("s1", commits[0]["commit"])
    s.use_package("s1", new["id"], new["source"]["commit"])
    assert raw(tmp_path, "Two")["scripts"]["items"][0]["package"]["commit"] == head(repo)
    assert raw(tmp_path, "One")["scripts"]["items"][0]["package"]["commit"] == m.commit  # still pinned
    assert s.tale.scripts.items[0].library.endswith("// v2\n")


@needs_git
def test_remove_unused_keeps_what_saved_tales_use(tmp_path):
    repo = make_repo(tmp_path)
    s, _ = session(tmp_path)
    used = s.packages.install(str(repo), "main")
    commit_change(repo, "src/library.js", LIBRARY + "// v2\n")
    unused = s.packages.install(str(repo), "main")
    s.new_tale("One")
    s.tale.scripts = Scripts(items=[Script(id="s1", name="Lib")])
    s.tale.tree.append("user", "Hi", origin="input")
    s.use_package("s1", used.id, used.commit)
    s.new_tale("Other")  # the user of `used` is a saved file now, not the open tale
    users = {p["short"]: p["used_by"] for p in s.packages_view()["packages"]}
    assert users == {used.commit[:7]: ["One"], unused.commit[:7]: []}
    assert s.remove_packages() == [f"lib-repo @ {unused.commit[:7]}"]
    assert [m.commit for m in s.packages.list()] == [used.commit]
    assert s.remove_packages([{"id": used.id, "commit": used.commit}]) == []  # used: never removed


def test_references_round_trip_through_the_library(tmp_path):
    s, _ = session(tmp_path)
    s.store.save("Tale", tale_with_code())
    s.open_tale("Tale")
    lib = s.export_library()
    item = lib["tales"]["Tale"]["scripts"]["items"][0]
    assert "library" not in item and item["package"]["source"]["type"] == "snapshot"
    assert lib["warnings"] and "not from a repository" in lib["warnings"][0]
    assert s.import_library(lib)["identical"] == ["tale Tale"]


def test_an_old_library_file_with_code_is_identical_to_its_migrated_tale(tmp_path):
    s, _ = session(tmp_path)
    old = tale_with_code()
    before = old.to_dict()  # as a library file from before packages has it
    s.store.save("Tale", old)  # migrated: a reference in the file
    lib = {"format": "tale-buffet-library", "version": 1, "tales": {"Tale": before}, "chats": {}}
    assert "library" in lib["tales"]["Tale"]["scripts"]["items"][0]
    assert s.import_library(lib)["identical"] == ["tale Tale"]


def test_duplicate_and_export_carry_references(tmp_path):
    s, _ = session(tmp_path)
    s.store.save("Tale", tale_with_code())
    s.open_tale("Tale")
    exported = s.export_tale()
    assert "package" in exported["data"]["scripts"]["items"][0] and exported["warnings"]
    s.duplicate_tale("Copy")
    assert s.tale.scripts.items[0].code() == CODE  # the copy runs the same package
    assert raw(tmp_path, "Copy")["scripts"]["items"][0]["package"] == raw(tmp_path, "Tale")["scripts"]["items"][0]["package"]


def test_the_scripts_tab_sends_no_code_and_keeps_it(tmp_path):
    s, _ = session(tmp_path)
    s.store.save("Tale", tale_with_code())
    s.open_tale("Tale")
    view = s.scripts_view()["scripts"]["items"][0]
    assert view["library"] == LIBRARY and view["package_info"]["kind"] == "snapshot"
    s.set_scripts({"enabled": True, "items": [{"id": "s1", "name": "Renamed", "enabled": True, "package": view["package"]}]})
    assert s.tale.scripts.items[0].code() == CODE and s.tale.scripts.items[0].name == "Renamed"
    s.set_scripts({"enabled": True, "items": [{"id": "s1", "name": "Renamed", "enabled": True}]})  # no package given
    assert s.tale.scripts.items[0].package is not None


@needs_git
def test_http_install_and_use(tmp_path):
    repo = make_repo(tmp_path)
    s, _ = session(tmp_path)
    s.new_tale("Tale")
    s.tale.scripts = Scripts(items=[Script(id="s1", name="Lib")])
    c = TestClient(create_app(s))
    pv = c.post("/api/packages/preview", json={"location": str(repo)}).json()
    assert pv["short"] == head(repo)[:7]
    r = c.post("/api/packages/install", json={"location": str(repo), "commit": pv["commit"], "hooks": pv["hooks"],
                                              "script_id": "s1"})
    assert r.status_code == 200, r.text
    item = r.json()["scripts"]["scripts"]["items"][0]
    assert item["package"]["commit"] == head(repo) and item["library"] == LIBRARY
    assert c.post("/api/packages/preview", json={"location": str(tmp_path / "nope")}).status_code == 400
    assert len(c.get("/api/packages").json()["packages"]) == 1


def test_package_refs_are_checked(tmp_path):
    store = PackageStore(tmp_path / "pk")
    with pytest.raises(PackageError):
        store.get("../x", "a" * 40)
    s = Script(id="s1", package=PackageRef(id="nope", commit="b" * 40, sha256="c" * 64, source={"type": "git", "url": "u"}))
    store.load(s)
    assert "not installed" in s.missing and "(from u)" in s.missing
