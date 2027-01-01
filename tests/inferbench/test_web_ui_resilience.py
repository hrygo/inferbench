"""Regression tests for live observability and failure-state Web UI behavior."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _run_node_harness(harness: str, *scripts: Path) -> subprocess.CompletedProcess[str]:
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "web_ui_harness.js"
        script.write_text(harness, encoding="utf-8")
        return subprocess.run(
            ["node", str(script), *[str(path) for path in scripts]],
            capture_output=True,
            text=True,
            check=False,
        )


class TestWebUiResilience(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_live_run_charts_keep_annotations_and_pad_controls(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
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
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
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
if (!actions.innerHTML.includes("单次压测") || actions.innerHTML.includes("新建实验")) {
  throw new Error("unexpected empty-state actions copy: " + actions.innerHTML);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "empty_ledger_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-runs-helpers.js"), str(_WEB_UI / "app-runs.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_compose_engine_policy_two_tier_and_per_atom_override(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn('name="engine_choice" value="auto"', html)
        self.assertIn('name="engine_choice" value="httpx"', html)
        self.assertNotIn('name="engine_choice" value="evalscope"', html)
        self.assertNotIn('name="engine_choice" value="sglang_bench"', html)
        self.assertNotIn('name="engine_choice" value="vllm_bench"', html)

        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const panel = { hidden: true, innerHTML: "" };
const elMap = new Map();
const makeBtn = () => ({ addEventListener: () => {} });
const context = {
  console,
  Map,
  Set,
  Array,
  Object,
  String,
  Number,
  Boolean,
  $: (id) => {
    if (!elMap.has(id)) elMap.set(id, makeBtn());
    return elMap.get(id);
  },
  iconSvg: () => "",
  esc: (v) => String(v === null || v === undefined ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  cleanCatalogTitle: (v) => String(v || ""),
  ui: { atomOverridePanel: panel, qpRecipe: { value: "" } },
  state: {
    loadMode: "remote",
    engine: "auto",
    selectedNode: "n1",
    nodes: [{ node_id: "n1", status: "online", capabilities: { external_runners: ["evalscope"] } }],
    atomOverrides: {},
  },
  catalogCache: {
    control_available_engines: ["httpx", "evalscope", "sglang_bench"],
    atoms: [
      {
        atom_id: "context_length_ladder",
        title: "上下文长度阶梯",
        preferred_engines: ["sglang_bench", "vllm_bench", "evalscope", "httpx"],
        fallback_engine: "httpx",
        stage_templates: [{ stage_suffix: "ctx_4k", profile: "long_context", concurrency: 4, num_requests: 8, prompt_tokens: 4096, max_tokens: 192 }],
      },
      {
        atom_id: "prefix_ratio_matrix",
        title: "前缀共享率矩阵",
        preferred_engines: ["httpx"],
        fallback_engine: "httpx",
        stage_templates: [{ stage_suffix: "prefix_r0", profile: "prefix_ratio_matrix", concurrency: 8, num_requests: 16, prompt_tokens: 8192, max_tokens: 128 }],
      },
    ],
    atom_engine_matrix: {
      context_length_ladder: {
        httpx: { semantic_scope: "full" },
        evalscope: { semantic_scope: "full" },
        sglang_bench: { semantic_scope: "full" },
        vllm_bench: { semantic_scope: "full" },
      },
      prefix_ratio_matrix: {
        httpx: { semantic_scope: "full" },
        evalscope: { semantic_scope: "generic" },
        sglang_bench: { semantic_scope: "generic" },
        vllm_bench: { semantic_scope: "generic" },
      },
    },
  },
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__compose = { getCompatibleEnginesForAtom, resolveClientEngine, renderAtomOverridePanel, setEditing: (id) => { editingOverrideAtomId = id; } };",
  context,
);
const ctxAtom = context.catalogCache.atoms[0];
const prefixAtom = context.catalogCache.atoms[1];

if (context.__compose.getCompatibleEnginesForAtom(prefixAtom).join(",") !== "httpx") {
  throw new Error("prefix_ratio_matrix must only expose httpx");
}
if (context.__compose.resolveClientEngine(ctxAtom) !== "sglang_bench") {
  throw new Error("expected sglang_bench in remote auto mode");
}
context.state.loadMode = "local_agent";
if (context.__compose.resolveClientEngine(ctxAtom) !== "evalscope") {
  throw new Error("expected evalscope in local_agent mode when node only has evalscope");
}
context.state.engine = "httpx";
if (context.__compose.resolveClientEngine(ctxAtom) !== "httpx") {
  throw new Error("expected httpx when global mode is httpx");
}
context.state.atomOverrides.context_length_ladder = { engine: "evalscope" };
if (context.__compose.resolveClientEngine(ctxAtom) !== "evalscope") {
  throw new Error("expected per-atom override to take precedence over global httpx");
}
context.state.loadMode = "remote";
context.__compose.setEditing("context_length_ladder");
context.__compose.renderAtomOverridePanel();
if (!panel.innerHTML.includes('id="ov-engine"') || !panel.innerHTML.includes('value="vllm_bench" disabled')) {
  throw new Error("expected multi-engine selector with unavailable vllm_bench disabled: " + panel.innerHTML);
}
context.__compose.setEditing("prefix_ratio_matrix");
context.__compose.renderAtomOverridePanel();
if (panel.innerHTML.includes('id="ov-engine"') || !panel.innerHTML.includes("httpx（固定语义专用）")) {
  throw new Error("expected readonly httpx note for httpx-only atom: " + panel.innerHTML);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "compose_engine_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                [
                    "node",
                    str(script),
                    str(_WEB_UI / "app-compose-helpers.js"),
                    str(_WEB_UI / "app-compose-tune.js"),
                    str(_WEB_UI / "app-compose.js"),
                ],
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
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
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
                ["node", str(script), str(_WEB_UI / "app-studies-helpers.js"), str(_WEB_UI / "app-studies-render.js"), str(_WEB_UI / "app-studies-charts.js"), str(_WEB_UI / "app-studies-wizard.js"), str(_WEB_UI / "app-studies.js")],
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
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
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

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_array_overflow_helpers_bound_items_and_escape_html(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console,
  Date,
  Number,
  Math,
  String,
  Array,
  Object,
  Map,
  Set,
  JSON,
  encodeURIComponent,
  decodeURIComponent,
  window: { location: { origin: "http://localhost:8000", protocol: "http:", hostname: "localhost" } },
  document: { documentElement: { dataset: {} }, getElementById: () => null, querySelectorAll: () => [] },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  navigator: {},
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__helpers = { formatBoundedList, renderArrayChips };",
  context,
);
const { formatBoundedList, renderArrayChips } = context.__helpers;

// 1. formatBoundedList empty, within limit, overflow
const emptyFmt = formatBoundedList(["", "  ", null], { maxVisible: 2 });
if (emptyFmt.text !== "—" || emptyFmt.overflowCount !== 0 || emptyFmt.total !== 0) {
  throw new Error("unexpected empty formatBoundedList: " + JSON.stringify(emptyFmt));
}
const smallFmt = formatBoundedList(["node-a", "node-b"], { maxVisible: 3 });
if (smallFmt.text !== "node-a, node-b" || smallFmt.overflowCount !== 0) {
  throw new Error("unexpected small formatBoundedList: " + JSON.stringify(smallFmt));
}
const bigFmt = formatBoundedList(["m1", "m2", "m3", "m4"], { maxVisible: 2 });
if (bigFmt.text !== "m1, m2 +2" || bigFmt.overflowCount !== 2 || bigFmt.fullText !== "m1, m2, m3, m4") {
  throw new Error("unexpected overflow formatBoundedList: " + JSON.stringify(bigFmt));
}

// 2. renderArrayChips empty
const emptyHtml = renderArrayChips([], { emptyHtml: '<span class="none">-</span>' });
if (emptyHtml !== '<span class="none">-</span>') {
  throw new Error("unexpected emptyHtml: " + emptyHtml);
}

// 3. renderArrayChips overflow with interactive +N button & HTML escaping
const overflowHtml = renderArrayChips(
  ["alpha", "beta", "<script>x</script>", "delta&co"],
  { maxVisible: 2, chipClass: "cap-chip", wrapClass: "card-chip-list card-chip-list--end" },
);
if (!overflowHtml.includes("card-chip-list--end")) {
  throw new Error("missing alignEnd class: " + overflowHtml);
}
if (!overflowHtml.includes('data-array-extra="1" hidden')) {
  throw new Error("missing hidden extra container: " + overflowHtml);
}
if (!overflowHtml.includes('data-array-toggle="1"') || !overflowHtml.includes(">+2</button>")) {
  throw new Error("missing +2 toggle button: " + overflowHtml);
}
if (overflowHtml.includes("<script>")) {
  throw new Error("raw script tag was not escaped: " + overflowHtml);
}
if (!overflowHtml.includes("&lt;script&gt;x&lt;/script&gt;") || !overflowHtml.includes("delta&amp;co")) {
  throw new Error("HTML entities missing in escaped output: " + overflowHtml);
}

// 4. renderArrayChips non-expandable mode
const staticHtml = renderArrayChips(["a", "b", "c"], { maxVisible: 1, expandable: false });
if (!staticHtml.includes("card-array-more--static") || staticHtml.includes("data-array-toggle")) {
  throw new Error("non-expandable mode should render static pill: " + staticHtml);
}

process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "array_helpers_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-core.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_card_array_toggle_handler_expands_and_collapses(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
class FakeElement {}
const listeners = {};
const extra = { hidden: true };
const attrs = { "data-more-label": "+3", "aria-expanded": "false" };
const btn = Object.assign(new FakeElement(), {
  textContent: "+3",
  getAttribute: (k) => (k in attrs ? attrs[k] : null),
  setAttribute: (k, v) => { attrs[k] = String(v); },
  closest: (sel) => {
    if (sel === "[data-array-toggle]") return btn;
    if (sel === "[data-array-wrap]") {
      return { querySelector: (q) => (q === "[data-array-extra]" ? extra : null) };
    }
    return null;
  },
});
const context = {
  console,
  Element: FakeElement,
  document: {
    addEventListener: (name, fn) => { listeners[name] = fn; },
    querySelectorAll: () => [],
    getElementById: () => null,
  },
  window: { addEventListener: () => {} },
};
vm.createContext(context);
vm.runInContext(
  js.replace(/\binit\(\);\s*$/, "") + "\n;globalThis.__wire = wireCardArrayToggles;",
  context,
);
context.__wire();
if (typeof listeners.click !== "function") {
  throw new Error("click listener was not registered");
}
let stopped = 0;
const ev = { target: btn, stopPropagation: () => { stopped += 1; } };
listeners.click(ev);
if (stopped !== 1 || extra.hidden !== false || attrs["aria-expanded"] !== "true" || btn.textContent !== "收起") {
  throw new Error("expand transition failed: " + JSON.stringify({ stopped, hidden: extra.hidden, attrs, text: btn.textContent }));
}
listeners.click(ev);
if (stopped !== 2 || extra.hidden !== true || attrs["aria-expanded"] !== "false" || btn.textContent !== "+3") {
  throw new Error("collapse transition failed: " + JSON.stringify({ stopped, hidden: extra.hidden, attrs, text: btn.textContent }));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "array_toggle_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    def test_card_anti_overflow_css_contracts_are_present(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        for token in (
            ".card-chip-list",
            ".card-chip-extra[hidden]",
            ".card-array-more",
            ".service-card",
            ".node-card-head",
            "overflow-wrap: anywhere;",
            ".topo-standalone-grid",
            ".topo-model-rail",
            ".obs-event-agg",
            ".obs-agg-summary",
        ):
            self.assertIn(token, css)

    def test_study_more_popover_escapes_header_card_and_sits_above_stepper(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")

        def _last_decl(rules: list[str], prop: str) -> str | None:
            matches = [
                match
                for rule in rules
                for match in re.finditer(rf"(?<![\w-]){prop}\s*:\s*([^;}}]+)", rule)
            ]
            return matches[-1].group(1).strip() if matches else None

        header_rules = re.findall(r"\.study-header-card\s*\{([^}]*)\}", css)
        self.assertTrue(header_rules, "study-header-card rules missing")
        for rule in header_rules:
            self.assertNotRegex(
                rule,
                r"overflow\s*:\s*hidden\b",
                "study-header-card must never clip its popover with overflow: hidden",
            )
        self.assertEqual(
            _last_decl(header_rules, "overflow"),
            "visible",
            "effective study-header-card overflow must stay visible",
        )
        self.assertEqual(
            _last_decl(header_rules, "z-index"),
            "5",
            "study-header-card must reserve a stacking level above following cards",
        )

        empty_rules = re.findall(r"\.study-empty-hero\s*\{([^}]*)\}", css)
        self.assertEqual(
            _last_decl(empty_rules, "overflow"),
            "hidden",
            "study-empty-hero keeps its own decorative clipping",
        )

        top_rules = re.findall(r"\.study-header-card\s*>\s*\.study-header-top\s*\{([^}]*)\}", css)
        self.assertEqual(
            _last_decl(top_rules, "z-index"),
            "2",
            "dropdown parent must stack above .study-stepper",
        )

        popover_rules = re.findall(r"\.study-more-popover\s*\{([^}]*)\}", css)
        self.assertTrue(
            any(
                re.search(r"position\s*:\s*absolute\b", rule)
                and re.search(r"z-index\s*:\s*30\b", rule)
                for rule in popover_rules
            ),
            "study-more-popover must be positioned and stack above the stepper",
        )
        self.assertTrue(
            any(re.search(r"max-width\s*:\s*calc\(100vw\s*-\s*32px\)", rule) for rule in popover_rules),
            "study-more-popover must not exceed the viewport on narrow screens",
        )
        self.assertTrue(
            any(
                re.search(r"\.study-more-menu\s*\{[^}]*position\s*:\s*static", block)
                and re.search(r"\.study-more-popover\s*\{[^}]*left\s*:\s*0", block)
                and re.search(r"\.study-more-popover\s*\{[^}]*right\s*:\s*0", block)
                for block in re.findall(
                    r"@media\s*\(max-width:\s*640px\)\s*\{((?:[^{}]|\{[^{}]*\})*)\}", css
                )
            ),
            "narrow screens must anchor the popover to the full header width",
        )

        art_rules = re.findall(r"\.study-card-art\s*\{([^}]*)\}", css)
        self.assertTrue(
            any(
                re.search(r"border-top-right-radius\s*:\s*inherit\b", rule)
                and re.search(r"overflow\s*:\s*hidden\b", rule)
                for rule in art_rules
            ),
            "decorative art must clip itself now that the header card no longer hides overflow",
        )
        self.assertEqual(_last_decl(art_rules, "max-width"), "100%")
        self.assertEqual(_last_decl(art_rules, "max-height"), "100%")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_node_observe_filters_noise_and_aggregates_alerts(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console,
  Date,
  Number,
  Math,
  String,
  Array,
  Object,
  Map,
  Set,
  JSON,
  esc: (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"),
  formatClock: (d) => "17:" + String(d.getUTCMinutes()).padStart(2, "0") + ":" + String(d.getUTCSeconds()).padStart(2, "0"),
  formatNumber: (v, digits) => Number(v).toFixed(digits === undefined ? 1 : digits),
  $: () => null,
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__obs = { isMeaningfulInferenceProcess, groupOnlineModels, aggregateObsEvents, renderObsEventsList };",
  context,
);
const { isMeaningfulInferenceProcess, groupOnlineModels, aggregateObsEvents, renderObsEventsList } = context.__obs;

// 1. Noise process filtering
const procs = [
  { engine: "unknown", port: 8001, name: "node", pid: 28223 },
  { engine: "unknown", port: 30000, name: "docker-proxy", pid: 35365 },
  { engine: "nginx_gateway", port: 80, name: "aigs-frontend", pid: 11289, key_flags: {} },
  { engine: "nginx_gateway", port: 8080, name: "argus-kunpeng-e2e-argus-console-1", pid: 32108, key_flags: {} },
  { engine: "vllm", port: 30000, name: "qwen3.8-27b-67c", pid: 62416, key_flags: { "--tensor-parallel-size": "2" } },
];
const kept = procs.filter(isMeaningfulInferenceProcess);
if (kept.length !== 1 || kept[0].engine !== "vllm") {
  throw new Error("expected only vllm process to remain, got: " + JSON.stringify(kept));
}

// 2. Online model grouping drops unreachable non-model ports and merges ports per model
const groups = groupOnlineModels([
  { port: 30000, ok: true, models: ["Qwen3.8-27B"] },
  { port: 30001, ok: true, models: ["Qwen3.8-27B"] },
  { port: 30002, ok: true, models: ["Qwen3.8-27B"] },
  { port: 30003, ok: true, models: ["Qwen3.8-27B"] },
  { port: 8001, ok: false, models: [] },
]);
if (groups.length !== 1 || groups[0].model !== "Qwen3.8-27B" || groups[0].ports.length !== 4) {
  throw new Error("unexpected grouped models: " + JSON.stringify(groups));
}

// 3. Alert aggregation collapses repeated alerts into summary cards with metrics and history
const rawEvents = [
  { severity: "critical", title: "引擎触发请求回退/抢占 (+46)", ts_ns: 600e9 },
  { severity: "critical", title: "引擎触发请求回退/抢占 (+2)", ts_ns: 540e9 },
  { severity: "critical", title: "引擎触发请求回退/抢占 (+20)", ts_ns: 480e9 },
  { severity: "warn", title: "卡间算力不均衡 (89.0%)", ts_ns: 590e9 },
  { severity: "warn", title: "卡间算力不均衡 (28.0%)", ts_ns: 530e9 },
  { severity: "critical", title: "HBM 显存水位红线 (98.3%)", ts_ns: 595e9 },
];
const agg = aggregateObsEvents(rawEvents);
if (agg.length !== 3) {
  throw new Error("expected 3 aggregated alert groups, got: " + JSON.stringify(agg));
}
const preempt = agg.find((g) => g.title.includes("回退/抢占"));
if (!preempt || preempt.count !== 3 || preempt.sumDelta !== 68) {
  throw new Error("unexpected preemption aggregation: " + JSON.stringify(preempt));
}
const html = renderObsEventsList(rawEvents);
if (!html.includes("已汇聚 3 类 · 共 6 次") || !html.includes("×3") || !html.includes("累计 +68") || !html.includes("28.0–89.0%") || !html.includes("obs-agg-history")) {
  throw new Error("aggregated alert HTML missing expected parts: " + html);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "node_observe_ux_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-node-observe-alerts.js"), str(_WEB_UI / "app-node-observe.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_topology_and_services_filter_unknown_noise_and_localize(self) -> None:
        topo_harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console,
  Date,
  Number,
  Math,
  String,
  Array,
  Object,
  Map,
  Set,
  JSON,
  esc: (v) => String(v == null ? "" : v),
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__topo = { isNoiseTopoCluster, _displayRole };",
  context,
);
const { isNoiseTopoCluster, _displayRole } = context.__topo;
const instMap = new Map([
  ["i-unk", { instance_id: "i-unk", engine: "unknown", models: [], role: "unknown" }],
  ["i-ng", { instance_id: "i-ng", engine: "nginx_gateway", models: [], role: "unknown" }],
  ["i-vllm", { instance_id: "i-vllm", engine: "vllm", models: ["Qwen3.8-27B"], role: "unknown" }],
]);
if (!isNoiseTopoCluster({ cluster_id: "unknown-cluster-15", display_name: "unknown-cluster-15", instance_ids: ["i-unk"], models: [] }, instMap)) {
  throw new Error("unknown-cluster should be filtered");
}
if (!isNoiseTopoCluster({ cluster_id: "nginx_gateway-cluster-4", display_name: "nginx_gateway-cluster-4", instance_ids: ["i-ng"], models: [] }, instMap)) {
  throw new Error("model-less nginx_gateway-cluster should be filtered");
}
if (isNoiseTopoCluster({ cluster_id: "vllm-1", display_name: "Qwen3.8-27B", instance_ids: ["i-vllm"], models: ["Qwen3.8-27B"] }, instMap)) {
  throw new Error("real vllm cluster should NOT be filtered");
}
if (_displayRole("unknown") === "未识别" || _displayRole("unknown") !== "推理实例") {
  throw new Error("unknown role should render as 推理实例, got: " + _displayRole("unknown"));
}
process.stdout.write("OK");
"""
        svc_harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console,
  String,
  Array,
  Object,
  esc: (v) => String(v == null ? "" : v),
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__svc = { _svcStatusBadge, _isNoiseService };",
  context,
);
const { _svcStatusBadge, _isNoiseService } = context.__svc;
if (!_svcStatusBadge("active").includes("运行中") || !_svcStatusBadge("unknown").includes("待探测")) {
  throw new Error("status badge should be localized: " + _svcStatusBadge("active") + " / " + _svcStatusBadge("unknown"));
}
if (!_isNoiseService({ source: "discovered", display_name: "unknown-cluster-15", models: [] })) {
  throw new Error("discovered unknown-cluster without models should be filtered");
}
if (_isNoiseService({ source: "composite", display_name: "unknown-cluster-15", models: [] })) {
  throw new Error("manual composite service should never be filtered");
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            t1 = Path(td) / "topo_ux_harness.js"
            t1.write_text(topo_harness, encoding="utf-8")
            r1 = subprocess.run(
                [
                    "node",
                    str(t1),
                    str(_WEB_UI / "app-topology-swimlane.js"),
                    str(_WEB_UI / "app-topology-helpers.js"),
                    str(_WEB_UI / "app-topology.js"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertEqual(r1.stdout, "OK")

            t2 = Path(td) / "svc_ux_harness.js"
            t2.write_text(svc_harness, encoding="utf-8")
            r2 = subprocess.run(["node", str(t2), str(_WEB_UI / "app-services.js")], capture_output=True, text=True, check=False)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertEqual(r2.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_balanced_card_matrix_and_symmetric_grids(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console,
  Number,
  Math,
  String,
  Array,
  Object,
  Map,
  Set,
  esc: (v) => String(v == null ? "" : v),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  $: () => null,
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__grid = { computeBalancedGridCols, renderCardHardwareMatrix };",
  context,
);
const { computeBalancedGridCols, renderCardHardwareMatrix } = context.__grid;
const expected = [
  [1, 1],
  [2, 2],
  [3, 3],
  [4, 4],
  [5, 3],
  [6, 3],
  [7, 4],
  [8, 4],
  [9, 3],
  [12, 4],
  [16, 4],
];
for (const [count, cols] of expected) {
  const actual = computeBalancedGridCols(count);
  if (actual !== cols) {
    throw new Error(`count=${count}: expected cols=${cols}, got ${actual}`);
  }
}
const cards8 = Array.from({ length: 8 }, (_, i) => ({ card_index: i, hbm_pct: 50, util_pct: 40, temp_c: 55, power_w: 220, health_ok: true }));
const html8 = renderCardHardwareMatrix(cards8);
if (!html8.includes('data-cols="4"') || !html8.includes('--grid-cols:4')) {
  throw new Error("8-card matrix should render as 4 columns: " + html8.slice(0, 160));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "balanced_grid_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-node-observe-alerts.js"), str(_WEB_UI / "app-node-observe.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        self.assertIn("grid-template-columns: repeat(var(--grid-cols, 4), minmax(0, 1fr));", css)
        self.assertIn(".sparkline-grid--obs { grid-template-columns: repeat(4, minmax(0, 1fr));", css)
        self.assertIn(".quick-recipe-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));", css)
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr));", css)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_progressive_disclosure_groups_node_events_activity_and_stages(self) -> None:
        obs_harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON,
  esc: (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"),
  formatClock: (d) => "19:" + String(d.getUTCMinutes()).padStart(2, "0") + ":" + String(d.getUTCSeconds()).padStart(2, "0"),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  $: () => null,
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__obs = { renderObsEventsList };", context);
const raw = [
  { severity: "critical", title: "引擎触发请求回退/抢占 (+4)", ts_ns: 900e9 },
  { severity: "warn", title: "节点采集器异常 (error)", ts_ns: 890e9 },
  { severity: "info", title: "实验运行结束: COMPLETED", ts_ns: 880e9 },
];
for (let i = 1; i <= 10; i += 1) {
  raw.push({ severity: "info", title: `阶段启动: ${String(i).padStart(2, "0")}_stage`, ts_ns: (800 - i * 2) * 1e9 });
  raw.push({ severity: "info", title: `阶段完成: ${String(i).padStart(2, "0")}_stage (PASS)`, ts_ns: (801 - i * 2) * 1e9 });
}
const html = context.__obs.renderObsEventsList(raw);
if (!html.includes("引擎触发请求回退/抢占") || !html.includes("节点采集器异常")) {
  throw new Error("critical/warn alerts must remain visible at top: " + html);
}
if (!html.includes("obs-sev-group--lifecycle") || !html.includes("obs-stage-ledger")) {
  throw new Error("stage lifecycle events should be grouped into collapsed ledger: " + html);
}
if (html.includes('<details class="obs-sev-group obs-sev-group--lifecycle" open')) {
  throw new Error("lifecycle ledger must be collapsed by default");
}
process.stdout.write("OK");
"""
        act_harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON,
  esc: (v) => String(v == null ? "" : v),
  formatClock: () => "19:00:00",
  formatFullTime: () => "2026-01-01 19:00:00",
  state: { events: [], eventFilter: "all", sseState: "open", experiments: [], nodes: [] },
  ui: {},
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__act = { groupActivityEvents, classifyEvent };", context);
const burst = [
  { type: "stage_completed", cat: "experiment", experimentId: "exp-1", stageName: "02_s", ts: "2026-01-01T19:00:03Z" },
  { type: "stage_running", cat: "experiment", experimentId: "exp-1", stageName: "02_s", ts: "2026-01-01T19:00:02Z" },
  { type: "stage_completed", cat: "experiment", experimentId: "exp-1", stageName: "01_s", ts: "2026-01-01T19:00:01Z" },
  { type: "node_registered", cat: "node", nodeId: "node-1", ts: "2026-01-01T19:00:00Z" },
];
const grouped = context.__act.groupActivityEvents(burst);
if (grouped.length !== 2 || !grouped[0].isStageBurst || grouped[0].items.length !== 3 || grouped[1].items.length !== 1) {
  throw new Error("expected consecutive experiment stage events to merge into 1 group: " + JSON.stringify(grouped));
}
const hbmMeta = context.__act.classifyEvent({ type: "hbm_high_water" });
const retractedMeta = context.__act.classifyEvent({ type: "retracted_warn" });
if (hbmMeta.label !== "HBM 高水位" || hbmMeta.cat !== "experiment") {
  throw new Error("hbm_high_water label missing: " + JSON.stringify(hbmMeta));
}
if (retractedMeta.label !== "驱逐告警" || retractedMeta.cat !== "experiment") {
  throw new Error("retracted_warn label missing: " + JSON.stringify(retractedMeta));
}
process.stdout.write("OK");
"""
        runs_harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON,
  STAGE_METRICS: [["ttft_p95_ms", "TTFT P95"], ["tpot_p95_ms", "TPOT P95"], ["agg_output_tps", "TPS"]],
  esc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  gateTone: (v) => (v === "PASS" ? "completed" : (v === "WARN" ? "draft" : "failed")),
  expBadge: (s) => "<span>" + s + "</span>",
  formatStageMetric: (_k, v) => String(v ?? "—"),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  formatDuration: (v) => String(v) + "s",
  parseErrorEnvelope: (e) => (e ? { message: String(e) } : null),
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__runs = { renderStageCard };", context);
const maxVals = { ttft: 100, tps: 200 };
const passHtml = context.__runs.renderStageCard(
  { seq_no: 1, stage_name: "01_smoke", status: "COMPLETED", gate_verdict: "PASS", metrics: { ttft_p95_ms: 50, tpot_p95_ms: 10, agg_output_tps: 120 } },
  { engine: "httpx", profile: "smoke" },
  maxVals,
  { collapsible: true },
);
if (!passHtml.startsWith('<details class="stage-card stage-disclosure"') || passHtml.includes(" open>")) {
  throw new Error("PASS stage should be collapsed by default: " + passHtml.slice(0, 120));
}
const failHtml = context.__runs.renderStageCard(
  { seq_no: 2, stage_name: "02_load", status: "FAILED", gate_verdict: "FAIL", error: "OOM", metrics: {} },
  { engine: "httpx", profile: "smoke" },
  maxVals,
  { collapsible: true },
);
if (!failHtml.includes(" open>")) {
  throw new Error("FAILED stage should auto-open: " + failHtml.slice(0, 120));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            for name, src, targets in (
                ("obs_tier_harness.js", obs_harness, (_WEB_UI / "app-node-observe-alerts.js", _WEB_UI / "app-node-observe.js")),
                ("act_group_harness.js", act_harness, (_WEB_UI / "app-activity.js",)),
                ("runs_stage_harness.js", runs_harness, (_WEB_UI / "app-runs-helpers.js", _WEB_UI / "app-runs.js")),
            ):
                script = Path(td) / name
                script.write_text(src, encoding="utf-8")
                res = subprocess.run(["node", str(script), *[str(t) for t in targets]], capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, f"{name} failed: {res.stderr}")
                self.assertEqual(res.stdout, "OK")

        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        for cls in (".obs-sev-group", ".obs-stage-ledger", ".ui-disclosure-more", ".stage-disclosure", ".topo-group-disclosure"):
            self.assertIn(cls, css)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_failed_stage_card_uses_plan_stage_instead_of_first_stage_summary(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
function el() { return { innerHTML: "", textContent: "", hidden: false }; }
const ui = {
  detailLive: el(), detailStatusWrap: el(), detailVerdictWrap: el(), detailTitle: el(),
  detailMeta: el(), detailActions: el(), detailKpis: el(), detailInsights: el(),
  detailObserve: null, detailStages: el(),
};
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON,
  STAGE_METRICS: [["ttft_p95_ms", "TTFT P95"], ["tpot_p95_ms", "TPOT P95"], ["agg_output_tps", "TPS"]],
  esc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  gateTone: (v) => (v === "PASS" ? "completed" : (v === "WARN" ? "draft" : "failed")),
  expBadge: (s) => "<span>" + s + "</span>",
  formatStageMetric: (_k, v) => String(v ?? "—"),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  formatDuration: (v) => (v === null || v === undefined ? "—" : String(v) + "s"),
  formatFullTime: () => "2026-01-01 00:00:00",
  formatBoundedList: (items) => {
    const text = (items || []).join(", ") || "—";
    return { text: text, fullText: text };
  },
  actorLabel: (v) => String(v || "—"),
  canControlExperiment: () => false,
  iconSvg: () => "",
  parseErrorEnvelope: (err) => err ? {
    layer: err.layer || "control_plane",
    code: err.code || "",
    message: err.message || String(err),
    hint: err.hint || "",
    retryable: false,
  } : null,
  $: () => null,
  state: { activeDetailExpId: "", activeDetailStatus: "" },
  ui: ui,
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__runs = { renderDetail, renderStageCard };",
  context,
);
const planStages = [
  { seq_no: 1, stage_name: "01_env_probe", node_id: "node-a", engine: "httpx", profile: "env_probe" },
  { seq_no: 2, stage_name: "02_baseline_smoke", node_id: "node-a", engine: "sglang_bench", profile: "long_context" },
  { seq_no: 3, stage_name: "03_vllm_tune", node_id: "node-a", engine: "vllm_bench", profile: "decode_tune" },
];
const failure = { layer: "control_plane", code: "STAGE_EXECUTION_ERROR", message: "stage aborted" };
const matchedData = {
  experiment: {
    experiment_id: "exp-94", name: "multi-stage failure", status: "FAILED",
    created_at: "2026-01-01T00:00:00Z", resource_version: 3, owner_name: "tester", created_by: "human",
  },
  plan: { plan_version: 2, estimated_duration_sec: 120, stages: planStages },
  runs: [{
    run_id: "run-1",
    summary: {
      overall_verdict: "FAIL",
      engine: "httpx",
      profile: "env_probe",
      stages: [
        { seq_no: 1, stage_name: "01_env_probe", node_id: "node-a", status: "COMPLETED", gate_verdict: "PASS",
          metrics: { engine: "httpx", profile: "env_probe", ttft_p95_ms: 10 } },
        { seq_no: 2, stage_name: "02_baseline_smoke", node_id: "node-a", status: "FAILED", gate_verdict: "FAIL",
          metrics: {}, error: failure },
        { seq_no: 99, stage_name: "03_vllm_tune", node_id: "node-a", status: "FAILED", gate_verdict: "FAIL",
          metrics: {}, error: failure },
      ],
    },
  }],
  stages: [],
};
context.__runs.renderDetail(matchedData);
const matchedHtml = ui.detailStages.innerHTML;
if (!matchedHtml.includes("sglang_bench / long_context")) {
  throw new Error("seq_no-matched failed stage lost its plan engine/profile: " + matchedHtml);
}
if (!matchedHtml.includes("vllm_bench / decode_tune")) {
  throw new Error("stage_name-matched failed stage lost its plan engine/profile: " + matchedHtml);
}
if (matchedHtml.split("httpx / env_probe").length - 1 !== 1) {
  throw new Error("first-stage summary engine/profile leaked to later stage cards: " + matchedHtml);
}

const unmatchedData = {
  experiment: matchedData.experiment,
  plan: { plan_version: 2, estimated_duration_sec: 120, stages: planStages },
  runs: [{
    run_id: "run-2",
    summary: {
      overall_verdict: "FAIL", engine: "httpx", profile: "env_probe",
      stages: [
        { seq_no: 42, stage_name: "04_orphan_stage", node_id: "node-a", status: "FAILED",
          gate_verdict: "FAIL", metrics: {}, error: failure },
      ],
    },
  }],
  stages: [],
};
context.__runs.renderDetail(unmatchedData);
const unmatchedHtml = ui.detailStages.innerHTML;
if (!unmatchedHtml.includes("node-a · — / —")) {
  throw new Error("unmatched stage should fall back to em dashes: " + unmatchedHtml);
}
if (unmatchedHtml.includes("httpx / env_probe")) {
  throw new Error("unmatched stage borrowed the first-stage summary engine/profile: " + unmatchedHtml);
}

const planStage = { seq_no: 2, stage_name: "02_baseline_smoke", engine: "plan_engine", profile: "plan_profile" };
const maxVals = { ttft: 0, tps: 0 };
const planOnly = context.__runs.renderStageCard(
  { seq_no: 2, stage_name: "02_baseline_smoke", status: "FAILED", gate_verdict: "FAIL", metrics: {} },
  planStage, maxVals, {},
);
if (!planOnly.includes("plan_engine / plan_profile")) {
  throw new Error("empty metrics should fall back to planStage engine/profile: " + planOnly);
}
const metricsWin = context.__runs.renderStageCard(
  { seq_no: 2, stage_name: "02_baseline_smoke", status: "COMPLETED", gate_verdict: "PASS",
    metrics: { engine: "metrics_engine", profile: "metrics_profile" } },
  planStage, maxVals, {},
);
if (!metricsWin.includes("metrics_engine / metrics_profile") || metricsWin.includes("plan_engine")) {
  throw new Error("metrics engine/profile must take precedence over planStage: " + metricsWin);
}
const stageWin = context.__runs.renderStageCard(
  { seq_no: 2, stage_name: "02_baseline_smoke", status: "COMPLETED", gate_verdict: "PASS",
    engine: "stage_engine", profile: "stage_profile",
    metrics: { engine: "metrics_engine", profile: "metrics_profile" } },
  planStage, maxVals, {},
);
if (!stageWin.includes("stage_engine / stage_profile") || stageWin.includes("metrics_engine")) {
  throw new Error("stage engine/profile must take precedence over metrics and planStage: " + stageWin);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "failed_stage_plan_profile_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-runs-helpers.js"), str(_WEB_UI / "app-runs.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_compose_override_panel_exposes_kv_pool_and_coding_prefix_knobs(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const elements = new Map();
function makeEl(id, val = "") {
  const listeners = {};
  const el = {
    id,
    value: String(val),
    hidden: false,
    innerHTML: "",
    addEventListener(evt, fn) { listeners[evt] = fn; },
    click() { if (listeners.click) listeners.click(); },
  };
  elements.set(id, el);
  return el;
}
const panel = makeEl("atom-override-panel");
const context = {
  console,
  Number,
  Math,
  String,
  Array,
  Object,
  JSON,
  Set,
  Map,
  $: (id) => elements.get(id) || null,
  esc: (v) => String(v),
  pad2: (n) => String(n).padStart(2, "0"),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t),
  freshFlow: () => ({}),
  showToast: () => {},
  ui: { atomOverridePanel: panel },
  state: { atomOverrides: {} },
  catalogCache: {
    atoms: [
      {
        atom_id: "kv_cache_eviction_thrash",
        title: "KV 缓存驱逐与抖动压测",
        stage_templates: [{ concurrency: 12, num_requests: 24, prompt_tokens: 16384, max_tokens: 128, extra_params: { pool_count: 3, shared_prefix_ratio: 0.8 } }],
      },
      {
        atom_id: "coding_multiturn_session",
        title: "长程编码多轮会话",
        stage_templates: [{ concurrency: 6, num_requests: 24, prompt_tokens: 12288, max_tokens: 384, extra_params: { turns_per_user: 4, tool_pause_ms: 250 } }],
      },
    ],
  },
};
vm.createContext(context);
vm.runInContext(
  js + "\n;syncPolicyUi = () => {}; renderExecutionBlueprint = () => {}; globalThis.__composeTest = { setEditing: (id) => { editingOverrideAtomId = id; }, renderAtomOverridePanel };",
  context,
);

// 1. kv_cache_eviction_thrash override flow
elements.clear();
for (const [id, val] of [["ov-conc", 16], ["ov-reqs", 32], ["ov-ptok", 153600], ["ov-mtok", 1024], ["ov-rate", ""], ["ov-pool-count", 16], ["ov-prefix-ratio", 0.9]]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
const btnApplyKv = makeEl("btn-ov-apply");
context.__composeTest.setEditing("kv_cache_eviction_thrash");
context.__composeTest.renderAtomOverridePanel();
if (!panel.innerHTML.includes("独立前缀池数") || !panel.innerHTML.includes("前缀复用比例")) {
  throw new Error("missing Chinese KV eviction tuning labels: " + panel.innerHTML);
}
btnApplyKv.click();
const kvOv = context.state.atomOverrides.kv_cache_eviction_thrash;
if (!kvOv || kvOv.extra_params.pool_count !== 16 || kvOv.extra_params.shared_prefix_ratio !== 0.9) {
  throw new Error("unexpected KV eviction override: " + JSON.stringify(kvOv));
}

// 2. coding_multiturn_session override flow
elements.clear();
for (const [id, val] of [["ov-conc", 8], ["ov-reqs", 24], ["ov-ptok", 153600], ["ov-mtok", 1024], ["ov-rate", ""], ["ov-prefix-mode", "per_session"], ["ov-prefix-ratio", 0.9], ["ov-sys-tokens", 4096], ["ov-turns", 3]]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
const btnApplyCoding = makeEl("btn-ov-apply");
context.__composeTest.setEditing("coding_multiturn_session");
context.__composeTest.renderAtomOverridePanel();
for (const label of ["前缀隔离模式", "前缀复用比例", "公共系统前缀 Tokens", "单会话轮数"]) {
  if (!panel.innerHTML.includes(label)) {
    throw new Error("missing Chinese coding tuning label " + label);
  }
}
btnApplyCoding.click();
const codingOv = context.state.atomOverrides.coding_multiturn_session;
if (
  !codingOv ||
  codingOv.extra_params.session_prefix_mode !== "per_session" ||
  codingOv.extra_params.shared_prefix_ratio !== 0.9 ||
  codingOv.extra_params.shared_system_tokens !== 4096 ||
  codingOv.extra_params.turns_per_user !== 3
) {
  throw new Error("unexpected coding override: " + JSON.stringify(codingOv));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "compose_override_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                [
                    "node",
                    str(script),
                    str(_WEB_UI / "app-compose-helpers.js"),
                    str(_WEB_UI / "app-compose-tune.js"),
                    str(_WEB_UI / "app-compose.js"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_scoped_sse_refresh_fetches_only_the_affected_domain(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const calls = [];
const patched = [];
const detailCalls = [];
let topologyCalls = 0;
let serviceLoads = 0;
let renderLedgerCalls = 0;
let renderFleetCalls = 0;
const context = {
  console, Promise, Set, Map, Array, Object, String, Number, Date, JSON, encodeURIComponent,
  setTimeout, clearTimeout,
  state: {
    connected: true,
    view: "runs",
    experiments: [{ experiment_id: "exp-1", status: "RUNNING", name: "exp one" }],
    activeDetailExpId: "",
    nodes: [],
    lastUpdated: null,
  },
  ui: { detailPanel: { open: false }, pageSubtitle: { textContent: "" } },
  $: () => null,
  fetchJson: async (url) => {
    calls.push(String(url));
    if (url === "/v1/experiments/exp-1") {
      return {
        experiment: { experiment_id: "exp-1", status: "RUNNING", name: "exp two" },
        plan: { stages: [] },
        runs: [],
      };
    }
    if (url === "/v1/nodes") return [{ node_id: "node-1", status: "online", card_count: 1 }];
    throw new Error("unexpected fetch " + url);
  },
  patchLedgerExperimentRow: (id) => patched.push(String(id)),
  loadExperimentDetail: async (id, opts) => { detailCalls.push({ id, opts }); },
  renderLedger: () => { renderLedgerCalls += 1; },
  renderNodeSelect: () => {},
  renderFleet: () => { renderFleetCalls += 1; },
  renderMetrics: () => {},
  renderOverview: () => {},
  loadGlobalTopology: async () => { topologyCalls += 1; },
  loadServices: async () => { serviceLoads += 1; },
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__scope = { scheduleScopedRefresh, flushScopedRefreshes, resolveSseRefreshScope };", context);
(async () => {
  const api = context.__scope;
  const scopes = {
    stage_progress: "live", node_telemetry: "live", telemetry_sample: "live",
    topology_changed: "topology", node_registered: "node", preflight_collected: "node",
    agent_package_uploaded: "node", enrollment_code_created: "node", lease_renew_ok: "node",
    stage_completed: "experiment", experiment_confirmed: "experiment",
    run_started: "experiment", run_finished: "experiment",
    service_created: "service", services_synced: "service",
    export_created: "export", export_reconciled: "export", mystery_event: "activity",
  };
  for (const [type, expected] of Object.entries(scopes)) {
    if (api.resolveSseRefreshScope(type) !== expected) throw new Error("wrong scope for " + type);
  }
  api.scheduleScopedRefresh({ type: "stage_running", experiment_id: "exp-1" });
  await api.flushScopedRefreshes();
  if (JSON.stringify(calls) !== JSON.stringify(["/v1/experiments/exp-1"])) {
    throw new Error("experiment event hit unrelated endpoints: " + JSON.stringify(calls));
  }
  if (context.state.experiments[0].name !== "exp two" || !patched.includes("exp-1") || renderLedgerCalls !== 0) {
    throw new Error("experiment event did not patch the matching ledger row in place");
  }
  if (detailCalls.length !== 0) throw new Error("closed drawer should not be reloaded");
  context.ui.detailPanel.open = true;
  context.state.activeDetailExpId = "exp-1";
  calls.length = 0;
  api.scheduleScopedRefresh({ type: "stage_completed", experiment_id: "exp-1" });
  await api.flushScopedRefreshes();
  if (JSON.stringify(calls) !== JSON.stringify(["/v1/experiments/exp-1"])) {
    throw new Error("open drawer hit unrelated endpoints: " + JSON.stringify(calls));
  }
  if (detailCalls.length !== 1 || detailCalls[0].opts.silent !== true || detailCalls[0].opts.data.experiment.name !== "exp two") {
    throw new Error("open drawer was not silently refreshed from the fetched group payload");
  }
  calls.length = 0;
  api.scheduleScopedRefresh({ type: "node_registered", node_id: "node-1" });
  await api.flushScopedRefreshes();
  if (JSON.stringify(calls) !== JSON.stringify(["/v1/nodes"])) {
    throw new Error("node event fetched unrelated endpoints: " + JSON.stringify(calls));
  }
  if (renderFleetCalls !== 1 || context.state.nodes[0].node_id !== "node-1") {
    throw new Error("node event did not refresh the node view in place");
  }
  calls.length = 0;
  api.scheduleScopedRefresh({ type: "topology_changed" });
  await api.flushScopedRefreshes();
  if (topologyCalls !== 1 || calls.length !== 0) throw new Error("topology event scope is wrong");
  calls.length = 0;
  api.scheduleScopedRefresh({ type: "service_created", service_id: "service-1" });
  await api.flushScopedRefreshes();
  if (serviceLoads !== 1 || calls.length !== 0) throw new Error("service event scope is wrong");
  topologyCalls = 0;
  calls.length = 0;
  for (const type of ["telemetry_sample", "stage_progress", "node_telemetry"]) api.scheduleScopedRefresh({ type });
  await api.flushScopedRefreshes();
  if (calls.length !== 0 || topologyCalls !== 0) throw new Error("live events triggered network fetches");
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        result = _run_node_harness(harness, _WEB_UI / "app-refresh-scope.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_in_place_morph_preserves_details_and_node_identity(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
function textNode(v) {
  return { nodeType: 3, nodeName: "#text", nodeValue: String(v), childNodes: [], cloneNode() { return textNode(v); } };
}
function el(name, attrs, children) {
  const obj = {
    nodeType: 1,
    nodeName: name.toUpperCase(),
    attributes: (attrs || []).map(([n, v]) => ({ name: n, value: String(v) })),
    childNodes: [],
    parentNode: null,
    get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; },
    getAttribute(n) { const a = this.attributes.find((x) => x.name === n); return a ? a.value : null; },
    hasAttribute(n) { return this.attributes.some((x) => x.name === n); },
    setAttribute(n, v) { const a = this.attributes.find((x) => x.name === n); if (a) a.value = String(v); else this.attributes.push({ name: n, value: String(v) }); },
    removeAttribute(n) { this.attributes = this.attributes.filter((x) => x.name !== n); },
    appendChild(c) { c.parentNode = this; this.childNodes.push(c); return c; },
    removeChild(c) { const i = this.childNodes.indexOf(c); if (i >= 0) this.childNodes.splice(i, 1); c.parentNode = null; return c; },
    replaceChild(n, o) { const i = this.childNodes.indexOf(o); if (i >= 0) { this.childNodes[i] = n; n.parentNode = this; o.parentNode = null; } return o; },
    cloneNode(deep) {
      const copy = el(name, this.attributes.map((a) => [a.name, a.value]), []);
      if (deep) this.childNodes.forEach((c) => copy.appendChild(c.cloneNode(true)));
      return copy;
    },
  };
  (children || []).forEach((c) => obj.appendChild(c));
  return obj;
}
const context = { console, Array, Map, String };
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__dom = { morphDomNode };", context);
const oldDetails = el("details", [["class", "stage-card stage-disclosure"], ["data-stage-key", "1|smoke"], ["open", ""]], [
  textNode("A"),
  el("summary", [["class", "stage-disclosure-summary"]], [el("strong", [], [textNode("old")])]),
]);
const oldText = oldDetails.childNodes[0];
const oldSummary = oldDetails.childNodes[1];
const oldStrong = oldSummary.childNodes[0];
const nextDetails = el("details", [["class", "stage-card stage-disclosure"], ["data-stage-key", "2|load"], ["data-gate", "failed"]], [
  textNode("A"),
  el("summary", [["class", "stage-disclosure-summary"]], [el("strong", [], [textNode("new")])]),
  el("div", [["class", "stage-disclosure-body"]], [textNode("body")]),
]);
if (context.__dom.morphDomNode(oldDetails, nextDetails) !== oldDetails) throw new Error("same-root morph replaced the root");
if (!oldDetails.hasAttribute("open")) throw new Error("details open state was lost");
if (oldDetails.childNodes[0] !== oldText || oldDetails.childNodes[1] !== oldSummary || oldSummary.childNodes[0] !== oldStrong) {
  throw new Error("unchanged subtree nodes were replaced");
}
if (oldStrong.childNodes[0].nodeValue !== "new") throw new Error("changed text content was not updated");
if (oldDetails.getAttribute("data-stage-key") !== "2|load" || oldDetails.getAttribute("data-gate") !== "failed") {
  throw new Error("root attributes were not updated");
}
if (oldDetails.childNodes.length !== 3 || oldDetails.childNodes[2].nodeName !== "DIV") throw new Error("new child was not appended");
if (context.__dom.morphDomNode(oldDetails, el("article", [], [])).nodeName !== "ARTICLE") {
  throw new Error("tag-name change did not create a replacement root");
}
process.stdout.write("OK");
"""
        result = _run_node_harness(harness, _WEB_UI / "app-refresh-dom.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_telemetry_sequence_guard_and_stable_sparkline_ids(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const pending = [];
const slot = { innerHTML: "", querySelectorAll: () => [] };
const container = { querySelector: (sel) => (sel === "[data-telemetry-slot]" ? slot : null) };
const context = {
  console, Promise, Date, Number, Math, String, Array, Object, Map, JSON, encodeURIComponent, setTimeout, clearTimeout,
  state: { activeDetailExpId: "exp-1" },
  ui: {},
  esc: (value) => String(value),
  iconSvg: () => "",
  formatNumber: (value, digits) => Number(value).toFixed(digits === undefined ? 1 : digits),
  renderObsEventsList: (items) => "<i>" + items.map((x) => x.title).join(",") + "</i>",
  fetchJson: (url) => new Promise((resolve) => { pending.push({ url: String(url), resolve }); }),
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__t = { fetchAndRenderRunTelemetry, setPad: (v) => { runObsPadSec = v; }, renderTelemetryCharts, cache: () => LIVE_TELEMETRY_CACHE.get('run-1') };", context);
(async () => {
  const t = context.__t;
  const pOld = t.fetchAndRenderRunTelemetry("run-1", "exp-1", container, { stages: [] });
  if (pending.length !== 1 || !pending[0].url.includes("pad_sec=0")) throw new Error("initial telemetry request missing");
  t.setPad(300);
  const pNew = t.fetchAndRenderRunTelemetry("run-1", "exp-1", container, { stages: [] });
  if (pending.length !== 2 || !pending[1].url.includes("pad_sec=300")) throw new Error("new pad request missing");
  pending[1].resolve({ samples: [{ ts_ns: 2, hbm_peak_pct: 90 }, { ts_ns: 3, hbm_peak_pct: 92 }], progress_series: [], annotations: [] });
  await pNew;
  if (!slot.innerHTML.includes("92.0%")) throw new Error("new telemetry response was not rendered");
  pending[0].resolve({ samples: [{ ts_ns: 1, hbm_peak_pct: 12 }, { ts_ns: 2, hbm_peak_pct: 13 }], progress_series: [], annotations: [] });
  await pOld;
  if (!slot.innerHTML.includes("92.0%") || slot.innerHTML.includes("13.0%")) throw new Error("stale telemetry overwrote newer content");
  if (!t.cache() || t.cache()[1].hbm_peak_pct !== 92) throw new Error("stale telemetry overwrote newer cache");

  const seriesA = [
    { elapsed_sec: 0, hbm_peak_pct: 10, card_util_avg_pct: 20, card_temp_max_c: 40, host_ram_pct: 30, engine_kv_cache_usage_pct: 5, engine_cache_hit_rate: 0.5, engine_queue_depth: 1 },
    { elapsed_sec: 2, hbm_peak_pct: 20, card_util_avg_pct: 30, card_temp_max_c: 50, host_ram_pct: 40, engine_kv_cache_usage_pct: 8, engine_cache_hit_rate: 0.6, engine_queue_depth: 2 },
  ];
  const seriesB = seriesA.map((s) => Object.assign({}, s, { hbm_peak_pct: s.hbm_peak_pct + 5 }));
  const htmlA = t.renderTelemetryCharts(seriesA, { progressSeries: [{ in_flight: 1 }, { in_flight: 2 }] });
  const htmlB = t.renderTelemetryCharts(seriesB, { progressSeries: [{ in_flight: 1 }, { in_flight: 2 }] });
  const idsA = Array.from(htmlA.matchAll(/id="(sg_[^"]+)"/g)).map((m) => m[1]);
  const idsB = Array.from(htmlB.matchAll(/id="(sg_[^"]+)"/g)).map((m) => m[1]);
  if (idsA.length < 7 || JSON.stringify(idsA) !== JSON.stringify(idsB)) throw new Error("gradient ids are not stable");
  const expectedKeys = ["detail-hbm", "detail-util", "detail-temp", "detail-ram", "detail-kv", "detail-hit-queue", "detail-tps", "detail-ttft", "detail-tpot", "detail-inflight"];
  for (const key of expectedKeys) {
    if (!htmlA.includes('data-spark-key="' + key + '"')) throw new Error("missing stable sparkline key " + key);
  }
  if (htmlA === htmlB) throw new Error("chart markup did not reflect new values");
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        result = _run_node_harness(harness, _WEB_UI / "app-observe.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_live_progress_coalesces_and_patches_only_affected_ledger_rows(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const scheduled = [];
const patched = [];
let renderLedgerCalls = 0;
const context = {
  console, Promise, Date, Number, Math, String, Array, Object, Map, Set, JSON, encodeURIComponent, setTimeout, clearTimeout,
  requestAnimationFrame: (cb) => { scheduled.push(cb); return scheduled.length; },
  state: { view: "runs", activeDetailExpId: "exp-1", experiments: [] },
  ui: { detailPanel: { open: false }, detailObserve: null },
  document: { hidden: false },
  lastDetailData: null,
  patchLedgerLiveNote: (id) => { patched.push(String(id)); },
  renderLedger: () => { renderLedgerCalls += 1; },
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__live = { ingestLiveProgressEvent, scheduleLiveFlush };", context);
const live = context.__live;
live.ingestLiveProgressEvent({ experiment_id: "exp-1", run_id: "run-1", seq_no: 1, stage_name: "stage A", current_tps: 10 });
live.ingestLiveProgressEvent({ experiment_id: "exp-1", run_id: "run-1", seq_no: 1, stage_name: "stage B", current_tps: 20 });
live.ingestLiveProgressEvent({ experiment_id: "exp-2", run_id: "run-2", seq_no: 2, stage_name: "other" });
if (scheduled.length !== 1) throw new Error("progress bursts were not coalesced to one animation frame");
if (patched.length !== 0 || renderLedgerCalls !== 0) throw new Error("DOM was updated before the coalesced frame");
scheduled.shift()();
if (patched.sort().join(",") !== "exp-1,exp-2") throw new Error("expected only affected rows to be patched");
if (renderLedgerCalls !== 0) throw new Error("full ledger rerender was called during live progress");
context.document.hidden = true;
patched.length = 0;
live.ingestLiveProgressEvent({ experiment_id: "exp-1", run_id: "run-1", seq_no: 2, stage_name: "stage C" });
scheduled.shift()();
if (patched.length !== 0) throw new Error("hidden page patched DOM");
context.document.hidden = false;
live.scheduleLiveFlush();
if (!scheduled.length) throw new Error("visibility recovery did not schedule a flush");
scheduled.shift()();
if (patched.join(",") !== "exp-1") throw new Error("visibility recovery did not apply the deferred patch");
process.stdout.write("OK");
"""
        result = _run_node_harness(harness, _WEB_UI / "app-observe.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    def test_scoped_refresh_modules_are_wired_and_replace_full_refresh_paths(self) -> None:
        index = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        runs_js = (_WEB_UI / "app-runs.js").read_text(encoding="utf-8")
        observe_js = (_WEB_UI / "app-observe.js").read_text(encoding="utf-8")
        app_js = (_WEB_UI / "app.js").read_text(encoding="utf-8")
        self.assertIn('src="./app-refresh-dom.js', index)
        self.assertIn('src="./app-refresh-scope.js', index)
        self.assertIn("scheduleScopedRefresh(parsed)", app_js)
        self.assertIn("sseReconnectPending", app_js)
        self.assertIn("patchDetailStages(ui.detailStages", runs_js)
        self.assertIn("patchLedgerLiveNote", runs_js)
        self.assertIn("morphDomHtml(slot, html)", observe_js)
        self.assertIn("telemetrySeq", observe_js)
        self.assertNotIn("missionEl.innerHTML = renderLiveMissionControl", observe_js)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_non_admin_can_create_study_sync_services_and_control_owned_study(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const elements = {};
function mkEl(id) {
  return {
    id, hidden: true, innerHTML: "", textContent: "", value: "", dataset: {},
    classList: { toggle() {}, add() {}, remove() {} },
    setAttribute() {}, removeAttribute() {}, addEventListener() {},
    querySelectorAll() { return []; },
  };
}
const ids = [
  "btn-header-primary", "btn-open-create-study", "btn-export-all",
  "btn-open-add-node", "btn-sync-services", "btn-open-add-service",
  "btn-refresh-topology", "btn-events-pause", "btn-events-clear",
  "sse-status-pill", "btn-compose-add-node", "study-empty-state",
  "study-active-view", "study-empty-create", "study-cta-bar",
  "study-gate", "study-tracks-container",
];
ids.forEach((id) => { elements[id] = mkEl(id); });
const context = {
  console,
  window: { location: { hash: "" }, addEventListener() {} },
  document: {
    getElementById: (id) => elements[id] || null,
    querySelector: () => null,
    querySelectorAll: () => [],
    title: "",
  },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  $: (id) => elements[id] || null,
  ui: {
    btnHeaderPrimary: elements["btn-header-primary"],
    btnOpenCreateStudy: elements["btn-open-create-study"],
    btnExportAll: elements["btn-export-all"],
    btnOpenAddNode: elements["btn-open-add-node"],
    btnSyncServices: elements["btn-sync-services"],
    btnOpenAddService: elements["btn-open-add-service"],
    btnRefreshTopology: elements["btn-refresh-topology"],
    btnEventsPause: elements["btn-events-pause"],
    btnEventsClear: elements["btn-events-clear"],
    sseStatusPill: elements["sse-status-pill"],
  },
};
vm.createContext(context);
for (const p of process.argv.slice(2)) {
  vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p });
}
vm.runInContext(`
  initWorkspaceUi();
  setCurrentPrincipal({ name: "alice", role: "user", is_admin: false });
  state.view = "overview";
  state.experiments = [{ experiment_id: "exp-1", status: "COMPLETED" }];
  syncHeaderControls("overview");
  if ($("btn-header-primary").hidden !== true) throw new Error("overview header should hide duplicate primary compose CTA");
  state.view = "runs";
  state.experiments = [];
  syncHeaderControls("runs");
  if ($("btn-header-primary").hidden !== true) throw new Error("empty runs view should hide header primary CTA");
  state.experiments = [{ experiment_id: "exp-1", status: "COMPLETED" }];
  syncHeaderControls("runs");
  if ($("btn-header-primary").hidden !== false) throw new Error("non-empty runs view should show header primary CTA");
  state.view = "studies";
  studyUi.currentStudy = null;
  renderStudyDetail();
  if ($("study-empty-create").hidden !== false) throw new Error("non-admin empty-state create-study button hidden");
  if ($("btn-open-create-study").hidden !== true) throw new Error("empty studies view should hide duplicate header create-study button");
  studyUi.currentStudy = { study_id: "STU-1", owner_name: "alice", status: "DRAFT", tracks: [] };
  renderStudyDetail();
  if ($("btn-open-create-study").hidden !== false) throw new Error("non-admin header create-study button hidden when study active");
  syncHeaderControls("services");
  if ($("btn-sync-services").hidden !== false) throw new Error("non-admin sync-services button hidden");
  if ($("btn-open-add-service").hidden !== true) throw new Error("non-admin add-service button should remain hidden");
  if (!studyCanMutate({ owner_name: "alice" })) throw new Error("owner should be able to mutate own study");
  if (studyCanMutate({ owner_name: "bob" })) throw new Error("non-owner should not mutate other user's study");
  renderStudyCtaBar({ study_id: "STU-1", owner_name: "alice", status: "COMPLETED" });
  const doneHtml = $("study-cta-bar").innerHTML;
  if (!doneHtml.includes("promote-all")) throw new Error("owner missing promote CTA");
  ["study-menu-group", '<hr class="study-menu-sep"', "检查方案配置", "归档本地结论快照", "同步至外部发布平台", "未配置"].forEach((s) => {
    if (!doneHtml.includes(s)) throw new Error("completed menu missing: " + s);
  });
  ["Phase 1", "Phase 2", "臂预检", "装配 Finals", "触发 S4", "锁定轨道胜者", 'data-study-modal="abort"', 'data-study-modal="finals"'].forEach((s) => {
    if (doneHtml.includes(s)) throw new Error("completed menu should not include: " + s);
  });
  renderStudyCtaBar({ study_id: "STU-RUN", owner_name: "alice", status: "RUNNING" });
  const runHtml = $("study-cta-bar").innerHTML;
  if (!runHtml.includes('data-study-modal="abort"') || !runHtml.includes("中止当前实验")) throw new Error("running menu missing abort");
  if (!runHtml.includes('data-study-modal="preflight"') || !runHtml.includes("检测服务就绪")) throw new Error("running menu missing preflight");
  renderStudyCtaBar({ study_id: "STU-MT", owner_name: "alice", status: "COMPLETED", topology_mode: "multi_track_tournament" });
  const mtHtml = $("study-cta-bar").innerHTML;
  if (!mtHtml.includes('data-study-modal="finals"') || !mtHtml.includes("发起多轨决赛复测")) throw new Error("multi-track menu missing finals");
  renderStudyCtaBar({ study_id: "STU-2", owner_name: "bob", status: "COMPLETED" });
  if ($("study-cta-bar").innerHTML.includes("promote-all")) throw new Error("non-owner should see read-only CTA");
  setCurrentPrincipal({ name: "admin", role: "admin", is_admin: true });
  if (!studyCanMutate({ owner_name: "bob" })) throw new Error("admin should mutate any study");
`, context);
process.stdout.write("OK");
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-core.js",
            _WEB_UI / "app-workspace.js",
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
            _WEB_UI / "app-studies-wizard.js",
            _WEB_UI / "app-studies.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_study_detail_merges_bundle_tracks_and_arms(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const elements = {};
const calls = [];
let rejectPost = false;
const check = (cond, msg) => { if (!cond) throw new Error(msg); };
const flatBundle = {
  study: {
    study_id: "STU-UAT-1", name: "AB Study", status: "COMPLETED",
    topology_mode: "two_arm_ab", owner_name: "admin", resource_version: 5,
  },
  resource_version: 5,
  tracks: [{ track_id: "TRK-1", study_id: "STU-UAT-1", seq_no: 1, name: "main", track_kind: "exploration" }],
  waves: [
    { wave_id: "WAV-2", track_id: "TRK-1", wave_no: 2, name: "Wave 2" },
    { wave_id: "WAV-1", track_id: "TRK-1", wave_no: 1, name: "Wave 1" },
  ],
  arms: [
    { arm_id: "ARM-B0", wave_id: "WAV-1", seq_no: 2, label: "B0", role: "challenger", status: "COMPLETED", verdict: "PASS_GREEN" },
    { arm_id: "ARM-A0", wave_id: "WAV-1", seq_no: 1, label: "A0", role: "control", status: "COMPLETED", verdict: "PASS_GREEN" },
  ],
  arm_runs: [{ arm_id: "ARM-A0", run_id: "RUN-1" }],
  waivers: [{ waiver_code: "COMPARABILITY_ENV_MISMATCH", reason: "kept" }],
};
const nestedBundle = {
  study: {
    study_id: "STU-NESTED", name: "Nested Study", status: "DRAFT",
    topology_mode: "two_arm_ab", owner_name: "admin", resource_version: 2,
  },
  tracks: [{
    track_id: "TRK-N1", name: "nested", track_kind: "exploration",
    waves: [{ wave_id: "WAV-N1", wave_no: 1, arms: [
      { arm_id: "ARM-N1", label: "N0", role: "control", status: "PENDING" },
    ] }],
  }],
};
const context = {
  console, Promise, Date, Number, Math, String, Array, Object, Set, Map, JSON, RegExp,
  fetchJson: async (url, opts) => {
    calls.push((opts && opts.method || "GET") + " " + url);
    if (opts && opts.method === "POST" && rejectPost) throw new Error("mock post failure");
    if (url === "/v1/studies/STU-UAT-1") return flatBundle;
    if (url === "/v1/studies/STU-NESTED") return nestedBundle;
    if (url.endsWith("/scorecard")) {
      return {
        study_id: "STU-UAT-1", baseline_arm_id: "ARM-A0",
        ci_status: "available", final_verdict: "SINGLE_WINNER",
        rows: [
          { arm_id: "ARM-A0", label: "A0", role: "control", verdict: "PASS_GREEN", replicas: 5,
            metrics: { goodput_tok_s_per_gpu: 500, s2b_tpot_p95_ms: 20 } },
          { arm_id: "ARM-B0", label: "B0", role: "challenger", verdict: "PASS_GREEN", replicas: 5,
            metrics: { goodput_tok_s_per_gpu: 620, s2b_tpot_p95_ms: 14 } },
        ],
      };
    }
    throw new Error("unexpected fetch " + url);
  },
  $: (id) => elements[id] || (elements[id] = {
    id, innerHTML: "", textContent: "", hidden: false, value: "", checked: false,
    dataset: {}, style: {},
    addEventListener() {}, setAttribute() {}, getAttribute() { return null; },
    querySelectorAll() { return []; }, showModal() {}, close() {},
  }),
  document: { querySelectorAll: () => [], getElementById: () => null },
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__study = { loadStudy, studyUi, openStudyActionModal, studyRunAction, normalizeStudyBundle, studyCollectArms };", context);
(async () => {
  await context.__study.loadStudy("STU-UAT-1");
  const study = context.__study.studyUi.currentStudy;
  check(study.tracks.length === 1, "bundle tracks were not merged");
  check(study.tracks[0].waves.length === 2 && study.tracks[0].waves[0].wave_id === "WAV-1", "flat waves were not grouped/sorted");
  check(study.tracks[0].waves[0].arms.length === 2 && study.tracks[0].waves[0].arms[0].label === "A0", "flat arms were not grouped/sorted");
  check(study.waves.length === 2 && study.arms.length === 2, "bundle sibling waves/arms were dropped");
  check(study.arm_runs.length === 1 && study.waivers.length === 1, "bundle sibling fields were dropped");
  const tracksHtml = elements["study-tracks-container"].innerHTML;
  check((tracksHtml.match(/study-arm-card/g) || []).length === 2, "arm cards were not rendered: " + tracksHtml);
  check(tracksHtml.includes("A0") && tracksHtml.includes("B0"), "arm labels missing");
  check(elements["study-kpis"].innerHTML.includes("1 轨 · 2 臂"), "KPI did not show track/arm counts");
  const options = elements["study-baseline-select"].innerHTML;
  check(options.includes('value="A0"') && options.includes('value="B0"'), "baseline selector missing arms");
  context.__study.openStudyActionModal("select-winner");
  const modalFields = elements["study-action-fields"].innerHTML;
  check(modalFields.includes('<select name="track">') && modalFields.includes('value="main"'), "select-winner modal missing track option");
  check(modalFields.includes('<select name="winner">') && modalFields.includes('value="A0"') && modalFields.includes('value="B0"'), "select-winner modal missing arm options");
  rejectPost = true;
  await context.__study.studyRunAction("select-winner", { track: "main", winner: "B0" });
  check(context.__study.studyUi.currentStudy.tracks[0].waves[0].arms.length === 2, "failed action wiped normalized tracks/arms");
  context.__study.openStudyActionModal("select-winner");
  const reopenedFields = elements["study-action-fields"].innerHTML;
  check(reopenedFields.includes('value="A0"') && reopenedFields.includes('value="B0"'), "reopened modal lost arm options after failed action");
  check(context.__study.studyUi.scorecard && context.__study.studyUi.scorecard.final_verdict === "SINGLE_WINNER", "scorecard was not loaded");
  check(calls.includes("GET /v1/studies/STU-UAT-1") && calls.includes("GET /v1/studies/STU-UAT-1/scorecard"), "unexpected fetch sequence: " + calls.join(","));
  context.__study.openStudyActionModal("preflight");
  const preflightFields = elements["study-action-fields"].innerHTML;
  const preflightSelect = preflightFields.match(/<select name="arm">([\s\S]*?)<\/select>/);
  check(!!preflightSelect, "preflight modal missing arm select");
  check(preflightSelect[1].includes('value="A0"') && preflightSelect[1].includes('value="B0"'), "preflight modal missing arm options");
  const flatOnly = context.__study.normalizeStudyBundle({
    study: { study_id: "STU-FLAT", status: "DRAFT" },
    waves: [{ wave_id: "WAV-F", track_id: "TRK-F", wave_no: 2 }],
    arms: [
      { label: "C1", role: "challenger", wave_id: "WAV-F", seq_no: 2 },
      { label: "C0", role: "control", wave_id: "WAV-F", seq_no: 1 },
    ],
  });
  const collected = context.__study.studyCollectArms(flatOnly);
  check(collected.length === 2 && collected[0].label === "C0" && collected[0]._waveNo === 2 && collected[0]._track === "TRK-F", "flat arms fallback failed: " + JSON.stringify(collected));
  await context.__study.loadStudy("STU-NESTED");
  check(context.__study.studyUi.currentStudy.tracks[0].waves[0].arms[0].label === "N0", "pre-nested bundle regressed");
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        result = _run_node_harness(harness, _WEB_UI / "app-studies-helpers.js", _WEB_UI / "app-studies-render.js", _WEB_UI / "app-studies-charts.js", _WEB_UI / "app-studies-wizard.js", _WEB_UI / "app-studies.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_offline_study_picker_reads_studies_envelope(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const elements = {};
const check = (cond, msg) => { if (!cond) throw new Error(msg); };
let response = {
  studies: [
    { study_id: "STU-OFF-1", name: "Offline AB", status: "COMPLETED" },
    { study_id: "STU-OFF-2", name: "Offline Matrix", status: "DRAFT" },
  ],
  count: 2,
};
const context = {
  console, Promise, Date, Number, Math, String, Array, Object, Set, Map, JSON, RegExp,
  state: { experiments: [] },
  fetchJson: async (url) => {
    check(url === "/v1/studies", "unexpected fetch " + url);
    return response;
  },
  $: (id) => elements[id] || null,
  esc: (value) => String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
};
elements["offline-exp-picker"] = { innerHTML: "" };
elements["offline-study-picker"] = { innerHTML: "" };
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__offline = { loadOfflineStudies, offlineState };", context);
(async () => {
  await context.__offline.loadOfflineStudies();
  const state = context.__offline.offlineState;
  check(state.studies.length === 2 && state.studies[0].study_id === "STU-OFF-1", "studies field was not parsed");
  check(state.studiesLoaded === true, "studiesLoaded was not set");
  const html = elements["offline-study-picker"].innerHTML;
  check(html.includes('data-pick-study="STU-OFF-1"') && html.includes("Offline Matrix"), "study picker did not render studies: " + html);
  check(!html.includes("暂无 A/B/N 对照实验"), "empty state shown despite studies");
  response = { items: [{ study_id: "STU-LEGACY", name: "Legacy" }], count: 1 };
  await context.__offline.loadOfflineStudies();
  check(state.studies.length === 1 && state.studies[0].study_id === "STU-LEGACY", "items fallback regressed");
  response = [{ study_id: "STU-ARR", name: "Array" }];
  await context.__offline.loadOfflineStudies();
  check(state.studies.length === 1 && state.studies[0].study_id === "STU-ARR", "array response regressed");
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        result = _run_node_harness(harness, _WEB_UI / "app-offline.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_study_create_service_dropdown_and_arm_label_readability(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");

function makeEl(id) {
  return { id, innerHTML: "", textContent: "", value: "", hidden: false, open: false,
    dataset: {}, showModal() { this.open = true; }, close() { this.open = false; } };
}
const elements = {};
for (const id of [
  "create-study-dialog", "study-create-error", "sc-arms-list", "sc-service",
  "study-tracks-container", "study-empty-state", "study-active-view",
  "study-status-badge", "study-id-chip", "study-mode-chip", "study-title",
  "study-meta-line", "study-kpis", "study-baseline-select", "study-waivers-list",
  "study-raw-json",
]) {
  elements[id] = makeEl(id);
}
const servicesPayload = {
  services: [
    {
      service_id: "svc_stale_0001",
      display_name: "Qwen3-32B-Stale",
      source: "discovered",
      target_kind: "direct",
      models: ["Qwen3-32B"],
      member_node_ids: ["node-b"],
      members: [{ node_id: "node-b", physical_device_indices: [0, 1] }],
      status: "stale",
    },
    {
      service_id: "svc_arch_0002",
      display_name: "Archived-Model",
      source: "discovered",
      target_kind: "direct",
      models: ["Archived-Model"],
      member_node_ids: ["node-z"],
      status: "archived",
    },
    {
      service_id: "svc_noise_0003",
      display_name: "unknown-cluster-1",
      source: "discovered",
      target_kind: "router",
      models: [],
      member_node_ids: ["node-x"],
      status: "active",
    },
    {
      service_id: "svc_pd_0004",
      display_name: "DeepSeek-R1-Prod",
      source: "discovered",
      target_kind: "router",
      architecture: "pd_disaggregated",
      models: ["deepseek-r1-671b"],
      member_node_ids: ["node-p1", "node-d1"],
      members: [{ node_id: "node-p1", role: "prefill" }, { node_id: "node-d1", role: "decode" }],
      entry_urls: ["http://203.0.113.10:8000"],
      status: "active",
    },
    {
      service_id: "svc_dup_0005",
      display_name: "Llama-3-70B",
      source: "discovered",
      target_kind: "direct",
      models: ["Llama-3-70B"],
      member_node_ids: ["node-a"],
      members: [{ node_id: "node-a", physical_device_indices: [0, 1, 2, 3] }],
      entry_urls: ["http://203.0.113.20:8000"],
      status: "active",
    },
    {
      service_id: "svc_dup_0006",
      display_name: "Llama-3-70B",
      source: "discovered",
      target_kind: "direct",
      models: ["Llama-3-70B"],
      member_node_ids: ["node-a"],
      members: [{ node_id: "node-a", physical_device_indices: [4, 5, 6, 7] }],
      entry_urls: ["http://203.0.113.20:8001"],
      status: "active",
    },
    {
      service_id: "svc_gw_0007",
      display_name: "External-GW",
      source: "external_gateway",
      target_kind: "gateway",
      models: ["glm-5"],
      entry_urls: ["https://api.example.invalid/v1"],
      status: "active",
    },
    {
      service_id: "svc_sameurl_0008",
      display_name: "Shared-Proxy",
      source: "discovered",
      target_kind: "direct",
      models: ["Shared-Proxy"],
      member_node_ids: ["node-c"],
      members: [{ node_id: "node-c", physical_device_indices: [0, 1] }],
      entry_urls: ["http://203.0.113.30:8080"],
      status: "active",
    },
    {
      service_id: "svc_sameurl_0009",
      display_name: "Shared-Proxy",
      source: "discovered",
      target_kind: "direct",
      models: ["Shared-Proxy"],
      member_node_ids: ["node-c"],
      members: [{ node_id: "node-c", physical_device_indices: [2, 3] }],
      entry_urls: ["http://203.0.113.30:8080"],
      status: "active",
    },
    {
      service_id: "svc_nomodel_0010",
      display_name: "Manual-Svc",
      source: "composite",
      target_kind: "direct",
      models: [],
      entry_urls: ["http://203.0.113.40:9000"],
      status: "active",
    },
    {
      service_id: "svc_nourl_0011",
      display_name: "Node-Only",
      source: "discovered",
      target_kind: "direct",
      models: ["node-only-model"],
      member_node_ids: ["node-a", "node-b", "node-c"],
      status: "active",
    },
    {
      service_id: "svc_multi_0012",
      display_name: "Multi-Model",
      source: "discovered",
      target_kind: "direct",
      models: ["Model-A", "Model-B"],
      entry_urls: ["http://203.0.113.50:7000"],
      status: "active",
    },
    {
      service_id: "svc_multientry_0013",
      display_name: "Multi-Entry",
      source: "discovered",
      target_kind: "direct",
      models: ["Multi-EP"],
      effective_entry_urls: ["http://203.0.113.60:7100/", "http://203.0.113.61:7200"],
      entry_urls: ["http://203.0.113.99:9999"],
      status: "active",
    },
    {
      service_id: "svc_degraded_0014",
      display_name: "Slow-Model",
      source: "discovered",
      target_kind: "direct",
      models: ["Slow-Model"],
      member_node_ids: ["node-d"],
      entry_urls: ["http://203.0.113.70:7300"],
      status: "degraded",
    },
  ],
};
const coldStudyBundle = {
  study: { study_id: "STU-COLD", name: "Cold Study", status: "DRAFT", owner_name: "alice", topology_mode: "two_arm_ab" },
  tracks: [{ track_id: "TRK-1", name: "exploration", seq_no: 1 }],
  waves: [{ wave_id: "WAV-1", track_id: "TRK-1", wave_no: 1 }],
  arms: [{ arm_id: "ARM-1", wave_id: "WAV-1", seq_no: 1, label: "A0", role: "control", service_id: "svc_pd_0004" }],
};
const fetchLog = [];
const context = {
  console, Promise, Date, Math, JSON, Number, String, Array, Object, Boolean, RegExp, Error, Set, Map,
  encodeURIComponent, decodeURIComponent,
  document: { getElementById: (id) => elements[id] || null, querySelectorAll: () => [] },
  $: (id) => elements[id] || null,
  fetchJson: async (url) => {
    fetchLog.push(url);
    if (url === "/v1/services") return servicesPayload;
    if (url === "/v1/studies/STU-COLD") return coldStudyBundle;
    return {};
  },
  state: { connected: true, currentUser: "alice", view: "studies" },
};
context.window = context;
vm.createContext(context);
for (const p of process.argv.slice(2)) {
  vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p });
}
(async () => {
  // 1. Cold-load of #studies detail should lazily fetch /v1/services and resolve arm service display_name.
  await vm.runInContext('loadStudy("STU-COLD")', context);
  if (!fetchLog.includes("/v1/services")) throw new Error("cold loadStudy did not fetch /v1/services");
  const coldTracksHtml = elements["study-tracks-container"].innerHTML;
  if (!coldTracksHtml.includes("服务: DeepSeek-R1-Prod") || !coldTracksHtml.includes('title="svc_pd_0004"')) {
    throw new Error("cold-loaded arm card did not resolve service display name: " + coldTracksHtml);
  }
  // 2. When loadServices() completes while a study is displayed, arm cards re-render with resolved names.
  vm.runInContext('studyUi.services = []; SVC_STATE.items = []; renderStudyTracks(studyUi.currentStudy);', context);
  if (!elements["study-tracks-container"].innerHTML.includes("服务: svc_pd_0004")) {
    throw new Error("expected raw fallback before loadServices()");
  }
  await vm.runInContext("loadServices()", context);
  if (!elements["study-tracks-container"].innerHTML.includes("服务: DeepSeek-R1-Prod")) {
    throw new Error("loadServices() did not refresh displayed study arm cards");
  }
  // 3. Create-study dialog service dropdown rendering, filtering, sorting, and disambiguation.
  await vm.runInContext("openCreateStudyDialog()", context);
  if (!elements["create-study-dialog"].open) throw new Error("dialog did not open");
  const html = elements["sc-service"].innerHTML;
  const opts = Array.from(html.matchAll(/<option value="([^"]*)">([^<]*)<\/option>/g)).map((m) => ({ value: m[1], label: m[2] }));
  if (opts[0].value !== "" || opts[0].label !== "不限定 / 按臂指定") throw new Error("missing default empty option");
  const values = opts.map((o) => o.value);
  if (values.includes("svc_arch_0002")) throw new Error("archived service should be filtered");
  if (values.includes("svc_stale_0001")) throw new Error("stale service should be filtered");
  if (values.includes("svc_noise_0003")) throw new Error("noise service should be filtered");
  if (opts.length !== 12) throw new Error("unexpected option count: " + opts.length + " " + JSON.stringify(opts));
  // Active services sort before degraded ones; degraded keeps a visible status suffix.
  if (opts[opts.length - 1].value !== "svc_degraded_0014") throw new Error("degraded service should sort after active services");
  if (opts[opts.length - 1].label !== "Slow-Model · 203.0.113.70:7300 [降级]") {
    throw new Error("degraded label mismatch: " + opts[opts.length - 1].label);
  }
  const labelOf = (sid) => { const o = opts.find((x) => x.value === sid); return o ? o.label : ""; };
  const pdLabel = labelOf("svc_pd_0004");
  if (pdLabel !== "deepseek-r1-671b · 203.0.113.10:8000") {
    throw new Error("PD service label must be model + host:port: " + pdLabel);
  }
  if (pdLabel.includes("node-p1") || pdLabel.includes("PD分离")) {
    throw new Error("PD service label kept redundant node/topology text: " + pdLabel);
  }
  if (labelOf("svc_dup_0005") !== "Llama-3-70B · 203.0.113.20:8000" || labelOf("svc_dup_0006") !== "Llama-3-70B · 203.0.113.20:8001") {
    throw new Error("duplicate services were not distinguished by entry host:port: " + JSON.stringify([labelOf("svc_dup_0005"), labelOf("svc_dup_0006")]));
  }
  // Identical model + host:port options get service_id disambiguation.
  if (
    labelOf("svc_sameurl_0008") !== "Shared-Proxy · 203.0.113.30:8080 (svc_sameurl_0008)"
    || labelOf("svc_sameurl_0009") !== "Shared-Proxy · 203.0.113.30:8080 (svc_sameurl_0009)"
  ) {
    throw new Error("same-URL collision lost service_id disambiguation: " + JSON.stringify([labelOf("svc_sameurl_0008"), labelOf("svc_sameurl_0009")]));
  }
  if (labelOf("svc_gw_0007") !== "glm-5 · api.example.invalid/v1") {
    throw new Error("gateway service label mismatch: " + labelOf("svc_gw_0007"));
  }
  if (labelOf("svc_nomodel_0010") !== "Manual-Svc · 203.0.113.40:9000") {
    throw new Error("model-less service should fall back to display_name: " + labelOf("svc_nomodel_0010"));
  }
  if (labelOf("svc_nourl_0011") !== "node-only-model · node-a,node-b 等3节点") {
    throw new Error("URL-less service should fall back to node summary: " + labelOf("svc_nourl_0011"));
  }
  if (labelOf("svc_multi_0012") !== "Model-A +1 · 203.0.113.50:7000") {
    throw new Error("multi-model service should annotate +N: " + labelOf("svc_multi_0012"));
  }
  if (labelOf("svc_multientry_0013") !== "Multi-EP · 203.0.113.60:7100 (+1)") {
    throw new Error("multi-entry service should prefer effective entry urls and annotate +N: " + labelOf("svc_multientry_0013"));
  }
  for (const o of opts.slice(1)) {
    if (/^svc_[0-9a-z_]+$/i.test(o.label)) throw new Error("option still displays raw service_id: " + JSON.stringify(o));
  }
  // Arm selects reuse the same "model · host:port" labels.
  const W = vm.runInContext("InferBenchStudyWizard", context);
  const armSelectHtml = W.renderWizardArmsHtml(
    vm.runInContext("studyUi.wizardArms", context),
    vm.runInContext("studyUi.services", context),
    "two_arm_ab",
  );
  if (!armSelectHtml.includes(">deepseek-r1-671b · 203.0.113.10:8000</option>")) {
    throw new Error("arm service select missing model + host:port label: " + armSelectHtml);
  }
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-services-helpers.js",
            _WEB_UI / "app-services.js",
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
            _WEB_UI / "app-studies-wizard.js",
            _WEB_UI / "app-studies.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

        # Also verify standalone app-studies.js fallback uses display_name (not raw service_id).
        fallback_harness = r"""
const fs = require("fs");
const vm = require("vm");
const sc = { innerHTML: "" };
const dlg = { open: false, showModal() { this.open = true; } };
const context = {
  console, Promise, Date, Math, JSON, Number, String, Array, Object, Boolean, RegExp, Error, Set,
  document: { querySelectorAll: () => [] },
  $: (id) => (id === "create-study-dialog" ? dlg : (id === "sc-service" ? sc : null)),
  fetchJson: async () => ({ services: [
    { service_id: "svc_fb_001", display_name: "Fallback-Service" },
    { service_id: "svc_fb_url", display_name: "Fallback-URL", models: ["FB-Model"], entry_urls: ["http://203.0.113.88:8080"] },
    { service_id: "svc_fb_stale", display_name: "Stale-Fallback", status: "stale" },
    { service_id: "svc_fb_arch", display_name: "Archived-Fallback", status: "archived" },
  ] }),
};
context.window = context;
vm.createContext(context);
for (const p of process.argv.slice(2)) {
  vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p });
}
(async () => {
  await vm.runInContext("openCreateStudyDialog()", context);
  if (!sc.innerHTML.includes('<option value="svc_fb_001">Fallback-Service</option>')) {
    throw new Error("standalone fallback did not render display_name: " + sc.innerHTML);
  }
  if (!sc.innerHTML.includes('<option value="svc_fb_url">FB-Model · 203.0.113.88:8080</option>')) {
    throw new Error("standalone fallback did not render model + host:port: " + sc.innerHTML);
  }
  if (sc.innerHTML.includes("svc_fb_stale") || sc.innerHTML.includes("svc_fb_arch")) {
    throw new Error("standalone fallback kept stale/archived services: " + sc.innerHTML);
  }
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        fallback_result = _run_node_harness(
            fallback_harness,
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies.js",
        )
        self.assertEqual(fallback_result.returncode, 0, fallback_result.stderr)
        self.assertEqual(fallback_result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_json_imported_study_preflight_lists_all_arms(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const check = (cond, msg) => { if (!cond) throw new Error(msg); };
const elements = {};
const calls = [];
const preflightPosts = [];
const yamlSource = JSON.stringify({
  name: "JSON 导入正交实验",
  topology_mode: "ofat_orthogonal",
  suite_spec: { atoms: ["a"] },
  tracks: [{ name: "exploration", waves: [{ wave_no: 1, arms: [
    { label: "A0", role: "control" },
    { label: "B1", role: "challenger" },
    { label: "B2", role: "challenger" },
    { label: "B3", role: "challenger" },
  ] }] }],
});
const detailBundle = () => ({
  study: { study_id: "STU-JSON-1", name: "JSON 导入正交实验", status: "DRAFT", topology_mode: "ofat_orthogonal",
    owner_name: "admin", resource_version: 7 },
  tracks: [{ track_id: "TRK-1", study_id: "STU-JSON-1", seq_no: 1, name: "exploration", track_kind: "exploration" }],
  waves: [{ wave_id: "WAV-1", track_id: "TRK-1", wave_no: 1, name: "Wave 1" }],
  arms: [
    { arm_id: "ARM-A0", wave_id: "WAV-1", seq_no: 1, label: "A0", role: "control", status: "PENDING" },
    { arm_id: "ARM-B1", wave_id: "WAV-1", seq_no: 2, label: "B1", role: "challenger", status: "PENDING" },
    { arm_id: "ARM-B2", wave_id: "WAV-1", seq_no: 3, label: "B2", role: "challenger", status: "PENDING" },
    { arm_id: "ARM-B3", wave_id: "WAV-1", seq_no: 4, label: "B3", role: "challenger", status: "PENDING" },
  ],
  arm_runs: [], waivers: [],
});
const makeEl = (id) => ({
  id, innerHTML: "", textContent: "", hidden: false, value: "", checked: false, dataset: {}, style: {}, open: false,
  addEventListener() {}, setAttribute() {}, getAttribute() { return null; },
  querySelectorAll() { return []; }, querySelector() { return null; },
  showModal() {}, close() { this.open = false; }, classList: { toggle() {}, add() {}, remove() {} },
});
const context = {
  console, Promise, Date, Number, Math, String, Array, Object, Set, Map, JSON, RegExp,
  state: { currentUser: "admin" },
  isAdmin: () => true,
  fetchJson: async (url, opts) => {
    const method = (opts && opts.method) || "GET";
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    calls.push({ method, url, body, headers: (opts && opts.headers) || {} });
    if (method === "POST" && url === "/v1/studies") {
      check(body && body.tracks && body.tracks[0].waves[0].arms.length === 4, "JSON import was not parsed into tracks/waves/arms");
      return { study: { study_id: "STU-JSON-1", name: body.name, status: "DRAFT", owner_name: "admin", resource_version: 7 } };
    }
    if (method === "GET" && url === "/v1/studies") {
      return { studies: [{ study_id: "STU-JSON-1", name: "JSON 导入正交实验", status: "DRAFT", topology_mode: "ofat_orthogonal" }], count: 1 };
    }
    if (method === "GET" && url === "/v1/studies/STU-JSON-1") return detailBundle();
    if (method === "POST" && url.startsWith("/v1/studies/STU-JSON-1/arms/B1/preflight")) {
      preflightPosts.push({ url, body, headers: (opts && opts.headers) || {} });
      return { ok: true, arm: "B1" };
    }
    if (method === "GET" && url.endsWith("/scorecard")) return { study_id: "STU-JSON-1", rows: [] };
    throw new Error("unexpected fetch " + method + " " + url);
  },
  $: (id) => elements[id] || (elements[id] = makeEl(id)),
  document: { querySelectorAll: () => [], getElementById: () => null },
};
vm.createContext(context);
const sources = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
vm.runInContext(sources + "\n;globalThis.__study = { studyUi, submitCreateStudy, openStudyActionModal, studyRunAction, normalizeStudyBundle, studyCollectArms };", context);
(async () => {
  const api = context.__study;
  api.studyUi.createMode = "yaml";
  context.$("study-yaml").value = yamlSource;
  await api.submitCreateStudy();
  check(api.studyUi.current === "STU-JSON-1", "created study not selected");
  const study = api.studyUi.currentStudy;
  check(study && study.tracks.length === 1 && study.tracks[0].waves[0].arms.length === 4, "loadStudy dropped StudyBundle tracks/waves/arms");
  check(elements["study-kpis"].innerHTML.includes("1 轨 · 4 臂"), "KPI did not show imported tracks/arms");
  api.openStudyActionModal("preflight");
  const fields = elements["study-action-fields"].innerHTML;
  const selectMatch = fields.match(/<select name="arm">([\s\S]*?)<\/select>/);
  check(!!selectMatch, "preflight modal missing arm select");
  for (const label of ["A0", "B1", "B2", "B3"]) {
    check(selectMatch[1].includes('value="' + label + '"'), "preflight arm select missing " + label + ": " + selectMatch[1]);
  }
  check(selectMatch[1].includes("A0 (control)") && selectMatch[1].includes("B1 (challenger)"), "arm role labels missing");
  await api.studyRunAction("preflight", { arm: "B1", dry_run: true });
  check(preflightPosts.length === 1, "preflight POST was not sent");
  const post = preflightPosts[0];
  check(post.url === "/v1/studies/STU-JSON-1/arms/B1/preflight?dry_run=true", "unexpected preflight url: " + post.url);
  check(String(post.headers["If-Match"]) === "7", "If-Match version missing");
  check(Array.isArray(post.body.node_ids) && post.body.node_ids.length === 0, "preflight body node_ids missing");
  api.openStudyActionModal("preflight");
  const fieldsAfter = elements["study-action-fields"].innerHTML;
  for (const label of ["A0", "B1", "B2", "B3"]) check(fieldsAfter.includes('value="' + label + '"'), "post-action preflight select missing " + label);
  const flatOnly = api.normalizeStudyBundle({ study: { study_id: "STU-FLAT", status: "DRAFT" },
    waves: [{ wave_id: "WAV-F", track_id: "TRK-F", wave_no: 2 }],
    arms: [{ label: "C0", role: "control", wave_id: "WAV-F" }, { label: "C1", role: "challenger", wave_id: "WAV-F" }] });
  check(flatOnly.tracks.length === 0, "no synthetic track expected without tracks");
  const collected = api.studyCollectArms(flatOnly);
  check(collected.length === 2 && collected[0]._waveNo === 2 && collected[0]._track === "TRK-F", "flat arms fallback failed: " + JSON.stringify(collected));
  process.stdout.write("OK");
})().catch((err) => { console.error(err); process.exit(1); });
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
            _WEB_UI / "app-studies-wizard.js",
            _WEB_UI / "app-studies.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    def test_offline_container_reflow_and_overview_contrast_css_contracts(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        tokens = (_WEB_UI / "tokens.css").read_text(encoding="utf-8")

        # #181: offline subtabs and CTA bar wrap intrinsically without overflowing containers.
        subtabs_rule = re.search(r"\.offline-subtabs\s*\{([^}]+)\}", css)
        self.assertIsNotNone(subtabs_rule)
        assert subtabs_rule is not None
        self.assertIn("flex-wrap: wrap", subtabs_rule.group(1))
        self.assertIn("max-width: 100%", subtabs_rule.group(1))

        cta_rule = re.search(r"\.offline-cta-bar\s*\{([^}]+)\}", css)
        self.assertIsNotNone(cta_rule)
        assert cta_rule is not None
        self.assertIn("flex-wrap: wrap", cta_rule.group(1))
        self.assertIn("max-width: 100%", cta_rule.group(1))
        self.assertIn(".offline-cta-bar > .inline-feedback:empty { display: none; }", css)

        # #182: overview pipeline step numbers and cyan recipe meta meet WCAG AA >= 4.5:1.
        step_num_rule = re.search(r"\.pipeline-step-num\s*\{([^}]+)\}", css)
        self.assertIsNotNone(step_num_rule)
        assert step_num_rule is not None
        self.assertNotIn("opacity:", step_num_rule.group(1))
        self.assertIn("color: var(--ink-tertiary)", step_num_rule.group(1))

        self.assertRegex(
            css,
            r'\.quick-recipe-card\[data-recipe-tone="cyan"\]\s*\{[^}]*--recipe-text:\s*var\(--cyan-text\)',
        )
        self.assertRegex(
            css,
            r"\.quick-recipe-meta\s*>\s*span:last-child\s*\{[^}]*color:\s*var\(--recipe-text",
        )

        def _contrast(fg_hex: str, bg_hex: str) -> float:
            def _lum(hx: str) -> float:
                h = hx.lstrip("#")
                ch = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
                lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
                return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

            l1, l2 = _lum(fg_hex), _lum(bg_hex)
            hi, lo = max(l1, l2), min(l1, l2)
            return (hi + 0.05) / (lo + 0.05)

        def _resolve_var(block: str, name: str, root_block: str) -> str:
            m = re.search(rf"{re.escape(name)}:\s*([^;]+);", block)
            if not m:
                m = re.search(rf"{re.escape(name)}:\s*([^;]+);", root_block)
            self.assertIsNotNone(m, f"missing CSS token {name}")
            assert m is not None
            val = m.group(1).strip()
            if val.startswith("var("):
                inner = val[4 : val.index(")")].strip()
                return _resolve_var(block, inner, root_block)
            return val

        dark_split = tokens.split('html[data-theme="dark"]', 1)
        light_block, dark_block = dark_split[0], dark_split[1]
        self.assertGreaterEqual(
            _contrast(_resolve_var(light_block, "--ink-tertiary", light_block), _resolve_var(light_block, "--surface-card", light_block)),
            4.5,
        )
        self.assertGreaterEqual(
            _contrast(_resolve_var(dark_block, "--ink-tertiary", light_block), _resolve_var(dark_block, "--surface-card", light_block)),
            4.5,
        )
        self.assertGreaterEqual(
            _contrast(_resolve_var(light_block, "--cyan-text", light_block), _resolve_var(light_block, "--surface-subtle", light_block)),
            4.5,
        )
        self.assertGreaterEqual(
            _contrast(_resolve_var(dark_block, "--cyan-text", light_block), _resolve_var(dark_block, "--surface-subtle", light_block)),
            4.5,
        )

    def test_web_ui_aria_tablist_health_pill_and_offline_heading_semantics(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")

        # #183: Create Study dialog mode bar has valid tablist -> tab -> tabpanel ARIA semantics.
        for mode, active in (("visual", True), ("yaml", False)):
            tab_tag = re.search(rf'<button[^>]*id="study-create-tab-{mode}"[^>]*>', html)
            self.assertIsNotNone(tab_tag, f"missing create-study tab {mode}")
            assert tab_tag is not None
            tag_str = tab_tag.group(0)
            self.assertIn('role="tab"', tag_str)
            self.assertIn(f'aria-controls="study-create-{mode}"', tag_str)
            self.assertIn(f'aria-selected="{"true" if active else "false"}"', tag_str)
            self.assertIn(f'tabindex="{"0" if active else "-1"}"', tag_str)
            pane_tag = re.search(rf'<div[^>]*id="study-create-{mode}"[^>]*>', html)
            self.assertIsNotNone(pane_tag, f"missing create-study panel {mode}")
            assert pane_tag is not None
            self.assertIn('role="tabpanel"', pane_tag.group(0))
            self.assertIn(f'aria-labelledby="study-create-tab-{mode}"', pane_tag.group(0))

        # #184: Study detail tabs have complete tab/tabpanel ARIA linkage and roving tabindex.
        for tab_name, active in (("tracks", True), ("scorecard", False), ("events", False)):
            tab_tag = re.search(rf'<button[^>]*id="study-tab-{tab_name}"[^>]*>', html)
            self.assertIsNotNone(tab_tag, f"missing study detail tab {tab_name}")
            assert tab_tag is not None
            tag_str = tab_tag.group(0)
            self.assertIn('role="tab"', tag_str)
            self.assertIn(f'aria-controls="study-pane-{tab_name}"', tag_str)
            self.assertIn(f'tabindex="{"0" if active else "-1"}"', tag_str)
            pane_tag = re.search(rf'<div[^>]*id="study-pane-{tab_name}"[^>]*>', html)
            self.assertIsNotNone(pane_tag, f"missing study detail pane {tab_name}")
            assert pane_tag is not None
            self.assertIn('role="tabpanel"', pane_tag.group(0))
            self.assertIn(f'aria-labelledby="study-tab-{tab_name}"', pane_tag.group(0))

        # #186: health-pill keeps native button role; sibling live region carries role="status".
        pill_tag = re.search(r'<button[^>]*id="health-pill"[^>]*>', html)
        self.assertIsNotNone(pill_tag)
        assert pill_tag is not None
        self.assertNotIn('role="status"', pill_tag.group(0))
        self.assertNotIn("aria-live=", pill_tag.group(0))

        live_tag = re.search(r'<span[^>]*id="health-pill-live"[^>]*>', html)
        self.assertIsNotNone(live_tag)
        assert live_tag is not None
        self.assertIn('role="status"', live_tag.group(0))
        self.assertIn('aria-live="polite"', live_tag.group(0))
        self.assertIn("visually-hidden", live_tag.group(0))

        # #186: offline view does not jump directly from h1 to h3.
        offline_start = html.index('id="view-offline"')
        offline_end = html.index('</section>', offline_start)
        offline_html = html[offline_start:offline_end]
        self.assertIn("<h2>导出范围与默认约定</h2>", offline_html)
        self.assertNotIn("<h3>导出范围与默认约定</h3>", offline_html)
        history_start = offline_html.index('data-offline-pane="history"')
        history_html = offline_html[history_start:]
        first_h2 = history_html.find("<h2")
        first_h3 = history_html.find("<h3")
        self.assertGreaterEqual(first_h2, 0)
        self.assertLess(first_h2, first_h3)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_tablist_keyboard_dialog_focus_trap_and_health_live_sync(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const check = (cond, msg) => { if (!cond) throw new Error(msg); };

class FakeElement {
  constructor(tag, id, attrs) {
    this.nodeType = 1;
    this.tagName = String(tag || "DIV").toUpperCase();
    this.id = id || "";
    this.attrs = Object.assign({}, attrs || {});
    this.dataset = {};
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.value = "";
    this.textContent = "";
    this.innerHTML = "";
    this.children = [];
    this.parentElement = null;
    this.listeners = {};
    this.classes = new Set();
    this.classList = {
      toggle: (cls, on) => { const flag = on === undefined ? !this.classes.has(cls) : Boolean(on); if (flag) this.classes.add(cls); else this.classes.delete(cls); },
      add: (cls) => this.classes.add(cls),
      remove: (cls) => this.classes.delete(cls),
      contains: (cls) => this.classes.has(cls),
    };
  }
  get tabIndex() { return this.hasAttribute("tabindex") ? Number(this.getAttribute("tabindex")) : 0; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(child) { child.parentElement = this; this.children.push(child); return child; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatch(ev, payload) { (this.listeners[ev] || []).forEach((fn) => fn(payload)); }
  click() { this.dispatch("click", { target: this }); }
  focus() { doc.activeElement = this; }
  contains(node) {
    let cur = node;
    while (cur) { if (cur === this) return true; cur = cur.parentElement; }
    return false;
  }
  matches(sel) {
    if (sel === ":disabled") return this.disabled;
    if (sel === '[role="tab"]') return this.getAttribute("role") === "tab";
    if (sel === '[role="tablist"]') return this.getAttribute("role") === "tablist";
    if (sel === "[hidden], [inert]") return this.hidden || this.hasAttribute("inert");
    if (sel === "[hidden]") return this.hidden;
    if (sel === "[data-study-tab]") return Boolean(this.dataset.studyTab);
    if (sel === "details:not([open])") return this.tagName === "DETAILS" && !this.open;
    if (sel === "dialog[open]") return this.tagName === "DIALOG" && this.open;
    return false;
  }
  closest(sel) {
    let cur = this;
    while (cur) {
      if (sel.split(",").some((part) => cur.matches(part.trim()))) return cur;
      cur = cur.parentElement;
    }
    return null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (sel === '[role="tab"]' && ch.getAttribute("role") === "tab") out.push(ch);
        else if (sel === "[data-study-tab]" && ch.dataset.studyTab) out.push(ch);
        else if (sel === "[data-study-pane]" && ch.dataset.studyPane) out.push(ch);
        else if (sel.includes("button") && ["A", "BUTTON", "INPUT", "SELECT", "TEXTAREA", "SUMMARY"].includes(ch.tagName)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
  getBoundingClientRect() { return this.hidden ? { width: 0, height: 0 } : { width: 80, height: 32 }; }
  compareDocumentPosition(other) {
    const order = [];
    const walk = (n) => { order.push(n); n.children.forEach(walk); };
    walk(root);
    const a = order.indexOf(this), b = order.indexOf(other);
    return a < b ? 4 : (a > b ? 2 : 0);
  }
}

const root = new FakeElement("BODY", "body");
const docListeners = {};
const byId = {};
const reg = (el) => { if (el.id) byId[el.id] = el; return el; };

const viewStudies = reg(new FakeElement("SECTION", "view-studies"));
const tablist = reg(new FakeElement("DIV", "study-tabbar", { role: "tablist" }));
const tabTracks = reg(new FakeElement("BUTTON", "study-tab-tracks", { role: "tab", "aria-selected": "true", tabindex: "0" }));
const tabScore = reg(new FakeElement("BUTTON", "study-tab-scorecard", { role: "tab", "aria-selected": "false", tabindex: "-1" }));
const tabEvents = reg(new FakeElement("BUTTON", "study-tab-events", { role: "tab", "aria-selected": "false", tabindex: "-1" }));
tabTracks.dataset.studyTab = "tracks";
tabScore.dataset.studyTab = "scorecard";
tabEvents.dataset.studyTab = "events";
const paneTracks = reg(new FakeElement("DIV", "study-pane-tracks", { role: "tabpanel" }));
const paneScore = reg(new FakeElement("DIV", "study-pane-scorecard", { role: "tabpanel" })); paneScore.hidden = true;
const paneEvents = reg(new FakeElement("DIV", "study-pane-events", { role: "tabpanel" })); paneEvents.hidden = true;
paneTracks.dataset.studyPane = "tracks";
paneScore.dataset.studyPane = "scorecard";
paneEvents.dataset.studyPane = "events";
const clickedTabs = [];
[tabTracks, tabScore, tabEvents].forEach((t) => {
  tablist.appendChild(t);
  t.addEventListener("click", () => {
    clickedTabs.push(t.dataset.studyTab);
    viewStudies.dispatch("click", { target: t });
  });
});
viewStudies.appendChild(tablist);
[paneTracks, paneScore, paneEvents].forEach((p) => viewStudies.appendChild(p));
root.appendChild(viewStudies);

const dlg = reg(new FakeElement("DIALOG", "create-study-dialog"));
dlg.open = true;
const bFirst = reg(new FakeElement("BUTTON", "dlg-close"));
const bHidden = reg(new FakeElement("BUTTON", "dlg-hidden")); bHidden.hidden = true;
const bDisabled = reg(new FakeElement("BUTTON", "dlg-disabled")); bDisabled.disabled = true;
const closedDetails = reg(new FakeElement("DETAILS", "dlg-details")); closedDetails.open = false;
const bInsideClosed = reg(new FakeElement("BUTTON", "dlg-inside-closed"));
closedDetails.appendChild(bInsideClosed);
const bLast = reg(new FakeElement("BUTTON", "dlg-submit"));
[bFirst, bHidden, bDisabled, closedDetails, bLast].forEach((el) => dlg.appendChild(el));
root.appendChild(dlg);

const modeVisual = reg(new FakeElement("BUTTON", "study-create-tab-visual", { role: "tab", "aria-selected": "true", tabindex: "0" }));
modeVisual.dataset.createMode = "visual";
const modeYaml = reg(new FakeElement("BUTTON", "study-create-tab-yaml", { role: "tab", "aria-selected": "false", tabindex: "-1" }));
modeYaml.dataset.createMode = "yaml";
const panelVisual = reg(new FakeElement("DIV", "study-create-visual"));
const panelYaml = reg(new FakeElement("DIV", "study-create-yaml")); panelYaml.hidden = true;
const yamlEditor = reg(new FakeElement("TEXTAREA", "study-yaml"));

const healthPill = reg(new FakeElement("BUTTON", "health-pill"));
const healthText = reg(new FakeElement("SPAN", "health-pill-text"));
const healthLive = reg(new FakeElement("SPAN", "health-pill-live", { role: "status", "aria-live": "polite" }));
const diagStatus = reg(new FakeElement("DD", "diagnostics-status"));
const diagVer = reg(new FakeElement("DD", "diagnostics-version"));
const diagProto = reg(new FakeElement("DD", "diagnostics-protocol"));
const diagCounts = reg(new FakeElement("DD", "diagnostics-counts"));

let extraOpenDialogs = [];
const doc = {
  body: root,
  documentElement: { dataset: {} },
  activeElement: root,
  getElementById: (id) => byId[id] || null,
  querySelector: (sel) => (sel === "dialog[open]" && dlg.open ? dlg : null),
  querySelectorAll: (sel) => {
    if (sel === "dialog[open]") return (dlg.open ? [dlg] : []).concat(extraOpenDialogs.filter((d) => d.open));
    if (sel === "[data-create-mode]") return [modeVisual, modeYaml];
    return [];
  },
  addEventListener: (ev, fn) => { (docListeners[ev] = docListeners[ev] || []).push(fn); },
};
const fireKey = (target, key, extra) => {
  let prevented = false;
  const ev = Object.assign({ target, key, shiftKey: false, altKey: false, ctrlKey: false, metaKey: false, preventDefault() { prevented = true; } }, extra || {});
  (docListeners.keydown || []).forEach((fn) => fn(ev));
  return prevented;
};

const context = {
  console, Promise, Date, Math, JSON, Number, String, Array, Object, Set, Map, RegExp, Error,
  Element: FakeElement,
  document: doc,
  state: { connected: true, health: { status: "ok", version: "2.1.0", protocol_version: "1.0", node_count: 2 }, nodes: [], experiments: [] },
  ui: { healthPill, healthPillText: healthText, healthPillLive: healthLive, diagnosticsStatus: diagStatus, diagnosticsVersion: diagVer, diagnosticsProtocol: diagProto, diagnosticsCounts: diagCounts },
  $: (id) => byId[id] || null,
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  getComputedStyle: () => ({ display: "block", visibility: "visible" }),
  setTimeout, clearTimeout,
};
context.window = context;
vm.createContext(context);
for (const p of process.argv.slice(2)) {
  const src = fs.readFileSync(p, "utf8");
  const patched = p.endsWith("app.js") ? src.replace('if (typeof document !== "undefined" && typeof ui !== "undefined") init();', "") : src;
  vm.runInContext(patched, context, { filename: p });
}

// 1. Test wireStudiesEvents + wireTablistKeyboard (ArrowRight, ArrowLeft, Home, End wrap & roving tabindex)
vm.runInContext("wireStudiesEvents();", context);
context.__appA11yTest.wireTablistKeyboard();
tabTracks.focus();
check(fireKey(tabTracks, "ArrowRight") === true, "ArrowRight did not preventDefault");
check(doc.activeElement === tabScore && tabScore.getAttribute("aria-selected") === "true" && tabScore.getAttribute("tabindex") === "0" && tabTracks.getAttribute("tabindex") === "-1" && paneScore.hidden === false && paneTracks.hidden === true, "ArrowRight did not move to scorecard");
check(fireKey(tabScore, "End") === true && doc.activeElement === tabEvents && paneEvents.hidden === false, "End did not move to last tab");
check(fireKey(tabEvents, "ArrowRight") === true && doc.activeElement === tabTracks && paneTracks.hidden === false, "ArrowRight did not wrap to first tab");
check(fireKey(tabTracks, "ArrowLeft") === true && doc.activeElement === tabEvents && paneEvents.hidden === false, "ArrowLeft did not wrap to last tab");
check(fireKey(tabEvents, "Home") === true && doc.activeElement === tabTracks && paneTracks.hidden === false, "Home did not move to first tab");
check(clickedTabs.join(",") === "scorecard,events,tracks,events,tracks", "unexpected click sequence: " + clickedTabs.join(","));

// 2. Test setCreateMode roving tabindex + panel toggle
vm.runInContext('setCreateMode("yaml");', context);
check(modeYaml.getAttribute("aria-selected") === "true" && modeYaml.getAttribute("tabindex") === "0", "yaml tab not activated");
check(modeVisual.getAttribute("aria-selected") === "false" && modeVisual.getAttribute("tabindex") === "-1", "visual tab tabindex not -1");
check(panelYaml.hidden === false && panelVisual.hidden === true && yamlEditor.value.length > 20, "yaml panel or content not synced");

// 3. Test wireDialogFocusTrap (forward wrap, reverse wrap, escaped focus recovery, skip hidden/disabled/closed-details)
context.__appA11yTest.wireDialogFocusTrap();
const tabbables = context.__appA11yTest.getDialogTabbables(dlg);
check(tabbables.length === 2 && tabbables[0] === bFirst && tabbables[1] === bLast, "unexpected tabbables: " + tabbables.map((x) => x.id));
bLast.focus();
check(fireKey(bLast, "Tab") === true && doc.activeElement === bFirst, "Tab at last element did not wrap to first");
bFirst.focus();
check(fireKey(bFirst, "Tab", { shiftKey: true }) === true && doc.activeElement === bLast, "Shift+Tab at first element did not wrap to last");
doc.activeElement = root;
check(fireKey(root, "Tab") === true && doc.activeElement === bFirst, "Tab from outside dialog did not recover to first");
doc.activeElement = root;
check(fireKey(root, "Tab", { shiftKey: true }) === true && doc.activeElement === bLast, "Shift+Tab from outside dialog did not recover to last");

// 4. Test health-pill live region sync across ok / idle / failure states
vm.runInContext('renderHealthFromState();', context);
check(healthText.textContent === "在线 · 2 节点" && healthLive.textContent === "在线 · 2 节点", "health live region not synced on ok: " + healthLive.textContent);
vm.runInContext('setHealthIdle("未连接");', context);
check(healthLive.textContent === "未连接", "health live region not synced on idle");
vm.runInContext('setHealthFailure("timeout");', context);
check(healthLive.textContent === "连接异常", "health live region not synced on failure");

// 5. Test wireTablistKeyboard preserves focus when click() re-renders tablist (detaches clicked tab)
const rerenderList = reg(new FakeElement("DIV", "rerender-tabs", { role: "tablist" }));
let rerenderGen = 0;
let rerenderSelected = "all";
const mountRerenderTabs = () => {
  rerenderGen += 1;
  rerenderList.children.forEach((old) => { old.parentElement = null; });
  rerenderList.children = [];
  ["all", "throughput"].forEach((key) => {
    const active = key === rerenderSelected;
    const btn = new FakeElement("BUTTON", `rr-${rerenderGen}-${key}`, {
      role: "tab",
      "aria-selected": active ? "true" : "false",
      tabindex: active ? "0" : "-1",
    });
    btn.addEventListener("click", () => {
      rerenderSelected = key;
      mountRerenderTabs();
    });
    rerenderList.appendChild(btn);
  });
};
root.appendChild(rerenderList);
mountRerenderTabs();
const oldFirst = rerenderList.children[0];
const oldSecond = rerenderList.children[1];
oldFirst.focus();
check(fireKey(oldFirst, "ArrowRight") === true, "rerender tablist ArrowRight did not preventDefault");
const freshSecond = rerenderList.children[1];
check(freshSecond !== oldSecond && rerenderList.contains(freshSecond), "rerender tablist did not replace tab nodes");
check(doc.activeElement === freshSecond, "rerender tablist lost focus to " + (doc.activeElement && doc.activeElement.id));
check(freshSecond.getAttribute("tabindex") === "0" && rerenderList.children[0].getAttribute("tabindex") === "-1", "rerender tablist roving tabindex not synced");

// 6. Test wireDialogFocusTrap prefers the open dialog containing activeElement over DOM-last dialog
const dlgLater = reg(new FakeElement("DIALOG", "later-open-dialog"));
dlgLater.open = true;
const laterBtn = reg(new FakeElement("BUTTON", "later-btn"));
dlgLater.appendChild(laterBtn);
root.appendChild(dlgLater);
extraOpenDialogs = [dlgLater];
bLast.focus();
check(fireKey(bLast, "Tab") === true && doc.activeElement === bFirst, "stacked dialogs Tab did not stay in focused earlier dialog");
bFirst.focus();
check(fireKey(bFirst, "Tab", { shiftKey: true }) === true && doc.activeElement === bLast, "stacked dialogs Shift+Tab did not stay in focused earlier dialog");
extraOpenDialogs = [];
dlgLater.open = false;

process.stdout.write("OK");
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-workspace.js",
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
            _WEB_UI / "app-studies-wizard.js",
            _WEB_UI / "app-studies.js",
            _WEB_UI / "app.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_cache_cleanup_policy_blueprint_runs_and_services_button(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const check = (cond, msg) => { if (!cond) throw new Error(msg); };
const files = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console, Number, Math, String, Array, Object, Set, Map, JSON, RegExp, Date, encodeURIComponent,
  esc: (v) => String(v === null || v === undefined ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  iconSvg: () => "",
  formatDuration: (s) => (s || 0) + "s",
  formatNumber: (v) => String(v),
  pad2: (n) => String(n).padStart(2, "0"),
  parseBoundedInt: (el, d, min, max) => {
    const n = el && el.value !== "" ? parseInt(el.value, 10) : d;
    return Number.isFinite(n) ? Math.max(min, Math.min(max, n)) : d;
  },
  parseOptionalBoundedNumber: () => null,
  DEFAULT_EXECUTION_POLICY: { failure_policy: "fail_fast", max_stage_retries: 1, transient_retry_max: 2, circuit_breaker_threshold: 10, warmup_requests: 0, worker_processes: 1 },
  INTENSITY_SCALES: { balanced: 1.0 },
  SOAK_DUR_LABELS: {},
  STAGE_METRICS: [],
  catalogCache: { atoms: [], recipes: [] },
  state: { nodes: [], atomOverrides: {}, selectedNode: "", loadMode: "remote" },
  SVC_STATE: { items: [{ service_id: "svc-1", display_name: "Svc 1", source: "composite", target_kind: "direct", entry_urls: ["http://203.0.113.10:8000"], models: ["m1"], members: [], status: "online" }], filter: "all", loaded: true },
  ui: {
    polCacheCleanupMode: { value: "off" },
    polCacheCleanupFailure: { value: "fail_fast" },
    polCacheCleanupVerify: { checked: false },
    polCacheCleanupCooldown: { value: "0" },
  },
  isAdmin: () => false,
  formatBoundedList: (arr) => ({ text: arr.join(", "), fullText: arr.join(", ") }),
  cleanCatalogTitle: (t) => String(t || ""),
  renderErrorCallout: () => "",
  parseErrorEnvelope: () => null,
  renderStageGateChecks: () => "",
  runStageDisplayForCard: (s) => ({ title: s.stage_name, rawName: s.stage_name, renamed: false, tooltip: "" }),
  runStageTitleHtml: (d) => d.title,
  detailStageKey: (s, i) => "st:" + (s.stage_name || i),
  expBadge: (s) => "<span>" + s + "</span>",
  formatStageMetric: (k, v) => String(v),
  findPlanStage: () => null,
  gateTone: () => "completed",
  document: { getElementById: () => null, querySelectorAll: () => [] },
};
vm.createContext(context);
vm.runInContext(
  files + "\n;globalThis.__cc = { readExecutionPolicy, groupBlueprintStages, renderBlueprintGroupItems, shouldShowBlueprintCleanup, buildRunDetailStageCards, renderCacheCleanupBar };",
  context,
);
const cc = context.__cc;

// 1) readExecutionPolicy keeps fail_fast & verify_metrics=false even when mode=off and cooldown=0.
const pol = cc.readExecutionPolicy();
check(pol.cache_cleanup_mode === "off", "expected mode=off");
check(pol.cache_cleanup_on_failure === "fail_fast", "fail_fast dropped when mode=off");
check(pol.cache_cleanup_verify_metrics === false, "verify_metrics=false dropped when mode=off");

// 2) Blueprint dividers for between_atoms / between_stages / before_cold_stage, and dedup after explicit cache_cleanup.
const s1 = { seq_no: 1, stage_name: "01_smoke", atom_id: "baseline_smoke", atom_title: "Smoke", profile: "smoke", engine: "httpx" };
const s2 = { seq_no: 2, stage_name: "02_cold", atom_id: "prefix_cold_warm_pair", atom_title: "ColdWarm", profile: "prefix_cold", engine: "httpx", extra_params: { phase: "cold" } };
const s3 = { seq_no: 3, stage_name: "03_warm", atom_id: "prefix_cold_warm_pair", atom_title: "ColdWarm", profile: "prefix_warm", engine: "httpx", extra_params: { phase: "warm" } };
const sClean = { seq_no: 2, stage_name: "02_cache_cleanup", atom_id: "cache_cleanup", atom_title: "Cleanup", profile: "cache_cleanup", engine: "httpx" };

const gAtoms = cc.groupBlueprintStages([s1, s2, s3], new Map());
const htmlAtoms = cc.renderBlueprintGroupItems(gAtoms, { cleanupPolicy: { cache_cleanup_mode: "between_atoms", cache_cleanup_cooldown_sec: 5 }, prevStageRef: { stage: null } });
check((htmlAtoms.match(/bp-cleanup-divider/g) || []).length === 1, "between_atoms should emit 1 divider: " + htmlAtoms);

const htmlStages = cc.renderBlueprintGroupItems(gAtoms, { cleanupPolicy: { cache_cleanup_mode: "between_stages" }, prevStageRef: { stage: null } });
check((htmlStages.match(/bp-cleanup-divider/g) || []).length === 2, "between_stages should emit 2 dividers: " + htmlStages);

const htmlCold = cc.renderBlueprintGroupItems(gAtoms, { cleanupPolicy: { cache_cleanup_mode: "before_cold_stage" }, prevStageRef: { stage: null } });
check((htmlCold.match(/bp-cleanup-divider/g) || []).length === 1, "before_cold_stage should emit 1 divider: " + htmlCold);

check(!cc.shouldShowBlueprintCleanup({ cache_cleanup_mode: "between_atoms" }, sClean, s2), "must skip auto-cleanup right after explicit cache_cleanup atom");

// 3) buildRunDetailStageCards yields separate single-root data-stage-key cards and trailing failed cleanup bars.
const cards = cc.buildRunDetailStageCards(
  [{ stage_name: "01_smoke", status: "COMPLETED", seq_no: 1 }],
  [],
  { ttft: 0, tps: 0 },
  { cache_cleanups: [{ trigger: "between_atoms", status: "failed", before_stage: "02_cold", total_duration_sec: 0.5, results: [] }] },
  false,
);
check(cards.length === 2, "expected stage card + trailing cleanup card, got " + cards.length);
check(cards[0].key === "1|01_smoke", "first card should be stage 01_smoke, got " + cards[0].key);
check(cards[1].key === "cleanup:0" && cards[1].html.includes('data-stage-key="cleanup:0"'), "second card should be standalone cleanup bar with data-stage-key");

const emptyStageCards = cc.buildRunDetailStageCards(
  [],
  [],
  { ttft: 0, tps: 0 },
  { cache_cleanups: [{ trigger: "before_cold_stage", status: "failed", before_stage: "01_cold", total_duration_sec: 0.2, results: [] }] },
  false,
);
check(emptyStageCards.length === 1 && emptyStageCards[0].html.includes("01_cold"), "failed cleanup before stage 0 should still render");

// 4) app-services.js includes flush-cache action button.
const svcSrc = fs.readFileSync(process.argv[process.argv.length - 1], "utf8");
check(svcSrc.includes("data-svc-flush-cache="), "app-services.js missing data-svc-flush-cache button");
process.stdout.write("OK");
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-blueprint.js",
            _WEB_UI / "app-compose-helpers.js",
            _WEB_UI / "app-runs-helpers.js",
            _WEB_UI / "app-services.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    def test_study_status_pill_flex_shrink_centering_and_truncation_css_contracts(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")

        def _rule_body(selector_pattern: str) -> str:
            m = re.search(rf"^{selector_pattern}\s*\{{([^}}]+)\}}", css, re.MULTILINE)
            self.assertIsNotNone(m, f"missing CSS rule for {selector_pattern}")
            assert m is not None
            return m.group(1)

        pill = _rule_body(r"\.status-pill")
        self.assertIn("flex-shrink: 0", pill)
        self.assertIn("justify-content: center", pill)
        self.assertIn("align-items: center", pill)

        pill_text = _rule_body(r"\.status-pill \.status-text")
        for decl in ("min-width: 0", "overflow: hidden", "text-overflow: ellipsis", "white-space: nowrap"):
            self.assertIn(decl, pill_text)

        item = _rule_body(r"\.study-list-item")
        self.assertIn("min-width: 0", item)

        item_top = _rule_body(r"\.study-list-item-top")
        self.assertIn("width: 100%", item_top)
        self.assertIn("min-width: 0", item_top)

        item_name = _rule_body(r"\.study-list-item-name")
        for decl in ("flex: 1 1 auto", "min-width: 0", "overflow: hidden", "text-overflow: ellipsis", "white-space: nowrap"):
            self.assertIn(decl, item_name)

        compact_pill = _rule_body(r"\.study-list-item-top \.status-pill")
        self.assertIn("min-height: 24px", compact_pill)
        self.assertIn("padding: 0 var(--space-2)", compact_pill)

        arm_top = _rule_body(r"\.study-arm-top")
        self.assertIn("width: 100%", arm_top)
        self.assertIn("min-width: 0", arm_top)

        arm_label = _rule_body(r"\.study-arm-label")
        self.assertIn("min-width: 0", arm_label)
        self.assertIn("flex: 1 1 auto", arm_label)
        self.assertIn("flex-wrap: wrap", arm_label)

        arm_name = _rule_body(r"\.study-arm-label > span:first-child")
        for decl in ("min-width: 0", "overflow: hidden", "text-overflow: ellipsis", "white-space: nowrap"):
            self.assertIn(decl, arm_name)

        gate_head = _rule_body(r"\.study-gate-head")
        self.assertIn("min-width: 0", gate_head)

        gate_copy = _rule_body(r"\.study-gate-head > div")
        self.assertIn("min-width: 0", gate_copy)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_create_study_wizard_ux_v2_contracts(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        # Pinned error banner must sit outside scrollable .study-create-body directly above modal-footer.
        body_match = re.search(
            r'<div class="modal-body modal-body--canvas study-create-body">(.*)</div>\s*<div id="study-create-error"',
            html,
            re.S,
        )
        self.assertIsNotNone(body_match, "study-create-error must be pinned outside .study-create-body")
        self.assertNotIn('id="study-create-error"', body_match.group(1))
        # Ensure arms section (2) appears before workload section (3) so Arms Builder is above the fold.
        self.assertLess(html.index('id="sc-arms-list"'), html.index('id="sc-atoms-drawer"'))
        # Native InferBench modal primitives & 3-tier token fidelity inside #create-study-dialog.
        dlg_match = re.search(r'<dialog id="create-study-dialog".*?</dialog>', html, re.S)
        self.assertIsNotNone(dlg_match)
        dlg_html = dlg_match.group(0)
        for token_cls in (
            "modal-emblem",
            "dialog-close-btn",
            "modal-tabs-bar",
            "dialog-tabs",
            "modal-body--canvas",
            "modal-footer-meta",
            "modal-footer-actions",
            "sr-sync",
        ):
            self.assertIn(token_cls, dlg_html, f"#create-study-dialog missing native primitive: {token_cls}")
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        wiz_css = css[css.index(".study-create-dialog {"):css.index(".study-trace-grid {")]
        for banned in ("font-size: 11px", "font-size: 10.5px", "font-weight: 400"):
            self.assertNotIn(banned, wiz_css, f"study wizard CSS must use design tokens instead of {banned}")

        harness = r"""
const fs = require("fs");
const vm = require("vm");
const makeEl = (id, val = "") => ({
  id, value: val, hidden: false, open: false, innerHTML: "", textContent: "", dataset: {},
  classList: {
    _s: new Set(),
    add(...c) { c.forEach((x) => this._s.add(x)); },
    remove(...c) { c.forEach((x) => this._s.delete(x)); },
    toggle(c, f) { if (f === undefined) { if (this._s.has(c)) this._s.delete(c); else this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); },
    contains(c) { return this._s.has(c); },
  },
  setAttribute(k, v) { this[k] = v; },
  addEventListener() {},
  focus() {},
  scrollIntoView() {},
});
const els = {
  "sc-mode": makeEl("sc-mode", "two_arm_ab"),
  "sc-name": makeEl("sc-name", "ux-v2-test"),
  "sc-service": makeEl("sc-service", "svc_1"),
  "sc-service-hint": makeEl("sc-service-hint"),
  "sc-replicates": makeEl("sc-replicates", "3"),
  "sc-track": makeEl("sc-track", "exploration"),
  "sc-alignment": makeEl("sc-alignment", "same_host_serial"),
  "sc-switch-mode": makeEl("sc-switch-mode", "manual_gate"),
  "sc-cache-cleanup": Object.assign(makeEl("sc-cache-cleanup"), { checked: true }),
  "sc-arms-mode-hint": makeEl("sc-arms-mode-hint"),
  "sc-same-svc-banner": makeEl("sc-same-svc-banner"),
  "sc-selected-atoms": makeEl("sc-selected-atoms"),
  "sc-atoms-count": makeEl("sc-atoms-count"),
  "sc-adv-summary": makeEl("sc-adv-summary"),
  "sc-plan-summary": makeEl("sc-plan-summary"),
  "study-create-error": makeEl("study-create-error"),
  "study-create-visual": makeEl("study-create-visual"),
  "study-create-aggregate": makeEl("study-create-aggregate"),
  "study-create-yaml": makeEl("study-create-yaml"),
  "study-yaml": makeEl("study-yaml"),
};
const selectedAtomChip = { dataset: { atom: "baseline_smoke" }, textContent: "基准冒烟测试" };
const context = {
  console, Promise, Date, Math, JSON, Number, String, Array, Object, Boolean, RegExp, Error, Set, Map,
  $: (id) => els[id] || null,
  document: {
    getElementById: (id) => els[id] || null,
    querySelector: () => null,
    querySelectorAll: (sel) => (sel === "#sc-atoms .study-chip.is-selected" ? [selectedAtomChip] : []),
  },
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context, { filename: process.argv[2] });
const W = context.InferBenchStudyWizard;
const ui = { createMode: "visual", wizardDirtySource: "form", advTouched: false, aggSelected: {}, services: [{ service_id: "svc_1", display_name: "mock-llm" }], wizardArms: [
  { label: "A0", role: "control", service_id: "", cli_params_text: "", notes: "", parent_label: "", track_group: "1" },
  { label: "B0", role: "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "", track_group: "2" },
]};

// 1. Mode switch symmetry: two_arm_ab -> multi_arm_matrix (adds B1) -> two_arm_ab (trims unused B1)
W.syncModeUi("multi_arm_matrix", ui);
if (ui.wizardArms.length !== 3) throw new Error("matrix should ensure 3 arms");
W.syncModeUi("two_arm_ab", ui);
if (ui.wizardArms.length !== 2) throw new Error("switching back to two_arm_ab should trim unused 3rd arm");

// 2. Same-service identical-params pre-submit validation & quick-fill helper
const badChk = W.validateWizardBeforeSubmit(ui);
if (badChk.ok || !badChk.message.includes("一键填充")) throw new Error("expected duplicate param rejection");
W.quickFillSameServiceParams(ui);
const okChk = W.validateWizardBeforeSubmit(ui);
if (!okChk.ok) throw new Error("quick-fill should resolve conflict: " + okChk.message);

// 3. OFAT diff badge & multi-track track_group spec generation
W.syncModeUi("ofat_orthogonal", ui);
ui.wizardArms[0].cli_params_text = "mode=base, bs=1";
ui.wizardArms[1].cli_params_text = "mode=opt, bs=1";
ui.wizardArms[2].cli_params_text = "mode=opt2, bs=2";
const ofatHtml = W.renderWizardArmsHtml(ui.wizardArms, ui.services, "ofat_orthogonal", "svc_1");
if (!ofatHtml.includes("单变量 ✓") || !ofatHtml.includes("混杂")) throw new Error("missing OFAT diff badges: " + ofatHtml);

W.syncModeUi("multi_track_tournament", ui);
ui.wizardArms[0].track_group = "1"; ui.wizardArms[1].track_group = "2"; ui.wizardArms[2].track_group = "2";
const mtSpec = W.buildSpecFromWizard(ui);
if (mtSpec.tracks.length !== 3 || mtSpec.tracks[0].waves[0].arms.length !== 1 || mtSpec.tracks[1].waves[0].arms.length !== 2) {
  throw new Error("multi-track grouping broken: " + JSON.stringify(mtSpec.tracks));
}

// 4. Tab 2 smart auto-role (A0 control -> B0 challenger) & rich metadata rendering
W.toggleAggregateRun(ui, "run_1", true, "", "");
W.toggleAggregateRun(ui, "run_2", true, "", "");
if (ui.aggSelected.run_1.role !== "control" || ui.aggSelected.run_1.label !== "A0") throw new Error("1st run should auto-assign A0 control");
if (ui.aggSelected.run_2.role !== "challenger" || ui.aggSelected.run_2.label !== "B0") throw new Error("2nd run should auto-assign B0 challenger");
const aggHtml = W.renderAggregateRunsHtml([{
  run_id: "run_1", experiment_name: "exp-1", model: "MockModel", overall_verdict: "PASS",
  finished_at: "2026-12-28T16:30:00Z", stage_names: ["01_baseline_smoke"],
  metrics_preview: { agg_output_tps: 23.3, ttft_p95_ms: 2.4, tpot_p95_ms: 10.8 },
}], ui.aggSelected, "");
["23.3 tok/s", "TTFT 2.4ms", "TPOT 10.8ms", "12-28 16:30", "通过", "is-picked"].forEach((s) => {
  if (!aggHtml.includes(s)) throw new Error("agg row missing: " + s);
});

// 5. Tab 3 YAML template generation, syntax validation & error clear on tab switch
const tpl = W.buildYamlTemplate("two_arm_ab");
const yRes = W.validateYamlEditorText(tpl);
if (!yRes.ok || !yRes.message.includes("2 臂")) throw new Error("YAML template failed validation: " + JSON.stringify(yRes));
els["study-create-error"].hidden = false;
els["study-create-error"].textContent = "stale error";
W.setCreateMode("aggregate", ui);
if (!els["study-create-error"].hidden || els["study-create-error"].textContent !== "") {
  throw new Error("tab switch must clear stale error banner");
}
process.stdout.write("OK");
"""
        result = _run_node_harness(harness, _WEB_UI / "app-studies-wizard.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_container_overflow_guards_and_dynamic_chart_padding(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?m)^\.service-card\s*\{", css)), 1, "duplicate .service-card override must be removed")
        svc_card_rule = re.search(r"\.service-card\s*\{([^}]*)\}", css)
        self.assertIsNotNone(svc_card_rule)
        self.assertIn("container: service-card / inline-size;", svc_card_rule.group(1))
        self.assertIn("@container service-card (inline-size < 480px)", css)
        self.assertIn("@container node-card (inline-size < 340px)", css)
        svc_actions_rule = re.search(r"\.service-card-actions\s*\{([^}]*)\}", css)
        self.assertIsNotNone(svc_actions_rule)
        self.assertIn("flex-wrap: wrap;", svc_actions_rule.group(1))
        svc_sub_rule = re.search(r"\.service-card-sub-actions\s*\{([^}]*)\}", css)
        self.assertIsNotNone(svc_sub_rule)
        self.assertIn("flex-wrap: wrap;", svc_sub_rule.group(1))
        self.assertNotIn("flex-shrink: 0;", svc_sub_rule.group(1))
        self.assertIn(".topo-ep-btns--pair:has(> :nth-child(3)) > :first-child { grid-column: 1 / -1; }", css)
        self.assertIn(".node-actions:has(> :nth-child(3)) > :first-child { grid-column: 1 / -1; }", css)
        self.assertIn(".study-list-item-meta > span:first-child", css)
        self.assertRegex(css, r"\.mirror-context-banner\s*\{[^}]*flex-wrap:\s*wrap")

        chart_harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const context = { console, Math, Number, String, Array, Object, esc: (v) => String(v == null ? "" : v) };
vm.createContext(context);
vm.runInContext(js, context);
const html = context.InferBenchStudyCharts.renderStudyCiDivergingSvgHtml({
  baseline_arm_id: "a0",
  verdict_detail: { noise_floor_pct: 3 },
  rows: [
    { arm_id: "a0", label: "T1-A0", metrics: { goodput_tok_s_per_gpu: 10, ttft_p95_ms: 50, tpot_p95_ms: 12 } },
    { arm_id: "b0", label: "T2-A0", metrics: { goodput_tok_s_per_gpu: 11, ttft_p95_ms: 48, tpot_p95_ms: 11 } },
  ],
});
const vbMatch = html.match(/viewBox="0 0 (\d+) \d+"/);
const xMatch = html.match(/<text x="(\d+)"[^>]*text-anchor="end"[^>]*>T2-A0 · 吞吐 ↑<\/text>/);
if (!vbMatch || !xMatch) throw new Error("missing chart viewBox or T2-A0 label: " + html);
const W = Number(vbMatch[1]), labelRight = Number(xMatch[1]);
const padL = labelRight + 7;
if (padL < 100 || W < padL + 258) throw new Error("chart padding too narrow for multi-track label: " + JSON.stringify({ padL, W }));
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "chart_pad_harness.js"
            script.write_text(chart_harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-studies-charts.js")],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_threshold_color_semantics_across_nodes_services_and_topology(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON,
  state: { connected: true, nodes: [], selectedNode: "", view: "nodes" },
  ui: {},
  esc: (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  iconSvg: (id) => "<svg>" + id + "</svg>",
  vendorLabel: (v) => String(v || ""),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  formatSkew: (v) => String(v || 0) + "ms",
  formatFullTime: () => "2026-12-29 01:00:00",
  formatRelative: () => "5 秒前",
  formatDateTime: (v) => String(v || ""),
  formatClock: () => "01:00:00",
  nodeBadge: (s) => '<span class="badge">' + s + '</span>',
  setBtnLabel: () => {},
  $: () => null,
};
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__sem = { ibMetricTone, ibEvaluateNodeHealth, ibEvaluateServiceHealth, ibEvaluateTopoInstanceHealth, renderCardHardwareMatrix, renderNodeObserveCharts, renderNodeObserveDrawer, renderNodeCard, buildServiceHealthView };",
  context,
);
const S = context.__sem;
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };

// 1. Raw HBM fallback without static reservation context preserves warn/danger colors
assert(S.ibMetricTone("hbm", 13) === "ok", "raw HBM 13% should be ok");
assert(S.ibMetricTone("hbm", 86) === "warn", "raw HBM 86% should be warn");
assert(S.ibMetricTone("hbm", 94) === "danger", "raw HBM 94% should be danger");
// Static-reserved HBM (#95) must NOT false-alarm on static pre-reservation
assert(S.ibMetricTone("hbm", 95, { staticReservedPct: 95, livePct: 0 }) === "ok", "static-reserved HBM 95/0% live should be ok");
assert(S.ibMetricTone("hbm", 97, { baselinePct: 80, livePct: 85 }) === "warn", "live HBM 85% should be warn");

// 2. Temperature & KV thresholds
assert(S.ibMetricTone("temp", 43) === "ok", "43C must be ok");
assert(S.ibMetricTone("temp", 82) === "warn", "82C must be warn");
assert(S.ibMetricTone("temp", 90) === "danger", "90C must be danger");
assert(S.ibMetricTone("kv", 50) === "ok", "KV 50% must be ok");
assert(S.ibMetricTone("kv", 82) === "warn", "KV 82% must be warn");
assert(S.ibMetricTone("kv", 93, { queueDepth: 2 }) === "danger", "KV 93% + queue must be danger");
assert(S.ibMetricTone("kv", 96, { queueDepth: 0 }) === "danger", "KV 96% raw must be danger");

// 3. Per-card hardware matrix falls back to raw hbm_pct & colors temp
const matrixHtml = S.renderCardHardwareMatrix([
  { card_index: 0, hbm_pct: 94, util_pct: 80, temp_c: 89, power_w: 300, health_ok: true },
  { card_index: 1, hbm_pct: 86, util_pct: 50, temp_c: 82, power_w: 240, health_ok: true },
  { card_index: 2, hbm_pct: 20, util_pct: 10, temp_c: 43, power_w: 110, health_ok: true },
]);
assert(matrixHtml.includes('hw-card-tile is-fault'), "card 0 (94%/89C) must be is-fault");
assert(matrixHtml.includes('hw-meter is-danger'), "card 0 HBM bar must be is-danger");
assert(matrixHtml.includes('hw-temp is-danger'), "card 0 temp must be is-danger");
assert(matrixHtml.includes('hw-card-tile is-warn'), "card 1 (86%/82C) must be is-warn");
assert(matrixHtml.includes('hw-meter is-warn'), "card 1 HBM bar must be is-warn");
assert(matrixHtml.includes('hw-temp is-warn'), "card 1 temp must be is-warn");

// 4. Sparkline peak temperature at 43C uses success (NOT warn)
const chartHtml = S.renderNodeObserveCharts([
  { hbm_peak_pct: 13, card_util_avg_pct: 0, card_temp_max_c: 43, host_ram_pct: 9, cpu_util_pct: 4, engine_queue_depth: 0 },
  { hbm_peak_pct: 13, card_util_avg_pct: 0, card_temp_max_c: 43, host_ram_pct: 10, cpu_util_pct: 5, engine_queue_depth: 0 },
]);
assert(chartHtml.includes('data-tone="success" data-spark-key="峰值温度"'), "43C temp sparkline must be success, not warn: " + chartHtml);

// 5. Info-only events in drawer must NOT turn header amber
const bodyEl = { innerHTML: "" };
context.$ = (id) => (id === "node-obs-body" ? bodyEl : null);
S.renderNodeObserveDrawer(
  { node: { node_id: "N0", status: "online" }, cards: [], events: [{ severity: "info", title: "常规信息", ts_ns: 100e9 }] },
  { granularity: "raw", samples: [], annotations: [{ severity: "info", title: "常规信息", ts_ns: 100e9 }] },
);
assert(!bodyEl.innerHTML.includes('obs-section-meta is-warn'), "info-only events header must not be is-warn");

// 6. Compute node cards reflect threshold semantics
const nowIso = new Date().toISOString();
const okNode = { node_id: "N-OK", status: "online", clock_skew_ms: -5, last_seen_at: nowIso, telemetry_summary: { ts_ns: 1e9, hbm_peak_pct: 13, card_temp_max_c: 43 } };
const warnNode = { node_id: "N-WARN", status: "online", clock_skew_ms: 0, last_seen_at: nowIso, telemetry_summary: { ts_ns: 1e9, hbm_peak_pct: 88, card_temp_max_c: 55 } };
const dangerNode = { node_id: "N-ERR", status: "online", clock_skew_ms: 150, last_seen_at: nowIso, telemetry_summary: { ts_ns: 1e9, hbm_peak_pct: 40, card_temp_max_c: 90 } };
const offNode = { node_id: "N-OFF", status: "offline" };
assert(S.renderNodeCard(okNode).includes("is-health-ok"), "ok node card must be is-health-ok");
assert(S.renderNodeCard(warnNode).includes("is-health-warn"), "HBM 88% node card must be is-health-warn");
assert(S.renderNodeCard(dangerNode).includes("is-health-danger"), "Temp 90C / skew 150ms node card must be is-health-danger");
assert(S.renderNodeCard(offNode).includes("is-offline"), "offline node card must be is-offline");

// 7. Service & Topology propagate node threshold states
const svcWarn = S.buildServiceHealthView({ status: "active", member_node_ids: ["N-WARN"] }, [warnNode]);
assert(svcWarn.level === "warn" && svcWarn.cardClass.includes("is-health-warn"), "service on HBM 88% node must escalate to warn");
const svcDanger = S.buildServiceHealthView({ status: "active", member_node_ids: ["N-ERR"] }, [dangerNode]);
assert(svcDanger.level === "danger" && svcDanger.cardClass.includes("is-health-danger"), "service on 90C node must escalate to danger");
const svcBad = S.buildServiceHealthView({ status: "unhealthy", member_node_ids: [] }, []);
assert(svcBad.level === "danger" && svcBad.cardClass.includes("is-health-danger"), "unhealthy service must be danger");

const topoBad = S.ibEvaluateTopoInstanceHealth({ health_status: "unhealthy", node_id: "N-OK" }, [okNode]);
assert(topoBad.dotCls === "is-danger" && topoBad.badgeTone === "failed", "unhealthy topo instance must be is-danger/failed");
const topoEsc = S.ibEvaluateTopoInstanceHealth({ health_status: "healthy", node_id: "N-ERR" }, [dangerNode]);
assert(topoEsc.level === "danger" && topoEsc.dotCls === "is-danger", "healthy topo instance on danger node must escalate to danger");
process.stdout.write("OK");
"""
        files = [
            _WEB_UI / "app-observe.js",
            _WEB_UI / "app-node-observe-alerts.js",
            _WEB_UI / "app-node-observe.js",
            _WEB_UI / "app-node-cards.js",
            _WEB_UI / "app-services-helpers.js",
            _WEB_UI / "app-services.js",
            _WEB_UI / "app-topology-swimlane.js",
            _WEB_UI / "app-topology-helpers.js",
            _WEB_UI / "app-topology.js",
        ]
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "threshold_semantics_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(["node", str(script), *[str(f) for f in files]], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_systemic_line_wrapping_and_atomic_token_css_contracts(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        css_no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)

        def _last_decl(selector: str, prop: str) -> str | None:
            target = " ".join(selector.split())
            value: str | None = None
            for m in re.finditer(r"([^{}]+)\{([^{}]+)\}", css_no_comments):
                sel_group = m.group(1).strip()
                if sel_group.startswith("@"):
                    continue
                if any(" ".join(part.split()) == target for part in sel_group.split(",")):
                    for dm in re.finditer(rf"(?<![\w-]){re.escape(prop)}\s*:\s*([^;}}]+)", m.group(2)):
                        value = dm.group(1).strip()
            return value

        # 1. Section 16 container group must not inherit overflow-wrap: anywhere.
        sec16_marker = "/* 16. Platform-Wide Card Content Anti-Overflow System */"
        sec16b_marker = "/* 16b. System-Wide Atomic Token & Typography Line-Break Guards */"
        sec16_idx = css.index(sec16_marker)
        sec16b_idx = css.index(sec16b_marker)
        sec16_head = css[sec16_idx:css.index(".node-head,", sec16_idx)]
        self.assertIn("overflow-wrap: break-word;", sec16_head)
        self.assertNotIn("overflow-wrap: anywhere;", sec16_head)

        # 2. Text / command rules must not misuse word-break: break-all.
        for sel in (
            ".deploy-cmd-box code",
            ".token-secret-value",
            ".users-terminal-card pre",
            ".study-trace-grid dd",
            ".pu-pkg-name",
        ):
            self.assertNotEqual(_last_decl(sel, "word-break"), "break-all", sel)

        # 3. Core atomic tokens & stage disclosure layout contracts (last effective decl).
        for sel in (".stage-seq", ".badge", ".stage-badges", ".stage-quick-metrics"):
            if sel == ".stage-badges":
                self.assertEqual(_last_decl(sel, "flex-wrap"), "nowrap", sel)
                self.assertEqual(_last_decl(sel, "flex-shrink"), "0", sel)
            elif sel == ".stage-quick-metrics":
                self.assertEqual(_last_decl(sel, "white-space"), "nowrap", sel)
                self.assertEqual(_last_decl(sel, "flex-shrink"), "1", sel)
            else:
                self.assertEqual(_last_decl(sel, "white-space"), "nowrap", sel)
                self.assertEqual(_last_decl(sel, "flex-shrink"), "0", sel)

        self.assertEqual(_last_decl(".stage-disclosure", "grid-template-columns"), "minmax(0, 1fr)")
        self.assertEqual(_last_decl(".stage-disclosure-main", "flex"), "1 0 auto")
        self.assertEqual(_last_decl(".stage-disclosure-main", "max-width"), "100%")
        self.assertEqual(_last_decl(".stage-disclosure-tail", "margin-left"), "auto")
        self.assertEqual(_last_decl(".stage-disclosure-tail", "min-width"), "0")

        # 3b. Dynamic-content tokens carry max-width / truncation / wrap bounds.
        for sel in (".svc-tag", ".study-live-chip", ".stage-quick-metrics"):
            self.assertEqual(_last_decl(sel, "max-width"), "100%", sel)
            self.assertEqual(_last_decl(sel, "overflow"), "hidden", sel)
            self.assertEqual(_last_decl(sel, "text-overflow"), "ellipsis", sel)

        self.assertEqual(_last_decl(".detail-copy-id", "max-width"), "100%")
        self.assertEqual(_last_decl(".detail-copy-id", "overflow"), "hidden")
        self.assertEqual(_last_decl(".detail-copy-id > span", "overflow"), "hidden")
        self.assertEqual(_last_decl(".detail-copy-id > span", "text-overflow"), "ellipsis")
        self.assertEqual(_last_decl(".detail-copy-id > span", "white-space"), "nowrap")

        self.assertEqual(_last_decl(".study-sel-chip", "max-width"), "100%")
        self.assertEqual(_last_decl(".study-sel-chip", "overflow"), "hidden")
        self.assertEqual(_last_decl(".study-sel-chip", "text-overflow"), "ellipsis")
        self.assertEqual(_last_decl(".study-sel-chip button", "position"), "absolute")

        self.assertEqual(_last_decl(".off-anomaly-chip", "max-width"), "100%")
        self.assertEqual(_last_decl(".off-anomaly-chip", "white-space"), "normal")
        self.assertEqual(_last_decl(".off-anomaly-chip", "flex-wrap"), "wrap")
        self.assertEqual(_last_decl(".off-anomaly-chip b", "white-space"), "nowrap")
        self.assertEqual(_last_decl(".off-anomaly-chip span", "white-space"), "nowrap")

        # 4. Section 16b atomic guard block and typography balance rules exist.
        sec16b = css[sec16b_idx:css.index("/* 17. Topology Studio", sec16b_idx)]
        self.assertIn("white-space: nowrap;", sec16b)
        self.assertIn("flex-shrink: 0;", sec16b)
        self.assertIn("text-wrap: balance;", sec16b)
        self.assertIn("text-wrap: pretty;", sec16b)
        self.assertNotIn(".service-card-sub-actions", sec16b)
        self.assertNotIn(".off-anomaly-chip", sec16b)

        # 5. Leaf-node overflow-wrap: anywhere remains present for long unbroken tokens.
        self.assertIn("overflow-wrap: anywhere;", css)

        # 6. renderStageCard groups quick-metrics + badges inside .stage-disclosure-tail.
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = fs.readFileSync(process.argv[2], "utf8");
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp,
  STAGE_METRICS: [["ttft_p95_ms", "TTFT P95"], ["tpot_p95_ms", "TPOT P95"], ["agg_output_tps", "TPS"]],
  esc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  gateTone: (v) => (v === "PASS" ? "completed" : "failed"),
  expBadge: (s) => '<span class="badge">' + s + '</span>',
  formatStageMetric: (_k, v) => String(v ?? "—"),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  formatDuration: (v) => String(v) + "s",
  parseErrorEnvelope: () => null,
};
vm.createContext(context);
vm.runInContext(js + "\n;globalThis.__runs = { renderStageCard };", context);
const html = context.__runs.renderStageCard(
  { seq_no: 3, stage_name: "03_tool_call_gate", status: "COMPLETED", gate_verdict: "PASS",
    metrics: { ttft_p95_ms: 3, tpot_p95_ms: 13.2, agg_output_tps: 575.4 } },
  { engine: "httpx", profile: "tool_call_gate" },
  { ttft: 10, tps: 600 },
  { collapsible: true },
);
const tailIdx = html.indexOf('<div class="stage-disclosure-tail">');
const qmIdx = html.indexOf('<span class="stage-quick-metrics">');
const badgesIdx = html.indexOf('<div class="stage-badges">');
const mainIdx = html.indexOf('<div class="stage-disclosure-main">');
if (!(mainIdx >= 0 && tailIdx > mainIdx && qmIdx > tailIdx && badgesIdx > qmIdx)) {
  throw new Error("expected .stage-disclosure-tail wrapping metrics + badges after main: " + html);
}
process.stdout.write("OK");
"""
        result = _run_node_harness(harness, _WEB_UI / "app-runs-helpers.js")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_topology_host_grouped_swimlane_rendering(self) -> None:
        html_doc = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="./styles.css?v=20261231r3" />', html_doc)
        self.assertIn('<script src="./app-node-cards.js?v=20261229r12"></script>', html_doc)
        idx_swim = html_doc.index("./app-topology-swimlane.js?")
        idx_off = html_doc.index("./app-offline-topology.js?")
        idx_live = html_doc.index("./app-topology-helpers.js?")
        self.assertLess(idx_swim, idx_off)
        self.assertLess(idx_swim, idx_live)

        harness = r"""
const fs = require("fs");
const vm = require("vm");
const js = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const canvasEl = { innerHTML: "" };
const inspectorEl = { innerHTML: "" };
const context = {
  console, Date, Number, Math, String, Array, Object, Map, Set, JSON, RegExp, setTimeout, clearTimeout,
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  iconSvg: () => "",
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  state: {
    view: "topology",
    nodes: [
      { node_id: "node-01", status: "online", gpu_count: 8, telemetry_summary: { hbm_peak_pct: 93, card_temp_max_c: 68 } },
      { node_id: "node-02", status: "online", gpu_count: 2, telemetry_summary: { hbm_peak_pct: 62, card_temp_max_c: 51 } },
      { node_id: "node-03", status: "online", gpu_count: 6, telemetry_summary: { hbm_peak_pct: 91, card_temp_max_c: 64 } },
      { node_id: "node-04", status: "online", gpu_count: 18, telemetry_summary: { hbm_peak_pct: 40, card_temp_max_c: 45 } },
    ],
  },
  ui: { topoCanvas: canvasEl, topoInspector: inspectorEl, topoFilterMeta: { textContent: "" } },
  $: () => null,
};
context.window = context;
vm.createContext(context);
vm.runInContext(
  js + "\n;globalThis.__t = { setData: (d, sel) => { topoData = d; topoSelectedInstanceId = sel; }, renderTopoGraphPanel, renderTopoInspector, _renderStandaloneCard, _topoFormatGpuRange, _topoInstanceProcessHealth };",
  context,
);
const assert = (cond, msg) => { if (!cond) throw new Error(msg); };
const T = context.__t;
assert(T._topoFormatGpuRange([0, 1, 2, 3]) === "GPU 0–3", "contiguous GPU range failed");
assert(T._topoFormatGpuRange([0, 2, 3]) === "GPU 0,2–3", "mixed GPU range failed");
assert(T._topoInstanceProcessHealth({ health_status: "healthy", freshness: "fresh" }).level === "ok", "healthy process must stay ok");

const makeInst = (id, node, role, engine, port, rank, devs, pod, eps) => ({
  instance_id: id, node_id: node, role, engine, engine_version: "0.4.6",
  listen_ports: [port], health_status: "healthy", freshness: "fresh", lifecycle_state: "active",
  parallelism: { tp_size: 4, dp_size: 4, ep_size: 4, dp_rank: rank },
  physical_device_indices: devs, device_attribution_source: "smi",
  k8s_namespace: "llm-serving", k8s_pod_name: pod, models: ["DeepSeek-V3-671B"],
  endpoints: eps || [{ url: "http://" + node + ":" + port + "/metrics", is_metrics_target: true }],
  key_flags: { "tp-size": 4, "mem-fraction-static": 0.88 },
});
const topoPayload = {
  clusters: [
    {
      cluster_id: "dp-1", name: "DeepSeek-V3-671B", architecture: "multi_node_dp", primary_engine: "sglang",
      models: ["DeepSeek-V3-671B"], k8s_namespace: "llm-serving", node_ids: ["node-01", "node-02", "node-03", "node-04"],
      router_ids: ["r-1", "r-2"], unified_ids: ["w-0", "w-1", "w-2", "w-3", "w-4"], prefill_ids: [], decode_ids: [],
      recommended_loadgen_endpoints: [{ url: "http://node-01:29001", node_id: "node-01", recommended: true, models: ["DeepSeek-V3-671B"] }],
      edge_ids: ["e1"],
    },
    {
      cluster_id: "pd-full", name: "Qwen3-235B", architecture: "pd_dp_disaggregated", primary_engine: "sglang",
      transfer_backend: "rdma", models: ["Qwen3-235B"], node_ids: ["node-01", "node-03"],
      router_ids: ["pr-1"], prefill_ids: ["pp-0"], decode_ids: ["pd-0"], unified_ids: ["pu-0"],
      recommended_loadgen_endpoints: [], edge_ids: [],
    },
    {
      cluster_id: "pd-partial", name: "Qwen3-PrefillOnly", architecture: "pd_disaggregated", primary_engine: "sglang",
      models: ["Qwen3-PrefillOnly"], node_ids: ["node-01", "node-02"],
      router_ids: ["pr-2"], prefill_ids: ["pp-2"], decode_ids: [], unified_ids: [],
      recommended_loadgen_endpoints: [], edge_ids: [],
    },
  ],
  instances: [
    makeInst("r-1", "node-01", "router", "sglang_router", 29001, null, [], "router-uuid-9f8e7d6c", [
      { url: "http://node-01:29001", is_loadgen_target: true }, { url: "http://node-01:29001/metrics", is_metrics_target: true },
    ]),
    makeInst("r-2", "node-02", "router", "sglang_router", 29001, null, [], "router-uuid-1a2b3c4d", [
      { url: "http://node-02:29001", is_loadgen_target: true }, { url: "http://node-02:29001/metrics", is_metrics_target: true },
    ]),
    makeInst("w-0", "node-01", "unified", "sglang", 8000, 0, [0, 1, 2, 3], "deepseek-worker-0-7f9c8d6b4c-x9k2m"),
    makeInst("w-1", "node-01", "unified", "sglang", 8000, 1, [4, 5, 6, 7], "deepseek-worker-1-2a3b4c5d6e-p8q1n"),
    makeInst("w-2", "node-03", "unified", "sglang", 8000, 2, [0, 1, 2, 3], "deepseek-worker-2-3c4d5e6f7g-m2z4w"),
    makeInst("w-3", "node-03", "unified", "sglang", 8000, 3, [4, 5], "deepseek-worker-3-4d5e6f7g8h-k7v9b"),
    makeInst("w-4", "node-04", "unified", "sglang", 8000, 4, [0, 1, 16, 17], "deepseek-worker-4-big"),
    makeInst("pr-1", "node-01", "router", "sglang_router", 30000, null, [], "qwen-router-1"),
    makeInst("pp-0", "node-01", "prefill", "sglang", 8100, 0, [0, 1, 2, 3], "qwen-prefill-0"),
    makeInst("pd-0", "node-03", "decode", "sglang", 8200, 0, [0, 1, 2, 3], "qwen-decode-0"),
    makeInst("pu-0", "node-02", "unified", "sglang", 8300, 0, [0, 1], "qwen-hybrid-unified-0"),
    makeInst("pr-2", "node-01", "router", "sglang_router", 31000, null, [], "qwen-router-2"),
    makeInst("pp-2", "node-02", "prefill", "sglang", 8400, 0, [0, 1], "qwen-prefill-2"),
  ],
  edges: [],
};
T.setData(topoPayload, "w-0");
T.renderTopoGraphPanel();
T.renderTopoInspector();
const html = canvasEl.innerHTML;
const insp = inspectorEl.innerHTML;

// 1. Host alerts lifted into header; healthy workers stay clean.
assert(html.includes('data-host-id="node-01"') && html.includes('is-host-danger'), "node-01 host group must carry is-host-danger");
assert(html.includes('data-host-id="node-03"') && html.includes('is-host-warn'), "node-03 host group must carry is-host-warn");
assert(html.includes("HBM 93% · 68°C 告警"), "host alert pill missing for node-01");
assert(!html.includes("is-proc-danger"), "healthy workers must NOT be painted is-proc-danger due to host HBM");
assert(html.includes("sglang_router"), "full router engine name must not be truncated");
assert(html.includes("GPU 0–3") && html.includes("GPU 4–7"), "GPU range rack labels missing");

// 2. Exact GPU card counts (2x, 6x, 18x) and >16 overflow badge.
const dpBlock = html.slice(html.indexOf('data-cluster-id="dp-1"'), html.indexOf('data-cluster-id="pd-full"'));
assert(dpBlock.includes("6× GPU") && dpBlock.includes("8× GPU") && dpBlock.includes("18× GPU"), "exact GPU card counts missing");
assert(dpBlock.includes("topo-gpu-overflow is-active is-unified") && dpBlock.includes("+2"), "overflow badge missing for 18-card host");
assert((dpBlock.match(/topo-trunk-pill--http/g) || []).length === 1, "DP cluster must have exactly one HTTP trunk pill");
assert(!dpBlock.includes("deepseek-worker-0-7f9c8d6b4c-x9k2m"), "long Pod UUID must not pollute main topology canvas");

// 3. Full hybrid PD renders 5-col grid + unified supplement pool; partial PD drops --pd modifier.
const pdFullBlock = html.slice(html.indexOf('data-cluster-id="pd-full"'), html.indexOf('data-cluster-id="pd-partial"'));
assert(pdFullBlock.includes("topo-swim-grid--pd"), "full PD cluster must use topo-swim-grid--pd");
assert(pdFullBlock.includes("Prefill 计算池") && pdFullBlock.includes("Decode 生成池") && pdFullBlock.includes("RDMA KV 总线"), "PD columns/RDMA missing");
assert(pdFullBlock.includes("topo-swim-hybrid-unified") && pdFullBlock.includes("统一推理补充池 (1)"), "hybrid PD unified pool dropped");
const pdPartialBlock = html.slice(html.indexOf('data-cluster-id="pd-partial"'));
assert(!pdPartialBlock.includes("topo-swim-grid--pd") && pdPartialBlock.includes('class="topo-swim-grid"'), "2-lane PD cluster must use 3-track topo-swim-grid");
assert(pdPartialBlock.includes("2× GPU") && !pdPartialBlock.includes("4× GPU"), "2-card node must not round up to 4x GPU");

// 4. Standalone card keeps process dot green on HBM-93% host while showing HBM chip separately.
const standaloneHtml = T._renderStandaloneCard(
  { cluster_id: "s-1", name: "Solo", models: ["Solo-7B"], recommended_loadgen_endpoints: [] },
  makeInst("s-inst-1", "node-01", "unified", "vllm", 9000, null, [0, 1], "solo-pod"),
);
assert(standaloneHtml.includes("topo-inst-dot is-ok") && standaloneHtml.includes("is-health-ok") && !standaloneHtml.includes("is-health-danger"), "standalone card must isolate process health from host HBM alert");
assert(standaloneHtml.includes("HBM 93%"), "standalone card must still display host HBM telemetry tag");

// 5. Inspector isolates process health from host alert and keeps full Pod name.
assert(insp.includes("进程健康"), "Inspector must display process health separately");
assert(insp.includes("宿主阈值告警") && insp.includes("HBM 93% · 68°C 告警"), "Inspector must isolate host threshold alert tile");
assert(insp.includes("llm-serving/deepseek-worker-0-7f9c8d6b4c-x9k2m"), "Inspector must keep full Pod identifier");
process.stdout.write("OK");
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-node-observe-alerts.js",
            _WEB_UI / "app-topology-swimlane.js",
            _WEB_UI / "app-topology-helpers.js",
            _WEB_UI / "app-topology.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")


    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_create_study_studio_v3_tuning_and_policy(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        for needle in (
            'id="sc-stepper"',
            'id="sc-studio-workspace"',
            'id="sc-studio-sidebar"',
            'id="sc-workload-matrix"',
            'id="sc-step3-content"',
            'id="study-tune-scrim"',
            'id="study-tune-drawer"',
            'id="study-contract-strip"',
            'id="study-scoring-bar"',
            "./app-studies-scoring.js?",
            "./app-studies-tune.js?",
            "./app-studies-policy.js?",
        ):
            self.assertIn(needle, html, f"Studio HTML missing {needle}")
        self.assertLess(html.index("app-studies-scoring.js"), html.index("app-studies-render.js"))
        self.assertLess(html.index("app-studies-tune.js"), html.index("app-studies-wizard.js"))
        self.assertLess(html.index("app-studies-policy.js"), html.index("app-studies-wizard.js"))
        dlg_match = re.search(r'<dialog id="create-study-dialog".*?</dialog>', html, re.S)
        self.assertIsNotNone(dlg_match)
        self.assertIn('id="study-tune-drawer"', dlg_match.group(0))
        self.assertEqual(dlg_match.group(0).count("<dialog"), 1)

        harness = r"""
const fs = require("fs");
const vm = require("vm");
const makeEl = (id, val = "") => {
  const attrs = {};
  const listeners = {};
  return {
    id, value: val, hidden: false, open: false, checked: false, innerHTML: "", textContent: "", dataset: {},
    classList: {
      _s: new Set(),
      add(...c) { c.forEach((x) => this._s.add(x)); },
      remove(...c) { c.forEach((x) => this._s.delete(x)); },
      toggle(c, f) { if (f === undefined) { if (this._s.has(c)) this._s.delete(c); else this._s.add(c); } else if (f) this._s.add(c); else this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    setAttribute(k, v) { attrs[k] = String(v); this[k] = String(v); },
    getAttribute(k) { return attrs[k]; },
    removeAttribute(k) { delete attrs[k]; delete this[k]; },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatch(ev, obj = {}) {
      const e = Object.assign({ preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; }, target: { closest: () => null } }, obj);
      (listeners[ev] || []).forEach((fn) => fn(e));
      return e;
    },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    focus() {},
    scrollIntoView() {},
  };
};
const ids = [
  "create-study-dialog", "sc-stepper", "sc-studio-workspace", "sc-studio-sidebar",
  "study-tune-scrim", "study-tune-drawer", "sc-mode", "sc-name", "sc-service",
  "sc-service-hint", "sc-replicates", "sc-track", "sc-alignment", "sc-switch-mode",
  "sc-cache-cleanup", "sc-cold-verify", "sc-arms-mode-hint", "sc-same-svc-banner",
  "sc-cat-tab-recipes", "sc-cat-tab-atoms", "sc-recipes-wrap", "sc-recipes",
  "sc-atoms-drawer", "sc-selected-atoms", "sc-atoms-count", "sc-ctrl-lock-badge",
  "sc-workload-matrix", "sc-engine", "sc-ep-chips", "sc-step3-content",
  "sc-adv-summary", "sc-plan-summary", "sc-btn-prev", "sc-btn-next",
  "sc-btn-precheck", "sc-btn-export-yaml", "study-create", "study-create-error",
  "study-create-visual", "study-create-aggregate", "study-create-yaml", "study-yaml",
];
const els = Object.fromEntries(ids.map((id) => [id, makeEl(id)]));
els["sc-mode"].value = "two_arm_ab";
els["sc-name"].value = "studio-128k-study";
els["sc-service"].value = "svc-1";
els["sc-replicates"].value = "3";
els["sc-alignment"].value = "same_host_serial";
els["sc-switch-mode"].value = "manual_gate";
els["sc-cache-cleanup"].checked = true;
els["sc-engine"].value = "httpx";
els["study-tune-drawer"].hidden = true;
els["study-tune-scrim"].hidden = true;
const stepBtns = [1, 2, 3].map((n) => Object.assign(makeEl("step-" + n), { dataset: { wizardStep: String(n) } }));
const panes = [1, 2, 3].map((n) => Object.assign(makeEl("pane-" + n), { dataset: { wizardStepPane: String(n) } }));
const context = {
  console, Promise, Date, Math, JSON, Number, String, Array, Object, Boolean, RegExp, Error, Set, Map,
  $: (id) => els[id] || null,
  document: {
    activeElement: null,
    getElementById: (id) => els[id] || null,
    querySelector: () => null,
    querySelectorAll: (sel) => {
      if (sel === "#sc-stepper [data-wizard-step]") return stepBtns;
      if (sel === "[data-wizard-step-pane]") return panes;
      return [];
    },
  },
};
context.window = context;
context.globalThis = context;
vm.createContext(context);
for (const p of process.argv.slice(2)) {
  vm.runInContext(fs.readFileSync(p, "utf8"), context, { filename: p });
}
const T = context.InferBenchStudyTune;
const P = context.InferBenchStudyPolicy;
const W = context.InferBenchStudyWizard;
const ui = {
  createMode: "visual", wizardDirtySource: "form", wizardStep: 1, services: [{ service_id: "svc-1", display_name: "svc-1" }],
  atomCatalog: {
    recipes: [{ recipe_id: "r_long", title: "长上下文", atom_ids: ["baseline_smoke", "context_length_ladder"] }],
    atoms: [
      { atom_id: "baseline_smoke", title: "基准冒烟", preferred_engines: ["httpx"], stage_templates: [{ stage_suffix: "smoke", concurrency: 1, num_requests: 8, prompt_tokens: 128, max_tokens: 64, estimated_duration_sec: 15 }] },
      { atom_id: "context_length_ladder", title: "长上下文阶梯", preferred_engines: ["httpx"], stage_templates: [{ stage_suffix: "ctx_4k", concurrency: 2, num_requests: 8, prompt_tokens: 4096, max_tokens: 256, estimated_duration_sec: 45 }] },
    ],
  },
  wizardArms: [
    { label: "A0", role: "control", service_id: "svc-1", cli_params_text: "chunk=4096" },
    { label: "B0", role: "challenger", service_id: "svc-1", cli_params_text: "chunk=8192" },
  ],
};
T.resetTuneState(ui);
P.resetPolicyState(ui);
P.bindStudioShellEvents(ui, () => {});
W.setWizardStep(2, ui);
if (!panes[0].hidden || panes[1].hidden !== false) throw new Error("step 2 pane visibility failed");
ui.wizardRecipeId = "r_long";
T.setSelectedAtomIds(ui, ["baseline_smoke", "context_length_ladder"]);
ui.wizardEngine = "httpx";
ui.wizardScoringBasis = "steady_state";
T.openStudyTuneDrawer(ui, "context_length_ladder", -1, els["sc-workload-matrix"]);
if (!T.isDrawerOpen() || els["sc-studio-workspace"].getAttribute("inert") !== "") throw new Error("drawer should open and set inert");
const escEvt = els["create-study-dialog"].dispatch("keydown", { key: "Escape" });
if (!escEvt.defaultPrevented || !escEvt.stopped || T.isDrawerOpen()) throw new Error("Escape must close only tune drawer");
if (els["sc-studio-workspace"].getAttribute("inert") !== undefined) throw new Error("closing drawer must remove inert");
T.openStudyTuneDrawer(ui, "context_length_ladder", -1, els["sc-workload-matrix"]);
ui.wizardTuneDraft.stages = [4096, 16384, 32768, 65536, 131072].map((pt) => ({ stage_label: (pt / 1024) + "K", concurrency: pt >= 65536 ? 1 : 2, num_requests: 8, prompt_tokens: pt, max_tokens: 256, estimated_duration_sec: 60 }));
T.applyDrawerDraft(ui, () => P.refreshStudioPanels(ui));
W.setWizardStep(3, ui);
if (ui.wizardScoringPolicy.preset_id !== "long_context_reasoning") throw new Error("expected long_context_reasoning preset, got " + ui.wizardScoringPolicy.preset_id);
if (!els["sc-step3-content"].innerHTML.includes("长上下文 / 思考")) throw new Error("step 3 HTML missing recommendation");
const spec = W.buildSpecFromWizard(ui);
if (spec.suite_spec.recipe_id !== "r_long" || spec.suite_spec.engine !== "httpx" || spec.suite_spec.scoring_metric_basis !== "steady_state") {
  throw new Error("suite_spec missing studio fields: " + JSON.stringify(spec.suite_spec));
}
if (spec.suite_spec.atom_overrides.context_length_ladder.stages.length !== 5) throw new Error("expected 5 custom stages");
if (spec.scoring_policy.preset_id !== "long_context_reasoning" || !spec.scoring_policy.stage_weights) {
  throw new Error("scoring_policy missing: " + JSON.stringify(spec.scoring_policy));
}
if (!els["sc-studio-sidebar"].innerHTML.includes("scoring_policy_sha256")) throw new Error("sidebar missing locked policy hash");
process.stdout.write("OK");
"""
        proc = _run_node_harness(
            harness,
            _WEB_UI / "app-studies-tune.js",
            _WEB_UI / "app-studies-policy.js",
            _WEB_UI / "app-studies-wizard.js",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_scorecard_v2_ui_presets_hero_and_sandbox(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const code = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const wizHost = { innerHTML: "", dataset: {}, listeners: {}, addEventListener(ev, fn) { this.listeners[ev] = fn; }, querySelector() { return null; } };
const ctx = {
  console, Promise, Date, Number, Math, String, Array, Object, Set, Map, JSON, RegExp, encodeURIComponent,
  setTimeout, clearTimeout,
  esc: (s) => String(s == null ? "" : s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  $: (id) => (id === "sc-scoring-section" ? wizHost : null),
  document: { querySelectorAll: () => [], getElementById: (id) => (id === "sc-scoring-section" ? wizHost : null) },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);
const scoring = ctx.InferBenchStudyScoring;
const render = ctx.InferBenchStudyRender;
if (!scoring || !render) throw new Error("missing Scorecard v2 globals");
const [recId, reason] = scoring.recommendPreset(["long_context_ladder"]);
if (recId !== "long_context_reasoning" || !reason.includes("2000ms")) throw new Error("bad recommendation: " + recId);

scoring.resetWizardScoringPolicy({}, ["long_context_ladder"]);
if (!wizHost.innerHTML.includes("长上下文 / 思考") || !wizHost.innerHTML.includes("scoring_policy_sha256")) {
  throw new Error("missing wizard preset or sha256 lock hint");
}
const built = scoring.buildScoringPolicyFromWizard({});
if (built.preset_id !== "long_context_reasoning" || built.goodput_slo_ttft_p95_ms !== 8000) {
  throw new Error("unexpected wizard policy: " + JSON.stringify(built));
}

const sampleCard = {
  study_id: "STU-UI-V2",
  baseline_arm_id: "A0",
  final_verdict: "SINGLE_WINNER",
  scoring_policy: { preset_id: "interactive_chat", name: "实时对话交互", mode: "weighted_utility", policy_sha256: "9f4ab12c00001111", goodput_slo_ttft_p95_ms: 800, goodput_slo_tpot_p95_ms: 35 },
  scoring_summary: { decision: "TRADEOFF_WINNER", evidence_grade: "HIGH", winner_arm_id: "B0", rationale: "B0 权衡胜出", multiplicity_correction: "holm_bonferroni", gains: ["单卡有效吞吐 +24.0pt"], tradeoffs: ["TTFT 偏弱 (52 分)"] },
  rows: [
    { arm_id: "A0", label: "A0", role: "control", verdict: "PASS_GREEN", utility_score: 60.0, utility_delta: 0.0, utility_rank: 2, metrics: { goodput_tok_s_per_gpu: 100, ttft_p95_ms: 500, tpot_p95_ms: 30 }, score_breakdown: [{ metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", unit: "tok/s/GPU", observed: 100, baseline: 100, raw_score: 60, weight_pct: 50, contribution: 30, slo_status: "GREEN", penalty: 0 }], guardrail_checks: [{ code: "ERROR_RATE", label: "错误率", passed: true, observed: "0%", threshold: "≤ 0%" }] },
    { arm_id: "B0", label: "B0", role: "challenger", verdict: "PASS_GREEN", utility_score: 84.2, utility_delta: 24.2, utility_rank: 1, p_holm: 0.008, holm_significant: true, utility_delta_ci: [14.0, 34.0], metrics: { goodput_tok_s_per_gpu: 135, ttft_p95_ms: 520, tpot_p95_ms: 24 }, score_breakdown: [{ metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", unit: "tok/s/GPU", observed: 135, baseline: 100, raw_score: 90, weight_pct: 50, contribution: 45, slo_status: "GREEN", penalty: 0 }], guardrail_checks: [{ code: "ERROR_RATE", label: "错误率", passed: true, observed: "0%", threshold: "≤ 0%" }] },
  ],
  per_atom_breakdown: [],
};
const heroHtml = render.renderStudyL1BannerHtml(sampleCard, {});
if (!heroHtml.includes("权衡胜出") || !heroHtml.includes("高置信") || !heroHtml.includes("Holm-Bonferroni") || !heroHtml.includes("84.2")) {
  throw new Error("missing v2 hero tokens: " + heroHtml);
}
const barHtml = scoring.renderPolicyBarAndSandboxHtml(sampleCard, {});
if (!barHtml.includes("9f4ab12c") || !barHtml.includes("What-If")) throw new Error("missing policy bar");
const tblHtml = render.renderStudyScorecardHtml(sampleCard, {});
if (!tblHtml.includes("sc-v2-stack-track") || !tblHtml.includes("逐项得分拆解") || tblHtml.includes('id="arm-det-B0" hidden')) {
  throw new Error("missing stacked bar or default-expanded challenger breakdown");
}

const expCard = Object.assign({}, sampleCard, {
  is_simulation: true,
  locked_decision: "EQUIVALENT",
  scoring_summary: Object.assign({}, sampleCard.scoring_summary, { decision: "EXPLORATORY_LEAD", evidence_grade: "EXPLORATORY" }),
});
const expHero = render.renderStudyL1BannerHtml(expCard, {});
if (!expHero.includes("沙盒试算视角 · 不覆盖正式锁定结论") || !expHero.includes("恢复锁定规则") || !expHero.includes("一键补跑至 3 轮验证 95% CI")) {
  throw new Error("missing sandbox anti-p-hacking banner or exploratory rerun button");
}
const roHero = render.renderStudyL1BannerHtml(expCard, {}, { readonlyMirror: true });
const roBar = scoring.renderPolicyBarAndSandboxHtml(sampleCard, {}, { readonlyMirror: true });
if (roHero.includes("data-sc-rerun-3") || roBar.includes("data-sc-toggle-sandbox")) {
  throw new Error("readonly mirror must hide interactive What-If / rerun buttons");
}
scoring._state.simCard = {
  study_id: "STU-UI-V2",
  baseline_arm_id: "A0",
  final_verdict: "INCONCLUSIVE",
  is_simulation: true,
  locked_decision: "TRADEOFF_WINNER",
  scoring_policy: { preset_id: "strict_pareto", name: "严苛帕累托", mode: "strict_pareto" },
  scoring_summary: { decision: "INCONCLUSIVE", evidence_grade: "HIGH" },
  rows: [
    { arm_id: "A0", label: "A0", role: "control", verdict: "PASS_GREEN", metrics: { goodput_tok_s_per_gpu: 100, ttft_p95_ms: 500, tpot_p95_ms: 30 } },
    { arm_id: "B0", label: "B0", role: "challenger", verdict: "PASS_GREEN", metrics: { goodput_tok_s_per_gpu: 135, ttft_p95_ms: 520, tpot_p95_ms: 24 } },
  ],
  per_atom_breakdown: [],
};
const paretoSimHero = render.renderStudyL1BannerHtml(sampleCard, {});
const paretoSimTbl = render.renderStudyScorecardHtml(sampleCard, {});
scoring.resetSandbox();
if (!paretoSimHero.includes("sc-v2-sim-banner") || !paretoSimTbl.includes("单卡吞吐") || paretoSimTbl.includes("sc-v2-stack-track")) {
  throw new Error("strict_pareto simulation must keep banner and fall back to legacy Pareto table");
}
process.stdout.write("OK");
"""
        result = _run_node_harness(
            harness,
            _WEB_UI / "app-studies-helpers.js",
            _WEB_UI / "app-studies-scoring.js",
            _WEB_UI / "app-studies-render.js",
            _WEB_UI / "app-studies-charts.js",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
