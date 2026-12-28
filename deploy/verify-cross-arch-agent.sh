#!/usr/bin/env bash
set -euo pipefail

# Real mixed-architecture Control -> Agent delivery acceptance.
# Runs both directions through the installed Control API with no manual package
# upload and no access to the original release files after Control installation:
#   x86_64 Control  -> aarch64 Agent (QEMU linux/arm64)
#   aarch64 Control -> x86_64 Agent  (QEMU linux/arm64 Control)
# The script never mocks remote execution: Docker containers execute the actual
# installer/agent binaries and doctor checks on the target architecture.

X86_INSTALLER=""
AARCH64_INSTALLER=""
DIRECTION="all"
OUTPUT_JSON=""

usage() {
  cat <<'EOF'
Usage: deploy/verify-cross-arch-agent.sh [--x86-installer PATH] [--aarch64-installer PATH] [--direction all|x86-to-arm64|arm64-to-x86] [--output-json PATH]

Requires Docker able to execute linux/amd64 and linux/arm64 containers. On an
x86_64 or arm64 CI host, the official docker/setup-qemu-action provides binfmt
emulation for the opposite architecture.
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --x86-installer) X86_INSTALLER="${2:-}"; shift 2 ;;
    --aarch64-installer) AARCH64_INSTALLER="${2:-}"; shift 2 ;;
    --direction) DIRECTION="${2:-}"; shift 2 ;;
    --output-json) OUTPUT_JSON="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument: $1" ;;
  esac
done

case "$DIRECTION" in
  all|x86-to-arm64|arm64-to-x86) ;;
  *) die "--direction must be one of all, x86-to-arm64, arm64-to-x86 (got: $DIRECTION)" ;;
esac

if [[ "$DIRECTION" == "all" || "$DIRECTION" == "x86-to-arm64" ]]; then
  [[ -n "$X86_INSTALLER" && -f "$X86_INSTALLER" ]] || die "--x86-installer must point to the canonical x86_64 installer tar.gz"
  [[ "$(basename "$X86_INSTALLER")" == inferbench-installer-x86_64-*.tar.gz ]] || die "unexpected x86_64 installer filename"
  X86_INSTALLER="$(cd "$(dirname "$X86_INSTALLER")" && pwd)/$(basename "$X86_INSTALLER")"
fi
if [[ "$DIRECTION" == "all" || "$DIRECTION" == "arm64-to-x86" ]]; then
  [[ -n "$AARCH64_INSTALLER" && -f "$AARCH64_INSTALLER" ]] || die "--aarch64-installer must point to the canonical aarch64 installer tar.gz"
  [[ "$(basename "$AARCH64_INSTALLER")" == inferbench-installer-aarch64-*.tar.gz ]] || die "unexpected aarch64 installer filename"
  AARCH64_INSTALLER="$(cd "$(dirname "$AARCH64_INSTALLER")" && pwd)/$(basename "$AARCH64_INSTALLER")"
fi
command -v docker >/dev/null 2>&1 || die "docker CLI is required"
command -v python3 >/dev/null 2>&1 || die "python3 is required for JSON assertions"
command -v sha256sum >/dev/null 2>&1 || die "sha256sum is required"
docker info >/dev/null 2>&1 || die "Docker daemon is not reachable"

# Fail explicitly if either container architecture is unavailable; never turn
# this gate into a same-architecture or mocked pass.
X86_PREFLIGHT="$(docker run --rm --platform linux/amd64 ubuntu:24.04 uname -m 2>/dev/null || true)"
[[ "$X86_PREFLIGHT" == "x86_64" ]] || die "linux/amd64 execution is unavailable for this gate"
ARM_PREFLIGHT="$(docker run --rm --platform linux/arm64 ubuntu:24.04 uname -m 2>/dev/null || true)"
[[ "$ARM_PREFLIGHT" == "aarch64" ]] || die "linux/arm64 execution is unavailable; register qemu-aarch64 binfmt before running this gate"

SUFFIX="${GITHUB_RUN_ID:-local}-$$"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/inferbench-cross-arch.XXXXXX")"
chmod 700 "$WORK_DIR"
declare -a CONTAINERS=()
declare -a NETWORKS=()

cleanup() {
  local rc=$?
  local container network
  for container in "${CONTAINERS[@]}"; do docker rm -f "$container" >/dev/null 2>&1 || true; done
  for network in "${NETWORKS[@]}"; do docker network rm "$network" >/dev/null 2>&1 || true; done
  rm -rf -- "$WORK_DIR" 2>/dev/null || true
  exit "$rc"
}
trap cleanup EXIT

assert_platform() {
  local platform="$1" expected="$2"
  if [[ "$platform" == "linux/amd64" && "$expected" != "x86_64" ]]; then die "platform mismatch"; fi
  if [[ "$platform" == "linux/arm64" && "$expected" != "aarch64" ]]; then die "platform mismatch"; fi
}

run_direction() {
  local control_arch="$1" target_arch="$2" installer="$3" target_vendor="$4"
  local control_platform="linux/amd64" target_platform="linux/arm64"
  if [[ "$control_arch" == "aarch64" ]]; then control_platform="linux/arm64"; fi
  if [[ "$target_arch" == "x86_64" ]]; then target_platform="linux/amd64"; fi
  assert_platform "$control_platform" "$control_arch"
  assert_platform "$target_platform" "$target_arch"

  local installer_name="$(basename "$installer")"
  local network="ib-cross-${SUFFIX}-${control_arch}"
  local control="ib-cross-${SUFFIX}-${control_arch}-control"
  local target="ib-cross-${SUFFIX}-${control_arch}-target"
  docker network create "$network" >/dev/null
  NETWORKS+=("$network")
  for spec in "$control:control-node:$control_platform" "$target:target-node:$target_platform"; do
    local container hostname platform rest
    container="${spec%%:*}"
    rest="${spec#*:}"
    hostname="${rest%%:*}"
    platform="${rest##*:}"
    docker run -d --name "$container" --hostname "$hostname" --platform "$platform" \
      --network "$network" ubuntu:24.04 sleep infinity >/dev/null
    CONTAINERS+=("$container")
  done

  echo "[cross-arch] direction ${control_arch} Control -> ${target_arch} Agent (platforms ${control_platform} -> ${target_platform})"
  docker cp "$installer" "$control:/tmp/$installer_name"
  docker exec "$control" bash -c '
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
' bash "$installer_name"

  docker exec "$control" sh -c 'set -a; . /etc/inferbench/control.env; set +a; inferbench doctor --strict' \
    | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["overall"] == "PASS", data'

  # Assert the canonical installer seeded both complete packages with NO upload.
  docker exec "$control" sh -c '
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
local container_py="/opt/inferbench/current/runtime/bin/python3"

ib_http_get() {
  local container="$1" path="$2"
  docker exec -i "$container" "$container_py" - "$path" <<'PY'
import pathlib, sys, urllib.request
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
req = urllib.request.Request(f"http://127.0.0.1:8800{sys.argv[1]}", headers={"X-Cluster-Token": tok})
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
    sys.stdout.write(resp.read().decode("utf-8"))
PY
}

  local arch
  for arch in "$control_arch" "$target_arch"; do
    ib_http_get "$control" "/v1/nodes/agent-packages?arch=$arch" | python3 -c '
import json
import sys

arch = sys.argv[1]
data = json.load(sys.stdin)
packages = data["packages"]
assert packages, data
# --arch is a ranking hint, not an exclusive filter: matching complete
# seeded packages must come first while the other architecture stays listed.
assert packages[0]["arch"] == arch, packages
assert any(package["arch"] == arch and package["filename"].startswith(f"inferbench-agent-{arch}-") for package in packages), packages
assert not any(str(package.get("filename", "")).startswith("inferbench-installer-") for package in packages), packages
' "$arch"
  done

  # Prove deployment uses the seeded state, not the downloaded release archives.
  docker exec "$control" sh -c '
set -eu
set -a
. /etc/inferbench/control.env
set +a
test -n "$(find "$INFERBENCH_AGENT_PACKAGES_DIR" -maxdepth 1 -type f -name "inferbench-agent-$1-*.tar.gz" -print -quit)"
test -n "$(find "$INFERBENCH_AGENT_PACKAGES_DIR" -maxdepth 1 -type f -name "inferbench-agent-$2-*.tar.gz" -print -quit)"
test -z "$(find "$INFERBENCH_AGENT_PACKAGES_DIR" -maxdepth 1 -type f -name "inferbench-installer-*.tar.gz" -print -quit)"
rm -f "/tmp/$3"
rm -rf /tmp/inferbench-installer-extract
' sh "$control_arch" "$target_arch" "$installer_name"

  echo "[cross-arch] preparing target SSH and automatic seeded package selection ..."
  docker exec "$control" sh -c \
    'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends openssh-client' >/dev/null &
  local pid_ssh_client=$!
  docker exec "$target" sh -c \
    'apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends openssh-server' >/dev/null &
  local pid_ssh_server=$!
  wait "$pid_ssh_client"
  wait "$pid_ssh_server"
  local ssh_password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  printf '%s\n' "$ssh_password" > "$WORK_DIR/ssh-password"
  chmod 600 "$WORK_DIR/ssh-password"
  unset ssh_password
  printf 'root:%s\n' "$(cat "$WORK_DIR/ssh-password")" | docker exec -i "$target" chpasswd
  docker exec "$target" sh -c \
    'mkdir -p /run/sshd && /usr/sbin/sshd -o PermitRootLogin=yes -o PasswordAuthentication=yes'
  docker cp "$WORK_DIR/ssh-password" "$control:/tmp/inferbench-cross-ssh.pw"
  docker exec "$control" chmod 600 /tmp/inferbench-cross-ssh.pw

  local target_ip="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$target")"
  [[ -n "$target_ip" ]] || die "failed to resolve target container IP"

  local deploy_json="$(docker exec -i "$control" "$container_py" - "$target_ip" "$target_arch" "$target_vendor" "$control" <<'PY'
import json, pathlib, sys, urllib.request
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
host_ip, arch, vendor, ctrl = sys.argv[1:5]
pw = pathlib.Path("/tmp/inferbench-cross-ssh.pw").read_text().strip()
payload = json.dumps({
    "node_id": "node-cross",
    "host_ip": host_ip,
    "ssh_host": host_ip,
    "ssh_user": "root",
    "arch": arch,
    "vendor": vendor,
    "control_url": f"http://{ctrl}:8800",
    "ssh_password": pw,
}).encode("utf-8")
req = urllib.request.Request(
    "http://127.0.0.1:8800/v1/nodes/deploy-agent",
    data=payload,
    headers={"X-Cluster-Token": tok, "X-Actor": "human", "Content-Type": "application/json"},
    method="POST",
)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=95) as resp:
    sys.stdout.write(resp.read().decode("utf-8"))
PY
)"
  local deploy_id deploy_status poll_attempt
  deploy_id="$(printf '%s' "$deploy_json" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("deploy_id", ""))')"
  deploy_status="$(printf '%s' "$deploy_json" | python3 -c 'import json, sys; print(str(json.load(sys.stdin).get("status", "")).lower())')"
  # QEMU-emulated cross-arch installs can legitimately take 2-4 minutes.
  # Poll GET /v1/nodes/deploy-agent/{id} until terminal status (up to +240s).
  poll_attempt=0
  while [[ "$deploy_status" == "running" && -n "$deploy_id" && "$poll_attempt" -lt 120 ]]; do
    sleep 2
    poll_attempt=$((poll_attempt + 1))
    deploy_json="$(docker exec -i "$control" "$container_py" - "$deploy_id" <<'PY'
import pathlib, sys, urllib.request
env = dict(line.split("=", 1) for line in pathlib.Path("/etc/inferbench/control.env").read_text().splitlines() if "=" in line and not line.strip().startswith("#"))
tok = env.get("INFERBENCH_CLUSTER_TOKEN", "").strip().strip('"').strip("'")
req = urllib.request.Request(
    f"http://127.0.0.1:8800/v1/nodes/deploy-agent/{sys.argv[1]}",
    headers={"X-Cluster-Token": tok},
)
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=30) as resp:
    sys.stdout.write(resp.read().decode("utf-8"))
PY
)"
    deploy_status="$(printf '%s' "$deploy_json" | python3 -c 'import json, sys; print(str(json.load(sys.stdin).get("status", "")).lower())')"
  done
  printf '%s' "$deploy_json" | python3 -c '
import json
import sys

target_arch = sys.argv[1]
data = json.load(sys.stdin)
assert data["status"] == "installed", data
assert data["installed"] is True, data
assert data["agent_verified"] is True, data
assert data["package_name"].startswith(f"inferbench-agent-{target_arch}-"), data
print("seeded package selected:", data["package_name"])
' "$target_arch"

  docker exec "$target" sh -c 'set -a; . /etc/inferbench/agent.env; set +a; inferbench doctor --strict' \
    | python3 -c 'import json, sys; data = json.load(sys.stdin); assert data["overall"] == "PASS", data'
  ib_http_get "$control" "/v1/nodes" | python3 -c '
import json
import sys

control_arch, target_arch = sys.argv[1:]
nodes = {node["node_id"]: node for node in json.load(sys.stdin)}
for node_id, arch in (("control-node", control_arch), ("node-cross", target_arch)):
    assert node_id in nodes, (node_id, nodes)
    node = nodes[node_id]
    assert node["status"] == "online", node
    assert node["arch"] == arch, node
print(f"both nodes online: {control_arch} control -> {target_arch} agent")
' "$control_arch" "$target_arch"
  rm -f "$WORK_DIR/ssh-password"
}

declare -a COMPLETED_DIRECTIONS=()
if [[ "$DIRECTION" == "all" || "$DIRECTION" == "x86-to-arm64" ]]; then
  run_direction "x86_64" "aarch64" "$X86_INSTALLER" "ascend"
  COMPLETED_DIRECTIONS+=('{"control_arch": "x86_64", "agent_arch": "aarch64", "seeded": true, "deployed": true, "online": true, "doctor": "PASS"}')
fi
if [[ "$DIRECTION" == "all" || "$DIRECTION" == "arm64-to-x86" ]]; then
  run_direction "aarch64" "x86_64" "$AARCH64_INSTALLER" "hygon"
  COMPLETED_DIRECTIONS+=('{"control_arch": "aarch64", "agent_arch": "x86_64", "seeded": true, "deployed": true, "online": true, "doctor": "PASS"}')
fi

if [[ -n "$OUTPUT_JSON" ]]; then
  mkdir -p "$(dirname "$OUTPUT_JSON")"
  DIRECTIONS_JSON="$(IFS=,; printf '%s' "${COMPLETED_DIRECTIONS[*]}")"
  cat > "$OUTPUT_JSON" <<EOF
{
  "schema": "inferbench.cross_arch_agent_delivery.v1",
  "overall": "PASS",
  "direction": "${DIRECTION}",
  "directions": [
    ${DIRECTIONS_JSON}
  ]
}
EOF
  echo "[cross-arch] wrote evidence to $OUTPUT_JSON"
fi
echo "[cross-arch] PASS: mixed-architecture delivery (${DIRECTION})"
