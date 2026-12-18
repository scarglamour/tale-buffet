"""Settings (docs/SPEC.md section 21): one registry of every app-level
setting, with the user's values on top of the built-in defaults.

Stored in the data folder's `settings.json`, written through `files.py`:

    {"version": 1, "values": {"<key>": value, ...}}

Only keys that differ from the built-in default are stored; Reset to built-in
removes the key. Unknown keys (from another version) and values of the wrong
type are kept in the file and ignored (the built-in is used). An unparseable
file means "all built-ins"; it is kept, and copied to
`settings.json.unreadable` before the first save writes over it.

Code reads settings only through `Settings.get()` or the builders below
(`prompt_settings`, `chronicle_settings`, `chat_prompt_settings`): the
dataclasses in the pure modules hold the built-in defaults only.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import formats
from .chat import DEFAULT_REFERENCE, DEFAULT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT_ATTACHED, REFERENCE_PARTS, TRANSCRIPT_SCOPES
from .chat_prompt import (
    DEFAULT_CHAT_LABELS, DEFAULT_OMITTED as DEFAULT_CHAT_OMITTED, DEFAULT_PLANNING_OMITTED, DEFAULT_SCENE_OMITTED,
    ChatPromptSettings,
)
from .chronicle import DEFAULT_CONTINUITY_TURNS, DEFAULT_PLANNING_PROMPT, DEFAULT_SCENE_SUMMARY_TEMPLATE, MODES as SCENE_MODES
from .chronicle_prompt import (
    DEFAULT_BEAT_MARKS, DEFAULT_END_SCENE_TEMPLATE, DEFAULT_END_SCENE_WI_LABEL, DEFAULT_END_SCENE_WI_LABEL_TRIGGERED,
    DEFAULT_MODE_LINE_COAUTHOR, DEFAULT_MODE_LINE_PLAYER, DEFAULT_OMITTED, DEFAULT_OUTLINE_LABEL_TRACKED,
    DEFAULT_PREVIOUS_SCENE_NOTE, DEFAULT_REFERENCE_HEADER, DEFAULT_SCENE_BEGIN_NUDGE, DEFAULT_SCENE_UPDATE_TEMPLATE,
    DEFAULT_TASK_MAX_OUTPUT, DEFAULT_TASK_OUTPUT_MARGIN, PLAN_SECTIONS, ChronicleSettings,
)
from .creator import DEFAULT_CREATOR_PROPOSE_TEMPLATE, DEFAULT_CREATOR_REVIEW_TEMPLATE, DEFAULT_CREATOR_SYSTEM_TEMPLATE
from .files import atomic_write_json
from .guide import GUIDE_MODES
from .logs import RETENTION_DAYS
from .guided import DEFAULT_KNOWLEDGE_BLOCK, DEFAULT_TEMPLATE as DEFAULT_GUIDED_TEMPLATE, REQUIRED as GUIDED_REQUIRED
from .pov import DEFAULT_LINES as DEFAULT_POV_LINES, DEFAULT_NEUTRAL_NOTE, MODES as POV_MODES
from .pov_convert import DEFAULT_POV_CONVERT_CARD_TEMPLATE, DEFAULT_POV_CONVERT_TEMPLATE
from .presets import DEFAULT_CONTEXT, DEFAULT_MAX_OUTPUT, DEFAULT_MAX_OUTPUT_THINKING
from .prompt import (
    DEFAULT_AN_TEMPLATE, DEFAULT_BEGIN_NUDGE, DEFAULT_CONTINUE_NUDGE, DEFAULT_DIRECTION_TEMPLATE, DEFAULT_LABELS,
    DEFAULT_WI_TITLE_TEMPLATE, OVERFLOW_STRATEGIES, RUNNING_WINDOW, PromptSettings,
)
from .story_summary import DEFAULT_SUMMARIZE_FRACTION, DEFAULT_SUMMARIZE_TEMPLATE, DEFAULT_SUMMARIZE_WARN_TOKENS

VERSION = 1
FILE_NAME = "settings.json"

TABS = ("general", "requests", "prompt", "data")
TYPES = ("int", "float", "bool", "text", "template", "choice", "model_choice", "request_model", "effort", "reference")

# One-off requests that may run on their own model (section 21), by action.
REQUEST_TYPES: dict[str, str] = {
    "end_scene": "End scene",
    "redo_summary": "Redo summary",
    "scene_update": "Propose updates",
    "summarize": "Summarize older turns",
    "pov_convert": "POV conversion",
    "creator_propose": "Creator: Propose changes",
}
TOP_BAR = "top_bar"
LAST_USED = "last_used"
THINKING_CHOICES = (TOP_BAR, "on", "off")

# Values that moved here from app_state.json (2026-12-01): app state key -> settings key.
APP_STATE_MOVES = {
    "guided_retry_template": "guided_retry_template",
    "pov_convert_template": "pov_convert_template",
    "planning_prompt": "planning_instructions",
}

_PLACEHOLDER = re.compile(r"(?<!\{)\{([A-Za-z_][A-Za-z0-9_]*)\}(?!\})")


class SettingsError(ValueError):
    """A value the setting does not take (the message says why)."""


@dataclass(frozen=True)
class Setting:
    key: str
    tab: str
    group: str
    label: str
    type: str
    default: Any
    help: str
    placeholders: tuple[str, ...] = ()
    required: tuple[str, ...] = ()  # placeholders a template must contain
    choices: tuple[Any, ...] = ()  # text, or whole numbers (the text sizes)
    minimum: float | None = None
    maximum: float | None = None
    multiline: bool = False  # a prompt-sized text: its editor starts taller (section 13, the look)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"key": self.key, "tab": self.tab, "group": self.group, "label": self.label,
                             "type": self.type, "default": self.default, "help": self.help}
        for name in ("placeholders", "required", "choices"):
            if getattr(self, name):
                d[name] = list(getattr(self, name))
        if self.minimum is not None:
            d["minimum"] = self.minimum
        if self.maximum is not None:
            d["maximum"] = self.maximum
        if self.multiline:
            d["multiline"] = True
        return d


REGISTRY: dict[str, Setting] = {}


def _add(key: str, tab: str, group: str, label: str, type_: str, default: Any, help_: str, **kw: Any) -> None:
    assert key not in REGISTRY, key
    assert tab in TABS and type_ in TYPES, key
    REGISTRY[key] = Setting(key, tab, group, label, type_, default, help_, **kw)


# ---- General: appearance -------------------------------------------------- #

THEMES = ("system", "light", "dark")
_add("theme", "general", "Appearance", "Theme", "choice", "system",
     "System follows the operating system's light or dark mode.", choices=THEMES)
# Text size (2026-12-15): points added to the page's sizes, 0 (Default), 1 or 2.
TEXT_SIZES = (0, 1, 2)
_add("ui_text_size", "general", "Appearance", "Text size: UI", "choice", 0,
     "The text of the panels, buttons, dialogs and Settings: Default, +1 pt or +2 pt.", choices=TEXT_SIZES)
_add("story_text_size", "general", "Appearance", "Text size: story text", "choice", 0,
     "Story turns, chat messages, the input box, the turn editor and the Direction box: Default, +1 pt or +2 pt.",
     choices=TEXT_SIZES)
_add("analysis_tools", "general", "Appearance", "Analysis tools", "bool", False,
     "Show Export for discussion (in the document menu, and Export from here / to here on turns): "
     "Markdown exports for studying model output.")

# ---- General: new documents --------------------------------------------- #

# The group's name only (2026-12-18: "documents" is not self-evident); keys unchanged.
G = "Defaults for new tales, chronicles and chats"
_add("default_model", "general", G, "Model", "model_choice", LAST_USED,
     "The model a new document starts with: the last one used, or a fixed connection and model.")
_add("default_context_size", "general", G, "Context size", "int", DEFAULT_CONTEXT,
     "Where a document has nothing saved; the model's reported context length when lower.", minimum=256)
_add("default_max_output_thinking", "general", G, "Max output, thinking on", "int", DEFAULT_MAX_OUTPUT_THINKING,
     "Where a document has nothing saved; a preset's max_output wins.", minimum=1)
_add("default_max_output_no_thinking", "general", G, "Max output, thinking off", "int", DEFAULT_MAX_OUTPUT,
     "Where a document has nothing saved; a preset's max_output_no_thinking wins.", minimum=1)
G = "New tales"
_add("new_tale_instructions", "general", G, "AI Instructions", "text", "", "The AI Instructions of a new tale.")
_add("new_tale_an_depth", "general", G, "Author's Note depth", "int", 1, "The Author's Note depth of a new tale.",
     minimum=0)
_add("new_tale_pov", "general", G, "Point of view", "choice", "fields", "The point of view of a new tale (section 5.1).",
     choices=POV_MODES)
_add("import_pov_default", "general", G, "Point of view on import", "choice", "third",
     "The mode preselected when converting the point of view of an imported tale (section 15).",
     choices=tuple(m for m in POV_MODES if m != "fields"))
G = "New chronicles"
_add("new_chronicle_instructions", "general", G, "Narration AI Instructions", "text", "",
     "The AI Instructions of a new chronicle.")
_add("new_chronicle_scene_mode", "general", G, "First scene's mode", "choice", "coauthor",
     "Co-author or Player for the first scene of a new chronicle.", choices=SCENE_MODES)
_add("continuity_turns", "general", G, "Continuity turns", "int", DEFAULT_CONTINUITY_TURNS,
     "For new chronicles (each chronicle keeps its own value): the previous scene's last turns sent.", minimum=0)
G = "New chats"
_add("new_chat_system_prompt", "general", G, "System prompt (unattached)", "text", DEFAULT_SYSTEM_PROMPT,
     "The system prompt of a new chat that is not attached to a story. Keep story wording out of it: "
     "a model told about reference material reads plain requests as being about a story it cannot see.")
_add("chat_system_prompt_attached", "general", G, "System prompt (attached)", "text", DEFAULT_SYSTEM_PROMPT_ATTACHED,
     "The system prompt of a new chat attached to a tale or chronicle (the story's reference material follows it). "
     "A chat's untouched prompt switches between the two when it is attached or detached.")
_add("new_chat_reference", "general", G, "Reference parts", "reference", dict(DEFAULT_REFERENCE),
     "The parts of the story a new chat reads (section 16).")

# ---- Requests: one-off requests ------------------------------------------ #

for _type, _name in REQUEST_TYPES.items():
    _add(f"request.{_type}.model", "requests", _name, "Model", "request_model", TOP_BAR,
         f"The model {_name} runs on: the top bar's, or a fixed connection and model.")
    _add(f"request.{_type}.thinking", "requests", _name, "Thinking", "choice", TOP_BAR,
         f"Thinking for {_name}: the top bar's, on or off.", choices=THINKING_CHOICES)
    _add(f"request.{_type}.effort", "requests", _name, "Effort", "effort", TOP_BAR,
         f"Reasoning effort for {_name}: the top bar's, or one of the preset's values.")
G = "Output limit"
_add("task_max_output", "requests", G, "Task max output", "int", DEFAULT_TASK_MAX_OUTPUT,
     "One-off requests may use the context left after the prompt, at most this much.", minimum=1)
_add("task_output_margin", "requests", G, "Task output margin", "float", DEFAULT_TASK_OUTPUT_MARGIN,
     "The share of the context size kept free when a one-off request's output limit is computed.",
     minimum=0.0, maximum=0.9)
# The provider is busy (2026-12-11, section 7): automatic retries, and the
# model offered as Switch to … The defaults: the Featherless ids of the base
# models with built-in presets (DeepSeek V4, GLM-5.3, Gemma 4 31B).
G = "Busy provider"
DEFAULT_BUSY_FALLBACK_MODELS = ("deepseek-ai/DeepSeek-V4-Pro", "zai-org/GLM-5.3", "google/gemma-4-31B-it")
_add("busy_retry", "requests", G, "Retry automatically", "bool", True,
     "A request the provider turns away because the model is busy, or because the concurrency limit is reached, "
     "is sent again on its own (only when nothing of the reply had arrived).")
_add("busy_retry_window_s", "requests", G, "Retry for (seconds)", "int", 180,
     "How long automatic retries go on from the first refusal before you are asked what to do.",
     minimum=30, maximum=1800)
_add("capacity_retry_min_s", "requests", G, "Busy model: retry after at least (seconds)", "float", 2.0,
     "The wait before retrying a busy model is random between this and the next value; a longer Retry-After "
     "from the provider (up to 30 s) wins.", minimum=0.5, maximum=60.0)
_add("capacity_retry_max_s", "requests", G, "Busy model: retry after at most (seconds)", "float", 3.0,
     "The upper end of the busy model's wait (at least the lower end).", minimum=0.5, maximum=60.0)
_add("concurrency_retry_interval_s", "requests", G, "Concurrency limit: retry every (seconds)", "int", 60,
     "The wait after the provider's concurrency limit refused a request; a longer Retry-After (up to 120 s) wins.",
     minimum=10, maximum=600)
_add("busy_fallback_models", "requests", G, "Fallback models", "text", "\n".join(DEFAULT_BUSY_FALLBACK_MODELS),
     "One model id per line. The first that is not the busy model, is in the connection's model list or its "
     "recent models, and was not busy in the last 3 minutes is offered as Switch to ….")

# ---- Data: request logs ---------------------------------------------------- #

_add("log_keep_days", "data", "Request logs", "Keep logs for (days)", "int", RETENTION_DAYS,
     "Day files older than this are deleted (at startup and once a day while the app runs).", minimum=1)

# ---- Prompt texts --------------------------------------------------------- #

G = "Story prompt"
_add("continue_nudge", "prompt", G, "Continue nudge", "text", DEFAULT_CONTINUE_NUDGE,
     "Sent as a user message on an empty Send after the model's turn (chat mode). Empty: no nudge.")
_add("begin_nudge", "prompt", G, "Begin nudge", "text", DEFAULT_BEGIN_NUDGE,
     "Sent as a user message on an empty Send in an empty story (chat mode).")
_add("direction_template", "prompt", G, "Direction template", "template", DEFAULT_DIRECTION_TEMPLATE,
     "Wraps the direction box's text at the generation point. Empty: the direction is sent bare.",
     placeholders=("direction",))
_add("an_template", "prompt", G, "Author's Note template", "template", DEFAULT_AN_TEMPLATE,
     "Wraps the Author's Note.", placeholders=("text",))
_add("an_fallback_chars", "prompt", G, "Author's Note fallback distance", "int", 500,
     "With no user turn to anchor to, the Author's Note goes at a line break at least this many characters "
     "before the end.", minimum=0)
_add("overflow", "prompt", G, "Context overflow", "choice", RUNNING_WINDOW,
     "What is dropped when the story does not fit: the oldest turns, or the turns after the opening ones.",
     choices=OVERFLOW_STRATEGIES)
_add("keep_head_turns", "prompt", G, "Opening turns kept", "int", 2,
     "With trim_middle: how many opening turns are always kept.", minimum=0)
for _mode, _text in DEFAULT_POV_LINES.items():
    _add(f"pov_line_{_mode}", "prompt", G, f"Point of view line: {_mode}", "template", _text,
         "The point of view line for this mode (section 5.1).", placeholders=("name",))
_add("pov_neutral_note", "prompt", G, "Point of view: neutral note", "template", DEFAULT_NEUTRAL_NOTE,
     "Added to one-off requests that write into the fields when a protagonist is set.", placeholders=("name",))

G = "Lore"  # World Info; the group's name only (2026-12-15): keys and defaults unchanged
_add("wi_scan_depth", "prompt", G, "Scan depth", "int", 4, "How many recent turns are scanned for keys.", minimum=0)
_add("wi_whole_word", "prompt", G, "Whole words only", "bool", True, "Keys match whole words only.")
_add("wi_include_title", "prompt", G, "Include the title", "bool", False, "Each entry is sent with its title.")
_add("wi_title_template", "prompt", G, "Title template", "template", DEFAULT_WI_TITLE_TEMPLATE,
     "How the title is written before the entry (when included).", placeholders=("title",))

G = "Labels"
for _k, _text in DEFAULT_LABELS.items():
    _add(f"label_{_k}", "prompt", G, "Story label: Lore (world_info)" if _k == "world_info"
         else "Story label: summary (the opening summary and the path's summaries)" if _k == "summary" else f"Story label: {_k}",
         "text", _text,
         "The Lore header (sent to the model as written)." if _k == "world_info"
         else "The heading of the Opening summary and the summaries on the path, sent together (as written)." if _k == "summary"
         else "The heading of this part in a story prompt.")
for _k, _text in PLAN_SECTIONS:
    _add(f"plan_label_{_k}", "prompt", G, f"Plan label: {_k}", "text", _text,
         "The heading of this part in the Plan tab's reference message.")

G = "Chronicles"
_add("planning_instructions", "prompt", G, "Planning AI Instructions", "text", DEFAULT_PLANNING_PROMPT,
     "The Plan tab's instructions, the same for all chronicles (also edited in the Chronicle tab).")
_add("previous_scene_note", "prompt", G, "Previous scene note", "text", DEFAULT_PREVIOUS_SCENE_NOTE,
     "Before the previous scene's continuity turns.")
_add("scene_begin_nudge", "prompt", G, "Scene begin nudge", "text", DEFAULT_SCENE_BEGIN_NUDGE,
     "Sent on an empty Send in an empty scene (chat mode).")
_add("mode_line_coauthor", "prompt", G, "Mode line: co-author", "text", DEFAULT_MODE_LINE_COAUTHOR,
     "Tells the model how to read the user's turns in Co-author mode.")
_add("mode_line_player", "prompt", G, "Mode line: player", "text", DEFAULT_MODE_LINE_PLAYER,
     "Tells the model how to read the user's turns in Player mode.")
_add("coauthor_turn_template", "prompt", G, "Co-author turn template", "template", "",
     "Wraps the user's turns in Co-author mode. Empty: sent plain.", placeholders=("text",))
_add("outline_label", "prompt", G, "Outline label", "text", DEFAULT_OUTLINE_LABEL_TRACKED,
     "The heading of the scene outline with progress marks.")
for _k, _text in DEFAULT_BEAT_MARKS.items():
    _add(f"beat_mark_{_k}", "prompt", G, f"Beat mark: {_k}", "text", _text, "Written after a beat with this status.")
_add("scene_summary_template", "prompt", G, "Scene summary template", "template", DEFAULT_SCENE_SUMMARY_TEMPLATE,
     "How a finished scene's summary is added to the next scene's Opening summary.", placeholders=("title", "summary"))
_add("end_scene_wi_label", "prompt", G, "End scene: Lore label", "text", DEFAULT_END_SCENE_WI_LABEL,
     "The heading of the cards sent with End scene.")
_add("end_scene_wi_label_triggered", "prompt", G, "End scene: Lore label (trimmed)", "text",
     DEFAULT_END_SCENE_WI_LABEL_TRIGGERED, "The same heading when only the triggered cards fit.")
_add("reference_header", "prompt", G, "Reference header", "text", DEFAULT_REFERENCE_HEADER,
     "The first line of the Plan tab's reference message.")
_add("transcript_coauthor", "prompt", G, "Transcript name: co-author", "text", "Co-author",
     "The user's turns in a scene transcript (Co-author mode).")
_add("transcript_player", "prompt", G, "Transcript name: player", "text", "Player",
     "The user's turns in a scene transcript (Player mode).")
_add("transcript_model", "prompt", G, "Transcript name: model", "text", "Narrator",
     "The model's turns in a scene transcript.")
_add("omitted_template", "prompt", G, "Omitted turns", "template", DEFAULT_OMITTED,
     "Where turns of a transcript did not fit.", placeholders=("n",))

G = "Chats"
_CHAT_LABEL_PLACEHOLDERS = {"reference": ("title",), "reference_chronicle": ("title", "n", "scene"),
                            "scene": ("n", "title")}
for _k, _text in DEFAULT_CHAT_LABELS.items():
    _ph = _CHAT_LABEL_PLACEHOLDERS.get(_k, ())
    _add(f"chat_label_{_k}", "prompt", G, f"Chat label: {_k}", "template" if _ph else "text", _text,
         "The heading of this part of a chat's story reference.", placeholders=_ph)
_add("chat_transcript_user", "prompt", G, "Transcript name: player", "text", "Player",
     "The story's user turns in a chat's transcript.")
_add("chat_transcript_coauthor", "prompt", G, "Transcript name: co-author", "text", "Co-author",
     "A chronicle scene's user turns in Co-author mode, in a chat's transcript.")
_add("chat_transcript_model", "prompt", G, "Transcript name: model", "text", "Narrator",
     "The story's model turns in a chat's transcript.")
_add("chat_planning_user", "prompt", G, "Planning name: user", "text", "You", "The user in a scene's planning conversation.")
_add("chat_planning_model", "prompt", G, "Planning name: model", "text", "Assistant",
     "The model in a scene's planning conversation.")
_add("chat_omitted_template", "prompt", G, "Omitted story turns", "template", DEFAULT_CHAT_OMITTED,
     "Where story turns did not fit.", placeholders=("n",))
_add("chat_scene_omitted_template", "prompt", G, "Omitted scene", "template", DEFAULT_SCENE_OMITTED,
     "Where a whole scene did not fit.", placeholders=("n",))
_add("chat_planning_omitted_template", "prompt", G, "Omitted planning turns", "template", DEFAULT_PLANNING_OMITTED,
     "Where planning turns did not fit.", placeholders=("n",))

G = "Requests"
_add("end_scene_template", "prompt", G, "End scene", "text", DEFAULT_END_SCENE_TEMPLATE, "The End scene request.")
_add("scene_update_template", "prompt", G, "Propose updates", "text", DEFAULT_SCENE_UPDATE_TEMPLATE,
     "The Propose updates request.")
_add("summarize_template", "prompt", G, "Summarize older turns", "text", DEFAULT_SUMMARIZE_TEMPLATE,
     "The Summarize request.")
_add("summarize_warn_tokens", "prompt", G, "Summarize: offer under", "int", DEFAULT_SUMMARIZE_WARN_TOKENS,
     "Offer to summarize when less than this many tokens of the budget are left.", minimum=0)
_add("summarize_fraction", "prompt", G, "Summarize: share", "float", DEFAULT_SUMMARIZE_FRACTION,
     "A summary covers about this share of the sent history.", minimum=0.05, maximum=1.0)
_add("guided_retry_template", "prompt", G, "Guided Retry", "template", DEFAULT_GUIDED_TEMPLATE,
     "The revision request (also saved from the Guided Retry dialog).",
     placeholders=("draft", "critique", "knowledge_notes_block"), required=tuple(s.strip("{}") for s in GUIDED_REQUIRED))
_add("guided_knowledge_block", "prompt", G, "Guided Retry: knowledge notes", "template", DEFAULT_KNOWLEDGE_BLOCK,
     "Put in place of {knowledge_notes_block} when notes are given.", placeholders=("notes",), required=("notes",))
_add("pov_convert_template", "prompt", G, "POV conversion", "template", DEFAULT_POV_CONVERT_TEMPLATE,
     "The point of view conversion request (also saved from its dialog).", placeholders=("name",))
_add("pov_convert_card_template", "prompt", G, "POV conversion: one Lore entry", "template",
     DEFAULT_POV_CONVERT_CARD_TEMPLATE,
     "Converts one Lore entry written in the second person (one request per card, run one after another; "
     "section 15). The card's title, keys and entry and the point of view follow it.", placeholders=("name",))

G = "Creator"
_add("creator_system_template", "prompt", G, "Creator: system prompt", "text", DEFAULT_CREATOR_SYSTEM_TEMPLATE,
     "The start of a Creator chat's system message (section 22); the field guide and the story follow it. "
     "A new Creator chat takes it as its system prompt.")
_add("creator_guide", "prompt", G, "Creator: field guide", "choice", "brief",
     "How much of the field guide the Creator sees. Brief: the rules only (about 3,500 tokens).",
     choices=GUIDE_MODES)
_add("creator_review_template", "prompt", G, "Creator: Review setup", "text", DEFAULT_CREATOR_REVIEW_TEMPLATE,
     "Put into the input box by Review setup (an ordinary Creator turn).")
_add("creator_propose_template", "prompt", G, "Creator: Propose changes", "text", DEFAULT_CREATOR_PROPOSE_TEMPLATE,
     "The Propose changes request: every field, the point of view, the outline and card blocks.")

# Prompt-sized texts (2026-12-06): their editors start taller; labels, nudges and one-line templates stay small.
PROMPT_SIZED = (
    "new_tale_instructions", "new_chronicle_instructions", "new_chat_system_prompt", "chat_system_prompt_attached",
    "planning_instructions",
    "direction_template", "scene_summary_template", "end_scene_template", "scene_update_template",
    "summarize_template", "guided_retry_template", "guided_knowledge_block", "pov_convert_template",
    "pov_convert_card_template",
    "creator_system_template", "creator_review_template", "creator_propose_template",
)
for _k in PROMPT_SIZED:
    REGISTRY[_k] = replace(REGISTRY[_k], multiline=True)


# --------------------------------------------------------------------------- #
# Checking values
# --------------------------------------------------------------------------- #

def unknown_placeholders(setting: Setting, text: str) -> list[str]:
    return sorted({m for m in _PLACEHOLDER.findall(text) if m not in setting.placeholders})


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _model_ref(v: Any) -> bool:
    return (isinstance(v, dict) and set(v) == {"connection", "model"}
            and all(isinstance(v[k], str) and v[k].strip() for k in v))


def check(setting: Setting, value: Any) -> Any:
    """`value` as the setting takes it; SettingsError says why not."""
    t = setting.type
    if t == "int":
        if not _is_int(value):
            raise SettingsError(f"{setting.label}: a whole number is needed")
    elif t == "float":
        if not (_is_int(value) or isinstance(value, float)) or not math.isfinite(value):
            raise SettingsError(f"{setting.label}: a number is needed")
        value = float(value)
    elif t == "bool":
        if not isinstance(value, bool):
            raise SettingsError(f"{setting.label}: on or off")
    elif t in ("text", "template"):
        if not isinstance(value, str):
            raise SettingsError(f"{setting.label}: text is needed")
        if t == "template":
            unknown = unknown_placeholders(setting, value)
            if unknown:
                allowed = ", ".join("{" + p + "}" for p in setting.placeholders) or "none"
                raise SettingsError(f"{setting.label}: unknown placeholder {{{unknown[0]}}} (allowed: {allowed})")
            missing = [p for p in setting.required if "{" + p + "}" not in value]
            if missing and value.strip():
                raise SettingsError(f"{setting.label}: must contain " + " and ".join("{" + p + "}" for p in missing))
            if setting.required and not value.strip():
                raise SettingsError(f"{setting.label}: the template is empty")
    elif t == "choice":
        # Of the choices' own type: True == 1 and 1.0 == 1 in Python, but neither is a text size.
        if type(value) is not type(setting.choices[0]) or value not in setting.choices:
            raise SettingsError(f"{setting.label}: one of {', '.join(map(str, setting.choices))}")
    elif t == "model_choice":
        if value != LAST_USED and not _model_ref(value):
            raise SettingsError(f"{setting.label}: \"{LAST_USED}\" or a connection and model")
    elif t == "request_model":
        if value != TOP_BAR and not _model_ref(value):
            raise SettingsError(f"{setting.label}: \"{TOP_BAR}\" or a connection and model")
    elif t == "effort":
        if not isinstance(value, str) or not value.strip():
            raise SettingsError(f"{setting.label}: \"{TOP_BAR}\" or an effort value")
    elif t == "reference":
        if not isinstance(value, dict):
            raise SettingsError(f"{setting.label}: an object of parts is needed")
        out = dict(setting.default)
        for k, v in value.items():
            if k not in REFERENCE_PARTS:
                continue  # a part of another version
            if k == "transcript_scope":
                if v not in TRANSCRIPT_SCOPES:
                    raise SettingsError(f"{setting.label}: transcript_scope is one of {', '.join(TRANSCRIPT_SCOPES)}")
            elif not isinstance(v, bool):
                raise SettingsError(f"{setting.label}: {k} is on or off")
            out[k] = v
        value = out
    if setting.minimum is not None and t in ("int", "float") and value < setting.minimum:
        raise SettingsError(f"{setting.label}: at least {setting.minimum:g}")
    if setting.maximum is not None and t in ("int", "float") and value > setting.maximum:
        raise SettingsError(f"{setting.label}: at most {setting.maximum:g}")
    return value


def _same(a: Any, b: Any) -> bool:
    return a == b  # `check` already gave the value the setting's type


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #

class Settings:
    """The built-in defaults with the user's layer. `path` None: in memory
    only (tests, or a session built without a data folder)."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path is not None else None
        self.raw: dict[str, Any] = {}  # as in the file: kept on save, unknown and malformed values included
        self.values: dict[str, Any] = {}  # the valid user values, by key
        self.notes: list[str] = []  # startup notes: a malformed file or value
        self.unreadable = False  # the file could not be parsed: copied aside before the first save
        self.error: str | None = None  # the last write error
        # The file's version when a newer Tale Buffet wrote it (SPEC section 4.5):
        # its values are used as far as understood, and it is not rewritten
        # until `reset_format`.
        self.newer: int | None = None
        self.rev = 0  # bumps on every change (the page re-reads)
        self._load()

    # ---- reading -------------------------------------------------------- #

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        name = self.path.name
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            values = data.get("values") if isinstance(data, dict) else None
            if not isinstance(values, dict):
                raise ValueError("no \"values\" object")
            newer = formats.check("settings", data)
        except (OSError, ValueError, RecursionError, AttributeError) as e:  # FormatError too
            self.unreadable = True
            self.notes.append(f"{name} could not be read ({e}); the built-in settings are in use. "
                              f"The first change keeps the old file as {name}.unreadable.")
            return
        self.newer = newer  # its note: `newer_note` (the session lists it with the other kinds')
        self.raw = dict(values)
        values = self.raw = _migrate(self.raw)
        bad: list[str] = []
        for key, value in values.items():
            setting = REGISTRY.get(key)
            if setting is None:
                continue  # another version's: kept, ignored
            try:
                self.values[key] = check(setting, value)
            except SettingsError:
                bad.append(key)
        if bad:
            self.notes.append(f"{name}: the built-in value is used for {', '.join(sorted(bad))} "
                              "(the saved value is not of the right kind).")

    def get(self, key: str) -> Any:
        if key in self.values:
            return self.values[key]
        return REGISTRY[key].default

    def __getitem__(self, key: str) -> Any:
        return self.get(key)

    def is_changed(self, key: str) -> bool:
        return key in self.values

    # ---- writing -------------------------------------------------------- #

    def newer_note(self) -> str | None:
        if not self.newer:
            return None
        name = self.path.name if self.path is not None else "settings.json"
        return (f"{name} was {formats.newer_short('settings', self.newer)}. The settings this version knows are "
                "used, and the file is not changed: changing a setting is refused until you choose Reset to this "
                f"version's format in Settings (the file is kept as {name}.newer).")

    def _check_writable(self) -> None:
        if self.newer:
            raise SettingsError(f"settings.json was {formats.newer_short('settings', self.newer)}: it is not "
                                "changed until you choose Reset to this version's format (in Settings)")

    def reset_format(self) -> Path | None:
        """Reset to this version's format: keep the newer file as
        `settings.json.newer` (`.newer-2`, … if taken), then write the values in
        this version's format (unknown keys stay, as always). Returns the copy."""
        if not self.newer:
            return None
        copy = None
        if self.path is not None and self.path.exists():
            copy, n = self.path.with_name(self.path.name + ".newer"), 2
            while copy.exists():
                copy, n = self.path.with_name(f"{self.path.name}.newer-{n}"), n + 1
            shutil.copyfile(self.path, copy)
        self.newer = None
        self._save()
        return copy

    def set(self, key: str, value: Any) -> None:
        """Set `key` (checked) and save. The built-in value removes the key."""
        self._check_writable()
        setting = REGISTRY.get(key)
        if setting is None:
            raise SettingsError(f"unknown setting {key!r}")
        value = check(setting, value)
        if _same(value, setting.default):
            self.reset(key)
            return
        if self.values.get(key, object()) == value and self.raw.get(key) == value:
            return
        self.values[key] = value
        self.raw[key] = value
        self._save()

    def update(self, values: Mapping[str, Any]) -> None:
        """Several keys at once: all are checked before any is set."""
        self._check_writable()
        checked = {}
        for key, value in values.items():
            setting = REGISTRY.get(key)
            if setting is None:
                raise SettingsError(f"unknown setting {key!r}")
            checked[key] = check(setting, value) if value is not None else None
        for key, value in checked.items():
            if value is None or _same(value, REGISTRY[key].default):
                self.values.pop(key, None)
                self.raw.pop(key, None)
            else:
                self.values[key] = value
                self.raw[key] = value
        self._save()

    def reset(self, key: str) -> None:
        """Back to the built-in value (Reset to built-in)."""
        if key not in REGISTRY:
            raise SettingsError(f"unknown setting {key!r}")
        self._check_writable()
        had = key in self.raw or key in self.values
        self.values.pop(key, None)
        self.raw.pop(key, None)
        if had:
            self._save()

    def _save(self) -> None:
        self.rev += 1
        if self.path is None or self.newer:  # a newer file is never written over (section 4.5)
            return
        try:
            if self.unreadable:
                from .config import keep_unreadable  # local: config is not needed otherwise
                keep_unreadable(self.path)
                self.unreadable = False
            atomic_write_json(self.path, {"version": formats.CURRENT["settings"], "values": self.raw})
            self.error = None
        except OSError as e:
            self.error = str(e)

    # ---- the page ------------------------------------------------------- #

    def view(self) -> dict[str, Any]:
        """Every setting with its value, for the Settings panel."""
        rows = []
        for s in REGISTRY.values():
            row = s.to_dict()
            row["value"] = self.get(s.key)
            row["changed"] = self.is_changed(s.key)
            rows.append(row)
        return {"settings": rows, "rev": self.rev, "error": self.error, "path": str(self.path) if self.path else None}

    # ---- builders: the pure modules' settings objects -------------------- #

    def prompt_settings(self, **kw: Any) -> PromptSettings:
        g = self.get
        return PromptSettings(
            labels={k: g(f"label_{k}") for k in DEFAULT_LABELS},
            wi_scan_depth=g("wi_scan_depth"), wi_whole_word=g("wi_whole_word"),
            wi_include_title=g("wi_include_title"), wi_title_template=g("wi_title_template"),
            an_template=g("an_template"), an_fallback_chars=g("an_fallback_chars"),
            overflow=g("overflow"), keep_head_turns=g("keep_head_turns"),
            continue_nudge=g("continue_nudge"), begin_nudge=g("begin_nudge"),
            direction_template=g("direction_template"),
            pov_lines={k: g(f"pov_line_{k}") for k in DEFAULT_POV_LINES},
            pov_neutral_note=g("pov_neutral_note"),
            **kw,
        )

    def beat_marks(self) -> dict[str, str]:
        return {k: self.get(f"beat_mark_{k}") for k in DEFAULT_BEAT_MARKS}

    def chronicle_settings(self) -> ChronicleSettings:
        g = self.get
        return ChronicleSettings(
            previous_scene_note=g("previous_scene_note"), scene_begin_nudge=g("scene_begin_nudge"),
            mode_line_coauthor=g("mode_line_coauthor"), mode_line_player=g("mode_line_player"),
            coauthor_turn_template=g("coauthor_turn_template"), end_scene_template=g("end_scene_template"),
            end_scene_wi_label=g("end_scene_wi_label"), end_scene_wi_label_triggered=g("end_scene_wi_label_triggered"),
            scene_update_template=g("scene_update_template"), scene_summary_template=g("scene_summary_template"),
            outline_label=g("outline_label"), task_max_output=g("task_max_output"),
            task_output_margin=g("task_output_margin"), beat_marks=self.beat_marks(),
            reference_header=g("reference_header"),
            plan_labels={k: g(f"plan_label_{k}") for k, _ in PLAN_SECTIONS},
            transcript_coauthor=g("transcript_coauthor"), transcript_player=g("transcript_player"),
            transcript_model=g("transcript_model"), omitted_template=g("omitted_template"),
        )

    def chat_prompt_settings(self, **kw: Any) -> ChatPromptSettings:
        g = self.get
        return ChatPromptSettings(
            labels={k: g(f"chat_label_{k}") for k in DEFAULT_CHAT_LABELS},
            transcript_user=g("chat_transcript_user"), transcript_coauthor=g("chat_transcript_coauthor"),
            transcript_model=g("chat_transcript_model"), planning_user=g("chat_planning_user"),
            planning_model=g("chat_planning_model"), omitted_template=g("chat_omitted_template"),
            scene_omitted_template=g("chat_scene_omitted_template"),
            planning_omitted_template=g("chat_planning_omitted_template"),
            beat_marks=self.beat_marks(),
            **kw,
        )


# --------------------------------------------------------------------------- #
# Migration from app_state.json (2026-12-01)
# --------------------------------------------------------------------------- #

def _migrate(values: dict[str, Any]) -> dict[str, Any]:
    """Keys renamed since: `creator_guide_examples` (2026-12-03) became
    `creator_guide` (2026-12-04). A stored false keeps the guide without
    examples; true is dropped (the default, the brief, applies). Idempotent."""
    out = dict(values)
    if "creator_guide_examples" in out:
        old = out.pop("creator_guide_examples")
        if old is False and "creator_guide" not in out:
            out["creator_guide"] = "full_no_examples"
    return out


def migrate_app_state(settings: Settings, app_state: Any) -> list[str]:
    """Move the "Save as default" values kept in app_state.json into the
    settings (removed from app_state.json once the settings file is written).
    Idempotent: a value already moved is not found again. Returns notes."""
    if app_state is None:
        return []
    found = {old: app_state.get(old) for old in APP_STATE_MOVES if app_state.get(old) is not None}
    stale = [old for old in APP_STATE_MOVES if old in getattr(app_state, "data", {})]
    if not stale:
        return []
    notes: list[str] = []
    values: dict[str, Any] = {}
    for old, value in found.items():
        key = APP_STATE_MOVES[old]
        try:
            values[key] = check(REGISTRY[key], value)
        except SettingsError as e:
            notes.append(f"app_state.json's {old} was not moved into the settings: {e}")
    if values:
        # A value set in the settings already wins (moved before, changed since).
        values = {k: v for k, v in values.items() if not settings.is_changed(k)}
    if settings.newer:
        return notes  # a newer settings.json is not written: the values stay in app_state.json
    if values:
        settings.update(values)
        if settings.error is not None:
            return [*notes, f"the saved defaults stay in app_state.json for now: {settings.error}"]
    app_state.remove(*stale)
    return notes


def iter_settings(tab: str | None = None) -> Iterable[Setting]:
    return (s for s in REGISTRY.values() if tab is None or s.tab == tab)


__all__ = ["REGISTRY", "REQUEST_TYPES", "Setting", "Settings", "SettingsError", "check", "migrate_app_state",
           "unknown_placeholders", "iter_settings", "TOP_BAR", "LAST_USED", "FILE_NAME"]
