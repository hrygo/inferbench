"""Minimal OpenAI-compatible SSE + Prometheus /metrics mock server for local K8s testing."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

DEFAULT_TOKENS = 5
MAX_TOKENS = 2000
TOKEN_DELAY_SEC = min(0.25, max(0.0, float(os.environ.get("MOCK_LLM_TOKEN_DELAY_SEC", "0.01"))))
CACHE_HIT_RATE = 0.91
SHARED_PREFIX_CACHE_RATIO = 0.75

_STATE_LOCK = threading.Lock()
_ACTIVE_REQUESTS = 0
_RETRACTED_TOTAL = 0


def _parse_payload(raw: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _token_budget(payload: dict[str, Any]) -> int:
    raw = payload.get("max_tokens") or payload.get("max_completion_tokens") or DEFAULT_TOKENS
    try:
        return max(1, min(MAX_TOKENS, int(raw)))
    except (TypeError, ValueError):
        return DEFAULT_TOKENS


def _prompt_token_estimate(payload: dict[str, Any]) -> int:
    messages = payload.get("messages")
    if messages is None:
        messages = payload.get("prompt", "")
    text = json.dumps(messages, ensure_ascii=False)
    return max(1, (len(text) + 3) // 4)


def _include_usage(payload: dict[str, Any]) -> bool:
    options = payload.get("stream_options")
    return isinstance(options, dict) and bool(options.get("include_usage"))


def _cached_prompt_tokens(payload: dict[str, Any], text: str, prompt_tokens: int) -> int:
    """Return deterministic response-evidenced cache hits for the warm shared prefix."""

    if "salt=shared-root" not in text or "# Task " not in text:
        return 0
    if not _include_usage(payload):
        return 0
    return min(prompt_tokens, max(1, int(prompt_tokens * SHARED_PREFIX_CACHE_RATIO)))


class MockLLMHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._send_json({"status": "ok"})
            return
        if self.path in {"/v1/models", "/models"}:
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {
                            "id": "mock-model",
                            "object": "model",
                            "created": 0,
                            "owned_by": "inferbench",
                        },
                        {
                            "id": "DeepSeek-V4-Flash",
                            "object": "model",
                            "created": 0,
                            "owned_by": "inferbench",
                        },
                    ],
                }
            )
            return
        if self.path == "/metrics":
            with _STATE_LOCK:
                active = _ACTIVE_REQUESTS
                retracted = _RETRACTED_TOTAL
            body = (
                f"sglang:num_retracted_reqs {retracted}\n"
                f"sglang:cache_hit_rate {CACHE_HIT_RATE}\n"
                "sglang:num_queue_reqs 0\n"
                f"sglang:num_running_reqs {active}\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.endswith("/chat/completions") and not self.path.endswith("/completions"):
            self.send_response(404)
            self.end_headers()
            return
        length = int(self.headers.get("Content-Length") or 0)
        payload_in = _parse_payload(self.rfile.read(length) if length else b"")
        token_budget = _token_budget(payload_in)
        model = str(payload_in.get("model") or "")
        prompt_tokens = _prompt_token_estimate(payload_in)
        if "mock-error" in model:
            self._send_json({"error": {"message": "injected mock upstream failure"}}, status=503)
            return

        global _ACTIVE_REQUESTS, _RETRACTED_TOTAL
        with _STATE_LOCK:
            _ACTIVE_REQUESTS += 1
            if "mock-retract" in model:
                _RETRACTED_TOTAL += 1

        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()

            raw_messages = " ".join(
                str(message.get("content") or "")
                for message in (payload_in.get("messages") or [])
                if isinstance(message, dict)
            )
            native_tool_call = isinstance(payload_in.get("tools"), list) and bool(payload_in.get("tools"))
            if native_tool_call:
                chunks = [
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_mock_0",
                                "type": "function",
                                "function": {"name": "read_file", "arguments": '{"path": "models.py", '},
                            }
                        ]
                    },
                    {
                        "tool_calls": [
                            {
                                "index": 0,
                                "function": {"arguments": '"start_line": 1, "end_line": 80}'},
                            }
                        ]
                    },
                ]
                token_budget = len(chunks)
            elif '"tool"' in raw_messages and '"arguments"' in raw_messages:
                chunks = ['{"tool": ', '"read_file", ', '"arguments": ', '{"path": "models.py"}', '}']
                token_budget = len(chunks)
            else:
                chunks = ["Hello", " from", " mock", " cluster", "."]
            cached_tokens = _cached_prompt_tokens(payload_in, raw_messages, prompt_tokens)
            try:
                for idx in range(token_budget):
                    tok = chunks[idx % len(chunks)]
                    if native_tool_call:
                        delta = tok
                        finish_reason = "tool_calls" if idx == token_budget - 1 else None
                    else:
                        delta = {"content": tok}
                        finish_reason = "stop" if idx == token_budget - 1 else None
                    payload = {
                        "id": "chatcmpl-mock",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": delta,
                                "finish_reason": finish_reason,
                            }
                        ],
                    }
                    self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    if idx < token_budget - 1:
                        time.sleep(TOKEN_DELAY_SEC)
                if _include_usage(payload_in):
                    usage_payload = {
                        "id": "chatcmpl-mock",
                        "object": "chat.completion.chunk",
                        "choices": [],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": token_budget,
                            "total_tokens": prompt_tokens + token_budget,
                            "prompt_tokens_details": {"cached_tokens": cached_tokens},
                        },
                    }
                    self.wfile.write(f"data: {json.dumps(usage_payload)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
        finally:
            with _STATE_LOCK:
                _ACTIVE_REQUESTS = max(0, _ACTIVE_REQUESTS - 1)

    def _send_json(self, obj: dict[str, object], *, status: int = 200) -> None:
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", 30000), MockLLMHandler)
    print("Mock LLM listening on :30000", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
