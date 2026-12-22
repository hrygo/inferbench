# 1222 · DeepSeek-V4-Flash 线上 AB 双版本、多组正交对照与 AI 网关方案

> **适用日期**：2026-12-22 ｜ **模型**：`deepseek-v4-flash`（FP8-w8a8，`ctx=262144`）｜ **引擎**：SGLang `0.5.18` · `fp8_e4m3` KV · 海光 BW1100（4 卡/实例）
> **线上拓扑**：`A（纯 TP4 + DSpark b=2）` 与 `B（调优 DP4+EP4 + DSpark b=3）` 双版本并行在服。原版 `DP4+EP4 + b=5` 已退役，仅作为附录历史基线留存。
> **配套校验工具**：[gate0_and_preflight_1222.py](file://gate0_and_preflight_1222.py)（Gate-0 线协议探测、`/get_server_info` 指纹断言、`POST /flush_cache` 校验）

---

## 一、系统架构与分层职责

```mermaid
flowchart TB
  subgraph APP["Agent Harness 层"]
    H1["透传跨轮稳定 session_id<br/>保持 system prompt 前缀顺序稳定<br/>不感知 dp_size，不注入 routed_dp_rank"]
  end

  subgraph GW["AI 网关层"]
    G1["1. 安全白名单：仅透传 /v1/*<br/>2. 实例黏性：同一 session_id 锁定单一上游<br/>3. 仅对 B 上游注入 routed_dp_rank（按 Gate-0 确认协议）<br/>4. 熔断回退：DPRoutingUnavailable 剥离重试 + 功能开关"]
  end

  subgraph A["在服 A 版本（主力 · 纯 TP4）"]
    A1["dp=1 · ep=1 · DSpark b=2<br/>chunk=8192 · mrr=16 · mem=0.85<br/>共享单一 KV 缓存池"]
  end

  subgraph B["在服 B 版本（并行 · 调优 DP4+EP4）"]
    B1["dp=4 · ep=4 · DSpark b=3<br/>chunk=4096/rank · mrr=32 · mem=0.85<br/>4 路独立 KV 缓存池，依赖网关 routed_dp_rank"]
  end

  H1 --> G1
  G1 -->|主流量 / 延迟敏感| A1
  G1 -->|并行流量 / 亲和验证| B1
```

---

## 二、公共不变量与多组正交对照方案

> **本轮调整目的**：在锁定公共不变量与零混淆测量的前提下，压低 A 版本热解码尾延迟至 `≤ 50 ms`、验证 `lpm` 调度与无投机质量金标准，并在 AI 网关层实测并落地 B 版本的 `routed_dp_rank` 亲和路由，以支撑线上 AB 双版本最终收敛。

### 2.1 公共不变量与臂间隔离规程

- **全臂锁定公共不变量**：`kv_cache_dtype=fp8_e4m3`、`page_size=256`、`mem_fraction_static=0.85`、`cuda_graph_max_bs_decode=64`、`enable_mixed_chunk=False`、`chat_template=None`、`context_length=262144`、`dist_timeout=1800`、`watchdog_timeout=600`。
- **臂间隔离规程**：同一 4 卡宿主机独占串行执行；臂间执行 Pod `Recreate`、30 s 冷却并校验残留显存 `< 1%`；每臂开跑前调用 `gate0_and_preflight_1222.py assert-arm` 逐字段断言 `/get_server_info`，任意参数不匹配立即中止；每个冷启动阶段前调用 `flush-cache` 校验 `sglang:kv_evictable_tokens == 0`。

### 2.2 Gate-0：`routed_dp_rank` 线协议前置探测（20 秒）

在 B 实例上执行 `python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py gate0 --url http://<B_POD_IP>:8000`，依次探测两种注入方式（每次探测前执行 `POST /flush_cache`，连发 2 次相同 `>16K` 前缀请求，`max_tokens=16, temperature=0`）：
- **Mode A**：请求 JSON 顶层 `"routed_dp_rank": 0`；
- **Mode B**：HTTP Header `x-data-parallel-rank: 0`。

以 `call#2` 的 `usage.prompt_tokens_details.cached_tokens` 显著命中且无 `400 / 409 / 503` 为生效判据，锁定生效协议供 `B0 / B1` 与 AI 网关统一使用。若两种方式均不生效，直接跳过 `B0`，仅保留 `B1` 验证无投机 `DP4+EP4`。

### 2.3 Wave 1：正交核心矩阵（5 全量臂 + 1 轻量质量锚）

```mermaid
flowchart LR
  G0["Gate-0 (20s)<br/>探测 B 端 routed_dp_rank 线协议"] --> W1["Wave 1 (~3.5h)<br/>A0/A1/A2/B0/B1 全量 + A3 轻量锚<br/>assert-arm 指纹断言 + /flush_cache"]
  W1 --> DEC{"Wave 1 因果裁决"}
  DEC -->|"A1 4096 仍在 50-60ms"| W2A1["Wave 2 · A-Best<br/>合体最优项 + 探 chunk=2048"]
  DEC -->|"A1 ≤45ms & 无质量退化"| W2A2["Wave 2 · A-Best<br/>合体最优项 + 探 TP4 b=3 / mrr=24"]
  DEC -->|"B0/B1 亲和后具备竞争力"| W2B["Wave 2 · B-Best<br/>DP4+EP4 b=2 + mrr=24 + 最优策略"]
  DEC -->|"B0/B1 仍全面落后"| SKIP["淘汰 B 路线"]
  W2A1 & W2A2 & W2B --> S4["终胜臂独跑 S4<br/>30m Soak + 180K 摸顶 → rev2 入库"]
```

| 臂编号 | 执行模式 | 拓扑 | `DSpark` | `chunk/rank` | `mrr` | `schedule_policy` | `routed_dp_rank` | 本轮标识与严格单变量因果目标 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **A0** | 全量 | 纯 `TP4` | `b=2` | `8192` | `16` | `fcfs` | 无 | 共同基准锚（当前在服 A 配置） |
| **A1** | 全量 | 纯 `TP4` | `b=2` | **`4096`** | `16` | `fcfs` | 无 | **`[本轮调整]`** vs `A0`：验证 `chunk 8192→4096` 对热 `TPOT/ITL P95` 与单路冷 `TTFT` 的影响 |
| **A2** | 全量 | 纯 `TP4` | `b=2` | `8192` | `16` | **`lpm`** | 无 | **`[本轮调整]`** vs `A0`：在超卖队列 `S3 (C=24)` 下验证 `lpm` 前缀复用收益与短请求公平性 |
| **A3** | 轻量 | 纯 `TP4` | **`OFF`** | `8192` | `16` | `fcfs` | 无 | **`[本轮调整]`** vs `A0`：无投机质量与确定性金标准（仅跑 `Q1` 全量 + `S1/S2` 单轮） |
| **B0** | 全量* | `DP4+EP4` | `b=3` | `4096` | `32` | `fcfs` | **Gate-0 协议** | **`[本轮调整]`** vs `A0` 与历史无亲和 B：量化启用真实 `routed_dp_rank` 后的 B 性能上限 |
| **B1** | 全量 | `DP4+EP4` | **`OFF`** | `4096` | `32` | `fcfs` | **Gate-0 协议** | **`[本轮调整]`** vs `B0`：验证 `DP-Attn` 无投机配置消除 4-Rank 偏斜后的高并发 Goodput |

*\*若 Gate-0 判定当前镜像不支持任何 `routed_dp_rank` 线协议，跳过 `B0`，仅执行 `B1`。*

### 2.4 Wave 2：条件触发决胜分支

| 触发条件 | Wave 2 执行臂 | 验证目标 |
| :--- | :--- | :--- |
| `A1 (chunk=4096)` 热 `ITL/TPOT P95` 位于 `50–60 ms` | `A-Best` 对照 `chunk=2048` vs `4096` | 确认是否需继续下探分块以达 `≤ 50 ms` |
| `A1 (chunk=4096)` 热 `ITL/TPOT P95 ≤ 45 ms` 且 `A0` 质量无退化 | `A-Best` 合体 Wave 1 正收益项，单点探测 `TP4 + b=3` 或 `mrr=24` | 评估单 Rank 更高投机步长/并发甜点与 `Parity-Burst` 稳定性 |
| `B0` 或 `B1` 启用亲和后热解码接近达标或高并发显著领先 | `B-Best`：`DP4+EP4 + b=2 + mrr=24 +` 最优 `policy` + Gate-0 协议 | 确认 B 路线最终帕累托边界 |
| `B0 / B1` 仍全面落后于 A 路线 | 跳过 `B-Best` | 直接收敛至 `A-Best` |

Wave 2 决出的终胜臂独占执行 **`S4`（30 分钟 Soak + `180K` 极限长文）**。

---

## 三、统一对称测试负载与遥测规范

所有性能阶段（`S1 / S2a / S2b / S3`）强制 **`ignore_eos=True`** 锁死输出长度，消除自然停机波动对 `wall_tps` 与 `TPOT` 的干扰；仅 `Q1` 智力套件保持 `ignore_eos=False`。

| 套件 | 负载配置 | 核心采集指标 |
| :--- | :--- | :--- |
| **S1 · 全并发 Goodput 扫频** | `4K ctx`、`ignore_eos=True`、`max_tokens=256`、全臂统一 `C = 1, 8, 16, 24, 32`、每档前 `POST /flush_cache` | SLA 合规 Goodput（`req/s`、`tok/s`）、`ITL P50/P95`、`TPOT P50/P95`、`TTFT P50/P95` |
| **S2a · 单路冷 Prefill** | `C=1`、`POST /flush_cache`、`64K` 冷 Prompt、`max_tokens=64`、`ignore_eos=True`，重复 3 次 | 剥离并发惊群后的真实单路冷 `TTFT` |
| **S2b · 长程编码热主场景** | `64K → 105K`、`C=8`、`20` 轮、`delta=1333`、`delay=0.5s`、`ignore_eos=True`、`max_tokens=128`、固定 `session_id`（B 臂带 Gate-0 协议） | 热 `ITL P95`、热 `TPOT P50/P95`、热前缀命中率、固定长度 `wall_tps` |
| **S3 · 超卖多前缀混合干扰** | 总并发 `C=24 > mrr(16)`（B 臂可同步加测 `C=40 > mrr(32)`）：4 组不同 `32K` 前缀 × 4 路 + 8 路独立 `2K` 短请求，`ignore_eos=True` | 真实激活等待队列下的长请求命中率、短请求 `TTFT P95`（公平性/防饿死）、活跃流 `ITL P95` |
| **S4 · 长稳与极限（仅终胜臂）** | `soak_1800s_c8` + `coding_180k (C=1, 4)` | 跨时 `TTFT` 漂移、HBM 水位稳定性 |
| **Q1 · 五维智力与并发一致性** | `ignore_eos=False`；`General60` + `Agentic12` + `LCB45` + `Multi-Needle (8K/32K/65K)` + `Parity (c=1)` + `Parity-Burst (C=8, 32 samples)` | `IntelSandboxScorer v2.1` 真实判分、覆盖 `#33614` 跨卡采样缺陷、`</think>` / `U+FFFD` / 空响应 / 截断 |
| **T1 · 全程资源遥测** | 禁用 `--no-env-sample`；宿主机 `hy-smi`（HBM / GPU% / 温度，1–2 s 采样）+ 主机 RAM + `/dev/shm` + 每阶段 `/metrics` 差值 | HBM 峰值、温度降频检查、`/dev/shm` 膨胀、`num_retracted_reqs`、4-Rank `spec_accept_length` 极差 |

---

## 四、AI 网关实施规范 **`[本轮调整]`**

### 4.1 路由与会话黏性 **`[本轮调整]`**
- 将 `A`、`B` 注册为两个独立上游。
- 按 `session_id` 执行实例级黏性路由，同一会话全程锁定在同一上游实例，禁止跨 `A/B` 漂移。

### 4.2 Rank 级前缀亲和注入与熔断（仅 B 上游）**`[本轮调整]`**
- **A 上游（`dp_size=1`）**：不注入 `routed_dp_rank`。
- **B 上游（`dp_size=4`）**：按 Gate-0 确认生效的线协议（JSON 顶层 `routed_dp_rank` 或 HTTP Header `x-data-parallel-rank`）注入确定性 `crc32` 哈希取模值，并提供独立功能开关支持零重启关闭：

```python
import zlib

# 仅对 B 上游（dp_size=4）且开关开启时注入；WIRE_MODE 取自 Gate-0 探测结果
if upstream == "B" and ENABLE_ROUTED_DP_RANK and session_id:
    rank = zlib.crc32(session_id.encode("utf-8")) % 4
    if WIRE_MODE == "json_body":
        payload["routed_dp_rank"] = rank
    elif WIRE_MODE == "http_header":
        headers["x-data-parallel-rank"] = str(rank)

resp = send_to_upstream(upstream, payload, headers=headers)

# 容错熔断：后端不支持或目标 Rank 不可用时，剥离字段/头重试一次
if resp.status_code in (400, 409, 503) and "DPRoutingUnavailable" in resp.text:
    payload.pop("routed_dp_rank", None)
    headers.pop("x-data-parallel-rank", None)
    resp = send_to_upstream(upstream, payload, headers=headers)
```

- 使用 `zlib.crc32` 保证跨进程、多副本网关映射一致；禁止使用受 `PYTHONHASHSEED` 影响的内置 `hash()`。
- 绕过网关直连 B 实例 `:8000` 执行压测时，压测客户端须按 Gate-0 相同协议注入目标 Rank。

### 4.3 安全白名单 **`[本轮调整]`**
- 网关对外仅透传 `/v1/*`，屏蔽 `/metrics`、`/get_server_info`、`/hicache/*`。

### 4.4 分上游监控指标 **`[本轮调整]`**
- 按 `upstream=A / B` 独立采集：请求量、`TTFT`、`ITL P50/P95`、`TPOT P50/P95`、超时/取消数、`finish_reason`、输入/输出 Token、`prompt_cache_hit_rate`、`DPRoutingUnavailable` 重试次数。

### 4.5 前置校验与快检命令

```bash
# 1) Gate-0：探测 B 端 routed_dp_rank 线协议（json_body vs http_header）
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  gate0 --url "http://<B_POD_OR_GW_ADDR>"

# 2) Assert-Arm：开跑前校验目标实例 /get_server_info 与臂定义完全一致（例：A1 / B0）
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  assert-arm --url "http://<POD_IP>:8000" --arm A1

# 3) Flush-Cache：冷启动阶段前清空 RadixCache 并核验 kv_evictable_tokens == 0
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  flush-cache --url "http://<POD_IP>:8000"
```

---

## 五、淘汰红线、收敛判据与入库闭环

### 5.1 P0 淘汰红线与复核触发
1. `</think>` 泄漏 `> 0`、`U+FFFD > 0` 或空 `content > 0`（直接淘汰）。
2. `sglang:num_retracted_reqs > 0` 或非偶发错误率 `> 0.5%`（直接淘汰）。
3. `hy-smi` HBM 显存峰值 `> 92%`（绿区 `≤ 88%`）。
4. B 臂 4-Rank `avg_spec_accept_length` 极差 `> 0.8`。
5. `LCB45` 得分低于无投机金标准 `A3` 达 `≥ 2` 题时，**触发逐题 Diff 人工复核**，区分系统性格式/截断/乱码故障与边界推理波动。

### 5.2 P1 胜出与收敛决策
- **目标水位**：`S2b (105K C=8)` 热 `ITL/TPOT P95 ≤ 50 ms`（绿 `≤ 45 ms`）、热命中率 `≥ 85%`、`Parity c=1` 与 `Parity-Burst C=8` 稳定一致；`S3` 超卖混合场景下 `lpm` 不得使短请求 `TTFT P95` 较 `fcfs` 恶化超过 `20%`。
- **全量收敛至 `A-Best`**：`A-Best` 满足 P0+P1 且在 `C ≤ 16` 同硬件 Goodput 全面优于 `B0 / B1`。
- **保留 A/B 分流**：仅当 `B0 / B1` 同样满足 `ITL/TPOT P95 ≤ 50 ms` 且在 `C = 24–32` Goodput 领先 `A-Best` `≥ 30%`（或业务对单路冷 Prefill 强敏感）时保留双池分流。

### 5.3 B 版本按需降级阈值（未触发不调整）

| 告警条件 | 处置动作 |
| :--- | :--- |
| 4-Rank `avg_spec_accept_length` 极差 `> 0.8` | 将 `DSPARK_BLOCK_SIZE` 降至 `2` |
| 启用 `routed_dp_rank` 后热 `TPOT P95` 仍超 `50 ms` | 将 `max_running_requests` 从 `32` 下调至 `24`（`6/rank`） |
| `sglang:num_retracted_reqs` 增量 `> 0` | 显式追加 `--schedule-conservativeness 3.0`（实效 `0.9`） |
| `hy-smi` HBM 显存峰值 `> 92%` | 先将 `cuda_graph_max_bs` 从 `64` 降至 `32`，再将 `mem_fraction_static` 从 `0.85` 降至 `0.82` |

### 5.4 数据回流与入库闭环
- 实验回传包入库 **`InferBench` 证据仓**，封存新不可变修订 **`EXP-2026W52-1221AB:rev2`**（`supersedes_summary_sha256` 指向 `rev1` 摘要 `0749cb31a8a5f627c8258cc7272a454a741ff3d6ae98d2f4f7fdf7f9659317aa`）。
- 经 `tuning-evidence-publication/v2` 刷新周报 PostgreSQL `/tuning` 台账后，执行 `adopt_experiment` 完成终态配置采纳与归档。

---

## 附录 A：已核验三臂实测基线

> 原版 `REF-NODE`（`DP4+EP4 + b=5`）已退役，作为历史对照基线保留。

| 场景 | 指标 | **A 版本（纯 TP4）** | **B 版本（DP4+EP4，无亲和）** | **已退役原版（历史基线）** |
| :--- | :--- | :--- | :--- | :--- |
| 短文 `4K C=16` | `tps` / `TPOT P50` / 命中率 | `416.2` / `29.3 ms` / `98.5%` | `275.5` / `45.9 ms` / `74.0%` | `189.6` / `75.5 ms` / `26.9%` |
| 长文 `105K C=8` | 冷 `TTFT P50` | `55.8 s` | `23.7 s` | `22.0 s` |
| 长文 `105K C=8` | 热 `TPOT P50 / P95` | `18.95 / 71.62 ms` | `71.91 / 462.39 ms` | `111.70 / 882.75 ms` |
| 长文 `105K C=8` | 热前缀命中率 | `97.9%` | `90.1%` | `78.8%` |
| `General60`（`v2.1`） | 得分 / `E2E P95` | `48/60 (80.0%)` / `3.44 s` | `48/60 (80.0%)` / `4.81 s` | `47/60 (78.3%)` / `5.05 s` |
| `LCB45` / `Parity`（`v2.1`） | 实测得分 | 待补采 | 待补采 | `30/45`（`trunc=1`）/ `4/6`（`mm=2, trunc=3`） |
| 4-Rank 接受率极差 | `spec_accept_length` 极差 | 单 Rank 无极差（`2.9`） | `0.44`（黄） | `1.275–1.975`（红） |
| `num_retracted_reqs` / 泄漏 | 稳定性与内容安全 | `0` / `0` | `0` / `0` | `0` / `0` |

> **口径说明**：`A` 与 `B` 长文输入一致（`30 轮 / delta=1333 / delay=0.5s / max_tokens=256`）；已退役原版长文为 `12 轮 / delta=3200 / delay=3.0s / max_tokens=512`。短文 `4K` 三臂 `max_tokens` 均为 `512`。

## 附录 B：缓存命中与延迟根因拆解（HIT vs MISS）

| 场景 / 组别 | **HIT（命中缓存）** | **MISS（未命中缓存）** | 结论 |
| :--- | :--- | :--- | :--- |
| 已退役原版 · `105K C=8` | `n=80`｜`TPOT 116.3 / 882.8 ms` | `n=16`｜`TPOT 363.3 / 800.5 ms` | 命中缓存后热解码仍塌陷 |
| B 版本（无亲和）· `105K C=8` | `n=224`｜`TPOT 65.2 / 427.5 ms` | `n=16`｜`TPOT 23.4 / 322.2 ms` | 命中后仍慢于 A 稳态 3–6× |
| A 版本 · `105K C=8` | `n=236`｜`TPOT 19.3 / 64.3 ms` | `n=4`｜`TPOT 279.9 / 598.6 ms` | 单 KV 池稳态显著最优 |

## 附录 C：证据仓与台账索引

| 资产 / 记录 | 标识 / 位置 |
| :--- | :--- |
| **`InferBench` 证据仓** | [inferbench_warehouse.db](file://../../../var/inferbench_warehouse.db)（`EXP-2026W52-1221AB:rev1`） |
| **入库前 DB 备份** | [inferbench_warehouse_20261222_pre_1221ab.db](file://../../../var/backups/inferbench_warehouse_20261222_pre_1221ab.db) |
| **v2 发布文档** | [tuning-evidence-publication-v2-EXP-2026W52-1221AB-rev1.json](file://../../../var/handback/tuning-evidence-publication-v2-EXP-2026W52-1221AB-rev1.json)（`sha256: 0749cb31...`） |
| **PostgreSQL `/tuning` 台账** | `EXP-2026W52-1221AB`（`status=verified_pass`、`technical_gate=CONDITIONAL`、`summary_revision=1`） |
| **实测审计报告** | [1221_three_arm_final_delivery_report_20261222.md](./1221_three_arm_final_delivery_report_20261222.md) |
