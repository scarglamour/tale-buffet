#!/usr/bin/env python3
"""
aid2kobold.py - convert an AI Dungeon adventure to a KoboldAI Lite story save.

Input:  a HAR capture of the adventure page loading (Firefox/Chrome DevTools
        -> Network -> Save All As HAR), OR a raw GetGameplayAdventure JSON dump.
Output: a Kobold Lite story .json, plus (optionally) the raw adventure payload
        as a fixture for later re-runs.

Usage:
    python aid2kobold.py capture.har -o story.json
    python aid2kobold.py capture.har -o story.json --dump-raw adventure_raw.json
    python aid2kobold.py adventure_raw.json -o story.json --include-memories
    python aid2kobold.py capture.har -o story.aid.json --format full
"""
import argparse
import base64
import json
import sys
from datetime import datetime, timezone

TARGET_OP = "GetGameplayAdventure"


# --------------------------------------------------------------------------
# Stage 1: extraction (HAR -> raw adventure object)
# --------------------------------------------------------------------------

def _as_list(x):
    return x if isinstance(x, list) else [x]


def _response_text(entry):
    content = entry.get("response", {}).get("content", {})
    text = content.get("text", "") or ""
    if content.get("encoding") == "base64" and text:
        text = base64.b64decode(text).decode("utf-8")
    return text


def extract_from_har(har):
    """Find the GetGameplayAdventure operation in a HAR and return its
    `adventure` object. AID's client batches GraphQL ops: the request body is
    a JSON array of {operationName, variables, query} and the response is an
    array of {data} in the same order, so we pair them up by index."""
    for entry in har["log"]["entries"]:
        req = entry.get("request", {})
        if req.get("method") != "POST" or "graphql" not in req.get("url", ""):
            continue
        body = (req.get("postData") or {}).get("text")
        if not body:
            continue
        try:
            ops = _as_list(json.loads(body))
            results = _as_list(json.loads(_response_text(entry)))
        except (json.JSONDecodeError, ValueError):
            continue
        for op, res in zip(ops, results):
            if op.get("operationName") == TARGET_OP:
                adv = (res.get("data") or {}).get("adventure")
                if adv:
                    return adv
    raise SystemExit(f"No {TARGET_OP} response with data found in HAR.")


def load_adventure(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if "log" in data:                      # HAR
        return extract_from_har(data)
    if "actionWindow" in data:             # raw adventure object
        return data
    if "data" in data:                     # raw {data:{adventure:...}}
        return data["data"]["adventure"]
    raise SystemExit("Unrecognised input format.")


# --------------------------------------------------------------------------
# Stage 2: conversion (raw adventure -> Kobold Lite story)
# --------------------------------------------------------------------------

def live_actions(adv):
    """The canonical timeline: drop undone (retried-away) and deleted actions,
    order by numeric id. Undone actions are interleaved with live ones in the
    window, so this filter is what turns the retry log into the story."""
    acts = [a for a in adv.get("actionWindow", [])
            if a.get("undoneAt") is None and a.get("deletedAt") is None]
    acts.sort(key=lambda a: int(a["id"]))
    return acts


def ai_instructions(adv):
    """AID keeps AI Instructions under state.instructions as {type, <type>: text}
    (here {"type": "scenario", "scenario": "..."}); the top-level
    adventure.instructions was null. Take whichever text the type points at,
    falling back to any string value."""
    instr = (adv.get("state") or {}).get("instructions") or adv.get("instructions")
    if not instr:
        return ""
    if isinstance(instr, str):
        return instr
    kind = instr.get("type")
    if kind and isinstance(instr.get(kind), str):
        return instr[kind]
    return "\n".join(v for k, v in instr.items() if k != "type" and isinstance(v, str))


def build_memory(adv, include_memories):
    state = adv.get("state") or {}
    parts = []
    instr = ai_instructions(adv).strip()
    if instr:
        parts.append(instr)
    pe = (adv.get("memory") or "").strip()
    if pe:
        parts.append(pe)
    summary = (state.get("storySummary") or "").strip()
    if summary:
        parts.append(summary)
    if include_memories:
        mems = [m["text"].strip() for m in state.get("memories") or [] if m.get("text")]
        if mems:
            parts.append("\n".join(mems))
    return "\n\n".join(parts)


def build_worldinfo(adv):
    cards = ((adv.get("storyCardSnapshot") or {}).get("storyCards")) or []
    wi = []
    for c in cards:
        if c.get("deletedAt"):
            continue
        title = (c.get("title") or "").strip()
        ctype = (c.get("type") or "").strip()
        label = f"[{ctype}] {title}".strip() if ctype else title
        notes = (c.get("description") or "").strip()   # card "Notes" field
        keys = ",".join(k.strip() for k in (c.get("keys") or "").split(",") if k.strip())
        wi.append({
            "key": keys,
            "keysecondary": "",
            "keyanti": "",
            "content": c.get("value") or "",
            "comment": f"{label}\n{notes}" if notes else label,
            "folder": None,
            "selective": False,
            "constant": bool(c.get("isPinned")),
            "probability": "100",
            "wigroup": "",
            "widisabled": False,
        })
    return wi


def build_notes(adv):
    """Kobold's personal notes are never sent to the model - a home for AID
    fields that are metadata rather than context."""
    state = adv.get("state") or {}
    fields = [
        ("AID adventure", adv.get("title")),
        ("Description", adv.get("description")),
        ("Image style", state.get("imageStyle")),
        ("Story card generation instructions", state.get("storyCardInstructions")),
        ("Story card generation info", state.get("storyCardStoryInformation")),
    ]
    return "\n\n".join(f"{k}:\n{v.strip()}" for k, v in fields
                        if isinstance(v, str) and v.strip())


def convert(adv, include_memories=False, split_opening=False):
    acts = live_actions(adv)
    if not acts:
        raise SystemExit("No live actions found.")
    if acts[0].get("type") == "start":
        prompt, actions = acts[0]["text"], [a["text"] for a in acts[1:]]
    else:
        prompt, actions = "", [a["text"] for a in acts]
    if split_opening and prompt:
        # AID stores the whole opening as one `start` action; optionally break
        # it into prompt (first paragraph) + one action per later paragraph.
        paras = [p for p in prompt.split("\n\n") if p.strip()]
        prompt, actions = paras[0], ["\n\n" + p for p in paras[1:]] + actions
    # Field names/types below mirror a real Lite save. savedsettings and
    # savedaestheticsettings are deliberately omitted so that loading the
    # story leaves the user's own Lite settings (endpoint, samplers) alone.
    return {
        "gamestarted": True,
        "prompt": prompt,
        "memory": build_memory(adv, include_memories),
        "authorsnote": adv.get("authorsNote") or "",
        "anotetemplate": "[Author's note: <|>]",
        "actions": actions,
        "actions_metadata": {str(i): {"Selected Text": "", "Alternative Text": []}
                             for i in range(len(actions))},
        "worldinfo": build_worldinfo(adv),
        "wifolders_d": {},
        "wifolders_l": [],
        "completed_imgs_meta": {},
        "anotestr": "320",
        "wisearchdepth": "0",
        "wiinsertlocation": "0",
        "personal_notes": build_notes(adv),
        "newlineaftermemory": True,
        "altbranches": [],
    }


# --------------------------------------------------------------------------
# Full export: lossless JSON for a custom frontend
#
# Every field AID returns is kept. Known fields get stable names; anything not
# explicitly mapped lands in an `extra` object next to where it came from, so
# new AID fields are carried along without code changes. The only thing
# removed is GraphQL's `__typename` bookkeeping. Mirrors convertFull() in the
# userscript - keep the two in sync.
# --------------------------------------------------------------------------

FULL_FORMAT = "aid-adventure-export"
FULL_VERSION = 1

ADV_KEYS = ["id", "shortId", "publicId", "shortCode", "scenarioId", "title",
            "description", "contentType", "contentRating", "nsfw", "thirdPerson", "tags",
            "image", "createdAt", "editedAt", "actionCount", "memory", "authorsNote",
            "instructions", "state", "gameState", "storyCardSnapshot", "actionWindow",
            "allPlayers"]
STATE_KEYS = ["instructions", "storySummary", "imageStyle", "storyCardInstructions",
              "storyCardStoryInformation", "memories"]
CARD_KEYS = ["id", "title", "type", "keys", "value", "description", "isPinned",
             "isSpoiler", "showInStoryCards", "useForCharacterCreation", "updatedAt",
             "deletedAt"]
ACTION_KEYS = ["id", "type", "text", "createdAt", "updatedAt", "undoneAt", "deletedAt",
               "imageUrl", "imageText"]
PLAYER_KEYS = ["id", "userId", "characterName", "createdAt", "deletedAt"]
MEMORY_KEYS = ["text", "actionIds"]


def clean(o):
    if isinstance(o, list):
        return [clean(v) for v in o]
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items() if k != "__typename"}
    return o


def rest(obj, used):
    """Leftover fields of `obj` not in `used`; None (= omitted) when none."""
    if not isinstance(obj, dict):
        return None
    out = {k: clean(v) for k, v in obj.items() if k not in used and k != "__typename"}
    return out or None


def with_extra(d, extra):
    if extra is not None:
        d["extra"] = extra
    return d


def map_action(a, discarded):
    o = {"id": a.get("id"), "type": a.get("type"), "text": a.get("text"),
         "createdAt": a.get("createdAt"), "updatedAt": a.get("updatedAt"),
         "imageUrl": a.get("imageUrl"), "imageText": a.get("imageText")}
    if discarded:
        o["undoneAt"] = a.get("undoneAt")
        o["deletedAt"] = a.get("deletedAt")
    return with_extra(o, rest(a, ACTION_KEYS))


def convert_full(adv):
    state = adv.get("state") or {}
    game_state = adv.get("gameState") or {}
    snap = adv.get("storyCardSnapshot") or {}
    instr = state.get("instructions") or adv.get("instructions")
    instr_obj = instr if isinstance(instr, dict) else None
    instr_type = instr_obj.get("type") if instr_obj else None

    is_live = lambda a: a.get("undoneAt") is None and a.get("deletedAt") is None
    all_acts = sorted(adv.get("actionWindow") or [], key=lambda a: int(a["id"]))
    live = [a for a in all_acts if is_live(a)]
    discarded = []
    for a in all_acts:
        if is_live(a):
            continue
        prev = [l for l in live if int(l["id"]) < int(a["id"])]
        d = map_action(a, True)
        d["afterActionId"] = prev[-1]["id"] if prev else None
        discarded.append(d)

    extra = {
        "adventure": rest(adv, ADV_KEYS),
        "state": rest(state, STATE_KEYS),
        "instructions": rest(instr_obj, ["type", instr_type]),
        "gameState": rest(game_state, ["placeholders"]),
        "storyCardSnapshot": rest(snap, ["storyCards"]),
    }
    extra = {k: v for k, v in extra.items() if v is not None}

    short_id = adv.get("shortId")
    return {
        "format": FULL_FORMAT,
        "version": FULL_VERSION,
        "exportedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                      .replace("+00:00", "Z"),
        "source": {
            "platform": "AI Dungeon",
            "adventureId": adv.get("id"),
            "shortId": short_id,
            "publicId": adv.get("publicId"),
            "shortCode": adv.get("shortCode"),
            "scenarioId": adv.get("scenarioId"),
            "url": f"https://play.aidungeon.com/adventure/{short_id}" if short_id else None,
        },
        "metadata": {
            "title": adv.get("title"),
            "description": adv.get("description"),
            "contentType": adv.get("contentType"),
            "contentRating": adv.get("contentRating"),
            "nsfw": adv.get("nsfw"),
            "thirdPerson": adv.get("thirdPerson"),
            "tags": clean(adv.get("tags")),
            "image": adv.get("image"),
            "createdAt": adv.get("createdAt"),
            "editedAt": adv.get("editedAt"),
            "actionCount": adv.get("actionCount"),
        },
        "context": {
            "aiInstructions": ai_instructions(adv),
            "aiInstructionsType": instr_type,
            "plotEssentials": adv.get("memory"),
            "authorsNote": adv.get("authorsNote"),
            "storySummary": state.get("storySummary"),
            "imageStyle": state.get("imageStyle"),
            "storyCardInstructions": state.get("storyCardInstructions"),
            "storyCardStoryInformation": state.get("storyCardStoryInformation"),
        },
        "placeholders": clean(game_state.get("placeholders") or []),
        "players": [with_extra({
            "id": p.get("id"), "userId": p.get("userId"),
            "characterName": p.get("characterName"),
            "createdAt": p.get("createdAt"), "deletedAt": p.get("deletedAt"),
        }, rest(p, PLAYER_KEYS)) for p in adv.get("allPlayers") or []],
        "memories": [with_extra({
            "text": m.get("text"), "actionIds": clean(m.get("actionIds")),
        }, rest(m, MEMORY_KEYS)) for m in state.get("memories") or []],
        "storyCards": [with_extra({
            "id": c.get("id"),
            "title": c.get("title"),
            "type": c.get("type"),
            "keys": [k.strip() for k in (c.get("keys") or "").split(",") if k.strip()],
            "entry": c.get("value"),
            "notes": c.get("description"),
            "pinned": c.get("isPinned"),
            "spoiler": c.get("isSpoiler"),
            "showInStoryCards": c.get("showInStoryCards"),
            "useForCharacterCreation": c.get("useForCharacterCreation"),
            "updatedAt": c.get("updatedAt"),
            "deletedAt": c.get("deletedAt"),
        }, rest(c, CARD_KEYS)) for c in snap.get("storyCards") or []],
        # The canonical timeline, opening (`start`) included, oldest first.
        "actions": [map_action(a, False) for a in live],
        # Retries/undos. afterActionId = the live action each one followed.
        "discardedActions": discarded,
        "extra": extra,
    }


def report(adv, story):
    window = adv.get("actionWindow", [])
    live = len(live_actions(adv))
    types = {}
    for a in live_actions(adv):
        types[a["type"]] = types.get(a["type"], 0) + 1
    print(f"Title:            {adv.get('title')}", file=sys.stderr)
    print(f"actionCount (AID): {adv.get('actionCount')}", file=sys.stderr)
    print(f"Actions in window: {len(window)}  (live: {live}, "
          f"undone/deleted: {len(window) - live})", file=sys.stderr)
    print(f"Live action types: {types}", file=sys.stderr)
    if "worldinfo" in story:
        print(f"World info:        {len(story['worldinfo'])} entries", file=sys.stderr)
        print(f"Memory:            {len(story['memory'])} chars", file=sys.stderr)
    else:
        print(f"Story cards:       {len(story['storyCards'])}", file=sys.stderr)
        print(f"Memories:          {len(story['memories'])}", file=sys.stderr)
        print(f"Extra sections:    {sorted(story['extra'])}", file=sys.stderr)
    if adv.get("actionCount") is not None and live != adv["actionCount"]:
        print("WARNING: live action count != actionCount - the window may be "
              "truncated; this adventure needs paging.", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="HAR file or raw adventure JSON")
    ap.add_argument("-o", "--output", default="kobold_story.json")
    ap.add_argument("--dump-raw", help="also save the raw adventure object here")
    ap.add_argument("--include-memories", action="store_true",
                    help="append AID's auto-generated memory bank to Lite memory")
    ap.add_argument("--split-opening", action="store_true",
                    help="split AID's opening into prompt + one action per paragraph")
    ap.add_argument("--format", choices=["kobold", "full"], default="kobold",
                    help="kobold = KoboldAI Lite story; full = lossless export "
                         "for a custom frontend (Kobold-only options are ignored)")
    args = ap.parse_args()

    adv = load_adventure(args.input)
    if args.dump_raw:
        with open(args.dump_raw, "w", encoding="utf-8") as f:
            json.dump(adv, f, ensure_ascii=False, indent=2)
    if args.format == "full":
        story = convert_full(adv)
    else:
        story = convert(adv, args.include_memories, args.split_opening)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(story, f, ensure_ascii=False, indent=2)
    report(adv, story)


if __name__ == "__main__":
    main()
