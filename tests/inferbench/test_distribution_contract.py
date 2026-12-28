"""Local packaging contract checks mirroring wheel smoke-test imports."""

from __future__ import annotations

import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
INFERBENCH_ROOT = REPO_ROOT / "inferbench"


def test_pyproject_explicit_packages_cover_every_python_package() -> None:
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    configured = set(config["tool"]["setuptools"]["packages"])
    discovered = {"inferbench"}
    for package_dir in INFERBENCH_ROOT.rglob("*"):
        if package_dir.is_dir() and package_dir.name != "__pycache__" and (package_dir / "__init__.py").is_file():
            discovered.add(".".join(package_dir.relative_to(REPO_ROOT).parts))
    assert configured == discovered, {
        "missing_from_pyproject": sorted(discovered - configured),
        "configured_without_package_dir": sorted(configured - discovered),
    }


def test_wheel_package_data_declares_study_assets() -> None:
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    package_data = config["tool"]["setuptools"]["package-data"]
    assert "migrations/*.sql" in package_data["inferbench.adapters.storage"]
    assert "web_ui/*.js" in package_data["inferbench.interfaces"]
    assert (INFERBENCH_ROOT / "adapters" / "storage" / "migrations" / "006_multi_arm_studies.sql").is_file()
    assert (INFERBENCH_ROOT / "interfaces" / "web_ui" / "app-studies.js").is_file()
