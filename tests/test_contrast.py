"""Text in both themes reaches WCAG AA contrast (SPEC section 13, the look).

Reads the light `:root` and dark `:root[data-theme="dark"]` variable blocks of
style.css (a dark block inherits what it does not set) and checks the pairs
the page puts text on.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CSS = Path(__file__).resolve().parent.parent / "tale_buffet" / "static" / "style.css"
AA = 4.5

FILLS = ("--bg", "--panel", "--surface", "--soft", "--warn-bg", "--error-bg")


def _block(text: str, selector: str) -> dict[str, str]:
    m = re.search(re.escape(selector) + r"\s*\{(.*?)\}", text, re.S)
    assert m, f"{selector} block not found"
    body = re.sub(r"/\*.*?\*/", "", m.group(1), flags=re.S)
    return {k.strip(): v.strip() for k, v in re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body)}


def _themes() -> dict[str, dict[str, str]]:
    text = CSS.read_text(encoding="utf-8")
    light = _block(text, ":root")
    dark = {**light, **_block(text, ':root[data-theme="dark"]')}
    return {"light": light, "dark": dark}


def _rgb(vars_: dict[str, str], name: str) -> tuple[float, float, float]:
    value = vars_[name]
    for _ in range(5):  # follow var(--x) aliases
        m = re.fullmatch(r"var\((--[\w-]+)\)", value)
        if not m:
            break
        value = vars_[m.group(1)]
    m = re.fullmatch(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})", value)
    assert m, f"{name} is not an opaque hex color: {value}"
    h = m.group(1)
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))


def _luminance(rgb: tuple[float, float, float]) -> float:
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def ratio(a, b) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _pairs(vars_: dict[str, str]) -> list[tuple[str, str]]:
    pairs = [(fg, bg) for fg in ("--text", "--muted") for bg in FILLS]
    pairs += [(fg, bg) for fg in ("--accent", "--danger", "--assistant-mark") for bg in ("--bg", "--surface")]
    pairs.append(("--on-accent", "--accent"))
    pairs += [("--text", name) for name in vars_ if name.startswith("--src-")]
    return pairs


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_text_contrast(theme):
    vars_ = _themes()[theme]
    bad = []
    for fg, bg in _pairs(vars_):
        r = ratio(_rgb(vars_, fg), _rgb(vars_, bg))
        if r < AA:
            bad.append(f"{fg} on {bg}: {r:.2f}:1")
    assert not bad, f"{theme} theme below {AA}:1:\n" + "\n".join(bad)


def test_ratio_reference_values():
    assert ratio((0, 0, 0), (1, 1, 1)) == pytest.approx(21.0)
    assert ratio((1, 1, 1), (1, 1, 1)) == pytest.approx(1.0)
