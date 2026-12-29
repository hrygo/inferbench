#!/usr/bin/env python3
"""
InferBench 16:9 Cinema-Grade Technical Promo Renderer (1920x1080 @ 30fps, 4x SSAA).
Natively adapted from InferBench's 3-Tier Design Token System (tokens.css) with
classic LLM mathematical formulas as the visual leitmotif and real InferBench
8-view Web Console fidelity.

Renders:
  - inferbench-promo-cover-16x9.png  (Official single-focal-point cover)
  - clips/hf/S00_cover_1080p.mp4     (0.40s cover lead-in dissolve)
  - clips/hf/S01_math_bottleneck_1080p.mp4  (15.0s)
  - clips/hf/S02_brand_reveal_1080p.mp4     (7.6s)
  - clips/hf/S03_topology_live_1080p.mp4    (11.8s)
  - clips/hf/S04_compose_safety_1080p.mp4   (13.2s)
  - clips/hf/S05_abn_pareto_1080p.mp4       (13.0s)
  - clips/hf/S06_agent_airgap_1080p.mp4     (13.0s)
  - clips/hf/S07_outro_horizon_1080p.mp4    (9.0s)
"""
from __future__ import annotations

import math
import os
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

KIT_DIR = Path(__file__).resolve().parent
REPO_ROOT = KIT_DIR.parents[1]
OUT_DIR = REPO_ROOT / "output" / "inferbench-promo-16x9"
CLIPS_DIR = OUT_DIR / "clips" / "hf"
CLIPS_DIR.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, str(KIT_DIR))
from promo_kit.engine import (  # noqa: E402
    FPS,
    H,
    W,
    ease_in_out_cubic,
    ease_out_cubic,
    ease_out_quint,
    f_bold,
    f_med,
    f_mono,
    f_reg,
    finish_encoder,
    lerp,
    render_cover_leadin,
    start_encoder,
)

# --- InferBench Native 3-Tier Palette ---
NAVY_950 = (6, 11, 22)
NAVY_900 = (9, 14, 26)
NAVY_850 = (10, 21, 44)
NAVY_800 = (15, 33, 68)
SLATE_50 = (244, 248, 252)
SLATE_75 = (238, 244, 251)
SLATE_100 = (229, 237, 246)
SLATE_200 = (215, 227, 240)
SLATE_400 = (148, 163, 184)
SLATE_500 = (100, 116, 139)
SLATE_600 = (78, 96, 122)
SLATE_700 = (51, 75, 105)
INK_950 = (11, 31, 58)

BLUE_400 = (96, 165, 250)
BLUE_500 = (59, 130, 246)
BLUE_600 = (37, 99, 235)
BLUE_700 = (29, 78, 216)
CYAN_300 = (125, 211, 252)
CYAN_400 = (56, 189, 248)
CYAN_600 = (2, 132, 199)
CYAN_NEON = (0, 210, 254)

EMERALD_400 = (52, 211, 153)
EMERALD_500 = (16, 185, 129)
EMERALD_700 = (4, 120, 87)
AMBER_400 = (251, 191, 36)
AMBER_600 = (217, 119, 6)
RED_400 = (248, 113, 113)
RED_600 = (220, 38, 38)
WHITE = (255, 255, 255)

_MATH_FONT_CACHE: dict[tuple[bool, int], ImageFont.FreeTypeFont] = {}


def f_math(size: int, italic: bool = True) -> ImageFont.FreeTypeFont:
    key = (italic, size)
    if key not in _MATH_FONT_CACHE:
        candidates = (
            [
                "/System/Library/Fonts/Supplemental/Georgia Italic.ttf",
                "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf",
                "/System/Library/Fonts/Times.ttc",
            ]
            if italic
            else [
                "/System/Library/Fonts/Supplemental/Georgia.ttf",
                "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
                "/System/Library/Fonts/Times.ttc",
            ]
        )
        loaded = None
        for p in candidates:
            if os.path.exists(p):
                try:
                    loaded = ImageFont.truetype(p, size)
                    break
                except OSError:
                    pass
        _MATH_FONT_CACHE[key] = loaded or f_med(size)
    return _MATH_FONT_CACHE[key]


def safe_mono(text: str, size: int) -> ImageFont.FreeTypeFont:
    """Zero CJK tofu guard: route any non-ASCII line to PingFang SC."""
    return f_mono(size) if text.isascii() else f_med(size)


def draw_rrect_4x(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    radius: int,
    fill: tuple[int, int, int, int] | None = None,
    outline: tuple[int, int, int, int] | None = None,
    width: int = 1,
) -> None:
    """4x supersampled anti-aliased rounded rectangle (zero corner jaggies)."""
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    bw, bh = max(2, x1 - x0), max(2, y1 - y0)
    ss = 4
    pad = 4
    hi = Image.new("RGBA", ((bw + pad * 2) * ss, (bh + pad * 2) * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(hi, "RGBA")
    d.rounded_rectangle(
        (pad * ss, pad * ss, (pad + bw) * ss, (pad + bh) * ss),
        radius=radius * ss,
        fill=fill,
        outline=outline,
        width=max(1, width * ss),
    )
    lo = hi.resize((bw + pad * 2, bh + pad * 2), Image.Resampling.LANCZOS)
    canvas.alpha_composite(lo, (x0 - pad, y0 - pad))


def draw_brand_emblem(size: int) -> Image.Image:
    """4x SSAA native InferBench Inference Pulse Prism emblem (ic-brand)."""
    ss = 4
    S = size * ss
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    # Gradient background
    yy, xx = np.mgrid[0:S, 0:S].astype(np.float32) / float(S)
    t = np.clip(0.55 * xx + 0.45 * yy, 0.0, 1.0)
    r = (10 * (1 - t) + 29 * t * (1 - t) * 2 + 2 * t).clip(0, 255)
    g = (36 * (1 - t) + 78 * t * (1 - t) * 2 + 132 * t).clip(0, 255)
    b = (99 * (1 - t) + 216 * t * (1 - t) * 2 + 199 * t).clip(0, 255)
    # Top-left sheen
    dist2 = (xx - 0.24) ** 2 + (yy - 0.18) ** 2
    sheen = np.exp(-dist2 / 0.14) * 58.0
    arr = np.zeros((S, S, 4), dtype=np.uint8)
    arr[:, :, 0] = np.clip(r + sheen, 0, 255).astype(np.uint8)
    arr[:, :, 1] = np.clip(g + sheen, 0, 255).astype(np.uint8)
    arr[:, :, 2] = np.clip(b + sheen, 0, 255).astype(np.uint8)
    arr[:, :, 3] = 255
    grad = Image.fromarray(arr, mode="RGBA")

    mask = Image.new("L", (S, S), 0)
    md = ImageDraw.Draw(mask)
    rad = int(round(S * 8.5 / 32.0))
    m = int(round(S / 32.0))
    md.rounded_rectangle((m, m, S - m, S - m), radius=rad, fill=255)
    grad.putalpha(mask)
    img.alpha_composite(grad)

    d = ImageDraw.Draw(img, "RGBA")
    # Rim highlight
    d.rounded_rectangle(
        (m + 2, m + 2, S - m - 2, S - m - 2),
        radius=max(2, rad - 2),
        outline=(255, 255, 255, 76),
        width=max(2, int(S * 0.9 / 32.0)),
    )
    # Three inference pulse bars
    def sc(v: float) -> int:
        return int(round(v * S / 32.0))

    bars = [
        (7.2, 16.8, 3.8, 7.8, 125),
        (14.1, 12.6, 3.8, 12.0, 204),
        (21.0, 8.4, 3.8, 16.2, 255),
    ]
    for bx, by, bw, bh, alpha in bars:
        d.rounded_rectangle(
            (sc(bx), sc(by), sc(bx + bw), sc(by + bh)),
            radius=sc(1.9),
            fill=(255, 255, 255, alpha),
        )
    # Pulse curve
    pts = []
    for k in range(24):
        u = k / 23.0
        px = 6.8 + (22.9 - 6.8) * u
        py = 14.3 - 7.0 * (u ** 1.15) - 1.1 * math.sin(u * math.pi)
        pts.append((sc(px), sc(py)))
    d.line(pts, fill=(125, 211, 252, 245), width=max(3, sc(1.65)), joint="curve")
    # Beacon glow
    cx, cy = sc(22.9), sc(7.3)
    d.ellipse((cx - sc(4.0), cy - sc(4.0), cx + sc(4.0), cy + sc(4.0)), fill=(125, 211, 252, 72))
    d.ellipse((cx - sc(2.2), cy - sc(2.2), cx + sc(2.2), cy + sc(2.2)), fill=(56, 189, 248, 200))
    d.ellipse((cx - sc(1.25), cy - sc(1.25), cx + sc(1.25), cy + sc(1.25)), fill=(255, 255, 255, 255))

    return img.resize((size, size), Image.Resampling.LANCZOS)


# Cached backgrounds (computed once at startup -> ultra fast rendering)
def make_dark_cinema_bg() -> Image.Image:
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    xn, yn = xx / W, yy / H
    # Base deep space navy diagonal gradient
    diag = np.clip(0.55 * xn + 0.45 * yn, 0.0, 1.0)
    r = 6.0 + 7.0 * diag
    g = 11.0 + 18.0 * diag
    b = 22.0 + 36.0 * diag
    # Radial cobalt & cyan studio blooms
    g1 = np.exp(-(((xn - 0.78) / 0.36) ** 2 + ((yn - 0.18) / 0.42) ** 2))
    g2 = np.exp(-(((xn - 0.18) / 0.34) ** 2 + ((yn - 0.82) / 0.40) ** 2))
    r += g1 * 22.0 + g2 * 2.0
    g += g1 * 52.0 + g2 * 48.0
    b += g1 * 126.0 + g2 * 76.0
    arr = np.stack([r, g, b, np.full_like(r, 255.0)], axis=-1).clip(0, 255).astype(np.uint8)
    bg = Image.fromarray(arr, mode="RGBA")

    # Orthogonal blueprint coordinate grid
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov, "RGBA")
    for x in range(0, W, 64):
        d.line([(x, 0), (x, H)], fill=(125, 211, 252, 13), width=1)
    for y in range(0, H, 64):
        d.line([(0, y), (W, y)], fill=(125, 211, 252, 13), width=1)
    # Faint orbital arcs (echoing InferBench login & overview banners)
    d.ellipse((1180, -180, 1980, 620), outline=(56, 189, 248, 22), width=1)
    d.ellipse((1060, -300, 2100, 740), outline=(56, 189, 248, 14), width=1)
    bg.alpha_composite(ov)
    return bg


def make_light_studio_bg() -> Image.Image:
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    xn, yn = xx / W, yy / H
    r = np.full_like(xn, 242.0)
    g = np.full_like(xn, 247.0)
    b = np.full_like(xn, 253.0)
    g1 = np.exp(-(((xn - 0.22) / 0.38) ** 2 + ((yn - 0.15) / 0.40) ** 2))
    g2 = np.exp(-(((xn - 0.85) / 0.36) ** 2 + ((yn - 0.85) / 0.40) ** 2))
    r -= g1 * 12.0 + g2 * 10.0
    g -= g1 * 5.0 + g2 * 2.0
    b += g1 * 2.0 + g2 * 2.0
    arr = np.stack([r, g, b, np.full_like(r, 255.0)], axis=-1).clip(0, 255).astype(np.uint8)
    bg = Image.fromarray(arr, mode="RGBA")
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov, "RGBA")
    for x in range(0, W, 64):
        d.line([(x, 0), (x, H)], fill=(15, 33, 68, 10), width=1)
    for y in range(0, H, 64):
        d.line([(0, y), (W, y)], fill=(15, 33, 68, 10), width=1)
    bg.alpha_composite(ov)
    return bg


DARK_BG = make_dark_cinema_bg()
LIGHT_BG = make_light_studio_bg()
EMBLEM_112 = draw_brand_emblem(112)
EMBLEM_92 = draw_brand_emblem(92)
EMBLEM_32 = draw_brand_emblem(32)


def draw_formula_watermarks(canvas: Image.Image, alpha_scale: float = 1.0, drift_x: float = 0.0) -> None:
    """Engraved classic LLM inference formulas (authentic to InferBench web_ui/index.html)."""
    ov = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov, "RGBA")
    a_main = int(round(46 * alpha_scale))
    a_sub = int(round(32 * alpha_scale))
    if a_main <= 0:
        return
    formulas = [
        (96 + drift_x * 0.4, 82, "Attention(Q, K, V) = softmax( QK^T / √d_k ) V", 30, a_main),
        (1260 - drift_x * 0.3, 106, "P_eff = min( P_peak ,  I · BW_HBM )", 26, a_sub),
        (1140 + drift_x * 0.5, 830, "T_total = TTFT + (N_out − 1) · TPOT", 28, a_main),
        (110 - drift_x * 0.4, 845, "Goodput = Σ I(SLO) · N_tok / (T · N_GPU)", 26, a_sub),
        (1460 + drift_x * 0.25, 480, "L = λ · W", 32, a_sub),
        (120 + drift_x * 0.2, 460, "P(x) = ∏ P(x_t | x_<t)", 26, a_sub),
    ]
    for fx, fy, txt, sz, al in formulas:
        d.text((int(fx), int(fy)), txt, font=f_math(sz, italic=True), fill=(186, 230, 253, al))
    canvas.alpha_composite(ov)


def draw_centered_text(
    d: ImageDraw.ImageDraw,
    cx: float,
    y: float,
    text: str,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int, int],
) -> None:
    bb = d.textbbox((0, 0), text, font=font)
    tw = bb[2] - bb[0]
    d.text((cx - tw / 2.0 - bb[0], y), text, font=font, fill=fill)


def draw_cursor(canvas: Image.Image, x: float, y: float, alpha: float = 1.0) -> None:
    if alpha <= 0.01:
        return
    ov = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov, "RGBA")
    pts = [(8, 6), (8, 42), (18, 32), (25, 47), (31, 44), (24, 30), (38, 30)]
    d.polygon([(px + 2, py + 3) for px, py in pts], fill=(2, 6, 23, int(110 * alpha)))
    d.polygon(pts, fill=(11, 31, 58, int(255 * alpha)), outline=(255, 255, 255, int(255 * alpha)))
    canvas.alpha_composite(ov, (int(x - 8), int(y - 6)))


def draw_console_shell(canvas: Image.Image, active_nav: str, crumb: str, subtitle: str) -> tuple[int, int, int, int]:
    """Draw authentic InferBench 8-view Web Console shell; return main stage rect (x0, y0, x1, y1)."""
    sx0, sy0, sx1, sy1 = 82, 34, 1838, 948
    # Soft outer shadow
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh, "RGBA")
    sd.rounded_rectangle((sx0, sy0 + 14, sx1, sy1 + 14), radius=20, fill=(11, 31, 58, 42))
    sh = sh.filter(ImageFilter.GaussianBlur(18))
    canvas.alpha_composite(sh)

    # Window card
    draw_rrect_4x(canvas, (sx0, sy0, sx1, sy1), 20, fill=(255, 255, 255, 252), outline=(11, 31, 58, 28), width=1)
    # Topbar
    draw_rrect_4x(canvas, (sx0 + 1, sy0 + 1, sx1 - 1, sy0 + 56), 18, fill=(244, 248, 252, 255))
    d = ImageDraw.Draw(canvas, "RGBA")
    d.line([(sx0 + 1, sy0 + 56), (sx1 - 1, sy0 + 56)], fill=(215, 227, 240, 220), width=1)

    # Traffic lights + Brand lockup + Crumb
    for idx, col in enumerate([(255, 95, 86, 255), (255, 189, 46, 255), (39, 201, 63, 255)]):
        cx = sx0 + 24 + idx * 20
        d.ellipse((cx - 6, sy0 + 22, cx + 6, sy0 + 34), fill=col)
    canvas.alpha_composite(EMBLEM_32, (sx0 + 92, sy0 + 12))
    d = ImageDraw.Draw(canvas, "RGBA")
    d.text((sx0 + 132, sy0 + 16), "InferBench", font=f_bold(19), fill=(*INK_950, 255))
    d.text((sx0 + 250, sy0 + 18), f"/  {crumb}", font=f_med(16), fill=(*SLATE_600, 255))

    # Top-right live status pill
    draw_rrect_4x(canvas, (sx1 - 242, sy0 + 13, sx1 - 24, sy0 + 43), 15, fill=(236, 253, 245, 255), outline=(5, 150, 105, 72), width=1)
    d = ImageDraw.Draw(canvas, "RGBA")
    d.ellipse((sx1 - 226, sy0 + 24, sx1 - 218, sy0 + 32), fill=(*EMERALD_500, 255))
    d.text((sx1 - 210, sy0 + 18), "控制面在线 · 8 节点 64 卡", font=f_med(13), fill=(*EMERALD_700, 255))

    # Left sidebar (236px)
    sb_x1 = sx0 + 236
    d.rectangle((sx0 + 1, sy0 + 57, sb_x1, sy1 - 1), fill=(238, 244, 251, 255))
    d.line([(sb_x1, sy0 + 57), (sb_x1, sy1 - 1)], fill=(215, 227, 240, 220), width=1)

    nav_items = [
        ("group", "核心态势"),
        ("overview", "总览"),
        ("group", "实验评测"),
        ("compose", "单次压测"),
        ("studies", "A/B/N 对照"),
        ("runs", "实验记录"),
        ("group", "算力资源"),
        ("nodes", "算力节点"),
        ("services", "推理服务"),
        ("topology", "集群拓扑"),
        ("group", "观测审计"),
        ("activity", "实时动态"),
    ]
    ny = sy0 + 76
    for key, label in nav_items:
        if key == "group":
            d.text((sx0 + 22, ny), label, font=f_med(12), fill=(*SLATE_500, 255))
            ny += 26
        else:
            is_act = key == active_nav
            if is_act:
                draw_rrect_4x(canvas, (sx0 + 14, ny - 4, sb_x1 - 14, ny + 34), 10, fill=(37, 99, 235, 28), outline=(37, 99, 235, 70), width=1)
                d = ImageDraw.Draw(canvas, "RGBA")
                d.rounded_rectangle((sx0 + 14, ny + 3, sx0 + 18, ny + 27), radius=2, fill=(*BLUE_600, 255))
            dot_col = (*BLUE_600, 255) if is_act else (*SLATE_400, 255)
            d.ellipse((sx0 + 28, ny + 10, sx0 + 36, ny + 18), fill=dot_col)
            d.text((sx0 + 46, ny + 4), label, font=f_bold(15) if is_act else f_med(15), fill=(*BLUE_700, 255) if is_act else (*SLATE_700, 255))
            ny += 42

    # Bottom-left user/token card (organically fused auth status)
    draw_rrect_4x(canvas, (sx0 + 14, sy1 - 78, sb_x1 - 14, sy1 - 16), 12, fill=(255, 255, 255, 255), outline=(215, 227, 240, 230), width=1)
    d = ImageDraw.Draw(canvas, "RGBA")
    d.ellipse((sx0 + 26, sy1 - 64, sx0 + 60, sy1 - 30), fill=(*BLUE_600, 255))
    d.text((sx0 + 36, sy1 - 57), "李", font=f_bold(15), fill=(*WHITE, 255))
    d.text((sx0 + 70, sy1 - 65), "李工 · 智算架构", font=f_bold(13), fill=(*INK_950, 255))
    d.ellipse((sx0 + 70, sy1 - 40, sx0 + 77, sy1 - 33), fill=(*EMERALD_500, 255))
    d.text((sx0 + 83, sy1 - 44), "Token 会话已认证", font=f_med(11), fill=(*EMERALD_700, 255))

    # Page header inside main stage
    mx0, my0, mx1, my1 = sb_x1 + 28, sy0 + 76, sx1 - 28, sy1 - 22
    d.text((mx0, my0), crumb, font=f_bold(28), fill=(*INK_950, 255))
    d.text((mx0, my0 + 38), subtitle, font=f_reg(15), fill=(*SLATE_600, 255))
    d.line([(mx0, my0 + 68), (mx1, my0 + 68)], fill=(215, 227, 240, 200), width=1)
    return (mx0, my0 + 82, mx1, my1)


# ==============================================================================
# COVER (Single-Focal-Point Official Cover)
# ==============================================================================
def render_official_cover() -> Path:
    img = DARK_BG.copy()
    draw_formula_watermarks(img, alpha_scale=1.15)
    d = ImageDraw.Draw(img, "RGBA")

    # Subtle glowing center aura
    aura = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ad = ImageDraw.Draw(aura, "RGBA")
    ad.ellipse((W // 2 - 420, 140, W // 2 + 420, 920), fill=(37, 99, 235, 36))
    aura = aura.filter(ImageFilter.GaussianBlur(70))
    img.alpha_composite(aura)

    # Clean single framed studio card
    cx0, cy0, cx1, cy1 = 280, 150, 1640, 890
    draw_rrect_4x(img, (cx0, cy0, cx1, cy1), 28, fill=(10, 21, 44, 198), outline=(56, 189, 248, 72), width=2)
    d = ImageDraw.Draw(img, "RGBA")

    # Top series text pill
    draw_rrect_4x(img, (W // 2 - 210, cy0 + 48, W // 2 + 210, cy0 + 88), 20, fill=(37, 99, 235, 58), outline=(96, 165, 250, 110), width=1)
    d = ImageDraw.Draw(img, "RGBA")
    draw_centered_text(d, W / 2, cy0 + 57, "DISTRIBUTED LLM INFERENCE BENCHMARKING", f_mono(15), (*CYAN_300, 245))

    # ONE Hero Lockup (Emblem + Wordmark side-by-side)
    em_x = W // 2 - 266
    em_y = cy0 + 148
    img.alpha_composite(EMBLEM_112, (em_x, em_y))
    d = ImageDraw.Draw(img, "RGBA")
    d.text((em_x + 136, em_y + 10), "InferBench", font=f_bold(82), fill=(*WHITE, 255))

    # 1-line headline + 1-line technical subtitle
    draw_centered_text(d, W / 2, cy0 + 318, "推理基准，见数知微", f_bold(54), (*WHITE, 255))
    draw_centered_text(
        d, W / 2, cy0 + 398,
        "分布式大模型推理自动化压测编排 · PD 分离拓扑观测 · 受控 A/B/N 对照",
        f_med(24), (*CYAN_300, 228),
    )

    # Subtle formula divider line
    d.line([(cx0 + 180, cy0 + 488), (cx1 - 180, cy0 + 488)], fill=(125, 211, 252, 55), width=1)
    draw_centered_text(
        d, W / 2, cy0 + 516,
        "Attention(Q, K, V) = softmax(QK^T / √d_k) V    ·    P_eff = min(P_peak, I · BW_HBM)    ·    T_total = TTFT + (N − 1) · TPOT",
        f_math(21, italic=True), (186, 230, 253, 180),
    )

    # Clean bottom technical spec bar
    draw_centered_text(
        d, W / 2, cy0 + 610,
        "8 视图 Web 控制台  ·  11 Agent Skills / 73 Tools  ·  x86_64 & aarch64 离线一键部署",
        f_med(20), (*SLATE_400, 235),
    )

    out_png = OUT_DIR / "inferbench-promo-cover-16x9.png"
    img.convert("RGB").save(out_png, "PNG")
    print(f"Saved official cover -> {out_png}")
    return out_png


# ==============================================================================
# S01: Formula to Reality — Classic LLM Math & Multi-Node Chaos (15.0s)
# ==============================================================================
def render_s01() -> Path:
    out_mp4 = CLIPS_DIR / "S01_math_bottleneck_1080p.mp4"
    dur = 15.0
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = DARK_BG.copy()
            draw_formula_watermarks(img, alpha_scale=0.55, drift_x=t * 9.0)
            d = ImageDraw.Draw(img, "RGBA")

            # Top eyebrow
            ey_a = ease_out_cubic(t / 0.6)
            draw_rrect_4x(img, (96, 54, 490, 94), 20, fill=(37, 99, 235, int(65 * ey_a)), outline=(56, 189, 248, int(130 * ey_a)), width=1)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((120, 64), "01 · FIRST-PRINCIPLES INFERENCE MATH", font=f_mono(15), fill=(*CYAN_300, int(245 * ey_a)))

            # Phase A (0..7.2s): Iconic LLM Math Cards + Live Animated Roofline Curve
            phase_b = ease_in_out_cubic((t - 7.1) / 0.8)
            math_dim = 1.0 - 0.52 * phase_b

            # Left: Attention & Latency Formula Cards
            c1 = ease_out_cubic((t - 0.35) / 0.7)
            if c1 > 0.01:
                y_off = int((1.0 - c1) * 28)
                a = c1 * math_dim
                draw_rrect_4x(img, (96, 134 + y_off, 960, 396 + y_off), 22, fill=(10, 21, 44, int(225 * a)), outline=(56, 189, 248, int(115 * a)), width=2)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((134, 162 + y_off), "SCALED DOT-PRODUCT ATTENTION · PREFILL COMPUTE", font=f_mono(14), fill=(*CYAN_400, int(230 * a)))
                d.text((134, 210 + y_off), "Attention(Q, K, V) = softmax( QK^T / √d_k ) · V", font=f_math(38, italic=True), fill=(*WHITE, int(255 * a)))
                d.text((134, 286 + y_off), "计算复杂度 O(N²·d) 决定 Prefill 阶段 TTFT 首字延迟边界", font=f_med(21), fill=(*SLATE_400, int(240 * a)))
                # Animated Attention heatmap strip
                for col_i in range(14):
                    pulse = 0.45 + 0.55 * math.sin(t * 2.6 - col_i * 0.42)
                    bx = 134 + col_i * 54
                    d.rounded_rectangle(
                        (bx, 336 + y_off, bx + 42, 362 + y_off),
                        radius=6,
                        fill=(56, 189, 248, int((45 + 165 * pulse) * a)),
                    )

            c2 = ease_out_cubic((t - 2.1) / 0.7)
            if c2 > 0.01:
                y_off = int((1.0 - c2) * 28)
                a = c2 * math_dim
                draw_rrect_4x(img, (96, 424 + y_off, 960, 686 + y_off), 22, fill=(10, 21, 44, int(225 * a)), outline=(52, 211, 153, int(105 * a)), width=2)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((134, 452 + y_off), "END-TO-END LATENCY & KV-CACHE MEMORY BOUND", font=f_mono(14), fill=(*EMERALD_400, int(230 * a)))
                d.text((134, 498 + y_off), "T_total = TTFT + (N_out − 1) · TPOT", font=f_math(40, italic=True), fill=(*WHITE, int(255 * a)))
                d.text((134, 574 + y_off), "Decode 阶段受显存带宽约束，KV-Cache 与并行切分直接决定 TPOT", font=f_med(21), fill=(*SLATE_400, int(240 * a)))
                # Animated TTFT + TPOT latency bar
                ttft_w = int(170 * ease_out_cubic((t - 2.4) / 0.8))
                tpot_w = int(540 * ease_out_cubic((t - 2.7) / 1.1))
                d.rounded_rectangle((134, 624 + y_off, 134 + max(8, ttft_w), 652 + y_off), radius=8, fill=(*CYAN_400, int(235 * a)))
                d.rounded_rectangle((134 + max(8, ttft_w) + 8, 624 + y_off, 134 + max(8, ttft_w) + 8 + max(8, tpot_w), 652 + y_off), radius=8, fill=(*EMERALD_400, int(225 * a)))

            # Right: Live Animated Roofline Model Chart
            c3 = ease_out_cubic((t - 1.1) / 0.8)
            if c3 > 0.01:
                y_off = int((1.0 - c3) * 28)
                a = c3 * math_dim
                rx0, ry0, rx1, ry1 = 996, 134 + y_off, 1824, 686 + y_off
                draw_rrect_4x(img, (rx0, ry0, rx1, ry1), 22, fill=(10, 21, 44, int(225 * a)), outline=(96, 165, 250, int(115 * a)), width=2)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((rx0 + 36, ry0 + 28), "ROOFLINE PERFORMANCE CEILING", font=f_mono(14), fill=(*BLUE_400, int(235 * a)))
                d.text((rx0 + 36, ry0 + 66), "P_eff = min( P_peak ,  I · BW_HBM )", font=f_math(34, italic=True), fill=(*WHITE, int(255 * a)))

                # Axes
                ax0, ay0, ax1, ay1 = rx0 + 66, ry0 + 160, rx1 - 46, ry1 - 76
                d.line([(ax0, ay1), (ax1, ay1)], fill=(148, 163, 184, int(160 * a)), width=2)
                d.line([(ax0, ay1), (ax0, ay0)], fill=(148, 163, 184, int(160 * a)), width=2)
                # Ridge point
                ridge_x, ridge_y = ax0 + 320, ay0 + 64
                draw_p = ease_out_cubic((t - 1.5) / 1.4)
                # Memory-bound slope + Compute-bound ceiling
                if draw_p > 0:
                    p1 = min(1.0, draw_p * 1.6)
                    mx = lerp(ax0, ridge_x, p1)
                    my = lerp(ay1 - 24, ridge_y, p1)
                    d.line([(ax0, ay1 - 24), (mx, my)], fill=(*CYAN_NEON, int(245 * a)), width=5)
                if draw_p > 0.55:
                    p2 = min(1.0, (draw_p - 0.55) / 0.45)
                    cx_end = lerp(ridge_x, ax1 - 14, p2)
                    d.line([(ridge_x, ridge_y), (cx_end, ridge_y)], fill=(*BLUE_400, int(245 * a)), width=5)
                    # Moving operating point beacon
                    osc = 0.5 + 0.45 * math.sin(t * 1.7)
                    px = lerp(ax0 + 120, ax1 - 90, osc)
                    py = ridge_y if px >= ridge_x else lerp(ay1 - 24, ridge_y, (px - ax0) / (ridge_x - ax0))
                    d.ellipse((px - 14, py - 14, px + 14, py + 14), fill=(0, 210, 254, int(75 * a)))
                    d.ellipse((px - 6, py - 6, px + 6, py + 6), fill=(*WHITE, int(255 * a)))
                d.text((ax0 + 28, ay1 - 56), "Memory-Bound (Decode)", font=f_mono(15), fill=(*CYAN_300, int(220 * a)))
                d.text((ridge_x + 48, ridge_y + 20), "Compute-Bound (Prefill)", font=f_mono(15), fill=(*BLUE_400, int(220 * a)))
                d.text((ax0, ay1 + 16), "Arithmetic Intensity  I (FLOPs / Byte)", font=f_mono(14), fill=(*SLATE_400, int(220 * a)))

            # Phase B (7.3..15.0s): Reality Friction Overlay Cards (3 concrete engineering blockers)
            if phase_b > 0.01:
                cards = [
                    ("01 · 口径割裂", "手工脚本与线上环境参数脱节", "TP / DP / KV 策略缺乏统一快照，隔周复测结果漂移", (248, 113, 113)),
                    ("02 · 并发互踩", "多团队共享集群缺乏隔离租约", "无锁发压干扰在线推理，显存逼近红线无自动熔断", (251, 191, 36)),
                    ("03 · 交付受阻", "内网异构节点依赖外网装包", "x86 / ARM 混合部署维护繁琐，日志混入业务正文", (248, 113, 113)),
                ]
                for i, (tag, title, desc, col) in enumerate(cards):
                    cp = ease_out_cubic((t - (7.4 + i * 0.45)) / 0.65)
                    if cp <= 0.01:
                        continue
                    bx0 = 96 + i * 586
                    by0 = 724 + int((1.0 - cp) * 34)
                    draw_rrect_4x(img, (bx0, by0, bx0 + 556, by0 + 202), 20, fill=(17, 24, 39, int(240 * cp)), outline=(*col, int(150 * cp)), width=2)
                    d = ImageDraw.Draw(img, "RGBA")
                    d.text((bx0 + 28, by0 + 24), tag, font=f_mono(15) if tag.isascii() else f_bold(15), fill=(*col, int(250 * cp)))
                    d.text((bx0 + 28, by0 + 58), title, font=f_bold(26), fill=(*WHITE, int(255 * cp)))
                    d.text((bx0 + 28, by0 + 106), desc[:20], font=f_reg(18), fill=(*SLATE_400, int(245 * cp)))
                    if len(desc) > 20:
                        d.text((bx0 + 28, by0 + 138), desc[20:], font=f_reg(18), fill=(*SLATE_400, int(245 * cp)))

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S01")
    print(f"Rendered {out_mp4}")
    return out_mp4


# ==============================================================================
# S02: Brand Reveal — InferBench (7.6s)
# ==============================================================================
def render_s02() -> Path:
    out_mp4 = CLIPS_DIR / "S02_brand_reveal_1080p.mp4"
    dur = 7.6
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = DARK_BG.copy()
            draw_formula_watermarks(img, alpha_scale=0.85, drift_x=t * 12.0)
            d = ImageDraw.Draw(img, "RGBA")

            # Converging luminous telemetry wave
            p_wave = ease_out_cubic(t / 1.4)
            pts = []
            for k in range(60):
                u = k / 59.0
                px = lerp(120, W - 120, u)
                py = 440 + math.sin(u * 6.5 - t * 2.2) * 52 * (1.0 - 0.55 * p_wave)
                pts.append((px, py))
            d.line(pts, fill=(0, 210, 254, int(110 * p_wave)), width=3)

            # Expanding radar rings around hero center (y=360)
            for ring_i in range(3):
                rp = (t * 0.45 + ring_i * 0.33) % 1.0
                rr = int(80 + rp * 260)
                ra = int((1.0 - rp) * 90)
                d.ellipse((W // 2 - rr, 360 - rr, W // 2 + rr, 360 + rr), outline=(56, 189, 248, ra), width=2)

            # Center hero lockup
            p_hero = ease_out_quint((t - 0.35) / 0.95)
            if p_hero > 0.01:
                y_shift = int((1.0 - p_hero) * 26)
                em_x, em_y = W // 2 - 266, 304 + y_shift
                img.alpha_composite(EMBLEM_112, (em_x, em_y))
                d = ImageDraw.Draw(img, "RGBA")
                d.text((em_x + 136, em_y + 10), "InferBench", font=f_bold(84), fill=(*WHITE, int(255 * p_hero)))

            p_sub = ease_out_cubic((t - 1.15) / 0.75)
            if p_sub > 0.01:
                draw_centered_text(
                    d, W / 2, 466,
                    "面向分布式大模型推理的自动化评测与观测中枢",
                    f_bold(36), (*CYAN_300, int(250 * p_sub)),
                )

            # 3 engineering pillars cleanly placed at y=580..750 (well above subtitle zone y=988)
            pillars = [
                ("异构拓扑感知", "自动识别 SGLang / vLLM / MindIE 与 PD 角色", CYAN_400),
                ("安全可控发压", "双模四引擎 · 独占租约 · HBM ≥ 95% 熔断", BLUE_400),
                ("可复现证据链", "受控 A/B/N 帕累托记分卡 · 脱敏离线分析包", EMERALD_400),
            ]
            for i, (pt, pd_txt, col) in enumerate(pillars):
                pp = ease_out_cubic((t - (2.1 + i * 0.35)) / 0.65)
                if pp <= 0.01:
                    continue
                bx = 160 + i * 546
                by = 590 + int((1.0 - pp) * 24)
                draw_rrect_4x(img, (bx, by, bx + 508, by + 168), 20, fill=(10, 21, 44, int(225 * pp)), outline=(*col, int(130 * pp)), width=2)
                d = ImageDraw.Draw(img, "RGBA")
                d.ellipse((bx + 28, by + 32, bx + 42, by + 46), fill=(*col, int(255 * pp)))
                d.text((bx + 54, by + 24), pt, font=f_bold(26), fill=(*WHITE, int(255 * pp)))
                d.text((bx + 28, by + 84), pd_txt, font=f_reg(19), fill=(*SLATE_400, int(245 * pp)))

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S02")
    print(f"Rendered {out_mp4}")
    return out_mp4


# ==============================================================================
# S03: Live Cluster & PD-Disaggregated Topology (11.8s)
# ==============================================================================
def render_s03() -> Path:
    out_mp4 = CLIPS_DIR / "S03_topology_live_1080p.mp4"
    dur = 11.8
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = LIGHT_BG.copy()
            mx0, my0, mx1, my1 = draw_console_shell(
                img, "topology", "集群拓扑",
                "自动探测多厂商算力节点、推理框架并行策略与 PD 分离数据面流向",
            )
            d = ImageDraw.Draw(img, "RGBA")

            # Top KPI Strip (4 cards)
            kpis = [
                ("纳管算力节点", "8 台", "6×Hygon DCU · 2×Ascend NPU", BLUE_600),
                ("在线加速卡", "64 / 64 卡", "100% 健康 · 15s 滑窗采样中", EMERALD_700),
                ("推理框架识别", "3 类引擎", "SGLang · vLLM · MindIE", CYAN_600),
                ("活跃 PD 拓扑", "DeepSeek-R1", "TP4 Prefill ×2  →  DP2 Decode ×2", BLUE_700),
            ]
            kw = (mx1 - mx0 - 48) // 4
            for i, (kl, kv, ks, col) in enumerate(kpis):
                kp = ease_out_cubic((t - (0.2 + i * 0.16)) / 0.5)
                kx0 = mx0 + i * (kw + 16)
                ky0 = my0 + int((1.0 - kp) * 14)
                draw_rrect_4x(img, (kx0, ky0, kx0 + kw, ky0 + 106), 14, fill=(255, 255, 255, int(255 * kp)), outline=(215, 227, 240, int(240 * kp)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((kx0 + 18, ky0 + 14), kl, font=f_med(13), fill=(*SLATE_600, int(255 * kp)))
                d.text((kx0 + 18, ky0 + 38), kv, font=f_bold(26), fill=(*col, int(255 * kp)))
                d.text((kx0 + 18, ky0 + 76), ks, font=f_reg(12), fill=(*SLATE_500, int(255 * kp)))

            # Dark PD-Disaggregated Architecture Canvas (mirroring InferBench's real PD topology art!)
            tp = ease_out_cubic((t - 0.9) / 0.7)
            tx0, ty0, tx1, ty1 = mx0, my0 + 124, mx1, my0 + 516
            draw_rrect_4x(img, (tx0, ty0, tx1, ty1), 18, fill=(9, 18, 38, int(250 * tp)), outline=(56, 189, 248, int(110 * tp)), width=2)
            d = ImageDraw.Draw(img, "RGBA")

            if tp > 0.05:
                # Header inside topology canvas
                d.text((tx0 + 28, ty0 + 20), "PD-DISAGGREGATED CLUSTER TOPOLOGY · AUTO-DISCOVERED", font=f_mono(14), fill=(*CYAN_300, int(235 * tp)))
                d.text((tx1 - 370, ty0 + 20), "15s 滑窗遥测 · KV-Cache RDMA 同步", font=f_med(14), fill=(*EMERALD_400, int(235 * tp)))

                # Router Box
                rx0, ry0 = tx0 + 36, ty0 + 146
                draw_rrect_4x(img, (rx0, ry0, rx0 + 190, ry0 + 112), 14, fill=(16, 35, 69, int(245 * tp)), outline=(148, 163, 184, int(120 * tp)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.ellipse((rx0 + 18, ry0 + 22, rx0 + 28, ry0 + 32), fill=(*EMERALD_400, 255))
                d.text((rx0 + 36, ry0 + 17), "ROUTER", font=f_mono(17), fill=(*WHITE, 255))
                d.text((rx0 + 18, ry0 + 48), "KV-Aware 分流", font=f_med(15), fill=(*CYAN_300, 235))
                d.text((rx0 + 18, ry0 + 76), "SGLang Router :30000", font=f_mono(12), fill=(*SLATE_400, 225))

                # Prefill Pool
                px0, py0 = tx0 + 296, ty0 + 68
                draw_rrect_4x(img, (px0, py0, px0 + 370, py0 + 286), 16, fill=(15, 36, 76, int(185 * tp)), outline=(96, 165, 250, int(110 * tp)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((px0 + 20, py0 + 14), "PREFILL POOL · TP4 / PP1 (HYGON)", font=f_mono(13), fill=(*CYAN_300, 240))
                for idx, (nid, hbm, ttft) in enumerate([("node-p0 · P0", 74 + int(3 * math.sin(t * 2)), "182ms"), ("node-p1 · P1", 71 + int(3 * math.cos(t * 2)), "176ms")]):
                    ny = py0 + 48 + idx * 116
                    draw_rrect_4x(img, (px0 + 18, ny, px0 + 352, ny + 98), 12, fill=(10, 21, 44, 245), outline=(56, 189, 248, 125), width=1)
                    d = ImageDraw.Draw(img, "RGBA")
                    d.ellipse((px0 + 34, ny + 18, px0 + 44, ny + 28), fill=(*CYAN_400, 255))
                    d.text((px0 + 52, ny + 13), nid, font=f_mono(16), fill=(*WHITE, 255))
                    d.text((px0 + 230, ny + 15), f"TTFT {ttft}", font=f_mono(13), fill=(*CYAN_300, 240))
                    # HBM bar
                    d.rounded_rectangle((px0 + 34, ny + 52, px0 + 334, ny + 66), radius=5, fill=(30, 41, 59, 255))
                    d.rounded_rectangle((px0 + 34, ny + 52, px0 + 34 + int(3.0 * hbm), ny + 66), radius=5, fill=(*CYAN_400, 255))
                    d.text((px0 + 34, ny + 73), f"8×DCU · HBM {hbm}% · Compute-Bound", font=f_mono(12), fill=(*SLATE_400, 230))

                # Central KV · RDMA Bus + Animated Packet Pulses
                bx = tx0 + 736
                d.line([(bx, ty0 + 72), (bx, ty0 + 350)], fill=(56, 189, 248, 150), width=3)
                draw_rrect_4x(img, (bx - 52, ty0 + 190, bx + 52, ty0 + 224), 16, fill=(9, 22, 48, 255), outline=(125, 211, 252, 160), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                draw_centered_text(d, bx, ty0 + 199, "KV · RDMA", f_mono(13), (*CYAN_300, 255))

                # Animated transfer lines & moving packets
                for ly in (ty0 + 165, ty0 + 281):
                    d.line([(rx0 + 190, ry0 + 56), (px0 + 18, ly)], fill=(125, 211, 252, 110), width=2)
                    d.line([(px0 + 352, ly), (tx0 + 820, ly)], fill=(52, 211, 153, 145), width=2)
                    u_pkt = (t * 0.85 + (0.0 if ly < ty0 + 200 else 0.45)) % 1.0
                    pkt_x = lerp(px0 + 356, tx0 + 816, u_pkt)
                    d.ellipse((pkt_x - 6, ly - 6, pkt_x + 6, ly + 6), fill=(*CYAN_NEON, 255))

                # Decode Pool
                dx0, dy0 = tx0 + 820, ty0 + 68
                draw_rrect_4x(img, (dx0, dy0, dx0 + 380, dy0 + 286), 16, fill=(6, 52, 44, int(170 * tp)), outline=(52, 211, 153, int(115 * tp)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((dx0 + 20, dy0 + 14), "DECODE POOL · DP ×2 (HYGON + ASCEND)", font=f_mono(13), fill=(*EMERALD_400, 240))
                for idx, (nid, hbm, tpot) in enumerate([("node-d0 · D0", 81 + int(2 * math.sin(t * 2.2)), "24.8ms"), ("node-d1 · D1", 78 + int(2 * math.cos(t * 2.2)), "26.1ms")]):
                    ny = dy0 + 48 + idx * 116
                    draw_rrect_4x(img, (dx0 + 18, ny, dx0 + 362, ny + 98), 12, fill=(10, 21, 44, 245), outline=(52, 211, 153, 130), width=1)
                    d = ImageDraw.Draw(img, "RGBA")
                    d.ellipse((dx0 + 34, ny + 18, dx0 + 44, ny + 28), fill=(*EMERALD_400, 255))
                    d.text((dx0 + 52, ny + 13), nid, font=f_mono(16), fill=(*WHITE, 255))
                    d.text((dx0 + 230, ny + 15), f"TPOT {tpot}", font=f_mono(13), fill=(*EMERALD_400, 240))
                    d.rounded_rectangle((dx0 + 34, ny + 52, dx0 + 344, ny + 66), radius=5, fill=(30, 41, 59, 255))
                    d.rounded_rectangle((dx0 + 34, ny + 52, dx0 + 34 + int(3.1 * hbm), ny + 66), radius=5, fill=(*EMERALD_400, 255))
                    d.text((dx0 + 34, ny + 73), f"8×NPU · HBM {hbm}% · Memory-Bound", font=f_mono(12), fill=(*SLATE_400, 230))

                # Right side: Live 15s Sliding-Window Telemetry Card
                rx2 = tx0 + 1226
                draw_rrect_4x(img, (rx2, ty0 + 68, tx1 - 24, ty0 + 354), 16, fill=(15, 28, 56, 235), outline=(96, 165, 250, 105), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((rx2 + 18, ty0 + 84), "15s 滑窗实时遥测", font=f_bold(16), fill=(*WHITE, 255))
                tps_val = 4820 + int(145 * math.sin(t * 2.1))
                d.text((rx2 + 18, ty0 + 116), f"{tps_val} tok/s", font=f_mono(24), fill=(*CYAN_NEON, 255))
                d.text((rx2 + 18, ty0 + 150), "聚合输出吞吐 · KV Hit 91.4%", font=f_reg(13), fill=(*SLATE_400, 240))
                # Live sparkline
                sp_pts = []
                for k in range(36):
                    sx = rx2 + 18 + k * 5.6
                    sy = ty0 + 260 - int(48 * (0.55 + 0.35 * math.sin(t * 2.4 + k * 0.25) + 0.1 * math.cos(k * 0.7)))
                    sp_pts.append((sx, sy))
                d.line(sp_pts, fill=(*CYAN_400, 255), width=3)
                d.text((rx2 + 18, ty0 + 306), "HBM 峰值: 82.4% (安全)", font=f_med(13), fill=(*EMERALD_400, 255))

            # Bottom Strip: 15s Sliding-Window Telemetry Summary (Light Frosted Surface)
            bp = ease_out_cubic((t - 2.4) / 0.7)
            if bp > 0.01:
                draw_rrect_4x(img, (mx0, my0 + 536, mx1, my1), 16, fill=(248, 250, 252, int(255 * bp)), outline=(215, 227, 240, int(240 * bp)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((mx0 + 24, my0 + 556), "自动纳管拓扑摘要", font=f_bold(17), fill=(*INK_950, int(255 * bp)))
                chips = [
                    ("SGLang v0.4.6 · PD-Disagg", BLUE_700, (239, 246, 255)),
                    ("vLLM v0.8.4 · TP4", CYAN_600, (240, 249, 255)),
                    ("MindIE 2.0 · Ascend NPU", EMERALD_700, (236, 253, 245)),
                    ("零人工填表 · 实时变更追踪", SLATE_700, (241, 245, 249)),
                ]
                cx = mx0 + 24
                for text, tc, bgc in chips:
                    tw = int(d.textlength(text, font=f_med(15))) + 34
                    draw_rrect_4x(img, (cx, my0 + 596, cx + tw, my0 + 634), 10, fill=(*bgc, int(255 * bp)), outline=(*tc, int(70 * bp)), width=1)
                    d = ImageDraw.Draw(img, "RGBA")
                    d.text((cx + 17, my0 + 605), text, font=f_med(15), fill=(*tc, int(255 * bp)))
                    cx += tw + 16

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S03")
    print(f"Rendered {out_mp4}")
    return out_mp4


# ==============================================================================
# S04: Compose Studio & Exclusive Lease + HBM 95% Circuit Breaker (13.2s)
# ==============================================================================
def render_s04() -> Path:
    out_mp4 = CLIPS_DIR / "S04_compose_safety_1080p.mp4"
    dur = 13.2
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = LIGHT_BG.copy()
            mx0, my0, mx1, my1 = draw_console_shell(
                img, "compose", "单次压测",
                "双模四引擎场景编排 · 零流量草稿预检 · 两阶段人工确认与独占租约保护",
            )
            d = ImageDraw.Draw(img, "RGBA")

            # Left 62% Compose Form | Right 38% Sticky Execution Blueprint
            left_x1 = mx0 + 910
            right_x0 = left_x1 + 24

            # Card 1: Scenario & 4-Engine Strategy
            p1 = ease_out_cubic((t - 0.25) / 0.65)
            draw_rrect_4x(img, (mx0, my0, left_x1, my0 + 318), 16, fill=(255, 255, 255, int(255 * p1)), outline=(215, 227, 240, 240), width=1)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((mx0 + 24, my0 + 20), "1. 目标节点、场景模板与四类发压引擎", font=f_bold(18), fill=(*INK_950, 255))
            d.text((mx0 + 24, my0 + 54), "目标服务：DeepSeek-R1-671B (node-p0..d1 PD-Disagg)   ·   24 Profiles / 19 原子实验 / 7 场景配方", font=f_reg(14), fill=(*SLATE_600, 255))

            # 4 Engine selector pills
            engines = ["自动优先 (Auto)", "httpx 异步高并发", "evalscope", "sglang_bench", "vllm_bench"]
            ex = mx0 + 24
            for idx, ename in enumerate(engines):
                sel = (idx == 0 and t < 2.8) or (idx == 3 and t >= 2.8)
                ew = int(d.textlength(ename, font=f_med(14))) + 32
                draw_rrect_4x(
                    img, (ex, my0 + 96, ex + ew, my0 + 136), 10,
                    fill=(37, 99, 235, 255) if sel else (244, 248, 252, 255),
                    outline=(37, 99, 235, 255) if sel else (203, 213, 225, 255), width=1,
                )
                d = ImageDraw.Draw(img, "RGBA")
                d.text((ex + 16, my0 + 107), ename, font=f_bold(14) if sel else f_med(14), fill=(*WHITE, 255) if sel else (*SLATE_700, 255))
                ex += ew + 12

            # Scenario recipe cards (3 cards)
            recipes = [
                ("快速上线体检", "Prefill + Decode + 16并发", False),
                ("长上下文与高并发摸高", "4K/16K/32K 阶梯并发 + KV 回退观测", True),
                ("24h 无人值守浸泡", "长稳内存泄漏与尾延迟漂移验证", False),
            ]
            for i, (rt, rd, is_sel) in enumerate(recipes):
                rx = mx0 + 24 + i * 290
                draw_rrect_4x(
                    img, (rx, my0 + 160, rx + 276, my0 + 294), 14,
                    fill=(239, 246, 255, 255) if is_sel else (248, 250, 252, 255),
                    outline=(37, 99, 235, 210) if is_sel else (215, 227, 240, 240), width=2 if is_sel else 1,
                )
                d = ImageDraw.Draw(img, "RGBA")
                d.text((rx + 18, my0 + 180), rt, font=f_bold(16), fill=(*BLUE_700, 255) if is_sel else (*INK_950, 255))
                d.text((rx + 18, my0 + 214), rd[:16], font=f_reg(13), fill=(*SLATE_600, 255))
                if len(rd) > 16:
                    d.text((rx + 18, my0 + 236), rd[16:], font=f_reg(13), fill=(*SLATE_600, 255))
                if is_sel:
                    d.text((rx + 18, my0 + 264), "✓ 已选配方 · 4 个原子阶段", font=f_bold(12), fill=(*BLUE_600, 255))

            # Card 2: Acceptance Gates & HBM 95% Circuit Breaker
            p2 = ease_out_cubic((t - 1.2) / 0.65)
            draw_rrect_4x(img, (mx0, my0 + 338, left_x1, my1), 16, fill=(255, 255, 255, int(255 * p2)), outline=(215, 227, 240, 240), width=1)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((mx0 + 24, my0 + 358), "2. 验收门禁与生产安全护栏", font=f_bold(18), fill=(*INK_950, 255))
            gates = [
                ("显存红线熔断 (HBM)", "≥ 95% 自动中止", RED_600, (254, 242, 242)),
                ("每字延迟 TPOT P95", "≤ 45 ms", BLUE_700, (239, 246, 255)),
                ("节点独占租约看门狗", "防并发互踩 · 自动续约", EMERALD_700, (236, 253, 245)),
                ("错误请求门禁", "0 次容忍", AMBER_600, (255, 251, 235)),
            ]
            for i, (gl, gv, gc, gbg) in enumerate(gates):
                gx = mx0 + 24 + (i % 2) * 438
                gy = my0 + 404 + (i // 2) * 116
                draw_rrect_4x(img, (gx, gy, gx + 422, gy + 98), 14, fill=(*gbg, 255), outline=(*gc, 85), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((gx + 20, gy + 18), gl, font=f_med(14), fill=(*SLATE_700, 255))
                d.text((gx + 20, gy + 48), gv, font=f_bold(22), fill=(*gc, 255))

            # Right Panel: Sticky Execution Blueprint & HITL Confirm Action
            confirmed = t >= 7.6
            draw_rrect_4x(
                img, (right_x0, my0, mx1, my1), 18,
                fill=(255, 255, 255, 255),
                outline=(16, 185, 129, 210) if confirmed else (37, 99, 235, 175), width=2,
            )
            d = ImageDraw.Draw(img, "RGBA")
            # Status badge
            badge_txt = "独占租约已锁定 · 执行中" if confirmed else "零流量草稿 · 待人工确认"
            badge_bg = (236, 253, 245, 255) if confirmed else (239, 246, 255, 255)
            badge_fg = EMERALD_700 if confirmed else BLUE_700
            draw_rrect_4x(img, (right_x0 + 24, my0 + 22, right_x0 + 266, my0 + 54), 16, fill=badge_bg, outline=(*badge_fg, 90), width=1)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((right_x0 + 40, my0 + 29), badge_txt, font=f_bold(14), fill=(*badge_fg, 255))
            d.text((right_x0 + 24, my0 + 70), "执行蓝图 (Execution Blueprint)", font=f_bold(21), fill=(*INK_950, 255))
            d.text((right_x0 + 24, my0 + 102), "exp-20261225-pd-sweep · version 1", font=f_mono(13), fill=(*SLATE_500, 255))

            # 4 Stages timeline
            stages = [
                ("Stage 1 · Preflight", "环境门禁与 HBM 基线检查", "15s"),
                ("Stage 2 · 4K Context", "并发 16 → 64 吞吐基线", "120s"),
                ("Stage 3 · 16K Long-Ctx", "KV-Cache 压力与 TTFT 测量", "180s"),
                ("Stage 4 · Redacted Export", "脱敏证据包校验与归档", "10s"),
            ]
            for i, (st, sd_txt, sdur) in enumerate(stages):
                sy = my0 + 148 + i * 86
                active_st = confirmed and i == min(3, int((t - 7.6) / 1.4))
                done_st = confirmed and i < int((t - 7.6) / 1.4)
                st_bg = (236, 253, 245, 255) if done_st else ((239, 246, 255, 255) if active_st else (248, 250, 252, 255))
                draw_rrect_4x(img, (right_x0 + 24, sy, mx1 - 24, sy + 72), 12, fill=st_bg, outline=(215, 227, 240, 240), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.text((right_x0 + 40, sy + 14), st, font=f_bold(15), fill=(*EMERALD_700, 255) if done_st else (*INK_950, 255))
                d.text((right_x0 + 40, sy + 40), sd_txt, font=f_reg(13), fill=(*SLATE_600, 255))
                d.text((mx1 - 86, sy + 24), "PASS" if done_st else sdur, font=f_mono(13), fill=(*EMERALD_700, 255) if done_st else (*BLUE_600, 255))

            # Confirm CTA Button
            btn_x0, btn_y0, btn_x1, btn_y1 = right_x0 + 24, my1 - 92, mx1 - 24, my1 - 28
            btn_col = (4, 120, 87, 255) if confirmed else (37, 99, 235, 255)
            draw_rrect_4x(img, (btn_x0, btn_y0, btn_x1, btn_y1), 14, fill=btn_col)
            d = ImageDraw.Draw(img, "RGBA")
            draw_centered_text(
                d, (btn_x0 + btn_x1) / 2, btn_y0 + 18,
                "✓ 租约已锁定 · 正在安全压测" if confirmed else "人工复核并启动压测",
                f_bold(19), (*WHITE, 255),
            )

            # Animated cursor gliding to click Confirm button at t=7.4s
            if 5.2 <= t <= 9.2:
                cp = ease_in_out_cubic((t - 5.4) / 1.8)
                cur_x = lerp(1100, (btn_x0 + btn_x1) / 2, cp)
                cur_y = lerp(420, (btn_y0 + btn_y1) / 2, cp)
                c_alpha = ease_out_cubic((t - 5.2) / 0.25) * (1.0 - ease_out_cubic((t - 8.7) / 0.5))
                # Click ripple
                if 7.35 <= t <= 7.95:
                    rp = (t - 7.35) / 0.60
                    rr = int(12 + rp * 44)
                    d.ellipse((cur_x - rr, cur_y - rr, cur_x + rr, cur_y + rr), outline=(37, 99, 235, int((1 - rp) * 230)), width=3)
                draw_cursor(img, cur_x, cur_y, c_alpha)

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S04")
    print(f"Rendered {out_mp4}")
    return out_mp4


# ==============================================================================
# S05: A/B/N Controlled Study & SLO Goodput Pareto Frontier (13.0s)
# ==============================================================================
def render_s05() -> Path:
    out_mp4 = CLIPS_DIR / "S05_abn_pareto_1080p.mp4"
    dur = 13.0
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = LIGHT_BG.copy()
            mx0, my0, mx1, my1 = draw_console_shell(
                img, "studies", "A/B/N 对照",
                "受控多臂实验工作台 · 同口径记分卡 · Goodput 与延迟帕累托前沿",
            )
            d = ImageDraw.Draw(img, "RGBA")

            # Left: 3 Arm Comparison Cards | Right: Live Pareto Frontier Chart + Formula
            left_x1 = mx0 + 620
            right_x0 = left_x1 + 24

            arms = [
                ("A0 · Baseline", "对照组 (Control)", "TP4 混部 · BF16 KV", "3,280 tok/s", "38.2 ms", "基准", SLATE_700, (248, 250, 252)),
                ("B0 · FP8-KV", "实验组 (Challenger)", "TP4 混部 · FP8 KV-Cache", "4,010 tok/s", "31.4 ms", "+22.3%", BLUE_700, (239, 246, 255)),
                ("B1 · PD-Disagg", "帕累托胜出 (Recommended)", "P/D 分离 · FP8 + RDMA", "4,650 tok/s", "25.8 ms", "+41.8%", EMERALD_700, (236, 253, 245)),
            ]
            for i, (aname, role, cfg_txt, tps, tpot, delta, col, bgc) in enumerate(arms):
                ap = ease_out_cubic((t - (0.3 + i * 0.45)) / 0.65)
                ay0 = my0 + i * 212 + int((1.0 - ap) * 20)
                is_win = i == 2 and t >= 5.2
                draw_rrect_4x(
                    img, (mx0, ay0, left_x1, ay0 + 194), 16,
                    fill=(*bgc, int(255 * ap)),
                    outline=(*col, int((230 if is_win else 95) * ap)), width=3 if is_win else 1,
                )
                d = ImageDraw.Draw(img, "RGBA")
                d.text((mx0 + 22, ay0 + 18), aname, font=f_bold(22), fill=(*INK_950, int(255 * ap)))
                draw_rrect_4x(img, (left_x1 - 218, ay0 + 18, left_x1 - 20, ay0 + 48), 14, fill=(*col, int(28 * ap)), outline=(*col, int(110 * ap)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                draw_centered_text(d, left_x1 - 119, ay0 + 24, role, f_bold(12), (*col, int(255 * ap)))
                d.text((mx0 + 22, ay0 + 54), cfg_txt, font=f_reg(15), fill=(*SLATE_600, int(255 * ap)))
                # Metrics row
                d.text((mx0 + 22, ay0 + 102), "SLO Goodput", font=f_reg(12), fill=(*SLATE_500, int(255 * ap)))
                d.text((mx0 + 22, ay0 + 124), tps, font=f_mono(22), fill=(*col, int(255 * ap)))
                d.text((mx0 + 240, ay0 + 102), "TPOT P95", font=f_reg(12), fill=(*SLATE_500, int(255 * ap)))
                d.text((mx0 + 240, ay0 + 124), tpot, font=f_mono(22), fill=(*INK_950, int(255 * ap)))
                d.text((mx0 + 440, ay0 + 102), "相对基准", font=f_reg(12), fill=(*SLATE_500, int(255 * ap)))
                d.text((mx0 + 440, ay0 + 124), delta, font=safe_mono(delta, 22), fill=(*col, int(255 * ap)))

            # Right Panel: Dark Precision Pareto Frontier Chart + Goodput Equation
            cp = ease_out_cubic((t - 0.8) / 0.7)
            draw_rrect_4x(img, (right_x0, my0, mx1, my1), 18, fill=(9, 18, 38, int(250 * cp)), outline=(56, 189, 248, int(115 * cp)), width=2)
            d = ImageDraw.Draw(img, "RGBA")
            if cp > 0.05:
                d.text((right_x0 + 30, my0 + 22), "SLO GOODPUT vs. LATENCY PARETO FRONTIER", font=f_mono(14), fill=(*CYAN_300, 240))
                d.text((right_x0 + 30, my0 + 52), "Goodput = Σ I(SLO) · N_tok / ( T · N_GPU )", font=f_math(28, italic=True), fill=(*WHITE, 248))

                # Plot box
                px0, py0, px1, py1 = right_x0 + 76, my0 + 132, mx1 - 44, my1 - 118
                for gx in range(px0, px1 + 1, (px1 - px0) // 4):
                    d.line([(gx, py0), (gx, py1)], fill=(148, 163, 184, 30), width=1)
                for gy in range(py0, py1 + 1, (py1 - py0) // 4):
                    d.line([(px0, gy), (px1, gy)], fill=(148, 163, 184, 30), width=1)
                d.line([(px0, py1), (px1, py1)], fill=(148, 163, 184, 170), width=2)
                d.line([(px0, py1), (px0, py0)], fill=(148, 163, 184, 170), width=2)

                # SLA Threshold dashed vertical line (TPOT <= 45ms)
                sla_x = px1 - 90
                for sy in range(py0, py1, 14):
                    d.line([(sla_x, sy), (sla_x, min(py1, sy + 7))], fill=(248, 113, 113, 150), width=2)
                d.text((sla_x - 110, py0 + 8), "SLA 红线 45ms", font=f_med(13), fill=(*RED_400, 230))

                # Animated Pareto frontier curve connecting optimal points
                curve_pts = [
                    (px0 + 95, py0 + 56),   # B1-PD-Disagg (low latency, high goodput!)
                    (px0 + 255, py0 + 136), # B0-FP8-KV
                    (px0 + 445, py0 + 244), # A0-Baseline
                ]
                draw_f = ease_out_cubic((t - 2.0) / 1.8)
                if draw_f > 0:
                    # Smooth spline through 3 points
                    sp = []
                    for k in range(40):
                        u = k / 39.0 * draw_f
                        # Quadratic Bezier from A0 -> B0 -> B1
                        p0, p1_b, p2_b = curve_pts[2], (px0 + 240, py0 + 125), curve_pts[0]
                        bx = (1 - u) ** 2 * p0[0] + 2 * (1 - u) * u * p1_b[0] + u ** 2 * p2_b[0]
                        by = (1 - u) ** 2 * p0[1] + 2 * (1 - u) * u * p1_b[1] + u ** 2 * p2_b[1]
                        sp.append((bx, by))
                    if len(sp) > 1:
                        d.line(sp, fill=(*CYAN_NEON, 240), width=4)

                # Plot 3 arms with labels
                arm_nodes = [
                    (curve_pts[2], "A0 Baseline (3,280)", SLATE_400, 2.2),
                    (curve_pts[1], "B0 FP8-KV (4,010)", BLUE_400, 3.2),
                    (curve_pts[0], "B1 PD-Disagg (4,650 · 胜出)", EMERALD_400, 4.3),
                ]
                for (nx, ny), nlab, ncol, t0 in arm_nodes:
                    np_a = ease_out_cubic((t - t0) / 0.55)
                    if np_a <= 0.01:
                        continue
                    rad = 18 if ncol == EMERALD_400 else 11
                    d.ellipse((nx - rad - 6, ny - rad - 6, nx + rad + 6, ny + rad + 6), fill=(*ncol, int(65 * np_a)))
                    d.ellipse((nx - rad // 2, ny - rad // 2, nx + rad // 2, ny + rad // 2), fill=(*ncol, int(255 * np_a)), outline=(*WHITE, int(255 * np_a)), width=2)
                    d.text((nx + 22, ny - 14), nlab, font=f_bold(16) if ncol == EMERALD_400 else f_med(15), fill=(*WHITE, int(255 * np_a)))

                d.text((px0, py1 + 16), "TPOT P95 延迟 (ms，越左越优)  ←", font=f_med(14), fill=(*SLATE_400, 235))
                # Bottom adoption verdict banner inside chart card
                if t >= 5.6:
                    vp = ease_out_cubic((t - 5.6) / 0.6)
                    draw_rrect_4x(img, (right_x0 + 30, my1 - 68, mx1 - 30, my1 - 18), 12, fill=(6, 78, 59, int(210 * vp)), outline=(52, 211, 153, int(165 * vp)), width=1)
                    d = ImageDraw.Draw(img, "RGBA")
                    d.text((right_x0 + 50, my1 - 54), "✓ 记分卡已锁定：B1-PD-Disagg 帕累托最优 (+41.8% Goodput · 不可篡改审计记录)", font=f_bold(15), fill=(167, 243, 208, int(255 * vp)))

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S05")
    print(f"Rendered {out_mp4}")
    return out_mp4


# ==============================================================================
# S06: Agent-First (11 Skills · 73 Tools) & Air-Gap Redacted Delivery (13.0s)
# ==============================================================================
def render_s06() -> Path:
    out_mp4 = CLIPS_DIR / "S06_agent_airgap_1080p.mp4"
    dur = 13.0
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = DARK_BG.copy()
            draw_formula_watermarks(img, alpha_scale=0.45, drift_x=t * 7.0)
            d = ImageDraw.Draw(img, "RGBA")

            # Top section pill
            draw_rrect_4x(img, (96, 48, 560, 88), 20, fill=(37, 99, 235, 64), outline=(56, 189, 248, 130), width=1)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((120, 58), "06 · AGENT-FIRST & AIR-GAPPED DELIVERY", font=f_mono(15), fill=(*CYAN_300, 250))

            # Left Panel: Agent-First 11 Skills / 73 Tools + Live CLI/API Terminal
            p_l = ease_out_cubic((t - 0.25) / 0.7)
            lx0, ly0, lx1, ly1 = 96, 122, 944, 922
            draw_rrect_4x(img, (lx0, ly0, lx1, ly1), 22, fill=(10, 21, 44, int(235 * p_l)), outline=(56, 189, 248, int(125 * p_l)), width=2)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((lx0 + 34, ly0 + 30), "Agent-First 开放能力体系", font=f_bold(32), fill=(*WHITE, 255))
            d.text((lx0 + 34, ly0 + 78), "11 个 Agent 技能 · 73 个标准工具接口 · /v1/agent/manifest 一等接入", font=f_med(18), fill=(*CYAN_300, 235))

            # Skill chips grid (2x4 highlight)
            skills = [
                "topology-discover", "experiment-compose",
                "study-orchestrate", "lease-guard",
                "telemetry-observe", "intel-eval-500",
                "evidence-export", "node-deploy",
            ]
            for i, sk in enumerate(skills):
                sp = ease_out_cubic((t - (0.8 + i * 0.14)) / 0.45)
                sx = lx0 + 34 + (i % 2) * 392
                sy = ly0 + 134 + (i // 2) * 58
                draw_rrect_4x(img, (sx, sy, sx + 372, sy + 44), 10, fill=(18, 38, 76, int(235 * sp)), outline=(96, 165, 250, int(110 * sp)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                d.ellipse((sx + 16, sy + 17, sx + 26, sy + 27), fill=(*CYAN_400, int(255 * sp)))
                d.text((sx + 38, sy + 12), f"inferbench/{sk}", font=f_mono(15), fill=(*WHITE, int(250 * sp)))

            # Terminal block with progressive typing
            term_y0 = ly0 + 390
            draw_rrect_4x(img, (lx0 + 34, term_y0, lx1 - 34, ly1 - 34), 16, fill=(6, 11, 22, 255), outline=(148, 163, 184, 70), width=1)
            d = ImageDraw.Draw(img, "RGBA")
            d.text((lx0 + 54, term_y0 + 16), "INFERBENCH CLI / AGENT HTTP API", font=f_mono(13), fill=(*SLATE_500, 255))
            cmd_lines = [
                ("$ inferbench doctor --strict", 1.8, CYAN_300),
                ("  [PASS] 6/6 readiness gates verified", 2.6, EMERALD_400),
                ("$ inferbench api topology-global", 3.5, CYAN_300),
                ("  [OK] 8 nodes · 64 NPUs · PD-Disagg synced", 4.3, WHITE),
                ("$ inferbench api run-e2e --exp exp-pd-01", 5.2, CYAN_300),
                ("  [OK] Lease locked · HBM<=82% · Bundle exported", 6.1, EMERALD_400),
            ]
            for idx, (line, t_show, col) in enumerate(cmd_lines):
                if t >= t_show:
                    lp = ease_out_cubic((t - t_show) / 0.35)
                    d.text((lx0 + 54, term_y0 + 56 + idx * 46), line, font=safe_mono(line, 16), fill=(*col, int(255 * lp)))

            # Right Panel: Air-Gap Dual-Arch Installer & Prompt-Free Redacted Evidence
            p_r = ease_out_cubic((t - 2.6) / 0.75)
            rx0, ry0, rx1, ry1 = 976, 122, 1824, 922
            draw_rrect_4x(img, (rx0, ry0, rx1, ry1), 22, fill=(10, 21, 44, int(235 * p_r)), outline=(52, 211, 153, int(125 * p_r)), width=2)
            d = ImageDraw.Draw(img, "RGBA")
            if p_r > 0.05:
                d.text((rx0 + 34, ry0 + 30), "断网离线交付与合规边界", font=f_bold(32), fill=(*WHITE, int(255 * p_r)))
                d.text((rx0 + 34, ry0 + 78), "双架构统一安装包 · 60 秒失败自动回滚 · 原始正文零留存", font=f_med(18), fill=(*EMERALD_400, int(240 * p_r)))

                features = [
                    ("x86_64 + aarch64 统一 Installer", "Control 安装即预置异构 Agent 包，内网断网一键纳管全集群，升级失败 60s 自动回滚", CYAN_400, 3.2),
                    ("原始正文零留存 · 密钥自动拦截", "逐请求追踪严禁落盘 Prompt/Response 正文；导出前执行密钥扫描，未脱敏自动拒导", EMERALD_400, 5.0),
                    ("离线证据包与 500 题智力评测", "内嵌 4 类离线分析与统一 500 题分层判分基线，性能与精度协同验收", BLUE_400, 6.8),
                ]
                for i, (ft, fd, col, t0) in enumerate(features):
                    fp = ease_out_cubic((t - t0) / 0.65)
                    if fp <= 0.01:
                        continue
                    fy0 = ry0 + 148 + i * 204 + int((1.0 - fp) * 20)
                    draw_rrect_4x(img, (rx0 + 34, fy0, rx1 - 34, fy0 + 178), 16, fill=(15, 29, 58, int(245 * fp)), outline=(*col, int(125 * fp)), width=1)
                    d = ImageDraw.Draw(img, "RGBA")
                    d.rounded_rectangle((rx0 + 34, fy0 + 20, rx0 + 40, fy0 + 158), radius=3, fill=(*col, int(255 * fp)))
                    d.text((rx0 + 62, fy0 + 26), ft, font=f_bold(24), fill=(*WHITE, int(255 * fp)))
                    # Wrap desc cleanly into 2 lines
                    mid = len(fd) // 2 + 2
                    d.text((rx0 + 62, fy0 + 76), fd[:mid], font=f_reg(18), fill=(*SLATE_400, int(245 * fp)))
                    d.text((rx0 + 62, fy0 + 110), fd[mid:], font=f_reg(18), fill=(*SLATE_400, int(245 * fp)))

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S06")
    print(f"Rendered {out_mp4}")
    return out_mp4


# ==============================================================================
# S07: Cinematic Math Horizon & Brand Outro (9.0s)
# ==============================================================================
def render_s07() -> Path:
    out_mp4 = CLIPS_DIR / "S07_outro_horizon_1080p.mp4"
    dur = 9.0
    n_frames = int(round(dur * FPS))
    proc = start_encoder(str(out_mp4))
    try:
        for fi in range(n_frames):
            t = fi / FPS
            img = DARK_BG.copy()
            draw_formula_watermarks(img, alpha_scale=1.1, drift_x=t * 10.0)
            d = ImageDraw.Draw(img, "RGBA")

            # Subtle horizon glow
            aura = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            ad = ImageDraw.Draw(aura, "RGBA")
            ad.ellipse((W // 2 - 460, 180, W // 2 + 460, 840), fill=(37, 99, 235, 38))
            aura = aura.filter(ImageFilter.GaussianBlur(72))
            img.alpha_composite(aura)

            p1 = ease_out_quint((t - 0.25) / 0.9)
            if p1 > 0.01:
                y_off = int((1.0 - p1) * 20)
                em_x, em_y = W // 2 - 246, 260 + y_off
                img.alpha_composite(EMBLEM_92, (em_x, em_y))
                d = ImageDraw.Draw(img, "RGBA")
                d.text((em_x + 114, em_y + 4), "InferBench", font=f_bold(76), fill=(*WHITE, int(255 * p1)))

            p2 = ease_out_cubic((t - 1.0) / 0.8)
            if p2 > 0.01:
                draw_centered_text(d, W / 2, 418, "推理基准，见数知微", f_bold(62), (*WHITE, int(255 * p2)))

            p3 = ease_out_cubic((t - 2.4) / 0.8)
            if p3 > 0.01:
                draw_centered_text(d, W / 2, 520, "InferBench · 让每一次算力调优都有据可循", f_med(30), (*CYAN_300, int(245 * p3)))

            # Subtle bottom technical strip (strictly above subtitle capsule y=988)
            p4 = ease_out_cubic((t - 3.6) / 0.8)
            if p4 > 0.01:
                draw_rrect_4x(img, (W // 2 - 420, 668, W // 2 + 420, 724), 28, fill=(10, 21, 44, int(215 * p4)), outline=(56, 189, 248, int(105 * p4)), width=1)
                d = ImageDraw.Draw(img, "RGBA")
                draw_centered_text(
                    d, W / 2, 684,
                    "github.com/hrygo/inferbench   ·   MIT License   ·   x86_64 & aarch64",
                    f_mono(17), (*SLATE_400, int(240 * p4)),
                )

            assert proc.stdin is not None
            proc.stdin.write(img.convert("RGB").tobytes())
    finally:
        finish_encoder(proc, "S07")
    print(f"Rendered {out_mp4}")
    return out_mp4


def main() -> None:
    cover_png = render_official_cover()
    s01 = render_s01()
    render_cover_leadin(str(cover_png), str(s01), str(CLIPS_DIR / "S00_cover_1080p.mp4"))
    render_s02()
    render_s03()
    render_s04()
    render_s05()
    render_s06()
    render_s07()
    print("All InferBench 1080p@30fps scenes rendered successfully.")


if __name__ == "__main__":
    main()
