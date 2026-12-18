"""The packaged build's entry point (packaging/tale-buffet.spec).

`tale_buffet/__main__.py` uses relative imports, so it cannot be the frozen
script itself; this calls its `main()`. The import is inside the error
handling: a module missing from the build would otherwise close the console
window before its message can be read (main() handles every later error).
"""

import sys


def wait_for_enter() -> None:
    try:
        input("Press Enter to close this window.")
    except (EOFError, KeyboardInterrupt, RuntimeError):  # no console (stdin is None: RuntimeError)
        pass


if __name__ == "__main__":
    try:
        from tale_buffet.__main__ import main
    except BaseException:  # an ImportError, or anything a module raises while it loads
        import traceback

        traceback.print_exc()
        print("\nTale Buffet could not start: part of the program is missing or damaged. "
              "Unzip the download again into an empty folder.", file=sys.stderr)
        if sys.stdin is not None and sys.stdin.isatty():
            wait_for_enter()
        sys.exit(1)
    main()
