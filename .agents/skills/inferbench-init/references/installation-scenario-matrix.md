# 安装场景矩阵：环境 × 官方安装包 × 角色 × 初始化与验收

本文件是 InferBench 所有官方发行物的安装与初始化决策矩阵。先按「目标环境 → 可用安装包 → 进程角色 → 托管方式」判定，再进入对应命令模板；任何路径都必须以「验收命令通过」而不是「脚本退出码 0」作为闭环终点。

## 1. 官方发行物清单（GitHub Release 资产）

| 产物 | 平台 / 架构 | 形态与携带内容 | 用途 | 初始化入口 |
|---|---|---|---|---|
| `inferbench-<version>.tar.gz`（sdist） | 任意 Python >=3.12 | 源码包；**不携带**自带 Python 运行时、便携工具链或 `.agents/skills/` 目录 | 二次构建、审计、从源码安装 wheel | `python -m pip install ./inferbench-<version>.tar.gz`（气隙环境需预置 setuptools 构建后端，或改用 wheel） |
| `inferbench-<version>-py3-none-any.whl`（wheel） | 任意 Python >=3.12 | 纯 Python 包；extras：`control` / `agent` / `analysis` / `dev`；不含自带运行时、工具链与完整 Skills 目录 | Python 集成、CI、自定义容器镜像 | `python -m pip install "./inferbench-<version>-py3-none-any.whl[dev]"`（按需替换 extra） |
| `inferbench-installer-x86_64-<version>-<date>.tar.gz` | Linux `x86_64` | canonical 统一安装包：完整 P1 运行时、`pydeps/`、外部工具链、11 Skills、运行时 `.agents/AGENTS.md`（根 `AGENTS.md` 子集）、`deploy/`、离线分析与证据仓；`agent-packages/aarch64/` 内嵌另一架构的**完整独立 Agent 原始字节**及 `SHA256SUMS`；安装时由本机完整 payload 现场导出 x86_64 完整 Agent 归档（版本号/日期与内嵌包一致） | **Linux x86_64 生产入口**（Control/本机 Agent），安装即自动预置 x86_64 + aarch64 完整 Agent | `tar -xzf ...` → `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz [--mode all\|control\|agent]` |
| `inferbench-installer-aarch64-<version>-<date>.tar.gz` | Linux `aarch64` | 同上；内嵌 `agent-packages/x86_64/` 完整独立 Agent 原始字节及 `SHA256SUMS`；安装时现场导出 aarch64 完整 Agent 归档（版本号/日期与内嵌包一致） | **Linux aarch64 生产入口**（Control/本机 Agent），安装即自动预置两架构完整 Agent | 同上，使用 `aarch64` 文件名 |
| `inferbench-agent-x86_64-<version>-<date>.tar.gz` | Linux `x86_64` | canonical 完整、独立自包含节点 Agent：完整运行时、依赖、工具链、11 Skills、运行时 `.agents/AGENTS.md`（根 `AGENTS.md` 子集）、离线分析与证据仓、`bootstrap-agent.sh`；与 aarch64 installer 内嵌的 x86_64 副本逐字节一致（Control 安装时现场导出的本机架构包内容等价、版本号/日期相同，但为现场重新封装） | 目标机手工接入、Control 种子包、替换已有种子 | `tar -xzf ...` → `sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-x86_64-<version>-<date>.tar.gz --mode agent --control-url <URL> --token-file <FILE> --node-id <ID> --host-ip <IP>` |
| `inferbench-agent-aarch64-<version>-<date>.tar.gz` | Linux `aarch64` | 同上 | 目标机手工接入、Control 种子包、替换已有种子 | 同上，使用 `aarch64` 文件名 |
| `inferbench-agent-skills-<version>.zip` | 全平台 | 纯文本 HTTP-first Skills 包：全部 11 个 Skills、运行时 `.agents/AGENTS.md`、`tool_contract.json` 与 `manifest.json`（不含 `.whl` 或任何二进制） | 零 CLI 远程 Agent 接入（Claude Code / Codex / Cursor / 脚本） | 解压至 `.agents/skills` 并移出 `AGENTS.md` 至工作目录根 |
| `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz` | macOS `arm64`（Apple Silicon） | 便携 Python 3.14、`pydantic`/`jinja2`、`bin/inferbench`、`inferbench-analysis`/`inferbench-loadgen`/`inferbench-observability`/`inferbench-qa`/`inferbench-topology` 5 个 Skills、运行时 `.agents/AGENTS.md`、`deploy/k8s/` | **仅**离线分析、证据仓与 Docker Desktop 本机 K8s 仿真宿主 | 解压到用户目录 → `./bin/inferbench --version` |
| `SHA256SUMS` | 全平台 | 全部 Release 资产的 SHA-256 清单 | 下载后完整性校验 | `sha256sum --check SHA256SUMS`（macOS 用 `shasum -a 256 -c SHA256SUMS`） |

> canonical Release 的 Linux 发行资产恰为 4 个：两个 CPU 架构各一个统一 `inferbench-installer` 与一个完整独立 `inferbench-agent`。每个 installer 的 `kit_manifest.json` `agent_packages` 列出本机 `self` 与内嵌另一架构 `embedded` 两个完整包；`agent-packages/SHA256SUMS` 与独立发布 Agent 的 SHA-256 及字节完全一致。为控制安装包体积，installer 只内嵌另一架构原始 Agent 字节；本机架构 Agent 归档由安装器在安装时从完整 payload 现场导出（`kit=inferbench-agent`、`role=agent`、文件名版本号/日期与内嵌包一致，不含 `agent-packages/`），两架构种子版本日期统一，避免误判为不同构建。
> **安装即预置全平台 Agent 种子**：Control 通过统一 installer 安装时，校验内嵌 `agent-packages/SHA256SUMS` 并释放另一架构完整 Agent 原始包，同时由完整 payload 现场导出本机架构完整 Agent 归档，自动把两个架构的完整 Agent 归档写入 `INFERBENCH_AGENT_PACKAGES_DIR`，并按目标版本校验两架构覆盖；无需手工上传即可 `deploy-agent`（`arch: "x86_64"|"aarch64"`）。普通路径不先上传；仅替换/轮换种子时才 `POST /v1/nodes/agent-packages/upload` 对应架构完整 Agent。显式缺任一架构或仅有旧版本包的严格安装会失败关闭，不会宣称异构可就绪。
> **控制面不是“一次安装覆盖所有节点”**：`--mode all` 只启动控制面本机 Agent；每个远程算力节点仍须单独执行一次安装/部署并各自 `online`。Control 与目标 Agent 都必须是预置的完整包，不只是 core 最小包；跨架构通信统一走 HTTP/JSON，不要求目标节点有宿主 Python。
> **混合架构集群无需拼装目录**：例如 Hygon `x86_64` Control + Ascend `aarch64` 节点，在 Control 主机安装 `inferbench-installer-x86_64-<version>-<date>.tar.gz`，内嵌及自动预置的 `inferbench-agent-aarch64-<version>-<date>.tar.gz` 即来自同一 canonical Release；`GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 都列出完整包，随后直接 `POST /v1/nodes/deploy-agent`（`arch: "aarch64"`）。aarch64 Control → x86_64 Agent 对称。不再需要同目录放置 offline-kit 或 control 角色包。

## 2. 场景决策矩阵（Linux 安装与纳管）

| # | 用户场景 | 环境 / 架构 | 首选安装包 | 角色 | 初始化入口 | 验收命令 | 边界 / 失败处理 |
|---|---|---|---|---|---|---|---|
| 1 | 单机开箱即用（推荐） | Linux 裸机 / VM，root，systemd | `inferbench-installer-<arch>-<version>-<date>.tar.gz` | `all`（控制面 + 本机 Agent） | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all --advertise-host <CONTROL_IP>` | `inferbench doctor --strict`（6/6 PASS）→ `GET /v1/health` → `GET /v1/nodes` → `GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 均非空 | 仅启动本机 Agent；Control 安装后已预置两架构完整包，远程节点各执行一次 `deploy-agent`；60s 内注册/健康失败自动回滚并返回非零；升级用同一 `--install-root` 重跑 |
| 2 | 仅控制面 | Linux 裸机 / VM，root | 统一 installer | `control` | 解压 installer 后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode control --advertise-host <CONTROL_IP>` | `inferbench doctor --strict` → `GET /v1/health` → 两架构 `GET /v1/nodes/agent-packages` 均可列出 | 不启动本机 Agent，但同样预置两个架构完整 Agent 种子；Release 不发布独立 control 归档，`deploy/install-control.sh` 仅为本地开发兼容入口 |
| 3 | 算力节点手工加入 | Linux，root 或自定义目录 | 统一 installer 或完整独立 Agent | `agent` | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode agent --control-url http://<CONTROL_IP>:8800 --token-file <FILE> --node-id <ID> --host-ip <IP>` 或 `sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-<arch>-<version>-<date>.tar.gz --mode agent ...` | 安装器已轮询 `/v1/nodes`；节点本机 `inferbench doctor --strict` 与 `inferbench-service agent status`；控制面 `GET /v1/nodes` 中 `status == "online"` | Token 文件权限 `600`，禁止明文 `--token` 进历史；独立 Agent 必须是完整自包含归档，不能是仅 core 的 wheel/source-only |
| 4 | 无 SSH 直连的单行自举 | Linux 节点 | canonical 统一 installer 或完整独立 Agent | `agent` | 控制面生成：`POST /v1/nodes/bootstrap-command`（JSON body 含 `control_url`、`kit_tar`、`node_id`、`host_ip`）；在目标机执行返回命令 | 返回命令安装后等待 `online`；再以 `GET /v1/nodes` 核验 | 控制面不直接连目标机；Token 仍以 `--token-file` 传入（权限 `600`）；异构 SSH 一键部署优先使用已自动预置的种子库 |
| 5 | 异构批量纳管（SSH，root 自动安装） | Linux `x86_64`/`aarch64` 算力节点 | Control 安装后自动预置的两架构完整 Agent（无需上传） | `agent` | `POST /v1/nodes/ssh-test` → `POST /v1/nodes/deploy-agent`（payload 含 `node_id`、`host_ip`、`ssh_user: "root"`、`arch`、`vendor`、节点可达的 `control_url`；可选 `ssh_password` 放临时 `0600` JSON 并 `--data-binary @file`） | 轮询 `GET /v1/nodes/deploy-agent/{deploy_id}` 核验 `installed=true` 与 `agent_verified=true`；控制面节点 `online` 且架构正确，目标机 `inferbench doctor --strict` PASS；返回 `package_name` 必须是目标架构 `inferbench-agent-*` | 每个节点单独部署；不传 `package_path`，按目标架构自动选已预置完整 Agent；只有替换种子才 `POST /v1/nodes/agent-packages/upload`（完整独立 Agent）；轮询硬上限 95s/回合 |
| 6 | 批量纳管（SSH，非 root） | Linux 算力节点 | 同上 | `agent` | 同 #5，`ssh_user: "<non-root>"`（或 `auto_install: false`） | 返回 `manual_install_command`；在目标机以具备权限的用户执行后复查 `GET /v1/nodes` | 非 root 只推送不自动安装；手工命令携带 `--allow-non-root` 与自定义 `--install-root` 时按目标机权限调整 |
| 7 | 容器 / 无 systemd 主机 | Linux 容器（Docker/Podman）或 K8s Pod | canonical 统一 installer 或完整 Agent | `all` / `control` / `agent` | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar <archive> --mode <角色> --service-manager process ...` | `inferbench-service control status` / `agent status` → `inferbench doctor`（最小镜像允许 `external_toolchains=WARN`） | `auto` 在无 `/run/systemd/system` 时自动选 `process`；显式 `--service-manager systemd` 在不可用时必须失败并改用 `process`；完整发行包自带运行时/依赖/工具链，不要求宿主 Python |
| 8 | 静态铺包 / 镜像构建期预装 | Linux 镜像构建阶段 | canonical 统一 installer 或完整 Agent | `all` / `control` / `agent` | 解压后 `sudo bash deploy/install-inferbench.sh --kit-tar <archive> --mode <角色> --service-manager none` | 检查 `current` 软链、`current/.agents/skills/`、`dsh-client.env`（`640`）、`control.env`/`agent.env`（`600`） | 不启动服务、不写 manager 元数据；**不能用 `inferbench-service` 管理 `none` 模式**，运行时用 `inferbench serve-control` / `serve-agent` 或自定义入口启动 |
| 9 | 非 root / 自定义根目录 | Linux，普通用户 | 统一 installer 或完整独立 Agent | `all` / `control` / `agent` | 解压后 `bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all --install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810` | `"$HOME/inferbench/bin/inferbench" doctor --strict`（状态/环境/日志均在安装根内） | 非 root 必须使用可写 `--install-root`；直接调用 `install-control.sh`/`bootstrap-agent.sh` 时需显式 `--allow-non-root`；禁止写 `/opt/inferbench`、`/etc/inferbench`、`/var/lib/inferbench` |
| 10 | 气隙主机全功能安装/镜像预装 | Linux `x86_64` / `aarch64`，无网 | 与 Control 主机同架构的 canonical installer；独立节点可用完整 Agent | `all` / `control` / `agent` | `tar -xzf inferbench-installer-<arch>-<version>-<date>.tar.gz` → `sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-<arch>-<version>-<date>.tar.gz --mode all` | 同 #1（`doctor --strict` 6/6、两架构种子包可列出、完整包 tar 可读） | 目标机不需要宿主 Python / pip / curl / 外网；installer 自带本机 runtime/deps/toolchains 与另一架构完整 Agent，并在安装时现场导出本机架构完整 Agent；`--source-only`、本地默认 legacy kit 或 `.run` 不得作为 Release 资产/生产安装包 |
| 11 | 自定义隔离组读取客户端环境 | Linux 多用户主机 | canonical 统一 installer 或完整 Agent | `all` / `control` / `agent` | 追加 `--dsh-group <GROUP>` | `ls -l <env-dir>/dsh-client.env` 应为 `640` 且组为 `<GROUP>`；组内用户执行 `inferbench doctor --strict` | `control` / `all` / 独立 `agent` 三条安装路径都会生成 `dsh-client.env`；`chgrp` 失败会触发回滚 |

## 3. 场景决策矩阵（开发、Python 集成、macOS 与 K8s）

| # | 用户场景 | 环境 / 架构 | 安装包 | 角色 | 初始化入口 | 验收命令 | 边界 / 失败处理 |
|---|---|---|---|---|---|---|---|
| 12 | 本地开发与 Loopback 调试 | macOS / Linux / WSL2，Python >=3.12 | 源码 checkout + `pip install -e ".[dev]"` | 本机 `serve-control` + `serve-agent` | 见 `SKILL.md` 路径 D；按需只装 `.[control]` / `.[agent]` / `.[analysis]` | `ruff check .` → `pytest -q` → `inferbench doctor`（本地未配工具链时可接受 WARN） | 不写系统目录、不注册 systemd/launchd；真实 Token 只放本地 `.env`（`600`）或进程环境 |
| 13 | Python 集成 / CI / 自定义镜像 | 任意 Python >=3.12（含 macOS/Linux/Windows） | `inferbench-<version>-py3-none-any.whl` 或 sdist | 库 / CLI（由调用方托管） | `python -m pip install "./inferbench-<version>-py3-none-any.whl[control]"` 等；配置 `dsh-client.env` 或 `INFERBENCH_ENV_FILE` | `inferbench --version` → `python -c "import inferbench"` → `inferbench doctor`（无 Skills/工具链时 `skills_and_contract` / `external_toolchains` 为 WARN，非 strict） | **不是气隙全功能包**：不含自带运行时、便携工具链、systemd 单元和 11 个 Skills；需要 6/6 就绪时用 canonical 统一 installer 或完整 Agent，或显式设置 `INFERBENCH_SKILLS_DIR` 与工具链 |
| 14 | 安装器跨 Pod 验收 | 本地 K8s（Docker Desktop 等） | canonical Release 的 `inferbench-installer-<arch>-<version>-<date>.tar.gz`（同目录 `SHA256SUMS` 校验；本地兼容 `.run` 可选） | 独立 control + agent Pod 与 all-in-one Pod | `INFERBENCH_INSTALLER_ARCHIVE=$PWD/<installer>.tar.gz bash deploy/k8s/verify-installer-k8s.sh` | 脚本内断言 3 个 Deployment 就绪、节点 `online`、`doctor --strict` 6/6 PASS、Web UI 200、Control 预置两架构 Agent 种子的文件名/size/SHA-256 与 manifest 一致 | 只使用 `process` 托管；**会操作当前 kube context**，运行前必须确认集群归属；脚本自建并清理唯一 namespace/镜像；legacy `.run` 用 `INFERBENCH_RUN_INSTALLER` |
| 15 | 业务闭环 K8s 仿真 | 本地 K8s（Docker Desktop） | macOS 分析包或源码仓库中的 `deploy/k8s/` | 1 Control + 8 Agent + Mock LLM | `bash deploy/k8s/verify-k8s.sh`；三向对照 `bash deploy/k8s/run-1221-ab-k8s.sh --quick` | 脚本断言业务阶段与拓扑；结束后 `kubectl delete namespace inferbench-lab` | 仿真清单不是生产 Helm Chart；`verify-installer-k8s.sh` 需提供对应架构的 canonical Release installer 并确认 kube context |
| 16 | Apple Silicon 离线分析工作站 | macOS `arm64`（Apple Silicon） | `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz` | 仅离线分析 / 证据仓（无原生控制面） | 解压到用户目录 → `./bin/inferbench --version` → `./bin/inferbench analyze ...` / `warehouse migrate` | `./bin/inferbench --version`、`analyze` 与 `warehouse migrate/ingest/inspect` 冒烟通过 | 不提供 Control Plane / Agent、Linux installer/完整 Agent、systemd / launchd；**不要对此包执行 `doctor --strict` 6/6 门禁**；包内携带 `inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个 Skills 与 `.agents/AGENTS.md` |
| 17 | macOS 本机 K8s 仿真宿主 | macOS `arm64` + Docker Desktop | 同 #16 的 macOS 分析包 | Linux 容器内 Control + Agent | `export PATH="$PWD/runtime/bin:$PATH"` → 确认 `kubectl config current-context` → `bash deploy/k8s/verify-k8s.sh` | 同 #15；控制面与 Agent 始终是 Linux `arm64` 容器 | 需要 Docker Desktop Kubernetes 与首次拉取基础镜像的网络；不写系统目录、不注册 launchd |
| 18 | 升级（保留状态） | Linux，已有 install root | 与主机/角色匹配的新版 canonical installer 或完整独立 Agent，与旧版同 `--install-root` | 对应角色 | 重跑同一安装命令（`--mode all / control / agent`） | 安装器 60s 健康检查 + 注册校验；随后 `inferbench doctor --strict` 与两架构种子 `agent-packages` 复核 | 解压到 `releases/<timestamp>_<pid>` 并原子切换 `current`；SQLite `--state-dir` 与 Agent `--work-dir` 不覆盖；旧 release 默认保留 `--keep-releases 3` |
| 19 | 失败自动回滚 / 手工诊断 | Linux，升级失败 | 同上 | 对应角色 | 自动：健康检查失败回滚 release、`control.env`/`agent.env`、`dsh-client.env`、unit / manager 元数据并重启旧服务；手工：`inferbench-service control/agent status` / `logs 100` | 回滚后旧服务 `status` 正常、`GET /v1/health` 恢复 | 不要手工编辑 `state_dir/inferbench.db`；升级前用 `GET /v1/health` 记录基线 |
| 20 | 混合/异构架构集群（Hygon x86_64 Control + Ascend aarch64 节点，或反向） | Linux 混合架构 | 仅需与 Control 主机架构匹配的 canonical `inferbench-installer-<arch>-<version>-<date>.tar.gz`；它内嵌另一架构完整独立 Agent，并在安装时现场导出本机架构完整 Agent | `control`/`all` + 远端 `agent` | 按 Control 架构解压安装 `install-inferbench.sh --kit-tar <installer> ... --mode all / control` → 验证 `agent-packages` 两架构齐全 → 每个节点执行 `POST /v1/nodes/deploy-agent`（`arch: "<目标架构>"`、节点可达的 `control_url`，无需上传或指定 `package_path`） | `GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 均返回完整包，内嵌 opposite 包与独立 Release Agent 的 SHA-256 一致，本机架构现场导出包版本号/日期与内嵌包一致且 manifest `role=agent`；`package_name` 为 `inferbench-agent-<target_arch>-*`、`agent_verified=true`；两节点均 `online` 且 `doctor --strict` PASS | x86_64 Control → aarch64 Agent 与 aarch64 Control → x86_64 Agent 双向均须真实运行验收；installer 内嵌字节必须等于独立 Agent 资产（不解包重压），本机架构包由安装时现场导出；`deploy-agent` 按目标架构自动选种子，显式 `package_path` 架构不一致拒绝 |

## 4. 统一初始化检查单

1. **确认产物与架构**：`uname -s` / `uname -m`；`arm64` 对应 Release 的 `aarch64`；确认下载的是与主机架构匹配的 canonical `inferbench-installer-<arch>-*.tar.gz`（独立节点接入可另选同架构的完整 `inferbench-agent-<arch>-*.tar.gz`）。Release 只含这两个角色、共 4 个 Linux `.tar.gz` 资产，不要寻找独立 control 或本地 legacy kit。
2. **校验完整性**：`sha256sum --check SHA256SUMS`（macOS：`shasum -a 256 -c SHA256SUMS`）；`tar -tzf <archive> >/dev/null` 确认归档可读。
3. **确认权限与路径**：root 默认使用 `/opt/inferbench`、`/etc/inferbench`、`/var/lib/inferbench*`；非 root 使用可写 `--install-root` 并避免占用 `/opt/inferbench`。
4. **确认端口**：`--control-port` 默认 `8800`、`--agent-port` 默认 `8810`；`--mode all` 两个端口必须不同；已有同安装根服务允许原地升级。
5. **准备 Token**：控制面未传 token 时自动生成；独立 Agent 必须提供 `--control-url` 与 `--token-file`（权限 `600`）或 `INFERBENCH_INSTALL_TOKEN`（`--token` 仅兼容保留，避免明文进历史）。
6. **选择托管方式**：`auto`（默认；有运行中 systemd 且 root 时选 systemd，否则 process）/ `systemd` / `process` / `none`。
7. **安装后验收**：Linux 完整安装跑 `inferbench doctor --strict`（6/6 PASS）+ `GET /v1/health` + `GET /v1/nodes`；非完整形态按第 3 节对应验收命令执行。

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
- **回滚**：自动回滚覆盖 `current`、`control.env`/`agent.env`、`dsh-client.env`、systemd unit、`bin/` wrapper 与旧托管方式；回滚后以 `inferbench-service` 状态与 `GET /v1/health` 复核。
- **清理安装产物（需人工确认）**：`inferbench-service control stop` / `agent stop` → 若曾启用 systemd：`systemctl disable --now inferbench-control.service inferbench-agent.service` → 删除 `<install-root>` 与 `<env-dir>`（确认其中无保留数据）；`/var/lib/inferbench` 等状态目录是独有数据，未经确认不得删除。
- **K8s 仿真清理**：`verify-k8s.sh` 使用 `inferbench-lab` namespace，结束按脚本提示 `kubectl delete namespace inferbench-lab`；`verify-installer-k8s.sh` 自行清理唯一 namespace 与镜像。
- **明确不支持**：原生 macOS Control Plane / Agent / systemd / launchd；Windows 原生宿主（可用 WSL2 Linux 或仅装 wheel 做 Python 集成）；`x86_64` / `aarch64` 之外的 CPU 架构；`--source-only` 作为 Release 资产或气隙自包含发行物；无内置运行时却要求气隙全功能运行。
