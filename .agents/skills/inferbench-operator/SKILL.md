---
name: inferbench-operator
description: 操作 InferBench 分布式压测控制面（Zone A）与离线分析（Zone B）。在规划 Hygon BW1100 / Ascend 910B3 多节点推理压测、执行人机确认后的无人值守闭环、导出脱敏 handback 快照包或触发离线分析时使用；不负责节点扩容排障、细粒度引擎路由或回归测试（分别交由 $inferbench-fleet / $inferbench-loadgen / $inferbench-qa）。
---

# InferBench 操作员技能（控制面 + 离线分析）

## 0. 控制面客户端

`inferbench api` 与 `inferbench doctor` 会自动加载 `deploy/install-control.sh` 安装的 `/etc/inferbench/dsh-client.env`（`INFERBENCH_CONTROL_URL`、`INFERBENCH_CLUSTER_TOKEN`、`INFERBENCH_SKILLS_DIR`），无需手动 `source`；显式环境变量或 `--control-url` 优先级更高。控制面服务运行期间不要直接打开状态库 SQLite：

```bash
inferbench doctor
inferbench api nodes
```

`inferbench doctor --strict` 在任一 WARN 也非零退出；六项检查 `python_runtime`、`core_dependencies`、`client_env`、`skills_and_contract`、`external_toolchains`、`control_plane` 全部 PASS 才算就绪（`external_toolchains` 走实时探测，`control_plane` 识别 `/v1/health` 的 `status: ok`；未配 `INFERBENCH_CONTROL_URL` 时该项为 WARN/跳过）。

源码环境按需安装独立发行包：`python -m pip install -e ".[control]"`（控制面）、`".[analysis]"`（离线分析）或 `".[dev]"`（完整工具链）。

## 1. 两阶段执行契约（人工确认 → 无人值守闭环）

1. **确认前（前置校验与原子组合规划）**：
   - 运行 `inferbench doctor` 与 `inferbench api nodes`（`GET /v1/nodes`；心跳超 90s 自动标为 `offline`），核验目标节点为 `online`，确认 `clock_skew_ms < 100`、`capabilities.external_runners` 与 `capabilities.listening_ports`。
   - 尚未纳管的新节点，先走 `$inferbench-fleet` 的 `bootstrap` 或 Web UI SSH 一键部署（上传 Agent 安装包 → `ssh-test` → `deploy-agent` → 轮询至 `agent_verified`），再回到本流程。
   - 运行 `inferbench api models --node-id <node_id>`（`GET /v1/nodes/{node_id}/models`，经 Node Agent 代理，兼容仅监听回环的 `local_agent` 服务）核验实时服务模型名，不依赖静态节点角色假设。
   - 优先从 13 个内置原子实验与 5 套场景配方（`quick_onboarding_check`、`coding_agent_full_suite`、`speculative_rollout_gate`、`long_ctx_chunked_tuning`、`production_goodput_sizing`）组合规划，使用复用优先的 `--engine auto`（无外部引擎时自动使用 `httpx`）：
     ```bash
     inferbench api atoms
     inferbench atoms show prefix_cold_warm_pair
     inferbench api compose --recipe coding_agent_full_suite --node-id <node_id> --model <model> --engine auto
     ```
     （`inferbench api compose ... --preview-only` 只预览 DRAFT 规格，不落库。）
   - 或使用预设实验模板（`ab`、`s1_acceptance`、`intel`、`tp_quality_probe`、`long_context`）：
     ```bash
     inferbench init-spec --preset s1_acceptance --node-id <node_id> --model <model> --output plan.json
     inferbench api plan --spec-json plan.json
     ```
   - 向用户展示阶段矩阵（`node_id`、`load_mode`、`engine`、`profile`、`model`、`concurrency`、`num_requests`、预计耗时）与 `warnings`，**等待明确确认后再执行**。

2. **确认后（单命令闭环与网关安全续接）**：
   - 交互式回合（≤90s 网关安全窗口）传入 `--total-timeout 90`；若超时未完会以 `status: "in_progress"` 退出并输出 `resume_cmd`（`--resume-job-id <job_id>`），下一回合直接续接，无需二次确认。后台或定时无人值守任务可省略或设为 `--total-timeout 3600`：
     ```bash
     inferbench api run-e2e \
       --experiment-id <exp_id> \
       --expected-version <ver> \
       --idempotency-key <key> \
       --preflight-node <node_id> \
       --output-dir var/handback \
       --total-timeout 90
     ```
   - 下一回合续接（当 `status == "in_progress"`）：
     ```bash
     inferbench api run-e2e --experiment-id <exp_id> --resume-job-id <job_id> --output-dir var/handback --total-timeout 90
     ```
   - 分步控制命令：`inferbench api confirm ... --wait --max-wait 90`、`inferbench api wait --job-id <job_id> --max-wait 90`（或 `inferbench api abort --experiment-id <exp_id>`），以及 `inferbench api export --experiment-id <exp_id> --async`、`get-export`、`download-export`。
   - 交付 `var/handback/` 路径或下载链接 `${INFERBENCH_CONTROL_URL}/v1/exports/<export_id>/download`。

## 2. 双模 × 四引擎选型要点

- **`load_mode=remote` + `engine=httpx`**：跨机压测与 A/B、Coding、Zipf、Parity、Intel 门禁默认组合。
- **`load_mode=local_agent` + `engine=httpx|evalscope|sglang_bench|vllm_bench`**：用于消除网络跳数抖动或在算力机本地执行外部基准套件（由租约看门狗托管）。
- **外部引擎就绪度**：`remote` 模式在控制机执行 `inferbench toolchain status --require evalscope --require sglang_bench`；`local_agent` 模式核对 `inferbench api nodes` 的 `capabilities.external_runners` 与 `capabilities.external_runner_versions`。`bundle_kind=portable` 为免 Torch 客户端层，`bundle_kind=native`（vLLM）需节点具备匹配的 Torch/GPU 环境；缺失或版本不匹配在 `plan` 阶段拦截。
- **离线输入边界**：外部适配器默认使用离线合成/随机负载并设置 Hugging Face 离线环境变量；精确 token 计数传入目标机本地 `extra_params.tokenizer_path`，本地 EvalScope 数据集传入 `extra_params.dataset` + `extra_params.dataset_path`。仅在显式批准时启用 `allow_tokenizer_download=true` 或 `allow_dataset_download=true`。
- **便携包边界**：便携 SGLang 客户端支持 `dataset_name=random-ids`（ShareGPT/自定义/trace 需原生安装）；便携 EvalScope 客户端支持合成 prompt 与本地 tokenizer（复杂评测集需原生依赖）。

## 3. 离线分析与离线包构建

- 构建离线包：
  ```bash
  inferbench build-kit --repo-root . --output-dir var/dist --arch multi
  ```
  默认 `--external-tools portable` 打包免 Torch 的 EvalScope/SGLang 客户端层；`--external-tools none` 生成最小核心包；`--external-tools all` 显式打包原生 vLLM（需匹配编译/运行栈）。
  - 追加 `--emit-run` 可为自包含包额外产出 `inferbench-control-*.run` 与 `inferbench-agent-*.run`，现场直接 `sudo bash ...` 一键安装；`--source-only` 或缺少自带运行时禁止生成，必要时用 `--python-bin /path/to/python3.14` 覆盖现场解释器。
- 在 Zone B 摄入 `handback_v2_*.tar.gz`、做兼容离线分析，并从封存修订发布 v2 摘要：
  ```bash
  inferbench analyze --archive var/inputs/handback_v2_<id>.tar.gz --output-dir var/output/inferbench_analysis
  inferbench warehouse ingest --db var/inferbench_warehouse.db --archive var/inputs/handback_v2_<id>.tar.gz --work-dir var/tmp/extract --batch-id <BATCH_ID> --campaign-id <CAMPAIGN_ID> --week-code <YYYY-Www> --resource-id <RESOURCE_ID>
  inferbench publication export --db var/inferbench_warehouse.db --revision <REVISION_ID> --producer-instance-id <INSTANCE_ID> --resource-id <RESOURCE_ID> --stage <STAGE> --week-code <YYYY-Www> --out var/output/publication-v2.json --dry-run
  ```

## 4. InferBench 技能家族分工

- 节点纳管、心跳、时钟漂移、S0 预检与独占租约 → `$inferbench-fleet`
- `load_mode × engine × profile`、离线 tokenizer/dataset 与 `worker_processes` → `$inferbench-loadgen`
- 证据入库/Vault 净化、离线分析、S0/AST/5D 判分、TP4 分诊与 v2 发布 → `$inferbench-analysis`
- 离线包构建、回归门禁、`ErrorEnvelope` 排障与本地 K8s 冒烟 → `$inferbench-qa`
- 完整架构与 `tool_contract.json` 映射 → `docs/architecture/inference-optimization/inferbench-agent-skills.md`
