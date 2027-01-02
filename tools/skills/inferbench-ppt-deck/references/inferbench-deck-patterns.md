# InferBench 技术演示原型、口径消歧与质量门禁指南

## 1. 三类项目演示原型

| 原型 | 适用场景 | 推荐页数与配色策略 |
| --- | --- | --- |
| **`dual_compare`** | 双模型选型（如 Dense vs MoE）、双并行拓扑 A/B（如 `TP=4 vs DP2+TP2+EP2`）、双引擎对照（SGLang vs vLLM） | 10–16 页；`ib_teal`（冷调工程）或 `ib_amber`（冷暖强对比），左右微染底色 + 圆点/菱形双编码 |
| **`single_deep_dive`** | 单模型量化/KV 调优方案（如 W4A8/W8A8）、驱动/DTK/CANN 分阶段升级方案、故障根因复盘 | 8–12 页；`series_a` 标基线、`series_b` 标目标态、`p0_danger` 标现网病灶、`inflection` 标切换门槛 |
| **`infographic_to_deck`** | 将单张超长 SVG 架构图或长篇 `docs/architecture/inference-optimization/*.md` 拆页重构为可演示版本 | 按每页单一判断自适应拆页；严禁整页照搬缩字号 |

## 2. 高密技术汇报 6 篇章参考骨架

| 篇章 | 典型页数 | 核心回答的问题 | 推荐复用组件（`deck_charts.py` / `deck_svg_core.py`） |
| --- | --- | --- | --- |
| **总纲（封面 + 执行摘要）** | 2 页 | 评估什么？最终选型/升级结论是什么？ | `new_cover_svg` + `joined_card_25d` + `vs_medallion`；执行摘要 `grid_cols([4, 4, 4])` |
| **一 · 物理边界与基线** | 1–2 页 | 单机硬件算力/带宽/显存与候选参数基线是什么？ | `draw_kpi_strip`（4–5 枚硬件 KPI）+ `6:6` 规格对照 |
| **二 · 架构机理深潜** | 1–2 页 | 底层网络/专家/KV 机制为何决定吞吐与显存特征？ | `7:5` 层结构/专家解剖 + 全宽投机/解码时序标尺 |
| **三 · 拓扑与显存账本** | 2–3 页 | 为何锁定该并行度？单卡 HBM/NPU 显存如何精确分配？ | 现网故障复盘 + NUMA/互联拓扑 + `draw_hbm_ledger_bar` + `draw_dual_line_chart`（KV 增长） |
| **四 · 性能拐点与质量评测** | 2–3 页 | TTFT、并发吞吐拐点在哪？500 题智能评测是否零降智？ | `8:4` `draw_dual_line_chart`（带 `inflection_idx`）+ `5:7` 能力雷达与 `draw_butterfly_duel` |
| **五 · 底座契约与引擎参数** | **2 页（过载必拆）** | 宿主机内核/驱动/容器契约与推理引擎 CLI 参数分别如何锁定？ | **强制分立两页**：A 页放内核双轨/驱动/容器六契约；B 页放双引擎 CLI 参数矩阵与离线容灾 |
| **六 · 生产分流与验收回滚** | 2 页 | 流量如何分流？有哪些 P0 红线、OFAT 波次与快速回滚通道？ | 全宽分流流程 + `6:6` 护栏；`3:3:3:3` 四波次验收 + P0 记分卡 + 回滚时限 |

**过载拆页判定**：单页混排两层工程架构、或字号需压至 `< 16.0px`（正文）/ `< 14.5px`（标签）、或审计出现碰撞时，立即拆为独立深潜页。

## 3. InferBench 四大口径消歧规范

1. **全量总重 vs 并行单卡分片**：凡在单卡账本或拓扑图展示模型权重，必须同步写清 `TP=k 单卡分片 X GiB（总重 Y GiB ÷ k）`，绝不把分片重简写为模型权重。
2. **总参数 vs 激活参数 / 专家拓扑**：纯稠密模型显式写明 `0 个 MoE 专家`；稀疏 MoE 精确标注 `N 路由（Top-K）+ M 共享` 与单步激活专家数。
3. **1024 二进制容量口径**：显存五维账本（权重分片 + 静态表/线性状态 + 净可用 KV 池 + 运行时/图/视觉瞬态 + 防 OOM 安全余量）统一采用 `KiB / MiB / GiB`，开启 `audit_deck.py --binary-gib-only` 拦截混入的十进制 `GB / MB / KB`；每条 `draw_hbm_ledger_bar` 会自动校验各分段之和等于单卡物理容量。
4. **双口径 TTFT 与提速不降智**：区分冷启动 Prefill TTFT 与 Prefix-Cache 命中 TTFT、单流解码（`C=1`）与多并发聚合吞吐（`C=1..N`）；性能提升结论须配对统一 500 题 8 维度智能评测（`builtin_intelligence_500`）或 TP4 H1–H6 质量守卫结果，缺失指标标 `—`，禁强转 `0`。

## 4. `deck_charts.py` 高阶图表速查

| 函数 | 用途 | 关键参数 |
| --- | --- | --- |
| `draw_kpi_strip(parent, x, y, w, h, items)` | 等分 2.5D 硬件/吞吐 KPI 瓦片带 | `items=[(label, value, subnote, accent_hex), ...]` |
| `draw_hbm_ledger_bar(parent, x, y, w, capacity_gib, title, segments, ...)` | 单卡 HBM/NPU 线性比例五维显存条 | `segments=[(gib, fill, plinth, fg, line1, line2), ...]`，自动校验总和 |
| `draw_dual_line_chart(parent, x, y, w, h, x_labels, a_vals, b_vals, y_max, y_step, sa, sb, ...)` | 圆点 vs 菱形科学双曲线图 | 支持 `area_fill=True`、`inflection_idx` 竖线与拐点胶囊、防底轴碰撞自动偏移 |
| `draw_butterfly_duel(parent, x, y, w, h, rows, sa, sb)` | 中轴对称 2.5D 蝴蝶硬指标交锋表 | `rows=[(metric, norm_a, lbl_a, norm_b, lbl_b, 'a'|'b'|'tie'), ...]` |

## 5. 脱敏门禁与交付前目视复核清单

`scripts/audit_deck.py` 默认拦截：
- **敏感内网与凭据**：私网 IPv4（`10.x`、`172.16-31.x`、`192.168.x`）、节点主机名模式（`hg-\d+`）、私有镜像仓库（`harbor.*`、`registry.internal.*`）、内联 Token；
- **禁词与元指令泄露**：`CTO` 字样、未授权外部机构名与标识（通过 `audit_spec.json` 的 `forbidden_terms` 配置），以及内部规划词（`谋篇布局`、`膜片布局`、`统筹导览`、`终局裁决`、`终局定位`、`明白书`、`PPT 演示稿`、`16:9 演示版`、`核验口径`、`已彻底`、`纠偏`、`逐项核验`、`逐项核对`）。

**交付前人工看图三必查**：
1. `html_ui_check.png`：顶栏图标对齐、`.tabbar` 单行不折行（`height <= 56px`）、当前页签与计数器同步；
2. `deck_overview.png`：整套节奏与双色对比一致，无连续多页文字墙；
3. 关键/改动页 `slide_NN.png`：千分位数字与 CLI 参数不断行、行尾无悬空左括号、折线数值不压线不贴底轴、卡片底边与页脚分隔线留白均匀。
