import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tale_buffet.tale import Tale
from tale_buffet.presets import (
    PresetError,
    PresetStore,
    chat_prompt_preset,
    chat_thinking_warning,
    match_preset,
    request_fields,
    thinking_state,
    validate_preset,
)
from tale_buffet.server import create_app
from tale_buffet.session import FALLBACK_SAMPLING, FALLBACK_WARNING, Session, SessionError

from test_session import PROFILE, FakeClient, chunk, collect, run

SEED_DIR = Path(__file__).resolve().parent.parent / "presets"
SEEDS = ["deepseek-v4", "gemma-4", "glm-5.3"]


def copy_seeds(dest: Path) -> Path:
    """Copy only the shipped seed presets (the real folder may hold the user's own)."""
    dest.mkdir(parents=True, exist_ok=True)
    for pid in SEEDS:
        shutil.copy(SEED_DIR / f"{pid}.json", dest / f"{pid}.json")
    (dest / "_order.json").write_text(json.dumps(SEEDS), encoding="utf-8")
    return dest


def minimal(pid="p", **kw):
    return {"id": pid, "match": [f"(?i){pid}"], **kw}


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def test_validate_fills_defaults_and_copies():
    raw = minimal(sampling={"temperature": 0.7, "top_k": None})
    p = validate_preset(raw)
    assert p["sampling"] == {"temperature": 0.7}  # nulls dropped: never sent
    assert p["reasoning"] == {} and p["chat_mode"] == {} and p["text_mode"] is None and p["notes"] == ""
    assert raw["sampling"] == {"temperature": 0.7, "top_k": None}  # input untouched


def test_validate_accepts_single_match_string():
    assert validate_preset({"id": "x", "match": "x"})["match"] == ["x"]


@pytest.mark.parametrize(
    "bad, msg",
    [
        ({"id": "Bad Id"}, "id"),
        ({"id": "x", "match": ["("]}, "invalid regex"),
        ({"id": "x", "tempreature": 1}, "unknown field"),
        ({"id": "x", "sampling": {"temp": 1}}, "unknown field"),
        ({"id": "x", "sampling": {"temperature": "hot"}}, "number"),
        ({"id": "x", "sampling": {"temperature": True}}, "number"),
        ({"id": "x", "max_output": 0}, "max_output"),
        ({"id": "x", "reasoning": {"implicit_open": "sometimes"}}, "implicit_open"),
        ({"id": "x", "reasoning": {"effort_param": "model"}}, "not allowed"),
        ({"id": "x", "reasoning": {"supported": False, "default_thinking": True}}, "default_thinking"),
        ({"id": "x", "chat_mode": {"extra_body": {"messages": []}}}, "may not set"),
        ({"id": "x", "chat_mode": {"thinking_on": {"stream": False}}}, "may not set"),
        ({"id": "x", "text_mode": {"stop": "x"}}, "stop"),
        ({"id": "x", "text_mode": {"bos": 1}}, "text_mode.bos"),
        ({"id": "x", "status": "tested"}, "status"),
        ({"id": "x", "status": "verified"}, "needs verified_on"),
        ({"id": "x", "status": "verified", "verified_on": "4 Dec"}, "YYYY-MM-DD"),
        ({"id": "x", "verified_on": "2026-12-04"}, "only for status verified"),
        ([], "object"),
    ],
)
def test_validate_rejects(bad, msg):
    with pytest.raises(PresetError, match=msg):
        validate_preset(bad)


def test_status_is_optional_and_read_as_model_card():
    from tale_buffet.presets import preset_status
    assert preset_status(validate_preset({"id": "x"})) == ("model_card", None)
    p = validate_preset({"id": "x", "status": "verified", "verified_on": "2026-12-04"})
    assert preset_status(p) == ("verified", "2026-12-04")
    assert "status" not in validate_preset({"id": "x", "status": None})


def test_seed_presets_are_valid_and_match_their_models(tmp_path):
    store = PresetStore(copy_seeds(tmp_path / "presets"))
    assert store.errors == {}
    assert [p["id"] for p in store.presets] == ["deepseek-v4", "gemma-4", "glm-5.3"]
    cases = {
        "deepseek-ai/DeepSeek-V4-Pro": "deepseek-v4",
        "google/gemma-4-31B-it": "gemma-4",
        "google/gemma-4-26B-A4B-it": "gemma-4",
        "zai-org/GLM-5.3": "glm-5.3",
        "meta-llama/Llama-3.3-70B-Instruct": None,
        "deepseek-ai/DeepSeek-V3.2": None,
    }
    for model, expected in cases.items():
        assert match_preset(model, store.presets).id == expected, model


def test_seed_text_mode_has_no_cross_model_tags():
    """Principle 4: no Gemma tags in a DeepSeek preset and vice versa."""
    store = PresetStore(SEED_DIR)
    blob = {p["id"]: json.dumps(p, ensure_ascii=False) for p in store.presets}
    assert "<|turn>" not in blob["deepseek-v4"] and "<|channel>" not in blob["deepseek-v4"]
    assert "｜" not in blob["gemma-4"] and "<think>" not in blob["gemma-4"]
    # DeepSeek's special tokens use the full-width bar, as in encoding_dsv4.py
    assert store.get("deepseek-v4")["text_mode"]["user_open"] == "<｜User｜>"


# --------------------------------------------------------------------------- #
# Matching, thinking, request fields
# --------------------------------------------------------------------------- #


def test_first_match_in_order_wins():
    finetune = minimal("finetune", match=["(?i)gemma-4-.*-roleplay"])
    base = minimal("gemma", match=["(?i)gemma-4"])
    m = match_preset("someone/gemma-4-31B-roleplay", [finetune, base])
    assert m.id == "finetune" and m.reason == "matched `(?i)gemma-4-.*-roleplay`"
    assert match_preset("someone/gemma-4-31B-roleplay", [base, finetune]).id == "gemma"
    assert match_preset("other", [base]).preset is None
    assert match_preset(None, [base]).reason == "no model selected"


def test_thinking_state():
    assert thinking_state(None, True) == (False, False)
    assert thinking_state({"reasoning": {"supported": True}}, None) == (False, True)
    assert thinking_state({"reasoning": {"supported": True, "default_thinking": True}}, None) == (True, True)
    assert thinking_state({"reasoning": {"supported": True, "default_thinking": True}}, False) == (False, True)
    assert thinking_state({"reasoning": {"supported": True, "can_disable": False}}, False) == (True, False)


def test_request_fields_deepseek_seed():
    p = PresetStore(SEED_DIR).get("deepseek-v4")
    # Featherless defaults DeepSeek V4 to thinking: "off" must be sent explicitly
    off = request_fields(p, thinking=False)
    assert off == {"temperature": 1.0, "top_p": 1.0, "chat_template_kwargs": {"thinking": False}}
    assert request_fields(p, thinking=True)["chat_template_kwargs"] == {"thinking": True}


def test_effort_is_set_at_its_path_and_only_with_thinking_on():
    p = validate_preset(minimal(reasoning={
        "supported": True, "effort_param": "chat_template_kwargs.reasoning_effort", "effort_values": ["low", "max"],
    }, chat_mode={"thinking_on": {"chat_template_kwargs": {"thinking": True}}}))
    on = request_fields(p, thinking=True, effort="max")
    assert on["chat_template_kwargs"] == {"thinking": True, "reasoning_effort": "max"}
    assert "chat_template_kwargs" not in request_fields(p, thinking=False, effort="max")
    with pytest.raises(PresetError):
        request_fields(p, thinking=True, effort="medium")
    flat = validate_preset(minimal(reasoning={"supported": True, "effort_param": "reasoning_effort"}))
    assert request_fields(flat, thinking=True, effort="high") == {"reasoning_effort": "high"}


def test_request_fields_glm_seed_merges_nested_kwargs():
    p = PresetStore(SEED_DIR).get("glm-5.3")
    f = request_fields(p, thinking=True, effort="low")
    assert f == {
        "temperature": 1.0,
        "top_p": 0.95,
        "chat_template_kwargs": {"clear_thinking": True, "reasoning_effort": "low"},
    }
    off = request_fields(p, thinking=False, effort="low")
    # Featherless ignores enable_thinking (2026-11-21): nothing is sent for "off", and no effort
    assert off["chat_template_kwargs"] == {"clear_thinking": True}
    assert p["chat_mode"]["extra_body"] == {"chat_template_kwargs": {"clear_thinking": True}}  # not mutated


def test_request_fields_fallback():
    assert request_fields(None, thinking=False, fallback_sampling={"temperature": 1.0, "x": None}) == {"temperature": 1.0}


def test_chat_prompt_preset_drops_system_trigger_unless_opted_in():
    gemma = PresetStore(SEED_DIR).get("gemma-4")
    assert chat_prompt_preset(gemma)["reasoning"]["thinking_trigger_in_system"] is None
    assert gemma["reasoning"]["thinking_trigger_in_system"] == "<|think|>\n"  # original untouched
    opted = {**gemma, "chat_mode": {**gemma["chat_mode"], "system_think_trigger": True}}
    assert chat_prompt_preset(opted)["reasoning"]["thinking_trigger_in_system"] == "<|think|>\n"
    assert chat_prompt_preset(None) is None


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #


def test_store_crud_order_and_rename(tmp_path):
    store = PresetStore(tmp_path)
    store.save(minimal("a"))
    store.save(minimal("b"))
    assert [p["id"] for p in store.presets] == ["a", "b"]
    store.move("b", -1)
    assert [p["id"] for p in PresetStore(tmp_path).presets] == ["b", "a"]  # order persisted

    with pytest.raises(PresetError, match="already exists"):
        store.save(minimal("a"))
    store.save(minimal("a", notes="edited"), replace_id="a")
    assert store.get("a")["notes"] == "edited"

    store.save(minimal("a2"), replace_id="a")  # rename keeps the position
    assert [p["id"] for p in store.presets] == ["b", "a2"]
    assert not (tmp_path / "a.json").exists()

    store.delete("b")
    assert [p["id"] for p in PresetStore(tmp_path).presets] == ["a2"]
    with pytest.raises(PresetError):
        store.delete("b")


def test_store_reports_broken_files(tmp_path):
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    (tmp_path / "wrongname.json").write_text(json.dumps(minimal("other")), encoding="utf-8")
    (tmp_path / "invalid.json").write_text(json.dumps({"id": "invalid", "bogus": 1}), encoding="utf-8")
    (tmp_path / "ok.json").write_text(json.dumps(minimal("ok")), encoding="utf-8")
    store = PresetStore(tmp_path)
    assert [p["id"] for p in store.presets] == ["ok"]
    assert set(store.errors) == {"bad.json", "wrongname.json", "invalid.json"}


def test_store_missing_dir_is_empty(tmp_path):
    assert PresetStore(tmp_path / "none").presets == []


# --------------------------------------------------------------------------- #
# Session integration
# --------------------------------------------------------------------------- #


def make(tmp_path, model="deepseek-ai/DeepSeek-V4-Pro"):
    copy_seeds(tmp_path / "presets")
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, presets=PresetStore(tmp_path / "presets"))
    s.configure(model=model)
    return s, fake


def test_matched_preset_drives_the_request(tmp_path):
    s, fake = make(tmp_path)
    v = s.view()
    assert v["preset"] == "deepseek-v4" and v["preset_info"]["reason"] == "matched `(?i)deepseek-v4`"
    assert v["warnings"] == [] and v["thinking"] == {
        "on": False, "can_toggle": True, "supported": True, "effort": None, "effort_values": [], "warning": None,
        "effort_default": None, "locked": None,
    }
    assert s.max_tokens == 512  # thinking off: the preset's max_output (4096) is for thinking on
    run(collect(s.generate("send", "hi")))
    body = fake.requests[-1]
    assert body["temperature"] == 1.0 and body["top_p"] == 1.0 and body["max_tokens"] == 512
    assert body["chat_template_kwargs"] == {"thinking": False}
    node = s.tale.tree.cursor_node
    assert node.meta.preset == "deepseek-v4"
    assert s.last_record["preset"] == "deepseek-v4" and s.last_record["thinking"] is False


def test_thinking_toggle_and_effort(tmp_path):
    s, fake = make(tmp_path, model="zai-org/GLM-5.3")
    s.set_thinking(True, "high")
    fake.scripts.append([chunk("<think>hmm</think>Reply", finish="stop")])
    run(collect(s.generate("send", "hi")))
    assert fake.requests[-1]["chat_template_kwargs"] == {"clear_thinking": True, "reasoning_effort": "high"}
    node = s.tale.tree.cursor_node
    assert (node.reasoning, node.content) == ("hmm", "Reply")
    with pytest.raises(SessionError):
        s.set_thinking(effort="medium")
    s.set_thinking(effort="")
    assert s.effort is None
    run(collect(s.generate("send", "again")))  # no effort picked: the preset's default (2026-11-26)
    assert fake.requests[-1]["chat_template_kwargs"] == {"clear_thinking": True, "reasoning_effort": "high"}


def test_thinking_that_cannot_be_disabled(tmp_path):
    s, _ = make(tmp_path)
    base = s.presets.get("deepseek-v4")
    s.save_preset(dict(base, reasoning={**base["reasoning"], "can_disable": False}), replace_id="deepseek-v4")
    assert s.view()["thinking"]["on"] is True and s.view()["thinking"]["can_toggle"] is False
    with pytest.raises(SessionError):
        s.set_thinking(False)


def test_glm_thinking_is_locked_on_in_chat_mode_only(tmp_path):
    s, _ = make(tmp_path, model="zai-org/GLM-5.3")
    th = s.view()["thinking"]
    assert th["on"] is True and th["can_toggle"] is False and th["effort_default"] == "high"
    assert "does not support prompts without thinking" in th["locked"] and "Text Completions can turn it off" in th["locked"]
    with pytest.raises(SessionError):
        s.set_thinking(False)
    s.set_thinking(True)  # what it is locked to: fine
    s.configure(mode="text")
    th = s.view()["thinking"]
    assert th["can_toggle"] is True and th["locked"] is None
    s.set_thinking(False)
    assert s.view()["thinking"]["on"] is False
    s.configure(mode="chat")
    assert s.view()["thinking"]["on"] is True  # the server cannot turn it off


def test_gemma_chat_request_uses_kwarg_not_raw_trigger(tmp_path):
    s, fake = make(tmp_path, model="google/gemma-4-31B-it")
    s.update_context({"instructions": "Rules."})
    s.set_thinking(True)
    run(collect(s.generate("send", "hi")))
    body = fake.requests[-1]
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["top_k"] == 64
    assert "<|think|>" not in json.dumps(body)


def test_model_change_resets_preset_defaults_but_keeps_user_values_within_preset(tmp_path):
    s, _ = make(tmp_path, model="zai-org/GLM-5.3")
    s.configure(mode="text")  # GLM's thinking can be switched off in text mode only
    s.set_thinking(False, "high")
    s.configure(max_tokens=1234)
    s.configure(model="zai-org/GLM-5.3-Flash")  # same preset
    assert (s.thinking_requested, s.effort, s.max_tokens) == (False, "high", 1234)
    s.configure(model="deepseek-ai/DeepSeek-V4-Pro")
    # a typed Max output stays across a preset change (2026-11-21); a default follows the preset
    assert (s.thinking_requested, s.effort, s.max_tokens) == (None, None, 1234)
    s.configure(max_tokens=512)  # DeepSeek's default with thinking off
    s.configure(model="zai-org/GLM-5.3")
    assert s.max_tokens == 8192


def test_no_match_falls_back_with_warning(tmp_path):
    s, fake = make(tmp_path, model="meta-llama/Llama-3.3-70B-Instruct")
    assert s.view()["warnings"] == [FALLBACK_WARNING] and s.view()["preset"] is None
    run(collect(s.generate("send", "hi")))
    body = fake.requests[-1]
    assert {k: body[k] for k in FALLBACK_SAMPLING} == FALLBACK_SAMPLING
    assert "chat_template_kwargs" not in body


def test_tale_override(tmp_path):
    s, fake = make(tmp_path, model="meta-llama/Llama-3.3-70B-Instruct")
    s.set_preset_override("gemma-4")
    assert s.tale.settings_override["preset"] == "gemma-4"
    v = s.view()
    assert v["preset"] == "gemma-4" and v["preset_info"]["reason"] == "chosen for this tale"
    run(collect(s.generate("send", "hi")))
    assert fake.requests[-1]["top_k"] == 64
    with pytest.raises(SessionError):
        s.set_preset_override("nope")
    s.set_preset_override(None)
    assert s.view()["preset"] is None


def test_override_survives_save_and_reports_missing_preset(tmp_path):
    s, _ = make(tmp_path)
    tale = Tale.from_dict({**s.tale.to_dict(), "settings_override": {"preset": "deleted"}})
    s._replace_tale(tale, None)
    assert s.view()["preset"] == "deepseek-v4"
    assert "does not exist" in s.view()["preset_info"]["reason"]


def test_editing_active_preset_applies_immediately(tmp_path):
    s, fake = make(tmp_path)
    p = dict(s.presets.get("deepseek-v4"), sampling={"temperature": 0.6})
    s.save_preset(p, replace_id="deepseek-v4")
    run(collect(s.generate("send", "hi")))
    assert fake.requests[-1]["temperature"] == 0.6 and "top_p" not in fake.requests[-1]
    with pytest.raises(SessionError):
        s.save_preset({"id": "deepseek-v4", "bogus": 1}, replace_id="deepseek-v4")


def test_rename_updates_tale_override(tmp_path):
    s, _ = make(tmp_path)
    s.set_preset_override("gemma-4")
    s.save_preset(dict(s.presets.get("gemma-4"), id="gemma-4-custom"), replace_id="gemma-4")
    assert s.tale.settings_override["preset"] == "gemma-4-custom"
    assert s.view()["preset"] == "gemma-4-custom"


def test_http_preset_endpoints(tmp_path):
    s, _ = make(tmp_path)
    c = TestClient(create_app(s))
    assert [p["id"] for p in c.get("/api/presets").json()["presets"]] == ["deepseek-v4", "gemma-4", "glm-5.3"]
    r = c.post("/api/presets/save", json={"preset": minimal("mine", match=["(?i)deepseek"])})
    assert r.json()["saved"] == "mine"
    r = c.post("/api/presets/move", json={"id": "mine", "delta": -10})
    assert r.json()["presets"][0]["id"] == "mine" and r.json()["state"]["preset"] == "mine"
    assert c.post("/api/presets/save", json={"preset": {"id": "x", "bogus": 1}}).status_code == 400
    assert c.post("/api/thinking", json={"on": True}).status_code == 400  # "mine" has no reasoning
    assert c.post("/api/presets/delete", json={"id": "mine"}).json()["state"]["preset"] == "deepseek-v4"
    assert c.post("/api/thinking", json={"effort": "high"}).status_code == 400  # deepseek-v4 has no effort
    assert c.post("/api/preset_override", json={"id": "glm-5.3"}).json()["preset"] == "glm-5.3"
    assert c.post("/api/thinking", json={"effort": "high"}).json()["thinking"]["effort"] == "high"
    assert c.post("/api/presets/delete", json={"id": "nope"}).status_code == 404


# --------------------------------------------------------------------------- #
# Effort header (text mode) and chat_mode.can_disable_thinking (2026-11-21)
# --------------------------------------------------------------------------- #


def glm_seed():
    return json.loads((SEED_DIR / "glm-5.3.json").read_text(encoding="utf-8"))


def with_text_mode(**changes):
    p = glm_seed()
    p["text_mode"] = {**p["text_mode"], **changes}
    for k, v in changes.items():
        if v is None:
            del p["text_mode"][k]
    return p


def test_glm_seed_loads_with_effort_header():
    p = PresetStore(SEED_DIR).get("glm-5.3")
    assert p["text_mode"]["effort_header"] == "<|system|>Reasoning Effort: {effort}"
    assert p["text_mode"]["effort_default"] == "max"
    assert p["chat_mode"]["can_disable_thinking"] is False and p["chat_mode"]["thinking_off"] == {}


@pytest.mark.parametrize("changes, match", [
    ({"effort_header": "Reasoning Effort"}, "exactly once"),
    ({"effort_header": "{effort} {effort}"}, "exactly once"),
    ({"effort_default": None}, "effort_default"),
    ({"effort_default": "medium"}, "effort_default"),
    ({"effort_labels": {"low": "Low", "medium": "Medium"}}, "effort_labels"),
    ({"effort_labels": {"low": 1}}, "effort_labels"),
    ({"effort_header": 3}, "string"),
])
def test_effort_header_is_validated(changes, match):
    with pytest.raises(PresetError, match=match):
        validate_preset(with_text_mode(**changes))


def test_effort_header_needs_reasoning_support():
    p = glm_seed()
    p["reasoning"] = {"supported": False, "effort_values": ["low", "high", "max"]}
    with pytest.raises(PresetError, match="reasoning.supported"):
        validate_preset(p)


def test_can_disable_thinking_must_be_a_bool():
    p = glm_seed()
    p["chat_mode"]["can_disable_thinking"] = "no"
    with pytest.raises(PresetError, match="can_disable_thinking"):
        validate_preset(p)


def test_effort_labels_are_optional():
    p = validate_preset(with_text_mode(effort_labels=None))
    assert "effort_labels" not in p["text_mode"]


def test_chat_thinking_warning_condition():
    glm = PresetStore(SEED_DIR).get("glm-5.3")
    w = chat_thinking_warning(glm, thinking=False)
    assert w == (
        "This model keeps reasoning in Chat Completions (at Max effort, since effort is only sent with thinking on). "
        "Turn thinking on with Low effort for the lightest reasoning, or switch to Text Completions to turn it off."
    )
    assert chat_thinking_warning(glm, thinking=True) is None
    assert chat_thinking_warning(PresetStore(SEED_DIR).get("deepseek-v4"), thinking=False) is None
    assert chat_thinking_warning(None, thinking=False) is None


def test_glm_in_chat_mode_always_sends_thinking_with_an_effort(tmp_path):
    """2026-11-26: thinking cannot be off in chat mode, so the old "keeps
    reasoning" warning never applies; with no effort picked, high is sent."""
    s, fake = make(tmp_path, model="zai-org/GLM-5.3")
    assert s.view()["thinking"]["warning"] is None
    run(collect(s.generate("send", "hi")))
    body = fake.requests[-1]
    assert body["chat_template_kwargs"] == {"clear_thinking": True, "reasoning_effort": "high"}
    assert s.last_record["thinking"] is True
    s.set_thinking(effort="low")
    run(collect(s.generate("send", "more")))
    assert fake.requests[-1]["chat_template_kwargs"]["reasoning_effort"] == "low"


def test_thinking_off_warning_when_text_mode_falls_back_to_chat(tmp_path):
    s, _ = make(tmp_path, model="zai-org/GLM-5.3")
    p = glm_seed()
    p["text_mode"] = None
    s.save_preset(p, replace_id="glm-5.3")
    s.configure(mode="text")
    v = s.view()
    assert v["send_mode"] == "chat" and v["thinking"]["can_toggle"] is False  # falls back to chat: locked
    assert "Text Completions can turn it off" not in v["thinking"]["locked"]
    with pytest.raises(SessionError):
        s.set_thinking(False)


def test_no_warning_for_presets_that_can_disable_thinking(tmp_path):
    s, _ = make(tmp_path)  # DeepSeek V4
    s.set_thinking(False)
    assert s.view()["thinking"]["warning"] is None


def test_glm_text_mode_send_uses_the_picked_effort(tmp_path):
    s, fake = make(tmp_path, model="zai-org/GLM-5.3")
    s.configure(mode="text")
    s.set_thinking(True, "low")
    run(collect(s.generate("send", "hi")))
    body = fake.requests[-1]
    assert body["prompt"].startswith("[gMASK]<sop><|system|>Reasoning Effort: Low")
    assert body["prompt"].endswith("<|user|>hi<|assistant|><think>")
    assert "chat_template_kwargs" not in body and body["stop"] == ["<|user|>", "<|observation|>", "<|endoftext|>"]
    s.set_thinking(False)
    assert s.view()["thinking"]["warning"] is None


# --------------------------------------------------------------------------- #
# Built-in and user layers (2026-11-29, docs/plans/2026-11-29-data-folder.md)
# --------------------------------------------------------------------------- #


def layered(tmp_path, *, git=False):
    builtin = tmp_path / "app" / "presets"
    builtin.mkdir(parents=True)
    for pid in ("a", "b", "c"):
        (builtin / f"{pid}.json").write_text(json.dumps(minimal(pid)), encoding="utf-8")
    (builtin / "_order.json").write_text(json.dumps(["c", "a", "b"]), encoding="utf-8")
    return PresetStore(tmp_path / "data" / "presets", builtin=builtin, allow_copy_to_builtin=git), builtin


def ids(store):
    return [p["id"] for p in store.presets]


def test_a_user_preset_overrides_the_built_in_by_id(tmp_path):
    store, builtin = layered(tmp_path)
    assert ids(store) == ["c", "a", "b"] and store.source("a") == "built-in"
    store.save(minimal("a", notes="mine"), replace_id="a")
    assert not (builtin / "a.json").read_text(encoding="utf-8").count("mine")  # the built-in is untouched
    fresh = PresetStore(tmp_path / "data" / "presets", builtin=builtin)
    assert fresh.get("a")["notes"] == "mine" and ids(fresh) == ["c", "a", "b"]
    assert fresh.sources()["a"] == {"source": "edited built-in", "builtin_changed": False}
    store.save(minimal("mine"))
    assert store.source("mine") == "yours"
    assert not (tmp_path / "data" / "presets" / "_order.json").exists()  # the built-in order still applies
    with pytest.raises(PresetError, match="already exists"):
        store.save(minimal("b"))  # New / Duplicate cannot take a built-in's id


def test_the_users_order_replaces_the_built_in_order(tmp_path):
    store, builtin = layered(tmp_path)
    store.save(minimal("z"))
    store.save(minimal("m"))
    assert ids(store) == ["c", "a", "b", "z", "m"]
    assert ids(PresetStore(store.dir, builtin=builtin)) == ["c", "a", "b", "m", "z"]  # unlisted: alphabetically
    store.move("b", -2)
    assert json.loads((store.dir / "_order.json").read_text(encoding="utf-8")) == ["b", "c", "a", "z", "m"]
    (builtin / "new.json").write_text(json.dumps(minimal("new")), encoding="utf-8")
    (store.dir / "_order.json").write_text(json.dumps(["m", "a"]), encoding="utf-8")
    assert ids(PresetStore(store.dir, builtin=builtin)) == ["m", "a", "b", "c", "new", "z"]


def test_delete_yours_and_go_back_to_the_built_in(tmp_path):
    store, builtin = layered(tmp_path)
    store.save(minimal("mine"))
    store.delete("mine")
    assert store.get("mine") is None and not (store.dir / "mine.json").exists()
    store.save(minimal("a", notes="edited"), replace_id="a")
    store.delete("a")  # Go back to built-in
    assert store.get("a")["notes"] == "" and store.source("a") == "built-in" and ids(store) == ["c", "a", "b"]
    with pytest.raises(PresetError, match="built-in"):
        store.delete("a")
    assert (builtin / "a.json").exists()


def test_renaming_a_built_in_leaves_it_in_place(tmp_path):
    store, _ = layered(tmp_path)
    store.save(minimal("a2"), replace_id="a")
    assert ids(store) == ["c", "a", "a2", "b"] and store.source("a2") == "yours" and store.source("a") == "built-in"


def test_a_changed_built_in_is_flagged(tmp_path):
    store, builtin = layered(tmp_path)
    edited = store.save(minimal("a", notes="mine"), replace_id="a")
    stamp = edited["based_on_builtin"]
    assert len(stamp) == 64 and json.loads((store.dir / "a.json").read_text(encoding="utf-8"))["based_on_builtin"] == stamp
    # the same JSON written differently is no change (normalized: sorted keys, no whitespace)
    (builtin / "a.json").write_text(json.dumps(dict(reversed(list(minimal("a").items()))), indent=4), encoding="utf-8")
    store.reload()
    assert store.builtin_changed("a") is False
    (builtin / "a.json").write_text(json.dumps(minimal("a", notes="upstream")), encoding="utf-8")
    store.reload()
    assert store.sources()["a"] == {"source": "edited built-in", "builtin_changed": True}
    assert "upstream" in store.builtin_text("a")
    store.save(minimal("a", notes="mine again"), replace_id="a")  # still based on the old built-in
    assert store.builtin_changed("a") is True and store.get("a")["based_on_builtin"] == stamp
    store.delete("a")
    store.save(minimal("a", notes="fresh copy"), replace_id="a")
    assert store.builtin_changed("a") is False


def test_based_on_builtin_is_checked_and_only_kept_on_edited_built_ins(tmp_path):
    with pytest.raises(PresetError, match="based_on_builtin"):
        validate_preset(minimal("x", based_on_builtin="nope"))
    store, _ = layered(tmp_path)
    p = store.save(minimal("x", based_on_builtin="0" * 64))
    assert "based_on_builtin" not in p


def test_based_on_builtin_never_reaches_a_request(tmp_path):
    store, builtin = layered(tmp_path)
    (builtin / "a.json").write_text(json.dumps(minimal("a", match=["(?i)alpha"], sampling={"temperature": 0.5})), encoding="utf-8")
    store.reload()
    store.save(dict(store.get("a"), notes="mine"), replace_id="a")
    assert "based_on_builtin" in store.get("a")
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake, presets=store)
    s.configure(model="alpha-7b")
    assert s.active_preset().id == "a"
    run(collect(s.generate("send", "hi")))
    body = json.dumps(fake.requests[-1])
    assert fake.requests[-1]["temperature"] == 0.5 and "based_on_builtin" not in body
    for mode in ("chat", "text"):
        assert "based_on_builtin" not in json.dumps(request_fields(store.get("a"), thinking=False, mode=mode))


def test_copy_to_builtin_only_in_a_git_checkout(tmp_path):
    store, builtin = layered(tmp_path)
    store.save(minimal("mine"))
    with pytest.raises(PresetError, match="git checkout"):
        store.copy_to_builtin("mine")
    assert not (builtin / "mine.json").exists()

    store, builtin = layered(tmp_path / "git", git=True)
    store.save(minimal("mine", notes="tuned"))
    with pytest.raises(PresetError, match="no copy of yours"):
        store.copy_to_builtin("a")
    store.copy_to_builtin("mine")
    written = json.loads((builtin / "mine.json").read_text(encoding="utf-8"))
    assert written["notes"] == "tuned" and "based_on_builtin" not in written
    assert store.sources()["mine"] == {"source": "edited built-in", "builtin_changed": False}


def test_presets_view_has_sources_and_the_copy_switch(tmp_path):
    store, builtin = layered(tmp_path, git=True)
    store.save(minimal("a", notes="x"), replace_id="a")
    s = Session([PROFILE], client_factory=FakeClient, presets=store)
    v = s.presets_view()
    assert v["sources"]["a"]["source"] == "edited built-in" and v["sources"]["b"]["source"] == "built-in"
    assert v["builtins"] == {"a": (builtin / "a.json").read_text(encoding="utf-8")}
    assert v["can_copy_to_builtin"] is True
    with pytest.raises(SessionError, match="built-in"):
        s.delete_preset("b")
