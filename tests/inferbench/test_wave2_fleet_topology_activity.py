"""Wave 2 UX/UI automated tests for Overview, Nodes, Services, Topology, and Activity."""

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


class Wave2FleetTopologyActivityTests(unittest.TestCase):
    def test_fleet_visuals_packaging_and_static_guardrails(self) -> None:
        builder_src = _OFFLINE_BUILDER.read_text(encoding="utf-8")
        self.assertIn("inferbench/interfaces/web_ui/app-fleet-visuals.js", builder_src)
        index_html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn("app-fleet-visuals.js", index_html)
        self.assertLess(index_html.index("app-fleet-visuals.js"), index_html.index("app-observe.js"))
        self.assertIn("panel-math", index_html)
        self.assertIn('id="overview-command-grid"', index_html)
        self.assertIn('id="node-vendor-filters"', index_html)
        self.assertIn('id="service-flush-dialog"', index_html)
        self.assertIn('id="service-detail-dialog"', index_html)
        self.assertIn('id="topo-changes-controls"', index_html)
        self.assertIn('id="activity-histogram"', index_html)
        self.assertIn('data-event-filter="system"', index_html)

        # Enforce <= 800 LOC on all app*.js
        for js in sorted(_WEB_UI.glob("app*.js")):
            loc = len(js.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(loc, 800, f"{js.name} exceeds 800 LOC ({loc})")

        # Zero forbidden burgundy/magenta colors & internal jargon in new/updated Wave 2 JS
        forbidden_colors = re.compile(r"#(?:780037|9D174D|EC4899|F472B6)\b", re.IGNORECASE)
        forbidden_jargon = ("松耦合", "桥接层", "桥接视图", "单向只读采集", "理论研究库")
        forbidden_symbols = ("★", "☆", "✓", "✔", "✕", "✖", "⚡")
        for name in (
            "app-fleet-visuals.js",
            "app-node-cards.js",
            "app-services-helpers.js",
            "app-activity.js",
            "app-topology.js",
            "app-topology-helpers.js",
        ):
            src = (_WEB_UI / name).read_text(encoding="utf-8")
            self.assertIsNone(forbidden_colors.search(src), f"Forbidden color in {name}")
            for word in forbidden_jargon:
                self.assertNotIn(word, src, f"Forbidden jargon '{word}' in {name}")
            for sym in forbidden_symbols:
                self.assertNotIn(sym, src, f"Forbidden decorative symbol '{sym}' in {name}")

    def test_fleet_visuals_heatmap_overview_s0_histograms_and_redaction(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console,
  Date,
  Math,
  Number,
  String,
  Array,
  Object,
  Map,
  Set,
  JSON,
  IB_THRESHOLDS: { hbmWarn: 85, hbmCritical: 92, tempWarn: 80, tempCritical: 88, kvWarn: 80, kvCriticalRaw: 95 },
  isAdmin: () => true,
  ibEvaluateNodeHealth: (n) => n.status === "offline"
    ? { level: "danger", reasons: ["节点离线"] }
    : (n.telemetry_summary && n.telemetry_summary.hbm_peak_pct >= 92 ? { level: "danger", reasons: ["HBM 告警"] } : { level: "ok", reasons: [] }),
};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const fv = ctx.__fleetVisuals;

// 1. Threshold colors
if (fv.ibHbmToneHex(95, 70, true, true, "hygon") !== "#DC2626") throw new Error("95% must be crimson");
if (fv.ibHbmToneHex(88, 70, true, true, "hygon") !== "#D97706") throw new Error("88% must be amber");
if (fv.ibHbmToneHex(50, 60, true, true, "hygon") !== "#2563EB") throw new Error("hygon normal must be cobalt");
if (fv.ibHbmToneHex(50, 60, true, true, "ascend") !== "#0284C7") throw new Error("ascend normal must be sky");
if (fv.ibHbmToneHex(50, 60, true, false, "hygon") !== "#CBD5E1") throw new Error("offline must be slate");

// 2. Heatmap SVG
const hm = fv.renderNodeHbmHeatmapSvg({ node_id: "bw1", vendor: "hygon", status: "online", card_count: 8, telemetry_summary: { hbm_peak_pct: 86, card_temp_max_c: 74 } }, { compact: false });
if (!hm.includes("ib-hbm-heatmap") || !hm.includes("#D97706") || !hm.includes("峰值 86%")) throw new Error("bad heatmap: " + hm);

// 3. Day-0 empty overview panel
const day0 = fv.renderOverviewDualPlatformPanel([], [], [], null, null);
if (!day0.includes("4 步开启集群评测") || !day0.includes("add-ssh")) throw new Error("bad day0: " + day0);

// 4. Dual-platform + calm 0-alert state
const healthyNodes = [
  { node_id: "bw-01", vendor: "hygon", status: "online", card_count: 8, telemetry_summary: { hbm_peak_pct: 52, card_util_avg_pct: 40, engine_kv_cache_usage_pct: 20 } },
  { node_id: "asc-01", vendor: "ascend", status: "online", card_count: 8, telemetry_summary: { hbm_peak_pct: 45, card_util_avg_pct: 35, engine_kv_cache_usage_pct: 15 } },
];
const calm = fv.renderOverviewDualPlatformPanel(healthyNodes, [], [], { card_util_avg_pct: 38, engine_kv_cache_usage_pct_avg: 18 }, { aging_node_count: 0, stale_node_count: 0 });
if (!calm.includes("海光 BW1100") || !calm.includes("华为 910B3") || !calm.includes("集群运行平稳")) throw new Error("bad calm overview: " + calm);

// 5. Alert overview drill-down
const alertNodes = [
  { node_id: "bw-alert", vendor: "hygon", status: "online", card_count: 8, telemetry_summary: { hbm_peak_pct: 94 } },
];
const alerted = fv.renderOverviewDualPlatformPanel(alertNodes, [{ status: "DRAFT" }], [], null, { aging_node_count: 1, stale_node_count: 0 });
if (!alerted.includes('data-ov-drill-node="bw-alert"') || !alerted.includes('data-ov-drill-runs="draft"') || !alerted.includes('data-ov-drill-topo="nodes"')) {
  throw new Error("missing drill-down actions: " + alerted);
}

// 6. S0 preflight matrix
const s0 = fv.renderS0PreflightMatrixHtml({
  node: { node_id: "bw-01", status: "online", card_count: 8, clock_skew_ms: 1.2, capabilities: { card_model: "BW1100" } },
  cards: [{ health_ok: true }, { health_ok: true }],
  preflight: { driver_version: "rocm-6.2", p2p_matrix: [[0, 120], [120, 0]] },
}, { hardware: { interconnect: "xgmi", rdma_interfaces: ["mlx5_0"] }, k8s: { in_kubernetes: true, runtime_name: "containerd" } });
if (!s0.includes("s0-p2p-svg") || !s0.includes("120.0 GB/s") || !s0.includes("rocm-6.2")) throw new Error("bad s0: " + s0);

// 7. Activity density histogram & topo changes histogram
const now = Date.now();
const hist = fv.renderActivityDensityHistogramSvg([
  { ts: new Date(now - 60000).toISOString(), cat: "node", coalescedCount: 4 },
  { ts: new Date(now - 120000).toISOString(), cat: "experiment", coalescedCount: 1 },
], now);
if (!hist.includes("ib-density-svg") || !hist.includes("已折叠心跳 3")) throw new Error("bad density hist: " + hist);
const tHist = fv.renderTopoChangesHistogramSvg([
  { ts: new Date(now).toISOString(), change_type: "service_added" },
  { ts: new Date(now).toISOString(), change_type: "container_restarted" },
]);
if (!tHist.includes("ib-topo-hist-svg")) throw new Error("bad topo hist: " + tHist);

// 8. Audit export redaction
const jsonl = fv.buildRedactedActivityExport([
  { ts: "2027-01-02T00:00:00Z", seq: 1, cat: "system", type: "token_rotated", label: "轮换令牌", summary: "Authorization Bearer supersecret123", actor: "admin", nodeId: "", experimentId: "", coalescedCount: 1, raw: JSON.stringify({ api_key: "sk-live-secret", token: "tok-123", nested: { password: "pw!" }, note: "ok" }) },
], "jsonl");
if (jsonl.includes("supersecret123") || jsonl.includes("sk-live-secret") || jsonl.includes("tok-123") || jsonl.includes("pw!")) {
  throw new Error("secret leaked in JSONL: " + jsonl);
}
if (!jsonl.includes("[REDACTED]")) throw new Error("missing [REDACTED] marker");
const csv = fv.buildRedactedActivityExport([
  { ts: "2027-01-02T00:00:00Z", seq: 2, cat: "node", type: "node_heartbeat", label: "节点心跳", summary: '节点 "bw-01", 正常', actor: "system", nodeId: "bw-01", experimentId: "", coalescedCount: 5, raw: "{}" },
], "csv");
if (!csv.startsWith("\uFEFFts,seq,category") || !csv.includes('"节点 ""bw-01"", 正常"')) throw new Error("bad csv: " + csv);
process.stdout.write("OK");
"""
        out = _run_node_vm(script, [_WEB_UI / "app-fleet-visuals.js"])
        self.assertEqual(out, "OK")

    def test_sparkline_flatline_single_label(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console,
  esc: (v) => String(v == null ? "" : v),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  state: { activeDetailExpId: "" },
  ui: {},
  requestAnimationFrame: (f) => f(),
  setTimeout,
  Map, Set, Array, Object, Number, Math, String, Date,
};
vm.createContext(ctx);
vm.runInContext(code + "\n;globalThis.__obs={renderSparklineCard};", ctx);
const flat = ctx.__obs.renderSparklineCard("HBM 水位", "13.0%", [13, 13, 13, 13], { unit: "%", decimals: 1, min: 0, max: 100 });
if (!flat.includes("稳定 13.0%") || !flat.includes("sparkline-foot--flat")) throw new Error("flatline not simplified: " + flat);
const varying = ctx.__obs.renderSparklineCard("HBM 水位", "45.0%", [20, 45], { unit: "%", decimals: 1, min: 0, max: 100 });
if (varying.includes("稳定 ") || !varying.includes("<span>20.0%</span><span>45.0%</span>")) throw new Error("varying broken: " + varying);
process.stdout.write("OK");
"""
        out = _run_node_vm(script, [_WEB_UI / "app-observe.js"])
        self.assertEqual(out, "OK")

    def test_activity_chinese_meta_sum_identity_and_coalescing(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console,
  Date, Math, Number, String, Array, Object, Map, Set, JSON,
  state: { view: "activity", experiments: [], nodes: [] },
  ui: { eventFilters: null, eventsCount: null, eventsLog: null, navActivityBadge: null, eventsTimeline: null, sseStatusPill: null, diagnosticsSse: null, navSseDot: null, btnActivityReconnectSse: null },
  eventStatus: "idle",
  actorLabel: (a) => a,
  esc: (v) => String(v == null ? "" : v),
  formatFullTime: (v) => String(v),
  formatClock: () => "12:00:00",
  setBtnLabel: () => {},
  InferBenchStageDisplay: undefined,
};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const act = ctx.__activityTest;

// No bare [event] event
const cls = act.classifyEvent({ type: "event" });
if (cls.label === "event" || cls.cat !== "system") throw new Error("bad generic event meta: " + JSON.stringify(cls));
const sum = act.resolveEventSummary({ type: "event", label: cls.label });
if (sum === "event") throw new Error("bare event summary leaked");

// Push 4 categories including coalesced heartbeat
act.pushActivityEvent(JSON.stringify({ seq: 1, type: "study_created", study_id: "st-1", ts: "2027-01-02T12:00:00Z" }));
act.pushActivityEvent(JSON.stringify({ seq: 2, type: "node_heartbeat", node_id: "bw-01", coalesced_count: 5, ts: "2027-01-02T12:01:00Z" }));
act.pushActivityEvent(JSON.stringify({ seq: 3, type: "node_heartbeat", node_id: "bw-01", coalesced_count: 2, ts: "2027-01-02T12:02:00Z" }));
act.pushActivityEvent(JSON.stringify({ seq: 4, type: "mirror_exported", filename: "snap.tar.gz", ts: "2027-01-02T12:03:00Z" }));
act.pushActivityEvent(JSON.stringify({ seq: 5, type: "token_rotated", message: "令牌已轮换", ts: "2027-01-02T12:04:00Z" }));

const counts = act.updateActivityCounts();
if (counts.all !== counts.experiment + counts.node + counts.export + counts.system) {
  throw new Error("category sum mismatch: " + JSON.stringify(counts));
}
if (counts.system !== 1 || counts.experiment !== 1 || counts.export !== 1 || counts.node !== 2) {
  throw new Error("unexpected category counts: " + JSON.stringify(counts));
}

const groups = act.groupActivityEvents(act.getItems());
const hbGroup = groups.find((g) => g.isHbFold);
if (!hbGroup || hbGroup.totalHits !== 7) throw new Error("expected folded heartbeat totalHits=7, got " + JSON.stringify(hbGroup));

act.setSearch("snap.tar.gz");
if (act.getFiltered().length !== 1) throw new Error("search filter failed");
process.stdout.write("OK");
"""
        out = _run_node_vm(script, [_WEB_UI / "app-activity.js"])
        self.assertEqual(out, "OK")

    def test_node_cards_and_services_helpers(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const cardsCode = fs.readFileSync(process.argv[2], "utf8");
const svcCode = fs.readFileSync(process.argv[3], "utf8");
const nodes = [
  { node_id: "bw-1", vendor: "hygon", arch: "x86_64", status: "online", card_count: 8, clock_skew_ms: 2.5, telemetry_summary: { hbm_peak_pct: 93 } },
  { node_id: "asc-1", vendor: "ascend", arch: "aarch64", status: "online", card_count: 8, clock_skew_ms: -1.1 },
];
const ctx = {
  console,
  esc: (v) => String(v == null ? "" : v),
  vendorLabel: (v) => v === "hygon" ? "海光" : (v === "ascend" ? "昇腾" : v),
  formatNumber: (v, d) => Number(v).toFixed(d === undefined ? 1 : d),
  formatSkew: (v) => v + " ms",
  formatFullTime: (v) => String(v || ""),
  formatRelative: () => "刚刚",
  formatDateTime: (v) => String(v || ""),
  iconSvg: (id) => "<svg>" + id + "</svg>",
  nodeBadge: (st) => "<span>" + st + "</span>",
  renderNodeCompactMetrics: () => "",
  renderNodeHbmHeatmapSvg: (n) => '<svg class="ib-hbm-heatmap" data-n="' + n.node_id + '"></svg>',
  ibEvaluateNodeHealth: (n) => n.node_id === "bw-1" ? { level: "danger", reasons: ["HBM >= 92%"], metrics: { hbTone: "ok" } } : { level: "ok", reasons: [], metrics: { hbTone: "ok" } },
  state: { selectedNode: "", nodeFilter: "all", nodes },
  ui: { nodesTbody: null, fleetSummary: null, nodeFilters: null, nodeEmpty: null },
  $: () => null,
  document: { querySelectorAll: () => [] },
  Set, Array, Object, Number, Math, String, Map,
  isAdmin: () => true,
};
vm.createContext(ctx);
vm.runInContext(cardsCode + "\n;globalThis.__nc={renderNodeCard,applyNodesRouteParams};", ctx);
vm.runInContext(svcCode + "\n;globalThis.__sv={buildServiceTopologyBadgesHtml,buildServiceLockHtml,buildServiceMemberLinksHtml};", ctx);

const cardHtml = ctx.__nc.renderNodeCard(nodes[0]);
if (cardHtml.includes('class="btn btn--primary btn--small" type="button" data-use-node=')) {
  throw new Error("node card CTA must not be solid btn--primary");
}
if (!cardHtml.includes("时钟偏差") || !cardHtml.includes("ib-hbm-heatmap")) {
  throw new Error("missing clock skew label or heatmap in node card");
}
ctx.__nc.applyNodesRouteParams({ filter: "alert", vendor: "hygon" });
if (ctx.state.nodeFilter !== "alert") throw new Error("applyNodesRouteParams failed");

const svc = {
  service_id: "svc-pd-1",
  lock_state: "exclusive",
  lock_holder: "exp-99",
  active_leases: [{ experiment_id: "exp-99" }],
  members: [
    { node_id: "bw-1", role: "prefill", physical_device_indices: [0, 1, 2, 3], parallelism: { tp_size: 4, dp_size: 2 } },
    { node_id: "bw-2", role: "decode", physical_device_indices: [4, 5, 6, 7] },
  ],
};
const topoBadges = ctx.__sv.buildServiceTopologyBadgesHtml(svc);
if (!topoBadges.includes("Prefill") || !topoBadges.includes("Decode") || !topoBadges.includes("TP4·DP2")) {
  throw new Error("missing topology badges: " + topoBadges);
}
const lockHtml = ctx.__sv.buildServiceLockHtml(svc);
if (!lockHtml.includes("data-svc-lock-jump") || !lockHtml.includes("整机锁 · exp-99")) {
  throw new Error("missing clickable lock badge: " + lockHtml);
}
const memHtml = ctx.__sv.buildServiceMemberLinksHtml(svc);
if (!memHtml.includes('data-svc-jump-node="bw-1"')) {
  throw new Error("missing clickable host link: " + memHtml);
}
process.stdout.write("OK");
"""
        out = _run_node_vm(script, [_WEB_UI / "app-node-cards.js", _WEB_UI / "app-services-helpers.js"])
        self.assertEqual(out, "OK")

    def test_topology_wave2_copy_and_container_gpu_helper(self) -> None:
        topo_src = (_WEB_UI / "app-topology.js").read_text(encoding="utf-8")
        self.assertNotIn("带入新建实验", topo_src)
        self.assertNotIn("已将拓扑入口带入新建实验", topo_src)
        self.assertIn("带入单次压测", topo_src)
        self.assertIn("renderTopoChangesHistogramSvg", topo_src)
        self.assertIn("data-topo-refresh-aging", topo_src)

        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console,
  esc: (v) => String(v == null ? "" : v),
  Array, Object, Number, Math, String, Set, Map,
};
vm.createContext(ctx);
vm.runInContext(code + "\n;globalThis.__th={renderContainerGpuSlotBar};", ctx);
const res = ctx.__th.renderContainerGpuSlotBar(
  { k8s_pod_name: "pod-a", allocated_devices: [] },
  [{ k8s_pod_name: "pod-a", pid: 1234, listen_ports: [30000], physical_device_indices: [0, 1, 2, 3] }],
  8
);
if (!res.pidPortHtml.includes("PID 1234") || !res.pidPortHtml.includes(":30000")) {
  throw new Error("missing pid/port: " + res.pidPortHtml);
}
if (!res.gpuHtml.includes("topo-gpu-mini-bar")) throw new Error("missing gpu slot bar: " + res.gpuHtml);
process.stdout.write("OK");
"""
        out = _run_node_vm(script, [_WEB_UI / "app-topology-helpers.js"])
        self.assertEqual(out, "OK")


if __name__ == "__main__":
    unittest.main()
