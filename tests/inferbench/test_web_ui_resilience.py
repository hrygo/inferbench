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
const js = fs.readFileSync(process.argv[2], "utf8");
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
                ["node", str(script), str(_WEB_UI / "app-compose.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
