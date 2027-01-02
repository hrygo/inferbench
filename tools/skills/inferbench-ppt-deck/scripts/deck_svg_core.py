#!/usr/bin/env python3
"""Pure-vector 1920x1080 (16:9) architectural 2.5D SVG slide engine for InferBench decks."""
from __future__ import annotations

import glob
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deck_tokens import (
    CHROME,
    GRID,
    PRIMITIVES,
    STATUS,
    AccentTokens,
    SeriesPalette,
    ThemePreset,
    get_preset,
    grid_cols,
)

try:
    from PIL import ImageFont
except ImportError:
    ImageFont = None  # type: ignore[assignment]

SVG_NS = "http://www.w3.org/2000/svg"
ET.register_namespace("", SVG_NS)

SKILL_DIR = Path(__file__).resolve().parents[1]
BUILTIN_LOGOS_DIR = SKILL_DIR / "assets" / "logos"

# ── 16:9 Widescreen Spatial Grid Constants ───────────────────────────────────
SW = GRID["SW"]
SH = GRID["SH"]
MX = GRID["MX"]
CW = GRID["CW"]
GUTTER = GRID["GUTTER"]
HDR_H = GRID["HDR_H"]
LEAD_Y = GRID["LEAD_Y"]
LEAD_H = GRID["LEAD_H"]
BODY_Y = GRID["STAGE_Y"]
BODY_B = GRID["STAGE_B"]
BODY_H = BODY_B - BODY_Y

# ── Shared Chrome & Neutral Aliases ──────────────────────────────────────────
IB_BLUE = PRIMITIVES["ib_blue"]["800"]
IB_BLUE_DEEP = PRIMITIVES["ib_blue"]["900"]
IB_BLUE_DARK = PRIMITIVES["ib_blue"]["700"]
IB_BLUE_MID = PRIMITIVES["ib_blue"]["600"]
IB_BLUE_SOFT = PRIMITIVES["ib_blue"]["400"]
IB_SKY = PRIMITIVES["ib_blue"]["300"]

INFRA_INK = CHROME["infra_ink"]
INFRA_PRI = CHROME["infra_primary"]
INFRA_TINT = CHROME["infra_tint"]
INFRA_CARD = CHROME["infra_surface"]
INFRA_BD = CHROME["infra_border"]
INFRA_PLINTH = CHROME["infra_plinth"]

P0 = STATUS["p0_danger"]
IB_RED = P0.accent
IB_RED_INK = P0.ink
IB_RED_BG = P0.bg
IB_RED_TINT = P0.tint
IB_RED_BORDER = P0.border
IB_RED_PLINTH = "#E6BABA"

INK = CHROME["ink_primary"]
INK_2 = "#152133"
BODY = CHROME["ink_body"]
MUTED = CHROME["ink_muted"]
CAPTION = CHROME["ink_caption"]
WHITE = CHROME["card_bg"]
CARD_LINE = CHROME["border_hairline"]
GRID_LINE = CHROME["grid_line"]
AXIS_LINE = CHROME["axis_line"]
SHADOW_BLUE = "#001942"
SHADOW_SLATE = "#1D2939"

SVG_STYLE_CSS = (
    "\n    .svg-sans { font-family: 'Avenir Next', 'PingFang SC', 'Hiragino Sans GB',"
    " 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif; }\n"
    "    .svg-kpi  { font-family: 'DIN Alternate', 'Avenir Next', 'PingFang SC',"
    " 'Hiragino Sans GB', sans-serif; font-variant-numeric: tabular-nums; }\n"
    "    .svg-num  { font-family: 'Avenir Next', 'PingFang SC', 'Hiragino Sans GB',"
    " 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif; font-variant-numeric: tabular-nums; }\n"
    "    .svg-code { font-family: 'JetBrains Mono', 'Menlo', 'SF Mono', 'PingFang SC',"
    " 'Hiragino Sans GB', monospace; font-variant-numeric: tabular-nums; }\n  "
)


@dataclass
class DeckContext:
    deck_title: str = "InferBench Architecture Evaluation"
    footer_left: str = ""
    footer_right: str = ""
    total_pages: int = 1
    preset_id: str = "ib_teal"
    custom_preset: ThemePreset | None = None
    series_a_name: str = "Series A"
    series_b_name: str = "Series B"
    logos: dict[str, Path | str] = field(default_factory=dict)
    autoload_builtin_logos: bool = True

    def resolved_logos(self) -> dict[str, Path | str]:
        out: dict[str, Path | str] = {}
        if self.autoload_builtin_logos and BUILTIN_LOGOS_DIR.is_dir():
            for svg_p in sorted(BUILTIN_LOGOS_DIR.glob("*.svg")):
                out[svg_p.stem] = svg_p
        out.update(self.logos)
        return out

    @property
    def theme(self) -> ThemePreset:
        if self.custom_preset is not None:
            return self.custom_preset
        return get_preset(self.preset_id, self.series_a_name, self.series_b_name)

    @property
    def series_a(self) -> SeriesPalette:
        return self.theme.series_a

    @property
    def series_b(self) -> SeriesPalette:
        return self.theme.series_b

    @property
    def inflection(self) -> AccentTokens:
        return self.theme.inflection

    @property
    def p0(self) -> AccentTokens:
        return P0

    @property
    def chrome(self) -> dict[str, Any]:
        return CHROME


# ── Dynamic Font Resolution & 4x Mixed-Script Measurement ────────────────────
def _resolve_font_path(candidates: list[str], globs: list[str] | None = None) -> str | None:
    for p in candidates:
        if Path(p).is_file():
            return p
    for pat in globs or []:
        for m in sorted(glob.glob(pat, recursive=True)):
            if Path(m).is_file():
                return m
    return None


FONT_CJK_PATH = _resolve_font_path(
    [
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ],
    globs=[
        "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/**/PingFang.ttc",
        "/Library/Fonts/*PingFang*.ttc",
    ],
)
FONT_ASC_PATH = _resolve_font_path(
    [
        "/System/Library/Fonts/Avenir Next.ttc",
        "/System/Library/Fonts/HelveticaNeue.ttc",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
)
FONT_KPI_PATH = _resolve_font_path(
    [
        "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
        "/System/Library/Fonts/Avenir Next.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
)
FONT_CODE_PATH = _resolve_font_path(
    [
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/SFNSMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ]
)

_FONT_CACHE: dict[tuple[str | None, int, int], Any] = {}


def _get_font(path: str | None, idx: int, size_4x: int) -> Any:
    key = (path, idx, size_4x)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    if not path or ImageFont is None:
        _FONT_CACHE[key] = None
        return None
    try:
        font = ImageFont.truetype(path, size_4x, index=idx)
    except OSError:
        try:
            font = ImageFont.truetype(path, size_4x, index=0)
        except OSError:
            font = None
    _FONT_CACHE[key] = font
    return font


def _fallback_width(chunk: str, fs: float, is_ascii: bool, style: str, weight: int) -> float:
    if is_ascii:
        k = 0.62 if style == "code" else (0.56 if weight >= 600 else 0.53)
        return len(chunk) * fs * k
    return len(chunk) * fs * (1.03 if weight >= 600 else 1.0)


def measure(text: str, fs: float, bold: bool = False, style: str = "sans", fw: int | None = None) -> float:
    weight = fw if fw is not None else (700 if bold else 400)
    sz4 = max(4, round(fs * 4))
    is_pf = bool(FONT_CJK_PATH and FONT_CJK_PATH.endswith("PingFang.ttc"))
    pf_idx = (11 if weight >= 600 else (7 if weight >= 500 else 3)) if is_pf else 0
    f_cjk = _get_font(FONT_CJK_PATH, pf_idx, sz4)

    if style == "kpi":
        f_asc = _get_font(FONT_KPI_PATH, 0, sz4)
    elif style == "code":
        menlo_idx = 1 if (weight >= 600 and FONT_CODE_PATH and FONT_CODE_PATH.endswith("Menlo.ttc")) else 0
        f_asc = _get_font(FONT_CODE_PATH, menlo_idx, sz4)
    else:
        is_av = bool(FONT_ASC_PATH and FONT_ASC_PATH.endswith("Avenir Next.ttc"))
        av_idx = (0 if weight >= 700 else (2 if weight >= 600 else (5 if weight >= 500 else 7))) if is_av else 0
        f_asc = _get_font(FONT_ASC_PATH, av_idx, sz4)

    total = 0.0
    buf: list[str] = []
    cur_asc: bool | None = None

    def flush(chars: list[str], is_asc: bool) -> float:
        s = "".join(chars)
        font = f_asc if is_asc else f_cjk
        if font is not None:
            return float(font.getlength(s)) / 4.0
        return _fallback_width(s, fs, is_asc, style, weight)

    for ch in text:
        is_asc = ord(ch) < 128
        if cur_asc is None:
            cur_asc = is_asc
            buf.append(ch)
        elif is_asc == cur_asc:
            buf.append(ch)
        else:
            total += flush(buf, cur_asc)
            buf = [ch]
            cur_asc = is_asc
    if buf and cur_asc is not None:
        total += flush(buf, cur_asc)
    return total


def wrap_lines(content: str, max_w: float, fs: float, fw: int = 400, style: str = "sans") -> list[str]:
    if measure(content, fs, fw >= 700, style=style, fw=fw) <= max_w:
        return [content]
    raw_tokens = re.findall(r"\d+(?:,\d+)+(?:\.\d+)?|[A-Za-z0-9_./:%~+\-=#<>×≥≤≈]+|\s+|.", content)
    no_start = set("。，、；：！？）》】」』%)·")
    no_end = set("（(【「『")

    merged_open: list[str] = []
    i = 0
    while i < len(raw_tokens):
        if raw_tokens[i] in no_end and i + 1 < len(raw_tokens):
            merged_open.append(raw_tokens[i] + raw_tokens[i + 1])
            i += 2
        else:
            merged_open.append(raw_tokens[i])
            i += 1

    tokens: list[str] = []
    for tok in merged_open:
        if tok in no_start and tokens:
            tokens[-1] += tok
        else:
            tokens.append(tok)

    lines: list[str] = []
    cur = ""
    for tok in tokens:
        cand = cur + tok
        if measure(cand, fs, fw >= 700, style=style, fw=fw) > max_w and cur.strip():
            lines.append(cur.rstrip())
            cur = tok.lstrip()
        else:
            cur = cand
    if cur.strip():
        lines.append(cur.rstrip())
    if (
        len(lines) >= 2
        and len(lines[-1]) <= 2
        and measure(lines[-2] + lines[-1], fs, fw >= 700, style=style, fw=fw) <= max_w * 1.06
    ):
        lines[-2] += lines[-1]
        lines.pop()
    return lines


# ── Core SVG Primitives ───────────────────────────────────────────────────────
def el(tag: str, attrib: dict[str, object] | None = None, text: str | None = None) -> ET.Element:
    clean = {k: str(v) for k, v in (attrib or {}).items() if v is not None}
    node = ET.Element(f"{{{SVG_NS}}}{tag}", clean)
    if text is not None:
        node.text = text
    return node


def rect(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    fill: str = "none",
    stroke: str | None = None,
    sw: float = 1.0,
    rx: float | None = None,
    opacity: float | None = None,
    dash: str | None = None,
    clip_path: str | None = None,
) -> ET.Element:
    a: dict[str, object] = {"x": f"{x:.1f}", "y": f"{y:.1f}", "width": f"{w:.1f}", "height": f"{h:.1f}", "fill": fill}
    if stroke:
        a["stroke"] = stroke
        a["stroke-width"] = f"{sw:.2g}"
    if rx is not None:
        a["rx"] = f"{rx:.1f}"
    if opacity is not None:
        a["opacity"] = f"{opacity:.3g}"
    if dash:
        a["stroke-dasharray"] = dash
    if clip_path:
        a["clip-path"] = clip_path
    r = el("rect", a)
    parent.append(r)
    return r


def line(
    parent: ET.Element,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    stroke: str,
    sw: float = 1.0,
    dash: str | None = None,
    opacity: float | None = None,
    marker_end: str | None = None,
    linecap: str | None = None,
) -> ET.Element:
    a: dict[str, object] = {
        "x1": f"{x1:.1f}",
        "y1": f"{y1:.1f}",
        "x2": f"{x2:.1f}",
        "y2": f"{y2:.1f}",
        "stroke": stroke,
        "stroke-width": f"{sw:.2g}",
    }
    if dash:
        a["stroke-dasharray"] = dash
    if opacity is not None:
        a["opacity"] = f"{opacity:.3g}"
    if marker_end:
        a["marker-end"] = marker_end
    if linecap:
        a["stroke-linecap"] = linecap
    ln = el("line", a)
    parent.append(ln)
    return ln


def circle(
    parent: ET.Element,
    cx: float,
    cy: float,
    r: float,
    fill: str = "none",
    stroke: str | None = None,
    sw: float = 1.0,
    dash: str | None = None,
    transform: str | None = None,
    linecap: str | None = None,
    opacity: float | None = None,
) -> ET.Element:
    a: dict[str, object] = {"cx": f"{cx:.1f}", "cy": f"{cy:.1f}", "r": f"{r:.1f}", "fill": fill}
    if stroke:
        a["stroke"] = stroke
        a["stroke-width"] = f"{sw:.2g}"
    if dash:
        a["stroke-dasharray"] = dash
    if transform:
        a["transform"] = transform
    if linecap:
        a["stroke-linecap"] = linecap
    if opacity is not None:
        a["opacity"] = f"{opacity:.3g}"
    c = el("circle", a)
    parent.append(c)
    return c


def diamond(
    parent: ET.Element,
    cx: float,
    cy: float,
    r: float,
    fill: str,
    stroke: str = WHITE,
    sw: float = 1.8,
) -> ET.Element:
    d = r * 1.18
    pts = f"{cx:.1f},{cy - d:.1f} {cx + d:.1f},{cy:.1f} {cx:.1f},{cy + d:.1f} {cx - d:.1f},{cy:.1f}"
    poly = el(
        "polygon",
        {"points": pts, "fill": fill, "stroke": stroke, "stroke-width": f"{sw:.2g}", "stroke-linejoin": "round"},
    )
    parent.append(poly)
    return poly


def txt(
    parent: ET.Element,
    x: float,
    y: float,
    content: str,
    fs: float = 16.0,
    fill: str = INK,
    fw: int = 400,
    anchor: str = "start",
    mono: bool = False,
    kpi: bool = False,
    code: bool = False,
    letter_spacing: float | None = None,
) -> ET.Element:
    cls = "svg-kpi" if kpi else ("svg-code" if code else ("svg-num" if mono else "svg-sans"))
    a: dict[str, object] = {
        "class": cls,
        "x": f"{x:.1f}",
        "y": f"{y:.1f}",
        "font-size": f"{fs:.1f}" if fs % 1 else f"{int(fs)}",
        "font-weight": str(fw),
        "fill": fill,
        "text-anchor": anchor,
    }
    if letter_spacing is not None:
        a["letter-spacing"] = f"{letter_spacing:.1f}"
    t = el("text", a, content)
    parent.append(t)
    return t


def rich_txt(
    parent: ET.Element,
    x: float,
    y: float,
    runs: list[tuple[str, str, int]],
    fs: float = 18.5,
    anchor: str = "start",
    mono: bool = False,
    code: bool = False,
) -> ET.Element:
    cls = "svg-code" if code else ("svg-num" if mono else "svg-sans")
    t = el(
        "text",
        {
            "class": cls,
            "x": f"{x:.1f}",
            "y": f"{y:.1f}",
            "font-size": f"{fs:.1f}" if fs % 1 else f"{int(fs)}",
            "text-anchor": anchor,
            "{http://www.w3.org/XML/1998/namespace}space": "preserve",
        },
    )
    for seg, col, fw in runs:
        t.append(el("tspan", {"fill": col, "font-weight": str(fw)}, seg))
    parent.append(t)
    return t


def icon(
    parent: ET.Element,
    href: str,
    x: float,
    y: float,
    size: float,
    color: str | None = None,
    opacity: float | None = None,
) -> ET.Element:
    a: dict[str, object] = {"href": href, "x": f"{x:.1f}", "y": f"{y:.1f}", "width": f"{size:.1f}", "height": f"{size:.1f}"}
    if color:
        a["style"] = f"color:{color}"
    if opacity is not None:
        a["opacity"] = f"{opacity:.3g}"
    u = el("use", a)
    parent.append(u)
    return u


# ── Architectural 2.5D UI Components (Zero Raster Blur Filters) ──────────────
def card_25d(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    fill: str = WHITE,
    stroke: str | None = INFRA_BD,
    sw: float = 1.25,
    rx: float = 12.0,
    plinth: str | None = None,
    depth: float = 1.8,
    shadow_col: str = SHADOW_BLUE,
    shadow_op: float = 0.025,
    specular: bool = True,
) -> None:
    if shadow_op > 0:
        rect(parent, x + 0.8, y + depth + 1.2, w, h, fill=shadow_col, rx=rx, opacity=min(shadow_op, 0.03))
    if plinth and depth > 0:
        rect(parent, x, y + depth, w, h, fill=plinth, rx=rx)
    rect(parent, x, y, w, h, fill=fill, stroke=stroke, sw=sw, rx=rx)
    if specular and w > rx * 2 + 16:
        line(parent, x + rx + 1.5, y + 1.2, x + w - rx - 1.5, y + 1.2, stroke=WHITE, sw=1.1, opacity=0.80, linecap="round")


def joined_card_25d(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    body_fill: str = WHITE,
    hdr_fill: str = INFRA_TINT,
    stroke: str = INFRA_BD,
    divider: str | None = None,
    plinth: str | None = INFRA_PLINTH,
    hdr_h: float = 50.0,
    rx: float = 12.0,
    sw: float = 1.35,
    depth: float = 2.0,
    shadow_col: str = SHADOW_BLUE,
    shadow_op: float = 0.025,
) -> None:
    if shadow_op > 0:
        rect(parent, x + 0.8, y + depth + 1.2, w, h, fill=shadow_col, rx=rx, opacity=min(shadow_op, 0.03))
    if plinth and depth > 0:
        rect(parent, x, y + depth, w, h, fill=plinth, rx=rx)
    rect(parent, x, y, w, h, fill=body_fill, rx=rx)
    d_hdr = (
        f"M {x:.1f} {y + hdr_h:.1f} "
        f"L {x:.1f} {y + rx:.1f} "
        f"A {rx:.1f} {rx:.1f} 0 0 1 {x + rx:.1f} {y:.1f} "
        f"L {x + w - rx:.1f} {y:.1f} "
        f"A {rx:.1f} {rx:.1f} 0 0 1 {x + w:.1f} {y + rx:.1f} "
        f"L {x + w:.1f} {y + hdr_h:.1f} Z"
    )
    parent.append(el("path", {"d": d_hdr, "fill": hdr_fill}))
    line(parent, x + 0.5, y + hdr_h, x + w - 0.5, y + hdr_h, stroke=divider or stroke, sw=1.0, opacity=0.85)
    rect(parent, x, y, w, h, fill="none", stroke=stroke, sw=sw, rx=rx)
    if w > rx * 2 + 16:
        line(parent, x + rx + 1.5, y + 1.2, x + w - rx - 1.5, y + 1.2, stroke=WHITE, sw=1.0, opacity=0.72, linecap="round")


def brand_badge_25d(
    parent: ET.Element,
    palette: SeriesPalette,
    x: float,
    y: float,
    size: float = 34.0,
    logo_id: str | None = None,
    monogram: str | None = None,
) -> None:
    rx = round(size * 0.26, 1)
    rect(parent, x, y + 1.5, size, size, fill=palette.plinth, rx=rx)
    rect(parent, x, y, size, size, fill=WHITE, stroke=palette.border_strong, sw=1.1, rx=rx)
    if logo_id:
        pad = size * 0.14
        href = logo_id if logo_id.startswith("#") else f"#logo-{logo_id}"
        icon(parent, href, x + pad, y + pad, size - 2 * pad)
    else:
        label = (monogram or palette.name[:1]).upper()[:2]
        fs = 18.0 if size >= 40.0 else 14.5
        txt(parent, x + size / 2, y + size / 2 + fs * 0.36, label, fs=fs, fill=palette.ink_strong, fw=700, anchor="middle", kpi=True)


def icon_tile_25d(
    parent: ET.Element,
    href: str,
    x: float,
    y: float,
    size: float,
    bg: str,
    ic_col: str,
    plinth: str | None = None,
) -> None:
    rx = round(size * 0.24, 1)
    if plinth:
        rect(parent, x, y + 1.6, size, size, fill=plinth, rx=rx)
    rect(parent, x, y, size, size, fill=bg, rx=rx)
    line(parent, x + rx, y + 1.1, x + size - rx, y + 1.1, stroke=WHITE, sw=1.0, opacity=0.68, linecap="round")
    ic_sz = size * 0.56
    icon(parent, href, x + (size - ic_sz) / 2, y + (size - ic_sz) / 2, ic_sz, ic_col)


def pill(
    parent: ET.Element,
    x: float,
    y: float,
    label: str,
    bg: str,
    fg: str,
    stroke: str | None = None,
    fs: float = 14.5,
    h: float = 30.0,
    pad_x: float = 13.0,
    fw: int = 600,
    align_right: bool = False,
    min_w: float = 0.0,
    mono: bool = False,
    code: bool = False,
    center_x: float | None = None,
    elevated: bool = False,
) -> tuple[float, float]:
    st = "code" if code else ("num" if mono else "sans")
    w = max(min_w, measure(label, fs, fw >= 600, style=st, fw=fw) + pad_x * 2)
    px = (center_x - w / 2) if center_x is not None else ((x - w) if align_right else x)
    if elevated:
        rect(parent, px + 0.5, y + 1.4, w, h, fill=SHADOW_SLATE, rx=h / 2, opacity=0.03)
    rect(parent, px, y, w, h, fill=bg, stroke=stroke, sw=1.1, rx=h / 2)
    baseline = y + h / 2 + fs * 0.355
    txt(parent, px + w / 2, baseline, label, fs=fs, fill=fg, fw=fw, anchor="middle", mono=mono, code=code)
    return px, w


def bar_25d_h(parent: ET.Element, x: float, y: float, w: float, h: float, fill: str, rx: float = 5.0) -> None:
    if w <= 0.5:
        return
    rect(parent, x, y + 1.5, w, h, fill=SHADOW_SLATE, rx=rx, opacity=0.05)
    rect(parent, x, y, w, h, fill=fill, rx=rx)
    if w > rx * 2 + 5:
        rect(parent, x + rx * 0.55, y + 1.5, max(2.5, w - rx * 1.1), max(2.5, h * 0.26), fill=WHITE, rx=min(rx * 0.5, 3.0), opacity=0.22)


def bar_25d_v(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    front_fill: str,
    side_fill: str,
    top_fill: str,
    dx: float = 7.0,
    dy: float = 4.8,
) -> None:
    if h <= 1.0:
        return
    parent.append(
        el(
            "polygon",
            {
                "points": f"{x + 2:.1f},{y + h:.1f} {x + w + dx + 3:.1f},{y + h:.1f} {x + w + dx + 5:.1f},{y + h - 2.5:.1f} {x + w:.1f},{y + h - 2.5:.1f}",
                "fill": SHADOW_SLATE,
                "opacity": "0.06",
            },
        )
    )
    parent.append(
        el(
            "polygon",
            {
                "points": f"{x + w:.1f},{y:.1f} {x + w + dx:.1f},{y - dy:.1f} {x + w + dx:.1f},{y + h - dy:.1f} {x + w:.1f},{y + h:.1f}",
                "fill": side_fill,
            },
        )
    )
    parent.append(
        el(
            "polygon",
            {
                "points": f"{x:.1f},{y:.1f} {x + dx:.1f},{y - dy:.1f} {x + w + dx:.1f},{y - dy:.1f} {x + w:.1f},{y:.1f}",
                "fill": top_fill,
            },
        )
    )
    rect(parent, x, y, w, h, fill=front_fill)
    line(parent, x + 1.2, y + 1.2, x + w - 1.2, y + 1.2, stroke=WHITE, sw=1.0, opacity=0.32)


def vs_medallion(
    parent: ET.Element,
    cx: float,
    cy: float,
    col_left: str,
    col_right: str,
    r: float = 29.0,
    label: str = "VS",
) -> None:
    circle(parent, cx, cy, r, fill=col_left)
    parent.append(el("path", {"d": f"M {cx:.1f} {cy - r:.1f} A {r:.1f} {r:.1f} 0 0 1 {cx:.1f} {cy + r:.1f} Z", "fill": col_right}))
    line(parent, cx, cy - r + 1.0, cx, cy + r - 1.0, stroke=WHITE, sw=1.6, opacity=0.80)
    circle(parent, cx, cy, r, fill="none", stroke=WHITE, sw=3.5)
    txt(parent, cx, cy + 7.5, label, fs=21.0, fill=WHITE, fw=700, anchor="middle", kpi=True)


def legend_swatches(
    parent: ET.Element,
    x: float,
    y: float,
    items: list[tuple[str, str, str]],
    prefix: str | None = None,
    fs: float = 14.5,
    gap: float = 22.0,
) -> float:
    cx = x
    if prefix:
        txt(parent, cx, y, prefix, fs=fs, fill=MUTED, fw=500)
        cx += measure(prefix, fs, False, fw=500) + 8.0
    for kind, col, label in items:
        if kind == "rect":
            rect(parent, cx, y - 11.5, 14.5, 12.5, fill=col, rx=2.5)
            cx += 21.0
        elif kind == "dot":
            circle(parent, cx + 5.5, y - 5.4, 5.2, fill=col, stroke=WHITE, sw=1.1)
            cx += 18.0
        elif kind == "line":
            line(parent, cx, y - 5.4, cx + 22.0, y - 5.4, stroke=col, sw=3.0, linecap="round")
            circle(parent, cx + 11.0, y - 5.4, 4.2, fill=col, stroke=WHITE, sw=1.2)
            cx += 29.0
        elif kind == "line_diamond":
            line(parent, cx, y - 5.4, cx + 22.0, y - 5.4, stroke=col, sw=3.0, linecap="round")
            diamond(parent, cx + 11.0, y - 5.4, 4.4, fill=col, stroke=WHITE, sw=1.2)
            cx += 29.0
        elif kind == "dash":
            line(parent, cx, y - 5.4, cx + 22.0, y - 5.4, stroke=col, sw=2.6, dash="5.5 3", linecap="round")
            circle(parent, cx + 11.0, y - 5.4, 3.8, fill=WHITE, stroke=col, sw=1.8)
            cx += 29.0
        elif kind == "dash_diamond":
            line(parent, cx, y - 5.4, cx + 22.0, y - 5.4, stroke=col, sw=2.6, dash="5.5 3", linecap="round")
            diamond(parent, cx + 11.0, y - 5.4, 4.2, fill=WHITE, stroke=col, sw=1.8)
            cx += 29.0
        txt(parent, cx, y, label, fs=fs, fill=BODY, fw=500)
        cx += measure(label, fs, False, fw=500) + gap
    return cx


# ── Shared Defs (Gradients, Markers, Custom Logos & 29 Duotone Symbols) ──────
def _extract_svg_path_and_viewbox(source: Path | str) -> tuple[str, str]:
    if isinstance(source, Path) or (isinstance(source, str) and source.endswith(".svg") and Path(source).is_file()):
        root = ET.fromstring(Path(source).read_text(encoding="utf-8"))
        vb = root.attrib.get("viewBox", "0 0 24 24")
        for node in root.iter():
            if node.tag.split("}")[-1] == "path" and "d" in node.attrib:
                return node.attrib["d"], vb
        raise RuntimeError(f"No <path> found in {source}")
    return str(source), "0 0 24 24"


def build_shared_defs(
    ctx: DeckContext,
    extra_clips: list[tuple[str, float, float, float, float, float]] | None = None,
) -> ET.Element:
    defs = el("defs")
    sa, sb, inf = ctx.series_a, ctx.series_b, ctx.inflection

    bg = el("linearGradient", {"id": "slideBgGrad", "x1": "0", "y1": "0", "x2": "0", "y2": "1"})
    for off, col in [("0%", CHROME["canvas_bg"]), ("100%", CHROME["canvas_bg_end"])]:
        bg.append(el("stop", {"offset": off, "stop-color": col}))
    defs.append(bg)

    cov_end = "#592205" if ctx.theme.id == "ib_amber" else "#074B58"
    cov = el("linearGradient", {"id": "coverGrad", "x1": "0", "y1": "0", "x2": "1", "y2": "0.88"})
    for off, col in [("0%", "#001942"), ("54%", "#002F76"), ("100%", cov_end)]:
        cov.append(el("stop", {"offset": off, "stop-color": col}))
    defs.append(cov)

    hdr = el("linearGradient", {"id": "ibHdrGrad", "x1": "0", "y1": "0", "x2": "1", "y2": "0"})
    for off, col in [("0%", CHROME["header_grad"][0]), ("58%", CHROME["header_grad"][1]), ("100%", CHROME["header_grad"][2])]:
        hdr.append(el("stop", {"offset": off, "stop-color": col}))
    defs.append(hdr)

    for gid, c0, c1, c2 in [
        ("seriesALogoGrad", sa.ink_strong, sa.primary, sa.badge_bg),
        ("seriesBLogoGrad", sb.ink_strong, sb.primary, sb.badge_bg),
    ]:
        lg = el("linearGradient", {"id": gid, "x1": "0", "y1": "0.1", "x2": "1", "y2": "0.9"})
        lg.append(el("stop", {"offset": "0%", "stop-color": c0}))
        lg.append(el("stop", {"offset": "55%", "stop-color": c1}))
        lg.append(el("stop", {"offset": "100%", "stop-color": c2}))
        defs.append(lg)

    for gid, stops in [
        ("seriesAAreaGrad", [("0%", sa.primary, "0.14"), ("100%", sa.primary, "0.01")]),
        ("seriesBAreaGrad", [("0%", sb.primary, "0.14"), ("100%", sb.primary, "0.01")]),
        ("seriesABarGrad", [("0%", sa.primary, "1"), ("100%", sa.ink_strong, "1")]),
        ("seriesBBarGrad", [("0%", sb.primary, "1"), ("100%", sb.ink_strong, "1")]),
    ]:
        lg = el("linearGradient", {"id": gid, "x1": "0", "y1": "0", "x2": "0", "y2": "1"})
        for off, col, op in stops:
            lg.append(el("stop", {"offset": off, "stop-color": col, "stop-opacity": op}))
        defs.append(lg)

    for gid, x1, x2, c0, c1 in [
        ("bfSeriesAGrad", "1", "0", sa.ink_strong, sa.primary),
        ("bfSeriesBGrad", "0", "1", sb.ink_strong, sb.primary),
    ]:
        lg = el("linearGradient", {"id": gid, "x1": x1, "y1": "0", "x2": x2, "y2": "0"})
        lg.append(el("stop", {"offset": "0%", "stop-color": c0}))
        lg.append(el("stop", {"offset": "100%", "stop-color": c1}))
        defs.append(lg)

    for mid, col in [
        ("arrBlue", IB_BLUE),
        ("arrSeriesA", sa.primary),
        ("arrSeriesB", sb.primary),
        ("arrInflect", inf.accent),
        ("arrSlate", MUTED),
        ("arrRed", IB_RED),
    ]:
        mk = el("marker", {"id": mid, "viewBox": "0 0 10 10", "refX": "8.2", "refY": "5", "markerWidth": "7.0", "markerHeight": "7.0", "orient": "auto"})
        mk.append(el("path", {"d": "M 1.5 1.8 L 8.5 5 L 1.5 8.2 Z", "fill": col}))
        defs.append(mk)

    for cid, cx, cy, cw, ch, crx in extra_clips or []:
        cp = el("clipPath", {"id": cid})
        cp.append(el("rect", {"x": f"{cx:.1f}", "y": f"{cy:.1f}", "width": f"{cw:.1f}", "height": f"{ch:.1f}", "rx": f"{crx:.1f}"}))
        defs.append(cp)

    for idx, (logo_key, src) in enumerate(ctx.resolved_logos().items()):
        path_d, vb = _extract_svg_path_and_viewbox(src)
        sym = el("symbol", {"id": f"logo-{logo_key}", "viewBox": vb})
        fill_grad = "url(#seriesALogoGrad)" if idx % 2 == 0 else "url(#seriesBLogoGrad)"
        sym.append(el("path", {"d": path_d, "fill": fill_grad, "fill-rule": "evenodd"}))
        defs.append(sym)

    def add_sym(sid: str, inner_svg: str) -> None:
        defs.append(ET.fromstring(f'<symbol id="{sid}" viewBox="0 0 24 24" xmlns="{SVG_NS}">{inner_svg}</symbol>'))

    add_sym("icon-chip", '<rect x="5" y="6" width="14" height="14" rx="2.6" fill="currentColor" fill-opacity="0.16"/><rect x="5" y="5" width="14" height="14" rx="2.6" fill="currentColor" fill-opacity="0.12" stroke="currentColor" stroke-width="1.8"/><rect x="8.8" y="8.8" width="6.4" height="6.4" rx="1.2" fill="currentColor" fill-opacity="0.34" stroke="currentColor" stroke-width="1.4"/><path d="M9 2v3M12 2v3M15 2v3M9 19v3M12 19v3M15 19v3M2 9h3M2 12h3M2 15h3M19 9h3M19 12h3M19 15h3" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>')
    add_sym("icon-hbm", '<polygon points="12,3 20.5,7.2 12,11.4 3.5,7.2" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><path d="M3.5 11.2L12 15.4l8.5-4.2v3.2L12 18.6l-8.5-4.2z" fill="currentColor" fill-opacity="0.14"/><path d="M3.5 11.8L12 16l8.5-4.2M3.5 16.2L12 20.4l8.5-4.2" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/>')
    add_sym("icon-layers", '<polygon points="12,3.2 21,7.8 12,12.4 3,7.8" fill="currentColor" fill-opacity="0.26" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><path d="M3 12.2L12 16.8l9-4.6M3 16.4L12 21l9-4.6" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>')
    add_sym("icon-moe", '<path d="M12 6.8L6.2 12.2M12 6.8L17.8 12.2M6.2 12.2L12 17.8M17.8 12.2L12 17.8M6.2 12.2h11.6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-opacity="0.55"/><circle cx="12" cy="5.5" r="2.7" fill="currentColor" fill-opacity="0.24" stroke="currentColor" stroke-width="1.7"/><circle cx="5.5" cy="12.2" r="2.5" fill="currentColor" fill-opacity="0.24" stroke="currentColor" stroke-width="1.7"/><circle cx="18.5" cy="12.2" r="2.5" fill="currentColor" fill-opacity="0.24" stroke="currentColor" stroke-width="1.7"/><circle cx="12" cy="18.5" r="2.7" fill="currentColor" fill-opacity="0.88" stroke="currentColor" stroke-width="1.4"/>')
    add_sym("icon-eye", '<path d="M2.2 12C4.6 7.4 8.2 5.6 12 5.6s7.4 1.8 9.8 6.4c-2.4 4.6-6 6.4-9.8 6.4S4.6 16.6 2.2 12z" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round"/><circle cx="12" cy="12" r="3.4" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.7"/><circle cx="12" cy="12" r="1.4" fill="currentColor"/>')
    add_sym("icon-video", '<rect x="2.8" y="6" width="13.2" height="12" rx="2.5" fill="currentColor" fill-opacity="0.18" stroke="currentColor" stroke-width="1.75"/><path d="M16 9.8l5.2-2.8v10L16 14.2z" fill="currentColor" fill-opacity="0.30" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><polygon points="8,9.6 12.2,12 8,14.4" fill="currentColor"/>')
    add_sym("icon-image", '<rect x="3" y="4.2" width="18" height="15.6" rx="2.6" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.75"/><circle cx="8.4" cy="9.2" r="1.7" fill="currentColor"/><path d="M4.2 18.2l5.2-5.4 3.4 3.2 2.8-2.8 4.2 5z" fill="currentColor" fill-opacity="0.30" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/>')
    add_sym("icon-code", '<rect x="2.5" y="4" width="19" height="16" rx="3" fill="currentColor" fill-opacity="0.12" stroke="currentColor" stroke-width="1.6"/><path d="M9 9.2L6.2 12 9 14.8M15 9.2L17.8 12 15 14.8M13 8.4l-2 7.2" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>')
    add_sym("icon-db", '<ellipse cx="12" cy="6.2" rx="7.6" ry="3" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.7"/><path d="M4.4 6.2v11.6c0 1.66 3.4 3 7.6 3s7.6-1.34 7.6-3V6.2" fill="currentColor" fill-opacity="0.13" stroke="currentColor" stroke-width="1.7"/><path d="M4.4 12c0 1.66 3.4 3 7.6 3s7.6-1.34 7.6-3" fill="none" stroke="currentColor" stroke-width="1.6"/>')
    add_sym("icon-window", '<rect x="3" y="4" width="18" height="16" rx="2.4" fill="currentColor" fill-opacity="0.12" stroke="currentColor" stroke-width="1.75"/><path d="M3 8.6h18" stroke="currentColor" stroke-width="1.6"/><rect x="6.2" y="11.2" width="11.6" height="5.6" rx="1.2" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.4"/><circle cx="6.2" cy="6.3" r="0.9" fill="currentColor"/><circle cx="9.2" cy="6.3" r="0.9" fill="currentColor"/>')
    add_sym("icon-globe", '<circle cx="12" cy="12" r="8.6" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.75"/><ellipse cx="12" cy="12" rx="4.2" ry="8.6" fill="currentColor" fill-opacity="0.12" stroke="currentColor" stroke-width="1.5"/><path d="M3.6 12h16.8M5.2 7.8h13.6M5.2 16.2h13.6" fill="none" stroke="currentColor" stroke-width="1.45"/>')
    add_sym("icon-search", '<circle cx="10.6" cy="10.6" r="6.4" fill="currentColor" fill-opacity="0.18" stroke="currentColor" stroke-width="1.85"/><path d="M15.4 15.4L20.6 20.6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/><circle cx="9.2" cy="9.2" r="1.4" fill="currentColor" fill-opacity="0.55"/>')
    add_sym("icon-wave", '<rect x="2.5" y="4.5" width="19" height="15" rx="3" fill="currentColor" fill-opacity="0.11"/><path d="M2.5 12c2.2-5 4.4-5 6.6 0s4.4 5 6.6 0 3.6-4.2 5.8-0.5" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/><circle cx="9.1" cy="12" r="1.6" fill="currentColor"/><circle cx="15.7" cy="12" r="1.6" fill="currentColor"/>')
    add_sym("icon-bolt", '<polygon points="13.4,2.4 5.2,13.4 11.4,13.4 10.2,21.6 18.8,10.4 12.6,10.4" fill="currentColor" fill-opacity="0.26" stroke="currentColor" stroke-width="1.75" stroke-linejoin="round"/>')
    add_sym("icon-steps", '<path d="M4 19h16v-3.5h-4V11.5h-4V7.5H8V19z" fill="currentColor" fill-opacity="0.22"/><path d="M4 19v-4h4v-4h4V7h4V4h4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>')
    add_sym("icon-loop", '<path d="M17.5 7.5A6.6 6.6 0 0 0 6.2 9.4M6.5 16.5a6.6 6.6 0 0 0 11.3-1.9" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/><polygon points="18.2,4.4 19.6,9.2 14.8,8.4" fill="currentColor"/><polygon points="5.8,19.6 4.4,14.8 9.2,15.6" fill="currentColor"/>')
    add_sym("icon-router", '<rect x="3" y="13" width="18" height="7" rx="2.2" fill="currentColor" fill-opacity="0.22" stroke="currentColor" stroke-width="1.75"/><path d="M7.5 13V9.5M12 13V7M16.5 13V9.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/><path d="M8.8 5.8a4.8 4.8 0 0 1 6.4 0" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><circle cx="7.2" cy="16.5" r="1.1" fill="currentColor"/><circle cx="10.6" cy="16.5" r="1.1" fill="currentColor"/><rect x="14.5" y="15.7" width="3.8" height="1.6" rx="0.8" fill="currentColor"/>')
    add_sym("icon-link", '<path d="M9.6 14.4l4.8-4.8" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><path d="M12.6 7.4l2.1-2.1a3.6 3.6 0 0 1 5.1 5.1l-2.1 2.1" fill="currentColor" fill-opacity="0.18" stroke="currentColor" stroke-width="1.85" stroke-linecap="round"/><path d="M11.4 16.6l-2.1 2.1a3.6 3.6 0 1 1-5.1-5.1l2.1-2.1" fill="currentColor" fill-opacity="0.18" stroke="currentColor" stroke-width="1.85" stroke-linecap="round"/>')
    add_sym("icon-numa", '<rect x="2.8" y="4.5" width="7.4" height="15" rx="2" fill="currentColor" fill-opacity="0.22" stroke="currentColor" stroke-width="1.7"/><rect x="13.8" y="4.5" width="7.4" height="15" rx="2" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.7"/><path d="M10.2 9.5h3.6M10.2 14.5h3.6" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/><circle cx="6.5" cy="9.5" r="1.2" fill="currentColor"/><circle cx="6.5" cy="14.5" r="1.2" fill="currentColor"/><circle cx="17.5" cy="9.5" r="1.2" fill="currentColor"/><circle cx="17.5" cy="14.5" r="1.2" fill="currentColor"/>')
    add_sym("icon-radar", '<polygon points="12,3 20,7.5 20,16.5 12,21 4,16.5 4,7.5" fill="currentColor" fill-opacity="0.12" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><polygon points="12,6.8 16.8,9.8 15.2,15.6 12,17.2 7.5,14.8 8.4,9.2" fill="currentColor" fill-opacity="0.34" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><circle cx="12" cy="12" r="1.5" fill="currentColor"/>')
    add_sym("icon-gauge", '<path d="M4.2 16.8A8.6 8.6 0 1 1 19.8 16.8" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.85" stroke-linecap="round"/><path d="M12 14.6L16.8 9.2" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/><circle cx="12" cy="14.6" r="2.2" fill="currentColor"/>')
    add_sym("icon-clock", '<circle cx="12" cy="12" r="8.6" fill="currentColor" fill-opacity="0.15" stroke="currentColor" stroke-width="1.8"/><path d="M12 7.2V12l3.6 2.2" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="12" cy="12" r="1.3" fill="currentColor"/>')
    add_sym("icon-chart", '<rect x="3" y="3.5" width="18" height="17" rx="2.4" fill="currentColor" fill-opacity="0.10"/><path d="M4.2 19.2h16M4.2 5v14.2" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round"/><path d="M6.8 15.6l4-4.2 3.2 2.4 4.8-6" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/><circle cx="18.8" cy="7.8" r="1.6" fill="currentColor"/>')
    add_sym("icon-shield", '<path d="M12 2.8l7.6 3.2v5.8c0 4.6-3.2 7.8-7.6 9.4-4.4-1.6-7.6-4.8-7.6-9.4V6L12 2.8z" fill="currentColor" fill-opacity="0.18" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><path d="M8.8 12.2l2.2 2.3 4.4-4.6" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>')
    add_sym("icon-ban", '<circle cx="12" cy="12" r="8.6" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.9"/><line x1="6.4" y1="6.4" x2="17.6" y2="17.6" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/>')
    add_sym("icon-star", '<polygon points="12,2.4 14.9,8.4 21.5,9.3 16.7,13.9 17.9,20.5 12,17.3 6.1,20.5 7.3,13.9 2.5,9.3 9.1,8.4" fill="currentColor" stroke="currentColor" stroke-width="1.1" stroke-linejoin="round"/>')
    add_sym("icon-driver", '<rect x="3.2" y="4.2" width="17.6" height="6.2" rx="1.8" fill="currentColor" fill-opacity="0.24" stroke="currentColor" stroke-width="1.65"/><rect x="3.2" y="13.4" width="17.6" height="6.2" rx="1.8" fill="currentColor" fill-opacity="0.14" stroke="currentColor" stroke-width="1.65"/><circle cx="7" cy="7.3" r="1.1" fill="currentColor"/><circle cx="7" cy="16.5" r="1.1" fill="currentColor"/><path d="M11 7.3h6.4M11 16.5h6.4" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"/>')
    add_sym("icon-container", '<polygon points="12,2.8 20.4,7.4 12,12 3.6,7.4" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><polygon points="3.6,7.4 12,12 12,21 3.6,16.4" fill="currentColor" fill-opacity="0.16" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/><polygon points="20.4,7.4 12,12 12,21 20.4,16.4" fill="currentColor" fill-opacity="0.08" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>')
    add_sym("icon-engine", '<circle cx="12" cy="12" r="3.4" fill="currentColor" fill-opacity="0.28" stroke="currentColor" stroke-width="1.75"/><path d="M12 2.8v2.6M12 18.6v2.6M2.8 12h2.6M18.6 12h2.6M5.5 5.5l1.9 1.9M16.6 16.6l1.9 1.9M18.5 5.5l-1.9 1.9M7.4 16.6l-1.9 1.9" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/><circle cx="12" cy="12" r="7" fill="none" stroke="currentColor" stroke-width="1.4" stroke-dasharray="3.2 2.4"/>')
    return defs


def new_cover_svg(
    ctx: DeckContext,
    extra_clips: list[tuple[str, float, float, float, float, float]] | None = None,
) -> ET.Element:
    root = el("svg", {"width": "1920", "height": "1080", "viewBox": "0 0 1920 1080"})
    root.append(el("style", text=SVG_STYLE_CSS))
    root.append(build_shared_defs(ctx, extra_clips))
    rect(root, 0, 0, SW, SH, fill="url(#coverGrad)")
    for gx in range(80, 1920, 80):
        line(root, gx, 0, gx, SH, stroke=WHITE, sw=0.8, opacity=0.04)
    for gy in range(80, 1080, 80):
        line(root, 0, gy, SW, gy, stroke=WHITE, sw=0.8, opacity=0.04)
    circle(root, 1660, 540, 490, fill=WHITE, opacity=0.028)
    circle(root, 1660, 540, 340, fill="none", stroke=IB_SKY, sw=1.2, opacity=0.14, dash="8 8")
    rect(root, 0, 0, SW, 5.0, fill=IB_SKY, opacity=0.88)
    rect(root, 0, SH - 5.0, SW, 5.0, fill=IB_SKY, opacity=0.88)
    return root


def new_slide(
    ctx: DeckContext,
    page_no: int,
    chapter_tag: str,
    title: str,
    hdr_icon: str,
    point_runs: list[tuple[str, str, int]],
    extra_clips: list[tuple[str, float, float, float, float, float]] | None = None,
    en_tag: str | None = None,
) -> ET.Element:
    root = el("svg", {"width": "1920", "height": "1080", "viewBox": "0 0 1920 1080"})
    root.append(el("style", text=SVG_STYLE_CSS))
    root.append(build_shared_defs(ctx, extra_clips))
    rect(root, 0, 0, SW, SH, fill="url(#slideBgGrad)")

    rect(root, 0, 0, SW, HDR_H, fill="url(#ibHdrGrad)")
    rect(root, 0, 0, SW, 2.5, fill=IB_SKY, opacity=0.90)
    line(root, 0, HDR_H, SW, HDR_H, stroke="#001942", sw=1.2, opacity=0.45)

    ch_w = measure(chapter_tag, 14.5, True, fw=600) + 24.0
    rect(root, MX, 21.0, ch_w, 34.0, fill=WHITE, opacity=0.16, rx=8)
    rect(root, MX, 21.0, ch_w, 34.0, fill="none", stroke=WHITE, sw=1.0, opacity=0.42, rx=8)
    txt(root, MX + ch_w / 2, 43.5, chapter_tag, fs=14.5, fill=WHITE, fw=600, anchor="middle")

    ic_x = MX + ch_w + 16.0
    icon(root, hdr_icon, ic_x, 22.0, 32.0, WHITE)
    txt(root, ic_x + 42.0, 48.5, title, fs=28.0, fill=WHITE, fw=700, letter_spacing=0.2)

    pg_lbl = f"{page_no:02d} / {ctx.total_pages:02d}"
    pg_w = 92.0
    pg_x = SW - MX - pg_w
    rect(root, pg_x, 21.0, pg_w, 34.0, fill=WHITE, opacity=0.15, rx=17)
    rect(root, pg_x, 21.0, pg_w, 34.0, fill="none", stroke=WHITE, sw=1.0, opacity=0.38, rx=17)
    txt(root, pg_x + pg_w / 2, 43.5, pg_lbl, fs=14.5, fill=WHITE, fw=700, anchor="middle", code=True)
    if en_tag:
        t_end = ic_x + 42.0 + measure(title, 28.0, True, fw=700)
        en_w = measure(en_tag, 14.5, False, fw=500)
        if pg_x - 18.0 - en_w > t_end + 24.0:
            txt(root, pg_x - 18.0, 43.5, en_tag, fs=14.5, fill="#D4E6FA", fw=500, anchor="end")

    card_25d(root, MX, LEAD_Y, CW, LEAD_H, fill=WHITE, stroke=INFRA_BD, sw=1.1, rx=10, plinth=INFRA_PLINTH, depth=1.8)
    rect(root, MX + 12.0, LEAD_Y + 10.0, 5.0, LEAD_H - 20.0, fill=IB_BLUE, rx=2.5)
    rich_txt(root, MX + 30.0, LEAD_Y + 34.0, point_runs, fs=18.5)

    line(root, MX, 1040.0, SW - MX, 1040.0, stroke=CARD_LINE, sw=1.0)
    if ctx.footer_left:
        txt(root, MX, 1063.0, ctx.footer_left, fs=14.5, fill=CAPTION, fw=500)
    if ctx.footer_right:
        txt(root, SW - MX, 1063.0, ctx.footer_right, fs=14.5, fill=CAPTION, fw=500, anchor="end")
    rect(root, 0, SH - 4.0, SW, 4.0, fill=IB_BLUE)
    return root


def serialize_svg(root: ET.Element, standalone: bool = True) -> str:
    ET.indent(root, space="  ")
    for tnode in root.iter(f"{{{SVG_NS}}}text"):
        if len(tnode) > 0:
            tnode.text = None
            for sp in tnode:
                sp.tail = None
    body = ET.tostring(root, encoding="unicode")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n' + body + "\n") if standalone else body


__all__ = [
    "AXIS_LINE", "BODY", "BODY_B", "BODY_H", "BODY_Y", "CAPTION", "CARD_LINE",
    "CHROME", "CW", "DeckContext", "GRID", "GRID_LINE", "GUTTER", "HDR_H",
    "INFRA_BD", "INFRA_CARD", "INFRA_INK", "INFRA_PLINTH", "INFRA_PRI", "INFRA_TINT",
    "INK", "INK_2", "LEAD_H", "LEAD_Y", "MUTED", "MX", "P0", "PRIMITIVES",
    "SH", "SHADOW_BLUE", "SHADOW_SLATE", "SVG_NS", "SVG_STYLE_CSS", "SW", "WHITE",
    "IB_BLUE", "IB_BLUE_DARK", "IB_BLUE_DEEP", "IB_BLUE_MID", "IB_BLUE_SOFT",
    "IB_RED", "IB_RED_BG", "IB_RED_BORDER", "IB_RED_INK", "IB_RED_PLINTH", "IB_RED_TINT", "IB_SKY",
    "bar_25d_h", "bar_25d_v", "brand_badge_25d", "build_shared_defs", "card_25d",
    "circle", "diamond", "el", "grid_cols", "icon", "icon_tile_25d", "joined_card_25d",
    "legend_swatches", "line", "measure", "new_cover_svg", "new_slide", "pill",
    "rect", "rich_txt", "serialize_svg", "txt", "vs_medallion", "wrap_lines",
]
