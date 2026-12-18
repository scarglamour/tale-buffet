"""Start the app:  python -m tale_buffet [--host 127.0.0.1] [--port 8000]

Also the entry point of the packaged Windows build (`Tale Buffet.exe`,
packaging/tale-buffet.spec): there it sets up the console window, prints the
banner and waits for Enter before an error closes the window
(docs/plans/2026-12-18-packaged-build.md)."""

from __future__ import annotations

import argparse
import socket
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

import httpx
import uvicorn

from . import __version__
from .appstate import AppState
from .settings import Settings
from .chat import Chat
from .client import ApiClient
from .config import (ConnectionProfile, config_file_problem, config_newer, env_file_problem,
                     load_connections_or_defaults, load_dotenv)
from .logs import GenerationLog
from .server import LOCAL_HOSTS, create_app
from .packages import PackageStore, store_folder_problem
from .paths import (DataFolderError, DataPaths, is_frozen, marker_note, migrate_legacy, prepare, resolve_here,
                    resource)
from .presets import PresetStore
from .session import Session
from .chronicle import Chronicle
from .storage import JsonFileStore, migrate_folder, migrate_packages_folder
from .story_summary import migrate_document


def start_session(paths: DataPaths, *, config: str | None = None, env: str | None = None,
                  packages: str | None = None, echo: Callable[[str], Any] = lambda _: None,
                  client_factory: Callable[[ConnectionProfile], Any] = ApiClient) -> Session:
    """Everything after the data folder is chosen and prepared: the legacy move
    and the older migrations inside the data folder, then the session over it.
    `config` / `env` / `packages`: the single-path overrides (relative to the
    current directory)."""
    notes: list[str] = migrate_legacy(paths)
    note = marker_note(paths.root)  # a newer Tale Buffet set the folder up (section 4.5)
    if note:
        notes.append(note)
    config_path = Path(config) if config else paths.config
    env_path = Path(env) if env else paths.env
    packages_dir = Path(packages) if packages else paths.scripts

    # Tales were called adventures before 2026-11-22 (docs/plans/2026-11-22-rename-tales.md).
    warning = migrate_folder(paths.root / "adventures", paths.tales)
    if warning:
        notes.append(warning)
    # Script packages moved from script_packages/ to scripts/ (docs/plans/2026-11-22-folder-tidy.md).
    if not packages:
        warning = migrate_packages_folder(paths.root / "script_packages", paths.scripts)
        if warning:
            notes.append(warning)
    log = GenerationLog(paths.logs)
    try:
        log.migrate_suffixes(notes)
    except OSError as e:
        notes.append(f"Could not rename the '~adventure' log folders in {paths.logs}: {e}")
    try:
        log.keep_days = Settings(paths.settings)["log_keep_days"]  # Settings › Data (section 21)
        log.prune()  # day files older than the retention period
    except OSError as e:
        notes.append(f"Could not delete old request logs in {paths.logs}: {e}")
    for note in notes:
        echo(note)

    load_dotenv(env_path)
    connections, config_note = load_connections_or_defaults(config_path)
    if config_note:
        echo(config_note)
        notes.append(config_note)
    presets = PresetStore(paths.presets, builtin=paths.builtin_presets, allow_copy_to_builtin=paths.is_git_checkout)
    for name, err in presets.errors.items():
        echo(f"preset {name} skipped: {err}")
    package_store = PackageStore(packages_dir, builtin=paths.builtin_scripts)
    session = Session(
        connections,
        client_factory=client_factory,
        # Summaries accepted before the summary layer (2026-11-30) are moved into
        # it when a file is loaded, after a one-time copy into backups/.
        store=JsonFileStore(paths.tales, packages=package_store, migrate=migrate_document,
                            backups=paths.root / "backups"),
        packages=package_store,
        presets=presets,
        app_state=AppState(paths.app_state),
        log=log,
        chat_store=JsonFileStore(paths.chats, Chat.from_dict, "chat"),
        chronicle_store=JsonFileStore(paths.chronicles, Chronicle.from_dict, "chronicle", packages=package_store,
                                      migrate=migrate_document, backups=paths.root / "backups"),
        config_path=config_path,
        env_path=env_path,
        data_paths=paths,
        user_settings=Settings(paths.settings),
    )
    for note in session.settings_notes:  # settings.json unreadable, values moved from app_state.json
        echo(note)
    notes += session.settings_notes
    if session.guide.note:  # the field guide is missing (section 22)
        echo(session.guide.note)
        notes.append(session.guide.note)
    session.config_unreadable = config_note is not None
    session.config_newer = None if config_note else config_newer(config_path)
    for note in session.format_notes():  # settings, presets, config.json of a newer version (section 4.5)
        echo(note)
        notes.append(note)
    session.startup_notes = notes
    return session


# --------------------------------------------------------------------------- #
# Launch: the port, the browser, the console window of a packaged build
# --------------------------------------------------------------------------- #


def page_url(host: str, port: int) -> str:
    """The address the browser opens (a wildcard bind is opened as 127.0.0.1)."""
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{port}/"


def port_in_use(host: str, port: int) -> bool:
    """Something already listens on the port (a connection succeeds, or the
    address cannot be bound)."""
    probe = "127.0.0.1" if host in ("0.0.0.0", "") else "::1" if host == "::" else host
    try:
        with socket.create_connection((probe, port), timeout=0.5):
            return True
    except OSError:
        pass
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return True
    return False


def ping(url: str) -> dict[str, Any] | None:
    """`GET /api/ping` of whatever holds the port (1 s), or None."""
    try:
        r = httpx.get(url + "api/ping", timeout=1.0)
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def port_status(host: str, port: int) -> str:
    """"free", "ours" (Tale Buffet already runs there) or "other"."""
    if not port_in_use(host, port):
        return "free"
    answer = ping(page_url(host, port))
    return "ours" if answer and answer.get("app") == "tale-buffet" else "other"


def open_page(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:  # no browser: the banner names the address  # noqa: BLE001
        pass


def open_when_listening(host: str, port: int, url: str, *, wait_s: float = 60.0) -> None:
    """Opens the page once the server accepts connections (a daemon thread)."""
    probe = "127.0.0.1" if host in ("0.0.0.0", "") else "::1" if host == "::" else host

    def run() -> None:
        end = time.monotonic() + wait_s
        while time.monotonic() < end:
            try:
                with socket.create_connection((probe, port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.2)
        else:
            return
        open_page(url)

    threading.Thread(target=run, name="open-page", daemon=True).start()


def setup_console() -> None:
    """A packaged build's console window (Windows): the title, and QuickEdit
    off: a click in the window would otherwise select text and block the
    process the next time it prints, which freezes the server."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleTitleW("Tale Buffet")
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
            kernel32.SetConsoleMode(handle, (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE)
    except Exception:  # not a console (redirected): nothing to set  # noqa: BLE001
        pass


def banner(paths: DataPaths, url: str) -> str:
    """The packaged build's startup text: the address, and where the data is."""
    how = {
        "portable": "(portable: kept in the data folder next to Tale Buffet.exe)",
        "--data": "(set with --data)",
    }.get(paths.how, '(stored in your user profile, not in this folder; to keep it next to the app instead, '
                     'create a folder named "data" beside Tale Buffet.exe)')
    return (f"Tale Buffet {__version__}\n"
            f"Open in your browser: {url}\n"
            f"Your data: {paths.root}\n"
            f"  {how}\n"
            "Close this window to stop Tale Buffet.")


def stdin_is_console() -> bool:
    """Input comes from a console window (on Windows the NUL device also
    counts as a TTY, so ask the console itself)."""
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(sys.stdin.fileno()), ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError):
        return False


def wait_before_closing() -> None:
    """A packaged build started from Explorer: keep the window open until the
    user has read the error."""
    if is_frozen() and stdin_is_console():
        try:
            input("Press Enter to close this window.")
        except (EOFError, KeyboardInterrupt):
            pass


# --------------------------------------------------------------------------- #
# --self-test: the packaged build's own check (tools/build.py, CI)
# --------------------------------------------------------------------------- #


def self_test() -> list[str]:
    """Checks that the app's own files are there and the script engine runs;
    returns what failed. Uses a temporary data folder and starts no server."""
    from .guide import load_guide
    from .sandbox import default_engine
    from .settings import REGISTRY

    failures: list[str] = []

    def check(what: str, fn: Callable[[], Any]) -> None:
        try:
            problem = fn()
        except Exception as e:  # noqa: BLE001
            problem = f"{type(e).__name__}: {e}"
        if problem:
            failures.append(f"{what}: {problem}")

    with tempfile.TemporaryDirectory(prefix="tale-buffet-self-test-") as tmp:
        root = Path(tmp) / "data"
        paths = DataPaths(root, Path(tmp), "--data", resources=resource(), frozen=is_frozen())

        def settings() -> str | None:
            if not REGISTRY:
                return "the registry is empty"
            values = Settings(paths.settings)
            for key in REGISTRY:
                values[key]  # every default reads back
            return None

        def presets() -> str | None:
            store = PresetStore(paths.presets, builtin=paths.builtin_presets)
            if store.errors:
                return "; ".join(f"{k}: {v}" for k, v in store.errors.items())
            return None if store.builtins else f"no built-in presets in {paths.builtin_presets}"

        def guide() -> str | None:
            g = load_guide()
            return g.note or (None if g.sections else "no sections")

        def page() -> str | None:
            static = resource("tale_buffet", "static")
            missing = [n for n in ("index.html", "app.js", "style.css", "fonts/OFL.txt") if not (static / n).is_file()]
            if not list((static / "fonts").glob("*.woff2")):
                missing.append("fonts/*.woff2")
            return f"missing in {static}: {', '.join(missing)}" if missing else None

        def builtins() -> str | None:
            missing = [str(p) for p in (paths.builtin_scripts, paths.samples) if not p.is_dir()]
            return f"missing: {', '.join(missing)}" if missing else None

        def script() -> str | None:
            hook = "const modifier = (text) => ({ text: text.replace('quiet', 'QUIET') }); var out = modifier(text);"
            r = default_engine().run([("output", hook)], {"text": "a quiet night"}, "out")
            return None if r.value == {"text": "a QUIET night"} else f"unexpected result {r.value!r}"

        for what, fn in (("settings", settings), ("built-in presets", presets), ("field guide", guide),
                         ("page", page), ("built-in scripts and samples", builtins), ("script engine", script)):
            check(what, fn)
    return failures


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main() -> None:
    frozen = is_frozen()
    if frozen:
        setup_console()
    try:
        _main(frozen)
    except SystemExit as e:
        if e.code in (None, 0) or not frozen:
            raise
        # The message would otherwise be printed as the window closes.
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
        wait_before_closing()
        raise SystemExit(1) from None
    except Exception:
        if not frozen:
            raise
        import traceback

        traceback.print_exc()
        wait_before_closing()
        raise SystemExit(1) from None


def _main(frozen: bool) -> None:
    ap = argparse.ArgumentParser(prog="Tale Buffet" if frozen else "tale_buffet")
    ap.add_argument("--version", action="version", version=f"Tale Buffet {__version__}")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (keep it local)")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true", help="do not open the page in the browser")
    ap.add_argument("--self-test", action="store_true",
                    help="check the app's own files and the script engine, then exit (starts no server)")
    ap.add_argument("--data", metavar="DIR",
                    help="the data folder (default: <app folder>/data if it exists, else the per-user folder)")
    ap.add_argument("--open", metavar="NAME", help="tale to open at startup (default: the last one used)")
    ap.add_argument("--fresh", action="store_true", help="do not reopen the last tale / model")
    ap.add_argument("--packages", help="directory for installed script packages (default: scripts/ in the data folder)")
    ap.add_argument("--config", help="connection profiles (default: config.json in the data folder)")
    ap.add_argument("--env", help="file with API keys (default: .env in the data folder)")
    ap.add_argument(
        "--allow-host", action="append", default=[], metavar="NAME",
        help="another host name or address the app may be opened under (e.g. this PC's name on the "
             "home network, with --host 0.0.0.0); repeatable. Default: 127.0.0.1 and localhost only",
    )
    args = ap.parse_args()

    if args.self_test:
        failures = self_test()
        for f in failures:
            print(f"self-test FAILED: {f}")
        if failures:
            raise SystemExit(1)
        print(f"self-test OK (Tale Buffet {__version__})")
        return

    url = page_url(args.host, args.port)
    status = port_status(args.host, args.port)
    if status == "ours":
        print("Tale Buffet is already running. Opening the page.")
        if not args.no_browser:
            open_page(url)
        return
    if status == "other":
        raise SystemExit(f"Port {args.port} is used by another program. Start with --port <other number>.")

    paths = resolve_here(args.data)
    try:
        prepare(paths)
    except DataFolderError as e:
        raise SystemExit(str(e)) from None
    # The single-path overrides follow the data folder's safety rule: never
    # write into a folder or file that is not the app's (SPEC section 4.3).
    for given, problem in ((args.packages, store_folder_problem), (args.config, config_file_problem),
                           (args.env, env_file_problem)):
        reason = problem(given) if given else None
        if reason:
            raise SystemExit(reason)
    if frozen:
        print(banner(paths, url))
    else:
        print(f"Data folder: {paths.root} ({paths.how})")
    session = start_session(paths, config=args.config, env=args.env, packages=args.packages, echo=print)
    if args.open:
        session.open_tale(args.open)
    elif not args.fresh:
        note = session.restore_last()
        if note:
            print(note)
    # The page is only served under these names (see server.LocalOnly).
    hosts = [*LOCAL_HOSTS, *args.allow_host]
    if args.host not in ("0.0.0.0", "::", ""):
        hosts.append(f"[{args.host}]" if ":" in args.host else args.host)
    elif not args.allow_host:
        print("Listening on every network interface, but the page only opens as 127.0.0.1 / localhost: "
              "add --allow-host NAME for the name or address other devices use.")
    app = create_app(session, allowed_hosts=tuple(hosts))
    if not frozen:
        print(f"Tale Buffet {__version__} on http://{args.host}:{args.port}")
    if not args.no_browser:
        open_when_listening(args.host, args.port, url)
    # Closing a packaged build's window ends the process: a running stream is
    # cut and the story stays as it was (files are written via files.py).
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
