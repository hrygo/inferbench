# AGENTS.md — InferBench 仓库研发指南

本文件面向在 **InferBench 源码仓库**内开展开发、审查、测试、打包、发布与文档维护的 AI Agent。

> **双 `AGENTS.md` 边界**：本文件只服务于**项目级工程研发**；面向线上控制面用户与管理员的独立运行时指南（环境初始化、`/v1/me` 角色分流、11 个 Skills 编排与运维安全红线）维护在 [`.agents/AGENTS.md`](.agents/AGENTS.md)（随 `inferbench-agent-skills.zip`、`/v1/agent/agents-md` 与发行包分发）。改动涉及运行时契约或技能时同步维护该文件，不要把运行时操作手册复制到本文件。

## 1. 系统架构与核心能力全景

InferBench 是面向异构算力集群（Hygon DCU / Ascend 910B3 / NVIDIA GPU）的分布式大模型推理压测编排、多臂 A/B/N 对照实验（Study）、自动拓扑与可观测性、离线证据仓/防降智评测及内网离线交付平台。

### 1.1 运行时三段架构

- **Control Plane（控制面）**：提供 HTTP/SSE Control API、零构建 8 生产视图 + `#offline` 集中式离线工作台 Web UI（`overview`/`compose`/`studies`/`runs`/`nodes`/`services`/`topology`/`activity` + `offline`，统一 `IB_THRESHOLDS` 阈值语义）、SQLite WAL 双库分离（业务库 `inferbench.db` + 遥测库 `telemetry.db`）、规划共享/执行独占租约看门狗、管理员/个人 Token RBAC，以及 `/v1/agent/*` 远程契约与 Skills 分发。
- **Node Agent（节点执行面）**：运行于各算力节点，负责心跳与 5s 后台遥测采集（硬件单卡 + 容器 netns 内引擎 `/metrics`）、宿主机/容器/K8s 与 SGLang/vLLM/MindIE 拓扑发现、节点租约看门狗、近端发压（`local_agent`）及校验后脱离式自升级（`self-upgrade`）。
- **Offline Analysis & Evidence Vault（离线分析与证据仓）**：消费统一离线镜像 `inferbench.mirror.v2`（兼容旧 `handback_v2` 分析包），经 `quarantine/` 验签与白名单脱敏后入内容寻址 `vault/` 与 SQLite WAL Warehouse，支持不可变修订与 `≤ 16 KiB` `tuning-evidence-publication/v2` 摘要发布。

### 1.2 代码分层（Clean Architecture）

`inferbench/` 为单一 Python 发行包（根 `pyproject.toml`，Python `>=3.12`，核心零强制第三方依赖，`control`/`agent`/`analysis`/`dev` 四 extra），依赖**严格单向向内**（由 `test_clean_architecture_boundaries.py` AST 静态守护）：

`domain/`（纯模型/状态机/策略，零框架零 I/O）← `ports/`（ISP `Protocol` 接口）← `application/`（用例编排）← `adapters/`（存储/采集/发压/分析/打包/传输）与 `interfaces/`（CLI/Control API/Agent API/Web UI/`tool_contract.json`）。

### 1.3 六大核心能力

1. **双模四引擎压测**：`remote` / `local_agent` × `httpx`（基于 `httpx2` 异步 SSE）/ `evalscope` / `sglang_bench` / `vllm_bench`；内置 25 Profile（+ `env_probe`/`cache_cleanup`，100% MECE 映射，含真实 `/v1/embeddings` `/v1/rerank`、多轮对话回放 `conversation_replay`、成对 `logprobs` Parity、分离式 P/D 传输、SLO 拐点搜索、多 LoRA 与 `sgl-router` 会话粘性 `router_session_affinity`）、27 原子实验、9 套场景配方、5 个预设。
2. **多臂 A/B/N 对照（Study）**：支持 `two_arm_ab` / `multi_arm_matrix` / `ofat_orthogonal` / `multi_track_tournament`，涵盖声明式校验、服务绑定 Gate-0 Preflight、`StudyScheduler` 自动调度、`live_reprobe` / 签名 `gate_token` 切臂门禁、3 级 Bootstrap CI / Pareto / 记分卡 / Finals、两阶段幂等采纳与回滚，以及隔离离线镜像只读 Study 报告。
3. **自动拓扑与全栈遥测**：Hygon/Ascend/NVIDIA 单卡传感器 + 引擎 `/metrics` + K8s/CRI/Docker/多端口 PID 聚合 + SGLang/vLLM/MindIE 并行与 PD 角色识别 + Union-Find 全局图 + `raw`/`1m`/`15m` 降采样与 15s 滑窗。
4. **离线评测与防降智证据仓**：S0 环境审计、S1 六门禁、统一 500 题 8 维度智能评测、TP4 H1–H6 质量退化根因分诊与不可变证据发布。
5. **内网离线交付与生命周期运维**：`x86_64`/`aarch64` 统一 `installer`（原样内嵌另一架构完整独立 Agent）与独立 `agent` 包、Apple Silicon 离线分析包、原地升级（静态备份 + 60s 自动回滚）与免 SSH 批量 Agent OTA（金丝雀/并发/CAS 排空/熔断）。
6. **Agent-First 全入口对齐**：8 生产视图 + 单一集中式 `#offline` 离线工作台、`inferbench` CLI、Control API 与 `tool_contract.json`（117 个工具）及 11 个 Agent Skills 100% 能力对齐。

## 2. 核心主流程（端到端状态与数据流）

1. **单次压测闭环**：节点注册/心跳/拓扑发现 → `compose`/`plan`（落 `DRAFT` 与共享 `plan_targets`，绝不发压）→ `confirm`（校验 `If-Match`/`Idempotency-Key`/`X-Actor` 并原子抢占全部目标节点独占租约）→ `RUNNING`（远端或节点近端发压 + 15s 滑窗双写 + HBM ≥ 95% 熔断监控）→ 释放租约 & 不可变归档 → 导出脱敏离线镜像 `inferbench.mirror.v2`。
2. **多臂 Study 闭环**：`study-create`/`study-validate`（DRAFT）→ 逐臂服务绑定 Gate-0 Preflight → `StudyScheduler` 自动调度与 `live_reprobe` / 签名 `gate_token` 切臂执行（复用真实 Experiment/Run）→ 可比性守卫 + 3 级 Bootstrap CI / Pareto / 记分卡 / Finals → 两阶段幂等采纳（`seal → publish`）或崩溃可恢复回滚，并可定向导出至隔离离线镜像只读复盘。
3. **离线分析与证据发布闭环**：`inferbench.mirror.v2`（兼容旧 `handback_v2` 证据包）→ `quarantine/` 路径校验/SHA-256 验签/白名单脱敏 → `vault/` + Warehouse 单事务提交 → 计算 S0/S1/500 题/TP4 并封板不可变修订 → 导出 `≤ 16 KiB` `tuning-evidence-publication/v2`。
4. **交付与升级闭环**：两阶段 canonical 打包（先 `agent` 后 `installer` 原样内嵌 opposite `agent`）→ 控制面原地升级（`upgrade-readiness` 门禁 → 停服静态快照 → 切换 + 60s 看门狗/自动回滚）→ 批量 Agent OTA（`upgrade-plan` → 金丝雀 + CAS `drain_wait` → `self-upgrade` 验签与脱离式升级）。

## 3. 仓库全局地图与深度真源

| 路径 | 职责域 | 深度真源（按需加载） |
|---|---|---|
| `inferbench/domain/`, `ports/` | 领域模型、状态机、安全阈值、Study/Upgrade/Topology/Evidence 契约与 Protocol | [inferbench/EGM.md](inferbench/EGM.md) |
| `inferbench/application/` | 舰队、规划、执行编排、原子目录、Study 编排、拓扑/可观测、Agent OTA、离线分析用例 | [docs/architecture.md](docs/architecture.md) |
| `inferbench/adapters/` | SQLite WAL 与迁移、多厂商/K8s 采集器、四引擎发压、导出、Vault/Warehouse、v2 发布桥、打包与 SSH 部署 | [inferbench/EGM.md](inferbench/EGM.md) |
| `inferbench/interfaces/` | Control API（HTTP/SSE）、Node Agent API、CLI、8 生产视图 + `#offline` 集中式离线工作台、`dsh_skills/tool_contract.json`（117 个工具） | [inferbench-agent-skills.md](docs/architecture/inference-optimization/inferbench-agent-skills.md) |
| `.agents/` | 独立运行时指南 `.agents/AGENTS.md` 与 11 个 Agent Skills（`.agents/skills/`） | [.agents/AGENTS.md](.agents/AGENTS.md) |
| `deploy/` | 统一安装器、控制面/节点安装与原地升级脚本、`inferbench-service.sh`、systemd 与 `deploy/k8s/` 本地仿真 | [deploy/EGM.md](deploy/EGM.md) · [docs/deployment.md](docs/deployment.md) |
| `tests/inferbench/` | 116 个 100% 离线测试模块、Clean Architecture 边界门禁、契约/Skills 同步与打包/升级回归 | [CONTRIBUTING.md](CONTRIBUTING.md) |
| `.github/`, `scripts/`, `docs/` | CI/Release 与跨架构校验脚本、压测上限/浸泡脚本、架构与部署文档及 SVG 资产 | [CONTRIBUTING.md](CONTRIBUTING.md) · [README.md](README.md) |

## 4. 开发测试与分层模拟测试方法

本仓库通过 **L1–L4 四层模拟测试**覆盖从纯逻辑到跨架构/K8s 实机交付，开发时按改动风险自下而上选层验证：

| 层级 | 模拟方式与适用场景 | 关键入口 / 命令 |
|---|---|---|
| **L1 离线单测与契约门禁** | 全部测试 100% 离线（`tmp_path` + `127.0.0.1:0` 临时端口 + fake adapters + 有界仿真），覆盖状态机、API/Study/OTA 闭环、打包、架构边界与 Web UI JS harness | `.venv/bin/ruff check . && .venv/bin/pytest -q`；Web UI：`for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done` |
| **L2 本机回环联调** | 无 GPU/NPU/容器快速联调发压、遥测、拓扑、Web UI 与离线镜像导出：本机起 `serve-control` + `serve-agent` + OpenAI SSE/`/metrics` 模拟服务 | `python3 deploy/k8s/mock_llm_server.py` + `inferbench serve-control` + `inferbench serve-agent` |
| **L3 Docker 断网与跨架构实机仿真** | 真实容器内验证多节点安装/SSH 部署/OTA、断网便携运行时与 `evalscope`/`sglang_bench`，以及 QEMU 双向异构交付（`x86_64 ⇄ aarch64`，零 mock 远端执行） | `.github/scripts/verify_installer_docker.sh` · `.github/scripts/verify_cross_arch_agent_delivery.sh` · `deploy/verify-cross-arch-agent.sh` · `deploy/verify-offline-kit-arm64.sh` |
| **L4 本地 K8s 8 节点集群仿真** | 在自有本地 K8s（如 Docker Desktop K8s，`inferbench-lab` 命名空间）跑多节点拓扑发现、统一安装器与 `1221` 多节点 A/B 对照仿真 | `deploy/k8s/verify-k8s.sh` · `deploy/k8s/verify-installer-k8s.sh` · `deploy/k8s/run-1221-ab-k8s.sh`（基于 `deploy/k8s/inferbench-local-k8s.yaml`） |

> **性能上限与浸泡辅助脚本**：`scripts/bench_httpx_client_ceiling.py`（测 `httpx2` 发压上限）、`scripts/run_soak_acceptance.py`（长时稳定性浸泡）。**安全提示**：`deploy/k8s/*.sh` 会改动当前 `kubectl` context，仅在确认目标集群归属后执行。

```bash
# 日常高频标准验收（改动后必跑）
.venv/bin/ruff check .
.venv/bin/pytest -q

# 定向核心门禁（快速校验架构、契约、打包闭环与升级 OTA）
.venv/bin/pytest -q \
  tests/inferbench/test_clean_architecture_boundaries.py \
  tests/inferbench/test_agent_skills_sync.py \
  tests/inferbench/test_cli_and_skills.py \
  tests/inferbench/test_dsh_closed_loop.py \
  tests/inferbench/test_inplace_upgrade_and_ota.py

# Shell、Web UI 语法、发行包隔离与文本卫生
bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh \
  deploy/inferbench-service.sh deploy/k8s/verify-k8s.sh \
  deploy/k8s/verify-installer-k8s.sh deploy/k8s/run-1221-ab-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
python -m build --sdist --wheel --outdir dist .
git diff --check
```

## 5. 工程红线（DO NOT VIOLATE）

### 5.1 架构、依赖与发行边界

1. **分层与包边界**：严禁破坏 Clean Architecture 单向依赖或引入 `inferbench -> app` 导入；根 `pyproject.toml` 是唯一包清单，新增依赖必须放入对应 optional extra（`control`/`agent`/`analysis`/`dev`），保持核心零强制依赖。
2. **模块体量与文本卫生**：受控模块（`main.py`、`atom_catalog.py`、`app*.js`、Study 与 Upgrade 模块等，见 `test_clean_architecture_boundaries.py`）不得超过 `800` LOC；全部文本文件保持纯 UTF-8 LF（无 BOM、无 CRLF），防止 `OfflineKitBuilder` 校验失败。
3. **100% 离线单测**：`tests/inferbench/` 严禁依赖真实 GPU/NPU、固定端口或外网。
4. **Canonical 发行边界**：Linux Release 仅发布 `x86_64`/`aarch64` 的 `inferbench-installer-*`（内嵌另一架构完整独立 Agent）与 `inferbench-agent-*`（均携带全平台能力、11 Skills 与双 `AGENTS.md`），外加 Apple Silicon `inferbench-analysis-macos-arm64-*`；legacy `offline-kit`/`.run` 仅保留本地兼容，不进入 Release。
5. **Web UI 最小视口边界（≥ 13 寸桌面屏）**：Web UI 仅面向桌面端，支持的最小屏幕为 13 寸屏（典型逻辑宽度 `≥ 1280px`），不为更小屏幕或移动端设计；开发、审查与测试过程中不要为更小屏幕或移动端编写冗余响应式适配或测试用例。

### 5.2 Git、脱敏与协作卫生

6. **敏感信息零提交**：严禁向代码、测试夹具、文档、commit message、PR、Issue 或评论提交真实 IP、主机名/节点名、内网 URL、服务/集群 ID、账号、密码、Token、私钥、证书、`.env` 或业务数据；示例与夹具仅用 RFC 5737（`203.0.113.0/24`、`198.51.100.0/24`）、`example.invalid`、`127.0.0.1` 或通用占位符（如 `<node-ip>`）。
7. **非破坏性协作**：保留工作区无关未提交改动；未获明确授权禁止执行破坏性 git 命令（`reset --hard`、`clean -fd`、强制覆盖他人分支）。
8. **PR 合并清理**：PR 合并后删除对应远端分支（若平台未自动删除），并在确认 PR 已合并、目标分支已同步且工作树无未提交/未合入改动后，用 `wt remove --foreground <分支>` 清理本地 worktree 与分支；无法确认或清理失败时保留现场并说明原因，禁止用 `-f`/`-D` 丢弃改动。

## 6. 变更同步矩阵

改动前先核对受影响域的 `EGM.md` 与契约，改动后按表同步必改文件并优先跑对应定向回归，交付前补跑第 4 节全量验收与 diff 脱敏自检：

| 变更域 | 必同步文件 | 定向回归 |
|---|---|---|
| Control API 路由 / 参数 / 鉴权 | `interfaces/control_api/routes*.py`、`schemas.py`、`service.py`、`tool_contract.json`、对应 `.agents/skills/`、`inferbench-agent-skills.md` | `test_agent_skills_sync.py`、`test_cli_and_skills.py` |
| 离线镜像导出/导入与只读分析 | `ports/export.py`、`application/{export,import}_uc.py`、`adapters/export/mirror_*.py`、`adapters/storage/{offline_snapshot_store,mirror_stage_repo}.py`、`interfaces/control_api/routes_mirrors.py`、`interfaces/web_ui/app-offline*.js`、`docs/architecture/offline-mirror-and-unified-export-import-design.md`、`inferbench-observability` / `inferbench-analysis` / `inferbench-topology` | `test_offline_mirror_unified.py`、`test_mirror_pr*.py`、`test_agent_skills_sync.py` |
| Profile / 原子实验 / 配方 / 发压引擎 | `profiles/` / `atom_catalog.py`、`tool_contract.json`、`inferbench-loadgen`、`README.md`、`inferbench-agent-skills.md` | `test_agent_skills_sync.py`、`test_engine_capability_matrix.py` |
| 多臂 Study 领域 / 编排 / Web UI | `inferbench/EGM.md`、`inferbench-study`、`tool_contract.json`（若改接口） | `test_clean_architecture_boundaries.py`、`test_study_workflow.py` |
| 控制面原地升级 / Agent OTA / `deploy/*.sh` | `deploy/EGM.md`、`docs/deployment.md`、`inferbench-init` / `inferbench-fleet`、`.agents/AGENTS.md`（若改运维流） | `bash -n`、`test_inplace_upgrade_and_ota.py`、`test_out_of_box_installer.py` |
| `OFFLINE_KIT_ALLOWLIST` / 打包与 profile | `offline_kit_builder.py`、`artifact_profiles.py`、`payload_policy.py`、`inferbench-qa`、`inferbench/EGM.md` | `test_dsh_closed_loop.py`、`test_artifact_profiles.py`、`test_artifact_payload_policy.py`、`test_full_platform_agent_bank.py` |
| Web UI（`inferbench/interfaces/web_ui/`） | 对应 `app*.js` / `index.html`（严守 `<= 800` LOC、`sessionStorage`、`escapeHtml`；仅面向 ≥ 13 寸桌面屏，不做更小屏幕/移动端冗余适配） | `node --check`、`test_web_ui_resilience.py`、`test_blueprint_stage_labels.py` |
| 运行时指引或 Agent Skills | `.agents/AGENTS.md`、`.agents/skills/<name>/SKILL.md`、`inferbench-agent-skills.md` | `test_agent_skills_sync.py`、`test_agent_remote_api.py` |
| 跨层依赖或新增模块 | `pyproject.toml`（若新增包/依赖）、`inferbench/EGM.md`、`docs/architecture.md` | `test_clean_architecture_boundaries.py` |
| 版本升级与发布（`inferbench/__init__.py`） | `CHANGELOG.md`（迁移 `Unreleased` 为带日期中文版本章节）、`CONTRIBUTING.md`（若改发版流） | `test_verify_changelog.py`、`test_release_workflow.py` |

## 7. 权威文档索引

- 产品概览：[README.md](README.md) · 贡献与发版：[CONTRIBUTING.md](CONTRIBUTING.md) · 安全政策：[SECURITY.md](SECURITY.md)
- 架构与不变量：[docs/architecture.md](docs/architecture.md) · [inferbench/EGM.md](inferbench/EGM.md) · [deploy/EGM.md](deploy/EGM.md)
- 部署与运维：[docs/deployment.md](docs/deployment.md) · 运行时 Agent 指南：[`.agents/AGENTS.md`](.agents/AGENTS.md) · Skills 总览：[inferbench-agent-skills.md](docs/architecture/inference-optimization/inferbench-agent-skills.md)
