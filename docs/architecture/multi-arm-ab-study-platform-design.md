# InferBench 多臂（A/B/N）对照实验平台产品与架构设计方案

> **版本**：`v3.0（可实施冻结版）` ｜ **日期**：2026-12-22 ｜ **适用仓库**：`InferBench`
> **前置参考**：[拓扑发现与逻辑服务设计](./topology-discovery-and-logical-service-design.md) ｜ [原子实验拓扑自适应路由设计](./topology-aware-atomic-routing-design.md) ｜ [1222 双路线总—分—总实验总纲](./inference-optimization/1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md)
> **审查追踪**：[第一轮汇总报告](./reviews/multi-arm-ab-study/consolidated_review_report.md)（`T-01`..`T-21`） ｜ [第二轮汇总报告](./reviews/multi-arm-ab-study/round2/consolidated_review_report.md)（`R2-01`..`R2-13` + 全部 6 项 Inventive Catalyst 架构简化方案）
> **安全与合规口径**：纯 UTF-8 LF，严禁写入真实主机名、内网 IP 或凭据。

---

## 一、背景、现状断层与产品目标

### 1.1 为什么需要原生多臂（A/B/N）实验能力
在大模型推理优化场景中，绝大多数生产级决策并非简单的“旧版 vs 新版”二选一，而是多维度、多阶段的系统性寻优：
- **多臂并行/串行对照（A/B/C/D）**：同时评估多组引擎参数（如 `chunked_prefill_size`、`schedule_policy`、`speculative_block_size`、`max_running_requests`）或不同量化/引擎版本。
- **多路线锦标赛（总—分—总）**：如 1222 DeepSeek-V4-Flash 实验，先在 `TP-Only`（`A0/A1/A2/A3 + Wave 2`）与 `DP4+EP4`（`B0/B1/B2/B3 + DP-Prod`）两条独立路线内各自单变量寻优，再将两路胜出者（`TP-Best` vs `DP-Prod`）置于同一宿主机、同一时间窗内背靠背终局对决。
- **性能 × 质量 × 资源多目标权衡**：任何候选臂都不能只看单点吞吐，必须同时通过 P0 不可豁免安全/质量护栏（零请求报错、零 `</think>` 泄漏、零 `U+FFFD`、零抢占、HBM/RAM 不越界、智力不退化），并在延迟—吞吐帕累托前沿与统计噪声底之上做出可审计的工程裁决。

### 1.2 InferBench 现有架构盘点与 4 处核心断层
对现有代码库（`inferbench/domain/models.py`、`inferbench/domain/policies.py`、`inferbench/adapters/analysis/perf_comparator.py`、`inferbench/adapters/storage/sqlite_repo.py`、`inferbench/interfaces/control_api/routes_experiments.py`、`tests/inferbench/test_clean_architecture_boundaries.py`）的核验表明，InferBench 已具备扎实的单次实验执行与证据底座，但距离原生多臂 A/B/N 平台存在 4 处结构性断层：

| 断层维度 | 现有实现现状 | 承接多臂 A/B/N 时的痛点 |
| :--- | :--- | :--- |
| **1. 领域抽象缺失** | 顶层对象为 `Experiment → ExperimentPlan → StageSpec → Run`，面向单次编排 | 缺少 `Study / Track / Wave / Arm` 一等公民抽象，无法表达 `CONTROL`、`CHALLENGER`、`QUALITY_ANCHOR`、`FINALIST` 角色及 1:N 重跑/复测关系 |
| **2. 双臂硬编码对比与 fail-open 隐患** | `PerfComparator.compare_s1_ab` 仅支持 2 臂比对；`compute_goodput_metrics()` 存在 `tpot is None` fail-open；`_dict_to_normalized()` 未透传 `empty_content_count` 与 `tag_leak_count` | 无法原生渲染 `K ≥ 2` 臂横向记分卡、计算帕累托前沿与重复测量置信区间，且质量红线在反序列化后会被静默洗白为 `0` |
| **3. 臂间前置与隔离游离在平台外** | `assert-arm`、`POST /flush_cache`、臂间冷却依赖外挂脚本；`sqlite_repo.py` 的 `release_lease`/`purge_expired_leases` 未同步清理 `lease_scopes` | 人工切参易漏检参数错配（如 `4×` DP 分块换算、CUDA Graph 槽位越界）或缓存残留，且存在租约表不对称残留锁风险 |
| **4. 缺少可比性守卫** | 任意历史 `Run` 可手工拉出对比，且 `Run` 对象不含 `suite_checksum`、环境指纹或 `semantic_scope` 一级校验 | 不同轮次、不同 `ignore_eos`、不同权重/镜像修订或不同宿主机产出的数据易被误混比 |

### 1.3 产品设计目标与架构原则
1. **原生支持 `K ≥ 2` 多臂与多波次锦标赛**：以一份 **Single Canonical Study Spec（Inventive Catalyst #5）**（CLI YAML ↔ WebUI 双向无损往返）覆盖双臂 A/B、N 臂矩阵、严格单变量正交（OFAT）与多路线锦标赛，并以 **Hybrid Backfill Run-Set 槽位模型（Inventive Catalyst #3）** 统一离线历史 `Run` 聚合与在线编排。
2. **DRY 与 SSOT 收敛**：Gate-0 唯一收口至 `RoutingProbePort` 与 `topology-aware-atomic-routing-design.md` v3.0 规范枚举；P0 安全底线唯一收口至 `inferbench/domain/policies.py`；引擎规则拆分为 `EngineValidationRule`（纯静态）与 `EngineRuntimeDriver`（运行时）协议上移至 `inferbench/ports/`（遵守 OCP / ISP / DIP）。
3. **统计严谨与可审计决策台**：支持重复测量（`replicates`）、IQR / Bootstrap CI、`OR` 显著性平局门禁与 `Ghost Pareto Overlay（Inventive Catalyst #4）`，并给出三态终局裁决与豁免审计留痕。
4. **端到端零堵点旅程与边界合规**：补全 `abort` / `retry-arm` / `skip-arm` / `rollback` / `waiver` / `finals` / `s4`，以 **Switch Readiness Handover（`gate_token`，Inventive Catalyst #6）** 解耦 `WAITING_GATE` 释放硬租约与精准恢复；严格遵守 `interfaces → application → ports → domain ← adapters` 依赖方向与新增模块单文件 `≤ 800 LOC` 门禁。

---

## 二、业界最佳实践对标、术语表与规范字段字典

### 2.1 业界标杆方法论转化

| 实践领域 | 业界标杆 | 核心方法论 | 在 InferBench 中的产品化转化 |
| :--- | :--- | :--- | :--- |
| **指标分层与防挑选** | GrowthBook、Statsig、Datadog Experiments（原 Eppo） | 单一事实源定义指标；严格区分 **主目标（OEC）**、**不可豁免护栏（Guardrails）** 与 **诊断指标** | 在 `domain/policies.py` 新增结构化 `GuardrailPolicy`，`Study` 仅可收紧不可放宽 P0 安全底线 |
| **统计稳健与噪声底** | Statsig、GrowthBook | 统计显著（CI 不重叠）**且**超过最小实际效应量（`noise_floor_pct`）才可判胜 | `95% CI 重叠 OR |Δ%| < noise_floor_pct` 即判 `STATISTICALLY_TIED`；`replicates < 5` 走请求级分块 Bootstrap 或标 `ci_status="insufficient_replicates"` |
| **分波次淘汰与别名晋级** | MLflow Model Serving、Statsig | 分波次收敛候选项；不可变修订封存、幂等晋级与秒级回滚 | `Wave 1 → 结构化 AST Wave 2 推荐 → Finals → S4`；两阶段幂等 `promote`（`UNSEALED → SEALED → PUBLISHED`）+ 独立 `rollback` |
| **帕累托前沿与 SLA Goodput** | NVIDIA AIPerf、Red Hat GuideLLM | 吞吐—延迟非线性拐点以非支配帕累托前沿呈现，并区分请求级与 Token 级 Goodput | 声明式 `ParetoAxisSpec` + `Ghost Pareto Overlay`；显式区分 `goodput_rps` 与 `goodput_tok_s_per_gpu`，修复 `tpot is None` fail-open（单 Token 豁免） |
| **环境指纹与性能×质量联合评测** | NVIDIA AIPerf、Braintrust、Opik | 锁定引擎镜像、权重 SHA256、Tokenizer、关键环境变量与 Warmup 隔离；质量与性能同屏评审 | `ComparabilityGuard` 三态校验（`MATCH / MISMATCH / UNKNOWN_LEGACY`）+ 拆分 `hardware_class_fingerprint` 与 `node_identity` + `QUALITY_ANCHOR` 子套件豁免 |

### 2.2 术语表与规范字段字典（Canonical Dictionary）

全稿及 YAML / Domain / SQL / REST 四层统一采用以下规范术语与字段名（注：`effective_server_info` 在 Spec 与 Domain 中统一保存**规范键名**，由对应引擎的 `EngineRuntimeDriver` 负责与引擎原生字段如 `cuda_graph_max_bs_decode` / `speculative_dspark_block_size` 做双向映射）：

| 术语 / 规范字段 | 含义与口径说明 | 替代旧称 / 避免混写 |
| :--- | :--- | :--- |
| `DSpark` / `speculative_block_size` | 投机解码草稿块大小（规范键；SGLang 驱动映射至 `speculative_dspark_block_size`） | 禁混用 `block_size` |
| `max_running_requests`（简称 `mrr`） | 服务最大并发在途请求数 | 首次出现展开 |
| `cuda_graph_max_bs` | CUDA Graph 最大捕获批大小（规范键；SGLang 驱动映射至 `cuda_graph_max_bs_decode`） | 禁混用两套名 |
| `tag_leak_count` | 思考模型输出残留 `</think>` 等思考标签泄漏次数（对齐 `models.py:748`） | 替代 `think_leak_count` |
| `ufffd_count` | 输出包含乱码替换字符 `U+FFFD` 的样本数（采集自 `NormalizedBenchResult.extra["ufffd_count"]`） | — |
| `dp_accept_spread` | DP 多 Rank 间投机平均接受长度极差（单位：`tokens/step`，定义为 `max_r(avg_accept_len_r) - min_r(avg_accept_len_r)`；仅 `dp_size > 1` 且启用投机解码时生效；来自 `extra["dp_accept_spread"]`） | — |
| `LCB45` / `lcb45_delta_vs_quality_anchor` | LiveCodeBench-45 编码评测集通过题数相对 `QUALITY_ANCHOR` 的差值（单位：题；统一写法 `>= -1`；来自 Q1 artifact `extra["lcb45_passed"]`） | 禁用 `> -2` 混写 |
| `s2b_tpot_p95_ms` | `S2b`（105K 20 轮编码热缓存）阶段的 TPOT P95 延迟（单位：`ms`；默认 P1 绿线 `<= 45.0`、黄线 `<= 50.0`） | 与通用 `tpot_p95_ms` 区分作用域 |
| `s2b_hot_cache_hit_rate` | `S2b` 热缓存轮次（Turn ≥ 2）的 KV 前缀缓存命中率（范围 `0.0..1.0`；默认绿线 `>= 0.90`、黄线 `>= 0.85`） | — |
| `s3_short_ttft_p95_regression_pct` | `S3` 混部过载阶段短请求 TTFT P95 相对基准臂的回退百分比（默认黄线 `<= 20.0%`） | — |
| `STATISTICALLY_TIED` | 写入 `verdict_detail.stat_status` 的统计平局标识（触发条件：`95% CI 重叠 OR |Δ%| < noise_floor_pct`） | 区别于 `StudyFinalVerdict.INCONCLUSIVE` |
| `Parity-Burst` | 并发确定性一致率探测（同 Prompt 并发多发校验输出一致性，归属 `Q1`） | — |
| `S1 / S2a / S2b / S2c / S3 / S4 / Q1 / T1` | 原子评测套件代号：`S1` 短输入扫频、`S2a` 64K 冷启动、`S2b` 105K 20 轮编码热缓存、`S2c` 6M KV 墙、`S3` 混部过载、`S4` 30min Soak + 180K 摸顶、`Q1` 五维智力质量、`T1` 硬件/引擎遥测 | — |
| `lightweight_atoms` | 轻量化臂（如 `QUALITY_ANCHOR`）仅执行的原子套件子集列表 | 替代 `lightweight_stages` |
| `spawn_rules` | Wave 条件派发规则列表（每条含 `when` 结构化 AST 与 `propose_arms: list[...]`） | 替代单数 `spawn_rule` / `propose_arm` |
| `parent_arm_id` / `parent_ref` | Domain/SQL 存 `parent_arm_id` 或 `parent_ref_json`（延迟引用，支持 `track_winner` 与 `wave_winner`）；YAML 统一写 `parent_label` 或 `parent_ref` | 替代裸 `parent` 与 `${DP_BEST}` |
| `INCOMPARABLE` / `ComparabilityWarning` | 枚举值统一用 `ArmVerdict.INCOMPARABLE`，告警结构统一用 `ComparabilityWarning` | 禁用 `NON-COMPARABLE` |
| `supersedes_summary_sha256` | 证据仓修订链指向前一修订摘要的 SHA-256 | 替代 `supersedes_sha256` |
| `OEC`（Overall Evaluation Criterion） | 在全部 P0 通过且口径可比前提下，按预设权重对归一化后的 `goodput_tok_s_per_gpu`、`s2b_tpot_p95_ms` 与 `s2a_cold_ttft_p50_s` 加权排序（仅作辅助排序，不替代帕累托前沿与三态裁决） | — |

---

## 三、核心领域模型与状态机（Domain Layer）

新增纯 stdlib 领域模块 `inferbench/domain/study.py` 与纯规则求值模块 `inferbench/domain/wave_rules.py`（零 I/O、零适配器依赖）。
**既有值对象复用声明**：`inferbench/domain/study.py` 直接复用 `inferbench/domain/models.py` 的 `ActorKind`、`ErrorEnvelope`、`ErrorLayer`、`GateVerdict`、`NormalizedBenchResult`、`Vendor`，`inferbench/domain/policies.py` 的 `GateCheck`、`GateEvaluation` 与新增的 `GuardrailPolicy`，以及 `inferbench/domain/routing_policy.py` 的 `DPRoutingPolicy`（完全对齐 `topology-aware-atomic-routing-design.md` v3.0 规范字段：`dp_routing_owner`、`wire_mode`、`routing_fallback_mode`）。

### 3.1 实验层级与 `Study ↔ Experiment ↔ Run` 归属模型

- **4 层研究编排树 + 1:N 事实关联**：`Study → [StudyTrack] → [StudyWave] → StudyArm ──(1:N via study_arm_runs)──▶ Run`。
  - 对于 `TWO_ARM_AB` 与 `MULTI_ARM_MATRIX`，系统自动创建隐式单 Track/单 Wave 默认容器，CLI/WebUI 折叠展示，不向用户暴露空壳层级。
- **所有权约定（`1 StudyArm : 1 Experiment`，零改动既有 `Experiment` 模型）**：在线执行每个 `StudyArm` 时创建 1 个对应 `Experiment` 并将 ID 写入 `study_arms.experiment_id`（不修改 `models.py` 中 frozen dataclass `Experiment` 或 `experiments` 表）。控制面 `/v1/experiments` 默认列表通过 `NOT EXISTS (SELECT 1 FROM study_arms WHERE study_arms.experiment_id = experiments.experiment_id)`（命中索引 `idx_study_arms_exp`）实现折叠筛选（提供 `?include_study_arms=true` 展开）。同一 `StudyArm` 的重试（`retry`）、重复测量（`replicate_idx`）与终局摸顶（`s4_verification`）均通过 `study_arm_runs` 追加新的不可变 `Run`。
- **级联中止**：对 `Study` 发起 `abort` 时，编排器同步将活跃 Track/Wave/Arm 置为 `ABORTED`，向所有活跃子 `Experiment`/`Run` 传播终止信号，并在同一事务/补偿块内释放关联租约。

```mermaid
flowchart TB
  S["Study（对照研究）<br/>study_id · topology_mode · common_invariants<br/>suite_spec · guardrail_policy · comparability_policy"]

  S --> T1["StudyTrack: TP-Only (exploration)"]
  S --> T2["StudyTrack: DP4+EP4 (exploration)"]
  S --> TF["StudyTrack: Finals (finals · same_host_serial)"]

  T1 --> W1["StudyWave: Wave 1（正交初筛）"]
  T1 --> W2["StudyWave: Wave 2（AST 条件深调）"]
  W1 --> A0["StudyArm: A0 (CONTROL)"]
  W1 --> A1["StudyArm: A1 (CHALLENGER)"]
  W1 --> A3["StudyArm: A3 (QUALITY_ANCHOR)"]

  A0 -->|"1:N study_arm_runs<br/>(primary / retry / replicate / backfill)"| R0["Run (immutable fact)"]
  A1 -->|"1:N study_arm_runs"| R1["Run (immutable fact)"]
  W2 --> TW1["Track Winner: TP-Best"]
  T2 --> TW2["Track Winner: DP-Prod"]

  TW1 --> TF
  TW2 --> TF
  TF -->|"study_arm_runs<br/>(run_kind=s4_verification)"| S4["Winner Verification (S4 Soak + 180K)"]
  S4 --> EV["Phase 1: Seal Evidence Vault (publication_status=SEALED)"]
  EV --> TUN["Phase 2: Idempotent /tuning adopt (PUBLISHED) + Rollback Snapshot"]
```

### 3.2 四种一等实验拓扑模板（`StudyTopologyMode`）

| 枚举值 | 名称 | 典型结构 | 核心约束 |
| :--- | :--- | :--- | :--- |
| `TWO_ARM_AB` | 标准双臂 A/B | 默认单 Track/Wave · 2 Arms（`CONTROL` + `CHALLENGER`） | 最简路径，向后兼容现有 S1 拓扑 A/B |
| `MULTI_ARM_MATRIX` | 多臂矩阵 A/B/N | 默认单 Track/Wave · `K ≥ 3` Arms（1 `CONTROL` + `K-1` `CHALLENGER`） | 统一套件与硬件口径，输出 K 臂记分卡与帕累托前沿 |
| `OFAT_ORTHOGONAL` | 严格单变量正交 | 1 Track · 1..M Waves · 每臂声明 `parent_arm_id` | 校验每臂相对父臂仅修改声明变量集合（允许声明联动参数对） |
| `MULTI_TRACK_TOURNAMENT` | 多路线锦标赛（总—分—总） | `≥ 2` 独立 Exploration Track + 1 `Finals` Track | 探索期支持各 Track 独立对齐；Finals 强制同宿主机、同时间窗背靠背复测 |

### 3.3 核心领域枚举、数据结构与状态机

```python
class StudyTopologyMode(StrEnum):
    TWO_ARM_AB = "two_arm_ab"
    MULTI_ARM_MATRIX = "multi_arm_matrix"
    OFAT_ORTHOGONAL = "ofat_orthogonal"
    MULTI_TRACK_TOURNAMENT = "multi_track_tournament"

class StudyStatus(StrEnum):
    DRAFT = "DRAFT"
    PREFLIGHT = "PREFLIGHT"
    RUNNING = "RUNNING"
    WAITING_GATE = "WAITING_GATE"       # 由 pending_gate_kind 区分具体门禁类型
    ANALYZING = "ANALYZING"
    COMPLETED = "COMPLETED"
    PROMOTED = "PROMOTED"               # Phase 2 发布 /tuning 成功终态
    ROLLED_BACK = "ROLLED_BACK"         # 已触发回退至 rollback_baseline_arm_id
    FAILED = "FAILED"                   # Study 级不可恢复错误
    ABORTED = "ABORTED"                 # 人工主动中止
    ARCHIVED = "ARCHIVED"               # 软归档终态（禁止物理删除）

class PendingGateKind(StrEnum):
    NONE = "none"
    ARM_SWITCH = "arm_switch"           # 等待人工换臂并通过 gate_token / resume 恢复
    WAVE_APPROVAL = "wave_approval"     # 等待审批 Wave 2 推荐草案
    TRACK_WINNER = "track_winner"       # 等待锁定 Track 胜出臂
    WAIVER_REQUIRED = "waiver_required" # 存在 ComparabilityWarning 或 24h 超期需豁免确认
    S4_FALLBACK = "s4_fallback"         # 终胜臂 S4 失败，等待亚军递补重跑 S4 或仅封存失败审计修订

class TrackStatus(StrEnum):
    DRAFT = "DRAFT"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"

class WaveStatus(StrEnum):
    DRAFT = "DRAFT"
    PROPOSED = "PROPOSED"               # 由 WavePromoter 自动生成待审批
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"

class ArmStatus(StrEnum):
    PENDING = "PENDING"
    SWITCHING = "SWITCHING"
    PREFLIGHT = "PREFLIGHT"
    BLOCKED = "BLOCKED"                 # Preflight 阻断，待修正/重试/跳过/中止
    EXECUTING = "EXECUTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"                   # ExecuteRun 失败（OOM/熔断/超时），可重试/跳过/中止
    SKIPPED = "SKIPPED"
    ABORTED = "ABORTED"

class ArmRole(StrEnum):
    CONTROL = "control"
    CHALLENGER = "challenger"
    QUALITY_ANCHOR = "quality_anchor"
    FINALIST = "finalist"

class ArmSwitchMode(StrEnum):
    MANUAL_GATE = "manual_gate"         # P1：人工切参 + gate_token 精准回调 + 空闲轮询通知
    MANAGED_K8S = "managed_k8s"         # P3 预留（通过 ArmSwitcherPort 扩展）
    MANAGED_SSH = "managed_ssh"         # P3 预留（通过 ArmSwitcherPort 扩展）

class HardwareAlignmentMode(StrEnum):
    SAME_HOST_SERIAL = "same_host_serial"                   # P1 默认：全局同机串行
    PARALLEL_EXPLORE_SERIAL_FINALS = "parallel_explore_serial_finals"  # P2 推荐：Track 并行探索，同 Track 同机配对，Finals 强制同机串行
    MATCHED_NODE_PARALLEL = "matched_node_parallel"         # P2：严格同构多机并行

class ArmVerdict(StrEnum):
    PENDING = "PENDING"
    PASS_GREEN = "PASS_GREEN"           # 全部 P0 通过且全部 P1 达绿区
    PASS_YELLOW = "PASS_YELLOW"         # 全部 P0 通过且 P1 达黄区（或存在黄区项）
    DISQUALIFIED = "DISQUALIFIED"       # 命中任一 P0 护栏红线，一票否决
    INCOMPARABLE = "INCOMPARABLE"       # 口径或硬件漂移，不可参与自动裁决

class StudyFinalVerdict(StrEnum):
    PENDING = "PENDING"
    SINGLE_WINNER = "SINGLE_WINNER"
    DUAL_POOL_COMPLEMENTARY = "DUAL_POOL_COMPLEMENTARY"
    INCONCLUSIVE = "INCONCLUSIVE"

class PublicationStatus(StrEnum):
    UNSEALED = "UNSEALED"
    SEALED = "SEALED"                   # Phase 1 封存成功，尚未发布 /tuning
    PUBLISHED = "PUBLISHED"             # Phase 2 推送 /tuning 成功
    FAILED = "FAILED"                   # Phase 2 发布失败（可幂等重试）

class S4VerificationStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    PASSED = "PASSED"
    FAILED = "FAILED"

class WaiverCode(StrEnum):
    COMPARABILITY_SUITE_MISMATCH = "COMPARABILITY_SUITE_MISMATCH"
    COMPARABILITY_ENV_MISMATCH = "COMPARABILITY_ENV_MISMATCH"
    GENERIC_SCOPE_OVERRIDE = "GENERIC_SCOPE_OVERRIDE"
    FINALS_WINDOW_EXPIRED = "FINALS_WINDOW_EXPIRED"
```

#### 核心实体与辅助值对象（与 SQLite `006` / Canonical YAML 严格 1:1 对齐）
- **`StudySuiteSpec`**：`atoms: list[str]`、`ignore_eos_perf: bool`、`max_tokens_by_atom: dict[str, int] = {}`、`rounds_by_atom: dict[str, int] = {}`、`replicates: int = 1`（排除在 `suite_checksum` 外以便补测不破坏可比性）、`warmup_requests: int = 8`、`prompt_seed: int`、`telemetry_t1_enabled: bool = True`、`telemetry_interval_sec: int = 5`、`suite_checksum: str`（确定性派生）。
- **`RoutingSplitPolicy`**（`DUAL_POOL_COMPLEMENTARY` 规范结构）：`split_concurrency_c_star: int`、`low_concurrency_arm_id: str`、`high_concurrency_arm_id: str`、`hysteresis_band: int = 2`、`fallback_arm_id: str`。
- **`Study`**：`study_id`、`name`、`description`、`topology_mode`、`status`、`pending_gate_kind`、`pending_target_id`、`gate_token_hash: str | None`、`resource_version`（任何 Track/Wave/Arm/Waiver 写变更均须在同一事务内递增 `studies.resource_version`）、`owner_name`、`default_switch_mode: ArmSwitchMode`、`hardware_alignment: HardwareAlignmentMode`、`common_invariants: dict[str, Any]`、`suite_spec: StudySuiteSpec`、`guardrail_policy: GuardrailPolicy`、`comparability_policy: ComparabilityPolicy`、`pareto_axes: list[ParetoAxisSpec]`、`final_verdict_type: StudyFinalVerdict`、`winner_arm_ids: list[str]`、`routing_split_policy: RoutingSplitPolicy | None`、`verdict_rationale: str`、`rollback_baseline_arm_id: str | None`、`s4_verification_status: S4VerificationStatus`、`publication_status: PublicationStatus`、`sealed_summary_sha256: str | None`、`supersedes_summary_sha256: str | None`、`publish_idempotency_key: str | None`、`published_at: str | None`、`created_at`、`updated_at`、`finished_at`。
- **`StudyTrack`**：`track_id`、`study_id`、`seq_no`、`name`、`track_kind: Literal["exploration", "finals"]`、`status: TrackStatus`、`winner_arm_id: str | None`、`policy: TrackPolicy`（`require_same_host_same_window_hours`、`inherit_track_winners`、`post_winner_verification`）、`created_at`、`updated_at`。
- **`StudyWave`**：`wave_id`、`track_id`、`wave_no`、`name`、`status: WaveStatus`、`spawn_rules: list[SpawnRuleSpec]`、`created_at`、`updated_at`。
- **`StudyArm`**：`arm_id`、`study_id`、`wave_id`、`seq_no`（YAML 加载时按数组顺序自动生成 `1..N`）、`label`（Study 内唯一）、`role: ArmRole`、`status: ArmStatus`、`switch_mode: ArmSwitchMode | None`、`parent_arm_id: str | None`、`parent_ref: dict[str, Any] | None`（支持 `{"kind": "track_winner", "track": "..."}` 与 `{"kind": "wave_winner", "track": "...", "wave_nos": [1, 2]}`）、`service_id: str`、`engine: str`、`cli_params: dict[str, Any]`、`effective_server_info: dict[str, Any]`、`routing_policy: DPRoutingPolicy | None`（真实字段：`dp_routing_owner` / `wire_mode` / `routing_fallback_mode`）、`routing_sensitivity_override: Literal["session_affinity_required", "stateless_load", "functional_only"] | None`、`lightweight_atoms: list[str]`、`backfill_run_id: str | None`、`purpose: str`、`expected_goal: str`、`experiment_id: str | None`、`preflight_report: dict[str, Any]`、`verdict: ArmVerdict`、`verdict_detail: dict[str, Any]`、`retry_count: int`、`started_at`、`finished_at`、`updated_at`。
- **`StudyArmRun`**：`arm_id`、`run_id`、`attempt_no`（按 `(arm_id, replicate_idx, run_kind)` 递增）、`replicate_idx`、`run_kind: Literal["primary", "retry", "s4_verification", "backfill"]`、`status: Literal["RUNNING", "COMPLETED", "FAILED", "ABORTED"]`、`is_active: bool`、`created_at`。
- **辅助值对象**：`StudyWaiver(waiver_id, study_id, arm_id, waiver_code: WaiverCode, reason, actor_name, created_at)`、`StudyBundle(study, tracks, waves, arms, arm_runs, waivers)`、`StudyScorecard(study_id, baseline_arm_id, rows, comparability, pareto_views, final_verdict, ci_status)`、`PreflightCheck(name, passed, code, detail)`、`RuleFinding(severity, code, arm_label, message)`、`SwitchResult(switched, endpoint, fingerprint_hash, message)`。

#### `StudyStatus` 合法状态转移表
- `DRAFT → PREFLIGHT | RUNNING | ANALYZING（离线 aggregate 直接进入） | ABORTED | ARCHIVED`
- `PREFLIGHT → RUNNING | WAITING_GATE | FAILED | ABORTED`
- `RUNNING → WAITING_GATE | ANALYZING | FAILED | ABORTED`
- `WAITING_GATE → PREFLIGHT | RUNNING | ANALYZING | FAILED（超时/环境不可恢复） | ABORTED`
- `ANALYZING → COMPLETED | WAITING_GATE（触发 Wave 2 审批或豁免确认） | FAILED | ABORTED`
- `COMPLETED → RUNNING（触发 S4 摸顶验证） | PROMOTED（Phase 2 发布成功） | WAITING_GATE（`INCONCLUSIVE` 重开补测、补录豁免或 `S4` 失败转 `s4_fallback` 递补亚军） | ARCHIVED`
- `PROMOTED → ROLLED_BACK | ARCHIVED`
- `FAILED | ABORTED | ROLLED_BACK → ARCHIVED`

---

## 四、五大核心产品功能规格

### 4.1 Study 设计器、Canonical Spec 与插件化预检器（Study Designer）
1. **Single Canonical Study Spec（Inventive Catalyst #5）+ Hybrid Backfill 槽位模型（Inventive Catalyst #3）**：
   - CLI YAML 与 WebUI 向导读写同一份声明式 Schema，支持双向无损导入导出与 Git Diff。
   - 每个 `StudyArm` 支持在创建时填写可选 `backfill_run_id` 挂载历史已跑完的 `Run`（写入 `study_arm_runs(run_kind='backfill')`）：若经 `ComparabilityGuard` 核验为 `MATCH`，该 Arm 直接置 `COMPLETED` 跳过重跑；若触发 `MISMATCH` 或 `UNKNOWN_LEGACY`，**不拒绝创建**，允许落盘并将该 Arm 标记为 `INCOMPARABLE` + 产生 `ComparabilityWarning`（需人工豁免或重跑方可晋级）。
2. **确定性 `suite_checksum` 计算规范**：
   - 参与计算的精确键集合：`{atoms, ignore_eos_perf, max_tokens_by_atom, rounds_by_atom, prompt_seed, warmup_requests, telemetry_t1_enabled, telemetry_interval_sec}`（显式**排除** `replicates`，便于后续追加重复轮次而不破坏可比性）。
   - 序列化算法：Canonical JSON（`sort_keys=True, separators=(",", ":"), ensure_ascii=True`）后计算 `SHA-256`。`studies.suite_checksum` 列由仓储层写入时从 `suite_spec` 确定性派生，作为索引列。
   - `QUALITY_ANCHOR` 声明 `lightweight_atoms`（如 `[q1_five_dim_intel]`）时，单独计算子集 `subset_suite_checksum` 供交集校验。
3. **参数 Diff 矩阵、继承清除规则与 OFAT 单变量校验**：
   - 严格区分 `cli_params` 与 `effective_server_info` 两个命名空间。
   - **投机关闭继承清除规则**：当子臂（如 `A3` / `B1`）在 `cli_params` 中声明 `speculative_algorithm: null` 时，规则合并器自动从继承的 `effective_server_info` 中清除 `speculative_block_size` 等投机派生字段，避免 `assert-arm` 误报指纹漂移。
   - `OFAT_ORTHOGONAL` 模式下修改超过 1 个独立维度（除注册的联动约束对如 `max_running_requests` + `cuda_graph_max_bs`）时发出非阻断告警 `OFAT_CONFOUNDING_WARN`。
4. **ISP 拆分的引擎规则插件（`inferbench/ports/engine_rule_pack.py` — 遵循 OCP / ISP / DIP）**：
   - 拆分为两个独立协议：① `EngineValidationRule`（纯函数静态校验，供 `application/study_validator.py` 调用，零网络 I/O）；② `EngineRuntimeDriver`（`/get_server_info` 探活映射、`flush_and_verify_cache` 与指标提取，供 `adapters/collectors/arm_preflight.py` 委派调用）。
   - **SGLang 插件（`inferbench/adapters/engines/sglang_rules.py`）**内置静态规则：
     - 令 `spec_multiplier = 1 if effective_cli.get("speculative_algorithm") is None else (speculative_block_size + 1)`；
     - 令 `per_rank_mrr = ceil(max_running_requests / dp_size)`（当 `enable_dp_attention=True`；否则取 `max_running_requests`）；
     - **CUDA Graph 槽位检查**：`per_rank_mrr * spec_multiplier <= cuda_graph_max_bs`（如 `B0`: `dp_size=4, mrr=32, block=3 → ceil(32/4) * 4 = 32 <= 64` 通过；`B1` 关闭投机 `spec_multiplier=1 → 8 <= 64` 通过）；
     - **DP-Attention `4×` 分块换算校验**：当 `enable_dp_attention=True` 时校验 `cli_params.chunked_prefill_size == effective_server_info.chunked_prefill_size * dp_size`；
     - **DeepEP 令牌上限检查**：`ceil(max_running_requests / dp_size) * spec_multiplier <= 128`；
     - **DP 保守度缩放提醒**：检测到 `enable_dp_attention=True` 时提示引擎自动应用 `schedule_conservativeness * 0.3`。

### 4.2 臂间硬隔离、统一 Preflight 与 `gate_token` 租约治理（Arm Orchestrator）

```mermaid
stateDiagram-v2
  [*] --> PENDING
  PENDING --> COMPLETED: 存在 MATCH 级 backfill_run_id 跳过执行
  PENDING --> SWITCHING: 进入调度队列
  SWITCHING --> PREFLIGHT: gate_token 回调 / 人工 resume / 空闲自感知(opt-in)
  PREFLIGHT --> EXECUTING: 冷却(<1%显存) + assert-arm + RoutingProbePort(Gate-0) + flush-cache(==0) + Warmup
  PREFLIGHT --> BLOCKED: 参数漂移 / Gate-0 失败 / 缓存未清零
  BLOCKED --> SWITCHING: 修正后 retry-arm (retry_count < max_retries)
  BLOCKED --> SKIPPED: 人工 skip-arm
  BLOCKED --> ABORTED: 人工 abort 或超过重试上限
  EXECUTING --> COMPLETED: 套件 + T1 遥测完成 → 聚合 ArmVerdict
  EXECUTING --> FAILED: OOM / HBM>95% 熔断 / 心跳超时 / 错误率超限（事务释放租约）
  FAILED --> SWITCHING: 人工 retry-arm（追加新 attempt_no Run）
  FAILED --> SKIPPED: 人工 skip-arm
  FAILED --> ABORTED: 人工 abort（级联中止）
  COMPLETED --> [*]
  SKIPPED --> [*]
  ABORTED --> [*]
```

1. **Per-Arm 混合切换（Inventive Catalyst #1）+ Switch Readiness Handover（`gate_token`，Inventive Catalyst #6）**：
   - `switch_mode` 下沉至 Arm 级。进入 `WAITING_GATE(pending_gate_kind='arm_switch')` 时，编排器**主动释放执行期硬租约**，并签发一个绑定 `study_id + arm_id + expected_fingerprint_hash` 的短签名凭证 `gate_token`（仅存哈希 `gate_token_hash`），打印在提示的容器重启命令末尾作为一键回调（`POST /v1/studies/{id}/resume?token=...`）。
   - 后台轮询（通过 `service_id` 反查 `inference_services.endpoint`，参数：`polling_interval_sec=10`、`polling_timeout_sec=14400`、`stable_match_count=2`，`ConnectionRefused`/5xx 指数退避，监听 `abort`/`skip` 取消令牌，控制面重启时自动从数据库恢复扫描全部 `WAITING_GATE` 记录）默认降级为**纯状态通知**：仅当目标节点当前**无活跃硬租约**且指纹连续匹配 2 次时，向 UI/SSE 推送 `Ready to Resume`；仅当用户显式开启 `auto_resume_if_idle=true` 时才尝试走同一乐观锁 + 硬租约获取路径自动推进，若遇 `409 LEASE_CONFLICT` 则保持 `WAITING_GATE`、暂停轮询并推送 SSE 告警，彻底消除共享集群静默抢跑竞态。
2. **统一 Preflight 门禁与 Gate-0 SSOT（`inferbench/adapters/collectors/arm_preflight.py`）**：
   - **严禁重造 Gate-0**：统一调用 `topology-aware-atomic-routing-design.md` 定义的 `RoutingProbePort`（扩展可选 `verify_cross_rank_isolation: bool = False`，执行 `rank=0 → rank=1(MISS < 0.1) → rank=0(HIT >= 0.5)` 负对照）。触发条件完全对齐 v3.0 正交路由模型：当 `routing_policy.dp_routing_owner == "client_routed"` 且存在 `routing_sensitivity == "session_affinity_required"` 的 Atom 时强制触发 Gate-0。
   - **严格执行序防缓存污染**：① 多节点加速卡冷却与残留显存检查（`check_cooldown(node_ids: Sequence[str])`，厂商无关支持 `hy-smi` / `npu-smi` / `nvidia-smi`，要求残留显存 `< 1%`）→ ② `assert-arm` 指纹强断言 → ③ 按正交条件调用 `RoutingProbePort`（Gate-0）→ ④ 调用 `EngineRuntimeDriver.flush_and_verify_cache()` 执行 `POST /flush_cache` 并验证可驱逐 KV 归零 → ⑤ 执行 `suite_spec.warmup_requests` 丢弃预热请求后进入正式计时。
3. **并发、三表租约对称与多机防死锁契约**：
   - 修复 `sqlite_repo.py:639-649` 的 `release_lease()` 与 `purge_expired_leases()` 同步清理 `lease_scopes` 表，保证 `leases` / `lease_scopes` / `plan_targets` 三表对称。
   - P1 仅使用 `exclusive_nodes` 整机租约；Preflight 临时租约 `run_id` 统一命名为 `preflight:{study_id}:{arm_id}`。
   - P2 启用 **Parallel Explore, Serial Finals（Inventive Catalyst #2）**：多节点加锁通过 `SqliteExperimentRepo.acquire_leases_atomic(leases)` 按 `sorted(node_ids)` 字典序执行 All-or-Nothing 事务，任一冲突立即回滚并返回 `409 LEASE_CONFLICT`。运行中若检测到加速卡热降频（`thermal_throttling_events > 0`），自动在 `verdict_detail` 标记 `THERMAL_THROTTLE_WARN`。

### 4.3 多臂记分卡、统计稳健性与帕累托决策台

按 SRP 拆分为 3 个单文件 `≤ 800 LOC` 模块：`inferbench/adapters/analysis/comparability_guard.py`、`inferbench/adapters/analysis/pareto_frontier.py`、`inferbench/adapters/analysis/multi_arm_comparator.py`。

1. **统一 `GuardrailPolicy`、修复 `_dict_to_normalized` fail-open 与 `GateVerdict → ArmVerdict` 真值表**：
   - 在 `inferbench/domain/policies.py` **新增**结构化 `GuardrailPolicy` dataclass，拆分为**不可豁免 P0 安全底线**（`error_count == 0`、`retracted_delta == 0`、`ttft_gt_120s_count == 0`、`hbm_peak_pct <= 92.0`、`ram_peak_pct <= 85.0`，以及可启用的 P0 质量红线 `empty_content_count == 0`、`tag_leak_count == 0`、`ufffd_count == 0`、`dp_accept_spread <= 0.8`、`lcb45_delta_vs_quality_anchor >= -1`）与 **P1 SLO 目标等级**（`s2b_tpot_p95_ms` 绿线 `<= 45.0ms` / 黄线 `<= 50.0ms`）。
   - **向后兼容契约**：无参调用 `evaluate_safety_gates(result)` 保持现行行为（`tpot_p95_ms > 45.0 → GateVerdict.FAIL`）以零破坏通过既有单测；传入 `policy=GuardrailPolicy(...)` 时将 P1 SLO 从 `safety_ok` 中剥离，返回独立 `p0_safety` 与 `p1_slo` 分级结果。
   - **修复质量红线 fail-open**：明确修改 `inferbench/adapters/analysis/perf_comparator.py::_dict_to_normalized()`，完整透传并对多 Stage 求和 `empty_content_count` 与 `tag_leak_count`；在 `semantic_scope == "full"` 下若原始数据源缺失该键，按 `None`（`not_measured`）处理，严禁静默洗白为 `0`。
   - **`GateVerdict → ArmVerdict` 聚合真值表**：

| 判定优先级 | 条件 | 产出 `ArmVerdict` |
| :--- | :--- | :--- |
| 1（最高） | `ComparabilityGuard` 存在未豁免的 `MISMATCH`（或离线关联 `run_id` 缺失） | `INCOMPARABLE` |
| 2 | 任一 Stage/Replicate 命中任一 P0 硬护栏红线 | `DISQUALIFIED` |
| 3 | 全部 P0 通过，且全部 P1 目标达到绿线（若可比性为 `UNKNOWN_LEGACY` 则附加 `ComparabilityWarning` 并禁止自动晋级，允许展示记分卡） | `PASS_GREEN` |
| 4 | 全部 P0 通过，但至少一项 P1 落入黄区 | `PASS_YELLOW` |
| 5 | 尚未完成全部必跑 Atom / Replicate | `PENDING` |

2. **Goodput 严格公式与统计显著性（`OR` 平局门禁）**：
   - `goodput_tok_s_per_gpu = sum(completion_tokens of SLA-compliant ok requests) / (wall_sec * total_allocated_gpus)`，与既有 `goodput_rps` 严格区分。
   - 修复 `perf_comparator.py:103`：`tpot_ok = (completion_tokens <= 1) or (tpot is not None and float(tpot) <= slo_tpot_ms)`（单 Token 请求仅校验 `ttft_ok`，其余严格 fail-closed）。
   - **统计显著性判定**：当 `replicates >= 5` 时计算 Run 级配对 Bootstrap 95% CI；当 `1 <= replicates < 5` 时优先基于请求级 trace（`requests.jsonl.gz`）执行分块 Bootstrap 计算 CI，若无请求级 trace 则标注 `ci_status = "insufficient_replicates"`（仅作方向参考）。平局门禁采用严格 **`OR` 逻辑**：`95% CI 重叠 OR |Δ%| < noise_floor_pct`（默认 `3.0%`）即标记 `verdict_detail.stat_status = "STATISTICALLY_TIED"`，终局不得强行宣布单一胜者。
3. **声明式帕累托前沿 + `Ghost Pareto Overlay`（Inventive Catalyst #4）**：
   - `pareto_axes: list[ParetoAxisSpec]` 持久化于 `Study` 并支持 `GET .../scorecard?pareto_axes=...` 动态覆写。
   - 非支配前沿仅在 `PASS_GREEN` / `PASS_YELLOW` 臂的 `(arm_id, concurrency)` 点集上计算；`DISQUALIFIED` 臂保留灰化点/虚线 + 红色 P0 违例角标及 `Δ%`；`INCOMPARABLE` 臂以空心虚线徽标单独标识且禁止参与前沿计算；基准臂切至仅跑 `Q1` 的 `QUALITY_ANCHOR` 时性能列统一降级为 `not_measured`。
4. **三态 `ComparabilityGuard`（拆分跨机同构指纹）与豁免审计**：
   - 拆分两级环境凭证：① `hardware_class_fingerprint`（`vendor`、`card_model`、`card_count`、`hbm_gib`、`driver_version` + 引擎镜像 digest + 权重 SHA256 + Tokenizer checksum + 关键 `NCCL_*/HIP_*/CUDA_*` 环境变量哈希，用于跨机并行同构校验）；② `node_identity`（`node_id` / 宿主机标识，仅 `same_host_serial` 与 `Finals` 要求一致）。
   - 三态结果：`MATCH` / `MISMATCH` / `UNKNOWN_LEGACY`（历史 `Run` 缺字段时回退读取 `ExperimentPlan.checksum_sha256` 并标 `legacy_inferred`）。
   - `study_waivers` 严格限定 `WaiverCode` 枚举；`arm_id IS NULL` 表示针对该 `waiver_code` 的 Study 级豁免；`StudySqliteRepo.record_waiver()` 强校验 `arm.study_id == waiver.study_id`；写入豁免后默认保持 `WAITING_GATE`，可通过入参 `auto_resume=true` 或后续调用 `POST /resume` 解锁推进。

### 4.4 安全 AST 波次晋级、同台 Finals 与三态终局裁决
1. **结构化 JSON/AST `spawn_rules`（严禁 `eval()`）**：
   - 纯规则求值逻辑位于 `inferbench/domain/wave_rules.py`，编排落库由 `inferbench/application/wave_promoter.py` 执行。
   - 叶节点契约：`{"arm": label, "metric": name, "op": "lt"|"lte"|"gt"|"gte"|"eq"|"in", "value": scalar | list[scalar]}`（当 `op == "in"` 时 `value` 必须为 `list[scalar]`，其余操作符必须为 `scalar`）。引用臂为 `DISQUALIFIED` / `INCOMPARABLE` 或指标为 `None` 时一律 fail-closed 返回 `False`。
   - 延迟父臂引用支持两类无环契约：`{"kind": "track_winner", "track": "<other_track>"}` 与 `{"kind": "wave_winner", "track": "<track>", "wave_nos": [1, 2]}`；`StudyValidator` 静态验证目标存在且 DAG 严格无环，运行时解析失败则阻塞进入 `WAITING_GATE`。
2. **三态终局裁决形式化规则**：
   - `SINGLE_WINNER`：存在唯一合规 Finalist（`PASS_GREEN` / `PASS_YELLOW`）在所有核心并发档位支配或不劣于其他候选，且相对次优臂不满足 `STATISTICALLY_TIED`。
   - `DUAL_POOL_COMPLEMENTARY`：存在两臂（均在各自承接区间满足 P0/P1 合规）在单调并发区间上互为非支配最优（低并发 `c <= c*` 臂 A 的 `tpot_p95_ms` 显著优于臂 B，高并发 `c > c*` 臂 B 的 `goodput_tok_s_per_gpu` 显著优于臂 A），自动输出规范 `RoutingSplitPolicy`。
   - `INCONCLUSIVE`：上述两者均不满足，允许从 `COMPLETED` 转入 `WAITING_GATE` 追加补测 Wave。
3. **`Finals` 与 `S4` 失败爆炸半径控制**：
   - `Finals` 若因 `24h` 超窗中断，超期臂标记 `INCOMPARABLE`，允许录入 `FINALS_WINDOW_EXPIRED` 豁免或仅重跑超期臂。
   - `POST /v1/studies/{study_id}/s4` 将 Study 从 `COMPLETED` 流转至 `RUNNING` 并置 `s4_verification_status = PENDING`（关联 `study_arm_runs(run_kind='s4_verification')`）；通过则置 `PASSED` 返回 `COMPLETED`；若失败/OOM 则置 `FAILED` 并转入 `WAITING_GATE(pending_gate_kind='s4_fallback')`（**不打入终态 `FAILED`**），支持：① 一键按顺位递补亚军重跑 `S4`；② 仅执行 `promote(phase=seal)` 封存带 `s4_verification_status="FAILED"` 的不可变审计修订（硬阻断 `phase=publish` 推送 `/tuning`）。

### 4.5 两阶段幂等归档、`/tuning` 采纳与标准回滚闭环
- **Phase 1（Seal）**：调用 `inferbench/adapters/warehouse/warehouse_revision.py::seal_study_revision(bundle, scorecard, supersedes_summary_sha256) -> SealedRevision`，写入 `sealed_summary_sha256`、`supersedes_summary_sha256`、`publication_status = 'SEALED'`，**保持 `StudyStatus.COMPLETED` 并递增 `resource_version`**。
- **Phase 2（Publish）**：前置守卫要求 `publication_status in {'SEALED', 'FAILED'}` 且 `s4_verification_status in {'NOT_REQUIRED', 'PASSED'}`；携带 `sealed_summary_sha256` + `Idempotency-Key` 调用 `inferbench/adapters/ledger/publication_bridge.py::publish_study_adoption(study, sealed_sha256, idempotency_key) -> PublishResult`；成功则置 `publication_status = 'PUBLISHED'`、`published_at`、`StudyStatus.PROMOTED`；若网络失败则置 `publication_status = 'FAILED'` 并保持 `COMPLETED`，重试时须携带最新 `If-Match`（或相同 `Idempotency-Key` 短路返回）。
- **一键回滚**：前置守卫严格要求 `StudyStatus == PROMOTED` 且 `rollback_baseline_arm_id IS NOT NULL`；执行后切换至回退基线快照并流转至 `StudyStatus.ROLLED_BACK`。

---

## 五、Ports 协议、存储 Schema、REST API 与 CLI 契约

### 5.0 Ports 协议与异常契约（`inferbench/ports/`）

严格遵循 `test_clean_architecture_boundaries.py`（`ports` 仅依赖 `domain` 与 stdlib）：
- **公共异常迁移（`inferbench/ports/errors.py`）**：将 `OptimisticLockError` 与 `LeaseConflictError` 从 `inferbench/adapters/storage/sqlite_repo.py` 迁入 `inferbench/ports/errors.py`（`sqlite_repo.py` 保留 re-export 以兼容现有调用方）。

```python
# inferbench/ports/study_repo.py
class StudyRepoPort(Protocol):
    def create_study(self, study: Study, tracks: list[StudyTrack], waves: list[StudyWave], arms: list[StudyArm]) -> Study: ...
    def get_study(self, study_id: str) -> StudyBundle: ...  # raise KeyError
    def get_arm(self, study_id: str, arm_ref: str) -> StudyArm: ...  # 支持 arm_id 或 label
    def list_studies(self, *, status: StudyStatus | None = None, topology_mode: StudyTopologyMode | None = None, owner_name: str | None = None) -> list[Study]: ...
    def transition_study(self, study_id: str, *, expected_version: int, new_status: StudyStatus, pending_gate_kind: PendingGateKind = PendingGateKind.NONE, pending_target_id: str | None = None, updates: dict[str, Any] | None = None) -> Study: ...  # raise OptimisticLockError
    def add_wave(self, study_id: str, track_id: str, wave: StudyWave, arms: list[StudyArm], *, expected_study_version: int) -> StudyWave: ...
    def update_track(self, study_id: str, track_id: str, *, expected_study_version: int, updates: dict[str, Any]) -> StudyTrack: ...
    def update_arm(self, study_id: str, arm_id: str, *, expected_study_version: int, updates: dict[str, Any]) -> StudyArm: ...
    def attach_arm_run(self, arm_run: StudyArmRun, *, expected_study_version: int) -> StudyArmRun: ...  # 原子将同组旧活跃置 0
    def record_waiver(self, waiver: StudyWaiver, *, expected_study_version: int) -> StudyWaiver: ...  # 校验 arm.study_id == study_id
    def list_waivers(self, study_id: str) -> list[StudyWaiver]: ...

# inferbench/ports/engine_rule_pack.py (ISP 拆分为纯静态 + 运行时)
class EngineValidationRule(Protocol):
    engine: str
    def validate_static(self, cli_params: dict[str, Any], effective_server_info: dict[str, Any]) -> list[RuleFinding]: ...

class EngineRuntimeDriver(Protocol):
    engine: str
    def probe_fingerprint(self, endpoint: str) -> dict[str, Any]: ...  # 返回规范键名映射
    def flush_and_verify_cache(self, endpoint: str) -> PreflightCheck: ...
    def extract_metrics(self, payload: dict[str, Any]) -> dict[str, Any]: ...

# inferbench/ports/arm_preflight.py
class ArmPreflightPort(Protocol):
    def check_cooldown(self, node_ids: Sequence[str], *, max_residual_vram_pct: float = 1.0) -> PreflightCheck: ...
    def assert_arm_fingerprint(self, endpoint: str, engine: str, expected: dict[str, Any]) -> PreflightCheck: ...
    def flush_and_verify_cache(self, endpoint: str, engine: str) -> PreflightCheck: ...
    # Gate-0 统一复用 inferbench/ports/routing_probe.py::RoutingProbePort

# inferbench/ports/study_comparator.py
class StudyComparatorPort(Protocol):
    def evaluate_study(self, bundle: StudyBundle, *, baseline_arm_id: str | None = None, stage_filter: str | None = None, pareto_axes: list[ParetoAxisSpec] | None = None) -> StudyScorecard: ...

# inferbench/ports/arm_switcher.py (P3 扩展点预留)
class ArmSwitcherPort(Protocol):
    def switch_arm(self, arm: StudyArm, *, timeout_sec: int = 600) -> SwitchResult: ...
```

### 5.1 增量 SQLite 迁移（`inferbench/adapters/storage/migrations/006_multi_arm_studies.sql`）

- **迁移加载、锁共享与时间格式约定**：
  1. 在 `SqliteExperimentRepo._init_schema()` 中幂等执行 `_MIGRATION_006`（`CREATE TABLE IF NOT EXISTS`）与 `self._ensure_column(conn, "control_jobs", "study_id", "TEXT NOT NULL DEFAULT ''")`，并更新 `upsert_job()` 写入 `study_id`。
  2. `SqliteExperimentRepo` 通过 `@property def write_lock(self) -> threading.RLock` 暴露共享写锁并注入 `StudySqliteRepo`；统一开启 `PRAGMA foreign_keys = ON;`。
  3. 全库时间戳强制使用 `datetime.now(timezone.utc).isoformat(timespec="seconds")`（尾缀 `+00:00`，严禁混用 `Z` 防止文本字典序过期比较出错）。
  4. 仓储层在写入 `winner_arm_id`、`rollback_baseline_arm_id` 与 `study_waivers.arm_id` 时强校验归属同一 `study_id`；对已关联 `study_arm_runs` 或处于 `PROMOTED` / `ROLLED_BACK` 的 Study 禁止物理删除（仅允许软归档 `ARCHIVED`）。

```sql
CREATE TABLE IF NOT EXISTS studies (
    study_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    topology_mode TEXT NOT NULL CHECK (topology_mode IN ('two_arm_ab','multi_arm_matrix','ofat_orthogonal','multi_track_tournament')),
    status TEXT NOT NULL CHECK (status IN ('DRAFT','PREFLIGHT','RUNNING','WAITING_GATE','ANALYZING','COMPLETED','PROMOTED','ROLLED_BACK','FAILED','ABORTED','ARCHIVED')),
    pending_gate_kind TEXT NOT NULL DEFAULT 'none' CHECK (pending_gate_kind IN ('none','arm_switch','wave_approval','track_winner','waiver_required','s4_fallback')),
    pending_target_id TEXT,
    gate_token_hash TEXT,
    resource_version INTEGER NOT NULL DEFAULT 1,
    owner_name TEXT NOT NULL DEFAULT '',
    default_switch_mode TEXT NOT NULL DEFAULT 'manual_gate' CHECK (default_switch_mode IN ('manual_gate','managed_k8s','managed_ssh')),
    hardware_alignment TEXT NOT NULL DEFAULT 'same_host_serial' CHECK (hardware_alignment IN ('same_host_serial','parallel_explore_serial_finals','matched_node_parallel')),
    common_invariants_json TEXT NOT NULL DEFAULT '{}',
    suite_spec_json TEXT NOT NULL DEFAULT '{}',
    suite_checksum TEXT NOT NULL DEFAULT '',
    guardrail_policy_json TEXT NOT NULL DEFAULT '{}',
    comparability_policy_json TEXT NOT NULL DEFAULT '{}',
    pareto_axes_json TEXT NOT NULL DEFAULT '[]',
    final_verdict_type TEXT NOT NULL DEFAULT 'PENDING' CHECK (final_verdict_type IN ('PENDING','SINGLE_WINNER','DUAL_POOL_COMPLEMENTARY','INCONCLUSIVE')),
    winner_arm_ids_json TEXT NOT NULL DEFAULT '[]',
    routing_split_policy_json TEXT NOT NULL DEFAULT '{}',
    verdict_rationale TEXT NOT NULL DEFAULT '',
    rollback_baseline_arm_id TEXT,
    s4_verification_status TEXT NOT NULL DEFAULT 'NOT_REQUIRED' CHECK (s4_verification_status IN ('NOT_REQUIRED','PENDING','PASSED','FAILED')),
    publication_status TEXT NOT NULL DEFAULT 'UNSEALED' CHECK (publication_status IN ('UNSEALED','SEALED','PUBLISHED','FAILED')),
    sealed_summary_sha256 TEXT,
    supersedes_summary_sha256 TEXT,
    publish_idempotency_key TEXT,
    published_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS study_tracks (
    track_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES studies(study_id) ON DELETE RESTRICT,
    seq_no INTEGER NOT NULL,
    name TEXT NOT NULL,
    track_kind TEXT NOT NULL DEFAULT 'exploration' CHECK (track_kind IN ('exploration','finals')),
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','RUNNING','COMPLETED','SKIPPED','FAILED','ABORTED')),
    winner_arm_id TEXT,
    policy_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(study_id, seq_no),
    UNIQUE(study_id, name)
);

CREATE TABLE IF NOT EXISTS study_waves (
    wave_id TEXT PRIMARY KEY,
    track_id TEXT NOT NULL REFERENCES study_tracks(track_id) ON DELETE RESTRICT,
    wave_no INTEGER NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT','PROPOSED','RUNNING','COMPLETED','SKIPPED','FAILED','ABORTED')),
    spawn_rules_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(track_id, wave_no)
);

CREATE TABLE IF NOT EXISTS study_arms (
    arm_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES studies(study_id) ON DELETE RESTRICT,
    wave_id TEXT NOT NULL REFERENCES study_waves(wave_id) ON DELETE RESTRICT,
    seq_no INTEGER NOT NULL,
    label TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('control','challenger','quality_anchor','finalist')),
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','SWITCHING','PREFLIGHT','BLOCKED','EXECUTING','COMPLETED','FAILED','SKIPPED','ABORTED')),
    switch_mode TEXT CHECK (switch_mode IS NULL OR switch_mode IN ('manual_gate','managed_k8s','managed_ssh')),
    parent_arm_id TEXT REFERENCES study_arms(arm_id) ON DELETE SET NULL,
    parent_ref_json TEXT,
    service_id TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'sglang',
    cli_params_json TEXT NOT NULL DEFAULT '{}',
    effective_server_info_json TEXT NOT NULL DEFAULT '{}',
    routing_policy_json TEXT,
    routing_sensitivity_override TEXT CHECK (routing_sensitivity_override IS NULL OR routing_sensitivity_override IN ('session_affinity_required','stateless_load','functional_only')),
    lightweight_atoms_json TEXT NOT NULL DEFAULT '[]',
    backfill_run_id TEXT,
    purpose TEXT NOT NULL DEFAULT '',
    expected_goal TEXT NOT NULL DEFAULT '',
    experiment_id TEXT,
    preflight_report_json TEXT NOT NULL DEFAULT '{}',
    verdict TEXT NOT NULL DEFAULT 'PENDING' CHECK (verdict IN ('PENDING','PASS_GREEN','PASS_YELLOW','DISQUALIFIED','INCOMPARABLE')),
    verdict_detail_json TEXT NOT NULL DEFAULT '{}',
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(study_id, label)
);

-- 1:N 不可变 Run 关联表（run_id 保留弱引用以兼容跨库离线聚合）
CREATE TABLE IF NOT EXISTS study_arm_runs (
    arm_id TEXT NOT NULL REFERENCES study_arms(arm_id) ON DELETE RESTRICT,
    run_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    replicate_idx INTEGER NOT NULL DEFAULT 1,
    run_kind TEXT NOT NULL DEFAULT 'primary' CHECK (run_kind IN ('primary','retry','s4_verification','backfill')),
    status TEXT NOT NULL DEFAULT 'RUNNING' CHECK (status IN ('RUNNING','COMPLETED','FAILED','ABORTED')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (arm_id, attempt_no, replicate_idx, run_kind),
    UNIQUE (arm_id, run_id)
);

CREATE TABLE IF NOT EXISTS study_waivers (
    waiver_id TEXT PRIMARY KEY,
    study_id TEXT NOT NULL REFERENCES studies(study_id) ON DELETE RESTRICT,
    arm_id TEXT REFERENCES study_arms(arm_id) ON DELETE SET NULL,
    waiver_code TEXT NOT NULL CHECK (waiver_code IN ('COMPARABILITY_SUITE_MISMATCH','COMPARABILITY_ENV_MISMATCH','GENERIC_SCOPE_OVERRIDE','FINALS_WINDOW_EXPIRED')),
    reason TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_study_arms_wave ON study_arms(wave_id, seq_no);
CREATE INDEX IF NOT EXISTS idx_study_arms_exp ON study_arms(experiment_id);
CREATE INDEX IF NOT EXISTS idx_study_arm_runs_run ON study_arm_runs(run_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_study_arm_runs_active ON study_arm_runs(arm_id, replicate_idx, run_kind) WHERE is_active = 1;
CREATE INDEX IF NOT EXISTS idx_study_waivers_study ON study_waivers(study_id);
```

### 5.2 REST API 契约（`inferbench/interfaces/control_api/routes_studies.py`）

严格对齐 `inferbench/interfaces/control_api/routes_experiments.py` 路由前缀 `/v1/*`：
- **请求头**：`X-Actor`（默认 `human`）、`If-Match`（`int(if_match.strip().strip('"'))`）、`Idempotency-Key`、`X-Lease-TTL-Seconds`（`5..3600`，默认 `600`）。
- **双模寻址**：`{arm_ref}` 支持 `arm_id` 或 `label`；`{track_ref}` 支持 `track_id` 或 `name`。
- **显式状态码**：`POST /v1/studies` 显式声明 `status_code=201`；异步 Job 接口（`confirm` / `resume` / `finals` / `s4`）显式声明 `status_code=202` 并返回 `job_id`。

| 方法与路径 | 功能说明 | 关键头 / 参数 / 响应语义 |
| :--- | :--- | :--- |
| `POST /v1/studies` | 创建多臂 Study（Canonical Spec，支持内联 `backfill_run_id`） | `X-Actor`，`201` + `resource_version` |
| `POST /v1/studies/aggregate` | 历史 Run 离线快速聚合成 Study（`--arm` 默认 `challenger`，支持显式 `role`） | `X-Actor`，`201`，初始 `ANALYZING → COMPLETED` |
| `GET /v1/studies` | 列表查询 Study | Query: `status`, `topology_mode`, `owner_name` |
| `GET /v1/studies/{study_id}` | 获取 Study 完整树状结构与 `resource_version` | — |
| `PATCH /v1/studies/{study_id}` | 更新 `DRAFT` / `WAITING_GATE` 态 Study 配置 | `If-Match`, `X-Actor` |
| `POST /v1/studies/{study_id}/validate` | 静态不变量与 `EngineValidationRule` 预检 | 零副作用只读，返回 `errors` / `warnings` |
| `POST /v1/studies/{study_id}/arms/{arm_ref}/preflight` | 单臂在线 Preflight（`dry_run=true` 严格零副作用） | Query: `dry_run=false` |
| `POST /v1/studies/{study_id}/confirm` | 启动 Study 编排执行（异步 Job） | `If-Match`, `Idempotency-Key`, `X-Actor`, `X-Lease-TTL-Seconds`, Body: `{switch_mode_override?, auto_resume_if_idle?}`，`202` |
| `POST /v1/studies/{study_id}/resume` | 解除 `WAITING_GATE`（支持 `gate_token` 回调或审批 Wave 2 草案） | `If-Match`, `Idempotency-Key`, `X-Actor`, `X-Lease-TTL-Seconds`, Query: `token?`, Body: `{target_arm_ref?, approved_wave_arms?}`，`202` |
| `POST /v1/studies/{study_id}/arms/{arm_ref}/retry` | 对 `BLOCKED`/`FAILED` 臂发起重试（追加 `attempt_no`） | `If-Match`, `Idempotency-Key`, `X-Actor`，`202` |
| `POST /v1/studies/{study_id}/arms/{arm_ref}/skip` | 跳过故障挑战臂 | `If-Match`, `X-Actor`, Body: `{reason}` |
| `POST /v1/studies/{study_id}/abort` | 中止 Study 并级联终止活跃子 Run 与释放租约 | `If-Match`, `X-Actor`, Body: `{reason}` |
| `POST /v1/studies/{study_id}/waivers` | 写入可比性/超期豁免审计记录 | `If-Match`, `X-Actor`, Body: `{arm_ref?, waiver_code, reason, auto_resume?}` |
| `GET /v1/studies/{study_id}/scorecard` | 计算 K 臂记分卡、统计 CI、三态可比性与 Ghost 帕累托数据 | Query: `baseline_arm_ref`, `stage_filter`, `pareto_axes` |
| `POST /v1/studies/{study_id}/tracks/{track_ref}/select-winner` | 锁定 Track 胜出臂与三态裁决 | `If-Match`, `X-Actor`, Body: `{winner_arm_refs, final_verdict_type?, routing_split_policy?, reason}` |
| `POST /v1/studies/{study_id}/finals` | 一键装配并确认启动同机同窗 `Finals` Track | `If-Match`, `Idempotency-Key`, `X-Actor`, `X-Lease-TTL-Seconds`，`202` |
| `POST /v1/studies/{study_id}/s4` | 为终胜臂（或递补亚军）触发 `S4` 摸顶验证 | `If-Match`, `Idempotency-Key`, `X-Actor`, Body: `{arm_ref}`，`202` |
| `POST /v1/studies/{study_id}/promote` | 两阶段幂等晋级（`phase=seal | publish | all`） | `If-Match`, `Idempotency-Key`, `X-Actor`, Body: `{winner_arm_refs, rollback_baseline_arm_ref, supersedes_summary_sha256?, phase?}` |
| `POST /v1/studies/{study_id}/rollback` | 回退至 `rollback_baseline_arm_id`（仅允许 `PROMOTED` 态） | `If-Match`, `Idempotency-Key`, `X-Actor`, Body: `{reason}` |

#### HTTP 错误映射、`ErrorEnvelope` 响应结构与 SSE 事件契约
- **异常 → HTTP 状态码**：`KeyError → 404`、`PermissionError → 403`、`NodeTransportError → 503`、`OptimisticLockError / LeaseConflictError → 409`、`ValueError → 400`（所有 Study 路由统一 `ValueError → 400`，不沿用 `abort_experiment` 的 `409`）。
- **结构化 `ErrorEnvelope` HTTP 包装**：统一返回 `{"detail": envelope.to_dict()}`（含 `layer: ErrorLayer`、`code`、`message`、`retryable`、`hint`、`trace_id`）。
  - **阻断错误码**：`PREFLIGHT_PARAM_DRIFT`（`EXECUTION`）、`GATE0_PROTOCOL_MISMATCH`（`EXECUTION`）、`CACHE_NOT_FLUSHED`（`EXECUTION`）、`COMPARABILITY_GUARD_BLOCKED`（`VALIDATION`）、`LEASE_CONFLICT`（`CONTROL_PLANE`）、`UNSAFE_SPAWN_RULE`（`VALIDATION`）。
  - **非阻断告警码（`warnings` 列表，不触发 HTTP 4xx）**：`OFAT_CONFOUNDING_WARN`、`THERMAL_THROTTLE_WARN`。
- **SSE 实时事件（对齐 `routes_experiments.py:219` `id: {seq}\ndata: {json}\n\n` 帧格式，每条 JSON 必含 `seq` 与 `event_type`）**：
  - `study.status_changed`: `{"seq", "event_type": "study.status_changed", "study_id", "from_status", "to_status", "pending_gate_kind", "resource_version"}`
  - `study.arm.preflight_done`: `{"seq", "event_type": "study.arm.preflight_done", "study_id", "arm_id", "label", "passed", "checks"}`
  - `study.waiting_gate`: `{"seq", "event_type": "study.waiting_gate", "study_id", "pending_gate_kind", "pending_target_id", "ready_to_resume", "suggested_command"}`
  - `study.wave_proposed`: `{"seq", "event_type": "study.wave_proposed", "study_id", "track_id", "wave_no", "proposed_arms"}`

### 5.3 CLI 命令族（`inferbench/interfaces/cli/cmd_study.py`）

```bash
# 1. 创建与静态校验
inferbench study create -f study_1222_deepseek_v4_flash.yaml --validate

# 2. 离线聚合历史 Run
inferbench study aggregate --name "1221-3arm-baseline" \
  --control run_1221a:A0 --arm run_1221b:B0 --arm run_ref:REF_NODE --quality-anchor run_a3:A3 \
  --out report_3arm.html

# 3. 单臂 Preflight（支持 --dry-run 只读）
inferbench study preflight --study STU-1222 --arm B2 [--dry-run]

# 4. 编排执行、gate_token/审批恢复、容错、豁免与中止
inferbench study run --study STU-1222 --switch-mode manual_gate [--auto-resume-if-idle]
inferbench study resume --study STU-1222 --arm B3 [--token <gate_token>] [--approve-wave A_W2_B3,A_W2_MRR24]
inferbench study retry-arm --study STU-1222 --arm B2
inferbench study skip-arm --study STU-1222 --arm B2 --reason "已知驱动异常"
inferbench study waiver add --study STU-1222 --code FINALS_WINDOW_EXPIRED --reason "维护窗口跨日" [--arm DP-Prod] [--auto-resume]
inferbench study abort --study STU-1222 --reason "维护窗口变更"

# 5. 记分卡、选优、Finals、S4、两阶段晋级与回滚
inferbench study scorecard --study STU-1222 --baseline A0 --format html --out scorecard_1222.html
inferbench study select-winner --study STU-1222 --track DP4+EP4 --winner DP-Prod
inferbench study finals --study STU-1222 --confirm
inferbench study s4 --study STU-1222 --arm DP-Prod
inferbench study promote --study STU-1222 --winner DP-Prod --rollback-baseline A0 --phase all [--supersedes <sha256>]
inferbench study rollback --study STU-1222 --reason "线上长上下文延迟回退"
```

---

## 六、端到端样例映射：用 Canonical Study Spec 声明 1222 双路线实验

以下样例与 §2.2、§3.3、§5.1 及 `topology-aware-atomic-routing-design.md` v3.0 **100% 对齐**（`seq_no` 由加载器按 YAML 数组顺序自动生成 `1..N`）：

```yaml
study_id: STU-2026W52-1222-DSV4F
name: DeepSeek-V4-Flash TP-Only vs DP4+EP4 总分总优化实验
description: 1222 双路线总-分-总多臂对照研究（P1 单机串行 / P2 分级并行）
topology_mode: multi_track_tournament
default_switch_mode: manual_gate
hardware_alignment: parallel_explore_serial_finals

common_invariants:
  kv_cache_dtype: fp8_e4m3
  page_size: 256
  mem_fraction_static: 0.85
  cuda_graph_max_bs: 64
  enable_mixed_chunk: false
  context_length: 262144
  dist_timeout: 1800
  watchdog_timeout: 600

suite_spec:
  atoms: [s1_short_sweep, s2a_cold_64k, s2b_coding_105k_20t, s2c_kv_wall_6m, s3_mixed_oversub, q1_five_dim_intel]
  ignore_eos_perf: true
  max_tokens_by_atom: {}
  rounds_by_atom: { s2b_coding_105k_20t: 20 }
  replicates: 1
  warmup_requests: 8
  prompt_seed: 20261222
  telemetry_t1_enabled: true
  telemetry_interval_sec: 5

guardrail_policy:
  p0_safety_floor:
    error_count_max: 0
    retracted_delta_max: 0
    ttft_gt_120s_count_max: 0
    hbm_peak_pct_max: 92.0
    ram_peak_pct_max: 85.0
  p0_quality_gates:
    tag_leak_count_max: 0
    ufffd_count_max: 0
    empty_content_count_max: 0
    dp_accept_spread_max: 0.8
    lcb45_delta_vs_quality_anchor_min: -1
  p1_slo_targets:
    s2b_tpot_p95_ms: { green_max: 45.0, yellow_max: 50.0 }
    s2b_hot_cache_hit_rate: { green_min: 0.90, yellow_min: 0.85 }
    s3_short_ttft_p95_regression_pct: { yellow_max: 20.0 }
  noise_floor_pct: 3.0

comparability_policy:
  require_same_suite_checksum: true
  require_same_hardware_class_fingerprint: true
  forbid_mixed_semantic_scope: true
  finals_max_window_hours: 24

tracks:
  - name: TP-Only
    track_kind: exploration
    waves:
      - wave_no: 1
        name: Wave 1 正交初筛
        arms:
          - label: A0
            role: control
            engine: sglang
            cli_params: { tp_size: 4, dp_size: 1, chunked_prefill_size: 8192, schedule_policy: fcfs, speculative_block_size: 2, max_running_requests: 16 }
            effective_server_info: { tp_size: 4, dp_size: 1, chunked_prefill_size: 8192, schedule_policy: fcfs, speculative_block_size: 2, max_running_requests: 16 }
          - label: A1
            role: challenger
            parent_label: A0
            engine: sglang
            cli_params: { chunked_prefill_size: 4096 }
            effective_server_info: { chunked_prefill_size: 4096 }
          - label: A2
            role: challenger
            parent_label: A0
            engine: sglang
            cli_params: { schedule_policy: lpm }
            effective_server_info: { schedule_policy: lpm }
          - label: A3
            role: quality_anchor
            parent_label: A0
            engine: sglang
            cli_params: { speculative_algorithm: null }
            lightweight_atoms: [q1_five_dim_intel]
      - wave_no: 2
        name: Wave 2 条件深调
        spawn_rules:
          - when:
              all:
                - { arm: A1, metric: s2b_tpot_p95_ms, op: gt, value: 50.0 }
                - { arm: A1, metric: s2b_tpot_p95_ms, op: lte, value: 60.0 }
            propose_arms:
              - { label: A_W2_CHUNK2048, role: challenger, parent_label: A1, cli_params: { chunked_prefill_size: 2048 }, effective_server_info: { chunked_prefill_size: 2048 } }
          - when:
              all:
                - { arm: A1, metric: s2b_tpot_p95_ms, op: lte, value: 45.0 }
                - { arm: A0, metric: arm_verdict, op: in, value: [PASS_GREEN, PASS_YELLOW] }
            propose_arms:
              - { label: A_W2_B3, role: challenger, parent_label: A1, cli_params: { speculative_block_size: 3 }, effective_server_info: { speculative_block_size: 3 } }
              - { label: A_W2_MRR24, role: challenger, parent_label: A1, cli_params: { max_running_requests: 24, cuda_graph_max_bs: 96 }, effective_server_info: { max_running_requests: 24, cuda_graph_max_bs: 96 } }
          # 注：(45, 50] 黄区直接保留 A1 进入 Finals 候选；> 60 终止 TP-Only 深入并优先聚焦 DP4+EP4

  - name: DP4+EP4
    track_kind: exploration
    waves:
      - wave_no: 1
        name: Wave 1 基线与投机对照
        arms:
          - label: B0
            role: control
            engine: sglang
            routing_policy: { dp_routing_owner: client_routed, wire_mode: json_body, routing_fallback_mode: strict }
            routing_sensitivity_override: session_affinity_required
            cli_params: { tp_size: 4, dp_size: 4, ep_size: 4, enable_dp_attention: true, chunked_prefill_size: 16384, speculative_block_size: 3, max_running_requests: 32 }
            effective_server_info: { tp_size: 4, dp_size: 4, ep_size: 4, enable_dp_attention: true, chunked_prefill_size: 4096, speculative_block_size: 3, max_running_requests: 32 }
          - label: B1
            role: challenger
            parent_label: B0
            engine: sglang
            routing_policy: { dp_routing_owner: client_routed, wire_mode: json_body, routing_fallback_mode: strict }
            routing_sensitivity_override: session_affinity_required
            cli_params: { speculative_algorithm: null }
      - wave_no: 2
        name: Wave 2 块大小与分块细调
        arms:
          - label: B2
            role: challenger
            parent_label: B0
            engine: sglang
            routing_policy: { dp_routing_owner: client_routed, wire_mode: json_body, routing_fallback_mode: strict }
            routing_sensitivity_override: session_affinity_required
            cli_params: { speculative_block_size: 2 }
            effective_server_info: { speculative_block_size: 2 }
          - label: B3
            role: challenger
            parent_label: B2
            engine: sglang
            routing_policy: { dp_routing_owner: client_routed, wire_mode: json_body, routing_fallback_mode: strict }
            routing_sensitivity_override: session_affinity_required
            cli_params: { chunked_prefill_size: 8192 }
            effective_server_info: { chunked_prefill_size: 2048 }
      - wave_no: 3
        name: Wave 3 生产态引擎亲和验证（无环限定引用 Wave 1–2 胜者）
        arms:
          - label: DP-Prod
            role: challenger
            parent_ref: { kind: wave_winner, track: DP4+EP4, wave_nos: [1, 2] }
            engine: sglang
            routing_policy: { dp_routing_owner: service_internal, wire_mode: none, routing_fallback_mode: best_effort }
            cli_params: { load_balance_method: prefix_match_bounded }
            effective_server_info: { load_balance_method: prefix_match_bounded }

  - name: Finals
    track_kind: finals
    policy:
      require_same_host_same_window_hours: 24
      inherit_track_winners: [TP-Only, DP4+EP4]
      post_winner_verification: [s4_soak_1800s_c8, s4_coding_180k]
```

---

## 七、Clean Architecture 落点与分阶段实施路线（DetailedRange）

严格遵守 `tests/inferbench/test_clean_architecture_boundaries.py` 依赖方向 **`interfaces → application → ports → domain ← adapters`**（`application` 禁止导入 `adapters` / `interfaces`；`ports` 禁止导入 `application` / `adapters` / `interfaces`）。
**LOC 与打包门禁口径**：全部新增/重构的 Study 模块单文件 `≤ 800 LOC`（现存 `models.py` 816 LOC、`sqlite_repo.py` 983 LOC 为历史豁免）；**每个 PR（PR-1..PR-5）合入时均须同步将其新增文件加入 `inferbench/adapters/packaging.py`（`OfflineKitBuilder`）与 `test_atomic_and_ledger_modules_respect_loc_budget` 的 `checked` 白名单**。

### 7.1 模块职责与单文件 LOC 预算

| 阶段 | 文件路径（仓库相对路径） | 变更类型 | 职责摘要 | LOC 预算 |
| :--- | :--- | :--- | :--- | :---: |
| **P0** | `inferbench/domain/study.py` | `[new]` | 枚举、实体、状态机转移表、Canonical Spec 与 `RoutingSplitPolicy` | `≤ 500` |
| **P0** | `inferbench/domain/wave_rules.py` | `[new]` | 纯函数结构化 AST `spawn_rules` 求值器与 `parent_ref` DAG 环检测 | `≤ 220` |
| **P0** | `inferbench/domain/policies.py` | `[modify]` | 新增结构化 `GuardrailPolicy` 与策略注入（无参调用保持向后兼容） | 净增 `≤ 120` |
| **P0** | `inferbench/ports/errors.py` | `[new]` | 迁入 `OptimisticLockError`、`LeaseConflictError`（`sqlite_repo.py` 保留 re-export） | `≤ 40` |
| **P0** | `inferbench/ports/study_repo.py` | `[new]` | `StudyRepoPort` 协议定义 | `≤ 140` |
| **P0** | `inferbench/ports/study_comparator.py` | `[new]` | `StudyComparatorPort` 协议定义 | `≤ 80` |
| **P0** | `inferbench/adapters/storage/migrations/006_multi_arm_studies.sql` | `[new]` | 6 张表（含 `study_arm_runs`、`study_waivers`）与约束/部分唯一索引 | `≤ 200` |
| **P0** | `inferbench/adapters/storage/sqlite_repo.py` | `[modify]` | `_init_schema()` 幂等加载 `_MIGRATION_006` + `_ensure_column(control_jobs.study_id)` + `upsert_job()` 写 `study_id` + 暴露 `@property write_lock` + 修复 `release_lease`/`purge_expired_leases` 同步清理 `lease_scopes` + 新增 `acquire_leases_atomic()` | 净增 `≤ 90` |
| **P0** | `inferbench/adapters/storage/study_sqlite_repo.py` | `[new]` | `StudyRepoPort` SQLite 实现（共享 `write_lock`、乐观锁、软归档、跨 Study 校验） | `≤ 600` |
| **P0** | `inferbench/adapters/analysis/comparability_guard.py` | `[new]` | 三态可比性守卫、`suite_checksum`、`hardware_class_fingerprint` vs `node_identity`、`QUALITY_ANCHOR` 豁免 | `≤ 380` |
| **P0** | `inferbench/adapters/analysis/pareto_frontier.py` | `[new]` | 声明式 `ParetoAxisSpec`、非支配排序、`Ghost Pareto Overlay` | `≤ 320` |
| **P0** | `inferbench/adapters/analysis/multi_arm_comparator.py` | `[new]` | 编排层：K 臂记分卡、Replicates/Bootstrap CI、`OR` 平局门禁与三态裁决 | `≤ 480` |
| **P0** | `inferbench/adapters/analysis/perf_comparator.py` | `[modify]` | 修复 `compute_goodput_metrics`（含单 Token 豁免）与 `_dict_to_normalized` 透传 `empty_content_count`/`tag_leak_count`；`compare_s1_ab` 委托 `MultiArmComparator` | 净增 `≤ 60` |
| **P0** | `inferbench/adapters/analysis/report_renderer.py` | `[modify]` | 扩展多臂记分卡、Ghost 帕累托内联 SVG 与 Request Trace 下钻入口 | 保持 `≤ 800` |
| **P0** | `inferbench/adapters/packaging.py` | `[modify]` | 将各 PR 新增 Study 模块与迁移加入 `OfflineKitBuilder` 白名单 | 净增 `≤ 30` |
| **P0** | `inferbench/interfaces/cli/cmd_study.py` | `[new]` | `inferbench study` 全量 CLI 命令族 | `≤ 500` |
| **P1** | `inferbench/ports/engine_rule_pack.py` | `[new]` | `EngineValidationRule`（静态）与 `EngineRuntimeDriver`（运行时）协议 | `≤ 90` |
| **P1** | `inferbench/ports/arm_preflight.py` + `arm_switcher.py` | `[new]` | `ArmPreflightPort`（支持多节点）与 P3 `ArmSwitcherPort` | 各 `≤ 80` |
| **P1** | `inferbench/adapters/engines/sglang_rules.py` | `[new]` | SGLang 静态规则与运行时驱动实现 | `≤ 320` |
| **P1** | `inferbench/adapters/collectors/arm_preflight.py` | `[new]` | 冷却校验、`assert-arm`、调用 `RoutingProbePort`（Gate-0）、`flush-cache` | `≤ 420` |
| **P1** | `inferbench/application/study_validator.py` | `[new]` | 静态校验（OFAT、AST、DAG 无环、通过 `EngineValidationRule` 注入） | `≤ 360` |
| **P1** | `inferbench/application/study_orchestrator.py` | `[new]` | 单机串行编排、`gate_token` 回调、空闲轮询通知、`retry`/`skip`/`abort` | `≤ 680` |
| **P1** | `inferbench/interfaces/control_api/routes_studies.py` | `[new]` | `/v1/studies/*` REST 路由、`ErrorEnvelope` 包装与 SSE 事件推送 | `≤ 580` |
| **P2** | `inferbench/application/wave_promoter.py` | `[new]` | 调用 `domain/wave_rules.py`、Wave 2 落库、`Finals` 装配、亚军递补与 `S4` 调度 | `≤ 420` |
| **P2** | `inferbench/adapters/warehouse/warehouse_revision.py` | `[modify]` | 新增 `seal_study_revision()` 打包 Study 不可变修订 | 保持 `≤ 800` |
| **P2** | `inferbench/adapters/ledger/publication_bridge.py` | `[modify]` | 新增 `publish_study_adoption()` 两阶段幂等发布与 `rollback` 快照 | 保持 `≤ 800` |
| **P2** | `inferbench/interfaces/web_ui/app-studies.js` (+ `index.html`, `app.js` 挂载) | `[new/modify]` | 零外部 CDN 原生 JS Study 向导、记分卡与内联 SVG/Canvas 帕累托图（复用 `POST /v1/events/ticket` SSE 鉴权） | `≤ 750` |

### 7.2 分阶段交付、PR 依赖序与可执行门禁

- **推荐 PR 合入顺序**（每 PR 同步更新 `packaging.py` 与 `test_clean_architecture_boundaries.py` 白名单）：
  `PR-1 (domain + ports + 006 migration + sqlite_repo)` → `PR-2 (comparability_guard + pareto_frontier + multi_arm_comparator + perf_comparator + report_renderer + cmd_study)` → `PR-3 (ports/engine_rule_pack + sglang_rules + arm_preflight 复用 RoutingProbePort)` → `PR-4 (study_validator + study_orchestrator + routes_studies)` → `PR-5 (wave_promoter + warehouse_revision + publication_bridge + app-studies.js)`。
- **P0（1–2 周）**：`ruff check . && pytest tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_study_domain.py tests/inferbench/test_study_sqlite_repo.py tests/inferbench/test_multi_arm_comparator.py`
- **P1（2–3 周，前置依赖 `topology-aware-atomic-routing-design.md` P0 合入）**：`ruff check . && pytest tests/inferbench/test_study_validator.py tests/inferbench/test_arm_preflight.py tests/inferbench/test_study_orchestrator.py tests/inferbench/test_routes_studies.py`
- **P2（2–3 周）**：`ruff check . && pytest tests/inferbench/test_wave_promoter.py tests/inferbench/test_study_security.py tests/inferbench/test_clean_architecture_boundaries.py`
- **P3（后续演进，不在本版范围）**：基于 `ArmSwitcherPort` 实现 `MANAGED_K8S` 与 `MANAGED_SSH` 托管自动切参适配器。

### 7.3 最小四层测试矩阵

| 测试层 | 测试文件 | 必测边界用例 |
| :--- | :--- | :--- |
| **Domain 单元测试** | `tests/inferbench/test_study_domain.py` | OFAT 多变量检测、CUDA Graph（含 `dp_size=4` 与 `speculative_algorithm=null`）/ DeepEP 规则、帕累托非支配排序（平局/`None`/Ghost 灰化/`INCOMPARABLE` 空心）、`GateVerdict → ArmVerdict` 真值表（含 `UNKNOWN_LEGACY`）、`OR` 平局门禁与请求级分块 Bootstrap、`parent_ref` DAG 环检测 |
| **Storage 集成测试** | `tests/inferbench/test_study_sqlite_repo.py` | `006` + `control_jobs.study_id` 幂等迁移、`UNIQUE`/`FK`/`CHECK`、`study_arm_runs` 部分唯一索引与 `attempt_no` 递增、`release_lease`/`purge_expired_leases` 同步清 `lease_scopes`、`acquire_leases_atomic` 防死锁回滚、共享 `write_lock` 并发写、跨 Study 归属拦截与软归档保护 |
| **Adapters 契约测试** | `tests/inferbench/test_arm_preflight.py` | Mock `/get_server_info` 规范键映射与漂移阻断、`RoutingProbePort` 负对照后紧接 `flush-cache`、`perf_comparator._dict_to_normalized` 透传 `empty_content_count`/`tag_leak_count`、`compute_goodput_metrics` 单 Token 豁免与 `tpot=None` fail-closed |
| **Security & 边界测试** | `tests/inferbench/test_study_security.py` + `test_clean_architecture_boundaries.py` | `spawn_rules` 拒绝非法表达式与 `op: in` 非列表值、`gate_token` 签名防伪造、`redact_text` 与 `FORBIDDEN_TRACE_BODY_KEYS` 脱敏断言、`OfflineKitBuilder` 白名单、`≤ 800 LOC` 与 Clean Architecture 依赖方向全通过 |

---

## 八、兼容性与风险控制

1. **零破坏向后兼容**：既有 `Experiment / ExperimentPlan / Run` 数据结构、表结构、CLI 命令与 `/v1/experiments/*` 接口保持原样；仅 `inferbench/adapters/analysis/perf_comparator.py::compare_s1_ab` 委托给 `MultiArmComparator`，`inferbench/domain/policies.py::evaluate_s1_topology_ab` 保持纯领域函数独立不变，`evaluate_safety_gates(result)` 无参调用维持既有行为。
2. **防外部压测器伪对比**：当某 Arm 使用外部压测器（`semantic_scope=generic`）而对照臂使用内置 `httpx`（`semantic_scope=full`）时，`ComparabilityGuard` 强制标记 `INCOMPARABLE` 并限制在通用指标交集内展示，需写入 `GENERIC_SCOPE_OVERRIDE` 豁免留痕后方可人工放行。
3. **防敏感信息与大载荷泄漏**：`Study` 证据归档严格复用 `inferbench/domain/policies.py` 的 `redact_text(text)` 与 `FORBIDDEN_TRACE_BODY_KEYS` 守卫（配套复用 `inferbench/adapters/storage/service_leases.py` 与 `inferbench/adapters/warehouse/warehouse_revision.py`），确保配置指纹与归档包不含密钥、`gate_token` 明文或 256K 原始 Prompt 正文。
