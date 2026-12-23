# 1222 子文档 3 · DP-Rank 前缀亲和与智算平台 K8s `sglang-router` 架构设计

> **版本**：`v2.1（主推 sglang-router DP-Aware + 免 RBAC Headless DNS Sidecar）` ｜ **生效日期**：2026-12-23
> **适用规格**：`deepseek-v4-flash`（FP8-w8a8，`ctx=262144`）｜ SGLang `0.5.18+dtk2604` ｜ 海光 BW1100（4 卡/Pod；测试集群 2 台 × 8 卡 = 16 卡）
> **关联文档**：[1222 实验总纲（主文档）](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) ｜ [子文档 1 · TP-Only 手册](./1222-sub1-tp-only-tuning-runbook-2026-12-22.md) ｜ [子文档 2 · DP4+EP4 手册](./1222-sub2-dp4ep4-tuning-runbook-2026-12-22.md)
> **文档定位**：本文定义推理服务侧前缀亲和路由的目标架构、智算平台（K8s RBAC 受限）下 `sglang-router` 与多 SGLang Worker 的 Pod/Service 编排、双层健康检查与动态服务发现方案，以及备选引擎内亲和与终局收敛切换手册。

---

## 一、系统分层架构与 AI 网关职责边界

### 1.1 目标分层拓扑（智算平台 K8s + 免 RBAC 动态发现）

```mermaid
flowchart TB
  subgraph APP["Agent Harness / 业务客户端"]
    U["标准 OpenAI /v1/* 请求<br/>透传稳定 X-Session-Id"]
  end

  subgraph GW["AI 网关 / 智算平台入口层（引擎无关 · 零耦合）"]
    G1["1. 路径白名单：仅放行 /v1/*<br/>2. 一致性哈希粘性：按 X-Session-Id 锁定固定 Router Pod<br/>3. 原样透传 X-Session-Id<br/>4. 分上游基础观测"]
  end

  subgraph RTR["sglang-router Deployment（CPU · 跨节点反亲和 · 无需 RBAC）"]
    R1["主容器：sglang-router<br/>--policy cache_aware --dp-aware<br/>近似 Radix 树按 (Pod, DP-Rank) 追踪"]
    S1["Sidecar：dns-worker-sync<br/>轮询 Worker Headless Service DNS A 记录<br/>自动调用 /workers 或 /add_worker & /remove_worker"]
    S1 -->|"127.0.0.1:8000 管理 API"| R1
  end

  subgraph DNS["K8s CoreDNS + Worker Headless Service (clusterIP: None)"]
    H1["dsv4-dp4-workers.<ns>.svc.cluster.local<br/>仅返回 Ready Worker Pod IP 列表"]
  end

  subgraph WRK["SGLang Worker Deployment（4×BW1100/Pod · 2 台 8 卡机可部署 1→4 Pod）"]
    W1["Worker Pod 1 (PodIP_1:8000)<br/>DP Rank 0 | 1 | 2 | 3<br/>startupProbe 10m / preStop 15s"]
    W2["Worker Pod 2 (PodIP_2:8000)<br/>DP Rank 0 | 1 | 2 | 3<br/>startupProbe 10m / preStop 15s"]
  end

  U --> G1
  G1 -->|"ClusterIP / 一致性哈希"| R1
  S1 -.->|"每 5s 解析 Ready Pod IP"| H1
  H1 -.-> W1
  H1 -.-> W2
  R1 -->|"直连 PodIP_1 + X-Data-Parallel-Rank"| W1
  R1 -->|"直连 PodIP_2 + X-Data-Parallel-Rank"| W2
```

### 1.2 AI 网关层标准契约（零引擎耦合）
AI 网关层与底层推理并行拓扑完全解耦——不感知 `dp_size`，不参与 Rank 级计算与重试，仅承担 4 项标准能力：
1. **安全白名单**：对外仅放行 `/v1/*`，严格屏蔽 `/metrics`、`/get_server_info`、`/flush_cache`、`/workers`、`/add_worker`、`/remove_worker`、`/hicache/*`。
2. **Router 副本一致性哈希粘性**：当 `sglang-router` 以多副本高可用部署时，按 `X-Session-Id` 将同一会话始终粘性至同一个 Router 副本，杜绝多份独立内存 Radix 树导致路由分裂。
3. **请求头原样透传**：完整透传 `X-Session-Id` 至上游，不改写请求体。
4. **分上游观测**：按 `upstream=TP-Pool / DP-Pool` 独立采集请求量、错误率、超时、`TTFT`、`TPOT` 及 `usage.prompt_tokens_details.cached_tokens`。

---

## 二、推理服务侧三套架构方案选型矩阵

| 架构方案 | 定位 | 引擎侵入度 | K8s 权限依赖 | 适用场景 | 独立实现文件 |
| :--- | :--- | :---: | :---: | :--- | :--- |
| **方案 1：`sglang-router (--dp-aware)` + Headless DNS Sidecar** | **首选主线**（单 Pod & 多 Pod 统一） | **零侵入**（标准推理镜像） | **零 RBAC**（适配受限智算平台） | **DP4+EP4 单实例跨 Rank + 多实例跨 Pod 全局亲和**；A 池多实例（去 `--dp-aware`）同样复用 | [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml) · [dns_worker_sync.py](./specs/1222/sgl-router/dns_worker_sync.py) |
| **方案 2：引擎内 `prefix_match_bounded`** | **备选兜底** | 轻度（2 个 Python 文件） | 零 | 仅当 `Gate-0B` 证实 `0.5.18+dtk2604` 与 Router `--dp-aware` 协议不兼容，或 `S2d` 热点调优失效时启用 | [prefix_match_bounded.py](./specs/1222/sglang-prefix-match/prefix_match_bounded.py) · [Dockerfile](./specs/1222/sglang-prefix-match/Dockerfile) |
| **方案 3：全量收敛至 `TP-Best`** | **纯 TP4 胜出终局** | 零（单 KV 池架构） | 零 RBAC（复用方案 1 Router） | 同台对决确认 `TP-Best` 全面领先时，扩容多实例 `TP-Best` 前置 `sglang-router --policy cache_aware` | [1221A 部署方案](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) + 方案 1 清单 |

---

## 三、方案 1（首选）：`sglang-router` DP-Aware 与智算平台 K8s 全栈编排

> **完整资产**：[k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml) ｜ [dns_worker_sync.py](./specs/1222/sgl-router/dns_worker_sync.py)

### 3.1 `sglang-router --policy cache_aware --dp-aware` 路由机制
1. **为什么必须显式加 `--dp-aware`**：
   - 未开启 `--dp-aware` 时，`sglang-router` 仅将每个 Worker Pod 视为单一节点，请求落入 Pod 后仍由内部 `DataParallelController --load-balance-method total_tokens` 二次打散到 4 个 Rank，**单 Pod 跨 Rank 缓存命中率下降无法解决**。
   - 开启 `--dp-aware` 后，Router 注册每个 Worker URL（`http://<POD_IP>:8000`）时会调用 `/get_server_info` 探测 `dp_size=4`，将其逻辑展开为 4 个虚拟 Rank 端点（`http://<POD_IP>:8000@0..@3`），在近似 Radix 树中按 `(Pod, DP-Rank)` 粒度维护前缀状态，并在转发时注入 `X-Data-Parallel-Rank` / `routed_dp_rank` 绕过引擎默认轮询。
2. **缓存亲和与负载均衡判定逻辑**：
```text
ROUTE_POLICY (cache_aware + dp_aware):
  // 虚拟端点池：N 个 Ready Worker Pod × 4 DP-Rank = 4N 个独立 KV 节点
  matched_rank, match_ratio = radix_tree.longest_prefix_match(req.prompt)
  min_load = min(node.running_reqs for node in healthy_dp_nodes)

  if match_ratio >= CACHE_THRESHOLD (默认 0.5)
     and matched_rank.running_reqs <= max(min_load * BALANCE_REL (1.5), min_load + BALANCE_ABS (4)):
      return forward_with_dp_rank(matched_rank.pod_url, matched_rank.dp_rank, req)

  target = argmin_load(healthy_dp_nodes)
  return forward_with_dp_rank(target.pod_url, target.dp_rank, req)
```

### 3.2 Kubernetes Pod 与 Service 编排规范（智算平台落地）

#### 1. Worker Pod 编排（SGLang 推理实例）
- **卡与 NUMA 隔离**：独立 `Deployment`，单 Pod 独占 4 张海光 BW1100 且硬绑定同一 NUMA 节点（8 卡宿主机按 NUMA 0 卡 `0–3` / NUMA 1 卡 `4–7` 承载 2 个 Pod）；配置 `Guaranteed QoS`（`requests.memory == limits.memory == 640Gi`），挂载 `emptyDir (medium: Memory, sizeLimit: 32Gi)` 到 `/dev/shm`。
- **池化标签隔离**：必须为同一路由池打唯一稳定标签组合（如 `app: deepseek-v4-flash-worker` + `routing-pool: dp4ep4`），**严禁把纯 TP4、Wave 0 测试臂或故障验证 Pod 混入同一标签**。
- **发布策略防死锁**：
  - 单机/无冗余卡资源时必须使用 `strategy.type: Recreate`（严禁 `RollingUpdate maxSurge=1`，否则新 Pod 申请不到 4 卡会永久 `Pending`）；
  - 跨 2 机有冗余卡槽（如先跑 2 Pod、空余 8 卡）时可使用 `RollingUpdate (maxSurge: 1, maxUnavailable: 0)` 实现零中断滚动。
- **优雅终止防长文截断**：配置 `terminationGracePeriodSeconds: 300` 与 `lifecycle.preStop: ["sh", "-c", "sleep 15"]`。Pod 进入 `Terminating` 时，K8s 立即将其从 Headless Service Endpoints 摘除（CoreDNS 停止返回该 IP），`preStop` 留出 `15s` 窗口供 Sidecar 触发 Router 排空并确保存量 `256K` 长请求平滑收尾。

#### 2. Worker Service 编排（核心铁律：必用 Headless Service）
- **严禁将普通 `ClusterIP` Service VIP 配置为 `sglang-router` 后端**：普通 `ClusterIP` 经 kube-proxy iptables/IPVS 做随机 NAT，会把 Router 精心路由到特定 Pod 的请求再次随机打散，彻底破坏 `cache_aware` 与 `--dp-aware`。
- **正确编排**：为 Worker Pool 创建 **Headless Service（`clusterIP: None`）**，且保持默认 `publishNotReadyAddresses: false`。由此，CoreDNS 对 `<svc>.<ns>.svc.cluster.local` 的 A 记录查询**天然只返回所有 `Ready=True` 且非 `Terminating` 的 Worker Pod IP**。

#### 3. Router Pod 与 Service 编排（高可用与防双树分裂）
- **独立 CPU Deployment**：与 GPU Worker 解耦（`2–4 vCPU, 4–8Gi RAM`），配置 `podAntiAffinity` 跨宿主机分散调度，配置 `PodDisruptionBudget (minAvailable: 1)`。
- **多副本 Radix 树分裂治理（二选一）**：
  - **推荐模式（多副本 + 入口一致性哈希）**：Router 部署 `replicas: 2`（跨 2 台测试机），前置 AI 网关 / 智算平台 Ingress 按 `X-Session-Id` 对 Router Pod IP 做一致性哈希（或前端通过 Router Headless Service 做一致性哈希），确保同会话全部轮次命中同一个 Router 副本；
  - **简化测试模式（单副本快启）**：单 Pod / 双 Pod 调优压测阶段可先设为 `replicas: 1` 消除任何状态分裂变量（Rust Router 进程冷启 `< 2s`），进入多机生产压测阶段再切至 `replicas: 2 + 网关一致性哈希`。
- **Router Service**：对外提供标准 `ClusterIP` Service 暴露 `:8000`（推理流量），`:29000` 仅作集群内 Prometheus 抓取口；**严禁将 Sidecar 管理的控制接口（`/workers`、`/add_worker`、`/remove_worker`）暴露至业务入口**（网关白名单仅放行 `/v1/*`）。

### 3.3 双层健康检查体系（K8s 探针 + Router 主动熔断）

| 检查层级 | 目标组件 | 探针 / 机制 | 路径与参数 | 职责与防坑要点 |
| :--- | :--- | :--- | :--- | :--- |
| **K8s 启动保护** | Worker Pod | `startupProbe` | `GET /health :8000`<br/>`initialDelay: 30s`, `period: 10s`, `failureThreshold: 60`（10 分钟） | 覆盖权重加载 + DeepEP 初始化 + CUDA Graph 捕获（实测 4.5–8 分钟），未通过前不执行 readiness/liveness |
| **K8s 摘流开关** | Worker Pod | `readinessProbe` | `GET /health :8000`<br/>`period: 10s`, `timeout: 5s`, `failureThreshold: 2` | **直接联动 Headless DNS**：仅 `Ready=True` 的 Pod IP 会出现在 Headless A 记录中；禁止使用 `/health_generate` 避免高并发下抢占推理队列 |
| **K8s 死锁恢复** | Worker Pod | `livenessProbe` | `GET /health :8000`<br/>`period: 20s`, `timeout: 10s`, `failureThreshold: 5` | 阈值显著宽于 readiness，防止长上下文重 Prefill 瞬间阻塞导致 kubelet 误杀雪崩 |
| **K8s 入口就绪** | Router Pod | `readinessProbe` | `GET /readiness :8000`<br/>`period: 5s`, `failureThreshold: 2` | 仅当 Router 内已注册至少 1 个健康 Worker 时才返回 `200`，防启动空池接流 |
| **K8s 进程存活** | Router Pod | `livenessProbe` | `GET /liveness :8000`<br/>`period: 10s`, `failureThreshold: 3` | 仅探测 Router 自身进程健康，不因后端 Worker 全部重启而级联重启 Router |
| **Router 主动保护** | Router → Worker | 超时 / 排空 / 熔断 | `--request-timeout-secs 3600`、`--drain-settle-secs 5` + 内置 Circuit Breaker | 覆盖 `180K–256K` 长程生成；在 K8s 探针 10–20s 滞后窗口内快速熔断异常 Pod |

### 3.4 动态服务发现方案（智算平台 RBAC 受限主推 + 开放后升级路径）

#### 主推方案：Headless DNS Sidecar + Router 动态 Worker API（零 RBAC）
针对当前智算平台禁止租户自建 `Role / RoleBinding` 的现状，在 Router Pod 内以 Sidecar 方式运行纯 Python 标准库脚本 [dns_worker_sync.py](./specs/1222/sgl-router/dns_worker_sync.py)（零第三方依赖），工作闭环如下：
1. **周期解析**：每 `5s` 解析 Worker Headless Service 域名（`dsv4-dp4-workers.<ns>.svc.cluster.local`）的全部 IPv4 A 记录，生成期望 Worker 集合 `desired = {"http://<ip>:8000", ...}`。
2. **双代 API 自动探测与兼容**：启动时自动探查 `127.0.0.1:8000`，优先使用新版 REST 接口（`GET/POST /workers`、`DELETE /workers/{url}`），若遇 `404/405` 自动回退经典接口（`GET /list_workers`、`POST /add_worker?url=...`、`POST /remove_worker?url=...`）。
3. **`--dp-aware` 虚拟 Rank 归一化**：Router 开启 `--dp-aware` 后，查询接口可能返回展开后的 `http://<ip>:8000@0..@3`。Sidecar 在集合差集计算前自动剥离 `@<rank>` 后缀归并为基础 Pod URL，防止重复注册或误删。
4. **防抖动与空池护栏**：
   - **新增立即生效**：发现新 Ready Pod IP 立即调用注册接口，15s 内完成纳管并展开 4 个 Rank；
   - **摘除防抖**：某 IP 需连续 `REMOVE_MISS_THRESHOLD=2` 次（`10s`）从 DNS 消失才调用摘除接口，过滤 CoreDNS 瞬时抖动；
   - **空池保护**：当 DNS 异常返回空列表时，默认（`ALLOW_EMPTY_DRAIN=false`）**保留当前已注册池并打印告警**，防止 CoreDNS 闪断误清空全部在线 Worker。

#### 可选升级路径（若后续智算平台放开 Namespace RBAC）
若平台后续允许配置最小权限 `ServiceAccount` + `Role`（授权 `pods`、`services` 与 `discovery.k8s.io/endpointslices` 的 `get, list, watch`），可移除 `dns-worker-sync` Sidecar，直接在 Router 参数追加 `--service-discovery --service-discovery-namespace <NS> --selector app=deepseek-v4-flash-worker,routing-pool=dp4ep4 --service-discovery-port 8000`（参考 YAML 见 [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml) 末尾注释节）。

### 3.5 灰度切流与回退规程
1. **单 Pod 就绪验证**：部署 Worker Headless Service + 1 个 Worker Pod + Router Deployment，确认 Sidecar 日志显示新 Pod 注册成功、Router `/readiness == 200` 且通过 `Gate-0B`。
2. **多 Pod 扩容验证**：将 Worker `replicas` 由 `1 → 2`（单机双 NUMA 8 卡）再扩至 `3–4`（跨 2 机 12–16 卡），确认 Sidecar 自动注册全部 Pod IP，执行 `S5` 弹性演练。
3. **网关灰度切流**：AI 网关配置上游指向 Router Service，按 `10% → 50% → 100%` 灰度观测命中率（`≥ 85%`）、路由额外延迟（`< 2 ms`）与 4/8-Rank 均衡度；异常时网关一键切回直连单 Pod Service。

---

## 四、备选方案：引擎内 `prefix_match_bounded`（`Gate-0B` 失败或热点兜底）

> **实现文件**：[prefix_match_bounded.py](./specs/1222/sglang-prefix-match/prefix_match_bounded.py) ｜ [Dockerfile](./specs/1222/sglang-prefix-match/Dockerfile)

仅在两类场景下触发本方案：① `Gate-0B` 证实 `SGLang 0.5.18+dtk2604` 存在 `--dp-aware` 协议不兼容；② `S2d` 共享 6K System Prompt 下调节 `sglang-router` 阈值仍无法消除热点。

启用本方案时，将单 Pod 内部的 4-Rank 亲和内化至 `DataParallelController`（`--load-balance-method prefix_match_bounded`），多 Pod 跨实例层仍复用方案 1 的 `sglang-router --policy cache_aware`（关闭 `--dp-aware`）+ Headless DNS Sidecar：
- **两级亲和键**：优先哈希网关透传的 `X-Session-Id`（`routing_key`）打散共享大 System Prompt；无会话键时回退严格单调的固定前缀窗口 `input_ids[:aligned(min(len, 2048))]`。
- **按长度分级溢出**：长文（`≥ 8K`）强亲和保护，仅主 Rank 触及 `PER_RANK_MRR` 硬上限时溢出；短文（`< 8K`）在 `primary_load >= 4` 且超过 `max(1.5 × min_load, min_load + 2)` 时积极溢出均衡。
- **回退**：将 `--load-balance-method` 切回 `total_tokens` 重建 Pod。

---

## 五、方案 3：全量收敛至 `TP-Best`（纯 TP4 终局）

当同台背靠背对决确认 **`TP-Best`** 全面胜出时，下线 DP 实例，在 2 台 8 卡测试机（16 卡）上扩容为 `2–4 × TP-Best`（单机 2 Pod 绑定 NUMA 0/1），前置方案 1 的 `sglang-router --policy cache_aware`（无需 `--dp-aware`）+ Headless DNS Sidecar，彻底消除 DP-Rank 路由复杂度。

### 5.1 定量收敛门禁（全部满足即触发收敛）

```text
CONVERGE_TO_TP_BEST IF:
  P0_PASS(TP_Best):
      think_leak == 0 AND ufffd == 0 AND empty_content == 0
      AND num_retracted_reqs == 0 AND hbm_peak <= 92% (green <= 88%)
      AND (A3.lcb45 - TP_Best.lcb45) < 2
      AND parity_burst_c8_32samples == PASS (zero #33614 glitch)
  AND P1_PASS(TP_Best):
      S2b_hot_TPOT_P95 <= 50ms (green <= 45ms) AND hot_hit_rate >= 85%
      AND (if lpm: S3_short_TTFT_P95_delta <= +20%)
  AND DOMINANCE:
      TP_Best.goodput(C<=16) > DP_Prod.goodput(C<=16)
      AND NOT (DP_Prod.hot_TPOT_P95 <= 50ms
               AND (DP_Prod.goodput(C=24..32) >= 1.3 * TP_Best.goodput
                    OR DP_Prod.S2c_KV_wall_advantage >= 30%))
```

### 5.2 五步平滑切换 Runbook
1. **摘流 DP 上游**：AI 网关将 DP 池权重置 `0`，等待 60s 排空并观测 `TP-Best` 稳态运行 15 分钟。
2. **归档并下线 DP 实例**：备份 YAML 后 `scale --replicas=0`，核验 `hy-smi` 残留显存 `< 1%`。
3. **扩容多实例 `TP-Best`**：单机按 NUMA 0（卡 `0–3`）与 NUMA 1（卡 `4–7`，避开故障卡）拉起 `TP-Best` Worker Pod，完成 `/get_server_info` + 双探针 + `Parity-Burst` 验收。
4. **复用方案 1 Router + Headless DNS Sidecar**：Worker Pod 挂接 `routing-pool=tp4` Headless Service，Router 关闭 `--dp-aware` 自动纳管全部 Ready `TP-Best` 实例（单机 8 卡 `8.12M tokens` / 双机 16 卡 `16.24M tokens` 路由池）。
5. **证据仓与台账归档**：封存 `InferBench` 不可变修订 `EXP-2026W52-1221AB:rev2`（`supersedes_summary_sha256` 指向 `rev1`），刷新 `/tuning` 台账并执行 `adopt_experiment`。
