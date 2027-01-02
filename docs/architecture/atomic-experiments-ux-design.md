# InferBench 原子实验模块（`#compose`）UI/UX 优化设计

*   **Status:** Proposed (v4.1)
*   **Date:** 2027-01-02
*   **Target View:** `#compose`（单次压测 · 原子实验工作台）
*   **Code Baseline:** [index.html](../../inferbench/interfaces/web_ui/index.html) · [app-compose.js](../../inferbench/interfaces/web_ui/app-compose.js) (`798 LOC`) · [app-compose-tune.js](../../inferbench/interfaces/web_ui/app-compose-tune.js) (`792 LOC`) · [app-blueprint.js](../../inferbench/interfaces/web_ui/app-blueprint.js) (`739 LOC`) · [atom_catalog.py](../../inferbench/application/atom_catalog.py)
*   **Companion Specs:** [whole-site-ux-redesign.md](whole-site-ux-redesign.md)（含 §1.5 核心术语 SSOT 与 §5 `R03` 权威 Stitch 索引） · [ui-component-specification.md](ui-component-specification.md) · [ux-interaction-and-journeys.md](ux-interaction-and-journeys.md)

## 1. 现状诊断（基于源码实测）

当前原子实验编排器已经具备完整的 **27 个 MECE 原子实验 / 11 个调优维度 / 9 套场景配方 / 4 个发压引擎 / 5 步编排旅程**能力，但在 `1440px` 桌面端存在以下 7 项核心体验瓶颈：

| 痛点 | 源码位置 | 体验影响 |
|---|---|---|
| **垂直表单瀑布过长（>2,400px）** | `index.html#L1431-L1855` | 节点选择、场景切换、验收标准与发压策略纵向堆叠，首屏被节点卡片占据近 300px，用户无法同屏看清「选了什么原子 → 编排成什么流水线」。 |
| **11 维度 Tab 换行且名称截断** | `app-compose.js#L189-L199` | 使用 `.split("与")[0].split("、")[0]` 机械截断，缺乏维度视觉图标，扫描定位慢。 |
| **目录超 8 项强制折叠** | `app-compose.js#L228-L239` | 19 个原子实验被塞进 `<details>展开其余 19 项原子实验</details>`，用户难以一览全貌并快速对比。 |
| **原子卡片纯文字堆砌** | `app-compose.js#L213-L227` | 仅有标题、一句描述与灰胶囊标签，无法一眼区分冷热对拍、上下文阶梯、雪球多轮或重尾分布等负载形态。 |
| **配方与自定义原子割裂** | `index.html#L1491-L1503` | 切换场景配方后缺少可视化流水线顺序承接，向「微调原子」过渡较生硬。 |
| **右侧执行蓝图缺乏可视化与含 Emoji** | `app-blueprint.js#L649` | 右侧 sticky 栏为纯文本列表，缺少时间占比与并发趋势预览，且缓存清理隔断直接使用了 `⚡` Unicode 字符。 |
| **调参弹窗与门禁缺少实时图形反馈** | `app-compose-tune.js#L553-L577` | 修改 `Prompt Tokens` / 并发阶梯时没有即时双轴负载预览；验收标准输入框缺乏绿/琥珀/红阈值标尺；且修改顶层公共参数时若已存在 `stages[]` 覆盖会受后端优先级影响而被静默忽略。 |

## 2. 六大 UI/UX 核心优化方案

遵循 InferBench `tokens.css` 钴蓝-石板灰体系（零紫/玫红/粉红营销色、零 Unicode 装饰字符、零外链 `<img>`、最小视口 `>= 1280px`）以及内联矢量可视化规范：

### 2.1 紧凑上下文条 + 轻量 5 步编排进度条

*   顶部保留 **5 步 Journey Stepper**（`1 选节点` → `2 选场景` → `3 验收与发压` → `4 生成草稿` → `5 确认启动`），仅在步骤通过真实校验时使用双色矢量勾号点亮。
*   将原约 280px 高的节点表单压缩为**单行「目标节点与模型」上下文条**：`目标节点 · 在线状态 · 卡数规格 ｜ 模型名 ｜ 推理端点 ｜ 探测模型与端点（ic-radar）｜ 切换节点`；点击「切换节点」按需展开节点卡片抽屉，将首屏主可视区留给原子与配方编排。

### 2.2 27 原子可视化目录（11 维度光学图标 + 负载波形微图）

*   **取消 `<details>` 截断**，以 2 列高密度卡片网格呈现全部匹配原子（配合容器内自然滚动与清晰计数提示）。
*   **11 个调优维度筛选条**：每项配备专属 `24×24` 双色光学 SVG 图标（`ic-dim-*`）与简洁无截断中文名 + 数量徽标（严格合计 `27` 个原子）：
    *   `探活冒烟 2` (`preflight_health`) · `KV 缓存 6` (`kv_cache`，含 `router_session_affinity_kv`) · `长程编码 2` (`long_horizon_coding`) · `投机解码 2` (`decode_accel`) · `长上下文 2` (`long_context`) · `SLO 容量 3` (`slo_capacity`) · `质量门禁 4` (`quality_gate`) · `重尾回放 3` (`trace_replay`) · `深度推理 1` (`reasoning_agent`) · `长时浸泡 1` (`stability_soak`) · `PD 分离 1` (`pd_disaggregation`)。
*   **卡片内嵌 Workload Waveform Micro-SVG**（统一 `height: 36px`，声明 `<defs>` 柔和渐变与虚线参考线）：
    *   `env_probe_and_liveness`：探测脉冲波形
    *   `baseline_smoke`：基准稳态阶跃
    *   `prefix_cold_warm_pair`：冷高→热低双脉冲对拍
    *   `context_length_ladder`：4K→16K→32K→64K 阶梯上升柱
    *   `goodput_concurrency_sweep`：吞吐上升曲线与 SLO 红线交点
    *   `coding_multiturn_session`：多轮雪球递增锯齿波
    *   `spec_decode_code_edit`：主模型 vs 投机加速双柱对照
    *   `disaggregated_pd_transfer`：Prefill → KV 传输 → Decode 跨池流向图
    *   其余原子及辅助阶段（含 `env_probe`、`cache_cleanup` 等）按所属维度默认波形模板确定性兜底渲染，确保 27 张卡片视觉语言统一且无空白占位。
*   每张卡片右上角提供复选框与快捷「调参」（`ic-tune`）图标按钮，已选卡片使用钴蓝描边与柔和 `--accent-soft` 底色高亮。

### 2.3 9 套场景配方可视化流水线

*   使用 3 列紧凑卡片呈现全部 9 套官方配方（无省略），每张卡展示：图标、中文标题、原子数胶囊、预估耗时及迷你流程圆点链。
*   选中配方后，下方即时展开**横向流水线预览条**：以有序节点胶囊串联该配方的全部原子（如 `环境探测 → 基准冒烟 → 冷热对拍 → 多轮编码 → 树形分支 → 工具门禁 → 500题智能抽样`），右侧放置 **`基于此配方微调原子 →`** 按钮，平滑切换至自定义原子视图并保留当前勾选项与顺序。

### 2.4 右侧 Sticky「执行蓝图」可视化升级

*   顶部保持 `执行蓝图` + `校验`（`ic-verify`），紧接 3 格等宽 KPI：`阶段总数`、`预计总耗时`、`路径与引擎`。
*   **新增内联 SVG「执行时序与并发剖面图」**：横轴为有序阶段推进，渐变柱展示阶段相对耗时占比，叠加发光并发折线，清晰标记自动清缓存隔断位置与 `HBM <= 92%` / `TPOT <= 45ms` SLO 护栏线。
*   **清缓存隔断图标矢量化**：将 `app-blueprint.js#L649` 的 `⚡ 自动清理推理引擎缓存` 替换为双色光学图标 `ic-bolt-clean`；修复阶段条目长标题折行，确保行尾操作图标不被挤压。
*   保留两阶段安全闭环：底部主按钮 `生成实验草稿`（零压测流量）→ 生成后顶部滑出 Emerald 顶饰的 **「草稿已就绪」复核确认卡**（`确认并启动` / `查看详情` / `去记录页`）。

### 2.5 单原子阶段调参工作台（居中 `920px` 弹窗）

*   弹窗头部：双色 `ic-tune` 徽标、`调参：<原子名>`、`N / 32 阶段` 胶囊、等宽 `atom_id`、`设为单路 (c=1)` 快捷按钮。
*   **新增顶部实时「双轴阶段负载预览」SVG 图表**：
    *   左轴渐变柱：各阶段 `Prompt Tokens` 规模（如 `4K → 8K → 16K → 32K → 64K`），聚焦行对应柱体钴蓝高亮；
    *   右轴发光折线：各阶段并发 `c`（如 `8 → 6 → 4 → 2 → 1`）；
    *   高负载区间（如 `32K–64K`）叠加柔和琥珀 `KV 压力预警带`；
    *   图表右侧 3 项实时汇总读数：`总阶段`、`总请求`、`预计总耗时`。
*   **公共参数与 `stages[]` 同步守卫**：因后端 `inferbench/application/atom_catalog.py:343-357` 在存在显式 `stages[]` 覆盖时会忽略顶层公共参数，前端编辑 `公共参数（4 列紧凑网格）` 时必须同步将改动传播至 `stages[]` 对应字段；当各阶段存在异构自定义值时，显示明确提示与 `应用至全部阶段` 按钮，避免顶层编辑被静默丢弃。
*   下方保留三段编辑区：`公共参数（4 列紧凑网格）`、`快捷阶梯生成器（预设胶囊 + 自动推算请求数）`、`各阶段独立参数矩阵表（上移/下移/复制/删除 + 添加阶段）`。

### 2.6 可视化验收标准（SLO 门禁标尺）与发压策略三联卡

*   **验收标准卡片**：保留 `标准 [推荐]` / `宽松压测` / `严格上线` 3 档预设卡；新增 **3 条水平渐变「SLO 门禁安全标尺 SVG」**（`HBM 动态 <= 92%`，色带严格对齐 `IB_THRESHOLDS` `< 85%` 绿 / `85%–91%` 琥珀 / `>= 92%` 红；`TPOT P95 <= 45ms`；`错误数 <= 0`），直观呈现三段区间与当前设定锚点。
*   **发压策略卡片**：三列并排分段控件（`发压路径` · `发压引擎` + 实时就绪引擎胶囊 · `压测强度`），并将 24h 无人值守保障参数收敛为带摘要信息的单行折叠条（如 `默认保护 · 遇失败中止 · 重试 2 次 · 熔断 15 · 冷阶段前清缓存`）。

## 3. UI 文案与图标约束

*   **图标规范**：全部使用 `viewBox="0 0 24 24"` `.ic-duotone` 双色光学 SVG，严格禁用 `★/✓/✕/⚡` Unicode 装饰字符及外部 `<img>` URL。
*   **文案规范**：全部使用面向工程师的清晰中文操作表述，统一使用 `SLO` 术语，不暴露内部架构实现词。

## 4. Stitch 原型映射（Project `12135776520754841717` · `R03 · 单次压测` 共 6 专屏）

完整画布排布与坐标见 [whole-site-ux-redesign.md](whole-site-ux-redesign.md) §5（`R03`）：

| 屏号 | 文件路径 | 覆盖交互范围与核心矢量图表 |
|---|---|---|
| `09b` | `screens/09b-compose-prefill-and-node-drawer.html` | 跨模块带参预填条 `.ib-handoff-bar`、模型探活与 `480px` 切换节点抽屉 |
| `10` | `screens/10-atomic-studio-recipes-strategy.html` | 9 套官方配方流水线图、SLO 门禁安全标尺图与发压策略三联卡 |
| `09` | `screens/09-atomic-studio-catalog.html` | 27 原子目录、11 维度光学图标、原子负载波形微图与执行时序剖面图 |
| `10b` | `screens/10b-compose-session-affinity-and-engines.html` | `router_session_affinity` 会话粘性路由配置与 `remote`/`local_agent` × 四引擎能力矩阵 |
| `11` | `screens/11-atomic-stage-tuning-modal.html` | 单原子阶段调参弹窗、双轴负载预览图（Token 柱 + 并发折线 + KV 预警带）与离线数据集校验 |
| `11b` | `screens/11b-compose-confirm-and-lease-modal.html` | `DRAFT` 零流量复核、独占租约预检与两阶段确认启动弹窗 |

## 5. 后续工程落地边界（设计转代码阶段）

*   **复用既有后端契约（零破坏）**：复用 `GET /v1/catalog/atoms`、`GET /v1/nodes/{node_id}/models`（上下文条实时模型/端点探测）、`POST /v1/experiments/compose` 与 `POST /v1/experiments/{id}/confirm`，无需新增或修改后端 API。
*   **受控文件 `<= 800 LOC` 拆分约束与文件变更边界**：`app-compose.js`（当前 `798 LOC`）与 `app-compose-tune.js`（当前 `792 LOC`）紧贴 800 行上限，须按以下清单实施：

| 动作 | 文件路径 | 职责与改动要点 |
|---|---|---|
| `Create` | `inferbench/interfaces/web_ui/app-compose-visuals.js` | `<= 550 LOC`，导出 5 个纯内联 SVG 渲染函数：`renderAtomWaveformSvg(atomId, category)`、`renderRecipePipelineSvg(recipe)`、`renderBlueprintTimelineSvg(stages, guardrails)`、`renderSloRulerSvg(metric, value, thresholds)`、`renderStageDualAxisPreviewSvg(stages, activeIdx)`（含未知/辅助原子按类别兜底波形）。 |
| `Modify` | `inferbench/interfaces/web_ui/index.html` | 接入单行上下文条与节点切换抽屉容器；在 `<script>` 列表将 `app-compose-visuals.js` 置于 `app-blueprint.js`、`app-compose-tune.js` 与 `app-compose.js` **之前**加载。 |
| `Modify` | `inferbench/interfaces/web_ui/styles.css` | 补充上下文条、2 列原子波形槽、配方流水线条与 SLO 门禁标尺样式。 |
| `Modify` | `inferbench/interfaces/web_ui/app-compose-helpers.js` | 承接从 `app-compose.js` / `app-compose-tune.js` 迁出的纯格式化、阶段汇总计算及 11 维度无截断中文名/图标映射（保持 `< 650 LOC`）。 |
| `Modify` | `inferbench/interfaces/web_ui/app-compose.js` | 先迁出格式化辅助函数释放约 `80 LOC` 余量；移除 `<details>` 8 项折叠与 `.split("与")[0]` 截断；接入上下文条与 `renderAtomWaveformSvg`。 |
| `Modify` | `inferbench/interfaces/web_ui/app-compose-tune.js` | 先迁出阶段汇总辅助函数释放约 `60 LOC` 余量；实现公共参数向 `stages[]` 同步逻辑；接入 `renderStageDualAxisPreviewSvg`。 |
| `Modify` | `inferbench/interfaces/web_ui/app-blueprint.js` | 将 L649 `⚡` 替换为内联 `<svg><use href="#ic-bolt-clean"/></svg>`；修复阶段条目折行防挤压图标；接入 `renderBlueprintTimelineSvg`。 |
| `Modify` | `inferbench/adapters/packaging/offline_kit_builder.py` | 在 `CONTROL_PLANE_REQUIRED_PATHS` 登记 `"inferbench/interfaces/web_ui/app-compose-visuals.js"`。 |

*   **Node `vm` 离线测试沙箱防御守卫**：`tests/inferbench/test_blueprint_stage_labels.py:253-286` 与 `tests/inferbench/test_web_ui_resilience.py:270-285` 在隔离 Node `vm` 中加载 `app-blueprint.js` / `app-compose.js` 时不加载 `app-compose-visuals.js`；所有跨文件调用点必须采用防御式判断（例如 `typeof renderBlueprintTimelineSvg === "function" ? renderBlueprintTimelineSvg(...) : ""`），避免隔离单测抛出 `ReferenceError`。
*   **验证门禁**：
    ```bash
    for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
    .venv/bin/pytest -q \
      tests/inferbench/test_clean_architecture_boundaries.py \
      tests/inferbench/test_blueprint_stage_labels.py \
      tests/inferbench/test_web_ui_resilience.py \
      tests/inferbench/test_dsh_closed_loop.py \
      tests/inferbench/test_agent_skills_sync.py
    ```
    并在桌面 `1280×800` 与 `1440×900` 视口完成亮/暗双主题回环验收。
