"""Model presets (CLAUDE.md section 8): validation, matching, storage.

A preset is a plain dict in the format of `presets/<id>.json`. This module
validates it, matches presets to a model id by regex (first match in the
preset order wins), and turns the preset's request-side settings into body
fields. No other module may hold model-specific syntax.

Request-side fields beyond the spec's example (all optional):

    reasoning.default_thinking   bool   thinking state when the preset becomes active
    chat_mode.thinking_on        dict   merged into the body when thinking is on
    chat_mode.thinking_off       dict   merged into the body when thinking is off
    chat_mode.system_think_trigger  bool  also put `reasoning.thinking_trigger_in_system`
                                 into the system message in chat mode (default false:
                                 with Chat Completions the server's template inserts the
                                 trigger itself when told to via thinking_on)
    chat_mode.can_disable_thinking  bool  false when the server ignores the "thinking off"
                                 request in chat mode (default true). With the Chat API,
                                 thinking is then always on and the toggle locked
                                 (2026-11-26); `reasoning.can_disable` decides for the
                                 Text API
    reasoning.effort_param       may be a dotted path, e.g. "chat_template_kwargs.reasoning_effort";
                                 used by the `template_kwargs` thinking style only (a
                                 connection's style decides where effort goes, `thinking_body`)
    reasoning.default_effort     str    sent at `effort_param` (and used for the text mode
                                 effort line) when thinking is on and no effort is picked;
                                 one of `effort_values`. Without it nothing is sent and the
                                 server's default applies
    text_mode.effort_header      str    text mode only: rendered right after `bos`, before
                                 the system message, whenever it is set (thinking on or
                                 off). Contains `{effort}` exactly once
    text_mode.effort_labels      dict   effort value -> text substituted for `{effort}`
                                 (values without a label are substituted as-is)
    text_mode.effort_default     str    the effort used when thinking is off or no effort is
                                 picked; required with `effort_header`, one of
                                 `reasoning.effort_values`

Descriptive fields, never sent (2026-12-04):

    status                       str    "verified" or "model_card" (missing reads as
                                 "model_card"): whether the values were checked against a
                                 real server, or only taken from the model card
    verified_on                  str    YYYY-MM-DD; required with status "verified"
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from . import formats
from .files import atomic_write_json

ORDER_FILE = "_order.json"
_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

TOP_KEYS = {"id", "match", "notes", "status", "verified_on", "sampling", "max_output", "max_output_no_thinking",
            "reasoning", "text_mode", "chat_mode", "based_on_builtin", "version"}
STATUSES = ("verified", "model_card")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Bookkeeping, never sent to a model: an edited built-in's hash of the built-in it was copied from,
# and the file's format version (SPEC section 4.5: the user's files say `version: 1`; built-in
# files have none, which reads as 1).
METADATA_KEYS = {"based_on_builtin", "version"}
_HASH_RE = re.compile(r"[0-9a-f]{64}")
SAMPLING_KEYS = {
    "temperature", "top_p", "top_k", "min_p", "repetition_penalty",
    "presence_penalty", "frequency_penalty", "seed",
}
REASONING_KEYS = {
    "supported", "can_disable", "default_thinking", "effort_param", "effort_values", "default_effort",
    "think_open", "think_close", "thinking_trigger_in_system", "implicit_open", "strip_prefixes",
}
TEXT_MODE_KEYS = {
    "bos", "system_open", "system_close", "user_open", "user_close", "assistant_open",
    "assistant_close", "generation_prefix_thinking", "generation_prefix_no_thinking", "stop",
    "effort_header", "effort_labels", "effort_default",
}
CHAT_MODE_KEYS = {
    "extra_body", "thinking_on", "thinking_off", "prefill_thinking", "prefill_no_thinking",
    "system_think_trigger", "can_disable_thinking",
}
# Body fields a preset may not set: the app owns them.
RESERVED_BODY = {"model", "messages", "prompt", "stream", "max_tokens", "max_completion_tokens"}


class PresetError(ValueError):
    pass


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #


def _check_keys(d: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise PresetError(f"{where}: unknown field(s) {', '.join(unknown)}")


def _check_body(d: Any, where: str) -> None:
    if not isinstance(d, dict):
        raise PresetError(f"{where} must be an object")
    bad = sorted(RESERVED_BODY & set(d))
    if bad:
        raise PresetError(f"{where} may not set {', '.join(bad)}")


def validate_preset(p: Any) -> dict[str, Any]:
    """Return a normalized deep copy of the preset, or raise PresetError."""
    if not isinstance(p, dict):
        raise PresetError("a preset must be a JSON object")
    p = copy.deepcopy(p)
    _check_keys(p, TOP_KEYS, "preset")
    try:
        formats.version_of("preset", p)
    except formats.FormatError as e:
        raise PresetError(str(e)) from None
    pid = p.get("id")
    if not isinstance(pid, str) or not _ID_RE.fullmatch(pid):
        raise PresetError("id must be 1-64 chars: lowercase letters, digits, . _ - (starting with a letter or digit)")

    match = p.setdefault("match", [])
    if isinstance(match, str):
        match = p["match"] = [match]
    if not isinstance(match, list) or not all(isinstance(m, str) and m for m in match):
        raise PresetError("match must be a list of regex strings")
    for m in match:
        try:
            re.compile(m)
        except re.error as e:
            raise PresetError(f"match: invalid regex {m!r}: {e}") from None

    if not isinstance(p.setdefault("notes", ""), str):
        raise PresetError("notes must be a string")
    bb = p.get("based_on_builtin")
    if bb is not None and (not isinstance(bb, str) or not _HASH_RE.fullmatch(bb)):
        raise PresetError("based_on_builtin must be a SHA-256 hex digest")
    if "based_on_builtin" in p and bb is None:
        del p["based_on_builtin"]
    _check_status(p)

    sampling = p.setdefault("sampling", {})
    if not isinstance(sampling, dict):
        raise PresetError("sampling must be an object")
    _check_keys(sampling, SAMPLING_KEYS, "sampling")
    for k, v in list(sampling.items()):
        if v is None:
            del sampling[k]  # never send nulls
        elif isinstance(v, bool) or not isinstance(v, (int, float)):
            raise PresetError(f"sampling.{k} must be a number")

    for key in ("max_output", "max_output_no_thinking"):
        mo = p.get(key)
        if mo is not None and (isinstance(mo, bool) or not isinstance(mo, int) or mo <= 0):
            raise PresetError(f"{key} must be a positive integer")

    r = p.setdefault("reasoning", {})
    if not isinstance(r, dict):
        raise PresetError("reasoning must be an object")
    _check_keys(r, REASONING_KEYS, "reasoning")
    for k in ("supported", "can_disable", "default_thinking"):
        if k in r and r[k] is not None and not isinstance(r[k], bool):
            raise PresetError(f"reasoning.{k} must be true or false")
    for k in ("effort_param", "think_open", "think_close", "thinking_trigger_in_system"):
        if r.get(k) is not None and not isinstance(r[k], str):
            raise PresetError(f"reasoning.{k} must be a string or null")
    if r.get("effort_param"):
        root = r["effort_param"].split(".")[0]
        if root in RESERVED_BODY or not all(r["effort_param"].split(".")):
            raise PresetError(f"reasoning.effort_param {r['effort_param']!r} is not allowed")
    ev = r.get("effort_values")
    if ev is not None and (not isinstance(ev, list) or not all(isinstance(v, str) and v for v in ev)):
        raise PresetError("reasoning.effort_values must be a list of strings")
    de = r.get("default_effort")
    if de is not None and (not isinstance(de, str) or de not in (ev or [])):
        raise PresetError("reasoning.default_effort must be one of reasoning.effort_values")
    if r.get("implicit_open", "auto") not in ("always", "auto", "never"):
        raise PresetError("reasoning.implicit_open must be always, auto or never")
    sp = r.get("strip_prefixes")
    if sp is not None and (not isinstance(sp, list) or not all(isinstance(s, str) for s in sp)):
        raise PresetError("reasoning.strip_prefixes must be a list of strings")
    if r.get("supported") is False and r.get("default_thinking"):
        raise PresetError("reasoning.default_thinking cannot be true when reasoning is not supported")

    tm = p.setdefault("text_mode", None)
    if tm is not None:
        if not isinstance(tm, dict):
            raise PresetError("text_mode must be an object or null")
        _check_keys(tm, TEXT_MODE_KEYS, "text_mode")
        for k, v in tm.items():
            if k == "stop":
                if not isinstance(v, list) or not all(isinstance(s, str) and s for s in v):
                    raise PresetError("text_mode.stop must be a list of strings")
            elif k == "effort_labels":
                if v is not None and (not isinstance(v, dict) or not all(isinstance(x, str) for x in v.values())):
                    raise PresetError("text_mode.effort_labels must be an object of strings")
            elif v is not None and not isinstance(v, str):
                raise PresetError(f"text_mode.{k} must be a string")
        _check_effort_header(tm, r)

    cm = p.setdefault("chat_mode", {})
    if not isinstance(cm, dict):
        raise PresetError("chat_mode must be an object")
    _check_keys(cm, CHAT_MODE_KEYS, "chat_mode")
    for k in ("extra_body", "thinking_on", "thinking_off"):
        if cm.get(k) is not None:
            _check_body(cm[k], f"chat_mode.{k}")
    for k in ("prefill_thinking", "prefill_no_thinking"):
        if cm.get(k) is not None and not isinstance(cm[k], str):
            raise PresetError(f"chat_mode.{k} must be a string or null")
    for k in ("system_think_trigger", "can_disable_thinking"):
        if k in cm and not isinstance(cm[k], bool):
            raise PresetError(f"chat_mode.{k} must be true or false")
    return p


_SECTION_KEYS = {"sampling": SAMPLING_KEYS, "reasoning": REASONING_KEYS, "text_mode": TEXT_MODE_KEYS,
                 "chat_mode": CHAT_MODE_KEYS}


def understood(p: Any) -> Any:
    """A newer preset (SPEC section 4.5) as far as this version understands
    it: the fields it does not know left out, so the rest can be used."""
    if not isinstance(p, dict):
        return p
    out = {k: copy.deepcopy(v) for k, v in p.items() if k in TOP_KEYS}
    for key, known in _SECTION_KEYS.items():
        if isinstance(out.get(key), dict):
            out[key] = {k: v for k, v in out[key].items() if k in known}
    return out


def _check_status(p: dict[str, Any]) -> None:
    status = p.get("status")
    if status is not None and status not in STATUSES:
        raise PresetError("status must be verified or model_card")
    if "status" in p and status is None:
        del p["status"]
    vo = p.get("verified_on")
    if vo is not None and (not isinstance(vo, str) or not _DATE_RE.fullmatch(vo)):
        raise PresetError("verified_on must be a date, YYYY-MM-DD")
    if "verified_on" in p and vo is None:
        del p["verified_on"]
    if status == "verified" and vo is None:
        raise PresetError("status verified needs verified_on (YYYY-MM-DD)")
    if vo is not None and status != "verified":
        raise PresetError("verified_on is only for status verified")


def preset_status(preset: Mapping[str, Any] | None) -> tuple[str, str | None]:
    """(status, verified_on): missing reads as ("model_card", None)."""
    p = preset or {}
    return (p.get("status") or "model_card", p.get("verified_on"))


def _check_effort_header(tm: Mapping[str, Any], r: Mapping[str, Any]) -> None:
    values = r.get("effort_values") or []
    labels = tm.get("effort_labels") or {}
    bad = sorted(k for k in labels if k not in values)
    if bad:
        raise PresetError(f"text_mode.effort_labels: {', '.join(bad)} not in reasoning.effort_values {values}")
    default = tm.get("effort_default")
    if default is not None and default not in values:
        raise PresetError(f"text_mode.effort_default {default!r} is not one of reasoning.effort_values {values}")
    header = tm.get("effort_header")
    if header is None:
        return
    if header.count("{effort}") != 1:
        raise PresetError("text_mode.effort_header must contain {effort} exactly once")
    if not r.get("supported"):
        raise PresetError("text_mode.effort_header needs reasoning.supported: true")
    if default is None:
        raise PresetError("text_mode.effort_header needs text_mode.effort_default")


def chat_thinking_warning(preset: Mapping[str, Any] | None, *, thinking: bool,
                          style: str = "template_kwargs") -> str | None:
    """The warning shown when thinking is off but the server keeps reasoning in
    Chat Completions (`chat_mode.can_disable_thinking: false`), else None.
    Only for the `template_kwargs` style: the flag records how those servers'
    templates treat the switch; a gateway gets its own off request."""
    if thinking or not preset or style != "template_kwargs":
        return None
    r = preset.get("reasoning") or {}
    if not r.get("supported") or (preset.get("chat_mode") or {}).get("can_disable_thinking", True):
        return None
    tm = preset.get("text_mode") or {}
    labels = tm.get("effort_labels") or {}
    default = tm.get("effort_default")
    at = f"at {labels.get(default, default)} effort" if default else "at its default effort"
    lowest = (r.get("effort_values") or [None])[0]
    advice = f"Turn thinking on with {labels.get(lowest, lowest)} effort" if lowest else "Turn thinking on"
    advice += " for the lightest reasoning"
    advice += ", or switch to Text Completions to turn it off." if tm else "."
    return f"This model keeps reasoning in Chat Completions ({at}, since effort is only sent with thinking on). {advice}"


# --------------------------------------------------------------------------- #
# Matching and request settings
# --------------------------------------------------------------------------- #


@dataclass
class PresetMatch:
    preset: dict[str, Any] | None
    reason: str  # shown in the UI: why this preset is active
    pattern: str | None = None
    override: bool = False

    @property
    def id(self) -> str | None:
        return self.preset["id"] if self.preset else None


def match_preset(model: str | None, presets: list[dict[str, Any]]) -> PresetMatch:
    """First preset (in order) with a pattern that `re.search`es the model id."""
    if model:
        for p in presets:
            for pattern in p.get("match", []):
                if re.search(pattern, model):
                    return PresetMatch(p, f"matched `{pattern}`", pattern)
    return PresetMatch(None, "no preset matched" if model else "no model selected")


def thinking_locked(preset: Mapping[str, Any] | None, mode: str | None = None,
                    style: str = "template_kwargs") -> str | None:
    """Why the thinking toggle is locked on for this preset (with the API
    `mode` used for Send and the connection's thinking `style`), or None when
    it can be switched. `chat_mode.can_disable_thinking: false` locks only the
    `template_kwargs` style (it records those servers' templates)."""
    r = (preset or {}).get("reasoning") or {}
    if not r.get("supported"):
        return None
    if r.get("can_disable") is False:
        return "This model always reasons; it cannot be switched off."
    if mode == "chat" and style == "template_kwargs" and \
            (preset.get("chat_mode") or {}).get("can_disable_thinking", True) is False:
        alt = " Text Completions can turn it off." if preset.get("text_mode") else ""
        return ("This model does not support prompts without thinking in Chat Completions on this server: "
                f"thinking stays on.{alt}")
    return None


def thinking_state(preset: Mapping[str, Any] | None, requested: bool | None,
                   mode: str | None = None, style: str = "template_kwargs") -> tuple[bool, bool]:
    """(effective thinking, user can toggle) for a preset and the user's choice.

    `requested` None means "use the preset default". `mode`: the API used for
    Send ("chat" / "text"); with chat, a server that cannot turn thinking
    off (`chat_mode.can_disable_thinking: false`) locks it on.
    """
    r = (preset or {}).get("reasoning") or {}
    if not r.get("supported"):
        return False, False
    if thinking_locked(preset, mode, style):
        return True, False
    if requested is None:
        return bool(r.get("default_thinking", False)), True
    return bool(requested), True


# Top bar sizes where nothing is saved (decided 2026-11-21, sections 4.1 and 13).
DEFAULT_CONTEXT = 32768
DEFAULT_MAX_OUTPUT = 512
DEFAULT_MAX_OUTPUT_THINKING = 4096


def default_context(reported: int | None, default: int = DEFAULT_CONTEXT) -> int:
    """`default` (Settings' `default_context_size`, 32,768), or the model's
    reported context length when that is lower."""
    if isinstance(reported, int) and not isinstance(reported, bool) and 0 < reported < default:
        return reported
    return default


def default_max_output(preset: Mapping[str, Any] | None, thinking: bool,
                       defaults: tuple[int, int] = (DEFAULT_MAX_OUTPUT_THINKING, DEFAULT_MAX_OUTPUT)) -> int:
    """With thinking on: the preset's `max_output`, else `defaults[0]` (4,096).
    With thinking off: the preset's `max_output_no_thinking`, else
    `defaults[1]` (512). `defaults`: Settings' `default_max_output_thinking` /
    `default_max_output_no_thinking` (2026-12-01). 2026-11-22: a preset's
    `max_output` is the thinking-on default only."""
    p = preset or {}
    if thinking:
        return int(p.get("max_output") or defaults[0])
    return int(p.get("max_output_no_thinking") or defaults[1])


def follow_default(current: int, old_default: int, new_default: int) -> int:
    """A size after what its default depends on changed (thinking, model,
    preset; sections 4.1 and 13): the new default while the field still holds
    the old one, else the value the user set. Only the value counts, so a
    value restored from a document or a branch that equals the old default
    follows too. `old_default` is the default of the state being left (the
    active preset's values, else Settings'), computed before the change."""
    return new_default if current == old_default else current


def _deep_merge(dst: dict[str, Any], src: Mapping[str, Any]) -> None:
    for k, v in src.items():
        if v is None:
            continue
        if isinstance(v, Mapping) and isinstance(dst.get(k), dict):
            _deep_merge(dst[k], v)
        else:
            dst[k] = copy.deepcopy(v)


def _set_path(dst: dict[str, Any], path: str, value: Any) -> None:
    keys = path.split(".")
    for k in keys[:-1]:
        nxt = dst.get(k)
        if not isinstance(nxt, dict):
            nxt = dst[k] = {}
        dst = nxt
    dst[keys[-1]] = value


# Thinking styles (2026-12-04, section 7): how a connection is told thinking
# on / off / effort. The names match config.THINKING_STYLES.
TEMPLATE_KWARGS, OPENROUTER, OPENAI_EFFORT = "template_kwargs", "openrouter", "openai_effort"
TEMPLATE_KWARGS_KEY = "chat_template_kwargs"
# A preset's effort value -> OpenRouter's `reasoning.effort` (low / medium /
# high / max; the rest go to the nearest). Values not listed are not sent.
OPENROUTER_EFFORT = {
    "none": "low", "minimal": "low", "low": "low", "medium": "medium",
    "high": "high", "xhigh": "high", "max": "max",
}
# NanoGPT and other `reasoning_effort` APIs: sent when thinking is on and no effort is set.
OPENAI_EFFORT_DEFAULT = "medium"


def _without_template_kwargs(d: Mapping[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (d or {}).items() if k != TEMPLATE_KWARGS_KEY}


def thinking_body(preset: Mapping[str, Any] | None, thinking_on: bool, effort: str | None,
                  style: str = TEMPLATE_KWARGS) -> dict[str, Any]:
    """The chat-mode body fields for a preset's extra_body and thinking switch,
    in the connection's thinking style (merged into the request after the
    sampling values).

    `template_kwargs`: `chat_mode.extra_body`, `thinking_on` / `thinking_off`,
    then the effort at `reasoning.effort_param` (with thinking on). `openrouter`
    / `openai_effort`: the same without any `chat_template_kwargs` and without
    `effort_param`, plus `reasoning: {enabled, effort}` or a top-level
    `reasoning_effort`. Thinking off for a model that cannot turn it off
    (`reasoning.can_disable: false`) sends nothing. `effort` None: the preset's
    `default_effort`. An effort the preset does not list raises PresetError.
    """
    if preset is None:
        return {}
    out: dict[str, Any] = {}
    cm = preset.get("chat_mode") or {}
    r = preset.get("reasoning") or {}
    template = style == TEMPLATE_KWARGS
    _deep_merge(out, (cm.get("extra_body") or {}) if template else _without_template_kwargs(cm.get("extra_body")))
    if not r.get("supported"):
        return out
    switch = cm.get("thinking_on" if thinking_on else "thinking_off") or {}
    _deep_merge(out, switch if template else _without_template_kwargs(switch))
    if effort is None:
        effort = r.get("default_effort")
    values = r.get("effort_values") or []
    sent = effort is not None and thinking_on and (r.get("effort_param") or not template)
    if sent and values and effort not in values:
        raise PresetError(f"effort {effort!r} is not one of {values}")
    if template:
        if sent:
            _set_path(out, r["effort_param"], effort)
        return out
    if not thinking_on and r.get("can_disable") is False:
        return out  # it always reasons: nothing to switch off
    if style == OPENROUTER:
        reasoning: dict[str, Any] = {"enabled": bool(thinking_on)}
        if thinking_on and values and effort is not None and OPENROUTER_EFFORT.get(effort.lower()):
            reasoning["effort"] = OPENROUTER_EFFORT[effort.lower()]
        out["reasoning"] = reasoning
    elif style == OPENAI_EFFORT:
        out["reasoning_effort"] = (effort or OPENAI_EFFORT_DEFAULT) if thinking_on else "none"
    else:
        raise PresetError(f"unknown thinking style {style!r}")
    return out


def request_fields(
    preset: Mapping[str, Any] | None,
    *,
    thinking: bool,
    effort: str | None = None,
    fallback_sampling: Mapping[str, Any] | None = None,
    mode: str = "chat",
    thinking_style: str = TEMPLATE_KWARGS,
) -> dict[str, Any]:
    """Body fields (besides model/messages/max_tokens) for a request.

    Chat: sampling, then `thinking_body` (extra_body and the thinking switch in
    the connection's `thinking_style`). Text Completions: sampling only (the
    prompt itself carries the thinking switch). Null values are never included.
    """
    if preset is None:
        return {k: v for k, v in (fallback_sampling or {}).items() if v is not None}
    out: dict[str, Any] = {}
    _deep_merge(out, preset.get("sampling") or {})
    if mode == "text":
        return out
    _deep_merge(out, thinking_body(preset, thinking, effort, thinking_style))
    return out


def chat_prompt_preset(preset: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """The view of a preset the chat prompt builder should see.

    The system-message thinking trigger is a raw-template token; in chat mode
    it is only used when the preset opts in (`chat_mode.system_think_trigger`).
    """
    if preset is None:
        return None
    if (preset.get("chat_mode") or {}).get("system_think_trigger"):
        return dict(preset)
    p = dict(preset)
    p["reasoning"] = {**(preset.get("reasoning") or {}), "thinking_trigger_in_system": None}
    return p


# --------------------------------------------------------------------------- #
# Storage: presets/<id>.json plus presets/_order.json (the match order), in two
# layers (2026-11-29, section 8): the built-in presets in the app folder (read
# only) and the user's in the data folder. A user preset with a built-in's id
# takes precedence over it ("edited built-in").
# --------------------------------------------------------------------------- #

BUILT_IN, EDITED, YOURS = "built-in", "edited built-in", "yours"


def preset_hash(data: Any) -> str:
    """SHA-256 of a preset file's normalized JSON (sorted keys, no whitespace)."""
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def strip_metadata(preset: Mapping[str, Any]) -> dict[str, Any]:
    """The preset without fields that are only bookkeeping (`based_on_builtin`)."""
    return {k: v for k, v in preset.items() if k not in METADATA_KEYS}


class PresetStore:
    """Loads all presets. Broken files are reported, not fatal.

    `directory`: the user's presets, where every save goes. `builtin`: the
    built-in presets (the app folder's `presets/`), only read, except by
    `copy_to_builtin` when `allow_copy_to_builtin` (a git checkout). Without
    `builtin` there is one layer, as before 2026-11-29.
    """

    def __init__(self, directory: str | Path = "presets", *, builtin: str | Path | None = None,
                 allow_copy_to_builtin: bool = False):
        self.dir = Path(directory)
        self.builtin_dir = Path(builtin) if builtin is not None else None
        self.allow_copy_to_builtin = allow_copy_to_builtin and self.builtin_dir is not None
        self.presets: list[dict[str, Any]] = []
        self.errors: dict[str, str] = {}  # file name -> problem ("built-in <name>" for the built-ins)
        self.builtins: dict[str, dict[str, Any]] = {}
        self.builtin_hashes: dict[str, str] = {}
        self._user: dict[str, dict[str, Any]] = {}
        # The user's presets written by a newer Tale Buffet: id -> their version
        # (SPEC section 4.5). Used as far as understood, never written over
        # until `reset_format`.
        self.newer: dict[str, int] = {}
        self.reload()

    def _read_dir(self, directory: Path | None, label: str) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        found: dict[str, dict[str, Any]] = {}
        hashes: dict[str, str] = {}
        if directory is None or not directory.is_dir():
            return found, hashes
        for f in sorted(directory.glob("*.json")):
            if f.name.startswith("_"):
                continue
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                newer = formats.check("preset", raw)
                p = validate_preset(understood(raw) if newer else raw)
                if newer:
                    self.newer[f.stem] = newer
            except (OSError, ValueError, RecursionError) as e:
                self.errors[label + f.name] = str(e)
                continue
            if p["id"] != f.stem:
                self.errors[label + f.name] = f"id {p['id']!r} does not match the file name"
                continue
            found[p["id"]] = p
            hashes[p["id"]] = preset_hash(raw)
        return found, hashes

    def reload(self) -> None:
        self.errors = {}
        self.builtins, self.builtin_hashes = self._read_dir(self.builtin_dir, "built-in ")
        self.newer = {}  # the app's own presets are never newer than the app
        self._user, _ = self._read_dir(self.dir, "")
        found = {**self.builtins, **self._user}
        order = self._read_order()
        ids = [i for i in dict.fromkeys(order) if i in found] + sorted(i for i in found if i not in order)
        self.presets = [found[i] for i in ids]

    @staticmethod
    def _order_from(path: Path) -> list[str] | None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return [i for i in data if isinstance(i, str)] if isinstance(data, list) else None

    def _read_order(self) -> list[str]:
        """The user's order when it exists, else the built-in one."""
        user = self._order_from(self.dir / ORDER_FILE)
        if user is not None:
            return user
        if self.builtin_dir is not None:
            return self._order_from(self.builtin_dir / ORDER_FILE) or []
        return []

    def _write_order(self, *, always: bool = False) -> None:
        """The user's order file. With built-ins it is started by a move (until
        then the built-in order applies); once there, it is kept current."""
        if always or self.builtin_dir is None or (self.dir / ORDER_FILE).exists():
            atomic_write_json(self.dir / ORDER_FILE, [p["id"] for p in self.presets])

    def get(self, preset_id: str | None) -> dict[str, Any] | None:
        return next((p for p in self.presets if p["id"] == preset_id), None)

    def source(self, preset_id: str) -> str:
        if preset_id in self.builtins:
            return EDITED if preset_id in self._user else BUILT_IN
        return YOURS

    def builtin_changed(self, preset_id: str) -> bool:
        """An edited built-in whose built-in file has changed since the copy was made."""
        if self.source(preset_id) != EDITED:
            return False
        return self._user[preset_id].get("based_on_builtin") != self.builtin_hashes.get(preset_id)

    def sources(self) -> dict[str, dict[str, Any]]:
        return {p["id"]: {"source": self.source(p["id"]), "builtin_changed": self.builtin_changed(p["id"])}
                for p in self.presets}

    def _user_file(self, preset: dict[str, Any]) -> dict[str, Any]:
        """What a save writes: an edited built-in keeps the hash of the built-in
        it was copied from (taken on the first edit); other presets carry none."""
        p = strip_metadata(preset)
        pid = p["id"]
        if pid in self.builtins:
            earlier = self._user.get(pid, {}).get("based_on_builtin")
            p["based_on_builtin"] = earlier or self.builtin_hashes[pid]
        p["version"] = formats.CURRENT["preset"]
        return p

    def newer_note(self) -> str | None:
        """The startup note for the user's presets of a newer format version."""
        if not self.newer:
            return None
        names = ", ".join(f"{i} (format {v})" for i, v in sorted(self.newer.items()))
        return (f"Presets made by a newer Tale Buffet (this version reads up to format {formats.CURRENT['preset']}): "
                f"{names}. They are used as far as this version understands them, and their files are not changed "
                "until you choose Reset to this version's format in Settings.")

    def _check_writable(self, preset_id: str | None) -> None:
        if preset_id in self.newer:
            raise PresetError(f"the preset {preset_id!r} was {formats.newer_short('preset', self.newer[preset_id])}: "
                              "it is not changed until you choose Reset to this version's format (in Settings)")

    def reset_format(self) -> list[Path]:
        """Rewrite the user's newer presets in this version's format, each old
        file kept as `<id>.json.newer` (`.newer-2`, …). Returns the copies."""
        copies = []
        for pid in sorted(self.newer):
            path = self.dir / f"{pid}.json"
            target, n = path.with_name(path.name + ".newer"), 2
            while target.exists():
                target, n = path.with_name(f"{path.name}.newer-{n}"), n + 1
            target.write_bytes(path.read_bytes())
            copies.append(target)
            data = self._user_file(self._user[pid])
            atomic_write_json(path, data)
            self._user[pid] = data
            del self.newer[pid]
        if copies:
            self.reload()
        return copies

    def save(self, preset: Any, *, replace_id: str | None = None) -> dict[str, Any]:
        """Create or update the user's copy. `replace_id`: the id being edited
        (allows renaming; a built-in itself stays where it is)."""
        self._check_writable(replace_id)
        p = self._user_file(validate_preset(preset))
        self._check_writable(p["id"])
        existing = self.get(p["id"])
        if existing is not None and p["id"] != replace_id:
            raise PresetError(f"a preset with id {p['id']!r} already exists")
        atomic_write_json(self.dir / f"{p['id']}.json", p)
        renamed = bool(replace_id) and replace_id != p["id"] and self.get(replace_id) is not None
        if renamed and replace_id in self._user:
            (self.dir / f"{replace_id}.json").unlink(missing_ok=True)
            del self._user[replace_id]
        self._user[p["id"]] = p
        if renamed and replace_id not in self.builtins:
            self.presets = [p if q["id"] == replace_id else q for q in self.presets]  # keeps the position
        elif renamed:  # the built-in stays under its id: the new one follows it
            self.presets = [self.builtins[replace_id] if q["id"] == replace_id else q for q in self.presets]
            i = next(n for n, q in enumerate(self.presets) if q["id"] == replace_id)
            self.presets.insert(i + 1, p)
        elif existing is not None:
            self.presets = [p if q["id"] == p["id"] else q for q in self.presets]
        else:
            self.presets.append(p)
        self._write_order()
        return p

    def delete(self, preset_id: str) -> None:
        """Delete the user's copy: a preset of yours goes, an edited built-in
        goes back to the built-in. A plain built-in cannot be deleted."""
        if self.get(preset_id) is None:
            raise PresetError(f"no preset {preset_id!r}")
        if preset_id not in self._user:
            raise PresetError(f"{preset_id!r} is a built-in preset: it cannot be deleted")
        (self.dir / f"{preset_id}.json").unlink(missing_ok=True)
        del self._user[preset_id]
        if preset_id in self.builtins:
            self.presets = [self.builtins[preset_id] if p["id"] == preset_id else p for p in self.presets]
        else:
            self.presets = [p for p in self.presets if p["id"] != preset_id]
        self._write_order()

    def move(self, preset_id: str, delta: int) -> None:
        ids = [p["id"] for p in self.presets]
        if preset_id not in ids:
            raise PresetError(f"no preset {preset_id!r}")
        i = ids.index(preset_id)
        j = max(0, min(len(ids) - 1, i + delta))
        self.presets.insert(j, self.presets.pop(i))
        self._write_order(always=True)

    def builtin_text(self, preset_id: str) -> str | None:
        """The built-in file's text (for Compare), or None."""
        if self.builtin_dir is None or preset_id not in self.builtins:
            return None
        try:
            return (self.builtin_dir / f"{preset_id}.json").read_text(encoding="utf-8")
        except OSError:
            return None

    def copy_to_builtin(self, preset_id: str) -> dict[str, Any]:
        """Development only (a git checkout): write the user's preset into the
        app folder's presets/ for committing, the one write into the app
        folder. A user copy kept afterwards counts as based on the new built-in."""
        if not self.allow_copy_to_builtin or self.builtin_dir is None:
            raise PresetError("Copy to built-in presets is only available in a git checkout of the app")
        p = self._user.get(preset_id)
        if p is None:
            raise PresetError(f"{preset_id!r} has no copy of yours to make built-in")
        data = strip_metadata(p)
        atomic_write_json(self.builtin_dir / f"{preset_id}.json", data)
        self.builtins[preset_id] = validate_preset(data)
        self.builtin_hashes[preset_id] = preset_hash(data)
        mine = {**data, "based_on_builtin": self.builtin_hashes[preset_id]}
        atomic_write_json(self.dir / f"{preset_id}.json", mine)
        self._user[preset_id] = mine
        self.presets = [mine if q["id"] == preset_id else q for q in self.presets]
        return mine
