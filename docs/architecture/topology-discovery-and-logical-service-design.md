# InferBench 拓扑探测精准化与「物理节点 ↔ 逻辑推理服务（M:N）」三层解耦架构及实施方案

> **状态**：设计方案（已评审修订，Phase 1 实施中） | **适用仓库**：`InferBench`（基线 `main` @ `49bdad9`，已含 PR #29 `feat/p0-metering-routing-offline-e2e`） | **约束口径**：终态工程设计，纯 UTF-8 LF，示例地址仅使用 RFC 5737 `203.0.113.0/24`、`example.invalid` 与 `127.0.0.1`。

---

## 1. 执行摘要与核心原则

当前 InferBench 控制面存在两类叠加问题，阻碍生产多卡/多机/网关场景下的准确压测与观测：

1. **底层探测与全局图拼接存在 8 处精准度缺陷（3 P0 / 3 P1 / 2 P2）**：涉及单机多卡误判为多机（`WORLD_SIZE → nnodes`）、回环 rendezvous 地址与弱特征 PD 导致的错误 Union-Find 合并、同端口多 IP 丢弃与非 K8s 容器漏探、GPU/NPU 物理槽位归属缺失、位置序号 `cls_01` 漂移、K8s 单 Namespace 限制、关键性能参数漏采与 PCIe/NUMA 取模估算。
2. **控制面实体建模错配（物理节点中心 vs 推理服务 M:N）**：`StageSpec`、`Lease` 与 `targeting.py` 均以单个 `node_id` 为唯一锚点，无法原生表达以下三类真实生产拓扑：
   - **1 节点 → N 服务**：单台 8 卡机并行部署两套 4 卡实例（如 GPU `0–3` 与 `4–7`）；
   - **N 节点 → 1 服务**：跨机 TP/PP/DP 或 Prefill/Decode 分离集群（仅锁入口节点会导致其余 N-1 台成员裸奔且遥测/熔断全盲）；
   - **独立网关 / Router / VIP**：入口主机不属于任何物理节点 `host_ip`，现有目标校验直接拦截，且无法联动观测后端节点。

### 四项不可违背的工程不变量

1. **职责分离**：物理节点（`Node`）负责运维、Agent 通信、心跳、硬件拓扑与整机健康；逻辑推理服务（`InferenceService`）成为压测规划、目标校验、原子锁协调、聚合观测与历史趋势的一等公民。
2. **100% 向后兼容**：保留旧版按 `node_id` + `target_urls` 的 API、CLI、`ExperimentPlan` 序列化格式与既有 `get_lease(node_id)` 调用路径；新增字段与表均为增量式可选扩展。
3. **架构与体量硬门禁**：严格遵守 `tests/inferbench/test_clean_architecture_boundaries.py` 依赖方向（`interfaces → application → domain`，`adapters` 仅实现 `ports`）；所有新增/重构模块严格 `≤ 800 LOC`，通过拆分独立模块避免继续膨胀已接近或超过 800 行的存量文件：
   - `inferbench/adapters/collectors/inference_discovery.py`（当前 837 LOC）
   - `inferbench/application/topology_service.py`（当前 823 LOC）
   - `inferbench/application/orchestrator.py`（当前 1572 LOC）
   - `inferbench/interfaces/web_ui/app-nodes.js`（当前 822 LOC）
   - `inferbench/interfaces/web_ui/app-compose.js`（当前 788 LOC）
4. **脱敏与可移植**：所有文本文件保持 UTF-8 LF（无 BOM/CRLF），严禁在仓库代码、测试夹具或文档中写入真实主机名、内网 IP、凭据或个人路径。

---

## 2. 目标三层解耦架构总览

### 2.1 L1 / L2 / L3 分层实体拓扑

```mermaid
flowchart LR
  subgraph L1["L1 物理节点层 (Fleet / Nodes)"]
    N1["node-a (8卡 · NUMA 0/1)"]
    N2["node-b (8卡 · Prefill 节点)"]
    N3["node-c (8卡 · Decode 节点)"]
  end

  subgraph L2["L2 服务实例层 (Node Agent 探测)"]
    I1["inst-a1 · GPU [0,1,2,3] · :30000<br/>attr=smi"]
    I2["inst-a2 · GPU [4,5,6,7] · :30001<br/>attr=smi"]
    I3["inst-b1 · GPU [0..7] · Prefill"]
    I4["inst-c1 · GPU [0..7] · Decode"]
    R1["router-1 · SGLang Router :8000"]
    GW["external-gw.example.invalid"]
  end

  subgraph L3["L3 逻辑推理服务层 (压测目标 / Services)"]
    S1["svc_arm_a (discovered)<br/>1机4卡 · target_kind=direct<br/>dp_size=4 → auto dp_rank"]
    S2["svc_arm_b (discovered)<br/>1机4卡 · target_kind=direct<br/>isolation=device_scoped"]
    S3["svc_prod_pd (discovered)<br/>2机 PD 分离 · target_kind=router<br/>exclusive_nodes=[node-b,node-c]"]
    S4["svc_corp_gw (external_gateway)<br/>target_kind=gateway<br/>dp_routing=off"]
  end

  N1 --> I1
  N1 --> I2
  N2 --> I3
  N3 --> I4

  I1 --> S1
  I2 --> S2
  I3 --> S3
  I4 --> S3
  R1 --> S3
  GW --> S4
```

### 2.2 端到端压测与遥测生命周期

```mermaid
sequenceDiagram
  participant Agent as Node Agents (node-a..c)
  participant Topo as TopologyService
  participant Reg as InferenceServiceRegistry
  participant Plan as PlanExperimentUseCase
  participant Orch as AutonomousRunUseCase
  participant DB as SQLite WAL (leases / runs)
  participant LG as LoadGen (httpx + dp_routing)

  Agent->>Topo: 推送 NodeTopologySnapshot (物理卡号/runtime_config/稳定实例键)
  Topo->>Topo: 过滤回环/弱边的 Union-Find 全局图 + 确定性 cluster_id
  Topo->>Reg: sync_from_global_topology()
  Reg->>DB: 物化/更新 discovered 服务 (保留 user_overrides_json)

  Plan->>Reg: 读取目标 InferenceService (entry_urls, target_kind, members, dp_size)
  Plan->>Plan: validate_service_stage_target() + 冻结 StageSpec 快照与 checksum
  Note over Plan,DB: DRAFT 阶段绝不加锁、绝不发压

  Orch->>DB: BEGIN IMMEDIATE 按字典序对 member_node_ids + device_scope 原子加锁
  Orch->>Agent: 按字典序下发 /v1/lease/acquire (含可选 device_scope，失败逆序回滚)
  Orch->>LG: 依据 target_kind/dp_size 自动注入 dp_routing (direct=auto, gateway/router=off)

  par 扇出遥测与熔断
    Orch->>Agent: 并发 collect_metrics (覆盖全部 member_node_ids 与 /metrics)
    Orch->>Orch: 按 member_devices 切片计算 HBM/算力，任一成员超限立即触发 HBM_LIVE_ABORT
  and 发压执行
    LG-->>Agent: 对 entry_urls 发起受控压测
  end

  Orch->>Agent: 逆序释放 Agent 租约
  Orch->>DB: 释放控制面租约并落盘双口径遥测与结果
```

---

## 3. Part A（Phase 1）：Node Agent 探测与全局拓扑拼接精准化修复

本阶段只修底层探测、物理卡归属与全局图稳定性，不改变现有压测执行契约。为守住 `≤ 800 LOC` 门禁，新增两个专注的纯采集模块：`container_discovery.py` 与 `device_attribution.py`。

| 编号 | 级别 | 问题位置 | 根因 | 修复规则 |
|---|---|---|---|---|
| **A1** | P0 | `inferbench/adapters/collectors/inference_discovery.py:278-283`、`env_topology.py:21-36` | 未传 `--nnodes` 时将 `env_map["WORLD_SIZE"]` 直接赋值给 `nnodes`，导致单机 4/8 卡进程被误判为 `multi_node_tp` 或 `multi_node_dp`（`L190-L194`）；且 `LOCAL_WORLD_SIZE` 未在 `_ENV_ALLOW_EXACT` 白名单中。 | 将 `LOCAL_WORLD_SIZE` 加入 `env_topology.py` `_ENV_ALLOW_EXACT`，并按严格优先级计算 `nnodes`：① 显式 `--nnodes` → ② `LWS_GROUP_SIZE` → ③ `WORLD_SIZE // LOCAL_WORLD_SIZE`（仅两者同时存在、均为正整数且整除时生效）→ ④ 默认 `1`。绝不将裸 `WORLD_SIZE` 当作节点数；跨机规模交由控制面 rendezvous 汇合后确认。 |
| **A2** | P0 | `inferbench/application/topology_service.py:628-683`、`k8s_workloads.py:604` | Rule B 未过滤 `127.0.0.1` / `localhost` / `0.0.0.0` rendezvous（当节点无有效 `host_ip` 或同机双实例共用回环重写地址时会误并）；Rule C 仅凭 `same_model and (p_backend or d_backend)` 强行 `uf.union()`，会误并两套同名模型独立 PD 集群；`k8s_workloads.py` 将低置信度 `app` 标签写入 `cluster_hint`，导致 Rule D 跨机误并。 | ① 新增 `_is_routable_rendezvous_addr(addr)`，Rule B 剔除空主机、`localhost`、`0.0.0.0`、`::`、`127.0.0.0/8`、`::1` 并避免误并同机独立单机实例；② Rule C 仅在存在显式 `cluster_hint` 匹配或已通过 Router `upstream_targets` 联通时执行 `uf.union()`，否则仅输出 `inferred=True` 弱提示边；③ 在 `k8s_workloads.py` 中移除低置信度 `app` 标签向 `cluster_hint` 的回退，确保 Rule D 仅对高置信度键（`inferbench.io/cluster`、`leaderworkerset.sigs.k8s.io/name`、`app.kubernetes.io/instance`）执行跨机合并。 |
| **A3** | P0 | `inferbench/adapters/collectors/inference_discovery.py:641-672` | `_scan_listening_processes` 按单键 `port` 去重（同机不同网卡绑定同一端口会丢弃后者）；非 K8s 环境下 Docker/containerd bridge 容器独立 netns 对宿主机 `psutil` 不可见（仅看到 `docker-proxy`）。 | ① 去重键改为 `(bind_ip, port, pid)`；② 新增 `inferbench/adapters/collectors/container_discovery.py`，对 `probe_k8s_and_containers()` 发现的非 K8s 推理容器（未匹配宿主机监听 PID）基于 `Config.Cmd` + `PortBindings` / 容器网桥 IP 补全候选实例；③ 稳定 `instance_id`：K8s 用 `{node_id}:{namespace}/{pod_name}:{container_name}:{port}`；非 K8s 容器用 `{node_id}:{container_id[:12]}:{port}`；裸机用 `{node_id}:{engine}:{port}`（同端口多 IP 时追加 `:{bind_ip}`）。 |
| **A4** | P1 | `inference_discovery.py:350,784-793`、`k8s_workloads.py:256-275` | 裸机进程 `container=None` 导致 `allocated_devices=()` 且未读 `/proc/<pid>/environ` 白名单；K8s API 从 `resources.limits` 编造 `0..N-1` 虚拟序号，无法区分同机两个各占 4 卡的 Pod 究竟占用 `0–3` 还是 `4–7`。 | 新增 `inferbench/adapters/collectors/device_attribution.py`，按 4 级权威顺序产出 `physical_device_indices: tuple[int, ...]` 与 `device_attribution_source`：① `smi`（`hy-smi --showpids` / `nvidia-smi --query-compute-apps=pid,gpu_uuid` / `npu-smi info`，沿进程树将子 worker PID 归并至监听父 PID）；② `device_mount`（容器挂载 `/dev/nvidia(\d+)`、`/dev/davinci(\d+)`、`/dev/dri/renderD(\d+)`）；③ `env`（严格经 `filter_safe_env()` 读取 `/proc/<pid>/environ` 中 `CUDA_VISIBLE_DEVICES` / `HIP_VISIBLE_DEVICES` / `ROCR_VISIBLE_DEVICES` / `ASCEND_RT_VISIBLE_DEVICES`）；④ 兜底 `k8s_limit_count` 或 `unknown`（在 Phase 3 强制 fail-closed 为整机锁 `exclusive_nodes`）。`domain/topology.py` 的 `InferenceServiceInstance` 保留旧 `allocated_devices` 兼容字段并新增上述两字段。 |
| **A5** | P1 | `inferbench/application/topology_service.py:692-709` | `cluster_id = f"cls_{idx + 1:02d}"` 依赖成员数排序，任意增删实例即漂移互换，不能作为实验、租约或历史对比外键。 | 替换为确定性 `"cls_" + sha256(canonical_identity)[:12]`，规范身份优先级：① `(k8s_namespace, explicit_cluster_hint)` → ② 排序后的 Router/Coordinator `instance_id` 列表 → ③ 排序后的成员 `(node_id, role, primary_port, sorted_models)` 元组。 |
| **A6** | P1 | `inferbench/adapters/collectors/k8s_workloads.py:335,506-508` | 仅列举 Agent 自身所在单 Namespace，漏探部署在独立推理 Namespace 的工作负载。 | 支持环境变量 `INFERBENCH_K8S_NAMESPACES`（逗号分隔多 Namespace，或 `*` 表示全集群列举）；遇 RBAC `403` 时记录结构化 warning 并自动回退至 Agent 自身 Namespace，不中断发现流程。 |
| **A7** | P2 | `inference_discovery.py:52-72,522-541` | `_FLAG_KEEP` 与 `/get_server_info` 漏采关键性能调优参数（如 DP attention、投机解码、调度策略）。 | 扩展采集 `enable_dp_attention`、`enable_dp_lm_head`、`schedule_policy`、`max_running_requests`、`speculative_algorithm`、`speculative_num_steps`、`speculative_eagle_topk`、`speculative_num_draft_tokens`、`speculative_dspark_block_size`、`chunked_prefill_size`、`disable_radix_cache`、`page_size`、`cuda_graph_max_bs`，写入 `InferenceServiceInstance.runtime_config: dict[str, Any]` 并纳入拓扑指纹与 revision diff。 |
| **A8** | P2 | `inferbench/adapters/collectors/env_topology.py:154-176` | GPU→NUMA 映射使用 `numa_nodes[idx % len(numa_nodes)]` 取模猜测，与常见 8 卡机（卡 0–3 在 NUMA 0，卡 4–7 在 NUMA 1）不符。 | 删除取模猜测；优先读取 `/sys/bus/pci/devices/<bdf>/numa_node` 或解析 `smi topo` 输出；无法确定时严格保持 `None`。 |

### Phase 1 新增/变更与单测矩阵

- `tests/inferbench/test_topology_discovery_and_graph.py`：新增 `WORLD_SIZE=4` 单机不误判多机、回环/通配 `dist_init_addr` 不误合并、同名模型无 hint 不强并 PD、`cluster_id` 增删旁路实例后稳定不变、SGLang `/get_server_info` `runtime_config` 完整提取与指纹变更测试。
- `tests/inferbench/test_k8s_topology_discovery.py`：新增多 Namespace 扫描、RBAC 403 回退自身 Namespace、非 K8s Docker bridge 容器补全与同端口双 IP 去重测试。
- 新增 `tests/inferbench/test_device_attribution.py`：覆盖 `smi`（含子进程树归并）、`device_mount`、`env` 白名单解析、`k8s_limit_count`/`unknown` 兜底标记与 PCIe/NUMA `numa_node=None` 语义。

---

## 4. Part B（Phase 2）：逻辑推理服务（`InferenceService`）领域模型、存储与 API 契约

### 4.1 领域模型（`inferbench/domain/inference_service.py`）

零框架、零 I/O 纯 stdlib 定义，与 `domain/topology.py` 平级：

```python
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ServiceSource(str, Enum):
    DISCOVERED = "discovered"              # 由全局拓扑自动物化
    COMPOSITE = "composite"                # 人工编组多节点/多实例
    EXTERNAL_GATEWAY = "external_gateway"  # 外部网关 / VIP（后端成员可选）


class TargetKind(str, Enum):
    DIRECT = "direct"    # 直连推理实例（DP>1 时自动启用 dp_routing）
    ROUTER = "router"    # 引擎内建 Router / Coordinator（关闭客户端 dp_rank 注入）
    GATEWAY = "gateway"  # 外部 AI 网关（关闭客户端 dp_rank 注入，透传路由）


class IsolationPolicy(str, Enum):
    EXCLUSIVE_NODES = "exclusive_nodes"  # 默认：整机独占锁，避免 PCIe/内存带宽/供电串扰
    DEVICE_SCOPED = "device_scoped"      # 显式：仅锁定互不相交的物理卡集合


@dataclass(frozen=True)
class ServiceMember:
    node_id: str
    instance_id: str = ""
    role: str = "unified"                    # unified | prefill | decode | router | gateway
    physical_device_indices: tuple[int, ...] = ()
    device_attribution_source: str = "unknown"  # smi | device_mount | env | k8s_limit_count | unknown
    metrics_urls: tuple[str, ...] = ()


@dataclass(frozen=True)
class LeaseScope:
    node_id: str
    device_scope: tuple[int, ...] | None = None  # None = 整机独占；非空 = 仅锁定指定物理卡号
    service_id: str = ""

    def conflicts_with(self, other: LeaseScope) -> bool:
        if self.node_id != other.node_id:
            return False
        if self.device_scope is None or other.device_scope is None:
            return True
        return bool(set(self.device_scope) & set(other.device_scope))


@dataclass(frozen=True)
class InferenceService:
    service_id: str                          # 稳定主键：svc_<12位hex>
    display_name: str
    source: ServiceSource
    target_kind: TargetKind
    entry_urls: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    architecture: str = "standalone"         # standalone | multi_node_tp | multi_node_dp | pd_disaggregated | gateway
    dp_size: int = 1
    members: tuple[ServiceMember, ...] = ()
    isolation_policy: IsolationPolicy = IsolationPolicy.EXCLUSIVE_NODES
    topology_fingerprint: str = ""
    status: str = "active"                   # active | degraded | stale | archived
    user_overrides: dict[str, Any] = field(default_factory=dict)


def canonical_service_id(source: ServiceSource, canonical_key: str) -> str:
    digest = hashlib.sha256(f"{source.value}:{canonical_key}".encode("utf-8")).hexdigest()[:12]
    return f"svc_{digest}"
```

### 4.2 SQLite 增量迁移（`inferbench/adapters/storage/migrations/004_inference_services.sql`）

仅做增量建表与可空列扩展，不破坏既有 `001_init.sql` / `003_control_telemetry.sql` 表结构：

```sql
-- 逻辑推理服务主表
CREATE TABLE IF NOT EXISTS inference_services (
    service_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('discovered', 'composite', 'external_gateway')),
    target_kind TEXT NOT NULL CHECK (target_kind IN ('direct', 'router', 'gateway')),
    architecture TEXT NOT NULL DEFAULT 'standalone',
    dp_size INTEGER NOT NULL DEFAULT 1,
    isolation_policy TEXT NOT NULL DEFAULT 'exclusive_nodes'
        CHECK (isolation_policy IN ('exclusive_nodes', 'device_scoped')),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'degraded', 'stale', 'archived')),
    entry_urls_json TEXT NOT NULL DEFAULT '[]',
    models_json TEXT NOT NULL DEFAULT '[]',
    user_overrides_json TEXT NOT NULL DEFAULT '{}',
    discovered_snapshot_json TEXT NOT NULL DEFAULT '{}',
    topology_fingerprint TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen_at TEXT
);

-- 服务成员表（表达 1:N 与 N:1 映射）
CREATE TABLE IF NOT EXISTS inference_service_members (
    service_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    instance_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'unified',
    physical_device_indices_json TEXT NOT NULL DEFAULT '[]',
    device_attribution_source TEXT NOT NULL DEFAULT 'unknown',
    metrics_urls_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (service_id, node_id, instance_id, role),
    FOREIGN KEY (service_id) REFERENCES inference_services(service_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_svc_members_service ON inference_service_members(service_id);
CREATE INDEX IF NOT EXISTS idx_svc_members_node ON inference_service_members(node_id);

-- 作用域租约表（支持同节点不相交卡集共存，不破坏旧 leases(node_id) 单表查询）
CREATE TABLE IF NOT EXISTS lease_scopes (
    scope_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    service_id TEXT NOT NULL DEFAULT '',
    run_id TEXT NOT NULL,
    experiment_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL,
    holder TEXT NOT NULL,
    owner_name TEXT NOT NULL DEFAULT '',
    device_scope_json TEXT,        -- NULL 表示整机独占；如 "[0,1,2,3]" 表示分卡锁
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_lease_scopes_node ON lease_scopes(node_id);
CREATE INDEX IF NOT EXISTS idx_lease_scopes_run ON lease_scopes(run_id);
```

> **双表兼容策略**：整机独占锁（`device_scope_json IS NULL`）同时同步写入旧 `leases(node_id)` 表；当同一节点同时持有多个互不相交的 `device_scoped` 锁时，以 `lease_scopes` 为仲裁权威，`get_lease(node_id)` 继续返回主活跃租约记录以兼容既有观察接口，新增 `list_leases_for_node(node_id)` 返回完整锁集合。

### 4.3 物化同步与人工覆盖语义（`inferbench/application/inference_service_registry.py`）

- **`sync_from_global_topology()`**：
  - 将 `TopologyService.get_global_topology()` 的每个稳定 `InferenceClusterTopology`（基于 A5 的确定性 `cluster_id`）映射为 `source=discovered` 的 `InferenceService`；
  - 依据成员角色推断默认 `target_kind`：含 `router`/`coordinator` → `router`，否则 → `direct`；
  - 若 `discovered` 服务在新一轮全局拓扑中暂不可见，按状态机推进：`active → stale`（保留成员快照便于排查），长期缺失（默认超过可配 TTL）再转 `archived`，**绝不物理删除**以保护历史实验关联；
  - **覆盖保护铁律**：每次拓扑同步只刷新 `discovered_snapshot_json` 与未覆盖的派生字段，**严禁覆写 `user_overrides_json`**（如人工重命名的 `display_name`、手工追加的网关/入口 URL、指定的 `isolation_policy` 或覆盖的 `dp_size`）。
- **手工创建**：
  - `source=composite`：用户显式勾选多个节点/实例编组为 1 个逻辑服务（适用于非标负载均衡或无显式 rendezvous 线索的跨机集群）；
  - `source=external_gateway`：注册网关 VIP/域名（如 `https://llm-gw.example.invalid`），`members` 选填——填写后端节点后可联动加锁与采后端卡指标，留空则作为纯黑盒网关压测。

### 4.4 服务感知目标校验（`inferbench/domain/targeting.py`）

- 新增 `validate_service_stage_target(*, service: InferenceService, locked_node_ids: set[str], target_urls: tuple[str, ...], stage_name: str)`：
  1. `target_urls` 中每个 URL 须使用 `http`/`https`，且规范化 `(scheme, host, port)` 必须命中 `service.entry_urls` 或经 `user_overrides` 确认的合法端点（彻底解决 K8s Pod IP、ClusterIP、独立 Router 与外部网关 URL 被拦截的问题）；
  2. `service.members` 中涉及的所有非空 `node_id` 必须全部位于本次 Stage 的 `locked_node_ids` 集合内（防止多节点服务出现半锁漏洞）。
- 当 `StageSpec.service_id` 为空时，原封不动走现有 `validate_stage_target_urls()`，旧 API/脚本零回归风险。

### 4.5 REST API 契约（`inferbench/interfaces/control_api/routes_services.py`）

| 方法与路由 | 说明 | 关键入参 / 出参 | 错误码 |
|---|---|---|---|
| `GET /v1/services` | 列出逻辑推理服务（支持按 `source` / `target_kind` / `status` / `node_id` 过滤） | 返回 `services[]`，每项含聚合锁状态 `active_leases[]` | `401` |
| `GET /v1/services/{service_id}` | 查看单个服务详情、成员列表、物理卡号与可用入口 | 返回完整 `InferenceService` + 成员节点在线态 | `404` |
| `POST /v1/services` | 手工注册 `composite` 或 `external_gateway` 服务 | 请求体含 `display_name`, `source`, `target_kind`, `entry_urls`, 可选 `members[]`, `isolation_policy` | `409`（ID 冲突）/ `422`（URL 或成员非法） |
| `PATCH /v1/services/{service_id}` | 更新人工覆盖项（`user_overrides`：显示名、入口、`isolation_policy`、成员调整） | `discovered` 服务仅允许写 `user_overrides`，禁止伪造探测快照 | `404` / `409`（版本冲突）/ `422` |
| `DELETE /v1/services/{service_id}` | 归档或删除手工服务 | 仅允许删除非活跃锁定的手工服务；`discovered` 服务仅支持标记 `archived` | `404` / `409`（存在活跃租约或禁止删发现项） |
| `POST /v1/services/sync` | 主动触发一次从全局拓扑物化同步 | 返回 `{created, updated, marked_stale}` 统计 | `401` |

---

## 5. Part C（Phase 3）：多节点原子锁、分卡隔离与扇出遥测执行闭环

### 5.1 `StageSpec` 增量冻结字段（`inferbench/domain/models.py`）

在 `StageSpec` 追加以下带默认值的可选字段，在 `PlanExperimentUseCase` 创建 `DRAFT` 时从 `InferenceService` 冻结写入 `plan.json`（保证执行期服务拓扑微调不破坏已确认计划的可复现性）：

- `service_id: str = ""`
- `target_kind: str = ""`（`direct | router | gateway | ""`）
- `member_node_ids: tuple[str, ...] = ()`
- `member_devices: dict[str, tuple[int, ...]] = field(default_factory=dict)`
- `isolation_policy: str = "exclusive_nodes"`
- `service_topology_fingerprint: str = ""`

> 兼容规则：未传 `service_id` 时，`member_node_ids` 自动等价于 `(node_id,)`；传了 `service_id` 时，`node_id` 默认取入口节点（或 `sorted(member_node_ids)[0]`，纯黑盒网关则为空字符串，写入 `plan_targets` 时跳过空 `node_id` 避免主键冲突）。

### 5.2 租约冲突矩阵与 Fail-Closed 锁规则

同一 `node_id` 上的两个租约作用域 `A` 与 `B` 的冲突判定谓词：

```text
conflict(A, B) ⇔ (A.device_scope is None) OR (B.device_scope is None) OR (set(A.device_scope) ∩ set(B.device_scope) != ∅)
```

| 已有租约 \ 新请求 | 整机独占 (`None`) | 分卡锁 `[0,1,2,3]` | 分卡锁 `[4,5,6,7]` |
|---|---|---|---|
| **整机独占 (`None`)** | `409` 冲突 | `409` 冲突 | `409` 冲突 |
| **分卡锁 `[0,1,2,3]`** | `409` 冲突 | `409` 冲突 | **允许并发** |
| **无租约** | 允许 | 允许 | 允许 |

- **Fail-Closed 安全规则**：即使调用方显式请求 `isolation_policy=device_scoped`，只要任意成员的 `device_attribution_source` 为 `k8s_limit_count` / `unknown` 或 `physical_device_indices` 为空，规划与确认阶段一律**强制升级为 `exclusive_nodes`（整机独占锁）**并在 `plan.warnings` 中明确说明原因。
- **防死锁原子加锁**：
  1. 将本次 Run 所有 Stage 涉及的 `member_node_ids` 合并去重并**按字典序排序**；
  2. 在单个 SQLite `BEGIN IMMEDIATE` 事务中校验冲突并一次性写入 `lease_scopes`（整机锁同步写 `leases`）；任一节点/卡位冲突立即回滚并返回 `409 LeaseConflictError`（携带冲突 `node_id`、冲突卡号、占用 `experiment_id`/`owner_name`）；
  3. 按同样字典序向各 Node Agent 发起 `/v1/lease/acquire`（载荷增加可选 `device_scope: list[int] | None`），同步升级 `AgentLeaseWatchdog` 支持同机多条不相交 `device_scope` 租约共存与按 `run_id` 独立续期/回收（注：`device_scoped` 同机并发压测默认走 `CENTRALIZED` 发压；若使用 `LOCAL_AGENT` 需同步放开按 `device_scope` 计数的 `max_concurrent_jobs`）；若第 `k` 台失败，立即按 `k-1..0` 逆序释放已获取的 Agent 租约与控制面事务锁，确保零半锁残留。

### 5.3 扇出遥测与双口径归因（新增 `inferbench/application/service_telemetry.py`）

为避免继续膨胀 `orchestrator.py`（1572 LOC），将多节点采样聚合独立为 `service_telemetry.py`：

- **并发扇出**：Stage 开始前、压测期间周期采样、结束后，并发调用全部 `member_node_ids` 的 `transport.collect_metrics(node, metrics_urls=member_metrics_urls)`；每条样本保留 `node_id`、`instance_id` 与 `role`（`prefill`/`decode`/`unified`）。
- **双口径落盘**：
  1. **服务归因口径（用于安全门禁、实时熔断与实验报告摘要）**：若 `member_devices[node_id]` 非空，仅筛选对应物理槽位 `card_idx in member_devices[node_id]` 的卡级遥测；跨节点聚合 `hbm_peak_pct = max(all_member_scoped_cards)`，任一成员卡触达 `HBM_LIVE_ABORT_PCT (95%)` 立即中止发压并释放全部成员锁；`engine_retracted_delta` 按所有成员 `/metrics` 端点求和，并保留按 `role` 拆分的 `prefill`/`decode` 明细。
  2. **整机审计口径（用于串扰取证）**：完整保留各物理节点的全卡原始采样，并在卡记录上附加 `in_service_scope: bool`，供事后排查同机邻居任务是否造成主机内存带宽、PCIe 或功耗干扰。

### 5.4 与 PR #29 `dp_routing.py` 自动无缝联动

在 `PlanExperimentUseCase` 与 `AutonomousRunUseCase` 构建发压参数时，按冻结的 `StageSpec.target_kind` 自动写入 `dp_routing.resolve_dp_routing()` 实际读取的扁平 `extra_params` 键（除非用户显式覆盖）：

- `target_kind == "direct"` 且服务 `dp_size > 1`：写入 `dp_rank_mode="auto"`、`dp_size=service.dp_size` → 直连压测自动按探测到的 `dp_size` 分配 `routed_dp_rank`；
- `target_kind in ("gateway", "router")`：写入 `dp_rank_mode="gateway"`、`is_gateway=True` → 经由网关或内建 Router 的压测严格不注入客户端 DP rank，同时透传 `X-Session-Id` 避免干扰服务端调度；
- 无 `service_id` 的旧单节点路径：保持 PR #29 现有自动探测逻辑不变。

---

## 6. Part D（Phase 4）：控制台 UI、CLI 与 Agent-First 契约同步

### 6.1 Web UI 改造

- 新增 `inferbench/interfaces/web_ui/app-services.js`（控制在 `≤ 500 LOC`，避免触碰已超 800 行的 `app-nodes.js` 与 `app-compose.js`）：
  - **「推理服务（Services）」一级视图**：卡片化展示逻辑服务，清晰标注拓扑形态徽章（`单机4卡` / `单机8卡` / `多机TP` / `PD分离` / `外部网关`）、物理卡位归属与可信来源（`smi` / `env` / `未归属(整机锁)`）、入口 URL、`direct / gateway / router` 标签、活跃锁状态与「以此服务发起压测」快捷入口；提供「注册外部网关 / 编组多机服务」弹窗。
  - **「算力节点（Nodes）」视图**：保持运维定位（机器注册、Agent 部署、心跳/时钟漂移、整机硬件健康与全卡实时状态），增加「该节点承载的服务」跳转链接。
  - **「编排（Compose）」视图**：目标选择默认切为「选择推理服务（Service）」（选中后自动带出入口 URL、模型、成员节点列表、`dp_routing` 策略与 `/metrics` 端点）；在高级折叠项中保留“按物理节点 + 自定义 URL”的兼容模式。

### 6.2 CLI 与 Agent-First 同步矩阵

- **`inferbench/interfaces/cli/cmd_api.py` 与 `control_client.py`**：新增子命令 `services`、`service <id>`、`register-service`、`update-service`、`sync-services`，为 `plan` 与 `compose` 增加 `--service-id`（保留 `--node-id` 兼容）。
- **契约与文档同步**（按 `InferBench/AGENTS.md` §4）：
  - `inferbench/interfaces/dsh_skills/tool_contract.json`
  - `.agents/skills/inferbench-topology/SKILL.md`
  - `.agents/skills/inferbench-operator/SKILL.md`
  - `.agents/skills/inferbench-fleet/SKILL.md`
  - `docs/architecture/inference-optimization/inferbench-agent-skills.md`
  - `docs/architecture.md`、`inferbench/EGM.md`

---

## 7. 分期 PR 路线、LOC 预算、验证门禁与回退保障

> **前置基线**：PR #29（`49bdad9`）已合入 `main`，当前分支 `feat/topology-logical-service` 已直接基于 `main` 创建，可立即按 **Phase 1 → Phase 2 → Phase 3 → Phase 4** 逐期独立 PR 推进。

| 阶段 | PR 主题 | 涉及核心文件（新增 / 变更） | LOC 策略 | 必跑验收门禁 |
|---|---|---|---|---|
| **Phase 1** | 探测精准化与物理卡归属纠偏 | 新增：`container_discovery.py`、`device_attribution.py`；变更：`inference_discovery.py`、`k8s_workloads.py`、`env_topology.py`、`domain/topology.py`、`topology_service.py` | 抽离新模块后，顺手将 `inference_discovery.py` 与 `topology_service.py` 降至 `< 800 LOC` | `ruff check .`、`pytest` 全量（重点：`test_topology_discovery_and_graph.py`、`test_k8s_topology_discovery.py`、`test_device_attribution.py`、`test_clean_architecture_boundaries.py`） |
| **Phase 2** | `InferenceService` 领域模型、SQLite 迁移与 API | 新增：`domain/inference_service.py`、`migrations/004_inference_services.sql`、`application/inference_service_registry.py`、`routes_services.py`；变更：`domain/targeting.py`、仓储实现与 `control_api/app.py` | 全部新增模块独立控制 `≤ 500 LOC` | 新增 `test_inference_service_registry.py`（覆盖物化同步、覆盖保护、归档生命周期、K8s Pod IP/网关目标校验）+ 架构边界回归 |
| **Phase 3** | 多节点原子锁、分卡隔离与扇出遥测闭环 | 新增：`application/service_telemetry.py`；变更：`domain/models.py`、`application/planning.py`、`application/orchestrator.py`、Node Agent 租约接口 | 保持 `orchestrator.py` 最小增量改动，重逻辑放 `service_telemetry.py` | 新增 `test_multinode_and_device_leases.py`、`test_service_fanout_telemetry.py`（覆盖冲突矩阵、fail-closed 整机锁、半锁回滚、多机 HBM 熔断、`dp_routing` 联动） |
| **Phase 4** | Services Web UI、CLI 与技能契约对齐 | 新增：`web_ui/app-services.js`；变更：`index.html`、`app-compose.js`、`cmd_api.py`、`control_client.py`、`tool_contract.json`、Skills 与文档 | `app-services.js ≤ 500 LOC`，`app-compose.js ≤ 800 LOC` | `node --check inferbench/interfaces/web_ui/app*.js`、`test_agent_skills_sync.py`、`test_cli_and_skills.py`、`test_dsh_closed_loop.py` |

### 回退与兼容性保障

- **数据库可逆**：`004_inference_services.sql` 纯属新增表与索引，不改删旧表列，发生异常时旧版二进制仍可无缝读写 `nodes`、`experiments`、`leases` 等既有表。
- **行为渐进启用**：旧客户端不传 `service_id` 时继续走现有单节点 `node_id` + `exclusive_nodes` 路径；`device_scoped` 必须显式指定且满足物理卡权威归属校验，否则自动 fail-closed 退回整机锁。
- **待评审确认项**：
  1. 默认隔离策略是否保持 **`exclusive_nodes`（性能定标优先，防同机带宽/供电串扰）**，`device_scoped` 仅作为显式 opt-in 开关？
  2. 是否确认等 PR #29 合入 `main` 后按 **Phase 1 → Phase 2 → Phase 3 → Phase 4** 逐期开 PR 推进，还是希望 Phase 1 + Phase 2 合并为一个 PR 交付？
