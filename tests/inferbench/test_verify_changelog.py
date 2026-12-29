from __future__ import annotations

import importlib.util
import re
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


def test_repo_changelog_structure_and_current_version() -> None:
    verifier = _load_verifier()
    from inferbench import __version__

    changelog = REPO_ROOT / "CHANGELOG.md"
    releases = verifier.verify_changelog_structure(changelog)
    assert releases[0][0] == __version__, (
        f"top CHANGELOG section ({releases[0][0]}) must match inferbench.__version__ ({__version__})"
    )
    release_map = dict(releases)
    expected_versions = (
        "0.1.0",
        "1.0.0",
        "1.0.1",
        "1.1.0",
        "1.2.0",
        "1.3.0",
        "1.4.0",
        "1.4.1",
        "1.5.0",
        "1.6.0",
        "1.6.1",
        "1.6.2",
        "1.6.3",
        "1.6.4",
        "2.0.0",
        "2.1.0",
        __version__,
    )
    for ver in expected_versions:
        assert ver in release_map, f"missing version {ver} in CHANGELOG.md"
        date = verifier.verify_changelog_entry(changelog, ver)
        assert date == release_map[ver]

    section_body = verifier.extract_changelog_section(changelog, __version__)
    assert "- " in section_body


@pytest.mark.parametrize(
    ("content_bytes", "target_version", "error_pattern"),
    [
        (
            b"# Changelog\n\n## Unreleased\n\n- pending\n\n## 2.1.0 \xe2\x80\x94 2026-12-28\n\n- item\n",
            "2.3.0",
            "missing a dated heading",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n- pending\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n",
            "2.2.0",
            "at least one non-empty bullet entry",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n- pending\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n### \xe6\x96\xb0\xe5\xa2\x9e\n",
            "2.2.0",
            "at least one non-empty bullet entry",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n- pending\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n-   \n",
            "2.2.0",
            "at least one non-empty bullet entry",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- a\n\n## 2.2.0 \xe2\x80\x94 2026-12-28\n\n- b\n",
            "2.2.0",
            "Duplicate CHANGELOG section",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## 2.2.0 \xe2\x80\x94 2026-02-30\n\n- bad date\n",
            "2.2.0",
            "Invalid calendar date",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## 2.3.0\n\n- missing date\n",
            "2.3.0",
            "Invalid H2 heading",
        ),
        (
            b"# Changelog\n\n## [Unreleased\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- unbalanced unreleased\n",
            "2.2.0",
            "Invalid H2 heading",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## [2.2.0 \xe2\x80\x94 2026-12-29\n\n- unbalanced version\n",
            "2.2.0",
            "Invalid H2 heading",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## 2.3.0-..1 \xe2\x80\x94 2026-12-29\n\n- empty pre ident\n",
            "2.3.0-..1",
            "Invalid H2 heading",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- valid\n",
            "vv2.2.0",
            "missing a dated heading",
        ),
        (
            b"# Changelog\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- missing unreleased\n",
            "2.2.0",
            "exactly one '## Unreleased' heading",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## Unreleased\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- dup unreleased\n",
            "2.2.0",
            "exactly one '## Unreleased' heading",
        ),
        (
            b"# Changelog\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- release first\n\n## Unreleased\n\n- late\n",
            "2.2.0",
            "must appear before all dated release sections",
        ),
        (
            b"# Changelog\n\n## Unreleased\n\n## 2.1.0 \xe2\x80\x94 2026-12-28\n\n- old\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- new\n",
            "2.2.0",
            "strictly descending SemVer order",
        ),
        (
            b"\xef\xbb\xbf# Changelog\n\n## Unreleased\n\n## 2.2.0 \xe2\x80\x94 2026-12-29\n\n- bom\n",
            "2.2.0",
            "UTF-8 BOM",
        ),
        (
            b"# Changelog\r\n\r\n## Unreleased\r\n\r\n## 2.2.0 \xe2\x80\x94 2026-12-29\r\n\r\n- crlf\r\n",
            "2.2.0",
            "LF line endings",
        ),
    ],
)
def test_verify_changelog_fails_closed_on_invalid_cases(
    tmp_path: Path,
    content_bytes: bytes,
    target_version: str,
    error_pattern: str,
) -> None:
    verifier = _load_verifier()
    cl = tmp_path / "CHANGELOG.md"
    cl.write_bytes(content_bytes)
    with pytest.raises(ValueError, match=error_pattern):
        verifier.verify_changelog_entry(cl, target_version)


def test_verify_changelog_prerelease_order_fences_links_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    verifier = _load_verifier()
    cl = tmp_path / "CHANGELOG.md"
    cl.write_text(
        "# 更新日志\n\n"
        "## [Unreleased]\n\n"
        "## 2.3.0 — 2026-12-30\n\n"
        "### 新增\n"
        "- 正式版功能\n\n"
        "```bash\n"
        "## shell comment inside fenced block\n"
        "echo ok\n"
        "```\n\n"
        "## 2.3.0-rc.1 — 2026-12-29\n\n"
        "- 候选版修复\n\n"
        "## [2.2.0] - 2026-12-29\n\n"
        "- 上一正式版\n\n"
        "[2.2.0]: https://example.invalid/releases/v2.2.0\n",
        encoding="utf-8",
    )
    releases = verifier.verify_changelog_structure(cl)
    assert [v for v, _ in releases] == ["2.3.0", "2.3.0-rc.1", "2.2.0"]

    rc = verifier.main(["--changelog", str(cl), "--version", "v2.3.0", "--extract"])
    assert rc == 0
    captured = capsys.readouterr()
    assert "## shell comment inside fenced block" in captured.out
    assert "### 新增\n- 正式版功能" in captured.out

    extracted_last = verifier.extract_changelog_section(cl, "2.2.0")
    assert extracted_last == "- 上一正式版"
    assert "[2.2.0]:" not in extracted_last

    rc_struct = verifier.main(["--changelog", str(cl)])
    assert rc_struct == 0
    assert "3 releases" in capsys.readouterr().out

    with pytest.raises(SystemExit) as exc_missing_ver:
        verifier.main(["--changelog", str(cl), "--extract"])
    assert exc_missing_ver.value.code == 2

    with pytest.raises(SystemExit) as exc_missing_file:
        verifier.main(["--changelog", str(tmp_path / "missing.md")])
    assert "CHANGELOG file not found" in str(exc_missing_file.value.code)


def test_release_workflow_enforces_changelog_gate_safely() -> None:
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    marker = "\n  validate:\n"
    assert marker in workflow
    after = workflow.split(marker, 1)[1]
    next_job = re.search(r"\n  [a-zA-Z0-9_-]+:\n", after)
    validate_job = after if next_job is None else after[: next_job.start()]
    step_marker = "- name: Verify CHANGELOG.md entry for release version"
    assert step_marker in validate_job
    step_block = validate_job.split(step_marker, 1)[1]
    assert "RELEASE_VERSION: ${{ steps.version.outputs.version }}" in step_block
    run_lines = [line for line in step_block.splitlines() if line.strip().startswith("run:")]
    assert len(run_lines) == 1
    assert 'python .github/scripts/verify_changelog.py --version "$RELEASE_VERSION"' in run_lines[0]
    assert "${{" not in run_lines[0]
