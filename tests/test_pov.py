"""Point of view and protagonist (SPEC section 5.1, plan docs/plans/2026-11-30-pov-setting.md):
the setting, the POV line in the prompts, the conflict check, the neutral note,
and Convert point of view on import (section 15)."""

import dataclasses
import json

import pytest

from tale_buffet.chronicle import Chronicle, SceneContext, apply_context_delta, end_scene, from_tale, \
    make_context_delta, new_chronicle, take_scene_start
from tale_buffet.chronicle_prompt import build_end_scene_prompt, build_planning_prompt, build_scene_prompt
from tale_buffet.model import AuthorsNote, Context, ModelError, WorldInfoEntry
from tale_buffet.pov import (
    DEFAULT_LINES, DEFAULT_NEUTRAL_NOTE, Pov, check, conflicts, line_for, normalized, protagonist, you_card,
)
from tale_buffet.pov_convert import Accepted, apply_pov_convert, build_pov_convert_prompt, parse_card, \
    parse_pov_convert
from tale_buffet.prompt import assemble_prompt, build_prompt
from tale_buffet.script_context import apply_script_text, script_view
from tale_buffet.session import SessionError
from tale_buffet.summarize_prompt import build_summarize_prompt
from tale_buffet.tale import Tale

from test_chronicle import ids, play
from test_chronicle_session import gen, make, started
from test_importers import aid_export
from test_session import chunk

PRESET_TEXT = {"id": "t", "text_mode": {"bos": "<s>", "system_open": "[S]", "system_close": "[/S]",
                                         "user_open": "[U]", "user_close": "[/U]", "assistant_open": "[A]",
                                         "assistant_close": "[/A]", "generation_prefix_no_thinking": "[A]"}}
SAM = WorldInfoEntry(id="sam", title="Sam", keys=["Sam"], content="Sam is a cook.", always_on=True)
THIRD_LINE = DEFAULT_LINES["third"].replace("{name}", "Sam")


def tale(mode="third", an=True, name="", card_id="sam", turns=True):
    t = Tale(title="Grill", context=Context(
        instructions="Be vivid.", plot_essentials="A summer evening.",
        authors_note=AuthorsNote(text="Keep it cosy.", depth=1, enabled=an),
        world_info=[WorldInfoEntry.from_dict(SAM.to_dict())],
        pov=Pov(mode=mode, name=name, card_id=card_id),
    ))
    if turns:
        t.tree.append("user", "I light the grill.", origin="input")
        t.tree.append("assistant", "Smoke rises.", origin="generation")
        t.tree.append("user", "I wave to Tessa.", origin="input")
        t.tree.append("assistant", "Tessa waves back.", origin="generation")
    return t


def user_texts(result):
    return [m["content"] for m in result.messages if m["role"] == "user"]


# --------------------------------------------------------------------------- #
# 1. pov.py
# --------------------------------------------------------------------------- #


def test_the_setting_round_trips_and_is_omitted_while_default():
    assert "pov" not in Context().to_dict()
    assert Context.from_dict({}).pov == Pov()
    ctx = Context(pov=Pov("adventure", "Sam", "sam"))
    d = ctx.to_dict()
    assert d["pov"] == {"mode": "adventure", "protagonist": {"name": "Sam", "card_id": "sam"}}
    assert Context.from_dict(json.loads(json.dumps(d))).pov == Pov("adventure", "Sam", "sam")
    assert "pov" in Context(pov=Pov("fields", "Sam")).to_dict()  # a protagonist without a mode is kept
    with pytest.raises(ModelError, match="pov.mode"):
        Context.from_dict({"pov": {"mode": "fourth"}})
    with pytest.raises(ModelError, match="protagonist.name"):
        Context.from_dict({"pov": {"mode": "third", "protagonist": {"name": 3}}})
    with pytest.raises(ModelError, match="pov"):
        Context.from_dict({"pov": "third"})


def test_the_name_follows_the_card_and_falls_back_when_it_is_deleted():
    cards = [WorldInfoEntry(id="sam", title="Samantha  Reyes")]
    pov = Pov("third", "Sam", "sam")
    assert protagonist(pov, cards).name == "Samantha Reyes"
    assert normalized(pov, cards).name == "Samantha Reyes"
    gone = protagonist(pov, [])
    assert gone.name == "Sam" and gone.card_deleted
    assert protagonist(Pov("third", " Ann "), []).name == "Ann"


def test_modes_that_need_a_name():
    assert check(Pov("adventure"), []) and check(Pov("second"), []) and check(Pov("first"), [])
    assert check(Pov("third"), []) is None and check(Pov("fields"), []) is None
    assert check(Pov("first", card_id="sam"), [SAM]) is None


def test_line_for_each_mode():
    assert line_for(Pov("fields", "Sam"), "Sam") is None
    assert line_for(Pov("third"), "") == DEFAULT_LINES["third_unnamed"]
    assert line_for(Pov("third"), "Sam") == THIRD_LINE
    assert line_for(Pov("adventure"), "Sam").startswith("[Point of view: the player writes as Sam")
    assert line_for(Pov("first"), "") is None  # not saved by the UI; nothing to send
    assert line_for(Pov("second"), "Sam", {"second": "You are {name}."}) == "You are Sam."


def test_conflicts_pov_wording_you_and_you_cards():
    ctx = Context(
        instructions="Write in second person. Address the player as you.",
        plot_essentials="You are Sam, a cook.",
        authors_note=AuthorsNote(text="Third-person, past tense."),
        world_info=[WorldInfoEntry(id="y", title="You", keys=["you"], content="Your name is Sam."),
                    WorldInfoEntry(id="t", title="Tessa", keys=["Tessa"], content="She likes you, your jokes, yourself.")],
    )
    found = conflicts(ctx, Pov("third", "Sam"))
    fields = [c.field for c in found]
    assert fields.count("instructions") == 1  # one per field
    assert "authors_note" not in fields  # "third person" agrees with Third person
    assert "plot_essentials" in fields and "world_info:t" in fields and "world_info:y" in fields
    pe = next(c for c in found if c.field == "plot_essentials")
    assert pe.message == "Plot Essentials address “you”. Rewrite them about Sam (the fields are written in the third person)."
    # Adventure: "you" in the fields is no conflict, but the wording and the You card are.
    adv = [c.field for c in conflicts(ctx, Pov("adventure", "Sam"))]
    assert "plot_essentials" not in adv and "world_info:t" not in adv
    assert "instructions" in adv  # "Address the player as" is flagged in every mode
    assert "authors_note" in adv and "world_info:y" in adv
    ctx.instructions = "Write in second person."
    assert "instructions" not in [c.field for c in conflicts(ctx, Pov("adventure", "Sam"))]  # agrees
    assert conflicts(ctx, Pov("fields", "Sam")) == []
    clean = Context(instructions="Be vivid.", plot_essentials="Sam runs the grill.", world_info=[SAM])
    assert conflicts(clean, Pov("third", "Sam", "sam")) == []


def test_conflicts_take_a_scene_context_and_the_chronicles_instructions():
    ctx = SceneContext(plot_essentials="Sam cooks.")
    assert [c.field for c in conflicts(ctx, Pov("first", "Sam"), instructions="POV: first person.")] == ["instructions"]


def test_you_card_preselects_a_card_keyed_you():
    cards = [WorldInfoEntry(id="a", keys=["Tessa"]), WorldInfoEntry(id="b", keys=["Sam", " You "])]
    assert you_card(cards).id == "b"
    assert you_card(cards[:1]) is None


# --------------------------------------------------------------------------- #
# 2. Data: scenes, deltas, next scenes, snapshots, Convert to chronicle
# --------------------------------------------------------------------------- #


def test_scene_context_carries_pov_through_deltas_and_next_scenes():
    base = SceneContext(plot_essentials="x")
    new = base.copy()
    new.pov = Pov("third", "Sam")
    delta = make_context_delta(base, new)
    assert apply_context_delta(base, delta, "t").pov == Pov("third", "Sam")
    assert apply_context_delta(new, make_context_delta(new, base), "t").pov == Pov()
    c = new_chronicle("Grill", id_factory=ids())
    root = c.current
    root.context.pov = Pov("second", "Sam")
    play(root, ("user", "U1"), ("assistant", "A1"))
    nxt = end_scene(c, root.id, root.tree.cursor, "Done.", "")
    assert nxt.context.pov == Pov("second", "Sam")
    nxt.context.pov = Pov("first", "Tessa")  # multi-POV: the new scene switches
    back = Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))
    assert back.scene(root.id).context.pov == Pov("second", "Sam")
    assert back.scene(nxt.id).context.pov == Pov("first", "Tessa")


def test_the_scene_start_snapshot_includes_pov():
    c = new_chronicle("Grill", id_factory=ids())
    root = c.current
    root.context.pov = Pov("third", "Sam")
    assert take_scene_start(c, root, root.tree.root)
    root.context.pov = Pov("first", "Sam")
    assert root.start.context.pov == Pov("third", "Sam")
    back = Chronicle.from_dict(json.loads(json.dumps(c.to_dict())))
    assert back.scene(root.id).start.context.pov == Pov("third", "Sam")


def test_convert_to_chronicle_copies_pov():
    chron, _ = from_tale(tale("adventure", name="Sam"))
    assert chron.current.context.pov == Pov("adventure", "Sam", "sam")


def test_the_offer_round_trips_and_is_type_checked():
    t = tale(turns=False)
    t.import_pov_offer = True
    d = t.to_dict()
    assert d["import_pov_offer"] is True and Tale.from_dict(d).import_pov_offer
    assert "import_pov_offer" not in tale().to_dict()
    with pytest.raises(ModelError, match="import_pov_offer"):
        Tale.from_dict({**d, "import_pov_offer": "yes"})


# --------------------------------------------------------------------------- #
# 3. Prompts
# --------------------------------------------------------------------------- #


def test_the_line_is_right_before_the_authors_note():
    t = tale()
    r = build_prompt(t, t.tree.path())
    span = r.spans_for("pov")[0]
    assert r.text_of(span) == THIRD_LINE
    an = r.spans_for("authors_note")[0]
    assert span.message == an.message and span.end < an.start
    assert r.messages[an.message]["content"].index(THIRD_LINE) < r.messages[an.message]["content"].index("Keep it cosy")


def test_the_line_keeps_the_notes_position_when_the_note_is_off():
    on, off = tale(), tale(an=False)
    r_on, r_off = build_prompt(on, on.tree.path()), build_prompt(off, off.tree.path())
    assert not r_off.spans_for("authors_note")
    assert r_off.spans_for("pov")[0].message == r_on.spans_for("pov")[0].message
    # Before the continue nudge (the depth-1 anchor of an empty Send).
    msg = r_off.messages[r_off.spans_for("pov")[0].message]["content"]
    assert msg.index(THIRD_LINE) < msg.index("[Continue the story")


def test_no_line_for_fields():
    t = tale("fields", name="Sam")
    r = build_prompt(t, t.tree.path())
    assert not r.spans_for("pov") and "Point of view" not in json.dumps(r.messages)


def test_the_line_in_text_mode():
    t = tale()
    r = build_prompt(t, t.tree.path(), PRESET_TEXT, "text")
    assert THIRD_LINE in r.prompt and r.text_of(r.spans_for("pov")[0]) == THIRD_LINE


def test_the_line_follows_the_mode_line_in_scenes():
    c = new_chronicle("Grill", id_factory=ids())
    root = c.current
    root.mode = "player"
    root.context.pov = Pov("second", "Sam")
    root.context.authors_note = AuthorsNote(text="Cosy.")
    play(root, ("user", "U1"), ("assistant", "A1"))
    r = build_scene_prompt(c, root, root.tree.path())
    mode, pov, an = r.spans_for("mode")[0], r.spans_for("pov")[0], r.spans_for("authors_note")[0]
    assert mode.message == pov.message == an.message and mode.end < pov.start < an.start
    # A next scene with another protagonist: its prompt names them; the previous one's does not change.
    nxt = end_scene(c, root.id, root.tree.cursor, "Done.", "")
    nxt.context.pov = Pov("third", "Tessa")
    play(nxt, ("user", "U2"))
    assert "following Tessa" in json.dumps(build_scene_prompt(c, nxt, nxt.tree.path()).messages)
    assert "following Tessa" not in json.dumps(build_scene_prompt(c, root, root.tree.path()).messages)


def test_the_plan_reference_has_the_point_of_view():
    c = new_chronicle("Grill", id_factory=ids())
    root = c.current
    root.context.authors_note = AuthorsNote(text="Cosy.")
    root.context.pov = Pov("third", "Sam")
    r = build_planning_prompt(c, root, [])
    text = json.dumps(r.messages)
    assert "## POINT OF VIEW\\nThird person. Protagonist: Sam." in text
    assert text.index("## AUTHOR'S NOTE") < text.index("## POINT OF VIEW")
    root.context.pov = Pov("fields", "Sam")
    assert "POINT OF VIEW" not in json.dumps(build_planning_prompt(c, root, []).messages)


@pytest.mark.parametrize("an", [True, False])
def test_the_scripts_context_text_has_no_line_and_it_is_put_back(an):
    t = tale(an=an)
    a = assemble_prompt(t, t.tree.path(), None, "chat", None)
    view = script_view(a)
    assert "Point of view" not in view.text
    # The script moves the Author's Note out (or leaves the text as is): the line comes back once.
    text = view.text.replace("[Author's note: Keep it cosy.]\n\n", "")
    new, _ = apply_script_text(a, view, text)
    from tale_buffet.prompt import finish_prompt
    r = finish_prompt(new)
    assert len(r.spans_for("pov")) == 1
    assert json.dumps(r.messages).count("Point of view") == 1


def test_the_neutral_note_only_with_a_protagonist():
    note = DEFAULT_NEUTRAL_NOTE.replace("{name}", "Sam")
    t = tale()
    r = build_summarize_prompt(t, t.tree.path())
    assert r.messages[-1]["content"].endswith(note)
    assert not r.spans_for("pov")  # Summarize has no POV line
    t2 = tale("third", name="", card_id=None)
    r2 = build_summarize_prompt(t2, t2.tree.path())
    assert "protagonist is" not in r2.messages[-1]["content"] and not r2.spans_for("pov_neutral_note")
    # End scene.
    c = new_chronicle("Grill", id_factory=ids())
    root = c.current
    root.context.world_info = [WorldInfoEntry.from_dict(SAM.to_dict())]
    root.context.pov = Pov("fields", "", "sam")  # a protagonist without a mode: the note still goes
    play(root, ("user", "U1"), ("assistant", "A1"))
    r3 = build_end_scene_prompt(c, root, root.tree.cursor)
    assert r3.messages[-1]["content"].endswith(note) and r3.spans_for("pov_neutral_note")


# --------------------------------------------------------------------------- #
# Session: saving, the view, the offer
# --------------------------------------------------------------------------- #


def test_saving_pov_with_the_context_and_its_checks(tmp_path):
    s, _ = make(tmp_path)
    s.new_tale("Grill")
    data = s.context_dict()
    data["world_info"] = [SAM.to_dict()]
    data["pov"] = {"mode": "first", "protagonist": {"name": "", "card_id": None}}
    with pytest.raises(SessionError, match="needs the protagonist"):
        s.update_context(data)
    data["pov"] = {"mode": "first", "protagonist": {"name": "x", "card_id": "sam"}}
    s.update_context(data)
    assert s.tale.context.pov == Pov("first", "Sam", "sam")  # the name follows the card
    # A save without `pov` keeps it; renaming the card renames the protagonist.
    data = s.context_dict()
    del data["pov"]
    data["world_info"][0]["title"] = "Samuel"
    s.update_context(data)
    assert s.tale.context.pov.name == "Samuel"
    v = s.view()["pov"]
    assert v["mode"] == "first" and v["name"] == "Samuel" and v["pin"] is None and v["conflicts"] == []
    # Unpinned: the Pin hint. Deleted: the note.
    data = s.context_dict()
    data["world_info"][0]["always_on"] = False
    s.update_context(data)
    assert s.view()["pov"]["pin"] == {"card_id": "sam", "name": "Samuel"}
    data["world_info"] = []
    s.update_context(data)
    v = s.view()["pov"]
    assert v["name"] == "Samuel" and v["card_note"] == "The protagonist's card was deleted"


def test_a_scenes_pov_is_saved_with_the_scene_context(tmp_path):
    s, _ = started(tmp_path)
    ctx = s.scene.context.to_dict()
    ctx["pov"] = {"mode": "third", "protagonist": {"name": "Sam", "card_id": None}}
    s.update_scene(s.scene.id, context=ctx)
    assert s.scene.context.pov == Pov("third", "Sam")
    assert s.view()["chronicle"]["scene"]["pov"]["chronicle"] is True


def imported(tmp_path, **extra):
    s, fake = make(tmp_path)
    s.import_tale(aid_export(**extra), "grill.json")
    return s, fake


def test_ai_dungeon_and_lite_imports_set_the_offer_and_a_new_turn_clears_it(tmp_path):
    s, fake = imported(tmp_path)
    assert s.tale.import_pov_offer and s.view()["pov_offer"]
    info = s.pov_convert_info()
    assert info["available"] and info["preselect"]["name"] == "Tessa" and info["has_turns"]
    gen(s, "send", "I eat the corn.")
    assert not s.tale.import_pov_offer
    with pytest.raises(SessionError, match="only after"):
        gen(s, "pov_convert", pov={"mode": "third", "name": "Sam"})


def test_set_without_converting(tmp_path):
    s, _ = imported(tmp_path)
    s.set_pov_only({"mode": "third", "protagonist": {"name": "Sam", "card_id": None}})
    assert s.tale.context.pov == Pov("third", "Sam") and not s.tale.import_pov_offer


# --------------------------------------------------------------------------- #
# 5. Conversion
# --------------------------------------------------------------------------- #

REPLY = """## AI Instructions
Be vivid.

## Plot Essentials
Sam spends a summer evening at the grill.

## Author's Note
None.

## Protagonist card
Title: Sam
Keys: Sam, Sammy
Sam is a cook who loves the grill.
"""


def test_parse_four_sections_a_missing_one_and_a_card_block():
    r = parse_pov_convert(REPLY, "Sam")
    assert r["instructions"] == "Be vivid." and r["plot_essentials"].startswith("Sam spends")
    assert r["authors_note"] is None
    assert r["card"] == {"title": "Sam", "keys": ["Sam", "Sammy"], "content": "Sam is a cook who loves the grill."}
    r = parse_pov_convert("## Plot Essentials\nSam cooks.", "Sam")
    assert r["instructions"] is None and r["card"] is None and r["plot_essentials"] == "Sam cooks."
    assert parse_pov_convert("no headings at all") is None
    assert parse_card("**Keys:** Sam\nAn entry.", "Sam") == {"title": "Sam", "keys": ["Sam"], "content": "An entry."}
    assert parse_card("None.", "Sam") is None


def test_the_request_has_the_template_and_the_protected_fields():
    ctx = Context(instructions="Second person.", plot_essentials="You are Sam.",
                  authors_note=AuthorsNote(text="Cosy."), world_info=[SAM])
    r = build_pov_convert_prompt(ctx, "Sam", SAM)
    assert r.messages[0]["role"] == "system" and "write them in the third person about Sam" in r.messages[0]["content"]
    user = r.messages[1]["content"]
    for label in ("## AI INSTRUCTIONS\nSecond person.", "## PLOT ESSENTIALS\nYou are Sam.", "## AUTHOR'S NOTE\nCosy.",
                  "## PROTAGONIST CARD\nTitle: Sam\nKeys: Sam\nSam is a cook.", "## TARGET\nProtagonist: Sam"):
        assert label in user
    assert "PROTAGONIST CARD" not in build_pov_convert_prompt(ctx, "Sam", None).messages[1]["content"]


def test_accept_writes_exactly_the_checked_fields_and_the_card_pinned():
    you = WorldInfoEntry(id="y", title="You", keys=["you"], content="You cook.", always_on=False)
    ctx = Context(instructions="Second person.", plot_essentials="You are Sam.", authors_note=AuthorsNote(text="Cosy."),
                  world_info=[you])
    acc = Accepted.from_dict({"mode": "third", "name": "Sam", "card_id": "y",
                              "fields": {"plot_essentials": "Sam cooks."},
                              "card": {"title": "Sam", "keys": ["Sam"], "content": "Sam cooks well."}})
    out = apply_pov_convert(ctx, acc)
    assert out.instructions == "Second person." and out.authors_note.text == "Cosy."  # unchecked: unchanged
    assert out.plot_essentials == "Sam cooks."
    (card,) = out.world_info
    assert (card.id, card.title, card.keys, card.content, card.always_on) == ("y", "Sam", ["Sam"], "Sam cooks well.", True)
    assert out.pov == Pov("third", "Sam", "y")
    assert ctx.plot_essentials == "You are Sam."  # a copy
    # No card picked: a new card.
    out = apply_pov_convert(Context(), Accepted.from_dict({"mode": "adventure", "name": "Sam", "card": {
        "title": "", "keys": [], "content": "Sam."}}), new_id=lambda: "new")
    assert out.world_info[0].id == "new" and out.world_info[0].title == "Sam" and out.world_info[0].always_on
    assert out.pov == Pov("adventure", "Sam", "new")
    with pytest.raises(ModelError, match="needs the protagonist"):
        apply_pov_convert(Context(), Accepted.from_dict({"mode": "first", "name": ""}))


def test_convert_request_review_and_accept_through_the_session(tmp_path):
    s, fake = imported(tmp_path)
    tessa = next(c for c in s.tale.context.world_info if c.title == "Tessa")
    fake.scripts.append([chunk(REPLY.replace("Title: Sam", "Title: Tessa"), finish="stop")])
    done = gen(s, "pov_convert", pov={"mode": "third", "name": "", "card_id": tessa.id})[-1]
    req = fake.requests[-1]
    assert "about Tessa" in req["messages"][0]["content"] and "## TARGET\nProtagonist: Tessa" in req["messages"][1]["content"]
    assert s.last_record["action"] == "pov_convert" and s.last_record["part"] == "pov_convert"
    out = done["pov_convert"]
    assert out["target"] == {"mode": "third", "name": "Tessa", "card_id": tessa.id, "requested": []}
    assert out["proposed"]["card"]["title"] == "Tessa" and out["current"]["card"]["title"] == "Tessa"
    turns = [n.content for n in s.tale.tree.path()]
    assert s.tale.import_pov_offer and s.tale.context.pov == Pov()  # nothing until Accept
    s.accept_pov_convert({"mode": "third", "name": "Tessa", "card_id": tessa.id,
                          "fields": {"plot_essentials": out["proposed"]["plot_essentials"]},
                          "card": out["proposed"]["card"]})
    assert s.tale.context.plot_essentials == "Sam spends a summer evening at the grill."
    card = next(c for c in s.tale.context.world_info if c.id == tessa.id)
    assert card.always_on and card.keys == ["Sam", "Sammy"]
    assert s.tale.context.pov == Pov("third", "Tessa", tessa.id)
    assert not s.tale.import_pov_offer
    assert [n.content for n in s.tale.tree.path()] == turns  # story turns never rewritten
    saved = json.loads((tmp_path / "tales" / f"{s.tale_name}.json").read_text(encoding="utf-8"))
    assert saved["context"]["pov"]["mode"] == "third" and "import_pov_offer" not in saved


def test_convert_needs_a_name_and_the_template_can_be_saved(tmp_path):
    s, _ = imported(tmp_path)
    with pytest.raises(SessionError, match="needs the protagonist"):
        gen(s, "pov_convert", pov={"mode": "third", "name": ""})
    s.set_pov_convert_template("Convert about {name}.", save_default=True)
    assert s.pov_convert_info()["saved_default"] == "Convert about {name}."
    s.set_pov_convert_template(None, save_default=True)
    assert s.pov_convert_info()["template"] == s.pov_convert_info()["default_template"]


def test_the_http_routes(tmp_path):
    from fastapi.testclient import TestClient
    from tale_buffet.server import create_app

    s, fake = make(tmp_path)
    c = TestClient(create_app(s))
    st = c.post("/api/tale/import", json={"filename": "x.json", "data": aid_export()}).json()["state"]
    assert st["pov_offer"] and st["pov"]["mode"] == "fields" and st["pov"]["modes"]["third"] == "Third person"
    info = c.get("/api/pov/convert").json()
    assert info["preselect"]["name"] == "Tessa"
    assert c.post("/api/pov/convert/template", json={"template": "About {name}.", "save_default": True}).json()[
        "saved_default"] == "About {name}."
    bad = c.post("/api/pov/set", json={"pov": {"mode": "first", "protagonist": {"name": ""}}})
    assert bad.status_code == 400 and "needs the protagonist" in bad.json()["error"]
    r = c.post("/api/pov/set", json={"pov": {"mode": "adventure", "protagonist": {"name": "Sam"}},
                                     "guard": st["tale"]["guard"]}).json()
    assert r["state"]["pov"]["mode"] == "adventure" and r["context"]["pov"]["protagonist"]["name"] == "Sam"
    assert not r["state"]["pov_offer"]
    # The conflict list names the imported "you" card.
    assert any("“Tessa” has the key “you”" in x["message"] for x in r["state"]["pov"]["conflicts"])
