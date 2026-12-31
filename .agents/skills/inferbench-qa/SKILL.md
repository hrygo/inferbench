---
name: inferbench-qa
description: InferBench 质量门禁、发行校验与故障分诊：执行离线包构建校验、回归门禁、契约审计、本地 K8s 仿真及 ErrorEnvelope/外部引擎失败只读分诊；并发/吞吐口径复核转 `$inferbench-loadgen`，不替代人工确认或生产压测。
---

# InferBench 构建、门禁验证与故障分诊

保障 `inferbench/`、`deploy/`、`.agents/skills/` 与 `tests/inferbench/` 回归常绿，守护完整离线包完整性、Clean Architecture 边界与 Agent-First 全量契约一致性。

> **适用范围与角色边界**：本技能的**只读 `ErrorEnvelope` 与实验导出快照失败分诊**（第 5 节）面向**所有用户（含普通用户与管理员）**；仓库回归门禁、离线发行包构建与 Docker/K8s 容器验收（第 1–4 节）仅面向仓库研发与管理员，普通用户无需执行。

## 1. 标准回归门禁

改动代码、部署脚本、技能或 `tool_contract.json` 后按顺序执行：

```bash
# 1) 静态规范检查
ruff check .

# 2) 全量离线单测（无 GPU/NPU、无外网、无固定端口绑定）
pytest -q

# 3) 部署脚本与 Web UI JS 语法检查
bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh \
  deploy/inferbench-service.sh deploy/verify-offline-kit-arm64.sh deploy/verify-cross-arch-agent.sh \
  .github/scripts/verify_cross_arch_agent_delivery.sh \
  deploy/k8s/verify-k8s.sh deploy/k8s/verify-installer-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done

# 4) 技能、契约与架构边界专项回归
pytest -q tests/inferbench/test_agent_skills_sync.py \
  tests/inferbench/test_cli_and_skills.py \
  tests/inferbench/test_dsh_closed_loop.py \
  tests/inferbench/test_clean_architecture_boundaries.py

# 5) 存量原地升级与 Agent 批量 OTA 专项回归
pytest -q tests/inferbench/test_inplace_upgrade_and_ota.py \
  tests/inferbench/test_out_of_box_installer.py
```

涉及 `pyproject.toml` 改动时运行 `python -m build --sdist --wheel --outdir dist .` 并在仓库外干净虚拟环境按 `control`/`agent`/`analysis`/`dev` 四个 extra 独立安装冒烟。

## 2. 核心专项回归清单

- `tests/inferbench/test_agent_skills_sync.py`：11 个 Skill 的 frontmatter / `openai.yaml` / `references/`、118 工具与 Control API 路由/OpenAPI/Pydantic/鉴权全量对齐、示例合法性守卫、README/总览计数与 SVG 资产存在性。
- `tests/inferbench/test_agent_remote_api.py`：`/v1/agent/manifest`、skills、`tool-contract`、bundle 远程分发，`Authorization: Bearer` 个人 Token 认证，以及 `INFERBENCH_TOKEN` 优先级。
- `tests/inferbench/test_doctor_readiness_contract.py`：`inferbench doctor --strict` 6 项就绪检查语义与实时探测契约。
- `tests/inferbench/test_ssh_node_deployer.py`：安装包上传、SSH 预检、root 自动安装 / 非 root 仅 push 与节点删除租约保护。
- `tests/inferbench/test_release_workflow.py`：CI/Release 工作流、Release Note 逐包平台与用途清单、安装器 Docker 冒烟接线与发布资产完整性。
- `tests/inferbench/test_topology_discovery_and_graph.py`：节点拓扑解析、指纹同步、Union-Find 全局图与变更事件。
- `tests/inferbench/test_control_plane_observability.py`：`telemetry.db` WAL、降采样、滑动窗口进度与告警评估。
- `tests/inferbench/test_artifact_profiles.py` & `test_full_platform_agent_bank.py`：canonical installer/agent 双阶段构建、内嵌另一架构原始字节、Control 安装自动预置两架构种子、fail-closed 与兼容 `.run` 的本地回归。
- `tests/inferbench/test_self_extracting_installer.py` & `test_out_of_box_installer.py`：legacy `--emit-run` 本地兼容自解压包装与既有开箱安装回归；canonical Release 不走此路径。
- `tests/inferbench/test_inplace_upgrade_and_ota.py`：存量原地升级与免 SSH 批量 OTA 专项回归——配置继承（自定义端口/目录/HTTPS/mode/纯 `agent` 零参数）、`GET /v1/system/upgrade-readiness` 双 Token 门禁与 `403/409/422/507` 错误映射、停服原始 PID 校验（含 manager 删 PID 文件后仍存活/僵尸放行）、静态备份 `0700` 与 SQLite + `users.json` + 全量配置快照、`ROLLBACK_ARMED` / `BACKUP_COMPLETE` / `CURRENT_SWITCHED` 分阶段回滚与 `systemctl reset-failed`、All-in-One handoff 协同回滚、`cluster_token_dependency` 拒绝个人 Token、Agent `/v1/self-upgrade` 契约/幂等/锁序/启动对账、`PACKAGE_INTEGRITY_FAILED` 与 `follow_redirects=False`、金丝雀 `skipped` 顺延与失败即刻熔断、`failure_threshold` 不覆盖 `cancelling`、CAS 排空锁与终态释放、`retry-failed` 轮换 `upgrade_id`、重启全中间态收敛。
- `tests/inferbench/test_clean_architecture_boundaries.py`：分层依赖方向 + 受控模块 800 LOC 门禁；`agent_upgrade.py` / `agent_upgrade_runtime.py` / `agent_upgrade_support.py`、`self_upgrade.py` / `self_upgrade_runner.py` / `self_upgrade_support.py` 与**全部** `inferbench/interfaces/web_ui/app*.js` 均纳入检查（新拆模块与 `app-upgrade.js`、`app-node-cards.js`、`app-compose-helpers.js` 不例外）。
- `tests/inferbench/test_engine_capability_matrix.py`：26 原子 × 4 引擎（104 组合）语义能力矩阵、`auto` 路由防误路由与 `generic` 门禁降级守卫。
- `tests/inferbench/test_study_e2e_closed_loop.py`：多臂 A/B/N Study 端到端闭环回归（`StudyScheduler` 自动并行/串行、`live_reprobe`、多复测竞态与 3 级 CI、崩溃恢复、`inferbench.mirror.v2` 隔离导入与 `IMPORTED_STUDY_READONLY`）。
- `tests/inferbench/test_web_ui_resilience.py`：Web UI 韧性、容器防溢出、动态 SVG padding 与算力节点/服务/拓扑统一阈值色语义回归。
- `tests/inferbench/test_offline_kit_e2e_harness.py`：离线包 `evalscope`/`sglang_bench` 版本锁定、输出 schema、故障注入与取消零孤儿进程验收。

## 3. 全量离线发行包构建与完整性终检

```bash
# 第一阶段：x86_64 与 aarch64 各自构建 canonical 完整独立 Agent（Release 的 2 个 Agent 资产）
mkdir -p var/dist/canonical/agents
for arch in x86_64 aarch64; do
  inferbench build-kit --repo-root . --output-dir var/dist/canonical/agents \
    --arch "$arch" --artifact-profile agent --external-tools portable
done
X86_AGENT="$(find var/dist/canonical/agents -maxdepth 1 -name 'inferbench-agent-x86_64-*.tar.gz' -type f -print -quit)"
ARM_AGENT="$(find var/dist/canonical/agents -maxdepth 1 -name 'inferbench-agent-aarch64-*.tar.gz' -type f -print -quit)"

# 第二阶段：每架构 installer 内嵌另一架构的完整 Agent 原始归档（不嵌套解包/重压）
inferbench build-kit --repo-root . --output-dir var/dist/canonical/installers \
  --arch x86_64 --artifact-profile installer --external-tools portable \
  --embedded-agent-archive "aarch64=$ARM_AGENT"
inferbench build-kit --repo-root . --output-dir var/dist/canonical/installers \
  --arch aarch64 --artifact-profile installer --external-tools portable \
  --embedded-agent-archive "x86_64=$X86_AGENT"
X86_INSTALLER="$(find var/dist/canonical/installers -maxdepth 1 -name 'inferbench-installer-x86_64-*.tar.gz' -type f -print -quit)"
ARM_INSTALLER="$(find var/dist/canonical/installers -maxdepth 1 -name 'inferbench-installer-aarch64-*.tar.gz' -type f -print -quit)"
bash .github/scripts/verify_cross_arch_agent_delivery.sh \
  --installer "$X86_INSTALLER" --agent "$X86_AGENT" --agent "$ARM_AGENT"
bash .github/scripts/verify_cross_arch_agent_delivery.sh \
  --installer "$ARM_INSTALLER" --agent "$X86_AGENT" --agent "$ARM_AGENT"
```

- 改动 `.agents/skills/`、`inferbench-agent-skills.md` 或 `tool_contract.json` 后必须重跑 `build-kit`。
- 校验全量离线包**包含**全部 11 个技能（含 `inferbench-analysis`）及其 `references/`，以及完整离线分析、证据仓与发布桥模块（warehouse / vault / `publication_bridge` / `cmd_evidence` / `analysis_uc` / `domain/evidence.py` / `002_benchmark_warehouse.sql`），并包含统一 500 题题库表与当前智力测试基线（`intel-question-bank-500.*`、`intel-baseline*`）。
- 逐个执行 `tar -tzf inferbench-*.tar.gz >/dev/null` 并核对 `SHA256SUMS`（无 `.txt` 后缀）；文本文件严禁 UTF-8 BOM 或 CRLF。
- 默认发行资产为 8 个：wheel、sdist、`inferbench-agent-skills-<version>.zip`、x86_64/aarch64 installer 各一、x86_64/aarch64 完整 Agent 各一、`SHA256SUMS`。macOS ARM64 分析包默认不构建，仅仓库变量 `BUILD_MACOS_RELEASE=true` 时显式启用（启用后共 9 个资产）。逐资产平台、用途与验收命令见 [references/release-assets-and-verification.md](references/release-assets-and-verification.md)；Release Note 必须列出实际发布的全部资产并拒绝旧杂包。
- GitHub CI 的 `linux-agents` 在两个原生 runner 各构建一个完整 Agent；`offline-install-smoke`（x86_64）与 `linux-installer-arm64-e2e` 在各自架构构建 canonical installer、验证另一架构内嵌 Agent 字节一致，执行隔离 Docker 冒烟和 `--network=none` 下 `evalscope`（1.16.0）/ `sglang_bench`（1.0.1）E2E。`cross-arch-agent-e2e` 在 QEMU binfmt 的真实 Docker 容器中跑通两个方向：x86_64 Control→aarch64 Agent 与 aarch64 Control→x86_64 Agent；每个方向必须验证安装后**无需上传**已列出两架构完整包，再 `deploy-agent` 选到目标架构、节点 online、node/Control `doctor --strict` PASS。
- **重型校验先询问**：全量打包默认只执行构建、静态/单测、manifest、SHA-256 与 `tar -tzf` 归档完整性门禁。Docker、K8s 或虚拟机内的运行态安装验收属于重型校验；执行前必须询问用户是否运行，用户未明确要求时跳过，并在交付中注明未执行运行态容器验收。
- **升级/OTA 重型验收同样先询问**：`<old-version> → <new-version>` 容器内原地零参数升级（验证配置/`users.json`/历史实验/双架构种子 100% 保留）与 `x86_64` + `aarch64` + 同宿 All-in-One 多节点免 SSH 批量 OTA 属运行态重型验收，仅在用户明确要求时执行；未执行时交付必须写明“未跑运行态升级/OTA 验收”。
- 用户明确要求并实际执行重型校验后，向被 Git 忽略的本地状态文件 `var/verification-state/inferbench-qa.jsonl` 追加一行 JSON，至少记录 `timestamp`（带时区的 ISO-8601）、`commit`、`package_version`、`artifact`、`check` 与 `result`；该文件不得提交。

```bash
# 仅在用户明确要求后运行：canonical installer Docker 冒烟（需匹配架构 installer + 本机架构独立 Agent；不会操作 kubectl context）
INFERBENCH_INSTALLER_ARCHIVE="$PWD/var/dist/inferbench-installer-aarch64-<version>-<date>.tar.gz" \
INFERBENCH_AGENT_ARCHIVE="$PWD/var/dist/inferbench-agent-aarch64-<version>-<date>.tar.gz" \
  bash .github/scripts/verify_installer_docker.sh

# 仅在用户明确要求后运行：Linux ARM64 canonical installer 工具链端到端验收（--network=none；--agent-tar 为该 aarch64 installer 内嵌的 x86_64 独立 Agent）
bash deploy/verify-offline-kit-arm64.sh \
  --installer-tar "$PWD/var/dist/inferbench-installer-aarch64-<version>-<date>.tar.gz" \
  --agent-tar "$PWD/var/dist/inferbench-agent-x86_64-<version>-<date>.tar.gz" \
  --output-json /tmp/offline_kit_e2e_report.json

# 仅在用户明确要求且 Linux x86_64 Docker 已注册 arm64 QEMU binfmt 时运行：两个方向真实容器交付
bash deploy/verify-cross-arch-agent.sh \
  --x86-installer "$PWD/var/dist/inferbench-installer-x86_64-<version>-<date>.tar.gz" \
  --aarch64-installer "$PWD/var/dist/inferbench-installer-aarch64-<version>-<date>.tar.gz" \
  --output-json /tmp/cross_arch_agent_e2e_report.json
```

## 4. 本地 K8s 多容器仿真验收（仅在用户明确要求后）

以下命令会启动多容器或操作当前 K8s 集群，必须先获得用户对本次重型校验的明确要求；执行后按第 3 节约定写入本地状态文件。

```bash
# 1) 1 Control + 8 Agent + Mock LLM 端到端回归
./deploy/k8s/verify-k8s.sh
# 2) 三向 1221 A/B 对照（Baseline-B / 1221A / 1221B → export → analyze → compare）
bash deploy/k8s/run-1221-ab-k8s.sh --quick
# 3) canonical Release installer 跨 Pod 与 all-in-one 验收（发布版 tar.gz，与 SHA256SUMS 同目录）
INFERBENCH_INSTALLER_ARCHIVE=$PWD/release-assets/inferbench-installer-aarch64-<version>-<date>.tar.gz \
  bash deploy/k8s/verify-installer-k8s.sh
# 本地 `.run` 可选兼容：INFERBENCH_RUN_INSTALLER=$PWD/var/dist/inferbench-installer-aarch64-<date>.run
```

脚本会创建并清理专属测试 namespace；运行前确认当前 kubectl context 归属。

`verify-installer-k8s.sh` 需要真实 K8s 集群并会操作当前 kube context；不操作集群的 Docker 冒烟统一使用 `.github/scripts/verify_installer_docker.sh`。canonical 模式检查三个 Deployment 就绪、两节点 `online`、独立 Control 与 all-in-one 的 `doctor --strict` 6/6 `PASS`、Web UI 200，并校验 Control 预置的两架构 Agent 种子：内嵌 opposite 包哈希与安装包内嵌字节一致，本机架构现场导出包版本号/日期与 installer 一致且哈希与 API 记录自洽；脚本内 CLI 调用显式加载 `/etc/inferbench/control.env`。

## 5. 分层错误信封与防黑洞等待

- `ErrorEnvelope` 三层（`control_plane` / `node_agent` / `target_llm`）分诊矩阵与安全门禁阈值详见 [references/error-envelope-and-gates.md](references/error-envelope-and-gates.md)。
- **实验导出快照与外部引擎失败**：先看 `external_raw/<engine>/stage_<seq>_<name>[_attempt_<n>]/stdout.log`、`stderr.log` 与引擎聚合产物，区分“未发出请求/外部引擎失败”和“外部引擎已成功但控制面聚合/后处理异常”；再按 `error.layer` / `error.code` / `retryable` 分层。不要只凭 `retry_count`、阶段 `PASS` 或单一摘要下结论，应核对日志次数、`gate_checks` 与阶段终态。`ignore_criteria=true` 是显式放行策略而非门禁缺陷；并发/吞吐/延迟口径复核转 `$inferbench-loadgen`。
- **外部引擎就绪度**：自动语义路由已把 tokenizer 前置条件纳入选路：`sglang_bench` / `vllm_bench` 缺 `extra_params.tokenizer_path`（或 `tokenizer` / 显式下载授权），或 `model` 为本地路径但执行主机不可见/缺 tokenizer 文件时，auto 会跳过，显式指定会在 compose/plan 前置校验报错，避免发请求前 `rc=1`。`evalscope` 仍需满足 dataset/prompt 约束；先核对 plan 的 `extra_params` 与外部日志。
- **防黑洞硬限**：`wait_job` 单次硬上限 `95s`，单回合累计轮询 `<= 100s`；超时汇报 `job_id` 与续接命令后交还控制权。
