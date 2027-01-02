# 海光 BW1100 × Qwen4-35B-A3B（多模态 + PLE 驻显存 + ReplaySSM MTP）半机黄金单元离线工程包

本目录对照 `Muse-Glimmer-1.5-30B` 黄金工程包规范，提供 **`hygon/Qwen4-35B-A3B-channel-w8a8-slimquant`（`SlimQuant INT8 W8A8` + 原生多模态视觉编码塔 + `20.48B` PLE 静态表常驻 HBM3 + 内置 `ReplaySSM` MTP）** 在海光 BW1100（`gfx938`，单卡 `144.0 GiB` HBM3）**双半机黄金单元（`2 × [1 NUMA Socket · 4 卡 = 2 × (TP2+EP2) + cache_aware sglang-router]`）→ 整机 `4 × (TP2+EP2)`** 上的完整离线部署、Gate-0 探针与 5 波次 `InferBench Study` 调优工程套件。

原生适配 **`DTK 26.10`（`vLLM 0.33.0-ubuntu22.04-dtk2610-py3.12` / `vllm-plugin-das 0.36.0`，宿主机 `rock >= 6.4.2-V2.1.0`）** 首选底座，并内置 `COMPAT_VLLM_028=1` 开关向下兼容存量 `vllm:0.28.1-dtk2610` 镜像。

## 1. 目录清单与职责分工

| 文件 / 目录 | 作用 | 运行位置 |
| :--- | :--- | :--- |
| `../../0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md` | `v2.0` 完整投产与调优主方案（含张量几何、四级显存账本、`DTK 26.10` 七条红线、二阶段 `DFlash-2` 轨道定位与逃生速查表） | 全局参考 |
| `env.bw1100.example` | 双半机拓扑（Socket 0 卡 `0,1`+`2,3` `:30010` vs Socket 1 卡 `4,5`+`6,7` `:30020`）、NVMe 编译缓存与秒级回退开关模板 | 复制为 `env.bw1100.local` |
| `start_qwen4_bw1100_4xtp2ep2.sh` | 双模加固启动器（支持 `DEPLOY_MODE=half_node\|full_node`、`STAGE1_NO_MTP=1`、`(3,4)` 跨 Socket 阻断、`numactl` 权限自降级、NVMe 编译缓存与离线 `sglang-router` 防 120s 假死） | Zone A1 实验/生产节点 |
| `deploy/docker_run_bw1100_dtk2610.sh` | 内网原生 Docker/nerdctl 容器启动器：自动断言 `/dev/kfd` + `/dev/mkfd`、只读挂载 `/opt/hyhal`（禁挂 `/opt/dtk`）、`--ipc=host` 与持久化 NVMe 编译缓存 | Zone A1 宿主机 |
| `deploy/k8s_half_node_bw1100.yaml` + `deploy/k8s_full_node_bw1100.yaml` | K8s 半机黄金单元（`dcu-bw1100: "4"`, `64Gi /dev/shm`, `:30010`）与整机四实例合池（`dcu-bw1100: "8"`, `128Gi /dev/shm`, `:8000`）`Recreate` 生产清单（含 `1200s` `startupProbe`） | 内网 K8s 集群 |
| `bin/01_prepare_weights.sh` + `bin/verify_weights_offline.py` | 魔搭（ModelScope）优先断点续传拉取 `hygon/Qwen4-35B-A3B-channel-w8a8-slimquant`、`16 GiB` 分卷摆渡打包及纯标准库 Safetensors 头字节完整性与 `40L/256E/2KV/ViT/PLE/MTP` 配置审计 | Zone B 下载打包 / Zone A1 离线校验 |
| `bin/02_prepare_vllm_dtk.sh` + `bin/audit_bw1100_env.py` | 初始化 NVMe 编译缓存目录、`--no-deps` 离线补装 `sglang-router` wheel（严守 `numpy < 2.0` C ABI），以及 S0 `rock >= 6.4.2`、`/dev/mkfd`、`PRoot` 包装检测、NUMA/HSW 与引擎能力全量体检 | Zone B 预打包 / Zone A1 离线准备 |
| `bin/03_half_node_ctl.sh` | 双半机与合流池控制器：`smoke-stage1`、`start-both`、`apply-wave gate0\|w1\|w2\|w3\|w4\|w5-leg1\|w5-leg2\|prod-merge`、`flush-cache`（联动清空前缀与多模态特征缓存）、`inspect-kv`、`status` | Zone A1 实验/生产节点 |
| `bin/04_gate0_multimodal_verify.py` | 零第三方依赖纯标准库 Gate-0 七项门禁（内存合成 `4K` 与 `4×1080p` PNG 验证视觉理解、双轮视觉缓存复用、`8/8` `strict: true` 工具调用 + 思考双字段剥离、双半机 `<= 3.0%` TPOT 对称度） | Zone A1 实验节点 |
| `bin/05_run_intel_500_vllm.py` | 适配 `Qwen4` 双思考字段（`reasoning_content` / `reasoning`）与 `\boxed{}` 安全解析的 500 题智力防降智门禁（锚点 `91.2%`，P0 底线 `>= 90.0%`，支持 `.progress.jsonl` 断点续跑） | 控制面 / Zone A1 |
| `bin/06_run_ab_study.py` + `studies/wave1..wave5_*.yaml` | `InferBench Study` 双臂编排器（同机自动拆分 `-numa0/-numa1` 逻辑 `node_id` 防 `matched_node_parallel` 租约锁冲突，支持 `render-specs` 严格静态校验）与 Wave 1–5 规范 YAML | 控制面 / Zone B |
| `bin/07_pack_airgap_kit.sh` | UTF-8 LF / 私网 IP / `scan_text_for_secrets` 红线审计并生成 `dist/qwen4-35b-a3b-bw1100-tp2ep2-kit.tar.gz` + `SHA256SUMS` | Zone B 打包机 |

## 2. 外网预准备（Zone B）与内网 10 秒 `DTK 26.10` 底座判定（Zone A1）

```bash
# [Zone B 外网预准备] 魔搭优先拉取校验 SlimQuant W8A8 权重 + 生成离线一体工程包
./bin/01_prepare_weights.sh --mode download --dest-dir ./weights/hygon --sha256
./bin/07_pack_airgap_kit.sh
# （若摆渡跳板机限制单文件体积，可选执行 ./bin/01_prepare_weights.sh --mode pack 切分为 16 GiB 分卷）
```

摆渡至内网海光 BW1100 节点后，3 行命令确认 `DTK 26.10` S0 准入条件：

```bash
# 宿主机 rock 驱动 >= 6.4.2-V2.1.0 且 /dev/kfd + /dev/mkfd 均为字符设备 -> 直接走首选 DTK 26.10 镜像
modinfo hydcu 2>/dev/null | grep -E '^version:' || rpm -qa 2>/dev/null | grep -iE 'rock|hyhal' || dpkg -l 2>/dev/null | grep -iE 'rock|hyhal'
ls -l /dev/kfd /dev/mkfd /dev/dri /opt/hyhal /dev/shm
docker images | grep -iE 'dtk2610|vllm'
```

## 3. 内网 Day-1 四步分层点火与 5 波次 A/B 调优序列

```bash
# Step 1: 离线秒级校验权重、初始化 NVMe 编译缓存并启动 DTK 26.10 容器
tar -xzf qwen4-35b-a3b-bw1100-tp2ep2-kit.tar.gz && cd 0101-qwen4-35b-a3b-bw1100-tp2ep2
python3 ./bin/verify_weights_offline.py --model-dir /data/models/Qwen4-35B-A3B-channel-w8a8-slimquant
./bin/02_prepare_vllm_dtk.sh init-cache
cp env.bw1100.example env.bw1100.local
./deploy/docker_run_bw1100_dtk2610.sh

# Step 2: 容器内全量体检 + Stage-1 无投机基准点火（隔离验证 AITER + BoltOPs + ViT + PLE 驻显存，顺带预热 NVMe 编译缓存）
docker exec -it qwen4_35b_a3b_bw1100 bash -lc "cd /workspace/qwen4_kit && python3 ./bin/audit_bw1100_env.py && ./bin/03_half_node_ctl.sh smoke-stage1"

# Step 3: 切换双半机同参（A=:30010, B=:30020）并跑通 Gate-0 七项多模态与工具调用门禁
docker exec -it qwen4_35b_a3b_bw1100 bash -lc "cd /workspace/qwen4_kit && \
  ./bin/03_half_node_ctl.sh apply-wave gate0 && \
  ./bin/03_half_node_ctl.sh inspect-kv && \
  python3 ./bin/04_gate0_multimodal_verify.py \
    --endpoint-a 127.0.0.1:30010 --endpoint-b 127.0.0.1:30020 \
    --log-dir ./logs_half_A --log-dir ./logs_half_B"

# Step 4: 注册双半机（同机自动拆分 -numa0/-numa1 防租约互斥），渲染校验 Wave 1-5，完成调优与 500 题门禁后一键合流 :8000 生产池
python3 ./bin/06_run_ab_study.py register-half-services --node-a bw1100-node-01 --host-a 127.0.0.1 --host-b 127.0.0.1
python3 ./bin/06_run_ab_study.py render-specs --service-a svc-bw1100-qwen4-half-a --service-b svc-bw1100-qwen4-half-b
./bin/03_half_node_ctl.sh apply-wave w1
# 依次推进 w1..w5 及 05_run_intel_500_vllm.py 后一键零停机合流 4×(TP2+EP2) 统一高可用生产池：
./bin/03_half_node_ctl.sh apply-wave prod-merge
```

## 4. 现场异常单变量秒级逃生速查表

| 现场观测异常 | 根因定位 | 免改代码单变量秒级回退开关 |
| :--- | :--- | :--- |
| 首次拉起耗时 11–19 分钟未就绪 | AITER + Triton + 多桶 Decode HIP Graph 首次冷编译 | 保持 NVMe `/cache/qwen4_dtk2610` 挂载（二次重启压至 `< 90s`），K8s `startupProbe` 已放宽至 `1200s` |
| 首请求在 MTP 验证阶段挂死或报图捕获异常 | MTP 多步图捕获或 Indexer 共享边界 | `STAGE1_NO_MTP=1 ./bin/03_half_node_ctl.sh smoke-stage1` 隔离，或设 `MTP_INDEX_SHARE=0` |
| Rust 前端高并发偶发分词或请求反序列化 `500` | `VLLM_USE_RUST_FRONTEND=1` 与定制插件前端兼容边界 | `USE_RUST_FE=0 ./bin/03_half_node_ctl.sh start-both` 秒级回退至 Python Frontend |
| 4K 多图并发冲击触碰 `hbm_peak_pct > 92.0%` | 多模态 ViT 非静态瞬态激活峰值叠加 | 设 `GPU_UTIL=0.85 MAX_SEQS=24` 额外腾出 `4.32 GiB/卡` 动态安全区 |
| 存量节点仍运行 `vllm:0.28.1-dtk2610` 报未知参数 | 旧镜像未合入 `--use-replayssm` / `indexer_kv_dtype` | `COMPAT_VLLM_028=1 MTP_METHOD=qwen4_exp_mtp ./bin/03_half_node_ctl.sh start-both` |
