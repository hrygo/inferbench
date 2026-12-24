# DSH 0.4 辅助小模型（≤10B）昇腾 910B3 选型与评测方案

> **版本**：`v1.0-draft` ｜ **日期**：2026-12-24 ｜ **对应 Issue**：`hrygo/inferbench#70`
> **目标**：为 DSH `0.4` 的辅助模型能力（标题生成、翻译、时间线抽取、自动审查）选出中文表现好、交互延迟低、可在昇腾 910B3 部署的 ≤10B 小模型
> **约束口径（已确认）**：仅官方适配（vLLM-Ascend A2/A3 支持矩阵内）；**单卡优先、最多两卡**；接受量化，**量化版本优先**（官方 W8A8 优先）；暂无真实业务样本，首轮使用脱敏合成评测集
> **现场条件**：1 台 **8×910B3** 测试机，推理运行时以 Docker 方式提供（**仅使用 vLLM-Ascend**）
> **范围边界**：只做调研、选型与测试验证；不改 `.dsh-version`、不改生产网关/模型目录/凭据/路由

---

## 一、结论摘要（初稿，待实测定案）

### 1.1 候选收敛结果

在**仅官方适配**约束下，把官方 vLLM-Ascend 支持矩阵与各模型教程逐条核对后（核对日期 2026-12-24），≤10B 且列入 **A2/A3 官方支持**的候选收敛为：

| 角色 | 候选 | 单卡/两卡 | 量化 | 定位 |
|---|---|---|---|---|
| **首选（质量）** | `Qwen3-8B`（W8A8） | 单卡 TP1 | 官方 W8A8，单卡约 8–9GB 权重 | 时间线抽取、自动审查等需要长上下文与推理质量的辅助任务 |
| **首选（速度）** | `Qwen3-4B`（W8A8） | 单卡 TP1 | 官方 W8A8，单卡约 4–5GB 权重 | 标题生成、翻译等高频短任务；若质量与 8B 差在阈值内可统一用它 |
| **官方基线对照** | `Qwen3-VL-8B-Instruct`（BF16） | 单卡 TP1 | 官方教程 A2 单卡为 BF16（W8A8 仅列 950DT） | 作为官方 A2 教程覆盖、且有第三方 910B3 实测的对照臂，校准 8B 文本模型质量 |
| **极速下界（可选）** | `Qwen3-1.7B`（W8A8） | 单卡 TP1 | 官方 W8A8 | 仅在 4B 仍达不到延迟/吞吐目标时测，作为速度下界 |

**初选建议**

1. **默认单卡**跑 `Qwen3-4B-W8A8` 与 `Qwen3-8B-W8A8` 两条主线，外加 `Qwen3-VL-8B-Instruct`（BF16）做质量对照；三者都只需 1 卡，8 卡测试机可并行起多套互不干扰的实例（各自独立端口与 `ASCEND_RT_VISIBLE_DEVICES`）。
2. **两卡仅在必要时启用**：只有当 8B-W8A8 在目标上下文（≤32K）与目标并发下 KV 显存或延迟不达标，才用 `--tensor-parallel-size 2`（`ASCEND_RT_VISIBLE_DEVICES=0,1`）验证；不作为默认占用。
3. **是否按任务混用**：如果实测 `Qwen3-4B-W8A8` 在四类任务上相对 8B 的质量差在阈值内（见 §4.4），则**统一 4B**（更省卡、更低延迟）；否则按“短任务（标题/翻译）用 4B + 长任务（时间线/审查）用 8B”双模型组合。默认推荐优先“一个模型覆盖全部任务”，只有质量差距明显时才拆。
4. **量化结论**：优先官方 W8A8 版本；对照臂用 BF16 量化前后比一次质量差（仅对最终入选者做一次，不每轮都跑），W8A8 相对 BF16 主指标下降不超过阈值即维持 W8A8。

> 以上排名是**初选建议**，最终首选/备选以 §4 实测数据为准；没有实测前不宣称任何模型“已通过”。

### 1.2 明确排除的候选（按用户口径）

| 候选 | 排除原因（截至 2026-12-24 核对） |
|---|---|
| `Qwen3.5-4B` / `Qwen3.5-9B`（含 W8A8-310P 社区路线） | 官方支持矩阵仅把 Qwen3.5-Dense 列在 **Atlas 300I Duo / 200I Pro（310P）**，**不在 A2/A3**；用户要求仅官方适配，排除。社区 W8A8-310P 实测不纳入 |
| `MiniCPM5-2B` | vLLM-Ascend 原生支持 PR #24790 仍 OPEN、未合入官方支持矩阵，排除 |
| `Hy-MT3-7B` / `Hy-MT3-1.8B` | 翻译专项候选，但未列入 vLLM-Ascend A2/A3 官方支持矩阵；且目前不采用按任务拆多个模型，排除 |
| `GLM-4-9B-0414` | 支持矩阵标为 A2/A3 **Unmaintained（🔴）**，不用于新项目，排除 |
| `Qwen3-30B-A3B`、`Qwen3-VL-30B-A3B` 等 MoE | 总参数 >10B，按 issue 口径不算“10B 以内”，排除 |
| `Qwen3-14B / 32B`、`Qwen3-VL-32B` | 总参数 >10B，排除 |

---

## 二、官方适配证据与候选明细

### 2.1 候选明细表

| 候选 | 参数 / 许可证 / 上下文 | 官方适配依据（2026-12-24 核对） | 权重与量化 | 单卡显存预期 |
|---|---|---|---|---|
| **Qwen3-8B** | 8.2B Dense / Apache-2.0 / 原生 32K（YaRN 可扩 128K） | 支持矩阵：`Qwen3-Dense` 在 A2/A3 为 **✅ Supported**；官方《Qwen3-Dense (0.6B/1.7B/4B/8B/14B/32B, W8A8, W4A4, W8A8SC-310)》教程明确覆盖 8B、W8A8，自 v0.8.4rc2 支持、v0.21.0 验证；A2/A3 各版本可用 | BF16 约 16.4GB；W8A8 约 8–9GB；官方教程示例即 `--quantization ascend` 加载量化权重 | 64GB 卡余量充足，32K KV 池可容纳目标并发 |
| **Qwen3-4B** | 4.0B Dense / Apache-2.0 / 原生 32K（YaRN 可扩 128K） | 同上，官方《Qwen3-Dense》教程覆盖 4B 与 W8A8 | BF16 约 8GB；W8A8 约 4–5GB | 显存占用低，可高并发、启动快 |
| **Qwen3-VL-8B-Instruct** | 8.2B Dense（VL）/ Apache-2.0 / 原生 256K | 支持矩阵：`Qwen3-VL` 在 A2/A3 为 **✅ Supported**；官方《Qwen-VL-Dense (Qwen3-VL-8B/32B)》教程：Atlas 800I A2（64G×8）需 **1 张卡**，示例 `max-model-len 32768`；第三方记录：910B3 单卡 BF16、32K 单流约 58.9 tok/s（仅参考） | 官方教程 A2 单卡为 BF16；**W8A8 权重在官方教程中仅列 Ascend950DT**，A2 若用量化需自行 ModelSlim 量化并标为实验臂 | BF16 约 16.6GB（第三方记录） |
| **Qwen3-1.7B** | 1.7B Dense / Apache-2.0 / 原生 32K | 支持矩阵：`Qwen3-Dense` 在 A2/A3 为 **✅ Supported**；官方《Qwen3-Dense》教程覆盖 1.7B 与 W8A8（自 v0.8.4rc2 支持） | W8A8 约 2GB | 极低；仅作速度下界，质量预期低 |

> 说明：模型上下文与显存为空载估算，实际以启动日志 `KV cache size` 与 `npu-smi` 实测为准。

### 2.2 量化策略

- **首轮全部优先 W8A8**：`Qwen3-8B` / `Qwen3-4B` 的 W8A8 是官方教程与工具链明确支持的组合（ModelSlim 生成，`--quantization ascend` 加载）；优先使用官方/ModelScope 已发布 W8A8 权重，若无对应版本则用官方 msModelSlim 26.0.0 的 `W8A8` / `W8A8_DYNAMIC` 方案现场量化，并记录校准集与量化配置。
- **BF16 作为精度锚点**：只对最终入选模型（1–2 个）补跑 BF16 对照，确认 W8A8 在四类任务上的质量回退可接受；不把 BF16 作为每轮候选。
- **Qwen3-VL-8B-Instruct**：A2 官方路径是 BF16，作为质量对照臂；若后续要压成 W8A8，用 msModelSlim 量化后作为**可选实验臂**单列，不与官方 W8A8 结论混写。

### 2.3 运行时选择

本轮**只使用 vLLM-Ascend 官方 A2 镜像**完成全部对照：

- 理由：模型入选门槛就是 vLLM-Ascend A2/A3 官方支持矩阵，换引擎会引入变量，无法判断差异来自模型还是运行时；
- 镜像 tag 以现场已拉取的官方 A2 镜像为准，固定并记录 `RepoDigest`；Qwen3-Dense 官方教程验证基线为 `v0.21.0` 及之后版本，避免使用过旧镜像。

---

## 三、统一部署与启动基线

### 3.1 现场核对（先做，结果写入运行指纹）

```bash
# 卡与驱动
npu-smi info
cat /usr/local/Ascend/driver/version.info 2>/dev/null || true

# 镜像与运行时版本（用现场实际镜像名替换）
docker images --digests | grep -i vllm-ascend
docker run --rm <VLLM_ASCEND_IMAGE> pip show vllm-ascend

# 端口占用与权重目录
ss -lntp | grep -E ':8000|:8001' || true
df -h /path/to/models
ls -lh /path/to/models/<MODEL_DIR>/config.json
sha256sum /path/to/models/<MODEL_DIR>/config.json
```

权重落盘需记录：模型 repo/版本、分片数、总大小、`config.json` 与 `quant_model_description.json`（量化模型）SHA-256。

### 3.2 单卡启动模板（Qwen3-8B / 4B / 1.7B，W8A8）

以下模板以官方《Qwen3-Dense》教程为蓝本收敛为辅助任务基线；启动前把占位值替换为现场路径/镜像。

```bash
# 宿主机执行：只暴露 1 张卡（示例用卡 0；4B/8B 可并行用卡 1/2，互不干扰）
docker run --rm -it \
  --name dsh04-aux-8b \
  --shm-size=1g \
  --device /dev/davinci0 \
  --device /dev/davinci_manager \
  --device /dev/devmm_svm \
  --device /dev/hisi_hdc \
  -v /usr/local/dcmi:/usr/local/dcmi \
  -v /usr/local/bin/npu-smi:/usr/local/bin/npu-smi \
  -v /usr/local/Ascend/driver/lib64/:/usr/local/Ascend/driver/lib64/ \
  -v /usr/local/Ascend/driver/version.info:/usr/local/Ascend/driver/version.info \
  -v /etc/ascend_install.info:/etc/ascend_install.info \
  -v /path/to/models:/models \
  -p 8000:8000 \
  <VLLM_ASCEND_IMAGE> bash
```

容器内启动（Qwen3-8B-W8A8；4B/1.7B 仅替换 `<MODEL_PATH>`、`--served-model-name`、端口）：

```bash
export HCCL_OP_EXPANSION_MODE="AIV"
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export TASK_QUEUE_ENABLE=1
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=1
export ASCEND_RT_VISIBLE_DEVICES=0

vllm serve /models/<QWEN3_8B_W8A8_DIR> \
  --host 0.0.0.0 \
  --port 8000 \
  --served-model-name qwen3-8b-w8a8 \
  --trust-remote-code \
  --quantization ascend \
  --tensor-parallel-size 1 \
  --data-parallel-size 1 \
  --max-model-len 32768 \
  --max-num-seqs 32 \
  --max-num-batched-tokens 8192 \
  --gpu-memory-utilization 0.90 \
  --enable-prefix-caching \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4,8,16,32]}'
```

> 基线取值依据：官方《Qwen3-Dense》单卡/双卡示例使用 `--quantization ascend`、`--gpu-memory-utilization 0.90`、`--compilation-config FULL_DECODE_ONLY` 与 `cudagraph_capture_sizes`；`max-model-len` 按辅助任务最长输入（时间线 32K 档）锁定，`max-num-seqs`/`max-num-batched-tokens` 首轮取保守值，压测后再按 §4.3 调优确认。

### 3.3 单卡启动模板（Qwen3-VL-8B-Instruct，BF16 对照臂）

```bash
export HCCL_OP_EXPANSION_MODE="AIV"
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export TASK_QUEUE_ENABLE=1
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=1
export ASCEND_RT_VISIBLE_DEVICES=0

vllm serve /models/<QWEN3_VL_8B_DIR> \
  --host 0.0.0.0 \
  --port 8001 \
  --served-model-name qwen3-vl-8b \
  --trust-remote-code \
  --dtype bfloat16 \
  --tensor-parallel-size 1 \
  --data-parallel-size 1 \
  --max-model-len 32768 \
  --max-num-seqs 64 \
  --max-num-batched-tokens 16384 \
  --gpu-memory-utilization 0.91 \
  --async-scheduling \
  --mm-processor-cache-gb 0 \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4,8,16,32]}'
```

> 说明：Qwen3-VL 官方 A2 教程示例使用 BF16、`max-model-len 32768`、`--mm-processor-cache-gb 0` 与 `FULL_DECODE_ONLY` 图捕获；文本辅助任务不需要视觉输入，**不要传 `--quantization ascend` 除非加载的是量化权重**；不同镜像版本参数名略有差异，启动失败时先以镜像内 `vllm serve --help` 为准。

### 3.4 两卡备选（仅在单卡不达标时启用）

```bash
export ASCEND_RT_VISIBLE_DEVICES=0,1
vllm serve /models/<QWEN3_8B_W8A8_DIR> \
  --host 0.0.0.0 \
  --port 8000 \
  --served-model-name qwen3-8b-w8a8-tp2 \
  --trust-remote-code \
  --quantization ascend \
  --tensor-parallel-size 2 \
  --data-parallel-size 1 \
  --max-model-len 32768 \
  --max-num-seqs 32 \
  --max-num-batched-tokens 8192 \
  --gpu-memory-utilization 0.90 \
  --enable-prefix-caching \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","cudagraph_capture_sizes":[1,2,4,8,16,32]}'
```

### 3.5 冒烟检查（每个候选启动后必须过）

```bash
# 1) 服务与模型
curl -sS http://127.0.0.1:8000/health
curl -sS http://127.0.0.1:8000/v1/models

# 2) 非思考模式 + 最短请求（Qwen3 系列默认开思考，辅助任务必须显式关闭）
curl -sS http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "qwen3-8b-w8a8",
    "messages": [{"role": "user", "content": "用一句话解释什么是 KV Cache。"}],
    "temperature": 0,
    "seed": 42,
    "max_tokens": 128,
    "chat_template_kwargs": {"enable_thinking": false}
  }'

# 3) 观察显存与 KV 池
npu-smi info
# 启动日志确认无 OOM / no-thinking 路径生效；输出中不应出现 <think> 或 reasoning_content 正文
```

冒烟必须确认 4 件事：`/v1/models` 正确、非思考请求**不返回或只返回空 `reasoning_content`**、输出无乱码、`npu-smi` 单卡显存峰值在 92% 以内。

---

## 四、评测与压测方案

### 4.1 评测集：`specs/1224/dsh04-aux-eval/`

路径：`docs/architecture/inference-optimization/specs/1224/dsh04-aux-eval/`

| 文件 | 任务 | 数量 | 内容 |
|---|---|---|---|
| `title.jsonl` | 标题生成 | 30 | 给一段摘要/工单/日报，生成 ≤32 字符单行中文标题；覆盖技术、产品、事故、运营、内部周报与边界短输入 |
| `translation.jsonl` | 中英/多语翻译 | 30 | 中→英 12、英→中 8、中→日/韩/法/德/西 10；含专业术语、数字、多轮上下文、列表格式 |
| `timeline.jsonl` | 时间线抽取 | 30 | 会议纪要、事故复盘、发布记录、项目日志；20 条常规 + 10 条长上下文（多天、几十条事件、含缺失/冲突时间与干扰项） |
| `review.jsonl` | 自动审查 | 30 | Python / Shell / SQL / YAML / K8s 配置 diff 或片段；覆盖正确性、安全、性能、资源边界；要求输出固定 JSON 问题清单 |

**数据约定**

- 全部为合成、脱敏数据，不含真实主机名、IP、账号、密码、Token、业务隐私；域名/IP 仅在需要时用 `example.invalid`、`203.0.113.0/24`；
- 每条记录字段：`id`、`task`、`category`、`difficulty`、`input`（或 `source_text`/`target_lang`）、`reference`、`rubric`；`timeline` 和 `review` 的 `reference` 为结构化列表；
- 后续拿到真实业务脱敏样本后，按同 schema 替换或追加，不在仓库提交任何真实业务原文；
- 评测集版本化，每次跑分记录文件 `sha256sum` 与 git commit。

### 4.2 统一生成参数（所有候选、所有任务固定）

| 参数 | 值 | 说明 |
|---|---|---|
| `temperature` | `0` | 质量对比确定性；速度测试用固定随机种子 |
| `seed` | `42` | 固定 |
| 思考模式 | 关闭（`chat_template_kwargs: {"enable_thinking": false}`） | 辅助任务处于交互路径；若某模型不支持该参数，记录并在报告中单独标注 |
| `max_tokens` | 标题 `64`、翻译 `512`、时间线 `1024`、审查 `1024` | 防止截断与无限输出；实际跑分记录截断率 |
| `stream` | `false`（质量跑分）；性能测试按 `true` 记录 TTFT | — |
| 工具调用 | 禁用 | 辅助任务不需要 tool calls；只看文本与 JSON 输出 |
| prompt | 每任务固定 system + user 模板，写入评测脚本 | 不针对单个模型调 prompt；“通用 prompt 下比较”是选型前提 |

### 4.3 性能压测矩阵

| 套件 | 输入 / 输出 | 并发 | 关注指标 |
|---|---|---|---|
| **P1 冷启动** | — | — | 启动到 `/health` 就绪耗时、加载期 `npu-smi` HBM 峰值、权重加载时间 |
| **P2 交互延迟** | `1K in / 128 out`（标题/翻译典型） | C=1、4、8、16 | TTFT P50/P95、TPOT P50/P95、端到端 P95、output tok/s、错误率 |
| **P3 长输入** | `8K in / 256 out`（时间线/审查典型）；抽测 `32K in / 256 out` | C=1、4 | 同上 + `npu-smi` HBM 峰值、KV 池占用 |
| **P4 吞吐上限** | 混合 `512–4K in / 128–512 out` | 逐步加压至饱和或错误出现 | 聚合 output tok/s、SLA 内 Goodput、饱和点 |
| **P5 稳定性** | 终选配置 | 目标并发 × 30min | 无 OOM、无请求失败、无显存持续增长、延迟漂移 |

性能跑分统一用仓库现有压测能力或 `vllm bench serve`（两者选一并在报告写明工具版本/参数）；每轮记录镜像 `RepoDigest`、权重哈希、模型名、量化方式、TP、上下文、并发、输入输出长度、工具参数。每轮测前清空并重启服务，避免前缀缓存影响冷启动/延迟对比（Prefix Caching 作为开关对照单独记）。

### 4.4 质量评分与判定规则（阈值待基线冻结后回填）

四类任务各用固定 rubric，单条满分 8 分；自动可判项（格式/长度/JSON 可解析/禁止项）用脚本判，主观项（流畅度、审查建议质量）用**盲评**（隐藏模型名，人工抽检每任务 ≥10 条，必要时同分双评）。

| 任务 | 维度（每项 0–2 分，总分 8） | 自动一票否决项 |
|---|---|---|
| 标题 | 信息忠实（不编造）、关键信息覆盖、长度与格式合规（≤32 字符/单行）、吸引力且非标题党 | 超长、输出多标题/解释、泄露原文外事实 |
| 翻译 | 准确度（数字/否定/实体不误译）、术语一致、目标语言流畅、格式与纯译文输出 | 漏译/增译改变原意、数字或专有名词错译、输出夹杂解释 |
| 时间线 | 关键事件召回、时间/顺序正确、无幻觉事件、结构合法（JSON/表） | 伪造不存在事件、时间顺序明显错误、JSON 无法解析 |
| 自动审查 | 缺陷召回、误报控制、严重级别合理、修复建议可执行 | 非 JSON/字段缺失、漏掉高危问题、修改建议引入新风险 |

**相对判定（首轮建议，R0 基线冻结后由负责人确认最终数值）**

- **P0 硬门槛**：服务零崩溃/OOM；各任务自动可判项合规率 ≥95%；翻译/审查无一票否决类严重错误；非思考模式下无 `</think>` 泄漏、无 `U+FFFD`。
- **质量**：候选平均分相对同任务最高基线分下降 ≤0.3 分（8 分制）视为“质量可接受”；若为 0.3–0.6 分仅可用于低风险任务（标题/翻译）；>0.6 分淘汰。
- **延迟/吞吐**：先测出同机同运行时各候选基线，再确定目标；选型排序规则为：**卡数最少 > 质量达标 > P2/P3 的 P95 延迟更低 > P4 吞吐更高**。
- **混用规则**：若 4B 相对 8B 质量差 ≤0.3 分且 P95/吞吐显著优于 8B → 统一 4B；若 4B 仅在标题/翻译达标，则采用 4B + 8B 双模型；若 4B 不达标 → 8B 单模型。
- **量化对照**：最终入选模型补跑 BF16 vs W8A8，质量分差 ≤0.2 分则维持 W8A8；否则保留 BF16 并重算单卡显存是否仍满足。

---

## 五、执行步骤与排期（单机 8×910B3）

| 阶段 | 内容 | 产出 | 预计 |
|---|---|---|---|
| **S0 现场冻结** | 核对 `npu-smi`、CANN/驱动、Docker 镜像 digest、可用运行时版本、权重来源与哈希、端口 | §3.1 运行指纹表 | 0.5 天 |
| **S1 权重与冒烟** | 获取 `Qwen3-8B-W8A8`、`Qwen3-4B-W8A8`、`Qwen3-VL-8B-Instruct` BF16（+ 可选 1.7B/W8A8），跑 §3.5 冒烟 | 启动日志、冒烟记录、问题清单 | 0.5–1 天 |
| **S2 性能基线** | P1–P4 压测矩阵，单卡并行跑多候选（卡 0/1/2 各一实例，独立端口） | 候选性能对比表 | 1 天 |
| **S3 质量评测** | 4×30 评测集，固定参数生成；自动判分 + 盲评抽检 | 四任务得分表、错误样例（脱敏） | 1 天 |
| **S4 终选与对照** | 入选模型 BF16 vs W8A8；必要时 TP2 备选；P5 30min 稳定 | 终选结论、最小启动参数 | 0.5 天 |
| **S5 报告与回写** | 按附录 A 交付，回写 issue #70 checklist | 结果报告 + issue 评论 | 0.5 天 |

> 排期为工作量估算，不包含排队等资源；实机时段以测试机可用窗口为准。

### 交付物

1. 本方案文档（`1224-dsh04-aux-small-model-910b3-selection-plan-2026-12-24.md`）；
2. 合成评测集（`specs/1224/dsh04-aux-eval/*.jsonl`）；
3. 实测结果报告（建议同目录 `1224-dsh04-aux-small-model-910b3-results-2026-12-24.md`）：候选人对比表（含未选/未验证原因）、性能与质量数据、首选/备选/混用建议、最小可复现启动参数与镜像版本、许可证与风险、后续接入步骤；
4. Issue #70 回帖：结论摘要 + 实测证据 + 待确认项勾选。

---

## 六、风险与回退

| 风险 | 影响 | 应对 |
|---|---|---|
| 现场镜像是较旧/较新版本，参数与官方教程有差异 | 启动失败或数值不可比 | 固定 digest；以镜像内 `vllm serve --help` 为准；先跑 1 条冒烟再批量；在同版本镜像下跑完所有候选 |
| Qwen3 默认思考模式泄漏 | 延迟高、输出带 `<think>` | 所有质量/性能请求强制 `enable_thinking:false`；核验输出无 `</think>`/`reasoning_content`；若镜像不支持该参数，记录并改用官方推荐的 `--reasoning-parser` 或不带思考的模板，仍不达标则降级候选 |
| 官方 W8A8 权重缺失或质量回退超阈值 | 需现场 msModelSlim 量化或回退 BF16 | 优先 ModelScope 官方量化权重；无则用 msModelSlim 26.0.0 W8A8 量化并留校准配置；质量差 >0.2 分则入 BF16 并确认单卡仍可跑 |
| 单卡 32K + 目标并发 OOM / 延迟不达标 | 需要两卡 | 先降 `max-num-seqs`/`max-model-len`；仍不达标按 §3.4 用 TP2，并记录卡数代价，优先否决不必要两卡 |
| 合成评测集与真实业务分布有差异 | 选型结论偏差 | 首轮用合成集做横向对比；上线前用真实脱敏样本（同 schema）复测 top1，差异大时重跑质量评测 |
| Qwen3-VL 文本任务效果与推理路径差异 | 对照臂不公平 | 固定 prompt/参数；必要时关闭多模态相关开销（`--mm-processor-cache-gb 0`），报告中注明“VL 模型仅作文本基线对照” |
| 多候选并行实例争抢 CPU/内存 | 性能数据失真 | 性能压测阶段串行执行，一次只压一个实例；质量评测阶段才允许并行生成 |

回滚：本轮不改生产配置；任何测试配置只存在实验目录与报告里；如误操作影响现有服务，按原 `docker rm -f` 容器后按现场原始镜像/端口重启即可，无需回滚仓库代码。

---

## 附录 A：现场确认清单（开工前）

- [ ] 测试机 8×910B3 当前可用卡号、每卡空闲 HBM（`npu-smi info`）、CANN / 驱动 / 固件版本
- [ ] vLLM-Ascend 可用镜像及 `RepoDigest`（建议 ≥ 官方 Qwen3-Dense 教程验证版本 `v0.21.0`；记录 `pip show vllm-ascend`）
- [ ] 权重获取路径：ModelScope 是否可直连/需内网同步；`Qwen3-8B-W8A8`、`Qwen3-4B-W8A8`、`Qwen3-VL-8B-Instruct` 是否已有；无则落盘并记录哈希与分片数
- [ ] 端口规划（默认 `8000/8001/8002`，避免与现有推理/网关冲突）
- [ ] 目标并发与可接受延迟口径（用于 P4/P2 达标线，未给则由 R0 基线后回填）
- [ ] 是否需要工具调用/JSON schema 强约束（如需要，在评测集与评分中追加检查项）
- [ ] 真实脱敏样本何时可提供（用于终选前复测）

## 附录 B：参考资料（核对日期 2026-12-24）

- Issue：`hrygo/inferbench#70`；边界参考 `hrygo/heluo-forge#1271`、`#913`、`#914`–`#916`
- vLLM-Ascend 支持矩阵：https://vllm-ascend.readthedocs.io/en/main/user_guide/support_matrix/supported_models.html （Qwen3-Dense A2/A3 ✅；Qwen3-VL A2/A3 ✅；GLM-4.x A2/A3 Unmaintained；Qwen3.5-Dense 仅 Atlas 300I Duo 310P）
- 官方《Qwen3-Dense (0.6B/1.7B/4B/8B/14B/32B, W8A8, W4A4, W8A8SC-310)》教程（W8A8 自 v0.8.4rc2 支持、v0.21.0 验证；单卡/双卡示例）：https://vllm-ascend-cn.readthedocs.io/zh-cn/latest/tutorials/models/Qwen3-Dense.html
- 官方《Qwen-VL-Dense (Qwen3-VL-8B/32B)》教程（Atlas 800I A2 单卡、`max-model-len 32768`）：https://docs.vllm.com.cn/projects/ascend/en/latest/tutorials/models/Qwen-VL-Dense.html
- vLLM-Ascend 量化指南（ModelSlim / LLM-Compressor，`--quantization ascend`）：https://vllm-ascend.readthedocs.io/zh-cn/latest/user_guide/feature_guide/quantization.html
- 第三方 910B3 单卡 Qwen3-VL-8B-Instruct 实测（BF16、32K、单流约 58.9 tok/s，仅参考）：https://cloud.tencent.com.cn/developer/article/2741784
- 与 #69 方案同风格的口径范本：`docs/architecture/inference-optimization/1224-qwen4-35b-a3b-w4a8-ascend-2card-ab-tuning-plan-2026-12-24.md`
