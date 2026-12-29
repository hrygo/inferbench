from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import io
import re
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / ".github" / "scripts" / "publish_release_assets.py"
SCRIPTS_DIR = REPO_ROOT / ".github" / "scripts"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
RELEASE_ASSETS = (
    "inferbench-1.0.1-py3-none-any.whl",
    "inferbench-1.0.1.tar.gz",
    "inferbench-agent-skills-1.0.1.zip",
    "inferbench-installer-x86_64-1.0.1-20261222.tar.gz",
    "inferbench-agent-x86_64-1.0.1-20261222.tar.gz",
    "inferbench-installer-aarch64-1.0.1-20261222.tar.gz",
    "inferbench-agent-aarch64-1.0.1-20261222.tar.gz",
    "inferbench-analysis-macos-arm64-1.0.1-20261222.tar.gz",
    "SHA256SUMS",
)


def _load_helper() -> ModuleType:
    return _load_script("publish_release_assets")


def _load_script(module_name: str) -> ModuleType:
    path = SCRIPTS_DIR / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_release_notes_helper() -> ModuleType:
    return _load_script("release_notes")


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
    assert 'python-version: ["3.12", "3.13", "3.14"]' in tests_job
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
    assert ".github/scripts/*.sh" in workflow
    assert "bash -n" in workflow
    assert "inferbench/interfaces/web_ui/app*.js" in workflow
    assert "node --check" in workflow


def test_ci_runs_real_all_in_one_and_per_node_agent_smoke() -> None:
    workflow = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    changes_job = _job(workflow, "changes")
    assert "packaging_e2e" in changes_job
    assert "schedule:" in workflow

    installers_job = _job(workflow, "linux-installers")
    assert "needs: [changes, linux-agents]" in installers_job
    assert "--artifact-profile installer" in installers_job
    assert "--embedded-agent-archive" in installers_job
    assert "--runtime-dir" in installers_job
    assert "--pydeps-dir" in installers_job
    assert "--tool-runtime-dir" in installers_job
    assert "--toolchain-dir" in installers_job
    assert "uv==0.14.0" not in installers_job
    assert "--emit-run" not in installers_job
    assert "--emit-role-archives" not in installers_job
    assert "verify_cross_arch_agent_delivery.sh" in installers_job
    assert "--external-tools portable" in installers_job

    job = _job(workflow, "offline-install-smoke")
    assert "name: Offline installer smoke (x86_64 Docker)" in job
    assert "needs: [changes, linux-agents, linux-installers]" in job
    assert "build-kit" not in job
    assert "inferbench-installer-x86_64-*.tar.gz" in job
    assert "inferbench-agent-x86_64-*.tar.gz" in job
    assert "INFERBENCH_INSTALLER_ARCHIVE" in job
    assert "INFERBENCH_AGENT_ARCHIVE" in job
    assert ".github/scripts/verify_installer_docker.sh" in job

    script_path = SCRIPTS_DIR / "verify_installer_docker.sh"
    assert script_path.is_file()
    script = script_path.read_text(encoding="utf-8")
    assert not re.search(r"\.run\b", script)
    assert "verify-only" not in script
    for token in (
        "INFERBENCH_INSTALLER_ARCHIVE",
        "INFERBENCH_AGENT_ARCHIVE",
        "tar -tzf",
        "--kit-tar",
        "--mode all",
        "upload-agent-package" not in script and "/v1/nodes/agent-packages/upload" in script and "ssh-test" or "ssh-test",
        "/v1/nodes/deploy-agent",
        "control_url",
        "/opt/inferbench/current/runtime/bin/python3",
        "--mode agent",
        "agent_verified",
        "inferbench doctor --strict",
        "node-ssh",
        "node-agent",
        "node_count",
    ):
        assert token in script, token


def test_release_build_timestamp_is_pinned_for_both_builds() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    distributions_job = _job(workflow, "python-distributions")
    timestamp_step = 'echo "SOURCE_DATE_EPOCH=$(git show -s --format=%ct HEAD)" >> "$GITHUB_ENV"'
    assert timestamp_step in distributions_job
    assert distributions_job.index(timestamp_step) < distributions_job.index("python -m build --sdist --wheel")
    assert 'python -m build --wheel --outdir "$REBUILT_DIR"' in distributions_job


def test_release_inventory_documents_every_published_asset() -> None:
    helper = _load_release_notes_helper()
    inventory = helper.render_inventory(RELEASE_ASSETS, "1.0.1")
    rows = [line for line in inventory.splitlines() if line.startswith("| `")]

    assert len(rows) == len(RELEASE_ASSETS)
    for asset in RELEASE_ASSETS:
        matches = [row for row in rows if row.startswith(f"| `{asset}` |")]
        assert len(matches) == 1, asset
        assert matches[0].count("|") >= 4, matches[0]

    installer_rows = [row for row in rows if "inferbench-installer-" in row]
    assert len(installer_rows) == 2
    for installer_row in installer_rows:
        assert "跨架构" in installer_row and "完整 Agent" in installer_row
        assert "P1" in installer_row
    agent_rows = [
        row for row in rows
        if "inferbench-agent-" in row and "inferbench-agent-skills-" not in row
    ]
    assert len(agent_rows) == 2
    skills_rows = [row for row in rows if "inferbench-agent-skills-" in row]
    assert len(skills_rows) == 1
    assert "tool_contract.json" in skills_rows[0] and "manifest.json" in skills_rows[0]
    for agent_row in agent_rows:
        assert "独立" in agent_row and "完整" in agent_row
        assert "11 个 Agent Skills" in agent_row and "AGENTS.md" in agent_row
    assert "offline-kit" not in inventory
    assert "inferbench-control-" not in inventory
    assert "8 个 Skills" not in inventory

    macos_row = next(row for row in rows if "macos-arm64" in row)
    assert "macOS ARM64 / Apple Silicon" in macos_row
    assert "不含原生控制面" in macos_row
    assert not [row for row in rows if ".run" in row]
    assert ".run" in inventory
    assert "Windows" in inventory
    with pytest.raises(ValueError, match="No release-note description registered"):
        helper.describe_asset("inferbench-unknown.whl", "1.0.1")
    with pytest.raises(ValueError, match="No release-note description registered"):
        helper.describe_asset("inferbench-installer-x86_64-20261222.run", "1.0.1")
    with pytest.raises(ValueError, match="No release-note description registered"):
        helper.describe_asset("inferbench-installer-x86_64-20261222.tar.gz", "1.0.1")
    with pytest.raises(ValueError, match="No release-note description registered"):
        helper.describe_asset(
            "inferbench-installer-x86_64-1.4.1-20261222.tar.gz", "1.0.1"
        )
    for legacy in (
        "inferbench-offline-kit-x86_64-20261222.tar.gz",
        "inferbench-control-aarch64-20261222.tar.gz",
    ):
        with pytest.raises(ValueError, match="No release-note description registered"):
            helper.describe_asset(legacy, "1.0.1")


def test_release_inventory_merge_is_marked_and_idempotent() -> None:
    helper = _load_release_notes_helper()
    inventory = helper.render_inventory(RELEASE_ASSETS, "1.0.1")
    original = "## InferBench v1.0.1\n\n- human-authored note\n"

    merged = helper.merge_inventory(original, inventory)
    assert merged.startswith(original.rstrip())
    assert merged.endswith("\n")
    assert merged.count(helper.INVENTORY_START) == 1
    assert merged.count(helper.INVENTORY_END) == 1
    assert helper.merge_inventory(merged, inventory) == merged

    with pytest.raises(ValueError, match="malformed generated-inventory markers"):
        helper.merge_inventory(f"{helper.INVENTORY_START}\nincomplete", inventory)


def test_update_release_notes_uses_verified_assets_and_preserves_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    helper = _load_release_notes_helper()
    for asset in RELEASE_ASSETS:
        (tmp_path / asset).write_bytes(b"asset")
    release = {"body": "# Notes\n\n- keep this text\n", "assets": []}
    edited: dict[str, str] = {}

    monkeypatch.setattr(helper, "fetch_release", lambda repo, tag: release)
    monkeypatch.setattr(
        helper,
        "_edit_release_body",
        lambda repo, tag, body: edited.update(repo=repo, tag=tag, body=body),
    )

    body = helper.update_release_notes(
        "hrygo/inferbench",
        "v1.0.1",
        version="1.0.1",
        directory=tmp_path,
    )

    assert edited == {"repo": "hrygo/inferbench", "tag": "v1.0.1", "body": body}
    assert body.startswith("# Notes\n\n- keep this text")
    for asset in RELEASE_ASSETS:
        assert f"| `{asset}` |" in body


def test_release_workflow_documents_inventory_after_asset_upload() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    publish_job = _job(workflow, "publish")
    upload_at = publish_job.index("python .github/scripts/publish_release_assets.py")
    document_at = publish_job.index("python .github/scripts/release_notes.py")
    assert upload_at < document_at
    document_step = publish_job[document_at:]
    assert "--directory release-assets" in document_step
    assert "--update" in document_step


def test_ci_runs_offline_kit_arm64_e2e_job() -> None:
    workflow = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    job = _job(workflow, "linux-installer-arm64-e2e")
    assert "runs-on: ubuntu-24.04-arm" in job
    assert "needs: [changes, linux-agents, linux-installers]" in job
    assert "build-kit" not in job
    assert "ci-installer-aarch64" in job
    assert "--installer-tar" in job and "--agent-tar" in job
    assert '--agent-tar "${X86_AGENTS[0]}"' in job
    assert "deploy/verify-offline-kit-arm64.sh" in job
    assert "offline-kit-arm64-e2e-report" in job


def test_release_workflow_runs_arm64_offline_e2e_before_publish() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    agents_job = _job(workflow, "linux-agents")
    installers_job = _job(workflow, "installers")
    assert "runner: ubuntu-24.04-arm" in agents_job
    assert "runner: ubuntu-24.04-arm" in installers_job
    assert "--artifact-profile agent" in agents_job
    assert "name: release-agent-${{ matrix.arch }}" in agents_job
    assert "needs: [validate, linux-agents]" in installers_job
    assert "pattern: release-agent-*" in installers_job
    assert "--artifact-profile installer" in installers_job
    assert "--embedded-agent-archive" in installers_job
    assert "deploy/verify-offline-kit-arm64.sh" in installers_job
    assert '--agent-tar "${X86_AGENTS[0]}"' in installers_job
    assert installers_job.index("deploy/verify-offline-kit-arm64.sh") < installers_job.index("uses: actions/upload-artifact@")


def test_release_workflow_emits_role_archives_without_run_installers() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    agents_job = _job(workflow, "linux-agents")
    installers_job = _job(workflow, "installers")
    publish_job = _job(workflow, "publish")

    assert "--emit-run" not in workflow
    assert "--verify-only" not in workflow
    assert "--emit-role-archives" not in workflow
    verify_at = publish_job.index("python .github/scripts/verify_release_assets.py")
    assert "--directory release-assets" in publish_job[verify_at:]
    assert '--version "$RELEASE_VERSION"' in publish_job[verify_at:]
    assert 'needs: [validate, python-distributions, linux-agents, installers, macos-analysis, agent-skills-bundle]' in publish_job
    assert "verify_cross_arch_agent_delivery.sh" in agents_job
    assert "verify_cross_arch_agent_delivery.sh" in installers_job
    assert not re.search(r"inferbench-[a-z]+-[a-z0-9]+-\d{8}\.run", workflow)


def test_release_workflow_macos_job_is_skippable_and_non_blocking() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    macos_job = _job(workflow, "macos-analysis")
    publish_job = _job(workflow, "publish")

    assert "if: ${{ vars.BUILD_MACOS_RELEASE == 'true' }}" in macos_job
    assert "continue-on-error: true" in macos_job
    assert "needs.validate.result == 'success'" in publish_job
    assert "needs.python-distributions.result == 'success'" in publish_job
    assert "needs.linux-agents.result == 'success'" in publish_job
    assert "needs.installers.result == 'success'" in publish_job
    assert "needs.macos-analysis.result == 'skipped'" in publish_job
    assert "needs.macos-analysis.result == 'failure'" in publish_job
    assert "needs.macos-analysis.result == 'cancelled'" in publish_job

    helper = _load_release_notes_helper()
    without_macos = [asset for asset in RELEASE_ASSETS if "macos-arm64" not in asset]
    inventory = helper.render_inventory(without_macos, "1.0.1")
    assert "macos-arm64" not in inventory
    assert len([line for line in inventory.splitlines() if line.startswith("| `")]) == len(without_macos)


def test_ci_does_not_run_qemu_cross_arch_e2e_job() -> None:
    workflow = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    assert "\n  cross-arch-agent-e2e:\n" not in workflow
    assert "docker/setup-qemu-action" not in workflow

def test_docker_verifiers_allow_arch_ranked_listing_of_the_whole_seed_bank() -> None:
    for relative in (".github/scripts/verify_installer_docker.sh", "deploy/verify-cross-arch-agent.sh"):
        text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        assert 'packages[0]["arch"] == arch' in text, relative
        assert 'assert all(package["arch"] == arch for package in packages)' not in text, relative


def test_cross_arch_verifier_polls_deploy_status_past_single_wait_cap() -> None:
    text = (REPO_ROOT / "deploy" / "verify-cross-arch-agent.sh").read_text(encoding="utf-8")
    assert 'while [[ "$deploy_status" == "running"' in text
    assert "/v1/nodes/deploy-agent/" in text


def test_ci_wheel_smoke_does_not_cache_pip_without_checkout() -> None:
    workflow = (WORKFLOWS_DIR / "ci.yml").read_text(encoding="utf-8")
    smoke_job = _job(workflow, "inferbench")
    assert "if: matrix.extra == 'dev'" in smoke_job
    assert "cache-dependency-path:" not in smoke_job


def test_release_artifacts_bypass_streaming_unzip_and_extract_by_zipfile() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    for job_id, source, destination, expected in (
        ("installers", "agent-artifact-zips", "agent-artifacts", "2"),
    ):
        job = _job(workflow, job_id)
        download_at = job.index("uses: actions/download-artifact@")
        extract_at = job.index(
            "python .github/scripts/extract_downloaded_artifacts.py \\"
        )
        assert extract_at > download_at
        download_block = job[download_at:extract_at]
        assert f"path: {source}" in download_block
        assert "skip-decompress: true" in download_block
        extract_block = job[extract_at:]
        assert f"--source {source}" in extract_block
        assert f"--destination {destination}" in extract_block
        assert f"--expected {expected}" in extract_block

    publish_job = _job(workflow, "publish")
    extract_at = publish_job.index(
        "python .github/scripts/extract_downloaded_artifacts.py \\"
    )
    publish_extract_block = publish_job[extract_at:]
    assert "--source release-asset-zips" in publish_extract_block
    assert "--destination release-assets" in publish_extract_block
    assert "MACOS_RESULT: ${{ needs.macos-analysis.result }}" in publish_job
    assert 'EXPECTED=6' in publish_job
    assert 'EXPECTED=7' in publish_job
    assert 'EXPECTED=6' in publish_job
    assert '--expected "$EXPECTED"' in publish_extract_block


def test_downloaded_artifacts_extractor_verifies_count_and_blocks_traversal(
    tmp_path: Path,
) -> None:
    helper = _load_script("extract_downloaded_artifacts")
    source = tmp_path / "zips"
    destination = tmp_path / "out"
    source.mkdir()
    with zipfile.ZipFile(source / "first.zip", "w") as archive:
        archive.writestr("one.txt", b"one")
        archive.writestr("nested/two.txt", b"two")
    assert helper.extract_downloaded_artifacts(source, destination, expected=1) == 2
    assert (destination / "one.txt").read_bytes() == b"one"
    assert (destination / "nested" / "two.txt").read_bytes() == b"two"

    with pytest.raises(RuntimeError, match="Expected 2 downloaded artifact ZIPs"):
        helper.extract_downloaded_artifacts(source, destination, expected=2)

    bad_source = tmp_path / "bad-zips"
    bad_source.mkdir()
    with zipfile.ZipFile(bad_source / "bad.zip", "w") as archive:
        archive.writestr("../escape.txt", b"bad")
    with pytest.raises(RuntimeError, match="Unsafe member path"):
        helper.extract_downloaded_artifacts(
            bad_source, tmp_path / "bad-out", expected=1
        )


def test_release_agent_download_pattern_selects_only_native_agent_artifacts() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    installers_job = _job(workflow, "installers")
    pattern = re.search(r"^\s+pattern:\s*(\S+)$", installers_job, re.MULTILINE)
    assert pattern is not None
    uploaded: set[str] = set()
    for raw_name in re.findall(r"^\s+name:\s*(release-.+?)\s*$", workflow, re.MULTILINE):
        if "${{ matrix.arch }}" in raw_name:
            for arch in ("x86_64", "aarch64"):
                uploaded.add(raw_name.replace("${{ matrix.arch }}", arch))
        else:
            uploaded.add(raw_name)
    assert "release-skills" in uploaded
    assert "release-agent-skills" not in uploaded
    matched = sorted(
        name for name in uploaded if fnmatch.fnmatchcase(name, pattern.group(1))
    )
    assert matched == ["release-agent-aarch64", "release-agent-x86_64"]


def test_extractor_logs_every_nested_file_with_relative_name_and_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    helper = _load_script("extract_downloaded_artifacts")
    source = tmp_path / "zips"
    destination = tmp_path / "out"
    source.mkdir()
    with zipfile.ZipFile(source / "first.zip", "w") as archive:
        archive.writestr("one.txt", b"one")
        archive.writestr("nested/two.txt", b"two")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "extract_downloaded_artifacts.py",
            "--source",
            str(source),
            "--destination",
            str(destination),
            "--expected",
            "1",
        ],
    )

    helper.main()

    stdout = capsys.readouterr().out
    assert "Extracted 2 files from downloaded artifact ZIPs" in stdout
    assert "Extracted files: nested/two.txt (3 bytes), one.txt (3 bytes)" in stdout


_VERSIONED_ASSETS = (
    "inferbench-1.5.0-py3-none-any.whl",
    "inferbench-1.5.0.tar.gz",
    "inferbench-agent-skills-1.5.0.zip",
    "inferbench-installer-x86_64-1.5.0-20261223.tar.gz",
    "inferbench-agent-x86_64-1.5.0-20261223.tar.gz",
    "inferbench-installer-aarch64-1.5.0-20261223.tar.gz",
    "inferbench-agent-aarch64-1.5.0-20261223.tar.gz",
    "inferbench-analysis-macos-arm64-1.5.0-20261223.tar.gz",
)


def test_verify_release_assets_accepts_complete_asset_set(tmp_path: Path) -> None:
    helper = _load_script("verify_release_assets")
    for name in _VERSIONED_ASSETS:
        (tmp_path / name).write_bytes(b"asset")

    assert helper.verify_release_assets(tmp_path, "1.5.0") == sorted(_VERSIONED_ASSETS)

    (tmp_path / "inferbench-analysis-macos-arm64-1.5.0-20261223.tar.gz").unlink()
    assert helper.verify_release_assets(tmp_path, "1.5.0") == sorted(_VERSIONED_ASSETS[:-1])


def test_verify_release_assets_rejects_unrecognized_installer_name(tmp_path: Path) -> None:
    helper = _load_script("verify_release_assets")
    for name in _VERSIONED_ASSETS:
        (tmp_path / name).write_bytes(b"asset")
    (tmp_path / "inferbench-installer-x86_64-1.5.0-20261223.tar.gz").rename(
        tmp_path / "inferbench-installer-x86_64-1.5.0-20261223.tar.gz.bak"
    )

    with pytest.raises(
        ValueError, match="Expected exactly one installer archive for x86_64"
    ) as error:
        helper.verify_release_assets(tmp_path, "1.5.0")
    message = str(error.value)
    assert "all files:" in message
    for name in _VERSIONED_ASSETS:
        assert name in message


def test_verify_release_assets_rejects_missing_or_stale_artifact_versions(
    tmp_path: Path,
) -> None:
    helper = _load_script("verify_release_assets")
    for name in _VERSIONED_ASSETS:
        (tmp_path / name).write_bytes(b"asset")
    installer = tmp_path / "inferbench-installer-x86_64-1.5.0-20261223.tar.gz"
    stale = tmp_path / "inferbench-installer-x86_64-1.4.1-20261223.tar.gz"
    installer.rename(stale)
    with pytest.raises(ValueError, match="Expected exactly one installer archive for x86_64"):
        helper.verify_release_assets(tmp_path, "1.5.0")
    stale.rename(tmp_path / "inferbench-installer-x86_64-20261223.tar.gz")
    with pytest.raises(ValueError, match="Expected exactly one installer archive for x86_64"):
        helper.verify_release_assets(tmp_path, "1.5.0")


def _write_skill_archive(path: Path, files: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in sorted(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))


def _write_release_skill_archives(tmp_path: Path) -> None:
    skills_root = REPO_ROOT / ".agents" / "skills"
    all_skill_files = {
        path.relative_to(REPO_ROOT).as_posix(): path.read_bytes()
        for path in skills_root.rglob("*")
        if path.is_file()
    }
    linux_files = {
        **all_skill_files,
        "AGENTS.md": (REPO_ROOT / "AGENTS.md").read_bytes(),
        ".agents/AGENTS.md": (REPO_ROOT / ".agents" / "AGENTS.md").read_bytes(),
    }
    macos_skills = {
        "inferbench-analysis",
        "inferbench-loadgen",
        "inferbench-observability",
        "inferbench-qa",
        "inferbench-topology",
    }
    macos_files = {
        name: data
        for name, data in all_skill_files.items()
        if name.split("/")[2] in macos_skills
    }
    macos_files[".agents/AGENTS.md"] = (REPO_ROOT / ".agents" / "AGENTS.md").read_bytes()
    for kind in ("agent", "installer"):
        for arch in ("x86_64", "aarch64"):
            _write_skill_archive(
                tmp_path / f"inferbench-{kind}-{arch}-1.5.0-20261223.tar.gz",
                linux_files,
            )
    _write_skill_archive(
        tmp_path / "inferbench-analysis-macos-arm64-1.5.0-20261223.tar.gz",
        macos_files,
    )


def test_verify_release_skills_accepts_exact_tag_snapshot(tmp_path: Path) -> None:
    helper = _load_script("verify_release_skills")
    _write_release_skill_archives(tmp_path)

    verified = helper.verify_release_skills(tmp_path, REPO_ROOT)

    assert len(verified) == 5


def test_verify_release_skills_rejects_changed_or_missing_skill_bytes(tmp_path: Path) -> None:
    helper = _load_script("verify_release_skills")
    _write_release_skill_archives(tmp_path)
    agent = tmp_path / "inferbench-agent-x86_64-1.5.0-20261223.tar.gz"
    skill_files = {
        path.relative_to(REPO_ROOT).as_posix(): path.read_bytes()
        for path in (REPO_ROOT / ".agents" / "skills").rglob("*")
        if path.is_file()
    }
    skill_files["AGENTS.md"] = (REPO_ROOT / "AGENTS.md").read_bytes()
    skill_files[".agents/AGENTS.md"] = (REPO_ROOT / ".agents" / "AGENTS.md").read_bytes()

    changed = dict(skill_files)
    changed[".agents/skills/inferbench-study/SKILL.md"] += b"\nstale\n"
    _write_skill_archive(agent, changed)
    with pytest.raises(ValueError, match="Agent Skills snapshot mismatch"):
        helper.verify_release_skills(tmp_path, REPO_ROOT)

    missing = dict(skill_files)
    missing.pop(".agents/skills/inferbench-study/SKILL.md")
    _write_skill_archive(agent, missing)
    with pytest.raises(ValueError, match="Agent Skills snapshot mismatch"):
        helper.verify_release_skills(tmp_path, REPO_ROOT)

    stale_agents_md = {**skill_files, "AGENTS.md": b"stale agents.md\n"}
    _write_skill_archive(agent, stale_agents_md)
    with pytest.raises(ValueError, match="Agent Skills snapshot mismatch"):
        helper.verify_release_skills(tmp_path, REPO_ROOT)

    stale_runtime_agents_md = {**skill_files, ".agents/AGENTS.md": b"stale runtime agents.md\n"}
    _write_skill_archive(agent, stale_runtime_agents_md)
    with pytest.raises(ValueError, match="Agent Skills snapshot mismatch"):
        helper.verify_release_skills(tmp_path, REPO_ROOT)


def test_release_skill_verifier_macos_scope_matches_builder() -> None:
    helper = _load_script("verify_release_skills")
    from inferbench.adapters.packaging.macos_analysis_builder import ANALYSIS_BUNDLE_ALLOWLIST

    builder_scope = {
        entry.split("/")[2]
        for entry in ANALYSIS_BUNDLE_ALLOWLIST
        if entry.startswith(".agents/skills/")
    }
    assert set(helper.MACOS_SKILL_NAMES) == builder_scope


def test_release_workflow_verifies_tag_skill_snapshot_before_publish() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    publish_job = _job(workflow, "publish")
    verify_at = publish_job.index("python .github/scripts/verify_release_skills.py")
    assert "--directory release-assets" in publish_job[verify_at:]
    assert "--repo-root ." in publish_job[verify_at:]
    assert verify_at < publish_job.index("python .github/scripts/publish_release_assets.py")
    assert verify_at < publish_job.index("Generate SHA-256 checksums")


def test_build_and_verify_release_agent_skills_zip_pure_text(tmp_path: Path) -> None:
    from inferbench import __version__

    builder = _load_script("build_agent_skills_bundle")
    verifier = _load_script("verify_release_skills")
    _write_release_skill_archives(tmp_path)
    out_zip = builder.build_release_skills_bundle(
        repo_root=REPO_ROOT,
        output_dir=tmp_path,
        version=__version__,
    )
    assert out_zip.name == f"inferbench-agent-skills-{__version__}.zip"
    with zipfile.ZipFile(out_zip, "r") as archive:
        assert not any(name.endswith(".whl") for name in archive.namelist())
        assert not any(name.startswith("wheels/") for name in archive.namelist())
    verified = verifier.verify_release_skills(tmp_path, REPO_ROOT)
    assert out_zip.name in verified
    assert len(verified) == 6


def test_wheel_and_skills_bundle_are_fully_decoupled() -> None:
    workflow = (WORKFLOWS_DIR / "release.yml").read_text(encoding="utf-8")
    py_dist_job = _job(workflow, "python-distributions")
    linux_agents_job = _job(workflow, "linux-agents")
    installers_job = _job(workflow, "installers")
    macos_job = _job(workflow, "macos-analysis")
    skills_job = _job(workflow, "agent-skills-bundle")

    # Core wheel/sdist and platform archives must never depend on the skills zip.
    for upstream_job in (py_dist_job, linux_agents_job, installers_job, macos_job):
        assert "agent-skills-bundle" not in upstream_job
        assert "inferbench-agent-skills" not in upstream_job

    # Pure-text skills bundle must never depend on wheels or python-distributions.
    assert "needs: [validate]" in skills_job
    assert "release-python" not in skills_job
    assert ".whl" not in skills_job

    # Verify wheel roots stay strictly scoped to inferbench + dist-info (no .agents/skills/wheels).
    assert 'assert roots - dist_info == {"inferbench"}, roots' in py_dist_job

    # Runtime bundle builder must never bundle or resolve wheels.
    routes_agent = (
        REPO_ROOT / "inferbench" / "interfaces" / "control_api" / "routes_agent.py"
    ).read_text(encoding="utf-8")
    assert "_resolve_cli_wheel" not in routes_agent
    assert "INFERBENCH_CLI_WHEEL_PATH" not in routes_agent
    assert "wheels/" not in routes_agent

    # Verify wheel packaging config (pyproject.toml) never includes .agents or skills zips.
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert ".agents" not in pyproject
    assert "agent-skills" not in pyproject
