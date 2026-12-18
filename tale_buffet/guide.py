"""The field guide (docs/SPEC.md section 22). Pure apart from `load_guide`,
which reads the file once.

`tale_buffet/guide/field-guide.md` (app folder, read-only to the app) is the
source of three things:

- each field's help text (the ⓘ tip): the paragraph starting with
  `**One line:**` in that field's section (`FIELDS` maps a field key to its
  section heading), followed by the paragraph starting `**In the panel:**`
  when the section has one (guide-only: how the side panel shows the field,
  never in the Creator's texts). `TIPS` adds ⓘ tips for controls that are not
  fields, read the same way from the guide-only section "In the side panel";
- the guide viewer (the `?` button): the whole text, split into sections by
  its `## ` / `### ` headings, with anchors;
- the Creator's prompt material (`guide_text`): the **brief** (the spans
  marked `<!-- brief -->` … `<!-- /brief -->`, under their headings), the
  guide without its examples, or all of it (`creator_guide`).

Brief markers are HTML comments: the viewer, the field help and every other
use get the text with them removed (`strip_markers`). Unbalanced markers
make the brief fall back to the guide without examples, with a note.

Spans marked `<!-- guide-only -->` … `<!-- /guide-only -->` are for people
(e.g. how to get an AI Dungeon export): the viewer shows them, and every
Creator text (brief, full_no_examples, full) leaves them out
(`drop_guide_only`).

A missing or unreadable file gives an empty guide (no help, no viewer text)
and a note; it never stops the app.
"""

from __future__ import annotations

import re
from functools import lru_cache
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import resource

GUIDE_PATH = resource("tale_buffet", "guide", "field-guide.md")  # paths.resource_root

# Field key -> the heading of its section (`## ` or `### `).
FIELDS: dict[str, str] = {
    "instructions": "AI Instructions",
    "plot_essentials": "Plot Essentials",
    "authors_note": "Author's Note",
    "world_info": "Lore",  # World Info, called Lore in the UI and the guide (2026-12-15)
    "summary": "Opening summary",  # the Story summary field, labelled so since 2026-12-17
    "outline": "Outline",
    "direction": "Direction",
}

_HEADING = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
_FENCE = re.compile(r"^\s*```")
_ONE_LINE = re.compile(r"^\*\*One line:\*\*\s*")
_PANEL_LINE = re.compile(r"^\*\*In the panel:\*\*\s*")
_MARKER = re.compile(r"<!--\s*(/?)brief\s*-->")
_MARKER_LINE = re.compile(r"^[ \t]*<!--\s*/?brief\s*-->[ \t]*\n?", re.M)
_LIST_ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+$")
_GUIDE_ONLY_LINE = re.compile(r"^[ \t]*<!--\s*/?guide-only\s*-->[ \t]*\n?", re.M)
_GUIDE_ONLY_SPAN = re.compile(r"<!--\s*guide-only\s*-->.*?(?:<!--\s*/guide-only\s*-->[ \t]*\n?|\Z)", re.S)

# Sections that are not a field but have an ⓘ somewhere (key -> heading); their
# help is the section's first paragraph.
ANCHORS: dict[str, str] = {
    "aid_export": "Bringing a story from AI Dungeon",
}

# The ⓘ tips of controls that are not a field (key -> heading, 2026-12-15): read
# like a field's (One line, then In the panel), from the guide-only section
# "In the side panel". They carry the side panel's former inline descriptions.
TIPS: dict[str, str] = {
    "keys": "Keys",
    "an_depth": "Author's Note depth",
    "pov": "Setup: point of view and protagonist",
    "pov_mode": "Point of view modes",  # the Point of view select's own ⓘ (2026-12-18)
    "creator": "Creator",
    "scene_mode": "Scene mode",
    "scripts": "Scripts on",
    "packages": "Manage scripts",
    "scripts_last_run": "Last run",
    "scripts_state": "State of a script",
}

GUIDE_MODES = ("brief", "full_no_examples", "full")
EXAMPLE_STORY = "The example story"  # the section full_no_examples leaves out (its heading starts so)


@dataclass(frozen=True)
class Section:
    id: str  # the anchor: the heading as a slug
    level: int  # 2 or 3
    title: str
    text: str  # the section's body (up to the next heading of any level)


@dataclass
class Guide:
    text: str = ""  # the file without brief markers ("" when missing)
    raw: str = ""  # the file as read, markers included
    sections: list[Section] = field(default_factory=list)
    help: dict[str, str] = field(default_factory=dict)  # field (or TIPS) key -> its ⓘ tip
    anchors: dict[str, str] = field(default_factory=dict)  # field key -> its section's anchor
    note: str | None = None  # why the guide is empty (missing / unreadable file), or its markers are unbalanced
    brief_error: str | None = None  # the marker problem: the brief falls back to full_no_examples

    def view(self) -> dict[str, Any]:
        """For the page: the text, the section list, the help per field."""
        return {
            "text": self.text,
            "sections": [{"id": s.id, "level": s.level, "title": s.title, "text": s.text} for s in self.sections],
            "help": dict(self.help),
            "anchors": dict(self.anchors),
            "note": self.note,
        }


def slug(title: str) -> str:
    """A heading as an anchor: lower case, words joined by `-`."""
    s = re.sub(r"[*_`]", "", title).casefold()
    s = re.sub(r"[^\w]+", "-", s).strip("-")
    return s or "section"


def split_sections(text: str) -> list[Section]:
    """The `## ` / `### ` sections of the guide, in order (fenced blocks are
    never read as headings). Anchors are made unique with `-2`, `-3`…"""
    out: list[Section] = []
    seen: dict[str, int] = {}
    current: tuple[int, str] | None = None
    body: list[str] = []
    fenced = False

    def close() -> None:
        if current is None:
            return
        level, title = current
        base = slug(title)
        n = seen.get(base, 0) + 1
        seen[base] = n
        out.append(Section(base if n == 1 else f"{base}-{n}", level, title, "\n".join(body).strip()))

    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        m = None if fenced else _HEADING.match(line)
        if m:
            close()
            current, body = (len(m.group(1)), m.group(2).strip()), []
            continue
        body.append(line)
    close()
    return out


def one_line(section_text: str, label: re.Pattern[str] = _ONE_LINE) -> str:
    """The paragraph starting with `**One line:**` (or another `label`), without the label ("" when none)."""
    lines = section_text.splitlines()
    for i, line in enumerate(lines):
        if label.match(line.strip()):
            para = [label.sub("", line.strip())]
            for nxt in lines[i + 1:]:
                if not nxt.strip():
                    break
                para.append(nxt.strip())
            return " ".join(p for p in para if p).strip()
    return ""


def tip_text(section_text: str) -> str:
    """A field's (or control's) ⓘ tip: its One line, then its In the panel line."""
    return " ".join(p for p in (one_line(section_text), one_line(section_text, _PANEL_LINE)) if p)


def first_paragraph(section_text: str) -> str:
    for para in re.split(r"\n\s*\n", section_text.strip()):
        if para.strip():
            return " ".join(line.strip() for line in para.splitlines()).replace("**", "")
    return ""


def parse_guide(raw: str) -> Guide:
    text = strip_markers(raw)
    sections = split_sections(text)
    guide = Guide(text=text, raw=raw, sections=sections)
    _, error = brief_spans(raw)
    if error:
        guide.brief_error = error
        guide.note = (f"The field guide's brief markers are unbalanced ({error}); "
                      "the Creator gets the guide without its examples instead.")
    by_title = {}
    for s in sections:
        by_title.setdefault(s.title.casefold(), s)
    for key, title in (*FIELDS.items(), *TIPS.items()):
        s = by_title.get(title.casefold())
        if s is None:
            continue
        guide.anchors[key] = s.id
        line = tip_text(s.text)
        if line:
            guide.help[key] = line
    for key, title in ANCHORS.items():
        s = by_title.get(title.casefold())
        if s is not None:
            guide.anchors[key] = s.id
            guide.help[key] = first_paragraph(s.text)
    return guide


def load_guide(path: str | Path = GUIDE_PATH) -> Guide:
    """Read the guide file. Missing or unreadable: an empty guide with a note."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        return Guide(note=f"The field guide could not be read ({path.name}: {e.strerror or e}); "
                          "field help and the guide viewer are empty.")
    return parse_guide(text)


@lru_cache(maxsize=1)
def default_guide() -> Guide:
    """The app's guide, read once per process."""
    return load_guide(GUIDE_PATH)


# --------------------------------------------------------------------------- #
# The guide as prompt text (the Creator, section 22)
# --------------------------------------------------------------------------- #

def _blocks(text: str) -> list[tuple[str, str]]:
    """The text as blocks: ("fence", lines), ("blank", ""), ("text", a paragraph)."""
    out: list[tuple[str, str]] = []
    para: list[str] = []
    fence: list[str] | None = None

    def flush() -> None:
        if para:
            out.append(("text", "\n".join(para)))
            para.clear()

    for line in text.splitlines():
        if fence is not None:
            fence.append(line)
            if _FENCE.match(line):
                out.append(("fence", "\n".join(fence)))
                fence = None
            continue
        if _FENCE.match(line):
            flush()
            fence = [line]
            continue
        if not line.strip():
            flush()
            continue
        para.append(line)
    flush()
    if fence is not None:  # an unclosed fence: kept as text
        out.append(("text", "\n".join(fence)))
    return out


def _is_label(block: str) -> bool:
    """A line that introduces an example: "**Example (good)**", "A place",
    "At the start of *Still Water*:", "The truth: pinned"."""
    if "\n" in block:
        return False
    s = block.strip()
    if s.startswith("**Example"):
        return True
    return len(s) <= 80 and not s.endswith(".") and not s.startswith(("#", "-", "|", ">", "*", "(")) \
        and not s.startswith("---")


def _is_explanation(block: str) -> bool:
    """A paragraph after an example that only talks about it."""
    s = block.strip()
    return not (s.startswith(("#", "---", "|", ">", "-")) or (_is_label(s) and not s.startswith("(")))


def strip_examples(text: str) -> str:
    """The guide without its examples: every fenced block, the label lines
    before it, and the paragraph after it that explains it."""
    blocks = _blocks(text)
    drop: set[int] = set()
    for i, (kind, _) in enumerate(blocks):
        if kind != "fence":
            continue
        drop.add(i)
        j = i - 1
        while j >= 0 and blocks[j][0] == "text" and j not in drop and _is_label(blocks[j][1]):
            drop.add(j)
            j -= 1
        k = i + 1
        if k < len(blocks) and blocks[k][0] == "text" and _is_explanation(blocks[k][1]):
            drop.add(k)
    kept = [b for i, (_, b) in enumerate(blocks) if i not in drop]
    return "\n\n".join(kept)


def _table_row(line: str) -> str:
    """A table row without the padding an editor adds to align columns: `| a | b |`, `| :--- | :--- |`."""
    if not line.lstrip().startswith("|"):
        return line
    cells = [c.strip() for c in line.strip().strip("|").split("|")]
    cells = [re.sub(r"^(:?)-{3,}(:?)$", r"\1---\2", c) for c in cells]
    return "| " + " | ".join(cells) + " |"


def _tidy(text: str) -> str:
    """For a prompt: no Markdown hard-break spaces, no `\\` escapes, no table padding, at most one blank line."""
    lines = [_table_row(re.sub(r"\\([\[\].\\])", r"\1", line.rstrip())) for line in text.splitlines()]
    out = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    return out.strip()


# --------------------------------------------------------------------------- #
# Brief markers
# --------------------------------------------------------------------------- #

def strip_markers(text: str) -> str:
    """The text without brief and guide-only markers (the spans' text stays): a
    line holding only a marker goes entirely, an inline brief marker is cut out."""
    return _MARKER.sub("", _MARKER_LINE.sub("", _GUIDE_ONLY_LINE.sub("", text)))


def drop_guide_only(text: str) -> str:
    """The text without its guide-only spans, markers included (an unclosed
    span runs to the end)."""
    return _GUIDE_ONLY_SPAN.sub("", text)


def _line_no(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def brief_spans(raw: str) -> tuple[list[tuple[int, int, int]], str | None]:
    """The marked spans as (open marker's start, content start, content end)
    offsets, in file order; or ([], what is wrong) when a marker is
    unclosed, nested, or closes nothing."""
    spans: list[tuple[int, int, int]] = []
    open_at: tuple[int, int] | None = None
    for m in _MARKER.finditer(raw):
        closing = bool(m.group(1))
        if not closing:
            if open_at is not None:
                return [], f"line {_line_no(raw, m.start())}: a brief marker opens inside another"
            open_at = (m.start(), m.end())
        else:
            if open_at is None:
                return [], f"line {_line_no(raw, m.start())}: a /brief marker closes nothing"
            spans.append((open_at[0], open_at[1], m.start()))
            open_at = None
    if open_at is not None:
        return [], f"line {_line_no(raw, open_at[0])}: a brief marker is never closed"
    return spans, None


def _headings(raw: str) -> list[tuple[int, int, str]]:
    """(offset, level, line) of each `## ` / `### ` heading outside fences."""
    out = []
    pos = 0
    fenced = False
    for line in raw.splitlines(keepends=True):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and _HEADING.match(line.rstrip("\r\n")):
            out.append((pos, len(_HEADING.match(line.rstrip("\r\n")).group(1)), line.strip()))
        pos += len(line)
    return out


def brief_text(raw: str) -> str | None:
    """The brief: each marked span under the `##` / `###` headings it sits
    under (a heading once, before its first span), spans apart by a blank
    line. A span that opens after a list marker on its line (`1. ` or `- `)
    keeps it, and such items on consecutive lines stay one list. None when
    the markers are unbalanced."""
    spans, error = brief_spans(raw)
    if error:
        return None
    heads = _headings(raw)
    parts: list[str] = []
    shown: set[int] = set()
    last_item_line = -2  # the line of the previous list-item span
    for open_at, start, end in spans:
        before = [h for h in heads if h[0] < open_at]
        h2 = next((h for h in reversed(before) if h[1] == 2), None)
        h3 = next((h for h in reversed(before) if h[1] == 3), None)
        if h3 is not None and h2 is not None and h3[0] < h2[0]:
            h3 = None  # a ### of an earlier section
        for h in (h2, h3):
            if h is not None and h[0] not in shown:
                shown.add(h[0])
                parts.append(h[2])
        line_start = raw.rfind("\n", 0, open_at) + 1
        prefix = raw[line_start:open_at]
        body = raw[start:end].strip()
        if not body:
            continue
        if _LIST_ITEM.match(prefix):
            body = prefix.strip() + " " + body
            line = _line_no(raw, open_at)
            if line == last_item_line + 1 and parts:
                parts[-1] += "\n" + body
            else:
                parts.append(body)
            last_item_line = line
            continue
        last_item_line = -2
        parts.append(body)
    return "\n\n".join(parts)


def _drop_section(text: str, title_start: str) -> str:
    """Without the `## ` section whose title starts with `title_start` (up to the next `## `)."""
    out: list[str] = []
    skipping = False
    fenced = False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        m = None if fenced else _HEADING.match(line)
        if m and len(m.group(1)) == 2:
            skipping = m.group(2).startswith(title_start)
        if not skipping:
            out.append(line)
    return "\n".join(out)


def _drop_blockquotes(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))


def guide_text(guide: Guide, mode: str = "full") -> str:
    """The guide for the Creator's system prompt (`creator_guide`, section 22):

    - `brief`: the marked spans under their headings (unbalanced markers:
      as `full_no_examples`);
    - `full_no_examples`: the guide without the example story section,
      blockquotes and the example blocks;
    - `full`: all of it.

    Never with markers; the title line is dropped (the prompt gives its own
    heading)."""
    if mode not in GUIDE_MODES:
        raise ValueError(f"unknown guide mode {mode!r}")
    raw = drop_guide_only(guide.raw)  # for people, never for the Creator
    if mode == "brief":
        brief = brief_text(raw)
        if brief is not None:
            return _tidy(brief)
        mode = "full_no_examples"
    text = strip_markers(raw)
    lines = text.splitlines()
    if lines and lines[0].startswith("# "):
        text = "\n".join(lines[1:])
    if mode == "full_no_examples":
        text = strip_examples(_drop_blockquotes(_drop_section(text, EXAMPLE_STORY)))
    return _tidy(text)


__all__ = ["ANCHORS", "EXAMPLE_STORY", "FIELDS", "GUIDE_MODES", "GUIDE_PATH", "Guide", "Section", "TIPS", "brief_spans", "brief_text",
           "default_guide", "drop_guide_only", "first_paragraph", "guide_text", "load_guide", "one_line", "parse_guide", "slug", "split_sections",
           "strip_examples", "strip_markers", "tip_text"]
