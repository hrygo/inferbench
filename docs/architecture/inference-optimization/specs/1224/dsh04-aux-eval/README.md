# DSH 0.4 辅助模型评测集（合成·脱敏·v1）

> 配套方案：`docs/architecture/inference-optimization/1224-dsh04-aux-small-model-910b3-selection-plan-2026-12-24.md`
> 对应 Issue：`hrygo/inferbench#70`
> 版本：`v1` ｜ 日期：2026-12-24 ｜ 状态：合成初版（待真实脱敏业务样本替换/追加）

## 文件与规模

| 文件 | 任务 | 条数 | 说明 |
|---|---|---|---|
| `title.jsonl` | 标题生成（`title`） | 30 | 给定内容摘要/日志，生成 ≤32 字符单行中文标题；含短输入与歧义需求边界样本 |
| `translation.jsonl` | 中英/多语翻译（`translation`） | 30 | 中→英 12、英→中 8、中→日/韩/法/德/西 各 2；含术语表与多轮上下文 |
| `timeline.jsonl` | 时间线抽取（`timeline`） | 30 | 20 条常规 + 10 条长上下文；覆盖相对时间换算、时间冲突、未采纳提议、缺失起点等边界 |
| `review.jsonl` | 自动审查（`review`） | 30 | Python 10、SQL 5、Shell 5、YAML/K8s 5、Dockerfile 5；需输出固定 JSON 问题清单 |

共 **120 条**，全部为合成脱敏数据，不含真实主机名、内网 IP、账号、口令或 Token。示例地址统一使用 `example.invalid` 与 `203.0.113.0/24`。

## 通用字段

每条记录为一行 JSON（UTF-8，LF）：

- 公共：`id`、`task`、`category`、`difficulty`（`easy|medium|hard`）、`input`、`rubric`
- `translation` 追加：`source_lang`、`target_lang`、`reference`、`terminology`（可选 `context`）
- `timeline` 追加：`context_span`（`short|long`）、`reference`（`[{"time","event"}]`）、`notes`
- `review` 追加：`language`、`reference`（`[{"severity","issue","evidence","suggestion"}]`）、`output_format`

## 固定 Prompt 模板（评测脚本使用，勿按模型调优）

统一以 `system` + `user` 两段消息发送；所有请求关闭思考模式：`chat_template_kwargs: {"enable_thinking": false}`（不支持时在报告中标注）。

**title**

- system：`你是中文内容编辑。根据用户给出的内容生成一个简洁、准确、有信息量的中文标题。要求：单行、不超过32个字符、不加引号或书名号、不编造原文没有的信息、不标题党。只输出标题本身。`
- user：`{input}`

**translation**

- system：`你是专业翻译。将用户输入翻译为 {target_lang_name}（源语言：{source_lang}）。要求：忠实原意，数字、否定、实体与术语表保持一致，保留原有列表/编号格式，只输出译文，不要解释。`
- user：`{input}`（如有 `context`，以“上下文：...”放在输入前）

**timeline**

- system：`你是信息抽取助手。从用户给出的会议纪要/事故记录/项目日志中抽取关键事件并整理为时间线。要求：按时间升序；保留原记录中出现的日期/时间；相对时间根据给定日期换算；不编造事件；未形成决议的提议、过程性噪音不要写入；若时间冲突或不确定，在对应事件中标注。输出 JSON 数组：[{"time":"...","event":"..."}]。`
- user：`{input}`

**review**

- system：`你是严谨的代码与配置审查员。审查用户给出的代码片段/配置差异，找出真实存在的缺陷（正确性、安全、性能、资源边界），不要报告无误的问题，不要重复同一条。输出 JSON 数组，每个元素包含：severity（high|medium|low）、issue（一句话问题）、evidence（代码依据）、suggestion（可执行修复建议）。只输出 JSON。`
- user：`{input}`

## 生成参数（首轮固定）

```json
{
  "temperature": 0,
  "seed": 42,
  "max_tokens": {"title": 64, "translation": 512, "timeline": 1024, "review": 1024},
  "stream": false,
  "chat_template_kwargs": {"enable_thinking": false}
}
```

## 评分口径

每条满分 8 分，自动可判项用脚本判（长度、格式、JSON 可解析、禁止项），主观项盲评抽检（每任务 ≥10 条、隐藏模型名）：

| 任务 | 维度（各 0–2 分，共 8） | 一票否决 |
|---|---|---|
| title | 信息忠实、关键信息覆盖、长度与格式合规、吸引力且非标题党 | 超长、多标题/解释、编造事实 |
| translation | 准确度（0–3）、流畅度、术语一致、仅输出译文/格式保持（0–1） | 漏译/增译改变原意、数字或专有名词错译 |
| timeline | 关键事件召回（0–3）、时间/顺序正确、无幻觉、结构合法（0–1） | 伪造事件、顺序明显错误、JSON 不可解析 |
| review | 缺陷召回（0–3）、误报控制、严重级别合理（0–1）、修复建议可执行 | 非 JSON/字段缺失、漏掉高危问题、建议引入新风险 |

判定阈值与选型规则见方案文档 §4.4（待实测基线冻结后由负责人确认最终数值）。

## 变更约定

- 新增/修改样本后更新本 README 的条数与版本说明，并在结果报告中记录 `sha256sum *.jsonl`；
- 真实业务样本必须脱敏后再入库；不得提交原始客户数据、真实 IP/主机名/账号/Token；
- 任何条目均不得包含真实模型评测答案以外的生产配置。
