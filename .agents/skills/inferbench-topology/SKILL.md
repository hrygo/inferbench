---
name: inferbench-topology
description: 查询与刷新 InferBench 节点及集群推理拓扑图（硬件互连/NUMA、K8s 容器、多端口 PID 聚合、SGLang/vLLM/MindIE 并行策略 TP/PP/DP/EP、PD 角色、KV 传输后端与 bootstrap 端口）、审计拓扑不可变 revision 变更事件，并支持在物理隔离离线镜像中只读查询服务明细、全局/节点拓扑与变更历史。在实验规划前确认真实部署形态、排查角色/端点漂移或离线镜像拓扑审计时使用；不负责 SSH 部署节点（转 $inferbench-fleet）或实时/离线遥测曲线与导出导入（转 $inferbench-observability）。
---

# InferBench 自动推理拓扑发现与变更治理

对应 Web UI 的 `topology` 视图，**全部动作均可通过 Control Plane HTTP API 完成**（本机已安装 CLI 时 `inferbench api` 是等价快捷方式），作为实验规划前核验“服务器真实部署形态”的事实依据。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL` 与**自己的个人 Token** `INFERBENCH_TOKEN`；请求头带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约；下文 `inferbench api ...` 仅为本地 CLI 等价快捷方式。拓扑查询使用个人 Token；**刷新拓扑、拓扑上报与逻辑服务变更**会修改共享拓扑图，必须使用**管理员个人 Token（`is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**（普通 `user` 个人 Token 返回 `403`）。

## 1. 核心接口与 CLI 映射

| 动作 | HTTP 端点 | CLI（`inferbench api`，可选） |
|---|---|---|
| 全局集群推理拓扑图 | `GET /v1/topology/global` | `inferbench api topology-global` |
| 拓扑变更事件历史 | `GET /v1/topology/changes` | `inferbench api topology-changes [--node-id <id>] [--limit 50]` |
| 全集群即时刷新拓扑（管理员） | `POST /v1/topology/refresh-all` | `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api topology-refresh-all` |
| 单节点拓扑快照 | `GET /v1/nodes/{node_id}/topology` | `inferbench api node-topology --node-id <id>` |
| 单节点即时拉取刷新（管理员） | `POST /v1/nodes/{node_id}/topology/refresh` | `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api node-topology-refresh --node-id <id>` |
| 列出逻辑推理服务 | `GET /v1/services` | `inferbench api services [--source <s>] [--target-kind <k>] [--node-id <id>]` |
| 查看单个逻辑服务 | `GET /v1/services/{service_id}` | `inferbench api service --service-id <sid>` |
| 重新发现服务路由拓扑 | `POST /v1/services/{service_id}/rediscover` | `inferbench api rediscover-service --service-id <sid>` |
| 登记逻辑服务（网关/多机） | `POST /v1/services` | `inferbench api register-service --service-json <file>` |
| 更新逻辑服务 | `PATCH /v1/services/{service_id}` | `inferbench api update-service --service-id <sid> --service-json <file>` |
| 删除/归档逻辑服务 | `DELETE /v1/services/{service_id}` | `inferbench api delete-service --service-id <sid>` |
| 从全局拓扑同步服务（管理员） | `POST /v1/services/sync` | `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api sync-services` |

> 手动 URL 服务（无节点成员）的 `rediscover` 会直接探测入口 URL 的管理端点；服务不持久化推理凭据，若管理端点返回 `401/403`，可在仅本次请求的 JSON body 中传入可选 `api_key`（只用于本次内存探测，不落盘、不记录、不回显），否则保留原路由元数据并返回鉴权边界告警。

（注：`POST /v1/nodes/{node_id}/topology` 为 Node Agent 内部上报接口，同样仅接受管理员 Token；常规操作使用上述 5 个只读/刷新命令。）

## 2. 拓扑发现与一致性机制

- **Node Agent 探测**：只读 `GET /v1/topology` 采集硬件互连/NUMA、K8s 容器与监听进程，按 PID 聚合多端口单进程，解析 SGLang / vLLM / MindIE 的 `TP`/`PP`/`DP`/`EP`、PD 分离角色、KV 传输后端、bootstrap 端口与模型端点。
- **指纹驱动同步**：注册时强制推送一次拓扑；后续心跳携带稳定排序计算的 SHA-256 `topology_fingerprint`（忽略时间戳与探测耗时），控制面在缺少基线或指纹变化时要求重推，并规范化 loopback 端点为节点注册地址。
- **全局图拼接**：Control Plane `TopologyService` 持久化最新快照、不可变 revision 与有界变更事件，并以 **Union-Find** 按 PD/DP 目标、共享网络与集群提示拼接全局 `InferenceClusterTopology`。

## 3. 实验前拓扑审计 SOP

```bash
# 本机 CLI（可选）：
# 1) 刷新（管理员 Token，经环境变量传递）并获取全局集群拓扑（避免依据过期角色做实验规划）
INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api topology-refresh-all
inferbench api topology-global

# 2) 下钻检查目标节点的硬件互连、并行配置与暴露端口
inferbench api node-topology --node-id <id>

# 3) 检查近期是否发生服务重启、TP/EP 变更或端点漂移
inferbench api topology-changes --node-id <id> --limit 20

# 任意 Agent 远程 HTTP 等价写法（个人 Token）：
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/topology/global"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/topology"

# 拓扑刷新（管理员 Token）：
curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" "$INFERBENCH_CONTROL_URL/v1/topology/refresh-all"
```

规划阶段（`compose` / `plan`）必须以 `topology-global` 与 `inferbench api models --node-id <id>` 返回的实际服务端口与模型为准。

## 4. 强制红线

- **服务器无固定角色**：严禁凭节点名或历史记录假设某台机器是 Prefill/Decode/TP4/TP8，先看 `topology-global`。
- **共享拓扑写保护**：刷新拓扑与上报拓扑仅接受管理员 Token；普通使用者只读查询即可。
- **变更必审计**：A/B 对比前若 `topology-changes` 显示目标服务在实验窗口内发生过 revision 变更，必须告知用户并重新确认基准一致性。

## 5. 离线镜像中的服务与拓扑只读查询

- **独立只读命名空间**（物理隔离于生产表，写入自 `mirror.db` `mode=ro`）：
  - 服务列表与详情：`GET /v1/offline-snapshots/{snapshot_id}/services`、`GET /v1/offline-snapshots/{snapshot_id}/services/{service_id}`（CLI：`offline-services` / `offline-service`）
  - 全局与单节点拓扑：`GET /v1/offline-snapshots/{snapshot_id}/topology/global`、`GET /v1/offline-snapshots/{snapshot_id}/nodes/{node_id}/topology`（CLI：`offline-topology-global` / `offline-node-topology`）
  - 拓扑变更事件：`GET /v1/offline-snapshots/{snapshot_id}/topology/changes`（CLI：`offline-topology-changes --snapshot-id <sid> [--node-id <nid>] --limit 100`）
- **剪枝口径与关联跳转**：离线镜像已剔除虚假监听实例（`pruned_false_instances`）与噪音容器（`pruned_noise_containers`），服务级长期指标时序查询（`offline-service-telemetry`）转 `$inferbench-observability`，服务关联实验（`offline-linked-experiments --service-id <svc_id>`）转 `$inferbench-operator`。

## 6. 参考速查

- 拓扑快照字段、变更事件语义与规划防错对照表：[references/topology-schema-and-parsers.md](references/topology-schema-and-parsers.md)
