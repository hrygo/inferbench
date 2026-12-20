# Changelog

## 0.1.0 — 2026-12-21

Initial standalone public release.

- Control Plane (HTTP + SSE + static Web UI) and Node Agent with node registry, heartbeats, protocol negotiation, and exclusive leases.
- Two load modes (`remote`, `local_agent`) and four engines (`httpx`, `evalscope`, `sglang_bench`, `vllm_bench`).
- 17 built-in profiles, 13 atomic experiments, 5 scenario recipes, 5 `init-spec` presets.
- Fail-closed safety gates, a six-gate S1 A/B comparator, the 5-dimensional intel scorer, and the TP4 triage engine.
- `handback_v2` scoped exports with manifest checksums and secret scanning; offline analysis and `tuning-run-ingest/v1` contract export.
- Offline kit builder for `x86_64` and `aarch64`, systemd installers with health-check rollback, and a local Kubernetes simulation.
- 5 Agent Skills (operator, fleet, loadgen, analysis, qa).
