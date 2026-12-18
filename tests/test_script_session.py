"""Section 18: hooks around a generation, end to end with a fake model."""

import pytest
from fastapi.testclient import TestClient

from tale_buffet.model import Script, Scripts, WorldInfoEntry
from tale_buffet.sandbox import QuickJSEngine
from tale_buffet.server import create_app
from tale_buffet.script_state import effective_world_info, snapshot_at

from test_session import chunk, collect, make_session, path, run

ENGINE = QuickJSEngine()
SID = "s1"  # the script's id in these tests


def modifier(body):
    return f"const modifier = (text) => {{\n{body}\n  return {{ text, stop }};\n}};\nmodifier(text);"


def scripted(**hooks):
    s, fake = make_session()
    s.script_engine = ENGINE
    s.tale.scripts = Scripts(items=[
        Script(id=SID, name="Test", **{k: modifier(v) if k != "library" else v for k, v in hooks.items()})])
    return s, fake


def send(s, text=""):
    return run(collect(s.generate("send", text)))


def state_at(s, node_id=None):
    return snapshot_at(s.tale.tree, node_id).state_of(SID)


# --------------------------------------------------------------------------- #
# Input hook
# --------------------------------------------------------------------------- #


def test_input_hook_changes_what_is_stored_and_sent():
    s, fake = scripted(input="text = text.replace('teh', 'the'); state.inputs = (state.inputs ?? 0) + 1;")
    events = send(s, "You open teh door.")
    assert events[-1]["status"] == "completed"
    user = s.tale.tree.path()[0]
    assert user.content == "You open the door." and user.meta.script_input == "You open teh door."
    assert fake.requests[0]["messages"][-1]["content"] == "You open the door."
    assert state_at(s, user.id) == {"memory": {}, "inputs": 1}


def test_a_stop_command_keeps_its_state_on_the_turn_and_undo_reverts_it():
    s, fake = scripted(input="if (text.startsWith('/set ')) { state.mood = text.slice(5); text = ''; stop = true; }")
    events = send(s, "/set rainy")
    assert events[-1]["status"] == "script_stop" and fake.requests == []
    turn = s.tale.tree.cursor_node
    assert (turn.role, turn.content, turn.meta.script_input) == ("user", "", "/set rainy")
    assert state_at(s)["mood"] == "rainy"
    send(s, "You look outside.")
    assert all("/set" not in m["content"] for m in fake.requests[0]["messages"])  # the command never reaches the model
    assert state_at(s)["mood"] == "rainy"
    s.undo()
    s.undo()
    s.undo()
    assert "mood" not in state_at(s)  # undone with its turn


def test_an_input_error_changes_nothing():
    s, fake = scripted(input="throw new Error('bad input script');")
    events = send(s, "Hello.")
    assert events[-1]["status"] == "error" and "bad input script" in events[-1]["error"]
    assert path(s) == [] and fake.requests == []
    assert s.last_scripts[-1]["hook"] == "Test / input" and "bad input script" in s.last_scripts[-1]["error"]


def test_a_state_nested_too_deep_is_a_script_error_and_changes_nothing():
    """It used to raise RecursionError out of the sandbox (Python's json reads
    about 1000 levels): the action ended in a server error, not a message."""
    s, fake = scripted(input="var a = {}; for (var i = 0; i < 3000; i++) a = {a}; state.deep = a;")
    events = send(s, "Hello.")
    assert events[-1]["status"] == "error" and "nested more than 100 levels" in events[-1]["error"]
    assert path(s) == [] and fake.requests == []


# --------------------------------------------------------------------------- #
# Context hook
# --------------------------------------------------------------------------- #


def test_context_hook_sees_ai_dungeon_layout_and_its_edit_is_sent():
    s, fake = scripted(context="log(text); text = text.replace('Recent Story:', '[Scene: night]\\n\\nRecent Story:');")
    s.update_context({"instructions": "Be brief.", "world_info": [
        {"id": "w1", "title": "Door", "keys": ["door"], "content": "The door is red."}]})
    send(s, "You open the door.")
    seen = s.last_scripts[0]["logs"][0]
    assert seen.startswith("## INSTRUCTIONS\nBe brief.\n\nWorld Lore:\nThe door is red.\n\nRecent Story:\nYou open the door.")
    system = fake.requests[0]["messages"][0]
    assert system["role"] == "system" and system["content"].endswith("[Scene: night]")
    assert fake.requests[0]["messages"][-1] == {"role": "user", "content": "You open the door."}
    assert any(sp["source"] == "script:context" for sp in s.last_record["prompt"]["source_map"])
    assert "script: the context script changed the system message" in s.last_record["prompt"]["warnings"]


def test_context_stop_generates_nothing():
    s, fake = scripted(context="stop = true;")
    events = send(s, "Hi.")
    assert events[-1]["status"] == "script_stop" and fake.requests == []
    assert path(s) == [("user", "Hi.")]


# --------------------------------------------------------------------------- #
# Output hook
# --------------------------------------------------------------------------- #


def test_output_hook_changes_the_reply_and_the_log_keeps_the_original():
    s, fake = scripted(output="text = text.trim() + ' [edited]'; state.message = 'Output checked.';")
    fake.scripts.append([chunk("The door creaks.", finish="stop")])
    events = send(s, "Open.")
    assert path(s)[-1] == ("assistant", "The door creaks. [edited]")
    assert events[-1]["script_messages"] == ["Output checked."]
    assert s.last_record["scripts"]["model_text"] == "The door creaks."


def test_output_hook_removing_a_line_leaves_no_gap_and_marks_the_reply():
    s, fake = scripted(output="text = text.replace('[OOC] check\\n', '');")
    fake.scripts.append([chunk("[OOC] check\n\nThe door creaks.\n\nYou step in.", finish="stop")])
    send(s, "Open.")
    reply = s.tale.tree.cursor_node
    assert reply.content == "The door creaks.\n\nYou step in."
    assert reply.meta.script_output == {"removed": len("[OOC] check\n\n"), "added": 0}
    assert s.last_record["scripts"]["output"] == reply.meta.script_output
    assert s.last_record["parsed"]["content"] == reply.content
    s.edit(reply.id, "Changed by hand.")  # Edit keeps the mark: it says what the script did
    assert s.tale.tree.get(reply.id).meta.script_output == {"removed": 13, "added": 0}


def test_an_unchanged_reply_gets_no_mark_and_retry_gets_its_own():
    s, fake = scripted(output="if (text.includes('cut')) text = text.replace(' cut', '');")
    fake.scripts.append([chunk("The door creaks.", finish="stop")])
    send(s, "Open.")
    assert s.tale.tree.cursor_node.meta.script_output is None
    fake.scripts.append([chunk("The door cut creaks.", finish="stop")])
    run(collect(s.generate("retry")))
    assert s.tale.tree.cursor_node.meta.script_output == {"removed": 4, "added": 0}


def test_an_output_error_holds_the_reply_aside():
    s, fake = scripted(output="throw new Error('output broke');")
    fake.scripts.append([chunk("The door creaks.", finish="stop")])
    events = send(s, "Open.")
    assert events[-1]["status"] == "error" and "output broke" in events[-1]["error"]
    assert path(s) == []
    assert s.view()["pending_partial"]["kind"] == "script_error"
    s.resolve_partial(keep=True)
    assert path(s) == [("user", "Open."), ("assistant", "The door creaks.")]  # as the model wrote it


# --------------------------------------------------------------------------- #
# Story cards, Retry, branches
# --------------------------------------------------------------------------- #


CARD_SCRIPT = """
  state.turn = (state.turn ?? 0) + 1;
  if (!storyCards.some((c) => c.title === 'Bridge')) {
    addStoryCard('bridge', 'The old bridge is closed.', 'location', 'Bridge');
  }
"""


def test_a_script_card_reaches_the_next_prompt():
    s, fake = scripted(output=CARD_SCRIPT)
    send(s, "You walk to the river.")
    assert [e.title for e in effective_world_info(s.tale.context.world_info, snapshot_at(s.tale.tree))] == ["Bridge"]
    assert s.tale.context.world_info == []  # the user's World Info is untouched
    send(s, "You look at the bridge.")
    assert "The old bridge is closed." in fake.requests[1]["messages"][0]["content"]


def test_retry_starts_from_the_data_before_the_reply():
    s, fake = scripted(output="state.turn = (state.turn ?? 0) + 1;")
    send(s, "One.")
    send(s, "Two.")
    assert state_at(s)["turn"] == 2
    run(collect(s.generate("retry")))
    assert state_at(s)["turn"] == 2  # not 3: the retry ran from the data at "Two."
    s.select_sibling(s.tale.tree.cursor, 0)
    assert state_at(s)["turn"] == 2


def test_resume_runs_no_hooks():
    s, fake = scripted(output="text = text + ' X';")
    fake.scripts.append([chunk("Cut", finish="length")])
    send(s, "Go.")
    s.profile.supports_prefill = "true"
    fake.scripts.append([chunk(" off.", finish="stop")])
    run(collect(s.generate("continue")))
    assert path(s)[-1] == ("assistant", "Cut X off.")


def test_disabled_scripts_do_not_run():
    s, fake = scripted(input="text = 'changed';")
    s.tale.scripts.enabled = False
    send(s, "Mine.")
    assert path(s)[0] == ("user", "Mine.")


# --------------------------------------------------------------------------- #
# HTTP: code, state, taking over a card
# --------------------------------------------------------------------------- #


def test_http_scripts_and_adopting_a_card():
    s, fake = scripted()
    c = TestClient(create_app(s))
    guard = c.get("/api/state").json()["tale"]["guard"]
    code = {"enabled": True, "items": [{"id": SID, "name": "Bridge", "output": modifier(CARD_SCRIPT)}]}
    r = c.post("/api/scripts", json={"scripts": code, "guard": guard})
    assert r.status_code == 200 and r.json()["state"]["scripts"] == {"present": True, "enabled": True, "missing": []}
    assert c.post("/api/scripts", json={"scripts": {"oops": 1}, "guard": guard}).status_code == 400
    c.post("/api/generate", json={"action": "send", "input": "Walk."})
    view = c.get("/api/scripts").json()
    assert view["states"][SID]["turn"] == 1 and [(x["title"], x["origin"]) for x in view["cards"]] == [("Bridge", "script")]
    assert view["last"][-1]["hook"] == "output"
    card_id = view["cards"][0]["id"]
    r = c.post("/api/world_info/adopt", json={"id": card_id})
    assert r.status_code == 200 and r.json()["context"]["world_info"][0]["title"] == "Bridge"
    assert c.get("/api/scripts").json()["cards"] == []
    s.undo()
    s.undo()
    assert [e.title for e in s.tale.context.world_info] == ["Bridge"]  # now the user's: it stays
    assert c.post("/api/world_info/adopt", json={"id": "nope"}).status_code == 404


def test_scripts_are_saved_with_the_tale(tmp_path):
    from tale_buffet.storage import JsonFileStore

    s, _ = scripted(output=CARD_SCRIPT)
    s.store = JsonFileStore(tmp_path)
    s.set_title("Bridge story")
    send(s, "Walk.")
    loaded = JsonFileStore(tmp_path).load("Bridge story")
    assert loaded.scripts.items[0].output == s.tale.scripts.items[0].output
    assert snapshot_at(loaded.tree).state_of(SID)["turn"] == 1


def test_a_card_coming_under_script_control_is_announced_once():
    s, fake = scripted(output="const c = storyCards.find(c => c.title === 'Configure'); if (c) c.entry = 'set ' + info.actionCount;")
    s.tale.context.world_info = [WorldInfoEntry(id="cfg", title="Configure", content="by hand", type="class")]
    first = send(s, "Go.")
    assert first[-1]["card_notices"] == [
        "Test changed your card “Configure”: it is under script control now (World Info, Managed by scripts)"]
    view = s.view()["script_cards"]
    assert [(c["id"], c["origin"]) for c in view["cards"]] == [("cfg", "script_changed")]
    assert view["touched_ids"] == ["cfg"] and view["touched_types"] == ["class"]
    second = send(s, "Again.")
    assert second[-1]["status"] == "completed" and second[-1]["card_notices"] == []  # still the script's
    s.undo(); s.undo(); s.undo(); s.undo()
    assert s.view()["script_cards"]["cards"] == []  # before the script took it, it is the user's again


# --------------------------------------------------------------------------- #
# Several scripts, one after another
# --------------------------------------------------------------------------- #


def several(*scripts):
    """scripts: (name, {hook: body}) pairs, run in this order."""
    s, fake = make_session()
    s.script_engine = ENGINE
    s.tale.scripts = Scripts(items=[
        Script(id=f"s{i + 1}", name=name, **{k: modifier(v) if k != "library" else v for k, v in hooks.items()})
        for i, (name, hooks) in enumerate(scripts)])
    return s, fake


def test_scripts_run_in_order_each_on_the_previous_result_with_its_own_state():
    s, fake = several(
        ("A", {"input": "text = text + ' [A]'; state.seen = text;"}),
        ("B", {"input": "text = text + ' [B]'; state.seen = text; state.mine = (state.mine ?? 0) + 1;"}),
    )
    send(s, "Go.")
    assert s.tale.tree.path()[0].content == "Go. [A] [B]"
    snap = snapshot_at(s.tale.tree)
    assert snap.state_of("s1") == {"memory": {}, "seen": "Go. [A]"}  # A never sees B's state
    assert snap.state_of("s2") == {"memory": {}, "seen": "Go. [A] [B]", "mine": 1}
    assert [r["script"] for r in s.last_scripts] == ["A", "B"]


def test_a_stop_ends_the_chain():
    s, fake = several(
        ("Commands", {"input": "if (text.startsWith('/')) { text = ''; stop = true; }"}),
        ("Story", {"input": "state.ran = true;"}),
    )
    events = send(s, "/help")
    assert events[-1]["status"] == "script_stop" and "Commands stopped the action" in events[-1]["error"]
    assert "ran" not in snapshot_at(s.tale.tree).state_of("s2")
    assert s.last_scripts[-1] == {"hook": "input", "script": "Story", "skipped": "not run: Commands stopped the action"}


def test_disabled_scripts_are_skipped_and_the_others_run():
    s, fake = several(("Off", {"input": "text = 'off';"}), ("On", {"input": "text = text + '!';"}))
    s.tale.scripts.items[0].enabled = False
    send(s, "Hi")
    assert s.tale.tree.path()[0].content == "Hi!"


def test_an_error_names_the_script_and_keeps_the_runs_before_it():
    s, fake = several(("Good", {"input": "log('fine');"}), ("Bad", {"input": "throw new Error('broken');"}))
    events = send(s, "Hi")
    assert events[-1]["status"] == "error" and "Bad / input" in events[-1]["error"] and path(s) == []
    assert s.last_scripts[0]["script"] == "Good" and s.last_scripts[0]["logs"] == ["fine"]
    assert "Bad / input" in s.last_scripts[-1]["hook"]


def test_overlapping_changes_are_announced_once_and_then_only_listed():
    both = "text = text.replace('Recent Story:', 'Recent Story: [{}]');"
    s, fake = several(("A", {"context": both.replace("{}", "a")}), ("B", {"context": both.replace("{}", "b")}),
                      ("C", {"context": "state.x = 1;"}))
    first = send(s, "Go.")
    assert first[-1]["script_overlaps"] == ["A and B both changed Recent Story"]
    assert {"hook": "context", "note": "A and B both changed Recent Story"} in s.last_scripts
    assert [r.get("changed") for r in s.last_scripts if r.get("script")] == [["story"], ["story"], None]
    second = send(s, "Again.")
    assert second[-1]["script_overlaps"] == []  # already said
    assert {"hook": "context", "note": "A and B both changed Recent Story"} in s.last_scripts
    assert "scripts: A and B both changed Recent Story" in s.last_record["scripts"]["notes"]


def test_two_scripts_writing_one_card_is_an_overlap_and_the_notice_names_the_first():
    s, fake = several(
        ("Maker", {"output": "if (!storyCards.some(c => c.title === 'Shared')) addStoryCard('k', 'one', 'Note', 'Shared');"}),
        ("Editor", {"output": "for (const c of storyCards) if (c.title === 'Shared') c.entry += ' two';"}),
    )
    events = send(s, "Go.")
    assert events[-1]["card_notices"] == ["Maker added the card “Shared” (World Info, Managed by scripts)"]
    assert events[-1]["script_overlaps"] == ["Maker and Editor both changed the card “Shared”"]


def test_removing_a_script_drops_its_state():
    s, fake = several(("A", {"input": "state.a = 1;"}), ("B", {"input": "state.b = 1;"}))
    send(s, "Go.")
    data = s.tale.scripts.to_dict()
    data["items"] = data["items"][:1]
    s.set_scripts(data, guard=s.view()["tale"]["guard"])
    assert set(snapshot_at(s.tale.tree).states) == {"s1"}


def test_a_script_that_rebuilds_the_context_after_another_one_is_flagged():
    s, fake = several(
        ("Weather", {"context": "text = text.replace('Recent Story:', 'Recent Story: [rain]');"}),
        ("Rebuild", {"context": "text = 'Everything, my way.';"}),
    )
    events = send(s, "Go.")
    assert events[-1]["script_overlaps"] == [
        "Rebuild rebuilt the whole context after Weather changed Recent Story: Weather's change may be lost"]
