"""Settings (docs/plans/2026-12-01-settings.md, SPEC §21): the registry and its
file, the app_state.json migration, new-document defaults and the one-off
requests' own model / thinking / effort."""

import json

import pytest

from tale_buffet.appstate import AppState
from tale_buffet.chat import Chat
from tale_buffet.chronicle import Chronicle
from tale_buffet.config import ConnectionProfile
from tale_buffet.guided import DEFAULT_TEMPLATE
from tale_buffet.presets import PresetStore
from tale_buffet.prompt import DEFAULT_CONTINUE_NUDGE
from tale_buffet.session import Session, SessionError
from tale_buffet.settings import REGISTRY, Settings, SettingsError, check, migrate_app_state
from tale_buffet.storage import JsonFileStore

from test_presets import copy_seeds
from test_session import PROFILE, FakeClient, chunk, collect, run

DEEPSEEK = "deepseek-ai/DeepSeek-V4-Pro"
GLM = "zai-org/GLM-5.3"
OTHER = ConnectionProfile("other", "Other", "http://localhost:5002/v1")
END_REPLY = "## Summary\nThey met.\n## World Info changes\nNone."


# --------------------------------------------------------------------------- #
# The registry and settings.json
# --------------------------------------------------------------------------- #

def test_defaults_are_the_built_ins_and_pass_their_own_checks():
    s = Settings()
    for key, setting in REGISTRY.items():
        assert s.get(key) == setting.default
        check(setting, setting.default)
    assert s["continue_nudge"] == DEFAULT_CONTINUE_NUDGE
    assert s["default_context_size"] == 32768 and s["default_max_output_thinking"] == 4096
    assert s["request.summarize.model"] == "top_bar"
    assert s.prompt_settings().continue_nudge == DEFAULT_CONTINUE_NUDGE


def test_the_user_layer_stores_only_changed_keys(tmp_path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    s.set("continue_nudge", "[Go on.]")
    s.set("wi_scan_depth", 6)
    s.set("begin_nudge", REGISTRY["begin_nudge"].default)  # the built-in: nothing stored
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"version": 1, "values": {"continue_nudge": "[Go on.]", "wi_scan_depth": 6}}
    t = Settings(path)
    assert t["continue_nudge"] == "[Go on.]" and t.prompt_settings().wi_scan_depth == 6
    assert t.is_changed("wi_scan_depth") and not t.is_changed("begin_nudge")


def test_theme_comes_first_in_general_and_reaches_the_page(tmp_path):
    setting = REGISTRY["theme"]
    assert (setting.tab, setting.group, setting.type, setting.default) == ("general", "Appearance", "choice", "system")
    assert setting.choices == ("system", "light", "dark")
    general = [r for r in REGISTRY.values() if r.tab == "general"]
    assert general[0].group == "Appearance"  # the page lists groups in registry order
    with pytest.raises(SettingsError):
        check(setting, "sepia")
    s = Session([PROFILE], client_factory=lambda p: FakeClient(p), app_state=AppState(tmp_path / "app_state.json"))
    assert s.view()["theme"] == "system"
    s.user_settings.set("theme", "dark")
    assert s.view()["theme"] == "dark"


def test_analysis_tools_is_off_by_default_and_reaches_the_page(tmp_path):
    # Export for discussion is shown only with it on (docs/plans/2026-12-06-layout.md, §19).
    setting = REGISTRY["analysis_tools"]
    assert (setting.tab, setting.group, setting.type, setting.default) == ("general", "Appearance", "bool", False)
    s = Session([PROFILE], client_factory=lambda p: FakeClient(p), app_state=AppState(tmp_path / "app_state.json"))
    assert s.view()["analysis_tools"] is False
    s.user_settings.set("analysis_tools", True)
    assert s.view()["analysis_tools"] is True


def test_reset_removes_the_key(tmp_path):
    path = tmp_path / "settings.json"
    s = Settings(path)
    s.set("continue_nudge", "[Go on.]")
    s.reset("continue_nudge")
    assert s["continue_nudge"] == DEFAULT_CONTINUE_NUDGE
    assert json.loads(path.read_text(encoding="utf-8"))["values"] == {}


def test_unknown_keys_are_kept_on_save(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"version": 1, "values": {"from_the_future": [1, 2]}}), encoding="utf-8")
    s = Settings(path)
    assert s.notes == []
    s.set("wi_scan_depth", 2)
    assert json.loads(path.read_text(encoding="utf-8"))["values"] == {"from_the_future": [1, 2], "wi_scan_depth": 2}


def test_a_malformed_file_uses_the_built_ins_and_is_kept(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")
    s = Settings(path)
    assert s["continue_nudge"] == DEFAULT_CONTINUE_NUDGE and s.unreadable
    assert "could not be read" in s.notes[0]
    assert path.read_text(encoding="utf-8") == "{not json"  # kept until a change
    s.set("wi_scan_depth", 3)
    assert (tmp_path / "settings.json.unreadable").read_text(encoding="utf-8") == "{not json"
    assert json.loads(path.read_text(encoding="utf-8"))["values"] == {"wi_scan_depth": 3}


def test_a_wrong_typed_value_uses_the_built_in_for_that_key(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"version": 1, "values": {"wi_scan_depth": "six", "continue_nudge": "[More.]"}}),
                    encoding="utf-8")
    s = Settings(path)
    assert s["wi_scan_depth"] == 4 and s["continue_nudge"] == "[More.]"
    assert "wi_scan_depth" in s.notes[0]
    s.set("begin_nudge", "[Start.]")  # the bad value stays in the file, untouched
    assert json.loads(path.read_text(encoding="utf-8"))["values"]["wi_scan_depth"] == "six"


def test_values_are_checked():
    s = Settings()
    with pytest.raises(SettingsError, match="whole number"):
        s.set("wi_scan_depth", "4")
    with pytest.raises(SettingsError, match="at least"):
        s.set("default_context_size", 10)
    with pytest.raises(SettingsError, match="one of"):
        s.set("new_tale_pov", "sideways")
    with pytest.raises(SettingsError, match="unknown setting"):
        s.set("no_such_key", 1)
    s.set("request.summarize.model", {"connection": "other", "model": GLM})
    with pytest.raises(SettingsError):
        s.set("request.summarize.model", {"connection": "other"})


def test_unknown_placeholders_are_refused_with_their_name():
    s = Settings()
    with pytest.raises(SettingsError, match=r"unknown placeholder \{nmae\}"):
        s.set("pov_line_third", "[Third person, following {nmae}.]")
    s.set("pov_line_third", "[Third person, following {name}.]")
    with pytest.raises(SettingsError, match=r"\{critique\}"):
        s.set("guided_retry_template", "Fix {draft}.")
    s.set("continue_nudge", "[Go on {anything}]")  # plain texts have no placeholders to check


def test_the_migration_moves_saved_defaults_and_runs_twice(tmp_path):
    state_path = tmp_path / "app_state.json"
    state_path.write_text(json.dumps({"last_tale": "T", "guided_retry_template": "A {draft} B {critique}",
                                      "pov_convert_template": "About {name}.", "planning_prompt": "Plan tersely."}),
                          encoding="utf-8")
    settings = Settings(tmp_path / "settings.json")
    state = AppState(state_path)
    assert migrate_app_state(settings, state) == []
    assert settings["guided_retry_template"] == "A {draft} B {critique}"
    assert settings["pov_convert_template"] == "About {name}."
    assert settings["planning_instructions"] == "Plan tersely."
    left = json.loads(state_path.read_text(encoding="utf-8"))
    assert left == {"last_tale": "T"}
    again = Settings(tmp_path / "settings.json")
    assert migrate_app_state(again, AppState(state_path)) == []  # nothing left to move
    assert again["guided_retry_template"] == "A {draft} B {critique}"


def test_a_session_migrates_on_start_and_saves_defaults_in_settings(tmp_path):
    (tmp_path / "app_state.json").write_text(json.dumps({"guided_retry_template": "A {draft} B {critique}"}),
                                             encoding="utf-8")
    s = Session([PROFILE], client_factory=lambda p: FakeClient(p), app_state=AppState(tmp_path / "app_state.json"))
    assert s.guided_template == "A {draft} B {critique}"
    assert "guided_retry_template" not in json.loads((tmp_path / "app_state.json").read_text(encoding="utf-8"))
    s.set_guided_template(None, save_default=True)
    assert s.guided_template == DEFAULT_TEMPLATE and not s.user_settings.is_changed("guided_retry_template")


def test_a_changed_prompt_text_applies_to_the_next_request(tmp_path):
    fake = FakeClient(PROFILE)
    s = Session([PROFILE], client_factory=lambda p: fake)
    s.configure(model="alpha-7b")
    run(collect(s.generate("send", "Hello.")))
    s.set_setting("continue_nudge", "[Keep going.]")
    run(collect(s.generate("send", "")))
    assert fake.requests[-1]["messages"][-1] == {"role": "user", "content": "[Keep going.]"}
    s.set_setting("continue_nudge", None)  # Reset to built-in
    run(collect(s.generate("send", "")))
    assert fake.requests[-1]["messages"][-1]["content"] == DEFAULT_CONTINUE_NUDGE
    with pytest.raises(SessionError, match="unknown placeholder"):
        s.set_setting("an_template", "[{txt}]")


# --------------------------------------------------------------------------- #
# New documents
# --------------------------------------------------------------------------- #

def full(tmp_path, presets=False, profiles=(PROFILE,)):
    fakes = {p.id: FakeClient(p) for p in profiles}
    kw = {}
    if presets:
        copy_seeds(tmp_path / "presets")
        kw["presets"] = PresetStore(tmp_path / "presets")
    s = Session(
        list(profiles), client_factory=lambda p: fakes[p.id],
        store=JsonFileStore(tmp_path / "tales"),
        chat_store=JsonFileStore(tmp_path / "chats", Chat.from_dict, "chat"),
        chronicle_store=JsonFileStore(tmp_path / "chronicles", Chronicle.from_dict, "chronicle"),
        app_state=AppState(tmp_path / "app_state.json"), **kw,
    )
    return s, fakes


def test_new_documents_take_the_settings_defaults(tmp_path):
    s, _ = full(tmp_path)
    s.configure(model="alpha-7b")
    s.user_settings.update({"new_tale_instructions": "Narrate tersely.", "new_tale_an_depth": 3,
                            "new_tale_pov": "third", "new_chronicle_instructions": "Narrate the chronicle.",
                            "new_chronicle_scene_mode": "player", "continuity_turns": 2,
                            "new_chat_system_prompt": "Be brief.",
                            "new_chat_reference": {"instructions": True, "transcript": False}})
    s.new_tale("A")
    cx = s.tale.context
    assert (cx.instructions, cx.authors_note.depth, cx.pov.mode) == ("Narrate tersely.", 3, "third")
    s.new_chronicle("C")
    c = s.chronicle
    assert (c.instructions, c.continuity_turns, c.scenes[c.root_scene].mode) == ("Narrate the chronicle.", 2, "player")
    s.new_chat()
    assert s.chat.system_prompt == "Be brief."
    assert s.chat.reference["instructions"] is True and s.chat.reference["transcript"] is False
    assert s.chat.reference["plot_essentials"] is True  # parts not set keep the built-in


def test_saved_documents_keep_their_own_values(tmp_path):
    s, _ = full(tmp_path)
    s.configure(model="alpha-7b")
    s.new_tale("Kept")
    s.update_context({"instructions": "Mine."}, guard=s.view()["tale"]["guard"])
    s.save_tale("Kept")
    s.user_settings.set("new_tale_instructions", "Settings' text.")
    s.open_tale("Kept")
    assert s.tale.context.instructions == "Mine."


def test_size_defaults_come_from_settings_and_a_preset_still_wins(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"version": 1, "values": {
        "default_context_size": 16384, "default_max_output_no_thinking": 700,
        "default_max_output_thinking": 6000}}), encoding="utf-8")
    s, _ = full(tmp_path, presets=True)  # settings.json beside app_state.json
    s.configure(model="no-preset-model")
    s.new_tale("Sizes")
    assert s.context_size == 16384  # the Settings default
    assert s._default_max() == 700  # thinking off, no preset
    s.configure(model=DEEPSEEK)  # deepseek-v4: max_output 4096, no max_output_no_thinking
    assert s.max_tokens == 700
    s.set_thinking(True)
    assert s.max_tokens == 4096  # the preset's max_output wins over Settings' 6,000


def test_a_fixed_default_model_applies_to_new_documents(tmp_path):
    s, _ = full(tmp_path, profiles=(PROFILE, OTHER))
    s.configure(model="alpha-7b")
    s.user_settings.set("default_model", {"connection": "other", "model": "beta-70b"})
    s.new_tale("Fixed")
    assert (s.connection_id, s.model) == ("other", "beta-70b")
    s.new_chat()
    assert (s.connection_id, s.model) == ("other", "beta-70b")
    s.user_settings.set("default_model", {"connection": "gone", "model": "x"})
    s.new_tale("Kept model")
    assert s.model == "beta-70b" and "not configured" in s.open_note


# --------------------------------------------------------------------------- #
# One-off requests: their own model, thinking and effort
# --------------------------------------------------------------------------- #

def chronicle_played(tmp_path):
    s, fakes = full(tmp_path, presets=True, profiles=(PROFILE, OTHER))
    s.configure(model=DEEPSEEK, context_size=32768, max_tokens=1024)
    s.new_chronicle("Deli")
    s.configure(model=DEEPSEEK, context_size=32768, max_tokens=1024)
    s.set_scene_tab("play")
    run(collect(s.generate("send", "I open the deli.")))
    return s, fakes


def end_scene(s, **kw):
    return run(collect(s.generate("end_scene", **kw)))


def test_by_default_a_one_off_request_runs_on_the_top_bar(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    info = s.request_run_info("end_scene")
    assert info["source"] == "top_bar" and info["model"] == DEEPSEEK and info["connection"] == "local"
    assert info["max_output"] == 1024 and info["thinking"] is False
    fakes["local"].scripts.append([chunk(END_REPLY, finish="stop")])
    events = end_scene(s)
    rec = s.last_record
    assert rec["model"] == DEEPSEEK and rec["connection"] == "local" and rec["settings_source"] == "top_bar"
    assert events[0]["run"]["source"] == "top_bar"


def test_a_fixed_model_from_settings(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    s.save_request_default("end_scene", {"model": {"connection": "other", "model": GLM}})
    info = s.request_run_info("end_scene")
    assert info["source"] == "request_default" and info["preset"] == "glm-5.3"
    assert info["thinking"] is True  # GLM's preset locks thinking on in chat mode
    assert info["max_output"] == 8192  # the preset's, not the top bar's 1,024
    fakes["other"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s)
    rec = s.last_record
    assert rec["connection"] == "other" and rec["model"] == GLM and rec["settings_source"] == "request_default"
    assert fakes["other"].requests and len(fakes["local"].requests) == 1  # only the story turn went to the top bar's
    assert (s.connection_id, s.model, s.max_tokens) == ("local", DEEPSEEK, 1024)  # the top bar is unchanged


def test_thinking_and_effort_overrides(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    s.save_request_default("end_scene", {"model": {"connection": "other", "model": GLM}, "thinking": "off",
                                         "effort": "high"})
    info = s.request_run_info("end_scene")
    assert info["thinking"] is True and "thinking is on" in info["notes"][0]  # locked on in chat mode
    assert info["effort"] == "high"
    info = s.request_run_info("end_scene", {"effort": "max"})
    assert info["source"] == "this_request" and info["effort"] == "max"
    fakes["other"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s, run={"effort": "max"})
    assert fakes["other"].requests[-1]["chat_template_kwargs"]["reasoning_effort"] == "max"
    assert s.last_record["effort"] == "max"
    # A preset that can switch thinking: off for this request.
    s.configure(model="no-preset-model")
    info = s.request_run_info("end_scene", {"model": {"connection": "local", "model": DEEPSEEK}, "thinking": "on"})
    assert info["thinking"] is True and info["max_output"] == 4096  # deepseek-v4's max_output
    info = s.request_run_info("end_scene", {"model": "top_bar", "effort": "high"})
    assert info["model"] == "no-preset-model" and info["effort"] is None and "not one of" in info["notes"][0]


def test_a_context_cap_from_the_fixed_model(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    s._models["other"] = [{"id": GLM, "context_length": 16000}]
    s.save_request_default("end_scene", {"model": {"connection": "other", "model": GLM}})
    info = s.request_run_info("end_scene")
    assert info["context_size"] == 16000 and "capped" in info["notes"][-1]
    fakes["other"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s)
    assert s.last_record["prompt"]["budget"] <= 16000


def test_a_missing_connection_sends_nothing_and_offers_the_top_bar(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    s.user_settings.set("request.end_scene.model", {"connection": "gone", "model": GLM})
    info = s.request_run_info("end_scene")
    assert "not configured" in info["error"]
    sent = len(fakes["local"].requests)
    with pytest.raises(SessionError, match="Use the top bar"):
        end_scene(s)
    assert len(fakes["local"].requests) == sent and not fakes["other"].requests
    fakes["local"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s, run={"model": "top_bar"})  # Use the top bar, for this request
    assert s.last_record["settings_source"] == "this_request" and s.last_record["model"] == DEEPSEEK


def test_a_connection_without_its_key_is_reported(tmp_path, monkeypatch):
    keyed = ConnectionProfile("keyed", "Keyed", "https://example.invalid/v1", "TALE_TEST_KEY")
    monkeypatch.delenv("TALE_TEST_KEY", raising=False)
    s, _ = full(tmp_path, profiles=(PROFILE, keyed))
    s.configure(model="alpha-7b")
    s.user_settings.set("request.summarize.model", {"connection": "keyed", "model": GLM})
    assert "no API key" in s.request_run_info("summarize")["error"]


def test_the_settings_source_in_the_inspector(tmp_path):
    s, fakes = chronicle_played(tmp_path)
    s.save_request_default("end_scene", {"model": {"connection": "other", "model": GLM}})
    fakes["local"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s, run={"model": "top_bar"})
    assert s.last_record["settings_source"] == "this_request" and s.last_record["connection"] == "local"
    fakes["other"].scripts.append([chunk(END_REPLY, finish="stop")])
    end_scene(s, run={"model": {"connection": "other", "model": GLM}})  # the same as saved
    assert s.last_record["settings_source"] == "request_default"
    run(collect(s.generate("send", "More.")))  # a story turn: no settings_source
    assert "settings_source" not in s.last_record


def test_log_retention_comes_from_settings_and_applies_now(tmp_path):
    from datetime import date, timedelta

    from tale_buffet.logs import GenerationLog
    log = GenerationLog(tmp_path / "logs")
    old = tmp_path / "logs" / "T" / f"{(date.today() - timedelta(days=10)).isoformat()}.jsonl"
    old.parent.mkdir(parents=True)
    old.write_text("{}\n", encoding="utf-8")
    (tmp_path / "settings.json").write_text(json.dumps({"version": 1, "values": {"log_keep_days": 20}}), encoding="utf-8")
    s = Session([PROFILE], client_factory=lambda p: FakeClient(p), log=log, app_state=AppState(tmp_path / "app_state.json"))
    assert log.keep_days == 20 and s.view()["logging"]["keep_days"] == 20
    s.set_setting("log_keep_days", 7)  # shorter: the old day file goes at once
    assert log.keep_days == 7 and not old.exists()
    with pytest.raises(SessionError, match="at least"):
        s.set_setting("log_keep_days", 0)


def test_creator_guide_examples_becomes_creator_guide(tmp_path):
    """2026-12-04: `creator_guide_examples` (bool) → `creator_guide`; false keeps the guide without examples."""
    for stored, expected in ((False, "full_no_examples"), (True, "brief"), (None, "brief")):
        path = tmp_path / f"settings-{stored}.json"
        values = {"continue_nudge": "[Go on.]"}
        if stored is not None:
            values["creator_guide_examples"] = stored
        path.write_text(json.dumps({"version": 1, "values": values}), encoding="utf-8")
        for _ in range(2):  # idempotent: a second load (after a save) gives the same
            s = Settings(path)
            assert s["creator_guide"] == expected and s.notes == []
            assert "creator_guide_examples" not in s.raw
            s.set("continue_nudge", "[Go on, please.]")  # a save writes the migrated keys
            data = json.loads(path.read_text(encoding="utf-8"))["values"]
            assert "creator_guide_examples" not in data
            assert data.get("creator_guide") == (expected if expected != "brief" else None)
    s = Settings(tmp_path / "settings-False.json")
    s.set("creator_guide", "full")
    assert Settings(tmp_path / "settings-False.json")["creator_guide"] == "full"
    with pytest.raises(SettingsError):
        s.set("creator_guide", "half")


def test_prompt_sized_settings_are_multiline():
    """Only prompt-sized texts start taller in Settings (section 13, the look); labels stay small."""
    from tale_buffet.settings import PROMPT_SIZED, REGISTRY
    for key in PROMPT_SIZED:
        assert REGISTRY[key].type in ("text", "template") and REGISTRY[key].to_dict()["multiline"] is True
    for key in ("label_instructions", "transcript_player", "begin_nudge", "pov_line_first"):
        assert "multiline" not in REGISTRY[key].to_dict()


def test_text_sizes_default_to_zero_and_reach_the_page(tmp_path):
    # Two text size settings, UI and story text (docs/plans/2026-12-15-ui-fixes.md, §21).
    for key in ("ui_text_size", "story_text_size"):
        setting = REGISTRY[key]
        assert (setting.tab, setting.group, setting.type, setting.default) == ("general", "Appearance", "choice", 0)
        assert setting.choices == (0, 1, 2)
        assert check(setting, 2) == 2
        for bad in (3, -1, "1", True, 1.0, None):
            with pytest.raises(SettingsError):
                check(setting, bad)
    s = Session([PROFILE], client_factory=lambda p: FakeClient(p), app_state=AppState(tmp_path / "app_state.json"))
    assert (s.view()["ui_text_size"], s.view()["story_text_size"]) == (0, 0)
    s.user_settings.set("story_text_size", 2)
    assert (s.view()["ui_text_size"], s.view()["story_text_size"]) == (0, 2)


def test_an_unknown_text_size_in_the_file_falls_back_to_the_default(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"version": 1, "values": {"ui_text_size": 5, "story_text_size": 1}}), encoding="utf-8")
    s = Settings(path)
    assert s["ui_text_size"] == 0 and s["story_text_size"] == 1
    assert any("ui_text_size" in n for n in s.notes)


def test_world_info_is_called_lore_in_settings_labels_only():
    """2026-12-15: the group and labels say Lore; keys and the model-facing defaults do not change."""
    from tale_buffet.settings import REGISTRY
    lore = sorted(k for k, r in REGISTRY.items() if r.group == "Lore")
    assert lore == ["wi_include_title", "wi_scan_depth", "wi_title_template", "wi_whole_word"]
    assert not any(r.group == "World Info" or "World Info" in r.label or "World Info" in r.help for r in REGISTRY.values())
    assert REGISTRY["label_world_info"].default == "## REFERENCE: WORLD INFO"  # sent as written
    assert REGISTRY["label_world_info"].label == "Story label: Lore (world_info)"
    assert (REGISTRY["wi_scan_depth"].default, REGISTRY["wi_whole_word"].default, REGISTRY["wi_include_title"].default) == (4, True, False)
