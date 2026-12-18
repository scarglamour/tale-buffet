"""Guided Retry (CLAUDE.md section 11): the revision request. Pure, no I/O.

The request is an ephemeral user message added after the history that led
to the reply being revised. It is never stored as a turn; only the critique
is kept, in the new reply's `meta.guided_retry_critique`.

`render_revision` returns (text, source) parts so the inspector can show
which part is the template, the draft, the critique and the notes:
    guided_retry, guided_retry:draft, guided_retry:critique, guided_retry:notes
"""

from __future__ import annotations

import re

DEFAULT_TEMPLATE = """[OOC — revision request, not part of the story]
Your previous draft of the next reply was:
«{draft}»

Problem:
{critique}

{knowledge_notes_block}

Rewrite the reply to fix the problem. Fix the underlying issue, not just the
specific words mentioned: check every line against it. Do not substitute
another detail that has the same problem. Continue from the same point in
the story; output only the rewritten reply."""

# Inserted for {knowledge_notes_block} when knowledge notes are given.
DEFAULT_KNOWLEDGE_BLOCK = "Knowledge notes (what the characters do and do not know):\n{notes}"

REQUIRED = ("{draft}", "{critique}")
_SLOT = re.compile(r"\{(draft|critique|knowledge_notes_block)\}")

Part = tuple[str, str]


class GuidedRetryError(ValueError):
    pass


def validate_template(template: str) -> str:
    if not isinstance(template, str) or not template.strip():
        raise GuidedRetryError("the revision template is empty")
    missing = [slot for slot in REQUIRED if slot not in template]
    if missing:
        raise GuidedRetryError(f"the revision template must contain {' and '.join(missing)}")
    return template


def render_revision(
    template: str,
    draft: str,
    critique: str,
    notes: str = "",
    *,
    knowledge_block: str = DEFAULT_KNOWLEDGE_BLOCK,
) -> list[Part]:
    """Fill the template. Without notes, {knowledge_notes_block} and the line
    breaks after it are removed, so no empty gap is left."""
    validate_template(template)
    if not critique.strip():
        raise GuidedRetryError("describe the problem to fix (the critique is empty)")
    notes = notes.strip()
    if not notes:
        template = re.sub(r"\{knowledge_notes_block\}\n*", "", template)

    parts: list[Part] = []

    def literal(text: str) -> None:
        if text:
            parts.append((text, "guided_retry"))

    pos = 0
    for m in _SLOT.finditer(template):
        literal(template[pos : m.start()])
        slot = m.group(1)
        if slot == "draft":
            parts.append((draft, "guided_retry:draft"))
        elif slot == "critique":
            parts.append((critique.strip(), "guided_retry:critique"))
        else:
            before, _, after = knowledge_block.partition("{notes}")
            literal(before)
            parts.append((notes, "guided_retry:notes"))
            literal(after)
        pos = m.end()
    literal(template[pos:])
    return [(t, s) for t, s in parts if t]
