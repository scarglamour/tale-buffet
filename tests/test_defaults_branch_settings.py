"""Context / Max output defaults and top bar settings per named branch (2026-11-21).

Plan: docs/plans/2026-11-21-defaults-and-branch-settings.md
"""

import json

import pytest

from tale_buffet.tale import Tale
from tale_buffet.config import ConnectionProfile
from tale_buffet.model import ModelError
from tale_buffet.presets import PresetStore, default_context, default_max_output, follow_default
from tale_buffet.session import Session
from tale_buffet.storage import JsonFileStore
from tale_buffet.tree import TreeError

from test_presets import SEED_DIR, copy_seeds
from test_session import FakeClient

LOCAL = ConnectionProfile("local", "Local", "http://localhost:5001/v1")
REMOTE = ConnectionProfile("remote", "Remote", "https://example.invalid/v1")
GLM = "zai-org/GLM-5.3"
DEEPSEEK = "deepseek-ai/DeepSeek-V4-Pro"
GEMMA = "google/gemma-4-31B-it"
NOMAX = "acme/nomax-27b"
PLAIN = "acme/plain-7b"  # no preset matches


def make(tmp_path, model=None):
    folder = copy_seeds(tmp_path / "presets")
    # A thinking model whose preset has no max_output (Gemma 4 without it).
    nomax = json.loads((SEED_DIR / "gemma-4.json").read_text(encoding="utf-8"))
    nomax.update(id="nomax", match=["(?i)nomax"])
    del nomax["max_output"]
    (folder / "nomax.json").write_text(json.dumps(nomax), encoding="utf-8")
    s = Session(
        [LOCAL, REMOTE],
        client_factory=FakeClient,
        store=JsonFileStore(tmp_path / "tales"),
        presets=PresetStore(folder),
    )
    if model:
        s.configure(model=model)
    return s


def report(s, **lengths):
    """Pretend the connection's model list was loaded with these context lengths."""
    s._models[s.connection_id] = [{"id": m, "context_length": n} for m, n in lengths.items()]


def sizes(s):
    return s.context_size, s.max_tokens


# --------------------------------------------------------------------------- #
# default_context / default_max_output
# --------------------------------------------------------------------------- #


def test_default_context_and_max_output():
    store = PresetStore(SEED_DIR)
    glm = store.get("glm-5.3")
    deepseek = store.get("deepseek-v4")
    gemma = {k: v for k, v in store.get("gemma-4").items() if k != "max_output"}
    assert default_context(131072) == default_context(None) == 32768
    assert default_context(16384) == 16384
    assert default_max_output(None, False) == 512 and default_max_output(None, True) == 4096
    assert default_max_output(glm, False) == default_max_output(glm, True) == 8192
    assert default_max_output(gemma, False) == 512 and default_max_output(gemma, True) == 4096
    # A preset's max_output is the thinking-on default only (2026-11-22).
    assert default_max_output(deepseek, True) == 4096 and default_max_output(deepseek, False) == 512
    assert default_max_output(store.get("gemma-4"), False) == 512


def test_a_new_session_starts_with_the_defaults(tmp_path):
    s = make(tmp_path)
    assert sizes(s) == (32768, 512)
    s.configure(model=PLAIN)  # the fallback has no max_output
    assert sizes(s) == (32768, 512)
    s.configure(model=GLM)
    assert sizes(s) == (32768, 8192)
    s.configure(model=DEEPSEEK)
    assert s.max_tokens == 512  # its max_output (4096) is the thinking-on default; thinking starts off
    s.set_thinking(True)
    assert s.max_tokens == 4096


# --------------------------------------------------------------------------- #
# A default follows; a value the user set stays
# --------------------------------------------------------------------------- #


def test_thinking_toggle_moves_a_default_max_output(tmp_path):
    s = make(tmp_path, NOMAX)  # no max_output, thinking off by default
    assert s.max_tokens == 512
    s.set_thinking(True)
    assert s.max_tokens == 4096
    s.set_thinking(False)
    assert s.max_tokens == 512
    s.configure(max_tokens=2048)
    s.set_thinking(True)
    assert s.max_tokens == 2048
    s.set_thinking(False)
    assert s.max_tokens == 2048


def test_thinking_toggle_switches_a_preset_max_output(tmp_path):
    s = make(tmp_path, DEEPSEEK)
    s.set_thinking(True)
    assert s.max_tokens == 4096
    s.set_thinking(False)
    assert s.max_tokens == 512
    s.set_thinking(True)
    assert s.max_tokens == 4096


def test_thinking_toggle_keeps_a_preset_max_output(tmp_path):
    s = make(tmp_path, GLM)
    s.configure(mode="text")  # GLM's thinking can be switched off in text mode only
    s.set_thinking(False)
    assert s.max_tokens == 8192
    s.set_thinking(True)
    assert s.max_tokens == 8192


def test_follow_default_decision():
    # The default for the state being left moves to the new state's default; any other value stays.
    assert follow_default(4096, 4096, 512) == 512  # thinking on -> off, DeepSeek's 4,096
    assert follow_default(512, 512, 4096) == 4096
    assert follow_default(2048, 4096, 512) == 2048  # a value the user set
    assert follow_default(4096, 8192, 512) == 4096  # 4,096 is not the default of a preset that says 8,192


def test_preset_switch_moves_max_output_to_the_new_default(tmp_path):
    s = make(tmp_path, GLM)
    assert s.max_tokens == 8192
    s.configure(model=DEEPSEEK)  # GLM's default left behind: DeepSeek's (thinking starts off)
    assert s.max_tokens == 512
    s.set_thinking(True)
    assert s.max_tokens == 4096
    s.set_thinking(False)
    assert s.max_tokens == 512
    s.set_thinking(True)
    s.set_preset_override("glm-5.3")
    assert s.max_tokens == 8192


def test_a_restored_value_that_equals_the_default_follows_the_toggle(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    s.configure(model=DEEPSEEK)
    s.set_thinking(True)
    ids = branch_ids(s)
    s.switch_branch(ids["Main"])
    s.switch_branch(ids["B"])  # 4,096 comes back from the branch's settings
    assert (s.max_tokens, s.thinking_requested) == (4096, True)
    s.set_thinking(False)
    assert s.max_tokens == 512


def test_saving_the_active_preset_moves_its_old_default(tmp_path):
    # 2026-12-18: re-applying a saved preset compared with Settings' defaults
    # (4,096 / 512), so a preset's own default (here 8,192) stayed as if set.
    s = make(tmp_path, GLM)
    assert s.max_tokens == 8192
    glm = s.presets.get("glm-5.3")
    s.save_preset({**glm, "max_output": 10000}, replace_id="glm-5.3")
    assert s.max_tokens == 10000
    s.configure(max_tokens=3000)
    s.save_preset({**s.presets.get("glm-5.3"), "max_output": 12000}, replace_id="glm-5.3")
    assert s.max_tokens == 3000  # a value the user set stays
    s.configure(max_tokens=12000)
    s.delete_preset("glm-5.3")  # no built-ins here: the preset is gone, no preset matches
    assert s.active_preset().preset is None and s.max_tokens == 512


def test_model_change_moves_a_default_context(tmp_path):
    s = make(tmp_path)
    report(s, **{"small/m": 16384, "big/m": 200000, PLAIN: None})
    s.configure(model=PLAIN)
    assert s.context_size == 32768
    s.configure(model="small/m")
    assert s.context_size == 16384
    s.configure(model="big/m")
    assert s.context_size == 32768
    s.configure(context_size=65536)
    s.configure(model="small/m")
    assert s.context_size == 65536


def test_preset_change_moves_a_default_max_output_only(tmp_path):
    s = make(tmp_path, NOMAX)
    assert s.max_tokens == 512
    s.configure(model=GLM)
    assert s.max_tokens == 8192
    s.configure(model=NOMAX)
    assert s.max_tokens == 512  # 8192 was GLM's default: it follows
    s.configure(max_tokens=3000)
    s.configure(model=GLM)
    assert s.max_tokens == 3000
    s.configure(model=DEEPSEEK)
    assert s.max_tokens == 3000


def test_saved_values_win(tmp_path):
    s = make(tmp_path)
    tale = Tale(title="Saved")
    tale.settings_override = {"connection": "local", "model": GEMMA, "max_output": 1000, "thinking": True}
    s.store.save("Saved", tale)
    s.open_tale("Saved")
    assert s.max_tokens == 1000 and s.thinking_requested is True
    s.set_thinking(False)
    assert s.max_tokens == 1000


# --------------------------------------------------------------------------- #
# Settings per named branch
# --------------------------------------------------------------------------- #


def story(s, *texts):
    for t in texts:
        s.doc.tree.append("user", t, origin="input")
    s._changed()


def branch_ids(s):
    return {b["name"]: b["id"] for b in s.tale.tree.branches}


def test_new_branches_start_with_the_current_settings(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    main, b = s.tale.tree.branches
    assert main["name"] == "Main"
    assert main["settings"] == b["settings"] == {
        "preset": None, "connection": "local", "model": GLM, "mode": None,
        "context_size": 32768, "max_output": 8192, "thinking": None, "effort": None,
    }
    assert main["settings"] is not b["settings"]


def test_each_branch_restores_its_own_settings(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    s.configure(connection="remote", model=DEEPSEEK, context_size=65536)
    s.set_thinking(True)
    ids = branch_ids(s)

    s.switch_branch(ids["Main"])
    assert (s.connection_id, s.model, s.context_size, s.max_tokens) == ("local", GLM, 32768, 8192)
    assert s.thinking_requested is None and s.effort is None
    assert s.tale.settings_override["model"] == GLM  # the "last used" layer follows

    s.switch_branch(ids["B"])
    assert (s.connection_id, s.model, s.context_size, s.max_tokens) == ("remote", DEEPSEEK, 65536, 4096)
    assert s.thinking_requested is True


def test_a_preset_chosen_on_one_branch_stays_there(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    s.set_preset_override("deepseek-v4")
    assert s.active_preset().id == "deepseek-v4"
    s.switch_branch(branch_ids(s)["Main"])
    assert s.active_preset().id == "glm-5.3" and "preset" not in s.tale.settings_override
    s.switch_branch(branch_ids(s)["B"])
    assert s.active_preset().id == "deepseek-v4"


def test_a_branch_without_settings_gets_the_tales(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    for b in s.tale.tree.branches:  # as in a file saved before branch settings
        b.pop("settings")
    s.configure(model=DEEPSEEK, context_size=20000)
    s.switch_branch(branch_ids(s)["Main"])
    assert (s.model, s.context_size) == (DEEPSEEK, 20000)
    assert s.tale.tree.active_branch_data()["settings"]["model"] == DEEPSEEK


def test_removing_a_branch_drops_its_settings(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    s.delete_branch(branch_ids(s)["B"])
    assert [b["name"] for b in s.tale.tree.branches] == ["Main"]
    assert "B" not in json.dumps(s.tale.to_dict()["tree"]["branches"])


def test_no_active_branch_uses_settings_override_alone(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    s.tale.tree.active_branch = None
    s.configure(model=DEEPSEEK)
    assert all(b["settings"]["model"] == GLM for b in s.tale.tree.branches)
    assert s.tale.settings_override["model"] == DEEPSEEK


def test_an_tale_without_branches_is_written_unchanged(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    path = tmp_path / "tales" / f"{s.tale_name}.json"
    before = path.read_bytes()
    assert "branches" not in json.loads(before)["tree"]
    s.open_tale(s.tale_name)
    s.configure(model=GLM)  # nothing changes
    assert path.read_bytes() == before


def test_opening_an_tale_restores_its_active_branchs_settings(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    s.configure(model=DEEPSEEK, context_size=20000)
    name = s.tale_name
    data = json.loads((tmp_path / "tales" / f"{name}.json").read_text(encoding="utf-8"))
    data["settings_override"]["model"] = GEMMA  # the tale layer says something else
    data["settings_override"]["context_size"] = 9999
    (tmp_path / "tales" / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")

    t = make(tmp_path)
    t.open_tale(name)
    assert (t.model, t.context_size, t.max_tokens) == (DEEPSEEK, 20000, 512)


def test_branch_settings_survive_save_and_duplicate(tmp_path):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    copy = Tale.from_dict(json.loads(json.dumps(s.tale.to_dict())))
    assert [b.get("settings") for b in copy.tree.branches] == [b.get("settings") for b in s.tale.tree.branches]


@pytest.mark.parametrize("bad", [
    "fast", {"context_size": "big"}, {"context_size": 0}, {"thinking": "yes"}, {"mode": "both"}, {"model": 5},
])
def test_malformed_branch_settings_are_reported(tmp_path, bad):
    s = make(tmp_path, GLM)
    story(s, "one")
    s.new_branch("B")
    data = s.tale.to_dict()
    data["tree"]["branches"][1]["settings"] = bad
    with pytest.raises((TreeError, ModelError), match="settings"):
        Tale.from_dict(data)


# --------------------------------------------------------------------------- #
# Chats
# --------------------------------------------------------------------------- #


def test_a_new_chat_gets_the_defaults_and_a_saved_one_keeps_its_values(tmp_path):
    s = Session([LOCAL], client_factory=FakeClient, presets=PresetStore(copy_seeds(tmp_path / "presets")),
                chat_store=JsonFileStore(tmp_path / "chats"))
    s.set_view("chat")
    assert sizes(s) == (32768, 512)
    s.configure(model=GEMMA, context_size=12345, max_tokens=777)
    assert sizes(s) == (12345, 777)


# --------------------------------------------------------------------------- #
# Context above the model's reported length: marked, never clamped (2026-11-27)
# --------------------------------------------------------------------------- #


def test_context_above_the_reported_length_is_marked_not_clamped(tmp_path):
    s = make(tmp_path, model=PLAIN)
    v = s.view()
    assert v["context_reported"] is None and v["context_over"] is False  # unknown: no warning
    report(s, **{PLAIN: 16384})
    s.configure(context_size=16384)
    assert s.view()["context_over"] is False  # equal: none
    s.configure(context_size=65536)
    v = s.view()
    assert v["context_reported"] == 16384 and v["context_over"] is True
    # Nothing is clamped: the budget and the meter use the Context as set.
    assert s.context_size == 65536 and v["meter"]["context_size"] == 65536
    assert v["meter"]["budget"] > 16384
    s.set_view("chat")
    s.configure(context_size=40000)
    assert s.view()["context_over"] is True  # every view's own top bar
