"""Session: the app logic behind the UI, independent of HTTP.

Owns the current tale, the selected connection/model, and the one
generation that may be running. Story-changing rules live here:

- A generation changes the story only when it completes with content.
  On error nothing changes; the user's input is not stored either (the UI
  keeps it in the input box).
- Abort keeps the partial result aside; it enters the story only if the
  user explicitly chooses "keep partial". So does a reply that is only
  reasoning (thinking cut off by the output limit): the user can keep it and
  continue the reasoning (Generate More), or discard it.
- Resume ("continue", formerly Generate More) appends to the current
  assistant turn, and only to one that was cut off: its finish_reason is
  "length" / "aborted" / "error", or it has reasoning but no reply text yet. It uses
  Text Completions when the preset has a text template (the prompt ends
  inside the open turn, or inside its cut-off reasoning), else an assistant
  prefill in chat mode if the connection is marked `supports_prefill: true`.
- While a generation runs, tree-changing actions are rejected. Context
  edits are allowed: the running request was already built.
- Each view (story, chat) has its own generation settings: connection,
  model, API mode, context size, max output, thinking and effort
  (`VIEW_SETTINGS`); changing them in one view never changes the other.
  They are stored in the view's document's `settings_override` whenever
  they change ("connection", "model", "mode", "context_size",
  "max_output", "thinking", "effort"); opening the document switches its
  view back to them. Where nothing is saved, Context is 32,768 (or the
  model's reported limit when lower) and Max output the preset's, else 512 /
  4,096 with thinking; a size that still holds its default follows thinking,
  model and preset changes, a size the user set stays.
- While a named branch is active, the same settings are also kept in the
  branch (`settings`, a complete snapshot: null = the default), and switching
  to the branch restores them over the document's `settings_override`. The last opened/saved tale and the last model are
  kept in an AppState file for the next start.
- Guided Retry sends the history up to the reply being revised plus an
  ephemeral revision request (draft + critique + knowledge notes); the result
  is a new sibling with origin "guided_retry" and the critique in its meta.
  The request itself is never stored.
- Every request that was sent is logged (GenerationLog, JSON Lines per
  tale and day); a failing log write is reported, never fatal.
- Three views (CLAUDE.md sections 16, 20): "story" (the tale), "chat" (a
  plain assistant chat, optionally attached to a tale as reference) and
  "chronicle" (a chronicle's current scene, its Plan or Play part; see
  chronicle_session.py).
  `doc` is the document of the current view; tree actions, generation,
  Resume, Guided Retry, the meter, the preset override and the remembered
  model all apply to it. Pending partials / runaway notes are per view. Chats
  are saved automatically once they have a turn.
- Tales are saved through a TaleStore. Once a tale has a
  name (it was saved or opened), every change is autosaved unless autosave
  is turned off; `dirty` tells the UI whether the file is behind. A new or
  imported tale gets its file with its first real change (named after
  the title, "Untitled (2)" when taken), and a file whose name follows the
  title is renamed when the title changes (attached chats and the log folder
  follow). Save as… picks a name of its own, which then stays.
- Named branches (TurnTree) are switched from a drop-down; retries stay siblings.
- The library export / import moves every tale and chat as one file;
  importing never overwrites (identical files are skipped, others renamed).
- Scripts (CLAUDE.md section 18, story view only, not for Resume): input hook
  -> context hook (on the prompt as AI Dungeon-style text, mapped back by
  script_context) -> request -> output hook. Each new turn stores the script
  data its hooks left (store_snapshot), so Undo / Retry / branches revert it.
  A failing input or context hook stops the action with nothing changed; a
  failing output hook holds the reply aside (Keep stores it as the model
  wrote it). `stop` from the input or context hook stores the player's turn
  (the text the hook returned, often empty) with the new data and generates
  nothing. The World Info of every story prompt has the scripts' cards laid
  over the user's (effective_world_info).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import random
import time
import uuid
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any, AsyncIterator, Callable, Iterator, Mapping

from . import formats
from .tale import Tale
from .chronicle_prompt import (
    END_SCENE_WI_TRIMMED, ChronicleSettings, assemble_scene_prompt, build_end_scene_prompt, build_planning_prompt, build_scene_prompt,
    _scene_kwargs, parse_end_scene, parse_scene_update, parse_wi_edits, scene_tale, task_output_limit,
)
from .chronicle import (
    Chronicle, Scene, content_key, ending_beats, next_scene_title, split_planning_prompt, take_scene_start,
)
from .chronicle_session import ChronicleMixin, ScenePart
from .creator_session import CreatorMixin
from .summarize_prompt import SUMMARIZE_WI_TRIMMED, build_summarize_prompt, parse_summarize
from .summary_session import SUMMARY_FIXED, SummaryMixin
from .story_summary import context_at, layer_view
from .errors import COLD, CONCURRENCY, EXPLANATIONS, ProviderError, SessionError, cold_message, explain
from .chat import (
    DEFAULT_SYSTEM_PROMPT, DEFAULT_SYSTEM_PROMPT_ATTACHED, DEFAULT_TITLE as DEFAULT_CHAT_TITLE, Attachment, Chat,
    new_chat_id, normalize_reference,
    title_from_message,
)
from .chat_prompt import ChronicleRef, build_chat_prompt
from .appstate import AppState
from .logs import GenerationLog, redact, redact_text
from .importers import ImportError_, import_save
from .guide import Guide, default_guide
from .guided import DEFAULT_TEMPLATE, GuidedRetryError, render_revision, validate_template
from .settings import FILE_NAME as SETTINGS_FILE, REQUEST_TYPES, TOP_BAR, Settings, SettingsError, migrate_app_state
from .model import HOOKS, AuthorsNote, Context, ModelError, Script, Scripts, WorldInfoEntry, card_time, new_id
from .pov_convert import (
    DEFAULT_POV_CONVERT_TEMPLATE, Accepted, apply_pov_convert, build_pov_card_prompt, build_pov_convert_prompt,
    has_changes, parse_pov_card, parse_pov_convert, template_lacks,
)
from .pov import (
    CARD_DELETED_NOTE as POV_CARD_DELETED_NOTE, MODE_NAMES as POV_MODE_NAMES, NEEDS_NAME as POV_NEEDS_NAME,
    MODES as POV_MODES, RULES as POV_RULES, Pov, addresses_you, check as check_pov, conflicts as pov_conflicts,
    neutral_part, normalized as normalized_pov, protagonist, second_person_cards, you_card,
)
from .client import ApiClient, GenerationResult, StreamChunk, run_generation
from .config import (CONNECTION_ID_RE, KEY_ENV_RULE, MODES, ConnectionProfile, keep_newer, keep_unreadable,
                     key_env_allowed, key_env_name, newer_config_note, save_connections, set_env_value)
from .presets import (
    PresetError,
    PresetMatch,
    PresetStore,
    chat_prompt_preset,
    chat_thinking_warning,
    default_context,
    default_max_output,
    follow_default,
    match_preset,
    request_fields,
    thinking_locked,
    thinking_state,
)
from .prompt import (
    Budget, BudgetError, PromptError, PromptSettings, assemble_prompt, build_prompt, context_breakdown,
    estimate_tokens, finish_prompt, pov_line_of,
)
from .export import (
    LITE_INSTRUCTIONS, ExportOptions, LiteExportOptions, cards_at, export_markdown, to_aid_story_cards,
    to_kobold_lite,
)
from .packages import Manifest, PackageError, PackageStore
from .paths import DataPaths
from .sandbox import ScriptError, default_engine
from .script_api import CHARS_PER_TOKEN, ChainOutcome, HookWorld, history_for, is_active, run_chain_async
from .script_output import merge_marks, output_mark, tidy_gaps
from .script_context import apply_script_text, script_view
from .script_state import (
    adopt_card,
    card_origin,
    control_changes,
    effective_world_info,
    purge_card,
    purge_script_states,
    script_touched,
    snapshot_at,
    store_snapshot,
)
from .storage import (
    TaleNotFound,
    stored_modified,
    TaleStore,
    StorageError,
    follows_title,
    name_from_title,
    unique_name,
    validate_name,
)
from .thinking import ParsedOutput, ThinkingConfig

# Fallback when no preset matches (CLAUDE.md section 8).
FALLBACK_SAMPLING = {"temperature": 1.0, "top_p": 1.0}
FALLBACK_WARNING = "No preset matched this model: using Chat Completions with temperature 1.0, top_p 1.0, no tags."
NO_TEXT_TEMPLATE_WARNING = "Text Completions needs a preset with a text_mode template; using Chat Completions instead."
# Settings › Connections › Test, the thinking check: one short request.
THINKING_TEST_PROMPT = "Answer with one word: what colour is the sky on a clear day?"
THINKING_TEST_MAX_TOKENS = 512
RECENT_MODELS_MAX = 10  # recent models kept per connection (section 7)
NO_TEXT_MODE_WARNING = "Text Completions is off for this connection (Settings › Connections); using Chat Completions instead."


def send_mode_for(profile: ConnectionProfile, wanted: str, preset: dict[str, Any] | None) -> tuple[str, list[str]]:
    """The API a request uses ("chat" / "text") and why it is not `wanted`:
    text needs the connection to allow it and the preset to have a template."""
    if wanted == "text" and not profile.text_mode_allowed:
        return "chat", [NO_TEXT_MODE_WARNING]
    if wanted == "text" and not (preset or {}).get("text_mode"):
        return "chat", [NO_TEXT_TEMPLATE_WARNING]
    return wanted, []
NO_REASONING_FLAG = (
    "Thinking was on, but no thinking came back: the model may not have thought, or the server removed"
    " the end-of-thinking marker and the reply contains the thinking (check the raw response in the Inspector)"
)
ENDPOINTS = {"chat": "chat/completions", "text": "completions"}
RESUMABLE = ("length", "aborted", "error")  # finish reasons of a turn that was cut off
CONCURRENCY_HINT = " — " + EXPLANATIONS[CONCURRENCY]
# The provider is busy (2026-12-11, section 7): the caps on a Retry-After, and
# how long a model that was busy is not offered as the fallback.
CAPACITY_RETRY_AFTER_CAP_S = 30.0
CONCURRENCY_RETRY_AFTER_CAP_S = 120.0
BUSY_RECENT_S = 180.0
_monotonic = time.monotonic  # the retry window's clock (tests replace it)
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def provider_runs_on(profile: ConnectionProfile) -> bool:
    """Does a dropped connection leave the generation running at the provider?
    Assumed for remote servers (Featherless keeps generating, see section 10);
    a local server is not counted against any limit, so no wait is shown."""
    host = (urlsplit(profile.base_url).hostname or "").lower()
    return bool(host) and host not in LOOPBACK_HOSTS and not host.startswith("127.")


def estimate_remaining_s(received: str, stream_s: float | None, max_tokens: int) -> float | None:
    """How long a provider probably keeps generating after the connection
    dropped: the tokens left to max output at the speed the text arrived.
    An upper estimate (the model may finish earlier); None when unknown."""
    tokens = estimate_tokens(received)
    if tokens <= 0 or not stream_s or stream_s <= 0:
        return None
    left = max_tokens - tokens
    if left <= 0:
        return None
    return left * stream_s / tokens


def _duration(seconds: float) -> str:
    """'about 2 min 50 s' style, rounded up to 10 s."""
    s = max(10, -(-int(seconds) // 10) * 10)
    m, s = divmod(s, 60)
    return f"{m} min {s} s" if m and s else f"{m} min" if m else f"{s} s"
VIEWS = ("story", "chat", "chronicle")
# Generation settings kept per view (the top bar): switching views swaps them.
VIEW_SETTINGS = ("connection_id", "model", "mode_override", "max_tokens", "context_size",
                 "thinking_requested", "effort", "_applied_preset")
# settings_override keys for the values restored with a document besides
# connection / model (older files have none of them: the view keeps its own).
SAVED_SETTINGS = {"mode": "mode_override", "context_size": "context_size", "max_output": "max_tokens",
                  "thinking": "thinking_requested", "effort": "effort"}


def _per_view(name: str) -> property:
    def get(self: Any) -> Any:
        return self._view_settings[self.view_mode][name]

    def put(self: Any, value: Any) -> None:
        self._view_settings[self.view_mode][name] = value

    return property(get, put, doc=f"{name} of the current view")
LIBRARY_FORMAT = "tale-buffet-library"
# Version 2 (2026-11-22): tales under "tales"; version 1 files (with
# "adventures") still import. Version 3 (2026-11-23): "chronicles" too.
LIBRARY_VERSION = 3
assert formats.CURRENT["library"] == LIBRARY_VERSION
HEARTBEAT_S = 1.0  # seconds without model output before a "heartbeat" event
# A raised output limit refused by the server: sent once more with the top bar's (2026-11-27).
REFUSED_LIMIT_STATUSES = (400, 413, 422)
# Chronicle requests whose result goes to a dialog, never into a tree (section 20).
# One-off requests whose result goes to a dialog, never into a tree: no
# direction, no script hooks, the remaining context as output limit. End
# scene, Redo summary, Propose updates (chronicles) and Summarize older turns
# (tales and chronicle scenes, 2026-11-27).
# One-off requests (no story turn; output limit from the context left, 2026-11-27).
# The Creator's Propose changes (section 22) is one too.
CHRONICLE_REQUESTS = ("end_scene", "redo_summary", "scene_update", "summarize", "pov_convert", "pov_convert_card",
                      "creator_propose")
# One-off requests that run with another request's settings (Settings › Requests):
# the second-person card run uses the POV conversion's (2026-12-15).
REQUEST_SETTINGS_OF = {"pov_convert_card": "pov_convert"}


def _title_from_text(text: str, words: int = 6) -> str:
    """A short title from the first line: markdown markers removed, first few words."""
    first = text.strip().splitlines()[0] if text.strip() else ""
    first = first.lstrip("#>*-+ ").replace("**", "").replace("__", "").strip()
    parts = first.split()
    title = " ".join(parts[:words])
    return (title.rstrip(".,:;") + ("…" if len(parts) > words else "")) or "New entry"


@dataclasses.dataclass
class ScriptHost:
    """Where the scripts of a story live (section 18): a tale, or a chronicle
    scene's story (section 20), whose turns inherit the scene base past its
    root and whose `history` starts with the earlier scenes."""

    kind: str  # "tale" / "chronicle"
    name: str  # the file, for "seen once" notices
    scripts: Scripts
    tree: Any  # TurnTree
    # The user's own cards (of the tale / the scene) as in effect at the path the
    # host was made for (the cursor's by default; the summary layer, 2026-11-30).
    world_info: list[WorldInfoEntry]
    base: Any = None  # chronicle scenes: () -> the scene base
    earlier: list[Any] = dataclasses.field(default_factory=list)  # turns of the earlier scenes
    context: Any = None  # the tale's / scene's context: its global fields

    def cards_at(self, path: list[Any]) -> list[WorldInfoEntry]:
        """The user's cards in effect at the end of `path` (the summary layer over the global ones)."""
        return context_at(self.context, path).world_info if self.context is not None else self.world_info

    def snapshot(self, node_id: str | None = None) -> Any:
        return snapshot_at(self.tree, node_id, base=self.base)

    def store(self, node_id: str, snapshot: Any) -> bool:
        return store_snapshot(self.tree, node_id, snapshot, base=self.base)

    def history(self, path: list[Any], pending_user: str | None = None) -> list[dict[str, Any]]:
        return history_for([*self.earlier, *path], pending_user)


def _refused_before_output(result: GenerationResult) -> bool:
    """The server refused the request outright (a limit it does not take):
    an HTTP 400 / 413 / 422 before any output."""
    return (result.status == "error" and result.error_status in REFUSED_LIMIT_STATUSES
            and result.first_token_s is None and not result.parsed.content and not result.parsed.reasoning)


class Session(ChronicleMixin, SummaryMixin, CreatorMixin):
    # The top bar's settings: one set per view (VIEW_SETTINGS).
    connection_id = _per_view("connection_id")
    model = _per_view("model")
    mode_override = _per_view("mode_override")
    max_tokens = _per_view("max_tokens")
    context_size = _per_view("context_size")
    thinking_requested = _per_view("thinking_requested")
    effort = _per_view("effort")
    _applied_preset = _per_view("_applied_preset")

    def __init__(
        self,
        connections: list[ConnectionProfile],
        *,
        client_factory: Callable[[ConnectionProfile], ApiClient] = ApiClient,
        tale: Tale | None = None,
        store: TaleStore | None = None,
        presets: PresetStore | None = None,
        app_state: AppState | None = None,
        log: GenerationLog | None = None,
        chat_store: TaleStore | None = None,
        config_path: str | Path | None = None,
        env_path: str | Path | None = None,
        script_engine: Any = None,
        packages: PackageStore | None = None,
        chronicle_store: TaleStore | None = None,
        write_logs: bool | None = None,
        data_paths: DataPaths | None = None,
        user_settings: Settings | None = None,
        guide: Guide | None = None,
    ):
        if not connections:
            raise ValueError("at least one connection profile is required")
        self.view_mode = "story"
        self._view_settings: dict[str, dict[str, Any]] = {v: {} for v in VIEWS}
        self.connections = {c.id: c for c in connections}
        self.config_path = config_path  # config.json: written when connections are edited (None: not saved)
        # config.json could not be read at startup (the defaults are in use): it
        # is copied aside before the first save writes over it. Set by __main__.
        self.config_unreadable = False
        # config.json's version when a newer Tale Buffet wrote it (SPEC section
        # 4.5): not written until Reset to this version's format. Set by __main__.
        self.config_newer: int | None = None
        self.env_path = env_path  # .env: API keys set in the UI go here (None: process environment only)
        self.data_paths = data_paths  # where the data folder is (section 4.3; None: set up by a test)
        self.client_factory = client_factory
        self.tale = tale
        self.store = store
        self.tale_name: str | None = None  # storage name once saved/opened
        self._auto_file = True  # a new tale gets its file with its first change
        self.dirty = False
        self.autosave = True
        self.save_error: str | None = None
        self.tale_rev = 0  # bumps when a different tale is loaded
        # Differs per app start, so a page left open across a restart cannot
        # pass for the current one (see `_check_guard`).
        self.instance = uuid.uuid4().hex[:8]
        self.open_note: str | None = None  # why the stored model was not restored
        # Shown once when the page loads (e.g. both data folders exist, see
        # storage.migrate_folder). Set by __main__.
        self.startup_notes: list[str] = []
        self.presets = presets
        self.app_state = app_state
        self.log = log
        # Request logs are for troubleshooting: written only when switched on
        # (the Inspector; remembered in app_state.json). None: what the app
        # state says, off without one.
        if write_logs is None:
            write_logs = app_state is not None and app_state.get("write_logs") == "1"
        self.write_logs = bool(write_logs)
        # Settings (section 21): beside app_state.json unless given; the values
        # saved as defaults in app_state.json before 2026-12-01 move there.
        if user_settings is None:
            user_settings = Settings(app_state.path.with_name(SETTINGS_FILE) if app_state is not None else None)
        self.user_settings = user_settings
        self.settings_notes = [*user_settings.notes, *migrate_app_state(user_settings, app_state)]
        # The field guide (section 22): field help, the guide viewer, the Creator's prompt.
        self.guide = guide if guide is not None else default_guide()
        # Guided Retry / POV conversion: a template changed for this session
        # only (None: the one in Settings).
        self._guided_template: str | None = None
        self._pov_convert_template: str | None = None
        if log is not None:  # how long request logs are kept (Settings › Data)
            log.keep_days = user_settings["log_keep_days"]
        if self.tale is None:
            self.tale = self._fresh_tale("Untitled")
        self.thinking_requested: bool | None = None  # None: the preset's default
        self.effort: str | None = None  # None: not sent
        self._applied_preset: object = object()  # id whose defaults were last applied
        self.connection_id = connections[0].id
        self.mode_override: str | None = None  # None: the connection profile's mode
        self.model: str | None = None
        self.max_tokens = self.user_settings["default_max_output_no_thinking"]
        self.context_size = self.user_settings["default_context_size"]
        self._view_settings["chat"] = dict(self._view_settings["story"])  # the same until changed
        self._view_settings["chronicle"] = dict(self._view_settings["story"])
        self._init_chronicles(chronicle_store)
        self.generating = False
        self._pending: dict[str, dict[str, Any] | None] = {v: None for v in VIEWS}
        self._runaway: dict[str, dict[str, Any] | None] = {v: None for v in VIEWS}  # {node_id, trimmed}
        self.chat_store = chat_store
        self.chat = self._fresh_chat(None)
        self.chat_id = new_chat_id()
        self._chat_auto = True  # the startup chat follows the open tale until used
        self._chat_prompt_kept = False  # an edited prompt was kept when the attachment changed
        self.chat_save_error: str | None = None
        self.chat_rev = 0  # bumps when a different chat is loaded
        self._ref_cache: dict[str, tuple[float, Tale]] = {}
        self._chron_ref_cache: dict[str, tuple[float, Any]] = {}  # chronicles chats are about
        self._summarize_dismissed: dict[str, dict[str, Any]] = {}  # story -> the banner's dismissal (summary_session)
        self.last_record: dict[str, Any] | None = None
        self._clients: dict[str, ApiClient] = {}
        self._models: dict[str, list[dict[str, Any]]] = {}
        self._model_ids: dict[str, set[str]] = {}  # per connection: the ids in self._models, for lookups
        self._abort: asyncio.Event | None = None
        # A dropped or aborted request the provider probably still runs, by
        # connection id: {"until": epoch seconds, "at": epoch the connection dropped}.
        # Estimated (estimate_remaining_s); shown as a countdown, never blocks.
        self.provider_busy: dict[str, dict[str, float]] = {}
        # Models the provider turned away as busy (capacity / concurrency), by
        # (connection id, model): when (_monotonic). Not offered as the fallback
        # for BUSY_RECENT_S (section 7, Busy provider).
        self._busy_models: dict[tuple[str, str], float] = {}
        # The last request that ended because the provider was busy, kept so
        # that Keep retrying / Switch model can run it again (rerun_failed).
        self._failed_run: dict[str, Any] | None = None
        self.script_engine = script_engine  # created on first use (default_engine)
        # Script packages (section 18): where script code lives. None: scripts
        # keep their code in the tale (tests, or no package folder).
        self.packages = packages
        if packages is not None:
            self._attach_packages(self.tale)
        self.last_scripts: list[dict[str, Any]] = []  # the hook runs of the last action, for the Inspector
        # Overlaps between scripts already announced (tale, scripts…, what):
        # each is shown once, then only listed in Last run and the Inspector.
        self._overlaps_seen: set[tuple[str, ...]] = set()

    # ------------------------------------------------------------------ #
    # Connection / model
    # ------------------------------------------------------------------ #

    @property
    def profile(self) -> ConnectionProfile:
        return self.connections[self.connection_id]

    # ---- the document of the current view ------------------------------ #

    @property
    def doc(self) -> Tale | Chat | ScenePart:
        if self.view_mode == "chronicle":
            return self._scene_part()
        return self.chat if self.view_mode == "chat" else self.tale

    @property
    def pending_partial(self) -> dict[str, Any] | None:
        return self._pending[self.view_mode]

    @pending_partial.setter
    def pending_partial(self, value: dict[str, Any] | None) -> None:
        self._pending[self.view_mode] = value

    @property
    def runaway(self) -> dict[str, Any] | None:
        return self._runaway[self.view_mode]

    @runaway.setter
    def runaway(self, value: dict[str, Any] | None) -> None:
        self._runaway[self.view_mode] = value

    def set_view(self, view: str) -> None:
        if view not in VIEWS:
            raise SessionError(f"view must be one of {VIEWS}")
        if view != self.view_mode:
            self._idle()
            self.view_mode = view
            if view == "chat" and self._chat_auto and not self.chat.tree.path() and not self._chat_saved():
                # A fresh, untouched chat follows the open tale.
                self._set_chat_attachment(Attachment("tale", self.tale_name) if self.tale_name else None)
                self._seed_chat_settings()
                self._store_settings(self.chat)
            if view == "chronicle":
                self._seed_chronicle_settings()
            self._sync_preset()
        if self.app_state is not None:
            self.app_state.update(last_view=view)

    @property
    def api_mode(self) -> str:
        """The API used for Send/Retry: "chat" or "text"."""
        return self.mode_override or self.profile.mode

    def _send_mode(self, preset: dict[str, Any] | None) -> tuple[str, list[str]]:
        return send_mode_for(self.profile, self.api_mode, preset)

    def _thinking_state(self, preset: dict[str, Any] | None, requested: bool | None) -> tuple[bool, bool]:
        """(thinking, can toggle) on the current connection, with the API used for Send."""
        return thinking_state(preset, requested, self._send_mode(preset)[0], self.profile.thinking_style)

    # ---- one-off requests: what runs (Settings › Requests, section 21) ---- #

    def _client_for(self, cid: str) -> ApiClient:
        if cid not in self._clients:
            self._clients[cid] = self.client_factory(self.connections[cid])
        return self._clients[cid]

    def request_run(self, action: str, override: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """What the one-off request `action` runs on: Settings' request
        defaults, or `override` (Change for this request: the same three
        values, `model` / `thinking` / `effort`). `error` is set when it cannot
        run (a missing connection or key, no model): nothing is sent then,
        and the dialog offers the top bar. Private keys (`_match`, `_profile`)
        are for `generate`; `public_run` drops them."""
        if action not in REQUEST_TYPES:
            raise SessionError(f"{action!r} is not a one-off request")
        u = self.user_settings
        saved = {k: u[f"request.{action}.{k}"] for k in ("model", "thinking", "effort")}
        chosen = dict(saved)
        if override:
            for k in ("model", "thinking", "effort"):
                if k in override and override[k] is not None:
                    chosen[k] = override[k]
        if override and chosen != saved:
            source = "this_request"
        elif any(v != TOP_BAR for v in chosen.values()):
            source = "request_default"
        else:
            source = "top_bar"
        top_preset = self.active_preset().preset
        top_thinking = self._thinking_state(top_preset, self.thinking_requested)[0]
        out: dict[str, Any] = {"action": action, "name": REQUEST_TYPES[action], "source": source, "chosen": chosen,
                               "saved": saved, "notes": [], "error": None}
        ref = chosen["model"]
        if ref == TOP_BAR:
            cid, model, match = self.connection_id, self.model, self.active_preset()
            mode, mode_warnings = self._send_mode(match.preset)
        else:
            if not isinstance(ref, dict) or ref.get("connection") not in self.connections:
                conn = ref.get("connection") if isinstance(ref, dict) else ref
                out["error"] = f"the connection {conn!r} chosen for {REQUEST_TYPES[action]} is not configured"
                return out
            cid, model = ref["connection"], ref["model"]
            match = match_preset(model, self._preset_list())
            profile = self.connections[cid]
            if profile.api_key_env and not profile.api_key():
                out["error"] = f"the connection {profile.name!r} chosen for {REQUEST_TYPES[action]} has no API key"
                return out
            mode, mode_warnings = send_mode_for(profile, profile.mode, match.preset)
        if not model:
            out["error"] = "select a model first"
            return out
        preset = match.preset
        profile = self.connections[cid]
        want = {TOP_BAR: top_thinking, "on": True, "off": False}.get(chosen["thinking"], top_thinking)
        if ref == TOP_BAR and chosen["thinking"] == TOP_BAR:
            thinking, can_toggle = thinking_state(preset, self.thinking_requested, mode, profile.thinking_style)
        else:
            thinking, can_toggle = thinking_state(preset, want, mode, profile.thinking_style)
            if thinking != want and chosen["thinking"] != TOP_BAR:
                out["notes"].append(f"thinking is {'on' if thinking else 'off'} for this model's preset")
        values = ((preset or {}).get("reasoning") or {}).get("effort_values") or []
        effort = self.effort if chosen["effort"] == TOP_BAR else chosen["effort"]
        if effort is not None and effort not in values:
            if chosen["effort"] != TOP_BAR:
                out["notes"].append(f"effort {effort!r} is not one of this preset's values; not sent")
            effort = None
        # The Max output reservation: the top bar's when model and thinking are
        # the top bar's, else the preset's default for the thinking state.
        if ref == TOP_BAR and thinking == top_thinking:
            max_output = self.max_tokens
        else:
            max_output = default_max_output(preset, thinking, self._max_defaults())
        context_size = self.context_size
        if ref != TOP_BAR:
            reported = next((m.get("context_length") for m in self._models.get(cid) or [] if m["id"] == model), None)
            if isinstance(reported, int) and not isinstance(reported, bool) and 0 < reported < context_size:
                out["notes"].append(f"context {context_size:,} is capped at {reported:,}, this model's reported length")
                context_size = reported
        out.update({
            "connection": cid, "connection_name": profile.name, "model": model, "mode": mode,
            "mode_warnings": mode_warnings, "preset": match.id, "preset_reason": match.reason,
            "thinking": thinking, "can_toggle": can_toggle, "effort": effort, "effort_values": list(values),
            "max_output": max_output, "context_size": context_size,
            "_match": match, "_profile": profile,
        })
        return out

    @staticmethod
    def public_run(run: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in run.items() if not k.startswith("_")}

    def request_run_info(self, action: str, override: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """For a request's dialog: what runs, and the choices to change it."""
        return {**self.public_run(self.request_run(action, override)),
                "connections": [{"id": c.id, "name": c.name} for c in self.connections.values()]}

    def save_request_default(self, action: str, values: Mapping[str, Any]) -> None:
        """Save as default for <type>: the three values into Settings."""
        if action not in REQUEST_TYPES:
            raise SessionError(f"{action!r} is not a one-off request")
        try:
            self.user_settings.update({f"request.{action}.{k}": values.get(k, TOP_BAR)
                                       for k in ("model", "thinking", "effort")})
        except SettingsError as e:
            raise SessionError(str(e)) from e

    # ---- settings (section 21) ------------------------------------------ #

    @property
    def settings(self) -> PromptSettings:
        """The story prompt's settings, as Settings has them now."""
        return self.user_settings.prompt_settings()

    @property
    def chronicle_settings(self) -> ChronicleSettings:
        return self.user_settings.chronicle_settings()

    @property
    def guided_template(self) -> str:
        return self._guided_template or self.user_settings["guided_retry_template"]

    @property
    def pov_convert_template(self) -> str:
        return self._pov_convert_template or self.user_settings["pov_convert_template"]

    def settings_view(self) -> dict[str, Any]:
        """The Settings panel: every setting, plus the connections (for the
        model choices) and the request types."""
        return {**self.user_settings.view(), "request_types": dict(REQUEST_TYPES),
                "connections": [{"id": c.id, "name": c.name, "needs_key": c.needs_key} for c in self.connections.values()],
                "notes": list(self.settings_notes),
                # Files of a newer format version (section 4.5) and the Reset button.
                "newer_formats": self.format_notes()}

    def set_setting(self, key: str, value: Any) -> None:
        """From the Settings panel (value None: Reset to built-in). Changes
        apply from the next request; allowed while generating."""
        self._save_setting(key, value)
        if key == "log_keep_days" and self.log is not None:
            self.log.keep_days = self.user_settings["log_keep_days"]
            self.log.prune_daily(force=True)  # a shorter period applies now

    def _save_setting(self, key: str, value: Any) -> None:
        """`value` None: Reset to built-in."""
        try:
            if value is None:
                self.user_settings.reset(key)
            else:
                self.user_settings.set(key, value)
        except SettingsError as e:
            raise SessionError(str(e)) from e

    def set_guided_template(self, template: str | None, *, save_default: bool = False) -> None:
        """Set the revision template for this session (None: the built-in one).
        `save_default` also saves it in Settings (`guided_retry_template`)."""
        if template is None:
            template = DEFAULT_TEMPLATE
        try:
            validate_template(template)
        except GuidedRetryError as e:
            raise SessionError(str(e)) from e
        if save_default:
            self._save_setting("guided_retry_template", None if template == DEFAULT_TEMPLATE else template)
            self._guided_template = None
        else:
            self._guided_template = template

    def guided_info(self) -> dict[str, Any]:
        node = self.doc.tree.cursor_node
        if node.role != "assistant":
            reason = "Guided Retry revises the model's last reply."
        elif not node.content.strip():
            reason = "The last reply has no text to revise yet."
        else:
            reason = self._add_reason(node.parent)
        return {
            "available": reason is None,
            "reason": reason,
            "template": self.guided_template,
            "default_template": DEFAULT_TEMPLATE,
            "saved_default": self.user_settings["guided_retry_template"],
        }

    def preview(self, user_input: str = "", direction: str = "") -> dict[str, Any]:
        """Context meter: the prompt a Send would build now (nothing is sent).

        `tokens` / `budget` are estimates (chars / 3.5); budget = context size
        - max output - safety margin. `dropped` = history turns that would be
        dropped to fit; `error` when even the protected parts do not fit;
        `breakdown`: what fills the prompt, by source (prompt.context_breakdown).
        """
        match = self.active_preset()
        preset = match.preset
        thinking, _ = self._thinking_state(preset, self.thinking_requested)
        mode, _ = self._send_mode(preset)
        budget = Budget(self.context_size, self.max_tokens)
        out: dict[str, Any] = {
            "tokens": None,
            "budget": budget.available,
            "context_size": self.context_size,
            "max_output": self.max_tokens,
            "dropped": 0,
            "estimated": True,
            "error": None,
        }
        text = (user_input or "").rstrip()
        try:
            built = self._build(
                self.doc.tree.path(), preset, mode, budget, thinking=thinking, pending_input=text or None,
                direction=(direction or None) if self._story_like() else None,
            )
        except PromptError as e:  # BudgetError too: even the protected parts do not fit
            out["error"] = str(e)
        else:
            out["tokens"] = built.token_estimate
            out["dropped"] = len(built.dropped_turns)
            # The breakdown behind the meter (2026-12-17, section 10.1): the same estimate, by source.
            out["breakdown"] = context_breakdown(built, self._summarized_sources())
        out["summarize"] = self._summarize_meter(out, built.dropped_turns if out["tokens"] is not None else [])
        return out

    def continue_info(self) -> dict[str, Any]:
        """Whether Resume can run on the current turn, how, and why not."""
        node = self.doc.tree.cursor_node
        if node.role != "assistant":
            return {"available": False, "reason": "Resume continues a reply of the model that was cut off.",
                    "mode": None, "reasoning": False}
        fixed = self._fixed_reason(node.id)
        if fixed:
            return {"available": False, "reason": fixed, "mode": None, "reasoning": False}
        reasoning_only = not node.content.strip() and bool((node.reasoning or "").strip())
        if not reasoning_only and node.meta.finish_reason not in RESUMABLE:
            return {"available": False, "mode": None, "reasoning": False,
                    "reason": "The last reply is complete. Resume is for replies cut off by the output limit, "
                              "Abort or a dropped connection. Use Continue (Send with an empty box) for more story."}
        return {**self._continue_route(self.active_preset().preset, reasoning_only), "reasoning": reasoning_only}

    def _continue_route(self, preset: dict[str, Any] | None, reasoning_only: bool) -> dict[str, Any]:
        text_ok = self.profile.text_mode_allowed
        if (preset or {}).get("text_mode") and text_ok:
            return {"available": True, "reason": "via Text Completions with the preset's template", "mode": "text"}
        if reasoning_only:
            why = ("Text Completions is off for this connection" if not text_ok
                   else "this model's preset has no text_mode template" if preset else "no preset matched this model")
            return {"available": False, "mode": None,
                    "reason": f"Continuing a cut-off reasoning needs Text Completions, and {why}."}
        if self.profile.supports_prefill == "true":
            return {"available": True, "reason": "via an assistant prefill (Chat Completions)", "mode": "chat"}
        why = ("it is off for this connection" if not text_ok
               else "the preset has no text_mode template" if preset else "no preset matched this model")
        return {"available": False, "mode": None,
                "reason": f"Needs Text Completions ({why}) or a connection with supports_prefill: true "
                          f"({self.profile.name}: {self.profile.supports_prefill})."}

    def client(self) -> ApiClient:
        if self.connection_id not in self._clients:
            self._clients[self.connection_id] = self.client_factory(self.profile)
        return self._clients[self.connection_id]

    async def close(self) -> None:
        for c in self._clients.values():
            await c.aclose()
        self._clients.clear()

    # ---- connection profiles (the Connections dialog) ------------------- #

    def connections_view(self) -> list[dict[str, Any]]:
        """Profiles for the UI. Keys are never returned, only whether one is set."""
        return [
            {**c.to_dict(), "key_set": bool(c.api_key()), "key_env_problem": c.key_env_problem,
             "current": c.id == self.connection_id}
            for c in self.connections.values()
        ]

    def data_folder_view(self) -> dict[str, str] | None:
        """The data folder in use (the Connections dialog's footer)."""
        if self.data_paths is None:
            return None
        return {"path": str(self.data_paths.root), "how": self.data_paths.how}

    async def _drop_client(self, cid: str) -> None:
        client = self._clients.pop(cid, None)
        self._models.pop(cid, None)
        self._model_ids.pop(cid, None)
        if client is not None:
            await client.aclose()

    # ---- files of a newer format version (SPEC section 4.5) ------------- #

    def format_notes(self) -> list[str]:
        """settings.json, presets and config.json written by a newer Tale
        Buffet: used as far as understood, not written until the reset."""
        notes = [self.user_settings.newer_note(), self.presets.newer_note() if self.presets else None]
        if self.config_newer:
            notes.append(newer_config_note(self.config_path or "config.json", self.config_newer))
        return [n for n in notes if n]

    def reset_formats(self) -> list[str]:
        """Reset to this version's format: each newer settings, preset and
        config file is kept beside itself as `.newer` and written again in this
        version's format. Returns the copies' names."""
        copies: list[Path] = []
        old_max = self._default_max()
        try:
            if self.user_settings.newer:
                copy = self.user_settings.reset_format()
                copies += [copy] if copy else []
            if self.presets is not None:
                copies += self.presets.reset_format()
            if self.config_newer:
                if self.config_path is not None:
                    copy = keep_newer(self.config_path)
                    copies += [copy] if copy else []
                    save_connections(self.config_path, list(self.connections.values()))
                self.config_newer = None
        except OSError as e:
            raise SessionError(f"could not reset to this version's format: {e}", 500) from e
        self._reapply_preset(old_max)  # the presets may read differently now
        return [p.name for p in copies]

    def _check_config_writable(self) -> None:
        if self.config_newer:
            raise SessionError(newer_config_note(self.config_path or "config.json", self.config_newer), 409)

    def _persist_connections(self) -> None:
        if self.config_path is None:
            return
        try:
            if self.config_unreadable:
                keep_unreadable(self.config_path)
                self.config_unreadable = False
            save_connections(self.config_path, list(self.connections.values()))
        except OSError as e:
            raise SessionError(f"could not write {self.config_path}: {e}", 500) from e

    async def save_connection(self, data: dict[str, Any], *, replace_id: str | None = None) -> ConnectionProfile:
        """Add a connection profile, or replace `replace_id` (its id may change)."""
        self._check_config_writable()
        if not isinstance(data, dict):
            raise SessionError("a connection must be an object")
        cid = str(data.get("id") or "").strip()
        if not CONNECTION_ID_RE.fullmatch(cid):
            raise SessionError("the id must be lowercase letters, digits, - or _ (max 40)")
        if replace_id is not None and replace_id not in self.connections:
            raise SessionError(f"unknown connection {replace_id!r}", 404)
        if cid != replace_id and cid in self.connections:
            raise SessionError(f"a connection with the id {cid!r} already exists", 409)
        base_url = str(data.get("base_url") or "").strip()
        if not base_url.startswith(("http://", "https://")):
            raise SessionError("the base URL must start with http:// or https://")
        env = (data.get("api_key_env") or "").strip() or None
        if env is not None and not key_env_allowed(env):
            raise SessionError(f"{env!r} cannot hold an API key: {KEY_ENV_RULE}")
        try:
            profile = ConnectionProfile.from_dict({**data, "id": cid, "base_url": base_url, "api_key_env": env,
                                                   "name": str(data.get("name") or "").strip() or cid})
        except (ValueError, KeyError) as e:
            raise SessionError(str(e)) from e
        if replace_id is not None and replace_id == self.connection_id:
            self._idle()
        if replace_id is not None:
            await self._drop_client(replace_id)
            items = [(profile.id, profile) if k == replace_id else (k, v) for k, v in self.connections.items()]
            self.connections = dict(items)
            if self.connection_id == replace_id:
                self.connection_id = profile.id
        else:
            self.connections[profile.id] = profile
        self._persist_connections()
        return profile

    async def delete_connection(self, cid: str) -> None:
        self._check_config_writable()
        if cid not in self.connections:
            raise SessionError(f"unknown connection {cid!r}", 404)
        if len(self.connections) == 1:
            raise SessionError("the last connection cannot be deleted")
        if cid == self.connection_id:
            self._idle()
        await self._drop_client(cid)
        del self.connections[cid]
        for view in VIEWS:
            with self._in_view(view):
                if cid == self.connection_id:
                    self.connection_id = next(iter(self.connections))
                    self.model = None
                    self.mode_override = None
                    self._sync_preset()
        self._persist_connections()

    async def set_api_key(self, cid: str, key: str | None) -> None:
        """Store a connection's API key in .env (and the environment). None / "" removes it.

        A connection without a variable name gets one (<ID>_API_KEY) and the
        profile is saved. The key itself never goes into config.json.
        """
        profile = self.connections.get(cid)
        if profile is None:
            raise SessionError(f"unknown connection {cid!r}", 404)
        key = (key or "").strip() or None
        if profile.api_key_env is None:
            if key is None:
                return
            profile.api_key_env = key_env_name(cid)
            self._persist_connections()
        if profile.key_env_problem:
            raise SessionError(f"{profile.key_env_problem}: {KEY_ENV_RULE}")
        try:
            set_env_value(self.env_path, profile.api_key_env, key)
        except ValueError as e:
            raise SessionError(str(e)) from e
        except OSError as e:
            raise SessionError(f"could not write {self.env_path}: {e}", 500) from e
        await self._drop_client(cid)

    async def test_connection(self, cid: str, model: str | None = None) -> dict[str, Any]:
        """Ask the server for its model list; reports the count or the error.
        With `model`: also one short Chat request with thinking on, in the
        connection's thinking style, reported as `thinking` (section 7)."""
        profile = self.connections.get(cid)
        if profile is None:
            raise SessionError(f"unknown connection {cid!r}", 404)
        client = self.client_factory(profile)
        try:
            try:
                models = await client.list_models()
            except Exception as e:  # noqa: BLE001 - reported to the user as the test result
                return redact({"ok": False, "error": str(e) or type(e).__name__}, [profile.api_key()])
            out: dict[str, Any] = {"ok": True, "models": len(models)}
            if model:
                out["thinking"] = await self._test_thinking(client, profile, model)
            return redact(out, [profile.api_key()])  # a server may echo the key in an error
        finally:
            await client.aclose()

    async def _test_thinking(self, client: ApiClient, profile: ConnectionProfile, model: str) -> dict[str, Any]:
        """Whether a thinking-on request to `model` returns reasoning (a field
        or tags): `result` works / no_reasoning / not_supported / error."""
        match = match_preset(model, self._preset_list())
        preset = match.preset
        base = {"model": model, "thinking_style": profile.thinking_style, "preset": match.id}
        if preset is None:
            return {**base, "result": "not_supported", "detail": "no preset matched this model, so thinking is not switched"}
        if not (preset.get("reasoning") or {}).get("supported"):
            return {**base, "result": "not_supported", "detail": f"the preset {match.id} has no thinking"}
        try:
            fields = request_fields(preset, thinking=True, mode="chat", thinking_style=profile.thinking_style)
        except PresetError as e:
            return {**base, "result": "error", "detail": str(e)}
        body = {"model": model, "max_tokens": THINKING_TEST_MAX_TOKENS,
                "messages": [{"role": "user", "content": THINKING_TEST_PROMPT}], **fields}
        result = await run_generation(client, body, thinking=ThinkingConfig.from_preset(preset))
        if result.status != "completed":
            if result.error_status in (400, 422):
                return {**base, "result": "not_supported", "detail": result.error}
            return {**base, "result": "error", "detail": result.error}
        if not result.parsed.reasoning:
            return {**base, "result": "no_reasoning", "detail": "the reply came back without reasoning"}
        deltas = (StreamChunk(json.loads(raw), raw).delta for raw in result.raw_chunks)
        in_field = any(isinstance(d.get(k), str) and d[k] for d in deltas for k in ("reasoning", "reasoning_content"))
        return {**base, "result": "works", "detail": "reasoning in a separate field" if in_field else "reasoning in tags"}

    def configure(self, **kw: Any) -> None:
        self._configure(**kw)
        self._remember_model()

    def _configure(self, **kw: Any) -> None:
        ctx_default = self._default_context()
        if "connection" in kw and kw["connection"] is not None:
            if kw["connection"] not in self.connections:
                raise SessionError(f"unknown connection {kw['connection']!r}")
            if kw["connection"] != self.connection_id:
                self.connection_id = kw["connection"]
                self.model = None
                self.mode_override = None
        if kw.get("mode") is not None:
            if kw["mode"] not in MODES:
                raise SessionError(f"mode must be one of {MODES}")
            self.mode_override = None if kw["mode"] == self.profile.mode else kw["mode"]
        if "model" in kw and kw["model"] is not None:
            self.model = kw["model"].strip() or None
        self._sync_preset()
        self._follow_context(ctx_default)
        for key in ("max_tokens", "context_size"):
            if kw.get(key) is not None:
                value = int(kw[key])
                if value <= 0:
                    raise SessionError(f"{key} must be positive")
                setattr(self, key, value)

    # ------------------------------------------------------------------ #
    # Presets
    # ------------------------------------------------------------------ #

    def _preset_list(self) -> list[dict[str, Any]]:
        return self.presets.presets if self.presets else []

    def active_preset(self) -> PresetMatch:
        """The per-document override (tale or chat) if it exists, else the first regex match."""
        what = "chat" if self.view_mode == "chat" else "tale"
        override = self.doc.settings_override.get("preset")
        if override:
            p = self.presets.get(override) if self.presets else None
            if p is not None:
                return PresetMatch(p, f"chosen for this {what}", override=True)
        m = match_preset(self.model, self._preset_list())
        if override:
            m.reason += f" (the preset {override!r} chosen for this {what} does not exist)"
        return m

    def _sync_preset(self, old_default: int | None = None) -> None:
        """When the active preset changes, apply its defaults (max output, thinking, effort).

        `old_default`: the Max output default before the presets themselves
        changed (saved, deleted, reset), which the old preset can no longer
        tell; otherwise it is read from the preset applied last."""
        m = self.active_preset()
        if m.id == self._applied_preset:
            return
        if old_default is None:
            old = self._applied_preset
            old_preset = self.presets.get(old) if self.presets and isinstance(old, str) else None
            old_default = default_max_output(old_preset, self._thinking_state(old_preset, self.thinking_requested)[0],
                                             self._max_defaults())
        self._applied_preset = m.id
        self.thinking_requested = None
        self.effort = None
        new_default = default_max_output(m.preset, self._thinking_state(m.preset, None)[0], self._max_defaults())
        self.max_tokens = follow_default(self.max_tokens, old_default, new_default)

    def _reapply_preset(self, old_default: int) -> None:
        """After the presets changed on disk: apply the active preset's defaults
        again, comparing Max output with the default it had before the change
        (2026-12-18: comparing with Settings' defaults kept a preset's own
        default, e.g. DeepSeek's, as if the user had set it)."""
        self._applied_preset = object()
        self._sync_preset(old_default)

    # ---- defaults where nothing is saved (2026-11-21) ------------------- #

    def _reported_context(self) -> int | None:
        """The context length the server reports for the current model (None: not known)."""
        for m in self._models.get(self.connection_id) or []:
            if m["id"] == self.model:
                return m.get("context_length")
        return None

    def _context_over(self) -> bool:
        """Context is above the reported length (unknown length: never)."""
        n = self._reported_context()
        return isinstance(n, int) and self.context_size > n

    def _default_context(self) -> int:
        return default_context(self._reported_context(), self.user_settings["default_context_size"])

    def _max_defaults(self) -> tuple[int, int]:
        """Max output where nothing is saved and the preset has none (Settings, section 21)."""
        u = self.user_settings
        return u["default_max_output_thinking"], u["default_max_output_no_thinking"]

    def _default_max(self) -> int:
        preset = self.active_preset().preset
        return default_max_output(preset, self._thinking_state(preset, self.thinking_requested)[0],
                                  self._max_defaults())

    def _follow_context(self, old_default: int) -> None:
        """After a model / connection change: a Context that still holds the old
        model's default gets the new one. Settings' default (32,768) counts as a default too: the
        old model's limit may have become known only after it was chosen."""
        if self.context_size in (old_default, self.user_settings["default_context_size"]):
            self.context_size = self._default_context()

    def set_thinking(self, on: bool | None = None, effort: str | None = None) -> None:
        preset = self.active_preset().preset
        if on is not None:
            locked_on, can_toggle = self._thinking_state(preset, on)
            if not can_toggle and not (locked_on and on):  # asking for what it is locked to is fine
                raise SessionError("thinking cannot be switched for this preset")
            max_default = self._default_max()
            self.thinking_requested = bool(on)
            self.max_tokens = follow_default(self.max_tokens, max_default, self._default_max())  # 512 <-> 4,096
        if effort is not None:
            effort = effort.strip() or None
            values = ((preset or {}).get("reasoning") or {}).get("effort_values") or []
            if effort is not None and effort not in values:
                raise SessionError(f"effort must be one of {values}")
            self.effort = effort
        self._remember_model()

    def set_preset_override(self, preset_id: str | None) -> None:
        if preset_id:
            if not self.presets or self.presets.get(preset_id) is None:
                raise SessionError(f"no preset {preset_id!r}")
            self.doc.settings_override["preset"] = preset_id
        else:
            self.doc.settings_override.pop("preset", None)
        self._sync_preset()
        self._store_settings(self.doc)  # sizes may have followed; the active branch keeps its preset
        self._changed()

    def _preset_store(self) -> PresetStore:
        if self.presets is None:
            raise SessionError("no preset storage configured")
        return self.presets

    def save_preset(self, data: Any, *, replace_id: str | None = None) -> dict[str, Any]:
        store = self._preset_store()
        old_max = self._default_max()
        try:
            p = store.save(data, replace_id=replace_id)
        except PresetError as e:
            raise SessionError(str(e)) from e
        except OSError as e:
            raise SessionError(f"cannot save preset: {e}", 500) from e
        if replace_id and replace_id != p["id"] and store.get(replace_id) is None:  # renamed (a built-in stays)
            if self.tale.settings_override.get("preset") == replace_id:
                self.tale.settings_override["preset"] = p["id"]
                self._tale_changed()
            if self.chat.settings_override.get("preset") == replace_id:
                self.chat.settings_override["preset"] = p["id"]
                self._chat_changed()
        self._reapply_preset(old_max)  # re-apply defaults: the preset may have changed
        return p

    def delete_preset(self, preset_id: str) -> None:
        """Delete a preset of yours, or take an edited built-in back to the built-in."""
        old_max = self._default_max()
        try:
            self._preset_store().delete(preset_id)
        except PresetError as e:
            raise SessionError(str(e), 404) from e
        except OSError as e:
            raise SessionError(f"cannot delete preset: {e}", 500) from e
        self._reapply_preset(old_max)  # an edited built-in went back: re-apply its defaults

    def copy_preset_to_builtin(self, preset_id: str) -> None:
        """Development only: write the preset into the app folder's presets/ (section 8)."""
        try:
            self._preset_store().copy_to_builtin(preset_id)
        except PresetError as e:
            raise SessionError(str(e)) from e
        except OSError as e:
            raise SessionError(f"cannot write the built-in preset: {e}", 500) from e

    def move_preset(self, preset_id: str, delta: int) -> None:
        try:
            self._preset_store().move(preset_id, delta)
        except PresetError as e:
            raise SessionError(str(e), 404) from e
        self._sync_preset()

    def reload_presets(self) -> None:
        self._preset_store().reload()
        self._sync_preset()

    def presets_view(self) -> dict[str, Any]:
        store = self.presets
        sources = store.sources() if store else {}
        return {
            "presets": self._preset_list(),
            "errors": dict(store.errors) if store else {},
            "sources": sources,
            # edited built-ins: the built-in file's text, for Compare
            "builtins": {i: store.builtin_text(i) for i, v in sources.items() if v["source"] == "edited built-in"},
            "can_copy_to_builtin": bool(store and store.allow_copy_to_builtin),
        }

    async def models(self, query: str = "", *, refresh: bool = False, limit: int = 200) -> dict[str, Any]:
        cid = self.connection_id
        if refresh or cid not in self._models:
            infos = await self.client().list_models()
            self._models[cid] = [{"id": m.id, "context_length": m.context_length} for m in infos]
            self._model_ids[cid] = {m["id"] for m in self._models[cid]}
        all_models = self._models[cid]
        ids = self._model_ids.get(cid) or set()
        q = query.lower().strip()
        hits = [m for m in all_models if q in m["id"].lower()] if q else all_models
        # This connection's recent models (completed requests, section 7); one
        # the server no longer lists is not offered.
        recent = [r for r in self._recent_models().get(cid, [])
                  if q in r.lower() and (not ids or r in ids)]
        # model_listed: as in view(), now that the list is loaded (the page's ⚠).
        return {"total": len(all_models), "matching": len(hits), "models": hits[:limit], "recent": recent,
                "connection": cid, "model_listed": self._model_listed()}

    def _recent_models(self) -> dict[str, list[str]]:
        """recent_models from app_state.json: unreadable or misshapen is empty."""
        raw = self.app_state.get("recent_models") if self.app_state is not None else None
        try:
            data = json.loads(raw) if raw else {}
        except (ValueError, RecursionError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {k: [m for m in v if isinstance(m, str) and m] for k, v in data.items()
                if isinstance(k, str) and isinstance(v, list)}

    def _remember_recent_model(self, connection_id: str, model: str) -> None:
        """A request with `model` completed on this connection: newest first, up to 10."""
        if self.app_state is None or not model:
            return
        data = self._recent_models()
        data[connection_id] = [model, *(m for m in data.get(connection_id, []) if m != model)][:RECENT_MODELS_MAX]
        self.app_state.update(recent_models=json.dumps(data))

    def _model_listed(self) -> bool | None:
        """Whether the document's model is in this connection's loaded list
        (None: no model, or the list not loaded yet; never fetched here)."""
        cid = self.connection_id
        if not self.model or cid not in self._models:
            return None
        return self.model in (self._model_ids.get(cid) or set())

    # ------------------------------------------------------------------ #
    # View
    # ------------------------------------------------------------------ #

    def view(self) -> dict[str, Any]:
        tree = self.doc.tree
        match = self.active_preset()
        thinking, can_toggle = self._thinking_state(match.preset, self.thinking_requested)
        reasoning = (match.preset or {}).get("reasoning") or {}
        turns = self._turn_rows(tree.path())
        cursor = tree.cursor_node
        add_reason = self._add_reason(cursor.id)
        retry_reason = self._add_reason(cursor.parent) if cursor.role == "assistant" else None
        partial = None
        if self.pending_partial:
            job = self.pending_partial
            parsed = job["parsed"]
            partial = {
                "kind": job.get("partial_kind", "aborted"),
                "action": job["action"],
                "content": parsed.content,
                "reasoning": parsed.reasoning,
                "input": job["input"],
                "finish_reason": job.get("finish_reason"),
                "error": job.get("error"),
                # Can the kept partial be continued? (reasoning-only needs text mode)
                "can_continue": bool(self._continue_route(match.preset, not parsed.content.strip())["available"]),
            }
        send_mode, mode_warnings = self._send_mode(match.preset)
        return {
            "view": self.view_mode,
            "chat": self.chat_view(),
            "chronicle": self.chronicle_view(),
            "title": self.tale.title,
            "tale": {
                "name": self.tale_name,
                "dirty": self.dirty,
                "autosave": self.autosave,
                "save_error": self.save_error,
                "rev": self.tale_rev,
                # The file's modified time: the left panel re-sorts when it changes (2026-12-15).
                "modified": stored_modified(self.store, self.tale_name),
                "guard": self._guard("tale"),
                "open_note": self.open_note,
                "storage": self.store is not None,
                # A newer file (SPEC section 4.5): the read-only bar, else None.
                "read_only": self._read_only_note(self.tale, "tale"),
            },
            # What the summaries on the tale's path set at its cursor (the summary
            # layer); the Context tab reloads its copy when `tale_layer.key` changes.
            "tale_layer": self.context_layer(),
            # The Point of view control (section 5.1) and Convert point of view… (section 15).
            "pov": self.pov_view(context_at(self.tale.context, self.tale.tree.path()), turns=len(self.tale.tree.path())),
            "pov_offer": self.tale.import_pov_offer,
            "turns": turns,
            "startup_notes": list(self.startup_notes),
            "logging": {"on": self.write_logs, "available": self.log is not None,
                        "keep_days": self.log.keep_days if self.log is not None else None},
            "branches": self.branches_view(),
            "script_cards": self.script_cards_view(),
            "active_branch": tree.active_branch,
            "cursor": tree.cursor,
            "can_undo": tree.can_undo,
            "can_redo": tree.can_redo,
            "can_retry": cursor.role == "assistant" and retry_reason is None,
            # Fixed paths (chronicle scenes, section 20): why the cursor's turn
            # cannot change, and whether a new turn may still follow it (a
            # branch forked there); `add_reason` / `retry_reason`: why Send /
            # Retry are missing.
            "fixed": {"reason": self._fixed_reason(cursor.id), "add_reason": add_reason,
                      "retry_reason": retry_reason},
            "generating": self.generating,
            "pending_partial": partial,
            "provider_busy": self.busy_info(),
            "runaway": self.runaway,
            "continue": self.continue_info(),
            "guided_retry": self.guided_info(),
            "meter": self.preview(),
            # The summaries on the story's path (summary_session; None: no story shown).
            "summaries": self.summary_view(),
            # The Theme setting (section 21): the page applies it on every state.
            "theme": self.user_settings["theme"],
            # The Text size settings (section 21): points added to the UI's and the story text's sizes.
            "ui_text_size": self.user_settings["ui_text_size"],
            "story_text_size": self.user_settings["story_text_size"],
            # Analysis tools (section 19, 21): shows Export for discussion.
            "analysis_tools": bool(self.user_settings["analysis_tools"]),
            "connection": self.connection_id,
            "connections": [{"id": c.id, "name": c.name, "needs_key": c.needs_key} for c in self.connections.values()],
            "api_mode": self.api_mode,
            "send_mode": send_mode,
            "text_mode_allowed": self.profile.text_mode_allowed,
            "model": self.model,
            # Is the model in this connection's loaded list? (None: not known;
            # a ⚠ beside the field when False, never blocking, section 7)
            "model_listed": self._model_listed(),
            "max_tokens": self.max_tokens,
            "context_size": self.context_size,
            # The model's reported context length, and whether Context is above
            # it: marked in the page, never clamped (2026-11-27, section 13).
            "context_reported": self._reported_context(),
            "context_over": self._context_over(),
            "preset": match.id,
            "preset_info": {
                "id": match.id,
                "reason": match.reason,
                "override": self.doc.settings_override.get("preset"),
                "notes": (match.preset or {}).get("notes", ""),
            },
            "presets": [{"id": p["id"], "match": p.get("match", [])} for p in self._preset_list()],
            "preset_errors": dict(self.presets.errors) if self.presets else {},
            "thinking": {
                "on": thinking,
                "can_toggle": can_toggle,
                "supported": bool(reasoning.get("supported")),
                "effort": self.effort,
                "effort_values": reasoning.get("effort_values") or [],
                "effort_default": reasoning.get("default_effort"),  # sent when no effort is picked
                "locked": thinking_locked(match.preset, send_mode, self.profile.thinking_style),  # why the toggle cannot be switched
                # Thinking off cannot work in Chat Completions for this preset (Send/Retry;
                # Resume uses the app template whenever the preset has one).
                "warning": chat_thinking_warning(match.preset, thinking=thinking, style=self.profile.thinking_style)
                if send_mode == "chat" else None,
            },
            "scripts": self._scripts_info(),
            "warnings": [
                *([FALLBACK_WARNING] if self.model and match.preset is None else []),
                *(mode_warnings if self.model else []),
            ],
        }

    def _turn_rows(self, path: list[Any]) -> list[dict[str, Any]]:
        tree = self.doc.tree
        rows = []
        # Turns Delete would remove with each one (itself excluded): the turns
        # after it shown, and every other version of those (section 4.2).
        on_path = {n.id for n in path}
        removed_after = [0] * len(path)
        below = 0  # turns removed with path[i], itself excluded
        for i in range(len(path) - 1, -1, -1):
            n = path[i]
            off = sum(tree.subtree_size(c) for c in n.children if c not in on_path)
            below += off
            removed_after[i] = below
            below += 1
        for i, n in enumerate(path):
            sibs = tree.siblings(n.id)
            rows.append({
                "id": n.id,
                "role": n.role,
                "content": n.content,
                "reasoning": n.reasoning,
                "meta": n.meta.to_dict(),
                "sibling_index": [x.id for x in sibs].index(n.id),
                "sibling_count": len(sibs),
                "sibling_ids": [x.id for x in sibs],
                "removed_after": removed_after[i],  # Delete's confirmation (section 4.2)
                # On a path with next scenes (chronicle scenes, section 20): why; None: not fixed.
                "fixed": self._fixed_reason(n.id),
            })
        return rows

    def version_preview(self, node_id: str) -> dict[str, Any]:
        """Versions (section 4.2, 2026-11-29): the path to `node_id` and its
        most recently used continuation, for the page's preview. Changes
        nothing: not the cursor, a branch head or the file."""
        tree = self.doc.tree
        if node_id not in tree.nodes or node_id == tree.root:
            raise SessionError("That version is no longer in the story", 404)
        path = tree.path(tree.active_leaf(node_id))
        return {"node": node_id, "turns": self._turn_rows(path), "summaries": self.summary_view(path)}

    # ------------------------------------------------------------------ #
    # Tree actions (rejected while generating)
    # ------------------------------------------------------------------ #

    def _idle(self) -> None:
        if self.generating:
            raise SessionError("a generation is running; abort it first", 409)

    def _tree_action(self, fn: Callable[[], Any]) -> None:
        self._idle()
        self.pending_partial = None
        self.runaway = None
        try:
            fn()
        except ValueError as e:  # TreeError
            raise SessionError(str(e)) from e
        self._changed()

    def undo(self) -> None:
        self._tree_action(lambda: self.doc.tree.undo())

    def redo(self) -> None:
        self._tree_action(lambda: self.doc.tree.redo())

    def select_sibling(self, node_id: str, index: int) -> None:
        """The version switcher on the cursor's turn. On a fixed turn it only
        previews (the page asks for version_preview), so this is refused."""
        if node_id in self.doc.tree.nodes:
            self._check_not_fixed(node_id)
        self._tree_action(lambda: self.doc.tree.select_sibling(node_id, index))

    def edit(self, node_id: str, content: str) -> None:
        self._tree_action(lambda: self.doc.tree.edit(node_id, content))

    def delete(self, node_id: str) -> None:
        self._check_chronicle_delete(node_id)  # a turn where a scene ends stays (section 20)
        self._tree_action(lambda: self.doc.tree.delete(node_id))

    def new_branch(self, name: str = "", node_id: str | None = None) -> None:
        """A named branch ending at `node_id` (default: the cursor); it becomes the active one."""
        if self.view_mode == "chronicle" and self.scene.tab == "plan":
            raise SessionError("the planning conversation has no named branches: switch to the Play tab")
        settings = self._branch_snapshot(self.doc)
        self._tree_action(lambda: self.doc.tree.create_branch(name, node_id, settings=settings))

    def switch_branch(self, branch_id: str) -> None:
        """Switch the story to the branch and the top bar to the settings last used on it."""
        def switch() -> None:
            doc = self.doc
            doc.tree.switch_branch(branch_id)
            note = self._restore_model(doc)
            if note:
                self.open_note = note
            self._store_settings(doc)
        self._tree_action(switch)

    def rename_branch(self, branch_id: str, name: str) -> None:
        try:
            self.doc.tree.rename_branch(branch_id, name)
        except ValueError as e:
            raise SessionError(str(e)) from e
        self._changed()

    def delete_branch(self, branch_id: str) -> None:
        """Removes the name only; the turns stay in the tree."""
        self._idle()
        try:
            self.doc.tree.delete_branch(branch_id)
        except ValueError as e:
            raise SessionError(str(e)) from e
        self._changed()

    def branches_view(self) -> list[dict[str, Any]]:
        tree = self.doc.tree
        out = []
        for b in tree.branches:
            path = tree.path(b["head"])
            last = path[-1].content.strip() if path else ""
            out.append({
                "id": b["id"],
                "name": b["name"],
                "turns": len(path),
                "last": (last[:80] + "…") if len(last) > 80 else last,
                "active": b["id"] == tree.active_branch,
            })
        return out

    def trim_runaway(self) -> None:
        self._idle()
        if not self.runaway:
            raise SessionError("nothing to trim")
        node = self.doc.tree.get(self.runaway["node_id"])
        node.content = self.runaway["trimmed"]  # parser-assisted cleanup, not a user edit
        self.runaway = None
        self._changed()

    # ------------------------------------------------------------------ #
    # Tale: context, title, storage
    # ------------------------------------------------------------------ #

    def context_dict(self) -> dict[str, Any]:
        """The tale's context as the Context and World Info tabs show it: the
        Plot Essentials and World Info in effect at the tale's cursor (the
        summary layer; `context_layer` says what the summaries set there)."""
        return context_at(self.tale.context, self.tale.tree.path()).to_dict()

    def context_layer(self) -> dict[str, Any]:
        """What the summaries on the tale's path set at its cursor
        (story_summary.layer_view; the page sends `at` back with its saves)."""
        return layer_view(self.tale.context, self.tale.tree.path())

    def _guard(self, what: str) -> str:
        """Names the tale / chat that is open now: a page sends it back with
        whole-field saves, so a page showing another document cannot overwrite this one."""
        rev = {"chat": self.chat_rev, "chronicle": self.chronicle_rev}.get(what, self.tale_rev)
        return f"{self.instance}-{rev}"

    def _check_guard(self, what: str, guard: str | None) -> None:
        if guard is not None and guard != self._guard(what):
            raise SessionError(
                f"this page is out of date: a different {what} is open in the app now (another tab, or the app "
                f"was restarted). Nothing was saved. Copy your text if you need it, then reload the page.",
                409,
            )

    def update_context(self, data: dict[str, Any], *, guard: str | None = None, at: str | None = None) -> None:
        """Save the whole context (Instructions, PE, Story summary, AN, WI, notes) from a dict.

        The Plot Essentials and World Info are as in effect at the turn `at`
        (the cursor when the page's copy was made; default: the cursor now):
        a value a summary there set edits that summary's version, the rest
        the tale's own fields (the summary layer, `_route_context`).
        `guard`: the tale the sender believes is open (`view()["tale"]["guard"]`);
        a mismatch is refused instead of writing one tale's context into another.
        """
        self._check_guard("tale", guard)
        try:
            context = Context.from_dict(data)
        except (ValueError, TypeError) as e:
            raise SessionError(f"invalid context: {e}") from e
        tale = self.tale
        # A card the user deleted is gone for the scripts too: their version of
        # it, on any turn, must not bring it back (section 18).
        self._route_context(tale.tree, tale.context, self._layer_path(tale.tree, at), context.plot_essentials,
                            context.world_info, lambda _n: None, lambda cid: purge_card(tale.tree, cid))
        for name in ("instructions", "summary", "authors_note", "notes"):
            setattr(tale.context, name, getattr(context, name))
        tale.context.pov = self._checked_pov(context.pov if "pov" in data else tale.context.pov,
                                             context_at(tale.context, tale.tree.path()).world_info)
        self._tale_changed()

    @staticmethod
    def _checked_pov(pov: Pov, cards: list[WorldInfoEntry]) -> Pov:
        """`pov` as saved (section 5.1): refused when its mode needs a
        protagonist's name and has none; the name follows the linked card's title."""
        problem = check_pov(pov, cards)
        if problem:
            raise SessionError(problem)
        return normalized_pov(pov, cards)

    def pov_view(self, context: Any, *, instructions: str | None = None, turns: int = 0,
                 chronicle: bool = False) -> dict[str, Any]:
        """The Point of view control (section 5.1): the setting, the
        protagonist's name, a deleted card, the Pin hint, the conflicts."""
        pov = context.pov
        who = protagonist(pov, context.world_info)
        card = next((c for c in context.world_info if c.id == pov.card_id), None) if pov.card_id else None
        out: dict[str, Any] = {
            **pov.to_dict(), "name": who.name, "modes": dict(POV_MODE_NAMES), "needs_name": list(POV_NEEDS_NAME),
            "card_note": POV_CARD_DELETED_NOTE if who.card_deleted else None,
            "pin": {"card_id": card.id, "name": who.name} if card is not None and not card.always_on else None,
            "conflicts": [c.to_dict() for c in pov_conflicts(context, pov, instructions=instructions, name=who.name)],
            "turns": turns, "chronicle": chronicle, "rules": POV_RULES,
            # The World Info tab's "N entries are written in the second person · Convert…" (2026-12-15).
            "second_person": self.second_person_view(context),
        }
        return out

    def set_title(self, title: str, *, guard: str | None = None) -> None:
        """The file is named after the title, so it is renamed with it
        ("Title (2)" when another tale has that name). `guard`: as in
        `update_context` (a stale page must not retitle another tale)."""
        self._check_guard("tale", guard)
        self.tale.title = (title or "").strip()
        name = self.tale_name
        if name and self.autosave and self.store is not None and not follows_title(name, self.tale.title):
            try:
                new = unique_name(self.store, name_from_title(self.tale.title), keep=name)
                if new != name:
                    self._rename_tale(name, new)
            except (OSError, StorageError) as e:
                self.save_error = f"could not rename the file: {e}"
        self._tale_changed()

    def _rename_tale(self, old: str, new: str) -> None:
        """Rename the file and keep what refers to it by name: chats, logs, app state."""
        self._store().rename(old, new)
        self.tale_name = new
        self._ref_cache.pop(old, None)
        if self.app_state is not None and self.app_state.get("last_tale") == old:
            self.app_state.update(last_tale=new)
        if self.log is not None:
            try:
                self.log.rename(old, new)
            except OSError:
                pass  # the old folder stays; new records go to the new one
        self._reattach_chats("tale", old, new)

    def _reattach_chats(self, kind: str, old: str, new: str | None) -> None:
        """A tale or chronicle was renamed (`new`) or deleted (None: its chats
        are detached): the open chat and the saved ones follow."""
        def follow(chat: Chat) -> bool:
            if not (chat.attached and chat.attached.kind == kind and chat.attached.name == old):
                return False
            if new is None:
                chat.attached = None
            else:
                chat.attached.name = new
            return True

        if follow(self.chat):
            self._chat_changed()
        if self.chat_store is not None:
            for info in self.chat_store.list():
                if info.attached != old or (info.attached_kind or "tale") != kind or info.name == self.chat_id:
                    continue
                try:
                    chat = self.chat_store.load(info.name)
                    if follow(chat):
                        self.chat_store.save(info.name, chat)
                except (OSError, StorageError):
                    pass

    def append_to_context(self, field: str, text: str, *, guard: str | None = None) -> None:
        """Copy text (e.g. from a chat reply) to the end of Memory or Plot Essentials
        of the open tale, after a blank line. Never replaces existing text.
        `guard`: the tale the page shows (as in `update_context`)."""
        self._check_guard("tale", guard)
        self._append_to_tale(self.tale, field, text)
        self._tale_changed()

    def _append_to_tale(self, tale: Tale, field: str, text: str) -> None:
        """`append_to_context` on any tale (open or loaded), without saving."""
        if field not in ("summary", "plot_essentials"):
            raise SessionError("text can be appended to the Opening summary or Plot Essentials")
        text = (text or "").strip()
        if not text:
            raise SessionError("nothing to append")
        if field == "plot_essentials":  # to the Plot Essentials in effect at the cursor (the summary layer)
            path = tale.tree.path()
            shown = context_at(tale.context, path)
            current = shown.plot_essentials.rstrip()
            self._route_context(tale.tree, tale.context, path, f"{current}\n\n{text}" if current else text,
                                list(shown.world_info), lambda _n: None, lambda cid: purge_card(tale.tree, cid))
        else:
            current = tale.context.summary.rstrip()
            tale.context.summary = f"{current}\n\n{text}" if current else text

    def add_world_info(self, content: str, title: str = "", *, guard: str | None = None) -> WorldInfoEntry:
        """A new, enabled World Info entry in the open tale. It has no trigger
        keys yet (the user adds them); the title defaults to the first words.
        `guard`: the tale the page shows (as in `update_context`)."""
        self._check_guard("tale", guard)
        entry = self._add_world_info_to(self.tale, content, title)
        self._tale_changed()
        return entry

    @staticmethod
    def _add_world_info_to(tale: Tale, content: str, title: str = "") -> WorldInfoEntry:
        content = (content or "").strip()
        if not content:
            raise SessionError("nothing to add")
        entry = WorldInfoEntry(title=(title or "").strip() or _title_from_text(content), keys=[], content=content)
        tale.context.world_info.append(entry)
        return entry

    def set_autosave(self, on: bool) -> None:
        self.autosave = bool(on)
        if self.autosave and self.dirty:
            self._tale_changed()

    def _store(self) -> TaleStore:
        if self.store is None:
            raise SessionError("no tale storage configured")
        return self.store

    def _changed(self) -> None:
        """The document of the current view changed."""
        if self.view_mode == "chat":
            self._chat_changed()
        elif self.view_mode == "chronicle":
            self._chronicle_changed()
        else:
            self._tale_changed()

    # ---- read-only documents (a newer format version, SPEC section 4.5) -- #

    @staticmethod
    def _read_only_note(doc: Any, kind: str) -> str | None:
        newer = getattr(doc, "newer", None)
        return formats.newer_note(kind, newer) if newer else None

    def read_only_refusal(self, what: str) -> str | None:
        """Why a change to `what` ("tale", "chat", "chronicle", or "view": the
        current view's document) is refused, or None. A newer file is shown
        read-only: every save and every generation is refused (409)."""
        if what == "view":
            what = {"chat": "chat", "chronicle": "chronicle"}.get(self.view_mode, "tale")
        doc = {"tale": self.tale, "chat": self.chat, "chronicle": getattr(self, "chronicle", None)}.get(what)
        return formats.refusal(what) if getattr(doc, "newer", None) else None

    def check_writable(self, what: str) -> None:
        reason = self.read_only_refusal(what)
        if reason:
            raise SessionError(reason, 409)

    def _tale_changed(self) -> None:
        if self.tale.newer:
            return  # read-only: viewing changes (the cursor, a branch) are not saved
        if self.tale_name is None and not self._has_content():
            return  # e.g. a model chosen for an empty "Untitled": nothing to lose, nothing to ask about
        self.dirty = True
        if (self.autosave and self.tale_name is None and self._auto_file and self.store is not None
                and self._has_content()):
            # A new or imported tale gets its file with the first change,
            # named after the title ("Untitled (2)" if taken): no Save needed.
            try:
                self.tale_name = unique_name(self.store, name_from_title(self.tale.title))
            except (OSError, StorageError) as e:
                self.save_error = f"autosave failed: {e}"
            else:
                self._auto_file = False
                self._store_settings(self.tale)
                if self.app_state is not None:
                    self.app_state.update(last_tale=self.tale_name)
        if self.autosave and self.tale_name and self.store is not None:
            try:
                self.store.save(self.tale_name, self.tale)
            except (OSError, StorageError) as e:
                self.save_error = f"autosave failed: {e}"
            else:
                self.dirty = False
                self.save_error = None

    def _has_content(self) -> bool:
        """Anything worth a file (choosing a model for an empty "Untitled" is not)."""
        a = self.tale
        cx = a.context
        return bool(
            a.tree.path() or a.tree.branches or (a.title and a.title != "Untitled")
            or any((cx.instructions, cx.plot_essentials, cx.summary, cx.notes, cx.authors_note.text, cx.world_info))
        )

    @contextmanager
    def _in_view(self, view: str) -> Iterator[None]:
        """Work on another view's settings and document for a moment."""
        before = self.view_mode
        self.view_mode = view
        try:
            yield
        finally:
            self.view_mode = before

    def _seed_chat_settings(self) -> None:
        """The chat view keeps its own settings; until it has a model it
        starts from the story's (e.g. the first chat after a start)."""
        if not self._view_settings["chat"]["model"]:
            self._view_settings["chat"] = dict(self._view_settings["story"])

    def _view_of(self, doc: Tale | Chat | ScenePart) -> str:
        if isinstance(doc, ScenePart):
            return "chronicle"
        return "chat" if isinstance(doc, Chat) else "story"

    def _settings_for(self, doc: Tale | Chat) -> dict[str, Any]:
        """The settings_override values for `doc`'s view as they are now."""
        v = self._view_settings[self._view_of(doc)]
        out: dict[str, Any] = {"connection": v["connection_id"], "model": v["model"]}
        for key, attr in SAVED_SETTINGS.items():
            out[key] = v[attr]
        return out

    def _store_settings(self, doc: Tale | Chat) -> bool:
        """Record `doc`'s view's settings in it. True if anything changed.
        Nothing is recorded before a model is chosen."""
        values = self._settings_for(doc)
        if not values["model"]:
            return False
        so = doc.settings_override
        changed = False
        for key, value in values.items():
            if value is None:
                changed |= so.pop(key, None) is not None
            elif so.get(key) != value:
                so[key] = value
                changed = True
        branch = doc.tree.active_branch_data()
        if branch is not None:
            snap = self._branch_snapshot(doc)
            if branch.get("settings") != snap:
                branch["settings"] = snap
                changed = True
        return changed

    def _branch_snapshot(self, doc: Tale | Chat) -> dict[str, Any] | None:
        """All top bar settings of `doc`'s view, for a named branch. Unlike
        settings_override every key is written (null = the default: Auto preset,
        the connection's API mode, the preset's thinking, no effort), so a
        branch never takes a value from the layer under it. None before a model
        is chosen."""
        values = self._settings_for(doc)
        if not values["model"]:
            return None
        return {"preset": doc.settings_override.get("preset"), **values}

    def _remember_model(self) -> None:
        """Record the current view's settings in its document, and the model in the app state."""
        if self.app_state is not None:
            self.app_state.update(connection=self.connection_id, model=self.model)
        if self._store_settings(self.doc):
            self._changed()

    def _restore_model(self, doc: Tale | Chat | None = None) -> str | None:
        """Switch `doc`'s view (not necessarily the one shown) to the settings
        stored in it. Returns a note if the model cannot be restored."""
        doc = doc or self.tale
        with self._in_view(self._view_of(doc)):
            # The layers: the preset's defaults, then settings_override, then
            # the active branch's settings (section 4.2).
            so = dict(doc.settings_override)
            branch = doc.tree.active_branch_data()
            bs = (branch or {}).get("settings") or {}
            so.update(bs)
            model, conn = so.get("model"), so.get("connection")
            if not model:
                return None
            if conn and conn not in self.connections:
                what = {"chat": "chat", "chronicle": "chronicle"}.get(self._view_of(doc), "tale")
                return f"this {what} was used on the connection {conn!r}, which is not configured; the model was not switched"
            if "preset" in bs:  # the branch's preset choice (None: Auto) is the document's now
                if bs["preset"]:
                    doc.settings_override["preset"] = bs["preset"]
                else:
                    doc.settings_override.pop("preset", None)
            ctx_default = self._default_context()
            if conn and conn != self.connection_id:
                self.connection_id = conn
                self.mode_override = None
            self.model = model
            self._sync_preset()  # the preset's defaults first, then what the document saved
            self._follow_context(ctx_default)
            mode = so.get("mode")
            if mode in MODES:
                self.mode_override = None if mode == self.profile.mode else mode
            elif "mode" in so and mode is None:
                self.mode_override = None
            for key in ("context_size", "max_output"):
                value = so.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    setattr(self, SAVED_SETTINGS[key], value)
            if "thinking" in so and (so["thinking"] is None or isinstance(so["thinking"], bool)):
                self.thinking_requested = so["thinking"]
            if "effort" in so and (so["effort"] is None or isinstance(so["effort"], str)):
                self.effort = so["effort"]
            if self.app_state is not None:
                self.app_state.update(connection=self.connection_id, model=self.model)
        return None

    def _replace_tale(self, tale: Tale, name: str | None) -> None:
        if self._attach_packages(tale) and name is not None and self.store is not None and self.autosave:
            try:  # its code moved into packages: the file holds references from now on
                self.store.save(name, tale)
            except (OSError, StorageError):
                pass
        self.tale = tale
        self.tale_name = name
        self._auto_file = name is None
        self.open_note = self._restore_model()
        if self.app_state is not None and name is not None:
            self.app_state.update(last_tale=name)
        self.dirty = False
        self.save_error = None
        self._pending["story"] = None
        self._runaway["story"] = None
        self.tale_rev += 1
        self._sync_preset()

    def list_tales(self) -> list[dict[str, Any]]:
        try:
            return [a.to_dict() for a in self._store().list()]
        except OSError as e:
            raise SessionError(f"cannot list tales: {e}") from e

    # ---- new documents: Settings › General (section 21) ----------------- #

    def _fresh_tale(self, title: str) -> Tale:
        u = self.user_settings
        return Tale(title=(title or "").strip() or "Untitled", context=Context(
            instructions=u["new_tale_instructions"], authors_note=AuthorsNote(depth=u["new_tale_an_depth"]),
            pov=Pov(mode=u["new_tale_pov"])))

    def _fresh_chat(self, attached: Attachment | None) -> Chat:
        u = self.user_settings
        return Chat(attached=attached, system_prompt=self._chat_default_prompt(attached is not None),
                    reference=dict(u["new_chat_reference"]))

    # A chat's default system prompt depends on whether it is attached (section 16, 2026-12-13).
    def _chat_default_prompt(self, attached: bool) -> str:
        return self.user_settings["chat_system_prompt_attached" if attached else "new_chat_system_prompt"]

    def _chat_prompt_defaults(self, attached: bool) -> set[str]:
        """The texts that count as an untouched default for this state: the built-in and Settings' value."""
        return {DEFAULT_SYSTEM_PROMPT_ATTACHED if attached else DEFAULT_SYSTEM_PROMPT, self._chat_default_prompt(attached)}

    def _set_chat_attachment(self, attached: Attachment | None) -> None:
        """Attach or detach the open chat. A prompt still equal to the other
        state's default is swapped for this state's; an edited one is kept and
        flagged (the chat panel offers Use the default)."""
        chat = self.chat
        was, now = chat.attached is not None, attached is not None
        chat.attached = attached
        if was == now or chat.is_creator:
            return
        if chat.system_prompt in self._chat_prompt_defaults(was) and chat.system_prompt not in self._chat_prompt_defaults(now):
            chat.system_prompt = self._chat_default_prompt(now)
            self._chat_prompt_kept = False
        else:
            self._chat_prompt_kept = chat.system_prompt not in self._chat_prompt_defaults(now)

    def chat_prompt_note(self) -> str | None:
        """Why the open chat's prompt may not suit it: written for the other state (None: it fits)."""
        chat = self.chat
        if chat.is_creator:
            return None
        attached = chat.attached is not None
        if chat.system_prompt in self._chat_prompt_defaults(attached):
            return None
        if self._chat_prompt_kept or chat.system_prompt in self._chat_prompt_defaults(not attached):
            return f"This prompt was written for an {'unattached' if attached else 'attached'} chat."
        return None

    def _apply_default_model(self) -> None:
        """A new document in the current view: Settings' `default_model` when
        it is a fixed connection + model (else the last one used stays)."""
        ref = self.user_settings["default_model"]
        if not isinstance(ref, dict):
            return
        if ref["connection"] not in self.connections:
            self.open_note = (f"the default model's connection {ref['connection']!r} (Settings) is not configured; "
                              "the last model used stays")
            return
        self._configure(connection=ref["connection"], model=ref["model"])
        if self.app_state is not None:
            self.app_state.update(connection=self.connection_id, model=self.model)

    def new_tale(self, title: str = "") -> None:
        self._idle()
        self._replace_tale(self._fresh_tale(title), None)
        with self._in_view("story"):
            self._apply_default_model()
            self._store_settings(self.tale)

    def import_tale(self, data: Any, filename: str | None = None) -> dict[str, Any]:
        """Import a KoboldAI Lite save / AI Dungeon export as a new tale.

        With autosave on it gets its own file right away (named after the title,
        never overwriting another one); otherwise it stays unsaved.
        """
        self._idle()
        try:
            result = import_save(data, filename)
        except ImportError_ as e:
            raise SessionError(str(e)) from e
        self._replace_tale(result.tale, None)
        self.view_mode = "story"
        self._tale_changed()
        self._sync_preset()
        return {**result.to_dict(), "saved_as": self.tale_name}

    def open_tale(self, name: str) -> None:
        self._idle()
        try:
            tale = self._store().load(name)
        except StorageError as e:
            raise SessionError(str(e), 404 if isinstance(e, TaleNotFound) else 400) from e
        self._replace_tale(tale, name)
        self._note_migrations()

    def _note_migrations(self) -> None:
        """Files the stores updated on loading (the summary layer, 2026-11-30):
        the notes join the startup notes and the open note."""
        notes = []
        for store in (self.store, getattr(self, "chronicle_store", None)):
            if store is not None and getattr(store, "notes", None):
                notes += store.notes
                store.notes.clear()
        if not notes:
            return
        self.startup_notes += notes
        text = " ".join(notes)
        self.open_note = f"{self.open_note} · {text}" if self.open_note else text

    def save_tale(self, name: str | None = None, *, overwrite: bool = False) -> str:
        """Save under `name` (save as), the current name, or a name from the title.

        Writing to a different existing file needs `overwrite`; the current file never does.
        """
        store = self._store()
        self.check_writable("tale")
        target = (name or "").strip() or self.tale_name or name_from_title(self.tale.title)
        self._store_settings(self.tale)  # the file records the model it is played with
        try:
            if target != self.tale_name and store.exists(target) and not overwrite:
                raise SessionError(f"a tale named {target!r} already exists", 409)
            store.save(target, self.tale)
        except StorageError as e:
            raise SessionError(str(e)) from e
        except OSError as e:
            raise SessionError(f"save failed: {e}", 500) from e
        self.tale_name = target
        self.dirty = False
        self.save_error = None
        if self.app_state is not None:
            self.app_state.update(last_tale=target)
        return target

    def duplicate_tale(self, title: str | None = None) -> str:
        """Save a copy of the open tale under a new title and open the copy.

        The copy's file is named after its title (default "<title> (copy)").
        The original file is left as it is (with autosave it already has every
        change). Chats stay attached to the original. Returns the file name.
        """
        self._idle()
        store = self._store()
        title = (title or "").strip() or f"{self.tale.title or 'Untitled'} (copy)"
        try:
            target = unique_name(store, name_from_title(title))
        except StorageError as e:
            raise SessionError(str(e)) from e
        copy = Tale.from_dict(self.tale.to_dict())
        copy.drop_unknown()  # a newer file's copy is in this version's format (SPEC section 4.5)
        copy.title = title
        try:
            store.save(target, copy)
        except (OSError, StorageError) as e:
            raise SessionError(f"could not save the copy: {e}", 500) from e
        self._replace_tale(copy, target)
        return target

    def export_tale(self) -> dict[str, Any]:
        """The open tale as a tale file (for Save as…: a download)."""
        self._store_settings(self.tale)
        if self.packages is not None:
            self.packages.externalize(self.tale.scripts.items)  # an export carries references, not code
        return {"name": self.tale_name or name_from_title(self.tale.title), "data": self.tale.to_dict(),
                "warnings": self.export_warnings()}

    # ---- export to other platforms (section 15, 2026-12-04) ------------- #

    def export_lite(self, instructions: str = "omit") -> dict[str, Any]:
        """The open tale as a KoboldAI Lite save, with the warnings the dialog
        shows before saving. Read-only."""
        if instructions not in LITE_INSTRUCTIONS:
            raise SessionError(f"instructions must be one of {', '.join(LITE_INSTRUCTIONS)}")
        cx = context_at(self.tale.context, self.tale.tree.path())
        data, warnings = to_kobold_lite(
            self.tale, LiteExportOptions(instructions=instructions, pov_line=pov_line_of(cx, self.settings) or ""))
        title = self.tale.title or "Untitled"
        return {"filename": name_from_title(f"{title} (Lite)") + ".json", "data": data, "warnings": warnings,
                "turns": len(data["actions"]) + (1 if data["prompt"] else 0), "cards": len(data["worldinfo"])}

    def export_story_cards(self, include_script_cards: bool = False) -> dict[str, Any]:
        """The open tale's enabled cards at the cursor as AI Dungeon story cards."""
        tree = self.tale.tree
        cx = context_at(self.tale.context, tree.path())
        cards = cards_at(cx.world_info, snapshot_at(tree))
        return self._story_cards_result(self.tale.title or "Untitled", cards, include_script_cards)

    def _story_cards_result(self, title: str, cards: list[Any], include_script_cards: bool) -> dict[str, Any]:
        data, warnings = to_aid_story_cards(cards, include_script_cards)
        return {"filename": name_from_title(f"{title} story cards") + ".json", "data": data, "warnings": warnings,
                "cards": len(data), "script_cards": sum(1 for e, script in cards if script and e.enabled)}

    def restore_last(self) -> str | None:
        """At startup: the last model, then the last tale (which may switch model). Returns a message."""
        state = self.app_state
        if state is None:
            return None
        conn, model = state.get("connection"), state.get("model")
        if conn in self.connections:
            for view in VIEWS:
                with self._in_view(view):
                    self.connection_id = conn
                    self.model = model or None
                    self._sync_preset()
        notes: list[str] = []
        last_chat = state.get("last_chat")
        if last_chat and self.chat_store is not None:
            try:
                self.open_chat(last_chat, switch_view=False)
            except SessionError as e:
                notes.append(f"could not reopen the last chat: {e}")
        last_chronicle = state.get("last_chronicle")
        if last_chronicle and self.chronicle_store is not None:
            try:
                self.open_chronicle(last_chronicle, switch_view=False)
            except SessionError as e:
                notes.append(f"could not reopen the last chronicle: {e}")
        last = state.get("last_tale")
        if last and self.store is not None:
            try:
                self.open_tale(last)
            except SessionError as e:
                notes.append(f"could not reopen the last tale {last!r}: {e}")
            else:
                notes.append(f"reopened {last!r}" + (f" ({self.open_note})" if self.open_note else ""))
        if state.get("last_view") in VIEWS:
            self.view_mode = state.get("last_view")
            self._sync_preset()
        return "; ".join(notes) or None

    def delete_tale(self, name: str) -> None:
        if name == self.tale_name:
            self._idle()
        try:
            self._store().delete(name)
        except StorageError as e:
            raise SessionError(str(e), 404) from e
        if self.app_state is not None and self.app_state.get("last_tale") == name:
            self.app_state.update(last_tale=None)
        if name == self.tale_name:
            # The open one is gone: open the most recently changed other one, else a new, empty one.
            for info in sorted(self._store().list(), key=lambda a: a.modified, reverse=True):
                if info.error is None:
                    try:
                        self._replace_tale(self._store().load(info.name), info.name)
                        return
                    except StorageError:
                        continue
            self.new_tale()

    # ------------------------------------------------------------------ #
    # Export for discussion (docs/plans/2026-11-19-discussion-export.md)
    # ------------------------------------------------------------------ #

    def export_options(self) -> ExportOptions:
        """The include options last used (remembered in app_state.json)."""
        raw = self.app_state.get("export_options") if self.app_state else None
        try:
            return ExportOptions.from_dict(json.loads(raw) if raw else {})
        except ValueError:
            return ExportOptions()

    def export_text(self, scope: dict[str, Any] | None = None, options: dict[str, Any] | None = None,
                    *, remember: bool = False) -> dict[str, Any]:
        """The open tale's story, or part of it, as Markdown to discuss in
        a chat. Read-only. `scope`: `branch` (a branch id; default: the
        current branch, root to cursor), then `start` / `end` (turn numbers
        on that path, 1-based) or `last` (the last N turns)."""
        scope = scope if isinstance(scope, dict) else {}
        tree = self.tale.tree
        branch_name = None
        head = tree.cursor
        if scope.get("branch"):
            try:
                b = tree.get_branch(str(scope["branch"]))
            except ValueError as e:
                raise SessionError(str(e), 404) from e
            head, branch_name = b["head"], b["name"]
        elif tree.active_branch:
            branch_name = tree.get_branch(tree.active_branch)["name"]
        path = tree.path(head)
        total = len(path)

        def number(key: str) -> int | None:
            v = scope.get(key)
            if v in (None, ""):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                raise SessionError(f"{key} must be a turn number") from None

        start, end, last = number("start"), number("end"), number("last")
        if last is not None:
            start, end = max(1, total - last + 1), total
        start = start or 1
        end = total if end is None else end
        if total and not (1 <= start <= end <= total):
            raise SessionError(f"the turns go from T1 to T{total}: T{start}–T{end} is not a range of them")
        opts = ExportOptions.from_dict(options) if options is not None else self.export_options()
        if remember and options is not None and self.app_state is not None:
            self.app_state.update(export_options=json.dumps(opts.to_dict()))
        partial = total and (start > 1 or end < total)
        label = "excerpt" if partial else ("branch" if scope.get("branch") else "current branch")
        result = export_markdown(
            self.tale, path, opts, start=start, end=end, scope=label, branch=branch_name,
            exported=datetime.now().strftime("%Y-%m-%d"), whole_word=self.settings.wi_whole_word,
        )
        what = f"T{result.start}-T{result.end}" if partial else (branch_name or "current branch")
        filename = name_from_title(f"{self.tale.title or 'Untitled'} - {what}") + ".md"
        return {**result.to_dict(), "filename": filename, "options": opts.to_dict(),
                "has_scripts": bool(self.tale.scripts.items)}

    # ------------------------------------------------------------------ #
    # Library: every tale and chat in one file (backup / transfer)
    # ------------------------------------------------------------------ #

    def export_library(self) -> dict[str, Any]:
        """All saved tales, chats and chronicles; the open ones as they are now
        (unsaved changes included). Chronicles carry the planning prompt when
        it is not the built-in one (section 20)."""
        out: dict[str, Any] = {
            "format": LIBRARY_FORMAT,
            "version": LIBRARY_VERSION,
            "exported": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tales": {},
            "chats": {},
            "chronicles": {},
        }
        skipped: list[str] = []
        exported: dict[str, Tale] = {}  # for the warnings
        if self.packages is not None:
            self.packages.externalize(self.tale.scripts.items)  # references, not code
        for store, key, noun in ((self.store, "tales", "tale"), (self.chat_store, "chats", "chat")):
            if store is None:
                continue
            for info in store.list():
                if info.error:
                    skipped.append(f"{noun} {info.name}: {info.error}")
                    continue
                try:
                    doc = store.load(info.name)
                    # A newer file (SPEC section 4.5) travels as it is.
                    out[key][info.name] = store.raw(info.name) if doc.newer else doc.to_dict()
                    if key == "tales":
                        exported[info.name] = doc
                except StorageError as e:
                    skipped.append(f"{noun} {info.name}: {e}")
        if self.tale_name and not self.tale.newer:
            out["tales"][self.tale_name] = self.tale.to_dict()
            exported[self.tale_name] = self.tale
        elif not self.tale_name and self._has_content() and not self.tale.newer:
            base, n = name_from_title(self.tale.title), 2
            name = base
            while name in out["tales"]:
                name, n = f"{base} ({n})", n + 1
            out["tales"][name] = self.tale.to_dict()
        if self.chat.tree.path() and not self.chat.newer:
            out["chats"][self.chat_id] = self.chat.to_dict()
        if self.chronicle_store is not None:
            for info in self.chronicle_store.list():
                if info.error:
                    skipped.append(f"chronicle {info.name}: {info.error}")
                    continue
                try:
                    doc = self.chronicle_store.load(info.name)
                    out["chronicles"][info.name] = (self.chronicle_store.raw(info.name) if doc.newer
                                                    else self.chronicle_export_dict(doc))
                    exported[f"chronicle:{info.name}"] = doc
                except StorageError as e:
                    skipped.append(f"chronicle {info.name}: {e}")
        if self.chronicle_name and not self.chronicle.newer:
            out["chronicles"][self.chronicle_name] = self.chronicle_export_dict(self.chronicle)
            exported[f"chronicle:{self.chronicle_name}"] = self.chronicle
        if skipped:
            out["skipped"] = skipped
        if not self.tale_name and self._has_content() and not self.tale.newer:
            exported[""] = self.tale
        warnings = self.export_warnings(list(exported.values()))
        if warnings:
            out["warnings"] = warnings
        return out

    def import_library(self, data: Any) -> dict[str, Any]:
        """Add the tales, chats and chronicles of a library file. Never
        overwrites: an identical file is skipped, a different one with the same
        name is added as "name (2)" (chats get a new id), and chats follow their
        tale's new name. A chronicle's planning prompt is never stored: when it
        differs from the local one, the report offers it (`planning_prompt`)."""
        if not isinstance(data, dict) or data.get("format") != LIBRARY_FORMAT:
            raise SessionError(f"not a Tale Buffet library file (expected 'format': '{LIBRARY_FORMAT}')")
        # `newer`: documents of a newer format version, skipped (SPEC section 4.5).
        report: dict[str, Any] = {"added": [], "renamed": [], "identical": [], "errors": [], "newer": []}
        try:
            newer_library = formats.check("library", data)
        except formats.FormatError as e:
            raise SessionError(str(e)) from e
        if newer_library:
            report["newer"].append(f"the library file was {formats.newer_short('library', newer_library)}: "
                                   "what this version can read is imported")
        # A tale or chronicle that is here under another name: its chats follow it.
        renamed: dict[str, dict[str, str]] = {"tale": {}, "chronicle": {}}

        prompts: dict[str, list[str]] = {}  # a chronicle's planning prompt -> the chronicles carrying it

        def digest(doc: Any) -> str:
            if isinstance(doc, Chronicle):
                return content_key(doc)
            return json.dumps(doc.to_dict(), sort_keys=True, ensure_ascii=False)

        def load_chronicle(raw: Any) -> Chronicle:
            raw, prompt = split_planning_prompt(raw)
            doc = Chronicle.from_dict(raw)
            if prompt is not None:
                prompts.setdefault(prompt, []).append(doc.title)
            return doc

        def stored(store: TaleStore) -> dict[str, str]:
            """What the store holds already, by content: {digest: name}. A document
            that is here under any name (e.g. "Tale (2)" from an earlier import of
            the same library) is not added again."""
            out: dict[str, str] = {}
            for info in store.list():
                if info.error:
                    continue
                try:
                    out.setdefault(digest(store.load(info.name)), info.name)
                except (StorageError, OSError):
                    continue
            return out

        parts = (
            ("tales", self.store, Tale.from_dict, "tale"),
            ("chronicles", self.chronicle_store, load_chronicle, "chronicle"),
            ("chats", self.chat_store, Chat.from_dict, "chat"),  # last: they follow renamed tales and chronicles
        )
        for key, store, loader, noun in parts:
            items = data.get(key)
            if items is None and key == "tales":
                items = data.get("adventures")  # version 1
            items = items or {}
            if not isinstance(items, dict):
                report["errors"].append(f"'{key}' is not an object")
                continue
            if items and store is None:
                report["errors"].append(f"no {noun} storage configured: {len(items)} {key} not imported")
                continue
            try:
                have = stored(store) if items else {}
            except OSError as e:
                report["errors"].append(f"cannot read the {key} folder: {e}")
                continue
            for name, doc_data in items.items():
                try:
                    newer = formats.check(noun, doc_data)
                except formats.FormatError as e:
                    report["errors"].append(f"{noun} {name}: {e}")
                    continue
                if newer:
                    report["newer"].append(f"{noun} {name}: {formats.newer_short(noun, newer)}, so it was skipped")
                    continue
                try:
                    doc = loader(doc_data)
                    if noun == "tale" and self.packages is not None and doc.scripts.items:
                        # As saving would: compared and stored with references, not code.
                        self.packages.externalize(doc.scripts.items)
                    try:
                        name = validate_name(str(name))
                    except StorageError:
                        name = new_chat_id() if noun == "chat" else name_from_title(getattr(doc, "title", ""))
                    # A chat is known as it is in the file, or as an earlier import
                    # stored it: attached to its tale's (chronicle's) name here.
                    same = have.get(digest(doc))
                    if noun == "chat" and doc.attached and doc.attached.name in renamed[doc.attached.kind]:
                        doc.attached.name = renamed[doc.attached.kind][doc.attached.name]
                        same = same or have.get(digest(doc))
                    target = name
                    if same is not None:
                        report["identical"].append(f"{noun} {name}" + (f" (here as {same})" if same != name else ""))
                        if noun in renamed and same != name:
                            renamed[noun][name] = same
                        continue
                    if store.exists(name):
                        target = new_chat_id() if noun == "chat" else unique_name(store, name)
                        while noun == "chat" and store.exists(target):
                            target = target + "-2"
                    store.save(target, doc)
                    have[digest(doc)] = target
                except (ValueError, TypeError, AttributeError, OSError) as e:  # ModelError / TreeError / StorageError
                    report["errors"].append(f"{noun} {name}: {e}")
                    continue
                if target != name:
                    report["renamed"].append(f"{noun} {name} → {target}")
                    if noun in renamed:
                        renamed[noun][name] = target
                else:
                    report["added"].append(f"{noun} {name}")
        differing = {p: names for p, names in prompts.items() if p != self.planning_prompt}
        if differing:
            first = next(iter(differing))
            report["planning_prompt"] = {"prompt": first,
                                         "chronicles": [n for names in differing.values() for n in names]}
        return report

    # ------------------------------------------------------------------ #
    # Chats
    # ------------------------------------------------------------------ #

    def _chat_store(self) -> TaleStore:
        if self.chat_store is None:
            raise SessionError("no chat storage configured")
        return self.chat_store

    def _chat_saved(self) -> bool:
        return self.chat_store is not None and self.chat_store.exists(self.chat_id)

    def _chat_changed(self) -> None:
        """Chats are always autosaved, once they have a turn (no empty files)."""
        if self.chat_store is None or self.chat.newer:  # a newer chat is read-only (section 4.5)
            return
        if not self.chat.tree.path() and not self._chat_saved():
            return
        try:
            self.chat_store.save(self.chat_id, self.chat)
        except (OSError, StorageError) as e:
            self.chat_save_error = f"chat autosave failed: {e}"
        else:
            self.chat_save_error = None
            if self.app_state is not None:
                self.app_state.update(last_chat=self.chat_id)

    def _replace_chat(self, chat: Chat, chat_id: str) -> None:
        self._chat_auto = False
        self._chat_prompt_kept = False
        self.chat = chat
        self.chat_id = chat_id
        self.chat_save_error = None
        self._pending["chat"] = None
        self._runaway["chat"] = None
        self.chat_rev += 1

    def _chat_tale(self, name: str) -> Tale | None:
        """A tale a chat is about: the open one (live), else read from its file (cached)."""
        if name == self.tale_name:
            return self.tale
        if self.store is None:
            return None
        mtime = self.store.modified(name)
        cached = self._ref_cache.get(name)
        if cached and mtime is not None and cached[0] == mtime:
            return cached[1]
        try:
            tale = self.store.load(name)
        except StorageError:
            return None
        if mtime is not None:
            self._ref_cache[name] = (mtime, tale)
        return tale

    def _chat_chronicle(self, name: str) -> Chronicle | None:
        """A chronicle a chat is about: the open one (live), else read from its file (cached)."""
        if name == self.chronicle_name:
            return self.chronicle
        store = self.chronicle_store
        if store is None:
            return None
        mtime = store.modified(name)
        cached = self._chron_ref_cache.get(name)
        if cached and mtime is not None and cached[0] == mtime:
            return cached[1]
        try:
            chron = store.load(name)
        except StorageError:
            return None
        if mtime is not None:
            self._chron_ref_cache[name] = (mtime, chron)
        return chron

    def chat_target(self) -> tuple[Chronicle | None, Scene | None, str | None]:
        """The chronicle the chat is about, the scene it reads, and a note.
        Following (`scene` None): the scene open in the chronicle (the open
        chronicle's, else the one its file had open last: `current_scene`).
        A fixed scene that was deleted falls back to following, with a note."""
        name = self.chat.chronicle_name
        chron = self._chat_chronicle(name) if name else None
        if chron is None:
            return None, None, None
        want = self.chat.attached.scene
        if want and want in chron.scenes:
            return chron, chron.scenes[want], None
        sid = chron.current_scene if chron.current_scene in chron.scenes else chron.root_scene
        note = "The scene this chat was about was deleted: it follows the open scene now." if want else None
        return chron, chron.scenes[sid], note

    def chat_reference(self) -> Tale | ChronicleRef | None:
        """What the chat's prompt reads: the attached tale with the values in
        effect at its cursor, or the attached chronicle scene, read at its
        cursor (the summary layer, section 10.1). None: not attached, or unreadable."""
        a = self.chat.attached
        if a is None:
            return None
        if a.kind == "chronicle":
            chron, scene, _ = self.chat_target()
            return ChronicleRef(chron, self._scene_at(scene)) if chron is not None else None
        tale = self._chat_tale(a.name)
        return self._tale_at(tale.tree.path(), tale) if tale is not None else None

    def chat_view(self) -> dict[str, Any]:
        a = self.chat.attached
        title = scene_view = None
        missing = False
        if a is not None and a.kind == "chronicle":
            chron, scene, note = self.chat_target()
            missing = chron is None
            if chron is not None:
                title = chron.title
                scene_view = {
                    "id": scene.id, "title": scene.title, "n": len(chron.chain(scene)),
                    "follows": a.scene is None or note is not None, "note": note,
                    "open": a.name == self.chronicle_name,
                    "scenes": [{"id": s.id, "title": s.title, "depth": chron.depth(s)} for s in chron.order()],
                }
        elif a is not None:
            tale = self._chat_tale(a.name)
            missing = tale is None
            title = tale.title if tale is not None else None
        return {
            "id": self.chat_id,
            "title": self.chat.title,
            "system_prompt": self.chat.system_prompt,
            # This state's default (attached or not; Settings' value), for Reset / Use the default.
            "default_system_prompt": (self.user_settings["creator_system_template"] if self.chat.is_creator
                                      else self._chat_default_prompt(a is not None)),
            "prompt_note": self.chat_prompt_note(),
            "reference": dict(self.chat.reference),
            "attached": a.to_dict() if a else None,
            "attached_title": title,
            "attached_missing": missing,
            "scene": scene_view,
            "saved": self._chat_saved(),
            "save_error": self.chat_save_error,
            "rev": self.chat_rev,
            "modified": stored_modified(self.chat_store, self.chat_id),
            "guard": self._guard("chat"),
            "storage": self.chat_store is not None,
            "read_only": self._read_only_note(self.chat, "chat"),
            # A Creator chat (section 22): the Review setup text, the size warning.
            "role": self.chat.role,
            "creator": {"review_template": self.user_settings["creator_review_template"],
                        "warning": self.creator_size_warning()} if self.chat.is_creator else None,
        }

    def list_chats(self) -> list[dict[str, Any]]:
        try:
            return [c.to_dict() for c in self._chat_store().list()]
        except OSError as e:
            raise SessionError(f"cannot list chats: {e}") from e

    def new_chat(self, *, attach: bool = True) -> None:
        """A fresh chat, attached to the open tale if it has a name. Saved with its first turn."""
        self._idle()
        attached = Attachment("tale", self.tale_name) if attach and self.tale_name else None
        chat = self._fresh_chat(attached)
        self._seed_chat_settings()
        with self._in_view("chat"):
            self._apply_default_model()
        self._store_settings(chat)  # the chat view's settings: the chat records the model it is used with
        self._replace_chat(chat, new_chat_id())
        self.view_mode = "chat"
        self._sync_preset()

    def open_chat(self, chat_id: str, *, switch_view: bool = True) -> None:
        self._idle()
        try:
            chat = self._chat_store().load(chat_id)
        except StorageError as e:
            raise SessionError(str(e), 404 if isinstance(e, TaleNotFound) else 400) from e
        self._replace_chat(chat, chat_id)
        if switch_view:
            self.view_mode = "chat"
        note = self._restore_model(chat)
        if self.view_mode == "chat":
            self.open_note = note
        if self.app_state is not None:
            self.app_state.update(last_chat=chat_id)
        self._sync_preset()

    def duplicate_chat(self) -> str:
        """A copy of the open chat under a new id, opened (Duplicate of a
        newer chat, SPEC section 4.5: the copy is in this version's format)."""
        self._idle()
        store = self._chat_store()
        copy = Chat.from_dict(self.chat.to_dict())
        copy.drop_unknown()
        chat_id = new_chat_id()
        try:
            store.save(chat_id, copy)
        except (OSError, StorageError) as e:
            raise SessionError(f"could not save the copy: {e}", 500) from e
        self._replace_chat(copy, chat_id)
        if self.app_state is not None:
            self.app_state.update(last_chat=chat_id)
        return chat_id

    def delete_chat(self, chat_id: str) -> None:
        self._idle()
        try:
            self._chat_store().delete(chat_id)
        except StorageError as e:
            raise SessionError(str(e), 404) from e
        if self.app_state is not None and self.app_state.get("last_chat") == chat_id:
            self.app_state.update(last_chat=None)
        if chat_id == self.chat_id:
            self._replace_chat(self._fresh_chat(Attachment.read(self.chat.attached)), new_chat_id())

    def update_chat(
        self,
        *,
        title: str | None = None,
        system_prompt: str | None = None,
        reference: dict[str, Any] | None = None,
        attached: str | dict[str, Any] | None = None,
        detach: bool = False,
        guard: str | None = None,
    ) -> None:
        """Change chat settings (allowed while generating: the running request is already built).
        `attached`: a tale name, or `{kind, name, scene}` (a chronicle, and a
        scene id or None: follow the open scene).
        `guard`: the chat the sender believes is open; a mismatch is refused."""
        self._check_guard("chat", guard)
        self._chat_auto = False
        if reference is not None:
            try:
                self.chat.reference = normalize_reference({**self.chat.reference, **reference})
            except ModelError as e:
                raise SessionError(str(e)) from e
        if title is not None:
            self.chat.title = title.strip() or DEFAULT_CHAT_TITLE
        if system_prompt is not None:
            self.chat.system_prompt = system_prompt
            self._chat_prompt_kept = False
        if detach:
            self._set_chat_attachment(None)
        elif attached is not None:
            try:
                a = Attachment.read(attached)
            except ModelError as e:
                raise SessionError(str(e)) from e
            if a is None:
                self._set_chat_attachment(None)
            elif a.kind == "tale":
                if self.store is None or not self.store.exists(a.name):
                    raise SessionError(f"no tale named {a.name!r}", 404)
                self._set_chat_attachment(a)
            else:
                chron = self._chat_chronicle(a.name)
                if chron is None:
                    raise SessionError(f"no chronicle named {a.name!r}", 404)
                if a.scene is not None and a.scene not in chron.scenes:
                    raise SessionError(f"no scene {a.scene!r} in that chronicle", 404)
                self._set_chat_attachment(a)
        self._chat_changed()

    def _chat_scene_id(self) -> str | None:
        """The scene the chat reads (a chronicle attachment), for the log."""
        scene = self.chat_target()[1]
        return scene.id if scene is not None else None

    # ---- Copy to the story (section 16; targets 2026-12-13) --------------- #

    CHRONICLE_COPY_FIELDS = ("plot_essentials", "authors_note", "summary", "world_info", "outline")
    TALE_COPY_FIELDS = ("summary", "plot_essentials", "world_info")

    def _chat_copy_target(self, target: Any) -> Attachment:
        """Where a copy goes: `target` ({kind, name, scene?}, chosen in the
        page's picker), else the chat's attachment. An unattached chat must
        name one: never the open document by default."""
        if target is None:
            if self.chat.attached is None:
                raise SessionError("this chat is not attached to a story: choose the tale or chronicle to send to")
            return Attachment.read(self.chat.attached)  # type: ignore[return-value]
        try:
            a = Attachment.read(target)
        except ModelError as e:
            raise SessionError(str(e)) from e
        if a is None:
            raise SessionError("choose the tale or chronicle to send to")
        return a

    @staticmethod
    def _copy_scene_of(chron: Chronicle, scene_id: str | None) -> Scene:
        """A chronicle copy's scene: the one named, else the one open in it
        (`current_scene`), else the first."""
        if scene_id and scene_id in chron.scenes:
            return chron.scenes[scene_id]
        return chron.scenes[chron.current_scene if chron.current_scene in chron.scenes else chron.root_scene]

    @contextmanager
    def _chronicle_swapped(self, chron: Chronicle, name: str) -> Iterator[None]:
        """Work on a saved chronicle that is not open, through the same scene
        actions as the open one, and save it; the open chronicle comes back
        unchanged (no await in between: nothing else runs meanwhile)."""
        before = (self.chronicle, self.chronicle_name, self._chronicle_auto_file, self.chronicle_save_error)
        self.chronicle, self.chronicle_name, self._chronicle_auto_file = chron, name, False
        self.chronicle_save_error = None
        try:
            yield
            if self.chronicle_save_error:
                raise SessionError(f"could not save {chron.title or name!r}: {self.chronicle_save_error}", 500)
        finally:
            self.chronicle, self.chronicle_name, self._chronicle_auto_file, self.chronicle_save_error = before
            self._chron_ref_cache.pop(name, None)

    def copy_targets(self) -> dict[str, Any]:
        """The picker of an unattached chat's copies: every saved tale and
        chronicle, newest first; a chronicle with the scene its copies go to."""
        tales: list[dict[str, Any]] = []
        chronicles: list[dict[str, Any]] = []
        if self.store is not None:
            tales = [{"name": t.name, "title": t.title or t.name, "modified": t.modified}
                     for t in self.store.list() if not t.error]
        if self.chronicle_store is not None:
            for info in self.chronicle_store.list():
                if info.error:
                    continue
                chron = self._chat_chronicle(info.name)
                if chron is None:
                    continue
                scene = self._copy_scene_of(chron, None)
                chronicles.append({"name": info.name, "title": info.title or info.name, "modified": info.modified,
                                   "scene": {"id": scene.id, "n": len(chron.chain(scene)), "title": scene.title}})
        for rows in (tales, chronicles):
            rows.sort(key=lambda r: r["modified"], reverse=True)
        return {"tales": tales, "chronicles": chronicles,
                "fields": {"tale": list(self.TALE_COPY_FIELDS), "chronicle": list(self.CHRONICLE_COPY_FIELDS)}}

    def chat_copy(self, field: str, text: str, *, target: Any = None, guard: str | None = None) -> dict[str, Any]:
        """Copy a chat reply (or a selection of it) into a tale or a chronicle
        scene: `target` (the page's picker), else the chat's attachment.
        Story summary and Plot Essentials (appended after a blank line;
        chronicles also the Author's Note), World Info (a new enabled card
        without keys), Outline (chronicles: its list items become pending
        beats; refused on a fixed path like other beat edits). The same
        action as the matching edit; a document that is not open is changed
        in its file without switching to it. `guard`: the chat the page shows.
        Returns {kind, name, title, open, scene?, scene_title?, entry?}."""
        self._check_guard("chat", guard)
        a = self._chat_copy_target(target)
        fields = self.TALE_COPY_FIELDS if a.kind == "tale" else self.CHRONICLE_COPY_FIELDS
        if field not in fields:
            if field in self.CHRONICLE_COPY_FIELDS:
                raise SessionError("the Author's Note and the Outline can be sent to a chronicle only")
            raise SessionError(f"field must be one of {fields}")
        text = (text or "").strip()
        if not text:
            raise SessionError("nothing to copy")
        if a.kind == "tale":
            return self._copy_to_tale(a.name, field, text)
        return self._copy_to_chronicle(a, field, text)

    def _copy_to_tale(self, name: str, field: str, text: str) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": "tale", "name": name, "open": name == self.tale_name}
        if name == self.tale_name:  # through the open session, so the page stays in sync
            self.check_writable("tale")
            tale = self.tale
        else:
            try:
                tale = self._store().load(name)
            except StorageError as e:
                raise SessionError(str(e), 404 if isinstance(e, TaleNotFound) else 400) from e
            if tale.newer:
                raise SessionError(formats.refusal("tale"), 409)
        if field == "world_info":
            out["entry"] = self._add_world_info_to(tale, text).to_dict()
        else:
            self._append_to_tale(tale, field, text)
        if out["open"]:
            self._tale_changed()
        else:
            try:
                self._store().save(name, tale)
            except (OSError, StorageError) as e:
                raise SessionError(f"could not save {tale.title or name!r}: {e}", 500) from e
            self._ref_cache.pop(name, None)
        out["title"] = tale.title or name
        return out

    def _copy_to_chronicle(self, a: Attachment, field: str, text: str) -> dict[str, Any]:
        if a.name == self.chronicle_name:
            self.check_writable("chronicle")
            scene = self._copy_scene_of(self.chronicle, a.scene)
            return {"kind": "chronicle", "name": a.name, "title": self.chronicle.title or a.name, "open": True,
                    **self._copy_into_scene(scene, field, text)}
        try:
            chron = self._chronicle_store().load(a.name)
        except StorageError as e:
            raise SessionError(str(e), 404 if isinstance(e, TaleNotFound) else 400) from e
        if chron.newer:
            raise SessionError(formats.refusal("chronicle"), 409)
        scene = self._copy_scene_of(chron, a.scene)
        with self._chronicle_swapped(chron, a.name):
            result = self._copy_into_scene(scene, field, text)
        return {"kind": "chronicle", "name": a.name, "title": chron.title or a.name, "open": False, **result}

    def _copy_into_scene(self, scene: Scene, field: str, text: str) -> dict[str, Any]:
        """In `self.chronicle` (open or swapped in): the Scene / World Info tabs' actions."""
        out: dict[str, Any] = {"scene": scene.id, "scene_title": scene.title}
        if field == "outline":
            self.set_scene_outline(scene.id, text=text, how="append")
            return out
        # The values the Scene / World Info tabs show (in effect at the scene's
        # cursor), saved as they save them: update_scene routes a value a
        # summary set to that summary's version, refused on a fixed path.
        ctx = context_at(scene.context, scene.tree.path()).to_dict()
        ctx.pop("outline", None)  # the beat list has its own route
        if field == "world_info":
            entry = WorldInfoEntry(title=_title_from_text(text), keys=[], content=text)
            ctx["world_info"].append(entry.to_dict())
            out["entry"] = entry.to_dict()
        elif field == "authors_note":
            current = ctx["authors_note"].get("text", "").rstrip()
            ctx["authors_note"]["text"] = f"{current}\n\n{text}" if current else text
        else:
            current = ctx[field].rstrip()
            ctx[field] = f"{current}\n\n{text}" if current else text
        self.update_scene(scene.id, context=ctx)
        return out

    def chat_to_scene_input(self, *, target: Any = None, guard: str | None = None) -> dict[str, Any]:
        """→ Story input to a chronicle: the Chronicles view, the Play tab of
        the target scene (`target`, else the chat's attachment), opening the
        chronicle when another is open (the page puts the text into its input box)."""
        self._check_guard("chat", guard)
        self._idle()
        a = self._chat_copy_target(target)
        if a.kind != "chronicle":
            raise SessionError("→ Story input to a tale: open the tale (the page does this)")
        if a.name != self.chronicle_name:
            self.open_chronicle(a.name, switch_view=False)
        scene = self._copy_scene_of(self.chronicle, a.scene)
        self.open_scene(scene.id)
        self.set_scene_tab("play")
        self.set_view("chronicle")
        return {"scene": scene.id, "title": scene.title}

    def _build(
        self,
        path: list[Any],
        preset: dict[str, Any] | None,
        mode: str,
        budget: Budget,
        *,
        thinking: bool,
        pending_input: str | None = None,
        continue_last: bool = False,
        continue_reasoning: bool = False,
        revision: list[tuple[str, str]] | None = None,
        direction: str | None = None,
    ) -> Any:
        """The prompt for the current view (story or chat). `direction`: the
        direction text to send (story view only)."""
        view_preset = chat_prompt_preset(preset) if mode == "chat" else preset
        if self.view_mode == "chronicle":
            scene = self.scene
            if scene.tab == "plan":
                return build_planning_prompt(  # the scene's state at its story's cursor
                    self.chronicle, self._scene_at(scene), path, view_preset, mode, budget,
                    chronicle_settings=self.chronicle_settings, planning_prompt=self.planning_prompt,
                    thinking=thinking, effort=self.effort,
                    pending_input=pending_input, continue_last=continue_last,
                    continue_reasoning=continue_reasoning, revision=revision,
                )
            return build_scene_prompt(
                self.chronicle, self._scene_at(scene, path), path, view_preset, mode, budget,
                settings=dataclasses.replace(self.settings, thinking=thinking, effort=self.effort),
                chronicle_settings=self.chronicle_settings, direction=direction, pending_input=pending_input,
                continue_last=continue_last, continue_reasoning=continue_reasoning, revision=revision,
                world_info=self._world_at(path),
            )
        if self.view_mode == "chat":
            return build_chat_prompt(  # the tale's (scene's) values at its cursor
                self.chat, path, self.chat_reference(), view_preset, mode, budget,
                settings=self._chat_prompt_settings(thinking=thinking, effort=self.effort),
                pending_input=pending_input,
                continue_last=continue_last, continue_reasoning=continue_reasoning, revision=revision,
            )
        return build_prompt(
            self._tale_at(path), path, view_preset, mode, budget,
            settings=dataclasses.replace(self.settings, thinking=thinking, effort=self.effort),
            pending_input=pending_input,
            continue_last=continue_last, continue_reasoning=continue_reasoning, revision=revision,
            world_info=self._world_at(path), direction=direction,
        )

    def _world_at(self, path: list[Any], snapshot: Any = None, *, host: Any = None) -> list[WorldInfoEntry]:
        """The story's World Info at the end of `path`: the user's entries (the
        tale's, or the open scene's, or `host`'s) with the scripts' cards at that point laid over them."""
        host = host or self._script_host()
        snap = snapshot if snapshot is not None else host.snapshot(path[-1].id if path else host.tree.root)
        return effective_world_info(host.cards_at(path), snap)

    def _story_assembly(
        self, path: list[Any], preset: dict[str, Any] | None, mode: str, budget: Budget, *, thinking: bool,
        pending_input: str | None, revision: list[tuple[str, str]] | None, snapshot: Any,
        direction: str | None = None,
    ) -> Any:
        view_preset = chat_prompt_preset(preset) if mode == "chat" else preset
        if self.view_mode == "chronicle":
            return assemble_scene_prompt(
                self.chronicle, self._scene_at(self.scene, path), path, view_preset, mode, budget,
                settings=dataclasses.replace(self.settings, thinking=thinking, effort=self.effort),
                chronicle_settings=self.chronicle_settings, direction=direction, pending_input=pending_input,
                revision=revision, world_info=self._world_at(path, snapshot),
            )
        return assemble_prompt(
            self._tale_at(path), path, view_preset, mode, budget,
            settings=dataclasses.replace(self.settings, thinking=thinking, effort=self.effort),
            pending_input=pending_input,
            revision=revision, world_info=self._world_at(path, snapshot), direction=direction,
        )

    # ------------------------------------------------------------------ #
    # Scripts (section 18)
    # ------------------------------------------------------------------ #

    def _script_host(self, path: list[Any] | None = None) -> ScriptHost:
        """The scripts of the current view: the tale's, or in the Chronicles
        view the chronicle's, on the open scene's story (section 20; also
        while its Plan tab is shown, for the Scripts and World Info tabs).
        Its `world_info`: the user's cards in effect at the end of `path`
        (default: the cursor's path)."""
        if self.view_mode == "chronicle":
            return self._scene_host(self.scene, path)
        tree = self.tale.tree
        return ScriptHost(kind="tale", name=self.tale_name or "", scripts=self.tale.scripts, tree=tree,
                          world_info=context_at(self.tale.context, tree.path() if path is None else path).world_info,
                          context=self.tale.context)

    def _scene_host(self, scene: Any, path: list[Any] | None = None) -> ScriptHost:
        chron = self.chronicle
        cards = context_at(scene.context, scene.tree.path() if path is None else path).world_info
        return ScriptHost(kind="chronicle", name=self.chronicle_name or "", scripts=chron.scripts, tree=scene.tree,
                          world_info=cards, base=chron.base_of(scene), earlier=chron.earlier_turns(scene),
                          context=scene.context)

    # ---- the summary layer (2026-11-30): the values in effect at a turn -- #

    def _tale_at(self, path: list[Any], tale: Tale | None = None) -> Tale:
        """The tale with the Plot Essentials and World Info in effect at the
        end of `path` (a shallow copy for prompts; never stored)."""
        tale = self.tale if tale is None else tale
        ctx = context_at(tale.context, path)
        return tale if ctx is tale.context else dataclasses.replace(tale, context=ctx)

    def _scene_at(self, scene: Any, path: list[Any] | None = None) -> Any:
        """The scene with the values in effect at the end of `path` of its
        story (default: its cursor's path), as `_tale_at`."""
        ctx = context_at(scene.context, scene.tree.path() if path is None else path)
        return scene if ctx is scene.context else dataclasses.replace(scene, context=ctx)

    def _scripts_info(self) -> dict[str, Any]:
        """For the page: are there scripts, are they on, which cannot run."""
        scripts = self._script_host().scripts
        return {
            "present": not scripts.is_empty(),
            "enabled": scripts.enabled,
            "missing": [scripts.name_of(s.id) for s in scripts.items if s.enabled and s.missing],
        }

    def _scripts_changed(self, host: ScriptHost) -> None:
        if host.kind == "chronicle":
            self._chronicle_changed()
        else:
            self._tale_changed()

    def _engine(self) -> Any:
        if self.script_engine is None:
            try:
                self.script_engine = default_engine()
            except ImportError as e:
                raise SessionError("Scripts need the quickjs-ng package: run  pip install -e .  in the app folder.") from e
        return self.script_engine

    def script_cards_view(self) -> dict[str, Any]:
        """For the World Info tab: the cards the scripts control at the cursor
        (their version of a user's card, their own cards, the user's cards they
        hid), and which cards and types they have written anywhere in the tree
        (a chronicle: the open scene's story)."""
        host = self._script_host()
        tree = host.tree
        snap = host.snapshot()
        base = host.world_info
        cards = []
        for entry in effective_world_info(base, snap):
            origin = card_origin(base, snap, entry.id)
            if origin != "user":
                cards.append({**entry.to_dict(), "origin": origin})
        hidden = [e.id for e in base if card_origin(base, snap, e.id) == "script_removed"]
        ids, types = script_touched(tree)
        return {"cards": cards, "hidden": hidden, "touched_ids": sorted(ids), "touched_types": sorted(types)}

    def _card_notices(self, before: Any, after: Any, card_by: dict[str, str] | None = None,
                      host: ScriptHost | None = None) -> list[str]:
        """Notices for the cards that came under the scripts' control in an action.
        `card_by`: card id -> the script that wrote it first in this action."""
        host = host or self._script_host()
        if before is None or after is None:
            return []
        words = {
            "took_over": "{} changed your card “{}”: it is under script control now (World Info, Managed by scripts)",
            "hid": "{} hid your card “{}”: it is not sent from this turn on",
            "added": "{} added the card “{}” (World Info, Managed by scripts)",
        }
        return [words[c["change"]].format((card_by or {}).get(c["id"], "A script"),
                                          (c["title"] or "untitled").replace("\n", " "))
                for c in control_changes(host.world_info, before, after)]

    async def _run_chain(self, engine: Any, hook: str, text: str, world: HookWorld,
                         acc: dict[str, Any], host: ScriptHost) -> ChainOutcome:
        """Run one hook through the scripts in order. Collects into `acc` (lists
        shared with the job): the runs, the scripts' messages, which script wrote
        each card first, and overlaps (new ones also in `acc["overlaps"]`)."""
        try:
            chain = await run_chain_async(engine, host.scripts, hook, text, world)
        except ScriptError as e:
            acc["runs"] += getattr(e, "runs", [])
            raise
        acc["runs"] += chain.records()
        acc["messages"] += chain.messages
        for cid, name in chain.card_by.items():
            acc["card_by"].setdefault(cid, name)
        for note, key in zip(chain.overlaps, chain.overlap_keys):
            acc["runs"].append({"hook": hook, "note": note})
            acc["notes"].append(f"scripts: {note}")
            seen = (host.kind, host.name, *key)
            if seen not in self._overlaps_seen:
                self._overlaps_seen.add(seen)
                acc["overlaps"].append(note)
        return chain

    def scripts_view(self) -> dict[str, Any]:
        """The script code, and the scripts' data at the cursor (for the Scripts
        tab; a chronicle: at the open scene's story cursor)."""
        host = self._script_host()
        snap = host.snapshot()
        base = host.world_info
        cards = []
        for entry in effective_world_info(base, snap):
            origin = card_origin(base, snap, entry.id)
            if origin != "user":
                cards.append({**entry.to_dict(), "origin": origin})
        removed = [e.to_dict() for e in base if card_origin(base, snap, e.id) == "script_removed"]
        scripts = host.scripts
        return {
            "scripts": {"enabled": scripts.enabled, "items": [self._script_view(s) for s in scripts.items]},
            "states": {s.id: snap.state_of(s.id) for s in scripts.items},
            "cards": cards,
            "removed": removed,
            "last": self.last_scripts,
            "guard": self._guard(host.kind),
            "of": host.kind,
        }

    def set_scripts(self, data: Any, *, guard: str | None = None) -> None:
        """Replace the tale's scripts: their order, names, switches and
        packages (allowed while generating: the running action already has its
        code). A script sent without code or package keeps what it has (the
        Scripts tab sends no code); one sent with code gets it (as before
        packages: it is moved into a package when the tale is saved)."""
        host = self._script_host()
        self._check_guard(host.kind, guard)
        try:
            scripts = Scripts.from_dict(data)
        except (ValueError, TypeError) as e:
            raise SessionError(f"invalid scripts: {e}") from e
        items = data.get("items") if isinstance(data, dict) else None
        raw = {i.get("id"): i for i in items or [] if isinstance(i, dict)}
        old = {s.id: s for s in host.scripts.items}
        for s in scripts.items:
            given = raw.get(s.id, {})
            prev = old.get(s.id)
            if prev is not None and (
                (s.package is None and not any(h in given for h in HOOKS))
                or (s.package is not None and s.package.same(prev.package))
            ):
                s.package, s.missing = prev.package, prev.missing
                s.set_code(prev.code())
            elif s.package is not None:
                self._load_package(s)
        # A script that was removed takes its saved state (on every turn; in a
        # chronicle, in every scene) with it.
        gone = {s.id for s in host.scripts.items} - {s.id for s in scripts.items}
        if gone:
            self._idle()
            if host.kind == "chronicle":
                self.chronicle.purge_scripts(gone)
            else:
                purge_script_states(self.tale.tree, gone)
        if host.kind == "chronicle":
            self.chronicle.scripts = scripts
        else:
            self.tale.scripts = scripts
        self._scripts_changed(host)

    # ------------------------------------------------------------------ #
    # Script packages (section 18, docs/plans/2026-11-20-script-packages.md)
    # ------------------------------------------------------------------ #

    def _attach_packages(self, doc: Tale | Chronicle) -> bool:
        """Load the opened tale's (or chronicle's) script code from its
        packages (moving any code of its own into packages first). True if
        references changed."""
        if self.packages is None or not doc.scripts.items:
            return False
        try:
            return self.packages.attach(doc.scripts.items)
        except (OSError, PackageError) as e:
            self.open_note = f"Script packages: {e}"
            return False

    def _load_package(self, script: Script) -> None:
        if self.packages is None:
            script.set_code({})
            script.missing = "no script package folder is set up"
        else:
            self.packages.load(script)

    def _packages(self) -> PackageStore:
        if self.packages is None:
            raise SessionError("no script package folder is set up")
        return self.packages

    def _check_packages(self) -> None:
        """Generation refuses while an enabled script has no code to run
        because its package is missing (principle 5: nothing changes)."""
        scripts = self._script_host().scripts
        for s in scripts.items:
            if s.enabled and s.missing:
                raise SessionError(
                    f"The script \u201c{scripts.name_of(s.id)}\u201d cannot run: {s.missing}. "
                    "Install its package or switch the script off (Scripts tab).", 409)

    def _manifest_of(self, script: Script) -> Manifest | None:
        if self.packages is None or script.package is None:
            return None
        try:
            return self.packages.get(script.package.id, script.package.commit)
        except PackageError:
            return None

    def _script_view(self, s: Script) -> dict[str, Any]:
        """A script for the Scripts tab: its code (read-only there) and its package."""
        m = self._manifest_of(s)
        # A missing package shipped with the app installs from it (no network).
        builtin = (self.packages is not None and s.missing and s.package is not None
                   and self.packages.find_builtin(s.package.id, s.package.commit) is not None)
        return {**s.to_dict(), **s.code(), "missing": s.missing,
                "package_info": m.summary() if m is not None else None, "builtin": bool(builtin)}

    def _script(self, script_id: str) -> Script:
        s = self._script_host().scripts.get(script_id)
        if s is None:
            raise SessionError("no such script (the list changed: reload the tab)", 404)
        return s

    def _package_users(self) -> dict[tuple[str, str], list[str]]:
        """Which saved tales and chronicles (and the open ones) use each
        package commit. Read from the files' references, so it covers files
        not opened. Chronicles are listed as "<name> (chronicle)"."""
        users: dict[tuple[str, str], list[str]] = {}

        def add(key: tuple[str, str], who: str) -> None:
            lst = users.setdefault(key, [])
            if who not in lst:
                lst.append(who)

        for store, suffix in ((self.store, ""), (self.chronicle_store, " (chronicle)")):
            directory = getattr(store, "dir", None)
            if store is None or directory is None:
                continue
            for info in store.list():
                try:
                    data = json.loads((Path(directory) / f"{info.name}.json").read_text(encoding="utf-8"))
                    items = (data.get("scripts") or {}).get("items") or []
                except (OSError, ValueError, RecursionError, AttributeError):
                    continue
                for item in items:
                    pkg = item.get("package") if isinstance(item, dict) else None
                    if isinstance(pkg, dict):
                        add((str(pkg.get("id")), str(pkg.get("commit"))), info.name + suffix)
        for scripts, who in ((self.tale.scripts, self.tale_name or "(the open tale)"),
                             (self.chronicle.scripts, f"{self.chronicle_name} (chronicle)" if self.chronicle_name
                              else "(the open chronicle)")):
            for s in scripts.items:
                if s.package is not None:
                    add((s.package.id, s.package.commit), who)
        return users

    def packages_view(self) -> dict[str, Any]:
        """The installed packages, and which tales use each one."""
        store = self._packages()
        users = self._package_users()
        out = [{**m.summary(), "used_by": users.get((m.id, m.commit), [])} for m in store.list()]
        out.sort(key=lambda p: (p["name"].lower(), p["installed"]))
        builtin = [{**b, "used_by": users.get((b.get("id"), b["source"].get("commit")), [])} for b in store.builtins()]
        return {"packages": out, "errors": dict(store.errors), "builtin": builtin}

    def package_preview(self, location: str, ref: str = "") -> dict[str, Any]:
        """Look a repository up before installing (network: run in a thread)."""
        try:
            return self._packages().preview(location, ref)
        except (PackageError, OSError) as e:
            raise SessionError(str(e)) from e

    def install_package(self, location: str, ref: str = "", hooks: dict[str, Any] | None = None,
                        name: str = "", commit: str = "") -> dict[str, Any]:
        """Install a package commit (network: run in a thread). Changes no tale."""
        try:
            m = self._packages().install(location, ref, hooks, name=name, commit=commit)
        except (PackageError, OSError) as e:
            raise SessionError(str(e)) from e
        return m.summary()

    def install_builtin(self, package_id: str, commit: str) -> dict[str, Any]:
        """Copy a built-in package commit into the store (no network)."""
        try:
            return self._packages().install_builtin(package_id, commit).summary()
        except (PackageError, OSError) as e:
            raise SessionError(str(e)) from e

    def install_missing_builtin(self, script_id: str) -> dict[str, Any]:
        """Install… for a script whose package is missing but shipped with the
        app: install it from the built-in and load the script's code."""
        self._idle()
        self.check_writable("view")  # as use_package: the code would load but never be saved
        s = self._script(script_id)
        if s.package is None:
            raise SessionError("this script has no package")
        pkg = self.install_builtin(s.package.id, s.package.commit)
        self._load_package(s)
        self._scripts_changed(self._script_host())
        return pkg

    def package_from_code(self, name: str, code: dict[str, Any], based_on: str = "", notes: str = "",
                          *, add_script: bool = False, guard: str | None = None) -> dict[str, Any]:
        """New package from code (section 18): a snapshot package made from
        four pasted hooks. With `add_script`, a new script in the open tale (or
        chronicle) runs it, named after the package and switched on."""
        if add_script:
            self.check_writable("view")
            self._check_guard(self._script_host().kind, guard)
        try:
            m = self._packages().from_code(name, code, based_on=based_on, notes=notes)
        except (PackageError, OSError) as e:
            raise SessionError(str(e)) from e
        if add_script:
            return {**m.summary(), "script_id": self.add_package_script(m.id, m.commit)}
        return m.summary()

    def add_package_script(self, package_id: str, commit: str, guard: str | None = None) -> str:
        """A new script at the end of the open tale's (or chronicle's) list,
        named after the package, switched on and running that installed
        commit (Manage scripts › Use script, 2026-12-15). Returns its id."""
        self._idle()
        self.check_writable("view")
        host = self._script_host()
        if guard is not None:
            self._check_guard(host.kind, guard)
        try:
            m = self._packages().get(package_id, commit)
        except PackageError as e:
            raise SessionError(str(e)) from e
        if m is None:
            raise SessionError(f"package {package_id} @ {commit[:7]} is not installed")
        s = Script(id=new_id(), name=m.name, enabled=True)
        host.scripts.items.append(s)
        try:
            self.use_package(s.id, m.id, m.commit)
        except SessionError:
            host.scripts.items.remove(s)
            raise
        return s.id

    def use_package(self, script_id: str, package_id: str, commit: str) -> None:
        """Run `script_id` from an installed package commit (its state is kept)."""
        self._idle()
        self.check_writable("view")
        s = self._script(script_id)
        try:
            m = self._packages().get(package_id, commit)
            if m is None:
                raise PackageError(f"package {package_id} @ {commit[:7]} is not installed")
            code = self._packages().code(m)
        except PackageError as e:
            raise SessionError(str(e)) from e
        s.package = m.ref()
        s.set_code(code)
        s.missing = None
        if not s.name.strip():
            s.name = m.name
        self._scripts_changed(self._script_host())

    def package_updates(self, script_id: str) -> dict[str, Any]:
        """Newer commits of the script's package on its ref (network: run in a thread)."""
        m = self._manifest_of(self._script(script_id))
        if m is None:
            raise SessionError("this script's package is not installed")
        try:
            return {"package": m.summary(), "commits": self._packages().updates(m)}
        except (PackageError, OSError) as e:
            raise SessionError(str(e)) from e

    def install_update(self, script_id: str, commit: str) -> dict[str, Any]:
        """Install another commit of the script's package, with the same hook
        files (network: run in a thread). `use_package` then switches to it."""
        m = self._manifest_of(self._script(script_id))
        if m is None:
            raise SessionError("this script's package is not installed")
        try:
            return self._packages().update(m, commit).summary()
        except (PackageError, OSError) as e:
            raise SessionError(str(e)) from e

    def remove_packages(self, refs: list[dict[str, str]] | None = None) -> list[str]:
        """Remove installed package commits that no saved tale (and not
        the open one) uses: those given, or every unused one. Returns what went."""
        store = self._packages()
        users = self._package_users()
        wanted = None if refs is None else {(r.get("id"), r.get("commit")) for r in refs}
        removed = []
        for m in store.list():
            key = (m.id, m.commit)
            if users.get(key) or (wanted is not None and key not in wanted):
                continue
            store.remove(m.id, m.commit)
            removed.append(f"{m.name} @ {m.commit[:7]}")
        return removed

    def remove_unused_cache(self) -> list[str]:
        """Remove unused, second part: the clones in `scripts/.cache` that no
        installed package uses any more. Returns the folder names."""
        try:
            return self._packages().remove_unused_cache()
        except OSError as e:
            raise SessionError(f"could not clear {self._packages().root / '.cache'}: {e}", 500) from e

    def export_warnings(self, tales: list[Tale | Chronicle] | None = None) -> list[str]:
        """Scripts whose package another PC cannot install (no repository, or a
        clone on this PC): an export carries references, not code. `tales`:
        tales and chronicles (both have a title and scripts)."""
        out = []
        for tale in tales if tales is not None else [self.tale]:
            for s in tale.scripts.items:
                kind = s.package.source.get("type") if s.package else None
                if kind in ("snapshot", "local"):
                    why = "is not from a repository" if kind == "snapshot" else "comes from a clone on this PC"
                    out.append(f"{tale.title or 'Untitled'} / {tale.scripts.name_of(s.id)}: its package {why}, "
                               "so other PCs cannot install it")
        return out

    def adopt_script_card(self, card_id: str) -> WorldInfoEntry:
        """The user takes over a script card (to edit it): it becomes theirs and
        stops changing with Undo and branches."""
        self._idle()
        host = self._script_host()
        try:
            if host.kind == "chronicle":
                # The open scene only: earlier scenes and next scenes already
                # started keep what they have (section 20).
                entry = self.chronicle.adopt_card(self.scene, card_id)
            else:
                entry = adopt_card(self.tale.context.world_info, self.tale.tree, card_id)
        except KeyError as e:
            raise SessionError(str(e.args[0]) if e.args else "no such card", 404) from e
        entry.updated_at = card_time()
        self._scripts_changed(host)
        return entry

    def _script_stop(self, action: str, parent_id: str, typed: str, text: str, snap: Any,
                     acc: dict[str, Any], hook: str, who: str | None, before: Any, host: ScriptHost) -> dict[str, Any]:
        """A hook said `stop`: the player's turn is stored (the text the hook
        returned, often empty, holding the new script data) and nothing is generated."""
        self.last_scripts = acc["runs"]
        tree = host.tree
        kept = False
        if action == "send" and typed:
            if host.kind == "chronicle":  # the scene start snapshot, before its first Play turn
                take_scene_start(self.chronicle, self.scene, parent_id)
            node = tree.add_child(parent_id, "user", text, origin="input",
                                  script_input=typed if text != typed else None)
            host.store(node.id, snap)
            if tree is self.tale.tree:
                self.tale.import_pov_offer = False  # the first new turn after an import (section 15)
            self._changed()
            kept = True
        note = f"{who or 'A script'} stopped the action in its {hook} hook: nothing was generated."
        if not kept:
            note += " Its changes were not kept (there was no player turn to keep them on)."
        notices = self._card_notices(before, snap, acc["card_by"], host) if kept else []
        return {"type": "done", "status": "script_stop", "error": note, "script_messages": acc["messages"],
                "card_notices": notices, "script_overlaps": acc["overlaps"], "flags": [], "state": self.view()}

    # ------------------------------------------------------------------ #
    # Generation
    # ------------------------------------------------------------------ #

    def abort(self) -> bool:
        if self.generating and self._abort is not None:
            self._abort.set()
            return True
        return False

    def resolve_partial(self, keep: bool) -> None:
        self._idle()
        partial, self.pending_partial = self.pending_partial, None
        if partial is None:
            raise SessionError("no partial result to resolve")
        kind = partial.get("partial_kind", "aborted")
        partial["kept_as"] = {"aborted": "aborted", "error": "error"}.get(kind, partial.get("finish_reason"))
        if keep:
            self._commit(partial)
            self._changed()

    async def generate(
        self,
        action: str,
        user_input: str = "",
        *,
        critique: str = "",
        notes: str = "",
        template: str | None = None,
        direction: str = "",
        node_id: str | None = None,
        scene_id: str | None = None,
        pov: dict[str, Any] | None = None,
        run: Mapping[str, Any] | None = None,
        _rerun: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Run one generation, yielding UI events. See module docstring for the rules.

        `direction`: the direction box (section 5), guidance for this reply only.
        Chronicles (section 20): `end_scene` (at `node_id`, default the cursor,
        of the open scene's story), `redo_summary` (the ending `node_id` of
        scene `scene_id`, default the open one) and `scene_update` (the open
        scene's Plan) return their result to the page and store nothing.
        `run`: Change for this request (one-off requests, section 21).
        `_rerun`: set by rerun_failed ({"of": the failed record's timestamp,
        "attempts": the failed attempts to continue from})."""
        self._idle()
        # What to run again when the provider stays busy (rerun_failed).
        call = {"action": action, "user_input": user_input, "critique": critique, "notes": notes,
                "template": template, "direction": direction, "node_id": node_id, "scene_id": scene_id,
                "pov": pov, "run": dict(run) if run is not None else None}
        self._failed_run = None
        req_action = REQUEST_SETTINGS_OF.get(action, action)
        req = self.request_run(req_action, run) if req_action in REQUEST_TYPES else None
        if req is not None and req["error"]:
            raise SessionError(req["error"] + (" (Use the top bar to run it there)" if req["chosen"]["model"] != TOP_BAR else ""))
        if req is None and not self.model:
            raise SessionError("select a model first")
        tree = self.doc.tree
        text = (user_input or "").rstrip()
        if self._chat_like() and action == "send" and not text and tree.cursor_node.role != "user":
            raise SessionError("Type a message first.")
        end_leaf: str | None = None
        target = self.scene if self.view_mode == "chronicle" else None  # the scene End scene / Redo summary works on
        if action == "end_scene":
            if not (self.view_mode == "chronicle" and self.scene.tab == "play"):
                raise SessionError("End scene works on a chronicle scene's story (Play)")
            end_leaf = node_id or tree.cursor
            if end_leaf == tree.root or end_leaf not in tree.nodes:
                raise SessionError("End scene needs a turn of the scene to end at")
            if end_leaf in self.scene.endings:
                raise SessionError("the scene already ends at this turn: use New next scene")
            self._check_not_fixed(end_leaf)
        elif action == "redo_summary":
            if self.view_mode != "chronicle":
                raise SessionError("Redo summary works on a chronicle scene's ending")
            target = self._scene_of(scene_id) if scene_id else self.scene
            end_leaf = node_id
            if end_leaf not in target.endings:
                raise SessionError("Redo summary works on a turn where the scene ended")
            tree = target.tree
        elif action == "scene_update":
            if self.view_mode != "chronicle":
                raise SessionError("Propose updates works on a chronicle scene")
            tree = self.scene.planning  # also from the Play tab (the hint bar)
        elif action == "summarize":
            # Summarize older turns (2026-11-27): `node_id` is the range's last
            # turn (default: about half of the sent history).
            sum_info = self.summarize_info(node_id)
            if not sum_info["available"]:
                raise SessionError(sum_info["reason"], 409 if sum_info["reason"] == SUMMARY_FIXED else 400)
            end_leaf = sum_info["last"]
        elif action == "pov_convert":
            # Convert point of view (2026-11-30, section 15): `pov` is the
            # dialog's {mode, name, card_id}; `template` its template.
            convert = self._pov_convert_target(pov)
        elif action == "pov_convert_card":
            # One second-person World Info entry (2026-12-15, section 15): `pov`
            # is {mode, name, card_id}, the card to convert.
            convert = self._pov_card_target(pov)
        elif action == "creator_propose":
            # The Creator's Propose changes (section 22): the chat as it is,
            # then the request; not a chat turn.
            if self.view_mode != "chat":
                raise SessionError("Propose changes works in a Creator chat")
            creator = self._creator_target()

        if req is not None:  # a one-off request: what Settings › Requests resolved
            match, profile, model, effort = req["_match"], req["_profile"], req["model"], req["effort"]
            preset, thinking = match.preset, req["thinking"]
            context_size, ui_max = req["context_size"], req["max_output"]
        else:
            match, profile, model, effort = self.active_preset(), self.profile, self.model, self.effort
            preset = match.preset
            thinking, _ = self._thinking_state(preset, self.thinking_requested)
            context_size, ui_max = self.context_size, self.max_tokens
        continue_node = None
        continue_reasoning = False
        resume: str | None = None
        mode_warnings: list[str] = []
        revision = None

        if action == "send":
            parent_id = tree.cursor
            self._check_add_child(parent_id)  # also Continue / Begin (no input)
            path = tree.path()
            sibling_of = None
        elif action == "retry":
            node = tree.cursor_node
            if node.role != "assistant":
                raise SessionError("Retry needs an assistant turn at the end of the story")
            self._check_add_child(node.parent)
            parent_id, path, sibling_of, text = node.parent, tree.path(node.parent), node.id, ""
        elif action == "guided_retry":
            node = tree.cursor_node
            if node.role == "assistant":
                self._check_add_child(node.parent)
            ginfo = self.guided_info()
            if not ginfo["available"]:
                raise SessionError(ginfo["reason"])
            try:
                revision = render_revision(template or self.guided_template, node.content, critique, notes,
                                           knowledge_block=self.user_settings["guided_knowledge_block"])
            except GuidedRetryError as e:
                raise SessionError(str(e)) from e
            parent_id, path, sibling_of, text = node.parent, tree.path(node.parent), node.id, ""
        elif action in ("end_scene", "redo_summary", "summarize"):
            parent_id, path, sibling_of, text = end_leaf, tree.path(end_leaf), None, ""
        elif action in ("pov_convert", "pov_convert_card"):
            parent_id, path, sibling_of, text = tree.cursor, tree.path(), None, ""
        elif action == "creator_propose":
            parent_id, path, sibling_of, text = tree.cursor, tree.path(), None, ""
            revision = [(self.user_settings["creator_propose_template"], "creator_propose"),
                        *neutral_part(creator["ctx"], self.settings.pov_neutral_note)]
        elif action == "scene_update":
            # The planning conversation as it is, then the request: not a planning turn.
            parent_id, path, sibling_of, text = tree.cursor, tree.path(), None, ""
            revision = [(self.chronicle_settings.scene_update_template, "scene_update"),
                        *neutral_part(self._scene_at(self.scene).context, self.settings.pov_neutral_note)]
        elif action == "continue":
            self._check_not_fixed(tree.cursor)  # Resume changes the turn
            info = self.continue_info()
            if not info["available"]:
                raise SessionError(info["reason"])
            continue_node = tree.cursor_node
            continue_reasoning = info["reasoning"]
            parent_id, path, sibling_of, text = continue_node.parent, tree.path(), None, ""
            resume = "reasoning" if continue_reasoning else "content"
            # Reasoning-continuation needs the thinking prompt (e.g. Gemma's
            # system trigger); continuing reply text keeps the turn's own state.
            supported = bool(((preset or {}).get("reasoning") or {}).get("supported"))
            thinking = continue_reasoning or (supported and bool(continue_node.reasoning))
        else:
            raise SessionError(f"unknown action {action!r}")

        if action == "continue":
            mode = info["mode"]
        elif req is not None:
            mode, mode_warnings = req["mode"], list(req["mode_warnings"])
        else:
            mode, mode_warnings = self._send_mode(preset)

        # The direction for this reply (section 5, stories only): Send takes the
        # box; Retry the box when it holds text, else the retried reply's own;
        # Guided Retry and Resume the reply's own. Empty input with a direction
        # is Continue / Begin with a direction: no user turn.
        box = (direction or "").strip() or None
        direction = None
        if self._story_like() and action not in CHRONICLE_REQUESTS:
            if action == "send":
                direction = box
            elif action == "retry":
                direction = box or tree.cursor_node.meta.direction
            else:  # guided_retry, continue: the reply being revised / continued
                direction = tree.cursor_node.meta.direction

        self.pending_partial = None
        self.runaway = None
        budget = Budget(context_size, ui_max)
        # Hooks run on a story: a tale, or a chronicle scene's Play part (not
        # Plan, not End scene: section 20). Not on Resume.
        host = self._script_host(path)  # the user's cards as in effect where the new turn goes
        scripts = host.scripts
        hooked = self._story_like() and action != "continue" and action not in CHRONICLE_REQUESTS
        if hooked and scripts.enabled:
            self._check_packages()
        scripted = hooked and scripts.enabled and not scripts.is_empty()
        script_runs: list[dict[str, Any]] = []
        script_notes: list[str] = []
        script_messages: list[str] = []
        acc: dict[str, Any] = {"runs": script_runs, "messages": script_messages, "card_by": {},
                               "overlaps": [], "notes": []}
        typed = text
        snap = snap_in = snap_start = None
        engine = None
        max_chars = int(max(budget.available, 0) * CHARS_PER_TOKEN)
        built = None
        try:
            if scripted:
                engine = self._engine()
                base = host.world_info
                snap = snap_start = host.snapshot(parent_id)
                if action == "send" and text and is_active(scripts, "input"):
                    out = await self._run_chain(engine, "input", text,
                                                HookWorld(snap, base, host.history(path), max_chars), acc, host)
                    snap, text = out.snapshot, out.text.rstrip()
                    if out.stop:
                        yield self._script_stop(action, parent_id, typed, text, snap, acc, "input",
                                                out.stopped_by, snap_start, host)
                        return
                snap_in = snap
                assembly = self._story_assembly(path, preset, mode, budget, thinking=thinking,
                                                pending_input=text or None, revision=revision, snapshot=snap,
                                                direction=direction)
                if is_active(scripts, "context"):
                    view = script_view(assembly)
                    out = await self._run_chain(engine, "context", view.text,
                                                HookWorld(snap, base, host.history(path, text), max_chars), acc,
                                                host)
                    snap = out.snapshot
                    if out.stop:
                        yield self._script_stop(action, parent_id, typed, text, snap, acc, "context",
                                                out.stopped_by, snap_start, host)
                        return
                    assembly, script_notes = apply_script_text(assembly, view, out.text)
                    assembly.warnings += [f"script: {n}" for n in script_notes]
                script_notes += acc["notes"]
                assembly.warnings += acc["notes"]
                built = finish_prompt(assembly)
                if built.budget is not None and built.token_estimate > built.budget:
                    built.warnings.append(
                        f"script: the prompt is over the context budget (~{built.token_estimate} of {built.budget} tokens)")
            elif action == "scene_update":
                built = build_planning_prompt(
                    self.chronicle, self._scene_at(self.scene), path, chat_prompt_preset(preset) if mode == "chat" else preset, mode,
                    budget, chronicle_settings=self.chronicle_settings, planning_prompt=self.planning_prompt,
                    thinking=thinking, effort=effort, revision=revision,
                )
            elif action == "summarize":
                built = self._build_summarize(path, preset, mode, budget, thinking=thinking, effort=effort)
            elif action == "creator_propose":
                built = build_chat_prompt(
                    self.chat, path, self.chat_reference(), chat_prompt_preset(preset) if mode == "chat" else preset,
                    mode, budget, settings=self._chat_prompt_settings(thinking=thinking, effort=effort),
                    revision=revision)
            elif action == "pov_convert":
                built = build_pov_convert_prompt(
                    convert["context"], convert["name"], convert["card"],
                    chat_prompt_preset(preset) if mode == "chat" else preset, mode, budget,
                    template=template if template is not None else self.pov_convert_template,
                    thinking=thinking, effort=effort,
                    mode=convert["mode"], opening=convert["opening"], summary=convert["summary"])
            elif action == "pov_convert_card":
                built = build_pov_card_prompt(
                    convert["card"], convert["mode"], convert["name"],
                    chat_prompt_preset(preset) if mode == "chat" else preset, mode, budget,
                    template=self.user_settings["pov_convert_card_template"], thinking=thinking, effort=effort)
            elif end_leaf is not None:
                built = build_end_scene_prompt(
                    self.chronicle, self._scene_at(target, path), end_leaf, chat_prompt_preset(preset) if mode == "chat" else preset,
                    mode, budget, settings=dataclasses.replace(self.settings, thinking=thinking, effort=effort),
                    chronicle_settings=self.chronicle_settings, world_info=self._world_at(path, host=self._scene_host(target)),
                )
            else:
                built = self._build(
                    path,
                    preset,
                    mode,
                    budget,
                    thinking=thinking,
                    pending_input=text or None,
                    continue_last=action == "continue",
                    continue_reasoning=continue_reasoning,
                    revision=revision,
                    direction=direction,
                )
            fields = request_fields(
                preset, thinking=thinking, effort=effort, fallback_sampling=FALLBACK_SAMPLING, mode=mode,
                thinking_style=profile.thinking_style,
            )
        except ScriptError as e:
            self.last_scripts = [*script_runs, {"hook": e.part, "error": str(e), "logs": e.logs}]
            yield {"type": "done", "status": "error", "error": f"Script error in {e}. Nothing was sent or changed.",
                   "state": self.view()}
            return
        except SessionError as e:
            yield {"type": "done", "status": "error", "error": str(e), "state": self.view()}
            return
        except (PromptError, PresetError) as e:
            yield {"type": "done", "status": "error", "error": str(e), "state": self.view()}
            return
        self.last_scripts = script_runs
        if mode == "text":
            body = {"model": model, "prompt": built.prompt, "max_tokens": ui_max, **fields}
            if built.stop:
                body["stop"] = built.stop
            # The generation prefix may already open the reasoning (DeepSeek's "<think>").
            open_tag = ((preset or {}).get("reasoning") or {}).get("think_open") or ""
            tm = (preset or {}).get("text_mode") or {}
            prefix = tm.get("generation_prefix_thinking" if thinking else "generation_prefix_no_thinking") or ""
            prefilled_open = bool(open_tag) and prefix.endswith(open_tag) and action != "continue"
        else:
            body = {"model": model, "messages": built.messages, "max_tokens": ui_max, **fields}
            prefilled_open = False
        # One-off requests (section 20, 2026-11-27): the prompt was budgeted
        # with the request's Max output reservation; the reply may then use the
        # context that is left. Model, effort and thinking as resolved by
        # Settings › Requests (section 21; the top bar by default).
        task_limit: int | None = None
        if action in CHRONICLE_REQUESTS:
            u = self.user_settings
            task_limit = task_output_limit(context_size, built.token_estimate, ui_max,
                                           u["task_max_output"], u["task_output_margin"])
            body["max_tokens"] = task_limit
        thinking_cfg = ThinkingConfig.from_preset(preset, prefilled_open=prefilled_open) if preset else ThinkingConfig()
        client = self._client_for(profile.id)
        endpoint = ENDPOINTS[mode]
        job = {
            "action": action,
            "parent_id": parent_id,
            "sibling_of": sibling_of,
            "node_id": continue_node.id if continue_node else None,
            "base_content": continue_node.content if continue_node else "",
            "base_reasoning": continue_node.reasoning if continue_node else None,
            "continue_reasoning": continue_reasoning,
            "input": text,
            "model": model,
            "preset": match.id,
            "preset_reason": match.reason,
            "thinking": thinking,
            "mode": mode,
            "endpoint": endpoint,
            "critique": critique.strip() if action == "guided_retry" else None,
            "notes": (notes.strip() or None) if action == "guided_retry" else None,
            "view": self.view_mode,
            # As sent: the connection and the limit may be changed while the reply streams.
            "profile": profile,
            "effort": effort,
            # One-off requests: where model / thinking / effort came from (section 21).
            "settings_source": req["source"] if req is not None else None,
            "run": self.public_run(req) if req is not None else None,
            "max_tokens": body["max_tokens"],
            "max_tokens_reason": "remaining_context" if task_limit is not None else "top_bar",
            "ui_max_tokens": ui_max,
            "prompt_estimate": built.token_estimate,
            "output_retry": None,  # {"refused", "sent", "error"} when a raised limit was refused
            # Scripts: the data after the input hook (for the player's turn) and
            # after the context hook (for the reply, until the output hook runs).
            "scripted": scripted,
            "script_in": snap_in,
            "script_start": snap_start,
            "script_snapshot": snap,
            "script_input": typed if scripted and text != typed else None,
            "script_runs": script_runs,
            "script_notes": script_notes,
            "script_messages": script_messages,
            "script_acc": acc,
            "script_host": host if scripted else None,
            "direction": built.direction,
            # Chronicles: which scene and part; End scene's ending turn.
            "scene": target.id if target is not None else None,
            "part": (action if action in CHRONICLE_REQUESTS else self.scene.tab) if self.view_mode == "chronicle" else None,
            "end_leaf": end_leaf,
            # Summarize: the range offered (its first turn; `end_leaf` is its last).
            "summary_first": sum_info["first"] if action == "summarize" else None,
            # Convert point of view: the target ({mode, name, card_id}).
            "pov_target": {k: convert[k] for k in ("mode", "name", "card_id", "requested")}
            if action in ("pov_convert", "pov_convert_card") else None,
            # The provider was busy (section 7): the attempts it turned away, and
            # what rerun_failed needs to run the request again.
            "attempts": list((_rerun or {}).get("attempts") or []),
            "attempts_made": len((_rerun or {}).get("attempts") or []),
            "waited_s": 0.0,
            "busy": None,  # {"exhausted", "aborted", "elapsed_s", "error"} when it ended busy
            "rerun_of": (_rerun or {}).get("of"),
            "call": call,
            "where": (self.doc.tree, self.doc.tree.cursor),
        }

        self.generating = True
        self._abort = asyncio.Event()
        queue: asyncio.Queue = asyncio.Queue()

        u = self.user_settings
        window = float(u["busy_retry_window_s"])
        window_start: list[float] = []  # the first refusal of this window (_monotonic)
        abort = self._abort

        async def attempt() -> GenerationResult:
            """One request, sent again while the provider turns it away as busy
            before anything arrived (section 7, Busy provider)."""
            while True:
                job["attempts_made"] += 1
                job["busy"] = None  # describes the last attempt only
                res = await run_generation(
                    client, body, endpoint=endpoint, thinking=thinking_cfg,
                    on_event=queue.put_nowait, abort=abort, resume=resume,
                )
                pe = res.provider_error
                if res.status != "error" or pe is None or not pe.busy or not res.nothing_arrived:
                    return res
                now = _monotonic()
                if not window_start:
                    window_start.append(now)
                elapsed = now - window_start[0]
                self._busy_models[(profile.id, model)] = now
                wait = self._busy_wait_s(pe)
                entry = {"at": datetime.now(timezone.utc).isoformat(), "status": pe.status, "code": pe.code,
                         "kind": pe.kind, "message": pe.message, "retry_after_s": pe.retry_after_s,
                         "waited_s": None}
                job["attempts"].append(entry)
                busy = {"exhausted": False, "aborted": False, "elapsed_s": round(elapsed, 1), "error": pe}
                job["busy"] = busy
                if not u["busy_retry"]:
                    return res
                if elapsed + wait > window:  # the next attempt would start after the window
                    busy["exhausted"] = True
                    return res
                entry["waited_s"] = round(wait, 2)
                queue.put_nowait({
                    "type": "retry_wait", "attempt": job["attempts_made"], "kind": pe.kind, "code": pe.code,
                    "message": pe.message, "elapsed_s": round(elapsed, 1), "next_in_s": round(wait, 1),
                    "window_s": window, "model": model, "fallback": self.busy_fallback(profile.id, model),
                })
                if await self._busy_sleep(wait, abort):
                    # Aborted while waiting: nothing arrived, nothing is held.
                    busy["aborted"] = True
                    entry["waited_s"] = round(_monotonic() - now, 2)
                    job["waited_s"] += entry["waited_s"]
                    res.status, res.error, res.error_status, res.provider_error = "aborted", None, None, None
                    return res
                job["waited_s"] += wait
                # The next attempt goes out now: the page stops its countdown.
                queue.put_nowait({"type": "retry_sent", "attempt": job["attempts_made"] + 1, "model": model})

        async def runner() -> GenerationResult:
            nonlocal body
            try:
                res = await attempt()
                if task_limit is not None and task_limit > ui_max and _refused_before_output(res):
                    # The server refused the raised limit: logged, then sent once
                    # more with the top bar's Max output.
                    self._write_log(self._record(client, body, built, res, dict(job)), job["profile"])
                    job["output_retry"] = {"refused": task_limit, "sent": ui_max, "error": res.error}
                    body = {**body, "max_tokens": ui_max}  # a new request: the first one is logged as sent
                    job["max_tokens"] = ui_max
                    res = await attempt()
                return res
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(runner())
        result: GenerationResult | None = None
        try:
            yield {
                "type": "start",
                "action": action,
                "input": text,
                "mode": mode,
                "base": {"node_id": job["node_id"], "content": job["base_content"], "reasoning": job["base_reasoning"]},
                "warnings": [*([] if preset else [FALLBACK_WARNING]), *mode_warnings, *built.warnings],
                "token_estimate": built.token_estimate,
                "budget": built.budget,
                # The one-off requests' output limit, for their dialogs.
                "output_limit": {"max_tokens": task_limit, "cap": self.user_settings["task_max_output"],
                                 "top_bar": ui_max} if task_limit is not None else None,
                "run": job["run"],
            }
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), HEARTBEAT_S)
                except asyncio.TimeoutError:
                    # Nothing from the model yet: tell the browser we are alive.
                    # Some local web filters (antivirus HTTP scanning) hold back
                    # the start of a response until more data follows.
                    yield {"type": "heartbeat"}
                    continue
                if ev is None:
                    break
                if isinstance(ev, dict):  # retry_wait / retry_sent (section 7, Busy provider)
                    yield ev
                    continue
                yield {"type": ev.kind, "text": ev.text}
            result = await task
        finally:
            if result is None:
                # The consumer went away (page reloaded, tab closed): stop the
                # request. It was sent, so it is still logged, and what arrived
                # is held aside like any aborted partial.
                try:
                    self._abort.set()
                    try:
                        result = await task
                    except Exception:
                        result = None
                finally:
                    self.generating = False
                    self._abort = None
                if result is not None:
                    self._conclude(client, body, built, result, job)
        # Still "generating" while the output script runs.
        try:
            if scripted and result.ok and is_active(scripts, "output") and result.parsed.content.strip():
                try:
                    out = await self._run_chain(
                        engine, "output", result.parsed.content,
                        HookWorld(job["script_snapshot"], host.world_info,
                                  host.history(path, job["input"]), max_chars),
                        acc, host,
                    )
                except ScriptError as e:
                    job["script_error"] = f"Script error in {e}"
                    script_runs.append({"hook": e.part, "error": str(e), "logs": e.logs})
                else:
                    model_text = result.parsed.content
                    job["model_text"] = model_text
                    # 2026-12-18: no empty lines left where a script removed
                    # text; the reply carries a mark that a script changed it.
                    result.parsed.content = tidy_gaps(model_text, out.text)
                    job["script_output"] = output_mark(model_text, result.parsed.content)
                    job["script_snapshot"] = out.snapshot
        finally:
            self.generating = False
            self._abort = None
        self.last_scripts = script_runs
        yield self._conclude(client, body, built, result, job)

    def _conclude(
        self, client: ApiClient, body: dict[str, Any], built: Any, result: GenerationResult, job: dict[str, Any]
    ) -> dict[str, Any]:
        """After the stream ended: log the request, then commit the reply or hold a
        partial aside. Returns the "done" event. A provider error gets its
        explanation; a request that ended because the provider was busy is
        kept for rerun_failed (section 7, Busy provider)."""
        done = self._conclude_result(client, body, built, result, job)
        pe = result.provider_error
        cold = result.status == "error" and done.get("error") and pe is not None and pe.kind == COLD \
            and result.nothing_arrived
        if cold:
            # 2026-12-18: what is happening and where, in plain words; the
            # Inspector record keeps the provider's own text.
            where = job["profile"]
            head, text = cold_message(job["model"], where.name, pe.message,
                                      featherless="featherless.ai" in where.base_url.lower())
            done["error"] = f"{head} {text}"
            done["cold"] = {"head": head, "text": text, "model": job["model"],
                            "one_off": job["action"] in CHRONICLE_REQUESTS}
            self._keep_failed_run(job)
        elif result.status == "error" and done.get("error") and pe is not None and pe.explanation:
            hint = self._concurrency_hint(job["profile"]) if pe.kind == CONCURRENCY else explain(pe)
            done["error"] += hint
            if job.get("partial_kind") == "error":
                job["error"] = done["error"]
        busy = job.get("busy")
        if busy is not None and (busy["aborted"] or (result.status == "error" and result.nothing_arrived)):
            err: ProviderError = busy["error"]
            profile: ConnectionProfile = job["profile"]
            fallback = self.busy_fallback(profile.id, job["model"])
            done["retry"] = {
                "exhausted": busy["exhausted"], "aborted": busy["aborted"], "attempts": job["attempts_made"],
                "elapsed_s": busy["elapsed_s"], "window_s": float(self.user_settings["busy_retry_window_s"]),
                "kind": err.kind, "code": err.code, "model": job["model"], "fallback": fallback,
                "one_off": job["action"] in CHRONICLE_REQUESTS,
            }
            self._keep_failed_run(job)
        return done

    def _keep_failed_run(self, job: dict[str, Any]) -> None:
        """Keep a request the provider turned away (busy, or a cold model) for
        rerun_failed: Try again / Keep retrying, or another model."""
        tree, cursor = job["where"]
        self._failed_run = {
            "call": job["call"], "view": job["view"], "tree": tree, "cursor": cursor,
            "model": job["model"], "connection": job["profile"].id, "one_off": job["action"] in CHRONICLE_REQUESTS,
            "attempts": list(job["attempts"]), "record": (self.last_record or {}).get("timestamp"),
        }

    def _busy_wait_s(self, error: ProviderError) -> float:
        """The wait before the next attempt (section 7, Busy provider): the
        concurrency limit every 60 s, a busy model every 2–3 s; a longer
        Retry-After from the provider wins, up to a cap."""
        u = self.user_settings
        ra = error.retry_after_s
        if error.kind == CONCURRENCY:
            base = float(u["concurrency_retry_interval_s"])
            return max(base, min(ra, CONCURRENCY_RETRY_AFTER_CAP_S)) if ra is not None and ra > base else base
        lo, hi = sorted((float(u["capacity_retry_min_s"]), float(u["capacity_retry_max_s"])))
        if ra is not None and ra > hi:
            return min(ra, CAPACITY_RETRY_AFTER_CAP_S)
        return random.uniform(lo, hi)

    @staticmethod
    async def _busy_sleep(seconds: float, abort: asyncio.Event | None) -> bool:
        """Wait between attempts; True when Abort (or the page going away) ended the wait."""
        if abort is None:
            await asyncio.sleep(seconds)
            return False
        try:
            await asyncio.wait_for(abort.wait(), seconds)
        except asyncio.TimeoutError:
            return False
        return True

    def busy_fallback(self, connection_id: str, failing: str | None) -> str | None:
        """The model offered as Switch to … (section 7, Busy provider): the
        first of Settings' fallback models that is not the busy one, is in the
        connection's loaded list or its recent models, and was not busy itself
        in the last 3 minutes. None when none qualifies."""
        listed = self._model_ids.get(connection_id) or set()
        recent = set(self._recent_models().get(connection_id, []))
        now = _monotonic()
        for line in str(self.user_settings["busy_fallback_models"] or "").splitlines():
            mid = line.strip()
            if not mid or mid == failing or (mid not in listed and mid not in recent):
                continue
            seen = self._busy_models.get((connection_id, mid))
            if seen is not None and now - seen < BUSY_RECENT_S:
                continue
            return mid
        return None

    async def rerun_failed(self, model: str | None = None) -> AsyncIterator[dict[str, Any]]:
        """Run the request that ended because the provider was busy (or had not
        loaded the model, 2026-12-18) again, with
        the same inputs (section 7, Busy provider): with the same model (Keep
        retrying: a new window, the attempts continue) or with `model` (Switch
        model: fresh attempts). A story action's new model becomes the
        document's, as in the top bar; a one-off request's applies to it only."""
        self._idle()
        failed = self._failed_run
        if failed is None:
            raise SessionError("there is no request to run again: the provider did not turn it away, or it already ran")
        if failed["view"] != self.view_mode or failed["tree"] is not self.doc.tree \
                or failed["tree"].cursor != failed["cursor"]:
            raise SessionError("the story changed since the request failed: use its button to send it again")
        call = dict(failed["call"])
        model = (model or "").strip() or None
        switch = model is not None and model != failed["model"]
        if switch:
            if failed["one_off"]:
                run = dict(call.get("run") or {})
                run["model"] = {"connection": failed["connection"], "model": model}
                call["run"] = run
            else:
                if self.connection_id != failed["connection"]:
                    self.configure(connection=failed["connection"])
                self.configure(model=model)  # as the top bar: the preset is matched again
        self._failed_run = None
        rerun = {"of": failed["record"], "attempts": [] if switch else failed["attempts"]}
        async for ev in self.generate(**call, _rerun=rerun):
            yield ev

    def _conclude_result(
        self, client: ApiClient, body: dict[str, Any], built: Any, result: GenerationResult, job: dict[str, Any]
    ) -> dict[str, Any]:
        if result.error:  # a server may echo the key in its error: never on the page either
            result.error = redact_text(result.error, [job["profile"].api_key()])
        action = job["action"]
        thinking = job["thinking"]
        continue_reasoning = job["continue_reasoning"]
        # Thinking was asked for but none came back, only reply text: the
        # server may have stripped the end-of-thinking marker (seen with
        # Gemma 4 finetunes on Featherless), so the reply may hold the thinking.
        # Continuing reply text expects no new thinking.
        expects_reasoning = thinking and not (action == "continue" and not continue_reasoning)
        if (
            expects_reasoning
            and result.parsed.content.strip()
            and not (result.parsed.reasoning or "").strip()
        ):
            result.parsed.flags.append(NO_REASONING_FLAG)
        # The inspector shows this record itself: a key the server echoed (in an
        # error, say) is replaced here as in the log line.
        self.last_record = redact(self._record(client, body, built, result, job), [job["profile"].api_key()])
        self._write_log(self.last_record, job["profile"])
        # A model becomes recent on the connection the request went to (section 7),
        # for every request kind; an error or an empty reply does not count.
        if result.status == "completed" and (result.parsed.content.strip() or (result.parsed.reasoning or "").strip()):
            self._remember_recent_model(job["profile"].id, job["model"])
        job["parsed"] = result.parsed
        job["finish_reason"] = result.finish_reason
        if action in ("end_scene", "redo_summary"):
            return self._conclude_end_scene(result, job, built)
        if action == "scene_update":
            return self._conclude_scene_update(result, job)
        if action == "summarize":
            return self._conclude_summarize(result, job, built)
        if action == "pov_convert":
            return self._conclude_pov_convert(result, job)
        if action == "pov_convert_card":
            return self._conclude_pov_card(result, job)
        if action == "creator_propose":
            return self._conclude_creator_propose(result, job)
        parsed = result.parsed
        has_content = bool(parsed.content.strip())
        has_reasoning = bool((parsed.reasoning or "").strip())
        flags = list(parsed.flags)
        if result.finish_reason == "length":
            flags.append(f"stopped at the output limit (max output {job['max_tokens']}): Resume on the reply continues it")
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": flags,
                                "script_messages": list(job.get("script_messages") or [])}
        if result.status == "completed" and job.get("script_error"):
            # The reply arrived but the output script failed: held aside like a
            # partial; Keep stores it as the model wrote it.
            job["partial_kind"] = "script_error"
            job["error"] = job["script_error"]
            self.pending_partial = job
            done["status"] = "error"
            done["error"] = job["script_error"] + ". The reply is held aside: Keep stores it as the model wrote it."
        elif result.status == "completed":
            if has_content or (action == "continue" and has_reasoning):
                node_id = self._commit(job)
                done["node_id"] = node_id
                if job.get("scripted"):
                    acc = job.get("script_acc") or {}
                    done["card_notices"] = self._card_notices(job.get("script_start"), job.get("script_snapshot"),
                                                              acc.get("card_by"), job.get("script_host"))
                    done["script_overlaps"] = list(acc.get("overlaps") or [])
                if parsed.runaway_at is not None:
                    base = job["base_content"] if action == "continue" else ""
                    self.runaway = {"node_id": node_id, "trimmed": base + parsed.trimmed_content()}
                self._changed()
            elif has_reasoning:
                # Thinking only (usually cut off by max output): held aside
                # like an aborted partial, so it can be kept and continued.
                job["partial_kind"] = "cutoff" if result.finish_reason == "length" else "reasoning_only"
                self.pending_partial = job
                done["status"] = "reasoning_only"
            else:
                done["status"] = "empty"
                if action == "continue" and result.finish_reason == "stop":
                    done["error"] = (
                        "The model ended the reply right where it was: it considers this reply complete. "
                        "To move the story on, use Continue (Send with an empty input box: a new turn)"
                    )
                else:
                    done["error"] = "The model returned no reply text; the story was not changed."
        elif result.status == "aborted":
            self._note_dropped(result, job)
            if has_content or has_reasoning:
                self.pending_partial = job
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
            if has_content or has_reasoning:
                # The connection broke mid-stream: what arrived is held aside,
                # like an aborted partial. It enters the story only if kept.
                job["partial_kind"] = "error"
                job["error"] = result.error
                self.pending_partial = job
        done["state"] = self.view()
        return done

    def _conclude_end_scene(self, result: GenerationResult, job: dict[str, Any], built: Any) -> dict[str, Any]:
        """End scene (section 20): the model's summary and World Info
        suggestions go to the page to edit; nothing is stored until Accept."""
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": list(result.parsed.flags)}
        scene = self.chronicle.scenes.get(job["scene"])
        if result.status == "completed" and result.parsed.content.strip() and scene is not None:
            leaf = job["end_leaf"]
            summary, wi = parse_end_scene(result.parsed.content)
            at_end = context_at(scene.context, scene.tree.path(leaf)).world_info  # the cards at the ending
            edits, leftover = parse_wi_edits(wi, at_end)
            cards = {e.id: e for e in at_end}
            rows = []
            for edit in edits:
                row = edit.to_dict()
                card = cards.get(edit.card_id) if edit.card_id else None
                if card is not None:  # for the diff against the current card
                    row["current"] = {"title": card.title, "keys": list(card.keys), "content": card.content}
                rows.append(row)
            out: dict[str, Any] = {
                "scene": scene.id, "leaf": leaf, "summary": summary, "wi_suggestions": leftover, "wi_edits": rows,
                "beats": ending_beats(scene, leaf), "left_out": len(built.dropped_turns),
                "wi_trimmed": END_SCENE_WI_TRIMMED in built.warnings, "redo": job["action"] == "redo_summary",
            }
            if out["redo"]:
                # Next scenes already started from the ending: Accept then starts a
                # new one from the redone summary and leaves them as they are (2026-11-30).
                out["next"] = [{"id": c.id, "title": c.title} for c in self.chronicle.children_of(scene.id, leaf)]
                out["next_title"] = next_scene_title(self.chronicle)
            done["end_scene"] = out
        elif result.status == "completed":
            done["status"] = "empty"
            done["error"] = self._no_text_error(result, job, "The model returned no text for the scene's end")
        elif result.status == "aborted":
            self._note_dropped(result, job)
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
        self._task_notes(result, job, done)
        done["state"] = self.view()
        return done

    def _conclude_summarize(self, result: GenerationResult, job: dict[str, Any], built: Any) -> dict[str, Any]:
        """Summarize older turns (2026-11-27): the summary and the World Info
        card edits go to the page's dialog; nothing is stored until Accept."""
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": list(result.parsed.flags)}
        if result.status == "completed" and result.parsed.content.strip():
            tree, ctx, _ = self._summary_doc()
            ctx = context_at(ctx, tree.path(job["end_leaf"]))  # the values the summary changes
            reply = parse_summarize(result.parsed.content, ctx.world_info)
            done["summarize"] = {
                "first": job["summary_first"], "last": job["end_leaf"], "summary": reply["summary"],
                "plot_essentials": {"proposed": reply["plot_essentials"], "current": ctx.plot_essentials},
                "wi_edits": self._edit_rows(reply["wi_edits"], ctx.world_info), "notes": reply["notes"],
                "left_out": len(built.dropped_turns), "wi_trimmed": SUMMARIZE_WI_TRIMMED in built.warnings,
                "range": self.summarize_info(job["end_leaf"]),
            }
        elif result.status == "completed":
            done["status"] = "empty"
            done["error"] = self._no_text_error(result, job, "The model returned no summary")
        elif result.status == "aborted":
            self._note_dropped(result, job)
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
        self._task_notes(result, job, done)
        done["state"] = self.view()
        return done

    @staticmethod
    def _edit_rows(edits: list[Any], world_info: list[WorldInfoEntry]) -> list[dict[str, Any]]:
        """World Info edits for a dialog, with the current card of each changed one (for the diff)."""
        cards = {e.id: e for e in world_info}
        rows = []
        for edit in edits:
            row = edit.to_dict()
            card = cards.get(edit.card_id) if edit.card_id else None
            if card is not None:
                row["current"] = {"title": card.title, "keys": list(card.keys), "content": card.content}
            rows.append(row)
        return rows

    def _build_summarize(self, path: list[Any], preset: dict[str, Any] | None, mode: str, budget: Budget, *,
                         thinking: bool, effort: str | None = None) -> Any:
        """The Summarize request for `path` (up to the range's last turn): the
        story's system message, the covered turns, the cards and the request."""
        view_preset = chat_prompt_preset(preset) if mode == "chat" else preset
        settings = dataclasses.replace(self.settings, thinking=thinking, effort=effort)
        cs = self.chronicle_settings
        common = dict(settings=settings, template=self.summarize_template, world_info=self._world_at(path),
                      wi_label=cs.end_scene_wi_label, wi_label_triggered=cs.end_scene_wi_label_triggered)
        if self.view_mode == "chronicle":
            scene = self._scene_at(self.scene, path)
            return build_summarize_prompt(
                scene_tale(self.chronicle, scene), path, view_preset, mode, budget, cards=scene.context.world_info,
                scene_kwargs=_scene_kwargs(self.chronicle, scene, settings, cs, path, continuity=False), **common)
        tale = self._tale_at(path)
        return build_summarize_prompt(tale, path, view_preset, mode, budget, cards=tale.context.world_info, **common)

    @staticmethod
    def _no_text_error(result: GenerationResult, job: dict[str, Any], plain: str) -> str:
        """Why a dialog request (End scene, Redo summary, Propose updates) has no
        result. Thinking cut off by the output limit is said as such: a model
        can think through all of max output on these requests (GLM-5.3 at its
        default effort, 2026-11-26)."""
        reasoning = (result.parsed.reasoning or "").strip()
        if reasoning and result.finish_reason == "length":
            return Session._all_on_reasoning(result, job)
        if reasoning:
            return f"{plain} (only thinking, no reply); nothing was changed. The thinking is in the Inspector."
        return f"{plain}; nothing was changed."

    @staticmethod
    def _all_on_reasoning(result: GenerationResult, job: dict[str, Any]) -> str:
        used = (result.usage or {}).get("completion_tokens") or job["max_tokens"]
        return (f"The model used all its output on reasoning ({used:,} tokens). Lower the effort in the top bar, "
                f"or shorten the scene, and Retry. Nothing was changed.")

    @staticmethod
    def _task_notes(result: GenerationResult, job: dict[str, Any], done: dict[str, Any]) -> None:
        """What the one-off dialogs show besides the result: a refused output
        limit, and the reasoning of a result without one (shown collapsed)."""
        retry = job.get("output_retry")
        if retry:
            done["output_note"] = (f"The server refused {retry['refused']:,} output tokens; "
                                   f"sent with {retry['sent']:,}.")
        if done.get("error") and (result.parsed.reasoning or "").strip():
            done["reasoning"] = result.parsed.reasoning

    def _conclude_scene_update(self, result: GenerationResult, job: dict[str, Any]) -> dict[str, Any]:
        """Propose updates (section 20): the proposed Plot Essentials and
        Author's Note go to the page's diff dialog; nothing is stored, and
        the request is not a planning turn."""
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": list(result.parsed.flags)}
        scene = self.chronicle.scenes.get(job["scene"])
        if result.status == "completed" and result.parsed.content.strip() and scene is not None:
            proposed = parse_scene_update(result.parsed.content)
            if all(v is None for v in proposed.values()):
                done["status"] = "empty"
                if (result.parsed.reasoning or "").strip() and result.finish_reason == "length":
                    done["error"] = self._all_on_reasoning(result, job)  # cut off before its sections
                else:
                    done["error"] = ("The reply has no “Plot Essentials” or “Author's Note” section; nothing was "
                                     "changed. The reply is in the Inspector.")
            else:
                done["scene_update"] = {
                    "scene": scene.id, "proposed": proposed,
                    "current": {"plot_essentials": context_at(scene.context, scene.tree.path()).plot_essentials,
                                "authors_note": scene.context.authors_note.text},
                }
        elif result.status == "completed":
            done["status"] = "empty"
            done["error"] = self._no_text_error(result, job, "The model returned no text")
        elif result.status == "aborted":
            self._note_dropped(result, job)
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
        self._task_notes(result, job, done)
        done["state"] = self.view()
        return done

    # ---- Convert point of view (2026-11-30, section 15) ----------------- #

    def _pov_convert_target(self, pov: dict[str, Any] | None) -> dict[str, Any]:
        """The conversion's target from the dialog ({mode, name, card_id}),
        checked: a tale with the offer set, a mode, a protagonist's name."""
        if self.view_mode != "story":
            raise SessionError("Convert point of view works on a tale")
        if not self.tale.import_pov_offer:
            raise SessionError("Convert point of view is offered only after an AI Dungeon or KoboldAI Lite import, "
                               "until the first new turn")
        pov = pov or {}
        try:
            target = Pov.from_dict({"mode": pov.get("mode", "third"),
                                    "protagonist": {"name": pov.get("name") or "", "card_id": pov.get("card_id")}})
        except ModelError as e:
            raise SessionError(str(e)) from e
        if target.mode == "fields":
            raise SessionError("choose a point of view to convert to")
        context = context_at(self.tale.context, self.tale.tree.path())
        card = next((c for c in context.world_info if c.id == target.card_id), None) if target.card_id else None
        if target.card_id and card is None:
            raise SessionError("the protagonist's card is not in the World Info any more")
        name = protagonist(target, context.world_info).name
        if not name:
            raise SessionError("Convert needs the protagonist's name")
        # The dialog's ticks (2026-12-13): the opening turn and the Story summary.
        path = self.tale.tree.path()
        opening = path[0].content if pov.get("opening") and path else None
        summary = self.tale.context.summary if pov.get("summary") and self.tale.context.summary.strip() else None
        requested = [k for k, v in (("opening", opening), ("summary", summary)) if v is not None]
        return {"mode": target.mode, "name": name, "card_id": target.card_id, "card": card, "context": context,
                "opening": opening, "summary": summary, "requested": requested}

    # ---- Second-person World Info entries (2026-12-15, section 15) ------- #

    def _pov_doc_context(self) -> tuple[Any, Any]:
        """The tale's or the open scene's context as in effect at its story's
        cursor, and the document's (scene's) own context."""
        if self.view_mode == "chronicle":
            scene = self.scene
            return context_at(scene.context, scene.tree.path()), scene.context
        if self.view_mode != "story":
            raise SessionError("Converting World Info entries works on a tale or a chronicle scene")
        return context_at(self.tale.context, self.tale.tree.path()), self.tale.context

    def _pov_card_target(self, pov: dict[str, Any] | None) -> dict[str, Any]:
        pov = pov or {}
        context, _ = self._pov_doc_context()
        mode = pov.get("mode") or context.pov.mode
        if mode not in POV_MODES or mode == "fields":
            raise SessionError("choose a point of view to convert to")
        card = next((c for c in context.world_info if c.id == pov.get("card_id")), None)
        if card is None:
            raise SessionError("that World Info entry is not in the World Info any more", 404)
        name = (pov.get("name") or "").strip() or protagonist(context.pov, context.world_info).name
        if not name:
            raise SessionError("Convert needs the protagonist's name")
        return {"mode": mode, "name": name, "card_id": card.id, "card": card, "requested": []}

    def second_person_view(self, context: Any) -> list[dict[str, str]]:
        """The cards the run converts for `context`'s own point of view."""
        return [{"id": c.id, "title": c.title.strip() or "Untitled"}
                for c in second_person_cards(context.world_info, context.pov)]

    def _conclude_pov_card(self, result: GenerationResult, job: dict[str, Any]) -> dict[str, Any]:
        """One card of the run: its rewritten entry goes to the page's review; nothing is stored until Accept."""
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": list(result.parsed.flags)}
        target = job["pov_target"]
        if result.status == "completed":
            entry = parse_pov_card(result.parsed.content)
            if entry is None:
                done["status"] = "empty"
                done["error"] = (self._all_on_reasoning(result, job) if (result.parsed.reasoning or "").strip()
                                 and result.finish_reason == "length"
                                 else self._no_text_error(result, job, "The model returned no entry"))
            else:
                context, _ = self._pov_doc_context()
                card = next((c for c in context.world_info if c.id == target["card_id"]), None)
                done["pov_card"] = {"card_id": target["card_id"], "title": card.title if card else "",
                                    "current": card.content if card else "", "proposed": entry}
        elif result.status == "aborted":
            self._note_dropped(result, job)
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
        self._task_notes(result, job, done)
        done["state"] = self.view()
        return done

    def accept_pov_cards(self, entries: Any, *, guard: str | None = None) -> int:
        """Accept the card run's review: the ticked entries' text only (title,
        keys, type and flags unchanged), saved as the World Info tab saves
        them (a card a summary sets edits that summary's version, section 10.1).
        `entries`: [{id, content}]. Returns how many changed."""
        self._idle()
        if not isinstance(entries, list) or not all(
                isinstance(e, dict) and isinstance(e.get("id"), str) and isinstance(e.get("content"), str)
                for e in entries):
            raise SessionError("entries must be a list of {id, content}")
        new = {e["id"]: e["content"] for e in entries}
        if self.view_mode == "chronicle":
            self._check_guard("chronicle", guard)
            scene = self.scene
            ctx = context_at(scene.context, scene.tree.path()).to_dict()
        else:
            self._check_guard("tale", guard)
            if self.view_mode != "story":
                raise SessionError("Converting World Info entries works on a tale or a chronicle scene")
            ctx = context_at(self.tale.context, self.tale.tree.path()).to_dict()
        gone = set(new) - {c.get("id") for c in ctx["world_info"]}
        if gone:
            raise SessionError(f"{len(gone)} of those World Info entries {'is' if len(gone) == 1 else 'are'} not in "
                               "the World Info any more: nothing was saved", 404)
        changed = 0
        for card in ctx["world_info"]:
            if card.get("id") in new and card.get("content") != new[card["id"]]:
                card["content"] = new[card["id"]]
                changed += 1
        if not changed:
            return 0
        if self.view_mode == "chronicle":
            ctx.pop("outline", None)  # the beat list has its own route
            self.update_scene(self.scene.id, context=ctx)
        else:
            self.update_context(ctx)
        return changed

    def pov_convert_info(self) -> dict[str, Any]:
        """For the dialog: the template, the built-in one and the saved default,
        the card to preselect (one keyed `you`), and whether the tale has turns."""
        context = context_at(self.tale.context, self.tale.tree.path())
        card = you_card([c for c in context.world_info if c.enabled])
        return {
            "available": self.tale.import_pov_offer and self.view_mode == "story",
            "template": self.pov_convert_template,
            "default_template": DEFAULT_POV_CONVERT_TEMPLATE,
            "saved_default": self.user_settings["pov_convert_template"],
            "default_mode": self.user_settings["import_pov_default"],
            "preselect": {"card_id": card.id, "name": card.title.strip()} if card is not None else None,
            "has_turns": len(self.tale.tree.path()) > 0,
            # The optional parts (2026-12-13): offered when there is something to convert.
            "opening": bool(self.tale.tree.path()),
            "summary": bool(self.tale.context.summary.strip()),
            "template_lacks": template_lacks(self.pov_convert_template),
            # Every card the flags would mark on a Third / First person tale; the
            # dialog leaves out the protagonist's (the same check: pov.addresses_you).
            "second_person": [{"id": c.id, "title": c.title.strip() or "Untitled"}
                              for c in context.world_info if addresses_you(c)],
        }

    def set_pov_convert_template(self, template: str | None, *, save_default: bool = False) -> None:
        """The conversion template for this session (None: the built-in one);
        `save_default` also saves it in Settings (`pov_convert_template`), as for Guided Retry."""
        if template is None or not template.strip():
            template = DEFAULT_POV_CONVERT_TEMPLATE
        if save_default:
            self._save_setting("pov_convert_template", None if template == DEFAULT_POV_CONVERT_TEMPLATE else template)
            self._pov_convert_template = None
        else:
            self._pov_convert_template = template

    def set_pov_only(self, pov: dict[str, Any], *, guard: str | None = None) -> None:
        """Set without converting: only `pov` is saved; the offer is cleared."""
        self._idle()
        self._check_guard("tale", guard)
        try:
            target = Pov.from_dict(pov)
        except ModelError as e:
            raise SessionError(str(e)) from e
        cards = context_at(self.tale.context, self.tale.tree.path()).world_info
        self.tale.context.pov = self._checked_pov(target, cards)
        self.tale.import_pov_offer = False
        self._tale_changed()

    def accept_pov_convert(self, accepted: dict[str, Any], *, guard: str | None = None) -> None:
        """Accept the reviewed conversion (one save): the checked fields
        replaced, the card changed or created and pinned, `pov` set, the offer cleared."""
        self._idle()
        self._check_guard("tale", guard)
        if self.view_mode != "story":
            raise SessionError("Convert point of view works on a tale")
        try:
            acc = Accepted.from_dict(accepted)
            converted = apply_pov_convert(context_at(self.tale.context, self.tale.tree.path()), acc)
        except ModelError as e:
            raise SessionError(str(e)) from e
        path = self.tale.tree.path()
        if acc.opening is not None and not path:
            raise SessionError("the story has no opening turn to rewrite")
        data = converted.to_dict()
        data["pov"] = converted.pov.to_dict()
        self.update_context(data)
        if acc.opening is not None and acc.opening != path[0].content:
            # An Edit of the opening turn (section 4.2): content in place, role kept, `meta.edited`.
            self.tale.tree.edit(path[0].id, acc.opening)
        self.tale.import_pov_offer = False
        self._tale_changed()

    def _conclude_pov_convert(self, result: GenerationResult, job: dict[str, Any]) -> dict[str, Any]:
        """Convert point of view: the rewritten fields go to the page's review
        dialog (old against new, per field); nothing is stored until Accept."""
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": list(result.parsed.flags)}
        target = job["pov_target"]
        if result.status == "completed" and result.parsed.content.strip():
            reply = parse_pov_convert(result.parsed.content, target["name"], target.get("requested") or [])
            if reply is None or not has_changes(reply):
                done["status"] = "empty"
                if (result.parsed.reasoning or "").strip() and result.finish_reason == "length":
                    done["error"] = self._all_on_reasoning(result, job)
                else:
                    done["error"] = ("The reply has none of the four sections; nothing was changed. "
                                     "The reply is in the Inspector.")
            else:
                ctx = context_at(self.tale.context, self.tale.tree.path())
                card = next((c for c in ctx.world_info if c.id == target["card_id"]), None) \
                    if target["card_id"] else None
                path = self.tale.tree.path()
                done["pov_convert"] = {
                    "target": target, "proposed": reply,
                    "current": {"instructions": ctx.instructions, "plot_essentials": ctx.plot_essentials,
                                "authors_note": ctx.authors_note.text,
                                "opening": path[0].content if path else "",
                                "summary": self.tale.context.summary,
                                "card": {"title": card.title, "keys": list(card.keys), "content": card.content}
                                if card is not None else None},
                }
        elif result.status == "completed":
            done["status"] = "empty"
            done["error"] = self._no_text_error(result, job, "The model returned no text")
        elif result.status == "aborted":
            self._note_dropped(result, job)
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
        self._task_notes(result, job, done)
        done["state"] = self.view()
        return done

    def _conclude_creator_propose(self, result: GenerationResult, job: dict[str, Any]) -> dict[str, Any]:
        """Propose changes (section 22): the proposal goes to the page's review
        dialog, row by row; nothing is stored until Accept, and the request
        is not a chat turn."""
        done: dict[str, Any] = {"type": "done", "status": result.status, "flags": list(result.parsed.flags)}
        if result.status == "completed" and result.parsed.content.strip():
            try:
                review = self.creator_review(result.parsed.content)
            except SessionError as e:
                review, done["status"], done["error"] = None, "error", str(e)
            if review is not None:
                done["creator_propose"] = review
            elif "error" not in done:
                done["status"] = "empty"
                if (result.parsed.reasoning or "").strip() and result.finish_reason == "length":
                    done["error"] = self._all_on_reasoning(result, job)
                else:
                    done["error"] = ("The reply proposes no changes (every section is “None.” or missing); "
                                     "nothing was changed. The reply is in the Inspector.")
        elif result.status == "completed":
            done["status"] = "empty"
            done["error"] = self._no_text_error(result, job, "The model returned no text")
        elif result.status == "aborted":
            self._note_dropped(result, job)
        else:
            done["error"] = result.error
            if result.connection_lost:
                self._note_dropped(result, job)
        self._task_notes(result, job, done)
        done["state"] = self.view()
        return done

    def _note_dropped(self, result: GenerationResult, job: dict[str, Any]) -> None:
        """The connection closed before the reply ended: the provider probably
        keeps generating to max output. Remember until when (estimated)."""
        profile: ConnectionProfile = job["profile"]
        if not provider_runs_on(profile) or result.first_token_s is None:
            return
        received = result.parsed.content + (result.parsed.reasoning or "")
        secs = estimate_remaining_s(received, result.total_s - result.first_token_s, job["max_tokens"])
        if secs is None:
            return
        until = time.time() + secs
        old = self.provider_busy.get(profile.id)
        if not old or old["until"] < until:
            self.provider_busy[profile.id] = {"until": until, "at": result.started + result.total_s}

    def busy_info(self, connection_id: str | None = None) -> dict[str, Any] | None:
        """The countdown for the current connection, or None once it ran out."""
        cid = connection_id or self.connection_id
        b = self.provider_busy.get(cid)
        if not b:
            return None
        left = b["until"] - time.time()
        if left <= 0:
            del self.provider_busy[cid]
            return None
        return {
            "connection": cid,
            "seconds_left": round(left, 1),
            "since": datetime.fromtimestamp(b["at"]).strftime("%H:%M"),
        }

    def _concurrency_hint(self, profile: ConnectionProfile) -> str:
        b = self.busy_info(profile.id)
        if not b:
            return CONCURRENCY_HINT
        return (
            f" — The provider's concurrency limit is reached. The request whose connection dropped at"
            f" {b['since']} is probably still running there (a dropped connection does not stop it): about"
            f" {_duration(b['seconds_left'])} left, estimated from its speed and max output. Try again after that."
        )

    def _commit(self, job: dict[str, Any]) -> str:
        if job.get("view") == "chronicle":
            scene = self.chronicle.scene(job["scene"])
            doc: Any = ScenePart(self.chronicle, scene, job["part"])
        else:
            doc = self.chat if job.get("view") == "chat" else self.tale
        tree = doc.tree
        if isinstance(doc, Chat) and job["input"] and doc.title == DEFAULT_CHAT_TITLE and not tree.path():
            doc.title = title_from_message(job["input"])
        parsed: ParsedOutput = job["parsed"]
        finish = job.get("kept_as") or job.get("finish_reason")
        if job["action"] == "continue":
            node = tree.get(job["node_id"])
            node.content = job["base_content"] + parsed.content
            if job["continue_reasoning"]:
                node.reasoning = (job["base_reasoning"] or "") + (parsed.reasoning or "")
            node.meta.finish_reason = finish
            node.meta.script_output = merge_marks(node.meta.script_output, job.get("script_output"))
            return node.id
        common = {
            "reasoning": parsed.reasoning, "model": job["model"], "preset": job.get("preset"), "finish_reason": finish,
            "direction": job.get("direction"),
        }
        if isinstance(doc, ScenePart) and job["part"] == "play":
            # The scene start snapshot (2026-11-30): once, before its first Play turn.
            take_scene_start(self.chronicle, doc.scene, job["parent_id"])
        if doc is self.tale:
            self.tale.import_pov_offer = False  # the first new turn after an import (section 15)
        user_node = None
        if job["action"] == "retry":
            node = tree.add_sibling(job["sibling_of"], parsed.content, origin="retry", **common)
        elif job["action"] == "guided_retry":
            node = tree.add_sibling(
                job["sibling_of"], parsed.content, origin="guided_retry",
                guided_retry_critique=job["critique"], guided_retry_notes=job.get("notes"),
                guided_retry_of=job["sibling_of"], **common,
            )
        else:
            parent = job["parent_id"]
            if job["input"]:
                user_node = tree.add_child(parent, "user", job["input"], origin="input",
                                           script_input=job.get("script_input"))
                parent = user_node.id
            node = tree.add_child(parent, "assistant", parsed.content, origin="generation", **common)
        if job.get("script_output"):
            node.meta.script_output = dict(job["script_output"])
        if job.get("scripted"):
            host = self._scene_host(doc.scene) if isinstance(doc, ScenePart) else None
            store = host.store if host is not None else (lambda nid, snap: store_snapshot(tree, nid, snap))
            if user_node is not None and job.get("script_in") is not None:
                store(user_node.id, job["script_in"])
            if job.get("script_snapshot") is not None:
                store(node.id, job["script_snapshot"])
        return node.id

    def set_write_logs(self, on: bool) -> None:
        """Switch request logs on or off (remembered across restarts)."""
        self.write_logs = bool(on)
        if self.app_state is not None:
            self.app_state.update(write_logs="1" if self.write_logs else None)

    def _write_log(self, record: dict[str, Any], profile: ConnectionProfile) -> None:
        """`profile`: the connection the request went to (its key is the one to keep out)."""
        if self.log is None:
            return
        self.log.prune_daily()  # old day files go whether or not logging is on
        if not self.write_logs:
            return
        try:
            if self.view_mode == "chat":
                path = self.log.write(self.chat_id, record, secrets=[profile.api_key()], group="chats")
            elif self.view_mode == "chronicle":
                path = self.log.write(self.chronicle_name, record, secrets=[profile.api_key()], group="chronicles")
            else:
                path = self.log.write(self.tale_name, record, secrets=[profile.api_key()])
        except OSError as e:
            record["log_error"] = f"could not write the log: {e}"
        else:
            record["log_file"] = str(path)

    def _record(
        self, client: ApiClient, body: dict[str, Any], built: Any, result: GenerationResult, job: dict[str, Any]
    ) -> dict[str, Any]:
        profile: ConnectionProfile = job["profile"]
        endpoint = job["endpoint"]
        return {
            "timestamp": datetime.fromtimestamp(result.started or time.time(), timezone.utc).isoformat(),
            "tale": self.tale_name if self.view_mode == "story" else self.chat.tale_name if self.view_mode == "chat" else None,
            **({"about_chronicle": self.chat.chronicle_name, "about_scene": self._chat_scene_id()}
               if self.view_mode == "chat" and self.chat.chronicle_name else {}),
            "chat": self.chat_id if self.view_mode == "chat" else None,
            **({"chronicle": self.chronicle_name, "scene": job.get("scene"), "part": job.get("part")}
               if self.view_mode == "chronicle" else {}),
            **({"part": job["action"]} if job["action"] in ("pov_convert", "pov_convert_card", "creator_propose") else {}),
            "connection": profile.id,
            "action": job["action"],
            "mode": job["mode"],
            # How the thinking switch was written into the request (section 7).
            "thinking_style": profile.thinking_style,
            "url": f"{profile.base_url}/{endpoint}",
            "model": body.get("model"),
            "preset": job["preset"],
            "preset_reason": job["preset_reason"],
            "thinking": job["thinking"],
            **({"effort": job.get("effort"), "settings_source": job["settings_source"]}
               if job.get("settings_source") else {}),
            # The output limit sent and why (2026-11-27): the top bar's, or the
            # remaining context (chronicle one-off requests); with the retry
            # when the server refused the raised one.
            "max_tokens": body.get("max_tokens"),
            "max_tokens_reason": job.get("max_tokens_reason", "top_bar"),
            "prompt_estimate": job.get("prompt_estimate"),
            **({"output_retry": job["output_retry"]} if job.get("output_retry") else {}),
            **({"direction": job["direction"]} if job.get("direction") else {}),
            # The provider turned the request away as busy before it ran
            # (section 7, Busy provider): each refusal, and the totals. The
            # request below was sent for every attempt.
            **({"attempts": job["attempts"],
                "attempt_totals": {"attempts": job.get("attempts_made", 0),
                                   "waited_s": round(job.get("waited_s") or 0.0, 1)}}
               if job.get("attempts") else {}),
            **({"rerun_of": job["rerun_of"]} if job.get("rerun_of") else {}),
            "request": body,
            "curl": client.curl(endpoint, body),
            "prompt": built.to_dict(),
            "status": result.status,
            "error": result.error,
            "finish_reason": result.finish_reason,
            "usage": result.usage,
            "first_token_s": result.first_token_s,
            "total_s": result.total_s,
            "raw_chunks": result.raw_chunks,
            "parsed": {
                "content": result.parsed.content,
                "reasoning": result.parsed.reasoning,
                "runaway_at": result.parsed.runaway_at,
                "flags": result.parsed.flags,
            },
            "scripts": {
                "runs": job.get("script_runs") or [],
                "notes": job.get("script_notes") or [],
                "model_text": job.get("model_text"),  # the reply before the output script, if it ran
                "output": job.get("script_output"),  # {removed, added} when it changed the reply
            } if job.get("scripted") else None,
        }
