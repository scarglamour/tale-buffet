"""The script sandbox (CLAUDE.md section 18): runs JavaScript, nothing else.

    engine.run(parts, inputs, finish, limits) -> SandboxResult

- A fresh JS context for every run: nothing carries over between runs except
  what is passed in.
- Data goes in and out as JSON only. `inputs` become JS globals; `finish` is
  a JS expression evaluated after the code, whose value is returned (it must
  be JSON-serialisable). In `finish`, `__completion` is the value of the last
  part's last statement (an AI Dungeon hook ends with `modifier(text);` and
  that value is its result), or null. The engine cannot call back into Python while a time
  limit is set, so `log()` / `console.*` are plain JS that collect lines,
  returned with the result.
- Limits per run: CPU time (shared by all parts of the run), memory, stack.
- Every run happens on one worker thread with a large stack (128 MB). The
  engine's stack limit must stay well below the thread's real stack, or deep
  code would crash the process instead of failing cleanly; a Windows main
  thread has only 1 MB, too little for real libraries (200-450 KB of code,
  measured 2026-11-17). Runs are therefore one at a time, and safe to start
  from any thread (`run_async` for the event loop).
- Scripts have no files, network, timers or module loading: QuickJS has none
  of these unless the host adds them, and this host adds nothing.
- Every failure is a ScriptError saying which part failed and why; the caller
  then changes nothing (principle 5).

The engine is behind `ScriptEngine` so it can be swapped (fallback: V8 via
mini-racer). Which globals a hook sees and what it returns is the script
API's business (script_api.py), not the sandbox's.
"""

from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

# What a failure was, for the message and for tests.
SYNTAX = "syntax"  # the code does not parse
RUNTIME = "runtime"  # it threw
TIMEOUT = "timeout"  # the time limit was hit
MEMORY = "memory"  # the memory limit was hit
STACK = "stack"  # too deep recursion
RESULT = "result"  # the result is not JSON (a cycle, a BigInt…) or too large
INPUT = "input"  # the inputs are not JSON

MAX_LOG_LINES = 200
MAX_LOG_CHARS = 2000  # per line


@dataclass(frozen=True)
class Limits:
    time_s: float = 2.0  # CPU time for the whole run
    memory_bytes: int = 32 * 1024 * 1024
    # About 3.5 KB of real stack per JS call (measured): 16 MB allows ~4700
    # nested calls. Must stay well below the worker thread's stack.
    stack_bytes: int = 16 * 1024 * 1024
    result_chars: int = 4_000_000  # the returned JSON
    # Nesting of the returned JSON (objects and arrays). Python's json stops at
    # about 1000 levels, and the state is saved and diffed level by level.
    depth: int = 100


@dataclass
class SandboxResult:
    value: Any  # the `finish` expression's value, as JSON data
    logs: list[str] = field(default_factory=list)
    duration_s: float = 0.0


class ScriptError(Exception):
    def __init__(self, part: str, kind: str, message: str, logs: Sequence[str] = ()):
        self.part = part
        self.kind = kind
        self.detail = message
        self.logs = list(logs)  # what the script logged before it failed
        super().__init__(f"{part}: {_KIND_TEXT[kind]}: {message}" if message else f"{part}: {_KIND_TEXT[kind]}")


_KIND_TEXT = {
    SYNTAX: "syntax error",
    RUNTIME: "error",
    TIMEOUT: "took too long (time limit)",
    MEMORY: "used too much memory (memory limit)",
    STACK: "too deep recursion (stack limit)",
    RESULT: "returned something that is not plain data",
    INPUT: "the data given to the script is not plain data",
}


class ScriptEngine(Protocol):
    def run(
        self,
        parts: Sequence[tuple[str, str]],
        inputs: Mapping[str, Any],
        finish: str,
        limits: Limits = Limits(),
    ) -> SandboxResult:
        """Run the code `parts` ((name, code) pairs, in order, e.g. library then
        a hook) with `inputs` as globals, then return the value of `finish`."""
        ...


# Runs first in every context. `log` keeps a bounded list of lines; values are
# shown as JSON where possible, like a console would.
_PRELUDE = r"""
var __logs = [];
function __show(v) {
  if (typeof v === "string") return v;
  try { var s = JSON.stringify(v); return s === undefined ? String(v) : s; } catch (e) { return String(v); }
}
function log() {
  if (__logs.length >= %(max_lines)d) return;
  var line = Array.prototype.map.call(arguments, __show).join(" ");
  __logs.push(line.length > %(max_chars)d ? line.slice(0, %(max_chars)d) + "…" : line);
}
var console = { log: log, info: log, warn: log, error: log, debug: log };
(function () {
  var data = JSON.parse(__inputs);
  for (var k in data) globalThis[k] = data[k];
})();
delete globalThis.__inputs;
""" % {"max_lines": MAX_LOG_LINES, "max_chars": MAX_LOG_CHARS}

_FINISH = "(function () { var __v = (%s); return JSON.stringify(__v === undefined ? null : __v); })()"
_COMPLETION = "var __completion = JSON.parse(__completion_json); delete globalThis.__completion_json;"
WORKER_STACK_BYTES = 128 * 1024 * 1024  # reserved address space, not memory
_LOGS = "JSON.stringify(__logs)"
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class _Worker:
    """One thread with a large stack that runs every script, one at a time."""

    _lock = threading.Lock()
    _instance: _Worker | None = None

    def __init__(self) -> None:
        self._jobs: queue.SimpleQueue[tuple[Callable[[], Any], Future]] = queue.SimpleQueue()
        old = threading.stack_size(WORKER_STACK_BYTES)
        try:
            self.thread = threading.Thread(target=self._loop, name="scripts", daemon=True)
            self.thread.start()  # the stack size is taken when the thread starts
        finally:
            threading.stack_size(old)

    @classmethod
    def get(cls) -> _Worker:
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _loop(self) -> None:
        while True:
            fn, fut = self._jobs.get()
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn())
            except BaseException as e:  # noqa: BLE001 - handed to the caller
                fut.set_exception(e)

    def submit(self, fn: Callable[[], Any]) -> Future:
        fut: Future = Future()
        if threading.current_thread() is self.thread:  # already on the worker: run now
            try:
                fut.set_result(fn())
            except BaseException as e:  # noqa: BLE001
                fut.set_exception(e)
            return fut
        self._jobs.put((fn, fut))
        return fut


class QuickJSEngine:
    """QuickJS-ng (`pip install quickjs-ng`; its module is named `quickjs`)."""

    def __init__(self) -> None:
        import quickjs  # imported here: the app runs without scripts if it is missing

        self._quickjs = quickjs

    def run(
        self,
        parts: Sequence[tuple[str, str]],
        inputs: Mapping[str, Any],
        finish: str,
        limits: Limits = Limits(),
    ) -> SandboxResult:
        """Run on the scripts' worker thread; blocks until done."""
        return _Worker.get().submit(lambda: self._run(parts, inputs, finish, limits)).result()

    async def run_async(
        self,
        parts: Sequence[tuple[str, str]],
        inputs: Mapping[str, Any],
        finish: str,
        limits: Limits = Limits(),
    ) -> SandboxResult:
        """The same, without blocking the event loop."""
        return await asyncio.wrap_future(_Worker.get().submit(lambda: self._run(parts, inputs, finish, limits)))

    def _run(
        self,
        parts: Sequence[tuple[str, str]],
        inputs: Mapping[str, Any],
        finish: str,
        limits: Limits,
    ) -> SandboxResult:
        bad = [k for k in inputs if not _NAME_RE.fullmatch(k) or k.startswith("__")]
        if bad:
            raise ScriptError("inputs", INPUT, f"not usable as global names: {', '.join(bad)}")
        try:
            payload = json.dumps(dict(inputs), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, RecursionError) as e:
            raise ScriptError("inputs", INPUT, str(e)) from None

        qjs = self._quickjs
        ctx = qjs.Context()
        ctx.set_memory_limit(limits.memory_bytes)
        ctx.set_max_stack_size(limits.stack_bytes)
        started = time.process_time()
        t0 = time.perf_counter()

        def step(part: str, code: str) -> Any:
            # The engine's limit counts per call: give each call what is left.
            left = limits.time_s - (time.process_time() - started)
            if left <= 0:
                raise ScriptError(part, TIMEOUT, "", _logs(ctx))
            ctx.set_time_limit(left)
            try:
                return ctx.eval(code)
            except qjs.StackOverflow as e:
                raise ScriptError(part, STACK, _clean(e, part, STACK), _logs(ctx)) from None
            except qjs.JSException as e:
                kind = _kind(e)
                raise ScriptError(part, kind, _clean(e, part, kind), _logs(ctx)) from None

        ctx.set("__inputs", payload)
        step("setup", _PRELUDE)
        completion: Any = None
        last = "setup"
        for name, code in parts:
            if code.strip():
                completion, last = step(name, code), name
        try:
            if isinstance(completion, qjs.Function):
                completion_json = "null"  # e.g. a hook ending in a function expression: no result
            elif hasattr(completion, "json"):
                completion_json = completion.json()
            else:
                completion_json = json.dumps(completion)
        except Exception as e:  # noqa: BLE001 - a cycle, a BigInt…
            raise ScriptError(last, RESULT, _clean(e, "result", RESULT), _logs(ctx)) from None
        ctx.set("__completion_json", "null" if completion_json is None else completion_json)
        step("result", _COMPLETION)
        out = step("result", _FINISH % finish)
        if out is not None and len(out) > limits.result_chars:
            raise ScriptError("result", RESULT, f"larger than {limits.result_chars} characters", _logs(ctx))
        try:
            value = None if out is None else json.loads(out)
        except RecursionError:
            value = _TOO_DEEP
        except ValueError as e:
            raise ScriptError("result", RESULT, str(e), _logs(ctx)) from None
        if value is _TOO_DEEP or not _within_depth(value, limits.depth):
            raise ScriptError("result", RESULT, f"nested more than {limits.depth} levels deep", _logs(ctx))
        return SandboxResult(value=value, logs=_logs(ctx), duration_s=time.perf_counter() - t0)


_TOO_DEEP = object()


def _within_depth(value: Any, limit: int) -> bool:
    """No object or array in `value` lies more than `limit` levels deep (no recursion)."""
    stack = [(value, 1)]
    while stack:
        v, depth = stack.pop()
        if isinstance(v, dict):
            children: Any = v.values()
        elif isinstance(v, list):
            children = v
        else:
            continue
        if depth > limit:
            return False
        stack.extend((c, depth + 1) for c in children if isinstance(c, (dict, list)))
    return True


def _logs(ctx: Any) -> list[str]:
    try:
        ctx.set_time_limit(1.0)  # reading the log must work even after a time-out
        return json.loads(ctx.eval(_LOGS))
    except Exception:  # noqa: BLE001 - the context may be unusable (out of memory)
        return []


def _kind(e: Exception) -> str:
    text = str(e)
    first = text.splitlines()[0] if text else ""
    if "interrupted" in first and first.startswith("InternalError"):
        return TIMEOUT
    if "out of memory" in first:
        return MEMORY
    if "Maximum call stack size exceeded" in first or "stack overflow" in first:
        return STACK
    if first.startswith("SyntaxError") and "at <input>:" in text and "\n    at <eval>" not in text:
        return SYNTAX  # a parse error (a SyntaxError thrown by running code has an <eval> frame)
    if first.startswith("TypeError") and ("cyclic" in first or "circular" in first or "BigInt" in first):
        return RESULT
    return RUNTIME


_FRAME = re.compile(r"(?:(?P<fn>\S+) \()?<input>:(?P<line>\d+):(?P<col>\d+)\)?")


def _clean(e: Exception, part: str, kind: str) -> str:
    """The script's own message and where it happened, in the script's terms:
    "ReferenceError: x is not defined (line 2, column 10, in f)".
    For the limits only the place is given (the kind already says what)."""
    lines = [ln.strip() for ln in str(e).strip().splitlines() if ln.strip()]
    head = "" if kind in (TIMEOUT, MEMORY, STACK) else (lines[0] if lines else type(e).__name__)
    if part == "result":  # the place is in the host's own wrapper: meaningless to the user
        return head
    for ln in lines[1:] if lines else ():
        m = _FRAME.fullmatch(ln[3:]) if ln.startswith("at ") else None
        if m:
            fn = m.group("fn")
            where = f"line {m.group('line')}, column {m.group('col')}"
            if fn and fn not in ("<eval>", "<anonymous>"):
                where += f", in {fn}"
            return f"{head} ({where})" if head else f"at {where}"
    return head


def default_engine() -> ScriptEngine:
    """The engine scripts run on. Raises ImportError if it is not installed."""
    return QuickJSEngine()
