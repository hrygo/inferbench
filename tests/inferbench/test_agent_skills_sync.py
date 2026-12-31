"""Guards that the Agent Skills, skills overview, README, and tool_contract stay in sync with code."""

from __future__ import annotations

import argparse
import json
import re
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.application.atom_catalog import ATOM_CATALOG, ATOM_CATEGORIES, SCENARIO_RECIPES
from inferbench.interfaces.cli.main import build_parser

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = REPO_ROOT / ".agents" / "skills"
CONTRACT_PATH = REPO_ROOT / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json"
OVERVIEW_PATH = REPO_ROOT / "docs" / "architecture" / "inference-optimization" / "inferbench-agent-skills.md"
README_PATH = REPO_ROOT / "README.md"
RUNTIME_AGENTS_MD_PATH = REPO_ROOT / ".agents" / "AGENTS.md"
CONTROL_API_DIR = REPO_ROOT / "inferbench" / "interfaces" / "control_api"

SKILL_NAMES = {
    "inferbench-operator",
    "inferbench-init",
    "inferbench-fleet",
    "inferbench-loadgen",
    "inferbench-study",
    "inferbench-observability",
    "inferbench-topology",
    "inferbench-analysis",
    "inferbench-qa",
    "inferbench-admin",
    "inferbench-onboarding",
}

INTERNAL_OR_STREAM_ROUTES = {
    ("POST", "/v1/nodes/{node_id}/heartbeat"),
    ("POST", "/v1/nodes/{node_id}/topology"),
    ("GET", "/v1/events"),
    ("POST", "/v1/events/ticket"),
    ("POST", "/v1/fleet-exports/{export_id}/download-ticket"),
    ("GET", "/v1/fleet-exports/{export_id}/stream"),
    ("POST", "/v1/jobs/{job_id}/wait"),
    # Remote agent bootstrap docs (agents-md / skills / contract / bundle), not experiment tools.
    ("GET", "/v1/agent/manifest"),
    ("GET", "/v1/agent/agents-md"),
    ("GET", "/v1/agent/skills/{name}"),
    ("GET", "/v1/agent/tool-contract"),
    ("GET", "/v1/agent/bundle"),
    # Singular & legacy path compatibility aliases for /v1/mirrors/*.
    ("GET", "/v1/mirrors/export/{export_id}"),
    ("GET", "/v1/mirrors/export/{export_id}/download"),
    ("GET", "/v1/mirrors/batches/{batch_id}/metrics/instances/{instance_id:path}/series"),
    # Design-doc compatibility alias for the /v1 rediscover tool.
    ("POST", "/api/v1/services/{service_id}/rediscover"),
    # Node enrollment handshake & binary package download routes (used by bootstrap/OTA agents).
    ("POST", "/v1/nodes/enrollment-codes/verify"),
    ("POST", "/v1/nodes/enroll"),
    ("GET", "/v1/nodes/agent-packages/{filename}/download"),
    ("GET", "/v1/nodes/agent-packages/{package_id}/download"),
    # Internal platform-upgrade callback and cache-busted Web UI entrypoints.
    ("POST", "/v1/system/platform-upgrade/finalize"),
    ("GET", "/"),
    ("GET", "/index.html"),
}


def _skill_text(name: str) -> str:
    return (SKILLS_ROOT / name / "SKILL.md").read_text(encoding="utf-8")


def _api_subcommand_names() -> set[str]:
    parser = build_parser()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction) and "api" in action.choices:
            api_parser = action.choices["api"]
            for sub_action in api_parser._actions:
                if isinstance(sub_action, argparse._SubParsersAction):
                    return set(sub_action.choices.keys())
    return set()


def _control_api_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    pattern = re.compile(r'@(?:router|app)\.(get|post|put|delete|patch)\("([^"]+)"')
    for fname in (
        "app.py",
        "routes_nodes.py",
        "routes_experiments.py",
        "routes_mirrors.py",
        "routes_observability.py",
        "routes_topology.py",
        "routes_services.py",
        "routes_agent.py",
        "routes_users.py",
        "routes_studies.py",
        "routes_system.py",
    ):
        txt = (CONTROL_API_DIR / fname).read_text(encoding="utf-8")
        for method, path in pattern.findall(txt):
            routes.add((method.upper(), path))
    return routes


class TestAgentSkillsSync(unittest.TestCase):
    def test_skills_are_http_first_with_personal_token(self) -> None:
        for name in (
            "inferbench-operator",
            "inferbench-loadgen",
            "inferbench-study",
            "inferbench-fleet",
            "inferbench-observability",
            "inferbench-topology",
        ):
            text = _skill_text(name)
            self.assertIn("/v1/agent/manifest", text, name)
            self.assertIn("INFERBENCH_TOKEN", text, name)
            self.assertIn("X-Cluster-Token", text, name)
        self.assertIn("INFERBENCH_TOKEN", _skill_text("inferbench-init"))
        self.assertIn("/v1/mirrors/exports/<export_id>/download", _skill_text("inferbench-analysis"))

    def test_all_skills_have_valid_structure_and_references(self) -> None:
        actual = {path.parent.name for path in SKILLS_ROOT.glob("*/SKILL.md")}
        self.assertEqual(actual, SKILL_NAMES)
        name_re = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
        rel_link_re = re.compile(r"\]\((references/[^)#]+)\)")
        for name in sorted(SKILL_NAMES):
            self.assertLessEqual(len(name), 64, name)
            self.assertRegex(name, name_re, name)
            skill_dir = SKILLS_ROOT / name
            text = _skill_text(name)
            self.assertTrue(text.startswith("---\n"), name)
            lines = text.splitlines()
            self.assertLessEqual(len(lines), 500, f"{name}/SKILL.md exceeds 500-line progressive-disclosure budget")
            frontmatter = text.split("---", 2)[1]
            self.assertIn(f"name: {name}", frontmatter)
            desc_match = re.search(r"(?m)^description:\s*(.+)$", frontmatter)
            self.assertIsNotNone(desc_match, f"{name} missing description")
            desc = desc_match.group(1).strip()
            self.assertTrue(0 < len(desc) <= 1024, f"{name} description length out of 1..1024: {len(desc)}")
            openai_yaml = skill_dir / "agents" / "openai.yaml"
            self.assertTrue(openai_yaml.is_file(), f"missing {openai_yaml}")
            refs = [p for p in (skill_dir / "references").glob("*.md") if p.read_text(encoding="utf-8").strip()]
            self.assertTrue(refs, f"expected at least one non-empty reference doc in {name}/references/")
            for rel_ref in rel_link_re.findall(text):
                self.assertTrue((skill_dir / rel_ref).is_file(), f"{name} broken reference link: {rel_ref}")

    def test_offline_kit_allowlists_all_current_skills(self) -> None:
        from inferbench.adapters.packaging.offline_kit_builder import (
            CONTROL_PLANE_REQUIRED_PATHS,
            OFFLINE_KIT_ALLOWLIST,
        )

        actual = {path.name for path in SKILLS_ROOT.iterdir() if path.is_dir()}
        allowed_skill_dirs = {
            entry for entry in OFFLINE_KIT_ALLOWLIST if entry.startswith(".agents/skills/")
        }
        self.assertEqual(
            allowed_skill_dirs,
            {f".agents/skills/{name}" for name in actual},
            "OFFLINE_KIT_ALLOWLIST must add every current .agents/skills directory",
        )
        required_skill_docs = {
            entry for entry in CONTROL_PLANE_REQUIRED_PATHS if entry.startswith(".agents/skills/")
        }
        self.assertEqual(
            required_skill_docs,
            {f".agents/skills/{name}/SKILL.md" for name in actual},
            "CONTROL_PLANE_REQUIRED_PATHS must require every current skill's SKILL.md",
        )

    def test_skills_cover_current_feature_surface(self) -> None:
        self.assertIn("inferbench doctor --strict", _skill_text("inferbench-operator"))
        self.assertIn("inferbench-init", _skill_text("inferbench-operator"))
        self.assertIn("inferbench-observability", _skill_text("inferbench-operator"))
        self.assertIn("inferbench-topology", _skill_text("inferbench-operator"))
        self.assertIn("inferbench-study", _skill_text("inferbench-operator"))

        study = _skill_text("inferbench-study")
        for token in (
            "two_arm_ab",
            "multi_arm_matrix",
            "ofat_orthogonal",
            "multi_track_tournament",
            "/v1/studies",
            "inferbench study create",
            "/validate",
            "interactive-intake-protocol.md",
            "study-spec-schema-and-examples.md",
        ):
            self.assertIn(token, study)

        init_skill = _skill_text("inferbench-init")
        for token in (
            "inferbench-installer",
            "doctor --strict",
            "inferbench-service",
            "dsh-client.env",
            "每个远程算力节点",
            "control_url",
        ):
            self.assertIn(token, init_skill)

        fleet = _skill_text("inferbench-fleet")
        for token in (
            "/v1/nodes/agent-packages",
            "/v1/nodes/ssh-test",
            "/v1/nodes/deploy-agent",
            "agent_verified",
            "DELETE /v1/nodes/{node_id}",
            "ssh_password",
            "deploy-agent",
            "control_url",
        ):
            self.assertIn(token, fleet)

        loadgen = _skill_text("inferbench-loadgen")
        self.assertIn("conversation_replay", loadgen)
        self.assertIn(f"{len(BUILTIN_PROFILES)} 个", loadgen)
        self.assertIn(f"{len(ATOM_CATALOG)} 个原子实验", loadgen)
        self.assertIn(f"{len(SCENARIO_RECIPES)} 套场景配方", loadgen)
        for token in ("semantic_scope", "token_count_source", "stream_options.include_usage", "httpx2"):
            self.assertIn(token, loadgen)

        obs = _skill_text("inferbench-observability")
        for token in (
            "/v1/observability/overview",
            "/v1/nodes/{node_id}/observability",
            "/v1/nodes/{node_id}/telemetry",
            "/v1/runs/{run_id}/telemetry",
            "/v1/nodes/{node_id}/telemetry/sampler/start",
            "/v1/nodes/{node_id}/telemetry/sampler/stop",
        ):
            self.assertIn(token, obs)

        topo = _skill_text("inferbench-topology")
        for token in (
            "/v1/topology/global",
            "/v1/topology/changes",
            "/v1/topology/refresh-all",
            "/v1/nodes/{node_id}/topology",
            "/v1/nodes/{node_id}/topology/refresh",
        ):
            self.assertIn(token, topo)

        analysis = _skill_text("inferbench-analysis")
        for token in ("warehouse inspect", "warehouse backup", "evidence verify"):
            self.assertIn(token, analysis)

        qa = _skill_text("inferbench-qa")
        for token in (
            "run-1221-ab-k8s.sh",
            "verify-installer-k8s.sh",
            "verify-offline-kit-arm64.sh",
            "linux-installer-arm64-e2e",
            "cross-arch-agent-e2e",
            "deploy/verify-cross-arch-agent.sh",
            ".github/scripts/verify_cross_arch_agent_delivery.sh",
            "test_doctor_readiness_contract.py",
            "test_ssh_node_deployer.py",
            "test_topology_discovery_and_graph.py",
            "test_control_plane_observability.py",
            "test_self_extracting_installer.py",
            "test_out_of_box_installer.py",
            "test_engine_capability_matrix.py",
            "test_offline_kit_e2e_harness.py",
            "release-assets-and-verification.md",
            "verify_installer_docker.sh",
            "offline-install-smoke",
        ):
            self.assertIn(token, qa)

    def test_installation_skills_cover_all_environments_and_packages(self) -> None:
        init_skill = _skill_text("inferbench-init")
        for token in (
            "installation-scenario-matrix.md",
            "installer-and-env-matrix.md",
            "wheel",
            "sdist",
            "另一架构",
            "inferbench-analysis-macos-arm64-<version>-<date>.tar.gz",
            "--mode all",
            "--service-manager process",
            "--service-manager none",
            "--allow-non-root",
            "--dsh-group",
            "dsh-client.env",
            "inferbench-service",
            "doctor --strict",
            "inferbench-installer-<arch>-<version>-<date>.tar.gz",
            "inferbench-agent-<arch>-<version>-<date>.tar.gz",
            "另一架构完整 Agent",
            "agent-packages",
        ):
            self.assertIn(token, init_skill)

        matrix_path = SKILLS_ROOT / "inferbench-init" / "references" / "installation-scenario-matrix.md"
        self.assertTrue(matrix_path.is_file(), "missing installation scenario matrix")
        matrix = matrix_path.read_text(encoding="utf-8")
        for token in (
            "inferbench-installer-x86_64-<version>-<date>.tar.gz",
            "inferbench-installer-aarch64-<version>-<date>.tar.gz",
            "inferbench-agent-x86_64-<version>-<date>.tar.gz",
            "inferbench-agent-aarch64-<version>-<date>.tar.gz",
            "agent_packages",
            "agent-packages/SHA256SUMS",
            "自动预置",
            "完整独立",
            "inferbench-<version>-py3-none-any.whl",
            "inferbench-<version>.tar.gz",
            "inferbench-analysis-macos-arm64-<version>-<date>.tar.gz",
            "SHA256SUMS",
            "systemd",
            "process",
            "none",
            "--allow-non-root",
            "--dsh-group",
            "verify-installer-k8s.sh",
            "deploy-agent",
            "control_url",
            "每个远程算力节点",
            "bootstrap",
            "升级",
            "回滚",
        ):
            self.assertIn(token, matrix, token)
        for retired in (
            "inferbench-control-x86_64-<date>.tar.gz",
            "inferbench-control-aarch64-<date>.tar.gz",
            "inferbench-offline-kit-x86_64-<date>.tar.gz",
            "inferbench-offline-kit-aarch64-<date>.tar.gz",
        ):
            self.assertNotIn(retired, matrix, f"retired release asset documented: {retired}")

        operator = _skill_text("inferbench-operator")
        for token in (
            "wheel",
            "sdist",
            "macOS",
            "installation-scenario-matrix.md",
            "inferbench-fleet",
            "control_url",
            "每个远程节点",
        ):
            self.assertIn(token, operator, token)

    def test_tool_contract_enums_cover_profiles_recipes_and_categories(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        plan_tool = next(t for t in contract["tools"] if t["name"] == "plan_experiment")
        enum = plan_tool["input_schema"]["properties"]["stages"]["items"]["properties"]["profile"]["enum"]
        self.assertEqual(set(enum), set(BUILTIN_PROFILES) | {"env_probe", "cache_cleanup"})

        compose_tool = next(t for t in contract["tools"] if t["name"] == "compose_experiment")
        recipe_enum = compose_tool["input_schema"]["properties"]["recipe_id"]["enum"]
        self.assertEqual(set(recipe_enum), set(SCENARIO_RECIPES))

        atoms_tool = next(t for t in contract["tools"] if t["name"] == "list_atoms")
        cat_desc = atoms_tool["query_params"]["category"]
        for cat in ATOM_CATEGORIES:
            self.assertIn(cat, cat_desc)

    def test_agent_first_full_route_and_cli_parity(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        all_tools = list(contract["tools"]) + list(contract.get("node_deploy_tools", []))
        self.assertEqual(len(contract["tools"]), 108)
        self.assertEqual(len(contract.get("node_deploy_tools", [])), 10)
        self.assertEqual(len(all_tools), 118)
        self.assertNotIn("cli_wrapper", contract)
        self.assertEqual(_api_subcommand_names(), set())

        contract_routes = {(t["method"].upper(), t["path"]) for t in all_tools}
        expected_routes = _control_api_routes() - INTERNAL_OR_STREAM_ROUTES
        self.assertEqual(
            contract_routes,
            expected_routes,
            f"Missing in contract: {sorted(expected_routes - contract_routes)}; "
            f"Extra in contract: {sorted(contract_routes - expected_routes)}",
        )

        for tool in all_tools:
            self.assertIn(tool["skill"], SKILL_NAMES, tool["name"])
            self.assertNotIn("cli_subcommand", tool, tool["name"])

    def test_overview_and_readme_counts_and_svg_assets(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        total_tools = len(contract["tools"]) + len(contract.get("node_deploy_tools", []))
        overview = OVERVIEW_PATH.read_text(encoding="utf-8")
        self.assertIn("node_deploy_tools", overview)
        self.assertIn(f"{len(BUILTIN_PROFILES)} 个内置 profile", overview)
        self.assertIn(f"{len(ATOM_CATALOG)} 个原子实验", overview)
        self.assertIn(f"{len(SCENARIO_RECIPES)} 套场景配方", overview)
        self.assertIn("inferbench doctor --strict", overview)
        self.assertIn(f"{total_tools} 个 Control Plane 工具", overview)
        self.assertNotIn("73 个 Control Plane 工具", overview)

        readme = README_PATH.read_text(encoding="utf-8")
        self.assertIn(f"{len(BUILTIN_PROFILES)} 个 Profile", readme)
        self.assertIn(f"{len(ATOM_CATALOG)} 个原子实验", readme)
        self.assertIn(f"{len(SCENARIO_RECIPES)} 套场景配方", readme)
        self.assertIn(f"{total_tools} 个工具接口", readme)
        for svg in re.findall(r"docs/assets/[A-Za-z0-9_.-]+\.svg", readme):
            self.assertTrue((REPO_ROOT / svg).is_file(), f"missing README asset: {svg}")

        agents_md_path = REPO_ROOT / "AGENTS.md"
        self.assertTrue(agents_md_path.is_file(), "missing root AGENTS.md")
        agents_md = agents_md_path.read_text(encoding="utf-8")
        for required_repo_token in (
            ".agents/AGENTS.md",
            ".agents/skills/",
            "tool_contract.json",
            f"{total_tools} 个工具",
            "Clean Architecture",
            "变更同步矩阵",
            "inferbench/EGM.md",
            "deploy/EGM.md",
            "ruff check",
            "pytest",
        ):
            self.assertIn(required_repo_token, agents_md)
        for runtime_only_leak in (
            "工作目录放置建议",
            "已有实验导出快照的事后并发",
        ):
            self.assertNotIn(runtime_only_leak, agents_md)

    def test_runtime_agents_md_is_standalone_runtime_guide(self) -> None:
        self.assertTrue(RUNTIME_AGENTS_MD_PATH.is_file(), "missing .agents/AGENTS.md")
        runtime_text = RUNTIME_AGENTS_MD_PATH.read_text(encoding="utf-8")
        for name in sorted(SKILL_NAMES):
            self.assertIn(name, runtime_text)
        for required_runtime_token in (
            "tool_contract.json",
            "INFERBENCH_CONTROL_URL",
            "INFERBENCH_TOKEN",
            "client.env",
            "/v1/me",
            "is_admin",
            "agent-packages",
            "ssh-test",
            "deploy-agent",
            "bootstrap-command",
            "/v1/system/platform-upgrade",
            "/v1/system/upgrade-readiness",
            "/v1/nodes/upgrade-plan",
            "/v1/nodes/upgrade-rollouts",
            "topology/global",
            "Control Plane",
            "Node Agent",
            "handback_v2",
            "If-Match",
            "Idempotency-Key",
            "X-Actor",
            "95s",
            "409 LeaseConflictError",
            "inferbench.db",
        ):
            self.assertIn(required_runtime_token, runtime_text)
        for developer_only in (
            "Clean Architecture",
            "变更同步矩阵",
            "标准验收命令",
            "commit message",
            "GitHub Issue",
            "测试夹具",
            "RFC 5737",
            "OFFLINE_KIT_ALLOWLIST",
            "pytest",
            "ruff",
        ):
            self.assertNotIn(developer_only, runtime_text)

    def test_postrun_snapshot_diagnosis_routing_is_documented(self) -> None:
        runtime_text = RUNTIME_AGENTS_MD_PATH.read_text(encoding="utf-8")
        self.assertIn("已有实验导出快照的事后并发", runtime_text)
        self.assertIn("inferbench-loadgen", runtime_text)
        self.assertIn("inferbench-qa", runtime_text)
        self.assertIn("inferbench-analysis", runtime_text)
        operator = _skill_text("inferbench-operator")
        self.assertIn("已有实验导出快照的事后诊断", operator)
        self.assertIn("$inferbench-loadgen", operator)
        self.assertIn("$inferbench-qa", operator)
        loadgen = _skill_text("inferbench-loadgen")
        self.assertIn("references/metric-audit.md", loadgen)
        metric_audit = SKILLS_ROOT / "inferbench-loadgen" / "references" / "metric-audit.md"
        self.assertTrue(metric_audit.is_file())
        audit_text = metric_audit.read_text(encoding="utf-8")
        for token in ("stage_name", "warmup_requests", "wall_sec", "goodput_rps", "cache_hit_rate", "ignore_criteria=true"):
            self.assertIn(token, audit_text)
        self.assertIn("并发/吞吐/延迟性能归因", _skill_text("inferbench-analysis"))

    def test_tool_contract_admin_and_owner_permissions_match_routes(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        all_tools = list(contract["tools"]) + list(contract.get("node_deploy_tools", []))
        tool_routes = {t["name"]: (t["method"].upper(), t["path"]) for t in all_tools}

        admin_names = list(contract.get("admin_only_tools") or [])
        owner_names = list(contract.get("owner_or_admin_tools") or [])
        self.assertTrue(set(admin_names).issubset(tool_routes))
        self.assertTrue(set(owner_names).issubset(tool_routes))
        self.assertEqual(set(admin_names) & set(owner_names), set())

        route_pat = re.compile(r"@(?:router|app)\.(get|post|put|delete|patch)\(([^)]*)\)", re.S)
        actual_admin_routes: set[tuple[str, str]] = set()
        for fname in (
            "app.py",
            "routes_nodes.py",
            "routes_experiments.py",
            "routes_mirrors.py",
            "routes_observability.py",
            "routes_topology.py",
            "routes_services.py",
            "routes_agent.py",
            "routes_users.py",
            "routes_studies.py",
            "routes_system.py",
        ):
            txt = (CONTROL_API_DIR / fname).read_text(encoding="utf-8")
            for method, args in route_pat.findall(txt):
                path_m = re.search(r'"([^"]+)"', args)
                if not path_m:
                    continue
                if "admin_deps" in args or "node_or_admin_deps" in args:
                    actual_admin_routes.add((method.upper(), path_m.group(1)))
        actual_admin_routes -= INTERNAL_OR_STREAM_ROUTES
        contract_admin_routes = {tool_routes[n] for n in admin_names}
        self.assertEqual(
            contract_admin_routes,
            actual_admin_routes,
            f"Admin routes missing in contract: {sorted(actual_admin_routes - contract_admin_routes)}; "
            f"Extra admin_only_tools in contract: {sorted(contract_admin_routes - actual_admin_routes)}",
        )

        # Every Study route guarded by _require_study_control must be declared in owner_or_admin_tools.
        studies_src = (CONTROL_API_DIR / "routes_studies.py").read_text(encoding="utf-8")
        study_owner_routes: set[tuple[str, str]] = set()
        blocks = re.split(r"(?=\n    @router\.)", studies_src)
        for blk in blocks:
            m = route_pat.search(blk)
            if not m:
                continue
            path_m = re.search(r'"([^"]+)"', m.group(2))
            if path_m and "_require_study_control(" in blk:
                study_owner_routes.add((m.group(1).upper(), path_m.group(1)))
        expected_owner_routes = study_owner_routes | {
            ("POST", "/v1/experiments/{experiment_id}/confirm"),
            ("POST", "/v1/experiments/{experiment_id}/abort"),
            ("POST", "/v1/mirrors/batches/{batch_id}/activate"),
            ("DELETE", "/v1/mirrors/batches/{batch_id}"),
        }
        contract_owner_routes = {tool_routes[n] for n in owner_names}
        self.assertEqual(
            contract_owner_routes,
            expected_owner_routes,
            f"Owner-or-admin routes mismatch: missing={sorted(expected_owner_routes - contract_owner_routes)}, "
            f"extra={sorted(contract_owner_routes - expected_owner_routes)}",
        )

    def test_offline_mirror_tools_have_parameter_schemas(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        tools_by_name = {t["name"]: t for t in contract["tools"]}
        for name in ("create_export", "import_snapshot", "get_mirror_node_telemetry", "get_mirror_service_telemetry", "list_mirror_topology_changes", "list_mirror_events", "list_mirror_linked_experiments", "compare_mirror_batches"):
            self.assertIn(name, tools_by_name, f"missing tool: {name}")
            self.assertTrue(tools_by_name[name].get("query_params") or tools_by_name[name].get("input_schema"), f"{name} must declare parameters for zero-CLI remote agents")

    def test_skills_have_no_escaping_relative_markdown_links(self) -> None:
        escaping_link_re = re.compile(r"\]\(\.\./[^)]+\)")
        violations: list[str] = []
        for md_path in sorted(SKILLS_ROOT.rglob("*.md")):
            text = md_path.read_text(encoding="utf-8")
            matches = escaping_link_re.findall(text)
            if matches:
                violations.append(f"{md_path.relative_to(REPO_ROOT)}: {matches}")
        self.assertEqual(
            violations,
            [],
            f"Skill docs must be self-contained for /v1/agent/skills/{{name}} and zip distribution: {violations}",
        )

    def test_offline_mirror_zero_cli_closed_loop_docs(self) -> None:
        obs_skill = _skill_text("inferbench-observability")
        self.assertIn("/v1/mirrors/import/stage", obs_skill)
        obs_ref = (
            SKILLS_ROOT
            / "inferbench-observability"
            / "references"
            / "offline-export-import-and-mirrors.md"
        ).read_text(encoding="utf-8")
        for token in ("--data-binary", "/v1/mirrors/import/stage", "/v1/mirrors/import/commit", "/v1/mirrors/export", "/v1/mirrors/compare", "application/octet-stream", "/v1/mirrors/batches"):
            self.assertIn(token, obs_ref, f"missing zero-CLI token in offline-export-import-and-mirrors.md: {token}")
        remote_api_ref = (
            SKILLS_ROOT / "inferbench-operator" / "references" / "remote-agent-api.md"
        ).read_text(encoding="utf-8")
        for token in ("--data-binary", "/v1/mirrors/import/stage", "/v1/mirrors/export"):
            self.assertIn(token, remote_api_ref, f"missing zero-CLI token in remote-agent-api.md: {token}")
        analysis_skill = _skill_text("inferbench-analysis")
        self.assertIn("--data-binary", analysis_skill)
        self.assertIn("/v1/mirrors/import/stage", analysis_skill)

    def test_tool_contract_admin_and_owner_permissions_match_live_api(self) -> None:
        import tempfile

        from fastapi.testclient import TestClient

        from inferbench.interfaces.control_api import ControlPlaneService
        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        all_tools = list(contract["tools"]) + list(contract.get("node_deploy_tools", []))
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="admin-tok",
                user_tokens={"user-tok": "Alice"},
                auto_start_fleet_observer=False,
            )
            client = TestClient(create_control_fastapi_app(svc), raise_server_exceptions=False)
            live_admin: set[str] = set()
            for tool in all_tools:
                path = tool["path"]
                for placeholder in (
                    "{node_id}",
                    "{experiment_id}",
                    "{run_id}",
                    "{job_id}",
                    "{export_id}",
                    "{staged_token}",
                    "{batch_id}",
                    "{instance_id}",
                    "{service_id}",
                    "{study_id}",
                    "{arm_ref}",
                    "{track_ref}",
                    "{rollout_id}",
                    "{action}",
                    "{user_id}",
                    "{deploy_id}",
                    "{code_id}",
                ):
                    path = path.replace(placeholder, "x1")
                method = tool["method"].upper()
                resp = client.request(
                    method,
                    path,
                    headers={"X-Cluster-Token": "user-tok", "If-Match": "1", "Idempotency-Key": "k1"},
                    json={} if method in ("POST", "PATCH", "PUT") else None,
                )
                if resp.status_code == 403 and "Administrator" in resp.text:
                    live_admin.add(tool["name"])
        self.assertEqual(set(contract["admin_only_tools"]), live_admin)
        self.assertEqual(
            set(contract["owner_or_admin_tools"]),
            {
                "confirm_experiment",
                "abort_experiment",
                "activate_mirror_batch",
                "delete_mirror_batch",
                "patch_study",
                "preflight_study_arm",
                "confirm_study",
                "resume_study",
                "retry_study_arm",
                "skip_study_arm",
                "abort_study",
                "record_study_waiver",
                "select_study_winner",
                "assemble_study_finals",
                "start_study_s4",
                "promote_study",
                "rollback_study",
            },
        )

    def test_study_skill_examples_only_use_valid_atom_ids_and_body_validate(self) -> None:
        examples_path = SKILLS_ROOT / "inferbench-study" / "references" / "study-spec-schema-and-examples.md"
        examples_text = examples_path.read_text(encoding="utf-8")
        atom_lists = re.findall(r"(?m)^\s*atoms:\s*\[([^\]]+)\]", examples_text)
        self.assertGreaterEqual(len(atom_lists), 4)
        for raw_list in atom_lists:
            for item in re.findall(r'"([^"]+)"|\'([^\']+)\'', raw_list):
                atom_id = item[0] or item[1]
                self.assertIn(atom_id, ATOM_CATALOG, f"Invalid atom_id in Study example: {atom_id}")
        for md_path in sorted((SKILLS_ROOT / "inferbench-study").rglob("*.md")):
            self.assertNotIn("/v1/studies?validate=true", md_path.read_text(encoding="utf-8"), str(md_path))

    def test_skills_and_overview_have_no_stale_counts_or_deleted_cli_refs(self) -> None:
        forbidden = (
            "cmd_api_upgrade.py",
            "run-e2e",
            "deploy-agent --arch",
            "deploy-agent --wait",
            "--target-control-url",
            "112 个",
            "112 工具",
            "111 工具",
            "113 工具",
            "103 个",
            "25 个内置原子",
            "25 个规范",
            "仅 inferbench-analysis + inferbench-qa",
            "仅 `inferbench-analysis` + `inferbench-qa`",
            "只有 `inferbench-analysis` + `inferbench-qa`",
        )
        targets = [RUNTIME_AGENTS_MD_PATH, OVERVIEW_PATH] + sorted(SKILLS_ROOT.rglob("*.md"))
        violations: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for token in forbidden:
                if token in text:
                    violations.append(f"{path.relative_to(REPO_ROOT)}: contains {token!r}")
        self.assertEqual(violations, [], f"Stale references found: {violations}")

        readme_text = README_PATH.read_text(encoding="utf-8")
        for stale in ("89 工具", "89%20Tools"):
            self.assertNotIn(stale, readme_text, f"README.md still has {stale!r}")

        contract_text = CONTRACT_PATH.read_text(encoding="utf-8")
        for stale in ('"25 built-in', '"control_run_id"'):
            self.assertNotIn(stale, contract_text, f"tool_contract.json still has {stale!r}")

        overview = OVERVIEW_PATH.read_text(encoding="utf-8")
        contract = json.loads(contract_text)
        all_tools = list(contract["tools"]) + list(contract.get("node_deploy_tools", []))
        tools_by_name = {t["name"]: t for t in all_tools}
        self.assertNotIn("include_study_arms", tools_by_name["create_export"]["input_schema"]["properties"])
        self.assertIn("include_study_arms", tools_by_name["list_experiments"]["query_params"])
        for name in sorted(SKILL_NAMES):
            self.assertIn(name, overview, f"overview missing skill: {name}")
        for tool in all_tools:
            self.assertIn(f"`{tool['name']}`", overview, f"overview missing tool: {tool['name']}")

        by_skill: dict[str, int] = {}
        for tool in all_tools:
            by_skill[tool["skill"]] = by_skill.get(tool["skill"], 0) + 1
        svg_text = (REPO_ROOT / "docs" / "assets" / "agent-skills-map.svg").read_text(encoding="utf-8")
        for req in ("118 项", "27 原子", "9 配方", "analysis(2)", f"observability({by_skill['inferbench-observability']})"):
            self.assertIn(req, svg_text, f"agent-skills-map.svg missing {req!r}")
        for stale in ("87 项", "111 项", "19 原子", "25 原子", "7 配方", "18 项标准操作"):
            self.assertNotIn(stale, svg_text, f"agent-skills-map.svg still has {stale!r}")
        for sk_name, count in sorted(by_skill.items()):
            marker = f">{sk_name}"
            idx = svg_text.find(marker)
            self.assertNotEqual(idx, -1, f"agent-skills-map.svg missing skill card: {sk_name}")
            next_comment = svg_text.find("<!--", idx)
            card_slice = svg_text[idx : next_comment if next_comment != -1 else len(svg_text)]
            self.assertIn(f"{count} 项标准操作", card_slice, f"agent-skills-map.svg count mismatch for {sk_name}: expected {count}")

    def test_tool_contract_openapi_query_and_body_parity(self) -> None:
        import tempfile
        from pathlib import Path

        from inferbench.interfaces.control_api import ControlPlaneService
        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        all_tools = list(contract["tools"]) + list(contract.get("node_deploy_tools", []))
        tool_names = {t["name"] for t in all_tools}
        admin_set = set(contract.get("admin_only_tools") or [])

        # 1. Verify non-admin tools never claim to require an admin token
        misleading_admin = [
            t["name"]
            for t in all_tools
            if t["name"] not in admin_set
            and re.search(r"requires (?:the |an )?admin token", str(t.get("description") or ""), re.I)
        ]
        self.assertEqual(misleading_admin, [], f"Non-admin tools claim admin token required: {misleading_admin}")

        # 2. Verify agent_first_ui_parity references valid tools & includes recent additions
        ui_parity = contract.get("agent_first_ui_parity") or {}
        for view, cfg in ui_parity.items():
            unknown = set(cfg.get("tools") or []) - tool_names
            self.assertEqual(unknown, set(), f"agent_first_ui_parity[{view}] has unknown tools: {sorted(unknown)}")
        self.assertIn("flush_node_cache", ui_parity["nodes"]["tools"])
        self.assertIn("flush_service_cache", ui_parity["services"]["tools"])
        for tname in ("list_mirror_studies", "get_mirror_study", "get_mirror_study_scorecard"):
            self.assertIn(tname, ui_parity["offline"]["tools"])

        # 3. Verify OpenAPI query params & Pydantic requestBody field parity across all 116 tools
        exempt_body_fields = {"get_bootstrap_command": {"cluster_token"}}
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="t", auto_start_fleet_observer=False)
            app = create_control_fastapi_app(svc)
            openapi = app.openapi()
        schemas = openapi.get("components", {}).get("schemas", {})

        query_drifts: list[str] = []
        body_drifts: list[str] = []
        for t in all_tools:
            method = t["method"].upper()
            path = t["path"]
            spec = (openapi.get("paths") or {}).get(path, {}).get(method.lower())
            self.assertIsNotNone(spec, f"Missing OpenAPI entry for {t['name']} ({method} {path})")
            oa_q = {p["name"] for p in (spec.get("parameters") or []) if p.get("in") == "query"}
            tc_q = set((t.get("query_params") or {}).keys())
            if oa_q != tc_q:
                query_drifts.append(f"{t['name']}: missing={sorted(oa_q - tc_q)} extra={sorted(tc_q - oa_q)}")

            if method in ("POST", "PUT", "PATCH"):
                rb = (
                    ((spec.get("requestBody") or {}).get("content") or {})
                    .get("application/json", {})
                    .get("schema", {})
                )
                if "$ref" in rb:
                    rb = schemas.get(rb["$ref"].split("/")[-1], {})
                elif "anyOf" in rb:
                    for item in rb["anyOf"]:
                        if "$ref" in item:
                            rb = schemas.get(item["$ref"].split("/")[-1], {})
                            break
                oa_b = set((rb.get("properties") or {}).keys()) if isinstance(rb, dict) else set()
                if oa_b:
                    exempt = exempt_body_fields.get(t["name"], set())
                    tc_b = set(((t.get("input_schema") or {}).get("properties") or {}).keys())
                    missing = sorted((oa_b - exempt) - tc_b)
                    extra = sorted(tc_b - oa_b)
                    if missing or extra:
                        body_drifts.append(f"{t['name']}: missing={missing} extra={extra}")

        self.assertEqual(query_drifts, [], f"OpenAPI query param drift: {query_drifts}")
        self.assertEqual(body_drifts, [], f"OpenAPI Pydantic body drift: {body_drifts}")

    def test_skill_docs_and_yaml_utf8_lf_and_openai_yaml_complete(self) -> None:
        agents_root = REPO_ROOT / ".agents"
        for path in sorted(list(agents_root.glob("AGENTS.md")) + list(SKILLS_ROOT.rglob("*.md")) + list(SKILLS_ROOT.rglob("*.yaml"))):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF in {path}")
            raw.decode("utf-8")
        for name in sorted(SKILL_NAMES):
            yaml_text = (SKILLS_ROOT / name / "agents" / "openai.yaml").read_text(encoding="utf-8")
            for key in ("display_name:", "short_description:", "default_prompt:"):
                self.assertIn(key, yaml_text, f"{name}/agents/openai.yaml missing {key}")

if __name__ == "__main__":
    unittest.main()
