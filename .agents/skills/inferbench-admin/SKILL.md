---
name: inferbench-admin
description: Manage InferBench Control Plane users, roles, personal tokens, rotation, disabling/enabling, and deletion via HTTP API.
---

# InferBench Admin

Use this skill when acting as a cluster **admin** to manage user accounts, issue or rotate personal tokens, disable or re-enable compromised accounts, or audit active access.

## Auth & Transport

Always authenticate over HTTP with your personal admin token (`INFERBENCH_TOKEN`) or the bootstrap cluster token (`INFERBENCH_CLUSTER_TOKEN`):

- Header: `X-Cluster-Token: ${INFERBENCH_TOKEN}` (or `Authorization: Bearer ${INFERBENCH_TOKEN}`)
- Discovery: `GET /v1/agent/manifest`, `GET /v1/agent/agents-md` and `GET /v1/agent/tool-contract`
- Identity check: `GET /v1/me`

## Core HTTP Endpoints

- List users: `GET /v1/users`
- Create user: `POST /v1/users` (body: `{"name":"<name>","note":"<note>","delivery":"inline|file"}`)
- Rotate token: `POST /v1/users/{user_id}/rotate-token`
- Disable user: `POST /v1/users/{user_id}/disable`
- Enable user: `POST /v1/users/{user_id}/enable`
- Delete user: `DELETE /v1/users/{user_id}`

## Handoff Loop (Delivering Access to Non-Admin Users)

After creating a user or rotating a token, complete the onboarding handoff by giving the recipient:

1. The reachable Control Plane URL (`INFERBENCH_CONTROL_URL`, not `127.0.0.1`).
2. Their personal token (`INFERBENCH_TOKEN`, shown once on creation/rotation).
3. The offline Skills bundle (`inferbench-agent-skills.zip` downloaded from `GET /v1/agent/bundle` or the Web UI) with instructions to follow `$inferbench-onboarding` for zero-CLI setup and `GET /v1/me` verification.

## Guardrails

- Tokens are displayed once on creation or rotation and stored as `sha256:` hashes in `users.json` (`0600 root:root`).
- Self-disable/self-delete and removing or disabling the last active admin are rejected with `409`.
- See [references/user-management.md](references/user-management.md) for hot-reload and legacy migration details.
