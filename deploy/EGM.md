# deploy — One-Click Offline Installers and Kubernetes Acceptance

## Overview

InferBench 的离线安装面由统一入口 `deploy/install-inferbench.sh`、角色安装器 `deploy/install-control.sh` / `deploy/bootstrap-agent.sh` 与通用服务控制器 `deploy/inferbench-service.sh` 组成。安装器解包版本目录、原子切换 `current`、写入受保护的环境文件，并在 systemd 或纯进程模式下启动服务、做健康检查和失败回滚。

`build-kit --emit-role-archives` 在自包含离线包外生成三个角色 `.tar.gz` 归档：主入口 `inferbench-installer-<arch>-<build>.tar.gz`（含统一安装器）以及 `inferbench-control-*.tar.gz` / `inferbench-agent-*.tar.gz`。三个归档内含同一份离线 kit payload，解压后执行对应 `deploy/` 脚本并传 `--kit-tar <archive>`，目标机不需要宿主 Python、pip、curl 或外网。GitHub Release 流程只构建并发布这些角色归档，不再生成或发布 `.run`；`build-kit --emit-run` 保留为本地兼容能力，在角色归档外额外生成三个 SHA-256 自校验 `.run` 包装器。

`deploy/k8s/` 保存镜像构建文件、本地 Kubernetes 仿真清单和两套验收脚本：`verify-k8s.sh` 验证控制面/Agent 业务闭环，`verify-installer-k8s.sh` 在隔离 namespace 中直接执行 `.run`，验证分离控制面/Agent 与默认 all-in-one 两种安装拓扑。

`inferbench build-analysis-bundle` 是唯一的非 Linux 发行形态：产出 `inferbench-analysis-macos-arm64-<date>.tar.gz`，面向 Apple Silicon macOS 的离线分析与本机 K8s 仿真宿主。它不调用本目录的安装器，不生成 `.run`、systemd 模板或 launchd 配置，也不写系统目录；真实的 Control Plane / Node Agent 仍运行在 Docker Desktop Kubernetes 的 Linux arm64 容器内。包内 `deploy/k8s/`、`docs/architecture/inference-optimization/specs/1221/`、统一 500 题题库表与当前智力测试基线供仿真宿主使用，`.dockerignore` 将 `runtime/`、`pydeps/` 排除出镜像构建上下文。`verify-installer-k8s.sh` 依赖 `.run`，不在 macOS 分析包内，需在 Linux 构建产物或源码仓库中运行。

## Interface

- `deploy/install-inferbench.sh`：统一入口，必需 `--kit-tar`；`--mode all|control|agent`（默认 `all`，`join` 为 `agent` 别名）。支持 `--install-root`、`--env-dir`、`--service-manager auto|systemd|process|none`、`--token`、`--token-file`、`--python-bin`、`--version`、`--allow-non-root`；控制面参数 `--control-port`、`--state-dir`、`--advertise-host`、`--dsh-group`；Agent 参数 `--control-url`、`--agent-port`、`--node-id`、`--host-ip`、`--vendor`、`--work-dir`、`--keep-releases`。
- `deploy/install-control.sh`：Control Plane 安装/升级入口，参数覆盖 `--port`、`--token`、`--token-file`、`--install-root`、`--state-dir`、`--env-dir`、`--advertise-host`、`--service-manager`、`--dsh-group`、`--python-bin`、`--version`。
- `deploy/bootstrap-agent.sh`：目标节点安装/升级入口，必需 `--control-url`、token（`--token` / `--token-file` / `INFERBENCH_INSTALL_TOKEN`）与 `--kit-tar`；支持 `--node-id`、`--host-ip`、`--vendor`、`--port`、`--install-root`、`--work-dir`、`--env-dir`、`--dsh-group`、`--keep-releases`、`--service-manager`、`--python-bin`、`--version`、`--allow-non-root`。
- `deploy/inferbench-service.sh`：安装为 `<install-root>/bin/inferbench-service`；接口 `inferbench-service <control|agent> <start|stop|restart|status|logs> [line-count]`，自动按安装时记录使用 systemd 或进程托管。
- `deploy/systemd/inferbench-control.service.tmpl` / `inferbench-agent.service.tmpl`：systemd 单元模板，由安装器渲染；默认仍引用 `/etc/inferbench/*.env`，自定义 `--env-dir` 时安装器替换为实际路径。
- `deploy/k8s/installer.Dockerfile` / `verify-installer-k8s.sh`：把本地构建的统一 `.run` 打入最小 Ubuntu 镜像，在隔离 Kubernetes namespace 中验证跨 Pod `control -> agent` 注册与默认 all-in-one 模式。
- `deploy/k8s/Dockerfile`、`inferbench-local-k8s.yaml`、`mock_llm_server.py`、`verify-k8s.sh`：单机 Kubernetes 业务仿真，覆盖 1 个 Control Plane、8 个逻辑 Agent（6 Hygon + 2 Ascend）、租约、TTL、异步导出、Control 重启和节点故障恢复。
- macOS ARM64 分析包内的 `ANALYSIS_QUICKSTART.md` / `bundle_manifest.json`：分别记录解压、离线分析、K8s 仿真命令与 `schema`、`target=macos-arm64`、`platform=macos`、`arch=arm64`、`python_platform=aarch64-apple-darwin`、`has_bundled_runtime`、`has_pydeps`、`file_count`、`files`；不包含 `install-inferbench.sh` 与 systemd 模板。

## Invariants

### Self-extracting installers

- `.run` shell 头先校验内嵌 payload 的 SHA-256，再只解出自包含 kit 内对应安装脚本；校验失败不得执行任何安装逻辑。暂存目录在成功、失败和校验失败后均清理。
- `--verify-only` 只校验 payload 后退出；其余参数传给安装脚本。`--emit-run` 仅允许默认自包含 kit，源码模式必须拒绝。
- 主 `.run` 的 mode 为 `all`，内嵌 `deploy/install-inferbench.sh`；兼容 role `.run` 分别内嵌控制面与 Agent 安装脚本。
- 校验通过并调用内层安装器前，自解压壳导出 `INFERBENCH_INSTALLER_DIR` 与 `INFERBENCH_INSTALLER_PATH`（原安装器物理目录与路径）；直接使用角色 `.tar.gz` 归档时 `install-inferbench.sh` 把当前 `--kit-tar` 作为安装器路径传给 `install-control.sh`。`install-control.sh` 把当前安装包与同目录每架构最新的 `inferbench-installer-<arch>*.tar.gz` 或 `.run`（缺失时回退 `inferbench-agent-<arch>*.tar.gz`/`.run`）硬链/复制到 `<install-root>/kits`（或 `INFERBENCH_AGENT_PACKAGES_DIR` 首项），并把 `INFERBENCH_AGENT_PACKAGES_DIR` 持久化到 `control.env`；直接 `--kit-tar` 安装 offline kit 时登记该 offline kit。`--verify-only` 只适用于本地可选的 `.run` 包装器，不产生任何副作用。

### 安装、启动与回滚

- 安装器使用 `set -euo pipefail`。解包后校验 bundled runtime、`inferbench` 包位于 release 目录、`pyproject.toml` 存在、核心 Python 依赖可导入；存在 `kit_manifest.json` 时还必须校验架构与 `bundled_external_tools` 自检。
- 根用户默认使用 `/opt/inferbench`、`/var/lib/inferbench*`、`/etc/inferbench`；非根自定义安装须传 `--allow-non-root` 并使用可写 `--install-root`，默认状态与环境路径落在安装根目录内。路径和环境变量禁止换行、shell 注入字符；集群 token 仅允许 URL-safe 字符。
- 凭据写入 `0600` 的 `control.env` / `agent.env`；`dsh-client.env` 为 `0640`，只携带 `PATH`、`INFERBENCH_BIN`、控制面 URL、`INFERBENCH_SKILLS_DIR=<install-root>/current/.agents/skills`、自定义 `INFERBENCH_ENV_FILE` 与个人 Token 注释，**不写入 `INFERBENCH_CLUSTER_TOKEN`**。`install-control.sh`（`control`）、`install-inferbench.sh`（`all`）与 `bootstrap-agent.sh`（独立 `agent`）三条路径都会写入 `dsh-client.env`；`--dsh-group` 可授权读取组，`chgrp` 或写入失败必须回滚 `dsh-client.env` 与其余安装状态。Token 经由权限 `0600` 的临时文件传给子安装器，不出现在子进程命令行或日志；每位使用者通过自己的 `INFERBENCH_TOKEN`（进程环境或私有 env 文件）标识身份。
- `--service-manager auto` 仅在 PID 1 为运行中的 systemd（`/run/systemd/system` 存在）、安装器有 root 权限且模板存在时选择 `systemd`；容器、受限环境和其余场景自动选择 `process`。显式 `--service-manager systemd` 在不可用时必须失败并提示改用 `process`。
- `systemd` 模式渲染 unit、`daemon-reload`、`enable`、`restart`；进程模式以 `nohup` 脱离父 shell，写 `<install-root>/run/*.pid` 与 manager/env-path 元数据，日志追加到 `<install-root>/logs/*.log`。两种模式均由 `inferbench-service` 提供一致的 `status/logs/restart` 体验。
- 安装器先备份旧 release、环境文件、unit、wrapper、service helper 与服务元数据，再原子切换 `current`。启动后在 60 秒内使用包内 Python `urllib` 轮询健康端点，不依赖宿主 `curl`；失败时停止新服务、恢复旧 release/环境/unit/元数据并重启旧托管方式。跨托管方式升级（systemd ↔ process）会先停止旧服务再启动新服务。
- Control 端口被占用时仅允许对同一安装根的既有服务原地升级；Agent 端口被占用时仅允许既有 unit 或活跃 PID 文件对应的升级。升级 default version 带 PID 后缀，避免同一秒重复安装复用未完成的 release 目录。
- 默认 `--mode all` 依次安装控制面与本地 Agent：控制安装器生成或复用 token，统一入口从 `control.env` 读取后通过受限临时文件交给 Agent；Agent 通过 loopback 访问控制面，并以对外 `advertise-host` 注册。两者健康后统一入口轮询 `/v1/nodes` 确认节点 `online`，再执行 `inferbench doctor` 并要求 `control_plane=PASS`，否则返回非零。
- `--mode agent` 同样在本地 Agent 健康后轮询控制面 `/v1/nodes`，确认目标节点已注册；`--mode control` 仅安装控制面。`--service-manager none` 仅用于静态铺包，不启动服务也不做运行时关联检查。
- Control 重装默认复用 `control.env` 中的 token，仅在缺失且未显式传入时生成随机 token；systemd 管理只使用 `systemctl restart`，不得使用 `enable --now`。
- 远程 SSH `deploy-agent` 对 Release 的角色 `.tar.gz` 安装包先解出 `deploy/bootstrap-agent.sh`，再以 `--kit-tar <archive> --mode agent` 调用；角色归档与 offline kit 均适用。本地兼容的 `.run` 路径必须显式追加 `--mode agent`：`inferbench-agent-*.run` 接受该参数，统一 `inferbench-installer-*.run` 若缺省会默认 `--mode all` 并在算力节点上误装控制面。

### systemd 模板

- 模板是惰性配置文本；安装器是唯一替换方。Control 替换 `__INSTALL_ROOT__`、`__STATE_DIR__`、`__CONTROL_PORT__`、`__PYTHON_BIN__` 及自定义 `EnvironmentFile`；Agent 替换 `__INSTALL_ROOT__`、`__NODE_ID__`、`__VENDOR__`、`__AGENT_PORT__`、`__CONTROL_URL__`、`__WORK_DIR__`、`__PYTHON_BIN__` 及自定义 `EnvironmentFile`。
- `WorkingDirectory` 始终经 `__INSTALL_ROOT__/current` 解析；`ExecStart` 默认使用 `__INSTALL_ROOT__/current/runtime/bin/python3`，显式 `--python-bin` 时使用传入解释器路径；两者都不能指向版本化 `releases/<version>`。包含空格的 `ExecStart` 参数在渲染时按 systemd 双引号规则转义。
- `EnvironmentFile` 使用可选前缀 `-`，由安装器在重启 unit 前以 `600` 建立。Agent unit 使用 `Restart=always`、`RestartSec=3`、`LimitNOFILE=65535`、`MemoryMax=2G`、`OOMScoreAdjust=500`、`KillMode=control-group`，并在 `PATH` 前置 `/usr/local/hyhal/bin:/opt/hyhal/bin:/opt/dtk/bin:/usr/local/hygon/bin:/opt/hygon/bin` 以覆盖 systemd 默认精简 `PATH`；Control unit 使用 `MemoryMax=4G`、`KillMode=control-group`。

### 本地 Kubernetes 安装包验收

- `verify-installer-k8s.sh` 必须显式接收 `INFERBENCH_RUN_INSTALLER`；按首个 Kubernetes 节点架构检查 `.run` 文件名并在对应 Docker platform 构建最小 Ubuntu 镜像。
- 每次验收创建唯一隔离 namespace 与镜像 tag，token 只写入权限 `0600` 的临时 Secret 清单并以 `0400` 挂载；脚本通过 `EXIT` trap 删除自有 namespace、镜像与临时目录，不触碰其他 namespace。
- 验收拓扑同时包含：独立 Control Deployment、独立 Agent Deployment（通过 Service DNS 与共享 token 关联）以及不传 `--mode` 的 all-in-one Deployment。三者均使用 `--service-manager process`，覆盖无 systemd 的 Kubernetes 容器环境。
- 验收断言：三个 Deployment rollout 成功；独立 Agent 与 all-in-one 节点均注册为 `online`；控制容器内 `doctor` 的 `python_runtime`、`core_dependencies`、`client_env`、`control_plane` 均为 `PASS`；Web UI 返回 HTTP 200；`inferbench-service` 可查询两个进程服务状态。外部工具链检查允许为 `WARN`（最小验收镜像不是完整工具链发行包）。

### 业务仿真 Kubernetes

- 清单包含专用 `ServiceAccount/inferbench-topology-reader` 与仅授予同 namespace `pods` / `services` / `endpoints` `list` 权限的 `Role` / `RoleBinding`；8 个 Agent Pod 显式挂载该 ServiceAccount。`mock-llm` 以 `inferbench.io/inference` / `engine` / `role` / `model` / `cluster` 与 `discovery-node-id: NODE-0` 显式声明推理能力，由 NODE-0 Agent 经 Kubernetes API 发现并探活，不依赖节点名或端口猜测角色。
- `verify-k8s.sh` 在执行 `kubectl apply` 前把清单中的字面占位镜像 `inferbench-local:dev` 替换为本次镜像 tag；harness、`Secret/inferbench-secret` 与 Agent readiness probe 必须使用同一个 cluster token。
- Control Plane 固定 `replicas: 1` 且 `strategy.type: Recreate`，避免同一 SQLite PVC 被两个 Pod 同时挂载；Agent 拓扑固定为 `NODE-0..NODE-5`（Hygon）与 `NODE-6`/`NODE-7`（Ascend）。
- K8s 镜像故意不携带外部工具链，规划 `evalscope` 阶段必须 fail-closed 返回 HTTP 400 且 detail 含 `unavailable`。
- K8s Dockerfile 在独立构建阶段从仓库根 `pyproject.toml` 构建 wheelhouse，并以 `inferbench[control,agent]` 安装到运行阶段；镜像不携带仓库中的其他应用代码。
- Agent 默认只允许 loopback/本机 Prometheus metrics URL；K8s 仿真清单显式为 8 个 Agent 设置 `INFERBENCH_ALLOW_REMOTE_METRICS_URLS=1` 才能采集独立的 `mock-llm` Service，生产安装器不设置该开关。
- Mock LLM 的 `cache_hit_rate` 固定为 `0.91`；`mock-error` 注入 503，`mock-retract` 增加 `sglang:num_retracted_reqs`；运行请求计数与 retraction 只在 `_STATE_LOCK` 下修改，活动请求在 `finally` 中递减以免断连泄漏。
- Agent `/v1/health` 需要 Token 与兼容的 `X-Protocol-Version`；harness 的所有 Agent 调用都发送这两个头。
- `verify-k8s.sh` 通过 `EXIT` trap 在 `node1` 缩容后恢复 `replicas=1`；验证覆盖租约冲突、TTL 续租、过期租约中止本地压测、Control 重启孤儿 job/export 失败、节点故障 fail-closed 与恢复后重跑成功。
- `verify-k8s.sh` 在业务阶段调用 `/v1/topology/refresh-all` 并断言 `/v1/topology/global` 出现唯一的 `mock-llm` 实例、`engine=mock` / `role=unified`、healthy 与可发压端点，防止拓扑页再次退化为仅有节点而无实例。

## Side Effects

- 安装器以 root（或明确授权的自定义路径）写 `${INSTALL_ROOT}/releases/`、`current`、`bin/inferbench`、`bin/inferbench-service`、`run/`、`logs/`、环境文件、可选 `/usr/local/bin/inferbench`、systemd unit 与 DSH skills 符号链接；控制面安装还会在 `${INSTALL_ROOT}/kits`（或 `INFERBENCH_AGENT_PACKAGES_DIR` 首项）硬链或复制同架构/同目录的 Agent 安装包（源文件无写入）。
- systemd 模式修改服务管理器状态；process 模式启动/停止脱离终端的本机进程并写 pid/log。回滚会重新启动旧版本。
- `verify-installer-k8s.sh` 构建并删除自有本地镜像，在当前 kube context 创建并删除自有唯一 namespace；`verify-k8s.sh` 则在活动 context 的 `inferbench-lab` namespace 中 apply/restart/scale 资源、exec Control Pod、写删 `verify_state.json` 并修改 SQLite 状态。运行前须确认集群归属。
- K8s 业务镜像构建阶段会联网解析并缓存 wheelhouse，运行阶段离线安装；角色 `.tar.gz` 归档、offline kit（以及本地兼容的 `.run`）目标机安装过程不访问网络。

## Verification

- Shell syntax: `bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh deploy/k8s/verify-k8s.sh deploy/k8s/verify-installer-k8s.sh`
- Packaging/unit: `pytest -q tests/inferbench/test_self_extracting_installer.py tests/inferbench/test_offline_kit_builder.py tests/inferbench/test_ssh_node_deployer.py tests/inferbench/test_wave10_operational_readiness.py tests/inferbench/test_agent_robustness.py`
- 构建离线 kit 与角色归档（Release 流程）：`inferbench build-kit --repo-root . --output-dir dist --arch multi --emit-role-archives`
- 构建本地兼容 `.run`：`inferbench build-kit --repo-root . --output-dir dist --arch multi --emit-run`
- 本机 Kubernetes `.run` 安装包闭环（需本地先构建 `.run`）：`INFERBENCH_RUN_INSTALLER=$PWD/dist/inferbench-installer-aarch64-<build>.run bash deploy/k8s/verify-installer-k8s.sh`
- 本机 Kubernetes 业务闭环：`bash deploy/k8s/verify-k8s.sh`
- macOS ARM64 离线分析包：`inferbench build-analysis-bundle --repo-root . --output-dir dist`（在 `macos-15` ARM64 runner 上构建；Release 工作流会解包后执行 `./bin/inferbench --version`、`analyze`、`warehouse migrate`/`ingest`/`inspect` 冒烟，并 `bash -n` 校验 `deploy/k8s` 脚本）
