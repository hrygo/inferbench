from __future__ import annotations

import hashlib
import importlib.util
import re
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / ".github" / "scripts" / "publish_release_assets.py"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _load_helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("publish_release_assets", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _job(workflow: str, job_id: str) -> str:
    marker = f"\n  {job_id}:\n"
    assert marker in workflow
    after = workflow.split(marker, 1)[1]
    next_job = re.search(r"\n  [a-zA-Z0-9_-]+:\n", after)
    return after if next_job is None else after[: next_job.start()]


def _remote_asset(path: Path) -> dict[str, object]:
    return {
        "name": path.name,
        "size": path.stat().st_size,
        "digest": f"sha256:{hashlib.sha256(path.read_bytes()).hexdigest()}",
    }


def test_publish_uploads_missing_assets_without_clobber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _load_helper()
    asset = tmp_path / "inferbench-1.0.0.tar.gz"
    asset.write_bytes(b"release")
    uploaded = False

    def release_assets(repo: str, tag: str) -> dict[str, dict[str, object]]:
        if not uploaded:
            return {}
        remote = _remote_asset(asset)
        return {str(remote["name"]): remote}

    def run(args: list[str], *, check: bool) -> None:
        nonlocal uploaded
        assert check is True
        assert args[:3] == ["gh", "release", "upload"]
        assert "--clobber" not in args
        uploaded = True

    monkeypatch.setattr(helper, "_release_assets", release_assets)
    monkeypatch.setattr(helper.subprocess, "run", run)

    helper.publish("hrygo/inferbench", "v1.0.0", tmp_path)
    assert uploaded is True


def test_publish_refuses_to_overwrite_different_asset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    helper = _load_helper()
    asset = tmp_path / "inferbench-1.0.0.tar.gz"
    asset.write_bytes(b"new bytes")
    remote = {
        asset.name: {
            "name": asset.name,
            "size": asset.stat().st_size,
            "digest": "sha256:" + "0" * 64,
        }
    }
    monkeypatch.setattr(helper, "_release_assets", lambda repo, tag: remote)
    monkeypatch.setattr(
        helper.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("gh release upload must not run for conflicting assets"),
    )

    with pytest.raises(RuntimeError, match="Refusing to overwrite release asset"):
        helper.publish("hrygo/inferbench", "v1.0.0", tmp_path)


def test_release_workflow_checks_out_repository_before_uploading_assets() -> None:
    workflow = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    publish_job = workflow.split("\n  publish:\n", 1)[1]
    upload_at = publish_job.index("python .github/scripts/publish_release_assets.py")
    checkout_at = publish_job.index("uses: actions/checkout@")
    assert checkout_at < upload_at
    checkout_block = publish_job[checkout_at:upload_at]
    assert "ref: ${{ github.sha }}" in checkout_block
    assert "persist-credentials: false" in checkout_block


def test_workflow_actions_are_pinned_to_commit_shas() -> None:
    uses_pattern = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)(?:\s+#\s*(\S+))?\s*$")
    for workflow_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        for line_number, line in enumerate(workflow_path.read_text(encoding="utf-8").splitlines(), start=1):
            if not re.match(r"^\s*-?\s*uses:", line):
                continue
            match = uses_pattern.match(line)
            assert match is not None, (workflow_path.name, line_number, line)
            target, version = match.groups()
            if target.startswith("./"):
                continue
            _, separator, revision = target.rpartition("@")
            assert separator, (workflow_path.name, line_number, target)
            assert re.fullmatch(r"[0-9a-f]{40}", revision), (
                workflow_path.name,
                line_number,
                target,
            )
            assert version is not None and version.startswith("v"), (
                workflow_path.name,
                line_number,
                "pinned actions must document their release tag",
            )


def test_workflows_default_to_no_token_permissions() -> None:
    for workflow_path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        workflow = workflow_path.read_text(encoding="utf-8")
        assert re.search(r"(?m)^permissions: \{\}$", workflow), workflow_path.name


def test_ci_preserves_required_checks_and_builds_distributions_once() -> None:
    workflow = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    tests_job = _job(workflow, "tests")
    build_job = _job(workflow, "build-python")
    smoke_job = _job(workflow, "inferbench")

    assert "name: Tests (Python ${{ matrix.python-version }})" in tests_job
    assert 'python-version: ["3.12", "3.13"]' in tests_job
    assert "name: InferBench (${{ matrix.extra }})" in smoke_job
    assert "extra: [control, agent, analysis, dev]" in smoke_job
    assert "needs: build-python" in smoke_job
    assert build_job.count("python -m build") == 2
    assert "python -m build" not in smoke_job
    assert "uses: actions/upload-artifact@" in build_job
    assert "uses: actions/download-artifact@" in smoke_job


def test_ci_lints_workflows_shell_scripts_and_web_ui() -> None:
    workflow = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    assert "github.com/rhysd/actionlint/cmd/actionlint@v1.7.12" in workflow
    assert ".github/workflows/*.yml" in workflow
    assert "deploy/*.sh deploy/k8s/*.sh" in workflow
    assert "bash -n" in workflow
    assert "inferbench/interfaces/web_ui/app*.js" in workflow
    assert "node --check" in workflow


def test_release_build_timestamp_is_pinned_for_both_builds() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    distributions_job = _job(workflow, "python-distributions")
    timestamp_step = 'echo "SOURCE_DATE_EPOCH=$(git show -s --format=%ct HEAD)" >> "$GITHUB_ENV"'
    assert timestamp_step in distributions_job
    assert distributions_job.index(timestamp_step) < distributions_job.index("python -m build --sdist --wheel")
    assert 'python -m build --wheel --outdir "$REBUILT_DIR"' in distributions_job
