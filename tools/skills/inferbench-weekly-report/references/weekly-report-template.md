# 周报内容、语态与 `narrative.json` 规范

周报最终交付物为**单文件自包含 HTML5 报告**（由 `scripts/weekly_report/html_renderer.py` 结合 `humanize.py` 渲染）。所有硬指标、KPI 迷你趋势线、跨周耦合图、A/B/N 四视图联动工作台与表格均由 `facts.json` 自动生成；人工/Agent 只需补充简洁、自然、可溯源的 `narrative.json`。

## 1. `narrative.json` 字段结构（支持结构化与纯字符串）

```json
{
  "key_judgments": [
    {
      "verdict": "72B P/D 分离可放量",
      "detail": "单卡达标产出提升 12.4%（176.4→198.2），首字响应缩短 13.9%，综合能力评测 91.6%、输出一致性核验 100%，双门禁通过。",
      "tone": "positive"
    },
    {
      "verdict": "FP8 激进量化已拦截",
      "detail": "表观吞吐虽升至 226.0，但综合能力评测跌至 78.4%，不得上线。",
      "tone": "critical"
    }
  ],
  "decisions": [
    {
      "action": "将 72B 默认部署模式切为 P/D 分离",
      "rationale": "双门禁通过且尾延迟下降 13.9%",
      "risk": "显存峰值升至 91.1%，需保留 4% 安全缓冲"
    }
  ],
  "blockers": [
    "node-a02 离线且节点组件滞留旧版本 v1.9.4，损失 8/40 卡可用算力，恢复心跳后补齐升级（#165）。"
  ],
  "tuning_insights": [
    "72B 在海光卡开启 P/D 分离后，前缀缓存命中由 69% 升至 74%，投机接受率由 74% 升至 78%，请求驱逐归零。"
  ],
  "engineering_highlights": {
    "eval_fidelity": ["扩充 500 题评测覆盖与多微调权重并发场景。"],
    "credibility_bugfix": ["修正服务拐点统计口径与输出一致性归因逻辑。"],
    "orchestration_ops": ["统一离线归档格式与工作台视图，并完成运行时指南同步。"]
  },
  "next_week": [
    "在昇腾 910B3 补做至少 3 轮对照压测，拆解量化误差与最大输出长度对长思考截断的影响（#168）。"
  ]
}
```

- `tone` 可选值：`positive`（青绿）/ `warning`（琥珀）/ `critical`（绯红）/ `neutral`（钴蓝）。
- `key_judgments`、`decisions`、`blockers`、`tuning_insights`、`next_week` 均兼容简洁纯字符串数组。
- `engineering_highlights` 可选（按 `eval_fidelity` / `credibility_bugfix` / `orchestration_ops` / `docs_assets` / `other` 分组的中文要点，或单层字符串数组）；省略时自动清理 git 前缀后展示 PR 标题。

## 2. 说人话与零脚本泄露红线

周报界面面对的是业务与技术决策者，**所有可见文本（含标题、图例、注释、徽章、悬停提示与 `narrative.json`）必须说人话**，严禁把脚本参数、数据库列名、程序枚举或解析器自述泄漏到正文中：

| 禁止出现在正文 / UI | 规范改写 |
|---|---|
| `--history-facts` / `--mirror-tar` / `inferbench.weekly_facts.v2` / `study_bundle.json` | 不提及参数与文件名；用「近 6 周历史数据」「集群运行归档」表达 |
| `multi_arm_matrix` / `two_arm_ab` / `SINGLE_WINNER` / `DUAL_POOL_COMPLEMENTARY` | `多方案矩阵对照` / `双方案 A/B 对照` / `最优方案胜出` / `建议分场景并行` |
| `PASS_GREEN` / `PASS_YELLOW` / `FAIL_RED` / `INCOMPARABLE` / `S4 PASSED` | `达标通过` / `有条件通过` / `未达标拦截` / `条件不可比` / `复核通过` |
| `card_ownership=exclusive` / `node_telemetry_rollup` / `ErrorEnvelope` | `独享算力卡服务` / `节点资源压力汇总` / `系统级失败报错` |
| `retracted` / `HTTP_503 [target_llm:1]` / `MINOR_CACHE_DELTA` | `请求驱逐` / `服务过载拒流（推理服务侧）` / `缓存微小波动豁免` |
| `intel_500` / `parity_kl` / `long_cot_truncation_watch` / `置信 high` | `500 题综合能力评测` / `输出分布一致性核验` / `长思考回答易被截断` / `高置信` |
| `feat(mirror): ...` / `fix(loadgen): ...` 原始英文提交前缀 | 写清业务价值的中文一句话，或经 `humanize_pr_title` 剥离前缀 |
| `空白 CSV 列保持 null` / `在平行坐标图中可直观辨识` 等脚本/图表自述 | 直接说结论与风险，不向读者汇报解析器或画图过程 |

## 3. 语态与句式规范

- **结论前置公式**：`动作或判断 + 量化依据 + 边界条件`，单条尽量 `<= 60` 字。
- **推荐强动词**：`切换 / 放量 / 拦截 / 暂缓 / 收窄 / 暴露 / 锁定 / 补测 / 排除`。
- **禁用表达**：
  - 严禁出现 `CTO` 字样（决策视角体现在信息结构里，不显化受众角色）。
  - 禁用空泛管理套话：`赋能 / 抓手 / 稳步向好 / 持续发力 / 显著提升（无数字）/ 我们开展了`。
- **严格溯源**：每个数值须回溯至 `facts.json`；缺失值保留 `—`，不得补 `0` 或伪造利用率系数 `η`。

## 4. 正反改写对照

| 弱汇报句 / 脚本腔（禁止） | 高密度人话决策句（推荐） |
|---|---|
| 本周我们开展了 72B P/D 分离压测，性能有显著提升。 | 72B P/D 分离可放量：单卡达标产出 +12.4%（198.2）、首字 P95 缩短 13.9%，双门禁通过。 |
| 32B 动态 FP8 处于 WARN，intel_500=86.4%，存在 long_cot_truncation_watch。 | 32B 动态 FP8 暂缓上线：吞吐 +17.9% 但综合能力评测仅 86.4%（需关注），长思考回答易被截断。 |
| 已剔除 shared 实例异常值 999.0，空白 CSV 列保持 null。 | 仅统计独享算力卡服务的单卡效率，共享卡混部实例已排除，避免拉偏均值。 |

## 5. 安全与口径红线

- 区分 `全池统计`（`mirror_cluster_state`）与 `抽样观测`（`observed_in_mirrors`）；单卡指标仅引用 `card_ownership == "exclusive"`。
- 严禁写入真实内网 IP、主机名、Token、口令、本地绝对路径或原始 prompt 正文（`collect_facts.py` 对 `narrative.json` 执行 Fail-Closed 泄漏扫描，命中退出码 `2`）。
