# InferBench 全站 UX/UI 分波次升级改造与验收测试方案

*   **Status:** Active (Execution Baseline)
*   **Target:** InferBench Control Plane Web UI（全部 10 个主视图 + 全局 `⌘K` 命令面板，桌面端 `>= 1280px`）
*   **Stitch Master Hub:** `12135776520754841717`（[InferBench 全站 UX/UI 设计系统与交互原型（统一总仓）](https://stitch.google.com/projects/12135776520754841717)，`66` 画布节点 / `R00–R12` / `168` 枚双色光学 SVG 图标 / `347` 幅内联矢量图表）
*   **Companion Design Specs:** [whole-site-ux-redesign.md](whole-site-ux-redesign.md) · [ui-component-specification.md](ui-component-specification.md) · [ux-interaction-and-journeys.md](ux-interaction-and-journeys.md) · [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md) · [best-practices-module-design.md](best-practices-module-design.md)

## 1. 编排原则与全局硬门禁

1. **1 波次 = 1 独立 `wt` 工作树 = 1 可独立合入 `main` 的零回归 PR**：每波次均须独立通过 L1 自动化门禁与对应 L2 桌面端实测，不跨波次遗留半成品或破坏性兼容变更。
2. **`<= 800 LOC` 模块体量红线**：受控模块及全部 `inferbench/interfaces/web_ui/app*.js` 由 [test_clean_architecture_boundaries.py](../../tests/inferbench/test_clean_architecture_boundaries.py) 自动守护。紧贴上限的文件（`app-workspace.js` `799`、`app-core.js` `798`、`app-compose.js` `798`、`app-nodes.js` `798`、`app-compose-tune.js` `792`、`app-runs.js` `788`）必须先抽离纯函数或独立子模块释放 `>= 60 LOC` 余量，再合入新能力。
3. **视觉与交互不变量**：
   - 完整保留 `.panel-math` 科学公式 SVG 背景体系，并强制补充 `[hidden]` / `document.hidden` 动画暂停及 `@media (prefers-reduced-motion: reduce)` 静态降级；
   - 严格 Cobalt-Slate 色彩体系（禁止酒红/玫红/紫/粉），仅面向桌面端 `>= 1280px`（不做小屏或移动端冗余适配），零前端构建链、零外链 `<img>`、零可见内部架构术语（`松耦合`/`桥接层`/`桥接视图`/`单向只读采集`/`理论研究库`）、零 Unicode 装饰符号（`★☆✓✔✕✖⚡`）；
   - 保留 `runtime_mode === "offline"` 登录后直落 `#offline` 隔离与两阶段人工确认门禁（`If-Match` / `Idempotency-Key` / `X-Actor`）；
   - 所有新增跨文件 JS 钩子须加 `typeof fn === "function"` 防御判断，保障 [test_web_ui_resilience.py](../../tests/inferbench/test_web_ui_resilience.py) 与 [test_blueprint_stage_labels.py](../../tests/inferbench/test_blueprint_stage_labels.py) 的隔离 Node `vm` 单测稳定通过；
   - 不落地原型归档探索项（`G→X` 双键和弦、`?` 快捷键浮层、拓扑 `OptionA`/`OptionC`、新增 `/v1/search` 或 `/v1/cluster/projection`）。
4. **打包与契约同步**：每个新增 `app-*.js` 或数据文件必须登记至 [offline_kit_builder.py](../../inferbench/adapters/packaging/offline_kit_builder.py) 的 `CONTROL_PLANE_REQUIRED_PATHS` 与 [index.html](../../inferbench/interfaces/web_ui/index.html) 依赖序脚本链；所有 REST 路由与 `tool_contract.json` 变更集中于 Wave 5 原子同步并经 [test_agent_skills_sync.py](../../tests/inferbench/test_agent_skills_sync.py) 守卫。

## 2. 六波次依赖拓扑（DAG）

```mermaid
flowchart LR
    W1["Wave 1<br/>设计底座 + 状态真源 + P0 止血<br/>R00 · R01 · J0"] --> W2["Wave 2<br/>总览/节点/服务/拓扑/动态<br/>R02 · R06–R09 · J1"]
    W1 --> W3["Wave 3<br/>压测/台账/Study 闭环<br/>R03–R05 · J2/J3/J4"]
    W1 --> W4["Wave 4<br/>集中式离线分析工作台<br/>R10 · J5"]
    W1 --> W5["Wave 5<br/>最佳实践后端 + 16 红线 + Skills<br/>7 REST == 7 Tools"]
    W3 --> W6["Wave 6<br/>最佳实践 Web UI + 全站总验收<br/>R11–R12 · L1–L4"]
    W4 --> W6
    W5 --> W6
```

Wave 1 合入 `main` 后，Wave 2 / Wave 3 / Wave 4 / Wave 5 无文件级强耦合，可串行稳步推进或按独立 worktree 并行交付；Wave 6 汇总全站验收。

## 3. 分波次实施与验收矩阵

| 波次 | 分支名（`.worktrees/`） | 对应 Stitch 行与旅程 | 核心改动范围 | 必过验收门禁 |
|---|---|---|---|---|
| **Wave 1** | `feat/ux-wave1-foundation-p0` | `R00` · `R01` · `J0` | 后端 `topology_service.py` / `inference_service_registry.py` / `control_api/service.py` / `orchestrator.py` / `events.py` 真源对齐与心跳折叠；`tokens.css` / `styles.css` 底座与 `<select>` / `.panel-math` 暂停护栏；`index.html` 补齐 `168` 枚双色光学 SVG 图标与 `⌘K` 槽位；新建 `app-command-palette.js`（内存 `⌘K` + `.ib-handoff-bar`）；修复 P0-1/P0-2/P0-3/P0-4、`app-runs.js` 术语与 `offline_kit_builder.py` 登记 | `test_wave1_ux_foundation.py` + 架构/弹性/拓扑/离线/Study 定向 pytest + `node --check` + `ruff` + L2 浏览器（冷启动零 401、0 节点琥珀胶囊、`⌘K`、暗色主题） |
| **Wave 2** | `feat/ux-wave2-fleet-topology-activity` | `R02` · `R06–R09` · `J1` | `app-observe.js`（7:5 双平台态势 + 行动中心下钻 + 零重复 KPI）；`app-nodes.js` / `app-node-cards.js` / `app-node-observe.js`（减负 `< 760 LOC`、架构筛选、8 卡热力矩阵、`480px` 抽屉、S0 8×8 P2P/NUMA）；`app-services*.js`（TP/PP/DP/EP & PD 徽标、宿主机锁跳转、`flush-cache` 二次确认隔离）；`app-topology*.js`（`Host Swimlane`、KPI/容器 PID/变更动态工具栏、多集群与老化恢复）；`app-activity.js`（中文事件映射消除 `[event] event`、前端心跳折叠、24h 密度直方图与 SSE 自愈） | `node --check` + `ruff` + `test_topology_discovery_and_graph.py` / `test_control_plane_observability.py` / `test_web_ui_resilience.py` + L2 `J1` 回环闭环 |
| **Wave 3** | `feat/ux-wave3-compose-runs-studies` | `R03–R05` · `J2/J3/J4` | 新建 `app-compose-visuals.js`（5 个纯内联 SVG 渲染器）；`app-compose-helpers.js` / `app-compose.js` / `app-compose-tune.js` / `app-blueprint.js`（单行上下文条、27 原子波形、9 配方流水线、双轴 4K→64K 预览与公共参数同步、`ic-bolt-clean` 替换 `⚡`）；新建 `app-runs-ledger.js`（7 列高密台账、4 轨内联曲线、批量条、零空占位 `480px` 抽屉、`max_concurrency_cap` 降载克隆）；原地增强 `app-studies*.js`（`340px` 左栏、Trace 瀑布抽屉、S4 浸泡回归、锦标赛漏斗、95% CI 森林图与 What-If 龙卷风图） | `node --check` + `ruff` + `test_blueprint_stage_labels.py` / `test_web_ui_resilience.py` / `test_study_workflow.py` / `test_dsh_closed_loop.py` + L2 `J2/J3/J4` 实测 |
| **Wave 4** | `feat/ux-wave4-offline-workbench` | `R10` · `J5` | 原地升级 `app-offline*.js` / `styles.css` / `index.html`：压平为 2 级导航；清零旧 `#780037` / `#9D174D` 色值统一 Cobalt-Slate；S0/S1 六门禁 + 500 题 8D 雷达 + 分实例宽表（宿主机/端口、真实值、`>=16px` 间距、描边 `展开曲线`）；折叠紧凑只读拓扑；`Upload-Once` 验签去重、双快照差值瀑布与 `.ib-compat-assistant`；纯断网 `runtime_mode="offline"` 只读锁定与 `409` 反馈 | `node --check` + `ruff` + `test_offline_mirror_unified.py` / `test_mirror_pr*.py` + 禁用色静态扫描 + L2 在线/纯离线双模式浏览器验证 |
| **Wave 5** | `feat/ux-wave5-best-practices-backend` | `#best-practices` 后端 | `domain/{best_practices,best_practices_engine,alignment_bridge}.py`（仅 BW1100 + 910B3 双平台、4 支柱 CES $\rho=0.5$ 智能、$\log_{10}$ 有效卡时成本、`tanh` 性能气泡面积平方根半径映射、2D/3D 帕累托与 `Tier D` 剥离、16 条红线规则复用 `EngineValidationRule`）；`ports/best_practices.py`；`adapters/best_practices/{catalog_loader.py,data/*.json}`；`migrations/009_best_practices.sql` + `best_practices_sqlite.py`；`application/{best_practices_catalog_service,live_alignment_bridge}.py`；`routes_best_practices.py`（7 路由 == 7 工具）；原子同步 `pyproject.toml`、`offline_kit_builder.py`、`tool_contract.json`（`109→116` / `119→126`）、Skills 与文档计数 | `test_best_practices_domain.py` / `test_live_alignment_bridge.py` / `test_best_practices_api.py` / `test_agent_skills_sync.py` / `test_clean_architecture_boundaries.py` + `python -m build --sdist --wheel` 解包校验 |
| **Wave 6** | `feat/ux-wave6-best-practices-ui-and-e2e` | `R11` · `R12` · 全站闭环 | 新建 3 个正交模块（各 `<= 650 LOC`）：`app-best-practices.js`（双平台切换、平台隔离对比篮、6 子标签、`ETag` 与纯前端 `Blob` HTML 导出）、`app-best-practices-views.js`（二维成本–智能帕累托气泡图紧凑/全景版、144GB/64GB 图鉴与脚本抽屉、8D/6D 雷达 + 蝴蝶图、标杆研究与运维红线手册）、`app-best-practices-bridge.js`（现网哑铃差距图、双环达成率、标杆收录与 `#compose`/`#studies` URL 构造）；接入 `index.html`、`app-workspace.js`、`styles.css` | 全量 `node --check` + `ruff` + `pytest -q` + `bash -n` + 打包构建 + 静态红线审计（0 禁色/0 禁词/0 装饰符/0 越界 LOC/脱敏）+ L2 双视口(`1280×800`/`1440×900`)×双主题×双运行态 `J0–J5` 全回归 + L3 离线包解包复核 |

## 4. 回退与异常处置策略

- **单波次独立回退**：每波次保持独立 PR 与向后兼容字段（只追加不破坏旧字段），任一波次线上异常可直接 `git revert` 对应合并提交，不牵连其他波次。
- **数据迁移安全**：Wave 5 `009_best_practices.sql` 仅创建独立增量表 `bp_benchmark_links`（不修改既有表结构），只读目录、推荐与现网核对能力在零写入下即可完整运行。
- **敏感信息与临时资源**：所有本地 L2 回环验收使用临时数据目录与临时令牌，严禁进入仓库、日志或交付物；验收结束后立即停进程并用 `trash` 清理临时目录。
