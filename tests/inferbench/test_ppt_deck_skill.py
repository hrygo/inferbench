"""Offline stdlib tests for the project-level inferbench-ppt-deck skill."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SKILL_DIR = _REPO_ROOT / "tools" / "skills" / "inferbench-ppt-deck"
_SCRIPTS_DIR = _SKILL_DIR / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import audit_deck  # noqa: E402
import deck_charts  # noqa: E402
import deck_html_builder  # noqa: E402
import deck_svg_core  # noqa: E402
import deck_tokens  # noqa: E402


def test_skill_manifest_discovery_and_utf8_lf_hygiene() -> None:
    skills_cfg = json.loads((_REPO_ROOT / ".agents" / "skills.json").read_text(encoding="utf-8"))
    assert {"path": "tools/skills"} in skills_cfg.get("entries", [])

    skill_md = _SKILL_DIR / "SKILL.md"
    openai_yaml = _SKILL_DIR / "agents" / "openai.yaml"
    assert skill_md.is_file()
    assert openai_yaml.is_file()
    assert "name: inferbench-ppt-deck" in skill_md.read_text(encoding="utf-8")
    assert "$inferbench-ppt-deck" in openai_yaml.read_text(encoding="utf-8")

    for path in sorted(_SKILL_DIR.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix not in {".md", ".py", ".yaml", ".svg", ".json"}:
            continue
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path}"
        assert b"\r\n" not in raw, f"CRLF in {path}"
        raw.decode("utf-8")


def test_tokens_wcag_and_custom_preset() -> None:
    checks = deck_tokens.verify_tokens()
    assert len(checks) == 35
    assert all(row["pass"] for row in checks)

    base = deck_tokens.get_preset("ib_teal")
    custom = deck_tokens.make_custom_preset(
        "custom_test",
        label="Custom Test",
        series_a=base.series_a,
        series_b=base.series_b,
        inflection=base.inflection,
    )
    assert custom.id == "custom_test"
    assert custom.series_b.ink_strong == "#06525E"


def _build_sample_deck(tmp_path: Path, *, extra_note: str = "") -> tuple[Path, Path]:
    ctx = deck_svg_core.DeckContext(
        deck_title="InferBench 拓扑评审示例",
        footer_left="InferBench · 示例评审",
        footer_right="统一 1024 二进制口径 (KiB/MiB/GiB)",
        total_pages=2,
        preset_id="ib_teal",
        series_a_name="Arm A · TP=4",
        series_b_name="Arm B · DP2+TP2+EP2",
    )
    sa, sb = ctx.series_a, ctx.series_b

    s1 = deck_svg_core.new_cover_svg(ctx)
    deck_svg_core.txt(s1, 68.0, 260.0, "Ascend 910B3 并行拓扑评估", fs=56.0, fill=deck_svg_core.WHITE, fw=700)
    if extra_note:
        deck_svg_core.txt(s1, 68.0, 340.0, extra_note, fs=18.0, fill=deck_svg_core.WHITE, fw=500)

    s2 = deck_svg_core.new_slide(
        ctx,
        2,
        "一 · 显存与吞吐",
        "单卡 64.0 GiB 账本与并发拐点",
        "chip",
        [("核心结论：", deck_svg_core.INK, 700), ("Arm B 在 C=4 反超，30 秒回滚兜底。", deck_svg_core.BODY, 500)],
        en_tag="HBM & Roofline",
    )
    deck_charts.draw_kpi_strip(
        s2,
        deck_svg_core.MX,
        152.0,
        deck_svg_core.CW,
        106.0,
        [
            ("单卡物理 HBM", "64.0 GiB", "单机 8 卡 512.0 GiB", deck_svg_core.IB_BLUE),
            ("模型全量权重", "36.0 GiB", "全量口径", sa.ink_strong),
            ("单卡净 KV 池", "32.0 GiB", "防 OOM 余量 6.0 GiB", sb.ink_strong),
            ("峰值吞吐", "2,560", "C=32 tok/s", ctx.inflection.ink),
        ],
    )
    deck_charts.draw_hbm_ledger_bar(
        s2,
        deck_svg_core.MX,
        278.0,
        deck_svg_core.CW,
        64.0,
        "Arm B 单卡 64.0 GiB 显存账本",
        [
            (18.0, sb.ink_strong, sb.plinth, deck_svg_core.WHITE, "分片 18.0 GiB", "36.0 ÷ 2"),
            (32.0, sb.primary, sb.plinth, deck_svg_core.WHITE, "KV 池 32.0 GiB", "50.0%"),
            (8.0, "#BCD0E4", "#A4BDD6", deck_svg_core.INK, "运行 8.0 GiB", "12.5%"),
            (6.0, "#E4EBF2", "#CBD7E3", deck_svg_core.INK, "余量 6.0 GiB", "安全垫"),
        ],
    )
    pre_chart = len(s2)
    deck_charts.draw_dual_line_chart(
        s2,
        120.0,
        450.0,
        840.0,
        480.0,
        ["C=1", "C=4", "C=8", "C=16", "C=32"],
        [88, 330, 620, 1120, 1680],
        [84, 380, 790, 1520, 2560],
        3000.0,
        500.0,
        sa,
        sb,
        area_fill=True,
        inflection_idx=1,
        inflection_label="C=4 反超拐点",
    )
    halos = [
        node
        for node in s2[pre_chart:]
        if node.tag.endswith("}rect") and node.attrib.get("fill") == "#FAFCFF" and node.attrib.get("rx") == "3.0"
    ]
    assert len(halos) >= 2

    deck_charts.draw_butterfly_duel(
        s2,
        1020.0,
        450.0,
        840.0,
        420.0,
        [
            ("C=32 吞吐", 0.65, "1,680/s", 1.0, "2,560/s", "b"),
            ("32K TTFT", 0.68, "4.20 s", 1.0, "2.85 s", "b"),
            ("500 题通过率", 0.91, "91.2%", 0.914, "91.4%", "b"),
        ],
        sa,
        sb,
    )

    svg_dir = tmp_path / "svgs"
    svg_dir.mkdir(parents=True, exist_ok=True)
    slides_meta = []
    for idx, (title, root) in enumerate([("封面", s1), ("显存与吞吐", s2)], start=1):
        (svg_dir / f"slide_{idx:02d}.svg").write_text(deck_svg_core.serialize_svg(root, True), encoding="utf-8")
        inline = deck_html_builder._namespace_inline_svg(deck_svg_core.serialize_svg(root, False), idx)
        slides_meta.append({"title": title, "note": title, "inline_svg": inline})

    tabs = [
        deck_html_builder.ChapterTab("cover", "封面", "tab_cover", [1]),
        deck_html_builder.ChapterTab("perf", "显存与吞吐", "tab_perf", [2]),
    ]
    html_path = tmp_path / "deck.html"
    html_text = deck_html_builder.build_interactive_html(ctx.deck_title, slides_meta, tabs, preset_id="ib_teal")
    html_path.write_text(html_text, encoding="utf-8")
    return svg_dir, html_path


def test_hbm_ledger_rejects_capacity_mismatch() -> None:
    ctx = deck_svg_core.DeckContext(total_pages=1, preset_id="ib_teal")
    root = deck_svg_core.new_cover_svg(ctx)
    with pytest.raises(ValueError, match="HBM ledger segments sum"):
        deck_charts.draw_hbm_ledger_bar(
            root,
            44.0,
            200.0,
            1000.0,
            64.0,
            "Bad Sum",
            [(30.0, "#003584", "#B0C4DE", "#FFFFFF", "A", "")],
        )


def test_audit_deck_passes_clean_deck_with_cto_word_boundary(tmp_path: Path) -> None:
    svg_dir, html_path = _build_sample_deck(tmp_path)
    # HTML contains JS `querySelectorAll` (which has substring `cto`), must NOT false-positive on "CTO"
    assert "querySelectorAll" in html_path.read_text(encoding="utf-8")
    ok = audit_deck.run_audit(
        svg_dir=svg_dir,
        html_path=html_path,
        expected_slides=2,
        binary_gib_only=True,
        required_facts=["64.0 GiB", "36.0 GiB", "32.0 GiB", "2,560", "30 秒"],
        forbidden_terms=["CTO"],
    )
    assert ok is True


@pytest.mark.parametrize(
    "leak_text",
    [
        "CTO 汇报摘要",
        "总显存 64 GB 配置",
        "终局裁决如下",
        "节点 192.168.1.10 已上线",
        "主机 hg-01 状态正常",
        "镜像地址 harbor.example.invalid/demo:v1",
    ],
)
def test_audit_deck_blocks_leaks_and_meta_terms(tmp_path: Path, leak_text: str) -> None:
    svg_dir, html_path = _build_sample_deck(tmp_path, extra_note=leak_text)
    ok = audit_deck.run_audit(
        svg_dir=svg_dir,
        html_path=html_path,
        expected_slides=2,
        binary_gib_only=True,
        required_facts=["64.0 GiB"],
        forbidden_terms=["CTO"],
    )
    assert ok is False
