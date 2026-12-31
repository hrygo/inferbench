#!/usr/bin/env bash
set -euo pipefail

NS="${INFERBENCH_K8S_NS:-inferbench-lab}"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
MANIFEST="$ROOT/deploy/k8s/inferbench-local-k8s.yaml"
SPEC_DIR="$ROOT/docs/architecture/inference-optimization/specs/1221"
NODE_DEPLOYMENTS=(
  inferbench-agent-hg230
  inferbench-agent-hg231
  inferbench-agent-hg232
)

QUICK_MODE=0
SKIP_BUILD="${INFERBENCH_SKIP_BUILD:-0}"
SKIP_DEPLOY=0
EXPORT_DIR=""

usage() {
  cat <<'EOF'
Usage: bash deploy/k8s/run-1221-ab-k8s.sh [OPTIONS]

Run the 1221 three-way comparison suite (Baseline-B on NODE-0, 1221A on NODE-1,
1221B on NODE-2) against the local Kubernetes simulation cluster.

Options:
  --quick            Scale down requests/tokens/concurrency for fast mock-llm smoke run
  --skip-build       Skip docker build (reuse existing image tag)
  --skip-deploy      Skip docker build and kubectl apply (assume cluster is already running)
  --export-dir DIR   Save exported offline bundle & analysis report to DIR
  -h, --help         Show this help
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --quick)
      QUICK_MODE=1
      shift
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --skip-deploy)
      SKIP_DEPLOY=1
      shift
      ;;
    --export-dir)
      EXPORT_DIR="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

for f in baseline_b_eval.json 1221a_eval.json 1221b_eval.json; do
  if [[ ! -f "$SPEC_DIR/$f" ]]; then
    echo "ERROR: missing experiment spec: $SPEC_DIR/$f" >&2
    exit 1
  fi
done

# Align docker context with Docker Desktop kubeconfig if applicable.
if [[ -z "${DOCKER_CONTEXT:-}" ]]; then
  kube_ctx="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "$kube_ctx" == "docker-desktop" ]] && docker context inspect desktop-linux >/dev/null 2>&1; then
    export DOCKER_CONTEXT=desktop-linux
  fi
fi

if [[ "$SKIP_DEPLOY" != "1" ]]; then
  if [[ -z "${INFERBENCH_IMAGE_TAG:-}" ]]; then
    INFERBENCH_IMAGE_TAG="eval1221-$(date +%Y%m%d%H%M%S)"
  fi
  IMAGE="inferbench-local:${INFERBENCH_IMAGE_TAG}"

  if [[ "$SKIP_BUILD" == "1" ]]; then
    if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
      echo "ERROR: --skip-build set but local image does not exist: $IMAGE" >&2
      exit 1
    fi
    echo "[1/4] Using prebuilt local Docker image $IMAGE ..."
  else
    echo "[1/4] Building local Docker image $IMAGE ..."
    docker build -f "$ROOT/deploy/k8s/Dockerfile" -t "$IMAGE" "$ROOT"
  fi

  echo "[2/4] Applying K8s manifests into namespace $NS ..."
  sed "s|inferbench-local:dev|$IMAGE|g" "$MANIFEST" | kubectl apply -f -

  echo "[3/4] Waiting for Control Plane, NODE-0..NODE-2 Agents, and Mock LLM ..."
  for dep in inferbench-control "${NODE_DEPLOYMENTS[@]}" mock-llm; do
    kubectl -n "$NS" rollout status "deploy/$dep" --timeout=180s
  done
  sleep 2
else
  echo "[1/4] --skip-deploy enabled; verifying existing pods in namespace $NS ..."
  for dep in inferbench-control "${NODE_DEPLOYMENTS[@]}" mock-llm; do
    kubectl -n "$NS" rollout status "deploy/$dep" --timeout=60s
  done
fi

STAMP="$(date +%Y%m%d%H%M%S)"
if [[ -z "$EXPORT_DIR" ]]; then
  EXPORT_DIR="/tmp/inferbench-1221-k8s-${STAMP}"
fi
mkdir -p "$EXPORT_DIR"

PAYLOAD_B64="$(python3 - "$SPEC_DIR" "$QUICK_MODE" <<'PY'
import base64
import json
import sys
from pathlib import Path

spec_dir = Path(sys.argv[1])
quick = sys.argv[2] == "1"
files = [
    ("baseline_b", "baseline_b_eval.json"),
    ("1221a", "1221a_eval.json"),
    ("1221b", "1221b_eval.json"),
]

specs = []
for cohort, fname in files:
    data = json.loads((spec_dir / fname).read_text(encoding="utf-8"))
    if quick:
        for st in data.get("stages", []):
            st["concurrency"] = min(int(st.get("concurrency", 2)), 2)
            st["num_requests"] = min(int(st.get("num_requests", 4)), 4)
            st["prompt_tokens"] = min(int(st.get("prompt_tokens", 128)), 128)
            st["max_tokens"] = min(int(st.get("max_tokens", 16)), 16)
            ep = st.get("extra_params")
            if isinstance(ep, dict):
                if "duration_sec" in ep:
                    ep["duration_sec"] = min(int(ep["duration_sec"]), 3)
                if "num_requests" in ep:
                    ep["num_requests"] = min(int(ep["num_requests"]), 4)
    specs.append({"cohort": cohort, "spec": data})

raw = json.dumps({"quick": quick, "specs": specs}).encode("utf-8")
print(base64.b64encode(raw).decode("ascii"))
PY
)"

echo "[4/4] Submitting Baseline-B (NODE-0), 1221A (NODE-1), 1221B (NODE-2) in parallel ..."
kubectl -n "$NS" exec -i deploy/inferbench-control -- env \
  PAYLOAD_B64="$PAYLOAD_B64" \
  RUN_STAMP="$STAMP" \
  python3 -B - <<'PY'
import base64
import concurrent.futures
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

from inferbench.interfaces.composition import build_analyze_bundle_use_case

SCHEME = "http"
BASE = f"{SCHEME}://inferbench-control:8800"
TOKEN = os.environ.get("INFERBENCH_CLUSTER_TOKEN", "inferbench-local-k8s-token")
HEADERS = {"Content-Type": "application/json", "X-Cluster-Token": TOKEN}
STAMP = os.environ["RUN_STAMP"]
PAYLOAD = json.loads(base64.b64decode(os.environ["PAYLOAD_B64"]).decode("utf-8"))

EXPECTED_NODES = ("NODE-0", "NODE-1", "NODE-2")
AGENT_HEADERS = dict(HEADERS)
AGENT_HEADERS["X-Protocol-Version"] = "1.0"


def req(method, path, body=None, extra_headers=None, raw=False, timeout=120):
    hdrs = dict(HEADERS)
    if extra_headers:
        hdrs.update(extra_headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            content = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
    if raw:
        return content
    return json.loads(content.decode("utf-8")) if content.strip() else {}


# Wait for control plane health
deadline = time.monotonic() + 20
while time.monotonic() < deadline:
    try:
        req("GET", "/v1/health", timeout=10)
        break
    except Exception:
        time.sleep(0.3)

# Let the agents' own registration supply their live pod addresses and
# capabilities. Manually re-registering by service DNS would clobber both.
def node_ready(node):
    if node.get("status") != "online":
        return False
    url = f"http://{node['host_ip']}:{int(node.get('agent_port', 8810))}/v1/health"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT_HEADERS), timeout=5) as resp:
            return resp.status == 200
    except Exception:
        return False


node_deadline = time.monotonic() + 30
nodes_by_id = {}
while time.monotonic() < node_deadline:
    try:
        nodes_by_id = {n["node_id"]: n for n in req("GET", "/v1/nodes")}
        if all(node_ready(nodes_by_id.get(node_id, {})) for node_id in EXPECTED_NODES):
            break
    except Exception:
        pass
    time.sleep(0.5)
else:
    missing = [n for n in EXPECTED_NODES if not node_ready(nodes_by_id.get(n, {}))]
    raise SystemExit(f"Nodes not reachable after deploy: {missing}; known={sorted(nodes_by_id)}")
print("Reachable experiment nodes:", ", ".join(EXPECTED_NODES))


def run_cohort(item):
    cohort = item["cohort"]
    spec = item["spec"]
    exp_name = f"{spec['name']}-k8s-{STAMP}"
    planned = req("POST", "/v1/experiments/plan", {"name": exp_name, "stages": spec["stages"]})
    exp = planned["experiment"]
    warnings = planned.get("warnings") or []
    job = req(
        "POST",
        f"/v1/experiments/{exp['experiment_id']}/confirm",
        extra_headers={
            "If-Match": str(exp["resource_version"]),
            "Idempotency-Key": f"1221-{cohort}-{STAMP}",
        },
    )
    wait_deadline = time.monotonic() + (180 if PAYLOAD["quick"] else 600)
    done = {"status": None}
    while time.monotonic() < wait_deadline:
        remaining = max(0.1, wait_deadline - time.monotonic())
        chunk = min(90.0, remaining)
        done = req(
            "GET",
            f"/v1/jobs/{job['job_id']}/wait?max_wait={chunk}",
            timeout=chunk + 30,
        )
        if done.get("status") in ("completed", "failed", "aborted"):
            break
    return {
        "cohort": cohort,
        "experiment_id": exp["experiment_id"],
        "stage_count": len(spec["stages"]),
        "warnings": warnings,
        "job_status": done.get("status"),
        "run_status": (done.get("run") or {}).get("status"),
        "overall_verdict": ((done.get("run") or {}).get("summary") or {}).get("overall_verdict"),
        "error": done.get("error"),
    }


started = time.monotonic()
with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
    results = list(pool.map(run_cohort, PAYLOAD["specs"]))
wall_sec = round(time.monotonic() - started, 2)

print(f"\n=== 1221 Three-Way K8s Run Summary (quick={PAYLOAD['quick']}, wall={wall_sec}s) ===")
print(f"{'Cohort':<12} {'Stages':<7} {'Job':<10} {'Run':<10} {'Verdict':<8} {'Experiment ID'}")
exp_ids = []
all_ok = True
for r in results:
    print(
        f"{r['cohort']:<12} {r['stage_count']:<7} {str(r['job_status']):<10} "
        f"{str(r['run_status']):<10} {str(r['overall_verdict']):<8} {r['experiment_id']}"
    )
    if r["warnings"]:
        print(f"  warnings({r['cohort']}): {r['warnings']}")
    if r["error"]:
        print(f"  error({r['cohort']}): {r['error']}")
    exp_ids.append(r["experiment_id"])
    if r["job_status"] != "completed" or r["run_status"] != "COMPLETED" or r["overall_verdict"] != "PASS":
        all_ok = False

if not all_ok:
    raise SystemExit("One or more cohorts failed in K8s simulation.")

# Export all 3 experiments together and run the offline analysis
export_job = req("POST", "/v1/mirrors/export", {"experiment_ids": exp_ids}, timeout=240)
assert export_job["status"] == "completed", export_job
archive_bytes = req("GET", f"/v1/mirrors/exports/{export_job['export_id']}/download", raw=True)

out_root = Path(f"/tmp/inferbench-1221-export-{STAMP}")
out_root.mkdir(parents=True, exist_ok=True)
archive_path = out_root / f"inferbench_1221_{STAMP}.tar.gz"
archive_path.write_bytes(archive_bytes)

report, files = build_analyze_bundle_use_case().execute(archive_path, out_dir=out_root / "report")
summary_path = out_root / "run_summary.json"
summary_path.write_text(
    json.dumps(
        {
            "quick": PAYLOAD["quick"],
            "wall_sec": wall_sec,
            "cohorts": results,
            "analysis_overall_verdict": report.overall_verdict,
            "analysis_summary": report.summary,
            "analysis_perf_comparisons": list(report.perf_comparisons),
            "analysis_files": {k: str(v) for k, v in files.items()},
        },
        ensure_ascii=False,
        indent=2,
    ),
    encoding="utf-8",
)
assert report.overall_verdict == "PASS", report
print(
    f"[OK] Exported 3 cohorts ({len(archive_bytes)} bytes), "
    f"Offline analysis report={sorted(files.keys())}, summary={summary_path}"
)
PY

POD_NAME="$(kubectl -n "$NS" get pods -l app=inferbench-control -o jsonpath='{.items[0].metadata.name}')"
kubectl -n "$NS" cp "${POD_NAME}:/tmp/inferbench-1221-export-${STAMP}" "$EXPORT_DIR" >/dev/null
kubectl -n "$NS" exec "$POD_NAME" -- rm -rf "/tmp/inferbench-1221-export-${STAMP}" >/dev/null || true

echo "[DONE] Artifacts copied to: $EXPORT_DIR"
