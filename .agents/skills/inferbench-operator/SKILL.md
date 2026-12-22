---
name: inferbench-operator
description: InferBench Agent-First 主控编排入口（与 Web UI 100% 并行）。在完全脱离 UI 执行多节点 LLM 推理压测规划、两阶段人工确认后无人值守闭环、任务续接、脱敏 handback 导出及跨技能路由时使用；初始化、节点部署、发压路由、实时观测、拓扑图、离线分析与质量门禁分别委托给对应专家技能。
---

# InferBench 主控编排（Agent-First 入口）

`inferbench-operator` 是 InferBench 脱离 Web UI 的统一操作入口。所有执行面动作均通过 Control Plane HTTP/CLI（`inferbench api ...`）发起；CLI 自动加载 `/etc/inferbench/dsh-client.env`（优先级：显式 CLI 参数 → 进程环境变量 → env 文件）。

## 1. 1+7 技能路由表

| 用户意图 | 路由技能 | 所属区 |
|---|---|---|
| 控制面/执行面初始化、`.run` 安装、环境配置、`doctor --strict`、服务启停与回滚 | `$inferbench-init` | Day-0 初始化 |
| 节点列表、包上传、SSH 预检、一键部署 Agent、心跳/时钟漂移、S0 预检、租约与删节点 | `$inferbench-fleet` | 舰队与租约 |
| `remote`/`local_agent` × 四引擎选型、24 Profile / 19 原子 / 7 配方 / 5 预设、离线输入边界 | `$inferbench-loadgen` | 发压与配方 |
| 集群总览、单卡矩阵、历史降采样遥测、滑动窗口曲线、脱敏进程指纹、采样器与告警事件 | `$inferbench-observability` | 可观测性 |
| 硬件互连/NUMA、K8s 与多端口 PID 服务解析、全局 Union-Find 推理拓扑与变更事件 | `$inferbench-topology` | 拓扑发现 |
| 回归门禁、`build-kit` 离线包、`ErrorEnvelope` 分诊、防黑洞等待与本地 K8s 仿真 | `$inferbench-qa` | 质量门禁 |
| `handback_v2` 解包、Vault/Warehouse 入库、S0/5D/TP4 分析与 `tuning-evidence-publication/v2` 发布 | `$inferbench-analysis` | 离线分析 |

## 2. 两阶段执行契约（无 UI 全闭环）

### 阶段一：确认前（体检 → 拓扑核验 → 组合规划）

1. **环境就绪体检**（未初始化先转 `$inferbench-init`）：
   ```bash
   inferbench doctor --strict
   inferbench api health
   inferbench api nodes
   ```
   核验目标节点 `status == "online"`、`clock_skew_ms < 100`、`capabilities.external_runners` 与 `listening_ports`。尚未纳管的节点先交 `$inferbench-fleet`（`inferbench api deploy-agent --wait` 或 `inferbench api bootstrap`）。
2. **实时拓扑与模型探活**（严禁靠静态角色假设）：
   ```bash
   inferbench api topology-global
   inferbench api models --node-id <node_id>
   ```
3. **复用优先规划**（19 个内置原子实验 / 10 大类 / 7 套场景配方 / 5 套 `init-spec` 预设）：
   ```bash
   inferbench api atoms
   inferbench api compose --recipe coding_agent_full_suite --node-id <node_id> --model <model> --engine auto
   # 或预览不落库：追加 --preview-only
   # 或使用预设模板（ab | s1_acceptance | intel | tp_quality_probe | long_context）：
   inferbench init-spec --preset s1_acceptance --node-id <node_id> --model <model> --output plan.json
   inferbench api plan --spec-json plan.json
   ```
   7 套场景配方：`quick_onboarding_check`、`coding_agent_full_suite`、`speculative_rollout_gate`、`long_ctx_chunked_tuning`、`production_goodput_sizing`、`reasoning_model_eval`、`soak_24h_unattended`。
4. **硬门禁**：向用户完整展示阶段矩阵（`node_id`、`load_mode`、`engine`、`profile`、`model`、`concurrency`、`num_requests`、预估耗时）与 `warnings`，**等待明确人工确认后再执行**。

### 阶段二：确认后（无人值守闭环 → 观测 → 异步导出）

- **交互式回合（网关安全窗口 ≤90s）**：使用 `--total-timeout 90`；若返回 `status: "in_progress"`，按输出的 `resume_cmd` 续接，无需二次确认。无人值守后台任务可设 `--total-timeout 3600`：
  ```bash
  inferbench api run-e2e \
    --experiment-id <exp_id> \
    --expected-version <ver> \
    --idempotency-key <key> \
    --preflight-node <node_id> \
    --output-dir var/handback \
    --total-timeout 90

  # 续接示例：
  inferbench api run-e2e --experiment-id <exp_id> --resume-job-id <job_id> --output-dir var/handback --total-timeout 90
  ```
- **分步控制与观测**：`confirm --wait --max-wait 90`、`wait --job-id <id> --max-wait 90`、`abort --experiment-id <id>`、`run --run-id <id>`、`run-telemetry --run-id <id> --pad-sec 60`、`export --async`、`get-export`、`download-export`。
- **离线分析交接**：可在本机直接转 `$inferbench-analysis` 分析，或导出 `var/handback/*.tar.gz` 离线原始待分析包副本交由他人独立离线分析、入库与 v2 摘要发布。

## 3. 体系级强制红线

1. **先确认后执行**：未获人工显式确认前严禁调用 `confirm` 或 `run-e2e`（携带 `If-Match` + `Idempotency-Key` + `X-Actor`）。
2. **服务器无固定角色**：角色、模型与端口一律以实时 `nodes` / `models` / `topology-global` 为准。
3. **防黑洞等待**：`wait_job` 单次硬上限 `95s`，单回合累计轮询 `<= 100s`。
4. **凭据零明文**：严禁在命令参数、日志、汇报中出现 Token、SSH 密码或私钥。
5. **写入主权单向流动**：Control Plane 是原始实验事实唯一 SSOT，离线分析与证据仓仅只读导出包并写派生结果。

## 4. 渐进披露参考

- 端到端无 UI 场景剧本与 6 视图 Web UI ↔ Agent CLI 并行对照表：[references/agent-first-playbook.md](references/agent-first-playbook.md)
- 完整架构与 38 工具映射：`docs/architecture/inference-optimization/inferbench-agent-skills.md`
