<div align="center">

<img src="docs/assets/hero-banner.svg" alt="InferBench — Agent-First Distributed LLM Inference Benchmarking Platform" width="100%" />

<br />

**面向分布式大模型推理的自动化压测编排 · 拓扑观测 · 离线分析平台**

将控制面、节点代理、四引擎发压、自动拓扑发现、实时监控与离线分析集成在同一个 Python 安装包中（核心包无强制依赖，各运行组件按需安装；离线包已内嵌全部依赖），支持内网断网环境一键部署。

[![CI](https://github.com/hrygo/inferbench/actions/workflows/ci.yml/badge.svg)](https://github.com/hrygo/inferbench/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-1D4ED8.svg)](https://www.python.org/)
[![Agent-First: 11 Skills](https://img.shields.io/badge/Agent--First-11%20Skills%20%C2%B7%2078%20Tools-0284C7.svg)](docs/architecture/inference-optimization/inferbench-agent-skills.md)
[![Air-Gap: x86_64 | aarch64](https://img.shields.io/badge/Air--Gap-.tar.gz%20%7C%20x86__64%20%26%20aarch64-059669.svg)](docs/deployment.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-334155.svg)](LICENSE)

[核心优势](#为什么选择-inferbench) · [快速上手](#3-分钟快速上手) · [系统架构](#系统架构与-agent-skills) · [安全边界](#安全与合规) · [文档导航](#文档导航)

</div>

## 为什么选择 InferBench

大模型推理调优的难点不是“跑一次压测”，而是**在多节点、多框架、多版本之间安全复现、定位瓶颈，并在内网断网环境下稳定部署**。InferBench 用标准化流程取代一次性脚本：

| 维度 | 传统脚本 | InferBench |
|---|---|---|
| **交互与自动化** | 手工命令与界面两套口径 | **8 视图 Web 界面 + 11 个 Agent 技能（78 个工具接口）** 同步支持 |
| **生产安全** | 易误打生产、并发互踩 | **两阶段人工确认** + 独占租约看门狗 + **HBM ≥ 95% 实时熔断** |
| **场景真实性** | 短 Prompt 闭环压测失真 | **双模 × 四引擎**，内置 **24 个 Profile**、**19 个原子实验**、**7 套场景配方** |
| **拓扑与观测** | 依赖人工表格与命名猜测 | 自动识别 SGLang / vLLM / MindIE 并行策略与 PD 角色，**15s 滑窗实时监控** |
| **评估与合规** | 日志散落、易混入原文 | 脱敏离线分析包 + **不可篡改的结果记录** + 4 类离线分析（含统一 500 题智能题库与分层判分） |
| **离线交付** | 依赖外网装包、难回滚 | `x86_64` / `aarch64` 双平台**统一 installer** 各内嵌另一架构完整 Agent；Control 安装即预置全平台异构节点包，升级失败 **60s 自动回滚** |

## 3 分钟快速上手

### 方式 A：生产 / 内网离线部署（推荐）

从 Release 获取**与服务器 CPU 架构匹配**的 `inferbench-installer-<arch>-<version>-<date>.tar.gz` 统一安装包（可先用 `SHA256SUMS` 校验）。每个 installer 已内嵌另一架构的完整独立 Agent；安装后 Control 自动预置 `x86_64` 与 `aarch64` 完整 Agent 包，可直接通过 `deploy-agent` 纳管异构算力节点，无需再上传或解包重压：

```bash
# 1. 解压统一安装包（含完整运行时、统一安装器与 QUICKSTART.md）
tar -xzf inferbench-installer-<arch>-<version>-<date>.tar.gz

# 2. 一键安装控制面 + 本机 Agent（自动适配 systemd 或纯进程托管）
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all

# 3. 六项就绪门禁体检（全部 PASS 即就绪）
inferbench doctor --strict
```

非 root 用户可附加 `--install-root "$HOME/inferbench"` 自定义目录；多节点 SSH 批量纳管、环境变量与 Apple Silicon macOS 离线分析包说明见 [部署文档](docs/deployment.md)。

### 方式 B：本地开发体验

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

# 终端 3：体检 → 拓扑 → 规划 → 确认执行并导出脱敏分析包
inferbench doctor
inferbench api topology-global
inferbench api compose --recipe quick_onboarding_check --node-id demo-node --model <MODEL_ID> --engine auto
inferbench api run-e2e --experiment-id <EXP_ID> --expected-version 1 \
  --idempotency-key run-001 --preflight-node demo-node \
  --output-dir ./var/handback --total-timeout 90
```

浏览器访问 `http://127.0.0.1:8800` 输入令牌即可进入 8 视图 Web 控制台（总览 / 单次压测 / A/B/N 对照 / 实验记录 / 算力节点 / 推理服务 / 集群拓扑 / 实时动态）；离线分析、证据仓与摘要发布命令见 [部署文档](docs/deployment.md)。

## 系统架构与 Agent Skills

InferBench 采用 **Clean Architecture 分层架构**（`domain` / `application` / `adapters` / `interfaces`，通过 `ports` 接口解耦），所有能力同时开放给 Web 界面、CLI 与 AI Agent：

<p align="center">
  <img src="docs/assets/architecture.svg" alt="InferBench Full-Capability Architecture and Offline Bundle Export" width="100%" />
</p>

<p align="center">
  <img src="docs/assets/agent-skills-map.svg" alt="InferBench 1+10 Agent Skills Ecosystem" width="100%" />
</p>

详见 [架构与领域不变量](docs/architecture.md) 与 [Agent Skills 体系总览（1+10 / 78 工具）](docs/architecture/inference-optimization/inferbench-agent-skills.md)。

## 安全与合规

- **轻量多人协作**：控制面支持一个管理员集群 Token 和多个用户 Token；用户 Token 映射为显示名，所有实验与节点占用互相可见，规划阶段共享目标占用、执行阶段独占全部目标节点。Agent Skills 以 Control Plane HTTP API 为第一等传输，任意 Agent 只需 Control Plane 地址与使用者自己的 `INFERBENCH_TOKEN` 即可通过 `/v1/agent/manifest` 获取技能并执行，无需本机 CLI。SSH 密码不通过命令行明文参数传递、不写入磁盘或日志。
- **不留存原始正文**：逐请求追踪严禁记录 prompt / response 正文；导出前执行密钥扫描，检出未脱敏内容自动拒导。
- **生产防误触**：压测执行须经人工确认并持有独占租约，显存占用达 95% 时自动停止；已保存的测试记录不可篡改。

漏洞报告请见 [SECURITY.md](SECURITY.md)。

## 文档导航

| 文档 | 内容 |
|---|---|
| [部署与配置](docs/deployment.md) | 双架构统一 installer 与完整 Agent 发布包、异构节点离线纳管、环境变量、离线分析与 CLI 命令参考 |
| [架构设计](docs/architecture.md) | Clean Architecture 分层、状态机、遥测存储、拓扑发现与领域不变量 |
| [Agent Skills 总览](docs/architecture/inference-optimization/inferbench-agent-skills.md) | 1+10 技能职责、78 个工具契约与同步门禁 |
| [内网模型智力测试基线](docs/architecture/inference-optimization/intel-baseline.md) | 统一 500 题 Qwen4 基线、评测协议与分维度结果 |
| [贡献指南](CONTRIBUTING.md) | 本地开发环境、代码规范、测试与提交流程 |
| [安全政策](SECURITY.md) | 安全边界说明与漏洞披露渠道 |
| [变更日志](CHANGELOG.md) | 版本演进与发布记录 |
| [Agent 工作约定](AGENTS.md) | 仓库级 AI Agent 路由、安全红线与验收命令 |

## License

MIT © InferBench contributors. 详见 [LICENSE](LICENSE)。
