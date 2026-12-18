"""The Story summary replaces Memory; Summarize older turns
(docs/plans/2026-11-27-story-summary.md; SPEC sections 5, 6.1, 10.1, 20).

Summarized turns stay in the prompt while there is room and are dropped
first (the user, 2026-11-27)."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.chat import Chat, normalize_reference
from tale_buffet.chat_prompt import build_chat_prompt
from tale_buffet.chronicle import Chronicle, new_chronicle
from tale_buffet.export import ExportOptions, export_markdown
from tale_buffet.importers import import_save
from tale_buffet.model import AuthorsNote, Context, WorldInfoEntry
from tale_buffet.prompt import TRIM_MIDDLE, Budget, PromptSettings, build_prompt, estimate_tokens
from tale_buffet.server import create_app
from tale_buffet.session import SessionError
from tale_buffet.story_summary import DEFAULT_SUMMARIZE_TEMPLATE, covered_by, split_path, summarize_range, summary_meta
from tale_buffet.summarize_prompt import parse_summarize, split_notes
from tale_buffet.tale import Tale

from test_chronicle_session import gen, make, started
from test_session import chunk

PLAIN = PromptSettings(labels={"summary": "## SUMMARY"})
SUM_REPLY = ("## Summary\nTessa opened the deli and met Marco.\n\n## Plot Essentials\nNone.\n\n## World Info changes\n"
             "### Card: Marco (new)\nKeys: Marco, baker\nMarco bakes the bread.\n\n"
             "### Card: Tessa (changed)\nKeys: Tessa\nTessa owns the deli and trusts Marco.")
NUDGE = "[Continue the story from where it stopped.]"


def tale_with(*turns, summary=""):
    t = Tale(title="Deli", context=Context(instructions="Narrate.", summary=summary))
    for role, text in turns:
        t.tree.append(role, text, origin="input" if role == "user" else "generation")
    return t


def summarize_at(tale, last_index, text="S", first_index=0):
    path = tale.tree.path()
    path[last_index].meta.summary = summary_meta(text, path[first_index].id, [], "t")
    return path


def system(r):
    return r.messages[0]["content"]


def story_roles(r):
    return [(m["role"], m["content"]) for m in r.messages[1:]]


TURNS = [("user", "U1"), ("assistant", "A1"), ("user", "U2"), ("assistant", "A2"), ("user", "U3"), ("assistant", "A3")]


# --------------------------------------------------------------------------- #
# Files: `memory` is read as `summary`
# --------------------------------------------------------------------------- #


def test_memory_is_read_as_the_summary_and_written_as_summary():
    old = Tale(title="x").to_dict()
    old["context"] = {k: v for k, v in old["context"].items() if k != "summary"} | {"memory": "Earlier."}
    t = Tale.from_dict(old)
    assert t.context.summary == "Earlier."
    ctx = t.to_dict()["context"]
    assert ctx["summary"] == "Earlier." and "memory" not in ctx
    assert normalize_reference({"memory": False})["summary"] is False
    assert "memory" not in Chat.from_dict({**Chat().to_dict(), "reference": {"memory": False}}).to_dict()["reference"]


def test_chronicle_memory_in_contexts_and_deltas_is_renamed_on_load():
    c = new_chronicle("C")
    c.current.context.summary = "Opening."
    d = c.to_dict()
    raw = d["scenes"][c.root_scene]
    raw["context"]["memory"] = raw["context"].pop("summary")
    back = Chronicle.from_dict(d)
    assert back.current.context.summary == "Opening." and "memory" in raw["context"]  # the caller's data unchanged
    assert "memory" not in json.dumps(back.to_dict()["scenes"][c.root_scene]["context"])


def test_a_summary_on_a_turn_survives_save_and_load():
    t = tale_with(*TURNS)
    summarize_at(t, 1, "They met.")
    back = Tale.from_dict(json.loads(json.dumps(t.to_dict())))
    node = back.tree.path()[1]
    assert node.meta.summary == {"text": "They met.", "first": t.tree.path()[0].id, "wi_edits": [], "created": "t",
                                 "layer": True}
    assert "summary" not in back.tree.path()[0].meta.to_dict()


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def test_story_summary_is_the_opening_plus_path_summaries_and_summarized_turns_stay():
    t = tale_with(*TURNS, summary="Opening.")
    path = summarize_at(t, 1, "First part.")
    path[3].meta.summary = summary_meta("Second part.", path[2].id, [], "t")
    r = build_prompt(t, path, settings=PLAIN)
    assert system(r) == "Narrate.\n\n## SUMMARY\nOpening.\n\nFirst part.\n\nSecond part."
    assert [c for _, c in story_roles(r)] == ["U1", "A1", "U2", "A2", "U3", "A3", NUDGE]  # still sent: there is room
    assert r.spans_for("summary") and r.spans_for(f"summary:{path[1].id}") and r.spans_for(f"summary:{path[3].id}")


@pytest.mark.parametrize("overflow", ["running_window", TRIM_MIDDLE])
def test_summarized_turns_are_dropped_first_under_both_strategies(overflow):
    t = tale_with(*[(r, c * 40) for r, c in TURNS])
    path = summarize_at(t, 1, "Short.")
    settings = PromptSettings(labels={}, overflow=overflow, keep_head_turns=2)
    full = build_prompt(t, path, settings=settings)
    turn = estimate_tokens("U" * 40)
    r = build_prompt(t, path, settings=settings,
                     budget=Budget(context_size=full.token_estimate - turn, max_output=0, safety_margin=0))
    assert r.dropped_turns == [f"turn:{path[0].id}"]  # the summarized U1, never U2 (trim_middle's head)
    r = build_prompt(t, path, settings=settings,
                     budget=Budget(context_size=full.token_estimate - 3 * turn, max_output=0, safety_margin=0))
    assert r.dropped_turns[:2] == [f"turn:{path[0].id}", f"turn:{path[1].id}"]  # both summarized ones before the rest


def test_a_sibling_branch_or_undo_past_the_boundary_has_no_summary():
    t = tale_with(*TURNS)
    path = summarize_at(t, 3, "Up to A2.")
    t.tree.move_cursor(path[2].id)
    t.tree.append("assistant", "A2 again", origin="retry")
    r = build_prompt(t, t.tree.path(), settings=PLAIN)
    assert "Up to A2." not in system(r) and story_roles(r)[0] == ("user", "U1")
    assert "Up to A2." not in system(build_prompt(t, path[:3], settings=PLAIN))


def test_resume_of_the_summary_turn_works_with_the_summary():
    t = tale_with(*TURNS[:4])
    path = summarize_at(t, 3, "All of it.")
    r = build_prompt(t, path, settings=PLAIN, continue_last=True)
    assert "All of it." in system(r) and story_roles(r)[-1] == ("assistant", "A2")


def test_the_summarize_request_leaves_out_earlier_summarized_turns():
    t = tale_with(*TURNS)
    path = summarize_at(t, 1, "First part.")
    r = build_prompt(t, path[:4], settings=PLAIN, summarized_turns="omit")
    assert "First part." in system(r) and [c for _, c in story_roles(r)][:2] == ["U2", "A2"]


def test_the_chat_reference_has_the_story_summary_with_path_summaries():
    t = tale_with(*TURNS, summary="Opening.")
    summarize_at(t, 1, "They met.")
    r = build_chat_prompt(Chat(), [], t)
    text = "".join(m["content"] for m in r.messages)
    assert "Opening.\n\nThey met." in text
    assert r.spans_for(f"reference:summary:{t.tree.path()[1].id}")


def test_summarize_range_takes_half_never_the_latest_user_turn_or_the_cursor():
    t = tale_with(("user", "a" * 35), ("assistant", "b" * 35), ("user", "c" * 35), ("assistant", "d" * 35),
                  ("user", "e" * 35), ("assistant", "f" * 35))
    path = t.tree.path()
    info = summarize_range(path, estimate_tokens)
    assert info["available"] and info["first"] == path[0].id and info["last"] == path[2].id  # 30 of 60 tokens
    assert [r["allowed"] for r in info["turns"]] == [False, True, True, True, False, False]
    assert summarize_range(path, estimate_tokens, end_id=path[3].id)["last"] == path[3].id  # the picker moves it
    assert not summarize_range(path, estimate_tokens, end_id=path[4].id)["available"]  # the latest user turn
    assert not summarize_range(path[:2], estimate_tokens)["available"]  # too few
    path[2].meta.summary = summary_meta("x", path[0].id, [], "t")
    info = summarize_range(path, estimate_tokens)  # only the turns not summarized yet: A2 U3 A3
    assert not info["available"] and [r["id"] for r in info["turns"]] == [n.id for n in path[3:]]


# --------------------------------------------------------------------------- #
# The reply: summary first, Plot Essentials, cards, loose notes
# --------------------------------------------------------------------------- #


def test_the_template_puts_the_summary_first_and_cards_only_for_lasting_changes():
    t = DEFAULT_SUMMARIZE_TEMPLATE
    assert t.index("## Summary") < t.index("## Plot Essentials") < t.index("## World Info changes")
    assert "Write \"None.\" in most cases" in t and "lasting change" in t and "go in the Summary, not in cards" in t


def test_parse_summarize_sections_plot_essentials_and_notes():
    cards = [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="old")]
    r = parse_summarize("## Summary\nThey met.\n## Plot Essentials\nTessa now runs two shops.\n"
                        "## World Info changes\n- Marco: bakes the bread\n- The deli closes at nine.\n\n"
                        "### Card: Tessa (changed)\nKeys: Tessa\nTwo shops.", cards)
    assert r["summary"] == "They met." and r["plot_essentials"] == "Tessa now runs two shops."
    assert [(e.kind, e.card_id) for e in r["wi_edits"]] == [("changed", "w1")]
    assert [(n["title"], n["content"]) for n in r["notes"]] == [("Marco", "bakes the bread"),
                                                              ("The deli closes at", "The deli closes at nine.")]
    none = parse_summarize("## Summary\nS.\n## Plot Essentials\nNone.\n## World Info changes\nNone.", cards)
    assert none["plot_essentials"] is None and none["wi_edits"] == [] and none["notes"] == []
    assert parse_summarize("Just text.", cards)["summary"] == "Just text."
    assert split_notes("A paragraph.\n\nAnother one.") == [
        {"text": "A paragraph.", "title": "A paragraph.", "content": "A paragraph."},
        {"text": "Another one.", "title": "Another one.", "content": "Another one."}]


# --------------------------------------------------------------------------- #
# The session: banner, request, Accept, edit, remove
# --------------------------------------------------------------------------- #


def played(tmp_path, n=4, context=None):
    s, fake = make(tmp_path)
    if context:
        s.configure(context_size=context, max_tokens=256)
    for i in range(n):
        gen(s, "send", f"Turn {i}: " + "words " * 30)
    return s, fake


def test_the_banner_offers_a_summary_when_room_is_short_and_dismiss_holds_until_the_next(tmp_path):
    s, fake = played(tmp_path)
    assert s.preview()["summarize"]["offer"] is False  # plenty of room
    s.configure(context_size=1400, max_tokens=256)
    m = s.preview()["summarize"]
    assert m["near"] and m["offer"] and m["room"] < 1500
    s.dismiss_summarize()
    assert s.preview()["summarize"]["offer"] is False
    s.configure(context_size=520)  # turns start being dropped: shown again
    assert s.preview()["dropped"] and s.preview()["summarize"]["offer"] is True


def test_summarized_turns_count_as_room_and_dropping_them_is_no_alarm(tmp_path):
    s, fake = played(tmp_path)
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "Short.")
    s.configure(context_size=1400, max_tokens=256)
    m = s.preview()
    sm = m["summarize"]
    assert sm["room"] > m["budget"] - m["tokens"]  # the summarized turns can go
    s.configure(context_size=560)
    m = s.preview()
    assert m["dropped"] and m["summarize"]["summarized_dropped"] == m["dropped"] and not m["summarize"]["dropping"]


def test_the_request_has_the_system_the_covered_turns_the_cards_and_the_template(tmp_path):
    s, fake = played(tmp_path)
    s.tale.context.summary = "Opening."
    s.tale.context.world_info = [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="Tessa runs the deli.")]
    s.tale.context.authors_note = AuthorsNote(text="STEER")
    info = s.summarize_info()
    path = s.tale.tree.path()
    fake.scripts.append([chunk(SUM_REPLY, finish="stop")])
    done = gen(s, "summarize")[-1]
    body = fake.requests[-1]
    msgs = body["messages"]
    covered = [n.content for n in path[:[n.id for n in path].index(info["last"]) + 1]]
    assert "Opening." in msgs[0]["content"]
    assert [m["content"] for m in msgs[1:-1]] == covered and "STEER" not in json.dumps(msgs)
    assert msgs[-1]["content"].startswith("## WORLD INFO (current cards)\n### Card: Tessa")
    assert "Summarize the turns above for the story summary" in msgs[-1]["content"]
    rec = s.last_record
    assert rec["max_tokens_reason"] == "remaining_context" and body["max_tokens"] > s.max_tokens
    assert rec["action"] == "summarize"
    out = done["summarize"]
    assert out["summary"] == "Tessa opened the deli and met Marco." and out["first"] == path[0].id
    assert out["plot_essentials"] == {"proposed": None, "current": ""}
    kinds = {e["title"]: e["kind"] for e in out["wi_edits"]}
    assert kinds == {"Marco": "new", "Tessa": "changed"}
    assert next(e for e in out["wi_edits"] if e["title"] == "Tessa")["current"]["content"] == "Tessa runs the deli."
    assert all(n.meta.summary is None for n in s.tale.tree.path())  # nothing stored before Accept


def test_a_second_summary_request_sends_only_the_unsummarized_turns(tmp_path):
    s, fake = played(tmp_path, n=6)
    first = s.summarize_info()
    s.accept_summary(first["first"], first["last"], "First.")
    gen(s, "summarize")
    sent = json.dumps(fake.requests[-1]["messages"])
    assert "First." in sent and "Turn 0:" not in sent


def test_accept_stores_on_the_last_turn_with_the_checked_edits_and_plot_essentials(tmp_path):
    s, fake = played(tmp_path)
    s.tale.context.world_info = [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="old")]
    fake.scripts.append([chunk(SUM_REPLY, finish="stop")])
    out = gen(s, "summarize")[-1]["summarize"]
    marco = next(e for e in out["wi_edits"] if e["title"] == "Marco")
    s.accept_summary(out["first"], out["last"], "They met.", [marco], plot_essentials="Two shops now.",
                     guard=s.view()["tale"]["guard"])
    node = s.tale.tree.nodes[out["last"]]
    assert node.meta.summary["text"] == "They met." and node.meta.summary["first"] == out["first"]
    assert [e["title"] for e in node.meta.summary["wi_edits"]] == ["Marco"] and node.meta.summary["layer"] is True
    # The summary layer (2026-11-30): the global fields stay; the values in effect at the cursor have the changes.
    assert [e.title for e in s.tale.context.world_info] == ["Tessa"] and s.tale.context.plot_essentials == ""
    shown = s.context_dict()
    titles = {e["title"]: e["content"] for e in shown["world_info"]}
    assert titles == {"Tessa": "old", "Marco": "Marco bakes the bread."}  # Tessa's edit was unchecked
    assert shown["plot_essentials"] == "Two shops now."
    v = s.view()
    assert v["summaries"]["ranges"][0]["node"] == out["last"] and v["meter"]["summarize"]["summaries"] == 1
    gen(s, "send", "Next.")
    sent = json.dumps(fake.requests[-1]["messages"])
    assert "They met." in sent and "Turn 0:" in sent  # the summarized turns are still sent while there is room
    saved = json.loads((tmp_path / "tales" / "Untitled.json").read_text(encoding="utf-8"))
    assert saved["tree"]["nodes"][out["last"]]["meta"]["summary"]["text"] == "They met."


def test_accept_records_what_each_change_replaced(tmp_path):
    """For the later per-path layer (docs/plans/2026-11-27-summary-context-layer.md)."""
    s, fake = played(tmp_path)
    s.tale.context.plot_essentials = "One shop."
    s.tale.context.world_info = [WorldInfoEntry(id="w1", title="Tessa", keys=["Tessa"], content="old"),
                                 WorldInfoEntry(id="w2", title="Van", keys=["van"], content="A van.")]
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "S.", [
        {"kind": "changed", "title": "Tessa", "keys": ["Tessa"], "content": "new", "card_id": "w1"},
        {"kind": "remove", "title": "Van", "keys": [], "content": "", "card_id": "w2"},
        {"kind": "new", "title": "Marco", "keys": ["Marco"], "content": "Bakes."}], plot_essentials="Two shops.")
    meta = s.tale.tree.nodes[info["last"]].meta.summary
    changed, removed, new = meta["wi_edits"]
    assert changed["before"] == {"title": "Tessa", "keys": ["Tessa"], "content": "old", "enabled": True}
    assert removed["before"]["enabled"] is True and removed["card_id"] == "w2"
    marco = next(e for e in s.context_dict()["world_info"] if e["title"] == "Marco")
    assert new["before"] is None and new["card_id"] == marco["id"]
    assert meta["plot_essentials"] == {"before": "One shop.", "after": "Two shops."}
    back = Tale.from_dict(json.loads(json.dumps(s.tale.to_dict())))
    assert back.tree.nodes[info["last"]].meta.summary == meta
    # No change to Plot Essentials: nothing recorded.
    second = s.summarize_info()
    if second["available"]:
        s.accept_summary(second["first"], second["last"], "S2.", plot_essentials="Two shops.")
        assert "plot_essentials" not in s.tale.tree.nodes[second["last"]].meta.summary


def test_accept_refuses_a_changed_story_and_an_empty_summary(tmp_path):
    s, fake = played(tmp_path)
    info = s.summarize_info()
    with pytest.raises(SessionError, match="empty"):
        s.accept_summary(info["first"], info["last"], "  ")
    for _ in range(6):
        s.undo()
    with pytest.raises(SessionError, match="story changed"):
        s.accept_summary(info["first"], info["last"], "x")


def test_edit_and_remove_in_place_when_nothing_depends_on_it(tmp_path):
    s, fake = played(tmp_path, n=4)
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "First.")
    s.edit_summary(info["last"], "First, edited.")
    gen(s, "send", "Go.")
    assert "First, edited." in fake.requests[-1]["messages"][0]["content"]
    assert s.view()["summaries"]["ranges"][0]["branches"] is False
    assert s.remove_summary(info["last"]) is None  # in place
    assert s.view()["summaries"]["ranges"] == [] and s.tale.tree.branches == []
    with pytest.raises(SessionError, match="no summary"):
        s.edit_summary(info["last"], "x")


def test_remove_makes_a_branch_when_a_later_summary_builds_on_it(tmp_path):
    s, fake = played(tmp_path, n=6)
    first = s.summarize_info()
    s.accept_summary(first["first"], first["last"], "First.")
    second = s.summarize_info()
    s.accept_summary(second["first"], second["last"], "Second.")
    before = [n.id for n in s.tale.tree.path()]
    assert s.view()["summaries"]["ranges"][0]["branches"] is True
    name = s.remove_summary(first["last"])
    tree = s.tale.tree
    assert name.startswith("Without summary T1–T") and [b["name"] for b in tree.branches] == ["Main", name]
    path = tree.path()
    assert len(path) == len(before) and path[0].id == before[0]
    copied = path[before.index(first["last"]):]
    assert all(n.id not in before for n in copied)  # copies
    assert [r["text"] for r in s.view()["summaries"]["ranges"]] == ["Second."]  # the later one is kept
    later = next(n for n in copied if n.meta.summary)
    assert later.meta.summary["first"] in {n.id for n in copied}  # remapped to the copy
    main = next(b for b in tree.branches if b["name"] == "Main")
    s.switch_branch(main["id"])
    assert [r["text"] for r in s.view()["summaries"]["ranges"]] == ["First.", "Second."]  # the original as it was


def test_remove_makes_a_branch_when_another_branch_goes_through_it(tmp_path):
    s, fake = played(tmp_path, n=4)
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "First.")
    s.new_branch("Early", s.tale.tree.path()[-2].id)  # "Main" keeps the whole path
    assert s.remove_summary(info["last"]).startswith("Without summary")
    s.switch_branch(next(b["id"] for b in s.tale.tree.branches if b["name"] == "Early"))
    assert [r["text"] for r in s.view()["summaries"]["ranges"]] == ["First."]


def test_summarize_needs_a_story_and_enough_turns(tmp_path):
    s, fake = make(tmp_path)
    with pytest.raises(SessionError, match="at least 2 turns"):
        gen(s, "summarize")
    s.set_view("chat")
    with pytest.raises(SessionError, match="works on a story"):
        s.summarize_info()


def test_http_summarize_routes(tmp_path):
    s, fake = played(tmp_path)
    c = TestClient(create_app(s))
    info = c.post("/api/summarize/range", json={}).json()
    assert info["available"]
    v = c.post("/api/summarize/accept", json={"first": info["first"], "last": info["last"], "summary": "S.",
                                              "plot_essentials": "PE.", "guard": s.view()["tale"]["guard"]}).json()
    assert v["summaries"]["ranges"][0]["text"] == "S." and s.context_dict()["plot_essentials"] == "PE."
    assert c.post("/api/summary/edit", json={"node": info["last"], "text": "T."}).json()["summaries"]["ranges"][0]["text"] == "T."
    assert c.post("/api/summary/remove", json={"node": info["last"]}).json()["branch"] is None
    assert c.post("/api/summarize/dismiss").status_code == 200


# --------------------------------------------------------------------------- #
# Chronicles
# --------------------------------------------------------------------------- #


def play_scene(tmp_path, n=4):
    s, fake = started(tmp_path)
    s.set_scene_tab("play")
    for i in range(n):
        gen(s, "send", f"Scene turn {i}.")
    return s, fake


def test_chronicle_scene_summary_world_info_and_plot_essentials_go_to_the_open_scene(tmp_path):
    s, fake = play_scene(tmp_path)
    fake.scripts.append([chunk(SUM_REPLY, finish="stop")])
    out = gen(s, "summarize")[-1]["summarize"]
    s.accept_summary(out["first"], out["last"], "They met.", out["wi_edits"][:1], plot_essentials="PE now.",
                     guard=s.view()["chronicle"]["guard"])
    shown = s.view()["chronicle"]["scene"]["context"]  # in effect at the cursor; the scene's own fields stay
    assert [e["title"] for e in shown["world_info"]] == ["Marco"] and shown["plot_essentials"] == "PE now."
    assert s.scene.context.world_info == [] and s.scene.context.plot_essentials == ""
    gen(s, "send", "On.")
    assert "They met." in fake.requests[-1]["messages"][0]["content"]


def test_end_scene_sends_the_summaries_and_the_next_scene_gets_only_the_ending_summary(tmp_path):
    s, fake = play_scene(tmp_path)
    s.scene.context.summary = "Opening."
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "Part one.")
    first = s.scene
    fake.scripts.append([chunk("## Summary\nThe whole scene.\n## World Info changes\nNone.", finish="stop")])
    gen(s, "end_scene")
    sent = fake.requests[-1]["messages"]
    assert "Part one." in sent[0]["content"] and "Scene turn 0." in json.dumps(sent)  # room: the turns too
    s.accept_end_scene(first.id, first.tree.cursor, "The whole scene.", "")
    assert s.scene.context.summary == "Opening.\n\n[Scene 1]\nThe whole scene."  # not "Part one."
    s.set_scene_tab("play")
    gen(s, "send", "Next scene.")
    assert "Scene turn 3." in json.dumps(fake.requests[-1]["messages"])  # continuity turns are raw


def test_the_plan_reference_shows_the_story_summary_at_the_cursor(tmp_path):
    s, fake = play_scene(tmp_path)
    info = s.summarize_info()
    s.accept_summary(info["first"], info["last"], "Part one.")
    s.set_scene_tab("plan")
    gen(s, "send", "What next?")
    ref = fake.requests[-1]["messages"][1]["content"]
    assert "## STORY SUMMARY\nPart one." in ref


# --------------------------------------------------------------------------- #
# Scripts, imports, export
# --------------------------------------------------------------------------- #


def test_the_script_view_has_the_summary_and_the_turns_still_sent():
    from tale_buffet.prompt import assemble_prompt
    from tale_buffet.script_context import script_view

    t = tale_with(*TURNS, summary="Opening.")
    path = summarize_at(t, 1, "They met.")
    view = script_view(assemble_prompt(t, path))
    assert "Opening.\n\nThey met." in view.text and "U1" in view.text and "U2" in view.text


def test_imports_put_lite_memory_into_the_summary():
    lite = import_save({"prompt": "Once.", "memory": "A fairy tale.", "actions": []}, "x.json")
    assert lite.tale.context.summary == "A fairy tale."


def test_export_shows_a_summary_block_and_the_summarized_turns_option():
    t = tale_with(*TURNS, summary="Opening.")
    path = summarize_at(t, 3, "They met twice.")
    path[3].meta.summary["wi_edits"] = [{"kind": "new", "title": "Marco", "keys": ["Marco"], "content": "Bakes."}]
    r = export_markdown(t, path)
    assert "## Story summary\nOpening." in r.text
    assert "**T1 · Player** · summarized" in r.text and "*Summary of T1–T4:* They met twice." in r.text
    assert "- Marco (new) · keys: Marco\n  Bakes." in r.text
    assert r.text.index("A2") < r.text.index("*Summary of T1–T4:*") < r.text.index("U3")
    short = export_markdown(t, path, ExportOptions(summarized=False))
    assert "U1" not in short.text and "*Summary of T1–T4:* They met twice." in short.text and "**T5 · Player**" in short.text
    assert covered_by(path) == {n.id: path[3].id for n in path[:4]}
    assert split_path(path)[1] == path[4:]
