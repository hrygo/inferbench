# 周报内容、语态与 `narrative.json` 规范

周报最终交付物为**单文件自包含 HTML5 报告**（由 `scripts/weekly_report/html_renderer.py` 渲染）。所有硬指标、KPI 迷你趋势线、跨周耦合图、A/B/N 四视图联动工作台与表格均由 `facts.json` 自动生成；人工/Agent 只需补充高密度、可溯源的 `narrative.json`。

## 1. `narrative.json` 字段结构（支持结构化与纯字符串）

```json
{
  "key_judgments": [
    {
      "verdict": "72B P/D 分离可放量",
      "detail": "独占单卡 Goodput +12.4%（176.4→198.2）、TTFT P95 -13.9%，intel_500 91.6% 与 parity_kl 100% 双过。",
      "tone": "positive"
    },
    {
      "verdict": "FP8 激进量化已拦截",
      "detail": "吞吐升至 226.0 但 intel_500 跌至 78.4%，不得上线。",
      "tone": "critical"
    }
  ],
  "decisions": [
    {
      "action": "将 72B 默认拓扑切为 PD_Disaggregated",
      "rationale": "全门禁通过且尾延迟下降 13.9%",
      "risk": "HBM 峰值升至 91.1%，需留 4% 缓冲"
    }
  ],
  "blockers": [
    "node-a02 离线且 Agent 滞留 v1.9.4，恢复心跳后执行 OTA（Issue #165）。"
  ],
  "tuning_insights": [
    "P/D 分离使前缀缓存命中由 0.69 升至 0.74、投机接受率由 0.74 升至 0.78，retracted 归零。"
  ],
  "next_week": [
    "910B3 补测 n>=3 区分长思考截断根因（Issue #168）。"
  ]
}
```

- `tone` 可选值：`positive`（青绿）/ `warning`（琥珀）/ `critical`（绯红）/ `neutral`（钴蓝）。
- `key_judgments`、`decisions`、`blockers`、`tuning_insights`、`next_week` 均兼容简洁纯字符串数组。

## 2. 语态与句式规范

- **结论前置公式**：`动作或判断 + 量化依据 + 边界条件`，单条尽量 `<= 60` 字。
- **推荐强动词**：`切换 / 放量 / 拦截 / 暂缓 / 收窄 / 暴露 / 锁定 / 补测 / 隔离`。
- **禁用表达**：
  - 严禁出现 `CTO` 字样（决策视角体现在信息结构里，不显化受众角色）。
  - 禁用空泛管理套话：`赋能 / 抓手 / 稳步向好 / 持续发力 / 显著提升（无数字）/ 我们开展了`。
- **严格溯源**：每个数值须回溯至 `facts.json`；缺失值保留 `—`，不得补 `0` 或伪造利用率系数 `η`。

## 3. 正反改写对照

| 弱汇报句（禁止） | 高密度决策句（推荐） |
|---|---|
| 本周我们开展了 72B P/D 分离压测，性能有显著提升。 | 72B P/D 分离可放量：Goodput +12.4%（198.2）、TTFT P95 -13.9%，双门禁通过。 |
| 32B 量化版本效果还不错，但还需要进一步观察。 | 32B 动态 FP8 暂缓：吞吐 +17.9% 但 intel_500 处于预警（86.4%），伴随长思考截断风险。 |
| 集群基本运行稳定，个别节点有些问题正在排查。 | node-a02 离线（v1.9.4，损失 8/40 卡供给）；910B3 突发压测逼近 94.8% HBM 触发 HTTP_503。 |

## 4. 安全与口径红线

- 区分 `全池口径`（`mirror_cluster_state`）与 `观测口径`（`observed_in_mirrors`）；单卡指标仅引用 `card_ownership == "exclusive"`。
- 严禁写入真实内网 IP、主机名、Token、口令、本地绝对路径或原始 prompt 正文（`collect_facts.py` 对 `narrative.json` 执行 Fail-Closed 泄漏扫描，命中退出码 `2`）。
