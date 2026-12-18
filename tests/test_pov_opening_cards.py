"""docs/plans/2026-12-13-turn-chat-fixes.md parts 4 and 5 (SPEC §15): POV
conversion of the opening turn and the Story summary; second-person World
Info entries converted one request per card."""

import pytest

from tale_buffet.model import Context, WorldInfoEntry
from tale_buffet.pov import Pov, conflicts, second_person_cards
from tale_buffet.pov_convert import (
    DEFAULT_POV_CONVERT_TEMPLATE, build_pov_card_prompt, build_pov_convert_prompt, parse_pov_card, parse_pov_convert,
    template_lacks,
)
from tale_buffet.session import SessionError

from test_chronicle_session import gen, started
from test_pov import REPLY, imported
from test_session import chunk

OPENING_REPLY = REPLY + """
## Opening
The evening sun hangs low over the backyard where Tessa stands.

## Story summary
Sam is at a barbecue.
"""


# --------------------------------------------------------------------------- #
# 4. The opening turn and the Story summary
# --------------------------------------------------------------------------- #


def test_the_request_has_opening_and_summary_only_when_ticked():
    ctx = Context(plot_essentials="You are Sam.", summary="You came here.")
    plain = build_pov_convert_prompt(ctx, "Sam", mode="third").messages[1]["content"]
    assert "## OPENING" not in plain and "## STORY SUMMARY" not in plain and "Point of view:" not in plain
    both = build_pov_convert_prompt(ctx, "Sam", mode="third", opening="You wake.", summary="You came here.")
    user = both.messages[1]["content"]
    assert "## OPENING\nYou wake." in user and "## STORY SUMMARY\nYou came here." in user
    assert "## TARGET\nPoint of view: Third person\nProtagonist: Sam" in user


def test_parsing_returns_the_ticked_parts_and_names_the_missing_ones():
    r = parse_pov_convert(OPENING_REPLY, "Sam", ["opening", "summary"])
    assert r["opening"].startswith("The evening sun") and r["summary"] == "Sam is at a barbecue."
    assert r["missing"] == []
    r = parse_pov_convert(REPLY, "Sam", ["opening"])  # an old template: no Opening section
    assert r["opening"] is None and r["missing"] == ["opening"]
    r = parse_pov_convert(OPENING_REPLY, "Sam", [])  # not asked for: ignored
    assert r["opening"] is None and r["summary"] is None


def test_an_old_saved_template_lacks_the_new_sections():
    assert template_lacks(DEFAULT_POV_CONVERT_TEMPLATE) == []
    old = DEFAULT_POV_CONVERT_TEMPLATE.split("5. Opening")[0] + "Reply with four sections."
    assert template_lacks(old) == ["opening", "summary"]


def test_accept_edits_the_opening_in_place_and_writes_the_summary(tmp_path):
    s, fake = imported(tmp_path)
    info = s.pov_convert_info()
    assert info["opening"] and info["summary"] and info["template_lacks"] == []
    path = s.tale.tree.path()
    first, others = path[0], [(n.role, n.content) for n in path[1:]]
    fake.scripts.append([chunk(OPENING_REPLY, finish="stop")])
    done = gen(s, "pov_convert", pov={"mode": "third", "name": "Sam", "opening": True, "summary": True})[-1]
    req = fake.requests[-1]["messages"][1]["content"]
    assert f"## OPENING\n{first.content.strip()}" in req and "## STORY SUMMARY\n## AI ROLE" in req
    out = done["pov_convert"]
    assert out["target"]["requested"] == ["opening", "summary"]
    assert out["current"]["opening"] == first.content and out["proposed"]["opening"].startswith("The evening sun")
    role = first.role
    s.accept_pov_convert({"mode": "third", "name": "Sam", "card_id": None,
                          "fields": {"opening": out["proposed"]["opening"], "summary": out["proposed"]["summary"]}})
    assert first.content.startswith("The evening sun") and first.role == role and first.meta.edited
    assert s.tale.tree.path()[0] is first and len(first.children) == 1  # in place, no new version
    assert s.tale.context.summary == "Sam is at a barbecue."
    assert [(n.role, n.content) for n in s.tale.tree.path()[1:]] == others  # the other turns untouched


def test_a_reply_without_the_opening_leaves_the_turn(tmp_path):
    s, fake = imported(tmp_path)
    first = s.tale.tree.path()[0]
    before = first.content
    fake.scripts.append([chunk(REPLY, finish="stop")])
    done = gen(s, "pov_convert", pov={"mode": "third", "name": "Sam", "opening": True})[-1]
    out = done["pov_convert"]
    assert out["proposed"]["missing"] == ["opening"] and out["proposed"]["opening"] is None
    s.accept_pov_convert({"mode": "third", "name": "Sam", "fields": {"plot_essentials": "Sam cooks."}})
    assert first.content == before and not first.meta.edited


def test_unticked_parts_are_not_sent(tmp_path):
    s, fake = imported(tmp_path)
    fake.scripts.append([chunk(REPLY, finish="stop")])
    gen(s, "pov_convert", pov={"mode": "third", "name": "Sam"})
    req = fake.requests[-1]["messages"][1]["content"]
    assert "## OPENING" not in req and "## STORY SUMMARY" not in req


# --------------------------------------------------------------------------- #
# 5. Second-person World Info entries
# --------------------------------------------------------------------------- #


def cards():
    return [
        WorldInfoEntry(id="sam", title="Sam", keys=["sam"], content="You are Sam. Your hands are scarred."),
        WorldInfoEntry(id="deli", title="Deli", keys=["deli"], content="You love the deli; you go there with your friends."),
        WorldInfoEntry(id="tessa", title="Tessa", keys=["tessa"], content="Tessa owns the deli."),
        WorldInfoEntry(id="off", title="Off", keys=["off"], content="You are off.", enabled=False),
    ]


def test_the_card_list_matches_the_flags_and_leaves_out_the_protagonist():
    cs = cards()
    pov = Pov("third", "Sam", "sam")
    assert [c.id for c in second_person_cards(cs, pov)] == ["deli"]
    flagged = {c.field.split(":")[1] for c in conflicts(Context(world_info=cs), pov) if c.field.startswith("world_info:")
               and "addresses" in c.message}
    assert flagged == {"sam", "deli"}  # the same check; the protagonist's card is the main conversion's
    assert second_person_cards(cs, Pov("second", "Sam")) == [] and second_person_cards(cs, Pov("adventure", "Sam")) == []


def test_the_card_request_and_its_reply():
    card = cards()[1]
    r = build_pov_card_prompt(card, "first", "Sam")
    assert "about Sam" in r.messages[0]["content"]
    user = r.messages[1]["content"]
    assert "## WORLD INFO ENTRY\nTitle: Deli\nKeys: deli\nYou love the deli" in user
    assert "## TARGET\nPoint of view: First person\nProtagonist: Sam" in user
    assert parse_pov_card("## Entry\nSam loves the deli.") == "Sam loves the deli."
    assert parse_pov_card("Title: Deli\nKeys: deli\nSam loves it.") == "Sam loves it."
    assert parse_pov_card("None.") is None and parse_pov_card("  ") is None


def third_person_tale(tmp_path):
    s, fake = imported(tmp_path)
    ctx = s.context_dict()
    ctx["world_info"] += [c.to_dict() for c in cards()]
    s.update_context(ctx)
    s.set_pov_only({"mode": "third", "protagonist": {"name": "Sam", "card_id": "sam"}})
    return s, fake


def test_the_view_lists_the_cards_and_each_request_runs_alone(tmp_path):
    s, fake = third_person_tale(tmp_path)
    assert [c["id"] for c in s.view()["pov"]["second_person"]] == ["deli"]
    turns = len(s.tale.tree.path())
    fake.scripts.append([chunk("Sam loves the deli; Sam goes there daily.", finish="stop")])
    done = gen(s, "pov_convert_card", pov={"mode": "third", "name": "Sam", "card_id": "deli"})[-1]
    assert done["pov_card"] == {"card_id": "deli", "title": "Deli", "current": "You love the deli; you go there with your friends.",
                                "proposed": "Sam loves the deli; Sam goes there daily."}
    assert s.last_record["action"] == "pov_convert_card" and s.last_record["part"] == "pov_convert_card"
    assert "Title: Deli" in fake.requests[-1]["messages"][1]["content"]
    card = next(c for c in s.tale.context.world_info if c.id == "deli")
    assert card.content.startswith("You love")  # nothing until Accept
    assert len(s.tale.tree.path()) == turns  # no turn added


def test_a_failed_card_reports_and_the_next_one_still_runs(tmp_path):
    s, fake = third_person_tale(tmp_path)
    fake.scripts.append([chunk("", finish="stop")])
    done = gen(s, "pov_convert_card", pov={"mode": "third", "name": "Sam", "card_id": "deli"})[-1]
    assert "pov_card" not in done and done["status"] == "empty" and done["error"]
    fake.scripts.append([chunk("Sam is scarred.", finish="stop")])
    done = gen(s, "pov_convert_card", pov={"mode": "third", "name": "Sam", "card_id": "sam"})[-1]
    assert done["pov_card"]["proposed"] == "Sam is scarred."


def test_the_card_run_uses_the_pov_conversion_request_settings(tmp_path):
    s, fake = third_person_tale(tmp_path)
    s.user_settings.update({"request.pov_convert.thinking": "off"})
    fake.scripts.append([chunk("Sam loves the deli.", finish="stop")])
    gen(s, "pov_convert_card", pov={"mode": "third", "name": "Sam", "card_id": "deli"})
    assert s.last_record["settings_source"] == "request_default"


def test_accept_writes_only_the_ticked_entries_text(tmp_path):
    s, fake = third_person_tale(tmp_path)
    before = {c.id: c.to_dict() for c in s.tale.context.world_info}
    changed = s.accept_pov_cards([{"id": "deli", "content": "Sam loves the deli."}])
    assert changed == 1
    after = {c.id: c.to_dict() for c in s.tale.context.world_info}
    assert after["deli"]["content"] == "Sam loves the deli."
    for key in ("title", "keys", "type", "enabled", "always_on"):
        assert after["deli"].get(key) == before["deli"].get(key)
    assert after["sam"] == before["sam"] and after["tessa"] == before["tessa"]
    assert s.view()["pov"]["second_person"] == []
    with pytest.raises(SessionError, match="not in the World Info"):
        s.accept_pov_cards([{"id": "gone", "content": "x"}])


def test_accept_in_a_chronicle_scene_writes_the_open_scenes_card(tmp_path):
    s, fake = started(tmp_path)
    scene = s.scene
    scene.context.world_info = cards()
    scene.context.pov = Pov("first", "Sam", "sam")
    assert [c["id"] for c in s.view()["chronicle"]["scene"]["pov"]["second_person"]] == ["deli"]
    fake.scripts.append([chunk("Sam loves the deli.", finish="stop")])
    done = gen(s, "pov_convert_card", pov={"card_id": "deli"})[-1]  # mode and name from the scene
    assert done["pov_card"]["proposed"] == "Sam loves the deli."
    assert "Point of view: First person" in fake.requests[-1]["messages"][1]["content"]
    s.accept_pov_cards([{"id": "deli", "content": done["pov_card"]["proposed"]}],
                       guard=s.view()["chronicle"]["guard"])
    assert next(c for c in s.scene.context.world_info if c.id == "deli").content == "Sam loves the deli."
