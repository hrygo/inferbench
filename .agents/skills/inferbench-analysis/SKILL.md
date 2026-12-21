---
name: inferbench-analysis
description: 执行 InferBench 证据入库、Vault 净化、不可变修订、离线分析及 tuning-evidence-publication/v2 发布。收到 handback_v2_*.tar.gz、handback_*.tar.gz 或待发布修订时使用；不负责在线发起压测、节点管理或周报台账直写。
---

# InferBench 证据仓、离线分析与 v2 发布

> **执行边界**：离线分析在分析与归档区（Zone B）执行，不在控制面主机上运行；本技能不打入控制面离线发行包。

以共享 `inferbench.domain` 为唯一口径，统一消费 `inferbench.export.v1` 只读快照包与 `handback_*.tar.gz` 归档。

最小分析依赖：`python -m pip install -e ".[analysis]"`（需要完整 CLI/测试工具时用 `[dev]`）。该安装不依赖任何外部台账应用代码或数据库驱动。

## 核心 CLI 入口

```bash
# 1) 一站式离线闭环分析（自动解包校验 + S0 审计 + 5 维判分 + TP4 分诊 + 渲染 MD/JSON/HTML）
python3 -B -m inferbench.interfaces.cli.main analyze \
  --archive handback_v2_<id>.tar.gz \
  --output-dir out/report

# 2) 建立/迁入 Zone B 证据仓，隔离原始包并摄入逐轮观测
python3 -B -m inferbench.interfaces.cli.main warehouse migrate \
  --db ./var/inferbench_warehouse.db
python3 -B -m inferbench.interfaces.cli.main warehouse ingest \
  --db ./var/inferbench_warehouse.db \
  --archive handback_v2_<id>.tar.gz \
  --work-dir ./var/tmp/extract \
  --batch-id <BATCH_ID> --campaign-id <CAMPAIGN_ID> \
  --week-code <YYYY-Www> --resource-id <RESOURCE_ID>

# 3) 独立基线/候选 S1 6 项门禁对比
python3 -B -m inferbench.interfaces.cli.main compare \
  --baseline base.json --candidate cand.json

# 4) 对摄入返回的 round_uid 版本化重算；按审核后的 spec 封存修订
python3 -B -m inferbench.interfaces.cli.main warehouse analyze \
  --db ./var/inferbench_warehouse.db --round <ROUND_UID> \
  --processor-version perf-v1 --formula-version formula-v1
python3 -B -m inferbench.interfaces.cli.main warehouse publish \
  --db ./var/inferbench_warehouse.db --campaign <CAMPAIGN_ID> \
  --spec-json sealed-revision.json

# 5) 先导出并核对 v2 摘要，再显式 POST 到周报台账
python3 -B -m inferbench.interfaces.cli.main publication export \
  --db ./var/inferbench_warehouse.db --revision <REVISION_ID> \
  --producer-instance-id <INSTANCE_ID> --resource-id <RESOURCE_ID> \
  --stage <STAGE> --week-code <YYYY-Www> --out out/publication-v2.json --dry-run
python3 -B -m inferbench.interfaces.cli.main publication export \
  --db ./var/inferbench_warehouse.db --revision <REVISION_ID> \
  --producer-instance-id <INSTANCE_ID> --resource-id <RESOURCE_ID> \
  --stage <STAGE> --week-code <YYYY-Www> --portal-url <PORTAL_BASE_URL>

# 6) 仓库盘点、Vault 校验与一致性备份
python3 -B -m inferbench.interfaces.cli.main warehouse inspect --db ./var/inferbench_warehouse.db [--campaign <CAMPAIGN_ID>]
python3 -B -m inferbench.interfaces.cli.main evidence verify --evidence-root <EVIDENCE_ROOT> --manifest <MANIFEST>
python3 -B -m inferbench.interfaces.cli.main warehouse backup --db ./var/inferbench_warehouse.db --evidence-root <EVIDENCE_ROOT> --out backup.db
```

`warehouse ingest` 的原始字节只进入受限 `quarantine/`；白名单解析、秘密扫描和脱敏后的观测与派生结果进入 `vault/` 和 SQLite WAL Warehouse。`publication export` 只发送严格、有界、无本地路径的 `tuning-evidence-publication/v2`；`--portal-url` 时通过 `INFERBENCH_LEDGER_TOKEN` 鉴权。InferBench 不导入周报应用代码、不直接写周报 PostgreSQL，也不再生成或接收 `tuning-run-ingest/v1`。

`warehouse ingest --allow-artifact-upgrade` / `--allow-metadata-enrichment` 只做显式追加式补全：不覆盖既有封存修订，重算按版本与输入摘要去重。

## 内置分析模块与判据

- **统一解包（`BundleIngestor`）**：校验 `manifest.json`（`schema_version: "inferbench.export.v1"`）与文件 SHA256，支持 `handback_v2_*.tar.gz` 与 `handback_*.tar.gz` 归档格式。
- **S0 审计器（`S0Auditor`）**：
  - 检查 `cmdline.txt`（`iommu=pt`）、`cgroup.txt`、`lspci_acs.txt` 与白名单脱敏 `env_comm.txt`。
  - 按二进制 GiB（`1024^3`）反推实测 KV `B/token/rank`。
  - 对启动脚本执行 AST 审计（标记不推荐的 `depth` / `speculative_eagle_topk >= 3` 取值）。
  - 提供 `emit_ab_plan()` 生成 S1 `2×TP4 vs 1×TP8`（同 `total_concurrency=10`）对照方案。
  - 通过 `templates/s0_report.md.j2` 输出 Markdown 报告。
- **5 维智力计分（`IntelSandboxScorer`）**：
  - `general`（精确/子串核验）
  - `agentic`（JSON 工具调用结构与参数校验）
  - `multineedle`（多针全部命中核验）
  - `parity`（`exact_match` 与 `max_logprob_diff <= 0.05`）
  - `coding`（隔离 `python -I -B -c` 子进程超时沙箱执行单测）
- **TP4 质量分诊（`TPQualityTriageEngine`）**：`triage_probe_archive(tar_path)` 解析原始 JSON/JSONL 证据包并归因至 H1–H6 根因假设（如 `H1_LOGPROB_DRIFT`、`H2_TEMPLATE_OR_REASONING_LEAK`、`H4_LONG_CONTEXT_ATTENTION_DEGRADATION`）。
- **元数据抽取（v2.2–v2.3）**：从 host baseline 文本、SGLang `/get_server_info`、`/v1/models`、Prometheus 指标与 S0 硬件 / cmdline bundle 中按白名单提取硬件观测、运行时配置、主机基线与版本信息。`warehouse inspect` 查看清单、round 与修订；`evidence verify` 校验 Vault manifest 引用的字节。
- **intel 真实套件判分（v2.1）**：对真实 intel 记录的 general / agentic / multineedle / parity / coding 题目做结构化 grader；`warehouse analyze --no-code-exec` 可关闭代码执行类判分。
- **报告渲染（`ReportRenderer`）**：一次性生成 Markdown、结构化 JSON 与离线 HTML 闭环评分卡。

## 证据仓与 v2 发布边界

- **证据归 InferBench**：逐轮测试证据、原始观测、白名单净化对象、派生计算和不可变修订以 SQLite WAL Warehouse + Vault 为 SSOT；周报 PostgreSQL 只保留计划、业务裁决、负责人、采纳/回滚及 v2 机器投影。
- **隔离与净化分离**：`quarantine/` 原始对象不得被修订或周报引用；只有经过白名单解析、秘密扫描与脱敏的对象才能进入 `vault/` 和派生计算。
- **修订不可变**：校准后的计算按版本与输入摘要去重；修订封存后不可覆盖，修改结论必须生成后续修订并携带 `supersedes_summary_sha256`。
- **先导出后发布**：先用 `--dry-run` 核对 `resource_id`、修订号、技术门禁、比较项和文档摘要；正式导出使用原子替换，在线模式由周报接收方按同摘要幂等、同修订冲突和单调 revision 执行 CAS。
- **不暴露重明细**：v2 文档上限 16 KiB，只含摘要与 `sha256:` 引用；原始包、路径、逐请求明细和凭据禁止跨系统传输。
