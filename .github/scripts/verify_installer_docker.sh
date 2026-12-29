#!/usr/bin/env bash
set -euo pipefail

# Docker acceptance for the self-contained role archives:
# 1. install an all-in-one control plane (control + local agent);
# 2. upload matching-architecture packages through the Control Plane API;
# 3. deploy a second node through the Control Plane SSH API using the unified
#    installer archive;
# 4. install a dedicated agent archive on a third node with a token file;
# 5. verify all nodes are online and `doctor --strict` passes on every node.
#
# Required:
#   INFERBENCH_INSTALLER_ARCHIVE=/path/to/inferbench-installer-<arch>-<version>-<date>.tar.gz
#   INFERBENCH_AGENT_ARCHIVE=/path/to/inferbench-agent-<arch>-<version>-<date>.tar.gz

INSTALLER="${INFERBENCH_INSTALLER_ARCHIVE:-}"
AGENT_INSTALLER="${INFERBENCH_AGENT_ARCHIVE:-}"

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 2
}

[[ -n "$INSTALLER" ]] || die "INFERBENCH_INSTALLER_ARCHIVE is required"
[[ -n "$AGENT_INSTALLER" ]] || die "INFERBENCH_AGENT_ARCHIVE is required"
[[ -f "$INSTALLER" ]] || die "installer not found: $INSTALLER"
[[ -f "$AGENT_INSTALLER" ]] || die "agent installer not found: $AGENT_INSTALLER"

INSTALLER="$(cd "$(dirname "$INSTALLER")" && pwd)/$(basename "$INSTALLER")"
AGENT_INSTALLER="$(cd "$(dirname "$AGENT_INSTALLER")" && pwd)/$(basename "$AGENT_INSTALLER")"
INSTALLER_NAME="$(basename "$INSTALLER")"
AGENT_INSTALLER_NAME="$(basename "$AGENT_INSTALLER")"

case "$INSTALLER_NAME" in
  inferbench-installer-*aarch64*.tar.gz)
    EXPECTED_ARCH="aarch64"
    DOCKER_PLATFORM="linux/arm64"
    VENDOR="ascend"
    ;;
  inferbench-installer-*x86_64*.tar.gz)
    EXPECTED_ARCH="x86_64"
    DOCKER_PLATFORM="linux/amd64"
    VENDOR="hygon"
    ;;
  *)
    die "installer archive must match inferbench-installer-<arch>-<version>-<date>.tar.gz: $INSTALLER_NAME"
    ;;
esac

case "$AGENT_INSTALLER_NAME" in
  inferbench-agent-*"$EXPECTED_ARCH"*.tar.gz) ;;
  *) die "agent archive must match $EXPECTED_ARCH: $AGENT_INSTALLER_NAME" ;;
esac

for value in "$INSTALLER_NAME" "$AGENT_INSTALLER_NAME"; do
  [[ "$value" =~ ^[A-Za-z0-9._-]+$ ]] || die "unsupported package filename: $value"
done

command -v docker >/dev/null 2>&1 || die "docker CLI is required"
docker info >/dev/null 2>&1 || die "Docker daemon is not reachable"
command -v python3 >/dev/null 2>&1 || die "python3 is required for JSON assertions"

SUFFIX="${GITHUB_RUN_ID:-local}-$$"
NETWORK="ib-ci-smoke-net-${SUFFIX}"
CONTROL="ib-ci-smoke-control-${SUFFIX}"
SSH_NODE="ib-ci-smoke-node-ssh-${SUFFIX}"
AGENT_NODE="ib-ci-smoke-node-agent-${SUFFIX}"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-docker-smoke.XXXXXX")"
chmod 700 "$WORK_DIR"

cleanup() {
  local rc=$?
  docker rm -f "$CONTROL" "$SSH_NODE" "$AGENT_NODE" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
  rm -rf -- "$WORK_DIR" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT

echo "[1/7] Checking archive integrity ..."
tar -tzf "$INSTALLER" >/dev/null
tar -tzf "$AGENT_INSTALLER" >/dev/null

echo "[2/7] Starting isolated containers (${DOCKER_PLATFORM}) ..."
docker network create "$NETWORK" >/dev/null
for spec in \
  "${CONTROL}:control-node" \
  "${SSH_NODE}:ssh-node" \
  "${AGENT_NODE}:agent-node"; do
  container="${spec%%:*}"
  hostname="${spec##*:}"
  docker run -d \
    --name "$container" \
    --hostname "$hostname" \
    --platform "$DOCKER_PLATFORM" \
    --network "$NETWORK" \
    ubuntu:24.04 \
    sleep infinity >/dev/null
done

docker cp "$INSTALLER" "$CONTROL:/tmp/$INSTALLER_NAME"
docker cp "$AGENT_INSTALLER" "$CONTROL:/tmp/$AGENT_INSTALLER_NAME"
docker cp "$AGENT_INSTALLER" "$AGENT_NODE:/tmp/$AGENT_INSTALLER_NAME"

echo "[3/7] Installing all-in-one control plane and local agent ..."
docker exec "$CONTROL" bash -c '
set -euo pipefail
ARCHIVE="/tmp/$1"
EXTRACT="/tmp/inferbench-installer-extract"
mkdir -p "$EXTRACT"
tar -xzf "$ARCHIVE" -C "$EXTRACT"
cd "$EXTRACT"
bash deploy/install-inferbench.sh --kit-tar "$ARCHIVE" \
  --mode all \
  --service-manager process \
  --control-port 8800 \
  --agent-port 8810 \
  --advertise-host 127.0.0.1 \
  --host-ip 127.0.0.1 \
  --node-id control-node \
  --install-root /opt/inferbench \
  --env-dir /etc/inferbench
' bash "$INSTALLER_NAME"

docker exec "$CONTROL" sh -c 'set -a; . /etc/inferbench/control.env; set +a; inferbench doctor --strict' \
  | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["overall"] == "PASS", data'

OPPOSITE_ARCH="aarch64"
if [[ "$EXPECTED_ARCH" == "aarch64" ]]; then OPPOSITE_ARCH="x86_64"; fi
echo "[3/7] Verifying installer seeded complete $EXPECTED_ARCH + $OPPOSITE_ARCH agent packages ..."
docker exec "$CONTROL" sh -c '
set -eu
set -a
. /etc/inferbench/control.env
set +a
test -d "$INFERBENCH_AGENT_PACKAGES_DIR"
for archive in "$INFERBENCH_AGENT_PACKAGES_DIR"/*.tar.gz; do
  test -f "$archive"
  tar -tzf "$archive" >/dev/null
done
'
CONTAINER_PY="/opt/inferbench/current/runtime/bin/python3"

ib_http() {
  local method="$1" path="$2" body_file="${3:-}" raw_file="${4:-}" timeout="${5:-95}"
  docker exec -i "$CONTROL" "$CONTAINER_PY" - "$method" "$path" "$body_file" "$raw_file" "$timeout" <<'PY'
import pathlib, sys, urllib.request
method, path, body_file, raw_file, timeout = sys.argv[1:6]
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
headers = {"X-Cluster-Token": tok, "X-Actor": "human"}
data = None
if raw_file:
    p = pathlib.Path(raw_file)
    data = p.read_bytes()
    headers["Content-Type"] = "application/octet-stream"
    headers["X-Filename"] = p.name
elif body_file:
    data = pathlib.Path(body_file).read_bytes()
    headers["Content-Type"] = "application/json"
req = urllib.request.Request(f"http://127.0.0.1:8800{path}", data=data, headers=headers, method=method)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=float(timeout)) as resp:
    sys.stdout.write(resp.read().decode("utf-8"))
PY
}

for arch in "$EXPECTED_ARCH" "$OPPOSITE_ARCH"; do
  ib_http GET "/v1/nodes/agent-packages?arch=$arch" | python3 -c '
import json
import sys

arch = sys.argv[1]
data = json.load(sys.stdin)
packages = data["packages"]
assert packages, data
# --arch ranks matching packages first; it remains a discovery view over the
# complete seeded bank. The first result must therefore be this architecture.
assert packages[0]["arch"] == arch, packages
assert packages[0]["filename"].startswith((f"inferbench-installer-{arch}-", f"inferbench-agent-{arch}-")), packages
assert any(package["arch"] == arch for package in packages), packages
' "$arch"
done
docker exec "$CONTROL" sh -c '
set -eu
set -a
. /etc/inferbench/control.env
set +a
# PR90 intentionally stops copying installer archives into the package bank.
# The bank seeded by an all-in-one install holds both complete Agent packages.
test -n "$(find "$INFERBENCH_AGENT_PACKAGES_DIR" -maxdepth 1 -type f -name "inferbench-agent-$1-*.tar.gz" -print -quit)"
test -n "$(find "$INFERBENCH_AGENT_PACKAGES_DIR" -maxdepth 1 -type f -name "inferbench-agent-$2-*.tar.gz" -print -quit)"
test -z "$(find "$INFERBENCH_AGENT_PACKAGES_DIR" -maxdepth 1 -type f -name "inferbench-installer-*.tar.gz" -print -quit)"
' sh "$EXPECTED_ARCH" "$OPPOSITE_ARCH"

echo "[4/7] Preparing SSH node and uploading per-architecture packages ..."
docker exec "$CONTROL" sh -c \
  'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends openssh-client' >/dev/null &
pid_ssh_client=$!
docker exec "$SSH_NODE" sh -c \
  'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends openssh-server' >/dev/null &
pid_ssh_server=$!
wait "$pid_ssh_client"
wait "$pid_ssh_server"

umask 077
SSH_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
printf '%s\n' "$SSH_PASSWORD" > "$WORK_DIR/ssh-password"
printf 'root:%s\n' "$SSH_PASSWORD" | docker exec -i "$SSH_NODE" chpasswd
unset SSH_PASSWORD
docker exec "$SSH_NODE" sh -c \
  'mkdir -p /run/sshd && /usr/sbin/sshd -o PermitRootLogin=yes -o PasswordAuthentication=yes'
docker cp "$WORK_DIR/ssh-password" "$CONTROL:/tmp/inferbench-smoke-ssh.pw"
docker exec "$CONTROL" chmod 600 /tmp/inferbench-smoke-ssh.pw

UPLOADED_UNIFIED_PATH="$(
  ib_http POST "/v1/system/installer-packages/upload?filename=$INSTALLER_NAME" "" "/tmp/$INSTALLER_NAME" 120 | python3 -c '
import json
import sys

data = json.load(sys.stdin)
path = data.get("path", "")
assert data.get("filename") == sys.argv[1], data
assert data.get("arch") == sys.argv[2], data
assert isinstance(path, str) and path, data
print(path)
' "$INSTALLER_NAME" "$EXPECTED_ARCH"
)"
[[ -n "$UPLOADED_UNIFIED_PATH" ]] || die "installer-package upload returned empty path"

ib_http GET "/v1/system/installer-packages" | python3 -c '
import json
import sys

name, arch = sys.argv[1:3]
data = json.load(sys.stdin)
packages = {item["filename"]: item for item in data.get("packages", [])}
assert name in packages, packages
assert packages[name]["arch"] == arch, packages[name]
' "$INSTALLER_NAME" "$EXPECTED_ARCH"

ib_http POST "/v1/nodes/agent-packages/upload?filename=$AGENT_INSTALLER_NAME" "" "/tmp/$AGENT_INSTALLER_NAME" 120 >/dev/null
ib_http GET "/v1/nodes/agent-packages?arch=$EXPECTED_ARCH" | python3 -c '
import json
import sys

expected_arch, agent_name = sys.argv[1:]
data = json.load(sys.stdin)
packages = {item["filename"]: item for item in data["packages"]}
assert agent_name in packages, packages
assert packages[agent_name]["arch"] == expected_arch, packages[agent_name]
assert not any(name.startswith("inferbench-installer-") for name in packages), packages
' "$EXPECTED_ARCH" "$AGENT_INSTALLER_NAME"

SSH_NODE_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$SSH_NODE")"
AGENT_NODE_IP="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$AGENT_NODE")"
[[ -n "$SSH_NODE_IP" ]] || die "failed to resolve SSH node IP"
[[ -n "$AGENT_NODE_IP" ]] || die "failed to resolve agent node IP"

SSH_TEST_RAW="$(docker exec -i "$CONTROL" "$CONTAINER_PY" - "$SSH_NODE_IP" <<'PY'
import json, pathlib, sys, urllib.request
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
pw = pathlib.Path("/tmp/inferbench-smoke-ssh.pw").read_text().strip()
payload = json.dumps({"ssh_host": sys.argv[1], "ssh_user": "root", "ssh_password": pw}).encode("utf-8")
req = urllib.request.Request("http://127.0.0.1:8800/v1/nodes/ssh-test", data=payload, headers={"X-Cluster-Token": tok, "X-Actor": "human", "Content-Type": "application/json"}, method="POST")
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
    sys.stdout.write(resp.read().decode("utf-8"))
PY
)"
printf '%s' "$SSH_TEST_RAW" | python3 -c '
import json
import sys

expected_arch = sys.argv[1]
data = json.load(sys.stdin)
assert data["ok"] is True, data
assert data["uid"] == 0 and data["is_root"] is True, data
assert data["arch"] == expected_arch, data
' "$EXPECTED_ARCH"

echo "[5/7] Deploying unified installer via Control Plane SSH API ..."
DEPLOY_RAW="$(docker exec -i "$CONTROL" "$CONTAINER_PY" - "$SSH_NODE_IP" "$EXPECTED_ARCH" "$VENDOR" "$CONTROL" "$UPLOADED_UNIFIED_PATH" <<'PY'
import json, pathlib, sys, time, urllib.request
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
host_ip, arch, vendor, ctrl, pkg_path = sys.argv[1:6]
pw = pathlib.Path("/tmp/inferbench-smoke-ssh.pw").read_text().strip()
payload = json.dumps({"node_id": "node-ssh", "host_ip": host_ip, "ssh_host": host_ip, "ssh_user": "root", "arch": arch, "vendor": vendor, "control_url": f"http://{ctrl}:8800", "package_path": pkg_path, "ssh_password": pw}).encode("utf-8")
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
req = urllib.request.Request("http://127.0.0.1:8800/v1/nodes/deploy-agent", data=payload, headers={"X-Cluster-Token": tok, "X-Actor": "human", "Content-Type": "application/json"}, method="POST")
with opener.open(req, timeout=95) as resp:
    data = json.loads(resp.read().decode("utf-8"))
did = data.get("deploy_id", "")
deadline = time.monotonic() + 90.0
while str(data.get("status", "")).lower() == "running" and did and time.monotonic() < deadline:
    time.sleep(1.5)
    poll = urllib.request.Request(f"http://127.0.0.1:8800/v1/nodes/deploy-agent/{did}", headers={"X-Cluster-Token": tok})
    with opener.open(poll, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
sys.stdout.write(json.dumps(data))
PY
)"
printf '%s' "$DEPLOY_RAW" | python3 -c '
import json
import sys

data = json.load(sys.stdin)
assert data["status"] == "installed", data
assert data["installed"] is True, data
assert data["agent_verified"] is True, data
assert data["package_name"] == sys.argv[1], data
' "$INSTALLER_NAME"

echo "[6/7] Installing dedicated agent archive on a third node ..."
docker exec "$CONTROL" sh -c \
  'set -a; . /etc/inferbench/control.env; set +a; printf "%s\n" "$INFERBENCH_CLUSTER_TOKEN"' \
  | docker exec -i "$AGENT_NODE" sh -c 'umask 077; cat > /root/inferbench.token'

docker exec "$AGENT_NODE" bash -c '
set -euo pipefail
ARCHIVE="/tmp/$1"
EXTRACT="/tmp/inferbench-agent-extract"
mkdir -p "$EXTRACT"
tar -xzf "$ARCHIVE" -C "$EXTRACT"
cd "$EXTRACT"
bash deploy/bootstrap-agent.sh --kit-tar "$ARCHIVE" \
  --mode agent \
  --control-url "http://$2:8800" \
  --token-file /root/inferbench.token \
  --node-id node-agent \
  --host-ip "$3" \
  --vendor "$4" \
  --service-manager process \
  --install-root /opt/inferbench \
  --env-dir /etc/inferbench
' bash "$AGENT_INSTALLER_NAME" "$CONTROL" "$AGENT_NODE_IP" "$VENDOR"

for container in "$CONTROL" "$SSH_NODE" "$AGENT_NODE"; do
  if [[ "$container" == "$CONTROL" ]]; then
    service_env=/etc/inferbench/control.env
  else
    service_env=/etc/inferbench/agent.env
  fi
  docker exec "$container" sh -c \
    'set -a; . "$1"; set +a; inferbench doctor --strict' sh "$service_env" \
    | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["overall"] == "PASS", data'
  docker exec "$container" /opt/inferbench/bin/inferbench-service agent status >/dev/null
done

ib_http GET "/v1/health" \
  | python3 -c '
import json
import sys

data = json.load(sys.stdin)
assert data["status"] == "ok", data
assert data["node_count"] == 3, data
'

ib_http GET "/v1/nodes" \
  | python3 -c '
import json
import sys

expected_arch = sys.argv[1]
nodes = {node["node_id"]: node for node in json.load(sys.stdin)}
for node_id in ("control-node", "node-ssh", "node-agent"):
    assert node_id in nodes, (node_id, nodes)
    node = nodes[node_id]
    assert node["status"] == "online", node
    assert node["arch"] == expected_arch, node
' "$EXPECTED_ARCH"

echo "[7/7] Verifying in-place Control Plane platform upgrade closed loop ..."
UPGRADE_RAW="$(docker exec -i "$CONTROL" "$CONTAINER_PY" - "$INSTALLER_NAME" <<'PY'
import json, pathlib, sys, time, urllib.error, urllib.request
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
pkg = sys.argv[1]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
req = urllib.request.Request("http://127.0.0.1:8800/v1/system/platform-upgrade", data=json.dumps({"package_filename": pkg}).encode("utf-8"), headers={"X-Cluster-Token": tok, "X-Actor": "human", "Content-Type": "application/json"}, method="POST")
with opener.open(req, timeout=30) as resp:
    data = json.loads(resp.read().decode("utf-8"))
deadline = time.monotonic() + 120.0
while str(data.get("status", "")).lower() in {"pending", "running", "in_progress", "restarting", "queued", ""} and time.monotonic() < deadline:
    time.sleep(2.0)
    try:
        poll = urllib.request.Request("http://127.0.0.1:8800/v1/system/platform-upgrade/status", headers={"X-Cluster-Token": tok})
        with opener.open(poll, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, urllib.error.URLError):
        continue
sys.stdout.write(json.dumps(data))
PY
)"
printf '%s' "$UPGRADE_RAW" | python3 -c '
import json
import sys

data = json.load(sys.stdin)
assert data.get("status") == "succeeded", data
assert data.get("package_filename") == sys.argv[1], data
' "$INSTALLER_NAME"

docker exec "$CONTROL" sh -c 'set -a; . /etc/inferbench/control.env; set +a; inferbench doctor --strict' \
  | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["overall"] == "PASS", data'
docker exec "$CONTROL" /opt/inferbench/bin/inferbench-service control status >/dev/null
docker exec "$CONTROL" /opt/inferbench/bin/inferbench-service agent status >/dev/null

ib_http GET "/v1/nodes" \
  | python3 -c '
import json
import sys

expected_arch = sys.argv[1]
nodes = {node["node_id"]: node for node in json.load(sys.stdin)}
for node_id in ("control-node", "node-ssh", "node-agent"):
    assert node_id in nodes, (node_id, nodes)
    node = nodes[node_id]
    assert node["status"] == "online", node
    assert node["arch"] == expected_arch, node
print("Docker installer smoke passed: 3 nodes online, in-place platform upgrade succeeded, all doctor --strict checks PASS")
' "$EXPECTED_ARCH"
