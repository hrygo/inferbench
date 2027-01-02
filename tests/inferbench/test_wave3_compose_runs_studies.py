"""Wave 3 UX/UI automated tests for #compose, #runs, and #studies."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO / "inferbench" / "interfaces" / "web_ui"
_OFFLINE_BUILDER = _REPO / "inferbench" / "adapters" / "packaging" / "offline_kit_builder.py"


def _run_node_vm(script: str, files: list[Path]) -> str:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "harness.js"
        p.write_text(script, encoding="utf-8")
        res = subprocess.run(
            ["node", str(p), *[str(f) for f in files]],
            capture_output=True,
            text=True,
            check=False,
        )
    if res.returncode != 0:
        raise AssertionError(f"Node VM test failed (rc={res.returncode}):\n{res.stderr}\n{res.stdout}")
    return res.stdout


class Wave3ComposeRunsStudiesTests(unittest.TestCase):
    def test_packaging_loc_and_no_decorative_unicode(self) -> None:
        builder_src = _OFFLINE_BUILDER.read_text(encoding="utf-8")
        self.assertIn("inferbench/interfaces/web_ui/app-compose-visuals.js", builder_src)
        self.assertIn("inferbench/interfaces/web_ui/app-runs-ledger.js", builder_src)

        index_html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertLess(index_html.index("app-compose-visuals.js"), index_html.index("app-blueprint.js"))
        self.assertLess(index_html.index("app-runs-ledger.js"), index_html.index("app-runs.js"))
        self.assertIn('id="compose-context-bar"', index_html)
        self.assertIn('id="criteria-slo-rulers"', index_html)
        self.assertIn('id="blueprint-timeline-slot"', index_html)
        self.assertIn('id="study-trace-dialog"', index_html)
        self.assertIn('id="btn-batch-create-study"', index_html)
        self.assertIn("panel-math", index_html)

        for js in sorted(_WEB_UI.glob("app*.js")):
            loc = len(js.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(loc, 800, f"{js.name} exceeds 800 LOC ({loc})")

        forbidden_colors = re.compile(r"#(?:780037|9D174D|EC4899|F472B6)\b", re.IGNORECASE)
        forbidden_jargon = ("松耦合", "桥接层", "桥接视图", "单向只读采集", "理论研究库")
        for name in (
            "app-compose-visuals.js",
            "app-runs-ledger.js",
            "app-blueprint.js",
            "app-runs-helpers.js",
            "app-studies-charts.js",
            "app-studies-render.js",
        ):
            src = (_WEB_UI / name).read_text(encoding="utf-8")
            self.assertIsNone(forbidden_colors.search(src), f"Forbidden color in {name}")
            self.assertNotIn("⚡", src, f"Leftover lightning emoji in {name}")
            for word in forbidden_jargon:
                self.assertNotIn(word, src, f"Forbidden jargon '{word}' in {name}")
        # Also verify ✓ removed from app-studies-render.js
        self.assertNotIn("✓", (_WEB_UI / "app-studies-render.js").read_text(encoding="utf-8"))

    def test_compose_visuals_all_renderers_and_sync(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console, Array, Object, Number, Math, String, Set, Map,
  iconSvg: (id) => '<svg><use href="#' + id + '"/></svg>',
  nodeBadge: (st) => '<span>' + st + '</span>',
  vendorLabel: (v) => v === "hygon" ? "海光" : v,
  formatDuration: (s) => Math.round(s) + "s",
  cleanCatalogTitle: (v) => String(v || ""),
};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const cv = ctx.__composeVisuals;

// 11 dimensions all mapped cleanly
const dimKeys = Object.keys(cv.ATOM_DIM_META);
if (dimKeys.length !== 11) throw new Error("expected 11 dim metas, got " + dimKeys.length);
for (const k of dimKeys) {
  const m = cv.resolveAtomDimMeta(k, "fallback");
  if (!m.icon.startsWith("ic-dim-") || !m.label) throw new Error("bad dim meta for " + k);
}

// Waveform SVGs for specialized and fallback atoms
for (const aid of ["env_probe_and_liveness", "baseline_smoke", "prefix_cold_warm_pair", "context_length_ladder", "goodput_concurrency_sweep", "coding_multiturn_session", "spec_decode_code_edit", "disaggregated_pd_transfer", "unknown_atom"]) {
  const svg = cv.renderAtomWaveformSvg(aid, "kv_cache");
  if (!svg.includes("atom-wave-svg") || !svg.includes("<defs>")) throw new Error("bad waveform for " + aid);
}

// Recipe pipeline SVG
const pipe = cv.renderRecipePipelineSvg(["env_probe", "baseline_smoke"], { atoms: [{ atom_id: "env_probe", title: "环境探测" }, { atom_id: "baseline_smoke", title: "基准冒烟" }] });
if (!pipe.includes("recipe-pipeline-bar") || !pipe.includes("btn-jump-atoms") || !pipe.includes("基于此配方微调原子")) throw new Error("bad pipeline: " + pipe);

// Blueprint timeline SVG
const tl = cv.renderBlueprintTimelineSvg(
  [{ atom_id: "a1", concurrency: 4, estimated_duration_sec: 30 }, { atom_id: "a2", concurrency: 16, estimated_duration_sec: 90 }],
  { hbm_limit_pct: 90, tpot_limit_ms: 40 },
  { cache_cleanup_mode: "between_atoms" }
);
if (!tl.includes("bp-timeline-svg") || !tl.includes("HBM ≤ 90%") || !tl.includes("峰值 c=16")) throw new Error("bad timeline: " + tl);

// SLO rulers
const rulers = cv.renderComposeSloRulers({ hbm_dynamic_limit_pct: 88, tpot_p95_limit_ms: 35, max_error_count: 0 });
if (!rulers.includes("88%") || !rulers.includes("35ms") || !rulers.includes("slo-ruler-svg")) throw new Error("bad rulers: " + rulers);

// Dual-axis preview with KV warning zone (>= 32768)
const dual = cv.renderStageDualAxisPreviewSvg(
  [{ prompt_tokens: 4096, concurrency: 8, num_requests: 16 }, { prompt_tokens: 65536, concurrency: 2, num_requests: 8 }],
  1
);
if (!dual.includes("tune-dual-axis-svg") || !dual.includes("KV 压力预警区") || !dual.includes("24")) throw new Error("bad dual axis: " + dual);

// Context bar
const ctxBar = cv.renderComposeContextBarHtml({ node_id: "bw-01", vendor: "hygon", status: "online", card_count: 8 }, null, "Qwen3", "http://192.0.2.11:30000/v1", false);
if (!ctxBar.includes("bw-01") || !ctxBar.includes("btn-toggle-node-picker") || !ctxBar.includes("data-ctx-probe")) throw new Error("bad context bar: " + ctxBar);

// Shared-to-stage sync
const draft = { focusIdx: 0, shared: { max_tokens: 512, prompt_tokens: 8192 }, stages: [{ concurrency: 4, prompt_tokens: 4096, max_tokens: 256 }, { concurrency: 16, prompt_tokens: 16384, max_tokens: 128 }] };
if (!cv.buildSharedStageSyncNoticeHtml(draft).includes("btn-ov-sync-shared-stages")) throw new Error("missing sync notice");
cv.applySharedParamsToStages({}, draft);
if (draft.stages[0].max_tokens !== 512 || draft.stages[1].max_tokens !== 512) throw new Error("sync failed");
process.stdout.write("OK");
"""
        self.assertEqual(_run_node_vm(script, [_WEB_UI / "app-compose-visuals.js"]), "OK")

    def test_runs_ledger_static_curves_and_safe_derate_cap(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console, Array, Object, Number, Math, String, Set, Map, JSON,
  expBadge: (s) => '<span>' + s + '</span>',
  formatDateTime: () => "01-02 12:00",
  formatFullTime: () => "2027-01-02 12:00:00",
  actorLabel: (a) => a,
};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const rl = ctx.__runsLedger;

const row = rl.renderRunsLedgerRowHtml({
  experiment_id: "exp-1", name: "压测 A", status: "COMPLETED", overall_verdict: "PASS", resource_version: 1,
  stage_count: 3, metrics_preview: { ttft_p95_ms: 420, tpot_p95_ms: 28.4, agg_output_tps: 860, hbm_peak_pct: 93 },
}, { imported: false, controllable: true, checked: true, expanded: false });
if (!row.includes("420 ms") || !row.includes("28.4 ms") || !row.includes("860 tok/s") || !row.includes("runs-hbm-pill is-danger") || !row.includes("4 轨曲线") || !row.includes("ledger-row-check") || !row.includes('data-exp-id="exp-1"')) {
  throw new Error("bad 7-col row: " + row);
}

const tracks = rl.renderInlineFourTrackRowHtml({ experiment_id: "exp-1", metrics_preview: { ttft_p95_ms: 420, tpot_p95_ms: 28, agg_output_tps: 860, hbm_peak_pct: 70 } });
if (!tracks.includes("runs-inline-tracks") || tracks.includes("等待采样数据")) throw new Error("bad inline tracks: " + tracks);

const staticHtml = rl.renderCompletedRunStaticCurvesHtml([
  { metrics: { ttft_p95_ms: 300, tpot_p95_ms: 22, agg_output_tps: 600, hbm_peak_pct: 62 } },
  { metrics: { ttft_p95_ms: 520, tpot_p95_ms: 31, agg_output_tps: 920, hbm_peak_pct: 78 } },
], []);
if (!staticHtml.includes("runs-static-curves") || staticHtml.includes("等待采样数据")) throw new Error("bad static curves: " + staticHtml);

const triage = rl.renderRunFailureTriageHtml({
  experiment: { status: "FAILED" },
  plan: { stages: [{ concurrency: 4 }, { concurrency: 64 }] },
  runs: [{ summary: { overall_verdict: "FAIL", hbm_peak_pct: 95.4, error: "HBM OOM" } }],
});
if (!triage.includes('data-drawer-clone-derate="38"') || !triage.includes("95.4%")) throw new Error("bad triage: " + triage);

// CRITICAL: min(stage.concurrency, maxCap) must NOT raise low-concurrency stages (c=1, c=4)
const stages = [
  { profile: "baseline_smoke", concurrency: 1, num_requests: 4, prompt_tokens: 512, max_tokens: 64, extra_params: { atom_id: "multi_s" } },
  { profile: "goodput", concurrency: 4, num_requests: 8, prompt_tokens: 1024, max_tokens: 128, extra_params: { atom_id: "multi_s" } },
  { profile: "goodput", concurrency: 64, num_requests: 64, prompt_tokens: 2048, max_tokens: 128, extra_params: { atom_id: "multi_s" } },
];
const capped = rl.applyMaxConcurrencyCapToOverrides(stages, new Map(), 32);
const outStages = capped.overrides.multi_s.stages;
if (outStages[0].concurrency !== 1 || outStages[1].concurrency !== 4 || outStages[2].concurrency !== 32 || capped.truncatedCount !== 1) {
  throw new Error("derate cap mutated low concurrency stage: " + JSON.stringify(capped));
}

const bulk = rl.syncRunsBulkBarHtml(new Set(["e1", "e2"]), [
  { experiment_id: "e1", status: "COMPLETED" },
  { experiment_id: "e2", status: "COMPLETED" },
]);
if (!bulk.canCreateStudy || bulk.completedCount !== 2) throw new Error("bad bulk check");
process.stdout.write("OK");
"""
        self.assertEqual(_run_node_vm(script, [_WEB_UI / "app-runs-ledger.js"]), "OK")

    def test_studies_wave3_charts(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = { console, Array, Object, Number, Math, String, Set, Map, JSON };
vm.createContext(ctx);
vm.runInContext(code, ctx);
const sc = ctx.InferBenchStudyCharts;

const tornado = sc.renderStudyTornadoSvgHtml({ rows: [{ arm_id: "a" }, { arm_id: "b" }] });
if (!tornado.includes("study-tornado-card") || !tornado.includes("What-If")) throw new Error("bad tornado: " + tornado);

const funnel = sc.renderStudyTournamentFunnelSvgHtml({
  study_mode: "multi_track_tournament",
  tracks: [
    { track_kind: "explore", waves: [{ arms: [{ status: "COMPLETED" }, { status: "FAILED" }] }] },
    { track_kind: "finals", winner_arm_id: "a1", waves: [{ arms: [{ status: "COMPLETED" }] }] },
  ],
});
if (!funnel.includes("study-funnel-card") || !funnel.includes("胜出锁定")) throw new Error("bad funnel: " + funnel);

const soak = sc.renderS4SoakRegressionSvgHtml([{ hbm_peak_pct: 60, error_count: 0 }, { hbm_peak_pct: 62, error_count: 1 }], { hbm_slope_pct_per_h: 0.45 });
if (!soak.includes("study-s4-soak-card") || !soak.includes("0.45%/h")) throw new Error("bad soak: " + soak);

const wf = sc.renderArmTraceWaterfallHtml({ preflight_sec: 3, gate_wait_sec: 12, cache_cleanup_sec: 2, execution_sec: 90, analysis_sec: 4 }, "B1");
if (!wf.includes("study-trace-waterfall") || !wf.includes("五段耗时瀑布") || !wf.includes("111.0s")) throw new Error("bad waterfall: " + wf);
process.stdout.write("OK");
"""
        self.assertEqual(_run_node_vm(script, [_WEB_UI / "app-studies-charts.js"]), "OK")


if __name__ == "__main__":
    unittest.main()
