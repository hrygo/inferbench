"""Contract tests for intel_5d_eval metric names and the 0-100 intel_score (issue #104)."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.storage.warehouse_sqlite import MIGRATION_PATH, SqliteEvidenceWarehouse
from inferbench.application.atom_catalog import get_atom, list_atoms

SHA = "a" * 64
_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _sample_records() -> list[dict[str, object]]:
    return [
        {"dimension": "general_reasoning", "case_id": "pass", "expected": "42", "answer": "42", "http_status": 200},
        {"dimension": "general_reasoning", "case_id": "wrong", "expected": "42", "answer": "41", "http_status": 200},
        {"dimension": "tool_planning", "case_id": "http_error", "expected": "ok", "answer": "ok", "http_status": 500},
    ]


def _intel_tar(tmp_path: Path, records: list[dict[str, object]]) -> Path:
    tar_path = tmp_path / "intel_5d_eval.tar.gz"
    payload = ("\n".join(json.dumps(item, ensure_ascii=False) for item in records) + "\n").encode("utf-8")
    with tarfile.open(tar_path, "w:gz") as tar:
        info = tarfile.TarInfo("intel_results.jsonl")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    return tar_path


def test_intel_score_is_explicit_percentage_of_pass_rate() -> None:
    scorer = IntelSandboxScorer()
    scored = scorer.score_intel_records(_sample_records(), source_sha256=SHA)
    assert scored["total_count"] == 3
    assert scored["http_ok_count"] == 2
    assert scored["passed_count"] == 1
    assert scored["pass_rate"] == 0.3333
    assert scored["intel_score"] == round(scored["pass_rate"] * 100, 2) == 33.33
    assert 0 <= scored["intel_score"] <= 100
    assert scored["dimensions"] == {
        "general_reasoning": {"total": 2, "passed": 1, "pass_rate": 0.5},
        "tool_planning": {"total": 1, "passed": 0, "pass_rate": 0.0},
    }
    assert scored["verdict"] == "FAIL"

    all_passed = scorer.score_intel_records(_sample_records()[:1], source_sha256=SHA)
    assert all_passed["pass_rate"] == 1.0
    assert all_passed["intel_score"] == 100.0
    assert all_passed["verdict"] == "PASS"

    empty = scorer.score_intel_records([], source_sha256=SHA)
    assert empty["total_count"] == 0
    assert empty["pass_rate"] is None
    assert empty["intel_score"] is None
    assert empty["dimensions"] == {}
    assert empty["verdict"] == "INCONCLUSIVE"


def test_intel_5d_eval_primary_metrics_match_scorer_output(tmp_path: Path) -> None:
    atom = get_atom("intel_5d_eval")
    expected_metrics = {
        "intel_score",
        "pass_rate",
        "passed_count",
        "http_ok_count",
        "coded_pass_rate",
        "truncated_count",
        "empty_content_count",
        "think_tag_leak_count",
        "dimensions",
    }
    assert set(atom.primary_metrics) == expected_metrics
    assert not {"intel_pass_rate", "ok_count", "tag_leak_count"} & set(atom.primary_metrics)

    scorer = IntelSandboxScorer()
    bundle_result = scorer.score_intel_bundle(_intel_tar(tmp_path, _sample_records()))
    for metric in atom.primary_metrics:
        assert metric in bundle_result, metric
    assert bundle_result["intel_score"] == 33.33
    assert bundle_result["passed_count"] == 1
    assert bundle_result["http_ok_count"] == 2
    assert bundle_result["dimensions"]["general_reasoning"]["pass_rate"] == 0.5


def test_warehouse_migration_adds_intel_score_to_existing_database(tmp_path: Path) -> None:
    warehouse = SqliteEvidenceWarehouse(tmp_path / "warehouse.db")
    legacy_sql = "\n".join(
        line for line in MIGRATION_PATH.read_text(encoding="utf-8").splitlines() if "intel_score" not in line
    )
    legacy_result_uid = "b" * 64
    with warehouse.connection() as conn:
        conn.executescript(legacy_sql)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO bench_intel_results("
            "result_uid, round_uid, calculation_key, suite_name, scorer_version, total_count, "
            "http_ok_count, passed_count, pass_rate, verdict, source_artifact_sha256, scored_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                legacy_result_uid, "c" * 64, "d" * 64, "builtin_intelligence_500", "v2.4",
                9, 9, 4, 0.4567, "FAIL", "a" * 64, "2026-01-01T00:00:00Z",
            ),
        )
        legacy_columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bench_intel_results)")}
    assert "intel_score" not in legacy_columns

    warehouse.migrate()
    warehouse.migrate()
    with warehouse.connection() as conn:
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(bench_intel_results)")}
        backfilled = conn.execute(
            "SELECT intel_score FROM bench_intel_results WHERE result_uid=?", (legacy_result_uid,)
        ).fetchone()
    assert "intel_score" in columns
    assert backfilled["intel_score"] == 45.67


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required for Web UI behavior tests")
def test_atom_card_exposes_declared_intel_metrics(tmp_path: Path) -> None:
    harness = r"""
const fs = require("fs");
const vm = require("vm");
const helpers = fs.readFileSync(process.argv[2], "utf8");
const compose = fs.readFileSync(process.argv[3], "utf8");
const catalog = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const catalogCache = { atoms: catalog, recipes: [] };
const state = {
  nodes: [], selectedNode: "", selectedServiceId: "", serverBlueprint: null, loadMode: "remote",
  engine: "auto", atomOverrides: {}, selectedAtoms: [], atomCategory: "all",
};
const ui = { atomCardsGrid: { innerHTML: "" } };
const context = {
  console, Number, Math, String, Array, Object, Map, Set, JSON, URL,
  catalogCache, state, ui, SVC_STATE: { items: [] },
  esc: (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;"),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => (s == null || s === "" ? "—" : String(s) + " 秒"),
  formatBoundedList: (items) => ({ text: (items || []).join(", "), fullText: (items || []).join(", ") }),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || "").trim(),
};
vm.createContext(context);
vm.runInContext(helpers + "\n" + compose + "\n;globalThis.__renderAtomCards = renderAtomCards;", context);
context.__renderAtomCards();
const html = context.ui.atomCardsGrid.innerHTML;
if (!html.includes('value="intel_5d_eval"')) throw new Error("intel_5d_eval atom card missing");
for (const metric of ["intel_score", "pass_rate", "passed_count", "http_ok_count", "coded_pass_rate", "truncated_count", "empty_content_count", "think_tag_leak_count", "dimensions"]) {
  if (!html.includes(">" + metric + "<")) throw new Error("atom card missing intel metric chip: " + metric);
}
process.stdout.write("OK");
"""
    script = tmp_path / "atom_cards_harness.js"
    catalog = tmp_path / "catalog.json"
    script.write_text(harness, encoding="utf-8")
    catalog.write_text(json.dumps(list_atoms(), ensure_ascii=False), encoding="utf-8")
    result = subprocess.run(
        [
            "node",
            str(script),
            str(_WEB_UI / "app-compose-helpers.js"),
            str(_WEB_UI / "app-compose.js"),
            str(catalog),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout == "OK"
