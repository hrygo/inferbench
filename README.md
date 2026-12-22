<div align="center">

# InferBench

**分布式 LLM 推理压测 · 实验编排 · 离线分析**

把控制面、节点代理、统一发压引擎与离线分析收进一个独立的 Python 发行包。

[![CI](https://github.com/hrygo/inferbench/actions/workflows/ci.yml/badge.svg)](https://github.com/hrygo/inferbench/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB.svg)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

</div>

---

## 为什么是 InferBench

InferBench 面向需要反复、可复现地压测大模型推理服务的团队。它把一次实验拆成可审计的阶段，覆盖从**规划、人工确认、无人值守执行**到**脱敏导出、离线分析**的完整闭环：

- **两阶段确认**：`plan` 生成不可变计划，必须由人显式确认（`If-Match` + `Idempotency-Key`）后才开始发压；确认后自动执行。
- **双模 × 四引擎**：`remote`（控制机直连）与 `local_agent`（算力节点本地发压）两种发压模式，`httpx` 内置异步 SSE 引擎与 `evalscope` / `sglang_bench` / `vllm_bench` 外部适配器。
- **实验目录**：18 个内置 profile（含 OTel GenAI trace 的 `conversation_replay`）、13 个原子实验、5 套场景配方与 5 个 `init-spec` 预设开箱即用。
- **节点舰队治理**：节点注册、心跳、时钟漂移检测、能力上报、协议版本协商、独占租约看门狗，以及 Web UI SSH 一键部署（上传 Agent 安装包 → ssh-test → deploy-agent → 健康校验）。
- **实时遥测**：传感器与 NIC 计数器、引擎 KV/token 指标、脱敏进程指纹，以及带时间窗口查询的有界 ring buffer 与后台采样器。
- **安全门禁**：错误率、HBM 峰值、retracted 增量、TTFT / TPOT 分位指标门禁；红线触发自动终止。
- **脱敏导出**：按实验 / 时间 / 节点范围导出 `inferbench.export.v1` 归档，manifest 记录 SHA-256，写入前执行密钥扫描与脱敏。
- **证据仓与离线分析**：S0 硬件与启动参数审计、S1 六项门禁 A/B 对比、五维智力判分、TP4 质量退化 H1–H6 分诊；原始包隔离、净化证据入 Vault、逐轮事实与不可变修订入 SQLite WAL Warehouse，向计划台账只发布 `tuning-evidence-publication/v2` 摘要。
- **气隙交付**：离线工具包构建、`x86_64` / `aarch64` 双架构、systemd 安装器与本地 Kubernetes 仿真。
- **多入口**：`inferbench` CLI、REST + SSE API、静态 Web UI，以及供 Agent 框架使用的 `tool_contract.json`。

## 架构

```mermaid
flowchart LR
    subgraph CP["Control Plane"]
        UI["Web UI"] --> API["HTTP / SSE API"]
        API --> ORC["Plan → Confirm → Orchestrator"]
        ORC --> DB[("SQLite WAL")]
        ORC --> LEASE["Lease watchdog"]
    end
    subgraph NODE["Node Agent (per compute node)"]
        AGENT["inferbench-agent"]
        COL["Hygon / Ascend / host / engine collectors"]
        LG["LoadGen router"]
    end
    ORC -->|HTTP + cluster token| AGENT
    AGENT --> COL
    AGENT --> LG
    LG --> TARGET["Inference endpoint /v1"]
    DB --> EXPORT["Scoped handback v2 export"]
    EXPORT --> QUARANTINE["受限隔离区 quarantine/"]
    QUARANTINE --> WAREHOUSE["净化 Vault + SQLite WAL Warehouse (Zone B)"]
    WAREHOUSE --> ANALYZE["离线分析与不可变修订"]
    ANALYZE --> REPORT["Markdown · JSON · HTML"]
    ANALYZE --> PUBLICATION["tuning-evidence-publication/v2"]
```

代码按 Clean Architecture 分层：`domain`（纯模型 / 策略 / 状态机）← `application`（用例）← `adapters`（SQLite、采集器、发压引擎、导出、证据仓、分析、打包、发布桥）← `interfaces`（CLI、Control / Agent API、Web UI）。`domain` 不依赖任何框架与 I/O。详见 [架构文档](docs/architecture.md)。

## 安装

要求 Python ≥ 3.12。仓库根目录即发行包根，源码保持标准 `inferbench/` 包布局：

```bash
git clone https://github.com/hrygo/inferbench.git
cd inferbench

# 按需选择一个能力组（可叠加）
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[control]"    # 控制面（FastAPI / uvicorn / pydantic / httpx）
python -m pip install -e ".[agent]"      # 算力节点代理（+ psutil）
python -m pip install -e ".[analysis]"   # 离线分析（pydantic / jinja2）
python -m pip install -e ".[dev]"        # 开发：全部能力 + pytest / ruff / build
```

`control` / `agent` / `analysis` 三个能力组只声明各自需要的依赖；`inferbench` 顶层包导入不产生任何 I/O。

## 快速开始（单机 loopback）

```bash
# 终端 1：启动控制面（本地配置只放在环境变量或未入库的 .env）
export INFERBENCH_CLUSTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(24))')"
inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800

# 终端 2：启动一个节点代理，它会自动注册并周期上报心跳
inferbench serve-agent --node-id demo-node --vendor hygon \
  --control-url http://127.0.0.1:8800 --host-ip 127.0.0.1 --port 8810 \
  --work-dir ./var/agent --host 127.0.0.1

# 终端 3：体检 → 查看节点 → 生成实验计划
inferbench doctor
inferbench api nodes
inferbench init-spec --preset ab --node-id demo-node --model <MODEL_ID> \
  --target-url http://127.0.0.1:8000/v1/chat/completions --output plan.json
inferbench api plan --spec-json plan.json
```

`plan` 返回 `experiment_id` 与 `resource_version`。检查阶段矩阵与 `warnings` 后，再由人确认并进入无人值守闭环：

```bash
# 确认前：展示计划并等待人工决定
inferbench api confirm --experiment-id <EXP_ID> --expected-version 1 \
  --idempotency-key manual-001 --wait --max-wait 90

# 或者：确认后的单命令闭环（预检 → 确认 / 续跑 → 等待 → 导出 → 下载）
inferbench api run-e2e --experiment-id <EXP_ID> --expected-version 1 \
  --idempotency-key run-001 --preflight-node demo-node \
  --output-dir ./var/handback --total-timeout 90
```

导出归档在离线分析侧消费：

```bash
inferbench analyze --archive handback_v2_<id>.tar.gz --output-dir ./var/report
inferbench warehouse migrate --db ./var/inferbench_warehouse.db
inferbench warehouse ingest --db ./var/inferbench_warehouse.db \
  --archive handback_v2_<id>.tar.gz --work-dir ./var/tmp/extract \
  --batch-id <BATCH_ID> --campaign-id <CAMPAIGN_ID> --week-code <YYYY-Www> \
  --resource-id <RESOURCE_ID>
inferbench publication export --db ./var/inferbench_warehouse.db \
  --revision <REVISION_ID> --producer-instance-id <INSTANCE_ID> \
  --resource-id <RESOURCE_ID> --stage <STAGE> --week-code <YYYY-Www> \
  --out ./publication.json
```

`warehouse ingest` 先隔离原始归档，再把白名单解析、脱敏后的对象写入 Vault 与 SQLite WAL；逐轮测试证据、原始观测和派生计算只保存在分析区。修订封存后，`publication export` 生成有大小上限、无路径、不可变的 `tuning-evidence-publication/v2` 摘要；传 `--portal-url` 时 POST 到周报台账 v2 接收器并按其 CAS 幂等规则返回结果。预设与命令细节见 `inferbench --help`。

## 发压路由

| `load_mode` | 路径 | 适用场景 |
|---|---|---|
| `remote` | Control Plane → 目标 URL | 跨机吞吐、网关 / Router / PD 入口、多节点回归 |
| `local_agent` | Control Plane → Node Agent → `127.0.0.1:<port>` | 消除局域网抖动、单机回环、本机原生外部压测器 |

| `engine` | 运行形态 | 说明 |
|---|---|---|
| `httpx` | 内置异步 SSE 引擎（`worker_processes >= 1`） | 默认，零外部依赖，支持定制门禁、A/B、长上下文、Parity、工具调用等 profile |
| `evalscope` | 外部适配器（便携客户端） | 标准吞吐扫描、多轮与 SLA 评估；本地 tokenizer / 数据集 |
| `sglang_bench` | 外部适配器（便携客户端） | SGLang `random-ids` 等基准 |
| `vllm_bench` | 外部适配器（原生） | 需要目标机匹配 Torch / GPU 栈 |

外部适配器默认使用离线合成负载并设置 Hugging Face 离线环境变量；精确 token 计数通过 `extra_params.tokenizer_path` 指向**目标机本地**目录；只有显式设置 `allow_tokenizer_download` / `allow_dataset_download` 才允许联网。

核心内置 profile：`smoke`、`ab`、`prefix_cold_warm`、`prefix_ratio_matrix`、`coding_long_horizon`、`coding_branching_tree`、`spec_decode_code_edit`、`long_context`、`prefill_decode_interference`、`heavy_tail_replay`、`tool_call_gate`、`tp_quality_probe`、`parity`、`intel`、`soak`、`embedding_rerank`、`prefix_cache_zipf`、`conversation_replay`。

## 配置只放本地

> **不要把任何真实服务器地址、主机名、账号、密码、Token 写入仓库。**

所有部署参数都通过进程环境变量或本机 env 文件提供。仓库内只有不含真实值的 `.env.example`；`.env` 与 `.env.*` 已被 `.gitignore` 忽略。

| 变量 | 说明 |
|---|---|
| `INFERBENCH_CONTROL_URL` | Control Plane 基础 URL（如 `http://127.0.0.1:8800`） |
| `INFERBENCH_CLUSTER_TOKEN` | 集群共享 Token，Control Plane / Node Agent / CLI 使用同一值 |
| `INFERBENCH_ENV_FILE` | 客户端 env 文件路径；默认 `/etc/inferbench/dsh-client.env`（安装器生成，权限 640） |
| `INFERBENCH_CONTROL_PORT` / `INFERBENCH_AGENT_PORT` | 监听端口，默认 `8800` / `8810`；也接受 `tcp://host:port` |
| `INFERBENCH_NODE_ID` / `INFERBENCH_VENDOR` / `INFERBENCH_HOST_IP` | Node Agent 注册信息；`vendor` 为 `hygon` 或 `ascend` |
| `INFERBENCH_STATE_DIR` | Control Plane 状态与产物根目录（默认 `./var/inferbench`） |
| `INFERBENCH_AGENT_WORK_DIR` | Node Agent 工作目录（由 systemd 单元的 `--work-dir` 配置） |
| `INFERBENCH_TOOLCHAIN_ROOT` / `INFERBENCH_TOOLCHAIN_PYTHON` | 外部压测工具链根目录与 Python 解释器 |
| `INFERBENCH_LEDGER_TOKEN` | 可选：`publication export --portal-url` POST `tuning-evidence-publication/v2` 时使用的 Bearer Token |
| `INFERBENCH_SKILLS_DIR` | 控制面安装时指向其 `skills/` 目录 |
| `INFERBENCH_IMAGE_TAG` / `INFERBENCH_SKIP_BUILD` | 本地 K8s 仿真镜像 tag / 跳过构建 |

优先级：显式命令行参数 → 进程环境变量 → env 文件。示例：

```bash
cp .env.example .env
chmod 600 .env
# 编辑 .env 后，由你的 shell / 进程管理器加载（例如 set -a; source .env; set +a）
```

## CLI 一览

| 命令 | 作用 |
|---|---|
| `inferbench serve-control`（别名 `control`） | 启动 Control Plane（HTTP / SSE / Web UI） |
| `inferbench serve-agent`（别名 `agent`） | 启动节点代理并向 Control Plane 注册 |
| `inferbench doctor` | 一次性体检：Python / 依赖 / env / skills 与契约 / 外部工具 / 控制面连通性（`--strict` 时 WARN 也非零退出） |
| `inferbench init-spec` / `atoms` / `compose` | 预设、原子实验与场景配方 |
| `inferbench api ...` | 面向在线 Control Plane 的 HTTP 客户端（`nodes`、`plan`、`confirm`、`run-e2e`、`export` 等） |
| `inferbench analyze` / `compare` | 兼容离线分析、S1 A/B 对比 |
| `inferbench warehouse ...` / `publication export` / `evidence verify` | SQLite WAL 证据仓、Vault/隔离区、不可变修订与 v2 摘要发布 |
| `inferbench build-kit` / `toolchain status` | 构建离线工具包 / 检查外部压测器 |

本地 SQLite 直连命令（`nodes` / `plan` / `confirm` / `export`，需 `--state-dir`）用于控制面未启动时的离线操作；在线操作优先用 `inferbench api`。

## 目录结构

```text
inferbench/        独立 Python 发行包（Clean Architecture 四层）
  adapters/        采集器、发压引擎与 profile、SQLite / 产物存储、证据仓与 Vault、导出、分析、包装、发布桥
  application/     规划 / 编排 / 舰队 / 分析 / 导出用例与原子实验目录
  domain/          纯领域模型、策略、协议与计算器
  interfaces/      CLI、Control API、Agent API、Web UI、Agent 技能契约
deploy/            安装器、systemd 模板、本地 K8s 仿真（Dockerfile / manifest / verify 脚本）
docs/              架构、部署与 Agent 技能文档
tests/inferbench/  离线单测与边界 / 回归门禁（不需要 GPU / NPU，不绑定端口）
.agents/skills/    给 Agent 使用的 5 个 InferBench 技能（operator / fleet / loadgen / analysis / qa）
```

## 安全模型

- **确定性**：Control Plane 使用 SQLite WAL，写入串行化，实验状态流转带 `resource_version` 乐观锁，已完成的 run 不可变。
- **最小权限**：Node Agent 只暴露白名单路由，没有通用 shell 端点；受保护路由校验 `X-Cluster-Token`（恒定时间比对）与 `X-Protocol-Version`。
- **租约隔离**：节点同一时刻只允许一个活跃实验持有租约；过期租约由看门狗回收并终止孤儿进程组。
- **不落原文**：逐请求明细不记录 prompt / response 正文（`FORBIDDEN_TRACE_BODY_KEYS`）；导出前做密钥扫描，发现未脱敏内容且 `auto_redact=false` 时直接拒绝导出。
- **凭据只在本地**：仓库不含任何真实主机、IP、账号或 Token；`.env*` 被忽略（`.env.example` 除外）。报告漏洞请使用 GitHub Security Advisories，见 [SECURITY.md](SECURITY.md)。

## 开发与测试

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"
ruff check .
pytest -q
bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh deploy/k8s/verify-k8s.sh deploy/k8s/verify-installer-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
```

`pytest -q` 默认运行 `tests/inferbench/`（`pytest.ini` 已设置 `testpaths` 与 `pythonpath`）。CI 还会从构建好的 sdist / wheel 在仓库外的干净虚拟环境按四个能力组分别安装并做导入冒烟。

## 文档

- [架构与领域不变量](docs/architecture.md)
- [部署、离线包与环境配置](docs/deployment.md)
- [Agent 技能家族](docs/architecture/inference-optimization/inferbench-agent-skills.md)
- [inferbench/EGM.md](inferbench/EGM.md) — 包级接口 / 不变量 / 副作用约定
- [deploy/EGM.md](deploy/EGM.md) — 安装器与本地 K8s 仿真约定

## License

MIT © InferBench contributors. 见 [LICENSE](LICENSE)。
