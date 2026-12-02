"""WCAG AA contrast check over the design tokens in static/app.css, for both themes.
Text pairs must reach 4.5:1, UI/large pairs 3:1. `uv run python -m jobbot.web.contrast`
prints a table and exits 1 on any failure; tests/test_web_ui calls `check()`."""

from __future__ import annotations

import re
import sys
from pathlib import Path

CSS = Path(__file__).parent / "static" / "app.css"

# (foreground token, background token, minimum ratio)
TEXT, UI = 4.5, 3.0
PAIRS = [
    ("--text", "--bg", TEXT),
    ("--text", "--surface", TEXT),
    ("--text", "--surface-raised", TEXT),
    ("--text-muted", "--bg", TEXT),
    ("--text-muted", "--surface", TEXT),
    ("--text-muted", "--surface-raised", TEXT),
    ("--accent", "--bg", TEXT),
    ("--accent", "--surface", TEXT),
    ("--accent", "--surface-raised", TEXT),  # levels.fyi link chip on the selected card
    ("--accent-fg", "--accent", TEXT),
    ("--accent-soft-fg", "--accent-soft", TEXT),
    ("--badge-fg", "--badge-bg", TEXT),
    ("--success-fg", "--success-bg", TEXT),
    ("--warning-fg", "--warning-bg", TEXT),
    ("--warning-fg", "--surface", TEXT),  # "Gaps" line is warning-coloured text on the card
    ("--danger-fg", "--danger-bg", TEXT),
    ("--danger-fg", "--surface", TEXT),
    ("--info-fg", "--info-bg", TEXT),
    ("--fit-strong-fg", "--fit-strong-bg", TEXT),
    ("--fit-medium-fg", "--fit-medium-bg", TEXT),
    ("--fit-light-fg", "--fit-light-bg", TEXT),
    ("--fit-none-fg", "--surface", TEXT),
    ("--n1", "--n6", TEXT),  # toast
    ("--border", "--surface", 1.3),  # subtle by design; not an AA target, just non-invisible
    ("--n4", "--surface", UI),  # est. dotted outline + hover borders
    ("--accent", "--surface", UI),  # focus ring / active tab underline
    ("--chart-seq-4", "--surface", UI),
    ("--chart-seq-3", "--surface", UI),
]


def _tokens(block: str) -> dict[str, str]:
    """`--name: value;` pairs, with var() references resolved within the block."""
    raw = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", block))
    out: dict[str, str] = {}
    for k in raw:
        v = raw[k].strip()
        seen = 0
        while (m := re.fullmatch(r"var\((--[\w-]+)\)", v)) and seen < 10:
            v = raw[m.group(1)].strip()
            seen += 1
        out[k] = v
    return out


def themes(css: str = "") -> dict[str, dict[str, str]]:
    css = css or CSS.read_text()
    light = re.search(r":root\s*\{(.*?)\n\}", css, re.S).group(1)
    dark = re.search(r':root\[data-theme="dark"\]\s*\{(.*?)\n\}', css, re.S).group(1)
    light_t = _tokens(light)
    dark_t = light_t | _tokens(dark)  # dark overrides; anything not overridden is inherited
    return {"light": light_t, "dark": dark_t}


def _lum(hex_: str) -> float:
    hex_ = hex_.lstrip("#")
    r, g, b = (int(hex_[i : i + 2], 16) / 255 for i in (0, 2, 4))
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def ratio(fg: str, bg: str) -> float:
    a, b = _lum(fg), _lum(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def check(css: str = "") -> list[str]:
    """Human-readable lines, one per pair, prefixed FAIL where the ratio is under target."""
    lines = []
    for theme, toks in themes(css).items():
        for fg, bg, target in PAIRS:
            r = ratio(toks[fg], toks[bg])
            status = "ok  " if r >= target else "FAIL"
            lines.append(f"{status} {theme:5} {fg:>18} on {bg:<18} {r:5.2f}  (min {target})")
    return lines


def main() -> int:
    lines = check()
    print("\n".join(lines))
    fails = [ln for ln in lines if ln.startswith("FAIL")]
    print(f"\n{len(lines) - len(fails)}/{len(lines)} pairs pass AA")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
