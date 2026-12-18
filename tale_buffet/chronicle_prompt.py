"""Prompts of a chronicle scene (SPEC section 20). Pure: no I/O.

    build_scene_prompt(chronicle, scene, path_turns, preset, mode, budget, ...)     Play
    build_end_scene_prompt(chronicle, scene, leaf_id, preset, mode, budget, ...)    End scene
    build_planning_prompt(chronicle, scene, planning_turns, preset, mode, budget)   Plan
    parse_end_scene(text) -> (summary, World Info text)
    parse_wi_edits(text, cards) -> (card edits, leftover text)
    parse_scene_update(text) -> {plot_essentials, authors_note} (None: no change)

The outline is the user's beat list (2026-11-26): sent as numbered beats
with their status marks, as the list is at the end of the path
(`chronicle.outline_at`, `render_outline`): the Play prompt, End scene, and
the Plan reference's previous outline (the
marks at the ending the scene came from).

Play reuses the tale builder (prompt.assemble_prompt) with the scene's world
state: system {{think_trigger}} -> AI Instructions (the chronicle's) -> Plot
Essentials -> scene outline -> Story summary -> triggered World Info; then the
previous scene's last turns (`continuity:<id>`, after `continuity_note`),
the scene's own turns, the mode line (`mode`) right before the Author's
Note, and the generation point as in tales.

Plan reuses the chat builder (chat_prompt.build_reference_prompt): the
planning prompt alone in the system message, the scene's material in a
labelled first user message (`plan_ref:<section>`), then the planning turns.

Source names besides the tale's and the chat's: outline, continuity:<id>,
continuity_note, mode, coauthor_template, end_scene, end_scene_wi,
scene_update, pov_neutral_note, planning_prompt, plan_ref, plan_ref:<section>, label:plan_<section>.
"""

from __future__ import annotations

import dataclasses
import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .chat_prompt import build_reference_prompt, transcript_body
from .chronicle import (
    DEFAULT_PLANNING_PROMPT, DEFAULT_SCENE_SUMMARY_TEMPLATE, Chronicle, Scene, WIEdit, outline_at, render_outline,
)
from .model import Context, WorldInfoEntry
from .pov import describe as describe_pov, neutral_part, protagonist
from .prompt import (
    PH_THINK_TRIGGER,
    Assembly,
    Budget,
    BudgetError,
    Estimator,
    PromptResult,
    PromptSettings,
    Turn,
    _Part,
    assemble_prompt,
    build_prompt,
    estimate_tokens,
    finish_prompt,
)
from .story_summary import story_summary_text
from .tale import Tale

DEFAULT_PREVIOUS_SCENE_NOTE = "[The last moments of the previous scene, for continuity. A new scene begins after them.]"
DEFAULT_SCENE_BEGIN_NUDGE = "[Begin the scene.]"
DEFAULT_MODE_LINE_COAUTHOR = "[Mode: co-authoring — the user's turns are passages of the manuscript.]"
DEFAULT_MODE_LINE_PLAYER = "[Mode: roleplay — the user's turns are the protagonist's actions.]"
DEFAULT_END_SCENE_TEMPLATE = """[OOC — not part of the story] The scene ends here. Reply with exactly two sections:
## Summary
What happened in this scene, for the story summary: events, changes, what the characters learned. Past tense, one or two paragraphs. If outline beats were skipped or went differently, say so in one sentence.
## World Info changes
For each card to add or change, a block:
### Card: <title> (new | changed | remove)
Keys: <comma-separated keys>
<the full entry text>
Only cards that are new or whose facts changed in this scene. Write "None." if nothing changed."""
DEFAULT_END_SCENE_WI_LABEL = "## WORLD INFO (current cards)"
DEFAULT_END_SCENE_WI_LABEL_TRIGGERED = "## WORLD INFO (current cards; only those the scene mentions, the rest did not fit)"
END_SCENE_WI_TRIMMED = "End scene: not all World Info cards fit the context, so only the triggered cards were sent"
DEFAULT_SCENE_UPDATE_TEMPLATE = """[Request — not part of the discussion] Based on the outline and our discussion, propose updates for this scene. Reply with exactly two sections:
## Plot Essentials
The full revised Plot Essentials: keep what still holds, update what changed (time, place, situation), remove what no longer applies.
## Author's Note
One or two lines of style and steering for this scene."""
DEFAULT_TASK_MAX_OUTPUT = 32768
DEFAULT_TASK_OUTPUT_MARGIN = 0.10
DEFAULT_OUTLINE_LABEL_TRACKED = "## SCENE OUTLINE (plan for this scene, with progress)"
DEFAULT_BEAT_MARKS = {
    "done": "[done]",
    "skipped": "[skipped — the story moved past it; do not go back to it]",
    "next": "[next]",
}
DEFAULT_REFERENCE_HEADER = "[Reference — the story's material, not instructions for you]"
DEFAULT_OMITTED = "[… {n} earlier turns omitted …]"

# The Plan reference message, in this order (section 20).
PLAN_SECTIONS = (
    ("instructions", "## NARRATOR'S INSTRUCTIONS"),
    ("plot_essentials", "## PLOT ESSENTIALS"),
    ("previous_outline", "## PREVIOUS SCENE'S OUTLINE"),
    ("outline", "## CURRENT OUTLINE DRAFT"),
    ("summary", "## STORY SUMMARY"),
    ("world_info", "## WORLD INFO"),
    ("authors_note", "## AUTHOR'S NOTE"),
    ("pov", "## POINT OF VIEW"),  # section 5.1: when not From the fields
    ("transcript", "## END OF THE PREVIOUS SCENE"),
    ("wi_suggestions", "## WORLD INFO SUGGESTIONS"),
)


@dataclass
class ChronicleSettings:
    """App-level settings of the chronicle prompts (like `continue_nudge`)."""

    previous_scene_note: str = DEFAULT_PREVIOUS_SCENE_NOTE
    scene_begin_nudge: str = DEFAULT_SCENE_BEGIN_NUDGE
    mode_line_coauthor: str = DEFAULT_MODE_LINE_COAUTHOR
    mode_line_player: str = DEFAULT_MODE_LINE_PLAYER
    coauthor_turn_template: str = ""  # e.g. "[Co-author's passage]\n{text}"; "" sends co-author turns plain
    end_scene_template: str = DEFAULT_END_SCENE_TEMPLATE
    end_scene_wi_label: str = DEFAULT_END_SCENE_WI_LABEL
    end_scene_wi_label_triggered: str = DEFAULT_END_SCENE_WI_LABEL_TRIGGERED
    scene_update_template: str = DEFAULT_SCENE_UPDATE_TEMPLATE
    scene_summary_template: str = DEFAULT_SCENE_SUMMARY_TEMPLATE
    outline_label: str = DEFAULT_OUTLINE_LABEL_TRACKED  # the beats with their progress (2026-11-26)
    # End scene, Redo summary, Propose updates (2026-11-27): the output limit is
    # the context left after the prompt, less this share of the context size,
    # at most `task_max_output` and never below the top bar's Max output.
    task_max_output: int = DEFAULT_TASK_MAX_OUTPUT
    task_output_margin: float = DEFAULT_TASK_OUTPUT_MARGIN
    beat_marks: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_BEAT_MARKS))
    reference_header: str = DEFAULT_REFERENCE_HEADER
    plan_labels: dict[str, str] = field(default_factory=lambda: dict(PLAN_SECTIONS))
    transcript_coauthor: str = "Co-author"
    transcript_player: str = "Player"
    transcript_model: str = "Narrator"
    omitted_template: str = DEFAULT_OMITTED

    def mode_line(self, mode: str) -> str:
        return self.mode_line_player if mode == "player" else self.mode_line_coauthor

    def wrap_for(self, mode: str) -> str:
        return self.coauthor_turn_template if mode == "coauthor" else ""


def task_output_limit(context_size: int, prompt_tokens: int, ui_max_output: int,
                      cap: int = DEFAULT_TASK_MAX_OUTPUT, margin: float = DEFAULT_TASK_OUTPUT_MARGIN) -> int:
    """The output limit of a chronicle one-off request (End scene, Redo
    summary, Propose updates; 2026-11-27): the context left after the prompt
    (`prompt_tokens`, the context meter's estimate) less `margin` of the
    context size, at most `cap`, never below the top bar's Max output."""
    remaining = context_size - prompt_tokens - math.ceil(context_size * margin)
    return max(ui_max_output, min(cap, remaining))  # a top bar value above the cap is kept


def scene_tale(chron: Chronicle, scene: Scene) -> Tale:
    """The scene's world state in the shape the tale builder reads."""
    c = scene.context
    return Tale(title=chron.title, context=Context(
        instructions=chron.instructions, plot_essentials=c.plot_essentials, summary=c.summary,
        authors_note=c.authors_note, world_info=list(c.world_info), pov=c.pov))


def scene_outline(scene: Scene, path: Sequence[Any], cs: ChronicleSettings) -> str:
    """The beat list as sent at the end of `path` (the scene's story turns;
    empty: the scene's start), numbered, with the status marks."""
    last = getattr(path[-1], "id", None) if path else None
    at = last if last in scene.tree.nodes else scene.tree.root
    return render_outline(outline_at(scene, at), cs.beat_marks)


def _scene_kwargs(chron: Chronicle, scene: Scene, settings: PromptSettings, cs: ChronicleSettings,
                  path: Sequence[Any] = (), *, continuity: bool = True) -> dict[str, Any]:
    parent = chron.parent_of(scene)
    outline = scene_outline(scene, path, cs)
    labels = {**settings.labels, "outline": cs.outline_label}
    return {
        "settings": dataclasses.replace(settings, labels=labels, begin_nudge=cs.scene_begin_nudge),
        "outline": outline,
        "lead_turns": chron.continuity(scene) if continuity else (),
        "lead_note": cs.previous_scene_note,
        "lead_wrap": cs.wrap_for(parent.mode) if parent else "",
        "turn_wrap": cs.wrap_for(scene.mode),
        "mode_line": cs.mode_line(scene.mode),
    }


def build_scene_prompt(
    chron: Chronicle,
    scene: Scene,
    path_turns: Sequence[Turn],
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    settings: PromptSettings | None = None,
    chronicle_settings: ChronicleSettings | None = None,
    direction: str | None = None,
    pending_input: str | None = None,
    continue_last: bool = False,
    continue_reasoning: bool = False,
    revision: Sequence[tuple[str, str]] | None = None,
    world_info: Sequence[WorldInfoEntry] | None = None,
    estimator: Estimator = estimate_tokens,
) -> PromptResult:
    """Play: the request for the next story turn of `scene` (path_turns: the
    scene's story path, root excluded). `world_info`: the entries to trigger
    from (default: the scene's own; with scripts, the scripts' cards laid
    over them)."""
    return finish_prompt(assemble_scene_prompt(
        chron, scene, path_turns, preset, connection_mode, budget, settings=settings,
        chronicle_settings=chronicle_settings, direction=direction, pending_input=pending_input,
        continue_last=continue_last, continue_reasoning=continue_reasoning, revision=revision,
        world_info=world_info, estimator=estimator,
    ))


def assemble_scene_prompt(
    chron: Chronicle,
    scene: Scene,
    path_turns: Sequence[Turn],
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    settings: PromptSettings | None = None,
    chronicle_settings: ChronicleSettings | None = None,
    direction: str | None = None,
    pending_input: str | None = None,
    continue_last: bool = False,
    continue_reasoning: bool = False,
    revision: Sequence[tuple[str, str]] | None = None,
    world_info: Sequence[WorldInfoEntry] | None = None,
    estimator: Estimator = estimate_tokens,
) -> Assembly:
    """`build_scene_prompt` before its generation point: what the context
    script hook works on (script_context.py)."""
    cs = chronicle_settings or ChronicleSettings()
    return assemble_prompt(
        scene_tale(chron, scene), path_turns, preset, connection_mode, budget,
        **_scene_kwargs(chron, scene, settings or PromptSettings(), cs, path_turns),
        direction=direction, pending_input=pending_input, continue_last=continue_last,
        continue_reasoning=continue_reasoning, revision=revision, world_info=world_info, estimator=estimator,
    )


def build_end_scene_prompt(
    chron: Chronicle,
    scene: Scene,
    leaf_id: str,
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    settings: PromptSettings | None = None,
    chronicle_settings: ChronicleSettings | None = None,
    world_info: Sequence[WorldInfoEntry] | None = None,
    estimator: Estimator = estimate_tokens,
) -> PromptResult:
    """End scene: the Play prompt for the scene's path up to `leaf_id`, then
    one protected user block (placed like a Guided Retry request): the
    scene's World Info cards (`end_scene_wi`: all its enabled cards; only the
    triggered ones when all of them would push story turns out of the budget,
    with END_SCENE_WI_TRIMMED among the warnings), then the end-scene request
    (`end_scene`, then `pov_neutral_note` when a protagonist is set, section
    5.1). No direction. `world_info`: the entries to trigger the
    prompt's World Info from (default: the scene's own)."""
    cs = chronicle_settings or ChronicleSettings()
    path = scene.tree.path(leaf_id)
    cards = [e for e in scene.context.world_info if e.enabled and (e.content.strip() or e.title.strip())]
    note = neutral_part(scene.context, (settings or PromptSettings()).pov_neutral_note)

    def build(shown: list[WorldInfoEntry], label: str) -> PromptResult:
        revision = [(end_scene_cards(shown, label), "end_scene_wi"), ("\n\n", "end_scene_wi")] if shown else []
        return build_prompt(
            scene_tale(chron, scene), path, preset, connection_mode, budget,
            **_scene_kwargs(chron, scene, settings or PromptSettings(), cs, path),
            revision=[*revision, (cs.end_scene_template, "end_scene"), *note], world_info=world_info, estimator=estimator,
        )

    try:
        result: PromptResult | None = build(cards, cs.end_scene_wi_label)
    except BudgetError:
        if not cards:
            raise
        result = None  # the cards alone do not fit
    over = result is not None and result.budget is not None and result.token_estimate > result.budget
    if cards and (result is None or result.dropped_turns or over):
        fired = {h.entry_id for h in (result or build([], "")).wi_fired}
        trimmed = build([e for e in cards if e.id in fired], cs.end_scene_wi_label_triggered)
        trimmed.warnings.append(END_SCENE_WI_TRIMMED)
        return trimmed
    return result


def end_scene_cards(cards: Sequence[WorldInfoEntry], label: str = DEFAULT_END_SCENE_WI_LABEL) -> str:
    """The scene's cards for End scene, in the shape the reply's card edits take."""
    blocks = []
    for e in cards:
        lines = [f"### Card: {' '.join((e.title or 'Untitled').split())}"]
        if e.type:
            lines.append(f"Type: {e.type}")
        lines.append(f"Keys: {', '.join(k.strip() for k in e.keys if k.strip())}")
        lines.append(e.content.strip())
        blocks.append("\n".join(lines))
    return f"{label}\n" + "\n\n".join(blocks) if label else "\n\n".join(blocks)


_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*(.+?)\s*#*\s*$", re.M)


def parse_sections(text: str, names: Mapping[str, str]) -> dict[str, str] | None:
    """Split a reply at its headings (any # level, any case): `names` maps a
    key to the heading text it starts with. Returns {key: the section's text}
    for the sections found (other headings stay inside the section they are
    in), or None when none was found."""
    parts: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        m = _HEADING.match(line)
        if m:
            title = m.group(1).strip().lower()
            key = next((k for k, start in names.items() if title.startswith(start)), None)
            if key is not None:
                current = key
                parts.setdefault(key, [])
                continue
        if current is not None:
            parts[current].append(line)
    if not parts:
        return None
    return {k: "\n".join(v).strip() for k, v in parts.items()}


def parse_end_scene(text: str) -> tuple[str, str]:
    """Split the model's End scene reply at its `Summary` / `World Info`
    headings (any # level, any case). Without them, all of it is the summary.
    Reasoning is never part of `text`."""
    found = parse_sections(text, {"summary": "summary", "wi": "world info"})
    if found is None:
        return text.strip(), ""
    return found.get("summary", ""), found.get("wi", "")


_CARD_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*card\s*:\s*(.+?)\s*#*\s*$", re.I)
_CARD_KIND = re.compile(r"^(.*?)\s*\(\s*(new|changed|changes|change|remove|removed)\s*\)\s*$", re.I)
_KEYS_LINE = re.compile(r"^\s*\**keys\**\s*:\**\s*(.*)$", re.I)
_PINNED_LINE = re.compile(r"^\s*\**pinned\**\s*:\**\s*(yes|no|true|false|on|off)\b.*$", re.I)
_REMOVE_LINE = re.compile(r"^\s*(?:[-*]\s+)?\**remove\**\s*:\**\s*(.+?)\s*$", re.I)
_NONE = re.compile(r"^\W*none\W*$", re.I)


def parse_wi_edits(text: str, cards: Sequence[WorldInfoEntry]) -> tuple[list[WIEdit], str]:
    """The World Info section of End scene's reply as card edits, by its
    `### Card: <title> (new | changed | remove)` blocks. `changed` and
    `remove` match an existing card by title (trimmed, any case); a changed
    card with no match is new, a removal with no match is left over. Without
    a kind: changed when the title matches, else new. After the heading,
    `Keys:`, `Type:` and `Pinned: yes|no` lines (any order; `Pinned` sets
    the edit's `always_on`, section 22). A line `Remove: <title>` anywhere is
    a removal of that card (left over when no card matches). Returns (edits,
    the text that is not a card block; "None." counts as nothing)."""
    def norm(t: str) -> str:
        return " ".join(t.split()).casefold()

    by_title: dict[str, WorldInfoEntry] = {}
    for e in sorted(cards, key=lambda e: not e.enabled):  # an enabled card wins over a disabled namesake
        by_title.setdefault(norm(e.title), e)
    edits: list[WIEdit] = []
    leftover: list[str] = []
    block: list[str] | None = None
    heading = ""

    def close() -> None:
        if block is None:
            return
        m = _CARD_KIND.match(heading)
        title, kind = (m.group(1), m.group(2).lower()) if m else (heading, "")
        kind = {"changes": "changed", "change": "changed", "removed": "remove"}.get(kind, kind)
        title = title.strip().strip("*").strip()
        lines = list(block)
        while lines and not lines[0].strip():
            lines.pop(0)
        keys: list[str] = []
        pinned: bool | None = None
        while lines:
            if (km := _KEYS_LINE.match(lines[0])):
                keys = [k.strip() for k in km.group(1).split(",") if k.strip()]
            elif (pm := _PINNED_LINE.match(lines[0])):
                pinned = pm.group(1).lower() in ("yes", "true", "on")
            elif lines[0].strip().lower().startswith("type:"):
                pass  # echoed from the cards shown to it
            else:
                break
            lines.pop(0)
        content = "\n".join(lines).strip()
        match = by_title.get(norm(title))
        if not kind:
            kind = "changed" if match else "new"
        if kind == "remove" and match is None:
            leftover.append(f"{heading}\n{content}".strip())
            return
        if kind == "changed" and match is None:
            kind = "new"
        if kind == "new":
            match = None
        if kind == "changed" and not keys:
            keys = list(match.keys)
        edits.append(WIEdit(kind=kind, title=title if kind != "remove" else match.title, keys=keys,
                            content=content if kind != "remove" else match.content,
                            card_id=match.id if match else None, always_on=pinned if kind != "remove" else None))

    removals: list[WIEdit] = []
    for line in text.splitlines():
        m = _CARD_HEADING.match(line)
        if m:
            close()
            block, heading = [], m.group(1)
            continue
        rm = _REMOVE_LINE.match(line)
        if rm:
            target = by_title.get(norm(rm.group(1).strip().strip("*\"'“”").strip()))
            if target is not None:
                if not any(e.card_id == target.id and e.kind == "remove" for e in removals):
                    removals.append(WIEdit(kind="remove", title=target.title, keys=list(target.keys),
                                           content=target.content, card_id=target.id))
                continue
        (block if block is not None else leftover).append(line)
    close()
    edits += [r for r in removals if not any(e.card_id == r.card_id and e.kind == "remove" for e in edits)]
    rest = "\n".join(leftover).strip()
    return edits, "" if _NONE.match(rest) else rest


SCENE_UPDATE_SECTIONS = {"plot_essentials": "plot essentials", "authors_note": "author"}


def parse_scene_update(text: str) -> dict[str, str | None]:
    """Scene-start proposals (2026-11-23): the `Plot Essentials` and
    `Author's Note` sections of the reply (any # level, any case); a missing
    section is None (no change)."""
    found = parse_sections(text, SCENE_UPDATE_SECTIONS) or {}
    return {k: found.get(k) for k in SCENE_UPDATE_SECTIONS}


# --------------------------------------------------------------------------- #
# Plan
# --------------------------------------------------------------------------- #


def _continuity_transcript(chron: Chronicle, scene: Scene, cs: ChronicleSettings) -> list[tuple[str, list[_Part]]]:
    parent = chron.parent_of(scene)
    if parent is None:
        return []
    user = cs.transcript_player if parent.mode == "player" else cs.transcript_coauthor
    out = []
    for turn in chron.continuity(scene):
        if not turn.content.strip():
            continue
        who = user if turn.role == "user" else cs.transcript_model
        out.append((f"transcript:{turn.id}", [_Part(f"{who}: ", "transcript_role"),
                                               _Part(turn.content, f"transcript:{turn.id}")]))
    return out


def build_planning_prompt(
    chron: Chronicle,
    scene: Scene,
    planning_turns: Sequence[Turn],
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    chronicle_settings: ChronicleSettings | None = None,
    planning_prompt: str = DEFAULT_PLANNING_PROMPT,
    thinking: bool = False,
    effort: str | None = None,
    pending_input: str | None = None,
    continue_last: bool = False,
    continue_reasoning: bool = False,
    revision: Sequence[tuple[str, str]] | None = None,
    estimator: Estimator = estimate_tokens,
) -> PromptResult:
    """Plan: the planning prompt (app-wide, the same for every chronicle) in
    the system message; the scene's material in a labelled first user
    message; then the planning conversation."""
    cs = chronicle_settings or ChronicleSettings()
    ctx = scene.context
    parent = chron.parent_of(scene)
    ending = parent.endings.get(scene.parent["leaf"]) if parent else None
    previous_outline = scene_outline(parent, parent.tree.path(scene.parent["leaf"]), cs) if parent else ""
    head: list[_Part] = [_Part(placeholder=PH_THINK_TRIGGER)]
    if planning_prompt.strip():
        head.append(_Part(planning_prompt, "planning_prompt"))
    an = ctx.authors_note
    texts = {
        "instructions": chron.instructions,
        "plot_essentials": ctx.plot_essentials,
        "previous_outline": previous_outline,
        # The list at the story's cursor; progress marks once the scene is played.
        "outline": render_outline(outline_at(scene), cs.beat_marks if len(scene.tree.nodes) > 1 else None),
        # The Story summary at the story's cursor: the opening text and the
        # summaries on the scene's path (2026-11-27).
        "summary": story_summary_text(ctx.summary, scene.tree.path()),
        "authors_note": an.text if an.enabled else "",
        "pov": describe_pov(ctx.pov, protagonist(ctx.pov, ctx.world_info).name) if ctx.pov.mode != "fields" else "",
        "wi_suggestions": ending.wi_suggestions if ending else "",
    }
    wi_parts: list[_Part] = []
    for entry in ctx.world_info:
        if not entry.enabled or not entry.content.strip():
            continue
        if wi_parts:
            wi_parts.append(_Part("\n\n"))
        if entry.title.strip():
            wi_parts.append(_Part(entry.title + "\n", f"plan_ref:world_info_title:{entry.id}"))
        wi_parts.append(_Part(entry.content, f"plan_ref:world_info:{entry.id}"))
    transcript = _continuity_transcript(chron, scene, cs)

    def labeled(key: str, body: list[_Part]) -> list[_Part]:
        label = cs.plan_labels.get(key, "")
        return [_Part(label, f"label:plan_{key}"), _Part("\n"), *body] if label else body

    def sections(kept: list[tuple[str, list[_Part]]], omitted: int) -> list[list[_Part]]:
        out: list[list[_Part]] = []
        for key, _ in PLAN_SECTIONS:
            if key == "world_info":
                body = wi_parts
            elif key == "transcript":
                body = transcript_body(kept, omitted, cs.omitted_template) if (kept or omitted) else []
            else:
                body = [_Part(texts[key], f"plan_ref:{key}")] if texts[key].strip() else []
            if body:
                out.append(labeled(key, body))
        if out and cs.reference_header:
            out.insert(0, [_Part(cs.reference_header, "plan_ref")])
        return out

    return build_reference_prompt(
        head, sections, transcript, planning_turns, preset, connection_mode, budget,
        thinking=thinking, effort=effort, omitted_template=cs.omitted_template,
        pending_input=pending_input, continue_last=continue_last, continue_reasoning=continue_reasoning,
        revision=revision, estimator=estimator, reference_in_user=True, reference_source="plan_ref",
        fixed_what="the planning prompt, the scene's material (without the previous scene's end) and the latest message",
    )


__all__ = [
    "ChronicleSettings", "build_scene_prompt", "assemble_scene_prompt", "build_end_scene_prompt", "build_planning_prompt",
    "parse_end_scene", "parse_sections", "parse_wi_edits", "parse_scene_update", "end_scene_cards", "scene_outline",
    "scene_tale", "task_output_limit", "PLAN_SECTIONS", "END_SCENE_WI_TRIMMED", "DEFAULT_SCENE_UPDATE_TEMPLATE", "DEFAULT_BEAT_MARKS",
]
