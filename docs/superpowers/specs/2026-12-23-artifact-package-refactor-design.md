# 制品包全平台 Agent 保障与运行时裁剪重构设计

- 日期：2026-12-23
- 状态：待确认；仅定义目标设计，不表示代码或 Release 已变更。
- 适用范围：后续版本的制品构建与 GitHub Release；不回写 v1.3.0 已发布资产。

## 1. 约束修正与结论

Control Plane 负责向异构算力节点分发 Agent：x86_64 Control 必须能安装 aarch64 节点（Ascend），aarch64 Control 也必须能安装 x86_64 节点（Hygon）。**上一版“每架构只留一个 installer、删除独立 agent 包”的 6 资产 P0 方案作废。**

源码核对还发现：`deploy/install-control.sh::seed_agent_kits` 虽然会扫描 `x86_64`/`aarch64`，但单独安装某个架构的角色归档时，归档内只有本机架构的一份全功能负载，没有另一个架构的完整 Agent 包。因此“只发布本机 Agent”或“由用户离线另外上传”都不能作为新版发布契约。

MECE 实测中关于 **P1 运行时卫生裁剪** 的数据与结论仍有效；本次把 P0 改为：**发布 8 个资产，强制保留全平台完整 Agent，并让每个统一 installer 自包含另一架构的 Agent**。

## 2. 不可破坏的发布不变量

1. **Agent 全平台常驻**：每次 Release 必须同时发布完整、可独立安装的
   - `inferbench-agent-x86_64-<date>.tar.gz`
   - `inferbench-agent-aarch64-<date>.tar.gz`
   两者都是全功能包，不得降级成只含二进制/增量，不得只在某个 installer 内嵌套而取消独立发布。
2. **异构部署开箱即用**：每个 Linux 发布 installer 都能独立完成本机 control/all 安装，并让安装后的 Control Plane 在**不联网、不要求另下资产、不手工上传**的条件下，为目标架构 `x86_64` 和 `aarch64` 都提供完整 Agent 包。
3. **同源字节**：installer 内嵌的跨架构 Agent 必须与同次 Release 的独立 Agent 资产逐字节相同（SHA-256 相同），同版本、同清单、同安装脚本。
4. **角色仍为全功能统一负载**：不为减重删掉某角色的 Control/Web/分析/证据仓/Skills 能力；减重只通过安全的运行时卫生规则完成。
5. **失败要显式**：发布包缺少跨架构 Agent、清单架构不符或摘要不符时必须构建失败；安装时 bank 损坏必须失败，不得静默退化成只有本机架构。

## 3. 目标 Release 资产（8 个）

| 资产 | 数量 | 说明 |
|---|---:|---|
| `inferbench-installer-x86_64-<date>.tar.gz`、`inferbench-installer-aarch64-<date>.tar.gz` | 2 | 各架构唯一统一 installer；支持 `--mode all|control|agent` |
| `inferbench-agent-x86_64-<date>.tar.gz`、`inferbench-agent-aarch64-<date>.tar.gz` | 2 | 强制的全平台完整独立 Agent 包 |
| macOS ARM64 analysis bundle | 1 | 保持现有用途 |
| wheel、sdist | 2 | 保持现有用途 |
| `SHA256SUMS` | 1 | 覆盖上述全部资产 |

不再发布独立的 `offline-kit` 与 `control` Release 资产；统一 installer 已覆盖其安装能力。本地开发仍可构建 offline-kit/角色包，但不作为发布资产或跨平台 Control 交付物。

## 4. 目标架构

### 4.1 `ArtifactProfile`：单一事实源

新增 `inferbench/adapters/packaging/artifact_profiles.py`，固定前缀、manifest 字段和安装入口：

| profile | prefix | `role` | `installer_script` |
|---|---|---|---|
| `offline-kit` | `inferbench-offline-kit` | 无 | 无（本地构建兼容） |
| `installer` | `inferbench-installer` | `all` | `deploy/install-inferbench.sh` |
| `control` | `inferbench-control` | `control` | `deploy/install-control.sh` |
| `agent` | `inferbench-agent` | `agent` | `deploy/bootstrap-agent.sh` |

`ROLE_ARCHIVE_SPECS` 从该表派生并保留 `all/control/agent` 键。`OfflineKitBuilder.build(..., profile=..., embedded_agent_archives=...)` 直接由 staging 写出目标 profile，不再先生成 offline-kit 再整包解压。

### 4.2 全平台 Agent 的携带方式

统一 installer 从 staging 直接生成：

```text
inferbench-installer-x86_64-<date>.tar.gz
├── ...完整 x86_64 统一负载（本机 installer/control/agent 能力）...
├── QUICKSTART.md
├── kit_manifest.json
└── agent-packages/
    ├── SHA256SUMS
    └── aarch64/inferbench-agent-aarch64-<date>.tar.gz

inferbench-installer-aarch64-<date>.tar.gz
├── ...完整 aarch64 统一负载...
└── agent-packages/
    ├── SHA256SUMS
    └── x86_64/inferbench-agent-x86_64-<date>.tar.gz
```

- 本机 arch 的 Agent 能力由 installer 自身提供：现有 Docker smoke 已验证 Control 可把 `inferbench-installer` 归档作为 Agent installer package 上传并部署本机架构节点。manifest 必须显式声明这一能力。
- 另一架构的完整独立 Agent 归档由同次 release set 先构建，再原字节嵌入 installer；不在包内重新压缩、改写 manifest。外层 gzip 对内层已压缩数据几乎无收益，但保留原字节是摘要一致性的最直接保障。
- `agent-packages/SHA256SUMS` 记录内嵌归档相对路径的 SHA-256；manifest 增加 `agent_packages` 列表（arch、path、sha256、size_bytes，及本机架构 `self` 说明），构建器校验内嵌 agent 的 manifest `role==agent`、`arch`、完整必需工具链与摘要。
- 禁止只嵌入可执行文件、pydeps 子集或另一架构的工具链片段；内嵌成员必须是完整 canonical Agent 归档。

### 4.3 构建与 CLI

- `build-kit --artifact-profile agent` 生成同次构建的独立全功能 Agent 归档。
- `build-kit --artifact-profile installer --embedded-agent-archive ARCH=PATH` 生成统一 installer；可重复传参。发布模式必须且只能包含“除自身架构外的所有支持架构”，一个都不能少；路径可来自另一原生构建 Job 的产物。
- `build-kit --artifact-profile installer` 缺跨架构包、重复 arch、JSON/quickstart/manifest 显示不完整时在写最终输出前失败。
- 本地默认 `build-kit`、`--emit-role-archives`、`--emit-run` 与 `build_role_archive()` 保留开发/回归兼容，不把它们视为可发布的全平台 Control 包。发布与验收只接受新的 installer/agent 对。

### 4.4 Control 接收与种子化

`deploy/install-control.sh` 从**解压后的包根**定位 `agent-packages/`（不能只看外部 `--kit-tar` 文件所在目录）：

1. 安装 Control 时先校验 `agent-packages/SHA256SUMS`，摘要或路径不合法（绝对路径、`..`）则安装失败。
2. 用既有原子安全复制逻辑把内嵌跨架构 Agent 种子化到 `${INFERBENCH_AGENT_PACKAGES_DIR}` / `/opt/inferbench/kits`，保留规范文件名；本机架构继续由 installer 自身种子化。
3. 若最终目录未同时出现 `x86_64` 与 `aarch64` 的完整可识别 Agent 包，发布 installer 的安装必须非零退出并明确报缺少哪个架构，不得只打印 WARN 后声称成功。
4. `inferbench api agent-packages` 必须能看到两架构记录；`deploy-agent --arch <target>` 选中的必须是同一版本匹配目标架构的完整包。
5. 安装完成后脱离原发布目录、清空临时下载目录，Control 仍保留两架构 Agent 包；重启后仍在。

### 4.5 共享 Runtime 卫生裁剪（沿用 P1）

新增纯函数 `inferbench/adapters/packaging/payload_policy.py::is_pruned_payload_path(rel)`，Linux kit/installer/agent 与 macOS bundle 共用：

- 剔除捆绑 runtime 的 `ensurepip`、`pip` 包与 dist-info、pip 入口；Tcl/Tk/GUI/docs 类标准库与对应动态库；
- 剔除 `toolchains/`、`pydeps/` 内目录组件精确为 `test`/`tests` 的第三方测试内容；
- 保留 `evalscope/benchmarks/`、`numpy/testing/`、`test_*.py`、许可证、README、首方业务文件与头文件；
- 过滤发生在 tar 成员加入前，manifest `files/file_count` 与实际归档一致。

P1 相对 v1.3.0 的实测收益仍是 x86 offline-kit 195.68→175.60 MB（−10.26%）、macOS 29.98→22.43 MB（−25.17%）。新的跨架构 Agent 会增加 installer 体积，因此最终 Release 总大小以实施后实测为准；不能再用 407.91 MB/6 资产旧预测。

### 4.6 Workflow 与消费链

- Release Linux 构建拆为两个阶段：各原生 arch Job 先构建并上传独立完整 Agent 归档；各原生 arch Job 再下载另一架构 Agent 产物并构建自己的 installer。任务顺序由 `needs` 固定。
- 校验每个 installer 与其内嵌 Agent 摘要、两独立 Agent 完整性和四资产发布矩阵；ARM64 E2E 与 x86 Docker smoke 都改用 canonical installer/agent 对。
- Docker smoke 必须断言：x86_64 Control 安装完成后包目录和 `/v1/nodes/agent-packages` 同时含 x86_64、aarch64；aarch64 Control 同样同时含两种架构。增加实际跨架构安装验收（可用 QEMU 用户态），不再只验证同架构节点。
- `release_notes.py` 与文档只承认 8 个资产；明确 Agent 双架构必选、installer 已内嵌另一架构 Agent、无 `.run` 发布物。

## 5. 非目标

- 不删除/裁剪 SGLang 服务端代码（P2 后续）；不切换 xz/zstd（P3 后续）；不改 v1.3.0；不在 Release 发布 `.run`。
- 不改变 Control API 路由或节点选择语义；必要时仅增强包校验和错误呈现，同步契约/Skills/测试。

## 6. 验收标准

1. Release 对 x86_64/aarch64 各有一个 canonical installer，并另有 x86_64/aarch64 两个完整独立 Agent；加上 macOS、wheel、sdist、`SHA256SUMS` 共 8 资产。
2. 每个 installer 的 manifest 列出本机 self 与另一架构完整 Agent；内嵌包 SHA-256 与独立发布资产相同，架构字段正确。
3. 缺少/重复/损坏跨架构 Agent 时 build 或 install 失败关闭；Control 安装后 `agent-packages` 两架构都可查，且脱离原发布目录仍可部署。
4. x86_64 Control→aarch64 Agent、aarch64 Control→x86_64 Agent 的真实部署路径通过验收（环境允许时用 QEMU 跨架构容器；至少两方向分别验证种子化、选择、传输、目标端安装/健康检查）。
5. P1 后归档中不存在指定 runtime 非运行组件和第三方测试目录；业务反例、许可证、全部 Skills、运行所需工具链均在。
6. 原有本地构建兼容测试、Docker smoke、ARM64 双引擎 E2E、release notes/workflow/Skills 同步测试、保留文档测试全部通过。
7. 实施后记录各资产实际字节与相对 v1.3.0 的增减；如实区分“单包裁剪收益”和“新增跨架构 Agent 后的净变化”。
