# InferBench 全站 UX/UI 重构设计与 Stitch 统一总仓架构

*   **Status:** Proposed (v4.1)
*   **Date:** 2027-01-02
*   **Target:** InferBench Control Plane Web UI（全部 10 个主视图 + 全局 `⌘K` 命令面板，桌面端 `>= 1280px`）
*   **Master Stitch Hub:** `12135776520754841717`（[InferBench 全站 UX/UI 设计系统与交互原型（统一总仓）](https://stitch.google.com/projects/12135776520754841717)，**66 画布节点 + 5 公共基础文件 = 71 文件 / 13 行严格模块矩阵**，公共基础文件含 `styles/tokens.css` · `styles/components.css` · `tailwind.config.js` · `components/ui-components.html` · `components/icon-system.html`）
*   **Code Baseline:** [index.html](../../inferbench/interfaces/web_ui/index.html) (`4,086 LOC`) · [styles.css](../../inferbench/interfaces/web_ui/styles.css) (`10,249 LOC`) · [tokens.css](../../inferbench/interfaces/web_ui/tokens.css) (`479 LOC`) · 43 个前端 JS 模块（临近 800 LOC 门禁模块：[app-workspace.js](../../inferbench/interfaces/web_ui/app-workspace.js) `799 LOC` · [app-core.js](../../inferbench/interfaces/web_ui/app-core.js) `798 LOC` · [app-compose.js](../../inferbench/interfaces/web_ui/app-compose.js) `798 LOC` · [app-nodes.js](../../inferbench/interfaces/web_ui/app-nodes.js) `798 LOC` · [app-compose-tune.js](../../inferbench/interfaces/web_ui/app-compose-tune.js) `792 LOC`）
*   **Companion Specs:** [ui-component-specification.md](ui-component-specification.md) · [ux-interaction-and-journeys.md](ux-interaction-and-journeys.md) · [best-practices-module-design.md](best-practices-module-design.md) · [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md)

## 1. 全站实机双态巡检基线（空态 + 真实有数据态）

在 `1440×900` 桌面视口下，分别完成两组浏览器实机只读巡检：**空态基准**（零节点零实验，41 步，覆盖 `#connect` 及 9 个现有主视图，其中 `#offline` 含 3 个子标签）与**真实有数据态**（8 节点异构混合集群 `6×Hygon + 2×Ascend`、98 条实验、21 个 Study、5 个历史离线镜像批次，127 步）。全程未捕获 JS 运行时异常，主区宽控制在 `1431px–1440px`（无全局横向溢出），但暴露出以下系统性 UX/UI 问题：

### 1.1 P0 — 严重阻断与状态语义冲突

| 编号 | 影响范围 | 实测现象 | 目标修复策略 |
|---|---|---|---|
| **P0-1** | `#services` / `#topology` / `#nodes` 抽屉 | 同一在线服务 `<service-1>` 在 `#services` 显示绿色「运行中 · 整机独占 · 空闲」+「整机锁」，在 `#topology` 却显示橙色「进程降级 · 单卡 · 老化」，而在 `#nodes` 抽屉头部称「无运行实例」且底部提示「未发现推理引擎进程」，中间却列出 2 条 `:30000` 模型条目；`#topology` 顶部 KPI 称「过期/未探测: 0 · 全部新鲜」，子标签「节点与容器」却有 3 台标橙色「老化」。 | 在既有 `/v1/nodes`、`/v1/services`、`/v1/topology/global` 响应中直接对齐单一服务端派生状态字段（**不新增 `/v1/cluster/projection` 端点**）：`freshness`（`fresh` `age_sec <= 90` / `aging` `90 < age_sec <= 300` / `stale` `age_sec > 300` / 节点心跳 `> 90s` 判 `offline`）、`lock_state` 与 `lock_holder`（统一由 `SqliteExperimentRepo` 活跃租约表派生）、`health`（由 `TopologyService` 与 `InferenceServiceRegistry` 同口径对账），消除跨页互斥徽章。 |
| **P0-2** | `#studies` | 已完成 Study 右侧同时出现「波次 1 · 草稿」「重复 1/5」「已锁定胜出方案」与「综合裁决：结论未决 / 待判定」，且已锁定后仍保留高亮「锁定胜出方案 / 选为胜者」按钮。 | 严格对齐 `inferbench/domain/study.py` 真实 `StudyStatus`（`DRAFT \| PREFLIGHT \| RUNNING \| WAITING_GATE \| ANALYZING \| COMPLETED \| PROMOTED \| ROLLED_BACK \| FAILED \| ABORTED \| ARCHIVED`）：将前端胜者锁定/终端态映射至 `COMPLETED`（且 `selected_winner_arm_id` 非空）、`PROMOTED`、`ROLLED_BACK`、`ABORTED` 与 `ARCHIVED`；进入上述状态后隐藏或禁用选胜变更按钮，头部徽标、进度条与裁决卡共同读取同一权威 `verdict` 与 `selected_winner_arm_id` 字段。 |
| **P0-3** | `#offline`（快照对比） | 选定 2 个不同历史批次点击「开始对比」后，未渲染任何差异数据或错误提示，界面停留在 `基准 (A)： — ⇄ 对比 (B)： —`。 | 修复 `POST /v1/mirrors/compare` 响应载荷绑定与异步错误反馈；返回可比性诊断（如模型或硬件平台不一致原因）时渲染可比性配对助手（`.ib-compat-assistant`）与重选引导，可比批次直接渲染吞吐/TPOT/KV 差值对比卡与明细表。 |
| **P0-4** | `#connect`（冷启动未登录） | 首次打开登录页在无任何输入前，后台即发起 `/v1/mirrors?kind=export&limit=10` 与 `/v1/scoring-presets` 请求并触发 `401 Unauthorized`，直接将空输入框标红并误报红色「会话已失效，请重新输入访问 Token。」 | 在真实预拉取调用点 `app-studies-scoring.js:173,547`（`ensurePresetsLoaded`）与 `app-offline-studies.js:99,174`（`loadRecentLocalExportsForStage`）增加 `if (!getToken()) return;` 守卫，并在 `app-core.js:247-255` 于 `!getToken()` 时抑制 `inferbench:auth-expired` 事件派发，仅在用户主动提交验证失败或既有会话失效时展示报错。 |

### 1.2 P1 — 体验核心痛点、信息密度与跨模块断点

| 编号 | 影响范围 | 实测现象 | 目标修复策略 |
|---|---|---|---|
| **P1-1** | `#overview` | 总高约 `1424px`（空态 `1260px`），首屏被大号 Hero 圆环、4 张重复 KPI、4 个遥测胶囊与 4 步横条占满；Hero 与首张 KPI 重复展示 `8/8` 在线率，「快速开始」在 `900px` 底部被截断，「最近实验」与「算力节点」落入首屏以下；`1h 告警: 2` 不可点击下钻；底栏仅列 `4/8` 节点且缺 TTFT/TPOT/Goodput。 | 重构为**总览工作台**（`1440×1180`）：首屏 7:5 双栏聚焦「双平台吞吐与 HBM 双轨态势图」+「可点击行动中心（待锁 Study / 告警下钻 / 最佳实践效能优化机会）」，4 张零重复 Sparkline KPI，底栏内嵌 8 卡 HBM 热力条带与富指标实验速览。 |
| **P1-2** | `#nodes` | 3 列网格中 7/8 卡片同时渲染亮蓝实心「用于编排」按钮（视觉噪音过大），8 节点留出第 3 行右下角 1 格空洞；点击「更多详情」仅纵向撑高单卡撕裂整行，且重复汇总值；缺少 `Hygon / Ascend` 架构筛选与批量 Agent OTA 入口；心跳耗时出现无解释负毫秒值；抽屉 Sparkline 无波动时写 `13% ... 13%`，阈值虚线缺数值标注。 | 原地演进**节点舰队与推理服务协同视图**：顶栏提供架构筛选与 `算力节点 / 推理服务 / 集群拓扑` 直达切换；紧凑型 OTA 升级横幅；节点卡降噪为幽灵态动作，内嵌 **8 卡 HBM/温度热力矩阵 SVG**（遵循 `IB_THRESHOLDS` `85% / 92%` 阈值）与清晰「时钟偏差」标注；详情统一改用右侧 `480px` 滑出抽屉。 |
| **P1-3** | `#services` | 缺失 `TP / PP / DP / EP` 并行策略与 `Prefill / Decode` 角色标签；「`<node-1>` · 整机锁」不可点击跳回节点/拓扑；单卡留白 `>50%`；空态缺少内嵌操作 CTA；高影响操作「清理缓存」紧邻「发起对照 / 编辑」缺乏分组隔离。 | 与 `#nodes` 共用「算力资源」协同壳层：表格/卡片显式展示并行拓扑与 PD 角色徽标，宿主机锁徽章可点击定位节点/泳道；「清理缓存」独立右侧隔离并配二次确认守卫；空态内嵌直达按钮。 |
| **P1-4** | `#compose` | 左侧表单高达 `2229px–2276px`，8 节点 3 行网格将「评测场景」挤至首屏底缘；「自定义原子」12 个分类胶囊折成 2 行，且裸露大量 `snake_case` 字段（`agent_healthy`、`ttft_p50_ms`）；未确认时前 3 步已预勾绿；右侧执行蓝图第 3 阶段条目长标题折行挤压行尾操作图标；右侧粘性栏下方留空。 | 落地 [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md)：单行上下文条替代 300px 节点网格，取消 `<details>` 截断，11 维度光学 SVG 图标 + 内嵌负载波形微图 SVG，中文化指标标签，步骤条严格按真实校验状态点亮。 |
| **P1-5** | `#runs` | 列表仅「实验 / 状态 / 创建时间」3 列，横向空间大面积闲置，缺失 `TTFT / TPOT / Goodput / HBM 峰值 / 门禁结果`；点开已完成导入实验的详情抽屉时，首屏固定渲染 **10 张「等待采样数据」空占位卡**（4+4+2），将真实指标挤出首屏；「总门禁 WARN」与 `11/13` 阶段标红 `FAIL` 冲突。 | 升级为 **7 列高密遥测台账**（含 `TTFT P95`、`TPOT P95`、`Goodput`、`HBM 峰值与趋势微图`、`门禁裁决` 与批量对比/导出条）；后端统一阶段门禁聚合口径（任意未豁免阶段 `FAIL` 则总门禁必为 `FAIL`，其次 `WARN`，全通过为 `PASS`）；右侧 `480px` 抽屉对静态已完成实验直接渲染阶段吞吐/TPOT 与 HBM/KV 双轨 SVG 曲线，不展示空占位卡，且全中文化门禁清单。 |
| **P1-6** | `#studies` | 左栏仅 `~270px` 宽，Study 标题与方法标签（`单因子正交 O...`）普遍截断；运行中 Study 同时重复显示状态标签；记分卡内重复出现亮蓝「导出离线对比镜像」造成重影；空态下左右分栏高度严重失衡（330px vs 530px）。 | 左栏放宽至 `340px` 并带实时状态角标与两行信息密度；主区统一导出按钮归属，保留既有 6 屏向导/调优抽屉/锁定记分卡/What-If 沙盒的清晰流转。 |
| **P1-7** | `#activity` | 29 条事件中约 **21 条直接渲染 `[event] event`** 占位符；「全部 29」不等于各分类之和（0+8+0）；周期性「节点注册」心跳刷屏无折叠；无关键字搜索；左栏仅 175px 高，右侧诊断卡与顶栏功能重复。 | 建立完整事件中文映射字典与未映射兜底摘要（显示事件类型 + 目标实体）；在后端 `GET /v1/events`（`routes_experiments.py:46` `limit=100` 缓冲）同步对周期心跳做聚合防告警饥饿，前端叠加时间窗折叠、关键字搜索并收敛右侧冗余诊断按钮。 |
| **P1-8** | `#offline` | 导航嵌套达 **4–5 级**；`分实例指标` 数值右对齐紧贴 TTFT 红点且搜索框被截断；`只读节点` 表格 7/7 行 `HBM / 利用率` 显示 `—`（但详情有真实值），末态单卡矩阵称 `0 张加速卡`；`只读服务` 缺失宿主机/端口/实例 ID 导致同名模型不可区分，全量 `HBM/KV` 为 `—`；`集群拓扑` 纵向膨胀至 **`3884px`**（14 个雷同北向网关 + 7 组宿主机），且错误标注「`单卡`」与 `GPU 0–7` 矛盾；`A/B/N 对照报告` 空态右侧残留空心幽灵边框。 | 扁平化为 **2 级模式导航**（`批次只读诊断` / `导出镜像` / `导入镜像` / `双快照对比`），以 **100% 钴蓝-石板灰**重构统一诊断工作台（屏 `14`，淘汰旧 `#780037`/`#9D174D`）：整合综合裁决、S0/S1 六门禁、500 题 8 维度雷达 SVG、正确标注 `GPU 0–3 · TP4` 的分实例组合柱线图，以及含 `宿主机与端口`、真实指标值、充足间距、带描边 `展开曲线` 的宽表与 4 路 Sparkline。 |

### 1.3 P2 — 视觉打磨、全局控件与文案一致性

*   **顶栏状态胶囊矛盾**：空态下顶栏显示绿底「在线 · 0 节点」，与首屏红字「待接入」冲突；改为 0 节点中性/琥珀态「待接入 · 0 节点」，有节点时按在线/告警状态着色并支持点击直达。
*   **跨页术语分裂**：统一为 **`待确认`**（淘汰「待审批」）、**`集群拓扑`**（淘汰「全局拓扑」）、**`单次压测`**（淘汰「新建实验 / 编排台」混用），并全面中文化原始 `snake_case` 芯片。
*   **全局 `<select>` 垂直对齐缺陷**：`#topology` 与 `#offline` 多处原生 `<select>` 文字与箭头贴顶未居中；统一声明固定行高、`padding-block: 0`、`appearance: none` 与居右自定义矢量箭头。
*   **URL Hash 与按钮细节**：`总览` 导航统一 `#overview`（不退化为 `/`）；`#overview` 0 值指标去除橙色强调条；`#services`「归档」补充次级描边；`#topology` 修复筛选栏半截分割线、搜索框截断以及 `变更动态` 错挂架构筛选条；`#compose` 验收标准卡片修复孤字折行、9 配方偶数对齐；`#runs` 双组筛选胶囊增加标签与竖线分隔，去除重复空态页脚；`#nodes`/`#services`/`#offline` 在总数为 `0` 时显示首次引导态而非「无符合筛选条件」。
*   **登录后路由落点（兼守离线模式隔离）**：严格保留 `app-workspace.js:574-586` 离线运行态路由不变量——当 `runtime_mode === "offline"` 时，初始化与登录后必须直落 `#offline` 隔离工作台；在线运行态（`runtime_mode !== "offline"`）登录后统一落 `#overview`（空集群由总览行动中心一键直达接入向导，不再直接跳 `#nodes`）。
*   **内部实现表述零显化**：界面可见文案严格面向业务与推理工程，不出现内部架构术语（如「松耦合」「桥接层」「桥接视图」「单向只读采集」「理论研究库」）。

### 1.4 目标与非目标（Goals & Non-Goals）

*   **目标（Goals）**：
    1. 统一跨页面状态真源（`freshness`、`health`、`lock_state`、`StudyStatus`、阶段门禁聚合）并清零实机巡检暴露的全部 P0/P1 阻断缺陷。
    2. 贯通 `J0–J5` 六大桌面端闭环用户旅程，通过 URL 参数透传与 `.ib-handoff-bar` 减少高频跨模块重复填表。
    3. 落地双平台 `#best-practices` 模块（仅支持 `海光 BW1100` 与 `华为 910B3`），实现理论选型/红线/标杆与现网实况核对的架构解耦与业务联动。
    4. 建立单一真源的钴蓝-石板灰 UI 组件、双色光学图标、内联矢量 SVG 图表与 `.panel-math` 科学公式背景规范，全过程严守零前端构建与 `<= 800 LOC` 模块上限。
*   **非目标（Non-Goals）**：
    1. 不引入前端打包构建链（Vite/Webpack/React/Tailwind 运行时）或第三方图表库（ECharts/Chart.js），生产继续以原生 HTML/CSS/JS 单包直出。
    2. 不做 `< 1280px` 小屏或移动端响应式适配与对应测试。
    3. 本期 `#best-practices` 不引入海光 BW1100 与华为 910B3 之外的第三平台或占位数据。
    4. 不新建后端全局搜索接口 `/v1/search` 或聚合投影接口 `/v1/cluster/projection`；生产编码不包含 `G → X` 双键和弦跳页、`?` 快捷键浮层及拓扑 `OptionA`/`OptionC` 备选布局。
    5. 不绕过现有两阶段人工确认（`If-Match` / `Idempotency-Key` / `X-Actor`）与节点独占租约互斥机制。

### 1.5 核心领域术语表（SSOT）

> 本表为 5 份 UX/UI 与架构规范的单一术语真源，配套背景参见 [docs/architecture.md](../architecture.md) 与 [AGENTS.md](../../AGENTS.md)；其余 4 份配套规范直接引用本节，不重复展开定义。

| 术语 | 工程定义与系统边界 |
|---|---|
| **Profile / 原子实验（Atom）/ 场景配方（Recipe）** | InferBench 发压编排三层模型：内置 **25 个 Profile**（外加 `env_probe`/`cache_cleanup` 两个辅助阶段）、**27 个 MECE 原子实验**（归属 11 个调优维度）、**9 套官方场景配方**与 **5 套打分预设**。 |
| **双模四引擎** | 发压位置分 `remote`（控制面远端发压）与 `local_agent`（节点近端发压）两模；压测引擎支持 `httpx`、`evalscope`、`sglang_bench`、`vllm_bench` 四引擎。 |
| **Goodput** | 在满足预设 TTFT、TPOT 与错误率 SLO 门禁约束下的有效输出吞吐（`tok/s`），用于剔除超延迟或高错误率换取的虚高吞吐。 |
| **S0 / S1 六门禁 / S4** | `S0` 为宿主机与硬件底座环境预检（驱动/固件/xGMI P2P/NUMA/PCIe ACS/`iommu=pt`/NTP 时钟）；`S1 六门禁` 为压测与评测六项硬约束（探活、HBM 安全水位、TTFT/TPOT 延迟、零错误与空回复、前缀/KV 稳定、工具调用与契约合法性）；`S4` 为 24 小时稳态浸泡门禁（检核 HBM 零泄漏斜率与长时错误率漂移）。 |
| **500 题 8 维度评测 & TP4 H1–H6 分诊** | 离线智能防降智统一评测集（500 题覆盖 8 个能力维度）；`TP4` 此处指**质量退化根因分诊阶段**（对应 `H1–H6` 六类假设，排查量化/KV/解析器/采样回归），与推理并行策略中的张量并行徽标 **`TP=4` / `TP4`** 语义独立。 |
| **Study 门禁与两阶段采纳** | 多臂对照实验（`two_arm_ab` / `multi_arm_matrix` / `ofat_orthogonal` / `multi_track_tournament`）机制：`Gate-0 Preflight`（逐臂服务绑定预检）、`live_reprobe` + 签名 `gate_token`（切臂防误操作门禁）、`Waivers`（受审门禁豁免）、`Finals`（多赛道决赛轮）及 `seal → publish` 两阶段幂等采纳与回滚。 |
| **统一离线镜像与不可变证据仓** | `inferbench.mirror.v2`（兼容旧 `handback_v2`）为脱敏断网交付归档；`Upload-Once` 通过 `stage → commit` 写入物理隔离的只读 `mirror.db`；证据仓经 `quarantine/` 验签净化入 `vault/`，最终可导出 `<= 16 KiB` 的 `tuning-evidence-publication/v2` 摘要。 |
| **安全契约与 Stitch 映射口径** | `ErrorEnvelope` 为统一分层错误结构；变更接口须附 `X-Actor`、`If-Match`、`Idempotency-Key`。Stitch 总仓中的 `styles/tokens.css`（`--ib-*`）与 `tailwind.config.js` 仅用于静态原型画板，生产代码严格映射至零构建的 `inferbench/interfaces/web_ui/tokens.css`、`styles.css` 与原生 `app-*.js`。 |

## 2. 全站统一信息架构（4 组 10 视图 + `⌘K` 命令面板）

全部 10 个主视图共享固定 **`236px` 左侧导航栏（`#EEF4FB`）**与 **`56px` 全局顶栏**，最小设计视口 `>= 1280px`（设计画板基准 `1440px`），仅面向桌面端。

| 分组 | 导航入口 | 路由 Hash | 图标符号 | 核心职责与高频联动 |
|---|---|---|---|---|
| **总览** | `总览` | `#overview` | `ic-nav-overview` | 总览工作台：双平台态势图、待办与告警下钻、KPI Sparkline、4 旅程启动台与 8 卡热力条带 |
| **实验评测** | `单次压测` | `#compose` | `ic-nav-compose` | 原子实验工作台：紧凑上下文条、27 原子（11 维度光学图标 + 波形微图）、9 配方与调参弹窗 |
| **实验评测** | `A/B/N 对照` | `#studies` | `ic-nav-studies` | 3 步创建向导、逐阶段调优抽屉、锁定记分卡与帕累托图、What-If 沙盒试算 |
| **实验评测** | `实验记录` | `#runs` | `ic-nav-runs` | 7 列富遥测台账、批量对比/导出、右侧 `480px` 详情抽屉（双轨曲线 + 中文门禁） |
| **算力资源** | `算力节点` | `#nodes` | `ic-nav-nodes` | 节点舰队 + 架构筛选 + OTA 横幅 + 内嵌 8 卡 HBM/温度热力矩阵 + 服务协同表 |
| **算力资源** | `推理服务` | `#services` | `ic-nav-services` | 逻辑服务目录、TP/PP/DP/EP 与 PD 角色徽标、可点击宿主机锚点与高危操作隔离 |
| **算力资源** | `集群拓扑` | `#topology` | `ic-nav-topology` | 生产统一采用「宿主机分组泳道（`Host Swimlane`，`app-topology-swimlane.js`）」+ 容器/PID 分布 + Revision 变更动态（`OptionA`/`OptionC` 仅保留为 Stitch 归档设计探索） |
| **分析与知识** | `实时动态` | `#activity` | `ic-nav-activity` | 中文事件映射流、服务端与前端协同心跳聚合、关键字过滤与精简连接诊断 |
| **分析与知识** | `离线分析` | `#offline` | `ic-package` | 扁平 2 级导航：批次只读诊断（统一钴蓝报告 + 8D 雷达 + 分实例宽表）、导出、导入、双快照对比 |
| **分析与知识** | `最佳实践` | `#best-practices` | `ic-nav-best-practices` | 双平台限定（`海光 BW1100` 144GB DCU / `华为 910B3` 64GB NPU），场景选型→适配图鉴→对比工作台→标杆研究→运维红线手册→现网实况核对 |

全局顶栏统一配置：**动态面包屑** + **`⌘K` 全局命令面板**（基于客户端已加载导航与内存缓存的节点/服务/实验/Study 索引实时过滤，不新增 `/v1/search` 后端接口）+ **语义准确的集群健康胶囊**（0 节点中性琥珀态 / 正常翠绿态 / 含告警琥珀态，支持一键跳转排查）+ **当前身份徽标**。

## 3. 统一视觉与交互系统（Cobalt-Slate Design System）

严格以生产 [tokens.css](../../inferbench/interfaces/web_ui/tokens.css)（`479 LOC`，含 `--p-*` / `--surface-*` / `--ink-*` / `--z-*` 及完整 `html[data-theme="dark"]` L350–479）为**唯一生产运行时令牌真源**，Stitch 总仓 `styles/tokens.css`（`--ib-*`）与 `tailwind.config.js` 仅作为静态原型画板的 1:1 映射层（生产环境不引入重复 `--ib-*` 表或 Tailwind 运行时；生产 `tokens.css` 中既有 `--violet*` 变量标注为已废弃，新增与重构界面禁止引用）：

*   **钴蓝-石板灰公共色彩与组件规范**：底色画布 `#F4F8FC`、侧边栏 `#EEF4FB`、卡片 `#FFFFFF`、主墨 `#0B1F3A`、主色钴蓝 `#2563EB`（海光 BW1100）、青蓝 `#0284C7`（华为 910B3）、语义色翠绿 `#059669` / 琥珀 `#D97706` / 绯红 `#DC2626`。**全面禁用**任何酒红/玫红/紫/粉营销色。共定义 **29 类公共组件**（详见 [ui-component-specification.md](ui-component-specification.md)，其中组件 `#28` `?` 快捷键浮层仅限 Stitch 原型探索，不纳入生产编码；组件 `#29` `.panel-math` 完整保留于生产）。
*   **双色光学 SVG 图标体系**：全站内联复用 `@components/icon-system.html` 中的 **168 枚**双色光学 SVG 符号（A–M 13 大业务域，功能型图标均采用 `.ic-duotone` 双层光学深度，无遗留 `16×16`/`20×20` 单线裸 SVG、无 Unicode 装饰字符、无外链 `<img>`）。
*   **标准化内联矢量 SVG 图表契约（18 类）**：Stitch 全仓累计 **347 幅**内联 SVG 可视化图表（60/60 业务屏均含图表），统一消费图表语义令牌与 `.ib-chart-card`/`.ib-chart-takeaway` 结论先行容器，声明 `<defs>` 柔和渐变、`#E2E8F0` 虚线网格、`11px` `tabular-nums` 刻度、关键阈值参考线（遵循 `IB_THRESHOLDS` `85% / 92%` 与 `95%` 熔断）与双层发光顶点。
*   **保留标志性数学公式 SVG 背景体系（组件 29，`.panel-math`）**：完整保留现网 `index.html` 与 `styles.css` 中以大模型和推理工程数学公式作为 SVG 背景的视觉设计——包括 `#connect` 右栏 7 组经典 LLM 公式（`.connect-panel-art`）与左栏 PD 分离拓扑（`.connect-banner-art`）、`#overview` Hero 5 组推理公式（`.hero-banner-art`）、`#studies` 空态与头部卡片（`.study-empty-art` / `.study-card-art`）、`#best-practices` 双平台 Roofline/KV 公式（`.bp-hero-art`），以及覆盖全部 60 张业务屏的模块页头公式纹样（`.page-header-art`）。均采用 `STIX Two Math` 衬线、四相位柔和呼吸与方向性 `mask-image` 透明度遮罩（保障前景对比度 `>= 12:1`），并在生产 CSS 中强制加入性能与无障碍护栏：**对 `[hidden]` 视图及后台标签页（`document.hidden`）暂停 `.math-twinkle` 动画，并在 `@media (prefers-reduced-motion: reduce)` 下静态降级**。
*   **抽屉与控件统一规范**：对象深度详情（实验结果、节点实时观测、脚本预览、调优参数）统一采用右侧 **`480px`（复杂调优 `640px–920px`）滑出抽屉**，禁止内联撑高多列网格；全部原生 `<select>` 强制垂直居中对齐；卡片圆角 `10px–12px`、面板 `14px`、状态胶囊 `999px`。

## 4. 六大端到端无堵点闭环用户旅程（J0–J5）

在 [ux-interaction-and-journeys.md](ux-interaction-and-journeys.md) §1.2–1.3 与 Stitch 专板 `ds-03-ux-journeys-and-frictionless-flows.html` 中统一定义了 **J0–J5 六大端到端用户旅程**、12 项无堵点守则与跨模块 URL 带参预填协议（通过单行上下文条、带参预填与一键复跑压缩高频任务的手工重复操作步数，具体步数压缩率以编码落地后实测基线为准）：

```mermaid
flowchart LR
    subgraph J0["J0 首日冷启动与权限接入"]
        Z1["#connect 认证<br/>(零预拉取 401 误报)"] --> Z2["GET /v1/me 角色识别<br/>(online→#overview / offline→#offline)"]
        Z2 --> Z3["users-dialog<br/>令牌与 Skills 分发"]
    end

    subgraph J1["J1 节点纳管与全栈摸底"]
        A1["总览工作台 #overview<br/>(态势图 + Day-0 / 告警下钻)"] --> A2["算力节点 #nodes<br/>(SSH / 24h 注册码 / 8卡热力)"]
        A2 --> A3["推理服务 #services<br/>(拓扑同步 + 并行/PD徽标)"]
        A3 --> A4["集群拓扑 #topology<br/>(宿主机泳道与 PD 流向)"]
    end

    subgraph J2["J2 选型对标 → 压测验真"]
        B1["最佳实践 #best-practices<br/>(BW1100 / 910B3)"] --> B2["单次压测 #compose<br/>(带参预填 + 波形目录)"]
        B2 --> B3["实验记录 #runs<br/>(7 列台账 + 480px 曲线抽屉)"]
    end

    subgraph J3["J3 科学对照 → 采纳沉淀"]
        C1["A/B/N 对照 #studies<br/>(3 步向导 + 调优抽屉)"] --> C2["记分卡 & What-If<br/>(权威裁决与 seal→publish)"]
        C2 --> C3["最佳实践标杆台账<br/>(经校验实测收录)"]
    end

    subgraph J4["J4 异常/熔断分诊 → 降载复跑"]
        E1["实验记录 #runs<br/>(95% 熔断 / ErrorEnvelope 归因)"] --> E2["一键克隆降载<br/>(max_concurrency_cap 截断)"]
        E2 --> E3["单次压测 #compose<br/>(.ib-handoff-bar 差异复核复跑)"]
    end

    subgraph J5["J5 实时观测 → 离线交付复盘"]
        D1["实时动态 #activity<br/>(中文事件 + 心跳聚合)"] --> D2["离线分析 #offline<br/>(导出 / Upload-Once 导入)"]
        D2 --> D3["统一钴蓝诊断工作台<br/>(8D 雷达 + 可比性对比)"]
    end

    Z2 -.->|进入集群运营| A1
    A1 -.->|优化机会直达| B1
    A2 -.->|选入压测上下文| B2
    B3 -.->|通过提升基线| C1
    B3 -.->|失败/熔断分诊| E1
    B3 -.->|导出离线切片| D2
```

| 旅程 | 入口与上下文透传 | 关键断点修复 | 闭环出口 |
|---|---|---|---|
| **J0 首日冷启动与权限接入** | `#connect` → `GET /v1/me` → `#overview`（`runtime_mode === "offline"` 直落 `#offline`）→ `users-dialog` | 消除未登录 401 误报；离线运行态强制锁定 `#offline`；普通用户管理写操作前置锁标与协助请求单 | 身份明确、零误报登录并按角色/运行态进入正确工作台 |
| **J1 节点纳管与全栈摸底** | `#overview`（Day-0 引导 / 告警胶囊）→ `#nodes` → `#services` → `#topology` | 修复跨页状态与新鲜度矛盾；`#overview` 告警与 `#services` 宿主机锁支持点击直达定位 | 全集群拓扑新鲜度、8 卡水位与并行/PD 角色一致可查 |
| **J2 选型对标 → 压测验真** | `#best-practices` 选定 BW1100 或 910B3 方案 → `.ib-handoff-bar` 预填 `#compose` → 生成零流量 `DRAFT` 并确认启动 → `#runs` | 消除长表单与 `snake_case` 芯片；`#runs` 直接展示 TTFT/TPOT/Goodput/HBM 与静态双轨曲线 | 带完整双轨曲线与中文门禁的已归档实验记录 |
| **J3 科学对照 → 采纳沉淀** | `#runs` 提升基线或 `#studies` 3 步向导 → `Gate-0` 与 `live_reprobe` 签名切臂 → 记分卡/帕累托/What-If → 锁定胜者与 `seal → publish` | 对齐真实 `StudyStatus` 消除「已锁定 vs 待判定」冲突；加宽左栏避免截断；统一导出归属 | 唯一权威裁决结论并经服务端校验收录至标杆台账 |
| **J4 异常/熔断分诊 → 降载复跑** | `#runs` 95% HBM 熔断或 `ErrorEnvelope` 分层归因卡 → 一键携带 `max_concurrency_cap` 克隆至 `#compose` → 复核差异后安全复跑 | 消除失败后手工重填，并通过 `max_concurrency_cap` 按 `min(stage.concurrency, cap)` 截断避免误抬低并发阶段 | 参数可追溯修订并完成安全降载验证 |
| **J5 实时观测 → 离线交付复盘** | `#activity`（中文事件与心跳聚合）→ `#offline` 导出或 `Upload-Once`（`stage → commit`）→ 诊断工作台 / 双快照对比 | 将 4–5 级嵌套压平为 2 级；修复对比无输出、空态残影、表格 `—` 与 `3884px` 膨胀；统一钴蓝色系 | 可复核的离线诊断证据（含 8D 雷达、分实例宽表与可比性差异） |

## 5. Stitch 统一总仓架构与 13 行严格模块矩阵（v4.1）

全站 UI/UX 设计资产统一维护于 Stitch 主总仓 **`12135776520754841717`**（[InferBench 全站 UX/UI 设计系统与交互原型（统一总仓）](https://stitch.google.com/projects/12135776520754841717)），共 **66 个画布节点**（`DESIGN.md` v4.1 + `65` 张 `1440px` 桌面 HTML 屏幕）与 **5 个共享基础文件**（`styles/tokens.css`、`styles/components.css`、`tailwind.config.js`、`components/ui-components.html`、`components/icon-system.html`），合计 **71 文件**。画布严格遵循 **`1 行 = 1 独立模块`** 并按侧边栏顺序排布为 **13 行（`R00`–`R12`）**，列步距 `1560px`（间距 `120px`）、行间距 `420px`、等宽 `1440px`；经静态脚本核验满足：0 节点重叠、0 禁用色系残留、0 外链图片、0 裸露未翻译事件占位、60/60 业务屏含 `.panel-math` 数学公式背景与至少 1 幅内联 SVG 图表（全仓 `168` 枚光学图标、`347` 幅内联 SVG 图表）。本节为全站唯一权威 Stitch 屏幕索引，其余配套规范直接引用本表。

| 行号 | 模块与标题前缀 | 列数 | 交互阶段屏幕序列（从左到右 `C01..CK`） |
|---|---|---:|---|
| **R00** | `R00 · 设计系统` | 6 | `DESIGN.md` v4.1 · `ds-00`（三层 Token）· `ds-01`（29 公共组件）· `ds-01b`（浮层/守卫/空错）· `ds-02`（`1440×1620` 168 图标 + 18 类矢量图表 + 公式背景）· `ds-03`（6 大旅程与 12 项无堵点守则） |
| **R01** | `R01 · 全局接入与系统治理` | 4 | `00a`（独立分栏 `#connect` 认证套件）· `00c`（用户令牌与零 CLI Skills 分发）· `00b`（`⌘K` 命令面板与角色门禁；`?` HUD 仅原型探索）· `00d`（控制面原地升级中心与 60s 回滚） |
| **R02** | `R02 · 总览` | 2 | `00e`（Day-0 空集群引导与悬停下钻）· `00`（总览工作台：双平台态势与行动中心） |
| **R03** | `R03 · 单次压测` | 6 | `09b`（预填与节点抽屉）· `10`（9 配方与策略）· `09`（27 原子与 25 Profile）· `10b`（会话粘性与双模四引擎）· `11`（阶段精调与离线校验）· `11b`（两阶段确认与独占租约） |
| **R04** | `R04 · A/B/N 对照` | 10 | `16d`（多赛道锦标赛、事件流与空态）· `Step1Arms` · `Step2Workload` · `Step2TuneDrawer` · `PolicyWizard` · `16b`（YAML/预检/两阶段采纳）· `16`（调度与切臂门禁）· `16c`（臂 Trace、豁免与 S4 浸泡）· `ScorecardMainLocked` · `ScorecardWhatIfSandbox` |
| **R05** | `R05 · 实验记录` | 4 | `12`（7 列台账与详情抽屉）· `12d`（内联 4 轨曲线、批量工具栏与洞察）· `12b`（15s 滑窗监控与双运行对比）· `12c`（失败归因与基准反哺） |
| **R06** | `R06 · 算力节点` | 5 | `13`（异构节点舰队总览）· `13f`（SSH 5 步部署、24h 注册码与 OTA 确认）· `13b`（离线自举与金丝雀 OTA）· `13c`（单节点单卡矩阵与引擎指标）· `13d`（S0 8×8 P2P/NUMA 预检与安全删除） |
| **R07** | `R07 · 推理服务` | 2 | `13e`（逻辑服务台账与拓扑同步）· `13g`（480px 服务详情、重发现与受保护删除） |
| **R08** | `R08 · 集群拓扑` | 6 | `17`（全局拓扑与检查器）· `17c`（多集群切换、全量刷新与老化恢复）· `17b`（容器 PID 与修订审计）· `OptionB_HostSwimlane`（生产唯一主方案）· `OptionA_RoutingSpine` `[仅原型归档探索]` · `OptionC_TelemetryStudio` `[仅原型归档探索]` |
| **R09** | `R09 · 实时动态` | 2 | `15`（纯净全链路实时事件流与降噪筛选）· `15b`（SSE 断线自愈、令牌切换与脱敏审计导出） |
| **R10** | `R10 · 离线分析` | 6 | `14a`（导出与 Upload-Once 导入）· `14`（集中式离线工作台）· `14e`（纯断网运行态与历史曲线下钻）· `14c`（只读节点/服务/紧凑拓扑）· `14b`（双快照对比、离线 Study 与证据仓）· `14d`（关联运行、冻结事件与可比性助手） |
| **R11** | `R11 · 最佳实践 · 海光 BW1100` | 8 | `01`（场景选型）· `02`（适配图鉴与 144GB 脚本抽屉）· `03a`（对比工作台 · 多方案）· `03b`（对比工作台 · 1v1 蝴蝶对决）· `04`（标杆研究）· `04b`（入榜收录、对比篮与离线 HTML 导出）· `05`（运维红线手册）· `06`（现网实况核对） |
| **R12** | `R12 · 最佳实践 · 华为 910B3` | 5 | `07`（场景选型）· `07b`（适配图鉴与 64GB 显存/脚本抽屉）· `07c`（对比工作台 · 多方案与 1v1 蝴蝶对决）· `07d`（标杆研究与运维红线手册）· `08`（现网实况核对） |

### 5.1 备选架构比选（Alternatives Considered）

1. **引入前端构建链（Vite / React / Tailwind 运行时）或第三方图表库（ECharts / Chart.js）**：`Rejected by author:` 违背 InferBench 控制面零构建、单一 Python 包直出与内网断网零外部资产依赖约束，且显著增加发行包体积与 CSP 维护面；坚持零构建原生 HTML/CSS/JS + 生产 `tokens.css` + 内联矢量 SVG。
2. **新增后端聚合投影接口 `/v1/cluster/projection` 与全局搜索接口 `/v1/search`**：`Rejected by author:` 引入额外的服务端投影缓存失效复杂度，并导致 `tool_contract.json` 与 Agent Skills 冗余扩张；直接在既有 `/v1/nodes`、`/v1/services`、`/v1/topology/global` 响应对齐派生字段，前端 `⌘K` 基于已加载内存索引实时过滤。
3. **为 `#best-practices` 建设平行红线引擎、服务端 `jinja2` HTML 导出与后端 handoff 端点**：`Rejected by author:` 与现有 `EngineValidationRule` 重复建设，且 `pyproject.toml` `control` extra 不含 `jinja2`、服务端拼装 HTML 存在存储型 XSS 风险；改为复用 `EngineValidationRule`，并将离线 HTML 导出（前端 `Blob` + 严格转义）与 `#compose`/`#studies` URL 构造下沉至浏览器端，使后端 7 个路由与 7 个 `tool_contract.json` 工具保持 1:1 精确对齐。
4. **在生产代码中落地 `G → X` 双键和弦跳页、`?` 快捷键浮层及 3 套并行拓扑布局（Option A/B/C）**：`Rejected by author:` 运维控制台引入双键和弦状态机易与中文输入法/弹窗焦点冲突，三套并行拓扑增加三倍维护成本；生产收敛为 `⌘K` + `⌘B` + `Esc` + `⌘Enter` 与已落地的 `Host Swimlane` 单一主拓扑。

### 5.2 风险与缓解措施（Risks & Mitigations）

| 风险项 | 潜在影响 | 缓解措施 |
|---|---|---|
| **受控 JS 突破 `800 LOC` 门禁** | `app-workspace.js`（799）、`app-core.js`（798）、`app-compose.js`（798）、`app-nodes.js`（798）、`app-compose-tune.js`（792）直接追加代码将触发 `test_clean_architecture_boundaries.py` 失败 | 先迁出独立纯函数与渲染模块留出 `>= 60 LOC` 余量再合入新特性；每阶段必跑边界单测并同步更新 `CONTROL_PLANE_REQUIRED_PATHS`。 |
| **高频 SSE 与 `.panel-math` 动画重绘开销** | 多卡片内联 SVG 与四相位呼吸动画在长时间驻留或隐藏标签页消耗 GPU/CPU；`/v1/events` `limit=100` 可能被心跳占满 | 对 `[hidden]` 视图及 `document.hidden` 暂停 `.math-twinkle` 动画并降频轮询；尊重 `prefers-reduced-motion`；后端对周期心跳做聚合防止缓冲饥饿。 |
| **Node `vm` 离线前端测试加载隔离** | `test_blueprint_stage_labels.py:253-286` 与 `test_web_ui_resilience.py:270-285` 仅加载固定 JS 子集，直接调用新文件函数会抛 `ReferenceError`；文案改名会触发 `test_web_ui_resilience.py:153` 断言失败 | 所有跨文件新可视化钩子加 `typeof fn === "function"` 守卫，并同步更新 `test_web_ui_resilience.py:153` 文案断言。 |
| **离线断网模式（`runtime_mode === "offline"`）越权写入或路由错落** | 登录后强跳 `#overview` 会破坏纯离线只读隔离；在线写端点在离线态被误调将产生脏数据 | 保留 `app-workspace.js:574-586` 离线直落 `#offline` 逻辑；新增写端点统一拦截返回 `409 OFFLINE_MODE_UNSUPPORTED`；离线缺失探针信号显式标 `UNVERIFIABLE`。 |
| **API 路由、契约与 11 Skills 漂移** | `test_agent_skills_sync.py:322-345` 对路由/工具/参数/文档计数执行严格全等校验 | `#best-practices` 7 个 REST 路由与 7 个 `tool_contract.json` 工具 1:1 绑定，并在同一变更内同步 Skills 与文档计数。 |

## 6. 后续前端编码落地路线图（严守 `<= 800 LOC` 门禁）

### 6.1 跨阶段硬性不变量

1. **完整保留 `.panel-math` 数学公式 SVG 背景**：全阶段重构均须原样保留 `index.html` 与 `styles.css` 中现有的 `.connect-panel-art`、`.connect-banner-art`、`.hero-banner-art`、`.page-header-art` / `.header-motif`、`.study-empty-art`、`.study-card-art` 与 `.panel-math` 数学公式背景层，禁止扁平化移除；同步为新增 `#best-practices` 扩展 `data-header-art="best-practices"` 与 `.bp-hero-art`，并在 `styles.css` 补充 `[hidden]` 视图与后台标签页暂停 `.math-twinkle` 动画及 `prefers-reduced-motion: reduce` 静态降级。
2. **优先原地复用既有模块**：优先在 `app-observe.js`、`app-node-observe.js`、`app-node-cards.js`、`app-offline-metrics.js`、`app-studies-charts.js`、`app-topology-swimlane.js` 上原地演进（生产仅落地 `Host Swimlane`，不实现 `OptionA`/`OptionC` 与 `G→X`/`?` HUD），仅在既有文件逼近 `800 LOC` 或引入独立新域时创建新文件。
3. **脚本顺序与打包同步**：每个新增 `inferbench/interfaces/web_ui/app-*.js` 必须按依赖顺序挂载至 `index.html`（位于 `app-core.js` 之后、`app-workspace.js` 与入口 `app.js` 之前），并登记至 `inferbench/adapters/packaging/offline_kit_builder.py` 的 `CONTROL_PLANE_REQUIRED_PATHS`。

### 6.2 分阶段文件边界与变更清单

1. **阶段 1 — P0 缺陷、鉴权守卫与状态真源收敛（最小风险）**：
   *   `Modify` `inferbench/interfaces/web_ui/app-studies-scoring.js`（L173、L547 `ensurePresetsLoaded` 加 `if (!getToken()) return;` 守卫，同步对齐 `StudyStatus` 终端锁）。
   *   `Modify` `inferbench/interfaces/web_ui/app-offline-studies.js`（L99、L174 `loadRecentLocalExportsForStage` 加 `if (!getToken()) return;` 守卫）。
   *   `Modify` `inferbench/interfaces/web_ui/app-core.js`（`798 LOC`：先抽离令牌切换清理辅助函数至外部或精简冗余分支；在 L247–255 于 `!getToken()` 时抑制 `inferbench:auth-expired`；令牌切换时原子清空 `state.*` 缓存并关闭重连 SSE `EventSource`）。
   *   `Create` `inferbench/interfaces/web_ui/app-command-palette.js`（承载客户端内存 `⌘K` 命令面板与 `.ib-handoff-bar` URL 参数解析，从 `app-workspace.js` 迁出相关逻辑使其降至 `< 740 LOC`）。
   *   `Modify` `inferbench/interfaces/web_ui/app-workspace.js`（`799 LOC` 减负后：L139 `setView()` 保留 hash query 参数；L148–151 统一 `#overview` hash；保留 L574–586 `runtime_mode === "offline"` 直落 `#offline`；L169–227 修正 0 节点琥珀健康胶囊）。
   *   `Modify` `inferbench/interfaces/web_ui/app-studies-render.js`、`app-offline.js`（绑定 `POST /v1/mirrors/compare` 载荷与 `.ib-compat-assistant`）、`styles.css` 与 `tokens.css`（`<select>` 垂直居中、筛选竖线、搜索框最小宽、`[hidden]` `.math-twinkle` 暂停、`--violet*` 废弃注释）。
   *   `Modify` 后端真源对齐：`inferbench/application/topology_service.py`、`inferbench/interfaces/control_api/service.py`（对齐 `/v1/nodes`、`/v1/services`、`/v1/topology/global` 的 `freshness`/`health`/`lock_state` 及实验阶段门禁聚合口径）、`inferbench/interfaces/control_api/routes_experiments.py`（`/v1/events` 心跳聚合防缓冲饥饿）。
   *   `Modify` 测试断言同步：`tests/inferbench/test_web_ui_resilience.py`（L153 将 `"前往编排台生成第一份实验草稿。"` 随术语统一同步更新）。
2. **阶段 2 — 既有核心视图原地增强与超限文件拆分**：
   *   `Create` `inferbench/interfaces/web_ui/app-runs-ledger.js`（从 `app-runs.js` / `app-runs-helpers.js` 迁出 7 列高密遥测台账、`.ib-bulk-bar` 批量条及已完成态 `480px` 抽屉双轨 SVG 曲线，零空占位卡）。
   *   `Modify` `inferbench/interfaces/web_ui/app.js`（L93–104 `⌘K` 委派至 `openCommandPalette()`，完整保留 `⌘B` 侧栏折叠与 `Esc` 关闭浮层）。
   *   `Modify` 原地演进：`app-observe.js`（总览双平台态势与可点击行动中心）、`app-node-cards.js` / `app-node-observe.js` / `app-nodes.js`（遵循 `IB_THRESHOLDS` `85% / 92%` 8 卡热力矩阵与 `480px` 抽屉，保持 `< 760 LOC`）、`app-services.js` / `app-services-helpers.js`（并行与 PD 徽标、可点击宿主机锁、`flush-cache` 隔离确认）、`app-activity.js`（完整中文事件字典与兜底摘要、前端时间窗折叠）、`app-offline-readonly.js` / `app-offline-metrics.js` / `app-offline-nodes.js` / `app-offline-services.js` / `app-offline-topology.js`（2 级导航、钴蓝诊断台、紧凑折叠拓扑）。
3. **阶段 3 — 原子实验可视化（`#compose`）与双平台最佳实践（`#best-practices`）接入**：
   *   `Create` `inferbench/interfaces/web_ui/app-compose-visuals.js`（按 [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md) 落地，调用处加 `typeof ... === "function"` VM 测试守卫）。
   *   `Create` `inferbench/interfaces/web_ui/app-best-practices.js`、`app-best-practices-views.js`、`app-best-practices-bridge.js`（3 个 `<= 650 LOC` 正交模块，按 [best-practices-module-design.md](best-practices-module-design.md) 落地，含纯前端零依赖离线 HTML 导出与 handoff URL 构造）。
   *   `Modify` `inferbench/interfaces/web_ui/index.html`（挂载 `#best-practices` 入口与按依赖排序的 `<script>` 标签）、`app-blueprint.js`（L649 将 `⚡` 替换为 `ic-bolt-clean` SVG 并接入时序图钩子）、`app-compose.js` / `app-compose-helpers.js` / `app-compose-tune.js`（先迁出纯格式化/汇总函数保持 `< 750 LOC`，并处理公共参数向 `stages[]` 同步）、`inferbench/adapters/packaging/offline_kit_builder.py`（补齐 `CONTROL_PLANE_REQUIRED_PATHS`）。
4. **阶段 4 — 验收门禁**：
   ```bash
   for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
   .venv/bin/ruff check .
   .venv/bin/pytest -q \
     tests/inferbench/test_clean_architecture_boundaries.py \
     tests/inferbench/test_web_ui_resilience.py \
     tests/inferbench/test_blueprint_stage_labels.py \
     tests/inferbench/test_dsh_closed_loop.py \
     tests/inferbench/test_agent_skills_sync.py
   ```
   并在桌面 `1280×800` 与 `1440×900` 视口完成空态、有数据态、亮/暗主题（`html[data-theme="dark"]`）与 `runtime_mode === "offline"` 回归验证。
