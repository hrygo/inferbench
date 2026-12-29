# 多臂 A/B/N Study 交互式采集与追问协议

本参考定义 `inferbench-study` 在**实验想法（模式 A）**与**完整/半完整实验方案 Markdown（模式 B）**两种输入下的槽位抽取、冲突审计、分轮追问与创建前确认协议。

---

## 1. 六维度槽位矩阵（必填 vs 可推断/默认）

| 维度 | 关键字段 | 必填性 | 默认值 / 推断规则 | 缺失时的追问方式 |
|---|---|---|---|---|
| **D1. 实验身份与拓扑** | `name`、`description`、`topology_mode` | `name` 可按主题生成；`topology_mode` 必填（可推断） | 2 臂→`two_arm_ab`；≥3 臂单赛道→`multi_arm_matrix`；强调单变量归因→`ofat_orthogonal`；多路线+决赛→`multi_track_tournament` | 给出推断出的拓扑模式并确认是否需要多波次或决赛赛道 |
| **D2. 对照臂矩阵** | `tracks[].waves[].arms[]`：`label`、`role`、`cli_params`、`effective_server_info`、`parent_label`/`parent_ref`、`engine` | **必填**（至少 2 个臂且有明确 `control` 基线） | `engine` 默认对齐目标服务实测引擎（如 `sglang`）；第 1 臂默认 `control`，其余 `challenger` | 追问基线配置（Control）与每个候选臂（Challenger）到底改了哪几个参数 |
| **D3. 服务与硬件对齐** | `service_id`、`hardware_alignment`、`default_switch_mode` | `service_id` 推荐绑定（实时 `/v1/services`）；后两项可默认 | `hardware_alignment=same_host_serial`；`default_switch_mode=manual_gate` | 列出 `/v1/services` 实测可选服务列表供用户选择；确认同机串行还是多机并行 |
| **D4. 压测套件与复测** | `suite_spec.atoms`、`replicates`、`warmup_requests`、`max_tokens_by_atom`、`rounds_by_atom`、`ignore_eos_perf`、`steady_state_window_mode`、`steady_state_trim_pct`、`open_loop_unbounded` | `atoms` **必填**（至少 1 个） | `replicates=1`（3 级 CI：`1` 单次点估计、`2` 极差区间、`>=3` Bootstrap 95% CI）；`warmup_requests=8`；`ignore_eos_perf=true`；稳态模式默认 `off`（`trim_pct` 须 `> 0`）、`open_loop_unbounded=false` | 按目标场景（Coding 长上下文 / 吞吐摸顶 / 投机解码 / 智力质量）推荐 2–4 个内置原子实验让用户勾选 |
| **D5. 护栏与质量门禁** | `guardrail_policy.p0_safety_floor`、`p0_quality_gates`、`p1_slo_targets`、`noise_floor_pct`、`expected_retractions` | 可默认（系统内置只紧不松底线） | P0：`error=0, retracted=0, ttft>120s=0, HBM<=92%, RAM<=85%`；P1：`s2b_tpot_p95<=45/50ms, hit_rate>=0.90/0.85`；`expected_retractions=null`（按 profile 自动推导，`true`/`false` 显式覆盖） | 仅当用户涉及量化/投机/质量敏感改动或提出自定义 SLO 时追问是否启用 `p0_quality_gates`、覆盖 `expected_retractions` 或收紧阈值 |
| **D6. 波次晋级与决赛** | `wave.spawn_rules`、`comparability_policy`、`pareto_axes`、`track.policy` | 可选（锦标赛/多波次时必填结构） | `comparability_policy` 默认全开（`finals_max_window_hours=24`）；`pareto_axes` 默认 Goodput vs TPOT P95 | 仅当用户选择多波次或 `multi_track_tournament` 时追问波次触发条件与决赛同窗时长 |

---

## 2. 模式 A：实验想法（Idea-First）分轮追问剧本

当用户只给出一句话想法（如「我想对比 SGLang 上开启 MTP 投机解码对 Coding 场景的收益」）：

### 第 1 轮（摸底 + 锁定核心对照，最多 3 问）
1. 先调用 `GET /v1/services` 与 `GET /v1/catalog/atoms` 获取真实服务与原子实验目录。
2. 简要复述理解的目标，并提出 2–3 个带推荐选项的聚焦问题：
   - **目标服务与模型**：列出当前在线的 `service_id`（含模型与引擎），请用户确认压测哪个服务。
   - **对照组与候选臂**：明确基线（A0）和候选（B0/B1…）的参数差异（若用户只说了方向，主动给出 2–3 组典型参数草案供挑选/微调）。
   - **拓扑模式**：2 臂直接确认 `two_arm_ab`；多参数组合确认 `multi_arm_matrix` 还是严格单变量 `ofat_orthogonal`。

### 第 2 轮（套件、复测与门禁，最多 3 问）
1. **压测套件**：根据场景推荐原子实验组合（例如 Coding 场景推荐 `coding_multiturn_session` + `kv_cache_eviction_thrash` + `spec_decode_code_edit`），确认 `atoms` 与 `replicates`（快速筛选用 `1`，正式统计结论建议 `3`）。
2. **切臂与对齐方式**：确认默认 `same_host_serial` + `manual_gate`（支持 `confirm_mode: "live_reprobe"` 现场重探免手抄放行，或传统 `gate_token` 恢复），或改用托管切换。
3. **质量/SLO 收紧**：是否需要 `quality_anchor` 臂或收紧 P1 TPOT/缓存命中率阈值（默认保持系统标准底线）。

### 第 3 轮（确认摘要 → 创建）
- 展示完整摘要表 + 静态规则预查结果（0 error）。
- 用户回复确认后，直接调用 `POST /v1/studies`（JSON body 含 `"validate": true`；或本地 `inferbench study create -f <study.yaml> --validate`）落库为 `DRAFT`（个人 Token 即可创建 DRAFT；后续变更与执行限创建人或管理员）。

---

## 3. 模式 B：实验方案 Markdown（Doc-First）抽取与审计剧本

当用户粘贴一段完整实验方案 Markdown 或给出本地 `.md` 文件路径时：

### 3.1 结构化抽取清单
按以下映射从 Markdown 标题、表格、YAML/代码块与正文中提取信息，**禁止忽略用户已写明的内容**：
- **标题 / 背景 / 目标** → `name`、`description`、各臂 `purpose` / `expected_goal`。
- **路线 / 阶段 / 波次 / 矩阵表格** → `topology_mode`、`tracks[]`、`waves[]`、`arms[]`（`label`、`role`、`parent_label`、`cli_params`、`effective_server_info`、`backfill_run_id`）。
- **公共不变量（硬件、模型、权重、温度、并发、请求数）** → `common_invariants` 与 `suite_spec`（`atoms`、`max_tokens_by_atom`、`rounds_by_atom`、`replicates`、`warmup_requests`、`prompt_seed`）。
- **准入/熔断/验收/SLO 表格** → `guardrail_policy`（`p0_safety_floor`、`p0_quality_gates`、`p1_slo_targets`、`noise_floor_pct`）与 `pareto_axes`。
- **条件分支 / 下一波次触发规则** → `waves[].spawn_rules`（必须转译为安全 AST `{when: ..., propose_arms: [...]}`）。

### 3.2 缺口与冲突审计清单（只问真正缺或冲突的项）
抽取完毕后，逐项核对以下 8 条硬规则：
1. **实时服务绑定**：文档中写的节点/端口/模型是否在 `/v1/services` 中有对应 `service_id`？若无，列出候选服务让用户指认。
2. **拓扑结构合法性**：
   - `two_arm_ab` 是否恰好 2 臂？
   - `multi_arm_matrix` 是否 ≥ 3 臂？
   - `multi_track_tournament` 是否至少 2 条 `exploration` 赛道 + 恰好 1 条 `finals` 赛道？
3. **OFAT 父子关系与混杂检查**：`ofat_orthogonal` 下非 `control` 臂是否都有 `parent_label`/`parent_ref`？是否存在非联动多参数同时变更（`OFAT_CONFOUNDING_WARN`）？若文档故意组合变更，询问用户是切为 `multi_arm_matrix` 还是接受 warning。
4. **原子实验名对齐**：文档中的测试项名称（如「S2b 长上下文」「S3 短请求干扰」）是否已映射到 InferBench 26 个规范 `atom_id`？若有模糊项，列出推荐映射请用户确认。
5. **SGLang 静态引擎规则**：
   - `enable_dp_attention=true` 时是否满足 `cli_params.chunked_prefill_size == effective_server_info.chunked_prefill_size * dp_size`？
   - `ceil(max_running_requests / dp_size) * (speculative_block_size + 1)` 是否超过 `cuda_graph_max_bs` 或 DP 下的 `128`？
6. **护栏只紧不松**：文档中的任何阈值是否比系统默认 P0/P1 更宽松？若更宽松，明确指出违规字段并请用户确认收紧至默认或更严。
7. **`spawn_rules` 可转译性**：文档中的自然语言条件（如「若 B1 吞吐提升 > 10% 则加测 B2」）能否无歧义转译为 `{arm, metric, op, value}`？若有歧义（如缺少对比口径或指标名），向用户澄清。
8. **历史回填（`backfill_run_id`）**：文档若声称某些基线已跑过，追问对应的 `run_id` 或确认重新执行。

### 3.3 回复格式（模式 B 首轮）
1. **已解析草案摘要**（紧凑表格：拓扑、赛道/波次/臂数、提取的原子套件、护栏要点）。
2. **待确认缺口 / 冲突清单**（编号列出，每项附默认建议；若 0 缺口 0 冲突，直接进入第 4 步请求最终确认创建）。

---

## 4. 创建前确认摘要卡模板

在调用 `POST /v1/studies`（body 含 `"validate": true`）前，向用户呈现如下确认卡：

```markdown
### Study 创建确认卡（仅落库 DRAFT，不发起压测）
- **名称 / 拓扑**：`<name>` ｜ `<topology_mode>`
- **硬件对齐 / 切臂模式**：`<hardware_alignment>` ｜ `<default_switch_mode>`
- **测试套件**：atoms=`[...]`，replicates=`<N>`，warmup=`<W>`，ignore_eos_perf=`true`
- **护栏摘要**：P0 默认底线（HBM≤92%、RAM≤85%、零错误/零回退）；P1 `<关键目标>`
- **实验臂矩阵**：
  | Track / Wave | Label | Role | Parent | Service ID | 关键参数差异（cli_params） |
  |---|---|---|---|---|---|
  | T1 / W1 | A0 | control | - | svc-xxx | 基线配置 |
  | T1 / W1 | B0 | challenger | A0 | svc-xxx | speculative_algorithm=EAGLE |
- **静态预查**：0 error / `<N>` warning（如有 warning 逐条说明）

回复「确认创建」后，我将执行 `POST /v1/studies`（body 含 `"validate": true`）生成 DRAFT Study（不会触发压测）。
```
