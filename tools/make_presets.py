"""Make the built-in finetune presets from their family preset (section 8,
docs/plans/2026-12-04-presets.md).

A finetune preset is a full copy of its family preset (there is no inheritance
in the file format) with only the fields in OVERRIDES changed: match, sampling,
notes, and sometimes the thinking default. Generating them keeps their template
and thinking parts identical to the family's.

    python tools/make_presets.py           write the generated presets
    python tools/make_presets.py --check   change nothing; exit 1 if a file is out of date

Each generated file keeps the `status` / `verified_on` it already has (the user
sets them after checking a preset on a real server); a new one starts as
"model_card". The hand-made presets of a family (HAND_MADE) are not written:
the script reports where their non-sampling parts differ from the family's.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tale_buffet.files import atomic_write_json  # noqa: E402
from tale_buffet.presets import validate_preset  # noqa: E402

PRESETS = ROOT / "presets"

FAMILY_NOTE = " Template and thinking: the {family} family preset (see its notes), copied by tools/make_presets.py."

# family id -> generated presets: {id: {match, sampling, notes, reasoning (merged), ...}}
STYLETUNE_SAMPLING = {"temperature": 1.0, "top_p": 1, "top_k": 0, "min_p": 0.10}
STYLETUNE_CARD = ("Card: temperature 1.0, min_p 0.10, and the DRY sampler, which Tale Buffet does not send (advanced "
                  "samplers are a non-goal): set DRY in the backend where it supports it. For local GGUFs, check that "
                  "the file has 834 tensors (the extra lm_head).")

OVERRIDES: dict[str, dict[str, dict[str, Any]]] = {
    "gemma-4": {
        # Before gemma-4-styletune in the match order (2026-12-18): only this model, not the other StyleTunes.
        "gemma-4-styletune-31b": {
            "match": ["(?i)^Gryphe/Gemma-4-31B-StyleTune$"],
            "sampling": STYLETUNE_SAMPLING,
            "reasoning": {"default_thinking": False},
            "notes": "Gryphe/Gemma-4-31B-StyleTune. Featherless strips this model's thinking markers, so its "
                     "reasoning arrives inside the reply. Thinking is off by default; turned on, replies are flagged "
                     "and not split. Other StyleTune versions are not affected (gemma-4-styletune). " + STYLETUNE_CARD,
        },
        "gemma-4-styletune": {
            "match": ["(?i)Gemma-4-(31B|26B-A4B)-StyleTune"],
            "sampling": STYLETUNE_SAMPLING,
            "notes": "Gemma-4 StyleTune (Gryphe). " + STYLETUNE_CARD,
        },
        "pantheon-reasoning": {
            "match": ["(?i)Pantheon-Reasoning-(31B|26B-A4B)"],
            "sampling": {"temperature": 1.0, "top_p": 1, "top_k": 0, "min_p": 0.05, "repetition_penalty": 1.0},
            "reasoning": {"default_thinking": True},
            "notes": "Pantheon-Reasoning 31B / 26B-A4B 1.1. Card: temperature 1.0, min_p 0.05, repetition penalty "
                     "1.0. Trained with thinking on every turn, so thinking starts on. The author recommends no "
                     "system prompt and no character-name prefixes; Tale Buffet always sends its system message "
                     "(test whether that matters).",
        },
        "equinox": {
            "match": ["(?i)Equinox-31B"],
            "sampling": {"temperature": 0.8, "top_p": 1, "top_k": 0, "min_p": 0.025, "repetition_penalty": 1.05},
            "notes": "Equinox-31B (an SFT of Gemma 4 31B Instruct). Card: temperature 0.8, min_p 0.025, repetition "
                     "penalty 1.05. The card says nothing about thinking.",
        },
        "erebus-rp-engine": {
            "match": ["(?i)Erebus-RP-Engine-(31B|26B-A4B)"],
            "sampling": {"temperature": 0.8, "top_p": 0.95, "top_k": 100, "repetition_penalty": 1.12},
            "notes": "Erebus RP Engine 31B / 26B-A4B. Card: temperature 0.8, top_p 0.95, top_k 100, repetition "
                     "penalty 1.12; 'use Gemma 4 chat template'. The card says nothing about thinking.",
        },
        "artemis-v1.2": {
            "match": ["(?i)Artemis-31B-v1.2"],
            "sampling": {"temperature": 1.1, "top_p": 1, "top_k": 0, "min_p": 0.045, "repetition_penalty": 1.02},
            "notes": "Artemis-31B-v1.2. Samplers: temperature 1.1, min_p 0.045, repetition penalty 1.02.",
        },
    },
}

# Hand-made presets of a family: reported on, never written. Each lists the
# fields it differs in on purpose (not reported as drift).
HAND_MADE: dict[str, dict[str, set[str]]] = {
    "gemma-4": {
        "split-untied": set(),
        "wicked-stuff": set(),
        "wicked-tutu": {"reasoning", "chat_mode"},  # Wicked-Tutu-31B and -v2.0: reasoning disabled (2026-12-18)
        "wicked-tutu-final": set(),
    },
}

# Fields that may differ between a family and its finetunes.
OWN_FIELDS = {"id", "match", "notes", "status", "verified_on", "sampling", "based_on_builtin"}


def _read(directory: Path, pid: str) -> dict[str, Any] | None:
    path = directory / f"{pid}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def build(directory: Path = PRESETS) -> dict[str, dict[str, Any]]:
    """The generated presets, by id, from the family files in `directory`."""
    out: dict[str, dict[str, Any]] = {}
    for family_id, overrides in OVERRIDES.items():
        family = _read(directory, family_id)
        if family is None:
            raise SystemExit(f"family preset {family_id}.json not found in {directory}")
        for pid, ov in overrides.items():
            existing = _read(directory, pid) or {}
            p: dict[str, Any] = {"id": pid, "match": list(ov["match"])}
            p["status"] = existing.get("status") or "model_card"
            if existing.get("verified_on"):
                p["verified_on"] = existing["verified_on"]
            p["notes"] = ov["notes"] + FAMILY_NOTE.format(family=family_id)
            p["sampling"] = dict(ov["sampling"])
            for k, v in family.items():
                if k not in OWN_FIELDS:
                    p[k] = copy.deepcopy(v)
            if "reasoning" in ov:
                p["reasoning"] = {**p.get("reasoning", {}), **ov["reasoning"]}
            validate_preset(p)
            out[pid] = p
    return out


def drift(directory: Path = PRESETS) -> list[str]:
    """Where hand-made presets' non-sampling parts differ from their family's."""
    lines = []
    for family_id, presets in HAND_MADE.items():
        family = _read(directory, family_id) or {}
        for pid, own in presets.items():
            p = _read(directory, pid)
            if p is None:
                lines.append(f"{pid}: not found")
                continue
            for k in sorted((set(family) | set(p)) - OWN_FIELDS - own):
                if family.get(k) != p.get(k):
                    lines.append(f"{pid}: {k} differs from {family_id}")
    return lines


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="change nothing; exit 1 if a generated file is out of date")
    ap.add_argument("--dir", default=str(PRESETS), help=argparse.SUPPRESS)
    args = ap.parse_args()
    directory = Path(args.dir)
    stale = []
    for pid, p in build(directory).items():
        if _read(directory, pid) == p:
            continue
        stale.append(pid)
        if not args.check:
            atomic_write_json(directory / f"{pid}.json", p)
    verb = "out of date" if args.check else "written"
    print(f"{verb}: {', '.join(stale)}" if stale else "generated presets are up to date")
    for line in drift(directory):
        print(f"hand-made: {line}")
    return 1 if args.check and stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
