# 海光 BW1100（8×144GB）集群升级 DTK 26.10（`rock-6.4.2-V2.1.0`）分池灰度与验收详细方案

> **版本**：`v1.0` ｜ **日期**：2027-01-01 ｜ **跟踪 Issue**：`hrygo/inferbench#279` ｜ **适用范围**：6 台海光 BW1100 节点（`HG-230..HG-235`，单机 `8 × 144.0 GiB HBM3`，`gfx938` / `NMZ`，机内 `HSW` 8×8 1-hop 专用全互联）
> **宿主机目标驱动底座**：`rock-6.4.2-V2.1.0.run`（`hycu` 内核模块 + `/opt/hyhal` 用户态 HAL + `/dev/kfd` & `/dev/mkfd` 双字符设备）
> **容器层目标工具链**：`DTK 26.10`（`DTK-261000-001-0915-916`，`Python 3.12 / cp312` + `ROCm 7.2.1` + `CUDA 12.9` 兼容栈 + `RCCL 2.27.3` + 双 `aillvm` `clang-18` / `clang-22`）
> **自动化审计与证据闭环**：`InferBench` S0 驱动/固件/`mkfd` 无侵入探针与 `S0Auditor`（`PR #278`）+ 双 DTK 离线工程包（`PR #272`）

---

## 一、 执行摘要与分池 ROI 战略裁决

### 1.1 核心架构与升级原则

针对现网真实生产流量特征（24 小时 `~275M Prompt : ~4.1M Gen ≈ 66:1` 极端重预填充特征、`83.4%` 前缀缓存命中率）与现网操作系统现状（Kylin V10 `4.19.90-52.60.v2207.ky10.x86_64`，累计存在宿主机 `cgroup OOM` 与 49 个 PCIe 桥 `ACS+` / 未配 `iommu=pt` 历史欠账），升级 `DTK 26.10` 遵循四项刚性工程原则：

1. **宿主机与容器严格解耦（宿主机零 `/opt/dtk` 污染）**：宿主机**仅升级 `rock-6.4.2-V2.1.0.run` 内核驱动与 `/opt/hyhal`**，绝不在宿主机裸装或向容器挂载 `/opt/dtk`；`DTK 26.10` 用户态运行时 100% 封装在推理容器镜像内。升级后的宿主机通过 `/opt/hyhal` 同时支持 `DTK 26.10 (py3.12)` 新容器与 `DTK 26.04.1 (py3.10)` 存量容器秒级切换。
2. **合并维护窗口（“一窗双收”）**：将宿主机 `rock-6.4.2-V2.1.0` 升级与历史规划的 **`iommu=pt` 内核启动参数 + 关闭 49 桥 PCIe ACS** 合并至同一次单机物理重启窗口执行，把两次停机维护成本压缩为一次，同时打通 `DTK 26.10` 准入与跨 PCIe / 多模态 `Host → DCU` DMA 传输瓶颈。
3. **按模型产线 ROI 分池错峰推进（拒绝 6 台节点一刀切停机）**：仅对受 `DTK 26.10` 强阻塞或具有显著重预填充/多模态算子收益的节点先行升级；对当前黄金生产镜像仍锁定在 `DTK 26.04.1` 的专属节点维持原状，实现最小爆炸半径。
4. **全链路自动化门禁放行**：每台节点升级前后均强制通过 `InferBench` S0 预检（`PR #278`）自动核验 `driver_version`、`vermagic`、`mkfd_char_dev` 与 `dtk2610_ready`，并经 `warehouse ingest` 归档至 `hw_observations` 证据表。

### 1.2 集群四大模型产线分池 ROI 与排期裁决矩阵

| 模型产线 | 目标引擎与镜像基线 | DTK 26.10 依赖度 | 核心量化收益 | 风险与代价 | ROI 评级与排期裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`Qwen4-35B-A3B`** (`v2.0` 多模态 + `SlimQuant W8A8`, `4×(TP2+EP2)`) | `vLLM 0.33.0-dtk2610-py3.12` / `vllm-plugin-das 0.36.0` | **强阻塞**（`AITER` MoE + `BoltOPs` QSA + `ReplaySSM` 必选） | 线上 `66:1` 重预填充单卡有效产出从 `11.6–12.1` 跃升至 **`45–120+ tok/s/card`**（纯解码稳态峰值 **`300–545 tok/s/card`**），滑窗 `TTFT P95` 从 `119s` 压至 **`< 15s`**，PLE 驻 HBM 根治 67 次主机 OOM | 单机维护重启 `1` 次 | **极高（P0 首批在金丝雀机落地）** |
| **`GLM-5.3`** (`Channel-INT4 W4A8`, `TP8`) | `vLLM 0.28.1-ubuntu22.04-dtk2610-py3.12` | **强阻塞**（`FLASHMLA_SPARSE` 算子要求 `rock >= 6.4.2`） | 权重体积从 FP8 `704 GiB` 砍半至 **`363 GiB`**，腾出 `262K` 上下文 KV 池，原生支持 `glm47` 解析器 | 可直接复用升级后的金丝雀/次批节点 | **高（P1 随模型上线同步执行）** |
| **`Muse-Glimmer-1.5-30B`** (`+ViT + DFlash-2`, `2×[2×TP2]`) | `sglang0.5.22-ubuntu22.04-dtk2610-py3.12-sf_b075` + `#59492` 补丁包 | **非阻塞**（`PR #272` 双 DTK 套件已兼容 `26.04.1`） | 命中 BW1100 **`+150%` BF16 GEMM** 优化，50 层 ViT-G/14 编码与 `64K–128K` 冷 Prefill 预计提速 **`25%–45%`**，原生 `py3.12` 零回退债务 | 解码期受 `2.4 TB/s` 带宽限制增幅约 `5%–12%` | **中高（P1 搭金丝雀机顺风车执行双栈 A/B 实测）** |
| **`DeepSeek-V4.1-Flash-1214`** (`INT4-w4a8-engram`, `TP8·DP8·EP8`) | `sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-dpskv4` | **反向锁定 `26.04.1`**（定制 `LightOp` / `Engram Host Table` 绑定 `0.5.18`） | 容器切 `26.10` 当前为 **零/负收益**（早期 `0.5.22` 存在复读乱码问题） | 停机升级宿主机无现网收益 | **低（P3 专属节点暂缓升级，待海光交付 `dtk2610-dpskv41` 镜像后再跟进）** |

---

## 二、 软硬件兼容矩阵与麒麟 V10 内核双轨决策门

### 2.1 现网基线 vs 目标 `DTK 26.10` 全栈对照表

依据海光官方《DTK 26.10 Release Note》（`DTK-261000-001-0915-916`）与驱动运行时规范核验：

| 技术层级 | 现网基线（`DTK 26.04.1`） | 目标基线（`DTK 26.10`） | 关键核验标准与不兼容表征 |
| :--- | :--- | :--- | :--- |
| **宿主机驱动安装包** | `rock-6.3.30-V1.4.1a.run` | **`rock-6.4.2-V2.1.0.run`** | 驱动 `< 6.4.2` 运行 DTK 26.10 会在稀疏 MLA / GEMM 深处报 missing-kernel 而非显式驱动版本错误 |
| **内核模块与服务** | `hycu.ko` + `hymgr.service` | `hycu.ko`（`6.4.2`）+ `hymgr.service` | `lsmod \| grep ^hycu` 非空，`modinfo hycu` 中 `vermagic` 首字段必须与 `uname -r` 完全一致 |
| **宿主机字符设备** | `/dev/kfd` + `/dev/mkfd` + `/dev/dri` | **`/dev/kfd` + `/dev/mkfd` + `/dev/dri`** | 两者均须满足 `stat.S_ISCHR == True`；缺 `/dev/mkfd` 会导致 `hy-smi` 报 `Open mkfd failed` 且功耗/利用率遥测为 `N/A` |
| **宿主机 HAL 与固件** | `/opt/hyhal`（VBIOS `z.6.312.*`） | `/opt/hyhal`（支持 HSL Link / HySwitch 1.5 / VMM / HBM Page Repair） | BW1100 对应 `/opt/hyhal/firmware/vbios/NMZ/`；**任何 VBIOS 或 HY Switch 固件更新后必须物理重启** |
| **Kylin V10 操作系统内核** | `4.19.90-52.60.v2207.ky10.x86_64` | 官方表 3.1 认证 **Kylin V10 SP3 `4.19.90-89.11.v2401.ky10.x86_64`** | 需在首台金丝雀机执行 §2.2 内核双轨决策门 |
| **异构编程与数学库** | ROCm 6.x / 旧版 hipblasLT | **ROCm 7.2.1 + CUDA 12.9 + RCCL 2.27.3** | BW1100 `BF16 GEMM +150%`、`FP16/32 GEMM +40%~60%`、`W8A8 +20%`、新增 `F8BS GEMM`、Code Object V2 废弃（需 COV3–COV6） |
| **容器 Python 与编译器 ABI** | `Python 3.10` (`cp310`), `numpy 1.26.x` | **`Python 3.12` (`cp312`)**, **`numpy==1.26.4` (`< 2.0`)**, 双 `aillvm`（`clang-18` + `clang-22`） | `cp310` 与 `cp312` 二进制 wheel 严禁混用；`numpy >= 2.0` 会触发海光 Torch `_ARRAY_API not found` 崩溃；缺任一 `clang` 会导致 FlagTree 或 Triton 3.7.0 编译失败 |

### 2.2 麒麟 V10 内核双轨决策门（`v2207` 原地 DKMS vs `v2401` SP3 认证内核）

由于现网 6 台节点的运行内核 `4.19.90-52.60.v2207.ky10.x86_64` 早于《DTK 26.10 Release Note》表 3.1 列出的 Kylin V10 SP3 认证内核 `4.19.90-89.11.v2401.ky10.x86_64`，在首台金丝雀机（`HG-235`）执行严格的**两级渐进裁决**：

- **轨道 A（首选，最小变更半径）—— `4.19.90-52.60.v2207` 原地 DKMS 编译安装**：
  - **前置条件**：宿主机已安装与 `uname -r` 精确一致的 `kernel-devel-4.19.90-52.60.v2207.ky10.x86_64`、`kernel-modules-extra`、`gcc-c++`（`> 7.3`）、`cmake`（`> 3.2`）、`elfutils-libelf-devel`、`libdrm-devel`、`rpm-build`。
  - **判定标准**：执行 `./rock-6.4.2-V2.1.0.run -D -t KEEPOLD` 返回 `0`，`modinfo hycu` 显示 `version: 6.4.2` 且 `vermagic` 为 `4.19.90-52.60.v2207.ky10.x86_64 SMP mod_unload modversions`，`InferBench S0Auditor` 判定 `PASS` 且 `dtk2610_ready: true`。满足此条件则全集群无需升级 OS 内核。
- **轨道 B（备选兜底，100% 官方认证对齐）—— 同窗口升级至 Kylin V10 SP3 `4.19.90-89.11.v2401` 内核**：
  - **触发条件**：`rock-6.4.2-V2.1.0.run` 在 `v2207` 上编译 `hycu.ko` / `hykcl.ko` 报内核头文件宏或 KABI 符号不兼容。
  - **执行动作**：直接离线安装预备好的 Kylin V10 SP3 官方 `4.19.90-89.11.v2401.ky10.x86_64` 系列 RPM（`kernel`、`kernel-core`、`kernel-modules`、`kernel-modules-extra`、`kernel-devel`、`kernel-headers`），写入 `iommu=pt` 启动参数，重启进入 `v2401` 内核后再执行 `./rock-6.4.2-V2.1.0.run -A -t KEEPOLD`。

---

## 三、 外网（Zone B）与内网（Zone A1）离线物料准备清单

遵循集群 `10 GB` 边界约定，进入内网维护窗口前在摆渡介质中备齐并校验以下四组离线物料：

| 类别 | 物料标识 / 文件名 | 体量预估 | 来源与完整性校验要求 |
| :--- | :--- | :---: | :--- |
| **M1. 宿主机驱动包** | `rock-6.4.2-V2.1.0.run`（及官方配套发布说明 / VBIOS 列表） | `~500 MB–1.5 GB` | 光合开发者社区（`download.sourcefind.cn:65024/6/main/latest`）；入网前生成 `SHA256SUMS` |
| **M2. 内核编译与兜底 RPM** | ① `kernel-devel-4.19.90-52.60.v2207.ky10.x86_64.rpm` 及 `elfutils-libelf-devel` / `libdrm-devel`<br>② 备选 Kylin V10 SP3 `kernel-*-4.19.90-89.11.v2401.ky10.x86_64.rpm` 全套 | `~300–600 MB` | Kylin V10 官方镜像源提取；确保 `rpm -K` 签名完整，供轨道 A/B 现场零等待切换 |
| **M3. DTK 26.10 基础容器镜像** | ① **SGLang 底座**：`harbor.sourcefind.cn:5443/hcu/admin/base/custom:sglang0.5.22-ubuntu22.04-dtk2610-py3.12-sf_b075-20261203-2255`<br>② **vLLM 底座（Qwen4 / GLM-5.3）**：`harbor.sourcefind.cn:5443/hcu/admin/base/vllm:0.33.0-ubuntu22.04-dtk2610-py3.12`（或 `0.28.1-ubuntu22.04-dtk2610-py3.12` / `vllm-plugin-das 0.36.0` 构建镜像） | `~25–40 GB / 个` | 先在内网执行 `docker images --digests` 核查是否已由厂商预导；缺失项通过 `docker save` + `sha256sum` 分卷摆渡 |
| **M4. 离线补丁与审计工具包** | ① 最新版 `InferBench`（含 `PR #278` 海光 S0 驱动/`mkfd` 审计探针与 `sglang_rules` / `vllm_rules` 双引擎校验驱动）<br>② `qwen4-35b-a3b-bw1100-tp2ep2-kit.tar.gz`（`PR #277`，含多模态 Gate-0、NVMe 编译缓存与 Wave 1–5 Study 套件）<br>③ `muse-glimmer-15-bw1100-tp2-kit.tar.gz`（`PR #272`，`293 MiB`，含 `cp312` 离线 wheel 与 Wave64 P0 补丁） | `~360 MB` | 本机已构建完成并附带各自 `dist/SHA256SUMS` |

---

## 四、 金丝雀节点（`HG-235`）合并维护窗口标准作业程序（SOP）

### 4.1 阶段 0：流量摘除、升级前快照与回滚锚点冻结（约 10 分钟）

```bash
# 1. 若受 K8s 管控，先在控制面摘除调度；若有顶层 sglang-router，先将该节点端口从 worker-urls 移除
# kubectl cordon <node-name>

# 2. 登录目标金丝雀节点，停止本机全部推理容器，确保无进程占用 /dev/kfd 与 hycu
docker ps --format "table {{.ID}}\t{{.Names}}\t{{.Image}}" | tee /root/pre_dtk2610_containers.txt
docker ps -q | xargs -r docker stop

# 3. 备份现网驱动包列表、hymgr 配置、GRUB 配置与内核模块信息
mkdir -p /root/backup_pre_dtk2610
rpm -qa | grep -iE "rock|hyhal|dtk|kernel" | sort > /root/backup_pre_dtk2610/rpm_snapshot.txt
cp -a /etc/hymgr.cfg /root/backup_pre_dtk2610/ 2>/dev/null || true
cp -a /etc/default/grub /root/backup_pre_dtk2610/grub.bak
modinfo hycu > /root/backup_pre_dtk2610/modinfo_hycu_before.txt 2>&1 || true

# 4. 使用含 PR #278 的 InferBench 生成升级前 S0 基线包
python3 - << 'PY'
from pathlib import Path
from inferbench.adapters.collectors import HygonCollector
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner

tar_path = HygonCollector(SubprocessCommandRunner()).preflight(
    node_id="hg-235-before",
    output_dir=Path("/root/backup_pre_dtk2610"),
)
print("Saved pre-upgrade S0 archive:", tar_path)
PY
```

### 4.2 阶段 1：PCIe 硬件健康度、44-bit BAR 与编译依赖前置检查（约 5 分钟）

```bash
# 1. 核验 8 张 BW1100 (1d94:6320) 全部在位且末尾均为 (rev 01)
#    红线：若任意一张卡显示 (rev ff)，说明硬件处于挂死态，严禁装驱动，必须先做整机断电冷重启！
lspci -nn | grep -e Display -e Co-processor | grep -i -E "hygon|haiguang|Chengdu|1d94"

# 2. 核验 DCU BAR 寄存器地址未超过 44-bit 物理寻址上限（超出需在 BIOS 下调 MMIO High Base）
lspci -vvv -d 1d94:6320 | grep -E "Region|Memory at" | head -n 24

# 3. 核验 gcc (>7.3)、cmake (>3.2) 与精确匹配当前 uname -r 的 kernel-devel
uname -r
rpm -q "kernel-devel-$(uname -r)" elfutils-libelf-devel libdrm-devel rpm-build
gcc --version | head -n 1
cmake --version | head -n 1
```

### 4.3 阶段 2：合并配置 `iommu=pt` + 安装 `rock-6.4.2-V2.1.0` + 物理重启（约 25 分钟）

```bash
# 1. 合并写入 iommu=pt 内核启动参数（若 /proc/cmdline 尚未包含）
if ! grep -qw "iommu=pt" /proc/cmdline; then
  sed -i 's/^GRUB_CMDLINE_LINUX="/GRUB_CMDLINE_LINUX="iommu=pt /' /etc/default/grub
  if [ -f /boot/efi/EFI/kylin/grub.cfg ]; then
    grub2-mkconfig -o /boot/efi/EFI/kylin/grub.cfg
  elif [ -f /boot/grub2/grub.cfg ]; then
    grub2-mkconfig -o /boot/grub2/grub.cfg
  fi
fi

# 2. 查看当前驱动包支持的完整参数表（不同小版本参数略有差异，以 -h 输出为准）
chmod +x ./rock-6.4.2-V2.1.0.run
./rock-6.4.2-V2.1.0.run -h

# 3. 执行驱动升级（无需手动卸载旧版，安装器自动清理旧 rock 包）
#    - 首选保守模式（仅升级驱动 / HAL / 配置，保留既有 HSW 拓扑配置与现有 VBIOS）：
./rock-6.4.2-V2.1.0.run -D -t KEEPOLD
#    - 若官方随包说明明确要求 BW1100 同步升级配套 NMZ VBIOS / HySwitch 1.5 固件，改用：
#      ./rock-6.4.2-V2.1.0.run -A -t KEEPOLD
#      （交互提示 "Do you want to remove legacy hymgr config file?" 选 n 保留原配置）

# 4. 执行维护窗口统一重启（使新内核模块、iommu=pt 及可能更新的固件一次性生效）
sync && reboot
```

### 4.4 阶段 3：重启后 PCIe ACS 关闭与 InferBench S0 硬门禁验收（约 5 分钟）

机器重启恢复 SSH 后，依次执行宿主机状态核验与 `InferBench S0Auditor` 自动化红线门禁：

```bash
# 1. 确认 hymgr 服务、hycu 内核模块、iommu=pt 与双字符设备全部就绪
cat /proc/cmdline | grep -o "iommu=pt"
systemctl is-active hymgr
lsmod | grep -E "^hycu"
ls -l /dev/kfd /dev/mkfd /dev/dri /opt/hyhal

# （若偶发刚重启后 HIP 未就绪，按 DTK 26.10 Release Note §2.3 执行 systemctl restart hymgr 并等待 60s）

# 2. 运行 InferBench S0 预检与 S0Auditor 硬门禁（PR #278）
python3 - << 'PY'
import json
from pathlib import Path
from inferbench.adapters.analysis.s0_auditor import S0Auditor
from inferbench.adapters.collectors import HygonCollector
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner

out_dir = Path("/tmp/s0_post_dtk2610")
tar_path = HygonCollector(SubprocessCommandRunner()).preflight(node_id="hg-235", output_dir=out_dir)
auditor = S0Auditor()
audit = auditor.audit_preflight_tar(tar_path)
print(auditor.render_markdown(audit))

da = audit.get("driver_audit") or {}
assert audit["status"] == "PASS", f"S0 Redline FAILED: {audit['redlines']}"
assert da.get("kfd_char_dev") is True, "/dev/kfd is not a valid char device!"
assert da.get("mkfd_char_dev") is True, "/dev/mkfd missing or invalid!"
assert da.get("dtk2610_ready") is True, f"DTK 26.10 readiness check failed: {json.dumps(da, ensure_ascii=False)}"
print("ALL S0 GATES PASSED:", tar_path)
PY
```

将生成的 `hg-235_raw.tar.gz` 随离线包回传至 Zone B 分析侧，执行 `inferbench warehouse ingest` 后确认 SQLite `hw_observations` 表中 `HG-235` 的 `driver_version` 已准确更新为 `rock-6.4.2-V2.1.0` 且 `firmware_version` 非空。

---

## 五、 DTK 26.10 容器层部署六条生死红线与标准模板

宿主机 `rock-6.4.2-V2.1.0` 验收通过后，所有基于 `DTK 26.10` 的 Docker / Nerdctl / Kubernetes 工作负载（包括 `Qwen4-35B-A3B`、`GLM-5.3` 与 `Muse-Glimmer-1.5-30B`）必须严格遵守以下**六条容器契约红线**：

1. **红线 1 — 只挂载 `/opt/hyhal`，严禁挂载宿主机 `/opt/dtk`**：
   - `/opt/hyhal`（及存在时的 `/usr/local/hyhal`）必须以只读方式挂载入容器，否则容器内运行时无法发现加速卡；
   - **绝对禁止**将宿主机的 `/opt/dtk` 挂入容器，否则宿主机残留的旧版 `DTK 26.04` 会直接遮蔽镜像内的 `DTK 26.10`（ROCm 7.2.1 / Python 3.12 / 双 Clang）。
2. **红线 2 — 强制同时透传 `/dev/kfd` + `/dev/mkfd` + `/dev/dri`**：
   - 单独透传 `/dev/kfd` 不足以支撑遥测；漏挂 `/dev/mkfd` 会导致容器内 `hy-smi` 报 `Open mkfd failed` 且功耗/性能计数器全部丢失（K8s DevicePlugin 环境下需确认插件已自动注入 `/dev/mkfd`，否则通过 `hostPath` `CharDevice` 显式补挂）；若需在容器内通过 `hy-smi --showpids` 观测进程映射，追加只读挂载 `/sys/kernel/debug`。
3. **红线 3 — 容器启动入口统一走 `bash -lc`**：
   - 海光基础镜像未将 DTK 库路径写入全局 `ldconfig`，所有 `LD_LIBRARY_PATH`、`PATH` 与 `ROCM_PATH` 均由 `/etc/profile.d/vendor.sh` 注入；直接以 `/bin/sh -c` 或裸二进制 `vllm` / `python3` 作为 `command` 启动会因找不到 `librccl.so.1` 或 `libamdhip64.so` 直接崩溃。
4. **红线 4 — 保护双编译器（`clang-18` + `clang-22`）与 `numpy < 2.0` C ABI**：
   - 容器启动脚本开头必须执行 `unset TRITON_HIP_CLANG_PATH`，确保 FlagTree HCU 后端（依赖 `clang-18` 解析 HCU MLIR 属性）与 vendor Triton `3.7.0+dtk2610`（依赖 `clang-22` 编译参数）各自命中正确编译器；
   - 任何容器内离线补包必须带 `--no-deps`，严禁将 `numpy` 升级至 `2.x`（海光 PyTorch 基于 `numpy==1.26.4` 1.x C ABI 编译）。
5. **红线 5 — 绑卡一律使用 `HIP_VISIBLE_DEVICES`（禁用 `DCU_VISIBLE_DEVICES`）**：
   - 海光 PyTorch 分支中 `DCU_VISIBLE_DEVICES` 不会收窄 `torch.cuda.device_count()`（仍返回 8 卡，导致进程静默落到错误卡上）；切分 `TP=2` 卡对或半机单元时必须同时导出 `HIP_VISIBLE_DEVICES="0,1"` 与 `CUDA_VISIBLE_DEVICES="0,1"`，并配合 `numactl --cpunodebind --membind` 锁死对应 NUMA Socket。
6. **红线 6 — K8s `Recreate` 策略、共享内存与 DTK 26.10 通信规避参数**：
   - 独占卡 Deployment 必须设 `strategy.type: Recreate`，挂载内存型 `/dev/shm`（单 `TP2` Pod `>= 32Gi`，半机/整机 Pod `>= 64Gi`）并留足 Pod `memory.limits`（吸收 `dshm` + mmap 权重页缓存，防 `cgroup OOM`）；跨节点集合通信遇小包延迟毛刺时按《DTK 26.10 Release Note》§2.3 导出 `NCCL_IGNORE_CPU_AFFINITY=1`。

**通用 DTK 26.10 容器最小化健康自检命令（新镜像导入后必跑）**：

```bash
docker run --rm \
  --device=/dev/kfd --device=/dev/mkfd --device=/dev/dri \
  -v /opt/hyhal:/opt/hyhal:ro \
  --ipc=host --ulimit memlock=-1:-1 \
  "$DTK2610_IMAGE" bash -lc '
    unset TRITON_HIP_CLANG_PATH
    hy-smi --showdriverversion || hy-smi
    python3 - << "PY"
import sys, numpy as np, torch, triton
print("Python:", sys.version.split()[0])
print("NumPy :", np.__version__)
print("Torch :", torch.__version__, "HIP:", getattr(torch.version, "hip", None))
print("Triton:", getattr(triton, "__version__", "unknown"))
print("Cards :", torch.cuda.device_count(), [torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())])
assert int(np.__version__.split(".")[0]) < 2, "FATAL: numpy>=2 breaks Hygon Torch C ABI!"
assert torch.cuda.device_count() > 0, "FATAL: No Hygon DCU visible inside container!"
x = torch.randn((4096, 4096), device="cuda:0", dtype=torch.bfloat16)
y = x @ x.T
torch.cuda.synchronize()
print("BF16 GEMM sanity check OK:", y.shape, y.dtype)
PY
  '
```

---

## 六、 双栈实测验收门禁（InferBench Study + 500 题防降智 + 24h Soak）

金丝雀节点（`HG-235`）切入 `DTK 26.10` 后，须依次通过以下三道业务放行门禁，方可批准后续节点扩池：

1. **Gate-A（P0 安全与质量一票否决线）**：
   - `error_count == 0`、`retracted_delta == 0`、`ttft_gt_120s_count == 0`；
   - 单卡 HBM 峰值 `<= 92.0%`、宿主机 RAM 峰值 `<= 85.0%`、`dmesg` 新增 `cgroup OOM == 0`、`hy-smi` 零 `Open mkfd failed`；
   - `tag_leak_count == 0`、`ufffd_count == 0`、`empty_content_count == 0`、`tool_call_structured_gate` `100%` HTTP 200；
   - 统一 500 题智力评测（`intel-question-bank-500`）总分相对 `DTK 26.04.1` 锚点回退不超过 `0.4%`（`Qwen4-35B-A3B` 准确率 `>= 90.0%`）。
2. **Gate-B（`DTK 26.10` vs `DTK 26.04.1` 净收益定量核验）**：
   - **针对 `Qwen4-35B-A3B v2.0`（多模态常驻 `4×(TP2+EP2)`）**：验证 `66:1` 重预填充线上流量单卡有效产出达到 **`>= 45–120+ tok/s/card`**（纯解码稳态压测峰值 **`300–545 tok/s/card`**），滑窗 `TTFT P95 < 15.0 s`（`64K` 热命中 `< 1.5 s`），热解码 `TPOT P95 <= 35–45 ms`。
   - **针对 `Muse-Glimmer-1.5-30B`（同机或跨机双半机同参 A/B）**：固定相同超参（`TP=2, DRAFT_TOKENS=8, CHUNK_SIZE=8192, MEM_FRAC=0.84`），利用 `rock-6.4.2` 向下兼容特性在同一台 `HG-235` 的 Socket 0 跑 `DTK 26.10` 容器、Socket 1 跑 `DTK 26.04.1` 容器（零机器体质偏差！），执行 `InferBench Study`（`replicates: 3`），量化 `64K/128K` 冷 `TTFT`、4K 多图 ViT 编码耗时与 `goodput_tok_s_per_gpu` 的真实提升百分比。
3. **Gate-C（30 分钟混合高并发压测 `S4` + 24 小时灰度观察）**：
   - 长稳浸泡期间无显存单调泄漏、无 HIP 流死锁、无 `hymgr` 异常重启。

---

## 七、 分波次推广路线图与两级快速回滚预案

### 7.1 四波次分池演进路线图

| 波次 | 目标节点范围 | 升级内容与承载业务 | 前置准入条件 | 完成后集群状态 |
| :---: | :--- | :--- | :--- | :--- |
| **Wave G0** | **1 台金丝雀机**（建议 `HG-235`） | 宿主机 `rock-6.4.2-V2.1.0` + `iommu=pt`；上线 `Qwen4-35B-A3B`（`DTK 26.10`）及执行 `Muse-Glimmer-1.5` 双 DTK 同机 A/B 评测 | M1–M4 离线物料校验齐全 | `1` 台 `DTK 26.10` + `5` 台 `DTK 26.04.1`（线上稳态零冲击） |
| **Wave G1** | **第 2 台扩池机**（建议 `HG-234`） | 同步升级 `rock-6.4.2-V2.1.0` + `iommu=pt`；与 `HG-235` 组成 `Qwen4` / `Muse-Glimmer` / `GLM-5.3` 高可用双机池（**注：`HG-234` 上线前须专项核查历史待拷机卡 `HCU[6]` 的 `rev` 与 ECC 状态**） | Wave G0 通过 Gate-A/B/C 且 24h 零异常 | `2` 台 `DTK 26.10` 双活生产池 + `4` 台 `DTK 26.04.1` |
| **Wave G2** | **业务弹性节点**（`HG-232` / `HG-233`） | 升级宿主机驱动并切换新栈业务；若节点仍承载 `DeepSeek-V4.1-Flash-1214`，可在升完 `rock-6.4.2` 后继续运行 `dtk26041-dpskv4` 容器或待海光交付 `dtk2610-dpskv41` 镜像后一并切换 | Wave G1 双机合池稳定运行 `>= 3` 天 | `4` 台 `rock-6.4.2` 节点 |
| **Wave G3** | **核心与总控节点**（`HG-231` → 最后 `HG-230`） | 最后滚动升级主控与核心常驻节点，全集群统一收口至 `rock-6.4.2-V2.1.0` + `iommu=pt` 基线 | 海光全系主力模型均已在 `rock-6.4.2` 上完成验证，且总控服务已准备备用切主预案 | `6/6` 节点统一为 `rock-6.4.2` 硬件底座 |

### 7.2 两级分层快速回滚预案（Rollback SOP）

#### Level 1 — 容器层 30 秒无损回退（优先执行，无需重启宿主机）
- **适用场景**：宿主机 `rock-6.4.2-V2.1.0` 与 `hy-smi` 工作完全正常，仅某个模型在 `DTK 26.10`（`Python 3.12` / `ROCm 7.2.1`）容器内出现单算子精度偏差、Triton JIT 编译报错或长稳毛刺。
- **操作步骤**：保持宿主机 `rock-6.4.2-V2.1.0` 不动（新版 `rock` 内核驱动与 `/opt/hyhal` 向下兼容 `DTK 26.04.1` 容器），直接停掉 `dtk2610` 容器并拉起备份清单中的 `dtk26041` 镜像容器（对于 `Muse-Glimmer-1.5` 仅需传入 `--base-image <dtk26041-image>`），**30 秒内恢复业务服务**。

#### Level 2 — 宿主机驱动 5 分钟回退（仅当金丝雀机出现内核模块级异常时）
- **适用场景**：金丝雀机升级 `rock-6.4.2-V2.1.0`（`-D` 未刷固件模式）后出现 `hycu.ko` 加载失败、内核 `dmesg` KFD 持续报错或硬件掉卡。
- **操作步骤**：
  ```bash
  # 1. 停止所有容器与 hymgr 服务，卸载 hycu 内核模块
  docker ps -q | xargs -r docker stop
  systemctl stop hymgr
  rmmod hycu

  # 2. 移除 rock-6.4.2 RPM 包并恢复备份的旧版驱动（如 rock-6.3.30-V1.4.1a.run）
  rpm -qa | grep -E "^(z-)?rock-" | xargs -r rpm -e
  cp -a /root/backup_pre_dtk2610/hymgr.cfg /etc/hymgr.cfg 2>/dev/null || true
  ./rock-6.3.30-V1.4.1a.run -D -t KEEPOLD
  systemctl restart hymgr

  # 3. 核验驱动回退成功并恢复原 DTK 26.04.1 容器
  lsmod | grep -E "^hycu"
  hy-smi
  ```
- **固件回退特别警示**：若在阶段 2 使用了 `-A` 并实际刷写了新版 VBIOS 或 HY Switch 固件，降级旧驱动前必须先对照海光随包兼容性表确认新版 VBIOS 是否向下兼容 `rock-6.3.30`，严禁在未核实硬件版本号前强刷错误 VBIOS 以防板卡变砖。

---

## 八、 参考依据与仓库内关联资产

1. **海光官方技术文档**：《DTK 26.10 Release Note》（`DTK-261000-001-0915-916`，表 3.1 操作系统认证矩阵、§2.1 BW1100 `hipblasLT`/`rocBLAS`/`RCCL 2.27.3` 增强与 §2.3 已知问题规避）· 光合开发者社区驱动与镜像仓库（`developer.sourcefind.cn`）。
2. **生态与容器运行时规范**：[RUNE 海光 DCU 驱动安装与 `-t` 互联拓扑规范](https://docs.poxiaoshi.cn/en/ecosystem/hygon/driver-runtime/) · [vLLM Recipes: GLM-5.3 海光 BW1100 DTK 26.10 部署要求](https://recipes.vllm.ai/zai-org/GLM-5.3) · [FlagOS build-infra 海光双 Clang / `/dev/mkfd` / `numpy<2` 容器契约](https://github.com/flagos-ai/build-infra/blob/main/docs/vendors/hygon.md)。
3. **仓库内关联方案与工具链**：
   - 海光 S0 驱动/固件/`/dev/mkfd` 只读探针与入库审计闭环（`hrygo/inferbench#278`：`inferbench/adapters/collectors/hygon_driver_probe.py`、`inferbench/adapters/analysis/s0_auditor.py`）；
   - [海光 BW1100 部署 `Qwen4-35B-A3B` 最佳投产方案](./0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md)；
   - [海光 BW1100 部署 `Muse-Glimmer-1.5-30B`（多模态 + DFlash-2）双 DTK 方案与离线包](./0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md)（`hrygo/inferbench#272`）；
   - [海光 BW1100 部署 `DeepSeek-V4-Flash` 与 `V4.1-Flash` 总方案对比总纲 (`0102`)](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md)（含独立 [`0102a` V4-Flash 方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)、[`0102b` V4.1-Flash 方案](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md) 与历史 [`1223` 部署方案](./1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md)）。
