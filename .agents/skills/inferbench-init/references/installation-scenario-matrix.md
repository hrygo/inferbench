# 安装场景矩阵：环境 × 安装包 × 角色 × 初始化与验收

本文件是 InferBench 所有官方发行物的安装与初始化决策矩阵。先按「目标环境 → 可用安装包 → 进程角色 → 托管方式」判定，再进入对应命令模板；任何路径都必须以「验收命令通过」而不是「脚本退出码 0」作为闭环终点。

## 1. 官方发行物清单（GitHub Release 资产）

| 产物 | 平台 / 架构 | 形态与携带内容 | 用途 | 初始化入口 |
|---|---|---|---|---|
| `inferbench-<version>.tar.gz`（sdist） | 任意 Python >=3.12 | 源码包；**不携带**自带 Python 运行时、便携工具链或 `.agents/skills/` 目录 | 二次构建、审计、从源码安装 wheel | `python -m pip install ./inferbench-<version>.tar.gz`（气隙环境需预置 setuptools 构建后端，或改用 wheel） |
| `inferbench-<version>-py3-none-any.whl`（wheel） | 任意 Python >=3.12 | 纯 Python 包；extras：`control` / `agent` / `analysis` / `dev`；不含自带运行时、工具链与完整 Skills 目录 | Python 集成、CI、自定义容器镜像 | `python -m pip install "./inferbench-<version>-py3-none-any.whl[dev]"`（按需替换 extra） |
| `inferbench-offline-kit-x86_64-<date>.tar.gz` | Linux `x86_64` | 全功能自包含：便携 Python、`pydeps/`、外部工具链、全部 10 个 Skills、`deploy/`、完整离线分析与证据仓 | 气隙主机全功能安装、手工铺包、被 SSH 部署上传 | 解出 `deploy/` 后执行 `install-inferbench.sh --kit-tar ... --mode ...` |
| `inferbench-offline-kit-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上 | 同上（ARM64 服务器/容器） | 同上 |
| `inferbench-installer-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含主安装归档：内嵌同一份离线 kit 与统一安装器 `install-inferbench.sh` | **Linux 首选主安装归档** | `tar -xzf ...` → `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<date>.tar.gz [--mode all|control|agent]` |
| `inferbench-installer-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上 | 同上 | 同上 |
| `inferbench-control-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含控制面单角色归档：内嵌 `install-control.sh`，仅控制面 | 控制面单角色安装 | `tar -xzf ...` → `sudo bash deploy/install-control.sh --kit-tar ./inferbench-control-x86_64-<date>.tar.gz --advertise-host <CONTROL_IP>` |
| `inferbench-control-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上 | 同上 | 同上 |
| `inferbench-agent-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含 Agent 单角色归档：内嵌 `bootstrap-agent.sh`，仅节点代理 | 独立节点安装、`agent-packages` 上传 | `tar -xzf ...` → `sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-x86_64-<date>.tar.gz --mode agent --control-url <URL> --token-file <FILE> --node-id <ID> --host-ip <IP>` |
| `inferbench-agent-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上 | 同上 | 同上 |
| `inferbench-analysis-macos-arm64-<date>.tar.gz` | macOS `arm64`（Apple Silicon） | 便携 Python 3.14、`pydantic`/`jinja2`、`bin/inferbench`、`inferbench-analysis` + `inferbench-qa` 两个 Skills、`deploy/k8s/` | **仅**离线分析、证据仓与 Docker Desktop 本机 K8s 仿真宿主 | 解压到用户目录 → `./bin/inferbench --version` |
| `SHA256SUMS` | 全平台 | 全部 Release 资产 SHA-256 清单 | 下载后完整性校验 | `sha256sum --check SHA256SUMS`（macOS 用 `shasum -a 256 -c SHA256SUMS`） |

> 控制面 `agent-packages` / `upload-agent-package` / `deploy-agent` 接受角色 `.tar.gz` 归档（本地兼容 `.run` 亦可），文件名含 `inferbench` 且大小 <= 512 MiB；`control` 单角色包会被自动发现逻辑排除。installer 主归档与 offline kit 也可以作为节点安装包上传；`deploy-agent` 对 tar.gz 归档自动解出 `deploy/bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 安装，本地 `.run` 则显式追加 `--mode agent`。
>
> **控制面不是“一次安装覆盖所有节点”**：`--mode all` 只安装控制面所在主机的本机 Agent；每个远程算力节点必须按架构单独上传并安装一次 Agent，逐个节点验收为 `online`。
>
> 混合架构集群可把两个架构的 `inferbench-installer-*.tar.gz` 放在同一目录：按控制面架构解压该归档并执行 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-*.tar.gz --mode ...`，控制面会自动把当前主归档和同目录每架构最新的角色归档登记到 `<install-root>/kits`（并写入 `control.env` 的 `INFERBENCH_AGENT_PACKAGES_DIR`），随后直接 SSH 部署即可；仍缺目标架构包时，Web UI 与 API 报错会列出已检测到的架构并提示上传 `inferbench-installer-<arch>-*.tar.gz`。

## 2. 场景决策矩阵（Linux 安装与纳管）

| # | 用户场景 | 环境 / 架构 | 首选安装包 | 角色 | 初始化入口 | 验收命令 | 边界 / 失败处理 |
|---|---|---|---|---|---|---|---|
| 1 | 单机开箱即用（推荐） | Linux 裸机 / VM，root，systemd | `inferbench-installer-<arch>-<date>.tar.gz` | `all`（控制面 + 本机 Agent） | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<date>.tar.gz --mode all --advertise-host <CONTROL_IP>` | `inferbench doctor --strict`（6/6 PASS）→ `inferbench api health` → `inferbench api nodes` | 仅覆盖本机 Agent；每个远程算力节点仍需单独安装 Agent；60s 内注册/健康失败自动回滚并返回非零；升级用同一 `--install-root` 重跑 |
| 2 | 仅控制面 | Linux 裸机 / VM，root | 主安装归档 | `control` | 解压 installer 归档后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<date>.tar.gz --mode control --advertise-host <CONTROL_IP>` | `inferbench doctor --strict` → `inferbench api health` | 控制面单角色：解压 `inferbench-control-<arch>-<date>.tar.gz` 后 `sudo bash deploy/install-control.sh --kit-tar ./inferbench-control-<arch>-<date>.tar.gz --advertise-host <CONTROL_IP>`；不安装本机 Agent |
| 3 | 算力节点手工加入 | Linux，root 或自定义目录 | 主安装归档 | `agent` | 解压 installer 归档后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<date>.tar.gz --mode agent --control-url http://<CONTROL_IP>:8800 --token-file <FILE> --node-id <ID> --host-ip <IP>` | 安装器已轮询 `/v1/nodes`；节点本机 `inferbench doctor --strict` 与 `inferbench-service agent status`；控制面 `inferbench api nodes` 中 `status == "online"` | Token 文件权限 `600`，禁止明文 `--token` 进历史；单角色：解压 `inferbench-agent-<arch>-<date>.tar.gz` 后 `sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-<arch>-<date>.tar.gz --mode agent ...` |
| 4 | 无 SSH 直连的单行自举 | Linux 节点 | 主 `.tar.gz` 归档或 offline kit | `agent` | 控制面生成：`inferbench api bootstrap --target-control-url http://<CONTROL_IP>:8800 --kit-tar <包> --node-id <ID> --host-ip <IP>`；在目标机执行返回命令 | 返回命令安装后等待 `online`；再以 `inferbench api nodes` 核验 | 控制面不直接连目标机；Token 仍以 `--token-file` 传入（权限 `600`） |
| 5 | 批量纳管（SSH，root 自动安装） | Linux 算力节点 | `inferbench-agent-<arch>-<date>.tar.gz` 或 `inferbench-installer-<arch>-<date>.tar.gz`（也可上传 offline kit `.tar.gz`） | `agent` | `inferbench api upload-agent-package --file <包>` → `inferbench api ssh-test ...` → `inferbench api deploy-agent --node-id <ID> --host-ip <IP> --ssh-user root --arch <arch> --vendor <hygon|ascend> --target-control-url http://<CONTROL_REACHABLE_IP>:8800 [--ssh-password-file <600文件>] --wait --max-wait 90` | `inferbench api deploy-status --deploy-id <id>` 核验 `installed=true` 与 `agent_verified=true` → `inferbench api nodes` → 节点本机 `inferbench doctor --strict` | 每个节点重复执行一次；不传 `--target-control-url` 时可能把控制面本地 `127.0.0.1` 写给远端 Agent；tar.gz 归档自动解出 bootstrap-agent 并带 `--kit-tar <archive> --mode agent`；密码可省略（留空使用控制机 SSH 密钥/agent）；提供密码时只经 `INFERBENCH_SSH_PASSWORD` / `--ssh-password-file` / stdin；轮询硬上限 95s/回合 |
| 6 | 批量纳管（SSH，非 root） | Linux 算力节点 | 同上 | `agent` | 同 #5，`--ssh-user <non-root>`（或 `--no-auto-install`） | 返回 `manual_install_command`；在目标机以具备权限的用户执行后复查 `inferbench api nodes` | 非 root 只推送不自动安装；手工命令携带 `--allow-non-root` 与自定义 `--install-root` 时按目标机权限调整 |
| 7 | 容器 / 无 systemd 主机 | Linux 容器（Docker/Podman）或 K8s Pod | 角色 `.tar.gz` 或 offline kit | `all` / `control` / `agent` | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar <archive> --mode <角色> --service-manager process ...` | `inferbench-service control status` / `agent status` → `inferbench doctor`（最小镜像允许 `external_toolchains=WARN`） | `auto` 在无 `/run/systemd/system` 时自动选 `process`；显式 `--service-manager systemd` 在不可用时必须失败并改用 `process` |
| 8 | 静态铺包 / 镜像构建期预装 | Linux 镜像构建阶段 | 角色 `.tar.gz` 或 offline kit | 任意 | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar <archive> --mode <角色> --service-manager none` | 检查 `current` 软链、`current/.agents/skills/`、`dsh-client.env`（`640`）、`control.env`/`agent.env`（`600`） | 不启动服务、不写 manager 元数据；**不能用 `inferbench-service` 管理 `none` 模式**，运行时用 `inferbench serve-control` / `serve-agent` 或自定义入口启动 |
| 9 | 非 root / 自定义根目录 | Linux，普通用户 | 角色 `.tar.gz` 或 offline kit | `all` / `control` / `agent` | 解压后 `bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<date>.tar.gz --mode all --install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810` | `"$HOME/inferbench/bin/inferbench" doctor --strict`（状态/环境/日志均在安装根内） | 非 root 必须使用可写 `--install-root`；直接调用角色脚本时需显式 `--allow-non-root`；禁止写 `/opt/inferbench`、`/etc/inferbench`、`/var/lib/inferbench` |
| 10 | 气隙 tar.gz 手工安装 | Linux `x86_64` / `aarch64`，无网 | `inferbench-offline-kit-<arch>-<date>.tar.gz` | `all` / `control` / `agent` | `tar -xzf inferbench-offline-kit-<arch>-<date>.tar.gz deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh` → `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-offline-kit-<arch>-<date>.tar.gz --mode all` | 同 #1（`doctor --strict` 6/6） | 目标机不需要宿主 Python / pip / curl / 外网；`--source-only` 产出的 kit 不用于 Release；本地 `--emit-run` 在 source-only 上 fail-closed |
| 11 | 自定义隔离组读取客户端环境 | Linux 多用户主机 | 任意角色 `.tar.gz` / kit | 任意 | 追加 `--dsh-group <GROUP>` | `ls -l <env-dir>/dsh-client.env` 应为 `640` 且组为 `<GROUP>`；组内用户执行 `inferbench doctor --strict` | `control` / `all` / 独立 `agent` 三条安装路径都会生成 `dsh-client.env`；`chgrp` 失败会触发回滚 |

## 3. 场景决策矩阵（开发、Python 集成、macOS 与 K8s）

| # | 用户场景 | 环境 / 架构 | 安装包 | 角色 | 初始化入口 | 验收命令 | 边界 / 失败处理 |
|---|---|---|---|---|---|---|---|
| 12 | 本地开发与 Loopback 调试 | macOS / Linux / WSL2，Python >=3.12 | 源码 checkout + `pip install -e ".[dev]"` | 本机 `serve-control` + `serve-agent` | 见 `SKILL.md` 路径 D；按需只装 `.[control]` / `.[agent]` / `.[analysis]` | `ruff check .` → `pytest -q` → `inferbench doctor`（本地未配工具链时可接受 WARN） | 不写系统目录、不注册 systemd/launchd；真实 Token 只放本地 `.env`（`600`）或进程环境 |
| 13 | Python 集成 / CI / 自定义镜像 | 任意 Python >=3.12（含 macOS/Linux/Windows） | `inferbench-<version>-py3-none-any.whl` 或 sdist | 库 / CLI（由调用方托管） | `python -m pip install "./inferbench-<version>-py3-none-any.whl[control]"` 等；配置 `dsh-client.env` 或 `INFERBENCH_ENV_FILE` | `inferbench --version` → `python -c "import inferbench"` → `inferbench doctor`（无 Skills/工具链时 `skills_and_contract` / `external_toolchains` 为 WARN，非 strict） | **不是气隙全功能包**：不含自带运行时、便携工具链、systemd 单元和 10 个 Skills；需要 6/6 就绪时用角色 `.tar.gz` / offline kit，或显式设置 `INFERBENCH_SKILLS_DIR` 与工具链 |
| 14 | 安装器跨 Pod 验收 | 本地 K8s（Docker Desktop 等） | 本地构建的 `inferbench-installer-<arch>-<date>.run`（可选兼容验证） | 独立 control + agent Pod 与 all-in-one Pod | `INFERBENCH_RUN_INSTALLER=$PWD/<installer>.run bash deploy/k8s/verify-installer-k8s.sh` | 脚本内断言 3 个 Deployment 就绪、节点 `online`、`doctor` 四项 PASS、Web UI 200 | 只使用 `process` 托管；**会操作当前 kube context**，运行前必须确认集群归属；脚本自建并清理唯一 namespace/镜像 |
| 15 | 业务闭环 K8s 仿真 | 本地 K8s（Docker Desktop） | macOS 分析包或源码仓库中的 `deploy/k8s/` | 1 Control + 8 Agent + Mock LLM | `bash deploy/k8s/verify-k8s.sh`；三向对照 `bash deploy/k8s/run-1221-ab-k8s.sh --quick` | 脚本断言业务阶段与拓扑；结束后 `kubectl delete namespace inferbench-lab` | 仿真清单不是生产 Helm Chart；`verify-installer-k8s.sh` 需要 Linux 本地构建的 `.run`，macOS 分析包不附带该安装器 |
| 16 | Apple Silicon 离线分析工作站 | macOS `arm64`（Apple Silicon） | `inferbench-analysis-macos-arm64-<date>.tar.gz` | 仅离线分析 / 证据仓（无原生控制面） | 解压到用户目录 → `./bin/inferbench --version` → `./bin/inferbench analyze ...` / `warehouse migrate` | `./bin/inferbench --version`、`analyze` 与 `warehouse migrate/ingest/inspect` 冒烟通过 | 不提供 Control Plane / Agent、Linux 角色归档、systemd / launchd；**不要对此包执行 `doctor --strict` 6/6 门禁**；包内只有 `inferbench-analysis` + `inferbench-qa` |
| 17 | macOS 本机 K8s 仿真宿主 | macOS `arm64` + Docker Desktop | 同 #16 的 macOS 分析包 | Linux 容器内 Control + Agent | `export PATH="$PWD/runtime/bin:$PATH"` → 确认 `kubectl config current-context` → `bash deploy/k8s/verify-k8s.sh` | 同 #15；控制面与 Agent 始终是 Linux `arm64` 容器 | 需要 Docker Desktop Kubernetes 与首次拉取基础镜像的网络；不写系统目录、不注册 launchd |
| 18 | 升级（保留状态） | Linux，已有 install root | 新版本角色 `.tar.gz` / offline kit，与旧版同 `--install-root` | 对应角色 | 重跑同一安装命令（`--mode all|control|agent`） | 安装器 60s 健康检查 + 注册校验；随后 `inferbench doctor --strict` | 解压到 `releases/<timestamp>_<pid>` 并原子切换 `current`；SQLite `--state-dir` 与 Agent `--work-dir` 不覆盖；旧 release 默认保留 `--keep-releases 3` |
| 19 | 失败自动回滚 / 手工诊断 | Linux，升级失败 | 同上 | 对应角色 | 自动：健康检查失败回滚 release、`control.env`/`agent.env`、`dsh-client.env`、unit / manager 元数据并重启旧服务；手工：`inferbench-service <control|agent> status` / `logs 100` | 回滚后旧服务 `status` 正常、`inferbench api health` 恢复 | 不要手工编辑 `state_dir/inferbench.db`；升级前用 `inferbench api health` 记录基线 |
| 20 | 混合架构集群（如 Hygon x86_64 控制面 + Ascend aarch64 节点） | Linux 混合架构 | 控制面：本机架构 `inferbench-installer-<arch>-<date>.tar.gz`；节点：目标架构 `inferbench-installer-<arch>-<date>.tar.gz` 或 `inferbench-agent-<arch>-<date>.tar.gz` / offline kit | `control` + `agent` | 两架构角色归档与 offline kit 放同一目录 → 按控制面架构解压并执行 `deploy/install-inferbench.sh --kit-tar <archive>`（自动登记到 `<install-root>/kits`，缺包按 Web UI 提示「上传安装包」）→ 对每个节点执行 `inferbench api deploy-agent --arch <目标架构> --target-control-url http://<CONTROL_REACHABLE_IP>:8800 ...`（或目标机手工 `--mode agent`） | `inferbench api agent-packages --arch <arch>` 将匹配架构包排在首位；`inferbench api nodes` 中控制面本机 Agent 与所有远程节点均 `online` 且 `protocol_version` 一致 | 每个远程节点单独安装；`deploy-agent` 只解析与目标架构匹配（或架构未知）的包，显式 `package_path` 架构不一致会被拒绝；控制面与 Agent 通过 HTTP/JSON 通信，协议不依赖宿主 CPU 架构 |

## 4. 统一初始化检查单

1. **确认产物与架构**：`uname -s` / `uname -m`；`arm64` 对应 Release 的 `aarch64`；确认下载的是 `inferbench-installer-<arch>-*.tar.gz` 主归档（或按角色选择 control/agent 归档）。
2. **校验完整性**：`sha256sum --check SHA256SUMS`（macOS：`shasum -a 256 -c SHA256SUMS`）；`tar -tzf <archive> >/dev/null` 确认归档可读。
3. **确认权限与路径**：root 默认使用 `/opt/inferbench`、`/etc/inferbench`、`/var/lib/inferbench*`；非 root 使用可写 `--install-root` 并避免占用 `/opt/inferbench`。
4. **确认端口**：`--control-port` 默认 `8800`、`--agent-port` 默认 `8810`；`--mode all` 两个端口必须不同；已有同安装根服务允许原地升级。
5. **准备 Token**：控制面未传 token 时自动生成；独立 Agent 必须提供 `--control-url` 与 `--token-file`（权限 `600`）或 `INFERBENCH_INSTALL_TOKEN`（`--token` 仅兼容保留，避免明文进历史）。
6. **选择托管方式**：`auto`（默认；有运行中 systemd 且 root 时选 systemd，否则 process）/ `systemd` / `process` / `none`。
7. **安装后验收**：Linux 完整安装跑 `inferbench doctor --strict`（6/6 PASS）+ `inferbench api health` + `inferbench api nodes`；非完整形态按第 3 节对应验收命令执行。

## 5. `dsh-client.env` 契约

- **生成方**：`install-control.sh`（`control`）、`install-inferbench.sh`（`all` 中的控制面 + Agent 子安装器）与 `bootstrap-agent.sh`（独立 `agent`）都会写入 `<env-dir>/dsh-client.env`。
- **权限**：`0640`；可选 `--dsh-group <GROUP>` 执行 `chgrp` 授权读取组；`chgrp` 或写入失败会回滚环境文件。
- **字段**：

  ```dotenv
  PATH=<install-root>/bin:${PATH}
  INFERBENCH_BIN=<install-root>/bin/inferbench
  INFERBENCH_CONTROL_URL=http://<control-host>:<control-port>
  # Personal token: set INFERBENCH_TOKEN=<your-token> in your own shell or user env file.
  INFERBENCH_SKILLS_DIR=<install-root>/current/.agents/skills
  INFERBENCH_ENV_FILE=<env-dir>/dsh-client.env
  ```

- **加载优先级**：显式 `--token-file` / `--cluster-token`（兼容）→ 进程环境变量 → env 文件（`INFERBENCH_ENV_FILE` 或 `/etc/inferbench/dsh-client.env`）。共享 `dsh-client.env` 只自动加载个人 `INFERBENCH_TOKEN`；管理员 `INFERBENCH_CLUSTER_TOKEN` 仅从进程环境读取，绝不分发给普通用户。
- **手工路径（wheel / 源码）**：没有安装器生成时，自建权限 `600` 的文件并导出 `INFERBENCH_ENV_FILE`；wheel 环境需显式设置 `INFERBENCH_SKILLS_DIR` 指向源码仓库 `.agents/skills`，否则 `skills_and_contract` 为 WARN。

## 6. 升级、回滚与清理边界

- **升级**：同一 `--install-root` 重跑新版安装命令；安装器先备份旧 release / 环境文件 / unit / wrapper / manager 元数据，健康检查失败自动恢复；SQLite 状态与 Agent 工作目录保持不变。
- **回滚**：自动回滚覆盖 `current`、`control.env`/`agent.env`、`dsh-client.env`、systemd unit、`bin/` wrapper 与旧托管方式；回滚后以 `inferbench-service` 状态与 `inferbench api health` 复核。
- **清理安装产物（需人工确认）**：`inferbench-service control stop` / `agent stop` → 若曾启用 systemd：`systemctl disable --now inferbench-control.service inferbench-agent.service` → 删除 `<install-root>` 与 `<env-dir>`（确认其中无保留数据）；`/var/lib/inferbench` 等状态目录是独有数据，未经确认不得删除。
- **K8s 仿真清理**：`verify-k8s.sh` 使用 `inferbench-lab` namespace，结束按脚本提示 `kubectl delete namespace inferbench-lab`；`verify-installer-k8s.sh` 自行清理唯一 namespace 与镜像。
- **明确不支持**：原生 macOS Control Plane / Agent / systemd / launchd；Windows 原生宿主（可用 WSL2 Linux 或仅装 wheel 做 Python 集成）；`x86_64` / `aarch64` 之外的 CPU 架构；`--source-only` 作为 Release 资产或气隙自包含发行物；无内置运行时却要求气隙全功能运行。
