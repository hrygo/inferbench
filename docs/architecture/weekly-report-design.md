# InferBench 算力平台运行与推理调优周报设计规范

本文档定义离线优先、单文件自包含 HTML5 周报的数据契约（严格对齐 `inferbench.mirror.v2`，无向后兼容）、图表选型矩阵、多臂 A/B/N 四视图联动设计、脱敏门禁与「脚本 + Skill」协作边界。

> **受众与界面文案原则**：高层决策视角（产出效率、质量门禁、稳定性归因、工程杠杆与待裁决事项）属于**内在信息架构**，**不得显化在 UI 文案中**（渲染后的 HTML 标题、标签、图例与页脚严禁出现 `CTO` 字样）。同时，所有可见正文与图表标注均通过 `scripts/weekly_report/humanize.py` 转译为自然中文，**严禁泄漏 CLI 参数、契约名、文件/列名、内部枚举、git 提交前缀或解析器自述**（均由单元测试自动守门）。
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

| 数据维度 | 图表与布局形态 | 1+1>2 复合洞察设计 |
|---|---|---|
| 跨周算力产出（`history_series`） | 通栏单列全宽（`1040px`）双轴折线 + 阴影带 + 底柱 | 严禁并排压缩；1-2-5 规整刻度；高亮最新周并标注转化率；单卡峰值与达标产出间绘制 **延迟损耗差**，右轴叠加服务拐点（请求/秒），底柱标注压测卡时；Hero KPI 卡内嵌迷你趋势线 |
| 跨周稳定性与水位（`history_series`） | 通栏单列全宽（`1040px`）压力带 + 单轴 + 子图柱状 | 统一左轴 `0%–100%`，浅红预警区与 `95%` 熔断红线，碰撞规避右侧直标，虚线对齐显存峰值与底部请求驱逐 / 回答异常 |
| 跨周研发投入与闭环（`history_series`） | 通栏单列全宽（`1040px`）堆叠柱 + 折线 + 菱形角标 | 与前两图对齐同一周次时间轴；整数规整刻度拆解四类研发投入，折线跟踪问题闭环中位耗时，顶部菱形区分全通过/含关注验收结论 |
| **多方案 A/B/N 对照（凹陷带三层工作台）** | 分段标签页 + 零抖动联动工具栏 + 三层工作台 | 顶层双栏结论横幅（左结论/右核心收益）+ 零位移联动栏（`全部方案` 重置 + 胶囊 + 固定宽度状态条）；① **全宽总表**（推荐行高亮、中文参数摘要、微条形）；② **1:1 等高双图**（`560×310` 速度延迟权衡前沿 + 六项指标综合画像）；③ **全宽多列涨跌卡片**（`1040px` 1/2/3 列方向感知发散图） |
| 调优验收（`publication/v2`） | 带箭头哑铃图 + 门禁进度条 | 中文指标名、方向箭头连接 `优化前基线 → 优化后实测`、变化幅度与质量守门/风险提示 |
| **算力供给、效率与健康（四层仪表盘）** | 4 卡态势条 + 1:1 等高双图 + 双通栏全景图 | ① 4 张关键态势卡（在线卡/总显存/版本一致度/压测达成与告警）；② `520×218` 等高双图（各品牌在线率与版本一致度 + 执行分布与异常归因）；③ 全宽 `1040px` 独享服务单卡产出与显存/KV 水位；④ 全宽 `1040px` 节点资源压力热力图（图例上移至统一标题栏） |
| 运行健康度与错误 | 比例条 + 异常条 + 失败原因归因 | 中文回答异常项（空响应/格式标签外泄/回答长度截断/首字超 2 分钟）、告警等级分布与中文失败原因归属 |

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
| `scripts/weekly_report/humanize.py` | 内部枚举、厂商/引擎、参数、错误码、风险标记、豁免项、评测套件与 PR 前缀的人话中文化转译 |
| `scripts/weekly_report/svg_charts.py` | 纯标准库内联 SVG 图表库（跨周耦合三图、A/B/N 三图、封板哑铃图、供给/实例/热力/健康图） |
| `scripts/weekly_report/html_renderer.py` | 单文件离线自包含 HTML5 渲染器（容器查询响应式、无障碍表/标签页、四视图联动 JS、折叠口径脚注与打印样式） |
| `scripts/weekly_report/collect_facts.py` | CLI 入口（支持全量采集与 `--in-facts` 二阶段渲染） |
| `tools/skills/inferbench-weekly-report/` | 独立周报撰写 Skill 与模板规范 |
| `tests/inferbench/test_weekly_report_collector.py` | 100% 离线单测（含多周趋势、高维 A/B/N、SVG XML 解析、JS 语法校验、XSS/脱敏、`CTO` 文案零泄露与真实 `MirrorExporter` 往返校验） |
