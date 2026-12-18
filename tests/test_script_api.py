"""Section 18: the AI Dungeon-style API a hook sees, and what it leaves behind."""

import pytest

from tale_buffet.model import Script, ScriptSnapshot, WorldInfoEntry

SID = "s1"  # the script's id in these tests
from tale_buffet.sandbox import RESULT, RUNTIME, QuickJSEngine, ScriptError
from tale_buffet.script_api import (
    HookWorld,
    cards_snapshot,
    from_card,
    history_for,
    keys_from_text,
    keys_to_text,
    run_hook,
    to_card,
)
from tale_buffet.script_state import effective_world_info
from tale_buffet.tree import TurnTree


@pytest.fixture(scope="module")
def engine():
    return QuickJSEngine()


def hook(body, *, library=""):
    """An AI Dungeon-style hook: body runs inside the modifier."""
    code = f"const modifier = (text) => {{\n{body}\n  return {{ text, stop }};\n}};\nmodifier(text);"
    return Script(id=SID, library=library, input=code, context=code, output=code)


def base():
    return [WorldInfoEntry(id="u1", title="Tessa", keys=["Tessa", "the deli"], content="Tessa runs a deli.",
                           always_on=True, updated_at="2026-11-01T00:00:00+00:00"),
            WorldInfoEntry(id="u2", title="Marco", keys=["Marco"], content="Marco bakes.")]


def world(snapshot=None, history=None):
    return HookWorld(snapshot=snapshot or ScriptSnapshot(), base=base(), history=history or [], max_chars=16000)


# --------------------------------------------------------------------------- #
# Cards
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("keys", [[], ["Tessa"], ["Tessa", "the deli"], ["a", " b"], ["x", ""]])
def test_keys_round_trip(keys):
    assert keys_from_text(keys_to_text(keys)) == keys


def test_card_round_trip_keeps_flags():
    e = base()[0]
    card = to_card(e)
    assert card == {"id": "u1", "title": "Tessa", "keys": "Tessa,the deli", "entry": "Tessa runs a deli.", "type": "",
                    "description": "", "createdAt": e.updated_at, "updatedAt": e.updated_at}
    back = from_card(card, e)
    assert back.to_dict() == e.to_dict()


def test_unchanged_cards_leave_no_trace():
    b = base()
    assert cards_snapshot(b, b, [to_card(e) for e in b]) == {}


def test_cards_snapshot_records_changes_removals_and_additions():
    b = base()
    after = [dict(to_card(b[0]), entry="Tessa sold the deli."),
             {"id": "s1", "title": "Settings", "keys": "", "entry": "> Speed: 2", "type": "Settings", "description": ""}]
    cards = cards_snapshot(b, b, after)
    assert list(cards) == ["u1", "s1", "u2"]
    assert cards["u1"].content == "Tessa sold the deli." and cards["u1"].always_on  # flags kept
    assert cards["u1"].updated_at != b[0].updated_at  # changed now
    assert cards["s1"].type == "Settings" and cards["u2"] is None


def test_a_card_changed_back_needs_no_trace():
    b = base()
    changed = ScriptSnapshot(cards={"u1": WorldInfoEntry.from_dict({**b[0].to_dict(), "content": "other"})})
    before = effective_world_info(b, changed)
    assert cards_snapshot(b, before, [to_card(e) for e in b]) == {}


# --------------------------------------------------------------------------- #
# Running hooks
# --------------------------------------------------------------------------- #


def test_text_and_stop(engine):
    out = run_hook(engine, hook("text = text.toUpperCase(); stop = text.startsWith('/');"), "input", "/set x", world())
    assert (out.text, out.stop, out.text_changed) == ("/SET X", True, True)


def test_the_result_object_wins_over_the_globals(engine):
    scripts = Script(id=SID, output="globalThis.text = 'global';\nconst modifier = () => ({ text: 'returned' });\nmodifier(text);")
    assert run_hook(engine, scripts, "output", "x", world()).text == "returned"


def test_globals_are_used_when_the_hook_returns_nothing(engine):
    scripts = Script(id=SID, output="text = text + '!';")
    assert run_hook(engine, scripts, "output", "hi", world()).text == "hi!"


def test_state_persists_through_the_snapshot_and_memory_exists(engine):
    scripts = hook("state.turns = (state.turns ?? 0) + 1; state.memory.authorsNote = 'rain';")
    first = run_hook(engine, scripts, "input", "a", world())
    assert first.snapshot.state_of(SID) == {"memory": {"authorsNote": "rain"}, "turns": 1}
    second = run_hook(engine, scripts, "input", "b", world(first.snapshot))
    assert second.snapshot.state_of(SID)["turns"] == 2


def test_message_is_reported_only_when_new(engine):
    scripts = hook("state.message = 'Hello';")
    first = run_hook(engine, scripts, "output", "x", world())
    assert first.message == "Hello"
    assert run_hook(engine, scripts, "output", "x", world(first.snapshot)).message is None


def test_story_cards_api(engine):
    body = """
      addStoryCard("%@%");
      const card = storyCards.find((c) => c.title === "%@%");
      Object.assign(card, { title: "Config", type: "class", entry: "> On: true", description: "notes" });
      addStoryCard("Bridge, river", "The bridge is closed.", "location", "Old Bridge", "from a script");
      storyCards.find((c) => c.title === "Tessa").entry = "Tessa sold the deli.";
      removeStoryCard(storyCards.findIndex((c) => c.title === "Marco"));
      log(storyCards.length);
    """
    out = run_hook(engine, hook(body), "context", "ctx", world())
    cards = out.snapshot.cards
    added = [c for cid, c in cards.items() if cid not in ("u1", "u2")]
    assert [(c.title, c.type, c.content, c.notes) for c in added] == [
        ("Config", "class", "> On: true", "notes"), ("Old Bridge", "location", "The bridge is closed.", "from a script")]
    assert added[1].keys == ["Bridge", " river"]
    assert cards["u1"].content == "Tessa sold the deli." and cards["u2"] is None
    assert out.logs == ["3"]
    wi = effective_world_info(base(), out.snapshot)
    assert [e.title for e in wi] == ["Tessa", "Config", "Old Bridge"]


def test_new_card_ids_are_unique_across_runs(engine):
    scripts = hook('addStoryCard("x" + Math.random());')
    a = run_hook(engine, scripts, "input", "", world())
    b = run_hook(engine, scripts, "input", "", world(a.snapshot))
    ids = [cid for cid in b.snapshot.cards if cid not in ("u1", "u2")]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_card_function_errors_name_the_hook(engine):
    with pytest.raises(ScriptError) as e:
        run_hook(engine, hook("removeStoryCard(99);"), "output", "x", world())
    assert e.value.kind == RUNTIME and e.value.part == "output" and "no story card at index 99" in str(e.value)


@pytest.mark.parametrize("body, problem", [
    ("text = 5;", "text as a string"),
    ("state = [];", "state must stay an object"),
    ("storyCards = 'none';", "storyCards must stay an array"),
])
def test_wrong_results_are_refused(engine, body, problem):
    with pytest.raises(ScriptError) as e:
        run_hook(engine, hook(body), "input", "x", world())
    assert e.value.kind == RESULT and problem in str(e.value)


def test_history_and_info(engine):
    t = TurnTree()
    t.append("user", "You open the deli.", origin="input")
    t.append("assistant", "Marco waves.", origin="generation")
    t.append("assistant", "", origin="generation")  # empty turns are left out
    history = history_for(t.path(), "You wave back.")
    assert [(h["type"], h["text"]) for h in history] == [
        ("start", "You open the deli."), ("continue", "Marco waves."), ("story", "You wave back.")]
    scripts = hook("log(history.map((h) => h.type).join(','), info.actionCount, info.maxChars);")
    out = run_hook(engine, scripts, "context", "", world(history=history))
    assert out.logs == ["start,continue,story 3 16000"]


def test_the_world_given_is_never_changed(engine):
    w = world(ScriptSnapshot(states={SID: {"n": 1}}))
    run_hook(engine, hook("state.n = 2; storyCards.length = 0;"), "input", "", w)
    assert w.snapshot.state_of(SID) == {"n": 1} and [e.content for e in w.base] == ["Tessa runs a deli.", "Marco bakes."]


def test_the_opening_gets_placeholders_as_on_ai_dungeon(engine):
    # Toolbox reads state.placeholders when the story is empty (the opening).
    scripts = hook("log(JSON.stringify(state.placeholders)); delete state.placeholders;")
    assert run_hook(engine, scripts, "input", "Begin.", world()).logs == ["[]"]
    later = world(history=[{"text": "Begin.", "type": "start", "rawText": "Begin."}])
    assert run_hook(engine, scripts, "input", "Next.", later).logs == ["undefined"]
    kept = run_hook(engine, hook("state.x = 1;"), "input", "Begin.", world())
    assert "placeholders" not in kept.snapshot.state_of(SID)  # the empty list is not stored


def test_add_story_card_can_return_the_card(engine):
    # Inner-Self: addStoryCard(keys, entry, type, title, description, { returnCard: true })
    body = """
      const card = addStoryCard('{"agent":"Mira"}', "// new", "Brain", "Mira", "{}", { returnCard: true });
      card.description = '{"1": "She does not trust him."}';
      log(typeof addStoryCard("x"), typeof card);
    """
    out = run_hook(engine, hook(body), "output", "x", world())
    assert out.logs == ["number object"]
    brain = next(c for c in out.snapshot.cards.values() if c is not None and c.title == "Mira")
    assert (brain.type, brain.notes) == ("Brain", '{"1": "She does not trust him."}')


@pytest.mark.parametrize("hook_name, seen", [("input", "undefined"), ("context", "16000"), ("output", "undefined")])
def test_max_chars_is_given_to_the_context_hook_only(engine, hook_name, seen):
    # As on AI Dungeon; Inner-Self tells the hooks apart by it.
    out = run_hook(engine, hook("log(String(info.maxChars));"), hook_name, "x", world())
    assert out.logs == [seen]
