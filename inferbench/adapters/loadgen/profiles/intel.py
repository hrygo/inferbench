"""5-dimension intelligence evaluation online collection profile (offline built-in suite + JSONL override)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import PlannedRequest
from inferbench.domain.models import StageSpec

_INTEL_DIMENSIONS = ("general", "agentic", "multineedle", "parity", "coding")

_BUILTIN_SUITE: dict[str, tuple[dict[str, Any], ...]] = {
    "general": (
        {
            "id": "gen_01",
            "prompt": "Reply with only the integer result of 17 * 23.",
            "expected": "391",
        },
        {
            "id": "gen_02",
            "prompt": "What is the binary GiB value in bytes? Reply with 1073741824.",
            "expected": "1073741824",
        },
    ),
    "agentic": (
        {
            "id": "ag_01",
            "prompt": (
                'Return a single JSON object calling tool "get_node_status" with '
                'argument {"node_id": "node-4"}: {"name": "get_node_status", "arguments": {"node_id": "node-4"}}'
            ),
            "expected": {"name": "get_node_status", "arguments": {"node_id": "node-4"}},
        },
    ),
    "multineedle": (
        {
            "id": "mn_01",
            "prompt": (
                "Context: Alpha=BW1100-48C. Beta=TP4-NO-DSPARK. Gamma=KV-1024.\n"
                "List all three codes verbatim."
            ),
            "needles": ["BW1100-48C", "TP4-NO-DSPARK", "KV-1024"],
        },
    ),
    "parity": (
        {
            "id": "par_01",
            "prompt": "Output the exact string: PARITY_OK_001",
            "expected": "PARITY_OK_001",
        },
    ),
    "coding": (
        {
            "id": "code_01",
            "prompt": (
                "Write a Python function `def add_ints(a, b):` that returns `a + b` "
                "inside a ```python``` code block."
            ),
            "tests": ["assert add_ints(2, 3) == 5", "assert add_ints(-1, 4) == 3"],
        },
    ),
}


def _load_external_suite(dataset_path: str) -> list[dict[str, Any]]:
    path = Path(dataset_path)
    if not path.is_file():
        raise FileNotFoundError(f"Intel dataset_path not found: {path}")
    items: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        if isinstance(rec, dict) and rec.get("prompt"):
            items.append(rec)
    return items


def build_intel_requests(spec: StageSpec) -> list[PlannedRequest]:
    loopback = "127.0.0.1"
    url = (spec.target_urls or (f"http://{loopback}:30000",))[0]
    dims = tuple(str(d).lower() for d in spec.extra_params.get("dimensions", _INTEL_DIMENSIONS))
    ext_path = str(spec.extra_params.get("dataset_path") or "").strip()
    ext_items = _load_external_suite(ext_path) if ext_path else []

    requests: list[PlannedRequest] = []
    for i in range(spec.num_requests):
        if ext_items:
            item = ext_items[i % len(ext_items)]
            dim = str(item.get("dimension") or dims[i % len(dims)]).lower()
        else:
            dim = dims[i % len(dims)]
            bank = _BUILTIN_SUITE.get(dim) or _BUILTIN_SUITE["general"]
            item = bank[i % len(bank)]

        prompt = str(item["prompt"])
        extra: dict[str, Any] = {
            "dimension": dim,
            "case_id": str(item.get("id") or f"{dim}_{i:03d}"),
            "capture_response": True,
        }
        for key in ("expected", "needles", "tests"):
            if key in item:
                extra[key] = item[key]

        payload: dict[str, Any] = {
            "model": spec.model,
            "stream": True,
            "max_tokens": spec.max_tokens,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": prompt}],
        }
        requests.append(
            PlannedRequest(
                req_id=f"intel_{dim}_{i:03d}",
                template_id=f"intel_{dim}",
                worker_url=url,
                payload=payload,
                prompt_tokens_est=spec.prompt_tokens,
                extra=extra,
            )
        )
    return requests
