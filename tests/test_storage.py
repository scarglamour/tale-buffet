import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.model import AuthorsNote, Context, WorldInfoEntry
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.storage import (
    TaleNotFound,
    JsonFileStore,
    StorageError,
    name_from_title,
    validate_name,
)

from test_session import PROFILE, FakeClient, chunk, collect, path, run


def sample_tale() -> Tale:
    tale = Tale(
        title="The Deli — Night Shift",
        context=Context(
            instructions="Second person, present tense.",
            plot_essentials="Tessa owes the bank.",
            summary="Tessa runs a deli.",
            authors_note=AuthorsNote("Keep it tense.", depth=2, enabled=False),
            world_info=[WorldInfoEntry(id="wi1", title="Tessa", keys=["Tessa"], content="Tessa is 34.")],
        ),
    )
    u = tale.tree.append("user", "I open the shop.", origin="input")
    a = tale.tree.append("assistant", "The bell rings.", origin="generation", reasoning="think", model="m")
    tale.tree.add_sibling(a.id, "Rain.", origin="retry")
    tale.tree.edit(u.id, "I open the deli.")
    return tale


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("bad", ["", "  ", "../x", "a/b", "a\\b", ".hidden", "x.", "CON", "nul.txt", "a" * 101, "a:b",
                                 "nul .x", "CON  .backup", "com0", "LPT0.x", "COM¹", "lpt³ .x"])
def test_invalid_names_rejected(bad):
    with pytest.raises(StorageError):
        validate_name(bad)


@pytest.mark.parametrize("good", ["deli", "The Deli 2", "tessa_v1.2", "Mira's (draft)", "Ärger"])
def test_valid_names(good):
    assert validate_name(good) == good


def test_name_from_title_is_always_valid():
    for title in ["The Deli — Night Shift", "../../etc", "", "???", "CON", "  spaced  ", "a" * 300]:
        validate_name(name_from_title(title))
    assert name_from_title("The Deli — Night Shift") == "The Deli - Night Shift"
    assert name_from_title("A Place at the Table (🎭)") == "A Place at the Table"
    assert name_from_title("Deli (🎭) Night") == "Deli Night"
    assert name_from_title("Deli (part 2)") == "Deli (part 2)"


# --------------------------------------------------------------------------- #
# JSON store
# --------------------------------------------------------------------------- #


def test_round_trip_preserves_everything(tmp_path):
    store = JsonFileStore(tmp_path)
    tale = sample_tale()
    store.save("deli", tale)
    loaded = store.load("deli")
    assert loaded.to_dict() == tale.to_dict()
    # roles survive the round trip, including on the edited turn
    assert [(n.role, n.meta.edited) for n in loaded.tree.path()] == [("user", True), ("assistant", False)]


def test_file_matches_spec_layout(tmp_path):
    store = JsonFileStore(tmp_path)
    store.save("deli", sample_tale())
    data = json.loads((tmp_path / "deli.json").read_text(encoding="utf-8"))
    assert set(data) == {"version", "kind", "title", "context", "tree", "cursor", "settings_override"}
    assert data["version"] == 1
    assert data["context"]["authors_note"] == {"text": "Keep it tense.", "depth": 2, "enabled": False}
    assert data["cursor"] in data["tree"]["nodes"]


def test_save_is_atomic_and_leaves_no_temp_files(tmp_path, monkeypatch):
    store = JsonFileStore(tmp_path)
    store.save("deli", sample_tale())
    before = (tmp_path / "deli.json").read_text(encoding="utf-8")

    bad = sample_tale()
    monkeypatch.setattr(bad, "to_dict", lambda: {"x": object()})  # not JSON-serializable
    with pytest.raises(TypeError):
        store.save("deli", bad)
    assert (tmp_path / "deli.json").read_text(encoding="utf-8") == before
    assert [p.name for p in tmp_path.iterdir()] == ["deli.json"]


def test_list_sorted_newest_first_and_reports_broken_files(tmp_path):
    import os

    store = JsonFileStore(tmp_path)
    store.save("old", Tale(title="Old"))
    store.save("new", Tale(title="New"))
    os.utime(tmp_path / "old.json", (1_000_000, 1_000_000))
    (tmp_path / "broken.json").write_text("{nope", encoding="utf-8")
    os.utime(tmp_path / "broken.json", (500_000, 500_000))
    infos = store.list()
    assert [(i.name, i.title) for i in infos] == [("new", "New"), ("old", "Old"), ("broken", "")]
    assert infos[2].error and infos[0].error is None


def test_list_missing_directory_is_empty(tmp_path):
    assert JsonFileStore(tmp_path / "nope").list() == []


def test_load_errors(tmp_path):
    store = JsonFileStore(tmp_path)
    with pytest.raises(TaleNotFound):
        store.load("missing")
    (tmp_path / "bad.json").write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(StorageError, match="not a tale"):
        store.load("bad")
    (tmp_path / "v9.json").write_text(json.dumps({"version": 9, "tree": {}}), encoding="utf-8")
    with pytest.raises(StorageError, match="version"):
        store.load("v9")
    with pytest.raises(StorageError):
        store.load("../outside")


def test_delete(tmp_path):
    store = JsonFileStore(tmp_path)
    store.save("deli", Tale())
    store.delete("deli")
    assert not store.exists("deli")
    with pytest.raises(TaleNotFound):
        store.delete("deli")


# --------------------------------------------------------------------------- #
# Session: save / open / autosave / context
# --------------------------------------------------------------------------- #


def make(tmp_path):
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, store=JsonFileStore(tmp_path))
    s.configure(model="alpha-7b")
    return s, fake


def test_new_tale_gets_its_file_with_the_first_change(tmp_path):
    s, _ = make(tmp_path)
    s.configure(model="beta-7b")  # choosing a model for an empty "Untitled" makes no file
    assert s.tale_name is None and list(tmp_path.iterdir()) == []
    run(collect(s.generate("send", "hi")))
    assert s.tale_name == "Untitled" and not s.dirty
    assert len(JsonFileStore(tmp_path).load("Untitled").tree.path()) == 2
    s.new_tale()  # the next one does not overwrite it
    s.update_context({"summary": "x"})
    assert s.tale_name == "Untitled (2)"


def test_without_autosave_a_new_tale_stays_unsaved(tmp_path):
    s, _ = make(tmp_path)
    s.set_autosave(False)
    run(collect(s.generate("send", "hi")))
    assert s.dirty and s.tale_name is None
    assert list(tmp_path.iterdir()) == []


def test_file_named_after_the_title_follows_it(tmp_path):
    s, _ = make(tmp_path)
    s.set_title("Night Shift")
    assert s.tale_name == "Night Shift"
    s.set_title("Day Shift")
    assert s.tale_name == "Day Shift" and not (tmp_path / "Night Shift.json").exists()
    assert JsonFileStore(tmp_path).load("Day Shift").title == "Day Shift"
    s.save_tale("my copy")  # a name set otherwise follows from the next title change
    s.set_title("Evening")
    assert s.tale_name == "Evening" and not (tmp_path / "my copy.json").exists()


def test_first_save_names_from_title_and_then_autosaves(tmp_path):
    s, fake = make(tmp_path)
    s.set_title("Night Shift")
    assert s.save_tale() == "Night Shift"
    assert not s.dirty
    fake.scripts.append([chunk("The bell.", finish="stop")])
    run(collect(s.generate("send", "I open the shop.")))
    assert not s.dirty
    on_disk = JsonFileStore(tmp_path).load("Night Shift")
    assert [(n.role, n.content) for n in on_disk.tree.path()] == path(s)


def test_failed_generation_does_not_touch_the_file(tmp_path):
    from tale_buffet.client import ApiError

    s, fake = make(tmp_path)
    s.save_tale("deli")
    before = (tmp_path / "deli.json").read_bytes()
    fake.scripts.append(ApiError("boom"))
    run(collect(s.generate("send", "hi")))
    assert (tmp_path / "deli.json").read_bytes() == before
    assert not s.dirty


def test_autosave_off_keeps_dirty_until_saved(tmp_path):
    s, _ = make(tmp_path)
    s.save_tale("deli")
    s.set_autosave(False)
    s.set_title("Changed")
    assert s.dirty
    assert JsonFileStore(tmp_path).load("deli").title == "Untitled"
    s.set_autosave(True)  # turning it back on flushes
    assert not s.dirty
    assert JsonFileStore(tmp_path).load("deli").title == "Changed"


def test_save_as_refuses_to_overwrite_another_file(tmp_path):
    s, _ = make(tmp_path)
    JsonFileStore(tmp_path).save("other", Tale(title="Other"))
    with pytest.raises(SessionError) as e:
        s.save_tale("other")
    assert e.value.status == 409
    assert JsonFileStore(tmp_path).load("other").title == "Other"
    s.save_tale("other", overwrite=True)
    assert s.tale_name == "other"
    s.save_tale()  # own file: no overwrite flag needed


def test_save_invalid_name(tmp_path):
    s, _ = make(tmp_path)
    with pytest.raises(SessionError):
        s.save_tale("../x")
    assert s.tale_name is None


def test_open_replaces_tale_and_resets_transient_state(tmp_path):
    JsonFileStore(tmp_path).save("deli", sample_tale())
    s, _ = make(tmp_path)
    s.runaway = {"node_id": "x", "trimmed": ""}
    rev = s.tale_rev
    s.open_tale("deli")
    assert s.tale_name == "deli" and not s.dirty and s.runaway is None
    assert s.tale_rev == rev + 1
    assert path(s) == [("user", "I open the deli."), ("assistant", "Rain.")]
    with pytest.raises(SessionError) as e:
        s.open_tale("missing")
    assert e.value.status == 404
    assert s.tale_name == "deli"  # failed open changes nothing


def test_open_and_new_rejected_while_generating(tmp_path):
    s, _ = make(tmp_path)
    s.generating = True
    with pytest.raises(SessionError):
        s.new_tale()
    with pytest.raises(SessionError):
        s.open_tale("x")


def test_new_tale(tmp_path):
    s, _ = make(tmp_path)
    s.save_tale("deli")
    s.new_tale("Fresh")
    assert s.tale.title == "Fresh" and s.tale_name is None and path(s) == []


def test_delete_current_starts_a_new_one(tmp_path):
    s, _ = make(tmp_path)
    s.save_tale("deli")
    s.delete_tale("deli")
    assert s.tale_name is None and not s.dirty and s.tale.title == "Untitled"
    assert not (tmp_path / "deli.json").exists()


def test_update_context_validates_and_reaches_the_prompt(tmp_path):
    s, fake = make(tmp_path)
    ctx = sample_tale().context.to_dict()
    ctx["instructions"] = "Be terse."
    s.update_context(ctx)
    got = s.context_dict()
    assert got["world_info"][0].pop("updated_at")  # a new card: stamped (section 18)
    assert got == ctx
    stamp = s.tale.context.world_info[0].updated_at
    s.update_context(s.context_dict())  # unchanged: keeps its time
    assert s.tale.context.world_info[0].updated_at == stamp
    run(collect(s.generate("send", "Tessa waves.")))
    system = fake.requests[-1]["messages"][0]
    assert system["role"] == "system"
    assert "Be terse." in system["content"] and "Tessa is 34." in system["content"]

    kept = s.context_dict()
    bad = dict(ctx, authors_note={"text": "", "depth": -1})
    with pytest.raises(SessionError):
        s.update_context(bad)
    assert s.context_dict() == kept  # unchanged


def test_context_edit_allowed_while_generating(tmp_path):
    s, _ = make(tmp_path)
    s.generating = True
    s.update_context({"summary": "m"})
    assert s.tale.context.summary == "m"


def test_session_without_store():
    s = Session([PROFILE], client_factory=lambda p: FakeClient(p))
    s.set_title("x")  # no autosave, no crash
    with pytest.raises(SessionError):
        s.save_tale()


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


def test_http_tale_endpoints(tmp_path):
    s, _ = make(tmp_path)
    c = TestClient(create_app(s))
    r = c.post("/api/title", json={"title": "Deli"})
    assert r.json()["tale"]["name"] == "Deli" and r.json()["tale"]["dirty"] is False
    r = c.post("/api/tale/save", json={})
    tale = r.json()["tale"]
    # The file's modified time: the left panel re-sorts when it changes (2026-12-15).
    assert tale.pop("modified") == s.store.modified("Deli") is not None
    assert tale == {
        "name": "Deli", "dirty": False, "autosave": True, "save_error": None, "rev": 0, "storage": True, "open_note": None,
        "guard": f"{s.instance}-0", "read_only": None,
    }
    ctx = c.get("/api/context").json()
    ctx["summary"] = "Tessa runs a deli."
    assert c.post("/api/context", json=ctx).status_code == 200
    assert JsonFileStore(tmp_path).load("Deli").context.summary == "Tessa runs a deli."
    assert c.post("/api/context", json={"authors_note": {"depth": -2}}).status_code == 400

    assert c.get("/api/tales").json()["tales"][0]["name"] == "Deli"
    assert c.post("/api/tale/new", json={"title": "B"}).json()["title"] == "B"
    assert c.post("/api/autosave", json={"on": False}).status_code == 404  # the switch is gone
    r = c.post("/api/tale/open", json={"name": "Deli"})
    assert r.json()["tale"]["rev"] == 2
    assert c.post("/api/tale/open", json={"name": "nope"}).status_code == 404
    assert c.post("/api/tale/delete", json={"name": "Deli"}).json()["tale"]["name"] is None


def test_a_file_nested_too_deep_is_unreadable_not_a_server_error(tmp_path):
    """Python's json raises RecursionError (not ValueError) past about 1000
    levels: one such file made the whole Open list fail."""
    store = JsonFileStore(tmp_path)
    store.save("Good", Tale(title="Good"))
    (tmp_path / "Deep.json").write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    by_name = {i.name: i for i in store.list()}
    assert by_name["Good"].error is None and by_name["Deep"].error.startswith("unreadable")
    with pytest.raises(StorageError, match="cannot read Deep.json"):
        store.load("Deep")
