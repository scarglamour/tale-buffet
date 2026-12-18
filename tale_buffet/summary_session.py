"""Summarize older turns, in the session (SPEC section 10.1; plans
docs/plans/2026-11-27-story-summary.md and
docs/plans/2026-11-27-summary-context-layer.md). A mixin of `session.Session`.

Works on the story that is shown: a tale (Story view) or a chronicle
scene's Play part. The request itself is a one-off generation
(`Session.generate("summarize", node_id=<last turn>)`); its result goes to the
page's dialog and nothing is stored until `accept_summary`.

The summary layer (2026-11-30): an accepted summary's Plot Essentials and
World Info changes stay on its turn and apply from there on, along the path
(story_summary.layer_at); the global fields keep the user's own values. The
Context, Scene and World Info tabs show the values at the story's cursor and
save through `_route_context` (a value a summary set edits that summary's
version); `summary_layer` is Make permanent / Drop the summary's version. On
a fixed chronicle path (section 20) the summaries' values are read-only.
"""

from __future__ import annotations

import copy
from typing import Any

from .chronicle import as_wi_edit, fixed_reason
from .errors import SessionError
from .model import Node, card_time, new_id, utc_now_iso
from .prompt import estimate_tokens
from .story_summary import (
    LayerChange, card_state,
    context_at, covered_by, drop_change, is_layered, layer_at, make_permanent, purge_layer_card, route_edit,
    split_path, summarize_range, summary_meta, summary_ranges,
)


SUMMARY_FIXED = "A summary can't end on a turn of a finished path: include turns after it"


class SummaryMixin:
    user_settings: Any  # Session's Settings (section 21)

    @property
    def summarize_template(self) -> str:
        return self.user_settings["summarize_template"]

    @property
    def summarize_warn_tokens(self) -> int:
        return self.user_settings["summarize_warn_tokens"]

    @property
    def summarize_fraction(self) -> float:
        return self.user_settings["summarize_fraction"]

    # ---- the story summarized ------------------------------------------- #

    def _summary_doc(self) -> tuple[Any, Any, str]:
        """(turn tree, context with `summary` and `world_info`, guard kind) of
        the story shown; a SessionError where there is none."""
        if self.view_mode == "story":
            return self.tale.tree, self.tale.context, "tale"
        if self.view_mode == "chronicle" and self.scene.tab == "play":
            return self.scene.tree, self.scene.context, "chronicle"
        raise SessionError("Summarize works on a story: a tale, or a chronicle scene's Play part")

    def summarize_info(self, end_id: str | None = None) -> dict[str, Any]:
        """The range "Summarize older turns" would cover (story_summary.summarize_range).
        In a chronicle scene the range may not end on a fixed turn (section 20):
        those turns are not offered as its end, and the default end moves to
        the first turn after them that may end it."""
        tree, _, _ = self._summary_doc()
        info = summarize_range(tree.path(), estimate_tokens, end_id=end_id, fraction=self.summarize_fraction)
        fixed = {r["id"] for r in info["turns"] if self._fixed_reason(r["id"])}
        if not fixed:
            return info
        for r in info["turns"]:
            if r["id"] in fixed:
                r["allowed"] = False
        if info["available"] and info["last"] in fixed:
            rows = info["turns"]
            at = next(i for i, r in enumerate(rows) if r["id"] == info["last"])
            later = next((i for i in range(at + 1, len(rows)) if rows[i]["allowed"]), None)
            if end_id is not None or later is None:
                info.update(available=False, first=None, last=None, tokens=0, reason=SUMMARY_FIXED)
            else:
                info.update(last=rows[later]["id"], tokens=sum(r["tokens"] for r in rows[:later + 1]))
        return info

    def _summarize_meter(self, meter: dict[str, Any], dropped: list[str] = ()) -> dict[str, Any] | None:
        """For the meter and the banner: the room left, whether to offer a
        summary, and what is already summarized. Summarized turns are still
        sent while there is room, and dropped first: the room counts them as
        free, and only a turn that is not summarized being dropped counts as
        dropping. None where there is no story."""
        if not self._story_like():
            return None
        tree, _, _ = self._summary_doc()
        path = tree.path()
        ranges, sent = split_path(path)
        covered = path[:len(path) - len(sent)]
        covered_ids = {f"turn:{t.id}" for t in covered}
        gone = set(dropped)
        in_prompt = sum(estimate_tokens(t.content or "") for t in covered if f"turn:{t.id}" not in gone)
        room = (meter["budget"] - meter["tokens"] + in_prompt) if meter.get("tokens") is not None else None
        dropping = any(d not in covered_ids for d in gone) or bool(meter.get("error"))
        near = dropping or (room is not None and room < self.summarize_warn_tokens)
        key = self._summary_key(tree)
        dismissed = self._summarize_dismissed.get(key)
        hidden = dismissed is not None and dismissed["summaries"] == len(ranges) and (dismissed["dropping"] or not dropping)
        info = self.summarize_info()
        return {
            "room": room,
            "warn_tokens": self.summarize_warn_tokens,
            "offer": near and info["available"] and not hidden,
            "near": near,
            "available": info["available"],
            "reason": info["reason"],
            "summaries": len(ranges),
            "summarized_turns": len(covered),
            "summarized_tokens": sum(estimate_tokens(t.content or "") for t in covered),
            "summarized_dropped": sum(1 for d in gone if d in covered_ids),
            "dropping": dropping,
        }

    def _summarized_sources(self) -> set[str]:
        """The sources (`turn:<id>`) of the turns on the path covered by a
        summary; empty where there is no story (the context breakdown)."""
        if not self._story_like():
            return set()
        tree, _, _ = self._summary_doc()
        path = tree.path()
        _, sent = split_path(path)
        return {f"turn:{t.id}" for t in path[:len(path) - len(sent)]}

    def _summary_key(self, tree: Any) -> str:
        return f"{self.view_mode}:{id(tree)}"

    def dismiss_summarize(self) -> None:
        """Hide the banner until the next summary, or until turns start being dropped."""
        tree, _, _ = self._summary_doc()
        path = tree.path()
        sm = self.preview()["summarize"] or {}
        self._summarize_dismissed[self._summary_key(tree)] = {
            "summaries": len(summary_ranges(path)), "dropping": bool(sm.get("dropping"))}

    # ---- Accept, edit, remove ------------------------------------------- #

    def accept_summary(self, first_id: str, last_id: str, text: str, wi_edits: Any = None, *,
                       plot_essentials: str | None = None, guard: str | None = None) -> None:
        """Store the summary on `last_id` with the checked World Info edits and
        `plot_essentials` (when not None): its changes, which apply from that
        turn on along the path (the summary layer); the global fields are not
        changed. Each change records the value it replaced (`before`, the
        value in effect there). The range must still be the one offered: from
        the first turn not yet summarized to `last_id`."""
        self._idle()
        tree, ctx, kind = self._summary_doc()
        self._check_guard(kind, guard)
        if not (text or "").strip():
            raise SessionError("The summary is empty: write one, or Cancel.")
        if self._fixed_reason(last_id):
            raise SessionError(SUMMARY_FIXED, 409)
        info = summarize_range(tree.path(), estimate_tokens, end_id=last_id, fraction=self.summarize_fraction)
        if not info["available"] or info["first"] != first_id:
            raise SessionError("The story changed since the summary was asked for (another turn, Undo or another "
                               "branch). Nothing was stored: summarize again.", 409)
        try:
            edits = [as_wi_edit(e) for e in (wi_edits or [])]
        except (ValueError, TypeError) as e:
            raise SessionError(f"invalid World Info edit: {e}") from e
        node = tree.nodes[last_id]
        # The values in effect where the summary goes (earlier summaries on the path included).
        layer = layer_at(ctx.plot_essentials, ctx.world_info, tree.path(last_id))
        cards = {e.id: e for e in layer.world_info}
        stamp = card_time()
        recorded = []
        for edit in edits:
            card = cards.get(edit.card_id) if edit.card_id else None
            text_ = {"title": edit.title.strip(), "keys": [k.strip() for k in edit.keys if k.strip()],
                     "content": edit.content.strip()}
            if edit.kind == "remove":
                if card is not None:
                    recorded.append({"kind": "remove", **text_, "card_id": card.id, "before": card_state(card),
                                     "updated_at": stamp})
            elif edit.kind == "new" or card is None:  # a `changed` edit of a card that is not there makes one
                recorded.append({"kind": "new", **text_, "card_id": new_id(), "before": None, "updated_at": stamp})
            else:
                recorded.append({"kind": "changed", **text_, "title": text_["title"] or card.title,
                                 "card_id": card.id, "before": card_state(card), "updated_at": stamp})
        pe = None
        if plot_essentials is not None and plot_essentials != layer.plot_essentials:
            pe = {"before": layer.plot_essentials, "after": plot_essentials}
        node.meta.summary = summary_meta(text.strip(), first_id, recorded, utc_now_iso(), plot_essentials=pe)
        self.pending_partial = None
        self._changed()

    def _summary_node(self, node_id: str) -> Any:
        tree, _, _ = self._summary_doc()
        node = tree.nodes.get(node_id)
        if node is None or node.meta.summary is None:
            raise SessionError("This turn has no summary")
        return node

    def edit_summary(self, node_id: str, text: str, *, guard: str | None = None) -> None:
        """Change a summary's text (in the story view, in place)."""
        self._idle()
        _, _, kind = self._summary_doc()
        self._check_guard(kind, guard)
        node = self._summary_node(node_id)
        if not (text or "").strip():
            raise SessionError("A summary cannot be empty: use Remove summary to send its turns again.")
        node.meta.summary = {**node.meta.summary, "text": text.strip()}
        self._changed()

    def remove_summary(self, node_id: str, *, guard: str | None = None) -> str | None:
        """Clear the summary on `node_id` (on the current path). In place when
        nothing depends on it; when another branch goes through its turn, or a
        later summary builds on it, the turns from it to the end of the current
        path are copied into a new named branch without it, and the original
        stays as it was (the user, 2026-11-27). Its Plot Essentials and World
        Info changes (the summary layer) go with it, from the path shown; a
        summary from before the layer (`"layer": false`) leaves them, as they
        are in the global fields. The new branch records where it was made
        (`fork`, as New branch here). Returns the new branch's name, or None
        (cleared in place)."""
        self._idle()
        tree, _, kind = self._summary_doc()
        self._check_guard(kind, guard)
        node = self._summary_node(node_id)
        fixed = self._fixed_reason(node_id)
        if fixed:
            raise SessionError(fixed, 409)
        path = tree.path()
        at = next((i for i, n in enumerate(path) if n.id == node_id), None)
        if at is None:
            raise SessionError("This summary is not on the story shown")
        if not self._summary_shared(tree, node_id, path):
            node.meta.summary = None
            self._changed()
            return None
        first, last = summary_ranges(path[:at + 1])[-1].first + 1, at + 1
        name = self._free_branch_name(tree, f"Without summary T{first}–T{last}")
        settings = self._branch_snapshot(self.doc)
        ids: dict[str, str] = {}
        parent = node.parent
        for original in path[at:]:
            copy_ = Node(id=tree._new_id(), parent=parent, role=original.role, content=original.content,
                         meta=copy.deepcopy(original.meta), reasoning=original.reasoning,
                         script=copy.deepcopy(original.script))
            ids[original.id] = copy_.id
            if original.id == node_id:
                copy_.meta.summary = None
            elif copy_.meta.summary is not None:
                first_id = copy_.meta.summary.get("first")
                copy_.meta.summary["first"] = ids.get(first_id, first_id)
            tree.nodes[copy_.id] = copy_
            tree.nodes[parent].children.append(copy_.id)
            parent = copy_.id
        try:
            tree.create_branch(name, parent, settings=settings)
        except ValueError as e:
            raise SessionError(str(e)) from e
        self.pending_partial = None
        self._changed()
        return name

    @staticmethod
    def _summary_shared(tree: Any, node_id: str, path: list[Any]) -> bool:
        """Another branch goes through the summary's turn (a turn after it off
        the current path), or a later summary builds on it."""
        on_path = {n.id for n in path}
        stack = list(tree.nodes[node_id].children)
        while stack:
            n = tree.nodes[stack.pop()]
            if n.id not in on_path or n.meta.summary is not None:
                return True
            stack.extend(n.children)
        # A named branch other than the shown one that ends at or after the
        # turn (also on this path, e.g. "Main" ending a few turns earlier).
        return any(b["id"] != tree.active_branch and b["head"] in tree.nodes and tree.is_ancestor(node_id, b["head"])
                   for b in tree.branches)

    @staticmethod
    def _free_branch_name(tree: Any, name: str) -> str:
        names = {b["name"] for b in tree.branches}
        out, n = name, 2
        while out in names:
            out, n = f"{name} ({n})", n + 1
        return out

    def summary_view(self, path: list[Any] | None = None) -> dict[str, Any] | None:
        """For the story view: each summary on the path (default: the cursor's;
        its range and text). `fixed`: why it cannot be removed (section 20)."""
        if not self._story_like():
            return None
        tree, _, _ = self._summary_doc()
        path = tree.path() if path is None else path
        rows = []
        for r in summary_ranges(path):
            s = path[r.last].meta.summary or {}
            rows.append({"node": r.node_id, "first": path[r.first].id, "from": r.first + 1, "to": r.last + 1,
                         "text": r.text, "wi_edits": list(s.get("wi_edits") or []),
                         "plot_essentials": (s.get("plot_essentials") or {}).get("after"),
                         # Its changes follow the path (the summary layer); false: a summary from
                         # before the layer whose changes stayed in the global fields.
                         "layer": is_layered(s),
                         "branches": self._summary_shared(tree, r.node_id, path),
                         "fixed": self._fixed_reason(r.node_id)})
        return {"ranges": rows, "covered": covered_by(path)}

    # ---- the summary layer: the tabs' saves, Make permanent, Drop -------- #

    def _layer_doc(self) -> tuple[Any, Any, str, Any]:
        """(story tree, context, guard kind, fixed check) whose values the
        Context / Scene / World Info tabs show: the open scene's in the
        Chronicles view (from either part), else the tale's."""
        if self.view_mode == "chronicle":
            scene = self.scene
            chron = self.chronicle
            return scene.tree, scene.context, "chronicle", lambda n: fixed_reason(chron, scene, n)
        return self.tale.tree, self.tale.context, "tale", lambda _n: None

    @staticmethod
    def _layer_path(tree: Any, at: str | None) -> list[Any]:
        """The path whose values the page's copy shows: to `at` (the cursor
        when the copy was made), or to the cursor when that turn is gone."""
        return tree.path(at) if at and at in tree.nodes else tree.path()

    @staticmethod
    def _check_layer(change: LayerChange, fixed: Any) -> None:
        for node in change.nodes:
            reason = fixed(node)
            if reason:
                raise SessionError(f"A summary on this path set this value, and the path is fixed: {reason}", 409)

    def _route_context(self, tree: Any, ctx: Any, path: list[Any], plot_essentials: str, world_info: list[Any],
                       fixed: Any, purge: Any) -> None:
        """A tab's save of Plot Essentials and World Info as in effect at the
        end of `path`: a value a summary on the path set edits that summary's
        version, anything else the global field. The time of the user's last
        change to each card is kept for scripts (Auto-Cards reads `updatedAt`).
        A card the user deleted is gone for the scripts and the summaries too
        (`purge(card id)`), so neither can bring it back."""
        now = card_time()
        before = {e.id: e for e in ctx.world_info}
        shown = {e.id for e in context_at(ctx, path).world_info}
        change = route_edit(ctx, path, plot_essentials, world_info, stamp=now)
        self._check_layer(change, fixed)
        change.apply()
        for cid in change.deleted:
            purge_layer_card(tree.nodes.values(), cid)
        for cid in shown - {e.id for e in world_info}:
            purge(cid)
        for entry in ctx.world_info:
            old = before.get(entry.id)
            if old is None or not entry.same_card(old):
                entry.updated_at = now
            elif not entry.updated_at:
                entry.updated_at = old.updated_at

    def summary_layer(self, action: str, what: str, *, at: str | None = None, guard: str | None = None) -> None:
        """Make permanent (`action` "permanent": the value in effect at the
        cursor goes into the global field, for every branch, and the summaries
        on the path no longer change it) or Drop the summary's version
        ("drop": the latest summary on the path that changes it no longer
        does). `what`: "plot_essentials" or a card id."""
        tree, ctx, kind, fixed = self._layer_doc()
        self._check_guard(kind, guard)
        path = self._layer_path(tree, at)
        try:
            if action == "permanent":
                change = make_permanent(ctx, path, what)
            elif action == "drop":
                change = drop_change(ctx, path, what)
            else:
                raise SessionError("action must be permanent or drop")
        except ValueError as e:
            raise SessionError(f"{e} (the story moved on? reload the page)", 409) from e
        self._check_layer(change, fixed)
        change.apply()
        if kind == "chronicle":
            self._chronicle_changed()
        else:
            self._tale_changed()
