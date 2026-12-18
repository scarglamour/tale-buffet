"""The built-in presets for the 1.0 model list (docs/plans/2026-12-04-presets.md):
every listed model id resolves to the intended preset, and the generated
finetune presets are up to date with their family preset."""

import importlib.util
import json
import shutil
from pathlib import Path

import pytest

from tale_buffet.presets import PresetStore, default_max_output, match_preset, request_fields, thinking_state
from tale_buffet.thinking import ThinkingConfig

ROOT = Path(__file__).resolve().parent.parent
BUILTIN = ROOT / "presets"

_spec = importlib.util.spec_from_file_location("make_presets", ROOT / "tools" / "make_presets.py")
make_presets = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_presets)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    s = PresetStore(tmp_path_factory.mktemp("user_presets"), builtin=BUILTIN)
    assert s.errors == {}
    return s


CASES = {
    # base models
    "ConicCat/Gleam-30B": "muse-glimmer",
    "meta/Muse-Glimmer-30B": "muse-glimmer",
    "deepseek-ai/DeepSeek-V3.2": "deepseek-v3.2",
    "deepseek-ai/DeepSeek-V4-Pro-0813": "deepseek-v4",
    "moonshotai/Kimi-K3.1-Pro": "kimi-k3.1",
    "zai-org/GLM-5.3": "glm-5.3",
    "zai-org/GLM-5.2": "glm-5.3",
    # Gemma 4: finetunes with their own preset
    "Gryphe/Gemma-4-31B-StyleTune": "gemma-4-styletune-31b",  # thinking off, markers stripped (2026-12-18)
    "densenet/Gemma-4-31B-StyleTune-heretic-ara": "gemma-4-styletune",
    "Gryphe/Gemma-4-26B-A4B-StyleTune": "gemma-4-styletune",
    "someone/Pantheon-Reasoning-31B-1.1": "pantheon-reasoning",
    "someone/Pantheon-Reasoning-26B-A4B-1.1": "pantheon-reasoning",
    "someone/Equinox-31B": "equinox",
    "someone/Erebus-RP-Engine-31B": "erebus-rp-engine",
    "Naphula/Erebus-RP-Engine-26B-A4B": "erebus-rp-engine",
    "someone/Artemis-31B-v1.2": "artemis-v1.2",
    "someone/Split-Untied-31B": "split-untied",
    "someone/Wicked-Stuff-26B-A4B": "wicked-stuff",
    "someone/Wicked-Tutu-31B": "wicked-tutu",  # reasoning disabled (2026-12-18)
    "someone/Wicked-Tutu-31B-v2.0": "wicked-tutu",
    "someone/Wicked-Tutu-31B-Final": "wicked-tutu-final",
    # Gemma 4: the family preset
    "google/gemma-4-31B-it": "gemma-4",
    "google/gemma-4-26B-A4B-it": "gemma-4",
    "Ateron/Gemma-4-Writers-31B-V2": "gemma-4",
    "ReadyArt/gemma-4-31B-it-scotoma-2": "gemma-4",
    "Nimbz/Versipellis-31B": "gemma-4",
    "someone/Artemis-31B-v1.1": "gemma-4",
    "someone/Split-31B": "gemma-4",
    "someone/Glittering-Inferno-31B": "gemma-4",
    "someone/Luminescent-Void-31B": "gemma-4",
    "someone/Lunar-Trace-31B": "gemma-4",
    "someone/Starless-Seraph-31B": "gemma-4",
    "someone/Twilight-Embrace-31B": "gemma-4",
    "someone/Aura-Prototype-26B-A4B": "gemma-4",
    "someone/Schattenblume-31B": "gemma-4",
    "someone/Dark-Scarlett-v2.0-31B": "gemma-4",
    "someone/Serenity-31B": "gemma-4",
    "someone/Vesper-31B": "gemma-4",
    "someone/Glistening-Gem-31B": "gemma-4",
    "someone/Boulesis-v2.1-26B-A4B": "gemma-4",
    "someone/Scarlet-Shadow-31B": "gemma-4",
    "someone/G4-31B-Musica": "gemma-4",
    # not covered
    "deepseek-ai/DeepSeek-V3.2-Speciale": None,
    "meta-llama/Llama-3.3-70B-Instruct": None,
}


@pytest.mark.parametrize("model, expected", CASES.items())
def test_model_resolves_to_its_preset(store, model, expected):
    assert match_preset(model, store.presets).id == expected


def test_family_preset_comes_last(store):
    assert store.presets[-1]["id"] == "gemma-4"


def test_new_presets_start_from_the_model_card(store):
    for pid in ("deepseek-v3.2", "kimi-k3.1", "muse-glimmer", "gemma-4-styletune", "gemma-4-styletune-31b",
                "pantheon-reasoning",
                "equinox", "erebus-rp-engine"):
        assert store.get(pid)["status"] == "model_card", pid


def test_kimi_sends_top_level_effort_and_always_thinks(store):
    kimi = store.get("kimi-k3.1")
    assert thinking_state(kimi, False, "chat") == (True, False)
    assert request_fields(kimi, thinking=True) == {"temperature": 1.0, "top_p": 0.95, "reasoning_effort": "high"}


def test_muse_glimmer_effort_is_a_template_argument(store):
    body = request_fields(store.get("muse-glimmer"), thinking=True, effort="xhigh")
    assert body["chat_template_kwargs"] == {"reasoning_strength": "xhigh"}


def test_wicked_tutu_reasons_only_in_its_final_version(store):
    assert thinking_state(store.get("wicked-tutu"), True, "chat") == (False, False)
    assert ThinkingConfig.from_preset(store.get("wicked-tutu")) == ThinkingConfig(None, None, (), "never")
    off = {**store.get("wicked-tutu")["sampling"], "chat_template_kwargs": {"enable_thinking": False}}
    assert request_fields(store.get("wicked-tutu"), thinking=True) == off  # as tested: always off
    assert thinking_state(store.get("wicked-tutu-final"), True, "chat") == (True, True)


def test_the_gryphe_31b_styletune_starts_with_thinking_off_and_says_why(store):
    p = store.get("gemma-4-styletune-31b")
    assert thinking_state(p, None, "chat") == (False, True)
    assert thinking_state(p, True, "chat") == (True, True)  # it can still be turned on
    assert "strips this model's thinking markers" in p["notes"]


def test_deepseek_presets_default_to_4096(store):
    for pid in ("deepseek-v3.2", "deepseek-v4"):
        assert store.get(pid)["max_output"] == 4096, pid
        assert default_max_output(store.get(pid), False) == 512, pid


def test_pantheon_starts_with_thinking_on(store):
    assert thinking_state(store.get("pantheon-reasoning"), None, "chat") == (True, True)


# --------------------------------------------------------------------------- #
# tools/make_presets.py
# --------------------------------------------------------------------------- #


def test_regenerating_changes_nothing():
    for pid, p in make_presets.build(BUILTIN).items():
        on_disk = json.loads((BUILTIN / f"{pid}.json").read_text(encoding="utf-8"))
        assert on_disk == p, f"{pid}.json is out of date: run python tools/make_presets.py"


def test_generated_presets_share_the_family_template(store):
    family = store.get("gemma-4")
    for pid in make_presets.OVERRIDES["gemma-4"]:
        p = store.get(pid)
        assert p["text_mode"] == family["text_mode"] and p["chat_mode"] == family["chat_mode"], pid
        r = {**p["reasoning"], "default_thinking": family["reasoning"]["default_thinking"]}
        assert r == family["reasoning"], pid


def test_regenerating_keeps_a_verified_status(tmp_path):
    d = shutil.copytree(BUILTIN, tmp_path / "presets")
    eq = json.loads((d / "equinox.json").read_text(encoding="utf-8"))
    eq.update(status="verified", verified_on="2026-12-05")
    (d / "equinox.json").write_text(json.dumps(eq), encoding="utf-8")
    out = make_presets.build(d)["equinox"]
    assert (out["status"], out["verified_on"]) == ("verified", "2026-12-05")


def test_drift_report_names_differing_hand_made_parts(tmp_path):
    d = shutil.copytree(BUILTIN, tmp_path / "presets")
    w = json.loads((d / "wicked-tutu.json").read_text(encoding="utf-8"))
    w["max_output"] = 2048
    (d / "wicked-tutu.json").write_text(json.dumps(w), encoding="utf-8")
    assert "wicked-tutu: max_output differs from gemma-4" in make_presets.drift(d)
