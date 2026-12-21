#!/usr/bin/env bash
set -euo pipefail

# Real Kubernetes acceptance for the unified offline installer.
# Covers (1) separate control + agent pods and (2) default all-in-one mode.
# Usage: INFERBENCH_RUN_INSTALLER=/path/to/inferbench-installer-aarch64-*.run \
#          bash deploy/k8s/verify-installer-k8s.sh

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
INSTALLER_FILE="${INFERBENCH_RUN_INSTALLER:-}"

if [[ -z "$INSTALLER_FILE" ]]; then
  echo "ERROR: set INFERBENCH_RUN_INSTALLER to the unified inferbench-installer-*.run artifact" >&2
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
if [[ "$INSTALLER_BASENAME" != *"${EXPECTED_ARCH}"* ]]; then
  echo "ERROR: Kubernetes nodes are ${KUBE_ARCH}, but installer name is ${INSTALLER_BASENAME} (expected ${EXPECTED_ARCH})" >&2
  exit 1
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
docker build \
  --platform "$PLATFORM" \
  -f "$ROOT/deploy/k8s/installer.Dockerfile" \
  --build-arg "INSTALLER_FILE=${INSTALLER_BASENAME}" \
  -t "$IMAGE" \
  "$(dirname "$INSTALLER_FILE")"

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
              /opt/inferbench-installer.run --mode control \\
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
              /opt/inferbench-installer.run --mode agent \\
                --install-root /opt/inferbench \\
                --control-url http://inferbench-installer-control:8800 \\
                --token-file /run/secrets/inferbench/token \\
                --node-id k8s-agent \\
                --vendor hygon \\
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
              /opt/inferbench-installer.run \\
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

wait_for_node() {
  local deployment="$1"
  local node_id="$2"
  local attempt nodes_json
  for attempt in $(seq 1 45); do
    nodes_json="$(kubectl -n "$NAMESPACE" exec "deploy/${deployment}" -- \
      /opt/inferbench/bin/inferbench api nodes 2>/dev/null || true)"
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
  kubectl -n "$NAMESPACE" logs "deploy/${deployment}" --tail=80 >&2 || true
  return 1
}

echo "[4/7] Verifying cross-pod control <-> agent association ..."
wait_for_node inferbench-installer-control k8s-agent
kubectl -n "$NAMESPACE" exec deploy/inferbench-installer-control -- \
  /opt/inferbench/bin/inferbench doctor > "${WORK_DIR}/split-doctor.json"
python3 - "${WORK_DIR}/split-doctor.json" <<'PY'
import json, sys
report = json.load(open(sys.argv[1], encoding="utf-8"))
checks = {item["check"]: item["status"] for item in report.get("checks", [])}
assert checks.get("python_runtime") == "PASS", checks
assert checks.get("core_dependencies") == "PASS", checks
assert checks.get("client_env") == "PASS", checks
assert checks.get("control_plane") == "PASS", checks
print("split doctor:", report.get("overall"), checks)
PY

echo "[5/7] Verifying default all-in-one mode ..."
wait_for_node inferbench-installer-all k8s-all-in-one
kubectl -n "$NAMESPACE" exec deploy/inferbench-installer-all -- \
  /opt/inferbench/bin/inferbench doctor > "${WORK_DIR}/all-doctor.json"
python3 - "${WORK_DIR}/all-doctor.json" <<'PY'
import json, sys
report = json.load(open(sys.argv[1], encoding="utf-8"))
checks = {item["check"]: item["status"] for item in report.get("checks", [])}
assert checks.get("python_runtime") == "PASS", checks
assert checks.get("core_dependencies") == "PASS", checks
assert checks.get("client_env") == "PASS", checks
assert checks.get("control_plane") == "PASS", checks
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
python3 - "$(kubectl -n "$NAMESPACE" exec deploy/inferbench-installer-control -- /opt/inferbench/bin/inferbench api nodes)" <<'PY'
import json, sys
nodes = json.loads(sys.argv[1])
assert any(node.get("node_id") == "k8s-agent" and str(node.get("status")).lower() == "online" for node in nodes)
assert len(nodes) >= 1
print(f"split control registered nodes: {len(nodes)}")
PY

echo "[7/7] PASS: installer control/agent association and all-in-one mode verified in Kubernetes namespace ${NAMESPACE}"
