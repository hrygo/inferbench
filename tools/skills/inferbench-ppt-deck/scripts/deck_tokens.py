#!/usr/bin/env python3
"""3-Tier Design Token Language System for InferBench 16:9 (1920x1080) Pure-Vector Decks.

Supports:
- Dual-series presets: `ib_teal` (default cool engineering) & `ib_amber` (warm-cool contrast)
- Single-scheme Baseline -> Target semantic mapping
- Custom user palette construction (`make_custom_preset`) with full WCAG 2.1 contrast auditing
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

# ── Tier 1: Primitive Color Scales ────────────────────────────────────────────
PRIMITIVES: dict[str, dict[str, str]] = {
    "ib_blue": {
        "950": "#001942",
        "900": "#002663",
        "800": "#003584",
        "700": "#104493",
        "600": "#195E99",
        "500": "#346CA2",
        "400": "#5E93C4",
        "300": "#8FD0EE",
        "200": "#BCD0E4",
        "100": "#DEEBF7",
        "50": "#EEF5FB",
        "25": "#F6FAFD",
    },
    "ib_amber": {
        "900": "#6B2B04",
        "800": "#8A3804",
        "700": "#B24B0A",
        "600": "#C55A11",
        "500": "#DD7A2F",
        "300": "#E0A373",
        "200": "#F0CEB4",
        "100": "#FCEBE0",
        "50": "#FDF6F0",
        "25": "#FFFAF6",
    },
    "ib_teal": {
        "900": "#043840",
        "800": "#06525E",
        "700": "#0B6B78",
        "600": "#0F7E8C",
        "500": "#359AA8",
        "300": "#7BC0CA",
        "200": "#B8DFE5",
        "100": "#DCF0F3",
        "50": "#EEF8FA",
        "25": "#F7FCFD",
    },
    "ib_gold": {
        "800": "#744604",
        "700": "#945B07",
        "600": "#B87614",
        "400": "#E8B86D",
        "200": "#E3C27D",
        "100": "#FBF0DC",
        "50": "#FDF9F0",
    },
    "ib_red": {
        "800": "#990000",
        "700": "#C00000",
        "500": "#DC2626",
        "200": "#E8B4B4",
        "100": "#FCE6E6",
        "50": "#FDF4F4",
    },
    "ib_slate": {
        "950": "#0B1320",
        "800": "#1D2939",
        "600": "#475467",
        "500": "#5E6B7E",
        "300": "#CBD5E1",
        "200": "#DCE5F0",
        "100": "#EAF0F7",
        "50": "#F4F7FB",
        "0": "#FFFFFF",
    },
}


# ── Tier 2: Semantic Role Tokens ──────────────────────────────────────────────
@dataclass(frozen=True)
class SeriesPalette:
    """Standard 10-slot semantic color contract for each compared model, topology arm, or phase."""

    name: str
    ink_strong: str
    primary: str
    badge_bg: str
    secondary: str
    border_strong: str
    border_subtle: str
    surface_outer: str
    surface_card: str
    surface_tint: str
    surface_track: str
    plinth: str


@dataclass(frozen=True)
class AccentTokens:
    ink: str
    accent: str
    bg: str
    tint: str
    border: str


@dataclass(frozen=True)
class ThemePreset:
    id: str
    label: str
    summary: str
    series_a: SeriesPalette
    series_b: SeriesPalette
    inflection: AccentTokens


CHROME: dict[str, Any] = {
    "canvas_bg": PRIMITIVES["ib_slate"]["50"],
    "canvas_bg_end": "#EDF3FA",
    "card_bg": PRIMITIVES["ib_slate"]["0"],
    "header_grad": (PRIMITIVES["ib_blue"]["900"], PRIMITIVES["ib_blue"]["800"], "#0F4C9C"),
    "header_specular": PRIMITIVES["ib_blue"]["300"],
    "lead_bar": PRIMITIVES["ib_blue"]["800"],
    "border_hairline": PRIMITIVES["ib_slate"]["200"],
    "border_brand": PRIMITIVES["ib_blue"]["200"],
    "grid_line": PRIMITIVES["ib_slate"]["100"],
    "axis_line": PRIMITIVES["ib_slate"]["300"],
    "ink_primary": PRIMITIVES["ib_slate"]["950"],
    "ink_body": PRIMITIVES["ib_slate"]["800"],
    "ink_muted": PRIMITIVES["ib_slate"]["600"],
    "ink_caption": PRIMITIVES["ib_slate"]["500"],
    "infra_ink": PRIMITIVES["ib_blue"]["800"],
    "infra_primary": PRIMITIVES["ib_blue"]["700"],
    "infra_tint": "#E8F0FA",
    "infra_surface": "#F3F7FC",
    "infra_border": PRIMITIVES["ib_blue"]["200"],
    "infra_plinth": "#C6D8EC",
}

STATUS: dict[str, AccentTokens] = {
    "p0_danger": AccentTokens(
        ink=PRIMITIVES["ib_red"]["800"],
        accent=PRIMITIVES["ib_red"]["700"],
        bg=PRIMITIVES["ib_red"]["50"],
        tint=PRIMITIVES["ib_red"]["100"],
        border=PRIMITIVES["ib_red"]["200"],
    ),
}

_SERIES_A_BASE = SeriesPalette(
    name="Series A",
    ink_strong=PRIMITIVES["ib_blue"]["800"],
    primary=PRIMITIVES["ib_blue"]["600"],
    badge_bg=PRIMITIVES["ib_blue"]["800"],
    secondary=PRIMITIVES["ib_blue"]["400"],
    border_strong="#7FAAD4",
    border_subtle=PRIMITIVES["ib_blue"]["200"],
    surface_outer="#E9F2FA",
    surface_card="#F3F8FD",
    surface_tint=PRIMITIVES["ib_blue"]["100"],
    surface_track="#D5E5F4",
    plinth="#C2D7EC",
)

PRESETS: dict[str, ThemePreset] = {
    "ib_amber": ThemePreset(
        id="ib_amber",
        label="方案 A（冷暖强对比）：工程钴蓝 × 配套琥珀赭",
        summary="冷暖双色带（#003584 × #C55A11），色相差 ΔH≈185°，投影、灰度打印与色觉障碍下区分度最高",
        series_a=_SERIES_A_BASE,
        series_b=SeriesPalette(
            name="Series B",
            ink_strong=PRIMITIVES["ib_amber"]["800"],
            primary=PRIMITIVES["ib_amber"]["600"],
            badge_bg=PRIMITIVES["ib_amber"]["700"],
            secondary=PRIMITIVES["ib_amber"]["500"],
            border_strong=PRIMITIVES["ib_amber"]["300"],
            border_subtle=PRIMITIVES["ib_amber"]["200"],
            surface_outer="#FCEFE6",
            surface_card="#FDF7F2",
            surface_tint=PRIMITIVES["ib_amber"]["100"],
            surface_track="#F6DEC9",
            plinth="#EBC7A8",
        ),
        inflection=AccentTokens(
            ink=PRIMITIVES["ib_teal"]["800"],
            accent=PRIMITIVES["ib_teal"]["600"],
            bg=PRIMITIVES["ib_teal"]["50"],
            tint=PRIMITIVES["ib_teal"]["100"],
            border=PRIMITIVES["ib_teal"]["300"],
        ),
    ),
    "ib_teal": ThemePreset(
        id="ib_teal",
        label="方案 B（全冷调工程系）：工程钴蓝 × 配套霁青色",
        summary="由天青高光 #8FD0EE 延展的全冷调工程色系（#003584 × #0B6B78），琥珀金专用于拐点与静态表",
        series_a=_SERIES_A_BASE,
        series_b=SeriesPalette(
            name="Series B",
            ink_strong=PRIMITIVES["ib_teal"]["800"],
            primary=PRIMITIVES["ib_teal"]["600"],
            badge_bg=PRIMITIVES["ib_teal"]["700"],
            secondary=PRIMITIVES["ib_teal"]["500"],
            border_strong=PRIMITIVES["ib_teal"]["300"],
            border_subtle=PRIMITIVES["ib_teal"]["200"],
            surface_outer="#E6F4F7",
            surface_card="#F1FAFB",
            surface_tint=PRIMITIVES["ib_teal"]["100"],
            surface_track="#CDE9EE",
            plinth="#B2DCE3",
        ),
        inflection=AccentTokens(
            ink=PRIMITIVES["ib_gold"]["800"],
            accent=PRIMITIVES["ib_gold"]["600"],
            bg=PRIMITIVES["ib_gold"]["50"],
            tint=PRIMITIVES["ib_gold"]["100"],
            border=PRIMITIVES["ib_gold"]["200"],
        ),
    ),
}


def get_preset(
    preset_id: str = "ib_teal",
    series_a_name: str = "Series A",
    series_b_name: str = "Series B",
) -> ThemePreset:
    if preset_id not in PRESETS:
        raise ValueError(f"Unknown preset_id={preset_id!r}. Available: {sorted(PRESETS)}")
    base = PRESETS[preset_id]
    return replace(
        base,
        series_a=replace(base.series_a, name=series_a_name),
        series_b=replace(base.series_b, name=series_b_name),
    )


def make_custom_preset(
    preset_id: str,
    label: str,
    series_a: SeriesPalette,
    series_b: SeriesPalette,
    inflection: AccentTokens,
    summary: str = "Custom WCAG-audited palette",
) -> ThemePreset:
    """Create and immediately WCAG-verify a custom dual-series preset."""
    preset = ThemePreset(
        id=preset_id,
        label=label,
        summary=summary,
        series_a=series_a,
        series_b=series_b,
        inflection=inflection,
    )
    verify_tokens(extra_presets=[preset])
    return preset


# ── Tier 3: Typography, 12-Column Grid & Geometry Tokens ─────────────────────
FONT_FAMILIES: dict[str, str] = {
    "sans": "'Avenir Next', 'PingFang SC', 'Hiragino Sans GB', 'Noto Sans CJK SC', 'Microsoft YaHei', sans-serif",
    "kpi": "'DIN Alternate', 'Avenir Next', 'PingFang SC', 'Hiragino Sans GB', sans-serif",
    "num": "'Avenir Next', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif",
    "code": "'JetBrains Mono', 'Menlo', 'SF Mono', 'PingFang SC', monospace",
}

TYPE_SCALE: dict[str, dict[str, Any]] = {
    "cover_hero": {"size": 56.0, "weight": 700, "line_height": 1.18, "role": "封面主标题", "family": "sans"},
    "kpi_hero": {"size": 40.0, "weight": 700, "line_height": 1.05, "role": "核心大数字 KPI", "family": "kpi"},
    "kpi_lg": {"size": 34.0, "weight": 700, "line_height": 1.08, "role": "硬件与拓扑大 KPI", "family": "kpi"},
    "slide_h1": {"size": 28.0, "weight": 700, "line_height": 1.00, "role": "页眉单行主标题 / 洞察大结论", "family": "sans"},
    "kpi_md": {"size": 26.0, "weight": 700, "line_height": 1.10, "role": "次级指标瓦片 / 封面对象名", "family": "kpi"},
    "section_h2": {"size": 21.0, "weight": 700, "line_height": 1.25, "role": "一级面板/图表标题 / 蝴蝶胜出值", "family": "sans"},
    "lead": {"size": 18.5, "weight": 500, "line_height": 1.38, "role": "页首核心结论带 / 接缝顶栏标题", "family": "sans"},
    "card_h3": {"size": 18.0, "weight": 700, "line_height": 1.30, "role": "子卡标题 / 表头 / 封面要点", "family": "sans"},
    "body_lg": {"size": 16.5, "weight": 500, "line_height": 1.50, "role": "宽裕规格单行 / 重点参数行", "family": "sans"},
    "body": {"size": 16.0, "weight": 400, "line_height": 1.58, "role": "标准正文 / 条目 / CLI 主行（行距 26px）", "family": "sans"},
    "caption": {"size": 14.5, "weight": 500, "line_height": 1.38, "role": "坐标轴刻度 / 胶囊 / 代码标签 / 页脚（硬底线 14.5px）", "family": "num"},
}

ALLOWED_FONT_SIZES: frozenset[float] = frozenset(float(v["size"]) for v in TYPE_SCALE.values())

GRID: dict[str, float] = {
    "SW": 1920.0,
    "SH": 1080.0,
    "MX": 44.0,
    "CW": 1832.0,
    "COLS": 12,
    "GUTTER": 20.0,
    "HDR_H": 76.0,
    "LEAD_Y": 86.0,
    "LEAD_H": 54.0,
    "STAGE_Y": 152.0,
    "STAGE_B": 1032.0,
    "STAGE_H": 880.0,
    "FOOTER_Y": 1040.0,
    "MODULE_GAP": 20.0,
}

GEOMETRY: dict[str, float] = {
    "R_XL": 16.0,
    "R_LG": 12.0,
    "R_MD": 8.0,
    "R_SM": 6.0,
    "R_PILL": 999.0,
    "SW_HAIR": 1.0,
    "SW_DEF": 1.25,
    "SW_EMP": 1.75,
    "ELEV_0_PLINTH": 0.0,
    "ELEV_1_PLINTH": 1.8,
    "ELEV_2_PLINTH": 3.0,
    "SHADOW_OPACITY_MAX": 0.03,
    "JOINED_HDR_H": 44.0,
}


def grid_cols(
    spans: list[int],
    x0: float | None = None,
    total_w: float | None = None,
    gutter: float | None = None,
) -> list[tuple[float, float]]:
    """Compute exact (x, width) slots for a 12-column grid partition summing to 12."""
    if sum(spans) != 12 or any(s <= 0 for s in spans):
        raise ValueError(f"Spans must be positive integers summing to 12: {spans}")
    start_x = GRID["MX"] if x0 is None else x0
    width = GRID["CW"] if total_w is None else total_w
    gap = GRID["GUTTER"] if gutter is None else gutter
    col_unit = (width - gap * 11.0) / 12.0
    out: list[tuple[float, float]] = []
    cx = start_x
    for sp in spans:
        w = sp * col_unit + (sp - 1) * gap
        out.append((round(cx, 2), round(w, 2)))
        cx += w + gap
    return out


# ── WCAG 2.1 Contrast Math & Automated Audit ─────────────────────────────────
def _hex_to_rgb(h: str) -> tuple[float, float, float]:
    h = h.lstrip("#")
    return tuple(int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))  # type: ignore[return-value]


def relative_luminance(h: str) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = _hex_to_rgb(h)
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = relative_luminance(fg), relative_luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def wcag_grade(ratio: float, graphical: bool = False) -> str:
    if graphical:
        return "PASS (UI 3:1+)" if ratio >= 3.0 else "FAIL"
    if ratio >= 7.0:
        return "AAA"
    if ratio >= 4.5:
        return "AA+"
    if ratio >= 3.0:
        return "AA-Lg"
    return "FAIL"


def verify_tokens(extra_presets: list[ThemePreset] | None = None) -> list[dict[str, Any]]:
    """Audit foreground/background pairs across built-in (and optional custom) presets."""
    checks: list[tuple[str, str, str, float, bool]] = [
        ("chrome.ink_primary / card_bg", CHROME["ink_primary"], CHROME["card_bg"], 7.0, False),
        ("chrome.ink_body / card_bg", CHROME["ink_body"], CHROME["card_bg"], 7.0, False),
        ("chrome.ink_muted / card_bg", CHROME["ink_muted"], CHROME["card_bg"], 7.0, False),
        ("chrome.ink_caption / card_bg", CHROME["ink_caption"], CHROME["card_bg"], 4.5, False),
        ("chrome.ink_body / canvas_bg", CHROME["ink_body"], CHROME["canvas_bg"], 7.0, False),
        ("white / header_mid (#003584)", "#FFFFFF", CHROME["header_grad"][1], 7.0, False),
        ("chrome.infra_ink / infra_tint", CHROME["infra_ink"], CHROME["infra_tint"], 7.0, False),
        ("status.p0.ink / p0.bg", STATUS["p0_danger"].ink, STATUS["p0_danger"].bg, 7.0, False),
        ("white / status.p0.accent", "#FFFFFF", STATUS["p0_danger"].accent, 4.5, False),
    ]
    all_presets: list[ThemePreset] = list(PRESETS.values()) + list(extra_presets or [])
    for preset in all_presets:
        pid = preset.id
        for tag, sp in ((f"{pid}.series_a", preset.series_a), (f"{pid}.series_b", preset.series_b)):
            checks.extend([
                (f"{tag}.ink_strong / white", sp.ink_strong, "#FFFFFF", 7.0, False),
                (f"{tag}.ink_strong / surface_card", sp.ink_strong, sp.surface_card, 7.0, False),
                (f"{tag}.ink_strong / surface_tint", sp.ink_strong, sp.surface_tint, 5.5, False),
                (f"white / {tag}.badge_bg", "#FFFFFF", sp.badge_bg, 4.5, False),
                (f"{tag}.primary / white (chart)", sp.primary, "#FFFFFF", 3.0, True),
            ])
        inf = preset.inflection
        checks.extend([
            (f"{pid}.inflection.ink / bg", inf.ink, inf.bg, 7.0, False),
            (f"{pid}.inflection.ink / tint", inf.ink, inf.tint, 5.5, False),
            (f"{pid}.inflection.accent / white (chart)", inf.accent, "#FFFFFF", 3.0, True),
        ])

    results: list[dict[str, Any]] = []
    failures: list[str] = []
    for name, fg, bg, req, is_gfx in checks:
        ratio = contrast_ratio(fg, bg)
        ok = ratio >= req
        results.append({
            "name": name,
            "fg": fg,
            "bg": bg,
            "ratio": round(ratio, 2),
            "required": req,
            "grade": wcag_grade(ratio, graphical=is_gfx),
            "pass": ok,
        })
        if not ok:
            failures.append(f"{name}: {ratio:.2f}:1 < {req:.1f}:1 ({fg} on {bg})")
    if failures:
        raise AssertionError("WCAG token contrast audit FAILED:\n  - " + "\n  - ".join(failures))
    return results


if __name__ == "__main__":
    res = verify_tokens()
    print(f"[PASS] All {len(res)}/{len(res)} WCAG 2.1 token contrast checks passed!")
    for row in res:
        print(
            f"  [{row['grade']:13s}] {row['ratio']:5.2f}:1 (req >= {row['required']:.1f})"
            f" | {row['name']} ({row['fg']} on {row['bg']})"
        )
    print(f"\n12-Column Grid Presets (CW={int(GRID['CW'])}, MX={int(GRID['MX'])}, GUTTER={int(GRID['GUTTER'])}):")
    for spans in ([6, 6], [4, 4, 4], [3, 3, 3, 3], [8, 4], [5, 7]):
        print(f"  {spans} -> {grid_cols(spans)}")
