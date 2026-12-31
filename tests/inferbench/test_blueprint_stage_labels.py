"""Display labels for execution-blueprint stages (issue #96).

Verifies that multi-stage atoms expose human-readable stage qualifiers without
changing ``stage_name``, and that the Web UI renders atom titles + grouped
stages from both server display fields and the atom catalog.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from inferbench.application.atom_catalog import ATOM_CATALOG, compose_experiment_spec, list_atoms
from inferbench.domain.models import StageSpec

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


class BlueprintStageLabelBackendTest(unittest.TestCase):
    def test_multi_stage_atoms_declare_distinct_labels(self) -> None:
        multi_stage = [a for a in ATOM_CATALOG.values() if len(a.stage_templates) > 1]
        self.assertGreaterEqual(len(multi_stage), 5)
        for atom in multi_stage:
            labels = [t.stage_label for t in atom.stage_templates]
            self.assertTrue(all(labels), f"{atom.atom_id} missing stage_label: {labels}")
            self.assertEqual(len(set(labels)), len(labels), f"{atom.atom_id} duplicate labels: {labels}")

    def test_compose_adds_display_fields_without_changing_stage_name(self) -> None:
        spec = compose_experiment_spec(node_id="node-1", recipe_id="speculative_rollout_gate", engine="httpx")
        stages = spec["stages"]
        self.assertEqual(
            [s["stage_name"] for s in stages],
            [
                "01_env_probe",
                "02_baseline_smoke",
                "03_spec_c1",
                "04_spec_c8",
                "05_spec_c16",
                "06_tool_call_gate",
                "07_intel_5d",
            ],
        )
        by_name = {s["stage_name"]: s for s in stages}
        spec_stage = by_name["03_spec_c1"]
        self.assertEqual(spec_stage["atom_title"], "投机解码代码编辑阶梯 (Speculative Code-Edit Ladder)")
        self.assertEqual(spec_stage["stage_label"], "低并发档")
        self.assertEqual(spec_stage["extra_params"]["atom_id"], "spec_decode_code_edit")
        self.assertEqual(by_name["04_spec_c8"]["stage_label"], "中并发档")
        self.assertEqual(by_name["05_spec_c16"]["stage_label"], "高并发档")
        # Single-stage atoms keep the payload lean (no empty stage_label key).
        self.assertNotIn("stage_label", by_name["01_env_probe"])
        self.assertEqual(by_name["01_env_probe"]["atom_title"], "环境探测与探活 (Env Probe & Liveness)")

        # Persisted plan stage contract stays backward-compatible: display fields are ignored.
        stage_spec = StageSpec.from_dict(spec_stage)
        self.assertEqual(stage_spec.stage_name, "03_spec_c1")
        self.assertEqual(stage_spec.extra_params["atom_id"], "spec_decode_code_edit")
        self.assertEqual(stage_spec.to_dict()["stage_name"], "03_spec_c1")
        self.assertNotIn("atom_title", stage_spec.to_dict())

    def test_atom_catalog_exposes_stage_labels(self) -> None:
        atoms = {a["atom_id"]: a for a in list_atoms()}
        ladder = atoms["context_length_ladder"]
        self.assertEqual(
            [t["stage_label"] for t in ladder["stage_templates"]],
            ["4K 上下文", "16K 上下文", "32K 上下文", "64K 上下文"],
        )
        health = atoms["env_probe_and_liveness"]
        self.assertEqual(health["stage_templates"][0]["stage_label"], "")


class BlueprintStageLabelFrontendTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_blueprint_titles_groups_and_fallbacks(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const bp = fs.readFileSync(process.argv[2], "utf8");
const catalog = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const catalogCache = { atoms: catalog, recipes: [] };
const state = { atomOverrides: {} };
const context = {
  console, Number, Math, String, Array, Object, Map, Set, JSON,
  catalogCache, state,
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => (s == null || s === "" ? "—" : String(s) + " 秒"),
  formatBoundedList: (items, opts) => {
    const arr = (Array.isArray(items) ? items : []).map(String).filter(Boolean);
    const max = (opts && opts.maxVisible) || 3;
    return { text: arr.length > max ? arr.slice(0, max).join(", ") + " +" + (arr.length - max) : arr.join(", "), fullText: arr.join(", ") };
  },
  iconSvg: (name) => '<svg data-icon="' + name + '"></svg>',
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_+/→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
};
vm.createContext(context);
vm.runInContext(bp + "\n;globalThis.__bp = { blueprintAtomMap, resolveBlueprintStageDisplay, groupBlueprintStages, renderBlueprintGroupItems };", context);
const bpApi = context.__bp;
const map = bpApi.blueprintAtomMap();

// Plan-shaped stages: no server atom_title/stage_label, resolved purely from catalog + extra_params.atom_id.
const planStages = [
  { seq_no: 1, stage_name: "01_env_probe", node_id: "node-1", profile: "env_probe", engine: "httpx", concurrency: 1, num_requests: 1, estimated_duration_sec: 15, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "env_probe_and_liveness" } },
  { seq_no: 2, stage_name: "02_baseline_smoke", node_id: "node-1", profile: "smoke", engine: "httpx", concurrency: 2, num_requests: 4, estimated_duration_sec: 45, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "baseline_smoke" } },
  { seq_no: 3, stage_name: "03_spec_c1", node_id: "node-1", profile: "spec_decode_code_edit", engine: "evalscope", concurrency: 1, num_requests: 4, prompt_tokens: 4096, max_tokens: 512, estimated_duration_sec: 90, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "spec_decode_code_edit" } },
  { seq_no: 4, stage_name: "04_spec_c8", node_id: "node-1", profile: "spec_decode_code_edit", engine: "evalscope", concurrency: 8, num_requests: 16, estimated_duration_sec: 120, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "spec_decode_code_edit" } },
  { seq_no: 5, stage_name: "05_spec_c16", node_id: "node-1", profile: "spec_decode_code_edit", engine: "evalscope", concurrency: 16, num_requests: 32, estimated_duration_sec: 150, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "spec_decode_code_edit" } },
  { seq_no: 6, stage_name: "06_prefix_cold", node_id: "node-1", profile: "prefix_cold_warm", engine: "httpx", concurrency: 2, num_requests: 4, estimated_duration_sec: 90, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "prefix_cold_warm_pair" } },
  { seq_no: 7, stage_name: "07_prefix_warm", node_id: "node-1", profile: "prefix_cold_warm", engine: "httpx", concurrency: 4, num_requests: 8, estimated_duration_sec: 90, target_urls: ["http://203.0.113.10:8000"], extra_params: { atom_id: "prefix_cold_warm_pair" } },
  { seq_no: 8, stage_name: "08_custom_probe", node_id: "node-1", profile: "custom", engine: "httpx", concurrency: 1, num_requests: 1, estimated_duration_sec: 10, extra_params: {} },
];
const groups = bpApi.groupBlueprintStages(planStages, map);
if (groups.length !== 5) throw new Error("expected 5 groups, got " + groups.length + ": " + groups.map((g) => g.key).join(","));
const specGroup = groups[2];
if (specGroup.entries.length !== 3 || specGroup.atomTitle !== "投机解码代码编辑阶梯") {
  throw new Error("spec ladder should group 3 stages under atom title: " + JSON.stringify(specGroup.entries.map((e) => e.view)));
}
const html = bpApi.renderBlueprintGroupItems(groups, { editable: true, atomOverrides: { spec_decode_code_edit: {} }, fallbackUrl: "http://203.0.113.10:8000" });
for (const needle of [
  ">环境探测与探活<", ">基准冒烟测试<", ">投机解码代码编辑阶梯<", ">低并发档<", ">中并发档<", ">高并发档<",
  ">冷缓存阶段<", ">热缓存阶段<", ">08_custom_probe<", "3 阶段", "bp-group", "已调参",
  "data-bp-tune=\"spec_decode_code_edit\"",
]) {
  if (!html.includes(needle)) throw new Error("missing expected blueprint html token: " + needle + "\n" + html.slice(0, 4000));
}
// Raw stage names remain traceable in meta/tooltip, but are no longer the primary card title.
if (!html.includes("03_spec_c1") || html.includes(">03_spec_c1<")) {
  throw new Error("raw stage_name should be demoted to meta/tooltip, not the main title: " + html.slice(0, 4000));
}
if (!html.includes("profile spec_decode_code_edit") || !html.includes("c=1 n=4")) {
  throw new Error("tooltip/meta should retain profile and concurrency details");
}
// Edit controls appear once per atom even when an atom spans multiple stages.
if ((html.match(/data-bp-tune="spec_decode_code_edit"/g) || []).length !== 1) {
  throw new Error("atom controls should render once per grouped atom");
}
if ((html.match(/class="bp-child"/g) || []).length !== 5) {
  throw new Error("expected 5 child rows across multi-stage groups");
}
if (html.includes("data-bp-tune=\"env_probe_and_liveness\"") === false) {
  throw new Error("single-stage atom should keep its own controls");
}
// Server-provided display fields work without catalog lookup (custom / newer atoms).
const serverStage = {
  seq_no: 1, stage_name: "01_custom_case", atom_title: "自定义案例 (Custom Case)", stage_label: "第一档",
  profile: "custom_profile", engine: "httpx", concurrency: 3, num_requests: 6, estimated_duration_sec: 30,
};
const serverView = bpApi.resolveBlueprintStageDisplay(serverStage, map);
if (serverView.atomTitle !== "自定义案例" || serverView.stageLabel !== "第一档") {
  throw new Error("server display fields should be honored: " + JSON.stringify(serverView));
}
const serverHtml = bpApi.renderBlueprintGroupItems(bpApi.groupBlueprintStages([serverStage], map), { editable: false });
if (!serverHtml.includes(">自定义案例<") || !serverHtml.includes(">第一档<")) {
  throw new Error("server-only display fields should render without catalog entry: " + serverHtml);
}
// Unknown stage without atom_id/atom_title falls back to raw stage_name, never blank.
const fallbackView = bpApi.resolveBlueprintStageDisplay({ seq_no: 9, stage_name: "09_legacy_stage", profile: "legacy" }, map);
if (fallbackView.atomTitle !== "" || fallbackView.rawName !== "09_legacy_stage") {
  throw new Error("unknown stage must fall back to raw stage_name: " + JSON.stringify(fallbackView));
}
const fallbackHtml = bpApi.renderBlueprintGroupItems(bpApi.groupBlueprintStages([{ seq_no: 9, stage_name: "09_legacy_stage", profile: "legacy", engine: "httpx" }], map), { editable: false });
if (!fallbackHtml.includes(">09_legacy_stage<")) throw new Error("fallback title missing: " + fallbackHtml);

// Exact raw stage_name match wins over prefix-stripped suffix matching.
const numericMap = new Map([["numeric_case", {
  atom_id: "numeric_case",
  title: "数字前缀案例 (Numeric Case)",
  stage_templates: [
    { stage_suffix: "03_foo", stage_label: "精确档" },
    { stage_suffix: "foo", stage_label: "去前缀档" },
  ],
}]]);
const exactView = bpApi.resolveBlueprintStageDisplay(
  { seq_no: 1, stage_name: "03_foo", atom_id: "numeric_case" }, numericMap);
if (exactView.stageLabel !== "精确档") {
  throw new Error("full stage_name should match before stripped suffix: " + JSON.stringify(exactView));
}
const suffixView = bpApi.resolveBlueprintStageDisplay(
  { seq_no: 2, stage_name: "04_foo", atom_id: "numeric_case" }, numericMap);
if (suffixView.stageLabel !== "去前缀档") {
  throw new Error("stripped suffix should still match when full stage_name misses: " + JSON.stringify(suffixView));
}

// Callers own the shared seenAtoms Set; rendering must not mutate the passed options.
const passedOpts = { editable: true, atomOverrides: {} };
bpApi.renderBlueprintGroupItems(groups, passedOpts);
if ("seenAtoms" in passedOpts) {
  throw new Error("renderBlueprintGroupItems should not mutate caller options with seenAtoms");
}
const sharedSeen = new Set();
const sharedOpts = { editable: true, atomOverrides: {}, seenAtoms: sharedSeen };
const headHtml = bpApi.renderBlueprintGroupItems(groups.slice(0, 2), sharedOpts);
const tailHtml = bpApi.renderBlueprintGroupItems(groups.slice(2), sharedOpts);
const splitHtml = headHtml + tailHtml;
if ((splitHtml.match(/data-bp-tune="env_probe_and_liveness"/g) || []).length !== 1) {
  throw new Error("shared seenAtoms must keep atom controls unique across head/tail renders");
}

// Truncated titles stay keyboard-focusable so the full tooltip is reachable without hover.
if (!html.includes('<strong tabindex="0" title=')) {
  throw new Error("blueprint titles should expose a focusable tooltip target: " + html.slice(0, 2000));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "blueprint_harness.js"
            catalog = Path(td) / "catalog.json"
            script.write_text(harness, encoding="utf-8")
            catalog.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
            res = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-blueprint.js"), str(catalog)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(res.stdout, "OK")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_compose_local_preview_uses_unified_titles_and_recipe_hint(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const bp = fs.readFileSync(process.argv[2], "utf8");
const composeHelpers = fs.readFileSync(process.argv[3], "utf8");
const compose = fs.readFileSync(process.argv[4], "utf8");
const catalog = JSON.parse(fs.readFileSync(process.argv[5], "utf8"));
const recipes = [{ recipe_id: "speculative_rollout_gate", title: "投机解码上线门禁 (Speculative Rollout Gate)", atom_ids: ["env_probe_and_liveness", "baseline_smoke", "spec_decode_code_edit", "tool_call_structured_gate", "intel_5d_eval"] }];
const catalogCache = { atoms: catalog, recipes, control_available_engines: ["httpx"] };
const state = {
  nodes: [], selectedNode: "", selectedServiceId: "", serverBlueprint: null, loadMode: "remote",
  engine: "auto", atomOverrides: {}, selectedAtoms: recipes[0].atom_ids.slice(),
};
const preview = { innerHTML: "" };
const recipeHint = { textContent: "", hidden: true };
const ui = {
  blueprintPreview: preview, blueprintStats: {}, bpStatStages: {}, bpStatDuration: {}, bpStatMode: {},
  blueprintSummary: {}, blueprintWarnings: {}, blueprintRecipe: recipeHint,
  qpModel: { value: "DeepSeek-V4-Flash" }, qpRecipe: { value: "speculative_rollout_gate" }, qpTarget: { value: "" },
};
const context = {
  console, Number, Math, String, Array, Object, Map, Set, JSON, URL,
  catalogCache, state, ui, SVC_STATE: { items: [] },
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => (s == null || s === "" ? "—" : String(s) + " 秒"),
  formatBoundedList: (items, opts) => {
    const arr = (Array.isArray(items) ? items : []).map(String).filter(Boolean);
    const max = (opts && opts.maxVisible) || 3;
    return { text: arr.length > max ? arr.slice(0, max).join(", ") + " +" + (arr.length - max) : arr.join(", "), fullText: arr.join(", ") };
  },
  iconSvg: () => "",
  parseTargetUrls: (v) => String(v || "").split(",").map((s) => s.trim()).filter(Boolean),
  cleanCatalogTitle: (t) => String(t || "").replace(/\s*[（(][A-Za-z0-9\s\-_+/→·.,%&]+[)）]\s*$/, "").trim() || String(t || ""),
};
vm.createContext(context);
vm.runInContext(bp + "\n" + composeHelpers + "\n" + compose + "\n;syncPolicyUi = () => {}; globalThis.__compose = { renderExecutionBlueprint, blueprintParamText, resolveClientAtomStages };", context);
context.__compose.renderExecutionBlueprint();
const html = preview.innerHTML;
for (const needle of ["环境探测与探活", "基准冒烟测试", "投机解码代码编辑阶梯", "低并发档", "中并发档", "高并发档", "结构化工具调用与 TP 质量门禁", "综合智能题库评测"]) {
  if (!html.includes(needle)) throw new Error("local preview missing unified title: " + needle + "\n" + html.slice(0, 3000));
}
if (!html.includes("03_spec_c1") || html.includes(">03_spec_c1<")) {
  throw new Error("local preview should keep raw stage_name traceable but not as title");
}
if (recipeHint.hidden || recipeHint.textContent !== "场景配方：投机解码上线门禁") {
  throw new Error("recipe hint missing: " + JSON.stringify(recipeHint));
}
if (state.serverBlueprint) throw new Error("local preview should not fabricate server blueprint");
const kneeText99 = context.__compose.blueprintParamText({ profile: "slo_knee_point_finder", concurrency: 16, numRequests: 120, extra: { max_iterations: 5, slo_attainment_min: 0.99 } });
if (!kneeText99.includes("5×100 req")) throw new Error("expected dynamic minRes=100 for slo=0.99, got: " + kneeText99);
const durText = context.__compose.blueprintParamText({ profile: "goodput_sweep", concurrency: 8, numRequests: 16, extra: { duration_sec: 120 } });
if (!durText.includes("时长=120 秒")) throw new Error("expected duration_sec label, got: " + durText);
const resolvedDur = context.__compose.resolveClientAtomStages(
  catalog.find((a) => a.atom_id === "goodput_concurrency_sweep"),
  { duration_sec: 45 },
  { isSingleStream: false, scale: 1.0, recipeId: "", autoCleanCooldown: 0 }
);
if (!resolvedDur.length || resolvedDur[0].extra_params.duration_sec !== 45) {
  throw new Error("expected top-level duration_sec propagated to extra_params: " + JSON.stringify(resolvedDur));
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "compose_blueprint_harness.js"
            catalog = Path(td) / "catalog.json"
            script.write_text(harness, encoding="utf-8")
            catalog.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
            res = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-blueprint.js"), str(_WEB_UI / "app-compose-helpers.js"), str(_WEB_UI / "app-compose.js"), str(catalog)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(res.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
