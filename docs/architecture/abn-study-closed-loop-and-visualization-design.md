# InferBench A/B/N 对照实验全链路闭环与过程/结果可视化

*   **Author:** hrygo
*   **Status:** Proposed
*   **Date:** 2026-12-28

--------------------------------------------------------------------------------

## Overview

InferBench v2.1.0 已在后端具备多臂对照实验（Study）的领域模型、状态机、SQLite 持久化、多臂记分卡（scorecard）与帕累托前沿计算模块，并配套零构建 Web UI、`inferbench.mirror.v2` 离线镜像与 11 个运行时 Agent Skills。但在实际端到端主路径上，从「实验设计」到「产出在线/离线三层对比报告」在多个接口、调度与界面接缝处未形成闭环。

本设计将 A/B/N 对照实验收敛为三部分协同交付：

1. **可用的设计与导入入口**：创建向导接入真实 25 个原子实验与 8 套场景配方，支持按实验臂（Arm）绑定在线服务与启动参数、区分「多服务在线并行/排队」与「同机停服改参重启」，并提供从已完成历史压测记录（Run）事后聚合对比的入口。
2. **单向双模调度闭环与崩溃自恢复**：新增单一幂等调度门面 `StudyScheduler` 统一驱动实验启动、单轮复测推进、门禁放行、波次晋升与终局收敛，兼容物理资源无冲突的自动并行与同机人工切臂的「服务端实时指纹复检 + 二次确认放行」，补齐控制面启动恢复与原地升级活跃门禁拦截。
3. **过程监控态势与在线/离线同构报告**：Study 主界面呈现跨臂阶段进度、实时相对差值（Δ%）、护栏状态灯与门禁诊断，底层单次压测详情与节点监控通过原位抽屉/弹窗及深链直达 `#runs` 与 `#nodes`；默认 4 步主路径止于「结论与报告」（外部变更发布与回滚收纳为可选高级操作），在线 `#studies` 与离线 `#offline`（`mirror.db` 批次物理隔离）共用同一套纯原生 JS/SVG 三层对比报告组件，并在同一交付周期同步 CLI、Control API、`tool_contract.json`（`111 → 114`）与运行时 Skills。

### 核心术语与领域边界

*   **`Study` / `Track` / `Wave` / `Arm`**：多臂对照实验的四层拓扑树。常规双方案（`two_arm_ab`）、多方案矩阵（`multi_arm_matrix`）与单因素消融（`ofat_orthogonal`）使用单轨道单波次；多路线锦标赛（`multi_track_tournament`）包含多条探索轨道、基于 `spawn_rules` 由 `WavePromoter` 自动派生的后续波次，以及跨轨道胜出方案汇集的决赛轨道（`Finals`）。
*   **`Experiment` 与 `Run`**：执行层保持 `1 StudyArm : 1 Experiment : R Run` 归属关系。`Experiment` 承载压测计划（`ExperimentPlan`）与乐观锁版本号（`resource_version`）；`Run` 为单次复测（`replicate_idx = 1..R`）产生的不可变执行记录，包含阶段汇总指标（`summary`）与落盘于 `<run_dir>/requests.jsonl.gz` 的逐请求追踪记录（`RequestTraceRecord`）。`study_arm_runs` 关联表中的 `run_kind` 区分常规复测（`primary`）与终验运行（`s4_verification`），`is_active` 仅标记当前在途未完结运行（终态归档后置 `0`）。
*   **实验臂角色（`ArmRole`）与质量基准臂（`quality_anchor`）**：`arm.role` 取值为 `control`（基线臂）、`candidate`（候选臂）或 `quality_anchor`（质量基准臂，仅运行 `arm.lightweight_atoms` 轻量防降智子集以校验精度基线）；`arm.purpose` 为自由文本实验意图说明。界面可见文案统一将实验臂称为「方案」（「基线方案」「候选方案」「质量基准方案」）。
*   **原子实验与场景配方（`ATOM_CATALOG` / `ATOM_DECLARATIONS`）**：`ATOM_DECLARATIONS` 为领域层 25 个标准原子压测声明注册表，`ATOM_CATALOG` 为应用层组合目录与 8 套多阶段场景配方编排入口。
*   **护栏（`P0` / `P1` Guardrails）与豁免（`Waiver`）**：`P0` 为安全与质量硬否决门禁（任一违背即判定 `DISQUALIFIED`），`P1` 为延迟/吞吐 SLO 分级门禁（红/黄/绿）；`Waiver` 为由创建人或管理员提交的可审计人工豁免记录，受数据库 4 项固定 `WaiverCode` 枚举（含 `COMPARABILITY_ENV_MISMATCH`、`COMPARABILITY_SUITE_MISMATCH` 等）约束。
*   **`s2b_tpot_p95_ms` 与 `S4`**：`s2b_tpot_p95_ms` 指高并发稳态解码阶段（S2b）的每输出 Token 耗时 P95（ms）；`S4` 指面向决赛胜出方案的可选长时浸泡稳定性与超长多轮编码会话终验压测阶段。
*   **受管集群与 `/tuning` 发布协议**：指已配置外部 `/tuning` 接收端点的集群环境，支持对胜出方案执行两阶段幂等采纳（`seal` 封板 → `publish` 发布）与 `rollback` 回滚；未配置外部接收端的集群默认在 `COMPLETED` 正常结束。

## The Problem

源码核查确认，当前 A/B/N 对照实验闭环存在 7 类结构性缺口：

1. **前端详情解析丢弃轨道与实验臂树**：详情接口返回包含 `study`、`resource_version`、`tracks`、`waves`、`arms`、`arm_runs`、`waivers` 的 7 键顶层扁平对象，但前端详情控制器仅提取了 `study` 子对象，导致轨道、波次与实验臂树在界面层丢失。
2. **创建向导与后端领域契约脱节**：前端向导硬编码了 6 个不存在于原子目录的伪原子 ID，备注字段在规格解析时被丢弃，缺少按臂绑定 `service_id`、`cli_params`、`quality_anchor` 角色以及基于历史 `Run` 事后聚合（`POST /v1/studies/aggregate`）的界面入口；OFAT 模式在前端硬编码固定前缀 `arm_id` 导致同库创建第 2 个 OFAT Study 触发主键冲突；静态校验器亦未核验所选原子是否存在于 `ATOM_DECLARATIONS`。
3. **执行推进与崩溃恢复链路缺失**：确认启动路由、门禁恢复方法、单轮运行终态回收与跳过操作均仅更新局部状态，未推进下一待执行臂、未衔接 `WavePromoter`、亦未在全部波次结束后收敛至 `ANALYZING -> COMPLETED`；控制面生命周期钩子未接入启动恢复，门禁看门狗的超时与自动续跑状态仅保存在易失内存中。
4. **同机门禁交互死锁、非 NVIDIA 宿主预检失效与 SSRF 风险**：同机切臂门禁（`WAITING_GATE` / `arm_switch`）在服务端仅持久化令牌哈希且 SSE 广播主动剥离明文 `gate_token`，Web UI 操作者在正常交互路径下无法获取该令牌；预检组件默认回退调用控制面本机 `nvidia-smi` 且要求裸机残余显存 `< 1%`，在 CPU/Hygon DCU/Ascend 910B3 控制面宿主以及模型权重常驻显存的在线服务场景下必然失败，同时运行时驱动仅支持 SGLang；预检路由直接请求客户端传入的任意 `endpoint` URL 构成内网 SSRF；平台升级就绪检查未拦截活跃 Study。
5. **写锁争抢、高频轮询与统计链路断裂**：Study SQLite 仓储对所有只读查询无条件执行 `BEGIN IMMEDIATE` 抢占写锁，叠加执行器每活跃臂 50ms（20 次/秒）轮询与前端无防抖重拉记分卡；单轮运行完成归档时将 `is_active` 置 `0`，而比较器仅过滤 `is_active == 1` 的记录导致真实完成的 `run_id` 无法进入记分卡聚合；执行器下发底层实验时硬编码初始版本号且漏传多项套件参数与 `lightweight_atoms`，未拆分多轮复测（`replicates > 1`）中间态与实验臂终态；记分卡缺少分原子拆解（`per_atom_breakdown`）、护栏逐项对账与单次运行请求级延迟置信区间接线。
6. **过程/结果可视化不足与离线隔离缺失**：运行追踪弹窗仅展示原始 JSON；仓库无独立顶层 `#observe` 视图（实际下钻入口为实验详情抽屉与节点观测弹窗，且实验列表默认隐藏 Study 子实验）；记分卡仅有简表与单张英文散点图；离线导出对照实验（Study）选择器读取了错误的响应键名导致列表恒空；离线镜像导入仍将 Study 及关联记录混入生产主库，缺少 `mirror.db` 批次级物理隔离表、只读接口及 `#offline` 报告子视图，且前端权限判断未屏蔽导入态记录的写控件。
7. **受控模块 LOC 余量不足与契约强耦合**：6 个核心受控 Python 与前端 JS 文件已位于 `767–799 / 800 LOC` 区间，逼近 `800 LOC` 架构门禁上限；工具契约同步门禁对工具总数（现 `111` 项）、固定路由文件名列表、权限装饰模式及多处文档/SVG 数字执行严格静态校验。

## Goals

*   **G1 — 设计与创建闭环**：创建向导动态消费 `/v1/catalog/atoms` 的 25 个真实原子与 8 套配方，支持按臂配置 `service_id`、`cli_params`、`role`（含 `quality_anchor`）与 `purpose`；OFAT 模式改传 `parent_label` 由服务端生成全局唯一 `arm_id`；新增分页勾选已完成 `run_id` 的「对比已有压测记录」页签；`StudyValidator` 校验原子存在于 `ATOM_DECLARATIONS` 且同服务相邻切臂声明了区分参数；界面可见文案统一使用简体中文（实验臂在界面统一称「方案」）。
*   **G2 — 单向双模调度与启动恢复**：新增单向编排门面 `StudyScheduler`，复用既有 `hardware_alignment` 字段统一驱动物理 `(node_ids, device_indices)` 无冲突自动并行、跨服务共享节点排队、严格串行（`same_host_serial`）以及同服务人工切臂门禁；`StudyScheduler` 统一驱动 `replicates = 1..R` 多轮复测推进、`WavePromoter` 波次晋升与 `ANALYZING -> COMPLETED` 收敛；基线 `control` 臂优先派发并在失败时阻断后续新臂派发；接入控制面启动恢复与平台原地升级活跃拦截。
*   **G3 — 安全同机切臂与异构在线预检**：预检接口拒绝客户端非空或不一致的 `body.endpoint`（消除 SSRF）；在线服务冷却检查改为基于遥测快照校验目标引擎空闲度与显存安全线（覆盖 Hygon / Ascend / NVIDIA 在线常驻服务），并复用既有拓扑进程发现与 `/v1/models` 覆盖 `vllm` / `mindie` 指纹核验；同机 `arm_switch` 支持创建人/管理员触发服务端实时指纹重探、展示参数 Diff 并确认放行（保留 `gate_token` 外部脚本回调兼容）。
*   **G4 — 存储并发与统计真源完整性**：`StudySqliteRepo` 拆分只读 WAL 快照连接与写锁事务连接，以底层作业终态异步事件通知替代 50ms 高频轮询，前端对 `study.*` SSE 事件做 `300–500ms` 防抖；修复 `is_active` 聚合过滤与套件参数透传；流式采样既有 `<run_dir>/requests.jsonl.gz` 打通请求级分块 Bootstrap CI，按 `replicates == 1`、`replicates == 2`、`replicates >= 3` 三段规则输出 `rows[].ci`、`per_atom_breakdown` 与 `rows[].guardrail_checks`。
*   **G5 — 过程监控态势与在线/离线同构报告**：在轨道/波次/实验臂卡片内呈现实时阶段进度、相对基线 Δ% 与 P0 护栏状态灯，切臂与异常诊断收敛至门禁卡；在线视图支持原位打开实验详情抽屉与节点监控弹窗并提供 `#runs?exp=` / `#nodes?observe=` 深链；离线 `#offline` 基于 `mirror.db` 新增批次物理隔离的 `mirror_studies` 表、可选冻结 `scorecard_snapshot.json` 与批次作用域只读下钻，与在线 `#studies` 复用同一纯原生 JS/SVG 三层对比报告（决策横幅 + 帕累托前沿与多指标 95% CI 发散条形图双主图 + 可展开记分卡）；默认 4 步主路径止于「结论与报告」。
*   **G6 — 跨入口契约对齐与离线端到端验收**：通过前置无行为变更拆分使全部受控文件维持 `<= 800 LOC`，补齐静态资源打包白名单；在同一交付周期同步 CLI、`tool_contract.json`（`111 → 114`）、`inferbench-study` / `inferbench-observability` Skills 与权威文档/SVG；以 100% 离线端到端与 UI/契约门禁套件验证完整闭环。

## Non-Goals

*   **NG1**：不生成独立单文件 HTML5 周报或单场对外汇报 HTML5 文件（由独立报告 Skill 消费冻结记分卡快照负责）。
*   **NG2**：不将 `/tuning` 生产变更发布作为默认闭环终点，不修改外部 `/tuning` 发布协议，也不新增 K8s / SSH 自动重启推理服务驱动（`managed_k8s` / `managed_ssh` 维持预留边界）。
*   **NG3**：不新增顶层 `#observe` 导航视图，不在 `#studies` 内复制整页单卡遥测时序曲线或原始请求报文视图。
*   **NG4**：不引入前端构建工具链（npm / Vite / Webpack）或新增 `inferbench` 核心强制第三方依赖，不放宽 Clean Architecture 单向依赖、`<= 800 LOC` 或纯 UTF-8 LF 文本约束。

## Open Questions

当前无未决阻塞项。非 SGLang 引擎指纹核验与清缓存降级契约见下文 `## Technical Plan (Architecture)` 中的「同机切臂安全放行与异构预检」；多轮复测归属与请求级延迟追踪流式采样预算见「存储演进、统计真源与复测契约」。

## Critical User Journeys (CUJs)

### CUJ 1：多服务在线自动并行 A/B/N 对照（设计 → 在线三层对比报告）

*   **Given**：集群存在 3 个在线推理服务，分别部署在物理 `(node_ids, device_indices)` 互不重叠的节点上；用户以普通用户或管理员身份登录 Web UI `#studies`。
*   **When**：用户在「新建对照实验 → 新建在线对照」中选择「多方案横向对比」，从真实 25 原子目录勾选测试套件，为基线方案与 2 个候选方案分别绑定对应在线服务与 `cli_params` 说明，执行模式保持默认「无冲突自动并行」（`hardware_alignment="parallel_explore_serial_finals"`），点击「校验并创建」→「环境预检」→「启动对照实验」。
*   **Then**：系统完成静态与在线空闲预检，先确认或并发派发物理资源无交集的方案（零人工门禁打断）；若某候选方案与另一在途方案共享物理节点则自动排队等待租约释放；全部方案与复测轮次完成后自动推进至 `COMPLETED` 并在后台固化默认记分卡，左侧列表归入「已结束」，右侧自动聚焦三层对比报告（L1 推荐结论横幅 + L2 联动帕累托前沿与多指标 95% CI 发散条形图 + L3 可展开记分卡与逐原子明细），主操作按钮为「导出离线对比镜像」（调用 `POST /v1/mirrors/export` 并传入 `study_ids`），可选变更发布收纳于「更多操作 → 变更发布（可选）」。

### CUJ 2：同机停服改参人工切臂串行对照（实时指纹复检 + 零 `gate_token` 放行）

*   **Given**：基线方案 `A0` 与候选方案 `B0` 绑定在同一节点的同一推理服务上（`hardware_alignment="same_host_serial"`），且两方案声明了至少 1 项区分启动参数。
*   **When**：`A0` 执行完毕后，系统自动释放节点独占租约并停驻在「等待切换方案」（`WAITING_GATE` / `arm_switch`）；运维在目标机修改参数并重启服务；创建人在 Web UI 门禁卡点击「重新探测服务指纹」，确认实测配置与预期参数 Diff 全部校验通过后点击「确认已切换，继续运行 B0」（全程无需输入 `gate_token`）。若目标服务停机不可达，或未重启导致实测指纹与预期不匹配，用户尝试放行。
*   **Then**：服务端点不可达时硬阻断返回 `503 NODE_UNAVAILABLE`（不可豁免）；服务可达但参数漂移时默认 Fail-Closed 返回 `409 PREFLIGHT_PARAM_DRIFT` 与字段级 Diff（仅在显式提交绑定目标臂的 `COMPARABILITY_ENV_MISMATCH` 可审计豁免后才允许放行）；指纹匹配后原子放行并派发 `B0`，`B0` 完成后自动收敛至 `COMPLETED` 展示三层对比报告；外部自动化脚本携带签名 `gate_token` 调用 `POST /v1/studies/{id}/resume` 的既有路径保持兼容。

### CUJ 3：基于已完成压测记录事后聚合对比（Retrospective Aggregate）

*   **Given**：控制面已存在 ≥ 2 条处于 `COMPLETED` 状态的历史压测记录（`Run`）。
*   **When**：用户在新建弹窗切换至「对比已有压测记录」页签，分页检索并勾选具体已完成的 `run_id`，指定基线方案（`role="control"`）、候选方案与可选质量基准方案（`role="quality_anchor"`），点击创建并生成报告。
*   **Then**：前端调用 `POST /v1/studies/aggregate`（对不存在的 `run_id` 服务端返回 `404`，且忽略客户端伪造摘要覆盖）持久化聚合 Study，无需重跑压测即输出三层对比报告、同口径可比性状态徽章与护栏对账明细；若存在跨硬件或跨套件差异，界面以中文说明不可比原因并提供可审计豁免入口。

### CUJ 4：过程监控态势、基线失败阻断、崩溃恢复与原位/深链下钻

*   **Given**：一场多方案 Study 正在执行，期间发生基线方案失败或单臂超时，且控制面发生一次进程重启。
*   **When**：用户在 `#studies` 查看各方案实时阶段进度条（如 `3/6`）、核心指标相对基线实时 Δ% 与 P0 护栏灯；对在途或已完成方案点击「查看压测」或「查看节点监控」；对失败方案执行「重试」或「跳过」。
*   **Then**：若基线 `control` 方案失败，系统保持 `RUNNING` 并标记派生状态 `paused_reason="control_failed"` 停止派发后续新方案，避免基线无效时继续消耗集群算力，用户可直接点击「重试」或「跳过」解除阻断；点击「查看压测」原位打开实验详情抽屉并支持 `#runs?exp=<experiment_id>` 深链；点击「查看节点监控」原位打开节点观测弹窗并支持 `#nodes?observe=<node_id>` 深链；控制面重启后自动对账孤儿作业、恢复在途方案监听并续推未完成复测轮次，不遗留僵死状态或孤儿租约。

### CUJ 5：离线镜像导出、多批次物理隔离导入与 `#offline` 同构只读复盘

*   **Given**：在线控制面存在已完成的 Study，用户在离线分析环境（或同一控制面的 `#offline` 工作台）复盘多份历史镜像包。
*   **When**：用户在 Study 报告页点击「导出离线对比镜像」，在导出确认弹窗中确认后下载 `inferbench.mirror.v2` 归档；在 `#offline` 依次导入同一 `study_id` 在两个不同时间点导出的镜像包，打开 `#offline` 批次历史与只读分析中的「A/B/N 对照报告」子 Tab 查看报告并点击方案证据下钻；同时尝试向导入态记录发起写请求。
*   **Then**：两个批次各自在 `<batch>/mirror.db` 的 `mirror_studies` 表中物理隔离保存、互不覆盖（Study 归属的关联 `experiments`/`runs` 不阻断多批次导入），且不混入在线 `#studies` 列表；`#offline` 复用同一报告组件展示完整只读三层对比报告（缺失 `scorecard_snapshot.json` 的旧版归档基于同批次解包目录内的 `run.json` 自动降级重算）；在 `#offline` 点击压测证据或节点监控严格路由至该批次只读摘要抽屉与 `/v1/mirrors/batches/{batch_id}/nodes/{node_id}/observability`，绝不穿透访问生产主库或在线实时节点；界面隐藏全部写控件，后端对任何历史导入记录的写请求在管理员判断前统一返回 `409 IMPORTED_STUDY_READONLY`。

### CUJ 6：CLI / Agent Skills 对等编排与受管集群可选发布出口

*   **Given**：用户通过 `inferbench study` CLI 或已加载 `inferbench-study` / `inferbench-observability` Skill 的 AI Agent 操作对照实验与离线镜像。
*   **When**：执行创建、静态校验、`confirm`、同机实时复检放行（`resume --manual-confirm`）、记分卡查询、离线镜像批次 Study 只读查询，以及在已配置外部 `/tuning` 接收端的受管集群按需执行 `promote`（`seal` / `publish`）或 `rollback`。
*   **Then**：CLI、HTTP API、`tool_contract.json`（`114` 项工具）与 Skills 的参数、角色权限（普通用户可创建与管理本人 Study、管理员可管全部）及错误码完全一致；未配置 `/tuning` 接收端时默认主路径在 `COMPLETED` 正常结束；受管集群按需触发 `seal`/`publish`/`rollback` 时保留完整审计哈希链与崩溃回滚日志保护。

## Technical Plan (Architecture)

### 总体分层与组件职责

遵循单向向内依赖（`domain <- ports <- application <- adapters/interfaces`）、零前端构建链与全部受控模块 `<= 800 LOC` 门禁。新增与拆分后的单个模块目标控制在 `<= 660 LOC`（新增模块约 `110–440 LOC`），并且应用层编排强制采用无环单向依赖（所有外部推进入口统一经由 `StudyScheduler` 向下调用无推进副作用的 `StudyOrchestrator` 与 `ExperimentStudyRunner`）。

```mermaid
flowchart TB
  subgraph IF["interfaces/（交互与契约层）"]
    WUI["Web UI (零构建 JS)<br/>InferBenchStudyRender · InferBenchStudyCharts<br/>InferBenchStudyWizard · app-studies.js · InferBenchOfflineStudies"]
    API["Control API<br/>routes_studies.py + routes_studies_helpers.py<br/>routes_mirrors.py (3 个批次只读 Study 端点)"]
    CLI["CLI & Agent Contracts<br/>cmd_study.py · tool_contract.json (114)<br/>inferbench-study · inferbench-observability"]
  end

  subgraph APP["application/（单向用例与调度层）"]
    WATCH["StudyGateWatcher & JobTerminalBus<br/>门禁超时 / 10s 排队唤醒 / 作业终态异步投递"]
    SCH["StudyScheduler (唯一推进门面)<br/>资源冲突分流 · R 轮复测驱动 · 波次晋升 · 启动恢复"]
    ORC["StudyOrchestrator + study_gate_tokens.py<br/>纯门禁 / 实时复检 / 重试 / 跳过 / 豁免 / S4 原语"]
    RUN["ExperimentStudyRunner<br/>无状态单轮 Run 派发 · 全套件参数映射"]
    SVC["StudyService & StudyValidator<br/>ATOM_DECLARATIONS 校验 · 流式 Trace 记分卡聚合"]
  end

  subgraph PRT["ports/（抽象接口协议）"]
    P["StudyRepoPort · RoutingProbePort (Gate-0 会话亲和探针)<br/>FleetSnapshotPort (离线镜像批次只读快照)"]
  end

  subgraph DOM["domain/（纯模型与策略，零 I/O）"]
    D["study.py · atom_registry.py · policies.py · models.py"]
  end

  subgraph ADP["adapters/（存储 / 预检 / 分析 / 离线镜像）"]
    REPO["SqliteExperimentRepo + StudySqliteRepo (WAL 读写分离)<br/>study_lifecycle_repo.py (complete_arm_run / finalize_arm)"]
    PRE["ArmPreflight + LocalArtifactStore<br/>在线空闲冷却 · 多引擎拓扑指纹 · requests.jsonl.gz 流式采样"]
    CMP["MultiArmComparator & pareto_frontier.py<br/>per_atom_breakdown · guardrail_checks · 三段置信区间"]
    MIR["MirrorExporter / MirrorImporter / SqliteOfflineSnapshotStore<br/>mirror.db mirror_studies · study_bundle 归一化 · 同源脱敏"]
  end

  WUI --> API
  CLI --> API
  API --> SCH & ORC & SVC
  WATCH --> SCH
  SCH --> ORC & RUN & SVC
  SVC & ORC & RUN & SCH --> P
  P --> D
  ADP --> P
  REPO & PRE & CMP & MIR --> D
```

### 双模统一调度与重启恢复

`StudyScheduler` 提供单一幂等调和方法 `advance_study(study_id, trigger=...)`，作为 `confirm`、`resume`、`arm_run_finished`、`skip`、`retry`、`lease_released`（`StudyGateWatcher` 10s 低频扫描唤醒）、`gate_auto_resumed` 与 `lifespan_recover` 的唯一推进中枢，彻底移除 `StudyOrchestrator` 或 `ExperimentStudyRunner` 反向同步回调调度器的循环耦合，并剥离 `StudyOrchestrator.preflight_arm()` 内部隐式派发逻辑。

```mermaid
flowchart TD
  EV["触发事件<br/>confirm / resume / arm_run_finished / skip / retry / lease_released / recover"] --> LOCK["获取 study_id 进程级 RLock<br/>读取最新 StudyBundle"]
  LOCK --> CHK{"存在未完成波次?"}
  CHK -->|"否"| FIN{"多轨锦标赛且未完成 Finals?"}
  FIN -->|"是"| TW["转 WAITING_GATE (TRACK_WINNER)"]
  TW --> UNLOCK["释放 study_id 锁"]
  FIN -->|"否"| DONE["转 ANALYZING -> 锁外后台计算默认 scorecard -> COMPLETED"]
  DONE --> UNLOCK
  CHK -->|"是"| CTL{"control 基线臂<br/>FAILED / DISQUALIFIED?"}
  CTL -->|"是"| PAUSE["保持 RUNNING · 派生 paused_reason=control_failed<br/>停止派发新臂 · 等待人工 retry 或 skip"]
  PAUSE --> UNLOCK
  CTL -->|"否"| PEND{"当前活跃波次存在<br/>未完成 EXECUTING 复测或 PENDING/SWITCHING 臂?"}
  PEND -->|"否"| WAVE{"当前波次全臂已终态?"}
  WAVE -->|"是"| WP["调用 WavePromoter<br/>产生 WAVE_APPROVAL 或激活下一波次"]
  WP --> UNLOCK
  WAVE -->|"否"| UNLOCK
  PEND -->|"是"| RES["按 control 优先与 replicate_idx 顺序评估候选臂<br/>解析物理资源键 (node_ids, device_indices) 与租约忙闲"]
  RES --> CASE{"判定 hardware_alignment 与资源冲突"}
  CASE -->|"物理无交集 且 非 same_host_serial<br/>(或同 service_id 首臂首次执行)"| CLAIM["原子认领置 PREFLIGHT / EXECUTING<br/>并立即释放 study_id 锁"]
  CLAIM --> IO["锁外并发执行预检与单轮 Run 派发<br/>遇 LeaseConflictError 退回 PENDING 排队"]
  CASE -->|"不同 service_id 共享物理节点<br/>(或 same_host_serial 跨服务)"| QUEUE["保持 PENDING 排队<br/>由终态事件或 10s 租约扫描唤醒"]
  QUEUE --> UNLOCK
  CASE -->|"同一 service_id 后续切参臂"| GATE["转 WAITING_GATE (arm_switch) 释放硬租约<br/>落盘 gate_opened_at 与 auto_resume_if_idle"]
  GATE --> UNLOCK
```

核心调度与一致性不变量：

1. **锁内认领、锁外网络 I/O**：per-`study_id` 进程级 `RLock` 仅覆盖内存状态读取与短事务状态认领（`PENDING | SWITCHING -> PREFLIGHT` 或复测轮次认领），在发起任何 HTTP 预检、清缓存或底层实验确认（`_confirm`）之前必须释放该锁，防止单臂探测超时阻塞同 Study 的中止、跳过或其他并行臂的终态回收；状态回写遇到乐观锁冲突时执行最多 3 次指数退避重试（`50–200ms`）。
2. **复用 `hardware_alignment` 单一调度真源**：不新增冗余串行布尔列。`parallel_explore_serial_finals`（向导新建多服务实验默认值，探索波次自动并行、Finals 串行）与 `matched_node_parallel` 在物理 `(node_ids, device_indices)` 无交集时自动并发派发；`same_host_serial`（数据库列默认值，兼作界面「严格串行」与「同一服务换参数」模式）强制逐臂串行。绑定同一 `service_id` 的首个待执行臂在指纹就绪时直接执行，后续同 `service_id` 切参臂进入 `WAITING_GATE (arm_switch)`。
3. **物理资源冲突退化与防跨作业饥饿**：物理资源键优先取目标服务的 `(node_id, device_indices)`；当服务未声明卡级 `device_indices` 或底层未启用卡级 `lease_scopes` 隔离策略（仅使用整机 `node_leases` 独占租约）时，自动退化为整机 `node_id` 互斥。底层 `_confirm` 抢占租约若抛出 `LeaseConflictError` 或 `NodeDrainingError`（如与并发独立压测或 Agent OTA 竞争），将该臂安全退回 `PENDING` 排队而非标记 `FAILED`，并由既有 `StudyGateWatcher` 每 10s 低频扫描唤醒存在排队臂的 `RUNNING` Study。
4. **基线优先与零枚举变更暂停**：同波次含 `control` 基线臂时优先派发基线臂（或确保基线预检通过后再派发同波次并行候选臂）；若 `control` 臂进入 `FAILED` 或 `DISQUALIFIED`，Study 保持 `RUNNING`（不强塞入无对应 `PendingGateKind` 的 `WAITING_GATE`，避免锁死 `retry_arm` 及误触发 4 小时门禁超时强杀），由接口与界面派生 `paused_reason="control_failed"` 冻结后续新臂派发，直到用户执行 `retry` 或 `skip`。
5. **波次晋升与 Finals 激活衔接**：调度器统一扫描 `PENDING | SWITCHING` 可派发臂；当 `resume(TRACK_WINNER)` 放行决赛时，同步将决赛 `DRAFT` Track 与 `PROPOSED` Wave 激活为 `RUNNING` 后交由调度器派发。
6. **零占位表崩溃恢复与升级门禁**：不向 `study_arm_runs` 写入违反既有 `CHECK` 约束的伪状态，也不新增派发意图表。单轮派发在 `_confirm` 前已原子落盘 `study_arms(status='EXECUTING', experiment_id=...)` 并使用确定性幂等键（`study:{sid}:{arm_id}:r{rep}:a{attempt}`，同时向后兼容解析旧格式 `primary|retry:{n}`）。控制面启动按固定次序执行：先结算孤儿作业与过期租约 → 恢复在途活跃 `study_arm_runs` 监听 → 扫描 `PREFLIGHT`、`EXECUTING`（按确定性幂等键反查底层 `runs`/`control_jobs` 补挂或置 `FAILED` 释放租约）、`WAITING_GATE`（恢复持久化 `gate_opened_at` 与 `auto_resume_if_idle`）及 `ANALYZING`（重新触发记分卡收敛至 `COMPLETED`）。平台 `upgrade_readiness()` 拦截所有处于 `PREFLIGHT`、`RUNNING`、`WAITING_GATE`、`ANALYZING` 的活跃 Study 以及存在未完成 `study_rollback_journal` 的外部发布补偿任务。

### 同机切臂安全放行与异构预检

1. **双通道门禁放行（Server-Side Live Attestation）**：
   *   **外部自动化回调通道（兼容保留）**：外部编排脚本仍可通过 `POST /v1/studies/{id}/resume` 提交签名 `gate_token`。
   *   **Web UI / CLI 实时复检通道（零 `gate_token` 交互）**：同一端点支持可选请求体字段 `confirm_mode: "live_reprobe"` 与 `expected_fingerprint_ack: str | None`（前置校验放行无 `gate_token` 分支，强制经过创建人/管理员权限校验、`If-Match`、`Idempotency-Key` 与 `X-Actor` 审计），其中 `expected_fingerprint_ack` 取自前一步只读预检返回的指纹摘要。服务端现场执行有界指纹复检：
       *   **目标端点不可达**：返回不可豁免的硬阻断 **`503 NODE_UNAVAILABLE`**，严禁通过豁免放行不可达服务空占节点租约；
       *   **服务可达但实测参数与预期漂移**：默认 Fail-Closed 返回单一状态码 **`409 Conflict`（错误码 `PREFLIGHT_PARAM_DRIFT`）** 及字段级 Diff；仅当用户已针对该 `arm_id` 显式提交 `WaiverCode.COMPARABILITY_ENV_MISMATCH` 可审计豁免（在 `reason` 中固化预期与实测指纹摘要）时才允许放行；
       *   **实测指纹匹配**：写入 `preflight_report` 与审计事件，原子转换状态并交由 `StudyScheduler.advance_study()` 派发目标臂。
   *   **只读预检探针**：`POST /v1/studies/{id}/arms/{arm_ref}/preflight?dry_run=true` 调用独立无副作用只读方法（保持既有 `run_preflight() -> list[PreflightCheck]` 返回签名不变以兼容存量调用方），返回 `{passed, checks, observed_server_info, observed_fingerprint_hash, param_diff}`，直接驱动门禁卡「重新探测服务指纹」与参数对比表。
2. **消除 SSRF 与协议白名单**：预检路由收到非空且与 `service_registry.get_service(arm.service_id)` 服务端解析入口不一致的 `body.endpoint` 时，统一返回 **`422 Unprocessable Entity`** 拒绝；所有服务端解析出的探测地址强制校验 `http` / `https` URL 协议白名单。
3. **异构在线服务空闲冷却与多引擎指纹对齐**：
   *   **在线常驻服务冷却语义**：彻底移除控制面本机 `nvidia-smi` 子进程回退，注入基于遥测库的节点/卡级快照查询（新鲜度门槛 `<= 60s`，缺失或超时安全返回 `None` 转 `COOLDOWN_UNKNOWN`）。对绑定在线常驻服务的实验臂，冷却检查核验目标 `(node_id, device_indices)` **无在途请求负载且处于显存安全线内**（`engine_running_requests == 0`、`engine_queue_depth == 0`、`hbm_peak_pct < 95%` 且节点无冲突租约），而非要求常驻模型卸载至 `< 1%` 裸机显存（`< 1%` 仅用于停服裸机清场检查）。
   *   **多引擎拓扑进程发现复用**：不重复造轮子手写独立探测栈，为 `vllm`、`mindie` 等非 SGLang 引擎提供通用 OpenAI 兼容运行时驱动，直接复用所属 Node Agent 既有拓扑与进程发现采集到的最新进程 `pid`、`started_at`、启动命令行参数及健康状态（隔离网段不可直连时校验 `<= 60s` 新鲜拓扑快照），叠加可达时的 `/v1/models` 模型标识核验；对纯远端无 Agent 托管端点无法经 HTTP 观测的参数键显式归类为 `UNOBSERVABLE_BY_ENGINE` 供人工核对。
   *   **统一投影指纹哈希与非空基线键**：`ArmPreflight`、`live_reprobe` 与 `StudyGateWatcher`（`auto_resume_if_idle` 在节点空闲且连续 `stable_match_count` 次指纹一致时触发续跑并回调 `StudyScheduler`）共享同一投影指纹哈希函数：始终包含必核基线键（`model_id` 与引擎类型）叠加 `arm.cli_params` / `arm.effective_server_info` 显式声明键（避免因未声明 `cli_params` 触发空指纹死锁，同时由 `StudyValidator` 强制校验同 `service_id` 相邻切臂必须声明至少 1 项差异参数）。
   *   **清缓存降级契约**：SGLang 继续要求 `/flush_cache` 成功；无原生清缓存端点的引擎（`vllm` / `mindie`）返回非阻塞 `PreflightCheck("flush_cache", True, "CACHE_FLUSH_UNSUPPORTED", ...)`，并在 `preflight_report` 与报告可比性提示中显式展示前缀缓存残留提示。

### 存储演进、统计真源与复测契约

1. **SQLite WAL 读写分离与零 `.sql` 文件幂等加列**：
   *   `StudySqliteRepo` 区分只读连接与写事务连接：全部只读查询使用 WAL 快照读，**禁止**开启 `BEGIN IMMEDIATE`；写操作在共享写锁内开启 `BEGIN IMMEDIATE`。
   *   不新增任何 `StudyStatus` / `ArmStatus` / `PendingGateKind` / `WaiverCode` 枚举值，保障控制面 60s 原地升级自动回滚安全。
   *   遵循主库既有增量演进惯例，在 `SqliteExperimentRepo._init_schema()` 中通过 `_ensure_column()` 对 `studies` 表幂等补齐 `gate_opened_at` 与 `auto_resume_if_idle` 两列（无需新建独立 `.sql` 迁移文件，彻底避免存量库二次执行 `ALTER TABLE` 报错）。
2. **`StudyScheduler` 驱动多轮复测与完整参数透传**：
   *   将单次复测完成与实验臂终态拆分为两个仓储原语：`complete_arm_run` 仅闭合当前 `(arm_id, attempt_no, replicate_idx, run_kind)` 运行记录并置 `is_active = 0`，保持实验臂处于 `EXECUTING`；当已完成的不同 `replicate_idx` 达到 `suite_spec.replicates` 时，由 `finalize_arm` 汇总全部轮次结果并将实验臂置为 `COMPLETED`（若第 `k < R` 轮运行失败则立即短路终止实验臂为 `FAILED`，后续 `retry-arm` 仅补跑缺失或失败的 `replicate_idx`）。
   *   `ExperimentStudyRunner` 保持为无状态单轮派发器，每次动态读取最新 `Experiment.resource_version`（同步修复常规运行与 `S4` 终验运行），完整映射套件参数至 `compose_experiment_spec` 的 `execution_policy` 与 `overrides`，对 `role == "quality_anchor"` 方案下发 `arm.lightweight_atoms` 子集，并从已注册服务成员卡数求和提取 `total_allocated_gpus`（作为单卡有效吞吐 `goodput_tok_s_per_gpu` 的分母）。
3. **流式采样既有 `requests.jsonl.gz` 与三段式置信区间**：
   *   **零双份 Trace 存储与无状态后台预计算**：不向 SQLite 写入请求级 Trace 副本，也不在 `StudyService` 引入易产生多维键脏读的进程内 LRU 缓存。由 `LocalArtifactStore` 直接流式读取既有 `<run_dir>/requests.jsonl.gz`，按阶段（`stage_id`）执行确定性有界蓄水池采样（每阶段上限 `<= 2,000` 条请求样本，单 Run 内存与快照预算 `<= 128 KiB`），按请求模板（`template_id`）分块供 `request_block_bootstrap_ci()`（`n_resamples=500`，单次计算 `< 150ms`）消费；在 `ANALYZING -> COMPLETED` 后台线程预计算默认记分卡，按需 HTTP 重算放入工作线程执行避免阻塞事件循环 GIL。当非 `httpx` 发压引擎或离线旧归档无逐请求 Trace 时，自动降级为无误差棒展示。
   *   **统一三段式置信区间规则（`MIN_REPLICATE_BOOTSTRAP = 3`）**：
       *   `replicates == 1`：延迟指标（`ttft_p95_ms`、`tpot_p95_ms`、按稳态阶段过滤的 `s2b_tpot_p95_ms`）走请求级分块 Bootstrap 输出 95% CI（`ci_method="request_block_bootstrap"`）；吞吐指标（`goodput_tok_s_per_gpu`）显式标注 `ci_method="single_sample"`（界面提示「单次采样，复测 ≥ 3 次开启吞吐置信区间」）；
       *   `replicates == 2`：延迟指标继续输出 `ci_method="request_block_bootstrap"`；吞吐指标标注 `ci_method="insufficient_replicates"`（界面提示「复测 2 次，复测 ≥ 3 次开启吞吐置信区间」）；
       *   `replicates >= 3`：延迟与吞吐指标全量输出跨轮次成对 Bootstrap 95% CI（`ci_method="paired_replicate_bootstrap"`）。
   *   **记分卡纯追加向后兼容扩展**：修复比较器按各 `replicate_idx` 聚合最新 `COMPLETED` 运行（移除错误的 `is_active == 1` 过滤）；在保留既有 `rows[].verdict`、`rows[].p0_violations`、`rows[].comparison` 结构不变的前提下，纯追加 `per_atom_breakdown[]`（逐原子各方案指标与相对基线 `delta_pct`，同步修正 `stage_filter` 过滤）、`rows[].guardrail_checks[]`（`{name, tier, passed, level, actual, threshold, unit}`）与标准化 `rows[].ci`。

### 离线镜像批次物理隔离

```text
inferbench.mirror.v2 归档（保持顶层 schema 版本不变）
  ├── studies/{study_id}/
  │     ├── study_bundle.json          (既有，经同实例 DeterministicAnonymizer 脱敏)
  │     └── scorecard_snapshot.json    (新增可选，含 snapshot_schema_version: 1 与同源脱敏记分卡)
  └── experiments/{exp_id}/runs/{run_id}/run.json  (既有，批次解包目录内不可变 Run 摘要)
                │
                ▼ MirrorImporter（前置归一化写入批次隔离 mirror.db，不再写入主库 studies 表）
        <batch_dir>/mirror.db
          ├── mirror_nodes / mirror_services / mirror_topology / ... (既有)
          └── mirror_studies (新增)
                ├── study_id (PRIMARY KEY, 批次内唯一，跨批次物理隔离互不覆盖)
                ├── name / status / topology_mode
                ├── payload_json    (统一归一化后的标准 StudyBundle 对象 JSON)
                └── scorecard_json  (冻结记分卡；缺失快照时导入期读同批次 run.json 重算固化)
```

*   **双格式 Bundle 归一化与自包含降级重算**：导出侧现行 `study_bundle.json` 为原始 SQLite 行结构（嵌套 `*_json` 字符串与整型布尔值），导入器在构建 `mirror.db` 前统一将其（及标准领域字典）归一化为 `StudyBundle` 标准结构写入 `mirror_studies.payload_json`；`scorecard_snapshot.json` 顶层包含 `"snapshot_schema_version": 1`、`generated_at`、`inferbench_version`，并强制复用本次导出同一个 `DeterministicAnonymizer` 实例与 `SecretLeakBlockedError` 扫描。若导入旧版无 `scorecard_snapshot.json` 的归档，导入器直接读取同批次 `<batch_dir>/experiments/*/runs/*/run.json` 重算固化至 `scorecard_json`（标注 `scorecard_source: "recomputed_fallback"`）；若查询升级前已存在且不含 `mirror_studies` 表的旧批次 `mirror.db`，存储层按需直接读取同目录 `<batch_dir>/studies/*/study_bundle.json` 与 `experiments/*/runs/*/run.json`（若归档本身无 Study 则返回 `200 {"studies": [], "count": 0}`），全程零生产主库耦合、零额外汇总表。
*   **多批次同 `study_id` 无冲突导入**：导入多份含相同 `study_id` 的历史时间点镜像时，`mirror_studies` 按批次完全隔离；归属 Study 的关联 `experiments`/`runs` 在生产主库台账遇到重复主键时按静默跳过处理，既不因 `error` 策略阻断批次导入，也不覆盖既有主库记录；`MirrorImportResult.imported_studies` 统计成功写入本批次 `mirror_studies` 的 Study ID。
*   **3 个新增批次只读端点**（全部已认证用户可读，统一包裹 `{"data_scope": "offline_mirror", "readonly": true, "batch_id": ...}`）：
    *   `GET /v1/mirrors/batches/{batch_id}/studies`
    *   `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}`（响应内嵌取自同批次 `run.json` 的只读 `run_summaries`，供离线界面原位查看方案压测摘要，无需请求生产主库）
    *   `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}/scorecard`（支持可选 `baseline_arm_ref` 与 `stage_filter`；L2 坐标轴切换与 L3 逐原子展开在前端基于快照直接零请求投影，仅切换 `baseline_arm_ref` 时触发批次本地重算）
*   **单轨列表与前置只读硬门禁**：不向 `GET /v1/studies` 增加冗余 `?origin=` 查询参数，在线列表直接固定返回 `origin='local'` 记录；控制面全部 Study 写路由的权限检查函数在判断管理员身份**之前**先核查记录来源，对任何历史遗留 `origin == "imported"` 记录无条件返回 **`409 Conflict`（`IMPORTED_STUDY_READONLY`）**，对非创建人且非管理员返回 **`403 Forbidden`**。

### 前端零构建模块化、可视化与深链协议

1. **7 键顶层扁平对象适配与显式全局命名空间**：新增零构建模块通过显式全局命名空间（`globalThis.InferBenchStudyRender`、`globalThis.InferBenchStudyCharts`、`globalThis.InferBenchStudyWizard`、`globalThis.InferBenchOfflineStudies`）与 `StudyViewContext` 上下文契约通信，正确解析详情接口返回的 7 键顶层扁平对象重建轨道/波次/方案树。
2. **三页签创建向导**：
   *   页签 1「新建在线对照」：直接消费 `catalogCache`（25 真实原子 + 8 套配方），提供 4 类中文场景选择卡；每方案独立配置 `service_id`、`role`（含 `quality_anchor`）、关键 `cli_params` 与 `purpose`；OFAT 模式前端传入 `parent_label`，由后端统一生成跨 Study 唯一 `arm_id` 并绑定父方案；执行模式开关直接读写 `hardware_alignment`（「无冲突自动并行」 vs 「严格串行」），非锦标赛模式默认隐藏轨道/波次概念。
   *   页签 2「对比已有压测记录」：支持分页检索并勾选 ≥ 2 条已完成 `Run`（精确到 `run_id`），指定基线方案（`role="control"`）、候选方案与可选质量基准方案，调用 `POST /v1/studies/aggregate`。
   *   页签 3「YAML / JSON 导入」：与可视化表单双向同步，服务高级用户与 Agent 规格粘贴。
3. **过程监控态势与 3 步门禁卡**：
   *   主流程进度条固定为 **4 步**：`1. 方案设计 → 2. 环境预检 → 3. 对照执行 → 4. 结论与报告`。`COMPLETED` 归入左侧「已结束」筛选并在打开时自动聚焦「对比报告」页签；可选变更发布与回滚收纳至「更多操作 → 变更发布（可选）」。
   *   对 `study.*` SSE 事件执行 `300–500ms` 防抖合并；在轨道/波次/方案卡片内嵌实时阶段进度（如 `3/6`）、相对基线实时 Δ%、P0 护栏状态灯及按当前状态裁剪的操作按钮；前端变更权限判断显式屏蔽 `origin === "imported"`。
   *   门禁卡收敛为 3 步清单（预期 vs 实测参数 Diff →「重新探测服务指纹」→「确认已切换，继续运行」），界面隐藏 `gate_token` 输入框与手写 JSON 波次审批框（波次审批改为可视化方案勾选卡）。
4. **在线/离线同构三层对比报告与严格隔离下钻**：
   *   **L1 顶层决策横幅**：中文推荐结论摘要（单一胜出 / 分场景互补并发切分点 / 结论未决 / 护栏否决，直接呈现记分卡自动判定的胜出方案）、置信区间方法说明与同口径可比性状态徽章；在线模式主操作按钮为「导出离线对比镜像」（`POST /v1/mirrors/export`）。
   *   **L2 联动双主图**（纯原生 SVG + 双向悬停高亮注册表，单次展示上限 `<= 50` 个方案）：左图为交互式**帕累托前沿图**（支持切换延迟指标轴、中文量纲、`↗ 更优` 方向指引、SLO 红黄阈值线与虚线超限参考点）；右图为**多指标相对基线偏离与 95% CI 发散条形图**（同时呈现 TTFT P95、TPOT P95、S2b TPOT P95 与单卡有效吞吐相对基线的 Δ% 及 95% 置信区间：绿显著优 / 红显著劣 / 跨零灰条统计平局）。
   *   **L3 三层可展开记分卡与隔离证据下钻**：汇总行（主目标指标、Δ%、裁决、P0/P1 灯）→ 展开层（逐原子 `per_atom_breakdown` 对比表 + P0/P1 护栏逐项实测 vs 阈值对账表）→ 证据层下钻：
       *   在线 `liveCtx`：「查看压测」原位打开实验详情抽屉（直查 `GET /v1/experiments/{id}` 绕开列表默认过滤）并支持 `#runs?exp=<id>` 深链；「查看节点监控」原位打开节点观测弹窗并支持 `#nodes?observe=<node_id>` 深链；
       *   离线 `mirrorCtx`：隐藏全部写控件，「查看压测」展示批次详情内嵌的只读 `run_summaries` 抽屉，「查看节点监控」跳转至同批次只读节点观测（`#offline?tab=history&detail=nodes&batch=<batch_id>` / `/v1/mirrors/batches/{batch_id}/nodes/{node_id}/observability`），严禁访问在线主库或实时节点接口。
   *   修复离线导出对照实验（Study）选择器响应键解析（`data.studies`）；在 `#offline` 批次只读分析区新增「A/B/N 对照报告」子 Tab（原「快照对比」更名为「双镜像包差异」）。

### 跨入口契约同步

*   **CLI (`inferbench study`)**：`run` 命令统一委托 `StudyScheduler`；新增 `validate`（`POST /v1/studies/{id}/validate`）、`patch`（`PATCH /v1/studies/{id}`）、`trace`（`GET /v1/studies/{id}/arms/{arm_ref}/trace`）子命令；`resume` 命令新增 `--manual-confirm` 参数映射 `confirm_mode="live_reprobe"`。
*   **工具契约（`111 → 114`）与文档/Skills 同步**：在 `dsh_skills/tool_contract.json`（DSH 远程 Agent 工具契约清单）注册 3 个批次只读工具 `list_mirror_studies`、`get_mirror_study`、`get_mirror_study_scorecard`（归属 `inferbench-observability` 与 `inferbench-study`，同步登记至 `agent_first_ui_parity.offline.tools`），并校准既有 `preflight_study_arm`、`resume_study`、`create_study`、`aggregate_study`（使用 `baseline_arm_id` / `arms[].role="control"` 指定基线，移除无效 `control_run_id`）契约描述；在同一 PR 内同步更新 `README.md`、`AGENTS.md`、`.agents/AGENTS.md`、`inferbench-agent-skills.md`、`docs/assets/agent-skills-map.svg`（更新 `"114 项"`）、`.agents/skills/inferbench-study/`、`.agents/skills/inferbench-observability/`、`inferbench/EGM.md`（模块级架构不变量真源文档）及契约同步测试。

## Alternatives Considered

### Alternative A：在 `#studies` 强制保留人工输入 `gate_token` 放行

*   **Pros**：沿用单一令牌验证分支，无需扩展 `POST /v1/studies/{id}/resume` 请求体。
*   **Cons**：明文 `gate_token` 仅在内存签发瞬间存在、数据库仅保存 SHA-256 哈希且 SSE 广播主动剥离该字段；当调度器在后台自动将实验推进至 `WAITING_GATE` 时，Web UI 操作者在正常交互路径下无法获取该令牌，同机串行闭环必然卡死。
*   **Reason for Rejection**：存在不可恢复的交互死锁。改为保留 `gate_token` 服务外部脚本回调，面向已认证创建人/管理员新增 `confirm_mode="live_reprobe"` 服务端现场指纹复检与确认放行。

### Alternative B：离线多批次 Study 复用生产主库 `origin='imported'` 而不在 `mirror.db` 物理隔离

*   **Pros**：无需扩展 `mirror.db` 表结构与 3 个批次只读路由，也不触发 `111 → 114` 工具数量同步。
*   **Cons**：`studies.study_id` 为生产主库全局主键，导入同一 `study_id` 在不同时间点导出的两份镜像包时会发生主键冲突或相互覆盖，破坏离线批次不可变只读分析与生产主库隔离边界。
*   **Reason for Rejection**：无法满足跨批次同 `study_id` 零覆盖与物理隔离要求，故采用在每批次 `<batch>/mirror.db` 新增 `mirror_studies` 表并从同批次 `snapshot_dir` 自包含读取/重算的方案。

### Alternative C：多服务物理资源互不冲突时默认强制串行执行

*   **Pros**：执行时序单一，可排除跨节点共享存储或外部网络背景流量干扰。
*   **Cons**：部署在互不重叠 `(node_ids, device_indices)` 上的独立在线服务不存在算力卡或显存竞争，强制串行会使 N 方案实验总耗时线性放大至 N 倍。
*   **Reason for Rejection**：算力等待成本过高。改为复用既有 `hardware_alignment` 字段：新建多服务实验默认按物理资源无交集自动并行、共享节点自动排队，同时提供 `same_host_serial` 严格串行选项满足强隔离测试场景。

### Alternative D：仅在 `replicates >= 3` 时输出置信区间（单次运行不启用请求级分块 Bootstrap CI）

*   **Pros**：全部指标统一仅在多轮复测时展示置信区间，统计口径单一。
*   **Cons**：大模型完整套件跑 3–5 轮复测算力耗时高，日常高频的 1–2 轮对比将缺失全部延迟统计显著性参考。
*   **Reason for Rejection**：浪费单次运行中已落盘于 `requests.jsonl.gz` 的数百至数千条逐请求延迟样本。改为流式采样既有请求追踪计算延迟指标 95% CI（`request_block_bootstrap`），吞吐指标在 `replicates < 3` 时按 `1` 次（`single_sample`）与 `2` 次（`insufficient_replicates`）显式标注不展示误差棒，`replicates >= 3` 时全量启用 `paired_replicate_bootstrap`。

### Alternative E：新增独立顶层 `#observe` 导航视图与前端路由器

*   **Pros**：以独立顶层页面承载单次压测详情与节点监控。
*   **Cons**：现有 9 视图工作台已提供成熟的实验详情抽屉与节点观测弹窗，新建顶层视图会打断对照实验分析上下文并增加导航壳层体量压力。
*   **Reason for Rejection**：采用原位抽屉/弹窗下钻结合 `#runs?exp=` 与 `#nodes?observe=` hash 参数即可覆盖就地查看与链接分享需求。

### Alternative F：在 Study 主界面手绘甘特泳道与多维平行坐标 SVG 图表

*   **Pros**：额外增加时间轴甘特图与多轴折线平行坐标展示。
*   **Cons**：针对典型 2–6 方案对照实验，在零构建原生 JS 下手写甘特图与多轴归一化平行坐标图需额外维护 400+ LOC SVG 布局、轴反转与折线避让代码，且方案数较少时平行坐标折线稀疏，信息增益低于「帕累托前沿 + 多指标 95% CI 发散条形图 + 逐原子展开表」组合。
*   **Reason for Rejection**：投入产出比低且增加 `<= 800 LOC` 模块预算风险；过程态复用轨道方案卡片内嵌阶段进度条，结果态采用联动双主图，多维平行坐标图移入后续演进按需评估。

### Alternative G：新建常驻 Study 独立进程或新增派发意图中间表（`study_dispatch_intents`）

*   **Pros**：将派发事务状态完全独立于既有表结构之外。
*   **Cons**：引入新的后台进程或新持久化表会制造双状态真源，增加跨表同步与升级回滚复杂度；而派发前 `study_arms` 已落盘 `status='EXECUTING'` 与 `experiment_id`，底层 `runs`/`control_jobs` 已持久化确定性 `idempotency_key`。
*   **Reason for Rejection**：直接复用既有 `study_arms` 状态与确定性 `idempotency_key` 对账即可在零新表、零 `CHECK` 约束变更的前提下消除崩溃僵尸运行。

### Alternative H：直接在现有大文件内堆叠功能或单次大范围重写合入

*   **Pros**：省去前置无行为变更拆分步骤。
*   **Cons**：6 个受控核心文件仅余 `1–33 LOC` 空间，直接追加代码会立即触发 `<= 800 LOC` 门禁失败，单次大体积变更也难以定位回归与独立回退。
*   **Reason for Rejection**：采用先完成零行为变更模块拆分、再按 4 个独立可验收增量阶段分步合入的策略（详见下文实施计划 `PR-0`–`PR-4`）。

## Non-Functional Requirements

### Security & Privacy

*   **消除 SSRF 与协议限制**：预检接口拒绝客户端传入的非空且不一致 `body.endpoint`（返回 `422`），强制从 `service_registry` 解析目标服务地址并校验 `http` / `https` 协议白名单。
*   **前置只读门禁与 RBAC**：全部 Study 写路由在校验管理员或创建人权限前，先无条件拦截 `origin == "imported"` 记录（返回 `409 IMPORTED_STUDY_READONLY`），非创建人且非管理员返回 `403 FORBIDDEN`；离线镜像批次接口仅暴露只读 `GET` 路由，离线界面与下钻严格隔离于批次作用域内。
*   **凭据隔离与同源脱敏**：`gate_token`、个人/集群 Token 与凭据严禁进入日志、SSE 广播、离线归档或 `localStorage`；`scorecard_snapshot.json` 必须经由 `MirrorExporter` 同实例 `DeterministicAnonymizer` 白名单脱敏并通过 `SecretLeakBlockedError` 扫描后方可封包。
*   **XSS 防护**：全部服务端返回字段、参数 Diff、豁免说明与 SVG `<text>` / Tooltip 内容均经 `escapeHtml` 转义。

### Performance, Concurrency & Storage Budget

*   **消除 SQLite 写锁争抢**：`StudySqliteRepo` 只读查询全面切换为 WAL 快照读，仅写事务在写锁内执行 `BEGIN IMMEDIATE`；`StudyScheduler` 不在持有 `study_id` 锁期间执行网络 I/O。
*   **消除高频轮询与 GIL 阻塞**：以底层作业终态异步队列通知 + `>= 1.0s` 低频兜底替代每活跃臂 50ms（20 次/秒）轮询；默认记分卡在 `ANALYZING -> COMPLETED` 后台线程预计算（`n_resamples=500`，单次 `< 150ms`），按需重算走工作线程避免阻塞 FastAPI 主事件循环；前端对 `study.*` SSE 做 `300–500ms` 防抖。
*   **流式 Trace 与 SVG 渲染预算**：直接流式按阶段蓄水池采样既有 `<run_dir>/requests.jsonl.gz`（每阶段 `<= 2,000` 条样本，单 Run 内存与快照预算 `<= 128 KiB`，零 SQLite 冗余存储）；前端帕累托与发散条形图单次渲染上限设为 `<= 50` 个方案，超出时按裁决优先级分页/筛选展示。

### Rollout, Backward Compatibility & Rollback

*   **原地升级 60s 回滚安全**：零新增/修改数据库枚举值，零破坏既有 `CHECK` 约束；`studies` 表仅通过 `SqliteExperimentRepo._ensure_column()` 幂等追加 `gate_opened_at` 与 `auto_resume_if_idle` 两列（带安全默认值），回滚至旧版二进制可直接读写无反序列化异常；`_study_job_identity()` 同时兼容旧版 `primary|retry:{n}` 与新版 `r{rep}:a{attempt}` 幂等键。
*   **离线镜像双向兼容**：保持 `MIRROR_SCHEMA_VERSION = "inferbench.mirror.v2"` 不变；`scorecard_snapshot.json`（含 `"snapshot_schema_version": 1`）为可选增量文件，缺失时导入期自动基于同批次 `run.json` 重算固化；升级前不含 `mirror_studies` 表的历史导入批次按需直接读取同批次 `snapshot_dir` 解包文件。
*   **升级活跃门禁拦截**：`ControlPlaneService.upgrade_readiness()` 拦截存在 `PREFLIGHT` / `RUNNING` / `WAITING_GATE` / `ANALYZING` 活跃 Study 或未完成 `study_rollback_journal` 的原地升级请求。
*   **既有 API 兼容与安全例外**：全部 21 个既有 Study API 路由路径保持兼容，记分卡新增字段（`per_atom_breakdown`、`rows[].guardrail_checks`、`rows[].ci`）均为纯追加键；唯一破坏性安全加固为 `POST /v1/studies/{id}/arms/{arm_ref}/preflight` 不再接受任意外部 `body.endpoint`（不一致非空值返回 `422`）。

## Risks & Limits

| 风险 / 架构边界 | 触发条件与潜在影响 | 缓解措施 |
|---|---|---|
| **单进程控制面运行时假设** | `StudyScheduler` 进程级 `RLock`、作业终态监听队列与 `StudyGateWatcher` 均假定控制面为单进程部署（与 SQLite WAL 写入模型一致）；若以多 worker 进程启动同一控制面实例，将导致跨进程锁失效与重复派发 | 在部署文档与服务启动脚本保持单 worker 约束（`workers=1`），并在状态认领回写层叠加 `studies.resource_version` 数据库乐观锁 CAS 防御并发写覆盖 |
| **SQLite WAL 长读事务膨胀** | 大体积镜像导出或并发只读快照查询期间若长期持有未关闭读连接，可能延迟 WAL checkpoint 回收 | 只读连接采用短生命周期上下文管理器（查询完毕立即关闭连接），流式 Trace 读取走磁盘 `requests.jsonl.gz` 不占用 SQLite 读事务 |
| **遥测快照陈旧或反向代理遮蔽** | 节点 Agent 离线/心跳延迟 `> 60s` 导致冷却指标不可知，或服务位于反向代理/LB 后方导致部分启动参数不可经 HTTP 观测 | 快照超 `60s` 显式返回 `COOLDOWN_UNKNOWN` 拒绝盲跑；优先复用所属 Node Agent 进程命令行发现，纯远端不可观测键显式归类 `UNOBSERVABLE_BY_ENGINE` 要求人工核对确认 |
| **非 SGLang 引擎前缀缓存残留** | `vllm` / `mindie` 无原生 HTTP `/flush_cache` 端点，连续同机压测可能受前缀缓存命中干扰 | 预检显式产出 `CACHE_FLUSH_UNSUPPORTED` 提示并透传至三层报告可比性徽章，同机切臂场景因进程已重启天然清空内存 KV Cache |
| **压测中途目标推理服务崩溃** | 某方案在压测执行或第 `k < R` 轮复测中途崩溃不可达 | 当前复测轮次短路置为 `FAILED` 并立即释放节点租约；若为 `control` 基线臂则派生 `paused_reason="control_failed"` 阻断后续新臂派发，支持修复服务后一键 `retry-arm` 仅补跑未完成轮次 |
| **多批次离线镜像磁盘增长** | 长期导入大量含 Study 与遥测的离线镜像批次会累积占用 `<state_dir>/offline_snapshots/` 磁盘空间 | 复用既有 `DELETE /v1/mirrors/batches/{batch_id}` 批次清理能力（连带删除该批次目录与 `mirror.db`），零主库残留 |

## Additional Resources

*   [multi-arm-ab-study-platform-design.md](./multi-arm-ab-study-platform-design.md)
*   [offline-mirror-and-unified-export-import-design.md](./offline-mirror-and-unified-export-import-design.md)
*   [topology-aware-atomic-routing-design.md](./topology-aware-atomic-routing-design.md)
*   [inferbench-agent-skills.md](./inference-optimization/inferbench-agent-skills.md)

## Future Improvements

*   **单场 A/B/N 独立 HTML5 报告生成 Skill**：消费冻结 `scorecard_snapshot.json`（`snapshot_schema_version >= 1`）生成离线可分发的单文件 HTML5 汇报页。
*   **多维平行坐标图（> 6 方案高维筛选）**：当超大规模矩阵实验（如 10+ 候选方案 × 6+ 指标轴）成为高频场景时，在 `app-studies-charts.js` 外挂可选平行坐标刷选视图。
*   **受管环境自动切臂驱动**：基于既有 `ArmSwitcherPort` 扩展 `managed_k8s` / `managed_ssh` 自动改参重启与健康就绪等待驱动。
*   **跨多场历史 Study 纵向回归对比**：跟踪同一模型/引擎跨版本周期的多场 A/B/N 胜出基线演进曲线。

--------------------------------------------------------------------------------

## Detailed Implementation Plan

采用「先完成无行为变更模块拆分（`PR-0`）、再按 4 个独立可验收垂直阶段分步合入（`PR-1`–`PR-4`）」的交付序列，每个 PR 合入后均保持全量单测通过与全部受控模块 `<= 800 LOC`。

### PR 阶段划分与逐阶段独立验收门禁

| PR 阶段 | 交付范围 | 本阶段必跑独立验收命令与既有单测同步要求 |
|---|---|---|
| **PR-0** | **纯结构拆分（零行为变更）**：从 `study_sqlite_repo.py`、`study_orchestrator.py`、`routes_studies.py`、`app-studies.js` 迁出纯辅助/渲染骨架模块；补录 `offline_kit_builder.py` 的 `CONTROL_PLANE_REQUIRED_PATHS`（含 3 个新建 `app-studies-*.js` 与 6 个既有 `app-offline*.js`）；登记 `test_clean_architecture_boundaries.py` | `.venv/bin/ruff check . && for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done && .venv/bin/pytest -q tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_agent_skills_sync.py tests/inferbench/test_dsh_closed_loop.py tests/inferbench/test_artifact_profiles.py tests/inferbench/test_study_*.py tests/inferbench/test_web_ui_resilience.py`（既有单测零改动全绿） |
| **PR-1** | **单向调度、在线预检与恢复闭环**：`StudyScheduler`、`sqlite_repo.py` `_ensure_column` 2 列、WAL 读写分离、`complete_arm_run`/`finalize_arm` 拆分、`live_reprobe`（`503`/`409` + `COMPARABILITY_ENV_MISMATCH`）、`preflight_arm` 拒绝外部 `body.endpoint`（`422`）、`origin == "imported"` 前置 `409` 拦截、在线空闲冷却与多引擎拓扑指纹、作业终态异步回调、`_lifespan` 恢复与 `upgrade_readiness()` 拦截、闭环测试 `T1`–`T2` | `.venv/bin/pytest -q tests/inferbench/test_study_*.py tests/inferbench/test_inplace_upgrade_and_ota.py tests/inferbench/test_clean_architecture_boundaries.py`（同步更新既有单测中向 `preflight_arm` 传入外部 `endpoint` 的夹具为已注册 `service_id`；本阶段暂不隐藏主库 `origin='imported'` 列表项，避免 PR-1..PR-3 可见性空窗） |
| **PR-2** | **设计向导、过程态势与深链**：25 原子/8 配方创建向导、`StudyValidator` 原子与切臂差异参数校验、OFAT `parent_label` 唯一 `arm_id`、分页 `run_id` 事后聚合页签（缺失返 `404`）、轨道卡片实时阶段进度/Δ%/护栏灯、3 步门禁卡、原位抽屉/弹窗与 hash-query 深链（`app-refresh-scope.js` / `app-workspace.js` / `app-runs.js`） | `for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done && .venv/bin/pytest -q tests/inferbench/test_study_*.py tests/inferbench/test_web_ui_resilience.py tests/inferbench/test_clean_architecture_boundaries.py` |
| **PR-3** | **流式 Trace 统计与在线三层报告**：`LocalArtifactStore.read_sampled_request_traces`、`MultiArmComparator`（移除 `is_active == 1` 过滤、`per_atom_breakdown`、`guardrail_checks`、`rows[].ci`、`MIN_REPLICATE_BOOTSTRAP = 3` 三段规则、`n_resamples=500`）、后台预计算记分卡、联动帕累托前沿与多指标 95% CI 发散条形图、4 步主路径与在线三层报告 | `for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done && .venv/bin/pytest -q tests/inferbench/test_study_*.py tests/inferbench/test_web_ui_resilience.py`（同步将既有 `test_study_*.py` 中硬编码 `replicates >= 5` 的 CI 触发断言迁移至 `MIN_REPLICATE_BOOTSTRAP = 3`） |
| **PR-4** | **离线批次物理隔离与跨入口同步**：`mirror.db` `mirror_studies` + `scorecard_snapshot.json`（同源 `DeterministicAnonymizer`）+ Bundle 归一化 + `snapshot_dir` 降级重算 + 3 个批次只读端点 + `composition.py` 注入 + `#offline` `app-offline-studies.js` 只读报告与 `mirrorCtx` 隔离下钻 + `list_studies()` 切换仅返 `origin='local'` + `app-offline.js` `data.studies` 修复 + CLI / `tool_contract.json`（`111 → 114`）/ Skills / Docs / SVG 同步 + `T3`–`T5` | 全量执行下文 `### Verification Plan`（同步将 `test_offline_mirror_unified.py` / `test_mirror_pr*.py` 中校验导入写入主库 `studies` 表的旧断言迁移至校验批次 `mirror_studies` 只读接口与 `MirrorImportResult.imported_studies`） |

### 受控模块体量预算全表（全部维持 `<= 800 LOC`）

| 层级 | 模块路径 | 当前 LOC | 目标 LOC | 变更归属 PR |
|---|---|---:|---:|---|
| `domain` | `inferbench/domain/study.py` | 522 | ~555 | PR-1, PR-3 |
| `ports` | `inferbench/ports/study_repo.py` | 72 | ~95 | PR-1 |
| `application` | `inferbench/application/study_gate_tokens.py` | 新增 | ~110 | PR-0 |
| `application` | `inferbench/application/study_scheduler.py` | 新增 | ~360 | PR-1 |
| `application` | `inferbench/application/study_orchestrator.py` | 767 | ~640 | PR-0, PR-1 |
| `application` | `inferbench/application/study_execution.py` | 367 | ~430 | PR-1 |
| `application` | `inferbench/application/study_gate_watcher.py` | 185 | ~230 | PR-1 |
| `application` | `inferbench/application/study_validator.py` | 210 | ~255 | PR-2 |
| `application` | `inferbench/application/study_service.py` | 679 | ~725 | PR-2, PR-3, PR-4 |
| `adapters` | `inferbench/adapters/storage/sqlite_repo.py` | 1523* | +2 行 | PR-1（*非 800 LOC 受控列表，仅补 2 行 `_ensure_column`） |
| `adapters` | `inferbench/adapters/storage/study_sqlite_repo.py` | 799 | ~640 | PR-0, PR-1, PR-4 |
| `adapters` | `inferbench/adapters/storage/study_lifecycle_repo.py` | 205 | ~390 | PR-0, PR-1 |
| `adapters` | `inferbench/adapters/storage/artifact_store.py` | 86 | ~145 | PR-3 |
| `adapters` | `inferbench/adapters/collectors/arm_preflight.py` | 217 | ~340 | PR-1 |
| `adapters` | `inferbench/adapters/analysis/multi_arm_comparator.py` | 677 | ~745 | PR-3 |
| `adapters` | `inferbench/adapters/export/{mirror_exporter,mirror_importer,mirror_import_db}.py` | 现有 | 各 +35~70 | PR-4 |
| `adapters` | `inferbench/adapters/storage/offline_snapshot_store.py` | 1159* | +85 行 | PR-4（新增 `mirror_studies` 表与只读查询） |
| `interfaces` | `inferbench/interfaces/control_api/routes_studies_helpers.py` | 新增 | ~220 | PR-0, PR-1 |
| `interfaces` | `inferbench/interfaces/control_api/routes_studies.py` | 779 | ~560 | PR-0, PR-1, PR-2 |
| `interfaces` | `inferbench/interfaces/control_api/routes_mirrors.py` | 464 | ~525 | PR-4 |
| `interfaces` | `inferbench/interfaces/cli/cmd_study.py` | 412 | ~495 | PR-1, PR-4 |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-studies-render.js` | 新增 | ~430 | PR-0, PR-2, PR-3 |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-studies-charts.js` | 新增 | ~260 | PR-0, PR-3 |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-studies-wizard.js` | 新增 | ~390 | PR-0, PR-2 |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-studies.js` | 798 | ~470 | PR-0, PR-2, PR-3 |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-offline-studies.js` | 新增 | ~290 | PR-4 |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-offline.js` | 795 | 795 | PR-4（原位单行替换 `data.studies`） |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-refresh-scope.js` | 206 | ~245 | PR-2（承载通用 hash-query 解析工具） |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-workspace.js` | 781 | ~788 | PR-2（仅增加 5–7 行委托调用） |
| `interfaces/web_ui` | `inferbench/interfaces/web_ui/app-runs.js` | 767 | ~782 | PR-2 |

### Target Files to Create/Modify

#### 1. `inferbench/domain/study.py` & `inferbench/ports/study_repo.py` (Modify · PR-1 & PR-3)

*   **Type / Scope**: Domain Model & Repository Port
*   **Proposed Changes**:
    *   **PR-1**：在 `Study`（`frozen=True` dataclass）新增字段 `gate_opened_at: str = ""` 与 `auto_resume_if_idle: bool = False`，同步更新 `Study.from_dict()` 与 `Study.to_dict()`；不新增任何 `StrEnum` 枚举值。在 `StudyRepoPort` Protocol 增补 `complete_arm_run(...)`、`finalize_arm(...)` 与 `list_completed_arm_runs(...)` 抽象签名。
    *   **PR-3**：在领域层定义常量 `MIN_REPLICATE_BOOTSTRAP: int = 3`；在 `StudyScorecard` 追加字段 `per_atom_breakdown: list[dict[str, Any]] = field(default_factory=list)` 并更新 `StudyScorecard.to_dict()`（保留全部既有字段不变）。

#### 2. `inferbench/adapters/storage/sqlite_repo.py` (Modify · PR-1)

*   **Type / Scope**: Primary SQLite Schema Initialization
*   **Proposed Changes**: 在 `SqliteExperimentRepo._init_schema()` 末尾复用既有增量列惯例调用两行 `self._ensure_column`：
    *   `self._ensure_column(conn, "studies", "gate_opened_at", "TEXT NOT NULL DEFAULT ''")`
    *   `self._ensure_column(conn, "studies", "auto_resume_if_idle", "INTEGER NOT NULL DEFAULT 0")`
    *   不新建独立 `.sql` 迁移文件，避免存量库二次执行 `ALTER TABLE` 报错并免除打包迁移白名单变更。

#### 3. `inferbench/adapters/storage/study_sqlite_repo.py` (Modify · PR-0, PR-1 & PR-4)

*   **Type / Scope**: Study SQLite Repository (`<= 640 LOC`)
*   **Proposed Changes**:
    *   **PR-0**：将 `delete_imported_for_mirror_batch`、`archive_study` 及运行聚合辅助查询迁入 `study_lifecycle_repo.py`，零行为变更将文件行数从 `799 LOC` 压降至 `<= 640 LOC`。
    *   **PR-1**：将 `_connect()` 改造为 `_connect(self, *, write: bool = False)`——`write=False` 时仅设置 `PRAGMA journal_mode = WAL; PRAGMA foreign_keys = ON;` 走只读快照读（严禁执行 `BEGIN IMMEDIATE`）；`write=True` 时必须在 `with self._write_lock:` 内执行 `conn.execute("BEGIN IMMEDIATE")`。同步在 `_row_to_study()` 与写入/更新语句中映射 `gate_opened_at` 与 `auto_resume_if_idle`；仓储所有写方法对 `origin == "imported"` 记录做纵深拦截。
    *   **PR-4**：将 `list_studies()` 默认查询条件切换为固定过滤 `WHERE origin = 'local'`（不对外暴露 `?origin=` HTTP 查询参数），确保与 `#offline` `mirror_studies` 视图同步上线、无可见性空窗。

#### 4. `inferbench/adapters/storage/study_lifecycle_repo.py` (Modify · PR-0 & PR-1)

*   **Type / Scope**: Study Lifecycle Persistence Mixin (`<= 390 LOC`)
*   **Proposed Changes**:
    *   **PR-0**：原样承接从 `study_sqlite_repo.py` 迁出的生命周期与清理方法。
    *   **PR-1**：新增多轮复测拆分原语（保留 `complete_arm_execution` 作为 `replicates == 1` 兼容包装以防破坏既有单测）：
        *   `complete_arm_run(study_id, arm_id, run_id, *, expected_study_version, run_status, run_summary_meta)`：仅将对应 `study_arm_runs` 行更新为 `status=run_status, is_active=0` 并递增 `studies.resource_version`，当 `run_status == "COMPLETED"` 且仍有未完成复测轮次时保持 `study_arms.status = 'EXECUTING'`；
        *   `finalize_arm(study_id, arm_id, *, expected_study_version, arm_status, verdict, verdict_detail)`：在全部 `R` 轮复测完成或某轮失败短路时，原子更新 `study_arms` 终态、`verdict`、`verdict_detail_json` 与 `finished_at`；
        *   新增按各 `replicate_idx` 查询最新 `attempt_no` 且 `status == 'COMPLETED'` 的 `StudyArmRun` 辅助查询（不受 `is_active == 0` 影响）。

#### 5. `inferbench/application/study_gate_tokens.py` (Create · PR-0)

*   **Type / Scope**: Gate Token Helper (`~110 LOC`)
*   **Proposed Changes**: **PR-0** 从 `study_orchestrator.py` 原样迁出 `_b64`、`_unb64`、`GateToken`、`mint_gate_token` 与 `verify_gate_token` 纯函数，零行为变更。

#### 6. `inferbench/application/study_scheduler.py` (Create · PR-1)

*   **Type / Scope**: Unidirectional Study Scheduler Facade (`~360 LOC`)
*   **Proposed Changes**:
    *   提供对外推进入口：`confirm_and_start(study_id, ...)`、`resume_and_advance(study_id, ...)`、`retry_and_advance(study_id, arm_ref, ...)`、`skip_and_advance(study_id, arm_ref, ...)`、`advance_study(study_id, *, trigger: str)` 与 `recover_in_flight()`。
    *   **窄锁认领与退避重试**：对每个 `study_id` 维护 `threading.RLock()`，锁内仅读取最新 `StudyBundle`、判定待派发 `(arm, next_replicate_idx)` 并通过乐观锁 CAS（冲突最多重试 3 次，指数退避 `50ms / 100ms / 200ms`，耗尽抛 `OptimisticLockError`）将待预检臂置为 `ArmStatus.PREFLIGHT`（或复测轮次保持 `EXECUTING`），**立即释放 `RLock` 后**在工作线程并发执行预检与 `runner.launch(arm, replicate_idx=r)`。
    *   **资源冲突键与 `hardware_alignment` 分流**：实现 `resolve_arm_resource_keys(service)`——若服务包含显式卡级 `device_indices` 且底层启用卡级 `lease_scopes` 隔离，返回 `{(node_id, dev_idx)}`；当 `device_indices` 为空或底层采用整机 `node_leases` 时退化为 `{(node_id, "*")}`。当 `study.hardware_alignment != HardwareAlignmentMode.SAME_HOST_SERIAL` 且候选臂资源键集合与所有在途臂及外部忙碌租约无交集时并发派发；跨 `service_id` 物理冲突或 `SAME_HOST_SERIAL` 跨服务时保持 `PENDING` 排队；同 `service_id` 首臂直接派发、后续臂调用 `orchestrator.wait_at_arm_gate(...)`；`runner.launch` 抛出 `LeaseConflictError` / `NodeDrainingError` 时将臂退回 `PENDING` 排队。
    *   **基线优先、暂停派生与波次/终局收敛**：同波次 `ArmRole.CONTROL` 臂优先派发；若 `control` 臂处于 `FAILED` 或 `DISQUALIFIED`，保持 `StudyStatus.RUNNING`、不派发新臂并由 `compute_paused_reason(bundle)` 返回 `"control_failed"`。当前活跃波次全部 `PENDING | SWITCHING | PREFLIGHT | EXECUTING` 臂均进入终态后，调用 `WavePromoter`（生成 `WAVE_APPROVAL` 或激活下一波次）；多轨锦标赛初赛全完后调用 `study_service.assemble_finals()` 进入 `WAITING_GATE (TRACK_WINNER)`；全部波次完结后转 `ANALYZING`，在锁外后台计算一次默认记分卡并转换至 `COMPLETED`。
    *   **4 类在途状态启动恢复（`recover_in_flight()`）**：
        1. `ArmStatus.PREFLIGHT`（预检中途进程崩溃）：重置回 `ArmStatus.PENDING` 并重新触发 `advance_study(trigger="recover")`；
        2. `ArmStatus.EXECUTING`：若缺少对应活跃 `study_arm_runs`，按 `arm.experiment_id` 与确定性 `idempotency_key` 反查 `experiment_repo`/`control_jobs`——底层作业仍在途或已产出 `run_id` 则补挂 `study_arm_runs` 交由 `study_runner` 回收；未命中底层作业则若已完成轮次 `< replicates` 重新派发当前 `replicate_idx`，否则按失败置 `FAILED` 并释放孤儿租约；
        3. `StudyStatus.WAITING_GATE`：由 `StudyGateWatcher` 从数据库持久化的 `gate_opened_at` 与 `auto_resume_if_idle` 恢复超时计时与空闲指纹轮询；
        4. `StudyStatus.ANALYZING`：重新在后台执行默认记分卡计算并推进至 `StudyStatus.COMPLETED`。

#### 7. `inferbench/application/study_orchestrator.py` (Modify · PR-0 & PR-1)

*   **Type / Scope**: Pure Arm Gate & State Primitives (`~640 LOC`)
*   **Proposed Changes**:
    *   **PR-0**：改为导入 `study_gate_tokens.py`，零行为变更。
    *   **PR-1**：移除与 `StudyScheduler` 的任何反向引用；剥离 `preflight_arm()` 末尾隐式调用 `self.runner(arm)` 的自动开跑副作用（改为纯预检状态更新，派发统一归 `StudyScheduler`）；`wait_at_arm_gate()` 持久化 `gate_opened_at=utc_now()` 与 `auto_resume_if_idle`；扩展 `resume()` 支持 `confirm_mode="live_reprobe"` 与 `expected_fingerprint_ack`——调用只读探针：不可达抛 `ConnectionError`（API 映射 `503 NODE_UNAVAILABLE`）；可达但投影指纹与预期不匹配且无绑定该 `arm_id` 的 `WaiverCode.COMPARABILITY_ENV_MISMATCH` 豁免时抛 `ParamDriftError`（API 映射 `409 PREFLIGHT_PARAM_DRIFT` 附 `param_diff`）；`resume(TRACK_WINNER)` 同步将 Finals `DRAFT` Track 与 `PROPOSED` Wave 转为 `RUNNING`。

#### 8. `inferbench/application/study_execution.py` (Modify · PR-1)

*   **Type / Scope**: Stateless Single-Replicate Execution Adapter (`~430 LOC`)
*   **Proposed Changes**:
    *   `ExperimentStudyRunner.__init__` 保留 `poll_interval_sec: float = 1.0` 参数（兼容单测传入 `0.05`），新增 `get_experiment`、`abort_experiment` 与 `on_arm_run_terminal: Callable[[str, str], None] | None` 钩子；订阅 `ControlPlaneService.register_job_terminal_listener` 实现作业终态即时回收，轮询仅作 `>= 1.0s` 低频兜底。
    *   `launch(arm, *, replicate_idx: int = 1)` 作为无状态单轮派发器：动态读取 `get_experiment(exp_id)["resource_version"]` 传入 `_confirm(..., allow_terminal_existing=True)`（同步修复 `launch_s4()` 硬编码 `expected_version=1`，且 `launch_s4()` 创建独立 S4 `Experiment` 不覆盖主复测计划）；确定性幂等键使用 `f"study:{study_id}:{arm.arm_id}:r{replicate_idx}:a{attempt_no}"`，`_study_job_identity()` 同时兼容解析旧格式 `primary|retry:{n}` 与新格式 `r{rep}:a{attempt}`；若 `_confirm` 成功但 `attach_arm_run` 写库抛异常，立即调用 `abort_experiment` 补偿中止并释放租约。
    *   **`StudySuiteSpec` → `compose_experiment_spec` 逐字段精确映射**：
        *   `atom_ids`：当 `arm.role == ArmRole.QUALITY_ANCHOR` 且 `arm.lightweight_atoms` 非空时传 `arm.lightweight_atoms`，否则传 `suite_spec.atoms`；
        *   `load_mode`：取自 `str(study.common_invariants.get("load_mode") or "remote")`（不在 `StudySuiteSpec` 虚构字段）；
        *   `execution_policy`：`{"ignore_eos": bool(suite_spec.ignore_eos_perf), "warmup_requests": int(suite_spec.warmup_requests), "seed": int(suite_spec.prompt_seed)}`；
        *   `overrides`：对 `suite_spec.max_tokens_by_atom[a]` 写入 `overrides[a]["max_tokens"]`；对 `suite_spec.rounds_by_atom[a]`，若 `ATOM_DECLARATIONS[a]` 为多轮会话原子则写入 `overrides[a]["extra_params"]["turns_per_user"]`，否则写入 `overrides[a]["num_requests"]`。
    *   **`total_allocated_gpus` 提取与白名单扩充**：在 `_enrich_summary()` 允许注入键集合扩充为 `{"hardware_class_fingerprint", "node_identity", "total_allocated_gpus"}`；`total_allocated_gpus` 优先取 `service_registry.get_service(arm.service_id)` 各成员 `len(device_indices)` 或成员 `card_count` 之和，缺失时回退目标节点 `node.card_count`。
    *   单轮终态 `_finish()` 调用 `repo.complete_arm_run(...)`；当 `run_status != "COMPLETED"` 或已完成轮次达到 `suite_spec.replicates` 时汇总评估并调用 `repo.finalize_arm(...)`，最后通过异步回调通知 `StudyScheduler.advance_study(study_id, trigger="arm_run_finished")`。

#### 9. `inferbench/application/study_gate_watcher.py` (Modify · PR-1)

*   **Type / Scope**: Gate & Queue Background Watcher (`~230 LOC`)
*   **Proposed Changes**:
    *   移除内存态开门时间戳字典，改为直接读取 `study.gate_opened_at` 与 `study.auto_resume_if_idle` 判定 4 小时门禁超时与空闲自动续跑。
    *   当 `poll_gate_ready` 判定 `auto_resumed == True` 时，立即回调 `study_scheduler.advance_study(study_id, trigger="gate_auto_resumed")`。
    *   在同一 10s 轮询周期内扫描 `status == StudyStatus.RUNNING` 且存在 `ArmStatus.PENDING` 排队臂（且非 `paused_reason == "control_failed"`）的 Study，当目标节点租约已空闲时调用 `study_scheduler.advance_study(study_id, trigger="lease_released")`，彻底消除跨 Study / 外部压测释放租约后的排队饥饿。

#### 10. `inferbench/application/study_validator.py` (Modify · PR-2)

*   **Type / Scope**: Static Study Spec Validator (`~255 LOC`)
*   **Proposed Changes**:
    *   校验 `suite_spec.atoms` 与每臂 `arm.lightweight_atoms` 均非空非法项，每一原子 ID 必须存在于 `inferbench.domain.atom_registry.ATOM_DECLARATIONS`。
    *   校验所有非事后回填（`not arm.backfill_run_id`）的可执行臂必须绑定非空 `arm.service_id`。
    *   当同一波次或同机串行路径下存在多个可执行臂绑定相同 `service_id` 时，校验相邻切臂的 `cli_params` 或 `effective_server_info` 至少存在 1 项键值差异，防止同机切臂未声明任何区分参数导致复检无法识别未重启旧实例。任意校验失败抛出 `ValueError`（API 返回 `400/422 VALIDATION`）。

#### 11. `inferbench/adapters/collectors/arm_preflight.py` (Modify · PR-1)

*   **Type / Scope**: Heterogeneous Preflight & OpenAI-Compatible Runtime Driver (`~340 LOC`)
*   **Proposed Changes**:
    *   移除控制面本机 `nvidia-smi` 子进程回退；修复 `_probe_residual_pct()` 对 `self.residual_by_node(node_id)` 返回 `None` 时先判 `val is None` 返回 `None`（转 `PreflightCheck("cooldown", False, "COOLDOWN_UNKNOWN", ...)`），消除 `float(None)` `TypeError`。
    *   **在线常驻服务冷却检查**：新增 `service_idle_checker: Callable[[str, Sequence[int]], dict[str, Any] | None] | None` 注入钩子——对已绑定在线 `service_id` 的预检，校验目标 `(node_id, device_indices)` 遥测快照新鲜度 `<= 60s`、`engine_running_requests == 0`、`engine_queue_depth == 0` 且 `hbm_peak_pct < 95.0`；仅在无绑定在线服务的裸机模式下沿用 `max_residual_vram_pct < 1.0`。
    *   **多引擎驱动复用与统一投影指纹**：内置轻量 `OpenAICompatibleRuntimeDriver` 注册给 `"vllm"` 与 `"mindie"`，复用 `inference_discovery.py` 的 `/v1/models` 响应解析能力与注入的 `service_topology_lookup(service_id)`（读取所属 Node Agent `<= 60s` 内上报的实例 `pid`、`started_at`、已解析命令行参数字典与健康状态），不可观测的预期键单独归入 `unobservable_keys`（标记 `UNOBSERVABLE_BY_ENGINE`）；`flush_and_verify_cache` 对非 SGLang 引擎返回 `PreflightCheck("flush_cache", True, "CACHE_FLUSH_UNSUPPORTED", "engine does not expose HTTP cache flush")`。
    *   抽出模块级共享函数 `compute_projected_arm_fingerprint(observed_info, arm, *, model_id, engine)`，供 `ArmPreflight`、`StudyOrchestrator` `live_reprobe` 与 `StudyGateWatcher` 统一调用（哈希载荷固定包含 `{"_engine": engine, "_model_id": model_id, "declared": projected_keys}`）。
    *   保持既有 `run_preflight(...) -> list[PreflightCheck]` 返回类型完全不变；新增无副作用方法 `probe_arm_readonly(endpoint, engine, arm, *, service_meta=None) -> dict[str, Any]`，返回 `{passed, reachable, checks, observed_server_info, observed_fingerprint_hash, expected_fingerprint_hash, param_diff, unobservable_keys}`。

#### 12. `inferbench/adapters/storage/artifact_store.py` (Modify · PR-3)

*   **Type / Scope**: Streaming Request Trace Sampler (`~145 LOC`)
*   **Proposed Changes**: 在 `LocalArtifactStore` 新增只读流式采样方法 `read_sampled_request_traces(self, run_dir: Path, *, max_per_stage: int = 2000, max_run_bytes: int = 131072, seed: int = 20261222) -> list[dict[str, Any]]`：逐行流式解压 `<run_dir>/requests.jsonl.gz`，按 `stage_id` 分桶使用确定性随机数生成器执行蓄水池采样（每桶最多 `max_per_stage` 条），仅保留统计必需的紧凑字典键 `{"stage_id", "template_id", "ttft_ms", "tpot_ms", "error_code"}`，若总序列化字节超过 `max_run_bytes` 则按各桶等比例二次截断，文件不存在时返回空列表 `[]`。

#### 13. `inferbench/application/study_service.py` (Modify · PR-2, PR-3 & PR-4)

*   **Type / Scope**: Study Application Service (`~725 LOC`)
*   **Proposed Changes**:
    *   **PR-2**：`parse_study_spec()` 支持 OFAT 模式按 `parent_label` 解析父臂并统一用 `new_study_id("ARM")` 生成跨 Study 全局唯一 `arm_id`，保留 `purpose` 说明字段；`aggregate()` 在绑定真实 `run_repo` 时强制校验每个传入 `run_id` 存在于权威库（缺失抛 `KeyError(run_id)` 映射 HTTP `404`），并禁止外部 HTTP 请求传入 `run_summaries` 覆盖权威库指标（仅保留内部无 `run_repo` 纯离线单元测试直接传参兼容）。
    *   **PR-3**：不引入进程内 LRU 缓存；`StudyService.__init__` 接收可选 `trace_reader: Callable[[str], list[dict[str, Any]]] | None`（由 `ControlPlaneService` 绑定至 `artifact_store.read_sampled_request_traces`），在 `scorecard()` 调用 `MultiArmComparator.evaluate_study()` 前自动从 `run_repo` 回填缺失的已完成 `Run.summary` 并按 `run.artifact_dir` 加载采样请求级 Trace。
    *   **PR-4**：配合仓储层使在线 `list()` 返回本地 Study。

#### 14. `inferbench/adapters/analysis/multi_arm_comparator.py` (Modify · PR-3)

*   **Type / Scope**: Multi-Arm Statistical Comparator (`~745 LOC`)
*   **Proposed Changes**:
    *   修复 `_arm_summaries()`：按每个 `replicate_idx` 选取最新 `attempt_no` 且 `status == "COMPLETED"` 的 `StudyArmRun`（移除错误的 `if not ar.is_active` 过滤，确保已完结归档的真实 `run_id` 正常进入聚合）。
    *   将 Bootstrap 默认重采样次数调优为 `n_resamples: int = 500`（单次计算 `< 150ms`），引用领域常量 `MIN_REPLICATE_BOOTSTRAP = 3`。
    *   **扩展 `_attach_ci()` 与新增纯追加 `rows[].ci`**：遍历指标扩展为 `("goodput_tok_s_per_gpu", "ttft_p95_ms", "tpot_p95_ms", "s2b_tpot_p95_ms")`；对 `ttft_p95_ms` 传 `metric="ttft_ms"`，对 `s2b_tpot_p95_ms` 先过滤稳态解码阶段 `stage_id` 匹配的 Trace 样本再调 `request_block_bootstrap_ci(..., metric="tpot_ms")`；按 `replicates == 1`、`replicates == 2`、`replicates >= 3` 三段规则填充 `rows[].ci[metric] = {"delta_pct", "ci_low", "ci_high", "ci_overlap", "ci_method", "stat_status"}`（同时保留 `row["comparison"]["metrics"]` 原键结构向后兼容）。
    *   **新增纯追加 `per_atom_breakdown[]` 与 `rows[].guardrail_checks[]`**：解析各 Run `summary["stages"]`（同步修复 `stage_filter` 精确过滤阶段列表）输出逐原子各方案指标中位数与相对基线 `delta_pct`；从 `evaluate_safety_gates` 提取 P0 与 P1 逐项实测值、阈值、单位与通过状态写入 `rows[].guardrail_checks`。

#### 15. `inferbench/adapters/storage/offline_snapshot_store.py` (Modify · PR-4)

*   **Type / Scope**: Isolated `mirror.db` Store
*   **Proposed Changes**:
    *   在 `_MIRROR_DDL` 新增 `CREATE TABLE mirror_studies (study_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', topology_mode TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL, scorecard_json TEXT NOT NULL DEFAULT '', scorecard_source TEXT NOT NULL DEFAULT 'frozen');`。
    *   扩展 `create_snapshot_from_parsed(..., studies: Sequence[Mapping[str, Any]] = ())` 在构建只读 `mirror.db` 同一事务中写入 `mirror_studies`。
    *   新增只读查询方法 `list_mirror_studies(snapshot_id)`、`get_mirror_study(snapshot_id, study_id)`（一并从 `<snapshot_dir>/experiments/*/runs/*/run.json` 读取关联 `run_summaries` 内嵌返回）与 `get_mirror_study_scorecard(snapshot_id, study_id)`；当查询升级前不含 `mirror_studies` 表的旧 `mirror.db` 时，检查 `sqlite_master` 后直接扫描同目录 `<snapshot_dir>/studies/*/study_bundle.json` 与 `experiments/*/runs/*/run.json` 按需归一化返回（无 `studies/` 目录则安全返回空列表 `[]`）。

#### 16. `inferbench/adapters/export/{mirror_exporter,mirror_importer,mirror_import_db}.py` & `inferbench/interfaces/composition.py` (Modify · PR-4)

*   **Type / Scope**: Mirror Export/Import Pipeline & Dependency Wiring
*   **Proposed Changes**:
    *   `mirror_exporter.py`：导出 Study 时生成 `studies/{study_id}/scorecard_snapshot.json`（顶层含 `"snapshot_schema_version": 1`、`generated_at`、`inferbench_version` 及完整记分卡字典），**强制经由本次导出同一个 `DeterministicAnonymizer` 实例脱敏**并通过 `SecretLeakBlockedError` 扫描后封包。
    *   `mirror_import_db.py`：新增 `normalize_imported_study_bundle(raw_dict) -> dict[str, Any]`，兼容将旧版/现行 raw SQLite 行格式（`suite_spec_json`、`cli_params_json`、`verdict_detail_json`、`winner_arm_ids_json` 字符串及 `0/1` 布尔列）与标准 `StudyBundle.to_dict()` 统一归一化为标准领域字典结构。
    *   `mirror_importer.py`：将扫描 `extract_dir / "studies"` 前置到 `_commit_mirror()` Step 1 `create_snapshot_from_parsed(..., studies=parsed_studies)` 之前；不再向生产主库 `studies` 表写入导入记录；缺失 `scorecard_snapshot.json` 时直接读取已解包在同批次目录下的 `experiments/*/runs/*/run.json` 调用注入的 `study_comparator` 重算一次固化到 `mirror_studies.scorecard_json`（`scorecard_source="recomputed_fallback"`）；对归属 Study 的关联 `experiments`/`runs` 在写入主库台账遇到主键已存在时默认静默跳过（不因多批次同 `study_id` 抛冲突错误，也不覆盖已有主库行）；`MirrorImportResult.imported_studies` 统计写入本批次 `mirror_studies` 的 Study ID 元组。
    *   `inferbench/interfaces/composition.py`：在 `build_export_mirror_use_case()` 与 `build_import_mirror_use_case()` 中显式注入 `study_service` / `study_comparator`。

#### 17. `inferbench/interfaces/control_api/routes_studies_helpers.py` (Create · PR-0 & PR-1)

*   **Type / Scope**: Study Routes Infrastructure Helper (`~220 LOC`)
*   **Proposed Changes**:
    *   **PR-0**：从 `routes_studies.py` 原样迁出 `_parse_actor`、`_if_match`、`_now`、`_lease_ttl`、`_fail`、`_run_job`、`_find_existing_job`、`_request_fingerprint`、`_require_study_control`、`_pareto_axes`、`_json_body`，零行为变更。
    *   **PR-1**：加固 `_require_study_control(service, study_id, request, action=...)`——**第一步无条件先加载 `bundle = service.study_repo.get_study(study_id)` 并校验 `if bundle.study.origin == "imported": raise ImportedStudyReadonlyError(...)`**（置于 `principal is None` 与 `principal.is_admin` 短路判断**之前**），确保包括管理员在内的任何身份对导入态记录发起写操作均统一返回 **`409 Conflict`（`IMPORTED_STUDY_READONLY`）**；第二步再校验非管理员且非创建人时返回 **`403 Forbidden`**。同时在 `_fail()` 中精确映射：`ImportedStudyReadonlyError -> (409, "IMPORTED_STUDY_READONLY")`、`ParamDriftError -> (409, "PREFLIGHT_PARAM_DRIFT")`、`EndpointUnreachableError -> (503, "NODE_UNAVAILABLE")`、`InvalidPreflightEndpointError -> (422, "INVALID_ENDPOINT")`。

#### 18. `inferbench/interfaces/control_api/routes_studies.py` (Modify · PR-0, PR-1 & PR-2)

*   **Type / Scope**: Study REST Router (`~560 LOC`)
*   **Proposed Changes**:
    *   **PR-0**：保留全部 21 个 `@router.<method>` 路由函数在本文件（维持 `test_agent_skills_sync.py` 固定 11 路由文件扫描），并且**每个受控写路由函数体内必须保留直接字面调用 `_require_study_control(service, study_id, request, ...)`**（直接从 `routes_studies_helpers` 导入原名函数，严禁改名或包进高阶装饰器，确保通过 `test_agent_skills_sync.py:501-542` 静态正则审计）。
    *   **PR-1**：`confirm_study`、`resume_study`、`retry_arm`、`skip_arm` 统一委托 `service.study_scheduler`；修改 `resume_study` 的前置校验 `preresume()` 放行 `confirm_mode == "live_reprobe"`（无需传入 `token`）；`preflight_arm` 校验若客户端传入非空 `body.get("endpoint")` 且与服务端 `service_registry` 解析地址不一致则抛 `InvalidPreflightEndpointError`（`422`），`dry_run=True` 时调用 `probe_arm_readonly` 返回完整探测与 `param_diff`；`get_study` 响应附加只读派生字段 `paused_reason`。
    *   **PR-2**：`aggregate_study` 路由剥离外部请求体中的 `run_summaries` 字段以防客户端伪造指标覆盖权威库，缺失 `run_id` 时经 `_fail(KeyError)` 返回 `404`。

#### 19. `inferbench/interfaces/control_api/routes_mirrors.py` (Modify · PR-4)

*   **Type / Scope**: Offline Mirror Batch Study Read-Only Routes (`~525 LOC`)
*   **Proposed Changes**: 新增 3 个只读路由（全部已认证用户可访问，`batch_id` 不存在返 `404`）：
    *   `GET /v1/mirrors/batches/{batch_id}/studies` → `{"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, "studies": items, "count": len(items)}`
    *   `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}` → `{"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, **normalized_bundle, "run_summaries": batch_run_summaries}`
    *   `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}/scorecard`（可选 Query：`baseline_arm_ref: str | None = None`、`stage_filter: str | None = None`）→ `{"data_scope": "offline_mirror", "readonly": True, "batch_id": batch_id, "scorecard_source": source, "scorecard": scorecard_dict}`（当传入非默认 `baseline_arm_ref` 时基于本批次 `run.json` 本地重算，默认参数直接返回冻结快照）。

#### 20. `inferbench/interfaces/control_api/service.py` & `inferbench/interfaces/control_api/app.py` (Modify · PR-1, PR-3 & PR-4)

*   **Type / Scope**: Control Plane Service & Lifespan Composition
*   **Proposed Changes**:
    *   **PR-1**：新增 `register_job_terminal_listener(cb)` 并在 `confirm_experiment_async._worker` 终态落库后通过独立守护单线程队列异步派发事件（严禁在持有 `self._lock` 时同步重入 `StudyScheduler`）；装配 `StudyScheduler`、统一 `is_node_busy`（先 `purge_expired_leases` 再查整机 `leases` 与 `service_repo.list_lease_scopes_for_node`）、基于遥测与拓扑缓存的在线服务空闲回调及共享投影指纹函数（修复 `_probe_study_gate_fingerprint` 硬编码 SGLang 问题）；在 `app.py:_lifespan` 按固定顺序执行 `service.reconcile_orphaned_jobs()` → `service.study_runner.recover()` → `service.study_scheduler.recover_in_flight()`（避免与 `service.__init__` 重复启动 `study_gate_watcher`）；在 `upgrade_readiness()` 拦截存在 `PREFLIGHT | RUNNING | WAITING_GATE | ANALYZING` 活跃 Study 或 `study_rollback_journal.phase != 'completed'` 的升级请求。
    *   **PR-3**：为 `StudyService` 绑定 `artifact_store.read_sampled_request_traces` 回调。
    *   **PR-4**：新增 `mirror_studies`、`mirror_study_detail`、`mirror_study_scorecard` 3 个只读委托方法。

#### 21. `inferbench/interfaces/web_ui/app-studies-render.js` (Create · PR-0, PR-2 & PR-3)

*   **Type / Scope**: Pure Vanilla JS Study View Renderer (`~430 LOC`)
*   **Proposed Changes**: 导出 `globalThis.InferBenchStudyRender`，统一消费 `StudyViewContext = { mode: "live" | "mirror", readonly: boolean, batchId: string, onOpenExperiment: (expId, arm) => void, onOpenNodeObserve: (nodeId, arm) => void, onAction?: (action, payload) => void }`：
    *   **PR-0**：迁出既有纯 HTML 格式化辅助函数与转义工具，零行为变更。
    *   **PR-2**：实现 `normalizeStudyBundle(payload)` 解析 7 键顶层扁平对象重建树结构；渲染中文术语映射、4 步进度条、含实时阶段进度/Δ%/P0 护栏灯与状态裁剪按钮的轨道/波次/方案卡片，以及 `paused_reason == "control_failed"` 阻断提示条与 3 步 `live_reprobe` 门禁核对卡。
    *   **PR-3**：渲染 L1 顶层决策横幅（推荐结论、三段置信区间说明、可比性状态徽章、`readonly=false` 时展示「导出离线对比镜像」主按钮）与 L3 三层可展开记分卡（汇总层、`per_atom_breakdown` 逐原子展开层、`guardrail_checks` 逐项实测 vs 阈值对账层、上下文隔离证据下钻按钮）。

#### 22. `inferbench/interfaces/web_ui/app-studies-charts.js` (Create · PR-0 & PR-3)

*   **Type / Scope**: Pure Vanilla JS Linked Dual-Chart SVG Engine (`~260 LOC`)
*   **Proposed Changes**: 导出 `globalThis.InferBenchStudyCharts`：
    *   **PR-0**：迁出既有 `renderStudyParetoSvg` 静态绘制函数，零行为变更。
    *   **PR-3**：升级为 L2 联动双主图（单次渲染上限 `<= 50` 个方案，全部文本经 `escapeHtml` 转义）：左图为交互式**帕累托前沿图**（支持切换延迟轴、中文单位、`↗ 更优` 方向提示、SLO 红黄阈值线与虚线超限参考点）；右图为**多指标相对基线偏离与 95% CI 发散条形图**（同时绘制 TTFT P95、TPOT P95、S2b TPOT P95 与单卡有效吞吐的 Δ% 条形与 95% CI 误差棒，按绿显著优 / 红显著劣 / 灰统计平局着色，吞吐在 `replicates < 3` 时仅绘点估计并标无误差棒标签）；内置悬停高亮注册表与 L3 表格行双向联动。

#### 23. `inferbench/interfaces/web_ui/app-studies-wizard.js` (Create · PR-0 & PR-2)

*   **Type / Scope**: Three-Tab Creation & Aggregate Wizard (`~390 LOC`)
*   **Proposed Changes**: 导出 `globalThis.InferBenchStudyWizard`：
    *   **PR-0**：迁出既有新建 Study 弹窗表单读取与 YAML/JSON 序列化逻辑，零行为变更。
    *   **PR-2**：实现三页签向导——页签 1「新建在线对照」动态渲染 `catalogCache` 25 真实原子与 8 套配方、4 类中文场景卡、每方案 `service_id` / `cli_params` / `purpose` / `role`（`control` | `candidate` | `quality_anchor`）、OFAT `parent_label` 及读写 `hardware_alignment` 的「无冲突自动并行 / 严格串行」开关；页签 2「对比已有压测记录」支持分页加载并勾选 ≥ 2 个已完成 `run_id`（精确区分同一实验下多轮历史 Run）直调 `POST /v1/studies/aggregate`；页签 3「YAML / JSON 导入」双向同步。

#### 24. `inferbench/interfaces/web_ui/app-studies.js` (Modify · PR-0, PR-2 & PR-3)

*   **Type / Scope**: Online `#studies` View Controller (`~470 LOC`)
*   **Proposed Changes**:
    *   **PR-0**：委托 `InferBenchStudyRender`、`InferBenchStudyCharts`、`InferBenchStudyWizard`，保留 `globalThis.__studyTest` 测试钩子，行数从 `798 LOC` 降至 `<= 470 LOC`，零行为变更。
    *   **PR-2**：在 `studyCanMutate(study)` 首行显式增加 `if (!study || study.origin === "imported") return false;`；对 `study.*` SSE 事件增加 `350ms` 防抖合并；门禁卡绑定 `preflight?dry_run=true` 与 `resume`（`confirm_mode="live_reprobe"`）及可视化波次审批勾选；构造 `liveCtx` 将「查看压测」绑定至 `loadExperimentDetail(expId)`、「查看节点监控」绑定至 `openNodeObserveDialog(nodeId)`。
    *   **PR-3**：将 `COMPLETED` 状态归入左侧「已结束」筛选，打开 `COMPLETED` / `ANALYZING` 记录时自动加载记分卡并聚焦「对比报告」页签；「导出离线对比镜像」按钮预填当前 `study_id` 跳转/触发 `POST /v1/mirrors/export`；将 `promote`（`seal` / `publish`）与 `rollback` 收纳至「更多操作 → 变更发布（可选）」二级菜单。

#### 25. `inferbench/interfaces/web_ui/app-offline-studies.js` (Create · PR-4)

*   **Type / Scope**: Offline `#offline` Batch Study Read-Only Controller (`~290 LOC`)
*   **Proposed Changes**: 导出 `globalThis.InferBenchOfflineStudies`，挂载于 `#offline` 批次只读分析的「A/B/N 对照报告」子 Tab：调用 `/v1/mirrors/batches/{batch_id}/studies*` 加载批次内 Study 列表、详情（含内嵌 `run_summaries`）与记分卡；注入 `mirrorCtx`（`mode: "mirror"`, `readonly: true`, `batchId`）复用 `InferBenchStudyRender` 与 `InferBenchStudyCharts`（零写控件渲染）；`mirrorCtx.onOpenExperiment` 打开基于本批次内嵌 `run_summaries` 的只读摘要抽屉，`mirrorCtx.onOpenNodeObserve` 通过 `#offline?tab=history&detail=nodes&batch=<batch_id>` 路由跳转至同批次只读节点观测（亦可跳转 `metrics` / `services` / `topology` 子视图），绝不请求主库或在线实时节点接口。

#### 26. `inferbench/interfaces/web_ui/{app-refresh-scope,app-workspace,app-runs,app-offline}.js`, `index.html`, `styles.css` (Modify · PR-0, PR-2, PR-3 & PR-4)

*   **Type / Scope**: Shared Web UI Navigation, Deep-Links & Styling（全部 JS 严格 `<= 800 LOC`）
*   **Proposed Changes**:
    *   **PR-0**：在 `index.html` 注册 `<script>` 标签，确保 `app-studies-render.js`、`app-studies-charts.js`、`app-studies-wizard.js` 在 `app-offline*.js` 与 `app-studies.js` 之前加载。
    *   **PR-2**：为保护仅余 19 行空间的 `app-workspace.js`（`781/800 LOC`）与仅余 9 行空间的 `app-core.js`（`791/800 LOC`），将通用 hash-query 解析与拼接工具函数（`parseLocationHashQuery`、`setHashRouteWithQuery`）落地至余量充足的 `app-refresh-scope.js`（`206/800 LOC` → `~245 LOC`）；`app-workspace.js` 仅增加 5–7 行委托调用支持 `#studies?study_id=&tab=`、`#runs?exp=`、`#nodes?observe=`（调用既有 `openNodeObserveDialog(nodeId)`，无需改动 `793 LOC` 的 `app-node-observe.js`）与 `#offline?tab=history&detail=studies&batch=&study=`；`app-runs.js` 在解析到 `#runs?exp=<id>` 且当前列表未命中时直接请求 `GET /v1/experiments/{id}` 打开详情抽屉；`styles.css` 增加轨道进度条与 3 步门禁卡样式。
    *   **PR-3**：在 `styles.css` 增加 L1 决策横幅、L2 双主图悬停联动与 L3 可展开记分卡样式。
    *   **PR-4**：`app-offline.js`（`795/800 LOC`）第 186 行原位单行将 `data.items` 替换为 `data.studies || data.items`（净增 `0 LOC`）；`index.html` 将 `#offline` 原「快照对比」标签更名为「双镜像包差异」、新增「A/B/N 对照报告」子 Tab 并挂载 `app-offline-studies.js`。

#### 27. `inferbench/adapters/packaging/offline_kit_builder.py` (Modify · PR-0 & PR-4)

*   **Type / Scope**: Packaging Integrity Allowlist
*   **Proposed Changes**:
    *   **PR-0**：向 `CONTROL_PLANE_REQUIRED_PATHS` 补录 3 个新建模块（`inferbench/interfaces/web_ui/app-studies-render.js`、`app-studies-charts.js`、`app-studies-wizard.js`）以及此前遗漏的全部 6 个既有离线工作台脚本（`inferbench/interfaces/web_ui/app-offline.js`、`app-offline-metrics.js`、`app-offline-readonly.js`、`app-offline-nodes.js`、`app-offline-services.js`、`app-offline-topology.js`）。
    *   **PR-4**：向 `CONTROL_PLANE_REQUIRED_PATHS` 补录 `inferbench/interfaces/web_ui/app-offline-studies.js`。

#### 28. `inferbench/interfaces/cli/cmd_study.py` (Modify · PR-1 & PR-4)

*   **Type / Scope**: CLI Study Subcommands (`~495 LOC`)
*   **Proposed Changes**:
    *   **PR-1**：本地直连模式运行路径统一委托 `StudyScheduler`；`inferbench study resume` 新增 `--manual-confirm` 与 `--expected-fingerprint` 选项映射 `POST /v1/studies/{id}/resume`（`confirm_mode="live_reprobe"`）。
    *   **PR-4**：新增 3 个子命令以对齐 HTTP 契约：`inferbench study validate --study <id>` → `POST /v1/studies/{id}/validate`；`inferbench study patch --study <id> --if-match <ver> --spec <json_or_yaml>` → `PATCH /v1/studies/{id}`；`inferbench study trace --study <id> --arm <arm_ref>` → `GET /v1/studies/{id}/arms/{arm_ref}/trace`。

#### 29. `inferbench/interfaces/dsh_skills/tool_contract.json`, `.agents/skills/{inferbench-study,inferbench-observability}/SKILL.md`, `.agents/AGENTS.md`, `AGENTS.md`, `README.md`, `docs/architecture/inference-optimization/inferbench-agent-skills.md`, `docs/assets/agent-skills-map.svg`, `inferbench/EGM.md` (Modify · PR-4)

*   **Type / Scope**: Agent Tool Contracts, Skills & SSOT Documentation
*   **Proposed Changes**:
    *   在 `tool_contract.json` 新增 3 个只读离线镜像工具（总工具数从 `111` 更新为 **`114`**：`contract["tools"]` 从 `101` 增至 `104` + `node_deploy_tools` `10` = `114`），并注册进 `agent_first_ui_parity.offline.tools`：
        1. `list_mirror_studies`：`GET /v1/mirrors/batches/{batch_id}/studies`（`skill: "inferbench-observability"`）
        2. `get_mirror_study`：`GET /v1/mirrors/batches/{batch_id}/studies/{study_id}`（`skill: "inferbench-observability"`）
        3. `get_mirror_study_scorecard`：`GET /v1/mirrors/batches/{batch_id}/studies/{study_id}/scorecard`（可选 query `baseline_arm_ref`、`stage_filter`；`skill: "inferbench-observability"`）
    *   同步校准 `tool_contract.json` 既有 `preflight_study_arm`（移除外部 `endpoint` 参数、修正 `dry_run` query 契约）、`resume_study`（新增 `confirm_mode`、`expected_fingerprint_ack` 与对象数组 `approved_wave_arms`）、`create_study`（普通用户可创建）、`aggregate_study`（移除无效 `control_run_id`，明确 `arms[].role="control"` / `baseline_arm_id`）。
    *   在同一 PR 内同步更新：`.agents/skills/inferbench-study/SKILL.md`、`.agents/skills/inferbench-observability/SKILL.md`（及 `.agents/skills/inferbench-observability/references/offline-export-import-and-mirrors.md`）、`.agents/AGENTS.md`（第 3 节 `111 个工具` → `114 个工具`）、根 `AGENTS.md`、`README.md`、`docs/architecture/inference-optimization/inferbench-agent-skills.md`（补齐反引号引用的 3 个新工具名）、`docs/assets/agent-skills-map.svg`（`"111 项"` → `"114 项"`）与 `inferbench/EGM.md`。

#### 30. `tests/inferbench/test_clean_architecture_boundaries.py` (Modify · PR-0 & PR-1)

*   **Type / Scope**: Clean Architecture & LOC Budget Gate
*   **Proposed Changes**:
    *   **PR-0**：将 `inferbench/application/study_gate_tokens.py` 与 `inferbench/interfaces/control_api/routes_studies_helpers.py` 加入 `test_atomic_and_ledger_modules_respect_loc_budget` 的 `checked` 列表。
    *   **PR-1**：将 `inferbench/application/study_scheduler.py` 加入同一 `checked` 列表（新增 `app*.js` 已由既有 `web_ui/app*.js` 通配规则自动覆盖）。

#### 31. `tests/inferbench/test_study_e2e_closed_loop.py` (Create · PR-1 & PR-4)

*   **Type / Scope**: Offline End-to-End Test Suite (`T1`–`T3`，100% 离线，零手工注入终态)
*   **Proposed Changes**:
    *   **PR-1（`T1` & `T2`）**：基于 `tmp_path` SQLite + `127.0.0.1:0` 本机 Mock OpenAI SSE 服务构建真实闭环：
        *   `T1`：验证多服务物理无冲突自动并行、共享物理节点排队、`same_host_serial` 严格串行、同机 `live_reprobe` 零 `gate_token` 放行、端点不可达 `503` 硬阻断及参数漂移 `409 PREFLIGHT_PARAM_DRIFT` + `COMPARABILITY_ENV_MISMATCH` 豁免放行；
        *   `T2`：验证双臂并发完成触发 `advance_study` 时的锁安全与乐观锁退避重试、`_confirm` 后写库异常补偿中止与租约释放、`replicates = 3` 第 1–2 轮完成保持 `EXECUTING` 不提前封板及中途失败短路、`control` 臂失败保持 `RUNNING` + `paused_reason="control_failed"` 阻断后续臂与 `retry`/`skip` 恢复、模拟控制面崩溃重启 `recover_in_flight()` 全状态恢复、多轨锦标赛 `WavePromoter` + Finals + `S4`。
    *   **PR-4（`T3`）**：验证 `inferbench.mirror.v2` 导出（含 `scorecard_snapshot.json` 注入敏感凭据触发 `SecretLeakBlockedError` 阻断断言与 `redacted` 模式同源匿名化一致性）→ 同一 `study_id` 双时间点镜像导入批次物理隔离共存 → 删减 `scorecard_snapshot.json` 模拟旧归档基于 `snapshot_dir` 自动降级重算 → 升级前无 `mirror_studies` 表旧 `mirror.db` 兼容读取 → 管理员与普通用户对导入态写请求统一返回 `409 IMPORTED_STUDY_READONLY`。

#### 32. `tests/inferbench/{test_study_workflow,test_study_cli_api,test_study_security,test_study_acceptance_hardening,test_web_ui_resilience,test_agent_skills_sync,test_offline_mirror_unified}.py` (Modify · PR-1 through PR-4)

*   **Type / Scope**: Security, Storage, UI Harness (`T4`) & Contract Sync (`T5`) Tests
*   **Proposed Changes**:
    *   **PR-1**（`test_study_workflow.py`、`test_study_security.py`、`test_study_acceptance_hardening.py`）：新增 `preflight_arm` 非一致 `body.endpoint` `422` 拒绝断言、只读查询不触发 `BEGIN IMMEDIATE` 写锁断言、存量旧库 `_ensure_column` 升级与旧格式 `primary|retry:{n}` 幂等键 60s 回滚兼容断言、`upgrade_readiness()` 拦截 `PREFLIGHT/RUNNING/WAITING_GATE/ANALYZING` 与未完成 `study_rollback_journal` 断言。
    *   **PR-2 & PR-3**（`test_study_workflow.py`、`test_web_ui_resilience.py` — `T4`）：新增 `is_active == 0` 归档后多 replicate `run_id` 正常聚合、`requests.jsonl.gz` 流式采样 `request_block_bootstrap` 三段式 CI（`replicates = 1 / 2 / 3`）与 `per_atom_breakdown`/`guardrail_checks` 断言；扩展 Node VM UI Harness 验证 25 真实原子向导、OFAT `parent_label`、7 键扁平 Bundle 树重建、L2 双主图 SVG XSS 转义、在线原位下钻与 hash-query 深链。
    *   **PR-4**（`test_web_ui_resilience.py` — `T4`、`test_agent_skills_sync.py` — `T5`、`test_study_cli_api.py`、`test_offline_mirror_unified.py`）：验证 `#offline` 只读报告零写按钮且下钻严格路由至批次作用域（不调主库 `GET /v1/experiments/{id}` 或在线节点弹窗）；更新 `test_agent_skills_sync.py` 工具计数断言 `101 → 104` / 总数 `111 → 114`；验证 CLI `validate`/`patch`/`trace`/`resume --manual-confirm`；迁移 `test_offline_mirror_unified.py` 导入 Study 断言至批次 `mirror_studies`。

### Verification Plan

*   **Static Analysis, Syntax & Text Hygiene**：
    *   `.venv/bin/ruff check .`
    *   `for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done`
    *   `git diff --check`
    *   `.venv/bin/python -c "import pathlib, subprocess; files = subprocess.check_output(['git', 'status', '--porcelain'], text=True).splitlines(); paths = [pathlib.Path(line[3:]) for line in files if line and pathlib.Path(line[3:]).is_file()]; bad = [str(p) for p in paths if p.read_bytes().startswith(b'\xef\xbb\xbf') or b'\r' in p.read_bytes()]; assert not bad, bad"`（校验全部新增/修改文件为无 BOM 纯 UTF-8 LF）
    *   `bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh deploy/k8s/verify-k8s.sh deploy/k8s/verify-installer-k8s.sh deploy/k8s/run-1221-ab-k8s.sh`（可选仓库基线检查，本次未改动 `deploy/*.sh`）
*   **Unit, Offline E2E & UI Harness Tests（100% 离线，零真实 GPU / 固定端口 / 外网）**：
    *   `.venv/bin/pytest -q tests/inferbench/test_study_*.py tests/inferbench/test_web_ui_resilience.py`
    *   `.venv/bin/pytest -q`（全量测试通过，新增套件零 skip）
*   **Architecture, Contract & Packaging Gates**：
    *   `.venv/bin/pytest -q tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_agent_skills_sync.py tests/inferbench/test_cli_and_skills.py tests/inferbench/test_dsh_closed_loop.py tests/inferbench/test_artifact_profiles.py tests/inferbench/test_artifact_payload_policy.py tests/inferbench/test_offline_mirror_unified.py tests/inferbench/test_inplace_upgrade_and_ota.py`（其中 `test_dsh_closed_loop.py`、`test_artifact_profiles.py` 与 `test_artifact_payload_policy.py` 校验 `CONTROL_PLANE_REQUIRED_PATHS` 静态资源完备性）
    *   `.venv/bin/python -m build --sdist --wheel --outdir dist .`（校验 `sdist`/`wheel` 发行包构建无遗漏；验收完毕后清理临时 `dist/` 产物）
*   **Pass Metrics**：全部受控 Python 与 `app*.js` 模块 `<= 800 LOC`；`T1–T5` 验收套件全绿（`T1–T3` 离线 E2E、`T4` Node VM UI Harness、`T5` 契约同步，零 skip）；`tool_contract.json` 与全部权威文档/SVG 精确对齐 `114` 项工具；流式请求延迟采样满足单 Stage `<= 2,000` 条样本且单 Run 内存/快照预算 `<= 128 KiB`。

--------------------------------------------------------------------------------

*Drafted with EGM*
