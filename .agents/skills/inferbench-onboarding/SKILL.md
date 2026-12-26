---
name: inferbench-onboarding
description: First-time user onboarding for InferBench via pure Remote API + offline Agent Skills zip (zero local CLI required), including root AGENTS.md placement and identity verification.
---

# InferBench Onboarding

Use this skill when a new operator or local AI agent joins an existing InferBench Control Plane using the offline Skills bundle (`inferbench-agent-skills.zip`) and personal access token distributed by the administrator.

## Auth & Transport (Pure Remote API — Zero Local CLI)

- Control Plane URL env: `INFERBENCH_CONTROL_URL` (use the LAN/reachable URL, not `127.0.0.1` when running on a separate user workstation)
- Personal token env: `INFERBENCH_TOKEN`
- Auth header: `X-Cluster-Token: ${INFERBENCH_TOKEN}` (or `Authorization: Bearer ${INFERBENCH_TOKEN}`)
- Discovery endpoints: `GET /v1/agent/manifest`, `GET /v1/agent/agents-md` and `GET /v1/agent/bundle`

## Quick Setup Flow

1. Unpack the `inferbench-agent-skills.zip` sent by the administrator in your working directory, and place `AGENTS.md` at the working directory root (`./AGENTS.md`):
   ```bash
   mkdir -p .agents/skills \
     && unzip -qo inferbench-agent-skills.zip -d .agents/skills \
     && mv -f .agents/skills/AGENTS.md ./AGENTS.md
   ```
2. Export the reachable Control Plane URL and your personal access token (replace `<YOUR_PERSONAL_TOKEN>`):
   ```bash
   export INFERBENCH_CONTROL_URL='http://<control-plane-host>:8800'
   export INFERBENCH_TOKEN='<YOUR_PERSONAL_TOKEN>'
   ```
   Optionally persist these two lines in `~/.config/inferbench/client.env` (`chmod 600`) so future shells can source it.
3. Verify connectivity and identity via pure Remote API:
   ```bash
   curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/me"
   curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
   ```
   Once `GET /v1/me` returns your username and `role` (`user` or `admin`), your local AI agent can use the installed skills directly against the Remote API without installing any local `inferbench` CLI:
   - **`role == "user"` (`is_admin == false`)**: Proceed directly to `$inferbench-operator` (single runs), `$inferbench-study` (multi-arm A/B/N studies), `$inferbench-observability` / `$inferbench-topology` (read-only checks, filtered fleet export, unified smart import via `/v1/offline/import`, and isolated offline mirror analysis/diff), or `$inferbench-analysis` (offline `handback_v2` analysis).
   - **`role == "admin"` (`is_admin == true`)**: If `GET /v1/nodes` shows no remote compute nodes yet, proceed to `$inferbench-fleet` for guided zero-friction node onboarding; use `$inferbench-admin` to issue personal tokens and `$inferbench-init` for Control Plane upgrades.

See [references/onboarding-guide.md](references/onboarding-guide.md) for environment persistence, loopback-address checks, and troubleshooting.
