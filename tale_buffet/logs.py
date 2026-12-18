"""Generation log (CLAUDE.md section 12): one JSON line per request, when the
user has switched logging on (off by default); day files older than
RETENTION_DAYS are deleted.

    logs/<tale name>/<YYYY-MM-DD>.jsonl     (unsaved tales: "_unsaved")

A record holds the exact request body, the source map, WI entries fired,
turns dropped for budget, the raw streamed response, parsed reasoning and
content, finish reason, timings and token usage. API keys never appear:
the request body carries none, the curl command references the environment
variable, and as a last guard any occurrence of a key value given to
`write` is replaced before the line is written.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

UNSAVED = "_unsaved"
CHATS = "chats"  # group folder of the chat logs
# Folders of the log directory that are not a tale's. A tale with
# one of these names (on Windows also "Chats") logs to "<name>~tale":
# "~" cannot occur in a tale name, so that folder is its own.
CHRONICLES = "chronicles"  # the chronicles' logs: logs/chronicles/<name>/
RESERVED = (UNSAVED, CHATS, CHRONICLES)
SUFFIX = "~tale"  # "~adventure" before 2026-11-22 (migrate_suffixes)
REDACTED = "<redacted>"
_SAFE = re.compile(r"[^\w\- .()']")
# Logs are for troubleshooting: written only when the user switches them on
# (the Inspector, 2026-11-29), and day files older than this are deleted.
RETENTION_DAYS = 30
_DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl")


def _usable(secrets: Iterable[str | None]) -> list[str]:
    return [s for s in secrets if s and len(s) >= 8]


def redact_text(text: str, secrets: Iterable[str | None]) -> str:
    """`text` with each secret (as it is, and as JSON writes it inside a
    string: a key with a quote or a backslash looks different there) replaced."""
    for secret in _usable(secrets):
        for form in dict.fromkeys((secret, json.dumps(secret, ensure_ascii=False)[1:-1],
                                   json.dumps(secret)[1:-1])):
            text = text.replace(form, REDACTED)
    return text


def redact(value: Any, secrets: Iterable[str | None]) -> Any:
    """A copy of a record (dicts, lists, strings) with the secrets replaced in
    every string: the inspector shows the record itself, not the log line."""
    secrets = _usable(secrets)
    if not secrets:
        return value

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return redact_text(v, secrets)
        if isinstance(v, dict):
            return {walk(k) if isinstance(k, str) else k: walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        return v

    return walk(value)


def _dir_name(tale: str | None) -> str:
    if not tale:
        return UNSAVED
    name = _SAFE.sub("_", tale).strip(" .")[:100]
    if not name:
        return UNSAVED
    if name.lower() in RESERVED:
        name += SUFFIX
    return name


class GenerationLog:
    def __init__(self, directory: str | Path = "logs", *, keep_days: int = RETENTION_DAYS):
        self.directory = Path(directory)
        self.keep_days = keep_days
        self._pruned_on: date | None = None

    def prune(self, today: date | None = None) -> list[Path]:
        """Delete the day files (`YYYY-MM-DD.jsonl`) older than `keep_days`,
        and the folders that leaves empty. Nothing else in the log directory
        is touched. Returns the files deleted. Raises OSError."""
        today = today or date.today()
        self._pruned_on = today
        removed: list[Path] = []
        try:
            cutoff = today - timedelta(days=self.keep_days)
        except OverflowError:
            return removed  # kept longer than the calendar goes back ("forever"): nothing is that old
        if not self.directory.is_dir():
            return removed
        for f in [*self.directory.glob("*/*.jsonl"), *self.directory.glob("*/*/*.jsonl")]:
            if not _DAY_FILE.fullmatch(f.name):
                continue
            try:
                day = date.fromisoformat(f.stem)
            except ValueError:
                continue
            if day < cutoff and f.is_file():
                f.unlink()
                removed.append(f)
        for folder in sorted({p for f in removed for p in (f.parent, f.parent.parent)}, key=lambda p: -len(p.parts)):
            if folder != self.directory and folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()
        return removed

    def prune_daily(self, *, force: bool = False) -> None:
        """`prune`, at most once a day (called with every generation, logged or
        not, so an app left running keeps the folder in check; `force`: now,
        e.g. after the retention period changed). Never raises."""
        if force or self._pruned_on != date.today():
            try:
                self.prune()
            except OSError:
                pass  # tried again tomorrow

    def path_for(self, tale: str | None, when: datetime | None = None, *, group: str | None = None) -> Path:
        """`group` puts the folder one level down (chats: logs/chats/<id>/)."""
        day = (when or datetime.now()).strftime("%Y-%m-%d")
        if group:  # the reserved names only matter at the top level
            name = _SAFE.sub("_", tale or "").strip(" .")[:100] or UNSAVED
            return self.directory / group / name / f"{day}.jsonl"
        return self.directory / _dir_name(tale) / f"{day}.jsonl"

    def migrate_suffixes(self, notes: list[str] | None = None) -> list[str]:
        """At startup: folders named "<name>~adventure" (before 2026-11-22)
        become "<name>~tale" when that does not exist. Returns the new names.
        A folder left because "<name>~tale" exists too gets a startup note in
        `notes` (as the folder migrations give), naming both."""
        moved: list[str] = []
        if not self.directory.is_dir():
            return moved
        for p in sorted(self.directory.iterdir()):
            if p.is_dir() and p.name.endswith("~adventure"):
                dst = p.with_name(p.name[: -len("~adventure")] + SUFFIX)
                if not dst.exists():
                    p.rename(dst)
                    moved.append(dst.name)
                elif notes is not None:
                    notes.append(f"The log folder '{p}' (from before the rename to '~tale') is still there, "
                                 f"but '{dst}' exists too, so '{dst}' is used. Move the logs you need "
                                 f"from '{p}' into it, then delete '{p}'.")
        return moved

    def rename(self, old: str, new: str, *, group: str | None = None) -> None:
        """Move a tale's (or, with `group`, a chronicle's) log folder along with
        the renamed document (if the target is free)."""
        if group:
            src, dst = self.path_for(old, group=group).parent, self.path_for(new, group=group).parent
        else:
            src, dst = self.directory / _dir_name(old), self.directory / _dir_name(new)
        if src.is_dir() and not dst.exists():
            src.rename(dst)

    def write(
        self,
        tale: str | None,
        record: dict[str, Any],
        *,
        secrets: Iterable[str | None] = (),
        group: str | None = None,
    ) -> Path:
        """Append one record. Raises OSError if the file cannot be written."""
        line = redact_text(json.dumps(record, ensure_ascii=False, default=str), secrets)
        path = self.path_for(tale, group=group)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(line + "\n")
        return path


def read_log(path: str | Path) -> list[dict[str, Any]]:
    """All records of a log file (for tests and tooling)."""
    out = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out
