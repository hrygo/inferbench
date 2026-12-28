# 拓扑快照结构、服务解析与防错指引

## 1. 节点拓扑快照核心字段（`schema_version: "2.0"`）

| 字段 | 说明 |
|---|---|
| `fingerprint` | 忽略采集时间与耗时的稳定 SHA-256 指纹 |
| `hardware` | CPU/加速卡/NUMA/互连信息（Hygon / Ascend 差异化采集） |
| `k8s` / `containers` | 宿主机 K8s 上下文与运行中容器元信息 |
| `services` | 按 PID 聚合的推理服务列表：框架（SGLang / vLLM / MindIE）、监听端口、模型名、`TP`/`PP`/`DP`/`EP`、PD 角色、KV 传输后端与 bootstrap 端口 |
| `warnings` | 探测受限、权限不足或端点规范化告警 |

## 2. 全局拓扑拼接逻辑

Control Plane 使用 Union-Find 将多个节点上的 `services` 聚合为逻辑推理集群 `InferenceClusterTopology`：
- 关联依据：PD 分离对端地址、DP 通信目标、共享网络提示与集群标记。
- 所有 `127.0.0.1` / `localhost` 端点均规范化为节点注册的 `host_ip`，避免 Pull 刷新导致无效 revision 抖动。

## 3. 实验规划前防错对照

| 风险 | 拓扑核验动作 |
|---|---|
| `load_mode=remote` 错连仅监听 loopback 的端口 | 查看 `services[].endpoint` 绑定地址；若仅 loopback，改用 `local_agent` |
| S1 `2×TP4 vs 1×TP8` 对照拓扑错配 | 从 `services[]` 确认两期实例真实 `TP`/`DP`/`EP` 与 KV 传输配置 |
| 滚动升级导致 A/B 前后混入不同进程 | 核查 `GET /v1/topology/changes?limit=50` 确认两轮运行期间无意外变更事件 |
