# PyInstaller spec for the packaged Windows build (docs/plans/2026-12-18-packaged-build.md).
# Run through tools/build.py, not directly: it adds the notices, runs --self-test and zips.
#
# onedir (no onefile), no UPX: both raise antivirus false positives, and
# onefile starts slower. A console window: closing it stops the app.

import json
from importlib.metadata import packages_distributions
from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs

ROOT = Path(SPECPATH).resolve().parent  # noqa: F821 (set by PyInstaller)

# The app's own files, read through tale_buffet.paths.resource_root() (the
# internal folder, sys._MEIPASS): the same layout as in a clone.
datas = [
    (str(ROOT / "tale_buffet" / "static"), "tale_buffet/static"),
    (str(ROOT / "tale_buffet" / "guide"), "tale_buffet/guide"),
    (str(ROOT / "presets"), "presets"),
    (str(ROOT / "samples"), "samples"),
    (str(ROOT / "builtin_scripts"), "builtin_scripts"),
]

a = Analysis(  # noqa: F821
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    binaries=collect_dynamic_libs("quickjs"),
    datas=datas,
    # uvicorn loads these by name.
    hiddenimports=[
        "quickjs",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
    ],
    # Reached only through optional imports (anyio's pytest plugin, pkg_resources
    # fallbacks): not used at run time, and not in THIRD_PARTY_NOTICES.txt.
    excludes=["tkinter", "PyInstaller", "pytest", "_pytest", "pluggy", "iniconfig", "pygments",
              "setuptools", "pkg_resources", "packaging", "anyio.pytest_plugin"],
    noarchive=False,
)

# Which installed distributions ended up in the build: tools/build.py checks
# that THIRD_PARTY_NOTICES.txt covers each of them.
_dists = packages_distributions()
_bundled = sorted({d for name, _, _ in [*a.pure, *a.binaries]
                   for d in _dists.get(name.split(".")[0], [])})
(Path(workpath) / "bundled_distributions.json").write_text(json.dumps(_bundled), encoding="utf-8")  # noqa: F821

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Tale Buffet",
    console=True,
    upx=False,
    debug=False,
    strip=False,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    name="Tale Buffet",
    upx=False,
    strip=False,
)
