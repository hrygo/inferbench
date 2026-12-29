from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / ".github" / "scripts" / "verify_changelog.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _load_verifier() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_changelog", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["verify_changelog"] = module
    spec.loader.exec_module(module)
    return module


def test_repo_changelog_covers_current_package_version_and_all_history() -> None:
    verifier = _load_verifier()
    from inferbench import __version__

    changelog = REPO_ROOT / "CHANGELOG.md"
    for ver in ("0.1.0", "1.0.0", "1.0.1", "1.1.0", "1.2.0", "1.3.0", "1.4.0", "1.4.1", "1.5.0", "1.6.0", "1.6.1", "1.6.2", "1.6.3", "1.6.4", "2.0.0", "2.1.0", __version__):
        date = verifier.verify_changelog_entry(changelog, ver)
        assert len(date) == 10 and date[4] == "-" and date[7] == "-"


def test_verify_changelog_fails_closed_when_missing_or_empty(tmp_path: Path) -> None:
    verifier = _load_verifier()
    cl = tmp_path / "CHANGELOG.md"
    cl.write_text("# Changelog\n\n## Unreleased\n\n- pending\n\n## 2.2.0 — 2026-12-29\n\n### Added\n\n## 2.1.0 — 2026-12-28\n\n- item\n", encoding="utf-8")

    assert verifier.verify_changelog_entry(cl, "v2.1.0") == "2026-12-28"
    with pytest.raises(ValueError, match="missing a dated heading"):
        verifier.verify_changelog_entry(cl, "2.3.0")
    with pytest.raises(ValueError, match="at least one bullet entry"):
        verifier.verify_changelog_entry(cl, "2.2.0")


def test_release_workflow_enforces_changelog_gate() -> None:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "python .github/scripts/verify_changelog.py" in workflow
