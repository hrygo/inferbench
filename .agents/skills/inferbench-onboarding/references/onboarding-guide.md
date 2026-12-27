# Remote API Onboarding & Troubleshooting

## Recommended Persistence (Zero CLI)

Store your personal Control Plane URL and token in a `0600` file so you do not paste secrets into repeated commands:

```bash
mkdir -p ~/.config/inferbench
cat > ~/.config/inferbench/client.env <<'EOF'
INFERBENCH_CONTROL_URL=http://<control-plane-host>:8800
INFERBENCH_TOKEN=<YOUR_PERSONAL_TOKEN>
EOF
chmod 600 ~/.config/inferbench/client.env
```

Before running an agent session, load it with:

```bash
set -a; source ~/.config/inferbench/client.env; set +a
```

## Common Issues

- **`401 Unauthorized` on `/v1/me`**: Verify `INFERBENCH_TOKEN` has no trailing whitespace and has not been rotated or disabled by an administrator.
- **Connection refused on `127.0.0.1:8800`**: The Control Plane runs on a separate host from your workstation. Replace `127.0.0.1` with the LAN/intranet address of the Control Plane (administrators can set `INFERBENCH_ADVERTISED_CONTROL_URL` so the Web UI generates the reachable URL automatically).
- **`403 Forbidden` on confirm/abort**: Regular users can confirm or abort only experiments they created; contact an administrator for node management or other users' runs.

## Scenario-Driven CLI Discovery & Download Guidance

`inferbench-agent-skills-<version>.zip` is pure text and intentionally **contains no wheels or binaries**. For all Control Plane API actions, keep using Remote HTTP API (`curl` + local `tool_contract.json`). Trigger CLI discovery **only** when the user hits a local-only scenario:

### 1. Read-Only Environment Probe

```bash
command -v inferbench || { test -x ./bin/inferbench && echo ./bin/inferbench; } || echo "NO_CLI"
uname -s -m
python3 -c 'import sys; print(sys.version)' 2>/dev/null || echo "NO_PYTHON3"
python3 -c 'import pydantic, jinja2; print("ANALYSIS_DEPS_OK")' 2>/dev/null || echo "NO_ANALYSIS_DEPS"
```

### 2. Exact Download & Install Matrix

Download source priority: **existing local copy / intranet mirror or admin distribution → GitHub Release** (always verify `SHA256SUMS` before installing):

| Scenario | Detected Platform / Env | Recommended Artifact | Minimal Install & Verify |
|---|---|---|---|
| Control Plane only (default) | Any OS, any shell | None needed | Stay on HTTP API + `tool_contract.json` |
| Offline `handback_v2` analysis (`analyze` / `warehouse` / `publication` / `evidence`) | `Darwin arm64` (Apple Silicon) | `inferbench-analysis-macos-arm64-<ver>-<date>.tar.gz` | Extract and run `./bin/inferbench --version` (bundled Python 3.14 + `pydantic`/`jinja2`, no system Python needed) |
| Offline `handback_v2` analysis | Linux / other with `Python >= 3.12` | `inferbench-<ver>-py3-none-any.whl` (+ `pydantic`, `jinja2` wheels if air-gapped) | `python3 -m pip install "./inferbench-<ver>-py3-none-any.whl[analysis]"` then `inferbench --version` |
| Offline `handback_v2` analysis | Linux without `Python >= 3.12` | `inferbench-agent-<arch>-<ver>-<date>.tar.gz` | Extract and run bundled launcher (includes runtime + analysis deps) |
| Host ops (`doctor --strict`, `inferbench-service`) / Server or node deploy | Linux `x86_64` / `aarch64` | `inferbench-installer-<arch>-<ver>-<date>.tar.gz` or `inferbench-agent-<arch>-<ver>-<date>.tar.gz` | Follow `$inferbench-init` / `$inferbench-fleet` |
| User explicitly requests optional `inferbench api` CLI | Any OS | None | Removed in clean HTTP-first architecture — use Remote HTTP API + `tool_contract.json` |

### 3. Unified HTTP Call Hygiene (Default Path)

```bash
curl -fsS --max-time 95 \
  -H "X-Cluster-Token: $INFERBENCH_TOKEN" \
  -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  --data-binary @payload.json \
  "$INFERBENCH_CONTROL_URL/v1/<path>"
```

- Always pass large JSON via `--data-binary @file` to avoid shell quoting bugs.
- For mutating confirmations/rollouts, include `If-Match` and `Idempotency-Key` from `tool_contract.json`.
- For bounded polling (`wait`), keep `--max-time 95` and `max_wait=90`.

## Optional: Local CLI Env Lookup Order (If `inferbench` CLI Is Installed)

1. `INFERBENCH_ENV_FILE` (explicit override)
2. `~/.config/inferbench/client.env` (`0600`, personal URL + `INFERBENCH_TOKEN`)
3. `/etc/inferbench/dsh-client.env` (`0644`, shared token-free defaults)
