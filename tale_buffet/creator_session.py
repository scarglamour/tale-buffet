"""The Creator in the session (docs/SPEC.md section 22): starting Creator
chats, the guide in their prompt, Propose changes' result and its Accept.

A Creator chat is a chat with `role: "creator"`, attached to a tale or to a
chronicle scene (fixed). The request itself runs through `Session.generate`
(action `creator_propose`); this mixin holds what is specific to it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .chat import CREATOR_REFERENCE, Attachment, Chat, new_chat_id
from .chat_prompt import ChatPromptSettings
from .chronicle import fixed_reason, outline_at, outline_turn, set_outline, as_beats
from .creator import FIELD_NAMES, GUIDE_WARN_SHARE, ROLE, TEXT_FIELDS, apply_proposal, has_changes, parse_proposal
from .errors import SessionError
from .guide import guide_text
from .model import Context, ModelError
from .pov import protagonist
from .prompt import estimate_tokens
from .paths import resource
from .storage import StorageError, name_from_title, unique_name
from .story_summary import context_at


class CreatorMixin:
    """Mixed into `Session`."""

    # ---- the guide in the prompt ----------------------------------------- #

    def creator_guide(self) -> str:
        """The field guide as the Creator sends it (`creator_guide`: brief / full_no_examples / full)."""
        mode = self.user_settings["creator_guide"]
        cache = getattr(self, "_creator_guide_cache", None)
        if cache is None or cache[0] != (id(self.guide), mode):
            cache = ((id(self.guide), mode), guide_text(self.guide, mode))
            self._creator_guide_cache = cache
        return cache[1]

    def _chat_prompt_settings(self, *, thinking: bool, effort: str | None) -> ChatPromptSettings:
        """The chat prompt's settings; a Creator chat's carry the guide."""
        extra = {"creator_guide": self.creator_guide()} if self.chat.is_creator else {}
        return self.user_settings.chat_prompt_settings(thinking=thinking, effort=effort, **extra)

    def creator_size_warning(self) -> str | None:
        """When the Creator's system message alone takes over 60% of the
        context size (section 22): what to do about it."""
        if not self.chat.is_creator:
            return None
        from .chat_prompt import build_chat_prompt  # local: session imports this module
        try:
            built = build_chat_prompt(self.chat, [], self.chat_reference(), None, "chat", None,
                                      settings=self._chat_prompt_settings(thinking=False, effort=None))
        except Exception:  # noqa: BLE001 - only a hint; the request reports real errors
            return None
        system = next((m["content"] for m in built.messages or [] if m.get("role") == "system"), "")
        n, m = estimate_tokens(system), self.context_size
        if not m or n <= GUIDE_WARN_SHARE * m:
            return None
        hint = ("Set Settings › Prompt texts › creator_guide to brief, or raise the context size."
                if self.user_settings["creator_guide"] != "brief" else "Raise the context size.")
        return f"The guide takes {n:,} tokens of your {m:,}. {hint}"

    # ---- starting one ---------------------------------------------------- #

    def _fresh_creator_chat(self, attached: Attachment) -> Chat:
        """Its system prompt: Settings' `creator_system_template` (the chat's own from then on, like a plain
        chat's `new_chat_system_prompt`); its title names what it sets up."""
        if attached.kind == "chronicle":
            chron = self._chat_chronicle(attached.name)
            scene = chron.scenes.get(attached.scene) if chron is not None and attached.scene else None
            what = (chron.title if chron is not None else attached.name) + (f", {scene.title}" if scene else "")
        else:
            tale = self._chat_tale(attached.name)
            what = tale.title if tale is not None else attached.name
        return Chat(title=f"Creator: {what}", attached=attached,
                    system_prompt=self.user_settings["creator_system_template"],
                    reference=dict(CREATOR_REFERENCE), role=ROLE)

    def _start_creator_chat(self, attached: Attachment) -> None:
        """A new Creator chat about `attached`, opened in the Chats view (saved with its first turn)."""
        chat = self._fresh_creator_chat(attached)
        self._seed_chat_settings()
        self._store_settings(chat)
        self._replace_chat(chat, new_chat_id())
        self.view_mode = "chat"
        self._sync_preset()

    def _tale_file(self) -> str:
        """The open tale's file name; an unsaved tale is saved now (a chat needs a name to attach to)."""
        if self.tale_name is None:
            store = self._store()
            try:
                name = unique_name(store, name_from_title(self.tale.title))
                self._store_settings(self.tale)
                store.save(name, self.tale)
            except (OSError, StorageError) as e:
                raise SessionError(f"could not save the tale: {e}") from e
            self.tale_name = name
            self._auto_file = False
            self.dirty = False
            if self.app_state is not None:
                self.app_state.update(last_tale=name)
        return self.tale_name

    def _chronicle_file(self) -> str:
        """The open chronicle's file name; an unsaved one is saved now."""
        if self.chronicle_name is None:
            store = self._chronicle_store()
            try:
                name = unique_name(store, name_from_title(self.chronicle.title))
                store.save(name, self.chronicle)
            except (OSError, StorageError) as e:
                raise SessionError(f"could not save the chronicle: {e}") from e
            self.chronicle_name = name
            self._chronicle_auto_file = False
            if self.app_state is not None:
                self.app_state.update(last_chronicle=name)
        return self.chronicle_name

    def new_with_creator(self, kind: str, title: str = "") -> None:
        """+ New ▾ › With the Creator…: an empty tale or chronicle (Settings'
        new-document defaults), saved, and a Creator chat attached to it (a
        chronicle's Scene 1, fixed), opened in the Chats view."""
        self._idle()
        if kind == "tale":
            self.new_tale(title)
            attached = Attachment("tale", self._tale_file())
        elif kind == "chronicle":
            self.new_chronicle(title)
            attached = Attachment("chronicle", self._chronicle_file(), self.chronicle.root_scene)
        else:
            raise SessionError("kind must be tale or chronicle")
        self._start_creator_chat(attached)

    def open_creator(self, kind: str, scene_id: str | None = None) -> None:
        """Creator… in the Context tab (the open tale) or the Scene tab (a scene
        of the open chronicle, default the open one): the most recent Creator
        chat attached to it, or a new one."""
        self._idle()
        if kind == "tale":
            attached = Attachment("tale", self._tale_file())
        elif kind == "chronicle":
            scene = self._scene_of(scene_id or self.chronicle.current_scene)
            attached = Attachment("chronicle", self._chronicle_file(), scene.id)
        else:
            raise SessionError("kind must be tale or chronicle")

        def same(a: Any) -> bool:
            return a is not None and a.kind == attached.kind and a.name == attached.name and a.scene == attached.scene

        if self.chat.is_creator and same(self.chat.attached) and not self._chat_saved():
            self.set_view("chat")  # the one made a moment ago and not used yet
            return
        if self.chat_store is not None:
            for info in self.chat_store.list():  # newest first
                if info.role != ROLE or info.error or info.attached != attached.name:
                    continue
                if (info.attached_kind or "tale") != attached.kind or (info.attached_scene or None) != attached.scene:
                    continue
                self.open_chat(info.name)
                return
        self._start_creator_chat(attached)

    # ---- Propose changes ------------------------------------------------- #

    def _creator_target(self) -> dict[str, Any]:
        """What the open Creator chat sets up: {kind, ctx (the values in effect
        at the cursor), instructions, scene, chronicle, tale}."""
        if not self.chat.is_creator:
            raise SessionError("Propose changes works in a Creator chat")
        a = self.chat.attached
        if a is None:
            raise SessionError("this Creator chat is not about a tale or a chronicle scene")
        if a.kind == "chronicle":
            chron, scene, _ = self.chat_target()
            if chron is None:
                raise SessionError(f"the chronicle {a.name!r} cannot be read", 404)
            ctx = context_at(scene.context, scene.tree.path())
            return {"kind": "chronicle", "ctx": ctx, "instructions": chron.instructions, "scene": scene,
                    "chronicle": chron, "title": chron.title}
        tale = self._chat_tale(a.name)
        if tale is None:
            raise SessionError(f"the tale {a.name!r} cannot be read", 404)
        ctx = context_at(tale.context, tale.tree.path())
        return {"kind": "tale", "ctx": ctx, "instructions": ctx.instructions, "tale": tale, "title": tale.title}

    @staticmethod
    def _outline_fixed(chron: Any, scene: Any) -> str | None:
        nid = outline_turn(scene)
        return fixed_reason(chron, scene, nid) if nid is not None and nid in scene.tree.nodes else None

    def creator_review(self, text: str) -> dict[str, Any] | None:
        """The review rows of a Propose changes reply (None: nothing proposed)."""
        t = self._creator_target()
        ctx = t["ctx"]
        chronicle = t["kind"] == "chronicle"
        proposal = parse_proposal(text, ctx.world_info, chronicle=chronicle)
        if not has_changes(proposal) and not proposal["notes"]:
            return None
        current = {"instructions": t["instructions"], "plot_essentials": ctx.plot_essentials,
                   "authors_note": ctx.authors_note.text, "summary": ctx.summary}
        fields = [{"key": k, "name": FIELD_NAMES[k], "current": current[k], "proposed": proposal["fields"][k]}
                  for k in TEXT_FIELDS if proposal["fields"][k] is not None]
        if chronicle:
            for f in fields:
                if f["key"] == "instructions":
                    f["note"] = "the chronicle's: the same in every scene"
        cards = {c.id: c for c in ctx.world_info}
        rows = []
        for edit in proposal["wi_edits"]:
            row = edit.to_dict()
            card = cards.get(edit.card_id) if edit.card_id else None
            if card is not None:
                row["current"] = {"title": card.title, "keys": list(card.keys), "content": card.content,
                                  "always_on": card.always_on}
            rows.append(row)
        pov = None
        if proposal["pov"] is not None:
            who = protagonist(ctx.pov, ctx.world_info)
            name = proposal["pov"]["name"]
            link = None
            if name:
                norm = " ".join(name.split()).casefold()
                if any(" ".join(c.title.split()).casefold() == norm for c in ctx.world_info):
                    link = "card"
                elif any(e.kind == "new" and " ".join(e.title.split()).casefold() == norm
                         for e in proposal["wi_edits"]):
                    link = "new card"
            pov = {"proposed": proposal["pov"], "link": link,
                   "current": {"mode": ctx.pov.mode, "name": who.name}}
        outline = None
        if proposal["outline"] is not None and chronicle:
            outline = {"current": outline_at(t["scene"]), "proposed": proposal["outline"],
                       "fixed": self._outline_fixed(t["chronicle"], t["scene"])}
        return {"kind": t["kind"], "title": t["title"],
                "scene": {"id": t["scene"].id, "title": t["scene"].title} if chronicle else None,
                "fields": fields, "pov": pov, "outline": outline, "wi_edits": rows, "notes": proposal["notes"]}

    def accept_creator(self, accepted: dict[str, Any], *, guard: str | None = None) -> dict[str, Any]:
        """Accept the reviewed proposal: the checked rows are written as the
        user's own edits (as the Context / Scene / World Info tabs save them),
        in one save. `accepted`: {fields: {key: text}, wi_edits: [edit dicts],
        pov: {mode, name} | null, outline: [beats] | null}. `guard`: the chat
        the page shows. Returns {kind, name, scene}."""
        self._check_guard("chat", guard)
        self._idle()
        if not isinstance(accepted, dict):
            raise SessionError("accepted must be an object")
        t = self._creator_target()
        fields = {k: v for k, v in (accepted.get("fields") or {}).items() if k in TEXT_FIELDS and isinstance(v, str)}
        acc = {"fields": {k: v for k, v in fields.items() if k != "instructions" or t["kind"] == "tale"},
               "wi_edits": accepted.get("wi_edits") or [], "pov": accepted.get("pov") or None,
               "outline": accepted.get("outline")}
        a = self.chat.attached
        if t["kind"] == "chronicle":
            if a.name != self.chronicle_name:
                self.open_chronicle(a.name, switch_view=False)
            self.check_writable("chronicle")  # a newer file is read-only (SPEC section 4.5)
            chron = self.chronicle
            scene = self._scene_of(self.chat_target()[1].id)
            if acc["outline"] is not None:
                reason = self._outline_fixed(chron, scene)
                if reason:
                    raise SessionError(reason, 409)
            ctx = context_at(scene.context, scene.tree.path()).to_dict()
            outline = acc.pop("outline")
            try:
                new = apply_proposal(ctx, acc)
                beats = as_beats(outline) if outline is not None else None
            except (ModelError, KeyError, TypeError, ValueError) as e:
                raise SessionError(f"cannot apply the proposal: {e}") from e
            new.pop("outline", None)  # the beat list has its own route
            self._set_scene_context(scene, new)
            if beats is not None:
                set_outline(scene, beats)
            if "instructions" in fields:
                chron.instructions = fields["instructions"]
            self._chronicle_changed()
            return {"kind": "chronicle", "name": self.chronicle_name, "scene": scene.id}
        if a.name != self.tale_name:
            self.open_tale(a.name)
        self.check_writable("tale")
        tale = self.tale
        ctx = context_at(tale.context, tale.tree.path()).to_dict()
        acc.pop("outline", None)
        try:
            new = apply_proposal(ctx, acc)
            Context.from_dict(new)
        except (ModelError, KeyError, TypeError, ValueError) as e:
            raise SessionError(f"cannot apply the proposal: {e}") from e
        self.update_context(new)  # one save, as the Context tab's
        return {"kind": "tale", "name": self.tale_name, "scene": None}


    # ---- the samples (section 22) ---------------------------------------- #

    SAMPLE_FILES = {"tale": "still-water.tale.json", "chronicle": "still-water.chronicle.json"}

    def _samples_dir(self) -> Path:
        paths = getattr(self, "data_paths", None)
        return paths.samples if paths is not None else resource("samples")

    def open_sample(self, kind: str) -> str:
        """Open sample…: a copy of the sample tale or chronicle (app folder,
        `samples/`, never opened itself) saved in the data folder as a new
        document ("Still Water", " (2)" when the name is taken) and opened.
        Returns the new file name."""
        self._idle()
        if kind not in self.SAMPLE_FILES:
            raise SessionError("kind must be tale or chronicle")
        path = self._samples_dir() / self.SAMPLE_FILES[kind]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise SessionError(f"the sample {path.name} cannot be read: {e}", 500) from e
        if kind == "tale":
            from .tale import Tale  # local: keeps the import list short
            store = self._store()
            try:
                doc = Tale.from_dict(data)
                name = unique_name(store, name_from_title(doc.title))
                store.save(name, doc)
            except (ModelError, ValueError, TypeError, OSError, StorageError) as e:
                raise SessionError(f"could not copy the sample: {e}") from e
            self.open_tale(name)
            self.view_mode = "story"
            return name
        from .chronicle import Chronicle
        store = self._chronicle_store()
        try:
            doc = Chronicle.from_dict(data)
            name = unique_name(store, name_from_title(doc.title))
            store.save(name, doc)
        except (ModelError, ValueError, TypeError, OSError, StorageError) as e:
            raise SessionError(f"could not copy the sample: {e}") from e
        self.open_chronicle(name)
        return name


__all__ = ["CreatorMixin"]
