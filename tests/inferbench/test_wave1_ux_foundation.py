"""Offline unit & Node vm tests for Wave 1 UX/UI foundation and P0 fixes."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

from inferbench.adapters.storage.offline_snapshot_diff import compute_snapshot_diff
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.topology_service import TopologyService
from inferbench.domain.models import (
    ActorKind,
    Arch,
    Experiment,
    ExperimentStatus,
    GateVerdict,
    Lease,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeStatus,
    Run,
    StageSpec,
    Vendor,
)
from inferbench.interfaces.control_api.events import EventHub
from inferbench.interfaces.control_api.service import ControlPlaneService

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_UI = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _make_node(node_id: str, status: NodeStatus = NodeStatus.ONLINE) -> Node:
    return Node(
        node_id=node_id,
        hostname=f"{node_id}.example.invalid",
        host_ip="203.0.113.10",
        agent_port=8810,
        status=status,
        vendor=Vendor.HYGON,
        arch=Arch.X86_64,
        card_count=8,
        last_seen_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


class TestWave1BackendTruth(unittest.TestCase):
    def test_topology_summary_reports_aging_and_fresh_counts(self) -> None:
        now = datetime.now(timezone.utc)
        fresh_ts = (now - timedelta(seconds=20)).isoformat(timespec="seconds")
        aging_ts = (now - timedelta(seconds=150)).isoformat(timespec="seconds")
        stale_ts = (now - timedelta(seconds=600)).isoformat(timespec="seconds")

        repo = MagicMock()
        repo.list_nodes.return_value = [
            _make_node("n-fresh"),
            _make_node("n-aging"),
            _make_node("n-stale"),
            _make_node("n-off", NodeStatus.OFFLINE),
        ]
        repo.list_node_topologies.return_value = [
            {"node_id": "n-fresh", "received_at": fresh_ts, "revision_no": 1, "fingerprint": "f1", "snapshot": {"node_id": "n-fresh", "collected_at": fresh_ts}},
            {"node_id": "n-aging", "received_at": aging_ts, "revision_no": 1, "fingerprint": "f2", "snapshot": {"node_id": "n-aging", "collected_at": aging_ts}},
            {"node_id": "n-stale", "received_at": stale_ts, "revision_no": 1, "fingerprint": "f3", "snapshot": {"node_id": "n-stale", "collected_at": stale_ts}},
        ]
        repo.list_topology_change_events.return_value = []

        graph = TopologyService(repo).build_global_topology()
        summary = graph["summary"]
        self.assertEqual(summary["fresh_node_count"], 1)
        self.assertEqual(summary["aging_node_count"], 1)
        self.assertEqual(summary["stale_node_count"], 2)

        by_id = {n["node_id"]: n for n in graph["nodes"]}
        self.assertEqual(by_id["n-fresh"]["health"], "healthy")
        self.assertEqual(by_id["n-aging"]["health"], "warn")
        self.assertEqual(by_id["n-stale"]["health"], "degraded")
        self.assertEqual(by_id["n-off"]["health"], "offline")

    def test_event_hub_coalesces_heartbeats_without_starving_alerts(self) -> None:
        hub = EventHub(maxlen=500)
        for i in range(5):
            hub.publish({"type": "experiment_failed", "experiment_id": f"EXP-{i}"})
        for i in range(150):
            hub.publish({"type": "node_heartbeat", "node_id": f"node-{i % 2}"})

        events = hub.since(after_seq=0, limit=20)
        exp_events = [e for e in events if e["type"] == "experiment_failed"]
        hb_events = [e for e in events if e["type"] == "node_heartbeat"]
        self.assertEqual(len(exp_events), 5)
        self.assertEqual(len(hb_events), 2)
        self.assertEqual(sum(e["coalesced_count"] for e in hb_events), 150)

    def test_run_summary_stage_fail_forces_overall_fail_unless_ignored(self) -> None:
        stage_spec = StageSpec(
            seq_no=1,
            stage_name="s1",
            node_id="n1",
            profile="baseline",
            target_urls=("http://127.0.0.1:8000/v1",),
            model="m1",
            concurrency=1,
            num_requests=1,
        )
        summary_fail = AutonomousRunUseCase._build_run_summary(
            aborted=False,
            overall_ok=True,
            stage_summaries=[{"gate_verdict": GateVerdict.FAIL.value}],
            primary_stage=stage_spec,
            ignore_acceptance_criteria=False,
        )
        self.assertEqual(summary_fail["overall_verdict"], "FAIL")
        self.assertFalse(summary_fail["ignore_acceptance_criteria"])

        summary_ignored = AutonomousRunUseCase._build_run_summary(
            aborted=False,
            overall_ok=True,
            stage_summaries=[{"gate_verdict": GateVerdict.FAIL.value}],
            primary_stage=stage_spec,
            ignore_acceptance_criteria=True,
        )
        self.assertEqual(summary_ignored["overall_verdict"], "WARN")
        self.assertTrue(summary_ignored["ignore_acceptance_criteria"])

    def test_control_plane_service_annotations_and_verdict_consistency(self) -> None:
        now = datetime.now(timezone.utc)
        fresh_ts = (now - timedelta(seconds=15)).isoformat(timespec="seconds")
        aging_ts = (now - timedelta(seconds=150)).isoformat(timespec="seconds")
        exp_ts = (now + timedelta(minutes=10)).isoformat(timespec="seconds")

        n_fresh = _make_node("n-fresh")
        n_aging = _make_node("n-aging")

        svc = object.__new__(ControlPlaneService)
        svc.telemetry_store = MagicMock()
        svc.telemetry_store.list_node_snapshots.return_value = []
        svc.repo = MagicMock()
        svc.repo.list_node_topologies.return_value = [
            {"node_id": "n-fresh", "received_at": fresh_ts, "snapshot": {"node_id": "n-fresh"}},
            {"node_id": "n-aging", "received_at": aging_ts, "snapshot": {"node_id": "n-aging"}},
        ]
        svc.repo.get_lease.side_effect = lambda nid: (
            Lease(node_id="n-fresh", holder="h1", run_id="r1", idempotency_key="idem-1", acquired_at=fresh_ts, expires_at=exp_ts, experiment_id="e1", owner_name="alice")
            if nid == "n-fresh"
            else None
        )
        svc.repo.list_plan_targets.return_value = []
        svc.service_repo = MagicMock()
        svc.service_repo.list_lease_scopes_for_node.return_value = []
        svc.fleet = MagicMock()
        svc.fleet.list_nodes.return_value = [n_fresh, n_aging]
        svc.fleet_observer = MagicMock()

        nodes_out = svc.list_nodes()
        by_nid = {n["node_id"]: n for n in nodes_out}
        self.assertEqual(by_nid["n-fresh"]["freshness"], "fresh")
        self.assertEqual(by_nid["n-fresh"]["health"], "healthy")
        self.assertEqual(by_nid["n-fresh"]["lock_state"], "exclusive")
        self.assertEqual(by_nid["n-fresh"]["lock_holder"], "alice")
        self.assertEqual(by_nid["n-aging"]["freshness"], "aging")
        self.assertEqual(by_nid["n-aging"]["health"], "warn")
        self.assertEqual(by_nid["n-aging"]["lock_state"], "idle")

        svc.service_registry = MagicMock()
        svc.service_registry.list_services.return_value = [
            {"service_id": "s1", "status": "active", "members": [{"node_id": "n-fresh"}, {"node_id": "n-aging"}], "lock_state": "exclusive", "lock_holder": "alice"},
        ]
        svcs_out = svc.list_services()
        self.assertEqual(svcs_out[0]["freshness"], "aging")
        self.assertEqual(svcs_out[0]["health"], "warn")
        self.assertEqual(svcs_out[0]["lock_state"], "exclusive")

        exp = Experiment(
            experiment_id="e-fail",
            name="fail-gate-exp",
            status=ExperimentStatus.COMPLETED,
            created_by=ActorKind.HUMAN,
            created_at=fresh_ts,
        )
        run = Run(
            run_id="r-fail",
            experiment_id="e-fail",
            plan_id="p-1",
            idempotency_key="idem-r1",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            status=ExperimentStatus.COMPLETED,
            started_at=fresh_ts,
            ended_at=fresh_ts,
            summary={"overall_verdict": "WARN", "stages": [{"stage_name": "s1", "gate_verdict": "FAIL"}]},
        )
        svc.repo.list_experiments.return_value = [exp]
        svc.repo.list_runs.return_value = [run]
        svc.repo.get_latest_plan.return_value = None
        exps_out = svc.list_experiments()
        self.assertEqual(exps_out[0]["overall_verdict"], "FAIL")


class TestWave1FrontendHygieneAndContracts(unittest.TestCase):
    def test_index_has_math_backdrop_and_cmdk_and_pause_css(self) -> None:
        html = (WEB_UI / "index.html").read_text(encoding="utf-8")
        css = (WEB_UI / "styles.css").read_text(encoding="utf-8")
        tokens = (WEB_UI / "tokens.css").read_text(encoding="utf-8")

        self.assertIn("panel-math", html)
        self.assertIn('id="btn-open-cmdk"', html)
        self.assertIn('id="cmd-palette-dialog"', html)
        self.assertIn('id="view-handoff-bar"', html)
        self.assertIn("app-command-palette.js", html)

        # Ensure zero duplicate symbol IDs in sprite
        syms = re.findall(r'<symbol\s+id="([^"]+)"', html)
        self.assertEqual(len(syms), len(set(syms)))
        self.assertGreaterEqual(len(syms), 168)
        for required_sym in ("ic-nav-best-practices", "ic-plat-hygon", "ic-plat-ascend", "ic-bolt-clean", "ic-command"):
            self.assertIn(required_sym, syms)

        self.assertIn('html[data-page-hidden="1"] .math-twinkle', css)
        self.assertIn("animation-play-state: paused !important;", css)
        self.assertIn("prefers-reduced-motion: reduce", css)
        self.assertIn("Deprecated", tokens)
        self.assertIn("--platform-hygon", tokens)
        self.assertIn("--platform-ascend", tokens)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_p0_4_no_unauthenticated_prefetch_or_false_auth_expired(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
let fetchCalls = 0;
let authExpiredEvents = 0;
const fakeWindow = {
  sessionStorage: { getItem: () => "", setItem: () => {}, removeItem: () => {} },
  dispatchEvent: (ev) => { if (ev && ev.type === "inferbench:auth-expired") authExpiredEvents += 1; },
};
const ctx = {
  console, Map, Set, Array, Object, String, Number, Boolean, Promise, URL, CustomEvent: class { constructor(t) { this.type = t; } },
  window: fakeWindow,
  document: { querySelectorAll: () => [], getElementById: () => ({ innerHTML: "", dataset: {}, addEventListener: () => {} }) },
  $: () => ({ innerHTML: "", dataset: {}, addEventListener: () => {} }),
  fetch: async () => { fetchCalls += 1; return { ok: false, status: 401, text: async () => "unauth", headers: { get: () => "" } }; },
  setCurrentPrincipal: () => {},
  errorText: () => "",
  InferBenchStageDisplay: undefined,
};
vm.createContext(ctx);
for (const p of process.argv.slice(2)) {
  vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
}
(async () => {
  await ctx.InferBenchStudyScoring.ensurePresetsLoaded();
  await ctx.loadRecentLocalExportsForStage();
  if (fetchCalls !== 0) throw new Error("expected 0 prefetch calls when logged out, got " + fetchCalls);
  try { await ctx.fetchJson("/v1/scoring-presets"); } catch (_) {}
  if (authExpiredEvents !== 0) throw new Error("expected 0 auth-expired events without token, got " + authExpiredEvents);
  process.stdout.write("OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "p0_4.js"
            script.write_text(harness, encoding="utf-8")
            res = subprocess.run(
                [
                    "node",
                    str(script),
                    str(WEB_UI / "app-core.js"),
                    str(WEB_UI / "app-studies-scoring.js"),
                    str(WEB_UI / "app-offline-studies.js"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_p0_3_offline_compare_renders_native_diff_and_compat_assistant(self) -> None:
        same_diff = compute_snapshot_diff(
            left_meta={"snapshot_id": "s1", "display_name": "批A", "source_cluster": "c1", "data_min_ts_ns": 1700000000_000_000_000, "data_max_ts_ns": 1700003600_000_000_000},
            right_meta={"snapshot_id": "s2", "display_name": "批B", "source_cluster": "c1", "data_min_ts_ns": 1700003600_000_000_000, "data_max_ts_ns": 1700007200_000_000_000},
            left_nodes=[{"node_id": "n1", "status": "online", "card_count": 8}],
            right_nodes=[{"node_id": "n1", "status": "online", "card_count": 8}, {"node_id": "n2", "status": "online", "card_count": 8}],
            left_services=[],
            right_services=[],
            left_topo={"clusters": [{}], "edges": [], "instances": [{}]},
            right_topo={"clusters": [{}], "edges": [{}], "instances": [{}, {}]},
            left_node_stats={"n1": {"hbm_peak_avg": 50.0, "card_util_avg": 40.0, "kv_cache_avg": 20.0}},
            right_node_stats={"n1": {"hbm_peak_avg": 62.5, "card_util_avg": 55.0, "kv_cache_avg": 30.0}},
            left_svc_stats={},
            right_svc_stats={},
        )
        cross_diff = compute_snapshot_diff(
            left_meta={"snapshot_id": "s1", "display_name": "海光批", "source_cluster": "hygon-a"},
            right_meta={"snapshot_id": "s3", "display_name": "昇腾批", "source_cluster": "ascend-b"},
            left_nodes=[], right_nodes=[], left_services=[], right_services=[],
            left_topo={}, right_topo={}, left_node_stats={}, right_node_stats={}, left_svc_stats={}, right_svc_stats={},
        )
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const sameData = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const crossData = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const ctx = { console, Math, Number, String, Array, Object, Set, Date, JSON, document: { querySelector: () => null }, $: () => null, state: {} };
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + "\n;globalThis.__diff = _renderMirrorDiffHtml;", ctx);
const htmlSame = ctx.__diff(sameData);
if (!htmlSame.includes("批A") || !htmlSame.includes("批B") || !htmlSame.includes("12.5") || htmlSame.includes("基准 (A)：<span class=\"off-code-chip\">—</span>")) {
  throw new Error("unexpected same diff html: " + htmlSame.slice(0, 800));
}
const htmlCross = ctx.__diff(crossData);
if (!htmlCross.includes("ib-compat-assistant") || !htmlCross.includes("来源集群不一致")) {
  throw new Error("expected compat assistant on cross-cluster diff: " + htmlCross.slice(0, 800));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "p0_3.js"
            f_same = Path(td) / "same.json"
            f_cross = Path(td) / "cross.json"
            script.write_text(harness, encoding="utf-8")
            f_same.write_text(json.dumps(same_diff, ensure_ascii=False), encoding="utf-8")
            f_cross.write_text(json.dumps(cross_diff, ensure_ascii=False), encoding="utf-8")
            res = subprocess.run(["node", str(script), str(WEB_UI / "app-offline-readonly.js"), str(f_same), str(f_cross)], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_p0_2_study_locked_winner_hides_buttons_and_resolves_verdict(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const ctx = {
  console, Array, Object, String, Number, Boolean, Math, Set, Map,
  escapeHtml: (v) => String(v == null ? "" : v),
  iconSvg: () => "",
  InferBenchStageDisplay: undefined,
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8") + "\n" + fs.readFileSync(process.argv[3], "utf8"), ctx);
const r = ctx.InferBenchStudyRender;
const study = {
  study_id: "st-1",
  status: "COMPLETED",
  winner_arm_ids: ["arm-a"],
  tracks: [{ name: "exploration", winner_arm_id: "arm-a", waves: [{ wave_no: 1, arms: [{ arm_id: "arm-a", label: "Arm A", status: "COMPLETED" }] }] }],
};
const card = {
  final_verdict: "INCONCLUSIVE",
  ci_status: "not_available",
  baseline_arm_id: "arm-a",
  rows: [{ arm_id: "arm-a", label: "Arm A", role: "control", verdict: "PASS_GREEN", metrics: { goodput_tok_s_per_gpu: 100 } }],
};
const cta = r.renderStudyCtaBarHtml(study, true);
if (cta.includes("data-study-modal=\"select-winner\"") || !cta.includes("已锁定胜出方案")) {
  throw new Error("locked study CTA should not allow re-selecting winner: " + cta);
}
const tracks = r.renderStudyTracksHtml(study, [], true);
if (tracks.includes("选为胜者") || tracks.includes("选定胜出方案")) {
  throw new Error("locked study tracks should hide winner buttons: " + tracks);
}
const sc = r.renderStudyScorecardHtml(card, { study });
if (!sc.includes("综合裁决：已锁定胜出方案") || sc.includes("结论未决") || sc.includes("待判定")) {
  throw new Error("locked study scorecard verdict mismatch: " + sc);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "p0_2.js"
            script.write_text(harness, encoding="utf-8")
            res = subprocess.run(
                ["node", str(script), str(WEB_UI / "app-studies-helpers.js"), str(WEB_UI / "app-studies-render.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required")
    def test_command_palette_hash_route_and_filter(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const resultsEl = { innerHTML: "" };
const ctx = {
  console, Array, Object, String, Number, Boolean, URLSearchParams,
  VIEW_META: { overview: { title: "总览" }, compose: { title: "单次压测" }, nodes: { title: "算力节点" } },
  state: { connected: true, health: { runtime_mode: "online" }, nodes: [{ node_id: "bw1100-n1", vendor: "hygon", arch: "x86_64", status: "online", health: "healthy" }], experiments: [] },
  $: (id) => (id === "cmdk-results" ? resultsEl : null),
  escapeHtml: (v) => String(v == null ? "" : v),
};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const cp = ctx.__commandPalette;
const parsed = cp.parseHashRoute("#compose?from=best-practices&model_id=qwen4");
if (parsed.view !== "compose" || parsed.params.from !== "best-practices" || parsed.params.model_id !== "qwen4") {
  throw new Error("unexpected parseHashRoute: " + JSON.stringify(parsed));
}
cp.renderResults("bw1100-n1");
if (!resultsEl.innerHTML.includes("bw1100-n1")) throw new Error("expected node hit");
cp.renderResults("zzzz-no-hit-999");
if (!resultsEl.innerHTML.includes("btn-cmdk-reset")) throw new Error("expected empty recovery button");
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "cmdk.js"
            script.write_text(harness, encoding="utf-8")
            res = subprocess.run(["node", str(script), str(WEB_UI / "app-command-palette.js")], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        self.assertEqual(res.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
