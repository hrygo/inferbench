"""Unit and loopback end-to-end tests for gateway-aware DP-rank routing."""

from __future__ import annotations

import http.server
import json
import socket
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen import httpx_engine as httpx_mod
from inferbench.adapters.loadgen.dp_routing import (
    apply_dp_routing,
    compute_dp_rank,
    is_dp_routing_rejection,
    resolve_dp_routing,
)
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec


def _can_bind_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return True
    except OSError:
        return False


class _MockModelOrGatewayServer:
    def __init__(
        self,
        *,
        server_info_status: int = 200,
        dp_size: int = 1,
        reject_dp_once: bool = False,
    ) -> None:
        self.server_info_status = server_info_status
        self.dp_size = dp_size
        self.reject_dp_once = reject_dp_once
        self.rejected_once = False
        self.lock = threading.Lock()
        self.received_payloads: list[dict[str, Any]] = []
        self.received_headers: list[dict[str, str]] = []
        self.info_probes = 0
        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/") == "/get_server_info":
                    with outer.lock:
                        outer.info_probes += 1
                    if outer.server_info_status == 200:
                        body = json.dumps({"dp_size": outer.dp_size}).encode("utf-8")
                        self._send_json(200, body)
                    else:
                        self._send_json(outer.server_info_status, b'{"error":"forbidden"}')
                    return
                self._send_json(404, b'{"error":"not found"}')

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                with outer.lock:
                    outer.received_payloads.append(payload)
                    outer.received_headers.append(hdrs)
                    should_reject = (
                        outer.reject_dp_once
                        and not outer.rejected_once
                        and ("routed_dp_rank" in payload or "x-data-parallel-rank" in hdrs)
                    )
                    if should_reject:
                        outer.rejected_once = True
                if should_reject:
                    self._send_json(503, b'{"error":"DPRoutingUnavailable: rank routing disabled"}')
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                chunk = {
                    "id": "chatcmpl-dp-test",
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}],
                }
                usage = {
                    "id": "chatcmpl-dp-test",
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": {"prompt_tokens": 32, "completion_tokens": 4, "total_tokens": 36},
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.write(f"data: {json.dumps(usage)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

            def _send_json(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


class DPRankRoutingUnitTest(unittest.TestCase):
    def test_resolve_policy_modes(self) -> None:
        p_gw_flag = resolve_dp_routing(
            ["http://example.invalid:8000"],
            {"is_gateway": True},
            probe_fn=lambda *a, **kw: (True, 4),
        )
        self.assertEqual(p_gw_flag.target_kind, "gateway")
        self.assertEqual(p_gw_flag.wire_mode, "none")

        p_gw_probe = resolve_dp_routing(
            ["http://example.invalid:8000"],
            {},
            probe_fn=lambda *a, **kw: (False, 1),
        )
        self.assertEqual(p_gw_probe.target_kind, "gateway")
        self.assertEqual(p_gw_probe.wire_mode, "none")

        p_single = resolve_dp_routing(
            ["http://example.invalid:8000"],
            {},
            probe_fn=lambda *a, **kw: (True, 1),
        )
        self.assertEqual(p_single.target_kind, "direct_single_dp")
        self.assertEqual(p_single.wire_mode, "none")

        p_multi_json = resolve_dp_routing(
            ["http://example.invalid:8000"],
            {},
            probe_fn=lambda *a, **kw: (True, 4),
        )
        self.assertEqual(p_multi_json.target_kind, "direct_multi_dp")
        self.assertEqual(p_multi_json.detected_dp_size, 4)
        self.assertEqual(p_multi_json.wire_mode, "json_body")

        p_multi_hdr = resolve_dp_routing(
            ["http://example.invalid:8000"],
            {"dp_rank_wire_mode": "http_header"},
            probe_fn=lambda *a, **kw: (True, 4),
        )
        self.assertEqual(p_multi_hdr.wire_mode, "http_header")

        p_explicit = resolve_dp_routing(
            ["http://example.invalid:8000"],
            {"dp_size": 4},
            probe_fn=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("probe should be skipped")),
        )
        self.assertEqual(p_explicit.target_kind, "direct_multi_dp")
        self.assertEqual(p_explicit.detected_dp_size, 4)

    def test_apply_dp_routing_and_rejection_detection(self) -> None:
        policy = resolve_dp_routing(["http://example.invalid:8000"], {"dp_size": 4})
        body, headers, injected = apply_dp_routing(
            {"model": "m"},
            {"Content-Type": "application/json"},
            policy=policy,
            session_key="coding_session_001",
        )
        self.assertTrue(injected)
        self.assertEqual(headers["X-Session-Id"], "coding_session_001")
        self.assertEqual(body["routed_dp_rank"], compute_dp_rank("coding_session_001", 4))

        self.assertTrue(is_dp_routing_rejection(503, "DPRoutingUnavailable"))
        self.assertTrue(is_dp_routing_rejection(400, "unknown field routed_dp_rank"))
        self.assertFalse(is_dp_routing_rejection(500, "DPRoutingUnavailable"))


@unittest.skipUnless(_can_bind_loopback(), "loopback TCP socket bind is blocked in sandbox")
class DPRankRoutingEndToEndTest(unittest.TestCase):
    def _run_stage(self, base_url: str, *, extra_params: dict[str, Any], force_urllib: bool = False):
        spec = StageSpec(
            seq_no=1,
            stage_name="dp_test",
            node_id="local",
            profile="coding_long_horizon",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            model="deepseek-v4-flash",
            concurrency=2,
            num_requests=4,
            prompt_tokens=128,
            max_tokens=16,
            target_urls=(base_url,),
            extra_params={"turns_per_user": 2, **extra_params},
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        orig_httpx2 = httpx_mod.httpx2
        if force_urllib:
            httpx_mod.httpx2 = None
        try:
            with tempfile.TemporaryDirectory() as td:
                return engine.run(spec, work_dir=Path(td), job_id="dp-test")
        finally:
            httpx_mod.httpx2 = orig_httpx2

    def test_gateway_skips_dp_rank_and_forwards_session_header(self) -> None:
        srv = _MockModelOrGatewayServer(server_info_status=403, dp_size=4)
        try:
            for use_urllib in (False, True):
                if not use_urllib and httpx_mod.httpx2 is None:
                    continue
                srv.received_payloads.clear()
                srv.received_headers.clear()
                res = self._run_stage(srv.base_url, extra_params={}, force_urllib=use_urllib)
                self.assertEqual(res.normalized.ok_count, 4)
                meta = res.extra_metadata["dp_rank_routing"]
                self.assertEqual(meta["target_kind"], "gateway")
                self.assertEqual(meta["injected_count"], 0)
                for p, h in zip(srv.received_payloads, srv.received_headers, strict=True):
                    self.assertNotIn("routed_dp_rank", p)
                    self.assertNotIn("x-data-parallel-rank", h)
                    self.assertTrue(h.get("x-session-id", "").startswith("coding_session_"))
        finally:
            srv.close()

    def test_direct_multi_dp_injects_rank_and_ignore_eos(self) -> None:
        srv = _MockModelOrGatewayServer(server_info_status=200, dp_size=4)
        try:
            for use_urllib in (False, True):
                if not use_urllib and httpx_mod.httpx2 is None:
                    continue
                srv.received_payloads.clear()
                srv.received_headers.clear()
                res = self._run_stage(srv.base_url, extra_params={"ignore_eos": True}, force_urllib=use_urllib)
                self.assertEqual(res.normalized.ok_count, 4)
                meta = res.extra_metadata["dp_rank_routing"]
                self.assertEqual(meta["target_kind"], "direct_multi_dp")
                self.assertEqual(meta["detected_dp_size"], 4)
                self.assertEqual(meta["injected_count"], 4)
                for p, h in zip(srv.received_payloads, srv.received_headers, strict=True):
                    sid = h["x-session-id"]
                    self.assertEqual(p["routed_dp_rank"], zlib.crc32(sid.encode("utf-8")) % 4)
                    self.assertIs(p["ignore_eos"], True)
        finally:
            srv.close()

    def test_direct_multi_dp_fallback_on_rejection(self) -> None:
        srv = _MockModelOrGatewayServer(server_info_status=200, dp_size=4, reject_dp_once=True)
        try:
            res = self._run_stage(srv.base_url, extra_params={"ignore_eos": True}, force_urllib=True)
            self.assertEqual(res.normalized.ok_count, 4)
            self.assertEqual(res.normalized.error_count, 0)
            meta = res.extra_metadata["dp_rank_routing"]
            self.assertEqual(meta["fallback_count"], 1)
            self.assertTrue(meta["disabled_after_rejection"])
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
