# ErrorEnvelope 分诊矩阵、安全门禁与发行终检

## 1. `ErrorEnvelope` 三层分诊矩阵

统一格式：`{"layer", "code", "message", "retryable", "hint", "trace_id"}`

| `layer` | 典型情形 | `retryable` | 处置动作 |
|---|---|---|---|
| `control_plane` | `OptimisticLockError`（409）、`LeaseConflictError`（409）、参数校验失败（400） | `false` | 重新 `GET` 最新 `resource_version` 或等待租约释放；严禁盲目重放 |
| `node_agent` | 代理超时、驱动 CLI 超时、Token/协议不匹配（401）、看门狗回收 | 瞬时超时 `true`；鉴权/协议 `false` | 核对 `X-Cluster-Token`、`X-Protocol-Version` 与节点 `GET /v1/health` |
| `target_llm` | `HTTP_5xx`、SSE 断流、`HBM >= 95%`、`retracted_delta > 0`、`error_rate > 10%` | 偶发网络 `true`；红线熔断 `false` | 红线触发自动 `ABORT` 并释放租约，交人工核查显存/并发/启动参数 |

阶段运行中被平台主动停止时保留真实中止原因，而非子进程 stderr 原文：红线/retracted 熔断记为 `LIVE_SAFETY_GATE_TRIPPED`，用户中止记 `ABORTED_BY_ACTOR`，租约丢失记 `LEASE_RENEWAL_FAILED`，其他主动停止记 `STAGE_STOPPED`（均 `retryable=false`，原始报错摘要见 `hint`）。仅当未发生平台主动停止且外部进程自行非零退出时才记为 `STAGE_EXECUTION_ERROR`；负返回码会在 message 中标注信号名（如 `SIGTERM`）及是否请求过平台停止。

## 2. 六项安全门禁与 S1 拓扑 A/B 判胜

| 门禁 | 阈值 |
|---|---|
| `error_count` | `== 0` |
| `retracted_delta` | `== 0` |
| `ttft_gt_120s_count` | `== 0`（`TTFT_HARD_TIMEOUT_MS = 120000`） |
| `hbm_peak_pct` | `<= 92%`（实时红线 `95%` 自动中止） |
| `ram_peak_pct` | `<= 85%` |
| `tpot_p95_ms` | `<= 45 ms` |

S1 拓扑 A/B 除通过前 4 项基础门禁外，还要求：`ttft_p95_ms <= 0.85 × baseline` 且 `tpot_p95_ms <= 1.15 × baseline` 且 `<= 45 ms`。

## 3. 离线发行包终检清单

1. 重算 `SHA256SUMS`，逐个执行 `tar -tzf inferbench-*.tar.gz >/dev/null` 验证归档可读；全部规范发行资产（默认 8 个，启用 macOS 后 9 个）的平台、用途见 [release-assets-and-verification.md](release-assets-and-verification.md)。
2. 解包 `tar.gz` 核对 `kit_manifest.json.files`、双架构清单一致性、`self_contained=true` 与 `external_tools_ready=true`。
3. 确认包内包含全部 11 个技能（含 `inferbench-analysis`）以及完整离线分析、证据仓与发布导出模块。
4. 在干净 Linux 容器中解压 canonical installer 后执行 `deploy/install-inferbench.sh --kit-tar <archive> --mode all` → 先验证自动 pre-seed 的两架构完整 Agent 被 `GET /v1/nodes/agent-packages?arch=x86_64|aarch64` 同时列出（无需 upload）→ `inferbench doctor --strict`（6/6 PASS）→ `POST /v1/nodes/deploy-agent`（传节点可达的 `control_url`）逐个按目标架构自动选包安装远程 Agent → 每台节点 `doctor --strict` 与 `GET /v1/nodes` 全部 `online`；统一复现入口为 `.github/scripts/verify_installer_docker.sh` 与 `deploy/verify-cross-arch-agent.sh`（真实双向 x86_64↔aarch64）。
