# 网关配合事项：DeepSeek-V4-Flash A/B 上游路由

> **用途**：给 AI 网关团队的精简对接说明 ｜ **日期**：2026-12-22

---

## 一、为什么要做（原因）

目前线上有两个后端上游：**A** 和 **B**。
- **A 上游**：内部只有 **1 份共享缓存**，不用管内部路由，正常转发即可。
- **B 上游**：内部有 **4 份独立缓存**（编号 `0, 1, 2, 3`）。如果同一个用户对话的多次请求被随机打到不同编号上，**缓存就永远命中不了，响应会明显变慢**。

所以需要网关帮一个忙：**同一个会话固定打到同一台上游，并且打到 B 时固定带同一个编号（0–3）**。

业务方和客户端**不需要改代码**，继续传原来的 `session_id` 就行。

```mermaid
flowchart LR
  U["客户端请求<br/>(带 session_id)"] --> W["白名单校验<br/>只放行 /v1/*"]
  W --> S["会话粘性<br/>同一 session_id 锁定同一上游"]

  S -->|"A 上游 (dp_size = 1)"| A["直接转发<br/>1 份共享缓存"]
  S -->|"B 上游 (dp_size = 4)"| R["计算编号<br/>crc32(session_id) % 4<br/>带上编号 0~3"]

  R --> B["B 上游<br/>4 份独立缓存<br/>(0 / 1 / 2 / 3)"]
  B -.->|"若报 DPRoutingUnavailable"| F["去掉编号<br/>自动重试一次"]
  F -.-> B
```

---

## 二、你们需要干什么（就 4 件事）

### 第 1 件事：先测一下 B 认哪种传参方式（20 秒）

B 的后端可能认下面两种写法之一，先测一下确认用哪种：
- **写法 A（JSON 字段）**：请求体最外层加 `"routed_dp_rank": 0`
- **写法 B（HTTP 请求头）**：请求头加 `x-data-parallel-rank: 0`

直接跑下面命令（需要 Python 3，无第三方依赖）：

```bash
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py gate0 --url "http://<B后端IP>:8000"
```

看最后输出的 `recommended_wire_mode`：
- 输出 `json_body` → 用**写法 A**
- 输出 `http_header` → 用**写法 B**
- 输出 `UNSUPPORTED_SKIP_B0` → B 暂不支持，**跳过第 2 件事的加字段逻辑**，只告诉我们一声就行

---

### 第 2 件事：做好两层“粘住”转发

1. **第一层（A 和 B 都要）**：按 `session_id` 把同一个会话固定转发到**同一个上游**（不能一会儿 A 一会儿 B）。
2. **第二层（配置驱动，零特判分支）**：给每个上游配一个 `dp_size`（**A 配 `1`，B 配 `4`**），只在 `dp_size > 1` 时计算并带上编号（不要给 A 传 `1~3`，A 没有这些编号）：

```python
import zlib

# 配置项（改配置即可，出问题时把开关改成 False 不用重启）
ENABLE_ROUTED_DP_RANK = True
WIRE_MODE = "json_body"  # 按第 1 步实测结果填 "json_body" 或 "http_header"
UPSTREAM_DP_SIZE = {"A": 1, "B": 4}  # 以后某个上游改成 dp=8，只改这个数字

dp_size = UPSTREAM_DP_SIZE.get(upstream, 1)
if dp_size > 1 and ENABLE_ROUTED_DP_RANK and session_id:
    rank = zlib.crc32(session_id.encode("utf-8")) % dp_size
    if WIRE_MODE == "json_body":
        payload["routed_dp_rank"] = rank
    elif WIRE_MODE == "http_header":
        headers["x-data-parallel-rank"] = str(rank)

resp = send_to_upstream(upstream, payload, headers=headers)

# 兜底：万一后端报 DPRoutingUnavailable，去掉这个字段/请求头自动重试一次
if resp.status_code in (400, 409, 503) and "DPRoutingUnavailable" in resp.text:
    payload.pop("routed_dp_rank", None)
    headers.pop("x-data-parallel-rank", None)
    resp = send_to_upstream(upstream, payload, headers=headers)
```

> 一定要用 `zlib.crc32` 这种固定算法，**不要用 Python 自带的 `hash()`**（重启或多台网关算出来的结果会不一样）。

---

### 第 3 件事：接口白名单

对外**只放行 `/v1/*`**，不要把 `/metrics`、`/get_server_info`、`/hicache/*` 暴露出去。

---

### 第 4 件事：分 A / B 记录监控

按 `upstream=A` 和 `upstream=B` 分开统计：
- 请求量、错误/超时数
- 首字延迟、生成速度
- 缓存命中率（`usage.prompt_tokens_details.cached_tokens`）
- 上面兜底重试触发了多少次

---

## 三、怎么算改好了（验收 & 回退）

- **验收**：经网关给 B 连发 2 次相同长对话 + 同一个 `session_id`，第 2 次响应里的 `cached_tokens` 有明显命中，且没有 `400 / 409 / 503`；发给 A 的请求不带 `routed_dp_rank` / `x-data-parallel-rank`。
- **回退**：如果报错增多或没命中，把开关 `ENABLE_ROUTED_DP_RANK` 关成 `False` 即可立即恢复。
