# 发行资产矩阵与逐包验收

Release 工作流 `.github/workflows/release.yml` 发布的资产固定为 11 个安装/分发包 + 1 个校验清单（不再包含 `.run` 资产）。发布前核验资产集合完整、`SHA256SUMS` 可复算、角色归档与 kit 可解包，并确认每个包的平台与用途与下表一致（Release Note 也必须逐包列明平台和用途）。

## 1. 发行资产清单

| 资产 | 平台 / 架构 | 用途 | 必过验收 |
|---|---|---|---|
| `inferbench-<version>.tar.gz` | 任意 Python >=3.12 | sdist 源码包；用于二次构建/审计，不携带运行时、工具链与 Skills 目录 | 解包包含 `pyproject.toml`、`README.md`、`inferbench/**`（含 migrations、templates、web_ui、tool_contract.json）；从 sdist 重建 wheel 成功 |
| `inferbench-<version>-py3-none-any.whl` | 任意 Python >=3.12 | 纯 Python wheel；extras `control`/`agent`/`analysis`/`dev`；Python 集成/CI/自定义镜像 | `twine check --strict`；干净 venv 安装后 `inferbench --version`、版本号与 metadata 一致、`Provides-Extra` 为四个 extra；无 `app/` 顶层目录 |
| `inferbench-offline-kit-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含离线包：便携 Python、pydeps、工具链、10 个 Skills、deploy 脚本、离线分析/证据仓 | 解包核对 `kit_manifest.json` 的 `arch=x86_64`、`self_contained=true`、`has_bundled_runtime=true`、`has_pydeps=true`、`has_toolchains=true`、`external_tools_ready=true`；10 个 Skills 与关键模块齐全 |
| `inferbench-offline-kit-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上（ARM64） | 同上，`arch=aarch64` |
| `inferbench-installer-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含主安装归档（`all` 角色）：解压后执行 `deploy/install-inferbench.sh --kit-tar <archive> --mode all|control|agent`（默认 `all`） | `tar -tzf` 成功且 SHA-256 与清单一致；含 `deploy/install-inferbench.sh`、`QUICKSTART.md`、`kit_manifest.json`；Docker 中 `--mode all` 后 `doctor --strict` 6/6 + 节点 `online` |
| `inferbench-installer-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上（ARM64） | 同上 |
| `inferbench-control-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含控制面单角色归档：解压后执行 `deploy/install-control.sh --kit-tar <archive>` | `tar -tzf` 成功且 SHA-256 一致；含 `deploy/install-control.sh`、`QUICKSTART.md`；安装后控制面健康与 `dsh-client.env`（640）存在 |
| `inferbench-control-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上（ARM64） | 同上 |
| `inferbench-agent-x86_64-<date>.tar.gz` | Linux `x86_64` | 自包含 Agent 单角色归档：解压后执行 `deploy/bootstrap-agent.sh --kit-tar <archive> --mode agent ...`，可供 `agent-packages` 上传 | `tar -tzf` 成功且 SHA-256 一致；含 `deploy/bootstrap-agent.sh`、`QUICKSTART.md`；安装后本地 Agent 健康、注册为 `online`、生成 `agent.env`（600）与 `dsh-client.env`（640） |
| `inferbench-agent-aarch64-<date>.tar.gz` | Linux `aarch64` | 同上（ARM64） | 同上 |
| `inferbench-analysis-macos-arm64-<date>.tar.gz` | macOS `arm64`（Apple Silicon） | 离线分析包：便携 Python 3.14、`pydantic`/`jinja2`、`bin/inferbench`、`inferbench-analysis` + `inferbench-qa`、`deploy/k8s/` | 文件名匹配 `inferbench-analysis-macos-arm64-\d{8}\.tar\.gz`；manifest `schema=inferbench.analysis-bundle.v1`、`platform=macos`、`arch=arm64`；真实 `analyze` / `warehouse migrate/ingest/inspect` 冒烟；无 Linux 安装脚本、无 systemd 模板 |
| `SHA256SUMS` | 全平台 | 全部资产的 SHA-256 清单 | `sha256sum --check SHA256SUMS` 全部 OK；资产集合无遗漏、无多余 |

## 2. 平台与用途速查（Release Note 必须逐包列明）

- **跨平台 Python 包（2 个）**：sdist 与 wheel 适用于任意 Python >=3.12 环境；wheel 的四个 extras 分别覆盖控制面、节点代理、离线分析、开发/测试；两者都**不是**气隙全功能包。
- **Linux x86_64（4 个）**：offline kit、installer/control/agent 角色 `.tar.gz` 归档。
- **Linux aarch64（4 个）**：同上的 ARM64 版本。
- **Apple Silicon macOS（1 个）**：仅离线分析 + 本机 Docker Desktop K8s 仿真宿主，不含原生控制面或 launchd/systemd。
- **校验清单（1 个）**：`SHA256SUMS`。

## 3. 发布前终检命令

以下第 1–2 项是默认必跑门禁；第 3–4 项属于 Docker / 运行态重型校验，仅在用户明确要求后执行，执行后按 `SKILL.md` 约定向 `var/verification-state/inferbench-qa.jsonl` 追加记录。

```bash
# 1) 资产集合与完整性
(cd release-assets && sha256sum --check SHA256SUMS)
for archive in release-assets/*.tar.gz; do tar -tzf "$archive" >/dev/null; done

# 2) 逐包内容 / 构建门禁（CI 已执行，定位回归时复用）
pytest -q tests/inferbench/test_release_workflow.py \
  tests/inferbench/test_macos_analysis_bundle.py \
  tests/inferbench/test_self_extracting_installer.py \
  tests/inferbench/test_offline_kit_builder.py \
  tests/inferbench/test_dsh_closed_loop.py

# 3) 仅在用户明确要求后：干净环境冒烟（Linux）：wheel / kit / 角色归档
#    - wheel: venv 安装后 inferbench --version 与 import metadata 校验
#    - offline kit 或 installer 角色归档: 解压 deploy 脚本后执行
#      sudo bash deploy/install-inferbench.sh --kit-tar <archive> --mode all
#      随后 inferbench doctor --strict（6/6 PASS）
#    - macOS 分析包: ./bin/inferbench --version + analyze + warehouse migrate/ingest/inspect

# 4) 仅在用户明确要求后：Docker 隔离验收（CI 的 offline-install-smoke job 执行）
INFERBENCH_INSTALLER_ARCHIVE="$PWD/release-assets/inferbench-installer-x86_64-<date>.tar.gz" \
INFERBENCH_AGENT_ARCHIVE="$PWD/release-assets/inferbench-agent-x86_64-<date>.tar.gz" \
  bash .github/scripts/verify_installer_docker.sh
```

`.github/scripts/verify_installer_docker.sh` 在独立 Docker 网络中创建 3 个 Ubuntu 24.04 容器：控制面容器解压 installer 角色归档后执行 `deploy/install-inferbench.sh --kit-tar <archive> --mode all`（控制面 + 本机 Agent）；第二个容器经控制面 `upload-agent-package`、`ssh-test`、`deploy-agent` 上传并部署 installer 角色归档，部署器自动解出 `deploy/bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 安装；第三个容器解压独立 `inferbench-agent-*.tar.gz` 并执行 `deploy/bootstrap-agent.sh --kit-tar <archive> --mode agent --token-file ...` 手工加入。脚本最终断言 3 个节点全部 `online`、架构一致，且每台容器本机 `doctor --strict` 与 `inferbench-service agent status` 通过。该脚本只操作自建 Docker 资源，不读写 kubeconfig。

CI 的 `offline-install-smoke` job 会先真实执行 `build-kit --arch x86_64 --emit-role-archives --external-tools portable`，断言恰好产出 4 个可解包 `.tar.gz`（1 个 offline kit + 3 个角色归档），再运行上述 Docker 冒烟；x86_64 为 CI 原生机验证。aarch64 包仍由构建门禁、manifest、角色归档校验与 arm64 环境运行态冒烟覆盖。

## 4. 常见回归点

- 新增/改名 Release 资产时，必须同步更新 `.github/workflows/release.yml` 的 `Verify kit contents and role archives`、`SHA256SUMS` 生成、`publish_release_assets.py` 调用、本表、`docs/deployment.md` 与 `installation-scenario-matrix.md`。
- Release 只发布角色 `.tar.gz` 归档与 offline kit；不要重新引入 `.run` 构建或发布步骤。`build-kit --emit-run` 仅是本地可选兼容能力（只允许自包含 kit，`--source-only` 必须 fail-closed）。
- wheel/sdist 不携带 `.agents/skills/`、便携运行时或工具链；不要用 `doctor --strict` 6/6 作为二者的发布门禁。
- 修改 `deploy-agent` 的远程命令构造时，必须同时通过 `test_ssh_node_deployer.py` 的安装包解析/命令单测与 `offline-install-smoke` 真实 Docker 冒烟；控制面本机 CLI 的 `INFERBENCH_CONTROL_URL` 常是 `127.0.0.1`，不能直接作为远端节点的控制面地址。
