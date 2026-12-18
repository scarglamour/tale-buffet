"""Chats attached to a chronicle (docs/plans/2026-11-30-chronicle-chats.md,
SPEC §16): the attachment, the chronicle reference parts and their budget,
and the copies into the scene."""

import dataclasses
import itertools

import pytest

from tale_buffet.chat import Attachment, Chat
from tale_buffet.chat_prompt import ChronicleRef, build_chat_prompt
from tale_buffet.chronicle import end_scene, new_chronicle, set_outline
from tale_buffet.model import AuthorsNote, WorldInfoEntry
from tale_buffet.pov import Pov
from tale_buffet.prompt import Budget, BudgetError
from tale_buffet.session import SessionError
from tale_buffet.story_summary import context_at, summary_meta
from tale_buffet.tree import TurnTree

from test_chronicle_session import make
from test_session import collect, run

_counter = itertools.count()


def ids():
    return lambda: f"c{next(_counter)}"


def play(scene, *turns):
    for role, text in turns:
        scene.tree.append(role, text, origin="input" if role == "user" else "generation")
    return scene.tree.cursor_node


def saga():
    """Scene 1 (Player mode) played and ended; Scene 2 (Co-author) with a plan and turns."""
    c = new_chronicle("Saga", id_factory=ids())
    c.instructions = "NARRATE WELL"
    one = c.current
    one.mode = "player"
    leaf = play(one, ("user", "I knock."), ("assistant", "The door opens."))
    two = end_scene(c, one.id, leaf.id, "They met.", "", "Scene 2", id_factory=ids(), now=lambda: "t")
    two.mode = "coauthor"
    ctx = two.context
    ctx.plot_essentials = "PE TWO"
    ctx.world_info = [WorldInfoEntry(title="Tessa", keys=["tessa"], content="Tessa owns the deli.")]
    ctx.authors_note = AuthorsNote(text="Keep it tense.")
    ctx.pov = Pov(mode="third", name="Mara")
    set_outline(two, [{"text": "Arrive", "status": "done"}, {"text": "Argue", "status": "pending"}])
    two.planning.append("user", "Plan the argument?", origin="input")
    two.planning.append("assistant", "Make it about money.", origin="generation")
    play(two, ("user", "Mara walks in."), ("assistant", "Tessa frowns."))
    return c, one, two


def chat(*turns, **reference):
    c = Chat(system_prompt="SYS", attached=Attachment("chronicle", "Saga"),
             tree=TurnTree(id_factory=ids(), clock=lambda: "t"))
    c.reference.update(reference)
    for role, text in turns or (("user", "Q?"),):
        c.tree.append(role, text, origin="input" if role == "user" else "generation")
    return c


def ref(c, scene):
    return ChronicleRef(c, dataclasses.replace(scene, context=context_at(scene.context, scene.tree.path())))


def system(ch, r, **kw):
    return build_chat_prompt(ch, ch.tree.path(), r, **kw).messages[0]["content"]


# --------------------------------------------------------------------------- #
# Reference parts
# --------------------------------------------------------------------------- #


def test_default_parts_of_a_chronicle_scene():
    c, one, two = saga()
    sys = system(chat(), ref(c, two))
    assert '## REFERENCE: THE STORY "Saga", SCENE 2 "Scene 2"' in sys
    for text in ("PE TWO", "[Scene 1]\nThey met.", "Tessa owns the deli.", "### POINT OF VIEW\nThird person. Protagonist: Mara.",
                 "### OUTLINE (this scene's beats, with progress)\n1. Arrive [done]\n2. Argue [next]",
                 "Co-author: Mara walks in.", "Narrator: Tessa frowns."):
        assert text in sys, text
    # off by default: AI Instructions, the Author's Note, the planning conversation; scene scope
    for text in ("NARRATE WELL", "Keep it tense.", "Make it about money.", "I knock.", "### Scene"):
        assert text not in sys, text
    order = [sys.index(s) for s in ("PE TWO", "They met.", "Tessa owns", "POINT OF VIEW", "OUTLINE", "STORY SO FAR")]
    assert order == sorted(order)


def test_each_part_switches_on_and_off():
    c, one, two = saga()
    on = system(chat(instructions=True, authors_note=True, planning=True), ref(c, two))
    assert "### THE STORYTELLER'S INSTRUCTIONS\nNARRATE WELL" in on and "### AUTHOR'S NOTE\nKeep it tense." in on
    assert "### PLANNING CONVERSATION (this scene)\nYou: Plan the argument?\n\nAssistant: Make it about money." in on
    assert on.index("AUTHOR'S NOTE") < on.index("STORY SO FAR") < on.index("PLANNING CONVERSATION")
    off = system(chat(plot_essentials=False, summary=False, world_info=False, pov=False, outline=False,
                      transcript=False), ref(c, two))
    for text in ("PE TWO", "They met.", "Tessa owns", "POINT OF VIEW", "OUTLINE", "Mara walks in."):
        assert text not in off, text
    # From the fields: no POV line
    two.context.pov = Pov()
    assert "POINT OF VIEW" not in system(chat(), ref(c, two))


def test_chain_scope_has_every_scene_up_to_this_one_in_order():
    c, one, two = saga()
    play(one, ("user", "Later, in Scene 1 after the ending."))  # not on the path to the ending
    one.tree.cursor = list(c.scene(two.parent["scene"]).endings)[0]
    sys = system(chat(transcript_scope="chain"), ref(c, two))
    assert "### Scene 1: Scene 1\nPlayer: I knock.\n\nNarrator: The door opens." in sys
    assert "### Scene 2: Scene 2\nCo-author: Mara walks in." in sys
    assert sys.index("### Scene 1") < sys.index("### Scene 2")
    assert "after the ending" not in sys
    r = build_chat_prompt(chat(transcript_scope="chain"), [], ref(c, two))
    assert any(s.source == f"label:scene:{one.id}" for s in r.source_map)


def test_values_in_effect_at_the_scene_cursor():
    c, one, two = saga()
    path = two.tree.path()
    path[-1].meta.summary = summary_meta("Mara and Tessa argued.", path[0].id, [], "t",
                                         plot_essentials={"before": "PE TWO", "after": "PE AFTER THE SUMMARY"})
    sys = system(chat(), ref(c, two))
    assert "PE AFTER THE SUMMARY" in sys and "PE TWO" not in sys and "Mara and Tessa argued." in sys
    # at an earlier cursor the summary is not on the path
    two.tree.cursor = path[0].id
    sys = system(chat(), ref(c, two))
    assert "PE TWO" in sys and "PE AFTER" not in sys and "Tessa frowns." not in sys


def test_the_outline_follows_the_cursor():
    c, one, two = saga()
    set_outline(two, [{"text": "Arrive", "status": "done"}, {"text": "Argue", "status": "done"}])  # at the cursor
    assert "2. Argue [done]" in system(chat(), ref(c, two))
    two.tree.cursor = two.tree.path()[0].id
    assert "2. Argue [next]" in system(chat(), ref(c, two))


def test_drop_order_earlier_scenes_then_planning_then_this_scene_then_chat_turns():
    c, one, two = saga()
    ch = chat(("user", "Old question"), ("assistant", "Old answer"), ("user", "New question"),
              transcript_scope="chain", planning=True)
    full = build_chat_prompt(ch, ch.tree.path(), ref(c, two))
    assert full.dropped_turns == []
    low, high = 1, full.token_estimate  # the smallest budget that still fits the fixed parts
    while low < high:
        mid = (low + high) // 2
        try:
            build_chat_prompt(ch, ch.tree.path(), ref(c, two), budget=Budget(mid, 0, 0))
            high = mid
        except BudgetError:
            low = mid + 1
    r = build_chat_prompt(ch, ch.tree.path(), ref(c, two), budget=Budget(low, 0, 0))
    planning = [f"planning:{n.id}" for n in two.planning.path()]
    story = [f"transcript:{n.id}" for n in two.tree.path()]
    chat_turns = [f"turn:{n.id}" for n in ch.tree.path()[:2]]
    assert r.dropped_turns == [f"reference:transcript:{one.id}", *planning, *story, *chat_turns]
    sys = r.messages[0]["content"]
    assert "[… scene 1 omitted …]" in sys and "[… 2 earlier planning turns omitted …]" in sys
    assert "[… 2 earlier story turns omitted …]" in sys
    for text in ("PE TWO", "Tessa owns", "OUTLINE", "POINT OF VIEW"):  # never dropped
        assert text in sys
    # a little more room: only the earlier scene goes
    r = build_chat_prompt(ch, ch.tree.path(), ref(c, two), budget=Budget(full.token_estimate - 5, 0, 0))
    assert r.dropped_turns == [f"reference:transcript:{one.id}"]


def test_tale_chats_get_the_pov_line_too():
    from tale_buffet.model import Context
    from tale_buffet.tale import Tale
    tale = Tale(title="Deli", context=Context(plot_essentials="PE", pov=Pov(mode="adventure", name="Mara")))
    ch = Chat(system_prompt="SYS", attached="Deli")
    ch.tree.append("user", "Q?", origin="input")
    assert "### POINT OF VIEW\nAdventure. Protagonist: Mara." in system(ch, tale)
    ch.reference["pov"] = False
    assert "POINT OF VIEW" not in system(ch, tale)
    # chronicle-only parts change nothing for a tale
    ch.reference.update(outline=True, authors_note=True, planning=True, transcript_scope="chain")
    assert "OUTLINE" not in system(ch, tale)


def test_unreadable_chronicle_is_a_warning():
    r = build_chat_prompt(chat(), chat().tree.path(), None)
    assert any("the attached chronicle 'Saga' could not be read" in w for w in r.warnings)


# --------------------------------------------------------------------------- #
# Session: attaching, following, rename / delete, copies
# --------------------------------------------------------------------------- #


def chronicle_session(tmp_path):
    """A saved chronicle "Deli nights" with two scenes; Scene 1 ended, Scene 2 open."""
    s, fake = make(tmp_path)
    s.new_chronicle("Deli nights")
    s.set_scene_tab("play")
    run(collect(s.generate("send", "I open the deli.")))
    first = s.scene
    second = s.accept_end_scene(first.id, first.tree.cursor, "They met.", "", "Scene 2",
                                guard=s.view()["chronicle"]["guard"])
    return s, fake, first.id, second


def sent(fake):
    return fake.requests[-1]["messages"][0]["content"]


def test_following_the_open_scene_and_a_fixed_scene(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.chronicle.scenes[first].context.plot_essentials = "PE ONE"
    s.chronicle.scenes[second].context.plot_essentials = "PE TWO"
    s._chronicle_changed()
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": None})
    v = s.view()["chat"]
    assert v["attached"] == {"kind": "chronicle", "name": "Deli nights", "scene": None}
    assert v["scene"]["id"] == second and v["scene"]["follows"] and len(v["scene"]["scenes"]) == 2
    run(collect(s.generate("send", "Where are we?")))
    assert "PE TWO" in sent(fake) and 'SCENE 2 "Scene 2"' in sent(fake)
    s.open_scene(first)  # switching scenes in the Chronicles view changes what the chat reads
    run(collect(s.generate("send", "And now?")))
    assert "PE ONE" in sent(fake) and "PE TWO" not in sent(fake)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": second})
    s.open_scene(first)
    run(collect(s.generate("send", "Fixed?")))
    assert "PE TWO" in sent(fake)
    with pytest.raises(SessionError, match="no scene"):
        s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": "nope"})
    with pytest.raises(SessionError, match="no chronicle"):
        s.update_chat(attached={"kind": "chronicle", "name": "Nope", "scene": None})


def test_a_closed_chronicle_is_read_from_its_file_and_its_last_open_scene(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": None})
    s.new_chronicle("Other")
    assert s.chronicle_name != "Deli nights"
    s.set_view("chat")
    v = s.view()["chat"]
    assert v["attached_title"] == "Deli nights" and v["scene"]["id"] == second and not v["scene"]["open"]


def test_a_deleted_fixed_scene_falls_back_to_following(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": second})
    s.open_scene(first)
    s.delete_scene(second)
    v = s.view()["chat"]
    assert v["scene"]["id"] == first and v["scene"]["follows"] and "deleted" in v["scene"]["note"]


def test_rename_keeps_and_delete_detaches_the_chats(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": None})
    run(collect(s.generate("send", "Hi")))  # saved
    saved_id = s.chat_id
    s.new_chat(attach=False)
    s.update_chronicle(title="Deli days", guard=s.view()["chronicle"]["guard"])
    assert s.chronicle_name == "Deli days"
    assert s.chat_store.load(saved_id).attached == Attachment("chronicle", "Deli days", None)
    listed = {c["name"]: c for c in s.list_chats()}
    assert listed[saved_id]["attached"] == "Deli days" and listed[saved_id]["attached_kind"] == "chronicle"
    s.delete_chronicle("Deli days")
    assert s.chat_store.load(saved_id).attached is None


def test_copies_go_to_the_attached_scene(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": second})
    s.open_scene(first)  # the copies still go to the fixed scene
    g = s.view()["chat"]["guard"]
    scene = s.chronicle.scenes[second]
    scene.context.plot_essentials = "Old PE."
    s.chat_copy("plot_essentials", "New fact.", guard=g)
    s.chat_copy("authors_note", "Slow down.", guard=g)
    s.chat_copy("summary", "Also: rain.", guard=g)
    entry = s.chat_copy("world_info", "Marco bakes the bread every night.", guard=g)["entry"]
    s.chat_copy("outline", "1. Marco arrives\n2. The oven breaks", guard=g)
    ctx = scene.context
    assert ctx.plot_essentials == "Old PE.\n\nNew fact." and ctx.authors_note.text == "Slow down."
    assert ctx.summary.endswith("They met.\n\nAlso: rain.")
    card = next(e for e in ctx.world_info if e.id == entry["id"])
    assert card.enabled and card.keys == [] and card.title
    assert [b["text"] for b in ctx.outline] == ["Marco arrives", "The oven breaks"]
    assert all(b["status"] == "pending" for b in ctx.outline)
    assert s.chronicle.scenes[first].context.plot_essentials != "Old PE.\n\nNew fact."
    with pytest.raises(SessionError, match="out of date"):
        s.chat_copy("plot_essentials", "x", guard="stale")
    with pytest.raises(SessionError):
        s.chat_copy("instructions", "x", guard=g)


def test_outline_copy_on_a_fixed_path_is_refused_and_changes_nothing(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": first})  # its path has a next scene
    before = [dict(b) for b in s.chronicle.scenes[first].context.outline]
    with pytest.raises(SessionError, match="next scenes") as e:
        s.chat_copy("outline", "- A new beat", guard=s.view()["chat"]["guard"])
    assert e.value.status == 409
    from tale_buffet.chronicle import outline_at
    assert outline_at(s.chronicle.scenes[first]) == before


def test_copies_write_the_attached_chronicle_without_opening_it(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": "Deli nights", "scene": None})
    s.new_chronicle("Other")
    s.update_chronicle(title="Other")
    other = s.chronicle
    s.set_view("chat")
    r = s.chat_copy("plot_essentials", "Copied.", guard=s.view()["chat"]["guard"])
    assert r["scene"] == second and not r["open"]
    assert s.chronicle is other and s.chronicle_name == "Other" and s.view_mode == "chat"  # not switched (2026-12-13)
    saved = s.chronicle_store.load("Deli nights")
    assert saved.scenes[second].context.plot_essentials.endswith("Copied.")
    r = s.chat_to_scene_input(guard=s.view()["chat"]["guard"])
    assert r["scene"] == second and s.view_mode == "chronicle" and s.scene.id == second and s.scene.tab == "play"


def test_an_old_tale_chat_still_opens_and_reads_its_tale(tmp_path):
    import json
    s, fake = make(tmp_path)
    s.set_view("story")
    s.update_context({**s.context_dict(), "plot_essentials": "TALE PE"})
    s.tale.title = "Deli"
    s.save_tale("Deli")
    d = Chat(attached="Deli").to_dict()
    d.update(version=1, attached="Deli", reference={"plot_essentials": True, "summary": True, "world_info": True,
                                                    "transcript": True, "instructions": False})
    (tmp_path / "chats").mkdir(exist_ok=True)
    (tmp_path / "chats" / "chat-old.json").write_text(json.dumps(d), encoding="utf-8")
    s.open_chat("chat-old")
    assert s.view()["chat"]["attached"] == {"kind": "tale", "name": "Deli", "scene": None}
    s.configure(model="alpha-7b")
    run(collect(s.generate("send", "What do we know?")))
    assert "TALE PE" in sent(fake)


def test_http_routes(tmp_path):
    from fastapi.testclient import TestClient
    from tale_buffet.server import create_app

    s, fake, first, second = chronicle_session(tmp_path)
    c = TestClient(create_app(s), base_url="http://127.0.0.1")
    st = c.post("/api/chat/new", json={"attach": False}).json()
    st = c.post("/api/chat/update", json={"attached": {"kind": "chronicle", "name": "Deli nights", "scene": None},
                                         "guard": st["chat"]["guard"]}).json()
    assert st["chat"]["scene"]["id"] == second
    r = c.post("/api/chat/copy", json={"field": "plot_essentials", "text": "Via HTTP.", "guard": st["chat"]["guard"]})
    assert r.status_code == 200 and r.json()["scene"] == second
    assert s.chronicle.scenes[second].context.plot_essentials.endswith("Via HTTP.")
    r = c.post("/api/chat/copy", json={"field": "outline", "text": "- x", "guard": "stale"})
    assert r.status_code == 409
    run(collect(s.generate("send", "Hi")))
    listed = c.get("/api/chats").json()
    assert listed["chronicle"] == "Deli nights" and listed["chronicle_title"] == "Deli nights"
    assert any(x["attached_kind"] == "chronicle" for x in listed["chats"])
    st = c.post("/api/chat/to_scene", json={"guard": s.view()["chat"]["guard"]}).json()
    assert st["state"]["view"] == "chronicle" and st["state"]["chronicle"]["scene"]["tab"] == "play"
