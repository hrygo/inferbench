# 全平台 Agent 保障与制品裁剪重构 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 后续每个 Release 必带完整 x86_64/aarch64 Agent，两个架构的统一 installer 各自内嵌另一架构的完整 Agent，使任一 Control 可离线纳管异构节点；同时以 P1 卫生裁剪降低重复运行时体积。

**Architecture:** `ArtifactProfile` 统一命名/manifest/quickstart；原生 arch Job 先产出两个 canonical Agent，再由原生 arch 的 installer 以原字节嵌入 opposite Agent 和 `agent-packages/SHA256SUMS`；`install-control.sh` 校验并种子化两架构包；Linux/macOS 共用纯函数裁剪策略。

**Tech Stack:** Python 3.12+、pytest/unittest、tarfile、Bash、Docker/QEMU（跨架构验收）、GitHub Actions。

**Spec:** `docs/superpowers/specs/2026-12-23-artifact-package-refactor-design.md`

## Global Constraints

- **不得删除、合并掉或弱化任一架构的完整独立 Agent 包。** 目标 release 是 8 资产：installer x86_64/aarch64 各1、agent x86_64/aarch64 各1、macOS bundle、wheel、sdist、`SHA256SUMS`。
- **异构 Control 必须开箱可用**：installer 本机架构以自身充当 Agent 包，另一架构完整 Agent 归档必须内嵌；安装后无需联网、原发布目录或手工上传即可部署两种架构。
- 不改 v1.3.0 资产；不发布 `.run`；仍保留 `.tar.gz`；本次不做 P2 SGLang 删减和 P3 xz/zstd。
- P1 不删许可证、README、首方业务、`evalscope/benchmarks`、`numpy/testing`；只按精确规则删 runtime 非运行组件与第三方 `test/tests`。
- 沿用工作区未提交改动；不要 destructive git。worktree 实施遵守 `.worktrees/` + `wt`。文本 UTF-8 LF 无 BOM，受控模块 LOC 上限与 clean architecture 门禁不破坏。
- TDD：每 Task 先失败测试→最小实现→定向测试/ruff→只 `git add` 指定文件→提交。命令中的 `.venv` 指主仓绝对 `.venv`；worktree 用其绝对路径。

## File Structure

| 文件 | 责任 |
|---|---|
| `inferbench/adapters/packaging/payload_policy.py`（新） | 纯函数 `is_pruned_payload_path(str)->bool` |
| `inferbench/adapters/packaging/artifact_profiles.py`（新） | `ArtifactProfile`、`ARTIFACT_PROFILES`、发布架构集合 |
| `offline_kit_builder.py` | P1 接入、profile 直接输出、embed/validate Agent、manifest 字段 |
| `macos_analysis_builder.py` | 复用 P1 |
| `inferbench/interfaces/cli/{main,cmd_kit}.py` | `--artifact-profile`、`--embedded-agent-archive ARCH=PATH` |
| `deploy/install-control.sh`、`deploy/install-inferbench.sh` | 从解压根发现并校验 bank、严格失败、双架构 seed |
| `tests/inferbench/test_artifact_payload_policy.py`、`test_artifact_profiles.py`、`test_full_platform_agent_bank.py`（新）及 builder/macOS/release workflow 测试 | 单测/集成/发布契约 |
| `.github/workflows/{ci,release}.yml`、`.github/scripts/{release_notes.py,verify_installer_docker.sh}`、new/updated cross-arch verifier | 两阶段构建、双架构验包、8 资产 inventory、异构 smoke |
| README、CONTRIBUTING、AGENTS、docs/deployment、deploy/EGM、Skills 与同步测试 | 只更新发布/安装契约，不改业务语义 |

## Review Focus

1. **Agent 完整性**：测试必须实际打开内嵌 tar，断言含 runtime、pydeps、toolchains、Skills、LICENSE，manifest `role=agent`、目标 arch，SHA 等于独立 release 的 Agent；只数文件/只看名字不算。
2. **双架构而非双文件**：x86 Control 最终包目录/API 必须同时有有效 x86 与 arm 包；arm Control 同时有 arm 与 x86；拒绝只有两个同架构文件或无效 manifest。
3. **原字节一致**：`tar.add` 内嵌已构建 Agent，不得解包再打包；builder 校验 SHA，Control seed 校验 `SHA256SUMS`，损坏必须失败。
4. **P1 反例**：`evalscope/benchmarks`、`numpy/testing`、`test_*.py` 留在包内；不能广删含 test 的 substring。
5. **旧兼容与发布边界**：默认 offline-kit、`--emit-role-archives`、`--emit-run` 仍只作本地回归；不要把旧控制角色包误称满足发布不变量。release 只接受新 installer/agent。

---

### Task 1: 共享裁剪策略

**Files:** Create `inferbench/adapters/packaging/payload_policy.py`, `tests/inferbench/test_artifact_payload_policy.py`.

- [ ] 1.1 表驱动测试 `is_pruned_payload_path`。True 例：`runtime/lib/python3.14/ensurepip/__init__.py`、`.../site-packages/pip/__main__.py`、`.../site-packages/pip-26.3.dist-info/METADATA`、`.../idlelib/idle.py`、`.../pydoc_data/topics.py`、`.../tkinter/__init__.py`、`.../turtle.py`、`runtime/lib/tcl9.0/init.tcl`、`runtime/lib/tk9.0/tk.tcl`、`runtime/lib/libtcl9.0.dylib`、`runtime/bin/pip`、`runtime/lib/python3.14/lib-dynload/_tkinter.cpython-314-x86_64-linux-gnu.so`、`toolchains/_runtime/lib/python3.13/site-packages/pip/_vendor/__init__.py`、`toolchains/evalscope/numpy/tests/test_core.py`、`toolchains/sglang_bench/sglang/test/test_utils.py`、`pydeps/foo/tests/test_client.py`。False 例：`runtime/lib/libpython3.14.so.1.0`、`runtime/lib/python3.14/os.py`、`toolchains/evalscope/evalscope/benchmarks/gpqa.py`、`toolchains/evalscope/numpy/testing/_private/utils.py`、`toolchains/evalscope/pydantic/test_models.py`、`inferbench/foo/tests/test_src.py`、`docs/benchmarks.md`、`pydeps/pydantic/fields.py`、`toolchains/evalscope/README.md`。
- [ ] 1.2 跑 `.venv/bin/python -m pytest -q tests/inferbench/test_artifact_payload_policy.py`，确认失败后再实现。
- [ ] 1.3 实现 `PurePosixPath` 路径规则：拒绝绝对/穿越/空路径；只处理 `runtime/`、`pydeps/`、`toolchains/`。识别 `runtime/`、`toolchains/_runtime/` 下 `bin/pip*`，`lib/` 的 `tcl*`/`tk*`/`itcl*`/`thread*` 或 `libtcl*`/`libtk*`/`libitcl*`/`libthread*`，`lib/pythonX.Y/` 的 `ensurepip`、`idlelib`、`lib2to3`、`pydoc_data`、`tkinter`、`turtledemo`、`turtle.py`、`site-packages/pip`、`site-packages/pip-*`、`lib-dynload/_tkinter*`。对捆绑根下 `parts[:-1]` 精确匹配 `test`/`tests` 才剔除。
- [ ] 1.4 跑定向测试 + `.venv/bin/ruff check ...`，提交 `refactor(packaging): add shared payload pruning policy`。

### Task 2: Linux/macOS 接入 P1

**Files:** Modify `offline_kit_builder.py` extra-tree loop (~421–434)、`macos_analysis_builder.py::_add_tree` (~348–356)；extend `test_offline_kit_builder.py`、`test_macos_analysis_bundle.py`。

- [ ] 2.1 新集成测试在 tmp 造 `runtime/bin/python3`、`runtime/lib/python3.14/os.py`（保留）、`runtime/lib/python3.14/ensurepip/__init__.py`、`.../site-packages/pip/__main__.py`、`toolchains/_runtime/lib/python3.13/ensurepip/__init__.py`、`toolchains/evalscope/evalscope/benchmarks/demo.py`（保留）、`toolchains/evalscope/numpy/tests/test_core.py`、`numpy/testing/_private/utils.py`（保留）、`pydeps/demo/core.py`（保留）、`pydeps/demo/tests/test_core.py`；真跑两种 builder，断言 tar 成员与 manifest files/count 同步，头文件仍保留。
- [ ] 2.2 确认失败；在 extra-tree 写入前 `if is_pruned_payload_path(rel): continue`；macOS `_add_tree` 对 `f"{prefix}/{rel}"` 同样过滤且计数只算实际写入。不要过滤首方 `include_paths`。
- [ ] 2.3 跑 policy、offline builder、macOS、self-extracting 回归与 ruff；提交 `refactor(packaging): prune non-runtime payload from release bundles`。

### Task 3: Profile 与内嵌跨架构 Agent

**Files:** Create `artifact_profiles.py`、`tests/inferbench/test_artifact_profiles.py`；modify `offline_kit_builder.py`；extend `test_offline_kit_builder.py`。

- [ ] 3.1 先写失败测试：
  - `ARTIFACT_PROFILES` 字段匹配 spec §4.1，`ROLE_ARCHIVE_SPECS` 仍导出 `all/control/agent`。
  - `builder.build(arches=("x86_64",), output_dir=tmp, profile="agent", ...)` 只产 `inferbench-agent-x86_64-<date>.tar.gz`，manifest `role=agent`、`kit=inferbench-agent`、`installer_script=deploy/bootstrap-agent.sh`，quickstart 包含 `--kit-tar` 且无 `.run`。
  - `builder.build(arches=("x86_64",), profile="installer", embedded_agent_archives={"aarch64": arm_agent_path}, ...)` 只产 installer；tar 内 `agent-packages/aarch64/<arm-name>` 字节与 `arm_agent_path` 完全相同；`agent-packages/SHA256SUMS` 可被 `sha256sum -c` 验证；manifest `role=all`、`kit=inferbench-installer`、`installer_script=deploy/install-inferbench.sh`，`agent_packages` 记录 self arch=x86_64 与 embedded arch=aarch64/path/sha256/size。
  - x86 installer 缺 arm 映射、给同 arch 映射、重复/非法 arch、传入非 agent role 或缺工具链的 tar，均抛 `ValueError` 且不留下最终 installer。arm installer 对称。
- [ ] 3.2 跑新测试确认失败。
- [ ] 3.3 实现 `artifact_profiles.py` 与 builder 参数 `profile: str="offline-kit"`, `embedded_agent_archives: Mapping[str,Path] | None=None`；profile 驱动的 archive 名、quickstart、manifest 复用现有角色模板；`BuiltKitArtifact` 增加 `profile` 与 `embedded_agents`（默认兼容）。
- [ ] 3.4 实现安全嵌入：
  - `profile=installer` 要求在固定 `LINUX_RELEASE_ARCHS=("x86_64","aarch64")` 中恰提供 `set(...) - {arch}` 的映射；先用 tarfile 打开候选 Agent，验证安全成员/UTF-8/control 必需文件/`role=agent`/`arch`/工具链完整性与 `bundled_tool_problem`，再用 `sha256_file` 计算；不能仅按文件名信任。
  - 写完主 payload 后 `tar.add(agent_path, arcname=f"agent-packages/{a}/inferbench-agent-{a}-{date}.tar.gz")`，生成 `agent-packages/SHA256SUMS`（相对路径两空格 filename，LF）并加入 manifest；`_verify_archive_extracts_cleanly` 后另校验 SHA 与 manifest。直接 profile 不先生产/遗留 offline-kit，亦不调用嵌套解压重压。
  - 对 `installer`/`control` 继续做 control-plane 必需文件校验；默认 offline-kit 与旧 `build_role_archive` 输出保持回归兼容。
- [ ] 3.5 跑 `test_artifact_profiles.py`、builder、self-extracting 回归、ruff；提交 `feat(packaging): build installers with opposite-architecture agent packages`。

### Task 4: build-kit CLI

**Files:** `inferbench/interfaces/cli/{main,cmd_kit}.py`；extend `test_cli_and_skills.py`、`test_self_extracting_installer.py`。

- [ ] 4.1 先写 parser/命令测试：`--artifact-profile {offline-kit,installer,control,agent}` default offline-kit；`--embedded-agent-archive ARCH=PATH` 可重复。mock prepare runtime/deps 跑 `build-kit --artifact-profile agent --arch x86_64 --external-tools none` 得到 agent tar；跑 `--artifact-profile installer --arch x86_64 ... --embedded-agent-archive aarch64=<fixture>` 输出 JSON `embedded_agents`、只取 installer 路径、tar 内嵌套存在。缺 opposite 映射、映射 arch 重复或与 profile 冲突时报错且 output dir 不残留最终 tar。非默认 profile 与 `--emit-role-archives`/`--emit-run` 互斥。
- [ ] 4.2 确认失败；加 parser 选项，早校验后把 `profile`/解析后的 mapping 传入两处 `builder.build`；JSON artifacts 增加 `profile`, `embedded_agents`。默认与旧 flags 测试保持通过。
- [ ] 4.3 定向测试 + ruff；提交 `feat(cli): build release agents and self-contained installers`。

### Task 5: Control 安装时校验并种子化全平台 Agent

**Files:** `deploy/install-control.sh`、`deploy/install-inferbench.sh`；create `tests/inferbench/test_full_platform_agent_bank.py`，必要时在现有 installer shell 测试补充。

- [ ] 5.1 先写失败测试/契约：用临时 extracted root 构造 `agent-packages/SHA256SUMS` + x86/arm 假包与 profile installer manifest，验证 seed 后 `INFERBENCH_AGENT_PACKAGES_DIR` 两 arch 都存在且规范文件名；篡改字节、缺一个 arch、SHA256SUMS 含 `../`/绝对路径时非零退出；仅 agent 的 legacy root 不触发新发布严格性。可把种子化 shell 函数提取到 `deploy/lib/agent-package-bank.sh` 并由 install-control source，测试直接 `bash` source 调函数；若选择此结构，确认 `deploy/` 已在 kit allowlist 中、新库会被打包并纳入 `bash -n`。
- [ ] 5.2 实现：从 `${BASH_SOURCE[0]}` 得 extracted root，而非 archive 的 `dirname`；检测 manifest/profile installer 时设 `INFERBENCH_REQUIRE_AGENT_BANK=1`。用 `sha256sum -c` 在 bank 目录校验全部项并拒绝越界路径；用已有 `seed_agent_package_file` 原子写入 `AGENT_KITS_DIR`。本机架构由 `INFERBENCH_INSTALLER_PATH` 自身 seed；跨架构从 `agent-packages/<arch>/` seed。严格模式下两者缺任一架构或校验失败即 `exit 1`，不得 WARN 后继续。清理临时 root 后包仍在。
- [ ] 5.3 验证 `service.list_agent_packages()`/`ssh_deployer` 从 kits 对两架构文件名识别出 `arch=x86_64/aarch64` 且指向存在文件；无需改 API 路由。若现有 arch 推断仅靠文件名，测试必须锁定 canonical 内嵌文件名保留 arch。
- [ ] 5.4 跑新测试、bash -n、相关 installer 单测；提交 `fix(deploy): seed complete cross-architecture agent packages on control`。

### Task 6: CI/Release、跨架构验收与 8 资产消费链

**Files:** `.github/workflows/{ci,release}.yml`、`.github/scripts/{verify_installer_docker.sh,release_notes.py}`、新 `.github/scripts/verify_cross_arch_agent_delivery.sh`（名可固定如下）、`tests/inferbench/test_release_workflow.py`、`test_agent_skills_sync.py`。

- [ ] 6.1 先更新 workflow/release_notes 测试并确认失败：Release 先有 x86_64/aarch64 两阶段 agent artifacts，再有 installer Job `needs` 两 agent；installer 构建命令含 `--artifact-profile installer` 与 opposite `--embedded-agent-archive`；上传矩阵恰为四 Linux 文件；最终资产清单8个，拒绝 offline-kit/control/agent-only旧契约缺任一 arch。`release_notes.describe_asset` 对新 installer/两 Agent均描述正确，旧 offline-kit/control 名不被 render。
- [ ] 6.2 修改 release.yml：阶段 A 原生 arch matrix 构建 `--artifact-profile agent`，上传 `release-agent-<arch>`；阶段 B 原生 arch matrix 下载两 Agent，选 opposite 路径构建并验证 installer（内嵌 tar list、SHA256SUMS、manifest、无 `.run`），上传；汇总/发布校验四 Linux + macOS + wheel + sdist + SHA256SUMS 恰8；保持 pinned action、provenance/attestation 与 SHA256SUMS 生成不弱化。
- [ ] 6.3 `ci.yml` x86/ARM E2E 同步为 canonical installer + standalone agent 对，synced validations 不能只找旧 offline-kit。重构 `verify_installer_docker.sh` 使用 canonical installer/agent：普通 smoke 的 x86 Control 安装后断言 `$AGENT_KITS_DIR`/`inferbench api agent-packages` 同时有 x86_64、aarch64 的完整包。
- [ ] 6.4 新跨架构 E2E：用既有 ARM 容器/QEMU 能力搭 mixed-arch 场景，至少跑通两方向 `x86_64 Control → aarch64 Agent` 与 `aarch64 Control → x86_64 Agent` 的 seed→list→deploy→online/doctor PASS。若 GitHub 原生 Job 无法直接混合，使用 `docker run --platform` + QEMU binfmt 的明确准备步骤；脚本非零失败，不用 mock 代替实际目标二进制执行。记录实际 CI URL。
- [ ] 6.5 简化 `release_notes.py`：仅识别 canonical installer/agent（x86_64/aarch64）、macOS、wheel、sdist；描述 installer 含 runtime/P1 与跨架构完整 Agent、Agent 为完整独立安装包；8 行 inventory；更新 workflow tests fixtures。
- [ ] 6.6 文档/Skills 全量同步：用 `rg` 改旧4角色发布指引为 installer+agent 双架构；明确 Control 通过已安装的两架构 Agent 包纳管异构节点，不再指引下载单独 control/offline-kit 做生产分发；`.agents/skills/inferbench-{init,fleet,qa,operator,analysis}/**`、README、docs/deployment、deploy/EGM、AGENTS.md 与同步测试一致。跑 bash -n + 定向测试；提交 `ci(release): ship all-platform agents with cross-arch installers`。

### Task 7: 全量验证与如实量化

- [ ] 7.1 本地 `.venv/bin/ruff check .`、`.venv/bin/pytest -q`、bash -n、node --check；记录计数。P1 反例和 Agent bank 篡改/缺 arch 测试均通过。
- [ ] 7.2 推送 PR，等待全部 CI 绿；收集 Docker smoke、mixed-arch 两方向、ARM64 双引擎 E2E、3.12/3.13 tests、wheel/sdist 构建证据。未通过则不声称完成；按失败层修最小范围并重跑。
- [ ] 7.3 从该 PR/未发布构建下载四 Linux 资产与 macOS，计算各资产大小、与 v1.3.0 对比、验证 agent pair独立完整、每个 installer 内嵌 opposite SHA一致；在 PR 描述实际数字，不用旧 6 资产预测。P1 预期单包量级仍为 x86 offline kit ~175.6 MB、macOS ~22.4 MB；installer 因新增跨架构 Agent 会变大，净收益以实测为准。
- [ ] 7.4 任何跨架构 E2E 失败时不得以“包已上传/测试仅同构通过”替代；保留失败证据，修复 seed/选择/解包/运行或回退对应变更。最终 PR 列出未解决风险（如 QEMU 性能仅影响测试时长、P2/P3 未做）。
- [ ] 7.5 本轮方案阶段不执行以上生产代码改动；用户批准后才在新 worktree 开工。合并后按仓库规则清理 worktree/分支并 update docs/release。

---

## 实施门槛

目标资产由上一版错误提案的 6 个改为 **8 个**，并新增跨架构 Agent 内嵌/seed/E2E 工作。必须先得到用户对“保留两个独立 Agent、每个 installer 自带 opposite 完整 Agent、发布只保留 installer+agent”的确认，未批准前不修改生产代码、不发布 Release。
