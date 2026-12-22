"""Version SSOT contract shared by packaging, health APIs, and the Web UI."""

from __future__ import annotations

import tomllib
from pathlib import Path

import inferbench

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_pyproject_reads_runtime_version_from_package() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["dynamic"] == ["version"]
    assert pyproject["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "inferbench.__version__"
    }


def test_health_openapi_and_node_defaults_use_package_version(tmp_path: Path) -> None:
    from inferbench.domain.models import Arch, Node, Vendor
    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService

    service = ControlPlaneService(state_dir=tmp_path)
    try:
        app = create_control_fastapi_app(service)
        assert service.health()["version"] == inferbench.__version__
        assert app.version == inferbench.__version__
        assert Node(
            node_id="node-version",
            hostname="node-version.example.invalid",
            host_ip="203.0.113.10",
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
        ).agent_version == inferbench.__version__
        registered = service.fleet.register_node(
            node_id="node-version-fleet",
            hostname="node-version-fleet.example.invalid",
            host_ip="203.0.113.11",
        )
        assert registered.agent_version == inferbench.__version__
    finally:
        service.shutdown()


def test_web_ui_reads_version_from_health_instead_of_hardcoding() -> None:
    workspace_js = (
        REPO_ROOT / "inferbench" / "interfaces" / "web_ui" / "app-workspace.js"
    ).read_text(encoding="utf-8")
    index_html = (
        REPO_ROOT / "inferbench" / "interfaces" / "web_ui" / "index.html"
    ).read_text(encoding="utf-8")
    assert "h.version" in workspace_js
    assert "ui.sidebarVersion.textContent = verLabel" in workspace_js
    assert 'id="sidebar-version"' in index_html
    assert '"v1.0.0"' not in workspace_js
    assert '"0.1.0"' not in workspace_js
