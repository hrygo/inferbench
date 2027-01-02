"""Wave 4 UX/UI automated tests for #offline unified workbench, 8D radar, waterfall, and air-gap isolation."""

from __future__ import annotations

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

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


class Wave4OfflineWorkbenchTests(unittest.TestCase):
    def test_packaging_loc_palette_and_dom_contracts(self) -> None:
        builder_src = _OFFLINE_BUILDER.read_text(encoding="utf-8")
        self.assertIn("inferbench/interfaces/web_ui/app-offline-visuals.js", builder_src)

        index_html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertLess(index_html.index("app-offline-visuals.js"), index_html.index("app-offline.js"))
        for marker in (
            'id="offline-airgap-banner"',
            'id="offline-diag-summary-slot"',
            'id="offline-batches-summary"',
            'data-offline-tab="export"',
            'data-offline-tab="import"',
            'data-offline-tab="history"',
            'data-offline-tab="compare"',
            'href="./styles.css?v=20261231r3"',
        ):
            self.assertIn(marker, index_html)

        for js in sorted(_WEB_UI.glob("app*.js")):
            loc = len(js.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(loc, 800, f"{js.name} exceeds 800 LOC ({loc})")

        banned_colors = re.compile(r"#(?:780037|9D174D|EC4899|F472B6|6366F1|7C3AED|8B5CF6|9333EA|A855F7|6D28D9)\b", re.IGNORECASE)
        forbidden_jargon = ("松耦合", "桥接层", "桥接视图", "单向只读采集", "理论研究库")
        for f in sorted(_WEB_UI.glob("app-offline*.js")):
            src = f.read_text(encoding="utf-8")
            self.assertIsNone(banned_colors.search(src), f"Forbidden color in {f.name}")
            self.assertNotIn("var(--indigo)", src, f"Forbidden --indigo in {f.name}")
            for ch in ("★", "☆", "✓", "✔", "✕", "✖", "⚡"):
                self.assertNotIn(ch, src, f"Forbidden decorative char '{ch}' in {f.name}")
            for word in forbidden_jargon:
                self.assertNotIn(word, src, f"Forbidden jargon '{word}' in {f.name}")

    def test_offline_visuals_node_vm_renderers(self) -> None:
        script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync(process.argv[2], "utf8");
const ctx = {
  console, Array, Object, Number, Math, String, Set, Map,
  iconSvg: (id) => '<svg><use href="#' + id + '"/></svg>',
};
vm.createContext(ctx);
vm.runInContext(code, ctx);
const ov = ctx.__offlineVisuals;

// Air-gap banner hidden online, shown offline
if (ov.renderAirGappedBannerHtml(false, null) !== "") throw new Error("online banner must be empty");
const ab = ov.renderAirGappedBannerHtml(true, { batch_id: "b1", bundle_label: "Slice-1" });
if (!ab.includes("离线只读模式") || !ab.includes("Slice-1") || !ab.includes("409")) throw new Error("bad airgap banner: " + ab);

// 6-gate hero + honest empty state
if (!ov.renderOfflineDiagHeroHtml(null, [], [], []).includes("导入或激活一个镜像切片")) throw new Error("missing empty hero");
const hero = ov.renderOfflineDiagHeroHtml(
  { batch_id: "b1", bundle_label: "S1", source_cluster_id: "c1", counts: { nodes: 2, services: 1 }, metrics_coverage: { total_instances: 2, ttft_any_count: 2 } },
  [{ hbm_pct_peak: 88, kv_cache_pct_peak: 60, retracted_delta: 0 }],
  [],
  []
);
for (const lbl of ["S0 探活", "HBM 水位", "KV 占用", "延迟覆盖", "退化增量", "脱敏验签"]) {
  if (!hero.includes(lbl)) throw new Error("missing gate " + lbl);
}
if (!hero.includes("88.0%") || !hero.includes("off-radar-svg")) throw new Error("missing metric or radar in hero");

// 8D radar: reference vs scored
const refRadar = ov.renderOfflineEightDimRadarSvg({}, null);
if (!refRadar.includes("未含 8D 题集分项")) throw new Error("missing honest empty radar caption");
const realRadar = ov.renderOfflineEightDimRadarSvg({ quality_radar: { general: 82, reasoning: 76, coding: 90, math: 71, long_context: 68, tool_call: 85, instruction: 88, zh_knowledge: 84 } }, null);
if (!realRadar.includes("off-radar-area") || !realRadar.includes("实测")) throw new Error("missing real radar polygon");

// Compare waterfall SVG
const wf = ov.renderMirrorCompareWaterfallSvg({
  topology: { clusters_delta: 1, instances_delta: 2, edges_delta: -1 },
  nodes: { metrics: [{ hbm_peak_avg_delta: 5.2, card_util_avg_delta: -3.1 }] },
  services: { metrics: [{ kv_cache_avg_delta: -4.0, cache_hit_avg_delta: 6.5, queue_depth_max_delta: 1 }] },
});
if (!wf.includes("off-waterfall-svg") || !wf.includes("关键指标差值瀑布图")) throw new Error("bad waterfall");

// Smart compat assistant suggests same-cluster pair
const compat = ov.renderSmartCompatAssistantHtml(
  { left: { source_cluster: "cl-a" }, right: { source_cluster: "cl-b" }, nodes: { metrics: [] }, services: { metrics: [] } },
  [
    { snapshot_id: "a1", display_name: "A1", source_cluster: "cl-a" },
    { snapshot_id: "a2", display_name: "A2", source_cluster: "cl-a" },
    { snapshot_id: "b1", display_name: "B1", source_cluster: "cl-b" },
  ]
);
if (!compat.includes('data-compat-pair-left="a1"') || !compat.includes('data-compat-pair-right="a2"')) {
  throw new Error("bad compat assistant: " + compat);
}

// Parallelism label prevents bogus 单卡 for multi-GPU / TP4
const tpLbl = ov.resolveOfflineParallelismLabel({ physical_device_indices: [0, 1, 2, 3], parallelism: { tp_size: 4 } }, { card_count: 8 });
if (tpLbl !== "GPU 0–3 · TP4") throw new Error("bad parallelism label: " + tpLbl);
const singleLbl = ov.resolveOfflineParallelismLabel({ physical_device_indices: [0], parallelism: { tp_size: 1 } }, { card_count: 1 });
if (singleLbl !== "GPU 0 · 单卡") throw new Error("bad single label: " + singleLbl);

// Batch storage summary
const bsum = ov.renderBatchStorageSummaryHtml([{ batch_id: "b1", is_active: true, size_bytes: 2048 }, { batch_id: "b2", is_active: false, size_bytes: 4096 }], { staged_token: "st1" });
if (!bsum.includes("共 <strong>2</strong> 个时间切片") || !bsum.includes("待提交暂存包")) throw new Error("bad batch summary: " + bsum);
process.stdout.write("OK");
"""
        self.assertEqual(_run_node_vm(script, [_WEB_UI / "app-offline-visuals.js"]), "OK")

    def test_offline_runtime_mode_returns_200_on_batches_and_409_on_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            token = "test-wave4-offline-tok"
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token=token,
                runtime_mode="offline",
                auto_start_fleet_observer=False,
                auto_start_study_gate_watcher=False,
            )
            app = create_control_fastapi_app(svc)
            client = TestClient(app)
            hdr = {"Authorization": f"Bearer {token}"}

            r_list = client.get("/v1/mirrors/batches", headers=hdr)
            self.assertEqual(r_list.status_code, 200)

            r_mut = client.get("/v1/system/upgrade-readiness", headers=hdr)
            self.assertEqual(r_mut.status_code, 409)
            self.assertIn("OFFLINE_MODE_UNSUPPORTED", r_mut.text)


if __name__ == "__main__":
    unittest.main()
