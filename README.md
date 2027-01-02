<div align="center">

<img src="docs/assets/hero-banner.svg" alt="InferBench — Agent-First Distributed LLM Inference Benchmarking Platform" width="100%" />

<br />

<h3>面向分布式大模型推理的自动化压测编排 · 拓扑观测 · 离线评测平台</h3>

<p>
  <strong>不止于跑一次压测</strong>——将多节点发压、多臂 A/B/N 对照、自动拓扑发现、全栈硬件遥测、防降智质量评测与内网断网交付收拢为统一平台。<br />
  同一套能力同时提供 <strong>8 视图 Web 控制台</strong>、<strong>CLI</strong> 与 <strong>11 个 Agent Skills（119 个工具接口）</strong>，让工程师与 AI Agent 都能安全、可复现地完成推理调优闭环。
</p>

[![CI](https://github.com/hrygo/inferbench/actions/workflows/ci.yml/badge.svg)](https://github.com/hrygo/inferbench/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-1D4ED8.svg)](https://www.python.org/)
[![Agent-First: 11 Skills](https://img.shields.io/badge/Agent--First-11%20Skills%20%C2%B7%20119%20Tools-0284C7.svg)](docs/architecture/inference-optimization/inferbench-agent-skills.md)
[![Air-Gap: x86_64 | aarch64](https://img.shields.io/badge/Air--Gap-.tar.gz%20%7C%20x86__64%20%26%20aarch64-059669.svg)](docs/deployment.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-334155.svg)](LICENSE)

[为什么选择](#为什么选择-inferbench) · [核心能力](#核心能力一览) · [支持矩阵](#生态与环境支持矩阵) · [快速启用](#快速启用按角色-3-分钟上手) · [系统架构](#系统架构与-agent-skills) · [安全防线](#安全与合规防线) · [文档导航](#文档导航)

</div>

## 为什么选择 InferBench

大模型推理调优真正的难点，从来不是“写脚本发几百条请求”，而是**在异构算力、多推理框架、多版本参数之间安全复现，精准定位性能与质量瓶颈，并在内网断网环境中稳定交付与演进**。InferBench 用工程化闭环取代脆弱的一次性脚本：

| 维度 | 传统压测脚本 | InferBench |
|---|---|---|
| **交互与自动化** | 手工命令、脚本与面板口径分裂 | **8 视图 Web 控制台 + CLI + 11 个 Agent Skills（119 个工具接口）** 100% 能力对齐，支持任意远程 AI Agent 零本地 CLI 接入 |
| **生产安全护栏** | 易误打线上服务、多人并发互踩 | **两阶段人工确认**（乐观锁 + 幂等键）+ 规划共享/执行独占租约看门狗 + **HBM ≥ 95% 实时熔断** |
| **真实负载与对照** | 短 Prompt 闭环压测失真、手工拼表 | **双模 × 四引擎**，内置 **25 个 Profile**、**27 个原子实验**、**9 套场景配方**，原生支持**多臂 A/B/N Study** 与真实多轮对话回放 |
| **拓扑与实时观测** | 依赖人工表格与节点命名猜测 | 自动识别 **SGLang / vLLM / MindIE** 并行策略（TP/PP/DP/EP）与 PD 角色，**15s 滑窗实时监控** + 单卡遥测矩阵 |
| **质量防降智与合规** | 仅看吞吐、日志散落且易泄漏原文 | 脱敏统一离线镜像（`inferbench.mirror.v2`，兼容旧 `handback_v2`）+ 隔离证据仓 + **统一 500 题智能评测与 TP4 质量根因分诊** |
| **内网离线交付与运维** | 依赖外网装包、异构节点难升级 | `x86_64` / `aarch64` 双平台**统一 installer** 自动预置双架构完整 Agent；支持**一行零参数原地升级**、**60s 自动回滚**与**免 SSH 批量 Agent OTA** |

## 核心能力一览

### 1. 双模四引擎压测与场景化编排
- **双模 × 四引擎统一归一化**：支持 `remote`（远程发压）与 `local_agent`（节点近端发压），无缝调度 `httpx`、`evalscope`、`sglang_bench`、`vllm_bench`，统一归一化输出 TTFT / TPOT 分位、单流 `single_stream_tps`（含 `intensity="single_stream"` 一键 `c=1` 基线与编码/基准 `concurrency_steps` 扫描）、Goodput、吞吐、retracted 增量与 HBM/RAM 峰值。
- **开箱即用的实验资产库**：内置 **25 个 Profile**（另加零压测 `env_probe` 与 `cache_cleanup`，100% MECE 一一映射）、**27 个原子实验**（11 大类）、**9 套场景配方** 与 5 个预设模板。
- **拓扑感知路由**：自动结合发现的 DP/EP/PD 拓扑执行 DP-rank / session / shard 路由，并在分析报告中输出路由倾斜告警。

### 2. 多臂 A/B/N 对照实验（Study）
- **科学对照全流程**：支持 `two_arm_ab`、`multi_arm_matrix`、`ofat_orthogonal`、`multi_track_tournament` 四类实验范式，覆盖声明式规格校验、服务绑定 Gate-0 Preflight、`StudyScheduler` 自动调度与 `live_reprobe` 免手抄切臂门禁。
- **可追溯的采纳决策**：内置三态可比性检查与豁免记录、3 级 Bootstrap CI 记分卡、Ghost Pareto Overlay 对比视图、Finals 决赛复核、隔离离线镜像只读 Study 报告，以及两阶段幂等采纳（`seal → publish`）与一键回滚。

### 3. 自动拓扑发现与全栈硬件观测
- **告别“看节点名猜配置”**：宿主机与 K8s 环境下自动采集硬件互连/NUMA、容器与多端口 PID 聚合，解析 SGLang / vLLM / MindIE 的并行策略、KV 传输后端与 PD 角色，并以 Union-Find 拼接全局推理集群拓扑与不可变变更记录。
- **异构算力全栈遥测**：原生支持海光 DCU（Hygon）、昇腾（Ascend 910B3）与 NVIDIA GPU 单卡显存/利用率/传感器、NIC 丢包与引擎 `/metrics` 指标，配合 `raw`/`1m`/`15m` 降采样、15s 滑窗曲线与冷却去重告警。

### 4. Agent-First 协同与 8 生产视图 + `#offline` 离线工作台
- **零前端构建 Web 控制台**：开箱即提供 **总览**、**单次压测**、**A/B/N 对照**、**实验记录**、**算力节点**、**推理服务**、**集群拓扑**、**实时动态** 8 大生产视图及集中式 `#offline` 离线工作台。
- **任意 AI Agent 零安装接入**：Control Plane 通过 `/v1/agent/manifest`、`/v1/agent/agents-md`、`/v1/agent/skills/{name}` 与 `/v1/agent/bundle` 直接分发技能与契约。Claude Code、Codex、Cursor 或自研 Agent 只需控制面地址与个人 `INFERBENCH_TOKEN`，即可脱离 UI 完成从拓扑巡检到导出分析的全链路操作。

### 5. 防降智离线评测与可信证据仓
- **隔离入库与不可变修订**：`inferbench.mirror.v2` 脱敏离线镜像（兼容旧 `handback_v2`）先入 `quarantine/` 隔离区，经白名单解析与密钥扫描后写入内容寻址 `vault/` 与 SQLite WAL Warehouse，支持不可变修订与 `≤ 16 KiB` 结构化摘要发布。
- **性能 + 质量双维度验收**：内置 S0 环境审计、S1 六门禁 A/B 对比、**统一 500 题 8 维度智能评测**（含隔离隐藏代码测试）以及 **TP4 H1–H6 质量退化根因分诊**，确保“提速不降智”。

### 6. 面向内网生产的离线交付与免 SSH OTA
- **全平台自包含离线包**：`x86_64` 与 `aarch64` 统一 installer 均内置便携 Python 运行时、全部依赖、压测工具链、11 个 Agent Skills 及**另一架构完整独立 Agent**；不依赖宿主机 Python、pip 或外网。
- **零参数原地升级与 60s 自动回滚**：控制面升级前自动检查在途任务与磁盘空间，停服后静态快照 SQLite 与配置，60s 版本看门狗验证失败自动回滚。
- **免 SSH 批量 Agent OTA**：在线节点支持金丝雀先行、受控并发滚动、CAS 租约排空与失败熔断，无需逐台 SSH 登录即可完成全集群 Agent 升级。

## 生态与环境支持矩阵

| 类别 | 支持范围 |
|---|---|
| **算力硬件** | 海光 DCU（Hygon）、昇腾 NPU（Ascend 910B3）、NVIDIA GPU |
| **推理框架发现** | SGLang、vLLM、MindIE（自动解析 TP/PP/DP/EP 与 PD 分离拓扑） |
| **发压引擎** | `httpx`（内置异步 SSE，基于 `httpx2`）、`evalscope`、`sglang_bench`、`vllm_bench` |
| **部署架构与形态** | Linux `x86_64` / `aarch64`（systemd / 纯进程托管 / 非 root / 容器 / K8s）；Apple Silicon macOS（离线分析 + Docker Desktop K8s 仿真宿主） |
| **Python 包形态** | 单一发行包（Python 3.12+，核心零强制依赖），按需安装 `[control]` / `[agent]` / `[analysis]` / `[dev]` |

## 快速启用：按角色 3 分钟上手

### 角色 A：集群管理员 — 生产 / 内网离线一键部署（推荐）

从 GitHub Releases 下载与控制机架构匹配的统一安装包 `inferbench-installer-<arch>-<version>-<date>.tar.gz` 与 `SHA256SUMS`。安装后控制面会自动预置 `x86_64` 与 `aarch64` 两个完整 Agent 包，可直接纳管异构算力节点：

```bash
# 1. 校验并解压统一安装包（含完整运行时、工具链、11 个 Skills 与双架构 Agent 种子）
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf inferbench-installer-<arch>-<version>-<date>.tar.gz

# 2. 一键安装控制面 + 本机 Agent（自动适配 systemd 或纯进程托管）
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all

# 3. 六项就绪门禁体检（全部 PASS 即就绪）
inferbench doctor --strict
```

> 非 root 用户追加 `--install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810` 即可在用户目录运行。

**常用运维动作（扩容 / 升级 / 批量 OTA）**：

```bash
# 远程纳管异构算力节点（自动按目标架构选用预置 Agent 包，零明文密码；控制面 HTTP API）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: human" \
  -H "Content-Type: application/json" --data-binary @deploy_agent.json \
  "$INFERBENCH_CONTROL_URL/v1/nodes/deploy-agent"

# 控制面一行零参数原地升级（自动继承端口/Token/配置，失败 60s 自动回滚）
tar -xzf inferbench-installer-<arch>-<new-version>-<date>.tar.gz deploy/install-inferbench.sh
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<new-version>-<date>.tar.gz

# 全集群 Agent 免 SSH 批量 OTA（先查看漂移计划，再金丝雀滚动升级）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-plan"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: human" \
  -H "Idempotency-Key: ota-$(date +%s)" -H "Content-Type: application/json" \
  -d '{"all_outdated":true,"canary_first":true,"max_concurrency":2}' \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts"
```

### 角色 B：算法工程师 & AI Agent 用户 — 30 秒零安装接入

当团队已部署好 Control Plane，你只需要管理员提供的 **控制面地址** 与你的 **个人 Token（`INFERBENCH_TOKEN`）**：

- **方式 1：浏览器直接用 Web 控制台**
  访问 `http://<control-host>:8800`，输入个人 Token 即可进入 8 视图控制台，查看实时拓扑、创建单次压测或多臂 A/B/N Study 并实时追踪曲线。
- **方式 2：让你的 AI Agent 接管全流程（零本地 CLI）**
  将管理员分发的 `inferbench-agent-skills.zip`（或直接从控制面拉取）解压到工作目录，AI Agent（Claude Code / Codex / Cursor 等）即可自动加载全部 11 个技能与运行红线：

```bash
export INFERBENCH_CONTROL_URL="http://<control-host>:8800"
export INFERBENCH_TOKEN="<your-personal-token>"

# 拉取并安装运行时 AGENTS.md 与全部 11 个 Agent Skills
curl -fsSL -H "X-Cluster-Token: $INFERBENCH_TOKEN" \
  -o inferbench-agent-skills.zip "$INFERBENCH_CONTROL_URL/v1/agent/bundle"
mkdir -p .agents/skills \
  && unzip -qo inferbench-agent-skills.zip -d .agents/skills \
  && mv -f .agents/skills/AGENTS.md ./AGENTS.md

# 验证身份与集群连通性
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/me"
```

### 角色 C：开发者本地体验 & 离线分析工作站

```bash
git clone https://github.com/hrygo/inferbench.git && cd inferbench
python3 -m venv .venv && source .venv/bin/activate
python3 -m pip install -e ".[dev]"

# 终端 1：启动控制面
export INFERBENCH_CLUSTER_TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
export INFERBENCH_CONTROL_URL="http://127.0.0.1:8800"
inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800

# 终端 2：启动节点代理（自动注册并上报心跳、遥测与拓扑）
inferbench serve-agent --node-id demo-node --vendor hygon \
  --control-url "$INFERBENCH_CONTROL_URL" --host-ip 127.0.0.1 --port 8810 \
  --work-dir ./var/agent --host 127.0.0.1

# 终端 3：体检 → 拓扑发现 → 组合规划 → 确认执行（控制面 HTTP API；完整 schema 见 tool_contract.json）
inferbench doctor
curl -fsS -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" "$INFERBENCH_CONTROL_URL/v1/topology/global"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" -H "X-Actor: human" \
  -H "Content-Type: application/json" \
  -d '{"recipe_id":"quick_onboarding_check","node_id":"demo-node","model":"<MODEL_ID>","engine":"auto","create_draft":true}' \
  "$INFERBENCH_CONTROL_URL/v1/experiments/compose"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" -H "X-Actor: human" \
  -H "If-Match: 1" -H "Idempotency-Key: run-001" \
  "$INFERBENCH_CONTROL_URL/v1/experiments/<EXP_ID>/confirm"
```

> **Apple Silicon macOS 工作站**与 **本地 Kubernetes 8 节点仿真**（`deploy/k8s/verify-k8s.sh`）及离线分析命令（`analyze` / `warehouse` / `publication export`），详见 [部署与配置文档](docs/deployment.md)。

## 系统架构与 Agent Skills

InferBench 采用严格单向依赖的 **Clean Architecture 四层架构**（`domain` / `ports` / `application` / `adapters` / `interfaces`，由静态边界测试守护），将在线控制面、执行面与离线证据仓清晰解耦：

<p align="center">
  <img src="docs/assets/architecture.svg" alt="InferBench Full-Capability Architecture and Offline Bundle Export" width="100%" />
</p>

所有控制面能力均通过统一的 `tool_contract.json`（119 个工具）映射到 **1 个主控编排 Skill + 10 个正交专业 Skill**，与 8 视图 Web 控制台 100% 并行：

<p align="center">
  <img src="docs/assets/agent-skills-map.svg" alt="InferBench 1+10 Agent Skills Ecosystem" width="100%" />
</p>

详见 [架构与领域不变量](docs/architecture.md) 与 [Agent Skills 体系总览（1+10 / 119 工具）](docs/architecture/inference-optimization/inferbench-agent-skills.md)。

## 安全与合规防线

- **轻量多人协作与权限隔离**：控制面区分管理员集群 Token（`INFERBENCH_CLUSTER_TOKEN`）与使用者个人 Token（`INFERBENCH_TOKEN`），自动归属实验创建人、规划占用与执行租约；规划阶段共享可见，执行阶段原子独占全部目标节点，避免多人并发互踩。SSE 事件流采用 120s 短期票据交换，Token 不进入 URL 或访问日志。
- **凭据与数据零泄漏**：SSH 密码严禁通过命令行明文参数传递、不写入磁盘或日志；逐请求追踪强制禁用原始 prompt / response 正文落盘（`FORBIDDEN_TRACE_BODY_KEYS`）；分析包导出前自动执行密钥扫描，发现未脱敏凭据即拒绝导出。
- **生产级执行保护**：所有压测计划须经两阶段人工确认（`If-Match` + `Idempotency-Key` + `X-Actor`）；运行期间显存占用达 **95%** 实时熔断并回收子进程组；已归档实验结果与证据仓修订不可篡改。

安全边界详情与漏洞披露渠道见 [SECURITY.md](SECURITY.md)。

## 文档导航

| 文档 | 内容 |
|---|---|
| [部署与配置](docs/deployment.md) | 发行包选择、离线部署、多人 Token、原地升级与回滚、批量 Agent OTA、macOS 分析包与本地 K8s 仿真 |
| [架构设计](docs/architecture.md) | Clean Architecture 分层、状态机、租约、遥测存储、拓扑发现、安全门禁与离线证据仓 |
| [Agent Skills 总览](docs/architecture/inference-optimization/inferbench-agent-skills.md) | 1+10 技能职责边界、119 个工具契约、远程 Agent HTTP 接入与 Web UI 并行对照 |
| [内网模型智力测试基线](docs/architecture/inference-optimization/intel-baseline.md) | 统一 500 题智能题库、评测协议与分维度基线结果 |
| [海光 BW1100 (144GB) 2026 模型选型与实测调研台](docs/architecture/inference-optimization/bw1100-144gb-2026-model-selection.html) | 20 款单机 1–8 卡开源模型适配图鉴、多维对比台及本机实测压测与调优调研台账（单文件离线 HTML） |
| [Qwen4-35B-A3B 海光 BW1100 (8×144GB) 最佳投产方案与离线套件](docs/architecture/inference-optimization/0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md) | 锁定 DTK 26.10 vLLM 0.33+/0.36 + SlimQuant W8A8 + 多模态常驻 + 双半机 4×(TP2+EP2) + PLE 驻显存 + ReplaySSM 完整方案及 [配套离线部署/Study 工程包](docs/architecture/inference-optimization/specs/0101-qwen4-35b-a3b-bw1100-tp2ep2/README.md) |
| [DeepSeek-V4-Flash & V4.1-Flash 海光 BW1100 (8×144GB) 最佳投产总纲与双独立方案](docs/architecture/inference-optimization/0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) | 1 总纲 + 2 独立方案：双模型代际对比与分池总纲，含独立 [V4-Flash (0731) 方案 (`0102a`)](docs/architecture/inference-optimization/0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) 与 [V4.1-Flash (1214) 方案 (`0102b`)](docs/architecture/inference-optimization/0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md) |
| [贡献指南](CONTRIBUTING.md) | 本地开发环境、代码规范、静态边界与测试门禁、提交流程 |
| [安全政策](SECURITY.md) | 安全边界说明与负责任漏洞披露流程 |
| [变更日志](CHANGELOG.md) | 版本演进与发布记录 |
| [Agent 工作约定](AGENTS.md) | 仓库级 AI Agent 路由、安全红线与标准验收命令 |

## 参与贡献与许可

欢迎提交 Issue、Feature Request 或 Pull Request！在提交前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md) 并运行仓库标准检查（`ruff check .` 与 `pytest -q`）。

本项目基于 [MIT License](LICENSE) 开源。
