"""Export for discussion (docs/plans/2026-11-19-discussion-export.md)."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.appstate import AppState
from tale_buffet.export import ExportOptions, export_markdown
from tale_buffet.model import AuthorsNote, Context, Script, Scripts, ScriptSnapshot, WorldInfoEntry
from tale_buffet.prompt import estimate_tokens
from tale_buffet.server import create_app
from tale_buffet.session import SessionError
from tale_buffet.worldinfo import trigger_world_info

from test_session import chunk, collect, make_session, run


def story():
    """u1 a1 u2 a2(+retries) u3 a3, with context and World Info."""
    a = Tale(title="Deli", context=Context(
        instructions="Narrate in second person.", plot_essentials="Tessa runs the deli.", summary="You came to town.",
        authors_note=AuthorsNote(text="Keep it light.", depth=2), notes="my private note",
        world_info=[
            WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="Tessa is the owner.", type="character",
                           notes="wi note"),
            WorldInfoEntry(id="w2", title="Letter", keys=["letter"], content="A sealed letter."),
            WorldInfoEntry(id="w3", title="Town", content="A small town.", always_on=True),
            WorldInfoEntry(id="w4", title="Off", keys=["deli"], content="disabled", enabled=False),
        ]))
    t = a.tree
    t.append("user", "You enter the deli.", origin="input")
    t.append("assistant", "Tessa waves.", origin="generation", model="m1", finish_reason="stop", reasoning="She is happy.")
    t.append("user", "Ask about the letter.", origin="input")
    first = t.append("assistant", "She hides the letter.", origin="generation", model="m1", finish_reason="stop")
    t.add_sibling(first.id, "She shrugs.", origin="retry", model="m1", finish_reason="stop", move_cursor=False)
    guided = t.add_sibling(first.id, "She looks away.", origin="guided_retry", model="m2", finish_reason="length",
                           guided_retry_critique="Tessa cannot know about the letter yet.",
                           guided_retry_notes="Tessa: does not know about the letter.", guided_retry_of=first.id)
    t.append("user", "Leave.", origin="input")
    t.append("assistant", "The bell rings.", origin="generation", model="m2", finish_reason="stop")
    return a, guided


def export(a, **kw):
    opts = kw.pop("options", None)
    return export_markdown(a, a.tree.path(), opts, **kw)


def test_the_current_branch_shows_path_turns_only_with_their_versions():
    a, guided = story()
    r = export(a)
    assert (r.turn_count, r.total, r.start, r.end) == (6, 6, 1, 6)
    text = r.text
    assert "She looks away." in text
    assert "She hides the letter." not in text and "She shrugs." not in text  # siblings never appear
    assert "**T4 · Narrator** · m2 · guided retry (revision of retry 1 of 3) · retry 3 of 3 · finish: length" in text
    assert "**T1 · Player**\n\nYou enter the deli." in text
    assert "> Critique: Tessa cannot know about the letter yet." in text
    assert "> Knowledge notes: Tessa: does not know about the letter." in text
    assert text.index("## AI Instructions") < text.index("## World Info") < text.index("## Story\n")
    assert "## Author's Note (depth 2)\nKeep it light." in text
    assert text.startswith("# Deli: current branch (T1–T6 of 6)\n")


def test_a_range_numbers_turns_and_says_what_is_left_out():
    a, _ = story()
    r = export(a, start=3, end=4)
    assert (r.turn_count, r.start, r.end) == (2, 3, 4)
    assert "[… 2 earlier turns omitted; see Story summary …]" in r.text
    assert "**T3 · Player**" in r.text and "**T4 · Narrator**" in r.text and "**T5" not in r.text
    assert "## Story summary\nYou came to town." in r.text  # the opening Story summary
    assert "(T3–T4 of 6" in r.text
    assert "1 earlier turn omitted" in export(a, start=2).text


def test_roles_survive_editing():
    a, _ = story()
    reply = a.tree.path()[1]
    a.tree.edit(reply.id, "Tessa waves twice.")
    text = export(a).text
    assert "**T2 · Narrator** · m1 · finish: stop · edited" in text and "Tessa waves twice." in text


def test_triggered_world_info_matches_triggering_over_the_range():
    a, _ = story()
    opts = ExportOptions(world_info="triggered")
    r = export(a, options=opts, start=3, end=4)
    turns = a.tree.path()[2:4]
    expected = {h.title for h in trigger_world_info(a.context.world_info, [(t.id, t.content) for t in turns])}
    assert expected == {"Letter", "Town"}
    assert "### Letter · keys: letter" in r.text and "### Town · always on" in r.text and "### Tessa" not in r.text
    assert "## World Info (2 triggered within the range)" in r.text
    all_enabled = export(a).text
    assert "### Tessa [character] · keys: Tessa" in all_enabled and "disabled" not in all_enabled
    assert "## World Info" not in export(a, options=ExportOptions(world_info="none")).text


def test_script_cards_come_from_the_end_of_the_range():
    a, _ = story()
    a.scripts = Scripts(items=[Script(id="s1", name="Cards")])
    path = a.tree.path()
    path[1].script = ScriptSnapshot(states={"s1": {"n": 1}}, cards={
        "c1": WorldInfoEntry(id="c1", title="Early card", content="early"), "w2": None})
    path[5].script = ScriptSnapshot(states={"s1": {"n": 2}}, cards={
        "c2": WorldInfoEntry(id="c2", title="Late card", content="late")})
    early = export(a, start=1, end=2).text
    assert "### Early card · (script)" in early and "### Late card" not in early
    assert "### Letter" not in early  # removed by the scripts at that point
    late = export(a).text
    assert "### Late card · (script)" in late and "### Early card" not in late and "### Letter" in late
    assert "Early card" not in export(a, start=1, end=2, options=ExportOptions(script_cards=False)).text


def test_never_code_snapshots_or_keys():
    a, _ = story()
    a.scripts = Scripts(items=[Script(id="s1", name="Lib", library="const SECRET_CODE = 1;")])
    a.tree.path()[1].script = ScriptSnapshot(states={"s1": {"hidden_state": 7}})
    a.settings_override = {"connection": "featherless", "model": "m1", "api_key": "sk-123"}
    text = export(a, options=ExportOptions(notes=True)).text
    for bad in ("SECRET_CODE", "hidden_state", "featherless", "sk-123", "script_delta"):
        assert bad not in text
    with_state = export(a, options=ExportOptions(script_state=True)).text
    assert "## Script state (at the end of the range)\n### Lib\n```json" in with_state and '"hidden_state": 7' in with_state


def test_empty_turns_and_reasoning():
    a, _ = story()
    a.tree.append("user", "", origin="input", script_input="/ac")
    a.tree.append("assistant", "", origin="generation", reasoning="Still thinking", finish_reason="length")
    text = export(a).text
    assert "*(script command: /ac)*" in text
    assert "*(no reply text: the thinking stopped before the reply)*" in text
    assert "> Reasoning: She is happy." in text
    off = export(a, options=ExportOptions(reasoning=False, metadata=False, guided=False)).text
    assert "Reasoning" not in off and "Critique" not in off and "finish:" not in off
    assert "**T2 · Narrator**\n\nTessa waves." in off


def test_a_turn_changed_by_a_script_shows_what_was_typed():
    a, _ = story()
    a.tree.append("user", "You open the door.", origin="input", script_input="You open teh door.")
    text = export(a).text
    assert "**T7 · Player** · changed by a script" in text and "> Typed by the player: You open teh door." in text


def test_notes_only_when_asked_and_labelled():
    a, _ = story()
    assert "my private note" not in export(a).text and "wi note" not in export(a).text
    text = export(a, options=ExportOptions(notes=True)).text
    assert "## Tale notes (never sent to the model)\nmy private note" in text
    assert "> Notes (never sent to the model): wi note" in text


def test_the_token_estimate_uses_the_context_meter_estimator():
    a, _ = story()
    r = export(a)
    assert r.token_estimate == estimate_tokens(r.text)


def test_a_revised_reply_that_was_deleted():
    a, guided = story()
    a.tree.delete(guided.meta.guided_retry_of)
    assert "guided retry (revision of a deleted reply) · retry 2 of 2" in export(a).text


def test_options_from_the_page_are_checked():
    o = ExportOptions.from_dict({"world_info": "bogus", "reasoning": 0, "script_cards": None, "other": 1})
    assert (o.world_info, o.reasoning, o.script_cards) == ("all", False, None)
    assert ExportOptions.from_dict(None) == ExportOptions()


# --------------------------------------------------------------------------- #
# Session and HTTP
# --------------------------------------------------------------------------- #


def test_session_scopes_and_remembered_options(tmp_path):
    s, _ = make_session()
    s.app_state = AppState(tmp_path / "state.json")
    a, _ = story()
    s.tale = a
    full = s.export_text()
    assert (full["start"], full["end"], full["filename"]) == (1, 6, "Deli - current branch.md")
    last = s.export_text({"last": 2})
    assert (last["start"], last["end"], last["filename"]) == (5, 6, "Deli - T5-T6.md")
    with pytest.raises(SessionError, match="T1 to T6"):
        s.export_text({"start": 4, "end": 9})
    s.export_text({}, {"reasoning": False}, remember=True)
    assert s.export_options().reasoning is False
    assert "Reasoning" not in s.export_text()["text"]  # remembered
    before = a.to_dict()
    s.export_text({"start": 2})
    assert a.to_dict() == before  # read-only


def test_session_exports_a_named_branch(tmp_path):
    s, _ = make_session()
    a, _ = story()
    s.tale = a
    s.new_branch("Main")
    mid = a.tree.path()[1]
    b = s.tale.tree.create_branch("Side", at=mid.id)
    r = s.export_text({"branch": b["id"]})
    assert r["total"] == 2 and "branch “Side”" in r["text"] and r["filename"] == "Deli - Side.md"


def test_guided_retry_stores_its_notes_and_the_reply_it_revised():
    s, fake = make_session()
    run(collect(s.generate("send", "Hi.")))
    first = s.tale.tree.cursor
    fake.scripts = [[chunk("Better.", finish="stop")]]
    events = run(collect(s.generate("guided_retry", critique="Too short.", notes="Tessa knows nothing.")))
    assert events[-1]["status"] == "completed"
    node = s.tale.tree.cursor_node
    assert (node.meta.guided_retry_critique, node.meta.guided_retry_notes, node.meta.guided_retry_of) == (
        "Too short.", "Tessa knows nothing.", first)
    d = node.meta.to_dict()
    assert d["guided_retry_notes"] == "Tessa knows nothing." and d["guided_retry_of"] == first
    assert "guided_retry_notes" not in s.tale.tree.get(first).meta.to_dict()  # unset: not written


def test_http_export_text():
    s, _ = make_session()
    a, _ = story()
    s.tale = a
    c = TestClient(create_app(s))
    r = c.post("/api/export_text", json={"scope": {"start": 2, "end": 3}, "options": {"world_info": "none"}})
    assert r.status_code == 200
    body = r.json()
    assert body["filename"] == "Deli - T2-T3.md" and "## World Info" not in body["text"] and body["turn_count"] == 2
    assert c.post("/api/export_text", json={"scope": {"start": "x"}}).status_code == 400
