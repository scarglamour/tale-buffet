"""Chronicles, pure parts (docs/plans/2026-11-22-chronicles-core.md, SPEC §20):
the data model with context deltas, scene operations, and the Play / Plan /
End scene prompts."""

import itertools
import json

import pytest

from tale_buffet.chat import Chat
from tale_buffet.chat_prompt import build_chat_prompt
from tale_buffet.chronicle import (
    DEFAULT_PLANNING_PROMPT, Chronicle, check_turn_delete, delete_scene, end_scene, ending_number, new_chronicle, new_next_scene,
    rename_scene,
)
from tale_buffet.chronicle_prompt import (
    ChronicleSettings, build_end_scene_prompt, build_planning_prompt, build_scene_prompt, parse_end_scene,
)
from tale_buffet.model import AuthorsNote, ModelError, WorldInfoEntry
from tale_buffet.prompt import (
    DEFAULT_CONTINUE_NUDGE as NUDGE, Budget, PromptSettings, RUNNING_WINDOW, TRIM_MIDDLE,
)
from tale_buffet.tale import Tale

NOTE = "[The last moments of the previous scene, for continuity. A new scene begins after them.]"
COAUTHOR = "[Mode: co-authoring — the user's turns are passages of the manuscript.]"
PLAYER = "[Mode: roleplay — the user's turns are the protagonist's actions.]"
PLAIN = PromptSettings(labels={})  # no labels: messages are easy to compare


_counter = itertools.count()


def ids():
    """One id source for the whole run: trees and scenes never share an id."""
    return lambda: f"id{next(_counter)}"


def play(scene, *turns):
    for role, text in turns:
        scene.tree.append(role, text, origin="input" if role == "user" else "generation")
    return scene.tree.cursor_node


def chronicle_with_next(*turns, ending_summary="It rained.", **parent_ctx):
    """A root scene played and ended, and its next scene."""
    c = new_chronicle("Rain", id_factory=ids())
    root = c.current
    for k, v in parent_ctx.items():
        setattr(root.context, k, v)
    leaf = play(root, *(turns or [("user", "U1"), ("assistant", "A1")]))
    nxt = end_scene(c, root.id, leaf.id, ending_summary, "- a new card", "Scene 2", id_factory=ids(), now=lambda: "t")
    return c, root, leaf, nxt


def roles(r):
    return [(m["role"], m["content"]) for m in r.messages if m["role"] != "system"]


def round_trip(c):
    return Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))


# --------------------------------------------------------------------------- #
# Data model and deltas
# --------------------------------------------------------------------------- #


def test_round_trip_and_a_non_root_scene_is_a_delta():
    c, root, leaf, nxt = chronicle_with_next(plot_essentials="PE", summary="Earlier.")
    nxt.context.outline = [{"text": "the storm", "status": "pending"}]
    d = c.to_dict()
    assert d["kind"] == "chronicle" and "context" in d["scenes"][root.id]
    raw = d["scenes"][nxt.id]
    assert "context" not in raw and "context_delta" in raw
    again = round_trip(c)
    assert again.to_dict() == d
    assert again.scenes[nxt.id].context == nxt.context
    assert again.scenes[nxt.id].parent == {"scene": root.id, "leaf": leaf.id}


def test_memory_growth_is_stored_as_text_ops():
    long_memory = "".join(f"Line {i} of what happened before.\n" for i in range(20))
    c, root, leaf, nxt = chronicle_with_next(summary=long_memory)
    (item,) = [s for s in c.to_dict()["scenes"][nxt.id]["context_delta"]["set"] if s["path"] == ["summary"]]
    assert "value" not in item and item["text_ops"][0] == ["=", 20]
    assert round_trip(c).scenes[nxt.id].context.summary.endswith("[Scene 1]\nIt rained.")


def test_world_info_order_and_one_changed_card_survive_the_delta():
    cards = [WorldInfoEntry(id=k, title=k, content=k.upper()) for k in "abc"]
    c, root, leaf, nxt = chronicle_with_next(world_info=cards)
    nxt.context.world_info = [nxt.context.world_info[2], nxt.context.world_info[0], nxt.context.world_info[1]]
    nxt.context.world_info[0].content = "C changed"
    delta = c.to_dict()["scenes"][nxt.id]["context_delta"]
    assert {"path": ["world_info", "c", "content"], "value": "C changed"} in delta["set"]
    again = round_trip(c).scenes[nxt.id].context.world_info
    assert [(e.id, e.content) for e in again] == [("c", "C changed"), ("a", "A"), ("b", "B")]


def test_a_broken_delta_names_the_scene():
    c, root, leaf, nxt = chronicle_with_next(summary="x")
    d = c.to_dict()
    d["scenes"][nxt.id]["context_delta"] = {"unset": [["world_info", "nope"]]}
    with pytest.raises(ModelError, match=f"scene {nxt.id}"):
        Chronicle.from_dict(d)


@pytest.mark.parametrize("delta", [{"set": 1.5}, {"unset": 7}, {"order": True}, {"set": "x", "unset": 3}])
def test_a_delta_of_the_wrong_type_is_a_model_error(delta):
    """The Memory → summary rename ran before the type checks and raised
    TypeError (an HTTP 500 on import) for a `set` that is not a list."""
    c, root, leaf, nxt = chronicle_with_next(summary="x")
    d = c.to_dict()
    d["scenes"][nxt.id]["context_delta"] = delta
    with pytest.raises(ModelError):
        Chronicle.from_dict(d)


def test_an_old_per_chronicle_planning_prompt_is_dropped():
    c, root, leaf, nxt = chronicle_with_next()
    d = c.to_dict()
    assert d["settings"] == {"continuity_turns": 4}
    d["settings"]["planning_prompt"] = "old"
    assert Chronicle.from_dict(d).to_dict() == c.to_dict()


def test_other_kinds_are_not_chronicles():
    with pytest.raises(ModelError, match="not a chronicle"):
        Chronicle.from_dict(Tale().to_dict())


# --------------------------------------------------------------------------- #
# Scene operations
# --------------------------------------------------------------------------- #


def test_new_next_scene_copies_the_parent_and_appends_the_summary():
    c, root, leaf, nxt = chronicle_with_next(summary="Earlier.", plot_essentials="PE", outline=[{"text": "old beats", "status": "pending"}])
    root.mode = "player"
    other = new_next_scene(c, root.id, leaf.id, "Scene 2b", id_factory=ids())
    assert nxt.context.summary == "Earlier.\n\n[Scene 1]\nIt rained."
    assert nxt.context.outline == [] and nxt.context.plot_essentials == "PE" and nxt.tab == "plan"
    assert nxt.mode == "coauthor" and other.mode == "player"  # the parent's mode when created
    nxt.context.plot_essentials = "changed in 2"
    root.context.plot_essentials = "changed in 1"
    assert other.context.plot_essentials == "PE"
    assert root.status == "finished" and nxt.status == "planning"
    play(nxt, ("user", "x"))
    assert nxt.status == "playing" and ending_number(c, nxt) == 2


def test_end_scene_twice_on_one_turn_is_refused():
    c, root, leaf, nxt = chronicle_with_next()
    with pytest.raises(ModelError, match="New next scene"):
        end_scene(c, root.id, leaf.id, "again", "")


def test_deleting_an_ending_turn_is_refused():
    c, root, leaf, nxt = chronicle_with_next()
    with pytest.raises(ModelError, match="scene ends"):
        check_turn_delete(root, root.tree.path()[0].id)  # the ending is after it
    check_turn_delete(nxt, nxt.tree.root)  # nothing there: fine


def test_deleting_a_scene_removes_its_descendants_and_not_the_root():
    c, root, leaf, nxt = chronicle_with_next()
    leaf2 = play(nxt, ("user", "U"), ("assistant", "A"))
    third = end_scene(c, nxt.id, leaf2.id, "s", "", "Scene 3", id_factory=ids())
    c.current_scene = third.id
    assert delete_scene(c, nxt.id) == [nxt.id, third.id]
    assert list(c.scenes) == [root.id] and c.current_scene == root.id
    with pytest.raises(ModelError, match="first scene"):
        delete_scene(c, root.id)
    rename_scene(c, root.id, "Opening")
    assert root.title == "Opening"


# --------------------------------------------------------------------------- #
# Play prompt
# --------------------------------------------------------------------------- #


def test_play_system_order_has_the_outline_after_plot_essentials():
    c, root, leaf, nxt = chronicle_with_next(plot_essentials="PE", summary="Earlier.")
    c.instructions = "Narrate."
    nxt.context.outline = [{"text": "beat", "status": "pending"}]
    nxt.context.world_info = [WorldInfoEntry(id="w", keys=["U1"], content="Card")]
    r = build_scene_prompt(c, nxt, [], settings=PromptSettings())
    system = r.messages[0]["content"]
    order = [system.index(x) for x in ("Narrate.", "PE", "## SCENE OUTLINE", "1. beat [next]", "Earlier.", "Card")]
    assert order == sorted(order)  # the card fired from a continuity turn
    assert r.spans_for("outline")


def test_continuity_turns_keep_their_roles_after_the_note():
    c, root, leaf, nxt = chronicle_with_next(("user", "U1"), ("assistant", "A1"), ("assistant", "A2"))
    play(nxt, ("assistant", "B1"))
    r = build_scene_prompt(c, nxt, nxt.tree.path(), settings=PLAIN)
    # A nudge across the boundary; the mode line (with the Author's Note, depth 1)
    # goes before the generation-point nudge, the latest user-side message (2026-11-27).
    assert roles(r) == [("user", f"{NOTE}\n\nU1"), ("assistant", "A1"), ("user", NUDGE), ("assistant", "A2"),
                        ("user", NUDGE), ("assistant", "B1"), ("user", f"{COAUTHOR}\n\n{NUDGE}")]
    assert r.spans_for(f"continuity:{root.tree.path()[0].id}") and r.spans_for("continuity_note")


def test_play_authors_note_counts_the_scenes_own_user_side_messages():
    """2026-11-27 (section 6.3): inside the scene, the continue nudges count;
    continuity turns are never anchors."""
    c, root, leaf, nxt = chronicle_with_next(("user", "U1"), ("assistant", "A1"))
    play(nxt, ("assistant", "B1"), ("assistant", "B2"))

    def an_before(depth):
        nxt.context.authors_note = AuthorsNote(text="STEER", depth=depth, enabled=True)
        r = build_scene_prompt(c, nxt, nxt.tree.path(), settings=PLAIN)
        msgs = roles(r)
        return next(i for i, (_, t) in enumerate(msgs) if "STEER" in t), msgs, r

    i, msgs, r = an_before(1)
    assert i == len(msgs) - 1 and msgs[i][1].endswith(NUDGE)  # before the generation-point nudge
    assert r.an_anchor == "before the continue nudge at the generation point"
    i, msgs, r = an_before(2)
    assert msgs[i + 1] == ("assistant", "B2") and r.an_anchor.startswith("before the continue nudge after turn:")
    # Deeper than the scene's anchors: clamped to the first of them (the nudge
    # before B1, across the boundary), never a continuity turn.
    i, msgs, r = an_before(9)
    assert msgs[i + 1] == ("assistant", "B1") and "STEER" not in msgs[0][1]


def test_the_root_scene_has_no_continuity_and_its_own_begin_nudge():
    c = new_chronicle("x")
    r = build_scene_prompt(c, c.current, [], settings=PLAIN)
    assert roles(r) == [("user", f"{COAUTHOR}\n\n[Begin the scene.]")]
    c2, root, leaf, nxt = chronicle_with_next()
    assert roles(build_scene_prompt(c2, nxt, [], settings=PLAIN))[-1][1].endswith("[Begin the scene.]")


def test_an_depth_ignores_continuity_turns_and_the_mode_line_goes_before_it():
    c, root, leaf, nxt = chronicle_with_next(("user", "U1"), ("assistant", "A1"))
    nxt.context.authors_note = AuthorsNote(text="Terse.", depth=1)
    play(nxt, ("user", "S1"), ("assistant", "B1"), ("user", "S2"))
    r = build_scene_prompt(c, nxt, nxt.tree.path(), settings=PLAIN)
    an = "[Author's note — instruction, not part of the story: Terse.]"
    assert roles(r) == [("user", f"{NOTE}\n\nU1"), ("assistant", "A1"), ("user", "S1"), ("assistant", "B1"),
                        ("user", f"{COAUTHOR}\n\n{an}\n\nS2")]


def test_mode_line_also_with_the_authors_note_off_and_in_player_mode():
    c, root, leaf, nxt = chronicle_with_next()
    nxt.mode = "player"
    nxt.context.authors_note = AuthorsNote(text="Terse.", depth=0, enabled=False)
    play(nxt, ("user", "S1"))
    r = build_scene_prompt(c, nxt, nxt.tree.path(), settings=PLAIN)
    assert roles(r)[-1] == ("user", f"S1\n\n{PLAYER}") and r.spans_for("mode") and not r.spans_for("authors_note")


def test_coauthor_template_wraps_only_coauthor_scene_turns():
    cs = ChronicleSettings(coauthor_turn_template="[Passage]\n{text}")
    c, root, leaf, nxt = chronicle_with_next()
    root.mode = "player"  # the continuity turns use the parent's mode
    play(nxt, ("user", "S1"))
    r = build_scene_prompt(c, nxt, nxt.tree.path(), settings=PLAIN, chronicle_settings=cs)
    assert roles(r)[0][1] == f"{NOTE}\n\nU1" and roles(r)[-1][1] == f"{COAUTHOR}\n\n[Passage]\nS1"
    nxt.mode = "player"
    assert roles(build_scene_prompt(c, nxt, nxt.tree.path(), settings=PLAIN, chronicle_settings=cs))[-1][1].endswith(
        "\n\nS1")


@pytest.mark.parametrize("overflow", [RUNNING_WINDOW, TRIM_MIDDLE])
def test_continuity_is_dropped_before_scene_turns(overflow):
    long = "x" * 600
    c, root, leaf, nxt = chronicle_with_next(("user", "U1 " + long), ("assistant", "A1 " + long))
    play(nxt, ("user", "S1 " + long), ("assistant", "B1 " + long), ("user", "S2"))
    settings = PromptSettings(labels={}, overflow=overflow, keep_head_turns=1)
    r = build_scene_prompt(c, nxt, nxt.tree.path(), settings=settings, budget=Budget(600, 100, 0))
    assert all(d.startswith("continuity:") for d in r.dropped_turns) and len(r.dropped_turns) == 2
    assert not r.spans_for("continuity_note")  # the note went with the last of them
    assert "S1" in r.messages[0]["content"] or any("S1" in m["content"] for m in r.messages)


# --------------------------------------------------------------------------- #
# End scene
# --------------------------------------------------------------------------- #


def test_end_scene_request_follows_the_scene_path():
    c = new_chronicle("x")
    root = c.current
    leaf = play(root, ("user", "U1"), ("assistant", "A1"))
    play(root, ("user", "U2"), ("assistant", "A2"))  # after the chosen leaf: not sent
    r = build_end_scene_prompt(c, root, leaf.id, settings=PLAIN)
    assert roles(r)[0] == ("user", f"{COAUTHOR}\n\nU1") and roles(r)[1] == ("assistant", "A1")
    assert r.messages[-1]["content"].startswith("[OOC")
    assert r.spans_for("end_scene") and all("U2" not in m["content"] for m in r.messages)


def test_parse_end_scene():
    text = "Some preamble.\n## Summary\nThey met.\n\nIt rained.\n### WORLD INFO changes ###\n- Tessa: new\n"
    assert parse_end_scene(text) == ("They met.\n\nIt rained.", "- Tessa: new")
    assert parse_end_scene("# summary\nA\n# World info\nB") == ("A", "B")
    assert parse_end_scene("Just a summary.\n- a bullet") == ("Just a summary.\n- a bullet", "")


def test_text_mode_renders_scene_prompts_with_the_tags():
    preset = {"id": "t", "text_mode": {"bos": "<s>", "user_open": "[U]", "user_close": "[/U]", "assistant_open": "[A]",
                                        "assistant_close": "[/A]", "system_open": "[S]", "system_close": "[/S]",
                                        "generation_prefix_no_thinking": "[A]"}}
    c, root, leaf, nxt = chronicle_with_next()
    r = build_scene_prompt(c, nxt, [], preset, "text", settings=PLAIN)
    assert r.prompt.startswith("<s>[S]") and r.prompt.endswith("[Begin the scene.][/U][A]")
    r = build_planning_prompt(c, nxt, [], preset, "text", pending_input="Ideas?")
    assert r.prompt.endswith("Ideas?[/U][A]")
    r = build_end_scene_prompt(c, root, leaf.id, preset, "text", settings=PLAIN)
    assert "[OOC" in r.prompt and r.prompt.endswith("[/U][A]")


# --------------------------------------------------------------------------- #
# Plan prompt
# --------------------------------------------------------------------------- #


def test_plan_system_holds_only_the_planning_prompt_and_the_reference_comes_first():
    c, root, leaf, nxt = chronicle_with_next(plot_essentials="PE", outline=[{"text": "old", "status": "pending"}], summary="Earlier.")
    c.instructions = "Narrate."
    nxt.context.authors_note = AuthorsNote(text="Terse.")
    nxt.context.world_info = [WorldInfoEntry(id="w", title="Tessa", content="Owner.")]
    nxt.planning.append("user", "What next?", origin="input")
    r = build_planning_prompt(c, nxt, nxt.planning.path())
    assert r.messages[0] == {"role": "system", "content": DEFAULT_PLANNING_PROMPT}
    own = build_planning_prompt(c, nxt, nxt.planning.path(), planning_prompt="Plan tersely.")
    assert own.messages[0] == {"role": "system", "content": "Plan tersely."}
    ref = r.messages[1]
    assert ref["role"] == "user" and ref["content"].startswith("[Reference")
    heads = ["## NARRATOR'S INSTRUCTIONS", "## PLOT ESSENTIALS", "## PREVIOUS SCENE'S OUTLINE", "## STORY SUMMARY",
             "## WORLD INFO", "## AUTHOR'S NOTE", "## END OF THE PREVIOUS SCENE", "## WORLD INFO SUGGESTIONS"]
    at = [ref["content"].index(h) for h in heads]
    assert at == sorted(at) and "## CURRENT OUTLINE DRAFT" not in ref["content"]  # empty: left out
    assert ref["content"].endswith("What next?") and len(r.messages) == 2  # merged with the first turn
    assert "Co-author: U1" in ref["content"] and "Narrator: A1" in ref["content"]
    root.mode = "player"
    assert "Player: U1" in build_planning_prompt(c, nxt, []).messages[1]["content"]


def test_plan_over_budget_drops_transcript_lines_then_old_planning_turns():
    long = "x" * 900
    c, root, leaf, nxt = chronicle_with_next(("user", "U1 " + long), ("assistant", "A1 " + long),
                                             plot_essentials="PE")
    for i in range(3):
        nxt.planning.append("user", f"Q{i} " + long, origin="input")
        nxt.planning.append("assistant", f"R{i} " + long, origin="generation")
    r = build_planning_prompt(c, nxt, nxt.planning.path(), budget=Budget(1400, 100, 0))
    assert r.dropped_turns[:2] == [f"transcript:{t.id}" for t in root.tree.path()]
    assert any(d.startswith("turn:") for d in r.dropped_turns[2:])
    assert "earlier turns omitted" in r.messages[1]["content"] and "PE" in r.messages[1]["content"]


def test_plain_chats_are_unchanged():
    tale = Tale(title="T")
    tale.context.plot_essentials = "PE"
    r = build_chat_prompt(Chat(), [], tale)
    assert len(r.messages) == 1 and r.messages[0]["role"] == "system" and "PE" in r.messages[0]["content"]


def test_world_info_scans_every_turn_when_there_are_fewer_than_the_scan_depth():
    """Regression (found 2026-11-22): with fewer history blocks than
    wi_scan_depth, a negative slice start scanned only the last turns."""
    tale = Tale()
    tale.context.world_info = [WorldInfoEntry(id="w", keys=["lantern"], content="Card")]
    tale.tree.append("user", "I light the lantern.", origin="input")
    tale.tree.append("assistant", "It glows.", origin="generation")
    tale.tree.append("user", "I walk on.", origin="input")
    from tale_buffet.prompt import build_prompt
    r = build_prompt(tale, tale.tree.path(), settings=PromptSettings(wi_scan_depth=4))
    assert [h.entry_id for h in r.wi_fired] == ["w"]
