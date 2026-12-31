# EGM Goldfish 对抗性审查报告：DeepSeek-V4.1-Flash-1214 海光 8×BW1100 部署方案（`v2.3` → `v3.0`）

> **审查日期**：2026-12-23 ｜ **审查轮次**：Round 1（双独立 Goldfish 审查官并行对抗审计 + Elephant 仲裁定版）
> **目标文档**：`docs/architecture/inference-optimization/1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md`
> **审查官编组**：
> 1. **Goldfish 1**：工程落地与运维可执行性审查官（Implementation & Ops Readiness Auditor，12 项缺陷）
> 2. **Goldfish 2**：推理架构与技术严谨性审查官（Technical & Architecture Critic，9 项缺陷）

---

## 一、审查总览与仲裁汇总

| 严重级别 | Goldfish 原始提出 | 去重后有效缺陷 | 采纳修复（`PROPOSE FIX`） | 部分/全部驳回（`CONTEST`） |
| :---: | :---: | :---: | :---: | :---: |
| 🔴 **Blocker** | 6 | 5 | **5**（其中 `tech-1-1` 按用户前置 Router 铁律调整为门禁+回退机制） | 1（`ops-1-3` 完整启动脚本已在正文，仅补缺口） |
| 🟡 **Major** | 11 | 10 | **10** | 1（`tech-1-5` 后半段称缺 LightOp 变量与全文不符） |
| 🟢 **Nit** | 4 | 4 | **4** | 0 |
| **合计** | **21** | **19** | **19 项已全部落盘修复至 `v3.0`** | **2 项摘要偏差已核正** |

---

## 二、逐项缺陷清单与 Elephant 仲裁记录

### 🔴 Blocker 级缺陷（全部修复）

| 编号 | 定位章节 | 缺陷与实证依据 | Elephant 仲裁与 `v3.0` 修复措施 |
| :--- | :--- | :--- | :--- |
| **`ops-1-1`** | §2.5 `sglang-router` | `--worker-urls "127.0.0.1:8001"` 缺失 `http://` 协议头；SGLang Rust Router / `launch_router` 强制要求携带 `http://` scheme，否则启动失败。 | **采纳修复**：改为 `--worker-urls "http://127.0.0.1:8001"`，移除模糊括号说明。 |
| **`ops-1-2`** | §1.1、§2.5 K8s 编排 | 称“仅改 `routing-pool` 即可复用 `1222` 的 `k8s-sgl-router.yaml`”，但原 4 卡模板含 `dshm sizeLimit: 32Gi`（8 卡会 OOMKill）、`memory: 640Gi`（超过现网 8 卡 `512Gi` 配额导致 `Pending`）、`replicas: 2` 与 `dp4ep4`。 | **采纳修复**：在 §2.5 明确派生 `k8s-sgl-router-1214-dp8.yaml`，逐条列出 6 项必改字段（`dshm: 256Gi`、`memory: 512Gi`、`dcu-bw1100: 8`、阶段一 `replicas: 1` 等）。 |
| **`tech-1-1`** | §2.4、§2.5、§2.6 | 海光模型卡原命令带 `--disable-radix-cache`，而 `v2.3` 移除它以配合 `sglang-router --dp-aware`；在 `sglang-das 0.5.18-sf_b075` 上需验证 Radix Cache + `DP8` + `DSPARK` 兼容性及 Rust `TreeCore` 是否就绪。 | **按铁律折中修复**：坚持用户“阶段一直接引入 `sglang-router`”铁律（驳回退回裸直连建议）；在 §2.6.1 增加冷/热前缀输出一致性探针与 `DP0..DP7` `cached_tokens` 核验，在 §2.4/附录 C 补齐 `SGLANG_UNIFIED_RADIX_TREE_CORE_BACKEND=python` 与二分回退路径。 |
| **`tech-1-2`** | §2.4、§3.2 R4 | 未显式设置 `--context-length`（模型默认 1M，易致 Decode Graph 捕获 OOM）和 `--chunked-prefill-size`（R4 对比 `16384` vs `8192` 但阶段一基线未钉死），且缺 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 与分块联动约束。 | **采纳修复**：§2.4 显式锁定 `--context-length 262144`、`--chunked-prefill-size 8192` 与 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=1024`（R4 切 `16384` 时同步升至 `2048`）。 |
| **`tech-1-3`** | §1.1、§1.3 H2、附录 A.2 | ① 将 FP8-Engram 版的 `461 GB` 误套为 `1214-INT4-engram` 体积（后者 Engram 亦 INT4 量化）；② 混淆 `per_rank` 内存账本：`per_rank`（`replication: none`）将表分片置于匿名主机内存（总占 ≈1 份表、**不占 `/dev/shm`**），强依赖 **2 MiB THP 透明大页**（无 THP 查表慢数倍），且 `512Gi` 宿主机在加载期 Page Cache + `Mlocked` 下存在 OOM 风险。 | **采纳修复**：修正 §1.3 H2 与附录 A.1 权重口径（以落盘 `du -sh` 为准）；在 §1.1、§2.1、§2.6.4、附录 A.2 补齐 2 MiB THP 检查、`Mlocked` 监控及 `768Gi` RAM 生产建议。 |

### 🟡 Major 级缺陷（全部修复）

| 编号 | 定位章节 | 缺陷概要 | `v3.0` 修复措施 |
| :--- | :--- | :--- | :--- |
| **`ops-1-4`** | §2.3、§2.4、§2.5 | 容器内挂载路径丢了 `-engram` 后缀；`$MODEL_DIR` / `$ROUTER_IMAGE` 缺非空校验；`/opt/hyhal` 与 `/usr/local/hyhal` 未做存在性判断。 | 统一容器路径含 `-engram`；补齐变量导出、`test -d` 校验与按存在性拼接挂载数组。 |
| **`ops-1-5`** | §1.4 S5、§2.6.1 | `specs/1222/gate0_and_preflight_1222.py` 默认 `--dp-size 4` 且仅内置 DP4 `B0–B3` 指纹，未适配 DP8 与 `1214`。 | 在 §1.4 S5、§2.6.1、§3.1 明确派生 `gate0_and_preflight_1223.py`（`--dp-size 8 --model deepseek-v4.1-flash-1214`）。 |
| **`ops-1-6` + `tech-1-8`** | §2.6.2、§3.2 R3 | ① 缺失经 Router `8000` 执行的三条完整 `evalscope eval` 命令及采样参数锁定（`1214` 无 `generation_config.json`）；② R3 同时改 `max-running-requests` 与 `cuda-graph-max-bs-decode` 违背单变量控制。 | §2.6.2 补全三条可执行 `evalscope eval` 命令（锁定 `temperature=0.0` 及 `--api-url http://127.0.0.1:8000/v1`）与直连对照回退；R3 拆分为正交的 **R3a** 与 **R3b**。 |
| **`ops-1-7`** | 附录 C 第 5 行 | 悬空引用“按海光 **H5** 反馈”，全文仅定义 H1–H3。 | 修正为 **H3**。 |
| **`ops-1-8`** | §2.1 | 缺失 `8000 / 8001 / 29000` 端口占用核验（现网 `glm5.3-flash-1223` 亦用 `8000`）；未明确警示 `1221b` 基础 `0.5.18` 镜像不可误用于 `1214`。 | §2.1 补齐 `ss -lntp` 端口核验及 `1221b` 镜像禁用提示。 |
| **`ops-1-9`** | §2.6.3 | Parser 候选值罗列 5 个且未写明必须重启 Worker 及冻结脚本口径。 | 收束为 SGLang V4.1 标准写法 `--reasoning-parser auto --tool-call-parser auto`（附容器内枚举查询兜底），明确重启 Worker 并在 2.6.4 冻结含 Parser 最终脚本。 |
| **`tech-1-4`** | §1.1、§2.5、§3.3 | 双副本 `sglang-router` 各自维护内存近似前缀树，前置网关若不做会话粘性哈希会导致前缀树分裂与命中率雪崩。 | 明确双机合池优先 `1 Active + 1 Standby`；双活 2 副本必须在前置网关强制配置 `X-Session-Id` 一致性哈希。 |
| **`tech-1-5`** | §2.4、§1.3 H3 | `deepep` + `NCCL_IB_DISABLE=1` 未显式导出现网已验证的 `ROCSHMEM_*` 参数。（注：Goldfish 2 称漏写 LightOp 环境变量属摘要误判，全文已有，已核正。） | §2.4 补齐 `ROCSHMEM_DISABLE_HDP_FLUSH=1`、`ROCSHMEM_HEAP_SIZE=3173741824`、`ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288`，并在 H3 确认。 |
| **`tech-1-6`** | §2.1、§2.6.1 | 开启 `SGLANG_USE_DPSKV4_LIGHTOP_QUANT_K_CACHE=1` 但未核验卡型 `gfx938` 与实际生效的 `kv_cache_dtype`。 | §2.1 增加 `rocminfo` 卡型核验，§2.6.1 增加 `/get_server_info` `kv_cache_dtype` 核验。 |
| **`tech-1-7`** | §2.4、§2.6.1、§3.2 R1 | DSPARK 存在上游 `#34189` 并发单字符篡改历史风险、不支持 `return_logprob: true`，且 R1 切换步长会使 DeepGEMM JIT 缓存失效。 | 在 §2.4、§2.6.1、§3.2 R1、附录 B/C 补齐异构并发标识符复述探针、禁止 `return_logprob` 说明与 R1 冷预热预期。 |

### 🟢 Nit 级优化（全部修复）

- **`ops-1-10`**：§2.2 明确标注为“备选回退路径”，补齐 `model.safetensors.index.json` 自动化分片完整性核验与 `du -sh` 实测。
- **`ops-1-11`**：§3.2 R2 补齐 `R_DEF` / `R_LONG` / `R_SPREAD` 完整参数元组，§2.4 显式钉死 `--chunked-prefill-size 8192`。
- **`ops-1-12`**：§2.1 `df -h` 加 `[ -d "$d" ]` 防报错；§2.3/§2.5 守护容器由 `docker run -itd` 改为 `docker run -d`（Router 加 `--restart unless-stopped`）。
- **`tech-1-9`**：§2.4 补充 `SGLANG_TIMEOUT_KEEP_ALIVE=900`；附录 A.2 标注旧 Engram 环境变量仅限 `sglang-das 0.5.18` 栈（升级 `≥1.0` 迁移至 `--engram-config`）。


---

## 三、Round 2 复审记录与收敛定版（`v3.0` → `v3.1`）

> **复审日期**：2026-12-24 ｜ **审查官编组**：Round 2 Ops Auditor（工程与脚本回归审计）+ Round 2 Tech Auditor（架构与参数收敛审计）
> **最终结论**：**`PASS / CONVERGED`（`v3.1` 零 🔴 Blocker / 零 🟡 Major 残余缺陷）**

| 编号 | 级别 | 定位 | 实证问题 | `v3.1` 修复措施与仲裁 |
| :--- | :---: | :--- | :--- | :--- |
| **`tech-2-1`** | 🔴 Blocker | §2.4 Engram 环境变量 | SGLang 1.0 已移除 `SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE` 并报错中止启动。 | **加固版本锁**：头部与 §2.4 显式锁定 `sglang-das 0.5.18-sf_b075` 栈，标明升级上游 `≥1.0` 时须移除旧环境变量并改用 `--engram-config '{"placement":"cpu"}'`。 |
| **`tech-2-2`** | 🔴 Blocker | §2.6.2 `evalscope` | `temperature: 0.0` + `max_tokens: 4096/8192` 对带思考链（`reasoning_content`）的 `1214` 易引发分布偏离与 `finish_reason: "length"` 截断丢分。 | **采纳修复**：正式复测统一为 `temperature: 1.0, top_p: 0.95`，`max_tokens` 抬升至 `16384`（`gsm8k`/`humaneval`）与 `32768`（`math_500 Level 3`），并强制核验截断率。 |
| **`ops-2-1`** | 🟡 Major | §2.3 `docker run` | 同时传入互斥的 `--shm-size=256G` 与 `--ipc=host`。 | **采纳修复**：保留 `--ipc=host`，移除 `--shm-size=256G`；§2.1 核验宿主机 `/dev/shm ≥ 64Gi`。 |
| **`ops-2-2`** | 🟡 Major | §2.5 Docker 命令 | 摘要误报缺少 `--network host` 与混列参数。 | **核正（`CONTEST`）**：`v3.0` 原文已将 `--restart unless-stopped --network host` 正确置于镜像名之前。 |
| **`ops-2-3` + `tech-2-4`** | 🟡 Major | §1.1、§2.5 K8s | `per_rank` 不占 `/dev/shm`，盲目设 `dshm: 256Gi` 会计入 Pod `memory` cgroup 配额并挤压主机内存；原 K8s 必改计数写错。 | **采纳修复**：§1.1/§2.5 改为 `dshm: 64Gi` 并保留 `memory: 640Gi`（建议 `768Gi`）；明确 `per_rank` 不占用 `/dev/shm` 与 `emptyDir` 计入 Pod cgroup。 |
| **`ops-2-4`** | 🟡 Major | §2.1 / §2.3 / §2.4 | `deepep_IntraConfig.json` 条件挂载后未在 §2.4 引用、§2.1 未核验。 | **采纳修复**：§2.1 补 `ls -l` 核验；H3 与 §2.4 明确加载参数挂接位。 |
| **`tech-2-3`** | 🟡 Major | §2.4、R4 | `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=1024` 对 `8192/8=1024` 零裕度，易触发 DeepEP 断言崩溃。 | **采纳修复**：默认升至 **`2048`**，R4 测 `16384` 分块时升至 **`4096`**，附录 C 新增对应排障项。 |
| **`tech-2-5`** | 🟡 Major | §2.4、附录 C | `MEM_FRACTION_STATIC=0.89` 仅留 `11%` 静态外 HBM 给 `ROCSHMEM_HEAP_SIZE`（3 GiB/rank）与激活/工作区。 | **采纳修复**：§2.4 参数化 `MEM_FRACTION_STATIC` 并在说明与附录 C 注明 OOM 时直接回调至 `0.85`。 |
| **`tech-2-6`** | 🟡 Major | §2.4 Bash 脚本 | `$PARSER_ARGS` 无引号展开存在词拆分风险（`SC2086`）。 | **采纳修复**：改为 Bash 数组 `PARSER_ARGS=()` 并以 `"${PARSER_ARGS[@]}"` 展开（`SPEC_ARGS` 同步数组化）。 |
| **`ops-2-5`–`ops-2-7`** | 🟢 Nit | 多处 | 硬编码调优参数、`S1–S4` 编号冲突、`PYTHONPATH` 尾冒号、`enable_multithread_load` 字符串布尔值、§2.1 `set -e` 容错、头部过程语态。 | **全部采纳修复**：§1.4 重命名为 `D1–D5`；`DSPARK_*` / `CUDA_GRAPH_MAX_BS_DECODE` / `MEM_FRACTION_STATIC` 全量参数化；修复 `PYTHONPATH` 与 JSON 布尔值 `true`；§2.1 加 `|| true`；头部移除评审过程字样。 |
