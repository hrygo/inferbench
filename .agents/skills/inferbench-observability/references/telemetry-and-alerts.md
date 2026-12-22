# 遥测查询参数、告警事件与诊断决策树

## 1. 查询参数速查

| 接口 | 参数 | 取值 / 约束 |
|---|---|---|
| `node-telemetry` | `--window` | `15m` / `1h` / `6h` / `24h` / `7d` / `30d` |
| `node-telemetry` | `--granularity` | `auto` / `raw` / `1m` / `15m` |
| `node-telemetry` | `--limit` | `10..1000`（默认 `240`） |
| `run-telemetry` | `--pad-sec` | `0..3600`（基线/冷却扩展秒数） |
| `run-telemetry` | `--no-progress` | 仅拉取硬件遥测，省略滑动窗口发压曲线 |
| `run-telemetry` | `--stage-seq` | 可选，只看指定阶段 |
| `obs-events` | `--severity` | `info` / `warn` / `critical`（支持按 `node_id` / `run_id` / `experiment_id` 过滤） |
| `sampler-start` | `--interval-sec` | `0.2..60.0` 秒；可选多个 `--metrics-url` |

## 2. 告警与阈值诊断树

| 现象 | 优先排查命令 | 常见根因与动作 |
|---|---|---|
| `hbm_peak_pct >= 92%` / `95%` 熔断 | `node-obs` + `run-telemetry` | 并发过高、`--mem-fraction-static` 过大或长上下文触发 KV 驻留峰值；降并发或调整 KV/上下文预算 |
| `retracted_delta > 0` | `run-telemetry` + `node-processes` | KV 缓存不足导致请求抢占驱逐；检查前缀共享率、并发度与 `--max-running-requests` |
| 卡间算力/显存严重不均衡 | `node-obs`（`cards` 矩阵） | TP/EP 分片异常、残留孤儿进程或 PD 混部热点 |
| 节点无新采样点 | `node-obs`（`sampler_status`） | 采样器被停或 `/metrics` 端点变更；用 `sampler-start` 恢复并核对 `listening_ports` |
| `win_ttft_p95_ms` 周期性尖峰 | `run-telemetry` + `obs-events` | 突发 Prefill 干扰 Decode 或 Radix/APC 缓存抖动，结合 `$inferbench-loadgen` 做 P/D 或驱逐复现 |
