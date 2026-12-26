# InferBench 技术型 CTO 周报设计规范

本文档定义面向**技术型 CTO** 的「算力平台运行与推理调优周报」建设规范、离线优先数据契约、脱敏门禁与「脚本 + Skill」协作边界。

> **与运行时 11 个内置 Skills 的边界**：周报能力面向仓库维护者与研发负责人，存放于独立目录 `scripts/weekly_report/` 与 `tools/skills/inferbench-weekly-report/`，**不进入** `.agents/skills/`、Control Plane 安装包 allowlist 或 `tool_contract.json`，避免影响运行时分发契约。

## 1. 受众与核心关注点

周报服务于**技术型 CTO**，禁止按时间流水堆砌 PR/Issue 标题或空泛汇报。每周必须用**可核验硬指标 + 技术机理 + 平台杠杆 + 风险闭环**回答五个问题：

1. **调优效果**：本周哪些「模型 × 硬件栈」获得了可复现收益（吞吐、TTFT、TPOT、Goodput、SLO 拐点）？是否通过防降智质量门禁（S0/S1、500 题智能分、Parity KL）？哪些被回滚或待复测？
2. **调优技术**：本周验证或证伪了哪些关键假设（TP vs DP+EP、P/D 分离传输、KV/前缀缓存、量化精度、调度参数、TP4 H1–H6 退化归因）？哪些结论已固化为默认参数、原子实验或 runbook？有没有发现并堵住“假收益/失真指标”？
3. **平台建设**：GitHub PR 与 Issues 如何转化为**评测保真度、口径可信度、编排/运维效率与工程债务收敛**？哪些高影响问题仍 Open 或阻塞下周产出？
4. **线上运行态势**：集群算力规模与在线率、异构硬件分布、HBM/KV 水位与告警、拓扑漂移、版本一致性、实验完成/失败/中止率与 Top `ErrorEnvelope` 根因分布。
5. **智算资源产出能力（主北极星）**：聚焦**整个智算资源池的算力产出能力（Compute Productivity）**，而不是仅统计代码或实验条数——包含总卡数与异构 HBM 供给基数、**单卡/单实例有效吞吐（`tok/s/card`）**、满足 TTFT/TPOT SLO 约束的 **Goodput**、**SLO 拐点并发度**、调优带来的单位算力倍率提升、HBM/KV 与前缀缓存利用率、以及有效推理卡时 vs 空转/故障/重跑损耗。
6. **平台工程支撑效率（辅助指标）**：有效封板修订数、单次实验端到端耗时、`Issue → PR → Release` 闭环周期仅作为支撑智算资源产出能力提升的辅助度量，不得与“智算资源产出能力”混淆。

## 2. 离线优先数据架构（三路只读采集）

线上真实实验通过快照导出包传递到本机（或经并行快照导入导出 PR #151 导入本机控制面）。因此采集链路**默认离线优先，不假设可直连线上 Control Plane API**：

```mermaid
flowchart LR
    ExpTar["线下传递的导出包<br/>inferbench.export.v1 (.tar.gz)"] --> Collector["scripts/weekly_report/<br/>collect_facts.py (只读 / 纯 stdlib)"]
    PubV2["Evidence Vault 机器投影<br/>tuning-evidence-publication/v2 (.json)"] --> Collector
    GH["GitHub 研发活动<br/>PR / Issue / Release (gh 或离线 JSON)"] --> Collector
    LocalCP["可选: 导入本机后的<br/>Control Plane 只读 API"] -.显式开启.-> Collector
    Collector --> Facts["facts.json<br/>(inferbench.weekly_facts.v1, 已脱敏)"]
    Collector --> Skeleton["weekly-report-skeleton.md<br/>(预填表格 + [待接入] 占位)"]
    Facts --> Skill["tools/skills/<br/>inferbench-weekly-report"]
    Skeleton --> Skill
    Docs["docs/architecture/<br/>inference-optimization/"] -.背景依据.-> Skill
    Skill --> Report["CTO 周报定稿<br/>(YYYY-Www.md)"]
```

### 2.1 输入源与契约兼容

| 输入源 | 参数 | 契约 / 边界 |
|---|---|---|
| 实验快照包 | `--export-tar <path>`（可多次） | 读取 `inferbench.export.v1` `.tar.gz` 中的 `manifest.json`、`experiments/*/experiment.json`、`experiments/*/runs/*/run.json`；流式解析不落盘，拒绝路径穿越、绝对路径与符号链接；**预留兼容**并行 PR #151 的 `environment_snapshot.json`（`inferbench.env_snapshot.v1`）及 `origin`（`local` / `imported`）字段 |
| 证据仓摘要 | `--publication <path>`（文件或目录，可多次） | 消费 `tuning-evidence-publication/v2`（上限 `16 KiB`），按 `--week` 过滤 `week_code`；严禁直接引用 `quarantine/` 原始包，也不直连外部周报 PostgreSQL |
| GitHub 活动 | `--github-source gh\|json\|none` | `gh` 模式只读调用 `gh pr list` / `gh issue list` / `gh release list`；`json` 模式读离线文件便于复跑与测试；按时间窗筛选已合并 PR、已关闭/新增/仍 Open 高优 Issues 与 Release |
| 本机控制面（可选） | `--local-control-url <url>` + `--token-env <ENV>` | 默认关闭；仅在把线上快照导入本机控制面并显式传入地址时，只读拉取 `/v1/nodes`、`/v1/experiments`、`/v1/studies`、`/v1/observability/overview`；Token 仅从环境变量读取，严禁进入命令行参数 |

### 2.2 与并行快照导入导出工作（PR #151）的协同契约

- 本模块**只读消费**现有 `inferbench.export.v1` 与 `tuning-evidence-publication/v2`，**不修改** `handback_v2_exporter.py`、`handback_v2_importer.py`、`routes_exports.py`、`env_snapshot.py` 或 Web UI。
- 解析 `experiment.json` / `run.json` / `environment_snapshot.json` 时采用宽松读取（缺失字段记为未知/未提供，不报错），待 PR #151 合入后即可自动带出 `origin`（区分本机 vs 导入）与服务启动参数/拓扑摘要。

## 3. 平台建设分类规则（PR & Issue 聚合）

避免流水账，脚本按路径/标题/标签将 PR 归入 4 个技术维度（单条取最高优先级维度，人工可在终稿微调）：

1. **`eval_fidelity`（评测保真与目录覆盖）**：涉及 atom、profile、catalog、MECE、preset、embedding、rerank、multi-LoRA、conversation_replay、dual-stream P/D 等。
2. **`credibility_bugfix`（口径可信度与故障归因）**：涉及 fix/bug、parity、KL、SLO、warmup、tokenizer、stop attribution、ErrorEnvelope、retracted、HBM gate、metrics 对齐等。
3. **`orchestration_ops`（编排、规模化与运维效率）**：涉及 ExecutionPolicy、Study、OTA、upgrade、installer、deploy、k8s、export/import、topology、observability、refactor、SSOT 等。
4. **`docs_assets`（文档、基线与资产）**：纯文档、调优方案、baseline、SVG 或宣发套件。

闭环周期指标：对已合并且关联 `Closes/Fixes #<n>`（或标题含 `#<n>`）且在时间窗内获取到对应 Issue 创建时间的样本，计算 `Issue 创建 → PR 合并` 的小时数中位数与 P90，同时显式披露样本数 `n`，避免小样本误导。

## 4. 真实性与脱敏红线

1. **来源标签分离**：每组数据必须显式携带来源标签：`[证据仓封板]`、`[导出快照实测]`、`[本机控制面]`、`[GitHub]`、`[待接入]`、`[待人工裁决]`。
2. **禁止臆测与混口径**：未验证 PR 不得写成“已达成调优收益”；计划文档不得写成“线上实测”；缺乏质量门禁的性能增益必须显式标记缺口。
3. **默认脱敏 + Fail-Closed 校验**：
   - 自动脱敏私钥、`sk-`、`hf_`、`Bearer`、`X-Cluster-Token`、键名含密钥的 KV 值、DSN 密码、以及非 RFC 5737 示例段的 IPv4 地址（保留 `203.0.113.0/24`、`198.51.100.0/24`、`192.0.2.0/24`、`127.0.0.1`）；
   - 检测并阻断高置信凭据或原始正文泄漏（如 `prompt` / `messages` / `response_text` 等禁出键），发现即失败退出（exit code `2`），不写出未净化文件；
   - 提示移除本地文件系统绝对路径（防止带入个人目录或机器名）。
4. **周报产出默认落盘仓库外**（或 `.gitignore` 覆盖目录），避免将线上数据误提交进 Git 仓库。
5. **单卡产出分母与整池估算口径**：
   - 计算 `tok_s_per_card` / `goodput_tok_s_per_card` 时，**优先使用被测服务实际归属卡数**（`service_allocated`），缺失时才回退至节点总卡数（`node_total`）并显式标注 `card_basis`，避免将 8 卡节点上 TP4 服务的吞吐错除 8。
   - 导出快照里的 `observed_total_cards` 仅代表本周被测覆盖到的去重卡数（`pool_scope=observed_in_exports`），不得冒充整池总供给规模。
   - 整池日/周 Token 产出上限只给参考公式（`online_cards * measured_goodput_tok_s_per_card * 86400 * target_utilization`），脚本不硬编码未经核实的利用率系数，严禁将估算上限写成实测线上消耗。

## 5. 标准产出与复跑流程

```bash
# 1) 仅基于线下快照 + 证据仓投影 + GitHub 实时只读拉取生成 facts.json 与骨架
python3 scripts/weekly_report/collect_facts.py \
  --week 2026-W52 \
  --export-tar /path/to/inferbench_export_1.tar.gz \
  --publication /path/to/publications_dir \
  --github-source gh \
  --out-facts /path/to/out/2026-W52.facts.json \
  --out-skeleton /path/to/out/2026-W52.skeleton.md

# 2) 全离线复跑（使用预抓 GitHub JSON）
python3 scripts/weekly_report/collect_facts.py \
  --week 2026-W52 \
  --export-tar /path/to/inferbench_export_1.tar.gz \
  --github-source json \
  --github-dir /path/to/github_json \
  --out-facts /path/to/out/2026-W52.facts.json \
  --out-skeleton /path/to/out/2026-W52.skeleton.md
```

生成 `facts.json` 与骨架后，由 `tools/skills/inferbench-weekly-report/SKILL.md` 指导 Agent 完成技术机理归纳、口径核对与 CTO 定稿撰写。
