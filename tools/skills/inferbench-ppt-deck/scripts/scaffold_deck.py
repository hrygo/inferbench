#!/usr/bin/env python3
"""Scaffold a starter InferBench 16:9 pure-vector HTML/SVG presentation project.

Supports both `dual_compare` (dual-model / dual-topology A/B duel) and
`single_deep_dive` (single-model tuning or phased upgrade plan).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

SKILL_SCRIPTS_DIR = Path(__file__).resolve().parent

STARTER_DUAL_PY = '''#!/usr/bin/env python3
"""InferBench 16:9 Dual-Comparison Technical Presentation Deck."""
from __future__ import annotations

import sys
from pathlib import Path

SKILL_SCRIPTS = Path(__SKILL_SCRIPTS__)
if str(SKILL_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SKILL_SCRIPTS))

from deck_charts import draw_butterfly_duel, draw_dual_line_chart, draw_hbm_ledger_bar, draw_kpi_strip
from deck_html_builder import ChapterTab, SlideArtifact, build_deck_suite, build_token_specimen_html
from deck_svg_core import (
    BODY, CW, INFRA_BD, INFRA_CARD, INFRA_PLINTH, INFRA_TINT, INK, INK_2,
    MUTED, MX, WHITE, IB_BLUE, IB_RED, IB_RED_BG, IB_RED_BORDER, IB_RED_INK, IB_SKY,
    DeckContext, brand_badge_25d, card_25d, circle, grid_cols, icon, joined_card_25d,
    legend_swatches, line, new_cover_svg, new_slide, pill, rect, rich_txt, txt,
    vs_medallion, wrap_lines,
)
from deck_tokens import verify_tokens

HERE = Path(__file__).resolve().parent
OUT_DIR = Path(__OUT_DIR__)
SVG_DIR = HERE / "svgs"
PRESET_ID = __PRESET_ID__
DECK_TITLE = __DECK_TITLE__

CTX = DeckContext(
    deck_title=DECK_TITLE,
    footer_left=f"{DECK_TITLE} · Arm A vs Arm B",
    footer_right="统一 1024 二进制口径 (KiB/MiB/GiB) · InferBench 脱敏评审稿",
    total_pages=3,
    preset_id=PRESET_ID,
    series_a_name="Arm A · 现网基线",
    series_b_name="Arm B · 调优候选",
)


def slide_01_cover() -> SlideArtifact:
    root = new_cover_svg(CTX)
    sa, sb = CTX.series_a, CTX.series_b
    lx = 68.0
    pill(root, lx, 110.0, "拓扑显存 · Roofline 拐点 · 500 题质量 · 投产门禁", bg=WHITE, fg=IB_BLUE, stroke=sa.border_subtle, fs=16.0, h=40.0, pad_x=20.0, fw=600)
    txt(root, lx, 240.0, "推理架构 A/B 评估", fs=56.0, fill=WHITE, fw=700, letter_spacing=1.0)
    txt(root, lx, 324.0, "单机多卡全栈部署技术蓝本", fs=56.0, fill="#DCEEFF", fw=700, letter_spacing=0.6)
    line(root, lx, 368.0, lx + 296.0, 368.0, stroke=sb.secondary, sw=4.0, linecap="round")
    line(root, lx, 368.0, lx + 148.0, 368.0, stroke=IB_SKY, sw=4.0, linecap="round")
    txt(root, lx, 426.0, "Arm A（现网基线）  vs  Arm B（调优候选）", fs=26.0, fill="#EDF5FF", fw=600)
    txt(root, lx, 472.0, "基于 InferBench S0 预检、Study 记分卡与 500 题智能评测构建的纯矢量技术评审方案", fs=18.0, fill="#C5DCF5", fw=400)

    badges = [
        ("#icon-hbm", "显存基线", "单卡 64.0 GiB HBM · 1024 二进制账本"),
        ("#icon-numa", "拓扑对照", "TP=4 基线 vs DP2+TP2+EP2 候选"),
        ("#icon-gauge", "性能与质量", "冷启 TTFT + 并发吞吐 + 500 题防降智"),
        ("#icon-shield", "门禁交付", "WCAG 对比度 + 11 项脱敏与矢量审计"),
    ]
    for idx, (ic, lb, val) in enumerate(badges):
        bx = lx + (idx % 2) * 494.0
        by = 540.0 + (idx // 2) * 120.0
        rect(root, bx, by, 476.0, 100.0, fill=WHITE, opacity=0.095, rx=12)
        rect(root, bx, by, 476.0, 100.0, fill="none", stroke=WHITE, sw=1.1, opacity=0.25, rx=12)
        rect(root, bx + 16, by + 26, 48, 48, fill=WHITE, opacity=0.14, rx=10)
        icon(root, ic, bx + 26, by + 36, 28, WHITE)
        txt(root, bx + 78, by + 42, lb, fs=14.5, fill="#B2D3F4", fw=600)
        txt(root, bx + 78, by + 74, val, fs=16.0, fill=WHITE, fw=500)

    rx, rw = 1070.0, 784.0
    for cy0, pal, mono, name, sub, tag, bullets, kpis in [
        (
            162.0, sa, "A", "Arm A · 现网基线", "单实例 TP=4 同步域", "基线参照",
            [("权重分片：", "全量 36.0 GiB，TP=4 单卡分片 9.0 GiB"), ("主要瓶颈：", "跨卡通信同步开销高，高并发吞吐受限")],
            [("并行拓扑", "1 × TP=4"), ("单卡净 KV", "41.0 GiB"), ("C=32 吞吐", "1,680/s")],
        ),
        (
            602.0, sb, "B", "Arm B · 调优候选", "双实例 DP2+TP2+EP2", "推荐晋级",
            [("权重分片：", "全量 36.0 GiB，TP=2 单卡分片 18.0 GiB"), ("核心增益：", "并发吞吐提升 +52.4%，500 题零降智")],
            [("并行拓扑", "DP2+TP2"), ("单卡净 KV", "32.0 GiB"), ("C=32 吞吐", "2,560/s")],
        ),
    ]:
        joined_card_25d(root, rx, cy0, rw, 376.0, body_fill=pal.surface_card, hdr_fill=pal.surface_tint, stroke=pal.border_strong, divider=pal.border_subtle, plinth="#0B2A5A" if mono == "A" else "#043038", hdr_h=84.0, rx=12.0, sw=1.5, depth=3.5)
        brand_badge_25d(root, pal, rx + 24, cy0 + 21.0, size=44.0, monogram=mono)
        txt(root, rx + 82, cy0 + 42.0, name, fs=26.0, fill=pal.ink_strong, fw=700)
        txt(root, rx + 82, cy0 + 70.0, sub, fs=16.0, fill=MUTED, fw=500)
        pill(root, rx + rw - 24, cy0 + 26.0, tag, bg=pal.badge_bg, fg=WHITE, fs=14.5, h=32.0, pad_x=15.0, fw=600, align_right=True)
        for bi, (ld, bd) in enumerate(bullets):
            circle(root, rx + 34, cy0 + 128.0 + bi * 46.0, 4.2, fill=pal.ink_strong)
            rich_txt(root, rx + 48, cy0 + 134.0 + bi * 46.0, [(ld, pal.ink_strong, 700), (bd, BODY, 500)], fs=18.0)
        for ki, (kl, kv) in enumerate(kpis):
            kx = rx + 24 + ki * 250.0
            card_25d(root, kx, cy0 + 262.0, 236.0, 86.0, fill=WHITE, stroke=pal.border_subtle, sw=1.0, rx=10, plinth=pal.plinth, depth=1.8, shadow_op=0.02)
            txt(root, kx + 118, cy0 + 292.0, kl, fs=14.5, fill=MUTED, fw=600, anchor="middle")
            txt(root, kx + 118, cy0 + 332.0, kv, fs=26.0, fill=pal.ink_strong, fw=700, anchor="middle", kpi=True)

    vs_medallion(root, rx + rw / 2, 570.0, sa.badge_bg, sb.badge_bg)
    return SlideArtifact("01 · 封面", "封面：概览双臂并行拓扑对比目标、基线与核心结论。", root)


def slide_02_ledger_and_kpis() -> SlideArtifact:
    sa, sb, inf = CTX.series_a, CTX.series_b, CTX.inflection
    root = new_slide(
        CTX, 2, "一 · 显存账本", "单卡 64.0 GiB 五维显存账本与并行分片口径对照", "#icon-hbm",
        [
            ("核心结论：", IB_BLUE, 700),
            ("Arm B 将单实例域收窄为 TP=2（单卡分片 ", BODY, 500),
            ("18.0 GiB = 总重 36.0 GiB ÷ 2", sb.ink_strong, 700),
            ("），仍保留 ", BODY, 500),
            ("32.0 GiB 净 KV 池与 6.0 GiB 防 OOM 余量", sb.ink_strong, 700),
            ("。", BODY, 500),
        ],
        en_tag="Single-Card 64.0 GiB HBM Ledger",
    )

    draw_kpi_strip(root, MX, 152.0, CW, 114.0, [
        ("单卡物理显存", "64.0 GiB", "1024 二进制口径", IB_BLUE),
        ("模型全量权重", "36.0 GiB", "不含并行切分", sa.ink_strong),
        ("Arm B 净 KV 池", "32.0 GiB", "单实例 64.0 GiB", sb.ink_strong),
        ("500 题综合通过率", "91.4%", "与基线偏差 ≤ 0.2%", inf.ink),
    ])

    card_25d(root, MX, 286.0, CW, 340.0, fill=WHITE, stroke=INFRA_BD, sw=1.2, rx=12, plinth=INFRA_PLINTH, depth=2.0)
    txt(root, MX + 24, 320.0, "单卡 64.0 GiB 线性比例显存账本（严格校验分段和 = 64.0 GiB）", fs=21.0, fill=IB_BLUE, fw=700)
    draw_hbm_ledger_bar(
        root, MX + 24, 340.0, CW - 48, 64.0,
        "Arm A · TP=4（全量 36.0 GiB ÷ 4 = 单卡分片 9.0 GiB）",
        [
            (9.0, sa.ink_strong, "#002663", WHITE, "分片 9.0G", "36G÷4"),
            (41.0, sa.primary, "#0D4170", WHITE, "净可用 KV 池 41.0 GiB", "64.1% · 跨 4 卡同步"),
            (8.0, "#B8D2E8", "#94B6D4", sa.ink_strong, "运行/通信", "8.0 GiB"),
            (6.0, "#E2E9F2", "#C6D3E3", INK_2, "余量", "6.0 GiB"),
        ],
        title_color=sa.ink_strong,
    )
    draw_hbm_ledger_bar(
        root, MX + 24, 468.0, CW - 48, 64.0,
        "Arm B · DP2+TP2+EP2（全量 36.0 GiB ÷ 2 = 单卡分片 18.0 GiB）",
        [
            (18.0, sb.ink_strong, "#043840", WHITE, "TP=2 分片 18.0 GiB", "总重 36.0 GiB ÷ 2"),
            (32.0, sb.badge_bg, "#054752", WHITE, "净可用 KV 池 32.0 GiB", "50.0% · 1-hop 同步"),
            (8.0, sb.surface_track, "#95CDD6", sb.ink_strong, "运行/通信", "8.0 GiB"),
            (6.0, "#E2E9F2", "#C6D3E3", INK_2, "余量", "6.0 GiB"),
        ],
        title_color=sb.ink_strong,
        right_pill=("防 OOM 余量 ≥ 6.0 GiB", sb.surface_tint, sb.ink_strong, sb.border_strong),
    )

    joined_card_25d(root, MX, 646.0, CW, 378.0, body_fill=WHITE, hdr_fill=INFRA_TINT, stroke=INFRA_BD, divider=INFRA_BD, plinth=INFRA_PLINTH, hdr_h=52.0)
    icon(root, "#icon-radar", MX + 18, 661.0, 22, IB_BLUE)
    txt(root, MX + 48, 679.5, "五项核心硬指标蝴蝶交锋（Arm A 钴蓝 vs Arm B 霁青）", fs=21.0, fill=IB_BLUE, fw=700)
    draw_butterfly_duel(
        root, MX + 24, 712.0, CW - 48, 296.0,
        [
            ("C=32 聚合吞吐", 0.66, "1,680 tok/s", 1.00, "2,560 tok/s ★", "b"),
            ("32K 冷启 TTFT", 0.72, "4.20 s", 0.96, "2.85 s ★", "b"),
            ("单卡净 KV 池", 1.00, "41.0 GiB ★", 0.78, "32.0 GiB", "a"),
            ("500 题综合通过率", 0.91, "91.2%", 0.92, "91.4% ★", "b"),
            ("P99 尾延迟", 0.64, "118 ms", 0.94, "72 ms ★", "b"),
        ],
        sa, sb,
    )
    return SlideArtifact("02 · 显存账本与指标交锋", "第 2 页：单卡 64.0 GiB 线性比例账本与五项蝴蝶指标交锋。", root)


def slide_03_perf_and_gates() -> SlideArtifact:
    sa, sb, inf = CTX.series_a, CTX.series_b, CTX.inflection
    root = new_slide(
        CTX, 3, "二 · 吞吐与门禁", "并发阶梯吞吐曲线与上线 P0 红线门禁", "#icon-gauge",
        [
            ("核心结论：", IB_BLUE, 700),
            ("Arm B 从 C=8 起全面拉开通信优势，C=32 达 ", BODY, 500),
            ("2,560 tok/s（+52.4%）", sb.ink_strong, 700),
            ("；须通过 ", BODY, 500),
            ("S0 预检、500 题防降智与 30 秒回滚门禁", IB_RED_INK, 700),
            (" 后方可全量切换。", BODY, 500),
        ],
        en_tag="Throughput Scaling & P0 Gates",
    )

    (lx, lw), (rx, rw) = grid_cols([8, 4])
    joined_card_25d(root, lx, 152.0, lw, 872.0, body_fill=WHITE, hdr_fill=INFRA_TINT, stroke=INFRA_BD, divider=INFRA_BD, plinth=INFRA_PLINTH, hdr_h=54.0)
    icon(root, "#icon-chart", lx + 18, 168.0, 22, IB_BLUE)
    txt(root, lx + 48, 186.5, "并发阶梯解码总吞吐（tok/s，越高越优 ↑）", fs=21.0, fill=IB_BLUE, fw=700)
    legend_swatches(root, lx + 24, 236.0, [
        ("line", sa.primary, "Arm A · TP=4 基线（圆点）"),
        ("line_diamond", sb.primary, "Arm B · DP2+TP2 候选（菱形）"),
    ], fs=14.5, gap=28.0)

    draw_dual_line_chart(
        root, lx + 92.0, 268.0, lw - 134.0, 560.0,
        ["C=1", "C=4", "C=8", "C=16", "C=32"],
        [88, 330, 620, 1120, 1680],
        [84, 380, 790, 1520, 2560],
        3000.0, 500.0, sa, sb,
        area_fill=True,
        inflection_idx=2,
        inflection_label="C≥8 通信收益拐点",
        inflection_col=inf.accent,
    )

    card_25d(root, lx + 24, 902.0, lw - 48, 98.0, fill=inf.bg, stroke=inf.border, sw=1.1, rx=10, plinth="#DFC58E", depth=1.6)
    txt(root, lx + 44, 938.0, "拐点结论：C≥8 后 TP=4 集合通信占比迅速抬升，DP2+TP2 线性扩展优势确立", fs=18.0, fill=inf.ink, fw=700)
    txt(root, lx + 44, 974.0, "结合 InferBench Study 记分卡与 500 题质量守卫，确认“提速不降智”后进入灰度放量。", fs=16.0, fill=BODY, fw=500)

    joined_card_25d(root, rx, 152.0, rw, 872.0, body_fill=WHITE, hdr_fill=IB_RED_BG, stroke=IB_RED_BORDER, divider=IB_RED_BORDER, plinth="#E6BABA", hdr_h=54.0)
    icon(root, "#icon-shield", rx + 18, 168.0, 22, IB_RED_INK)
    txt(root, rx + 48, 186.5, "上线不可妥协 P0 门禁", fs=21.0, fill=IB_RED_INK, fw=700)

    for gi, (gt, gd) in enumerate([
        ("G1 · S0 环境锁死", "核验 iommu=pt、驱动版本与容器设备挂载，禁跨 NUMA 混部。"),
        ("G2 · 500 题防降智", "统一 500 题 8 维度评测波动须 ≤ 0.5%，严禁提速降智。"),
        ("G3 · 显存安全垫", "单卡常驻留足 ≥ 6.0 GiB 防 OOM 余量，严禁突破静态阈值。"),
        ("G4 · 30 秒回滚", "保留上一稳定镜像与一键切回剧本，P0 异常 30 秒内回退。"),
    ]):
        gy = 228.0 + gi * 188.0
        card_25d(root, rx + 20, gy, rw - 40, 168.0, fill=INFRA_CARD, stroke=INFRA_BD, sw=1.0, rx=10, plinth=INFRA_PLINTH, depth=1.6)
        pill(root, rx + 36, gy + 18, gt, bg=IB_RED, fg=WHITE, fs=14.5, h=30.0)
        for li, line_txt in enumerate(wrap_lines(gd, rw - 72, 16.0, fw=500)):
            txt(root, rx + 36, gy + 82 + li * 30.0, line_txt, fs=16.0, fill=INK if li == 0 else BODY, fw=600 if li == 0 else 500)

    return SlideArtifact("03 · 吞吐曲线与 P0 门禁", "第 3 页：展示并发吞吐阶梯拐点与 4 条上线 P0 红线门禁。", root)


def main() -> None:
    verify_tokens()
    build_token_specimen_html(
        OUT_DIR / "design_tokens.html",
        deck_title=f"{DECK_TITLE} · 设计 Token 语言样张",
        default_preset=PRESET_ID,
        series_a_name=CTX.series_a_name,
        series_b_name=CTX.series_b_name,
    )
    slides = [slide_01_cover(), slide_02_ledger_and_kpis(), slide_03_perf_and_gates()]
    tabs = [
        ChapterTab("cover", "封面", "tab_cover", [1]),
        ChapterTab("ledger", "显存与指标", "tab_topo", [2]),
        ChapterTab("perf", "吞吐与门禁", "tab_perf", [3]),
    ]
    res = build_deck_suite(
        slides=slides,
        chapter_tabs=tabs,
        out_dir=OUT_DIR,
        svg_dir=SVG_DIR,
        deck_title=DECK_TITLE,
        stem="deck",
        preset_id=PRESET_ID,
        ui_check_png=HERE / "html_ui_check.png",
    )
    print(f"[DONE] HTML={res['html']} | PDF={res['pdf']} | tabbar_h={res['tabbar_h']:.1f}px | renderer={res['renderer']}")


if __name__ == "__main__":
    main()
'''


def main() -> None:
    parser = argparse.ArgumentParser(description="Scaffold a starter InferBench 16:9 HTML/SVG deck project.")
    parser.add_argument("--work-dir", required=True, type=Path, help="Working directory for build_deck.py and svgs/")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for deliverables (default: <work-dir>/dist)")
    parser.add_argument("--archetype", default="dual_compare", choices=["dual_compare", "single_deep_dive"])
    parser.add_argument("--preset", default="ib_teal", choices=["ib_teal", "ib_amber"])
    parser.add_argument("--title", default="InferBench 推理架构评估与全栈部署方案")
    parser.add_argument("--run", action="store_true", help="Build deliverables and run the 11-gate audit immediately")
    args = parser.parse_args()

    work_dir = args.work_dir.resolve()
    out_dir = args.out_dir.resolve() if args.out_dir else (work_dir / "dist")
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    rendered = (
        STARTER_DUAL_PY
        .replace("__SKILL_SCRIPTS__", repr(str(SKILL_SCRIPTS_DIR)))
        .replace("__OUT_DIR__", repr(str(out_dir)))
        .replace("__PRESET_ID__", repr(args.preset))
        .replace("__DECK_TITLE__", repr(args.title))
    )
    build_py = work_dir / "build_deck.py"
    build_py.write_text(rendered, encoding="utf-8", newline="\n")

    spec = {
        "archetype": args.archetype,
        "binary_gib_only": True,
        "required_facts": ["64.0 GiB", "36.0 GiB", "2,560", "500 题", "30 秒"],
        "forbidden_terms": ["旗舰"],
    }
    spec_path = work_dir / "audit_spec.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"[SCAFFOLD] Created {build_py} and {spec_path} (out_dir={out_dir})")

    if args.run:
        subprocess.run([sys.executable, str(build_py)], check=True)
        subprocess.run(
            [
                sys.executable,
                str(SKILL_SCRIPTS_DIR / "audit_deck.py"),
                "--svg-dir", str(work_dir / "svgs"),
                "--html", str(out_dir / "deck.html"),
                "--pdf", str(out_dir / "deck.pdf"),
                "--png-dir", str(out_dir / "deck_pngs"),
                "--overview", str(out_dir / "deck_overview.png"),
                "--expected-slides", "3",
                "--spec", str(spec_path),
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
