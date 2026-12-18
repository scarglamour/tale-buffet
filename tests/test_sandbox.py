"""Section 18, the sandbox: JavaScript in, JSON out, every failure named."""

import time

import pytest

from tale_buffet.sandbox import (
    INPUT,
    MEMORY,
    RESULT,
    RUNTIME,
    STACK,
    SYNTAX,
    TIMEOUT,
    Limits,
    QuickJSEngine,
    ScriptError,
    default_engine,
)

FAST = Limits(time_s=0.3)


@pytest.fixture(scope="module")
def engine():
    return QuickJSEngine()


def fails(engine, code, *, finish="1", inputs=None, limits=FAST, part="input"):
    with pytest.raises(ScriptError) as e:
        engine.run([(part, code)], inputs or {}, finish, limits)
    return e.value


# --------------------------------------------------------------------------- #
# Running a hook
# --------------------------------------------------------------------------- #


def test_a_hook_runs_with_its_library_and_returns_json(engine):
    library = "const shout = (s) => s.toUpperCase();"
    hook = """
    const modifier = (text) => {
      state.turns = (state.turns ?? 0) + 1;
      return { text: shout(text) + "!" };
    };
    """
    r = engine.run([("library", library), ("input", hook)], {"text": "hello", "state": {"x": [1, 2]}},
                   "({ result: modifier(text), state })")
    assert r.value == {"result": {"text": "HELLO!"}, "state": {"x": [1, 2], "turns": 1}}
    assert r.logs == [] and r.duration_s >= 0


def test_modern_javascript_works(engine):
    code = """
    class Card { #n = 2; static of() { return new Card() } get n() { return this.#n } }
    const { a, ...rest } = { a: 1, b: 2 };
    const big = 2n ** 64n;
    const first = /(?<w>\\w+)/u.exec("hi there")?.groups?.w;
    let x; x ??= [1, 2, 3].at(-1);
    var out = { n: Card.of().n, rest, big: String(big), first, x, s: "a-b".replaceAll("-", "+") };
    """
    assert engine.run([("input", code)], {}, "out").value == {
        "n": 2, "rest": {"b": 2}, "big": "18446744073709551616", "first": "hi", "x": 3, "s": "a+b"}


def test_text_round_trips_unchanged(engine):
    text = "Tessa — «café» 😀\n\t\"quoted\" \\ back"
    assert engine.run([], {"text": text}, "text").value == text
    assert engine.run([], {"text": text}, "text.length").value == len(text.encode("utf-16-le")) // 2


def test_undefined_result_is_null_and_empty_parts_are_skipped(engine):
    assert engine.run([("context", "   "), ("input", "")], {}, "undefined").value is None


def test_log_and_console_are_collected(engine):
    r = engine.run([("input", "log('a', 1, {k: [true]}); console.warn('w'); console.log(undefined)")], {}, "0")
    assert r.logs == ['a 1 {"k":[true]}', "w", "undefined"]


def test_logs_are_bounded(engine):
    r = engine.run([("input", "for (let i = 0; i < 1000; i++) log('x'.repeat(5000))")], {}, "0")
    assert len(r.logs) == 200 and len(r.logs[0]) == 2001  # 2000 characters and "…"


def test_every_run_starts_fresh(engine):
    engine.run([("input", "globalThis.leak = 1; state.x = 1")], {"state": {}}, "0")
    assert engine.run([], {}, "typeof leak").value == "undefined"
    given = {"x": 0}
    engine.run([("input", "state.x = 5")], {"state": given}, "state")
    assert given == {"x": 0}  # the caller's data is never changed in place


# --------------------------------------------------------------------------- #
# Nothing outside the sandbox
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", ["require", "process", "fetch", "XMLHttpRequest", "setTimeout", "setInterval",
                                  "Deno", "Bun", "WebAssembly", "os", "std"])
def test_no_host_access(engine, name):
    assert engine.run([], {}, f"typeof {name}").value == "undefined"


def test_modules_cannot_be_loaded(engine, tmp_path, monkeypatch):
    (tmp_path / "secret.js").write_text("export const s = 'READ FROM DISK';", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    code = "var r = 'pending'; import('./secret.js').then(m => { r = m.s }, e => { r = 'refused' });"
    r = engine.run([("input", code)], {}, "r")
    assert r.value in ("pending", "refused")  # never the file's contents
    err = fails(engine, "import { s } from './secret.js';")
    assert err.kind == SYNTAX  # static imports are not even valid here


# --------------------------------------------------------------------------- #
# Failures: named, located, and they never leak into the next run
# --------------------------------------------------------------------------- #


def test_syntax_error(engine):
    err = fails(engine, "const modifier = (text) => {\n  return { text: };\n};")
    assert err.kind == SYNTAX and err.part == "input"
    assert "line 2" in str(err) and str(err).startswith("input: syntax error: SyntaxError")


def test_runtime_error_says_where(engine):
    err = fails(engine, "function hook() {\n  return missing.x;\n}\nhook()", part="output")
    assert err.kind == RUNTIME and err.part == "output"
    assert str(err) == "output: error: ReferenceError: missing is not defined (line 2, column 10, in hook)"


def test_a_thrown_syntaxerror_is_a_runtime_error(engine):
    assert fails(engine, "throw new SyntaxError('bad command')").kind == RUNTIME


def test_error_in_the_library_names_the_library(engine):
    with pytest.raises(ScriptError) as e:
        engine.run([("library", "nope()"), ("input", "var ok = 1")], {}, "ok", FAST)
    assert e.value.part == "library"


def test_error_in_the_finish_call_is_the_hooks(engine):
    err = fails(engine, "const modifier = () => { throw new Error('inside') };", finish="modifier()")
    assert err.kind == RUNTIME and "inside" in str(err)


def test_time_limit(engine):
    t = time.perf_counter()
    err = fails(engine, "while (true) {}")
    assert err.kind == TIMEOUT and time.perf_counter() - t < 2
    assert str(err) == "input: took too long (time limit): at line 1, column 1"


def test_time_limit_is_for_the_whole_run(engine):
    spin = "{ const t = Date.now(); while (Date.now() - t < 150) {} }"
    with pytest.raises(ScriptError) as e:
        engine.run([("library", spin), ("input", spin), ("context", spin)], {}, "1", Limits(time_s=0.3))
    assert e.value.kind == TIMEOUT and e.value.part in ("input", "context")


def test_memory_limit(engine):
    err = fails(engine, "const a = []; while (true) a.push(new Array(100000).fill('x'.repeat(50)));",
                limits=Limits(time_s=5, memory_bytes=16 * 1024 * 1024))
    assert err.kind == MEMORY


def test_stack_limit(engine):
    assert fails(engine, "function f() { return f() + 1 } f()").kind == STACK


@pytest.mark.parametrize("finish", ["(() => { const a = {}; a.a = a; return a })()", "10n"])
def test_result_must_be_plain_data(engine, finish):
    err = fails(engine, "", finish=finish)
    assert err.kind == RESULT and err.part == "result" and "(" not in str(err).split(": ", 2)[-1]


def test_result_size_limit(engine):
    err = fails(engine, "", finish="'x'.repeat(5000)", limits=Limits(result_chars=1000))
    assert err.kind == RESULT


@pytest.mark.parametrize("levels", [150, 5000])  # 5000: deeper than Python's json can read back
def test_result_nesting_limit(engine, levels):
    err = fails(engine, f"var a = []; for (var i = 1; i < {levels}; i++) a = [a];", finish="a")
    assert err.kind == RESULT and "nested more than 100 levels" in str(err)
    ok = engine.run([("input", "var a = []; for (var i = 1; i < 100; i++) a = {x: a};")], {}, "a", FAST)
    assert ok.value is not None


def test_logs_written_before_a_failure_are_kept(engine):
    err = fails(engine, "log('before'); while (true) {}")
    assert err.kind == TIMEOUT and err.logs == ["before"]


def test_engine_works_again_after_each_kind_of_failure(engine):
    for code in ("while(true){}", "function f(){return f()} f()", "let x = ;", "throw 1"):
        fails(engine, code)
        assert engine.run([], {"n": 2}, "n * 2").value == 4


@pytest.mark.parametrize("inputs", [{"bad name": 1}, {"__inputs": 1}, {"x": float("nan")}, {"x": object()}])
def test_inputs_must_be_plain_data_and_names(engine, inputs):
    with pytest.raises(ScriptError) as e:
        engine.run([], inputs, "1")
    assert e.value.kind == INPUT


def test_default_engine_is_quickjs():
    assert isinstance(default_engine(), QuickJSEngine)


# --------------------------------------------------------------------------- #
# How real AI Dungeon hooks end, and what real libraries need (2026-11-17)
# --------------------------------------------------------------------------- #


def test_the_hooks_last_statement_is_its_result(engine):
    # Every AI Dungeon hook ends like this (Inner-Self, Auto-Cards, Toolbox).
    hook = "const modifier = (text) => {\n  return { text: text + '!', stop };\n};\nmodifier(text);"
    r = engine.run([("library", "var unused = 1;"), ("input", hook)], {"text": "hi", "stop": False}, "__completion")
    assert r.value == {"text": "hi!", "stop": False}


@pytest.mark.parametrize("hook, expected", [
    ("const x = 1;", None),  # a declaration has no value
    ("var t = 'a'; t + 'b'", "ab"),
    ("(() => 1)", None),  # a function is not a result
    ("[1, {a: 2}]", [1, {"a": 2}]),
])
def test_completion_values(engine, hook, expected):
    assert engine.run([("input", hook)], {}, "__completion").value == expected


def test_a_cyclic_completion_is_the_hooks_error(engine):
    with pytest.raises(ScriptError) as e:
        engine.run([("output", "var a = {}; a.a = a; a")], {}, "__completion")
    assert e.value.kind == RESULT and e.value.part == "output"


def test_globals_written_through_globalThis_are_seen(engine):
    # Toolbox sets globalThis.text; Auto-Cards assigns the global `stop`.
    code = "globalThis.text = 'from library'; stop = true;"
    assert engine.run([("library", code)], {"text": "x", "stop": False}, "[text, stop]").value == ["from library", True]


def test_deep_but_finite_recursion_works(engine):
    # Real libraries nest deeply; the default stack must allow far more than a
    # Windows main thread's 1 MB would.
    assert engine.run([("input", "function f(n) { return n ? 1 + f(n - 1) : 0 }")], {}, "f(3000)").value == 3000


def test_runs_happen_on_the_worker_thread_from_any_thread(engine):
    import threading

    from tale_buffet.sandbox import _Worker

    results, errors = [], []

    def go(i):
        try:
            results.append(engine.run([], {"n": i}, "n").value)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and sorted(results) == list(range(8))
    assert _Worker.get().thread.is_alive() and _Worker.get().thread is not threading.current_thread()


def test_run_async_does_not_block_the_event_loop(engine):
    import asyncio

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        t = asyncio.create_task(ticker())
        spin = "{ const t0 = Date.now(); while (Date.now() - t0 < 200) {} }"
        r = await engine.run_async([("input", spin)], {"x": 1}, "x")
        t.cancel()
        return r.value, ticks

    value, ticks = asyncio.run(scenario())
    assert value == 1 and ticks >= 5
