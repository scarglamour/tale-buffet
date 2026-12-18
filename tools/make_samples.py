"""Build the *Still Water* samples (docs/SPEC.md section 22) from the field
guide's examples and the texts below:

    samples/still-water.tale.json
    samples/still-water.chronicle.json

Run from the repo root after a change to the guide's examples or to the file
formats: `.venv\\Scripts\\python tools/make_samples.py`. The output is
deterministic (fixed ids and times), so an unchanged run rewrites identical
files; `--check` only reports whether the files are up to date.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tale_buffet.chronicle import new_chronicle  # noqa: E402
from tale_buffet.guide import GUIDE_PATH, load_guide  # noqa: E402
from tale_buffet.model import AuthorsNote, Context, WorldInfoEntry  # noqa: E402
from tale_buffet.pov import Pov  # noqa: E402
from tale_buffet.tale import Tale  # noqa: E402
from tale_buffet.tree import TurnTree  # noqa: E402

SAMPLES = ROOT / "samples"
TALE_FILE = SAMPLES / "still-water.tale.json"
CHRONICLE_FILE = SAMPLES / "still-water.chronicle.json"
TITLE = "Still Water"
CREATED = "2026-12-03T00:00:00+00:00"
CARD_TIME = "2026-12-03T00:00:00.000Z"
NS = uuid.UUID("6f1f5c8e-2b6a-4d8e-9a57-5d0c7a2e4b11")  # card ids: uuid5 of the title

# Cards written for the samples (the guide has no example of these four).
EXTRA_CARDS = [
    ("Lydia Cooper", ["Lydia", "Cooper"],
     "Lydia Cooper, late 50s, chairs the Bridgeburn council and the Historical Society: gracious, precise, never "
     "raises her voice, always has the right document at hand. Narrator only: she was the driver who killed Sarah "
     "Mason in 1994. She pushes the draining so her contractor can clear the north cove first. Under pressure she "
     "turns charming and procedural, offers help through \"proper channels\", and quietly makes sure Sheriff Lowry "
     "knows whom Bethany has talked to."),
    ("The Bridgeburn council", ["council", "town hall"],
     "Five members, chaired by Lydia Cooper, meeting Thursday evenings at the town hall. They voted three to two to "
     "drain the lake for a lakeside development; the vote becomes final at the next meeting. Meetings are public, and "
     "residents may speak."),
    ("Walter's letter", ["letter"],
     "A single folded page in Walter Harper's careful handwriting, addressed to Bethany: he asks her not to let the "
     "town drain the lake until the state police have seen what lies under the north cove, and says he is sorry it "
     "has to be her."),
    ("Harper's Diner", ["diner", "Harper's"],
     "A narrow diner on Main Street with a counter, six booths and a bell over the door that rings flat. Walter "
     "opened it; Clem runs it now. Locals come for coffee and gossip; the sheriff has his own stool at the end of "
     "the counter."),
]
# The guide's cards, in the samples' order; the first three are pinned.
GUIDE_CARDS = ["The truth (narrator only)", "Bethany Harper", "The Keeping", "Clementine Harper",
               "Sheriff Scott Lowry", "The north cove", "Sarah's bracelet"]
PINNED = {"The truth (narrator only)", "Bethany Harper", "The Keeping"}

TALE_FIRST_TURN = (
    "Morning light came flat across the lake and through the diner's front window. The letter lay on the counter "
    "between Bethany's hands, the paper still crisp, the ink unblurred. Clem set a cup of coffee beside it without "
    "being asked, then saw the handwriting and went very still. \"Where did you get that?\""
)
SCENE_TITLE = "Homecoming"
SCENE_PLOT_ESSENTIALS = "\n".join([
    "Bethany Harper has returned to Bridgeburn, the lake town she left twelve years ago, for the funeral of her "
    "father Walter, who drowned in Bridgeburn Lake. Her sister Clementine runs the family diner.",
    "The council, chaired by Lydia Cooper, has voted to drain the lake for a development; the vote becomes final at "
    "the next meeting.",
    "Bethany means to bury her father and leave.",
])
SCENE_OUTLINE = [
    "Bethany arrives at Harper's Diner; Clem keeps her at arm's length.",
    "At the funeral, Sheriff Lowry is kind, and a little too attentive to who Bethany talks to.",
    "Lydia Cooper offers condolences and mentions the council's vote to drain the lake.",
    "At dawn the next morning, Bethany finds Walter's letter, dry, below the old boathouse.",
]


# --------------------------------------------------------------------------- #
# The guide's examples
# --------------------------------------------------------------------------- #

_FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.M | re.S)


def fences(section_text: str) -> list[tuple[str, str]]:
    """(the paragraph before it, its text) for each fenced block of a section."""
    out = []
    for m in _FENCE.finditer(section_text):
        before = section_text[: m.start()].rstrip().rsplit("\n\n", 1)[-1].strip()
        out.append((before, m.group(1).strip()))
    return out


def section(title: str) -> str:
    guide = load_guide(GUIDE_PATH)
    if guide.note:
        raise SystemExit(guide.note)
    for s in guide.sections:
        if s.title == title:
            return s.text
    raise SystemExit(f"the field guide has no section {title!r}")


def example(title: str, label_start: str, n: int = 0) -> str:
    """The `n`-th fenced block of the section whose label starts with `label_start`."""
    found = [text for before, text in fences(section(title)) if before.startswith(label_start)]
    if len(found) <= n:
        raise SystemExit(f"no example {label_start!r} in the guide's section {title!r}")
    return found[n]


def guide_cards() -> dict[str, tuple[list[str], str]]:
    """The guide's Lore (World Info) examples: title -> (keys, entry)."""
    cards = {}
    for _, text in fences(section("Lore")):
        first, _, body = text.partition("\n")
        m = re.match(r"Title:\s*(.+?)(?:\s{2,}Keys:\s*(.+))?$", first.strip())
        if not m:
            continue
        keys = [k.strip() for k in (m.group(2) or "").split(",") if k.strip()]
        cards[m.group(1).strip()] = (keys, body.strip())
    return cards


def chronicle_instructions(text: str) -> str:
    """The AI Instructions with the two cut rules replaced by the chronicle line the guide gives."""
    m = re.search(r"Replace the two cut rules with: \"(.+?)\"", section("AI Instructions"))
    if not m:
        raise SystemExit("the guide's chronicle line for the AI Instructions was not found")
    lines = text.split("\n")
    cuts = [i for i, line in enumerate(lines) if line.startswith(("- When a scene has changed", "- Cuts pass time"))]
    if len(cuts) != 2:
        raise SystemExit("the two cut rules were not found in the AI Instructions example")
    lines[cuts[0]] = f"- {m.group(1)}"
    del lines[cuts[1]]
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# The samples
# --------------------------------------------------------------------------- #

def counter(prefix: str):
    n = itertools.count(1)
    return lambda: f"{prefix}{next(n):03d}"


def cards() -> list[WorldInfoEntry]:
    found = guide_cards()
    out = []
    for title in GUIDE_CARDS:
        if title not in found:
            raise SystemExit(f"the guide has no card example {title!r}")
        keys, content = found[title]
        out.append(WorldInfoEntry(id=str(uuid.uuid5(NS, title)), title=title, keys=keys, content=content,
                                  always_on=title in PINNED, updated_at=CARD_TIME))
    for title, keys, content in EXTRA_CARDS:
        out.append(WorldInfoEntry(id=str(uuid.uuid5(NS, title)), title=title, keys=keys, content=content,
                                  updated_at=CARD_TIME))
    return out


def pov(world_info: list[WorldInfoEntry]) -> Pov:
    beth = next(c for c in world_info if c.title == "Bethany Harper")
    return Pov(mode="third", name=beth.title, card_id=beth.id)


def make_tale() -> dict:
    world_info = cards()
    tale = Tale(title=TITLE, context=Context(
        instructions=example("AI Instructions", "**Example (good)**"),
        plot_essentials=example("Plot Essentials", "**Example (good)**"),
        summary=example("Opening summary", "**Example: an opening text"),
        authors_note=AuthorsNote(text=example("Author's Note", "At the start")),
        world_info=world_info, pov=pov(world_info)),
        tree=TurnTree(id_factory=counter("t"), clock=lambda: CREATED))
    tale.tree.append("assistant", TALE_FIRST_TURN, origin="input")
    return tale.to_dict()


def make_chronicle() -> dict:
    ids = counter("c")
    chron = new_chronicle(TITLE, id_factory=ids, clock=lambda: CREATED)
    chron.instructions = chronicle_instructions(example("AI Instructions", "**Example (good)**"))
    scene = chron.current
    scene.title = SCENE_TITLE
    scene.mode = "player"
    scene.tab = "play"
    world_info = cards()
    ctx = scene.context
    ctx.plot_essentials = SCENE_PLOT_ESSENTIALS
    ctx.authors_note = AuthorsNote(text=example("Author's Note", "At the start"))
    ctx.world_info = world_info
    ctx.pov = pov(world_info)
    ctx.outline = [{"text": t, "status": "pending"} for t in SCENE_OUTLINE]
    scene.tree.append("assistant", example("Opening summary", "**Example: a first turn"), origin="input")
    return chron.to_dict()


def render(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="report whether the files are up to date; write nothing")
    args = ap.parse_args()
    outputs = {TALE_FILE: render(make_tale()), CHRONICLE_FILE: render(make_chronicle())}
    stale = [p for p, text in outputs.items() if not p.exists() or p.read_text(encoding="utf-8") != text]
    if args.check:
        for p in stale:
            print(f"out of date: {p.relative_to(ROOT)}")
        return 1 if stale else 0
    SAMPLES.mkdir(exist_ok=True)
    for p, text in outputs.items():
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        print(f"{'wrote' if p in stale else 'unchanged'}: {p.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
