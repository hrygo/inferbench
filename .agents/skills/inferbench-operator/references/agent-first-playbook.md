# Agent-First 无 UI 端到端剧本与 Web UI 并行对照

## 1. Web UI 视图（含 `#offline` 工作台）↔ Agent Skills & HTTP API 100% 并行矩阵

| Web UI 视图（分组） | 主责 Skills | 代表性 HTTP API 路由 |
|---|---|---|
| 总览（`overview`） | `inferbench-operator` / `inferbench-observability` / `inferbench-init` | `GET /v1/health`、`GET /v1/observability/overview`、`GET /v1/nodes`、`GET /v1/experiments`、`GET /v1/observability/events` |
| 单次压测（`compose` · 实验评测） | `inferbench-loadgen` / `inferbench-operator` | `GET /v1/catalog/atoms`、`GET /v1/nodes/{id}/models`、`POST /v1/experiments/compose`、`POST /v1/experiments/plan`（另配 `inferbench init-spec`） |
| A/B/N 对照（`studies` · 实验评测） | `inferbench-study` / `inferbench-operator` | `/v1/studies` 系列 21 个端点（创建/聚合接受个人 Token，13 项生命周期变更限创建人或管理员，完整映射见 `tool_contract.json`） |
| 实验记录（`runs` · 实验评测） | `inferbench-operator` / `inferbench-observability` / `inferbench-qa` | `GET /v1/experiments`、`POST .../confirm\|abort`、`GET /v1/runs/{id}[/telemetry]`、`GET /v1/jobs/{id}[/wait]`、`POST /v1/mirrors/export` |
| 算力节点（`nodes` · 算力资源） | `inferbench-fleet` / `inferbench-observability` / `inferbench-init` | `GET /v1/nodes`、`POST .../ssh-test\|deploy-agent\|bootstrap-command`、`GET|POST /v1/nodes/agent-packages`、`DELETE /v1/nodes/{id}`、`GET /v1/nodes/upgrade-plan`、`POST /v1/nodes/upgrade-rollouts` |
| 推理服务（`services` · 算力资源） | `inferbench-topology` / `inferbench-operator` | `GET|POST /v1/services`、`GET|PATCH|DELETE /v1/services/{id}`、`POST /v1/services/sync`、`POST .../rediscover`、`POST .../flush-cache` |
| 集群拓扑（`topology` · 算力资源） | `inferbench-topology` | `GET /v1/topology/global`、`GET /v1/topology/changes`、`POST /v1/topology/refresh-all`、`GET /v1/nodes/{id}/topology`、`POST .../topology/refresh` |
| 实时动态（`activity` · 观测审计） | `inferbench-observability` / `inferbench-topology` / `inferbench-qa` | `GET /v1/observability/events`、`GET /v1/topology/changes`、`GET /v1/jobs/{id}` |
| 离线分析（`#offline` 集中式工作台） | `inferbench-observability` / `inferbench-topology` / `inferbench-analysis` / `inferbench-operator` | `POST /v1/mirrors/export`、`POST /v1/mirrors/import/stage[?export_id=]` + `/commit`、`GET /v1/mirrors/batches/*`（含 `/studies*` 只读对照报告）、`GET /v1/mirrors/compare` |

## 2. 全链路无 UI 剧本（Day-0 → 压测 → 离线分析与归档）

### 剧本 A：新集群冷启动到首轮验收

1. **Day-0 初始化**（`inferbench-init`）：解压 `inferbench-installer-<arch>-<version>-<date>.tar.gz` 后执行 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all --advertise-host <CONTROL_IP>` → `inferbench doctor --strict`（6/6 PASS）。`--mode all` 只纳管控面本机 Agent，不代表远程算力节点已入网。
2. **远程/异构算力节点入网**（`inferbench-fleet`）：Control 安装完毕先确认 `GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 均已有自动预置完整包（无需上传）→ `POST /v1/nodes/ssh-test` → `POST /v1/nodes/deploy-agent`（payload 传节点可达的 `control_url`，可选 `ssh_password` 放临时 `0600` JSON 文件并 `--data-binary @file`）→ 轮询 `GET /v1/nodes/deploy-agent/{deploy_id}`（`<= 95s`），直到 `installed=true`、`agent_verified=true`、`package_name=inferbench-agent-<target>-*` 且节点 `online`、节点本机 `doctor --strict` PASS。
3. **拓扑与健康确认**（`inferbench-topology` + `inferbench-observability`）：`POST /v1/topology/refresh-all` → `GET /v1/topology/global` → `GET /v1/observability/overview`。
4. **编排与人工确认**（`inferbench-loadgen` + `inferbench-operator`）：`POST /v1/experiments/compose`（`recipe_id: "quick_onboarding_check"`、`engine: "auto"`）→ 展示矩阵等待人工确认。
5. **执行与导出**（`inferbench-operator`）：`POST /v1/experiments/{exp_id}/confirm`（带 `If-Match`、`Idempotency-Key`、`X-Actor`）→ `GET /v1/jobs/{job_id}/wait?max_wait=90` → `POST /v1/mirrors/export?async=true` → `GET /v1/mirrors/exports/{export_id}/download`。
6. **离线入库与发布**（`inferbench-analysis`，本机或导出副本独立执行）：`inferbench analyze` → `warehouse ingest` → `warehouse analyze` → `warehouse publish` → `publication export --dry-run`。

### 剧本 B：线上异常排障（只读无侵入）

1. `GET /v1/observability/events?severity=critical&limit=50`
2. `GET /v1/nodes/{id}/observability` 与 `GET /v1/nodes/{id}/telemetry?window=1h`
3. `GET /v1/nodes/{id}/processes` 核对脱敏运行参数
4. `GET /v1/topology/changes?node_id={id}&limit=20` 核对服务是否发生重启或角色漂移
5. 如涉及正在进行的压测：`GET /v1/runs/{run_id}/telemetry?pad_sec=60`，必要时由人工决定是否调用 `POST /v1/experiments/{exp_id}/abort`。

### 剧本 C：长时任务网关安全续接

当单回合 `GET /v1/jobs/{job_id}/wait?max_wait=90` 到期仍未到达终态时，下一回合继续轮询同一 `job_id` 直至完成再触发导出与下载。禁止重新调用 `confirm`。

### 剧本 D：发行包选择与首次安装（先判场景）

| 目标环境 | 选择产物 | 默认初始化 |
|---|---|---|
| Linux 裸机/VM（`x86_64`/`aarch64`），root，systemd | `inferbench-installer-<arch>-<version>-<date>.tar.gz`（主安装归档） | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all --advertise-host <CONTROL_IP>` → `inferbench doctor --strict`；仅本机 Agent，远程节点逐个再装 |
| Linux 仅控制面 | 同一 canonical `inferbench-installer-<arch>-*.tar.gz` | `--mode control --advertise-host <CONTROL_IP>`；安装后仍自动预置两架构完整 Agent |
| Linux 独立算力节点 | 统一 installer `--mode agent` 或完整独立 `inferbench-agent-<arch>-*.tar.gz` | `--control-url <URL> --token-file <600文件> --node-id <ID> --host-ip <IP>` |
| 气隙 Linux 完整铺包/镜像预装 | canonical `inferbench-installer-<arch>-<version>-<date>.tar.gz`（内嵌 opposite 架构完整 Agent）；独立节点用完整 Agent `.tar.gz` | 解出 `deploy/` 后 `install-inferbench.sh --kit-tar ... --mode <角色>`；镜像预装追加 `--service-manager none` |
| 容器 / 无 systemd | canonical installer 或完整 Agent | 追加 `--service-manager process`，用 `inferbench-service` 管理 |
| 非 root / 自定义目录 | canonical 统一 `inferbench-installer-*.tar.gz` 或完整独立 `inferbench-agent-*.tar.gz` | `--install-root "$HOME/inferbench"`（直接调用角色脚本时加 `--allow-non-root`） |
| Python 集成 / CI / 自定义镜像 | `inferbench-<version>-py3-none-any.whl` 或 sdist | `pip install` 对应 extra；手工配置 `dsh-client.env`，不承诺气隙 6/6 |
| 本地开发 | 源码 checkout | `pip install -e ".[dev]"` → `serve-control` + `serve-agent` loopback |
| Apple Silicon macOS | `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz` | 解压到用户目录 → `./bin/inferbench --version`；仅离线分析与本机 K8s 仿真 |

权威矩阵见 `.agents/skills/inferbench-init/references/installation-scenario-matrix.md`。

### 剧本 E：Linux 升级、自动回滚与清理

1. **升级前基线**：`GET /v1/health` → `GET /v1/nodes` → 记录当前 `inferbench doctor --strict` 结果。
2. **原地升级**（`$inferbench-init`）：用新版与主机架构匹配的 canonical installer 或完整独立 Agent，保持同一 `--install-root`（与 `--env-dir`、`--state-dir`、`--work-dir`）重跑对应 `--mode`，并复核两架构种子 `GET /v1/nodes/agent-packages`。
3. **升级后验收**：安装器 60s 健康检查与注册校验后，再跑 `inferbench doctor --strict`、`GET /v1/health`、`GET /v1/nodes`。
4. **失败自动回滚**：健康检查失败会恢复旧 release、`control.env`/`agent.env`、`dsh-client.env`、unit/manager 元数据并重启旧服务；用 `inferbench-service <control|agent> status` 与 `logs 100` 定位。
5. **清理（需人工确认）**：停服务 → 若用 systemd 则 `systemctl disable --now inferbench-control.service inferbench-agent.service` → 确认无保留数据后再删除 `<install-root>` / `<env-dir>`；`/var/lib/inferbench` 等状态目录未经确认不得删除。

### 剧本 F：批量纳管与无 SSH 自举

1. **验证自动预置的完整 Agent**（`$inferbench-fleet`）：`GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 都应列出 Control 安装自动预置的完整 Agent，不先调用 upload。仅在替换/轮换种子时可 `POST /v1/nodes/agent-packages/upload`（`X-Filename: inferbench-agent-<arch>-*.tar.gz`，<= 512 MiB，完整独立包）。
2. **SSH 纳管**：`POST /v1/nodes/ssh-test` → `POST /v1/nodes/deploy-agent`（payload 含 `node_id`、`host_ip`、`ssh_user`、`arch`、`vendor`、节点可达的 `control_url`，可选 `ssh_password` 放临时 `0600` 文件）→ 轮询 `GET /v1/nodes/deploy-agent/{deploy_id}`（`<= 95s`）核对 `installed=true` 与 `agent_verified=true`。每个远程节点重复一次。
3. **无 SSH 自举**：`POST /v1/nodes/bootstrap-command`（JSON body 含 `control_url`、`kit_tar`、`node_id`、`host_ip`），在目标机执行返回命令。
4. **验收闭环**（`$inferbench-init`）：`GET /v1/nodes` 确认目标节点 `status == "online"`；节点本机 `inferbench-service agent status`。

### 剧本 G：Apple Silicon macOS 离线分析工作站初始化

1. **校验与解压**（`$inferbench-init` 路径 E）：`shasum -a 256 -c SHA256SUMS` → `mkdir -p "$HOME/inferbench-analysis"` → `tar -xzf inferbench-analysis-macos-arm64-<version>-<date>.tar.gz -C "$HOME/inferbench-analysis"`。
2. **冒烟验收**：`./bin/inferbench --version` → `./bin/inferbench analyze --archive mirror_<id>.tar.gz --output-dir out/report`（兼容旧 `handback_v2_<id>.tar.gz`）→ `./bin/inferbench warehouse migrate --db ./var/inferbench_warehouse.db`。
3. **离线分析闭环**（`$inferbench-analysis`）：`warehouse ingest` → `warehouse analyze` → `warehouse publish` → `publication export --dry-run` → `warehouse inspect` / `evidence verify`。
4. **本机 K8s 仿真宿主**（可选，需 Docker Desktop Kubernetes）：`export PATH="$PWD/runtime/bin:$PATH"` → 确认 `kubectl config current-context` → `bash deploy/k8s/verify-k8s.sh` / `bash deploy/k8s/run-1221-ab-k8s.sh --quick`；结束后清理 `inferbench-lab` namespace（需确认）。
5. **边界**：不提供原生 Control Plane / Agent、Linux installer/完整 Agent、systemd/launchd；不运行 `inferbench doctor --strict` 6/6 门禁（包内携带 `inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个 Skills 与 `.agents/AGENTS.md`）。

### 剧本 H：容器 / K8s / 非 root 初始化

1. **容器或 K8s Pod**（`$inferbench-init`）：用 canonical installer 或完整独立 Agent，追加 `--service-manager process`；用 `inferbench-service control|agent status` 与 `inferbench doctor` 验收（最小验收镜像允许 `external_toolchains=WARN`）。
2. **静态镜像预装**：追加 `--service-manager none`；不写 manager 元数据，不能由 `inferbench-service` 管理；镜像入口改用 `inferbench serve-control` / `serve-agent`。
3. **非 root 自定义目录**：`--install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810`；状态/环境/日志默认落在安装根内。
4. **K8s 安装器验收**（`$inferbench-qa`）：确认当前 kube context 归属后，用 canonical Release installer 执行 `INFERBENCH_INSTALLER_ARCHIVE=$PWD/<installer>.tar.gz bash deploy/k8s/verify-installer-k8s.sh`。本地兼容 `.run` 是可选能力（Release 不发布该格式），需先 `build-kit --emit-run` 并改用 `INFERBENCH_RUN_INSTALLER=$PWD/<installer>.run`。脚本操作当前集群，自建并清理唯一 namespace 与镜像。
