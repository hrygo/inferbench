# 附件：DeepSeek-V4.1-Flash-1214 海光 8×BW1100 物料准备与各方交付清单

> **配套主文档**：`1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md`（`v3.2` 正式发布版）
> **生效日期**：2026-12-24
> **物料准备总则**：① 服务器存量已存在的资产**直接复用，不重复下载或拷入**；② 缺失项以 **10 GB** 为界——`> 10 GB` 或内网受限大件由海光原厂交付，`≤ 10 GB` 由自研侧自行准备；③ **交付时间要求**列留空，按项目排期由各方确认填写。

---

## 一、海光原厂 / FAE 侧交付清单（仅 `> 10 GB` 大件、内网受限镜像与书面参数确认）

| 编号 | 物料 / 事项 | 阶段 | 精确规格与验收标准 | 存量复用 / 交付方式 | 交付时间要求 |
| :---: | :--- | :---: | :--- | :--- | :---: |
| **H1** | **推理容器镜像（内置 `sglang-das`）** | 阶段一（阶段二复用） | 约 20–40 GB；镜像标识 `10.16.1.152:5000/jenkins/model_test_env/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4`（或海光更新版 `1214` 专用镜像），须内置 `/home/sglang/sglang-das/python`。**严禁交付或混用 `1221b` 基础 `0.5.18-dtk26041` 镜像** | 先核验 `docker images --digests`，存在同 Digest 直接复用；缺失时由海光导入目标机或提供内网拉取凭证 | |
| **H2** | **模型权重主体（`1214` 专属）** | 阶段一（阶段二复用） | 数百 GB；ModelScope 模型 `hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram` 完整目录（权重与 Engram 同步 INT4 量化，落盘后须通过 `model.safetensors.index.json` 分片零缺失校验与 `du -sh` 实测）。**严禁混用 HG-235 存量 `1017-FP8`** | 先查 `/models_local` 与 `/data/models`，同版且分片完整直接复用；缺失且无外网带宽时拷入 `/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram` | |
| **H3** | **书面参数与兼容性确认** | 阶段一 | 文本反馈（零大文件），明确三项：① 镜像已合入 `1214-INT4-w4a8-engram`、Radix Cache（Rust `TreeCore` 或 Python 回退）及 DSPARK 并发校验修复（上游 `#34189`）；② 单机 8 卡 `deepep` 所需 `ROCSHMEM_*`、`SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 建议值及 `NCCL_IB_DISABLE=1` 确认；③ 是否需 8 卡专用 `deepep_IntraConfig.json`（及 CLI 加载参数）或额外宿主机挂载（如 `/public`） | 书面文字回复；若需专用 `deepep_IntraConfig.json`（数 KB），提供文件由自研侧落盘 | |
| **H4** | **（可选）1214 FP8 对照镜像与权重** | 阶段二 R6 | 待 `HYGON-AI/inference-cookbook-das` PR #808 / PR #834 合入后，如需执行 R6 FP8 横向对照再触发交付 | 仅在启动 R6 选测项时通知交付，不阻塞阶段一与阶段二 R1–R5 | |

---

## 二、智算平台 / 基础设施运维侧准备清单（专属算力、宿主机内核与网络网关）

| 编号 | 物料 / 事项 | 阶段 | 精确规格与验收标准 | 存量复用 / 交付方式 | 交付时间要求 |
| :---: | :--- | :---: | :--- | :--- | :---: |
| **I1** | **阶段一专属 8 卡服务器** | 阶段一 | 1 台专属机：`dcu-bw1100:8`（卡型须为 `gfx938`）、`CPU ≥ 128C`、`RAM ≥ 512Gi`（建议 `768Gi` 留足加载期 Page Cache 裕度）、`SHM ≥ 64Gi`、数据盘可用 `≥ 1TB` | 从 `ard-dedicated` 池划拨或复用现有空闲 8 卡独占节点 | |
| **I2** | **宿主机驱动、DTK 与内核参数核验** | 阶段一 | ① 核验 `dtk26041` 与 `/opt/hyhal`、`/usr/local/hyhal` 满足 `sf_b075` 要求；② 确认 **2 MiB 透明大页（THP）** 为 `[always]` 或 `[madvise]`；③ 确认容器可配置 `--ulimit memlock=-1:-1` 与 `--ipc=host`；④ 确认 `8000 / 8001 / 29000` 端口无冲突 | **存量 E1 直接复用、不重装**；仅当新机驱动版本偏低或 THP 关闭时由运维调整 | |
| **I3** | **K8s 节点配额与共享内存卷（K8s 模式）** | 阶段一 / 二 | 若走 K8s 编排，确保 `ard-dedicated` 节点可调度 `dcu-bw1100: 8`、`cpu: 128`、`memory: 640Gi`（建议 `768Gi`）及 `emptyDir` `dshm: 64Gi`（计入 Pod cgroup `memory` 配额） | 复用现网免 RBAC Headless Service 命名空间，无需额外集群权限 | |
| **I4** | **阶段二双机同构专属服务器** | 阶段二 | 2 台同构专属机（含阶段一已交付的 1 台，新增 1 台同配机）；两台机硬件卡型、驱动、固件、DTK、THP、镜像与权重须完全一致，用于 Node A（Arm A）与 Node B（Arm B）同窗 A/B 调优 | 阶段一验收通过后扩容至 2 台；镜像与权重优先内网同步 | |
| **I5** | **前置网关会话一致性哈希配置（双活可选）** | 阶段二合池 | 双机合池推荐 `1 Active + 1 Standby`（免改网关）；若采用 2 副本 `sglang-router` 双活，前置 API 网关/Ingress 必须配置基于 `X-Session-Id` 的一致性哈希，禁止无粘性轮询 | 仅在启用双副本双活 Router 时由网关/运维侧配置 | |

---

## 三、自研推理 / 压测工程侧准备清单（`≤ 10 GB` 物料、存量复用与脚本交付）

| 编号 | 物料 / 事项 | 阶段 | 精确规格与验收标准 | 存量复用 / 交付方式 | 交付时间要求 |
| :---: | :--- | :---: | :--- | :--- | :---: |
| **E2** | **`sglang-router` 镜像与 Sidecar 脚本** | 阶段一（Day 1） | 复用 `1222` 已验证通过的 `sgl-router` 镜像与免 RBAC `dns_worker_sync.py` | **存量直接复用，不重复拉取**；核验 `docker images` 可用即可 | |
| **E3** | **InferBench 压测资产与题库** | 阶段一 / 二 | 复用仓库及控制机存量 `intel-question-bank-500`、`S1–S4 / Q1 / T1` 对称测试套件 | **存量直接复用，不重复下载** | |
| **D1** | **`sglang-das` 补丁代码（按需）** | 阶段一 | 数十 MB；仅当 H1 镜像未内置 `/home/sglang/sglang-das/python` 或需合入临时补丁时准备 | 先检查 H1 镜像内置目录，已存在则跳过 | |
| **D2** | **DeepEP 拓扑配置 `deepep_IntraConfig.json`** | 阶段一 | 数 KB；单机 8 卡 DeepEP 拓扑配置文件 | 先查服务器存量 `/models_local/*/ep_config.json` 与 `/data/configs/`；若海光 H3 提供新 JSON 则直接落盘至 `/data/configs/deepep_IntraConfig.json` | |
| **D3** | **模型元信息核验文件** | 阶段一 | `< 10 MB`；`config.json`、`README.md`、`model.safetensors.index.json` | 自研侧自行下载，用于 H2 权重落盘后的分片数量与完整性校验 | |
| **D4** | **评测工具 `evalscope` 及题库缓存** | 阶段一 / 二 | 数百 MB；支持 `gsm8k`、`humaneval`、`math_500`（Level 3）服务化评测 | 先在容器内核验 `python3 -c "import evalscope"`，已装直接复用；缺失由自研侧在线安装或上传离线 `wheelhouse` | |
| **D5** | **启动脚本、K8s 派生清单与 DP8 门禁脚本** | 阶段一 / 二 | 数 KB；包含三项：① Worker/Router 容器启动脚本（全量参数化）；② 基于 `specs/1222/sgl-router/k8s-sgl-router.yaml` 派生的 `k8s-sgl-router-1214-dp8.yaml`；③ 基于 `specs/1222/gate0_and_preflight_1222.py` 派生的 `gate0_and_preflight_1223.py`（适配 `--dp-size 8`、`--model deepseek-v4.1-flash-1214` 与 DP8 臂指纹断言） | 自研侧编写并下发至专属服务器与控制机 | |

---

## 四、跨方交付汇总速览（按阶段）

| 实施阶段 | 海光原厂 / FAE 侧 | 智算平台 / 运维侧 | 自研推理 / 压测工程侧 | 阶段里程碑交付时间要求 |
| :---: | :--- | :--- | :--- | :---: |
| **阶段一（单机跑通与验收）** | H1 镜像、H2 1214 权重、H3 书面确认 | I1 单台 8 卡机、I2 驱动/THP/端口核验、I3 K8s 配额（按需） | E2/E3 存量复用、D1–D5 校验/评测与脚本就绪 | |
| **阶段二（双机 A/B 与合池）** | H4 FP8 对照包（可选 R6） | I4 第 2 台同构 8 卡机、I5 网关一致性哈希（双活可选） | R1–R5 A/B 调优执行、双机合池长稳与 `/tuning` 归档 | |
