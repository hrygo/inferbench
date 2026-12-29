"""Regression tests for unified Chinese experiment & stage display names (DRY/SOLID SSOT)."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.application.atom_catalog import (
    clean_catalog_title,
    compose_experiment_spec,
    list_atoms,
)
from inferbench.application.live_observer import LiveRunTracker
from inferbench.application.presets import PRESET_NAMES, build_preset_spec
from inferbench.domain.models import StageSpec

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _run_node(script_body: str, *js_files: Path) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "stage_display_harness.js"
        catalog = Path(td) / "catalog.json"
        script.write_text(script_body, encoding="utf-8")
        catalog.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
        return subprocess.run(
            ["node", str(script), *(str(p) for p in js_files), str(catalog)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )


class StageDisplayFrontendSsotTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_stage_display_ssot_static_dynamic_legacy_and_pubsub(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
const files = process.argv.slice(2, -1);
const catalog = JSON.parse(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"));
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp, Error,
  catalogCache: { atoms: [], recipes: [] },
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => (s == null || s === "" ? "—" : String(s) + " 秒"),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
};
vm.createContext(context);
files.forEach((p) => vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p }));
const SD = context.InferBenchStageDisplay;
assert(SD, "InferBenchStageDisplay must be exported");

// Before catalog arrives: fallback cleanly to raw stage name.
const before = SD.resolveStage("05_ctx_64k");
assert(before.fullLabel === "05_ctx_64k" && !before.renamed, "expected raw fallback before catalog load: " + JSON.stringify(before));

// Pub/sub: notifyCatalogUpdated triggers subscriber exactly once per registration and supports unsubscribe.
let hits = 0;
let lastCount = 0;
const listener = (cat) => { hits += 1; lastCount = cat.atoms.length; };
const unsub = SD.onCatalogReady(listener);
SD.onCatalogReady(listener); // deduped
context.catalogCache = { atoms: catalog, recipes: [] };
SD.notifyCatalogUpdated(context.catalogCache);
assert(hits === 1 && lastCount === catalog.length, "onCatalogReady should fire once with catalog, got hits=" + hits);
unsub();
SD.notifyCatalogUpdated(context.catalogCache);
assert(hits === 1, "unsubscribed listener must not fire again");

// Static, dynamic, direct atom_id, legacy breakdown, and unknown fallback cases.
const cases = [
  ["05_ctx_64k", "上下文长度阶梯 · 64K 上下文", "context_length_ladder", true],
  ["05_ctx_128k", "上下文长度阶梯 · 128K 上下文", "context_length_ladder", true],
  ["05_ctx_64k_c4", "上下文长度阶梯 · 64K 上下文 · 并发 4", "context_length_ladder", true],
  ["06_ctx_128k_c4", "上下文长度阶梯 · 128K 上下文 · 并发 4", "context_length_ladder", true],
  ["03_goodput_c32", "Goodput SLO 并发扫描 · 并发 32", "goodput_concurrency_sweep", true],
  ["02_prefix_cold_c8", "前缀缓存冷热对拍 · 冷缓存阶段 · 并发 8", "prefix_cold_warm_pair", true],
  ["02_prefix_ratio_25", "前缀共享率矩阵 · 25% 前缀复用", "prefix_ratio_matrix", true],
  ["01_baseline_smoke_c1", "基准冒烟测试 · 单路 (c=1)", "baseline_smoke", true],
  ["02_ctx_64k_2", "上下文长度阶梯 · 64K 上下文 · #2", "context_length_ladder", true],
  ["02_goodput_c12_2", "Goodput SLO 并发扫描 · 中并发档 · #2", "goodput_concurrency_sweep", true],
  ["02_goodput_c18_2", "Goodput SLO 并发扫描 · 并发 18 · #2", "goodput_concurrency_sweep", true],
  ["02_ctx_64k_c4_2", "上下文长度阶梯 · 64K 上下文 · 并发 4 · #2", "context_length_ladder", true],
  ["02_prefix_r50_2", "前缀共享率矩阵 · 共享 50% · #2", "prefix_ratio_matrix", true],
  ["02_prefix_r33_2", "前缀共享率矩阵 · 33% 前缀复用 · #2", "prefix_ratio_matrix", true],
  [{ stage_name: "node-1_s1_c16", atom_id: "goodput_concurrency_sweep" }, "Goodput SLO 并发扫描 · 并发 16", "goodput_concurrency_sweep", true],
  ["node-4_long_ctx_32k", "上下文长度阶梯 · 32K 上下文", "context_length_ladder", true],
  ["context_length_ladder", "上下文长度阶梯", "context_length_ladder", true],
  [{ stage_name: "05_ctx_64k", atom_id: "05_ctx_64k" }, "上下文长度阶梯 · 64K 上下文", "context_length_ladder", true],
  ["09_custom_unknown", "09_custom_unknown", "", false],
];
for (const [input, expectedLabel, expectedAtomId, expectedRenamed] of cases) {
  const res = SD.resolveStage(input);
  assert(
    res.fullLabel === expectedLabel && res.atomId === expectedAtomId && res.renamed === expectedRenamed,
    "case " + JSON.stringify(input) + " got " + JSON.stringify({ fullLabel: res.fullLabel, atomId: res.atomId, renamed: res.renamed }),
  );
  if (expectedRenamed && typeof input === "string" && input !== expectedAtomId) {
    assert(res.tooltip.includes(input), "tooltip must preserve raw name " + input + ": " + res.tooltip);
  }
  assert(!res.tooltip.includes("c=—"), "lightweight stage ref must not include bogus exec metrics: " + res.tooltip);
}
// Ambiguous suffix across multiple atoms must short-circuit and stay raw (no fallthrough to dynamic rules).
const ambigMap = new Map([
  ["a1", { atom_id: "a1", title: "原子一", stage_templates: [{ stage_suffix: "ctx_64k", stage_label: "一" }] }],
  ["a2", { atom_id: "a2", title: "原子二", stage_templates: [{ stage_suffix: "ctx_64k", stage_label: "二" }] }],
  ["context_length_ladder", { atom_id: "context_length_ladder", title: "上下文长度阶梯", stage_templates: [] }],
]);
const ambigRes = SD.resolveStage("02_ctx_64k", { atomMap: ambigMap });
assert(ambigRes.fullLabel === "02_ctx_64k" && !ambigRes.renamed, "ambiguous suffix must stay raw: " + JSON.stringify(ambigRes));
const ambigDupRes = SD.resolveStage("02_ctx_64k_2", { atomMap: ambigMap });
assert(ambigDupRes.fullLabel === "02_ctx_64k_2" && !ambigDupRes.renamed, "ambiguous dup base suffix must stay raw: " + JSON.stringify(ambigDupRes));
// cleanTitle parity with backend clean_catalog_title edge cases.
assert(SD.cleanTitle("长上下文调优 (Long-Context & Tuning)") === "长上下文调优", "cleanTitle ASCII suffix");
assert(SD.cleanTitle("综合智能题库评测（统一 500 题，默认 30 题分层抽样）") === "综合智能题库评测（统一 500 题，默认 30 题分层抽样）", "cleanTitle keeps Chinese parens");
// Explicit empty Map must be honored (no fallback to global catalog).
const isolated = SD.resolveStage("05_ctx_64k", { atomMap: new Map() });
assert(isolated.fullLabel === "05_ctx_64k" && !isolated.renamed, "explicit empty atomMap must stay raw");

process.stdout.write("OK");
"""
        res = _run_node(harness, _WEB_UI / "app-blueprint.js")
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_study_views_scorecard_wizard_and_reactive_refresh(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
const files = process.argv.slice(2, -1);
const catalog = JSON.parse(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"));
const elements = {};
const makeEl = (id) => ({
  id, innerHTML: "", textContent: "", value: "", hidden: false, open: false, dataset: {},
  classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
  setAttribute() {}, getAttribute() { return ""; }, addEventListener() {},
  querySelector() { return null; }, querySelectorAll() { return []; },
});
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp, Error, Promise,
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {},
  catalogCache: { atoms: catalog, recipes: [] },
  state: { view: "studies", currentUser: "admin", experiments: [], nodes: [] },
  document: {
    getElementById: (id) => elements[id] || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  },
  $: (id) => elements[id] || (elements[id] = makeEl(id)),
  isAdmin: () => true,
  canControlExperiment: () => true,
  fetchJson: async (url) => {
    if (url === "/v1/studies/STU-ZH-1") return { study };
    if (url === "/v1/catalog/atoms") return { atoms: catalog, recipes: [] };
    if (url === "/v1/services") return { services: [] };
    return {};
  },
  getLiveExperimentSummary: () => ({ stage_name: "05_ctx_64k", completed: 2, total: 2, ttft_p95_ms: 3.5, tpot_p95_ms: 11.0 }),
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => String(s || 0) + " 秒",
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
};
context.window = context;
vm.createContext(context);
files.forEach((p) => vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p }));

const SR = context.InferBenchStudyRender;
const SW = context.InferBenchStudyWizard;
const SD = context.InferBenchStageDisplay;

const study = {
  study_id: "STU-ZH-1", name: "中文阶段测试", status: "RUNNING",
  suite_spec: { replicates: 3, atoms: ["context_length_ladder", "prefix_cold_warm_pair"] },
  tracks: [{ name: "exploration", waves: [{ wave_no: 1, arms: [
    { arm_id: "ARM-A0", label: "A0", role: "control", status: "EXECUTING", experiment_id: "EXP-1", started_at: new Date().toISOString() },
  ] }] }],
  arm_runs: [{ arm_id: "ARM-A0", status: "COMPLETED", run_kind: "primary" }],
};
const liveByExp = () => ({ stage_name: "05_ctx_64k", completed: 2, total: 2, ttft_p95_ms: 3.5, tpot_p95_ms: 11.0 });

// Exact screenshot scenario: atomCatalog arg is null, resolved via global catalogCache.
const missionHtml = SR.renderStudyLiveMissionHtml(study, liveByExp, null);
assert(missionHtml.includes("正在压测方案臂 A0（第 2/3 轮） · 上下文长度阶梯 · 64K 上下文"), "mission headline mismatch: " + missionHtml);
assert(missionHtml.includes('title="') && missionHtml.includes("05_ctx_64k"), "mission tooltip must preserve raw 05_ctx_64k: " + missionHtml);
assert(!missionHtml.includes("· 05_ctx_64k<"), "raw 05_ctx_64k must not remain visible text: " + missionHtml);

// Arm track live indicator shows Chinese stage label + raw tooltip.
const tracksHtml = SR.renderStudyTracksHtml(study, [], false, { liveByExp, atomCatalog: null });
assert(tracksHtml.includes("上下文长度阶梯 · 64K 上下文"), "track live label missing Chinese stage: " + tracksHtml);
assert(tracksHtml.includes("05_ctx_64k"), "track tooltip must keep raw stage name: " + tracksHtml);

// Scorecard per_atom_breakdown (both live & offline mirror) renders Chinese + tooltip even for legacy atom_id === stage_name.
const scHtml = SR.renderStudyScorecardHtml({
  study_id: "STU-ZH-1", baseline_arm_id: "ARM-A0", final_verdict: "PENDING", ci_status: "not_available",
  rows: [{ arm_id: "ARM-A0", label: "A0", role: "control", verdict: "PASS_GREEN", metrics: { agg_output_tps: 50, ttft_p95_ms: 10, tpot_p95_ms: 20 } }],
  per_atom_breakdown: [
    { arm_id: "ARM-A0", label: "A0", stage_name: "05_ctx_64k", atom_id: "05_ctx_64k", goodput_tok_s_per_gpu: 50, ttft_p95_ms: 10, tpot_p95_ms: 20, error_rate: 0 },
  ],
});
assert(scHtml.includes(">上下文长度阶梯 · 64K 上下文<"), "scorecard breakdown missing Chinese name: " + scHtml);
assert(scHtml.includes("05_ctx_64k"), "scorecard breakdown tooltip must preserve raw name");

// Aggregate wizard formats stage_names in Chinese and supports Chinese search.
const aggRuns = [{
  run_id: "RUN-1", experiment_id: "EXP-1", experiment_name: "长上下文测试",
  model: "MockModel", overall_verdict: "PASS", finished_at: "2026-12-29T10:00:00Z",
  stage_names: ["05_ctx_64k", "03_spec_c1"], metrics_preview: {},
}];
const aggHtml = SW.renderAggregateRunsHtml(aggRuns, {}, "", null);
assert(aggHtml.includes("上下文长度阶梯 · 64K 上下文") && aggHtml.includes("投机解码代码编辑阶梯 · 低并发档"), "aggregate stage tags missing Chinese: " + aggHtml);
const aggFiltered = SW.renderAggregateRunsHtml(aggRuns, {}, "64K 上下文", null);
assert(aggFiltered.includes("RUN-1"), "aggregate search should match Chinese stage label: " + aggFiltered);

// wireStudiesEvents subscribes to catalog readiness and re-renders #study-stage-filter + detail.
vm.runInContext("wireStudiesEvents(); studyUi.currentStudy = " + JSON.stringify(study) + "; studyUi.atomCatalog = null;", context);
context.catalogCache = { atoms: [], recipes: [] };
// Simulate cold-load before catalog, then catalog arrival.
SD.notifyCatalogUpdated({ atoms: catalog, recipes: [] });
assert(elements["study-stage-filter"].innerHTML.includes("上下文长度阶梯"), "stage filter should update on catalog ready: " + elements["study-stage-filter"].innerHTML);
assert(elements["study-stage-filter"].innerHTML.includes("前缀缓存冷热对拍"), "stage filter missing prefix_cold_warm_pair: " + elements["study-stage-filter"].innerHTML);
assert(elements["study-live-banner"].innerHTML.includes("上下文长度阶梯 · 64K 上下文"), "live banner should update on catalog ready: " + elements["study-live-banner"].innerHTML);
assert(elements["study-tracks-container"].innerHTML.includes("上下文长度阶梯 · 64K 上下文"), "tracks live label should update on catalog ready: " + elements["study-tracks-container"].innerHTML);

// Regression (P1 #1): repeated loadStudy() polls must not leak extra onCatalogReady listeners.
(async () => {
  const origRender = context.renderStudyDetail;
  let detailCalls = 0;
  context.renderStudyDetail = () => { detailCalls += 1; return origRender(); };
  await context.loadStudy("STU-ZH-1");
  await context.loadStudy("STU-ZH-1");
  await context.loadStudy("STU-ZH-1");
  detailCalls = 0;
  SD.notifyCatalogUpdated({ atoms: catalog, recipes: [] });
  assert(detailCalls === 1, "loadStudy must not leak duplicate catalog listeners, got detailCalls=" + detailCalls);
  context.renderStudyDetail = origRender;

  // Regression (P2 #5): openCreateStudyDialog fallback catalog fetch notifies global subscribers.
  let notified = 0;
  const unsub = SD.onCatalogReady(() => { notified += 1; });
  context.__studyTest.studyUi.atomCatalog = null;
  context.catalogCache = { atoms: [], recipes: [] };
  const origGetCatalog = SD.getCatalog;
  SD.getCatalog = () => ({ atoms: [], recipes: [] });
  await context.openCreateStudyDialog();
  SD.getCatalog = origGetCatalog;
  unsub();
  assert(notified === 1, "openCreateStudyDialog fallback fetch must notify catalog listeners, got " + notified);
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        res = _run_node(
            harness,
            _WEB_UI / "app-blueprint.js",
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
            _WEB_UI / "app-studies-wizard.js",
            _WEB_UI / "app-studies.js",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_activity_and_cache_cleanup_show_chinese_stage_names(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
const files = process.argv.slice(2, -1);
const catalog = JSON.parse(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"));
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp, Error,
  catalogCache: { atoms: catalog, recipes: [] },
  state: { view: "activity", experiments: [{ experiment_id: "EXP-1", name: "中文实验" }], nodes: [] },
  ui: {},
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => String(s || 0) + " 秒",
  formatClock: () => "19:00:00",
  formatFullTime: () => "2026-12-29 19:00:00",
  actorLabel: (a) => String(a || ""),
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
  iconSvg: () => "",
};
vm.createContext(context);
files.forEach((p) => vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p }));

// Activity summary uses Chinese stage label while keeping raw stageName field.
const summary = context.resolveEventSummary({
  experimentId: "EXP-1", stageName: "05_ctx_64k", atomId: "context_length_ladder", type: "stage_running",
});
assert(summary === "中文实验 · 上下文长度阶梯 · 64K 上下文", "activity summary mismatch: " + summary);

const groupHtml = context._renderActivityGroupCard({
  isStageBurst: true,
  items: [
    { id: "1", type: "stage_running", cat: "experiment", label: "阶段执行", experimentId: "EXP-1", stageName: "05_ctx_64k", atomId: "context_length_ladder", ts: "2026-12-29T19:00:00Z", raw: '{"stage_name":"05_ctx_64k"}' },
    { id: "2", type: "stage_completed", cat: "experiment", label: "阶段完成", experimentId: "EXP-1", stageName: "05_ctx_64k", atomId: "context_length_ladder", ts: "2026-12-29T19:01:00Z", raw: '{"stage_name":"05_ctx_64k"}' },
  ],
}, new Set(["EXP-1"]), new Set());
assert(groupHtml.includes("上下文长度阶梯 · 64K 上下文"), "activity group card missing Chinese stage: " + groupHtml);
assert(groupHtml.includes('\\"stage_name\\": \\"05_ctx_64k\\"') || groupHtml.includes("05_ctx_64k"), "raw JSON must stay intact");

// Cache cleanup bar shows Chinese before_stage with tooltip, and falls back to raw for unknown stages.
const cleanKnown = context.renderCacheCleanupBar({ status: "ok", before_stage: "05_ctx_64k", total_duration_sec: 1.2, results: [] });
assert(cleanKnown.includes(">上下文长度阶梯 · 64K 上下文<") && cleanKnown.includes("05_ctx_64k"), "cleanup bar missing Chinese before_stage: " + cleanKnown);
const cleanUnknown = context.renderCacheCleanupBar({ status: "failed", before_stage: "01_cold", total_duration_sec: 0.2, results: [] });
assert(cleanUnknown.includes(">01_cold<"), "cleanup bar unknown stage must stay raw: " + cleanUnknown);

process.stdout.write("OK");
"""
        res = _run_node(
            harness,
            _WEB_UI / "app-blueprint.js",
            _WEB_UI / "app-activity.js",
            _WEB_UI / "app-runs-helpers.js",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_offline_studies_listener_no_leak_and_cold_load_refresh(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
const files = process.argv.slice(2, -1);
const catalog = JSON.parse(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"));
const elements = {};
const makeEl = (id) => ({
  id, innerHTML: "", textContent: "", value: "", hidden: false, open: false, dataset: {},
  classList: { toggle() {}, add() {}, remove() {}, contains() { return false; } },
  setAttribute() {}, getAttribute() { return ""; }, addEventListener() {},
  querySelector() { return null; }, querySelectorAll() { return []; },
});
const detailEl = makeEl("offline-study-detail");
let htmlWrites = 0;
let currentHtml = "";
Object.defineProperty(detailEl, "innerHTML", {
  get() { return currentHtml; },
  set(v) { htmlWrites += 1; currentHtml = String(v); },
});
elements["offline-study-detail"] = detailEl;
elements["offline-studies-view"] = makeEl("offline-studies-view");
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp, Error, Promise,
  Element: class Element {},
  setTimeout, clearTimeout,
  catalogCache: { atoms: [], recipes: [] },
  state: { view: "offline", offline: { activeSnapshotId: "B-1" } },
  $: (id) => elements[id] || (elements[id] = makeEl(id)),
  fetchJson: async (url) => {
    if (url.endsWith("/scorecard")) {
      return {
        study_id: "STU-OFF-1", baseline_arm_id: "ARM-A0", final_verdict: "PENDING", ci_status: "not_available",
        rows: [{ arm_id: "ARM-A0", label: "A0", role: "control", verdict: "PASS_GREEN", metrics: { agg_output_tps: 40 } }],
        per_atom_breakdown: [
          { arm_id: "ARM-A0", label: "A0", stage_name: "05_ctx_64k", atom_id: "05_ctx_64k", goodput_tok_s_per_gpu: 40, ttft_p95_ms: 10, tpot_p95_ms: 20, error_rate: 0 },
        ],
      };
    }
    if (url.includes("/studies/STU-OFF-1")) {
      return { study_id: "STU-OFF-1", name: "离线对照", status: "COMPLETED", tracks: [], arm_runs: [] };
    }
    return { exports: [] };
  },
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  _offEsc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => String(s || 0) + " 秒",
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
};
context.window = context;
vm.createContext(context);
files.forEach((p) => vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p }));

(async () => {
  context.wireOfflineStudiesUi();
  context.renderOfflineExportDone(null, { export_id: "EX-1", filename: "m1.tar.gz" }, "EX-1");
  context.renderOfflineExportDone(null, { export_id: "EX-2", filename: "m2.tar.gz" }, "EX-2");
  context.renderOfflineExportDone(null, { export_id: "EX-3", filename: "m3.tar.gz" }, "EX-3");
  await context.loadOfflineStudyDetail("B-1", "STU-OFF-1");
  assert(currentHtml.includes(">05_ctx_64k<"), "before catalog load expected raw stage name: " + currentHtml);
  htmlWrites = 0;
  context.catalogCache = { atoms: catalog, recipes: [] };
  context.InferBenchStageDisplay.notifyCatalogUpdated(context.catalogCache);
  assert(htmlWrites === 1, "renderOfflineExportDone must not leak duplicate listeners, got htmlWrites=" + htmlWrites);
  assert(currentHtml.includes(">上下文长度阶梯 · 64K 上下文<"), "offline study detail should refresh to Chinese: " + currentHtml);
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        res = _run_node(
            harness,
            _WEB_UI / "app-blueprint.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
            _WEB_UI / "app-offline-studies.js",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_live_cache_clears_atom_id_on_stage_change_and_runs_cold_refresh(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
const files = process.argv.slice(2, -1);
const catalog = JSON.parse(fs.readFileSync(process.argv[process.argv.length - 1], "utf8"));
const noteEl = { textContent: "", remove() {} };
const rowEl = {
  getAttribute: (k) => (k === "data-experiment-id" ? "EXP-1" : "RUNNING"),
  querySelector: (sel) => (sel === ".exp-live-note" ? noteEl : null),
};
const makeEl = () => ({
  innerHTML: "", textContent: "", value: "", hidden: false, open: false, dataset: {},
  addEventListener() {}, removeAttribute() {}, setAttribute() {},
  querySelector: () => null, querySelectorAll: () => [],
});
const tbody = makeEl();
tbody.querySelectorAll = () => [rowEl];
const detailPanel = makeEl();
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp, Error,
  setTimeout: () => 0, clearTimeout: () => {}, requestAnimationFrame: () => 0,
  catalogCache: { atoms: [], recipes: [] },
  state: {
    view: "runs", activeDetailExpId: "", filter: "all", query: "", originFilter: "all",
    experiments: [{ experiment_id: "EXP-1", status: "RUNNING", name: "测试" }], nodes: [],
  },
  document: { hidden: false, getElementById: () => makeEl(), querySelector: () => null, querySelectorAll: () => [] },
  $: (id) => (id === "exps-tbody" ? tbody : (id === "exp-detail-panel" ? detailPanel : makeEl())),
  ui: {
    expsTbody: tbody, detailPanel, detailObserve: makeEl(), actionDialog: makeEl(),
    expSearch: makeEl(), expFilters: makeEl(), btnShowMore: makeEl(), btnCloseDetail: makeEl(),
    detailMeta: makeEl(), detailActions: makeEl(), detailStages: makeEl(),
    btnActionCancel: makeEl(), btnActionSubmit: makeEl(),
  },
  bindDialogLightDismiss: () => {},
  esc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => String(s || 0) + " 秒",
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
};
context.window = context;
vm.createContext(context);
files.forEach((p) => vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p }));

// Stage transition without atom_id must clear previous atom_id/atom_title/stage_label.
context.ingestLiveProgressEvent({
  experiment_id: "EXP-1", run_id: "RUN-1", stage_name: "01_smoke",
  atom_id: "baseline_smoke", atom_title: "基准冒烟测试", stage_label: "冒烟",
});
context.ingestLiveProgressEvent({
  experiment_id: "EXP-1", run_id: "RUN-1", stage_name: "02_custom_unknown",
});
const snap = context.getLiveExperimentSummary("EXP-1");
assert(snap.atom_id === "", "stage switch must clear stale atom_id, got " + JSON.stringify(snap));
assert(snap.atom_title === "" && snap.stage_label === "", "stage switch must clear stale display fields: " + JSON.stringify(snap));
const labelAfter = context.InferBenchStageDisplay.formatStageLabel(snap);
assert(labelAfter === "02_custom_unknown", "unknown stage after switch must stay raw, got " + labelAfter);

// #runs live note refreshes automatically when catalog arrives.
context.ingestLiveProgressEvent({ experiment_id: "EXP-1", run_id: "RUN-1", stage_name: "05_ctx_64k" });
context.wireRunsEvents();
context.patchLedgerLiveNote("EXP-1");
assert(noteEl.textContent === "05_ctx_64k", "before catalog load expected raw note, got " + noteEl.textContent);
context.catalogCache = { atoms: catalog, recipes: [] };
context.InferBenchStageDisplay.notifyCatalogUpdated(context.catalogCache);
assert(noteEl.textContent === "上下文长度阶梯 · 64K 上下文", "expected Chinese note after catalog ready, got " + noteEl.textContent);

process.stdout.write("OK");
"""
        res = _run_node(
            harness,
            _WEB_UI / "app-blueprint.js",
            _WEB_UI / "app-observe.js",
            _WEB_UI / "app-runs.js",
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")


class StageDisplayBackendTest(unittest.TestCase):
    def test_clean_catalog_title_and_chinese_default_names(self) -> None:
        self.assertEqual(
            clean_catalog_title("长上下文与 Chunked Prefill 调优 (Long-Context & Chunked Tuning)"),
            "长上下文与 Chunked Prefill 调优",
        )
        self.assertEqual(
            clean_catalog_title("综合智能题库评测（统一 500 题，默认 30 题分层抽样）"),
            "综合智能题库评测（统一 500 题，默认 30 题分层抽样）",
        )

        recipe_spec = compose_experiment_spec(
            node_id="node-1",
            service_id="svc_1",
            target_display_name="主力推理服务",
            recipe_id="quick_onboarding_check",
            engine="httpx",
        )
        self.assertEqual(recipe_spec["name"], "新实例快速上线体检 · 主力推理服务")

        two_atom_spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["baseline_smoke", "context_length_ladder"],
            engine="httpx",
        )
        self.assertEqual(two_atom_spec["name"], "基准冒烟测试 / 上下文长度阶梯 · node-1")

        three_atom_spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["env_probe_and_liveness", "baseline_smoke", "context_length_ladder"],
            engine="httpx",
        )
        self.assertEqual(three_atom_spec["name"], "环境探测与探活 / 基准冒烟测试 等3项 · node-1")

        expected_presets = {
            "ab": "快速 A/B 基准压测 (node-1)",
            "s1_acceptance": "S1 并发阶梯验收 (node-1)",
            "intel": "综合智能题库离线评测 (node-1)",
            "tp_quality_probe": "TP 质量与退化探针 (node-1)",
            "long_context": "32K 长上下文显存压测 (node-1)",
        }
        self.assertEqual(set(PRESET_NAMES), set(expected_presets))
        for preset, expected_name in expected_presets.items():
            spec = build_preset_spec(preset=preset, node_id="node-1")
            self.assertEqual(spec["name"], expected_name)

    def test_comparator_breakdown_and_live_tracker_preserve_atom_id(self) -> None:
        arm = SimpleNamespace(arm_id="ARM-A0", label="A0")
        rows = MultiArmComparator._extract_atom_breakdown(
            arm,
            [
                {
                    "total_allocated_gpus": 8,
                    "stages": [
                        {
                            "stage_name": "05_ctx_64k",
                            "atom_title": "上下文长度阶梯 (4K→16K→32K→64K)",
                            "stage_label": "64K 上下文",
                            "extra_params": {"atom_id": "context_length_ladder"},
                            "metrics": {"agg_output_tps": 80.0, "ttft_p95_ms": 12.0, "tpot_p95_ms": 20.0},
                        }
                    ],
                }
            ],
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["stage_name"], "05_ctx_64k")
        self.assertEqual(rows[0]["atom_id"], "context_length_ladder")
        self.assertEqual(rows[0]["atom_title"], "上下文长度阶梯 (4K→16K→32K→64K)")
        self.assertEqual(rows[0]["stage_label"], "64K 上下文")

        tracker = LiveRunTracker()
        tracker.init_run(
            "RUN-1",
            "EXP-1",
            [
                StageSpec(
                    seq_no=5,
                    stage_name="05_ctx_64k",
                    node_id="node-1",
                    profile="long_context",
                    extra_params={"atom_id": "context_length_ladder"},
                ),
                StageSpec(
                    seq_no=6,
                    stage_name="06_custom",
                    node_id="node-1",
                    profile="custom",
                ),
            ],
        )
        snap = tracker.snapshot("RUN-1")
        assert snap is not None
        self.assertEqual(snap["stages"][0]["atom_id"], "context_length_ladder")
        self.assertNotIn("atom_id", snap["stages"][1])

    def test_orchestrator_emits_explicit_atom_id_field_on_stage_events(self) -> None:
        src = (_REPO_ROOT / "inferbench" / "application" / "orchestrator.py").read_text(encoding="utf-8")
        for ev_type in ("stage_running", "stage_progress", "stage_completed", "stage_failed"):
            needle = f'"type": "{ev_type}"'
            idx = src.find(needle)
            self.assertNotEqual(idx, -1, f"missing event emit for {ev_type}")
            snippet = src[idx : idx + 600]
            self.assertIn('"atom_id": atom_id', snippet, f"{ev_type} must always emit explicit atom_id")
            self.assertNotIn('**({"atom_id": atom_id} if atom_id else {})', snippet)


if __name__ == "__main__":
    unittest.main()
