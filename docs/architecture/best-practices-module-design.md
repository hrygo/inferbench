# InferBench 大模型推理最佳实践模块设计（多平台）

*   **Status:** Proposed (v4.1)
*   **Date:** 2027-01-02
*   **Target Module:** `#best-practices`（左侧入口：**最佳实践** · 页面标题：**大模型推理最佳实践**）
*   **Enabled Platforms（随包分发）:** `hygon_bw1100_144g`（海光 BW1100） · `ascend_910b3_64g`（华为 910B3）
*   **Companion Specs:** [whole-site-ux-redesign.md](whole-site-ux-redesign.md)（含 §1.5 核心术语 SSOT 与 §5 权威 Stitch 索引） · [ui-component-specification.md](ui-component-specification.md) · [ux-interaction-and-journeys.md](ux-interaction-and-journeys.md) · [atomic-experiments-ux-design.md](atomic-experiments-ux-design.md)
*   **Input References:**
    *   海光 BW1100：[0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md](inference-optimization/0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md) · [0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md](inference-optimization/0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md) · [0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md](inference-optimization/0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md)（单机 144GB 选型与实测规格及 20 款模型参数已完整内化至本设计及目标 `data/hygon_bw1100_144g.json`）
    *   华为 910B3：[1224-qwen4-35b-a3b-w4a8-ascend-2card-ab-tuning-plan-2026-12-24.md](inference-optimization/1224-qwen4-35b-a3b-w4a8-ascend-2card-ab-tuning-plan-2026-12-24.md) · [1224-dsh04-aux-small-model-910b3-selection-plan-2026-12-24.md](inference-optimization/1224-dsh04-aux-small-model-910b3-selection-plan-2026-12-24.md)

## 1. Overview 与核心不变量

将异构算力推理选型与调优经验升级为 InferBench 原生多平台模块 **「大模型推理最佳实践」**（侧边栏入口 **`最佳实践`**，路由 `#best-practices`）。当前仅随包启用 **海光 BW1100（`144GB · DCU`）** 与 **华为 910B3（`64GB · NPU`）** 两个策展平台，不展示未支持平台或占位项。

模块以**「理论研究域与线上运行态物理分离」**及**「平台契约对称隔离」**为第一级架构不变量：

1. **理论最佳研究域（Theoretical Best-Practice Core）**：回答「针对选定算力平台、业务场景与目标卡数档位，理论最佳方案是什么、依据与标杆实证是什么、有哪些工程红线」。**零依赖** `FleetService`、`InferenceServiceRegistry`、`TopologyService` 与 `telemetry.db`；无论集群是否连通或正在运行哪些服务，理论 5 个视图均 100% 完整自洽、无运行时告警干扰。
2. **线上实况核对域（`LiveAlignmentBridge`）**：独立可选的只读对账与校验服务层，按当前所选 `platform_id` 组合对应理论策展包与集群拓扑/服务/遥测（或离线镜像 `mirror.db`），复用既有 `EngineValidationRule` 契约输出「现网实况 → 差距与预期吞吐/延迟改善 → 理论目标基线」的 **`AlignmentGapReport`**。停用、移除或处于离线断网模式时，对理论域零影响。
3. **经服务端核验的反哺收录通道（Verified Benchmark Promotion）**：为守住理论服务零运行态耦合边界，实测标杆反哺收录由 **`LiveAlignmentBridge.promote_verified_benchmark(...)`** 统一承载——先向 `ExperimentRepoPort` / `StudyRepoPort` / `OfflineSnapshotStorePort` 核验 `source_id` 存在性、平台匹配度、门禁/裁决通过真值及调用者权限（源记录创建者或 `admin`），再写入 `BestPracticesBenchmarkStorePort`（显式区分 `curated` 与 `promoted`），形成可信闭环。
4. **平台边界严格隔离**：每个平台拥有独立的只读策展 JSON 包、硬件规格锚点、红线规则集与对比篮作用域；**禁止**将不同单卡 HBM 规格平台（`144GB` BW1100 与 `64GB` 910B3）的模型混入同一显存对比篮。

### 1.1 双平台策展真源总览

| 平台标识 (`platform_id`) | 展示名与徽标 | 硬件锚点规格 | 模型 / 场景 / 标杆 | 工程红线规则 | 锚点左饰条 |
|---|---|---|---|---|---|
| `hygon_bw1100_144g` | **海光 BW1100** (`144GB · DCU` · `ic-plat-hygon`) | `gfx938 / NMZ` · 单卡 `144GB` ｜ 单 NUMA 4卡 `576GB` ｜ 整机 8卡 `1152GB` | **20** 款（A=9 / B=2 / C=7 / D=2）· **8** 场景 · **6** 专题 | `BW1100-R01..R08` | Cobalt `#2563EB` |
| `ascend_910b3_64g` | **华为 910B3** (`64GB · NPU` · `ic-plat-ascend`) | `Atlas 800I A2 · CANN 9.3` · 单卡 `64GB` ｜ 半机 4卡 `256GB` ｜ 整机 8卡 `512GB` | **13** 款（A=7 / B=2 / C=2 / D=2）· **6** 场景 · **4** 专题 | `ASCEND910B3-R01..R08` | Cyan `#0284C7` |

#### A. 海光 BW1100（`hygon_bw1100_144g`）策展范围

*   **20 款单机 1–8 卡主力模型**：`Tier A` 原厂直跑 **9 款**、`Tier B` 标准兼容 **2 款**、`Tier C` 降级受限 **7 款**、`Tier D` 硬阻断 **2 款**（不含需双机 16 卡的 1.6T 旗舰模型）。
*   **8 大生产业务场景**：单卡/双卡研发 Coding 与终端助手、政企公文与高并发 Function Calling、严谨低幻觉 RAG 与图文文档解读、4–8 卡准旗舰复杂工具链 Agent 编排、单张 BW1100 (`TP1`) 零跨卡通信高性价比、原生视频流 + 多图多模态理解、原生语音波形 + 图像统一交互助手、前沿算法探索（允许 Tier C 降级试跑）。
*   **6 个标杆研究专题**：DeepSeek-V4-Flash 三臂实测、DeepSeek-V4.1-Flash 审计与重构、GLM-5.3-Flash 预填充与契约修复、Qwen4-35B-A3B 500 题基线与效率重构、Muse Glimmer 1.5 半机 TP=2 工程包、S0 硬件底座（HSW 8×8 1-hop / 49 桥 PCIe ACS / `iommu=pt`）与洁净压测四门禁。
*   **运维红线手册与模板**：`gfx938` 量化与 KV Cache 支持真值表、宿主机内核与 K8s `Recreate` 防死锁基线、GDN 线性混合 SGLang 模板、`sglang-router` 前缀亲和模板、S0 ACS/IOMMU 修复脚本及跨双机边界表。

#### B. 华为 910B3（`ascend_910b3_64g`）策展范围

数据严格锚定 `vLLM-Ascend` 官方 A2/A3 支持矩阵与仓库既有调优/选型方案，标注量化先验口径，不虚构未实测结论：

*   **13 款单机 1–8 卡模型**：
    *   `Tier A`（**7 款**，官方 A2/A3 直跑）：
        1. `Qwen4-35B-A3B (W4A8)`：2 卡 `TP2+EP`，`Eco-Tech/Qwen4-35B-A3B-w4a8`，`--quantization ascend`，权重 `48.9GB`（`24.5GB/卡`，14 分片），`256K` 上下文，`qwen4_exp_mtp` + `ENGRAM_CPU_OFFLOAD=1`。
        2. `Qwen3-8B (W8A8)`：1 卡 `TP1`，官方 W8A8（约 `8–9GB`），时间线抽取、自动审查等长输入辅助任务质量首选。
        3. `Qwen3-4B (W8A8)`：1 卡 `TP1`，官方 W8A8（约 `4–5GB`），标题生成、翻译等高频低延迟任务首选。
        4. `Qwen3-32B (W8A8)`：1–2 卡，官方 A2/A3 教程验证。
        5. `Qwen3-VL-8B-Instruct (BF16)`：1 卡 `TP1`（约 `16.6GB`），官方 Atlas 800I A2 教程覆盖（W8A8 仅列 950DT），作为多模态与质量锚点对照臂。
        6. `DeepSeek-R1-Distill-Qwen-32B (W8A8)`：1–2 卡，中文严谨推理与代码辅助。
        7. `Qwen3-1.7B (W8A8)`：1 卡 `TP1`（约 `2GB`），极速下界参考。
    *   `Tier B`（**2 款**，标准兼容）：`Qwen3-30B-A3B (W8A8)`（2 卡）、`Qwen3-VL-32B-Instruct (BF16/W8A8)`（2–4 卡）。
    *   `Tier C`（**2 款**，降级受限 / 实验路径）：`DeepSeek-V3/R1 671B (INT4/W4A8)`（单机 `8×64GB=512GB` 显存极紧，常规需 16 卡）、`MiniCPM5-2B`（`vLLM-Ascend` 原生支持 PR 未合入官方矩阵）。
    *   `Tier D`（**2 款**，A2 硬阻断，永不混入推荐）：`Qwen4-35B-A3B (W4A8-MXFP / BF16-2卡)`（`-mxfp` 仅支持 950DT；BF16 权重 `113.6GB` 在 `2×64GB` 下达 `56.8GB/卡`，无 KV/CANN 余量必 OOM）、`Qwen3.5-Dense (4B/9B)`（官方矩阵仅列 Atlas 300I Duo / 200I Pro `310P`，不在 A2/A3；并附注 `GLM-4-9B-0414` 为 A2/A3 `Unmaintained`）。
*   **6 大 910B3 生产业务场景**：2 卡主力 MoE 推理与复杂 Agent、单卡 64GB 高频辅助与低延迟交互、单/双卡严谨中文推理与代码、图文多模态与文档解析、8 卡 512GB 高并发长上下文服务、前沿实验与量化验证。
*   **4 个标杆研究专题**：
    1. `Qwen4-35B-A3B (W4A8)` `2×910B3` 初始化基线与 6 轮 OFAT 调优框架（标注 W4A8 vs BF16 先验：峰值吞吐 `+13%–15%`、KV 容量 `+27.5%`、磁盘 `-57%`；全轮锁定 W4A8 与 `--quantization ascend`）。
    2. `≤10B` 辅助小模型单卡四任务（标题/翻译/时间线/审查，`4×30` 合成集）评测与量化回退核验体系。
    3. `64GB` HBM 显存账本与采样阶段 OOM 边界（`npu_top_k_top_p` 按 batch 临时显存分配、多卡/长上下文 `gpu_memory_utilization` `0.85–0.88` 稳态区与 `ENGRAM_CPU_OFFLOAD=1` 主机卸载 `20.5–41GB` RAM 权衡）。
    4. `vLLM-Ascend` 图捕获（`FULL_DECODE_ONLY` 桶覆盖）与防孤儿 `VLLM::Worker`/`EngineCore` 占卡隔离 SOP。
*   **运维红线手册与模板**：`Atlas 800I A2` 官方支持矩阵真值表、CANN/IR/ATB `set_env.sh` 显式加载与容器运行模板、2×910B3 `Qwen4-35B-A3B-w4a8` `start_vllm.sh` / `model.env` 基线、单卡 `Qwen3-8B/4B-W8A8` 模板与关闭思考模式（`enable_thinking:false` + `reasoning` 字段）冒烟脚本。

### 1.2 核心领域对象

| 对象 / 术语 | 所属域 | 含义与边界 |
|---|---|---|
| `PlatformId` | 双域共享 | 字符串标识符（`NewType("PlatformId", str)`），**启动期通过扫描随包分发的 `data/*.json` 清单动态注册**，API/服务层仅接受已注册 ID（当前严格仅注册 `hygon_bw1100_144g` 与 `ascend_910b3_64g`，零占位，未注册值返回 `422`）。 |
| `HardwareProfile` | 理论域 | 平台物理规格与安全水位锚点；BW1100（`144GB/卡`、静态池 `0.86`、HBM 告警 `92%`）与 910B3（`64GB/卡`、静态池 `0.88`、HBM 告警 `92%`）。 |
| `Tier A / B / C / D` | 理论域 | 模型在目标平台上的理论可部署成熟度分级：`A` 官方/原厂直跑、`B` 标准兼容、`C` 降级受限、`D` 硬阻断（永不混入推荐）。 |
| `CuratedCatalogBundle` | 理论域 | 随仓库及发行包按平台只读分发的版本化策展知识包（JSON），携带 `schema_version`、`platform_id`、`catalog_version` 与 `catalog_sha256` 指纹。 |
| `BenchmarkRecord` | 理论域 | 标杆研究台账条目；区分内置 `curated` 与经 `LiveAlignmentBridge` 核验后收录的 `promoted`（保存不可变指标快照与源引用）。 |
| `EngineValidationRule` / `RuleFinding` | 核对域（复用既有契约） | 复用 `inferbench/ports/engine_rule_pack.py:13` 与 `inferbench/domain/study.py` 现有静态规则契约，按 `platform_id` 分派 `BW1100-R01..R08` 或 `ASCEND910B3-R01..R08`，与 `#compose`/`#studies` 预检共享同一规则实现。 |
| `AlignmentGapReport` | 核对域 | `LiveAlignmentBridge` 按 `platform_id` 单次只读采样的聚合对标报告（含 `aligned` / `opportunity` / `redline_breach` / `unverifiable` 分类统计）。 |

## 2. 设计原则与架构方案比选

*   不将静态 HTML 套入 `iframe`，也不将线上运维告警混入理论选型主界面；理论研究与现网核对在代码和信息架构上单向隔离。
*   多平台扩展由启动期清单注册表驱动，当前仅随包启用海光 BW1100 与华为 910B3；严禁在业务代码中硬编码平台 `Literal` 或散落 `if platform == ...` 分支，也严禁展示占位假平台。
*   显存/密度测算与场景推荐位于纯理论引擎；红线比对复用 `EngineValidationRule`，差距计算与标杆核验收录位于独立 `LiveAlignmentBridge`，两者物理分文件。
*   不引入前端构建链或额外强制第三方依赖（离线 HTML 导出在浏览器端零依赖 `Blob` 生成，避免 `pyproject.toml` `control` extra 引入 `jinja2` 及服务端存储型 XSS 面）。

### 2.1 双方案比选

| 维度 | 方案 A：每平台独立侧栏入口或静态页 | 方案 B：统一「最佳实践」入口 + 清单注册双平台切换 + 双域物理隔离（定选） |
|---|---|---|
| 侧栏简洁度 | 随平台增加不断膨胀 | 唯一一级入口 **`最佳实践`**（4 字对称），顶部标题栏右侧切换已启用平台 |
| 数据与扩展性 | 硬编码分散在各页面 JS 中 | 按平台分离的只读 JSON 策展包（`data/*.json` 启动期动态注册）+ 轻量 `bp_benchmark_links`（`platform_id` 隔离） |
| 理论纯洁度 | 易混入线上状态 | 理论 5 视图零集群运行时耦合、零告警噪音，始终聚焦场景最佳基线 |
| 线上联动与复用 | 无或重复建设规则引擎 | 独立 `LiveAlignmentBridge` 复用 `EngineValidationRule`，并承担实测标杆服务端核验收录 |
| Agent-First 契约 | 路由与工具易漂移 | **7 个 REST 端点 == 7 个 `tool_contract.json` 工具**（1:1 严格对齐，前端处理离线 HTML 导出与跳转 URL 构造） |

**决策**：采用 **方案 B**。

## 3. 产品功能架构与关键用户旅程（CUJs）

### 3.1 入口命名与信息架构（唯一入口 + 双平台切换 + 6 标准化子标签）

参照 `#offline` 集中式工作台模式，左侧边栏新增**唯一一级入口** **`#best-practices`**，对齐侧栏 4 字短名规范，最小桌面视口 `>= 1280px`：

*   **侧边栏入口（归入 `分析与知识` 分组）**：**`最佳实践`**（图标 `ic-nav-best-practices`）
*   **顶部全局面包屑**：**`最佳实践`**
*   **页面主标题 `<h1>`**：**`大模型推理最佳实践`**
*   **页面副标题**：`面向异构算力平台的场景选型、标杆研究台账与运维红线手册`（切至「现网实况核对」时为 `面向异构算力平台的现网配置核查与效能差距分析`）
*   **主标题右侧算力平台分段切换器（仅 2 项）**：
    *   `海光 BW1100`（`144GB · DCU` · `ic-plat-hygon` · Cobalt `#2563EB` 激活边框与锚点左饰条）
    *   `华为 910B3`（`64GB · NPU` · `ic-plat-ascend` · Cyan `#0284C7` 激活边框与锚点左饰条）

```text
#best-practices（入口：最佳实践 ｜ 主标题：大模型推理最佳实践 ｜ 平台切换：[海光 BW1100 | 华为 910B3]）
├── 顶部硬件规格锚点栏（单行紧凑，无线上告警数字杂糅；左饰条随平台色变化）
│   ├── BW1100：海光 BW1100 (gfx938 / NMZ) · 单卡 144GB ｜ 单 NUMA 4卡 576GB ｜ 整机 8卡 1152GB · v2026.12 · 20 款单机模型
│   ├── 910B3 ：华为 910B3 (Atlas 800I A2 · CANN 9.3) · 单卡 64GB ｜ 半机 4卡 256GB ｜ 整机 8卡 512GB · v2026.12 · 13 款单机模型
│   └── 右侧动作：对比篮 (N，按当前平台隔离) · 导出离线 HTML（纯前端 Blob 零依赖生成）
│
├── 6 子标签导航栏（1px 细竖线分隔前 5 项基准视图与第 6 项现网核对视图）
│   ├── Tab 1：场景选型 —— 平台专属场景(8/6) + 目标卡数档位(1/2/4/8) + 二维帕累托气泡选型图 + Top 3 + Tier D 拦截
│   ├── Tab 2：适配图鉴（20 / 13）—— 检索 + Tier A/B/C/D + 架构/排序 + 卡片网格
│   ├── Tab 3：对比工作台 —— 模型选型二维帕累托前沿气泡全景图 + 多对多(2–8款)雷达/柱状/矩阵 + 1v1 蝴蝶对决
│   ├── Tab 4：标杆研究（6 / 4）—— 实证专题 + 矢量增益图 + 收录已验证实测标杆
│   ├── Tab 5：运维红线手册 —— 量化/KV/矩阵真值表 + 内核/CANN/图捕获基线 + 标准模板
│   ├── ｜（竖线分隔）
│   └── Tab 6：现网实况核对 —— 对照当前平台在线服务或离线镜像的红线核查与差距分析
│
└── 统一右侧滑出抽屉：模型工程详情 & 启动脚本（480px）
    ├── 平台单卡显存与 KV 余量账本（144GB 或 64GB）+ 8 卡整机密度测算
    ├── 架构/模态/基准分或官方支持依据 + 标杆研究摘要卡
    ├── 选型价值 + 阻断纠偏 + 深色终端启动脚本（一键复制）
    ├── [基准操作]：复制完整启动脚本 · 1v1 对决 · 加入对比篮
    └── ── 现网验证联动 ──：查看现网服务差距 · 预填验真压测 (#compose) · 发起 A/B 对照 (#studies)
```

### 3.2 关键用户旅程（CUJs）

*   **CUJ 1 — 平台切换与场景选型**：用户从侧栏 **`最佳实践`** 进入，在标题右侧切换 **`海光 BW1100`** 或 **`华为 910B3`**；页面基于已缓存策展包本地切换锚点栏、场景卡片、目标卡数档位（`1 / ≤2 / ≤4 / ≤8` 卡，单卡 `144GB` 或 `64GB` 自动重算）与对比篮作用域，联动刷新**模型选型二维帕累托前沿气泡图**（X 轴对数推理成本、Y 轴场景综合智能、气泡面积为综合推理性能），产出 Top 3 推荐方案与被剥离前沿的 Tier D 拦截说明。
*   **CUJ 2 — 图鉴筛选与多维对比论证**：用户在「适配图鉴」按 `Tier`、架构、综合智能/成本/性能或权重关键词筛选当前平台模型，送入「对比工作台」完成多对多（模型选型二维帕累托前沿气泡全景图 + 雷达/分组柱状/属性矩阵）或 1v1 蝴蝶图对决（禁止跨平台混篮对比）。
*   **CUJ 3 — 标杆研究复盘与实测收录**：用户在「标杆研究」浏览对应平台的实证专题与矢量图表；经门禁验证通过的新 `Study` / `Experiment` / 离线镜像批次可经人工确认由服务端核验后收录入台账。
*   **CUJ 4 — 现网实况核对与效能差距收敛**：用户点击竖线右侧 **`现网实况核对`**，系统按当前 `platform_id` 只读匹配在线节点/服务（或切换至某离线镜像批次）并执行对应红线规则（`BW1100-R01..R08` 或 `ASCEND910B3-R01..R08`），展示「现网实况 → 差距与预期改善 → 理论目标基线」，并在浏览器端一键构造 URL 带参跳转 `#studies` 或 `#compose`。
*   **CUJ 5 — 离线降级、纯前端 HTML 导出与 Agent 对等调用**：离线环境或未纳管对应平台节点时，前 5 视图 100% 完整可用，现网核对接口优雅返回 `cluster_detected=false`（离线缺失信号标 `UNVERIFIABLE`）；支持浏览器端基于缓存 JSON 零依赖生成严格转义的自包含离线单文件 HTML 报告；AI Agent 可通过 7 个平台参数化 REST API / `tool_contract.json` 工具对等调用。

## 4. 领域模型与纯函数核心引擎（`inferbench/domain/`）

严格保持 `domain/` 零框架、零 I/O 依赖，理论域与核对域按文件物理分离。

### 4.1 纯理论域模型、清单 Schema 与三维选型综合算法

*   `inferbench/domain/best_practices.py`：
    *   `PlatformId = NewType("PlatformId", str)`（合法集合由启动期加载的 `data/*.json` 清单决定，当前严格为 `{"hygon_bw1100_144g", "ascend_910b3_64g"}`）。
    *   不可变 `@dataclass(frozen=True)` 定义 `TierCode`、`PlatformDescriptor`（`platform_id`, `display_name`, `short_label`, `vendor`, `card_hbm_gb`, `accent_token`, `icon_id`）、`HardwareProfile`（含 `perf_baseline_g_card`, `perf_baseline_g_inst`, `perf_baseline_tpot_ms`, `perf_baseline_ttft_ms` 平台性能基准锚点）、`CapabilityPillars`（`aa_index`, `s500_accuracy_pct`, `coding_score`, `agent_score`, `non_hallucination_pct`, `token_conciseness`）、`ServingPerformancePrior`（`steady_goodput_tok_s`, `ttft_p95_ms`, `tpot_p95_ms`, `kv_pool_m_tokens`, `host_offload_gb`, `paper_claim_cost_card_h`）、`ModelPracticeEntry`、`ScenarioProfile`、`EmpiricalCase`、`BenchmarkRecord`（`origin: "curated" | "promoted"`、`source_available: bool = True`）、`VramDensityLedger`、`InferenceCostBreakdown`、`CompositePerformanceScore`、`ParetoBubblePoint`、`ParetoBubbleView`、`RecommendationRequest`（含 `platform_id`）/ `RecommendationResult`、`CuratedCatalogBundle`。
*   **`CuratedCatalogBundle` JSON 清单 Schema 契约**（`inferbench/adapters/best_practices/data/<platform_id>.json`）：
    ```json
    {
      "schema_version": "1.0",
      "catalog_version": "2026.12",
      "platform": {
        "platform_id": "hygon_bw1100_144g",
        "display_name": "海光 BW1100",
        "short_label": "144GB · DCU",
        "vendor": "hygon",
        "card_hbm_gb": 144,
        "accent_token": "--accent",
        "icon_id": "ic-plat-hygon"
      },
      "hardware_profile": {
        "cards_per_node": 8,
        "cards_per_numa": 4,
        "safe_static_fraction": 0.86,
        "hbm_warn_pct": 85.0,
        "hbm_critical_pct": 92.0,
        "perf_baseline_g_card": 220.0,
        "perf_baseline_g_inst": 480.0,
        "perf_baseline_tpot_ms": 28.0,
        "perf_baseline_ttft_ms": 480.0
      },
      "models": ["ModelPracticeEntry (含 capability_pillars & serving_performance_prior)..."],
      "scenarios": ["ScenarioProfile..."],
      "empirical_cases": ["EmpiricalCase..."],
      "runbook_sections": [{"section_id": "...", "title": "...", "items": []}]
    }
    ```
    加载器启动时校验全部必填顶层键、确认文件名 stem 与 `platform.platform_id` 一致并计算只读 `catalog_sha256` 指纹。
*   `inferbench/domain/best_practices_engine.py`（仅依赖标准库 `math`，严格满足**无秩反转 Rank-Reversal-Free**——增删候选模型不改变既有模型坐标与气泡半径）：
    1. `compute_vram_and_density_ledger(entry, hw) -> VramDensityLedger`：`Tier D` 返回 `instances_per_node=0`；其余按平台 `hw.safe_static_fraction`（BW1100 `0.86`、910B3 `0.88`）与 `floor(cards_per_node / cards)` 计算 KV 余量与节点排布提示。
    2. `recommend_models(catalog, req) -> RecommendationResult`：按 `allowed_tiers`（永不含 `D`）、`max_cards`、`strict_license`、`ctx_200`、`req_modalities` 过滤，结合场景权重计算推荐分（上限 `99`）并输出 Top 3 与 `paper_trap_ids` 拦截说明。
    3. `compute_composite_intelligence(entry, weights=(0.35, 0.25, 0.25, 0.15), rho=0.5) -> float`（**纵向 Y 轴：四支柱 CES 综合智能指数 $\mathcal{I}_{\text{comp}} \in [0, 100]$**）：
       *   **四项正交能力支柱**（对齐 Artificial Analysis Intelligence Index v5.1 与 InferBench `builtin_intelligence_500` 八维防降智题库）：
           *   通用推理与学科通识 $S_{\text{reason}}$（默认 $w_1=0.35$）：外部推理锚点折算 $S_{\text{AA}}(\text{AA}) = 22 + 76 \cdot \operatorname{clip}\!\left(\frac{\text{AA} - 10.0}{31.5},\; 0.04,\; 1.0\right)^{0.82}$；若条目含已核验的 `builtin-500-v1` 八维准确率 $S_{500}$，收缩融合为 $S_{\text{reason}} = 0.72\,S_{\text{AA}} + 0.28\,S_{500}$，否则取 $S_{\text{AA}}$。
           *   代码工程与算法合成 $S_{\text{code}}$（默认 $w_2=0.25$）：锚定 `FrontierCode-AA 2.0` / `SWE-bench Verified` / `LiveCodeBench v6` / `code_generation`。
           *   工具规划与终端 Agent $S_{\text{agent}}$（默认 $w_3=0.25$）：锚定 `Terminal-Bench 4.1` / `AutomationBench` / `tool_planning` & `context_retrieval`。
           *   事实抗幻觉与契约确定性 $S_{\text{calib}}$（默认 $w_4=0.15$）：可部署模型取 $0.75\,H_{\text{non\_hallucination}} + 0.25\,\operatorname{clip}(R_{\text{ready}}, 50, 98)$；`Tier D` 直接取 $H_{\text{non\_hallucination}}$。
       *   **CES $\rho = 0.5$ 平方根广义均值聚合**（替代完全可补偿的算术平均，防止重度幻觉或契约失效被单项高分掩盖）：
           $$\mathcal{I}_{\text{comp}}(\mathbf{w}) = \left( \sum_{k \in \{\text{reason, code, agent, calib}\}} w_k \cdot \max(S_k,\; 1.0)^{0.5} \right)^{2}, \quad \sum_k w_k = 1$$
           支持按场景自适应切换权重配置：`均衡综合 [0.35, 0.25, 0.25, 0.15]`、`研发 Coding & Agent [0.22, 0.34, 0.32, 0.12]`、`严谨抗幻觉 RAG [0.25, 0.15, 0.15, 0.45]`、`轻量高频辅助 [0.30, 0.20, 0.20, 0.30]`。
    4. `compute_inference_cost(entry, hw, card_hourly_tco=None) -> InferenceCostBreakdown`（**横向 X 轴：私有集群三维物理推理成本 $\mathcal{C}_{\text{eff}}$，单位 `等效卡时 / 1M tok`，$\log_{10}$ 对数刻度，越左越省**）：
       $$\mathcal{C}_{\text{eff}}(m) = \frac{N_{\text{eff}}(m) \times 10^6}{3600 \times G_{\text{goodput}}(m) \times U_{\text{eff}}(m)} \times \nu_{\text{verb}}(m)$$
       *   等效硬件占用 $N_{\text{eff}}(m) = N_{\text{cards}}(m) + 0.25 \cdot \frac{M_{\text{host\_offload\_gb}}(m)}{128}$，将加速卡与主机内存/2MiB THP 静态表卸载统一折算为服务器等效卡配额。
       *   拓扑与 KV 有效利用率 $U_{\text{eff}}(m) = \eta_{\text{topo}}(N_{\text{cards}}) \cdot \eta_{\text{kv}}(m)$：$\eta_{\text{topo}} \in \{1\text{卡}: 1.00,\; 2\text{卡}: 0.95,\; 4\text{卡}: 0.90,\; 8\text{卡}: 0.82\}$，$\eta_{\text{kv}}(m) = \min\!\left(1.0,\; 0.76 + 0.24 \cdot \min\!\left(1.0,\; \frac{M_{\text{kv\_avail}}}{0.30 \cdot N_{\text{cards}} \cdot M_{\text{card}}}\right)\right)$；$G_{\text{goodput}}(m)$ 为标准 `8K/32K` 混合负载稳态 SLO 有效吞吐（`tok/s`）。
       *   等效任务思维链冗余系数 $\nu_{\text{verb}}(m) = 1 + 0.35 \cdot \frac{100 - C_{\text{concise}}(m)}{100}$，量化完成同等复杂度任务的隐式思维链 Token 膨胀开销。
       *   **TCO 单价平移不变性**：乘以可选单卡时 TCO 基准 `card_hourly_tco`（`¥/卡时`）即可折算 `¥ / 1M tok`，在 $\log_{10}$ 横轴上为常数平移 $+\log_{10} c_{\text{card,hr}}$，**不改变帕累托前沿几何形态与支配关系**。`Tier D` 阻断模型以 `paper_claim_cost_card_h` 标出纸面宣称幽灵坐标并剥离前沿。
    5. `compute_composite_performance(entry, hw) -> CompositePerformanceScore`（**气泡圆面积：无秩反转综合推理性能指数 $\mathcal{P}_{\text{comp}} \in [0, 100]$**）：
       *   复用 `inferbench/adapters/analysis/scoring_engine.py:284-291` 无秩反转对数双曲正切效用 $u_{\max}(x; b, k) = 58 + 42\tanh(\ln(x/b)/k)$、$u_{\min}(x; b, k) = 58 + 42\tanh(\ln(b/x)/k)$，合成四项服务性能分量：
           *   有效吞吐效能 $P_{\text{tput}}$（权重 `0.35`）：$0.55\,u_{\max}(g_{\text{card}}; b_{g,\text{card}}, 0.55) + 0.45\,u_{\max}(G_{\text{goodput}}; b_{G,\text{inst}}, 0.65)$（BW1100 基准 `220 / 480 tok/s`；910B3 基准 `340 / 520 tok/s`），兼顾单卡效率与大实例总吞吐，避免与 X 轴单卡成本完全共线；
           *   流式生成延迟 $P_{\text{tpot}}$（权重 `0.30`）：$u_{\min}(\text{TPOT}_{P95}; b_{\text{tpot}}, 0.48)$（BW1100 `28 ms`；910B3 `24 ms`）；
           *   首字响应延迟 $P_{\text{ttft}}$（权重 `0.20`）：$u_{\min}(\text{TTFT}_{P95}; b_{\text{ttft}}, 0.60)$（BW1100 `480 ms`；910B3 `360 ms`）；
           *   长稳 KV 并发池与算子就绪度 $P_{\text{kv}}$（权重 `0.15`）：$0.55\,u_{\max}(M_{\text{KV,Mtok}}; 4.5, 0.75) + 0.45\,R_{\text{ready}}$。
       *   **SLO 门禁乘子与加权几何合成**：$\mathcal{P}_{\text{comp}} = \Phi_{\text{SLO}} \cdot P_{\text{tput}}^{0.35} P_{\text{tpot}}^{0.30} P_{\text{ttft}}^{0.20} P_{\text{kv}}^{0.15}$，其中满足 `TPOT P95 <= 45ms` 且 `TTFT P95 <= 1000ms` 取 $\Phi_{\text{SLO}} = 1.00$，否则取 `0.76`（`Tier D` 固定 `0.0`）。
       *   **面积比例半径映射（严禁用半径线性映射）**：$r(\mathcal{P}_{\text{comp}}) = \sqrt{r_{\min}^2 + \operatorname{clip}\!\left(\frac{\mathcal{P}_{\text{comp}} - 18}{78},\; 0,\; 1\right)\cdot(r_{\max}^2 - r_{\min}^2)}$（对比工作台大图 `7.5–24.5px`；场景选型紧凑图 `6.5–19.5px`）。
    6. `compute_model_selection_pareto(entries, hw, allowed_tiers, max_cards, weights) -> ParetoBubbleView`：
       *   从准入集合 $\mathcal{E}$（`tier in allowed_tiers` 且永不含 `Tier D`，`cards <= max_cards`）提取 **2D 成本-智能帕累托前沿 $\mathcal{F}_{\text{2D}}$**（最小化 $\mathcal{C}_{\text{eff}}$、最大化 $\mathcal{I}_{\text{comp}}$）；
       *   计算**帕累托性价比黄金拐点 $m^\star = \arg\max_{i \in \mathcal{F}_{\text{2D}}} (\tilde{y}_i - \tilde{x}_i)$**（$\tilde{x}_i$ 在 $\log_{10}\mathcal{C}$ 归一化、$\tilde{y}_i$ 在 $\mathcal{I}$ 归一化；BW1100 自动锁定 `Qwen4-35B-A3B`，910B3 自动锁定双卡 `Qwen4-35B-A3B (W4A8)` / 单卡 `Qwen3-8B (W8A8)`）；
       *   识别纳入 $\mathcal{P}_{\text{comp}}$ 的 **3D 性能非支配补充集 $\mathcal{F}_{\text{3D}} \setminus \mathcal{F}_{\text{2D}}$**（如 `GLM-5.3-Flash` 8 卡高预填充大池、单卡 `Qwen3.8-27B`），防止高吞吐/低延迟特化模型被误判为纯劣势方案。

### 4.2 核对域模型与复用 `EngineValidationRule` 的双平台红线规则集

*   `inferbench/domain/alignment_bridge.py`：
    *   枚举：`AlignmentStatus`（`ALIGNED` / `OPPORTUNITY` / `REDLINE_BREACH` / **`UNVERIFIABLE`**）、`FindingSeverity`（`PASS` / `WARN` / `BLOCK` / **`UNVERIFIABLE`**）。凡离线镜像 `mirror.db` 缺失宿主机探针/进程树/内存信号时，必须显式输出 `UNVERIFIABLE`，严禁默认回退为 `ALIGNED` 造成误放行。
    *   模型：`AlignmentGapItem`、`AlignmentGapReport`（统一使用 **`platform_id`** + `vendor: str`、`source_mode: "live" | "mirror_batch"`、`cluster_detected`、`detected_node_count`、`detected_card_count`、`aligned_count`、`opportunity_count`、`breach_count`、`unverifiable_count`、`items`、`audited_at`）。
    *   **复用既有规则协议**：全部可机检静态 CLI/环境变量红线直接实现 `inferbench/ports/engine_rule_pack.py:EngineValidationRule`（`validate_static(cli_params, effective_server_info) -> list[RuleFinding]`），在 `evaluate_live_alignment(...)` 中与拓扑/遥测规则组合，确保 `#compose`、`#studies` 预检与 `#best-practices` 现网核对共享同一份红线实现。

#### 海光 BW1100 红线规则（`BW1100-R01..R08`）

| 规则 ID | 级别 | 检查方式与离线可观测性 | 触发条件 | 理论目标方向与预期改善 |
|---|---|---|---|---|
| `BW1100-R01` | `BLOCK` | 自动机检（在线 + 镜像） | `NMZ`/BW1100 常规或 MLA 模型配置 `kv_cache_dtype == fp8_e5m2` | 改为 `fp8_e4m3`（vLLM 稀疏 MLA 用 `fp8_ds_mla`），避免照搬 BW1000 参数 |
| `BW1100-R02` | `BLOCK` | 自动机检（在线 + 镜像） | `Muse Glimmer 1.5` 或混合 SWA 架构启用 `fp8*` / `nvfp4` KV | 锁定 `--kv-cache-dtype auto`（原生 BF16），防 ROCm `aiter` 静默输出错乱 |
| `BW1100-R03` | `BLOCK` | 自动机检（在线 + 镜像） | DeepSeek-V4/V4.1 启用 `DSPARK` 但省略 `block_size` 或 `cuda_graph_max_bs < (b + 1) * C`（其中 `b` 为投机草稿 `block_size`，`C` 为最大并发序列数 `max_running_requests`） | 显式传入 `block_size=2`（或 `3`）并调高 `cuda_graph_max_bs >= (b + 1) * C`（如 `64`），消除尾延迟尖刺 |
| `BW1100-R04` | `BLOCK` | 自动机检（在线 + 镜像） | `mem_fraction_static > 0.92` 或实测单卡 HBM 峰值 `> 92%`（对齐 `IB_THRESHOLDS` 严重告警红线） | 回退至 `0.85–0.88`（多模态 `0.84`）、主机卸载或双半机拆分，保障稳态 TPOT |
| `BW1100-R05` | `BLOCK` | 自动机检（在线 + 镜像；缺设备映射标 `UNVERIFIABLE`） | 基于 `inferbench/domain/topology.py`：将 `InferenceServiceInstance.physical_device_indices` 映射至 `HardwareFabric.devices[idx].numa_node`（校验 `HardwareFabric.numa_nodes`），`2` 卡或 `4` 卡实例跨越 `> 1` 个不同 `numa_node` | 按单 `numa_node` 重绑卡槽（如全落 `0..3` 或 `4..7`），消除跨 Socket 同步尾延迟 |
| `BW1100-R06` | `WARN` | 自动机检（在线 + 镜像） | GLM-5.3 / DeepSeek-V4 系列缺失 `--reasoning-parser` 或 `--tool-call-parser` | 补齐匹配 parser，Tool Call 合格率收敛至 `100%` 且 `tag_leak == 0` |
| `BW1100-R07` | `WARN` | 自动机检（在线 + 镜像） | 3B 级超稀疏 MoE（如 `Qwen4-35B-A3B`）配置 `TP >= 4` | 切回 `4×(TP2+EP2)` + PLE 驻卡（或单卡 `TP1`）并前置 `sglang-router`，提升单卡吞吐 |
| `BW1100-R08` | `WARN` | S0 报告自动机检（镜像缺 S0 标 `UNVERIFIABLE`）+ K8s 运维手册核查清单 | 节点最新 S0 预检报告检出 PCIe ACS 未关或缺失 `iommu=pt`；运维手册另行核查 K8s Pod `limits.memory >= 128Gi` 与 `strategy.type: Recreate` | 离峰开启 `iommu=pt`、关闭 PCIe ACS，并补齐 K8s 内存上限与 `Recreate` 策略 |

#### 华为 910B3 红线规则（`ASCEND910B3-R01..R08`）

| 规则 ID | 级别 | 检查方式与离线可观测性 | 触发条件 | 理论目标方向与预期改善 |
|---|---|---|---|---|
| `ASCEND910B3-R01` | `BLOCK` | 自动机检（在线 + 镜像） | 910B3 加载 950DT 专用 `-mxfp` 权重，或加载 W4A8/W8A8 缺失 `--quantization ascend` | 切换 A2/A3 官方量化权重并显式补齐 `--quantization ascend`，防止误按 BF16 加载 OOM |
| `ASCEND910B3-R02` | `BLOCK` | 自动机检（在线 + 镜像） | `DECODE_GRAPH_SIZES` / `cudagraph_capture_sizes` 上限 `< MAX_NUM_SEQS` | 将图捕获桶上限扩至 `>= MAX_NUM_SEQS`（如 `48`），避免高并发回退 eager 导致吞吐下降 |
| `ASCEND910B3-R03` | `BLOCK` | 自动机检（在线 + 镜像） | 单卡 HBM 峰值 `> 92%`；或在多卡/MoE/长上下文（`TP >= 2` 或 `max_model_len >= 32768`）场景配置 `gpu_memory_utilization >= 0.90`（单卡 `TP == 1` 且参数量 `<= 10B` 的短上下文辅助小模型允许 `<= 0.90`，与既有 `1224-dsh04` 模板一致） | 多卡与长上下文回退至 `0.85–0.88`，预留 `npu_top_k_top_p` 采样临时显存安全裕量 |
| `ASCEND910B3-R04` | `BLOCK` | 自动机检（在线 + 镜像） | 2×910B3 Qwen4 误传 `--mamba-cache-mode align` 或 MTP method 与镜像不匹配 | 删除不支持参数并锁定镜像核验的 `qwen4_exp_mtp`，确保冷启动与投机解码路径可靠 |
| `ASCEND910B3-R05` | `BLOCK` | 在线进程/HBM 基线机检（离线镜像缺进程树标 `UNVERIFIABLE`）+ 冷启动运维手册 SOP | 重启后拓扑进程快照检出孤儿 `VLLM::Worker` / `EngineCore` 占卡（未回落空闲 HBM 基线即启动） | 按 `[v]llm serve` / `[V]LLM::Worker` / `[E]ngineCore` 清理并核验空闲 HBM 后再冷启动 |
| `ASCEND910B3-R06` | `WARN` | 自动机检（在线 + 镜像） | 交互/辅助场景运行 Qwen3/Qwen4 未关闭思考模式（漏传 `enable_thinking:false` 或误用 `preserve_thinking:false`）或未兼容 `reasoning` 字段 | 统一传 `chat_template_kwargs: {"enable_thinking": false}` 并兼容 `reasoning` 字段，降低 TTFT/TPOT 虚高 |
| `ASCEND910B3-R07` | `WARN` | 自动机检（在线；主机可用内存未知标 `UNVERIFIABLE`） | 2×910B3 运行 `max_model_len >= 131072` 未启用 `ENGRAM_CPU_OFFLOAD=1` 且宿主机可用内存 `free_ram_gib >= 64` | 开启 CPU 卸载（约占 `20.5–41GB` Host RAM），释放单卡 HBM 给 KV Cache 池 |
| `ASCEND910B3-R08` | `WARN` | 在线容器环境指纹机检（离线镜像缺环境快照标 `UNVERIFIABLE`）+ 运维手册核查清单 | 容器 `runtime_config` / `docker exec` 缺失 CANN/IR/ATB `set_env.sh` 或关键 NPU 环境变量（`HCCL_OP_EXPANSION_MODE=AIV` / `PYTORCH_NPU_ALLOC_CONF=expandable_segments:True` / `TASK_QUEUE_ENABLE=1`） | 补齐环境加载与通信/分配器参数，消除未继承主进程环境导致的运行时报错与性能劣化 |

## 5. Ports / Adapters / SQLite 持久化与离线打包

### 5.1 解耦应用服务与 ISP Ports（严守 Clean Architecture 单向依赖）

*   `inferbench/ports/best_practices.py`：`BestPracticesCatalogPort`（`list_platforms()`、`list_platform_ids()`、`load_catalog(platform_id)`）、`BestPracticesBenchmarkStorePort`（全部查询/写入/删除接口统一以 **`platform_id`** 隔离）。
*   `inferbench/adapters/best_practices/catalog_loader.py`：启动期扫描 `inferbench/adapters/best_practices/data/*.json`，逐包执行 Schema 校验、注册已启用 `platform_id` 集合（当前仅 `hygon_bw1100_144g` 与 `ascend_910b3_64g`）、计算 `catalog_sha256` 并只读缓存。
*   `inferbench/adapters/storage/best_practices_sqlite.py`：接收 `db_path=repo.db_path` 与共享写锁 `write_lock=repo.write_lock`（`inferbench/adapters/storage/sqlite_repo.py:86-88`），复用现有 `inferbench.db` WAL 连接与串行化写保护。
*   **纯理论服务** `inferbench/application/best_practices_catalog_service.py`：仅注入 `BestPracticesCatalogPort` 与 `BestPracticesBenchmarkStorePort`（只读查询与属主删除），**零导入**任何集群/节点/拓扑/遥测服务。
*   **现网核对与实测收录服务** `inferbench/application/live_alignment_bridge.py`：严守 `FORBIDDEN_IMPORTS["application"]`（不直接导入 `adapters`），仅注入 ISP 端口与应用服务——`BestPracticesCatalogPort`、`BestPracticesBenchmarkStorePort`、`ExperimentRepoPort`、`StudyRepoPort`、`InferenceServiceRegistry`、`TopologyService`、`TelemetryStorePort` / `NodeTelemetryRepoPort` 与 `OfflineSnapshotStorePort`（用于 `source="mirror_batch"`）：
    *   `build_alignment_report(platform_id, source, batch_id) -> AlignmentGapReport`：按平台 `vendor`（`hygon` / `ascend`）过滤在线或镜像节点与服务，组合 `EngineValidationRule` 静态检查与拓扑/遥测规则，缺失信号标 `UNVERIFIABLE`。
    *   `promote_verified_benchmark(req, actor) -> BenchmarkRecord`：服务端核验 `source_id` 存在性、平台匹配、`PASS` 门禁或已完成 Study 裁决以及调用者权限（源创建者或 `admin`），将经核验的核心指标固化至不可变 `metrics_json` 快照后落库；若后续关联的 `mirror_batch` 被删除或 GC，已收录标杆保持不可变可读并在查询时标注 `source_available=false`。

### 5.2 SQLite 迁移（`009_best_practices.sql` 与分阶段落地）

*   **阶段 1（只读核心 MVP）**：目录查询、场景选型、纯前端离线 HTML 导出与现网核对报告均不依赖 `bp_benchmark_links` 写入，零写入即完整可用。
*   **阶段 2（实测标杆持久化）**：新增轻量标杆索引表，统一使用 `platform_id` 列隔离双平台，并在 `inferbench/adapters/storage/sqlite_repo.py`（L67–127）注册 `_MIGRATION_009 = Path(__file__).resolve().parent / "migrations" / "009_best_practices.sql"` 于 `SqliteExperimentRepo._init_schema()` 内顺序执行：

```sql
CREATE TABLE IF NOT EXISTS bp_benchmark_links (
    link_id       TEXT PRIMARY KEY,
    platform_id   TEXT NOT NULL,
    model_id      TEXT NOT NULL,
    source_type   TEXT NOT NULL CHECK (source_type IN ('study', 'experiment', 'mirror_batch')),
    source_id     TEXT NOT NULL,
    title         TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    metrics_json  TEXT NOT NULL DEFAULT '{}',
    verdict_badge TEXT NOT NULL DEFAULT '',
    created_by    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (platform_id, model_id, source_type, source_id)
);
CREATE INDEX IF NOT EXISTS idx_bp_benchmark_platform_model
    ON bp_benchmark_links (platform_id, model_id, created_at DESC);
```

### 5.3 打包、边界守护与发行清单同步

*   `pyproject.toml`（`include-package-data = false`）：在 `[tool.setuptools].packages` 新增 `"inferbench.adapters.best_practices"`，在 `[tool.setuptools.package-data]` 新增 `"inferbench.adapters.best_practices" = ["data/*.json"]`；**不新增** `jinja2` 或任何第三方依赖。
*   `inferbench/adapters/packaging/offline_kit_builder.py`（L77–155）：在 `CONTROL_PLANE_REQUIRED_PATHS` 登记完整仓库相对路径：
    *   `"inferbench/adapters/best_practices/__init__.py"`
    *   `"inferbench/adapters/best_practices/catalog_loader.py"`
    *   `"inferbench/adapters/best_practices/data/hygon_bw1100_144g.json"`
    *   `"inferbench/adapters/best_practices/data/ascend_910b3_64g.json"`
    *   `"inferbench/adapters/storage/migrations/009_best_practices.sql"`
    *   `"inferbench/interfaces/web_ui/app-best-practices.js"`
    *   `"inferbench/interfaces/web_ui/app-best-practices-views.js"`
    *   `"inferbench/interfaces/web_ui/app-best-practices-bridge.js"`
*   `tests/inferbench/test_clean_architecture_boundaries.py`：将新增 Python 与 JS 模块纳入 `<= 800 LOC` 守护清单。

## 6. Control API、RBAC、Agent Skills、Web UI 与视觉规范

### 6.1 Control API（`routes_best_practices.py` — 7 端点与工具契约 1:1 对齐）

离线 HTML 报告导出（前端基于缓存 JSON 经 `escapeHtml` + `Blob` 零依赖下载，消除服务端 `jinja2` 依赖与存储型 XSS 风险）与 `#compose`/`#studies` 跳转预填 URL 构造均归属纯前端展示逻辑，不再占用后端 REST 路由。所有接受 `platform_id` 的端点默认值为 `"hygon_bw1100_144g"`，并校验其属于启动期注册清单（未知平台返回 `422`）。路由通过 `inferbench/interfaces/control_api/schemas.py`、`service.py` 与 `app.py`（`create_app`）接入。

| 所属域 | 方法与路径 | 鉴权与离线守卫 | 请求/错误码契约 |
|---|---|---|---|
| **理论域** | `GET /v1/best-practices/platforms` | 登录用户（在线 + 离线可用） | 返回启动期已注册算力平台元信息（当前为海光 BW1100 与华为 910B3）。 |
| **理论域** | `GET /v1/best-practices/catalog?platform_id=` | 登录用户（在线 + 离线可用） | 返回只读策展包与 `catalog_sha256`，支持 `ETag` / `If-None-Match` → `304`；未知平台 `422`。 |
| **理论域** | `POST /v1/best-practices/recommend` | 登录用户（在线 + 离线可用） | `BestPracticeRecommendRequest`（`platform_id`, `scenario_id`, `max_cards`, `strict_license`, `ctx_200`, `req_modalities`）；返回 Top 3 与 Tier D 拦截；参数非法 `422`。 |
| **理论域** | `GET /v1/best-practices/benchmarks?platform_id=` | 登录用户（在线 + 离线可用） | 查询指定平台已收录标杆并附带 `source_available` 状态；未知平台 `422`。 |
| **核对域** | `POST /v1/best-practices/benchmarks` | 源创建者或管理员 + `X-Actor`；**离线模式 `409 OFFLINE_MODE_UNSUPPORTED`** | `PromoteBenchmarkRequest` 经 `LiveAlignmentBridge.promote_verified_benchmark` 校验后写入；源不存在 `404`、非属主 `403`、重复或未过门禁 `409`。 |
| **理论域** | `DELETE /v1/best-practices/benchmarks/{link_id}` | 创建者或管理员 + `X-Actor`；**离线模式 `409 OFFLINE_MODE_UNSUPPORTED`** | 移除已收录标杆；不存在 `404`、非属主 `403`。 |
| **核对域** | `GET /v1/best-practices/live-alignment/report?platform_id=&source=live\|mirror_batch&batch_id=` | 登录用户（在线 + 离线可用） | `source=live` 在无对应平台节点或 `runtime_mode == "offline"` 时返回 `cluster_detected=false`；指定 `batch_id` 不存在返回 `404`；离线缺失信号项标 `UNVERIFIABLE`。 |

### 6.2 `tool_contract.json` 与 `test_agent_skills_sync.py` 全量同步清单

**7 个 REST 路由与 7 个 `tool_contract.json` 工具保持严格 1:1 映射**（在现有 `109` REST / `119` 总计基础上增至 **`116` REST / `126` 总计**，不向 `INTERNAL_OR_STREAM_ROUTES` 新增例外，保持现有 **11 个 Skills** 不扩张）：

| 工具名 | 绑定路由 | 归属既有 Skill | 权限集合 |
|---|---|---|---|
| `list_best_practice_platforms` | `GET /v1/best-practices/platforms` | `inferbench-loadgen` | 登录用户 |
| `get_best_practices_catalog` | `GET /v1/best-practices/catalog` | `inferbench-loadgen` | 登录用户 |
| `recommend_best_practice_models` | `POST /v1/best-practices/recommend` | `inferbench-loadgen` | 登录用户 |
| `list_best_practice_benchmarks` | `GET /v1/best-practices/benchmarks` | `inferbench-study` | 登录用户 |
| `promote_best_practice_benchmark` | `POST /v1/best-practices/benchmarks` | `inferbench-study` | `owner_or_admin_tools` |
| `delete_best_practice_benchmark` | `DELETE /v1/best-practices/benchmarks/{link_id}` | `inferbench-study` | `owner_or_admin_tools` |
| `get_best_practices_live_alignment_report` | `GET /v1/best-practices/live-alignment/report` | `inferbench-observability` | 登录用户 |

编码提交时必须同步更新以下被 `tests/inferbench/test_agent_skills_sync.py` 守卫的文件：
1. `tests/inferbench/test_agent_skills_sync.py`：向 `_control_api_routes()`（L92–104）加入 `"routes_best_practices.py"`，更新 `109 -> 116` / `119 -> 126` 计数、更新 `expected_owner_routes` 与 `owner_or_admin_tools`，并确保 OpenAPI query/body 参数名与 `tool_contract.json` 一致；
2. `.agents/skills/{inferbench-loadgen,inferbench-study,inferbench-observability}/SKILL.md`；
3. `.agents/AGENTS.md`、`AGENTS.md`、`README.md`、`docs/architecture/inference-optimization/inferbench-agent-skills.md` 及 `docs/assets/agent-skills-map.svg` 中的工具总数与路由引用。

### 6.3 Web UI 拆分与 `<= 800 LOC` 拆分约束

因 `app-workspace.js`（`799 LOC`）与 `app-core.js`（`798 LOC`）紧贴 `800 LOC` 门禁，接入 `#best-practices` 前须先按 [whole-site-ux-redesign.md](whole-site-ux-redesign.md) §6 从 `app-workspace.js` 迁出命令面板与交接辅助函数，再拆分为 **3 个职责正交、每文件 `<= 650 LOC` 的原生 JS 模块**（在 `index.html` 中位于 `app-core.js` 之后、`app-workspace.js` 与 `app.js` 之前加载，使用 `tokens.css` 与 `escapeHtml`，仅面向 `>= 1280px` 桌面屏）：

*   `inferbench/interfaces/web_ui/app-best-practices.js`：壳层状态、双平台分段切换器（按 `platform_id` 隔离对比篮缓存）、6 子标签路由、目录 `ETag` 缓存及纯前端 `Blob` 离线 HTML 导出（严格转义）。
*   `inferbench/interfaces/web_ui/app-best-practices-views.js`：场景选型、适配图鉴与 `480px` 脚本抽屉、对比工作台（雷达/帕累托/柱状/蝴蝶图）、标杆研究与运维红线手册渲染。
*   `inferbench/interfaces/web_ui/app-best-practices-bridge.js`：按需加载的「现网实况核对」视图、标杆收录确认弹窗与前端 `#compose`/`#studies` 带参跳转 URL 构造。

### 6.4 UI 图标、视觉与文案约束

*   **统一光学网格**：全部图标采用 `viewBox="0 0 24 24"` 双色光学分层 SVG（`stroke-width="1.75"`、`stroke-linecap="round"`、`stroke-linejoin="round"`、`shape-rendering="geometricPrecision"`，底层 `.ic-duotone` `opacity="0.14"`，激活态 `0.22`）。
*   **双平台专属徽标**：`ic-plat-hygon`（双层硅片核 + `H` 算力栅格 + 四边引脚）与 `ic-plat-ascend`（六角晶圆 + 上扬三角棱核 + 三向互联线）。
*   **品牌与厂商徽章**：左上角复用 [index.html](../../inferbench/interfaces/web_ui/index.html) `ic-brand` `32×32` 钴蓝徽标；模型厂商采用 `28×28` 双色矢量徽章，色调收敛于 Cobalt Slate 体系（禁用紫/玫红/粉红营销色），禁止 Unicode 装饰字符及外链 `<img>`。
*   **UI 文案克制原则**：架构解耦逻辑仅内化于代码与信息架构，禁止在任何用户可见 UI 文案、标签页或横幅中出现内部架构术语；统一使用标准化 6 子标签命名（`场景选型` / `适配图鉴` / `对比工作台` / `标杆研究` / `运维红线手册` / `现网实况核对`）。
*   **视觉区隔**：BW1100 锚点左饰条使用 `--accent`（`#2563EB`），910B3 使用 `--cyan`（`#0284C7`）；子导航以 `1px` 细竖线分隔前 5 项基准视图与「现网实况核对」。

### 6.5 数据可视化图表矩阵（对应 Stitch `R11` 8 屏 + `R12` 5 屏 = 13 屏）

完整 Stitch 画布坐标与文件清单以 [whole-site-ux-redesign.md](whole-site-ux-redesign.md) §5（`R11` / `R12`）为准；全套 **13 张**桌面视图均内建标准化内联矢量 SVG 图表（`<defs>` 渐变、虚线网格、`tabular-nums` 等宽刻度、阈值参考线与发光顶点）：

| 视图与子标签 | 平台（屏号） | 核心内联 SVG 图表 | 表达的核心指标与对比效果 |
|---|---|---|---|
| **场景选型** | BW1100 (`01`) · 910B3 (`07`) | **场景模型选型二维帕累托前沿气泡图**（$\log_{10}$ 推理成本 vs CES 综合智能 × 面积比例综合性能气泡，含 Top 3 编号、配额截止线与 Tier D 红叉剥离）+ 3× 单卡 `144GB`/`64GB` HBM 堆叠标尺 + Tier D 断崖微图 | 选型全局性价比位置、Top 3 前沿归属、单实例 HBM 裕量及硬阻断落差（含 910B3 `W4A8` vs `BF16` OOM / `-mxfp` 阻断） |
| **适配图鉴与抽屉** | BW1100 (`02`) · 910B3 (`07b`) | 显存占比微对比条 + 整机 `1152GB`/`512GB`（与 910B3 `2×64GB` 采样缓冲）堆叠预算标尺 + `vLLM-Ascend` 图捕获桶并发爬坡 TPOT 断崖曲线 + NUMA/HCCS 与主机卸载拓扑图 | 权重/KV/安全余量、`85%` 预警 / `88%` 静池 / `92%` 告警红线、桶上限防回退 eager 与主机卸载账本 |
| **对比工作台（多方案 & 1v1）** | BW1100 (`03a`/`03b`) · 910B3 (`07c`) | **模型选型二维帕累托前沿气泡全景图**（`7:5` 主展位：四象限分割、Tier A+B 实线前沿 + Tier C 探索虚线 + 黄金拐点双环 + 3D 性能特化环 + 三同心圆气泡比例尺 + 焦点分解浮卡 + Tier D `×` 禁区）+ 双平台对称径向渐变叠层雷达图（BW1100 8 维 / 910B3 6 维）+ 分组柱状图 + 带中央脊柱与 `Δ` 胜差对称蝴蝶图 | 成本-智能-性能三维帕累托前沿与拐点锁定、能力互补及主力模型量化胜差 |
| **标杆研究** | BW1100 (`04`/`04b`) · 910B3 (`07d`) | 实测吞吐与 TPOT 双轴阶梯增益图 + 105K TPOT 延迟断崖图 + 标杆跃迁哑铃图 + 32K Bootstrap CI 森林图 + `≤10B` 四任务分组柱状图 + 纯前端 `Blob` 离线 HTML 资产构成图 | 量化几何对齐、6 轮 OFAT 调优增益、小模型辅助选型与门禁核验标杆收录 |
| **运维红线手册** | BW1100 (`05`) · 910B3 (`07d`) | `144GB gfx938` / `64GB Atlas 800I A2` 显存水位尺 + 双 NUMA / ACS / 图捕获桶红线图 | 量化格式边界、禁止跨 Socket 混绑与图捕获防回退规则 |
| **现网实况核对** | BW1100 (`06`) · 910B3 (`08`) | 服务哑铃差距图（至 `100%` 理论目标基线）+ 双环达成率仪表盘 + 服务目标标尺 | 量化现网服务与理论目标基线的配置差异及预期吞吐/延迟改善 |

## 7. 测试与验收矩阵（L1–L2，附 L3 打包复核）

| 层级 | 验收范围 | 关键断言 / 命令 |
|---|---|---|
| **L1 理论域与清单单测** | 启动期 `data/*.json` 清单动态注册（仅 2 平台）、拒绝未知 `platform_id`、显存账本、推荐打分、**三维选型综合算法单调性/无秩反转性/TCO 对数平移不变性/面积平方根半径映射/黄金拐点与 Tier D 剥离帕累托前沿**、`platform_id` 隔离读写、**理论服务零运行时依赖断言** | `.venv/bin/pytest -q tests/inferbench/test_best_practices_domain.py` |
| **L1 现网核对与红线单测** | `BW1100-R01..R08` 与 `ASCEND910B3-R01..R08` **16 条规则正反例**（含 `EngineValidationRule` 复用、`BW1100-R05` `physical_device_indices`+`numa_node`、`ASCEND910B3-R03` 单卡 `<=10B` `0.90` 兼容、`R07` `free_ram_gib >= 64`）、离线 `UNVERIFIABLE` 与 `cluster_detected=false` | `.venv/bin/pytest -q tests/inferbench/test_live_alignment_bridge.py` |
| **L1 API、RBAC、离线与契约** | `platforms` 固定返回 2 平台、未知 `platform_id` 返回 `422`、`catalog` ETag/304、`POST/DELETE /benchmarks` 离线态 `409 OFFLINE_MODE_UNSUPPORTED` 与 `owner/admin` 权限、删除 `mirror_batch` 后 `source_available=false`、7 路由 == 7 工具同步 | `.venv/bin/pytest -q tests/inferbench/test_best_practices_api.py tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_agent_skills_sync.py` |
| **L1 前端语法、卫生与打包** | 全量 `app*.js` 语法检查、跨平台禁混篮与纯前端 HTML 导出转义、发行包与离线包内含 `data/*.json` 及 `009_best_practices.sql` | `for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done` && `.venv/bin/pytest -q tests/inferbench/test_dsh_closed_loop.py tests/inferbench/test_artifact_profiles.py` && `git diff --check` |
| **L2 回环联调与 L3 打包复核** | 模拟 BW1100 + 910B3 双平台在线服务与 `runtime_mode="offline"` 模式，核验平台切换、理论 5 视图独立可用、现网核对准确度与纯前端离线 HTML 导出；确认离线安装包自包含无外网依赖 | 桌面 `1280×800` 与 `1440×900` 亮/暗主题实测 + 离线包解包复核 |
