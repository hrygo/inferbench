# Security Policy

## Supported versions

Security fixes target the latest `main` branch. Older commits and ad-hoc branches are not maintained.

## Reporting a vulnerability

**Do not open a public issue, discussion, commit, or log that contains a vulnerability, credential, or production data.**

Please use the repository Security Advisories private reporting flow (Security → Report a vulnerability). If that is unavailable, contact the repository owner privately through their GitHub profile. Include:

- affected version or commit;
- reproduction steps and impact;
- minimal evidence with all secrets, hostnames, and IP addresses removed;
- a suggested mitigation if you have one.

We will acknowledge the report, confirm scope, coordinate a fix and verification, and recommend credential rotation when needed.

## Security boundaries in InferBench

- **Credentials stay local.** Real hosts, IP addresses, accounts, passwords, and tokens belong only in process environment variables or an untracked local env file. `.env` and `.env.*` are git-ignored; `.env.example` contains placeholders only.
- **No raw prompt/response bodies in request traces.** `FORBIDDEN_TRACE_BODY_KEYS` is enforced by the domain policy.
- **Exports are redacted by default.** The exporter scans for common secret patterns (API keys, HF tokens, Bearer tokens, cluster tokens, passwords, DSNs) and refuses when unreduced secrets are found unless `auto_redact` is enabled.
- **Protected HTTP routes** require `X-Cluster-Token` or `Authorization: Bearer` (constant-time comparison over UTF-8 bytes). `/v1/health` is public; `/v1/events` accepts only a short-lived ticket from `POST /v1/events/ticket`, never a long-lived token in the URL. Fleet operations, topology refresh/ingest and sampler start/stop require the admin token; confirming or aborting an experiment requires its owner or an admin.
- **Confirmation gate.** `confirm` requires `If-Match` (`resource_version`) and `Idempotency-Key`; it is never triggered implicitly by planning, and execution takes exclusive leases on every planned target node.
- **No generic shell.** The Node Agent exposes allowlisted routes only and runs load generators inside leased, killable process groups.
- **TLS is deployment-owned.** Run the control plane and node agent on a trusted network or behind a TLS reverse proxy when traffic crosses untrusted networks.

## Scope

Reports about the InferBench code in this repository are in scope. Reviewing your deployment configuration, cloud network, TLS terminator, model weights, and third-party benchmark engines is outside this project.
