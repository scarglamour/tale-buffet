"""docs/plans/2026-12-13-turn-chat-fixes.md: Delete removes one version, chat
system prompts by attachment, chat → story copy targets (SPEC §4.2, §16)."""

import pytest
from fastapi.testclient import TestClient

from tale_buffet.chat import DEFAULT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT_ATTACHED, Chat
from tale_buffet.chat_prompt import build_chat_prompt
from tale_buffet.server import create_app
from tale_buffet.session import SessionError

from test_chronicle_chats import chronicle_session
from test_chronicle_session import make
from test_session import collect, run


def gen(s, text="Hi"):
    run(collect(s.generate("send", text)))


def saved_tale(s, title, pe=""):
    """A saved tale `title` with one exchange; it stays open."""
    s.set_view("story")
    s.new_tale(title)
    s.tale.context.plot_essentials = pe
    s.save_tale(title)
    gen(s, "> Go.")
    return title


# --------------------------------------------------------------------------- #
# Delete: one version
# --------------------------------------------------------------------------- #


def test_delete_in_a_chat_removes_one_version(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    gen(s, "Ideas?")
    run(collect(s.generate("retry", "")))
    tree = s.chat.tree
    user = tree.path()[0]
    assert len(user.children) == 2
    shown = tree.cursor
    s.delete(shown)
    assert len(user.children) == 1 and tree.cursor == user.children[0]
    rows = s.view()["turns"]
    assert rows[-1]["sibling_count"] == 1


def test_turn_rows_count_what_delete_removes(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    gen(s, "One")
    gen(s, "Two")
    rows = s.view()["turns"]
    assert [r["removed_after"] for r in rows] == [3, 2, 1, 0]
    s.undo()
    s.undo()  # the cursor on the first reply: its later turns are not shown but go with it
    rows = s.view()["turns"]
    assert [r["removed_after"] for r in rows] == [3, 2]


def test_chronicle_refuses_deleting_a_version_that_leads_to_an_ending(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.open_scene(first)
    s.set_scene_tab("play")
    scene = s.chronicle.scenes[first]
    reply = scene.tree.path()[-1]
    with pytest.raises(SessionError, match="scene ends"):
        s.delete(scene.tree.path()[0].id)
    with pytest.raises(SessionError, match="scene ends"):
        s.delete(reply.id)
    assert reply.id in scene.tree


# --------------------------------------------------------------------------- #
# Chat system prompts by attachment
# --------------------------------------------------------------------------- #


def test_a_new_unattached_chat_has_no_story_wording(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    assert s.chat.system_prompt == DEFAULT_SYSTEM_PROMPT
    for word in ("story", "reference", "narrat"):
        assert word not in DEFAULT_SYSTEM_PROMPT.lower()
    assert s.view()["chat"]["prompt_note"] is None


def test_a_chat_started_attached_takes_the_attached_default(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli")
    s.new_chat()
    assert s.chat.attached is not None and s.chat.system_prompt == DEFAULT_SYSTEM_PROMPT_ATTACHED
    assert s.view()["chat"]["default_system_prompt"] == DEFAULT_SYSTEM_PROMPT_ATTACHED


def test_attaching_and_detaching_swap_an_untouched_default(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli")
    s.new_chat(attach=False)
    s.update_chat(attached="Deli")
    assert s.chat.system_prompt == DEFAULT_SYSTEM_PROMPT_ATTACHED
    s.update_chat(detach=True)
    assert s.chat.system_prompt == DEFAULT_SYSTEM_PROMPT
    assert s.view()["chat"]["prompt_note"] is None


def test_the_settings_defaults_count_as_untouched(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli")
    s.user_settings.update({"new_chat_system_prompt": "PLAIN", "chat_system_prompt_attached": "WITH STORY"})
    s.new_chat(attach=False)
    assert s.chat.system_prompt == "PLAIN"
    s.update_chat(attached="Deli")
    assert s.chat.system_prompt == "WITH STORY"
    s.update_chat(detach=True)
    assert s.chat.system_prompt == "PLAIN"


def test_an_edited_prompt_is_kept_and_flagged(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli")
    s.new_chat(attach=False)
    s.update_chat(system_prompt="Be a pirate.")
    s.update_chat(attached="Deli")
    assert s.chat.system_prompt == "Be a pirate."
    assert s.view()["chat"]["prompt_note"] == "This prompt was written for an unattached chat."
    s.update_chat(system_prompt=s.view()["chat"]["default_system_prompt"])  # Use the default
    assert s.chat.system_prompt == DEFAULT_SYSTEM_PROMPT_ATTACHED and s.view()["chat"]["prompt_note"] is None


def test_an_old_unattached_chat_with_the_story_wording_is_flagged(tmp_path):
    s, fake = make(tmp_path)
    s.new_chat(attach=False)
    s.update_chat(system_prompt=DEFAULT_SYSTEM_PROMPT_ATTACHED)
    assert s.view()["chat"]["prompt_note"] == "This prompt was written for an attached chat."


def test_an_unattached_chat_prompt_has_no_reference_section():
    chat = Chat()
    chat.tree.append("user", "Give me 12 descriptions of the protagonists.", origin="input")
    msgs = build_chat_prompt(chat, chat.tree.path(), None).messages
    assert msgs[0] == {"role": "system", "content": DEFAULT_SYSTEM_PROMPT}
    assert "###" not in msgs[0]["content"]


# --------------------------------------------------------------------------- #
# Chat → story copy targets
# --------------------------------------------------------------------------- #


def test_an_unattached_copy_without_a_target_is_refused(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli", pe="Old PE.")
    s.new_chat(attach=False)
    c = TestClient(create_app(s), base_url="http://127.0.0.1")
    r = c.post("/api/chat/copy", json={"field": "plot_essentials", "text": "x", "guard": s.view()["chat"]["guard"]})
    assert r.status_code == 400
    assert s.tale.context.plot_essentials == "Old PE."


def test_an_attached_copy_goes_to_the_attached_tale_even_when_another_is_open(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli", pe="Old PE.")
    s.new_chat()  # attached to Deli
    s.set_view("story")
    s.new_tale("Other")
    s.save_tale("Other")
    s.set_view("chat")
    r = s.chat_copy("plot_essentials", "New fact.", guard=s.view()["chat"]["guard"])
    assert r["kind"] == "tale" and r["name"] == "Deli" and not r["open"]
    assert s.store.load("Deli").context.plot_essentials == "Old PE.\n\nNew fact."
    assert s.tale_name == "Other" and s.tale.context.plot_essentials == ""


def test_a_picked_tale_that_is_not_open_is_written_in_its_file(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli", pe="Old PE.")
    s.set_view("story")
    s.new_tale("Other")
    s.save_tale("Other")
    s.new_chat(attach=False)
    g = s.view()["chat"]["guard"]
    s.chat_copy("plot_essentials", "New fact.", target={"kind": "tale", "name": "Deli"}, guard=g)
    s.chat_copy("summary", "A summary.", target={"kind": "tale", "name": "Deli"}, guard=g)
    entry = s.chat_copy("world_info", "The Ledger: a notebook.", target={"kind": "tale", "name": "Deli"}, guard=g)["entry"]
    deli = s.store.load("Deli")
    assert deli.context.plot_essentials == "Old PE.\n\nNew fact." and deli.context.summary.endswith("A summary.")
    assert any(e.id == entry["id"] and e.keys == [] for e in deli.context.world_info)
    assert s.tale_name == "Other" and s.tale.context.world_info == []
    assert s.chat.attached is None  # the picker does not attach the chat


def test_a_picked_open_tale_is_written_through_the_session(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli", pe="Old PE.")
    s.new_chat(attach=False)
    c = TestClient(create_app(s), base_url="http://127.0.0.1")
    r = c.post("/api/chat/copy", json={"field": "plot_essentials", "text": "Live.", "guard": s.view()["chat"]["guard"],
                                       "target": {"kind": "tale", "name": "Deli"}}).json()
    assert r["open"] and r["context"]["plot_essentials"] == "Old PE.\n\nLive."
    assert s.tale.context.plot_essentials == "Old PE.\n\nLive."


def test_outline_and_authors_note_go_to_chronicles_only(tmp_path):
    s, fake = make(tmp_path)
    saved_tale(s, "Deli")
    s.new_chat(attach=False)
    for field in ("outline", "authors_note"):
        with pytest.raises(SessionError, match="chronicle only"):
            s.chat_copy(field, "- x", target={"kind": "tale", "name": "Deli"}, guard=s.view()["chat"]["guard"])


def test_a_picked_chronicle_goes_to_its_current_scene(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.open_scene(first)  # its file's current scene is now the first
    s.new_chronicle("Other")
    s.update_chronicle(title="Other")
    s.new_chat(attach=False)
    targets = s.copy_targets()
    deli = next(c for c in targets["chronicles"] if c["name"] == "Deli nights")
    assert deli["scene"]["id"] == first and deli["scene"]["n"] == 1
    r = s.chat_copy("plot_essentials", "Copied.", target={"kind": "chronicle", "name": "Deli nights"},
                    guard=s.view()["chat"]["guard"])
    assert r["scene"] == first and not r["open"] and s.chronicle_name == "Other"
    assert s.chronicle_store.load("Deli nights").scenes[first].context.plot_essentials.endswith("Copied.")


def test_the_fixed_path_refusal_applies_through_the_picker(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chronicle("Other")
    s.update_chronicle(title="Other")
    s.new_chat(attach=False)
    before = s.chronicle_store.load("Deli nights").to_dict()
    with pytest.raises(SessionError, match="next scenes") as e:
        s.chat_copy("outline", "- A beat", target={"kind": "chronicle", "name": "Deli nights", "scene": first},
                    guard=s.view()["chat"]["guard"])
    assert e.value.status == 409
    assert s.chronicle_store.load("Deli nights").to_dict() == before
    assert s.chronicle_name == "Other"  # the open chronicle came back


def test_story_input_to_a_picked_chronicle_opens_its_scene(tmp_path):
    s, fake, first, second = chronicle_session(tmp_path)
    s.new_chronicle("Other")
    s.update_chronicle(title="Other")
    s.new_chat(attach=False)
    r = s.chat_to_scene_input(target={"kind": "chronicle", "name": "Deli nights", "scene": second},
                              guard=s.view()["chat"]["guard"])
    assert r["scene"] == second and s.chronicle_name == "Deli nights" and s.view_mode == "chronicle"
    assert s.scene.tab == "play"
