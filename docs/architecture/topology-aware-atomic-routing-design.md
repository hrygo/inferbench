# 拓扑感知的原子实验客户端路由自动匹配架构设计

> **文档状态**: v3.0（已完成第 1 轮 EGM 全流程审查 + 第 2 轮 EGM 与 DRY/SOLID 专项复审闭环）
> **目标路径**: `docs/architecture/topology-aware-atomic-routing-design.md`
> **关联文档**:
> - `docs/architecture/topology-discovery-and-logical-service-design.md`
> - `docs/architecture/inference-optimization/1222-gateway-routed-dp-rank-guide-2026-12-22.md`
> - `docs/architecture/inference-optimization/inferbench-agent-skills.md`

<!-- FeatureRange: Sections 1-7 define normative architecture, contracts, state transitions, and compatibility boundaries without internal code symbols. -->

## 1. 背景、目标与非目标

### 1.1 背景与核心缺口（Gap Traceability）

大规模推理服务（如 `TP4EP4DP4`、SGLang DPA `--attn-dp-size`、vLLM Internal/Hybrid/External LB、SGLang Router/SMG 以及 Prefill-Decode 分离部署）在数据并行（DP）与路由所有权上存在显著差异。若客户端压测工具未按服务端实际拓扑匹配路由策略，将导致多轮会话缓存击穿、单卡热点偏斜或路由字段被服务端拒绝。

本设计聚焦闭环以下 5 个可追溯缺口：

| Gap ID | 缺口定义 | 影响范围 |
| :--- | :--- | :--- |
| **GAP-1** | 拓扑发现与服务模型未区分 `dp_routing_owner` 与有效 DP 宽度，且缺少 `--attn-dp-size`、`--ep` 与发现时间戳的采集和持久化 | 无法区分客户端路由、服务端内部 LB 与外部路由器，存在误注入、漏注入与拓扑漂移风险 |
| **GAP-2** | 路由策略散落在适配器层与计划层，缺乏领域层唯一事实源、正交分层与无循环的静态/实时两阶段裁决 | 应用层反向依赖适配器层风险；多入口 URL 叠加、PD 分离与异常探活场景行为未定义 |
| **GAP-3** | 无状态压测（无会话标识）在执行引擎双传输路径被跳过 DP 路由，且多进程分片未传递强类型策略与汇总分布指标 | 多 DP 场景下请求落入默认 rank，双传输路径语义分裂，多进程运行丢失分布与偏斜统计 |
| **GAP-4** | 失败降级未区分实验语义（强亲和 vs 无状态），且拒绝判定过于宽泛、熔断作用域未定义 | 强亲和基准测试在 `503`/参数校验错误时静默降级，污染缓存命中指标 |
| **GAP-5** | 引擎能力声明未纳入逐请求 DP 路由与会话亲和能力，原子实验与路由契约脱节 | 自动选引擎模式无法基于拓扑与能力矩阵做确定性裁决 |

### 1.2 设计目标（Goals）

1. **正交拓扑建模**：将部署引擎、访问形态、并行架构与 DP 路由所有权解耦为正交字段，消除非法组合与拓扑漂移盲区。
2. **领域层唯一事实源与 DRY/SOLID 合规**：在领域层统一策略模型、纯数学计算与偏斜统计；在适配器层按单一职责拆分为探活、线协议策略、共享执行器与分片 IPC 边界，彻底消除双传输路径重复实现。
3. **离线规划与执行前探活解耦（DIP）**：控制面计划阶段严格保持纯离线、无网络 I/O；实时探活（Gate 0）唯一收口在执行前适配器阶段（并通过端口抽象隔离）。
4. **语义感知的降级与审计**：依据原子实验的 `routing_sensitivity` 区分 `strict` 与 `best_effort` 降级策略，确保强亲和基准测试绝不静默污染。
5. **多进程确定性分发与可观测性**：在单进程与多进程分片模式下均实现无冲突的跨分片轮询或取模哈希，并在父进程完整聚合分布、降级计数与熔断状态。

### 1.3 非目标（Non-Goals）

- 不在 InferBench 客户端内置服务端反向代理、SGLang Router/SMG 或 vLLM Proxy 的部署与生命周期管理。
- 不修改推理引擎（SGLang/vLLM）自身的内核调度算法或 KV-Cache 迁移协议。
- 不在离线 CLI 编排命令或控制面计划阶段引入实时推理网络探测。
- 不对历史无拓扑元数据的数据库记录伪造并行度或路由所有权，统一标记为 `unknown` 并通过 API 引导重新探测。
- 本版本数据库迁移不引入 PD 分离专用的 `prefill_dp_size` / `decode_dp_size` 列（PD 分离统一按 `external_router` + `session_header_only` 路由，独立 P/D 宽度落盘留待后续 PD 专项扩展）。

---

## 2. 正交领域模型、推导规则与术语映射

### 2.1 逻辑服务（`InferenceService`）正交拓扑属性

禁止使用将引擎名、部署形态与路由所有权揉合的扁平 `dp_mode` 枚举。逻辑服务沿用既有 `engine`、`target_kind`、`architecture` 字段，并新增以下正交字段：

| 字段名 | 类型 / 枚举值 | 语义说明 | 历史数据默认 |
| :--- | :--- | :--- | :--- |
| `dp_routing_owner` | `none` / `client_routed` / `service_internal` / `external_router` / `unknown` | DP 路由决策归属方：`none`（`effective_dp_size == 1`）、`client_routed`（客户端显式注入 rank）、`service_internal`（引擎内置 LB）、`external_router`（SMG/网关/代理接管）、`unknown`（未探测或探测失败） | `unknown` |
| `effective_dp_size` | `int >= 1` | 经优先级裁决后的有效数据并行副本数 | `max(1, legacy_dp_size)` |
| `attn_dp_size` | `int >= 1` | 注意力层数据并行宽度（如 SGLang `--attn-dp-size`） | `1` |
| `routing_wire_protocol` | `none` / `json_body` / `http_header` / `session_header` | 服务端已验证支持的路由承载协议 | `none` |
| `dp_detection_source` | `server_info` / `get_server_info` / `cli_flags` / `manual` / `unknown` | 有效 DP 与路由所有权的来源证据 | `unknown` |
| `discovered_at` | `ISO-8601 UTC string \| null` | 最近一次拓扑探测完成时间，用于识别陈旧快照与漂移 | `null` |

控制面查询接口在返回逻辑服务时动态计算只读派生标志 `needs_rediscovery = (effective_dp_size > 1 and dp_routing_owner == "unknown")`，显式提示运维对存量迁移服务触发重新发现。

### 2.2 全字段严格推导规则

#### （1）`effective_dp_size` 与 `attn_dp_size` 推导

严禁对 `dp_size` 与 `attn_dp_size` 执行无条件相乘。按以下严格优先级单向裁决：

1. **最高优先级：`GET /server_info`（新版分离字段）**
   - 读取 `dp_size` 与 `attn_dp_size`（缺失按 `1` 计）。
   - 若两者均 `> 1` 且**相等**：直接采纳该值，不告警。
   - 若两者均 `> 1` 且**不等**（如 `dp_size=4, attn_dp_size=8`）：严禁盲目猜测较大值（避免将请求路由到不存在的 rank），保守回退为 `effective_dp_size = 1`、`dp_routing_owner = "unknown"` 并输出拓扑冲突告警，要求人工覆盖或核验启动参数。
   - 若仅一方 `> 1`：取该值；`attn_dp_size` 保留原始观测值。
2. **次优先级：`GET /get_server_info`（旧版聚合字段）**
   - 该接口的 `dp_size` 已代表总有效 DP 宽度，直接取 `effective_dp_size = max(1, dp_size)`；即使同时存在 `enable_dp_attention = true`，也不得二次相乘。
3. **第三优先级：进程 CLI 参数解析**
   - 按 `--attn-dp-size` → `--dp-size` → `--data-parallel-size` 提取值；若多个参数均 `> 1` 且不等，同样执行上述保守回退 + 冲突告警。
   - **非乘法声明**：专家并行参数 `--ep` / `--ep-size` / `--enable-expert-parallel` 仅记录至专家并行维度，**绝不参与** `effective_dp_size` 计算。
4. **兜底值**：所有探测均不可用或超时时，`effective_dp_size = 1`、`attn_dp_size = 1`、`dp_routing_owner = "unknown"`。

#### （2）`dp_routing_owner` 与 `routing_wire_protocol` 推导

- 若 `effective_dp_size == 1` 且无外部网关/路由器标识 → `dp_routing_owner = "none"`，`routing_wire_protocol = "none"`。
- 若入口为 SGLang Router/SMG、网关代理或 PD 分离路由器（`target_kind == "gateway"` 或架构为 PD 分离） → `dp_routing_owner = "external_router"`，`routing_wire_protocol = "session_header"`。`target_kind` 为 `gateway`/`router` 时该裁决优先于历史持久化 owner；只有阶段显式 `explicit_overrides["dp_routing_owner"]` 可覆盖。重新发现/拓扑同步写入服务时：若服务级 `user_overrides` 已显式设置合法 `dp_routing_owner`，则保留该显式值（及显式 `routing_wire_protocol`）；否则锁定为 `external_router`/`session_header`。
- 若为 vLLM 内置/混合 LB（直连且未启用外部 LB 透传标志）且 `effective_dp_size > 1` → `dp_routing_owner = "service_internal"`，`routing_wire_protocol = "session_header"`。
- 若为 SGLang DPA / Native DP 直连无 SMG 或 vLLM External LB 单入口且 `effective_dp_size > 1` → `dp_routing_owner = "client_routed"`，`routing_wire_protocol = "json_body"`（待执行前 Gate 0 探测确认是否升级为 `"http_header"`）。vLLM External LB 无法由 `--data-parallel-size-local` / `--data-parallel-start-rank` 等 CLI 特征可靠判定：此类命中（且无内置 router）只写 `routing_warnings` 提示人工确认，默认 owner 保持 `service_internal`；确认是 External LB 后通过服务级显式覆盖设置 `dp_routing_owner = "client_routed"` + `routing_wire_protocol = "json_body"`。
- 未知引擎、参数冲突或探活失败 → `dp_routing_owner = "unknown"`，`routing_wire_protocol = "none"`。

### 2.3 策略与溯源分离：`DPRoutingPolicy` vs `ResolvedRoutingDecision`

为满足单一职责（SRP）与接口隔离（ISP），将纯粹的执行策略与决策溯源拆分为两个不可变对象：

1. **`DPRoutingPolicy`（纯执行参数，不含溯源遥测）**：
   - `dp_routing_owner`：同 §2.1。
   - `effective_dp_size`：`int >= 1`。
   - `routing_mode`：`disabled` / `hash_modulo` / `round_robin` / `session_header_only`（注：采用 `hash_modulo` 准确表达确定性 CRC-32 取模映射，不误称为哈希环一致性哈希）。
   - `wire_mode`：`none` / `json_body` / `http_header` / `session_header`（与 `routing_wire_protocol` 枚举域完全对齐，禁止使用非标准别名 `"header"`）。
   - `url_routing_mode`：`single` / `round_robin` / `crc32_session_route`（与 `routing_mode` 正交，独立控制多入口端点选择）。
   - `hash_algorithm`：`crc32`（对 UTF-8 编码的 `session_key` 计算无符号 32 位 CRC-32 校验和并取模）。
   - `dp_rank_body_key`：默认 `routed_dp_rank`（`wire_mode == "json_body"` 时注入请求 JSON 顶层的整型字段）。
   - `dp_rank_header`：默认 `X-Data-Parallel-Rank`（`wire_mode == "http_header"` 时注入）。
   - `session_id_header`：默认 `X-Session-Id`（`session_header_only` 或外部路由器亲和时注入）。
   - `routing_fallback_mode`：`strict` / `best_effort`。
   - **派生能力属性（取代歧义布尔 `enabled`）**：
     - `injects_dp_rank`：当且仅当 `routing_mode in {"hash_modulo", "round_robin"}` 且 `wire_mode in {"json_body", "http_header"}` 且 `effective_dp_size > 1` 为真。
     - `injects_session_header`：当且仅当 `routing_mode == "session_header_only"` 或 `wire_mode == "session_header"` 为真。
2. **`ResolvedRoutingDecision`（计划/探测结果包装）**：
   - `policy`：冻结后的 `DPRoutingPolicy`。
   - `resolution_source`：`user_override` / `gate0_probe` / `service_topology` / `multi_endpoint` / `safe_default`。
   - `warnings`：本次决策产生的计划校验或拓扑漂移告警列表。

**HTTP Header 与术语统一映射**：
- 所有请求头配置统一使用 `X-Data-Parallel-Rank` 与 `X-Session-Id`，运行时读取与冲突检测均大小写不敏感。
- 逻辑会话键统一命名为 `session_key`：若请求携带 `user_id` 则 `session_key = user_id`，并原样透传至 `X-Session-Id`；若 `session_key` 缺失则按 §4.1 规则处理。
- 遗留字段 `dp_rank_mode`（如 `"auto"` / `"off"`）**仅在 CLI/配置输入解析边界一次性归一化**为统一拓扑意图并输出弃用告警；若同时传入冲突参数（如 `dp_rank_mode="auto"` 与 `--no-topology-auto`），输入边界直接快速失败（Fail-Fast），领域层与执行层不再感知 `dp_rank_mode`。

---

## 3. 两阶段路由裁决、正交决策矩阵与多入口契约

### 3.1 两阶段裁决流程（消除离线与探活循环依赖）

将策略裁决严格拆分为**离线静态裁决**与**执行前实时细化**两阶段：

1. **阶段 A — 离线静态裁决（控制面计划器，零网络 I/O）**
   - **Tier 1（显式用户覆盖）**：用户显式指定 `routing_mode`、`wire_mode`、`routing_fallback_mode` 或 `--no-topology-auto` 时直接冻结，后续阶段不再覆写。
   - **Tier 2（已注册逻辑服务正交元数据）**：基于 `InferenceService` 的 `dp_routing_owner`、`effective_dp_size`、`routing_wire_protocol` 与实验 `routing_sensitivity` 查表生成静态 `DPRoutingPolicy`；同时独立依据 `entry_urls` 数量决定正交的 `url_routing_mode`。
   - **Tier 3（安全被动兜底）**：元数据缺失、未知引擎或存量 `unknown` 时，冻结为 `routing_mode = "disabled"`、`wire_mode = "none"` 并发出校验告警。
2. **阶段 B — 执行前实时细化（Gate 0 适配器，仅在压测执行前触发）**
   - **触发条件**：阶段 A 未命中 Tier 1 显式锁定，且阶段 A 判定 `dp_routing_owner == "client_routed"` 且 `effective_dp_size > 1`（或用户显式开启执行前探活）。
   - **执行动作**：
     1. 优先请求 `GET /server_info`（404 回退 `GET /get_server_info`）核验实时有效 DP 宽度；若与阶段 A 持久化值不一致，以实时探测值覆写本次运行的冻结策略并记录拓扑漂移告警（不隐式修改控制面数据库）。
     2. `wire_mode` 未锁定且服务端未声明协议时，**默认不发送真实推理 POST**，保留阶段 A 的 `wire_mode` 并输出拓扑告警。`RoutingProbeResult.wire_mode_declared` 仅在 `/server_info` 响应体明确给出 `routing_wire_protocol` / `wire_mode` / `wire_protocol` 时为 true（描述符默认值不算声明）。仅当阶段 `extra.gate0_wire_probe = true` 且 `wire_mode_declared == false` 时才发送一条最小探测请求（`max_tokens = 1`，超时复用 `gate0_probe_timeout_sec`、模型名复用 `spec.model`、鉴权复用 `api_key`；默认探测 `json_body` 的 `routed_dp_rank: 0`，若 `json_body` 被明确拒绝支持时再探测 `X-Data-Parallel-Rank: 0`）。
   - **结果冻结**：产出最终 `ResolvedRoutingDecision`（`resolution_source = "gate0_probe"`），写入执行审计快照并广播至所有工作分片。

### 3.2 完整拓扑路由决策矩阵（实例内 `routing_mode` 轴）

| `dp_routing_owner` | `effective_dp_size` | `session_affinity_required` | `stateless_load` | `functional_only` |
| :--- | :--- | :--- | :--- | :--- |
| `none` | `1` | `disabled` / `none` | `disabled` / `none` | `disabled` / `none` |
| `client_routed` | `1` | `disabled` / `none` | `disabled` / `none` | `disabled` / `none` |
| `client_routed` | `> 1` | `hash_modulo` + `wire_mode`（默认 `json_body`）+ `strict` | `round_robin` + `wire_mode` + `best_effort` | `round_robin` + `wire_mode` + `best_effort` |
| `service_internal` | `1` | `disabled` / `none` | `disabled` / `none` | `disabled` / `none` |
| `service_internal` | `> 1` | `session_header_only` / `session_header` | `disabled` / `none` | `disabled` / `none` |
| `external_router`（含 SMG / 网关 / PD 分离） | `>= 1` | `session_header_only` / `session_header` | `disabled` / `none` | `disabled` / `none` |
| `unknown`（未知引擎 / 探活超时 / 冲突） | `>= 1` | `disabled` / `none` + 强告警 | `disabled` / `none` + 告警 | `disabled` / `none` + 告警 |

### 3.3 多入口端点选择轴（`url_routing_mode`）与叠加规则

`url_routing_mode` 与上表实例内 `routing_mode` 完全正交：

1. **URL 规范化与去重**：对 `entry_urls` 统一执行 scheme/host 小写化、移除默认端口（`:80` / `:443`）与尾斜杠、去重并按字典序升序排列得到 `sorted_urls`。若 `len(sorted_urls) <= 1`，`url_routing_mode` 自动降级为 `"single"`。
2. **多入口选择**：当 `len(sorted_urls) > 1` 时：
   - `session_affinity_required` → `url_routing_mode = "crc32_session_route"`，按无符号 32 位 CRC-32 取模 `url_idx = crc32_u32(session_key) % len(sorted_urls)` 锁定端点。
   - `stateless_load` / `functional_only` → `url_routing_mode = "round_robin"`，跨入口轮询。
3. **与实例内 DP 路由叠加**：选中单个端点后，再按该端点的 `DPRoutingPolicy.routing_mode` 决定是否注入 `routed_dp_rank` / `X-Data-Parallel-Rank` 或 `X-Session-Id`。
4. **组合重试顺序与独立计数**：
   - 仅当命中路由字段拒绝判定（§4.3）时，按 `routing_fallback_mode` 处理 DP 路由（`best_effort` 在**同一 URL** 上剥离 DP 路由字段单次重试，递增 `dp_rank_fallback_count`）。
   - 仅当发生传输层连接失败或非路由 5xx 故障且 `url_routing_mode != "single"` 时：`strict` 禁止漂移至其他 URL；`best_effort` 按 `(url_idx + attempt) % len(sorted_urls)` 尝试下一入口（最多 `len(sorted_urls) - 1` 次），递增 `url_route_fallback_count`。

---

## 4. 实验语义分类、引擎能力对齐与状态机

### 4.1 原子实验 `routing_sensitivity` 分级

领域层维护唯一默认映射常量 `SENSITIVITY_DEFAULT_FALLBACK`，供原子定义与策略解析器共同引用：

| `routing_sensitivity` | 默认 `routing_fallback_mode` | 缺失 `session_key`（`user_id`）时的行为 |
| :--- | :--- | :--- |
| `session_affinity_required` | `strict` | **快速失败（Fail-Fast）**：在计划校验或执行入口报错，严禁退化为随机请求 ID 散列 |
| `stateless_load` | `best_effort` | 使用跨进程无冲突的确定性分片轮询（Shard-Offset RR）均匀覆盖各 DP rank |
| `functional_only` | `best_effort` | 允许轻量化轮询或被动转发，优先保障功能验证可执行 |

### 4.2 引擎能力声明对齐

每个压测引擎的静态能力声明包含两个布尔路由能力位（未登记引擎默认 `(False, False)`）：
- `supports_per_request_dp_routing`：支持按请求粒度注入 `routed_dp_rank` 或 `X-Data-Parallel-Rank`。
- `supports_session_affinity`：支持按 `session_key` 保持多轮会话亲和（含 `X-Session-Id` 与 `crc32_session_route`）。

裁决规则：
- 当 `injects_dp_rank == True` 时要求 `supports_per_request_dp_routing == True`；当 `routing_sensitivity == "session_affinity_required"` 且（`injects_dp_rank` 或 `injects_session_header` 或 `url_routing_mode == "crc32_session_route"`）时要求 `supports_session_affinity == True`。
- `engine = "auto"` 在组合期只按原子语义与可用性选型（此时尚未解析 Stage-A 服务拓扑路由策略），规划期不静默重选引擎，避免改变基准可比性。
- 规划期在 Stage-A `routing_policy` 确定后复核已选引擎的路由能力：缺失所需能力位时写入 `routing_degraded = true` 并发出计划告警；其中 `session_affinity_required` 且已解析策略为 `routing_fallback_mode == "strict"` 时快速失败拦截，其余级别（含用户显式指定的外部引擎）仅保留降级告警。

### 4.3 收窄拒绝判定、状态转换表与指标口径

#### 收窄的路由拒绝判定

判定一次 HTTP 响应属于“服务端拒绝客户端路由字段”，必须**同时**满足：
1. HTTP 状态码属于 `{400, 409, 422, 503}`；且
2. 响应体满足以下结构化特征之一：
   - 错误类型或错误码精确命中路由拒绝白名单（`DPRoutingUnavailable`、`UnsupportedRoutingHeader`）；或
   - 错误消息同时包含路由字段名（`routed_dp_rank` / `x-data-parallel-rank`，大小写不敏感）与不支持语义白名单（`extra_forbidden`、`unexpected keyword`、`not supported`、`routing disabled`、`dp routing`）。
3. **硬约束**：不含上述路由标识的裸 `503` 一律按后端过载/临时故障处理，**绝不触发**路由降级；不含不支持语义词的普通参数校验错误（如类型错误）**绝不触发**路由降级。

#### 正式状态转换表（Per-Shard 作用域）

每个工作分片独立维护路由状态（`ACTIVE` / `DISABLED_FALLBACK` / `TAINTED` / `ABORTED`）与连续拒绝计数 `consecutive_rejections`（收到任意 `2xx` 响应立即清零）：

| 当前状态 | 触发事件 | `strict` 模式动作 | `best_effort` 模式动作 |
| :--- | :--- | :--- | :--- |
| `ACTIVE` | 正常响应（2xx） | `consecutive_rejections = 0`，`dp_rank_distribution[rank] += 1`，保持 `ACTIVE` | 同左 |
| `ACTIVE` | 命中收窄拒绝判定 | `consecutive_rejections += 1`，标记分片 `tainted = true`（`taint_reason = "dp_routing_rejected"`）；若达到熔断阈值（默认 3 次），转入 `ABORTED` 并向父进程上报中止整个阶段 | 剥离路由字段在同 URL 执行**单次重试**，递增 `dp_rank_fallback_count`；重试成功则转入 `DISABLED_FALLBACK`；重试仍失败则按常规请求失败记录且保持 `ACTIVE` |
| `ACTIVE` | 非路由拒绝的 503 / 超时 | 按常规网络错误计入失败，不递增 `consecutive_rejections`，不关闭路由 | 同左（若启用多入口则按 §3.3 尝试下一 URL） |
| `DISABLED_FALLBACK` | 后续请求 | 不适用（`strict` 永不进入此状态） | 不再注入 DP rank，记录 `dp_rank_distribution["unrouted"] += 1` |

#### 重试请求指标统计口径

- `total_requests` 按逻辑请求计为 **1** 次；`dp_rank_fallback_count` 递增 **1**。
- 主指标 TTFT 与端到端延迟仅采最终尝试的真实服务端耗时，同时记录辅助诊断指标 `routing_retry_overhead_ms`（首轮拒绝耗时），避免掩盖降级真实开销。

---

## 5. 可观测性、偏斜检测与多进程汇总契约

1. **全局并发度下限校验**：当 `injects_dp_rank == True` 且 `effective_dp_size > 1` 时，若 `global_concurrency < effective_dp_size`，计划阶段输出告警提示部分 DP rank 持续空闲。
2. **多进程强类型透传与确定性分片轮询**：
   - 主进程将冻结后的 `DPRoutingPolicy`、`shard_id`（0-based）、`num_shards` 与规范化 `sorted_urls` 封装为不可变分片上下文 `ShardRoutingContext` 下发至各工作进程。
   - `round_robin` 模式按 `(shard_id + local_seq * num_shards) % effective_dp_size` 计算目标 rank（`local_seq` 从 `0` 递增），确保跨进程无碰撞。
3. **父进程规约**：
   - 父进程汇总各分片的 `dp_rank_distribution`（键为字符串 rank 或 `"unrouted"`）、`dp_rank_fallback_count`、`url_route_fallback_count`、`shards_tainted`、`shards_fallback_count` 与 `routing_degraded`。
   - 单进程路径将唯一执行器的 `shard_metrics()` 作为单分片走同一 `merge_shard_metrics()` 规约，因此同样输出 `dp_skew` 与完整分片汇总字段。
   - 任一分片进入 `ABORTED` 时，父进程聚合所有已返回/被中止分片的 `routing_shard_metrics` 后再挂载中止异常，立即终止剩余分片并将阶段标记为失败与 `tainted = true`（保留 `aborted = true`、`state = "ABORTED"`）。
4. **负载偏斜检测**：
   - 仅统计实际带 rank 完成的请求数 `routed_completed`（排除 `"unrouted"` 与预热请求）。
   - 样本下限默认 `dp_skew_min_samples_per_rank = 16`，即满足 `routed_completed >= effective_dp_size * 16` 时才执行偏斜判定。
   - 满足样本下限后：若存在任意 rank 计数 `min_count == 0`，**立即触发饥饿偏斜告警**（`skew_ratio = null`，列出 `zero_traffic_ranks`，不执行除零运算）；否则当 `max_count / min_count > dp_skew_ratio_threshold`（默认 `2.0`）时触发偏斜告警。
   - `min_samples_per_rank=16` 与 `ratio_threshold=2.0` 当前仅使用领域常量默认值，不经 Stage `extra_params` 透传；出现真实调参诉求时再扩展。

---

## 6. CLI、Control API 与向后兼容契约

### 6.1 离线 CLI 与控制面职责边界

- **离线编排 CLI（`inferbench compose`）**：保持纯离线、无状态、零数据库/网络依赖。
  - 新增 `--service-id <id>` 与 `--topology-auto` / `--no-topology-auto`（默认 `--topology-auto`）。
  - 参数校验规则：`--node-id` 与 `--service-id` 至少提供其一；仅提供 `--service-id` 时以 `service_id` 填充逻辑目标标识，下游消费方须安全处理 `node_id` 为空的情况；两者同传时保留 `node_id` 作为节点标签并以 `service_id` 作为拓扑解析主锚点。
  - 编排产出的声明式配置载荷仅记录 `target.service_id`、`routing.topology_auto`、`routing.explicit_overrides` 与静态告警。
  - 显式路由覆盖（`routing_overrides` 中的 `routing_mode` / `wire_mode` / `routing_fallback_mode` / `dp_routing_owner` 等）仅通过控制面组合 API 载荷或阶段 `extra_params` 提供；离线 CLI 只暴露 `--service-id` 与 `--topology-auto` / `--no-topology-auto`，不另设一套重复校验的覆盖开关。
- **控制面计划器**：根据 `service_id` 查询逻辑服务注册表，执行 §3.1 阶段 A 静态裁决与引擎能力检查，并将所有告警写入计划校验结果。

### 6.2 Control API 契约

- `GET /api/v1/services` 与 `GET /api/v1/services/{service_id}` 响应体向后兼容新增以下 7 个字段（6 个持久化字段 + 1 个派生标志）：
  - `dp_routing_owner`、`effective_dp_size`、`attn_dp_size`、`routing_wire_protocol`、`dp_detection_source`、`discovered_at`、`needs_rediscovery`。
- `POST /api/v1/services/{service_id}/rediscover`：同步执行拓扑探测并刷新持久化字段，返回更新后的服务对象（若管理端点返回 `401/403` 且已有历史有效拓扑，保留原值并返回告警而非破坏性覆写为 `unknown`）。

### 6.3 向后兼容性承诺

1. 未传入 `--service-id` 且未配置路由覆盖的既有实验配置，保持原有单入口直连行为。
2. 未显式锁定且未触发 Gate 0 升级时，客户端路由默认沿用 `wire_mode = "json_body"`（`routed_dp_rank`）。
3. 历史数据库记录升级后自动填充安全默认值（`dp_routing_owner = "unknown"`、`attn_dp_size = 1`、`routing_wire_protocol = "none"`、`dp_detection_source = "unknown"`、`discovered_at = null`）。`needs_rediscovery` 严格按 §2.1 公式派生：仅 `effective_dp_size > 1` 且 `dp_routing_owner == "unknown"` 时为 true，单卡历史记录不因此标黄。

---

## 7. 安全、脱敏与合规边界

1. **文档与测试脱敏**：严禁出现真实主机名、内网 IP、集群别名或密钥；统一使用 RFC 5737 示例地址（`203.0.113.10`）、`127.0.0.1` 或 `example.invalid`。
2. **日志与告警脱敏**：探活、拒绝诊断与计划告警严禁落盘 `Authorization` / `Api-Key` 请求头、`session_key` 明文与原始 Prompt 正文；响应体诊断仅保留脱敏后的结构化错误码与前 256 字节截断文本。
3. **鉴权与重定向防护**：
   - Gate 0 仅在内存态复用推理鉴权头，禁止跟随跨主机 HTTP 重定向（防凭据泄露）。
   - 区分管理端点（`/server_info`、`/get_server_info`）`401/403`（仅跳过元数据探活，沿用阶段 A 静态策略）与推理端点 `401/403`（立即停止探活并回退安全被动模式）。

---

## Detailed Implementation Plan

<!-- DetailedRange: Sections 8-12 specify exact repository paths, DRY/SOLID decomposition, SQLite DDL, 19-atom mapping, LOC budgets, and runnable verification gates. -->

## 8. Clean Architecture 与 DRY/SOLID 模块落点

严格遵守 `tests/inferbench/test_clean_architecture_boundaries.py` 依赖方向（`domain -> {ports, application, adapters, interfaces}` 禁止；`ports -> {application, adapters, interfaces}` 禁止；`application -> {adapters, interfaces}` 禁止；`adapters -> {application, interfaces}` 禁止）与 `<= 800 LOC` CI 门禁：

| 层级 | 文件路径 | 变更 | 单一职责与 DRY/SOLID 约束 |
| :--- | :--- | :--- | :--- |
| **Domain** | `inferbench/domain/topology.py` | 修改 | `ParallelismSpec` 新增 `attn_dp_size: int = 1`；定义**全库唯一** `compute_effective_dp_size()`（被 `routing_policy.py` 复用，消除 DRY-1） |
| **Domain** | `inferbench/domain/routing_policy.py` | **新增** | 定义枚举、`DPRoutingPolicy`（含 `injects_dp_rank` / `injects_session_header`）、`ResolvedRoutingDecision`、`ShardRoutingContext`、`SENSITIVITY_DEFAULT_FALLBACK`、纯函数 `resolve_routing_policy()`、URL 规范化、`canonical_crc32()`、`crc32_session_route()` 与 Shard-Offset RR 数学（~240 LOC，零 I/O） |
| **Domain** | `inferbench/domain/routing_metrics.py` | **新增** | 定义 `merge_shard_routing_metrics()` 与偏斜检测 `evaluate_dp_skew()`（SRP：与分片 IPC 彻底解耦，~90 LOC） |
| **Domain** | `inferbench/domain/inference_service.py` | 修改 | 新增 6 个持久化字段 + `needs_rediscovery` 只读属性，以及兼容历史 JSON 的 `to_dict()` / `from_dict()`（全部使用 `.get(key, safe_default)`） |
| **Domain** | `inferbench/domain/models.py` | 修改 | `AtomSpec` 新增 `routing_sensitivity: str = "stateless_load"`（安全默认值保证 P0/P1 独立合入不破坏 CI） |
| **Ports** | `inferbench/ports/routing_probe.py` | **新增** | 定义 `RoutingProbePort(Protocol)`（DIP：隔离 Gate 0 探活抽象，不让 `application` 依赖 `adapters`） |
| **Application** | `inferbench/application/engine_capabilities.py` | 修改 | `EngineCapabilitySpec` 新增 `supports_per_request_dp_routing` 与 `supports_session_affinity`；抽出共享内部函数 `_evaluate_routing_capability(spec, routing_policy)`，由 `evaluate_profile_engine_capability()`（`planning.py` 调用点）与 `resolve_atom_engine_decision()` 共同调用（DRY + 对齐 IR2-2） |
| **Application** | `inferbench/application/planning.py` | 修改 | `PlanExperimentUseCase` 保持**纯离线无网络 I/O**；`_resolve_service_stage()` 调用 `domain.routing_policy.resolve_routing_policy()` 与 `evaluate_profile_engine_capability(..., routing_policy=...)`，完成 `global_concurrency` 校验并将告警写入 `PlanValidationResult.warnings` |
| **Application** | `inferbench/application/atom_catalog.py` | 修改 | 标注 19 个内置原子的 `routing_sensitivity`；`compose_experiment_spec()` 支持 `topology_auto: bool = True`。**LOC 门禁**：若修改后 `> 750 LOC`，确定性拆出静态 19 原子定义至 `inferbench/application/atom_definitions.py` 并在 `atom_catalog.py` 重导出，严守 `<= 800 LOC` |
| **Application** | `inferbench/application/topology_service.py` & `inference_service_registry.py` | 修改 | 透传并落盘 `dp_routing_owner`、`effective_dp_size`、`attn_dp_size`、`routing_wire_protocol`、`dp_detection_source`、`discovered_at` |
| **Adapters** | `inferbench/adapters/collectors/inference_discovery.py` | 修改 | `_FLAG_KEEP` 仅补齐 `--attn-dp-size` 与 `--ep`（既有代码已含 `--data-parallel-size-local`、`--data-parallel-rank`、`--data-parallel-start-rank`、`--enable-expert-parallel`）；实现 `/server_info` 优先 + `/get_server_info` 回退解析 |
| **Adapters** | `inferbench/adapters/loadgen/dp_routing_probe.py` | **新增** | 实现 `RoutingProbePort`（Gate 0 探活 I/O）与每引擎探活描述符注册表（OCP，~130 LOC） |
| **Adapters** | `inferbench/adapters/loadgen/dp_routing_wire.py` | **新增** | 定义 `WireProtocolStrategy` 注册表（按 `wire_mode` 注册 `apply()` 与收窄后的 `classify_rejection()`，OCP，~140 LOC） |
| **Adapters** | `inferbench/adapters/loadgen/dp_routing_executor.py` | **新增** | 定义共享 `RoutingExecutor`，统一承载请求路由、拒绝判定、`strict`/`best_effort` 状态机、多入口重试顺序与指标/耗时统计，以参数化 `send(req) -> resp` 适配 `_execute_httpx` 与 `_execute_urllib`（消除 DRY-2 / SOLID-5，~180 LOC） |
| **Adapters** | `inferbench/adapters/loadgen/dp_shard_coordinator.py` | **新增** | 仅负责 `ShardRoutingContext` 跨进程打包/解包与调用 `domain.routing_metrics.merge_shard_routing_metrics()`；仅导入 stdlib 与 `domain` 层（SRP + ISP，~80 LOC） |
| **Adapters** | `inferbench/adapters/loadgen/dp_routing.py` | 修改 | 删除 `DPRoutingPolicy` 重导出垫片（消除 DRY-4），仅保留对外部测试兼容的薄封装或迁移调用方直接引用新模块 |
| **Adapters** | `inferbench/adapters/loadgen/httpx_engine.py` | 修改 | 删除 `_execute_httpx` 与 `_execute_urllib` 的无状态路由跳过守卫，改为统一委托 `RoutingExecutor`；`_execute_shard_worker` 接收可序列化 `ShardRoutingContext`（带默认 `None` 保持向后兼容） |
| **Adapters** | `inferbench/adapters/storage/migrations/005_inference_service_routing_fields.sql` & `service_sqlite_repo.py` | 新增/修改 | SQLite 005 迁移脚本与 `service_sqlite_repo.py` 全量 `SELECT`/`INSERT`/`UPDATE` 列更新 |
| **Adapters** | `inferbench/adapters/analysis/report_renderer.py` | 修改 | 使用 `.get(...)` 兼容历史报告；渲染 `dp_routing_owner`、`effective_dp_size`、`dp_rank_distribution`、`dp_rank_fallback_count`、`url_route_fallback_count`、`routing_retry_overhead_ms`、偏斜告警与 `tainted`/`routing_degraded` 横幅 |
| **Interfaces** | `inferbench/interfaces/cli/cmd_atoms.py` | 修改 | 薄参数绑定新增 `--service-id`、`--topology-auto/--no-topology-auto` 及 `--node-id`/`--service-id` 校验，输入边界归一化 legacy `dp_rank_mode`；严守 `<= 800 LOC`（同步监控 `cmd_api.py` 与 `main.py`） |
| **Interfaces** | `inferbench/interfaces/api/routes_services.py` | 修改 | 暴露 6 个持久化字段 + `needs_rediscovery`；补齐 `POST /api/v1/services/{service_id}/rediscover` 响应契约 |
| **Interfaces** | `inferbench/interfaces/dsh_skills/tool_contract.json` & `docs/architecture/inference-optimization/inferbench-agent-skills.md` | 修改 | 同步更新 `--service-id`、`--topology-auto` 与服务 API 字段说明 |

---

## 9. 数据持久化链与 `005_inference_service_routing_fields.sql` DDL

### 9.1 端到端数据流

```text
inference_discovery.py (/server_info > /get_server_info > CLI flags)
  -> ParallelismSpec + compute_effective_dp_size() (domain/topology.py)
  -> topology_service.py (推导 dp_routing_owner, routing_wire_protocol, dp_detection_source, discovered_at)
  -> inference_service_registry.py (构造/更新 InferenceService)
  -> service_sqlite_repo.py (005_inference_service_routing_fields.sql + SELECT/INSERT/UPDATE + to_dict/from_dict)
  -> PlanExperimentUseCase (planning.py: 纯离线查表 + domain.routing_policy.resolve_routing_policy)
  -> [执行前] dp_routing_probe.py (Gate 0 实时细化) -> dp_routing_executor.py (httpx / urllib 共享执行)
```

### 9.2 SQLite 迁移脚本（`005_inference_service_routing_fields.sql`）

SQLite 不支持 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`，迁移执行器必须通过版本记录表（`schema_migrations`）在单事务内保证 `005` 仅执行一次（或在 Python 迁移钩子中以 `PRAGMA table_info(inference_services)` 做幂等守卫）：

```sql
-- 005_inference_service_routing_fields.sql
-- Adds orthogonal DP routing metadata to inference_services with safe defaults for legacy rows.

ALTER TABLE inference_services
    ADD COLUMN dp_routing_owner TEXT NOT NULL DEFAULT 'unknown';

ALTER TABLE inference_services
    ADD COLUMN effective_dp_size INTEGER NOT NULL DEFAULT 1;

ALTER TABLE inference_services
    ADD COLUMN attn_dp_size INTEGER NOT NULL DEFAULT 1;

ALTER TABLE inference_services
    ADD COLUMN routing_wire_protocol TEXT NOT NULL DEFAULT 'none';

ALTER TABLE inference_services
    ADD COLUMN dp_detection_source TEXT NOT NULL DEFAULT 'unknown';

ALTER TABLE inference_services
    ADD COLUMN discovered_at TEXT DEFAULT NULL;

-- One-time backfill of effective_dp_size from legacy dp_size without fabricating routing ownership.
UPDATE inference_services
SET effective_dp_size = CASE
    WHEN dp_size IS NOT NULL AND dp_size > 1 THEN dp_size
    ELSE 1
END
WHERE effective_dp_size = 1 AND dp_detection_source = 'unknown';
```

`inferbench/adapters/storage/service_sqlite_repo.py` 同步更新 `INSERT`、`UPDATE`、`SELECT` 列清单与 `_row_to_service()` 映射，所有新增列读取均带安全默认值。

---

## 10. `ENGINE_CAPABILITY_MATRIX` 与 19 个原子全量映射表

### 10.1 引擎路由能力声明（`inferbench/application/engine_capabilities.py`）

| `LoadGenEngine` | `supports_per_request_dp_routing` | `supports_session_affinity` | 说明 |
| :--- | :--- | :--- | :--- |
| `httpx` | `True` | `True` | 原生支持逐请求 `json_body` / `http_header` rank 注入、`X-Session-Id` 与 `crc32_session_route` |
| `evalscope` | `False` | `False` | 仅聚合级压测，不支持逐请求 DP rank 注入或会话亲和路由 |
| `sglang_bench` | `False` | `False` | 便携包仅支持随机 uniform 流量，不支持客户端显式 DP rank 路由 |
| `vllm_bench` | `False` | `False` | 仅聚合级吞吐压测，不支持逐请求会话亲和路由 |

### 10.2 19 个内置原子实验 `routing_sensitivity` 全量分类

| Atom ID | Profile | `routing_sensitivity` | 默认 `routing_fallback_mode` | 分类依据 |
| :--- | :--- | :--- | :--- | :--- |
| `env_probe_and_liveness` | `env_probe` | `functional_only` | `best_effort` | 节点探活，不涉及推理请求路由 |
| `baseline_smoke` | `smoke` | `functional_only` | `best_effort` | 基础可用性冒烟验证 |
| `prefix_cold_warm_pair` | `prefix_cold_warm` | `session_affinity_required` | `strict` | 冷热前缀缓存命中对比，跨 rank 散列直接失效 |
| `prefix_ratio_matrix` | `prefix_ratio_matrix` | `session_affinity_required` | `strict` | 不同前缀命中率矩阵压测，强依赖同 rank KV 复用 |
| `coding_multiturn_session` | `coding_long_horizon` | `session_affinity_required` | `strict` | 多轮代码会话，依赖同会话上下文 KV 缓存 |
| `coding_branching_tree` | `coding_branching_tree` | `session_affinity_required` | `strict` | 分支树式多轮编码，强依赖前缀树局部性 |
| `spec_decode_code_edit` | `spec_decode_code_edit` | `stateless_load` | `best_effort` | 单轮代码编辑投机解码吞吐/接受率压测 |
| `prefill_decode_interference` | `prefill_decode_interference` | `stateless_load` | `best_effort` | 混合长短请求 P/D 干扰测试，需均匀覆盖各 DP rank |
| `context_length_ladder` | `long_context` | `stateless_load` | `best_effort` | 上下文长度阶梯测试，无多轮会话粘滞要求 |
| `goodput_concurrency_sweep` | `ab` | `stateless_load` | `best_effort` | 并发扫频与 Goodput SLO 测试，需多 rank 负载均衡 |
| `tool_call_structured_gate` | `tool_call_gate` | `functional_only` | `best_effort` | 工具调用 Schema 正确性门禁 |
| `intel_5d_eval` | `intel` | `functional_only` | `best_effort` | 五维智力题库评测，关注答案正确性 |
| `heavy_tail_trace_replay` | `heavy_tail_replay` | `stateless_load` | `best_effort` | 分层重尾分布回放，需均匀打散并发压力 |
| `reasoning_cot_asymmetric` | `reasoning_cot_asymmetric` | `stateless_load` | `best_effort` | 推理链非对称输出压测，无跨请求粘滞 |
| `kv_cache_eviction_thrash` | `kv_cache_eviction_thrash` | `session_affinity_required` | `strict` | KV 缓存池轮转与驱逐测试，需确定性槽位映射 |
| `rag_shared_knowledge_qa` | `rag_shared_knowledge_qa` | `session_affinity_required` | `strict` | 共享文档块冷热 QA，强依赖前缀共享路由 |
| `poisson_burst_arrival` | `poisson_burst_arrival` | `stateless_load` | `best_effort` | 泊松突发到达压力测试，需多 rank 均匀承载 |
| `structured_json_constrained` | `structured_json_constrained` | `functional_only` | `best_effort` | 结构化 JSON 约束解码门禁 |
| `soak_endurance_stability` | `soak_endurance` | `stateless_load` | `best_effort` | 长稳浸泡耐力测试，需全集群均衡覆盖 |

---

## 11. 执行引擎重构与参数化一致性契约

1. **统一 `RoutingExecutor`（消除 `_execute_httpx` / `_execute_urllib` 分叉）**：
   - 将 `_execute_httpx` 与 `_execute_urllib` 中原有的 `not has_session_key and not explicit_dp_cfg` 跳过守卫、手工 header/body 注入与独立重试逻辑全部替换为调用 `RoutingExecutor.execute(request, send_fn)`。
   - 新增参数化一致性单测（`@pytest.mark.parametrize("transport", ["httpx", "urllib"])`），验证两种传输后端在 `json_body`、`http_header`、`session_header_only`、`strict` 3 次熔断与 `best_effort` 单次剥离重试下的行为与指标完全一致。
2. **多进程强类型透传**：
   - `_execute_shard_worker` 新增可选参数 `shard_routing_ctx: ShardRoutingContext | None = None`（全字段为不可变基本类型/元组，天然支持 `spawn` pickling）。
   - 子进程返回局部路由统计字典，父进程通过 `domain.routing_metrics.merge_shard_routing_metrics()` 规约并执行偏斜与 `ABORTED` 判定。

---

## 12. 分阶段 PR 路线图、验证门禁与参考资料

### 12.1 分阶段交付计划

| 阶段 | 覆盖 Gap | 核心交付内容 | 退出门禁（可运行 `pytest` 命令，标注 `[new]`/`[modify]`） |
| :--- | :--- | :--- | :--- |
| **P0：领域策略 + 执行器重构（DRY/SOLID）** | GAP-2, GAP-3, GAP-4 | 新增 `domain/routing_policy.py`、`domain/routing_metrics.py`、`ports/routing_probe.py`、`dp_routing_probe.py`、`dp_routing_wire.py`、`dp_routing_executor.py`、`dp_shard_coordinator.py`；`domain/models.py` 为 `AtomSpec` 添加 `routing_sensitivity` 安全默认值；重构 `httpx_engine.py` 双路径接入 `RoutingExecutor` | `pytest tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_dp_rank_routing.py tests/inferbench/test_dp_routing_conformance.py tests/inferbench/test_dp_shard_coordinator.py tests/inferbench/test_routing_probe.py` |
| **P1：拓扑发现 + SQLite 005 + 计划层绑定** | GAP-1, GAP-2, GAP-5 | `005_inference_service_routing_fields.sql` + `service_sqlite_repo.py`；`domain/topology.py` 单一 `compute_effective_dp_size()`；`inference_discovery.py` 补 `--attn-dp-size`/`--ep` 与 `/server_info` 优先级；`engine_capabilities.py` 双入口共享路由能力检查；`planning.py` 纯离线绑定与全局并发校验；`routes_services.py` 暴露 7 字段 | `pytest tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_collectors.py tests/inferbench/test_engine_capability_matrix.py tests/inferbench/test_planning_topology_routing.py tests/inferbench/test_service_migrations.py tests/inferbench/test_inference_service_registry.py tests/inferbench/test_service_rediscover.py tests/inferbench/test_multinode_and_device_leases.py tests/inferbench/test_topology_routing_acceptance.py` |
| **P2：原子编排 CLI + 报告渲染 + 契约文档** | GAP-5 | `atom_catalog.py`（必要时拆 `atom_definitions.py`）标注 19 原子；`cmd_atoms.py` 支持 `--service-id` / `--topology-auto` 与输入边界归一化；`report_renderer.py` 兼容渲染路由摘要与横幅；同步更新 `tool_contract.json` 与 `inferbench-agent-skills.md`；核验全部 4 个 CI 文件 `<= 800 LOC` | `pytest tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_atomic_experiments.py tests/inferbench/test_cli_and_skills.py tests/inferbench/test_report_routing_summary.py tests/inferbench/test_topology_routing_acceptance.py tests/inferbench/test_agent_skills_sync.py` |

### 12.2 参考资料

1. SGLang DP / DPA / SGLang Model Gateway (SMG) Official Guide: https://sgl-project.github.io/advanced_features/dp_dpa_smg_guide.html
2. SGLang DP Routing & Server Info Issues:
   - https://github.com/sgl-project/sglang/issues/18092
   - https://github.com/sgl-project/sglang/issues/47657
   - https://github.com/sgl-project/sglang/issues/47763
3. vLLM Data Parallel & Expert Parallel Deployment Guides:
   - https://docs.vllm.ai/en/latest/serving/data_parallel_deployment/
   - https://docs.vllm.ai/en/latest/serving/expert_parallel_deployment/
4. EvalScope Benchmark Parameters Reference: https://evalscope.readthedocs.io/en/v1.7.1/get_started/parameters.html
