"""Step 9: Guided Retry."""

import dataclasses
import itertools

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.appstate import AppState
from tale_buffet.guided import DEFAULT_TEMPLATE, GuidedRetryError, render_revision, validate_template
from tale_buffet.model import AuthorsNote, Context
from tale_buffet.prompt import PromptError, PromptSettings, build_prompt
from tale_buffet.server import create_app
from tale_buffet.session import Session, SessionError
from tale_buffet.tree import TurnTree

from test_generate_more import DEEPSEEK, make as make_with_presets, text_chunk
from test_session import PROFILE, FakeClient, chunk, collect, run

NO_NUDGE = PromptSettings(continue_nudge="", begin_nudge="")


# --------------------------------------------------------------------------- #
# The revision request
# --------------------------------------------------------------------------- #


def joined(parts):
    return "".join(t for t, _ in parts)


def test_default_template_without_notes_leaves_no_gap():
    parts = render_revision(DEFAULT_TEMPLATE, "She knew his name.", "Tessa cannot know his name yet.")
    text = joined(parts)
    assert text.startswith("[OOC — revision request, not part of the story]")
    assert "«She knew his name.»" in text
    assert "Problem:\nTessa cannot know his name yet.\n\nRewrite the reply" in text
    assert "Knowledge" not in text and "\n\n\n" not in text
    assert ("She knew his name.", "guided_retry:draft") in parts
    assert ("Tessa cannot know his name yet.", "guided_retry:critique") in parts
    assert {s for _, s in parts} == {"guided_retry", "guided_retry:draft", "guided_retry:critique"}


def test_knowledge_notes_block():
    parts = render_revision(DEFAULT_TEMPLATE, "D", "C", "  Tessa has never met Sam.  ")
    text = joined(parts)
    assert "Problem:\nC\n\nKnowledge notes (what the characters do and do not know):\nTessa has never met Sam.\n\nRewrite" in text
    assert ("Tessa has never met Sam.", "guided_retry:notes") in parts


def test_custom_template_and_literal_braces():
    parts = render_revision("Fix {critique} in {draft} {json: 1}", "D", "C")
    assert joined(parts) == "Fix C in D {json: 1}"


@pytest.mark.parametrize("template, msg", [("", "empty"), ("no slots", "{draft} and {critique}"), ("{draft} only", "{critique}")])
def test_template_validation(template, msg):
    with pytest.raises(GuidedRetryError, match=msg):
        validate_template(template)


def test_empty_critique_is_rejected():
    with pytest.raises(GuidedRetryError, match="critique"):
        render_revision(DEFAULT_TEMPLATE, "D", "   ")


# --------------------------------------------------------------------------- #
# Prompt builder
# --------------------------------------------------------------------------- #


def make_tale(**ctx):
    counter = itertools.count()
    tale = Tale(title="t", context=Context(**ctx), tree=TurnTree(id_factory=lambda: f"n{next(counter)}", clock=lambda: "t"))
    return tale


def test_revision_is_the_last_user_message_after_the_authors_note():
    tale = make_tale(instructions="SYS", authors_note=AuthorsNote(text="be terse", depth=1, enabled=True))
    tale.tree.append("user", "U1", origin="input")
    tale.tree.append("assistant", "A1", origin="generation")
    tale.tree.append("user", "U2", origin="input")
    rev = render_revision(DEFAULT_TEMPLATE, "draft text", "too long")
    r = build_prompt(tale, tale.tree.path(), settings=NO_NUDGE, revision=rev)
    last = r.messages[-1]
    assert last["role"] == "user"
    # merged with the turn it follows (no consecutive same-role messages), AN before U2
    assert last["content"].startswith("[Author's note — instruction, not part of the story: be terse]\n\nU2\n\n[OOC — revision request")
    assert last["content"].endswith("output only the rewritten reply.")
    assert r.spans_for("guided_retry:critique") and r.text_of(r.spans_for("guided_retry:draft")[0]) == "draft text"


def test_revision_after_an_assistant_turn_replaces_the_nudge():
    tale = make_tale()
    tale.tree.append("assistant", "Opening.", origin="generation")
    rev = render_revision(DEFAULT_TEMPLATE, "D", "C")
    r = build_prompt(tale, tale.tree.path(), revision=rev)  # nudge settings on
    assert not r.spans_for("continue_nudge")
    assert r.messages[-1]["role"] == "user" and "revision request" in r.messages[-1]["content"]


def test_revision_in_text_mode_ends_with_the_generation_prefix():
    from tale_buffet.presets import PresetStore
    from test_presets import SEED_DIR

    tale = make_tale()
    tale.tree.append("user", "U1", origin="input")
    rev = render_revision(DEFAULT_TEMPLATE, "D", "C")
    r = build_prompt(tale, tale.tree.path(), PresetStore(SEED_DIR).get("deepseek-v4"), "text", settings=NO_NUDGE, revision=rev)
    assert r.prompt.startswith("<｜begin▁of▁sentence｜><｜User｜>U1\n\n[OOC — revision request")
    assert r.prompt.endswith("output only the rewritten reply.<｜Assistant｜></think>")


def test_revision_cannot_be_combined_with_continue():
    tale = make_tale()
    tale.tree.append("user", "U1", origin="input")
    tale.tree.append("assistant", "A1", origin="generation")
    with pytest.raises(PromptError):
        build_prompt(tale, tale.tree.path(), continue_last=True, revision=[("x", "guided_retry")])


# --------------------------------------------------------------------------- #
# Session
# --------------------------------------------------------------------------- #


def make_session(tmp_path=None):
    fake = FakeClient(PROFILE)
    state = AppState(tmp_path / "app_state.json") if tmp_path else None
    s = Session([PROFILE], client_factory=lambda p: fake, app_state=state)
    s.configure(model="alpha-7b")
    return s, fake


def story(s, fake):
    fake.scripts.append([chunk("Tessa greets Sam by name.", finish="stop")])
    run(collect(s.generate("send", "Sam walks in.")))
    return s.tale.tree.cursor_node


def test_guided_retry_creates_a_sibling_with_the_critique():
    s, fake = make_session()
    draft = story(s, fake)
    fake.scripts.append([chunk("Tessa looks up at the stranger.", finish="stop")])
    events = run(collect(s.generate("guided_retry", critique="Tessa has never met Sam.", notes="Sam is new in town.")))
    assert events[-1]["status"] == "completed"

    node = s.tale.tree.cursor_node
    assert node.parent == draft.parent and node.id != draft.id
    assert node.content == "Tessa looks up at the stranger."
    assert node.meta.origin == "guided_retry"
    assert node.meta.guided_retry_critique == "Tessa has never met Sam."
    assert s.view()["turns"][-1]["sibling_count"] == 2

    msgs = fake.requests[-1]["messages"]
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"].startswith("Sam walks in.\n\n[OOC — revision request")
    assert "«Tessa greets Sam by name.»" in msgs[-1]["content"]
    assert "Sam is new in town." in msgs[-1]["content"]
    assert not any(m["role"] == "assistant" for m in msgs)  # the draft is only in the request
    assert s.last_record["action"] == "guided_retry"


def test_the_revision_request_never_reaches_later_prompts():
    s, fake = make_session()
    story(s, fake)
    fake.scripts.append([chunk("Revised.", finish="stop")])
    run(collect(s.generate("guided_retry", critique="C")))
    fake.scripts.append([chunk("Next.", finish="stop")])
    run(collect(s.generate("send", "Go on.")))
    sent = str(fake.requests[-1]["messages"])
    assert "revision request" not in sent and "Revised." in sent and "Tessa greets" not in sent


def test_guided_retry_availability_and_validation():
    s, fake = make_session()
    assert s.view()["guided_retry"]["available"] is False  # empty story
    with pytest.raises(SessionError, match="last reply"):
        run(collect(s.generate("guided_retry", critique="C")))
    story(s, fake)
    assert s.view()["guided_retry"]["available"] is True
    with pytest.raises(SessionError, match="critique"):
        run(collect(s.generate("guided_retry", critique="  ")))
    with pytest.raises(SessionError, match="must contain"):
        run(collect(s.generate("guided_retry", critique="C", template="no slots")))
    assert len(fake.requests) == 1  # nothing was sent for the rejected attempts


def test_guided_retry_on_a_thinking_only_turn_is_unavailable():
    s, fake = make_session()
    s.tale.tree.append("user", "U", origin="input")
    s.tale.tree.append("assistant", "", origin="generation", reasoning="thinking only")
    info = s.view()["guided_retry"]
    assert info["available"] is False and "no text" in info["reason"]


def test_one_off_template_for_a_single_request():
    s, fake = make_session()
    story(s, fake)
    run(collect(s.generate("guided_retry", critique="C", template="Redo {draft}: {critique}")))
    assert fake.requests[-1]["messages"][-1]["content"].endswith("Redo Tessa greets Sam by name.: C")
    assert s.guided_template == DEFAULT_TEMPLATE  # the session template is unchanged


def test_template_session_default_and_reset(tmp_path):
    s, _ = make_session(tmp_path)
    s.set_guided_template("A {draft} B {critique}")
    assert s.view()["guided_retry"]["template"] == "A {draft} B {critique}"
    assert s.app_state.get("guided_retry_template") is None  # not saved as default

    s.set_guided_template("A {draft} B {critique}", save_default=True)
    s2, _ = make_session(tmp_path)  # next start
    assert s2.guided_template == "A {draft} B {critique}"
    assert s2.view()["guided_retry"]["saved_default"] == "A {draft} B {critique}"

    s2.set_guided_template(None, save_default=True)  # back to the built-in one
    assert s2.guided_template == DEFAULT_TEMPLATE
    assert make_session(tmp_path)[0].guided_template == DEFAULT_TEMPLATE
    with pytest.raises(SessionError):
        s2.set_guided_template("broken")


def test_guided_retry_in_text_mode(tmp_path):
    s, fake = make_with_presets(tmp_path)
    s.configure(mode="text")
    fake.scripts.append([text_chunk("Tessa greets Sam.", finish="stop")])
    run(collect(s.generate("send", "Sam walks in.")))
    fake.scripts.append([text_chunk("Tessa eyes the stranger.", finish="stop")])
    run(collect(s.generate("guided_retry", critique="She does not know him.")))
    assert fake.endpoints[-1] == "completions"
    assert "revision request" in fake.requests[-1]["prompt"]
    assert s.tale.tree.cursor_node.meta.origin == "guided_retry"


def test_http_guided_retry(tmp_path):
    s, fake = make_session(tmp_path)
    story(s, fake)
    c = TestClient(create_app(s))
    fake.scripts.append([chunk("Revised.", finish="stop")])
    r = c.post("/api/generate", json={"action": "guided_retry", "critique": "C", "notes": "N"})
    assert r.status_code == 200 and s.tale.tree.cursor_node.content == "Revised."
    assert c.post("/api/generate", json={"action": "guided_retry", "critique": ""}).status_code == 400

    v = c.post("/api/guided_retry/template", json={"template": "X {draft} {critique}", "save_default": True}).json()
    assert v["guided_retry"]["template"] == "X {draft} {critique}"
    assert c.post("/api/guided_retry/template", json={"template": "bad"}).status_code == 400
