# Canonical Study Spec Schema、示例与工具速查

本文档与 `inferbench/domain/study.py`、`inferbench/domain/policies.py`、`inferbench/domain/wave_rules.py`、`inferbench/application/study_service.py`、`inferbench/application/study_validator.py` 及 `inferbench/interfaces/dsh_skills/tool_contract.json` 保持严格一致。

---

## 1. Canonical Study Spec 核心字段

```yaml
name: "study-display-name"
description: "实验背景与核心假设"
topology_mode: two_arm_ab               # two_arm_ab | multi_arm_matrix | ofat_orthogonal | multi_track_tournament
default_switch_mode: manual_gate        # manual_gate | managed_k8s | managed_ssh
hardware_alignment: same_host_serial    # same_host_serial | parallel_explore_serial_finals | matched_node_parallel
common_invariants:
  model: "DeepSeek-V4-Flash"
  temperature: 0.0
suite_spec:
  atoms: ["coding_multiturn_session", "kv_cache_eviction_thrash"]
  recipe_id: ""                         # 可选展示来源，不计入 suite_checksum 且不回传 compose_experiment_spec
  intensity: standard                   # single_stream | quick | standard | heavy
  engine: auto                          # auto | httpx | evalscope | sglang_bench | vllm_bench
  load_mode: remote                     # remote | local_agent
  atom_overrides:                       # 可选：标量 / 点键 / stages (1..32) 逐阶段调优
    coding_multiturn_session:
      max_tokens: 256
  execution_policy: {}                  # 可选：strict 校验的 ExecutionPolicy 覆写
  ignore_eos_perf: true
  max_tokens_by_atom:
    coding_multiturn_session: 1024
  rounds_by_atom:
    coding_multiturn_session: 3
  replicates: 1                         # >= 1；建议正式对比 >= 3 以输出 Bootstrap CI
  warmup_requests: 8                    # >= 0
  prompt_seed: 20261222
  telemetry_t1_enabled: true
  telemetry_interval_sec: 5
  steady_state_window_mode: off         # off | trim_pct | full_concurrency（默认 off 不改变历史 suite_checksum）
  steady_state_trim_pct: 0.0            # 0.0..0.35；mode=trim_pct 时必须 > 0.0（先四舍五入至 4 位小数校验）
  open_loop_unbounded: false            # true 时仅在 request_rate > 0 下放开外部/开环并发上限
  input_range_ratio: 0.0                # 0.0..0.95；> 0 时按独立确定性种子在 [L*(1-r), L*(1+r)] 采样 ISL
  output_range_ratio: 0.0               # 0.0..0.95；> 0 时按独立确定性种子在 [M*(1-r), M*(1+r)] 采样 OSL
  prompt_length_calibration: off        # off | auto（预发压 2.0s POST /tokenize 动态校准 chars_per_token）
  context_growth_mode: fixed_budget     # fixed_budget | snowball（coding_long_horizon 真雪球多轮前缀递增）
scoring_policy:                         # 可选 Scorecard v2 场景化打分契约（独立于 guardrail_policy，生成 scoring_policy_sha256）
  preset_id: interactive_chat           # interactive_chat | throughput_first | long_context_reasoning | offline_batch | quality_locked | strict_pareto | custom
  guardrail_violation_mode: hard_veto   # hard_veto | soft_penalty
  stage_weights:
    coding_multiturn_session: 0.5
    kv_cache_eviction_thrash: 0.5
guardrail_policy:                       # 只紧不松（不可放宽系统底线）
  p0_safety_floor:
    error_count_max: 0
    retracted_delta_max: 0
    ttft_gt_120s_count_max: 0
    hbm_peak_pct_max: 92.0              # <= 92.0
    ram_peak_pct_max: 85.0              # <= 85.0
  p0_quality_gates:                     # 可选；按需启用
    tag_leak_count_max: 0
    ufffd_count_max: 0
    empty_content_count_max: 0
    dp_accept_spread_max: 0.5           # <= 0.8
  p1_slo_targets:
    s2b_tpot_p95_ms: {green_max: 45.0, yellow_max: 50.0}
    s2b_hot_cache_hit_rate: {green_min: 0.90, yellow_min: 0.85}
    s3_short_ttft_p95_regression_pct: {green_max: 20.0, yellow_max: 20.0}
  noise_floor_pct: 3.0
  expected_retractions: null              # null=按 profile 推导；true/false=显式声明/恢复严格门禁
comparability_policy:
  require_same_suite_checksum: true
  require_same_hardware_class_fingerprint: true
  forbid_mixed_semantic_scope: true
  finals_max_window_hours: 24
pareto_axes:
  - {metric: goodput_tok_s_per_gpu, direction: maximize, unit: tok/s/gpu}
  - {metric: s2b_tpot_p95_ms, direction: minimize, slo_threshold: 45.0, unit: ms}
tracks: []
```

---

## 2. 四种拓扑模式完整 YAML 模板

### 2.1 `two_arm_ab`（经典 2 臂对照）

```yaml
name: "sglang-spec-decode-ab"
description: "对比关闭/开启投机解码在 Coding 长上下文下的 Goodput 与 TPOT"
topology_mode: two_arm_ab
default_switch_mode: manual_gate
hardware_alignment: same_host_serial
suite_spec:
  atoms: ["coding_multiturn_session", "kv_cache_eviction_thrash"]
  replicates: 3
  warmup_requests: 8
tracks:
  - name: "main"
    track_kind: "exploration"
    waves:
      - wave_no: 1
        name: "Wave 1"
        arms:
          - label: "A0"
            role: "control"
            service_id: "svc-sglang-01"
            engine: "sglang"
            cli_params: {speculative_algorithm: null}
            purpose: "关闭投机解码基线"
          - label: "B0"
            role: "challenger"
            parent_label: "A0"
            service_id: "svc-sglang-01"
            engine: "sglang"
            cli_params: {speculative_algorithm: "EAGLE", speculative_block_size: 3}
            purpose: "开启 EAGLE block=3 候选"
```

### 2.2 `ofat_orthogonal`（单变量正交对照）

```yaml
name: "sglang-ofat-batch-and-chunk"
description: "单变量归因：分别评估 chunked_prefill_size 与联动 (max_running_requests, cuda_graph_max_bs)"
topology_mode: ofat_orthogonal
default_switch_mode: manual_gate
hardware_alignment: same_host_serial
suite_spec:
  atoms: ["context_length_ladder", "prefix_cold_warm_pair"]
  replicates: 2
tracks:
  - name: "ofat"
    track_kind: "exploration"
    waves:
      - wave_no: 1
        name: "Wave 1"
        arms:
          - label: "A0"
            role: "control"
            service_id: "svc-sglang-01"
            engine: "sglang"
            cli_params: {chunked_prefill_size: 4096, max_running_requests: 64, cuda_graph_max_bs: 64}
          - label: "B1"
            role: "challenger"
            parent_label: "A0"
            service_id: "svc-sglang-01"
            engine: "sglang"
            cli_params: {chunked_prefill_size: 8192, max_running_requests: 64, cuda_graph_max_bs: 64}
            purpose: "单变量增大 chunked_prefill_size"
          - label: "B2"
            role: "challenger"
            parent_label: "A0"
            service_id: "svc-sglang-01"
            engine: "sglang"
            # 联动参数对 {max_running_requests, cuda_graph_max_bs} 允许同步修改而不触发 OFAT_CONFOUNDING_WARN
            cli_params: {chunked_prefill_size: 4096, max_running_requests: 96, cuda_graph_max_bs: 96}
            purpose: "联动扩容并发与 CUDA Graph 上限"
```

### 2.3 `multi_track_tournament`（多赛道总—分—总锦标赛 + 安全 AST `spawn_rules`）

```yaml
name: "tp8-vs-dp4-tournament"
description: "双路线并行探索 + 同机同窗 Finals 决赛"
topology_mode: multi_track_tournament
default_switch_mode: manual_gate
hardware_alignment: parallel_explore_serial_finals
suite_spec:
  atoms: ["coding_multiturn_session", "kv_cache_eviction_thrash", "prefill_decode_interference"]
  replicates: 3
tracks:
  - name: "track-tp8"
    track_kind: "exploration"
    waves:
      - wave_no: 1
        name: "TP8 Wave 1"
        spawn_rules:
          - when:
              all:
                - {arm: "T1-B0", metric: "arm_verdict", op: "eq", value: "PASS_GREEN"}
                - {arm: "T1-B0", metric: "goodput_tok_s_per_gpu", op: "gt", value: 120.0}
            propose_arms:
              - label: "T1-W2-B1"
                role: "challenger"
                parent_label: "T1-B0"
                service_id: "svc-tp8-01"
                engine: "sglang"
                cli_params: {tp_size: 8, chunked_prefill_size: 8192}
        arms:
          - label: "T1-A0"
            role: "control"
            service_id: "svc-tp8-01"
            engine: "sglang"
            cli_params: {tp_size: 8, chunked_prefill_size: 4096}
          - label: "T1-B0"
            role: "challenger"
            parent_label: "T1-A0"
            service_id: "svc-tp8-01"
            engine: "sglang"
            cli_params: {tp_size: 8, chunked_prefill_size: 6144}
  - name: "track-dp4"
    track_kind: "exploration"
    waves:
      - wave_no: 1
        name: "DP4 Wave 1"
        arms:
          - label: "T2-A0"
            role: "control"
            service_id: "svc-dp4-01"
            engine: "sglang"
            cli_params: {dp_size: 4, enable_dp_attention: true, chunked_prefill_size: 16384}
            effective_server_info: {dp_size: 4, enable_dp_attention: true, chunked_prefill_size: 4096}
  - name: "Finals"
    track_kind: "finals"
    policy:
      require_same_host_same_window_hours: 24
      inherit_track_winners: ["track-tp8", "track-dp4"]
    waves: []
```

> **`spawn_rules` 安全 AST 约束**：仅允许组合节点 `{"all": [...]}` / `{"any": [...]}` 与叶子节点 `{"arm": "<label>", "metric": "<name>", "op": "lt|lte|gt|gte|eq|in", "value": <scalar|list>}`；禁止表达式字符串。

---

## 3. 23 个 Study 工具双轨速查表（HTTP API / 本地 CLI）

> **权限说明**：`list_studies`、`get_study`、`validate_study`、`list_study_waivers`、`list_scoring_presets`、`get_study_scorecard`、`simulate_study_scorecard`、`get_study_arm_trace`、`create_study`、`aggregate_study` 接受普通个人 Token；其余 13 个生命周期变更操作（`patch`/`preflight`/`confirm`/`resume`/`retry`/`skip`/`abort`/`waivers`/`select-winner`/`finals`/`s4`/`promote`/`rollback`）仅限 Study 创建人（Owner）或管理员（`is_admin=true` / `INFERBENCH_CLUSTER_TOKEN`）。

| 阶段 | `tool_contract.json` 工具名 | HTTP 路由 | `inferbench study` | 关键头 / 说明 |
|---|---|---|---|---|
| 创建 | `create_study` | `POST /v1/studies` | `create -f <f> --validate` | 仅落库 `DRAFT`，不触发压测 |
| 事后聚合 | `aggregate_study` | `POST /v1/studies/aggregate` | `aggregate --control r1:A0 --arm r2:B0 --out r.html` | 历史 Run 聚合记分卡 |
| 列表 / 详情 | `list_studies` / `get_study` | `GET /v1/studies` / `/{id}` | `list` / `show --study <id>` | 只读；详情含 `paused_reason` 与 `adoption_portal_configured` |
| 修改草稿 | `patch_study` | `PATCH /v1/studies/{id}` | `patch --study <id> [-f <f>]` | 仅 `DRAFT`/`WAITING_GATE`；需 `If-Match` |
| 静态校验 | `validate_study` | `POST /v1/studies/{id}/validate` | `validate --study <id>\|-f <f>` | 只读零副作用 |
| 单臂预检 | `preflight_study_arm` | `POST /v1/studies/{id}/arms/{ref}/preflight` | `preflight --study <id> --arm <ref> --dry-run` | `?dry_run=true` 为 query 参数；严格绑定 `arm.service_id` |
| 确认执行 | `confirm_study` | `POST /v1/studies/{id}/confirm` | `confirm --study <id>` | 需人工确认 + `If-Match` + `Idempotency-Key`；启动 `StudyScheduler`（支持 `auto_resume_if_idle`） |
| 门禁恢复 | `resume_study` | `POST /v1/studies/{id}/resume` | `resume --study <id> [--manual-confirm \| --token <t>]` | `confirm_mode="live_reprobe"` 免手抄放行、`gate_token` 或对象数组 `approved_wave_arms` |
| 重试 / 跳过 | `retry_study_arm` / `skip_study_arm` | `POST /v1/studies/{id}/arms/{ref}/retry\|skip` | `retry-arm` / `skip-arm` | 需 `If-Match` |
| 中止 | `abort_study` | `POST /v1/studies/{id}/abort` | `abort --study <id> --reason <r>` | 释放租约并取消活跃 Run |
| 豁免 | `record_study_waiver` / `list_study_waivers` | `POST\|GET /v1/studies/{id}/waivers` | `waiver add\|list` | 4 枚举；支持 `auto_resume=true` 自动恢复调度 |
| 打分预设 | `list_scoring_presets` | `GET /v1/scoring-presets` | — | 6 大 Scorecard v2 场景预设与负载自动推荐（`?atoms=...`） |
| 记分卡 | `get_study_scorecard` | `GET /v1/studies/{id}/scorecard` | `scorecard --study <id> --format html --out f.html` | K 臂对比、Scorecard v2 效用分/Holm 校正、3 级 CI、`per_atom` 与 Pareto |
| 沙盒试算 | `simulate_study_scorecard` | `POST /v1/studies/{id}/scorecard/simulate` | — | 无状态只读 What-If 试算，绝不改写数据库锁定策略 |
| 锁定胜者 | `select_study_winner` | `POST /v1/studies/{id}/tracks/{t}/select-winner` | `select-winner` | `SINGLE_WINNER` / `DUAL_POOL_COMPLEMENTARY` |
| 组装决赛 | `assemble_study_finals` | `POST /v1/studies/{id}/finals` | `finals --study <id> --confirm` | 汇总各 exploration track 胜者 |
| S4 摸顶 | `start_study_s4` | `POST /v1/studies/{id}/s4` | `s4 --study <id> --arm <ref>` | 合规臂长稳/摸顶验证 |
| 两阶段采纳 | `promote_study` | `POST /v1/studies/{id}/promote` | `promote --phase all` | 幂等 `seal -> publish`（外部未配置时仅封存） |
| 一键回滚 | `rollback_study` | `POST /v1/studies/{id}/rollback` | `rollback --study <id> --reason <r>` | 回滚至 `rollback_baseline_arm_id` |
| 臂级追踪 | `get_study_arm_trace` | `GET /v1/studies/{id}/arms/{ref}/trace` | `trace --study <id> --arm <ref>` | 查询臂关联 Run 与追踪清单 |

> **离线镜像只读 Study 报告（归属 `$inferbench-observability`）**：导出 `POST /v1/mirrors/export`（`mode="studies"`, `study_ids=[...]`）并导入后，可通过隔离只读端点 `GET /v1/mirrors/batches/{batch_id}/studies`、`GET /v1/mirrors/batches/{batch_id}/studies/{study_id}` 与 `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}/scorecard`（可选 `baseline_arm_ref`、`stage_filter`）查阅冻结对照报告。
