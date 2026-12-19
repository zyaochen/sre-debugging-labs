#!/usr/bin/env python3
"""Hand-drawn (Excalidraw / sketchbook style) pure-SVG diagram engine.

Zero third-party dependencies — stdlib only, deterministic byte-for-byte output so CI can run
`python3 tools/sketch_svg.py --check`.

Usage:
  python3 tools/sketch_svg.py                 # build all specs under figures/*/[0-9][0-9].json
  python3 tools/sketch_svg.py 06              # build specs for chapter 06*
  python3 tools/sketch_svg.py --check         # verify committed SVGs match specs byte-for-byte
  python3 tools/sketch_svg.py --preview 06    # render PNG previews via local headless Chrome
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
FIGURES_DIR = ROOT / "figures"
ASSETS_DIR = ROOT / "book" / "assets"
PREVIEW_DIR = FIGURES_DIR / ".preview"

FONT_HAND = (
    "'HanziPen SC', 'Kaiti SC', 'STKaiti', 'LXGW WenKai', "
    "'Comic Sans MS', 'PingFang SC', 'Hiragino Sans GB', "
    "'Microsoft YaHei', 'Noto Sans CJK SC', sans-serif"
)
FONT_UI = (
    "'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', "
    "'Noto Sans CJK SC', -apple-system, BlinkMacSystemFont, sans-serif"
)
FONT_MONO = "'SF Mono', 'JetBrains Mono', ui-monospace, Menlo, Consolas, monospace"

NO_LINE_START = set("，。、；：！？）》】」』.,;:!?)]}")

PALETTE: dict[str, dict[str, str]] = {
    "ink": {
        "stroke": "#2B2D42",
        "fill": "#F3EFE6",
        "text": "#2B2D42",
        "accent": "#2B2D42",
    },
    "blue": {
        "stroke": "#2563EB",
        "fill": "#DBEAFE",
        "text": "#1E3A8A",
        "accent": "#3B82F6",
    },
    "amber": {
        "stroke": "#B45309",
        "fill": "#FEF3C7",
        "text": "#78350F",
        "accent": "#F59E0B",
    },
    "red": {
        "stroke": "#DC2626",
        "fill": "#FEE2E2",
        "text": "#991B1B",
        "accent": "#EF4444",
    },
    "green": {
        "stroke": "#15803D",
        "fill": "#DCFCE7",
        "text": "#14532D",
        "accent": "#22C55E",
    },
    "purple": {
        "stroke": "#6D28D9",
        "fill": "#EDE9FE",
        "text": "#4C1D95",
        "accent": "#8B5CF6",
    },
    "teal": {
        "stroke": "#0F766E",
        "fill": "#CCFBF1",
        "text": "#134E4A",
        "accent": "#14B8A6",
    },
    "slate": {
        "stroke": "#475569",
        "fill": "#F1F5F9",
        "text": "#334155",
        "accent": "#64748B",
    },
}

PAPER_BG = "#FCFBF7"
PAPER_BORDER = "#DFD8C8"
PAPER_DOT = "#E7E1D3"
SHADOW_COLOR = "#E4DEC9"
MUTED_TEXT = "#5C6378"


def tone_of(name: str | None, default: str = "blue") -> dict[str, str]:
    return PALETTE.get(name or default, PALETTE[default])


def f1(v: float) -> str:
    s = f"{v:.1f}"
    return "0.0" if s == "-0.0" else s


def sub_rng(root_seed: str, elem_id: str) -> random.Random:
    digest = hashlib.sha256(f"{root_seed}::{elem_id}".encode()).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def measure_em(text: str, bold: bool = False, mono: bool = False) -> float:
    total = 0.0
    for ch in text:
        eaw = unicodedata.east_asian_width(ch)
        if eaw in ("W", "F"):
            total += 1.04
        elif eaw == "A":
            total += 0.84
        elif mono:
            total += 0.62
        elif ch in "ilIj1.,:;!|()[] `'\"":
            total += 0.36
        elif ch in "MWmw@%#":
            total += 0.78
        elif ch.isupper():
            total += 0.68
        else:
            total += 0.56
    if bold:
        total *= 1.07
    return total * 1.12


def measure_px(
    text: str, font_size: float, bold: bool = False, mono: bool = False
) -> float:
    return measure_em(text, bold=bold, mono=mono) * font_size


def wrap_text(
    text: str, max_px: float, font_size: float, bold: bool = False, mono: bool = False
) -> list[str]:
    """CJK-aware line wrapping with Chinese punctuation avoidance."""
    if not text:
        return [""]
    paragraphs = str(text).split("\n")
    out: list[str] = []
    safe_max = max(max_px, font_size * 2.5)
    for para in paragraphs:
        if not para:
            out.append("")
            continue
        tokens = _tokenize(para)
        cur = ""
        for tok in tokens:
            cand = cur + tok
            if not cur or measure_px(cand, font_size, bold=bold, mono=mono) <= safe_max:
                cur = cand
                continue
            if tok and tok[0] in NO_LINE_START and len(tok) == 1:
                cur = cand
                continue
            if cur.strip():
                out.append(cur.rstrip())
            # If single ASCII token is wider than safe_max, split by character.
            if measure_px(tok.lstrip(), font_size, bold=bold, mono=mono) > safe_max:
                cur = ""
                for ch in tok.lstrip():
                    if (
                        cur
                        and measure_px(cur + ch, font_size, bold=bold, mono=mono)
                        > safe_max
                    ):
                        out.append(cur)
                        cur = ch
                    else:
                        cur += ch
            else:
                cur = tok.lstrip()
        if cur:
            out.append(cur.rstrip())
    return out or [""]


def _tokenize(s: str) -> list[str]:
    tokens: list[str] = []
    buf = ""
    for ch in s:
        eaw = unicodedata.east_asian_width(ch)
        if eaw in ("W", "F") or ch.isspace():
            if buf:
                tokens.append(buf)
                buf = ""
            tokens.append(ch)
        elif ch in "/-→↔·:":
            buf += ch
            tokens.append(buf)
            buf = ""
        else:
            buf += ch
    if buf:
        tokens.append(buf)
    return tokens


@dataclass
class BBox:
    x1: float
    y1: float
    x2: float
    y2: float
    label: str
    group: str = "peer"


@dataclass
class SketchCanvas:
    width: float
    height: float
    title: str
    root_seed: str
    defs: list[str] = field(default_factory=list)
    body: list[str] = field(default_factory=list)
    text_boxes: list[BBox] = field(default_factory=list)
    clip_violations: list[str] = field(default_factory=list)
    _clip_seq: int = 0

    def next_clip_id(self) -> str:
        self._clip_seq += 1
        return f"hc{self._clip_seq}"

    def add(self, svg: str) -> None:
        self.body.append(svg)

    def add_def(self, svg: str) -> None:
        self.defs.append(svg)

    def record_text(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        label: str,
        group: str = "peer",
        parent: tuple[float, float, float, float] | None = None,
    ) -> None:
        box = BBox(x1, y1, x2, y2, label, group)
        self.text_boxes.append(box)
        if parent is not None:
            px1, py1, px2, py2 = parent
            if x1 < px1 - 4 or x2 > px2 + 4 or y1 < py1 - 4 or y2 > py2 + 4:
                self.clip_violations.append(
                    f"E-CLIP text {label!r} ({x1:.0f},{y1:.0f},{x2:.0f},{y2:.0f}) "
                    f"exceeds parent ({px1:.0f},{py1:.0f},{px2:.0f},{py2:.0f})"
                )

    def lint(self) -> list[str]:
        errs = list(self.clip_violations)
        if self.width < 680 or self.width > 1320:
            errs.append(f"E-CANVAS width {self.width:.0f} out of [680, 1320]")
        if self.height > 2600:
            errs.append(f"E-CANVAS height {self.height:.0f} exceeds 2600")
        margin = 6.0
        for b in self.text_boxes:
            if (
                b.x1 < margin
                or b.y1 < margin
                or b.x2 > self.width - margin
                or b.y2 > self.height - margin
            ):
                errs.append(
                    f"E-CLIP text {b.label!r} ({b.x1:.0f},{b.y1:.0f},{b.x2:.0f},{b.y2:.0f}) "
                    f"hits canvas border ({self.width:.0f}x{self.height:.0f})"
                )
        # Check peer text overlaps (ignore intentionally layered groups).
        peers = [b for b in self.text_boxes if b.group == "peer"]
        for i in range(len(peers)):
            a = peers[i]
            for j in range(i + 1, len(peers)):
                b = peers[j]
                ox = min(a.x2, b.x2) - max(a.x1, b.x1)
                oy = min(a.y2, b.y2) - max(a.y1, b.y1)
                if ox > 4.0 and oy > 4.0:
                    errs.append(
                        f"E-OVERLAP {a.label!r} overlaps {b.label!r} by {ox:.0f}x{oy:.0f}"
                    )
        return errs

    def to_svg(self) -> str:
        w, h = round(self.width), round(self.height)
        defs_block = [
            (
                '<pattern id="dotgrid" width="22" height="22" patternUnits="userSpaceOnUse">'
                f'<circle cx="11" cy="11" r="1.0" fill="{PAPER_DOT}"/>'
                "</pattern>"
            )
        ] + self.defs
        lines = [
            (
                f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
                f'viewBox="0 0 {w} {h}" role="img" aria-label="{escape(self.title)}" '
                f'font-family="{escape(FONT_UI)}">'
            ),
            "<defs>",
            *defs_block,
            "</defs>",
            (
                f'<rect x="0" y="0" width="{w}" height="{h}" rx="12" '
                f'fill="{PAPER_BG}" stroke="{PAPER_BORDER}" stroke-width="1.5"/>'
            ),
            (
                f'<rect x="10" y="10" width="{w - 20}" height="{h - 20}" rx="8" '
                f'fill="url(#dotgrid)" opacity="0.7"/>'
            ),
            *self.body,
            "</svg>",
        ]
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Hand-drawn geometric primitives
# ---------------------------------------------------------------------------


def sketch_line_svg(
    rng: random.Random,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    stroke: str = "#2B2D42",
    width: float = 1.9,
    roughness: float = 1.15,
    dashed: bool = False,
    double: bool = True,
) -> str:
    dist = math.hypot(x2 - x1, y2 - y1)
    if dist < 1.0:
        return ""
    amp = min(roughness * (0.65 + min(dist, 240.0) / 260.0), 2.6)
    dash = ' stroke-dasharray="7 5"' if dashed else ""

    def _one_pass(sw: float, op: float, scale: float) -> str:
        mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5
        nx, ny = -(y2 - y1) / dist, (x2 - x1) / dist
        c1x = x1 + (x2 - x1) * 0.33 + nx * rng.uniform(-amp, amp) * scale
        c1y = y1 + (y2 - y1) * 0.33 + ny * rng.uniform(-amp, amp) * scale
        c2x = x1 + (x2 - x1) * 0.67 + nx * rng.uniform(-amp, amp) * scale
        c2y = y1 + (y2 - y1) * 0.67 + ny * rng.uniform(-amp, amp) * scale
        sx = x1 + rng.uniform(-0.5, 0.5) * scale
        sy = y1 + rng.uniform(-0.5, 0.5) * scale
        ex = x2 + rng.uniform(-0.5, 0.5) * scale
        ey = y2 + rng.uniform(-0.5, 0.5) * scale
        d = (
            f"M {f1(sx)} {f1(sy)} C {f1(c1x)} {f1(c1y)}, "
            f"{f1(c2x)} {f1(c2y)}, {f1(ex)} {f1(ey)}"
        )
        _ = mx, my
        return (
            f'<path d="{d}" fill="none" stroke="{stroke}" stroke-width="{f1(sw)}" '
            f'stroke-linecap="round" stroke-linejoin="round" opacity="{f1(op)}"{dash}/>'
        )

    out = [_one_pass(width, 0.96, 1.0)]
    if double and not dashed:
        out.append(_one_pass(max(1.0, width * 0.68), 0.58, 1.25))
    return "".join(out)


def sketch_hachure_svg(
    canvas: SketchCanvas,
    rng: random.Random,
    x: float,
    y: float,
    w: float,
    h: float,
    color: str,
    rx: float = 10.0,
    gap: float = 9.0,
) -> str:
    cid = canvas.next_clip_id()
    canvas.add_def(
        f'<clipPath id="{cid}">'
        f'<rect x="{f1(x)}" y="{f1(y)}" width="{f1(w)}" height="{f1(h)}" rx="{f1(rx)}"/>'
        "</clipPath>"
    )
    strokes = []
    # Diagonal hatching lines from top-left to bottom-right at ~-40 deg
    span = w + h
    pos = -h
    while pos < span:
        x1 = x + pos
        y1 = y + h
        x2 = x + pos + h * 0.85
        y2 = y
        jitter = rng.uniform(-0.9, 0.9)
        strokes.append(f"M {f1(x1 + jitter)} {f1(y1)} L {f1(x2 - jitter)} {f1(y2)}")
        pos += gap + rng.uniform(-0.8, 0.8)
    return (
        f'<path d="{" ".join(strokes)}" clip-path="url(#{cid})" fill="none" '
        f'stroke="{color}" stroke-width="1.2" stroke-linecap="round" opacity="0.22"/>'
    )


def sketch_rect_svg(
    canvas: SketchCanvas,
    rng: random.Random,
    x: float,
    y: float,
    w: float,
    h: float,
    stroke: str = "#2B2D42",
    fill: str = "#FFFFFF",
    rx: float = 10.0,
    fill_style: str = "wash",
    shadow: bool = True,
    dashed: bool = False,
    stroke_width: float = 1.9,
) -> str:
    parts: list[str] = []
    if shadow:
        parts.append(
            f'<rect x="{f1(x + 3.2)}" y="{f1(y + 3.2)}" width="{f1(w)}" height="{f1(h)}" '
            f'rx="{f1(rx)}" fill="{SHADOW_COLOR}" opacity="0.65"/>'
        )
    wash_op = 0.88 if fill_style in ("wash", "hachure") else 1.0
    parts.append(
        f'<rect x="{f1(x)}" y="{f1(y)}" width="{f1(w)}" height="{f1(h)}" '
        f'rx="{f1(rx)}" fill="{fill}" fill-opacity="{f1(wash_op)}"/>'
    )
    if fill_style == "hachure":
        parts.append(sketch_hachure_svg(canvas, rng, x, y, w, h, stroke, rx=rx))

    # Draw four sketchy edges + subtle rounded corners via cubic Bézier segments.
    r = min(rx, w * 0.25, h * 0.25)
    dash = ' stroke-dasharray="7 5"' if dashed else ""

    def _outline(sw: float, op: float, scale: float) -> str:
        def j(v: float, a: float = 1.0) -> str:
            return f1(v + rng.uniform(-a, a) * scale)

        x2, y2 = x + w, y + h
        mx, my = x + w * 0.5, y + h * 0.5
        d = (
            f"M {j(x + r, 0.7)} {j(y, 0.7)} "
            f"Q {j(mx, 1.3)} {j(y, 1.2)}, {j(x2 - r, 0.7)} {j(y, 0.7)} "
            f"Q {j(x2, 0.7)} {j(y, 0.7)}, {j(x2, 0.7)} {j(y + r, 0.7)} "
            f"Q {j(x2, 1.2)} {j(my, 1.3)}, {j(x2, 0.7)} {j(y2 - r, 0.7)} "
            f"Q {j(x2, 0.7)} {j(y2, 0.7)}, {j(x2 - r, 0.7)} {j(y2, 0.7)} "
            f"Q {j(mx, 1.3)} {j(y2, 1.2)}, {j(x + r, 0.7)} {j(y2, 0.7)} "
            f"Q {j(x, 0.7)} {j(y2, 0.7)}, {j(x, 0.7)} {j(y2 - r, 0.7)} "
            f"Q {j(x, 1.2)} {j(my, 1.3)}, {j(x, 0.7)} {j(y + r, 0.7)} "
            f"Q {j(x, 0.7)} {j(y, 0.7)}, {j(x + r, 0.7)} {j(y, 0.7)}"
        )
        return (
            f'<path d="{d}" fill="none" stroke="{stroke}" stroke-width="{f1(sw)}" '
            f'stroke-linecap="round" stroke-linejoin="round" opacity="{f1(op)}"{dash}/>'
        )

    parts.append(_outline(stroke_width, 0.96, 1.0))
    if not dashed:
        parts.append(_outline(max(1.0, stroke_width * 0.65), 0.55, 1.35))
    return "".join(parts)


def sketch_diamond_svg(
    rng: random.Random,
    cx: float,
    cy: float,
    hw: float,
    hh: float,
    stroke: str,
    fill: str,
) -> str:
    pts = [(cx, cy - hh), (cx + hw, cy), (cx, cy + hh), (cx - hw, cy)]
    poly = " ".join(f"{f1(px)},{f1(py)}" for px, py in pts)
    shadow = " ".join(f"{f1(px + 3)},{f1(py + 3)}" for px, py in pts)
    out = [
        f'<polygon points="{shadow}" fill="{SHADOW_COLOR}" opacity="0.65"/>',
        f'<polygon points="{poly}" fill="{fill}" fill-opacity="0.92"/>',
    ]
    for i in range(4):
        p1, p2 = pts[i], pts[(i + 1) % 4]
        out.append(
            sketch_line_svg(rng, p1[0], p1[1], p2[0], p2[1], stroke=stroke, width=1.9)
        )
    return "".join(out)


def sketch_ellipse_svg(
    rng: random.Random,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    stroke: str = "#2B2D42",
    fill: str = "#FFFFFF",
    fill_opacity: float = 0.88,
    dashed: bool = False,
    stroke_width: float = 1.9,
) -> str:
    dash = ' stroke-dasharray="7 5"' if dashed else ""
    parts = [
        (
            f'<ellipse cx="{f1(cx)}" cy="{f1(cy)}" rx="{f1(rx)}" ry="{f1(ry)}" '
            f'fill="{fill}" fill-opacity="{f1(fill_opacity)}"/>'
        )
    ]
    steps = 16
    for sw, op, jit in (
        [(stroke_width, 0.95, 1.2)]
        if dashed
        else [(stroke_width, 0.95, 1.1), (stroke_width * 0.65, 0.55, 1.6)]
    ):
        pts = []
        for i in range(steps + 2):
            ang = 2.0 * math.pi * (i / steps) + rng.uniform(-0.04, 0.04)
            px = cx + (rx + rng.uniform(-jit, jit)) * math.cos(ang)
            py = cy + (ry + rng.uniform(-jit, jit)) * math.sin(ang)
            pts.append((px, py))
        d = f"M {f1(pts[0][0])} {f1(pts[0][1])}"
        for i in range(1, len(pts) - 1):
            mx = (pts[i][0] + pts[i + 1][0]) * 0.5
            my = (pts[i][1] + pts[i + 1][1]) * 0.5
            d += f" Q {f1(pts[i][0])} {f1(pts[i][1])}, {f1(mx)} {f1(my)}"
        parts.append(
            f'<path d="{d}" fill="none" stroke="{stroke}" stroke-width="{f1(sw)}" '
            f'stroke-linecap="round" opacity="{f1(op)}"{dash}/>'
        )
    return "".join(parts)


def sketch_arrow_svg(
    rng: random.Random,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    stroke: str = "#2B2D42",
    width: float = 1.9,
    dashed: bool = False,
    curve: float = 0.0,
    head: bool = True,
) -> str:
    dx, dy = x2 - x1, y2 - y1
    dist = math.hypot(dx, dy)
    if dist < 2.0:
        return ""
    dash = ' stroke-dasharray="7 5"' if dashed else ""
    parts: list[str] = []
    if abs(curve) < 0.5:
        parts.append(
            sketch_line_svg(
                rng, x1, y1, x2, y2, stroke=stroke, width=width, dashed=dashed
            )
        )
        ang = math.atan2(dy, dx)
    else:
        nx, ny = -dy / dist, dx / dist
        cx = (x1 + x2) * 0.5 + nx * curve
        cy = (y1 + y2) * 0.5 + ny * curve
        d1 = f"M {f1(x1)} {f1(y1)} Q {f1(cx)} {f1(cy)}, {f1(x2)} {f1(y2)}"
        parts.append(
            f'<path d="{d1}" fill="none" stroke="{stroke}" stroke-width="{f1(width)}" '
            f'stroke-linecap="round" opacity="0.96"{dash}/>'
        )
        if not dashed:
            d2 = (
                f"M {f1(x1 + rng.uniform(-0.7, 0.7))} {f1(y1 + rng.uniform(-0.7, 0.7))} "
                f"Q {f1(cx + rng.uniform(-1.3, 1.3))} {f1(cy + rng.uniform(-1.3, 1.3))}, "
                f"{f1(x2 + rng.uniform(-0.7, 0.7))} {f1(y2 + rng.uniform(-0.7, 0.7))}"
            )
            parts.append(
                f'<path d="{d2}" fill="none" stroke="{stroke}" '
                f'stroke-width="{f1(max(1.0, width * 0.65))}" stroke-linecap="round" opacity="0.52"/>'
            )
        ang = math.atan2(y2 - cy, x2 - cx)

    if head:
        hlen = 10.5
        for side in (-1, 1):
            ha = ang + math.pi + side * 0.44
            hx = x2 + hlen * math.cos(ha)
            hy = y2 + hlen * math.sin(ha)
            parts.append(
                sketch_line_svg(
                    rng,
                    x2,
                    y2,
                    hx,
                    hy,
                    stroke=stroke,
                    width=width,
                    roughness=0.5,
                    double=False,
                )
            )
    return "".join(parts)


def sketch_highlight_svg(
    rng: random.Random, x: float, y: float, w: float, h: float, color: str = "#FFE66D"
) -> str:
    d = (
        f"M {f1(x)} {f1(y + h * 0.65)} "
        f"Q {f1(x + w * 0.5)} {f1(y + h * 0.5 + rng.uniform(-1.5, 1.5))}, "
        f"{f1(x + w)} {f1(y + h * 0.62)}"
    )
    return (
        f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{f1(h * 0.72)}" '
        f'stroke-linecap="round" opacity="0.52"/>'
    )


def sketch_sticky_note_svg(
    canvas: SketchCanvas,
    rng: random.Random,
    x: float,
    y: float,
    w: float,
    lines: list[str],
    title: str = "手账批注",
    tone: str = "amber",
    font_size: float = 12.5,
) -> float:
    pal = tone_of(tone, "amber")
    line_h = font_size * 1.48
    h = 28 + len(lines) * line_h + 12
    angle = rng.uniform(-1.1, 1.1)
    cx, cy = x + w * 0.5, y + h * 0.5
    parts = [f'<g transform="rotate({f1(angle)} {f1(cx)} {f1(cy)})">']
    parts.append(
        sketch_rect_svg(
            canvas,
            rng,
            x,
            y,
            w,
            h,
            stroke=pal["stroke"],
            fill=pal["fill"],
            rx=4,
            shadow=True,
        )
    )
    # Masking tape strip on top
    tw = min(56.0, w * 0.35)
    parts.append(
        f'<rect x="{f1(cx - tw * 0.5)}" y="{f1(y - 6)}" width="{f1(tw)}" height="12" rx="2" '
        f'fill="#EDE5D2" stroke="#D1C7B0" stroke-width="1" opacity="0.88"/>'
    )
    parts.append(
        f'<text x="{f1(x + 12)}" y="{f1(y + 20)}" font-family="{escape(FONT_HAND)}" '
        f'font-size="13" font-weight="700" fill="{pal["text"]}">{escape(title)}</text>'
    )
    ty = y + 38
    for ln in lines:
        parts.append(
            f'<text x="{f1(x + 12)}" y="{f1(ty)}" font-size="{f1(font_size)}" '
            f'fill="{pal["text"]}">{escape(ln)}</text>'
        )
        ty += line_h
    parts.append("</g>")
    canvas.add("".join(parts))
    canvas.record_text(x, y, x + w, y + h, f"sticky:{title}", group="sticky")
    return h


def sketch_speech_bubble_svg(
    canvas: SketchCanvas,
    rng: random.Random,
    x: float,
    y: float,
    w: float,
    lines: list[str],
    tail_x: float,
    tail_y: float,
    tone: str = "amber",
    font_size: float = 12.0,
) -> float:
    pal = tone_of(tone, "amber")
    line_h = font_size * 1.42
    h = 14 + len(lines) * line_h + 6
    # Draw tail triangle first, then rounded box on top
    bx = max(x + 14, min(x + w - 14, tail_x))
    by = y + h if tail_y > y + h * 0.5 else y
    tail = (
        f'<polygon points="{f1(bx - 7)},{f1(by)} {f1(bx + 7)},{f1(by)} '
        f'{f1(tail_x)},{f1(tail_y)}" fill="{pal["fill"]}" stroke="{pal["stroke"]}" '
        f'stroke-width="1.5" stroke-linejoin="round"/>'
    )
    canvas.add(tail)
    canvas.add(
        sketch_rect_svg(
            canvas,
            rng,
            x,
            y,
            w,
            h,
            stroke=pal["stroke"],
            fill=pal["fill"],
            rx=12,
            shadow=False,
            stroke_width=1.6,
        )
    )
    ty = y + 18
    for ln in lines:
        canvas.add(
            f'<text x="{f1(x + 10)}" y="{f1(ty)}" font-family="{escape(FONT_HAND)}" '
            f'font-size="{f1(font_size)}" fill="{pal["text"]}">{escape(ln)}</text>'
        )
        ty += line_h
    canvas.record_text(
        x, y, x + w, y + h, f"bubble:{lines[0] if lines else ''}", group="bubble"
    )
    return h


def sketch_icon_svg(kind: str, cx: float, cy: float, color: str = "#2B2D42") -> str:
    """Cute hand-drawn doodle micro-icons."""
    if kind == "crown":
        d = (
            f"M {f1(cx - 9)} {f1(cy + 4)} L {f1(cx - 10)} {f1(cy - 4)} "
            f"L {f1(cx - 4)} {f1(cy + 1)} L {f1(cx)} {f1(cy - 6)} "
            f"L {f1(cx + 4)} {f1(cy + 1)} L {f1(cx + 10)} {f1(cy - 4)} "
            f"L {f1(cx + 9)} {f1(cy + 4)} Z"
        )
        return (
            f'<path d="{d}" fill="#FDE047" stroke="#B45309" '
            f'stroke-width="1.5" stroke-linejoin="round"/>'
        )
    if kind == "crash":
        return (
            f'<path d="M {f1(cx - 8)} {f1(cy - 8)} L {f1(cx + 8)} {f1(cy + 8)} '
            f'M {f1(cx + 8)} {f1(cy - 8)} L {f1(cx - 8)} {f1(cy + 8)}" '
            f'stroke="#DC2626" stroke-width="3.0" stroke-linecap="round"/>'
        )
    if kind == "clock":
        return (
            f'<circle cx="{f1(cx)}" cy="{f1(cy)}" r="8" fill="#FFFBEB" '
            f'stroke="{color}" stroke-width="1.6"/>'
            f'<path d="M {f1(cx)} {f1(cy - 5)} L {f1(cx)} {f1(cy)} L {f1(cx + 4)} {f1(cy + 2)}" '
            f'fill="none" stroke="{color}" stroke-width="1.6" stroke-linecap="round"/>'
        )
    if kind == "server":
        return (
            f'<rect x="{f1(cx - 8)}" y="{f1(cy - 7)}" width="16" height="14" rx="2.5" '
            f'fill="#FFFFFF" stroke="{color}" stroke-width="1.5"/>'
            f'<line x1="{f1(cx - 8)}" y1="{f1(cy)}" x2="{f1(cx + 8)}" y2="{f1(cy)}" '
            f'stroke="{color}" stroke-width="1.2"/>'
            f'<circle cx="{f1(cx - 4)}" cy="{f1(cy - 3.5)}" r="1.3" fill="#22C55E"/>'
            f'<circle cx="{f1(cx - 4)}" cy="{f1(cy + 3.5)}" r="1.3" fill="#3B82F6"/>'
        )
    if kind == "bolt":
        d = (
            f"M {f1(cx + 2)} {f1(cy - 9)} L {f1(cx - 5)} {f1(cy)} "
            f"L {f1(cx + 1)} {f1(cy)} L {f1(cx - 3)} {f1(cy + 9)}"
        )
        return (
            f'<path d="{d}" fill="none" stroke="#DC2626" stroke-width="2.2" '
            f'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    if kind == "zzz":
        return (
            f'<text x="{f1(cx)}" y="{f1(cy + 4)}" text-anchor="middle" '
            f'font-family="{escape(FONT_HAND)}" font-size="11" font-weight="700" '
            f'fill="#6D28D9">Zzz</text>'
        )
    return ""


_BADGE_OVERRIDE: str | None = None


def draw_header(
    canvas: SketchCanvas,
    rng: random.Random,
    title: str,
    subtitle: str = "",
    badge: str = "",
) -> float:
    """Draw hand-drawn sketchbook title banner and return bottom Y."""
    if _BADGE_OVERRIDE is not None:
        badge = _BADGE_OVERRIDE
    pad_x = 34.0
    max_tw = canvas.width - pad_x * 2 - (110 if badge else 0)
    t_lines = wrap_text(title, max_tw, 20.0, bold=True)
    y = 38.0
    for i, ln in enumerate(t_lines):
        tw = min(measure_px(ln, 20.0, bold=True), max_tw)
        if i == 0:
            canvas.add(
                sketch_highlight_svg(rng, pad_x - 3, y - 16, tw + 8, 19, "#FFE66D")
            )
        canvas.add(
            f'<text x="{f1(pad_x)}" y="{f1(y)}" font-family="{escape(FONT_HAND)}" '
            f'font-size="20" font-weight="700" fill="#2B2D42">{escape(ln)}</text>'
        )
        canvas.record_text(
            pad_x, y - 20, pad_x + tw, y + 4, f"title:{ln}", group="header"
        )
        y += 28.0

    if badge:
        bw = measure_px(badge, 12.0, bold=True) + 22
        bx = canvas.width - pad_x - bw
        canvas.add(
            sketch_rect_svg(
                canvas,
                rng,
                bx,
                18,
                bw,
                26,
                stroke="#6D28D9",
                fill="#EDE9FE",
                rx=13,
                shadow=False,
                stroke_width=1.5,
            )
        )
        canvas.add(
            f'<text x="{f1(bx + bw * 0.5)}" y="35.5" text-anchor="middle" '
            f'font-family="{escape(FONT_HAND)}" font-size="12" font-weight="700" '
            f'fill="#4C1D95">{escape(badge)}</text>'
        )

    if subtitle:
        sub_lines = wrap_text(subtitle, canvas.width - pad_x * 2, 13.5)
        for ln in sub_lines:
            canvas.add(
                f'<text x="{f1(pad_x)}" y="{f1(y - 4)}" font-size="13.5" '
                f'fill="{MUTED_TEXT}">{escape(ln)}</text>'
            )
            sw = measure_px(ln, 13.5)
            canvas.record_text(
                pad_x, y - 18, pad_x + sw, y, f"sub:{ln}", group="header"
            )
            y += 20.0

    canvas.add(
        sketch_line_svg(
            rng,
            pad_x,
            y - 4,
            canvas.width - pad_x,
            y - 4,
            stroke="#D4CBB8",
            width=1.4,
            double=False,
        )
    )
    return y + 14.0


def draw_footer_note(
    canvas: SketchCanvas, rng: random.Random, note: str, y: float
) -> float:
    if not note:
        return y
    pad_x = 34.0
    lines = wrap_text(f"注：{note}", canvas.width - pad_x * 2 - 20, 12.5)
    box_h = 16 + len(lines) * 18.5
    canvas.add(
        sketch_rect_svg(
            canvas,
            rng,
            pad_x,
            y,
            canvas.width - pad_x * 2,
            box_h,
            stroke="#C7BEAA",
            fill="#F7F3E8",
            rx=8,
            shadow=False,
            stroke_width=1.3,
        )
    )
    ty = y + 20
    for ln in lines:
        canvas.add(
            f'<text x="{f1(pad_x + 12)}" y="{f1(ty)}" font-size="12.5" '
            f'fill="{MUTED_TEXT}">{escape(ln)}</text>'
        )
        canvas.record_text(
            pad_x + 12,
            ty - 13,
            pad_x + 12 + measure_px(ln, 12.5),
            ty + 3,
            f"note:{ln[:16]}",
            group="footer",
        )
        ty += 18.5
    return y + box_h + 18.0


def draw_pill_label(
    canvas: SketchCanvas,
    cx: float,
    cy: float,
    text: str,
    stroke: str = "#2B2D42",
    fill: str = PAPER_BG,
    font_size: float = 12.0,
    mono: bool = False,
) -> tuple[float, float, float, float]:
    w = measure_px(text, font_size, bold=False, mono=mono) + 14
    h = font_size + 9
    x, y = cx - w * 0.5, cy - h * 0.5
    canvas.add(
        f'<rect x="{f1(x)}" y="{f1(y)}" width="{f1(w)}" height="{f1(h)}" rx="6" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="1.1" opacity="0.96"/>'
    )
    ff = FONT_MONO if mono else FONT_UI
    canvas.add(
        f'<text x="{f1(cx)}" y="{f1(cy + font_size * 0.35)}" text-anchor="middle" '
        f'font-family="{escape(ff)}" font-size="{f1(font_size)}" fill="{stroke}">'
        f"{escape(text)}</text>"
    )
    canvas.record_text(x, y, x + w, y + h, f"pill:{text}", group="pill")
    return (x, y, x + w, y + h)


def _box_overlap_area(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    pad: float = 3.0,
) -> float:
    ox = min(a[2] + pad, b[2] + pad) - max(a[0] - pad, b[0] - pad)
    oy = min(a[3] + pad, b[3] + pad) - max(a[1] - pad, b[1] - pad)
    return ox * oy if (ox > 0.0 and oy > 0.0) else 0.0


def _place_pill_avoiding(
    cx: float,
    cy: float,
    text: str,
    font_size: float,
    bounds: tuple[float, float, float, float],
    obstacles: list[tuple[float, float, float, float]],
    mono: bool = False,
    prefer_dy: tuple[float, ...] = (
        0.0,
        -24.0,
        24.0,
        -46.0,
        46.0,
        -68.0,
        68.0,
        -92.0,
        92.0,
    ),
    prefer_dx: tuple[float, ...] = (
        0.0,
        -42.0,
        42.0,
        -86.0,
        86.0,
        -135.0,
        135.0,
        -185.0,
        185.0,
    ),
) -> tuple[float, float, tuple[float, float, float, float]]:
    """Find a deterministic collision-free center (px, py) near (cx, cy) inside bounds."""
    pw = measure_px(text, font_size, bold=True, mono=mono) + 16.0
    ph = font_size + 10.0
    bx1, by1, bx2, by2 = bounds
    min_cx = bx1 + pw * 0.5
    max_cx = max(min_cx, bx2 - pw * 0.5)
    min_cy = by1 + ph * 0.5
    max_cy = max(min_cy, by2 - ph * 0.5)

    def eval_cand(
        cand_x: float, cand_y: float
    ) -> tuple[float, float, float, float, tuple[float, float, float, float]]:
        px = max(min_cx, min(max_cx, cand_x))
        py = max(min_cy, min(max_cy, cand_y))
        box = (px - pw * 0.5, py - ph * 0.5, px + pw * 0.5, py + ph * 0.5)
        ov = 0.0
        for ob in obstacles:
            ov += _box_overlap_area(box, ob, pad=3.0)
        dist = math.hypot(px - cx, py - cy)
        return (ov, dist, px, py, box)

    # Fast path: original anchor is clean
    best = eval_cand(cx, cy)
    if best[0] == 0.0:
        obstacles.append(best[4])
        return best[2], best[3], best[4]

    # Deterministic grid search around anchor
    for dy in prefer_dy:
        for dx in prefer_dx:
            if dx == 0.0 and dy == 0.0:
                continue
            cand = eval_cand(cx + dx, cy + dy)
            if cand[0] < best[0] or (cand[0] == best[0] and cand[1] < best[1]):
                best = cand
    obstacles.append(best[4])
    return best[2], best[3], best[4]


def _draw_leader_if_shifted(
    canvas: SketchCanvas,
    ax: float,
    ay: float,
    px: float,
    py: float,
    stroke: str,
    threshold: float = 28.0,
) -> None:
    if math.hypot(px - ax, py - ay) >= threshold:
        canvas.add(
            f'<line x1="{f1(ax)}" y1="{f1(ay)}" x2="{f1(px)}" y2="{f1(py)}" '
            f'stroke="{stroke}" stroke-width="1.0" stroke-dasharray="3 3" opacity="0.45"/>'
        )


# ---------------------------------------------------------------------------
# Layout 1: evolution_chain (Historical causality + anecdotes)
# ---------------------------------------------------------------------------


def render_evolution_chain(spec: dict, seed: str) -> SketchCanvas:
    steps = spec["steps"]
    branches = spec.get("branches", [])
    stickies = spec.get("sticky_notes", [])
    w = float(spec.get("width", 1040))
    pad_x = 34.0
    cols = min(len(steps), int(spec.get("cols", min(3, len(steps)))))
    gap_x = 26.0
    gap_y = 30.0
    card_w = (w - pad_x * 2 - gap_x * (cols - 1)) / cols
    inner_w = card_w - 28.0

    # Pre-measure every step card
    prepared = []
    for st in steps:
        title_ls = wrap_text(st["title"], inner_w, 15.0, bold=True)
        rows = []
        for k, tag, col in (
            ("problem", "痛点", "#DC2626"),
            ("breakthrough", "破局", "#15803D"),
            ("new_pain", "代价", "#B45309"),
        ):
            val = st.get(k)
            if val:
                rows.append((tag, col, wrap_text(val, inner_w - 44, 12.5)))
        paper = st.get("paper", "")
        paper_ls = wrap_text(paper, inner_w, 11.5) if paper else []
        h = (
            36
            + len(title_ls) * 21
            + sum(max(20, len(ls) * 18) + 8 for _, _, ls in rows)
            + (len(paper_ls) * 16 + 10 if paper_ls else 0)
            + 12
        )
        prepared.append((st, title_ls, rows, paper_ls, h))

    # Group into rows of `cols`
    row_groups = [prepared[i : i + cols] for i in range(0, len(prepared), cols)]
    row_heights = [max(item[4] for item in grp) for grp in row_groups]

    # Estimate total height
    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy, sub_rng(seed, "hdr"), spec["title"], spec.get("subtitle", ""), "演进脉络"
    )
    total_y = top_y + sum(row_heights) + gap_y * max(0, len(row_heights) - 1) + 22

    # Branches strip if present
    branch_h = 0.0
    branch_prep = []
    if branches:
        bw = (w - pad_x * 2 - 20 * (len(branches) - 1)) / len(branches)
        for br in branches:
            bl = wrap_text(br.get("detail", ""), bw - 24, 12.5)
            bt = wrap_text(br["title"], bw - 24, 14.0, bold=True)
            bh = 20 + len(bt) * 20 + len(bl) * 18 + 14
            branch_prep.append((br, bt, bl, bh))
        branch_h = max(b[3] for b in branch_prep) + 46
        total_y += branch_h

    sticky_h = 0.0
    sticky_prep = []
    if stickies:
        sw = min(
            310.0, (w - pad_x * 2 - 20 * max(0, len(stickies) - 1)) / len(stickies)
        )
        for sn in stickies:
            sl = wrap_text(sn["text"], sw - 24, 12.5)
            sh = 40 + len(sl) * 18.5
            sticky_prep.append((sn, sl, sw, sh))
        sticky_h = max(s[3] for s in sticky_prep) + 20
        total_y += sticky_h

    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        total_y += 34 + len(nl) * 18.5
    else:
        total_y += 14

    canvas = SketchCanvas(w, total_y, spec["title"], seed)
    cur_y = draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "演进脉络",
    )

    centers: list[tuple[float, float, float, float]] = []
    idx = 0
    for r_i, grp in enumerate(row_groups):
        rh = row_heights[r_i]
        # Snake layout on odd rows? No — left-to-right is much easier to read for CJK!
        for c_i, (st, title_ls, rows, paper_ls, _) in enumerate(grp):
            x = pad_x + c_i * (card_w + gap_x)
            y = cur_y
            pal = tone_of(
                st.get("tone"), ["blue", "green", "amber", "purple", "teal"][idx % 5]
            )
            rng = sub_rng(seed, f"step_{idx}")
            canvas.add(
                sketch_rect_svg(
                    canvas,
                    rng,
                    x,
                    y,
                    card_w,
                    rh,
                    stroke=pal["stroke"],
                    fill="#FFFFFF",
                    rx=12,
                    fill_style="solid",
                )
            )
            # Top era pill
            era = st.get("era", f"Stage {idx + 1}")
            ew = measure_px(era, 11.5, bold=True) + 18
            canvas.add(
                sketch_rect_svg(
                    canvas,
                    sub_rng(seed, f"era_{idx}"),
                    x + 12,
                    y - 11,
                    ew,
                    22,
                    stroke=pal["stroke"],
                    fill=pal["fill"],
                    rx=11,
                    shadow=False,
                    stroke_width=1.4,
                )
            )
            canvas.add(
                f'<text x="{f1(x + 12 + ew * 0.5)}" y="{f1(y + 4)}" text-anchor="middle" '
                f'font-family="{escape(FONT_HAND)}" font-size="11.5" font-weight="700" '
                f'fill="{pal["text"]}">{escape(era)}</text>'
            )
            # Title
            ty = y + 30
            for ln in title_ls:
                canvas.add(
                    f'<text x="{f1(x + 14)}" y="{f1(ty)}" font-family="{escape(FONT_HAND)}" '
                    f'font-size="15" font-weight="700" fill="{pal["text"]}">{escape(ln)}</text>'
                )
                canvas.record_text(
                    x + 14,
                    ty - 15,
                    x + 14 + measure_px(ln, 15, bold=True),
                    ty + 3,
                    f"st:{ln[:12]}",
                    parent=(x, y, x + card_w, y + rh),
                )
                ty += 21
            # Divider
            canvas.add(
                sketch_line_svg(
                    rng,
                    x + 12,
                    ty - 9,
                    x + card_w - 12,
                    ty - 9,
                    stroke="#E5DFD3",
                    width=1.1,
                    double=False,
                )
            )
            ty += 5
            for tag, col, ls in rows:
                canvas.add(
                    f'<rect x="{f1(x + 14)}" y="{f1(ty - 12)}" width="34" height="17" rx="4" '
                    f'fill="{col}" opacity="0.14"/>'
                    f'<text x="{f1(x + 31)}" y="{f1(ty)}" text-anchor="middle" '
                    f'font-size="11" font-weight="700" fill="{col}">{tag}</text>'
                )
                for ln in ls:
                    canvas.add(
                        f'<text x="{f1(x + 54)}" y="{f1(ty)}" font-size="12.5" '
                        f'fill="#2B2D42">{escape(ln)}</text>'
                    )
                    canvas.record_text(
                        x + 54,
                        ty - 13,
                        x + 54 + measure_px(ln, 12.5),
                        ty + 3,
                        f"sr:{ln[:12]}",
                        parent=(x, y, x + card_w, y + rh),
                    )
                    ty += 18
                ty += 6
            if paper_ls:
                py = y + rh - len(paper_ls) * 16 - 4
                for ln in paper_ls:
                    canvas.add(
                        f'<text x="{f1(x + 14)}" y="{f1(py)}" font-family="{escape(FONT_MONO)}" '
                        f'font-size="10.8" fill="{MUTED_TEXT}">{escape(ln)}</text>'
                    )
                    py += 16

            centers.append((x, y, card_w, rh))
            # Arrow from previous card
            if c_i > 0:
                px, py_prev, pw, prh = centers[-2]
                canvas.add(
                    sketch_arrow_svg(
                        sub_rng(seed, f"arr_{idx}"),
                        px + pw + 3,
                        py_prev + prh * 0.5,
                        x - 3,
                        y + rh * 0.5,
                        stroke="#475569",
                        width=2.0,
                    )
                )
            elif r_i > 0:
                # Connect end of previous row down-left to start of this row via soft step arrow
                px, py_prev, pw, prh = centers[-2]
                mid_y = py_prev + prh + gap_y * 0.5
                arng = sub_rng(seed, f"rowarr_{idx}")
                canvas.add(
                    sketch_line_svg(
                        arng,
                        px + pw * 0.5,
                        py_prev + prh + 2,
                        px + pw * 0.5,
                        mid_y,
                        stroke="#64748B",
                        width=1.6,
                        dashed=True,
                    )
                )
                canvas.add(
                    sketch_line_svg(
                        arng,
                        px + pw * 0.5,
                        mid_y,
                        x + card_w * 0.5,
                        mid_y,
                        stroke="#64748B",
                        width=1.6,
                        dashed=True,
                    )
                )
                canvas.add(
                    sketch_arrow_svg(
                        arng,
                        x + card_w * 0.5,
                        mid_y,
                        x + card_w * 0.5,
                        y - 13,
                        stroke="#64748B",
                        width=1.6,
                        dashed=True,
                    )
                )
            idx += 1
        cur_y += rh + gap_y

    if branch_prep:
        cur_y += 12
        bw = (w - pad_x * 2 - 20 * (len(branch_prep) - 1)) / len(branch_prep)
        bh_max = max(b[3] for b in branch_prep)
        last_x, last_y, last_w, last_h = centers[-1]
        for bi, (br, bt, bl, _) in enumerate(branch_prep):
            bx = pad_x + bi * (bw + 20)
            pal = tone_of(br.get("tone"), "purple")
            brng = sub_rng(seed, f"br_{bi}")
            canvas.add(
                sketch_arrow_svg(
                    brng,
                    w * 0.5,
                    cur_y - 26,
                    bx + bw * 0.5,
                    cur_y - 3,
                    stroke=pal["stroke"],
                    width=1.8,
                )
            )
            canvas.add(
                sketch_rect_svg(
                    canvas,
                    brng,
                    bx,
                    cur_y,
                    bw,
                    bh_max,
                    stroke=pal["stroke"],
                    fill=pal["fill"],
                    rx=10,
                    fill_style="hachure",
                )
            )
            ty = cur_y + 22
            for ln in bt:
                canvas.add(
                    f'<text x="{f1(bx + 12)}" y="{f1(ty)}" font-family="{escape(FONT_HAND)}" '
                    f'font-size="14" font-weight="700" fill="{pal["text"]}">{escape(ln)}</text>'
                )
                ty += 20
            for ln in bl:
                canvas.add(
                    f'<text x="{f1(bx + 12)}" y="{f1(ty)}" font-size="12.5" '
                    f'fill="#2B2D42">{escape(ln)}</text>'
                )
                ty += 18
        _ = last_x, last_y, last_w, last_h
        cur_y += bh_max + 20

    if sticky_prep:
        sx = pad_x
        for si, (sn, sl, sw, _) in enumerate(sticky_prep):
            sketch_sticky_note_svg(
                canvas,
                sub_rng(seed, f"sn_{si}"),
                sx,
                cur_y,
                sw,
                sl,
                title=sn.get("title", "历史花絮"),
                tone=sn.get("tone", "amber"),
            )
            sx += sw + 20
        cur_y += sticky_h

    draw_footer_note(canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y)
    return canvas


# ---------------------------------------------------------------------------
# Layout 2: spacetime (Space-time message flow with bubbles & partitions)
# ---------------------------------------------------------------------------


def render_spacetime(spec: dict, seed: str) -> SketchCanvas:
    nodes = spec["nodes"]
    messages = spec.get("messages", [])
    events = spec.get("events", [])
    partitions = spec.get("partitions", [])
    callouts = spec.get("callouts", [])

    w = float(spec.get("width", 1040))
    pad_x = 34.0
    label_col = 165.0
    lane_x1 = pad_x + label_col
    lane_x2 = w - pad_x - 20.0
    lane_span = lane_x2 - lane_x1
    lane_h = float(spec.get("lane_height", 92.0))

    max_t = max(
        [10.0]
        + [float(e["t"]) for e in events]
        + [float(e["t2"]) for e in events if "t2" in e]
        + [float(m["t1"]) for m in messages]
        + [float(m["t2"]) for m in messages]
        + [float(p["t2"]) for p in partitions]
    )

    def tx(t: float) -> float:
        return lane_x1 + 24.0 + (lane_span - 48.0) * (t / max_t)

    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy, sub_rng(seed, "hdr"), spec["title"], spec.get("subtitle", ""), "时序漫话"
    )
    top_bubbles = [c for c in callouts if c.get("side") == "top"]
    bottom_bubbles = [c for c in callouts if c.get("side", "bottom") != "top"]

    def _measure_bubbles_h(bubbles: list[dict]) -> float:
        if not bubbles:
            return 0.0
        bw = min(
            310.0,
            (w - pad_x * 2 - 18 * max(0, len(bubbles) - 1)) / len(bubbles),
        )
        max_bh = 0.0
        for co in bubbles:
            lines = wrap_text(co["text"], bw - 22, 12.0)
            max_bh = max(max_bh, 22.0 + len(lines) * 18.0 + 16.0)
        return max_bh + 24.0

    tb_h = _measure_bubbles_h(top_bubbles)
    extra_top = (tb_h + 26.0) if top_bubbles else 18.0
    lanes_y0 = top_y + extra_top
    lanes_bottom = lanes_y0 + len(nodes) * lane_h + 18.0

    bb_h = _measure_bubbles_h(bottom_bubbles)
    note_h = 0.0
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        note_h = 34 + len(nl) * 18.5

    total_h = lanes_bottom + bb_h + note_h + 16.0
    canvas = SketchCanvas(w, total_h, spec["title"], seed)
    draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "时序漫话",
    )

    # Top speech bubbles (when side == "top")
    if top_bubbles:
        bw = min(
            310.0,
            (w - pad_x * 2 - 18 * max(0, len(top_bubbles) - 1)) / len(top_bubbles),
        )
        bx = pad_x
        by = top_y + 4.0
        for ci, co in enumerate(top_bubbles):
            lines = wrap_text(co["text"], bw - 22, 12.0)
            target_x = tx(float(co["t"])) if "t" in co else bx + bw * 0.5
            sketch_speech_bubble_svg(
                canvas,
                sub_rng(seed, f"tbub_{ci}"),
                bx,
                by,
                bw,
                lines,
                tail_x=max(bx + 18, min(bx + bw - 18, target_x)),
                tail_y=lanes_y0 - 22.0,
                tone=co.get("tone", "amber"),
            )
            bx += bw + 18

    # Time axis arrow at top of lanes
    canvas.add(
        sketch_arrow_svg(
            sub_rng(seed, "taxis"),
            lane_x1,
            lanes_y0 - 18,
            lane_x2,
            lanes_y0 - 18,
            stroke="#94A3B8",
            width=1.4,
            dashed=True,
        )
    )
    canvas.add(
        f'<text x="{f1(lane_x2 - 4)}" y="{f1(lanes_y0 - 25)}" text-anchor="end" '
        f'font-family="{escape(FONT_HAND)}" font-size="12" fill="{MUTED_TEXT}">时间推进 →</text>'
    )

    node_y: dict[str, float] = {}
    node_idx: dict[str, int] = {}
    for i, nd in enumerate(nodes):
        yc = lanes_y0 + i * lane_h + lane_h * 0.45
        node_y[nd["id"]] = yc
        node_idx[nd["id"]] = i
        pal = tone_of(nd.get("tone"), "blue")
        nrng = sub_rng(seed, f"nd_{nd['id']}")
        # Node badge box
        bx, by, bw, bh = pad_x, yc - 24, label_col - 14, 48
        canvas.add(
            sketch_rect_svg(
                canvas,
                nrng,
                bx,
                by,
                bw,
                bh,
                stroke=pal["stroke"],
                fill=pal["fill"],
                rx=10,
                fill_style="hachure",
            )
        )
        icon = nd.get("icon", "server")
        if icon:
            canvas.add(sketch_icon_svg(icon, bx + 18, yc, pal["stroke"]))
        lx = bx + (34 if icon else 12)
        canvas.add(
            f'<text x="{f1(lx)}" y="{f1(yc - 3)}" font-family="{escape(FONT_HAND)}" '
            f'font-size="14" font-weight="700" fill="{pal["text"]}">{escape(nd["label"])}</text>'
        )
        if nd.get("role"):
            canvas.add(
                f'<text x="{f1(lx)}" y="{f1(yc + 14)}" font-size="11.2" '
                f'fill="{MUTED_TEXT}">{escape(nd["role"])}</text>'
            )
        # Swimlane line
        canvas.add(
            sketch_line_svg(
                nrng,
                lane_x1,
                yc,
                lane_x2,
                yc,
                stroke="#94A3B8",
                width=1.6,
                roughness=0.8,
                double=False,
            )
        )

    # Collect all obstacles inside swimlane body (left node badges + time axis)
    obstacles: list[tuple[float, float, float, float]] = [
        (lane_x2 - 90.0, lanes_y0 - 38.0, lane_x2, lanes_y0 - 16.0),
    ]
    for i, nd in enumerate(nodes):
        yc = node_y[nd["id"]]
        obstacles.append((pad_x, yc - 26.0, pad_x + label_col - 10.0, yc + 26.0))
    bounds = (lane_x1 + 4.0, lanes_y0 - 12.0, w - pad_x - 4.0, lanes_bottom - 4.0)

    # Partitions (drawn between rows across [t1, t2]; supports between:[idA,idB] and after_row)
    pending_pills: list[tuple[int, float, float, str, str, str, float, bool, bool]] = []
    for pi, pt in enumerate(partitions):
        prng = sub_rng(seed, f"part_{pi}")
        px1, px2 = tx(float(pt["t1"])), tx(float(pt["t2"]))
        between = pt.get("between")
        if (
            isinstance(between, (list, tuple))
            and len(between) == 2
            and between[0] in node_y
            and between[1] in node_y
        ):
            py = (node_y[between[0]] + node_y[between[1]]) * 0.5
        else:
            after_row = int(pt.get("after_row", 0))
            py = lanes_y0 + (after_row + 1) * lane_h - lane_h * 0.05
        segs = max(4, int((px2 - px1) / 14))
        pts = []
        for s in range(segs + 1):
            sx = px1 + (px2 - px1) * (s / segs)
            sy = py + (-5 if s % 2 == 0 else 5)
            pts.append((sx, sy))
        d = f"M {f1(pts[0][0])} {f1(pts[0][1])}" + "".join(
            f" L {f1(sx)} {f1(sy)}" for sx, sy in pts[1:]
        )
        canvas.add(
            f'<path d="{d}" fill="none" stroke="#DC2626" stroke-width="2.4" '
            f'stroke-linecap="round" stroke-linejoin="round" opacity="0.85"/>'
        )
        canvas.add(sketch_icon_svg("bolt", px1 - 10, py))
        if pt.get("label"):
            pending_pills.append(
                (
                    0,
                    (px1 + px2) * 0.5,
                    py,
                    pt["label"],
                    "#DC2626",
                    "#FEE2E2",
                    11.5,
                    False,
                    False,
                )
            )
        _ = prng

    # Messages (arrows first, labels deferred to collision-free layer)
    for mi, msg in enumerate(messages):
        mrng = sub_rng(seed, f"msg_{mi}")
        y1, y2 = node_y[msg["from"]], node_y[msg["to"]]
        x1, x2 = tx(float(msg["t1"])), tx(float(msg["t2"]))
        pal = tone_of(msg.get("tone"), "ink")
        style = msg.get("style", "solid")
        is_drop = style == "drop" or bool(msg.get("lost"))
        dashed = is_drop or style in ("dashed", "slow") or bool(msg.get("dashed"))
        if is_drop:
            mx, my = x1 + (x2 - x1) * 0.62, y1 + (y2 - y1) * 0.62
            canvas.add(
                sketch_arrow_svg(
                    mrng,
                    x1,
                    y1,
                    mx,
                    my,
                    stroke="#DC2626",
                    width=1.8,
                    dashed=True,
                    head=False,
                )
            )
            canvas.add(sketch_icon_svg("crash", mx, my))
            obstacles.append((mx - 10.0, my - 10.0, mx + 10.0, my + 10.0))
            lx, ly = (x1 + mx) * 0.5, (y1 + my) * 0.5 - 12
        else:
            canvas.add(
                sketch_arrow_svg(
                    mrng, x1, y1, x2, y2, stroke=pal["stroke"], width=1.9, dashed=dashed
                )
            )
            frac = float(msg.get("label_pos", 0.45))
            lx = x1 + (x2 - x1) * frac
            ly = y1 + (y2 - y1) * frac - 12
        if msg.get("label"):
            pending_pills.append(
                (
                    1,
                    lx,
                    ly,
                    msg["label"],
                    "#DC2626" if is_drop else pal["stroke"],
                    "#FEE2E2" if is_drop else PAPER_BG,
                    11.5,
                    bool(msg.get("mono", False)),
                    True,
                )
            )

    # Events (markers first, labels deferred to collision-free layer)
    for ei, ev in enumerate(events):
        erng = sub_rng(seed, f"ev_{ei}")
        ex, ey = tx(float(ev["t"])), node_y[ev["node"]]
        kind = ev.get("kind", "event")
        pal = tone_of(ev.get("tone"), "blue")
        if kind == "crash":
            canvas.add(sketch_icon_svg("crash", ex, ey))
            obstacles.append((ex - 10.0, ey - 10.0, ex + 10.0, ey + 10.0))
        elif kind == "gc_pause":
            ex2 = tx(float(ev.get("t2", float(ev["t"]) + 1.5)))
            gw = max(28.0, ex2 - ex)
            canvas.add(
                sketch_rect_svg(
                    canvas,
                    erng,
                    ex,
                    ey - 13,
                    gw,
                    26,
                    stroke="#6D28D9",
                    fill="#EDE9FE",
                    rx=6,
                    fill_style="hachure",
                    shadow=False,
                )
            )
            canvas.add(sketch_icon_svg("zzz", (ex + max(ex + 28, ex2)) * 0.5, ey))
            obstacles.append((ex, ey - 13.0, ex + gw, ey + 13.0))
        elif kind == "commit":
            canvas.add(
                sketch_ellipse_svg(
                    erng,
                    ex,
                    ey,
                    8.5,
                    8.5,
                    stroke="#15803D",
                    fill="#22C55E",
                    fill_opacity=0.9,
                )
            )
            obstacles.append((ex - 9.0, ey - 9.0, ex + 9.0, ey + 9.0))
        else:
            canvas.add(
                sketch_ellipse_svg(
                    erng,
                    ex,
                    ey,
                    6.5,
                    6.5,
                    stroke=pal["stroke"],
                    fill=pal["fill"],
                    fill_opacity=1.0,
                )
            )
            obstacles.append((ex - 7.0, ey - 7.0, ex + 7.0, ey + 7.0))
        if ev.get("label"):
            side = -24.0 if ev.get("pos", "above") == "above" else 26.0
            pending_pills.append(
                (
                    2,
                    ex,
                    ey + side,
                    ev["label"],
                    pal["stroke"],
                    pal["fill"],
                    11.0,
                    False,
                    True,
                )
            )

    # Place all pills on top with collision avoidance
    for _prio, ax, ay, txt, st_col, fl_col, fs, is_mono, draw_ldr in pending_pills:
        px, py, _box = _place_pill_avoiding(
            ax, ay, txt, fs, bounds, obstacles, mono=is_mono
        )
        if draw_ldr:
            _draw_leader_if_shifted(canvas, ax, ay, px, py, st_col, threshold=26.0)
        draw_pill_label(
            canvas, px, py, txt, stroke=st_col, fill=fl_col, font_size=fs, mono=is_mono
        )

    # Bottom speech bubbles (witty character commentary!)
    cur_y = lanes_bottom
    if bottom_bubbles:
        bw = min(
            310.0,
            (w - pad_x * 2 - 18 * max(0, len(bottom_bubbles) - 1))
            / len(bottom_bubbles),
        )
        bx = pad_x
        max_bh = 0.0
        for ci, co in enumerate(bottom_bubbles):
            lines = wrap_text(co["text"], bw - 22, 12.0)
            target_x = tx(float(co["t"])) if "t" in co else bx + bw * 0.5
            target_y = (
                node_y[co["node"]] + 10
                if "node" in co and co["node"] in node_y
                else cur_y - 16
            )
            bh = sketch_speech_bubble_svg(
                canvas,
                sub_rng(seed, f"bub_{ci}"),
                bx,
                cur_y,
                bw,
                lines,
                tail_x=max(bx + 18, min(bx + bw - 18, target_x)),
                tail_y=max(cur_y - 26, target_y),
                tone=co.get("tone", "amber"),
            )
            max_bh = max(max_bh, bh)
            bx += bw + 18
        cur_y += max_bh + 18

    draw_footer_note(canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y)
    return canvas


# ---------------------------------------------------------------------------
# Layout 3: log_tape (Replicated log strip / multi-panel Figure 8)
# ---------------------------------------------------------------------------


def render_log_tape(spec: dict, seed: str) -> SketchCanvas:
    panels = spec.get("panels") or [
        {"label": "", "replicas": spec["replicas"], "callout": spec.get("callout", "")}
    ]
    w = float(spec.get("width", 1040))
    pad_x = 34.0
    row_h = 56.0
    max_lbl_px = 0.0
    for p in panels:
        for rep in p["replicas"]:
            icon_pad = 18.0 if rep.get("icon") else 0.0
            max_lbl_px = max(
                max_lbl_px,
                icon_pad + measure_px(rep["label"], 14.0, bold=True),
                measure_px(rep.get("role", ""), 11.2),
            )
    label_w = max(152.0, min(256.0, max_lbl_px + 24.0))

    # Measure height
    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy, sub_rng(seed, "hdr"), spec["title"], spec.get("subtitle", ""), "日志纸带"
    )
    total_y = top_y
    for p in panels:
        total_y += (30 if p.get("label") else 8) + len(p["replicas"]) * row_h + 24
        if p.get("callout"):
            total_y += 38
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        total_y += 34 + len(nl) * 18.5
    else:
        total_y += 14

    canvas = SketchCanvas(w, total_y, spec["title"], seed)
    cur_y = draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "日志纸带",
    )

    state_tones = {
        "normal": ("blue", "solid"),
        "committed": ("green", "solid"),
        "uncommitted": ("blue", "hachure"),
        "conflict": ("red", "hachure"),
        "ghost": ("amber", "hachure"),
        "empty": ("slate", "solid"),
    }

    for pi, panel in enumerate(panels):
        if panel.get("label"):
            canvas.add(
                f'<text x="{f1(pad_x)}" y="{f1(cur_y + 14)}" font-family="{escape(FONT_HAND)}" '
                f'font-size="15.5" font-weight="700" fill="#2B2D42">{escape(panel["label"])}</text>'
            )
            cur_y += 28
        replicas = panel["replicas"]
        max_slots = max([1] + [len(r.get("entries", [])) for r in replicas])
        avail_w = w - pad_x * 2 - label_w - 16
        cell_w = min(108.0, max(62.0, avail_w / max_slots - 6))
        cell_h = 40.0

        for ri, rep in enumerate(replicas):
            ry = cur_y + ri * row_h
            pal = tone_of(rep.get("tone"), "slate")
            rrng = sub_rng(seed, f"p{pi}_r{ri}")
            canvas.add(
                sketch_rect_svg(
                    canvas,
                    rrng,
                    pad_x,
                    ry,
                    label_w - 12,
                    cell_h,
                    stroke=pal["stroke"],
                    fill=pal["fill"],
                    rx=8,
                    shadow=False,
                )
            )
            if rep.get("icon"):
                canvas.add(
                    sketch_icon_svg(
                        rep["icon"], pad_x + 16, ry + cell_h * 0.5, pal["stroke"]
                    )
                )
            tx0 = pad_x + (30 if rep.get("icon") else 10)
            canvas.add(
                f'<text x="{f1(tx0)}" y="{f1(ry + 17)}" font-family="{escape(FONT_HAND)}" '
                f'font-size="13.5" font-weight="700" fill="{pal["text"]}">{escape(rep["label"])}</text>'
            )
            if rep.get("role"):
                canvas.add(
                    f'<text x="{f1(tx0)}" y="{f1(ry + 33)}" font-size="11" '
                    f'fill="{MUTED_TEXT}">{escape(rep["role"])}</text>'
                )

            # Entries
            for ci, ent in enumerate(rep.get("entries", [])):
                cx = pad_x + label_w + ci * (cell_w + 6)
                st = ent.get("state", "committed")
                t_name, f_style = state_tones.get(st, ("blue", "wash"))
                epal = tone_of(ent.get("tone") or t_name)
                crng = sub_rng(seed, f"p{pi}_r{ri}_c{ci}")
                canvas.add(
                    sketch_rect_svg(
                        canvas,
                        crng,
                        cx,
                        ry,
                        cell_w,
                        cell_h,
                        stroke=epal["stroke"],
                        fill=epal["fill"],
                        rx=6,
                        fill_style=f_style,
                        shadow=False,
                        dashed=(st in ("conflict", "ghost")),
                        stroke_width=1.7,
                    )
                )
                top_lbl = (
                    f"#{ent.get('idx', ci + 1)} T{ent['term']}"
                    if "term" in ent
                    else f"#{ent.get('idx', ci + 1)}"
                )
                top_fs = 10.8
                top_w = measure_px(top_lbl, top_fs, bold=True, mono=True)
                if top_w > cell_w - 8.0 and top_w > 0.0:
                    top_fs = max(8.8, top_fs * (cell_w - 8.0) / top_w)
                canvas.add(
                    f'<text x="{f1(cx + cell_w * 0.5)}" y="{f1(ry + 15)}" text-anchor="middle" '
                    f'font-family="{escape(FONT_MONO)}" font-size="{f1(top_fs)}" font-weight="700" '
                    f'fill="{epal["text"]}">{escape(top_lbl)}</text>'
                )
                cmd = str(ent.get("cmd", ""))
                cmd_fs = 11.5
                cmd_w = measure_px(cmd, cmd_fs, mono=True)
                if cmd_w > cell_w - 8.0 and cmd_w > 0.0:
                    cmd_fs = max(8.8, cmd_fs * (cell_w - 8.0) / cmd_w)
                canvas.add(
                    f'<text x="{f1(cx + cell_w * 0.5)}" y="{f1(ry + 32)}" text-anchor="middle" '
                    f'font-family="{escape(FONT_MONO)}" font-size="{f1(cmd_fs)}" '
                    f'fill="#2B2D42">{escape(cmd)}</text>'
                )

        cur_y += len(replicas) * row_h + 6
        if panel.get("callout"):
            canvas.add(
                f'<text x="{f1(pad_x + 8)}" y="{f1(cur_y + 12)}" font-family="{escape(FONT_HAND)}" '
                f'font-size="13" fill="#B45309">✎ {escape(panel["callout"])}</text>'
            )
            cur_y += 32
        cur_y += 12

    draw_footer_note(canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y)
    return canvas


# ---------------------------------------------------------------------------
# Layout 4: quorum_ring (Quorum intersection / Hash ring / Gossip cluster)
# ---------------------------------------------------------------------------


def render_quorum_ring(spec: dict, seed: str) -> SketchCanvas:
    mode = spec.get("mode", "quorum")
    nodes = spec["nodes"]
    groups = spec.get("groups", [])
    edges = spec.get("edges", [])
    keys = spec.get("keys", [])
    w = float(spec.get("width", 1040))
    pad_x = 34.0

    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        {"quorum": "法定人数", "ring": "哈希环", "gossip": "集群拓扑"}.get(
            mode, "拓扑"
        ),
    )

    body_h = float(spec.get("body_height", 440.0))
    note_h = 0.0
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        note_h = 34 + len(nl) * 18.5
    total_h = top_y + body_h + note_h + 20.0

    canvas = SketchCanvas(w, total_h, spec["title"], seed)
    cur_y = draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        {"quorum": "法定人数", "ring": "哈希环", "gossip": "集群拓扑"}.get(
            mode, "拓扑"
        ),
    )

    has_side = bool(spec.get("side_notes"))
    cx = (w * 0.38) if has_side else (w * 0.5)
    cy = cur_y + body_h * 0.5
    radius = min(body_h * 0.36, 150.0)

    if mode == "ring":
        canvas.add(
            sketch_ellipse_svg(
                sub_rng(seed, "ring"),
                cx,
                cy,
                radius,
                radius,
                stroke="#475569",
                fill="#FFFFFF",
                fill_opacity=0.35,
                stroke_width=2.3,
            )
        )
        canvas.add(
            f'<text x="{f1(cx)}" y="{f1(cy - 6)}" text-anchor="middle" '
            f'font-family="{escape(FONT_HAND)}" font-size="15" font-weight="700" fill="#2B2D42">'
            f"{escape(spec.get('center_label', '0 ~ 2^32 - 1'))}</text>"
        )
        if spec.get("center_sub"):
            canvas.add(
                f'<text x="{f1(cx)}" y="{f1(cy + 16)}" text-anchor="middle" '
                f'font-size="12" fill="{MUTED_TEXT}">{escape(spec["center_sub"])}</text>'
            )

    pos: dict[str, tuple[float, float]] = {}
    n = len(nodes)
    for i, nd in enumerate(nodes):
        if "x" in nd and "y" in nd:
            px = pad_x + float(nd["x"]) * (w - pad_x * 2)
            py = cur_y + float(nd["y"]) * body_h
        else:
            ang_deg = float(nd.get("angle", -90 + (360.0 * i / max(1, n))))
            ang = math.radians(ang_deg)
            r = radius * float(nd.get("r_scale", 1.0))
            px = cx + r * math.cos(ang)
            py = cy + r * math.sin(ang)
        pos[nd["id"]] = (px, py)

    # Keep ring nodes strictly clear of side sticky notes when has_side is True
    if has_side:
        side_x_bound = w * 0.66 - 14.0
        for nd in nodes:
            px, py = pos[nd["id"]]
            est_w = max(72.0, measure_px(nd["label"], 13.0, bold=True) + 26)
            if nd.get("tag"):
                est_w = max(est_w, measure_px(nd["tag"], 10.8) + 22)
            if px + est_w * 0.5 > side_x_bound:
                pos[nd["id"]] = (side_x_bound - est_w * 0.5, py)

    # Enclosing quorum loops (organic convex hull / 2-point capsule; group pills deferred!)
    pending_group_pills: list[
        tuple[float, float, str, str, str, tuple[float, float, float, float]]
    ] = []
    for gi, grp in enumerate(groups):
        pts = [pos[m] for m in grp["members"] if m in pos]
        if not pts:
            continue
        pal = tone_of(grp.get("tone"), ["blue", "green", "amber", "purple"][gi % 4])
        grng = sub_rng(seed, f"grp_{gi}")
        hull = _convex_hull(pts)
        dash = ' stroke-dasharray="7 5"' if grp.get("dashed") else ""
        if len(hull) == 1:
            ex, ey = hull[0]
            canvas.add(
                sketch_ellipse_svg(
                    grng,
                    ex,
                    ey,
                    72,
                    50,
                    stroke=pal["stroke"],
                    fill=pal["fill"],
                    fill_opacity=0.34,
                )
            )
            gbox = (ex - 72.0, ey - 50.0, ex + 72.0, ey + 50.0)
        elif len(hull) == 2:
            # Build an organic rounded capsule around 2 nodes instead of collapsing to a line
            (x0, y0), (x1, y1) = hull[0], hull[1]
            vx, vy = x1 - x0, y1 - y0
            dist = math.hypot(vx, vy) or 1.0
            ux, uy = vx / dist, vy / dist
            nx, ny = -uy, ux
            end_pad = 64.0
            side_pad = 58.0
            cap = [
                (x0 - ux * end_pad, y0 - uy * end_pad),
                (x0 + nx * side_pad, y0 + ny * side_pad),
                (x1 + nx * side_pad, y1 + ny * side_pad),
                (x1 + ux * end_pad, y1 + uy * end_pad),
                (x1 - nx * side_pad, y1 - ny * side_pad),
                (x0 - nx * side_pad, y0 - ny * side_pad),
            ]
            mids = [
                (
                    (cap[i][0] + cap[(i + 1) % len(cap)][0]) * 0.5,
                    (cap[i][1] + cap[(i + 1) % len(cap)][1]) * 0.5,
                )
                for i in range(len(cap))
            ]
            d = f"M {f1(mids[-1][0])} {f1(mids[-1][1])}"
            for i in range(len(cap)):
                d += f" Q {f1(cap[i][0])} {f1(cap[i][1])}, {f1(mids[i][0])} {f1(mids[i][1])}"
            d += " Z"
            canvas.add(
                f'<path d="{d}" fill="{pal["fill"]}" fill-opacity="0.34" '
                f'stroke="{pal["stroke"]}" stroke-width="2.1" stroke-linejoin="round"{dash}/>'
            )
            gbox = (
                min(p[0] for p in cap),
                min(p[1] for p in cap),
                max(p[0] for p in cap),
                max(p[1] for p in cap),
            )
        else:
            mx = sum(p[0] for p in hull) / len(hull)
            my = sum(p[1] for p in hull) / len(hull)
            expanded: list[tuple[float, float]] = []
            pad_r = 92.0
            for px, py in hull:
                vx, vy = px - mx, py - my
                dist = math.hypot(vx, vy) or 1.0
                expanded.append((px + (vx / dist) * pad_r, py + (vy / dist) * pad_r))
            mids = [
                (
                    (expanded[i][0] + expanded[(i + 1) % len(expanded)][0]) * 0.5,
                    (expanded[i][1] + expanded[(i + 1) % len(expanded)][1]) * 0.5,
                )
                for i in range(len(expanded))
            ]
            d = f"M {f1(mids[-1][0])} {f1(mids[-1][1])}"
            for i in range(len(expanded)):
                d += f" Q {f1(expanded[i][0])} {f1(expanded[i][1])}, {f1(mids[i][0])} {f1(mids[i][1])}"
            d += " Z"
            canvas.add(
                f'<path d="{d}" fill="{pal["fill"]}" fill-opacity="0.34" '
                f'stroke="{pal["stroke"]}" stroke-width="2.1" stroke-linejoin="round"{dash}/>'
            )
            d2 = f"M {f1(mids[-1][0] + 1.2)} {f1(mids[-1][1] - 0.8)}"
            for i in range(len(expanded)):
                jx, jy = grng.uniform(-2.0, 2.0), grng.uniform(-2.0, 2.0)
                d2 += (
                    f" Q {f1(expanded[i][0] + jx)} {f1(expanded[i][1] + jy)}, "
                    f"{f1(mids[i][0] + jx * 0.5)} {f1(mids[i][1] + jy * 0.5)}"
                )
            d2 += " Z"
            canvas.add(
                f'<path d="{d2}" fill="none" stroke="{pal["stroke"]}" '
                f'stroke-width="1.2" opacity="0.5"{dash}/>'
            )
            gbox = (
                min(p[0] for p in expanded),
                min(p[1] for p in expanded),
                max(p[0] for p in expanded),
                max(p[1] for p in expanded),
            )
        gx1, gy1, gx2, gy2 = gbox
        pref_x = (gx1 + gx2) * 0.5
        pref_y = (gy1 - 14.0) if gi % 2 == 0 else (gy2 + 14.0)
        pending_group_pills.append(
            (pref_x, pref_y, grp["label"], pal["stroke"], pal["fill"], gbox)
        )

    # Edges (arrows only; edge pills deferred until after nodes so nodes never cover labels)
    pending_edge_pills: list[tuple[float, float, str, str]] = []
    for ei, ed in enumerate(edges):
        if ed["from"] not in pos or ed["to"] not in pos:
            continue
        x1, y1 = pos[ed["from"]]
        x2, y2 = pos[ed["to"]]
        pal = tone_of(ed.get("tone"), "slate")
        dx, dy = x2 - x1, y2 - y1
        d = math.hypot(dx, dy) or 1.0
        if d > 60:
            shrink = 30.0 / d
            x1, y1 = x1 + dx * shrink, y1 + dy * shrink
            x2, y2 = x2 - dx * shrink, y2 - dy * shrink
        curve = float(ed.get("curve", 0.0))
        is_dashed = (ed.get("style") == "dashed") or bool(ed.get("dashed"))
        canvas.add(
            sketch_arrow_svg(
                sub_rng(seed, f"ed_{ei}"),
                x1,
                y1,
                x2,
                y2,
                stroke=pal["stroke"],
                width=1.8,
                dashed=is_dashed,
                curve=curve,
            )
        )
        if ed.get("label"):
            nx, ny = (
                -(y2 - y1) / (math.hypot(x2 - x1, y2 - y1) or 1.0),
                (x2 - x1) / (math.hypot(x2 - x1, y2 - y1) or 1.0),
            )
            ex_mid = (x1 + x2) * 0.5 + nx * (curve * 0.5)
            ey_mid = (y1 + y2) * 0.5 + ny * (curve * 0.5) - 6.0
            pending_edge_pills.append((ex_mid, ey_mid, ed["label"], pal["stroke"]))

    # Keys on hash ring
    obstacles: list[tuple[float, float, float, float]] = []
    if mode == "ring":
        cl_w = (
            measure_px(spec.get("center_label", "0 ~ 2^32 - 1"), 15.0, bold=True) + 12.0
        )
        if spec.get("center_sub"):
            cl_w = max(cl_w, measure_px(spec["center_sub"], 12.0) + 12.0)
        obstacles.append(
            (
                cx - cl_w * 0.5,
                cy - 22.0,
                cx + cl_w * 0.5,
                cy + (26.0 if spec.get("center_sub") else 8.0),
            )
        )
    pending_key_pills: list[tuple[float, float, str, str, str]] = []
    for ki, ky in enumerate(keys):
        ang = math.radians(float(ky["angle"]))
        kpal = tone_of(ky.get("tone"), "amber")
        kx = cx + (radius + 32) * math.cos(ang)
        ky_y = cy + (radius + 32) * math.sin(ang)
        tx_r = cx + radius * math.cos(ang)
        ty_r = cy + radius * math.sin(ang)
        canvas.add(
            sketch_arrow_svg(
                sub_rng(seed, f"k_{ki}"),
                kx,
                ky_y,
                tx_r,
                ty_r,
                stroke=kpal["stroke"],
                width=1.6,
            )
        )
        target_id = ky.get("target_node")
        if target_id and target_id in pos:
            nx_t, ny_t = pos[target_id]
            dx_k, dy_k = nx_t - tx_r, ny_t - ty_r
            dist_k = math.hypot(dx_k, dy_k) or 1.0
            if dist_k > 24.0:
                canvas.add(
                    sketch_arrow_svg(
                        sub_rng(seed, f"kt_{ki}"),
                        tx_r,
                        ty_r,
                        nx_t - dx_k / dist_k * 22.0,
                        ny_t - dy_k / dist_k * 22.0,
                        stroke=kpal["stroke"],
                        width=1.5,
                        dashed=True,
                        curve=16.0,
                    )
                )
        pending_key_pills.append((kx, ky_y, ky["label"], kpal["stroke"], kpal["fill"]))

    # Nodes (record every node box + top icon as an obstacle for all pills)
    for ni, nd in enumerate(nodes):
        px, py = pos[nd["id"]]
        pal = tone_of(nd.get("tone"), "blue")
        nrng = sub_rng(seed, f"qnd_{ni}")
        nw = max(72.0, measure_px(nd["label"], 13.0, bold=True) + 26)
        if nd.get("tag"):
            nw = max(nw, measure_px(nd["tag"], 10.8) + 22)
        nh = 44.0 if nd.get("tag") else 34.0
        canvas.add(
            sketch_rect_svg(
                canvas,
                nrng,
                px - nw * 0.5,
                py - nh * 0.5,
                nw,
                nh,
                stroke=pal["stroke"],
                fill=pal["fill"],
                rx=16,
            )
        )
        top_extra = 0.0
        if nd.get("icon"):
            canvas.add(
                sketch_icon_svg(nd["icon"], px, py - nh * 0.5 - 9, pal["stroke"])
            )
            top_extra = 18.0
        canvas.add(
            f'<text x="{f1(px)}" y="{f1(py + (-2 if nd.get("tag") else 5))}" text-anchor="middle" '
            f'font-family="{escape(FONT_HAND)}" font-size="13.5" font-weight="700" '
            f'fill="{pal["text"]}">{escape(nd["label"])}</text>'
        )
        if nd.get("tag"):
            canvas.add(
                f'<text x="{f1(px)}" y="{f1(py + 14)}" text-anchor="middle" '
                f'font-size="10.8" fill="{MUTED_TEXT}">{escape(nd["tag"])}</text>'
            )
        obstacles.append(
            (
                px - nw * 0.5 - 3.0,
                py - nh * 0.5 - top_extra - 2.0,
                px + nw * 0.5 + 3.0,
                py + nh * 0.5 + 3.0,
            )
        )

    # Side sticky notes if provided (also obstacles so pills never cross into side notes)
    if has_side:
        sx = w * 0.67
        sw = w - pad_x - sx
        sy = cur_y + 16
        for si, sn in enumerate(spec["side_notes"]):
            sl = wrap_text(sn["text"], sw - 24, 12.5)
            sh = sketch_sticky_note_svg(
                canvas,
                sub_rng(seed, f"side_{si}"),
                sx,
                sy,
                sw,
                sl,
                title=sn.get("title", "关键结论"),
                tone=sn.get("tone", "amber"),
            )
            obstacles.append((sx - 6.0, sy - 6.0, sx + sw + 6.0, sy + sh + 6.0))
            sy += sh + 18

    # Now place all group pills & edge pills on top, strictly avoiding all nodes/icons/side notes
    ring_right = (w * 0.65) if has_side else (w - pad_x)
    q_bounds = (pad_x + 4.0, cur_y + 4.0, ring_right, cur_y + body_h - 4.0)
    for pref_x, pref_y, glbl, gstroke, gfill, _gbox in pending_group_pills:
        gx, gy, _ = _place_pill_avoiding(
            pref_x,
            pref_y,
            glbl,
            12.0,
            q_bounds,
            obstacles,
            prefer_dy=(
                0.0,
                -24.0,
                24.0,
                -48.0,
                48.0,
                -76.0,
                76.0,
                -110.0,
                110.0,
                -150.0,
                150.0,
            ),
            prefer_dx=(0.0, -45.0, 45.0, -95.0, 95.0, -150.0, 150.0, -210.0, 210.0),
        )
        draw_pill_label(
            canvas, gx, gy, glbl, stroke=gstroke, fill=gfill, font_size=12.0
        )

    for ex_mid, ey_mid, elbl, estroke in pending_edge_pills:
        px, py, _ = _place_pill_avoiding(
            ex_mid,
            ey_mid,
            elbl,
            11.0,
            q_bounds,
            obstacles,
            prefer_dy=(0.0, -22.0, 22.0, -44.0, 44.0, -68.0, 68.0),
            prefer_dx=(0.0, -38.0, 38.0, -80.0, 80.0, -130.0, 130.0),
        )
        _draw_leader_if_shifted(canvas, ex_mid, ey_mid, px, py, estroke, threshold=34.0)
        draw_pill_label(canvas, px, py, elbl, stroke=estroke, font_size=11.0)

    for kx, ky_y, klbl, kstroke, kfill in pending_key_pills:
        px, py, _ = _place_pill_avoiding(
            kx,
            ky_y,
            klbl,
            11.2,
            q_bounds,
            obstacles,
            mono=True,
            prefer_dy=(0.0, -22.0, 22.0, -44.0, 44.0),
            prefer_dx=(0.0, -36.0, 36.0, -76.0, 76.0),
        )
        _draw_leader_if_shifted(canvas, kx, ky_y, px, py, kstroke, threshold=28.0)
        draw_pill_label(
            canvas, px, py, klbl, stroke=kstroke, fill=kfill, font_size=11.2, mono=True
        )

    draw_footer_note(
        canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y + body_h + 6
    )
    return canvas


# ---------------------------------------------------------------------------
# Layout 5: matrix_diff (Enterprise divergence comparison grid)
# ---------------------------------------------------------------------------


def render_matrix_diff(spec: dict, seed: str) -> SketchCanvas:
    cols = spec["columns"]
    rows = spec["rows"]
    w = float(spec.get("width", 1120))
    pad_x = 30.0
    table_w = w - pad_x * 2
    name_w = float(spec.get("name_col_width", 172.0))
    rem_w = table_w - name_w
    col_weights = spec.get("col_weights") or [1.0] * len(cols)
    w_sum = sum(col_weights)
    col_ws = [rem_w * (cw / w_sum) for cw in col_weights]

    # Pre-wrap header & cells
    hdr_ls = [wrap_text(c, cw - 18, 13.0, bold=True) for c, cw in zip(cols, col_ws)]
    hdr_h = max(36.0, max(len(ls) for ls in hdr_ls) * 19 + 16)

    row_prep = []
    for r in rows:
        n_ls = wrap_text(r["name"], name_w - 22, 13.5, bold=True)
        sub_ls = (
            wrap_text(r.get("subtitle", ""), name_w - 22, 11.0)
            if r.get("subtitle")
            else []
        )
        cells_ls = [
            wrap_text(str(cell), cw - 18, 12.2) for cell, cw in zip(r["cells"], col_ws)
        ]
        lh = max(
            14 + len(n_ls) * 19 + len(sub_ls) * 15 + (20 if r.get("badge") else 0) + 10,
            max(len(ls) * 18 + 20 for ls in cells_ls),
        )
        row_prep.append((r, n_ls, sub_ls, cells_ls, max(48.0, lh)))

    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "企业魔改对照",
    )
    total_y = top_y + hdr_h + sum(rp[4] + 8 for rp in row_prep) + 14
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        total_y += 34 + len(nl) * 18.5

    canvas = SketchCanvas(w, total_y, spec["title"], seed)
    cur_y = draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "企业魔改对照",
    )

    # Header bar
    canvas.add(
        sketch_rect_svg(
            canvas,
            sub_rng(seed, "thdr"),
            pad_x,
            cur_y,
            table_w,
            hdr_h,
            stroke="#2B2D42",
            fill="#EDE9FE",
            rx=8,
            fill_style="hachure",
            shadow=False,
        )
    )
    canvas.add(
        f'<text x="{f1(pad_x + 12)}" y="{f1(cur_y + hdr_h * 0.5 + 5)}" '
        f'font-family="{escape(FONT_HAND)}" font-size="13.5" font-weight="700" fill="#2B2D42">'
        f"{escape(spec.get('name_col_title', '系统 / 实现'))}</text>"
    )
    cx = pad_x + name_w
    for ci, (ls, cw) in enumerate(zip(hdr_ls, col_ws)):
        canvas.add(
            sketch_line_svg(
                sub_rng(seed, f"hv_{ci}"),
                cx,
                cur_y + 4,
                cx,
                cur_y + hdr_h - 4,
                stroke="#B4AEC8",
                width=1.2,
                double=False,
            )
        )
        ty = cur_y + (hdr_h - len(ls) * 18) * 0.5 + 14
        for ln in ls:
            canvas.add(
                f'<text x="{f1(cx + 10)}" y="{f1(ty)}" font-family="{escape(FONT_HAND)}" '
                f'font-size="13" font-weight="700" fill="#2B2D42">{escape(ln)}</text>'
            )
            ty += 18
        cx += cw
    cur_y += hdr_h + 8

    # Data rows
    for ri, (r, n_ls, sub_ls, cells_ls, rh) in enumerate(row_prep):
        pal = tone_of(
            r.get("tone"), ["blue", "green", "amber", "purple", "teal", "red"][ri % 6]
        )
        rrng = sub_rng(seed, f"row_{ri}")
        bg = "#FFFFFF" if ri % 2 == 0 else "#FBF8F1"
        canvas.add(
            sketch_rect_svg(
                canvas,
                rrng,
                pad_x,
                cur_y,
                table_w,
                rh,
                stroke="#CFC7B6",
                fill=bg,
                rx=8,
                shadow=False,
                stroke_width=1.4,
            )
        )
        # Left colored accent strip
        canvas.add(
            f'<rect x="{f1(pad_x + 2)}" y="{f1(cur_y + 2)}" width="6" height="{f1(rh - 4)}" rx="3" '
            f'fill="{pal["stroke"]}" opacity="0.82"/>'
        )
        ty = cur_y + 21
        for ln in n_ls:
            canvas.add(
                f'<text x="{f1(pad_x + 16)}" y="{f1(ty)}" font-family="{escape(FONT_HAND)}" '
                f'font-size="13.5" font-weight="700" fill="{pal["text"]}">{escape(ln)}</text>'
            )
            ty += 19
        for ln in sub_ls:
            canvas.add(
                f'<text x="{f1(pad_x + 16)}" y="{f1(ty)}" font-size="11" '
                f'fill="{MUTED_TEXT}">{escape(ln)}</text>'
            )
            ty += 15
        if r.get("badge"):
            bw = measure_px(r["badge"], 10.5, bold=True) + 12
            canvas.add(
                f'<rect x="{f1(pad_x + 16)}" y="{f1(ty - 10)}" width="{f1(bw)}" height="18" rx="9" '
                f'fill="{pal["fill"]}" stroke="{pal["stroke"]}" stroke-width="1"/>'
                f'<text x="{f1(pad_x + 16 + bw * 0.5)}" y="{f1(ty + 2.5)}" text-anchor="middle" '
                f'font-size="10.5" font-weight="700" fill="{pal["text"]}">{escape(r["badge"])}</text>'
            )

        cx = pad_x + name_w
        for ci, (ls, cw) in enumerate(zip(cells_ls, col_ws)):
            canvas.add(
                sketch_line_svg(
                    sub_rng(seed, f"rv_{ri}_{ci}"),
                    cx,
                    cur_y + 6,
                    cx,
                    cur_y + rh - 6,
                    stroke="#E5DFD3",
                    width=1.0,
                    double=False,
                )
            )
            cty = cur_y + 21
            for ln in ls:
                canvas.add(
                    f'<text x="{f1(cx + 10)}" y="{f1(cty)}" font-size="12.2" '
                    f'fill="#2B2D42">{escape(ln)}</text>'
                )
                canvas.record_text(
                    cx + 10,
                    cty - 12,
                    cx + 10 + measure_px(ln, 12.2),
                    cty + 3,
                    f"cell:{ln[:10]}",
                    parent=(cx, cur_y, cx + cw, cur_y + rh),
                )
                cty += 18
            cx += cw
        cur_y += rh + 8

    draw_footer_note(canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y + 4)
    return canvas


# ---------------------------------------------------------------------------
# Layout 6: decision_tree (Layered scenario selection flowchart)
# ---------------------------------------------------------------------------


def render_decision_tree(spec: dict, seed: str) -> SketchCanvas:
    nodes = {n["id"]: n for n in spec["nodes"]}
    edges = spec["edges"]
    w = float(spec.get("width", 1060))
    pad_x = 34.0

    # BFS layer assignment from root(s)
    indeg = {nid: 0 for nid in nodes}
    children: dict[str, list[str]] = {nid: [] for nid in nodes}
    for e in edges:
        if e["from"] in nodes and e["to"] in nodes:
            indeg[e["to"]] += 1
            children[e["from"]].append(e["to"])
    roots = [nid for nid, d in indeg.items() if d == 0] or [next(iter(nodes))]
    rank: dict[str, int] = {}
    queue = [(r, 0) for r in roots]
    while queue:
        u, d = queue.pop(0)
        if u not in rank or d > rank[u]:
            rank[u] = d
            for v in children[u]:
                if d + 1 < 12:
                    queue.append((v, d + 1))
    for nid in nodes:
        rank.setdefault(nid, 0)

    layers: dict[int, list[str]] = {}
    for nid, r in rank.items():
        layers.setdefault(r, []).append(nid)
    max_r = max(layers)

    # Measure each node
    box_dim: dict[str, tuple[float, float, list[str], list[str]]] = {}
    for r in range(max_r + 1):
        nids = layers.get(r, [])
        slot_w = (w - pad_x * 2 - 22 * max(0, len(nids) - 1)) / max(1, len(nids))
        for nid in nids:
            nd = nodes[nid]
            kind = nd.get("kind", "choice")
            max_nw = min(slot_w, 290.0 if kind != "question" else 260.0)
            max_nw = max(max_nw, 140.0)
            pad_in = 34.0 if kind == "question" else 24.0
            lbl_ls = wrap_text(nd["label"], max_nw - pad_in, 13.5, bold=True)
            det_ls = (
                wrap_text(nd.get("detail", ""), max_nw - 22, 11.8)
                if nd.get("detail")
                else []
            )
            nw = max(
                min(
                    max_nw,
                    max(measure_px(ln, 13.5, bold=True) for ln in lbl_ls) + pad_in + 12,
                ),
                138.0,
            )
            if det_ls:
                nw = max(
                    nw, min(max_nw, max(measure_px(ln, 11.8) for ln in det_ls) + 26)
                )
            nh = (
                (len(lbl_ls) * 20 + 28)
                if kind == "question"
                else (18 + len(lbl_ls) * 19 + len(det_ls) * 17 + 12)
            )
            box_dim[nid] = (nw, max(nh, 54.0), lbl_ls, det_ls)

    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "选型决策树",
    )
    layer_gap = 58.0
    layer_y: dict[int, float] = {}
    layer_h: dict[int, float] = {}
    cur_y = top_y + 6
    for r in range(max_r + 1):
        layer_y[r] = cur_y
        lh = max(box_dim[nid][1] for nid in layers[r])
        layer_h[r] = lh
        cur_y += lh + layer_gap
    total_y = cur_y - layer_gap + 22
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        total_y += 34 + len(nl) * 18.5

    canvas = SketchCanvas(w, total_y, spec["title"], seed)
    draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "选型决策树",
    )

    centers: dict[str, tuple[float, float, float, float]] = {}
    for r in range(max_r + 1):
        nids = layers[r]
        total_row_w = sum(box_dim[nid][0] for nid in nids) + 22 * max(0, len(nids) - 1)
        sx = (w - total_row_w) * 0.5
        for nid in nids:
            nw, nh, _, _ = box_dim[nid]
            cx = sx + nw * 0.5
            cy = layer_y[r] + layer_h[r] * 0.5
            centers[nid] = (cx, cy, nw, nh)
            sx += nw + 22

    # Edges first (arrows only; pill labels deferred until after nodes!)
    pending_dt_pills: list[tuple[float, float, str, str]] = []
    for ei, ed in enumerate(edges):
        if ed["from"] not in centers or ed["to"] not in centers:
            continue
        x1, y1, _, h1 = centers[ed["from"]]
        x2, y2, _, h2 = centers[ed["to"]]
        pal = tone_of(ed.get("tone"), "slate")
        canvas.add(
            sketch_arrow_svg(
                sub_rng(seed, f"de_{ei}"),
                x1,
                y1 + h1 * 0.5 + 2,
                x2,
                y2 - h2 * 0.5 - 3,
                stroke=pal["stroke"],
                width=1.8,
            )
        )
        if ed.get("label"):
            lx = x1 + (x2 - x1) * 0.45
            ly = (y1 + h1 * 0.5 + y2 - h2 * 0.5) * 0.5
            pending_dt_pills.append((lx, ly, ed["label"], pal["stroke"]))

    # Nodes (collect all node boxes as obstacles for edge pills)
    dt_obstacles: list[tuple[float, float, float, float]] = []
    for nid, (cx, cy, nw, nh) in centers.items():
        nd = nodes[nid]
        raw_kind = nd.get("kind", "choice")
        kind = {
            "recommend": "choice",
            "antipattern": "anti_pattern",
        }.get(raw_kind, raw_kind)
        _, _, lbl_ls, det_ls = box_dim[nid]
        nrng = sub_rng(seed, f"dn_{nid}")
        default_tone = {
            "question": "amber",
            "choice": "green",
            "anti_pattern": "red",
        }.get(kind, "blue")
        pal = tone_of(nd.get("tone"), default_tone)
        if kind == "question":
            canvas.add(
                sketch_diamond_svg(
                    nrng, cx, cy, nw * 0.56, nh * 0.56, pal["stroke"], pal["fill"]
                )
            )
            dt_obstacles.append(
                (cx - nw * 0.56, cy - nh * 0.56, cx + nw * 0.56, cy + nh * 0.56)
            )
            ty = cy - (len(lbl_ls) - 1) * 9.5 + 4
            for ln in lbl_ls:
                canvas.add(
                    f'<text x="{f1(cx)}" y="{f1(ty)}" text-anchor="middle" '
                    f'font-family="{escape(FONT_HAND)}" font-size="13.5" font-weight="700" '
                    f'fill="{pal["text"]}">{escape(ln)}</text>'
                )
                ty += 19
        else:
            x, y = cx - nw * 0.5, cy - nh * 0.5
            dt_obstacles.append((x, y, x + nw, y + nh))
            canvas.add(
                sketch_rect_svg(
                    canvas,
                    nrng,
                    x,
                    y,
                    nw,
                    nh,
                    stroke=pal["stroke"],
                    fill=pal["fill"],
                    rx=10,
                    fill_style="hachure" if kind == "choice" else "wash",
                    dashed=(kind == "anti_pattern"),
                )
            )
            ty = y + 21
            for ln in lbl_ls:
                canvas.add(
                    f'<text x="{f1(cx)}" y="{f1(ty)}" text-anchor="middle" '
                    f'font-family="{escape(FONT_HAND)}" font-size="13.5" font-weight="700" '
                    f'fill="{pal["text"]}">{escape(ln)}</text>'
                )
                ty += 19
            for ln in det_ls:
                canvas.add(
                    f'<text x="{f1(cx)}" y="{f1(ty)}" text-anchor="middle" '
                    f'font-size="11.8" fill="#2B2D42">{escape(ln)}</text>'
                )
                ty += 17

    # Edge pill labels on top, strictly avoiding all nodes and sibling pills
    dt_bounds = (pad_x, top_y, w - pad_x, cur_y - layer_gap + 10)
    for lx, ly, elbl, estroke in pending_dt_pills:
        px, py, _ = _place_pill_avoiding(
            lx,
            ly,
            elbl,
            11.5,
            dt_bounds,
            dt_obstacles,
            prefer_dy=(0.0, -18.0, 18.0, -34.0, 34.0),
            prefer_dx=(0.0, -36.0, 36.0, -76.0, 76.0, -120.0, 120.0),
        )
        draw_pill_label(
            canvas, px, py, elbl, stroke=estroke, fill=PAPER_BG, font_size=11.5
        )

    draw_footer_note(
        canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y - layer_gap + 14
    )
    return canvas


# ---------------------------------------------------------------------------
# Layout 7: state_machine (Protocol state transitions + guards)
# ---------------------------------------------------------------------------


def render_state_machine(spec: dict, seed: str) -> SketchCanvas:
    states = spec["states"]
    transitions = spec.get("transitions", [])
    guards = spec.get("guards", [])
    w = float(spec.get("width", 1040))
    pad_x = 38.0

    max_row = max(int(s.get("row", 0)) for s in states)
    max_col = max(int(s.get("col", 0)) for s in states)
    col_w = (w - pad_x * 2) / max(1, max_col + 1)
    row_h = float(spec.get("row_height", 155.0))

    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "状态机涂鸦",
    )
    grid_h = (max_row + 1) * row_h + 24
    guard_lines_list = [wrap_text(f"✓ {g}", w - pad_x * 2 - 36, 12.5) for g in guards]
    guard_total_lines = sum(len(ls) for ls in guard_lines_list)
    guard_h = (32 + guard_total_lines * 21 + 14) if guards else 0.0
    note_h = 0.0
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        note_h = 34 + len(nl) * 18.5
    total_h = top_y + grid_h + guard_h + note_h + 20

    canvas = SketchCanvas(w, total_h, spec["title"], seed)
    cur_y = draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        "状态机涂鸦",
    )

    centers: dict[str, tuple[float, float, float, float]] = {}
    for st in states:
        r, c = int(st.get("row", 0)), int(st.get("col", 0))
        cx = pad_x + (c + 0.5) * col_w
        cy = cur_y + (r + 0.5) * row_h
        nw = max(136.0, min(col_w - 38, measure_px(st["label"], 15.0, bold=True) + 46))
        sub_ls = wrap_text(st.get("sub", ""), nw - 22, 11.8) if st.get("sub") else []
        nh = 46.0 + len(sub_ls) * 17.0
        centers[st["id"]] = (cx, cy, nw, nh)

    # Transitions (arrows only; pill labels deferred until after state boxes!)
    pending_tr_pills: list[tuple[float, float, str, str]] = []
    for ti, tr in enumerate(transitions):
        if tr["from"] not in centers or tr["to"] not in centers:
            continue
        pal = tone_of(tr.get("tone"), "ink")
        trng = sub_rng(seed, f"tr_{ti}")
        x1, y1, w1, h1 = centers[tr["from"]]
        x2, y2, w2, h2 = centers[tr["to"]]
        if tr["from"] == tr["to"]:
            lx1, ly1 = x1 - 24, y1 - h1 * 0.5 - 2
            lx2, ly2 = x1 + 24, y1 - h1 * 0.5 - 2
            canvas.add(
                sketch_arrow_svg(
                    trng,
                    lx1,
                    ly1,
                    lx2,
                    ly2,
                    stroke=pal["stroke"],
                    width=1.8,
                    curve=-46.0,
                )
            )
            if tr.get("label"):
                pending_tr_pills.append(
                    (x1, y1 - h1 * 0.5 - 38, tr["label"], pal["stroke"])
                )
        else:
            dx, dy = x2 - x1, y2 - y1
            d = math.hypot(dx, dy) or 1.0
            sx, sy = _ray_rect_exit(x1, y1, w1 * 0.5 + 3, h1 * 0.5 + 3, dx, dy)
            ex, ey = _ray_rect_exit(x2, y2, w2 * 0.5 + 5, h2 * 0.5 + 5, -dx, -dy)
            curve = float(tr.get("curve", 24.0))
            is_dashed = (tr.get("style") == "dashed") or bool(tr.get("dashed"))
            canvas.add(
                sketch_arrow_svg(
                    trng,
                    sx,
                    sy,
                    ex,
                    ey,
                    stroke=pal["stroke"],
                    width=1.9,
                    dashed=is_dashed,
                    curve=curve,
                )
            )
            if tr.get("label"):
                nx, ny = -(ey - sy) / d, (ex - sx) / d
                mx = (sx + ex) * 0.5 + nx * (curve * 0.55)
                my = (sy + ey) * 0.5 + ny * (curve * 0.55)
                pending_tr_pills.append((mx, my, tr["label"], pal["stroke"]))

    # State boxes (collect as obstacles for transition pills)
    sm_obstacles: list[tuple[float, float, float, float]] = []
    for st in states:
        cx, cy, nw, nh = centers[st["id"]]
        pal = tone_of(st.get("tone"), "blue")
        srng = sub_rng(seed, f"sm_{st['id']}")
        canvas.add(
            sketch_rect_svg(
                canvas,
                srng,
                cx - nw * 0.5,
                cy - nh * 0.5,
                nw,
                nh,
                stroke=pal["stroke"],
                fill=pal["fill"],
                rx=22,
                fill_style="hachure",
            )
        )
        top_extra = 0.0
        if st.get("icon"):
            canvas.add(
                sketch_icon_svg(st["icon"], cx, cy - nh * 0.5 - 10, pal["stroke"])
            )
            top_extra = 18.0
        sm_obstacles.append(
            (
                cx - nw * 0.5 - 3.0,
                cy - nh * 0.5 - top_extra - 2.0,
                cx + nw * 0.5 + 3.0,
                cy + nh * 0.5 + 3.0,
            )
        )
        sub_ls = wrap_text(st.get("sub", ""), nw - 22, 11.8) if st.get("sub") else []
        ty = cy - len(sub_ls) * 8.5 + 4
        canvas.add(
            f'<text x="{f1(cx)}" y="{f1(ty)}" text-anchor="middle" '
            f'font-family="{escape(FONT_HAND)}" font-size="15.5" font-weight="700" '
            f'fill="{pal["text"]}">{escape(st["label"])}</text>'
        )
        for ln in sub_ls:
            ty += 18
            canvas.add(
                f'<text x="{f1(cx)}" y="{f1(ty)}" text-anchor="middle" '
                f'font-size="11.8" fill="#2B2D42">{escape(ln)}</text>'
            )

    # Place all transition pills on top, strictly avoiding state boxes, icons, and other pills
    sm_bounds = (pad_x - 10.0, cur_y - 4.0, w - pad_x + 10.0, cur_y + grid_h - 4.0)
    for mx, my, tlbl, tstroke in pending_tr_pills:
        px, py, _ = _place_pill_avoiding(
            mx,
            my,
            tlbl,
            11.5,
            sm_bounds,
            sm_obstacles,
            prefer_dy=(0.0, -22.0, 22.0, -44.0, 44.0, -68.0, 68.0),
            prefer_dx=(0.0, -40.0, 40.0, -84.0, 84.0, -130.0, 130.0),
        )
        _draw_leader_if_shifted(canvas, mx, my, px, py, tstroke, threshold=34.0)
        draw_pill_label(
            canvas, px, py, tlbl, stroke=tstroke, fill=PAPER_BG, font_size=11.5
        )

    cur_y += grid_h
    if guards:
        gh = 30 + guard_total_lines * 21 + 8
        canvas.add(
            sketch_rect_svg(
                canvas,
                sub_rng(seed, "guards"),
                pad_x,
                cur_y,
                w - pad_x * 2,
                gh,
                stroke="#15803D",
                fill="#DCFCE7",
                rx=10,
                shadow=False,
            )
        )
        guards_title = spec.get("guards_title", "核心不变量（Safety Guards）")
        canvas.add(
            f'<text x="{f1(pad_x + 14)}" y="{f1(cur_y + 21)}" font-family="{escape(FONT_HAND)}" '
            f'font-size="13.5" font-weight="700" fill="#14532D">{escape(guards_title)}</text>'
        )
        gy = cur_y + 42
        for g_lines in guard_lines_list:
            for li, ln in enumerate(g_lines):
                gx = pad_x + 16 if li == 0 else pad_x + 30
                canvas.add(
                    f'<text x="{f1(gx)}" y="{f1(gy)}" font-size="12.5" fill="#14532D">{escape(ln)}</text>'
                )
                gy += 21
        cur_y += gh + 14

    draw_footer_note(canvas, sub_rng(seed, "ftr"), spec.get("note", ""), cur_y)
    return canvas


def _convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(
        o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
    ) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _ray_rect_exit(
    cx: float, cy: float, hw: float, hh: float, dx: float, dy: float
) -> tuple[float, float]:
    t_x = hw / abs(dx) if abs(dx) > 1e-6 else float("inf")
    t_y = hh / abs(dy) if abs(dy) > 1e-6 else float("inf")
    t = min(t_x, t_y)
    return (cx + dx * t, cy + dy * t)


# ---------------------------------------------------------------------------
# Layout 8: series_plot (Hand-drawn multi-curve time/parameter series plot)
# ---------------------------------------------------------------------------


def _fmt_tick(v: float) -> str:
    if abs(v) < 1e-9:
        return "0"
    if abs(v - round(v)) < 1e-6:
        return str(round(v))
    if abs(v) >= 100.0:
        return f"{v:.1f}".rstrip("0").rstrip(".")
    return f"{v:.2f}".rstrip("0").rstrip(".")


def _nice_ticks(vmin: float, vmax: float, target: int = 5) -> list[float]:
    span = vmax - vmin
    if span <= 1e-12:
        return [vmin]
    raw_step = span / max(1, target)
    mag = 10.0 ** math.floor(math.log10(raw_step))
    step = raw_step
    for mult in (1.0, 2.0, 2.5, 5.0, 10.0):
        cand = mult * mag
        if cand >= raw_step - 1e-12:
            step = cand
            break
    k_start = math.ceil(vmin / step - 1e-9)
    k_end = math.floor(vmax / step + 1e-9)
    ticks: list[float] = []
    for k in range(k_start, k_end + 1):
        val = round(k * step, 10)
        if vmin - 1e-9 <= val <= vmax + 1e-9:
            ticks.append(0.0 if abs(val) < 1e-12 else val)
    if len(ticks) < 2:
        ticks = [
            round(vmin, 6),
            round(math.fsum([vmin, vmax]) * 0.5, 6),
            round(vmax, 6),
        ]
    return ticks


def render_series_plot(spec: dict, seed: str) -> SketchCanvas:
    series_list = spec.get("series", [])
    thresholds = spec.get("thresholds", [])
    zones = spec.get("zones", [])
    w = float(spec.get("width", 1060))
    target_h = float(spec.get("height", 540))
    pad_x = 34.0

    x_label = str(spec.get("x_label", "")).strip()
    y_label = str(spec.get("y_label", "")).strip()
    x_unit = str(spec.get("x_unit", "")).strip()
    y_unit = str(spec.get("y_unit", "")).strip()
    x_title = (
        f"{x_label} ({x_unit})"
        if (x_label and x_unit and x_unit not in x_label)
        else (x_label or x_unit)
    )
    y_title = (
        f"{y_label} ({y_unit})"
        if (y_label and y_unit and y_unit not in y_label)
        else (y_label or y_unit)
    )

    all_xs: list[float] = []
    all_ys: list[float] = []
    for s in series_list:
        for pt in s.get("points", []):
            all_xs.append(float(pt[0]))
            all_ys.append(float(pt[1]))

    if spec.get("x_range"):
        xmin = float(spec["x_range"][0])
        xmax = float(spec["x_range"][1])
    else:
        zone_xs = [float(z["x1"]) for z in zones] + [float(z["x2"]) for z in zones]
        xs_pool = all_xs or zone_xs or [0.0, 10.0]
        xmin, xmax = min(xs_pool), max(xs_pool)
    if xmax <= xmin:
        xmin -= 1.0
        xmax += 1.0

    if spec.get("y_range"):
        ymin = float(spec["y_range"][0])
        ymax = float(spec["y_range"][1])
    else:
        yt_vals = [
            float(th["value"])
            for th in thresholds
            if th.get("axis", "y") == "y" and "value" in th
        ]
        ys_pool = all_ys + yt_vals if (all_ys or yt_vals) else [0.0, 100.0]
        ymin, ymax = min(ys_pool), max(ys_pool)
        if ymin >= 0.0 and ymax > 0.0 and ymin < 0.35 * ymax:
            ymin = 0.0
        span_y = max(1e-6, ymax - ymin)
        ymax = math.fsum([ymax, span_y * 0.12])
    if ymax <= ymin:
        ymin -= 1.0
        ymax += 1.0

    x_ticks = _nice_ticks(xmin, xmax, target=6)
    y_ticks = _nice_ticks(ymin, ymax, target=5)

    # Pre-measure header and legend layout
    dummy = SketchCanvas(w, 1200, spec["title"], seed)
    top_y = draw_header(
        dummy,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        spec.get("badge", "仿真曲线"),
    )

    tone_cycle = ["red", "green", "blue", "amber", "purple", "teal"]
    legend_rows: list[list[tuple[int, dict, float]]] = []
    if series_list:
        cur_row: list[tuple[int, dict, float]] = []
        cur_x = pad_x
        for si, s in enumerate(series_list):
            name = str(s.get("name", f"Series {si + 1}"))
            item_w = math.fsum([32.0, measure_px(name, 12.5, bold=True), 22.0])
            if cur_row and cur_x + item_w > w - pad_x:
                legend_rows.append(cur_row)
                cur_row = []
                cur_x = pad_x
            cur_row.append((si, s, item_w))
            cur_x = math.fsum([cur_x, item_w])
        if cur_row:
            legend_rows.append(cur_row)

    legend_h = len(legend_rows) * 24.0
    max_ytick_w = max(
        (measure_px(_fmt_tick(t), 11.5, mono=True) for t in y_ticks), default=28.0
    )
    plot_x1 = max(pad_x + 56.0, math.fsum([pad_x, max_ytick_w, 20.0]))

    y_thresh = [th for th in thresholds if th.get("axis", "y") == "y"]
    x_thresh = [th for th in thresholds if th.get("axis") == "x"]
    y_thresh_lbl_ws = [
        measure_px(str(th.get("label", "")), 11.0)
        for th in y_thresh
        if str(th.get("label", "")).strip()
    ]
    if y_thresh_lbl_ws:
        right_pad = min(210.0, max(126.0, max(y_thresh_lbl_ws) + 28.0))
    else:
        right_pad = 24.0
    plot_x2 = w - pad_x - right_pad
    plot_w = max(240.0, plot_x2 - plot_x1)
    plot_x2 = plot_x1 + plot_w

    legend_y = math.fsum([top_y, 6.0])
    y_title_y = math.fsum([legend_y, legend_h, 18.0 if y_title else 4.0])
    plot_y1 = math.fsum([y_title_y, 16.0 if y_title else 8.0])

    note_h = 0.0
    if spec.get("note"):
        nl = wrap_text(f"注：{spec['note']}", w - pad_x * 2 - 20, 12.5)
        note_h = math.fsum([36.0, len(nl) * 18.5])
    x_axis_band = 56.0 if x_title else 34.0
    min_plot_h = 250.0
    req_h = math.fsum([plot_y1, min_plot_h, x_axis_band, note_h, 12.0])
    total_h = max(target_h, req_h)
    plot_y2 = total_h - note_h - x_axis_band - 12.0
    plot_h = plot_y2 - plot_y1

    def map_x(xv: float) -> float:
        return math.fsum([plot_x1, ((xv - xmin) / (xmax - xmin)) * plot_w])

    def map_y(yv: float) -> float:
        return math.fsum([plot_y2, -((yv - ymin) / (ymax - ymin)) * plot_h])

    canvas = SketchCanvas(w, total_h, spec["title"], seed)
    draw_header(
        canvas,
        sub_rng(seed, "hdr"),
        spec["title"],
        spec.get("subtitle", ""),
        spec.get("badge", "仿真曲线"),
    )

    # Top Legend
    for ri, row in enumerate(legend_rows):
        ly = math.fsum([legend_y, ri * 24.0, 10.0])
        lx = pad_x
        for si, s, item_w in row:
            pal = tone_of(s.get("tone"), tone_cycle[si % len(tone_cycle)])
            dashed = s.get("style") == "dashed"
            dash_attr = ' stroke-dasharray="6 4"' if dashed else ""
            canvas.add(
                f'<line x1="{f1(lx)}" y1="{f1(ly)}" x2="{f1(lx + 24)}" y2="{f1(ly)}" '
                f'stroke="{pal["stroke"]}" stroke-width="2.8" stroke-linecap="round"{dash_attr}/>'
            )
            if len(s.get("points", [])) <= 18:
                canvas.add(
                    f'<circle cx="{f1(lx + 12)}" cy="{f1(ly)}" r="3.2" '
                    f'fill="{PAPER_BG}" stroke="{pal["stroke"]}" stroke-width="1.8"/>'
                )
            name = str(s.get("name", f"Series {si + 1}"))
            tx = lx + 30.0
            nw = measure_px(name, 12.5, bold=True)
            canvas.add(
                f'<text x="{f1(tx)}" y="{f1(ly + 4.2)}" font-size="12.5" font-weight="700" '
                f'fill="{pal["text"]}">{escape(name)}</text>'
            )
            canvas.record_text(
                tx,
                ly - 9.0,
                tx + nw,
                ly + 6.0,
                f"leg:{name[:14]}",
                group="peer",
            )
            lx = math.fsum([lx, item_w])

    # Y-axis title (horizontal above Y axis for clean CJK readability)
    if y_title:
        ytw = measure_px(y_title, 12.5, bold=True)
        ytx = max(pad_x, plot_x1 - 6.0)
        canvas.add(
            f'<text x="{f1(ytx)}" y="{f1(y_title_y)}" font-family="{escape(FONT_HAND)}" '
            f'font-size="12.5" font-weight="700" fill="{MUTED_TEXT}">{escape(y_title)}</text>'
        )
        canvas.record_text(
            ytx,
            y_title_y - 13.0,
            ytx + ytw,
            y_title_y + 3.0,
            f"ylabel:{y_title[:12]}",
            group="peer",
        )

    # Plot background
    canvas.add(
        f'<rect x="{f1(plot_x1)}" y="{f1(plot_y1)}" width="{f1(plot_w)}" height="{f1(plot_h)}" '
        f'rx="4" fill="#FFFDF8" fill-opacity="0.72"/>'
    )

    # Shaded vertical zones
    top_pills: list[tuple[float, str, dict[str, str]]] = []
    for zi, z in enumerate(zones):
        zx1_v = max(xmin, min(xmax, float(z["x1"])))
        zx2_v = max(xmin, min(xmax, float(z["x2"])))
        if zx2_v <= zx1_v:
            continue
        px1 = map_x(zx1_v)
        px2 = map_x(zx2_v)
        pal = tone_of(z.get("tone"), "amber")
        canvas.add(
            f'<rect x="{f1(px1)}" y="{f1(plot_y1)}" width="{f1(px2 - px1)}" '
            f'height="{f1(plot_h)}" fill="{pal["fill"]}" fill-opacity="0.48"/>'
        )
        for bx in (px1, px2):
            canvas.add(
                f'<line x1="{f1(bx)}" y1="{f1(plot_y1)}" x2="{f1(bx)}" y2="{f1(plot_y2)}" '
                f'stroke="{pal["stroke"]}" stroke-width="1.1" stroke-dasharray="4 4" opacity="0.5"/>'
            )
        zlbl = str(z.get("label", "")).strip()
        if zlbl:
            top_pills.append(((px1 + px2) * 0.5, zlbl, pal))

    # Gridlines + Y ticks
    prev_yt_y: float | None = None
    for tv in y_ticks:
        ty = map_y(tv)
        if ty < plot_y1 - 1.0 or ty > plot_y2 + 1.0:
            continue
        canvas.add(
            f'<line x1="{f1(plot_x1)}" y1="{f1(ty)}" x2="{f1(plot_x2)}" y2="{f1(ty)}" '
            f'stroke="#E5DFD3" stroke-width="1.0" stroke-dasharray="4 4"/>'
        )
        canvas.add(
            f'<line x1="{f1(plot_x1 - 5)}" y1="{f1(ty)}" x2="{f1(plot_x1)}" y2="{f1(ty)}" '
            f'stroke="#2B2D42" stroke-width="1.4"/>'
        )
        if prev_yt_y is None or abs(ty - prev_yt_y) >= 18.0:
            lbl = _fmt_tick(tv)
            lw = measure_px(lbl, 11.2, mono=True)
            tx = plot_x1 - 9.0
            canvas.add(
                f'<text x="{f1(tx)}" y="{f1(ty + 4.0)}" text-anchor="end" '
                f'font-family="{escape(FONT_MONO)}" font-size="11.2" fill="{MUTED_TEXT}">'
                f"{escape(lbl)}</text>"
            )
            canvas.record_text(
                tx - lw,
                ty - 8.0,
                tx,
                ty + 6.0,
                f"yt:{lbl}",
                group="peer",
            )
            prev_yt_y = ty

    # Gridlines + X ticks
    prev_xt_x2 = -1e9
    for tv in x_ticks:
        tx = map_x(tv)
        if tx < plot_x1 - 1.0 or tx > plot_x2 + 1.0:
            continue
        canvas.add(
            f'<line x1="{f1(tx)}" y1="{f1(plot_y1)}" x2="{f1(tx)}" y2="{f1(plot_y2)}" '
            f'stroke="#E5DFD3" stroke-width="1.0" stroke-dasharray="4 4"/>'
        )
        canvas.add(
            f'<line x1="{f1(tx)}" y1="{f1(plot_y2)}" x2="{f1(tx)}" y2="{f1(plot_y2 + 5)}" '
            f'stroke="#2B2D42" stroke-width="1.4"/>'
        )
        lbl = _fmt_tick(tv)
        lw = measure_px(lbl, 11.2, mono=True)
        bx1 = tx - lw * 0.5
        bx2 = tx + lw * 0.5
        if bx1 >= prev_xt_x2 + 8.0 and bx1 >= 10.0 and bx2 <= w - 10.0:
            ty = plot_y2 + 19.0
            canvas.add(
                f'<text x="{f1(tx)}" y="{f1(ty)}" text-anchor="middle" '
                f'font-family="{escape(FONT_MONO)}" font-size="11.2" fill="{MUTED_TEXT}">'
                f"{escape(lbl)}</text>"
            )
            canvas.record_text(
                bx1,
                ty - 11.0,
                bx2,
                ty + 3.0,
                f"xt:{lbl}",
                group="peer",
            )
            prev_xt_x2 = bx2

    # Hand-drawn L-axes with arrows
    canvas.add(
        sketch_arrow_svg(
            sub_rng(seed, "yaxis"),
            plot_x1,
            plot_y2,
            plot_x1,
            plot_y1 - 4.0,
            stroke="#2B2D42",
            width=2.0,
            head=True,
        )
    )
    canvas.add(
        sketch_arrow_svg(
            sub_rng(seed, "xaxis"),
            plot_x1,
            plot_y2,
            plot_x2 + 4.0,
            plot_y2,
            stroke="#2B2D42",
            width=2.0,
            head=True,
        )
    )

    # X-axis title
    if x_title:
        xtw = measure_px(x_title, 13.0, bold=True)
        xcx = math.fsum([plot_x1, plot_x2]) * 0.5
        xty = plot_y2 + 42.0
        canvas.add(
            f'<text x="{f1(xcx)}" y="{f1(xty)}" text-anchor="middle" '
            f'font-family="{escape(FONT_HAND)}" font-size="13" font-weight="700" '
            f'fill="{MUTED_TEXT}">{escape(x_title)}</text>'
        )
        canvas.record_text(
            xcx - xtw * 0.5,
            xty - 13.0,
            xcx + xtw * 0.5,
            xty + 3.0,
            f"xlabel:{x_title[:12]}",
            group="peer",
        )

    # Threshold lines (horizontal & vertical)
    right_labels: list[tuple[float, str, dict[str, str]]] = []
    for ti, th in enumerate(y_thresh):
        val = float(th["value"])
        if val < ymin - 1e-6 or val > ymax + 1e-6:
            continue
        ty = map_y(val)
        pal = tone_of(th.get("tone"), "red")
        canvas.add(
            sketch_line_svg(
                sub_rng(seed, f"yth_{ti}"),
                plot_x1,
                ty,
                plot_x2,
                ty,
                stroke=pal["stroke"],
                width=1.6,
                roughness=0.5,
                dashed=True,
                double=False,
            )
        )
        lbl = str(th.get("label", "")).strip()
        if lbl:
            right_labels.append((ty, lbl, pal))

    for ti, th in enumerate(x_thresh):
        val = float(th["value"])
        if val < xmin - 1e-6 or val > xmax + 1e-6:
            continue
        tx = map_x(val)
        pal = tone_of(th.get("tone"), "amber")
        canvas.add(
            sketch_line_svg(
                sub_rng(seed, f"xth_{ti}"),
                tx,
                plot_y1,
                tx,
                plot_y2,
                stroke=pal["stroke"],
                width=1.6,
                roughness=0.5,
                dashed=True,
                double=False,
            )
        )
        lbl = str(th.get("label", "")).strip()
        if lbl:
            top_pills.append((tx, lbl, pal))

    # Clipped hand-drawn curves
    clip_id = canvas.next_clip_id()
    canvas.add_def(
        f'<clipPath id="{clip_id}">'
        f'<rect x="{f1(plot_x1 - 3)}" y="{f1(plot_y1 - 3)}" '
        f'width="{f1(plot_w + 6)}" height="{f1(plot_h + 6)}"/>'
        "</clipPath>"
    )
    curve_parts = [f'<g clip-path="url(#{clip_id})">']
    for si, s in enumerate(series_list):
        raw_pts = s.get("points", [])
        if not raw_pts:
            continue
        pal = tone_of(s.get("tone"), tone_cycle[si % len(tone_cycle)])
        srng = sub_rng(seed, f"series_{si}")
        dashed = s.get("style") == "dashed"
        dash_attr = ' stroke-dasharray="8 5"' if dashed else ""
        mapped = [(map_x(float(p[0])), map_y(float(p[1]))) for p in raw_pts]

        def _poly_d(
            pts: list[tuple[float, float]], jit: float, rng_obj: random.Random
        ) -> str:
            segs = []
            for idx, (px, py) in enumerate(pts):
                if 0 < idx < len(pts) - 1 and jit > 0:
                    px = math.fsum([px, rng_obj.uniform(-jit, jit)])
                    py = math.fsum([py, rng_obj.uniform(-jit, jit)])
                segs.append(f"{'M' if idx == 0 else 'L'} {f1(px)} {f1(py)}")
            return " ".join(segs)

        d1 = _poly_d(mapped, 0.35, srng)
        curve_parts.append(
            f'<path d="{d1}" fill="none" stroke="{pal["stroke"]}" stroke-width="2.5" '
            f'stroke-linecap="round" stroke-linejoin="round" opacity="0.96"{dash_attr}/>'
        )
        if not dashed:
            d2 = _poly_d(mapped, 0.85, srng)
            curve_parts.append(
                f'<path d="{d2}" fill="none" stroke="{pal["stroke"]}" stroke-width="1.3" '
                f'stroke-linecap="round" stroke-linejoin="round" opacity="0.46"/>'
            )
        if len(mapped) <= 18:
            for px, py in mapped:
                curve_parts.append(
                    f'<circle cx="{f1(px)}" cy="{f1(py)}" r="3.2" '
                    f'fill="{PAPER_BG}" stroke="{pal["stroke"]}" stroke-width="1.8"/>'
                )
    curve_parts.append("</g>")
    canvas.add("".join(curve_parts))

    # De-collided top pills for zones and vertical thresholds
    placed_top: list[tuple[float, float, float, float]] = []
    for cx, lbl, pal in top_pills:
        pw = measure_px(lbl, 11.0) + 14.0
        ph = 20.0
        clamped_cx = max(plot_x1 + 6.0 + pw * 0.5, min(plot_x2 - 6.0 - pw * 0.5, cx))
        cy = plot_y1 + 15.0
        for _ in range(8):
            bx1 = clamped_cx - pw * 0.5
            by1 = cy - ph * 0.5
            bx2 = clamped_cx + pw * 0.5
            by2 = cy + ph * 0.5
            hit = any(
                min(bx2, ox2) - max(bx1, ox1) > -4.0
                and min(by2, oy2) - max(by1, oy1) > -4.0
                for ox1, oy1, ox2, oy2 in placed_top
            )
            if not hit:
                break
            cy += 24.0
        cy = min(cy, plot_y2 - 14.0)
        bx1 = clamped_cx - pw * 0.5
        by1 = cy - ph * 0.5
        bx2 = clamped_cx + pw * 0.5
        by2 = cy + ph * 0.5
        placed_top.append((bx1, by1, bx2, by2))
        canvas.add(
            f'<rect x="{f1(bx1)}" y="{f1(by1)}" width="{f1(pw)}" height="{f1(ph)}" rx="6" '
            f'fill="{pal["fill"]}" stroke="{pal["stroke"]}" stroke-width="1.1" opacity="0.95"/>'
            f'<text x="{f1(clamped_cx)}" y="{f1(cy + 3.8)}" text-anchor="middle" '
            f'font-size="11.0" font-weight="700" fill="{pal["text"]}">{escape(lbl)}</text>'
        )
        canvas.record_text(bx1, by1, bx2, by2, f"zone:{lbl[:14]}", group="peer")

    # De-collided right-side labels for horizontal y-thresholds
    if right_labels:
        right_labels.sort(key=lambda item: item[0])
        max_rw = max(80.0, w - pad_x - (plot_x2 + 12.0))
        prepared_r: list[tuple[float, list[str], dict[str, str], float, float]] = []
        for orig_ty, lbl, pal in right_labels:
            ls = wrap_text(lbl, max_rw - 14.0, 10.8, bold=True)
            lw = min(
                max_rw,
                max(measure_px(ln, 10.8, bold=True) for ln in ls) + 14.0,
            )
            lh = 8.0 + len(ls) * 14.5
            prepared_r.append((orig_ty, ls, pal, lw, lh))
        ys_placed = [item[0] for item in prepared_r]
        for idx in range(1, len(ys_placed)):
            min_gap = (prepared_r[idx - 1][4] + prepared_r[idx][4]) * 0.5 + 6.0
            ys_placed[idx] = max(ys_placed[idx], ys_placed[idx - 1] + min_gap)
        last_hh = prepared_r[-1][4] * 0.5
        if ys_placed[-1] > plot_y2 - last_hh:
            ys_placed[-1] = plot_y2 - last_hh
            for idx in range(len(ys_placed) - 2, -1, -1):
                min_gap = (prepared_r[idx][4] + prepared_r[idx + 1][4]) * 0.5 + 6.0
                ys_placed[idx] = min(ys_placed[idx], ys_placed[idx + 1] - min_gap)
        for (orig_ty, ls, pal, lw, lh), py in zip(prepared_r, ys_placed):
            py = max(plot_y1 + lh * 0.5, min(plot_y2 - lh * 0.5, py))
            lx = plot_x2 + 10.0
            canvas.add(
                f'<line x1="{f1(plot_x2 + 1)}" y1="{f1(orig_ty)}" '
                f'x2="{f1(lx)}" y2="{f1(py)}" stroke="{pal["stroke"]}" '
                f'stroke-width="1.1" opacity="0.7"/>'
                f'<rect x="{f1(lx)}" y="{f1(py - lh * 0.5)}" width="{f1(lw)}" height="{f1(lh)}" '
                f'rx="5" fill="{pal["fill"]}" stroke="{pal["stroke"]}" stroke-width="1.1" opacity="0.96"/>'
            )
            ty_ln = py - lh * 0.5 + 14.5
            for ln in ls:
                canvas.add(
                    f'<text x="{f1(lx + 7)}" y="{f1(ty_ln)}" font-size="10.8" font-weight="700" '
                    f'fill="{pal["text"]}">{escape(ln)}</text>'
                )
                ty_ln += 14.5
            canvas.record_text(
                lx,
                py - lh * 0.5,
                lx + lw,
                py + lh * 0.5,
                f"yth:{ls[0][:14]}",
                group="peer",
            )

    draw_footer_note(
        canvas,
        sub_rng(seed, "ftr"),
        spec.get("note", ""),
        math.fsum([plot_y2, x_axis_band, 2.0]),
    )
    return canvas


def _convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(
        o: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
    ) -> float:
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower: list[tuple[float, float]] = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper: list[tuple[float, float]] = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _ray_rect_exit(
    cx: float, cy: float, hw: float, hh: float, dx: float, dy: float
) -> tuple[float, float]:
    t_x = hw / abs(dx) if abs(dx) > 1e-6 else float("inf")
    t_y = hh / abs(dy) if abs(dy) > 1e-6 else float("inf")
    t = min(t_x, t_y)
    return (cx + dx * t, cy + dy * t)


RENDERERS = {
    "evolution_chain": render_evolution_chain,
    "spacetime": render_spacetime,
    "log_tape": render_log_tape,
    "quorum_ring": render_quorum_ring,
    "matrix_diff": render_matrix_diff,
    "decision_tree": render_decision_tree,
    "state_machine": render_state_machine,
    "series_plot": render_series_plot,
}


def check_svg_text_overlaps(svg_text: str) -> list[str]:
    """Parse rendered SVG XML and detect real pairwise <text> bounding-box collisions."""
    import re

    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as exc:
        return [f"E-XML: invalid SVG XML ({exc})"]

    boxes: list[tuple[float, float, float, float, str]] = []
    translate_re = re.compile(
        r"translate\(\s*([-+]?\d*\.?\d+)(?:[\s,]+([-+]?\d*\.?\d+))?\s*\)"
    )

    def _walk(elem: ET.Element, dx: float, dy: float, rotated: bool) -> None:
        tf = elem.attrib.get("transform", "")
        is_rot = rotated or ("rotate(" in tf)
        cur_dx, cur_dy = dx, dy
        for m in translate_re.finditer(tf):
            cur_dx += float(m.group(1))
            cur_dy += float(m.group(2)) if m.group(2) is not None else 0.0
        tag = elem.tag.split("}")[-1]
        if tag == "text" and not is_rot:
            txt = "".join(elem.itertext()).strip()
            if txt and "x" in elem.attrib and "y" in elem.attrib:
                try:
                    x = float(elem.attrib["x"]) + cur_dx
                    y = float(elem.attrib["y"]) + cur_dy
                    fs = float(elem.attrib.get("font-size", "13").replace("px", ""))
                except ValueError:
                    x = y = fs = 0.0
                if fs > 0.0:
                    anchor = elem.attrib.get("text-anchor", "start")
                    weight = elem.attrib.get("font-weight", "400")
                    fam = elem.attrib.get("font-family", "")
                    w = measure_px(
                        txt,
                        fs,
                        bold=(weight in ("600", "700", "800", "bold")),
                        mono=("Mono" in fam or "monospace" in fam),
                    )
                    if anchor == "middle":
                        x1, x2 = x - w * 0.5, x + w * 0.5
                    elif anchor == "end":
                        x1, x2 = x - w, x
                    else:
                        x1, x2 = x, x + w
                    y1, y2 = y - fs * 0.85, y + fs * 0.22
                    boxes.append((x1, y1, x2, y2, txt))
        for child in elem:
            _walk(child, cur_dx, cur_dy, is_rot)

    _walk(root, 0.0, 0.0, False)

    errs: list[str] = []
    for i in range(len(boxes)):
        ax1, ay1, ax2, ay2, albl = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx1, by1, bx2, by2, blbl = boxes[j]
            ox = min(ax2, bx2) - max(ax1, bx1)
            oy = min(ay2, by2) - max(ay1, by1)
            if ox > 6.0 and oy > 5.0:
                errs.append(
                    f"E-OVERLAP: text {albl[:24]!r} overlaps {blbl[:24]!r} by {ox:.0f}x{oy:.0f}"
                )
    return errs


def check_svg_safety(svg_text: str) -> list[str]:
    """Verify SVG is GitHub/MkDocs/Feishu-safe pure vector with opaque paper background."""
    errs: list[str] = []
    if "<svg" not in svg_text:
        errs.append("E-SVG: missing <svg> root element")
    if "viewBox=" not in svg_text:
        errs.append("E-VIEWBOX: missing viewBox attribute")
    if "<rect" not in svg_text:
        errs.append("E-BG: missing opaque background <rect>")
    if "<foreignObject" in svg_text or "<script" in svg_text:
        errs.append("E-UNSAFE: contains <foreignObject> or <script>")
    return errs


def render_spec(spec: dict, rel_key: str) -> tuple[str, list[str]]:
    global _BADGE_OVERRIDE
    kind = spec.get("type")
    if kind not in RENDERERS:
        raise ValueError(
            f"{rel_key}: unknown diagram type {kind!r}; expected {sorted(RENDERERS)}"
        )
    seed = f"{rel_key}:{spec.get('seed_salt', '')}"
    prev_badge = _BADGE_OVERRIDE
    _BADGE_OVERRIDE = spec.get("badge") if "badge" in spec else None
    try:
        canvas = RENDERERS[kind](spec, seed)
    finally:
        _BADGE_OVERRIDE = prev_badge
    svg = canvas.to_svg()
    errs = canvas.lint() + check_svg_safety(svg) + check_svg_text_overlaps(svg)
    return svg, errs


def find_specs(chapter_filter: str | None = None) -> list[Path]:
    if not FIGURES_DIR.is_dir():
        return []
    specs = sorted(FIGURES_DIR.glob("*/[0-9][0-9].json"))
    if chapter_filter:
        specs = [
            p
            for p in specs
            if p.parent.name.startswith(chapter_filter)
            or p.parent.name == chapter_filter
        ]
    return specs


def svg_path_for(spec_path: Path) -> Path:
    return ASSETS_DIR / spec_path.parent.name / f"fig-{spec_path.stem}.svg"


def render_png_preview(svg_path: Path, png_path: Path) -> None:
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(chrome).is_file():
        chrome = shutil.which("google-chrome") or shutil.which("chromium") or ""
    if not chrome:
        raise RuntimeError("Headless Chrome not found for --preview")
    svg_text = svg_path.read_text(encoding="utf-8")
    # Extract width/height
    import re

    m_w = re.search(r'width="(\d+)"', svg_text)
    m_h = re.search(r'height="(\d+)"', svg_text)
    vw = int(m_w.group(1)) + 24 if m_w else 1100
    vh = int(m_h.group(1)) + 24 if m_h else 700
    png_path.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for _attempt in range(2):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            html_path = td_path / "preview.html"
            profile_dir = td_path / "profile"
            html_path.write_text(
                "<!doctype html><html><body style='margin:12px;background:#fff;'>"
                f"{svg_text}</body></html>",
                encoding="utf-8",
            )
            try:
                subprocess.run(
                    [
                        chrome,
                        "--headless=new",
                        "--disable-gpu",
                        "--no-first-run",
                        "--no-default-browser-check",
                        f"--user-data-dir={profile_dir}",
                        "--hide-scrollbars",
                        "--force-device-scale-factor=2",
                        f"--window-size={vw},{vh}",
                        f"--screenshot={png_path}",
                        html_path.as_uri(),
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return
            except subprocess.CalledProcessError as exc:
                last_err = exc
    if last_err is not None:
        raise last_err


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build or check hand-drawn sketch SVGs.")
    ap.add_argument(
        "chapter", nargs="?", help="Optional chapter prefix filter, e.g. 06"
    )
    ap.add_argument(
        "--check", action="store_true", help="Verify committed SVGs match specs"
    )
    ap.add_argument(
        "--preview", action="store_true", help="Export PNG previews via Chrome"
    )
    args = ap.parse_args(argv)

    specs = find_specs(args.chapter)
    if not specs:
        print("no figure specs found", file=sys.stderr)
        return 0 if args.check else 1

    errors = 0
    built = 0
    for sp in specs:
        rel = sp.relative_to(ROOT).as_posix()
        data = json.loads(sp.read_text(encoding="utf-8"))
        svg, lint_errs = render_spec(data, rel)
        if lint_errs:
            for e in lint_errs:
                print(f"ERROR {rel}: {e}", file=sys.stderr)
            errors += len(lint_errs)
            continue
        out = svg_path_for(sp)
        if args.check:
            if not out.is_file() or out.read_text(encoding="utf-8") != svg:
                print(f"STALE {out.relative_to(ROOT)}", file=sys.stderr)
                errors += 1
        else:
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(svg, encoding="utf-8")
            built += 1
            if args.preview:
                png = PREVIEW_DIR / sp.parent.name / f"fig-{sp.stem}.png"
                render_png_preview(out, png)

    if errors:
        print(f"sketch_svg failed with {errors} error(s)", file=sys.stderr)
        return 1
    if args.check:
        print(f"sketch_svg --check OK ({len(specs)} figures)")
    else:
        print(f"sketch_svg built {built} figure(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
