"""Named branches, automatic file names, and the library export / import."""

import itertools

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.appstate import AppState
from tale_buffet.chat import Chat
from tale_buffet.logs import GenerationLog
from tale_buffet.server import create_app
from tale_buffet.session import LIBRARY_FORMAT, Session, SessionError
from tale_buffet.storage import JsonFileStore, follows_title, unique_name
from tale_buffet.tree import TreeError, TurnTree

from test_importers import aid_native
from test_session import PROFILE, FakeClient, chunk, collect, run


def ids():
    counter = itertools.count()
    return lambda: f"n{next(counter)}"


def story(tree, *texts):
    """Append alternating user / assistant turns."""
    for i, t in enumerate(texts):
        tree.append("user" if i % 2 == 0 else "assistant", t, origin="input" if i % 2 == 0 else "generation")
    return tree


def texts(tree, head=None):
    return [n.content for n in tree.path(head)]


# --------------------------------------------------------------------------- #
# Tree
# --------------------------------------------------------------------------- #


def test_first_branch_creates_main_and_heads_follow_the_cursor():
    t = story(TurnTree(id_factory=ids()), "u1", "a1", "u2", "a2")
    a1 = t.path()[1].id
    t.undo()
    t.undo()  # cursor at a1; the story still ends at a2
    b = t.create_branch("Darker", at=a1)
    main = t.branches[0]
    assert main["name"] == "Main" and texts(t, main["head"]) == ["u1", "a1", "u2", "a2"]
    assert b["head"] == a1 and t.active_branch == b["id"]
    assert not t.can_redo  # Redo stops at the end of the branch (Main's turns stay Main's)
    t.append("user", "u2b", origin="input")
    t.append("assistant", "a2b", origin="generation")
    assert texts(t, b["head"]) == ["u1", "a1", "u2b", "a2b"]
    assert texts(t, main["head"]) == ["u1", "a1", "u2", "a2"]  # untouched
    t.switch_branch(main["id"])
    assert texts(t) == ["u1", "a1", "u2", "a2"]
    t.switch_branch(b["id"])
    assert texts(t) == ["u1", "a1", "u2b", "a2b"]


def test_undo_keeps_the_head_writing_over_moves_it():
    t = story(TurnTree(id_factory=ids()), "u1", "a1", "u2", "a2")
    t.create_branch("B")
    head = t.cursor
    t.undo()
    assert t.branches[1]["head"] == head  # Undo does not shorten the branch
    t.add_sibling(t.cursor, "u2-other", origin="edit")  # a new turn instead of u2: the branch now ends there
    assert t.branches[1]["head"] == t.cursor
    retry = t.add_sibling(t.append("assistant", "x", origin="generation").id, "y", origin="retry")
    assert t.branches[1]["head"] == retry.id  # a retry is part of the branch, not a new one


def test_default_names_rename_delete():
    t = story(TurnTree(id_factory=ids()), "u1", "a1")
    b2 = t.create_branch()
    b3 = t.create_branch()
    assert [b["name"] for b in t.branches] == ["Main", "Branch 2", "Branch 3"]
    t.rename_branch(b2["id"], "Hopeful")
    with pytest.raises(TreeError):
        t.rename_branch(b2["id"], "  ")
    nodes = len(t.nodes)
    t.delete_branch(b3["id"])  # the active one: no branch is tracked now
    assert t.active_branch is None and len(t.nodes) == nodes
    t.append("user", "more", origin="input")
    assert t.branches[1]["head"] != t.cursor
    with pytest.raises(TreeError):
        t.switch_branch("nope")


def test_deleting_turns_moves_heads_to_the_parent():
    t = story(TurnTree(id_factory=ids()), "u1", "a1", "u2")
    t.create_branch("B")
    a1 = t.path()[1]
    t.delete(t.cursor)
    assert t.branches[1]["head"] == a1.id and t.branches[0]["head"] == a1.id


def test_branches_round_trip_and_validation():
    t = story(TurnTree(id_factory=ids()), "u1", "a1")
    t.create_branch("B", at=t.path()[0].id)
    d = t.to_dict()
    t2 = TurnTree.from_dict(d, t.cursor)
    assert t2.branches == t.branches and t2.active_branch == t.active_branch
    assert "branches" not in TurnTree().to_dict()  # files without branches stay as they were
    bad = {**d, "branches": [{**d["branches"][0], "head": "missing"}]}
    with pytest.raises(TreeError):
        TurnTree.from_dict(bad, t.cursor)
    with pytest.raises(TreeError):
        TurnTree.from_dict({**d, "active_branch": "missing"}, t.cursor)


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #


def test_unique_name_and_follows_title(tmp_path):
    store = JsonFileStore(tmp_path)
    assert unique_name(store, "Deli") == "Deli"
    store.save("Deli", Tale(title="Deli"))
    assert unique_name(store, "Deli") == "Deli (2)"
    assert unique_name(store, "Deli", keep="Deli") == "Deli"
    assert unique_name(store, "deli", keep="Deli") == "deli"  # a case-only rename is not a clash
    assert follows_title("Deli", "Deli") and follows_title("Deli (2)", "Deli")
    assert follows_title("A Place at the Table", "A Place at the Table (🎭)")
    assert not follows_title("Deli", "Deli at night") and not follows_title("Tale (2)", "Tale of two")
    long = "x" * 120
    store.save(unique_name(store, "x" * 100), Tale())
    assert follows_title(unique_name(store, "x" * 100), long)


# --------------------------------------------------------------------------- #
# Session
# --------------------------------------------------------------------------- #


def make(tmp_path):
    fake = FakeClient(PROFILE)
    s = Session(
        [PROFILE],
        client_factory=lambda p: fake,
        store=JsonFileStore(tmp_path / "tales"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
        app_state=AppState(tmp_path / "app_state.json"),
        log=GenerationLog(tmp_path / "logs"), write_logs=True,
    )
    s.configure(model="alpha-7b")
    return s, fake


def test_session_branches_over_http(tmp_path):
    s, fake = make(tmp_path)
    c = TestClient(create_app(s))
    fake.scripts.append([chunk("The bell rings.", finish="stop")])
    run(collect(s.generate("send", "I open the shop.")))
    first_user = s.tale.tree.path()[0].id
    st = c.post("/api/branch/new", json={"name": "Closed", "node_id": first_user}).json()
    assert [b["name"] for b in st["branches"]] == ["Main", "Closed"]
    assert [b["turns"] for b in st["branches"]] == [2, 1] and st["branches"][1]["active"]
    assert st["branches"][0]["last"] == "The bell rings." and len(st["turns"]) == 1
    main = st["branches"][0]["id"]
    st = c.post("/api/branch/switch", json={"id": main}).json()
    assert len(st["turns"]) == 2 and st["active_branch"] == main
    st = c.post("/api/branch/rename", json={"id": main, "name": "Open"}).json()
    assert st["branches"][0]["name"] == "Open"
    assert c.post("/api/branch/rename", json={"id": main, "name": ""}).status_code == 400
    st = c.post("/api/branch/delete", json={"id": main}).json()
    assert [b["name"] for b in st["branches"]] == ["Closed"] and st["active_branch"] is None
    on_disk = JsonFileStore(tmp_path / "tales").load(s.tale_name)  # autosaved
    assert [b["name"] for b in on_disk.tree.branches] == ["Closed"]


def test_rename_with_the_title_carries_chats_logs_and_state(tmp_path):
    s, fake = make(tmp_path)
    s.set_title("Night Deli")
    fake.scripts.append([chunk("Tessa looks up.", finish="stop")])
    run(collect(s.generate("send", "Hi.")))
    assert (tmp_path / "logs" / "Night Deli").is_dir()
    s.new_chat()  # attached to "Night Deli"
    fake.scripts.append([chunk("Sure.", finish="stop")])
    run(collect(s.generate("send", "Ideas?")))
    other = Chat(attached="Night Deli")
    other.tree.append("user", "x", origin="input")
    s.chat_store.save("chat-other", other)
    s.set_view("story")
    s.set_title("Day Deli")
    assert s.tale_name == "Day Deli"
    assert (tmp_path / "logs" / "Day Deli").is_dir() and not (tmp_path / "logs" / "Night Deli").exists()
    assert s.chat.tale_name == "Day Deli" and s.chat_store.load(s.chat_id).tale_name == "Day Deli"
    assert s.chat_store.load("chat-other").tale_name == "Day Deli"
    assert AppState(tmp_path / "app_state.json").get("last_tale") == "Day Deli"


def test_import_gets_its_own_file_without_overwriting(tmp_path):
    s, _ = make(tmp_path)
    s.import_tale(aid_native())
    first = s.tale_name
    assert first == "A Seat at the Grill" and not s.dirty
    r = s.import_tale(aid_native())
    assert r["saved_as"] == "A Seat at the Grill (2)"
    assert len(s.list_tales()) == 2


def test_library_export_and_import(tmp_path):
    s, fake = make(tmp_path / "a")
    s.set_title("Deli")
    fake.scripts.append([chunk("Hello.", finish="stop")])
    run(collect(s.generate("send", "Hi.")))
    s.new_chat()
    fake.scripts.append([chunk("Sure.", finish="stop")])
    run(collect(s.generate("send", "Ideas?")))
    lib = s.export_library()
    assert lib["format"] == LIBRARY_FORMAT and list(lib["tales"]) == ["Deli"] and len(lib["chats"]) == 1

    t, _ = make(tmp_path / "b")
    report = t.import_library(lib)
    assert report["added"] == ["tale Deli", f"chat {s.chat_id}"] and not report["errors"]
    assert t.import_library(lib)["identical"] == ["tale Deli", f"chat {s.chat_id}"]  # nothing duplicated

    changed = Tale.from_dict(lib["tales"]["Deli"])
    changed.context.summary = "different"
    lib2 = {**lib, "tales": {"Deli": changed.to_dict()}}
    report = t.import_library(lib2)
    assert report["renamed"] == ["tale Deli → Deli (2)"]
    assert t.store.load("Deli").context.summary == ""  # never overwritten
    chat_id = next(iter(lib["chats"]))
    changed_chat = Chat.from_dict(lib["chats"][chat_id])
    changed_chat.title = "other"
    report = t.import_library({**lib2, "tales": {"Deli": changed.to_dict()}, "chats": {chat_id: changed_chat.to_dict()}})
    renamed_chat = report["renamed"][-1].split(" → ")[1]
    # The changed Deli is here already (as "Deli (2)"): it is not added a third time,
    # and the chat follows its tale's name here.
    assert report["identical"] == ["tale Deli (here as Deli (2))"]
    assert not t.store.exists("Deli (3)")
    assert t.chat_store.load(renamed_chat).tale_name == "Deli (2)"
    # The same file again adds nothing at all.
    again = t.import_library({**lib2, "chats": {chat_id: changed_chat.to_dict()}})
    assert not again["added"] and not again["renamed"] and not again["errors"]
    assert len(t.chat_store.list()) == 2 and len(t.store.list()) == 2

    bad = t.import_library({"format": LIBRARY_FORMAT, "tales": {"x": {"nope": 1}}})
    assert bad["errors"] and not bad["added"]
    with pytest.raises(SessionError):
        t.import_library({"format": "other"})


def test_library_export_includes_unsaved_changes(tmp_path):
    s, _ = make(tmp_path)
    s.set_autosave(False)
    s.update_context({"summary": "only in memory"})
    lib = TestClient(create_app(s)).get("/api/library/export").json()
    assert lib["tales"]["Untitled"]["context"]["summary"] == "only in memory"
    st = TestClient(create_app(s)).post("/api/library/import", json={"data": lib}).json()
    assert st["import"]["added"] == ["tale Untitled"] and st["state"]["tale"]["name"] is None
