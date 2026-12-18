"""The context hook's text (CLAUDE.md section 18). Pure: no I/O, no engine.

    view = script_view(assembly)              # the prompt as AI Dungeon-style text
    assembly, notes = apply_script_text(assembly, view, new_text)

The text has AI Dungeon's layout, which scripts parse:

    <system message: instructions, plot essentials, story summary>
    World Lore:
    <the triggered World Info entries>
    Recent Story:
    <the turns, a blank line apart, with the Author's Note as
     [Author's note: …] where it is in the prompt>

The generation point (continue nudge, Guided Retry request, prefill) is not in
the text: it is added afterwards, so scripts never see or change it. Neither
are the continue nudges between consecutive replies (prompt.py, 6.1 step 2):
AI Dungeon's context has none; they are inserted again after the text is
mapped back, wherever two replies would otherwise be merged.

Mapping a changed text back (the user's choice: option 2, 2026-11-17). Scripts
do not keep the markers (Toolbox writes its own, Auto-Cards moves the
Author's Note), so the turns are found by their text instead, from the end
backwards, ignoring differences in whitespace:
- text before the first turn found is the system message (the original
  system message, with its labels and source spans, if the script left it as
  it was);
- text the script put between or after turns becomes a user-side block from
  the source `script:context`;
- one turn missing between two found ones was edited by the script: the text
  in between is its new content (role kept, source `script:edit:<turn>`);
- turns the script removed are left out (noted); the Author's Note is never
  taken for an edited turn;
- if no turn is found at all, the script replaced the whole prompt: it is sent
  as one user message;
- text between `Recent Story:` and the first turn found is story, not
  system text (an edited first block maps back as an edit, 2026-11-23).

Chronicle scenes (section 20): the continuity turns are story text like the
scene's own; the continuity note and the mode line are not in the text and
are put back once after mapping (`_restore_hidden`). So is the point of view
line (section 5.1), in tales too.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass

from .prompt import AN_SOURCES, PH_THINK_TRIGGER, Assembly, _Block, _Part, insert_history_nudges

LORE_MARKER = "World Lore:"
STORY_MARKER = "Recent Story:"
AN_FORMAT = "[Author's note: {text}]"
SCRIPT_SOURCE = "script:context"


@dataclass
class ScriptView:
    text: str  # what the hook is given
    prefix: str  # the part before the story marker (system message + lore)
    story: list[str]  # how each of the story blocks (`_story_blocks`) appears in the text


def _norm(s: str) -> str:
    return " ".join(s.split())


def _block_text(block: _Block, assembly: Assembly) -> str:
    if block.source == "authors_note" and assembly.authors_note is not None:
        return AN_FORMAT.format(text=assembly.authors_note)
    return "".join(p.text for p in block.parts if p.placeholder is None)


# Chronicle scenes (section 20): blocks the script never sees. They are put
# back after mapping, like the history nudges and the direction.
CONTINUITY_NOTE = "continuity_note"
MODE_LINE = "mode"
POV_LINE = "pov"  # the point of view line (section 5.1): hidden like the mode line, in tales too
HIDDEN_LINES = (MODE_LINE, POV_LINE)


def _story_blocks(assembly: Assembly) -> list[_Block]:
    """The history as the script sees it: without the history nudges, the
    continuity note and a mode or POV line standing alone (the Author's Note
    off). Those lines inside the Author's Note block are not shown either
    (`_block_text` renders the note alone)."""
    return [b for b in assembly.blocks
            if not b.history_nudge and b.source not in (CONTINUITY_NOTE, *HIDDEN_LINES)]


def script_view(assembly: Assembly) -> ScriptView:
    head = "".join(
        p.text for p in assembly.system_parts
        if p.placeholder is None and not (p.source or "").startswith(("world_info", "label:world_info"))
    ).strip()
    entries: list[str] = []
    current = ""
    for p in assembly.system_parts:
        src = p.source or ""
        if src.startswith("world_info_title:"):
            current += p.text
        elif src.startswith("world_info:"):
            entries.append(current + p.text)
            current = ""
    sections = [head] if head else []
    if entries:
        sections.append(LORE_MARKER + "\n" + "\n".join(entries))
    story = [_block_text(b, assembly) for b in _story_blocks(assembly)]
    prefix = "\n\n".join(sections)
    text = "\n\n".join([*sections, STORY_MARKER + "\n" + "\n\n".join(story)])
    return ScriptView(text=text, prefix=prefix, story=story)


def _pattern(text: str) -> re.Pattern[str] | None:
    words = text.split()
    if not words:
        return None
    return re.compile(r"\s+".join(re.escape(w) for w in words))


def _find_last(pattern: re.Pattern[str], text: str, limit: int) -> tuple[int, int] | None:
    found = None
    for m in pattern.finditer(text, 0, limit):
        found = (m.start(), m.end())
    return found


def apply_script_text(assembly: Assembly, view: ScriptView, new_text: str) -> tuple[Assembly, list[str]]:
    """The assembly the script's text describes, and notes on what it changed."""
    if new_text == view.text:
        return assembly, []
    blocks = _story_blocks(assembly)
    notes: list[str] = []

    # ---- find the turns, last first ----------------------------------- #
    # The Author's Note is not used to place the turns: scripts move it (Auto-
    # Cards puts it above "Recent Story:"), and finding it there would push
    # every earlier turn out. It is looked for afterwards, only where it was.
    anchors: dict[int, tuple[int, int]] = {}
    limit = len(new_text)
    for i in range(len(blocks) - 1, -1, -1):
        if blocks[i].source == "authors_note":
            continue
        pattern = _pattern(view.story[i])
        hit = _find_last(pattern, new_text, limit) if pattern else None
        if hit is not None:
            anchors[i] = hit
            limit = hit[0]
    for i, b in enumerate(blocks):
        if b.source != "authors_note" or not anchors:
            continue
        before = [j for j in anchors if j < i]
        after = [j for j in anchors if j > i]
        lo = anchors[max(before)][1] if before else (anchors[min(after)][0] if after else 0)
        hi = anchors[min(after)][0] if after else len(new_text)
        if not before:
            # Before the first turn: it is in place only after the story marker.
            marker = new_text.rfind(STORY_MARKER, 0, hi)
            if marker < 0:
                continue
            lo = marker + len(STORY_MARKER)
        pattern = _pattern(view.story[i])
        hit = _find_last(pattern, new_text, hi) if pattern else None
        if hit is not None and hit[0] >= lo:
            anchors[i] = hit

    think = [p for p in assembly.system_parts if p.placeholder == PH_THINK_TRIGGER]
    if not anchors:
        whole = new_text.strip()
        new_blocks = [_Block("user", [_Part(whole, SCRIPT_SOURCE)], SCRIPT_SOURCE, protected=True)] if whole else []
        notes.append("the context script replaced the whole prompt: it is sent as one user message")
        return _with(assembly, think, _restore_hidden(assembly, new_blocks, whole=True)), notes

    first = min(anchors)
    # ---- system message ------------------------------------------------ #
    # Text between the story marker and the first turn found belongs to the
    # story: an edit of the first block(s) (in a chronicle scene, often a
    # continuity turn) maps back like an edit anywhere else (2026-11-23).
    marker = new_text.rfind(STORY_MARKER, 0, anchors[first][0])
    lead = new_text[marker + len(STORY_MARKER): anchors[first][0]] if marker >= 0 else None
    system_text = new_text[: marker if marker >= 0 else anchors[first][0]].strip()
    if _norm(system_text) == _norm(view.prefix):
        system_parts = assembly.system_parts
    else:
        system_parts = [*think, *([_Part(system_text, SCRIPT_SOURCE)] if system_text else [])]
        notes.append("the context script changed the system message")

    # ---- the story ------------------------------------------------------ #
    new_blocks: list[_Block] = []
    removed: list[str] = []
    edited: list[str] = []
    added = 0

    def flush(region: str, pending: list[int]) -> None:
        nonlocal added
        r = region.strip()
        turns = [j for j in pending if blocks[j].source != "authors_note"]
        if len(turns) == 1 and r:
            b = blocks[turns[0]]
            new_blocks.append(_Block(b.role, [_Part(r, f"script:edit:{b.source}")], b.source))
            edited.append(b.source)
            return
        removed.extend(blocks[j].source for j in turns)
        if r:
            new_blocks.append(_Block("user", [_Part(r, SCRIPT_SOURCE)], SCRIPT_SOURCE))
            added += 1

    if lead is None:
        removed.extend(blocks[j].source for j in range(first) if blocks[j].source != "authors_note")
    else:
        flush(lead, list(range(first)))
    prev_end = anchors[first][0]
    pending: list[int] = []
    for i in range(first, len(blocks)):
        if i in anchors:
            flush(new_text[prev_end: anchors[i][0]], pending)
            new_blocks.append(blocks[i])
            prev_end = anchors[i][1]
            pending = []
        else:
            pending.append(i)
    flush(new_text[prev_end:], pending)

    if removed:
        notes.append(f"the context script left out {len(removed)} turn(s)")
        last_user = next((b.source for b in reversed(blocks) if b.role == "user" and b.source != "authors_note"), None)
        if last_user in removed:
            notes.append("the context script left out the latest player turn")
    if edited:
        notes.append(f"the context script changed {len(edited)} turn(s)")
    if added:
        notes.append(f"the context script added {added} text block(s) to the story")
    if any(b.source == "authors_note" for b in blocks) and not any(b.source == "authors_note" for b in new_blocks):
        notes.append("the context script moved or removed the Author's Note")
    return _with(assembly, system_parts, _restore_hidden(assembly, new_blocks)), notes


def _is_continuity(block: _Block) -> bool:
    return block.source.startswith("continuity:")


def _restore_hidden(assembly: Assembly, blocks: list[_Block], *, whole: bool = False) -> list[_Block]:
    """Put back what a chronicle scene's script never saw (section 20):
    - the continuity note, once, before the first continuity turn left in the
      story (none left: no note; the whole prompt replaced: at its start);
    - the mode line and the POV line, once, when no block carries them any
      more (the script moved or removed the Author's Note they were in, or
      they stood alone): in front of the story block they were in front of,
      else at the end.
    A tale's prompt without a POV line has none of these: `blocks` comes back unchanged."""
    original = assembly.blocks
    note = next((b for b in original if b.source == CONTINUITY_NOTE), None)
    line_at = next((i for i, b in enumerate(original) if any(p.source in HIDDEN_LINES for p in b.parts)), None)
    out = [b for b in blocks if b.source != CONTINUITY_NOTE]
    if note is not None:
        first = next((i for i, b in enumerate(out) if _is_continuity(b)), None)
        if first is not None:
            out.insert(first, note)
        elif whole:
            out.insert(0, note)
    if line_at is not None:
        kept = {p.source for b in out for p in b.parts}
        parts: list[_Part] = []
        for p in original[line_at].parts:
            if p.source in HIDDEN_LINES and p.source not in kept:
                if parts:
                    parts.append(_Part("\n\n"))
                parts.append(_Part(p.text, p.source))
        if parts:
            block = _Block("user", parts, parts[0].source, protected=True)
            follower = next((b.source for b in original[line_at + 1:]
                             if not b.history_nudge and b.source != CONTINUITY_NOTE), None)
            at = next((i for i, b in enumerate(out) if follower is not None and b.source == follower), len(out))
            out.insert(at, block)
    return out


def _with(assembly: Assembly, system_parts: list[_Part], blocks: list[_Block]) -> Assembly:
    """The assembly with new system parts and story blocks; the generation
    point follows the new story (a nudge only if it does not end with a user turn)."""
    blocks = insert_history_nudges(blocks, assembly.settings.continue_nudge)
    nudge = assembly.nudge_block
    if not assembly.revision and not assembly.continue_last:
        s = assembly.settings
        # An Author's Note before the generation-point nudge (6.3) does not end the story.
        last = next((b for b in reversed(blocks) if b.source not in AN_SOURCES), None)
        if last is not None and last.role == "user":
            nudge = None
        else:
            text, source = (s.continue_nudge, "continue_nudge") if last is not None else (s.begin_nudge, "begin_nudge")
            nudge = _Block("user", [_Part(text, source)], source, protected=True) if text.strip() else None
    return dataclasses.replace(assembly, system_parts=system_parts, blocks=blocks, nudge_block=nudge)


# --------------------------------------------------------------------------- #
# Which parts of the context a script changed (several scripts, section 18)
# --------------------------------------------------------------------------- #

SECTION_NAMES = {
    "system": "the system part",
    "lore": "World Lore",
    "story": "Recent Story",
    "authors_note": "the Author's Note",
    "whole": "the whole context",
}
_AN_RE = re.compile(r"\[Author's note:.*?\]", re.S)


def context_sections(text: str) -> dict[str, str] | None:
    """The context text split at AI Dungeon's markers: the system part, World
    Lore, Recent Story (without the Author's Note) and the Author's Note, each
    with its whitespace normalised. None when there is no `Recent Story:`
    marker (the text no longer has the layout)."""
    story_at = text.rfind(STORY_MARKER)
    if story_at < 0:
        return None
    head, story = text[:story_at], text[story_at + len(STORY_MARKER):]
    lore_at = head.find(LORE_MARKER)
    system, lore = (head, "") if lore_at < 0 else (head[:lore_at], head[lore_at + len(LORE_MARKER):])
    notes = _AN_RE.findall(story)
    return {
        "system": _norm(system),
        "lore": _norm(lore),
        "story": _norm(_AN_RE.sub(" ", story)),
        "authors_note": _norm(" ".join(notes)),
    }


def changed_sections(before: str, after: str) -> set[str]:
    """The sections (keys of SECTION_NAMES) one script changed, from the text it
    was given and the text it returned. A script that dropped the layout
    changed "whole"."""
    if _norm(before) == _norm(after):
        return set()
    a, b = context_sections(before), context_sections(after)
    if a is None or b is None:
        return {"whole"}
    return {k for k in a if a[k] != b[k]}
