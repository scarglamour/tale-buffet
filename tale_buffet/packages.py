"""Script packages: shared, pinned script code from git repositories
(section 18, docs/plans/2026-11-20-script-packages.md).

Script code lives once on disk, in `scripts/<package id>/<commit>/`,
and tales store only a reference (`model.PackageRef`: package id, commit,
hash of the code, and where it came from). Layout of one installed commit:

    scripts/<id>/<commit>/package.json     the manifest (written last)
    scripts/<id>/<commit>/files/<path>     the hook files, LICENSE, README

Sources: GitHub (over HTTPS, no git needed), a local clone (read at a commit
with `git`, so uncommitted changes are never picked up), or any other git URL
(a bare clone kept in `scripts/.cache`). Code with no repository at
all (a tale's own code from before packages) is kept as a read-only
**snapshot** package, `<script name>-snapshot/<hash prefix>/`, so no code has
to stay in tale files.

No script code runs here: installing only copies files. The sandbox is still
the only place code runs.

**Built-in packages** (2026-12-04, docs/plans/2026-12-04-script-packages-builtin-paste.md):
pre-downloaded GitHub commits shipped in the app folder's
`builtin_scripts/<id>/<commit>/` (the store's layout, plus `files/NOTICE.md`
with the author's permission), made with `tools/make_builtin_scripts.py`.
Installing one copies it into the store with no network; its manifest names
the GitHub source, so a tale using it stays portable.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Iterator, Protocol
from urllib.parse import quote

import httpx

from . import formats
from .files import atomic_write_json, atomic_write_text
from .model import HOOKS, PackageRef, Script, utc_now_iso

MANIFEST = "package.json"
CACHE = ".cache"
# Files kept beside the hooks (the license must travel with the code).
EXTRA_FILES = re.compile(r"^(license|licence|copying|readme)(\.[a-z]+)?$", re.IGNORECASE)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# The largest repository file a package may take (a hook, LICENSE, README):
# files are read whole into memory.
MAX_FILE_BYTES = 5 * 1024 * 1024


class PackageError(Exception):
    """Installing, finding or loading a package failed (shown to the user)."""


def _normalize(code: str) -> str:
    # Line endings and trailing blank space do not make code different: the
    # same file loaded by hand and from a repository must match.
    return code.replace("\r\n", "\n").rstrip()


def code_hash(code: dict[str, str]) -> str:
    """The hash of a script's four hooks, in a fixed order."""
    h = hashlib.sha256()
    for hook in HOOKS:
        h.update(hook.encode() + b"\0" + _normalize(code.get(hook, "")).encode("utf-8") + b"\0")
    return h.hexdigest()


def safe_repo_path(path: str) -> str:
    """`path` (a file of a repository) if it can be stored under a package's
    `files/` as it is: relative, "/"-separated, no "." / ".." parts, no
    drive, stream (":") or backslash, no part Windows would change (a
    trailing dot or space). Raises PackageError otherwise: a repository
    decides its file names, and none may write outside the store."""
    parts = path.split("/")
    if (not path or "\\" in path or ":" in path or any(ord(c) < 32 for c in path)
            or any(p in ("", ".", "..") or p != p.rstrip(". ") for p in parts)):
        raise PackageError(f"{path!r} is not a file name this app can store (from the repository)")
    return path


def _mb(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


def check_size(path: str, size: int) -> None:
    """Refuses a repository file over MAX_FILE_BYTES (nothing is installed:
    every file is read before any is written)."""
    if size > MAX_FILE_BYTES:
        raise PackageError(f"{path} is {_mb(size)}, larger than the {_mb(MAX_FILE_BYTES)} a package file may be: "
                           "nothing was installed")


def check_ref(ref: str) -> str:
    """A branch, tag or commit as typed: never one git would read as an option."""
    if ref.startswith("-"):
        raise PackageError(f"not a branch, tag or commit: {ref!r}")
    return ref


def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60] or "script"


def standard_stub(call: str, hook: str) -> str:
    """The usual one-line hook for a library with one entry function
    (`InnerSelf("input");` plus the standard `modifier`)."""
    ret = "{ text, stop }" if hook == "context" else "{ text }"
    return f'{call}("{hook}");\nconst modifier = (text) => {{\n  return {ret};\n}};\nmodifier(text);\n'


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #


@dataclass
class Manifest:
    id: str
    name: str
    # {type: git, url, ref, commit} | {type: local, path, ref, commit} | {type: snapshot, commit}
    source: dict[str, Any]
    # hook -> {"file": path in the repository} or {"stub": code}; hooks left out have no code
    hooks: dict[str, dict[str, str]]
    sha256: str
    installed: str = ""
    upstream: str = ""
    author: str = ""
    # For a package made from pasted code: where the code came from, and notes.
    based_on: str = ""
    notes: str = ""
    dir: Path = field(default=Path("."), compare=False, repr=False)
    # The manifest's version when a newer Tale Buffet wrote it (SPEC section
    # 4.5): shown as "made by a newer version", never run.
    newer: int | None = field(default=None, compare=False)

    @property
    def commit(self) -> str:
        return self.source["commit"]

    @property
    def kind(self) -> str:
        return self.source.get("type", "")

    def ref(self) -> PackageRef:
        src = {"type": self.kind}
        if self.kind == "git":
            src["url"] = self.source["url"]
        elif self.kind == "local":
            src["path"] = self.source["path"]
        return PackageRef(id=self.id, commit=self.commit, sha256=self.sha256, source=src)

    def to_dict(self) -> dict[str, Any]:
        d = {"version": self.newer or formats.CURRENT["package"], "id": self.id, "name": self.name,
             "source": dict(self.source), "hooks": self.hooks, "sha256": self.sha256, "installed": self.installed}
        if self.upstream:
            d["upstream"] = self.upstream
        if self.author:
            d["author"] = self.author
        if self.based_on:
            d["based_on"] = self.based_on
        if self.notes:
            d["notes"] = self.notes
        return d

    def summary(self) -> dict[str, Any]:
        """For the UI."""
        where = self.source.get("url") or self.source.get("path") or "not from a repository"
        return {**self.to_dict(), "where": where, "short": self.commit[:7], "kind": self.kind,
                "newer": self.newer_note()}

    def newer_note(self) -> str | None:
        """Why a newer package does not run, or None."""
        if not self.newer:
            return None
        return f"package {self.name} @ {self.commit[:7]} was {formats.newer_short('package', self.newer)}: it does not run here"

    @classmethod
    def from_dict(cls, d: dict[str, Any], directory: Path) -> Manifest:
        try:
            m = cls(id=d["id"], name=d.get("name") or d["id"], source=dict(d["source"]),
                    hooks={h: dict(v) for h, v in d["hooks"].items() if h in HOOKS}, sha256=d["sha256"],
                    installed=d.get("installed", ""), upstream=d.get("upstream", ""), author=d.get("author", ""),
                    based_on=d.get("based_on", ""), notes=d.get("notes", ""), dir=directory)
            m.source["commit"]  # noqa: B018 (required)
            m.newer = formats.check("package", d)
        except (KeyError, TypeError, AttributeError, ValueError) as e:  # FormatError too
            raise PackageError(f"{directory / MANIFEST}: not a package manifest ({e})") from None
        return m


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #


class Source(Protocol):
    kind: str  # "git" (a URL) or "local" (a path)
    location: str
    default_id: str
    default_name: str
    author: str

    def resolve(self, ref: str) -> str: ...
    def files(self, commit: str) -> list[str]: ...
    def read(self, commit: str, path: str) -> bytes: ...
    def log(self, ref: str, limit: int) -> list[dict[str, str]]: ...


GITHUB_RE = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/(?:tree|blob)/.*)?/?$", re.IGNORECASE)


class GitHubSource:
    """A public GitHub repository over HTTPS: the commit API resolves refs,
    files come from raw.githubusercontent.com at the exact commit."""

    kind = "git"

    def __init__(self, owner: str, repo: str, http: httpx.Client | None = None):
        self.owner, self.repo = owner, repo
        self.location = f"https://github.com/{owner}/{repo}"
        self.default_id = slug(f"{repo}-{owner}")
        self.default_name = repo
        self.author = owner
        self.http = http or httpx.Client(timeout=30, follow_redirects=True,
                                         headers={"User-Agent": "tale-buffet"})

    def _get(self, url: str, **kw: Any) -> httpx.Response:
        try:
            r = self.http.get(url, **kw)
        except httpx.HTTPError as e:
            raise PackageError(f"cannot reach GitHub: {e}") from e
        return self._check(r, url)

    @staticmethod
    def _check(r: httpx.Response, url: str) -> httpx.Response:
        if r.status_code == 404:
            raise PackageError(f"not found on GitHub: {url}")
        if r.status_code == 403 and "rate limit" in r.text.lower():
            raise PackageError("GitHub's limit for requests without an account is used up for now: try again in an hour")
        if r.status_code >= 400:
            raise PackageError(f"GitHub answered {r.status_code} for {url}")
        return r

    def _api(self, path: str) -> str:
        return f"https://api.github.com/repos/{self.owner}/{self.repo}{path}"

    def resolve(self, ref: str) -> str:
        ref = check_ref(ref) or "HEAD"
        sha = self._get(self._api(f"/commits/{quote(ref, safe='')}"),
                        headers={"Accept": "application/vnd.github.sha"}).text.strip()
        if not SHA_RE.match(sha):
            raise PackageError(f"GitHub gave no commit for {ref!r}")
        return sha

    def files(self, commit: str) -> list[str]:
        data = self._get(self._api(f"/git/trees/{commit}?recursive=1")).json()
        return sorted(t["path"] for t in data.get("tree", []) if t.get("type") == "blob")

    def read(self, commit: str, path: str) -> bytes:
        url = f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{commit}/{quote(path)}"
        try:
            with self.http.stream("GET", url) as r:
                if r.status_code >= 400:
                    r.read()
                    self._check(r, url)
                declared = r.headers.get("content-length", "")
                if declared.isdigit():
                    check_size(path, int(declared))
                data = bytearray()
                for chunk in r.iter_bytes():
                    data += chunk
                    check_size(path, len(data))  # counted too: the length may be missing or wrong
                return bytes(data)
        except httpx.HTTPError as e:
            raise PackageError(f"cannot reach GitHub: {e}") from e

    def log(self, ref: str, limit: int) -> list[dict[str, str]]:
        data = self._get(self._api("/commits"), params={"sha": check_ref(ref) or "HEAD", "per_page": limit}).json()
        return [{"commit": c["sha"], "date": c["commit"]["committer"]["date"],
                 "message": (c["commit"]["message"] or "").splitlines()[0] if c["commit"]["message"] else ""}
                for c in data]


class GitSource:
    """A git repository on this PC, read at a commit with `git` (the working
    tree is never read, so uncommitted changes are never picked up)."""

    kind = "local"

    def __init__(self, path: str | Path, *, location: str | None = None, kind: str = "local"):
        self.path = Path(path)
        self.kind = kind
        self.location = location or str(self.path.resolve())
        name = Path(self.location.rstrip("/\\")).name.removesuffix(".git") or "repo"
        self.default_id = slug(f"{name}-local") if kind == "local" else slug(name)
        self.default_name = name
        self.author = ""

    def _git(self, *args: str) -> bytes:
        try:
            r = subprocess.run(["git", "-C", str(self.path), *args], capture_output=True, timeout=120)
        except FileNotFoundError:
            raise PackageError("git is not installed (needed for packages from a local clone or a non-GitHub URL)") from None
        except subprocess.TimeoutExpired:
            raise PackageError(f"git took too long: git {' '.join(args)}") from None
        if r.returncode != 0:
            raise PackageError(f"git {args[0]}: {r.stderr.decode('utf-8', 'replace').strip() or 'failed'}")
        return r.stdout

    def resolve(self, ref: str) -> str:
        sha = self._git("rev-parse", "--verify", "--quiet", f"{check_ref(ref) or 'HEAD'}^{{commit}}").decode().strip()
        if not SHA_RE.match(sha):
            raise PackageError(f"no commit {ref!r} in {self.location}")
        return sha

    def files(self, commit: str) -> list[str]:
        return sorted(self._git("ls-tree", "-r", "--name-only", "-z", commit).decode("utf-8").split("\0")[:-1])

    def read(self, commit: str, path: str) -> bytes:
        # The size first, so a large file is never read into memory.
        size = self._git("cat-file", "-s", f"{commit}:{path}").decode().strip()
        check_size(path, int(size) if size.isdigit() else 0)
        return self._git("show", f"{commit}:{path}")

    def log(self, ref: str, limit: int) -> list[dict[str, str]]:
        out = self._git("log", f"-n{limit}", "--format=%H%x00%cI%x00%s", check_ref(ref) or "HEAD", "--").decode("utf-8", "replace")
        return [dict(zip(("commit", "date", "message"), line.split("\0"))) for line in out.splitlines() if line]


def _clean_location(location: str) -> str:
    return location.strip().strip('"')


def _is_bare_clone(d: Path) -> bool:
    """A folder `git clone --bare` made: HEAD, objects/ and refs/."""
    return (d / "HEAD").is_file() and (d / "objects").is_dir() and (d / "refs").is_dir()


def store_folder_problem(root: str | Path) -> str | None:
    """`--packages DIR`: the folder may be missing or empty, or hold packages
    (`<id>/<commit>/package.json`) or a `.cache` of bare clones. Any other
    folder belongs to someone else: the reason it is refused, else None."""
    root = Path(root)
    if not root.exists():
        return None
    if not root.is_dir():
        return f"The packages folder {root} is a file, not a folder."
    try:
        if not any(root.iterdir()):
            return None
        if any(root.glob(f"*/*/{MANIFEST}")):
            return None
        cache = root / CACHE
        if cache.is_dir() and any(_is_bare_clone(d) for d in cache.iterdir() if d.is_dir()):
            return None
    except OSError as e:
        return f"Cannot read the packages folder {root}: {e}"
    return (f"The packages folder {root} already holds other files and no script packages. "
            "Choose a new or empty folder, or one that holds the app's packages, with --packages.")


def cache_name(location: str) -> str:
    """The folder in `scripts/.cache` that holds the bare clone of a git URL
    (named this way since 5efd7a5; before, by the slug alone)."""
    location = _clean_location(location)
    # One clone per URL: the slug alone is cut at 60 characters, so two long
    # URLs could share a clone (and one repository's code pass for the other's).
    return f"{slug(location)[:40]}-{hashlib.sha256(location.encode()).hexdigest()[:12]}"


def source_for(location: str, *, cache: Path, http: httpx.Client | None = None) -> Source:
    """The source for what the user typed: a GitHub URL, a path to a local
    clone, or another git URL."""
    location = _clean_location(location)
    if not location:
        raise PackageError("give a repository URL or the path of a local clone")
    m = GITHUB_RE.match(location)
    if m:
        return GitHubSource(m.group(1), m.group(2), http)
    p = Path(location).expanduser()
    if p.is_dir():
        src = GitSource(p)
        try:
            src._git("rev-parse", "--git-dir")
        except PackageError:
            raise PackageError(f"{location} is not a git repository") from None
        return src
    if re.match(r"^(https?|ssh|git)://|^[\w.-]+@[\w.-]+:", location):
        bare = cache / cache_name(location)
        if not bare.exists():
            bare.parent.mkdir(parents=True, exist_ok=True)
            # Blob-less: file contents are fetched only for the files read
            # (the hooks, LICENSE, README), never a repository's images.
            GitSource(cache)._git("clone", "--bare", "--quiet", "--filter=blob:none", "--", location, str(bare))
        else:
            GitSource(bare)._git("fetch", "--quiet", "--prune", "origin", "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*")
        return GitSource(bare, location=location, kind="git")
    raise PackageError(f"not a repository URL or a folder on this PC: {location}")


def guess_hooks(files: Iterable[str]) -> dict[str, dict[str, str]]:
    """Which file is which hook: .js files named library / input / context /
    output (any case), all from the folder with the most of them."""
    by_dir: dict[str, dict[str, str]] = {}
    for f in files:
        p = PurePosixPath(f)
        stem = p.stem.lower()
        if p.suffix.lower() == ".js" and stem in HOOKS:
            by_dir.setdefault(str(p.parent), {}).setdefault(stem, f)
    if not by_dir:
        return {}
    best = max(by_dir, key=lambda d: (len(by_dir[d]), -d.count("/"), -len(d)))
    return {h: {"file": by_dir[best][h]} for h in HOOKS if h in by_dir[best]}


# --------------------------------------------------------------------------- #
# The store
# --------------------------------------------------------------------------- #


class PackageStore:
    def __init__(self, root: str | Path = "scripts", *, http: httpx.Client | None = None,
                 builtin: str | Path | None = None):
        self.root = Path(root)
        self.http = http
        # The app folder's built-in packages (read-only to the app), or None.
        self.builtin = Path(builtin) if builtin is not None else None
        self.errors: dict[str, str] = {}
        # Cache clones a look-up or an install (in its thread) is using now:
        # never cleared while in use (`remove_unused_cache`).
        self._lock = threading.Lock()
        self._in_use: dict[str, int] = {}

    # -- reading ----------------------------------------------------------- #

    def list(self) -> list[Manifest]:
        # Built locally and assigned once: an install or a removal in another
        # thread may list at the same time, and the two must not mix errors.
        errors: dict[str, str] = {}
        out: list[Manifest] = []
        if not self.root.is_dir():
            self.errors = errors
            return out
        for mf in sorted(self.root.glob(f"*/*/{MANIFEST}")):
            if mf.parent.parent.name == CACHE:
                continue
            try:
                out.append(Manifest.from_dict(json.loads(mf.read_text(encoding="utf-8")), mf.parent))
            except (OSError, ValueError, RecursionError, PackageError) as e:
                errors[str(mf.parent.relative_to(self.root))] = str(e)
        self.errors = errors
        return out

    def _dir(self, package_id: str, commit: str) -> Path:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", package_id) or not re.fullmatch(r"[0-9a-f]{7,64}", commit):
            raise PackageError(f"invalid package reference {package_id!r} @ {commit!r}")
        return self.root / package_id / commit

    def get(self, package_id: str, commit: str) -> Manifest | None:
        d = self._dir(package_id, commit)
        try:
            return Manifest.from_dict(json.loads((d / MANIFEST).read_text(encoding="utf-8")), d)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as e:
            raise PackageError(f"{d / MANIFEST}: {e}") from None

    def code(self, m: Manifest) -> dict[str, str]:
        """The package's hook code, checked against its hash."""
        if m.newer:
            raise PackageError(m.newer_note() or "")
        code = {h: "" for h in HOOKS}
        for hook, spec in m.hooks.items():
            if "stub" in spec:
                code[hook] = spec["stub"]
            else:
                try:
                    with open(m.dir / "files" / safe_repo_path(spec["file"]), encoding="utf-8", newline="") as f:
                        code[hook] = f.read()
                except OSError as e:
                    raise PackageError(f"package {m.name} @ {m.commit[:7]}: cannot read {spec.get('file')}: {e}") from None
        if code_hash(code) != m.sha256:
            raise PackageError(f"package {m.name} @ {m.commit[:7]}: its files were changed (hash does not match)")
        return code

    def find_hash(self, sha256: str) -> Manifest | None:
        """An installed package with exactly this code (a repository one first)."""
        found = [m for m in self.list() if m.sha256 == sha256]
        found.sort(key=lambda m: (m.kind == "snapshot", m.installed))
        return found[0] if found else None

    # -- writing ----------------------------------------------------------- #

    def _write(self, m: Manifest, files: dict[str, str]) -> Manifest:
        d = self._dir(m.id, m.commit)
        existing = self.get(m.id, m.commit)
        if existing is not None:
            if existing.sha256 == m.sha256:
                return existing
            raise PackageError(f"{m.name} @ {m.commit[:7]} is already installed with other hook files: "
                               "remove it first (Remove unused), or install another commit")
        for path in files:
            safe_repo_path(path)  # all checked before anything is written
        for path, text in files.items():
            atomic_write_text(d / "files" / path, text, newline="\n")
        m.dir = d
        atomic_write_json(d / MANIFEST, m.to_dict())  # last: a package without one is not installed
        return m

    def add_snapshot(self, name: str, code: dict[str, str], *, based_on: str = "", notes: str = "") -> Manifest:
        """Keep code with no repository as a read-only package of its own.
        The same name with other code adds a commit beside the old one;
        identical code reuses its commit."""
        sha = code_hash(code)
        hooks = {h: {"file": f"{h}.js"} for h in HOOKS if code.get(h, "").strip()}
        m = Manifest(id=f"{slug(name)}-snapshot", name=name or "Script",
                     source={"type": "snapshot", "commit": sha[:12]}, hooks=hooks, sha256=sha,
                     installed=utc_now_iso(), based_on=based_on.strip(), notes=notes.strip())
        return self._write(m, {f"{h}.js": code[h] for h in hooks})

    def from_code(self, name: str, code: dict[str, str], *, based_on: str = "", notes: str = "") -> Manifest:
        """New package from code (section 18): a name and the four hooks
        pasted into Library / Input / Context / Output make a snapshot package."""
        name = (name or "").strip()
        if not name:
            raise PackageError("give the package a name")
        code = {h: str(code.get(h) or "") for h in HOOKS}
        for hook, text in code.items():
            size = len(text.encode("utf-8"))
            if size > MAX_FILE_BYTES:
                raise PackageError(f"the {hook.title()} code is {_mb(size)}, larger than the "
                                   f"{_mb(MAX_FILE_BYTES)} a package file may be: nothing was saved")
        if not any(t.strip() for t in code.values()):
            raise PackageError("paste the code of at least one hook (Library, Input, Context or Output)")
        if len(based_on) > 2000 or len(notes) > 20000:
            raise PackageError("Based on or Notes is too long")
        return self.add_snapshot(name, code, based_on=based_on, notes=notes)

    # -- built-in packages (in the app folder) ------------------------------ #

    def builtins(self) -> list[dict[str, Any]]:
        """The app's built-in packages: each one's manifest summary, its
        NOTICE.md, whether this commit is in the store, and `damaged` (why it
        cannot be installed: its files do not match its hash) or ""."""
        out: list[dict[str, Any]] = []
        if self.builtin is None or not self.builtin.is_dir():
            return out
        for mf in sorted(self.builtin.glob(f"*/*/{MANIFEST}")):
            where = mf.parent.relative_to(self.builtin).as_posix()
            try:
                m = Manifest.from_dict(json.loads(mf.read_text(encoding="utf-8")), mf.parent)
            except (OSError, ValueError, RecursionError, PackageError) as e:
                out.append({"id": mf.parent.parent.name, "name": where, "short": mf.parent.name[:7],
                            "damaged": str(e), "notice": "", "installed_here": False, "source": {}})
                continue
            damaged = ""
            if (m.id, m.commit) != (mf.parent.parent.name, mf.parent.name):
                damaged = f"{where}: the manifest names {m.id} @ {m.commit[:7]}"
            else:
                try:
                    self.code(m)
                except PackageError as e:
                    damaged = str(e)
            try:
                notice = (mf.parent / "files" / "NOTICE.md").read_text(encoding="utf-8")
            except OSError:
                notice = ""
            try:
                installed = self.get(m.id, m.commit) is not None
            except PackageError:
                installed = False
            out.append({**m.summary(), "damaged": damaged, "notice": notice, "installed_here": installed})
        return out

    def find_builtin(self, package_id: str, commit: str) -> Manifest | None:
        """The built-in package at this commit, if it is shipped and intact."""
        if self.builtin is None:
            return None
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", package_id) or not re.fullmatch(r"[0-9a-f]{7,64}", commit):
            return None
        d = self.builtin / package_id / commit
        try:
            m = Manifest.from_dict(json.loads((d / MANIFEST).read_text(encoding="utf-8")), d)
        except (OSError, ValueError, RecursionError, PackageError):
            return None
        if (m.id, m.commit) != (package_id, commit):
            return None
        try:
            self.code(m)
        except PackageError:
            return None
        return m

    def builtin_for(self, location: str, commit: str) -> Manifest | None:
        """The built-in package of this repository URL at this exact commit."""
        if self.builtin is None or not SHA_RE.match(commit or ""):
            return None
        location = _clean_location(location)
        gh = GITHUB_RE.match(location)
        want = (f"https://github.com/{gh.group(1)}/{gh.group(2)}" if gh else location).lower().rstrip("/")
        for b in self.builtins():
            if (not b["damaged"] and b.get("kind") == "git" and b["source"].get("commit") == commit
                    and b["source"].get("url", "").lower().rstrip("/") == want):
                return self.find_builtin(b["id"], commit)
        return None

    def install_builtin(self, package_id: str, commit: str) -> Manifest:
        """Copy a built-in package commit into the store (no network, no git).
        Its source stays the GitHub repository it was downloaded from."""
        b = self.find_builtin(package_id, commit)
        if b is None:
            raise PackageError(f"{package_id} @ {commit[:7]} is not a built-in package, or its files were changed")
        files: dict[str, str] = {}
        base = b.dir / "files"
        for f in sorted(base.rglob("*")):
            if f.is_file():
                rel = safe_repo_path(f.relative_to(base).as_posix())
                check_size(rel, f.stat().st_size)
                with open(f, encoding="utf-8", newline="") as fh:
                    files[rel] = fh.read()
        m = Manifest.from_dict(b.to_dict(), b.dir)
        m.installed = utc_now_iso()
        return self._write(m, files)

    def source(self, location: str) -> Source:
        return source_for(location, cache=self.root / CACHE, http=self.http)

    @contextmanager
    def _using(self, location: str) -> Iterator[Source]:
        """`source(location)`, with its cache clone (if any) marked in use."""
        name = cache_name(location)
        with self._lock:
            self._in_use[name] = self._in_use.get(name, 0) + 1
        try:
            yield self.source(location)
        finally:
            with self._lock:
                self._in_use[name] -= 1
                if not self._in_use[name]:
                    del self._in_use[name]

    def remove_unused_cache(self) -> list[str]:
        """Delete the folders in `scripts/.cache` that no installed package's
        URL maps to (`cache_name`): clones of removed packages, and the old
        slug-named clones from before 5efd7a5. Returns the folder names.
        Only bare clones are deleted: `--packages` may name a folder whose
        `.cache` is not the app's (the home folder on Linux and macOS)."""
        cache = self.root / CACHE
        if not cache.is_dir():
            return []
        keep = {cache_name(m.source["url"]) for m in self.list() if m.kind == "git" and m.source.get("url")}
        removed: list[str] = []
        with self._lock:
            for d in sorted(cache.iterdir()):
                if d.is_dir() and d.name not in keep and d.name not in self._in_use and _is_bare_clone(d):
                    try:
                        shutil.rmtree(d)
                    except OSError:
                        continue  # in use by git right now, or a file is locked: next time
                    removed.append(d.name)
        return removed

    def preview(self, location: str, ref: str = "") -> dict[str, Any]:
        """What installing would do: the commit `ref` is at, the script files,
        and which file each hook would get."""
        b = self.builtin_for(location, ref)
        if b is not None:  # a commit shipped with the app: no network
            files = sorted(f.relative_to(b.dir / "files").as_posix() for f in (b.dir / "files").rglob("*") if f.is_file())
            return {"location": b.source["url"], "kind": "git", "ref": b.source.get("ref", ""), "commit": b.commit,
                    "short": b.commit[:7], "id": b.id, "name": b.name,
                    "files": [f for f in files if f.lower().endswith(".js")], "hooks": b.hooks,
                    "installed": [m.summary() for m in self.list() if m.id == b.id], "builtin": True}
        with self._using(location) as src:
            commit = src.resolve(ref)
            files = src.files(commit)
        installed = [m.summary() for m in self.list() if m.id == src.default_id]
        return {"location": src.location, "kind": src.kind, "ref": ref, "commit": commit, "short": commit[:7],
                "id": src.default_id, "name": src.default_name,
                "files": [f for f in files if f.lower().endswith(".js")], "hooks": guess_hooks(files),
                "installed": installed}

    def install(self, location: str, ref: str = "", hooks: dict[str, dict[str, str]] | None = None,
                *, name: str = "", commit: str = "", package_id: str = "") -> Manifest:
        """Install `location` at `commit` (or where `ref` is now) with the given
        hook mapping (default: `guess_hooks`)."""
        b = self.builtin_for(location, commit or ref)
        if b is not None and (hooks is None or hooks == b.hooks) and package_id in ("", b.id):
            return self.install_builtin(b.id, b.commit)  # the same commit is shipped: no network
        with self._using(location) as src:
            return self._install(src, ref, hooks, name=name, commit=commit, package_id=package_id)

    def _install(self, src: Source, ref: str, hooks: dict[str, dict[str, str]] | None, *, name: str,
                 commit: str, package_id: str) -> Manifest:
        commit = commit or src.resolve(ref)
        if not SHA_RE.match(commit):
            commit = src.resolve(commit)
        all_files = src.files(commit)
        if hooks is None:
            hooks = guess_hooks(all_files)
        hooks = {h: dict(v) for h, v in (hooks or {}).items() if h in HOOKS and v}
        if not hooks:
            raise PackageError("no hook files found: say which file is the Library and which file or stub each hook gets")
        code = {h: "" for h in HOOKS}
        files: dict[str, str] = {}
        for hook, spec in hooks.items():
            if "stub" in spec:
                code[hook] = spec["stub"]
                continue
            path = spec.get("file", "")
            if path not in all_files:
                raise PackageError(f"{path or '(no file)'} is not in {src.location} at {commit[:7]}")
            safe_repo_path(path)
            try:
                text = src.read(commit, path).decode("utf-8")
            except UnicodeDecodeError:
                raise PackageError(f"{path} is not UTF-8 text") from None
            code[hook] = files[path] = text
        for path in all_files:
            if "/" not in path and EXTRA_FILES.match(path):
                files.setdefault(path, src.read(commit, path).decode("utf-8", "replace"))
        source = {"type": src.kind, ("path" if src.kind == "local" else "url"): src.location,
                  "ref": ref, "commit": commit}
        m = Manifest(id=package_id or src.default_id, name=name.strip() or src.default_name, source=source,
                     hooks=hooks, sha256=code_hash(code), installed=utc_now_iso(),
                     upstream=RECIPES.get(src.location.lower(), {}).get("upstream", ""), author=src.author)
        return self._write(m, files)

    def updates(self, m: Manifest, limit: int = 30) -> list[dict[str, str]]:
        """Commits on the package's ref that are newer than its commit, newest first."""
        if m.kind == "snapshot":
            return []
        with self._using(m.source.get("url") or m.source.get("path") or "") as src:
            log = src.log(m.source.get("ref", ""), limit)
        newer: list[dict[str, str]] = []
        for c in log:
            if c["commit"] == m.commit:
                return newer
            newer.append(c)
        return newer  # the current commit is not on that ref (any more): every recent one is offered

    def update(self, m: Manifest, commit: str) -> Manifest:
        """Install another commit of the same package with the same hook files."""
        location = m.source.get("url") or m.source.get("path") or ""
        return self.install(location, m.source.get("ref", ""), m.hooks, name=m.name, commit=commit, package_id=m.id)

    def remove(self, package_id: str, commit: str) -> None:
        d = self._dir(package_id, commit)
        if d.exists():
            shutil.rmtree(d)
        parent = d.parent
        try:
            if parent.exists() and not any(parent.iterdir()):
                parent.rmdir()
        except OSError:
            pass  # an install (in its thread) has just put another commit there: leave it

    # -- tales -------------------------------------------------------- #

    def externalize(self, scripts: Iterable[Script]) -> bool:
        """Scripts that carry their own code get a package reference instead:
        an installed package with exactly that code, or else a snapshot
        package made from it. The code stays loaded. Returns True if any changed."""
        changed = False
        for s in scripts:
            if s.package is not None or s.is_empty():
                continue
            code = s.code()
            m = self.find_hash(code_hash(code)) or self.add_snapshot(s.name, code)
            s.package = m.ref()
            s.missing = None
            changed = True
        return changed

    def load(self, script: Script) -> None:
        """Load a referenced script's code (or say in `script.missing` why not)."""
        ref = script.package
        if ref is None:
            return
        try:
            m = self.get(ref.id, ref.commit)
            if m is None:
                raise PackageError(f"package {ref.id} @ {ref.commit[:7]} is not installed"
                                   + (f" (from {where})" if (where := ref.source.get("url") or ref.source.get("path")) else ""))
            if m.sha256 != ref.sha256:
                raise PackageError(f"package {m.name} @ {ref.commit[:7]} has other code than this tale expects")
            script.set_code(self.code(m))
            script.missing = None
        except PackageError as e:
            script.set_code({})
            script.missing = str(e)

    def attach(self, scripts: Iterable[Script]) -> bool:
        """After loading a tale: move its own code into packages, and
        load the code of every referenced package. Returns True if any script
        got a new reference (the tale should be saved)."""
        scripts = list(scripts)
        changed = self.externalize(scripts)
        for s in scripts:
            if s.package is not None and (s.is_empty() or s.missing):
                self.load(s)
        return changed


# Known repositories: extra information shown with them. Hook files are found
# by name (`guess_hooks`) in all of these.
RECIPES: dict[str, dict[str, str]] = {
    "https://github.com/scarglamour/inner-self": {"upstream": "https://github.com/LewdLeah/Inner-Self"},
}
