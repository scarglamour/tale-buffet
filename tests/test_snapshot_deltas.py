"""Script snapshots stored as deltas in the tale file
(docs/plans/2026-11-19-snapshot-deltas.md, section 18 "Data")."""

import json
from pathlib import Path

import pytest

from tale_buffet.tale import Tale
from tale_buffet.model import ModelError, Script, Scripts, ScriptSnapshot, WorldInfoEntry
from tale_buffet.script_state import (
    KEYFRAME_EVERY,
    adopt_card,
    apply_delta,
    make_delta,
    purge_card,
    purge_script_states,
    snapshot_at,
)

SID = "s1"


def card(cid, text, **kw):
    return WorldInfoEntry(id=cid, title=cid.upper(), content=text, **kw)


def dump(snapshot):
    """Strict comparison: values, types and key order."""
    return json.dumps(None if snapshot is None else snapshot.to_dict())


def reload(tale):
    """Save and load, through real JSON."""
    return Tale.from_dict(json.loads(json.dumps(tale.to_dict())))


def assert_same_snapshots(a, b):
    assert set(a.tree.nodes) == set(b.tree.nodes)
    for nid, node in a.tree.nodes.items():
        assert dump(node.script) == dump(b.tree.nodes[nid].script), nid


def chain(snaps, scripts=True):
    """A tale with one turn per snapshot (None: no snapshot on that turn)."""
    a = Tale(title="T", scripts=Scripts(items=[Script(id=SID, name="S")] if scripts else []))
    nodes = []
    for i, s in enumerate(snaps):
        n = a.tree.append("user" if i % 2 == 0 else "assistant", f"t{i}", origin="input" if i % 2 == 0 else "generation")
        n.script = s
        nodes.append(n)
    return a, nodes


# --------------------------------------------------------------------------- #
# make_delta / apply_delta
# --------------------------------------------------------------------------- #


def test_delta_of_equal_snapshots_is_empty():
    s = ScriptSnapshot(states={SID: {"a": 1}}, cards={"c": card("c", "x")})
    assert make_delta(s, s.copy()) == {}


@pytest.mark.parametrize("base,new", [
    # a new script, a removed script
    (ScriptSnapshot(), ScriptSnapshot(states={SID: {"a": 1}})),
    (ScriptSnapshot(states={SID: {"a": 1}, "s2": {}}), ScriptSnapshot(states={SID: {"a": 1}})),
    # keys at depth, whole arrays, types that compare equal in Python
    (ScriptSnapshot(states={SID: {"t": {"x": {"y": 1, "z": [1, 2]}, "k": 1}}}),
     ScriptSnapshot(states={SID: {"t": {"x": {"y": 2, "z": [1, 2, 3]}, "k": True}}})),
    (ScriptSnapshot(states={SID: {"n": 1}}), ScriptSnapshot(states={SID: {"n": 1.0}})),
    (ScriptSnapshot(states={SID: {"n": {"a": 1}}}), ScriptSnapshot(states={SID: {"n": [1]}})),
    (ScriptSnapshot(states={SID: {"n": None}}), ScriptSnapshot(states={SID: {}})),
    # cards: a field, a new card, removed by the scripts (null), left the snapshot (unset)
    (ScriptSnapshot(cards={"c": card("c", "x")}), ScriptSnapshot(cards={"c": card("c", "y", type="class")})),
    (ScriptSnapshot(cards={"c": card("c", "x", type="class")}), ScriptSnapshot(cards={"c": card("c", "x")})),
    (ScriptSnapshot(cards={"c": card("c", "x")}), ScriptSnapshot(cards={"c": None})),
    (ScriptSnapshot(cards={"c": None}), ScriptSnapshot(cards={"c": card("c", "x")})),
    (ScriptSnapshot(cards={"c": None}), ScriptSnapshot(cards={})),
    (ScriptSnapshot(cards={"c": card("c", "x")}), ScriptSnapshot(cards={"c": card("c", "x"), "d": card("d", "y")})),
])
def test_apply_rebuilds_exactly(base, new):
    delta = json.loads(json.dumps(make_delta(base, new)))
    assert delta
    assert dump(apply_delta(base, delta)) == dump(new)


def test_null_card_and_unset_card_stay_distinct():
    base = ScriptSnapshot(cards={"c": card("c", "x")})
    hidden = make_delta(base, ScriptSnapshot(cards={"c": None}))
    gone = make_delta(base, ScriptSnapshot(cards={}))
    assert hidden == {"set": [{"path": ["cards", "c"], "value": None}]}
    assert gone == {"unset": [["cards", "c"]]}
    assert apply_delta(base, hidden).cards == {"c": None}
    assert apply_delta(base, gone).cards == {}


def test_ids_with_dots_and_odd_characters():
    sid, cid = "lib.v2", "card.with.dots/and spaces"
    base = ScriptSnapshot(states={sid: {"a.b": {"c.d": 1}}}, cards={cid: card(cid, "x")})
    new = ScriptSnapshot(states={sid: {"a.b": {"c.d": 2}}}, cards={cid: card(cid, "y")})
    delta = make_delta(base, new)
    assert {"path": ["states", sid, "a.b", "c.d"], "value": 2} in delta["set"]
    assert {"path": ["cards", cid, "content"], "value": "y"} in delta["set"]
    assert dump(apply_delta(base, delta)) == dump(new)


def test_key_and_card_order_survive():
    base = ScriptSnapshot(states={SID: {"a": 1, "b": 2}},
                          cards={"c1": card("c1", "x"), "c2": card("c2", "y")})
    # A card removed and added again goes to the end; so does a state key.
    new = ScriptSnapshot(states={SID: {"b": 2, "a": 1}},
                         cards={"c2": card("c2", "y"), "c1": card("c1", "x")})
    delta = make_delta(base, new)
    assert set(delta) == {"order"}
    rebuilt = apply_delta(base, delta)
    assert list(rebuilt.cards) == ["c2", "c1"] and list(rebuilt.states[SID]) == ["b", "a"]


def test_apply_does_not_change_its_base():
    base = ScriptSnapshot(states={SID: {"t": {"x": 1}}})
    before = dump(base)
    apply_delta(base, make_delta(base, ScriptSnapshot(states={SID: {"t": {"x": 2}}})))
    assert dump(base) == before


@pytest.mark.parametrize("delta", [
    [],
    {"bogus": []},
    {"set": [{"path": ["states", SID, "a"]}]},  # no value
    {"set": [{"path": "states.s1.a", "value": 1}]},  # dotted string, not a list
    {"set": [{"path": ["states"], "value": 1}]},
    {"set": [{"path": ["memory", "x"], "value": 1}]},
    {"set": [{"path": ["cards", "c", "content", "deeper"], "value": 1}]},
    {"set": [{"path": ["states", "missing", "a"], "value": 1}]},  # parent not in the base
    {"unset": [["states", SID, "missing"]]},
    {"unset": [["cards", 3]]},
    {"order": [{"path": ["cards"], "keys": ["c", "extra"]}]},
    {"order": [{"path": ["cards", "c"], "keys": []}]},
    {"set": [{"path": ["cards", "c", "keys"], "value": "not a list"}]},  # the card no longer type-checks
])
def test_a_delta_that_does_not_fit_is_a_model_error(delta):
    base = ScriptSnapshot(states={SID: {"a": 1}}, cards={"c": card("c", "x")})
    with pytest.raises(ModelError):
        apply_delta(base, delta)


# --------------------------------------------------------------------------- #
# The tale file
# --------------------------------------------------------------------------- #


def test_file_stores_deltas_and_loads_whole_snapshots():
    s1 = ScriptSnapshot(states={SID: {"turns": 1, "big": "x" * 1000}}, cards={"c": card("c", "x" * 500)})
    s2 = ScriptSnapshot(states={SID: {"turns": 2, "big": "x" * 1000}}, cards={"c": card("c", "x" * 500)})
    a, (n1, n2, n3) = chain([s1, None, s2])
    d = a.to_dict()
    nodes = d["tree"]["nodes"]
    assert d["version"] == 2
    assert "script" in nodes[n1.id] and "script_delta" not in nodes[n1.id]  # first: a keyframe
    assert "script" not in nodes[n2.id] and "script_delta" not in nodes[n2.id]
    assert nodes[n3.id]["script_delta"] == {"set": [{"path": ["states", SID, "turns"], "value": 2}]}
    again = reload(a)
    assert_same_snapshots(a, again)
    assert dump(snapshot_at(again.tree, n2.id)) == dump(s1)
    assert again.to_dict() == json.loads(json.dumps(d))


def test_files_without_deltas_stay_version_1():
    a, _ = chain([ScriptSnapshot(states={SID: {"a": 1}})])
    assert a.to_dict()["version"] == 1  # one snapshot: a keyframe only
    plain = Tale(title="T")
    plain.tree.append("user", "Hi", origin="input")
    assert plain.to_dict()["version"] == 1


def test_version_1_files_load_and_are_written_as_version_2():
    a, nodes = chain([ScriptSnapshot(states={SID: {"n": i}}) for i in range(3)])
    v1 = a.to_dict()
    for n in nodes:  # as an older version wrote it: every snapshot whole
        v1["tree"]["nodes"][n.id].pop("script_delta", None)
        v1["tree"]["nodes"][n.id]["script"] = n.script.to_dict()
    v1["version"] = 1
    loaded = Tale.from_dict(v1)
    assert_same_snapshots(a, loaded)
    assert loaded.to_dict()["version"] == 2


def test_legacy_one_script_layout_loads_and_is_written_with_deltas():
    a = Tale(title="T")
    n1 = a.tree.append("user", "a", origin="input")
    n2 = a.tree.append("assistant", "b", origin="generation")
    d = a.to_dict()
    d["scripts"] = {"enabled": True, "library": "x", "input": "", "context": "", "output": ""}
    d["tree"]["nodes"][n1.id]["script"] = {"state": {"n": 1, "keep": "k"}, "cards": {}}
    d["tree"]["nodes"][n2.id]["script"] = {"state": {"n": 2, "keep": "k"}, "cards": {}}
    old = Tale.from_dict(d)
    out = old.to_dict()
    assert out["version"] == 2
    assert out["tree"]["nodes"][n2.id]["script_delta"] == {"set": [{"path": ["states", "script-1", "n"], "value": 2}]}
    assert_same_snapshots(old, reload(old))


def test_branches_each_get_a_delta_against_the_shared_parent():
    a, (u1,) = chain([ScriptSnapshot(states={SID: {"n": 0}})])
    a1 = a.tree.append("assistant", "a1", origin="generation")
    a1.script = ScriptSnapshot(states={SID: {"n": 1}})
    a1b = a.tree.add_sibling(a1.id, "a1b", origin="retry", move_cursor=False)
    a1b.script = ScriptSnapshot(states={SID: {"n": 2}})
    nodes = a.to_dict()["tree"]["nodes"]
    assert nodes[a1.id]["script_delta"] == {"set": [{"path": ["states", SID, "n"], "value": 1}]}
    assert nodes[a1b.id]["script_delta"] == {"set": [{"path": ["states", SID, "n"], "value": 2}]}
    assert_same_snapshots(a, reload(a))


def test_keyframes_limit_how_far_a_delta_reaches():
    a, nodes = chain([ScriptSnapshot(states={SID: {"n": i}}) for i in range(KEYFRAME_EVERY * 2 + 1)])
    raw = a.to_dict()["tree"]["nodes"]
    keyframes = [i for i, n in enumerate(nodes) if "script" in raw[n.id]]
    assert keyframes == [0, KEYFRAME_EVERY, KEYFRAME_EVERY * 2]
    assert all("script_delta" in raw[n.id] for i, n in enumerate(nodes) if i not in keyframes)
    assert_same_snapshots(a, reload(a))


def test_a_snapshot_equal_to_its_parents_is_not_written():
    s = ScriptSnapshot(states={SID: {"n": 1}})
    a, (n1, n2) = chain([s, s.copy()])
    raw = a.to_dict()["tree"]["nodes"][n2.id]
    assert "script" not in raw and "script_delta" not in raw
    assert dump(snapshot_at(reload(a).tree, n2.id)) == dump(s)


def test_a_damaged_delta_names_its_node():
    a, (n1, n2) = chain([ScriptSnapshot(states={SID: {"n": 1}}), ScriptSnapshot(states={SID: {"n": 2}})])
    d = a.to_dict()
    d["tree"]["nodes"][n2.id]["script_delta"] = {"unset": [["states", SID, "nope"]]}
    with pytest.raises(ModelError, match=n2.id):
        Tale.from_dict(d)
    d["tree"]["nodes"][n2.id]["script_delta"] = {"set": [{"path": ["states", SID, "n"], "value": 3}]}
    d["tree"]["nodes"][n2.id]["script"] = {"states": {}, "cards": {}}
    with pytest.raises(ModelError, match="both"):
        Tale.from_dict(d)


def test_a_damaged_delta_does_not_reach_past_a_keyframe():
    """Nodes after a keyframe do not depend on anything above it: dropping the
    damaged delta is enough to recover them unchanged."""
    a, nodes = chain([ScriptSnapshot(states={SID: {"n": i}}) for i in range(KEYFRAME_EVERY + 3)])
    d = a.to_dict()
    del d["tree"]["nodes"][nodes[5].id]["script_delta"]  # a hand fix of a damaged delta
    fixed = Tale.from_dict(d)
    for n in nodes[KEYFRAME_EVERY:]:
        assert dump(fixed.tree.get(n.id).script) == dump(n.script)


def test_deleting_a_node_rebases_its_childrens_deltas():
    a, (n1, n2, n3) = chain([ScriptSnapshot(states={SID: {"n": 1}}),
                             ScriptSnapshot(states={SID: {"n": 2, "x": "two"}}),
                             ScriptSnapshot(states={SID: {"n": 3, "x": "two"}})])
    alt = a.tree.add_sibling(n2.id, "alt", origin="retry", move_cursor=False)
    alt.script = ScriptSnapshot(states={SID: {"n": 9}})
    a.tree.delete(n2.id)  # n3 goes with it; alt stays
    again = reload(a)
    assert dump(again.tree.get(alt.id).script) == dump(alt.script)


def test_deleting_a_middle_snapshot_keeps_the_childs_data():
    """A child's snapshot is whole in memory, so after its parent's snapshot is
    gone (purged), its delta is written against the new base."""
    a, (n1, n2, n3) = chain([ScriptSnapshot(states={SID: {"n": 1}}, cards={"c": card("c", "x")}),
                             ScriptSnapshot(states={SID: {"n": 2}}, cards={"c": card("c", "x")}),
                             ScriptSnapshot(states={SID: {"n": 3}}, cards={"c": card("c", "y")})])
    purge_card(a.tree, "c")
    n2.script = None
    assert_same_snapshots(a, reload(a))


def test_adopt_purge_and_remove_script_survive_save_and_load():
    base = [card("u1", "user's")]
    a, (n1, n2, n3) = chain([
        ScriptSnapshot(states={SID: {"n": 1}, "s2": {"z": 1}}, cards={"sc": card("sc", "1")}),
        ScriptSnapshot(states={SID: {"n": 2}, "s2": {"z": 2}}, cards={"sc": card("sc", "2"), "u1": None}),
        ScriptSnapshot(states={SID: {"n": 3}, "s2": {"z": 3}}, cards={"sc": card("sc", "3"), "u1": None}),
    ])
    a.scripts.items.append(Script(id="s2", name="Two"))
    a.context.world_info = list(base)
    adopt_card(a.context.world_info, a.tree, "sc", at=n2.id)
    purge_card(a.tree, "u1")
    purge_script_states(a.tree, ["s2"])
    again = reload(a)
    assert_same_snapshots(a, again)
    assert all("sc" not in (n.script.cards if n.script else {}) for n in again.tree.nodes.values())
    assert all("s2" not in (n.script.states if n.script else {}) for n in again.tree.nodes.values())


def test_library_export_uses_the_same_format():
    from test_session import make_session

    s, _ = make_session()
    a, _ = chain([ScriptSnapshot(states={SID: {"n": i}}) for i in range(3)])
    s.tale = a
    lib = s.export_library()
    doc = next(iter(lib["tales"].values()))
    assert doc["version"] == 2 and doc == a.to_dict()
    assert_same_snapshots(a, Tale.from_dict(json.loads(json.dumps(doc))))


# --------------------------------------------------------------------------- #
# The user's tales (git-ignored; skipped when not present)
# --------------------------------------------------------------------------- #

TALES = Path(__file__).resolve().parent.parent / "tales"
REAL = sorted(TALES.glob("*.json")) if TALES.is_dir() else []


@pytest.mark.skipif(not REAL, reason="no saved tales (tales/ is not in the repository)")
@pytest.mark.parametrize("path", REAL, ids=lambda p: p.stem)
def test_real_tales_round_trip(path):
    a = Tale.from_dict(json.loads(path.read_text(encoding="utf-8")))
    again = reload(a)
    assert_same_snapshots(a, again)
    assert again.to_dict() == json.loads(json.dumps(a.to_dict()))


def test_encoding_copies_no_whole_snapshot(monkeypatch):
    """Saving diffed two deep copies of every snapshot (`to_dict`) although it
    only reads them: about a third of a long tale's save time. The values a
    delta holds are still copies of their own."""
    from tale_buffet.script_state import encode_snapshots

    big = {"log": [f"event {i}" for i in range(200)], "deep": {"a": {"b": [1, 2, 3]}}}
    a, nodes = chain([ScriptSnapshot(states={SID: {**big, "n": i}}, cards={"c": card("c", f"v{i // 3}")})
                      for i in range(10)])
    raw = a.tree.to_dict()["nodes"]

    def no_copy(self):
        raise AssertionError("ScriptSnapshot.to_dict called while encoding")

    monkeypatch.setattr(ScriptSnapshot, "to_dict", no_copy)
    assert encode_snapshots(a.tree, raw)
    monkeypatch.undo()
    assert raw[nodes[4].id]["script_delta"] == {"set": [{"path": ["states", SID, "n"], "value": 4}]}
    assert {"path": ["cards", "c", "content"], "value": "v1"} in raw[nodes[3].id]["script_delta"]["set"]
    nodes[5].script.states[SID]["log"] = ["new"]  # a value that changes: the delta holds a copy
    raw = a.tree.to_dict()["nodes"]
    encode_snapshots(a.tree, raw)
    nodes[5].script.states[SID]["log"].append("later")
    assert {"path": ["states", SID, "log"], "value": ["new"]} in raw[nodes[5].id]["script_delta"]["set"]
    assert_same_snapshots(a, reload(a))
