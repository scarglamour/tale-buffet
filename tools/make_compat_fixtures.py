"""Make the frozen compatibility corpus for a format baseline (SPEC section 4.5).

    .venv\\Scripts\\python tools\\make_compat_fixtures.py            # writes tests/compat/<baseline>/
    .venv\\Scripts\\python tools\\make_compat_fixtures.py --out DIR  # somewhere else (to look at it)

Run once per format baseline (1.0: `tests/compat/1.0/`) and commit the folder:
it is never regenerated. A later format version runs this (updated for its
new fields) into a new folder and keeps the old ones; `tests/test_compat.py`
loads every folder.

The documents are written the way the app writes them: a session over a
fresh data folder, driven through its own methods with a stand-in model
(no network), then a few synthetic additions where a real run would need a
model or many hours (the script data across a keyframe, the import offer).
The content is small and made up. `expected.json` lists the facts each file
must still show when loaded; the test checks those, not the bytes.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from tale_buffet import formats  # noqa: E402
from tale_buffet.__main__ import start_session  # noqa: E402
from tale_buffet.client import ModelInfo, StreamChunk  # noqa: E402
from tale_buffet.config import ConnectionProfile, save_connections  # noqa: E402
from tale_buffet.model import ScriptSnapshot, WorldInfoEntry  # noqa: E402
from tale_buffet.paths import prepare, resolve_here  # noqa: E402

from compat_facts import chat_facts, chronicle_facts, tale_facts  # noqa: E402

BASELINE = "1.0"
NOTE = ("Frozen compatibility corpus of the 1.0 format baseline (SPEC section 4.5), made once by "
        "tools/make_compat_fixtures.py. Never regenerate or edit these files: every later Tale Buffet must load "
        "them. A new format baseline gets its own folder under tests/compat/.")


def chunk(content: str | None = None, reasoning: str | None = None, finish: str | None = None) -> StreamChunk:
    d: dict[str, Any] = {}
    if content is not None:
        d["content"] = content
    if reasoning is not None:
        d["reasoning"] = reasoning
    data = {"choices": [{"delta": d, "finish_reason": finish}]}
    return StreamChunk(data=data, raw=json.dumps(data))


class StandInClient:
    """Replies with the queued texts, in order (a plain "…" when none is queued)."""

    def __init__(self, profile: ConnectionProfile):
        self.profile = profile
        self.replies: list[list[StreamChunk]] = []

    def say(self, text: str, reasoning: str | None = None) -> None:
        self.replies.append(([chunk(reasoning=reasoning)] if reasoning else []) + [chunk(text, finish="stop")])

    async def stream(self, endpoint: str, body: dict[str, Any]):
        for c in self.replies.pop(0) if self.replies else [chunk("The night goes on.", finish="stop")]:
            yield c

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo("alpha-7b", 8192)]

    def curl(self, endpoint: str, body: dict[str, Any]) -> str:
        return "curl ..."

    async def aclose(self) -> None:
        pass


def gen(s: Any, action: str = "send", text: str = "", **kw: Any) -> list[dict[str, Any]]:
    async def collect() -> list[dict[str, Any]]:
        return [ev async for ev in s.generate(action, text, **kw)]

    events = asyncio.run(collect())
    done = events[-1]
    if done.get("status") != "completed":
        raise SystemExit(f"{action} did not complete: {done}")
    return events


# A script that keeps a counter and, on the third turn, adds a card of its own.
SCRIPT = {
    "library": "",
    "input": "const modifier = (text) => {\n  state.inputs = (state.inputs || 0) + 1;\n  return { text };\n};\nmodifier(text);\n",
    "context": "",
    "output": (
        "const modifier = (text) => {\n"
        "  state.turns = (state.turns || 0) + 1;\n"
        "  if (state.turns === 3) addStoryCard('lantern', 'A brass lantern that never goes out.', 'item', 'Lantern');\n"
        "  return { text };\n"
        "};\n"
        "modifier(text);\n"
    ),
}


def card(title: str, content: str, keys: list[str], **kw: Any) -> dict[str, Any]:
    return WorldInfoEntry(title=title, content=content, keys=keys, **kw).to_dict()


# --------------------------------------------------------------------------- #
# The tale
# --------------------------------------------------------------------------- #


def make_tale(s: Any, fake: StandInClient) -> None:
    s.new_tale("Compat tale")
    mara = card("Mara Quill", "Mara Quill, 29, a ferry keeper. Careful, dry humour.", ["Mara"])
    rule = card("The river rule", "No one crosses the river after dark.", [], always_on=True)
    old = card("Old map", "A map of the river before the flood.", ["map"], enabled=False, notes="kept for later")
    s.update_context({
        "instructions": "Write in past tense. Keep replies under 150 words.",
        "plot_essentials": "Mara owes the ferry guild a debt.",
        "summary": "Mara came back to the river town after five years away.",
        "authors_note": {"text": "[Tone: quiet, tense.]", "depth": 2, "enabled": True},
        "world_info": [mara, rule, old],
        "notes": "Tale notes for the user only.",
        "pov": {"mode": "third", "protagonist": {"name": "Mara Quill", "card_id": mara["id"]}},
    }, guard=s.view()["tale"]["guard"])
    s.package_from_code("Turn counter", SCRIPT, add_script=True, guard=s.view()["tale"]["guard"])

    fake.say("The ferry bell rang once.", reasoning="Open quietly.")
    gen(s, "send", "Mara walked down to the dock.")
    fake.say("A stranger waited by the rope.")
    gen(s, "retry")  # a second version of the reply
    fake.say("Fog rolled over the water.")
    gen(s, "send", "She looked across the river.", direction="Describe the weather.")
    fake.say("The stranger asked for a crossing.")
    gen(s, "send", "Mara asked who was there.")
    fake.say("He said his name was Ilo.")
    gen(s, "send", "She waited.")

    tale = s.tale
    path = tale.tree.path()
    # A second version of a user turn (as an edit and resend makes): a sibling of the third input.
    user = path[4]
    tale.tree.add_sibling(user.id, "Mara called out into the fog.", origin="input")
    tale.tree.select_sibling(user.id, 0)
    s._tale_changed()

    # A summary of the first turns, in the summary layer, with card edits and a Plot Essentials change.
    end = tale.tree.path()[3].id
    info = s.summarize_info(end)
    s.accept_summary(info["first"], end, "Mara reached the dock; a stranger waited in the fog.",
                     [{"kind": "new", "title": "Ilo", "keys": ["Ilo"], "content": "Ilo, a stranger who wants to cross."},
                      {"kind": "changed", "title": "The river rule", "keys": [], "card_id": rule["id"],
                       "content": "No one crosses the river after dark, except for a price."}],
                     plot_essentials="Mara owes the ferry guild a debt. A stranger wants to cross.",
                     guard=s.view()["tale"]["guard"])

    # A named branch forked at an earlier turn, with a turn of its own.
    fork = tale.tree.path()[5].id
    s.new_branch("Across", fork)
    fake.say("They pushed off into the dark.")
    gen(s, "send", "Mara untied the rope.")
    across = tale.tree.active_branch
    main = next(b["id"] for b in tale.tree.branches if b["name"] == "Main")
    s.switch_branch(main)

    # Many turns with script data, so the file holds deltas across a keyframe (section 18).
    for i in range(28):
        fake.say(f"The river rolled on ({i + 1}).")
        gen(s, "send", f"Mara watched the water ({i + 1}).")
    snaps = [n for n in tale.tree.path() if n.script is not None]
    if len(snaps) < 52:
        raise SystemExit(f"only {len(snaps)} turns with script data: the keyframe is not crossed")

    s.set_preset_override(None)
    tale.import_pov_offer = True  # as an AI Dungeon import leaves it (cleared by the next turn)
    s._tale_changed()
    s.switch_branch(across)
    s.switch_branch(main)


# --------------------------------------------------------------------------- #
# The chronicle
# --------------------------------------------------------------------------- #


END = ("## Summary\nMara agreed to take Ilo across at dawn.\n\n"
       "## World Info changes\n- Ilo: a stranger who paid in old coins")


def make_chronicle(s: Any, fake: StandInClient) -> dict[str, Any]:
    s.new_chronicle("Compat chronicle")
    c = s.chronicle
    guard = lambda: s.view()["chronicle"]["guard"]  # noqa: E731
    s.update_chronicle(instructions="Write in past tense.", notes="Chronicle notes.", guard=guard())
    first = s.scene
    mara = card("Mara Quill", "Mara Quill, a ferry keeper.", ["Mara"])
    s.update_scene(first.id, mode="player", context={
        "plot_essentials": "Mara owes the ferry guild a debt.",
        "summary": "The river town, late autumn.",
        "authors_note": {"text": "[Tone: quiet.]", "depth": 1, "enabled": True},
        "world_info": [mara, card("Ferry", "A flat ferry on a rope.", ["ferry"], always_on=True)],
        "pov": {"mode": "second", "protagonist": {"name": "Mara Quill", "card_id": mara["id"]}},
    }, guard=guard())
    fake.say("Start at the dock. Then the stranger. Then the bargain.")
    gen(s, "send", "How should the first scene go?")
    s.set_scene_outline(first.id, text="- Mara opens the dock\n- A stranger arrives\n- They strike a bargain",
                        guard=guard())
    s.set_scene_tab("play")
    fake.say("The dock creaked under her boots.")
    gen(s, "send", "Mara opened the dock.")
    s.mark_beat(first.id, 1, "done", guard=guard())
    fake.say("A man in a grey coat waited.")
    gen(s, "send", "She looked up.")
    s.mark_beat(first.id, 2, "done", guard=guard())
    leaf = first.tree.cursor
    fake.say(END)
    gen(s, "end_scene")
    second_id = s.accept_end_scene(first.id, leaf, "Mara agreed to take Ilo across at dawn.", "",
                                   "Dawn crossing",
                                   wi_edits=[{"kind": "new", "title": "Ilo", "keys": ["Ilo"],
                                              "content": "A stranger who paid in old coins."}], guard=guard())
    # Redo summary of an ending that has a next scene: a new version and a new next scene from it.
    third_id = s.accept_redo_summary(first.id, leaf, "At dusk Mara agreed to take Ilo across at dawn.", "",
                                     [], "Dawn crossing (redone)", guard=guard())
    # The second scene (from the first version): Co-author mode, played and ended twice.
    s.open_scene(second_id)
    second = s.scene
    s.update_scene(second_id, mode="coauthor", guard=guard())
    s.set_scene_outline(second_id, text="- They cross\n- The fog lifts", guard=guard())
    s.set_scene_tab("play")
    fake.say("The rope hummed as they crossed.")
    gen(s, "send", "They pushed off.")
    fake.say("Halfway over, the fog lifted.")
    gen(s, "send", "")
    s.mark_beat(second_id, 1, "done", guard=guard())
    end_a = second.tree.cursor
    fake.say(END)
    gen(s, "end_scene")
    fourth_id = s.accept_end_scene(second_id, end_a, "They crossed; the fog lifted.", "", "Far shore", guard=guard())
    # A branch forked past that ending, with a second ending of its own.
    s.open_scene(second_id)
    s.new_branch("Turn back", end_a)
    fake.say("Mara turned the ferry around.")
    gen(s, "send", "Mara changed her mind.")
    end_b = second.tree.cursor
    fake.say(END)
    gen(s, "end_scene")
    s.accept_end_scene(second_id, end_b, "Mara turned back; Ilo was furious.", "", "Back at the dock", guard=guard())
    s.open_scene(third_id)
    s.set_scene_tab("plan")
    s.open_scene(fourth_id)
    return {"first": first.id, "second": second_id, "third": third_id}


# --------------------------------------------------------------------------- #
# Chats, settings, presets, config, package manifests
# --------------------------------------------------------------------------- #


def make_chats(s: Any, fake: StandInClient, tale_name: str, chron: dict[str, Any]) -> dict[str, str]:
    names = {}
    s.new_chat(attach=False)
    fake.say("A ferry keeper is a good start.")
    gen(s, "send", "Who should my protagonist be?")
    names["plain"] = s.chat_id
    s.open_tale(tale_name)
    s.new_chat(attach=True)
    fake.say("Ilo wants to cross because he owes someone.")
    gen(s, "send", "Why does Ilo want to cross?")
    names["tale"] = s.chat_id
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": s.chronicle_name, "scene": chron["first"]},
                  guard=s.view()["chat"]["guard"])
    fake.say("The first scene sets up the debt.")
    gen(s, "send", "What does the first scene set up?")
    names["chronicle_fixed"] = s.chat_id
    s.new_chat(attach=False)
    s.update_chat(attached={"kind": "chronicle", "name": s.chronicle_name, "scene": None},
                  reference={"transcript_scope": "chain"}, guard=s.view()["chat"]["guard"])
    fake.say("Far shore follows the crossing.")
    gen(s, "send", "Where are we now?")
    names["chronicle_following"] = s.chat_id
    s.open_tale(tale_name)
    s.view_mode = "story"
    s.open_creator("tale")
    fake.say("Add a rival ferry keeper.")
    gen(s, "send", "What would make this tale better?")
    names["creator"] = s.chat_id
    return names


SETTINGS = {  # one changed value in each tab (section 21)
    "new_tale_an_depth": 3,
    "continuity_turns": 6,
    "request.end_scene.thinking": "off",
    "label_world_info": "World notes",
    "log_keep_days": 14,
}


def make_preset(s: Any) -> dict[str, Any]:
    base = s.presets.get("gemma-4")
    if base is None:
        raise SystemExit("the built-in preset gemma-4 is missing")
    p = json.loads(json.dumps(base))
    p["notes"] = "Edited for the compatibility corpus."
    p["sampling"] = {**p.get("sampling", {}), "temperature": 0.9}
    s.save_preset(p, replace_id="gemma-4")  # an edited built-in: based_on_builtin
    mine = {"id": "compat-mine", "match": ["compat-model"], "notes": "A preset of the user's.",
            "status": "verified", "verified_on": "2026-12-04", "sampling": {"temperature": 0.7, "min_p": 0.05},
            "reasoning": {"supported": False}, "text_mode": None, "chat_mode": {}}
    s.save_preset(mine)
    return {"edited": "gemma-4", "mine": "compat-mine"}


# --------------------------------------------------------------------------- #


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", type=Path, default=ROOT / "tests" / "compat" / BASELINE)
    args = ap.parse_args()
    out: Path = args.out
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} exists and is not empty: the corpus is frozen, never regenerated "
                         "(choose another --out to look at a new run)")

    with tempfile.TemporaryDirectory() as tmp:
        data = Path(tmp) / "data"
        paths = resolve_here(data)
        prepare(paths)
        profile = ConnectionProfile("local", "Local", "http://localhost:5001/v1")
        other = ConnectionProfile("remote", "Remote", "https://example.invalid/v1", "REMOTE_API_KEY",
                                  thinking_style="openrouter", text_mode_allowed=False)
        save_connections(paths.config, [profile, other])
        fake = StandInClient(profile)
        s = start_session(paths, client_factory=lambda p: fake)
        s.configure(connection="local", model="alpha-7b")

        make_tale(s, fake)
        tale_name = s.tale_name
        facts: dict[str, Any] = {"_note": NOTE, "baseline": BASELINE, "formats": dict(formats.CURRENT)}
        facts["tale"] = tale_facts(s.tale)
        chron = make_chronicle(s, fake)
        chron_name = s.chronicle_name
        facts["chronicle"] = chronicle_facts(s.chronicle)
        chats = make_chats(s, fake, tale_name, chron)
        facts["chats"] = {}
        for kind, cid in chats.items():
            s.open_chat(cid)
            facts["chats"][f"chat-{kind.replace('_', '-')}.json"] = chat_facts(s.chat)
        for key, value in SETTINGS.items():
            s.set_setting(key, value)
        facts["settings"] = dict(SETTINGS)
        presets = make_preset(s)
        package = s.tale.scripts.items[0].package
        s.install_builtin("inner-self-scarglamour", "76cf6d0c8c2080a706f90450630c0ae5b532b9e5")

        out.mkdir(parents=True, exist_ok=True)

        def copy(src: Path, name: str) -> None:
            shutil.copyfile(src, out / name)

        copy(paths.tales / f"{tale_name}.json", "tale.json")
        copy(paths.chronicles / f"{chron_name}.json", "chronicle.json")
        for kind, cid in chats.items():
            copy(paths.chats / f"{cid}.json", f"chat-{kind.replace('_', '-')}.json")
        library = s.export_library()
        library.pop("warnings", None)
        (out / "library.json").write_text(json.dumps(library, ensure_ascii=False, indent=1), encoding="utf-8")
        copy(paths.settings, "settings.json")
        copy(paths.presets / "gemma-4.json", "preset-edited.json")
        copy(paths.presets / "compat-mine.json", "preset.json")
        copy(paths.config, "config.json")
        copy(paths.root / "tale-buffet-data.json", "tale-buffet-data.json")
        manifests = {}
        for m in s.packages.list():
            manifests[m.kind if m.id != "inner-self-scarglamour" else "builtin"] = m
        for kind, m in manifests.items():
            copy(m.dir / "package.json", f"package-{kind}.json")
        # A git and a local package as installs record them (no network: written from the snapshot's manifest).
        snap = json.loads((manifests["snapshot"].dir / "package.json").read_text(encoding="utf-8"))
        git = {**snap, "id": "compat-git", "name": "Compat git package",
               "source": {"type": "git", "url": "https://github.com/example/compat-script", "ref": "main",
                          "commit": "0123456789abcdef0123456789abcdef01234567"},
               "hooks": {"output": {"file": "src/output.js"}}, "author": "example"}
        local = {**snap, "id": "compat-local", "name": "Compat local package",
                 "source": {"type": "local", "path": "C:/scripts/compat-script", "ref": "HEAD",
                            "commit": "89abcdef0123456789abcdef0123456789abcdef"},
                 "hooks": {"output": {"file": "output.js"}}}
        for name, d in (("package-git.json", git), ("package-local.json", local)):
            (out / name).write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
        facts["library"] = {"tales": sorted(library["tales"]), "chronicles": sorted(library["chronicles"]),
                            "chats": len(library["chats"])}
        facts["files"] = {
            "tale": "tale.json", "chronicle": "chronicle.json", "library": "library.json",
            "settings": "settings.json", "preset": ["preset.json", "preset-edited.json"], "config": "config.json",
            "data_folder": "tale-buffet-data.json",
            "chat": [f"chat-{k.replace('_', '-')}.json" for k in chats],
            "package": sorted(p.name for p in out.glob("package-*.json")),
        }
        facts["presets"] = presets
        facts["package_ref"] = package.to_dict() if package else None
        facts["config"] = {"connections": ["local", "remote"]}
        (out / "expected.json").write_text(json.dumps(facts, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"Wrote the {BASELINE} corpus to {out}")


if __name__ == "__main__":
    main()
