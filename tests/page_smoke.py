"""Manual smoke test of the page in headless Chrome (code review, pass 2).

    .venv\\Scripts\\python tests\\page_smoke.py [--chrome PATH] [--show]

Not collected by pytest (not a test_*.py file), like tests/smoke.py. Needs
Chrome or Edge; no API and no Python packages beyond the app's own.

Starts the app on a temporary data folder with a fake model (it streams a
fixed reply in small chunks), opens the page in headless Chrome, and:
opens the sample tale (Still Water), sends one turn, checks the layout (the
model popover, Send ↔ Abort, Resume on a cut-off reply, the panel shortcuts,
Analysis tools), checks that the bundled font loads and that the page asks no
other host, opens Settings and the field guide; then checks the Theme setting (System follows the operating
system live; Light and Dark win over it) and saves screenshots of the tale,
the sample chronicle (Play and Plan), a chat and Settings in both themes to
tests/screens/ (git-ignored). Fails (exit 1) on any console error, uncaught exception or a
step that does not reach its expected state. Prints the page's own timings.

Chrome is driven over the DevTools protocol with a minimal WebSocket client
(standard library only).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402

from tale_buffet.__main__ import start_session  # noqa: E402
from tale_buffet.client import ApiError, ModelInfo, StreamChunk  # noqa: E402
from tale_buffet.errors import classify_provider_error  # noqa: E402
from tale_buffet.paths import DataPaths, app_dir, prepare  # noqa: E402
from tale_buffet.server import LOCAL_HOSTS, create_app  # noqa: E402

REPLY = ("The *lake* lies still under a **low** sky. Somewhere across the water a dog barks once, "
         "then the quiet comes back, heavier than before. ") * 6

CHROME_PATHS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "google-chrome", "chromium", "chromium-browser",
)


# --------------------------------------------------------------------------- #
# The fake model
# --------------------------------------------------------------------------- #


def _chunk(content=None, finish=None) -> StreamChunk:
    data = {"choices": [{"delta": {"content": content} if content is not None else {}, "finish_reason": finish}]}
    return StreamChunk(data=data, raw=json.dumps(data))


class FakeModel:
    """Stands in for ApiClient: streams REPLY in 8-character chunks.

    `delay` (seconds per chunk) and `finish` (the finish reason) are changed by
    the layout checks: a slow reply to abort, one cut off at the output limit."""

    delay = 0.002
    finish = "stop"
    busy = 0  # this many requests are turned away as busy (Featherless capacity_exhausted)

    def __init__(self, profile):
        self.profile = profile

    async def stream(self, endpoint, body):
        if FakeModel.busy > 0:
            FakeModel.busy -= 1
            text = json.dumps({"error": {"message": "This model is temporarily at capacity.",
                                         "code": "capacity_exhausted"}})
            raise ApiError("HTTP 429: This model is temporarily at capacity.", status=429, body=text,
                           provider=classify_provider_error(429, {}, text))
        for i in range(0, len(REPLY), 8):
            await asyncio.sleep(FakeModel.delay)
            yield _chunk(REPLY[i:i + 8])
        yield _chunk(finish=FakeModel.finish)

    async def list_models(self):
        return [ModelInfo("alpha-7b", 8192)]

    def curl(self, endpoint, body):
        return "curl ..."

    async def aclose(self):
        pass


# --------------------------------------------------------------------------- #
# A minimal WebSocket client (RFC 6455, text frames) for the DevTools protocol
# --------------------------------------------------------------------------- #


class WebSocket:
    def __init__(self, url: str):
        rest = url.removeprefix("ws://")
        hostport, _, path = rest.partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port)), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /{path} HTTP/1.1\r\nHost: {hostport}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
                          .encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += self.sock.recv(1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"WebSocket handshake failed: {head!r}")

    def _recv_exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            part = self.sock.recv(n - len(out))
            if not part:
                raise ConnectionError("the browser closed the connection")
            out += part
        return out

    def send(self, text: str) -> None:
        payload = text.encode()
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x81])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 1 << 16:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self) -> str:
        data = b""
        while True:
            b0, b1 = self._recv_exact(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._recv_exact(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._recv_exact(8))[0]
            payload = self._recv_exact(n)
            opcode = b0 & 0x0F
            if opcode == 0x8:
                raise ConnectionError("the browser closed the connection")
            if opcode in (0x9, 0xA):  # ping / pong
                continue
            data += payload
            if b0 & 0x80:
                return data.decode("utf-8", "replace")


class DevTools:
    def __init__(self, ws_url: str):
        self.ws = WebSocket(ws_url)
        self.next_id = 0
        self.errors: list[str] = []
        self.requests: list[str] = []  # every URL the page asked for (Network.requestWillBeSent)

    def _event(self, msg: dict) -> None:
        method, p = msg.get("method"), msg.get("params") or {}
        if method == "Network.requestWillBeSent":
            self.requests.append((p.get("request") or {}).get("url", ""))
        if method == "Runtime.consoleAPICalled" and p.get("type") in ("error", "assert"):
            self.errors.append("console." + p["type"] + ": " + " ".join(
                str(a.get("value", a.get("description", ""))) for a in p.get("args", [])))
        elif method == "Runtime.exceptionThrown":
            d = p.get("exceptionDetails") or {}
            self.errors.append("uncaught: " + str((d.get("exception") or {}).get("description") or d.get("text")))
        elif method == "Log.entryAdded" and (p.get("entry") or {}).get("level") == "error":
            e = p["entry"]
            if (e.get("url") or "").endswith("/favicon.ico"):
                return  # the browser asks for it by itself; the page has none
            self.errors.append(f"log ({e.get('source')}): {e.get('text')} {e.get('url') or ''}".strip())

    def call(self, method: str, **params):
        self.next_id += 1
        my = self.next_id
        self.ws.send(json.dumps({"id": my, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == my:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result") or {}
            self._event(msg)

    def js(self, expression: str):
        """Evaluate in the page (awaiting a promise); returns the value."""
        r = self.call("Runtime.evaluate", expression=expression, awaitPromise=True, returnByValue=True)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise RuntimeError(f"in the page: {(d.get('exception') or {}).get('description') or d.get('text')}")
        return (r.get("result") or {}).get("value")

    def wait(self, expression: str, what: str, timeout: float = 15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = self.js(expression)
            if value:
                return value
            time.sleep(0.05)
        raise TimeoutError(f"timed out waiting for {what}")


# --------------------------------------------------------------------------- #
# The run
# --------------------------------------------------------------------------- #


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def find_chrome(given: str | None) -> str | None:
    for c in ([given] if given else CHROME_PATHS):
        if c and (Path(c).exists() or shutil.which(c)):
            return shutil.which(c) or c
    return None


def start_app(data: Path, port: int) -> uvicorn.Server:
    paths = DataPaths(data, app_dir(), "--data")
    prepare(paths)
    session = start_session(paths, client_factory=FakeModel)
    first = next(iter(session.connections))
    session.configure(connection=first, model="alpha-7b")
    # Resume without a preset's text template continues by an assistant prefill.
    session.connections[first].supports_prefill = "true"
    server = uvicorn.Server(uvicorn.Config(create_app(session, allowed_hosts=LOCAL_HOSTS),
                                           host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    end = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > end:
            raise TimeoutError("the app did not start")
        time.sleep(0.05)
    return server


def start_chrome(chrome: str, profile: Path, show: bool) -> tuple[subprocess.Popen, str]:
    args = [chrome, f"--user-data-dir={profile}", "--remote-debugging-port=0", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "about:blank"]
    if not show:
        args.insert(1, "--headless=new")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    port_file = profile / "DevToolsActivePort"
    end = time.monotonic() + 20
    while not port_file.exists() or not port_file.read_text().strip():
        if time.monotonic() > end:
            proc.kill()
            raise TimeoutError("Chrome did not open its DevTools port")
        time.sleep(0.05)
    port = port_file.read_text().split()[0]
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=10) as r:
        pages = [t for t in json.load(r) if t.get("type") == "page"]
    return proc, pages[0]["webSocketDebuggerUrl"]


def run(dt: DevTools, url: str) -> dict[str, float]:
    timings: dict[str, float] = {}
    dt.call("Runtime.enable")
    dt.call("Log.enable")
    dt.call("Page.enable")
    dt.call("Network.enable")
    t0 = time.perf_counter()
    dt.call("Page.navigate", url=url)
    dt.wait("typeof state !== 'undefined' && !!state && !!state.tale", "the first state")
    timings["first state on screen"] = time.perf_counter() - t0

    print("· the bundled font: IBM Plex Sans loads from the app, nothing from another host")
    if not dt.js("document.fonts.ready.then(() => document.fonts.check(\"16px 'IBM Plex Sans'\")"
                 " && [...document.fonts].some((f) => f.family.includes('IBM Plex Sans') && f.status === 'loaded'))"):
        raise AssertionError("IBM Plex Sans is not loaded")
    # The model list loads after the first render: a listed model gets no ⚠ (SPEC §7).
    dt.wait("state.model_listed === true && $('model-unlisted').hidden", "a listed model without the ⚠")

    print("· open the sample tale")
    dt.js("void openSample('tale'); true")
    # Choosing the model marked the empty tale as changed (BACKLOG, review pass 2): Continue.
    if dt.wait("$('ask-dialog').open || (state.title === 'Still Water') ? 1 : 0", "the sample or a question"):
        if dt.js("$('ask-dialog').open"):
            dt.js("$('ask-ok').click(); true")
    dt.wait("state.title === 'Still Water'", "the sample tale to open")
    dt.wait("document.querySelectorAll('#story .turn').length > 0", "the sample's turns on screen")

    print("· send one turn (the fake model streams a reply)")
    before = dt.js("state.turns ? state.turns.length : document.querySelectorAll('#story .turn').length")
    # Time each streamed chunk's redraw (applyEvent is a global function: wrapped here).
    dt.js("window.__chunkMs = []; const __apply = applyEvent; applyEvent = (ev) => {"
          " const t = performance.now(); __apply(ev); __chunkMs.push(performance.now() - t); }; true")
    t0 = time.perf_counter()
    dt.js("$('input').value = 'Mara walks down to the jetty.'; $('send').click(); true")
    dt.wait("!state.generating && [...document.querySelectorAll('#story .turn .content')]"
            ".some((n) => n.textContent.includes('a dog barks once'))", "the streamed reply", timeout=30)
    timings["send, whole action (the fake model's pace)"] = time.perf_counter() - t0
    ms = dt.js("__chunkMs.slice().sort((a, b) => a - b)")
    if ms:
        timings[f"streaming: redraw per chunk, median of {len(ms)}"] = ms[len(ms) // 2] / 1000
        timings["streaming: redraw per chunk, max"] = ms[-1] / 1000
    # A long reply: the emphasis renderer redraws the whole pending reply per chunk.
    timings["emphasis render of a 16,000-character reply (one chunk at its end)"] = dt.js(
        "(() => { const t = ('He *paused*, then **ran**. ' + 'x'.repeat(70) + '\\n').repeat(160).slice(0, 16000);"
        " const n = 20, s = performance.now(); for (let i = 0; i < n; i++) renderEmphasisHTML(t);"
        " return (performance.now() - s) / n; })()") / 1000
    if dt.js("!![...document.querySelectorAll('#story .turn .content em')].find((n) => n.textContent === 'lake')") is not True:
        raise AssertionError("the reply's *lake* is not shown as emphasis")
    after = dt.js("state.turns ? state.turns.length : document.querySelectorAll('#story .turn').length")
    if not (isinstance(before, int) and isinstance(after, int) and after > before):
        raise AssertionError(f"the story did not grow ({before} -> {after} turns)")

    layout(dt)

    print("· Retry: the reply gets a version pill (‹ version 2 of 2 ›)")
    dt.js("$('retry').click(); true")
    dt.wait("!state.generating && !!document.querySelector('#story .turn .ver-pill')"
            " && document.querySelector('#story .turn .ver-pill').textContent.includes('version 2 of 2')",
            "the version pill", timeout=30)

    print("· Delete asks about this version only, and says the other one stays")
    dt.js("[...document.querySelectorAll('#story .turn')].pop().querySelector('button.danger').click(); true")
    dt.wait("$('ask-dialog').open", "the Delete question")
    text = dt.js("$('ask-text').textContent")
    if "Delete this version" not in text or "The other version of this turn stays." not in text:
        raise AssertionError(f"the Delete question: {text!r}")
    dt.js("$('ask-cancel').click(); true")

    print("· an unattached chat's copy opens the picker of tales and chronicles")
    _view(dt, "chat")
    before = dt.js("state.chat.id")
    dt.js("$('chat-new').click(); true")
    dt.wait(f"state.chat.id !== {json.dumps(before)} && !state.chat.attached && !state.generating", "a new unattached chat")
    dt.js("$('input').value = 'Ideas?'; generate('send'); true")
    dt.wait("!state.generating && !!document.querySelector('#story .turn.assistant .copy-to')", "a chat reply", timeout=30)
    dt.js("[...document.querySelectorAll('#story .turn.assistant .copy-to')].find((b) => b.textContent === '→ Plot Ess.').click(); true")
    dt.wait("$('copy-target-dialog').open && $('ct-list').querySelectorAll('h4').length === 2"
            " && $('ct-list').querySelectorAll('.ct-item:not([disabled])').length > 0", "the copy picker")
    dt.js("$('ct-cancel').click(); true")
    dt.js("[...document.querySelectorAll('#story .turn.assistant .copy-to')].find((b) => b.textContent === '→ Outline').click(); true")
    dt.wait("$('copy-target-dialog').open", "the copy picker for → Outline")
    if dt.js("[...$('ct-list').querySelectorAll('.ct-item')].some((b) => !b.disabled && !b.querySelector('.muted').textContent.includes('Scene'))"):
        raise AssertionError("→ Outline: a tale is enabled in the picker")
    dt.js("$('ct-cancel').click(); true")
    _view(dt, "story")

    print("· open Settings")
    dt.js("$('settings-open').click(); true")
    dt.wait("$('settings-dialog').open && $('settings-dialog').querySelectorAll('input, textarea, select').length > 5",
            "the Settings panel")
    # The ⓘ by the title: its tip is a popover, above the modal dialog (no z-index reaches over one).
    x, y = dt.js("(() => { const r = document.querySelector('#settings-dialog h3 .help-i').getBoundingClientRect();"
                 " return [r.left + r.width / 2, r.top + r.height / 2]; })()")
    dt.call("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    dt.wait("$('help-tip').matches(':popover-open') && $('help-tip').textContent.includes('apply from the next request')",
            "the Settings title's ⓘ tip, above the dialog")
    dt.call("Input.dispatchMouseEvent", type="mouseMoved", x=1, y=1)
    dt.js("$('settings-dialog').close(); true")

    print("· open the field guide")
    dt.js("$('guide-open').click(); true")
    dt.wait("$('guide-dialog').open && $('guide-body').querySelectorAll('h2').length > 3", "the field guide")
    if dt.js("$('guide-body').innerHTML.includes('brief')") and dt.js("/&lt;!--|<!--/.test($('guide-body').innerHTML)"):
        raise AssertionError("the guide viewer shows a brief marker")
    dt.js("$('guide-dialog').close(); true")

    print("· the (i) by Import… opens the field guide at Bringing a story from AI Dungeon")
    dt.js("document.querySelector('#nav-tales .help-i[data-help=\"aid_export\"]').click(); true")
    dt.wait("$('guide-dialog').open && !!document.getElementById('guide-' + guideData.anchors.aid_export)",
            "the field guide at the AI Dungeon section")
    dt.wait("(() => { const h = document.getElementById('guide-' + guideData.anchors.aid_export);"
            " const b = $('guide-body').getBoundingClientRect(), r = h.getBoundingClientRect();"
            " return h.textContent === 'Bringing a story from AI Dungeon' && r.top >= b.top - 2 && r.top < b.top + 40; })()",
            "the AI Dungeon section scrolled into view", timeout=5)
    dt.js("$('guide-dialog').close(); true")

    batch6(dt)
    side_panel(dt)
    themes(dt)
    return timings


def batch6(dt: DevTools) -> None:
    """docs/plans/2026-12-17-summarize-settings.md: the context breakdown, Summarize… in the
    composer, switching while a reply streams, collapsible Settings groups."""
    print("· the context meter opens the breakdown; its rows add up to the meter's total; Esc closes it")
    dt.js("$('meter').click(); true")
    dt.wait("!$('meter-popover').hidden && $('meter').getAttribute('aria-expanded') === 'true'"
            " && $('bd-rows').querySelectorAll('.bd-row').length >= 4", "the context breakdown")
    total = dt.js("(() => { const m = state.meter, b = m.breakdown, t = b.turns;"
                  " return [m.tokens, b.system.reduce((n, r) => n + r.tokens, 0) + b.other"
                  " + t.unsummarized.tokens + t.summarized.tokens + t.previous_scene.tokens]; })()")
    if total[0] != total[1]:
        raise AssertionError(f"the breakdown's rows add up to {total[1]}, the meter says {total[0]}")
    if not dt.js("!$('bd-summarize').hidden && !$('summarize-btn').hidden && $('bd-inspector').textContent === 'Open Inspector'"):
        raise AssertionError("Summarize… (composer, breakdown) or Open Inspector is missing in a tale")
    if dt.js("$('summarize-btn').disabled && !$('summarize-btn').title"):
        raise AssertionError("a disabled Summarize… gives no reason")
    _shot(dt, "context-breakdown")
    dt.js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); true")
    dt.wait("$('meter-popover').hidden", "Esc to close the breakdown", timeout=3)

    print("· switching view while a reply streams asks; Keep waiting keeps it, Abort and switch switches")
    FakeModel.delay = 0.05
    try:
        dt.js("$('input').value = 'She waits again.'; $('send').click(); true")
        dt.wait("state.generating && document.querySelector('#pending .turn.assistant .content')"
                " && document.querySelector('#pending .turn.assistant .content').textContent.length > 0",
                "the reply to start streaming")
        chats = "document.querySelector('#view-switch button[data-view=\"chat\"]')"
        if dt.js(chats + ".disabled"):
            raise AssertionError("the Chats view button is disabled while streaming")
        dt.js(chats + ".click(); true")
        dt.wait("$('ask-dialog').open && $('ask-text').textContent.startsWith('A reply is streaming')", "the ask")
        if not dt.js("document.activeElement === $('ask-cancel') && $('ask-cancel').textContent === 'Keep waiting'"):
            raise AssertionError("Keep waiting is not the default")
        dt.js("$('ask-cancel').click(); true")
        time.sleep(0.2)
        if not dt.js("state.generating && state.view === 'story'"):
            raise AssertionError("Keep waiting did not keep the stream running")
        dt.js(chats + ".click(); true")
        dt.wait("$('ask-dialog').open", "the ask again")
        dt.js("$('ask-ok').click(); true")
        dt.wait("!state.generating && state.view === 'chat'", "Abort and switch", timeout=10)
    finally:
        FakeModel.delay = 0.002
    _view(dt, "story")
    if dt.js("!$('partial-bar').hidden"):
        dt.js("$('discard-partial').click(); true")
        dt.wait("$('partial-bar').hidden && !state.pending_partial", "the partial reply to be discarded")

    print("· Settings groups: collapsed stays collapsed; the Prompt texts filter opens a matching group")
    first = "document.querySelector('#settings-prompt .settings-group')"
    loaded = "$('settings-dialog').open && !!document.querySelector('#settings-general .settings-group')"
    prompt_tab = "document.querySelector('#settings-tabs [data-stab=\"prompt\"]').click(); true"
    dt.js("$('settings-open').click(); true")
    dt.wait(loaded, "the Settings panel")
    dt.js(prompt_tab)
    dt.wait("!!(" + first + " && " + first + ".querySelector('.chev'))", "the Prompt texts groups")
    name = dt.js(first + ".dataset.sec")
    dt.js(first + ".querySelector('.chev').click(); true")
    dt.js("$('settings-dialog').close(); $('settings-general').replaceChildren(); $('settings-open').click(); true")
    dt.wait("$('settings-dialog').open && !$('stab-prompt').hidden && !!" + first, "Settings again (on Prompt texts)")
    dt.wait(first + f" && {first}.dataset.sec === {json.dumps(name)} && {first}.classList.contains('collapsed')",
            "the group still collapsed")
    word = dt.js(first + ".querySelector('.setting b').textContent")
    dt.js(f"$('settings-filter').value = {json.dumps(word)}; $('settings-filter').dispatchEvent(new Event('input')); true")
    dt.wait(f"{first}.dataset.sec === {json.dumps(name)} && !{first}.classList.contains('collapsed') && !$('settings-filter-clear').hidden",
            "the filtered group open")
    dt.js("$('settings-filter-clear').click(); true")
    dt.wait(f"$('settings-filter').value === '' && {first}.classList.contains('collapsed')", "collapsed again after clearing")
    dt.js(first + ".querySelector('.chev').click(); true")  # leave it open
    _shot(dt, "settings-groups")
    dt.js("$('settings-dialog').close(); true")


def side_panel(dt: DevTools) -> None:
    """The side panel (docs/plans/2026-12-15-side-panel.md): sections, Lore, Scripts."""
    print("· sections: collapsed ones stay so after a reload; the old Story summary tab opens Context")
    sec = "document.querySelector('#tab-context .section[data-sec=\"SEC\"]')"
    dt.js("showTab('context'); true")
    if not dt.js(sec.replace("SEC", "notes") + ".classList.contains('collapsed')"):
        raise AssertionError("Notes are not collapsed by default")
    if dt.js(sec.replace("SEC", "instructions") + ".classList.contains('collapsed')"):
        raise AssertionError("AI Instructions start collapsed")
    dt.js(sec.replace("SEC", "instructions") + ".querySelector('.chev').click(); true")
    dt.js("localStorage.setItem('sideTab', 'memory'); location.reload(); true")
    dt.wait("typeof state !== 'undefined' && !!state && !!state.tale && typeof ctx !== 'undefined' && !!ctx", "the page again")
    if dt.js("activeTab") != "context" or dt.js("!!document.querySelector('#tabs [data-tab=\"memory\"]')"):
        raise AssertionError(f"the saved Story summary tab did not open Context ({dt.js('activeTab')})")
    if not dt.js(sec.replace("SEC", "instructions") + ".classList.contains('collapsed')"
                 " && " + sec.replace("SEC", "instructions") + ".querySelector('.chev').getAttribute('aria-expanded') === 'false'"):
        raise AssertionError("AI Instructions did not stay collapsed")
    if not dt.js("$('tab-context').contains($('ctx-summary')) && $('ctx-summary').value.length > 0"):
        raise AssertionError("the Story summary is not in Context")
    dt.js(sec.replace("SEC", "instructions") + ".querySelector('.chev').click(); true")

    print("· Lore: numbered in prompt order, the move buttons on the selected row, the Type combo lists your types")
    dt.js("showTab('wi'); true")
    dt.wait("document.querySelectorAll('#wi-items .wi-item').length > 2", "the Lore list")
    first = dt.js("document.querySelector('#wi-items .wi-item').dataset.id")
    dt.js("document.querySelector('#wi-items .wi-item').click(); true")
    if dt.js("document.querySelectorAll('#wi-items .wi-tools').length") != 1:
        raise AssertionError("↑ ↓ ✕ are not on the selected row only")
    dt.js("[...document.querySelectorAll('#wi-items .wi-item.selected .wi-tools button')].find((b) => b.textContent === '↓').click(); true")
    dt.wait(f"document.querySelector('#wi-items .wi-item[data-id=\"{first}\"] .wi-num').textContent === '2'"
            " && document.querySelector('#wi-editor .wi-num').textContent === '2'", "the moved entry numbered 2")
    set_type = ("(() => { const i = document.querySelector('#wi-editor .wi-type-input'); i.value = 'TYPE';"
                " i.dispatchEvent(new Event('input')); return true; })()")
    dt.js(set_type.replace("TYPE", "Character"))
    dt.js("[...document.querySelectorAll('#wi-items .wi-item')][2].click(); true")
    dt.js(set_type.replace("TYPE", "character"))
    dt.js("document.querySelector('#wi-editor .type-combo button').click(); true")
    options = dt.js("[...document.querySelectorAll('#wi-editor .combo-list [role=\"option\"]')].map((o) => o.textContent)")
    if not options or "Character · 2 entries" not in options:
        raise AssertionError(f"the Type combo: {options!r}")
    dt.js("document.querySelector('#wi-editor .wi-type-input').dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })); true")
    _shot(dt, "side-lore")

    print("· Scripts: Add script manually…, Manage scripts › Use script, Link to repository version…")
    dt.js("showTab('scripts'); true")
    dt.wait("!!scr && !!scr.scripts", "the Scripts tab")
    dt.js("$('scr-from-code').click(); true")
    dt.wait("$('code-pkg-dialog').open", "Add script manually")
    dt.js("$('cpk-name').value = 'Smoke'; $('cpk-input').value = 'const modifier = (text) => ({ text });\\nmodifier(text);';"
          " $('cpk-save').click(); true")
    dt.wait("!$('code-pkg-dialog').open && scr.scripts.items.length === 1"
            " && scr.scripts.items[0].package_info.kind === 'snapshot'", "the pasted script")
    if not dt.js("!!document.querySelector('#scr-list .scr-item .scr-link button')"):
        raise AssertionError("the snapshot script has no Link to repository version…")
    dt.js("$('scr-packages').click(); true")
    dt.wait("$('packages-dialog').open && [...$('pkg-list').querySelectorAll('button')].some((b) => b.textContent === 'Use script')",
            "Manage scripts with Use script")
    dt.js("[...$('pkg-list').querySelectorAll('button')].find((b) => b.textContent === 'Use script').click(); true")
    dt.wait("!$('packages-dialog').open && scr.scripts.items.length === 2", "a second script from Use script")
    dt.js("document.querySelector('#scr-list .scr-item .scr-link button').click(); true")
    dt.wait("$('packages-dialog').open && !$('pkg-link-note').hidden"
            " && $('pkg-list').textContent.includes('No installed package from a repository matches')", "the link mode")
    _shot(dt, "side-manage-scripts-link")
    dt.js("$('packages-dialog').close(); true")
    _shot(dt, "side-scripts")
    dt.js("scr.scripts.items = []; saveScriptsNow().then(() => true)")
    dt.js("showTab('context'); true")


SCREENS = Path(__file__).resolve().parent / "screens"  # git-ignored


def _key(dt: DevTools, code: str) -> None:
    dt.js(f"document.dispatchEvent(new KeyboardEvent('keydown', {{ code: '{code}', key: '{code}', ctrlKey: true,"
          " bubbles: true })); true")


def _set_setting(dt: DevTools, key: str, value: str) -> None:
    dt.js(f"(async () => {{ await api('/api/settings/set', {{ key: '{key}', value: {value} }});"
          " state = await api('/api/state'); render(); return true; })()")


def layout(dt: DevTools) -> None:
    """The one-row top bar, the composer and the panels (docs/plans/2026-12-06-layout.md)."""
    print("· the model chip opens the popover; Esc closes it")
    if not dt.js("$('model-popover').hidden && $('chip-model').textContent === 'alpha-7b'"):
        raise AssertionError("the chip does not show the model, or the popover starts open")
    dt.js("$('model-chip').click(); true")
    dt.wait("!$('model-popover').hidden && $('model-chip').getAttribute('aria-expanded') === 'true'"
            " && $('model-popover').contains($('connection'))", "the model popover")
    SCREENS.mkdir(exist_ok=True)
    dt.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
    _shot(dt, "model-popover")
    dt.js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); true")
    dt.wait("$('model-popover').hidden", "Esc to close the popover", timeout=3)

    print("· Send reads Abort while the reply streams, and stops it")
    FakeModel.delay = 0.05
    try:
        dt.js("$('input').value = 'She waits.'; $('send').click(); true")
        dt.wait("state.generating && document.querySelector('#pending .turn.assistant .content')"
                " && document.querySelector('#pending .turn.assistant .content').textContent.length > 0",
                "the reply to start streaming")
        if not dt.js("$('send').textContent === 'Abort' && !$('send').disabled && $('send').classList.contains('danger')"):
            raise AssertionError("Send does not read Abort while the reply streams")
        dt.js("$('send').click(); true")
        dt.wait("!state.generating", "the abort", timeout=10)
    finally:
        FakeModel.delay = 0.002
    if dt.js("$('send').textContent === 'Abort'"):
        raise AssertionError("Send still reads Abort after the request")
    if dt.js("!$('partial-bar').hidden"):
        dt.js("$('discard-partial').click(); true")
        dt.wait("$('partial-bar').hidden && !state.pending_partial", "the partial reply to be discarded")

    print("· a reply cut off at the output limit: Resume on the cursor's turn continues it")
    FakeModel.finish = "length"
    try:
        dt.js("$('input').value = 'She waits longer.'; $('send').click(); true")
        dt.wait("!state.generating && state.continue && state.continue.available", "a cut-off reply", timeout=30)
    finally:
        FakeModel.finish = "stop"
    dt.wait("!!$('more') && !!$('more').closest(`.turn[data-id=\"${state.cursor}\"]`)", "Resume on the cursor's turn")
    if dt.js("!!document.querySelector('#actions #more')"):
        raise AssertionError("Resume is still in the composer")
    before = dt.js("state.turns[state.turns.length - 1].content.length")
    dt.js("$('more').click(); true")
    dt.wait(f"!state.generating && state.turns[state.turns.length - 1].content.length > {before}",
            "Resume to continue the reply", timeout=30)

    print("· the provider is busy: the retry line, then the choice when retries are off")
    FakeModel.busy = 1
    try:
        dt.js("$('input').value = 'She listens.'; $('send').click(); true")
        dt.wait("!!document.querySelector('#pending .retry-wait:not([hidden]) span')"
                " && document.querySelector('#pending .retry-wait span').textContent.includes('is busy (at capacity) — attempt 1 · ')"
                " && /next in \\d s/.test(document.querySelector('#pending .retry-wait span').textContent)",
                "the retry line")
        dt.wait("!state.generating && state.turns[state.turns.length - 1].role === 'assistant'"
                " && state.turns[state.turns.length - 2].content === 'She listens.'", "the retried reply", timeout=30)
        dt.js("api('/api/settings/set', { key: 'busy_retry', value: false }).then(() => true)")
        FakeModel.busy = 1
        dt.js("$('input').value = 'She listens again.'; $('send').click(); true")
        dt.wait("$('ask-dialog').open && $('ask-ok').textContent === 'Keep retrying'"
                " && $('ask-alt').textContent === 'Other model…' && !$('ask-alt').hidden", "the busy choice")
        dt.js("$('ask-ok').click(); true")  # Keep retrying: the re-run goes through
        dt.wait("!state.generating && state.turns[state.turns.length - 2].content === 'She listens again.'"
                " && $('input').value === ''", "the re-run", timeout=30)
    finally:
        FakeModel.busy = 0
        dt.js("api('/api/settings/reset', { key: 'busy_retry' }).then(() => true)")

    print("· Ctrl+[ and Ctrl+] hide and show the panels")
    for code, cls in (("BracketLeft", "nav-hidden"), ("BracketRight", "side-hidden")):
        was = dt.js(f"document.body.classList.contains('{cls}')")
        _key(dt, code)
        if dt.js(f"document.body.classList.contains('{cls}')") == was:
            raise AssertionError(f"Ctrl+{code} did not toggle {cls}")
        _key(dt, code)
        if dt.js(f"document.body.classList.contains('{cls}')") != was:
            raise AssertionError(f"Ctrl+{code} did not toggle {cls} back")

    print("· the turns are centred between the open panels, either panel alike")
    panels = dt.js("[document.body.classList.contains('nav-hidden'), document.body.classList.contains('side-hidden')]")
    dt.call("Emulation.setDeviceMetricsOverride", width=1920, height=900, deviceScaleFactor=1, mobile=False)
    try:
        for nav, side in ((False, False), (True, False), (False, True), (True, True)):
            gaps = dt.js(
                f"document.body.classList.toggle('nav-hidden', {str(nav).lower()});"
                f" document.body.classList.toggle('side-hidden', {str(side).lower()});"
                " (() => { const s = $('story'), cs = getComputedStyle(s), b = s.getBoundingClientRect(),"
                " t = s.querySelector('.turn').getBoundingClientRect();"
                " return [t.left - b.left - parseFloat(cs.paddingLeft), b.right - parseFloat(cs.paddingRight) - t.right]; })()")
            if abs(gaps[0] - gaps[1]) > 1 or min(gaps) < 0:
                raise AssertionError(f"turns not centred (nav hidden {nav}, side hidden {side}): gaps {gaps}")
    finally:
        dt.js(f"document.body.classList.toggle('nav-hidden', {str(panels[0]).lower()});"
              f" document.body.classList.toggle('side-hidden', {str(panels[1]).lower()}); true")
        dt.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)

    print("· Analysis tools: Export for discussion only with it on")
    exports = ("[...document.querySelectorAll('#story .tools button')]"
               ".filter((b) => /^Export (from|to) here$/.test(b.textContent)).length")
    _set_setting(dt, "analysis_tools", "false")
    if dt.js("getComputedStyle($('tale-export-text')).display !== 'none'") or dt.js(exports):
        raise AssertionError("Export for discussion is shown with Analysis tools off")
    _set_setting(dt, "analysis_tools", "true")
    if dt.js("getComputedStyle($('tale-export-text')).display === 'none'") or not dt.js(exports):
        raise AssertionError("Export for discussion is missing with Analysis tools on")
    _set_setting(dt, "analysis_tools", "false")


def _answer_questions(dt: DevTools) -> None:
    if dt.js("$('ask-dialog').open"):
        dt.js("$('ask-ok').click(); true")


def _view(dt: DevTools, view: str) -> None:
    dt.js(f"document.querySelector('#view-switch button[data-view=\"{view}\"]').click(); true")
    dt.wait(f"$('ask-dialog').open || (state.view === '{view}' && !state.generating) ? 1 : 0", f"the {view} view")
    _answer_questions(dt)
    dt.wait(f"state.view === '{view}'", f"the {view} view")


def _shot(dt: DevTools, name: str) -> None:
    time.sleep(0.2)  # the last redraw
    data = dt.call("Page.captureScreenshot", format="png")["data"]
    png = base64.b64decode(data)
    for attempt in range(10):  # an open viewer or a virus scanner may hold the old file for a moment
        try:
            (SCREENS / f"{name}.png").write_bytes(png)
            return
        except OSError:
            if attempt == 9:
                raise
            time.sleep(0.3)


def themes(dt: DevTools) -> None:
    """The Theme setting (SPEC section 13, 21): data-theme follows it, System
    follows the operating system live; screenshots of each view in both themes."""
    SCREENS.mkdir(exist_ok=True)
    dt.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)

    print("· Theme = System follows the operating system live")
    set_theme = ("(async () => { await api('/api/settings/set', { key: 'theme', value: 'THEME' });"
                 " state = await api('/api/state'); render(); return true; })()")
    dt.js(set_theme.replace("THEME", "system"))
    for scheme in ("dark", "light"):
        dt.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": scheme}])
        dt.wait(f"document.documentElement.dataset.theme === '{scheme}'", f"System to follow {scheme}", timeout=5)

    print("· open the sample chronicle")
    dt.js("void openSample('chronicle'); true")
    dt.wait("state.view === 'chronicle' && !!state.chronicle", "the sample chronicle")

    for theme in ("light", "dark"):
        print(f"· Theme = {theme}: screenshots in tests/screens/")
        # The other scheme from the operating system: the setting must win.
        other = "dark" if theme == "light" else "light"
        dt.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": other}])
        dt.js(set_theme.replace("THEME", theme))
        dt.wait(f"document.documentElement.dataset.theme === '{theme}' && localStorage.getItem('theme') === '{theme}'",
                f"data-theme = {theme}", timeout=5)
        for width in (1440, 1100, 960):  # the side panels over the story below 1100px; 960px the narrowest
            dt.call("Emulation.setDeviceMetricsOverride", width=width, height=900, deviceScaleFactor=1, mobile=False)
            _view(dt, "story")
            # Nothing in the row is squeezed below its content (an overflow would run under its neighbour).
            if dt.js("document.documentElement.scrollWidth > window.innerWidth + 1"
                     " || $('topbar-main').scrollWidth > $('topbar-main').clientWidth + 1"
                     " || [...$('topbar-main').querySelectorAll('.doc-bar, #model-chip')].some((n) => n.offsetWidth"
                     " && n.scrollWidth > n.clientWidth + 1)"):
                widths = dt.js("[...$('topbar-main').children].filter((n) => n.offsetWidth)"
                               ".map((n) => `${n.id || n.className}:${n.offsetWidth}`).join(' ')")
                raise AssertionError(f"the top bar does not fit in one row at {width}px: {widths}")
            _shot(dt, f"{theme}-{width}-tale")
            dt.js("$('model-chip').click(); true")
            dt.wait("!$('model-popover').hidden", "the model popover")
            _shot(dt, f"{theme}-{width}-model-popover")
            dt.js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); true")
            dt.wait("$('model-popover').hidden", "Esc to close the popover", timeout=3)
            dt.js("void openExport({ start: 2, end: 4 }); true")
            dt.wait("$('export-dialog').open", "the Export dialog")
            _shot(dt, f"{theme}-{width}-export")
            dt.js("$('export-dialog').close(); true")
            _view(dt, "chronicle")
            for tab in ("play", "plan"):
                dt.js(f"document.querySelector('#scene-tabs button[data-tab=\"{tab}\"]').click(); true")
                dt.wait(f"sceneTab() === '{tab}'", f"the scene's {tab} tab")
                _shot(dt, f"{theme}-{width}-chronicle-{tab}")
            _view(dt, "chat")
            dt.wait("!!state.chat && !!state.chat.id", "a chat")
            _shot(dt, f"{theme}-{width}-chat")
            dt.js("$('settings-open').click(); true")
            dt.wait("$('settings-dialog').open && $('settings-dialog').querySelectorAll('select').length > 0",
                    "the Settings panel")
            dt.js("document.querySelector('#settings-tabs button[data-stab=\"general\"]').click(); true")
            _shot(dt, f"{theme}-{width}-settings-general")
            dt.js("$('settings-dialog').close(); true")
        dt.call("Emulation.setDeviceMetricsOverride", width=1440, height=900, deviceScaleFactor=1, mobile=False)
        if dt.js("document.documentElement.dataset.theme") != theme:
            raise AssertionError(f"data-theme changed away from {theme}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--chrome", help="path to Chrome or Edge")
    ap.add_argument("--show", action="store_true", help="show the browser window")
    args = ap.parse_args()
    chrome = find_chrome(args.chrome)
    if chrome is None:
        print("Chrome or Edge not found: give --chrome PATH")
        return 2
    with tempfile.TemporaryDirectory(prefix="tb-page-smoke-", ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        port = free_port()
        server = start_app(tmp / "data", port)
        proc, ws_url = start_chrome(chrome, tmp / "chrome", args.show)
        dt = None
        try:
            dt = DevTools(ws_url)
            timings = run(dt, f"http://127.0.0.1:{port}/")
            dt.call("Runtime.evaluate", expression="1")  # collect the last events
        except Exception as e:  # noqa: BLE001 - reported as the result
            print(f"FAILED: {type(e).__name__}: {e}")
            for err in (dt.errors if dt else []):
                print("  " + err)
            return 1
        finally:
            proc.kill()
            proc.wait(timeout=10)
            server.should_exit = True
            time.sleep(0.3)  # the profile folder is released before it is deleted
        origin = f"http://127.0.0.1:{port}/"
        # Kaspersky's web scanning injects a script of its own into every page: not the app's.
        foreign = [u for u in dt.requests if not u.startswith((origin, "data:", "blob:", "about:"))
                   and ".kaspersky-labs.com/" not in u]
        if foreign:
            print("FAILED: the page asked another host")
            for u in foreign:
                print("  " + u)
            return 1
        if dt.errors:
            print("FAILED: errors in the page")
            for err in dt.errors:
                print("  " + err)
            return 1
        for name, secs in timings.items():
            print(f"  {name}: {secs * 1000:.1f} ms")
        print("OK")
        return 0


if __name__ == "__main__":
    sys.exit(main())
