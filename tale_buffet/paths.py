"""Where files live: the app folder and the data folder (docs/SPEC.md section 4.3).

The **app folder** (the checkout, or a packaged build's folder) holds the
code, the page and the built-in presets (a packaged build reads them from
its internal folder: `resource_root`); the app never writes there (except
the development-only Copy to built-in, section 8). Everything personal
lives in one **data folder**:

    --data DIR                        if given
    <app folder>/data/                if it exists (portable mode)
    the per-user folder               %APPDATA%\\Tale Buffet,
                                      ~/Library/Application Support/Tale Buffet,
                                      $XDG_DATA_HOME/tale-buffet or ~/.local/share/tale-buffet

`resolve` is pure (the environment, platform and home are passed in), so
every platform can be tested anywhere. A data folder must be missing (it is
created), empty, or carry the marker file; anything else is refused, so a
mistaken `--data C:\\Users\\me` cannot scatter files.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

MARKER = "tale-buffet-data.json"
MARKER_FORMAT = 1
PORTABLE = "data"
# Data that lived directly in the app folder before 2026-11-29.
LEGACY = ("tales", "adventures", "chronicles", "chats", "logs", "scripts", "script_packages",
          "config.json", "config.json.unreadable", ".env", "app_state.json")


class DataFolderError(Exception):
    """The chosen data folder cannot be used (the app does not start)."""


@dataclass(frozen=True)
class DataPaths:
    root: Path  # the data folder
    app: Path  # the app folder (a packaged build: the folder of Tale Buffet.exe)
    how: str  # "--data", "portable" or "per-user"
    # Where the app's own files are read from (built-in presets, scripts,
    # samples): the app folder, or a packaged build's internal folder.
    resources: Path | None = None
    frozen: bool = False  # a packaged build (PyInstaller)

    @property
    def resource_dir(self) -> Path:
        return self.resources if self.resources is not None else self.app

    @property
    def tales(self) -> Path:
        return self.root / "tales"

    @property
    def chronicles(self) -> Path:
        return self.root / "chronicles"

    @property
    def chats(self) -> Path:
        return self.root / "chats"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def scripts(self) -> Path:
        return self.root / "scripts"

    @property
    def presets(self) -> Path:
        """The user's presets (and edited built-ins)."""
        return self.root / "presets"

    @property
    def builtin_presets(self) -> Path:
        return self.resource_dir / "presets"

    @property
    def builtin_scripts(self) -> Path:
        """The script packages shipped with the app (section 18; read-only)."""
        return self.resource_dir / "builtin_scripts"

    @property
    def samples(self) -> Path:
        """The sample tale and chronicle (section 22; read-only)."""
        return self.resource_dir / "samples"

    @property
    def config(self) -> Path:
        return self.root / "config.json"

    @property
    def env(self) -> Path:
        return self.root / ".env"

    @property
    def app_state(self) -> Path:
        return self.root / "app_state.json"

    @property
    def settings(self) -> Path:
        """The user's settings (section 21; only changed keys)."""
        return self.root / "settings.json"

    @property
    def marker(self) -> Path:
        return self.root / MARKER

    @property
    def is_git_checkout(self) -> bool:
        """The app folder is a git checkout: Copy to built-in presets is offered
        (never in a packaged build)."""
        return not self.frozen and (self.app / ".git").exists()


def is_frozen() -> bool:
    """A packaged build (PyInstaller sets `sys.frozen`)."""
    return bool(getattr(sys, "frozen", False))


def app_dir(*, frozen: bool | None = None, executable: str | None = None) -> Path:
    """The folder holding `tale_buffet/` and `presets/` for a clone; for a
    frozen (packaged) build, the folder of the executable (where a portable
    `data` folder is looked for), never the build's internal folder."""
    if frozen is None:
        frozen = is_frozen()
    if frozen:
        return Path(executable or sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def resource_root(*, frozen: bool | None = None, meipass: str | None = None) -> Path:
    """Where the app's own files are read from: the page
    (`tale_buffet/static/`), the field guide (`tale_buffet/guide/`), the
    built-in `presets/`, `samples/` and `builtin_scripts/`. A clone: the
    repository folder; a packaged build: its internal folder
    (`sys._MEIPASS`). Every reader builds resource paths from here."""
    if frozen is None:
        frozen = is_frozen()
    if frozen:
        base = meipass or getattr(sys, "_MEIPASS", None)
        return Path(base).resolve() if base else app_dir(frozen=True)
    return Path(__file__).resolve().parent.parent


def resource(*parts: str) -> Path:
    """A path among the app's own files (see `resource_root`)."""
    return resource_root().joinpath(*parts)


def per_user_dir(platform: str, env: Mapping[str, str], home: Path) -> Path:
    if platform.startswith("win"):
        base = env.get("APPDATA")
        return Path(base) / "Tale Buffet" if base else home / "AppData" / "Roaming" / "Tale Buffet"
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Tale Buffet"
    xdg = env.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg and os.path.isabs(xdg) else home / ".local" / "share") / "tale-buffet"


def legacy_items(app: Path) -> list[str]:
    """Names of the old data items still directly in the app folder."""
    return [n for n in LEGACY if os.path.lexists(app / n)]


def resolve(data: str | Path | None, app: Path, *, env: Mapping[str, str], platform: str, home: Path,
            cwd: Path, frozen: bool = False, resources: Path | None = None) -> DataPaths:
    """Which data folder to use (nothing is created or checked here).
    `frozen`: a packaged build, whose folder never held data from before the
    data folder (no legacy move)."""
    extra = {"resources": resources, "frozen": frozen}
    if data:
        p = Path(data).expanduser()
        return DataPaths((p if p.is_absolute() else cwd / p).resolve(), app, "--data", **extra)
    portable = app / PORTABLE
    # Old data in a clone's folder moves to data/ (migrate_legacy).
    if portable.is_dir() or (not frozen and legacy_items(app)):
        return DataPaths(portable, app, "portable", **extra)
    return DataPaths(per_user_dir(platform, env, home), app, "per-user", **extra)


def resolve_here(data: str | Path | None) -> DataPaths:
    """`resolve` for this process."""
    frozen = is_frozen()
    return resolve(data, app_dir(), env=os.environ, platform=sys.platform, home=Path.home(), cwd=Path.cwd(),
                   frozen=frozen, resources=resource_root() if frozen else None)


def _has_marker(root: Path) -> bool:
    try:
        data = json.loads((root / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return isinstance(data, dict) and isinstance(data.get("format"), int)


def marker_note(root: Path) -> str | None:
    """A startup note when a newer Tale Buffet wrote the marker (SPEC section
    4.5). The folder is used: every file in it is checked on its own."""
    from . import formats

    try:
        data = json.loads((root / MARKER).read_text(encoding="utf-8"))
        newer = formats.check("data_folder", data)
    except (OSError, ValueError, RecursionError):
        return None
    if not newer:
        return None
    return (f"The data folder {root} was set up by a newer Tale Buffet ({MARKER}: format {newer}; this version "
            f"reads up to {formats.CURRENT['data_folder']}). It is used; files this version cannot read are "
            "shown read-only or skipped.")


def write_marker(root: Path) -> None:
    from .files import atomic_write_json

    created = datetime.now(timezone.utc).isoformat(timespec="seconds")
    atomic_write_json(root / MARKER, {"format": MARKER_FORMAT, "created": created})


def prepare(paths: DataPaths) -> None:
    """The safety rule: a missing folder is created and an empty one taken
    (both get the marker); a folder with the marker is used as it is. Any
    other folder raises DataFolderError and the app does not start."""
    root = paths.root
    if root.exists() and not root.is_dir():
        raise DataFolderError(f"The data folder {root} is a file, not a folder.")
    if root.is_dir():
        if _has_marker(root):
            return
        if any(root.iterdir()):
            raise DataFolderError(
                f"The data folder {root} already holds other files and is not a Tale Buffet data folder "
                f"(it has no {MARKER}). Choose a new or empty folder with --data, or add the marker file if "
                f"this really is the app's data.")
    try:
        root.mkdir(parents=True, exist_ok=True)
        write_marker(root)
    except OSError as e:
        raise DataFolderError(f"Cannot create the data folder {root}: {e}") from None


def migrate_legacy(paths: DataPaths) -> list[str]:
    """Move old data from the app folder into the data folder (portable mode
    only; with --data or the per-user folder the items are named in a note).

    Each item is renamed (same drive). An item whose destination already
    exists is left in place with a note, so an interrupted move resumes on
    the next start and running it again changes nothing. Returns the notes.
    Skipped in a packaged build: its folder never held such data.
    """
    if paths.frozen:
        return []
    left = legacy_items(paths.app)
    if not left:
        return []
    if paths.how != "portable" or paths.root != paths.app / PORTABLE:
        return [f"Data from before the data folder is still in the app folder {paths.app}: {', '.join(left)}. "
                f"It is not used: the data folder is {paths.root}. Move what you need there."]
    notes: list[str] = []
    for name in left:
        src, dst = paths.app / name, paths.root / name
        if os.path.lexists(dst):
            notes.append(f"{src} was not moved into the data folder: {dst} exists too, so that one is used. "
                         f"Move the files you need from {src} into it, then delete {src}.")
            continue
        try:
            os.replace(src, dst)
        except OSError as e:
            notes.append(f"Could not move {src} into the data folder {paths.root}: {e}. Tried again at the next start.")
    if not _has_marker(paths.root):
        write_marker(paths.root)
    return notes
