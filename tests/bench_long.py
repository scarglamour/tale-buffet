"""Long-data benchmark (docs/plans/2026-11-28-pre-release-review.md, section 3).

A manual script, not collected by pytest (like tests/smoke.py):

    .venv\\Scripts\\python tests\\bench_long.py [--keep DIR]

Builds, without any API:
- a tale with ~2,000 turns on its main path, named branches, retries,
  Story summaries, 100 World Info cards and a script snapshot on every turn;
- a chronicle of 20 scenes in a chain, each with 120+ turns, an ending and its
  own World Info changes (so every scene but the first is a `context_delta`).

Then measures file size, load, save after one new turn, prompt build, World
Info scan and the size of the state the page receives (`/api/state`), and
prints a Markdown table (RELEASE.md section 7, "Save size check").
The page's render time needs a browser and is not measured here.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tale_buffet.chronicle import Chronicle, Scene, SceneContext, end_scene  # noqa: E402
from tale_buffet.client import ModelInfo, StreamChunk  # noqa: E402
from tale_buffet.config import ConnectionProfile  # noqa: E402
from tale_buffet.model import Context, Script, Scripts, ScriptSnapshot, WorldInfoEntry  # noqa: E402
from tale_buffet.script_state import store_snapshot  # noqa: E402
from tale_buffet.session import Session  # noqa: E402
from tale_buffet.storage import JsonFileStore  # noqa: E402
from tale_buffet.story_summary import summary_meta  # noqa: E402
from tale_buffet.tale import Tale  # noqa: E402
from tale_buffet.tree import TurnTree  # noqa: E402
from tale_buffet.worldinfo import trigger_world_info  # noqa: E402

WORDS = ("the lantern river iron gate whisper captain rain tower ember silver forest market "
         "oath shadow harbor ash bell wolf glass crown thorn mill salt road").split()
PROFILE = ConnectionProfile("local", "Local", "http://localhost:5001/v1")


def prose(rng: random.Random, words: int) -> str:
    out = []
    for i in range(words):
        w = rng.choice(WORDS)
        out.append(w.capitalize() if i % 12 == 0 else w)
        if i % 12 == 11:
            out[-1] += "."
    return " ".join(out) + "."


def cards(rng: random.Random, n: int) -> list[WorldInfoEntry]:
    return [WorldInfoEntry(id=f"card-{i}", title=f"Card {i}", keys=[f"name{i}", rng.choice(WORDS) + str(i)],
                           content=prose(rng, 60)) for i in range(n)]


def snapshot_for(i: int, base_cards: list[WorldInfoEntry]) -> ScriptSnapshot:
    """A Toolbox-like state: a counter, a rolling log, nested settings; a card
    the scripts change now and then."""
    state = {"toolbox": {"turn": i, "log": [f"event {j}" for j in range(max(0, i - 20), i)],
                         "settings": {"verbose": i % 2 == 0, "depth": {"a": 1, "b": [1, 2, 3]}}}}
    snap = ScriptSnapshot(states={"script-1": state})
    if i % 25 == 0:
        c = base_cards[i % len(base_cards)]
        snap.cards[c.id] = WorldInfoEntry(id=c.id, title=c.title, keys=list(c.keys), content=c.content + f" ({i})")
    return snap


def grow(tree: TurnTree, parent: str, n: int, rng: random.Random, base_cards: list[WorldInfoEntry],
         *, start: int = 0, retries: bool = True, summaries: bool = True, snap_base=None) -> str:
    """`n` turns (user / assistant) under `parent`; returns the last one."""
    first_unsummarized = None
    store = (lambda nid, s: store_snapshot(tree, nid, s)) if snap_base is None else \
        (lambda nid, s: store_snapshot(tree, nid, s, base=lambda: snap_base))
    for k in range(n):
        i = start + k
        role = "user" if k % 2 == 0 else "assistant"
        node = tree.add_child(parent, role, prose(rng, 25 if role == "user" else 140),
                              origin="input" if role == "user" else "generation")
        store(node.id, snapshot_for(i, base_cards))
        if first_unsummarized is None:
            first_unsummarized = node.id
        if role == "assistant" and retries and i % 10 == 1:
            for _ in range(2):
                sib = tree.add_sibling(node.id, prose(rng, 140), origin="retry")
                store(sib.id, snapshot_for(i, base_cards))
        if summaries and role == "assistant" and k % 200 == 199:
            node.meta.summary = summary_meta(prose(rng, 150), first_unsummarized, [], "2026-11-28T00:00:00Z")
            first_unsummarized = None
        parent = node.id
    return parent


def build_tale(rng: random.Random) -> Tale:
    base = cards(rng, 100)
    tale = Tale(title="Bench tale", context=Context(instructions=prose(rng, 120), plot_essentials=prose(rng, 80),
                                                     world_info=base),
                scripts=Scripts(items=[Script(id="script-1", name="Toolbox-like")]))
    tree = tale.tree
    leaf = grow(tree, tree.root, 2000, rng, base)
    path = tree.path(leaf)
    tree.move_cursor(leaf)
    for b, at in enumerate((500, 1000, 1500)):
        fork = path[at].id
        grow(tree, fork, 100, rng, base, start=at, summaries=False)
        tree.create_branch(f"Branch {b + 1}", fork)
    tree.move_cursor(leaf)
    return tale


def build_chronicle(rng: random.Random) -> Chronicle:
    base = cards(rng, 100)
    root = Scene(id="scene-1", title="Scene 1", context=SceneContext(world_info=base))
    chron = Chronicle(title="Bench chronicle", scenes={root.id: root}, root_scene=root.id, current_scene=root.id,
                       scripts=Scripts(items=[Script(id="script-1", name="Toolbox-like")]))
    scene = root
    for s in range(20):
        snap_base = chron.scene_base(scene)
        leaf = grow(scene.tree, scene.tree.root, 120, rng, base, start=s * 120, summaries=False, snap_base=snap_base)
        scene.tree.move_cursor(leaf)
        if s == 19:
            break
        edits = [{"op": "update", "card_id": f"card-{(s * 3 + j) % 100}", "title": f"Card {(s * 3 + j) % 100}",
                  "keys": [f"name{(s * 3 + j) % 100}"], "content": prose(rng, 60)} for j in range(3)]
        scene = end_scene(chron, scene.id, leaf, prose(rng, 150), "", wi_edits=edits)
        chron.current_scene = scene.id
    return chron


class FakeClient:
    def __init__(self, profile):
        self.profile = profile

    async def stream(self, endpoint, body):
        data = {"choices": [{"delta": {"content": "The bell rang over the harbor."}, "finish_reason": "stop"}]}
        yield StreamChunk(data=data, raw=json.dumps(data))

    async def list_models(self):
        return [ModelInfo("bench-7b", 32768)]

    def curl(self, endpoint, body):
        return "curl ..."

    async def aclose(self):
        pass


def timed(fn, repeat: int = 5) -> float:
    """Median seconds of `repeat` runs."""
    times = []
    for _ in range(repeat):
        t0 = time.perf_counter()
        fn()
        times.append(time.perf_counter() - t0)
    return statistics.median(times)


def ms(s: float) -> str:
    return f"{s * 1000:.0f} ms" if s >= 0.01 else f"{s * 1000:.1f} ms"


def mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", help="write the files here instead of a temporary folder")
    args = ap.parse_args()
    rng = random.Random(1128)
    rows: list[tuple[str, str, str]] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(args.keep or tmp)
        tales, chrons = JsonFileStore(root / "tales"), JsonFileStore(root / "chronicles", Chronicle.from_dict, "chronicle")

        t0 = time.perf_counter()
        tale = build_tale(rng)
        build_s = time.perf_counter() - t0
        n_nodes = len(tale.tree.nodes)
        tales.save("Bench tale", tale)
        size = (root / "tales" / "Bench tale.json").stat().st_size
        rows.append(("Tale", "nodes / path turns", f"{n_nodes} / {len(tale.tree.path())} (built in {build_s:.1f} s)"))
        rows.append(("Tale", "file size", mb(size)))
        rows.append(("Tale", "to_dict (encode deltas)", ms(timed(tale.to_dict))))
        rows.append(("Tale", "load (read + parse + decode)", ms(timed(lambda: tales.load("Bench tale")))))
        rows.append(("Tale", "save (to_dict + write)", ms(timed(lambda: tales.save("Bench tale", tale)))))

        # The session on the long tale: one Send (autosave included), the
        # prompt build behind the context meter, the state the page receives.
        session = Session([PROFILE], client_factory=FakeClient, store=tales)
        session.configure(model="bench-7b", context_size=32768, max_tokens=512)
        session.open_tale("Bench tale")

        async def send() -> None:
            async for _ in session.generate("send", "I ring the bell."):
                pass

        t0 = time.perf_counter()
        asyncio.run(send())
        rows.append(("Tale", "Send, whole action (prompt, fake reply, autosave)", ms(time.perf_counter() - t0)))
        rows.append(("Tale", "prompt build (context meter)", ms(timed(lambda: session.preview("I look around.")))))
        rows.append(("Tale", "view() (state for the page)", ms(timed(session.view))))
        rows.append(("Tale", "view() JSON size", mb(len(json.dumps(session.view(), ensure_ascii=False)))))
        texts = [(f"turn:{n.id}", n.content) for n in tale.tree.path()]
        rows.append(("Tale", "WI scan, 100 cards over the whole path",
                     ms(timed(lambda: trigger_world_info(tale.context.world_info, texts)))))
        rows.append(("Tale", "WI scan, 100 cards over the last 10 turns",
                     ms(timed(lambda: trigger_world_info(tale.context.world_info, texts[-10:])))))

        t0 = time.perf_counter()
        chron = build_chronicle(rng)
        build_s = time.perf_counter() - t0
        chrons.save("Bench chronicle", chron)
        csize = (root / "chronicles" / "Bench chronicle.json").stat().st_size
        turns = sum(len(s.tree.nodes) - 1 for s in chron.scenes.values())
        rows.append(("Chronicle", "scenes / turns", f"{len(chron.scenes)} / {turns} (built in {build_s:.1f} s)"))
        rows.append(("Chronicle", "file size", mb(csize)))
        rows.append(("Chronicle", "load", ms(timed(lambda: chrons.load("Bench chronicle")))))
        rows.append(("Chronicle", "save", ms(timed(lambda: chrons.save("Bench chronicle", chron)))))
        loaded = chrons.load("Bench chronicle")
        same = json.dumps(loaded.to_dict(), sort_keys=True) == json.dumps(chron.to_dict(), sort_keys=True)
        rows.append(("Chronicle", "load equals what was saved", "yes" if same else "NO"))
        loaded_tale = tales.load("Bench tale")
        same = json.dumps(loaded_tale.to_dict(), sort_keys=True) == json.dumps(session.tale.to_dict(), sort_keys=True)
        rows.append(("Tale", "load equals what was saved", "yes" if same else "NO"))

    print("| Document | Measure | Result |\n|---|---|---|")
    for r in rows:
        print(f"| {r[0]} | {r[1]} | {r[2]} |")


if __name__ == "__main__":
    main()
