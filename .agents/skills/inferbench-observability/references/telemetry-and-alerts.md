# 遥测查询参数、告警事件与诊断决策树

## 1. 查询参数速查

| HTTP 端点 | 参数 | 取值 / 约束 |
|---|---|---|
| `GET /v1/nodes/{node_id}/telemetry` | `window` | `15m` / `1h` / `6h` / `24h` / `7d` / `30d`（另支持精确区间 `since_ts_ns` / `until_ts_ns`） |
| `GET /v1/nodes/{node_id}/telemetry` | `granularity` | `auto` / `raw` / `1m` / `15m` |
| `GET /v1/nodes/{node_id}/telemetry` | `limit` | `10..1000`（默认 `240`） |
| `GET /v1/runs/{run_id}/telemetry` | `pad_sec` | `0..3600`（基线/冷却扩展秒数） |
| `GET /v1/runs/{run_id}/telemetry` | `include_progress` | `false` 仅拉取硬件遥测，省略滑动窗口发压曲线 |
| `GET /v1/runs/{run_id}/telemetry` | `stage_seq` | 可选，只看指定阶段 |
| `GET /v1/observability/events` | `severity` | `info` / `warn` / `critical`（支持按 `node_id` / `run_id` / `experiment_id` 过滤） |
| `POST /v1/nodes/{node_id}/telemetry/sampler/start` | `interval_sec` / `metrics_urls` | JSON body：`0.2..60.0` 秒；可选字符串数组 `metrics_urls` |

## 2. 告警与阈值诊断树

| 现象 | 优先排查端点 | 常见根因与动作 |
|---|---|---|
| `hbm_peak_pct >= 92%` / `95%` 熔断 | `/v1/nodes/{id}/observability` + `/v1/runs/{run_id}/telemetry` | 并发过高、`--mem-fraction-static` 过大或长上下文触发 KV 驻留峰值；降并发或调整 KV/上下文预算 |
| `retracted_delta > 0` | `/v1/runs/{run_id}/telemetry` + `/v1/nodes/{id}/processes` | KV 缓存不足导致请求抢占驱逐；检查前缀共享率、并发度与 `--max-running-requests` |
| 卡间算力/显存严重不均衡 | `/v1/nodes/{id}/observability`（`cards` 矩阵） | TP/EP 分片异常、残留孤儿进程或 PD 混部热点 |
| 节点无新采样点 | `/v1/nodes/{id}/observability`（`sampler_status`） | 采样器被停或 `/metrics` 端点变更；调用 `sampler/start` 恢复并核对 `listening_ports`（含拓扑发现的容器内引擎指标端点） |
| `collector_status=error` / `collector_degraded` | `/v1/nodes/{id}/observability`（`collector_status` / `collector_error`）+ `/v1/nodes/{id}/telemetry` | Hygon 常见根因是 Agent 进程 `PATH` 缺少驱动目录（现场常见 `/usr/local/hyhal/bin/hy-smi`，也有 `/opt/hyhal/bin`、`/opt/dtk/bin`），旧版裸调 `hy-smi` 会报 `[Errno 2] No such file or directory: 'hy-smi'`；升级到显式解析 `hy-smi` 的 Agent（`INFERBENCH_HY_SMI_BIN` → `PATH` → `/usr/local/hyhal/bin` 等），或把 `INFERBENCH_HY_SMI_BIN=/usr/local/hyhal/bin/hy-smi` 写入 `/etc/inferbench/agent.env` 后 `inferbench-service agent restart`。验收：`collector_status=ok` 且 `hbm_peak_pct` / `card_util_*` 有值、`sampler_status.running=true`；历史 error 样本与旧告警不会自动抹除 |
| L3 为空（`engines[]`/`models[]`/`service_count=0`）但容器清单有推理 Pod | `/v1/nodes/{id}/topology` + `/v1/nodes/{id}/processes` | 宿主机安装的 Agent 不依赖 in-cluster API：通过 `crictl inspect`/`docker inspect` 的 PID 读取 `/proc/<pid>/net/tcp` 监听端口与 `/proc/<pid>/net/fib_trie` Pod IP，服务端口仅在容器 netns 时用容器 netns 内 HTTP 探测（`/v1/models`、`/health`、`/metrics`）。旧版 Agent 无此逻辑需升级重装；新版以 root 运行（默认 systemd 服务）并保证 `crictl` 在 `PATH` 中即可 |
| `win_ttft_p95_ms` 周期性尖峰 | `/v1/runs/{run_id}/telemetry` + `/v1/observability/events` | 突发 Prefill 干扰 Decode 或 Radix/APC 缓存抖动，结合 `$inferbench-loadgen` 做 P/D 或驱逐复现 |

> **告警口径**：`kv_cache_eviction_thrash` 等预期驱逐实验的 `retracted_delta` 默认仅作观测，不触发实时熔断或 FAIL（显式策略覆盖时以实验详情为准）；`card_imbalance`（`card_util_imbalance_pct >= 25`）仅在阶段证明角色对称、节点同构且处于有效负载期时触发，PD/disaggregated 混部、异构、局部设备作用域、空闲节点和仅心跳样本需查看 `cards` 矩阵人工判断。
>
> **统一阈值语义（后端告警与 Web UI `IB_THRESHOLDS` 对齐）**：HBM 预警 `85%` / 告警 `92%`（实时熔断线 `95%`）；主机 RAM 预警 `85%` / 告警 `95%`；KV Cache 预警 `80%` / 排队告警 `92%` / 原始告警 `95%`；加速卡温度预警 `80°C` / 告警 `88°C`；时钟偏差预警 `50ms` / 告警 `100ms`；心跳陈旧预警 `45s` / 离线告警 `90s`；推理排队预警 `1` / 告警 `16`。存在基线或静态预留上下文时按动态压力归因判定，缺失预留上下文时回退到原始占用率并保留预警/告警色；宿主节点健康状态同步传导至推理服务与集群拓扑（含离线冻结视图）。
>
> **Hygon 全量采集链路**：Agent 后台采样器每 5s 调用 `hy-smi`（实际路径多为 `/usr/local/hyhal/bin/hy-smi`），采集 8 卡 HBM/利用率/温度/功耗与主机 CPU/内存/网络指标并经 Agent `/v1/telemetry` 上报；控制面每 15s 轮询写入 `telemetry.db` 的 `node_telemetry_raw` / `node_runtime_snapshot` / `node_telemetry_rollup`。只有 `collector_status=ok` 且 `hbm_peak_pct` / `card_util_*` 有值，才算探针真正采到卡指标。
>
> **容器内引擎发现（L3/L4）**：控制面节点/裸机安装的 Agent 也可从头采集：`crictl`/`docker` 枚举运行中容器 → 容器 PID → `/proc/<pid>/net/tcp` 取 netns 监听端口、`/proc/<pid>/net/fib_trie` 取 Pod IP → 识别 vLLM/SGLang 等引擎并探测 `/v1/models`、`/health`、`/metrics`。引擎指标端点 URL 写入拓扑快照，后台采样器自动纳入 `/metrics` 抓取；端点记录归属服务 PID 后，Agent 先在容器 netns 内抓 `/metrics`、失败再回退宿主 HTTP（需 Linux root/CAP_SYS_ADMIN），使 `engine_kv_cache_usage_pct`、`engine_running_requests`、`engine_queue_depth` 等字段有值。
