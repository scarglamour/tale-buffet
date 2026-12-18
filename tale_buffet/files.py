"""Writing files safely: the one place that knows how.

A file is written to a temporary file in the same directory and then moved
over the target, so a crash or a full disk mid-write leaves the old file
intact instead of half a new one. Used for tales, chats, presets,
config.json, app_state.json and .env.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_text(path: str | Path, text: str, *, newline: str | None = "\n") -> None:
    """Replace `path` with `text` (UTF-8), creating its directory if needed.

    `newline`: how line breaks are written ("\\n" by default; None = the
    platform's own, as a plain text-mode write does). Raises OSError.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.stem}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(text)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_bytes(path: str | Path, data: bytes) -> None:
    """Replace `path` with `data` as it is (a copy of a file). Raises OSError."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.stem}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str | Path, data: Any, *, ensure_ascii: bool = False) -> None:
    """`data` as indented JSON with a final line break."""
    atomic_write_text(path, json.dumps(data, ensure_ascii=ensure_ascii, indent=2) + "\n")
