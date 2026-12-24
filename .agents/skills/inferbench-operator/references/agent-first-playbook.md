# Agent-First 无 UI 端到端剧本与 Web UI 并行对照

## 1. Web UI 8 视图 ↔ Agent Skills & CLI 100% 并行矩阵

| Web UI 视图（分组） | 主责 Skills | 等价 `inferbench api` 命令 |
|---|---|---|
| 总览（`overview`） | `inferbench-operator` / `inferbench-observability` / `inferbench-init` | `health`、`obs-overview`、`nodes`、`experiments`、`obs-events` |
| 单次压测（`compose` · 实验评测） | `inferbench-loadgen` / `inferbench-operator` | `atoms`、`models`、`compose`、`plan`（另配 `inferbench init-spec`） |
| A/B/N 对照（`studies` · 实验评测） | `inferbench-study` / `inferbench-operator` | `study-create`、`studies`、`study`、`study-validate`、`study-preflight`、`study-confirm`、`study-resume`、`study-retry-arm`、`study-skip-arm`、`study-waiver`、`study-scorecard`、`study-select-winner`、`study-finals`、`study-s4`、`study-promote`、`study-rollback`、`study-abort` |
| 实验记录（`runs` · 实验评测） | `inferbench-operator` / `inferbench-observability` / `inferbench-qa` | `experiments`、`get-experiment`、`confirm`、`abort`、`run`、`run-telemetry`、`job`、`wait`、`run-e2e`、`export`、`get-export`、`download-export` |
| 算力节点（`nodes` · 算力资源） | `inferbench-fleet` / `inferbench-observability` / `inferbench-init` | `nodes`、`register-node`、`models`、`preflight`、`bootstrap`、`agent-packages`、`upload-agent-package`、`ssh-test`、`deploy-agent`、`deploy-status`、`delete-node`、`node-obs`、`node-telemetry`、`node-processes`、`sampler-start`、`sampler-stop` |
| 推理服务（`services` · 算力资源） | `inferbench-topology` / `inferbench-operator` | `services`、`service`、`register-service`、`update-service`、`delete-service`、`sync-services` |
| 集群拓扑（`topology` · 算力资源） | `inferbench-topology` | `topology-global`、`topology-changes`、`topology-refresh-all`、`node-topology`、`node-topology-refresh` |
| 实时动态（`activity` · 观测审计） | `inferbench-observability` / `inferbench-topology` / `inferbench-qa` | `obs-events`、`topology-changes`、`job` |

## 2. 全链路无 UI 剧本（Day-0 → 压测 → 离线分析与归档）

### 剧本 A：新集群冷启动到首轮验收

1. **Day-0 初始化**（`inferbench-init`）：解压 `inferbench-installer-<arch>-<version>-<date>.tar.gz` 后执行 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all --advertise-host <CONTROL_IP>` → `inferbench doctor --strict`（6/6 PASS）。`--mode all` 只纳管控面本机 Agent，不代表远程算力节点已入网。
2. **远程/异构算力节点入网**（`inferbench-fleet`）：Control 安装完毕先确认 `inferbench api agent-packages --arch x86_64` 与 `--arch aarch64` 均已有自动预置完整包（无需上传）→ 按目标架构设置 `INFERBENCH_SSH_PASSWORD` → `inferbench api ssh-test` → `inferbench api deploy-agent --arch <target> --target-control-url http://<CONTROL_REACHABLE_IP>:8800 --wait --max-wait 90`，直到 `deploy-status` 返回 `installed=true`、`agent_verified=true`、`package_name=inferbench-agent-<target>-*` 且节点 `online`、节点本机 `doctor --strict` PASS。
3. **拓扑与健康确认**（`inferbench-topology` + `inferbench-observability`）：`inferbench api topology-refresh-all` → `inferbench api topology-global` → `inferbench api obs-overview`。
4. **编排与人工确认**（`inferbench-loadgen` + `inferbench-operator`）：`inferbench api compose --recipe quick_onboarding_check --node-id <id> --model <m> --engine auto` → 展示矩阵等待人工确认。
5. **执行与导出**（`inferbench-operator`）：`inferbench api run-e2e --experiment-id <exp> --expected-version 1 --idempotency-key run-001 --preflight-node <id> --output-dir var/handback --total-timeout 90`。
6. **离线入库与发布**（`inferbench-analysis`，本机或导出副本独立执行）：`inferbench analyze` → `warehouse ingest` → `warehouse analyze` → `warehouse publish` → `publication export --dry-run`。

### 剧本 B：线上异常排障（只读无侵入）

1. `inferbench api obs-events --severity critical --limit 50`
2. `inferbench api node-obs --node-id <id>` 与 `inferbench api node-telemetry --node-id <id> --window 1h`
3. `inferbench api node-processes --node-id <id>` 核对脱敏运行参数
4. `inferbench api topology-changes --node-id <id> --limit 20` 核对服务是否发生重启或角色漂移
5. 如涉及正在进行的压测：`inferbench api run-telemetry --run-id <run_id> --pad-sec 60`，必要时由人工决定是否 `abort`。

### 剧本 C：长时任务网关安全续接

当 `run-e2e` 在 `--total-timeout 90` 到期时返回 JSON 含 `"status": "in_progress"` 与 `"resume_cmd"`，直接复制执行 `resume_cmd` 即可继续轮询至终态并自动触发异步导出与下载。禁止重新调用 `confirm`。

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

1. **升级前基线**：`inferbench api health` → `inferbench api nodes` → 记录当前 `inferbench doctor --strict` 结果。
2. **原地升级**（`$inferbench-init`）：用新版与主机架构匹配的 canonical installer 或完整独立 Agent，保持同一 `--install-root`（与 `--env-dir`、`--state-dir`、`--work-dir`）重跑对应 `--mode`，并复核两架构种子 `agent-packages`。
3. **升级后验收**：安装器 60s 健康检查与注册校验后，再跑 `inferbench doctor --strict`、`inferbench api health`、`inferbench api nodes`。
4. **失败自动回滚**：健康检查失败会恢复旧 release、`control.env`/`agent.env`、`dsh-client.env`、unit/manager 元数据并重启旧服务；用 `inferbench-service <control|agent> status` 与 `logs 100` 定位。
5. **清理（需人工确认）**：停服务 → 若用 systemd 则 `systemctl disable --now inferbench-control.service inferbench-agent.service` → 确认无保留数据后再删除 `<install-root>` / `<env-dir>`；`/var/lib/inferbench` 等状态目录未经确认不得删除。

### 剧本 F：批量纳管与无 SSH 自举

1. **验证自动预置的完整 Agent**（`$inferbench-fleet`）：`inferbench api agent-packages --arch x86_64` 与 `--arch aarch64` 都应列出 Control 安装自动预置的完整 Agent，不先调用 upload。仅在替换/轮换种子时可 `inferbench api upload-agent-package --file <inferbench-agent-<arch>-*.tar.gz>`（<= 512 MiB，完整独立包）。
2. **SSH 纳管**：设置 `INFERBENCH_SSH_PASSWORD` 或 `--ssh-password-file`（权限 `600`）→ `inferbench api ssh-test ...` → `inferbench api deploy-agent --node-id <ID> --host-ip <IP> --ssh-user root --arch <arch> --vendor <hygon|ascend> --target-control-url http://<CONTROL_REACHABLE_IP>:8800 --wait --max-wait 90` → `deploy-status` 核对 `installed=true` 与 `agent_verified=true`。每个远程节点重复一次。
3. **无 SSH 自举**：`inferbench api bootstrap --target-control-url http://<CONTROL_IP>:8800 --kit-tar <包> --node-id <ID> --host-ip <IP>`，在目标机执行返回命令。
4. **验收闭环**（`$inferbench-init`）：`inferbench api nodes` 确认目标节点 `status == "online"`；节点本机 `inferbench-service agent status`。

### 剧本 G：Apple Silicon macOS 离线分析工作站初始化

1. **校验与解压**（`$inferbench-init` 路径 E）：`shasum -a 256 -c SHA256SUMS` → `mkdir -p "$HOME/inferbench-analysis"` → `tar -xzf inferbench-analysis-macos-arm64-<version>-<date>.tar.gz -C "$HOME/inferbench-analysis"`。
2. **冒烟验收**：`./bin/inferbench --version` → `./bin/inferbench analyze --archive handback_v2_<id>.tar.gz --output-dir out/report` → `./bin/inferbench warehouse migrate --db ./var/inferbench_warehouse.db`。
3. **离线分析闭环**（`$inferbench-analysis`）：`warehouse ingest` → `warehouse analyze` → `warehouse publish` → `publication export --dry-run` → `warehouse inspect` / `evidence verify`。
4. **本机 K8s 仿真宿主**（可选，需 Docker Desktop Kubernetes）：`export PATH="$PWD/runtime/bin:$PATH"` → 确认 `kubectl config current-context` → `bash deploy/k8s/verify-k8s.sh` / `bash deploy/k8s/run-1221-ab-k8s.sh --quick`；结束后清理 `inferbench-lab` namespace（需确认）。
5. **边界**：不提供原生 Control Plane / Agent、Linux installer/完整 Agent、systemd/launchd；不运行 `inferbench doctor --strict` 6/6 门禁（包内仅 `inferbench-analysis` + `inferbench-qa`）。

### 剧本 H：容器 / K8s / 非 root 初始化

1. **容器或 K8s Pod**（`$inferbench-init`）：用 canonical installer 或完整独立 Agent，追加 `--service-manager process`；用 `inferbench-service control|agent status` 与 `inferbench doctor` 验收（最小验收镜像允许 `external_toolchains=WARN`）。
2. **静态镜像预装**：追加 `--service-manager none`；不写 manager 元数据，不能由 `inferbench-service` 管理；镜像入口改用 `inferbench serve-control` / `serve-agent`。
3. **非 root 自定义目录**：`--install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810`；状态/环境/日志默认落在安装根内。
4. **K8s 安装器验收**（`$inferbench-qa`）：确认当前 kube context 归属后，用 canonical Release installer 执行 `INFERBENCH_INSTALLER_ARCHIVE=$PWD/<installer>.tar.gz bash deploy/k8s/verify-installer-k8s.sh`。本地兼容 `.run` 是可选能力（Release 不发布该格式），需先 `build-kit --emit-run` 并改用 `INFERBENCH_RUN_INSTALLER=$PWD/<installer>.run`。脚本操作当前集群，自建并清理唯一 namespace 与镜像。
