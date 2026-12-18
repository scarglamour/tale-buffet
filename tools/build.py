"""Build the packaged Windows zip (docs/plans/2026-12-18-packaged-build.md).

    .venv\\Scripts\\pip install -e .[build]
    .venv\\Scripts\\python tools\\build.py [--skip-zip] [--notes FILE]

1. PyInstaller with packaging/tale-buffet.spec into build/ and dist/ (both git-ignored);
2. LICENSE.txt, THIRD_PARTY_NOTICES.txt (tools/make_notices.py) and
   READ ME FIRST.txt beside Tale Buffet.exe; the notices must cover every
   distribution PyInstaller bundled;
3. `Tale Buffet.exe --self-test`; stops on failure;
4. dist/Tale-Buffet-<version>-windows-x64.zip (one top folder,
   "Tale Buffet <version>/") and dist/SHA256SUMS.txt.

--skip-zip: the folder only, for quick checks. --notes FILE: also write the
release notes (packaging/release-notes-template.md) for the GitHub release,
with the zip's hash and, in GitHub Actions, the tag and the run's address.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from make_notices import NoticesError, canonicalize_name, notices, runtime_closure  # noqa: E402

from tale_buffet import __version__  # noqa: E402

SPEC = ROOT / "packaging" / "tale-buffet.spec"
BUILD = ROOT / "build"
DIST = ROOT / "dist"
APP = DIST / "Tale Buffet"
EXE = APP / "Tale Buffet.exe"
# Bundled by PyInstaller but not part of the app's runtime closure.
NOT_SHIPPED_DISTRIBUTIONS = {"tale-buffet", "pyinstaller", "pyinstaller-hooks-contrib"}


class BuildError(Exception):
    pass


def zip_name(version: str = __version__) -> str:
    return f"Tale-Buffet-{version}-windows-x64.zip"


def run_pyinstaller() -> None:
    cmd = [sys.executable, "-m", "PyInstaller", str(SPEC), "--noconfirm", "--clean",
           "--distpath", str(DIST), "--workpath", str(BUILD)]
    print("$", " ".join(cmd))
    if subprocess.run(cmd, cwd=ROOT).returncode != 0:
        raise BuildError("PyInstaller failed (see above)")


def check_bundled(closure_names: set[str]) -> None:
    """Every distribution PyInstaller put in the build has its notice."""
    found = list(BUILD.rglob("bundled_distributions.json"))
    if not found:
        raise BuildError("build/…/bundled_distributions.json is missing (written by the spec)")
    bundled = {canonicalize_name(n) for n in json.loads(found[0].read_text(encoding="utf-8"))}
    missing = sorted(bundled - closure_names - NOT_SHIPPED_DISTRIBUTIONS)
    if missing:
        raise BuildError("Bundled but not in THIRD_PARTY_NOTICES.txt (not a runtime dependency of tale-buffet): "
                         + ", ".join(missing) + ". Add it to pyproject.toml's dependencies or exclude it in the spec.")


def write_top_files() -> None:
    shutil.copyfile(ROOT / "LICENSE", APP / "LICENSE.txt")
    dists = runtime_closure()
    check_bundled({canonicalize_name(d.metadata["Name"]) for d in dists})
    (APP / "THIRD_PARTY_NOTICES.txt").write_text(notices(dists, version=__version__), encoding="utf-8",
                                                 newline="\r\n")
    readme = (ROOT / "packaging" / "READ ME FIRST.txt").read_text(encoding="utf-8")
    (APP / "READ ME FIRST.txt").write_text(readme.replace("{version}", __version__), encoding="utf-8",
                                           newline="\r\n")


def self_test() -> None:
    # stdin from nowhere: a failing frozen app would otherwise wait for Enter.
    r = subprocess.run([str(EXE), "--self-test"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       timeout=120)
    print((r.stdout + r.stderr).strip())
    if r.returncode != 0:
        raise BuildError(f"{EXE.name} --self-test failed (exit {r.returncode})")


def make_zip() -> Path:
    out = DIST / zip_name()
    top = f"Tale Buffet {__version__}"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in sorted(APP.rglob("*")):
            if f.is_file():
                z.write(f, f"{top}/{f.relative_to(APP).as_posix()}")
    return out


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_notes(out: Path, digest: str) -> None:
    tag = os.environ.get("GITHUB_REF_NAME") or f"v{__version__}"
    server, repo, run = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"))
    run_url = f"{server}/{repo}/actions/runs/{run}" if server and repo and run else "(built locally)"
    text = (ROOT / "packaging" / "release-notes-template.md").read_text(encoding="utf-8")
    for key, value in {"version": __version__, "zip": zip_name(), "tag": tag, "run_url": run_url,
                       "sha256": digest}.items():
        text = text.replace("{" + key + "}", value)
    out.write_text(text, encoding="utf-8")
    print(f"Release notes: {out}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--skip-zip", action="store_true", help="build the folder only")
    ap.add_argument("--notes", metavar="FILE", help="also write the release notes for the GitHub release")
    args = ap.parse_args()
    if sys.platform != "win32":
        print("tools/build.py builds the Windows package and runs on Windows only.", file=sys.stderr)
        return 1
    try:
        print(f"Building Tale Buffet {__version__}")
        run_pyinstaller()
        write_top_files()
        self_test()
        if args.skip_zip:
            print(f"Built {APP} (no zip)")
            return 0
        z = make_zip()
        digest = sha256(z)
        (DIST / "SHA256SUMS.txt").write_text(f"{digest}  {z.name}\n", encoding="utf-8", newline="\n")
        if args.notes:
            write_notes(Path(args.notes), digest)
    except (BuildError, NoticesError, subprocess.TimeoutExpired) as e:
        print(f"build: {e}", file=sys.stderr)
        return 1
    print(f"\n{z}\n  {z.stat().st_size / 1024 / 1024:.1f} MB\n  SHA-256 {digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
