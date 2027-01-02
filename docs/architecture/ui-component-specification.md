# InferBench 全站 UI 组件、双色光学图标与内联矢量图表规范

*   **Status:** Proposed (v4.1)
*   **Date:** 2027-01-02
*   **Scope:** InferBench Control Plane Web UI（全部 10 个功能模块 + 认证接入 + 弹层/抽屉/弹窗 + 桌面端 `>= 1280px`）
*   **Stitch Master Hub:** `12135776520754841717`（[InferBench 全站 UX/UI 设计系统与交互原型（统一总仓）](https://stitch.google.com/projects/12135776520754841717)，**66 画布节点（13 行严格模块矩阵）+ 5 个公共基础文件** `styles/tokens.css` · `styles/components.css` · `tailwind.config.js` · `components/ui-components.html` · `components/icon-system.html`，合计 **71 文件**）
*   **Companion Specs:** [whole-site-ux-redesign.md](whole-site-ux-redesign.md)（含 §1.5 核心术语 SSOT 与 §5 权威 Stitch 索引） · [ux-interaction-and-journeys.md](ux-interaction-and-journeys.md) · [best-practices-module-design.md](best-practices-module-design.md) · [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md)
*   **CSS Baseline:** [tokens.css](../../inferbench/interfaces/web_ui/tokens.css) (`479 LOC`) · [styles.css](../../inferbench/interfaces/web_ui/styles.css)

## 1. 三层公共设计令牌架构（Production SSOT 与 Stitch 映射）

**唯一生产运行时真源**：生产 Web UI 严格以 [inferbench/interfaces/web_ui/tokens.css](../../inferbench/interfaces/web_ui/tokens.css)（`479 LOC`）为唯一设计令牌真源，已原生包含三层变量体系与完整暗色主题覆盖（`html[data-theme="dark"]`，L350–479）：

*   **Tier 1 原始阶梯（`--p-*`）**：不可变中性 Slate、品牌 Navy/Cobalt、Cyan、路由辅助 Indigo、状态 Emerald/Amber/Red 与终端暗色阶梯。
*   **Tier 2 语义、双平台与图表令牌（`--surface-*` / `--ink-*` / `--accent*` / `--border-*` / `--z-*`）**：覆盖表面层、边框层、三级墨色（对比度 `> 15:1` / `> 8.8:1` / `> 6.1:1`）、双平台主色（海光 BW1100 `--accent: #2563EB`、华为 910B3 `--cyan: #0284C7`）、图表辅助色与 `html[data-theme="dark"]` 完整暗色覆盖。
*   **Tier 3 组件几何令牌**：`--sidebar-w: 236px`、`--topbar-h: 56px`、`--container-max: 1380px`、`--control-h-xs: 28px`、`--control-h-sm: 32px`、`--control-h-md: 36px`、`--control-h-lg: 42px`、`--input-h: 38px`、`--icon-stroke: 1.75`。
*   **Stitch 原型映射层说明**：Stitch 总仓中的 `styles/tokens.css`（`--ib-p-*` / `--ib-*`）与 `tailwind.config.js` **仅存在于静态原型画板工程内**（配套展板 `ds-00-design-tokens-architecture.html`），各令牌与生产 `tokens.css` 呈 1:1 语义映射；生产构建**不引入**重复 `--ib-*` 令牌表或 Tailwind 运行时。

### 1.1 核心色板与语义角色

| 类别 | 生产令牌名 | 色值（Light） | 语义与使用边界 |
|---|---|---|---|
| **表面层** | `--surface-canvas` | `#F4F8FC` | 主工作区画布背景（低眩光工程蓝灰） |
| **表面层** | `--surface-sidebar` | `#EEF4FB` | 固定 `236px` 左侧导航栏背景 |
| **表面层** | `--surface-card` | `#FFFFFF` | 卡片、抽屉、弹窗与表格主承载面 |
| **表面层** | `--surface-subtle` | `#F8FAFC` | 表头、嵌入式摘要槽、禁用态容器底色 |
| **表面层** | `--surface-hover` | `#E5EDF6` | 列表行悬停、幽灵按钮激活反馈面 |
| **边框层** | `--border-subtle` | `rgba(215, 227, 240, 0.72)` | 内部行分隔线、表格水平线 |
| **边框层** | `--border-default` | `#D7E3F0` | 标准卡片、输入框、次级按钮描边 |
| **边框层** | `--border-strong` | `#CBD5E1` | 悬停描边、分割竖线、强边界容器 |
| **墨色层** | `--ink-primary` | `#0B1F3A` | 标题、KPI 大数字、主表格文本（对比度 `>= 12:1`） |
| **墨色层** | `--ink-secondary` | `#334B69` | 正文、表单标签、次级数据值 |
| **墨色层** | `--ink-tertiary` | `#4E607A` | 辅助说明、时间戳、表头单位、占位文案 |
| **主品牌 / 平台 A** | `--accent` / `--accent-hover` | `#2563EB` / `#1D4ED8` | 全站主操作按钮、激活导航、**海光 BW1100（144GB DCU）** 曲线与徽标 |
| **主品牌柔底** | `--accent-soft` / `--accent-border` | `rgba(37,99,235,0.08)` / `0.26` | 选中行、活跃模式胶囊、BW1100 标牌底色 |
| **次强调 / 平台 B** | `--cyan` / `--cyan-text` | `#0284C7` / `#0369A1` | **华为 910B3（64GB NPU）** 曲线与徽标、对比基准线、Prefill 角色 |
| **工程辅助** | `--indigo` / `--indigo-soft` | `#4F46E5` / `rgba(79,70,229,0.10)` | 拓扑路由器/调度节点辅助编码（严禁大面积用作营销底色） |
| **语义 · 通过/在线** | `--success-solid` / `--success` / `--success-soft` | `#059669` / `#047857` / `#ECFDF5` | 健康在线、门禁 PASS、校验通过、基准改善 |
| **语义 · 警告/待办** | `--warn-solid` / `--warn` / `--warn-soft` | `#D97706` / `#9A4209` / `#FFFBEB` | 门禁 WARN、85%–91% 显存预警、待确认、时钟偏差注意 |
| **语义 · 危险/熔断** | `--danger-solid` / `--danger` / `--danger-soft` | `#DC2626` / `#B91C1C` / `#FEF2F2` | 门禁 FAIL、`>= 92%` HBM 严重告警 / `>= 95%` 熔断、离线、清理缓存/删除等高危操作 |
| **代码终端** | `--surface-terminal` / `--surface-terminal-head` / `--ink-terminal-code` | `#0B1220` / `#111827` / `#E2E8F0` | 启动脚本、自举命令、YAML 规格与脱敏日志 |

**严格禁色表（Do Not Use）**：严禁出现酒红/玫红（`#780037`、`#9D174D`、`#831843`、`#BE185D`）、洋红/粉红（`#DB2777`、`#EC4899`）及紫罗兰营销渐变（`#7C3AED`、`#8B5CF6`、`#9333EA`、`#A855F7`、`#6D28D9`）。
*   **既有变量废弃声明**：生产 `inferbench/interfaces/web_ui/tokens.css`（L225–228、L399–402）中遗留的 `--violet` / `--violet-soft` / `--violet-border` / `--violet-text` 标记为 **Deprecated**，所有新建与重构视图严禁引用，待既有 `styles.css` 残留引用迁移至 `--indigo` 或 `--cyan` 后移除。

### 1.2 字体、字阶、圆角、阴影与间距

*   **字体栈**：正文采用系统无衬线 CJK 栈（`--font-sans`）；ID、端口、延迟、吞吐、百分比与代码强制使用等宽栈（`--font-mono`）并启用 **`font-variant-numeric: tabular-nums`**，防止数字跳动与列宽漂移。
*   **字阶规范**：

| 层级 | 字号 / 行高 | 字重 | 用途 |
|---|---|---|---|
| `Display / KPI-XL` | `28px / 34px` | `700` | 单卡主 KPI、环形仪表中心值（必带 `tabular-nums`） |
| `Page H1` | `22px / 28px` | `700` | 主视图唯一页标题 |
| `Section H2` | `16px / 22px` | `600` | 模块卡片标题、抽屉标题、弹窗标题 |
| `Card H3` | `14px / 20px` | `600` | 列表主项、子卡片标题、表头分组 |
| `Body` | `13px / 20px` | `400–500` | 表单标签、表格正文、操作文案 |
| `Compact / Table` | `12px / 18px` | `400–600` | 高密度表格单元格、徽标、次级按钮、筛选胶囊 |
| `Micro / Chart Tick` | `11px / 14px` | `500` | SVG 图表刻度、卡槽 `#0–#7` 标注、角标、快捷键提示 |

*   **圆角阶梯**：`6px`（小徽标/卡槽/代码行）、`8px`（按钮/输入框/下拉/筛选片）、`10px–12px`（标准卡片/表格容器）、`14px`（大面板/弹窗/抽屉内嵌卡）、`999px`（状态胶囊/角标/开关）。
*   **间距网格**：严格基于 `4px` 倍数（`4 / 8 / 12 / 16 / 20 / 24 / 32px`）；卡片内边距统一 `16px–20px`，卡片间距 `16px`，模块大区间距 `20px–24px`。
*   **阴影层级**：对齐生产 `tokens.css` 阴影变量（`elevation-0` 扁平 `1px solid var(--border-default)`、`--shadow-xs` / `--shadow-sm` 标准卡片、`--shadow-md` 下拉菜单/Popover/浮动批量操作条、`--shadow-lg` 右侧滑出抽屉/`⌘K` 命令面板/模态确认弹窗，配合 `--surface-backdrop` 半透明遮罩）。

## 2. 布局网格、壳层与层级体系

*   **桌面视口边界**：最小支持 `1280px` 逻辑宽度（设计稿基准 `1440px`），**不设计移动端或 `< 1280px` 冗余响应式布局**。
*   **固定壳层结构**：
    *   左侧固定导航栏：`--sidebar-w: 236px`，背景 `--surface-sidebar`（`#EEF4FB`），右边框 `1px solid var(--border-default)`，包含品牌徽标（`32×32` `ic-brand`）+ 4 大分组 10 个路由入口 + 实时角标 + 底部版本与角色标识。
    *   顶部固定全局栏：`--topbar-h: 56px`，背景 `--surface-topbar`，左为动态面包屑，中为 `⌘K` 全局命令搜索触发条（`width: 280px–360px`），右为**语义准确的集群健康胶囊** + 快捷新建入口 + 用户身份徽标。
    *   主工作区：`calc(100% - 236px)`，内边距 `20px 24px 28px`，标准内容区对齐 `--container-max: 1380px`（宽表与拓扑泳道视图可通过修饰类扩展至最高 `1600px`），12 列弹性栅格（`gap: 16px`）。
*   **标准浮层宽度**：
    *   轻量详情抽屉（实验记录详情、节点实时观测、脚本预览、拓扑实体检查器）：**`480px`**。
    *   复杂参数/沙盒抽屉（A/B/N What-If 试算、逐阶段参数调优、批次历史管理）：**`640px`**。
    *   多栏工作台弹窗（单原子阶段调参、Study 3 步创建、控制面原地升级中心、用户令牌管理）：**`880px–960px`**。
    *   两阶段确认与危险删除弹窗：**`520px`**。
*   **Z-Index 阶梯（与生产 `tokens.css` 对齐）**：`base = 0` → `--z-sticky = 10` → `popover/dropdown = 60` → `--z-topbar / sidebar = 80` → `drawer-scrim/drawer = 110` → `modal-scrim/modal = 130` → `command-palette = 145` → `--z-toast = 160` → `--z-skip = 200`。

## 3. 29 类公共 UI 组件规范（`styles/components.css` + `components/ui-components.html`）

> 29 类公共组件维护于 Stitch 总仓 `styles/components.css` 与 `components/ui-components.html`（含 `#tpl-ib-math-formula-backdrop`），并在 `ds-01-ui-component-kit.html` 及 `ds-01b-overlays-states-and-patterns.html` 展板呈现。下文 §3.1–§3.2 提供核心交互控件的完整状态矩阵与 Do/Don't 约束，§3.3–§3.6 提供数据展示、浮层、领域复合组件及科学公式背景的结构与工程守卫规范。

### 3.1 导航与全局框架（组件 01–04）

| 组件 | 核心结构与尺寸 | 变体 / 状态矩阵 | Do / Don't |
|---|---|---|---|
| **01. App Shell 侧边栏** | `236px` 固定；品牌区 `56px` + 4 分组（`总览` / `实验评测` / `算力资源` / `分析与知识`）+ 10 项（项高 `36px`，圆角 `8px`）+ 底部角色卡 | `default` / `hover (#E5EDF6)` / `active (cobalt soft + 左侧 3px 竖条 + .ic-duotone 0.22)` / `badge-alert (warn/danger 数字角标)` / `disabled (权限不足前置锁标)` | **Do** 统一 `总览` 使用 `#overview`；**Don't** 把 `总览` 链接退化为 `/` |
| **02. 全局顶栏健康胶囊** | `height: 30px`，圆角 `999px`，`6px` 呼吸圆点 + 文案 + 下钻箭头 | `empty`（中性灰/琥珀：`待接入 · 0 节点`）/ `healthy`（翠绿：`在线 · 8/8 节点`）/ `warn`（琥珀：`在线 · 8/8 节点 · 2 告警`）/ `degraded`（绯红：`离线 1 / 告警 2`）/ `disconnected`（绯红：`控制面离线`） | **Do** 整胶囊可点击跳转至排查视图；**Don't** 在 0 节点时显示绿色「在线」 |
| **03. `⌘K` 全局命令面板** | `640px` 居中悬浮 modal，顶部搜索框 + 4 分组结果（页面导航 / 实体直达 / 快捷动作 / 最近访问）+ 底部键盘提示 | `empty`（展示常用动作与最近访问）/ `typing`（高亮匹配词）/ `no-result`（引导检查拼写或切换筛选）/ `keyboard-nav`（`↑/↓` 切换、`Enter` 跳转、`Esc` 关闭） | **Do** 基于客户端已加载导航与内存实体索引实时过滤（无额外后端 `/v1/search` 请求）；**Don't** 吞掉输入框内 `Esc` 关闭行为 |
| **04. 面包屑与页头动作条** | 顶栏 `13px` 二级面包屑 + 主区页头（`H1` + 简明副标 + 右侧 1 主操作 + 最多 2 次操作） | `standard` / `with-platform-switcher`（仅最佳实践限定 BW1100/910B3）/ `with-view-toggle`（算力资源） | **Do** 每页最多 1 个实心 cobalt Primary 按钮；**Don't** 在 3 列网格卡片内铺满 7 个亮蓝 Primary |

### 3.2 操作、切换与筛选控件（组件 05–09）

| 组件 | 尺寸与变体 | 全状态矩阵 | Do / Don't |
|---|---|---|---|
| **05. 按钮（Button）** | `xs (28px)` / `sm (32px)` / `md (36px, --control-h-md)` / `lg (42px)`；4 变体：`Primary`（钴蓝实心）、`Secondary`（白底 `#D7E3F0` 描边）、`Ghost`（透明悬停 `#E5EDF6`）、`Danger`（绯红描边，二次确认弹窗内才用实心绯红） | `default` / `hover` / `active (scale 0.98)` / `focus-visible (2px cobalt ring + 2px offset)` / `loading (内嵌旋转圆环 + 禁用双击)` / `disabled (opacity 0.45 + 原因 tooltip)` | **Do** 常规动作与高危动作（`清理缓存`/`删除`/`中止`）之间用 `1px` 竖线隔离，`归档` 必须有描边；**Don't** 把 `清理缓存` 与 `编辑` 紧挨无隔离 |
| **06. 分段控制器 / 视图切换器** | 容器 `#EEF4FB` 圆角 `9px` 内边距 `3px`，选中项白底带 `--shadow-xs` 投影，高 `32px` | `default` / `hover` / `active` / `disabled`；支持带计数角标如 `算力节点 (8)` | **Do** 跨视图切换（如节点/服务/拓扑）保持视觉锚点连续；**Don't** 超过 5 项仍塞进同一分段条 |
| **07. 二级导航 Tab（≤ 2 级上限）** | 下划线式（`border-bottom: 2px #2563EB`）或紧凑胶囊式，高 `36px`，支持左配 `16px` 双色图标 | `default` / `hover` / `active` / `disabled` / `count-badge` | **Do** 严控全站嵌套层级 `<= 2` 级（如离线分析压平为顶层 4 模式 + 切片上下文）；**Don't** 出现 4–5 级嵌套子 Tab |
| **08. 双维度筛选栏** | 水平工具栏高 `40px`，**显式分组前缀标签**（`状态：` / `来源：` / `架构：`）+ 维度间 `1px × 18px` 竖线 `#CBD5E1` 分隔 | `unselected`（中性）/ `selected`（钴蓝柔底 + `#2563EB` 描边 + 计数角标）/ `reset`（存在激活项时显示「重置筛选」） | **Do** 保证两维度激活样式可区分（如主维度钴蓝、次维度石板深蓝）；**Don't** 将状态与来源胶囊无分隔紧排混用同色 |
| **09. 表单控件（Input / Select / Switch / Slider）** | 控件高 `36px`（`--control-h-md`，紧凑 `32px` `--control-h-sm`，独立输入框 `--input-h: 38px`），圆角 `8px`，描边 `#D7E3F0`；**所有原生 `<select>` 强制 `height:36px; line-height:36px; padding:0 32px 0 12px; appearance:none;` 配绝对垂直居中 `ic-arrow-down`** | `default` / `hover` / `focus (2px cobalt ring)` / `invalid (danger border + 底部明确中文报错)` / `readonly` / `disabled`；滑块附带绿/琥珀/绯红阈值色带 | **Do** 搜索框宽度预留完整占位文案（`min-width: 240px–300px`），不截断 placeholder；**Don't** 出现文字贴顶 `<select>` |

### 3.3 语义徽标、指标卡与数据呈现（组件 10–14）

| 组件 | 核心规范 | 关键规则 |
|---|---|---|
| **10. 状态与实体徽标族** | 圆角 `999px` 或 `6px`，高 `20px–22px`，内边距 `0 8px`，`11px–12px` 字重 `600` | 四大独立族系：**① 生命周期**（实验：`草稿` 灰 / `待确认` 琥珀 / `运行中` 钴蓝脉冲 / `已完成` 翠绿 / `失败` 绯红；Study 严格对齐 `inferbench/domain/study.py:StudyStatus`：`DRAFT` 草稿 / `PREFLIGHT` 预检中 / `RUNNING` 运行中 / `WAITING_GATE` 待门禁确认 / `ANALYZING` 分析中 / `COMPLETED` 已完成（含 `selected_winner_arm_id` 胜者锁定徽标）/ `PROMOTED` 已采纳 / `ROLLED_BACK` 已回滚 / `FAILED` 失败 / `ABORTED` 已中止 / `ARCHIVED` 已归档）；**② 硬件平台**（`海光 BW1100 · 144G` 钴蓝 / `华为 910B3 · 64G` 青蓝）；**③ 并行与角色**（`TP4`/`PP1`/`DP2`/`EP8` 等宽胶囊、`Prefill` 青蓝 / `Decode` 靛蓝 / `Standalone` 石板灰）；**④ 门禁裁决**（`PASS` 翠绿 / `WARN` 琥珀 / `FAIL` 绯红 / `UNVERIFIABLE` 中性灰）。 |
| **11. 零重复 KPI Sparkline 卡** | 最小高 `104px`，内边距 `16px`，上行标题 + 图标，中行 `24px–28px` `tabular-nums` 主值 + 涨跌趋势胶囊，下行内嵌 `height: 28px` SVG 折线微图（带柔和渐变底面） | **关键禁令**：不与顶栏健康胶囊重复展示相同数字（如已有 `8/8` 在线则 KPI 改展示 `Goodput` / `门禁通过率`）；**数值为 `0` 的待办/告警禁止使用橙色或红色强调边框**，回归中性灰静默态。 |
| **12. 高密度遥测数据表** | 表头高 `38px`（`#F8FAFC` 背景，带物理单位 `(tok/s)`/`(ms)`/`(%)`），数据行高 `48px–54px`（可点击选中高亮柔蓝），数值列右对齐且与相邻状态点保持 **`>= 16px` 间隙** | 支持复选框多选联动**底部/顶部批量浮动操作条**（发起对比 / 导出镜像 / 清除）；每行操作按钮统一带描边（`展开曲线` / `详情`）；**同名模型必须带宿主机与端口列区分**；静态已完成项与实时项均以实际数据或清晰原因显示，**严禁渲染空列全 `—`**。 |
| **13. 可展开内联曲线行** | 点击带描边 `展开曲线` 按钮后在当前行下方插入 `#F8FAFC` 凹槽面板，内含 **4 路等宽微型 Sparkline SVG**（吞吐 / TTFT / TPOT / KV Cache），顶部注明统计窗口与均值/峰值口径 | 同时仅高亮展开聚焦行，收起时平滑还原，避免表格无限拉长；无波动平线显示单一值（如 `稳定 13.0%`），严禁 `13% ... 13%`。 |
| **14. 代码 / 命令终端卡** | `#0B1220` 背景、`#111827` 顶栏（语言标签 + 安全提示 + 一键复制按钮带成功矢量勾反馈）、`#E2E8F0` 等宽正文、行号与语法轻着色 | 所有令牌/密钥参数必须以 `<YOUR_PERSONAL_TOKEN>` 等占位符脱敏呈现；复制后按钮反馈 `已复制` 持续 `1.8s`。 |

### 3.4 浮层、引导、反馈与异常态（组件 15–20）

| 组件 | 规范要点 |
|---|---|
| **15. 右侧滑出抽屉（Drawer）** | 宽度 `480px`（详情/实时观测）或 `640px`（调优/沙盒），固定头（标题 + 状态徽标 + `Esc` 关闭）+ 独立滚动体 + 固定底操作栏。**严格禁止**在多列卡片网格内部直接展开长内容撕裂同排高度。 |
| **16. 两阶段安全确认弹窗（Confirm Modal）** | 用于压测启动（`DRAFT → confirm`）、Study 切臂/采纳、控制面升级、节点/服务删除。必须含：① 影响对象与只读预检事实摘要表（`If-Match` / 租约锁 / 在途影响）；② 风险等级色条；③ 不可逆操作需显式确认或二次输入实体名；④ 取消与确认主按钮（带幂等防双击 loading）。 |
| **17. 真实校验驱动的 Journey Stepper** | 用于 `#compose`（5 步）、Study 创建（3 步）、离线导入（3 步）、升级看门狗（5 阶段）。仅在步骤实际校验通过时显示 `ic-verify` 翠绿态，当前步钴蓝描边高光，未到达步中性灰。**严禁进入页面即默认预勾完成**。 |
| **18. 全局横幅与 Toast** | **横幅**（贴主区顶部，高 `40px–44px`）：Agent OTA 金丝雀提醒（钴蓝柔底）、时钟漂移/老化警示（琥珀柔底）、离线快照只读隔离提示（青蓝柔底，仅使用面向工程师的业务表述）。**Toast**：右下角悬浮，自动消失 `3.5s`（错误态常驻至手动关闭），单屏最多叠 `3` 条。 |
| **19. 双态空页面（Empty State）** | 严格区分 **① 首次空库引导态**（总量 `= 0`：配双色光学图标、价值说明、1–2 个直达主 CTA 如 `SSH 一键部署` / `离线自举命令`，**禁止**写「无符合筛选条件」）与 **② 筛选无结果态**（总量 `> 0` 且命中 `= 0`：明确提示当前筛选词并提供一键 `清空筛选` 按钮）。 |
| **20. 骨架屏与 `ErrorEnvelope` 错误态** | 首屏异步加载使用与目标布局等高的脉冲灰骨架（禁止空白闪烁或「10 张等待采样数据空卡」占屏）；请求失败渲染结构化 `ErrorEnvelope` 卡（中文原因标题 + 错误域分类 + 可读建议动作 + 可折叠脱敏诊断 ID + 重试/查看日志按钮）。**冷启动未登录前严禁触发受保护预请求导致 401 误报**。 |

### 3.5 领域复合组件（组件 21–28）

| 组件 | 组成与适用模块 |
|---|---|
| **21. 8 卡 HBM/温度热力矩阵槽** | 单卡内嵌 `8` 个 `#0–#7` 圆角槽位（BW1100 `144GB` / 910B3 `64GB`），严格对齐生产 `IB_THRESHOLDS`（`app-node-observe-alerts.js:5-7`）与 `inferbench/domain/memory_policy.py` 动态归因口径：**`< 85%` 正常（钴蓝） / `85%–91%` 预警（琥珀 `hbmWarn: 85`） / `>= 92%` 严重告警（绯红 `hbmCritical: 92`，`>= 95%` 触发熔断）**，并同步编码核心温度；悬停查看单卡功耗/利用率/绑定服务端口。 |
| **22. 紧凑上下文选择条** | 用于 `#compose` 首屏（替代 `300px` 节点网格）：单行展示目标节点、在线与锁状态、模型名、端点、探测按钮（`ic-radar`）与 `切换节点` 抽屉触发器，将首屏主可视区留给原子/配方编排。 |
| **23. 锁与权限守卫条** | 用于租约冲突（`409`）、Study 胜者已锁定或终端态（`COMPLETED` + `selected_winner_arm_id` / `PROMOTED` / `ROLLED_BACK` / `ARCHIVED`）以及普通用户面对管理员写操作时的前置只读提示条：说明锁定/越权原因与可行替代路径（如只读核查或复制待办给管理员），**禁用按钮同时提供悬浮说明**。 |
| **24. 批量浮动操作条（`.ib-bulk-bar`）** | 勾选表格 `>= 1` 行后从工具栏下方或底部滑出，显示 `已选 N 项` + 快捷动作（`发起对比`、`导出离线镜像`、`清除选择`），保持单行高 `44px`、`--shadow-md` 阴影。 |
| **25. 跨模块带参预填与交接条（`.ib-handoff-bar`）** | 用于 `J1–J5` 全站跨模块接收屏（`#overview` 告警下钻 → `#nodes` 观测 `13c`、`#topology` 同步 → `#services` `13e`、`#best-practices` 选型 → `#compose` `09b`、`#compose` 确认 → `#runs` 监控 `12b`、`#runs` 熔断降载 → `#compose` `12c`、`#runs` 升格基线 → `#studies` `StudyCreationStep1Arms`、`#studies` 胜者反哺 → `#best-practices` `04b`、`#offline` 配对对比 `14b`）：展示来源模块、透传参数摘要、快捷核查动作与 `← 返回源模块` 锚点，避免跨页重填与迷航。 |
| **26. 单臂/阶段执行 Trace 瀑布抽屉（`.ib-drawer--480`）** | 用于 `#studies` 单臂 Trace（`/arms/{arm_ref}/trace`）与 `#runs` 阶段拆解：内置排队/前缀命中/增量预填充/批量解码/SSE 尾包五段耗时瀑布 SVG 与分位数对照表。 |
| **27. 双快照可比性智能配对助手（`.ib-compat-assistant`）** | 用于 `#offline` 双快照对比跨模型/跨平台不匹配场景：列出可比维度与不可直接做差项，提供一键 `切换同模型可比批次` 与 `仅对比可比维度`，避免 `基准 (A)： — ⇄ 对比 (B)： —` 死胡同。 |
| **28. 全局快捷键速查浮层（`.ib-shortcut-hud`）** | **`[仅 Stitch 原型探索，不纳入生产 Web UI 编码范围]`**——用于原型展示按键布局；生产 Web UI 仅实现 `⌘K`、`⌘B`、`Esc` 与 `⌘Enter`，不落地 `G→X` 双键和弦、`J/K` 或 `?` 浮层。 |

### 3.6 科学公式与工程几何 SVG 背景规范（组件 29，`.panel-math`）

> 完整保留现网 [index.html](../../inferbench/interfaces/web_ui/index.html) 与 [styles.css](../../inferbench/interfaces/web_ui/styles.css) 中以经典大模型与推理工程数学公式作为 SVG 背景的标志性视觉特征，并将其抽离为公共组件（`styles/components.css` + `components/ui-components.html` `#tpl-ib-math-formula-backdrop` + `ds-01`/`ds-02` 展板），覆盖全部 60 张业务屏。

*   **排版、对比度与性能契约**：
    *   **古典数学衬线栈**：`.panel-math text` 统一采用 `"STIX Two Math", "Cambria Math", Georgia, "Times New Roman", serif`；所有上下标严格使用 SVG `<tspan baseline-shift="sub|super">` 排版，严禁在可见公式中书写原始 ASCII 下划线（如 `d_k`）。
    *   **方向性透明度遮罩（严格保障前景可读性）**：
        *   `#connect` 右侧登录面板（`.connect-panel-art`）：采用椭圆径向遮罩 `radial-gradient(ellipse 68% 44% at 46% 50%, rgba(0,0,0,0.08) 0%, rgba(0,0,0,0.56) 66%, #000 100%)`，中心输入框区域自动淡隐、四周边缘显现 7 组公式。
        *   `#overview` / `#best-practices` Hero 横幅（`.hero-banner-art` / `.bp-hero-art`）：采用左向线性渐隐 `linear-gradient(90deg, transparent 0%, rgba(0,0,0,0.16) 30%, #000 72%)`，保障左侧大标题前景对比度 `>= 12:1`。
        *   全局页头通道（`.page-header-art`）：位于标题与右侧操作按钮之间的水平渐隐带，父容器不加 `overflow: hidden` 以防裁剪下拉菜单。
    *   **四相位呼吸、离屏暂停与无障碍降级**：`.math-twinkle--a..d` 在 `opacity: 0.12 ↔ 0.30` 之间错峰呼吸（周期 `2.8s / 3.9s / 4.6s / 3.3s`）；在 `[hidden]` 视图（`[hidden] .math-twinkle, .view-panel[hidden] svg *`）及浏览器后台标签页（`document.hidden`）自动执行 `animation-play-state: paused` 以消除离屏重绘开销，并在 `@media (prefers-reduced-motion: reduce)` 下降级为静态 `opacity: 0.22`。

| 承载表面 / 模块 | 保留 / 扩展的公式与几何纹样 |
|---|---|
| **`#connect` 登录分栏窗口（`00a`）** | 左栏暗色 `.connect-banner-art`（PD 分离拓扑 `ROUTER → Prefill TP4/PP1 → KV·RDMA → Decode DP×2 + All-Reduce + TUNER` 与星轨）；右栏 `.connect-panel-art` 原样保留 **7 组经典 LLM 公式**（Scaled Dot-Product Attention、Multi-Head Attention、RoPE $q_m = R_m W_q x_m$、自回归分解 $P(x)=\prod_t P(x_t \mid x_{<t})$、Softmax 分式、交叉熵损失 $\mathcal{L}$、$y=f(x;\theta)$）。 |
| **`#overview` 总览 Hero（`00` / `00e`）** | 原样保留 `.hero-banner-art` **5 组公式**（Attention、Goodput 分式、Roofline $P_{\text{eff}}=\min(P_{\text{peak}}, I\cdot\text{BW}_{\text{HBM}})$、$T_{\text{total}}=\text{TTFT}+(N_{\text{out}}-1)\cdot\text{TPOT}$、自回归 $P(x)$）+ 页头 $L=\lambda\cdot W$。 |
| **其余 9 个主视图与系统治理专屏（共 10 类模块纹样，`.page-header-art`）** | `compose`（并发斜坡 + 泊松到达 $\lambda(t)\to C_{1\dots k}$）、`studies`（帕累托前沿 + `.study-empty-art`/`.study-card-art` + $\Delta\mu\pm z\sigma$ / $U(a)$）、`runs`（台账趋势 + Goodput / $Q_{0.95}$）、`nodes`（等轴测刀片 + Roofline / $M_{\text{HBM}}<0.92 M_{\max}$）、`services`（多通道网关 + $L=\lambda W$ / $\text{TTFT}_{\text{eff}}$）、`topology`（PD 流向 + Ring All-Reduce / $T_{\text{KV}}$）、`activity`（SSE 示波器 + 退避 $\Delta t_k$ / $\lvert\delta_{\text{NTP}}\rvert<100\text{ms}$）、`offline`（归档立方体 + $\text{SHA256}(\mathcal{M})$ / $\Delta\%$）、`best-practices`（双平台 Roofline + Attention / $M_{\text{KV}}$，华为 910B3 自动切换青蓝 `--cyan`）、`governance`（可靠性 $R(t)=e^{-\lambda t}$ / 熵 $H$）。 |

## 4. 168 枚双色光学 SVG 图标体系

全部图标维护于 Stitch 总仓 `components/icon-system.html`，通过内联 `<svg class="svg-sprite">` 零外链复用，剔除遗留 `16×16`/`20×20` 单线裸 SVG、任何 Unicode 装饰符号（`★/☆/✓/✔/✕/✖/⚡`）与外链 `<img>`。

### 4.1 光学绘制规范

*   **画布与网格**：统一 `viewBox="0 0 24 24"`，安全绘制边距 `2px`（核心图形落在 `3–21` 盒内）；品牌徽标 `ic-brand` 独立 `viewBox="0 0 32 32"`。
*   **双色光学分层**：全部功能型 `ic-*` 图标（除最小化方向箭头 `ic-arrow-*`/`ic-chevron-*` 与 `ic-close` 外）均具备双层光学深度——底层 `.ic-duotone` 使用 `fill: currentColor; stroke: none; opacity: 0.14`（导航激活态提升至 `0.22`），顶层结构线使用 `fill: none; stroke: currentColor; stroke-width: 1.75; stroke-linecap: round; stroke-linejoin: round; shape-rendering: geometricPrecision`。
*   **尺寸阶梯**：`--icon-xs (14px)` 徽标内/角标 · `--icon-sm (16px)` 按钮/表格/表单默认 · `--icon-md (18px)` 侧边栏导航/页签 · `--icon-lg (20px)` 卡片标题/弹窗头部 · `brand-emblem (28px/32px)` · `vendor-badge (28px/34px)`。

### 4.2 13 大业务域完整符号索引（160 基础 + 8 扩展 = 168 枚）

| 业务域 | 数量 | 代表符号 ID |
|---|---:|---|
| **A. 品牌、主导航与双平台** | 13 | `ic-brand`、`ic-nav-{overview,compose,studies,runs,nodes,services,topology,activity,best-practices}`、`ic-package`、`ic-plat-{hygon,ascend}` |
| **B. 最佳实践子域与场景/层级/模态** | 21 | `ic-bp-{recommender,catalog,arena,research,runbook,live-bridge}`、`ic-sc-*`、`ic-tier-{a,b,c,d}`、`ic-mod-*` 等共 21 枚 |
| **C. 模型厂商徽标** | 13 | `v-{deepseek,qwen,zai,google,meta,stepfun,ant,openai,nvidia,mistral-nv,minimax,thinking,openbmb}` |
| **D. 原子调优 11 维度** | 11 | `ic-dim-{preflight,kv,coding,spec,longctx,slo,quality,trace,reasoning,soak,pd}` |
| **E. 通用动作、导航与反馈** | 31 | `ic-{star,check-circle,close-circle,diff,swap-vs,bookmark-plus,terminal,refresh,download,copy,search,key,upgrade,theme-auto,arrow-right,arrow-up-right,shield-check,layers,cpu,database,bolt-clean,tune,play,radar,spark,arrow-up,arrow-down,verify,clock,close}` 等（全部采用 `.ic-duotone` 双层光学形态） |
| **F. 认证、权限与命令** | 9 | `ic-command`、`ic-login`、`ic-logout`、`ic-user`、`ic-users-group`、`ic-token-rotate`、`ic-lock-closed`、`ic-lock-open`、`ic-shield-alert` |
| **G. 节点、SSH、OTA 与传感** | 10 | `ic-server-rack`、`ic-ssh-connect`、`ic-bootstrap-cmd`、`ic-canary-rollout`、`ic-drain-wait`、`ic-gpu-card`、`ic-thermometer`、`ic-power-watt`、`ic-clock-drift`、`ic-heartbeat-pulse` |
| **H. 拓扑、服务与容器** | 7 | `ic-topo-swimlane`、`ic-topo-router`、`ic-prefill-pool`、`ic-decode-pool`、`ic-container-box`、`ic-port-link`、`ic-gateway-ext` |
| **I. 实验、Study、门禁与熔断** | 11 | `ic-study-scale`、`ic-arm-branch`、`ic-gate-pass`、`ic-gate-warn`、`ic-gate-fail`、`ic-waiver`、`ic-circuit-breaker`、`ic-gantt`、`ic-sandbox-sim`、`ic-promote-crown`、`ic-rollback-undo` |
| **J. 动态、看门狗与离线证据仓** | 8 | `ic-event-stream`、`ic-event-fold`、`ic-backup-snap`、`ic-watchdog-timer`、`ic-upload-stage`、`ic-vault-sealed`、`ic-fingerprint-sha`、`ic-compare-diff` |
| **K. S0 硬件互联、Finals 与 Revision 审计** | 16 | `ic-xgmi-mesh`、`ic-numa-node`、`ic-pcie-bus`、`ic-driver-chip`、`ic-firmware-ok`、`ic-yaml-code`、`ic-aggregate-merge`、`ic-finals-cup`、`ic-tornado-chart`、`ic-radar-spider`、`ic-revision-diff`、`ic-pid-process`、`ic-container-pod`、`ic-storage-pie`、`ic-seal-stamp`、`ic-export-bundle` |
| **L. 公共令牌、组件与无堵点旅程辅助** | 10 | `ic-token-swatch`、`ic-component-cube`、`ic-prefill-link`、`ic-handoff-next`、`ic-filter-reset`、`ic-empty-inbox`、`ic-skeleton-wave`、`ic-trace-span`、`ic-soak-clock`、`ic-shortcut-key` |
| **M. 深层交互控制扩展图标** | 8 | `ic-sidebar-toggle`、`ic-session-affinity`、`ic-tournament-bracket`、`ic-insight-bulb`、`ic-sse-stream`、`ic-airgap-shield`、`ic-basket-compare`、`ic-html-report` |

## 5. 18 类标准化内联矢量 SVG 图表规范（全仓 347 幅）

全站核心数据图表统一采用零外链内联矢量 SVG 渲染，全部 **60 张业务屏均内嵌 `>= 1` 幅矢量图表**，Stitch 全仓累计 **`347` 幅**，并在 `ds-02-icons-charts-system.html`（`1440×1620` 完整展示）提供 18 类标准范式：

*   **图表容器契约（`styles/components.css`）**：统一使用 `.ib-chart-card` + `.ib-chart-head` + `.ib-chart-takeaway`（结论先行副标题，先给工程判词再看图形）+ `.ib-chart-legend`（紧凑色彩图例与统计口径声明）。
*   **视觉与统计精度契约**：① 声明带页级唯一命名空间的 `<defs>` 线性/径向柔和渐变（填充透明区间 `0.18 → 0.01`，防同页多 SVG 渐变 ID 冲突）；② 背景参考网格使用 `#E2E8F0` `stroke-dasharray="3 3"`；③ 刻度文字 `11px` `tabular-nums` `#4E607A`（横轴留足安全边距，`0` 文本越界与重叠）；④ 关键阈值参考线统一使用工程语义中文标注（`85% 预警`、`92% 严重告警` / `92% 告警红线`、`95% 自动熔断`、`45ms SLO 红线`、`100% 目标基线`，禁用内部缺陷分级词）；⑤ 折线末端与关键转折采用双层发光顶点（外环 `r=6, opacity=0.22` + 内核 `r=3, stroke=#FFFFFF, stroke-width=1.5`）；⑥ 无波动序列渲染居中参考线 + 单一读数标签（禁止 `13% ... 13%`）；⑦ `ds-02` 全部 18 类典范卡统一采用 `240×120` 完整标注规格，业务屏逐模块选用最匹配决策问题的图表形式（杜绝通用占位小条）。

| 编号 | 图表类型 | 核心适用模块 | 主配色与阈值参考 |
|---:|---|---|---|
| **01** | 双轴渐变面积/折线态势图 | `#overview`、`#runs` 抽屉、`12b` 实时监控 | BW1100 `#2563EB` / 910B3 `#0284C7` + `85% 预警` / `92% 告警` / `95% 熔断` |
| **02** | 8 卡槽 HBM / 温度 / 算力 / 功耗热力矩阵 | `#overview` 条带、`#nodes`、`13c` 观测抽屉 | `#0–#7` 等宽矩阵，对齐 `IB_THRESHOLDS`：`< 85%` 钴蓝 / `85%–91%` 琥珀 / `>= 92%` 绯红 |
| **03** | 八边形 8 维度智能评测雷达图 | `#offline` 统一诊断、`#best-practices` | 当前批次 `#2563EB` 渐变填充 vs 标杆 `#0284C7` 虚线多边形 |
| **04** | 帕累托前沿散点与三维选型气泡图 | `#studies` / `#offline` 记分卡（吞吐 vs TPOT 散点）；`#best-practices` 场景选型与对比工作台（$\log_{10}$ 推理成本 $\leftarrow$ vs CES 综合智能 $\uparrow$ × 面积比例综合性能气泡 $\bigcirc$） | 双形态统一前沿契约：发光前沿包络与渐变底面 + 黄金拐点双环光晕；气泡图严格按面积平方根映射半径 $r = \sqrt{r_{\min}^2 + \frac{\mathcal{P}-18}{78}(r_{\max}^2-r_{\min}^2)}$、大圆先绘小圆与标签置顶（防遮挡）、内嵌三同心圆气泡面积比例尺与四象限参考线，以及剥离前沿的 `Tier D` 绯红虚线 `×` 禁区 |
| **05** | 95% Bootstrap CI 森林图 | `#studies` 记分卡、`#offline` 离线 Study | 零效应虚线（`0%`）+ 置信区间水平须线 + 显著性着色 |
| **06** | A/B 差值瀑布图（Delta Waterfall） | `12b` 并排对比、`#offline` 双快照对比 | 正向改善 `#059669` / 退化 `#DC2626` / 汇总 `#2563EB` |
| **07** | 负载波形微图（Workload Spark-Wave） | `#compose` 27 原子卡片 | `height: 36px` 区分冷热对拍、雪球多轮、阶梯与 PD 跨池 |
| **08** | 双轴阶段负载斜坡预览图 | `#compose` 调参弹窗、`Study` 调优抽屉 | `4K→64K` 阶梯柱 + 并发折线 + `32K–64K` KV 警示带 |
| **09** | 调度 / 升级甘特流水线 | `11b` 执行蓝图、`16` Study 调度、`13b` OTA | 阶段块色编码（预检/金丝雀/压测/排空/切臂）+ 时间刻度 |
| **10** | 环形进度与版本分布仪表 | `13b` OTA 版本环图、升级看门狗进度 | `stroke-linecap: round` + 中心 `tabular-nums` 总计读数 |
| **11** | 时间窗事件密度直方图 | `#activity` 24h 动态、`#topology` 变更频次 | 分级堆叠柱（信息蓝/警告琥珀/异常红） |
| **12** | KPI 微型趋势 Sparkline | 全站 KPI 卡、宽表展开 4 路微图 | 单色主线 + 渐变面积底 + 平线单值标注 |
| **13** | 宿主机泳道与 PD/TP 流向拓扑图 | `#topology` 主推泳道、`#offline` 紧凑拓扑 | 分组泳道框 + 三次贝塞尔平滑连接 + 并行标签芯片 |
| **14** | 验收门禁 SLO 阈值标尺 | `#compose` 验收标准、`#runs` 门禁明细 | 三段色带（绿/琥珀/红）+ 当前实测值菱形游标 |
| **15** | 8×8 卡间 P2P 互联带宽热力矩阵 | `13d` S0 硬件互联预检 | 同 Socket xGMI 深钴梯度（`458–474 GB/s`）vs 跨 Socket |
| **16** | 双路 NUMA 亲和性拓扑映射图 | `13d` S0 硬件互联预检 | Socket ↔ GPU ↔ NIC 贝塞尔连线与跨槽 UPI 虚线警示 |
| **17** | 权重敏感度龙卷风图（Tornado Chart） | `ScorecardWhatIfSandbox` 沙盒试算 | 零分中心线左右展开 `±15%` 扰动条（绿/红/蓝） |
| **18** | 旅程交互步数对比哑铃图 & 阶段耗时瀑布 | `ds-03` 旅程总图、`16c` 单臂 Trace 抽屉 | v4.1 原型基线对比哑铃图与五段请求耗时瀑布分解 |
