---
name: inferbench-analysis
description: 执行 InferBench 离线分析、S0 硬件与启动参数审计、S1 6 项门禁 A/B 对比、5 维智力沙箱判分、TP4 质量退化 H1-H6 根因分诊及 tuning-run-ingest/v1 回流契约导出。收到 handback_v2_*.tar.gz 或 handback_*.tar.gz 时使用；不负责在线发起压测、节点管理或外部台账写库。
---

# InferBench 离线分析与回流契约导出

> **执行边界**：离线分析在分析与归档区（Zone B）执行，不在控制面主机上运行；本技能不打入控制面离线发行包。

以共享 `inferbench.domain` 为唯一口径，统一消费 `inferbench.export.v1` 只读快照包与 `handback_*.tar.gz` 归档。

最小分析依赖：`python -m pip install -e "./inferbench[analysis]"`（需要完整 CLI/测试工具时用 `[dev]`）。该安装不依赖任何外部台账应用代码或数据库驱动。

## 核心 CLI 入口

```bash
# 1) 一站式离线闭环分析（自动解包校验 + S0 审计 + 5 维判分 + TP4 分诊 + 渲染 MD/JSON/HTML）
python3 -B -m inferbench.interfaces.cli.main analyze \
  --archive handback_v2_<id>.tar.gz \
  --output-dir out/report

# 2) 分析并导出 tuning-run-ingest/v1 回流契约（建议先加 --dry-run 预览）
python3 -B -m inferbench.interfaces.cli.main analyze \
  --archive handback_v2_<id>.tar.gz \
  --output-dir out/report \
  --ingest-ledger --dry-run --ledger-output-dir out/ledger

# 3) 独立基线/候选 S1 6 项门禁对比
python3 -B -m inferbench.interfaces.cli.main compare \
  --baseline base.json --candidate cand.json

# 4) 仅导出回流契约
python3 -B -m inferbench.interfaces.cli.main sync-ledger \
  --archive handback_v2_<id>.tar.gz \
  --ledger-output-dir out/ledger --resource-id "svc:example:model"
```

`analyze --ingest-ledger` / `sync-ledger` 只生成标准契约 JSON，不写外部台账。将契约交给你的台账系统校验与幂等入库；InferBench 不导入外部应用代码，也不直接写 PostgreSQL 或任何外部存储。配置 `INFERBENCH_LEDGER_PORTAL_URL`（及可选的 `INFERBENCH_LEDGER_TOKEN`）时，契约会 POST 到该外部端点。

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
- **报告渲染（`ReportRenderer`）**：一次性生成 Markdown、结构化 JSON 与离线 HTML 闭环评分卡。

## 回流契约与写者边界

- **契约只读导出**：Control Plane 是原始实验事实唯一 SSOT；离线侧只导出带来源、去重键、原始载荷引用和校验和的 `tuning-run-ingest/v1` 文档，不直接写外部数据库。
- **幂等由接收方负责**：接收方按 `source_run_id` 幂等入库；重复的 run 应 skipped，且不得覆写人工分析或采纳结论。
- **先预览后提交**：`sync-ledger --dry-run` 只预览契约导出，不落盘。核对 `resource_id`、文档计数与告警后再正式导出。
