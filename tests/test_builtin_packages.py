"""Built-in script packages and New package from code (section 18,
docs/plans/2026-12-04-script-packages-builtin-paste.md). No network: GitHub
is a mock transport, and "offline" is a transport that always fails."""

import importlib.util
import json
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tale_buffet.model import Script, Scripts
from tale_buffet.packages import MAX_FILE_BYTES, PackageError, PackageStore, code_hash
from tale_buffet.server import create_app

from test_packages import CODE, INPUT, LIBRARY, OUTPUT, github_mock, raw, session, tale_with_code

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("make_builtin_scripts", ROOT / "tools" / "make_builtin_scripts.py")
mbs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mbs)

FILES = {"Scripts/Library.js": LIBRARY, "Scripts/Input.js": INPUT, "Scripts/Output.js": OUTPUT,
         "LICENSE": "MIT", "README.md": "hi", "Stickers/big.png": "png"}
COMMIT = "c" * 40
URL = "https://github.com/o/r"


def offline() -> httpx.Client:
    def fail(request):
        raise httpx.ConnectError("offline", request=request)
    return httpx.Client(transport=httpx.MockTransport(fail))


@pytest.fixture
def builtin(tmp_path, monkeypatch):
    """A built-in package folder with o/r @ COMMIT, made by the tool."""
    monkeypatch.setitem(mbs.NOTICES, URL, {"name": "Lib", "author": "O. Author", "original": "https://github.com/up/r",
                                           "fork": URL, "quoted_from": "README.md", "statement": "Use it freely.\nHave fun."})
    out = tmp_path / "builtin_scripts"
    mbs.add(URL, "main", out=out, http=github_mock(FILES, COMMIT))
    return out


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #


def test_the_tool_writes_the_store_layout_and_a_notice(builtin):
    d = builtin / "r-o" / COMMIT
    manifest = json.loads((d / "package.json").read_text(encoding="utf-8"))
    assert manifest["source"] == {"type": "git", "url": URL, "ref": "main", "commit": COMMIT}
    assert manifest["name"] == "Lib" and manifest["sha256"] == code_hash(CODE)
    files = sorted(p.relative_to(d / "files").as_posix() for p in (d / "files").rglob("*") if p.is_file())
    assert files == ["LICENSE", "NOTICE.md", "README.md", "Scripts/Input.js", "Scripts/Library.js", "Scripts/Output.js"]
    notice = (d / "files" / "NOTICE.md").read_text(encoding="utf-8")
    assert "O. Author" in notice and "https://github.com/up/r" in notice and COMMIT in notice
    assert "> Use it freely.\n> Have fun." in notice  # the statement word for word
    # Adding the same commit again leaves it as it is.
    assert mbs.add(URL, "main", out=builtin, http=github_mock(FILES, COMMIT)) == d


def test_the_tool_refuses_a_repository_without_a_notice(tmp_path):
    with pytest.raises(SystemExit, match="no notice"):
        mbs.add("https://github.com/x/y", "main", out=tmp_path, http=github_mock(FILES, COMMIT))


def test_refresh_adds_the_new_commit_beside_the_old(builtin):
    newer = "d" * 40
    mbs.refresh(out=builtin, http=github_mock(FILES, newer))
    assert sorted(p.name for p in (builtin / "r-o").iterdir()) == [COMMIT, newer]


# --------------------------------------------------------------------------- #
# Built-in packages
# --------------------------------------------------------------------------- #


def test_builtins_are_listed_with_their_notice(tmp_path, builtin):
    store = PackageStore(tmp_path / "scripts", builtin=builtin)
    [b] = store.builtins()
    assert (b["id"], b["source"]["commit"], b["damaged"], b["installed_here"]) == ("r-o", COMMIT, "", False)
    assert "Use it freely." in b["notice"] and b["hooks"]["library"] == {"file": "Scripts/Library.js"}


def test_a_damaged_builtin_is_listed_and_not_installable(tmp_path, builtin):
    path = builtin / "r-o" / COMMIT / "files" / "Scripts" / "Library.js"
    path.write_text(LIBRARY + "// changed\n", encoding="utf-8")
    store = PackageStore(tmp_path / "scripts", builtin=builtin)
    [b] = store.builtins()
    assert "hash does not match" in b["damaged"]
    with pytest.raises(PackageError, match="files were changed"):
        store.install_builtin("r-o", COMMIT)
    assert store.list() == []


def test_a_builtin_installs_offline_and_names_its_github_source(tmp_path, builtin):
    store = PackageStore(tmp_path / "scripts", http=offline(), builtin=builtin)
    m = store.install_builtin("r-o", COMMIT)
    assert m.ref().to_dict() == {"id": "r-o", "commit": COMMIT, "sha256": code_hash(CODE),
                                 "source": {"type": "git", "url": URL}}
    assert store.code(m) == CODE and (m.dir / "files" / "NOTICE.md").exists()
    assert store.builtins()[0]["installed_here"]
    # Install from a repository at that exact commit uses the built-in too.
    shutil.rmtree(tmp_path / "scripts")
    assert store.preview("github.com/o/r", COMMIT)["builtin"]
    assert store.install(URL, "main", commit=COMMIT).commit == COMMIT
    # Check for updates still asks GitHub, and says when it cannot.
    with pytest.raises(PackageError, match="cannot reach GitHub"):
        store.updates(m)
    # A built-in is never removed by the app: only its copy in the store.
    store.remove("r-o", COMMIT)
    assert (builtin / "r-o" / COMMIT / "package.json").exists() and store.list() == []


def test_a_missing_package_that_is_built_in_installs_from_it(tmp_path, builtin):
    store = PackageStore(tmp_path / "scripts", http=offline(), builtin=builtin)
    s, _ = session(tmp_path, store)
    m = store.install_builtin("r-o", COMMIT)
    s.new_tale("Tale")
    s.tale.scripts = Scripts(items=[Script(id="s1", name="Lib")])
    s.tale.tree.append("user", "Hi", origin="input")
    s.use_package("s1", m.id, m.commit)
    s.new_tale("Other")
    shutil.rmtree(tmp_path / "scripts" / "r-o")  # as on another PC
    s.open_tale("Tale")
    view = s.scripts_view()["scripts"]["items"][0]
    assert "not installed" in view["missing"] and view["builtin"]
    s.install_missing_builtin("s1")
    assert s.tale.scripts.items[0].missing is None and s.tale.scripts.items[0].code() == CODE
    assert s.view()["scripts"]["missing"] == []


def test_http_builtin_install_and_use(tmp_path, builtin):
    store = PackageStore(tmp_path / "scripts", http=offline(), builtin=builtin)
    s, _ = session(tmp_path, store)
    s.new_tale("Tale")
    s.tale.scripts = Scripts(items=[Script(id="s1", name="")])
    c = TestClient(create_app(s))
    assert c.get("/api/packages").json()["builtin"][0]["id"] == "r-o"
    r = c.post("/api/packages/install_builtin", json={"id": "r-o", "commit": COMMIT, "script_id": "s1"})
    assert r.status_code == 200, r.text
    item = r.json()["scripts"]["scripts"]["items"][0]
    assert item["package"]["source"] == {"type": "git", "url": URL} and item["name"] == "Lib"
    assert c.post("/api/packages/install_builtin", json={"id": "r-o", "commit": "e" * 40}).status_code == 400


def test_the_shipped_builtins_are_intact():
    store = PackageStore(ROOT / "nowhere", builtin=ROOT / "builtin_scripts")
    found = {b["id"]: b for b in store.builtins()}
    assert {"inner-self-scarglamour", "toolbox-farac-scripts"} <= set(found)
    for b in found.values():
        assert b["damaged"] == "" and b["kind"] == "git" and b["source"]["url"].startswith("https://github.com/")
        assert "permission" in b["notice"].lower()


# --------------------------------------------------------------------------- #
# New package from code
# --------------------------------------------------------------------------- #


def test_pasted_code_makes_a_snapshot_package(tmp_path):
    store = PackageStore(tmp_path / "scripts")
    m = store.from_code("My Scenario", CODE, based_on="https://play.aidungeon.com/x", notes="from the four boxes")
    assert (m.id, m.kind, m.commit, m.sha256) == ("my-scenario-snapshot", "snapshot", code_hash(CODE)[:12], code_hash(CODE))
    assert store.code(m) == CODE
    got = store.get(m.id, m.commit)
    assert (got.based_on, got.notes) == ("https://play.aidungeon.com/x", "from the four boxes")
    assert store.from_code("My Scenario", {**CODE, "library": LIBRARY.replace("\n", "\r\n")}).commit == m.commit  # identical code
    other = store.from_code("My Scenario", {**CODE, "context": "// more\n"})
    assert other.id == m.id and other.commit != m.commit
    assert sorted(x.commit for x in store.list()) == sorted([m.commit, other.commit])


@pytest.mark.parametrize("name, code, match", [
    ("X", {}, "at least one hook"),
    ("X", {"library": "  \n", "input": ""}, "at least one hook"),
    ("", CODE, "name"),
    ("X", {"library": "x" * (MAX_FILE_BYTES + 1)}, "Library code is 5.0 MB"),
])
def test_pasted_code_is_checked(tmp_path, name, code, match):
    store = PackageStore(tmp_path / "scripts")
    with pytest.raises(PackageError, match=match):
        store.from_code(name, code)
    assert store.list() == []


def test_the_same_name_with_new_code_leaves_the_old_tale_on_its_commit(tmp_path):
    s, _ = session(tmp_path)
    s.new_tale("Old")
    s.tale.tree.append("user", "Hi", origin="input")
    old = s.package_from_code("Pasted", CODE, add_script=True)
    s.new_tale("New")
    s.tale.tree.append("user", "Hi", origin="input")
    new = s.package_from_code("Pasted", {**CODE, "output": ""}, add_script=True)
    assert old["id"] == new["id"] and old["source"]["commit"] != new["source"]["commit"]
    assert raw(tmp_path, "Old")["scripts"]["items"][0]["package"]["commit"] == old["source"]["commit"]
    assert raw(tmp_path, "New")["scripts"]["items"][0]["package"]["commit"] == new["source"]["commit"]


def test_add_script_from_code_saves_a_reference_only(tmp_path):
    s, _ = session(tmp_path)
    s.new_tale("Tale")
    s.tale.tree.append("user", "Hi", origin="input")
    c = TestClient(create_app(s))
    guard = s.scripts_view()["guard"]
    r = c.post("/api/packages/from_code", json={"name": "Four Boxes", **CODE, "add_script": True, "guard": guard})
    assert r.status_code == 200, r.text
    [item] = r.json()["scripts"]["scripts"]["items"]
    assert (item["name"], item["enabled"], item["library"]) == ("Four Boxes", True, LIBRARY)
    [saved] = raw(tmp_path, "Tale")["scripts"]["items"]
    assert set(saved) == {"id", "name", "enabled", "package"}
    assert saved["package"]["id"] == "four-boxes-snapshot" and saved["package"]["source"] == {"type": "snapshot"}
    # Without add_script: a package only, no script.
    r = c.post("/api/packages/from_code", json={"name": "Only", "input": INPUT})
    assert r.status_code == 200 and len(r.json()["scripts"]["scripts"]["items"]) == 1
    assert c.post("/api/packages/from_code", json={"name": "Empty"}).status_code == 400
    assert c.post("/api/packages/from_code", json={"name": "X", **CODE, "add_script": True,
                                                   "guard": "stale"}).status_code == 409


def test_use_script_adds_a_script_running_an_installed_package(tmp_path):
    """Manage scripts › Use script (2026-12-15): a new script at the end of the list."""
    s, _ = session(tmp_path)
    s.new_tale("Tale")
    s.tale.tree.append("user", "Hi", origin="input")
    pkg = s.package_from_code("Shared", CODE)  # installed, used by no script yet
    c = TestClient(create_app(s))
    guard = s.scripts_view()["guard"]
    r = c.post("/api/scripts/add", json={"id": pkg["id"], "commit": pkg["source"]["commit"], "guard": guard})
    assert r.status_code == 200, r.text
    first = r.json()["script_id"]
    r = c.post("/api/scripts/add", json={"id": pkg["id"], "commit": pkg["source"]["commit"], "guard": guard})
    items = r.json()["scripts"]["scripts"]["items"]
    assert [i["id"] for i in items] == [first, r.json()["script_id"]]  # each at the end
    assert all((i["name"], i["enabled"], i["library"]) == ("Shared", True, LIBRARY) for i in items)
    assert [x["package"]["commit"] for x in raw(tmp_path, "Tale")["scripts"]["items"]] == [pkg["source"]["commit"]] * 2
    # Not installed, or another tale open in the page: refused, and nothing is added.
    assert c.post("/api/scripts/add", json={"id": "nope", "commit": "0" * 40, "guard": guard}).status_code == 400
    assert c.post("/api/scripts/add", json={"id": pkg["id"], "commit": pkg["source"]["commit"],
                                            "guard": "stale"}).status_code == 409
    assert len(s.scripts_view()["scripts"]["items"]) == 2


def test_install_builtin_and_use_adds_a_script(tmp_path, builtin):
    s, _ = session(tmp_path, PackageStore(tmp_path / "scripts", http=offline(), builtin=builtin))
    s.new_tale("Tale")
    s.tale.tree.append("user", "Hi", origin="input")
    c = TestClient(create_app(s))
    r = c.post("/api/packages/install_builtin", json={"id": "r-o", "commit": COMMIT, "add_script": True,
                                                       "guard": s.scripts_view()["guard"]})
    assert r.status_code == 200, r.text
    [item] = r.json()["scripts"]["scripts"]["items"]
    assert item["id"] == r.json()["package"]["script_id"] and item["package"]["commit"] == COMMIT


def test_a_pasted_script_runs(tmp_path):
    from test_packages import collect, run
    s, fake = session(tmp_path)
    s.new_tale("Tale")
    s.package_from_code("Pasted", CODE, add_script=True)
    events = run(collect(s.generate("send", "Go.")))
    assert events[-1]["status"] == "completed"
    assert any("Go. [in]" in str(m.get("content")) for m in fake.requests[-1]["messages"])


def test_the_old_snapshot_from_a_tale_still_works(tmp_path):
    s, _ = session(tmp_path)
    s.store.save("Tale", tale_with_code())
    s.open_tale("Tale")
    assert s.tale.scripts.items[0].code() == CODE
