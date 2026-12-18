"""The field guide (section 22): field help, sections, the guide as prompt text."""

import re
from pathlib import Path

from tale_buffet.guide import (
    ANCHORS, FIELDS, GUIDE_MODES, GUIDE_PATH, TIPS, brief_text, guide_text, load_guide, parse_guide, split_sections,
    strip_examples,
)

STATIC = Path(__file__).resolve().parent.parent / "tale_buffet" / "static"


def test_all_seven_one_liners_are_found():
    g = load_guide()
    assert g.note is None
    assert set(g.help) == set(FIELDS) | set(ANCHORS) | set(TIPS) and len(FIELDS) == 7
    assert g.help["plot_essentials"].startswith("The core of the story the model must never lose")
    assert g.help["direction"] == "Guidance for the next reply only. It is never part of later prompts."
    assert all("**" not in v and "One line" not in v for v in g.help.values())
    assert g.anchors["outline"] == "outline" and g.anchors["authors_note"] == "author-s-note"


def test_sections_have_unique_anchors_and_skip_fenced_lines():
    g = parse_guide("# T\n\n## A\n\none\n\n```\n## not a heading\n```\n\n### A\n\ntwo\n")
    assert [(s.id, s.level, s.title) for s in g.sections] == [("a", 2, "A"), ("a-2", 3, "A")]
    assert "## not a heading" in g.sections[0].text


def test_examples_are_removed_cleanly():
    g = load_guide()
    full, bare = guide_text(g, "full"), guide_text(g, "full_no_examples")
    assert "```" in full and "```" not in bare
    assert len(bare) < len(full) * 0.8
    lines = [line.strip() for line in bare.splitlines()]
    # no orphan labels or explanations
    assert not any(line.startswith("**Example") for line in lines)
    for orphan in ("A place", "An item", "The truth: pinned", "At the start of *Still Water*:",
                   "(In this story `bracelet`", "The estrangement is shown", "Facts (→ Plot Essentials",
                   "A character sheet (→ cards)"):
        assert not any(line.startswith(orphan) for line in lines), orphan
    # the guidance itself stays
    for kept in ("## AI Instructions", "**One line:**", "**Rules that work**", "## Checklist", "**What to pin.**"):
        assert kept in bare
    assert "Funeral's at ten" in full and "Funeral's at ten" not in bare


def test_strip_examples_keeps_text_around_examples():
    text = ("## F\n\nIntro.\n\n**Example (good)**\n\n```\nx\n```\n\n**Example (to avoid)**\n\n```\ny\n```\n\n"
            "Why y is bad.\n\n**Length:** short.\n")
    out = strip_examples(text)
    assert out == "## F\n\nIntro.\n\n**Length:** short."


def test_prompt_text_is_tidy():
    bare = guide_text(load_guide(), "full_no_examples")
    assert not bare.startswith("# ")
    assert "\\[" not in bare and "1\\." not in bare
    assert not any(line != line.rstrip() for line in bare.splitlines())
    assert "  |" not in bare and "| :--- | :--- |" in bare  # table padding from an editor is collapsed


def test_missing_file_gives_empty_help_and_a_note(tmp_path):
    g = load_guide(tmp_path / "nope.md")
    assert g.help == {} and g.sections == [] and g.text == ""
    assert "could not be read" in g.note
    assert all(guide_text(g, m) == "" for m in GUIDE_MODES)
    assert g.view()["note"] == g.note


def test_guide_ships_in_the_app_folder():
    assert GUIDE_PATH.is_file() and GUIDE_PATH.parent.name == "guide"


# --------------------------------------------------------------------------- #
# The brief (docs/plans/2026-12-04-creator-brief.md)
# --------------------------------------------------------------------------- #

PRINCIPLE_LEADS = ("**Every fact lives in one place.**", "**Fields hold what stays true. Past events go to the Story summary.**",
                   "**Fields are POV-neutral.**", "**Instructions say how; facts say what.**", "**Shorter beats complete.**",
                   "**Write the answers down.**")


def test_the_brief_holds_the_rules():
    g = load_guide()
    brief = guide_text(g, "brief")
    for key in FIELDS:
        assert g.help[key].split(". ")[0] in brief, key  # each field's One line
    for i, lead in enumerate(PRINCIPLE_LEADS, 1):
        assert f"{i}. {lead}" in brief
    assert "1. **Every fact lives in one place.**\n2. **Fields hold" in brief  # one list
    assert "A fact repeated across fields" not in brief  # the leads only
    for kept in ("### Quick map: where does it go?", "| You want to tell the model… | Put it in |", "## Checklist",
                 "- [ ] **Budget:**", "**Rules that work**", "**Keys**", "**What to pin.**", "**Writing a card**",
                 "### What belongs to the scene, and what to the chronicle", "### Co-author or Player",
                 "Choose per scene.", "**Not for:**", "**When to write an opening text**",
                 "**Change it as the story moves.**"):
        assert kept in brief, kept


def test_the_brief_leaves_out_examples_and_the_rest():
    brief = guide_text(load_guide(), "brief")
    assert "```" not in brief and "<!--" not in brief
    assert not any(line.lstrip().startswith(">") for line in brief.splitlines())
    for gone in ("The example story", "Habits from AI Dungeon", "### Budget", "**Why it is strong.**", "**Depth.**",
                 "**Changes made by summaries.**", "**Script cards**", "**Summaries**", "### Ending a scene",
                 "From AI Dungeon:", "**How cards are found**"):
        assert gone not in brief, gone
    assert not brief.startswith("# ")


def test_the_brief_stays_compact():
    g = load_guide()
    brief = guide_text(g, "brief")
    sizes = {}
    for part in brief.split("\n## "):
        title = part.lstrip("# ").split("\n", 1)[0]
        sizes[title] = len(part)
    biggest = ", ".join(f"{t}: {n:,}" for t, n in sorted(sizes.items(), key=lambda x: -x[1])[:3])
    assert 8000 <= len(brief) <= 14000, f"the brief is {len(brief):,} characters; the largest sections: {biggest}"


def test_the_other_modes_and_the_viewer_have_no_markers():
    g = load_guide()
    bare, full = guide_text(g, "full_no_examples"), guide_text(g, "full")
    assert "The example story" not in bare and "```" not in bare
    assert not any(line.lstrip().startswith(">") for line in bare.splitlines())
    assert "The example story" in full and "```" in full
    for text in (bare, full, g.text, *(s["text"] for s in g.view()["sections"]), *g.help.values()):
        assert "<!--" not in text and "brief -->" not in text
    assert "<!-- brief -->" in g.raw


def test_markers_inline_and_on_their_own_lines():
    raw = ("# T\n\n## A\n\nintro\n\n1. <!-- brief -->**One.**<!-- /brief --> more\n"
           "2. <!-- brief -->**Two.**<!-- /brief --> more\n\n### B\n\n<!-- brief -->\n**One line:** b.\n<!-- /brief -->\n\n"
           "## C\n\nnothing\n\n## D\n\n<!-- brief -->\n- d\n<!-- /brief -->\n")
    assert brief_text(raw) == "## A\n\n1. **One.**\n2. **Two.**\n\n### B\n\n**One line:** b.\n\n## D\n\n- d"
    g = parse_guide(raw)
    assert g.brief_error is None and "<!--" not in g.text
    assert "1. **One.** more\n2. **Two.** more" in g.text and "### B\n\n**One line:** b.\n\n## C" in g.text
    assert [s.title for s in split_sections(g.text)] == ["A", "B", "C", "D"]


def test_malformed_markers_fall_back_with_a_note():
    head, tail = "# T\n\n## A\n\n- rule\n", "\n**Example (good)**\n\n```\nx\n```\n\nWhy x is good.\n"
    for markers, why in (("<!-- brief -->\n", "line 6: a brief marker is never closed"),
                         ("<!-- brief -->\n<!-- brief -->\n<!-- /brief -->\n", "line 7: a brief marker opens inside another"),
                         ("<!-- /brief -->\n", "line 6: a /brief marker closes nothing")):
        g = parse_guide(head + markers + tail)
        assert g.brief_error == why and why in g.note and "without its examples" in g.note
        assert guide_text(g, "brief") == guide_text(g, "full_no_examples") == "## A\n\n- rule"


# --------------------------------------------------------------------------- #
# Guide-only sections (docs/plans/2026-12-06-aid-export-guide.md)
# --------------------------------------------------------------------------- #

AID_SECTION = "Bringing a story from AI Dungeon"


def test_the_aid_export_section_is_for_people_only():
    g = load_guide()
    assert AID_SECTION in g.text and "aid2kobold.user.js" in g.text  # the field guide dialog shows it
    assert g.anchors["aid_export"] in {s["id"] for s in g.view()["sections"]}
    assert g.help["aid_export"].startswith("AI Dungeon has no export button for adventures.")
    for mode in GUIDE_MODES:
        text = guide_text(g, mode)
        assert AID_SECTION not in text and "aid2kobold" not in text and "guide-only" not in text, mode
        assert "---\n\n---" not in text, mode
    for text in (g.text, *(s["text"] for s in g.view()["sections"])):
        assert "guide-only" not in text


def test_guide_only_spans_leave_every_creator_text():
    raw = ("# T\n\n## A\n\n<!-- brief -->\n- a\n<!-- /brief -->\n\n<!-- guide-only -->\n## People\n\n"
           "<!-- brief -->\n- p\n<!-- /brief -->\n\nhow to\n<!-- /guide-only -->\n\n## C\n\n- c\n")
    g = parse_guide(raw)
    assert [s.title for s in g.sections] == ["A", "People", "C"] and "<!--" not in g.text
    assert guide_text(g, "brief") == "## A\n\n- a"
    for mode in ("full", "full_no_examples"):
        assert guide_text(g, mode) == "## A\n\n- a\n\n## C\n\n- c", mode


# --------------------------------------------------------------------------- #
# The ⓘ tips (docs/plans/2026-12-15-side-panel.md)
# --------------------------------------------------------------------------- #

def test_every_help_icon_has_a_tip():
    """Every data-help key the page uses (index.html, and helpIcon("…") in app.js) has a help entry."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    keys = set(re.findall(r'data-help="([a-z_]+)"', html)) | set(re.findall(r'helpIcon\("([a-z_]+)"\)', js))
    assert {"keys", "scripts", "packages", "an_depth", "pov", "creator", "scene_mode", "world_info"} <= keys
    help_ = load_guide().help
    assert sorted(k for k in keys if not help_.get(k)) == []


def test_tips_are_short_and_carry_the_panel_lines():
    g = load_guide()
    for key, text in g.help.items():
        if key != "aid_export":
            assert len(text.split()) <= 62, (key, len(text.split()))
    assert g.help["world_info"].endswith("only the entry is sent.")  # One line + In the panel
    assert "Depth says how far back" in g.help["authors_note"]
    assert "comma" in g.help["keys"] and "ignores case" in g.help["keys"] and "scan depth" in g.help["keys"]
    assert g.anchors["keys"] == "keys" and g.anchors["world_info"] == "lore"


def test_panel_lines_and_the_side_panel_section_are_for_people_only():
    g = load_guide()
    assert "**In the panel:**" in g.text and "## In the side panel" in g.text
    for mode in GUIDE_MODES:
        text = guide_text(g, mode)
        assert "In the panel:" not in text and "In the side panel" not in text and "guide-only" not in text, mode
    assert "Lore (called World Info in KoboldAI, Story Cards in AI Dungeon)" in guide_text(g, "full")
    assert "**Lore** (World Info in KoboldAI, Story Cards in AI Dungeon)" in guide_text(g, "brief")
    assert "## Lore" in guide_text(g, "brief") and "World Info" not in g.text.replace(
        "called World Info in KoboldAI", "").replace("(World Info in KoboldAI", "")
