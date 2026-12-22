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

        self.assertIn("let topoLoadError", topology_js)
        self.assertIn("拓扑数据不可用", topology_js)
        self.assertIn('role="group"', topology_js)
        self.assertIn('aria-pressed="', topology_js)
        self.assertIn("clusterOverviewRefreshTimer", node_observe_js)
        self.assertIn("读取失败：", node_observe_js)
        self.assertIn("token_setup_hint", nodes_js)

    def test_cluster_telemetry_strip_preserves_bottom_spacing(self) -> None:
        css = (_WEB_UI / "styles.css").read_text(encoding="utf-8")
        self.assertIn(
            "gap: var(--space-2); margin: var(--space-3) 0 var(--space-4);",
            css,
        )


if __name__ == "__main__":
    unittest.main()
