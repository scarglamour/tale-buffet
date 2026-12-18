"""The Creator (SPEC §22, docs/plans/2026-12-03-creator.md): Creator chats,
the guide in their prompt and its budget, the start points, Propose changes'
parsing, review and Accept."""

import json

import pytest
from fastapi.testclient import TestClient

from tale_buffet.chat import CREATOR_REFERENCE, Attachment, Chat
from tale_buffet.chat_prompt import ChatPromptSettings, build_chat_prompt
from tale_buffet.chronicle import outline_at
from tale_buffet.chronicle_prompt import parse_wi_edits
from tale_buffet.creator import (
    DEFAULT_CREATOR_PROPOSE_TEMPLATE, DEFAULT_CREATOR_SYSTEM_TEMPLATE, apply_proposal, parse_pov, parse_proposal,
)
from tale_buffet.guide import guide_text, load_guide
from tale_buffet.model import Context, WorldInfoEntry
from tale_buffet.prompt import Budget
from tale_buffet.server import create_app
from tale_buffet.session import SessionError
from tale_buffet.tale import Tale
from tale_buffet.tree import TurnTree

from test_chronicle_chats import chronicle_session
from test_chronicle_session import make
from test_session import chunk, collect, run

PROPOSAL = """Here is the setup.

## AI Instructions
Narrate in the past tense.

## Plot Essentials
Bethany has come home to Bridgeburn.

## Author's Note
None.

## Story summary
None.

## Point of view
Third person
Protagonist: Bethany Harper

## Outline
- Bethany arrives at the diner.
- Clem keeps her at arm's length.

## World Info changes
Also consider a card for the lake.

### Card: Bethany Harper
Keys: Bethany, Beth
Pinned: yes
Bethany "Beth" Harper, 34, is a paramedic.

### Card: Clementine Harper
Pinned: no
Keys: Clem, Clementine
Clem runs the diner.

Remove: Old card
"""


def cards():
    return [WorldInfoEntry(id="old", title="Old card", keys=["old"], content="Stale."),
            WorldInfoEntry(id="clem", title="Clementine Harper", keys=["Clem"], content="Clem.", always_on=True)]


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def test_parse_every_section_none_pov_pinned_remove_and_notes():
    p = parse_proposal(PROPOSAL, cards(), chronicle=True)
    assert p["fields"] == {"instructions": "Narrate in the past tense.",
                           "plot_essentials": "Bethany has come home to Bridgeburn.",
                           "authors_note": None, "summary": None}
    assert p["pov"] == {"mode": "third", "name": "Bethany Harper"}
    assert [b["text"] for b in p["outline"]] == ["Bethany arrives at the diner.", "Clem keeps her at arm's length."]
    kinds = [(e.kind, e.title, e.always_on, e.card_id) for e in p["wi_edits"]]
    assert kinds == [("new", "Bethany Harper", True, None), ("changed", "Clementine Harper", False, "clem"),
                     ("remove", "Old card", None, "old")]
    assert p["wi_edits"][1].keys == ["Clem", "Clementine"] and p["wi_edits"][1].content == "Clem runs the diner."
    assert [n["text"] for n in p["notes"]] == ["Also consider a card for the lake."]


def test_outline_of_a_tale_is_a_note_and_a_reply_without_headings_is_one_note():
    p = parse_proposal(PROPOSAL, cards(), chronicle=False)
    assert p["outline"] is None and p["notes"][0]["title"] == "Outline"
    q = parse_proposal("Sounds good!", cards())
    assert q["fields"] == dict.fromkeys(("instructions", "plot_essentials", "authors_note", "summary"))
    assert q["wi_edits"] == [] and q["notes"][0]["text"] == "Sounds good!"


def test_parse_pov_lines():
    assert parse_pov("Adventure. Protagonist: Mara") == {"mode": "adventure", "name": "Mara"}
    assert parse_pov("**Second person**\n**Protagonist:** *Beth*") == {"mode": "second", "name": "Beth"}
    assert parse_pov("From the fields") == {"mode": "fields", "name": ""}
    assert parse_pov("None.") is None and parse_pov("") is None
    assert parse_pov("Protagonist: Mara") == {"mode": None, "name": "Mara"}


def test_pinned_and_remove_in_end_scene_cards_too():
    edits, rest = parse_wi_edits("### Card: Tessa (new)\nPinned: yes\nKeys: tessa\nOwns the deli.\n- Remove: Nobody",
                                 cards())
    assert edits[0].always_on is True and edits[0].keys == ["tessa"] and edits[0].content.startswith("Owns the deli.")
    edits, rest = parse_wi_edits("Remove: old card\n\nNone.", cards())
    assert [(e.kind, e.card_id) for e in edits] == [("remove", "old")] and rest == ""


def test_apply_links_the_protagonist_to_a_card_added_in_the_same_accept():
    ctx = Context(world_info=cards()).to_dict()
    p = parse_proposal(PROPOSAL, cards())
    out = apply_proposal(ctx, {"fields": {"plot_essentials": "New PE."}, "pov": p["pov"],
                               "wi_edits": [e.to_dict() for e in p["wi_edits"]]}, id_factory=lambda: "new1",
                         now=lambda: "t")
    beth = next(c for c in out["world_info"] if c["title"] == "Bethany Harper")
    assert beth["always_on"] is True and beth["id"] == "new1"
    assert next(c for c in out["world_info"] if c["id"] == "clem")["always_on"] is False
    assert next(c for c in out["world_info"] if c["id"] == "old")["enabled"] is False
    assert out["pov"] == {"mode": "third", "protagonist": {"name": "Bethany Harper", "card_id": "new1"}}
    assert out["plot_essentials"] == "New PE." and Context.from_dict(out).plot_essentials == "New PE."


# --------------------------------------------------------------------------- #
# The prompt
# --------------------------------------------------------------------------- #


def creator_chat(tale_name="Still"):
    return Chat(system_prompt=DEFAULT_CREATOR_SYSTEM_TEMPLATE, attached=Attachment("tale", tale_name),
                reference=dict(CREATOR_REFERENCE), role="creator", tree=TurnTree(clock=lambda: "t"))


def setup_tale():
    t = Tale(title="Still")
    t.context.instructions = "INSTR"
    t.context.plot_essentials = "PE"
    t.context.summary = "OPENING"
    t.context.authors_note.text = "AN"
    t.context.world_info = [WorldInfoEntry(title="Beth", keys=["Beth"], content="Beth card.")]
    t.tree.append("user", "STORY TURN", origin="input")
    return t


def test_the_guide_is_in_the_system_message_and_survives_the_budget():
    guide = guide_text(load_guide(), "full")
    ch = creator_chat()
    for i in range(30):
        ch.tree.append("user" if i % 2 == 0 else "assistant", f"turn {i} " + "word " * 80,
                       origin="input" if i % 2 == 0 else "generation")
    settings = ChatPromptSettings(creator_guide=guide)
    full = build_chat_prompt(ch, ch.tree.path(), setup_tale(), settings=settings)
    sys = full.messages[0]["content"]
    assert sys.startswith("You help the user set up") and "## FIELD GUIDE\n" in sys and "## Checklist" in sys
    for text in ("INSTR", "PE", "OPENING", "Beth card."):
        assert text in sys
    assert "STORY TURN" not in sys  # the transcript is off for the Creator
    assert full.spans_for("creator_guide") and full.spans_for("system_prompt")  # named sources (Inspector)
    small = build_chat_prompt(ch, ch.tree.path(), setup_tale(), settings=settings,
                              budget=Budget(full.token_estimate - 300, 0))
    assert small.messages[0]["content"] == sys  # the guide and the reference fields are never dropped
    assert small.dropped_turns and small.dropped_turns[0] == f"turn:{ch.tree.path()[0].id}"  # oldest first


def test_the_examples_switch_and_a_plain_chat_has_no_guide():
    g = load_guide()
    ch = creator_chat()
    ch.tree.append("user", "hi", origin="input")
    with_ex = build_chat_prompt(ch, ch.tree.path(), setup_tale(), settings=ChatPromptSettings(creator_guide=guide_text(g, "full")))
    without = build_chat_prompt(ch, ch.tree.path(), setup_tale(), settings=ChatPromptSettings(creator_guide=guide_text(g, "full_no_examples")))
    assert "Funeral's at ten" in with_ex.messages[0]["content"]
    assert "Funeral's at ten" not in without.messages[0]["content"] and "## AI Instructions" in without.messages[0]["content"]
    plain = Chat(attached=Attachment("tale", "Still"), tree=TurnTree(clock=lambda: "t"))
    plain.tree.append("user", "hi", origin="input")
    assert "FIELD GUIDE" not in build_chat_prompt(plain, plain.tree.path(), setup_tale(),
                                                  settings=ChatPromptSettings(creator_guide="G")).messages[0]["content"]


def test_only_the_opening_story_summary_is_sent():
    from tale_buffet.story_summary import summary_meta  # noqa: F401 - the layer's own tests cover the rest
    t = setup_tale()
    t.tree.append("assistant", "reply", origin="generation")
    node = t.tree.cursor_node
    node.meta.summary = {"text": "LATER SUMMARY", "first": t.tree.path()[0].id, "wi_edits": [], "created": "t",
                         "layer": True}
    ch = creator_chat()
    ch.tree.append("user", "hi", origin="input")
    sys = build_chat_prompt(ch, ch.tree.path(), t, settings=ChatPromptSettings(creator_guide="G")).messages[0]["content"]
    assert "OPENING" in sys and "LATER SUMMARY" not in sys


def test_chat_file_role_round_trips_and_is_listed(tmp_path):
    ch = creator_chat()
    d = ch.to_dict()
    assert d["role"] == "creator" and Chat.from_dict(d).is_creator
    assert "role" not in Chat().to_dict()
    with pytest.raises(Exception, match="role"):
        Chat.from_dict({**d, "role": "wizard"})


# --------------------------------------------------------------------------- #
# Start points
# --------------------------------------------------------------------------- #


def test_new_tale_with_the_creator(tmp_path):
    s, fake = make(tmp_path)
    s.new_with_creator("tale", "Still Water")
    assert s.view_mode == "chat" and s.chat.is_creator
    assert s.chat.attached.to_dict() == {"kind": "tale", "name": "Still Water", "scene": None}
    assert (tmp_path / "tales" / "Still Water.json").exists() and s.tale_name == "Still Water"
    assert s.chat.reference["transcript"] is False and s.chat.reference["instructions"] is True
    assert s.chat.system_prompt == DEFAULT_CREATOR_SYSTEM_TEMPLATE
    v = s.view()["chat"]
    assert v["role"] == "creator" and v["creator"]["review_template"].startswith("Review the current setup")
    assert s.chat.title == "Creator: Still Water" and v["default_system_prompt"] == DEFAULT_CREATOR_SYSTEM_TEMPLATE
    run(collect(s.generate("send", "A lake town mystery.")))
    assert s.chat.title == "Creator: Still Water"  # not replaced by the first message
    sent = fake.requests[-1]["messages"][0]["content"]
    assert "## FIELD GUIDE" in sent and "## Checklist" in sent
    assert [c["role"] for c in s.list_chats()] == ["creator"]


def test_new_chronicle_with_the_creator_attaches_to_scene_one(tmp_path):
    s, fake = make(tmp_path)
    s.new_with_creator("chronicle", "")
    assert s.chat.attached.kind == "chronicle" and s.chat.attached.scene == s.chronicle.root_scene
    assert s.chronicle_name and (tmp_path / "chronicles" / f"{s.chronicle_name}.json").exists()
    assert s.view_mode == "chat" and s.chat.title == f"Creator: {s.chronicle.title}, {s.chronicle.current.title}"


def test_creator_from_the_context_tab_reopens_the_latest_one(tmp_path):
    s, fake = make(tmp_path)
    s.new_tale("Open tale")
    s.open_creator("tale")
    assert s.tale_name == "Open tale" and s.chat.is_creator and s.view_mode == "chat"
    run(collect(s.generate("send", "Hello")))  # saved with its first turn
    first = s.chat_id
    s.set_view("story")
    s.new_chat(attach=True)  # a plain chat about the same tale is not a Creator chat
    run(collect(s.generate("send", "Plain")))
    s.set_view("story")
    s.open_creator("tale")
    assert s.chat_id == first
    s.new_tale("Another")
    s.open_creator("tale")
    assert s.chat_id != first and s.chat.attached.name == "Another"


def test_creator_from_the_scene_tab_is_fixed_to_that_scene(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.open_creator("chronicle", first)
    assert s.chat.attached.to_dict() == {"kind": "chronicle", "name": "Deli nights", "scene": first}
    run(collect(s.generate("send", "Hi")))
    mine = s.chat_id
    s.open_creator("chronicle", second)
    assert s.chat_id != mine and s.chat.attached.scene == second
    s.open_creator("chronicle", first)
    assert s.chat_id == mine


# --------------------------------------------------------------------------- #
# Propose changes: request, review, Accept
# --------------------------------------------------------------------------- #


def creator_tale(tmp_path):
    s, fake = make(tmp_path)
    s.new_with_creator("tale", "Still Water")
    run(collect(s.generate("send", "Set it up.")))
    return s, fake


def propose(s, fake, reply=PROPOSAL):
    fake.scripts.append([chunk(reply, finish="stop")])
    return run(collect(s.generate("creator_propose")))[-1]


def test_propose_is_not_a_chat_turn_and_nothing_is_written_before_accept(tmp_path):
    s, fake = creator_tale(tmp_path)
    turns = [n.content for n in s.chat.tree.path()]
    done = propose(s, fake)
    msgs = fake.requests[-1]["messages"]
    assert msgs[-1]["role"] == "user" and DEFAULT_CREATOR_PROPOSE_TEMPLATE in msgs[-1]["content"]
    assert "## FIELD GUIDE" in msgs[0]["content"]
    assert [n.content for n in s.chat.tree.path()] == turns
    review = done["creator_propose"]
    assert review["kind"] == "tale" and [f["key"] for f in review["fields"]] == ["instructions", "plot_essentials"]
    assert review["pov"]["proposed"] == {"mode": "third", "name": "Bethany Harper"} and review["pov"]["link"] == "new card"
    assert review["outline"] is None  # a tale has none
    assert [e["kind"] for e in review["wi_edits"]] == ["new", "new"]  # no Old card / Clem in this tale
    assert s.tale.context.plot_essentials == "" and s.tale.context.world_info == []  # Cancel: nothing to do
    assert s.last_record["action"] == "creator_propose" and s.last_record["part"] == "creator_propose"
    assert s.last_record["max_tokens_reason"] == "remaining_context"


def test_accept_writes_only_the_checked_rows_and_links_the_protagonist(tmp_path):
    s, fake = creator_tale(tmp_path)
    review = propose(s, fake)["creator_propose"]
    beth = next(e for e in review["wi_edits"] if e["title"] == "Bethany Harper")
    s.set_view("story")  # Accept works from the chat's page; the tale is open anyway
    s.set_view("chat")
    r = s.accept_creator({"fields": {"plot_essentials": "Bethany has come home to Bridgeburn."},
                          "wi_edits": [beth], "pov": review["pov"]["proposed"], "outline": None},
                         guard=s.view()["chat"]["guard"])
    assert r == {"kind": "tale", "name": "Still Water", "scene": None}
    ctx = s.tale.context
    assert ctx.plot_essentials == "Bethany has come home to Bridgeburn." and ctx.instructions == ""
    assert [(c.title, c.always_on) for c in ctx.world_info] == [("Bethany Harper", True)]
    assert ctx.pov.mode == "third" and ctx.pov.card_id == ctx.world_info[0].id
    saved = json.loads((tmp_path / "tales" / "Still Water.json").read_text(encoding="utf-8"))
    assert saved["context"]["plot_essentials"].startswith("Bethany")
    with pytest.raises(SessionError, match="out of date"):
        s.accept_creator({"fields": {"instructions": "x"}}, guard="stale")
    assert s.tale.context.instructions == ""


def test_accept_on_a_scene_and_the_fixed_path_rule_for_the_outline(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.open_creator("chronicle", first)  # Scene 1's path has a next scene: fixed
    review = propose(s, fake)["creator_propose"]
    assert review["kind"] == "chronicle" and review["outline"]["fixed"] and "next scenes" in review["outline"]["fixed"]
    g = s.view()["chat"]["guard"]
    before = outline_at(s.chronicle.scenes[first])
    with pytest.raises(SessionError, match="next scenes") as e:
        s.accept_creator({"fields": {"plot_essentials": "PE ONE"}, "outline": review["outline"]["proposed"]}, guard=g)
    assert e.value.status == 409
    assert outline_at(s.chronicle.scenes[first]) == before and s.chronicle.scenes[first].context.plot_essentials == ""
    s.accept_creator({"fields": {"plot_essentials": "PE ONE", "instructions": "CHRONICLE RULES"}}, guard=g)
    assert s.chronicle.scenes[first].context.plot_essentials == "PE ONE"
    assert s.chronicle.instructions == "CHRONICLE RULES"
    # Scene 2 is not fixed: its outline row is applied
    s.open_creator("chronicle", second)
    review = propose(s, fake)["creator_propose"]
    assert review["outline"]["fixed"] is None
    s.accept_creator({"outline": review["outline"]["proposed"]}, guard=s.view()["chat"]["guard"])
    assert [b["text"] for b in outline_at(s.chronicle.scenes[second])][:1] == ["Bethany arrives at the diner."]
    saved = json.loads((tmp_path / "chronicles" / "Deli nights.json").read_text(encoding="utf-8"))
    assert saved["instructions"] == "CHRONICLE RULES"


def test_a_reply_without_proposals_changes_nothing(tmp_path):
    s, fake = creator_tale(tmp_path)
    done = propose(s, fake, "## AI Instructions\nNone.\n\n## Plot Essentials\nNone.")
    assert done["status"] == "empty" and "creator_propose" not in done


def test_propose_needs_a_creator_chat(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    with pytest.raises(SessionError, match="Creator chat"):
        run(collect(s.generate("creator_propose")))


def test_size_warning_for_small_contexts(tmp_path):
    s, fake = make(tmp_path)
    s.new_with_creator("tale", "Small")
    s.set_setting("creator_guide", "full")
    s.configure(context_size=8192)
    warning = s.view()["chat"]["creator"]["warning"]
    assert "The guide takes" in warning and "creator_guide to brief" in warning
    s.set_setting("creator_guide", "brief")
    assert s.view()["chat"]["creator"]["warning"] is None  # the brief fits
    s.configure(context_size=4096)
    assert s.view()["chat"]["creator"]["warning"].endswith("Raise the context size.")
    s.configure(context_size=65536)
    assert s.view()["chat"]["creator"]["warning"] is None


def test_http_routes(tmp_path):
    s, fake = make(tmp_path)
    client = TestClient(create_app(s))
    st = client.post("/api/creator/new", json={"kind": "tale", "title": "Via HTTP"}).json()
    assert st["view"] == "chat" and st["chat"]["role"] == "creator"
    g = st["chat"]["guard"]
    r = client.post("/api/creator/accept", json={"accepted": {"fields": {"plot_essentials": "PE"}}, "guard": g})
    assert r.status_code == 200 and r.json()["name"] == "Via HTTP"
    assert client.get("/api/guide").json()["help"]["plot_essentials"].startswith("The core")
    st = client.post("/api/creator/open", json={"kind": "tale"}).json()
    assert st["chat"]["role"] == "creator"


def test_the_default_creator_prompt_sends_the_brief(tmp_path):
    """docs/plans/2026-12-04-creator-brief.md: the default `creator_guide` is the brief, about 5,000 tokens smaller."""
    from tale_buffet.prompt import estimate_tokens
    s, fake = make(tmp_path)
    s.new_with_creator("tale", "Brief")
    run(collect(s.generate("send", "A lake town mystery.")))
    brief_sys = fake.requests[-1]["messages"][0]["content"]
    assert guide_text(s.guide, "brief") in brief_sys and "```" not in brief_sys
    assert "## Checklist" in brief_sys and "Habits from AI Dungeon" not in brief_sys
    s.set_setting("creator_guide", "full")
    run(collect(s.generate("send", "Go on.")))
    full_sys = fake.requests[-1]["messages"][0]["content"]
    assert "```" in full_sys
    saved = estimate_tokens(full_sys) - estimate_tokens(brief_sys)
    assert 4000 <= saved <= 6500, saved
    built = build_chat_prompt(s.chat, s.chat.tree.path(), s.chat_reference(),
                              settings=ChatPromptSettings(creator_guide=guide_text(s.guide, "brief")))
    (span,) = built.spans_for("creator_guide")
    assert 2000 <= estimate_tokens(built.text_of(span)) <= 3500  # the Inspector's creator_guide source


def test_the_review_template_names_the_habits():
    from tale_buffet.creator import DEFAULT_CREATOR_REVIEW_TEMPLATE as t
    assert t.startswith("Review the current setup against the field guide's rules and checklist.")
    for habit in ('a "You" card', "a heavy Author's Note", '"uncensored" identity framing', "keys with leading spaces"):
        assert habit in t
    assert t.endswith("Don't rewrite anything yet.")
