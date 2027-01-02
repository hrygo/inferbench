#!/usr/bin/env python3
"""Synchronized 16:9 HTML + Pure-Vector PDF + 4K PNG + Overview + Token Specimen Builder."""
from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape as html_escape

from deck_svg_core import serialize_svg
from deck_tokens import CHROME, FONT_FAMILIES, GRID, PRESETS, PRIMITIVES, STATUS, TYPE_SCALE, get_preset, verify_tokens

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore[assignment]


@dataclass(frozen=True)
class SlideArtifact:
    title: str
    note: str
    svg_root: ET.Element


@dataclass(frozen=True)
class ChapterTab:
    id: str
    label: str
    icon_key: str
    pages: list[int]


def make_favicon_data_uri(primary: str = "#003584", accent: str = "#0F7E8C", highlight: str = "#8FD0EE") -> str:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="#002663"/><stop offset="60%" stop-color="{primary}"/>'
        f'<stop offset="100%" stop-color="{accent}"/></linearGradient></defs>'
        '<rect x="1" y="1" width="30" height="30" rx="7" fill="url(#g)"/>'
        f'<rect x="7" y="7" width="18" height="18" rx="3.5" fill="none" stroke="{highlight}" stroke-width="1.8"/>'
        '<rect x="11.5" y="11.5" width="9" height="9" rx="1.8" fill="#FFFFFF" fill-opacity="0.92"/>'
        f'<path d="M12 3.5v3.5M16 3.5v3.5M20 3.5v3.5M12 25v3.5M16 25v3.5M20 25v3.5'
        f'M3.5 12h3.5M3.5 16h3.5M3.5 20h3.5M25 12h3.5M25 16h3.5M25 20h3.5"'
        f' stroke="{highlight}" stroke-width="1.6" stroke-linecap="round"/></svg>'
    )
    return "data:image/svg+xml," + quote(svg)


UI_ICONS: dict[str, str] = {
    "brand": '<svg class="ico-brand" viewBox="0 0 24 24" aria-hidden="true"><rect x="2" y="2" width="20" height="20" rx="5" fill="#003584"/><rect x="6.5" y="6.5" width="11" height="11" rx="2" fill="none" stroke="#8FD0EE" stroke-width="1.6"/><rect x="9.5" y="9.5" width="5" height="5" rx="1" fill="#FFFFFF"/><path d="M9.5 4v2.5M14.5 4v2.5M9.5 17.5V20M14.5 17.5V20M4 9.5h2.5M4 14.5h2.5M17.5 9.5H20M17.5 14.5H20" stroke="#8FD0EE" stroke-width="1.4" stroke-linecap="round"/></svg>',
    "prev": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12.5 4.5L7 10l5.5 5.5"/></svg>',
    "next": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7.5 4.5L13 10l-5.5 5.5"/></svg>',
    "grid": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="5.5" height="5.5" rx="1.2"/><rect x="11.5" y="3" width="5.5" height="5.5" rx="1.2"/><rect x="3" y="11.5" width="5.5" height="5.5" rx="1.2"/><rect x="11.5" y="11.5" width="5.5" height="5.5" rx="1.2"/></svg>',
    "notes": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="3" width="13" height="14" rx="2"/><path d="M6.8 7.2h6.4M6.8 10.4h6.4M6.8 13.6h4"/></svg>',
    "full": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 7.5V3.5h4M16.5 7.5V3.5h-4M3.5 12.5v4h4M16.5 12.5v4h-4"/></svg>',
    "png": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3.5" width="14" height="13" rx="2"/><circle cx="7.3" cy="7.8" r="1.2" fill="currentColor" stroke="none"/><path d="M4.2 14.5l3.6-3.8 2.6 2.5 2-2 3.4 3.3"/></svg>',
    "pdf": '<svg class="ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 3.2v9.2M6.8 9.4L10 12.6l3.2-3.2"/><path d="M3.8 14.2v1.6a1.2 1.2 0 0 0 1.2 1.2h10a1.2 1.2 0 0 0 1.2-1.2v-1.6"/></svg>',
    "tab_cover": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" aria-hidden="true"><polygon points="10,2.6 12.3,7.3 17.5,8 13.7,11.6 14.6,16.8 10,14.3 5.4,16.8 6.3,11.6 2.5,8 7.7,7.3"/></svg>',
    "tab_toc": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="10,3 17.5,6.8 10,10.6 2.5,6.8"/><path d="M2.5 10.4L10 14.2l7.5-3.8M2.5 13.8L10 17.6l7.5-3.8"/></svg>',
    "tab_hw": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="5" y="5" width="10" height="10" rx="2"/><rect x="8" y="8" width="4" height="4" rx="0.7" fill="currentColor" fill-opacity="0.25"/><path d="M8 2.5V5M12 2.5V5M8 15v2.5M12 15v2.5M2.5 8H5M2.5 12H5M15 8h2.5M15 12h2.5"/></svg>',
    "tab_arch": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" aria-hidden="true"><path d="M10 5.5L5.2 10l4.8 4.5 4.8-4.5z" stroke-opacity="0.65"/><circle cx="10" cy="4.5" r="2"/><circle cx="4.8" cy="10" r="2"/><circle cx="15.2" cy="10" r="2"/><circle cx="10" cy="15.5" r="2" fill="currentColor"/></svg>',
    "tab_topo": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" aria-hidden="true"><rect x="2.6" y="4" width="5.8" height="12" rx="1.6"/><rect x="11.6" y="4" width="5.8" height="12" rx="1.6"/><path d="M8.4 8h3.2M8.4 12h3.2"/></svg>',
    "tab_perf": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.5 14.5A7 7 0 1 1 16.5 14.5"/><path d="M10 12.6L13.8 8.2"/><circle cx="10" cy="12.6" r="1.4" fill="currentColor"/></svg>',
    "tab_eng": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" aria-hidden="true"><circle cx="10" cy="10" r="2.8"/><circle cx="10" cy="10" r="6" stroke-dasharray="2.6 2.2"/><path d="M10 2.4v2M10 15.6v2M2.4 10h2M15.6 10h2"/></svg>',
    "tab_prod": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 2.6l6.2 2.6v4.6c0 3.7-2.6 6.3-6.2 7.6-3.6-1.3-6.2-3.9-6.2-7.6V5.2L10 2.6z"/><path d="M7.4 10.1l1.8 1.9 3.5-3.7"/></svg>',
    "tab_generic": '<svg class="tab-ico" viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="4" width="13" height="12" rx="2"/><path d="M7 8h6M7 12h4"/></svg>',
}


def _find_rsvg_convert() -> str | None:
    found = shutil.which("rsvg-convert")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/rsvg-convert", "/usr/local/bin/rsvg-convert"):
        if Path(candidate).is_file():
            return candidate
    return None


def _namespace_inline_svg(svg_str: str, slide_index: int) -> str:
    prefix = f"s{slide_index:02d}_"
    out = re.sub(r'id="([^"]+)"', rf'id="{prefix}\1"', svg_str)
    out = re.sub(r"url\(#([^)]+)\)", rf"url(#{prefix}\1)", out)
    out = re.sub(r'(xlink:)?href="#([^"]+)"', rf'\1href="#{prefix}\2"', out)
    return out


def _auto_chapter_tabs(slides: list[SlideArtifact]) -> list[ChapterTab]:
    tabs: list[ChapterTab] = []
    for idx, sl in enumerate(slides, start=1):
        short = re.sub(r"^\d+\s*[·.\-]\s*", "", sl.title).strip()[:6] or f"第{idx}页"
        ico = "tab_cover" if idx == 1 else "tab_generic"
        tabs.append(ChapterTab(id=f"p{idx:02d}", label=short, icon_key=ico, pages=[idx]))
    return tabs


def build_interactive_html(
    deck_title: str,
    slides_meta: list[dict[str, str]],
    chapter_tabs: list[ChapterTab],
    preset_id: str = "ib_teal",
    download_prefix: str = "deck_slide",
) -> str:
    n = len(slides_meta)
    theme = get_preset(preset_id)
    sa, sb = theme.series_a, theme.series_b
    favicon_uri = make_favicon_data_uri(sa.ink_strong, sb.primary, PRIMITIVES["ib_blue"]["300"])

    slides_html = []
    grid_html = []
    for idx, sm in enumerate(slides_meta, start=1):
        active_cls = " active" if idx == 1 else ""
        slides_html.append(
            f'<section class="slide-frame{active_cls}" data-slide="{idx}" aria-label="第 {idx} 页：{html_escape(sm["title"])}">\n'
            f'  <div class="slide-svg-box">{sm["inline_svg"]}</div>\n'
            f"</section>"
        )
        grid_html.append(
            f'<button type="button" class="thumb-card{active_cls}" data-go="{idx}" onclick="goSlide({idx}); toggleGrid(false);">\n'
            f'  <div class="thumb-preview">{sm["inline_svg"]}</div>\n'
            f'  <div class="thumb-cap"><span class="thumb-no">{idx:02d}</span><span>{html_escape(sm["title"])}</span></div>\n'
            f"</button>"
        )

    tabs_html = []
    for tab in chapter_tabs:
        first_p = tab.pages[0]
        p_csv = ",".join(str(p) for p in tab.pages)
        is_first = " active" if 1 in tab.pages else ""
        ico_svg = UI_ICONS.get(tab.icon_key, UI_ICONS["tab_generic"])
        pills_html = "".join(
            f'<button type="button" class="tab-pg{" active" if p == 1 else ""}" data-tab-pg="{p}" '
            f'title="{html_escape(slides_meta[p - 1]["title"])}" '
            f'onclick="event.stopPropagation(); goSlide({p});">{p:02d}</button>'
            for p in tab.pages
        )
        tabs_html.append(
            f'<div class="tab-group{is_first}" data-tab="{html_escape(tab.id)}" data-pages="{p_csv}" role="tab" '
            f'aria-selected="{"true" if 1 in tab.pages else "false"}" onclick="goSlide({first_p})">\n'
            f'  <span class="tab-head">{ico_svg}<span class="tab-name">{html_escape(tab.label)}</span></span>\n'
            f'  <span class="tab-pages">{pills_html}</span>\n'
            f"</div>"
        )

    notes_json = json.dumps([sm["note"] for sm in slides_meta], ensure_ascii=False)
    titles_json = json.dumps([sm["title"] for sm in slides_meta], ensure_ascii=False)
    dl_prefix_js = json.dumps(download_prefix, ensure_ascii=False)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <link rel="icon" type="image/svg+xml" href="{favicon_uri}" />
  <title>{html_escape(deck_title)}</title>
  <style>
    :root {{
      color-scheme: light;
      --ib-blue: {sa.ink_strong};
      --ib-blue-mid: {sa.primary};
      --ib-accent: {sb.primary};
      --ib-sky: {PRIMITIVES["ib_blue"]["300"]};
      --ib-pale: {PRIMITIVES["ib_blue"]["50"]};
      --ib-tint: {sa.surface_tint};
      --ib-line: {sa.border_subtle};
      --ib-border: {sa.border_strong};
      --ib-ink: {CHROME["ink_primary"]};
      --ib-white: {CHROME["card_bg"]};
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html, body {{
      height: 100%;
      background: linear-gradient(135deg, #E7EFF9 0%, #F4F7FB 55%, {sb.surface_outer} 100%);
      color: var(--ib-ink);
      font-family: -apple-system, 'Avenir Next', 'PingFang SC', 'Hiragino Sans GB', 'Noto Sans CJK SC', sans-serif;
      -webkit-font-smoothing: antialiased;
      overflow: hidden;
    }}
    .deck-shell {{ display: flex; flex-direction: column; height: 100vh; width: 100vw; }}
    .topbar {{
      position: relative; flex-shrink: 0; z-index: 42;
      background: rgba(255, 255, 255, 0.97);
      backdrop-filter: blur(10px);
      border-bottom: 1px solid #DCE5F0;
      padding: 8px 18px 7px;
      display: flex; align-items: center; justify-content: space-between; gap: 10px;
    }}
    .topbar::before {{
      content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px;
      background: linear-gradient(90deg, var(--ib-blue) 0%, var(--ib-blue-mid) 72%, var(--ib-sky) 100%);
    }}
    .tb-left {{ display: flex; align-items: center; gap: 9px; min-width: 0; }}
    .ico-brand {{ width: 24px; height: 24px; flex-shrink: 0; display: block; }}
    .ico {{ width: 15px; height: 15px; flex-shrink: 0; display: block; }}
    .tb-title {{ font-size: 15px; font-weight: 700; color: var(--ib-blue); white-space: nowrap; }}
    .tb-sep {{ color: var(--ib-line); }}
    .tb-cur {{ font-size: 14px; font-weight: 600; color: #334155; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 340px; }}
    .tb-mid, .tb-right {{ display: flex; align-items: center; gap: 6px; flex-shrink: 0; }}
    .counter {{
      font-size: 14px; font-weight: 700; color: var(--ib-blue);
      background: var(--ib-pale); border: 1px solid var(--ib-line);
      padding: 4px 11px; border-radius: 7px; font-variant-numeric: tabular-nums;
      min-width: 76px; text-align: center;
    }}
    .btn {{
      display: inline-flex; align-items: center; gap: 5px;
      min-height: 31px; border: 1px solid var(--ib-line);
      background: var(--ib-white); color: var(--ib-ink);
      font-size: 13.5px; font-weight: 500; padding: 4px 10px; border-radius: 7px;
      cursor: pointer; font-family: inherit; white-space: nowrap;
      box-shadow: 0 1.5px 0 rgba(11, 19, 32, 0.08);
      transition: background-color 0.14s ease, border-color 0.14s ease, color 0.14s ease;
    }}
    .btn:hover {{ background: var(--ib-pale); border-color: var(--ib-border); color: var(--ib-blue); }}
    .btn:focus-visible {{ outline: 2px solid var(--ib-blue); outline-offset: 2px; }}
    .btn.active {{ background: var(--ib-tint); border-color: var(--ib-blue); color: var(--ib-blue); font-weight: 700; }}
    .btn-primary {{ background: var(--ib-blue); border-color: var(--ib-blue); color: var(--ib-white); font-weight: 600; }}
    .btn-primary:hover {{ background: var(--ib-blue-mid); border-color: var(--ib-blue-mid); color: var(--ib-white); }}

    .tabbar {{
      flex-shrink: 0; z-index: 40;
      background: rgba(246, 250, 253, 0.96);
      border-bottom: 1px solid var(--ib-line);
      box-shadow: 0 3px 12px rgba(0, 53, 132, 0.05);
      padding: 6px 18px;
      display: flex; align-items: center; justify-content: center; gap: 7px;
      overflow-x: auto; scrollbar-width: none;
    }}
    .tabbar::-webkit-scrollbar {{ display: none; }}
    .tab-group {{
      position: relative;
      display: inline-flex; align-items: center; gap: 6px;
      padding: 4px 7px 4px 9px;
      border-radius: 9px; border: 1px solid #D5E2F0;
      background: var(--ib-white); color: #334155;
      cursor: pointer; white-space: nowrap; flex-shrink: 0;
      transition: border-color 0.14s ease, background-color 0.14s ease, color 0.14s ease;
    }}
    .tab-group:hover {{ border-color: var(--ib-border); background: var(--ib-pale); color: var(--ib-blue); }}
    .tab-group.active {{
      border-color: var(--ib-blue); background: var(--ib-pale); color: var(--ib-blue);
      box-shadow: 0 2px 0 rgba(0, 53, 132, 0.12);
    }}
    .tab-group.active::after {{
      content: ""; position: absolute; left: 10px; right: 10px; bottom: -1px; height: 2.5px;
      background: var(--ib-blue); border-radius: 2px;
    }}
    .tab-head {{ display: inline-flex; align-items: center; gap: 5px; font-size: 13px; font-weight: 600; }}
    .tab-group.active .tab-head {{ font-weight: 700; color: var(--ib-blue); }}
    .tab-ico {{ width: 15px; height: 15px; flex-shrink: 0; color: #475467; }}
    .tab-group:hover .tab-ico, .tab-group.active .tab-ico {{ color: var(--ib-blue); }}
    .tab-pages {{ display: inline-flex; align-items: center; gap: 3px; }}
    .tab-pg {{
      border: 1px solid #D8E4F0; background: #F4F7FB; color: #475467;
      font-size: 12px; font-weight: 700; font-variant-numeric: tabular-nums;
      min-width: 24px; height: 22px; padding: 0 5px;
      border-radius: 5px; cursor: pointer; font-family: inherit;
    }}
    .tab-pg:hover {{ background: var(--ib-tint); border-color: var(--ib-border); color: var(--ib-blue); }}
    .tab-pg.active {{ background: var(--ib-blue); border-color: var(--ib-blue); color: var(--ib-white); }}

    .stage {{
      flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center;
      padding: 14px 22px 12px; position: relative;
    }}
    .slide-frame {{
      display: none;
      width: min(calc(100vw - 44px), calc((100vh - 148px) * 16 / 9));
      aspect-ratio: 16 / 9;
      background: var(--ib-white);
      border-radius: 14px; overflow: hidden;
      border: 1px solid rgba(127, 170, 212, 0.55);
      box-shadow: 0 18px 46px rgba(0, 38, 99, 0.14), 0 4px 14px rgba(11, 19, 32, 0.07);
    }}
    .slide-frame.active {{ display: block; }}
    .slide-svg-box, .slide-svg-box svg {{ width: 100%; height: 100%; display: block; }}
    .progress-bar {{ height: 4px; background: rgba(0, 53, 132, 0.10); flex-shrink: 0; }}
    .progress-fill {{
      height: 100%; width: {100.0 / max(n, 1):.2f}%;
      background: linear-gradient(90deg, var(--ib-blue), var(--ib-accent));
      transition: width 0.2s ease;
    }}
    .notes-drawer {{
      display: none; flex-shrink: 0; background: rgba(255, 255, 255, 0.97);
      border-top: 1px solid var(--ib-line); padding: 12px 24px 14px; max-height: 170px; overflow-y: auto;
    }}
    .notes-drawer.show {{ display: block; }}
    .notes-head {{ font-size: 13.5px; font-weight: 700; color: var(--ib-blue); margin-bottom: 6px; }}
    .notes-body {{ font-size: 14.5px; line-height: 1.65; color: #1D2939; white-space: pre-line; }}
    .grid-overlay {{
      display: none; position: fixed; inset: 92px 0 0 0; z-index: 50;
      background: rgba(238, 245, 251, 0.97); backdrop-filter: blur(10px); overflow-y: auto; padding: 24px 32px 48px;
    }}
    .grid-overlay.show {{ display: block; }}
    .grid-wrap {{ max-width: 1680px; margin: 0 auto; display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 20px; }}
    .thumb-card {{
      border: 2px solid var(--ib-line); border-radius: 12px; overflow: hidden;
      background: var(--ib-white); cursor: pointer; text-align: left; padding: 0;
      box-shadow: 0 6px 18px rgba(0, 38, 99, 0.08); transition: transform 0.14s ease, border-color 0.14s ease;
    }}
    .thumb-card:hover {{ transform: translateY(-2px); border-color: var(--ib-blue); }}
    .thumb-card.active {{ border-color: var(--ib-blue); box-shadow: 0 0 0 3px rgba(0, 53, 132, 0.18); }}
    .thumb-preview {{ aspect-ratio: 16 / 9; width: 100%; overflow: hidden; pointer-events: none; }}
    .thumb-preview svg {{ width: 100%; height: 100%; display: block; }}
    .thumb-cap {{ padding: 8px 12px; font-size: 13px; font-weight: 600; color: var(--ib-ink); display: flex; align-items: center; gap: 8px; border-top: 1px solid #DCE5F0; }}
    .thumb-no {{ background: var(--ib-pale); color: var(--ib-blue); font-size: 12px; font-weight: 700; padding: 2px 7px; border-radius: 5px; font-variant-numeric: tabular-nums; }}
    .toast {{
      position: fixed; bottom: 22px; right: 24px; z-index: 80;
      background: var(--ib-blue); color: var(--ib-white);
      padding: 9px 16px; border-radius: 8px; font-size: 13px; font-weight: 600;
      opacity: 0; pointer-events: none; transition: opacity 0.2s ease;
    }}
    .toast.show {{ opacity: 1; }}
    body.fs-mode .topbar, body.fs-mode .tabbar {{ display: none; }}
    body.fs-mode .stage {{ padding: 0; background: #0B1320; }}
    body.fs-mode .slide-frame {{ width: min(100vw, calc(100vh * 16 / 9)); border-radius: 0; border: none; box-shadow: none; }}

    @page {{ size: 1920px 1080px; margin: 0; }}
    @media print {{
      html, body {{ width: 1920px; height: auto; overflow: visible !important; background: #FFFFFF !important; }}
      .topbar, .tabbar, .progress-bar, .notes-drawer, .grid-overlay, .toast {{ display: none !important; }}
      .deck-shell, .stage {{ display: block !important; padding: 0 !important; height: auto !important; width: 1920px !important; }}
      .slide-frame {{
        display: block !important; width: 1920px !important; height: 1080px !important;
        border: none !important; border-radius: 0 !important; box-shadow: none !important;
        page-break-after: always; break-after: page; overflow: hidden;
      }}
      .slide-frame:last-child {{ page-break-after: auto; break-after: auto; }}
    }}
  </style>
</head>
<body>
  <div class="deck-shell">
    <header class="topbar">
      <div class="tb-left">
        {UI_ICONS["brand"]}
        <span class="tb-title">{html_escape(deck_title)}</span>
        <span class="tb-sep">|</span>
        <span class="tb-cur" id="curTitle">{html_escape(slides_meta[0]["title"])}</span>
      </div>
      <div class="tb-mid">
        <button type="button" class="btn" onclick="stepSlide(-1)" title="上一页 (←)">{UI_ICONS["prev"]}<span>上一页</span></button>
        <span class="counter" id="slideCounter">01 / {n:02d}</span>
        <button type="button" class="btn" onclick="stepSlide(1)" title="下一页 (→ / Space)"><span>下一页</span>{UI_ICONS["next"]}</button>
      </div>
      <div class="tb-right">
        <button type="button" class="btn" id="btnGrid" onclick="toggleGrid()" title="全部缩略图总览 (G)">{UI_ICONS["grid"]}<span>总览 (G)</span></button>
        <button type="button" class="btn" id="btnNotes" onclick="toggleNotes()" title="演讲者备注 (N)">{UI_ICONS["notes"]}<span>备注 (N)</span></button>
        <button type="button" class="btn" onclick="toggleFullscreen()" title="全屏放映 (F)">{UI_ICONS["full"]}<span>全屏 (F)</span></button>
        <button type="button" class="btn" onclick="exportCurrentPng()" title="导出当前页 4K PNG">{UI_ICONS["png"]}<span>当页 PNG</span></button>
        <button type="button" class="btn btn-primary" onclick="window.print()" title="浏览器打印/另存为 16:9 矢量 PDF">{UI_ICONS["pdf"]}<span>导出矢量 PDF</span></button>
      </div>
    </header>
    <nav class="tabbar" id="tabbar" role="tablist" aria-label="篇章与页码快捷导航页签">{"".join(tabs_html)}</nav>
    <main class="stage" id="stage">{"".join(slides_html)}</main>
    <aside class="notes-drawer" id="notesDrawer" aria-label="演讲者备注">
      <div class="notes-head">演讲者备注（按 N 切换显示）</div>
      <div class="notes-body" id="notesBody"></div>
    </aside>
    <div class="progress-bar"><div class="progress-fill" id="progressFill"></div></div>
  </div>
  <div class="grid-overlay" id="gridOverlay" aria-label="全部幻灯片缩略图"><div class="grid-wrap">{"".join(grid_html)}</div></div>
  <div class="toast" id="toastBox" role="status" aria-live="polite"></div>
  <script>
    const TOTAL = {n};
    const TITLES = {titles_json};
    const NOTES = {notes_json};
    const DL_PREFIX = {dl_prefix_js};
    let current = 1;
    function showToast(msg) {{
      const el = document.getElementById('toastBox');
      el.textContent = msg; el.classList.add('show');
      clearTimeout(window.__tt); window.__tt = setTimeout(() => el.classList.remove('show'), 2200);
    }}
    function goSlide(idx) {{
      current = Math.max(1, Math.min(TOTAL, idx));
      document.querySelectorAll('.slide-frame').forEach(s => s.classList.toggle('active', Number(s.dataset.slide) === current));
      document.querySelectorAll('.thumb-card').forEach(t => t.classList.toggle('active', Number(t.dataset.go) === current));
      document.querySelectorAll('.tab-pg').forEach(p => p.classList.toggle('active', Number(p.dataset.tabPg) === current));
      document.querySelectorAll('.tab-group').forEach(g => {{
        const pages = g.dataset.pages.split(',').map(Number);
        const isAct = pages.includes(current);
        g.classList.toggle('active', isAct);
        g.setAttribute('aria-selected', isAct ? 'true' : 'false');
        if (isAct && g.scrollIntoView) g.scrollIntoView({{ block: 'nearest', inline: 'nearest' }});
      }});
      document.getElementById('slideCounter').textContent = String(current).padStart(2, '0') + ' / ' + String(TOTAL).padStart(2, '0');
      document.getElementById('curTitle').textContent = TITLES[current - 1];
      document.getElementById('notesBody').textContent = NOTES[current - 1];
      document.getElementById('progressFill').style.width = ((current / TOTAL) * 100).toFixed(2) + '%';
      history.replaceState(null, '', '#slide-' + String(current).padStart(2, '0'));
    }}
    function stepSlide(delta) {{ goSlide(current + delta); }}
    function toggleGrid(force) {{
      const ov = document.getElementById('gridOverlay');
      const on = typeof force === 'boolean' ? force : !ov.classList.contains('show');
      ov.classList.toggle('show', on); document.getElementById('btnGrid').classList.toggle('active', on);
    }}
    function toggleNotes(force) {{
      const dr = document.getElementById('notesDrawer');
      const on = typeof force === 'boolean' ? force : !dr.classList.contains('show');
      dr.classList.toggle('show', on); document.getElementById('btnNotes').classList.toggle('active', on);
    }}
    function toggleFullscreen() {{
      if (!document.fullscreenElement) document.documentElement.requestFullscreen().catch(() => {{}});
      else document.exitFullscreen().catch(() => {{}});
    }}
    document.addEventListener('fullscreenchange', () => document.body.classList.toggle('fs-mode', Boolean(document.fullscreenElement)));
    function exportCurrentPng() {{
      const sec = document.querySelector('.slide-frame.active svg');
      if (!sec) return;
      const clone = sec.cloneNode(true);
      clone.setAttribute('width', '3840'); clone.setAttribute('height', '2160');
      clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
      const raw = '<?xml version="1.0" encoding="UTF-8"?>\\n' + new XMLSerializer().serializeToString(clone);
      const url = URL.createObjectURL(new Blob([raw], {{ type: 'image/svg+xml;charset=utf-8' }}));
      const img = new Image();
      img.onload = () => {{
        const c = document.createElement('canvas'); c.width = 3840; c.height = 2160;
        const ctx = c.getContext('2d'); ctx.fillStyle = '#FFFFFF'; ctx.fillRect(0, 0, 3840, 2160);
        ctx.drawImage(img, 0, 0, 3840, 2160); URL.revokeObjectURL(url);
        c.toBlob(b => {{
          const a = document.createElement('a'); a.href = URL.createObjectURL(b);
          a.download = DL_PREFIX + '_' + String(current).padStart(2, '0') + '_4k.png';
          document.body.appendChild(a); a.click(); document.body.removeChild(a);
          showToast('已导出第 ' + current + ' 页 4K PNG (3840×2160)');
        }}, 'image/png');
      }};
      img.src = url;
    }}
    document.addEventListener('keydown', e => {{
      if (e.key === 'ArrowRight' || e.key === 'PageDown' || e.key === ' ') {{ e.preventDefault(); stepSlide(1); }}
      else if (e.key === 'ArrowLeft' || e.key === 'PageUp') {{ e.preventDefault(); stepSlide(-1); }}
      else if (e.key === 'Home') {{ e.preventDefault(); goSlide(1); }}
      else if (e.key === 'End') {{ e.preventDefault(); goSlide(TOTAL); }}
      else if (e.key === 'g' || e.key === 'G') toggleGrid();
      else if (e.key === 'n' || e.key === 'N') toggleNotes();
      else if (e.key === 'f' || e.key === 'F') toggleFullscreen();
      else if (e.key === 'Escape') toggleGrid(false);
    }});
    const m = location.hash.match(/slide-(\\d+)/);
    goSlide(m ? parseInt(m[1], 10) : 1);
  </script>
</body>
</html>
"""


def build_deck_suite(
    slides: list[SlideArtifact],
    out_dir: Path,
    svg_dir: Path,
    deck_title: str,
    chapter_tabs: list[ChapterTab] | None = None,
    stem: str = "deck",
    preset_id: str = "ib_teal",
    ui_check_png: Path | None = None,
    export_pdf: bool = True,
    export_pngs: bool = True,
    export_overview: bool = True,
) -> dict[str, object]:
    if not slides:
        raise ValueError("slides must not be empty")
    tabs = chapter_tabs if chapter_tabs is not None else _auto_chapter_tabs(slides)
    out_dir = Path(out_dir)
    svg_dir = Path(svg_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    svg_dir.mkdir(parents=True, exist_ok=True)

    out_html = out_dir / f"{stem}.html"
    out_pdf = out_dir / f"{stem}.pdf" if export_pdf else None
    out_png_dir = out_dir / f"{stem}_pngs" if export_pngs else None
    out_overview = out_dir / f"{stem}_overview.png" if (export_pngs and export_overview) else None
    if out_png_dir is not None:
        out_png_dir.mkdir(parents=True, exist_ok=True)
        for stale in out_png_dir.glob("slide_*.png"):
            stale.unlink()
    for stale in svg_dir.glob("slide_*.svg"):
        stale.unlink()

    rsvg_bin = _find_rsvg_convert()
    slides_meta: list[dict[str, str]] = []
    svg_paths: list[Path] = []
    png_paths: list[Path] = []

    for idx, sl in enumerate(slides, start=1):
        svg_file = svg_dir / f"slide_{idx:02d}.svg"
        svg_file.write_text(serialize_svg(sl.svg_root, standalone=True), encoding="utf-8", newline="\n")
        svg_paths.append(svg_file)

        inline_raw = serialize_svg(sl.svg_root, standalone=False)
        slides_meta.append({"title": sl.title, "note": sl.note, "inline_svg": _namespace_inline_svg(inline_raw, idx)})

        if out_png_dir is not None:
            png_file = out_png_dir / f"slide_{idx:02d}.png"
            if rsvg_bin:
                subprocess.run(
                    [rsvg_bin, "-w", "3840", "-h", "2160", "-b", "#FFFFFF", str(svg_file), "-o", str(png_file)],
                    check=True,
                )
            png_paths.append(png_file)

    html_text = build_interactive_html(
        deck_title=deck_title,
        slides_meta=slides_meta,
        chapter_tabs=tabs,
        preset_id=preset_id,
        download_prefix=f"{stem}_slide",
    )
    out_html.write_text(html_text, encoding="utf-8", newline="\n")

    from playwright.sync_api import sync_playwright

    js_errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        if out_png_dir is not None and not rsvg_bin:
            rpage = browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=2)
            for sf, pf in zip(svg_paths, png_paths, strict=True):
                rpage.goto(f"file://{sf.resolve()}", wait_until="load")
                rpage.screenshot(path=str(pf), type="png")
            rpage.close()

        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on("pageerror", lambda e: js_errors.append(str(e)))
        page.on("console", lambda m: js_errors.append(m.text) if m.type == "error" else None)
        page.goto(f"file://{out_html.resolve()}", wait_until="load")

        fav = page.locator('link[rel="icon"]').get_attribute("href")
        if not fav or not fav.startswith("data:image/svg+xml,"):
            raise AssertionError("Missing inline SVG favicon")
        tabbar_h = float(page.locator("#tabbar").evaluate("el => el.getBoundingClientRect().height"))
        if tabbar_h > 56.0:
            raise AssertionError(f"Tabbar wrapped unexpectedly: height={tabbar_h:.1f}px")

        test_pg = min(len(slides), 2)
        if test_pg >= 2:
            page.locator(f'button.tab-pg[data-tab-pg="{test_pg}"]').click()
            page.wait_for_timeout(120)
            expected_counter = f"{test_pg:02d} / {len(slides):02d}"
            got_counter = page.locator("#slideCounter").inner_text().strip()
            if got_counter != expected_counter:
                raise AssertionError(f"Tab click failed: got {got_counter!r}, expected {expected_counter!r}")

        if ui_check_png is not None:
            ui_check_png = Path(ui_check_png)
            ui_check_png.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(ui_check_png))

        if out_pdf is not None:
            page.locator('button.tab-pg[data-tab-pg="1"]').click()
            page.pdf(
                path=str(out_pdf),
                width="1920px",
                height="1080px",
                margin={"top": "0px", "right": "0px", "bottom": "0px", "left": "0px"},
                print_background=True,
                prefer_css_page_size=True,
            )
        browser.close()

    if js_errors:
        raise AssertionError(f"Playwright JS/console errors detected: {js_errors}")

    if out_overview is not None and png_paths:
        if Image is None:
            raise RuntimeError("Pillow is required to render the overview contact sheet PNG")
        n = len(png_paths)
        cols = 1 if n == 1 else (2 if n in (2, 4) else 3)
        rows = math.ceil(n / cols)
        tw, th, pad, gap = 1280, 720, 40, 28
        ov = Image.new("RGB", (pad * 2 + cols * tw + (cols - 1) * gap, pad * 2 + rows * th + (rows - 1) * gap), (235, 242, 250))
        for i, pf in enumerate(png_paths):
            with Image.open(pf) as im:
                ov.paste(im.resize((tw, th), Image.LANCZOS), (pad + (i % cols) * (tw + gap), pad + (i // cols) * (th + gap)))
        ov.save(out_overview, optimize=True)

    return {
        "html": out_html,
        "pdf": out_pdf,
        "png_dir": out_png_dir,
        "overview": out_overview,
        "svg_dir": svg_dir,
        "tabbar_h": tabbar_h,
        "renderer": (rsvg_bin or "playwright-2x") if export_pngs else "skipped",
        "js_errors": js_errors,
    }


def build_token_specimen_html(
    out_path: Path,
    deck_title: str = "InferBench · 16:9 矢量演示设计 Token 语言样张",
    default_preset: str = "ib_teal",
    series_a_name: str = "Series A",
    series_b_name: str = "Series B",
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    audit = verify_tokens()
    preset_vars: dict[str, dict[str, str]] = {}
    for pid, pr in PRESETS.items():
        preset_vars[pid] = {
            "--sa-ink": pr.series_a.ink_strong,
            "--sa-badge": pr.series_a.badge_bg,
            "--sa-card": pr.series_a.surface_card,
            "--sa-tint": pr.series_a.surface_tint,
            "--sa-bd": pr.series_a.border_strong,
            "--sb-ink": pr.series_b.ink_strong,
            "--sb-badge": pr.series_b.badge_bg,
            "--sb-card": pr.series_b.surface_card,
            "--sb-tint": pr.series_b.surface_tint,
            "--sb-bd": pr.series_b.border_strong,
            "--inf-ink": pr.inflection.ink,
            "--inf-bg": pr.inflection.bg,
            "--inf-bd": pr.inflection.border,
            "--p0-ink": STATUS["p0_danger"].ink,
            "--p0-bg": STATUS["p0_danger"].bg,
        }

    fav = make_favicon_data_uri()
    type_rows = "".join(
        f'<tr><td><code>{k}</code></td><td><b>{v["size"]:.1f}px / {v["weight"]}</b></td>'
        f'<td>{v["line_height"]}</td><td>{html_escape(v["role"])}</td>'
        f'<td style="font-size:{min(v["size"], 28.0):.1f}px;font-weight:{v["weight"]};font-family:{FONT_FAMILIES[v["family"]]}">Aa 123 · 示例标题与数据</td></tr>'
        for k, v in TYPE_SCALE.items()
    )
    audit_rows = "".join(
        f'<tr><td><code>{html_escape(r["name"])}</code></td>'
        f'<td><span class="sw" style="background:{r["fg"]}"></span><code>{r["fg"]}</code></td>'
        f'<td><span class="sw" style="background:{r["bg"]}"></span><code>{r["bg"]}</code></td>'
        f'<td><b>{r["ratio"]:.2f}:1</b> (≥ {r["required"]:.1f})</td>'
        f'<td><span class="badge-ok">{html_escape(r["grade"])}</span></td></tr>'
        for r in audit
    )

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <link rel="icon" type="image/svg+xml" href="{fav}" />
  <title>{html_escape(deck_title)}</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ background: #F4F7FB; color: #0B1320; font-family: {FONT_FAMILIES["sans"]}; line-height: 1.55; padding-bottom: 48px; }}
    .hdr {{ background: linear-gradient(90deg, #002663 0%, #003584 60%, #0F4C9C 100%); color: #FFFFFF; padding: 18px 28px; border-top: 3px solid #8FD0EE; display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }}
    .hdr h1 {{ font-size: 22px; font-weight: 700; display: flex; align-items: center; gap: 10px; }}
    .hdr .sub {{ font-size: 14px; color: #D4E6FA; margin-top: 4px; }}
    .switcher {{ display: flex; gap: 8px; }}
    .sw-btn {{ border: 1px solid rgba(255,255,255,0.45); background: rgba(255,255,255,0.12); color: #FFFFFF; padding: 7px 14px; border-radius: 8px; cursor: pointer; font-size: 14px; font-weight: 600; }}
    .sw-btn.active {{ background: #FFFFFF; color: #003584; border-color: #FFFFFF; }}
    .wrap {{ max-width: 1280px; margin: 22px auto 0; padding: 0 20px; display: grid; gap: 20px; }}
    .panel {{ background: #FFFFFF; border: 1px solid #DCE5F0; border-radius: 12px; padding: 20px 22px; box-shadow: 0 2px 0 #C6D8EC; }}
    .panel h2 {{ font-size: 19px; color: #003584; margin-bottom: 14px; }}
    .dual {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }}
    .mcard {{ border-radius: 12px; overflow: hidden; border: 1.5px solid var(--sa-bd); background: var(--sa-card); }}
    .mcard.b {{ border-color: var(--sb-bd); background: var(--sb-card); }}
    .mcard-hdr {{ padding: 12px 16px; background: var(--sa-tint); color: var(--sa-ink); font-weight: 700; font-size: 17px; display: flex; justify-content: space-between; align-items: center; }}
    .mcard.b .mcard-hdr {{ background: var(--sb-tint); color: var(--sb-ink); }}
    .mcard-body {{ padding: 14px 16px; font-size: 15px; color: #1D2939; }}
    .pill {{ display: inline-block; padding: 3px 10px; border-radius: 999px; font-size: 13px; font-weight: 700; color: #FFFFFF; background: var(--sa-badge); }}
    .mcard.b .pill {{ background: var(--sb-badge); }}
    .acc-row {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-top: 14px; }}
    .acc-box {{ padding: 12px 16px; border-radius: 10px; font-size: 14.5px; }}
    .acc-inf {{ background: var(--inf-bg); border: 1px solid var(--inf-bd); color: var(--inf-ink); }}
    .acc-p0 {{ background: var(--p0-bg); border: 1px solid #E8B4B4; color: var(--p0-ink); }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ padding: 8px 10px; border-bottom: 1px solid #EAF0F7; text-align: left; }}
    th {{ background: #F3F7FC; color: #003584; font-weight: 700; }}
    .sw {{ display: inline-block; width: 13px; height: 13px; border-radius: 3px; border: 1px solid rgba(0,0,0,0.18); vertical-align: middle; margin-right: 6px; }}
    .badge-ok {{ background: #EEF8FA; color: #06525E; border: 1px solid #B8DFE5; padding: 2px 8px; border-radius: 999px; font-size: 12.5px; font-weight: 700; }}
  </style>
</head>
<body>
  <header class="hdr">
    <div>
      <h1>{UI_ICONS["brand"]}<span>{html_escape(deck_title)}</span></h1>
      <div class="sub">1920×1080 12 栏栅格（MX={int(GRID["MX"])} · CW={int(GRID["CW"])} · Gutter={int(GRID["GUTTER"])}）· 11 阶大字号硬底线 14.5px · {len(audit)}/{len(audit)} WCAG 2.1 PASS</div>
    </div>
    <div class="switcher">
      <button type="button" class="sw-btn" data-preset="ib_amber" onclick="applyPreset('ib_amber')">方案 A：钴蓝 × 琥珀赭</button>
      <button type="button" class="sw-btn" data-preset="ib_teal" onclick="applyPreset('ib_teal')">方案 B：钴蓝 × 霁青色</button>
    </div>
  </header>
  <main class="wrap">
    <section class="panel">
      <h2>1. 双系列语义对比槽位（Series A vs Series B）</h2>
      <div class="dual">
        <div class="mcard"><div class="mcard-hdr"><span>{html_escape(series_a_name)}（工程钴蓝）</span><span class="pill">圆点曲线 · Series A</span></div><div class="mcard-body">微染卡面与接缝顶栏自动联动，文字对比度达 WCAG AAA。</div></div>
        <div class="mcard b"><div class="mcard-hdr"><span>{html_escape(series_b_name)}（配套对比色）</span><span class="pill">菱形曲线 · Series B</span></div><div class="mcard-body">与 Series A 形成色相、底色与菱形图元三重区分。</div></div>
      </div>
      <div class="acc-row">
        <div class="acc-box acc-inf"><b>拐点与静态阈值辅色（inflection）：</b>专用于标注性能拐点、静态表占用与关键门槛。</div>
        <div class="acc-box acc-p0"><b>P0 红线警示（p0_danger）：</b>严格限定用于停机禁令、OOM 与一票否决故障项。</div>
      </div>
    </section>
    <section class="panel"><h2>2. 11 阶高可读字号标尺（硬底线 14.5px）</h2><table><thead><tr><th>Token</th><th>字号 / 字重</th><th>行高</th><th>语义职责</th><th>预览</th></tr></thead><tbody>{type_rows}</tbody></table></section>
    <section class="panel"><h2>3. WCAG 2.1 自动对比度门禁报告（{len(audit)}/{len(audit)} PASS）</h2><table><thead><tr><th>Token 组合</th><th>前景</th><th>背景</th><th>实测对比度</th><th>等级</th></tr></thead><tbody>{audit_rows}</tbody></table></section>
  </main>
  <script>
    const PRESETS = {json.dumps(preset_vars, ensure_ascii=False)};
    function applyPreset(pid) {{
      const vars = PRESETS[pid] || PRESETS['ib_teal'];
      Object.entries(vars).forEach(([k, v]) => document.documentElement.style.setProperty(k, v));
      document.querySelectorAll('.sw-btn').forEach(b => b.classList.toggle('active', b.dataset.preset === pid));
    }}
    applyPreset({json.dumps(default_preset)});
  </script>
</body>
</html>
"""
    out_path.write_text(html, encoding="utf-8", newline="\n")
    return out_path
