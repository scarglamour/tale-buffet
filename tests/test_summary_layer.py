"""The summary layer: a summary's Plot Essentials and World Info changes
follow the path (docs/plans/2026-11-27-summary-context-layer.md and its
2026-11-30 addendum; SPEC sections 5, 6.1, 10.1, 18, 19, 20)."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.chronicle import Chronicle
from tale_buffet.export import ExportOptions, export_markdown
from tale_buffet.model import Context, ScriptSnapshot, WorldInfoEntry
from tale_buffet.server import create_app
from tale_buffet.session import SessionError
from tale_buffet.storage import JsonFileStore
from tale_buffet.story_summary import context_at, layer_at, migrate_document, migrate_layer, summary_meta
from tale_buffet.tale import Tale

from test_chronicle_session import gen, make, started
from test_session import chunk

TESSA = {"kind": "changed", "title": "Tessa", "keys": ["Tessa"], "content": "Tessa trusts Marco.", "card_id": "w1"}
MARCO = {"kind": "new", "title": "Marco", "keys": ["Marco"], "content": "Marco bakes the bread."}
VAN = {"kind": "remove", "title": "Van", "keys": [], "content": "", "card_id": "w2"}


def cards():
    return [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="Tessa runs the deli."),
            WorldInfoEntry(id="w2", title="Van", keys=["van"], content="A blue van.")]


def played(tmp_path, n=4):
    s, fake = make(tmp_path)
    s.tale.context.plot_essentials = "One shop."
    s.tale.context.world_info = cards()
    for i in range(n):
        gen(s, "send", f"Turn {i}: " + "words " * 30)
    return s, fake


def summarize(s, edits=(), pe=None, text="They met."):
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], text, list(edits), plot_essentials=pe)
    return info["last"]


def shown(s):
    """The Context tab's values (the tale's, at its cursor)."""
    d = s.context_dict()
    return d["plot_essentials"], {e["title"]: (e["content"], e["enabled"]) for e in d["world_info"]}


def sent(fake):
    return json.dumps(fake.requests[-1]["messages"])


# --------------------------------------------------------------------------- #
# Values in effect along the path
# --------------------------------------------------------------------------- #


def test_accept_leaves_the_global_fields_and_the_changes_apply_from_the_summary_on(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [TESSA, MARCO, VAN], pe="Two shops.")
    assert s.tale.context.plot_essentials == "One shop." and [c.title for c in s.tale.context.world_info] == ["Tessa", "Van"]
    pe, wi = shown(s)
    assert pe == "Two shops." and wi == {"Tessa": ("Tessa trusts Marco.", True), "Van": ("A blue van.", False),
                                         "Marco": ("Marco bakes the bread.", True)}
    path = s.tale.tree.path()
    at = [n.id for n in path].index(node)
    before = context_at(s.tale.context, path[:at])  # the turn before the summary's: none of it
    assert before.plot_essentials == "One shop." and len(before.world_info) == 2
    assert context_at(s.tale.context, path[:at + 1]).plot_essentials == "Two shops."


def test_summaries_apply_in_path_order(tmp_path):
    s, fake = played(tmp_path, n=6)
    summarize(s, [TESSA], pe="Two shops.", text="First.")
    first_new = next(c["id"] for c in s.context_dict()["world_info"] if c["title"] == "Tessa")
    gen(s, "send", "More " + "words " * 30)
    summarize(s, [{**TESSA, "content": "Tessa left town.", "card_id": first_new}], pe="Three shops.", text="Second.")
    pe, wi = shown(s)
    assert pe == "Three shops." and wi["Tessa"][0] == "Tessa left town."
    layer = layer_at(s.tale.context.plot_essentials, s.tale.context.world_info, s.tale.tree.path())
    assert len(layer.nodes) == 2 and layer.pe_conflict is False and layer.cards["w1"].conflict is False


def test_undo_and_a_sibling_branch_past_the_summary_have_none_of_it(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [MARCO], pe="Two shops.")
    while s.tale.tree.cursor != s.tale.tree.nodes[node].parent:
        s.undo()
    assert shown(s) == ("One shop.", {"Tessa": ("Tessa runs the deli.", True), "Van": ("A blue van.", True)})
    gen(s, "send", "Another way.")  # a sibling of the summary's turn
    assert shown(s)[0] == "One shop." and "Marco bakes" not in sent(fake) and "Two shops." not in sent(fake)
    assert "One shop." in sent(fake)


def test_remove_summary_in_place_and_in_a_new_branch_takes_its_changes_away(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [MARCO], pe="Two shops.")
    assert s.remove_summary(node) is None
    assert shown(s)[0] == "One shop." and "Marco" not in shown(s)[1]
    s2, _ = played(tmp_path / "b")
    node = summarize(s2, [MARCO], pe="Two shops.")
    s2.new_branch("Early", s2.tale.tree.path()[-2].id)  # "Main" keeps the summary's turn
    s2.switch_branch(next(b["id"] for b in s2.tale.tree.branches if b["name"] == "Main"))
    name = s2.remove_summary(node)
    branch = next(b for b in s2.tale.tree.branches if b["name"] == name)
    assert branch["fork"] == branch["head"]  # made the way New branch here makes one
    assert shown(s2)[0] == "One shop." and "Marco" not in shown(s2)[1]
    s2.switch_branch(next(b["id"] for b in s2.tale.tree.branches if b["name"] == "Main"))
    assert shown(s2)[0] == "Two shops." and "Marco" in shown(s2)[1]


# --------------------------------------------------------------------------- #
# Prompts, triggering, scripts
# --------------------------------------------------------------------------- #


def test_the_prompt_and_triggering_use_the_values_in_effect(tmp_path):
    s, fake = played(tmp_path)
    summarize(s, [MARCO, VAN], pe="Two shops.")
    gen(s, "send", "Marco and the van arrive.")
    body = sent(fake)
    assert "Marco bakes the bread." in body and "Two shops." in body
    assert "A blue van." not in body and "One shop." not in body  # the summary disabled the van
    assert s.preview()["tokens"]  # the meter builds the same prompt


def test_the_scripts_cards_lay_over_the_values_in_effect(tmp_path):
    s, fake = played(tmp_path)
    summarize(s, [TESSA, MARCO])
    marco = next(c for c in s.context_dict()["world_info"] if c["title"] == "Marco")
    over = WorldInfoEntry.from_dict({**marco, "content": "The script's Marco."})
    path = s.tale.tree.path()
    world = s._world_at(path, ScriptSnapshot(cards={marco["id"]: over}))
    assert {c.title: c.content for c in world} == {"Tessa": "Tessa trusts Marco.", "Van": "A blue van.",
                                                   "Marco": "The script's Marco."}
    host = s._script_host(path)
    assert {c.title for c in host.world_info} == {"Tessa", "Van", "Marco"}  # HookWorld's user cards


def test_the_chat_reference_has_the_values_at_the_tales_cursor(tmp_path):
    s, fake = played(tmp_path)
    summarize(s, [MARCO], pe="Two shops.")
    s.new_chat()
    gen(s, "send", "Who is Marco?")
    assert "Two shops." in sent(fake) and "Marco bakes the bread." in sent(fake)


def test_export_has_the_values_at_the_last_exported_turn_and_the_pe_change(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [MARCO], pe="Two shops.")
    path = s.tale.tree.path()
    at = [n.id for n in path].index(node) + 1
    text = export_markdown(s.tale, path, ExportOptions(metadata=True)).text
    assert "## Plot Essentials\nTwo shops." in text and "Marco bakes the bread." in text
    assert "Plot Essentials changed:\n> Two shops." in text
    early = export_markdown(s.tale, path, ExportOptions(), end=at - 1).text
    assert "One shop." in early and "Marco bakes" not in early
    assert "Plot Essentials changed." in export_markdown(s.tale, path, ExportOptions(metadata=False)).text


# --------------------------------------------------------------------------- #
# The Context / Scene / World Info tabs
# --------------------------------------------------------------------------- #


def test_the_tab_shows_badges_and_editing_a_layered_value_edits_the_summarys_version(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [TESSA, MARCO], pe="Two shops.")
    layer = s.view()["tale_layer"]
    assert layer["plot_essentials"]["node"] == node and layer["plot_essentials"]["own"] == "One shop."
    assert layer["plot_essentials"]["from"] == 1 and layer["cards"]["w1"]["text"]["node"] == node
    marco_id = next(c for c in s.context_dict()["world_info"] if c["title"] == "Marco")["id"]
    assert layer["cards"][marco_id]["made"]["node"] == node and layer["cards"][marco_id]["own"] is None
    assert layer["cards"]["w1"]["own"]["content"] == "Tessa runs the deli."
    d = s.context_dict()
    d["plot_essentials"] = "Two shops, edited."
    d["instructions"] = "Narrate tersely."
    for c in d["world_info"]:
        if c["id"] == "w1":
            c["content"] = "Tessa trusts Marco a lot."
            c["notes"] = "my note"
        if c["id"] == marco_id:
            c["always_on"] = True
    s.update_context(d, at=layer["at"])
    g = s.tale.context
    assert g.plot_essentials == "One shop." and g.instructions == "Narrate tersely."
    w1 = next(c for c in g.world_info if c.id == "w1")
    assert w1.content == "Tessa runs the deli." and w1.notes == "my note"  # the text is the summary's, notes global
    assert [c.id for c in g.world_info] == ["w1", "w2"]  # the summary's card is not global
    rows = {r["card_id"]: r for r in s.tale.tree.nodes[node].meta.summary["wi_edits"]}
    assert rows["w1"]["content"] == "Tessa trusts Marco a lot." and rows[marco_id]["always_on"] is True
    assert s.tale.tree.nodes[node].meta.summary["plot_essentials"]["after"] == "Two shops, edited."
    assert shown(s)[0] == "Two shops, edited."


def test_an_unlayered_value_still_edits_the_global_field(tmp_path):
    s, fake = played(tmp_path)
    summarize(s, [MARCO])
    d = s.context_dict()
    d["plot_essentials"] = "One shop, edited."
    next(c for c in d["world_info"] if c["id"] == "w2")["content"] = "A red van."
    d["world_info"].append({"id": "w9", "title": "Bell", "keys": ["bell"], "content": "A bell.", "enabled": True})
    s.update_context(d)
    g = s.tale.context
    assert g.plot_essentials == "One shop, edited." and [c.title for c in g.world_info] == ["Tessa", "Van", "Bell"]
    assert next(c for c in g.world_info if c.id == "w2").content == "A red van."


def test_make_permanent_and_drop(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [TESSA, MARCO], pe="Two shops.")
    marco_id = next(c for c in s.context_dict()["world_info"] if c["title"] == "Marco")["id"]
    s.summary_layer("permanent", "plot_essentials")
    s.summary_layer("permanent", marco_id)
    g = s.tale.context
    assert g.plot_essentials == "Two shops." and [c.title for c in g.world_info] == ["Tessa", "Van", "Marco"]
    summary = s.tale.tree.nodes[node].meta.summary
    assert "plot_essentials" not in summary and [r["card_id"] for r in summary["wi_edits"]] == ["w1"]
    s.summary_layer("drop", "w1")
    assert shown(s)[1]["Tessa"][0] == "Tessa runs the deli." and s.tale.tree.nodes[node].meta.summary["wi_edits"] == []
    with pytest.raises(SessionError, match="no summary changes"):
        s.summary_layer("drop", "w1")
    s.undo()
    s.undo()
    assert shown(s)[0] == "Two shops."  # permanent: for every turn and branch


def test_drop_a_card_the_summary_made_and_delete_cards(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [TESSA, MARCO])
    d = s.context_dict()
    marco_id = next(c["id"] for c in d["world_info"] if c["title"] == "Marco")
    d["world_info"] = [c for c in d["world_info"] if c["id"] not in (marco_id, "w1")]  # delete both
    s.update_context(d)
    assert s.tale.tree.nodes[node].meta.summary["wi_edits"] == []  # no summary brings them back
    assert [c.id for c in s.tale.context.world_info] == ["w2"] and set(shown(s)[1]) == {"Van"}


def test_a_global_edit_under_a_summarys_change_is_flagged_as_hidden(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [TESSA])
    s.tale.tree.cursor = s.tale.tree.nodes[node].parent  # before the summary: the user's own card
    d = s.context_dict()
    next(c for c in d["world_info"] if c["id"] == "w1")["content"] = "Tessa sold the deli."
    s.update_context(d)
    assert next(c for c in s.tale.context.world_info if c.id == "w1").content == "Tessa sold the deli."
    s.redo()
    layer = s.view()["tale_layer"]
    assert layer["cards"]["w1"]["conflict"] is True and shown(s)[1]["Tessa"][0] == "Tessa trusts Marco."


def test_a_save_from_a_copy_made_before_undo_goes_where_that_copy_showed(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [], pe="Two shops.")
    at = s.view()["tale_layer"]["at"]
    d = s.context_dict()  # the page's copy, at the cursor (after the summary)
    while s.tale.tree.cursor != s.tale.tree.nodes[node].parent:
        s.undo()
    d["instructions"] = "Typed meanwhile."
    s.update_context(d, at=at)  # Plot Essentials unchanged in the copy: nothing written into the global field
    assert s.tale.context.plot_essentials == "One shop." and s.tale.context.instructions == "Typed meanwhile."
    assert s.tale.tree.nodes[node].meta.summary["plot_essentials"]["after"] == "Two shops."


def test_append_to_plot_essentials_appends_to_the_value_in_effect(tmp_path):
    s, fake = played(tmp_path)
    node = summarize(s, [], pe="Two shops.")
    s.append_to_context("plot_essentials", "And a van.")
    assert s.tale.context.plot_essentials == "One shop."
    assert s.tale.tree.nodes[node].meta.summary["plot_essentials"]["after"] == "Two shops.\n\nAnd a van."


def test_http_layer_routes(tmp_path):
    s, fake = played(tmp_path)
    summarize(s, [MARCO], pe="Two shops.")
    c = TestClient(create_app(s))
    got = c.get("/api/context").json()
    assert got["plot_essentials"] == "Two shops." and got["layer"]["plot_essentials"]["own"] == "One shop."
    at = got.pop("layer")["at"]
    got["plot_essentials"] = "Edited."
    r = c.post(f"/api/context?guard={s.view()['tale']['guard']}&at={at}", json=got)
    assert r.status_code == 200 and s.tale.context.plot_essentials == "One shop." and shown(s)[0] == "Edited."
    v = c.post("/api/summary/layer", json={"action": "permanent", "what": "plot_essentials", "at": at}).json()
    assert v["tale_layer"]["plot_essentials"] is None and s.tale.context.plot_essentials == "Edited."
    assert c.post("/api/summary/layer", json={"action": "x", "what": "plot_essentials"}).status_code == 400


# --------------------------------------------------------------------------- #
# Chronicles: the next scene, fixed paths
# --------------------------------------------------------------------------- #


def play_scene(tmp_path, n=4):
    s, fake = started(tmp_path)
    s.scene.context.plot_essentials = "One shop."
    s.scene.context.world_info = cards()
    s.set_scene_tab("play")
    for i in range(n):
        gen(s, "send", f"Scene turn {i}: " + "words " * 30)
    return s, fake


def test_the_next_scene_copies_the_values_in_effect_at_the_ending(tmp_path):
    s, fake = play_scene(tmp_path)
    summarize(s, [MARCO, VAN], pe="Two shops.")
    first = s.scene
    leaf = first.tree.cursor
    s.accept_end_scene(first.id, leaf, "They met.")
    nxt = s.scene
    assert nxt.context.plot_essentials == "Two shops."
    assert {c.title: c.enabled for c in nxt.context.world_info} == {"Tessa": True, "Van": False, "Marco": True}
    assert first.context.plot_essentials == "One shop."  # the parent's own fields stay
    assert s.view()["chronicle"]["scene"]["upkeep_hint"] is True  # still the parent's, at the ending
    back = Chronicle.from_dict(json.loads(json.dumps(s.chronicle.to_dict())))
    assert back.scenes[nxt.id].context.plot_essentials == "Two shops."


def test_layered_values_on_a_fixed_path_are_read_only_and_global_edits_stay_allowed(tmp_path):
    s, fake = play_scene(tmp_path)
    node = summarize(s, [MARCO], pe="Two shops.")
    first = s.scene
    s.accept_end_scene(first.id, first.tree.cursor, "They met.")
    s.open_scene(first.id)
    view = s.view()["chronicle"]["scene"]
    assert view["layer"]["plot_essentials"]["fixed"] and view["context"]["plot_essentials"] == "Two shops."
    guard, at = s.view()["chronicle"]["guard"], view["layer"]["at"]
    ctx = dict(view["context"], plot_essentials="Edited.")
    with pytest.raises(SessionError, match="path is fixed") as e:
        s.update_scene(first.id, context=ctx, guard=guard, at=at)
    assert e.value.status == 409 and first.tree.nodes[node].meta.summary["plot_essentials"]["after"] == "Two shops."
    for action in ("permanent", "drop"):
        with pytest.raises(SessionError, match="path is fixed"):
            s.summary_layer(action, "plot_essentials", at=at)
    ok = dict(view["context"], authors_note={"text": "Steer.", "depth": 3, "enabled": True})
    for c in ok["world_info"]:
        if c["id"] == "w2":
            c["content"] = "A red van."  # the user's own card: global
    s.update_scene(first.id, context=ok, guard=guard, at=at)
    assert first.context.authors_note.text == "Steer."
    assert next(c for c in first.context.world_info if c.id == "w2").content == "A red van."


def test_end_scene_and_summarize_see_the_values_at_their_turn(tmp_path):
    s, fake = play_scene(tmp_path, n=6)
    summarize(s, [MARCO])
    fake.scripts.append([chunk("## Summary\nDone.\n\n## World Info changes\n### Card: Marco (changed)\n"
                               "Keys: Marco\nMarco owns the bakery.", finish="stop")])
    done = gen(s, "end_scene")[-1]
    assert "Marco bakes the bread." in sent(fake)
    (edit,) = done["end_scene"]["wi_edits"]
    assert edit["kind"] == "changed" and edit["current"]["content"] == "Marco bakes the bread."


# --------------------------------------------------------------------------- #
# Migration of summaries accepted before the layer
# --------------------------------------------------------------------------- #


def old_tale(*, recorded=True):
    """A tale as saved before the layer: the summary's changes are in the global fields."""
    t = Tale(title="Deli", context=Context(plot_essentials="Two shops (edited since).", world_info=[
        WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="Tessa trusts Marco."),
        WorldInfoEntry(id="w2", title="Van", keys=["van"], content="A blue van.", enabled=False),
        WorldInfoEntry(id="m1", title="Marco", keys=["Marco"], content="Marco bakes.", always_on=True)]))
    for i in range(4):
        t.tree.append("user" if i % 2 == 0 else "assistant", f"T{i}", origin="input")
    path = t.tree.path()
    rows = [{**TESSA, "before": {"title": "Tessa", "keys": ["Tessa"], "content": "Tessa runs the deli.", "enabled": True}},
            {**VAN, "before": {"title": "Van", "keys": ["van"], "content": "A blue van.", "enabled": True}},
            {**MARCO, "card_id": "m1", "before": None}]
    if not recorded:
        rows = [{k: v for k, v in r.items() if k not in ("before", "card_id")} for r in rows]
    meta = summary_meta("S.", path[0].id, rows, "2026-11-28T10:00:00+00:00",
                        plot_essentials={"before": "One shop.", "after": "Two shops."} if recorded else None)
    del meta["layer"]
    path[1].meta.summary = meta
    return t


def test_migration_moves_recorded_changes_into_the_layer_and_rolls_the_global_fields_back():
    t = old_tale()
    shown_before = context_at(t.context, t.tree.path()).to_dict()  # the old tale's values (all global)
    assert migrate_layer(t.context, t.tree) == {"moved": 1, "kept": 0}
    assert t.context.plot_essentials == "One shop."
    assert {c.id: (c.content, c.enabled) for c in t.context.world_info} == {
        "w1": ("Tessa runs the deli.", True), "w2": ("A blue van.", True)}
    s = t.tree.path()[1].meta.summary
    assert s["layer"] is True and s["plot_essentials"]["after"] == "Two shops (edited since)."
    after = context_at(t.context, t.tree.path()).to_dict()
    assert after["plot_essentials"] == shown_before["plot_essentials"]
    assert {c["id"]: (c["content"], c["enabled"], c["always_on"]) for c in after["world_info"]} == {
        c["id"]: (c["content"], c["enabled"], c["always_on"]) for c in shown_before["world_info"]}
    assert layer_at(t.context.plot_essentials, t.context.world_info, t.tree.path()).cards["w1"].conflict is False
    assert migrate_layer(t.context, t.tree) is None  # once


def test_migration_keeps_unrecorded_changes_global():
    t = old_tale(recorded=False)
    assert migrate_layer(t.context, t.tree) == {"moved": 0, "kept": 1}
    assert t.tree.path()[1].meta.summary["layer"] is False and len(t.context.world_info) == 3
    assert context_at(t.context, t.tree.path()) is t.context  # left out of the layer


def test_the_store_migrates_on_load_after_a_one_time_backup(tmp_path):
    store = JsonFileStore(tmp_path / "tales", migrate=migrate_document, backups=tmp_path / "backups")
    original = json.dumps(old_tale().to_dict(), indent=1)
    (tmp_path / "tales").mkdir()
    (tmp_path / "tales" / "Deli.json").write_text(original, encoding="utf-8")
    tale = store.load("Deli")
    (backup,) = (tmp_path / "backups" / "tales").iterdir()
    assert backup.name.startswith("Deli.pre-summary-layer.") and backup.read_text(encoding="utf-8") == original
    assert tale.context.plot_essentials == "One shop." and "summary layer" in store.notes[0] and str(backup) in store.notes[0]
    saved = json.loads((tmp_path / "tales" / "Deli.json").read_text(encoding="utf-8"))
    assert saved["context"]["plot_essentials"] == "One shop."
    store.notes.clear()
    store.load("Deli")
    assert store.notes == [] and backup.read_text(encoding="utf-8") == original  # nothing more to do


def test_another_file_that_takes_the_name_later_gets_its_own_backup(tmp_path):
    store = JsonFileStore(tmp_path / "tales", migrate=migrate_document, backups=tmp_path / "backups")
    (tmp_path / "tales").mkdir()
    first = json.dumps(old_tale().to_dict())
    (tmp_path / "tales" / "Deli.json").write_text(first, encoding="utf-8")
    store.load("Deli")
    store.rename("Deli", "Deli 2")
    other = old_tale()
    other.title = "Another deli"
    second = json.dumps(other.to_dict())
    (tmp_path / "tales" / "Deli.json").write_text(second, encoding="utf-8")  # e.g. an import named "Deli"
    store.load("Deli")
    copies = sorted(p.read_text(encoding="utf-8") for p in (tmp_path / "backups" / "tales").iterdir())
    assert copies == sorted([first, second])


def test_without_a_backup_the_file_is_left_as_it_was(tmp_path):
    blocker = tmp_path / "backups"
    blocker.write_text("a file where the folder would go", encoding="utf-8")
    store = JsonFileStore(tmp_path / "tales", migrate=migrate_document, backups=blocker)
    (tmp_path / "tales").mkdir()
    original = json.dumps(old_tale().to_dict())
    (tmp_path / "tales" / "Deli.json").write_text(original, encoding="utf-8")
    tale = store.load("Deli")
    assert (tmp_path / "tales" / "Deli.json").read_text(encoding="utf-8") == original
    assert tale.context.plot_essentials == "Two shops (edited since)." and "not updated" in store.notes[0]
    assert "layer" not in tale.tree.path()[1].meta.summary  # treated as global, as before


def test_chronicle_files_are_migrated_per_scene(tmp_path):
    s, fake = play_scene(tmp_path)
    node = summarize(s, [], pe="Two shops.")
    # As a chronicle saved before the layer: the change in the scene's own field.
    s.scene.context.plot_essentials = "Two shops."
    summary = dict(s.scene.tree.nodes[node].meta.summary)
    del summary["layer"]
    summary["plot_essentials"] = {"before": "One shop.", "after": "Two shops."}
    s.scene.tree.nodes[node].meta.summary = summary
    name = s.chronicle_name
    s.chronicle_store.save(name, s.chronicle)
    store = JsonFileStore(tmp_path / "chronicles", Chronicle.from_dict, "chronicle", migrate=migrate_document,
                          backups=tmp_path / "backups")
    chron = store.load(name)
    scene = chron.scenes[s.scene.id]
    assert scene.context.plot_essentials == "One shop." and scene.tree.nodes[node].meta.summary["layer"] is True
    assert [p.name.startswith(f"{name}.pre-summary-layer.") for p in (tmp_path / "backups" / "chronicles").iterdir()] == [True]
