#!/usr/bin/env python3
"""InferBench domain-specialized pure-vector chart & ledger components (16:9 SVG).

Reusable high-level visual builders for AI inference benchmarking presentations:
- draw_kpi_strip: N-column aligned 2.5D hardware/metric KPI tiles
- draw_hbm_ledger_bar: Linear-proportional single-card HBM/NPU memory stacked bar with capacity sum check
- draw_dual_line_chart: Dual-series scientific curve (Circle vs Diamond markers) with optional inflection callout
- draw_butterfly_duel: Center-spine horizontal 2.5D split butterfly benchmark comparison
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Callable

from deck_svg_core import (
    AXIS_LINE,
    BODY,
    CAPTION,
    CARD_LINE,
    GRID_LINE,
    INFRA_BD,
    INFRA_CARD,
    INFRA_PLINTH,
    INK,
    MUTED,
    WHITE,
    bar_25d_h,
    card_25d,
    circle,
    diamond,
    el,
    line,
    measure,
    pill,
    rect,
    txt,
)
from deck_tokens import SeriesPalette


def draw_kpi_strip(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    items: list[tuple[str, str, str, str]],
    gap: float = 16.0,
) -> None:
    """Draw N evenly spaced 2.5D KPI tiles.

    Each item is (label, value, subnote, accent_hex).
    """
    n = len(items)
    if n == 0:
        return
    tile_w = (w - gap * (n - 1)) / n
    val_fs = 34.0 if h >= 104.0 else 26.0
    min_gap = val_fs * 0.90 + 1.0
    for idx, (label, value, subnote, col) in enumerate(items):
        tx = x + idx * (tile_w + gap)
        if subnote:
            label_y = y + max(24.0, min(30.0, h * 0.24))
            sub_y = y + h - max(12.0, min(15.0, h * 0.12))
            val_y = min((label_y + sub_y) / 2.0 + 4.0, sub_y - min_gap)
            if val_y - label_y < min_gap:
                val_y = label_y + min_gap
        else:
            label_y = y + h * 0.32
            sub_y = y + h
            val_y = y + h * 0.76
        card_25d(parent, tx, y, tile_w, h, fill=INFRA_CARD, stroke=INFRA_BD, sw=1.1, rx=10, plinth=INFRA_PLINTH, depth=1.8)
        rect(parent, tx + 14.0, y + 12.0, 5.0, h - 24.0, fill=col, rx=2.5)
        txt(parent, tx + 28.0, label_y, label, fs=14.5, fill=MUTED, fw=600)
        txt(parent, tx + 28.0, val_y, value, fs=val_fs, fill=col, fw=700, kpi=True)
        if subnote:
            txt(parent, tx + 28.0, sub_y, subnote, fs=14.5, fill=BODY, fw=500)


def draw_hbm_ledger_bar(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    capacity_gib: float,
    title: str,
    segments: list[tuple[float, str, str, str, str, str]],
    title_color: str = INK,
    right_pill: tuple[str, str, str, str] | None = None,
    bar_h: float = 60.0,
    strict_sum: bool = True,
) -> float:
    """Draw a linear-proportional single-card HBM/NPU memory bar in 1024 binary GiB.

    Each segment: (gib, fill_hex, plinth_hex, text_fg, line1, line2).
    Returns bottom y coordinate of the bar block.
    """
    total_gib = sum(seg[0] for seg in segments)
    if strict_sum and abs(total_gib - capacity_gib) > 0.15:
        raise ValueError(f"HBM ledger segments sum ({total_gib:.2f} GiB) != capacity ({capacity_gib:.2f} GiB)")

    txt(parent, x, y + 22.0, title, fs=18.0, fill=title_color, fw=700)
    if right_pill:
        r_label, r_bg, r_fg, r_stroke = right_pill
        pill(parent, x + w, y - 2.0, r_label, bg=r_bg, fg=r_fg, stroke=r_stroke, fs=14.5, h=30.0, align_right=True)

    bar_y = y + 34.0
    px_per_g = w / capacity_gib
    cx = x
    for gib, col, pl_c, fg, t1, t2 in segments:
        sw = gib * px_per_g
        if sw < 6.0:
            cx += sw
            continue
        rect(parent, cx + 1.5, bar_y + 2.4, sw - 3.0, bar_h, fill=pl_c, rx=6.0)
        rect(parent, cx + 1.5, bar_y, sw - 3.0, bar_h, fill=col, rx=6.0)
        rect(parent, cx + 5.0, bar_y + 2.0, max(3.0, sw - 10.0), 5.5, fill=WHITE, rx=2.8, opacity=0.18)
        fs1 = 16.0 if sw >= 180.0 else 14.5
        if sw >= 72.0:
            txt(parent, cx + sw / 2.0, bar_y + bar_h * 0.44, t1, fs=fs1, fill=fg, fw=700, anchor="middle", mono=True)
            if t2:
                txt(parent, cx + sw / 2.0, bar_y + bar_h * 0.80, t2, fs=14.5, fill=fg, fw=500, anchor="middle", mono=True)
        cx += sw
    return bar_y + bar_h


def draw_dual_line_chart(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    x_labels: list[str],
    series_a_vals: list[float],
    series_b_vals: list[float],
    y_max: float,
    y_step: float,
    sa: SeriesPalette,
    sb: SeriesPalette,
    y_fmt: Callable[[float], str] | None = None,
    val_fmt: Callable[[float], str] | None = None,
    area_fill: bool = False,
    inflection_idx: int | None = None,
    inflection_label: str | None = None,
    inflection_col: str = "#B87614",
) -> None:
    """Draw a dual-series scientific polyline chart with Circle (A) vs Diamond (B) markers."""
    n = len(x_labels)
    if n < 2 or len(series_a_vals) != n or len(series_b_vals) != n:
        raise ValueError("x_labels, series_a_vals, and series_b_vals must have equal length >= 2")

    fmt_y = y_fmt or (lambda v: f"{v:,.0f}")
    fmt_v = val_fmt or fmt_y

    rect(parent, x - 6.0, y - 12.0, w + 12.0, h + 14.0, fill="#FAFCFF", stroke=CARD_LINE, sw=0.9, rx=8.0)

    steps = max(1, round(y_max / y_step))
    for si in range(steps + 1):
        gv = si * y_step
        gy = y + h - (gv / y_max) * h
        line(parent, x, gy, x + w, gy, stroke=AXIS_LINE if si == 0 else GRID_LINE, sw=1.3 if si == 0 else 1.0, dash="5 4" if si > 0 else None)
        txt(parent, x - 14.0, gy + 5.0, fmt_y(gv), fs=14.5, fill=CAPTION, fw=600, anchor="end", mono=True)

    pad_x = min(72.0, w * 0.08)
    xs = [x + pad_x + i * ((w - 2.0 * pad_x) / (n - 1)) for i in range(n)]
    for i, xl in enumerate(x_labels):
        line(parent, xs[i], y, xs[i], y + h, stroke="#EEF3F9", sw=0.9)
        txt(parent, xs[i], y + h + 30.0, xl, fs=16.0, fill=BODY, fw=700, anchor="middle", mono=True)

    if inflection_idx is not None and 0 <= inflection_idx < n:
        ix = xs[inflection_idx]
        line(parent, ix, y - 4.0, ix, y + h, stroke=inflection_col, sw=1.8, dash="6 4")
        if inflection_label:
            pill(parent, ix, y + 6.0, inflection_label, bg="#FDF9F0", fg="#744604", stroke=inflection_col, fs=14.5, h=28.0, center_x=ix)

    a_pts = [(xs[i], y + h - (series_a_vals[i] / y_max) * h) for i in range(n)]
    b_pts = [(xs[i], y + h - (series_b_vals[i] / y_max) * h) for i in range(n)]

    if area_fill:
        a_poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in a_pts)
        b_poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in b_pts)
        parent.append(el("polygon", {"points": f"{xs[0]:.1f},{y + h:.1f} {a_poly} {xs[-1]:.1f},{y + h:.1f}", "fill": "url(#seriesAAreaGrad)"}))
        parent.append(el("polygon", {"points": f"{xs[0]:.1f},{y + h:.1f} {b_poly} {xs[-1]:.1f},{y + h:.1f}", "fill": "url(#seriesBAreaGrad)"}))

    parent.append(el("polyline", {"points": " ".join(f"{px:.1f},{py:.1f}" for px, py in a_pts), "fill": "none", "stroke": sa.primary, "stroke-width": "3.4", "stroke-linejoin": "round"}))
    parent.append(el("polyline", {"points": " ".join(f"{px:.1f},{py:.1f}" for px, py in b_pts), "fill": "none", "stroke": sb.primary, "stroke-width": "3.4", "stroke-linejoin": "round"}))

    def _place_val_label(px: float, py: float, dy: float, lbl: str, col: str, idx: int) -> None:
        if py + dy > y + h - 8.0:
            if (idx == 0 and pad_x >= 44.0) or idx == n - 1:
                lx, ly, anchor = px - 12.0, py + 4.0, "end"
            else:
                lx, ly, anchor = px + 18.0, py + 4.0, "start"
        else:
            lx, ly, anchor = px, py + dy, "middle"
        if inflection_idx is not None and idx == inflection_idx and anchor == "middle":
            bw = measure(lbl, 14.5, True, style="sans", fw=700) + 10.0
            rect(parent, lx - bw / 2.0, ly - 13.5, bw, 17.5, fill="#FAFCFF", rx=3.0)
        txt(parent, lx, ly, lbl, fs=14.5, fill=col, fw=700, anchor=anchor, mono=True)

    for i in range(n):
        ax, ay = a_pts[i]
        bx, by = b_pts[i]
        circle(parent, ax, ay, 6.0, fill=sa.primary, stroke=WHITE, sw=2.0)
        diamond(parent, bx, by, 6.4, fill=sb.primary, stroke=WHITE, sw=2.0)

        a_higher = series_a_vals[i] >= series_b_vals[i]
        dy_a = -15.0 if a_higher else 25.0
        dy_b = 25.0 if a_higher else -15.0
        if abs(ay - by) < 28.0:
            dy_a = -16.0 if a_higher else 26.0
            dy_b = 26.0 if a_higher else -16.0

        _place_val_label(ax, ay, dy_a, fmt_v(series_a_vals[i]), sa.ink_strong, i)
        _place_val_label(bx, by, dy_b, fmt_v(series_b_vals[i]), sb.ink_strong, i)


def draw_butterfly_duel(
    parent: ET.Element,
    x: float,
    y: float,
    w: float,
    h: float,
    rows: list[tuple[str, float, str, float, str, str]],
    sa: SeriesPalette,
    sb: SeriesPalette,
    center_w: float = 210.0,
) -> None:
    """Draw a center-spine horizontal 2.5D split butterfly benchmark duel.

    Each row: (metric_label, norm_a_0_1, label_a, norm_b_0_1, label_b, winner: 'a'|'b'|'tie').
    """
    n = len(rows)
    if n == 0:
        return
    cx = x + w / 2.0
    half_c = center_w / 2.0
    val_pad = 104.0
    max_bar_w = max(60.0, (w - center_w) / 2.0 - val_pad - 18.0)
    row_h = h / n

    for idx, (metric, na, la, nb, lb, winner) in enumerate(rows):
        ry = y + idx * row_h
        cy = ry + row_h / 2.0
        if idx % 2 == 0:
            rect(parent, x, ry + 2.0, w, row_h - 4.0, fill="#F7FAFD", rx=8.0)

        rect(parent, cx - half_c, cy - 16.0, center_w, 32.0, fill=WHITE, stroke=CARD_LINE, sw=1.0, rx=8.0)
        txt(parent, cx, cy + 5.5, metric, fs=14.5, fill=INK, fw=700, anchor="middle")

        bar_h = min(24.0, row_h * 0.42)
        wa = max(8.0, min(1.0, na) * max_bar_w)
        wb = max(8.0, min(1.0, nb) * max_bar_w)

        # Left track + bar (Series A)
        left_edge = cx - half_c - 10.0
        rect(parent, left_edge - max_bar_w, cy - bar_h / 2.0, max_bar_w, bar_h, fill=sa.surface_track, rx=5.0)
        bar_25d_h(parent, left_edge - wa, cy - bar_h / 2.0, wa, bar_h, fill="url(#bfSeriesAGrad)" if winner == "a" else sa.secondary, rx=5.0)
        txt(
            parent,
            left_edge - max_bar_w - 10.0,
            cy + 6.0,
            la,
            fs=18.0 if winner == "a" else 16.0,
            fill=sa.ink_strong if winner == "a" else MUTED,
            fw=700 if winner == "a" else 500,
            anchor="end",
            mono=True,
        )

        # Right track + bar (Series B)
        right_edge = cx + half_c + 10.0
        rect(parent, right_edge, cy - bar_h / 2.0, max_bar_w, bar_h, fill=sb.surface_track, rx=5.0)
        bar_25d_h(parent, right_edge, cy - bar_h / 2.0, wb, bar_h, fill="url(#bfSeriesBGrad)" if winner == "b" else sb.secondary, rx=5.0)
        txt(
            parent,
            right_edge + max_bar_w + 10.0,
            cy + 6.0,
            lb,
            fs=18.0 if winner == "b" else 16.0,
            fill=sb.ink_strong if winner == "b" else MUTED,
            fw=700 if winner == "b" else 500,
            anchor="start",
            mono=True,
        )


__all__ = [
    "draw_butterfly_duel",
    "draw_dual_line_chart",
    "draw_hbm_ledger_bar",
    "draw_kpi_strip",
]
