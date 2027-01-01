# 海光 BW1100 × Muse-Glimmer-1.5-30B（多模态 +ViT + DFlash-2）半机黄金单元实验工程包

本目录已完成 **Muse-Glimmer-1.5-30B（原生 BF16 + 1.8B 50 层 ViT 视觉塔）+ Muse-Glimmer-1.5-30B-assistant（DFlash-2 2.77B 草稿头）** 在海光 BW1100（单卡 `144.0 GiB` HBM3）**双半机黄金单元（`2 × [1 NUMA Socket · 4 卡 = 2 × TP=2 + sglang-router]`）** 上的全部工程准备，解压至内网实验机（如 `bw1100-bench-01`）并挂载权重后即可直接启动 Gate-0 与 Wave 1–5 双臂实验。

## 1. 目录清单与职责分工

| 文件 / 目录 | 作用 | 运行位置 |
| :--- | :--- | :--- |
| `../../0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md` | 锁定多模态（`+ViT`, `mem=0.84`）完整架构方案、显存账本、性能目标与 AB 调优矩阵主文档 | 全局参考 |
| `env.bw1100.example` | 双半机拓扑（NUMA 0 卡 `0,1`+`2,3` `:30010` vs NUMA 1 卡 `4,5`+`6,7` `:30020`）与模型路径配置模板 | 复制为 `env.bw1100.local` |
| `start_half_node_multimodal.sh` | 单个半机黄金单元（`2 × TP=2` + `cache_aware` `sglang-router`）原子启动器（支持 `DRY_RUN=1` 与 `active_profile.json` 落盘） | Zone A1 (`bw1100-bench-01`) |
| `bin/01_prepare_weights.sh` + `bin/verify_weights_offline.py` | 默认**魔搭社区（ModelScope）优先**（`--source auto\|modelscope\|hf`）并发断点拉取主模型（`59.6 GB`）与草稿头（`5.5 GB`）、`16 GiB` 分卷中转打包、纯标准库 Safetensors 二进制头字节完整性与多模态/EOS/DFlash-2 配置离线审计 | Zone B 下载打包 / Zone A1 离线校验 |
| `bin/02_prepare_sglang_dtk.sh` + `bin/audit_bw1100_env.py` | Gitee 国内镜像预取基座 + `sgl-project/sglang#59492` 增量拉取与离线符号校验，通过国内 PyPI 镜像预置 Linux `x86_64` `sglang-router` wheel；海光 DTK 容器内默认注入 `SGLANG_BUILD_RUST_EXTS=none` 无损叠加（保留海光定制 `torch`/`rccl`/`aiter`/`triton`），并自动审计 `hy-smi --showtopo` HSW 对、cgroup 内存、`/dev/shm` 与引擎符号 | Zone B 拉取 / Zone A1 注入与体检 |
| `bin/03_half_node_ctl.sh` | 双半机全生命周期与波次控制器：`apply-wave gate0\|w1\|w2\|w3\|w4\|w5-leg1\|w5-leg2\|prod-merge`、`status`、`flush-cache`、`inspect-kv` | Zone A1 (`bw1100-bench-01`) |
| `bin/04_gate0_multimodal_verify.py` | 零第三方依赖（兼容 Kylin V10 Python 3.7.9+）Gate-0 验收套件：内存自生成 1080p/4K PNG、单图 4K 理解、两轮图文 Radix 复用、4 图突发压力、`8/8` `muse` 工具调用与思维链分离、双半机 `<= 3%` 硬件对称性校验 | Zone A1 (`bw1100-bench-01`) |
| `bin/05_run_intel_500_sglang.py` | 适配 SGLang 的 `builtin_intelligence_500` 500 题智力防退化门禁（支持 `chat_template_kwargs.reasoning_effort`、并发断点续跑与 `Δ >= -0.4%` 自动判定） | 控制面 / Zone A1 |
| `bin/06_run_ab_study.py` | `InferBench` A/B Study 编排脚本：`list-services`、`render-specs`（自动传播前序波次胜出参数并执行静态校验）、`create-draft`、只读 `preflight`、带人工二次确认门禁的 `confirm`、`resume-live-reprobe` 与 `scorecard` | 控制面 / Zone B |
| `studies/wave1..wave5_*.yaml` | 全部通过 `inferbench study validate` 零错误零告警校验的 5 个波次规范 Study Spec（Wave 1 验证块 `16 vs 8`、Wave 2 分块 `8192 vs 4096`、Wave 3 并发/显存 `16/0.84 vs 24/0.86`、Wave 4 路由阈值 `0.55 vs 0.40`、Wave 5 决赛交叉复验） | `InferBench` 控制面 |
| `bin/07_pack_airgap_kit.sh` | 安全红线扫描（零私网 IP、零 BOM、纯 LF）并将脚本、实验规范与 `engine_overlay/` 离线叠加包统一打包为 `dist/muse-glimmer-15-bw1100-tp2-kit.tar.gz` + `SHA256SUMS` | Zone B (Mac) |

## 2. 外网准备与内网摆渡（Zone B -> Zone A2 -> Zone A1）

```bash
# 1) 在有外网的机器默认优先从魔搭社区（ModelScope）并发下载并校验 65.1 GB (60.6 GiB) BF16 主模型 + DFlash-2 草稿头
./bin/01_prepare_weights.sh --mode download --source auto --max-workers 8 --dest-dir /path/to/weights/meta-models --sha256
# （可选）若摆渡通道需合并切分为 16 GiB tar 分卷：
./bin/01_prepare_weights.sh --mode pack --dest-dir /path/to/weights/meta-models --pack-dir ./weights_relay_chunks

# 2) 在有外网的机器走 Gitee 预取 + PR #59492 增量与国内 PyPI 镜像构建 engine_overlay/ 离线叠加包
./bin/02_prepare_sglang_dtk.sh fetch-online

# 3) 生成内嵌 engine_overlay/ 的一体式内网离线工程包 tarball（自动校验编码与红线）
./bin/07_pack_airgap_kit.sh
```

将 `dist/muse-glimmer-15-bw1100-tp2-kit.tar.gz` 与权重目录（或 `weights_relay_chunks/`）摆渡至 `bw1100-bench-01` 后：

```bash
# 4) 在 bw1100-bench-01 解包或直接对权重目录执行离线字节级 + SHA256 完整性审计
./bin/01_prepare_weights.sh --mode verify --dest-dir /data/models/meta-models --sha256

# 5) 在海光 DTK SGLang 0.5.18 容器上免 Cargo 叠加 PR #59492（不触碰海光定制 torch/rccl/aiter）并做宿主机+引擎全量体检
./bin/02_prepare_sglang_dtk.sh build-container --base-image hygon-sglang:0.5.18-dtk26.04 --target-image hygon-sglang:muse-glimmer-15-dtk
./bin/02_prepare_sglang_dtk.sh audit
```

## 3. Gate-0 验收与 Wave 1–5 实验一键启动序列

```bash
# Step 0: 配置本地模型路径，拉起同构双半机（A=:30010, B=:30020）并跑通 Gate-0 七项门禁
cp env.bw1100.example env.bw1100.local
# 编辑 env.bw1100.local 中的 MODEL_ROOT 后执行：
./bin/03_half_node_ctl.sh apply-wave gate0
./bin/03_half_node_ctl.sh inspect-kv
python3 ./bin/04_gate0_multimodal_verify.py \
  --endpoint-a http://127.0.0.1:30010 \
  --endpoint-b http://127.0.0.1:30020 \
  --worker-info-url http://127.0.0.1:8100 \
  --log-dir ./logs_half_A --log-dir ./logs_half_B

# Step 1: 以 device_scoped 设备级租约隔离（[0,1,2,3] vs [4,5,6,7]）注册双半机服务，避免同机并行压测租约冲突，并渲染校验 5 个波次 Study Spec
python3 ./bin/06_run_ab_study.py list-services
python3 ./bin/06_run_ab_study.py register-half-services --node-a <bw1100-bench-01-node-id> --host-a <half-a-ip> --host-b <half-b-ip>
python3 ./bin/06_run_ab_study.py render-specs --service-a svc-bw1100-muse-half-a --service-b svc-bw1100-muse-half-b

# Step 2: 逐波次切换双半机参数 -> 创建 DRAFT -> 只读 Preflight -> 人工确认启动压测 -> 导出记分卡
./bin/03_half_node_ctl.sh apply-wave w1
python3 ./bin/06_run_ab_study.py create-draft --wave w1
python3 ./bin/06_run_ab_study.py preflight --study-id <w1-study-id>
# 人工核对无误后显式加 --i-confirm-live-load 启动正式压测：
python3 ./bin/06_run_ab_study.py confirm --study-id <w1-study-id> --i-confirm-live-load
python3 ./bin/06_run_ab_study.py scorecard --study-id <w1-study-id>
# （随后按相同闭环推进 w2 -> w3 -> w4 -> w5-leg1 / w5-leg2）

# Step 3: 决赛胜出组合执行 500 题智力防退化门禁（要求 Δ >= -0.4%，零标签泄漏）
python3 ./bin/05_run_intel_500_sglang.py \
  --base-url http://127.0.0.1:30010 \
  --slug muse-tp2-mm-winner \
  --reasoning-effort high \
  --concurrency 4

# Step 4: 实验收官后一键合并双半机为 4×TP=2 生产高可用池（:30000，总 KV 池 725.28 GiB）
./bin/03_half_node_ctl.sh apply-wave prod-merge
```
