---
name: inferbench-weekly-report
description: 基于 InferBench 线下导出快照（inferbench.export.v1 .tar.gz）、Evidence Vault 机器投影（tuning-evidence-publication/v2 JSON）、GitHub Issues/PR/Releases 以及可选本机控制面，生成面向技术型 CTO 的「算力平台运行与推理调优周报」。当用户要求撰写、汇总或复盘 InferBench 平台运行与推理调优周报时使用；不负责发起压测、修改证据仓修订或直写外部周报数据库。
---

# InferBench CTO 周报技能（inferbench-weekly-report）

本技能与 `scripts/weekly_report/collect_facts.py` 配合使用：**脚本负责确定性只读取数、分类统计与脱敏校验；Agent 负责技术机理提炼、口径复核与面向技术型 CTO 的写作定稿**。

> **独立边界**：本技能位于 `tools/skills/inferbench-weekly-report/`，**不进入** `.agents/skills/`（避免改变 InferBench 运行时 11 个内置 Skills 与安装包契约）。如需在本机全局启用，可由用户自行软链至个人技能目录。

## 1. 适用与禁止边界

- **适用**：按周（`YYYY-Www`，默认 UTC+8 周一至周日）产出给技术型 CTO 看的算力平台运行态势、推理调优效果与技术沉淀、平台建设（Issues/PR/Release）、产出能力与风险决策周报。
- **禁止**：
  - 不发起线上压测、不触发升级/OTA、不修改证据仓修订；
  - 不直连或直写外部周报 PostgreSQL；
  - 不读取 `quarantine/` 目录中的原始包；
  - 不在周报中泄露真实 IP、主机名、内网 URL、Token、密码、本地路径或原始 prompt 正文。

## 2. 标准执行流程（4 步）

### 步骤 1：确认输入与周期

向用户确认（如未提供则一次补齐）：
1. 目标周次（例如 `2026-W52`）或起止时间窗；
2. 线下传回的导出快照路径（`inferbench_export_*.tar.gz`，可多个）；
3. 已封板的 `tuning-evidence-publication/v2` JSON 文件或目录（可选）；
4. GitHub 数据来源（默认 `gh` 实时只读；离线复跑可用 `--github-source json --github-dir <dir>`）；
5. 是否已将快照导入本机控制面（仅用户明确提供地址时才传 `--local-control-url`，Token 走环境变量 `INFERBENCH_TOKEN`）。

### 步骤 2：运行只读采集脚本

周报输出默认落盘到**仓库外目录**（如 `~/Documents/inferbench-reports/` 或用户指定路径），避免误提交线上数据：

```bash
python3 scripts/weekly_report/collect_facts.py \
  --week <YYYY-Www> \
  --export-tar <export1.tar.gz> \
  --publication <publications_dir_or_json> \
  --github-source gh \
  --out-facts <out_dir>/<YYYY-Www>.facts.json \
  --out-skeleton <out_dir>/<YYYY-Www>.skeleton.md
```

- 若脚本以 exit code `2` 退出，表示 fail-closed 脱敏扫描检出敏感残留，**立即停止**，排查来源文件，禁止绕过扫描。
- 检查 `facts.json` 中的 `publications.errors`、`exports.warnings` 与 `path_warnings`，缺失项必须如实保留 `[待接入]`，严禁编造。

### 步骤 3：补充技术背景并按 CTO 五维视角写作

阅读 `facts.json`、`skeleton.md` 与必要的 `docs/architecture/inference-optimization/` 文档，严格参照 [cto-weekly-report-template.md](references/cto-weekly-report-template.md) 撰写定稿：

1. **核心结论（TL;DR）**：控制在 15 行内，一页仪表盘 + 3 条技术判断 + 1-3 个需拍板阻塞。
2. **调优效果**：按「模型 × 硬件栈」列出基线 → 候选 → 性能变化（吞吐/TTFT/TPOT/Goodput）→ **质量门禁（S0/S1、500 题、Parity KL）** → 置信状态 → 裁决（采纳/回滚/续跑）。无质量门禁的性能增益必须标注风险。
3. **调优技术**：聚焦机制与复利——验证/证伪了哪些假设、哪些结论已固化为默认参数/原子/runbook、发现了哪些“假收益/失真指标”及如何校正。
4. **平台建设**：严禁堆流水账 PR 列表；按 `评测保真与目录覆盖` / `口径可信度与故障归因` / `编排、规模化与运维效率` / `工程债务（Open Issues/PR）` 提炼“技术杠杆一句话”。
5. **智算资源产出能力与线上运行态势**：主指标聚焦**整个智算资源池的算力产出能力（Compute Productivity）**——异构供给基数（节点/卡/HBM，明确区分「本周导出观测覆盖」与「整池总量」）、单卡/单实例有效吞吐（`tok/s/card`，分母优先用服务实际归属卡数 `service_allocated`）、满足 SLO 的 **Goodput**、**SLO 拐点并发度**、前缀缓存命中、HBM/KV 水位与空转/故障/重跑损耗卡时；整池日/周 Token 上限须显式标注参考公式与利用率假设，禁止冒充实测消耗。随后汇报线上执行健康度与 Top `ErrorEnvelope` 分层。
6. **平台工程支撑效率（辅助）**：有效封板修订数与 `Issue → PR` 闭环周期单列为支撑指标，不与智算资源产出能力混淆。
7. **下周重点与需 CTO 决策项**：具体到模型/假设/里程碑与需要拍板的资源或风险取舍。

### 步骤 4：定稿前硬核对清单

- [ ] 每个关键数字都带来源标签（`[证据仓封板]` / `[导出快照实测]` / `[本机控制面]` / `[GitHub]` / `[待接入]` / `[待人工裁决]`）。
- [ ] 未将“方案文档”“在途 PR”或“未验改动”写成“已达成调优收益”。
- [ ] 小样本指标（如 `Issue → PR` 闭环周期）已注明样本数 `n`。
- [ ] 无真实 IP、主机名、内网 URL、Token、私钥、本地绝对路径或 prompt/response 正文残留。
- [ ] 无未解决的口径冲突；如有前后修订覆盖，已说明 `supersedes_summary_sha256` 或原因。
