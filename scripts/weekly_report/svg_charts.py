"""Pure-stdlib inline SVG chart library for offline InferBench weekly HTML reports.

Every chart uses nice 1-2-5 rounded ticks, deterministic label collision avoidance,
clean integer viewBox dimensions, strict XML escaping, role="img"/<title>/<desc>,
and data-tip attributes for viewport-clamped hover/focus tooltips.
"""

from __future__ import annotations

import html
import math
from collections.abc import Mapping, Sequence
from typing import Any

from .redaction import opt_float, opt_int

# Colorblind-safe Swiss technical palette
_INK = "#0F172A"
_SLATE = "#334155"
_MUTED = "#64748B"
_GRID = "#E2E8F0"
_SURFACE = "#FFFFFF"
_BAND = "#EEF1F6"
_COL_TINT = "#F1F5F9"
_COBALT = "#1D4ED8"
_COBALT_SOFT = "#DBEAFE"
_SKY = "#0284C7"
_TEAL = "#0F766E"
_TEAL_SOFT = "#CCFBF1"
_AMBER = "#B45309"
_AMBER_SOFT = "#FEF3C7"
_CRIMSON = "#BE123C"
_CRIMSON_SOFT = "#FFE4E6"
_DANGER_WASH = "#FFF1F2"
_VIOLET = "#6D28D9"

_FONT = "system-ui, -apple-system, 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif"

_PR_CAT_COLORS: tuple[tuple[str, str, str], ...] = (
    ("eval_fidelity", "评测保真", _COBALT),
    ("credibility_bugfix", "口径归因", _CRIMSON),
    ("orchestration_ops", "编排运维", _TEAL),
    ("docs_assets", "文档资产", _AMBER),
    ("other", "其他变更", "#94A3B8"),
)

_METRIC_LABELS: dict[str, str] = {
    "goodput_tok_s_per_gpu": "独占单卡 Goodput",
    "agg_output_tps": "聚合输出吞吐",
    "output_tok_s_per_gpu": "独占单卡吞吐",
    "ttft_p50_ms": "首字延迟 TTFT P50",
    "ttft_p95_ms": "首字延迟 TTFT P95",
    "tpot_p95_ms": "逐词延迟 TPOT P95",
    "hbm_peak_pct": "HBM 峰值占用",
    "cache_hit_rate": "前缀缓存命中率",
    "goodput_rps": "SLO Goodput 速率",
}


def _esc(val: Any) -> str:
    return html.escape(str(val), quote=True)


def _fmt_num(val: float | int | None, digits: int = 1, suffix: str = "") -> str:
    if val is None or isinstance(val, bool):
        return "—"
    if isinstance(val, float) and not math.isfinite(val):
        return "—"
    if digits == 0:
        return f"{int(round(val))}{suffix}"
    return f"{val:.{digits}f}{suffix}"


def _fmt_tick(val: float, step: float) -> str:
    if abs(step) >= 1.0 and abs(val - round(val)) < 1e-6:
        return f"{int(round(val))}"
    if abs(step) >= 0.1:
        return f"{val:.1f}"
    return f"{val:.2f}"


def _short_week(week_code: str) -> str:
    text = str(week_code or "")
    return text.split("-", 1)[1] if "-" in text else text


def _truncate(text: str, max_len: int = 24) -> str:
    s = str(text or "")
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _nice_step(span: float, target: int) -> float:
    raw = span / max(target - 1, 1)
    if raw <= 0 or not math.isfinite(raw):
        return 1.0
    exp = math.floor(math.log10(raw))
    frac = raw / (10.0**exp)
    if frac <= 1.0:
        nice = 1.0
    elif frac <= 2.0:
        nice = 2.0
    elif frac <= 2.5:
        nice = 2.5
    elif frac <= 5.0:
        nice = 5.0
    else:
        nice = 10.0
    return nice * (10.0**exp)


def _nice_ticks(
    values: Sequence[float],
    target: int = 5,
    *,
    floor_zero: bool = True,
    integer_only: bool = False,
    pad_frac: float = 0.08,
) -> tuple[float, float, list[float]]:
    if not values:
        return (0.0, 4.0, [0.0, 1.0, 2.0, 3.0, 4.0]) if integer_only else (0.0, 100.0, [0.0, 25.0, 50.0, 75.0, 100.0])
    lo = min(values)
    hi = max(values)
    if floor_zero:
        lo = min(0.0, lo)
    if hi == lo:
        delta = max(abs(hi) * 0.2, 2.0 if integer_only else 10.0)
        lo = 0.0 if floor_zero and lo >= 0 else lo - delta
        hi = hi + delta
    else:
        pad = (hi - lo) * pad_frac
        if not floor_zero or lo < 0:
            lo -= pad
        hi += pad

    step = _nice_step(hi - lo, target)
    if integer_only:
        step = max(1.0, math.ceil(step))
    t_lo = math.floor(lo / step) * step
    if floor_zero and lo >= 0:
        t_lo = 0.0
    t_hi = math.ceil(hi / step) * step
    if t_hi <= t_lo:
        t_hi = t_lo + step

    ticks: list[float] = []
    cur = t_lo
    guard = 0
    while cur <= t_hi + step * 1e-6 and guard < 12:
        ticks.append(round(cur, 6))
        cur += step
        guard += 1
    return t_lo, t_hi, ticks


def _spread_positions(ys: Sequence[float], min_gap: float, y_min: float, y_max: float) -> list[float]:
    """Deterministic collision avoidance solver keeping ordered labels separated by >= min_gap."""
    n = len(ys)
    if n <= 1:
        return [max(y_min, min(y_max, y)) for y in ys]
    indexed = sorted(enumerate(ys), key=lambda item: item[1])
    pos = [max(y_min, min(y_max, y)) for _, y in indexed]
    for i in range(1, n):
        if pos[i] - pos[i - 1] < min_gap:
            pos[i] = pos[i - 1] + min_gap
    if pos[-1] > y_max:
        overflow = pos[-1] - y_max
        pos = [p - overflow for p in pos]
        for i in range(n - 2, -1, -1):
            if pos[i + 1] - pos[i] < min_gap:
                pos[i] = pos[i + 1] - min_gap
        if pos[0] < y_min:
            shift = y_min - pos[0]
            pos = [min(y_max, p + shift) for p in pos]
    out = [0.0] * n
    for (orig_idx, _), new_y in zip(indexed, pos, strict=False):
        out[orig_idx] = new_y
    return out


def _map_y(val: float, lo: float, hi: float, y_top: float, y_bottom: float) -> float:
    if hi <= lo:
        return (y_top + y_bottom) / 2.0
    t = (val - lo) / (hi - lo)
    return y_bottom - t * (y_bottom - y_top)


def _map_x(val: float, lo: float, hi: float, x_left: float, x_right: float) -> float:
    if hi <= lo:
        return (x_left + x_right) / 2.0
    t = (val - lo) / (hi - lo)
    return x_left + t * (x_right - x_left)


def _svg_wrap(
    width: int,
    height: int | float,
    title: str,
    desc: str,
    body: str,
    *,
    css_class: str = "chart-svg",
) -> str:
    iw = int(round(width))
    ih = int(round(height))
    return (
        f'<svg class="{_esc(css_class)}" viewBox="0 0 {iw} {ih}" '
        f'role="img" xmlns="http://www.w3.org/2000/svg" '
        f'font-family="{_esc(_FONT)}">'
        f"<title>{_esc(title)}</title>"
        f"<desc>{_esc(desc)}</desc>"
        f"{body}</svg>"
    )


def _empty_svg(width: int, height: int, title: str, message: str) -> str:
    cx, cy = width / 2, height / 2
    body = (
        f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="8" '
        f'fill="{_BAND}" stroke="{_GRID}" stroke-dasharray="4 4"/>'
        f'<text x="{cx:.1f}" y="{cy:.1f}" text-anchor="middle" dominant-baseline="middle" '
        f'fill="{_MUTED}" font-size="13">{_esc(message)}</text>'
    )
    return _svg_wrap(width, height, title, message, body)


def _polyline_segments(points: Sequence[tuple[float, float] | None]) -> list[str]:
    segments: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for pt in points:
        if pt is None:
            if len(cur) >= 2:
                segments.append(cur)
            cur = []
        else:
            cur.append(pt)
    if len(cur) >= 2:
        segments.append(cur)
    return [" ".join(f"{x:.1f},{y:.1f}" for x, y in seg) for seg in segments]


def _x_positions(n: int, x_left: float, x_right: float) -> list[float]:
    if n <= 0:
        return []
    if n == 1:
        return [(x_left + x_right) / 2.0]
    step = (x_right - x_left) / (n - 1)
    return [x_left + i * step for i in range(n)]


def _diamond_path(cx: float, cy: float, r: float) -> str:
    return f"M {cx:.1f} {cy - r:.1f} L {cx + r:.1f} {cy:.1f} L {cx:.1f} {cy + r:.1f} L {cx - r:.1f} {cy:.1f} Z"


def _triangle_path(cx: float, cy: float, r: float) -> str:
    return f"M {cx:.1f} {cy - r:.1f} L {cx + r:.1f} {cy + r * 0.85:.1f} L {cx - r:.1f} {cy + r * 0.85:.1f} Z"


def _star_path(cx: float, cy: float, outer_r: float, inner_r: float) -> str:
    pts: list[str] = []
    for i in range(10):
        ang = -math.pi / 2 + i * (math.pi / 5)
        rad = outer_r if i % 2 == 0 else inner_r
        pts.append(f"{cx + rad * math.cos(ang):.1f},{cy + rad * math.sin(ang):.1f}")
    return f"M {' L '.join(pts)} Z"


def render_kpi_sparkline_svg(
    values: Sequence[float | None],
    *,
    color: str = _COBALT,
    label: str = "趋势",
) -> str:
    """Compact inline KPI sparkline (92x26) with subtle area fill and highlighted latest node."""
    w, h = 92, 26
    present = [v for v in values if v is not None]
    if len(present) < 2:
        return (
            f'<svg class="kpi-spark" viewBox="0 0 {w} {h}" aria-hidden="true" '
            f'xmlns="http://www.w3.org/2000/svg">'
            f'<line x1="4" y1="{h / 2:.0f}" x2="{w - 4}" y2="{h / 2:.0f}" '
            f'stroke="{_GRID}" stroke-width="1.5" stroke-dasharray="3 3"/></svg>'
        )
    lo, hi = min(present), max(present)
    if hi == lo:
        pad = max(abs(hi) * 0.2, 1.0)
        lo, hi = lo - pad, hi + pad
    xs = _x_positions(len(values), 4.0, w - 5.0)
    pts: list[tuple[float, float] | None] = [
        (x, _map_y(v, lo, hi, 4.0, h - 4.0)) if v is not None else None for x, v in zip(xs, values, strict=False)
    ]
    valid_pts = [p for p in pts if p is not None]
    area = f"{valid_pts[0][0]:.1f},{h - 2} " + " ".join(f"{px:.1f},{py:.1f}" for px, py in valid_pts) + f" {valid_pts[-1][0]:.1f},{h - 2}"
    lines = "".join(
        f'<polyline fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="{seg}"/>'
        for seg in _polyline_segments(pts)
    )
    lx, ly = valid_pts[-1]
    body = (
        f'<polygon points="{area}" fill="{color}" opacity="0.12"/>'
        f"{lines}"
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="2.8" fill="{color}" stroke="{_SURFACE}" stroke-width="1"/>'
    )
    return _svg_wrap(w, h, label, f"近 {len(values)} 周{label}", body, css_class="kpi-spark")


def render_multiweek_productivity_svg(history_series: Sequence[Mapping[str, Any]]) -> str:
    """Coupled multi-week chart: peak tok/s/card, Goodput, SLO gap band, knee rps, and card-hours."""
    w, h = 760, 294
    if not history_series:
        return _empty_svg(w, h, "跨周算力产出与 SLO 拐点趋势", "暂无多周趋势数据")

    x_l, x_r, y_t, y_b = 58.0, 690.0, 44.0, 228.0
    weeks = [str(p.get("week_code") or "") for p in history_series]
    xs = _x_positions(len(weeks), x_l + 28, x_r - 36)
    peaks = [opt_float(p.get("peak_tok_s_per_card")) for p in history_series]
    gps = [opt_float(p.get("peak_goodput_tok_s_per_card")) for p in history_series]
    knees = [opt_float(p.get("best_slo_knee_request_rate_rps")) for p in history_series]
    hours = [opt_float(p.get("bench_card_hours_measured")) for p in history_series]

    left_vals = [v for v in (*peaks, *gps) if v is not None]
    right_vals = [v for v in knees if v is not None]
    hour_vals = [v for v in hours if v is not None]
    if not left_vals and not right_vals:
        return _empty_svg(w, h, "跨周算力产出与 SLO 拐点趋势", "当前周期尚未包含单卡吞吐或 SLO 拐点数据")

    l_lo, l_hi, l_ticks = _nice_ticks(left_vals or [0.0, 100.0], target=5, floor_zero=True, pad_frac=0.14)
    l_step = l_ticks[1] - l_ticks[0] if len(l_ticks) >= 2 else 50.0
    r_lo, r_hi, r_ticks = _nice_ticks(right_vals or [0.0, 10.0], target=5, floor_zero=True, pad_frac=0.18)
    r_step = r_ticks[1] - r_ticks[0] if len(r_ticks) >= 2 else 5.0
    h_hi = max(hour_vals) * 3.1 if hour_vals and max(hour_vals) > 0 else 1.0

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    # Highlight latest week column
    col_w = min(64.0, max(36.0, (x_r - x_l) / max(len(weeks), 1) * 0.68))
    parts.append(f'<rect x="{xs[-1] - col_w / 2:.1f}" y="{y_t}" width="{col_w:.1f}" height="{y_b - y_t}" fill="{_COL_TINT}" rx="4"/>')

    # Clean compact legend
    leg = [
        (x_l, _SKY, "单卡峰值", "line"),
        (x_l + 90, _COBALT, "独占 Goodput", "line"),
        (x_l + 206, _COBALT_SOFT, "SLO 损耗带", "box"),
        (x_l + 300, _TEAL, "拐点速率 (右轴)", "dash"),
        (x_l + 432, "#CBD5E1", "压测卡时", "box"),
    ]
    for lx, col, lbl, kind in leg:
        if kind == "line":
            parts.append(f'<line x1="{lx}" y1="20" x2="{lx + 16}" y2="20" stroke="{col}" stroke-width="2.4"/>')
        elif kind == "dash":
            parts.append(f'<line x1="{lx}" y1="20" x2="{lx + 16}" y2="20" stroke="{col}" stroke-width="2" stroke-dasharray="4 3"/>')
        else:
            parts.append(f'<rect x="{lx}" y="14" width="12" height="10" rx="2" fill="{col}" stroke="#94A3B8" stroke-width="0.4"/>')
        parts.append(f'<text x="{lx + 20}" y="23" font-size="11" fill="{_SLATE}">{_esc(lbl)}</text>')

    # Horizontal grid + nice rounded dual axes ticks
    for lv in l_ticks:
        yy = _map_y(lv, l_lo, l_hi, y_t, y_b)
        parts.append(f'<line x1="{x_l}" y1="{yy:.1f}" x2="{x_r}" y2="{yy:.1f}" stroke="{_GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{x_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" font-size="10.5" fill="{_MUTED}">{_fmt_tick(lv, l_step)}</text>')
    if right_vals:
        for rv in r_ticks:
            yy = _map_y(rv, r_lo, r_hi, y_t, y_b)
            parts.append(f'<text x="{x_r + 8}" y="{yy + 3.5:.1f}" font-size="10.5" fill="{_TEAL}">{_fmt_tick(rv, r_step)}</text>')

    # Context bars: card-hours
    bar_w = min(28.0, max(12.0, (x_r - x_l) / max(len(weeks), 1) * 0.30))
    for x, hv in zip(xs, hours, strict=False):
        if hv is None or hv <= 0:
            continue
        bh = (hv / h_hi) * (y_b - y_t)
        parts.append(
            f'<rect x="{x - bar_w / 2:.1f}" y="{y_b - bh:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="2" fill="#E2E8F0"/>'
            f'<text x="{x:.1f}" y="{y_b - bh - 3:.1f}" text-anchor="middle" font-size="9" fill="{_MUTED}">{hv:.0f}h</text>'
        )

    peak_pts: list[tuple[float, float] | None] = [
        (x, _map_y(v, l_lo, l_hi, y_t, y_b)) if v is not None else None for x, v in zip(xs, peaks, strict=False)
    ]
    gp_pts: list[tuple[float, float] | None] = [
        (x, _map_y(v, l_lo, l_hi, y_t, y_b)) if v is not None else None for x, v in zip(xs, gps, strict=False)
    ]
    bt: list[tuple[float, float]] = []
    bb: list[tuple[float, float]] = []
    for pp, gp in zip(peak_pts, gp_pts, strict=False):
        if pp is not None and gp is not None:
            bt.append(pp)
            bb.append(gp)
        else:
            if len(bt) >= 2:
                poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in (*bt, *reversed(bb)))
                parts.append(f'<polygon points="{poly}" fill="{_COBALT_SOFT}" opacity="0.58"/>')
            bt, bb = [], []
    if len(bt) >= 2:
        poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in (*bt, *reversed(bb)))
        parts.append(f'<polygon points="{poly}" fill="{_COBALT_SOFT}" opacity="0.58"/>')

    for seg in _polyline_segments(peak_pts):
        parts.append(f'<polyline fill="none" stroke="{_SKY}" stroke-width="2" points="{seg}"/>')
    for seg in _polyline_segments(gp_pts):
        parts.append(f'<polyline fill="none" stroke="{_COBALT}" stroke-width="2.8" points="{seg}"/>')

    knee_pts: list[tuple[float, float] | None] = [
        (x, _map_y(v, r_lo, r_hi, y_t, y_b)) if v is not None else None for x, v in zip(xs, knees, strict=False)
    ]
    for seg in _polyline_segments(knee_pts):
        parts.append(f'<polyline fill="none" stroke="{_TEAL}" stroke-width="2" stroke-dasharray="5 3" points="{seg}"/>')

    show_all = len(weeks) <= 8
    for idx, x in enumerate(xs):
        pv, gv, kv, hv = peaks[idx], gps[idx], knees[idx], hours[idx]
        conv = (gv / pv * 100.0) if (pv and gv and pv > 0) else None
        tip_bits = [weeks[idx]]
        if pv is not None:
            tip_bits.append(f"单卡峰值 {pv:.1f}")
        if gv is not None:
            tip_bits.append(f"独占 Goodput {gv:.1f}")
        if conv is not None:
            tip_bits.append(f"转化率 {conv:.1f}%")
        if kv is not None:
            tip_bits.append(f"拐点 {kv:.1f} rps")
        if hv is not None:
            tip_bits.append(f"压测 {hv:.1f} card·h")
        tip = " · ".join(tip_bits)

        g_wk: list[str] = []
        py_lbl = None
        gy_lbl = None
        if peak_pts[idx] is not None:
            py = peak_pts[idx][1]  # type: ignore[index]
            g_wk.append(f'<circle cx="{x:.1f}" cy="{py:.1f}" r="3.8" fill="{_SURFACE}" stroke="{_SKY}" stroke-width="2"/>')
            py_lbl = py - 9.0
        if gp_pts[idx] is not None:
            gy = gp_pts[idx][1]  # type: ignore[index]
            g_wk.append(f'<circle cx="{x:.1f}" cy="{gy:.1f}" r="4.5" fill="{_COBALT}" stroke="{_SURFACE}" stroke-width="1.5"/>')
            gy_lbl = gy + 14.0
        if py_lbl is not None and gy_lbl is not None and (gy_lbl - py_lbl) < 18.0:
            py_lbl = min(py_lbl, gy_lbl - 18.0)
        if (show_all or idx == len(xs) - 1) and py_lbl is not None and pv is not None:
            g_wk.append(
                f'<text x="{x:.1f}" y="{max(y_t + 9, py_lbl):.1f}" text-anchor="middle" font-size="10" fill="{_SKY}" font-weight="600">{pv:.0f}</text>'
            )
        if (show_all or idx == len(xs) - 1) and gy_lbl is not None and gv is not None:
            g_wk.append(
                f'<text x="{x:.1f}" y="{min(y_b - 6, gy_lbl):.1f}" text-anchor="middle" font-size="10" fill="{_COBALT}" font-weight="600">{gv:.1f}</text>'
            )
        if knee_pts[idx] is not None:
            ky = knee_pts[idx][1]  # type: ignore[index]
            g_wk.append(f'<path d="{_diamond_path(x, ky, 4.4)}" fill="{_TEAL}" stroke="{_SURFACE}" stroke-width="1.2"/>')
        # Invisible wide hover hit-band per week column
        g_wk.insert(0, f'<rect x="{x - 22:.1f}" y="{y_t}" width="44" height="{y_b - y_t}" fill="transparent"/>')
        parts.append(f'<g class="chart-tip-target" data-tip="{_esc(tip)}" tabindex="0">{"".join(g_wk)}</g>')
        wt = "700" if idx == len(xs) - 1 else "400"
        parts.append(
            f'<text x="{x:.1f}" y="{y_b + 20:.1f}" text-anchor="middle" font-size="11" font-weight="{wt}" fill="{_INK if idx == len(xs) - 1 else _SLATE}">{_esc(_short_week(weeks[idx]))}</text>'
        )

    # Annotate latest week Goodput conversion ratio inside/near gap
    if peaks[-1] and gps[-1] and peaks[-1] > 0:
        ratio = gps[-1] / peaks[-1] * 100.0
        mid_y = (_map_y(peaks[-1], l_lo, l_hi, y_t, y_b) + _map_y(gps[-1], l_lo, l_hi, y_t, y_b)) / 2.0
        parts.append(
            f'<text x="{xs[-1] + 24:.1f}" y="{mid_y + 3:.1f}" font-size="9.5" font-weight="700" fill="{_COBALT}">转化 {ratio:.0f}%</text>'
        )

    parts.append(f'<line x1="{x_l}" y1="{y_b}" x2="{x_r}" y2="{y_b}" stroke="#94A3B8" stroke-width="1.2"/>')
    parts.append(f'<text x="16" y="{(y_t + y_b) / 2:.1f}" font-size="10.5" fill="{_MUTED}" transform="rotate(-90 16 {(y_t + y_b) / 2:.1f})" text-anchor="middle">tok/s/card</text>')
    if right_vals:
        parts.append(
            f'<text x="{w - 14}" y="{(y_t + y_b) / 2:.1f}" font-size="10.5" fill="{_TEAL}" '
            f'transform="rotate(90 {w - 14} {(y_t + y_b) / 2:.1f})" text-anchor="middle">SLO rps</text>'
        )
    foot_note = (
        "当前为单周基线；传入 --history-facts 生成连续跨周曲线"
        if len(weeks) == 1
        else f"覆盖 {len(weeks)} 周（{weeks[0]} ~ {weeks[-1]}）· 最新周已高亮"
    )
    parts.append(f'<text x="{(x_l + x_r) / 2:.1f}" y="{h - 14}" text-anchor="middle" font-size="10.5" fill="{_MUTED}">{_esc(foot_note)}</text>')

    return _svg_wrap(
        w,
        h,
        "跨周算力产出与 SLO 拐点耦合趋势图",
        "左轴展示独占单卡峰值吞吐与 Goodput 及其 SLO 损耗带，右轴展示 SLO 拐点速率，底柱为压测卡时。",
        "".join(parts),
    )


def render_multiweek_stability_svg(history_series: Sequence[Mapping[str, Any]]) -> str:
    """Coupled multi-week chart: HBM pressure band, KV peak, 95% fuse line, success rate, anomalies."""
    w, h = 760, 304
    if not history_series:
        return _empty_svg(w, h, "跨周资源水位与稳定性趋势", "暂无多周稳定性数据")

    x_l, x_r, y_t, y_b = 54.0, 622.0, 44.0, 198.0
    sub_t, sub_b = 218.0, 260.0
    weeks = [str(p.get("week_code") or "") for p in history_series]
    xs = _x_positions(len(weeks), x_l + 28, x_r - 24)
    hbm_avg = [opt_float(p.get("avg_hbm_peak_pct")) for p in history_series]
    hbm_max = [opt_float(p.get("hbm_peak_pct_max")) for p in history_series]
    kv_max = [opt_float(p.get("kv_cache_pct_max")) for p in history_series]
    succ = [opt_float(p.get("success_rate")) for p in history_series]
    retr = [opt_int(p.get("retracted_delta_total")) for p in history_series]
    anom = [opt_int(p.get("quality_anomaly_total")) for p in history_series]

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    # Latest week vertical highlight
    col_w = min(60.0, max(34.0, (x_r - x_l) / max(len(weeks), 1) * 0.68))
    parts.append(f'<rect x="{xs[-1] - col_w / 2:.1f}" y="{y_t}" width="{col_w:.1f}" height="{sub_b - y_t}" fill="{_COL_TINT}" rx="4" opacity="0.7"/>')
    # 90%-100% danger zone wash
    y90 = _map_y(90.0, 0.0, 100.0, y_t, y_b)
    parts.append(f'<rect x="{x_l}" y="{y_t}" width="{x_r - x_l}" height="{y90 - y_t:.1f}" fill="{_DANGER_WASH}" opacity="0.85"/>')

    leg = [
        (x_l, _AMBER_SOFT, "HBM 均值→峰值带", "box"),
        (x_l + 132, _TEAL, "KV 峰值", "line"),
        (x_l + 206, _COBALT, "Run 完成率", "line"),
        (x_l + 300, _CRIMSON, "95% 熔断线", "dash"),
        (x_l + 398, _AMBER, "retracted", "box"),
        (x_l + 478, _CRIMSON, "质量异常", "box"),
    ]
    for lx, col, lbl, kind in leg:
        if kind == "line":
            parts.append(f'<line x1="{lx}" y1="20" x2="{lx + 16}" y2="20" stroke="{col}" stroke-width="2.4"/>')
        elif kind == "dash":
            parts.append(f'<line x1="{lx}" y1="20" x2="{lx + 16}" y2="20" stroke="{col}" stroke-width="1.8" stroke-dasharray="4 3"/>')
        else:
            parts.append(f'<rect x="{lx}" y="14" width="12" height="10" rx="2" fill="{col}" stroke="#94A3B8" stroke-width="0.4"/>')
        parts.append(f'<text x="{lx + 20}" y="23" font-size="11" fill="{_SLATE}">{_esc(lbl)}</text>')

    # Single unified 0-100% left axis (no duplicate right axis ticks)
    for pct in (0, 25, 50, 75, 100):
        yy = _map_y(float(pct), 0.0, 100.0, y_t, y_b)
        parts.append(f'<line x1="{x_l}" y1="{yy:.1f}" x2="{x_r}" y2="{yy:.1f}" stroke="{_GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{x_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" font-size="10.5" fill="{_MUTED}">{pct}%</text>')

    y95 = _map_y(95.0, 0.0, 100.0, y_t, y_b)
    parts.append(
        f'<line x1="{x_l}" y1="{y95:.1f}" x2="{x_r}" y2="{y95:.1f}" stroke="{_CRIMSON}" stroke-width="1.5" stroke-dasharray="6 4"/>'
        f'<text x="{x_r + 8}" y="{y95 + 3.5:.1f}" font-size="9.5" fill="{_CRIMSON}" font-weight="700">95% 熔断红线</text>'
    )

    top_pts = [(x, _map_y(v, 0.0, 100.0, y_t, y_b)) if v is not None else None for x, v in zip(xs, hbm_max, strict=False)]
    bot_pts = [(x, _map_y(v, 0.0, 100.0, y_t, y_b)) if v is not None else None for x, v in zip(xs, hbm_avg, strict=False)]
    bt: list[tuple[float, float]] = []
    bb: list[tuple[float, float]] = []
    for tp, bp in zip(top_pts, bot_pts, strict=False):
        if tp is not None and bp is not None:
            bt.append(tp)
            bb.append(bp)
        else:
            if len(bt) >= 2:
                poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in (*bt, *reversed(bb)))
                parts.append(f'<polygon points="{poly}" fill="{_AMBER_SOFT}" opacity="0.72"/>')
            bt, bb = [], []
    if len(bt) >= 2:
        poly = " ".join(f"{px:.1f},{py:.1f}" for px, py in (*bt, *reversed(bb)))
        parts.append(f'<polygon points="{poly}" fill="{_AMBER_SOFT}" opacity="0.72"/>')
    for seg in _polyline_segments(top_pts):
        parts.append(f'<polyline fill="none" stroke="{_AMBER}" stroke-width="2" points="{seg}"/>')

    kv_pts = [(x, _map_y(v, 0.0, 100.0, y_t, y_b)) if v is not None else None for x, v in zip(xs, kv_max, strict=False)]
    for seg in _polyline_segments(kv_pts):
        parts.append(f'<polyline fill="none" stroke="{_TEAL}" stroke-width="2" stroke-dasharray="4 2" points="{seg}"/>')

    succ_pct = [v * 100.0 if v is not None else None for v in succ]
    s_pts = [(x, _map_y(v, 0.0, 100.0, y_t, y_b)) if v is not None else None for x, v in zip(xs, succ_pct, strict=False)]
    for seg in _polyline_segments(s_pts):
        parts.append(f'<polyline fill="none" stroke="{_COBALT}" stroke-width="2.6" points="{seg}"/>')

    # Bottom sub-panel
    parts.append(f'<rect x="{x_l}" y="{sub_t}" width="{x_r - x_l}" height="{sub_b - sub_t}" fill="{_BAND}" rx="4" opacity="0.65"/>')
    parts.append(f'<text x="{x_l - 8}" y="{(sub_t + sub_b) / 2 + 4:.1f}" text-anchor="end" font-size="9.5" fill="{_MUTED}">异常数</text>')
    cnt_max = max([v for v in (*retr, *anom) if v is not None] or [1])
    cnt_max = max(cnt_max, 1)
    bw = min(14.0, max(6.0, (x_r - x_l) / max(len(weeks), 1) * 0.16))

    for idx, x in enumerate(xs):
        # Subtle vertical hairline connecting HBM peak to bottom anomaly strip
        if top_pts[idx] is not None and ((retr[idx] or 0) > 0 or (anom[idx] or 0) > 0):
            parts.append(
                f'<line x1="{x:.1f}" y1="{top_pts[idx][1]:.1f}" x2="{x:.1f}" y2="{sub_t}" stroke="#CBD5E1" stroke-width="0.8" stroke-dasharray="2 2"/>'  # type: ignore[index]
            )
        tip_bits = [weeks[idx]]
        if hbm_max[idx] is not None:
            tip_bits.append(f"HBM 峰 {hbm_max[idx]:.1f}%")
        if kv_max[idx] is not None:
            tip_bits.append(f"KV 峰 {kv_max[idx]:.1f}%")
        if succ_pct[idx] is not None:
            tip_bits.append(f"完成率 {succ_pct[idx]:.1f}%")
        if retr[idx] is not None:
            tip_bits.append(f"retracted {retr[idx]}")
        if anom[idx] is not None:
            tip_bits.append(f"质量异常 {anom[idx]}")

        g_wk: list[str] = [f'<rect x="{x - 22:.1f}" y="{y_t}" width="44" height="{sub_b - y_t}" fill="transparent"/>']
        if top_pts[idx] is not None:
            g_wk.append(f'<circle cx="{x:.1f}" cy="{top_pts[idx][1]:.1f}" r="3.2" fill="{_AMBER}"/>')  # type: ignore[index]
        if kv_pts[idx] is not None:
            g_wk.append(f'<path d="{_diamond_path(x, kv_pts[idx][1], 3.4)}" fill="{_TEAL}"/>')  # type: ignore[index]
        if s_pts[idx] is not None:
            sy = s_pts[idx][1]  # type: ignore[index]
            g_wk.append(f'<circle cx="{x:.1f}" cy="{sy:.1f}" r="4.2" fill="{_COBALT}" stroke="{_SURFACE}" stroke-width="1.3"/>')
        rv = retr[idx]
        if rv is not None and rv > 0:
            bh = max(3.0, (rv / cnt_max) * (sub_b - sub_t - 11))
            g_wk.append(
                f'<rect x="{x - bw - 1:.1f}" y="{sub_b - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="1.5" fill="{_AMBER}"/>'
                f'<text x="{x - bw / 2 - 1:.1f}" y="{sub_b - bh - 2:.1f}" text-anchor="middle" font-size="8.5" fill="{_AMBER}">{rv}</text>'
            )
        av = anom[idx]
        if av is not None and av > 0:
            bh = max(3.0, (av / cnt_max) * (sub_b - sub_t - 11))
            g_wk.append(
                f'<rect x="{x + 1:.1f}" y="{sub_b - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="1.5" fill="{_CRIMSON}"/>'
                f'<text x="{x + bw / 2 + 1:.1f}" y="{sub_b - bh - 2:.1f}" text-anchor="middle" font-size="8.5" fill="{_CRIMSON}">{av}</text>'
            )
        parts.append(f'<g class="chart-tip-target" data-tip="{_esc(" · ".join(tip_bits))}" tabindex="0">{"".join(g_wk)}</g>')
        wt = "700" if idx == len(xs) - 1 else "400"
        parts.append(
            f'<text x="{x:.1f}" y="{sub_b + 18:.1f}" text-anchor="middle" font-size="11" font-weight="{wt}" fill="{_INK if idx == len(xs) - 1 else _SLATE}">{_esc(_short_week(weeks[idx]))}</text>'
        )

    # Direct right-edge end labels with collision avoidance
    end_entries: list[tuple[str, float, str]] = []
    if top_pts[-1] is not None and hbm_max[-1] is not None:
        end_entries.append((f"HBM 峰 {hbm_max[-1]:.0f}%", top_pts[-1][1], _AMBER))
    if kv_pts[-1] is not None and kv_max[-1] is not None:
        end_entries.append((f"KV 峰 {kv_max[-1]:.0f}%", kv_pts[-1][1], _TEAL))
    if s_pts[-1] is not None and succ_pct[-1] is not None:
        end_entries.append((f"完成率 {succ_pct[-1]:.0f}%", s_pts[-1][1], _COBALT))
    if end_entries:
        spread_ys = _spread_positions([e[1] for e in end_entries], 15.0, y_t + 26.0, y_b - 6.0)
        for (lbl, raw_y, col), new_y in zip(end_entries, spread_ys, strict=False):
            parts.append(
                f'<line x1="{xs[-1] + 5:.1f}" y1="{raw_y:.1f}" x2="{x_r + 4:.1f}" y2="{new_y - 3:.1f}" stroke="{col}" stroke-width="0.9" opacity="0.6"/>'
                f'<text x="{x_r + 8:.1f}" y="{new_y:.1f}" font-size="10.5" font-weight="600" fill="{col}">{_esc(lbl)}</text>'
            )

    parts.append(f'<line x1="{x_l}" y1="{y_b}" x2="{x_r}" y2="{y_b}" stroke="#94A3B8" stroke-width="1.1"/>')
    parts.append(
        f'<text x="{(x_l + x_r) / 2:.1f}" y="{h - 8}" text-anchor="middle" font-size="10.5" fill="{_MUTED}">'
        f'垂直虚线对齐每周 HBM 峰值与底部异常，便于定位水位逼近红线诱发的退化</text>'
    )
    return _svg_wrap(
        w,
        h,
        "跨周资源水位、完成率与异常耦合图",
        "展示 HBM 均值至峰值压力带、KV 峰值、95% 熔断红线、运行完成率及每周 retracted 与质量异常计数。",
        "".join(parts),
    )


def render_multiweek_engineering_svg(history_series: Sequence[Mapping[str, Any]]) -> str:
    """Coupled multi-week chart: PR stacked bars by leverage + median cycle time + sealed publications."""
    w, h = 760, 266
    if not history_series:
        return _empty_svg(w, h, "跨周工程杠杆与封板产出", "暂无工程趋势数据")

    x_l, x_r, y_t, y_b = 54.0, 694.0, 52.0, 210.0
    weeks = [str(p.get("week_code") or "") for p in history_series]
    xs = _x_positions(len(weeks), x_l + 34, x_r - 34)
    totals = [opt_int(p.get("merged_pr_count")) or 0 for p in history_series]
    cycles = [opt_float(p.get("issue_to_pr_median_hours")) for p in history_series]
    pubs = [opt_int(p.get("publication_count")) or 0 for p in history_series]
    pub_warns = [opt_int(p.get("publication_warn_count")) or 0 for p in history_series]

    _, pr_hi, pr_ticks = _nice_ticks([float(v) for v in totals] or [0.0, 4.0], target=5, floor_zero=True, integer_only=True, pad_frac=0.2)
    cyc_vals = [v for v in cycles if v is not None]
    c_lo, c_hi, c_ticks = _nice_ticks(cyc_vals or [0.0, 24.0], target=5, floor_zero=True, pad_frac=0.2)
    c_step = c_ticks[1] - c_ticks[0] if len(c_ticks) >= 2 else 10.0

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    lx = x_l
    for _, lbl, col in _PR_CAT_COLORS:
        parts.append(f'<rect x="{lx}" y="14" width="11" height="10" rx="2" fill="{col}"/>')
        parts.append(f'<text x="{lx + 15}" y="23" font-size="10.5" fill="{_SLATE}">{_esc(lbl)}</text>')
        lx += 78
    parts.append(f'<line x1="{lx + 6}" y1="19" x2="{lx + 22}" y2="19" stroke="{_INK}" stroke-width="2"/>')
    parts.append(f'<text x="{lx + 26}" y="23" font-size="10.5" fill="{_SLATE}">闭环中位 h</text>')
    parts.append(f'<path d="{_diamond_path(lx + 108, 19, 5)}" fill="{_TEAL}"/>')
    parts.append(f'<text x="{lx + 117}" y="23" font-size="10.5" fill="{_SLATE}">封板修订 (PASS/含WARN)</text>')

    for pv in pr_ticks:
        yy = _map_y(pv, 0.0, pr_hi, y_t, y_b)
        parts.append(f'<line x1="{x_l}" y1="{yy:.1f}" x2="{x_r}" y2="{yy:.1f}" stroke="{_GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{x_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" font-size="10" fill="{_MUTED}">{int(round(pv))}</text>')
    if cyc_vals:
        for cv in c_ticks:
            yy = _map_y(cv, c_lo, c_hi, y_t, y_b)
            parts.append(f'<text x="{x_r + 8}" y="{yy + 3.5:.1f}" font-size="10" fill="{_INK}">{_fmt_tick(cv, c_step)}h</text>')

    bw = min(38.0, max(18.0, (x_r - x_l) / max(len(weeks), 1) * 0.40))
    for idx, x in enumerate(xs):
        cats = history_series[idx].get("pr_category_counts") if isinstance(history_series[idx].get("pr_category_counts"), Mapping) else {}
        tip_bits = [weeks[idx], f"合并 PR {totals[idx]}"]
        if cycles[idx] is not None:
            tip_bits.append(f"闭环中位 {cycles[idx]:.1f}h")
        if pubs[idx]:
            tip_bits.append(f"封板 {pubs[idx]} 份")
        g_wk: list[str] = []
        cur_y = y_b
        for key, lbl, col in _PR_CAT_COLORS:
            cnt = opt_int(cats.get(key)) or 0
            if cnt <= 0:
                continue
            bh = (cnt / pr_hi) * (y_b - y_t)
            g_wk.append(f'<rect x="{x - bw / 2:.1f}" y="{cur_y - bh:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="{col}"/>')
            cur_y -= bh
            tip_bits.append(f"{lbl} {cnt}")
        if totals[idx] > 0:
            g_wk.append(
                f'<text x="{x:.1f}" y="{cur_y - 4:.1f}" text-anchor="middle" font-size="9.5" font-weight="600" fill="{_SLATE}">{totals[idx]}</text>'
            )
        pc = pubs[idx]
        if pc > 0:
            dcol = _AMBER if pub_warns[idx] > 0 else _TEAL
            g_wk.append(
                f'<path d="{_diamond_path(x, 38, 7.5)}" fill="{dcol}" stroke="{_SURFACE}" stroke-width="1.2"/>'
                f'<text x="{x:.1f}" y="41.2" text-anchor="middle" font-size="9" fill="{_SURFACE}" font-weight="700">{pc}</text>'
            )
        parts.append(f'<g class="chart-tip-target" data-tip="{_esc(" · ".join(tip_bits))}" tabindex="0">{"".join(g_wk)}</g>')
        wt = "700" if idx == len(xs) - 1 else "400"
        parts.append(
            f'<text x="{x:.1f}" y="{y_b + 19:.1f}" text-anchor="middle" font-size="11" font-weight="{wt}" fill="{_INK if idx == len(xs) - 1 else _SLATE}">{_esc(_short_week(weeks[idx]))}</text>'
        )

    cyc_pts = [(x, _map_y(v, c_lo, c_hi, y_t, y_b)) if v is not None else None for x, v in zip(xs, cycles, strict=False)]
    for seg in _polyline_segments(cyc_pts):
        parts.append(f'<polyline fill="none" stroke="{_INK}" stroke-width="2" points="{seg}"/>')
    for idx, pt in enumerate(cyc_pts):
        if pt is not None:
            parts.append(f'<circle cx="{pt[0]:.1f}" cy="{pt[1]:.1f}" r="3.6" fill="{_SURFACE}" stroke="{_INK}" stroke-width="2"/>')
            if len(weeks) <= 8 or idx == len(xs) - 1:
                parts.append(f'<text x="{pt[0]:.1f}" y="{pt[1] - 8:.1f}" text-anchor="middle" font-size="9.5" fill="{_INK}">{cycles[idx]:.0f}h</text>')

    parts.append(f'<line x1="{x_l}" y1="{y_b}" x2="{x_r}" y2="{y_b}" stroke="#94A3B8" stroke-width="1.2"/>')
    parts.append(f'<text x="{(x_l + x_r) / 2:.1f}" y="{h - 14}" text-anchor="middle" font-size="10.5" fill="{_MUTED}">顶部菱形为每周封板修订数（青=全 PASS · 琥珀=含 WARN），左轴为合并 PR 数</text>')
    return _svg_wrap(
        w,
        h,
        "跨周工程杠杆与闭环效率趋势图",
        "堆叠柱展示每周合并 PR 的四类杠杆构成，折线展示 Issue 到 PR 闭环中位耗时，菱形标注每周封板修订数。",
        "".join(parts),
    )


def _arm_visual_style(arm: Mapping[str, Any]) -> tuple[str, str]:
    verdict = str(arm.get("verdict") or "PENDING").upper()
    role = str(arm.get("role") or "challenger").lower()
    if arm.get("is_winner"):
        return _COBALT, ""
    if role == "control":
        return _SLATE, "6 3"
    if verdict == "FAIL_RED":
        return _CRIMSON, "3 3"
    if verdict == "INCOMPARABLE":
        return "#94A3B8", "2 3"
    if verdict == "PASS_YELLOW":
        return _AMBER, ""
    if verdict == "PASS_GREEN":
        return _TEAL, ""
    return _VIOLET, ""


def _arm_tip(arm: Mapping[str, Any]) -> str:
    m = arm.get("metrics") if isinstance(arm.get("metrics"), Mapping) else {}
    bits = [str(arm.get("label") or arm.get("arm_id") or "")]
    if arm.get("is_winner"):
        bits.append("赢家")
    bits.append(str(arm.get("verdict") or "PENDING"))
    for k, lbl, suf in (
        ("goodput_tok_s_per_gpu", "Goodput", ""),
        ("agg_output_tps", "吞吐", ""),
        ("ttft_p95_ms", "TTFT", "ms"),
        ("hbm_peak_pct", "HBM", "%"),
    ):
        v = opt_float(m.get(k))
        if v is not None:
            bits.append(f"{lbl} {v:.1f}{suf}")
    qv = opt_float(m.get("quality_pass_rate"))
    if qv is not None:
        bits.append(f"质量 {qv * 100:.1f}%")
    return " · ".join(bits)


def render_abn_pareto_svg(study: Mapping[str, Any]) -> str:
    """5D A/B/N Pareto Frontier with Control crosshair quadrants, collision-safe labels, and c* badge."""
    w, h = 500, 316
    arms = study.get("arms") if isinstance(study.get("arms"), list) else []
    if not arms:
        return _empty_svg(w, h, "A/B/N 帕累托前沿", "该实验暂无实验臂数据")

    has_gp = any(opt_float((a.get("metrics") or {}).get("goodput_tok_s_per_gpu")) is not None for a in arms)
    y_key = "goodput_tok_s_per_gpu" if has_gp else "agg_output_tps"
    y_label = "单卡 Goodput (tok/s/card) ↑" if has_gp else "聚合输出吞吐 (tok/s) ↑"
    has_ttft = any(opt_float((a.get("metrics") or {}).get("ttft_p95_ms")) is not None for a in arms)
    x_key = "ttft_p95_ms" if has_ttft else "tpot_p95_ms"
    x_label = "TTFT P95 (ms) ← 越低越快" if has_ttft else "TPOT P95 (ms) ← 越低越快"

    plotted: list[tuple[Mapping[str, Any], float, float, float | None]] = []
    for a in arms:
        m = a.get("metrics") if isinstance(a.get("metrics"), Mapping) else {}
        xv = opt_float(m.get(x_key))
        yv = opt_float(m.get(y_key))
        hbm = opt_float(m.get("hbm_peak_pct"))
        if xv is not None and yv is not None:
            plotted.append((a, xv, yv, hbm))
    if not plotted:
        return _empty_svg(w, h, "A/B/N 帕累托前沿", "缺少延迟或吞吐指标，无法绘制前沿")

    x_l, x_r, y_t, y_b = 62.0, 474.0, 40.0, 256.0
    x_lo, x_hi, x_ticks = _nice_ticks([p[1] for p in plotted], target=5, floor_zero=False, pad_frac=0.22)
    y_lo, y_hi, y_ticks = _nice_ticks([p[2] for p in plotted], target=5, floor_zero=False, pad_frac=0.22)
    x_step = x_ticks[1] - x_ticks[0] if len(x_ticks) >= 2 else 10.0
    y_step = y_ticks[1] - y_ticks[0] if len(y_ticks) >= 2 else 10.0

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(f'<text x="16" y="20" font-size="11.5" font-weight="600" fill="{_INK}">帕累托前沿（左上为最优 · 气泡面积 = HBM 峰值%）</text>')

    # Highlight win-win quadrant relative to Control arm
    base_id = study.get("baseline_arm_id")
    ctrl = next((p for p in plotted if str(p[0].get("arm_id") or "") == str(base_id or "")), None)
    if ctrl is not None:
        cx0 = _map_x(ctrl[1], x_lo, x_hi, x_l, x_r)
        cy0 = _map_y(ctrl[2], y_lo, y_hi, y_t, y_b)
        parts.append(f'<rect x="{x_l}" y="{y_t}" width="{max(0.0, cx0 - x_l):.1f}" height="{max(0.0, cy0 - y_t):.1f}" fill="{_TEAL_SOFT}" opacity="0.34"/>')
        parts.append(f'<line x1="{cx0:.1f}" y1="{y_t}" x2="{cx0:.1f}" y2="{y_b}" stroke="#94A3B8" stroke-width="1" stroke-dasharray="3 3"/>')
        parts.append(f'<line x1="{x_l}" y1="{cy0:.1f}" x2="{x_r}" y2="{cy0:.1f}" stroke="#94A3B8" stroke-width="1" stroke-dasharray="3 3"/>')
        if (cx0 - x_l) >= 72:
            parts.append(f'<text x="{x_l + 6}" y="{y_t + 14}" font-size="9.5" font-weight="600" fill="{_TEAL}">↖ 双赢区（提速且降延迟）</text>')
    else:
        parts.append(f'<text x="{x_l + 6}" y="{y_t + 14}" font-size="9.5" font-weight="600" fill="{_TEAL}">↖ 最优区</text>')

    for yv in y_ticks:
        yy = _map_y(yv, y_lo, y_hi, y_t, y_b)
        parts.append(f'<line x1="{x_l}" y1="{yy:.1f}" x2="{x_r}" y2="{yy:.1f}" stroke="{_GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{x_l - 8}" y="{yy + 3.5:.1f}" text-anchor="end" font-size="10" fill="{_MUTED}">{_fmt_tick(yv, y_step)}</text>')
    for xv in x_ticks:
        xx = _map_x(xv, x_lo, x_hi, x_l, x_r)
        parts.append(f'<line x1="{xx:.1f}" y1="{y_t}" x2="{xx:.1f}" y2="{y_b}" stroke="{_GRID}" stroke-width="1"/>')
        parts.append(f'<text x="{xx:.1f}" y="{y_b + 15:.1f}" text-anchor="middle" font-size="10" fill="{_MUTED}">{_fmt_tick(xv, x_step)}</text>')

    front_pts = sorted(
        [(_map_x(xv, x_lo, x_hi, x_l, x_r), _map_y(yv, y_lo, y_hi, y_t, y_b)) for a, xv, yv, _ in plotted if a.get("is_pareto_optimal")],
        key=lambda t: t[0],
    )
    if len(front_pts) >= 2:
        f_line = " ".join(f"{px:.1f},{py:.1f}" for px, py in front_pts)
        parts.append(f'<polyline fill="none" stroke="{_COBALT}" stroke-width="1.9" stroke-dasharray="5 3" points="{f_line}"/>')

    rsp = study.get("routing_split_policy") if isinstance(study.get("routing_split_policy"), Mapping) else {}
    c_star = opt_float(rsp.get("split_concurrency_c_star"))
    if str(study.get("final_verdict_type") or "").upper() == "DUAL_POOL_COMPLEMENTARY" and c_star is not None:
        win_pts = [
            (_map_x(xv, x_lo, x_hi, x_l, x_r), _map_y(yv, y_lo, y_hi, y_t, y_b))
            for a, xv, yv, _ in plotted
            if a.get("is_winner")
        ]
        if len(win_pts) == 2:
            mx = (win_pts[0][0] + win_pts[1][0]) / 2.0
            my = (win_pts[0][1] + win_pts[1][1]) / 2.0
            parts.append(
                f'<line x1="{win_pts[0][0]:.1f}" y1="{win_pts[0][1]:.1f}" x2="{win_pts[1][0]:.1f}" y2="{win_pts[1][1]:.1f}" '
                f'stroke="{_TEAL}" stroke-width="2" stroke-dasharray="3 2"/>'
                f'<rect x="{mx - 54:.1f}" y="{my - 12:.1f}" width="108" height="20" rx="10" fill="{_TEAL}"/>'
                f'<text x="{mx:.1f}" y="{my + 1.5:.1f}" text-anchor="middle" font-size="10" fill="{_SURFACE}" font-weight="600">分流阈值 c* = {c_star:g}</text>'
            )

    # Collision-avoid label y positions grouped by side
    marker_meta: list[tuple[Mapping[str, Any], float, float, float, str]] = []
    for arm, xv, yv, hbm in plotted:
        cx = _map_x(xv, x_lo, x_hi, x_l, x_r)
        cy = _map_y(yv, y_lo, y_hi, y_t, y_b)
        r = 7.0 + ((max(40.0, min(100.0, hbm)) - 40.0) / 60.0) * 10.0 if hbm is not None else 8.5
        side = "start" if cx < (x_l + x_r) * 0.62 else "end"
        marker_meta.append((arm, cx, cy, r, side))

    label_ys: dict[str, float] = {}
    for side in ("start", "end"):
        grp = [(str(m[0].get("arm_id") or ""), m[2]) for m in marker_meta if m[4] == side]
        if grp:
            adj = _spread_positions([g[1] + 3.5 for g in grp], 15.0, y_t + 16.0, y_b - 8.0)
            for (aid, _), ly in zip(grp, adj, strict=False):
                label_ys[aid] = ly

    for arm, cx, cy, r, side in marker_meta:
        aid = str(arm.get("arm_id") or "")
        lbl = _truncate(str(arm.get("label") or aid), 18)
        col, _ = _arm_visual_style(arm)
        verdict = str(arm.get("verdict") or "").upper()
        role = str(arm.get("role") or "").lower()
        g_inner: list[str] = []
        if arm.get("is_winner"):
            g_inner.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r + 4:.1f}" fill="none" stroke="{_COBALT}" stroke-width="2" opacity="0.48"/>')
            g_inner.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{_COBALT}" opacity="0.9" stroke="{_SURFACE}" stroke-width="1.5"/>')
            g_inner.append(f'<path d="{_star_path(cx, cy, 5.2, 2.3)}" fill="{_SURFACE}"/>')
        elif role == "control":
            s = r * 1.55
            g_inner.append(f'<rect x="{cx - s / 2:.1f}" y="{cy - s / 2:.1f}" width="{s:.1f}" height="{s:.1f}" rx="3" fill="{_SLATE}" opacity="0.9" stroke="{_SURFACE}" stroke-width="1.5"/>')
        elif verdict == "PASS_YELLOW":
            g_inner.append(f'<path d="{_triangle_path(cx, cy, r + 1.2)}" fill="{_AMBER}" opacity="0.9" stroke="{_SURFACE}" stroke-width="1.4"/>')
        elif verdict == "FAIL_RED":
            g_inner.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{_CRIMSON_SOFT}" stroke="{_CRIMSON}" stroke-width="2"/>')
            d = r * 0.44
            g_inner.append(f'<path d="M {cx - d:.1f} {cy - d:.1f} L {cx + d:.1f} {cy + d:.1f} M {cx + d:.1f} {cy - d:.1f} L {cx - d:.1f} {cy + d:.1f}" stroke="{_CRIMSON}" stroke-width="2"/>')
        elif verdict == "INCOMPARABLE":
            g_inner.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{_SURFACE}" stroke="#94A3B8" stroke-width="2" stroke-dasharray="3 2"/>')
        else:
            g_inner.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{r:.1f}" fill="{col}" opacity="0.88" stroke="{_SURFACE}" stroke-width="1.5"/>')

        tx = cx + r + 7 if side == "start" else cx - r - 7
        ly = label_ys.get(aid, cy + 3.5)
        g_inner.append(f'<text x="{tx:.1f}" y="{ly:.1f}" text-anchor="{side}" font-size="10.2" font-weight="600" fill="{_INK}">{_esc(lbl)}</text>')
        parts.append(f'<g class="arm-item chart-tip-target" data-arm-id="{_esc(aid)}" data-tip="{_esc(_arm_tip(arm))}" tabindex="0">{"".join(g_inner)}</g>')

    # Bubble size key
    parts.append(
        f'<circle cx="404" cy="{h - 14}" r="6" fill="none" stroke="{_MUTED}" stroke-width="1.1"/>'
        f'<text x="413" y="{h - 10.5}" font-size="9" fill="{_MUTED}">75%</text>'
        f'<circle cx="442" cy="{h - 14}" r="9" fill="none" stroke="{_MUTED}" stroke-width="1.1"/>'
        f'<text x="454" y="{h - 10.5}" font-size="9" fill="{_MUTED}">90% HBM</text>'
    )
    parts.append(f'<text x="{(x_l + x_r) / 2:.1f}" y="{y_b + 35:.1f}" text-anchor="middle" font-size="10.8" fill="{_SLATE}">{_esc(x_label)}</text>')
    parts.append(f'<text x="16" y="{(y_t + y_b) / 2:.1f}" font-size="10.8" fill="{_SLATE}" transform="rotate(-90 16 {(y_t + y_b) / 2:.1f})" text-anchor="middle">{_esc(y_label)}</text>')
    parts.append(f'<text x="{x_l}" y="{h - 10}" font-size="9.2" fill="{_MUTED}">■ 基线  ★ 赢家  ▲ 黄灯  ⊗ 红灯  ◌ 不可比</text>')
    return _svg_wrap(
        w,
        h,
        f"{study.get('name') or study.get('study_id')} 帕累托前沿",
        f"横轴为 {x_label}，纵轴为 {y_label}，气泡面积编码 HBM 峰值占用，虚线连接非支配帕累托最优实验臂。",
        "".join(parts),
        css_class="chart-svg study-svg",
    )


def render_abn_parallel_coords_svg(study: Mapping[str, Any]) -> str:
    """6-Axis Parallel Coordinates (UP=BETTER) with white halo strokes and 90% quality target tick."""
    w, h = 500, 316
    arms = study.get("arms") if isinstance(study.get("arms"), list) else []
    if not arms:
        return _empty_svg(w, h, "A/B/N 六维平行坐标图", "该实验暂无实验臂数据")

    has_q = any(opt_float((a.get("metrics") or {}).get("quality_pass_rate")) is not None for a in arms)
    axes: list[tuple[str, str, bool]] = [
        ("单卡 Goodput", "goodput_tok_s_per_gpu", True),
        ("聚合吞吐", "agg_output_tps", True),
        ("TTFT P95↓", "ttft_p95_ms", False),
        ("TPOT P95↓", "tpot_p95_ms", False),
        ("HBM 余量", "hbm_peak_pct", False),
        ("质量通过率" if has_q else "缓存命中率", "quality_pass_rate" if has_q else "cache_hit_rate", True),
    ]
    x_l, x_r, y_t, y_b = 44.0, 456.0, 62.0, 274.0
    xs = _x_positions(len(axes), x_l, x_r)

    domains: list[tuple[float, float, str, str] | None] = []
    for _, key, higher_better in axes:
        present = [v for a in arms if (v := opt_float((a.get("metrics") or {}).get(key))) is not None]
        if not present:
            domains.append(None)
            continue
        if key == "hbm_peak_pct":
            adj = [100.0 - v for v in present]
            lo, hi, _ = _nice_ticks(adj, target=4, floor_zero=False, pad_frac=0.14)
            domains.append((lo, hi, f"{100.0 - hi:.0f}%", f"{100.0 - lo:.0f}%"))
        elif key in {"quality_pass_rate", "cache_hit_rate"}:
            adj = [v * 100.0 for v in present]
            lo, hi, _ = _nice_ticks(adj, target=4, floor_zero=False, pad_frac=0.14)
            domains.append((lo, hi, f"{hi:.0f}%", f"{lo:.0f}%"))
        elif higher_better:
            lo, hi, _ = _nice_ticks(present, target=4, floor_zero=False, pad_frac=0.14)
            domains.append((lo, hi, f"{hi:.0f}", f"{lo:.0f}"))
        else:
            adj = [-v for v in present]
            lo, hi, _ = _nice_ticks(adj, target=4, floor_zero=False, pad_frac=0.14)
            domains.append((lo, hi, f"{-hi:.0f}", f"{-lo:.0f}"))

    if all(d is None for d in domains):
        return _empty_svg(w, h, "A/B/N 六维平行坐标图", "缺少多维对比指标")

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(f'<text x="16" y="20" font-size="11.5" font-weight="600" fill="{_INK}">六维平行坐标图（每轴已归一化，越靠上越优）</text>')
    parts.append(f'<rect x="{x_l - 8}" y="{y_t}" width="{x_r - x_l + 16}" height="14" fill="{_TEAL_SOFT}" opacity="0.48" rx="3"/>')

    for i, (label, key, _) in enumerate(axes):
        xx = xs[i]
        parts.append(f'<line x1="{xx:.1f}" y1="{y_t}" x2="{xx:.1f}" y2="{y_b}" stroke="#CBD5E1" stroke-width="1.3"/>')
        parts.append(f'<text x="{xx:.1f}" y="{y_t - 20}" text-anchor="middle" font-size="10" font-weight="600" fill="{_SLATE}">{_esc(label)}</text>')
        dom = domains[i]
        if dom is not None:
            parts.append(f'<text x="{xx:.1f}" y="{y_t - 6}" text-anchor="middle" font-size="9" fill="{_TEAL}">{_esc(dom[2])}</text>')
            parts.append(f'<text x="{xx:.1f}" y="{y_b + 14}" text-anchor="middle" font-size="9" fill="{_MUTED}">{_esc(dom[3])}</text>')
            if key == "quality_pass_rate" and dom[0] <= 90.0 <= dom[1]:
                qy = _map_y(90.0, dom[0], dom[1], y_t, y_b)
                parts.append(
                    f'<line x1="{xx - 7:.1f}" y1="{qy:.1f}" x2="{xx + 7:.1f}" y2="{qy:.1f}" stroke="{_CRIMSON}" stroke-width="1.6"/>'
                    f'<text x="{xx + 10:.1f}" y="{qy + 3:.1f}" font-size="8.5" fill="{_CRIMSON}" font-weight="600">90%</text>'
                )
        else:
            parts.append(f'<text x="{xx:.1f}" y="{y_b + 14}" text-anchor="middle" font-size="9" fill="#94A3B8">—</text>')

    ordered_arms = sorted(arms, key=lambda a: (1 if a.get("is_winner") else 0))
    for arm in ordered_arms:
        aid = str(arm.get("arm_id") or "")
        col, dash = _arm_visual_style(arm)
        sw = 3.0 if arm.get("is_winner") else (2.4 if str(arm.get("role") or "").lower() == "control" else 1.9)
        m = arm.get("metrics") if isinstance(arm.get("metrics"), Mapping) else {}
        pts: list[tuple[float, float] | None] = []
        for i, (_, key, higher_better) in enumerate(axes):
            dom = domains[i]
            v = opt_float(m.get(key))
            if dom is None or v is None:
                pts.append(None)
                continue
            av = (100.0 - v) if key == "hbm_peak_pct" else (v * 100.0 if key in {"quality_pass_rate", "cache_hit_rate"} else (v if higher_better else -v))
            pts.append((xs[i], _map_y(av, dom[0], dom[1], y_t, y_b)))

        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        inner: list[str] = []
        for seg in _polyline_segments(pts):
            # Subtle white halo keeps overlapping trajectories legible
            inner.append(f'<polyline fill="none" stroke="{_SURFACE}" stroke-width="{sw + 2.4:.1f}" stroke-linejoin="round" points="{seg}"/>')
            inner.append(f'<polyline fill="none" stroke="{col}" stroke-width="{sw}" stroke-linejoin="round" opacity="0.92"{dash_attr} points="{seg}"/>')
        for pt in pts:
            if pt is not None:
                inner.append(f'<circle cx="{pt[0]:.1f}" cy="{pt[1]:.1f}" r="{3.8 if arm.get("is_winner") else 2.8}" fill="{col}" stroke="{_SURFACE}" stroke-width="1"/>')
        parts.append(f'<g class="arm-item chart-tip-target" data-arm-id="{_esc(aid)}" data-tip="{_esc(_arm_tip(arm))}" tabindex="0">{"".join(inner)}</g>')

    parts.append(f'<text x="{w / 2:.1f}" y="{h - 10}" text-anchor="middle" font-size="9.5" fill="{_MUTED}">使用上方实验臂胶囊栏或点击折线，跨四视图同步锁定对比</text>')
    return _svg_wrap(
        w,
        h,
        f"{study.get('name') or study.get('study_id')} 六维平行坐标图",
        "将单卡 Goodput、聚合吞吐、TTFT/TPOT 延迟、HBM 余量与质量/缓存命中率归一化到同一坐标系，越靠上越优。",
        "".join(parts),
        css_class="chart-svg study-svg",
    )


def render_abn_diverging_delta_svg(study: Mapping[str, Any]) -> str:
    """Compact direction-aware diverging delta bars vs Control (RIGHT=favorable, LEFT=regression)."""
    w = 500
    arms = study.get("arms") if isinstance(study.get("arms"), list) else []
    base_id = study.get("baseline_arm_id")
    challengers = [a for a in arms if str(a.get("arm_id") or "") != str(base_id or "")]
    if not challengers:
        return _empty_svg(w, 200, "相对基线增益发散图", "仅有基线臂，无挑战臂对比")

    metrics_spec: tuple[tuple[str, str, bool], ...] = (
        ("goodput_tok_s_per_gpu", "Goodput/卡", True),
        ("agg_output_tps", "聚合吞吐", True),
        ("ttft_p95_ms", "TTFT P95 ↓优", False),
        ("tpot_p95_ms", "TPOT P95 ↓优", False),
        ("hbm_peak_pct", "HBM 峰值 ↓优", False),
        ("quality_pass_rate", "质量分", True),
    )

    row_h = 16
    group_gap = 12
    blocks: list[tuple[Mapping[str, Any], list[tuple[str, float, float]]]] = []
    max_abs = 10.0
    for arm in challengers:
        deltas = arm.get("delta_vs_control_pct") if isinstance(arm.get("delta_vs_control_pct"), Mapping) else {}
        entries: list[tuple[str, float, float]] = []
        for k, label, higher_better in metrics_spec:
            raw_d = opt_float(deltas.get(k))
            if raw_d is None:
                continue
            fav = raw_d if higher_better else -raw_d
            max_abs = max(max_abs, abs(fav))
            entries.append((label, raw_d, fav))
        if entries:
            blocks.append((arm, entries))
    if not blocks:
        return _empty_svg(w, 200, "相对基线增益发散图", "挑战臂与基线臂缺少可比指标差值")

    max_abs = min(max(max_abs * 1.15, 20.0), 200.0)
    step = _nice_step(max_abs * 2.0, 5)
    grid_vals = [v for v in (-2 * step, -step, step, 2 * step) if abs(v) <= max_abs * 0.98]

    h = 56 + sum(22 + len(es) * row_h + group_gap for _, es in blocks)
    x_l, x_r = 132.0, 444.0
    x_mid = (x_l + x_r) / 2.0
    half_w = (x_r - x_l) / 2.0

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(f'<text x="16" y="20" font-size="11.5" font-weight="600" fill="{_INK}">相对基线方向感知增益（右=更优 · 左=退化）</text>')
    parts.append(f'<text x="{x_mid - 8:.1f}" y="38" text-anchor="end" font-size="9.5" fill="{_CRIMSON}">← 劣于基线</text>')
    parts.append(f'<text x="{x_mid + 8:.1f}" y="38" text-anchor="start" font-size="9.5" fill="{_TEAL}">优于基线 →</text>')

    for gv in grid_vals:
        gx = x_mid + (gv / max_abs) * half_w
        parts.append(f'<line x1="{gx:.1f}" y1="42" x2="{gx:.1f}" y2="{h - 14}" stroke="{_GRID}" stroke-width="0.9" stroke-dasharray="2 2"/>')
    parts.append(f'<line x1="{x_mid:.1f}" y1="42" x2="{x_mid:.1f}" y2="{h - 14}" stroke="{_INK}" stroke-width="1.3"/>')

    y = 48.0
    for arm, entries in blocks:
        aid = str(arm.get("arm_id") or "")
        lbl = _truncate(str(arm.get("label") or aid), 28)
        col, _ = _arm_visual_style(arm)
        tag = "★ 赢家" if arm.get("is_winner") else str(arm.get("verdict") or "")
        g: list[str] = [
            f'<rect x="12" y="{y - 2:.1f}" width="{w - 24}" height="{20 + len(entries) * row_h + 4:.1f}" rx="6" fill="{_BAND}" opacity="0.48"/>',
            f'<circle cx="24" cy="{y + 8:.1f}" r="3.8" fill="{col}"/>',
            f'<text x="33" y="{y + 11.5:.1f}" font-size="10.2" font-weight="700" fill="{_INK}">{_esc(lbl)}</text>',
            f'<text x="{w - 20}" y="{y + 11.5:.1f}" text-anchor="end" font-size="9.2" font-weight="600" fill="{col}">{_esc(tag)}</text>',
        ]
        ry = y + 20.0
        for m_label, raw_d, fav in entries:
            clamped = max(-max_abs, min(max_abs, fav))
            bw = (abs(clamped) / max_abs) * half_w
            bx = x_mid if clamped >= 0 else x_mid - bw
            bcol = _TEAL if fav >= 0 else _CRIMSON
            if abs(fav) < 0.01:
                bcol = _MUTED
            raw_txt = f"{raw_d:+.1f}%"
            tx = bx + bw + 5 if clamped >= 0 else bx - 5
            anchor = "start" if clamped >= 0 else "end"
            tip = f"{lbl} · {m_label}：原始变化 {raw_txt}（{'优于基线' if fav >= 0 else '劣于基线'}）"
            g.append(
                f'<g class="chart-tip-target" data-tip="{_esc(tip)}">'
                f'<text x="{x_l - 8:.1f}" y="{ry + 10.5:.1f}" text-anchor="end" font-size="9.6" fill="{_SLATE}">{_esc(m_label)}</text>'
                f'<rect x="{bx:.1f}" y="{ry + 2:.1f}" width="{max(2.0, bw):.1f}" height="10" rx="2" fill="{bcol}" opacity="0.88"/>'
                f'<text x="{tx:.1f}" y="{ry + 10.5:.1f}" text-anchor="{anchor}" font-size="9.2" font-weight="600" fill="{bcol}">{_esc(raw_txt)}</text>'
                "</g>"
            )
            ry += row_h
        parts.append(f'<g class="arm-item" data-arm-id="{_esc(aid)}" tabindex="0">{"".join(g)}</g>')
        y = ry + group_gap

    return _svg_wrap(
        w,
        h,
        f"{study.get('name') or study.get('study_id')} 相对基线增益发散图",
        "以 Control 臂为中轴 0%，吞吐与质量提升向右、延迟与显存降低也向右，退化向左；标签保留真实带符号变化百分比。",
        "".join(parts),
        css_class="chart-svg study-svg",
    )


def render_publication_dumbbell_svg(publications: Sequence[Mapping[str, Any]]) -> str:
    """Dumbbell slope chart with directional arrowheads and Chinese metric labels."""
    w = 740
    rows: list[tuple[str, str, float, float, float | None, str, str, str]] = []
    for p in publications:
        pub_id = str(p.get("campaign_id") or p.get("publication_id") or "")
        gate = str(p.get("technical_gate") or "INCONCLUSIVE").upper()
        for c in p.get("comparisons") or []:
            if not isinstance(c, Mapping):
                continue
            base = opt_float(c.get("baseline"))
            cand = opt_float(c.get("candidate"))
            dp = opt_float(c.get("delta_pct"))
            if base is None or cand is None:
                continue
            mcode = str(c.get("metric_code") or "")
            mlabel = _METRIC_LABELS.get(mcode, mcode)
            unit = str(c.get("unit") or "")
            scen = str(c.get("scenario_key") or "")
            rows.append((f"{pub_id} · {scen}", mlabel, base, cand, dp, unit, gate, str(c.get("reliability") or "")))

    if not rows:
        return _empty_svg(w, 150, "证据仓封板对比哑铃图", "本周期无 tuning-evidence-publication/v2 数值对比项")

    row_h = 54
    h = 56 + len(rows) * row_h
    x_l, x_r = 258.0, 596.0
    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(f'<circle cx="24" cy="20" r="5" fill="{_SURFACE}" stroke="{_SLATE}" stroke-width="2"/>')
    parts.append('<text x="34" y="24" font-size="11" fill="#334155">基线</text>')
    parts.append(f'<circle cx="84" cy="20" r="5" fill="{_COBALT}"/>')
    parts.append('<text x="94" y="24" font-size="11" fill="#334155">候选（通过）</text>')
    parts.append(f'<circle cx="192" cy="20" r="5" fill="{_AMBER}"/>')
    parts.append('<text x="202" y="24" font-size="11" fill="#334155">候选（预警）</text>')

    y = 46.0
    for title, mlabel, base, cand, dp, unit, gate, rel in rows:
        lo, hi, _ = _nice_ticks([base, cand], target=4, floor_zero=False, pad_frac=0.28)
        bx = _map_x(base, lo, hi, x_l, x_r)
        cx = _map_x(cand, lo, hi, x_l, x_r)
        col = _COBALT if gate == "PASS" else (_AMBER if gate == "WARN" else _CRIMSON)
        gate_cn = "通过" if gate == "PASS" else ("预警" if gate == "WARN" else ("未过" if gate == "FAIL" else gate))
        direction = 1.0 if cx >= bx else -1.0
        arrow_x = cx - direction * 7.0
        arrow_pts = f"{arrow_x:.1f},{y + 19:.1f} {arrow_x - direction * 6.0:.1f},{y + 14.5:.1f} {arrow_x - direction * 6.0:.1f},{y + 23.5:.1f}"
        dp_txt = f"{dp:+.1f}%" if dp is not None else "—"
        tip = f"{title} · {mlabel}：{base:.1f} → {cand:.1f} {unit}（{dp_txt} · {gate_cn}）"

        parts.append(f'<line x1="16" y1="{y + 40:.1f}" x2="{w - 16}" y2="{y + 40:.1f}" stroke="{_GRID}" stroke-width="0.8"/>')
        parts.append(
            f'<g class="chart-tip-target" data-tip="{_esc(tip)}" tabindex="0">'
            f'<text x="16" y="{y + 13:.1f}" font-size="10.5" font-weight="600" fill="{_INK}">{_esc(_truncate(title, 34))}</text>'
            f'<text x="16" y="{y + 28:.1f}" font-size="9.5" fill="{_MUTED}">{_esc(mlabel)}（{_esc(unit)}）· 置信 {_esc(rel or "—")}</text>'
            f'<line x1="{x_l}" y1="{y + 19:.1f}" x2="{x_r}" y2="{y + 19:.1f}" stroke="#E2E8F0" stroke-width="2" stroke-linecap="round"/>'
            f'<line x1="{bx:.1f}" y1="{y + 19:.1f}" x2="{arrow_x - direction * 2:.1f}" y2="{y + 19:.1f}" stroke="{col}" stroke-width="3" stroke-linecap="round"/>'
            f'<polygon points="{arrow_pts}" fill="{col}"/>'
            f'<circle cx="{bx:.1f}" cy="{y + 19:.1f}" r="5.2" fill="{_SURFACE}" stroke="{_SLATE}" stroke-width="2"/>'
            f'<circle cx="{cx:.1f}" cy="{y + 19:.1f}" r="5.8" fill="{col}" stroke="{_SURFACE}" stroke-width="1.2"/>'
            f'<text x="{bx:.1f}" y="{y + 8:.1f}" text-anchor="middle" font-size="9.5" fill="{_SLATE}">{base:.1f}</text>'
            f'<text x="{cx:.1f}" y="{y + 34:.1f}" text-anchor="middle" font-size="9.5" font-weight="600" fill="{col}">{cand:.1f}</text>'
            f'<rect x="{x_r + 14:.1f}" y="{y + 8:.1f}" width="72" height="22" rx="11" fill="{_BAND}"/>'
            f'<text x="{x_r + 50:.1f}" y="{y + 22.5:.1f}" text-anchor="middle" font-size="10.5" font-weight="700" fill="{col}">{_esc(dp_txt)}</text>'
            f'<text x="{w - 16}" y="{y + 22.5:.1f}" text-anchor="end" font-size="10" font-weight="600" fill="{col}">{_esc(gate_cn)}</text>'
            "</g>"
        )
        y += row_h

    return _svg_wrap(
        w,
        h,
        "证据仓封板基线与候选对比哑铃图",
        "带方向箭头连接基线与候选值，右侧胶囊展示变化百分比与门禁结论。",
        "".join(parts),
    )


def render_vendor_supply_svg(mirrors: Mapping[str, Any]) -> str:
    """Stacked online/offline card supply per vendor plus Agent version consistency strip."""
    w, h = 440, 214
    cs = mirrors.get("cluster_state") if isinstance(mirrors.get("cluster_state"), Mapping) else {}
    by_vendor = cs.get("by_vendor") if isinstance(cs.get("by_vendor"), list) else []
    vendors_seen = mirrors.get("vendors_seen") if isinstance(mirrors.get("vendors_seen"), Mapping) else {}
    versions = cs.get("agent_versions") if isinstance(cs.get("agent_versions"), Mapping) else {}
    comp = mirrors.get("compute_output") if isinstance(mirrors.get("compute_output"), Mapping) else {}

    scope_map = {"mirror_cluster_state": "全池口径", "observed_in_mirrors": "观测口径", "unavailable": "待接入"}
    scope_cn = scope_map.get(str(comp.get("pool_scope") or "unavailable"), "观测口径")
    total_nodes = opt_int(cs.get("node_count")) or opt_int(comp.get("observed_node_count")) or 0
    online_nodes = opt_int(cs.get("online_nodes"))
    total_cards = opt_int(cs.get("total_cards")) or opt_int(comp.get("observed_total_cards")) or 0

    if not by_vendor and not vendors_seen and total_nodes == 0:
        return _empty_svg(w, h, "异构算力供给与版本一致性", "暂无节点供给数据")

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(f'<text x="14" y="21" font-size="11.5" font-weight="600" fill="{_INK}">异构卡池在线率（{_esc(scope_cn)}）</text>')
    parts.append(
        f'<text x="14" y="38" font-size="10.2" fill="{_MUTED}">'
        f'节点 {online_nodes if online_nodes is not None else "—"}/{total_nodes} 在线 · 总卡 {total_cards} · '
        f'HBM {_fmt_num(opt_float(comp.get("pool_total_hbm_gib") or comp.get("observed_total_hbm_gib")), 0, " GiB")}</text>'
    )

    x_l, x_r = 82.0, 318.0
    y = 58.0
    if by_vendor:
        c_max = max(max(int(v.get("total_cards") or 0) for v in by_vendor), 1)
        for v in by_vendor:
            vn = str(v.get("vendor") or "unknown")
            tc = int(v.get("total_cards") or 0)
            oc = int(v.get("online_cards") or 0)
            off = max(0, tc - oc)
            on_w = (oc / c_max) * (x_r - x_l)
            off_w = (off / c_max) * (x_r - x_l)
            hbm_txt = _fmt_num(opt_float(v.get("total_hbm_gib")), 0, " GiB")
            tip = f"{vn}：在线 {oc}/{tc} 卡 · 节点 {v.get('online_nodes')}/{v.get('node_count')} · HBM {hbm_txt}"
            parts.append(
                f'<g class="chart-tip-target" data-tip="{_esc(tip)}" tabindex="0">'
                f'<text x="{x_l - 8}" y="{y + 13:.1f}" text-anchor="end" font-size="11" font-weight="600" fill="{_SLATE}">{_esc(vn)}</text>'
                f'<rect x="{x_l}" y="{y}" width="{x_r - x_l}" height="18" rx="3" fill="{_BAND}"/>'
                f'<rect x="{x_l}" y="{y}" width="{max(0.0, on_w):.1f}" height="18" rx="3" fill="{_TEAL}"/>'
                + (
                    f'<rect x="{x_l + on_w:.1f}" y="{y}" width="{max(3.0, off_w):.1f}" height="18" rx="2" fill="{_CRIMSON_SOFT}" stroke="{_CRIMSON}" stroke-width="0.9" stroke-dasharray="3 2"/>'
                    if off > 0
                    else ""
                )
                + f'<text x="{x_r + 8}" y="{y + 13:.1f}" font-size="10.2" font-weight="600" fill="{_CRIMSON if off > 0 else _INK}">{oc}/{tc} 卡</text>'
                f'<text x="{w - 14}" y="{y + 13:.1f}" text-anchor="end" font-size="9.5" fill="{_MUTED}">{_esc(hbm_txt)}</text>'
                "</g>"
            )
            y += 28.0
        parts.append(f'<rect x="{x_l}" y="{y - 2:.1f}" width="10" height="8" rx="1.5" fill="{_TEAL}"/>')
        parts.append(f'<text x="{x_l + 14}" y="{y + 5:.1f}" font-size="9.5" fill="{_MUTED}">在线卡</text>')
        parts.append(f'<rect x="{x_l + 60}" y="{y - 2:.1f}" width="10" height="8" rx="1.5" fill="{_CRIMSON_SOFT}" stroke="{_CRIMSON}" stroke-width="0.8"/>')
        parts.append(f'<text x="{x_l + 74}" y="{y + 5:.1f}" font-size="9.5" fill="{_MUTED}">离线损耗</text>')
    else:
        v_max = max(sum(opt_int(v) or 0 for v in vendors_seen.values()), 1)
        for vname, cnt_raw in sorted(vendors_seen.items()):
            cnt = opt_int(cnt_raw) or 0
            bw = (cnt / v_max) * (x_r - x_l)
            parts.append(
                f'<text x="{x_l - 8}" y="{y + 13:.1f}" text-anchor="end" font-size="11" fill="{_SLATE}">{_esc(vname)}</text>'
                f'<rect x="{x_l}" y="{y}" width="{x_r - x_l}" height="18" rx="3" fill="{_BAND}"/>'
                f'<rect x="{x_l}" y="{y}" width="{max(4.0, bw):.1f}" height="18" rx="3" fill="{_COBALT}"/>'
                f'<text x="{x_r + 8}" y="{y + 13:.1f}" font-size="10.2" font-weight="600" fill="{_INK}">{cnt} 节点</text>'
            )
            y += 28.0

    vy = max(y + 24.0, 152.0)
    drift = len(versions) > 1
    parts.append(
        f'<text x="14" y="{vy - 8:.1f}" font-size="11" font-weight="600" fill="{_AMBER if drift else _INK}">'
        f'Agent 版本一致性{"（存在版本漂移）" if drift else ""}</text>'
    )
    ver_total = sum(opt_int(v) or 0 for v in versions.values())
    if ver_total > 0:
        cx = 14.0
        bar_total_w = w - 28.0
        v_cols = [_TEAL, _AMBER, _CRIMSON, _COBALT]
        for idx, (ver, cnt_raw) in enumerate(sorted(versions.items(), reverse=True)):
            cnt = opt_int(cnt_raw) or 0
            seg_w = (cnt / ver_total) * bar_total_w
            col = v_cols[idx % len(v_cols)]
            parts.append(
                f'<g class="chart-tip-target" data-tip="{_esc(f"Agent v{ver}: {cnt}/{ver_total} 节点")}">'
                f'<rect x="{cx:.1f}" y="{vy}" width="{max(4.0, seg_w - 1.5):.1f}" height="20" rx="3" fill="{col}"/>'
                + (
                    f'<text x="{cx + seg_w / 2:.1f}" y="{vy + 13.5:.1f}" text-anchor="middle" font-size="10" fill="{_SURFACE}" font-weight="600">{_esc(ver)} ({cnt})</text>'
                    if seg_w >= 48
                    else ""
                )
                + "</g>"
            )
            cx += seg_w
        legend = " · ".join(f"v{ver}: {cnt}" for ver, cnt in sorted(versions.items(), reverse=True))
        parts.append(f'<text x="14" y="{vy + 35:.1f}" font-size="10" fill="{_MUTED}">{_esc(legend)}</text>')
    else:
        parts.append(f'<text x="14" y="{vy + 14:.1f}" font-size="10.2" fill="{_MUTED}">暂无 Agent 版本字段</text>')

    return _svg_wrap(
        w,
        h,
        "异构算力供给与 Agent 版本一致性",
        "按厂商展示在线与离线卡数对比，以及集群 Agent 版本一致性分布。",
        "".join(parts),
    )


def render_instance_efficiency_svg(mirrors: Mapping[str, Any]) -> str:
    """Exclusive-only per-GPU output vs Goodput bars with conversion rate & HBM/KV bullet gauges."""
    w = 660
    im = mirrors.get("instance_metrics") if isinstance(mirrors.get("instance_metrics"), Mapping) else {}
    rows = im.get("instances") if isinstance(im.get("instances"), list) else []
    excl = [r for r in rows if str(r.get("card_ownership") or "").lower() == "exclusive"]
    excluded = [r for r in rows if str(r.get("card_ownership") or "").lower() != "exclusive"]
    if not excl:
        msg = "暂无 card_ownership=exclusive 独占实例数据"
        if excluded:
            msg += f"（已隔离 {len(excluded)} 个共享卡实例）"
        return _empty_svg(w, 150, "独占实例单卡产出与显存水位", msg)

    row_h = 48
    extra_h = 26 if excluded else 0
    h = 58 + len(excl) * row_h + extra_h
    x_l, x_m, x_g_l, x_g_r = 166.0, 418.0, 444.0, 628.0
    max_t = max(
        [
            v
            for r in excl
            for v in (opt_float(r.get("output_tok_s_per_gpu_avg")), opt_float(r.get("goodput_tok_s_per_gpu_avg")))
            if v is not None
        ]
        or [100.0]
    )
    max_t = max(max_t * 1.24, 10.0)

    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append('<text x="14" y="21" font-size="10.2" font-weight="600" fill="#475569">独占实例 / 模型</text>')
    parts.append('<text x="166" y="21" font-size="10.2" font-weight="600" fill="#475569">输出吞吐 vs Goodput (tok/s/card)</text>')
    parts.append('<text x="444" y="21" font-size="10.2" font-weight="600" fill="#475569">HBM / KV 水位（红线 95%）</text>')
    parts.append(f'<line x1="14" y1="30" x2="{w - 14}" y2="30" stroke="{_GRID}" stroke-width="1"/>')

    y = 40.0
    for r in excl:
        iid = str(r.get("instance_id") or "")
        model = _truncate(str(r.get("model") or r.get("service_name") or ""), 22)
        eng = str(r.get("engine") or "")
        cc = opt_int(r.get("card_count")) or 0
        out_v = opt_float(r.get("output_tok_s_per_gpu_avg"))
        gp_v = opt_float(r.get("goodput_tok_s_per_gpu_avg"))
        conv = (gp_v / out_v * 100.0) if (out_v and gp_v and out_v > 0) else None
        ha = opt_float(r.get("hbm_pct_avg"))
        hp = opt_float(r.get("hbm_pct_peak"))
        kv = opt_float(r.get("kv_cache_pct_peak"))
        tip_bits = [f"{iid} ({cc}卡 · {eng} · {model})"]
        if out_v is not None:
            tip_bits.append(f"输出 {out_v:.1f} tok/s/card")
        if gp_v is not None:
            tip_bits.append(f"Goodput {gp_v:.1f}")
        if conv is not None:
            tip_bits.append(f"转化 {conv:.1f}%")
        if ha is not None and hp is not None:
            tip_bits.append(f"HBM {ha:.1f}/{hp:.1f}%")
        if kv is not None:
            tip_bits.append(f"KV 峰 {kv:.1f}%")

        g_row: list[str] = [
            f'<line x1="14" y1="{y + 39:.1f}" x2="{w - 14}" y2="{y + 39:.1f}" stroke="{_GRID}" stroke-width="0.7"/>',
            f'<text x="14" y="{y + 13:.1f}" font-size="10.5" font-weight="600" fill="{_INK}">{_esc(iid)} ({cc}卡 · {_esc(eng)})</text>',
            f'<text x="14" y="{y + 28:.1f}" font-size="9.5" fill="{_MUTED}">{_esc(model)}</text>',
        ]
        if out_v is not None:
            bw = (out_v / max_t) * (x_m - x_l - 64)
            g_row.append(
                f'<rect x="{x_l}" y="{y + 3:.1f}" width="{max(2.0, bw):.1f}" height="10" rx="2" fill="{_SKY}"/>'
                f'<text x="{x_l + bw + 5:.1f}" y="{y + 11.5:.1f}" font-size="9.5" fill="{_SKY}" font-weight="600">{out_v:.1f}</text>'
            )
        if gp_v is not None:
            bw = (gp_v / max_t) * (x_m - x_l - 64)
            conv_lbl = f" ({conv:.0f}%)" if conv is not None else ""
            g_row.append(
                f'<rect x="{x_l}" y="{y + 16:.1f}" width="{max(2.0, bw):.1f}" height="10" rx="2" fill="{_COBALT}"/>'
                f'<text x="{x_l + bw + 5:.1f}" y="{y + 24.5:.1f}" font-size="9.5" fill="{_COBALT}" font-weight="600">{gp_v:.1f}{conv_lbl}</text>'
            )
        g_row.append(f'<rect x="{x_g_l}" y="{y + 10:.1f}" width="{x_g_r - x_g_l}" height="12" rx="3" fill="{_BAND}"/>')
        x95 = _map_x(95.0, 0.0, 100.0, x_g_l, x_g_r)
        g_row.append(f'<line x1="{x95:.1f}" y1="{y + 7:.1f}" x2="{x95:.1f}" y2="{y + 25:.1f}" stroke="{_CRIMSON}" stroke-width="1" stroke-dasharray="2 2"/>')
        if ha is not None and hp is not None:
            xa = _map_x(max(0.0, min(100.0, ha)), 0.0, 100.0, x_g_l, x_g_r)
            xp = _map_x(max(0.0, min(100.0, hp)), 0.0, 100.0, x_g_l, x_g_r)
            g_row.append(f'<rect x="{x_g_l}" y="{y + 11:.1f}" width="{max(2.0, xa - x_g_l):.1f}" height="10" rx="2" fill="#FDE68A"/>')
            g_row.append(f'<rect x="{xa:.1f}" y="{y + 11:.1f}" width="{max(2.0, xp - xa):.1f}" height="10" rx="2" fill="{_AMBER}"/>')
            g_row.append(f'<text x="{x_g_r}" y="{y + 34:.1f}" text-anchor="end" font-size="9" fill="{_AMBER}">HBM {ha:.0f}/{hp:.0f}%</text>')
        if kv is not None:
            xk = _map_x(max(0.0, min(100.0, kv)), 0.0, 100.0, x_g_l, x_g_r)
            g_row.append(f'<line x1="{xk:.1f}" y1="{y + 7:.1f}" x2="{xk:.1f}" y2="{y + 25:.1f}" stroke="{_TEAL}" stroke-width="2.2"/>')
            g_row.append(f'<text x="{x_g_l}" y="{y + 34:.1f}" font-size="9" fill="{_TEAL}">KV {kv:.0f}%</text>')
        parts.append(f'<g class="chart-tip-target" data-tip="{_esc(" · ".join(tip_bits))}" tabindex="0">{"".join(g_row)}</g>')
        y += row_h

    if excluded:
        ex_names = ", ".join(str(r.get("instance_id") or "?") for r in excluded[:5])
        parts.append(
            f'<rect x="14" y="{y + 4:.1f}" width="{w - 28}" height="20" rx="4" fill="{_BAND}"/>'
            f'<text x="22" y="{y + 17.5:.1f}" font-size="9.5" fill="{_MUTED}">'
            f'已按独占口径隔离 {len(excluded)} 个共享卡实例（{_esc(ex_names)}），不计入单卡均值与峰值</text>'
        )

    return _svg_wrap(
        w,
        h,
        "独占实例单卡产出与显存 KV 水位图",
        "仅绘制 card_ownership=exclusive 的实例，并排显示单卡输出吞吐、Goodput、转化率、HBM 均值至峰值与 KV 峰值。",
        "".join(parts),
    )


def _heat_color(pct: float | None, warn: float, crit: float, *, invert: bool = False) -> str:
    if pct is None:
        return _BAND
    if invert:
        if pct < crit:
            return _CRIMSON_SOFT
        if pct < warn:
            return _AMBER_SOFT
        return _TEAL_SOFT
    if pct >= crit:
        return _CRIMSON_SOFT
    if pct >= warn:
        return _AMBER_SOFT
    return _TEAL_SOFT


def render_node_rollup_heatmap_svg(mirrors: Mapping[str, Any]) -> str:
    """Node x Metric telemetry pressure matrix with legend and cache hit column."""
    w = 660
    rollup = mirrors.get("telemetry_rollup") if isinstance(mirrors.get("telemetry_rollup"), Mapping) else {}
    nodes = rollup.get("nodes") if isinstance(rollup.get("nodes"), list) else []
    if not nodes:
        return _empty_svg(w, 130, "节点级遥测压力热力矩阵", "镜像中未包含时间窗口内的 node_telemetry_rollup 桶")

    cols = [
        ("HBM 均值", "hbm_peak_pct_avg", "%", 80.0, 92.0, False, 1.0),
        ("HBM 峰值", "hbm_peak_pct_max", "%", 85.0, 94.0, False, 1.0),
        ("卡利用率", "card_util_avg_pct_avg", "%", 85.0, 96.0, False, 1.0),
        ("KV 峰值", "kv_cache_pct_max", "%", 75.0, 90.0, False, 1.0),
        ("缓存命中", "cache_hit_rate_avg", "%", 65.0, 45.0, True, 100.0),
        ("队列峰值", "queue_depth_max", "", 15.0, 30.0, False, 1.0),
        ("retracted", "retracted_delta_total", "", 1.0, 4.0, False, 1.0),
    ]
    x_l = 108.0
    cw = (w - x_l - 16.0) / len(cols)
    rh = 32
    h = 66 + len(nodes) * rh
    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(
        f'<text x="14" y="21" font-size="11.5" font-weight="600" fill="{_INK}">节点压力矩阵（粒度 {_esc(rollup.get("granularity") or "—")}）</text>'
    )
    # Color key legend
    for lx, col, lbl in ((494, _TEAL_SOFT, "正常"), (544, _AMBER_SOFT, "关注"), (594, _CRIMSON_SOFT, "告警")):
        parts.append(f'<rect x="{lx}" y="11" width="12" height="10" rx="2" fill="{col}" stroke="#CBD5E1" stroke-width="0.6"/>')
        parts.append(f'<text x="{lx + 16}" y="20" font-size="9.5" fill="{_MUTED}">{lbl}</text>')

    for j, (label, _, _, _, _, _, _) in enumerate(cols):
        cx = x_l + j * cw + cw / 2
        parts.append(f'<text x="{cx:.1f}" y="44" text-anchor="middle" font-size="9.8" font-weight="600" fill="{_SLATE}">{_esc(label)}</text>')

    y = 52
    for n in nodes:
        nid = _truncate(str(n.get("node_id") or ""), 13)
        parts.append(f'<text x="14" y="{y + 20}" font-size="10.5" font-weight="600" fill="{_INK}">{_esc(nid)}</text>')
        for j, (label, key, unit, warn, crit, inv, scale) in enumerate(cols):
            raw = opt_float(n.get(key))
            val = raw * scale if raw is not None else None
            bg = _heat_color(val, warn, crit, invert=inv)
            fg = _INK if val is not None else _MUTED
            txt = _fmt_num(val, 0 if unit == "" else 1, unit)
            tip = f"{nid} · {label}：{txt}"
            parts.append(
                f'<g class="chart-tip-target" data-tip="{_esc(tip)}" tabindex="0">'
                f'<rect x="{x_l + j * cw + 2:.1f}" y="{y + 2}" width="{cw - 4:.1f}" height="{rh - 4}" rx="4" fill="{bg}"/>'
                f'<text x="{x_l + j * cw + cw / 2:.1f}" y="{y + 20}" text-anchor="middle" font-size="10" font-weight="600" fill="{fg}">{_esc(txt)}</text>'
                "</g>"
            )
        y += rh

    return _svg_wrap(
        w,
        h,
        "节点级遥测压力热力矩阵",
        "按节点展示 HBM 均值/峰值、卡利用率、KV 峰值、缓存命中、队列峰值与 retracted 增量。",
        "".join(parts),
    )


def render_health_and_errors_svg(mirrors: Mapping[str, Any]) -> str:
    """Proportional Run status bar + Chinese anomaly bars + ErrorEnvelope & event severity strip."""
    w, h = 440, 214
    status = mirrors.get("status_counts") if isinstance(mirrors.get("status_counts"), Mapping) else {}
    qa = mirrors.get("quality_anomaly_counts") if isinstance(mirrors.get("quality_anomaly_counts"), Mapping) else {}
    top_err = mirrors.get("top_error_codes") if isinstance(mirrors.get("top_error_codes"), list) else []
    layers = mirrors.get("error_layer_counts") if isinstance(mirrors.get("error_layer_counts"), Mapping) else {}
    cs = mirrors.get("cluster_state") if isinstance(mirrors.get("cluster_state"), Mapping) else {}
    ev_sev = cs.get("observability_events_by_severity") if isinstance(cs.get("observability_events_by_severity"), Mapping) else {}
    total_runs = opt_int(mirrors.get("run_count")) or 0
    succ = opt_float(mirrors.get("success_rate"))
    if total_runs == 0 and not top_err:
        return _empty_svg(w, h, "运行健康度与异常分布", "暂无 Run 执行或异常数据")

    succ_head = f"达成率 {succ * 100:.1f}% · " if succ is not None else ""
    parts: list[str] = [f'<rect x="0" y="0" width="{w}" height="{h}" fill="{_SURFACE}"/>']
    parts.append(f'<text x="14" y="21" font-size="11.5" font-weight="600" fill="{_INK}">执行状态（{_esc(succ_head)}共 {total_runs} 条）</text>')
    st_palette = (("COMPLETED", _TEAL, "完成"), ("SUCCEEDED", _TEAL, "完成"), ("RUNNING", _COBALT, "运行"), ("FAILED", _CRIMSON, "失败"), ("ABORTED", _AMBER, "中止"))
    bar_w = w - 28.0
    cx = 14.0
    st_total = max(sum(opt_int(v) or 0 for v in status.values()), 1)
    for skey, col, cn in st_palette:
        cnt = opt_int(status.get(skey)) or 0
        if cnt <= 0:
            continue
        sw = (cnt / st_total) * bar_w
        parts.append(
            f'<g class="chart-tip-target" data-tip="{_esc(f"{cn} ({skey}): {cnt}/{st_total} 条")}">'
            f'<rect x="{cx:.1f}" y="29" width="{max(4.0, sw - 1.5):.1f}" height="20" rx="3" fill="{col}"/>'
            + (
                f'<text x="{cx + sw / 2:.1f}" y="42.5" text-anchor="middle" font-size="9.8" fill="{_SURFACE}" font-weight="600">{cn} {cnt}</text>'
                if sw >= 48
                else ""
            )
            + "</g>"
        )
        cx += sw

    ev_line = f"告警事件：严重 {opt_int(ev_sev.get('critical')) or 0} / 预警 {opt_int(ev_sev.get('warn')) or 0} / 提示 {opt_int(ev_sev.get('info')) or 0}"
    parts.append(f'<text x="14" y="72" font-size="10.8" font-weight="600" fill="{_INK}">质量异常计数</text>')
    parts.append(f'<text x="{w - 14}" y="72" text-anchor="end" font-size="9.3" fill="{_MUTED}">{_esc(ev_line)}</text>')
    qa_items = [
        ("空响应", opt_int(qa.get("empty_content_count")) or 0),
        ("标签泄露", opt_int(qa.get("tag_leak_count")) or 0),
        ("长度截断", opt_int(qa.get("finish_length_count")) or 0),
        ("首字 > 120s", opt_int(qa.get("ttft_gt_120s_count")) or 0),
    ]
    q_max = max(max(v for _, v in qa_items), 1)
    y = 82.0
    for lbl, val in qa_items:
        bw = (val / q_max) * 204.0 if val > 0 else 0.0
        parts.append(
            f'<g class="chart-tip-target" data-tip="{_esc(f"{lbl}: {val} 次")}">'
            f'<text x="86" y="{y + 11:.1f}" text-anchor="end" font-size="10" fill="{_SLATE}">{_esc(lbl)}</text>'
            f'<rect x="94" y="{y + 1:.1f}" width="204" height="11" rx="2" fill="{_BAND}"/>'
            f'<rect x="94" y="{y + 1:.1f}" width="{bw:.1f}" height="11" rx="2" fill="{_AMBER if val > 0 else _BAND}"/>'
            f'<text x="306" y="{y + 11:.1f}" font-size="10" font-weight="600" fill="{_INK}">{val}</text>'
            "</g>"
        )
        y += 18.0

    ey = 166.0
    parts.append(f'<text x="14" y="{ey}" font-size="10.8" font-weight="600" fill="{_INK}">Top 错误归因</text>')
    if top_err:
        err_txt = " · ".join(f"{e.get('code')} ({e.get('count')})" for e in top_err[:4] if isinstance(e, Mapping))
        layer_txt = " / ".join(f"{k}:{v}" for k, v in sorted(layers.items()))
        tip = f"错误码：{err_txt} · 所在分层：{layer_txt}"
        parts.append(
            f'<g class="chart-tip-target" data-tip="{_esc(tip)}" tabindex="0">'
            f'<rect x="14" y="{ey + 8}" width="{w - 28}" height="24" rx="4" fill="{_CRIMSON_SOFT}"/>'
            f'<text x="22" y="{ey + 24}" font-size="10" font-weight="600" fill="{_CRIMSON}">{_esc(err_txt)}   [{_esc(layer_txt)}]</text>'
            "</g>"
        )
    else:
        parts.append(f'<text x="14" y="{ey + 22}" font-size="10" fill="{_TEAL}">本周无 ErrorEnvelope 失败记录</text>')

    return _svg_wrap(
        w,
        h,
        "运行健康度与异常分布图",
        "展示 Run 状态占比、四类质量异常计数、告警等级与 Top ErrorEnvelope 错误归因。",
        "".join(parts),
    )
