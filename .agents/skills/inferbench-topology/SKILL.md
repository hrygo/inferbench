---
name: inferbench-topology
description: InferBench 推理拓扑与逻辑服务治理：查询/刷新硬件互连、容器、并行策略（TP/PP/DP/EP）与 PD 角色全局拓扑、审计 revision 变更及离线镜像只读拓扑；不负责节点部署（转 `$inferbench-fleet`）或遥测曲线与镜像导入导出（转 `$inferbench-observability`）。
---

# InferBench 自动推理拓扑发现与变更治理

对应 Web UI 的 `topology` 与 `services` 视图，**全部动作均可通过 Control Plane HTTP API 完成**（统一以 `tool_contract.json` 为契约），作为实验规划前核验“服务器真实部署形态”的事实依据。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL` 与**自己的个人 Token** `INFERBENCH_TOKEN`；请求头带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约。拓扑查询与从全局拓扑同步服务（`POST /v1/services/sync`）使用个人 Token 即可；**刷新拓扑、拓扑上报、手工登记/修改/删除逻辑服务与 `rediscover`** 会修改共享拓扑或主动探活外部入口，必须使用**管理员个人 Token（`is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**（普通 `user` 个人 Token 返回 `403`）。

## 1. 核心 HTTP API（单真源）

| 动作 | HTTP 端点 | 权限 |
|---|---|---|
| 全局集群推理拓扑图 | `GET /v1/topology/global` | 个人 Token |
| 拓扑变更事件历史 | `GET /v1/topology/changes?node_id=<id>&limit=50` | 个人 Token |
| 全集群即时刷新拓扑 | `POST /v1/topology/refresh-all` | 管理员 Token |
| 单节点拓扑快照 | `GET /v1/nodes/{node_id}/topology` | 个人 Token |
| 单节点即时拉取刷新 | `POST /v1/nodes/{node_id}/topology/refresh` | 管理员 Token |
| 列出逻辑推理服务 | `GET /v1/services`（支持 `source`/`target_kind`/`node_id`） | 个人 Token |
| 查看单个逻辑服务 | `GET /v1/services/{service_id}` | 个人 Token |
| 重新发现服务路由拓扑 | `POST /v1/services/{service_id}/rediscover` | 管理员 Token |
| 登记 / 更新 / 删除逻辑服务 | `POST /v1/services` · `PATCH|DELETE /v1/services/{service_id}` | 管理员 Token |
| 从全局拓扑同步服务 | `POST /v1/services/sync` | 个人 Token |

> 全部参数与请求/响应 schema 见包内 `tool_contract.json`。

> 手动 URL 服务（无节点成员）的 `rediscover` 会直接探测入口 URL 的管理端点；服务不持久化推理凭据，若管理端点返回 `401/403`，可在仅本次请求的 JSON body 中传入可选 `api_key`（只用于本次内存探测，不落盘、不记录、不回显），否则保留原路由元数据并返回鉴权边界告警。

（注：`POST /v1/nodes/{node_id}/topology` 为 Node Agent 内部上报接口，同样仅接受管理员 Token；常规操作使用上述拓扑与服务接口。）

## 2. 拓扑发现与一致性机制

- **Node Agent 探测**：只读 `GET /v1/topology` 采集硬件互连/NUMA、K8s 容器与监听进程，按 PID 聚合多端口单进程，解析 SGLang / vLLM / MindIE 的 `TP`/`PP`/`DP`/`EP`、PD 分离角色、KV 传输后端、bootstrap 端口与模型端点。
- **指纹驱动同步**：注册时强制推送一次拓扑；后续心跳携带稳定排序计算的 SHA-256 `topology_fingerprint`（忽略时间戳与探测耗时），控制面在缺少基线或指纹变化时要求重推，并规范化 loopback 端点为节点注册地址。
- **全局图拼接**：Control Plane `TopologyService` 持久化最新快照、不可变 revision 与有界变更事件，并以 **Union-Find** 按 PD/DP 目标、共享网络与集群提示拼接全局 `InferenceClusterTopology`。

## 3. 实验前拓扑审计 SOP（HTTP API）

```bash
# 1) 刷新全集群拓扑（管理员 Token，可选）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/topology/refresh-all"

# 2) 获取全局拓扑、单节点下钻与近期 revision 变更（个人 Token）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/topology/global"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/topology"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/topology/changes?node_id=<id>&limit=20"
```

规划阶段（`compose` / `plan`）必须以 `GET /v1/topology/global` 与 `GET /v1/nodes/<id>/models` 返回的实际服务端口与模型为准。

## 4. 强制红线

- **服务器无固定角色**：严禁凭节点名或历史记录假设某台机器是 Prefill/Decode/TP4/TP8，先看 `topology-global`。
- **共享拓扑写保护**：刷新拓扑与上报拓扑仅接受管理员 Token；普通使用者只读查询即可。
- **变更必审计**：A/B 对比前若 `topology-changes` 显示目标服务在实验窗口内发生过 revision 变更，必须告知用户并重新确认基准一致性。

## 5. 离线镜像中的服务与拓扑只读查询

- **统一只读命名空间**（数据源自每批次独立只读 `mirror.db`，`mode=ro`，物理隔离于生产表）：
  - 服务列表与详情：`GET /v1/mirrors/batches/{batch_id}/services`、`GET /v1/mirrors/batches/{batch_id}/services/{service_id}`
  - 全局与单节点拓扑：`GET /v1/mirrors/batches/{batch_id}/topology/global`、`GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/topology`
  - 拓扑变更事件：`GET /v1/mirrors/batches/{batch_id}/topology/changes?limit=100`
- **关联跳转**：服务级长期指标与关联实验查询转 `$inferbench-observability`；离线镜像导入、批次切换与只读分析统一位于 `#offline` 任务台，使用 `/v1/mirrors/*` HTTP API。
- **阈值健康传导与视觉语义**：在线与离线只读服务/拓扑均同步传导宿主节点的阈值健康态（预警琥珀 / 告警绯红 / 离线灰，对齐 `IB_THRESHOLDS`）；离线冻结拓扑中 `Unified / Router` 角色条带与图例使用靛蓝色（`--indigo`），与预警/告警语义严格区隔。

## 6. 参考速查

- 拓扑快照字段、变更事件语义与规划防错对照表：[references/topology-schema-and-parsers.md](references/topology-schema-and-parsers.md)
