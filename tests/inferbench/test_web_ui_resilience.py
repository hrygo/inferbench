"""Regression tests for live observability and failure-state Web UI behavior."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


class TestWebUiResilience(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_live_run_charts_keep_annotations_and_pad_controls(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const calls = [];
const btn = { onclick: null, getAttribute: () => "300" };
const slot = {
  innerHTML: "",
  querySelectorAll: () => [btn],
};
const container = {
  querySelector: (selector) => (selector === "[data-telemetry-slot]" ? slot : null),
};
const context = {
  console,
  Promise,
  Date,
  Number,
  Math,
  String,
  Array,
  Object,
  Map,
  JSON,
  encodeURIComponent,
  state: { activeDetailExpId: "exp-1" },
  ui: {},
  esc: (value) => String(value),
  iconSvg: () => "",
  formatNumber: (value) => String(value),
  renderObsEventsList: (items) => "<i data-ann>" + items.map((x) => x.title).join(",") + "</i>",
  fetchJson: async (url) => {
    calls.push(String(url));
    return {
      samples: [
        { ts_ns: 1, hbm_peak_pct: 40, card_util_avg_pct: 60 },
        { ts_ns: 2, hbm_peak_pct: 55, card_util_avg_pct: 70 },
      ],
      progress_series: [{ ts_ns: 1, win_tps: 120, ttft_p95_ms: 80, tpot_p95_ms: 12 }],
      annotations: [{ severity: "warn", title: "alert-A" }],
    };
  },
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__observe = { fetchAndRenderRunTelemetry };",
  context,
);
(async () => {
  await context.__observe.fetchAndRenderRunTelemetry("run-1", "exp-1", container, {
    stages: [{ status: "RUNNING", seq_no: 1, stage_name: "01_smoke" }],
  });
  if (!slot.innerHTML.includes("alert-A")) {
    throw new Error("initial render lost annotations: " + slot.innerHTML);
  }
  if (!slot.innerHTML.includes('data-run-pad="0"')) {
    throw new Error("initial render lost pad controls: " + slot.innerHTML);
  }
  if (typeof btn.onclick !== "function") {
    throw new Error("pad handler was not rewired after render");
  }
  btn.onclick();
  await new Promise((resolve) => setTimeout(resolve, 0));
  if (!calls[calls.length - 1].includes("pad_sec=300")) {
    throw new Error("pad click did not request expanded baseline: " + calls.join(","));
  }
  if (!slot.innerHTML.includes("alert-A")) {
    throw new Error("live rerender lost cached annotations: " + slot.innerHTML);
  }
  process.stdout.write("OK");
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "observe_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-observe.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    def test_error_states_and_accessibility_contracts_are_present(self) -> None:
        topology_js = (_WEB_UI / "app-topology.js").read_text(encoding="utf-8")
        node_observe_js = (_WEB_UI / "app-node-observe.js").read_text(encoding="utf-8")
        nodes_js = (_WEB_UI / "app-nodes.js").read_text(encoding="utf-8")
        runs_js = (_WEB_UI / "app-runs.js").read_text(encoding="utf-8")

        self.assertIn("let topoLoadError", topology_js)
        self.assertIn("拓扑数据不可用", topology_js)
        self.assertIn('role="group"', topology_js)
        self.assertIn('aria-pressed="', topology_js)
        self.assertIn("clusterOverviewRefreshTimer", node_observe_js)
        self.assertIn("读取失败：", node_observe_js)
        self.assertIn("token_setup_hint", nodes_js)
        self.assertIn("const stageCount = planStages.length || stages.length;", runs_js)

    def test_cluster_telemetry_strip_preserves_bottom_spacing(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        self.assertIn(
            "gap: var(--space-2); margin: var(--space-3) 0 var(--space-4);",
            css,
        )

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_empty_ledger_updates_copy_without_overwriting_icon(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const icon = { textContent: "" };
const title = { textContent: "暂无匹配的实验" };
const message = { textContent: "调整筛选条件，或立即生成一份新草稿。" };
const nodes = new Map([
  ["[data-empty-title]", title],
  ["[data-empty-message]", message],
  ["strong", title],
  ["span", icon],
]);
const actions = { innerHTML: "" };
const context = {
  console,
  document: { querySelectorAll: () => [] },
  $: (id) => (id === "exp-empty-actions" ? actions : null),
  state: {
    experiments: [], filter: "all", query: "", sortBy: "created_at",
    sortDir: "desc", visibleLimit: 12,
  },
  ui: {
    expFilters: { querySelectorAll: () => [] },
    expsTbody: { innerHTML: "" },
    expEmpty: { hidden: true, querySelector: (selector) => nodes.get(selector) || null },
    ledgerTable: { hidden: false },
    ledgerCount: { textContent: "" },
    btnShowMore: { hidden: false, textContent: "" },
  },
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__renderLedger = renderLedger;", context);
context.__renderLedger();
if (icon.textContent !== "") {
  throw new Error("empty-state icon was overwritten: " + icon.textContent);
}
if (title.textContent !== "暂无实验记录") {
  throw new Error("unexpected empty-state title: " + title.textContent);
}
if (message.textContent !== "前往编排台生成第一份实验草稿。") {
  throw new Error("unexpected empty-state message: " + message.textContent);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "empty_ledger_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-runs.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_study_publication_requires_ok_and_legacy_event_type_is_normalized(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const context = { console, $: () => null, loadStudy: () => {}, studySetMessage: () => {} };
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__studyTest = { handleStudyEvent, studyRequirePublishOk, studyUi };", context);
const api = context.__studyTest;
api.handleStudyEvent({ event_type: "study.confirmed", study_id: "OTHER", resource_version: 1 });
api.handleStudyEvent({ type: "study.wave_proposed", study_id: "OTHER", resource_version: 2 });
if (api.studyUi.eventLog.length !== 2) throw new Error("study event was dropped");
if (api.studyUi.eventLog[0].event_type !== "study.wave_proposed") throw new Error("legacy type was not normalized");
api.handleStudyEvent({ type: "telemetry_sample" });
if (api.studyUi.eventLog.length !== 2) throw new Error("non-study event was accepted");
let rejected = false;
try { api.studyRequirePublishOk({ ok: false, error: "portal unavailable" }); } catch (err) { rejected = /portal unavailable/.test(err.message); }
if (!rejected) throw new Error("ok=false publication was treated as success");
let missing = false;
try { api.studyRequirePublishOk(null); } catch (err) { missing = true; }
if (!missing) throw new Error("missing publication result was treated as success");
if (api.studyRequirePublishOk({ ok: true, idempotent: true }).ok !== true) throw new Error("ok=true was rejected");
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "study_publication_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-studies.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")
        source = (_WEB_UI / "app-studies.js").read_text(encoding="utf-8")
        self.assertIn('if (action.startsWith("promote-")) studyRequirePublishOk(result);', source)


    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_copy_fallback_uses_open_dialog_and_reports_failures(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const state = { copied: "", execResult: true, selected: null };
function makeTextarea() {
  return { value: "", style: {}, attrs: {}, parent: null,
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener() {},
    focus() {},
    select() { state.selected = this; },
    setSelectionRange() {},
    remove() { this.removed = true; if (state.selected === this) state.selected = null; } };
}
const toastRegion = { children: [],
  appendChild(node) { this.children.push(node); node.remove = () => { const i = this.children.indexOf(node); if (i >= 0) this.children.splice(i, 1); }; },
  get firstElementChild() { return this.children[0] || null; } };
const dialog = { children: [], appendChild(node) { this.children.push(node); node.parent = dialog; } };
const body = { children: [], appendChild(node) { this.children.push(node); node.parent = body; } };
const document = { body,
  querySelector(sel) { return sel === "dialog[open]" ? dialog : null; },
  createElement() { return makeTextarea(); },
  execCommand(cmd) {
    if (cmd !== "copy") return false;
    if (!state.execResult) return false;
    if (state.selected && state.selected.parent === dialog) state.copied = state.selected.value;
    return true;
  } };
const navigator = {};
const context = { console, Promise, Date, Math, JSON, Number, String, Array, Object, Boolean, RegExp, Error,
  encodeURIComponent, decodeURIComponent, document, navigator, state: {}, setTimeout, clearTimeout };
context.window = context;
context.__toastRegion = toastRegion;
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__copyTest = { copyTextWithToast };", context);
vm.runInContext("ui.toastRegion = __toastRegion;", context);
context.__copyTest.copyTextWithToast("secret-token", "个人访问令牌");
if (state.copied !== "secret-token") throw new Error("modal fallback did not copy the token");
if (!dialog.children.some((x) => x.value === "secret-token")) throw new Error("fallback textarea was not mounted in the open dialog");
if (body.children.length) throw new Error("fallback textarea was mounted in the inert body");
const okToast = toastRegion.children[toastRegion.children.length - 1];
if (!okToast || okToast.textContent.indexOf("已复制") !== 0) throw new Error("missing success toast");
state.execResult = false;
context.__copyTest.copyTextWithToast("another-token", "cmd");
const errToast = toastRegion.children[toastRegion.children.length - 1];
if (!errToast || errToast.textContent.indexOf("复制失败") !== 0) throw new Error("failed copy was reported as success");
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "copy_fallback_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-core.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
