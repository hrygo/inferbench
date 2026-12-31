---
name: inferbench-init
description: InferBench 全环境 Day-0 安装、控制面原地升级、回滚与就绪验收：覆盖双架构统一 installer（内嵌另一架构完整 Agent）、完整独立 Agent、wheel/sdist、源码、非 root/容器/K8s 与 macOS 分析包；不负责实验规划、批量扩容（转 `$inferbench-fleet`）或证据分析（转 `$inferbench-analysis`）。
---

# InferBench 安装、初始化与升级交付（全环境 × 全安装包）

覆盖从任意官方发行物到可验证 InferBench 环境的完整闭环：**先判环境 → 再选安装包 → 再定角色与托管方式 → 安装 → 验收 → 交接**。

> **macOS 边界**：Apple Silicon macOS 只做离线分析（`analyze` / `warehouse` / `publication export` / `evidence verify`）与本机 Docker Desktop K8s 仿真宿主，使用 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`（路径 E，详见 `$inferbench-analysis`）。不存在 macOS 原生 Control Plane、Node Agent、systemd/launchd 托管或 macOS 安装归档；本技能路径 A/B/F 的 installer、完整 Agent `.tar.gz` 与 `agent-packages` 仅面向 Linux `x86_64` / `aarch64`。

## 0. 先做场景判定（不要跳过）

### 只使用远程 Control Plane（无需本机安装）

如果 Control Plane 已由他人部署，你只是通过 Agent Skills 操作实验，**不要执行本技能的安装步骤**：

- 配置 `INFERBENCH_CONTROL_URL`（例如 `http://<control-host>:8800`）与**自己的个人 Token** `INFERBENCH_TOKEN`（控制面 `users.json` 中映射到你显示名的那一条）。
- 任意 HTTP 能力的 Agent 直接调用 `GET $INFERBENCH_CONTROL_URL/v1/agent/manifest`（带 `X-Cluster-Token: $INFERBENCH_TOKEN` 或 `Authorization: Bearer $INFERBENCH_TOKEN`）获取 skills、`/v1/agent/tool-contract` 与 `/openapi.json`，无需本机 CLI 或 `dsh-client.env`。
- 只有部署/升级 Control Plane 或节点 Agent 时才需要 `INFERBENCH_CLUSTER_TOKEN`（管理员与 Control Plane → Node Agent 服务 Token）；普通使用者不要复用它。

按顺序回答四问：

1. **目标环境**：Linux 裸机/VM（`x86_64`/`aarch64`）、Linux 容器或无 systemd 主机、K8s、非 root 自定义目录、Apple Silicon macOS（仅分析/仿真）、开发工作站（源码/wheel）。
2. **可用安装包**：Linux canonical Release 恰有四个自包含包：`inferbench-installer-{x86_64,aarch64}-*.tar.gz`（统一安装包，各内嵌另一架构的完整 Agent）与 `inferbench-agent-{x86_64,aarch64}-*.tar.gz`（完整、独立、可单独安装的节点 Agent）；另有 wheel/sdist（Python 集成）、源码 checkout、`inferbench-analysis-macos-arm64-*.tar.gz`。
3. **进程角色**：`all`（控制面 + 本机 Agent）/ `control`（仅控制面）/ `agent`（独立算力节点）/ 仅离线分析。
4. **托管方式**：`systemd`（常规 Linux 宿主机）/ `process`（容器、无 systemd、受限环境）/ `none`（静态铺包，不启动服务）/ 无（wheel、源码由调用方托管）。

| 用户场景 | 首选安装包 | 入口 |
|---|---|---|
| Linux 单机开箱即用 / 仅控制面 / 独立 Agent | `inferbench-installer-<arch>-<version>-<date>.tar.gz` | 路径 A |
| 气隙主机独立节点接入或镜像预装 | `inferbench-agent-<arch>-<version>-<date>.tar.gz`（完整自包含；每个 Linux 架构都发布） | 路径 B |
| Python 集成、CI、自定义容器镜像 | `inferbench-<version>-py3-none-any.whl` / sdist | 路径 C |
| 本地开发与 Loopback 调试 | 源码 checkout + `pip install -e ".[dev]"` | 路径 D |
| Apple Silicon macOS 离线分析 / 本机 K8s 仿真 | `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz` | 路径 E |
| 异构算力节点纳管（SSH / 单行自举） | Control installer 自动预置的 `agent-packages` + `deploy-agent` / `bootstrap`（覆盖 x86_64 与 aarch64，无需上传） | 路径 F（执行细节转 `$inferbench-fleet`） |

完整矩阵（平台 × 包 × 角色 × 初始化命令 × 验收 × 边界/回滚）：[references/installation-scenario-matrix.md](references/installation-scenario-matrix.md)。

## 1. 六种安装路径

### 路径 A：统一 installer `.tar.gz`（Linux 生产唯一安装包）

统一安装包解压后自带 `QUICKSTART.md`、`deploy/` 安装脚本、完整运行时与依赖；支持 `--mode all | control | agent`（默认 `all`）。每个 installer 恰好内嵌另一 CPU 架构的完整 Agent 归档（x86_64 installer → aarch64 Agent，反之亦然），字节与该架构独立发布的 Agent 完全一致；安装 Control 时由完整 payload 现场导出本机架构 Agent 归档（版本号/日期与内嵌包一致，保证两架构种子同版同日），再自动预置两架构完整 Agent。下载后先按 `SHA256SUMS` 校验（可用 `sha256sum -c SHA256SUMS --ignore-missing`），再在空目录解压并按角色执行：

```bash
# 1) 解压 canonical 统一安装包，后续命令在解压目录执行
tar -xzf inferbench-installer-x86_64-<version>-<date>.tar.gz

# 2) 单机开箱即用（Control Plane + 本机 Agent + 自动生成 Token + 注册校验）
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz --mode all

# 3) 仅控制面（对外通告地址）
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz \
  --mode control --advertise-host <CONTROL_IP>

# 4) 独立 Agent / 算力节点加入（控制面 URL + 权限 600 的 token 文件）
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz --mode agent \
  --control-url http://<CONTROL_IP>:8800 --token-file /root/inferbench.token \
  --node-id <NODE_ID> --host-ip <NODE_IP>

# 5) 非 root 自定义根目录（状态/配置/日志全部落在安装根内）
bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz --mode all \
  --install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810

# 6) 容器/受限主机（无 systemd）强制纯进程托管
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz --mode all --service-manager process

# 7) 自定义可读组（dsh-client.env 为 640；chgrp 失败自动回滚）
sudo bash deploy/install-inferbench.sh \
  --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz --mode all --dsh-group <GROUP>
```

独立完整 Agent：`inferbench-agent-<arch>-<version>-<date>.tar.gz` 解压后执行 `sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-<arch>-<version>-<date>.tar.gz --mode agent --control-url http://<CONTROL_IP>:8800 --token-file /root/inferbench.token --node-id <NODE_ID> --host-ip <NODE_IP>`。Control 的 canonical installer 安装后自动把内嵌另一架构完整 Agent（原始字节）与现场导出的本机架构完整 Agent 归档（版本号/日期一致）预置到 `INFERBENCH_AGENT_PACKAGES_DIR`；`GET /v1/nodes/agent-packages?arch=aarch64` 与 `?arch=x86_64` 应同时可列出完整包，异构部署直接由 `POST /v1/nodes/deploy-agent` 自动选择。Release 不发布独立 control 或 legacy 角色包；`deploy/install-control.sh` 与本地 `build-kit` 旧路径仅保留开发兼容。

Web UI 或 `POST /v1/nodes/bootstrap-command` 生成的自举命令带 `--token-stdin`：在目标节点提示处粘贴控制面 `/etc/inferbench/control.env` 的 `INFERBENCH_CLUSTER_TOKEN` 即可（`read -rsp` 不回显、仅经 stdin），无需手工创建 token 文件；自动化脚本可管道输入，或继续用 `--token-file <PATH>`（600 文件）。

非 root 注意：统一安装器检测到非 root 时会自动开启 `--allow-non-root` 并要求可写 `--install-root`；直接调用 `install-control.sh` / `bootstrap-agent.sh` 时必须显式传 `--allow-non-root`。在容器/K8s 无 systemd 环境中使用 `--service-manager process`，镜像构建期静态铺包用 `--service-manager none`。

> **节点级安装边界**：`--mode all` 只安装控制面所在主机的本机 Agent；每个远程算力节点仍须接入一次，但 Control 已自动预置 x86_64 与 aarch64 完整 Agent 包：`POST /v1/nodes/deploy-agent`（payload 传目标 `arch` 与可达 `control_url`）会从本地种子库选匹配的完整 Agent，无需手工上传、解包或重压；也可在目标机手工用独立 Agent 包 `--mode agent`。执行细节转 `$inferbench-fleet`。

### 路径 B：独立完整 Agent `.tar.gz`（目标节点/替换种子包）

```bash
tar -xzf inferbench-agent-aarch64-<version>-<date>.tar.gz
sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-aarch64-<version>-<date>.tar.gz \
  --mode agent --control-url http://<CONTROL_IP>:8800 \
  --token-file /root/inferbench.token --node-id <NODE_ID> --host-ip <NODE_IP>
```

每个架构的独立 Agent 都是完整、可单独安装的节点包：不需宿主 Python、pip、curl 或外网；自带 Python 运行时、`pydeps/`、外部工具链、`deploy/`、离线分析与证据仓及全部 11 个 Skills。Release 的 Linux 生产路径不再发布 legacy kit 或 control 角色归档；本地 `build-kit` 默认/兼容模式仅供开发验证，生成物不应作为 Release 分发给用户。

### 路径 C：wheel / sdist（Python 集成，非气隙全功能包）

```bash
python -m venv .venv && source .venv/bin/activate
# GitHub Release 资产（按需替换 extra：control / agent / analysis / dev）
python -m pip install "./inferbench-<version>-py3-none-any.whl[dev]"
# 或从 sdist 安装（气隙环境需预置 setuptools 构建后端）
python -m pip install ./inferbench-<version>.tar.gz
```

- 按角色安装最小 extra：控制面 `[control]`、节点代理 `[agent]`、仅离线分析 `[analysis]`、全功能开发 `[dev]`。
- wheel/sdist **不携带**自带 Python 运行时、便携工具链、systemd 单元与 `.agents/skills/`；适合 Python 集成、CI 或自定义容器镜像，不承诺气隙开箱即用。
- 没有安装器生成 `dsh-client.env` 时，自行创建权限 `600` 的 env 文件并设置 `INFERBENCH_ENV_FILE`；需要 `skills_and_contract=PASS` 时显式设置 `INFERBENCH_SKILLS_DIR` 指向源码仓库 `.agents/skills`。
- 无托管进程时由调用方启动：`inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800` 与 `inferbench serve-agent --node-id <ID> --vendor hygon --control-url <URL> --host-ip <IP> --port 8810 --work-dir ./var/agent`。

### 路径 D：源码/开发 Loopback 启动

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"   # 按需可选 .[control] / .[agent] / .[analysis]
export INFERBENCH_CLUSTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(24))')"

# 终端 1：控制面
inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800
# 终端 2：节点代理（同 Token，自动注册与心跳）
inferbench serve-agent --node-id demo-node --vendor hygon \
  --control-url http://127.0.0.1:8800 --host-ip 127.0.0.1 --port 8810 \
  --work-dir ./var/agent --host 127.0.0.1
```

验收：`ruff check .`、`pytest -q`、`inferbench doctor`（本地未配工具链时接受 WARN）。

### 路径 E：Apple Silicon macOS 离线分析包

```bash
shasum -a 256 -c SHA256SUMS
mkdir -p "$HOME/inferbench-analysis"
tar -xzf inferbench-analysis-macos-arm64-<version>-<date>.tar.gz -C "$HOME/inferbench-analysis"
cd "$HOME/inferbench-analysis"
./bin/inferbench --version
./bin/inferbench analyze --archive mirror_<id>.tar.gz --output-dir out/report
./bin/inferbench warehouse migrate --db ./var/inferbench_warehouse.db
```

- 仅用于离线分析、证据仓与 Docker Desktop 本机 K8s 仿真宿主；包内携带 `inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个 Skills 与运行时 `.agents/AGENTS.md`，不写系统目录、不注册 launchd/systemd。
- **不要对此包执行 `inferbench doctor --strict` 6/6 门禁**；验收以 `./bin/inferbench --version` 与 `analyze` / `warehouse` 冒烟为准。
- 本机 K8s 仿真需先 `export PATH="$PWD/runtime/bin:$PATH"` 并确认 `kubectl` 当前 context；脚本操作当前集群，完整命令见 `$inferbench-analysis` 与 `docs/deployment.md`。

### 路径 F：批量节点纳管（转 `$inferbench-fleet` 执行）

```bash
# 控制面侧：canonical installer 安装后已自动预置两个架构的完整 Agent（无需上传）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=x86_64"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=aarch64"
# 仅替换/轮换种子包时才显式上传对应架构的完整独立 Agent（.tar.gz，<= 512 MiB）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Filename: inferbench-agent-aarch64-<version>-<date>.tar.gz" \
  --data-binary @./inferbench-agent-aarch64-<version>-<date>.tar.gz \
  "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages/upload"

# 无 SSH 直连：生成单行自举命令，在目标节点执行
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"control_url":"http://<CONTROL_IP>:8800","kit_tar":"inferbench-installer-x86_64-<version>-<date>.tar.gz","node_id":"<ID>","host_ip":"<IP>"}' \
  "$INFERBENCH_CONTROL_URL/v1/nodes/bootstrap-command"
```

SSH 预检、`deploy-agent`（必传节点可达的 `control_url`）与租约保护统一由 `$inferbench-fleet` 负责；安装完成后回到本技能用 `GET /v1/nodes` 与宿主机 `inferbench doctor --strict` 验收。

上传安装包、生成自举命令、SSH 预检/部署与删除节点属于管理操作，需管理员 Token（`is_admin=true` 的 `INFERBENCH_TOKEN` 或 `INFERBENCH_CLUSTER_TOKEN`）；只读 `GET /v1/nodes` 与 `GET /v1/nodes/agent-packages` 可用个人 Token。

## 2. 客户端环境自动加载与权限

- 配置文件优先级：**显式 `--token-file` / `--cluster-token`（兼容）→ 进程环境变量 → env 文件（`INFERBENCH_ENV_FILE` 或 `/etc/inferbench/dsh-client.env`）**；`INFERBENCH_CLUSTER_TOKEN` 只从进程环境读取，不从共享 env 文件自动加载。
- `control`、`all` 与独立 `agent` 三条安装路径都会生成 `<env-dir>/dsh-client.env`（`0640`），写入 `PATH`、`INFERBENCH_BIN`、`INFERBENCH_CONTROL_URL`、`INFERBENCH_SKILLS_DIR`、`INFERBENCH_ENV_FILE` 与个人 Token 提示，**不写管理员 Token**；`--dsh-group <GROUP>` 授权读取组，写入或 `chgrp` 失败触发回滚。
- `control.env` / `agent.env` 为 `chmod 600`；禁止提交 env 文件或把 Token 写进命令行历史、日志与工单。
- 每位使用者配置自己的个人 Token：`INFERBENCH_TOKEN`（可放进程环境或自己的私有 env 文件，优先于 `INFERBENCH_CLUSTER_TOKEN`）；`INFERBENCH_CLUSTER_TOKEN` 仅保留给管理员进程环境与 Agent 服务身份。
- 本地开发请复制 `.env.example` 为 `.env`（`chmod 600`），严禁将真实 IP/主机/Token 提交进仓库。
- 轻量多人使用时，把个人 Token 与显示名的 JSON 映射写入权限 `600` 的 `/etc/inferbench/users.json`，或通过 `--user-tokens-file` / `INFERBENCH_USER_TOKENS_FILE` 指定；`INFERBENCH_CLUSTER_TOKEN` 继续作为管理员与 Agent 服务 Token。

## 3. 服务托管、升级与自动回滚

`inferbench-service` 在 `systemd` 与纯进程（`process`）模式下提供一致接口：

```bash
inferbench-service control status
inferbench-service agent logs 100
inferbench-service control restart
```

- `--service-manager auto` 仅在 root 且 PID 1 为运行中 systemd 时选 `systemd`，容器/受限环境自动选 `process`；显式 `--service-manager systemd` 不可用时必须失败并改用 `process`。
- `--service-manager none` 只做静态铺包，不启动服务、不写 manager 元数据，**不能由 `inferbench-service` 管理**；运行时用 `inferbench serve-control` / `serve-agent` 或自定义入口启动。
- 每次安装解压至 `releases/<timestamp>_<pid>` 并原子切换 `current` 软链；升级后执行 60s 健康检查，失败自动回滚至上一 release、环境文件（含 `dsh-client.env`）、unit/manager 元数据并重启旧服务。SQLite 状态位于 `--state-dir`、Agent 工作目录位于 `--work-dir`，升级不覆盖。
- 升级操作：使用同一 `--install-root` 重跑新版本安装命令即可；旧 release 默认保留 `--keep-releases 3`。

### 3.1 存量原地升级

配置优先级为 CLI 显式参数 > 既有 `control.env` / `agent.env` / `*.manager` / `dsh-client.env` > 默认值（未指定 `--mode` 自动推导，保留自定义 `INFERBENCH_*` 键与原 `http`/`https` scheme；存量纯 `agent` 升级可省略 `--control-url` 与 token）。

```bash
# 远程 HTTP 原地升级（获人工确认且 upgrade-readiness 无阻塞后执行）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/system/installer-packages"
# 清理误传或过期安装包（在途升级引用中的包返回 409 INSTALLER_IN_USE）
curl -fsS -X DELETE -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/system/installer-packages/inferbench-installer-x86_64-<old>.tar.gz"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/system/upgrade-readiness"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"package_filename":"inferbench-installer-x86_64-<version>-<date>.tar.gz"}' \
  "$INFERBENCH_CONTROL_URL/v1/system/platform-upgrade"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/system/platform-upgrade/status"

# 宿主机本地安装器入口（自动识别原 mode、端口、state-dir 与 token）
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz
```

五步安全切换（`df` + 在途门禁 → 停旧进程 → `0700` SQLite/配置静态快照 → 原子切 `current` → 60s 版本看门狗）、分阶段自动回滚、All-in-One handoff 及零 CLI 纯 `curl` 命令见 [references/installer-and-env-matrix.md](references/installer-and-env-matrix.md)。升级成功后 `/v1/agent/manifest` 与全部 `/v1/*` 响应头（`X-InferBench-Version` / `X-InferBench-Skills-Digest`）会自动刷新，远程客户端 Agent 下次连接时将自动感知并拉取匹配的新版 Skills（也可显式执行 `inferbench skills sync` 或 `python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync`）。随后按 `$inferbench-fleet` 的 `upgrade-plan → 人工确认 → upgrade-agents` 完成在线 Agent 批量 OTA（同宿 Agent 随控制面同步升级）。

## 4. 按安装形态的验收门禁

| 安装形态 | 必过验收 |
|---|---|
| Linux canonical installer 完整安装（`all`） | `inferbench doctor --strict` 6/6 PASS → `GET /v1/health` → `GET /v1/nodes` → `GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 均列出完整种子包 |
| Linux 仅控制面（`control`） | `inferbench doctor --strict`（`control_plane=PASS`）→ `GET /v1/health` |
| 独立 Agent（`agent` / `deploy-agent`） | 安装器确认 `/v1/nodes` 注册；节点本机 `inferbench doctor --strict`（`dsh-client.env` 自动生成）与 `inferbench-service agent status`；控制面 `GET /v1/nodes` 为 `online` |
| 容器 / K8s Pod（`process`） | `inferbench-service control/agent status` → `inferbench doctor`（最小验收镜像允许 `external_toolchains=WARN`） |
| 静态铺包（`none`） | `current` 软链、`current/.agents/skills/`、`dsh-client.env`（640）、`control.env`/`agent.env`（600）齐全 |
| wheel / sdist | `inferbench --version` → `python -c "import inferbench"` → `inferbench doctor`（非 strict；未配置 Skills/工具链时接受 WARN） |
| 源码开发 | `ruff check .` → `pytest -q` → `inferbench doctor` |
| macOS 分析包 | `./bin/inferbench --version`、`analyze`、`warehouse migrate/ingest/inspect` 冒烟；**不跑 `--strict` 6/6** |

`inferbench doctor --strict` 的六项为：`python_runtime`、`core_dependencies`、`client_env`、`skills_and_contract`、`external_toolchains`、`control_plane`；任一 WARN 返回非零。

存量升级验收：重跑新版本 canonical 安装器后，既有 `control.env` / `agent.env` / `dsh-client.env` / `users.json` / SQLite 数据与自定义 `INFERBENCH_*` 键保持不变；`GET /v1/health` 返回目标 `version`；`GET /v1/nodes` 全部 `online`；`/v1/nodes/upgrade-plan` 中不再有可升级（`eligible`）节点或仅剩明确待处理项；备份快照位于 `<state-dir>/backups/pre-upgrade-*` 且目录权限 `0700`。

远程使用者无需本地 CLI：用个人 Token 调 `GET /v1/health` 与 `GET /v1/nodes` 即可确认控制面与节点状态。

## 5. 强制红线

- 严禁在命令行或日志回显真实 `INFERBENCH_CLUSTER_TOKEN`；CLI 传递 Token 优先使用 `INFERBENCH_TOKEN` 环境变量或 `--token-file`（权限 `600`）。
- 控制面运行期间禁止直接打开 `state_dir/inferbench.db` 或 `telemetry.db` 写入；所有操作走 Control HTTP API 或 `inferbench-service`。
- 生产只分发 canonical 的两架构 installer 与两个完整 Agent（各架构各一份）；禁止把 `--source-only`、本地 legacy kit、control 归档或 `.run` 当作 Release 资产。`build-kit --emit-run` 仅用于本地开发兼容验证，Release 流程不构建也不发布 `.run`。
- 运行 `deploy/k8s/verify-*.sh` 前必须确认当前 `kubectl` context 归属；脚本会修改当前集群的 `inferbench-lab` / 唯一验收 namespace。
- 不得把 macOS 分析包当作控制面安装包，也不得在 macOS 上安装 systemd/launchd 控制面服务。

## 6. 参考速查

- 全部官方发行物清单与环境 × 包 × 角色 × 验收 × 回滚矩阵：[references/installation-scenario-matrix.md](references/installation-scenario-matrix.md)
- `install-inferbench.sh` / `install-control.sh` / `bootstrap-agent.sh` 全参数、环境变量全表与常见故障排查：[references/installer-and-env-matrix.md](references/installer-and-env-matrix.md)
