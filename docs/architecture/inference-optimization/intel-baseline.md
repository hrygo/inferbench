# 内网模型智力测试基线（Qwen4 / 500 题）

> **基线 ID**：`intel-500-qwen4-omlx-20261222` ｜ **状态**：`active` ｜ **记录时间**：`2026-12-22T10:58:10Z`
>
> 本基线用于后续内网模型智能能力测试的统一对照；未在相同题库版本和评测协议下运行的结果，不与本基线直接比较。

## 1. 基线与评测协议

| 项目 | 基线值 |
|---|---|
| 模型 | `Qwen4-35B-A3B-oQ4e-mtp` |
| 推理服务 | `oMLX 0.8.8`（`http://127.0.0.1:8000/v1/chat/completions`） |
| 主机 | `Apple M5 Max / 128 GiB / macOS 27.0.1` |
| 模型运行配置 | `max_context_window=204800`，DFlash2 开启，A8 prefill 开启 |
| 题库 | `builtin_intelligence_500` / `builtin-500-v1`，500 题 |
| 题库内容 SHA-256 | `53a43b6fff16f6e38c8aaffded3e640cb2de252095f81bd95d7b69dffd11f80e` |
| 请求集 SHA-256 | `8fadf6f1c2a674eb5afb1fdec9c109a2afaa1c50c211494d37aa2be8c4e65f73` |
| 采样与预算 | `temperature=0.0`，`seed=42`，`thinking_budget=256`，`max_tokens=2048` |
| 发压方式 | `stream=true`，`include_usage=true`，`concurrency=1` |
| 判分器 | `IntelSandboxScorer` `v2.4` / `quality-policy-v1` |

## 2. 总体结果

**456/500 通过（91.2%），判定 `WARN`**

| 指标 | 结果 |
|---|---:|
| 通过率 | 91.2%（456/500） |
| 智力分数（`intel_score`，0–100） | 91.2（`round(pass_rate × 100, 2)`） |
| HTTP 正常 | 500/500 |
| 截断 | 0 |
| 空回答 | 0 |
| think 标签泄漏 | 0 |
| 总耗时 | 1454.79s（约 24.2 min） |
| 单题延迟 P50 / P95 / 最大 | 2.58s / 5.70s / 39.63s |
| 平均 completion tokens | 324.49 |
| completion tokens 合计 | 162246 |
| reasoning tokens 合计 | 59300 |

## 3. 按能力维度

| 维度 | 通过/总数 | 通过率 |
|---|---:|---:|
| `chinese_subject_knowledge` | 94/100 | 94.0% |
| `code_generation` | 158/170 | 92.9% |
| `context_retrieval` | 6/8 | 75.0% |
| `deterministic_execution` | 8/8 | 100.0% |
| `general_reasoning` | 5/6 | 83.3% |
| `math_word_problems` | 96/100 | 96.0% |
| `multidisciplinary_subject_knowledge` | 81/100 | 81.0% |
| `tool_planning` | 8/8 | 100.0% |

## 4. 按难度

| 难度 | 通过/总数 | 通过率 |
|---|---:|---:|
| `easy` | 9/10 | 90.0% |
| `medium` | 8/10 | 80.0% |
| `hard` | 12/16 | 75.0% |
| `mixed` | 427/464 | 92.0% |

## 5. 按判分器

| 判分器 | 通过/总数 | 通过率 |
|---|---:|---:|
| `approx_float` | 1/1 | 100.0% |
| `exact_int` | 98/103 | 95.2% |
| `exact_text` | 10/10 | 100.0% |
| `humaneval_exec` | 156/164 | 95.1% |
| `mc_letter` | 175/200 | 87.5% |
| `py_exec` | 2/6 | 33.3% |
| `strict_json` | 14/16 | 87.5% |

## 6. 按类别

| 维度 | 类别 | 通过/总数 | 通过率 |
|---|---|---:|---:|
| `general_reasoning` | `calendar_reasoning` | 1/1 | 100.0% |
| `general_reasoning` | `constraint_logic` | 1/1 | 100.0% |
| `general_reasoning` | `number_theory` | 0/1 | 0.0% |
| `general_reasoning` | `probability` | 1/1 | 100.0% |
| `general_reasoning` | `rate_scaling` | 1/1 | 100.0% |
| `general_reasoning` | `system_of_equations` | 1/1 | 100.0% |
| `tool_planning` | `canary_rollback_precedence` | 1/1 | 100.0% |
| `tool_planning` | `predicate_precedence` | 1/1 | 100.0% |
| `tool_planning` | `replay_mismatch_tie_break` | 1/1 | 100.0% |
| `tool_planning` | `scheduling_diagnosis` | 1/1 | 100.0% |
| `tool_planning` | `series_delta` | 1/1 | 100.0% |
| `tool_planning` | `threshold_and_tie_break` | 1/1 | 100.0% |
| `tool_planning` | `threshold_guard` | 1/1 | 100.0% |
| `tool_planning` | `tool_routing` | 1/1 | 100.0% |
| `context_retrieval` | `cross_record_aggregation` | 0/1 | 0.0% |
| `context_retrieval` | `filtered_max` | 1/1 | 100.0% |
| `context_retrieval` | `filtered_shard_aggregation` | 1/1 | 100.0% |
| `context_retrieval` | `record_lookup` | 1/1 | 100.0% |
| `context_retrieval` | `reference_chain` | 1/1 | 100.0% |
| `context_retrieval` | `superseding_configuration_ledger` | 1/1 | 100.0% |
| `context_retrieval` | `superseding_updates` | 1/1 | 100.0% |
| `context_retrieval` | `two_field_lookup` | 0/1 | 0.0% |
| `deterministic_execution` | `deterministic_arithmetic` | 1/1 | 100.0% |
| `deterministic_execution` | `letter_sum` | 1/1 | 100.0% |
| `deterministic_execution` | `multi_stage_transform` | 1/1 | 100.0% |
| `deterministic_execution` | `ranked_tie_break_sort` | 1/1 | 100.0% |
| `deterministic_execution` | `sequence_reasoning` | 1/1 | 100.0% |
| `deterministic_execution` | `stable_sorting` | 1/1 | 100.0% |
| `deterministic_execution` | `state_machine` | 1/1 | 100.0% |
| `deterministic_execution` | `state_machine_digit_transform` | 1/1 | 100.0% |
| `code_generation` | `cyclic_rotation` | 1/1 | 100.0% |
| `code_generation` | `grid_components` | 0/1 | 0.0% |
| `code_generation` | `interval_merging` | 0/1 | 0.0% |
| `code_generation` | `lexicographic_toposort` | 0/1 | 0.0% |
| `code_generation` | `minimum_deletions` | 0/1 | 0.0% |
| `code_generation` | `program_synthesis` | 156/164 | 95.1% |
| `code_generation` | `text_normalization` | 1/1 | 100.0% |
| `math_word_problems` | `grade_school_math_word_problems` | 96/100 | 96.0% |
| `chinese_subject_knowledge` | `chinese_general_knowledge` | 94/100 | 94.0% |
| `multidisciplinary_subject_knowledge` | `advanced_multidisciplinary_knowledge` | 81/100 | 81.0% |

## 7. 使用规则

1. 后续内网模型对比以本题库版本（`builtin-500-v1`）和 `content_sha256` 为锚点；题库内容或判分器变化时新建基线，不覆盖本记录。
2. 直接比较时复用相同协议：`temperature=0.0`、`seed=42`、`thinking_budget=256`、`max_tokens=2048`、`concurrency=1`、`IntelSandboxScorer v2.4`。
3. 主指标为 `pass_rate` 与百分制 `intel_score = round(pass_rate × 100, 2)`（本基线为 91.2），同时对照 8 个能力维度（含分维度 `pass_rate`）、4 个难度档、判分器和类别 breakdown；逐题通过情况见 [intel-baseline-cases.csv](./intel-baseline-cases.csv)。
4. 题目原文、标准答案与隐藏测试见 [intel-question-bank-500.csv](./intel-question-bank-500.csv)；本基线不保存模型原始回答正文。
5. 本次仅记录 Qwen4 完整基线；Muse 未完成，不纳入基线。
