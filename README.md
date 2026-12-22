<div align="center">

<img src="docs/assets/hero-banner.svg" alt="InferBench — Agent-First Distributed LLM Inference Benchmarking Platform" width="100%" />

<br />

**面向分布式大模型推理的 Agent-First 压测编排 · 自动拓扑观测 · 不可变证据仓平台**

将控制面、节点代理、四引擎发压、自动推理拓扑图、全栈遥测与离线分析收进一个**零强制第三方依赖**的独立 Python 发行包。

[![CI](https://github.com/hrygo/inferbench/actions/workflows/ci.yml/badge.svg)](https://github.com/hrygo/inferbench/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-1D4ED8.svg)](https://www.python.org/)
[![Agent-First: 8 Skills](https://img.shields.io/badge/Agent--First-8%20Skills%20%C2%B7%2038%20Tools-0284C7.svg)](docs/architecture/inference-optimization/inferbench-agent-skills.md)
[![Air-Gap: x86_64 | aarch64](https://img.shields.io/badge/Air--Gap-.run%20%7C%20x86__64%20%26%20aarch64-059669.svg)](docs/deployment.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-334155.svg)](LICENSE)

[核心优势](#为什么选择-inferbench) · [核心能力](#六大核心产品能力) · [系统架构](#系统架构) · [Agent Skills](#agent-first-skills-体系) · [3 分钟上手](#3-分钟快速上手) · [安全模型](#安全与合规模型)

</div>

## 为什么选择 InferBench

大模型推理调优的难点从来不是“跑一次压测”，而是**在多节点、多架构、多版本之间安全复现、精准归因，并跨气隙环境可靠交付**。InferBench 用工程级确定性取代一次性脚本：

| 维度 | 传统脚本（curl / 临时脚本） | InferBench 平台 |
|---|---|---|
| **交互与自动化** | 手工命令与 UI 两套口径 | **Agent-First + 6 视图 Web UI 100% 并行**：8 个 Skill、38 个工具契约脱离 UI 驱动全链路 |
| **执行安全** | 易误打生产、并发互踩 | **两阶段确认门禁**（`If-Match` + `Idempotency-Key`）+ 独占租约看门狗 + **HBM ≥ 95% 实时熔断** |
| **负载真实性** | 短 Prompt 闭环压测失真 | **双模 × 四引擎**，内置 **24 个 Profile**（+ `env_probe`）、**19 个原子实验**、**7 套场景配方** |
| **拓扑与角色** | 依赖人工表格与命名猜测 | **自动推理拓扑图**：硬件/NUMA、K8s 与多端口 PID 聚合，解析 SGLang / vLLM / MindIE `TP/PP/DP/EP` 与 PD 角色 |
| **证据与合规** | 日志散落，易混入敏感原文 | **全功能内置 + 离线包副本导出**：`quarantine/` 与净化 `vault/` 分离，SQLite WAL 不可变修订，导出上限 **16 KiB `v2`** |
| **异构交付** | 依赖外网装包、难回滚 | **气隙双架构 `.run` 安装器**（`x86_64` / `aarch64`），自适应 systemd / 进程托管，失败 **60s 自动回滚** |

## 六大核心产品能力

### 1. Agent-First 与 6 视图 Web UI 100% 并行

InferBench 将 **AI Agent 与 CLI 视为一等操作入口**，与浅/深/自动三主题静态 Web UI 严格对齐，覆盖从 Day-0 初始化到压测复盘的完整闭环：

| Web UI 视图 | 核心能力 | 并行 Agent Skills | 等价 `inferbench api` 入口 |
|---|---|---|---|
| **概览** `overview` | 健康度、集群 HBM/KV/活跃实验与告警摘要 | `operator` / `observability` / `init` | `health`、`obs-overview`、`nodes`、`experiments`、`obs-events` |
| **编排** `compose` | 原子实验与场景配方预览、活体模型探活与计划冻结 | `loadgen` / `operator` | `atoms`、`models`、`compose`、`plan` |
| **运行** `runs` | 两阶段确认、进度曲线、中止、异步脱敏导出 | `operator` / `observability` / `qa` | `confirm`、`abort`、`run`、`run-telemetry`、`job`、`wait`、`run-e2e`、`export` |
| **节点** `nodes` | 包上传、SSH 预检、一键部署、单卡观测、采样器控制 | `fleet` / `observability` / `init` | `agent-packages`、`upload-agent-package`、`ssh-test`、`deploy-agent`、`node-obs`、`sampler-start/stop` |
| **拓扑** `topology` | 集群推理拓扑图、刷新与不可变变更审计 | `topology` | `topology-global`、`topology-changes`、`topology-refresh-all`、`node-topology` |
| **活动** `activity` | 阈值告警、生命周期标注与拓扑变更流 | `observability` / `topology` / `qa` | `obs-events`、`topology-changes`、`job` |

### 2. 双模 × 四引擎 × 24+19+7 标准化实验矩阵

两个正交发压维度，消除跨机网络与本机依赖两类误差：

- **发压模式（`load_mode`）**：`remote`（控制机 → 网关/Router/PD 入口，适合跨机与多节点回归）与 `local_agent`（控制机 → 节点本地 → `127.0.0.1:<port>`，消除局域网抖动并调用本机原生基准器）。
- **压测引擎（`engine`）**：`httpx`（内置零依赖异步 SSE，支持多进程分片绕开 GIL）、`evalscope`（免 Torch 便携层）、`sglang_bench`（免 Torch 便携层）、`vllm_bench`（目标机原生匹配栈）。`--engine auto` 复用优先，外部引擎不可用时自动平滑回退 `httpx`。
- **标准化实验资产**：**19 个原子实验（10 大类）+ 7 套场景配方 + 5 个 `init-spec` 预设 + 24 个 Profile（另加零压测 `env_probe`）**：
  - **KV 缓存与前缀复用**：冷热对拍、0%/50%/85% 共享率矩阵、Zipf 访问、工作集驱逐抖动、RAG 70% 共享问答
  - **长程编码 Agent**：多轮递增上下文（含 `tool_pause_ms` 停顿）、共享代码库树形分支、投机解码 diff 阶梯
  - **深度推理与稳定性**：长 CoT 非对称负载、开环泊松 3× 突发、嵌套 JSON Schema 约束解码、5 分钟至 **24h 无人值守漂移浸泡**
  - **确定性回放与质量门禁**：OTel GenAI JSONL `conversation_replay`、重尾回放、P/D 混合干扰、工具调用门禁、TP 探针、Parity 与 5 维智力评测

外部适配器默认离线运行（强制 Hugging Face 离线环境变量），支持本地 `tokenizer_path` / `dataset_path`，严防测试期间意外联网。

### 3. 自动推理拓扑发现与变更治理

- **只读全栈探针**：Node Agent 采集硬件互连/NUMA、K8s 容器与监听进程，按 PID 聚合多端口单进程，自动识别 **SGLang / vLLM / MindIE** 的 `TP / PP / DP / EP` 并行策略、PD 分离角色、KV 传输后端、bootstrap 端口与模型端点。
- **指纹驱动零抖动同步**：按稳定排序字段计算 SHA-256 `topology_fingerprint`（忽略易变时间戳），控制面规范化 loopback 地址为节点注册 IP，避免无意义 revision 抖动。
- **Union-Find 全局图**：自动拼接跨节点 `InferenceClusterTopology`，持久化不可变 revision 与有界变更事件，在 A/B 对比前即发现角色漂移或服务重启。

### 4. 全栈实时可观测性与六项安全门禁

- **独立 `telemetry.db`（SQLite WAL + `auto_vacuum=INCREMENTAL`）**：存储实时快照、原始序列、`1m / 15m` 自动降采样、`run_progress_samples` 与带冷却去重的 `observability_events`。
- **单卡矩阵与脱敏指纹**：实时暴露加速卡 HBM/算力与卡间不均衡、NIC 错误/丢包、引擎 KV/token 指标以及脱敏后的推理进程命令行指纹。
- **双模式 15s 滑动窗口**：无论 `remote` 还是 `local_agent`，均实时记录 `win_rps` / `win_tps` / `win_ttft_p95_ms` / `win_tpot_p95_ms` / `in_flight`，并支持 `--pad-sec` 扩展基线与冷却窗口。

| 门禁指标 | 单次运行阈值 | S1 A/B（候选 vs 基线）追加要求 |
|---|---|---|
| `error_count` / `retracted_delta` / `ttft_gt_120s_count` | 均为 `0` | 均为 `0` |
| `hbm_peak_pct` | `≤ 92%`（**`≥ 95%` 实时自动中止**） | `≤ 92%` |
| `ram_peak_pct` | `≤ 85%` | — |
| `ttft_p95_ms` / `tpot_p95_ms` | `tpot_p95_ms ≤ 45 ms` | `ttft_p95 ≤ 0.85× 基线`；`tpot_p95 ≤ 1.15× 基线` 且 `≤ 45 ms` |

### 5. 全功能离线分析、脱敏离线待分析包副本导出与不可变证据仓

- **本机即分析，副本可独立导出**：平台本身内置完整分析与证据仓能力，同时支持导出脱敏离线待分析包副本（`handback_v2` / `inferbench.export.v1`），可交由他人或独立工作站离线分析。解包时原始字节仅入 `quarantine/`（禁止被修订或台账引用），经白名单解析与密钥扫描后的对象按 SHA-256 写入 `vault/` 与 SQLite WAL 证据仓。
- **四大离线分析引擎**：
  - `S0Auditor`：核查 `iommu=pt`、`cgroup`、`lspci_acs` 与脱敏 `env_comm`；二进制 GiB 反推 KV `B/token/rank`；启动脚本 AST 审计；生成 S1 `2×TP4 vs 1×TP8` 对照方案。
  - `IntelSandboxScorer`（v2.1）：`general` / `agentic` / `multineedle` / `parity`（`max_logprob_diff <= 0.05`）与隔离 `python -I -B -c` 超时沙箱 `coding` 五维判分。
  - `TPQualityTriageEngine`：将 TP4 质量退化自动归因至 `H1–H6` 根因假设。
  - `ReportRenderer`：一次渲染 Markdown、结构化 JSON 与离线 HTML 闭环评分卡。
- **有界不可变发布**：修订封存后不可覆盖（变更须携带 `supersedes_summary_sha256`）；`publication export` 生成上限 **16 KiB**、无本地路径、带 CAS 幂等语义的 `tuning-evidence-publication/v2` 摘要，绝不直写外部周报数据库。

### 6. 双架构气隙交付与零摩擦运维

- **自解压 `.run` 统一安装器**：`inferbench build-kit --arch multi --emit-run` 产出 `x86_64`（Hygon BW1100）与 `aarch64`（Ascend 910B3）双架构离线包与 SHA-256 自校验主安装器，内嵌便携 Python 运行时（目标机免 pip / 免外网）。
- **macOS ARM64 离线分析包**：GitHub Release 额外附带 `inferbench-analysis-macos-arm64-<date>.tar.gz`，内嵌 Apple Silicon Python 运行时、分析依赖、`bin/inferbench`、Skills 与 `deploy/k8s/` 仿真脚本。macOS 侧仅做离线分析和本机 K8s 仿真宿主（真实 Control Plane / Agent 跑在 Linux arm64 容器中），不提供原生 macOS 控制面、launchd/systemd 或 `.run` 安装器。
- **环境自适应托管**：支持 `--mode all|control|agent` 与 `--service-manager auto|systemd|process|none`，容器或受限环境自动切换纯进程托管，支持非 root 自定义根目录（`--install-root "$HOME/inferbench"`）。
- **原子升级与 60s 回滚**：部署至 `releases/<timestamp>_<pid>` 并原子切换 `current` 软链，升级后 60s 健康检查失败自动回退旧版本；SQLite 状态持久隔离不丢失。
- **SSH 批量纳管（UI/CLI 双轨）**：安装包发现上传（≤ 512 MiB）、SSH 预检、root 自动安装 / 非 root 返回 `sudo` 手工命令；密码仅经环境变量、权限 `600` 文件或 stdin 传递，通过临时 `SSH_ASKPASS` 使用，零落盘零回显。

## 系统架构

<p align="center">
  <img src="docs/assets/architecture.svg" alt="InferBench Full-Capability Architecture and Offline Bundle Export" width="100%" />
</p>

代码严格遵循 **Clean Architecture 四层架构**，依赖方向单向向内（由 `tests/inferbench/test_clean_architecture_boundaries.py` 静态守护）：

- `inferbench/domain/` — 纯领域模型、状态机、策略阈值、拓扑与计算器（零框架、零 I/O）
- `inferbench/ports/` — 结构化协议接口（storage / transport / collector / loadgen / runner / analysis / export）
- `inferbench/application/` — 用例编排（舰队、规划、原子目录、拓扑服务、可观测服务、离线分析）
- `inferbench/adapters/` — SQLite WAL、Hygon/Ascend 采集器、四引擎发压、导出、Vault/证据仓、分析、打包、v2 发布桥
- `inferbench/interfaces/` — `inferbench` CLI、Control Plane API（HTTP/SSE）、Node Agent API、6 视图 Web UI 与工具契约

## Agent-First Skills 体系

<p align="center">
  <img src="docs/assets/agent-skills-map.svg" alt="InferBench 1+7 Agent Skills Ecosystem" width="100%" />
</p>

`.agents/skills/` 提供 **1 个主控编排 + 7 个正交专业技能**（全部 8 个技能均随发行包统一分发），均采用 `SKILL.md` + `agents/openai.yaml` + `references/` 渐进披露结构：

| Skill | 职责域 | 核心职责 |
|---|---|---|
| `inferbench-operator` | 主控编排 | 主控编排：跨技能路由、两阶段人工确认、`run-e2e` 无人值守闭环与异步导出 |
| `inferbench-init` | Day-0 初始化 | 全环境全安装包 Day-0：`.run`（`all`/`control`/`agent`）、offline kit `tar.gz`、wheel/sdist、源码、非 root/容器/K8s、macOS 分析包、`dsh-client.env`、`inferbench-service`、`doctor --strict` |
| `inferbench-fleet` | 舰队与租约 | 节点舰队与租约：包上传、SSH 部署、自举命令、心跳/时钟治理、预检与删节点 |
| `inferbench-loadgen` | 发压与配方 | 双模 × 四引擎路由：24 Profile / 19 原子 / 7 配方 / 5 预设选型与离线输入边界 |
| `inferbench-observability` | 可观测性 | 全栈可观测性：集群总览、单卡矩阵、多分辨率历史遥测、15s 滑窗曲线、采样器控制 |
| `inferbench-topology` | 拓扑发现 | 自动推理拓扑图：全局 Union-Find 集群图、节点拓扑刷新、并行/PD 解析与变更审计 |
| `inferbench-qa` | 质量门禁 | 构建与质量门禁：`ruff`、43 组离线单测、`build-kit --emit-run`、`ErrorEnvelope` 分诊与 K8s 仿真 |
| `inferbench-analysis` | 离线分析 | 证据仓与离线分析：`quarantine/` / `vault/`、不可变修订、S0/5D/TP4 分析与 v2 摘要发布 |

`inferbench/interfaces/dsh_skills/tool_contract.json` 定义 **38 个 Control Plane 工具**（32 `tools` + 6 `node_deploy_tools`），全部绑定 `cli_subcommand` 与 `skill`；由 `tests/inferbench/test_agent_skills_sync.py` 强制校验与路由源码、`build_parser()` 子命令 100% 同步。详见 [Agent Skills 体系总览](docs/architecture/inference-optimization/inferbench-agent-skills.md)。

### 发行包与适用环境（按场景选包）

| 包 | 平台 / 架构 | 用途 |
|---|---|---|
| `inferbench-installer-<arch>-<date>.run` | Linux `x86_64` / `aarch64` | **Linux 首选主安装器**：`--mode all`（单机开箱）/ `control` / `agent`；自动适配 systemd 与 process 托管 |
| `inferbench-control-*.run` / `inferbench-agent-*.run` | Linux `x86_64` / `aarch64` | 兼容单角色入口：仅控制面 / 仅算力节点 |
| `inferbench-offline-kit-<arch>-<date>.tar.gz` | Linux `x86_64` / `aarch64` | 气隙全功能离线包：便携 Python、工具链、全部 8 个 Skills、完整离线分析与证据仓 |
| `inferbench-<version>-py3-none-any.whl` / sdist | 任意 Python >=3.12 | Python 集成 / CI / 自定义镜像；extras：`control` / `agent` / `analysis` / `dev`；不携带运行时、工具链与 Skills 目录 |
| `inferbench-analysis-macos-arm64-<date>.tar.gz` | Apple Silicon macOS `arm64` | **仅**离线分析、证据仓与 Docker Desktop 本机 K8s 仿真宿主；不含原生控制面、`.run` 或 launchd/systemd |
| `SHA256SUMS` | 全平台 | 全部 Release 资产完整性校验 |

完整「环境 × 包 × 角色 × 初始化命令 × 验收 × 回滚」矩阵见 [`.agents/skills/inferbench-init/references/installation-scenario-matrix.md`](.agents/skills/inferbench-init/references/installation-scenario-matrix.md)。

## 3 分钟快速上手

### 方式 A：生产 / 气隙开箱即用（`.run` 安装器）

```bash
# 1) 校验载荷完整性
bash inferbench-installer-x86_64-<date>.run --verify-only

# 2) 一键安装控制面 + 本机 Agent（自动适配 systemd 或纯进程托管）
sudo bash inferbench-installer-x86_64-<date>.run --mode all

# 3) 六项就绪门禁体检（全部 PASS 即就绪）
inferbench doctor --strict
inferbench api health
inferbench api nodes
```

> 非 root 用户可附加 `--install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810`；完整参数见 [部署文档](docs/deployment.md) 与 `inferbench-init` 技能。

> 其他场景：气隙手工铺包用 `inferbench-offline-kit-<arch>-<date>.tar.gz`；容器/无 systemd 追加 `--service-manager process`；Python 集成用 wheel/sdist；Apple Silicon macOS 仅使用 `inferbench-analysis-macos-arm64-<date>.tar.gz` 做离线分析与本机 K8s 仿真。逐包平台/用途与初始化命令见上表与安装场景矩阵。

### 方式 B：本地 Loopback 开发体验

```bash
git clone https://github.com/hrygo/inferbench.git && cd inferbench
python3 -m venv .venv && source .venv/bin/activate
python3 -m pip install -e ".[dev]"   # 可按需仅装 .[control] / .[agent] / .[analysis]

# 终端 1：启动控制面
export INFERBENCH_CLUSTER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
export INFERBENCH_CONTROL_URL="http://127.0.0.1:8800"
inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800

# 终端 2：启动节点代理（自动注册并上报心跳、遥测与拓扑）
inferbench serve-agent --node-id demo-node --vendor hygon \
  --control-url "$INFERBENCH_CONTROL_URL" --host-ip 127.0.0.1 --port 8810 \
  --work-dir ./var/agent --host 127.0.0.1

# 终端 3：脱离 UI 完成 体检 → 拓扑 → 规划 → 人工确认 → 闭环导出
inferbench doctor
inferbench api topology-global
inferbench api compose --recipe quick_onboarding_check --node-id demo-node --model <MODEL_ID> --engine auto
# 核对阶段矩阵与 warnings 并经人工确认后执行：
inferbench api run-e2e --experiment-id <EXP_ID> --expected-version 1 \
  --idempotency-key run-001 --preflight-node demo-node \
  --output-dir ./var/handback --total-timeout 90
```

在本机或任意接收副本的工作站上消费脱敏离线待分析包副本：

```bash
inferbench analyze --archive ./var/handback/handback_v2_<id>.tar.gz --output-dir ./var/report
inferbench warehouse migrate --db ./var/inferbench_warehouse.db
inferbench warehouse ingest --db ./var/inferbench_warehouse.db \
  --archive ./var/handback/handback_v2_<id>.tar.gz --work-dir ./var/tmp/extract \
  --batch-id <BATCH_ID> --campaign-id <CAMPAIGN_ID> --week-code <YYYY-Www> --resource-id <RESOURCE_ID>
inferbench publication export --db ./var/inferbench_warehouse.db \
  --revision <REVISION_ID> --producer-instance-id <INSTANCE_ID> \
  --resource-id <RESOURCE_ID> --stage <STAGE> --week-code <YYYY-Www> \
  --out ./publication.json --dry-run
```

Apple Silicon macOS 工作站可直接从 GitHub Release 下载 `inferbench-analysis-macos-arm64-<date>.tar.gz`，解压后以 `./bin/inferbench` 运行同一套 `analyze` / `warehouse` / `publication export` 命令，无需宿主 Python、pip 或联网；详见[部署文档](docs/deployment.md)。该包不安装原生控制面服务，也不含 `.run` 安装器；本机 Docker Desktop Kubernetes 仅作为 `deploy/k8s/` 仿真宿主。

## 安全与合规模型

- **确定性与并发安全**：Control Plane 使用 SQLite WAL 与单调 `resource_version` 乐观锁；已完成的 run 与已封存的证据修订均不可变。
- **最小权限与恒定时间鉴权**：Node Agent 仅暴露白名单路由，不提供通用 Shell；受保护端点强制校验 `X-Cluster-Token`（恒定时间比对）与 `X-Protocol-Version`。
- **SSH 凭据零明文 argv**：`ssh-test` / `deploy-agent` 刻意不提供明文 `--ssh-password` 参数，仅从环境变量、`--ssh-password-file` 或 stdin 读取，经临时 `SSH_ASKPASS` 使用，不落库不入日志。
- **不落原始正文**：逐请求追踪严禁记录 prompt / response 正文（`FORBIDDEN_TRACE_BODY_KEYS`）；导出前执行密钥扫描，发现未脱敏内容且 `auto_redact=false` 直接拒导。
- **全功能自洽与副本导出**：`OfflineKitBuilder` 统一打入控制面、代理、离线分析、证据仓与全部 8 个技能；导出给他人或外部工作站的始终是脱敏离线待分析包副本（`handback_v2`）。
- **配置仅存本地**：仓库只含占位值 `.env.example`，`.env*` 已被忽略。漏洞报告请见 [SECURITY.md](SECURITY.md)。

## 参考速查

<details>
<summary><b>完整 24 个内置 Profile、7 套场景配方与 5 个预设</b></summary>

- **24 个内置 Profile**（另加零压测 `env_probe`）：`smoke`、`ab`、`prefix_cold_warm`、`prefix_ratio_matrix`、`prefix_cache_zipf`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`、`coding_long_horizon`、`coding_branching_tree`、`spec_decode_code_edit`、`long_context`、`prefill_decode_interference`、`heavy_tail_replay`、`conversation_replay`、`poisson_burst_arrival`、`reasoning_cot_asymmetric`、`tool_call_gate`、`structured_json_constrained`、`tp_quality_probe`、`parity`、`intel`、`embedding_rerank`、`soak`、`soak_endurance`。
- **7 套场景配方**：`quick_onboarding_check`、`coding_agent_full_suite`、`speculative_rollout_gate`、`long_ctx_chunked_tuning`、`production_goodput_sizing`、`reasoning_model_eval`、`soak_24h_unattended`。
- **5 个 `init-spec` 预设**：`ab`、`s1_acceptance`、`intel`、`tp_quality_probe`、`long_context`。

</details>

<details>
<summary><b>常用环境变量配置参考</b></summary>

优先级：显式 CLI 参数 → 进程环境变量 → env 文件（默认 `/etc/inferbench/dsh-client.env`）。

| 变量 | 说明 |
|---|---|
| `INFERBENCH_CONTROL_URL` | Control Plane 基础 URL（如 `http://127.0.0.1:8800`） |
| `INFERBENCH_CLUSTER_TOKEN` | 集群共享 Token（Control Plane / Node Agent / CLI 一致） |
| `INFERBENCH_ENV_FILE` | 覆盖默认客户端 env 文件路径 |
| `INFERBENCH_CONTROL_PORT` / `INFERBENCH_AGENT_PORT` | 监听端口（默认 `8800` / `8810`，兼容 `tcp://host:port`） |
| `INFERBENCH_NODE_ID` / `INFERBENCH_VENDOR` / `INFERBENCH_HOST_IP` | Node Agent 身份、`hygon`/`ascend` 与通告 IP |
| `INFERBENCH_STATE_DIR` / `INFERBENCH_AGENT_WORK_DIR` | 控制面状态库与节点代理工作目录 |
| `INFERBENCH_AGENT_PACKAGES_DIR` | SSH 部署扫描 Agent 安装包的首选目录 |
| `INFERBENCH_SSH_PASSWORD` | `ssh-test` / `deploy-agent` 密码来源（严禁明文 argv） |
| `INFERBENCH_TOOLCHAIN_ROOT` / `INFERBENCH_TOOLCHAIN_PYTHON` | 外部压测工具链路径 |
| `INFERBENCH_SKILLS_DIR` | 安装器配置的技能目录路径 |
| `INFERBENCH_LEDGER_TOKEN` | 可选：`publication export --portal-url` Bearer Token |

</details>

<details>
<summary><b>CLI 与 `inferbench api` 命令速查</b></summary>

| 命令 | 作用 |
|---|---|
| `inferbench serve-control` / `serve-agent` | 启动控制面或算力节点代理 |
| `inferbench doctor [--strict]` | 6 项开箱就绪体检（`--strict` 时 WARN 也非零退出） |
| `inferbench init-spec` / `atoms` / `compose` | 预设、19 个原子实验与 7 套配方本地操作 |
| `inferbench api <action>` | 在线控制面全量 38 工具 CLI（节点、SSH 部署、编排执行、可观测、拓扑、异步导出） |
| `inferbench analyze` / `compare` | 脱敏离线待分析包副本分析与 S1 六门禁 A/B 对比 |
| `inferbench warehouse ...` / `publication export` / `evidence verify` | 证据仓、Vault 校验、不可变修订与 v2 摘要发布 |
| `inferbench build-kit [--emit-run]` / `toolchain status` | 双架构气隙包 / 自解压 `.run` 构建与外部引擎探测 |
| `inferbench build-analysis-bundle` | 构建 Apple Silicon macOS ARM64 离线分析包（仅分析 + K8s 仿真宿主，不含原生控制面） |

</details>

## 目录结构

```text
inferbench/        独立 Python 发行包（Clean Architecture 四层）
  domain/          纯领域模型、策略阈值、拓扑、协议与计算器
  ports/           结构性 Protocol 抽象
  application/     规划 / 编排 / 舰队 / 拓扑 / 可观测 / 分析用例与原子实验目录
  adapters/        采集器、四引擎与 24 Profile、SQLite WAL、Vault/证据仓、分析、打包、发布桥
  interfaces/      CLI、Control API、Agent API、6 视图 Web UI、tool_contract.json
deploy/            统一安装器、systemd 模板、inferbench-service 与 deploy/k8s/ 本地仿真脚本
docs/              架构、部署、Agent Skills 总览与 SVG 视觉资产
tests/inferbench/  43 组离线单测与架构边界 / Agent-First 契约同步门禁
.agents/skills/    1 + 7 个 Agent Skills（含 agents/openai.yaml 与 references/）
AGENTS.md          AI Agent 工作约定、技能路由、安全红线与验收命令
```

## 开发与测试

```bash
python3 -m pip install -e ".[dev]"
ruff check .
pytest -q
bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh \
  deploy/inferbench-service.sh deploy/k8s/verify-k8s.sh \
  deploy/k8s/verify-installer-k8s.sh deploy/k8s/run-1221-ab-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
```

## 文档导航

- [AGENTS.md](AGENTS.md) — AI Agent 工作约定、技能路由、安全红线与同步矩阵
- [架构与领域不变量](docs/architecture.md)
- [部署、`.run` 离线包与环境配置](docs/deployment.md)
- [Agent Skills 体系总览（1+7 / 38 工具）](docs/architecture/inference-optimization/inferbench-agent-skills.md)
- [inferbench/EGM.md](inferbench/EGM.md) — 包级接口、不变量与副作用约定
- [deploy/EGM.md](deploy/EGM.md) — 安装器与本地 K8s 仿真约定
- [CHANGELOG.md](CHANGELOG.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)

## License

MIT © InferBench contributors. 详见 [LICENSE](LICENSE)。
