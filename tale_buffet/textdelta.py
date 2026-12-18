"""Line deltas between two texts, and version lists stored as deltas with
keyframes. Pure: no I/O. Not used yet: written for the 2026-11-21 direction
document (superseded by per-turn directions, docs/plans/2026-11-22-per-turn-
direction.md) and kept for the Chronicles world state.

    ops = make(base, new)          # apply(base, ops) == new
    raw = encode_versions(versions)
    versions = decode_versions(raw)

Ops work on lines as `str.splitlines(keepends=True)` gives them, so line
endings (LF, CRLF) and a last line without a newline survive exactly:
    ["=", n]        keep the next n lines of the base
    ["-", n]        drop the next n lines of the base
    ["+", [lines]]  insert these lines
`apply` must consume the base exactly.

For the scenes' world state: Memory grows by appending a summary (one `+` op).
"""

from __future__ import annotations

import difflib
from typing import Any, Mapping

from .model import ModelError

# A version is stored whole in the file at id 1 and every this many ids
# (20, 40, ...), so a damaged delta cannot spread far.
KEYFRAME_EVERY = 20


def _lines(text: str) -> list[str]:
    return text.splitlines(keepends=True)


def make(base: str, new: str) -> list[list[Any]]:
    """The ops that turn `base` into `new`."""
    a, b = _lines(base), _lines(new)
    ops: list[list[Any]] = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            ops.append(["=", i2 - i1])
            continue
        if tag in ("delete", "replace"):
            ops.append(["-", i2 - i1])
        if tag in ("insert", "replace"):
            ops.append(["+", b[j1:j2]])
    return ops


def _count(arg: Any) -> int:
    if isinstance(arg, bool) or not isinstance(arg, int) or arg < 0:
        raise ValueError(f"line count {arg!r} must be a whole number >= 0")
    return arg


def apply(base: str, ops: Any) -> str:
    """`base` with `ops` applied. ValueError if the ops are malformed or do not
    consume the base exactly (they were made against another text)."""
    if not isinstance(ops, list):
        raise ValueError("ops must be a list")
    a = _lines(base)
    pos = 0
    out: list[str] = []
    for op in ops:
        if not isinstance(op, list) or len(op) != 2:
            raise ValueError(f"malformed op {op!r}")
        kind, arg = op
        if kind == "+":
            if not isinstance(arg, list) or not all(isinstance(s, str) for s in arg):
                raise ValueError("an insert must list lines of text")
            out.extend(arg)
        elif kind in ("=", "-"):
            n = _count(arg)
            if pos + n > len(a):
                raise ValueError("the ops go past the end of the base text")
            if kind == "=":
                out.extend(a[pos : pos + n])
            pos += n
        else:
            raise ValueError(f"unknown op {kind!r}")
    if pos != len(a):
        raise ValueError("the ops do not cover the whole base text")
    return "".join(out)


# --------------------------------------------------------------------------- #
# Version lists (mirrors script_state.encode_snapshots / decode_snapshots)
# --------------------------------------------------------------------------- #


def is_keyframe(version_id: int, keyframe_every: int = KEYFRAME_EVERY) -> bool:
    return version_id == 1 or version_id % keyframe_every == 0


def encode_versions(versions: Mapping[int, str], keyframe_every: int = KEYFRAME_EVERY) -> list[dict[str, Any]]:
    """For saving: `{id: whole text}` as a list in id order. Keyframes (id 1,
    every `keyframe_every`-th, and any version whose previous id is missing)
    are whole (`text`); the others are `{base, ops}` against the previous id."""
    out: list[dict[str, Any]] = []
    for vid in sorted(versions):
        text = versions[vid]
        prev = vid - 1
        if is_keyframe(vid, keyframe_every) or prev not in versions:
            out.append({"id": vid, "text": text})
        else:
            out.append({"id": vid, "base": prev, "ops": make(versions[prev], text)})
    return out


def decode_versions(raw: Any, what: str = "directions") -> dict[int, str]:
    """For loading: whole texts by id, rebuilt in order. A malformed entry or
    a delta that does not fit its base is a ModelError naming the version."""
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise ModelError(f"{what} must be a list")
    versions: dict[int, str] = {}
    last = 0
    for item in raw:
        if not isinstance(item, dict):
            raise ModelError(f"{what}: each version must be an object")
        vid = item.get("id")
        if isinstance(vid, bool) or not isinstance(vid, int) or vid <= last:
            raise ModelError(f"{what}: version id {vid!r} must be a whole number above {last}")
        last = vid
        where = f"{what}: version {vid}"
        if "text" in item:
            if not isinstance(item["text"], str) or "ops" in item:
                raise ModelError(f"{where}: text must be text, without ops")
            versions[vid] = item["text"]
            continue
        base = item.get("base")
        if isinstance(base, bool) or not isinstance(base, int) or base not in versions:
            raise ModelError(f"{where}: base {base!r} is not an earlier version")
        try:
            versions[vid] = apply(versions[base], item.get("ops"))
        except ValueError as e:
            raise ModelError(f"{where}: the delta does not fit its base (version {base}): {e}") from None
    return versions
