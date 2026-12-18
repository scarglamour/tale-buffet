"""style.css takes every color, font size and radius from a variable (SPEC section 13, Themes).

Colors are defined only in the light `:root` block and the dark
`:root[data-theme="dark"]` block; every color variable of the light block has a
dark value too. Fonts, sizes and radii are the same in both themes.
"""

from __future__ import annotations

import re
from pathlib import Path

CSS = Path(__file__).resolve().parent.parent / "tale_buffet" / "static" / "style.css"

LIGHT = ":root"
DARK = ':root[data-theme="dark"]'
NOT_COLORS = ("--fs-", "--radius", "--font-", "--sp-", "--story-")

# CSS named colors (CSS Color 4), plus the system colors' common names.
NAMED_COLORS = set("""
aliceblue antiquewhite aqua aquamarine azure beige bisque black blanchedalmond blue blueviolet brown
burlywood cadetblue chartreuse chocolate coral cornflowerblue cornsilk crimson cyan darkblue darkcyan
darkgoldenrod darkgray darkgreen darkgrey darkkhaki darkmagenta darkolivegreen darkorange darkorchid
darkred darksalmon darkseagreen darkslateblue darkslategray darkslategrey darkturquoise darkviolet
deeppink deepskyblue dimgray dimgrey dodgerblue firebrick floralwhite forestgreen fuchsia gainsboro
ghostwhite gold goldenrod gray green greenyellow grey honeydew hotpink indianred indigo ivory khaki
lavender lavenderblush lawngreen lemonchiffon lightblue lightcoral lightcyan lightgoldenrodyellow
lightgray lightgreen lightgrey lightpink lightsalmon lightseagreen lightskyblue lightslategray
lightslategrey lightsteelblue lightyellow lime limegreen linen magenta maroon mediumaquamarine
mediumblue mediumorchid mediumpurple mediumseagreen mediumslateblue mediumspringgreen mediumturquoise
mediumvioletred midnightblue mintcream mistyrose moccasin navajowhite navy oldlace olive olivedrab
orange orangered orchid palegoldenrod palegreen paleturquoise palevioletred papayawhip peachpuff peru
pink plum powderblue purple rebeccapurple red rosybrown royalblue saddlebrown salmon sandybrown
seagreen seashell sienna silver skyblue slateblue slategray slategrey snow springgreen steelblue tan
teal thistle tomato turquoise violet wheat white whitesmoke yellow yellowgreen
canvas canvastext buttonface buttontext highlight highlighttext graytext linktext field fieldtext
""".split())
COLOR_FUNC = re.compile(r"\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color)\(", re.I)
HEX = re.compile(r"#[0-9a-fA-F]{3,8}\b")
WORD = re.compile(r"(?<![-\w])([a-zA-Z]+)(?![-\w(])")
SIZE = re.compile(r"(?<![-\w/.])\d*\.?\d+(?:px|em|rem|pt|%|vw|vh)\b|\b(?:xx-small|x-small|small|medium|large|x-large|xx-large|smaller|larger)\b")


def _declarations() -> list[tuple[int, list[str], str]]:
    """(line, enclosing selectors, declaration) for every declaration in the file."""
    text = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), CSS.read_text(encoding="utf-8"), flags=re.S)
    out: list[tuple[int, list[str], str]] = []
    stack: list[str] = []
    buf, line, start = "", 1, None
    for ch in text:
        if ch == "{":
            stack.append(" ".join(buf.split()))
            buf, start = "", None
        elif ch in ";}":
            if buf.strip():
                out.append((start or line, list(stack), " ".join(buf.split())))
            buf, start = "", None
            if ch == "}" and stack:
                stack.pop()
        else:
            if start is None and not ch.isspace():
                start = line
            buf += ch
        if ch == "\n":
            line += 1
    return out


def _in_theme_block(stack: list[str]) -> bool:
    return bool(stack) and stack[-1] in (LIGHT, DARK)


def _split(decl: str) -> tuple[str, str]:
    prop, _, value = decl.partition(":")
    return prop.strip().lower(), value.strip()


def test_colors_only_in_the_theme_blocks():
    bad = []
    for line, stack, decl in _declarations():
        if _in_theme_block(stack):
            continue
        prop, value = _split(decl)
        named = [w for w in WORD.findall(value) if w.lower() in NAMED_COLORS]
        if HEX.search(value) or COLOR_FUNC.search(value) or named:
            bad.append(f"line {line}: {decl}")
    assert not bad, "colors outside the theme blocks (use a variable):\n" + "\n".join(bad)


def test_font_sizes_use_the_scale():
    bad = []
    for line, stack, decl in _declarations():
        if _in_theme_block(stack):
            continue
        prop, value = _split(decl)
        if prop == "font-size":
            if not re.fullmatch(r"var\(--fs-[\w-]+\)", value):
                bad.append(f"line {line}: {decl}")
        elif prop == "font":
            # The shorthand: a size only as var(--fs-…); the line height after / may be a number.
            if SIZE.search(re.sub(r"var\([^)]*\)", "", value)):
                bad.append(f"line {line}: {decl}")
    assert not bad, "font sizes not from var(--fs-…):\n" + "\n".join(bad)


def test_radii_use_the_variables():
    bad = []
    for line, stack, decl in _declarations():
        if _in_theme_block(stack):
            continue
        prop, value = _split(decl)
        if "radius" in prop:
            if not all(t == "0" or re.fullmatch(r"var\(--radius[\w-]*\)", t) for t in value.split()):
                bad.append(f"line {line}: {decl}")
    assert not bad, "radii not from var(--radius…) or 0:\n" + "\n".join(bad)


def test_every_color_variable_has_a_dark_value():
    light: dict[str, int] = {}
    dark: set[str] = set()
    for line, stack, decl in _declarations():
        prop, _ = _split(decl)
        if not prop.startswith("--") or not stack:
            continue
        if stack == [LIGHT]:
            light[prop] = line
        elif stack == [DARK]:
            dark.add(prop)
    assert light and dark, "the :root and :root[data-theme=\"dark\"] blocks were not found"
    missing = [f"line {line}: {name}" for name, line in light.items()
               if name not in dark and not name.startswith(NOT_COLORS)]
    assert not missing, "light color variables without a dark value:\n" + "\n".join(missing)
    extra = sorted(dark - set(light))
    assert not extra, f"dark variables without a light value: {extra}"


def test_no_media_query_picks_the_theme():
    """data-theme decides; a prefers-color-scheme block would bypass the setting."""
    text = CSS.read_text(encoding="utf-8")
    assert "prefers-color-scheme" not in text


def test_fonts_are_bundled():
    """Fonts come from static/fonts/ (SPEC section 13, the look): the page loads nothing from another host."""
    text = CSS.read_text(encoding="utf-8")
    assert "@import" not in text
    urls = re.findall(r"url\(\s*['\"]?([^'\")]+)", text)
    assert urls, "no @font-face sources found"
    for u in urls:
        assert u.startswith("/static/fonts/"), f"not a bundled font: {u}"
        assert (CSS.parent / u.removeprefix("/static/")).is_file(), f"missing font file: {u}"
