"""Tale storage (CLAUDE.md section 3 / 15).

A small interface so the JSON-file store can later be swapped for SQLite
without touching the session or UI. Tales are addressed by a *name*:
the file stem for the JSON store, chosen by the user ("save as") or derived
from the title.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from .tale import Tale
from .files import atomic_write_bytes, atomic_write_json

if TYPE_CHECKING:
    from .packages import PackageStore


class StorageError(ValueError):
    """A name is invalid, a file is missing or unreadable."""


class TaleNotFound(StorageError):
    pass


class ReadOnlyDocument(StorageError):
    """A document of a newer format version (SPEC section 4.5) is never written."""


@dataclass
class TaleInfo:
    name: str
    title: str
    modified: str  # ISO timestamp
    error: str | None = None  # set when the file exists but cannot be read
    attached: str | None = None  # chats: the tale or chronicle they are attached to
    attached_kind: str | None = None  # chats: "tale" | "chronicle" (2026-11-30)
    attached_scene: str | None = None  # chats: the fixed scene of a chronicle attachment
    role: str | None = None  # chats: "creator" for a Creator chat (section 22)

    def to_dict(self) -> dict[str, str | None]:
        d = {"name": self.name, "title": self.title, "modified": self.modified, "error": self.error}
        if self.attached is not None:
            d["attached"] = self.attached
            d["attached_kind"] = self.attached_kind or "tale"
            if self.attached_scene:
                d["attached_scene"] = self.attached_scene
        if self.role:
            d["role"] = self.role
        return d


class TaleStore(Protocol):
    def list(self) -> list[TaleInfo]: ...
    def exists(self, name: str) -> bool: ...
    def load(self, name: str) -> Tale: ...
    def save(self, name: str, tale: Tale) -> None: ...
    def delete(self, name: str) -> None: ...
    def rename(self, old: str, new: str) -> None: ...
    def modified(self, name: str) -> float | None: ...


def stored_modified(store: Any, name: str | None) -> float | None:
    """The open document's modified time for the page (None: no file yet, or a
    store without one): the left panel's lists re-sort when it changes."""
    if store is None or not name or not hasattr(store, "modified"):
        return None
    return store.modified(name)


# --------------------------------------------------------------------------- #
# Names
# --------------------------------------------------------------------------- #

_NAME_RE = re.compile(r"[\w][\w\- .()']{0,99}")
# Device names Windows reserves, with any extension (and spaces before it:
# "nul .json" is the device too). `\w` lets the superscript digits through.
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul",
                     *(f"{d}{i}" for d in ("com", "lpt") for i in (*"0123456789", "¹", "²", "³"))}


def validate_name(name: str) -> str:
    """Return the cleaned name or raise StorageError. Names are file stems: no paths."""
    name = (name or "").strip()
    if not name:
        raise StorageError("tale name is empty")
    if not _NAME_RE.fullmatch(name) or name.endswith(".") or ".." in name:
        raise StorageError(
            f"invalid tale name {name!r}: use letters, digits, spaces and - _ . ( ) ' (max 100 chars)"
        )
    if name.split(".")[0].rstrip(" ").lower() in _WINDOWS_RESERVED:
        raise StorageError(f"{name!r} is a reserved file name on Windows")
    return name


def name_from_title(title: str) -> str:
    """A valid default name for a title: unsupported characters become '-'."""
    s = re.sub(r"[^\w\- .()']+", "-", (title or "").strip())
    s = re.sub(r"\(\s*[-\s]*\)", "", s)  # brackets left empty, e.g. from an emoji: "(🎭)"
    s = re.sub(r"\s{2,}", " ", s)
    s = re.sub(r"-{2,}", "-", s).strip("-. ")[:100].rstrip(". ")
    if not s or not s[0].isalnum() and s[0] != "_":
        s = ("tale " + s).strip()
    try:
        return validate_name(s)
    except StorageError:
        return "tale"


def migrate_folder(old: str | Path, new: str | Path) -> str | None:
    """At startup (docs/plans/2026-11-22-rename-tales.md): when only `old`
    exists, rename it to `new` (tales were called adventures before
    2026-11-22). When both exist, `new` is used and the returned warning
    names the old folder; nothing is merged. Returns None otherwise."""
    old, new = Path(old), Path(new)
    if not old.is_dir():
        return None
    if new.exists():
        return (f"The folder {str(old)!r} (tales saved before the rename to 'tales') is still there, but "
                f"{str(new)!r} exists too, so {str(new)!r} is used. Move the files you need from {str(old)!r} "
                f"into it, then delete {str(old)!r}.")
    os.replace(old, new)
    return None


def migrate_packages_folder(old: str | Path, new: str | Path) -> str | None:
    """At startup: script packages move from `old` to `new` (2026-11-22). An
    empty `new` (left behind when the tracked `scripts/smoke.py` moved to
    tests/) does not count as existing."""
    old, new = Path(old), Path(new)
    if old.is_dir() and new.is_dir() and not any(new.iterdir()):
        new.rmdir()
    warning = migrate_folder(old, new)
    if warning:
        warning = (f"The folder {str(old)!r} (script packages installed before the move to {str(new)!r}) is still "
                   f"there, but {str(new)!r} exists too, so {str(new)!r} is used. Move the packages you need into "
                   f"it, then delete {str(old)!r}.")
    return warning


def unique_name(store: TaleStore, base: str, *, keep: str | None = None) -> str:
    """`base`, or `base (2)`, `base (3)`, … — the first one not taken (`keep` counts as free)."""
    base = validate_name(base)
    free = lambda n: (keep is not None and n.lower() == keep.lower()) or not store.exists(n)  # noqa: E731
    if free(base):
        return base
    n = 2
    while True:
        suffix = f" ({n})"
        name = base[: 100 - len(suffix)].rstrip(" .") + suffix
        if free(name):
            return name
        n += 1


def follows_title(name: str, title: str) -> bool:
    """True if `name` is the default file name for `title` (possibly with a " (n)" suffix).

    Such a file was named automatically, so it is renamed when the title changes.
    """
    base = name_from_title(title)
    if name == base:
        return True
    m = re.fullmatch(r"(.*)( \(\d+\))", name)
    return bool(m) and m.group(1) == base[: 100 - len(m.group(2))].rstrip(" .")


# --------------------------------------------------------------------------- #
# JSON files
# --------------------------------------------------------------------------- #


class JsonFileStore:
    """One `<name>.json` per document in a directory. Writes are atomic.

    Stores tales by default; `loader` / `noun` make it store other
    documents with `to_dict()` (chats: `JsonFileStore("chats", Chat.from_dict, "chat")`).

    With `packages` (tales and chronicles, section 18), script code never goes into
    the files: saving moves a script's own code into a package first, and
    loading loads each script's code from its package. A file that still
    holds code is written back with references once it has been loaded.

    With `migrate` (tales and chronicles): a change of the stored data made
    when a file is loaded (the summary layer, 2026-11-30). `migrate(doc)`
    changes the loaded document and returns a note, or None when there was
    nothing to change. Before the file is first rewritten that way, it is
    copied once to `<backups>/<folder>/<name>.<migration>.<hash>.json`
    (`<hash>`: the start of the file's SHA-256; kept when that copy exists); when that copy cannot be written, the file is left
    as it was and the document is loaded without the change. The notes
    collect in `notes` for the session to show.
    """

    def __init__(
        self,
        directory: str | Path = "tales",
        loader: Callable[[dict[str, Any]], Any] = Tale.from_dict,
        noun: str = "tale",
        packages: PackageStore | None = None,
        *,
        migrate: Callable[[Any], str | None] | None = None,
        migration: str = "pre-summary-layer",
        backups: str | Path | None = None,
    ):
        self.dir = Path(directory)
        self.loader = loader
        self.noun = noun
        self.packages = packages
        self.migrate = migrate
        self.migration = migration
        self.backups = Path(backups) if backups is not None else None
        self.notes: list[str] = []

    def _path(self, name: str) -> Path:
        return self.dir / f"{validate_name(name)}.json"

    def list(self) -> list[TaleInfo]:
        if not self.dir.is_dir():
            return []
        out = []
        for p in self.dir.glob("*.json"):
            modified = datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                raw = data.get("attached")
                attached, kind = (raw, "tale") if isinstance(raw, str) and raw else (None, None)
                scene = None
                if isinstance(raw, dict) and isinstance(raw.get("name"), str) and raw["name"]:
                    attached, kind = raw["name"], raw.get("kind") if raw.get("kind") in ("tale", "chronicle") else "tale"
                    scene = raw.get("scene") if kind == "chronicle" and isinstance(raw.get("scene"), str) else None
                role = data.get("role") if isinstance(data.get("role"), str) else None
                out.append(TaleInfo(p.stem, str(data.get("title") or ""), modified, attached=attached,
                                    attached_kind=kind, attached_scene=scene, role=role or None))
            except (OSError, ValueError, RecursionError, AttributeError) as e:
                out.append(TaleInfo(p.stem, "", modified, error=f"unreadable: {e}"))
        out.sort(key=lambda a: a.modified, reverse=True)
        return out

    def exists(self, name: str) -> bool:
        return self._path(name).exists()

    def load(self, name: str) -> Tale:
        p = self._path(name)
        try:
            raw = p.read_bytes()
            data = json.loads(raw.decode("utf-8"))
        except FileNotFoundError:
            raise TaleNotFound(f"no {self.noun} named {name!r}") from None
        except (OSError, ValueError, RecursionError) as e:
            raise StorageError(f"cannot read {p.name}: {e}") from None
        if not isinstance(data, dict):
            raise StorageError(f"{p.name} is not an {self.noun} file" if self.noun[0] in "aeiou" else f"{p.name} is not a {self.noun} file")
        try:
            doc = self.loader(data)
        except ValueError as e:  # ModelError / TreeError
            raise StorageError(f"{p.name}: {e}") from None
        if getattr(doc, "newer", None):
            # A newer file (SPEC section 4.5): read-only, so no migration and
            # no rewrite; referenced script code is loaded to be shown.
            scripts = getattr(doc, "scripts", None)
            if self.packages is not None and scripts is not None:
                for s in scripts.items:
                    if s.package is not None:
                        self.packages.load(s)
            return doc
        if self.migrate is not None:
            doc = self._migrate(p, raw, data, doc)
        scripts = getattr(doc, "scripts", None)
        if self.packages is not None and scripts is not None and scripts.items:
            from .packages import PackageError

            try:
                moved = self.packages.attach(scripts.items)
            except (OSError, PackageError):
                moved = False  # the code stays in the file and keeps running; tried again next time
            if moved:
                try:
                    atomic_write_json(p, doc.to_dict())
                except OSError:
                    pass
        return doc

    def backup_path(self, name: str, raw: bytes) -> Path | None:
        """Where the copy of `name` as it was (`raw`, its bytes) goes before
        the migration. Named after its contents too, so a copy is only ever
        kept in place of the very same file: another file that takes the name
        later (a rename, a delete, an import) gets a copy of its own."""
        if self.backups is None:
            return None
        digest = hashlib.sha256(raw).hexdigest()[:12]
        return self.backups / self.dir.name / f"{validate_name(name)}.{self.migration}.{digest}.json"

    def _migrate(self, p: Path, raw: bytes, data: dict[str, Any], doc: Any) -> Any:
        note = self.migrate(doc)
        if not note:
            return doc
        backup = self.backup_path(p.stem, raw)
        try:
            if backup is not None and not backup.exists():
                atomic_write_bytes(backup, raw)
        except OSError as e:
            self.notes.append(f"{p.name}: not updated ({note}), because no backup copy could be written to "
                              f"{backup}: {e}. It works as before; the update is tried again when it is opened.")
            return self.loader(data)  # as it was: nothing is changed without a copy
        try:
            atomic_write_json(p, doc.to_dict())
        except OSError as e:
            self.notes.append(f"{p.name}: {note}, but the file could not be rewritten ({e}); it is saved with "
                              f"the next change.")
            return doc
        where = f" A copy of the file as it was is in {backup}." if backup is not None else ""
        self.notes.append(f"{p.name}: {note}.{where}")
        return doc

    def raw(self, name: str) -> dict[str, Any]:
        """The file as it is (a library export of a newer document carries it unchanged)."""
        p = self._path(name)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise TaleNotFound(f"no {self.noun} named {name!r}") from None
        except (OSError, ValueError, RecursionError) as e:
            raise StorageError(f"cannot read {p.name}: {e}") from None
        if not isinstance(data, dict):
            raise StorageError(f"{p.name} is not a {self.noun} file")
        return data

    def save(self, name: str, tale: Any) -> None:
        newer = getattr(tale, "newer", None)
        if newer:
            raise ReadOnlyDocument(f"{self.noun} {name!r} was made by a newer Tale Buffet (format {newer}): "
                                   "it is read-only and is not saved")
        scripts = getattr(tale, "scripts", None)
        if self.packages is not None and scripts is not None and scripts.items:
            from .packages import PackageError

            try:
                self.packages.externalize(scripts.items)
            except PackageError as e:
                raise StorageError(f"cannot keep the script code in a package: {e}") from None
        atomic_write_json(self._path(name), tale.to_dict())

    def modified(self, name: str) -> float | None:
        """When the document last changed (a timestamp that differs after every
        save), or None if there is none: lets a reader keep a loaded copy."""
        try:
            return self._path(name).stat().st_mtime
        except (OSError, StorageError):
            return None

    def delete(self, name: str) -> None:
        p = self._path(name)
        try:
            p.unlink()
        except FileNotFoundError:
            raise TaleNotFound(f"no {self.noun} named {name!r}") from None

    def rename(self, old: str, new: str) -> None:
        src, dst = self._path(old), self._path(new)
        if src == dst:
            return
        if dst.exists() and not (os.path.normcase(str(src)) == os.path.normcase(str(dst))):
            raise StorageError(f"an {self.noun} named {new!r} already exists")
        try:
            os.replace(src, dst)
        except FileNotFoundError:
            raise TaleNotFound(f"no {self.noun} named {old!r}") from None
