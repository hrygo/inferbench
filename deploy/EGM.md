# deploy — Node & Control Plane Installers and Local Simulation Assets

## Overview

InferBench 部署边界：两个根级 Bash 安装器把离线工具包解包到版本目录、原子切换 `current` 符号链接、渲染 systemd 单元并在健康检查失败时自动回滚；`systemd/` 保存服务模板，`k8s/` 保存单机 Kubernetes 仿真所需的 Dockerfile、清单、Mock LLM 与验证脚本。

## Interface

- `deploy/bootstrap-agent.sh`：目标节点首次安装/原地升级入口，必需参数 `--control-url`、`--token`、`--kit-tar`，可选 `--node-id`、`--host-ip`、`--vendor`、`--port`（默认 8810）、`--install-root`（默认 `/opt/inferbench`）、`--version`、`--python-bin`。
- `deploy/install-control.sh`：Control Plane 离线安装入口，必需 `--kit-tar`，可选 `--port`（默认 8800）、`--token`、`--install-root`、`--state-dir`、`--dsh-group`、`--python-bin`。
- `deploy/systemd/inferbench-agent.service.tmpl` / `inferbench-control.service.tmpl`：由安装器替换 `__PLACEHOLDER__` 后写入 `/etc/systemd/system/` 的 systemd 单元模板。
- `deploy/k8s/Dockerfile`、`inferbench-local-k8s.yaml`、`mock_llm_server.py`、`verify-k8s.sh`：在 Docker Desktop Kubernetes 中运行 1 个 Control Plane、8 个逻辑 Node Agent（6 Hygon + 2 Ascend）与 Mock OpenAI/Prometheus 服务，覆盖租约、续租、冲突、过期、异步导出、Control 重启和节点故障演练。

## Invariants

### 安装器与回滚

- 两个安装器均使用 `set -euo pipefail`；缺少可执行 `runtime/bin/python3` 时在切换 `current` 前失败（除非显式传入可执行的 Python 3.14 `--python-bin`，该解释器须能加载 `pydeps/`）。
- `build-kit --emit-run` 生成的 `.run` 仅在自包含 kit 上产生：shell 头先校验内嵌载荷 SHA-256，再只解出对应安装脚本并以 `--kit-tar` 调用；校验失败不得执行安装脚本，暂存目录在成功或失败后都必须清理。
- 离线包按独立 `inferbench` 发行树交付，必须包含仓库根 `pyproject.toml`；两个安装器在导入依赖前校验 `inferbench.__file__` 位于当前 release 目录，避免误用宿主源码。
- 固定顺序：解包 → runtime/import/manifest 校验 → 原子切换 `current` → 写环境文件 → 安装/重启 unit → 60 秒健康 watchdog → 失败回滚。切换/回滚统一使用 `ln -sfn <release> current.next && mv -Tf current.next current`，且仅当上一版本目录仍存在时回滚。
- Agent watchdog 必须同时发送 `X-Cluster-Token` 与 `X-Protocol-Version: 1.0`；Control watchdog 请求无认证头的 `/v1/health`。
- `kit_manifest.json` 可选；存在时其中每个 `bundled_external_tools` 都必须通过 `inferbench ... toolchain status --require <tool>`，否则安装中止。
- 凭据只写入权限 `600` 的 `/etc/inferbench/agent.env` 或 `control.env`；`dsh-client.env` 为组可读 `640` 并携带同一 cluster token，`DSH_GROUP` 按 `SUDO_USER`、`dsh` 组、空值的顺序确定。
- Control 重装默认复用 `control.env` 中的 `INFERBENCH_CLUSTER_TOKEN`，仅在缺失且未传 `--token` 时生成随机 token；unit 管理只使用 `systemctl restart`，不得改为 `enable --now`。
- 离线包必须包含两个安装脚本；`inferbench/application/fleet.py` 与 `inferbench/adapters/packaging/offline_kit_builder.py` 生成的命令字符串依赖这些路径，移动或重命名会破坏 bootstrap 与 quickstart。

### systemd 模板

- 模板是惰性配置文本；安装器是唯一替换方：Agent 替换 `__INSTALL_ROOT__`、`__NODE_ID__`、`__VENDOR__`、`__AGENT_PORT__`、`__CONTROL_URL__`、`__WORK_DIR__`、`__PYTHON_BIN__`，Control 替换 `__INSTALL_ROOT__`、`__STATE_DIR__`、`__CONTROL_PORT__`、`__PYTHON_BIN__`。新增占位符必须同步安装器替换规则。
- `WorkingDirectory` 始终经 `__INSTALL_ROOT__/current` 解析；`ExecStart` 默认使用 `__INSTALL_ROOT__/current/runtime/bin/python3`，显式 `--python-bin` 时使用传入的解释器路径；两者都不能指向版本化 `releases/<version>`。`EnvironmentFile` 使用可选前缀 `-`，由安装器重启 unit 前以 `600` 建立。
- Agent unit 使用 `Restart=always`、`RestartSec=3`、`LimitNOFILE=65535`、`MemoryMax=2G`、`OOMScoreAdjust=500`、`KillMode=control-group`；Control unit 使用 `MemoryMax=4G`、`KillMode=control-group`，仅 Agent 设置 `OOMScoreAdjust=500`。
- 当 `systemctl` 不在 `PATH` 或模板不存在时，安装器跳过 systemd 安装；Control 的后置健康检查仅在 `SYSTEMD_ACTIVE=1` 时执行。

### 本地 Kubernetes 仿真

- `verify-k8s.sh` 在执行 `kubectl apply` 前把清单中的字面占位镜像 `inferbench-local:dev` 替换为本次镜像 tag；harness、`Secret/inferbench-secret` 与 Agent readiness probe 必须使用同一个 cluster token。
- Control Plane 固定 `replicas: 1` 且 `strategy.type: Recreate`，避免同一 SQLite PVC 被两个 Pod 同时挂载；Agent 拓扑固定为 `NODE-0..NODE-5`（Hygon）与 `NODE-6`/`NODE-7`（Ascend）。
- K8s 镜像故意不携带外部工具链，规划 `evalscope` 阶段必须 fail-closed 返回 HTTP 400 且 detail 含 `unavailable`。
- K8s Dockerfile 在独立构建阶段从仓库根 `pyproject.toml` 构建 wheelhouse，并以 `inferbench[control,agent]` 安装到运行阶段；镜像不携带仓库中的其他应用代码。
- Mock LLM 的 `cache_hit_rate` 固定为 `0.91`；`mock-error` 注入 503，`mock-retract` 增加 `sglang:num_retracted_reqs`；运行请求计数与 retraction 只在 `_STATE_LOCK` 下修改，活动请求在 `finally` 中递减以免断连泄漏。
- Agent `/v1/health` 需要 Token 与兼容的 `X-Protocol-Version`；harness 的所有 Agent 调用都发送这两个头。
- `verify-k8s.sh` 通过 `EXIT` trap 在 `node1` 缩容后恢复 `replicas=1`；验证覆盖租约冲突 `leased by run`、TTL 续租至少产生两个不同 `expires_at`、过期租约中止本地压测、Control 重启把孤儿 job/export 标失败、节点故障 fail-closed 与恢复后重跑成功。

## Side Effects

- 安装器以 root 写 `${INSTALL_ROOT}/releases/`、`${INSTALL_ROOT}/current`、`${INSTALL_ROOT}/bin/inferbench`、可选 `/usr/local/bin/inferbench`、`/etc/inferbench/{agent,control,dsh-client}.env`、`/etc/systemd/system/inferbench-{agent,control}.service` 与可选 DSH skills 符号链接。
- 安装器修改进程/系统状态：`tar -xzf` 解包、`systemctl daemon-reload`、`systemctl enable`、`systemctl restart`、回滚时再次重启、`chgrp`/`chmod`，并通过 loopback 最多 30 次、每次间隔 2 秒做健康检查（Control 使用宿主 `curl`，Agent 使用包内 Python `urllib`，不依赖宿主 `curl`）。
- 渲染后的 systemd unit 绑定 `0.0.0.0:__AGENT_PORT__`（默认 8810）与 `0.0.0.0:__CONTROL_PORT__`（默认 8800），失败后每 3 秒自动重启并写 journald；模板只读取而非写入环境文件。
- `verify-k8s.sh` 是运维脚本而非单元测试：它会 `docker build`（除非 `INFERBENCH_SKIP_BUILD=1`）、在活动 context 的 `inferbench-lab` namespace 中 apply/restart/scale 资源、exec Control Pod、写删 `verify_state.json` 并修改 SQLite 状态；测试运行前须确认本地集群归属。
- K8s 镜像构建阶段会联网解析并缓存 InferBench wheelhouse，运行阶段只从该 wheelhouse 离线安装；Mock LLM 绑定 `0.0.0.0:30000` 并在流式响应间休眠（单 token 最大 0.25 秒）。

## Verification

- Run: `pytest -q tests/inferbench/test_wave10_arch_closed_loop.py tests/inferbench/test_offline_kit_builder.py tests/inferbench/test_wave6_hardening.py tests/inferbench/test_bounded_simulation.py`
- Run: `pytest -q tests/inferbench/test_self_extracting_installer.py tests/inferbench/test_cli_and_skills.py`
- Run: `pytest -q tests/inferbench/test_wave10_*.py tests/inferbench/test_offline_kit_builder.py tests/inferbench/test_wave6_hardening.py tests/inferbench/test_bounded_simulation.py`
- Shell syntax: `bash -n deploy/bootstrap-agent.sh deploy/install-control.sh deploy/k8s/verify-k8s.sh`
- 本地 K8s 端到端（会修改 `inferbench-lab` 资源）：`bash deploy/k8s/verify-k8s.sh`
