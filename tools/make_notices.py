"""Write THIRD_PARTY_NOTICES.txt for the packaged build (docs/plans/2026-12-18-packaged-build.md).

    .venv\\Scripts\\python tools\\make_notices.py [OUT]      (default: dist/THIRD_PARTY_NOTICES.txt)

Built from what is installed in the build environment, not from a hand list:
every distribution in the runtime dependency closure of `tale-buffet`
(extras such as `dev` and `build` left out) with its version, license and the
full text of every license file in its `.dist-info`. A distribution without
a license file stops the build, so a missing notice is never silent. Also:
the bundled Python runtime's LICENSE.txt, IBM Plex's OFL, PyInstaller's
bootloader, and the built-in script packages' own LICENSE / NOTICE files.
`tools/build.py` calls `write_notices`.
"""

from __future__ import annotations

import re
import sys
from importlib.metadata import Distribution, PackageNotFoundError, distribution
from pathlib import Path
from typing import Any, Callable, Iterable

try:
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
except ImportError:  # pip always carries a copy
    from pip._vendor.packaging.requirements import Requirement  # type: ignore[no-redef]
    from pip._vendor.packaging.utils import canonicalize_name  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
APP = "tale-buffet"
LICENSE_NAMES = re.compile(r"^(LICEN[CS]E|COPYING|NOTICE|AUTHORS)", re.I)
# A line for licenses that ask the source to be named (MPL-2.0).
SOURCE_LINES = {"certifi": "Source: https://github.com/certifi/python-certifi (MPL-2.0: the unmodified source is there)."}
PYINSTALLER = ("The executable includes PyInstaller's bootloader, licensed under the GPL with PyInstaller's "
               "exception that allows distributing built programs under any license: "
               "https://github.com/pyinstaller/pyinstaller/blob/develop/COPYING.txt")
RULE = "=" * 78


class NoticesError(Exception):
    """A notice cannot be written (a distribution without a license file, a missing file)."""


def runtime_closure(root: str = APP, *, find: Callable[[str], Distribution] = distribution) -> list[Distribution]:
    """`root`'s runtime dependencies, recursively, for this platform; requirements
    behind an extra are followed only when a dependant asked for that extra
    (so tale-buffet's own `dev` and `build` are left out). `root` itself is
    not in the list."""
    seen: dict[str, Distribution] = {}
    queue: list[tuple[str, frozenset[str]]] = [(root, frozenset())]
    done: set[tuple[str, frozenset[str]]] = set()
    root_key = canonicalize_name(root)
    while queue:
        name, extras = queue.pop()
        key = canonicalize_name(name)
        if (key, extras) in done:
            continue
        done.add((key, extras))
        try:
            dist = find(name)
        except PackageNotFoundError:
            raise NoticesError(f"{name} is required but not installed in this environment") from None
        if key != root_key:
            seen.setdefault(key, dist)
        for line in dist.requires or []:
            req = Requirement(line)
            if req.marker is not None and not any(req.marker.evaluate({"extra": e}) for e in (extras or {""})):
                continue
            queue.append((req.name, frozenset(req.extras)))
    return [seen[k] for k in sorted(seen)]


def license_files(dist: Any) -> list[tuple[str, str]]:
    """(file name, text) of every license file in the distribution's metadata folder."""
    out: list[tuple[str, str]] = []
    for f in dist.files or []:
        parts = Path(str(f)).parts
        if len(parts) < 2 or not parts[0].endswith(".dist-info"):
            continue
        if parts[1] == "licenses" or (len(parts) == 2 and LICENSE_NAMES.match(parts[1])):
            text = dist.read_text("/".join(parts[1:]))
            if text is not None:
                out.append(("/".join(parts[1:]), text))
    return out


def license_name(dist: Any) -> str:
    meta = dist.metadata
    for value in (meta.get("License-Expression"), meta.get("License")):
        if value and "\n" not in value.strip() and len(value) <= 80:
            return value.strip()
    classifiers = [c.split(" :: ")[-1] for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    if classifiers:
        return ", ".join(classifiers)
    for _, text in license_files(dist):  # e.g. "MIT License" as the file's first line
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        if len(first) <= 40 and "licen" in first.lower():
            return first
    return "see the license text below"


def python_license() -> Path:
    for p in (Path(sys.base_prefix) / "LICENSE.txt",
              Path(sys.base_prefix) / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "LICENSE.txt"):
        if p.is_file():
            return p
    raise NoticesError(f"Python's LICENSE.txt was not found under {sys.base_prefix}")


def builtin_script_notices(root: Path = ROOT) -> list[str]:
    """The built-in script packages' LICENSE / NOTICE files, relative to the app."""
    return sorted(p.relative_to(root).as_posix() for p in (root / "builtin_scripts").rglob("*")
                  if p.is_file() and LICENSE_NAMES.match(p.name))


def notices(dists: Iterable[Any], *, version: str, root: Path = ROOT, python_license_path: Path | None = None) -> str:
    """The whole file. Raises NoticesError for distributions without a license file."""
    dists = list(dists)
    texts = {d.metadata["Name"]: license_files(d) for d in dists}
    missing = sorted(n for n, t in texts.items() if not t)
    if missing:
        raise NoticesError("No license file found for: " + ", ".join(missing))
    py_license = python_license_path or python_license()
    ofl = root / "tale_buffet" / "static" / "fonts" / "OFL.txt"
    if not ofl.is_file():
        raise NoticesError(f"{ofl} is missing")

    out: list[str] = [
        f"Third-party notices for Tale Buffet {version}",
        "",
        "Tale Buffet itself is under the MIT license (LICENSE.txt). This build also contains the",
        "software and assets below, each under its own license.",
        "",
        "Contents",
        f"  1. Python {sys.version.split()[0]} (the bundled runtime)",
        "  2. Python packages",
        "  3. IBM Plex Sans (the page's font)",
        "  4. PyInstaller bootloader",
        "  5. Built-in script packages",
        "",
        "",
        RULE,
        f"1. Python {sys.version.split()[0]}",
        RULE,
        "",
        "The Python runtime and its standard library, under the PSF License Agreement and the",
        "licenses of the components named in it:",
        "",
        py_license.read_text(encoding="utf-8", errors="replace").strip(),
        "",
        "",
        RULE,
        "2. Python packages",
        RULE,
        "",
    ]
    for d in dists:
        name = d.metadata["Name"]
        out.append(f"- {name} {d.version}: {license_name(d)}")
        if canonicalize_name(name) in SOURCE_LINES:
            out.append(f"  {SOURCE_LINES[canonicalize_name(name)]}")
    for d in dists:
        name = d.metadata["Name"]
        for file_name, text in texts[name]:
            out += ["", "-" * 78, f"{name} {d.version}: {file_name}", "-" * 78, "", text.strip()]
    out += [
        "",
        "",
        RULE,
        "3. IBM Plex Sans",
        RULE,
        "",
        "Files: _internal/tale_buffet/static/fonts/IBMPlexSans-*.woff2",
        "Source: IBM's official release @ibm/plex-sans@1.3.6, https://github.com/IBM/plex",
        'Copyright © 2017 IBM Corp. with Reserved Font Name "Plex"',
        "License: SIL Open Font License 1.1 (also in _internal/tale_buffet/static/fonts/OFL.txt):",
        "",
        ofl.read_text(encoding="utf-8").strip(),
        "",
        "",
        RULE,
        "4. PyInstaller bootloader",
        RULE,
        "",
        PYINSTALLER,
        "",
        "",
        RULE,
        "5. Built-in script packages",
        RULE,
        "",
        "The script packages shipped with the app carry their own license and notice files",
        "(the Packages dialog shows them too):",
        "",
        *[f"- _internal/{p}" for p in builtin_script_notices(root)],
        "",
    ]
    return "\n".join(out)


def write_notices(out: Path, *, version: str | None = None) -> Path:
    if version is None:
        sys.path.insert(0, str(ROOT))
        from tale_buffet import __version__ as version  # noqa: N811
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(notices(runtime_closure(), version=version), encoding="utf-8", newline="\r\n")
    return out


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "dist" / "THIRD_PARTY_NOTICES.txt"
    try:
        write_notices(out)
    except NoticesError as e:
        print(f"make_notices: {e}", file=sys.stderr)
        return 1
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
