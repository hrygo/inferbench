---
name: inferbench-onboarding
description: First-time user onboarding for InferBench: configure `~/.config/inferbench/client.env` (`0600`), verify identity and connectivity, and download Agent Skills.
---

# InferBench Onboarding

Use this skill when a new operator or agent joins an existing InferBench Control Plane with a personal token.

## Auth & Transport

- Personal token env: `INFERBENCH_TOKEN`
- Header: `X-Cluster-Token: ${INFERBENCH_TOKEN}` (or `Authorization: Bearer ${INFERBENCH_TOKEN}`)
- Discovery: `GET /v1/agent/manifest` and `GET /v1/agent/bundle`

## Quick Setup Flow

1. Configure your personal client environment (`0600`):
   ```bash
   inferbench setup --control-url http://<host>:8800 --token-file <TOKEN_FILE>
   ```
   Or pass `--token-stdin` so the token never appears in shell history or process argv.
2. Verify identity and connectivity:
   - `inferbench doctor --strict`
   - `inferbench api me` (`GET /v1/me`)
   - `inferbench api nodes` (`GET /v1/nodes`)
3. Download Agent Skills (optional for remote agents):
   - `GET /v1/agent/bundle`

See [references/onboarding-guide.md](references/onboarding-guide.md) for environment lookup order and troubleshooting.
