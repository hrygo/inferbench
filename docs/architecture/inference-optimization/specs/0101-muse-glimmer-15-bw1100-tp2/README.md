# 海光 BW1100 × Muse-Glimmer-1.5-30B（多模态 +ViT + DFlash-2）半机黄金单元离线工程包

本目录提供 **Muse-Glimmer-1.5-30B（原生 BF16 + 1.8B 50 层 ViT 视觉塔）+ Muse-Glimmer-1.5-30B-assistant（DFlash-2 2.77B 草稿头）** 在海光 BW1100（`gfx938`，单卡 `144.0 GiB` HBM3）**双半机黄金单元（`2 × [1 NUMA Socket · 4 卡 = 2 × TP=2 + cache_aware sglang-router]`）** 上的完整离线部署与双臂 A/B 调优工程包，原生支持 **`DTK 26.10 (Python 3.12, SGLang 0.5.22+)` 首选底座** 与 **`DTK 26.04.1 (Python 3.10, SGLang 0.5.18/0.5.23)` 向下兼容底座**。

## 1. 目录清单与职责分工

| 文件 / 目录 | 作用 | 运行位置 |
| :--- | :--- | :--- |
| `../../0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md` | 锁定多模态（`+ViT`, `mem=0.84`）架构方案、显存精算、障碍审计、双 DTK 加固与 AB 调优主文档 | 全局参考 |
| `env.bw1100.example` | 双半机拓扑（NUMA 0 卡 `0,1`+`2,3` `:30010` vs NUMA 1 卡 `4,5`+`6,7` `:30020`）、双 DTK 镜像与防崩开关模板 | 复制为 `env.bw1100.local` |
| `start_half_node_multimodal.sh` | 单个半机黄金单元（`2 × TP=2` + 离线 `cache_aware` `sglang-router`）加固启动器（含 `SPEC_MODE=off` 冒烟、`triton_attn`、`TRITON_HIP_USE_ASYNC_COPY=0`、双 `HIP/CUDA_VISIBLE_DEVICES` 与 `numactl` 权限探测） | Zone A1 实验节点 |
| `patches/apply_sglang_pr59492_bw1100_fixes.py` + `sglang_pr59492_bw1100_p0_fixes.patch.txt` | 面向 `sglang#59492` 的海光 BW1100 必选热补丁：修复 `layernorm.py` `RMSNorm(has_weight=False)` CPU Tensor 崩溃（`#59547`）、`bitmask_ops.py` 与 `attention/metadata.py` **Wave64** `num_warps <= 16` 线程上限保护、`muse_glimmer_format.py` 前缀解析（`#57232`）及 Python 3.10 `tomllib -> tomli` 回退 | `02_prepare_sglang_dtk.sh` 自动打入 |
| `deploy/docker_run_bw1100_dtk2610.sh` + `deploy/k8s_half_node_bw1100.yaml` + `deploy/k8s_full_node_bw1100.yaml` | 内网 Docker/Nerdctl 与 K8s `Recreate` 半机部署模板：自动透传 `/dev/kfd` + `/dev/mkfd` + `/opt/hyhal`（禁挂宿主机 `/opt/dtk`）、`--ipc=host` / `64Gi /dev/shm`、`224Gi` Pod 内存限额与 `bash -lc` 环境加载 | Zone A1 宿主机 / K8s |
| `bin/01_prepare_weights.sh` + `bin/verify_weights_offline.py` | 魔搭（ModelScope）优先断点续传拉取主模型与草稿头（合计 `60.63 GiB`）、`16 GiB` 分卷摆渡打包及纯标准库 Safetensors 二进制头字节完整性审计 | Zone B 下载打包 / Zone A1 离线校验 |
| `bin/02_prepare_sglang_dtk.sh` + `bin/audit_bw1100_env.py` | Gitee 镜像预取 + `PR #59492` 增量拉取、自动打入 P0/Wave64 补丁、阿里云镜像预下载 `cp312/cp310/abi3` 离线辅助 wheel（容器内仅对缺失包 `--no-deps` 补装，零覆盖海光 DTK 二进制）、`00_sglang_pr59492_overlay.pth` 优先级注入及驱动/拓扑/`/dev/shm`/补丁全量体检 | Zone B 预打包 / Zone A1 离线叠加 |
| `bin/03_half_node_ctl.sh` | 双半机生命周期与波次控制器：`smoke-stage1`、`start-both`、`apply-wave gate0\|w1\|w2\|w3\|w4\|w5-leg1\|w5-leg2\|prod-merge`、`status`、`flush-cache`、`inspect-kv` | Zone A1 实验节点 |
| `bin/04_gate0_multimodal_verify.py` | 零第三方依赖 Gate-0 七项多模态门禁（支持 `--endpoint-a/--url-a` 并自动推导 `:8100/get_server_info`） | Zone A1 实验节点 |
| `bin/05_run_intel_500_sglang.py` | 适配 `chat_template_kwargs.reasoning_effort` 的 500 题智力防退化门禁（并发断点续跑，`Δ >= -0.4%`） | 控制面 / Zone A1 |
| `bin/06_run_ab_study.py` + `studies/wave1..wave5_*.yaml` | `InferBench` A/B Study 编排器（单物理机注册双半机自动拆分为 `-numa0/-numa1` 独立逻辑 `node_id` 防 `matched_node_parallel` 租约锁冲突）与 5 波次校验通过的 Study YAML | 控制面 / Zone B |
| `bin/07_pack_airgap_kit.sh` | UTF-8 LF / 私网 IP 红线审计并生成含离线 overlay 与 wheel 的 `dist/muse-glimmer-15-bw1100-tp2-kit.tar.gz` + `SHA256SUMS` | Zone B 打包机 |

## 2. 外网预准备（Zone B）与内网 10 秒 DTK 底座判定（Zone A1）

```bash
# [Zone B 外网预准备] 魔搭优先拉取校验权重 + 构建带 P0/Wave64 补丁与双 DTK 离线 wheel 的一体包
./bin/01_prepare_weights.sh --mode download --dest-dir ./weights/meta-models --sha256
./bin/02_prepare_sglang_dtk.sh fetch-online
./bin/07_pack_airgap_kit.sh
# （若跳板机限制单文件大小，可选执行 ./bin/01_prepare_weights.sh --mode pack 切分为 16 GiB 分卷）
```

将 `dist/muse-glimmer-15-bw1100-tp2-kit.tar.gz` 与权重目录摆渡至内网 BW1100 节点后，3 行命令判定最佳底座：

```bash
# 宿主机 rock 驱动 >= 6.4.2-V2.1.0 -> 首选 DTK 26.10 (Python 3.12, sglang0.5.22-ubuntu22.04-dtk2610-py3.12-sf_b075)
# 宿主机 rock 驱动为 6.3.30+        -> 兼容 DTK 26.04.1 (Python 3.10, sglang:0.5.18/0.5.23-dtk26041)
modinfo amdgpu 2>/dev/null | grep -E '^version:' || dpkg -l 2>/dev/null | grep -iE 'rock|hyhal' || rpm -qa 2>/dev/null | grep -iE 'rock|hyhal'
ls -l /dev/kfd /dev/mkfd /dev/dri /opt/hyhal /dev/shm
docker images | grep -iE 'dtk2610|dtk2604|sglang'
```

## 3. 内网 Day-1 四步分层点火与实验启动序列

```bash
# Step 1: 离线校验权重并构建固化镜像（默认 DTK 26.10；旧驱动节点传 --base-image <dtk26041-image> 自动兼容）
tar -xzf muse-glimmer-15-bw1100-tp2-kit.tar.gz && cd muse-glimmer-15-bw1100-tp2
python3 ./bin/verify_weights_offline.py   --main-dir /data/models/meta-models/Muse-Glimmer-1.5-30B   --draft-dir /data/models/meta-models/Muse-Glimmer-1.5-30B-assistant
./bin/02_prepare_sglang_dtk.sh build-container
cp env.bw1100.example env.bw1100.local
./deploy/docker_run_bw1100_dtk2610.sh

# Step 2: Stage-1 无投机基准点火（3 分钟隔离验证 DTK + ViT + RMSNorm）
docker exec -it muse_glimmer_15_bw1100 bash -lc "cd /workspace/muse_kit && ./bin/03_half_node_ctl.sh smoke-stage1"

# Step 3: 切换全血 DFlash-2 + ViT 双半机（A=:30010, B=:30020）并跑通 Gate-0 七项门禁
docker exec -it muse_glimmer_15_bw1100 bash -lc "cd /workspace/muse_kit &&   ./bin/03_half_node_ctl.sh apply-wave gate0 &&   ./bin/03_half_node_ctl.sh inspect-kv &&   python3 ./bin/04_gate0_multimodal_verify.py     --endpoint-a http://127.0.0.1:30010 --endpoint-b http://127.0.0.1:30020     --log-dir ./logs_half_A --log-dir ./logs_half_B"

# Step 4: 注册双半机（自动拆分逻辑 NUMA node_id 防锁冲突）并推进 Wave 1-5、500 题门禁与 4×TP=2 生产合池
python3 ./bin/06_run_ab_study.py register-half-services --node-a <bw1100-node-id> --host-a <half-a-ip> --host-b <half-b-ip>
python3 ./bin/06_run_ab_study.py render-specs --service-a svc-bw1100-muse-half-a --service-b svc-bw1100-muse-half-b
./bin/03_half_node_ctl.sh apply-wave w1
# 依次推进 w1..w5 与 05_run_intel_500_sglang.py 后合流 :30000 统一高可用池：
./bin/03_half_node_ctl.sh apply-wave prod-merge
```

## 4. 现场异常单变量秒级回退速查表

| 现场现象 | 根因定位 | 免改代码单变量秒级回退开关 |
| :--- | :--- | :--- |
| 启动停在 `Capture draft verify CUDA graph` 超 240s | 非 SM100 卡 Draft-Verify HIP 图捕获边界（`#60165`） | `DISABLE_CUDA_GRAPH=1 ./bin/03_half_node_ctl.sh apply-wave gate0` |
| 高并发贪婪解码偶发流等待或尾延迟毛刺 | ROCm 投机解码 Overlap 调度器流同步边界（`#29347`） | `DISABLE_OVERLAP_SCHEDULE=1 ./bin/03_half_node_ctl.sh start-both` |
| 长稳压测触发 `swa_lock_ref=0` 断言 | `SWARadixCache` 共享前缀投机回退引用计数边界（`#24153`） | `DISABLE_RADIX_CACHE=1` 临时隔离定位 |
| `hy-smi` 报 `Open mkfd failed` 无功耗遥测 | 容器漏挂 `/dev/mkfd` 遥测设备节点 | 使用 `./deploy/docker_run_bw1100_dtk2610.sh` 重拉容器（自动透传 `/dev/mkfd`） |
