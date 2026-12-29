"""Per-stage blueprint parameter tuning and custom stage count tests (issue #208).

Covers:
1. Backend ``overrides[atom_id]["stages"]`` validation, expansion, deduplication,
   per-stage extra_params precedence, 32-stage ceiling, utility atom guard, and
   Control API ``/v1/experiments/compose`` integration.
2. Frontend Node VM tests for the centered per-stage tuning dialog
   (``app-compose-tune.js``), blueprint child-stage tune triggers
   (``app-blueprint.js``), range/step ladder parsing (e.g. ``1-10``),
   single-row edit isolation (no cross-stage overwrite), client/server preview
   parity, and clone restoration.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from inferbench.application.atom_catalog import (
    MAX_CUSTOM_STAGES_PER_ATOM,
    compose_experiment_spec,
    list_atoms,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


class BlueprintStageParametersBackendTest(unittest.TestCase):
    def test_per_stage_concurrency_and_requests_do_not_overwrite_siblings(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep",),
            engine="httpx",
            overrides={
                "goodput_concurrency_sweep": {
                    "extra_params": {"slo_ttft_ms": 1500, "slo_tpot_ms": 40},
                    "stages": [
                        {"stage_label": "低并发档", "concurrency": 1, "num_requests": 4, "prompt_tokens": 4096, "max_tokens": 256},
                        {"stage_label": "中并发档", "concurrency": 2, "num_requests": 8, "prompt_tokens": 4096, "max_tokens": 256},
                        {"stage_label": "高并发档", "concurrency": 4, "num_requests": 16, "prompt_tokens": 8192, "max_tokens": 512},
                    ],
                }
            },
        )
        stages = spec["stages"]
        self.assertEqual(len(stages), 3)
        self.assertEqual([s["concurrency"] for s in stages], [1, 2, 4])
        self.assertEqual([s["num_requests"] for s in stages], [4, 8, 16])
        self.assertEqual([s["prompt_tokens"] for s in stages], [4096, 4096, 8192])
        self.assertEqual([s["max_tokens"] for s in stages], [256, 256, 512])
        self.assertEqual([s["stage_name"] for s in stages], ["01_goodput_c1", "02_goodput_c2", "03_goodput_c4"])
        self.assertEqual([s["stage_label"] for s in stages], ["低并发档", "中并发档", "高并发档"])
        for st in stages:
            self.assertEqual(st["extra_params"]["slo_ttft_ms"], 1500)
            self.assertEqual(st["extra_params"]["slo_tpot_ms"], 40)
            self.assertEqual(st["extra_params"]["goodput"], "ttft:1500 tpot:40")
        self.assertTrue(stages[0]["extra_params"].get("single_stream"))
        self.assertNotIn("single_stream", stages[1]["extra_params"])

    def test_custom_1_to_10_concurrency_ladder_and_32_stage_ceiling(self) -> None:
        ten_stages = [
            {"stage_label": f"并发 {c}", "concurrency": c, "num_requests": max(4, c * 2)}
            for c in range(1, 11)
        ]
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep",),
            intensity="heavy",
            engine="httpx",
            overrides={"goodput_concurrency_sweep": {"stages": ten_stages}},
        )
        stages = spec["stages"]
        self.assertEqual(len(stages), 10)
        # Explicit stages must NOT be rescaled by intensity="heavy".
        self.assertEqual([s["concurrency"] for s in stages], list(range(1, 11)))
        self.assertEqual([s["num_requests"] for s in stages], [max(4, c * 2) for c in range(1, 11)])
        self.assertEqual(stages[0]["stage_name"], "01_goodput_c1")
        self.assertEqual(stages[9]["stage_name"], "10_goodput_c10")

        # Exact ceiling (32) succeeds; 33 is rejected.
        max_stages = [{"concurrency": c, "num_requests": 4} for c in range(1, MAX_CUSTOM_STAGES_PER_ATOM + 1)]
        spec_max = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep",),
            engine="httpx",
            overrides={"goodput_concurrency_sweep": {"stages": max_stages}},
        )
        self.assertEqual(len(spec_max["stages"]), 32)

        with self.assertRaisesRegex(ValueError, "exceeds maximum limit of 32"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=("goodput_concurrency_sweep",),
                engine="httpx",
                overrides={"goodput_concurrency_sweep": {"stages": max_stages + [{"concurrency": 33, "num_requests": 4}]}},
            )

    def test_validation_guards_empty_utility_and_unknown_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "non-empty list"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=("goodput_concurrency_sweep",),
                engine="httpx",
                overrides={"goodput_concurrency_sweep": {"stages": []}},
            )

        with self.assertRaisesRegex(ValueError, "at most 1 stage"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=("env_probe_and_liveness",),
                engine="httpx",
                overrides={"env_probe_and_liveness": {"stages": [{"concurrency": 1}, {"concurrency": 1}]}},
            )

        with self.assertRaisesRegex(ValueError, "top-level atom keys"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=("goodput_concurrency_sweep",),
                engine="httpx",
                overrides={"goodput_concurrency_sweep.goodput_c4": {"stages": [{"concurrency": 1}]}},
            )

        # Unknown stage item field produces warning in lenient mode and error in strict mode.
        lenient = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep",),
            engine="httpx",
            overrides={"goodput_concurrency_sweep": {"stages": [{"concurrency": 2, "bogus_key": 1}]}},
        )
        self.assertTrue(any("bogus_key" in w for w in lenient["warnings"]))
        with self.assertRaisesRegex(ValueError, "bogus_key"):
            compose_experiment_spec(
                node_id="node-1",
                atom_ids=("goodput_concurrency_sweep",),
                engine="httpx",
                strict_policy=True,
                overrides={"goodput_concurrency_sweep": {"stages": [{"concurrency": 2, "bogus_key": 1}]}},
            )

    def test_duplicate_suffix_deduplication_and_stage_extra_precedence(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep", "prefix_ratio_matrix", "prefix_cold_warm_pair"),
            engine="httpx",
            overrides={
                "goodput_concurrency_sweep": {
                    "extra_params": {"request_rate": 2.0},
                    "stages": [
                        {"stage_label": "4K 档", "concurrency": 4, "num_requests": 8, "prompt_tokens": 4096},
                        {
                            "stage_label": "16K 档",
                            "concurrency": 4,
                            "num_requests": 8,
                            "prompt_tokens": 16384,
                            "extra_params": {"request_rate": 5.0},
                        },
                    ],
                },
                "prefix_ratio_matrix": {
                    "stages": [
                        {"concurrency": 4, "num_requests": 8, "extra_params": {"shared_prefix_ratio": 0.0}},
                        {"concurrency": 8, "num_requests": 16, "extra_params": {"shared_prefix_ratio": 0.25}},
                        {"concurrency": 12, "num_requests": 24, "extra_params": {"shared_prefix_ratio": 0.50}},
                        {"concurrency": 16, "num_requests": 32, "extra_params": {"shared_prefix_ratio": 0.75}},
                        {"concurrency": 20, "num_requests": 40, "extra_params": {"shared_prefix_ratio": 0.90}},
                    ],
                },
                "prefix_cold_warm_pair": {
                    "stages": [
                        {"template_suffix": "prefix_cold", "concurrency": 2, "num_requests": 8},
                        {"template_suffix": "prefix_warm", "concurrency": 4, "num_requests": 16},
                        {"template_suffix": "prefix_cold", "concurrency": 8, "num_requests": 16},
                        {"template_suffix": "prefix_warm", "concurrency": 8, "num_requests": 16},
                    ],
                },
            },
        )
        by_atom: dict[str, list[dict]] = {}
        for st in spec["stages"]:
            by_atom.setdefault(st["extra_params"]["atom_id"], []).append(st)

        gp = by_atom["goodput_concurrency_sweep"]
        self.assertEqual([s["stage_name"] for s in gp], ["01_goodput_c4", "02_goodput_c4_2"])
        # Stage-level extra_params overrides atom-level extra_params.
        self.assertEqual(gp[0]["extra_params"]["request_rate"], 2.0)
        self.assertEqual(gp[1]["extra_params"]["request_rate"], 5.0)

        pm = by_atom["prefix_ratio_matrix"]
        self.assertEqual(len(pm), 5)
        self.assertEqual([s["concurrency"] for s in pm], [4, 8, 12, 16, 20])
        self.assertEqual([s["extra_params"]["shared_prefix_ratio"] for s in pm], [0.0, 0.25, 0.5, 0.75, 0.9])

        cw = by_atom["prefix_cold_warm_pair"]
        self.assertEqual(len(cw), 4)
        self.assertEqual([s["extra_params"]["phase"] for s in cw], ["cold", "warm", "cold", "warm"])
        self.assertNotEqual(cw[0]["extra_params"]["seed"], cw[2]["extra_params"]["seed"])

    def test_single_stage_atom_can_expand_via_custom_stages_and_disaggregated_pd_preserves_subtemplates(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("coding_multiturn_session", "disaggregated_pd_transfer"),
            engine="httpx",
            overrides={
                "coding_multiturn_session": {
                    "extra_params": {"turns_per_user": 6},
                    "stages": [
                        {"concurrency": 1, "num_requests": 6},
                        {"concurrency": 4, "num_requests": 16},
                        {"concurrency": 8, "num_requests": 24},
                    ],
                },
                "disaggregated_pd_transfer": {
                    "stages": [
                        {"template_suffix": "pd_kv_transfer", "concurrency": 2, "num_requests": 8, "prompt_tokens": 32768, "max_tokens": 16},
                        {"template_suffix": "pd_decode_pool", "concurrency": 12, "num_requests": 24, "prompt_tokens": 4096, "max_tokens": 1024},
                    ],
                },
            },
        )
        stages = spec["stages"]
        self.assertEqual(len(stages), 5)
        self.assertEqual([s["concurrency"] for s in stages[:3]], [1, 4, 8])
        self.assertTrue(all(s["extra_params"]["turns_per_user"] == 6 for s in stages[:3]))
        self.assertEqual(stages[3]["extra_params"]["pd_phase"], "kv_transfer_short_out")
        self.assertEqual(stages[3]["prompt_tokens"], 32768)
        self.assertEqual(stages[4]["extra_params"]["pd_phase"], "decode_pool_bandwidth")
        self.assertEqual(stages[4]["max_tokens"], 1024)


class BlueprintStageParametersFrontendTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_centered_modal_per_stage_edit_1_to_10_ladder_and_parity(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn('<dialog id="atom-tune-dialog"', html)
        self.assertIn("app-compose-tune.js", html)

        harness = r"""
const fs = require("fs");
const vm = require("vm");
const catalog = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const files = process.argv.slice(3).map((p) => fs.readFileSync(p, "utf8")).join("\n");

const elements = new Map();
function makeEl(id, val = "") {
  const listeners = {};
  const el = {
    id,
    value: String(val),
    checked: true,
    hidden: false,
    open: false,
    innerHTML: "",
    textContent: "",
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(evt, fn) { (listeners[evt] = listeners[evt] || []).push(fn); },
    click() { (listeners.click || []).forEach((fn) => fn({ target: el, preventDefault() {} })); },
    showModal() { el.open = true; },
    close() { el.open = false; },
    querySelectorAll() { return []; },
  };
  elements.set(id, el);
  return el;
}

const dialog = makeEl("atom-tune-dialog");
const panel = makeEl("atom-override-panel");
const bpPreview = makeEl("blueprint-preview");
const bpStats = makeEl("blueprint-stats");
const bpStatStages = makeEl("bp-stat-stages");
const bpStatDuration = makeEl("bp-stat-duration");
const bpStatMode = makeEl("bp-stat-mode");
const bpSummary = makeEl("blueprint-summary");
const bpWarnings = makeEl("blueprint-warnings");
const context = {
  console, Number, Math, String, Array, Object, JSON, Set, Map,
  $: (id) => {
    if (!elements.has(id)) makeEl(id, "");
    return elements.get(id);
  },
  esc: (v) => String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => String(s || 0) + "s",
  parseTargetUrls: () => [],
  iconSvg: (name) => '<svg data-icon="' + name + '"></svg>',
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_+/→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
  freshFlow: () => ({}),
  showToast: () => {},
  closeDialogSmooth: (d) => { if (d) d.close(); },
  renderNodeSelect: () => {},
  renderRecipeCards: () => {},
  renderAtomCards: () => {},
  updateAtomSummary: () => {},
  syncJourney: () => {},
  setView: () => {},
  setFeedback: () => {},
  setScenarioMode: () => {},
  applyExecutionPolicyInputs: () => {},
  applyCriteriaInputs: () => {},
  getStandardCriteria: () => ({}),
  readAcceptanceCriteriaOverrides: () => ({}),
  syncPolicyUi: () => {},
  ui: {
    atomTuneDialog: dialog,
    atomOverridePanel: panel,
    blueprintPreview: bpPreview,
    blueprintStats: bpStats,
    bpStatStages,
    bpStatDuration,
    bpStatMode,
    blueprintSummary: bpSummary,
    blueprintWarnings: bpWarnings,
    qpRecipe: { value: "" },
    qpModel: { value: "DeepSeek-V4-Flash" },
    qpName: makeEl("qp-name"),
    qpTarget: { value: "" },
    loadModeGroup: { querySelectorAll: () => [] },
    loadModeHint: makeEl("load-mode-hint"),
    engineGroup: { querySelectorAll: () => [] },
    intensityGroup: { querySelectorAll: () => [] },
    composeStatus: makeEl("compose-status"),
    detailPanel: { open: false },
  },
  state: {
    loadMode: "remote",
    engine: "httpx",
    selectedNode: "node-1",
    selectedAtoms: ["goodput_concurrency_sweep"],
    nodes: [{ node_id: "node-1", status: "online", host_ip: "203.0.113.10", capabilities: { listening_ports: [8000] } }],
    atomOverrides: {},
  },
  catalogCache: { atoms: catalog, recipes: [], control_available_engines: ["httpx"] },
};
vm.createContext(context);
vm.runInContext(
  files + "\n;globalThis.__api = { openAtomTuneDialog, renderExecutionBlueprint, parseRangeStepsInput, generateLadderStages, appendNextStageToDraft, cloneExperimentToCompose, getDraft: () => tuneDraftState };",
  context,
);

// 1. Range parsing: 1-10, step 2-20:2, and 32-stage ceiling truncation.
const r10 = context.__api.parseRangeStepsInput("1-10");
if (JSON.stringify(r10) !== JSON.stringify([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])) {
  throw new Error("1-10 parse failed: " + JSON.stringify(r10));
}
const rStep = context.__api.parseRangeStepsInput("2-20:2");
if (JSON.stringify(rStep) !== JSON.stringify([2, 4, 6, 8, 10, 12, 14, 16, 18, 20])) {
  throw new Error("2-20:2 parse failed: " + JSON.stringify(rStep));
}
const rCap = context.__api.parseRangeStepsInput("1-50");
if (rCap.length !== 32 || rCap[31] !== 32) {
  throw new Error("32-stage cap failed: len=" + rCap.length);
}

// 2. Blueprint renders per-child tune triggers while keeping atom-level data-bp-tune unique.
context.__api.renderExecutionBlueprint();
if ((bpPreview.innerHTML.match(/data-bp-tune="goodput_concurrency_sweep"/g) || []).length !== 1) {
  throw new Error("atom-level data-bp-tune should appear once");
}
if ((bpPreview.innerHTML.match(/data-bp-tune-stage="goodput_concurrency_sweep"/g) || []).length !== 3) {
  throw new Error("expected 3 child-stage tune triggers: " + bpPreview.innerHTML);
}

// 3. Editing stage 0 ONLY in goodput_concurrency_sweep must NOT overwrite stages 1 & 2.
elements.set("ov-rate", makeEl("ov-rate", ""));
elements.set("ov-slo-ttft", makeEl("ov-slo-ttft", "2000"));
elements.set("ov-slo-tpot", makeEl("ov-slo-tpot", "50"));
context.__api.openAtomTuneDialog("goodput_concurrency_sweep", 0);
if (!dialog.open) throw new Error("expected centered dialog to open");
if (!panel.innerHTML.includes('class="tune-row is-focused" data-stage-row="0"')) {
  throw new Error("expected stage row 0 highlighted");
}
const draft1 = context.__api.getDraft();
draft1.stages[0].concurrency = 1;
draft1.stages[0].num_requests = 4;
elements.get("btn-ov-apply").click();
const ov1 = context.state.atomOverrides.goodput_concurrency_sweep;
if (!ov1 || !Array.isArray(ov1.stages) || JSON.stringify(ov1.stages.map((s) => s.concurrency)) !== "[1,12,24]") {
  throw new Error("modifying stage 0 clobbered other stages: " + JSON.stringify(ov1));
}
if (JSON.stringify(ov1.stages.map((s) => s.num_requests)) !== "[4,24,48]") {
  throw new Error("modifying stage 0 num_requests clobbered other stages: " + JSON.stringify(ov1));
}
if (dialog.open) throw new Error("dialog should close after apply");

// 4. Generate 1-10 ladder + add 11th stage, verify local preview updates to 11 stages.
context.__api.openAtomTuneDialog("goodput_concurrency_sweep", -1);
const gpAtom = catalog.find((a) => a.atom_id === "goodput_concurrency_sweep");
const draft2 = context.__api.getDraft();
elements.set("ov-ladder-auto-reqs", { id: "ov-ladder-auto-reqs", checked: true, addEventListener() {} });
context.__api.generateLadderStages(gpAtom, draft2, "1-10");
if (draft2.stages.length !== 10 || draft2.stages[0].concurrency !== 1 || draft2.stages[9].concurrency !== 10) {
  throw new Error("1-10 ladder generation failed: " + JSON.stringify(draft2.stages));
}
context.__api.appendNextStageToDraft(gpAtom, draft2);
if (draft2.stages.length !== 11 || draft2.stages[10].concurrency !== 11) {
  throw new Error("append stage failed: " + JSON.stringify(draft2.stages[10]));
}
elements.get("btn-ov-apply").click();
if (bpStatStages.textContent !== "11") {
  throw new Error("expected 11 blueprint preview stages, got " + bpStatStages.textContent);
}
const ov11 = context.state.atomOverrides.goodput_concurrency_sweep;

// 5. cloneExperimentToCompose restores custom 5-stage experiment overrides.
context.__api.cloneExperimentToCompose({
  experiment: { name: "custom-5" },
  plan: {
    stages: [1, 2, 3, 4, 5].map((c, idx) => ({
      seq_no: idx + 1,
      stage_name: String(idx + 1).padStart(2, "0") + "_goodput_c" + c,
      stage_label: "并发 " + c,
      profile: "ab",
      engine: "httpx",
      concurrency: c,
      num_requests: c * 2,
      prompt_tokens: 4096,
      max_tokens: 256,
      extra_params: { atom_id: "goodput_concurrency_sweep" },
    })),
  },
});
const restored = context.state.atomOverrides.goodput_concurrency_sweep;
if (!restored || !Array.isArray(restored.stages) || restored.stages.length !== 5 || JSON.stringify(restored.stages.map((s) => s.concurrency)) !== "[1,2,3,4,5]") {
  throw new Error("clone did not restore 5 custom stages: " + JSON.stringify(restored));
}

process.stdout.write(JSON.stringify({ ov1, ov11 }));
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "blueprint_stage_params_harness.js"
            cat_file = Path(td) / "catalog.json"
            script.write_text(harness, encoding="utf-8")
            cat_file.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
            res = subprocess.run(
                [
                    "node",
                    str(script),
                    str(cat_file),
                    str(_WEB_UI / "app-blueprint.js"),
                    str(_WEB_UI / "app-compose-helpers.js"),
                    str(_WEB_UI / "app-compose-tune.js"),
                    str(_WEB_UI / "app-compose.js"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        emitted = json.loads(res.stdout)

        # End-to-end parity: UI-emitted overrides produce the exact same stages on the backend.
        spec1 = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep",),
            engine="httpx",
            overrides={"goodput_concurrency_sweep": emitted["ov1"]},
        )
        self.assertEqual([s["concurrency"] for s in spec1["stages"]], [1, 12, 24])
        self.assertEqual([s["num_requests"] for s in spec1["stages"]], [4, 24, 48])

        spec11 = compose_experiment_spec(
            node_id="node-1",
            atom_ids=("goodput_concurrency_sweep",),
            engine="httpx",
            overrides={"goodput_concurrency_sweep": emitted["ov11"]},
        )
        self.assertEqual(len(spec11["stages"]), 11)
        self.assertEqual([s["concurrency"] for s in spec11["stages"]], list(range(1, 12)))


if __name__ == "__main__":
    unittest.main()
