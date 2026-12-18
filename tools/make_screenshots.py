"""Take the README and user guide screenshots (docs/images/).

    .venv\\Scripts\\python tools\\make_screenshots.py [--chrome PATH] [--show]

Starts the app on a temporary data folder (no personal titles; a stand-in
key, so no real one is ever read) with a stand-in model that streams the
replies below, opens the Still Water samples in headless Chrome or Edge, light
theme, 1600×1000, plays a few turns and writes:

- docs/images/tale.png: the sample tale, Context tab open;
- docs/images/chronicle.png: the sample chronicle, Play tab, Scene tab open;
- docs/images/layout.png: the sample tale with the model popover open.

Uses the harness of tests/page_smoke.py (Chrome over the DevTools protocol).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import threading  # noqa: E402

import uvicorn  # noqa: E402
from page_smoke import DevTools, FakeModel, _chunk, find_chrome, free_port, start_chrome  # noqa: E402

from tale_buffet.__main__ import start_session  # noqa: E402
from tale_buffet.client import ModelInfo  # noqa: E402
from tale_buffet.paths import DataPaths, app_dir, prepare  # noqa: E402
from tale_buffet.server import LOCAL_HOSTS, create_app  # noqa: E402

OUT = ROOT / "docs" / "images"
MODEL = "google/gemma-4-31B-it"  # matched by the built-in gemma-4 preset
WIDTH, HEIGHT = 1600, 1000


# (the player's turn, the reply streamed for it), in the order they are sent.
TALE_TURNS = [
    ("I fold the letter and slide it back across the counter. \"It was on the shore below the "
     "boathouse, Clem. Dry as a bone.\"",
     "Clem didn't touch it. She wiped her hands on her apron, slowly, finger by finger, the way "
     "Dad used to before he told them something they didn't want to hear.\n\n\"He drowned in "
     "March,\" she said. \"The lake doesn't give paper back dry. Not in March, not ever.\" She "
     "glanced at the window, where the boats knocked against the jetty. \"Who else has seen "
     "it?\""),
    ("\"Nobody. Just you.\" I keep my voice low. \"Who else knew he was writing to me?\"",
     "\"Nobody knew he was writing to anyone.\" Clem picked up the coffee pot, put it down "
     "again. \"He stopped talking about you after the first year. Stopped talking about most "
     "things, near the end.\"\n\nThe bell over the door rang. Sheriff Lowry stood on the mat, "
     "hat in his hand, and the diner went quiet the way a room does when everyone in it has "
     "decided not to look."),
]
CHRONICLE_TURNS = [
    ("Bethany takes the key from its nail and goes out back to the car.",
     "The key was where it had always been, on the nail behind the pie case, its paint worn down "
     "to the brass. Outside, the lot smelled of wet gravel and diesel. Bethany sat in the car "
     "with the engine off and the key in her fist until the windows fogged, and across the road "
     "the lake lay flat and grey, as if nothing had ever gone into it."),
]


class ScreenshotModel(FakeModel):
    replies: list[str] = []

    async def stream(self, endpoint, body):
        text = ScreenshotModel.replies.pop(0) if ScreenshotModel.replies else "The lake lay still."
        for i in range(0, len(text), 24):
            await asyncio.sleep(0.002)
            yield _chunk(text[i:i + 24])
        yield _chunk(finish="stop")

    async def list_models(self):
        return [ModelInfo(MODEL, 131072)]


def start_app(data: Path, port: int) -> uvicorn.Server:
    paths = DataPaths(data, app_dir(), "--data")
    prepare(paths)
    session = start_session(paths, client_factory=ScreenshotModel)
    session.configure(connection=next(iter(session.connections)), model=MODEL)
    server = uvicorn.Server(uvicorn.Config(create_app(session, allowed_hosts=LOCAL_HOSTS),
                                           host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    end = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > end:
            raise TimeoutError("the app did not start")
        time.sleep(0.05)
    return server


def shot(dt: DevTools, name: str) -> None:
    time.sleep(0.4)  # the last redraw
    png = base64.b64decode(dt.call("Page.captureScreenshot", format="png")["data"])
    (OUT / f"{name}.png").write_bytes(png)
    print(f"· {OUT.relative_to(ROOT) / name}.png")


def answer(dt: DevTools) -> None:
    if dt.js("$('ask-dialog').open"):
        dt.js("$('ask-ok').click(); true")


def play(dt: DevTools, turns: list[tuple[str, str]]) -> None:
    for text, reply in turns:
        ScreenshotModel.replies.append(reply)
        dt.js(f"$('input').value = {json.dumps(text)}; $('send').click(); true")
        dt.wait(f"!state.generating && [...document.querySelectorAll('#story .turn .content')]"
                f".some((n) => n.textContent.includes({json.dumps(reply[-30:])}))", "the reply", timeout=30)


def side_tab(dt: DevTools, tab: str) -> None:
    dt.js(f"(() => {{ const b = document.querySelector('#tabs button[data-tab=\"{tab}\"]');"
          " if (b) b.click(); return true; })()")


def take(dt: DevTools, url: str) -> None:
    dt.call("Runtime.enable")
    dt.call("Page.enable")
    dt.call("Emulation.setDeviceMetricsOverride", width=WIDTH, height=HEIGHT, deviceScaleFactor=1, mobile=False)
    dt.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-color-scheme", "value": "light"}])
    dt.call("Page.navigate", url=url)
    dt.wait("typeof state !== 'undefined' && !!state && !!state.tale", "the first state")
    dt.js("(async () => { await api('/api/settings/set', { key: 'theme', value: 'light' });"
          " state = await api('/api/state'); render(); return true; })()")
    dt.wait("document.documentElement.dataset.theme === 'light'", "the light theme")
    dt.js("document.fonts.ready.then(() => true)")

    dt.js("void openSample('tale'); true")
    if dt.wait("$('ask-dialog').open || (state.title === 'Still Water') ? 1 : 0", "the sample or a question"):
        answer(dt)
    dt.wait("state.title === 'Still Water' && document.querySelectorAll('#story .turn').length > 0",
            "the sample tale")
    dt.wait("state.model_listed === true", "the model list")
    play(dt, TALE_TURNS)
    side_tab(dt, "context")
    dt.js("$('scroll').scrollTop = 1e9; true")
    shot(dt, "tale")

    dt.js("$('model-chip').click(); true")
    dt.wait("!$('model-popover').hidden", "the model popover")
    shot(dt, "layout")
    dt.js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); true")
    dt.wait("$('model-popover').hidden", "the popover to close", timeout=3)

    dt.js("void openSample('chronicle'); true")
    if dt.wait("$('ask-dialog').open || (state.view === 'chronicle' && !!state.chronicle) ? 1 : 0",
               "the sample chronicle or a question"):
        answer(dt)
    dt.wait("state.view === 'chronicle' && !!state.chronicle", "the sample chronicle")
    dt.js(f"(async () => {{ await act('/api/configure', {{ model: {json.dumps(MODEL)} }}); return true; }})()")
    dt.wait(f"state.model === {json.dumps(MODEL)}", "the chronicle view's model")
    dt.js("document.querySelector('#scene-tabs button[data-tab=\"play\"]').click(); true")
    dt.wait("sceneTab() === 'play'", "the Play tab")
    play(dt, CHRONICLE_TURNS)
    side_tab(dt, "scene")
    shot(dt, "chronicle")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--chrome", help="path to Chrome or Edge")
    ap.add_argument("--show", action="store_true", help="show the browser window")
    args = ap.parse_args()
    chrome = find_chrome(args.chrome)
    if chrome is None:
        print("Chrome or Edge not found: give --chrome PATH")
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    os.environ["FEATHERLESS_API_KEY"] = "screenshot-stand-in"  # never sent: the model is a stand-in
    with tempfile.TemporaryDirectory(prefix="tb-screens-", ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        port = free_port()
        server = start_app(tmp / "data", port)
        proc, ws_url = start_chrome(chrome, tmp / "chrome", args.show)
        try:
            take(DevTools(ws_url), f"http://127.0.0.1:{port}/")
        except Exception as e:  # noqa: BLE001 - reported as the result
            print(f"FAILED: {type(e).__name__}: {e}")
            return 1
        finally:
            proc.kill()
            proc.wait(timeout=10)
            server.should_exit = True
            time.sleep(0.3)
    return 0


if __name__ == "__main__":
    sys.exit(main())
