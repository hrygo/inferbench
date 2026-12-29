#!/usr/bin/env bash
set -euo pipefail

NS="inferbench-lab"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MANIFEST="$ROOT/deploy/k8s/inferbench-local-k8s.yaml"

# docker defaults to whichever local context is active (e.g. colima), while the
# kubeconfig points at Docker Desktop's own engine. Align them for Docker Desktop.
if [[ -z "${DOCKER_CONTEXT:-}" ]]; then
  kube_ctx="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "$kube_ctx" == "docker-desktop" ]] && docker context inspect desktop-linux >/dev/null 2>&1; then
    export DOCKER_CONTEXT=desktop-linux
  fi
fi

if [[ -z "${INFERBENCH_IMAGE_TAG:-}" ]]; then
  INFERBENCH_IMAGE_TAG="verify-$(date +%Y%m%d%H%M%S)"
fi
IMAGE="inferbench-local:${INFERBENCH_IMAGE_TAG}"
NODE1_SCALED_DOWN=0
restore_node1() {
  if [[ "$NODE1_SCALED_DOWN" == "1" ]]; then
    kubectl -n "$NS" scale deploy/inferbench-agent-hg231 --replicas=1 >/dev/null 2>&1 || true
  fi
}
trap restore_node1 EXIT

if [[ "${INFERBENCH_SKIP_BUILD:-0}" == "1" ]]; then
  if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "ERROR: INFERBENCH_SKIP_BUILD=1 but local image does not exist: $IMAGE" >&2
    exit 1
  fi
  echo "[1/9] Using prebuilt local Docker image $IMAGE ..."
else
  echo "[1/9] Building local Docker image $IMAGE ..."
  docker build -f "$ROOT/deploy/k8s/Dockerfile" -t "$IMAGE" "$ROOT"
fi

echo "[2/9] Applying K8s manifests into namespace $NS ..."
sed "s|inferbench-local:dev|$IMAGE|g" "$MANIFEST" | kubectl apply -f -

echo "[3/9] Waiting for 1 Control Plane, 8 Node Agents and 1 Mock LLM ..."
for dep in inferbench-control inferbench-agent-hg230 inferbench-agent-hg231 inferbench-agent-hg232 inferbench-agent-hg233 inferbench-agent-hg234 inferbench-agent-hg235 inferbench-agent-as070 inferbench-agent-as040 mock-llm; do
  kubectl -n "$NS" rollout status "deploy/$dep" --timeout=180s
done
sleep 2

echo "[4/9] Running phase A: bounded-max suite (8 nodes, remote/local_agent, wave, leases, TTL, metrics) ..."
kubectl -n "$NS" exec -i deploy/inferbench-control -- python3 -B - << 'PY'
import concurrent.futures
import io
import json
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.atom_catalog import ATOM_CATALOG, SCENARIO_RECIPES

BASE = "http://inferbench-control:8800"
TOKEN = "inferbench-local-k8s-token"
HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN}
AGENT_HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN, "X-Protocol-Version": "1.0"}
METRICS_URLS = ["http://mock-llm:30000/metrics"]
TARGET_URL = "http://mock-llm:30000"
STATE_PATH = "/var/lib/inferbench/verify_state.json"

AGENTS = {
    "NODE-0": ("inferbench-agent-hg230", "x86_64", "hygon"),
    "NODE-1": ("inferbench-agent-hg231", "x86_64", "hygon"),
    "NODE-2": ("inferbench-agent-hg232", "x86_64", "hygon"),
    "NODE-3": ("inferbench-agent-hg233", "x86_64", "hygon"),
    "NODE-4": ("inferbench-agent-hg234", "x86_64", "hygon"),
    "NODE-5": ("inferbench-agent-hg235", "x86_64", "hygon"),
    "NODE-6": ("inferbench-agent-as070", "aarch64", "ascend"),
    "NODE-7": ("inferbench-agent-as040", "aarch64", "ascend"),
}


def http_json(method, url, headers, body=None, timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
    return payload


def http_text(method, url, headers, body=None, timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc


def expect_http_error(method, url, headers, body, expected_status):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        assert exc.code == expected_status, (exc.code, detail)
        return detail
    raise AssertionError(f"{method} {url} unexpectedly succeeded; expected HTTP {expected_status}")


def read_sse_event(url, headers, timeout=10):
    request = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        content_type = response.headers.get_content_type()
        while True:
            raw = response.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if line.startswith("data:"):
                return content_type, line
    raise AssertionError(f"SSE stream did not emit an event: {url}")


def req(method, path, body=None, extra_headers=None, raw=False, timeout=60):
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    payload = http_json(method, f"{BASE}{path}", hdrs, body, timeout=timeout)
    if raw:
        return payload
    return json.loads(payload.decode("utf-8")) if payload.strip() else {}


def agent_url(node_id, path):
    host = AGENTS[node_id][0]
    return f"http://{host}:8810{path}"


def agent_call(method, node_id, path, body=None):
    payload = http_json(method, agent_url(node_id, path), AGENT_HEADERS, body, timeout=20)
    return json.loads(payload.decode("utf-8")) if payload.strip() else {}


def wait_agent_lease_clear(node_id, timeout=15):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = agent_call("GET", node_id, "/v1/health")
        if last.get("active_lease") is None:
            return last
        time.sleep(0.1)
    raise AssertionError(f"agent lease was not released on {node_id}: {last}")


def wait_control_health(timeout=20):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return req("GET", "/v1/health")
        except Exception as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f"control plane health check did not become ready: {last_error}")


def plan_experiment(name, stages):
    return req("POST", "/v1/experiments/plan", {"name": name, "stages": stages})


def confirm_experiment(exp, idempotency_key, *, lease_ttl_sec=None):
    extra_headers = {
        "If-Match": str(exp["resource_version"]),
        "Idempotency-Key": idempotency_key,
    }
    if lease_ttl_sec is not None:
        extra_headers["X-Lease-TTL-Seconds"] = str(lease_ttl_sec)
    return req(
        "POST",
        f"/v1/experiments/{exp['experiment_id']}/confirm",
        extra_headers=extra_headers,
    )


def plan_and_confirm(name, stages, idempotency_key, *, lease_ttl_sec=None):
    planned = plan_experiment(name, stages)
    exp = planned["experiment"]
    job = confirm_experiment(exp, idempotency_key, lease_ttl_sec=lease_ttl_sec)
    return exp, job


def wait_job(job_id, max_wait=90):
    return req("GET", f"/v1/jobs/{job_id}/wait?max_wait={max_wait}", timeout=100)


def wait_experiment_running(experiment_id, timeout=10):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = req("GET", f"/v1/experiments/{experiment_id}")
        if last["experiment"]["status"] == "RUNNING" and last["runs"]:
            return last
        time.sleep(0.05)
    raise AssertionError(f"experiment did not reach RUNNING: {last}")


def stage(
    node_id,
    name,
    max_tokens,
    *,
    concurrency=2,
    num_requests=4,
    load_mode="remote",
    model="DeepSeek-V4-Flash",
    extra_params=None,
):
    params = {"metrics_urls": METRICS_URLS}
    if extra_params:
        params.update(extra_params)
    return {
        "stage_name": name,
        "node_id": node_id,
        "profile": "ab",
        "load_mode": load_mode,
        "engine": "httpx",
        "target_urls": [TARGET_URL],
        "model": model,
        "concurrency": concurrency,
        "num_requests": num_requests,
        "max_tokens": max_tokens,
        "extra_params": params,
    }


suffix = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
health = wait_control_health()
print("health:", health)

# The lab PVC can outlive an earlier manifest revision. Remove only
# non-inventory nodes so the verification proves the exact 8-node topology.
for stale in req("GET", "/v1/nodes"):
    stale_id = str(stale.get("node_id") or "")
    if stale_id and stale_id not in AGENTS:
        req("DELETE", f"/v1/nodes/{urllib.parse.quote(stale_id, safe='')}")

# 8 logical nodes match the production node inventory (6 Hygon + 2 Ascend).
for node_id, (host, arch, vendor) in AGENTS.items():
    # Registration is a full capability snapshot, not a metadata-only upsert.
    # Preserve the agent-reported allowlist needed to reach the in-cluster mock LLM.
    live_caps = agent_call("GET", node_id, "/v1/capabilities")
    assert live_caps.get("allowed_target_hosts") == ["mock-llm"], (node_id, live_caps)
    req(
        "POST",
        "/v1/nodes/register",
        {
            "node_id": node_id,
            "hostname": host,
            "host_ip": host,
            "agent_port": 8810,
            "arch": arch,
            "vendor": vendor,
            "card_count": 8,
            "capabilities": live_caps,
        },
    )
registered = {node["node_id"] for node in req("GET", "/v1/nodes")}
assert set(AGENTS) <= registered, f"missing nodes: {set(AGENTS) - registered}"
print("registered nodes:", sorted(registered & set(AGENTS)))

# 0) Architecture contract: Control UI/OpenAPI/SSE, Agent capabilities/heartbeat/preflight.
openapi = json.loads(req("GET", "/openapi.json", raw=True).decode("utf-8"))
assert {"/v1/events", "/v1/experiments/plan", "/v1/mirrors/export", "/v1/nodes"} <= set(openapi["paths"])
web_ui = req("GET", "/", raw=True)
assert b"<!doctype html>" in web_ui.lower() and b"inferbench" in web_ui.lower() and b"exp-detail-panel" in web_ui
content_type, event_line = read_sse_event(f"{BASE}/v1/events", HEADERS)
assert content_type == "text/event-stream" and event_line.startswith("data:"), (content_type, event_line)

for node_id, (_, arch, vendor) in AGENTS.items():
    caps = agent_call("GET", node_id, "/v1/capabilities")
    assert caps.get("arch") == arch and caps.get("vendor") == vendor, (node_id, caps)
    assert isinstance(caps.get("external_runners"), list), (node_id, caps)
    assert isinstance(caps.get("external_runner_versions"), dict), (node_id, caps)
    assert isinstance(caps.get("listening_ports"), list), (node_id, caps)
agent_openapi = json.loads(http_json("GET", agent_url("NODE-0", "/openapi.json"), {}).decode("utf-8"))
assert {"/v1/health", "/v1/capabilities", "/v1/collect/metrics", "/v1/lease/acquire", "/v1/bench/start"} <= set(
    agent_openapi["paths"]
)
heartbeat = req(
    "POST",
    "/v1/nodes/NODE-0/heartbeat",
    {"peer_wall_clock_ns": time.time_ns(), "agent_version": "k8s-verify"},
)
assert heartbeat.get("clock_skew_ms") is not None and abs(float(heartbeat["clock_skew_ms"])) < 500, heartbeat
preflight = req("POST", "/v1/nodes/NODE-0/preflight", {})
assert preflight["size_bytes"] > 0 and len(preflight["sha256"]) == 64, preflight
print("Control OpenAPI/Web UI/SSE + Agent capabilities/heartbeat/preflight: PASS")

# Topology must discover the independent mock-llm Pod through the Agent's
# least-privilege Kubernetes ServiceAccount, not just report node hardware.
topo_refresh = req("POST", "/v1/topology/refresh-all")
assert topo_refresh.get("refreshed") and all(item.get("ok") for item in topo_refresh["refreshed"]), topo_refresh
deadline = time.monotonic() + 30
global_topo = {}
while time.monotonic() < deadline:
    global_topo = req("GET", "/v1/topology/global")
    if int(global_topo.get("summary", {}).get("instance_count") or 0) >= 1:
        break
    time.sleep(0.5)
summary = global_topo.get("summary", {})
assert summary.get("instance_count") == 1 and summary.get("cluster_count") == 1, summary
topo_instances = [
    inst for inst in global_topo.get("instances", []) if str(inst.get("k8s_pod_name") or "").startswith("mock-llm-")
]
assert len(topo_instances) == 1, topo_instances
topo_instance = topo_instances[0]
assert topo_instance.get("engine") == "mock" and topo_instance.get("role") == "unified", topo_instance
assert topo_instance.get("health_status") == "healthy", topo_instance
api_endpoints = [ep for ep in topo_instance.get("endpoints", []) if ep.get("kind") == "openai_api"]
assert api_endpoints and api_endpoints[0].get("reachable") and api_endpoints[0].get("is_loadgen_target"), api_endpoints
print("K8s API topology discovery (mock-llm): PASS")

# Mock LLM OpenAI contract: model list and stream usage chunk.
models = json.loads(http_json("GET", f"{TARGET_URL}/v1/models", {}).decode("utf-8"))
assert models.get("object") == "list" and models.get("data"), models
stream_text = http_text(
    "POST",
    f"{TARGET_URL}/v1/chat/completions",
    {"Content-Type": "application/json"},
    {
        "model": "DeepSeek-V4-Flash",
        "messages": [{"role": "user", "content": "contract check"}],
        "max_tokens": 4,
        "stream": True,
        "stream_options": {"include_usage": True},
    },
)
assert "chat.completion.chunk" in stream_text and '"usage"' in stream_text and "[DONE]" in stream_text
mock_error_detail = expect_http_error(
    "POST",
    f"{TARGET_URL}/v1/chat/completions",
    {"Content-Type": "application/json"},
    {
        "model": "mock-error",
        "messages": [{"role": "user", "content": "contract check"}],
        "max_tokens": 4,
        "stream": True,
    },
    503,
)
assert "injected" in mock_error_detail.lower(), mock_error_detail
print("Mock /v1/models + SSE include_usage + HTTP 503 injection: PASS")

# The K8s image deliberately excludes external toolchains. Planning must fail closed until one is mounted.
external_stage = stage("NODE-0", "external-tool-gate", 4)
external_stage["engine"] = "evalscope"
external_detail = expect_http_error(
    "POST",
    f"{BASE}/v1/experiments/plan",
    HEADERS,
    {"name": f"k8s-external-gate-{suffix}", "stages": [external_stage]},
    400,
)
assert "evalscope" in external_detail.lower() and "unavailable" in external_detail.lower(), external_detail
print("Unmounted external toolchain fail-closed gate: PASS")

# 1) Remote E2E + Mock LLM metrics + async export download.
smoke_exp, smoke_job = plan_and_confirm(
    f"k8s-smoke-{suffix}",
    [
        stage("NODE-4", "s1-node4", 8),
        stage("NODE-6", "s2-node6", 8),
    ],
    f"k8s-smoke-{suffix}",
)
smoke_done = wait_job(smoke_job["job_id"])
assert smoke_done["status"] == "completed", smoke_done
assert smoke_done["run"]["status"] == "COMPLETED", smoke_done
summary = smoke_done["run"]["summary"]
assert summary["overall_verdict"] == "PASS", summary
assert len(summary["stages"]) == 2, summary
for st in summary["stages"]:
    assert st["status"] == "COMPLETED" and st["gate_verdict"] == "PASS", st
    assert st["metrics"]["cache_hit_rate"] == 0.91, st["metrics"]
    assert st["metrics"]["retracted_delta"] == 0, st["metrics"]

async_export = req(
    "POST",
    "/v1/mirrors/export?async=true",
    {"experiment_ids": [smoke_exp["experiment_id"]]},
)
assert async_export["status"] == "running", async_export
export_deadline = time.monotonic() + 180
while time.monotonic() < export_deadline:
    smoke_export = req("GET", f"/v1/mirrors/exports/{async_export['export_id']}")
    if smoke_export["status"] in ("completed", "failed"):
        break
    time.sleep(0.1)
else:
    raise AssertionError(f"async export did not settle: {smoke_export}")
assert smoke_export["status"] == "completed", smoke_export
assert smoke_export["file_count"] > 0, smoke_export
archive = req("GET", f"/v1/mirrors/exports/{smoke_export['export_id']}/download", raw=True)
assert archive[:2] == b"\x1f\x8b", "export is not gzip"
with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
    names = tar.getnames()
assert any(name.endswith("manifest.json") for name in names), names
print("remote E2E + metrics + async export: PASS")

# 1b) Reuse-First Atomic Experiments Catalog, Compose, EnvProbe, Cold/Warm, Interference, ToolCall Gate + atomic_insights.
catalog = req("GET", "/v1/catalog/atoms")
assert {a.get("atom_id") for a in catalog.get("atoms", [])} == set(ATOM_CATALOG), catalog
assert {r.get("recipe_id") for r in catalog.get("recipes", [])} == set(SCENARIO_RECIPES), catalog
composed = req(
    "POST",
    "/v1/experiments/compose",
    {
        "name": f"k8s-atomic-{suffix}",
        "atom_ids": [
            "env_probe_and_liveness",
            "prefix_cold_warm_pair",
            "prefill_decode_interference",
            "tool_call_structured_gate",
        ],
        "node_id": "NODE-0",
        "target_urls": [TARGET_URL],
        "model": "DeepSeek-V4-Flash",
        "engine": "auto",
        "overrides": {
            aid: {
                "num_requests": 4,
                "concurrency": 2,
                "prompt_tokens": 128,
                "max_tokens": 8,
                "extra_params": {"metrics_urls": METRICS_URLS},
            }
            for aid in (
                "env_probe_and_liveness",
                "prefix_cold_warm_pair",
                "prefill_decode_interference",
                "tool_call_structured_gate",
            )
        },
        "create_plan": True,
    },
)
assert composed.get("plan", {}).get("plan_id") and composed.get("experiment"), composed
atomic_exp = composed["experiment"]
atomic_job = confirm_experiment(atomic_exp, f"k8s-atomic-{suffix}")
atomic_done = wait_job(atomic_job["job_id"], max_wait=90)
assert atomic_done["status"] == "completed", atomic_done
assert atomic_done["run"]["status"] == "COMPLETED", atomic_done
atomic_summary = atomic_done["run"]["summary"]
assert atomic_summary["overall_verdict"] == "PASS", atomic_summary
assert len(atomic_summary["stages"]) == 5, atomic_summary
insights = atomic_summary.get("atomic_insights") or {}
assert insights.get("cold_vs_warm_speedup") is not None, insights
assert insights.get("bg_decode_itl_p95_ms") is not None, insights
assert insights.get("burst_prefill_ttft_p95_ms") is not None, insights
assert insights.get("tool_call_valid_rate") == 1.0, insights
atomic_export = req(
    "POST",
    "/v1/mirrors/export",
    {"experiment_ids": [atomic_exp["experiment_id"]]},
    timeout=240,
)
assert atomic_export["status"] == "completed", atomic_export
print("atomic experiments catalog + compose + E2E + atomic_insights: PASS", insights)

# 2) Local Agent mode executes the load generator inside the simulated node Pod.
local_exp, local_job = plan_and_confirm(
    f"k8s-local-agent-{suffix}",
    [
        stage(
            "NODE-0",
            "local-agent",
            20,
            concurrency=2,
            num_requests=4,
            load_mode="local_agent",
            extra_params={"local_bench_timeout_sec": 30},
        )
    ],
    f"k8s-local-agent-{suffix}",
)
local_done = wait_job(local_job["job_id"])
assert local_done["status"] == "completed", local_done
assert local_done["run"]["status"] == "COMPLETED", local_done
local_stage = local_done["run"]["summary"]["stages"][0]
assert local_stage["status"] == "COMPLETED" and local_stage["gate_verdict"] == "PASS", local_stage
assert local_stage["metrics"]["load_mode"] == "local_agent", local_stage["metrics"]
assert local_stage["metrics"]["cache_hit_rate"] == 0.91, local_stage["metrics"]
wait_agent_lease_clear("NODE-0")
print("local_agent E2E: PASS")

# 3) Bounded 8-way concurrent wave across every logical production node.
wave_plans = []
for node_id in AGENTS:
    planned = plan_experiment(
        f"k8s-wave-{suffix}-{node_id}",
        [
            stage(
                node_id,
                f"wave-{node_id}",
                80,
                concurrency=2,
                num_requests=2,
            )
        ],
    )
    wave_plans.append((node_id, planned["experiment"]))


def run_wave_member(item):
    node_id, exp = item
    job = confirm_experiment(exp, f"wave-{suffix}-{node_id}")
    return node_id, wait_job(job["job_id"], max_wait=45)


wave_started = time.monotonic()
with concurrent.futures.ThreadPoolExecutor(max_workers=len(wave_plans)) as pool:
    wave_results = list(pool.map(run_wave_member, wave_plans))
wave_elapsed = time.monotonic() - wave_started
assert len(wave_results) == 8, wave_results
for node_id, done in wave_results:
    assert done["status"] == "completed", (node_id, done)
    assert done["run"]["status"] == "COMPLETED", (node_id, done)
    st = done["run"]["summary"]["stages"][0]
    assert st["node_id"] == node_id and st["gate_verdict"] == "PASS", (node_id, st)
for node_id in AGENTS:
    wait_agent_lease_clear(node_id)
print("8-way concurrent wave: PASS", {"wall_sec": round(wave_elapsed, 2)})

# 4) Same-node lease conflict and clean recovery.
slow_exp, slow_job = plan_and_confirm(
    f"k8s-lease-holder-{suffix}",
    [stage("NODE-4", "slow-holder", 300, concurrency=1, num_requests=1)],
    f"k8s-lease-holder-{suffix}",
)
wait_experiment_running(slow_exp["experiment_id"])
time.sleep(0.35)

conflict_planned = plan_experiment(
    f"k8s-lease-conflict-{suffix}",
    [stage("NODE-4", "conflict", 8)],
)
conflict_exp = conflict_planned["experiment"]
try:
    confirm_experiment(conflict_exp, f"k8s-lease-conflict-{suffix}")
    raise AssertionError("confirm must reject a node already leased by another run")
except RuntimeError as exc:
    conflict_error = str(exc)
assert "409" in conflict_error and "is leased by" in conflict_error, conflict_error
conflict_detail = req("GET", f"/v1/experiments/{conflict_exp['experiment_id']}")
assert conflict_detail["experiment"]["status"] == "DRAFT", conflict_detail
assert not conflict_detail["runs"], conflict_detail
slow_done = wait_job(slow_job["job_id"])
assert slow_done["status"] == "completed" and slow_done["run"]["status"] == "COMPLETED", slow_done
recovery_exp, recovery_job = plan_and_confirm(
    f"k8s-lease-recovery-{suffix}",
    [stage("NODE-4", "recovery", 8)],
    f"k8s-lease-recovery-{suffix}",
)
recovery_done = wait_job(recovery_job["job_id"])
assert recovery_done["status"] == "completed" and recovery_done["run"]["status"] == "COMPLETED", recovery_done
print("lease conflict + recovery: PASS")

# 5) TTL renewal during a >TTL stage, then expiry takeover + orphan local bench kill.
ttl_exp, ttl_job = plan_and_confirm(
    f"k8s-ttl-renew-{suffix}",
    [stage("NODE-5", "ttl-renew", 800, concurrency=1, num_requests=1)],
    f"k8s-ttl-renew-{suffix}",
    lease_ttl_sec=5,
)
seen_expiries = set()
ttl_deadline = time.monotonic() + 45
ttl_done = None
while time.monotonic() < ttl_deadline:
    ttl_health = agent_call("GET", "NODE-5", "/v1/health")
    active = ttl_health.get("active_lease")
    if active:
        seen_expiries.add(active["expires_at"])
    ttl_job_state = req("GET", f"/v1/jobs/{ttl_job['job_id']}")
    if ttl_job_state["status"] in ("completed", "failed"):
        ttl_done = ttl_job_state
        break
    time.sleep(0.25)
assert ttl_done is not None, "TTL renewal job did not settle"
assert ttl_done["status"] == "completed" and ttl_done["run"]["status"] == "COMPLETED", ttl_done
assert len(seen_expiries) >= 2, f"lease was not renewed: {seen_expiries}"
wait_agent_lease_clear("NODE-5")

old_run = f"orphan-local-{suffix}"
new_run = f"takeover-{suffix}"
bench_job_id = f"watchdog-{suffix}"
old_lease = agent_call(
    "POST",
    "NODE-7",
    "/v1/lease/acquire",
    {"run_id": old_run, "idempotency_key": f"ik-{old_run}", "holder": "control_plane", "ttl_sec": 5},
)
assert old_lease["run_id"] == old_run, old_lease
agent_call(
    "POST",
    "NODE-7",
    "/v1/bench/start",
    {
        "job_id": bench_job_id,
        "run_id": old_run,
        "spec": {
            "seq_no": 1,
            "stage_name": "watchdog-local",
            "profile": "ab",
            "load_mode": "local_agent",
            "engine": "httpx",
            "target_urls": [TARGET_URL],
            "model": "DeepSeek-V4-Flash",
            "concurrency": 1,
            "num_requests": 1,
            "prompt_tokens": 64,
            "max_tokens": 1500,
            "extra_params": {},
        },
    },
)
time.sleep(5.7)
after_expiry = agent_call("GET", "NODE-7", "/v1/health")
assert after_expiry.get("active_lease") is None, after_expiry
aborted_bench = agent_call("GET", "NODE-7", f"/v1/bench/{bench_job_id}")
assert aborted_bench["status"] == "aborted", aborted_bench
takeover = agent_call(
    "POST",
    "NODE-7",
    "/v1/lease/acquire",
    {"run_id": new_run, "idempotency_key": f"ik-{new_run}", "holder": "control_plane", "ttl_sec": 5},
)
assert takeover["run_id"] == new_run, takeover
released = agent_call("POST", "NODE-7", "/v1/lease/release", {"run_id": new_run})
assert released["released"] is True, released
print("TTL renewal + expiry takeover + watchdog abort: PASS", {"expiries": sorted(seen_expiries)})

# 6) Engine retraction metric must fail the safety gate; target 5xx must fail error_count gate.
retract_exp, retract_job = plan_and_confirm(
    f"k8s-retract-{suffix}",
    [stage("NODE-6", "retraction-gate", 8, model="mock-retract")],
    f"k8s-retract-{suffix}",
)
retract_done = wait_job(retract_job["job_id"])
assert retract_done["status"] == "failed", retract_done
assert retract_done["run"]["status"] == "FAILED", retract_done
retract_stage = retract_done["run"]["summary"]["stages"][0]
assert retract_stage["gate_verdict"] == "FAIL", retract_stage
assert retract_stage["metrics"]["retracted_delta"] >= 1, retract_stage["metrics"]
assert retract_stage["metrics"]["cache_hit_rate"] == 0.91, retract_stage["metrics"]

error_exp, error_job = plan_and_confirm(
    f"k8s-target-error-{suffix}",
    [stage("NODE-7", "target-503", 8, model="mock-error", concurrency=2, num_requests=4)],
    f"k8s-target-error-{suffix}",
)
error_done = wait_job(error_job["job_id"])
assert error_done["status"] == "failed", error_done
assert error_done["run"]["status"] == "FAILED", error_done
error_stage = error_done["run"]["summary"]["stages"][0]
assert error_stage["gate_verdict"] == "FAIL", error_stage
assert error_stage["metrics"]["error_count"] == 4, error_stage["metrics"]
print("engine retraction + target 5xx safety gates: PASS")

# 7) Deterministic orphan export record + long in-flight job for Control Plane restart recovery.
orphan_export_id = f"expjob_orphan_{suffix}"
repo = SqliteExperimentRepo(Path("/var/lib/inferbench/inferbench.db"))
repo.upsert_export(
    orphan_export_id,
    {
        "export_id": orphan_export_id,
        "status": "running",
        "filename": "",
        "archive_path": "",
        "file_count": 0,
        "error": None,
    },
    updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
)

inflight_exp, inflight_job = plan_and_confirm(
    f"k8s-inflight-{suffix}",
    # Keep the workload comfortably in flight across the Control restart window.
    [stage("NODE-4", "inflight", 6000, concurrency=1, num_requests=1)],
    f"k8s-inflight-{suffix}",
)
wait_experiment_running(inflight_exp["experiment_id"])
time.sleep(0.4)
inflight_health = agent_call("GET", "NODE-4", "/v1/health")
assert inflight_health.get("active_lease") is not None, inflight_health

with open(STATE_PATH, "w", encoding="utf-8") as fh:
    json.dump(
        {
            "smoke_experiment_id": smoke_exp["experiment_id"],
            "smoke_job_id": smoke_job["job_id"],
            "export_id": smoke_export["export_id"],
            "conflict_experiment_id": conflict_exp["experiment_id"],
            "recovery_experiment_id": recovery_exp["experiment_id"],
            "inflight_experiment_id": inflight_exp["experiment_id"],
            "inflight_job_id": inflight_job["job_id"],
            "orphan_export_id": orphan_export_id,
            "atomic_export_id": atomic_export["export_id"],
        },
        fh,
    )
print("phase A complete; in-flight job ready for restart:", inflight_job["job_id"])
PY

echo "[5/9] Restarting Control Plane to exercise crash recovery ..."
kubectl -n "$NS" rollout restart deploy/inferbench-control
kubectl -n "$NS" rollout status deploy/inferbench-control --timeout=180s

echo "[6/9] Running phase B: persistence, orphan reconciliation, offline analysis ..."
kubectl -n "$NS" exec -i deploy/inferbench-control -- python3 -B - << 'PY'
import io
import json
import os
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from inferbench.interfaces.composition import (
    build_analyze_bundle_use_case,
)

BASE = "http://inferbench-control:8800"
TOKEN = "inferbench-local-k8s-token"
HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN}
AGENT_HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN, "X-Protocol-Version": "1.0"}
STATE_PATH = "/var/lib/inferbench/verify_state.json"
AGENT_HOSTS = {
    "NODE-0": "inferbench-agent-hg230",
    "NODE-1": "inferbench-agent-hg231",
    "NODE-2": "inferbench-agent-hg232",
    "NODE-3": "inferbench-agent-hg233",
    "NODE-4": "inferbench-agent-hg234",
    "NODE-5": "inferbench-agent-hg235",
    "NODE-6": "inferbench-agent-as070",
    "NODE-7": "inferbench-agent-as040",
}


def http_json(method, url, headers, body=None, timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
    return payload


def req(method, path, body=None, extra_headers=None, raw=False, timeout=60):
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    payload = http_json(method, f"{BASE}{path}", hdrs, body, timeout=timeout)
    if raw:
        return payload
    return json.loads(payload.decode("utf-8")) if payload.strip() else {}


def wait_control_health(timeout=20):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            return req("GET", "/v1/health")
        except Exception as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f"control plane health check did not become ready: {last_error}")


def wait_agent_lease_clear(node_id, timeout=20):
    host = AGENT_HOSTS[node_id]
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = json.loads(
            http_json("GET", f"http://{host}:8810/v1/health", AGENT_HEADERS).decode("utf-8")
        )
        if last.get("active_lease") is None:
            return last
        time.sleep(0.1)
    raise AssertionError(f"agent lease was not released on {node_id}: {last}")


with open(STATE_PATH, encoding="utf-8") as fh:
    state = json.load(fh)
os.remove(STATE_PATH)

health = wait_control_health()
assert health["node_count"] >= 8, health
assert health["experiment_count"] >= 1, health
print("post-restart health:", health)

# A restarted control plane must be repopulated by the agents' own heartbeat,
# not only by the one-shot registration used in phase A.
baseline_seen = {node["node_id"]: node.get("last_seen_at") for node in req("GET", "/v1/nodes")}
deadline = time.monotonic() + 30
nodes_now: list[dict] = []
while time.monotonic() < deadline:
    nodes_now = req("GET", "/v1/nodes")
    fresh_ids = {
        node["node_id"] for node in nodes_now if node.get("last_seen_at") != baseline_seen.get(node["node_id"])
    }
    if len(fresh_ids) == 8:
        break
    time.sleep(1)
assert len(fresh_ids) == 8, {"baseline": baseline_seen, "now": {node["node_id"]: node.get("last_seen_at") for node in nodes_now}}
assert all(node.get("status") == "online" for node in nodes_now), [
    (node["node_id"], node.get("status")) for node in nodes_now
]
print("agent auto-heartbeat after Control restart: PASS")

smoke_job = req("GET", f"/v1/jobs/{state['smoke_job_id']}")
assert smoke_job["status"] == "completed", smoke_job
assert smoke_job["run"]["status"] == "COMPLETED", smoke_job
saved_export = req("GET", f"/v1/mirrors/exports/{state['export_id']}")
assert saved_export["status"] == "completed", saved_export
archive = req("GET", f"/v1/mirrors/exports/{state['export_id']}/download", raw=True)
assert archive[:2] == b"\x1f\x8b", "post-restart export is not gzip"
with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
    assert any(name.endswith("manifest.json") for name in tar.getnames())

conflict = req("GET", f"/v1/experiments/{state['conflict_experiment_id']}")
assert conflict["experiment"]["status"] == "DRAFT", conflict
assert not conflict["runs"], conflict

inflight_job = req("GET", f"/v1/jobs/{state['inflight_job_id']}")
assert inflight_job["status"] == "failed", f"orphaned job not reconciled: {inflight_job}"
assert "restarted" in str(inflight_job.get("error", "")), inflight_job
inflight_exp = req("GET", f"/v1/experiments/{state['inflight_experiment_id']}")
assert inflight_exp["experiment"]["status"] == "FAILED", inflight_exp
assert inflight_exp["runs"] and inflight_exp["runs"][0]["status"] == "FAILED", inflight_exp
wait_agent_lease_clear("NODE-4")

orphan_export = req("GET", f"/v1/mirrors/exports/{state['orphan_export_id']}")
assert orphan_export["status"] == "failed", orphan_export
assert "restarted" in str(orphan_export.get("error", "")), orphan_export
print("restart persistence + job/export reconciliation: PASS")

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    archive_path = root / "smoke_export.tar.gz"
    archive_path.write_bytes(archive)
    report, files = build_analyze_bundle_use_case().execute(archive_path, out_dir=root / "report")
    assert report.bundle_format == "inferbench.mirror.v2", report
    assert report.overall_verdict == "PASS", report
    assert {"md", "html", "json"} <= set(files), files
    assert all(path.is_file() for path in files.values()), files

    atomic_archive = req("GET", f"/v1/mirrors/exports/{state['atomic_export_id']}/download", raw=True)
    atomic_archive_path = root / "atomic_export.tar.gz"
    atomic_archive_path.write_bytes(atomic_archive)
    atomic_report, atomic_files = build_analyze_bundle_use_case().execute(
        atomic_archive_path, out_dir=root / "atomic_report"
    )
    assert atomic_report.overall_verdict == "PASS", atomic_report
    md_text = atomic_files["md"].read_text(encoding="utf-8")
    html_text = atomic_files["html"].read_text(encoding="utf-8")
    assert "Atomic Insights" in md_text and "ToolCallValid=100.0%" in md_text, md_text
    assert "Atomic Insights" in html_text and "ToolCallValid=100.0%" in html_text, html_text

print("post-restart offline analyze (incl. Atomic Insights): PASS")

planned = req(
    "POST",
    "/v1/experiments/plan",
    {
        "name": "k8s-post-restart",
        "stages": [
            {
                "stage_name": "post-restart",
                "node_id": "NODE-0",
                "profile": "ab",
                "load_mode": "remote",
                "engine": "httpx",
                "target_urls": ["http://mock-llm:30000"],
                "concurrency": 2,
                "num_requests": 4,
                "max_tokens": 8,
                "extra_params": {"metrics_urls": ["http://mock-llm:30000/metrics"]},
            }
        ],
    },
)
exp = planned["experiment"]
job = req(
    "POST",
    f"/v1/experiments/{exp['experiment_id']}/confirm",
    extra_headers={
        "If-Match": str(exp["resource_version"]),
        "Idempotency-Key": f"k8s-post-restart-{time.time_ns()}",
    },
)
done = req("GET", f"/v1/jobs/{job['job_id']}/wait?max_wait=60")
assert done["status"] == "completed" and done["run"]["status"] == "COMPLETED", done
assert done["run"]["summary"]["stages"][0]["metrics"]["cache_hit_rate"] == 0.91, done
print("post-restart metrics run: PASS")
PY

echo "[7/9] Injecting Node Agent outage for NODE-1 ..."
kubectl -n "$NS" scale deploy/inferbench-agent-hg231 --replicas=0
NODE1_SCALED_DOWN=1
for _ in $(seq 1 30); do
  if ! kubectl -n "$NS" get pods -l app=inferbench-agent-hg231 --no-headers 2>/dev/null | grep -q .; then
    break
  fi
  sleep 1
done

echo "[8/9] Verifying fail-closed behavior during node outage ..."
kubectl -n "$NS" exec -i deploy/inferbench-control -- python3 -B - << 'PY'
import json
import time
import urllib.error
import urllib.request

BASE = "http://inferbench-control:8800"
TOKEN = "inferbench-local-k8s-token"
HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN}


def req(method, path, body=None, extra_headers=None, timeout=60):
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
    return json.loads(payload.decode("utf-8")) if payload.strip() else {}


planned = req(
    "POST",
    "/v1/experiments/plan",
    {
        "name": f"k8s-node-outage-{time.time_ns()}",
        "stages": [
            {
                "stage_name": "node-outage",
                "node_id": "NODE-1",
                "profile": "ab",
                "load_mode": "remote",
                "engine": "httpx",
                "target_urls": ["http://mock-llm:30000"],
                "concurrency": 1,
                "num_requests": 1,
                "max_tokens": 8,
            }
        ],
    },
)
exp = planned["experiment"]
try:
    req(
        "POST",
        f"/v1/experiments/{exp['experiment_id']}/confirm",
        extra_headers={
            "If-Match": str(exp["resource_version"]),
            "Idempotency-Key": f"k8s-node-outage-{time.time_ns()}",
        },
    )
    raise AssertionError("confirm must fail closed when the target agent is unreachable")
except RuntimeError as exc:
    outage_error = str(exc)
assert "502" in outage_error and "unreachable" in outage_error.lower(), outage_error
detail = req("GET", f"/v1/experiments/{exp['experiment_id']}")
assert detail["experiment"]["status"] == "DRAFT", detail
assert not detail["runs"], detail
print("node outage fail-closed: PASS", {"error": outage_error[:160]})
PY

echo "[9/9] Restoring NODE-1 and verifying recovery ..."
kubectl -n "$NS" scale deploy/inferbench-agent-hg231 --replicas=1
kubectl -n "$NS" rollout status deploy/inferbench-agent-hg231 --timeout=180s
NODE1_SCALED_DOWN=0
sleep 2
kubectl -n "$NS" exec -i deploy/inferbench-control -- python3 -B - << 'PY'
import json
import time
import urllib.error
import urllib.request

BASE = "http://inferbench-control:8800"
TOKEN = "inferbench-local-k8s-token"
HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN}
AGENT_HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN, "X-Protocol-Version": "1.0"}


def call(method, url, headers, body=None, timeout=60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            payload = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc
    return json.loads(payload.decode("utf-8")) if payload.strip() else {}


# The restarted agent advertises current hardware telemetry. Preserve its live
# capabilities (including the mock-LLM allowlist) while restoring inventory metadata.
restored_caps = call("GET", "http://inferbench-agent-hg231:8810/v1/capabilities", HEADERS)
assert restored_caps.get("allowed_target_hosts") == ["mock-llm"], restored_caps
call(
    "POST",
    f"{BASE}/v1/nodes/register",
    HEADERS,
    {
        "node_id": "NODE-1",
        "hostname": "inferbench-agent-hg231",
        "host_ip": "inferbench-agent-hg231",
        "agent_port": 8810,
        "arch": "x86_64",
        "vendor": "hygon",
        "card_count": int(restored_caps.get("card_count") or 0),
        "capabilities": restored_caps,
    },
)

planned = call(
    "POST",
    f"{BASE}/v1/experiments/plan",
    HEADERS,
    {
        "name": f"k8s-node-recovery-{time.time_ns()}",
        "stages": [
            {
                "stage_name": "node-recovery",
                "node_id": "NODE-1",
                "profile": "ab",
                "load_mode": "remote",
                "engine": "httpx",
                "target_urls": ["http://mock-llm:30000"],
                "concurrency": 2,
                "num_requests": 4,
                "max_tokens": 8,
                "extra_params": {"metrics_urls": ["http://mock-llm:30000/metrics"]},
            }
        ],
    },
)
exp = planned["experiment"]
job = call(
    "POST",
    f"{BASE}/v1/experiments/{exp['experiment_id']}/confirm",
    {**HEADERS, "If-Match": str(exp["resource_version"]), "Idempotency-Key": f"k8s-node-recovery-{time.time_ns()}"},
)
done = call("GET", f"{BASE}/v1/jobs/{job['job_id']}/wait?max_wait=60", HEADERS, timeout=75)
assert done["status"] == "completed" and done["run"]["status"] == "COMPLETED", done
assert done["run"]["summary"]["stages"][0]["metrics"]["cache_hit_rate"] == 0.91, done
deadline = time.monotonic() + 10
agent_health = {}
while time.monotonic() < deadline:
    agent_health = call("GET", "http://inferbench-agent-hg231:8810/v1/health", AGENT_HEADERS)
    if agent_health.get("active_lease") is None:
        break
    time.sleep(0.1)
assert agent_health.get("active_lease") is None, agent_health
fleet_after = call("GET", f"{BASE}/v1/nodes", HEADERS)
assert len(fleet_after) == 8, fleet_after
assert all(node.get("status") == "online" for node in fleet_after), [
    (node.get("node_id"), node.get("status"), node.get("last_seen_at")) for node in fleet_after
]
expected_fleet = {
    "NODE-0": ("x86_64", "hygon"), "NODE-1": ("x86_64", "hygon"),
    "NODE-2": ("x86_64", "hygon"), "NODE-3": ("x86_64", "hygon"),
    "NODE-4": ("x86_64", "hygon"), "NODE-5": ("x86_64", "hygon"),
    "NODE-6": ("aarch64", "ascend"), "NODE-7": ("aarch64", "ascend"),
}
for node in fleet_after:
    caps = node.get("capabilities") or {}
    assert (caps.get("arch"), caps.get("vendor")) == expected_fleet[node["node_id"]], node
    assert caps.get("allowed_target_hosts") == ["mock-llm"], node
    assert isinstance(node.get("card_count"), int) and node["card_count"] >= 0, node
print("fleet online after restart/recovery: PASS")
print("node recovery: PASS")
PY

echo "[OK] Bounded-max local K8s simulation passed:"
echo "     8 logical nodes | remote + local_agent | 8-way wave | lease conflict/renewal/expiry/watchdog"
echo "     Mock /metrics + safety gates | async export + Control restart | node outage/recovery | offline analyze"
