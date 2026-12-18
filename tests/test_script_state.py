"""Section 18, data model: script code in the tale, script data per turn."""

import json

import pytest

from tale_buffet.tale import Tale
from tale_buffet.model import LEGACY_SCRIPT_ID, ModelError, Script, Scripts, ScriptSnapshot, WorldInfoEntry
from tale_buffet.script_state import (
    adopt_card,
    purge_script_states,
    card_origin,
    effective_world_info,
    purge_card,
    snapshot_at,
    store_snapshot,
)
from tale_buffet.tree import TurnTree

from test_session import make_session


SID = "s1"  # the script's id in these tests


def snap(state=None, **cards):
    return ScriptSnapshot(states={SID: state} if state else {}, cards={
        cid: None if c is None else WorldInfoEntry(id=cid, title=c, content=c) for cid, c in cards.items()
    })


def story():
    """root -> u1 -> a1 -> u2 -> a2, plus a retry a1b of a1."""
    t = TurnTree()
    u1 = t.append("user", "u1", origin="input")
    a1 = t.append("assistant", "a1", origin="generation")
    u2 = t.append("user", "u2", origin="input")
    a2 = t.append("assistant", "a2", origin="generation")
    a1b = t.add_sibling(a1.id, "a1b", origin="retry", move_cursor=False)
    return t, u1, a1, u2, a2, a1b


# --------------------------------------------------------------------------- #
# The file format
# --------------------------------------------------------------------------- #


def test_files_without_scripts_are_unchanged():
    a = Tale(title="Deli")
    a.tree.append("user", "Hi", origin="input")
    d = a.to_dict()
    assert "scripts" not in d
    assert all("script" not in n for n in d["tree"]["nodes"].values())
    assert Tale.from_dict(d).to_dict() == d


def test_scripts_and_snapshots_round_trip():
    a = Tale(title="Deli", scripts=Scripts(items=[
        Script(id=SID, name="One", library="const x = 1;", input="const modifier = (text) => ({ text });")]))
    node = a.tree.append("user", "Hi", origin="input")
    node.script = snap({"turns": 1, "memory": {"authorsNote": "rain"}}, c1="A card", u9=None)
    d = json.loads(json.dumps(a.to_dict()))
    assert d["scripts"] == {"enabled": True, "items": [{
        "id": SID, "name": "One", "enabled": True, "library": "const x = 1;",
        "input": "const modifier = (text) => ({ text });", "context": "", "output": ""}]}
    again = Tale.from_dict(d)
    assert again.to_dict() == d
    got = again.tree.get(node.id).script
    assert got.state_of(SID) == {"turns": 1, "memory": {"authorsNote": "rain"}}
    assert got.cards["c1"].content == "A card" and got.cards["u9"] is None


def test_disabled_scripts_are_kept():
    a = Tale(scripts=Scripts(enabled=False, items=[Script(id=SID, enabled=False, output="x")]))
    assert Tale.from_dict(a.to_dict()).scripts == a.scripts


def test_files_from_before_several_scripts_are_read_as_one_script():
    a = Tale(title="Deli")
    node = a.tree.append("user", "Hi", origin="input")
    d = a.to_dict()
    d["scripts"] = {"enabled": True, "library": "const x = 1;", "input": "", "context": "", "output": "x"}
    d["tree"]["nodes"][node.id]["script"] = {"state": {"n": 1}, "cards": {}}
    old = Tale.from_dict(d)
    assert [(s.id, s.library, s.output) for s in old.scripts.items] == [(LEGACY_SCRIPT_ID, "const x = 1;", "x")]
    assert old.tree.get(node.id).script.states == {LEGACY_SCRIPT_ID: {"n": 1}}
    assert "items" in old.to_dict()["scripts"]  # written in the new layout


def test_a_state_without_its_script_gets_an_empty_script():
    a = Tale(title="Deli")
    a.tree.append("user", "Hi", origin="input").script = snap({"n": 1})
    again = Tale.from_dict(a.to_dict())
    assert [(s.id, s.is_empty()) for s in again.scripts.items] == [(SID, True)]  # kept for when code is loaded


def test_several_scripts_keep_their_order_and_own_states():
    one, two = Script(id="a", name="A", input="x"), Script(id="b", name="B", input="y", enabled=False)
    scripts = Scripts(items=[one, two])
    assert scripts.active("input") == [one] and scripts.active("output") == []
    assert Scripts(enabled=False, items=[one]).active("input") == []
    assert scripts.name_of("b") == "B" and Scripts(items=[Script(id="c")]).name_of("c") == "Script 1"


@pytest.mark.parametrize("bad", [
    {"scripts": "code"},
    {"scripts": {"input": 5}},
    {"scripts": {"onInput": "x"}},
    {"scripts": {"items": [{"id": "a"}, {"id": "a"}]}},
    {"scripts": {"items": [{"id": "a", "onInput": "x"}]}},
])
def test_malformed_scripts_are_refused(bad):
    with pytest.raises(ModelError):
        Tale.from_dict({**Tale().to_dict(), **bad})


@pytest.mark.parametrize("bad", [
    "state",
    {"state": [1]},
    {"states": {"s1": [1]}},
    {"cards": []},
    {"cards": {"c1": "text"}},
    {"cards": {"c1": {"id": "other", "content": "x"}}},
])
def test_malformed_snapshots_are_refused(bad):
    a = Tale()
    node = a.tree.append("user", "Hi", origin="input")
    d = a.to_dict()
    d["tree"]["nodes"][node.id]["script"] = bad
    with pytest.raises(ValueError):
        Tale.from_dict(d)


# --------------------------------------------------------------------------- #
# Which data applies: the snapshot at the cursor
# --------------------------------------------------------------------------- #


def test_turns_without_a_snapshot_inherit_their_parents():
    t, u1, a1, u2, a2, a1b = story()
    assert snapshot_at(t).to_dict() == ScriptSnapshot().to_dict()
    u1.script = snap({"n": 1})
    assert snapshot_at(t, a2.id).state_of(SID) == {"n": 1}
    a1.script = snap({"n": 2})
    assert snapshot_at(t, a2.id).state_of(SID) == {"n": 2}  # nearest wins
    assert snapshot_at(t, a1b.id).state_of(SID) == {"n": 1}  # the retry starts from the user turn's data


def test_undo_retry_and_branches_need_no_revert():
    t, u1, a1, u2, a2, a1b = story()
    u1.script = snap({"n": 1})
    a1.script = snap({"n": 2})
    a2.script = snap({"n": 4})
    assert snapshot_at(t).state_of(SID) == {"n": 4}
    t.undo()
    t.undo()
    assert snapshot_at(t).state_of(SID) == {"n": 2}  # Undo is the revert
    t.select_sibling(a1.id, 1)
    assert snapshot_at(t).state_of(SID) == {"n": 1}  # the other version has its own world
    t.select_sibling(a1b.id, 0)
    assert snapshot_at(t).state_of(SID) == {"n": 4}  # and switching back restores this one


def test_store_snapshot_keeps_only_changes():
    t, u1, a1, *_ = story()
    assert store_snapshot(t, u1.id, snap({"n": 1})) is True
    assert store_snapshot(t, a1.id, snap({"n": 1})) is False and a1.script is None  # same as inherited
    assert store_snapshot(t, a1.id, snap({"n": 2})) is True
    given = snap({"n": 3})
    store_snapshot(t, a1.id, given)
    given.states[SID]["n"] = 99  # the stored copy is the tree's own
    assert a1.script.state_of(SID) == {"n": 3}


# --------------------------------------------------------------------------- #
# World Info: the user's entries with the scripts' cards laid over them
# --------------------------------------------------------------------------- #


def base():
    return [WorldInfoEntry(id="u1", title="Tessa", content="Tessa runs a deli."),
            WorldInfoEntry(id="u2", title="Deli", content="The deli is small."),
            WorldInfoEntry(id="u3", title="Town", content="A quiet town.")]


def test_effective_world_info():
    s = snap(s1="Script card", u2="The deli burned down.", u3=None)
    wi = effective_world_info(base(), s)
    assert [(e.id, e.content) for e in wi] == [
        ("u1", "Tessa runs a deli."), ("u2", "The deli burned down."), ("s1", "Script card")]
    assert [e.content for e in effective_world_info(base(), ScriptSnapshot())] == [e.content for e in base()]
    assert [card_origin(base(), s, i) for i in ("u1", "u2", "u3", "s1", "nope")] == [
        "user", "script_changed", "script_removed", "script", None]


def test_effective_world_info_never_changes_the_users_entries():
    b = base()
    effective_world_info(b, snap(u1="changed"))
    assert b[0].content == "Tessa runs a deli."


# --------------------------------------------------------------------------- #
# The user deletes or takes over a card
# --------------------------------------------------------------------------- #


def test_purge_removes_a_card_from_every_turn_and_branch():
    t, u1, a1, u2, a2, a1b = story()
    u1.script = snap({"n": 1}, u2="v1")
    a1.script = snap({"n": 1}, u2="v2", s1="mine")
    a1b.script = snap({"n": 1}, u2="v3")
    assert purge_card(t, "u2") == 3
    assert snapshot_at(t, a2.id).cards.keys() == {"s1"}
    assert u1.script.state_of(SID) == {"n": 1} and "u2" not in u1.script.cards
    assert a1b.script is None  # now the same as its parent's: dropped
    assert purge_card(t, "u2") == 0


def test_deleting_a_users_card_removes_the_scripts_versions(tmp_path):
    s, _ = make_session()
    s.update_context({"world_info": [e.to_dict() for e in base()]})
    node = s.tale.tree.append("user", "Hi", origin="input")
    node.script = snap({}, u2="script version", s1="script card")
    s.update_context({"world_info": [e.to_dict() for e in base() if e.id != "u2"]})
    assert node.script.cards.keys() == {"s1"}
    wi = effective_world_info(s.tale.context.world_info, snapshot_at(s.tale.tree))
    assert [e.id for e in wi] == ["u1", "u3", "s1"]  # the deleted card does not come back


def test_adopting_a_script_card_makes_it_the_users():
    t, u1, a1, u2, a2, a1b = story()
    u1.script = snap({}, s1="settings v1")
    a1.script = snap({}, s1="settings v2")
    wi = base()
    entry = adopt_card(wi, t, "s1")
    assert entry.content == "settings v2" and wi[-1] is entry  # as it is at the cursor
    assert snapshot_at(t).cards == {} and u1.script is None and a1.script is None
    t.undo()
    t.undo()
    t.undo()
    assert [e.content for e in effective_world_info(wi, snapshot_at(t))][-1] == "settings v2"  # no longer reverts


def test_adopting_the_scripts_version_of_a_users_card_replaces_it():
    t, u1, *_ = story()
    u1.script = snap({}, u2="The deli burned down.")
    wi = base()
    adopt_card(wi, t, "u2")
    assert [e.content for e in wi] == ["Tessa runs a deli.", "The deli burned down.", "A quiet town."]
    assert u1.script is None


def test_adopting_needs_a_card_that_exists_there():
    t, u1, *_ = story()
    u1.script = snap({}, u3=None)
    wi = base()
    assert adopt_card(wi, t, "u1") is wi[0]  # already the user's
    with pytest.raises(KeyError):
        adopt_card(wi, t, "u3")  # removed by the scripts at this point
    with pytest.raises(KeyError):
        adopt_card(wi, t, "nope")


# --------------------------------------------------------------------------- #
# Who controls a card: notices and the World Info tab
# --------------------------------------------------------------------------- #


from tale_buffet.script_state import control_changes, script_touched  # noqa: E402


def test_control_changes_names_cards_that_change_hands():
    base = [WorldInfoEntry(id="cfg", title="Configure"), WorldInfoEntry(id="old", title="Old")]
    before = snap(own="Own")
    after = snap(own="Own v2", cfg="Configure v2", old=None, new="New")
    assert control_changes(base, before, after) == [
        {"id": "cfg", "title": "Configure v2", "change": "took_over"},
        {"id": "old", "title": "Old", "change": "hid"},
        {"id": "new", "title": "New", "change": "added"},
    ]  # "own" was the scripts' already: rewriting it is no notice


def test_control_changes_is_quiet_when_the_scripts_keep_control():
    base = [WorldInfoEntry(id="cfg", title="Configure")]
    assert control_changes(base, snap(cfg="v1"), snap(cfg="v2")) == []
    assert control_changes(base, snap(), snap()) == []


def test_script_touched_covers_every_branch():
    t, u1, a1, u2, a2, a1b = story()
    s1 = snap(cfg="x")
    s1.cards["cfg"].type = "Settings"
    store_snapshot(t, a1b.id, s1)  # a branch the cursor is not on
    store_snapshot(t, a2.id, snap(gone=None))
    assert script_touched(t) == ({"cfg", "gone"}, {"settings"})


def test_removing_a_script_removes_its_state_from_every_turn():
    t, u1, a1, u2, a2, a1b = story()
    u1.script = ScriptSnapshot(states={"keep": {"n": 1}, "gone": {"n": 1}})
    a1b.script = ScriptSnapshot(states={"keep": {"n": 1}, "gone": {"n": 2}})
    assert purge_script_states(t, {"gone"}) == 2
    assert u1.script.states == {"keep": {"n": 1}}
    assert a1b.script is None  # left equal to its parent's: dropped
