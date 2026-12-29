"""Offline tests for Agent Skills version awareness, atomic sync, rollback, and zero-CLI parity."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from inferbench.interfaces.cli.main import main as cli_main
from inferbench.interfaces.cli.skills_sync import (
    SYNC_STATE_FILENAME,
    sync_remote_skills_bundle,
)
from inferbench.interfaces.control_api.routes_agent import (
    compute_skills_bundle_digest,
    compute_skills_content_sha256,
    format_skills_etag,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SYNC_SCRIPT = REPO_ROOT / ".agents" / "skills" / "inferbench-onboarding" / "scripts" / "sync_skills.py"
VERIFY_SCRIPT = REPO_ROOT / ".github" / "scripts" / "verify_release_skills.py"
BUILD_SCRIPT = REPO_ROOT / ".github" / "scripts" / "build_agent_skills_bundle.py"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_bundle(
    *,
    version: str,
    protocol_version: str = "1.0",
    skills: dict[str, dict[str, str]],
    agents_md: str = "# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n",
    tool_contract: str = '{"tools": []}\n',
    include_digests: bool = True,
    tamper_file: str | None = None,
    manifest_content_override: str | None = None,
    extra_entries: list[tuple[str, bytes, int]] | None = None,
) -> tuple[dict[str, Any], bytes]:
    files_sha: dict[str, str] = {}
    payloads: list[tuple[str, bytes]] = []
    am_bytes = agents_md.encode("utf-8")
    tc_bytes = tool_contract.encode("utf-8")
    payloads.append(("AGENTS.md", am_bytes))
    files_sha["AGENTS.md"] = _sha256(am_bytes)
    payloads.append(("tool_contract.json", tc_bytes))
    files_sha["tool_contract.json"] = _sha256(tc_bytes)
    for skill_name, skill_files in sorted(skills.items()):
        for rel, text in sorted(skill_files.items()):
            arc = f"{skill_name}/{rel}"
            data = text.encode("utf-8")
            payloads.append((arc, data))
            files_sha[arc] = _sha256(data)

    content_sha = compute_skills_content_sha256(files_sha)
    bundle_digest = compute_skills_bundle_digest(
        version=version,
        protocol_version=protocol_version,
        content_sha256=content_sha,
    )
    etag = format_skills_etag(bundle_digest)

    manifest_obj: dict[str, Any] = {
        "schema": "inferbench.agent-skills-bundle.v1",
        "version": version,
        "protocol_version": protocol_version,
        "transport": "http",
        "skills": sorted(skills.keys()),
        "skills_count": len(skills),
        "includes_tool_contract": True,
    }
    if include_digests:
        manifest_obj["content_sha256"] = manifest_content_override or content_sha
        manifest_obj["bundle_digest"] = bundle_digest
        manifest_obj["files_sha256"] = dict(sorted(files_sha.items()))

    remote_manifest: dict[str, Any] = {
        "service": "inferbench-control-plane",
        "version": version,
        "protocol_version": protocol_version,
        "transport": "http",
        "skills_available": True,
        "skills_count": len(skills),
        "skills": [{"name": name, "path": f"/v1/agent/skills/{name}"} for name in sorted(skills.keys())],
    }
    if include_digests:
        remote_manifest["content_sha256"] = content_sha
        remote_manifest["bundle_digest"] = bundle_digest
        remote_manifest["etag"] = etag
        remote_manifest["files_sha256"] = dict(sorted(files_sha.items()))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, data in payloads:
            if tamper_file == arc:
                data = data + b"\nTAMPERED\n"
            zf.writestr(arc, data)
        zf.writestr("manifest.json", json.dumps(manifest_obj, ensure_ascii=False, indent=2) + "\n")
        for arc, data, ext_attr in extra_entries or []:
            info = zipfile.ZipInfo(arc)
            info.external_attr = ext_attr
            zf.writestr(info, data)
    return remote_manifest, buf.getvalue()


class _MockSkillsServer:
    def __init__(self) -> None:
        self.manifest: dict[str, Any] = {}
        self.bundle: bytes = b""
        self.raw_bundle_override: bytes | None = None
        self.bundle_requests = 0
        self.manifest_requests = 0
        self.expected_token = "tok-test-user"

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.headers.get("X-Cluster-Token") != parent.expected_token:
                    self.send_response(401)
                    self.end_headers()
                    return
                etag = str(parent.manifest.get("etag") or "")
                inm = self.headers.get("If-None-Match") or ""
                if self.path == "/v1/agent/manifest":
                    parent.manifest_requests += 1
                    if etag and inm and (inm == etag or etag in inm):
                        self.send_response(304)
                        self.send_header("ETag", etag)
                        self.end_headers()
                        return
                    body = json.dumps(parent.manifest, ensure_ascii=False).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    if etag:
                        self.send_header("ETag", etag)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/v1/agent/bundle":
                    parent.bundle_requests += 1
                    body = parent.raw_bundle_override if parent.raw_bundle_override is not None else parent.bundle
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    if etag:
                        self.send_header("ETag", etag)
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def set_release(self, manifest: dict[str, Any], bundle: bytes) -> None:
        self.manifest = manifest
        self.bundle = bundle
        self.raw_bundle_override = None

    def start(self) -> "_MockSkillsServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _run_tool(mode: str, args: list[str], *, env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
    env = {**os.environ, "INFERBENCH_TOKEN": "tok-test-user", **(env_extra or {})}
    if mode == "script":
        proc = subprocess.run(
            [sys.executable, str(SYNC_SCRIPT), *args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    with (
        mock.patch.dict(os.environ, env, clear=False),
        contextlib.redirect_stdout(stdout_buf),
        contextlib.redirect_stderr(stderr_buf),
    ):
        rc = cli_main(["skills", *args])
    return rc, stdout_buf.getvalue(), stderr_buf.getvalue()


@pytest.mark.parametrize("mode", ["cli", "script"])
def test_full_version_sync_lifecycle_upgrade_drift_304_and_downgrade(tmp_path: Path, mode: str) -> None:
    srv = _MockSkillsServer().start()
    try:
        skills_dir = tmp_path / "ws" / ".agents" / "skills"
        ws_agents = tmp_path / "ws" / "AGENTS.md"
        v1_m, v1_b = _make_bundle(
            version="2.1.0",
            skills={
                "inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# op v1\n"},
                "inferbench-legacy": {"SKILL.md": "---\nname: inferbench-legacy\n---\n# legacy\n"},
            },
            agents_md="# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n# v1\n",
        )
        srv.set_release(v1_m, v1_b)

        # 1. Not installed -> status exits 3 with --exit-code -> sync installs cleanly.
        rc, out, _ = _run_tool(mode, ["status", "--skills-dir", str(skills_dir), "--control-url", srv.url, "--exit-code"])
        assert rc == 3
        assert json.loads(out)["status"] == "not_installed"

        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        res = json.loads(out)
        assert res["synced"] is True
        assert res["version"] == "2.1.0"
        assert res["reload_required"] is True
        assert (skills_dir / SYNC_STATE_FILENAME).is_file()
        assert (skills_dir / "inferbench-legacy" / "SKILL.md").is_file()

        # Keep a user-owned non-inferbench skill directory; it must never be deleted.
        user_skill = skills_dir / "my-custom-skill" / "SKILL.md"
        user_skill.parent.mkdir(parents=True)
        user_skill.write_text("# Keep me\n", encoding="utf-8")
        # Also simulate managed workspace root AGENTS.md.
        ws_agents.write_text((skills_dir / "AGENTS.md").read_text(encoding="utf-8"), encoding="utf-8")

        # 2. Same version & digest -> 304 Not Modified, zero bundle download.
        before_bundles = srv.bundle_requests
        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        res_304 = json.loads(out)
        assert res_304["synced"] is False
        assert res_304["up_to_date"] is True
        assert res_304["http_status"] == 304
        assert srv.bundle_requests == before_bundles

        # 3. Same version content drift -> detected and resynced.
        v1_drift_m, v1_drift_b = _make_bundle(
            version="2.1.0",
            skills={
                "inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# op v1 hotfix\n"},
                "inferbench-legacy": {"SKILL.md": "---\nname: inferbench-legacy\n---\n# legacy\n"},
            },
            agents_md="# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n# v1 hotfix\n",
        )
        srv.set_release(v1_drift_m, v1_drift_b)
        rc, out, _ = _run_tool(mode, ["status", "--skills-dir", str(skills_dir), "--control-url", srv.url, "--exit-code"])
        assert rc == 3
        assert json.loads(out)["status"] == "content_drift"

        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        drift_res = json.loads(out)
        assert drift_res["synced"] is True
        assert drift_res["updated_skills"] == ["inferbench-operator"]
        assert "hotfix" in ws_agents.read_text(encoding="utf-8")

        # 4. Upgrade 2.1.0 -> 2.2.0: removes obsolete inferbench-legacy, keeps custom skill.
        v2_m, v2_b = _make_bundle(
            version="2.2.0",
            skills={
                "inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# op v2\n"},
                "inferbench-new": {"SKILL.md": "---\nname: inferbench-new\n---\n# new\n"},
            },
            agents_md="# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n# v2\n",
        )
        srv.set_release(v2_m, v2_b)
        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        up = json.loads(out)
        assert up["synced"] is True
        assert up["status"] == "upgrade_available"
        assert up["direction"] == "upgrade"
        assert up["added_skills"] == ["inferbench-new"]
        assert up["removed_skills"] == ["inferbench-legacy"]
        assert not (skills_dir / "inferbench-legacy").exists()
        assert (skills_dir / "inferbench-new" / "SKILL.md").is_file()
        assert user_skill.is_file()

        # 5. Switch back to older 2.1.0 server: --no-downgrade blocks; default aligns.
        srv.set_release(v1_m, v1_b)
        rc, out, _ = _run_tool(
            mode,
            ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url, "--no-downgrade"],
        )
        assert rc == 2
        blocked = json.loads(out)
        assert blocked["blocked"] is True
        assert blocked["status"] == "downgrade_required"
        assert blocked["direction"] == "downgrade"

        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        down = json.loads(out)
        assert down["synced"] is True
        assert down["version"] == "2.1.0"
        assert down["direction"] == "downgrade"
    finally:
        srv.stop()


@pytest.mark.parametrize("mode", ["cli", "script"])
def test_integrity_safety_legacy_server_and_guards(tmp_path: Path, mode: str) -> None:
    srv = _MockSkillsServer().start()
    try:
        skills_dir = tmp_path / "ws" / ".agents" / "skills"
        ws_agents = tmp_path / "ws" / "AGENTS.md"
        # User custom AGENTS.md must NOT be overwritten.
        ws_agents.parent.mkdir(parents=True, exist_ok=True)
        ws_agents.write_text("# My Private Project Rules\n", encoding="utf-8")

        v1_m, v1_b = _make_bundle(
            version="2.1.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# good\n"}},
        )
        srv.set_release(v1_m, v1_b)
        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        assert json.loads(out)["warnings"]
        assert ws_agents.read_text(encoding="utf-8") == "# My Private Project Rules\n"

        # Tampered SHA-256 fails and preserves existing skills untouched.
        bad_m, bad_b = _make_bundle(
            version="2.2.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# new\n"}},
            tamper_file="inferbench-operator/SKILL.md",
        )
        srv.set_release(bad_m, bad_b)
        rc, _, err = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 2
        assert "sha256 mismatch" in err
        assert "# good" in (skills_dir / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8")

        # Zip-slip path traversal rejected cleanly.
        slip_m, slip_b = _make_bundle(
            version="2.2.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# new\n"}},
            extra_entries=[("../evil.txt", b"boom", 0)],
        )
        srv.set_release(slip_m, slip_b)
        rc, _, err = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 2
        assert "Unsafe path" in err

        # Symlink entry inside zip rejected cleanly.
        sym_m, sym_b = _make_bundle(
            version="2.2.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# new\n"}},
            extra_entries=[("inferbench-operator/link", b"/etc/passwd", (0o120777 << 16))],
        )
        srv.set_release(sym_m, sym_b)
        rc, _, err = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 2
        assert "Unsafe symlink" in err

        # Legacy server (manifest missing content_sha256 / files_sha256) still compares versions.
        leg_m, leg_b = _make_bundle(
            version="2.3.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# legacy v2.3\n"}},
            include_digests=False,
        )
        srv.set_release(leg_m, leg_b)
        rc, out, _ = _run_tool(mode, ["status", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        st = json.loads(out)
        assert st["remote_legacy_manifest"] is True
        assert st["status"] == "upgrade_available"

        # Refuse overwriting inside an InferBench source repo checkout (without creating a lock file).
        rc, _, err = _run_tool(
            mode,
            ["sync", "--skills-dir", str(REPO_ROOT / ".agents" / "skills"), "--control-url", srv.url],
        )
        assert rc == 2
        assert "source repository" in err
        assert not (REPO_ROOT / ".agents" / ".skills.sync.lock").exists()
    finally:
        srv.stop()


def test_commit_failure_rolls_back_previous_skills(tmp_path: Path) -> None:
    skills_dir = tmp_path / "skills"
    (skills_dir / "inferbench-operator").mkdir(parents=True)
    (skills_dir / "inferbench-operator" / "SKILL.md").write_text("# original\n", encoding="utf-8")
    (skills_dir / "AGENTS.md").write_text("# original agents\n", encoding="utf-8")

    _, bundle_bytes = _make_bundle(
        version="2.2.0",
        skills={"inferbench-operator": {"SKILL.md": "# broken-update\n"}},
    )

    class _Stub:
        def fetch_agent_bundle_bytes(self) -> bytes:
            return bundle_bytes

    with (
        mock.patch("inferbench.interfaces.cli.skills_sync._write_json_atomic", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        sync_remote_skills_bundle(_Stub(), skills_dir)

    assert (skills_dir / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8") == "# original\n"
    assert (skills_dir / "AGENTS.md").read_text(encoding="utf-8") == "# original agents\n"


def test_release_bundle_and_verifier_validate_digests_and_sync_script(tmp_path: Path) -> None:
    b_spec = importlib.util.spec_from_file_location("build_agent_skills_bundle", BUILD_SCRIPT)
    assert b_spec and b_spec.loader
    b_mod = importlib.util.module_from_spec(b_spec)
    b_spec.loader.exec_module(b_mod)
    zip_path = b_mod.build_release_skills_bundle(repo_root=REPO_ROOT, output_dir=tmp_path, version="2.1.0")

    v_spec = importlib.util.spec_from_file_location("verify_release_skills", VERIFY_SCRIPT)
    assert v_spec and v_spec.loader
    v_mod = importlib.util.module_from_spec(v_spec)
    v_spec.loader.exec_module(v_mod)
    skills, _, _, manifest = v_mod._skills_zip_snapshot(zip_path)
    assert ".agents/skills/inferbench-onboarding/scripts/sync_skills.py" in skills
    assert len(str(manifest["content_sha256"])) == 64
    assert len(str(manifest["bundle_digest"])) == 64

    # Check the script itself never accepts --token and never imports inferbench.
    script_text = SYNC_SCRIPT.read_text(encoding="utf-8")
    assert '"--token"' not in script_text
    assert "import inferbench" not in script_text
    assert "from inferbench" not in script_text


def test_release_verifier_rejects_tampered_content_sha_and_bundle_digest(tmp_path: Path) -> None:
    b_spec = importlib.util.spec_from_file_location("build_agent_skills_bundle", BUILD_SCRIPT)
    assert b_spec and b_spec.loader
    b_mod = importlib.util.module_from_spec(b_spec)
    b_spec.loader.exec_module(b_mod)
    good_zip = b_mod.build_release_skills_bundle(repo_root=REPO_ROOT, output_dir=tmp_path / "good", version="2.1.0")

    v_spec = importlib.util.spec_from_file_location("verify_release_skills", VERIFY_SCRIPT)
    assert v_spec and v_spec.loader
    v_mod = importlib.util.module_from_spec(v_spec)
    v_spec.loader.exec_module(v_mod)

    # Construct minimal fake release dir containing 2 agents, 2 installers, and tampered skills zip.
    def _rewrite_manifest(out_zip: Path, mutator: Any) -> None:
        with zipfile.ZipFile(good_zip, "r") as zin, zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "manifest.json":
                    mf = json.loads(data.decode("utf-8"))
                    mutator(mf)
                    data = (json.dumps(mf, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                zout.writestr(item.filename, data)

    def _make_dummy_release(subdir: Path, zip_mutator: Any) -> Path:
        import tarfile

        subdir.mkdir(parents=True, exist_ok=True)
        for prefix in (
            "inferbench-agent-x86_64-2.1.0.tar.gz",
            "inferbench-agent-aarch64-2.1.0.tar.gz",
            "inferbench-installer-x86_64-2.1.0.tar.gz",
            "inferbench-installer-aarch64-2.1.0.tar.gz",
        ):
            with tarfile.open(subdir / prefix, "w:gz") as tf:
                for p in sorted((REPO_ROOT / ".agents" / "skills").rglob("*")):
                    if p.is_file():
                        tf.add(p, arcname=p.relative_to(REPO_ROOT).as_posix())
                tf.add(REPO_ROOT / "AGENTS.md", arcname="AGENTS.md")
                tf.add(REPO_ROOT / ".agents" / "AGENTS.md", arcname=".agents/AGENTS.md")
        _rewrite_manifest(subdir / "inferbench-agent-skills-2.1.0.zip", zip_mutator)
        return subdir

    bad_content_dir = _make_dummy_release(
        tmp_path / "bad_content",
        lambda mf: mf.__setitem__("content_sha256", "0" * 64),
    )
    with pytest.raises(ValueError, match="content_sha256 mismatch"):
        v_mod.verify_release_skills(bad_content_dir, REPO_ROOT)

    bad_bundle_dir = _make_dummy_release(
        tmp_path / "bad_bundle",
        lambda mf: mf.__setitem__("bundle_digest", "f" * 64),
    )
    with pytest.raises(ValueError, match="bundle_digest mismatch"):
        v_mod.verify_release_skills(bad_bundle_dir, REPO_ROOT)


@pytest.mark.parametrize("mode", ["cli", "script"])
def test_workspace_managed_agents_md_drift_detected_and_repaired(tmp_path: Path, mode: str) -> None:
    srv = _MockSkillsServer().start()
    try:
        skills_dir = tmp_path / "ws" / ".agents" / "skills"
        ws_agents = tmp_path / "ws" / "AGENTS.md"
        v1_m, v1_b = _make_bundle(
            version="2.1.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# op\n"}},
            agents_md="# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n# clean\n",
        )
        srv.set_release(v1_m, v1_b)
        rc, _, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        # Seed managed workspace root AGENTS.md, then simulate stale content drift ONLY in root copy.
        ws_agents.write_text("# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n# stale-root\n", encoding="utf-8")

        rc, out, _ = _run_tool(mode, ["status", "--skills-dir", str(skills_dir), "--control-url", srv.url, "--exit-code"])
        assert rc == 3
        st = json.loads(out)
        assert st["status"] == "content_drift"
        assert st["local_modified"] is True
        assert st["action_hint"] == "run_sync"
        assert str(ws_agents.resolve()) in st["drifted_agents_md_paths"]

        rc, out, _ = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 0
        res = json.loads(out)
        assert res["synced"] is True
        assert res["action_hint"] == "reload_skills"
        assert "# clean" in ws_agents.read_text(encoding="utf-8")
    finally:
        srv.stop()


@pytest.mark.parametrize("mode", ["cli", "script"])
def test_zip_quota_guards_reject_oversized_and_too_many_files(tmp_path: Path, mode: str) -> None:
    srv = _MockSkillsServer().start()
    try:
        skills_dir = tmp_path / "ws" / ".agents" / "skills"
        v1_m, v1_b = _make_bundle(
            version="2.1.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# safe\n"}},
        )
        srv.set_release(v1_m, v1_b)
        assert _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])[0] == 0

        # 1. Single uncompressed entry > 4 MiB.
        big_m, big_b = _make_bundle(
            version="2.2.0",
            skills={"inferbench-operator": {"SKILL.md": "A" * (4 * 1024 * 1024 + 1024)}},
        )
        srv.set_release(big_m, big_b)
        rc, _, err = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 2
        assert "safety limit" in err
        assert "# safe" in (skills_dir / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8")

        # 2. Entry count > 512 files.
        many_files = {f"f{i}.md": "x" for i in range(515)}
        many_m, many_b = _make_bundle(version="2.2.0", skills={"inferbench-operator": many_files})
        srv.set_release(many_m, many_b)
        rc, _, err = _run_tool(mode, ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url])
        assert rc == 2
        assert "safety limit" in err
        assert "# safe" in (skills_dir / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8")
    finally:
        srv.stop()


@pytest.mark.parametrize("mode", ["cli", "script"])
def test_best_effort_boundary_and_auth_failures(tmp_path: Path, mode: str) -> None:
    skills_dir = tmp_path / "ws" / ".agents" / "skills"
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")

    # 1. Missing control URL with --best-effort -> exit 0, offline_or_unreachable.
    clean_env = {"INFERBENCH_CONTROL_URL": "", "INFERBENCH_TOKEN": "tok-test-user"}
    rc, out, _ = _run_tool(
        mode,
        ["sync", "--skills-dir", str(skills_dir), "--env-file", str(empty_env), "--best-effort"],
        env_extra=clean_env,
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["status"] == "offline_or_unreachable"
    assert payload["action_hint"] == "continue_offline"
    assert payload["skipped"] is True

    # 2. Unreachable port with --best-effort -> exit 0, offline_or_unreachable.
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    rc, out, _ = _run_tool(
        mode,
        ["sync", "--skills-dir", str(skills_dir), "--control-url", f"http://127.0.0.1:{closed_port}", "--timeout", "1", "--best-effort"],
    )
    assert rc == 0
    assert json.loads(out)["status"] == "offline_or_unreachable"

    # 3. 401 auth failure and tampered SHA-256 must NOT be swallowed by --best-effort.
    srv = _MockSkillsServer().start()
    try:
        v1_m, v1_b = _make_bundle(
            version="2.1.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# ok\n"}},
        )
        srv.set_release(v1_m, v1_b)
        rc, _, err = _run_tool(
            mode,
            ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url, "--best-effort"],
            env_extra={"INFERBENCH_TOKEN": "wrong-token"},
        )
        assert rc == 1
        assert "fix_token" in err

        bad_m, bad_b = _make_bundle(
            version="2.2.0",
            skills={"inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# new\n"}},
            tamper_file="inferbench-operator/SKILL.md",
        )
        srv.set_release(bad_m, bad_b)
        rc, _, err = _run_tool(
            mode,
            ["sync", "--skills-dir", str(skills_dir), "--control-url", srv.url, "--best-effort"],
        )
        assert rc == 2
        assert "sha256 mismatch" in err
    finally:
        srv.stop()


def test_concurrent_sync_lock_safety_and_contract_parity(tmp_path: Path) -> None:
    srv = _MockSkillsServer().start()
    try:
        v1_m, v1_b = _make_bundle(
            version="2.1.0",
            skills={
                "inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# v1\n"},
                "inferbench-onboarding": {"SKILL.md": "---\nname: inferbench-onboarding\n---\n# onb\n"},
            },
        )
        srv.set_release(v1_m, v1_b)

        # Compare core JSON keys between CLI and standalone script.
        cli_dir = tmp_path / "cli" / ".agents" / "skills"
        scr_dir = tmp_path / "scr" / ".agents" / "skills"
        rc_cs, out_cs, _ = _run_tool("cli", ["status", "--skills-dir", str(cli_dir), "--control-url", srv.url])
        rc_ss, out_ss, _ = _run_tool("script", ["status", "--skills-dir", str(scr_dir), "--control-url", srv.url])
        assert rc_cs == rc_ss == 0
        core_status_keys = {"status", "direction", "up_to_date", "action_hint", "version", "content_sha256"}
        assert core_status_keys.issubset(json.loads(out_cs).keys())
        assert core_status_keys.issubset(json.loads(out_ss).keys())

        rc_cy, out_cy, _ = _run_tool("cli", ["sync", "--skills-dir", str(cli_dir), "--control-url", srv.url])
        rc_sy, out_sy, _ = _run_tool("script", ["sync", "--skills-dir", str(scr_dir), "--control-url", srv.url])
        assert rc_cy == rc_sy == 0
        core_sync_keys = {"synced", "up_to_date", "status", "direction", "action_hint", "reload_required", "version", "content_sha256"}
        assert core_sync_keys.issubset(json.loads(out_cy).keys())
        assert core_sync_keys.issubset(json.loads(out_sy).keys())

        # Concurrent two-process sync against the same directory (upgrading to 2.2.0).
        v2_m, v2_b = _make_bundle(
            version="2.2.0",
            skills={
                "inferbench-operator": {"SKILL.md": "---\nname: inferbench-operator\n---\n# v2\n"},
                "inferbench-onboarding": {"SKILL.md": "---\nname: inferbench-onboarding\n---\n# onb v2\n"},
            },
        )
        srv.set_release(v2_m, v2_b)
        shared_dir = tmp_path / "shared" / ".agents" / "skills"
        env = {**os.environ, "INFERBENCH_TOKEN": "tok-test-user", "PYTHONPATH": str(REPO_ROOT)}
        p1 = subprocess.Popen(
            [sys.executable, str(SYNC_SCRIPT), "sync", "--skills-dir", str(shared_dir), "--control-url", srv.url],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-m", "inferbench.interfaces.cli.main", "skills", "sync", "--skills-dir", str(shared_dir), "--control-url", srv.url],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        o1, e1 = p1.communicate(timeout=30)
        o2, e2 = p2.communicate(timeout=30)
        assert p1.returncode == 0, e1
        assert p2.returncode == 0, e2
        r1, r2 = json.loads(o1), json.loads(o2)
        assert r1["up_to_date"] is True and r2["up_to_date"] is True
        assert sum(1 for r in (r1, r2) if r["synced"]) >= 1
        final_manifest = json.loads((shared_dir / "manifest.json").read_text(encoding="utf-8"))
        assert final_manifest["version"] == "2.2.0"
        assert final_manifest["content_sha256"] == v2_m["content_sha256"]
    finally:
        srv.stop()


@pytest.mark.parametrize("mode", ["cli", "script"])
def test_real_fastapi_uvicorn_e2e_sync_304_and_live_refresh(tmp_path: Path, mode: str) -> None:
    import socket

    import uvicorn

    from inferbench.interfaces.control_api import ControlPlaneService, routes_agent
    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from tests.inferbench.test_application_usecases import _FakeTransport

    routes_agent.invalidate_skills_snapshot_cache()
    srv_skills = tmp_path / "server-skills"
    (srv_skills / "inferbench-operator").mkdir(parents=True)
    op_md = srv_skills / "inferbench-operator" / "SKILL.md"
    op_md.write_text("---\nname: inferbench-operator\ndescription: live v1\n---\n# live v1\n", encoding="utf-8")
    (srv_skills / "AGENTS.md").write_text("# InferBench 运行时 Agent 指南\n\nGET /v1/agent/manifest\n", encoding="utf-8")

    svc = ControlPlaneService(
        state_dir=tmp_path / "state",
        cluster_token="admin-tok",
        user_tokens={"tok-test-user": "Alice"},
        admin_name="Admin",
        transport=_FakeTransport(),
        auto_start_fleet_observer=False,
    )
    app = create_control_fastapi_app(svc, skills_dir=srv_skills)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app=app, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        import time

        deadline = time.monotonic() + 10.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started, "uvicorn failed to start"
        base_url = f"http://127.0.0.1:{port}"
        local_dir = tmp_path / "client" / ".agents" / "skills"

        rc, out, err = _run_tool(mode, ["sync", "--skills-dir", str(local_dir), "--control-url", base_url])
        assert rc == 0, err
        r_init = json.loads(out)
        assert r_init["synced"] is True
        assert r_init["action_hint"] == "reload_skills"
        assert r_init["server_headers"]["x-inferbench-skills-digest"] == r_init["content_sha256"]

        # Second sync hits 304 Not Modified cleanly.
        rc, out, err = _run_tool(mode, ["sync", "--skills-dir", str(local_dir), "--control-url", base_url])
        assert rc == 0, err
        r_304 = json.loads(out)
        assert r_304["synced"] is False
        assert r_304["http_status"] == 304
        assert r_304["action_hint"] == "up_to_date"

        # Edit server skill file live -> client detects content_drift and auto-updates.
        op_md.write_text("---\nname: inferbench-operator\ndescription: live v2 hotfix\n---\n# live v2 hotfix\n", encoding="utf-8")
        rc, out, err = _run_tool(mode, ["sync", "--skills-dir", str(local_dir), "--control-url", base_url])
        assert rc == 0, err
        r_up = json.loads(out)
        assert r_up["synced"] is True
        assert r_up["status"] == "content_drift"
        assert "live v2 hotfix" in (local_dir / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8")
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()

