"""The AI Dungeon-style script API (CLAUDE.md section 18).

    run_hook(engine, scripts, hook, text, world) -> HookOutcome

What a hook sees, as on AI Dungeon (checked against Inner-Self, Auto-Cards
and Toolbox on 2026-11-17; AI Dungeon's own documentation not consulted):

- `text`, `stop` (writable globals; the hook returns `{text, stop}` as the
  value of its last statement, `modifier(text);`).
- `state`: the script's own JSON data (each script has its own; they never
  see each other's), with `state.memory` present from the start;
  `state.message` is shown to the player.
- `storyCards`: `[{id, title, keys, entry, type, description, createdAt,
  updatedAt}]`, `keys` one comma-separated string. Scripts edit the cards in
  place and reorder the array; `addStoryCard(keys, entry, type, title,
  description)`, `removeStoryCard(index)`, `updateStoryCard(index, keys,
  entry, type)`.
- `history`: `[{text, type, rawText}]`, the story so far (`start` for the
  first turn, `story` for the player's, `continue` for the model's).
- `info`: `actionCount`, `characters`, and in the context hook only `maxChars`
  (the context budget in characters). AI Dungeon gives `maxChars` only there,
  and Inner-Self tells the hooks apart by it: given in the output hook, it
  runs its context code on the reply.
- `log()` / `console.*`.

The cards a hook leaves behind are compared with what it was given: the
result becomes the turn's ScriptSnapshot (the user's cards stay untouched;
the scripts' versions, removals and own cards go into the snapshot).
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

from .model import Script, ScriptSnapshot, Scripts, WorldInfoEntry, card_time, new_id
from .sandbox import RESULT, Limits, ScriptEngine, ScriptError
from .script_context import SECTION_NAMES, changed_sections
from .script_state import effective_world_info

HOOKS = ("input", "context", "output")
HISTORY_LIMIT = 100  # turns given to a hook (to verify against AI Dungeon)
CHARS_PER_TOKEN = 3.5

# Plain JS run before the library: the card functions work on the `storyCards`
# array the hook was given (the engine cannot call back into Python).
API_JS = r"""
var __cardSeq = 0;
function __now() { return new Date().toISOString(); }
function __newCardId() {
  __cardSeq += 1;
  return "s-" + Date.now().toString(36) + "-" + __cardSeq.toString(36) + "-" + Math.random().toString(36).slice(2, 8);
}
// options.returnCard: return the new card instead of the number of cards
// (Inner-Self relies on it; to verify against AI Dungeon's documentation).
function addStoryCard(keys, entry, type, title, description, options) {
  keys = String(keys ?? "");
  var now = __now();
  var card = {
    id: __newCardId(), title: String(title ?? keys), keys: keys, entry: String(entry ?? ""),
    type: String(type ?? ""), description: String(description ?? ""), createdAt: now, updatedAt: now
  };
  storyCards.push(card);
  return (options && typeof options === "object" && options.returnCard) ? card : storyCards.length;
}
function removeStoryCard(index) {
  if (typeof index !== "number" || index < 0 || index >= storyCards.length) {
    throw new RangeError("removeStoryCard: there is no story card at index " + index);
  }
  storyCards.splice(index, 1);
}
function updateStoryCard(index, keys, entry, type) {
  var card = storyCards[index];
  if (!card) throw new RangeError("updateStoryCard: there is no story card at index " + index);
  card.keys = String(keys ?? "");
  card.entry = String(entry ?? "");
  card.type = String(type ?? "");
  card.updatedAt = __now();
}
if (state === null || typeof state !== "object" || Array.isArray(state)) state = {};
if (state.memory === null || typeof state.memory !== "object") state.memory = {};
"""

FINISH = (
    "({ result: __completion, text: (typeof text === 'undefined' ? null : text), "
    "stop: (typeof stop === 'undefined' ? false : stop), state: state, storyCards: storyCards })"
)


# --------------------------------------------------------------------------- #
# Cards: World Info <-> AI Dungeon story cards
# --------------------------------------------------------------------------- #


def keys_to_text(keys: Sequence[str]) -> str:
    """["Tessa", "the deli"] -> "Tessa,the deli" (lossless with `keys_from_text`)."""
    return ",".join(keys)


def keys_from_text(text: str) -> list[str]:
    """Split on commas only, keeping spaces, so a script's own string comes back
    as it wrote it ("a, b" -> ["a", " b"] -> "a, b"). Matching ignores the spaces."""
    return text.split(",") if text else []


def to_card(entry: WorldInfoEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "title": entry.title,
        "keys": keys_to_text(entry.keys),
        "entry": entry.content,
        "type": entry.type,
        "description": entry.notes,
        "createdAt": entry.updated_at,
        "updatedAt": entry.updated_at,
    }


def from_card(card: Any, like: WorldInfoEntry | None) -> WorldInfoEntry:
    """A card a script left behind, as a World Info entry. `like`: the entry it
    was before (its always-on / enabled flags are not part of the script API)."""
    if not isinstance(card, dict):
        raise ValueError("a story card must be an object")

    def text(key: str) -> str:
        v = card.get(key)
        return "" if v is None else str(v)

    return WorldInfoEntry(
        id=text("id"),
        title=text("title"),
        keys=keys_from_text(text("keys")),
        content=text("entry"),
        type=text("type"),
        notes=text("description"),
        always_on=like.always_on if like else False,
        enabled=like.enabled if like else True,
        updated_at=text("updatedAt") or (like.updated_at if like else ""),
    )


def cards_snapshot(
    base: Sequence[WorldInfoEntry], before: Sequence[WorldInfoEntry], after: Any
) -> dict[str, WorldInfoEntry | None]:
    """The scripts' cards after a run, as a snapshot's `cards`.

    `base`: the user's entries; `before`: the cards the hook was given
    (effective); `after`: what the script left in `storyCards`. A user's card
    the script did not change (or changed back) needs nothing; one it changed
    is stored as the scripts' version; one it removed as None; its own cards
    are stored in the order the script left them.
    """
    if not isinstance(after, list):
        raise ValueError("storyCards must stay an array")
    base_by_id = {e.id: e for e in base}
    before_by_id = {e.id: e for e in before}
    now = card_time()
    cards: dict[str, WorldInfoEntry | None] = {}
    seen: set[str] = set()
    for card in after:
        cid = card.get("id") if isinstance(card, dict) else None
        cid = str(cid) if cid not in (None, "") else ""
        if not cid or cid in seen:
            card = {**card, "id": new_id()} if isinstance(card, dict) else card
            cid = card["id"] if isinstance(card, dict) else ""
        prev = before_by_id.get(cid)
        entry = from_card(card, prev or base_by_id.get(cid))
        seen.add(entry.id)
        if prev is not None and entry.same_card(prev):
            entry.updated_at = prev.updated_at
        elif prev is None or not entry.same_card(prev):
            entry.updated_at = now
        user = base_by_id.get(entry.id)
        if user is not None and entry.same_card(user):
            continue  # the user's card as it is
        cards[entry.id] = entry
    for cid in base_by_id:
        if cid not in seen:
            cards[cid] = None  # removed by the scripts
    return cards


# --------------------------------------------------------------------------- #
# Running a hook
# --------------------------------------------------------------------------- #


@dataclass
class HookWorld:
    """What a hook runs against."""

    snapshot: ScriptSnapshot  # the scripts' data at this point of the story
    base: list[WorldInfoEntry]  # the user's World Info
    history: list[dict[str, Any]]
    max_chars: int


@dataclass
class HookOutcome:
    hook: str
    text: str
    stop: bool
    snapshot: ScriptSnapshot  # the scripts' data after the hook
    logs: list[str] = field(default_factory=list)
    message: str | None = None  # state.message, when this run set a new one
    text_changed: bool = False
    duration_s: float = 0.0
    script_id: str = ""
    script: str = ""  # the script's name, for messages
    changed: list[str] = field(default_factory=list)  # context sections changed (context hook)

    def record(self) -> dict[str, Any]:
        """For the Inspector and the log."""
        r = {
            "hook": self.hook, "stop": self.stop, "text_changed": self.text_changed, "message": self.message,
            "logs": list(self.logs), "duration_s": round(self.duration_s, 4),
        }
        if self.script:
            r["script"] = self.script
            r["script_id"] = self.script_id
        if self.changed:
            r["changed"] = list(self.changed)
        return r


def history_for(turns: Sequence[Any], pending_user: str | None = None) -> list[dict[str, Any]]:
    """The story as AI Dungeon's `history`: the first turn is `start`, the
    player's turns `story`, the model's `continue`. Empty turns are left out."""
    out: list[dict[str, Any]] = []
    items = [(t.role, t.content) for t in turns if t.content.strip()]
    if pending_user is not None and pending_user.strip():
        items.append(("user", pending_user))
    for i, (role, content) in enumerate(items):
        kind = "start" if i == 0 else ("story" if role == "user" else "continue")
        out.append({"text": content, "type": kind, "rawText": content})
    return out[-HISTORY_LIMIT:]


def hook_inputs(script_id: str, hook: str, text: str, world: HookWorld) -> tuple[dict[str, Any], list[WorldInfoEntry]]:
    """The globals a hook of this script gets, and the cards it was given."""
    cards = effective_world_info(world.base, world.snapshot)
    state = copy.deepcopy(world.snapshot.state_of(script_id))
    if not world.history and "placeholders" not in state:
        # On the opening AI Dungeon gives the scenario's placeholder answers as
        # state.placeholders ([{question, answer}]); Toolbox reads them there.
        # None are kept here yet: an empty list (dropped again if left empty).
        state["placeholders"] = []
    inputs = {
        "text": text,
        "stop": False,
        "state": state,
        "storyCards": [to_card(c) for c in cards],
        "history": world.history,
        "info": {"actionCount": len(world.history), "characters": []},
    }
    if hook == "context":
        inputs["info"]["maxChars"] = world.max_chars
    return inputs, cards


def is_active(scripts: Scripts, hook: str) -> bool:
    """Does any script run this hook?"""
    return bool(scripts.active(hook))


def _outcome(script: Script, hook: str, text: str, world: HookWorld, given: list[WorldInfoEntry], value: Any,
             logs: list[str], duration: float, name: str) -> HookOutcome:
    part = f"{name} / {hook}" if name else hook
    if not isinstance(value, dict):
        raise ScriptError(part, RESULT, "the hook ended without data")
    result = value.get("result")
    new_text = value.get("text")
    stop = value.get("stop")
    if isinstance(result, dict):
        if "text" in result:
            new_text = result.get("text")
        if "stop" in result:
            stop = result.get("stop")
    if not isinstance(new_text, str):
        raise ScriptError(part, RESULT, "the hook must return { text } with text as a string", logs)
    state = value.get("state")
    if not isinstance(state, dict):
        raise ScriptError(part, RESULT, "state must stay an object", logs)
    before = world.snapshot.state_of(script.id)
    if not world.history and state.get("placeholders") == [] and "placeholders" not in before:
        del state["placeholders"]  # the empty list given on the opening, untouched: not worth keeping
    try:
        cards = cards_snapshot(world.base, given, value.get("storyCards"))
    except (ValueError, TypeError) as e:
        raise ScriptError(part, RESULT, str(e), logs) from None
    message = state.get("message")
    shown = str(message) if message not in (None, "") and message != before.get("message") else None
    states = {**copy.deepcopy(world.snapshot.states), script.id: state}
    return HookOutcome(
        hook=hook, text=new_text, stop=bool(stop), snapshot=ScriptSnapshot(states=states, cards=cards),
        logs=logs, message=shown, text_changed=new_text != text, duration_s=duration,
        script_id=script.id, script=name,
    )


def _parts(script: Script, hook: str, name: str) -> list[tuple[str, str]]:
    # The part names appear in error messages ("Toolbox / library: error: …").
    at = f"{name} / " if name else ""
    return [("api", API_JS), (f"{at}library", script.library), (f"{at}{hook}", getattr(script, hook))]


def run_hook(
    engine: ScriptEngine, script: Script, hook: str, text: str, world: HookWorld, limits: Limits = Limits(),
    name: str = "",
) -> HookOutcome:
    """Run one hook of one script (with its own time and memory limits).
    Raises ScriptError; never changes `world`."""
    if hook not in HOOKS:
        raise ValueError(f"unknown hook {hook!r}")
    inputs, given = hook_inputs(script.id, hook, text, world)
    t0 = time.perf_counter()
    r = engine.run(_parts(script, hook, name), inputs, FINISH, limits)
    return _outcome(script, hook, text, world, given, r.value, r.logs, time.perf_counter() - t0, name)


async def run_hook_async(
    engine: Any, script: Script, hook: str, text: str, world: HookWorld, limits: Limits = Limits(),
    name: str = "",
) -> HookOutcome:
    """The same without blocking the event loop (engines with `run_async`)."""
    if hook not in HOOKS:
        raise ValueError(f"unknown hook {hook!r}")
    inputs, given = hook_inputs(script.id, hook, text, world)
    t0 = time.perf_counter()
    if hasattr(engine, "run_async"):
        r = await engine.run_async(_parts(script, hook, name), inputs, FINISH, limits)
    else:
        r = engine.run(_parts(script, hook, name), inputs, FINISH, limits)
    return _outcome(script, hook, text, world, given, r.value, r.logs, time.perf_counter() - t0, name)


# --------------------------------------------------------------------------- #
# Several scripts: one after another
# --------------------------------------------------------------------------- #


@dataclass
class ChainOutcome:
    """One hook run through all the scripts that have it, in order: each gets
    the text, cards and stop of the one before it (and its own state)."""

    hook: str
    text: str
    stop: bool
    snapshot: ScriptSnapshot
    runs: list[HookOutcome] = field(default_factory=list)
    stopped_by: str | None = None  # the script whose `stop` ended the chain
    skipped: list[str] = field(default_factory=list)  # scripts not run because of it
    overlaps: list[str] = field(default_factory=list)  # "Toolbox and Inner-Self both changed …"
    overlap_keys: list[tuple[str, ...]] = field(default_factory=list)  # (script, script, what) per overlap
    card_by: dict[str, str] = field(default_factory=dict)  # card id -> first script that wrote it here

    @property
    def messages(self) -> list[str]:
        return [f"{r.script}: {r.message}" if r.script and len(self.runs) > 1 else r.message
                for r in self.runs if r.message]

    def records(self) -> list[dict[str, Any]]:
        out = [r.record() for r in self.runs]
        for name in self.skipped:
            out.append({"hook": self.hook, "script": name, "skipped": f"not run: {self.stopped_by} stopped the action"})
        return out


def _changed_cards(before: ScriptSnapshot, after: ScriptSnapshot) -> set[str]:
    ids = set(before.cards) | set(after.cards)
    dump = lambda c: None if c is None else {**c.to_dict(), "updated_at": ""}  # noqa: E731
    missing = object()
    return {cid for cid in ids
            if (dump(before.cards[cid]) if cid in before.cards else missing)
            != (dump(after.cards[cid]) if cid in after.cards else missing)}


def _overlaps(chain: ChainOutcome, base: list[WorldInfoEntry], touched_cards: dict[str, list[str]]) -> None:
    by_section: dict[str, list[str]] = {}
    for r in chain.runs:
        for sec in r.changed:
            by_section.setdefault(sec, []).append(r.script)
    titles = {e.id: e.title for e in base}
    titles.update({cid: c.title for cid, c in chain.snapshot.cards.items() if c is not None})
    found = [(names, SECTION_NAMES.get(sec, sec), f"context:{sec}") for sec, names in by_section.items()]
    found += [(names, f"the card “{(titles.get(cid) or 'untitled').replace(chr(10), ' ')}”", f"card:{cid}")
              for cid, names in touched_cards.items()]
    for names, what, key in found:
        names = list(dict.fromkeys(names))
        if len(names) > 1:
            chain.overlaps.append(f"{' and '.join(names)} both changed {what}")
            chain.overlap_keys.append((*names, key))
    # A script that rebuilt the whole context (Toolbox does) after another one
    # changed a part of it: that change may be gone (Toolbox, for one, keeps the
    # text before "Recent Story:" and rebuilds the story from `history`).
    for j, later in enumerate(chain.runs):
        if "whole" not in later.changed:
            continue
        for earlier in chain.runs[:j]:
            parts = [SECTION_NAMES.get(c, c) for c in earlier.changed if c != "whole"]
            if parts and earlier.script != later.script:
                chain.overlaps.append(
                    f"{later.script} rebuilt the whole context after {earlier.script} changed {' and '.join(parts)}: "
                    f"{earlier.script}'s change may be lost")
                chain.overlap_keys.append((earlier.script, later.script, "context:rebuilt"))


async def run_chain_async(
    engine: Any, scripts: Scripts, hook: str, text: str, world: HookWorld, limits: Limits = Limits()
) -> ChainOutcome:
    """Run a hook in every script that has it, in order. A `stop` ends the
    chain (later scripts would take the command for story text). A script
    error raises ScriptError with `.runs`: the records of the scripts before it."""
    active = scripts.active(hook)
    snap, cur = world.snapshot, text
    chain = ChainOutcome(hook=hook, text=text, stop=False, snapshot=snap)
    touched: dict[str, list[str]] = {}
    for i, script in enumerate(active):
        name = scripts.name_of(script.id)
        step = HookWorld(snap, world.base, world.history, world.max_chars)
        try:
            out = await run_hook_async(engine, script, hook, cur, step, limits, name=name)
        except ScriptError as e:
            e.runs = chain.records()  # type: ignore[attr-defined]
            raise
        if hook == "context":
            out.changed = sorted(changed_sections(cur, out.text))
        for cid in _changed_cards(snap, out.snapshot):
            touched.setdefault(cid, []).append(name)
            chain.card_by.setdefault(cid, name)
        chain.runs.append(out)
        snap, cur = out.snapshot, out.text
        if out.stop:
            chain.stop, chain.stopped_by = True, name
            chain.skipped = [scripts.name_of(s.id) for s in active[i + 1:]]
            break
    chain.text, chain.snapshot = cur, snap
    _overlaps(chain, world.base, touched)
    return chain
