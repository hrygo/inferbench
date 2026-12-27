"""Tests for DSH Web Agent closed-loop fixes: S0 preflight export, `inferbench api` HTTP client, and full skill bundling."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
from inferbench.domain.models import ActorKind
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.interfaces.control_api.service import ControlPlaneService


class _FakePreflightTransport:
    def __init__(self, tar_bytes: bytes) -> None:
        self._tar_bytes = tar_bytes

    def collect_preflight(self, node: object) -> bytes:
        return self._tar_bytes


class _FakeUrlResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeUrlResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestDshClosedLoop(unittest.TestCase):
    def test_preflight_collection_is_bundled_into_export(self) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            raw = b"BOOT_IMAGE=/vmlinuz iommu=pt\n"
            info = tarfile.TarInfo(name="node-4_raw/cmdline.txt")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        tar_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), transport=_FakePreflightTransport(tar_bytes))
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            pf = svc.collect_node_preflight("node-4", actor=ActorKind.DSH_AGENT)
            self.assertTrue(pf["filename"].startswith("node-4_203.0.113.234_"))
            self.assertTrue(pf["filename"].endswith("_raw.tar.gz"))
            self.assertEqual(pf["size_bytes"], len(tar_bytes))

            exp_rec = svc.create_mirror_export({"mode": "recent_or_all", "node_ids": ["node-4"]}, actor=ActorKind.DSH_AGENT)
            with tarfile.open(exp_rec["archive_path"], "r:gz") as out_tar:
                names = set(out_tar.getnames())
            self.assertIn(f"preflight/{pf['filename']}", names)
            self.assertNotIn(f"handback_compat/{pf['filename']}", names)

    def test_cli_api_http_client_headers_and_download(self) -> None:
        seen_requests: list[tuple[str, str, dict[str, str]]] = []

        def _fake_urlopen(req: object, timeout: float = 30.0) -> _FakeUrlResponse:
            method = req.get_method()
            url = req.full_url
            headers = {k.lower(): v for k, v in req.header_items()}
            seen_requests.append((method, url, headers))
            if url.endswith("/v1/health"):
                return _FakeUrlResponse(json.dumps({"status": "ok"}).encode("utf-8"))
            if url.endswith("/v1/nodes/node-4/preflight"):
                return _FakeUrlResponse(json.dumps({"node_id": "node-4", "filename": "node-4_raw.tar.gz"}).encode("utf-8"))
            if url.endswith("/v1/mirrors/exports/exp_1/download"):
                return _FakeUrlResponse(b"fake-tar-gz-bytes")
            return _FakeUrlResponse(b"{}")

        with tempfile.TemporaryDirectory() as td, patch("urllib.request.OpenerDirector.open", side_effect=_fake_urlopen):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    [
                        "api",
                        "--control-url",
                        "http://control.local:8800",
                        "--cluster-token",
                        "tok-123",
                        "health",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "ok")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    [
                        "api",
                        "--control-url",
                        "http://control.local:8800",
                        "--cluster-token",
                        "tok-123",
                        "preflight",
                        "--node-id",
                        "node-4",
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out.getvalue())["node_id"], "node-4")

            dl_target = Path(td) / "handback" / "export.tar.gz"
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    [
                        "api",
                        "--control-url",
                        "http://control.local:8800",
                        "--cluster-token",
                        "tok-123",
                        "download-export",
                        "--export-id",
                        "exp_1",
                        "--output",
                        str(dl_target),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(dl_target.read_bytes(), b"fake-tar-gz-bytes")

        self.assertEqual(seen_requests[0][2]["x-cluster-token"], "tok-123")
        self.assertEqual(seen_requests[0][2]["x-actor"], "dsh_agent")

    def test_offline_kit_bundles_exact_agent_skills_snapshot(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            artifacts = OfflineKitBuilder(repo_root).build(arches=("x86_64",), output_dir=Path(td))
            with tarfile.open(artifacts[0].archive_path, "r:gz") as tar:
                names = set(tar.getnames())
                runtime_agents_md = tar.extractfile(".agents/AGENTS.md").read()
                archive_skills = {
                    member.name: hashlib.sha256(tar.extractfile(member).read()).hexdigest()
                    for member in tar.getmembers()
                    if member.isfile() and member.name.startswith(".agents/skills/")
                }
            source_skills = {
                path.relative_to(repo_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (repo_root / ".agents" / "skills").rglob("*")
                if path.is_file()
            }
            self.assertEqual(archive_skills, source_skills)
            self.assertIn("AGENTS.md", names)
            self.assertIn(".agents/AGENTS.md", names)
            self.assertEqual(
                runtime_agents_md,
                (repo_root / ".agents" / "AGENTS.md").read_bytes(),
            )
            self.assertIn("docs/architecture/inference-optimization/inferbench-agent-skills.md", names)
            self.assertIn("docs/architecture/inference-optimization/intel-question-bank-500.md", names)
            self.assertIn("docs/architecture/inference-optimization/intel-question-bank-500.csv", names)
            self.assertIn("docs/architecture/inference-optimization/intel-baseline.md", names)
            self.assertIn("docs/architecture/inference-optimization/intel-baseline.json", names)
            self.assertIn("docs/architecture/inference-optimization/intel-baseline-cases.csv", names)
        self.assertIn("inferbench/adapters/loadgen/profiles/data/builtin_intelligence_464.jsonl", names)

    def test_agent_registrar_registers_heartbeats_and_recovers_from_404(self) -> None:
        from inferbench.interfaces.agent_api.registrar import ControlPlaneRegistrar

        calls: list[tuple[str, str, dict[str, object] | None, dict[str, str]]] = []
        responses = iter([(200, "{}"), (200, "{}"), (404, "not found"), (200, "{}")])

        def fake_request(
            method: str,
            url: str,
            body: dict[str, object] | None,
            headers: dict[str, str],
            timeout: float,
        ) -> tuple[int, str]:
            del timeout
            calls.append((method, url, body, headers))
            return next(responses)

        reg = ControlPlaneRegistrar(
            control_url="http://control.local:8800",
            cluster_token="tok-xyz",
            node_id="node-4",
            host_ip="203.0.113.234",
            agent_port=8810,
            vendor="hygon",
            capabilities_fn=lambda: {"arch": "x86_64", "card_count": 8, "listening_ports": [8000]},
            request_fn=fake_request,
        )
        self.assertTrue(reg.register_once())
        self.assertTrue(reg.heartbeat_once())
        # Third call gets 404 on heartbeat and must transparently re-register
        self.assertTrue(reg.heartbeat_once())
        self.assertEqual([c[1] for c in calls], [
            "http://control.local:8800/v1/nodes/register",
            "http://control.local:8800/v1/nodes/node-4/heartbeat",
            "http://control.local:8800/v1/nodes/node-4/heartbeat",
            "http://control.local:8800/v1/nodes/register",
        ])
        self.assertEqual(calls[0][3]["X-Cluster-Token"], "tok-xyz")

    def test_node_agent_and_control_probe_models(self) -> None:
        from inferbench.domain.models import Arch, NodeCapabilities, Vendor
        from inferbench.interfaces.agent_api.app import NodeAgentService

        class _StubCollector:
            def capabilities(self) -> NodeCapabilities:
                return NodeCapabilities(
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    card_count=8,
                    listening_ports=(8000, 8001),
                )

            def collect(self, **kwargs: object) -> object:  # pragma: no cover
                raise NotImplementedError

            def preflight(self, **kwargs: object) -> Path:  # pragma: no cover
                raise NotImplementedError

        with tempfile.TemporaryDirectory() as td:
            agent = NodeAgentService(
                node_id="node-4",
                cluster_token="tok",
                collector=_StubCollector(),  # type: ignore[arg-type]
                loadgen_router=None,  # type: ignore[arg-type]
                work_root=Path(td),
            )
            res = agent.probe_models(
                fetch_json=lambda url, timeout: {"data": [{"id": "DeepSeek-V4-Flash"}]}
                if ":8000/" in url
                else (_ for _ in ()).throw(ConnectionError("refused"))
            )
            self.assertEqual(res["node_id"], "node-4")
            self.assertEqual(len(res["endpoints"]), 2)
            self.assertTrue(res["endpoints"][0]["ok"])
            self.assertEqual(res["endpoints"][0]["models"], ["DeepSeek-V4-Flash"])
            self.assertFalse(res["endpoints"][1]["ok"])

    def test_bundle_ingestor_deduplicates_preflight_compat_and_writes_multi_node_s0(self) -> None:
        from inferbench.adapters.analysis.bundle_ingestor import BundleIngestor
        from inferbench.interfaces.composition import build_analyze_bundle_use_case

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                payload = b"BOOT_IMAGE=/vmlinuz iommu=pt\n"
                info = tarfile.TarInfo(name="cmdline.txt")
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            svc = ControlPlaneService(state_dir=root / "state", transport=_FakePreflightTransport(buf.getvalue()))
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            svc.register_node({"node_id": "node-5", "host_ip": "203.0.113.235", "vendor": "hygon"})
            svc.collect_node_preflight("node-4")
            svc.collect_node_preflight("node-5")

            exp_rec = svc.create_mirror_export({"mode": "recent_or_all"})
            archive = Path(exp_rec["archive_path"])

            ingested = BundleIngestor().ingest(archive, work_dir=root / "extract")
            # Two nodes -> must NOT be doubled to 4 by handback_compat copies
            self.assertEqual(len(ingested.preflight_tars), 2)

            report, written = build_analyze_bundle_use_case().execute(archive, out_dir=root / "out")
            self.assertEqual(report.summary["s0_count"], 2)
            self.assertIn("s0_md", written)
            per_node_files = [k for k in written if k.startswith("s0_md_")]
            self.assertEqual(len(per_node_files), 2)


if __name__ == "__main__":
    unittest.main()
