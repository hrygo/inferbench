# InferBench 原子实验工具拓扑自适应路由架构设计

> **状态**：设计方案（待评审） | **日期**：2026-12-22 | **适用仓库**：`InferBench` | **前置参考**：`docs/architecture/topology-discovery-and-logical-service-design.md`、`docs/architecture/inference-optimization/1222-gateway-routed-dp-rank-guide-2026-12-22.md` | **约束口径**：纯 UTF-8 LF，严禁写入真实主机名、内网 IP 或凭据（示例仅使用 RFC 5737 `203.0.113.0/24`、`example.invalid` 与 `127.0.0.1`）。

## 1. 背景与问题陈述

在多卡/多机 MoE 与大模型推理部署中（如 `TP4EP4DP4`、SGLang DPA `--attn-dp-size`、SGLang Router/SMG、vLLM Data Parallel Internal/Hybrid/External LB 以及 PD 分离架构），客户端请求的路由方式直接决定 Prefix Cache 命中率、多轮会话亲和性与压测吞吐的真实性。

对现有 InferBench 原子实验工具链路（`inferbench atoms` / `inferbench compose` → `PlanExperimentUseCase` → `HttpxAsyncLoadGen` / 外部 LoadGen）的源码审计表明，当前仅具备“部分半自动路由能力”，尚不能可靠地完成模型拓扑自适应匹配，存在 5 处关键断层：

1. **SGLang DPA (`--attn-dp-size`) 探测盲区**：
   - `inferbench/adapters/collectors/inference_discovery.py`（L72–88, L334–356, L720–736）的 `_FLAG_KEEP` 未收录 `--attn-dp-size` 与 `--ep`，且 `_probe_instance_endpoints` 仅探测 `/get_server_info` 并只读 `dp_size`。
   - `inferbench/adapters/loadgen/dp_routing.py`（L87–120）的 `probe_server_dp_size` 同样仅调用 `/get_server_info` 并只读 `data.get("dp_size")`。
   - 新版 SGLang 中 DPA 推荐使用 `--attn-dp-size N`（要求 `tp_size % attn_dp_size == 0`，不可与 `--dp-size > 1` 同时使用），其 `/server_info` 会将 `dp_size`（副本数=1）与 `attn_dp_size`（注意力 DP 数=N）分开上报。这导致 `TP4EP4DP4` 的 DPA 部署被误判为 `dp_size=1`，整条自动路由链路静默失效。
2. **未按推理引擎区分 DP 路由协议**：
   - `inferbench/application/planning.py`（L210–216）对所有 `TargetKind.DIRECT` 且 `svc.dp_size > 1` 的服务无条件注入 `dp_rank_mode="auto"`；`dp_routing.py`（L142–259）默认使用 `wire_mode="json_body"`（注入 `routed_dp_rank`）。
   - 该策略对 **vLLM Internal LB**（内部协调器透明均衡，不识别 SGLang 的 `routed_dp_rank`）存在协议错配风险。
3. **原子实验编排层与服务拓扑脱节**：
   - `inferbench/interfaces/cli/cmd_atoms.py` 的 `inferbench compose` 缺少 `--service-id` 入口。
   - `inferbench/application/atom_catalog.py` 的 `compose_experiment_spec` 不感知目标服务拓扑（`engine`、`target_kind`、`dp_mode`、`effective_dp_size`、`entry_urls`）。当 `engine="auto"` 选中外部压测器（如 `evalscope`、`sglang_bench`、`vllm_bench`）时，外部压测器不支持按请求动态计算 `crc32(session_key) % effective_dp_size` 注入 `routed_dp_rank`（例如 EvalScope 仅支持全局静态 `extra_headers` / `--headers`）。
4. **多进程分片执行静默丢失 DP 路由参数**：
   - `inferbench/adapters/loadgen/httpx_engine.py`（L130–152, L850–855, L1267–1271）的 `_execute_shard_worker` 在 `worker_processes > 1` 构造子进程 `StageSpec` 时，丢失了 `target_urls` 以及全部 `dp_*` / `is_gateway` / `session_id_header` 参数。
5. **无状态 Profile 缺少 `session_key` 回退**：
   - `inferbench/adapters/loadgen/profiles/` 中的 `standard.py`（`smoke`、`long_context`）、`intel.py` 与 `parity.py` 默认 `user_id=""`，而 `apply_dp_routing`（`dp_routing.py` L246）要求非空 `session_key`，导致无状态压测完全跳过 DP rank 路由。

## 2. 核心原则：拓扑 × 引擎 × 入口路由矩阵

不能将「`TP4EP4DP4`」简单硬映射为「一律注入 `routed_dp_rank`」。业界实践要求依据 **推理引擎 × DP/EP 拓扑模式 × 入口形态 × 原子实验的缓存敏感度** 共同决定客户端路由策略：

| 引擎与拓扑形态 | 入口形态 | 推荐客户端路由策略 | 原理与工程约束 |
| :--- | :--- | :--- | :--- |
| **SGLang Native DP / DPA** (`--dp-size` 或 `--attn-dp-size`) | 直连单端口 (`TargetKind.DIRECT`) | 注入 `X-Data-Parallel-Rank`（Header）或 `routed_dp_rank`（JSON Body），按 `crc32(session_key) % effective_dp_size` 计算 | SGLang 原生 DP 仅有进程内 `round_robin`/`total_requests`/`total_tokens` 调度，无前缀缓存感知；多轮/Prefix 复用实验必须由压测端显式绑定 rank |
| **SGLang + SMG / `sgl-router`** | 路由/网关端口 (`TargetKind.ROUTER` / `GATEWAY`) | 仅传 `X-Session-Id`，**不强制指定** `routed_dp_rank` | `sgl-router` 推荐使用 `cache_aware` 策略（Radix Tree + 最短队列），并通过 `AffinityConfig::session_id_header`（默认 `x-session-id`）实现粘性会话路由；客户端硬写死 rank 会破坏动态负载均衡 |
| **vLLM DP Internal LB** (`--data-parallel-size N`, 单入口) | 直连单端口 (`TargetKind.DIRECT`) | 仅传 `X-Session-Id`，**禁止注入** `routed_dp_rank` | vLLM 内部协调器负责 DP 分发与 DP Attention（配合 `--enable-expert-parallel`），不识别 SGLang 专有字段 |
| **vLLM DP Hybrid / External LB** (`--data-parallel-size-local` / 每 rank 独立进程) | 多入口 URL (`len(entry_urls) > 1`) | 客户端多 URL 一致性哈希 (`crc32_session_route`) | 各节点或各 rank 暴露独立 HTTP 端点，压测端需在 URL 层做会话粘性路由 |
| **PD 分离 (Prefill-Decode Disaggregated)** | 路由/协调入口 (`TargetKind.ROUTER` / `GATEWAY`) | 仅传 `X-Session-Id` | Prefill 与 Decode 池由路由层协调 KV 传输，客户端不应跨层硬绑定 rank |

## 3. 目标四层架构设计

```mermaid
flowchart TB
  subgraph L1["Layer 1: 拓扑发现与探测 (Discovery & Probe)"]
    D1["inference_discovery.py<br/>解析 --attn-dp-size / --ep / --data-parallel-size-local"]
    D2["双端点探测 /server_info + /get_server_info<br/>effective_dp_size = max(1, dp_size) * max(1, attn_dp_size)"]
    D3["InferenceService<br/>持久化 engine / dp_mode / effective_dp_size"]
    D1 --> D3
    D2 --> D3
  end

  subgraph L2["Layer 2: 声明式路由策略解析 (Policy Resolver)"]
    P1["dp_routing.py: resolve_routing_policy()"]
    P2["策略输出: dp_rank_mode / wire_mode / url_routing / fallback"]
    D3 --> P1 --> P2
  end

  subgraph L3["Layer 3: 拓扑感知原子编排 (Atomic Composition)"]
    A1["cmd_atoms.py: inferbench compose --service-id"]
    A2["atom_catalog.py: AtomSpec.routing_sensitivity<br/>session_affinity_required vs stateless_load"]
    A3["engine='auto' 智能选型<br/>直连 SGLang DP/DPA + 缓存敏感 -> 优先 httpx<br/>强制外部引擎 -> 输出 routing_capability_warning"]
    P2 --> A2
    A1 --> A2 --> A3
  end

  subgraph L4["Layer 4: 执行一致性与观测闭环 (Execution & Audit)"]
    E1["httpx_engine.py: _execute_shard_worker 完整透传路由参数"]
    E2["session_key 兜底: user_id -> req_id / atomic_rr"]
    E3["报告审计: dp_rank_distribution + 偏斜检测 + 并发下限告警"]
    A3 --> E1 --> E2 --> E3
  end
```

### 3.1 Layer 1：拓扑发现与探测层

涉及文件：`inferbench/adapters/collectors/inference_discovery.py`、`inferbench/adapters/loadgen/dp_routing.py`、`inferbench/domain/inference_service.py`（遵守现有架构边界与单文件 `≤ 800 LOC` 门禁，必要时将探测解析拆至独立子模块）。

1. **启动参数白名单补全**：在 `_FLAG_KEEP` 中补充 `--attn-dp-size`、`--ep`、`--data-parallel-size-local`、`--data-parallel-start-rank`、`--data-parallel-rank`、`--enable-expert-parallel`。
2. **双端点探测与有效 DP 计算**：
   - `_probe_instance_endpoints` 与 `probe_server_dp_size` 按顺序探测 `/server_info`（新版 SGLang 优先）与 `/get_server_info`（旧版兼容）。
   - 同时提取 `dp_size`、`attn_dp_size`、`tp_size`、`ep_size`、`enable_dp_attention`，并统一计算：
     ```python
     effective_dp_size = max(1, int(dp_size or 1)) * max(1, int(attn_dp_size or 1))
     ```
3. **领域模型扩展**：在 `InferenceService` 新增：
   - `engine: str = ""`（`sglang` / `vllm` / `unknown`）
   - `dp_mode: str = "none"`，枚举值：
     - `none`：单副本（`effective_dp_size == 1`）
     - `sglang_native_dp`：SGLang `--dp-size > 1`
     - `sglang_dpa`：SGLang `--attn-dp-size > 1` 或 `enable_dp_attention=True`
     - `router_managed`：前端为 `sgl-router`/SMG 或独立 AI 网关
     - `vllm_internal_lb`：vLLM 单入口 `--data-parallel-size > 1`
     - `vllm_external_lb`：vLLM Hybrid/External LB 多入口
     - `pd_disaggregated`：Prefill-Decode 分离拓扑
   - `effective_dp_size: int = 1`（保留旧 `dp_size` 字段向后兼容）。

### 3.2 Layer 2：声明式路由策略解析器

涉及文件：`inferbench/adapters/loadgen/dp_routing.py`、`inferbench/application/planning.py`。

将分散在 `planning.py`（L210–216）和 `dp_routing.py`（L142–259）中的隐式分支收敛为纯函数 `resolve_routing_policy(service, atom_meta, user_overrides) -> RoutingPolicy`：

```python
@dataclass(frozen=True)
class RoutingPolicy:
    dp_rank_mode: str            # "off" | "crc32_session" | "round_robin" | "gateway"
    dp_rank_wire_mode: str       # "header" | "json_body" | "none"
    effective_dp_size: int       # 有效 DP rank 数量
    url_routing_mode: str        # "single" | "crc32_session_route"
    session_id_header: str       # 默认 "X-Session-Id"
    allow_fallback_on_4xx: bool  # 400/409/422/503 DPRoutingUnavailable 时去掉 rank 重试
    reason: str                  # 可审计的决策说明（写入 plan 与报告元数据）
```

解析规则与优先级：
1. **最高优先级**：用户显式传入的 CLI/API 参数（`--dp-rank-mode`、`--dp-rank-wire-mode`、`--dp-size`）。
2. **次优先级（拓扑自动匹配）**：
   - `dp_mode in ("sglang_native_dp", "sglang_dpa")` 且 `target_kind == "direct"` 且 `effective_dp_size > 1`：
     - `dp_rank_mode = "crc32_session"`（有会话 `user_id` 时保亲和，无会话时自动回退至 `req_id`/轮询）；
     - `dp_rank_wire_mode` 默认 `"header"`（`X-Data-Parallel-Rank`，兼容严格 OpenAI JSON Schema 校验及跨节点 DPA）或经 Gate 0 探测确认为 `"json_body"`（`routed_dp_rank`）；
     - 开启 `allow_fallback_on_4xx = True`：遇到 `400/409/422/503` 且响应体含 `DPRoutingUnavailable` 或字段拒绝时，自动剥离 rank 字段/头重试一次并记录降级计数。
   - `dp_mode in ("router_managed", "pd_disaggregated", "vllm_internal_lb")` 或 `target_kind in ("router", "gateway")`：
     - `dp_rank_mode = "gateway"`、`dp_rank_wire_mode = "none"`，仅透传 `X-Session-Id`。
   - `dp_mode == "vllm_external_lb"` 或 `len(entry_urls) > 1`：
     - `dp_rank_mode = "off"`、`url_routing_mode = "crc32_session_route"`，在 URL 层按 `crc32(session_key) % len(entry_urls)` 分发。
3. **无 `service_id` 的旧单节点路径**：保留现有运行时自动探测（但升级为 `/server_info` + `/get_server_info` 双探测与 `effective_dp_size` 计算），确保 100% 向后兼容。

### 3.3 Layer 3：拓扑感知的原子实验编排层

涉及文件：`inferbench/application/atom_catalog.py`、`inferbench/interfaces/cli/cmd_atoms.py`。

1. **原子路由敏感度标注**：为 `AtomSpec` 增加 `routing_sensitivity: Literal["session_affinity_required", "stateless_load", "functional_only"]`：
   - **`session_affinity_required`**（强前缀缓存/会话粘性敏感）：`prefix_cold_warm_pair`、`coding_multiturn_session`、`coding_branching_tree`、`prefix_ratio_matrix`、`kv_cache_thrash` 等。
   - **`stateless_load`**（无状态吞吐/SLO 阶梯扫描）：标准吞吐、长短上下文扫描等。
   - **`functional_only`**（单请求功能/智力/一致性检查）：`smoke`、`intel`、`parity` 等。
2. **CLI 与编排入口打通**：
   - `inferbench compose` 增加 `--service-id <svc_id>` 与 `--topology-auto / --no-topology-auto`（默认开启）。
   - `compose_experiment_spec` 接收可选 `service: InferenceService | None`，调用 `resolve_routing_policy` 生成每个 Stage 的路由配置。
3. **`engine="auto"` 拓扑感知选型与能力门禁**：
   - 当 `RoutingPolicy.dp_rank_mode == "crc32_session"` 且原子为 `session_affinity_required` 时：
     - 若 `engine == "auto"`，**自动优先选用内置 `httpx` 引擎**（支持 per-request 动态 `crc32(session_key) % effective_dp_size` 注入）；
     - 若用户显式强制指定 `--engine evalscope` / `sglang_bench` / `vllm_bench`，不静默吞掉问题，而是在生成的 `ExperimentSpec.warnings` 与 CLI 输出中写入明确的 `routing_capability_warning`，提示该外部压测器无法执行 per-session DP rank 路由，缓存命中率指标可能失真。
4. **并发下限与阶梯对齐校验**：
   - 对 `stateless_load` 原子，若配置的 `concurrency < effective_dp_size`（例如 `DP4` 拓扑下跑 `C=1` 或 `C=2`），在 `plan.warnings` 中输出提示，避免低并发单/双 rank 空转误导满载吞吐结论；支持按 `effective_dp_size` 自动对齐默认并发阶梯（如 `4, 8, 16, 32`）。

### 3.4 Layer 4：执行一致性与可观测性闭环

涉及文件：`inferbench/adapters/loadgen/httpx_engine.py`、`inferbench/adapters/loadgen/dp_routing.py`、`inferbench/adapters/loadgen/profiles/`、报告生成模块。

1. **修复多进程分片参数透传（P0 Bug）**：
   - 在 `httpx_engine.py` 的 `_execute_shard_worker` 构造子进程 `StageSpec` 时，完整透传 `target_urls`、`dp_rank_mode`、`dp_size`（即 `effective_dp_size`）、`dp_rank_wire_mode`、`is_gateway`、`session_id_header` 及 `allow_fallback_on_4xx`。
2. **补齐无状态请求的 `session_key` 回退**：
   - 在 `apply_dp_routing` 中区分两类键：
     - 存在 `req.user_id`（会话级）时，严格按 `crc32(req.user_id) % effective_dp_size` 保证同会话命中同一 rank；
     - `req.user_id` 为空（如 `standard.py`、`intel.py`、`parity.py` 的无状态请求）且 `dp_rank_mode == "crc32_session"` 时，回退使用 `req.req_id`（或进程安全递增序号）计算 rank，避免直接跳过注入导致所有请求落入框架默认策略或单点倾斜。
3. **路由审计与偏斜门禁**：
   - `HttpxAsyncLoadGen` 统计 `dp_rank_distribution: dict[int, int]`（各 rank 实发请求数）、`dp_routing_fallback_count`（4xx/503 降级次数）及生效的 `RoutingPolicy` 快照，写入 Stage 结果与报告元数据。
   - 当 `stateless_load` 实验在 `total_requests >= effective_dp_size * 4` 条件下出现任一 rank 请求数为 `0` 或最大/最小比值超过阈值（默认 `> 2.5`）时，在报告中自动标注 `dp_rank_skew_warning`。

## 4. 分阶段实施路线与验收门禁

建议按以下 3 个独立 PR 阶段推进，所有新增与修改遵循 `tests/inferbench/test_clean_architecture_boundaries.py` 依赖方向与单文件 `≤ 800 LOC` 门禁：

| 阶段 | 目标与范围 | 涉及核心文件 | 验收测试与门禁 |
| :--- | :--- | :--- | :--- |
| **P0：修 Bug + 补 DPA 盲区** | 1. 修复 `_execute_shard_worker` 丢弃 `dp_*` / `target_urls` 参数；<br>2. 补全 `--attn-dp-size` / `--ep` 解析与 `/server_info` 双端点探测（计算 `effective_dp_size`）；<br>3. 修复 `apply_dp_routing` 在 `user_id=""` 时的无状态回退路由。 | `httpx_engine.py`、`inference_discovery.py`、`dp_routing.py` | `ruff check .`；新增单测覆盖：`worker_processes=2` 分片 DP 注入验证、`/server_info` (`dp_size=1, attn_dp_size=4`) 返回 `effective_dp_size=4`、空 `user_id` 均匀分布到 4 个 rank。 |
| **P1：策略解析 + 原子编排闭环** | 1. `InferenceService` 增加 `engine` / `dp_mode` / `effective_dp_size`；<br>2. 实现 `resolve_routing_policy` 区分 SGLang Direct / SMG Gateway / vLLM Internal & External LB；<br>3. `inferbench compose` 增加 `--service-id`，`atom_catalog.py` 标注 `routing_sensitivity` 并实现 `engine="auto"` 选型与外部引擎告警。 | `domain/inference_service.py`、`dp_routing.py`、`planning.py`、`atom_catalog.py`、`cmd_atoms.py` | 矩阵单测覆盖 5 种引擎/拓扑组合；`compose --service-id` 针对 SGLang DPA + `prefix_cold_warm_pair` 自动选 `httpx` 并注入 `crc32_session`；强制 `--engine evalscope` 产出 `routing_capability_warning`；vLLM Internal LB 严禁注入 `routed_dp_rank`。 |
| **P2：观测审计与偏斜门禁** | 1. 压测结果与报告落盘 `dp_rank_distribution`、`dp_routing_fallback_count` 与 `RoutingPolicy` 审计块；<br>2. 增加 `concurrency < effective_dp_size` 校验与 DP rank 偏斜告警；<br>3. 同步更新 `tool_contract.json` 与相关 Agent Skills 文档。 | `httpx_engine.py`、报告渲染器、`tool_contract.json`、`.agents/skills/*` | `pytest` 全量通过；`test_agent_skills_sync.py` 与 `test_clean_architecture_boundaries.py` 通过；模拟单 rank 挂起/偏斜可正确触发报告告警。 |

## 5. 回退与兼容性保障

- **向后兼容**：`inferbench compose` 不传 `--service-id` 时行为与现网完全一致；`InferenceService` 新增字段均带安全默认值，不破坏旧版 `plan.json` 与数据库记录反序列化。
- **运行时自愈**：启用 `allow_fallback_on_4xx=True` 后，即便遇到未声明协议差异的自定义代理或旧版引擎拒绝 `routed_dp_rank` / `X-Data-Parallel-Rank`，也能在单次重试内自动降级并显式记录降级次数，避免整场实验批量失败。
- **显式开关覆盖**：所有自动推导的路由参数均可通过 `--no-topology-auto` 或显式 `--dp-rank-mode=off` 一键关闭。

## 6. 参考资料

- SGLang DP / DPA (`--attn-dp-size`) & SMG Router 官方指南：`https://sgl-project.github.io/advanced_features/dp_dpa_smg_guide.html`
- SGLang `/server_info` 与 DPA 行为说明：`https://github.com/sgl-project/sglang/issues/18092`
- SGLang `X-Data-Parallel-Rank` 与 `sgl-router` `x-session-id` 路由议题：`https://github.com/sgl-project/sglang/issues/47657`、`https://github.com/sgl-project/sglang/issues/47763`
- vLLM Data Parallel Deployment（Internal / Hybrid / External LB）官方文档：`https://docs.vllm.ai/en/latest/serving/data_parallel_deployment/`
- vLLM Expert Parallel Deployment 官方文档：`https://docs.vllm.ai/en/latest/serving/expert_parallel_deployment/`
- EvalScope 参数说明：`https://evalscope.readthedocs.io/en/v1.7.1/get_started/parameters.html`
