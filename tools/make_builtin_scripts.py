"""Make the built-in script packages in `builtin_scripts/` (section 18,
docs/plans/2026-12-04-script-packages-builtin-paste.md).

A built-in package is a pre-downloaded GitHub package: the same layout as the
data folder's store (`<id>/<commit>/package.json` and `files/`), plus
`files/NOTICE.md` with the author, the original repository and the author's
permission statement, quoted word for word from the table below.

    python tools/make_builtin_scripts.py --add https://github.com/FaraC-scripts/Toolbox --ref main
    python tools/make_builtin_scripts.py --add https://github.com/scarglamour/Inner-Self --ref tale-buffet-fixes \\
        --clone ../inner-self
    python tools/make_builtin_scripts.py --refresh

`--add` installs with the app's own installer into a temporary store and
copies the result. `--clone` reads the files from a local clone of that
repository instead of GitHub (no network; the commit must be pushed, since
tales name the GitHub source). `--refresh` re-resolves each built-in's ref on
GitHub and adds the new commit beside the old one; older commits are removed
by hand.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402

from tale_buffet.packages import (  # noqa: E402
    GITHUB_RE,
    MANIFEST,
    GitHubSource,
    GitSource,
    PackageError,
    PackageStore,
)

OUT = ROOT / "builtin_scripts"

# Per repository (lowercase GitHub URL): the package's name, its author, the
# original repository, the fork (if this is one), and the permission statement
# word for word, with where it is quoted from.
NOTICES: dict[str, dict[str, str]] = {
    "https://github.com/scarglamour/inner-self": {
        "name": "Inner Self",
        "author": "LewdLeah",
        "original": "https://github.com/LewdLeah/Inner-Self",
        "fork": "https://github.com/scarglamour/Inner-Self (branch `tale-buffet-fixes`: the original with its "
                "PR #10 and two fixes for Tale Buffet)",
        "quoted_from": "README.md, “Permission”",
        "statement": "Inner Self is both free and open-source for anyone to use in their own scenarios or scripts, "
                     "even published ones. You have my full permission to use, copy, or modify Inner Self. "
                     "Please enjoy! ❤️",
    },
    "https://github.com/farac-scripts/toolbox": {
        "name": "Toolbox",
        "author": "FaraC",
        "original": "https://github.com/FaraC-scripts/Toolbox",
        "quoted_from": "README.md, “Use and Acknowledgments”",
        "statement": "You may use, modify and redistribute my work freely. Have fun.\n\n"
                     "__However__, I ask that if you __use Toolbox in a published scenario__, you include a link "
                     "back to this page:\n\nhttps://github.com/FaraC-scripts/Toolbox",
    },
}


def github_url(url: str) -> tuple[str, str, str]:
    m = GITHUB_RE.match(url.strip())
    if not m:
        raise SystemExit(f"not a GitHub repository URL: {url}")
    return f"https://github.com/{m.group(1)}/{m.group(2)}", m.group(1), m.group(2)


def notice_text(url: str, ref: str, commit: str) -> str:
    info = NOTICES.get(url.lower())
    if info is None:
        raise SystemExit(f"no notice for {url}: add its author and permission statement to NOTICES first")
    lines = [f"# {info['name']}", "",
             "Shipped with Tale Buffet as a built-in script package, unchanged from its repository.", "",
             f"- **Author:** {info['author']}",
             f"- **Original repository:** {info['original']}"]
    if info.get("fork"):
        lines.append(f"- **This copy is from the fork:** {info['fork']}")
    lines += [f"- **Repository and commit:** {url} at `{commit}`" + (f" (`{ref}`)" if ref else ""), "",
              "## The author's permission", "", f"Quoted word for word from the repository's {info['quoted_from']}:", ""]
    lines += [f"> {line}" if line else ">" for line in info["statement"].split("\n")]
    lines += ["", "The repository's own LICENSE and README, when it has them, are beside this file.", ""]
    return "\n".join(lines)


class _CloneAsGitHub:
    """A local clone of a GitHub repository, read like GitHub: the files come
    from the clone (at a commit, never the working tree), and the package
    names the GitHub source."""

    kind = "git"

    def __init__(self, clone: Path, owner: str, repo: str):
        self._git = GitSource(clone)
        gh = GitHubSource(owner, repo, http=httpx.Client())  # never used for requests
        self.location, self.default_id, self.default_name, self.author = (
            gh.location, gh.default_id, gh.default_name, gh.author)

    def resolve(self, ref: str) -> str:
        return self._git.resolve(ref)

    def files(self, commit: str) -> list[str]:
        return self._git.files(commit)

    def read(self, commit: str, path: str) -> bytes:
        return self._git.read(commit, path)

    def log(self, ref: str, limit: int) -> list[dict[str, str]]:
        return self._git.log(ref, limit)


def add(url: str, ref: str, *, out: Path = OUT, http: httpx.Client | None = None, clone: Path | None = None) -> Path:
    """Install `url` at `ref` into a temporary store and copy it into `out`.
    Returns the built-in's folder (left as it is when it is already there)."""
    url, owner, repo = github_url(url)
    info = NOTICES.get(url.lower())
    if info is None:
        raise SystemExit(f"no notice for {url}: add its author and permission statement to NOTICES first")
    with tempfile.TemporaryDirectory() as tmp:
        store = PackageStore(Path(tmp) / "scripts", http=http)
        try:
            if clone is not None:
                m = store._install(_CloneAsGitHub(clone, owner, repo), ref, None, name=info["name"], commit="",
                                   package_id="")
            else:
                m = store.install(url, ref, name=info["name"])
        except PackageError as e:
            raise SystemExit(f"{url} @ {ref}: {e}") from None
        dest = out / m.id / m.commit
        if (dest / MANIFEST).exists():
            print(f"{m.name} @ {m.commit[:7]} is already built in: {dest}")
            return dest
        (m.dir / "files" / "NOTICE.md").write_text(notice_text(url, ref, m.commit), encoding="utf-8", newline="\n")
        manifest = json.loads((m.dir / MANIFEST).read_text(encoding="utf-8"))
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(m.dir, dest)
        print(f"Added {m.name} @ {m.commit[:7]} ({ref or 'default branch'}) to {dest}")
        print("  hooks: " + ", ".join(f"{h} = {v.get('file', 'stub')}" for h, v in manifest["hooks"].items()))
        return dest


def refresh(*, out: Path = OUT, http: httpx.Client | None = None) -> list[Path]:
    """Re-resolve each built-in's ref on GitHub and add the new commits."""
    seen: dict[tuple[str, str], None] = {}
    for mf in sorted(out.glob(f"*/*/{MANIFEST}")):
        src: dict[str, Any] = json.loads(mf.read_text(encoding="utf-8"))["source"]
        seen.setdefault((src["url"], src.get("ref", "")), None)
    return [add(url, ref, out=out, http=http) for url, ref in seen]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--add", metavar="URL", help="a GitHub repository to add")
    ap.add_argument("--ref", default="", help="branch, tag or commit (default: the default branch)")
    ap.add_argument("--clone", metavar="DIR", help="read the files from this local clone of the repository")
    ap.add_argument("--refresh", action="store_true", help="add the newest commit of each built-in's ref")
    ap.add_argument("--out", default=str(OUT), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    out = Path(args.out)
    if args.add:
        add(args.add, args.ref, out=out, clone=Path(args.clone) if args.clone else None)
    elif args.refresh:
        refresh(out=out)
    else:
        ap.error("give --add URL or --refresh")


if __name__ == "__main__":
    main()
