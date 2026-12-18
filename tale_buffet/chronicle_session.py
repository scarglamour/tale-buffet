"""The chronicles view of the session (SPEC section 20). A mixin of
`session.Session`: it uses the session's stores, settings and generation.

One chronicle is open at a time (next to the open tale and chat), with one
current scene and, of that scene, one part: the Plan conversation or the
Play story. `ScenePart` makes that part look like a document to the
session's tree actions and generation (`Session.doc` in the chronicle
view): its `tree` is the part's turn tree, its `settings_override` the
chronicle's.

Saving follows the tales' rules (section 4.1): automatic, into
`chronicles/`, the file named after the title once there is something worth
a file, renamed with the title.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from .chronicle import (
    DEFAULT_PLANNING_PROMPT, TABS, Chronicle, Scene, as_beats, beat_title, beats_from_text, check_turn_delete,
    branches_reaching, content_key, fixed_reason, from_tale, outline_at, outline_turn, set_outline, split_planning_prompt, delete_scene, end_scene,
    ending_number, mark_beat, mark_done_up_to, new_chronicle,
    new_next_scene, next_scene_title, redo_ending, rename_scene, upkeep_hint,
)
from .chronicle import MODES as SCENE_MODES
from .errors import SessionError
from .export import CHRONICLE_SCOPES, ChronicleExportOptions, cards_at, export_chronicle
from .model import AuthorsNote, ModelError, WorldInfoEntry, card_time
from .story_summary import context_at, layer_view, purge_layer_card
from .storage import StorageError, TaleNotFound, follows_title, name_from_title, stored_modified, unique_name

DEFAULT_CHRONICLE_TITLE = "Untitled chronicle"


class ScenePart:
    """The open scene's Plan or Play part, shaped like a document."""

    __slots__ = ("chronicle", "scene", "tab")

    def __init__(self, chronicle: Chronicle, scene: Scene, tab: str):
        self.chronicle, self.scene, self.tab = chronicle, scene, tab

    @property
    def tree(self) -> Any:
        return self.scene.planning if self.tab == "plan" else self.scene.tree

    @property
    def settings_override(self) -> dict[str, Any]:
        return self.chronicle.settings_override


class ChronicleMixin:
    # Set by Session.__init__ through _init_chronicles.
    chronicle: Chronicle
    chronicle_name: str | None

    def _init_chronicles(self, chronicle_store: Any) -> None:
        self.chronicle_store = chronicle_store
        self.chronicle = self._fresh_chronicle("")
        self.chronicle_name = None
        self._chronicle_auto_file = True
        self.chronicle_rev = 0
        self.chronicle_save_error: str | None = None

    # ---- the planning prompt: one for all chronicles (Settings' ---------- #
    # ---- `planning_instructions`, section 21) ---------------------------- #

    @property
    def planning_prompt(self) -> str:
        return self.user_settings["planning_instructions"]

    def set_planning_prompt(self, text: str | None) -> None:
        """None or the built-in text: back to the built-in prompt."""
        value = None if text is None or text == DEFAULT_PLANNING_PROMPT else text
        self._save_setting("planning_instructions", value)

    # ---- the open scene ------------------------------------------------ #

    @property
    def scene(self) -> Scene:
        return self.chronicle.current

    def _scene_part(self) -> ScenePart:
        return ScenePart(self.chronicle, self.scene, self.scene.tab)

    def _story_like(self) -> bool:
        """A story is shown: the tale, or a chronicle scene's Play part."""
        return self.view_mode == "story" or (self.view_mode == "chronicle" and self.scene.tab == "play")

    def _chat_like(self) -> bool:
        """A conversation is shown: the chat, or a chronicle scene's Plan part."""
        return self.view_mode == "chat" or (self.view_mode == "chronicle" and self.scene.tab == "plan")

    def _reset_part_state(self) -> None:
        """Another scene or part is shown: a held partial belongs to the old one."""
        self._pending["chronicle"] = None
        self._runaway["chronicle"] = None

    # ---- saving --------------------------------------------------------- #

    def _chronicle_store(self) -> Any:
        if self.chronicle_store is None:
            raise SessionError("no chronicle storage configured")
        return self.chronicle_store

    def _chronicle_has_content(self) -> bool:
        c = self.chronicle
        if (c.title and c.title != DEFAULT_CHRONICLE_TITLE) or c.instructions.strip() or c.notes.strip() or len(c.scenes) > 1:
            return True
        s = self.scene
        ctx = s.context
        return bool(s.tree.path() or s.planning.path() or ctx.outline or ctx.plot_essentials or ctx.summary
                    or ctx.authors_note.text or ctx.world_info)

    def _chronicle_changed(self) -> None:
        store = self.chronicle_store
        if store is None or self.chronicle.newer:  # a newer chronicle is read-only (SPEC section 4.5)
            return
        if self.chronicle_name is None:
            if not (self._chronicle_auto_file and self._chronicle_has_content()):
                return
            try:
                self.chronicle_name = unique_name(store, name_from_title(self.chronicle.title))
            except (OSError, StorageError) as e:
                self.chronicle_save_error = f"autosave failed: {e}"
                return
            self._chronicle_auto_file = False
            self._store_settings(self._scene_part())
            if self.app_state is not None:
                self.app_state.update(last_chronicle=self.chronicle_name)
        try:
            store.save(self.chronicle_name, self.chronicle)
        except (OSError, StorageError) as e:
            self.chronicle_save_error = f"autosave failed: {e}"
        else:
            self.chronicle_save_error = None

    def _replace_chronicle(self, chronicle: Chronicle, name: str | None) -> None:
        # Script code is loaded from the packages by the chronicle store (as
        # for tales, section 18): `JsonFileStore(..., packages=...)`.
        self.chronicle = chronicle
        self.chronicle_name = name
        self._chronicle_auto_file = name is None
        self.chronicle_save_error = None
        self._reset_part_state()
        self.chronicle_rev += 1

    # ---- documents ------------------------------------------------------ #

    def list_chronicles(self) -> list[dict[str, Any]]:
        try:
            return [c.to_dict() for c in self._chronicle_store().list()]
        except OSError as e:
            raise SessionError(f"cannot list chronicles: {e}") from e

    def _seed_chronicle_settings(self) -> None:
        if not self._view_settings["chronicle"].get("model"):
            self._view_settings["chronicle"] = dict(self._view_settings["story"])

    def _fresh_chronicle(self, title: str) -> Chronicle:
        """A new chronicle with Settings' defaults (section 21)."""
        u = self.user_settings
        c = new_chronicle(title or DEFAULT_CHRONICLE_TITLE)
        c.instructions = u["new_chronicle_instructions"]
        c.continuity_turns = u["continuity_turns"]
        c.scenes[c.root_scene].mode = u["new_chronicle_scene_mode"]
        return c

    def new_chronicle(self, title: str = "") -> None:
        self._idle()
        self._replace_chronicle(self._fresh_chronicle(title), None)
        self.view_mode = "chronicle"
        self._seed_chronicle_settings()
        self._apply_default_model()
        self._store_settings(self._scene_part())
        self._sync_preset()
        self._chronicle_changed()

    def open_chronicle(self, name: str, *, switch_view: bool = True) -> None:
        self._idle()
        try:
            chronicle = self._chronicle_store().load(name)
        except StorageError as e:
            raise SessionError(str(e), 404 if isinstance(e, TaleNotFound) else 400) from e
        self._replace_chronicle(chronicle, name)
        if switch_view:
            self.view_mode = "chronicle"
        note = self._restore_model(self._scene_part())
        if self.view_mode == "chronicle":
            self.open_note = note
        self._note_migrations()
        if self.app_state is not None:
            self.app_state.update(last_chronicle=name)
        self._sync_preset()

    def delete_chronicle(self, name: str) -> None:
        self._idle()
        try:
            self._chronicle_store().delete(name)
        except StorageError as e:
            raise SessionError(str(e), 404) from e
        if self.app_state is not None and self.app_state.get("last_chronicle") == name:
            self.app_state.update(last_chronicle=None)
        self._chron_ref_cache.pop(name, None)
        self._reattach_chats("chronicle", name, None)  # its chats are detached (section 16)
        if name == self.chronicle_name:
            self._replace_chronicle(self._fresh_chronicle(""), None)

    def update_chronicle(self, *, title: str | None = None, instructions: str | None = None,
                         planning_prompt: str | None = None, continuity_turns: int | None = None,
                         notes: str | None = None, guard: str | None = None) -> None:
        """The chronicle's own fields (allowed while generating: the running request is built)."""
        self._check_guard("chronicle", guard)
        c = self.chronicle
        if continuity_turns is not None:
            if isinstance(continuity_turns, bool) or not isinstance(continuity_turns, int) or continuity_turns < 0:
                raise SessionError("continuity turns must be a whole number >= 0")
            c.continuity_turns = continuity_turns
        if instructions is not None:
            c.instructions = instructions
        if planning_prompt is not None:
            self.set_planning_prompt(planning_prompt)  # app-wide, not the chronicle's
        if notes is not None:
            c.notes = notes
        if title is not None:
            c.title = title.strip() or DEFAULT_CHRONICLE_TITLE
            self._rename_chronicle_file()
        self._chronicle_changed()

    # ---- files: Export / Import / Duplicate / Convert (2026-11-23) -------- #

    def chronicle_export_dict(self, chronicle: Chronicle) -> dict[str, Any]:
        """A chronicle as it travels: the file as stored, plus the app-wide
        planning prompt when it is not the built-in one."""
        d = chronicle.to_dict()
        if self.planning_prompt != DEFAULT_PLANNING_PROMPT:
            d["planning_prompt"] = self.planning_prompt
        return d

    def export_chronicle(self) -> dict[str, Any]:
        """The file as it travels, with warnings for scripts another PC cannot install."""
        self._store_settings(self._scene_part())
        if self.packages is not None:
            self.packages.externalize(self.chronicle.scripts.items)  # an export carries references, not code
        return {"name": self.chronicle_name or name_from_title(self.chronicle.title),
                "data": self.chronicle_export_dict(self.chronicle), "warnings": self.export_warnings([self.chronicle])}

    def export_chronicle_story_cards(self, include_script_cards: bool = False) -> dict[str, Any]:
        """The open scene's enabled cards at its cursor (summary layer, the
        scripts' cards when ticked) as AI Dungeon story cards (section 15)."""
        scene = self.chronicle.current
        cx = context_at(scene.context, scene.tree.path())
        cards = cards_at(cx.world_info, self.chronicle.snapshot_in(scene))
        title = f"{self.chronicle.title or 'Untitled chronicle'} - {scene.title}"
        return self._story_cards_result(title, cards, include_script_cards)  # type: ignore[attr-defined]

    def planning_prompt_offer(self, prompt: str | None, names: list[str]) -> dict[str, Any] | None:
        """What an import tells the page when a file's planning prompt differs
        from the local one (the page asks: use the file's / keep mine)."""
        if prompt is None or prompt == self.planning_prompt:
            return None
        return {"prompt": prompt, "chronicles": names}

    def import_chronicle(self, data: Any, filename: str | None = None) -> dict[str, Any]:
        """Add a chronicle file (never overwriting) and open it. Identical
        content under any name is not added again."""
        self._idle()
        store = self._chronicle_store()
        if isinstance(data, dict) and data.get("kind") != "chronicle" and isinstance(data.get("tree"), dict):
            raise SessionError("This is a tale: import it in the Tales view.")
        data, prompt = split_planning_prompt(data)
        try:
            chronicle = Chronicle.from_dict(data)
        except (ModelError, ValueError, TypeError) as e:
            raise SessionError(f"not a valid chronicle file: {e}") from e
        if not chronicle.title.strip() and filename:
            chronicle.title = filename.rsplit(".", 1)[0]
        offer = self.planning_prompt_offer(prompt, [chronicle.title])
        if chronicle.newer:
            # A newer file (SPEC section 4.5): shown read-only, not saved; Duplicate makes a copy.
            self._replace_chronicle(chronicle, None)
            self.view_mode = "chronicle"
            self._sync_preset()
            return {"identical": None, "saved_as": None, "planning_prompt": None}
        key = content_key(chronicle)
        for info in store.list():
            if info.error:
                continue
            try:
                if content_key(store.load(info.name)) == key:
                    return {"identical": info.name, "saved_as": None, "planning_prompt": offer}
            except (StorageError, OSError):
                continue
        try:
            name = unique_name(store, name_from_title(chronicle.title))
            store.save(name, chronicle)
        except (OSError, StorageError) as e:
            raise SessionError(f"could not save the chronicle: {e}", 500) from e
        self.open_chronicle(name)
        return {"identical": None, "saved_as": name, "planning_prompt": offer}

    def duplicate_chronicle(self, title: str | None = None) -> str:
        """Save a copy of the open chronicle under a new title and open it."""
        self._idle()
        store = self._chronicle_store()
        title = (title or "").strip() or f"{self.chronicle.title} (copy)"
        self._store_settings(self._scene_part())
        copy = Chronicle.from_dict(self.chronicle.to_dict())
        copy.drop_unknown()  # a newer file's copy is in this version's format (SPEC section 4.5)
        copy.title = title
        try:
            name = unique_name(store, name_from_title(title))
            store.save(name, copy)
        except (OSError, StorageError) as e:
            raise SessionError(f"could not save the copy: {e}", 500) from e
        self.open_chronicle(name)
        return name

    def convert_tale_to_chronicle(self, title: str | None = None) -> dict[str, Any]:
        """A copy of the open tale as Scene 1 of a new chronicle (Player mode,
        Play tab), saved and opened in the Chronicles view. The tale is not changed."""
        self._idle()
        store = self._chronicle_store()
        self._store_settings(self.tale)
        chronicle, warnings = from_tale(self.tale, title or self.tale.title)
        try:
            name = unique_name(store, name_from_title(chronicle.title))
            store.save(name, chronicle)
        except (OSError, StorageError) as e:
            raise SessionError(f"could not save the chronicle: {e}", 500) from e
        self.open_chronicle(name)
        return {"saved_as": name, "warnings": warnings}

    def chronicle_export_options(self) -> ChronicleExportOptions:
        raw = self.app_state.get("export_options_chronicle") if self.app_state else None
        try:
            return ChronicleExportOptions.from_dict(json.loads(raw) if raw else {})
        except ValueError:
            return ChronicleExportOptions()

    def export_chronicle_text(self, scope: dict[str, Any] | None = None, options: dict[str, Any] | None = None,
                              *, remember: bool = False) -> dict[str, Any]:
        """Export for discussion of the open chronicle (section 20). `scope`:
        `kind` chain (default) / scene / range, with `start` / `end` or `last`
        (turn numbers of the current scene) for a range."""
        scope = scope if isinstance(scope, dict) else {}
        kind = scope.get("kind") or "chain"
        if kind not in CHRONICLE_SCOPES:
            raise SessionError(f"scope must be one of {CHRONICLE_SCOPES}")

        def number(key: str) -> int | None:
            v = scope.get(key)
            if v in (None, ""):
                return None
            try:
                return int(v)
            except (TypeError, ValueError):
                raise SessionError(f"{key} must be a turn number") from None

        # `branch`: a named branch of the current scene (its story to the
        # branch's head); default: the story as shown (root to the cursor).
        tree = self.scene.tree
        head = branch_name = None
        if scope.get("branch"):
            try:
                b = tree.get_branch(str(scope["branch"]))
            except ValueError as e:
                raise SessionError(str(e), 404) from e
            head, branch_name = b["head"], b["name"]
        elif tree.active_branch:
            branch_name = tree.get_branch(tree.active_branch)["name"]
        total = len(tree.path(head))
        start, end, last = number("start"), number("end"), number("last")
        if kind == "range":
            if last is not None:
                start, end = max(1, total - last + 1), total
            start, end = start or 1, total if end is None else end
            if total and not (1 <= start <= end <= total):
                raise SessionError(f"the scene's turns go from T1 to T{total}: T{start}–T{end} is not a range of them")
        opts = ChronicleExportOptions.from_dict(options) if options is not None else self.chronicle_export_options()
        if remember and options is not None and self.app_state is not None:
            self.app_state.update(export_options_chronicle=json.dumps(opts.to_dict()))
        result = export_chronicle(
            self.chronicle, opts, scope=kind, start=start or 1, end=end, planning_prompt=self.planning_prompt,
            exported=datetime.now().strftime("%Y-%m-%d"), whole_word=self.settings.wi_whole_word,
            head=head, branch=branch_name,
        )
        what = {"chain": "chain", "scene": self.scene.title}.get(
            kind, f"S{self.chronicle.depth(self.scene) + 1} T{result.start}-T{result.end}")
        filename = name_from_title(f"{self.chronicle.title} - {what}") + ".md"
        return {**result.to_dict(), "filename": filename, "options": opts.to_dict(),
                "has_scripts": bool(self.chronicle.scripts.items)}

    def _rename_chronicle_file(self) -> None:
        name, store = self.chronicle_name, self.chronicle_store
        if not name or store is None or follows_title(name, self.chronicle.title):
            return
        try:
            new = unique_name(store, name_from_title(self.chronicle.title), keep=name)
            if new != name:
                store.rename(name, new)
                self.chronicle_name = new
                self._chron_ref_cache.pop(name, None)
                self._reattach_chats("chronicle", name, new)  # its chats stay attached, as for tales
                if self.app_state is not None and self.app_state.get("last_chronicle") == name:
                    self.app_state.update(last_chronicle=new)
                if self.log is not None:
                    try:
                        self.log.rename(name, new, group="chronicles")
                    except OSError:
                        pass
        except (OSError, StorageError) as e:
            self.chronicle_save_error = f"could not rename the file: {e}"

    # ---- scenes --------------------------------------------------------- #

    def _scene_of(self, scene_id: str | None) -> Scene:
        try:
            return self.chronicle.scene(scene_id)
        except ModelError as e:
            raise SessionError(str(e), 404) from e

    def open_scene(self, scene_id: str) -> None:
        self._idle()
        self._store_settings(self._scene_part())  # the branch being left keeps what it used
        self._scene_of(scene_id)
        if scene_id != self.chronicle.current_scene:
            self.chronicle.current_scene = scene_id
            self._reset_part_state()
            self._follow_branch_settings()
            self._chronicle_changed()

    def set_scene_tab(self, tab: str) -> None:
        self._idle()
        if tab not in TABS:
            raise SessionError(f"tab must be one of {TABS}")
        if tab != self.scene.tab:
            self.scene.tab = tab
            self._reset_part_state()
            self._follow_branch_settings()
            self._chronicle_changed()

    def _follow_branch_settings(self) -> None:
        """The part now shown has an active named branch with settings: the
        top bar takes them (section 4.2 layers: preset, the chronicle's
        settings_override, the branch's). Otherwise the top bar stays: it
        already shows the chronicle's settings."""
        part = self._scene_part()
        branch = part.tree.active_branch_data()
        if branch is None or not branch.get("settings") or self.view_mode != "chronicle":
            return
        note = self._restore_model(part)
        if note:
            self.open_note = note
        self._store_settings(part)

    def update_scene(self, scene_id: str, *, mode: str | None = None, context: dict[str, Any] | None = None,
                     guard: str | None = None, at: str | None = None) -> None:
        """The scene's mode and world state (Scene / World Info tabs). Allowed
        while generating; scenes already started from this one are not affected.
        The Plot Essentials and World Info are as in effect at the turn `at` of
        the scene's story (the cursor when the page's copy was made): a value
        a summary there set edits that summary's version, refused on a fixed
        path (section 20); the rest goes to the scene's own fields."""
        self._check_guard("chronicle", guard)
        scene = self._scene_of(scene_id)
        if mode is not None:
            if mode not in SCENE_MODES:
                raise SessionError(f"mode must be one of {SCENE_MODES}")
            scene.mode = mode
        if context is not None:
            self._set_scene_context(scene, context, at)
        self._chronicle_changed()

    def _set_scene_context(self, scene: Scene, context: dict[str, Any], at: str | None = None) -> None:
        """`update_scene`'s change of the scene's world state, without saving."""
        from .chronicle import SceneContext  # local: keeps the import list short

        try:
            new = SceneContext.from_dict(context)
        except (ModelError, ValueError, TypeError) as e:
            raise SessionError(f"invalid scene context: {e}") from e
        # A card the user deleted is gone for the scripts too, in this
        # scene (section 18): their version must not bring it back.
        chron = self.chronicle
        self._route_context(scene.tree, scene.context, self._layer_path(scene.tree, at), new.plot_essentials,
                            new.world_info, lambda n: fixed_reason(chron, scene, n),
                            lambda cid: chron.purge_card(scene, cid))
        if "outline" in context:
            # The beat list has its own route (set_scene_outline): a context
            # save from the page (Plot Essentials, World Info, …) leaves it.
            scene.context.outline = new.outline
        scene.context.summary = new.summary
        scene.context.authors_note = new.authors_note
        scene.context.pov = self._checked_pov(new.pov if "pov" in context else scene.context.pov,
                                              context_at(scene.context, scene.tree.path()).world_info)

    def set_scene_outline(self, scene_id: str, beats: Any = None, *, text: str | None = None,
                          how: str = "replace", guard: str | None = None) -> None:
        """The scene's beat list from the story's cursor on (its starting list
        while the story has no turns, 2026-11-26): `beats` as the user edited
        it, or `text` (a Plan reply → Outline) made into beats that replace
        the list or are added after it (`how`: replace / append)."""
        self._idle()
        self._check_guard("chronicle", guard)
        scene = self._scene_of(scene_id)
        self._check_beats_turn(scene, None)
        try:
            if text is not None:
                if how not in ("replace", "append"):
                    raise ModelError("how must be replace or append")
                new = beats_from_text(text)
                beats = (outline_at(scene, outline_turn(scene)) if how == "append" else []) + new
            set_outline(scene, as_beats(beats if beats is not None else []))
        except ModelError as e:
            raise SessionError(str(e)) from e
        self._chronicle_changed()

    def rename_scene(self, scene_id: str, title: str) -> None:
        try:
            rename_scene(self.chronicle, scene_id, title)
        except ModelError as e:
            raise SessionError(str(e)) from e
        self._chronicle_changed()

    def delete_scene(self, scene_id: str) -> None:
        self._idle()
        try:
            delete_scene(self.chronicle, scene_id)
        except ModelError as e:
            raise SessionError(str(e)) from e
        self._reset_part_state()
        self._chronicle_changed()

    def accept_end_scene(self, scene_id: str, leaf_id: str, summary: str, wi_suggestions: str = "",
                         next_title: str = "", *, wi_edits: Any = None, guard: str | None = None) -> str:
        """Record the ending (after the user edited the model's result) and
        open the new scene's Plan part. `wi_edits`: the World Info edits the
        user checked, applied to the new scene. Returns the new scene's id."""
        self._idle()
        self._check_guard("chronicle", guard)
        try:
            nxt = end_scene(self.chronicle, scene_id, leaf_id, summary, wi_suggestions, next_title,
                            wi_edits=wi_edits or (), summary_template=self.chronicle_settings.scene_summary_template)
        except ModelError as e:
            raise SessionError(str(e)) from e
        self.chronicle.current_scene = nxt.id
        self._reset_part_state()
        self._chronicle_changed()
        return nxt.id

    def new_next_scene(self, scene_id: str, leaf_id: str, title: str = "", wi_edits: Any = None) -> str:
        """Another next scene from an existing ending (no model call).
        `wi_edits`: the ending's stored edits the user kept checked."""
        self._idle()
        try:
            nxt = new_next_scene(self.chronicle, scene_id, leaf_id, title, wi_edits=wi_edits or (),
                                 summary_template=self.chronicle_settings.scene_summary_template)
        except ModelError as e:
            raise SessionError(str(e)) from e
        self.chronicle.current_scene = nxt.id
        self._reset_part_state()
        self._chronicle_changed()
        return nxt.id

    def accept_redo_summary(self, scene_id: str, leaf_id: str, summary: str, wi_suggestions: str = "",
                            wi_edits: Any = None, next_title: str = "", *, guard: str | None = None) -> str | None:
        """Redo summary, accepted (2026-11-30). An ending no next scene started
        from is replaced in place (returns None). An ending with next scenes
        gets a new version and a new next scene from it, which opens (returns
        its id); the next scenes already started are not changed."""
        self._idle()
        self._check_guard("chronicle", guard)
        try:
            nxt = redo_ending(self.chronicle, scene_id, leaf_id, summary, wi_suggestions, wi_edits or (), next_title,
                              summary_template=self.chronicle_settings.scene_summary_template)
        except ModelError as e:
            raise SessionError(str(e)) from e
        if nxt is not None:
            self.chronicle.current_scene = nxt.id
            self._reset_part_state()
        self._chronicle_changed()
        return nxt.id if nxt is not None else None

    def mark_beat(self, scene_id: str, n: int, status: str, node_id: str | None = None, *,
                  up_to: bool = False, guard: str | None = None) -> None:
        """Set a beat's status at a turn of the scene's story (default: its
        cursor; the starting list while there are no turns), so it follows
        Undo, Retry and branches. `up_to` (Done up to here): beat `n` done,
        the earlier beats not done skipped."""
        self._idle()
        self._check_guard("chronicle", guard)
        scene = self._scene_of(scene_id)
        self._check_beats_turn(scene, node_id)
        try:
            if up_to:
                mark_done_up_to(scene, node_id, n)
            else:
                mark_beat(scene, node_id, n, status)
        except ModelError as e:
            raise SessionError(str(e)) from e
        self._chronicle_changed()

    # ---- scene start snapshots (2026-11-30) -------------------------------- #

    def _scene_start(self, scene_id: str) -> Any:
        scene = self._scene_of(scene_id)
        if scene.start is None:
            raise SessionError("This scene has no start snapshot yet: it is taken at its first Play turn", 404)
        return scene, scene.start

    def scene_start_view(self, scene_id: str) -> dict[str, Any]:
        """Scene start…: what differs between the scene's start snapshot and
        its own fields now (the restore's preview). `layered`: a summary on
        the path sets that value at the cursor, so a restore changes the
        scene's own version, which is hidden there."""
        scene, st = self._scene_start(scene_id)
        own, chron = scene.context, self.chronicle
        layer = layer_view(own, scene.tree.path())
        fields: list[dict[str, Any]] = []

        def add(key: str, label: str, start: Any, now: Any, **extra: Any) -> None:
            if start != now:
                fields.append({"key": key, "label": label, "start": start, "now": now, **extra})

        add("instructions", "AI Instructions", st.instructions, chron.instructions, chronicle=True)
        add("plot_essentials", "Plot Essentials", st.context.plot_essentials, own.plot_essentials,
            layered=layer["plot_essentials"] is not None)
        add("summary", "Opening summary", st.context.summary, own.summary)
        add("authors_note", "Author's Note", st.context.authors_note.to_dict(), own.authors_note.to_dict())
        add("outline", "Outline", [dict(b) for b in st.context.outline], outline_at(scene),
            fixed=fixed_reason(chron, scene, scene.tree.cursor))
        start_cards = {c.id: c for c in st.context.world_info}
        now_cards = {c.id: c for c in own.world_info}
        cards = []
        for c in st.context.world_info:
            now = now_cards.get(c.id)
            if now is None:
                cards.append({"id": c.id, "status": "deleted", "start": c.to_dict(), "now": None})
            elif not c.same_card(now):
                cards.append({"id": c.id, "status": "changed", "start": c.to_dict(), "now": now.to_dict()})
        cards += [{"id": c.id, "status": "added", "start": None, "now": c.to_dict()}
                  for c in own.world_info if c.id not in start_cards]
        for row in cards:
            row["layered"] = row["id"] in layer["cards"]
        return {"scene": scene.id, "turn": st.turn, "created": st.created, "fields": fields, "cards": cards}

    def restore_scene_start(self, scene_id: str, fields: Any = (), restore: Any = (), remove: Any = (), *,
                            guard: str | None = None) -> None:
        """Restore the checked items from the scene start snapshot into the
        scene's own fields (`fields`: names from scene_start_view; `restore`:
        card ids changed or deleted since; `remove`: card ids added since).
        The AI Instructions are the chronicle's. The outline goes to the
        story's cursor (refused on a fixed path, as any beat edit). No Undo:
        the page previews exactly this."""
        self._idle()
        self._check_guard("chronicle", guard)
        scene, st = self._scene_start(scene_id)
        own, chron = scene.context, self.chronicle
        fields, restore, remove = list(fields or ()), list(restore or ()), list(remove or ())
        unknown = set(fields) - {"instructions", "plot_essentials", "summary", "authors_note", "outline"}
        if unknown:
            raise SessionError(f"unknown field(s): {', '.join(sorted(unknown))}")
        start_cards = {c.id: c for c in st.context.world_info}
        own_ids = {c.id for c in own.world_info}
        if any(cid not in start_cards for cid in restore):
            raise SessionError("a card to restore is not in the scene start snapshot")
        if any(cid not in own_ids or cid in start_cards for cid in remove):
            raise SessionError("only cards added since the scene start can be removed")
        if "outline" in fields:
            self._check_beats_turn(scene, None)  # refused on a fixed turn, before anything changes
            try:
                set_outline(scene, [dict(b) for b in st.context.outline])
            except ModelError as e:
                raise SessionError(str(e)) from e
        if "instructions" in fields:
            chron.instructions = st.instructions
        for key in ("plot_essentials", "summary"):
            if key in fields:
                setattr(own, key, getattr(st.context, key))
        if "authors_note" in fields:
            own.authors_note = AuthorsNote.from_dict(st.context.authors_note.to_dict())
        stamp = card_time()
        for cid in restore:
            card = WorldInfoEntry.from_dict(start_cards[cid].to_dict())
            card.updated_at = stamp
            at = next((i for i, c in enumerate(own.world_info) if c.id == cid), None)
            if at is None:
                own.world_info.append(card)
            else:
                own.world_info[at] = card
        for cid in remove:  # gone for the scripts and the summaries too, as a delete in the tab
            own.world_info = [c for c in own.world_info if c.id != cid]
            chron.purge_card(scene, cid)
            purge_layer_card(scene.tree.nodes.values(), cid)
        self._chronicle_changed()

    def dismiss_upkeep_hint(self, scene_id: str) -> None:
        self._scene_of(scene_id).upkeep_hint_dismissed = True
        self._chronicle_changed()

    # ---- fixed paths (2026-11-29) ---------------------------------------- #

    def _fixed_reason(self, node_id: str) -> str | None:
        """Why the turn `node_id` of the story shown cannot change (section 20:
        it is on a path with next scenes); None in tales, chats and Plan."""
        if self.view_mode != "chronicle" or self.scene.tab != "play":
            return None
        return fixed_reason(self.chronicle, self.scene, node_id)

    def _check_not_fixed(self, node_id: str) -> None:
        reason = self._fixed_reason(node_id)
        if reason:
            raise SessionError(reason, 409)

    def _add_reason(self, parent_id: str) -> str | None:
        """Why no new node may go under `parent_id` (None: it may)."""
        reason = self._fixed_reason(parent_id)
        if reason is None or self.doc.tree.can_add_child(parent_id, lambda _nid: True):
            return None  # not fixed, or fixed but the active branch was forked here
        return reason

    def _check_add_child(self, parent_id: str) -> None:
        reason = self._add_reason(parent_id)
        if reason:
            raise SessionError(reason, 409)

    def _check_beats_turn(self, scene: Scene, node_id: str | None) -> None:
        """Beat edits are stored on the turn (default: the cursor): refused on a fixed one."""
        nid = outline_turn(scene, node_id)
        reason = fixed_reason(self.chronicle, scene, nid) if nid is not None and nid in scene.tree.nodes else None
        if reason:
            raise SessionError(reason, 409)

    def _check_chronicle_delete(self, node_id: str) -> None:
        if self.view_mode == "chronicle" and self.scene.tab == "play":
            try:
                check_turn_delete(self.scene, node_id)
            except ModelError as e:
                raise SessionError(str(e)) from e

    # ---- view ----------------------------------------------------------- #

    def chronicle_view(self) -> dict[str, Any]:
        c = self.chronicle
        scene = self.scene
        rows = []
        for s in c.order():
            from_parent = c.parent_of(s)
            rows.append({
                "id": s.id, "title": s.title, "depth": c.depth(s), "status": s.status, "mode": s.mode,
                "parent": s.parent, "from_turn": ending_number(c, s),
                # The parent scene's branches that reach the ending this one starts from.
                "from_branches": branches_reaching(from_parent, s.parent["leaf"]) if from_parent else [],
            })
        parent = c.parent_of(scene)
        ending = parent.endings.get(scene.parent["leaf"]) if parent else None
        # The version of the ending this scene started from (Redo summary keeps the earlier ones).
        started = ending.version(scene.parent.get("version", 0)) if ending is not None else None
        endings = {
            leaf: {**e.to_dict(), "next": [{"id": n.id, "title": n.title} for n in c.children_of(scene.id, leaf)],
                   "branches": branches_reaching(scene, leaf)}
            for leaf, e in scene.endings.items()
        }
        beats = [{"n": i, "title": beat_title(b["text"]), **b} for i, b in enumerate(outline_at(scene), start=1)]
        return {
            "name": self.chronicle_name,
            "title": c.title,
            "rev": self.chronicle_rev,
            "modified": stored_modified(self.chronicle_store, self.chronicle_name),
            "guard": self._guard("chronicle"),
            "saved": self.chronicle_name is not None,
            "save_error": self.chronicle_save_error,
            "storage": self.chronicle_store is not None,
            "read_only": self._read_only_note(c, "chronicle"),  # type: ignore[attr-defined]
            "instructions": c.instructions,
            "planning_prompt": self.planning_prompt,
            "default_planning_prompt": DEFAULT_PLANNING_PROMPT,
            "continuity_turns": c.continuity_turns,
            "notes": c.notes,
            "scenes": rows,
            "root_scene": c.root_scene,
            "next_title": next_scene_title(c),
            "scene": {
                "id": scene.id, "title": scene.title, "mode": scene.mode, "tab": scene.tab,
                "status": scene.status, "endings": endings,
                # As in effect at the story's cursor (the summary layer), and what the
                # summaries set there (story_summary.layer_view).
                "context": context_at(scene.context, scene.tree.path()).to_dict(),
                "layer": layer_view(scene.context, scene.tree.path(), lambda n: fixed_reason(c, scene, n)),
                # The Point of view control (section 5.1): the scene's own.
                "pov": self.pov_view(context_at(scene.context, scene.tree.path()), instructions=c.instructions,
                                     turns=len(scene.tree.path()), chronicle=True),
                "parent_title": parent.title if parent else None,
                "parent": scene.parent,
                "started_from": started.to_dict() if started else None,
                # The beat list at the story's cursor, and the turn changes go to
                # (T n; None: the scene's starting list).
                "beats": beats,
                "beats_at_turn": len(scene.tree.path()) or None,
                # Why the beats cannot change at the cursor (a fixed turn; None: they can).
                "beats_fixed": fixed_reason(c, scene, scene.tree.cursor),
                "has_turns": len(scene.tree.nodes) > 1,
                "upkeep_hint": upkeep_hint(c, scene),
                # The scene start snapshot (None until its first Play turn): Scene start….
                "start": {"turn": scene.start.turn, "created": scene.start.created} if scene.start else None,
            },
        }
