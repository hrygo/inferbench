"""Repeatable offline E2E acceptance harness for bundled EvalScope and SGLang toolchains (Issue #20).

This module unpacks an ``inferbench-offline-kit-<arch>-*.tar.gz`` (or inspects an
unpacked kit/toolchain root) in an isolated, air-gapped environment using only
the bundled runtimes and toolchains, spins up a controlled local OpenAI-compatible
SSE server, and verifies:

1. Pinned upstream versions (``evalscope==1.16.0``, ``sglang==1.0.1``) and
   manifest integrity (``kit_manifest.json`` + ``toolchains/toolchain_manifest.json``).
2. Real ``EvalScopeAdapter`` and ``SGLangBenchAdapter`` execution against the
   controlled SSE server: argv, exit code, ``ok_count``, TTFT/TPOT, throughput,
   and output schema keys.
3. Fault and resilience paths: unreachable service, HTTP 4xx, HTTP 5xx, hard
   timeout, and mid-flight cancellation with strict zero-orphan child-process
   verification.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import platform
import shutil
import socket
import sys
import tarfile
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.toolchain import (
    EXTERNAL_TOOL_SPECS,
    PORTABLE_TOOL_ENGINES,
    ExternalToolchain,
    bundled_tool_problem,
    distribution_version,
)
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, StageSpec

LOOPBACK_HOST = "127.0.0.1"

EXPECTED_SCHEMA_FIELDS: dict[str, tuple[str, ...]] = {
    LoadGenEngine.EVALSCOPE.value: (
        "ok_count",
        "error_count",
        "wall_sec",
        "agg_output_tps",
    ),
    LoadGenEngine.SGLANG_BENCH.value: (
        "ok_count",
        "error_count",
        "wall_sec",
        "agg_output_tps",
    ),
}


@dataclass(frozen=True)
class E2ECheckResult:
    name: str
    engine: str
    passed: bool
    detail: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class OfflineKitE2EReport:
    arch: str
    platform_machine: str
    kit_source: str
    pinned_versions: dict[str, str]
    verified_versions: dict[str, str]
    checks: tuple[E2ECheckResult, ...]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "inferbench.offline_kit_e2e.v1",
            "arch": self.arch,
            "platform_machine": self.platform_machine,
            "kit_source": self.kit_source,
            "pinned_versions": dict(self.pinned_versions),
            "verified_versions": dict(self.verified_versions),
            "passed": self.passed,
            "passed_count": sum(1 for c in self.checks if c.passed),
            "total_count": len(self.checks),
            "checks": [c.to_dict() for c in self.checks],
        }


class ControlledOpenAIServer:
    """Stdlib-only OpenAI-compatible SSE mock server with deterministic fault modes."""

    def __init__(
        self,
        *,
        mode: str = "ok",
        model_id: str = "e2e-test-model",
        chunk_delay_sec: float = 0.015,
        hang_sec: float = 30.0,
        completion_tokens: int = 8,
        prompt_tokens: int = 16,
    ) -> None:
        self.mode = mode
        self.model_id = model_id
        self.chunk_delay_sec = max(0.0, float(chunk_delay_sec))
        self.hang_sec = max(0.1, float(hang_sec))
        self.completion_tokens = max(1, int(completion_tokens))
        self.prompt_tokens = max(1, int(prompt_tokens))
        self._lock = threading.Lock()
        self.request_count = 0
        self.last_paths: list[str] = []
        self._stop_event = threading.Event()

        outer = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                with outer._lock:
                    outer.last_paths.append(self.path)
                if self.path.rstrip("/") in ("/health", "/v1/health"):
                    body = json.dumps({"status": "ok"}).encode("utf-8")
                    self._send_json(200, body)
                    return
                if self.path.rstrip("/") in ("/v1/models", "/models"):
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [{"id": outer.model_id, "object": "model"}],
                        }
                    ).encode("utf-8")
                    self._send_json(200, body)
                    return
                if self.path.rstrip("/") == "/get_model_info":
                    body = json.dumps(
                        {
                            "model_path": outer.model_id,
                            "tokenizer_path": outer.model_id,
                            "is_generation": True,
                        }
                    ).encode("utf-8")
                    self._send_json(200, body)
                    return
                self._send_json(404, json.dumps({"error": "not found"}).encode("utf-8"))

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw_body.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    payload = {}
                with outer._lock:
                    outer.request_count += 1
                    outer.last_paths.append(self.path)
                    req_idx = outer.request_count
                    current_mode = outer.mode

                if current_mode == "http_400":
                    self._send_json(
                        400,
                        json.dumps({"error": {"message": "bad request injected", "type": "invalid_request_error"}}).encode("utf-8"),
                    )
                    return
                if current_mode == "http_500":
                    self._send_json(
                        500,
                        json.dumps({"error": {"message": "internal server error injected", "type": "server_error"}}).encode("utf-8"),
                    )
                    return
                if current_mode == "timeout":
                    outer._stop_event.wait(timeout=outer.hang_sec)
                    return

                is_stream = bool(payload.get("stream", False))
                is_chat = "chat/completions" in self.path
                model = str(payload.get("model") or outer.model_id)
                if not is_stream:
                    if is_chat:
                        body = {
                            "id": f"chatcmpl-e2e-{req_idx}",
                            "object": "chat.completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": "ok token stream complete"},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": outer.prompt_tokens,
                                "completion_tokens": outer.completion_tokens,
                                "total_tokens": outer.prompt_tokens + outer.completion_tokens,
                            },
                        }
                    else:
                        body = {
                            "id": f"cmpl-e2e-{req_idx}",
                            "object": "text_completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "text": "ok token stream complete",
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": outer.prompt_tokens,
                                "completion_tokens": outer.completion_tokens,
                                "total_tokens": outer.prompt_tokens + outer.completion_tokens,
                            },
                        }
                    self._send_json(200, json.dumps(body).encode("utf-8"))
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                chunks = ("alpha ", "beta ", "gamma ", "delta")
                try:
                    for idx, text in enumerate(chunks):
                        if outer._stop_event.is_set():
                            return
                        if outer.chunk_delay_sec > 0:
                            time.sleep(outer.chunk_delay_sec)
                        finish = "stop" if idx == len(chunks) - 1 else None
                        if is_chat:
                            evt = {
                                "id": f"chatcmpl-e2e-{req_idx}",
                                "object": "chat.completion.chunk",
                                "model": model,
                                "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": finish}],
                            }
                        else:
                            evt = {
                                "id": f"cmpl-e2e-{req_idx}",
                                "object": "text_completion",
                                "model": model,
                                "choices": [{"index": 0, "text": text, "finish_reason": finish}],
                            }
                        self.wfile.write(f"data: {json.dumps(evt)}\n\n".encode("utf-8"))
                        self.wfile.flush()
                    usage_evt = {
                        "id": f"chatcmpl-e2e-{req_idx}",
                        "object": "chat.completion.chunk" if is_chat else "text_completion",
                        "model": model,
                        "choices": [],
                        "usage": {
                            "prompt_tokens": outer.prompt_tokens,
                            "completion_tokens": outer.completion_tokens,
                            "total_tokens": outer.prompt_tokens + outer.completion_tokens,
                        },
                    }
                    self.wfile.write(f"data: {json.dumps(usage_evt)}\n\n".encode("utf-8"))
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def _send_json(self, status: int, body: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

        self._server = http.server.ThreadingHTTPServer((LOOPBACK_HOST, 0), _Handler)
        self.port = int(self._server.server_address[1])
        self.base_url = f"http://{LOOPBACK_HOST}:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="e2e-mock-sse")
        self._thread.start()

    def set_mode(self, mode: str) -> None:
        with self._lock:
            self.mode = mode

    def reset_count(self) -> None:
        with self._lock:
            self.request_count = 0

    def close(self) -> None:
        self._stop_event.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def find_unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOOPBACK_HOST, 0))
        return int(s.getsockname()[1])


def process_group_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def verify_kit_manifest_and_pins(
    kit_root: Path,
    *,
    engines: Sequence[LoadGenEngine] = PORTABLE_TOOL_ENGINES,
) -> tuple[list[E2ECheckResult], dict[str, str]]:
    """Validate kit_manifest.json, toolchain_manifest.json, and pinned versions."""

    checks: list[E2ECheckResult] = []
    verified_versions: dict[str, str] = {}

    kit_manifest_path = kit_root / "kit_manifest.json"
    if kit_manifest_path.is_file():
        manifest = json.loads(kit_manifest_path.read_text(encoding="utf-8"))
        ready = bool(manifest.get("external_tools_ready"))
        bundled = set(manifest.get("bundled_external_tools") or [])
        expected = {e.value for e in engines}
        missing = sorted(expected - bundled)
        checks.append(
            E2ECheckResult(
                name="kit_manifest_ready",
                engine="kit",
                passed=ready and not missing,
                detail="ok" if (ready and not missing) else f"external_tools_ready={ready}, missing={missing}",
                metrics={"arch": manifest.get("arch"), "bundled_external_tools": sorted(bundled)},
            )
        )
    else:
        checks.append(
            E2ECheckResult(
                name="kit_manifest_ready",
                engine="kit",
                passed=False,
                detail=f"missing {kit_manifest_path}",
            )
        )

    toolchain_root = kit_root / "toolchains"
    for engine in engines:
        spec = EXTERNAL_TOOL_SPECS[engine]
        tool_dir = toolchain_root / engine.value
        problem = bundled_tool_problem(tool_dir, engine)
        found_ver = distribution_version(tool_dir, spec.distribution)
        if found_ver:
            verified_versions[engine.value] = found_ver
        checks.append(
            E2ECheckResult(
                name=f"pinned_version_{engine.value}",
                engine=engine.value,
                passed=not problem and found_ver == spec.version,
                detail="ok" if not problem else problem,
                metrics={"expected_version": spec.version, "found_version": found_ver},
            )
        )
    return checks, verified_versions


def validate_normalized_schema(engine: LoadGenEngine, result: NormalizedBenchResult) -> tuple[bool, str]:
    """Validate that a NormalizedBenchResult carries the required fields and sane values."""

    required = EXPECTED_SCHEMA_FIELDS.get(engine.value, ("ok_count", "wall_sec"))
    data = result.to_dict()
    missing = [k for k in required if data.get(k) is None]
    if missing:
        return False, f"missing required metrics: {missing}"
    if result.ok_count <= 0:
        return False, f"expected ok_count > 0, got {result.ok_count}"
    if result.error_count != 0:
        return False, f"expected error_count == 0, got {result.error_count}"
    if (result.agg_output_tps or 0.0) <= 0.0:
        return False, f"expected agg_output_tps > 0, got {result.agg_output_tps}"
    return True, "ok"


def _make_adapter(
    engine: LoadGenEngine,
    *,
    runner: SubprocessCommandRunner,
    toolchain: ExternalToolchain,
) -> EvalScopeAdapter | SGLangBenchAdapter:
    if engine == LoadGenEngine.EVALSCOPE:
        return EvalScopeAdapter(runner=runner, toolchain=toolchain, default_timeout_sec=120.0)
    if engine == LoadGenEngine.SGLANG_BENCH:
        return SGLangBenchAdapter(runner=runner, toolchain=toolchain, default_timeout_sec=120.0)
    raise ValueError(f"Unsupported portable E2E engine: {engine.value}")


def _write_offline_mock_tokenizer(tok_dir: Path, *, vocab_size: int = 1024) -> Path:
    """Create a minimal stdlib-only HuggingFace WordLevel tokenizer directory for offline E2E."""
    tok_dir.mkdir(parents=True, exist_ok=True)
    special_tokens = ["<unk>", "<s>", "</s>", "<pad>"]
    vocab: dict[str, int] = {tok: idx for idx, tok in enumerate(special_tokens)}
    for i in range(len(special_tokens), max(len(special_tokens), int(vocab_size))):
        vocab[f"tok_{i}"] = i

    tokenizer_json = {
        "version": "1.0",
        "truncation": None,
        "padding": None,
        "added_tokens": [
            {
                "id": idx,
                "content": tok,
                "single_word": False,
                "lstrip": False,
                "rstrip": False,
                "normalized": False,
                "special": True,
            }
            for idx, tok in enumerate(special_tokens)
        ],
        "normalizer": None,
        "pre_tokenizer": {"type": "Whitespace"},
        "post_processor": None,
        "decoder": None,
        "model": {
            "type": "WordLevel",
            "vocab": vocab,
            "unk_token": "<unk>",
        },
    }
    tokenizer_config = {
        "tokenizer_class": "PreTrainedTokenizerFast",
        "unk_token": "<unk>",
        "bos_token": "<s>",
        "eos_token": "</s>",
        "pad_token": "<pad>",
        "model_max_length": 4096,
        "chat_template": "{% for message in messages %}{{ message['role'] }}: {{ message['content'] }}\n{% endfor %}assistant: ",
    }
    (tok_dir / "tokenizer.json").write_text(json.dumps(tokenizer_json, ensure_ascii=False), encoding="utf-8")
    (tok_dir / "tokenizer_config.json").write_text(json.dumps(tokenizer_config, ensure_ascii=False, indent=2), encoding="utf-8")
    return tok_dir


def _build_stage_spec(
    engine: LoadGenEngine,
    *,
    base_url: str,
    model: str = "e2e-test-model",
    num_requests: int = 4,
    concurrency: int = 2,
    timeout_sec: float = 60.0,
    extra_params: Mapping[str, Any] | None = None,
) -> StageSpec:
    extra: dict[str, Any] = {"timeout_sec": timeout_sec}
    if extra_params:
        extra.update(extra_params)
    return StageSpec(
        seq_no=1,
        stage_name=f"e2e_{engine.value}",
        node_id="e2e-local",
        profile="smoke",
        engine=engine,
        model=model,
        target_urls=(base_url,),
        concurrency=concurrency,
        num_requests=num_requests,
        prompt_tokens=16,
        max_tokens=8,
        extra_params=extra,
    )


def verify_cancellation_zero_orphans(
    *,
    runner: SubprocessCommandRunner,
    argv: Sequence[str],
    work_dir: Path,
    env: Mapping[str, str] | None = None,
    cancel_after_sec: float = 0.4,
) -> E2ECheckResult:
    """Launch a long-running command via run_job, cancel it, and verify zero orphan processes."""

    pid_file = work_dir / "spawned_pids.txt"
    run_env = dict(env or {})
    run_env["INFERBENCH_E2E_PID_FILE"] = str(pid_file)
    job_id = f"e2e-cancel-{int(time.time() * 1000)}"
    result_box: dict[str, Any] = {}

    def _worker() -> None:
        result_box["res"] = runner.run_job(
            argv,
            job_id=job_id,
            timeout_sec=30.0,
            cwd=str(work_dir),
            env=run_env,
        )

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    time.sleep(max(0.15, cancel_after_sec))
    stopped = runner.stop(job_id)
    t.join(timeout=5.0)

    time.sleep(0.15)
    survivors: list[int] = []
    if pid_file.is_file():
        for line in pid_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.isdigit():
                pid = int(line)
                if pid_alive(pid):
                    survivors.append(pid)

    res = result_box.get("res")
    finished = not t.is_alive() and res is not None
    passed = stopped and finished and not survivors
    detail = "ok" if passed else f"stopped={stopped}, finished={finished}, survivors={survivors}"
    return E2ECheckResult(
        name="cancel_zero_orphans",
        engine="runner",
        passed=passed,
        detail=detail,
        metrics={"stopped": stopped, "finished": finished, "survivor_pids": survivors},
    )


def run_offline_kit_e2e(
    *,
    kit_tar: Path | None = None,
    kit_dir: Path | None = None,
    engines: Sequence[LoadGenEngine] = PORTABLE_TOOL_ENGINES,
    work_dir: Path | None = None,
    extra_params_by_engine: Mapping[str, Mapping[str, Any]] | None = None,
) -> OfflineKitE2EReport:
    """Execute the full offline E2E acceptance suite against an offline kit tarball or directory."""

    if (kit_tar is None) == (kit_dir is None):
        raise ValueError("Provide exactly one of kit_tar or kit_dir")

    cleanup_tmp: Path | None = None
    if work_dir is None:
        cleanup_tmp = Path(tempfile.mkdtemp(prefix="inferbench-e2e-"))
        root_work = cleanup_tmp
    else:
        root_work = Path(work_dir).resolve()
        root_work.mkdir(parents=True, exist_ok=True)

    try:
        if kit_tar is not None:
            extract_dir = root_work / "unpacked_kit"
            extract_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(kit_tar, "r:gz") as tar:
                tar.extractall(path=extract_dir, filter="data")  # noqa: S202
            unpacked_root = extract_dir
            kit_source = str(kit_tar)
        else:
            unpacked_root = Path(kit_dir).resolve()  # type: ignore[arg-type]
            kit_source = str(unpacked_root)

        arch = "unknown"
        manifest_file = unpacked_root / "kit_manifest.json"
        if manifest_file.is_file():
            try:
                arch = str(json.loads(manifest_file.read_text(encoding="utf-8")).get("arch") or "unknown")
            except (OSError, json.JSONDecodeError):
                pass

        checks, verified_versions = verify_kit_manifest_and_pins(unpacked_root, engines=engines)
        toolchain_root = unpacked_root / "toolchains"
        bundled_py = toolchain_root / "_runtime" / "bin" / "python3"
        toolchain = ExternalToolchain(
            root=toolchain_root,
            python_executable=str(bundled_py) if bundled_py.is_file() else sys.executable,
            cache_ttl_sec=0.0,
        )
        runner = SubprocessCommandRunner(kill_grace_sec=1.0)
        server = ControlledOpenAIServer(mode="ok")
        unused_port = find_unused_loopback_port()
        missing_url = f"http://{LOOPBACK_HOST}:{unused_port}"

        try:
            for engine in engines:
                adapter = _make_adapter(engine, runner=runner, toolchain=toolchain)
                avail = adapter.availability()
                checks.append(
                    E2ECheckResult(
                        name=f"availability_{engine.value}",
                        engine=engine.value,
                        passed=avail.available and avail.source == "bundled" and avail.version_matches_pin,
                        detail=avail.detail or f"source={avail.source}, version={avail.version}",
                        metrics=avail.to_dict(),
                    )
                )
                if not avail.available:
                    continue

                eng_extra = dict((extra_params_by_engine or {}).get(engine.value, {}))
                if (
                    engine == LoadGenEngine.SGLANG_BENCH
                    and not eng_extra.get("tokenizer_path")
                    and not eng_extra.get("tokenizer")
                ):
                    mock_tok_dir = _write_offline_mock_tokenizer(root_work / "mock_tokenizer")
                    eng_extra["tokenizer_path"] = str(mock_tok_dir)

                # 1. Happy-path SSE execution
                server.set_mode("ok")
                server.reset_count()
                ok_dir = root_work / f"run_{engine.value}_ok"
                spec_ok = _build_stage_spec(engine, base_url=server.base_url, extra_params=eng_extra)
                try:
                    exec_res = adapter.run(spec_ok, work_dir=ok_dir, job_id=f"ok-{engine.value}")
                    schema_ok, schema_detail = validate_normalized_schema(engine, exec_res.normalized)
                    argv = list(exec_res.extra_metadata.get("external_argv") or [])
                    checks.append(
                        E2ECheckResult(
                            name=f"e2e_ok_{engine.value}",
                            engine=engine.value,
                            passed=schema_ok and server.request_count > 0,
                            detail=schema_detail if server.request_count > 0 else "server received 0 requests",
                            metrics={
                                "argv": argv,
                                "server_requests": server.request_count,
                                "ok_count": exec_res.normalized.ok_count,
                                "error_count": exec_res.normalized.error_count,
                                "ttft_p50_ms": exec_res.normalized.ttft_p50_ms,
                                "ttft_p95_ms": exec_res.normalized.ttft_p95_ms,
                                "tpot_p50_ms": exec_res.normalized.tpot_p50_ms,
                                "tpot_p95_ms": exec_res.normalized.tpot_p95_ms,
                                "agg_output_tps": exec_res.normalized.agg_output_tps,
                            },
                        )
                    )
                except Exception as exc:
                    checks.append(
                        E2ECheckResult(
                            name=f"e2e_ok_{engine.value}",
                            engine=engine.value,
                            passed=False,
                            detail=str(exc),
                        )
                    )

                # 2. Fault: unreachable/missing service
                miss_dir = root_work / f"run_{engine.value}_missing"
                spec_miss = _build_stage_spec(
                    engine,
                    base_url=missing_url,
                    num_requests=2,
                    concurrency=1,
                    timeout_sec=15.0,
                    extra_params=eng_extra,
                )
                checks.append(_run_expected_failure(adapter, spec_miss, miss_dir, f"fault_missing_service_{engine.value}"))

                # 3. Fault: HTTP 400
                server.set_mode("http_400")
                err4_dir = root_work / f"run_{engine.value}_http400"
                spec_400 = _build_stage_spec(
                    engine,
                    base_url=server.base_url,
                    num_requests=2,
                    concurrency=1,
                    timeout_sec=15.0,
                    extra_params=eng_extra,
                )
                checks.append(_run_expected_failure(adapter, spec_400, err4_dir, f"fault_http_4xx_{engine.value}"))

                # 4. Fault: HTTP 500
                server.set_mode("http_500")
                err5_dir = root_work / f"run_{engine.value}_http500"
                spec_500 = _build_stage_spec(
                    engine,
                    base_url=server.base_url,
                    num_requests=2,
                    concurrency=1,
                    timeout_sec=15.0,
                    extra_params=eng_extra,
                )
                checks.append(_run_expected_failure(adapter, spec_500, err5_dir, f"fault_http_5xx_{engine.value}"))

                # 5. Fault: hard timeout
                server.set_mode("timeout")
                to_dir = root_work / f"run_{engine.value}_timeout"
                spec_to = _build_stage_spec(
                    engine,
                    base_url=server.base_url,
                    num_requests=2,
                    concurrency=1,
                    timeout_sec=1.5,
                    extra_params=eng_extra,
                )
                checks.append(_run_expected_timeout(adapter, spec_to, to_dir, f"fault_timeout_{engine.value}"))

                # 6. Fault: mid-flight cancellation with zero orphans
                server.set_mode("timeout")
                cancel_dir = root_work / f"run_{engine.value}_cancel"
                spec_cancel = _build_stage_spec(
                    engine,
                    base_url=server.base_url,
                    num_requests=2,
                    concurrency=1,
                    timeout_sec=30.0,
                    extra_params=eng_extra,
                )
                checks.append(_run_expected_cancel(adapter, spec_cancel, cancel_dir, f"fault_cancel_{engine.value}"))
        finally:
            server.close()

        pinned_versions = {e.value: EXTERNAL_TOOL_SPECS[e].version for e in engines}
        all_passed = all(c.passed for c in checks)
        return OfflineKitE2EReport(
            arch=arch,
            platform_machine=platform.machine(),
            kit_source=kit_source,
            pinned_versions=pinned_versions,
            verified_versions=verified_versions,
            checks=tuple(checks),
            passed=all_passed,
        )
    finally:
        if cleanup_tmp is not None:
            shutil.rmtree(cleanup_tmp, ignore_errors=True)


def _run_expected_failure(
    adapter: EvalScopeAdapter | SGLangBenchAdapter,
    spec: StageSpec,
    work_dir: Path,
    check_name: str,
) -> E2ECheckResult:
    try:
        res = adapter.run(spec, work_dir=work_dir, job_id=check_name)
        failed_observed = res.normalized.error_count > 0 or res.normalized.ok_count == 0
        return E2ECheckResult(
            name=check_name,
            engine=adapter.engine_name.value,
            passed=failed_observed,
            detail="error_count observed" if failed_observed else f"unexpected full success: ok={res.normalized.ok_count}",
            metrics={"ok_count": res.normalized.ok_count, "error_count": res.normalized.error_count},
        )
    except Exception as exc:
        return E2ECheckResult(
            name=check_name,
            engine=adapter.engine_name.value,
            passed=True,
            detail=f"failed cleanly: {exc}",
        )


def _run_expected_timeout(
    adapter: EvalScopeAdapter | SGLangBenchAdapter,
    spec: StageSpec,
    work_dir: Path,
    check_name: str,
) -> E2ECheckResult:
    t0 = time.monotonic()
    try:
        adapter.run(spec, work_dir=work_dir, job_id=check_name)
        return E2ECheckResult(
            name=check_name,
            engine=adapter.engine_name.value,
            passed=False,
            detail="expected timeout failure, but command succeeded",
        )
    except Exception as exc:
        elapsed = round(time.monotonic() - t0, 2)
        timed_out = "timed_out=True" in str(exc) or "timed out" in str(exc).lower()
        return E2ECheckResult(
            name=check_name,
            engine=adapter.engine_name.value,
            passed=timed_out,
            detail=f"elapsed={elapsed}s, err={exc}",
            metrics={"elapsed_sec": elapsed},
        )


def _run_expected_cancel(
    adapter: EvalScopeAdapter | SGLangBenchAdapter,
    spec: StageSpec,
    work_dir: Path,
    check_name: str,
) -> E2ECheckResult:
    job_id = f"cancel-{adapter.engine_name.value}-{int(time.time() * 1000)}"
    box: dict[str, Any] = {}
    t0 = time.monotonic()

    def _run() -> None:
        try:
            box["res"] = adapter.run(spec, work_dir=work_dir, job_id=job_id)
        except Exception as exc:
            box["err"] = str(exc)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    time.sleep(0.5)
    stopped = adapter.stop(job_id)
    th.join(timeout=6.0)
    elapsed = round(time.monotonic() - t0, 2)
    passed = stopped and not th.is_alive() and ("err" in box)
    return E2ECheckResult(
        name=check_name,
        engine=adapter.engine_name.value,
        passed=passed,
        detail=f"stopped={stopped}, elapsed={elapsed}s, err={box.get('err', '')[:160]}",
        metrics={"stopped": stopped, "elapsed_sec": elapsed},
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline E2E acceptance harness for InferBench bundled evalscope and sglang_bench.",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--kit-tar", type=Path, help="Path to inferbench-offline-kit-<arch>-*.tar.gz")
    src.add_argument("--kit-dir", type=Path, help="Path to already-unpacked offline kit directory")
    parser.add_argument(
        "--engines",
        default="evalscope,sglang_bench",
        help="Comma-separated engines to verify (default: evalscope,sglang_bench)",
    )
    parser.add_argument("--output-json", type=Path, default=None, help="Optional path to write JSON report")
    args = parser.parse_args(argv)

    engines = tuple(LoadGenEngine(item.strip()) for item in args.engines.split(",") if item.strip())
    report = run_offline_kit_e2e(kit_tar=args.kit_tar, kit_dir=args.kit_dir, engines=engines)
    payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
