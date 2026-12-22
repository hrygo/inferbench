from __future__ import annotations

import hashlib
import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / ".github" / "scripts" / "publish_release_assets.py"


def _load_helper() -> ModuleType:
    spec = importlib.util.spec_from_file_location("publish_release_assets", HELPER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
