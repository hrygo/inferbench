"""Guards that the Agent Skills, skills overview, and tool_contract stay in sync with code."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILLS_ROOT = REPO_ROOT / ".agents" / "skills"
CONTRACT_PATH = REPO_ROOT / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json"
OVERVIEW_PATH = REPO_ROOT / "docs" / "architecture" / "inference-optimization" / "inferbench-agent-skills.md"
ROUTES_NODES_PATH = REPO_ROOT / "inferbench" / "interfaces" / "control_api" / "routes_nodes.py"

SKILL_NAMES = {
    "inferbench-operator",
    "inferbench-fleet",
    "inferbench-loadgen",
    "inferbench-analysis",
    "inferbench-qa",
}


def _skill_text(name: str) -> str:
    return (SKILLS_ROOT / name / "SKILL.md").read_text(encoding="utf-8")


class TestAgentSkillsSync(unittest.TestCase):
    def test_five_skills_have_valid_frontmatter(self) -> None:
        actual = {path.parent.name for path in SKILLS_ROOT.glob("*/SKILL.md")}
        self.assertEqual(actual, SKILL_NAMES)
        for name in sorted(SKILL_NAMES):
            text = _skill_text(name)
            self.assertTrue(text.startswith("---\n"), name)
            frontmatter = text.split("---", 2)[1]
            self.assertIn(f"name: {name}", frontmatter)
            self.assertIn("description:", frontmatter)

    def test_skills_cover_current_feature_surface(self) -> None:
        self.assertIn("inferbench doctor --strict", _skill_text("inferbench-operator"))

        fleet = _skill_text("inferbench-fleet")
        for token in (
            "/v1/nodes/agent-packages",
            "/v1/nodes/ssh-test",
            "/v1/nodes/deploy-agent",
            "agent_verified",
            "DELETE /v1/nodes/{node_id}",
        ):
            self.assertIn(token, fleet)

        loadgen = _skill_text("inferbench-loadgen")
        self.assertIn("conversation_replay", loadgen)
        self.assertIn(f"{len(BUILTIN_PROFILES)} 个", loadgen)

        analysis = _skill_text("inferbench-analysis")
        for token in ("warehouse inspect", "warehouse backup", "evidence verify"):
            self.assertIn(token, analysis)

        qa = _skill_text("inferbench-qa")
        for token in ("run-1221-ab-k8s.sh", "test_doctor_readiness_contract.py", "test_ssh_node_deployer.py"):
            self.assertIn(token, qa)

    def test_tool_contract_profile_enum_covers_builtin_profiles(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        plan_tool = next(t for t in contract["tools"] if t["name"] == "plan_experiment")
        enum = plan_tool["input_schema"]["properties"]["stages"]["items"]["properties"]["profile"]["enum"]
        self.assertEqual(set(enum), set(BUILTIN_PROFILES) | {"env_probe"})

    def test_node_deploy_tools_match_nodes_routes(self) -> None:
        contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
        tools = contract.get("node_deploy_tools", [])
        self.assertEqual(
            {tool["name"] for tool in tools},
            {
                "list_agent_packages",
                "upload_agent_package",
                "test_node_ssh",
                "deploy_node_agent",
                "get_node_agent_deploy",
                "delete_node",
            },
        )
        routes_source = ROUTES_NODES_PATH.read_text(encoding="utf-8")
        for tool in tools:
            self.assertIn(tool["path"], routes_source, tool["name"])

    def test_overview_documents_deploy_tools_and_profile_count(self) -> None:
        overview = OVERVIEW_PATH.read_text(encoding="utf-8")
        self.assertIn("node_deploy_tools", overview)
        self.assertIn(f"{len(BUILTIN_PROFILES)} 个内置 profile", overview)
        self.assertIn("inferbench doctor --strict", overview)


if __name__ == "__main__":
    unittest.main()
