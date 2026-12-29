---
name: inferbench-analysis
description: InferBench 离线分析与证据仓：执行 `inferbench.mirror.v2`（兼容旧 `handback_v2`）证据入库、Vault 净化、不可变修订、S0/500 题判分/TP4 分诊与 ≤16 KiB v2 摘要发布；镜像导入/对比转 `inferbench-observability`，离线拓扑转 `inferbench-topology`，口径与失败分诊转 `inferbench-loadgen` / `inferbench-qa`。
---

# InferBench 证据仓、离线分析与 v2 发布

> **部署与分发说明**：本技能随 canonical Linux 两架构统一 `inferbench-installer-*.tar.gz`、两个完整独立 `inferbench-agent-*.tar.gz`（均含完整离线分析与 11 Skills）及 Apple Silicon macOS 分析包分发；既可在部署主机本机运行，也可将导出的 `inferbench.mirror.v2`（兼容旧 `handback_v2`）归档副本交由他人独立离线分析。

> **先做意图路由**：若任务只是对实验导出快照做并发/吞吐/延迟性能归因、口径复核或运行失败分诊，先加载 `inferbench-loadgen`（指标口径）与 `inferbench-qa`（失败分诊）；本技能只负责证据入库、判分、修订与发布。`BundleIngestor` 的 schema/哈希校验不等于性能归因或失败原因。

## 0. 安装形态与初始化

> **远程获取待分析包**：本技能的离线分析不需要安装或连接 Control Plane。若要从远程 Control Plane 下载导出包，使用自己的个人 Token：`curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" -OJ "$INFERBENCH_CONTROL_URL/v1/mirrors/exports/<export_id>/download"`。

> **macOS ARM64 离线分析包**：Apple Silicon 工作站可从 GitHub Release 下载 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`，解压后直接以 `./bin/inferbench` 执行本技能全部命令——包内自带 Python 3.14 运行时与 `pydantic` / `jinja2`，无需宿主 Python、pip、外网或管理员权限。该包只用于离线分析与本机 Docker Desktop K8s 仿真宿主（真实 Control Plane / Agent 运行在 Linux arm64 容器内），不含原生 macOS 控制面、launchd/systemd 或 Linux 安装归档；`deploy/k8s/*` 脚本会改写当前 kube context 的 namespace，运行前必须确认集群归属。

| 形态 | 初始化 | 边界 |
|---|---|---|
| 完整 Linux 安装（canonical 双架构 installer 或完整独立 Agent，`inferbench-init`） | 安装后直接使用 `inferbench analyze` / `warehouse` / `publication export`；4 个 Linux canonical 包均携带全部 11 个 Skills 与完整离线分析、证据仓模块，不因架构而裁剪 | 需按 `inferbench-init` 完成 `doctor --strict` 6/6 |
| Apple Silicon macOS 分析包 | 从 GitHub Release 下载 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`，校验 `SHA256SUMS` 后解压到用户目录（无需管理员权限） | 仅离线分析 / 证据仓与本机 K8s 仿真宿主；**无原生 macOS 控制面**，不含 Linux 安装归档 / systemd / launchd，包内携带 `inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个 Skills 与 `.agents/AGENTS.md` |
| 源码 / wheel（`[analysis]`） | `python -m pip install -e ".[analysis]"` 或安装 wheel 加 `[analysis]` extra | 不依赖外部台账代码或数据库驱动；不携带便携运行时与 Skills 目录 |

```bash
# macOS ARM64 分析包：校验 → 解压 → 冒烟（不需要 sudo）
shasum -a 256 -c SHA256SUMS
mkdir -p "$HOME/inferbench-analysis"
tar -xzf inferbench-analysis-macos-arm64-<version>-<date>.tar.gz -C "$HOME/inferbench-analysis"
cd "$HOME/inferbench-analysis"
./bin/inferbench --version
./bin/inferbench analyze --archive mirror_<id>.tar.gz --output-dir out/report  # 兼容旧 handback_v2_<id>.tar.gz
./bin/inferbench warehouse migrate --db ./var/inferbench_warehouse.db
```

- 包内自带 Python 3.14 运行时与 `pydantic` / `jinja2`，目标机不需要宿主 Python、pip、外网；**不要对该包执行 `doctor --strict` 6/6 门禁**。
- 在 macOS 上运行本机 Docker Desktop K8s 仿真时：`export PATH="$PWD/runtime/bin:$PATH"` → 确认 `kubectl config current-context` 归属 → `bash deploy/k8s/verify-k8s.sh`（真实 Control Plane / Agent 运行在 Linux arm64 容器内）；脚本会改写当前 kube context 的 namespace，运行前必须确认集群归属。

## 1. 核心 CLI 工作流

```bash
# 1) 一站式离线闭环分析（校验解包 + S0 审计 + 统一 500 题智能判分 + TP4 分诊 + MD/JSON/HTML）
inferbench analyze --archive mirror_<id>.tar.gz --output-dir out/report  # 兼容旧 handback_v2_<id>.tar.gz

# 2) 初始化并摄入本地证据仓（原始包进 quarantine/，净化对象进 vault/ + SQLite WAL）
inferbench warehouse migrate --db ./var/inferbench_warehouse.db
inferbench warehouse ingest --db ./var/inferbench_warehouse.db \
  --archive mirror_<id>.tar.gz --work-dir ./var/tmp/extract \
  --batch-id <BATCH_ID> --campaign-id <CAMPAIGN_ID> \
  --week-code <YYYY-Www> --resource-id <RESOURCE_ID>

# 3) 独立基线 / 候选 S1 六项门禁对比
inferbench compare --baseline base.json --candidate cand.json

# 4) 版本化重算与修订封存（--no-code-exec 可关闭 coding 子进程判分）
inferbench warehouse analyze --db ./var/inferbench_warehouse.db --round <ROUND_UID> \
  --processor-version perf-v1 --formula-version formula-v1
inferbench warehouse publish --db ./var/inferbench_warehouse.db --campaign <CAMPAIGN_ID> \
  --spec-json sealed-revision.json

# 5) 先 --dry-run 核对，再显式 POST 到周报接收方（使用 INFERBENCH_LEDGER_TOKEN）
inferbench publication export --db ./var/inferbench_warehouse.db --revision <REVISION_ID> \
  --producer-instance-id <INSTANCE_ID> --resource-id <RESOURCE_ID> \
  --stage <STAGE> --week-code <YYYY-Www> --out out/publication-v2.json --dry-run

# 6) 盘点、Vault 完整性校验与一致性备份
inferbench warehouse inspect --db ./var/inferbench_warehouse.db [--campaign <CAMPAIGN_ID>]
inferbench evidence verify --evidence-root <EVIDENCE_ROOT> --manifest <MANIFEST>
inferbench warehouse backup --db ./var/inferbench_warehouse.db --evidence-root <EVIDENCE_ROOT> --out backup.db
```

## 2. 内置分析引擎

- **`BundleIngestor`**：校验 `manifest.json`（`inferbench.mirror.v2`）与文件 SHA-256，防御路径穿越与超限成员。
- **`S0Auditor`**：`iommu=pt`、`cgroup`、`lspci_acs`、脱敏 `env_comm` 审计；二进制 GiB 反推 KV `B/token/rank`；启动脚本 AST 审计；生成 S1 `2×TP4 vs 1×TP8` 对照方案。
- **`IntelSandboxScorer`（v2.4）**：判分覆盖 `general_reasoning`（通用推理）、`tool_planning`（工具规划）、`context_retrieval`（上下文检索）、`deterministic_execution`（确定性执行）、`code_generation`（代码生成）、`math_word_problems`（数学应用题）、`chinese_subject_knowledge`（中文学科知识）、`multidisciplinary_subject_knowledge`（多学科知识）八个维度；旧维度自动归一到语义名称，旧来源名自动归一到统一题库 `builtin_intelligence_500`。整数按 `Decimal` 精确解析，选择题只接受末行明确选项；Python/HumanEval 在隔离超时子进程中固定随机种子执行隐藏测试。保留 `suite_version`，输出总通过率 `pass_rate` 与百分制 `intel_score = round(pass_rate × 100, 2)`（0–100，无有效样本时为 `null`）、相互独立的 `passed_count` 与 `http_ok_count`、`coded_pass_rate`、`truncated_count`、`empty_content_count`、`think_tag_leak_count`，以及含 `total`/`passed`/`pass_rate` 的 `dimensions`、`dimension_labels`、`difficulty_breakdown`、`suite_breakdown` 与 `suite_labels`。
- **`TPQualityTriageEngine`**：归因 TP4 质量退化至 H1–H6 根因假设（如 `H1_LOGPROB_DRIFT`、`H2_TEMPLATE_OR_REASONING_LEAK`、`H4_LONG_CONTEXT_ATTENTION_DEGRADATION`）。
- **元数据抽取（v2.2–v2.3）**：白名单提取 host baseline、SGLang `/get_server_info`、`/v1/models`、Prometheus 与 S0 硬件/启动参数。
- **`ReportRenderer`**：一次渲染 Markdown、结构化 JSON 与离线 HTML 闭环评分卡。

## 3. 统一离线镜像归档路由（`inferbench.mirror.v2`）

`mirror.v2` 是唯一离线归档格式，包含实验、Study、集群态势、长期指标/分实例指标与 preflight 环境证据。可通过零 CLI 纯 HTTP 导入任意 Control Plane，在集中式 `#offline` 工作台或隔离只读 API 中分析：
- **Upload-Once 导入（零 CLI 纯 HTTP）**：
  ```bash
  # Step A：单次上传原始字节流并校验
  curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
    -H "Content-Type: application/octet-stream" \
    --data-binary @./mirror.tar.gz \
    "$INFERBENCH_CONTROL_URL/v1/mirrors/import/stage?filename=mirror.tar.gz"
  # Step B：提交暂存（conflict_policy=skip|overwrite|error）
  curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "Content-Type: application/json" \
    -d '{"staged_token":"<staged_token>","conflict_policy":"skip"}' \
    "$INFERBENCH_CONTROL_URL/v1/mirrors/import/commit"
  ```
  集群态势/遥测进入每批次独立只读 `mirror.db`，实验/Study 以 `origin=imported` 只读入台账并关联批次；生产运行态表不被写入。
- **本技能归属的 2 个控制面 HTTP 工具（分实例指标查询）**：
  - `GET /v1/mirrors/batches/{batch_id}/metrics/instances`（`query_mirror_instance_metrics`）：支持 `service_id`、`role`、`node_id`、`q`、`sort`（组合排序如 `output_tok_s_avg:desc`）、`sort_by`、`sort_dir`、`page`、`page_size` 与 `format=json|csv`。
  - `GET /v1/mirrors/batches/{batch_id}/metrics/instances/series?instance_id=...`（`query_mirror_instance_series`）：支持含 `/` 的 K8s 实例 ID 与降采样时序查询（`instance_id`/`service_id`/`node_id`/`role`/`from_ns`/`to_ns`/`max_points`，兼容旧路由 `/{instance_id:path}/series`）。
- **离线分析路由**：其余只读分析（含离线 Study 对照报告 `/studies*`）、双快照对比与批次管理统一使用 `/v1/mirrors/batches/*` 与 `/v1/mirrors/compare`，详细 HTTP 速查见 `$inferbench-observability` 的 `references/offline-export-import-and-mirrors.md`；离线拓扑与变更历史转 `$inferbench-topology`；本地证据仓入库/判分/发布仍由本技能负责。
- **导出新镜像**：从源集群打包实验、Study、集群态势与指标，使用 `$inferbench-observability` 的 `POST /v1/mirrors/export`。

## 4. 强制红线

- **隔离与净化分离**：`quarantine/` 原始对象严禁被修订或周报引用；只有经过白名单解析、密钥扫描与脱敏的对象才可进入 `vault/`。
- **离线镜像口径严谨**：`raw`-only 镜像的 `retracted_delta_total` 与缺失指标对比差值为 `null`（展示 `—`，禁强转 `0`）；离线遥测 `granularity="auto"` 默认优先 `1m`/`15m` 连续聚合，不把稀疏 `raw` 切片当连续趋势。
- **修订不可变**：修改结论必须生成后续修订并携带 `supersedes_summary_sha256`；禁止覆盖已封存修订。
- **v2 摘要有界**：`tuning-evidence-publication/v2` 上限 **16 KiB**，严禁携带本地路径、原始包、逐请求明细或凭据；不再生成旧版 `tuning-run-ingest/v1`。

## 5. 参考速查

- Vault/Quarantine 分离规则、CAS 幂等与 v2 文档边界：[references/warehouse-and-v2-contract.md](references/warehouse-and-v2-contract.md)
- 筛选导出、统一智能导入与隔离离线镜像完整契约：参见 `$inferbench-observability`（远程通过 `GET /v1/agent/skills/inferbench-observability` 与 `GET /v1/agent/tool-contract` 获取）
