"""
XiaoYuan Promo Video Production Kit (promo_kit)
Reusable Apple-Keynote / VisionOS-grade 16:9 1080p@30fps rendering, audio-sync,
SFX synthesis, and cinema-grade subtitle toolkit.
"""
from .engine import (
    FFMPEG,
    FPS,
    HAS_MPS,
    HAS_VT,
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
    load_rgba,
    load_rgba_trimmed,
    render_cover_leadin,
    smooth_retime_frames,
    start_encoder,
    subpixel_zoom,
)
from .sfx import SfxMixer
from .ui import (
    draw_centered_text,
    draw_centered_v_text,
    draw_check,
    draw_chevron_down,
    draw_chevron_right,
    draw_cursor,
    draw_frosted_card,
    draw_gradient_pill,
    draw_warn_tri,
    make_porcelain_bg,
    make_soft_shadow_box,
)

__all__ = [
    "W", "H", "FPS", "FFMPEG", "HAS_MPS", "HAS_VT",
    "f_bold", "f_med", "f_reg", "f_mono",
    "load_rgba", "load_rgba_trimmed",
    "ease_out_cubic", "ease_out_quint", "ease_in_out_cubic", "lerp",
    "subpixel_zoom", "smooth_retime_frames", "start_encoder", "finish_encoder", "render_cover_leadin",
    "draw_centered_text", "draw_centered_v_text", "draw_frosted_card", "draw_gradient_pill",
    "draw_check", "draw_warn_tri", "draw_chevron_right", "draw_chevron_down", "draw_cursor",
    "make_porcelain_bg", "make_soft_shadow_box",
    "SfxMixer",
]
