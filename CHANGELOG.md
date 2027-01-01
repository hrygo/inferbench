# 更新日志（Changelog）

本文件记录 InferBench 的所有重要变更。

格式参考 [Keep a Changelog 1.1.0](https://keepachangelog.com/zh-CN/1.1.0/) 原则（沿用本仓库 `## X.Y.Z — YYYY-MM-DD` 章节标题风格），版本号遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。

> **维护约定**：进行中的变更记入 `## Unreleased`。升级 `inferbench.__version__` 准备发版时，将 `Unreleased` 条目迁移到带日期的 `## <version> — YYYY-MM-DD` 章节（可用 `python .github/scripts/verify_changelog.py --version <version> --extract` 提取正文作为 Release Notes 初稿）。PR CI（`tests/inferbench/test_verify_changelog.py`）与 `Release distributions` workflow（`Validate release` job）均会运行 `.github/scripts/verify_changelog.py`，对缺失、空章节、重复、乱序或非 UTF-8 LF 格式直接阻断。

## Unreleased

### 新增
- **实时与离线集群拓扑图宿主泳道升级（共享零状态渲染与 EGM 加固）**：新增共享零全局状态渲染模块 `inferbench/interfaces/web_ui/app-topology-swimlane.js`，统一驱动实时拓扑（`app-topology.js` / `app-topology-helpers.js`）与离线只读镜像拓扑（`app-offline-topology.js`）的宿主分组泳道布局，消除 330+ 行重复代码并删除旧离线 SVG 死代码；收敛路由至计算池的单通道 HTTP / RDMA KV 总线（`ResizeObserver` 自适应对齐）、隔离进程健康态与宿主 HBM/温度告警（含单机独立部署卡片一致性）、精准展示 GPU 卡数及超 16 卡显式溢出徽章、动态适配 PD 泳道列数并保留混合集群 `unified` 补充池、补齐离线多集群可见标题与按集群隔离 RDMA 判定，并更新 `styles.css?v=20261231r2` 与脚本缓存版本号及打包白名单与回归测试。
- **预检内核 KFD/OOM 日志采集与 K8s 内存/SHM 审计字段（#264、#254）**：`preflight_builder.py` 升级 `kernel_hw_errors.txt` 采集带时间戳的 `dmesg -T --level=warn,err,crit,alert,emerg`（不支持时自动回退至 `dmesg --level=err,crit,alert,emerg`）并扩充 `kfd`/`amdgpu`/`hycu`/`hydcu`/`ttm`/OOM 过滤规则；`S0Auditor` 与 `s0_report.md.j2` 新增内核 OOM / KFD 日志计数、告警与最近样本摘录；`discover_k8s_inference_workloads` 在 `ext["k8s"]` 补齐只读内存请求/上限、`qosClass`、`/dev/shm` `emptyDir(Memory)` 容量上限及 `lastState.terminated`（如 `OOMKilled`）审计元数据，同时完整保留 NodePort 映射与白名单脱敏边界。
- **A/B/N 对照实验三步创建工作台、逐阶段负载调参与打分卡 v2（策略引擎、防 p-hacking 锁定与 What-If 沙盒）**：将 `#create-study-dialog` 升级为三步创建 Studio（拓扑与实验臂、场景负载参数矩阵 + 740px 右侧滑出逐阶段调参抽屉、打分与验收策略及实时契约蓝图侧栏），扩展 `StudySuiteSpec`（`recipe_id`、`atom_overrides` 1..32 阶段、`intensity`、`engine`、`load_mode`、`execution_policy`，默认值省略保持历史 `suite_checksum`）；统一领域打分策略 `inferbench/domain/scoring_policy.py`（6 套场景预设及别名兼容、6 级裁决、4 级证据等级、收紧式平台硬护栏与 `policy_sha256` 锁定）与评分引擎 `inferbench/adapters/analysis/scoring_engine.py`（动态 Goodput、Baseline=60 无秩反转分段效用评分、Holm-Bonferroni 校正），新增 `GET /v1/scoring-presets` 与无状态只读 `POST /v1/studies/{study_id}/scorecard/simulate` What-If 试算接口，并同步三层结果卡、离线只读镜像及 `tool_contract.json`（119 工具）。

### 修复
- **Web UI 同屏重复主操作按钮收敛**：移除总览页（`overview`）页头常驻的重复 `+ 单次压测` 主按钮与「最近实验」空卡中的冗余按钮，统一首屏静态兜底文案；在实验记录页（`runs`）与 A/B/N 对照页（`studies`）处于空态时自动隐藏页头右上角新建主按钮，仅保留空态引导卡唯一主入口（统一 `runs` 空态文案为 `+ 单次压测`），加载记录或活跃对照实验后再恢复页头新建入口，并补充跨视图主按钮互斥回归测试。
- **v2.6.0 架构审查加固——K8s PD/TCP 拓扑发现、RFC 9110 会话头校验、因果阶段时长隔离与多实例遥测去重**：修复 K8s 发现中 PD 分离 `--disaggregation-bootstrap-port` 在 `serve_port` NodePort 回退时的误绑定与 UDP/SCTP 协议端口混入；在领域层、Wire 注入、CLI（兼容 `--session-id-header ""` 禁用头）、Control API Schema 与 Web UI（含调参弹窗公共参数保存）全链路强制执行 RFC 9110 HTTP Header Token 校验，阻断 CRLF/空格/冒号注入；将 `router_session_affinity` 纳入 `DURATION_INCOMPATIBLE_PROFILES` 并在 `init_execution_context` 中对因果/双流阶段自动钳位 `duration_sec=0` 防止打乱多轮因果顺序；将多实例累计计数器对齐与 SQLite 1m/15m Rollup 去重优先级调整为 `instance_id > metrics_url`，消除 PodIP + `hostPort` 双别名重复累加及 NodePort 回退切换断层；收紧 `resolve_service_engine_usage` 对缺失实例与单别名非零部分负载的失败关闭判定，并在 `ArmPreflight` 兼容双参 `service_idle_checker`；接通 `ordered_by_session` 参数、排除冷首轮失败会话的伪热轮次、补充流式截断告警与多阶段洞察确定性配对；移除 `styles.css` 新增的移动端媒体查询并同步 `atom_catalog.py`、`EGM.md` 与架构边界测试。

## 2.6.0 — 2026-12-31

### 新增
- **SGLang Router 会话粘性 KV Cache 原子实验与 Web UI（#239、#234）**：新增 `router_session_affinity` Profile 与配套原子实验定义、路由执行与 SSE 聚合支持（`dp_routing_executor.py`、`runtime_routing.py`、`sse_aggregation.py`）、洞察提取器、CLI 展示、`tool_contract.json` 与 `inferbench-loadgen` Skill 同步，并在 Web UI 新增 `app-compose-router.js` 交互配置面板及完整回归测试。
- **对照实验服务下拉框显示优化与过期服务过滤（#261、#260）**：Web UI 对照实验目标服务下拉框改为「模型名 · IP:端口」展示顺序，并自动隐藏已过期服务，提升多服务选择可读性。

### 修复
- **Study 预检空闲判定按服务实例隔离引擎负载（#244、#240、#242、#243）**：新增纯领域模块 `inferbench/domain/engine_scope.py` 构建节点端点索引（支持 Pod IP 直连、`hostPort`、NodePort 与 `hostNetwork` 别名去重，归属歧义/不完整时失败关闭回退节点总计）；控制面 `_lookup_study_service_topology` 与 `ArmPreflight` 透传 `member_engine_scopes` 与诊断字段；Node Agent 补齐 `per_instance` 身份标注与别名指标去重（#243）；K8s 拓扑发现解析 NodePort 映射并支持 NodePort 探测回退（#242）。
- **多实例单端口采集超时恢复与重启引发的累计计数器虚假跳变修复（#235）**：新增按实例端点键（`metrics_url` / `instance_id`）对齐的增量计算与跨丢帧基线追踪机制（`compute_aligned_instance_counter_delta`、`merge_telemetry_counter_baseline`、`RetractionDeltaTracker`），统一接入 `evaluate_telemetry_alerts`、`FleetObservabilityService` 与 `AutonomousRunUseCase` 单节点/多节点实时监控及阶段后置合并，避免单端口采集超时恢复或单容器重启归零时跨实例错减产生虚假的 `engine_retracted_spike` 告警、误熔断或漏报跨拍真实回退；去重 `aggregate_engine_metrics` 中的重复 `metrics_urls`；重构 `telemetry_maintenance.py` 的 `1m` / `15m` Rollup SQL，对多实例数组样本按 `(node_id, inst_key)` 去重并做独立窗口单调差分与活跃生成时间跨度速率归并（完整保留 `WITHOUT ROWID` 主键范围索引与标量回退），消除采集恢复拍的百万级虚假 `tok/s` 与回退毛刺。
- **SGLang Worker URL 端口与 `@<dp_rank>` 后缀误脱敏修复（#236）**：收紧 `inferbench/domain/policies.py` 中 `redact_text` 与 `scan_text_for_secrets` 共享的 `_DSN_PASSWORD_RE` 匹配边界，对合法主机与 `<0..999>` DP Rank 的 `<http|https>://<host>:<1..65535>@<dp_rank>` 路由地址（含尾部 `/` 路径与前导连字符场景）精确豁免，完整保留 SGLang Router `--worker-urls` 端口号并通过离线镜像密钥扫描，同时确保纯数字密码、空用户名凭据、十进制/简写 IPv4 Basic Auth 及前导连字符凭据地址 100% 脱敏。
- **EvalScope 1.x SQLite `benchmark_data.db` 逐请求轨迹解析支持（#237）**：在 `EvalScopeAdapter.parse_traces` 中新增零外部依赖标准库 `sqlite3` 只读解析 `benchmark_data.db` 回退路径（锚定主 `benchmark_summary.json` 同目录避免 `--sla-auto-tune` 多轮拼接，支持只读目录下无 `-wal` 残留文件的 `?mode=ro&immutable=1` 回退），动态探测结果表与安全标量列（跳过 `request`/`response_messages` 原始负载列并对错误文本先执行 `redact_text` 脱敏），将秒级延迟归一化为毫秒级 `RequestTraceRecord`（逐请求 `itl_ms` 对齐 P95 口径，`ttft_gt_120s_count` 对齐 2xx 成功请求口径，`trace_source="evalscope_sqlite_db"`），消除 `evalscope` 与 `httpx` 混合引擎实验因退化为 `generic` 聚合级引发的误判 `WARN`。
- **非推理旁路容器 CrashLoop 重启与瞬态探测元数据引发的拓扑版本号高频空转抑制（#238）**：扩充拓扑指纹瞬态剥离集（保护引擎 `runtime_config` 自身配置键不被误删）并对无序集合字段做确定性排序，补齐全量结构化服务变更字段与 Agent 回环地址归一化前原始指纹比对（消除 `needs_sync` 心跳同步死循环）；新增 `is_inference_relevant_container`（含多容器 Pod 旁路容器端口/名称精细区分及跨快照推理容器 CrashLoop 关联连续性）与 `inference_topology_fingerprint`，在完整保留所有容器快照可见性的前提下抑制同节点非推理容器重启抖动。

## 2.5.0 — 2026-12-31

### 新增
- **大流量开环/时长多进程扩容、流式 O(1) 稳态聚合、统计级序贯 SLO 拐点搜索与 Study 稳态记分卡演进（#221）**：下沉拆分多进程协调器 `mp_coordinator.py`（使 `httpx_engine.py`、`httpx_transport.py`、`transport_common.py` 与 `multi_arm_comparator.py` 全部收敛至 `<= 650` LOC），将 `warmup_requests` 与串行 `prefix_prime_barrier` 统一前置至父进程执行并解除高并发开环（`request_rate > 0`）与非浸泡定时阶段（`duration_sec > 0`）的多进程门控（计次开环采用父进程预计算单调时刻表轮转分片，定时泊松/突发流采用泊松叠加 `λ/K` 或步进分片，配合共享未来 `t0_epoch_ns`/`deadline_epoch_ns` 起跑屏障、按分片均摊内存上限与无锁字典跨进程归并 `OpenLoopPacingCollector` / `LiveAccumulator`）；新增 `steady_state_stream.py` 为 `.jsonl.gz` 落盘阶段提供单流两遍扫描精确稳态计算、为无落盘 `> 50k` 高 RPS 长跑提供 1s 固定分桶 `TimeBucketSteadyStateAggregator` 有界内存稳态聚合，并将 `EventLoopLagMonitor` 升级为 `BoundedReservoir` O(1) 内存；新增 `open_loop_overload_policy`（`queue` | `shed_counted` 显式统计 `omitted_arrival_count` 与 `CLIENT_OVERLOAD_SHED`）并将瞬断重试退避休眠移出 `in_flight_sem` 槽位占用；升级 `slo_knee_point_finder` 支持倍增粗精探索、Wilson 95% CI 序贯早停与按批追加采样、可选 `step_cooldown_sec` 冷却隔离及收敛后在 `knee_rps` 上执行独立 `n >= 100`（`stable`）确认步作为顶层指标真源（同步更新 Web UI 蓝图预估文案）；`StudySuiteSpec` 与 `MultiArmComparator`（拆分 `scorecard_basis.py`）新增 `scoring_metric_basis = "full_span" | "steady_state"`（默认值不入 `suite_checksum`），并在 `ComparabilityGuard`、记分卡胜负裁决与帕累托前沿中拦截/降级 `sample_confidence == "smoke"`（`STUDY_ARM_SMOKE_CONFIDENCE`）或客户端限流 `open_loop_pacing.rate_throttled == true`（`STUDY_ARM_CLIENT_THROTTLED`）的实验臂为 `INCONCLUSIVE`。
- **节点端遥测采样器负载与租约双感知自适应切频及租约即时唤醒（#211、#158）**：统一 `BackgroundTelemetrySampler`、`NodeAgentService` 与 CLI `serve-agent` 默认活跃采样间隔为 `5.0s`，新增 `--telemetry-idle-interval` / `INFERBENCH_TELEMETRY_IDLE_INTERVAL_SEC`（默认 `15.0s`，自动钳位至 `[active_interval_sec, 15.0s]`，确保兼容控制面 `2 * 15s` 同步超时边界与 `1m` Rollup 速率差分密度；设为 `<= 0` 或等于活跃间隔时锁定 `fixed` 固定频率）；实现「活跃租约 + 本地运行中压测任务 + 推理引擎在途/排队流量（顶层及 `per_instance` `running_requests > 0` / `queue_depth > 0`）」双感知自治状态机，升频零延迟、连续 `3` 拍零租约且零请求迟滞降频至 `15s`（将百节点常态空闲遥测写入削减 `66.7%` 且不损失线上真实流量曲线精度）；采用 `Condition` + 单调唤醒序号在 `acquire_lease()` 与 `start_local_bench()` 时毫秒级即时打断空闲长休眠补采首帧（带 `0.2s` 活跃态合并防风暴）；在 `/v1/telemetry/status` 暴露 `mode`（`active`/`idle`/`fixed`）、`effective_interval_sec` 与 `idle_interval_sec`，支持 `POST /v1/telemetry/sampler/start`（及控制面代理与 `tool_contract.json`）可选传 `idle_interval_sec` 或仅传 `interval_sec` 锁定手动高频，并同步更新 Web UI 节点观测抽屉采样状态展示。
- **工作负载真实度增强——ISL/OSL 分布方差、零依赖 `/tokenize` 自动校准与真雪球多轮 Agent 会话（#215）**：在 `ExecutionPolicy`、`StudySuiteSpec`（默认值不写校验载荷，完整保留历史 `suite_checksum`）、阶段 `extra_params` 与 Web UI 调参弹窗新增 `input_range_ratio` / `output_range_ratio`（`0.0..0.95` 解耦确定性随机种子采样，保证 OFAT 单变量不变性）与 `prompt_length_calibration`（`off`/`auto`），向 `vllm_bench` 透传标量 `--random-range-ratio`、向 `sglang_bench` 经 `1 - r` 换算透传下界乘子 `--random-range-ratio`（单侧区间 `[L*(1-r), L]` 并记录 `extra.warnings`）、向 `evalscope` `random` 数据集透传 `--min-prompt-length`/`--max-prompt-length` 与 `--min-tokens`/`--max-tokens`；新增零外部依赖预发压校准模块 `token_calibration.py`（`prompt_length_calibration=auto` 与 `chars_per_token_override`，在 `HttpxAsyncLoadGen.run()` 构建纯内存 Profile 前以 `2.0s` 超时及同进程有界 TTL 缓存调用 `POST /tokenize` 动态反算 `chars_per_token` `[0.5, 12.0]` 并阻断跨源 3xx 重定向，`404`/超时自动无感降级至 `code=3.0` / `cjk=1.8`（支持 `corpus_lang` 自动识别）/ `prose=4.0` 启发式并记录 `extra.token_calibration`），`ComparabilityGuard` 新增按阶段跨臂校准漂移与非法值诊断告警 `COMPARABILITY_CALIBRATION_MISMATCH`；`coding_long_horizon` 新增 `context_growth_mode="snowball"`（默认 `fixed_budget` 兼容不变，支持 `max_context_tokens` 滑动窗口上限保护）构造前缀严格递增的多轮 `messages` 历史，新增信号量解耦因果会话调度器 `causal_scheduler.py` 使虚拟 `sessions` 在 `tool_pause_ms` 思考停顿期及开环限流等待期释放活跃 HTTP 并发槽位（异常失败即刻取消兄弟会话），并将多进程预热前置至主进程独立客户端且引入方差感知 LPT 分片 `partition_requests_lpt`。
- **平台与集群一键升级图标、UI/UX 与全流程闭环优化**：升级顶栏与节点页升级/上传图标（duotone `#ic-upgrade` / `#ic-upload-pkg`，替换原始 `↥`），为顶栏入口增加五态感知徽章；重构平台升级弹窗为 5 步向导（拖放上传与实时速率/取消、误传 Agent 包智能引导、磁盘/权限/阻塞三卡片预检、`可升级/重装/降级` 分级推荐与一键升级策略折叠、同窗内嵌 Agent OTA 进度与重启后页面重载引导）；`GET /v1/system/installer-packages` 向后兼容新增只读 `preflight` 字段；修复关闭 Agent OTA 进度弹窗清空在途任务及弹窗内显示原始英文状态的问题，并补齐活动流升级/OTA 事件中文化与跳转入口。

### 修复
- **未传 `effective_dp_size` 时缺号 Rank 的 DP 宽度推断修复（#229）**：`compute_dp_skew_metrics()` 在未显式传入 `effective_dp_size` 时改由最大观测非负整数 Rank（`max(rank) + 1`，带前导零规范化与 `MAX_INFERRED_DP_SIZE = 1024` 异常上界保护）推断实际 DP 宽度，消除中间零请求缺号 Rank 被漏算导致的路由偏斜漏报。
- **实验与阶段名称全视图中文化与前端单一真源收敛**：在 `app-blueprint.js` 抽离统一的 `InferBenchStageDisplay`（含全局目录缓存、`onCatalogReady` 订阅与声明式 `DYNAMIC_STAGE_RULES` 动态后缀解析），统一 Study 实时任务横幅、方案臂/记分卡/阶段过滤、聚合向导、离线 Study、运行列表、观测、缓存清理条与活动流中的中文实验与阶段展示（原始 `stage_name` 保留于接口、存储与悬停提示中以便追溯）；后端在 `LiveRunTracker`、阶段 SSE 事件与 Study 记分卡中保留真实 `atom_id`，并将组合实验、预设及 Study S4 复核的默认实验名称中文化。
- **区分清缓存接口调用成功与冷态权威已验证并隔离未验证冷态 A/B 样本（#202）**：将清缓存结果拆分为双轴模型 `flush_status`（HTTP 调用结果）与 `cold_verification_status`（`verified` / `failed` / `unverifiable` / `not_requested` 四态冷态证明），修复 SGLang 缺失可驱逐指标时被误判已验证、SGLang Host HiCache 残留未检查（`SGLANG_HICACHE_REMAINING`）、vLLM 非权威缓存占用指标无法证明目标前缀已驱逐（标记 `VLLM_METRICS_NON_AUTHORITATIVE`）及 `ArmPreflight` 读取不存在字段 `overall_status` 的盲区；补齐首阶段 `env_probe -> cold` 自动清理触发与 Study `cache_cleanup_enabled=true` 多轮复测（`replicates > 1`）冷阶段前自动清理映射；新增 `cache_cleanup_cold_verification`（`off` / `lenient` / `strict`），在 `strict` 下于冷阶段发压前失败关闭阻断（`CACHE_COLD_STATE_UNVERIFIED`），在 `lenient` 下保留原始阶段与 Trace 但排除 `cold_ab_eligible=false` 样本进入 `cold_vs_warm_speedup`、`PerfComparator` 与 `MultiArmComparator`（输出 `COLD_STATE_UNVERIFIED_EXCLUDED` 告警与 Web UI 双轴展示）；新增独立单副本同长前缀（`>= 2048` tokens，禁止轮换前缀与禁止以 TTFT 充当命中依据）5 步冷态重置与无清缓存负对照验收模块及 `scripts/verify_engine_cold_reset.py`。

### 变更
- **控制面本地文件产物生命周期治理与四重引用完整性保护（#210）**：新增纯领域策略与报告模型 `domain/retention_policy.py`（`StorageRetentionPolicy`、`ProtectedRunSet`、`StorageGCReport` 及节点归属解析器）、端口 `StorageLifecycleRepoPort`、SQLite 仓储 `SqliteStorageLifecycleRepo` 与应用层回收器 `StorageGarbageCollector`（`application/storage_gc.py` + `storage_gc_domains.py`），接入 `FleetObservabilityService` 5 分钟后台维护周期与本地 CLI `inferbench storage status|gc`（支持 `--dry-run`、`.env` `INFERBENCH_*` 阈值及低磁盘水位告警）；对 `artifacts/_preflight/` 实施按节点保留最近 N 份、TTL 与容量配额并在 `MirrorExporter` 预览与打包中按目标节点域（含 `service_id` 成员节点）过滤仅携带每节点最新 N（默认 `1`）份快照；对 `exports/` 实施 TTL、条数与容量配额及磁盘缺失自愈，采用最新优先配额窗口防止旧受保护产物饿死新产物，回收前先清理过期 `.staging/` 硬链接并原子将 `control_exports` 与内存缓存流转为 `status="expired"`（清空死链 `download_url`，下载与二次暂存统一返回 HTTP `410 Gone`）；对 `artifacts/<experiment_id>/<run_id>/` 实施非终态实验/任务、活跃节点/设备租约、未归档 Study（`status != ARCHIVED`）及在途镜像导出的四重引用保护，仅裁剪冷流原始日志 `*.jsonl.gz` 而完整保留 SQLite 账本与 `.json` 摘要/环境快照。

## 2.4.0 — 2026-12-29

### 新增
- **开环防协调遗漏调度、稳态时间窗截取与 SLO 拐点统计分辨率升级（#214）**：新增单调开环到达调度器 `OpenLoopSchedule`、`OpenLoopPacingCollector` 有界蓄水池与低 FD 安全并发执行器消除协调遗漏（Coordinated Omission，传播子任务异常并支持 `open_loop_cap_by_concurrency` / `open_loop_unbounded` 与可中断等待；`urllib` 回退统一 `256` 并发上限与 O(1) 跨度记账），在 `RequestTraceRecord` 与 `extra.open_loop_pacing` 中追踪首派前 `client_queue_delay_ms` / `server_ttft_ms` / `scheduled_ttft_ms` 双口径延迟与抗抖动 `rate_throttled` 标记，外部压测器仅在 `request_rate > 0` 且 `open_loop_unbounded=true` 时省略 `--max-concurrency` 并统一输出 `extra.sample_confidence`；新增纯领域稳态截取引擎 `domain/steady_state.py`（`steady_state_window_mode=full_concurrency|trim_pct`、`validate_steady_state_config`、`token_overlap`、`full_concurrency_duty_ratio`、失败占位扫描、开环回退与 `skipped_stream_truncated` 显式降级），拆分 `sse_aggregation.py` 并保持 `LiveAccumulator` O(1) `goodput` 与 `MAX_IN_MEMORY_TRACES=50_000`；将非因果/非双流/非采集吞吐阶段的 `duration_sec` 与 24h soak 检查点解耦（支持 `enable_soak_checkpoint` 与 `auto` 回落 `httpx`）并同步 `StudySuiteSpec`；升级 `slo_knee_point_finder` 默认单步采样至 `20`（`scheduled_ttft_ms` 判定、分离 `knee_attainment_ci95` / `best_step_attainment_ci95`、`low_resolution_warning` / `client_throttled_warning` 与 `status="client_throttled"`）。

### 修复
- **100 节点规模遥测存储热路径重构与 Study 空闲探测修复（#209）**：拆分 `telemetry_sqlite.py` 为单写常驻连接 + `query_only=ON` 只读连接池（`_telemetry_conn_pool.py`）、按桶对齐且带 5 小时回溯下界保护的增量水位线 `1m`/`15m` Rollup 与部分索引 TTL 淘汰（`telemetry_maintenance.py`）及存储门面（均 `<= 800` LOC），确定性命中 `WITHOUT ROWID` 复合主键范围检索并修正 `engine_output_tok_s_max` 峰值口径；将 `FleetObservabilityService.sync_once()` 改造为有界并发拉取 + 单事务批量落库、单调样本时间戳告警防倒退并跳过新鲜心跳周期内的冗余 `telemetry_status` RPC；修复 `ControlPlaneService._check_study_node_idle()` 方法名漂移与设备卡遥测缺失假空闲盲区（失败关闭），并在 `shutdown()` 优雅释放遥测连接池。

## 2.3.0 — 2026-12-29

### 新增
- **执行蓝图多阶段独立调参与阶段数自定义（#208、#216）**：后端 `compose_experiment_spec` 新增 `overrides[atom_id]["stages"]`（`1..32` 阶段，工具类原子上限 `1` 阶段）支持逐阶段独立配置并发、请求数、Prompt/Max Tokens、标签与 `extra_params`；Web UI 调参界面升级为居中模态弹窗，分离公共参数与逐行阶段表，支持区间/步长快捷生成阶梯（如 `1-10`、`2-20:2`）、多模板正交展开、子阶段直达入口及复刻实验完整还原。
- **中文 `CHANGELOG.md` 双层校验门禁（#212）**：新增 `.github/scripts/verify_changelog.py`（支持结构校验、版本核验与 `--extract` 正文提取），并同时接入 PR CI（`tests/inferbench/test_verify_changelog.py`）与 `Release distributions`（`Validate release` job），防止发版遗漏版本章节、重复/乱序或提交空章节。

### 修复
- **原子实验参数执行精度修复（#213、#217）**：改进 LoadGen、原子实验目录与 Web UI 的原子实验参数传递与执行精度。
- **外部发压器输出目录隔离（#205、#204）**：按阶段（stage）与重试次数（attempt）隔离外部发压器输出目录，消除重试与多阶段产物冲突。
- **离线镜像二轮加固（#206）**：采样缺口大于 `max_rate_gap_sec` 时保留 TTFT/TPOT 累计直方图步进增量（避免丢失整窗请求），仅抑制单点宽表 P95 尖峰；`DELETE /v1/mirrors/batches/{id}` 返回权威 `active_batch_id`；实例曲线接口拒绝空 `instance_id` 与倒置时间范围（`from_ns > to_ns`，返回 HTTP `400`）；本地导出转暂存复用 `precomputed_sha256`；统一 `query_series_from_wide_gz` 的点投影逻辑；同步离线 Web UI 各 Tab 与抽屉中的激活批次状态。
- **Web UI 换行与原子元素挤压修复（#207）**：系统性消除不优雅换行与原子元素挤压折行，补充动态文本令牌边界截断与终态回归校验。

## 2.2.0 — 2026-12-29

### 新增
- **A/B/N 对照实验全自动闭环与离线镜像隔离（#199、#188）**：完善 Study 自动调度、双图联动报告，以及物理隔离的离线镜像只读 Study 视图。
- **Agent Skills 版本感知与自动同步闭环（#201）**：在控制面响应头、manifest、CLI、Web UI 与 `sync_skills.py` 中建立统一版本与内容摘要感知及自动同步机制，防止客户端技能与服务端契约漂移。
- **推理引擎缓存清理动作与自动策略（#189、#174）**：编排器、节点 Agent 与 Web UI 支持在臂间/阶段间执行推理引擎缓存清理动作及自动清理策略。
- **编码与基准场景单路性能（`c=1`）测试（#193）**：LoadGen、原子实验目录与 Web UI 支持 `c=1` 测试档位。

### 修复
- **离线分析曲线、多引擎时延与查询入库性能（#200）**：修复离线分析曲线 404 与多引擎时延缺失；加固冷启动/重启直方图、索引排序、流式曲线与连接池生命周期。
- **Study 交互与回归（#173、#178、#179、#187、#194）**：修复轨道臂渲染、记分卡回放、JSON 导入 Study 预检回归测试、目标服务下拉可读性与遮挡、以及状态标签挤压未居中问题。
- **Web UI 可访问性（#191、#181–#186）**：修复对比度、焦点陷阱、键盘可访问性与离线容器换行问题。

### 变更
- **桌面最小视口边界（#190）**：明确 Web UI 仅面向桌面端，最小支持 13 寸屏（`≥ 1280px`）。

## 2.1.0 — 2026-12-28

### 新增
- **单文件离线 HTML5 周报生成器（#153、#154）**：新增 `scripts/weekly_report/` 与 `tools/skills/inferbench-weekly-report/`，支持基于 `inferbench.mirror.v2`、`inferbench.weekly_facts.v2` 与 `tuning-evidence-publication/v2` 生成零外部依赖、单文件离线 HTML5 汇报页，包含跨多周耦合趋势图、交互式 A/B/N 四联视图及 `humanize.py` 中文化表达。

### 修复
- **普通用户 Study 工作流与拓扑服务同步（#169）**：普通用户现可创建并维护自己创建的 Study（他人操作返回 `403`），支持从全局拓扑同步服务；同步对齐归属回归测试、API 与 Web UI 契约。
- **控制面安装导出本机架构 Agent 包（#167、#168）**：控制面安装时现场导出本机架构 Agent 种子包，修复同架构节点部署找不到匹配包的问题。
- **执行详情中文阶段标签（#150、#152）**：执行详情、goodput 表、实时态势步骤条与台账备注统一展示中文案例名与阶段档位，原始标识保留在副标题与 tooltip。
- **v2.0 Agent Skills 与契约对齐（#166）**：对齐 `.agents/skills/`、`tool_contract.json` 与同步门禁测试至 v2.0 API。
- **发布流水线**：将 Agent 制品下载范围收敛至原生架构 Agent 归档。

## 2.0.0 — 2026-12-28

### 新增
- **统一离线导出、导入与隔离镜像分析平台（`inferbench.mirror.v2`）（#151、#157、#161）**：合并 PR #155 与 #156，落地端到端离线镜像平台，支持流式导出进度、Upload-Once 暂存/提交、隔离只读 `mirror.db` 分析，并完成 4 轮 EGM Web UI 打磨。
- **桌面端左侧边栏导航重构（#163）**：重构控制面桌面端左侧导航布局。

### 变更
- **破坏性变更——纯文本 HTTP-first Skills 与 CLI 精简（#160）**：移除冗余的 `inferbench api` 包装命令，将 Agent Skills 收敛为纯文本 HTTP-first 分发包（`inferbench-agent-skills-<ver>.zip`）。
- **文档与技能同步（#159）**：同步更新统一离线导出、导入与镜像分析相关的 Agent Skills。

### 修复
- **旧版离线快照表迁移（#162）**：在 migration 008 之前兼容升级旧版 19 列 `offline_snapshots` 表。
- **离线镜像体验与本地 K8s 脚本（#164、#165）**：优化镜像表格展示、修复导出体积估算与批次同步、收紧离线拓扑卡片并对齐本地 K8s 脚本至 v2 镜像。

## 1.6.4 — 2026-12-25

### 修复
- **Parity、SLO 拐点搜索与引擎契约对齐（#148）**：
  - Parity top-5 KL 改用共享 token 并集与相对缺失下界，输出 overlap/coverage/step-gap 诊断，无有效可比请求对时返回 `None` 而非伪造零漂移。
  - SLO 拐点搜索区分 `bracketed`、`lower_bound_failed`、`upper_bound_saturated` 与 `budget_exhausted`，仅在容差范围内收敛时置 `converged=true`，汇总全部探测轨迹统计并取自同一最佳通过档位。
  - 引擎能力解析成为显式外部引擎前置条件与固定引擎原子的唯一门禁：`env_probe_and_liveness` 仅接受 `auto`/`httpx`，全局及单原子覆盖均拒绝显式外部引擎。
  - 原子元数据直接从声明推导评测归档 Profile，移除未注册的 `intel` 响应校验器，并以测试锁定 5 个预设阶段形态、校验器/洞察注册表及主 Profile 一致性。
- **K8s 模拟 LLM 契约对齐（#149）**：使本地 Kubernetes `mock_llm_server` 对齐 `v1.6.3` 模型契约。

## 1.6.3 — 2026-12-25

### 新增
- **控制面原地升级与批量 Agent OTA（#90、#106、#127）**：支持静态备份与 60s 看门狗自动回滚的零摩擦平台升级、金丝雀与受控并发 Agent OTA、代理绕过、异步上传及 Web UI 一体化升级。
- **MECE 原子目录与可配置编排（#117、#118、#119、#120、#133、#137–#139、#147）**：将 `httpx` 发压拆分为单一真源模块，扩展可配置编排与原子实验最佳实践，实现 100% MECE 目录映射。
- **每会话长前缀与 Web UI 渐进披露（#89、#91、#92、#99）**：暴露每会话前缀池与调优参数，完善跨视图渐进披露、语义分组、验收标准与 sparkline 体验，以及执行蓝图中文案例名/档位（#97）。
- **Agent-First 对齐与宣传套件（#107、#115）**：补齐 Agent-First 能力缺口，交付独立运行时指南与宣传视频套件。
- **文档（#126）**：新增 GLM-5.3 BW100 调优方案。

### 修复
- **发压、评测与策略保真度（#93、#94、#95、#101、#102、#104、#108–#113、#134、#136、#140–#143、#145、#146）**：修复空遥测处理、失败阶段卡元数据、静态预留之上的显存压力归因、诚实预热窗口与缓存命中证据、`intel_5d_eval` 评分对齐、SGLang/本地 tokenizer 前置条件、实时门禁告警行为、阶段停止归因、K8s mock SMI/模型证据及原子评测引擎契约。
- **服务发现、遥测与 SSE 刷新范围（#98、#103、#105、#114）**：识别 `sgl-router` 容器并拆分同 Pod 混布路由进程，HTTP 400 时强制刷新过期拓扑缓存并回退自动发现，收敛 SSE 刷新范围以保留实验抽屉状态，并修复 loadgen 运行时指南审计问题。

## 1.6.2 — 2026-12-24

### 新增
- **自定义验收标准（#86、#88）**：支持可配置验收标准、忽略模式、实验验收标准前置重构及 UI 可读性优化。
- **文档（#81、#82、#84）**：新增昇腾 2×910B3 W4A8 部署基线与 A/B 调优方案、辅助小模型选型方案（120 条评测集）及 v1.6.0+ 原地升级/OTA 设计。

### 修复
- **可达目标 URL 与端到端韧性（#83、#87）**：允许独立于节点 `host_ip` 的可达 K8s/网关 target URL，放宽过严校验提升端到端流程韧性。
- **Web UI 打磨（#85）**：卡片防溢出、拓扑/观测体验优化、均衡 4×2 网格，修复趋势卡指标名称截断。

## 1.6.1 — 2026-12-24

### 新增
- **24 小时节点注册码与每节点 Token（#79）**：简化节点纳管流程，无需分发集群管理员 Token。
- **带版本号发行包与 Tag 精确 Skills 校验（#72、#73）**：发行包文件名携带版本号，并在发布时强制校验 Agent Skills 与 tag 完全一致。
- **Web UI SVG 背景与有界 SSE 窗口（#74）**：优化 8 视图 SVG 背景并在 VDI 环境保持常驻动效；SSE 活动窗口限制为 100 条并按序列号去重。
- **文档（#63）**：新增 DeepSeek-V4.1-Flash-1214 海光 8×BW1100 部署方案（v3.2）。

### 修复
- **OpenAI `/v1/models` 校验与发现过滤（#75、#76、#80）**：加强 `/v1/models` 校验、复用共享 `parse_openai_models_payload`、保留非回环主机地址并过滤空模型服务。
- **Study 预检竞态与服务卡片（#77、#78）**：在 reconciler 竞态后重试 `preflight_arm` 的 `RUNNING` 状态转换，打磨服务卡片与设计 token，保持 `app-studies.js` 在 800 LOC 预算内。
- **可选 macOS 发行包**：默认将 `BUILD_MACOS_RELEASE` 设为显式开启，避免托管 macOS runner 容量受限阻塞 Linux 发布。

## 1.6.0 — 2026-12-24

### 新增
- **多臂 A/B/N 对照实验平台（#54、#71）**：实现 `two_arm_ab` / `multi_arm_matrix` / `ofat_orthogonal` / `multi_track_tournament` Study，复用真实 Experiment/Run 执行，支持配对 Bootstrap 置信区间、崩溃可恢复回滚日志、异步 Study 任务、门禁监听、封板修订、带回退晋升的 S4 验证、工作台体验闭环及 `inferbench-study` Skill。

### 修复
- **失败关闭安全与打包（#54、#61、#62）**：加固 Study 预检与不可达 Agent 租约检查为失败关闭，将 Study adapter 包纳入 wheel，使 Study 契约夹具与工作目录无关，补充解压产物嵌套诊断并在本地 Kubernetes 中验证 canonical 安装器。

## 1.5.0 — 2026-12-23

### 修复
- **发布流水线**：对齐 canonical 发行资产名称并恢复 ZIP 解压逻辑。

### 变更
- **CI/发布**：移除慢速 QEMU 跨架构 CI 任务，将 macOS ARM64 发行包改为可选构建。

## 1.4.1 — 2026-12-23

- **发布修复**：改用原始 ZIP 下载并用 Python `zipfile` 解压，避免流式 unzip 误判数据描述符导致大体积安装器在发布校验前丢失。

## 1.4.0 — 2026-12-23

- **MECE 发行制品矩阵**：仅发布 2 个统一安装器、2 个完整独立 Linux Agent、macOS ARM64 分析包、wheel、sdist 与 `SHA256SUMS`；每个安装器逐字节内嵌另一架构完整 Agent 及 manifest/校验和。
- **控制面双架构预置**：所有 canonical 安装器均校验内嵌 Agent 仓库并自动预置 x86_64 与 aarch64 完整 Agent，异构节点免手工上传；legacy `.run` 与 role/offline-kit 仅保留本地开发用途。
- **打包与验证**：采用共享载荷裁剪与显式 `agent`/`installer` profile，增加归档完整性/SHA-256 校验器、原生 x86_64/ARM64 Docker 与跨架构交付门禁，同步更新发行说明、部署文档与全部 Agent Skills。
- **使用体验**：打磨 Web UI 登录/拓扑界面，发布 DeepSeek-V4-Flash 路由/Kubernetes 验证方案。

## 1.3.0 — 2026-12-23

- **拓扑感知原子路由**：新增路由策略/分类/指标模型、migration 005 路由元数据、感知路由的发现与规划、引擎能力校验、共享 DP-rank/session/shard 执行器、重发现 API/CLI 以及报告中的路由偏斜告警。
- **推理服务与拓扑加固**：将服务端点与宿主机端口映射缝合进拓扑图，精确化设备级租约冲突检查，持久化服务更新校验与拓扑指纹，预留全部多节点计划目标，并支持已发现服务的恢复与刷新。
- **接入、Web UI 与 Skills**：用户与管理员接入切换为纯远程 API + 离线 Skills 分发，实验操作按归属鉴权，优化侧边栏/顶栏、图标、防闪屏启动恢复、执行抽屉指标与采集器告警。
- **分发与安装器加固**：输出自描述分角色 `.tar.gz` 与统一离线包，强制控制面完整性门禁，将 `web_ui` SVG 资源纳入 package data，升级时追加个人管理员 Token，新增 `/v1/agent/agents-md` 发现与安全 `setup` 同步，加固 SSH 临时 Token 文件名。
- **文档**：发布 v2.0 DeepSeek-V4-Flash 双轨 A/B 方案（含 TP-only 与 DP4+EP4 手册及 SGLang prefix-match / sgl-router 亲和规范）。

## 1.2.0 — 2026-12-23

- **多厂商遥测与拓扑**：完整支持 Hygon、Ascend 910B3 与 NVIDIA GPU 遥测、健康检查与拓扑采集；加固 NUMA、PID、端口与 Prometheus 解析；新增逻辑 `InferenceService` 模型、REST API 与服务视图，支持多节点原子租约与设备级隔离。
- **安装、接入与 RBAC**：打通安装、升级、用户生命周期与 Skills 全流程；新增持久化个人管理员 Token、`inferbench setup`、用户管理 CLI/Web UI、顶层 `AGENTS.md`，并在所有离线包内随附 10 个 Agent Skills（51 个工具）。
- **证据与发压**：新增逐请求外部引擎证据血缘与显式聚合降级、可断点续跑的浸泡验收与资源审计、vLLM 原生扩展预检，以及 `httpx2` 客户端吞吐上限与多进程扩缩容基准。
- **安装器与发布加固**：离线安装全程输出进度，统一 `.run` 预置双架构 Agent 包，无控制终端时跳过交互式管理员 Token 提示，为自举 Agent 健康探测鉴权，并对齐发行校验逻辑。

## 1.1.0 — 2026-12-22

- **发布与 CI 加固**：拆分 Python 构建与隔离 extra 测试，所有 Actions 锁定 commit SHA，采用最小权限与可复现构建时间戳，新增原生 ARM64 离线包 E2E 门禁，并基于实际发布资产自动生成平台与用途表。
- **HTTP 与离线打包**：将 `control`/`agent`/`dev` extra 迁移至 `httpx2`（保留公开引擎 ID `httpx`）；新增固定版本的断网 ARM64 验收套件，覆盖成功、故障、超时、取消与零残留清理。
- **多用户控制面与评测覆盖**：新增个人 Token、共享实验规划、按归属独占租约与锁安全 Agent 调用；内置智能评测集扩展至 500 题，收紧原子实验 Profile、预热、结构化输出门禁与 19×4 引擎语义能力矩阵。
- **发压保真度与路由**：优先采用服务端 SSE usage 并兼容不支持 `stream_options.include_usage` 的后端，拆分 reasoning content 与计分输出，新增网关感知自动 DP-rank 路由与 `ignore_eos` 透传。
- **Web UI、Skills 与文档**：紧凑化节点卡片与遥测，优化观测抽屉，以 diff 渲染消除切卡抖动，打通全环境 Agent Skills 安装闭环，解耦远程 Agent 与本地 CLI，并精简 README/部署指引。

## 1.0.1 — 2026-12-22

- **发行流水线**：新增 `release.published` GitHub Actions workflow，校验 release tag 与 `inferbench.__version__`，构建 sdist/wheel、双架构离线包与 `.run` 安装器及 macOS ARM64 分析包，在最小权限 publish job 中附带校验和与构建溯源，且绝不覆盖已有资产。
- **macOS ARM64 离线分析包**：新增 `inferbench build-analysis-bundle` 与 `MacOSAnalysisBundleBuilder`，产出自带 Python 3.14 运行时、分析依赖、可重定位 `bin/inferbench`、`deploy/k8s/` 仿真资产及分析/QA Skills 的分析包（仅作离线分析与本地 K8s 仿真，不提供原生 macOS 控制面）。
- **Web UI 打磨**：将控制面版本徽章移至顶栏品牌区，侧边栏页脚改为含协议与最后同步时间的状态卡，重绘节点实时观测弹窗，并刷新资源 cache-busting 版本号。
- **Kubernetes 仿真**：`deploy/k8s/verify-k8s.sh` 改由 `ATOM_CATALOG` / `SCENARIO_RECIPES` 动态推导目录断言，消除硬编码计数。

## 1.0.0 — 2026-12-22

- **版本单一真源**：包元数据统一派生自 `inferbench.__version__`，CLI、Control API/OpenAPI、节点默认值与 Web UI 健康状态均从此读取 `1.0.0`。
- **打包结构**：将 `pyproject.toml` 移至仓库根目录并保持标准 `inferbench/` 包布局，同步更新 CI、离线包构建器、部署脚本、文档与 Skills。
- **遥测 P0/P1/P2**：新增硬件传感器、网卡错误/丢包计数、引擎 KV/token 指标、脱敏进程指纹、有界环形缓冲与周期采样器、历史/状态控制面 API 及确定性 `conversation_replay` Profile。
- **传输与 Agent 加固**：`HttpNodeClient` 保留全部遥测字段并暴露 P0/P2 路由；同步一键自举加固、看门狗/注册器/子进程可靠性及回归测试。
- **公共兼容性**：使 `BackgroundTelemetrySampler.stop()` 在启动前可幂等调用，并确保 FastAPI 局部 body 模型在 Python 3.12 下无需延迟注解即可解析。
- **P1 领域反序列化**：为 `TelemetrySample`、`NodeCapabilities` 与 `Lease` 增加共享 `from_dict()` 契约，替代三处手工字段映射，并将 wave10 闭环测试拆分为职责清晰的模块。
- **Agent Skills 同步**：对齐 5 个 SKILL.md 与总览文档（SSH 一键部署与节点删除、含 `conversation_replay` 的 18 个 Profile、v2.1–v2.3 证据元数据、严格 `doctor` 与 1221 K8s 回归门禁）；`tool_contract.json` 新增 `node_deploy_tools` 与完整 19 项 Profile 枚举。

## 0.1.0 — 2026-12-21

首个独立公开发布版本。

- Control Plane（HTTP + SSE + 静态 Web UI）与 Node Agent，支持节点注册、心跳、协议协商与独占租约。
- 双发压模式（`remote`、`local_agent`）与四引擎（`httpx`、`evalscope`、`sglang_bench`、`vllm_bench`）。
- 内置 17 个 Profile、13 个原子实验、5 套场景配方与 5 个 `init-spec` 预设。
- 失败关闭安全门禁、S1 六门禁 A/B 对比器、5 维智能评测评分器与 TP4 分诊引擎。
- 支持带 manifest 校验和与敏感信息扫描的 `handback_v2` 导出、离线分析及 `tuning-run-ingest/v1` 契约导出。
- `x86_64` / `aarch64` 离线包构建器、带健康检查回滚的 systemd 安装器与本地 Kubernetes 仿真。
- 5 个 Agent Skills（operator、fleet、loadgen、analysis、qa）。
