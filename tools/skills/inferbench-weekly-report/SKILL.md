---
name: inferbench-weekly-report
description: InferBench 离线 HTML5 周报生成器（仓库独立维护工具）：基于 `inferbench.mirror.v2` 离线镜像、多周历史 `facts.json`、`tuning-evidence-publication/v2` 摘要与 GitHub 活动产出脱敏 `facts.json` 和单文件自包含交互式 HTML5 周报；不负责线上压测、节点部署或直写外部数据库。
---

# InferBench 周报 Skill

面向算力平台运行与推理调优的周报撰写工作流，产出**单文件离线自包含 HTML5 报告**（内联 SVG 复合趋势图、KPI 迷你趋势线、四视图联动 A/B/N 对照工作台、浮动提示与滚动导航）。存放于 `tools/skills/inferbench-weekly-report/`，独立于运行时 11 个内置 Skills。

> **文案约束**：高层决策视角体现在信息分层（核心判断、待拍板事项、风险门禁与结论前置句式）中，**不得在 HTML 页面标题、导航、图表、正文或 `narrative.json` 中出现 `CTO` 字样**。

## 两阶段标准工作流

### 阶段 1：采集事实并渲染初版 HTML

```bash
python3 scripts/weekly_report/collect_facts.py \
  --week <YYYY-Www> \
  --mirror-tar <path/to/inferbench_mirror.tar.gz> \
  --history-facts <path/to/prior_facts_dir> \
  --publication <path/to/publications_dir> \
  --github-source gh \
  --out-facts var/weekly_report/<YYYY-Www>/facts.json \
  --out-html var/weekly_report/<YYYY-Www>/report.html
```

- 零第三方依赖，无需 `PYTHONPATH`。
- 内部枚举、参数名、契约标识符与错误码经 `scripts/weekly_report/humanize.py` 统一转译为自然中文；可见正文严禁泄漏脚本参数、原始枚举或解析器自述。
- 严格仅接受 `inferbench.mirror.v2`、`tuning-evidence-publication/v2` 与 `inferbench.weekly_facts.v2`（无向后兼容；不支持 `--export-tar`、`--previous-facts`、`--out-skeleton`）。
- 退出码 `2` 表示 Fail-Closed 脱敏门禁检出敏感残留，**必须先排查根因，严禁跳过或外发**。
- 可选 `--local-control-url <url>`（默认关闭）配合 `--token-env`、`--mirror-batch-id`、`--compare-left`/`--compare-right` 补充本机 v2.0 控制面态势。

### 阶段 2：按语态规范撰写 `narrative.json` 并重渲染

阅读生成的 `facts.json` 与 [references/weekly-report-template.md](references/weekly-report-template.md)，使用结构化或简洁字符串数组编写 `narrative.json`（`key_judgments`、`decisions`、`blockers`、`tuning_insights`、`engineering_highlights`、`next_week`），严守「说人话 + 结论前置 + 量化依据 + 边界条件」，禁用空泛套话与脚本/枚举术语，再执行纯渲染模式：

```bash
python3 scripts/weekly_report/collect_facts.py \
  --in-facts var/weekly_report/<YYYY-Www>/facts.json \
  --narrative var/weekly_report/<YYYY-Www>/narrative.json \
  --out-html var/weekly_report/<YYYY-Www>/report.html
```

## 撰稿与交付核对

- 所有数值严格回溯至 `facts.json`；缺失指标（`null`）保留 `—`，严禁强转 `0`。
- 明确区分 `全池统计`（`mirror_cluster_state`）与 `抽样观测`（`observed_in_mirrors`）；分实例单卡吞吐/达标产出仅引用 `card_ownership == "exclusive"`。
- HTML 交付前确认：零外部资源依赖、全部内联 SVG 正常显示、无裸 Python 字典字符串、无脚本参数/契约名/原始枚举泄漏、无真实内网 IP/主机名/Token/本地路径/原始正文、**无 `CTO` 字样**。
- 严禁读取 `quarantine/` 原始包，严禁直连或直写外部数据库，不修改 `.agents/skills/`、`tool_contract.json` 或安装包清单。
