---
name: inferbench-qa
description: 执行 InferBench 离线发行包构建校验、回归门禁、分层错误信封分诊、长程任务防黑洞等待与本地 Docker Desktop K8s 多节点仿真验收时使用；不替代人工确认实验计划或执行生产压测。
---

# InferBench 构建、门禁验证与故障分诊

保障 `inferbench/`、`deploy/` 与 `tests/inferbench/` 回归常绿，并为 Agent 提供标准化的分层错误定位与离线发行包质量门禁。

## 1. 标准回归门禁

改动 `inferbench/`、`deploy/` 或 `tests/inferbench/` 后按顺序执行：

```bash
# 0) 开发依赖（全部能力组 + pytest / ruff / build）
python -m pip install -e ".[dev]"

# 1) 静态规范检查
ruff check .

# 2) InferBench 全量离线单测（无 GPU/NPU、无外网、无固定端口绑定）
pytest -q

# 3) 部署脚本语法与 Web UI JS 语法
bash -n deploy/bootstrap-agent.sh deploy/install-control.sh deploy/k8s/verify-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
```

```bash
# 4) 技能与契约同步门禁（改 .agents/skills、总览文档或 tool_contract.json 后必跑）
pytest -q tests/inferbench/test_agent_skills_sync.py tests/inferbench/test_cli_and_skills.py
```

涉及 `pyproject.toml` 改动时：

```bash
python -m build --sdist --wheel --outdir dist .
```

验证 sdist / wheel 的顶层内容只含 `inferbench/**` 与分发元数据、依赖声明符合对应能力组（无第三方依赖泄漏）；在仓库目录外的干净虚拟环境分别按 `control` / `agent` / `analysis` / `dev` 安装，确认 `inferbench.__file__` 指向虚拟环境且 `inferbench --version` 正常（不要用 `--no-deps` 绕过依赖解析）。仓库 CI 复用同样的构建与隔离安装冒烟。

## 2. 离线发行包构建与自检

```bash
# 默认构建双架构便携包（包含 evalscope / sglang 客户端层，免 Torch）
python3 -B -m inferbench.interfaces.cli.main build-kit --repo-root . --output-dir var/dist --arch multi

# 最小核心包（不含外部工具层）
python3 -B -m inferbench.interfaces.cli.main build-kit --repo-root . --output-dir var/dist --arch multi --external-tools none

# 显式包含原生 vLLM（需目标构建环境具备匹配 Torch/GPU 栈）
python3 -B -m inferbench.interfaces.cli.main build-kit --repo-root . --output-dir var/dist --arch multi --external-tools all
```

`OfflineKitBuilder` 自动执行文本文件 UTF-8 BOM / CRLF 拦截（强制纯 LF）、写入 `kit_manifest.json` 并在临时目录解压自检。`--source-only` 用于快速开发测试。`--emit-run` 只为自包含 kit 额外生成 control / agent 自解压 `.run`；`--source-only` 搭配时必须 fail-closed，回归 `tests/inferbench/test_self_extracting_installer.py`。

改动 `.agents/skills/`、`docs/architecture/inference-optimization/inferbench-agent-skills.md` 或 `tool_contract.json` 后必须重跑 `build-kit`：Zone A 离线包只打包 operator / fleet / loadgen / qa 四个技能与契约。

## 3. 分层错误信封（`ErrorEnvelope`）分诊矩阵

所有异常均封装为 `{"layer", "code", "message", "retryable", "hint", "trace_id"}`：

| `layer` | 典型情形 | `retryable` 策略 | 处置动作 |
|---|---|---|---|
| `control_plane` | `OptimisticLockError`（409）、`LeaseConflictError`（409）、参数校验失败（400） | `false` | 重新 `GET` 最新 `resource_version` 或等待租约释放；严禁盲目重放 |
| `node_agent` | 代理超时、驱动 CLI 超时、Token/协议不匹配（401）、看门狗回收 | 瞬时超时 `true`；鉴权/协议 `false` | 检查 `X-Cluster-Token`、`X-Protocol-Version` 与节点 `GET /v1/health` |
| `target_llm` | `HTTP_5xx`、SSE 断流、`HBM >= 95%`、`retracted_delta > 0`、`error_rate > 10%` | 偶发网络 `true`；红线熔断 `false` | 红线触发自动 `ABORT` 并释放租约，上报人工排查显存/并发/启动参数 |

## 4. 长程任务防黑洞与本地 K8s 仿真验收

- **防黑洞硬限**：`GET /v1/jobs/{job_id}/wait?max_wait=90` 硬上限为 `95s`；单回合累计轮询不超过 `100s`，超时未完成时汇报 `job_id`、当前状态与后续查询命令后交还控制权。
- **本地 Docker Desktop K8s 仿真**（验证真实 FastAPI / uvicorn / httpx 多容器通信与端到端导出）：
  ```bash
  ./deploy/k8s/verify-k8s.sh
  kubectl delete namespace inferbench-lab
  ```
  该脚本会操作本机 `inferbench-lab` namespace，运行前确认集群归属。

## 5. 技能契约、doctor 与 SSH 部署回归

- `tests/inferbench/test_agent_skills_sync.py`：校验五个 SKILL.md 的 frontmatter 与关键能力词，以及 tool_contract 的 profile enum / node_deploy_tools 与代码同步。
- `tests/inferbench/test_doctor_readiness_contract.py`：`inferbench doctor --strict` 必须把 `/v1/health` 的 `status: ok` 判为 PASS，`external_toolchains` 必须来自实时 `detect()` 而非静态 manifest。
- `tests/inferbench/test_ssh_node_deployer.py`：Agent 安装包上传、SSH 预检、`deploy-agent` 任务（root 自动安装 / 非 root 仅 push）与节点删除租约保护。
- 三向 1221 对照：`bash deploy/k8s/run-1221-ab-k8s.sh --quick`（先 `verify-k8s.sh` 拉起 `inferbench-lab`）跑 Baseline-B / 1221A / 1221B → export → analyze → compare，产物在 `var/k8s_1221_run/`；`--help` 可看 `--skip-build` / `--skip-deploy` / `--export-dir`。

## 6. 离线发行包终检

1. 产出后在工作目录重算 `SHA256SUMS.txt`，并逐个 `bash inferbench-*.run --verify-only`。
2. 解包 tar.gz 校验 `kit_manifest.json.files` 与构建快照逐字节一致、两架构清单相同、`self_contained` 与 `external_tools_ready` 为 true；确认无 Zone B 模块泄漏（warehouse / publication_bridge / cmd_evidence / analysis_uc / domain/evidence.py）。
3. Ubuntu 24.04 容器内 `control .run` 安装 → 起 `serve-control` → `inferbench doctor --strict`（6/6 PASS）→ `inferbench api nodes`。容器无 systemd，安装器的 systemd 分支只能靠单测覆盖。
