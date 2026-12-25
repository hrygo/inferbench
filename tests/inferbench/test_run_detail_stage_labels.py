"""Human-readable stage titles in the experiment detail view (issue #150).

Run-detail stage cards, the goodput insight table and live-mission chips should
reuse the execution-blueprint naming (atom title + stage label) via the plan
stage / atom catalog, while keeping raw stage_name traceable and falling back
safely for unknown or legacy stages.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from inferbench.application.atom_catalog import list_atoms

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _node_harness(body: str) -> str:
    return f"""
const fs = require("fs");
const vm = require("vm");
const files = process.argv.slice(2, -1);
const catalog = JSON.parse(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"));
const js = files.map((p) => fs.readFileSync(p, "utf8")).join("\\n");
const context = {{
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp,
  catalogCache: {{ atoms: catalog, recipes: [] }},
  INSIGHT_DEFS: [],
  formatInsightValue: () => "",
  STAGE_METRICS: [["ttft_p95_ms", "TTFT P95"], ["tpot_p95_ms", "TPOT P95"], ["agg_output_tps", "TPS"]],
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  gateTone: (v) => (v === "PASS" ? "completed" : (v === "WARN" ? "draft" : "failed")),
  expBadge: (s) => "<span>" + s + "</span>",
  formatStageMetric: (_k, v) => String(v == null ? "—" : v),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  formatDuration: (v) => (v == null || v === "" ? "—" : String(v) + " 秒"),
  parseErrorEnvelope: (e) => (e ? {{ message: String(e) }} : null),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || "").replace(/\\s*[（(][A-Za-z0-9\\s\\-_+/→·.,%&]+[)）]\\s*$/, "").trim() || String(t || ""),
}};
vm.createContext(context);
vm.runInContext(
  js + "\\n;globalThis.__t = {{ renderStageCard: typeof renderStageCard === 'function' ? renderStageCard : null, renderInsightsSection: typeof renderInsightsSection === 'function' ? renderInsightsSection : null, renderLiveMissionControl: typeof renderLiveMissionControl === 'function' ? renderLiveMissionControl : null, liveExperimentNoteText: typeof liveExperimentNoteText === 'function' ? liveExperimentNoteText : null, resolveBlueprintStageDisplay: typeof resolveBlueprintStageDisplay === 'function' ? resolveBlueprintStageDisplay : null, runStageTitleParts: typeof runStageTitleParts === 'function' ? runStageTitleParts : null }};",
  context,
);
const t = context.__t;
{body}
process.stdout.write("OK");
"""


class RunDetailStageTitleTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_run_detail_cards_goodput_and_live_chips_show_chinese_titles(self) -> None:
        body = r"""
const planPrefixCold = {
  seq_no: 4, stage_name: "04_prefix_cold", node_id: "node-a",
  profile: "prefix_cold_warm", engine: "httpx",
  extra_params: { atom_id: "prefix_cold_warm_pair" },
};
const metrics = { ttft_p95_ms: 5581, tpot_p95_ms: 93.2, agg_output_tps: 39.3, wall_sec: 52.1 };
const maxVals = { ttft: 6000, tps: 40 };

// Multi-stage atom: main title is the Chinese atom title + stage label; raw stage_name stays traceable.
const prefixCard = t.renderStageCard(
  { seq_no: 4, stage_name: "04_prefix_cold", node_id: "node-a", status: "COMPLETED", gate_verdict: "PASS", metrics },
  planPrefixCold, maxVals, { collapsible: true },
);
if (!prefixCard.includes("前缀缓存冷热对拍") || !prefixCard.includes("冷缓存阶段")) {
  throw new Error("run detail stage card missing Chinese atom title/label: " + prefixCard);
}
if (!prefixCard.includes("stage-title-label")) {
  throw new Error("run detail stage card should tag the stage label: " + prefixCard);
}
if (!prefixCard.includes("04_prefix_cold")) {
  throw new Error("raw stage_name should stay traceable in sub/tooltip: " + prefixCard);
}
if (prefixCard.includes(">04_prefix_cold<")) {
  throw new Error("raw stage_name should not remain the main title: " + prefixCard);
}
if (!prefixCard.includes('data-stage-key="4|04_prefix_cold"')) {
  throw new Error("detailStageKey must not change with display titles");
}

// Single-stage atom: title only, no stage-label tag; raw name stays in subtitle/tooltip.
const envCard = t.renderStageCard(
  { seq_no: 1, stage_name: "01_env_probe", node_id: "node-a", status: "COMPLETED", gate_verdict: "PASS", metrics: {} },
  { seq_no: 1, stage_name: "01_env_probe", node_id: "node-a", profile: "env_probe", engine: "httpx",
    extra_params: { atom_id: "env_probe_and_liveness" } },
  maxVals, {},
);
if (!envCard.includes(">环境探测与探活<") && !envCard.includes("环境探测与探活</h3>")) {
  throw new Error("single-stage card missing Chinese title: " + envCard);
}
if (envCard.includes("stage-title-label")) {
  throw new Error("single-stage atom without stage_label should not render an empty tag: " + envCard);
}
if (!envCard.includes("01_env_probe")) {
  throw new Error("single-stage card should keep raw stage_name in subtitle/tooltip: " + envCard);
}

// Catalog-only fallback (no plan stage / atom_id): resolve by unique stage suffix.
const suffixCard = t.renderStageCard(
  { seq_no: 3, stage_name: "03_spec_c1", node_id: "node-a", status: "COMPLETED", gate_verdict: "PASS", metrics: {} },
  null, maxVals, {},
);
if (!suffixCard.includes("投机解码代码编辑阶梯") || !suffixCard.includes("低并发档")) {
  throw new Error("stage suffix should resolve from catalog without plan stage: " + suffixCard);
}

// Unknown/custom stage falls back to raw stage_name and never renders blank.
const customCard = t.renderStageCard(
  { seq_no: 8, stage_name: "08_custom_probe", node_id: "node-a", status: "COMPLETED", metrics: {} },
  null, maxVals, {},
);
if (!customCard.includes(">08_custom_probe<")) {
  throw new Error("unknown stage should fall back to raw stage_name: " + customCard);
}
if (customCard.includes("stage-title-label")) {
  throw new Error("unknown stage should not render a stage label: " + customCard);
}

// Goodput insight table uses the same naming with planStages.
const goodputHtml = t.renderInsightsSection(
  { goodput_stages: [
    { stage_name: "04_prefix_cold", goodput_rps: 5.2, slo_pass_rate: 0.9, concurrency: 4 },
    { stage_name: "08_custom_probe", goodput_rps: 1.1, slo_pass_rate: 1, concurrency: 1 },
  ] },
  {}, "", [planPrefixCold],
);
if (!goodputHtml.includes("前缀缓存冷热对拍") || !goodputHtml.includes("冷缓存阶段")) {
  throw new Error("goodput table should show Chinese stage title: " + goodputHtml);
}
if (!goodputHtml.includes("04_prefix_cold") || !goodputHtml.includes(">08_custom_probe<")) {
  throw new Error("goodput table should keep raw name traceable / fallback raw: " + goodputHtml);
}

// Live mission chips and active-stage badge use Chinese titles too.
const liveHtml = t.renderLiveMissionControl(
  { active_stage_name: "04_prefix_cold", progress: { total: 2, completed: 1 } },
  [
    { seq_no: 3, stage_name: "03_tool_call_gate", status: "COMPLETED" },
    { seq_no: 4, stage_name: "04_prefix_cold", status: "RUNNING" },
  ],
  [
    { seq_no: 3, stage_name: "03_tool_call_gate", profile: "tool_call_structured_gate", engine: "httpx",
      extra_params: { atom_id: "tool_call_structured_gate" } },
    planPrefixCold,
  ],
);
if (!liveHtml.includes("结构化工具调用与 TP 质量门禁")) {
  throw new Error("live step chip missing Chinese atom title: " + liveHtml);
}
if (!liveHtml.includes("前缀缓存冷热对拍 · 冷缓存阶段")) {
  throw new Error("live active stage / chip should show atom title + stage label: " + liveHtml);
}
if (!liveHtml.includes("04_prefix_cold")) {
  throw new Error("live mission tooltip should retain raw stage_name: " + liveHtml);
}
if (liveHtml.includes(">env_probe<") || liveHtml.includes(">03_tool_call_gate<")) {
  throw new Error("raw machine stage names should not remain chip labels: " + liveHtml);
}

// Ledger live note resolves by catalog suffix.
const note = t.liveExperimentNoteText({ stage_name: "04_prefix_cold", current_tps: 120.5 });
if (!note.includes("前缀缓存冷热对拍 · 冷缓存阶段") || !note.includes("120.5 tok/s")) {
  throw new Error("live experiment note should show Chinese stage title: " + note);
}
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "run_detail_titles_harness.js"
            catalog = Path(td) / "catalog.json"
            script.write_text(_node_harness(body), encoding="utf-8")
            catalog.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
            res = subprocess.run(
                [
                    "node", str(script),
                    str(_WEB_UI / "app-blueprint.js"),
                    str(_WEB_UI / "app-runs-helpers.js"),
                    str(_WEB_UI / "app-runs.js"),
                    str(_WEB_UI / "app-observe.js"),
                    str(catalog),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_run_detail_falls_back_gracefully_without_blueprint_helpers(self) -> None:
        body = r"""
const html = t.renderStageCard(
  { seq_no: 2, stage_name: "02_baseline_smoke", node_id: "node-a", status: "COMPLETED", gate_verdict: "PASS",
    metrics: { engine: "evalscope", profile: "smoke", ttft_p95_ms: 336 } },
  { seq_no: 2, stage_name: "02_baseline_smoke", engine: "evalscope", profile: "smoke" },
  { ttft: 400, tps: 100 }, {},
);
if (!html.includes(">02_baseline_smoke<")) {
  throw new Error("fallback without app-blueprint.js should render raw stage_name: " + html);
}
if (!html.includes("evalscope / smoke")) {
  throw new Error("fallback must keep engine/profile summary: " + html);
}
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "run_detail_fallback_harness.js"
            catalog = Path(td) / "catalog.json"
            script.write_text(_node_harness(body), encoding="utf-8")
            catalog.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
            res = subprocess.run(
                [
                    "node", str(script),
                    str(_WEB_UI / "app-runs-helpers.js"),
                    str(_WEB_UI / "app-runs.js"),
                    str(catalog),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(res.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
