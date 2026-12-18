"""The story as a tree of turns (CLAUDE.md section 4.2).

The visible story is the path from the root sentinel to the cursor. No
operation here deletes nodes except `delete`, which is explicit and removes
one version (a node and the turns after it), never its siblings.

Named branches (the drop-down in the UI) are pointers to where a version of
the story ends: `{"id", "name", "head"}`. While a branch is active its head
follows the cursor forward: a cursor move to a node that is not the head or
one of its ancestors (a new turn, a retry, a version switch) moves the head
there; Undo leaves it, so the branch keeps its later turns until the user
writes over them. The first new branch also creates "Main" at the end of the
current story. A branch made with New branch here (or + New branch) records
the node it was made at as `fork` (2026-11-29): in chronicle scenes a turn
on a finished path may get a new child only in a branch forked there
(`can_add_child`).
Deleting a branch removes only the pointer. Retries are not branches: they
are siblings, switched with the "1 / 3" control.

A branch may also carry `settings`: the top bar settings last used on it
(section 4.2, 2026-11-21). The tree only stores and copies them; the session
decides what goes in.
"""

from __future__ import annotations

import copy
from typing import Any, Callable

from .model import (
    ORIGINS,
    ROLES,
    ROOT_ROLE,
    Clock,
    IdFactory,
    ModelError,
    Node,
    as_list,
    as_object,
    as_view_settings,
    NodeMeta,
    new_id,
    utc_now_iso,
)
from .formats import extra_of

BRANCH_KEYS = frozenset({"id", "name", "head", "fork", "settings"})


class TreeError(ValueError):
    """Raised for invalid tree operations or inconsistent tree data."""


_UNSET: Any = object()


class TurnTree:
    def __init__(self, *, id_factory: IdFactory | None = None, clock: Clock | None = None):
        self._new_id = id_factory or new_id
        self._now = clock or utc_now_iso
        root = Node(
            id=self._new_id(),
            parent=None,
            role=ROOT_ROLE,
            content="",
            meta=NodeMeta(created=self._now(), origin=None),
        )
        self.nodes: dict[str, Node] = {root.id: root}
        self.root: str = root.id
        self.cursor: str = root.id
        self.branches: list[dict[str, str]] = []  # [{"id", "name", "head"}]
        self.active_branch: str | None = None

    # ------------------------------------------------------------------ #
    # Lookup
    # ------------------------------------------------------------------ #

    def get(self, node_id: str) -> Node:
        try:
            return self.nodes[node_id]
        except KeyError:
            raise TreeError(f"no node with id {node_id!r}") from None

    def __contains__(self, node_id: str) -> bool:
        return node_id in self.nodes

    @property
    def cursor_node(self) -> Node:
        return self.nodes[self.cursor]

    def path(self, node_id: str | None = None) -> list[Node]:
        """Turns from the root to `node_id` (default: cursor), root excluded."""
        node = self.get(self.cursor if node_id is None else node_id)
        out: list[Node] = []
        while not node.is_root:
            out.append(node)
            node = self.nodes[node.parent]  # type: ignore[index]
        out.reverse()
        return out

    def siblings(self, node_id: str) -> list[Node]:
        """All children of this node's parent, in creation order (includes itself)."""
        node = self.get(node_id)
        if node.is_root:
            return [node]
        return [self.nodes[c] for c in self.nodes[node.parent].children]  # type: ignore[index]

    def sibling_position(self, node_id: str) -> tuple[int, int]:
        """(0-based index, count) for a "2 of 3" switcher."""
        sibs = self.siblings(node_id)
        return [s.id for s in sibs].index(node_id), len(sibs)

    def subtree_size(self, node_id: str) -> int:
        """The node and all its descendants."""
        count, stack = 0, [node_id]
        while stack:
            count += 1
            stack.extend(self.nodes[stack.pop()].children)
        return count

    def is_ancestor(self, ancestor_id: str, node_id: str) -> bool:
        """True if `ancestor_id` is `node_id` or one of its ancestors."""
        node: Node | None = self.get(node_id)
        while node is not None:
            if node.id == ancestor_id:
                return True
            node = self.nodes[node.parent] if node.parent is not None else None
        return False

    # ------------------------------------------------------------------ #
    # Creating turns
    # ------------------------------------------------------------------ #

    def add_child(
        self,
        parent_id: str,
        role: str,
        content: str,
        *,
        origin: str,
        reasoning: str | None = None,
        model: str | None = None,
        preset: str | None = None,
        guided_retry_critique: str | None = None,
        guided_retry_notes: str | None = None,
        guided_retry_of: str | None = None,
        finish_reason: str | None = None,
        script_input: str | None = None,
        direction: str | None = None,
        move_cursor: bool = True,
    ) -> Node:
        if role not in ROLES:
            raise TreeError(f"invalid role {role!r}; expected one of {ROLES}")
        if origin not in ORIGINS:
            raise TreeError(f"invalid origin {origin!r}; expected one of {ORIGINS}")
        parent = self.get(parent_id)
        node = Node(
            id=self._new_id(),
            parent=parent.id,
            role=role,
            content=content,
            reasoning=reasoning,
            meta=NodeMeta(
                created=self._now(),
                origin=origin,
                model=model,
                preset=preset,
                guided_retry_critique=guided_retry_critique,
                guided_retry_notes=guided_retry_notes,
                guided_retry_of=guided_retry_of,
                finish_reason=finish_reason,
                script_input=script_input,
                direction=direction,
            ),
        )
        if node.id in self.nodes:
            raise TreeError(f"id factory produced duplicate id {node.id!r}")
        self.nodes[node.id] = node
        parent.children.append(node.id)
        if move_cursor:
            self.move_cursor(node.id)
        return node

    def append(self, role: str, content: str, *, origin: str, **kwargs: Any) -> Node:
        """Add a turn after the cursor and move the cursor to it."""
        return self.add_child(self.cursor, role, content, origin=origin, **kwargs)

    def add_sibling(
        self, node_id: str, content: str, *, origin: str = "retry", **kwargs: Any
    ) -> Node:
        """Retry / Guided Retry: a new node with the same parent and role."""
        node = self.get(node_id)
        if node.is_root:
            raise TreeError("the root has no siblings")
        return self.add_child(node.parent, node.role, content, origin=origin, **kwargs)  # type: ignore[arg-type]

    def can_add_child(self, parent_id: str, is_fixed: Callable[[str], bool]) -> bool:
        """May a new node be added under `parent_id` (Send / Continue / Begin
        at the cursor, Retry under the reply's parent)? Yes when the node is
        not fixed (`is_fixed`, the chronicle's rule: section 20), or the
        active branch was forked at it."""
        self.get(parent_id)
        if not is_fixed(parent_id):
            return True
        branch = self._active()
        return branch is not None and branch.get("fork") == parent_id

    # ------------------------------------------------------------------ #
    # Cursor movement (never deletes anything)
    # ------------------------------------------------------------------ #

    def move_cursor(self, node_id: str) -> None:
        """Branch: make `node_id` the end of the visible story.

        Marks every node on the path as its parent's active child, so Redo
        and sibling switching follow the path the user last looked at.
        """
        node = self.get(node_id)
        self.cursor = node.id
        while node.parent is not None:
            parent = self.nodes[node.parent]
            parent.active_child = node.id
            node = parent
        branch = self._active()
        if branch is not None and not self.is_ancestor(self.cursor, branch["head"]):
            branch["head"] = self.cursor

    @property
    def can_undo(self) -> bool:
        return self.cursor != self.root

    @property
    def can_redo(self) -> bool:
        return self._redo_target() is not None

    def undo(self) -> bool:
        """Move the cursor to its parent. Returns False at the root."""
        node = self.cursor_node
        if node.parent is None:
            return False
        self.cursor = node.parent  # parent.active_child already points back at us
        return True

    def redo(self) -> bool:
        """Move the cursor to the most recently used child. False if none."""
        target = self._redo_target()
        if target is None:
            return False
        self.move_cursor(target)
        return True

    def _redo_target(self) -> str | None:
        node = self.cursor_node
        branch = self._active()
        if branch is not None and branch["head"] == node.id:
            return None  # the end of this branch: later turns belong to another one
        if node.active_child in node.children:
            return node.active_child
        return node.children[-1] if node.children else None

    def active_leaf(self, node_id: str) -> str:
        """Follow active children down from `node_id` to a leaf."""
        node = self.get(node_id)
        while node.children:
            nxt = node.active_child if node.active_child in node.children else node.children[-1]
            node = self.nodes[nxt]  # type: ignore[index]
        return node.id

    def select_sibling(self, node_id: str, index: int) -> Node:
        """Sibling switcher: show sibling `index` of `node_id`.

        The cursor moves to the end of that sibling's last-used continuation
        (usually the sibling itself, when switching the latest reply).
        """
        sibs = self.siblings(node_id)
        if not 0 <= index < len(sibs):
            raise TreeError(f"sibling index {index} out of range (0..{len(sibs) - 1})")
        self.move_cursor(self.active_leaf(sibs[index].id))
        return sibs[index]

    # ------------------------------------------------------------------ #
    # Editing and deletion
    # ------------------------------------------------------------------ #

    def edit(self, node_id: str, content: str, *, reasoning: str | None = _UNSET) -> Node:
        """Change a turn's text in place. The role never changes."""
        node = self.get(node_id)
        if node.is_root:
            raise TreeError("the root cannot be edited")
        node.content = content
        if reasoning is not _UNSET:
            node.reasoning = reasoning
        node.meta.edited = True
        return node

    def delete(self, node_id: str) -> list[str]:
        """Delete one version: the node and its whole subtree (section 4.2,
        2026-12-13). Its siblings (the turn's other versions) stay. Returns
        the removed ids.

        If the cursor was inside the subtree it moves to the remaining
        version next to it in the switcher (the previous one, else the next)
        and on to that version's last-used continuation, as switching to it
        would; with no other version, to the parent. Named branch heads in the
        subtree move to the same node; a `fork` in it is cleared.
        """
        node = self.get(node_id)
        if node.is_root:
            raise TreeError("the root cannot be deleted")
        cursor_inside = self.is_ancestor(node.id, self.cursor)

        removed: list[str] = []
        stack = [node.id]
        while stack:
            nid = stack.pop()
            removed.append(nid)
            stack.extend(self.nodes[nid].children)
        for nid in removed:
            del self.nodes[nid]

        parent = self.nodes[node.parent]  # type: ignore[index]
        index = parent.children.index(node.id)
        parent.children.remove(node.id)
        if parent.children:
            neighbour = parent.children[max(index - 1, 0)]
            target = self.active_leaf(neighbour)
        else:
            neighbour, target = None, parent.id
        if parent.active_child == node.id:
            parent.active_child = neighbour
        gone = set(removed)
        for b in self.branches:
            if b["head"] in gone:
                b["head"] = target
            if b.get("fork") in gone:
                del b["fork"]
        if cursor_inside:
            self.move_cursor(target)
        return removed

    # ------------------------------------------------------------------ #
    # Named branches
    # ------------------------------------------------------------------ #

    def _active(self) -> dict[str, Any] | None:
        return next((b for b in self.branches if b["id"] == self.active_branch), None)

    def active_branch_data(self) -> dict[str, Any] | None:
        """The active named branch (its dict, `settings` included), or None."""
        return self._active()

    def get_branch(self, branch_id: str) -> dict[str, str]:
        for b in self.branches:
            if b["id"] == branch_id:
                return b
        raise TreeError(f"no branch with id {branch_id!r}")

    def _default_branch_name(self) -> str:
        names = {b["name"] for b in self.branches}
        n = len(self.branches) + 1
        while f"Branch {n}" in names:
            n += 1
        return f"Branch {n}"

    def create_branch(
        self, name: str = "", at: str | None = None, *, settings: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """A new branch ending at `at` (default: the cursor), made active.

        With no branches yet, the story so far first becomes "Main" (ending
        where the current story ends, not at the cursor, so nothing is lost
        when branching after an Undo). `settings`: copied into the new branch
        (and into that "Main"). The new branch records `at` as its `fork`.
        """
        at_node = self.get(self.cursor if at is None else at)
        extra = {"settings": dict(settings)} if settings else {}
        if not self.branches:
            self.branches.append({"id": self._new_id(), "name": "Main", "head": self.active_leaf(self.cursor),
                                  **copy.deepcopy(extra)})
        branch = {"id": self._new_id(), "name": (name or "").strip() or self._default_branch_name(),
                  "head": at_node.id, "fork": at_node.id, **extra}
        self.branches.append(branch)
        self.active_branch = branch["id"]  # before moving, so the old branch keeps its head
        self.move_cursor(at_node.id)
        return branch

    def switch_branch(self, branch_id: str) -> None:
        branch = self.get_branch(branch_id)
        self.active_branch = branch["id"]
        self.move_cursor(branch["head"])

    def rename_branch(self, branch_id: str, name: str) -> None:
        name = (name or "").strip()
        if not name:
            raise TreeError("a branch needs a name")
        self.get_branch(branch_id)["name"] = name

    def delete_branch(self, branch_id: str) -> None:
        """Remove the name only; the turns stay in the tree."""
        branch = self.get_branch(branch_id)
        self.branches.remove(branch)
        if self.active_branch == branch_id:
            self.active_branch = None

    # ------------------------------------------------------------------ #
    # Serialization
    # ------------------------------------------------------------------ #

    def to_dict(self) -> dict[str, Any]:
        """The `tree` object of the tale file (cursor is stored beside it)."""
        d: dict[str, Any] = {"nodes": {nid: n.to_dict() for nid, n in self.nodes.items()}, "root": self.root}
        if self.branches:
            d["branches"] = [copy.deepcopy(b) for b in self.branches]
            d["active_branch"] = self.active_branch
        return d

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        cursor: str | None = None,
        *,
        id_factory: IdFactory | None = None,
        clock: Clock | None = None,
    ) -> TurnTree:
        tree = cls.__new__(cls)
        tree._new_id = id_factory or new_id
        tree._now = clock or utc_now_iso
        try:
            data = as_object(data, "tree")
            raw_nodes = as_object(data["nodes"], "tree.nodes")
            tree.root = data["root"]
            raw_branches = as_list(data.get("branches"), "tree.branches")
        except KeyError as e:
            raise TreeError(f"tree missing field {e}") from None
        except ModelError as e:
            raise TreeError(str(e)) from None
        if not isinstance(tree.root, str) or (cursor is not None and not isinstance(cursor, str)):
            raise TreeError("tree root and cursor must be node ids")
        active = data.get("active_branch")
        if active is not None and not isinstance(active, str):
            raise TreeError("active_branch must be a branch id or null")
        try:
            tree.nodes = {}
            for key, nd in raw_nodes.items():
                node = Node.from_dict(nd)
                if node.id != key:
                    raise TreeError(f"node key {key!r} does not match its id {node.id!r}")
                tree.nodes[key] = node
        except ModelError as e:
            raise TreeError(str(e)) from None
        tree.cursor = cursor if cursor is not None else tree.root
        tree.branches = []
        for b in raw_branches:
            if not isinstance(b, dict) or not all(isinstance(b.get(k), str) for k in ("id", "name", "head")):
                raise TreeError(f"invalid branch {b!r}")
            # Keys this version does not know are kept in the branch (SPEC section 4.5).
            branch = {**extra_of(b, BRANCH_KEYS), "id": b["id"], "name": b["name"], "head": b["head"]}
            if b.get("fork") is not None:
                if not isinstance(b["fork"], str):
                    raise TreeError(f"branch {b['name']!r}: fork must be a node id")
                branch["fork"] = b["fork"]
            if b.get("settings") is not None:
                try:
                    branch["settings"] = as_view_settings(b["settings"], f"branch {b['name']!r}: settings")
                except ModelError as e:
                    raise TreeError(str(e)) from None
            tree.branches.append(branch)
        tree.active_branch = active
        tree.validate()
        return tree

    def validate(self) -> None:
        """Check structural consistency; raises TreeError on the first problem."""
        root = self.nodes.get(self.root)
        if root is None:
            raise TreeError("root node missing")
        if root.parent is not None or root.role != ROOT_ROLE:
            raise TreeError("root must have no parent and role 'root'")
        for node in self.nodes.values():
            if node.id != self.root and node.role not in ROLES:
                raise TreeError(f"node {node.id}: invalid role {node.role!r}")
            if node.id != self.root:
                parent = self.nodes.get(node.parent)  # type: ignore[arg-type]
                if parent is None:
                    raise TreeError(f"node {node.id}: parent {node.parent!r} missing")
                if node.id not in parent.children:
                    raise TreeError(f"node {node.id}: not listed in parent's children")
            if len(set(node.children)) != len(node.children):
                raise TreeError(f"node {node.id}: duplicate children")
            for cid in node.children:
                child = self.nodes.get(cid)
                if child is None:
                    raise TreeError(f"node {node.id}: child {cid!r} missing")
                if child.parent != node.id:
                    raise TreeError(f"node {cid}: parent does not match {node.id}")
            if node.active_child is not None and node.active_child not in node.children:
                raise TreeError(f"node {node.id}: active_child is not a child")
        # Every node reachable from the root exactly once (no cycles, no orphans).
        seen: set[str] = set()
        stack = [self.root]
        while stack:
            nid = stack.pop()
            if nid in seen:
                raise TreeError(f"node {nid} reachable twice (cycle)")
            seen.add(nid)
            stack.extend(self.nodes[nid].children)
        if seen != set(self.nodes):
            raise TreeError(f"unreachable nodes: {sorted(set(self.nodes) - seen)}")
        if self.cursor not in self.nodes:
            raise TreeError(f"cursor {self.cursor!r} is not a node")
        ids = [b["id"] for b in self.branches]
        if len(set(ids)) != len(ids):
            raise TreeError("duplicate branch ids")
        for b in self.branches:
            if b["head"] not in self.nodes:
                raise TreeError(f"branch {b['name']!r}: head {b['head']!r} is not a node")
            if "fork" in b and b["fork"] not in self.nodes:
                raise TreeError(f"branch {b['name']!r}: fork {b['fork']!r} is not a node")
        if self.active_branch is not None and self.active_branch not in ids:
            raise TreeError(f"active branch {self.active_branch!r} does not exist")
