---
name: inferbench-ppt-deck
description: >-
  InferBench 架构评估与推理调优 16:9 纯矢量 HTML 演示稿（HTML 版“PPT”）生成器：支持双方案/双模型对比、单模型调优升级方案与长图拆页重构，按需同步输出交互式网页、纯矢量 PDF 与 4K PNG；不生成 .pptx，滚动周报转 inferbench-weekly-report。
---

# InferBench 16:9 纯矢量 HTML 演示文稿（HTML 版“PPT”）

存放于 `tools/skills/inferbench-ppt-deck/`，独立于 `.agents/skills/` 中随安装包分发的运行时 11 个控制面技能（**绝不修改** `.agents/skills/`、`tool_contract.json` 或 `OFFLINE_KIT_ALLOWLIST`）。

以单套 `1920×1080` 纯矢量 SVG 为唯一内容真源，同步输出交互式 HTML、16:9 纯矢量 PDF、4K（`3840×2160`）逐页 PNG 与总览接触表；适用于异构算力（海光 DCU / 昇腾 NPU / NVIDIA GPU）模型选型、并行拓扑对照、引擎参数矩阵、底座升级及信息长图拆页重构。

## 为什么采用纯矢量 + Token + 脱敏门禁

- **为何不导出 `.pptx`**：复杂 HBM 线性比例账本、Roofline 拐点曲线与多引擎 CLI 矩阵在 PowerPoint 跨平台字体替换下极易错位；单源纯矢量 SVG 保证网页、矢量 PDF 与 4K PNG 像素级一致。
- **为何设 `14.5px` 字号硬底线且禁止光栅滤镜**：`< 14.5px` 在会议室投影与 A4 打印中不可读，单页塞不下时应**拆分为独立深潜页**（如把宿主机内核/容器契约与推理引擎 CLI 参数分立两页），绝不缩字号硬塞；禁用 `<filter>` / `<feDropShadow>` 可避免 Chromium 打印 PDF 时光栅化发糊。
- **为何强绑定 InferBench 脱敏与落盘红线**：架构评估常含真实集群压测与内网配置，产物默认落盘至已入 `.gitignore` 的 `<REPO_ROOT>/output/<deck-slug>/`（提交前用 `git check-ignore -v` 核验），并由门禁阻断私网 IP、内部主机名、私有镜像源、Token、`CTO` 字样、未授权机构名/行标及用户元指令词泄露到可见页面。

## 核心工作流

### 1. 核实事实与确定汇报原型

先回到 `docs/architecture/inference-optimization/*.md`、S0/Study/500 题评测证据、`config.json` 或 `safetensors` 核对数字，并按场景选定原型（详细骨架与 4 大口径消歧见 [references/inferbench-deck-patterns.md](references/inferbench-deck-patterns.md)）：

- **`dual_compare`**：双模型选型或双并行拓扑 A/B 对照（如 `TP=4 vs DP2+TP2+EP2`）；
- **`single_deep_dive`**：单模型调优实践或底座分阶段升级（采用 `Baseline → Target` 色阶）；
- **`infographic_to_deck`**：高密单张长 SVG 或长篇方案拆页重构。

涉及模型显存与架构参数时，必须在可见文案中显式消歧：**全量总重 vs `TP/EP` 单卡分片**、**总参数 vs 激活参数 / 专家拓扑（纯稠密注明 `0 专家`）**、**1024 二进制 `KiB/MiB/GiB` 口径**，以及**性能增益配对 500 题防降智证据**。

### 2. 选定 Token 并跑通对比度校验

默认优先从已过 35 项 WCAG 2.1 校验的工程色系中选型（`ib_teal` 全冷调工程系 / `ib_amber` 冷暖高对比）；用户指定品牌主色时用 `make_custom_preset()` 自动校验对比度，不强套默认色（详细规范见 [references/design-token-spec.md](references/design-token-spec.md)）：

```bash
python3 tools/skills/inferbench-ppt-deck/scripts/deck_tokens.py
```

### 3. 基于脚手架与专用图表库生成页面

推荐从脚手架起步，将构建脚本放入临时工作目录或 `var/`，成品输出到 `<REPO_ROOT>/output/<deck-slug>/`：

```bash
python3 tools/skills/inferbench-ppt-deck/scripts/scaffold_deck.py \
  --work-dir var/ppt-work/<deck-slug> \
  --out-dir output/<deck-slug> \
  --archetype dual_compare --preset ib_teal --title "<方案标题>"
```

- 布局统一使用 `grid_cols()` 与 `joined_card_25d`；长文本经 `wrap_lines()` 断行以防拆分千分位数字或悬空开括号；
- 高频图表直接复用 [scripts/deck_charts.py](scripts/deck_charts.py)（`draw_kpi_strip`、`draw_hbm_ledger_bar`、`draw_dual_line_chart`、`draw_butterfly_duel`）；
- `assets/logos/` 内置已核验官方 SVG 标识，未内置厂商可传入 `.svg`/`<path>` 或自动降级为高对比度字母徽标。

### 4. 同步构建与交互验证

调用 [scripts/deck_html_builder.py](scripts/deck_html_builder.py) 的 `build_deck_suite()`：
- 默认一次产出 `deck.html`（含矢量 Favicon、顶栏 SVG 图标、单行篇章+页码 `.tabbar`、键盘快捷键与纯净 `@media print`）、`deck.pdf`、逐页 4K PNG 与总览图；快速迭代或仅需网页稿时可传 `export_pdf=False` / `export_pngs=False` 按需裁剪。
- 自动经 Playwright 验证零 JS 报错、SVG Favicon 生效、`.tabbar` 未折行及页签跳转正常，并截取 `html_ui_check.png`。

### 5. 11 项门禁审计与人工目视复核

```bash
python3 tools/skills/inferbench-ppt-deck/scripts/audit_deck.py \
  --svg-dir var/ppt-work/<deck-slug>/svgs \
  --html output/<deck-slug>/deck.html \
  --pdf output/<deck-slug>/deck.pdf \
  --png-dir output/<deck-slug>/deck_pngs \
  --overview output/<deck-slug>/deck_overview.png \
  --expected-slides <N> --binary-gib-only --spec var/ppt-work/<deck-slug>/audit_spec.json
```

全部 11 项输出 `[PASS]` 后，使用图像查看工具抽检 `html_ui_check.png`、`deck_overview.png` 与关键/改动页 4K PNG，确认无遮挡、无怪异断行再交付；清理旧产物优先用 `trash`。

## 资源索引

| 路径 | 说明 |
| --- | --- |
| [scripts/deck_tokens.py](scripts/deck_tokens.py) | 3 层设计 Token、11 阶字号、12 栏栅格、自定义色板与 WCAG 2.1 对比度门禁 |
| [scripts/deck_svg_core.py](scripts/deck_svg_core.py) | 16:9 纯矢量 2.5D 组件、`measure`/`wrap_lines`、29 枚硬件/推理图标与母版 |
| [scripts/deck_charts.py](scripts/deck_charts.py) | InferBench 专用图表：KPI 带、HBM 五维账本条、双曲线拐点图、蝴蝶指标交锋 |
| [scripts/deck_html_builder.py](scripts/deck_html_builder.py) | HTML + 矢量 PDF + 4K PNG + 总览接触表 + Token 样张构建与 Playwright 校验 |
| [scripts/audit_deck.py](scripts/audit_deck.py) | 11 项硬门禁（碰撞、越界、字号、矢量纯净度、事实、元指令防泄露与 InferBench 脱敏） |
| [scripts/scaffold_deck.py](scripts/scaffold_deck.py) | 一键生成项目演示工程骨架（支持 `--run` 端到端构建与审计） |
| [references/design-token-spec.md](references/design-token-spec.md) | 色彩语义槽位、双预设与单方案色阶映射、11 阶字号与 12 栏几何细则 |
| [references/inferbench-deck-patterns.md](references/inferbench-deck-patterns.md) | 三类汇报原型、6 篇章骨架、过载拆页准则、4 大口径消歧与目视复核清单 |
