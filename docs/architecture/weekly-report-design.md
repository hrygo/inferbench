# InferBench 算力平台运行与推理调优周报设计规范

本文档定义离线优先、单文件自包含 HTML5 周报的数据契约（严格对齐 `inferbench.mirror.v2`，无向后兼容）、图表选型矩阵、多臂 A/B/N 四视图联动设计、脱敏门禁与「脚本 + Skill」协作边界。

> **受众与界面文案原则**：高层决策视角（产出效率、质量门禁、稳定性归因、工程杠杆与待裁决事项）属于**内在信息架构**，**不得显化在 UI 文案中**（渲染后的 HTML 标题、标签、图例与页脚严禁出现 `CTO` 字样，由单元测试自动守门）。
>
> **与运行时 11 个内置 Skills 的边界**：周报能力存放于独立目录 `scripts/weekly_report/` 与 `tools/skills/inferbench-weekly-report/`，**不进入** `.agents/skills/`、Control Plane 安装包 allowlist 或 `tool_contract.json`。

## 1. 离线优先数据架构

```mermaid
flowchart LR
    Mirror["统一离线镜像 (.tar.gz)<br/>inferbench.mirror.v2"] --> Collector["scripts/weekly_report/<br/>collect_facts.py (只读 / 纯 stdlib)"]
    Pub["证据仓摘要 (.json)<br/>tuning-evidence-publication/v2"] --> Collector
    History["多周历史 facts.json<br/>(--history-facts)"] -.趋势与 WoW.-> Collector
    GH["GitHub 活动<br/>PR / Issue / Release"] --> Collector
    LocalCP["可选: 本机 Control Plane v2.0<br/>只读 API + /v1/mirrors/*"] -.显式开启.-> Collector
    Narrative["可选: narrative.json<br/>(核心判断/机理/下周计划/待拍板)"] -.二阶段渲染.-> Collector
    Collector --> Facts["facts.json<br/>(inferbench.weekly_facts.v2)"]
    Facts --> Charts["svg_charts.py + html_renderer.py<br/>(内联 SVG / 零外部资源)"]
    Charts --> Report["单文件自包含 report.html<br/>(响应式 / 可打印 PDF / 交互联动)"]
```

## 2. 数据模型 × 最佳图表选型矩阵

每类数据模型匹配最能揭示因果与权衡的图表形式，并避免零散柱状图堆砌：

| 数据维度 | 图表形态 | 1+1>2 复合洞察设计 |
|---|---|---|
| 跨周算力产出（`history_series`） | 双轴折线 + 阴影带 + 底柱 + 迷你趋势线 | 1-2-5 规整刻度；高亮最新周并标注 Goodput 转化率；独占单卡峰值与 Goodput 间绘制 **SLO 损耗带**，右轴叠加 SLO 拐点速率（rps），底柱标注压测卡时；Hero KPI 卡内嵌迷你趋势线 |
| 跨周稳定性与水位（`history_series`） | 压力带 + 单轴 + 子图柱状 | 统一左轴 `0%–100%`（无重复双轴），浅红预警区与 `95%` 熔断红线，碰撞规避右侧直标，垂直虚线将 HBM 峰值与底部 `retracted` / 质量异常对齐 |
| 跨周工程杠杆（`history_series`） | 堆叠柱 + 折线 + 菱形角标 | 整数规整刻度拆解四类 PR 杠杆投入，折线跟踪 `Issue → PR` 闭环中位周期，顶部菱形按 `PASS`/`WARN` 区分封板产出 |
| **多臂 A/B/N 对照（凹陷带四视图工作台）** | ARIA 标签页 + 胶囊栏 + 锁定详情条 + 2×2 面板 | ① **五维帕累托前沿**（Control 十字象限标注左上「双赢区」、HBM 气泡图例、`c*` 分流阈值、标签防重叠）；② **六维平行坐标**（白色描边光晕防止交叉粘连、质量 `90%` 参考刻度）；③ **方向感知发散图**（`↓优` 显式提示、以 Control 为 `0%`）；④ **门禁/质量/可比性/豁免矩阵表**（含微条形、百分比变化与 `cli_summary` 参数摘要）；统一胶囊栏与底部锁定条联动四视图 |
| 证据仓封板（`publication/v2`） | 带箭头哑铃图 + 门禁进度条 | 中文指标名、方向箭头连接 `baseline → candidate`、变化百分比与 `intel_500`/`parity_kl` 门禁 |
| 异构供给与实例效率 | 在线/离线堆叠条 + 分组条/子弹图 + 热力矩阵 | 按厂商拆解在线与离线卡损耗（`by_vendor`）及 Agent 版本漂移提示；仅 `exclusive` 实例吞吐/Goodput + 转化率 + HBM/KV 子弹刻度；节点压力矩阵含图例与缓存命中列 |
| 运行健康度与错误 | 比例条 + 异常条 + ErrorEnvelope 汇总 | 中文质量异常项（空响应/标签泄露/长度截断/首字>120s）、告警等级分布与 Top `layer:code` 错误归因 |

## 3. 输入契约与安全不变量（无向后兼容）

1. **严格 `inferbench.mirror.v2`**：缺失 `header.json`/`manifest.json` 或 `schema_version != "inferbench.mirror.v2"` 直接报错拒绝；默认强制校验 `header_sha256`、`manifest.files` 与逐文件 SHA-256；不支持 `--export-tar`、`--previous-facts` 或 `--out-skeleton`。
2. **多周历史严格校验**：`--history-facts` 仅接受 `inferbench.weekly_facts.v2` JSON 文件或目录，按 `week_code` 去重升序拼接，自动以紧邻上一周计算 `delta_vs_previous`。
3. **口径不变量**：分实例单卡指标仅统计 `card_ownership == "exclusive"`；Run 级优先 `service_allocated` 并标注 `card_basis`；`slo_knee_search` 严格读取 `knee_request_rate_rps` / `max_goodput_rps`（仅 `bracketed`）；缺失值严格保持 `null`（HTML 显示 `—`）。
4. **单文件离线自包含与交互**：HTML 不引用任何外部 CDN、字体、样式表或脚本；全部 SVG 内联并通过 XML 严格解析（整数 `viewBox` + 规整刻度 + `data-tip` 浮动提示）；无裸 Python 字典字符串；所有文本与属性执行 `html.escape(..., quote=True)`，无内联 `onclick` 事件；支持 Scroll-Spy 导航、`narrative.json` 结构化判断/待拍板卡片与打印分页。
5. **归档安全与 Fail-Closed 脱敏**：拒绝软/硬链、设备/FIFO、越界路径、NUL 与重复条目；条目 `<= 10_000`、单 JSON/CSV `<= 32 MiB`、解压 `<= 2 GiB`、压缩比 `<= 100x`；`facts.json` 与 `narrative.json` 写出前均执行 `scan_for_leaks()`，命中即退出码 `2`。

## 4. 模块结构

| 文件 | 职责 |
|---|---|
| `scripts/weekly_report/__init__.py` | 契约常量（`inferbench.weekly_facts.v2`、`inferbench.mirror.v2`、`tuning-evidence-publication/v2`、`16 KiB`） |
| `scripts/weekly_report/redaction.py` | 凭据/IP/URL 脱敏、Fail-Closed 泄漏扫描、本地路径探测、ISO 周窗口与安全数值解析 |
| `scripts/weekly_report/archive_parser.py` | 严格 `inferbench.mirror.v2` 四域解析（含 per-instance、per-node rollup 与高维 `study_bundle.json` 关联指标/帕累托/差值计算） |
| `scripts/weekly_report/sources.py` | `publication/v2` 校验、GitHub camelCase 分类与闭环统计、多周 `history_series` 加载、可选本机 v2 控制面只读采集 |
| `scripts/weekly_report/svg_charts.py` | 纯标准库内联 SVG 图表库（跨周耦合三图、A/B/N 三图、封板哑铃图、供给/实例/热力/健康图） |
| `scripts/weekly_report/html_renderer.py` | 单文件离线自包含 HTML5 渲染器（容器查询响应式、无障碍表/标签页、四视图联动 JS、打印样式） |
| `scripts/weekly_report/collect_facts.py` | CLI 入口（支持全量采集与 `--in-facts` 二阶段渲染） |
| `tools/skills/inferbench-weekly-report/` | 独立周报撰写 Skill 与模板规范 |
| `tests/inferbench/test_weekly_report_collector.py` | 100% 离线单测（含多周趋势、高维 A/B/N、SVG XML 解析、JS 语法校验、XSS/脱敏、`CTO` 文案零泄露与真实 `MirrorExporter` 往返校验） |
