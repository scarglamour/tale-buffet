"""Streaming thinking/reasoning parser (CLAUDE.md section 9). Pure, no I/O.

Splits model output into `reasoning` and `content`. Handles:

1. Reasoning in a separate field (`reasoning_content` / `reasoning`, in the
   streaming delta or a whole message). The server has then parsed the tags
   itself, so the main text is reply even if we expected to start inside the
   reasoning (implicit open / resume). The field wins: once it has been seen,
   thinking tags in the main text are kept as text and flagged (2026-12-04).
2. Inline `think_open ... think_close`.
3. Only `think_close`, because the opening tag was in the prompt/prefill or
   added by the server template (`implicit_open`: "always" when we know it,
   "auto" to detect it: text before a lone close tag is reclassified).
4. A bare remnant of stripped special tokens at the start (`strip_prefixes`,
   e.g. "thought\\n" for Gemma).
5. No reasoning at all.

A second thinking section after the reply has started (a runaway new turn)
is flagged with `runaway_at` (an index into the content); everything after it
is kept verbatim as content so the UI can offer to trim there.

Usage:
    p = ThinkingParser(config)
    for delta in stream:
        for event in p.feed_delta(delta):   # or p.feed(text) / p.feed_reasoning(text)
            ...render event...
    p.finish()
    out = p.result()

Resuming (Generate More): `ThinkingParser(config, resume="content")` continues
a reply that already has text, so an open/close tag is a runaway rather than
a new thinking section; `resume="reasoning"` continues a cut-off reasoning
(the prompt ended inside it). In both modes leading whitespace of the new
output is kept, so it can be appended to the stored text as is.

Events are deltas: "reasoning"/"content" append text; "reclassify" means all
content so far (event.text) moves to the reasoning; "runaway" marks the point
where a runaway section starts (its tag follows as a "content" event).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

IMPLICIT_OPEN = ("auto", "always", "never")

_REASONING = "reasoning"
_CONTENT = "content"
_RAW = "raw"  # after a runaway: no more tag interpretation


@dataclass
class ThinkingConfig:
    think_open: str | None = "<think>"
    think_close: str | None = "</think>"
    strip_prefixes: tuple[str, ...] = ()
    implicit_open: str = "auto"

    def __post_init__(self) -> None:
        if self.implicit_open not in IMPLICIT_OPEN:
            raise ValueError(f"implicit_open must be one of {IMPLICIT_OPEN}")
        self.think_open = self.think_open or None
        self.think_close = self.think_close or None
        self.strip_prefixes = tuple(p for p in self.strip_prefixes if p)

    @classmethod
    def from_preset(cls, preset: Mapping[str, Any] | None, *, prefilled_open: bool = False) -> ThinkingConfig:
        """Build from a preset's `reasoning` block.

        `prefilled_open`: the prompt itself ended with the open tag (e.g. a
        text-mode generation prefix "<|Assistant|><think>"), so the output
        starts inside the reasoning.
        """
        r = (preset or {}).get("reasoning") or {}
        return cls(
            think_open=r.get("think_open"),
            think_close=r.get("think_close"),
            strip_prefixes=tuple(r.get("strip_prefixes") or ()),
            implicit_open="always" if prefilled_open else r.get("implicit_open", "auto"),
        )


@dataclass(frozen=True)
class ParseEvent:
    kind: str  # "reasoning" | "content" | "reclassify" | "runaway"
    text: str = ""


@dataclass
class ParsedOutput:
    content: str
    reasoning: str | None
    runaway_at: int | None = None  # index in content where a runaway section starts
    reclassified: bool = False  # a lone close tag turned earlier content into reasoning
    unterminated_reasoning: bool = False  # output ended inside the reasoning
    flags: list[str] = field(default_factory=list)

    def trimmed_content(self) -> str:
        """Content cut at the runaway point (what "trim" in the UI produces)."""
        if self.runaway_at is None:
            return self.content
        return self.content[: self.runaway_at].rstrip()


RESUME = (None, "content", "reasoning")


class ThinkingParser:
    def __init__(self, config: ThinkingConfig | None = None, *, resume: str | None = None):
        if resume not in RESUME:
            raise ValueError(f"resume must be one of {RESUME}")
        self.cfg = config or ThinkingConfig()
        self.resume = resume
        self._buf = ""
        self._reasoning: list[str] = []
        self._content: list[str] = []
        self._content_len = 0
        starts_inside = self.cfg.implicit_open == "always" and self.cfg.think_close is not None
        self._state = _REASONING if starts_inside else _CONTENT
        # Inside the reasoning only because the prompt opened it; a separate
        # reasoning field from the server overrides that assumption.
        self._assumed_inside = starts_inside or resume == "reasoning"
        self._main_seen = False
        self._prefix_done = not self.cfg.strip_prefixes
        self._reasoning_started = False
        self._content_started = False
        self._seen_open = False
        self._closed = False
        self._finished = False
        self._runaway_at: int | None = None
        self._reclassified = False
        self._dropped_tags = 0
        self._field_seen = False  # reasoning came in a separate field: tags in the text stay text
        if resume == "content":
            self._state = _CONTENT
            self._content_started = True
            self._closed = True  # a close tag now is a runaway, not case 3
            self._prefix_done = True
        elif resume == "reasoning":
            self._state = _REASONING
            self._reasoning_started = True
            self._seen_open = True
            self._prefix_done = True

    # ------------------------------------------------------------------ #
    # Input
    # ------------------------------------------------------------------ #

    def feed(self, text: str) -> list[ParseEvent]:
        """Feed a chunk of the main output text."""
        if self._finished:
            raise RuntimeError("parser already finished")
        if not text:
            return []
        self._main_seen = True
        self._buf += text
        return self._process(final=False)

    def feed_reasoning(self, text: str) -> list[ParseEvent]:
        """Feed reasoning that arrived in a separate field (case 1)."""
        if not text:
            return []
        if self._assumed_inside and not self._main_seen and self._state == _REASONING:
            self._state = _CONTENT  # the server separates: main text is the reply
            self._closed = True
        self._assumed_inside = False
        self._field_seen = True
        if not self._reasoning_started:
            text = text.lstrip()
            if not text:
                return []
            self._reasoning_started = True
        self._reasoning.append(text)
        return [ParseEvent("reasoning", text)]

    def feed_delta(self, delta: Mapping[str, Any]) -> list[ParseEvent]:
        """Feed one OpenAI-style streaming delta (`choices[0].delta`), or a
        whole non-streamed `choices[0].message` (same field names)."""
        events: list[ParseEvent] = []
        # Some servers send the same reasoning text under both names in one
        # delta (the old field kept as an alias): it is taken once.
        for key in ("reasoning_content", "reasoning"):
            value = delta.get(key)
            if isinstance(value, str) and value:
                events += self.feed_reasoning(value)
                break
        content = delta.get("content")
        if isinstance(content, str):
            events += self.feed(content)
        return events

    def finish(self) -> list[ParseEvent]:
        """Flush buffered text (an incomplete tag at the end is just text)."""
        if self._finished:
            return []
        events = self._process(final=True)
        self._finished = True
        return events

    # ------------------------------------------------------------------ #
    # Output
    # ------------------------------------------------------------------ #

    @property
    def content(self) -> str:
        return "".join(self._content)

    @property
    def reasoning(self) -> str:
        return "".join(self._reasoning)

    def result(self) -> ParsedOutput:
        content = self.content.rstrip()
        reasoning = (self.reasoning.rstrip() if self.resume == "reasoning" else self.reasoning.strip()) or None
        unterminated = self._state == _REASONING and self._finished and (
            self._seen_open or self.cfg.implicit_open == "always"
        )
        flags: list[str] = []
        if self._runaway_at is not None:
            flags.append("runaway: a second thinking section after the reply (check stop/EOS settings)")
        if unterminated:
            flags.append("reasoning was never closed; the output may contain no reply")
        if self._reclassified:
            flags.append("close tag without open tag: earlier text was treated as reasoning")
        if self._dropped_tags:
            flags.append(f"{self._dropped_tags} stray thinking tag(s) removed before the reply")
        if self._field_seen and any(t and t in content for t in (self.cfg.think_open, self.cfg.think_close)):
            flags.append("reasoning came in a separate field, and the reply also contains thinking tags:"
                         " the field was used and the tags were left in the text")
        return ParsedOutput(
            content=content,
            reasoning=reasoning,
            runaway_at=None if self._runaway_at is None else min(self._runaway_at, len(content)),
            reclassified=self._reclassified,
            unterminated_reasoning=unterminated,
            flags=flags,
        )

    # ------------------------------------------------------------------ #
    # State machine
    # ------------------------------------------------------------------ #

    def _active_tags(self) -> list[tuple[str, Callable[[str, list[ParseEvent]], None]]]:
        open_, close = self.cfg.think_open, self.cfg.think_close
        tags: list[tuple[str, Callable[[str, list[ParseEvent]], None]]] = []
        if self._field_seen and self._state == _CONTENT:
            return tags  # the separate field is the reasoning: tags in the text are text
        if self._state == _REASONING:
            if close:
                tags.append((close, self._on_close_in_reasoning))
        elif self._state == _CONTENT:
            if open_:
                tags.append((open_, self._on_open_in_content))
            if close:
                tags.append((close, self._on_close_in_content))
        return tags

    def _process(self, final: bool) -> list[ParseEvent]:
        events: list[ParseEvent] = []
        while True:
            if not self._prefix_done and not self._strip_prefix(final):
                break  # need more text to decide
            tags = self._active_tags()
            best: tuple[int, str, Callable[[str, list[ParseEvent]], None]] | None = None
            for tag, action in tags:
                i = self._buf.find(tag)
                if i != -1 and (best is None or i < best[0]):
                    best = (i, tag, action)
            if best is not None:
                i, tag, action = best
                self._emit(self._buf[:i], events)
                self._buf = self._buf[i + len(tag) :]
                action(tag, events)
                continue
            keep = 0 if final else _partial_tag_suffix(self._buf, [t for t, _ in tags])
            self._emit(self._buf[: len(self._buf) - keep], events)
            self._buf = self._buf[len(self._buf) - keep :]
            break
        return events

    def _strip_prefix(self, final: bool) -> bool:
        """Remove a configured remnant at the very start. False = wait for more text."""
        stripped = self._buf.lstrip()
        for prefix in self.cfg.strip_prefixes:
            if stripped.startswith(prefix):
                self._buf = stripped[len(prefix) :]
                self._prefix_done = True
                return True
        if not final and any(p.startswith(stripped) for p in self.cfg.strip_prefixes):
            return False
        self._prefix_done = True
        return True

    def _emit(self, text: str, events: list[ParseEvent]) -> None:
        if not text:
            return
        if self._state == _REASONING:
            if not self._reasoning_started:
                text = text.lstrip()
                if not text:
                    return
                self._reasoning_started = True
            self._reasoning.append(text)
            events.append(ParseEvent("reasoning", text))
            return
        if self._state == _CONTENT and not self._content_started:
            text = text.lstrip()
            if not text:
                return
            self._content_started = True
        self._content.append(text)
        self._content_len += len(text)
        events.append(ParseEvent("content", text))

    def _on_close_in_reasoning(self, tag: str, events: list[ParseEvent]) -> None:
        self._state = _CONTENT
        self._closed = True

    def _on_open_in_content(self, tag: str, events: list[ParseEvent]) -> None:
        if self._content_started:
            self._runaway(tag, events)
            return
        self._state = _REASONING
        self._seen_open = True
        if self._reasoning_started:  # a second thinking block before any reply
            self._reasoning.append("\n\n")
            events.append(ParseEvent("reasoning", "\n\n"))

    def _on_close_in_content(self, tag: str, events: list[ParseEvent]) -> None:
        if self.cfg.implicit_open == "auto" and not self._seen_open and not self._closed:
            # Case 3 detected: the open tag was in the prompt. Everything so far was reasoning.
            moved = self.content
            self._content.clear()
            self._content_len = 0
            self._content_started = False
            self._closed = True
            self._reclassified = True
            if moved:
                self._reasoning.append(moved)
                self._reasoning_started = True
            events.append(ParseEvent("reclassify", moved))
            return
        if self._content_started:
            self._runaway(tag, events)
            return
        self._dropped_tags += 1  # stray close before the reply: a delimiter remnant

    def _runaway(self, tag: str, events: list[ParseEvent]) -> None:
        self._runaway_at = self._content_len
        self._state = _RAW
        events.append(ParseEvent("runaway"))
        self._content.append(tag)
        self._content_len += len(tag)
        events.append(ParseEvent("content", tag))


def _partial_tag_suffix(text: str, tags: list[str]) -> int:
    """Length of the longest suffix of `text` that is a proper prefix of a tag."""
    best = 0
    for tag in tags:
        for k in range(min(len(tag) - 1, len(text)), best, -1):
            if text.endswith(tag[:k]):
                best = k
                break
    return best


def parse_complete(text: str, config: ThinkingConfig | None = None, reasoning: str | None = None) -> ParsedOutput:
    """Parse a non-streamed response."""
    p = ThinkingParser(config)
    if reasoning:
        p.feed_reasoning(reasoning)
    p.feed(text)
    p.finish()
    return p.result()


def parse_message(message: Mapping[str, Any], config: ThinkingConfig | None = None) -> ParsedOutput:
    """Parse a non-streamed `choices[0].message`: its `content`, and the
    reasoning from `reasoning_content` or `reasoning` when present."""
    p = ThinkingParser(config)
    p.feed_delta(message)
    p.finish()
    return p.result()


def replay(events: list[ParseEvent]) -> tuple[str, str]:
    """Apply events in order -> (reasoning, content). What a streaming UI shows."""
    reasoning, content = "", ""
    for e in events:
        if e.kind == "reasoning":
            reasoning += e.text
        elif e.kind == "content":
            content += e.text
        elif e.kind == "reclassify":
            reasoning += content
            content = ""
    return reasoning, content
