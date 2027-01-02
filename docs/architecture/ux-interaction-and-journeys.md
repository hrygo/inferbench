# InferBench 全站 UX 交互法则、10 模块子流程与端到端用户旅程规范

*   **Status:** Proposed (v4.1)
*   **Date:** 2027-01-02
*   **Scope:** InferBench Control Plane 全部 10 个主模块 + 认证接入 + 运维弹窗 + 全局 `⌘K` 命令面板（65 张 Stitch 全交互专屏覆盖；`?` 快捷键 HUD 仅限原型探索）
*   **API Baseline:** 133 个 Control API 路由 / 119 个工具契约（`routes_{agent,experiments,mirrors,nodes,observability,services,studies,system,topology,users}.py`）
*   **Companion Specs:** [whole-site-ux-redesign.md](whole-site-ux-redesign.md)（含 §1.5 核心术语 SSOT、§4 `J0–J5` 全景总图与 §5 权威 Stitch 索引） · [ui-component-specification.md](ui-component-specification.md) · [best-practices-module-design.md](best-practices-module-design.md) · [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md)

## 1. 全站 UX 核心交互法则

### 1.1 六项全局交互法则

1. **两阶段零流量安全确认**：凡发起算力负载、切臂、采纳、滚动升级或删除的操作，均遵循「零流量草稿/预检（`plan`/`compose`/`preflight`/`upgrade-plan`）→ 展示影响面/锁状态/回滚路径 → 带 `If-Match` / `Idempotency-Key` / `X-Actor` 人工确认执行」。
2. **单一权威状态真源（Single Source of Truth）**：全站消除跨页互斥徽章——节点新鲜度（`fresh` `<= 90s` / `aging` `90–300s` / `stale` `> 300s` / 心跳 `> 90s` 判 `offline`）、服务健康与整机锁（`healthy / warn / degraded`、`lock_state`、`lock_holder`）、实验门禁（`PASS / WARN / FAIL`）与 `inferbench/domain/study.py` 真实 `StudyStatus`（`DRAFT / PREFLIGHT / RUNNING / WAITING_GATE / ANALYZING / COMPLETED / PROMOTED / ROLLED_BACK / FAILED / ABORTED / ARCHIVED` 及 `selected_winner_arm_id` 胜者锁定态）一律由既有后端响应统一派生下发，任意两个页面同一时刻必须呈现一致结论。
3. **RBAC 角色前置边界（`admin` vs `user`）**：登录后立即调用 `GET /v1/me` 识别角色。普通用户面对用户管理、节点纳管/OTA/删除、手工服务增删改、`rediscover`、拓扑全网强刷、采样器启停或控制面升级时，前端**前置展示只读/权限说明**，不盲调触发 `403`。其中 `POST /v1/services/{service_id}/flush-cache`（`routes_services.py:83`）向已登录 `user` 与 `admin` 开放（须附 `X-Actor`，受节点租约保护遇冲突返回 `409 CACHE_CLEANUP_LEASE_CONFLICT`），UI 须将其置于独立分隔区并配二次确认守卫，方便实验者在冷跑前安全清理缓存而不开放管理写权限。
4. **防黑洞轮询与 SSE 实时体验**：长任务（部署、压测等待、OTA）单次轮询 `<= 95s`；运行中页签优先复用 SSE 事件流与 15s 滑窗增量刷新，切回后台标签页自动降频；遇 `409 LeaseConflictError` 严禁绕锁强抢，清晰展示占锁实验并一键跳转。
5. **生产快捷键边界**：生产 Web UI 收敛并仅支持 4 组高频快捷键——`⌘K / Ctrl+K`（客户端内存索引命令面板）、`⌘B / Ctrl+B`（保留现有侧栏折叠）、`Esc`（关闭最顶层打开的弹窗/抽屉/浮层）、`⌘Enter / Ctrl+Enter`（提交当前激活的确认弹窗，强制拦截焦点位于 `<textarea>`、`[contenteditable]` 或中文输入法 `event.isComposing === true` 的情况）。`G → X` 双键和弦、`J / K` 列表游标及 `?` 快捷键浮层仅限 Stitch 原型探索，不纳入生产前端实现。
6. **文案与中文化词典**：
   *   统一术语：**`待确认`**（禁用「待审批」）、**`集群拓扑`**（禁用「全局拓扑」）、**`单次压测`**（禁用「新建实验 / 编排台」混用）、**`在线 · 8/8 节点`**（0 节点必为中性琥珀 **`待接入 · 0 节点`**）。
   *   全面中文化：原始 `snake_case` 指标字段（`ttft_p95_ms` → `首字延迟 P95`、`empty_content_count` → `输出空回复数`、`retracted_delta` → `KV 缓存抢占增量`、`spec_accept_length` → `投机解码接受长度`）严禁直接裸露于用户界面（仅在暗色终端代码 `<pre>` 块保留真实 CLI 参数原文）；`#activity` 严禁渲染字面 `[event] event`。
   *   内部架构词禁用：用户可见 UI 文案、标签页与横幅严禁出现「松耦合」「桥接层」「桥接视图」「单向只读采集」「理论研究库」等内部实现术语。

### 1.2 十二项无堵点交互守则（对应 `ds-03-ux-journeys-and-frictionless-flows.html`）

1. **冷启动零 401 误报与离线路由隔离**：未持有有效令牌前禁止触发受保护后台请求；认证成功后，在线模式（`runtime_mode !== "offline"`）统一落 `#overview`，纯离线模式（`runtime_mode === "offline"`，`app-workspace.js:574-586`）直落 `#offline` 隔离工作台。
2. **Day-0 空集群引导**：`0` 节点顶栏切中性琥珀「待接入 · 0 节点」，总览内置 4 步启动条直达 SSH/自举。
3. **跨模块带参预填（`.ib-handoff-bar`）**：覆盖 `J1–J5` 全站跨模块接收屏（`09b`、`12b`、`12c`、`13c`、`13e`、`14b`、`04b`、`studies/StudyCreationStep1Arms`），自动注入来源上下文参数并附 `查看差异`、`恢复默认` 与 `← 返回源模块` 逃生锚点。
4. **`409` 占锁三路逃生**：选节点或确认启动遇独占锁时，同步提供「一键切同架构空闲节点（推荐）」「保存零流量草稿稍后跑」「跳转查看占锁进度」。
5. **失败与 95% 熔断一键降载复跑**：`ErrorEnvelope` 中文根因卡直接给出推荐安全并发上限，一键克隆修订并回填 `#compose`。
6. **普通用户（`role="user"`）前置协作**：管理写操作前置锁标说明并提供一键 `复制管理员协助请求单`，零突兀 `403`。
7. **Study 单臂容错续跑**：单臂失败支持 `retry` / `skip` / `resume` / `waiver`，免整组重建重跑。
8. **离线快照智能可比性助手**：跨模型/跨平台不渲染 `— ⇄ —`，直接推荐同模型可比批次并支持仅对比可比维度。
9. **双态空页面分离**：总库 `= 0` 给主创建 CTA；总库 `> 0` 筛选 `0` 命中给筛选条件回显与一键 `清空筛选条件`。
10. **单一权威状态真源**：跨视图共享 `freshness`、`lock_state`、门禁与 `StudyStatus` 胜者锁定/终端态（`COMPLETED` + `selected_winner_arm_id` / `PROMOTED` / `ROLLED_BACK`），消除互斥徽章。
11. **导航 `<= 2` 级 + 全中文标签**：淘汰 4–5 级嵌套与非终端区 `snake_case`。
12. **全站 `⌘K` 与 `⌘B` 快捷键**：59/59 侧栏业务屏（不含纯全屏 `#connect` 登录页 `00a`）统一顶栏 `⌘K`（基于客户端内存索引实时过滤与 0 命中恢复）与 `⌘B` 侧栏折叠。

### 1.3 跨模块上下文透传与回退协议

> 前端实现要求：`app-workspace.js:setView()`（L139）切换视图时必须解析并保留 hash 查询串（`#view?key=val`），将瞬时交接参数交由 `.ib-handoff-bar` 消费与回显，在用户恢复默认或切离目标视图时清理临时参数。

| 起点 → 终点 | 标准路由参数契约 | 接收侧交互与回退 |
|---|---|---|
| `#best-practices` → `#compose` | `#compose?from=best-practices&platform_id=hygon_bw1100_144g&model_id=qwen4-35b-a3b&recipe_id=coding_agent_full_suite` | 顶部展示 `.ib-handoff-bar`（预填差异摘要 / 恢复默认 / `← 返回最佳实践`） |
| `#nodes` / `#services` → `#compose` | `#compose?from=nodes&node_id=bw1100-node-03&port=30000` | 单行上下文条自动锁定目标节点并静默触发 `/v1/nodes/{node_id}/models` 探活 |
| `#runs`（熔断/失败）→ `#compose` | `#compose?from=runs&clone=EXP-0419&max_concurrency_cap=48` | 自动带入历史配方并将各阶段并发按 **`min(stage.concurrency, max_concurrency_cap)`** 截断（不抬高原有 `c=1/4` 等低并发探活阶段），高亮标出修订项 |
| `#runs`（通过）→ `#studies` / `#best-practices` | `#studies?from=runs&baseline=EXP-0416` / `#best-practices?platform_id=hygon_bw1100_144g&promote_exp=EXP-0416` | 一键设为基线臂或唤起实测标杆收录确认，免手工录入指标 |
| `#overview`（告警）→ `#nodes` | `#nodes?filter=alert&observe=bw1100-node-02` | 自动高亮告警节点并滑出 `480px` 实时观测抽屉 |

## 2. M00 · 认证接入、用户令牌、平台升级与 `⌘K` 全局命令面板（R01 · 4 专屏）

*   **子模块清单**：
    *   `00a`：纯全屏 `#connect` 零误报认证套件（左右分栏 `.connect-window`：左栏暗色 PD 分离拓扑 `.connect-banner-art` 与星轨，右栏径向遮罩 `.connect-panel-art` 原样保留 7 组经典大模型数学公式底纹，下方附提交校验告警与原地续签状态条，彻底解耦系统弹窗）。
    *   `00c`：`users-dialog` 双 Tab 专屏（`用户与令牌` 含管理员建号、单次明文展示、轮换/启禁/删除；`远程接入与 Skills` 含 `0600 client.env` 零 CLI 初始化、版本指纹比对与 `inferbench-agent-skills.zip` 分发）。
    *   `00b`：展开态 `640px` `⌘K` 全局命令面板（4 分组模糊高亮 + 0 命中恢复态）与普通用户前置锁标协助单（画面附带 `?` 快捷键浮层原型探索，生产不落地 `?` 浮层）。
    *   `00d`：`platform-upgrade-dialog` 控制面原地升级中心独立专屏（`upgrade-readiness` 阻塞项门禁、双架构安装包管理、停服静态快照、`60s` 健康看门狗与自动回滚 5 阶段流水线）。
*   **关键 UX 修正**：冷启动未登录前严禁预请求受保护接口（`app-studies-scoring.js` `/v1/scoring-presets`、`app-offline-studies.js` `/v1/mirrors`），消除空输入框标红和「会话已失效」误报；认证成功后在线模式统一路由至 `#overview`，`runtime_mode === "offline"` 强制直落 `#offline`。

```mermaid
flowchart LR
    Open["打开控制面"] --> HasTok{"本地存在<br/>有效会话 Token?"}
    HasTok -- 否 --> Login["#connect 登录页<br/>(中性连通提示 · 无 401 误报)"]
    Login --> Submit["提交 Token (明文切换可用)"]
    Submit --> Verify{"GET /v1/me"}
    Verify -- 401 --> Err["明确提示: 令牌无效或已过期"]
    HasTok -- 是 --> Verify
    Verify -- 200 --> Mode{"runtime_mode ==<br/>offline?"}
    Mode -- 是 --> Offline["#offline 离线只读工作台<br/>(写操作 409 隔离)"]
    Mode -- 否 --> Role{"is_admin?"}
    Role -- admin --> Dash["#overview 总览工作台<br/>(空集群激活 Day-0 接入横幅)"]
    Role -- user --> DashUser["#overview 总览工作台<br/>(管理写操作前置只读提示)"]
    Dash --> Users["users-dialog<br/>创建/轮换/禁用/下载 Skills"]
```

*   **`users-dialog` 交互**：
    *   **Tab 1 `用户与令牌`（仅管理员）**：用户列表（角色、状态、最近活跃、创建数）+ `+ 新建用户`（生成后仅**单次明文弹窗展示**并支持一键复制）+ 行操作（`轮换令牌` / `禁用或启用` / `删除用户` 二次确认）。
    *   **Tab 2 `远程接入与 Skills`（全员）**：展示当前角色、控制面地址、脱敏 `client.env` (`0600`) 配置命令块、版本号/协议指纹与 `inferbench-agent-skills.zip` 一键下载入口。

## 3. M01 · 全站总览工作台（`#overview`，R02 · 2 专屏）

*   **子模块清单**：`00e`（Day-0 空集群 4 步启动台嵌入 5 组数学公式 `.hero-banner-art`、中性琥珀顶栏胶囊与悬停下钻微卡片） · `00`（双平台吞吐与 HBM 双轨态势图嵌入 5 组数学公式 `.hero-banner-art`、待办与决策行动中心、4 张零重复 KPI Sparkline 卡、4 大核心旅程启动台、最近实验速览与异构节点 8 卡 HBM 热力条带）。全站 60 张业务屏的页头及关键 Hero 均保留模块专属 `.page-header-art` / `.panel-math` 数学公式背景，通过方向性 `mask-image` 保障前景可读性，并在 `[hidden]` 视图/后台标签页暂停动画及支持 `prefers-reduced-motion` 静态降级。
*   **交互与下钻路径**：点击顶栏「2 告警」或行动中心告警卡 → 携带 `?filter=alert&observe=bw1100-node-02` 直达 `#nodes` 并自动打开对应节点观测抽屉；点击「A/B/N 待锁定裁决」→ 直达 `#studies` 对应记分卡；点击「最佳实践效能优化机会」→ 直达 `#best-practices` 对应方案；点击最近实验行 → 直达 `#runs` 并展开 `480px` 详情抽屉。
*   **空集群态**：总量 `= 0` 时保留精简 4 步接入条（`01 接入首台算力节点` → `02 自动发现拓扑` → `03 生成首份草稿` → `04 导出离线镜像`），顶栏为中性琥珀「待接入 · 0 节点」，主按钮直达 SSH 部署与自举命令。

## 4. M02 · 单次压测 · 原子实验工作台（`#compose`，R03 · 6 专屏）

*   **子模块清单**：`09b`（跨模块带参预填条 `.ib-handoff-bar`、实时探活与 `480px` 切换节点抽屉） · `10`（9 套场景配方与策略编排） · `09`（27 原子目录、11 维度光学图标与内嵌波形微图） · `10b`（`router_session_affinity` 会话粘性路由配置与 `remote`/`local_agent` × 四引擎能力矩阵选型专屏） · `11`（`atom-tune-dialog` 单原子调参弹窗与离线数据集校验） · `11b`（`DRAFT` 零流量复核、独占租约预检与确认启动弹窗）。

```mermaid
flowchart LR
    Node["1 选节点/服务<br/>(紧凑上下文条)"] --> Mode{"2 选场景"}
    Mode --> Recipe["9 套官方配方<br/>(含流水线预览)"]
    Mode --> Atom["27 原子目录<br/>(11 维度 + 波形微图)"]
    Recipe --> Tune["可选: 单原子调参弹窗<br/>(双轴 4K→64K 预览)"]
    Atom --> Tune
    Tune --> Gate["3 验收门禁与发压策略<br/>(SLO 标尺 + 引擎选型)"]
    Gate --> Draft["4 生成零流量 DRAFT<br/>(POST /v1/experiments/compose)"]
    Draft --> Confirm["5 确认弹窗: 租约预检<br/>If-Match + Idempotency-Key"]
    Confirm -- 200 --> Run["#runs 实时监控"]
    Confirm -- 409 --> Conflict["显示占锁实验<br/>一键跳转查看"]
```

*   **关键边界**：默认进入时仅第 1 步（存在可用节点/预填上下文）呈校验状态，未编辑确认前绝不预勾第 2–5 步；支持从 `#best-practices`、`#nodes` 或 `#runs`（克隆复跑）带参预填跳转。

## 5. M03 · A/B/N 对照实验（`#studies`，R04 · 10 专屏）

*   **子模块清单**：放宽 `340px` 左侧列表（带状态角标、搜索与方法胶囊，零截断） · **`create-study-dialog` 3 模式创建**（`新建在线压测对照 3 步向导` / `聚合历史已完成实验` / `高级 YAML / JSON`） · `study-tune-drawer` 逐阶段调优抽屉 · **主区 3 Tab**：
    1. **`轨道与实验臂`（调度与切臂门禁）**：多臂调度甘特流水线 SVG、逐臂 `Gate-0 Preflight` 预检、`live_reprobe` 免手抄签名 `gate_token` 切臂门禁弹窗、`重试 / 跳过 / 中止` 受控操作、`Waivers` 豁免申请与审批记录。
    2. **`记分卡与帕累托`**：唯一权威裁决条（严格对齐 `inferbench/domain/study.py:StudyStatus`：**`COMPLETED` 且 `selected_winner_arm_id` 非空，或进入 `PROMOTED` / `ROLLED_BACK` / `ARCHIVED` 后隐藏/禁用选胜变更按钮，消除「已锁定 vs 待判定」并存**）、帕累托前沿散点图 SVG、95% Bootstrap CI 森林图 SVG、`What-If` 权重沙盒试算抽屉、Finals / S4 晋级与两阶段幂等采纳（`seal → publish`）或崩溃可恢复回滚弹窗。
    3. **`锦标赛、事件流与审计`**：覆盖 `multi_track_tournament` 多赛道晋级对阵与初/复/决赛漏斗、Study 全生命周期状态变更事件流及零记录空态引导（对应 `16d-study-tournament-events-and-empty.html`）。
*   **补充专屏映射**：4 张向导屏（`StudyCreationStep1Arms`、`Step2Workload`、`Step2TuneDrawer`、`NewExperimentPolicyWizard`）内嵌矢量图表与同服务切换守卫条；`16b-study-aggregate-yaml-and-adopt.html` 承载 Tab 2「聚合历史已完成实验」（5 项可比性守卫）、Tab 3「高级 YAML / JSON 声明式校验」以及 Finals 6 维加权雷达图、95% CI 森林图与 `seal → publish → 异常一键回滚` 守卫；`16c-study-arm-trace-waiver-and-s4-soak.html` 承载单臂异常恢复条（`仅重试 / 跳过 / 断点续跑`）、`Waivers` 受控门禁豁免台账、`S4` 24 小时稳态浸泡门禁（HBM 零泄漏斜率与错误率双轴曲线）及 `480px` 单臂执行 Trace 五段耗时瀑布抽屉（`/arms/{arm_ref}/trace`）。

```mermaid
flowchart LR
    Create["3 模式创建<br/>向导 / 聚合 / YAML"] --> Draft["DRAFT 静态校验"]
    Draft --> Pre["PREFLIGHT 逐臂 Gate-0"]
    Pre --> Run["RUNNING 自动调度"]
    Run --> Reprobe["WAITING_GATE<br/>live_reprobe 签名切臂"]
    Reprobe --> Next["下一臂 / 豁免 Waivers"]
    Next --> Score["ANALYZING / COMPLETED<br/>记分卡 + 帕累托 + 95% CI"]
    Score --> WhatIf["What-If 沙盒试算"]
    WhatIf --> Lock["锁定胜者<br/>(selected_winner_arm_id)"]
    Lock --> Adopt["PROMOTED (seal→publish)<br/>或 ROLLED_BACK 回滚"]
    Adopt --> BP["沉淀至最佳实践标杆台账"]
```

## 6. M04 · 实验记录与运行遥测（`#runs`，R05 · 4 专屏）

*   **子模块清单**：`12`（7 列高密遥测台账、显式分组双维筛选与已完成态 `480px` 详情抽屉） · `12d`（可展开内联 4 轨曲线行、底部多选批量浮动操作条、自动诊断洞察卡与双态空页面分离专屏） · `12b`（运行中 15s 滑窗实时监控、HBM `>=95%` 熔断告警与双实验并排对比） · `12c`（失败 `ErrorEnvelope` 分层归因、一键 `max_concurrency_cap` 降载复跑、紧急中止弹窗、S0 运行环境指纹抽屉与回流最佳实践交接卡）。
*   **关键 UX 规则**：已完成静态实验**严禁**渲染「等待采样数据」空占位卡；后端统一阶段门禁聚合口径（任意未豁免阶段 `FAIL` 则总门禁必为 `FAIL`，其次 `WARN`，全通过为 `PASS`），确保总门禁与阶段计数数学一致；运行中压测达到 `85%` 显存预警、`92%` 触发严重告警、`95%` 触发自动熔断告警并提供人工紧急中止二次确认。

## 7. M05 · 算力节点全生命周期运维（`#nodes`，R06 · 5 专屏）

*   **子模块清单**：
    *   `13`（异构节点舰队总览、架构与状态双维筛选、紧凑 OTA 横幅与内嵌 8 卡 HBM/温度热力矩阵 SVG）。
    *   `13f`（3 Tab 节点接入与变更专屏：SSH 5 步部署实时进度条、24h 一次性节点注册码签发管理与批量 OTA 金丝雀确认弹窗）。
    *   `13b`（离线自举单行命令与跨架构批量 OTA 滚动编排甘特看板）。
    *   `13c`（`480px` `node-observe-dialog` 单卡 4 维矩阵、8 路 Sparkline 与宿主引擎进程指纹）。
    *   `13d`（`13d-node-s0-preflight-and-safe-delete.html`：左栏展示 `8×8` 卡间 P2P xGMI 双向带宽热力矩阵、双路 NUMA 亲和性拓扑映射与 6 项驱动/固件/NTP/ECC/运行时/MTU 检核；右栏对照 `node-delete-dialog` 的 `409` 占锁拦截 vs 空闲二次输入节点 ID 确认）。

## 8. M06 · 逻辑推理服务治理（`#services`，R07 · 2 专屏）

*   **子模块清单**：`13e`（逻辑服务台账、来源分组、`TP/PP/DP/EP` 与 `Prefill/Decode/Standalone` 角色徽标、`POST /v1/services/sync` 幂等差异同步预览、2P1D 复合网关登记弹窗与带二次确认隔离组的 `清理缓存`） · `13g`（`480px` 服务详情与探活曲线抽屉、`rediscover` 重发现增量对比与受关联 Study 引用保护的 `service-delete-dialog` 确认弹窗，提供安全归档替代路径）。
*   **空态规范**：`0` 服务时内嵌 `从拓扑同步` 与 `+ 登记服务` 按钮，避免纯文本死胡同。

## 9. M07 · 集群拓扑（`#topology`，R08 · 6 专屏）

*   **子模块清单**：顶部 6 张一致 KPI 卡（杜绝「全部新鲜」vs「老化」自相矛盾） · 工具栏（仅在图谱与容器页签显示架构筛选，切到 `变更动态` 时自动替换为事件类型/时间窗筛选） · **3 子 Tab**：
    1. **`架构流向图`**：生产统一采用「宿主机分组泳道」（`OptionB_HostSwimlane`，复用 `app-topology-swimlane.js`，按宿主机横向分道、PD/Router/TP 平滑连线、可缩放折叠）；Stitch `R08` 中的 `OptionA_RoutingSpine` 与 `OptionC_TelemetryStudio` 仅作归档设计探索，不纳入生产编码。
    2. **`节点与容器分布`**：物理机 → 容器/PID → 端口与卡槽 `GPU 0–7` 精确归属列表（消除「单卡」与多卡冲突）。
    3. **`Revision 变更动态`**：变更频次直方图 SVG + 版本前后 diff 时间线。
*   **容器 PID 映射与 Revision Diff 审计专屏（`17b-topology-containers-and-revisions.html`）**：展示切换至容器/变更页签时自动替换的专属工具栏、30 日变更频次堆叠柱线图、宿主机 → 容器 / PID → `GPU 0–7` 卡槽占用分段条与 `Rev #41 → Rev #42` 字段级红绿 Diff。
*   **多集群切换、全量刷新与老化恢复专屏（`17c-topology-cluster-tabs-refresh-and-aging.html`）**：支持按逻辑集群分组 Tab 切换、全集群并发扇出强制刷新进度反馈，以及老化节点（`aging/stale`）定向一键探测与自愈状态闭环。

## 10. M08 · 实时动态与审计导出（`#activity`，R09 · 2 专屏）

*   **子模块清单**：
    *   `15`（纯净全屏 `#activity` 实时事件流，控制面升级中心独立至 `00d`）：全中文化事件映射流（无原始未翻译占位符）、后端 `/v1/events` 心跳聚合（防止 `routes_experiments.py:46` `limit=100` 回放缓冲被心跳饥饿）叠加前端时间窗折叠、分类计数恒等、关键字搜索与 24h 事件密度直方图。
    *   `15b`（SSE 断线指数退避重连与事件游标无丢失回补、顶部会话令牌快捷切换以及脱敏 JSONL/CSV 审计日志导出专屏）。
*   **令牌切换原子清理规则（`15b`）**：执行会话令牌切换时，前端必须原子完成：① 清空全部内存实体缓存（`state.*`）；② 关闭既有 SSE `EventSource` 并凭新令牌申请 ticket 重新建连；③ 重新调用 `GET /v1/me` 刷新权限并重渲染当前视图，杜绝跨角色缓存残留。

## 11. M09 · 离线分析与不可变证据仓（`#offline`，R10 · 6 专屏）

*   **扁平化 2 级导航**（淘汰旧 4–5 级嵌套）：顶层 4 模式条（`批次只读诊断` / `导出镜像` / `导入镜像` / `双快照对比`）+ 紧凑镜像切片选择条。
*   **纯离线运行态守卫**：当控制面以 `runtime_mode === "offline"` 启动时，强制锁定本视图为入口，屏蔽全部在线写入入口并对写路由返回 `409 OFFLINE_MODE_UNSUPPORTED`。
*   **子模块清单**：
    1. **`导出镜像`**：4 张场景卡片（全集群全景 / 指定实验 / 指定 Study / 仅实时态势）+ 高级策略胶囊（时间窗/粒度/脱敏/离线节点/规格）+ 预估内容与体积构成堆叠条图 SVG + 异步进度跟踪与下载。
    2. **`导入镜像`（Upload-Once 两阶段）**：3 步安全进度条 + 虚线 `.tar.gz/.tgz` 拖拽区 + `从本机最近导出直接暂存` 列表（空态内嵌一键跳回导出）+ SHA-256 验签与去重卡（`stage → commit`） + `offline-batches-drawer` 批次管理抽屉（激活 / 删除权限校验）。
    3. **`批次只读诊断`**：统一钴蓝诊断报告（淘汰酒红/玫红），整合综合裁决、S0/S1 六门禁矩阵、500 题 8 维度雷达 SVG、正确标注 `GPU 0–3 · TP4` 的分实例组合图、增强分实例宽表（含宿主机/端口、真实 HBM/Util/KV 数值、充足列距、带描边 `展开曲线` 与 4 路 Sparkline），以及只读节点/服务/紧凑拓扑/离线 A/B/N 报告。
    4. **`双快照对比`**：修复空 `— ⇄ —` 占位，支持选择任意基准 A 与目标 B 批次，输出吞吐/TTFT/TPOT/KV/HBM 差值瀑布图 SVG、变化明细表与不可比字段明确提示。
    5. **`证据仓与摘要发布`（`handback_v2` / `inferbench.mirror.v2`）**：可视化 `quarantine/ → 验签脱敏 → vault/` 不可变修订链、S0/S1/500 题/TP4 H1–H6 分诊状态，以及 `<= 16 KiB` `tuning-evidence-publication/v2` 摘要只读预览与导出校验。
    6. **只读节点、服务与紧凑折叠拓扑专屏（`14c-offline-readonly-nodes-services-topo.html`）**：将北向网关聚合为 `×14 路由组` 并折叠余量宿主机（消除原 `3884px` 膨胀与 `单卡` 矛盾），完整填充只读节点 HBM/利用率/末态 8 卡矩阵以及含宿主机/端口的只读服务表。
    7. **批次关联实验、冻结事件流、批次治理抽屉与可比性助手专屏（`14d-offline-linked-runs-events-and-guard.html`）**：呈现只读批次 `linked-experiments` 与离线 Study 记分卡回放、折叠心跳后的冻结审计事件时间线（`/events`）、`480px` `offline-batches-drawer`（激活切片、磁盘分布环图与未提交 `stage` 暂存包一键清理），以及消除 `— ⇄ —` 的双快照「智能可比性配对助手」。
    8. **纯断网运行态与内联历史曲线下钻专屏（`14e-offline-airgapped-mode-and-series-drilldown.html`）**：展示离线分析包纯断网模式（Air-Gapped 只读隔离、全局写入口熔断保护）以及直接展开离线分实例 4 轨历史曲线与 `mirror.db` 只读验签挂载态。

## 12. M10 · 大模型推理最佳实践（`#best-practices`，R11 BW1100 8 专屏 + R12 华为 910B3 5 专屏）

详规见 [best-practices-module-design.md](best-practices-module-design.md)，端到端旅程总览见 [whole-site-ux-redesign.md](whole-site-ux-redesign.md) §4（`J2` / `J3`）。仅支持 **`海光 BW1100`（144GB DCU，R11 共 8 屏：`01`/`02`/`03a`/`03b`/`04`/`04b`/`05`/`06`）** 与 **`华为 910B3`（64GB NPU，R12 共 5 屏：`07`/`07b`/`07c`/`07d`/`08`，在 5 张合并专屏内覆盖与 BW1100 对等的 6 大核心交互闭环）** 切换；统一 6 个用户可见子标签命名：**`场景选型`** · **`适配图鉴`** · **`对比工作台`** · **`标杆研究`** · **`运维红线手册`** · **`现网实况核对`**（严禁出现内部架构术语）。其中 `04b` 承载标杆收录、多方案对比篮与纯前端自包含离线 HTML 报告导出，并通过两向闭环与主站协同：

*   **正向输出**：选型/对决方案一键经客户端构造 URL 带参预填 `#compose`（发起验真压测）或 `#studies`（生成 A/B 对照臂）。
*   **反向回流**：`#runs` / `#studies` 经门禁验证通过的线上实测成绩支持一键经服务端校验收录至对应平台标杆台账，更新现网实况差距追踪。
