"""AST-based Clean Architecture dependency boundary guard tests for inferbench/."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INFERBENCH_ROOT = REPO_ROOT / "inferbench"

# Clean Architecture dependency rules (layer -> forbidden target layers)
FORBIDDEN_IMPORTS: dict[str, frozenset[str]] = {
    "domain": frozenset({"ports", "application", "adapters", "interfaces"}),
    "ports": frozenset({"application", "adapters", "interfaces"}),
    "application": frozenset({"adapters", "interfaces"}),
    "adapters": frozenset({"application", "interfaces"}),
}


def _imported_inferbench_layers(py_file: Path) -> list[tuple[int, str, str]]:
    """Return list of (lineno, target_layer, module_name) for inferbench.* imports."""
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    hits: list[tuple[int, str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "inferbench":
                    hits.append((node.lineno, parts[1], alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                parts = node.module.split(".")
                if len(parts) >= 2 and parts[0] == "inferbench":
                    hits.append((node.lineno, parts[1], node.module))
    return hits


class TestCleanArchitectureBoundaries(unittest.TestCase):
    def test_offline_kit_includes_full_analysis_warehouse_and_publication(self) -> None:
        from inferbench.adapters.packaging import OfflineKitBuilder

        with tempfile.TemporaryDirectory() as td:
            kit = OfflineKitBuilder(REPO_ROOT).build(
                arches=("x86_64",),
                output_dir=Path(td),
            )[0]
            extract_dir = Path(td) / "extracted"
            extract_dir.mkdir()
            with tarfile.open(kit.archive_path, "r:gz") as tar:
                names = set(tar.getnames())
                tar.extractall(path=extract_dir, filter="data")  # noqa: S202

            env = {**os.environ, "PYTHONPATH": str(extract_dir)}
            proc = subprocess.run(
                [sys.executable, "-m", "inferbench.interfaces.cli.main", "--help"],
                env=env,
                cwd=extract_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("warehouse", proc.stdout)
            self.assertIn("publication", proc.stdout)
            self.assertIn("analyze", proc.stdout)

        required = {
            "inferbench/adapters/analysis/warehouse_bundle.py",
            "inferbench/adapters/analysis/bundle_ingestor.py",
            "inferbench/adapters/ledger/publication_bridge.py",
            "inferbench/adapters/storage/evidence_vault.py",
            "inferbench/adapters/storage/warehouse_sqlite.py",
            "inferbench/adapters/storage/warehouse_revision.py",
            "inferbench/adapters/storage/migrations/002_benchmark_warehouse.sql",
            "inferbench/interfaces/cli/ledger_sync.py",
            "inferbench/interfaces/cli/cmd_evidence.py",
            "inferbench/domain/evidence.py",
            "inferbench/application/analysis_uc.py",
        }
        self.assertTrue(required <= names, sorted(required - names))

    def test_layer_dependency_direction_invariants(self) -> None:
        violations: list[str] = []
        for layer, forbidden in FORBIDDEN_IMPORTS.items():
            layer_dir = INFERBENCH_ROOT / layer
            self.assertTrue(layer_dir.is_dir(), f"Expected layer directory missing: {layer_dir}")
            for py_file in sorted(layer_dir.rglob("*.py")):
                rel = py_file.relative_to(REPO_ROOT).as_posix()
                for lineno, target_layer, module_name in _imported_inferbench_layers(py_file):
                    if target_layer in forbidden:
                        violations.append(
                            f"{rel}:{lineno} ({layer} -> {target_layer}): imports {module_name}"
                        )
        self.assertEqual(
            violations,
            [],
            "Clean Architecture boundary violation(s) detected:\n" + "\n".join(violations),
        )

    def test_inferbench_forbids_importing_external_application_layer(self) -> None:
        """Subsystems must communicate via explicit contracts, never `inferbench -> app` imports."""
        violations: list[str] = []
        for py_file in sorted(INFERBENCH_ROOT.rglob("*.py")):
            rel = py_file.relative_to(REPO_ROOT).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "app" or alias.name.startswith("app."):
                            violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    if node.module == "app" or node.module.startswith("app."):
                        violations.append(f"{rel}:{node.lineno} imports from {node.module}")
        self.assertEqual(
            violations,
            [],
            "Forbidden cross-subsystem `inferbench -> app` import(s) detected:\n" + "\n".join(violations),
        )

    def test_atomic_and_ledger_modules_respect_loc_budget(self) -> None:
        """New/refactored modules must stay under the 800-LOC ceiling."""
        checked = [
            INFERBENCH_ROOT / "application" / "atom_catalog.py",
            INFERBENCH_ROOT / "application" / "atom_catalog_validation.py",
            INFERBENCH_ROOT / "application" / "atom_stage_overrides.py",
            INFERBENCH_ROOT / "application" / "insight_extractors.py",
            INFERBENCH_ROOT / "application" / "presets.py",
            INFERBENCH_ROOT / "domain" / "atom_registry.py",
            INFERBENCH_ROOT / "domain" / "engine_scope.py",
            INFERBENCH_ROOT / "domain" / "execution_policy.py",
            INFERBENCH_ROOT / "domain" / "steady_state.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "dp_shard_coordinator.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "mp_coordinator.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "steady_state_stream.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "httpx_engine.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "httpx_transport.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "causal_scheduler.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "open_loop_scheduler.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "urllib_transport.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "transport_common.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "sse_metrics.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "sse_aggregation.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "token_audit.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "token_calibration.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "soak_runtime.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "validators.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "parity_metrics.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "slo_knee_controller.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "profiles" / "atomic_profiles.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "profiles" / "mece_profiles.py",
            INFERBENCH_ROOT / "adapters" / "loadgen" / "profiles" / "router_session_affinity.py",
            INFERBENCH_ROOT / "adapters" / "ledger" / "publication_bridge.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "warehouse_bundle.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "scorecard_basis.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "warehouse_sqlite.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "warehouse_revision.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "evidence_vault.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "_telemetry_conn_pool.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "telemetry_maintenance.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "telemetry_sqlite.py",
            INFERBENCH_ROOT / "application" / "fleet_observer.py",
            INFERBENCH_ROOT / "application" / "fleet_observer_helpers.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "ledger_sync.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "cmd_evidence.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "main.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "client_env.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "cmd_atoms.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "cmd_skills.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "skills_inspect.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "skills_sync.py",
            INFERBENCH_ROOT / "interfaces" / "control_api" / "routes_agent.py",
            INFERBENCH_ROOT / "interfaces" / "web_ui" / "app.js",
            INFERBENCH_ROOT / "interfaces" / "web_ui" / "app-core.js",
            INFERBENCH_ROOT / "interfaces" / "web_ui" / "app-workspace.js",
            INFERBENCH_ROOT / "domain" / "study.py",
            INFERBENCH_ROOT / "domain" / "scoring_policy.py",
            INFERBENCH_ROOT / "domain" / "study_suite_overrides.py",
            INFERBENCH_ROOT / "domain" / "wave_rules.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "study_sqlite_repo.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "comparability_guard.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "pareto_frontier.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "multi_arm_comparator.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "scoring_engine.py",
            INFERBENCH_ROOT / "adapters" / "engines" / "sglang_rules.py",
            INFERBENCH_ROOT / "adapters" / "engines" / "vllm_rules.py",
            INFERBENCH_ROOT / "adapters" / "collectors" / "arm_preflight.py",
            INFERBENCH_ROOT / "application" / "study_service.py",
            INFERBENCH_ROOT / "application" / "study_spec_parser.py",
            INFERBENCH_ROOT / "application" / "study_validator.py",
            INFERBENCH_ROOT / "application" / "study_orchestrator.py",
            INFERBENCH_ROOT / "application" / "study_s4.py",
            INFERBENCH_ROOT / "application" / "study_scheduler.py",
            INFERBENCH_ROOT / "application" / "study_gate_tokens.py",
            INFERBENCH_ROOT / "application" / "study_gate_watcher.py",
            INFERBENCH_ROOT / "application" / "study_execution.py",
            INFERBENCH_ROOT / "application" / "study_publication.py",
            INFERBENCH_ROOT / "application" / "wave_promoter.py",
            INFERBENCH_ROOT / "interfaces" / "control_api" / "routes_studies.py",
            INFERBENCH_ROOT / "interfaces" / "control_api" / "routes_studies_helpers.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "cmd_study.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "study_yaml.py",
            INFERBENCH_ROOT / "interfaces" / "web_ui" / "app-studies.js",
            INFERBENCH_ROOT / "adapters" / "ledger" / "study_adoption.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "study_lifecycle_repo.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "study_revision_store.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "study_state_guards.py" if False else INFERBENCH_ROOT / "adapters" / "storage" / "study_state_guards.py",
            INFERBENCH_ROOT / "ports" / "study_repo.py",
            INFERBENCH_ROOT / "ports" / "study_comparator.py",
            INFERBENCH_ROOT / "application" / "agent_upgrade.py",
            INFERBENCH_ROOT / "application" / "agent_upgrade_runtime.py",
            INFERBENCH_ROOT / "application" / "agent_upgrade_support.py",
            INFERBENCH_ROOT / "interfaces" / "agent_api" / "ring_buffer.py",
            INFERBENCH_ROOT / "interfaces" / "agent_api" / "self_upgrade.py",
            INFERBENCH_ROOT / "interfaces" / "agent_api" / "self_upgrade_runner.py",
            INFERBENCH_ROOT / "interfaces" / "agent_api" / "self_upgrade_support.py",
            INFERBENCH_ROOT / "domain" / "upgrade.py",
            INFERBENCH_ROOT / "domain" / "versioning.py",
            INFERBENCH_ROOT / "domain" / "retention_policy.py",
            INFERBENCH_ROOT / "ports" / "storage.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "storage_lifecycle_repo.py",
            INFERBENCH_ROOT / "adapters" / "storage" / "mirror_stage_repo.py",
            INFERBENCH_ROOT / "application" / "storage_gc.py",
            INFERBENCH_ROOT / "application" / "storage_gc_domains.py",
            INFERBENCH_ROOT / "interfaces" / "cli" / "cmd_storage.py",
            INFERBENCH_ROOT / "domain" / "cache_cleanup.py",
            INFERBENCH_ROOT / "adapters" / "analysis" / "cold_ab_guard.py",
            INFERBENCH_ROOT / "adapters" / "transport" / "engine_cache_cleaner.py",
            INFERBENCH_ROOT / "adapters" / "transport" / "cold_reset_probe.py",
            INFERBENCH_ROOT / "application" / "cache_cleanup.py",
            INFERBENCH_ROOT / "application" / "cold_reset_acceptance.py",
        ]
        # Every web UI app module shares the same LOC ceiling, including any
        # newly added app-*.js helper modules.
        checked.extend(
            path
            for path in sorted((INFERBENCH_ROOT / "interfaces" / "web_ui").glob("app*.js"))
            if path not in checked
        )
        violations: list[str] = []
        for path in checked:
            loc = len(path.read_text(encoding="utf-8").splitlines())
            if loc > 800:
                violations.append(f"{path.relative_to(REPO_ROOT).as_posix()}: {loc} LOC (> 800)")
        self.assertEqual(violations, [], "LOC budget exceeded:\n" + "\n".join(violations))

    def test_topology_swimlane_has_no_global_runtime_state(self) -> None:
        """Shared swimlane renderer must stay pure with zero global store references."""
        swimlane_path = INFERBENCH_ROOT / "interfaces" / "web_ui" / "app-topology-swimlane.js"
        text = swimlane_path.read_text(encoding="utf-8")
        # Strip // line comments before checking code references.
        code = "\n".join(line.split("//", 1)[0] for line in text.splitlines())
        forbidden = (
            "state.nodes",
            "topoData",
            "SVC_STATE",
            "offlineState",
            "document.getElementById",
        )
        found = [token for token in forbidden if token in code]
        self.assertEqual(found, [], f"Forbidden global state references in {swimlane_path.name}: {found}")


if __name__ == "__main__":
    unittest.main()
