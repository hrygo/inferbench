# Changelog

## Unreleased

- Review follow-up for load generation: compute parity top-5 KL on the shared token union with a relative missing-token floor, publish overlap/coverage/step-gap diagnostics, and return `None` when no comparable request pair exists instead of fabricated zero drift.
- SLO knee search now distinguishes `bracketed`, `lower_bound_failed`, `upper_bound_saturated`, and `budget_exhausted`, reserves `converged=true` for a tolerance-sized bracket, aggregates returned stats across all probe traces, and takes the goodput summary from the same best passing step.
- Engine capability resolution is the single enforcement point for explicit standalone-engine prerequisites and fixed-engine atoms: `env_probe_and_liveness` accepts only `auto`/`httpx`, rejecting explicit external engines globally and through per-atom overrides.
- Atom metadata derives eval-archive profiles from declarations, removes the unregistered `intel` response validator, and tests lock the exact five preset stage shapes (including the intentional `tp_quality_probe` → `tool_call_gate` shape), validator/insight registries, and primary-profile consistency; docs and the loadgen Skill describe the corrected semantics.

## 1.4.1 — 2026-12-23

- Release publishing fix: download release artifacts as raw ZIPs and extract them with Python's `zipfile` instead of unzip-stream, whose false data-descriptor match could drop large stored installer archives before publication verification.

## 1.4.0 — 2026-12-23

- MECE release artifacts: publish exactly two unified installers, two full standalone Linux agents, the macOS ARM64 analysis bundle, wheel, sdist and `SHA256SUMS`; each installer embeds the opposite-architecture complete Agent archive byte-for-byte with an embedded manifest and checksums.
- Full-platform Control seeding: every canonical installer validates its embedded agent bank and automatically seeds x86_64 and aarch64 complete Agents, so heterogeneous nodes deploy without manual upload; legacy `.run` and role/offline-kit profiles remain local-development only.
- Packaging and verification: adopt shared payload pruning and explicit `agent`/`installer` profiles, add archive integrity/SHA-256 validators plus native x86_64/ARM64 Docker and mixed-architecture delivery gates, and synchronize release notes, deployment docs and all Agent Skills with the eight-asset contract.
- Operator experience: add Web UI login/topology polish and publish the DeepSeek-V4-Flash router/Kubernetes validation plan; keep current release/version documentation aligned with the new artifact contract.

## 1.3.0 — 2026-12-23

- Topology-aware atomic routing: add routing policy, classification and metrics models, server-routing metadata with SQLite migration 005, routing-aware discovery and planning, engine capability checks, a shared DP-rank/session/shard executor, a rediscovery API/CLI, and routing summaries with skew warnings in analysis reports.
- Inference service and topology hardening: stitch service endpoint and host-port mappings into topology graphs, make device-scoped lease conflict checks exact, persist service update validation and topology fingerprints, reserve all multi-node plan targets, and support restore/refresh for discovered services.
- Onboarding, Web UI and Skills: switch user and admin onboarding to pure remote-API with offline Skills distribution, make experiment controls owner-aware, and polish the sidebar/topbar, icons, anti-flash boot restore, run-drawer metrics and collector alerts.
- Distribution and installer hardening: emit self-describing per-role `.tar.gz` archives alongside unified offline kits, enforce control-plane completeness in CI and release, ship `web_ui` SVG assets in package data, append personal admin tokens on upgrade, add `/v1/agent/agents-md` discovery and safe `setup` bundle sync, and harden SSH temporary-token filenames.
- Documentation: publish the v2.0 DeepSeek-V4-Flash two-track A/B plan with TP-only and DP4+EP4 runbooks and SGLang prefix-match / sgl-router affinity specs.

## 1.2.0 — 2026-12-23

- Multi-vendor telemetry and topology: add full Hygon, Ascend 910B3 and NVIDIA GPU telemetry, health and topology collection; harden NUMA, PID, port and Prometheus parsing; add logical InferenceService models, REST API and a Services Web UI, with multi-node atomic leases and device-scoped isolation.
- Installation, onboarding and RBAC: close the end-to-end install, upgrade, user lifecycle and Skills journeys; add persistent personal admin tokens, `inferbench setup`, user management CLI/Web UI, top-level `AGENTS.md`, and ship all 10 Agent Skills (51 tools) in every offline kit.
- Evidence and load generation: add per-request external-engine evidence lineage with explicit aggregate downgrades, resumable soak acceptance and resource audits, vLLM native-addon preflight, and an httpx2 client throughput ceiling and worker-process scaling benchmark.
- Installer and release hardening: report installer progress throughout offline installs, seed both-architecture agent packages from a unified `.run`, avoid admin-token prompts without a controlling terminal, authenticate bootstrap agent health probes, and align release verification with the expanded distribution set.

## 1.1.0 — 2026-12-22

- Release and CI hardening: split Python builds from isolated-extra tests, pin all Actions by commit SHA, apply least-privilege workflow permissions and reproducible build timestamps, add native ARM64 offline-kit E2E gates, and generate per-asset platform/purpose release notes from the actual published files.
- HTTP and offline packaging: migrate control, agent, and dev extras to `httpx2` while preserving the public `httpx` engine ID; add a pinned-version air-gapped ARM64 acceptance harness covering success, faults, timeout, cancellation, and zero-orphan cleanup.
- Multi-user control plane and benchmark coverage: add per-user tokens, shared experiment planning, owner-aware exclusive leases and lock-safe agent calls; expand the built-in intelligence suite to 500 cases while tightening atomic experiment profiles, warmups, structured-output gates, and the 19×4 engine semantic capability matrix with generic-verdict guards.
- Load generation fidelity and routing: prefer server SSE usage over chunk counts, fall back when `stream_options.include_usage` is rejected, separate reasoning content from scored output, and add gateway-aware automatic DP-rank routing with deterministic fallback and `ignore_eos` passthrough.
- Web UI, Skills, and documentation: compact node cards and telemetry, refine the observability drawer, eliminate card-switch jitter with diff-based rendering, close the all-environment Agent Skills installation loop, decouple remote agents from a local CLI, and streamline README/deployment guidance including the PR-merge cleanup rule.

## 1.0.1 — 2026-12-22

- Release distributions: add a `release.published` GitHub Actions workflow that validates the release tag against `inferbench.__version__`, builds the sdist/wheel, both self-contained offline kits with their `.run` installers, and the macOS ARM64 analysis bundle, attaches checksums and provenance attestations from a least-privilege publish job, and never overwrites existing release assets.
- macOS ARM64 offline-analysis bundle: add `inferbench build-analysis-bundle` and `MacOSAnalysisBundleBuilder`, producing a self-contained `inferbench-analysis-macos-arm64-<date>.tar.gz` with a pinned macOS ARM64 Python 3.14 runtime, analysis dependencies, a relocatable `bin/inferbench` launcher, `deploy/k8s/` simulation assets and the `inferbench-analysis` / `inferbench-qa` skills. macOS remains an offline-analysis and local K8s simulation host only — no native macOS control plane, launchd/systemd units, or `.run` installer.
- Web UI polish: move the control-plane version badge from the sidebar footer into the topbar brand, turn the sidebar footer into a status card with protocol and last-sync metadata, restyle the node real-time observability dialog with an icon close button and an independently scrolling body, and refresh cache-busting asset versions.
- Kubernetes simulation: derive catalog assertions in `deploy/k8s/verify-k8s.sh` from `ATOM_CATALOG` / `SCENARIO_RECIPES` instead of stale hard-coded counts.

## 1.0.0 — 2026-12-22

- Version SSOT: package metadata derives from `inferbench.__version__`; CLI, Control API/OpenAPI, node defaults and the Web UI health version now expose `1.0.0` from that single source.
- Packaging: move `pyproject.toml` to the repository root while keeping the standard `inferbench/` package layout; CI, offline-kit builder, deploy scripts, docs and skills now use root-level install/build paths.
- Telemetry P0/P1/P2: add hardware sensors, NIC error/drop counters, engine KV/token metrics, redacted process fingerprints, bounded telemetry ring buffer with periodic sampler and history/status control APIs, and the deterministic `conversation_replay` profile.
- Transport and agent hardening: `HttpNodeClient` preserves all telemetry fields and exposes the P0/P2 routes; sync one-click bootstrap hardening, watchdog/registrar/subprocess reliability, and their regression tests.
- Public compatibility: make `BackgroundTelemetrySampler.stop()` idempotent before start and keep FastAPI local body models resolvable on Python 3.12 without postponed annotations.
- P1 domain hydration: add shared `from_dict()` contracts for `TelemetrySample`, `NodeCapabilities`, and `Lease`, replacing three hand-written field mappings; split the wave10 closed-loop tests into focused modules with shared fakes.
- Agent Skills sync: align the five SKILL.md files and the skills overview with the current surface — SSH one-click node deployment/package upload and node deletion (fleet), 18 profiles including `conversation_replay` (loadgen), v2.1–v2.3 evidence metadata, `warehouse inspect`/`backup` and `evidence verify` (analysis), strict `doctor` checks and 1221 K8s regression gates (operator/qa); `tool_contract.json` gains `node_deploy_tools` and the full 19-entry plan profile enum.

## 0.1.0 — 2026-12-21

Initial standalone public release.

- Control Plane (HTTP + SSE + static Web UI) and Node Agent with node registry, heartbeats, protocol negotiation, and exclusive leases.
- Two load modes (`remote`, `local_agent`) and four engines (`httpx`, `evalscope`, `sglang_bench`, `vllm_bench`).
- 17 built-in profiles, 13 atomic experiments, 5 scenario recipes, 5 `init-spec` presets.
- Fail-closed safety gates, a six-gate S1 A/B comparator, the 5-dimensional intel scorer, and the TP4 triage engine.
- `handback_v2` scoped exports with manifest checksums and secret scanning; offline analysis and `tuning-run-ingest/v1` contract export.
- Offline kit builder for `x86_64` and `aarch64`, systemd installers with health-check rollback, and a local Kubernetes simulation.
- 5 Agent Skills (operator, fleet, loadgen, analysis, qa).
