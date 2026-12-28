# 发行资产矩阵与逐包验收

Release 工作流 `.github/workflows/release.yml` 默认发布 **7 个分发文件 + 1 个校验清单 = 8 个资产**（不含任何 `.run`、offline-kit 或独立 control 角色包）。GitHub 托管 macOS arm64 runner 容量不稳定，`BUILD_MACOS_RELEASE=true` 时才额外构建 macOS 分析包（共 9 个资产）。发布前核验资产集合与已启用范围一致、`SHA256SUMS` 可复算、每个归档可读，且每个 installer 内嵌另一架构完整 Agent 的原始字节——不嵌套解包后重压。

## 1. 发行资产清单

| 资产 | 平台 / 架构 | 用途 | 必过验收 |
|---|---|---|---|
| `inferbench-<version>.tar.gz` | 任意 Python >=3.12 | sdist 源码包；用于二次构建/审计，不携带运行时、工具链与 Skills 目录 | 解包包含 `pyproject.toml`、`README.md`、`inferbench/**`（含 migrations、templates、web_ui、tool_contract.json）；从 sdist 重建 wheel 成功 |
| `inferbench-<version>-py3-none-any.whl` | 任意 Python >=3.12 | 纯 Python wheel；extras `control`/`agent`/`analysis`/`dev`；Python 集成/CI/自定义镜像 | `twine check --strict`；干净 venv 安装后 `inferbench --version`、版本号与 metadata 一致、`Provides-Extra` 为四个 extra；无 `app/` 顶层目录 |
| `inferbench-installer-x86_64-<version>-<date>.tar.gz` | Linux `x86_64` | canonical 统一安装包（`all`）：完整 P1 runtime/pydeps/工具链/11 Skills/运行时 `.agents/AGENTS.md`（根 `AGENTS.md` 子集）/离线分析/证据仓及 installer 脚本；`agent-packages/aarch64/inferbench-agent-aarch64-<version>-<date>.tar.gz` 内嵌**另一架构完整独立 Agent 原始归档**与 `agent-packages/SHA256SUMS` | manifest `kit=inferbench-installer, role=all, arch=x86_64, installer_script=deploy/install-inferbench.sh, self_contained/has_bundled_runtime/has_pydeps/has_tool_runtime/has_toolchains/external_tools_ready=true`；`agent_packages` 恰列 self + 1 个 embedded opposite；内嵌文件 SHA-256/size 与该架构独立 Release Agent 完全一致；`.github/scripts/verify_cross_arch_agent_delivery.sh` 通过；完整 E2E 见下 |
| `inferbench-installer-aarch64-<version>-<date>.tar.gz` | Linux `aarch64` | 同上（本机 aarch64；`agent-packages/x86_64/` 内嵌 x86_64 完整 Agent） | 同上（arch=aarch64，opposite=x86_64）；`tar -tzf` 无 `.run` 嵌套 |
| `inferbench-agent-x86_64-<version>-<date>.tar.gz` | Linux `x86_64` | canonical **完整、独立自包含**节点 Agent：runtime/pydeps/工具链/11 Skills/运行时 `.agents/AGENTS.md`（根 `AGENTS.md` 子集）/离线分析/证据仓、`deploy/bootstrap-agent.sh`；可用于目标机手工安装或替换 Control 种子 | manifest `kit=inferbench-agent, role=agent, arch=x86_64, installer_script=deploy/bootstrap-agent.sh, self_contained/has_bundled_runtime/has_pydeps/has_tool_runtime/has_toolchains/external_tools_ready=true`；完整 payload 可达；只能由 `--artifact-profile agent` 产出；字节与 aarch64 installer 内嵌的 x86_64 副本一致（Control 安装时现场导出的本机架构包内容等价、版本号/日期相同，但为现场重新封装） |
| `inferbench-agent-aarch64-<version>-<date>.tar.gz` | Linux `aarch64` | 同上（完整独立 aarch64 Agent，不因 ARM 而只装最小运行面） | 同上（arch=aarch64）；字节与 x86_64 installer 内嵌的 aarch64 副本一致（Control 安装时现场导出的本机架构包内容等价、版本号/日期相同，但为现场重新封装） |
| `inferbench-agent-skills-<version>.zip` | 全平台 | 纯文本 HTTP-first Skills 包：全部 11 个 Skills、运行时 `.agents/AGENTS.md`、`tool_contract.json` 与 `manifest.json`（不含 `.whl` 或任何二进制） | 零 CLI 远程 Agent 接入（Claude Code / Codex / Cursor / 脚本） | `verify_release_skills.py` 逐字节校验与仓库 tag 快照一致；无 `.whl`/二进制 |
| `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`（可选，`BUILD_MACOS_RELEASE=true`） | macOS `arm64`（Apple Silicon） | 离线分析包：便携 Python 3.14、`pydantic`/`jinja2`、`bin/inferbench`、`inferbench-analysis`/`inferbench-loadgen`/`inferbench-observability`/`inferbench-qa`/`inferbench-topology` 5 个 Skills、运行时 `.agents/AGENTS.md`、`deploy/k8s/` | 文件名匹配 `inferbench-analysis-macos-arm64-<version>-\d{8}\.tar\.gz`；manifest `schema=inferbench.analysis-bundle.v1`、`platform=macos`、`arch=arm64`；真实 `analyze` / `warehouse migrate/ingest/inspect` 冒烟；无 Linux 安装脚本、无 systemd 模板 |
| `SHA256SUMS` | 全平台 | 全部资产的 SHA-256 清单 | `sha256sum --check SHA256SUMS` 全部 OK；资产集合无遗漏、无多余 |

## 2. 平台与用途速查（Release Note 必须逐包列明）

- **跨平台 Python 包（2 个）**：sdist 与 wheel 适用于任意 Python >=3.12 环境；wheel 的四个 extras 分别覆盖控制面、节点代理、离线分析、开发/测试；两者都**不是**气隙全功能包。
- **Linux x86_64（2 个）**：canonical 统一 installer（内嵌 aarch64 完整 Agent）+ 完整独立 Agent。
- **Linux aarch64（2 个）**：canonical 统一 installer（内嵌 x86_64 完整 Agent）+ 完整独立 Agent。两类角色 × 两架构共 4 个 `.tar.gz`，没有 offline-kit/control 角色资产。
- **Linux 全平台种子语义**：任一架构 Control installer 安装后自动预置 x86_64 与 aarch64 完整 Agent 包，可离线 `deploy-agent` 异构节点；内嵌另一架构的原始归档是 released standalone Agent 的字节拷贝，不解包重压；本机架构归档由安装器在安装时从完整 payload 现场导出（版本号/日期与内嵌包一致），并按目标版本校验两架构覆盖。
- **Apple Silicon macOS（1 个，可选）**：`BUILD_MACOS_RELEASE=true` 时构建；仅离线分析 + 本机 Docker Desktop K8s 仿真宿主，不含原生控制面或 launchd/systemd。
- **纯文本 Skills 包（1 个）**：`inferbench-agent-skills-<version>.zip`，与 Python wheel 完全解耦，携带全部 11 个 Skills、`.agents/AGENTS.md`、`tool_contract.json` 与 `manifest.json`。
- **校验清单（1 个）**：`SHA256SUMS`，覆盖实际发布的 7 或 8 个分发文件。

## 3. 发布前终检命令

以下第 1–2 项是默认必跑门禁；第 3–5 项属于 Docker / QEMU / Kubernetes 运行态重型校验，仅在用户明确要求后执行，执行后按 `SKILL.md` 约定向 `var/verification-state/inferbench-qa.jsonl` 追加记录。

```bash
# 1) 资产集合与完整性
(cd release-assets && sha256sum --check SHA256SUMS)
for archive in release-assets/*.tar.gz; do tar -tzf "$archive" >/dev/null; done

# 2) 逐包内容 / 构建门禁（CI 已执行，定位回归时复用）
# 2) 逐资产验包与单元回归
bash .github/scripts/verify_cross_arch_agent_delivery.sh \
  --installer release-assets/inferbench-installer-x86_64-<version>-<date>.tar.gz \
  --agent release-assets/inferbench-agent-x86_64-<version>-<date>.tar.gz \
  --agent release-assets/inferbench-agent-aarch64-<version>-<date>.tar.gz
bash .github/scripts/verify_cross_arch_agent_delivery.sh \
  --installer release-assets/inferbench-installer-aarch64-<version>-<date>.tar.gz \
  --agent release-assets/inferbench-agent-x86_64-<version>-<date>.tar.gz \
  --agent release-assets/inferbench-agent-aarch64-<version>-<date>.tar.gz
pytest -q tests/inferbench/test_release_workflow.py \
  tests/inferbench/test_artifact_profiles.py \
  tests/inferbench/test_full_platform_agent_bank.py \
  tests/inferbench/test_macos_analysis_bundle.py tests/inferbench/test_offline_kit_builder.py \
  tests/inferbench/test_self_extracting_installer.py tests/inferbench/test_dsh_closed_loop.py

# 3) 仅在用户明确要求后：干净环境冒烟（Linux canonical 统一 installer 或完整 Agent）
#    - wheel: venv 安装后 inferbench --version 与 import metadata 校验
#    - canonical installer: 解压后执行 deploy/install-inferbench.sh --kit-tar <archive> --mode all
#      随后 inferbench doctor --strict（6/6 PASS）且 agent-packages 两架构完整包均非空
#    - 独立完整 Agent: deploy/bootstrap-agent.sh --kit-tar <archive> --mode agent ...
#    - macOS 分析包: ./bin/inferbench --version + analyze + warehouse migrate/ingest/inspect

# 4) 仅在用户明确要求后：真实 Docker 隔离验收（CI 对应 offline-install-smoke job）
INFERBENCH_INSTALLER_ARCHIVE="$PWD/release-assets/inferbench-installer-x86_64-<version>-<date>.tar.gz" \
INFERBENCH_AGENT_ARCHIVE="$PWD/release-assets/inferbench-agent-x86_64-<version>-<date>.tar.gz" \
  bash .github/scripts/verify_installer_docker.sh

# 5) 仅在用户明确要求后：本地 Docker Desktop Kubernetes 真实安装包验收
INFERBENCH_INSTALLER_ARCHIVE="$PWD/release-assets/inferbench-installer-aarch64-<version>-<date>.tar.gz" \
  bash deploy/k8s/verify-installer-k8s.sh
```

`.github/scripts/verify_installer_docker.sh` 在独立 Docker 网络创建 3 个 Ubuntu 24.04 容器：控制面容器安装 canonical x86_64 installer 后，先断言控制面 auto-seeded 的两架构完整包存在于目录并同时被 `GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 列出（此时尚未上传任何包），再验证 all-in-one、SSH `ssh-test`/`deploy-agent` 和独立完整 Agent 容器加入。脚本最终断言 3 节点全 `online`、各自架构正确、每台容器 `doctor --strict` 与 service 状态通过；只在自建 Docker 资源内运行，不读写 kubeconfig。

`deploy/k8s/verify-installer-k8s.sh` 以 `INFERBENCH_INSTALLER_ARCHIVE` 接收 canonical installer，同目录存在 `SHA256SUMS` 时先核对摘要，构建镜像时再校验完整 SHA-256；在自建隔离 namespace 中验证独立 control+agent 与 all-in-one 两种拓扑，canonical 模式要求 `doctor --strict` 6/6 `PASS` 且两架构 Agent 种子齐全：内嵌 opposite 包文件名/size/SHA-256 与安装包内嵌字节一致，本机架构包由 installer 现场导出、文件名版本号/日期与 installer 一致且 Pod 内哈希与 API 记录一致，kits 中不得出现 `inferbench-installer-*.tar.gz`（legacy `.run` 用 `INFERBENCH_RUN_INSTALLER` 兼容）。脚本退出时清理自身 namespace/镜像/临时目录，运行前必须确认 kube context 归属。

CI 分两阶段复刻 Release：`linux-agents` 在 x86_64 与原生 `ubuntu-24.04-arm` 分别构建独立完整 Agent；`offline-install-smoke`（x86_64）与 `linux-installer-arm64-e2e`（原生 ARM64）消费两架构 Agent 构建两种 canonical installer，先由静态脚本验证内嵌字节完全一致，再分别运行 Docker smoke 与 `--network=none` ARM64 E2E。`cross-arch-agent-e2e` 在 x86_64 host 安装 QEMU binfmt 后真实运行两类架构容器，通过 `deploy/verify-cross-arch-agent.sh` 验证 x86_64 Control→aarch64 Agent 与 aarch64 Control→x86_64 Agent 两个方向：seed→API list→deploy→online→doctor；不能以 mock 或同架构替代。

## 4. 常见回归点

- 新增/改名 Release 资产时，必须同步更新 `.github/workflows/release.yml` 的 canonical asset-set verifier、`SHA256SUMS` 生成、`publish_release_assets.py` 调用、本表、`docs/deployment.md`、`installation-scenario-matrix.md` 与 `.github/scripts/release_notes.py`。
- Release 只发布两架构 canonical installer/integrated full Agent `.tar.gz`、macOS 分析包、wheel/sdist 与 `SHA256SUMS`；不得重新引入 `.run`、offline-kit 或独立 control 发布步骤。`build-kit --emit-run`/legacy 默认模式仅是本地开发兼容，不是 release profile。
- wheel/sdist 不携带 `.agents/skills/`、便携运行时或工具链；不要用 `doctor --strict` 6/6 作为二者的发布门禁。
- 修改 `deploy-agent` 的远程命令构造时，必须同时通过 `test_ssh_node_deployer.py` 的安装包解析/命令单测与 `offline-install-smoke` 真实 Docker 冒烟；控制面本机 CLI 的 `INFERBENCH_CONTROL_URL` 常是 `127.0.0.1`，不能直接作为远端节点的控制面地址。
