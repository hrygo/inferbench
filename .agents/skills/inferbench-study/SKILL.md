---
name: inferbench-study
description: InferBench 多臂 A/B/N Study 编排：将对比实验想法或 Markdown 方案收敛为规范 Study Spec 并创建（`POST /v1/studies` 或 `inferbench study create`），衔接预检、门禁执行、记分卡、Finals 与采纳回滚；单实验规划转 `$inferbench-loadgen`，节点纳管转 `$inferbench-fleet`，证据入仓转 `$inferbench-analysis`。
---

# InferBench 多臂 A/B/N Study 交互式创建与编排

本技能将用户的**实验想法**或**完整实验方案 Markdown** 转化为通过静态校验的规范 Study Spec，并在集群控制面完成 Study 创建（`DRAFT`），随后衔接预检、门禁执行、多臂记分卡、Finals 与两阶段采纳/回滚闭环。

> **远程执行与权限边界（HTTP API 单真源，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL` 与 `INFERBENCH_TOKEN`，请求携带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`（完整契约见包内 `tool_contract.json` 或 `GET /v1/agent/manifest`）。**权限**：任何已认证用户均可通过个人 Token 查询、静态校验、创建或事后聚合 Study（`POST /v1/studies`、`POST /v1/studies/aggregate`），并对**自己创建的 Study** 执行全生命周期变更（`patch`/`preflight`/`confirm`/`resume`/`retry`/`skip`/`abort`/`waivers`/`select-winner`/`finals`/`s4`/`promote`/`rollback`）；管理员可操作全部 Study，普通用户操作他人 Study 返回 `403`。若在控制面宿主机本地操作状态目录，可用 `inferbench study ...`。

## 1. 入口判定：三种输入模式

收到用户输入后，先识别属于哪一类输入，决定追问策略（**绝不机械照搬模板问用户已经给出的信息**）：

| 输入模式 | 典型特征 | 处理策略 |
|---|---|---|
| **模式 A：实验想法（Idea-First）** | 一两句话目标，如「想测 SGLang 上 TP8 和 DP4+EP4 哪个长上下文更优」或「对比 3 组 speculative 参数」 | 先查实时集群服务/节点/模型，基于现状推荐默认架构与原子套件，按优先级分 1–3 轮聚焦追问补齐必填槽位 |
| **模式 B：实验方案 Markdown（Doc-First）** | 用户粘贴或指定一份 `.md` 实验方案（含背景、路线/波次/实验臂表、参数、SLO、验收标准等） | 先结构化抽取全量字段映射为 Study Spec 草案，执行**缺口审计 + 静态/引擎规则预查 + 实时服务对齐**，仅针对**缺失项或冲突项**精准追问 |
| **模式 C：历史 Run 事后聚合（Retrospective）** | 已有多个已完成的 `run_id`，只想事后聚合对比并出记分卡 | 跳过多臂编排创建，直接确认 `control` / `arm` / `quality_anchor` 映射，调用 `POST /v1/studies/aggregate`（`study-aggregate`） |

完整交互追问协议、6 维度槽位表与冲突审计清单见：[references/interactive-intake-protocol.md](references/interactive-intake-protocol.md)。

## 2. 交互式创建标准流程（5 步闭环）

### 第 1 步：实时环境摸底（严禁凭猜测填服务/模型）

在追问前先静默或显式查询集群实时状态，让追问带**真实可选项**而非开放式填空：

```bash
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/services"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/catalog/atoms"
```

- 核验目标 `service_id`、在线 `node_id`、实际部署模型与引擎（`sglang` / `vllm` / `mindie`）。
- 若目标服务尚未登记或拓扑过期，先按 `$inferbench-topology` 刷新或提醒用户确认 `service_id`；严禁编造不存在的 `service_id` 或节点。

### 第 2 步：信息抽取与缺口/冲突审计

将用户输入（想法或 Markdown）映射到规范 Study Spec 的 6 个核心维度：

1. **实验身份与拓扑模式（`topology_mode`）**：
   - `two_arm_ab`：严格 **2 个臂**（1 Control + 1 Challenger）。
   - `multi_arm_matrix`：**K ≥ 3 个臂**矩阵对比。
   - `ofat_orthogonal`：单变量正交对照；除 `control` 外，每个臂必须指定 `parent_label` / `parent_arm_id` 或 `parent_ref`，且相对父臂若同时改多个非联动参数会触发 `OFAT_CONFOUNDING_WARN`（内置联动参数对：`max_running_requests` + `cuda_graph_max_bs`）。
   - `multi_track_tournament`：多赛道总—分—总锦标赛；必须包含 **≥ 2 条 `exploration` 赛道 + 恰好 1 条 `finals` 赛道**，可配置结构化 `spawn_rules`（严禁字符串表达式，仅允许 `all`/`any` + `{arm, metric, op, value}` 安全 AST）。
2. **硬件对齐与切臂模式**：
   - `hardware_alignment`：`same_host_serial`（同机串行，默认，可比性最强）/ `parallel_explore_serial_finals`（探索并行、决赛同机串行）/ `matched_node_parallel`（同构节点并行）。
   - `default_switch_mode`：`manual_gate`（人工切臂 + `gate_token` 握手，默认安全）/ `managed_k8s` / `managed_ssh`。
3. **Track / Wave / Arm 矩阵**：
   - 每个臂唯一 `label`、`role`（`control` / `challenger` / `quality_anchor` / `finalist`）、`service_id`、`engine`、`cli_params`、`effective_server_info`、可选 `parent_label` / `parent_ref`、`purpose`、`expected_goal`。
4. **测试套件（`suite_spec`）**：
   - `atoms`（来自 26 个内置原子实验，非空）、`replicates`（`>= 1`，采用 3 级置信区间口径：`1` 为单次点估计、`2` 为极差区间、`>= 3` 为 Bootstrap 95% CI）、`warmup_requests`（默认 `8`）、`ignore_eos_perf`（默认 `true`）、`max_tokens_by_atom`、`rounds_by_atom`、`prompt_seed`；可选 `recipe_id`（仅作展示元数据，不进入 `suite_checksum` 且不回传 `compose_experiment_spec`）、`atom_overrides`（支持标量、点键及每原子 `1..32` 自定义 `stages` 逐阶段调优）、`intensity`（`single_stream`/`quick`/`standard`/`heavy`）、`engine`（`auto`/`httpx`/`evalscope`/`sglang_bench`/`vllm_bench`）、`load_mode`（`remote`/`local_agent`）、`execution_policy`（经 `ExecutionPolicy.from_mapping(..., strict=True)` 严格校验）；可选 `steady_state_window_mode`（`off`/`trim_pct`/`full_concurrency`）、`steady_state_trim_pct`（`0.0..0.35`，`trim_pct` 须 `> 0` 且按 4 位小数校验）、`open_loop_unbounded`、`input_range_ratio` / `output_range_ratio`（`0.0..0.95` ISL/OSL 确定性方差比）、`prompt_length_calibration`（`off` | `auto` 服务端 `/tokenize` 自动校准）、`context_growth_mode`（`fixed_budget` | `snowball` 真雪球多轮前缀递增）、`scoring_metric_basis`（`full_span` 默认全跨度 | `steady_state` 按 `extra.steady_state_summary` 稳态窗吞吐与延迟评判记分卡与 `per_atom_breakdown`；全部新增字段在默认值下省略以保持历史 `suite_checksum`，且权威优先于 `common_invariants`）。
5. **护栏策略（`guardrail_policy`，只紧不松）与打分契约（`scoring_policy`）**：
   - `scoring_policy`（可选，独立于 `guardrail_policy`）：声明 Scorecard v2 场景化打分预设（`interactive_chat` / `throughput_first` / `long_context_reasoning` / `offline_batch` / `quality_locked` / `strict_pareto` / `custom`，兼容历史别名）、归一化权重、绿/黄区 SLO 目标、`guardrail_violation_mode`（`hard_veto` / `soft_penalty`）与 `stage_weights`；离开 `DRAFT` 后以 `scoring_policy_sha256` 锁定并附带于记分卡。
   - `p0_safety_floor`：不得放宽系统底层数值底线（`error_count_max=0`、`retracted_delta_max=0`、`ttft_gt_120s_count_max=0`、`hbm_peak_pct_max <= 92.0`、`ram_peak_pct_max <= 85.0`）。
   - `expected_retractions`（顶层，默认 `null`）：`null` 按各臂 profile 推导（`kv_cache_eviction_thrash` 的 `retracted_delta` 仅记录，不判 P0 FAIL）；`true` 显式声明其他驱逐实验为预期回退；`false` 显式恢复严格零回退门禁。
   - `p0_quality_gates`：可选质量门禁（如 `tag_leak_count_max: 0`、`ufffd_count_max: 0`、`empty_content_count_max: 0`、`dp_accept_spread_max <= 0.8`、`lcb45_delta_vs_quality_anchor_min`）。
   - `p1_slo_targets`：不得放宽默认红黄绿线（默认 `s2b_tpot_p95_ms <= 45/50ms`、`s2b_hot_cache_hit_rate >= 0.90/0.85`、`s3_short_ttft_p95_regression_pct <= 20%`）。
6. **可比性、样本置信度/节流拦截、冷态样本保护与帕累托视角**：
   - `comparability_policy`（`require_same_suite_checksum`、`require_same_hardware_class_fingerprint`、`forbid_mixed_semantic_scope`、`finals_max_window_hours`；当各臂按阶段 `token_calibration` 的校准源不一致或 `chars_per_token` 漂移 `> 5%` 时产出非阻断诊断告警 `COMPARABILITY_CALIBRATION_MISMATCH`；当任一臂命中 `sample_confidence == "smoke"` 或 `open_loop_pacing.rate_throttled == true` 时分别触发 `STUDY_ARM_SMOKE_CONFIDENCE` / `STUDY_ARM_CLIENT_THROTTLED` 阻断告警，剥夺该臂获胜与帕累托前沿资格并将关联结论降级为 `INCONCLUSIVE`，除非显式签发 `GENERIC_SCOPE_OVERRIDE` 豁免）。
   - `common_invariants.cache_cleanup_enabled`（默认 `true`）：当套件含冷态阶段时在多轮复测（`replicates > 1`）中自动映射为 `cache_cleanup_mode="before_cold_stage"` 与 `cache_cleanup_cold_verification="lenient"`（可通过 `cache_cleanup_cold_verification="strict"|"lenient"|"off"` 显式覆写），未获权威冷态证明的冷阶段样本自动从冷态记分卡与 `per_atom_breakdown` 中排除并附 `COLD_STATE_UNVERIFIED_EXCLUDED` 告警。
   - `pareto_axes`（默认 `goodput_tok_s_per_gpu` maximize vs `s2b_tpot_p95_ms` minimize）。

### 第 3 步：精准多轮追问（Convergence Loop）

遵循以下追问纪律，避免无效反复：

1. **先展示已抽取/已确认项，再问缺口**：尤其是模式 B（Markdown 方案），先用简明摘要表列出已解析的 Track/Wave/Arm 与参数，再逐项指出缺失或冲突点。
2. **每轮最多 2–4 个高价值问题**：优先按「目标与拓扑 → 臂参数与服务绑定 → 套件/复测次数 → 护栏/切臂方式」收敛；能给出合理默认值的项采用「默认建议 + 确认/修改」方式。
3. **前置拦截已知静态错误**（不要等 `POST /v1/studies` 报错才问）：
   - `two_arm_ab` 臂数 != 2，或 `multi_arm_matrix` 臂数 < 3；
   - `multi_track_tournament` 缺少 `finals` 赛道或探索赛道 < 2；
   - `ofat_orthogonal` 非 `control` 臂缺少 `parent_label`/`parent_ref`，或单臂改动多个非联动变量；
   - SGLang 静态规则冲突：
     - `enable_dp_attention=true` 时 `cli_params.chunked_prefill_size != effective_server_info.chunked_prefill_size * dp_size`（`DP_CHUNK_SCALE_MISMATCH`）；
     - 每 rank CUDA Graph 槽位 `ceil(mrr / dp_size) * (spec_block_size + 1) > cuda_graph_max_bs`（`CUDA_GRAPH_SLOT_EXCEEDED`）或 DP 下 `> 128`（`DEEP_EP_TOKEN_LIMIT_EXCEEDED`）；
   - 用户要求放宽 P0 安全底线或 P1 默认 SLO（直接说明系统禁止放宽，确认是否改为收紧或保持默认）。

### 第 4 步：创建前最终确认（展示摘要 + 规范 Spec）

在所有必填槽位闭合且无静态错误后，向用户展示：
- **Study 摘要表**：`name`、`topology_mode`、`hardware_alignment`、`default_switch_mode`、全部 Track/Wave/Arm（含 `label`、`role`、`parent`、`service_id`、关键 `cli_params` 差异）、`suite_spec.atoms` 与 `replicates`、关键 `guardrail_policy` 阈值与潜在 `warnings`。
- 若需要留档，可同时生成规范 YAML 文件（如 `<study_slug>.yaml`）。
- 明确询问用户确认后，再执行创建。

### 第 5 步：创建 Study 并立即静态校验

创建 Study 仅持久化为 `DRAFT` 草稿，**绝不触发实际压测**。推荐在 **JSON body** 中直接传入 `"validate": true`（后端同时兼容 query 参数）：

```bash
# 方式 1：远程 HTTP API（单真源；任意已认证个人 Token 即可创建；变更/执行操作限创建人或管理员）
jq '. + {validate: true}' study_spec.json | curl -fsS -X POST \
  -H "X-Cluster-Token: $INFERBENCH_TOKEN" \
  -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  --data-binary @- \
  "$INFERBENCH_CONTROL_URL/v1/studies"

# 方式 2：控制面宿主机直接操作本地状态目录
inferbench study create -f study.yaml --validate
```

- 创建成功后返回 `study_id`、`resource_version`、`suite_checksum` 与完整树结构；也可补充调用 `POST /v1/studies/{study_id}/validate`（或本地 `inferbench study validate --study <id>`）复核 `errors` / `warnings`。
- 若用户需微调草稿，使用带乐观锁的 `PATCH /v1/studies/{study_id}`（`If-Match: <resource_version>`，本地 `inferbench study patch --study <id> -f <f>`），不要重复创建垃圾草稿。

## 3. 创建后的执行与评估衔接（硬门禁不越权）

Study 创建为 `DRAFT` 后，**未经用户再次明确确认，不得自动发起 `confirm` 执行压测**。用户要求推进执行时，按以下闭环衔接：

1. **只读 Preflight Dry-Run**：`POST /v1/studies/{study_id}/arms/{arm_ref}/preflight?dry_run=true`（`dry_run` 为 query 参数；严格绑定 `arm.service_id`，传入与之冲突的外部 `endpoint` 将被 `422 InvalidPreflightEndpointError` 拒绝），核验引擎指纹与 Gate-0 路由就绪。
2. **人工确认启动**：`POST /v1/studies/{study_id}/confirm`（必须带 `If-Match`、`Idempotency-Key`、`X-Actor`，可选 `switch_mode_override`、`auto_resume_if_idle`），启动 `StudyScheduler` 自动推进各臂与波次调度。
3. **切臂 / 波次门禁恢复**：进入 `WAITING_GATE` 后，先从 `GET /v1/studies/{study_id}` 查看可操作的 `paused_reason`：
   - **免手抄现场重探放行（推荐）**：`POST /v1/studies/{study_id}/resume` 传 `{"confirm_mode": "live_reprobe", "expected_fingerprint_ack": "<fp>"}`（CLI：`inferbench study resume --study <id> --manual-confirm`），由后端现场核验端点与参数指纹后直接放行。
   - **传统令牌握手 / 波次审批**：也可传签名 `token`（或请求头 `X-Gate-Token`）或对象数组 `approved_wave_arms`。异常处理使用 `retry-arm` / `skip-arm` / `waivers`（支持 `auto_resume: true` 自动恢复调度） / `abort`。
4. **记分卡与晋级决策**：`GET /v1/scoring-presets`（含按负载 `atoms` 推荐与 6 大场景预设）→ `GET /v1/studies/{study_id}/scorecard`（支持 Scorecard v2 无秩反转效用分、动态 Goodput SLO、Holm-Bonferroni 校正、6 类裁决、4 级证据等级、3 级 CI 与 `per_atom`；事后可用只读 `POST /v1/studies/{study_id}/scorecard/simulate` 做 What-If 试算，绝不改写锁定策略）→ `select-winner` →（锦标赛）`finals` → `s4` 摸顶验证 → 两阶段幂等 `promote`（`seal` / `publish` / `all`；需先检查 `GET /v1/studies/{study_id}` 的 `adoption_portal_configured`，未配置外部发布门户时仅做 Phase 1 本地封存或导出离线镜像）→ 异常时一键 `rollback`。
5. **Study 定向离线镜像闭环**：导出 `POST /v1/mirrors/export`（`{"mode": "studies", "study_ids": ["<study_id>"]}`）→ 同实例一键暂存 `POST /v1/mirrors/import/stage?export_id=<export_id>`（或跨环境 `--data-binary` 上传）+ `/commit` → 在隔离只读端点 `GET /v1/mirrors/batches/{batch_id}/studies*` 查看冻结对照报告（归属 `$inferbench-observability`）。
6. **Web UI 闭环协同**：所有通过本技能创建的 `DRAFT` 与状态变更都会实时同步至 Web UI 的 **A/B/N 对照（`studies`）** 工作台（4 阶段闭环进度条、待审批门禁卡片、按臂内联操作与记分卡/帕累托图），支持在对话与 Web 控制台之间无缝接力。

## 4. 强制红线

1. **草稿创建与确认执行分离**：本技能可按用户意图交互式完成 `DRAFT` 创建与静态校验，但调用 `study-confirm` / `study-finals` / `study-s4` / `study-promote` / `study-rollback` 前必须获得用户显式确认，并携带 `If-Match` + `Idempotency-Key` + `X-Actor`。
2. **绝不猜测集群事实**：`service_id`、节点、模型与实时引擎配置必须来自 `/v1/services`、`/v1/nodes` 或用户显式确认的方案；禁止虚构 ID。
3. **护栏只紧不松**：严禁构造放宽 P0 安全底线或 P1 默认红黄绿线的 `guardrail_policy`。
4. **零明文凭据与零原始 Prompt 落盘**：不在 Study YAML、日志或汇报中回显 `INFERBENCH_TOKEN`、`gate_token` 或任何 API Key。
5. **安全 AST 约束**：`spawn_rules` 仅允许结构化 AST（`all` / `any` / `{arm, metric, op, value}`），禁止拼接可执行字符串表达式。

## 5. 参考文档

- 交互式双模式追问协议（想法模式 vs Markdown 方案抽取、6 维度槽位矩阵、冲突审计清单与确认摘要卡模板）：[references/interactive-intake-protocol.md](references/interactive-intake-protocol.md)
- Canonical Study YAML/JSON Schema、4 种拓扑模式完整示例与 21 个 Study 工具三轨速查表：[references/study-spec-schema-and-examples.md](references/study-spec-schema-and-examples.md)
