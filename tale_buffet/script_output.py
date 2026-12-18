"""What the output scripts did to a reply (section 18, 2026-12-18). Pure: no I/O.

    text = tidy_gaps(model_text, chain_text)   # no empty lines left where text was removed
    mark = output_mark(model_text, text)       # {"removed", "added"} or None

When the output chain removes text, the empty lines around it stay behind
(a removed first line leaves a blank line at the start, a removed paragraph
leaves two empty lines in a row). `tidy_gaps` removes them so the reply looks
as it would without the script. Text no script changed is never touched, and
text a script only added to (a longer result) is left as the script returned it.
"""

from __future__ import annotations

import difflib


def _blank(line: str) -> bool:
    return not line.strip()


def longest_blank_run(text: str) -> int:
    """The longest run of empty (or whitespace-only) lines between two lines of
    text: usually 1 (an empty line between paragraphs), 0 with single line breaks."""
    lines = text.split("\n")
    best = run = 0
    seen_text = False
    for line in lines:
        if _blank(line):
            run += 1
        else:
            if seen_text:
                best = max(best, run)
            seen_text, run = True, 0
    return best


def tidy_gaps(original: str, result: str) -> str:
    """`result` (the output chain's text) without the gaps removed text left:
    blank lines at the start and the end dropped (beyond those the model's
    text itself has there); inside, every run of empty
    lines shortened to the longest run in `original` (the model's text).
    Applied only when the result is shorter than the original."""
    if result == original or len(result) >= len(original):
        return result
    lines = result.split("\n")
    # The model's own edges stay (a reply that began with a line break, or
    # ended with one, still does); only blank lines beyond them go.
    lead, trail = _edge_blanks(original.split("\n"))
    r_lead, r_trail = _edge_blanks(lines)
    if r_lead == len(lines):  # nothing but blank lines left
        return ""
    head = lines[:min(lead, r_lead)]
    tail = lines[len(lines) - min(trail, r_trail):] if min(trail, r_trail) else []
    body = lines[r_lead:len(lines) - r_trail]
    limit = longest_blank_run(original)
    out: list[str] = []
    run = 0
    for line in body:
        if _blank(line):
            run += 1
            if run > limit:
                continue
        else:
            run = 0
        out.append(line)
    return "\n".join(head + out + tail)


def _edge_blanks(lines: list[str]) -> tuple[int, int]:
    """Blank lines at the start and at the end (all of them count as leading)."""
    lead = 0
    while lead < len(lines) and _blank(lines[lead]):
        lead += 1
    if lead == len(lines):
        return lead, 0
    trail = 0
    while _blank(lines[len(lines) - 1 - trail]):
        trail += 1
    return lead, trail


def _diff_counts(a: str, b: str) -> tuple[int, int]:
    """Characters removed from `a` and added in `b`: lines first, then the
    characters inside each changed block (fast on long replies)."""
    removed = added = 0
    la, lb = a.splitlines(keepends=True), b.splitlines(keepends=True)
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, la, lb, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        old, new = "".join(la[i1:i2]), "".join(lb[j1:j2])
        if tag == "delete":
            removed += len(old)
        elif tag == "insert":
            added += len(new)
        else:
            for t, x1, x2, y1, y2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
                if t in ("delete", "replace"):
                    removed += x2 - x1
                if t in ("insert", "replace"):
                    added += y2 - y1
    return removed, added


def output_mark(original: str, final: str) -> dict[str, int] | None:
    """`meta.script_output` for a reply: the characters the output chain removed
    from the model's text and added to it (after the tidy); None when unchanged."""
    if final == original:
        return None
    removed, added = _diff_counts(original, final)
    return {"removed": removed, "added": added}


def merge_marks(old: dict[str, int] | None, new: dict[str, int] | None) -> dict[str, int] | None:
    """Resume on a marked reply: the counts of both runs."""
    if old is None or new is None:
        return new or old
    return {"removed": old.get("removed", 0) + new["removed"], "added": old.get("added", 0) + new["added"]}
