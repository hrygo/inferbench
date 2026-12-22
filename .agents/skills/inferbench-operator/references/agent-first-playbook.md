# Agent-First 无 UI 端到端剧本与 Web UI 并行对照

## 1. Web UI 6 视图 ↔ Agent Skills & CLI 100% 并行矩阵

| Web UI 视图 | 主责 Skills | 等价 `inferbench api` 命令 |
|---|---|---|
| 概览（`overview`） | `inferbench-operator` / `inferbench-observability` / `inferbench-init` | `health`、`obs-overview`、`nodes`、`experiments`、`obs-events` |
| 编排（`compose`） | `inferbench-loadgen` / `inferbench-operator` | `atoms`、`models`、`compose`、`plan`（另配 `inferbench init-spec`） |
| 运行（`runs`） | `inferbench-operator` / `inferbench-observability` / `inferbench-qa` | `experiments`、`get-experiment`、`confirm`、`abort`、`run`、`run-telemetry`、`job`、`wait`、`run-e2e`、`export`、`get-export`、`download-export` |
| 节点（`nodes`） | `inferbench-fleet` / `inferbench-observability` / `inferbench-init` | `nodes`、`register-node`、`models`、`preflight`、`bootstrap`、`agent-packages`、`upload-agent-package`、`ssh-test`、`deploy-agent`、`deploy-status`、`delete-node`、`node-obs`、`node-telemetry`、`node-processes`、`sampler-start`、`sampler-stop` |
| 拓扑（`topology`） | `inferbench-topology` | `topology-global`、`topology-changes`、`topology-refresh-all`、`node-topology`、`node-topology-refresh` |
| 活动（`activity`） | `inferbench-observability` / `inferbench-topology` / `inferbench-qa` | `obs-events`、`topology-changes`、`job` |

## 2. 全链路无 UI 剧本（Day-0 → 压测 → 离线分析与归档）

### 剧本 A：新集群冷启动到首轮验收

1. **Day-0 初始化**（`inferbench-init`）：`sudo bash inferbench-installer-<arch>-<date>.run --mode all` → `inferbench doctor --strict`（6/6 PASS）。
2. **远程算力节点入网**（`inferbench-fleet`）：`inferbench api agent-packages` → 按需 `upload-agent-package` → 设置 `INFERBENCH_SSH_PASSWORD` → `inferbench api ssh-test` → `inferbench api deploy-agent --wait`。
3. **拓扑与健康确认**（`inferbench-topology` + `inferbench-observability`）：`inferbench api topology-refresh-all` → `inferbench api topology-global` → `inferbench api obs-overview`。
4. **编排与人工确认**（`inferbench-loadgen` + `inferbench-operator`）：`inferbench api compose --recipe quick_onboarding_check --node-id <id> --model <m> --engine auto` → 展示矩阵等待人工确认。
5. **执行与导出**（`inferbench-operator`）：`inferbench api run-e2e --experiment-id <exp> --expected-version 1 --idempotency-key run-001 --preflight-node <id> --output-dir var/handback --total-timeout 90`。
6. **离线入库与发布**（`inferbench-analysis`，本机或导出副本独立执行）：`inferbench analyze` → `warehouse ingest` → `warehouse analyze` → `warehouse publish` → `publication export --dry-run`。

### 剧本 B：线上异常排障（只读无侵入）

1. `inferbench api obs-events --severity critical --limit 50`
2. `inferbench api node-obs --node-id <id>` 与 `inferbench api node-telemetry --node-id <id> --window 1h`
3. `inferbench api node-processes --node-id <id>` 核对脱敏运行参数
4. `inferbench api topology-changes --node-id <id> --limit 20` 核对服务是否发生重启或角色漂移
5. 如涉及正在进行的压测：`inferbench api run-telemetry --run-id <run_id> --pad-sec 60`，必要时由人工决定是否 `abort`。

### 剧本 C：长时任务网关安全续接

当 `run-e2e` 在 `--total-timeout 90` 到期时返回 JSON 含 `"status": "in_progress"` 与 `"resume_cmd"`，直接复制执行 `resume_cmd` 即可继续轮询至终态并自动触发异步导出与下载。禁止重新调用 `confirm`。
