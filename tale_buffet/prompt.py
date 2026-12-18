"""Prompt builder (CLAUDE.md section 6). Pure: no I/O, no API calls.

    build_prompt(tale, path_turns, preset, connection_mode, budget) -> PromptResult

The builder first assembles a model-agnostic prompt in which every slot for
model-specific syntax is a named placeholder (e.g. {{think_trigger}}). The
placeholders are resolved from the preset only at the very end, so no model
syntax exists anywhere else. `PromptResult.template` shows the prompt with the
placeholders unresolved; `PromptResult.messages` is what gets sent.

Every piece of text in the result comes from a named source and is recorded
in the source map as a span: (source, message index, start, end, tokens),
where start/end are character offsets into that message's content.

Source names:
    preset:<placeholder>, label:<field>, instructions, plot_essentials, summary, summary:<node id>,
    world_info:<entry id>, world_info_title:<entry id>, turn:<node id>,
    reasoning:<node id>, pending_input, authors_note, direction, continue_nudge,
    begin_nudge, guided_retry, outline, continuity:<node id>, continuity_note,
    mode, coauthor_template, end_scene (the last six: chronicle scenes, section 20), guided_retry:draft, guided_retry:critique, guided_retry:notes,
    pov (the point of view line, section 5.1)

Text Completions mode renders the same blocks into one string with the
preset's role tags, which are placeholders as well ({{user_open}}, ...).
Its source map has `message = None` and offsets into that string.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Protocol, Sequence

from .tale import Tale
from .model import ROLES, WorldInfoEntry
from .pov import DEFAULT_LINES as DEFAULT_POV_LINES, DEFAULT_NEUTRAL_NOTE, line_for, protagonist
from .story_summary import SummaryRange, story_summary_parts, summary_ranges
from .worldinfo import WIHit, trigger_world_info

DEFAULT_LABELS: dict[str, str] = {
    "instructions": "## INSTRUCTIONS",
    "plot_essentials": "## PLOT ESSENTIALS",
    # The Story summary (2026-11-27, replacing Memory): the opening text plus
    # the summaries of older turns on the path.
    "summary": "## STORY SUMMARY (earlier events)",
    "world_info": "## REFERENCE: WORLD INFO",
    # Chronicles (section 20): a scene's outline, right after Plot Essentials.
    "outline": "## SCENE OUTLINE (plan for this scene; not yet happened)",
}

DEFAULT_AN_TEMPLATE = "[Author's note — instruction, not part of the story: {text}]"
DEFAULT_WI_TITLE_TEMPLATE = "{title}\n"
# Chat templates only define a generation point after a user turn (e.g.
# DeepSeek V4 renders nothing after a final assistant turn's end-of-sentence
# token), so an empty Send gets an explicit, labeled user message. It is a
# named source in the source map and is never stored as a turn.
DEFAULT_CONTINUE_NUDGE = "[Continue the story from where it stopped.]"
DEFAULT_BEGIN_NUDGE = "[Begin the story.]"
# A direction (section 5) at the generation point; {direction} is replaced.
DEFAULT_DIRECTION_TEMPLATE = "[Direction for this reply — not story text; follow it without mentioning it.]\n{direction}"

# Context overflow strategies (section 6.5).
RUNNING_WINDOW = "running_window"  # drop the oldest turns first
TRIM_MIDDLE = "trim_middle"  # keep the opening turns, drop from just after them
OVERFLOW_STRATEGIES = (RUNNING_WINDOW, TRIM_MIDDLE)

# Placeholders: slots for model-specific syntax, resolved from the preset.
PH_THINK_TRIGGER = "think_trigger"  # start of the system message (e.g. Gemma 4)
PH_GENERATION_PREFILL = "generation_prefill"  # very end of the prompt (e.g. <think>)
PH_THINK_OPEN = "think_open"  # text mode: reopens a cut-off reasoning being continued
PH_EFFORT_HEADER = "effort_header"  # text mode: right after {{bos}}, e.g. GLM's "Reasoning Effort: Max"
TEXT_TAGS = ("bos", "system_open", "system_close", "user_open", "user_close", "assistant_open", "assistant_close")
PLACEHOLDERS = (PH_THINK_TRIGGER, PH_GENERATION_PREFILL, PH_THINK_OPEN, PH_EFFORT_HEADER, *TEXT_TAGS)
MODES = ("chat", "text")

# Separator used when merging consecutive same-role blocks.
TURN_JOINER = "\n\n"
BLOCK_JOINER = "\n\n"
LABEL_JOINER = "\n"

# Rough per-message token overhead for role/template tokens.
MESSAGE_OVERHEAD = 4

Estimator = Callable[[str], int]
Resolver = Callable[[str], str]


def estimate_tokens(text: str) -> int:
    """Approximate token count: chars / 3.5, rounded up."""
    return math.ceil(len(text) / 3.5) if text else 0


def placeholder_token(name: str) -> str:
    return "{{" + name + "}}"


class Turn(Protocol):
    id: str
    role: str
    content: str


class PromptError(Exception):
    """The prompt cannot be built from these inputs."""


class BudgetError(PromptError):
    """The parts that may never be dropped do not fit in the budget."""


@dataclass
class Budget:
    context_size: int
    max_output: int
    safety_margin: float = 0.05

    @property
    def available(self) -> int:
        return int(self.context_size - self.max_output - self.context_size * self.safety_margin)


@dataclass
class PromptSettings:
    labels: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LABELS))
    wi_scan_depth: int = 4
    wi_whole_word: bool = True
    wi_include_title: bool = False
    wi_title_template: str = DEFAULT_WI_TITLE_TEMPLATE
    an_template: str = DEFAULT_AN_TEMPLATE
    # With no user turn to anchor to, the AN goes at a line break at least
    # this many characters before the end of the prompt.
    an_fallback_chars: int = 500
    overflow: str = RUNNING_WINDOW
    keep_head_turns: int = 2  # trim_middle: opening turns that are kept
    thinking: bool = False
    effort: str | None = None  # the user's reasoning effort pick (None: not picked)
    # Empty Send in chat mode when the story ends with the model's turn / is
    # empty. "" disables the nudge (the request then ends without a user turn).
    continue_nudge: str = DEFAULT_CONTINUE_NUDGE
    begin_nudge: str = DEFAULT_BEGIN_NUDGE
    # The direction's wrapper; "" sends the direction's text bare.
    direction_template: str = DEFAULT_DIRECTION_TEMPLATE
    # The point of view line (section 5.1), by mode (`pov_line_<mode>`, and
    # `third_unnamed`); `{name}` is the protagonist's name.
    pov_lines: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_POV_LINES))
    # Added to one-off requests that write into the fields when a protagonist is set.
    pov_neutral_note: str = DEFAULT_NEUTRAL_NOTE


@dataclass
class SourceSpan:
    source: str
    message: int | None  # index into messages (chat mode); None for text mode
    start: int
    end: int
    token_estimate: int
    role: str | None = None  # role of the message / turn the span belongs to

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "message": self.message,
            "start": self.start,
            "end": self.end,
            "token_estimate": self.token_estimate,
            "role": self.role,
        }


@dataclass
class PromptResult:
    mode: str
    messages: list[dict[str, str]]  # chat mode, resolved: what is sent ([] in text mode)
    template: list[dict[str, str]]  # same structure, placeholders unresolved
    source_map: list[SourceSpan]
    wi_fired: list[WIHit]
    dropped_turns: list[str]  # sources of history turns dropped for budget, in story order
    token_estimate: int
    budget: int | None
    estimated: bool = True  # token counts are estimates
    warnings: list[str] = field(default_factory=list)
    prompt: str | None = None  # text mode, resolved: what is sent
    template_prompt: str | None = None  # text mode, placeholders unresolved
    stop: list[str] = field(default_factory=list)  # text mode: the preset's stop sequences
    direction: str | None = None  # the direction placed in the prompt (section 5), for the reply's meta
    an_anchor: str | None = None  # where the Author's Note is (6.3), for the Inspector

    def spans_for(self, source: str) -> list[SourceSpan]:
        return [s for s in self.source_map if s.source == source]

    def text_of(self, span: SourceSpan) -> str:
        if span.message is None:
            return (self.prompt or "")[span.start : span.end]
        return self.messages[span.message]["content"][span.start : span.end]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "prompt": self.prompt,
            "template_prompt": self.template_prompt,
            "stop": list(self.stop),
            "messages": [dict(m) for m in self.messages],
            "template": [dict(m) for m in self.template],
            "source_map": [s.to_dict() for s in self.source_map],
            "wi_fired": [h.to_dict() for h in self.wi_fired],
            "dropped_turns": list(self.dropped_turns),
            "token_estimate": self.token_estimate,
            "budget": self.budget,
            "estimated": self.estimated,
            "warnings": list(self.warnings),
            "direction": self.direction,
            "an_anchor": self.an_anchor,
        }


# The context breakdown (2026-12-17, section 10.1): what fills the prompt, by
# source, from the same estimate as the meter. Sources not named here, and the
# text with no source (role tags, joiners, message overhead), go into one row,
# so the rows add up to the result's total.
_BREAKDOWN_ROWS: tuple[tuple[str, str], ...] = (
    ("instructions", "AI Instructions"),
    ("plot_essentials", "Plot Essentials"),
    ("outline", "Outline"),
    ("summary", "Story summary"),
    ("lore", "Lore entries"),
    ("authors_note", "Author's Note"),
    ("direction", "Direction"),
    ("system_prompt", "System prompt"),
    ("creator_guide", "Creator guide"),
    ("planning_prompt", "Planning prompt"),
    ("reference", "Story reference"),
    ("pending_input", "Text in the input box"),
)
_OTHER = "other"


def _breakdown_key(source: str) -> tuple[str, str | None]:
    """(row key, Lore entry id or None) for one source of the map."""
    head, _, rest = source.partition(":")
    if head == "label" and not rest.startswith("scene:"):  # a field's heading counts with the field
        return _breakdown_key(rest)[0], None
    if head in ("reference", "plan_ref", "transcript") or source.startswith(("label:scene:", "earlier")):
        return "reference", None
    if head in ("world_info", "world_info_title"):
        return "lore", rest
    if head == "summary":
        return "summary", None
    if source in ("authors_note", "mode", "pov"):
        return "authors_note", None
    if source in dict(_BREAKDOWN_ROWS):
        return source, None
    return _OTHER, None


def context_breakdown(result: PromptResult, summarized: set[str] | frozenset[str] = frozenset()) -> dict[str, Any]:
    """What fills `result`, by source: {"total", "system": [rows], "turns": {...}}.

    A row is {key, label, tokens, count?}; rows with no tokens are left out,
    largest first. `summarized`: the sources (`turn:<id>`) of the turns
    covered by a summary. Turns: sent turns not summarized, summarized turns
    still sent (counts and tokens), the previous scene's turns (chronicles),
    and the turns left out to fit (`dropped`). Tokens of a reasoning span count
    with its turn. The rows plus `other` add up to `total`.
    """
    rows: dict[str, int] = {}
    lore: set[str] = set()
    turns: dict[str, dict[str, int]] = {}  # kind -> {"tokens", "count"}
    seen: dict[str, str] = {}  # turn source -> kind
    for span in result.source_map:
        head, _, rest = span.source.partition(":")
        if head in ("turn", "reasoning", "continuity"):
            src = f"turn:{rest}" if head != "continuity" else span.source
            kind = "previous_scene" if head == "continuity" else ("summarized" if src in summarized else "unsummarized")
            t = turns.setdefault(kind, {"tokens": 0, "count": 0})
            t["tokens"] += span.token_estimate
            if src not in seen:
                seen[src] = kind
                t["count"] += 1
            continue
        key, entry = _breakdown_key(span.source)
        rows[key] = rows.get(key, 0) + span.token_estimate
        if entry:
            lore.add(entry)
    total = result.token_estimate
    counted = sum(rows.values()) + sum(t["tokens"] for t in turns.values())
    rows[_OTHER] = rows.get(_OTHER, 0) + total - counted
    if rows[_OTHER] < 0:  # per-span rounding up: take the excess off the largest row
        excess = -rows[_OTHER]
        rows[_OTHER] = 0
        big = max((k for k in rows if k != _OTHER), key=lambda k: rows[k], default=None)
        if big is not None:
            rows[big] -= excess
    labels = dict(_BREAKDOWN_ROWS)
    system = [{"key": k, "label": labels[k], "tokens": rows[k], **({"count": len(lore)} if k == "lore" else {})}
              for k in labels if rows.get(k, 0) > 0]
    system.sort(key=lambda r: -r["tokens"])
    dropped = list(result.dropped_turns)
    return {
        "total": total,
        "system": system,
        "other": rows[_OTHER],
        "turns": {
            kind: turns.get(kind, {"tokens": 0, "count": 0}) for kind in ("unsummarized", "summarized", "previous_scene")
        } | {
            "dropped": len(dropped),
            "dropped_summarized": sum(1 for d in dropped if d in summarized),
        },
    }


# --------------------------------------------------------------------------- #
# Internal representation
# --------------------------------------------------------------------------- #


@dataclass
class _Part:
    text: str = ""
    source: str | None = None  # None = structural separator, not in the map
    placeholder: str | None = None


@dataclass
class _Block:
    """One history-level unit: a turn, pending input, the AN, or the generation point."""

    role: str
    parts: list[_Part]
    source: str
    protected: bool = False
    # Text mode: rendered without role tags (the generation point and a
    # continued turn bring their own opening tag). Never merged.
    raw: bool = False
    # The continue nudge repeated between two consecutive assistant turns
    # (6.1 step 2). Not a story turn: an Author's Note anchor (6.3), dropped
    # with the reply after it, left out of the script context text.
    history_nudge: bool = False
    # Chronicles (section 20): a turn of the previous scene (or the note
    # before them), carried in for continuity. Never an Author's Note anchor,
    # dropped before any turn of the scene itself.
    continuity: bool = False
    # A turn covered by a summary (2026-11-27, section 10.1): sent while there
    # is room, dropped before any turn that is not summarized.
    summarized: bool = False


@dataclass
class _Msg:
    role: str
    parts: list[tuple[str, str | None]]  # resolved (text, source)
    raw: bool = False


def _resolve_parts(parts: list[_Part], resolve: Resolver) -> list[tuple[str, str | None]]:
    out: list[tuple[str, str | None]] = []
    for p in parts:
        if p.placeholder is not None:
            text = resolve(p.placeholder)
            if text:
                out.append((text, f"preset:{p.placeholder}"))
        elif p.text:
            out.append((p.text, p.source))
    return out


def _cost(parts: list[_Part], resolve: Resolver, estimator: Estimator) -> int:
    text = "".join(t for t, _ in _resolve_parts(parts, resolve))
    return estimator(text) + MESSAGE_OVERHEAD if text else 0


def chat_resolver(preset: Mapping[str, Any] | None, *, thinking: bool, continue_last: bool) -> Resolver:
    """Placeholder values for Chat Completions, taken from the preset only."""
    preset = preset or {}
    reasoning = preset.get("reasoning") or {}
    chat = preset.get("chat_mode") or {}

    def resolve(name: str) -> str:
        if name == PH_THINK_TRIGGER:
            return (reasoning.get("thinking_trigger_in_system") or "") if thinking else ""
        if name == PH_GENERATION_PREFILL:
            if continue_last:
                return ""  # the continued assistant turn is the prefill
            return chat.get("prefill_thinking" if thinking else "prefill_no_thinking") or ""
        if name == PH_EFFORT_HEADER:
            return ""  # chat mode: the server's template renders the effort
        raise PromptError(f"unknown placeholder {name!r}")

    return resolve


def effort_header_text(preset: Mapping[str, Any] | None, *, thinking: bool, effort: str | None) -> str:
    """Text mode: `text_mode.effort_header` with `{effort}` filled in, or "".

    The user's pick when thinking is on and an effort is picked, otherwise
    `text_mode.effort_default`. Rendered with thinking on or off, as the
    official GLM-5.3 template always writes the line.
    """
    tm = (preset or {}).get("text_mode") or {}
    header = tm.get("effort_header")
    if not header:
        return ""
    r = (preset or {}).get("reasoning") or {}
    if thinking and effort is None:
        effort = r.get("default_effort")  # the preset's pick (2026-11-26)
    value = effort if thinking and effort is not None else tm.get("effort_default") or ""
    values = ((preset or {}).get("reasoning") or {}).get("effort_values") or []
    if values and value not in values:
        raise PromptError(f"effort {value!r} is not one of {values}")
    return header.replace("{effort}", (tm.get("effort_labels") or {}).get(value, value))


def text_resolver(
    preset: Mapping[str, Any] | None,
    *,
    thinking: bool,
    continue_last: bool,
    continue_reasoning: bool = False,
    effort: str | None = None,
) -> Resolver:
    """Placeholder values for Text Completions: the preset's `text_mode` tags.

    The generation point is `generation_prefix_thinking/_no_thinking`. When
    continuing a turn it opens that turn instead: the no-thinking prefix for
    reply text, the thinking prefix (plus the open tag if the prefix does not
    end with it) for a cut-off reasoning.
    """
    preset = preset or {}
    tm = preset.get("text_mode")
    if not tm:
        raise PromptError("the preset has no text_mode template: Text Completions is not available for it")
    reasoning = preset.get("reasoning") or {}
    prefix_thinking = tm.get("generation_prefix_thinking") or ""
    prefix_plain = tm.get("generation_prefix_no_thinking") or ""
    effort_header = effort_header_text(preset, thinking=thinking, effort=effort)

    def resolve(name: str) -> str:
        if name in TEXT_TAGS:
            return tm.get(name) or ""
        if name == PH_EFFORT_HEADER:
            return effort_header
        if name == PH_THINK_TRIGGER:
            return (reasoning.get("thinking_trigger_in_system") or "") if thinking else ""
        if name == PH_GENERATION_PREFILL:
            if continue_last:
                return prefix_thinking if continue_reasoning else prefix_plain
            return prefix_thinking if thinking else prefix_plain
        if name == PH_THINK_OPEN:
            open_tag = reasoning.get("think_open") or ""
            if not open_tag or prefix_thinking.endswith(open_tag):
                return ""
            return open_tag + "\n"
        raise PromptError(f"unknown placeholder {name!r}")

    return resolve


def template_resolver(name: str) -> str:
    return placeholder_token(name)


# --------------------------------------------------------------------------- #
# Assembly steps
# --------------------------------------------------------------------------- #


def _system_parts(
    tale: Tale, hits: list[WIHit], settings: PromptSettings, entries: Sequence[WorldInfoEntry],
    outline: str | None = None, summaries: Sequence[SummaryRange] = (),
) -> list[_Part]:
    ctx = tale.context
    blocks: list[list[_Part]] = []

    def labeled(key: str, body: list[_Part]) -> list[_Part]:
        label = settings.labels.get(key, "")
        if not label:
            return body
        return [_Part(label, f"label:{key}"), _Part(LABEL_JOINER), *body]

    for key, text in (
        ("instructions", ctx.instructions),
        ("plot_essentials", ctx.plot_essentials),
        ("outline", outline or ""),
    ):
        if text.strip():
            blocks.append(labeled(key, [_Part(text, key)]))
    # The Story summary (2026-11-27): the opening text, then each summary of
    # older turns on the path, one paragraph each.
    paragraphs = story_summary_parts(ctx.summary, summaries)
    if paragraphs:
        body: list[_Part] = []
        for i, (text, source) in enumerate(paragraphs):
            if i:
                body.append(_Part(BLOCK_JOINER))
            body.append(_Part(text, source))
        blocks.append(labeled("summary", body))

    if hits:
        by_id = {e.id: e for e in entries}
        body: list[_Part] = []
        for i, hit in enumerate(hits):
            entry = by_id[hit.entry_id]
            if i:
                body.append(_Part(BLOCK_JOINER))
            if settings.wi_include_title and entry.title.strip():
                title = settings.wi_title_template.replace("{title}", entry.title)
                body.append(_Part(title, f"world_info_title:{entry.id}"))
            body.append(_Part(entry.content, f"world_info:{entry.id}"))
        blocks.append(labeled("world_info", body))

    parts = [_Part(placeholder=PH_THINK_TRIGGER)]
    for i, block in enumerate(blocks):
        if i:
            parts.append(_Part(BLOCK_JOINER))
        parts.extend(block)
    return parts


def _fit_budget(
    blocks: list[_Block],
    fixed_cost: int,
    available: int,
    settings: PromptSettings,
    resolve: Resolver,
    estimator: Estimator,
) -> tuple[list[_Block], list[str]]:
    """Drop history blocks until the prompt fits. Protected blocks are never dropped."""
    costs = [_cost(b.parts, resolve, estimator) for b in blocks]
    fixed = fixed_cost + sum(c for b, c in zip(blocks, costs) if b.protected)
    if fixed > available:
        raise BudgetError(
            f"context does not fit: the parts that are never dropped (system message, "
            f"Author's Note, direction, latest user turn) need ~{fixed} tokens, budget is {available}"
        )
    total = fixed + sum(c for b, c in zip(blocks, costs) if not b.protected)

    # History nudges are not dropped on their own: each goes with the reply after it.
    # A chronicle scene's continuity turns go first, oldest first, under both
    # strategies; their note goes with the last of them (section 20). Then the
    # summarized turns, oldest first (their summaries are in the system
    # message; section 10.1); the strategy acts on the turns after them.
    note = [i for i, b in enumerate(blocks) if b.continuity and b.source == "continuity_note"]
    carried = [i for i, b in enumerate(blocks) if b.continuity and not b.history_nudge and i not in note]
    summarized = [i for i, b in enumerate(blocks) if b.summarized and not b.history_nudge and not b.continuity]
    order = [i for i, b in enumerate(blocks) if not b.history_nudge and not b.continuity and not b.summarized]
    if settings.overflow == TRIM_MIDDLE:
        head = max(0, settings.keep_head_turns)
        order = order[head:] + order[:head]  # the head goes only when the middle is gone
    order = carried + summarized + order

    drop: set[int] = set()
    for i in order:
        if total <= available:
            break
        if not blocks[i].protected:
            total -= costs[i]
            drop.add(i)
            if i and blocks[i - 1].history_nudge:
                total -= costs[i - 1]
                drop.add(i - 1)
            if note and carried and all(j in drop for j in carried):
                total -= sum(costs[j] for j in note if j not in drop)
                drop.update(note)
    kept = _tidy_history_nudges([b for i, b in enumerate(blocks) if i not in drop])
    return kept, [blocks[i].source for i in sorted(drop)
                  if not blocks[i].history_nudge and blocks[i].source != "continuity_note"]


def _tidy_history_nudges(blocks: list[_Block]) -> list[_Block]:
    """After turns were dropped: a history nudge stays only before a reply and
    after another reply, or first in the history (user -> assistant is valid
    alternation). One left after a player turn would be merged into it."""
    out: list[_Block] = []
    for i, b in enumerate(blocks):
        if b.history_nudge:
            nxt = blocks[i + 1] if i + 1 < len(blocks) else None
            if nxt is None or nxt.role != "assistant" or (out and out[-1].role != "assistant"):
                continue
        out.append(b)
    return out


HISTORY_NUDGE_SOURCE = "continue_nudge:history"


def insert_history_nudges(blocks: Sequence[_Block], nudge: str) -> list[_Block]:
    """6.1 step 2: the continue nudge as a user message between two consecutive
    assistant turns, so each assistant message is exactly one reply. Merged,
    several replies read to the model as one long reply of its own (decided
    2026-11-20). An empty nudge keeps the old behavior (they are merged)."""
    out: list[_Block] = []
    for b in blocks:
        if b.history_nudge:
            continue  # inserted afresh
        # An Author's Note placed before a history nudge (6.3) sits between the
        # two replies: the nudge still goes right before the second.
        prev = next((o for o in reversed(out) if o.source not in AN_SOURCES), None)
        if nudge.strip() and b.role == "assistant" and prev is not None and prev.role == "assistant":
            out.append(_Block("user", [_Part(nudge, HISTORY_NUDGE_SOURCE)], HISTORY_NUDGE_SOURCE, history_nudge=True,
                              continuity=b.continuity))
        out.append(b)
    return out


# The Author's Note block (or the mode line and the POV line standing alone).
AN_SOURCES = ("authors_note", "mode", "pov")


def _place_authors_note(
    blocks: list[_Block], an: _Block, depth: int, fallback_chars: int, gen_nudge: bool = False
) -> list[_Block]:
    """Insert the AN. `depth` counts user-side messages back from the end
    (2026-11-27): user turns, the history nudges between consecutive replies,
    and, with `gen_nudge`, the continue / begin nudge at the generation point
    (added after `blocks` by `finish_prompt`).

    depth 0  appended to the latest of them (after the generation-point nudge:
             `finish_prompt` moves the AN there when it ends `blocks`).
    depth N  just before the Nth-from-last of them (clamped to the first one),
             so depth 1 is just before the latest user turn, or, during a run of
             Continue, just before the generation-point nudge.
    none at all: at a line break at least `fallback_chars` characters
             before the end (see _insert_at_line_break).
    """
    blocks = list(blocks)
    users = [i for i, b in enumerate(blocks) if b.role == "user"]
    if gen_nudge:
        users.append(len(blocks))  # the nudge follows the history
    if not users:
        return _insert_at_line_break(blocks, an, fallback_chars)
    if depth == 0:
        pos = len(blocks) if gen_nudge else users[-1] + 1
    else:
        pos = users[max(0, len(users) - depth)]
    blocks.insert(pos, an)
    return blocks


def _source_name(blocks: Sequence[_Block], i: int) -> str:
    b = blocks[i]
    if b.history_nudge:
        prev = next((blocks[j].source for j in range(i - 1, -1, -1) if blocks[j].role == "assistant"), None)
        return f"the continue nudge after {prev}" if prev else "the continue nudge"
    if b.source == "continue_nudge":
        return "the continue nudge at the generation point"
    if b.source == "begin_nudge":
        return "the begin nudge at the generation point"
    if b.source == "pending_input":
        return "the pending input"
    return b.source


def describe_an_anchor(blocks: Sequence[_Block]) -> str | None:
    """Where the Author's Note is, for the Inspector (6.3): "before turn:…",
    "before the continue nudge after turn:…", "appended to …", or at a line
    break. None when the prompt has no Author's Note."""
    i = next((k for k, b in enumerate(blocks) if b.source == "authors_note"), None)
    if i is None:
        return None
    skip = ("direction",)
    nxt = next((k for k in range(i + 1, len(blocks)) if blocks[k].source not in skip), None)
    if nxt is not None and blocks[nxt].role == "user":
        return f"before {_source_name(blocks, nxt)}"
    prev = next((k for k in range(i - 1, -1, -1) if blocks[k].source not in skip), None)
    if prev is not None and blocks[prev].role == "user":
        return f"appended to {_source_name(blocks, prev)}"
    return "at a line break (no user-side message to anchor to)"


def _insert_at_line_break(blocks: list[_Block], an: _Block, min_chars: int) -> list[_Block]:
    """Place the AN at the latest line boundary with >= min_chars of history after it.

    Boundaries are block starts and positions just after a newline. If the
    boundary is inside a turn, the turn is split there and the AN goes between
    the halves as its own user-side block, so it never lands inside an
    assistant message and never breaks a line of continuous text.
    """
    after = 0
    for i in range(len(blocks) - 1, -1, -1):
        block = blocks[i]
        if block.history_nudge:
            continue  # not story text: neither counted nor split
        text = "".join(p.text for p in block.parts)
        if len(block.parts) == 1 and block.parts[0].placeholder is None:
            pos = text.rfind("\n", 0, len(text) - 1)
            while pos != -1:
                split = pos + 1
                if after + len(text) - split >= min_chars:
                    src = block.parts[0].source
                    first = _Block(block.role, [_Part(text[:split], src)], block.source, block.protected)
                    second = _Block(block.role, [_Part(text[split:], src)], block.source, block.protected)
                    return blocks[:i] + [first, an, second] + blocks[i + 1 :]
                pos = text.rfind("\n", 0, pos)
        after += len(text)
        if after >= min_chars:
            if i and blocks[i - 1].history_nudge:
                i -= 1  # before the reply's nudge: the nudge stays right before its reply
            return blocks[:i] + [an] + blocks[i:]
    return [an] + blocks


def _group(system_parts: list[_Part], blocks: list[_Block], resolve: Resolver) -> list[_Msg]:
    """Resolve parts and merge consecutive same-role blocks into messages."""
    msgs: list[_Msg] = []
    sys_parts = _resolve_parts(system_parts, resolve)
    if sys_parts:
        msgs.append(_Msg("system", sys_parts))
    for block in blocks:
        parts = _resolve_parts(block.parts, resolve)
        if not parts:
            continue
        if msgs and msgs[-1].role == block.role and not block.raw and not msgs[-1].raw:
            msgs[-1].parts.extend([(TURN_JOINER, None), *parts])
        else:
            msgs.append(_Msg(block.role, parts, block.raw))
    return msgs


def _render_chat(msgs: list[_Msg], estimator: Estimator) -> tuple[list[dict[str, str]], list[SourceSpan]]:
    messages: list[dict[str, str]] = []
    spans: list[SourceSpan] = []
    for index, m in enumerate(msgs):
        content = ""
        for text, source in m.parts:
            start = len(content)
            content += text
            if source is not None:
                spans.append(SourceSpan(source, index, start, len(content), estimator(text), m.role))
        messages.append({"role": m.role, "content": content})
    return messages, spans


def _render_text(
    msgs: list[_Msg], resolve: Resolver, estimator: Estimator, *, effort_header: bool = False
) -> tuple[str, list[SourceSpan]]:
    """{bos}{effort_header}{system_open}...{system_close}{user_open}...{user_close}... then the generation point."""
    out: list[str] = []
    spans: list[SourceSpan] = []
    pos = 0

    def add(text: str, source: str | None, role: str | None) -> None:
        nonlocal pos
        if not text:
            return
        out.append(text)
        if source is not None:
            spans.append(SourceSpan(source, None, pos, pos + len(text), estimator(text), role))
        pos += len(text)

    add(resolve("bos"), "preset:bos", None)
    if effort_header:  # only presets that have one (keeps other templates unchanged)
        add(resolve(PH_EFFORT_HEADER), f"preset:{PH_EFFORT_HEADER}", None)
    for m in msgs:
        if not m.raw:
            add(resolve(f"{m.role}_open"), f"preset:{m.role}_open", m.role)
        for text, source in m.parts:
            add(text, source, m.role)
        if not m.raw:
            add(resolve(f"{m.role}_close"), f"preset:{m.role}_close", m.role)
    return "".join(out), spans


def _history_blocks(
    path_turns: Sequence[Turn], *, continue_last: bool, continue_reasoning: bool,
    source_prefix: str = "turn", wrap: str = "", continuity: bool = False,
) -> list[_Block]:
    """One block per turn with its stored role. Empty turns are skipped, except
    a continued last turn; a continued cut-off reasoning reopens the thinking.
    `wrap`: a template with `{text}` for the user turns (chronicles'
    `coauthor_turn_template`); `continuity`: the previous scene's turns."""
    blocks: list[_Block] = []
    before, _, after = wrap.partition("{text}") if wrap else ("", "", "")
    for i, turn in enumerate(path_turns):
        if turn.role not in ROLES:
            raise PromptError(f"turn {turn.id}: role {turn.role!r} cannot be sent")
        source = f"{source_prefix}:{turn.id}"
        continued = continue_last and i == len(path_turns) - 1
        if not continued and not turn.content.strip():
            continue
        if continued and continue_reasoning:
            reasoning = getattr(turn, "reasoning", None) or ""
            if turn.content.strip() or not reasoning.strip():
                raise PromptError("continue_reasoning needs a turn with reasoning and no reply text")
            parts = [_Part(placeholder=PH_THINK_OPEN), _Part(reasoning, f"reasoning:{turn.id}")]
        elif wrap and turn.role == "user":
            parts = [_Part(before, "coauthor_template"), _Part(turn.content, source), _Part(after, "coauthor_template")]
        else:
            parts = [_Part(turn.content, source)]
        blocks.append(_Block(turn.role, parts, source, continuity=continuity))
    return blocks


def _open_continued(blocks: list[_Block], path_turns: Sequence[Turn], text_mode: bool) -> None:
    """Resume: the last turn is the one continued; in text mode it is left open."""
    if not blocks or blocks[-1].role != "assistant" or blocks[-1].source != f"turn:{path_turns[-1].id}":
        raise PromptError("continue_last requires the path to end with an assistant turn")
    blocks[-1].protected = True
    if text_mode:  # opened by the generation prefix, left open
        blocks[-1].raw = True
        blocks[-1].parts.insert(0, _Part(placeholder=PH_GENERATION_PREFILL))


def make_resolver(
    preset: Mapping[str, Any] | None,
    text_mode: bool,
    *,
    thinking: bool,
    continue_last: bool,
    continue_reasoning: bool,
    effort: str | None = None,
) -> Resolver:
    if text_mode:
        return text_resolver(preset, thinking=thinking, continue_last=continue_last,
                             continue_reasoning=continue_reasoning, effort=effort)
    return chat_resolver(preset, thinking=thinking, continue_last=continue_last)


def header_cost(resolve: Resolver, estimator: Estimator) -> int:
    """Budget cost of the prompt-level preset text before the first message
    (text mode's effort header), counted like a role tag."""
    return _cost([_Part(placeholder=PH_EFFORT_HEADER)], resolve, estimator)


def _generation_block(text_mode: bool) -> _Block:
    return _Block("assistant", [_Part(placeholder=PH_GENERATION_PREFILL)], "generation_point", raw=text_mode)


def _finish(
    system_parts: list[_Part],
    blocks: list[_Block],
    gen_block: _Block,
    resolve: Resolver,
    *,
    preset: Mapping[str, Any] | None,
    text_mode: bool,
    continue_last: bool,
    hits: list[WIHit],
    dropped: list[str],
    available: int | None,
    warnings: list[str],
    estimator: Estimator,
) -> PromptResult:
    """Add the generation point and render (chat messages or a text prompt)."""
    # The generation prefill (a preset's assistant prefill, e.g. "<think>") goes
    # last, and only after a user message: never merged into an earlier
    # assistant turn, and the AN is always before it.
    # In text mode the generation prefix always goes last: it opens the
    # model's turn whatever came before.
    blocks = list(blocks)
    if not continue_last:
        if text_mode or (blocks and blocks[-1].role == "user"):
            blocks.append(gen_block)
        elif resolve(PH_GENERATION_PREFILL):
            warnings.append("preset prefill skipped: the prompt does not end with a user message")

    msgs = _group(system_parts, blocks, resolve)
    template_msgs = _group(system_parts, blocks, template_resolver)
    if text_mode:
        tm = (preset or {}).get("text_mode") or {}
        has_header = bool(tm.get("effort_header"))
        prompt, spans = _render_text(msgs, resolve, estimator, effort_header=has_header)
        template_prompt, _ = _render_text(template_msgs, template_resolver, estimator, effort_header=has_header)
        stop = [s for s in tm.get("stop") or [] if s]
        return PromptResult(
            mode="text",
            messages=[],
            template=[],
            source_map=spans,
            wi_fired=hits,
            dropped_turns=dropped,
            token_estimate=estimator(prompt),
            budget=available,
            warnings=warnings,
            prompt=prompt,
            template_prompt=template_prompt,
            stop=stop,
        )

    messages, spans = _render_chat(msgs, estimator)
    template, _ = _render_chat(template_msgs, estimator)
    total_tokens = sum(estimator(m["content"]) + MESSAGE_OVERHEAD for m in messages)
    if not any(m["role"] == "user" for m in messages):
        warnings.append("prompt contains no user message; some providers reject this")
    return PromptResult(
        mode="chat",
        messages=messages,
        template=template,
        source_map=spans,
        wi_fired=hits,
        dropped_turns=dropped,
        token_estimate=total_tokens,
        budget=available,
        warnings=warnings,
    )


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #


@dataclass
class Assembly:
    """A story prompt before its generation point is added and it is rendered
    (`finish_prompt`). The context script hook works between the two steps
    (script_context.py): it sees this as text and may replace `system_parts`
    and `blocks`."""

    system_parts: list[_Part]
    blocks: list[_Block]  # history after budget trimming and Author's Note placement
    nudge_block: _Block | None  # continue / begin nudge, or the Guided Retry request
    gen_block: _Block
    resolve: Resolver
    preset: Mapping[str, Any] | None
    text_mode: bool
    continue_last: bool
    hits: list[WIHit]
    dropped: list[str]
    available: int | None
    warnings: list[str]
    estimator: Estimator
    settings: PromptSettings
    authors_note: str | None  # the Author's Note text, when one is in `blocks`
    revision: bool = False
    # The direction for this reply (section 5), placed by `finish_prompt`
    # (never in `blocks`, so the context script does not see it), and its text.
    direction_block: _Block | None = None
    direction: str | None = None
    # Depth 0 with a generation-point nudge (6.3): the Author's Note ends
    # `blocks` and `finish_prompt` moves it after the nudge.
    an_after_nudge: bool = False


def build_prompt(
    tale: Tale,
    path_turns: Sequence[Turn],
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    **kwargs: Any,
) -> PromptResult:
    """Assemble the request payload for the next generation (see `assemble_prompt`)."""
    return finish_prompt(assemble_prompt(tale, path_turns, preset, connection_mode, budget, **kwargs))


def finish_prompt(a: Assembly) -> PromptResult:
    """Add the direction and the generation point and render the request."""
    blocks = list(a.blocks)
    tail: list[_Block] = []
    if a.an_after_nudge and a.nudge_block and blocks and blocks[-1].source in AN_SOURCES:
        tail = [blocks.pop()]
    blocks = _place_direction(blocks, a.direction_block, a.continue_last)
    if a.nudge_block:
        blocks.append(a.nudge_block)
    blocks += tail
    an_anchor = describe_an_anchor(blocks)
    result = _finish(
        a.system_parts, blocks, a.gen_block, a.resolve, preset=a.preset, text_mode=a.text_mode,
        continue_last=a.continue_last, hits=a.hits, dropped=a.dropped, available=a.available,
        warnings=list(a.warnings), estimator=a.estimator,
    )
    result.direction = a.direction if a.direction_block is not None else None
    result.an_anchor = an_anchor
    return result


def _place_direction(blocks: list[_Block], direction: _Block | None, continue_last: bool) -> list[_Block]:
    """6.1 step 4: the direction goes into the last user-side message before
    the generation point. It is a user block; `_group` merges it into the user
    message next to it:
    - Resume: just before the continued assistant turn (after the latest user
      turn or its history nudge);
    - otherwise at the end of the history: after the latest user turn (and a
      depth-0 Author's Note), or, when a nudge or a Guided Retry request
      follows (added by the caller), before it in the same message.
    Never in or after an assistant message or prefill."""
    if direction is None:
        return blocks
    if continue_last and blocks and blocks[-1].role == "assistant":
        return blocks[:-1] + [direction, blocks[-1]]
    return blocks + [direction]


def pov_line_of(context: Any, settings: PromptSettings | None = None) -> str | None:
    """The point of view line for `context` (a tale's Context; section 5.1), or None."""
    pov = getattr(context, "pov", None)
    if pov is None or pov.mode == "fields":
        return None
    lines = (settings or PromptSettings()).pov_lines
    return line_for(pov, protagonist(pov, context.world_info).name, lines)


def assemble_prompt(
    tale: Tale,
    path_turns: Sequence[Turn],
    preset: Mapping[str, Any] | None = None,
    connection_mode: str = "chat",
    budget: Budget | None = None,
    *,
    settings: PromptSettings | None = None,
    pending_input: str | None = None,
    continue_last: bool = False,
    continue_reasoning: bool = False,
    revision: Sequence[tuple[str, str]] | None = None,
    world_info: Sequence[WorldInfoEntry] | None = None,
    direction: str | None = None,
    outline: str | None = None,
    lead_turns: Sequence[Turn] = (),
    lead_note: str = "",
    lead_wrap: str = "",
    turn_wrap: str = "",
    mode_line: str | None = None,
    summarized_turns: str = "keep",
    estimator: Estimator = estimate_tokens,
) -> Assembly:
    """Assemble the prompt for the next generation, up to its generation point.

    path_turns     the visible story path (root excluded), oldest first.
                   Turns with empty content (e.g. a kept, thinking-only
                   partial) are skipped, except a turn being continued.
    pending_input  text not yet stored as a turn (e.g. for a live context
                   meter); treated as a final user turn and scanned for WI.
    continue_last  Generate More: the last turn must be an assistant turn and
                   is sent as the final (prefill) message to be continued.
                   In text mode it is left open after the generation prefix.
    continue_reasoning
                   with continue_last, text mode only: the last turn has no
                   reply text yet and its cut-off `reasoning` is continued
                   (the prompt ends inside the thinking section).
    revision       Guided Retry: (text, source) parts of the revision request,
                   sent as a final user message after the Author's Note. It is
                   part of the generation point: never stored, never dropped.
    world_info     the entries to trigger from (default: the tale's own);
                   with scripts, the user's entries with the scripts' cards
                   laid over them (script_state.effective_world_info).
    direction      a direction for this reply only (section 5), or None.
                   Protected; placed by `finish_prompt`. Directions stored on
                   earlier replies are never rendered in the history.
    Chronicle scenes (section 20; the defaults give a tale's prompt):
    outline        the scene outline, in the system message after Plot Essentials.
    lead_turns     the previous scene's last turns, before the scene's own, with
                   `lead_note` before them and `lead_wrap` on their user turns.
    turn_wrap      a `{text}` template for the scene's user turns.
    mode_line      one line stating the scene mode, right before the Author's
                   Note, at its position even when the note is off or empty.
    The point of view line (section 5.1) comes from `tale.context.pov`: after
    the mode line, right before the Author's Note, at its position even when
    the note is off or empty. None for `fields`.
    summarized_turns
                   "keep" (default): turns covered by a summary (section 10.1)
                   are sent while there is room and dropped first; "omit":
                   only the turns after the last summary (Summarize itself).
    """
    settings = settings or PromptSettings()
    if connection_mode not in MODES:
        raise PromptError(f"unknown connection mode {connection_mode!r}")
    if settings.overflow not in OVERFLOW_STRATEGIES:
        raise PromptError(f"unknown overflow strategy {settings.overflow!r}")
    text_mode = connection_mode == "text"
    if revision and (continue_last or (pending_input and pending_input.strip())):
        raise PromptError("a revision request cannot be combined with continue_last or pending input")
    if continue_reasoning:
        if not continue_last:
            raise PromptError("continue_reasoning requires continue_last")
        if not text_mode:
            raise PromptError("a cut-off reasoning can only be continued in Text Completions mode")

    # ---- history blocks -------------------------------------------------- #
    # The summaries on the path go into the Story summary (2026-11-27); the
    # turns they cover stay in the history, marked to be dropped first.
    summaries = summary_ranges(path_turns)
    if summarized_turns == "omit":
        path_turns = path_turns[summaries[-1].last + 1:] if summaries else path_turns
        covered: set[str] = set()
    else:
        covered = {f"turn:{t.id}" for r in summaries for t in path_turns[r.first:r.last + 1]}
    blocks = _history_blocks(path_turns, continue_last=continue_last, continue_reasoning=continue_reasoning,
                             wrap=turn_wrap)
    for b in blocks:
        b.summarized = b.source in covered
    lead = _history_blocks(lead_turns, continue_last=False, continue_reasoning=False, source_prefix="continuity",
                           wrap=lead_wrap, continuity=True)
    if lead:
        note = [_Block("user", [_Part(lead_note, "continuity_note")], "continuity_note", continuity=True)] \
            if lead_note.strip() else []
        blocks = note + lead + blocks

    depth = max(0, settings.wi_scan_depth)
    scan = [(b.source, "".join(p.text for p in b.parts)) for b in blocks[max(0, len(blocks) - depth) :]
            if b.source != "continuity_note"] if depth else []
    blocks = insert_history_nudges(blocks, settings.continue_nudge)
    if pending_input and pending_input.strip():
        if continue_last:
            raise PromptError("pending input cannot be combined with continue_last")
        blocks.append(_Block("user", [_Part(pending_input, "pending_input")], "pending_input"))
        scan.append(("pending_input", pending_input))

    if continue_last:
        _open_continued(blocks, path_turns, text_mode)

    # Empty Send: give the chat template a user turn to generate after. It is
    # part of the generation point (like the prefill), not a story turn: added
    # after the history by `finish_prompt`. It anchors the Author's Note (6.3).
    nudge_block: _Block | None = None
    own = [b for b in blocks if not b.continuity]  # a chronicle scene's own turns (all of a tale's)
    if revision:
        nudge_block = _Block("user", [_Part(t, src) for t, src in revision if t], "guided_retry", protected=True)
    elif not continue_last and (not own or blocks[-1].role != "user"):
        story = own or summaries  # summarized turns are story too
        nudge, source = (settings.continue_nudge, "continue_nudge") if story else (settings.begin_nudge, "begin_nudge")
        if nudge.strip():
            nudge_block = _Block("user", [_Part(nudge, source)], source, protected=True)

    users = [b for b in own if b.role == "user" and not b.history_nudge]
    if users:
        users[-1].protected = True

    # ---- system, AN, generation point ------------------------------------ #
    entries = list(tale.context.world_info if world_info is None else world_info)
    hits = trigger_world_info(entries, scan, whole_word=settings.wi_whole_word)
    system_parts = _system_parts(tale, hits, settings, entries, outline, summaries)

    an_cfg = tale.context.authors_note
    an_block: _Block | None = None
    an_parts: list[_Part] = []
    if mode_line and mode_line.strip():
        an_parts.append(_Part(mode_line, "mode"))
    pov_line = pov_line_of(tale.context, settings)
    if pov_line:
        if an_parts:
            an_parts.append(_Part(BLOCK_JOINER))
        an_parts.append(_Part(pov_line, "pov"))
    an_on = an_cfg.enabled and an_cfg.text.strip()
    if an_on:
        if an_parts:
            an_parts.append(_Part(BLOCK_JOINER))
        an_parts.append(_Part(settings.an_template.replace("{text}", an_cfg.text), "authors_note"))
    if an_parts:
        an_block = _Block("user", an_parts, "authors_note" if an_on else an_parts[0].source, protected=True)

    direction_block: _Block | None = None
    if direction is not None and direction.strip():
        template = settings.direction_template
        text = template.replace("{direction}", direction) if template else direction
        direction_block = _Block("user", [_Part(text, "direction")], "direction", protected=True)

    resolve = make_resolver(preset, text_mode, thinking=settings.thinking, continue_last=continue_last,
                            continue_reasoning=continue_reasoning, effort=settings.effort)
    gen_block = _generation_block(text_mode)

    # ---- budget ---------------------------------------------------------- #
    dropped: list[str] = []
    available = budget.available if budget is not None else None
    if available is not None:
        fixed = _cost(system_parts, resolve, estimator) + _cost(gen_block.parts, resolve, estimator)
        fixed += header_cost(resolve, estimator)
        if an_block:
            fixed += _cost(an_block.parts, resolve, estimator)
        if nudge_block:
            fixed += _cost(nudge_block.parts, resolve, estimator)
        if direction_block:
            fixed += _cost(direction_block.parts, resolve, estimator)
        blocks, dropped = _fit_budget(blocks, fixed, available, settings, resolve, estimator)

    # The continue / begin nudge at the generation point is an anchor (6.3,
    # 2026-11-27); the Guided Retry request is not.
    gen_nudge = nudge_block is not None and not revision
    if an_block:
        # Continuity turns are never anchors: the note goes among the scene's own turns.
        n_lead = next((i for i, b in enumerate(blocks) if not b.continuity), len(blocks))
        blocks = blocks[:n_lead] + _place_authors_note(blocks[n_lead:], an_block, an_cfg.depth,
                                                       settings.an_fallback_chars, gen_nudge=gen_nudge)

    warnings: list[str] = []
    if dropped:
        warnings.append(f"{len(dropped)} turn(s) dropped to fit the context budget ({settings.overflow})")
    return Assembly(
        system_parts=system_parts, blocks=blocks, nudge_block=nudge_block, gen_block=gen_block, resolve=resolve,
        preset=preset, text_mode=text_mode, continue_last=continue_last, hits=hits, dropped=dropped,
        available=available, warnings=warnings, estimator=estimator, settings=settings,
        authors_note=an_cfg.text if an_block and an_on else None, revision=bool(revision),
        direction_block=direction_block, direction=direction if direction_block else None,
        an_after_nudge=bool(an_block) and gen_nudge and an_cfg.depth == 0,
    )
