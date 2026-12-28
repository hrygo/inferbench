#!/usr/bin/env bash
set -euo pipefail

# Real Kubernetes acceptance for the unified installer.
# Covers (1) separate control + agent pods and (2) default all-in-one mode.
# Preferred canonical release installer:
#   INFERBENCH_INSTALLER_ARCHIVE=/path/to/inferbench-installer-aarch64-<version>-<date>.tar.gz \
#     bash deploy/k8s/verify-installer-k8s.sh
# Legacy local-compat self-extracting installer:
#   INFERBENCH_RUN_INSTALLER=/path/to/inferbench-installer-aarch64-<date>.run \
#     bash deploy/k8s/verify-installer-k8s.sh

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CANONICAL_INSTALLER="${INFERBENCH_INSTALLER_ARCHIVE:-}"
LEGACY_RUN_INSTALLER="${INFERBENCH_RUN_INSTALLER:-}"

if [[ -n "$CANONICAL_INSTALLER" && -n "$LEGACY_RUN_INSTALLER" ]]; then
  echo "ERROR: set only one of INFERBENCH_INSTALLER_ARCHIVE or INFERBENCH_RUN_INSTALLER" >&2
  exit 2
fi
if [[ -n "$CANONICAL_INSTALLER" ]]; then
  INSTALLER_FILE="$CANONICAL_INSTALLER"
  INSTALLER_KIND="canonical"
elif [[ -n "$LEGACY_RUN_INSTALLER" ]]; then
  INSTALLER_FILE="$LEGACY_RUN_INSTALLER"
  INSTALLER_KIND="legacy-run"
else
  echo "ERROR: set INFERBENCH_INSTALLER_ARCHIVE to a canonical inferbench-installer-<arch>-<version>-<date>.tar.gz release installer (or INFERBENCH_RUN_INSTALLER for a legacy local .run)" >&2
  exit 2
fi
if [[ ! -f "$INSTALLER_FILE" ]]; then
  echo "ERROR: installer artifact not found: ${INSTALLER_FILE}" >&2
  exit 2
fi
INSTALLER_FILE="$(cd "$(dirname "$INSTALLER_FILE")" && pwd)/$(basename "$INSTALLER_FILE")"

# Docker defaults to whichever local context is active while kubeconfig may target
# Docker Desktop's own engine. Align contexts for this script's image build.
if [[ -z "${DOCKER_CONTEXT:-}" ]]; then
  kube_ctx="$(kubectl config current-context 2>/dev/null || true)"
  if [[ "$kube_ctx" == "docker-desktop" ]] && docker context inspect desktop-linux >/dev/null 2>&1; then
    export DOCKER_CONTEXT=desktop-linux
  fi
fi

KUBE_ARCH="$(kubectl get nodes -o jsonpath='{.items[0].status.nodeInfo.architecture}' 2>/dev/null || true)"
case "$KUBE_ARCH" in
  arm64) EXPECTED_ARCH="aarch64"; PLATFORM="linux/arm64" ;;
  amd64) EXPECTED_ARCH="x86_64"; PLATFORM="linux/amd64" ;;
  *) echo "ERROR: unable to determine supported Kubernetes node architecture: '${KUBE_ARCH}'" >&2; exit 1 ;;
esac
INSTALLER_BASENAME="$(basename "$INSTALLER_FILE")"
INSTALLER_VERSION=""
INSTALLER_DATE=""
if [[ "$INSTALLER_BASENAME" != *"${EXPECTED_ARCH}"* ]]; then
  echo "ERROR: Kubernetes nodes are ${KUBE_ARCH}, but installer name is ${INSTALLER_BASENAME} (expected ${EXPECTED_ARCH})" >&2
  exit 1
fi
if [[ "$INSTALLER_KIND" == "canonical" ]]; then
  if [[ ! "$INSTALLER_BASENAME" =~ ^inferbench-installer-${EXPECTED_ARCH}-([0-9]+\.[0-9]+\.[0-9]+)-([0-9]{8})\.tar\.gz$ ]]; then
    echo "ERROR: canonical installer must match inferbench-installer-${EXPECTED_ARCH}-<version>-<date>.tar.gz: ${INSTALLER_BASENAME}" >&2
    exit 1
  fi
  INSTALLER_VERSION="${BASH_REMATCH[1]}"
  INSTALLER_DATE="${BASH_REMATCH[2]}"
  if [[ -f "$(dirname "$INSTALLER_FILE")/SHA256SUMS" ]]; then
    EXPECTED_INSTALLER_SHA256="$(python3 - "$(dirname "$INSTALLER_FILE")/SHA256SUMS" "$INSTALLER_BASENAME" <<'PY'
import pathlib
import sys

sums = pathlib.Path(sys.argv[1])
name = sys.argv[2]
for line in sums.read_text(encoding="utf-8").splitlines():
    parts = line.split()
    if len(parts) == 2 and parts[1] == name:
        print(parts[0])
        break
else:
    raise SystemExit(f"ERROR: {name} is not listed in {sums}")
PY
)"
  else
    EXPECTED_INSTALLER_SHA256=""
  fi
else
  EXPECTED_INSTALLER_SHA256=""
fi
INSTALLER_SHA256="$(python3 - "$INSTALLER_FILE" <<'PY'
import hashlib
import sys

digest = hashlib.sha256()
with open(sys.argv[1], "rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
print(digest.hexdigest())
PY
)"
if [[ -n "$EXPECTED_INSTALLER_SHA256" && "$EXPECTED_INSTALLER_SHA256" != "$INSTALLER_SHA256" ]]; then
  echo "ERROR: SHA-256 mismatch for ${INSTALLER_BASENAME}: SHA256SUMS says ${EXPECTED_INSTALLER_SHA256}, got ${INSTALLER_SHA256}" >&2
  exit 1
fi

case "$EXPECTED_ARCH" in
  aarch64) DEFAULT_VENDOR="ascend" ;;
  x86_64) DEFAULT_VENDOR="hygon" ;;
esac
if [[ "$INSTALLER_KIND" == "canonical" ]]; then
  POD_INSTALL_PREFIX="bash /opt/inferbench-installer/deploy/install-inferbench.sh --kit-tar /opt/${INSTALLER_BASENAME}"
  AGENT_HOST_FLAG='--host-ip "$POD_IP"'
else
  POD_INSTALL_PREFIX="/opt/${INSTALLER_BASENAME}"
  AGENT_HOST_FLAG=''
fi

STAMP="$(date +%Y%m%d%H%M%S)"
NAMESPACE="inferbench-installer-verify-${STAMP}"
IMAGE="inferbench-installer-verify:${STAMP}"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-k8s-installer.XXXXXX")"
chmod 700 "$WORK_DIR"
MANIFEST="${WORK_DIR}/manifest.yaml"
SECRET_MANIFEST="${WORK_DIR}/secret.yaml"
TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"

cleanup() {
  local rc=$?
  kubectl delete namespace "$NAMESPACE" --ignore-not-found --timeout=60s >/dev/null 2>&1 || true
  docker image rm -f "$IMAGE" >/dev/null 2>&1 || true
  rm -rf "$WORK_DIR" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT

echo "[1/7] Building installer test image ${IMAGE} (${PLATFORM}) ..."
BUILD_CONTEXT="${WORK_DIR}/build-context"
mkdir -p "$BUILD_CONTEXT"
cp -p "$INSTALLER_FILE" "${BUILD_CONTEXT}/${INSTALLER_BASENAME}"
docker build \
  --platform "$PLATFORM" \
  -f "$ROOT/deploy/k8s/installer.Dockerfile" \
  --build-arg "INSTALLER_FILE=${INSTALLER_BASENAME}" \
  --build-arg "INSTALLER_SHA256=${INSTALLER_SHA256}" \
  -t "$IMAGE" \
  "$BUILD_CONTEXT"

echo "[2/7] Creating isolated namespace ${NAMESPACE} ..."
kubectl create namespace "$NAMESPACE" >/dev/null
kubectl label namespace "$NAMESPACE" app.kubernetes.io/managed-by=inferbench-installer-verify >/dev/null

(
  umask 077
  cat > "$SECRET_MANIFEST" <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: inferbench-installer-token
  namespace: ${NAMESPACE}
type: Opaque
stringData:
  token: "${TOKEN}"
EOF
)
kubectl apply -f "$SECRET_MANIFEST" >/dev/null

cat > "$MANIFEST" <<EOF
apiVersion: v1
kind: Service
metadata:
  name: inferbench-installer-control
  namespace: ${NAMESPACE}
spec:
  selector:
    app: inferbench-installer-control
  ports:
    - name: http
      port: 8800
      targetPort: 8800
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: inferbench-installer-control
  namespace: ${NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: inferbench-installer-control
  template:
    metadata:
      labels:
        app: inferbench-installer-control
    spec:
      containers:
        - name: control
          image: ${IMAGE}
          imagePullPolicy: IfNotPresent
          command: ["/bin/bash", "-lc"]
          args:
            - |
              set -euo pipefail
              ${POD_INSTALL_PREFIX} --mode control \\
                --install-root /opt/inferbench \\
                --advertise-host inferbench-installer-control \\
                --token-file /run/secrets/inferbench/token \\
                --service-manager process
              exec sleep infinity
          ports:
            - name: http
              containerPort: 8800
          readinessProbe:
            httpGet:
              path: /v1/health
              port: 8800
            initialDelaySeconds: 2
            periodSeconds: 2
            timeoutSeconds: 2
          volumeMounts:
            - name: token
              mountPath: /run/secrets/inferbench
              readOnly: true
            - name: state
              mountPath: /var/lib/inferbench
      volumes:
        - name: token
          secret:
            secretName: inferbench-installer-token
            defaultMode: 0400
        - name: state
          emptyDir: {}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: inferbench-installer-agent
  namespace: ${NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: inferbench-installer-agent
  template:
    metadata:
      labels:
        app: inferbench-installer-agent
    spec:
      containers:
        - name: agent
          image: ${IMAGE}
          imagePullPolicy: IfNotPresent
          command: ["/bin/bash", "-lc"]
          args:
            - |
              set -euo pipefail
              ${POD_INSTALL_PREFIX} --mode agent \\
                --install-root /opt/inferbench \\
                --control-url http://inferbench-installer-control:8800 \\
                --token-file /run/secrets/inferbench/token \\
                --node-id k8s-agent \\
                --vendor ${DEFAULT_VENDOR} \\
                ${AGENT_HOST_FLAG} \\
                --service-manager process
              exec sleep infinity
          env:
            - name: POD_IP
              valueFrom:
                fieldRef:
                  fieldPath: status.podIP
            - name: INFERBENCH_HOST_IP
              valueFrom:
                fieldRef:
                  fieldPath: status.podIP
          ports:
            - name: agent
              containerPort: 8810
          readinessProbe:
            tcpSocket:
              port: 8810
            initialDelaySeconds: 2
            periodSeconds: 2
            timeoutSeconds: 2
          volumeMounts:
            - name: token
              mountPath: /run/secrets/inferbench
              readOnly: true
            - name: work
              mountPath: /var/lib/inferbench-agent
      volumes:
        - name: token
          secret:
            secretName: inferbench-installer-token
            defaultMode: 0400
        - name: work
          emptyDir: {}
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: inferbench-installer-all
  namespace: ${NAMESPACE}
spec:
  replicas: 1
  selector:
    matchLabels:
      app: inferbench-installer-all
  template:
    metadata:
      labels:
        app: inferbench-installer-all
    spec:
      containers:
        - name: all-in-one
          image: ${IMAGE}
          imagePullPolicy: IfNotPresent
          command: ["/bin/bash", "-lc"]
          args:
            - |
              set -euo pipefail
              ${POD_INSTALL_PREFIX} \\
                --install-root /opt/inferbench \\
                --control-port 18800 \\
                --agent-port 18810 \\
                --node-id k8s-all-in-one \\
                --advertise-host 127.0.0.1 \\
                --service-manager process
              exec sleep infinity
          ports:
            - name: control
              containerPort: 18800
            - name: agent
              containerPort: 18810
          readinessProbe:
            httpGet:
              path: /v1/health
              port: 18800
            initialDelaySeconds: 2
            periodSeconds: 2
            timeoutSeconds: 2
          volumeMounts:
            - name: all-state
              mountPath: /var/lib/inferbench
            - name: all-work
              mountPath: /var/lib/inferbench-agent
      volumes:
        - name: all-state
          emptyDir: {}
        - name: all-work
          emptyDir: {}
EOF
kubectl apply -f "$MANIFEST" >/dev/null

echo "[3/7] Waiting for split control plane, split agent, and all-in-one pod ..."
for dep in inferbench-installer-control inferbench-installer-agent inferbench-installer-all; do
  kubectl -n "$NAMESPACE" rollout status "deploy/${dep}" --timeout=240s
done

# Canonical installers deliberately omit personal tokens from dsh-client.env, so
# CLI calls must load the control plane's environment (cluster token + URL).
run_control_cli() {
  local deployment="$1"
  shift
  kubectl -n "$NAMESPACE" exec "deploy/${deployment}" -- bash -lc '
set -euo pipefail
set -a
. /etc/inferbench/control.env
set +a
export INFERBENCH_CONTROL_URL="${INFERBENCH_ADVERTISED_CONTROL_URL:-http://127.0.0.1:${INFERBENCH_CONTROL_PORT:-8800}}"
exec /opt/inferbench/bin/inferbench "$@"
' bash "$@"
}

wait_for_node() {
  local deployment="$1"
  local node_id="$2"
  local attempt nodes_json
  for attempt in $(seq 1 45); do
    nodes_json="$(run_control_cli "$deployment" api nodes 2>/dev/null || true)"
    if python3 - "$nodes_json" "$node_id" <<'PY'
import json, sys
try:
    payload = json.loads(sys.argv[1])
except Exception:
    raise SystemExit(1)
nodes = payload if isinstance(payload, list) else payload.get("nodes", [])
node = next((n for n in nodes if n.get("node_id") == sys.argv[2]), None)
raise SystemExit(0 if node and str(node.get("status", "")).lower() == "online" else 1)
PY
    then
      return 0
    fi
    sleep 1
  done
  echo "ERROR: ${node_id} did not register as online with ${deployment}" >&2
  kubectl -n "$NAMESPACE" get pods -o wide >&2 || true
  for dep in inferbench-installer-control inferbench-installer-agent inferbench-installer-all; do
    echo "--- logs deploy/${dep} ---" >&2
    kubectl -n "$NAMESPACE" logs "deploy/${dep}" --tail=120 >&2 || true
  done
  return 1
}

echo "[4/7] Verifying cross-pod control <-> agent association ..."
wait_for_node inferbench-installer-control k8s-agent
if [[ "$INSTALLER_KIND" == "canonical" ]]; then
  run_control_cli inferbench-installer-control doctor --strict > "${WORK_DIR}/split-doctor.json"
else
  run_control_cli inferbench-installer-control doctor > "${WORK_DIR}/split-doctor.json"
fi
python3 - "${WORK_DIR}/split-doctor.json" "$INSTALLER_KIND" <<'PY'
import json, sys
report = json.load(open(sys.argv[1], encoding="utf-8"))
checks = {item["check"]: item["status"] for item in report.get("checks", [])}
required = ["python_runtime", "core_dependencies", "client_env", "control_plane"]
if sys.argv[2] == "canonical":
    assert report.get("overall") == "PASS", report
    required += ["skills_and_contract", "external_toolchains"]
for name in required:
    assert checks.get(name) == "PASS", checks
print("split doctor:", report.get("overall"), checks)
PY

echo "[5/7] Verifying default all-in-one mode ..."
wait_for_node inferbench-installer-all k8s-all-in-one
if [[ "$INSTALLER_KIND" == "canonical" ]]; then
  run_control_cli inferbench-installer-all doctor --strict > "${WORK_DIR}/all-doctor.json"
else
  run_control_cli inferbench-installer-all doctor > "${WORK_DIR}/all-doctor.json"
fi
python3 - "${WORK_DIR}/all-doctor.json" "$INSTALLER_KIND" <<'PY'
import json, sys
report = json.load(open(sys.argv[1], encoding="utf-8"))
checks = {item["check"]: item["status"] for item in report.get("checks", [])}
required = ["python_runtime", "core_dependencies", "client_env", "control_plane"]
if sys.argv[2] == "canonical":
    assert report.get("overall") == "PASS", report
    required += ["skills_and_contract", "external_toolchains"]
for name in required:
    assert checks.get(name) == "PASS", checks
print("all-in-one doctor:", report.get("overall"), checks)
PY

echo "[6/7] Checking Web UI, service state, and registration APIs ..."
kubectl -n "$NAMESPACE" exec -i deploy/inferbench-installer-control -- \
  /opt/inferbench/current/runtime/bin/python3 - <<'PY'
import urllib.request
with urllib.request.urlopen("http://127.0.0.1:8800/", timeout=5) as response:
    assert response.status == 200, response.status
    body = response.read().decode("utf-8", errors="replace")
    assert "InferBench" in body
print("control Web UI: HTTP 200")
PY
kubectl -n "$NAMESPACE" exec deploy/inferbench-installer-all -- \
  inferbench-service control status
kubectl -n "$NAMESPACE" exec deploy/inferbench-installer-all -- \
  inferbench-service agent status
python3 - "$(run_control_cli inferbench-installer-control api nodes)" <<'PY'
import json, sys
nodes = json.loads(sys.argv[1])
assert any(node.get("node_id") == "k8s-agent" and str(node.get("status")).lower() == "online" for node in nodes)
assert len(nodes) >= 1
print(f"split control registered nodes: {len(nodes)}")
PY

if [[ "$INSTALLER_KIND" == "canonical" ]]; then
  echo "Verifying seeded canonical agent bank for both architectures ..."
  run_control_cli inferbench-installer-control api agent-packages > "${WORK_DIR}/agent-packages.json"
  EMBEDDED_AGENT_SPEC="$(python3 - "$INSTALLER_FILE" "$EXPECTED_ARCH" <<'PY'
import json, sys, tarfile
from pathlib import PurePosixPath

opposite = "x86_64" if sys.argv[2] == "aarch64" else "aarch64"
with tarfile.open(sys.argv[1], "r:gz") as archive:
    manifest = json.load(archive.extractfile("kit_manifest.json"))
matches = [
    item for item in manifest.get("agent_packages", [])
    if item.get("arch") == opposite and item.get("source") == "embedded"
]
assert len(matches) == 1, matches
item = matches[0]
name = item.get("filename") or PurePosixPath(item["path"]).name
print(name, item["size_bytes"], item["sha256"])
PY
)"
  read -r EMBEDDED_AGENT_NAME EMBEDDED_AGENT_SIZE EMBEDDED_AGENT_SHA256 <<< "$EMBEDDED_AGENT_SPEC"
  python3 - "${WORK_DIR}/agent-packages.json" "$NAMESPACE" "$EXPECTED_ARCH" "$INSTALLER_VERSION" "$INSTALLER_DATE" "$EMBEDDED_AGENT_NAME" "$EMBEDDED_AGENT_SIZE" "$EMBEDDED_AGENT_SHA256" <<'PY'
import json, subprocess, sys

payload_path, namespace, expected_arch, target_version, date_tag, opposite_name, opposite_size, opposite_sha = sys.argv[1:9]
report = json.load(open(payload_path, encoding="utf-8"))
packages = report.get("packages", []) if isinstance(report, dict) else report
by_arch = {}
for item in packages:
    by_arch.setdefault(str(item.get("arch", "")), []).append(item)

def only(items, predicate, label):
    matched = [item for item in items if predicate(item)]
    assert len(matched) == 1, (label, items)
    return matched[0]

expected_opposite = "x86_64" if expected_arch == "aarch64" else "aarch64"
expected_host_name = f"inferbench-agent-{expected_arch}-{target_version}-{date_tag}.tar.gz"
assert not any(str(item.get("filename", "")).startswith("inferbench-installer-") for item in packages), packages
self_record = only(
    by_arch.get(expected_arch, []),
    lambda item: item.get("filename") == expected_host_name,
    f"{expected_arch} host agent",
)
opposite_record = only(
    by_arch.get(expected_opposite, []),
    lambda item: item.get("filename") == opposite_name,
    f"{expected_opposite} embedded agent",
)
for record in (self_record, opposite_record):
    assert str(record.get("role") or "") == "agent", record
    assert str(record.get("inferbench_version") or "") == target_version, record
assert int(opposite_record.get("size_bytes") or 0) == int(opposite_size)

def pod_sha256(path: str) -> str:
    output = subprocess.check_output(
        ["kubectl", "-n", namespace, "exec", "deploy/inferbench-installer-control", "--", "sha256sum", path],
        text=True,
    )
    return output.split()[0]

assert pod_sha256(str(self_record["path"])) == str(self_record.get("sha256") or "")
assert pod_sha256(str(opposite_record["path"])) == opposite_sha
print(
    "seeded agent bank:",
    expected_arch,
    expected_host_name,
    "sha256 OK;",
    expected_opposite,
    opposite_name,
    "sha256 OK",
)
PY
fi

echo "[7/7] PASS: ${INSTALLER_KIND} installer control/agent association and all-in-one mode verified in Kubernetes namespace ${NAMESPACE}"
