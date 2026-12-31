# 部署与环境配置

InferBench 的部署拓扑只有两类进程：**Control Plane**（一个 HTTP / SSE 服务）与 **Node Agent**（每个算力节点一个）。本文覆盖 canonical 双架构统一 installer、完整独立 Agent、源码安装、systemd 安装、macOS ARM64 离线分析包、本地 K8s 仿真和本地环境配置。

## 发行包与适用环境总览

GitHub Release 默认发布 **7 个资产：6 个安装/分发包 + 1 个 `SHA256SUMS`**（不包含 `.run`、legacy offline-kit 或独立 control 角色包）；macOS ARM64 分析包默认不构建，仅仓库变量 `BUILD_MACOS_RELEASE=true` 时额外发布（共 8 个资产）。按目标环境选择：

| 包 | 平台 / 架构 | 用途 |
|---|---|---|
| `inferbench-<version>.tar.gz`（sdist） | 任意 Python >=3.12 | 源码分发、二次构建；不携带运行时、工具链与 Skills 目录 |
| `inferbench-<version>-py3-none-any.whl` | 任意 Python >=3.12 | 零强制第三方依赖纯 Python 包：与 Skills 包完全解耦；普通用户按需 `pip install` 可得可选 CLI（离线分析需 `[analysis]`），亦提供 `control` / `agent` / `dev` extras |
| `inferbench-agent-skills-<version>.zip` | 跨平台纯文本（零 wheel / 零二进制） | **HTTP-first Agent Skills 分发包**：含运行时 `AGENTS.md`、11 Skills、`tool_contract.json` 与 `manifest.json`（版本/SHA-256 漂移校验）；控制面操作零安装即用，离线分析/本机运维由 Skills 智能发现并按场景引导下载安装对应 CLI 或发行包 |
| `inferbench-installer-x86_64-<version>-<date>.tar.gz` | Linux `x86_64` | **x86_64 生产统一安装包**：完整 P1 运行时、`pydeps/`、工具链、11 Skills、运行时 `.agents/AGENTS.md`（根 `AGENTS.md` 子集）与研发说明 `AGENTS.md`、离线分析与证据仓、统一安装器；`agent-packages/aarch64/` 内嵌另一架构**完整独立 Agent 原始归档**与 `SHA256SUMS`。解压执行 `deploy/install-inferbench.sh --kit-tar <archive> --mode all\|control\|agent`；安装时 Control 校验并释放内嵌 aarch64 包，同时由本机完整 payload 现场导出 x86_64 完整 Agent 归档（版本号/日期与内嵌包一致），自动预置 x86_64 + aarch64 两个完整 Agent，可直接 `deploy-agent` 异构节点 |
| `inferbench-installer-aarch64-<version>-<date>.tar.gz` | Linux `aarch64` | **aarch64 生产统一安装包**：同上，`agent-packages/x86_64/` 内嵌 x86_64 完整独立 Agent；安装时现场导出 aarch64 完整 Agent 归档并自动预置两架构完整 Agent |
| `inferbench-agent-x86_64-<version>-<date>.tar.gz` | Linux `x86_64` | **完整、独立自包含节点 Agent**（与 aarch64 installer 内嵌的 x86_64 副本逐字节相同）：完整运行时/依赖/工具链/11 Skills/运行时 `.agents/AGENTS.md`（根 `AGENTS.md` 子集）/离线分析与证据仓；目标机解压执行 `deploy/bootstrap-agent.sh --kit-tar <archive> --mode agent ...`，也可作为替换 Control 种子的完整包。Control 安装时现场导出的本机架构包内容等价、版本号/日期一致，但为现场重新打包，不保证与独立 Release Agent 的 SHA-256 逐字节相同 |
| `inferbench-agent-aarch64-<version>-<date>.tar.gz` | Linux `aarch64` | 同上（完整、独立、可单独安装的 aarch64 节点 Agent，不降级为最小 core；与 x86_64 installer 内嵌的 aarch64 副本逐字节相同；Control 安装时现场导出的本机架构包内容等价、版本号/日期一致，但为现场重新打包） |
| `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`（可选） | Apple Silicon macOS `arm64` | **仅**离线分析、证据仓与 Docker Desktop 本机 K8s 仿真宿主；不含原生控制面或 launchd/systemd |
| `SHA256SUMS` | 全平台 | 全部资产的 SHA-256 校验清单（`sha256sum --check SHA256SUMS`；macOS 用 `shasum -a 256 -c SHA256SUMS`） |

完整的「环境 × 包 × 角色 × 初始化命令 × 验收 × 回滚」矩阵见 [`.agents/skills/inferbench-init/references/installation-scenario-matrix.md`](../.agents/skills/inferbench-init/references/installation-scenario-matrix.md)。

## 本地开发安装

```bash
git clone https://github.com/hrygo/inferbench.git
cd inferbench
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"
```

`dev` extra 包含全部能力组（`control` / `agent` / `analysis`）与 pytest、ruff、build。只部署控制机时安装 `".[control]"`；只部署节点时安装 `".[agent]"`；只做离线分析时安装 `".[analysis]"`。

GitHub Release 的 wheel/sdist 也可在干净 venv 中安装（不携带自带运行时、工具链与 `.agents/skills/` 目录）：

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install "./inferbench-<version>-py3-none-any.whl[dev]"   # 或按需 [control] / [agent] / [analysis]
inferbench --version
```

wheel/sdist 由调用方启动进程与准备 `dsh-client.env`；需要气隙开箱即用、`inferbench-service` 服务托管与 `doctor --strict` 6/6 时请使用上面的 canonical 统一 installer 或完整独立 Agent `.tar.gz`。

## 配置只放本地环境

**所有真实服务器信息都只能存在于本机环境变量或未入库的本地 env 文件，禁止提交到仓库。** 仓库内只有 `.env.example`（占位值）；`.gitignore` 忽略 `.env` 与 `.env.*`。

```bash
cp .env.example .env
chmod 600 .env
# 用编辑器填入真实值后，在需要它的 shell 中加载
set -a; source .env; set +a
```

也可以使用 `INFERBENCH_ENV_FILE` 指向任意本地文件；`inferbench doctor` 默认读取 `/etc/inferbench/dsh-client.env`。shell 导出的进程环境变量优先级高于 env 文件。共享 `dsh-client.env` 只自动加载个人 `INFERBENCH_TOKEN`；管理员 `INFERBENCH_CLUSTER_TOKEN` 只从进程环境读取，不随共享文件分发。

### 变量参考

| 变量 | 组件 | 说明 |
|---|---|---|
| `INFERBENCH_CONTROL_URL` | CLI / Agent | Control Plane 基础 URL（`http://<control-host>:8800`） |
| `INFERBENCH_TOKEN` | CLI / 远程 Agent | **使用者个人 Token**；优先于 `INFERBENCH_CLUSTER_TOKEN`，用于 Agent Skills 与远程 HTTP API |
| `INFERBENCH_CLUSTER_TOKEN` | 管理员 / Agent 服务 | 管理员与 Control Plane → Node Agent 服务 Token；控制面与 Agent 必须一致，普通使用者不要复用 |
| `INFERBENCH_USER_TOKENS_FILE` | Control Plane | 可选：多用户 Token JSON 文件；`token -> 显示名`，未设置时尝试 `/etc/inferbench/users.json` |
| `INFERBENCH_ADMIN_NAME` | Control Plane | 管理员集群 Token 的显示名，默认 `admin` |
| `INFERBENCH_ENV_FILE` | CLI | 客户端 env 文件路径，默认 `/etc/inferbench/dsh-client.env` |
| `INFERBENCH_CONTROL_PORT` | Control Plane | 监听端口，默认 `8800`；亦接受 `tcp://host:port` |
| `INFERBENCH_AGENT_PORT` | Node Agent | 监听端口，默认 `8810` |
| `INFERBENCH_NODE_ID` | Node Agent | 节点标识（任意稳定字符串） |
| `INFERBENCH_VENDOR` | Node Agent | `hygon` 或 `ascend` |
| `INFERBENCH_HOST_IP` | Node Agent | Control Plane 访问该节点用的地址 |
| `INFERBENCH_STATE_DIR` | Control Plane | 状态库与产物根目录（默认 `./var/inferbench`） |
| `INFERBENCH_AGENT_PACKAGES_DIR` | Control Plane | SSH 部署扫描/上传完整 Agent 包的首选目录（支持 `:` 分隔多目录）；canonical installer 安装时自动预置 x86_64 与 aarch64 两个完整 Agent 到 `<install-root>/kits` 并写入 `control.env`，无需上传即可部署异构节点 |
| `INFERBENCH_SKILLS_DIR` | Control Plane | 安装器写入的技能目录路径 |
| `INFERBENCH_TOOLCHAIN_ROOT` / `INFERBENCH_TOOLCHAIN_PYTHON` | Agent / 控制机 | 外部压测工具链根目录与 Python 解释器 |
| `INFERBENCH_LEDGER_TOKEN` | `publication export` | 可选：向 `--portal-url` 指定的周报 v2 接收器发布时的 Bearer Token |
| `INFERBENCH_IMAGE_TAG` / `INFERBENCH_SKIP_BUILD` | K8s 验证脚本 | 本地仿真镜像 tag / 跳过镜像构建 |
| `PROJECT_VAR_DIR` | CLI | 本地运行态根目录（默认 `./var`） |

`INFERBENCH_CONTROL_PORT` / `INFERBENCH_AGENT_PORT` 在 Kubernetes 中可能被注入为 `tcp://<service>:<port>`；启动器接受这种写法并只取端口。

### 控制面 env 文件示例（安装器生成）

```dotenv
INFERBENCH_CONTROL_PORT=8800
INFERBENCH_CLUSTER_TOKEN=<generated-on-host>
INFERBENCH_STATE_DIR=/var/lib/inferbench
INFERBENCH_AGENT_PACKAGES_DIR=/opt/inferbench/kits
```

### 客户端 env 文件示例（安装器生成）

```dotenv
INFERBENCH_CONTROL_URL=http://control-host.invalid:8800
INFERBENCH_CLUSTER_TOKEN=<generated-on-host>
INFERBENCH_SKILLS_DIR=/opt/inferbench/current/.agents/skills
```

安装器把 `control.env` / `agent.env` 设置为权限 `600`，把 `/etc/inferbench/dsh-client.env` 设置为 `640`（并归属指定的 `--dsh-group`）。`dsh-client.env` 仅含控制面地址、CLI 路径与个人 Token 提示，**不写入管理员 Token**；每位使用者在自己的环境或私有 env 文件中设置 `INFERBENCH_TOKEN`。切勿提交这些文件或把 Token 写进命令行历史、日志与工单。

### 轻量多人 Token 配置

不引入独立身份系统。管理员继续使用 `INFERBENCH_CLUSTER_TOKEN` 调用 Agent 和管理操作；普通用户使用各自的 Token 访问 Control API 与 Web UI：

```bash
sudo install -m 600 /dev/null /etc/inferbench/users.json
sudo tee /etc/inferbench/users.json >/dev/null <<'JSON'
{
  "<alice-personal-token>": "张三",
  "<bob-personal-token>": "李四"
}
JSON

inferbench serve-control --user-tokens-file /etc/inferbench/users.json
```

也可以设置 `INFERBENCH_USER_TOKENS_FILE`。文件同时接受 `[{"token":"...","name":"..."}]` 形式。用户 Token 必须与集群 Token 不同，显示名需唯一且不能与管理员显示名（`--admin-name` / `INFERBENCH_ADMIN_NAME`，默认 `admin`）相同；Token 值不会进入日志或 API 响应，响应头 `X-InferBench-User` 只携带 URL 编码后的显示名。

Web UI 在页面输入个人 Token（存 `sessionStorage`）；CLI 与远程 Agent 使用 `INFERBENCH_TOKEN`（显式 `--token-file` 优先；`--cluster-token` 仅作兼容且不推荐；`INFERBENCH_CLUSTER_TOKEN` 仅从进程环境作管理员回退）。控制面统一按 Token 值解析显示名，并回写 `X-InferBench-User` 响应头。

多人共享节点时的最小互斥语义：

- 所有用户都能查看实验创建人、目标节点、节点当前执行租约和规划占用者。
- 多个用户可以为同一节点创建草稿，规划阶段是共享占用，不互相阻塞。
- 只有实验创建人或管理员可以确认、中止该实验；普通用户尝试操作他人实验返回 `403`。
- 确认执行时，控制面一次性独占实验计划涉及的全部节点；任一节点正在运行他人实验时直接返回冲突，原草稿保持不变。租约记录实际执行者显示名（管理员代为确认时记录管理员）。
- 运行期间持续续期全部目标节点租约；结束、失败、中止或放弃草稿后释放；进入执行后规划占用自动清除。
- 管理员 Token（`INFERBENCH_CLUSTER_TOKEN`）负责节点注册/心跳、安装包上传、SSH 预检与部署、生成自举命令、拓扑上报/刷新、遥测采样器启停和删除节点；个人 Token 调用这些管理接口返回 `403`，规划、确认自己实验、观测与导出不受影响。
- Web UI 与远程事件流不把个人 Token 放入 URL：先用认证头 `POST /v1/events/ticket` 换取短期票据（默认 120s），再连接 `GET /v1/events?ticket=<ticket>`。

### 远程 Agent 接入（任意 Agent，个人 Token）

Agent Skills 以 Control Plane HTTP API 为第一等传输：任何具备 HTTP 能力的 Agent（Claude Code / Codex / Cursor / 云端 Agent / 脚本）只需 Control Plane 地址与**使用者自己的个人 Token**，无需本机安装 `inferbench` CLI 或 `dsh-client.env`。

```bash
export INFERBENCH_CONTROL_URL="http://<control-host>:8800"
export INFERBENCH_TOKEN="<alice-personal-token>"

# 发现 skills、工具契约与 OpenAPI 地址
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/agent/manifest"

# 获取单个 skill（SKILL.md + references），或一次性下载全部 10 个 skills
curl -sS -H "Authorization: Bearer $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/agent/skills/inferbench-operator"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" -o inferbench-agent-skills.zip "$INFERBENCH_CONTROL_URL/v1/agent/bundle"
```

- 认证头：`X-Cluster-Token: <personal-token>` 或 `Authorization: Bearer <personal-token>`；`X-Actor` 仍表示 `human` / `dsh_agent` / `scheduler`。
- 远程分发端点（均需个人 Token）：`GET /v1/agent/manifest`、`GET /v1/agent/agents-md`、`GET /v1/agent/skills/{name}`、`GET /v1/agent/tool-contract`、`GET /v1/agent/bundle`；`/openapi.json` 仍可直接读取。
- 分发的 `AGENTS.md` 是单一职责运行时指南，源为仓库 `.agents/AGENTS.md`（根 `AGENTS.md` 的运行时子集）；`/v1/agent/agents-md` 返回其内容，`/v1/agent/bundle` 将其置于 zip 根，安装器软链 `~/.agents/AGENTS.md` 与 `~/.agents/skills/AGENTS.md` 也指向已安装版本的 `.agents/AGENTS.md`。
- 控制面按 `--skills-dir` → `INFERBENCH_SKILLS_DIR` → 安装根 `.agents/skills` 顺序发现技能目录；离线安装器已包含 `.agents/skills`。若使用无技能目录的 pip 安装，请显式设置 `INFERBENCH_SKILLS_DIR`。
- 安全边界：远程访问走 HTTPS 反向代理或受信内网/VPN；`ssh-test` / `deploy-agent` 的 `ssh_password` 位于请求体且可省略（留空时使用控制机默认 SSH 密钥/agent 登录），明文 HTTP 仅限受信本机/内网；Token 与 SSH 密码不得进入聊天、URL 或日志。

## 本地 loopback 启动

```bash
export INFERBENCH_CLUSTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(24))')"
inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800

# 另一个终端（同一 Token）
inferbench serve-agent --node-id demo-node --vendor hygon \
  --control-url http://127.0.0.1:8800 --host-ip 127.0.0.1 --port 8810 \
  --work-dir ./var/agent --host 127.0.0.1

inferbench doctor
```

`inferbench doctor` 检查 Python 版本、核心依赖、env 文件与 Token 是否可读、外部工具链、控制面健康与协议版本；`--strict` 让 WARN 也返回非零。

## 生产部署（canonical 双架构统一 installer）

离线工具有两种形态：`--source-only` 用于开发测试与快速打包；默认的 `--self-contained` 会为每个架构准备便携 Python 运行时、核心依赖与便携外部压测客户端。构建通常需要网络来下载运行时与 wheel；目标机部署与运行不依赖宿主 Python / pip 或外网，默认使用包内的 Python 3.14 运行时与 `pydeps/`。

```bash
# 阶段 1：为两个架构构建完整、独立、自包含 Agent（Release 的 2 个 Agent 资产）
mkdir -p var/dist/agents var/dist/installers
inferbench build-kit --repo-root . --output-dir var/dist/agents --arch x86_64 --artifact-profile agent --external-tools portable
inferbench build-kit --repo-root . --output-dir var/dist/agents --arch aarch64 --artifact-profile agent --external-tools portable
X86_AGENT="$(find var/dist/agents -maxdepth 1 -name 'inferbench-agent-x86_64-*.tar.gz' -type f -print -quit)"
ARM_AGENT="$(find var/dist/agents -maxdepth 1 -name 'inferbench-agent-aarch64-*.tar.gz' -type f -print -quit)"

# 阶段 2：每架构 installer 原样内嵌另一架构完整 Agent（不解包重压）
inferbench build-kit --repo-root . --output-dir var/dist/installers --arch x86_64 --artifact-profile installer --external-tools portable --embedded-agent-archive "aarch64=$ARM_AGENT"
inferbench build-kit --repo-root . --output-dir var/dist/installers --arch aarch64 --artifact-profile installer --external-tools portable --embedded-agent-archive "x86_64=$X86_AGENT"
X86_INSTALLER="$(find var/dist/installers -maxdepth 1 -name 'inferbench-installer-x86_64-*.tar.gz' -type f -print -quit)"
ARM_INSTALLER="$(find var/dist/installers -maxdepth 1 -name 'inferbench-installer-aarch64-*.tar.gz' -type f -print -quit)"
bash .github/scripts/verify_cross_arch_agent_delivery.sh --installer "$X86_INSTALLER" --agent "$X86_AGENT" --agent "$ARM_AGENT"
bash .github/scripts/verify_cross_arch_agent_delivery.sh --installer "$ARM_INSTALLER" --agent "$X86_AGENT" --agent "$ARM_AGENT"
```

默认自包含（`--self-contained`）会准备便携 Python 运行时、核心依赖和便携外部压测客户端；构建通常需要网络下载运行时与 wheel，目标机部署与运行不依赖宿主 Python/pip 或外网。`--source-only` 仅用于开发测试，不能作为 Release 自包含安装包。

canonical Release 默认包含两架构 installer 各一、两架构完整 Agent 各一（共 4 个 Linux `.tar.gz`）、wheel、sdist 与 `SHA256SUMS`，共 7 资产；`BUILD_MACOS_RELEASE=true` 时额外包含 macOS 分析包（共 8 资产）。每个 installer 解压后通过 `deploy/install-inferbench.sh --kit-tar <archive>` 安装；完整独立 Agent 通过 `deploy/bootstrap-agent.sh --kit-tar <archive>` 安装。Control 的 canonical installer 安装时先校验完整 payload 和 `agent-packages/SHA256SUMS`，再释放内嵌另一架构完整独立 Agent（`embedded`，原始字节），并由本机完整 payload 现场导出本机架构完整 Agent 归档（`kit=inferbench-agent`、`role=agent`，版本号/日期与内嵌 `embedded` 包一致），将两架构完整包预置到 `INFERBENCH_AGENT_PACKAGES_DIR`；覆盖校验按目标版本精确检查，缺任一架构或仅有旧版本包会在安装阶段 fail-closed。因此安装任一架构 Control 后，`GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 应直接列出两个完整包，无需手工同目录铺包或上传。

`.run`、默认 legacy offline-kit 与 `--emit-role-archives` 仅是本地开发兼容能力，Release 流程不构建也不发布。`--emit-run` 只允许默认自包含模式；搭配 `--source-only` 或缺少自带运行时会直接失败。












### 单机开箱即用（控制面 + 执行面 + 全平台 Agent 种子）

默认 `--mode all` 会安装控制面和本机 Agent，自动生成或复用 token、启动两个服务、等待 Agent 注册并执行控制面就绪检查；同时预置 x86_64 与 aarch64 两个完整 Agent 种子供异构节点部署，任何一步失败都会返回非零：

```bash
tar -xzf inferbench-installer-x86_64-<version>-<date>.tar.gz
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz
inferbench doctor
```

安装器自动识别托管环境：正常 Linux 主机使用 systemd；容器、受限环境或没有运行中 systemd 的机器自动切换到纯进程托管（pid + 日志），无需额外参数。也可以用 `--service-manager auto|systemd|process|none` 显式选择。`inferbench-service <control|agent> start|stop|restart|status|logs` 在两种模式下提供一致的服务管理接口。

控制面单机部署：

```bash
tar -xzf inferbench-installer-x86_64-<version>-<date>.tar.gz
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz \
  --mode control --advertise-host <CONTROL_IP>
```

安装完成后可直接验证 Control 已自动预置全平台 Agent（此时无需任何上传）：

```bash
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=x86_64"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=aarch64"
# 两架构都应返回完整 Agent 包；若种子被删/损坏，应重跑 canonical installer 或替换完整独立 Agent
```

安装器解压到 `/opt/inferbench/releases/<timestamp>_<pid>`、原子切换 `current`、写入权限 `600` 的 `control.env` / `agent.env` 与 `640` 的 `/etc/inferbench/dsh-client.env`，启动后做 60s 版本健康检查；存量升级自动继承既有 `control.env` / `agent.env` / `*.manager` 配置（CLI 显式参数 > 既有配置 > 默认值），升级失败按 `BACKUP_COMPLETE` / `CURRENT_SWITCHED` 分阶段自动回滚旧 release、SQLite/配置快照与 unit/进程配置并重启旧服务（详见「存量原地升级与回滚」）。常用参数包括 `--install-root`、`--env-dir`、`--state-dir`、`--port`/`--control-port`、`--token`、`--token-file`、`--dsh-group`、`--python-bin`、`--force-restart-running`。

非 root 用户可使用完全自定义目录（状态、环境和日志默认落在安装根目录内）：

```bash
tar -xzf inferbench-installer-x86_64-<version>-<date>.tar.gz
bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz \
  --mode all --install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810
```

`--mode all` 只启动控制面所在主机的本机 Agent；每个远程算力节点仍须单独部署一次 Agent，但 Control 已自动预置 x86_64 与 aarch64 两个完整 Agent 包，可按目标架构直接 `deploy-agent --arch <x86_64|aarch64>`（无需手工上传）。也可以在控制机生成单行引导命令，到目标节点执行后按提示粘贴管理员 Token（不回显）：

```bash
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"control_url":"http://<control-host>:8800","kit_tar":"./inferbench-installer-x86_64-<version>-<date>.tar.gz","node_id":"<NODE_ID>","host_ip":"<NODE_IP>"}' \
  "$INFERBENCH_CONTROL_URL/v1/nodes/bootstrap-command"
```

也可以把完整独立 Agent 归档复制到目标节点后直接执行（同样会提示粘贴 Token）：

```bash
tar -xzf inferbench-agent-x86_64-<version>-<date>.tar.gz
sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-x86_64-<version>-<date>.tar.gz \
  --mode agent --control-url http://<control-host>:8800 \
  --token-stdin \
  --node-id <NODE_ID> --host-ip <NODE_IP>
```

`--mode agent` 会在 Agent 健康后继续轮询控制面 `/v1/nodes`，确认节点已注册为 `online` 才返回成功。`--token-stdin` 在终端里提示输入管理员 Token（`read -rsp` 不回显；非终端逐行读取），直接粘贴控制面 `/etc/inferbench/control.env`（`<env-dir>` 以实际安装为准）里的 `INFERBENCH_CLUSTER_TOKEN` 即可，**不用手工创建 token 文件**。自动化脚本仍可使用 `--token-stdin` 管道或 `--token-file <PATH>`（目标机上的 600 文件）；不要用 `--token` 把明文放进命令行历史或日志。token 仅允许 URL-safe 字符，并通过受限临时文件传给子安装器，不出现在子进程命令行或日志。目标机安装全程离线，不访问任何外网。

独立 Agent 安装与 `control` / `all` 一样会生成 `<env-dir>/dsh-client.env`（`0640`，含 `INFERBENCH_CONTROL_URL`、`INFERBENCH_SKILLS_DIR`、`INFERBENCH_ENV_FILE` 与个人 Token 提示，**不含管理员 Token**），节点本机可直接执行 `inferbench doctor` 或通过 HTTP `GET /v1/nodes` 查状态（需使用者自行设置 `INFERBENCH_TOKEN`）。需要使用非 root 用户组读取时追加 `--dsh-group <GROUP>`（`all`、`control` 与 `bootstrap-agent.sh` 均支持；`chgrp` 或写入失败会自动回滚）。

通过控制面 SSH 批量部署（`POST /v1/nodes/deploy-agent`）时，每个远程节点单独执行一次部署；跨节点必须显式传 `control_url: "http://<control-host>:8800"`（控制面本机的 `127.0.0.1` 不能被远端节点使用）。普通路径不传 `package_path`：Control 从 canonical installer 自动预置的两架构完整 Agent 中按目标架构选包，远程自动解出 `deploy/bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 安装；核对返回 `package_name=inferbench-agent-<target_arch>-*`、`installed=true`、`agent_verified=true`。仅在替换/轮换种子时通过 Web UI「上传安装包」或 `POST /v1/nodes/agent-packages/upload` 上传（<= 512 MiB，完整独立 Agent）。x86_64 Control→aarch64 Agent 与 aarch64 Control→x86_64 Agent 两个方向都必须通过真实容器验收，详见 `inferbench-fleet` / `inferbench-qa`。

## macOS ARM64 离线分析包

Apple Silicon macOS 工作站只做离线分析（`analyze` / `warehouse` / `publication export` / `evidence verify`）与本机 K8s 仿真宿主，**不运行原生 macOS 控制面**：真实 Control Plane 与 Node Agent 始终是 Linux 进程，在 Docker Desktop Kubernetes 中表现为 Linux arm64 容器。

GitHub Release 会附带在 `macos-15` ARM64 runner 上构建并冒烟验证的 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`：

```bash
mkdir -p "$HOME/inferbench-analysis"
tar -xzf inferbench-analysis-macos-arm64-<version>-<date>.tar.gz -C "$HOME/inferbench-analysis"
cd "$HOME/inferbench-analysis"
./bin/inferbench --version
./bin/inferbench analyze --archive handback_v2_<id>.tar.gz --output-dir out/report
./bin/inferbench warehouse migrate --db ./var/inferbench_warehouse.db
```

- **自包含**：包内 `runtime/` 为 macOS ARM64 的 Python 3.14 运行时，`pydeps/` 为 `pydantic` / `jinja2` 分析依赖，`bin/inferbench` 启动器自动设置 `PYTHONPATH` 并转发参数；目标机不需要宿主 Python、pip、外网或管理员权限。
- **仅分析面**：包含 `inferbench` 包、`deploy/k8s/` 仿真脚本、`docs/architecture/inference-optimization/specs/1221/` 规格、统一 500 题题库表与当前智力测试基线，以及 `inferbench-analysis` / `inferbench-qa` 两个 Skills；刻意不包含 `deploy/install-inferbench.sh`、Linux canonical installer/完整 Agent、systemd 模板或本地 `.run` 安装器，不写系统目录，也不注册 launchd/systemd 后台服务。
- **清单与校验**：`bundle_manifest.json` 记录 `schema=inferbench.analysis-bundle.v1`、`target=macos-arm64`、`platform=macos`、`arch=arm64`、`python_platform=aarch64-apple-darwin`、依赖列表与归档文件清单；构建后自动解包自检，Release 工作流再校验内容并跑通真实离线分析与证据仓摄入。
- **重新构建**（需要 `uv` 下载运行时与 wheel，产物可重复生成）：

  ```bash
  inferbench build-analysis-bundle --repo-root . --output-dir ./var/dist
  # 复用已有运行时 / 依赖目录（离线或缓存场景）
  inferbench build-analysis-bundle --repo-root . --output-dir ./dist \
    --runtime-dir /path/to/cpython-3.14.10-macos-aarch64-none --pydeps-dir ./pydeps
  ```

  CLI 输出 JSON：`target`、`archive`、`sha256`、`file_count`。构建器位于 `inferbench/adapters/packaging/macos_analysis_builder.py`（`MacOSAnalysisBundleBuilder`）。

在 macOS 上运行本地 K8s 仿真时，用包内运行时提供 `python3` 给脚本，且脚本会读取当前 kube context：

```bash
export PATH="$PWD/runtime/bin:$PATH"
kubectl config use-context docker-desktop
bash deploy/k8s/verify-k8s.sh
bash deploy/k8s/run-1221-ab-k8s.sh --quick
```

包内 `.dockerignore` 已排除 `runtime/`、`pydeps/` 与文档，避免仿真镜像构建时把运行时上传进 Docker 上下文。Docker Desktop Kubernetes 与首次拉取基础镜像所需的网络是前置条件；`run-1221-ab-k8s.sh` 需要宿主 `docker`、`kubectl` 与 `python3`。

`deploy/k8s/verify-installer-k8s.sh` 接收 canonical Release 发布的 `inferbench-installer-<arch>-<version>-<date>.tar.gz`（`INFERBENCH_INSTALLER_ARCHIVE=...`）；同目录存在 `SHA256SUMS` 时先核对安装包摘要，镜像构建时再核对完整 SHA-256。macOS 分析包内含该脚本但不含 Linux 安装包，需另备对应架构的 release 归档；本地兼容 `.run` 仍可用 `INFERBENCH_RUN_INSTALLER=...` 运行。

## 端口与网络

- Control Plane：`8800/tcp`（HTTP + SSE + Web UI + API）。
- Node Agent：`8810/tcp`（仅控制面与经许可的管理流量访问）。
- 目标推理端点：通常为各节点 `127.0.0.1:8000`（`local_agent`）或控制机可达的 URL（`remote`）。
- 共享 Token 通过 `X-Cluster-Token` 传输；建议只在内网 / 跳板 / VPN 中部署。需要跨不可信网络时，请在前面加 TLS 反向代理（InferBench 本身不终止 TLS）。

## 本地 Kubernetes 仿真

`deploy/k8s/` 提供 1 个 Control Plane + 8 个逻辑 Node Agent + Mock LLM 的单机 K8s 清单，用于在 Docker Desktop 上验证多容器通信、租约、重启恢复与端到端导出。

仿真镜像内置仅用于本机 K8s 的确定性 `hy-smi` / `npu-smi` 夹具（`/opt/inferbench/mock-tools/`），并通过 `INFERBENCH_HY_SMI_BIN` / `INFERBENCH_NPU_SMI_BIN` 注入各 Agent；真实 Collector 仍按 `--vendor` 调用并解析输出。6 个 Hygon 模拟节点报告 8 张 144 GiB DCU 与 XGMI 拓扑，2 个 Ascend 模拟节点报告 8 张 64 GiB NPU 与 HCCS 拓扑；这是无 GPU 环境下的健康遥测替身，不是实际硬件数据，也不会进入生产安装包。

Mock LLM 的流式 SSE `usage` 响应还可提供 `prompt_tokens_details.cached_tokens`：冷态唯一前缀返回 0，带共享前缀标记的 warm 请求返回确定性缓存命中，用于验证 loadgen 的冷/热 TTFT 证据链。
其 `/v1/models` 同时声明 `mock-model` 与仿真目标 `DeepSeek-V4-Flash`，使 `env_probe` 能校验请求的实际模型已在服务端加载；收到原生 `tools` 请求时通过流式 `delta.tool_calls` 返回完整 `read_file` 参数，供结构化工具调用门禁验证。

每个仿真 Agent Pod 还运行同镜像的 `local-model-mock` sidecar（端口 30000），使不具备全局拓扑发现归属的节点也能完成真实 `/v1/models` 探测；它不参与拓扑发现，全局唯一推理实例仍由 `NODE-0` 发现。

```bash
bash deploy/k8s/verify-k8s.sh
kubectl delete namespace inferbench-lab
```

该脚本会构建本地镜像、对当前 kubectl context 的 `inferbench-lab` namespace 做 apply/scale/exec，并写删 `verify_state.json`；不是单元测试，请在确认集群归属后运行。可用 `INFERBENCH_SKIP_BUILD=1` 复用上一镜像。

Apple Silicon macOS 工作站同样可以作为该仿真的宿主：解压 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz` 后按其 `ANALYSIS_QUICKSTART.md` 将 `runtime/bin` 加入 `PATH`，再运行上述脚本；控制面与 Agent 始终运行在 Docker Desktop 提供的 Linux arm64 容器内。

canonical Release 安装包也有一键 Kubernetes 验收，覆盖“独立 Control Pod + 独立 Agent Pod”和“默认 all-in-one Pod”两种拓扑：

```bash
INFERBENCH_INSTALLER_ARCHIVE=$PWD/release-assets/inferbench-installer-aarch64-<version>-<date>.tar.gz \
  bash deploy/k8s/verify-installer-k8s.sh
```

本地兼容 `.run` 仍可把 `INFERBENCH_INSTALLER_ARCHIVE` 换成 `INFERBENCH_RUN_INSTALLER=.../inferbench-installer-aarch64-<date>.run`。canonical 模式要求三个 Deployment 就绪、独立 Control 与 all-in-one 的 `doctor --strict` 6 项全部 `PASS`，并校验 Control 预置的两架构 Agent 种子：内嵌 opposite 包的文件名、大小与内嵌 SHA-256 一致，本机架构现场导出包的文件名版本号/日期与 installer 一致且 Pod 内哈希与 API 记录自洽；legacy `.run` 保留原有 `doctor` 四项断言。该脚本只创建并清理自己的唯一 namespace、Secret 与 Docker 镜像；Pod 内使用无 systemd 的进程托管模式，验证跨 Pod 注册、服务状态、Web UI、`doctor` 与 all-in-one 开箱即用流程。

## 升级与回滚

### 存量原地升级（v1.6.0+）

`v1.6.0` 起的存量安装支持一行零参数原地升级：安装器自动识别既有 `control.env` / `agent.env` / `*.manager` 元数据并继承端口、Token（含 `users.json`）、`advertise-host`（完整保留原 `http`/`https` scheme）、`state-dir`、`agent-packages-dir`、`node-id`、vendor、`work-dir` 与托管方式。CLI 未显式传入的参数不会用默认值覆盖 `.env`，管理员自定义的其他 `INFERBENCH_*` 键原样保留。

```bash
# 控制面 / All-in-One / 纯 Agent 统一入口存量升级（自动识别原 mode、端口、state-dir、协议、token 与托管方式）
tar -xzf inferbench-installer-x86_64-<version>-<date>.tar.gz deploy/install-inferbench.sh
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz

# 独立算力节点 Agent 手动存量升级（通常直接由控制面批量 OTA 完成）
tar -xzf inferbench-agent-aarch64-<version>-<date>.tar.gz deploy/bootstrap-agent.sh
sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-aarch64-<version>-<date>.tar.gz
```

控制面升级按五步执行：

1. **磁盘与在途门禁**：预检 `INSTALL_ROOT` 与 `STATE_DIR` 可用空间，并调用 `GET /v1/system/upgrade-readiness` 检查在途实验、活跃 Study（`active_studies`）、未完成 Study 回滚日志（`incomplete_study_rollbacks`）、升级批次、部署与导出。有在途工作或探测失败时默认拒绝升级（退出码 3）；如确认可中断，追加 `--force-restart-running`。
2. **武装回滚并停旧服**：置 `ROLLBACK_ARMED=1` 并停止旧控制面；脚本确认原始 PID 已退出（zombie 视为退出）且 systemd unit 不再 active，否则拒绝在可能仍写入的数据库上做快照。
3. **静态快照**：先停服再以 `0700` 权限、`umask 077` 将 `inferbench.db`、`telemetry.db`（`sqlite3.Connection.backup()`）、`users.json`、`control.env`、`dsh-client.env`、unit、`bin/*`、`run/*` 与存在的 `agent.env` 备份到 `<state-dir>/backups/pre-upgrade-<old_version>-<ts>/`，并校验清单后进入下一步。
4. **原子切换与启动**：切 `current` 软链并启动新控制面。
5. **60s 版本看门狗**：校验 `/v1/health` 返回 HTTP 200、`status == "ok"` 且 `version` 等于目标 `inferbench_version`；通过后清除回滚武装并写入/延迟写入 Agent 种子库；旧 release 清理始终保护 `current` 与上一版本。

任一环节失败按阶段自动回滚：未完成备份时仅 `systemctl reset-failed` 并重启旧服；已备份时恢复 SQLite 与全部配置快照、清理 `-wal`/`-shm`、切回旧 `current`、`systemctl reset-failed` 后重启旧服务，避免 `start-limit-hit` 死锁。升级成功的控制面会自动查询 `/v1/nodes/upgrade-plan` 并在终端打印可升级节点汇总与批量 OTA 命令提示。

All-in-One（默认 `--mode all`）下，控制面与本机 Agent 共享 `${INSTALL_ROOT}/current`，升级通过 `<state-dir>/backups/` 的 `0600` handoff 文件协同：控制面以 `--defer-finalize` 暂缓种子库写入与轮转，本机 Agent 以 `bootstrap-agent.sh --co-located-with-control` 复用已切换的 `current` 且不触发独立回滚或 release 清理，本机 Agent 验收通过后 `--finalize-handoff` 才落种子与清理；任一失败或中断由统一入口 `--rollback-handoff` 恢复旧控制面、旧 Agent 与配置快照。

- `--force-restart-running` 仅用于已确认可中断在途业务时绕过升级就绪门禁；默认 fail-closed。
- Node Agent 重装/升级保留原节点身份（`node_id`）与工作目录；`agent.env` 持久化 `INFERBENCH_INSTALL_ROOT`、`INFERBENCH_ENV_DIR`、`INFERBENCH_SERVICE_MANAGER`。本机健康探测固定使用明文 `http://127.0.0.1:<agent_port>/v1/health`，与远端 `control_url` 的 `http`/`https` 协议解耦。
- Control Plane 的 SQLite 状态位于 `--state-dir`，升级不覆盖；启动时会收敛遗留的孤儿 job、导出与升级批次中间态。schema 迁移在包内 `inferbench/adapters/storage/migrations/`，随 release 生效。

### Agent 批量 OTA（免 SSH 原生单通道，v1.6.0+）

已安装并在线纳管的 `v1.6.0+` Node Agent 原生内置受限白名单自升级端点（`POST /v1/self-upgrade`、`GET /v1/self-upgrade/status`），管理员无需逐台 SSH 即可批量更新。先查看版本漂移计划，再发起金丝雀批次：

```bash
# 1) 只读：全集群版本漂移、目标包摘要与节点分类（eligible / up_to_date / ahead / co_located / offline / blocked）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-plan"

# 2) 发起批次：先升 1 台金丝雀 → 受控并发滚动（默认 2）→ 跳过忙节点，遇错暂停
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Idempotency-Key: ota-$(date +%s)" -H "Content-Type: application/json" \
  -d '{"all_outdated":true,"canary_first":true,"max_concurrency":2}' \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts"

# 3) 查询与轮询批次（单次建议 <= 95s，遵守防黑洞限制）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/upg_<id>"

# 4) 批次干预（pause / resume / retry-failed / cancel）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/upg_<id>/pause"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/upg_<id>/resume"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/upg_<id>/retry-failed"
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/upg_<id>/cancel"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts?limit=20"
```

- **两阶段确认**：先展示 `upgrade-plan` 汇总与批次参数（`--canary-first`、`--max-concurrency 1..8`、`--busy-policy skip|drain_wait`、`--drain-timeout-sec`、`--failure-threshold`、`--allow-downgrade`），经人工确认后才创建批次（管理员 Token + `X-Actor` + `Idempotency-Key`）。Web UI 在「节点管理」顶部展示版本漂移横幅与「一键批量更新 Agent」两阶段弹窗（无任何 SSH 凭据输入框）。
- **批次语义**：金丝雀节点 `succeeded` 后放开并发批次；`skipped` 自动顺延下一台；`failed`/`rolled_back` 立即 `paused`（`canary_failed`）。`failure_threshold` 仅统计 `failed`+`rolled_back` 且只对 `running` 生效；`drain_timeout_sec` 超时转 `skipped` 不计入熔断；`cancel` 进入 `cancelling`，在途任务收敛后转 `cancelled`；`retry-failed` 轮换生成新 `upgrade_id` 并递增 `attempt_count`。
- **租约与排空**：`skip` 直接跳过持有活跃租约或运行中压测的节点；`drain_wait` 通过 CAS 给节点置排空态（新规划/确认返回 `409 NodeDrainingError`），等待活跃租约释放后继续；终端态必释放排空锁，心跳不会覆盖 `draining_rollout_id`。无强抢租约开关。
- **离线与同宿边界**：同宿控制面节点（`is_control_host`/`co_located`）随控制面安装原子升级，不纳入独立 OTA（标记 `co_located`，Agent 返回 `409 CO_LOCATED_CONTROL_HOST`）；离线节点标记 `offline`，上线后重试或复用既有单机 `deploy-agent` / 自举 SSH 入口；目标架构缺少匹配 canonical 完整 Agent 包时标记 `blocked`。
- **完整性与重启收敛**：Agent 仅从自身配置的 `control_url` 下载，禁重定向、支持 `Range` 续传，整包 SHA-256 与 `kit_manifest.json`（架构、角色、`self_contained`、版本、协议兼容）校验齐备后才由独立于被升级进程的升级器（`systemd-run` 或 `start_new_session`）执行 60s 版本看门狗与失败回滚；下载/安装中重启由 `state.json` 与 `.upgrade.lock` 收敛为可解释终态。控制面重启后 `reconcile_orphaned_upgrade_rollouts()` 收敛全部中间态。
- 本地 CLI 检测到远端 `/v1/health.version` 与本地版本不一致时，会在 `stderr` 输出一行非阻断升级提示，不影响 `stdout` 的 JSON 结果。

## 参考

- [架构文档](architecture.md)
- [deploy/EGM.md](../deploy/EGM.md) — 部署资产接口与不变量
- [inferbench/EGM.md](../inferbench/EGM.md) — 包级契约
