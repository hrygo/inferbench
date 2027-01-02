#!/usr/bin/env python3
"""11-Gate Automated Audit Suite for InferBench 16:9 Pure-Vector HTML/SVG Decks.

Upgrades:
- Exact per-<tspan> font-weight width accumulation & multi-line dy bounding-box handling
- Built-in InferBench Fail-Closed Desensitization Gate (private IPs, internal hostnames,
  private registries, inline tokens, unauthorized branding, CTO title, prompt-leakage meta terms)
- Optional PDF / PNG / Overview checks when iterating in HTML-only preview mode
"""
from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

from deck_svg_core import measure
from deck_tokens import ALLOWED_FONT_SIZES

NS = {"s": "http://www.w3.org/2000/svg"}

LEGACY_GREEN_HEXES = ("#06573a", "#096b47", "#0c7b52", "#10b981", "#6ee7b7")

DEFAULT_FORBIDDEN_META = (
    "谋篇布局", "膜片布局", "统筹导览", "终局裁决", "终局定位", "明白书",
    "已彻底", "纠偏", "逐项核验", "逐项核对", "核验口径",
    "16:9 演示版", "PPT 演示稿",
)

DEFAULT_FORBIDDEN_BRANDING: tuple[str, ...] = ()

DESENSITIZATION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_ipv4_10", re.compile(r"\b10(?:\.\d{1,3}){3}\b")),
    ("private_ipv4_172", re.compile(r"\b172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}\b")),
    ("private_ipv4_192", re.compile(r"\b192\.168(?:\.\d{1,3}){2}\b")),
    ("internal_host_hg", re.compile(r"\bhg-\d{2,4}\b", re.IGNORECASE)),
    ("private_registry", re.compile(r"\b(?:harbor|registry\.(?:corp|internal|local))\.[a-z0-9.-]+\b", re.IGNORECASE)),
    ("inline_token", re.compile(r"(?:INFERBENCH_(?:CLUSTER_)?TOKEN|Authorization:\s*Bearer)\s*[=:]?\s*[A-Za-z0-9._\-]{12,}")),
    ("cto_title", re.compile(r"\bCTO\b")),
]


def _read_png_size(path: Path) -> tuple[int, int]:
    """Read PNG (width, height) from its IHDR header using stdlib only."""
    with path.open("rb") as fh:
        header = fh.read(24)
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        return (0, 0)
    w, h = struct.unpack(">II", header[16:24])
    return (int(w), int(h))


def _visible_html_text(html_raw: str) -> str:
    """Strip inline <script> and <style> blocks before scanning visible HTML copy."""
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html_raw, flags=re.DOTALL | re.IGNORECASE)
    return re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)


def _term_matches(term: str, text: str) -> bool:
    """Match forbidden terms with ASCII word boundaries so e.g. 'CTO' skips 'querySelectorAll'."""
    if not term:
        return False
    prefix = r"(?<![A-Za-z0-9])" if (term[0].isascii() and term[0].isalnum()) else ""
    suffix = r"(?![A-Za-z0-9])" if (term[-1].isascii() and term[-1].isalnum()) else ""
    return bool(re.search(prefix + re.escape(term) + suffix, text, re.IGNORECASE))


def _extract_text_boxes(
    root: ET.Element,
    all_text: list[str],
    all_sizes: Counter[float],
    all_weights: Counter[int],
    all_classes: Counter[str],
    allowed_font_sizes: frozenset[float] | set[float],
    slide_name: str,
    off_scale_hits: list[tuple[str, float, str]],
) -> tuple[list[tuple[float, float, float, float, str]], float]:
    items: list[tuple[float, float, float, float, str]] = []
    min_fs = 999.0

    for t in root.findall(".//s:text", NS):
        x = float(t.attrib.get("x", 0))
        y = float(t.attrib.get("y", 0))
        fs = float(t.attrib.get("font-size", 16))
        cls = t.attrib.get("class", "svg-sans")
        anc = t.attrib.get("text-anchor", "start")
        st = "kpi" if cls == "svg-kpi" else ("code" if cls == "svg-code" else "sans")
        base_fw = int(float(t.attrib.get("font-weight", 400)))
        tspans = list(t)

        if not tspans:
            s = re.sub(r"\s*\n\s*", "", t.text or "").strip()
            if not s:
                continue
            all_text.append(s)
            min_fs = min(min_fs, fs)
            all_sizes[fs] += 1
            all_classes[cls] += 1
            all_weights[base_fw] += 1
            if fs not in allowed_font_sizes:
                off_scale_hits.append((slide_name, fs, s[:40]))
            w = measure(s, fs, base_fw >= 700, style=st, fw=base_fw)
            x0 = x if anc == "start" else (x - w / 2 if anc == "middle" else x - w)
            items.append((y, x0, x0 + w, fs, s))
            continue

        # Group tspans by visual line (supports both inline rich_txt and multi-line dy tspans)
        lines_runs: list[tuple[float, float, list[tuple[str, int, float]]]] = []
        cur_y = y
        cur_x = x
        cur_runs: list[tuple[str, int, float]] = []
        if t.text and t.text.strip():
            cur_runs.append((re.sub(r"\s*\n\s*", "", t.text), base_fw, fs))

        for sp in tspans:
            sp_text = re.sub(r"\s*\n\s*", "", sp.text or "")
            sp_fw = int(float(sp.attrib.get("font-weight", base_fw)))
            sp_fs = float(sp.attrib.get("font-size", fs))
            sp_dy = sp.attrib.get("dy")
            sp_y = sp.attrib.get("y")
            sp_x = sp.attrib.get("x")
            if sp_dy is not None or sp_y is not None:
                if cur_runs:
                    lines_runs.append((cur_y, cur_x, cur_runs))
                    cur_runs = []
                if sp_y is not None:
                    cur_y = float(sp_y)
                elif sp_dy is not None:
                    dy_val = float(re.sub(r"em$", "", sp_dy)) * sp_fs if sp_dy.endswith("em") else float(sp_dy)
                    cur_y += dy_val
                if sp_x is not None:
                    cur_x = float(sp_x)
            if sp_text:
                cur_runs.append((sp_text, sp_fw, sp_fs))
        if cur_runs:
            lines_runs.append((cur_y, cur_x, cur_runs))

        for ly, lx, runs in lines_runs:
            joined = "".join(r[0] for r in runs).strip()
            if not joined:
                continue
            all_text.append(joined)
            all_classes[cls] += 1
            line_w = 0.0
            max_fs_line = 0.0
            for seg, r_fw, r_fs in runs:
                min_fs = min(min_fs, r_fs)
                max_fs_line = max(max_fs_line, r_fs)
                all_sizes[r_fs] += 1
                all_weights[r_fw] += 1
                if r_fs not in allowed_font_sizes:
                    off_scale_hits.append((slide_name, r_fs, seg[:40]))
                line_w += measure(seg, r_fs, r_fw >= 700, style=st, fw=r_fw)
            x0 = lx if anc == "start" else (lx - line_w / 2 if anc == "middle" else lx - line_w)
            items.append((ly, x0, x0 + line_w, max_fs_line, joined))

    return items, min_fs


def run_audit(
    svg_dir: Path,
    html_path: Path,
    expected_slides: int,
    pdf_path: Path | None = None,
    png_dir: Path | None = None,
    overview_path: Path | None = None,
    min_font_size: float = 14.5,
    binary_gib_only: bool = False,
    required_facts: list[str] | None = None,
    forbidden_terms: list[str] | None = None,
    allowed_font_sizes: frozenset[float] | set[float] = ALLOWED_FONT_SIZES,
    allow_legacy_green: bool = False,
    skip_desensitization: bool = False,
) -> bool:
    svg_files = sorted(Path(svg_dir).glob("slide_*.svg"))
    if len(svg_files) != expected_slides:
        raise AssertionError(f"Expected {expected_slides} SVGs in {svg_dir}, found {len(svg_files)}")

    req_facts = list(required_facts or [])
    forb_list = list(DEFAULT_FORBIDDEN_META) + list(DEFAULT_FORBIDDEN_BRANDING)
    for term in forbidden_terms or []:
        if term not in forb_list:
            forb_list.append(term)

    all_text: list[str] = []
    total_collisions = 0
    total_overflows = 0
    min_fs_global = 999.0
    off_scale_hits: list[tuple[str, float, str]] = []
    filter_hits: list[str] = []
    legacy_green_hits: list[tuple[str, str]] = []
    desens_hits: list[tuple[str, str, str]] = []
    all_weights: Counter[int] = Counter()
    all_classes: Counter[str] = Counter()
    all_sizes: Counter[float] = Counter()

    for sf in svg_files:
        raw = sf.read_text(encoding="utf-8")
        raw_low = raw.lower()
        if not allow_legacy_green:
            for hx in LEGACY_GREEN_HEXES:
                if hx in raw_low:
                    legacy_green_hits.append((sf.name, hx))

        root = ET.fromstring(raw)
        if root.attrib.get("viewBox") != "0 0 1920 1080":
            raise AssertionError(f"{sf.name}: bad viewBox={root.attrib.get('viewBox')!r}")
        filters = [n for n in root.iter() if n.tag.split("}")[-1] in ("filter", "feDropShadow")]
        if filters:
            filter_hits.append(sf.name)

        items, sf_min_fs = _extract_text_boxes(
            root, all_text, all_sizes, all_weights, all_classes, allowed_font_sizes, sf.name, off_scale_hits
        )
        min_fs_global = min(min_fs_global, sf_min_fs)

        cols = []
        for i in range(len(items)):
            y1, a1, b1, f1, t1 = items[i]
            for j in range(i + 1, len(items)):
                y2, a2, b2, f2, t2 = items[j]
                if abs(y1 - y2) < max(f1, f2) * 0.88 and not (b1 <= a2 - 1.5 or b2 <= a1 - 1.5):
                    cols.append((y1, a1, b1, t1, y2, a2, b2, t2))
        ovfs = [(y, a, b, s) for y, a, b, _fs, s in items if a < 20 or b > 1900 or y > 1076]
        total_collisions += len(cols)
        total_overflows += len(ovfs)
        status = "PASS" if (not cols and not ovfs) else "FAIL"
        print(f"  [{status}] {sf.name}: texts={len(items)}, collisions={len(cols)}, overflows={len(ovfs)}")
        for c in cols[:8]:
            print(f"      COLLIDE y={c[0]:.1f}/{c[4]:.1f}: [{c[1]:.0f}..{c[2]:.0f}] {c[3]!r} <-> [{c[5]:.0f}..{c[6]:.0f}] {c[7]!r}")
        for o in ovfs[:8]:
            print(f"      OVERFLOW y={o[0]:.1f}: [{o[1]:.1f}..{o[2]:.1f}] {o[3]!r}")

    blob = "\n".join(all_text)
    missing = [k for k in req_facts if k not in blob]
    html_raw = Path(html_path).read_text(encoding="utf-8")
    html_low = html_raw.lower()
    if not allow_legacy_green:
        for hx in LEGACY_GREEN_HEXES:
            if hx in html_low:
                legacy_green_hits.append((Path(html_path).name, hx))
    html_visible = _visible_html_text(html_raw)
    forb_hits = [tok for tok in forb_list if _term_matches(tok, blob) or _term_matches(tok, html_visible)]
    gb_leaks = re.findall(r"\b\d+(?:\.\d+)?\s*(?:GB|MB|KB)\b", blob) if binary_gib_only else []

    if not skip_desensitization:
        for label, pat in DESENSITIZATION_PATTERNS:
            for src_name, src_txt in (("slides_text", blob), (Path(html_path).name, html_raw)):
                for m in pat.findall(src_txt):
                    desens_hits.append((src_name, label, str(m)))

    png_ok = True
    png_msg = "skipped (HTML-only mode)"
    if png_dir is not None:
        png_files = sorted(Path(png_dir).glob("slide_*.png"))
        png_ok = len(png_files) == expected_slides
        for i in range(1, expected_slides + 1):
            p = Path(png_dir) / f"slide_{i:02d}.png"
            if not p.exists():
                png_ok = False
            else:
                if _read_png_size(p) != (3840, 2160):
                    png_ok = False
        if overview_path is not None and not Path(overview_path).exists():
            png_ok = False
        png_msg = f"{expected_slides}x 4K PNGs (3840x2160)" + (" + Overview PNG verified" if overview_path else " verified")

    pdf_ok = True
    pdf_msg = "skipped (HTML-only mode)"
    if pdf_path is not None:
        pdf_bytes = Path(pdf_path).read_bytes()
        pdf_pages = len(re.findall(rb"/Type\s*/Page\b", pdf_bytes))
        pdf_ok = pdf_pages == expected_slides
        pdf_msg = f"Pure-Vector PDF pages={pdf_pages} ({len(pdf_bytes):,} bytes)"

    checks = [
        (total_collisions == 0, f"1. Total collisions across {expected_slides} slides: {total_collisions}"),
        (total_overflows == 0, f"2. Total overflows across {expected_slides} slides: {total_overflows}"),
        (min_fs_global >= min_font_size, f"3. Minimum font-size across {expected_slides} slides: {min_fs_global:.1f}px (floor >= {min_font_size:.1f}px)"),
        (not off_scale_hits, f"4. Strict type-scale check: off-scale={len(off_scale_hits)} {off_scale_hits[:5]}"),
        (not filter_hits and not legacy_green_hits, f"5. Vector & token purity: raster_filters={filter_hits}, legacy_greens={legacy_green_hits}"),
        (not missing, f"6. Verified facts check ({len(req_facts) - len(missing)}/{len(req_facts)}). Missing: {missing}"),
        (not forb_hits, f"7. Forbidden & anti-prompt-leakage gate: {forb_hits}"),
        (not gb_leaks, f"8. Unit radix consistency (binary_gib_only={binary_gib_only}): leaks={gb_leaks}"),
        (png_ok, f"9. 4K PNG & overview check: {png_msg}"),
        (pdf_ok, f"10. PDF page count check: {pdf_msg}"),
        (not desens_hits, f"11. InferBench desensitization gate: hits={desens_hits[:6]}"),
    ]

    for ok, msg in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] {msg}")
    print(f"[INFO] Typography ladder: sizes={dict(sorted(all_sizes.items()))}")
    print(f"[INFO] Weights={dict(sorted(all_weights.items()))}, classes={dict(sorted(all_classes.items()))}")

    return all(ok for ok, _ in checks)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 11-gate audit on an InferBench 16:9 HTML/SVG deck.")
    parser.add_argument("--svg-dir", required=True, type=Path)
    parser.add_argument("--html", required=True, type=Path)
    parser.add_argument("--pdf", type=Path, default=None)
    parser.add_argument("--png-dir", type=Path, default=None)
    parser.add_argument("--overview", type=Path, default=None)
    parser.add_argument("--expected-slides", required=True, type=int)
    parser.add_argument("--min-font-size", default=14.5, type=float)
    parser.add_argument("--binary-gib-only", action="store_true")
    parser.add_argument("--spec", type=Path, default=None, help="Optional JSON with required_facts & forbidden_terms")
    args = parser.parse_args()

    spec_data: dict[str, Any] = {}
    if args.spec:
        spec_data = json.loads(args.spec.read_text(encoding="utf-8"))

    ok = run_audit(
        svg_dir=args.svg_dir,
        html_path=args.html,
        pdf_path=args.pdf,
        png_dir=args.png_dir,
        overview_path=args.overview,
        expected_slides=args.expected_slides,
        min_font_size=args.min_font_size,
        binary_gib_only=args.binary_gib_only or bool(spec_data.get("binary_gib_only", False)),
        required_facts=spec_data.get("required_facts", []),
        forbidden_terms=spec_data.get("forbidden_terms", []),
        allow_legacy_green=bool(spec_data.get("allow_legacy_green", False)),
    )
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
