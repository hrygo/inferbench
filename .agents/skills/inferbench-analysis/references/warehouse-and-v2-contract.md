# 证据仓与 `tuning-evidence-publication/v2` 契约

## 1. 物理分区与写入主权

| 区域 | 职责 | 禁止项 |
|---|---|---|
| `quarantine/` | 存放原始 `inferbench.mirror.v2`（兼容旧 `handback_v2_*.tar.gz`）字节，受限隔离 | 严禁被修订记录或周报直接引用 |
| `vault/` | 存放白名单解析、秘密扫描与脱敏后的 SHA-256 寻址对象 | 严禁写入未脱敏凭据或原始 256K prompt 正文 |
| `inferbench_warehouse.db` | SQLite WAL 证据仓（摄入批次、逐轮文件身份、派生计算、不可变修订） | 严禁覆盖已封存修订 |
| 周报 PostgreSQL（外部） | 计划、业务裁决、采纳/回滚与 v2 机器投影 | InferBench 禁止直连直写 |

## 2. 修订不可变与 CAS 规则

- 重算按 `processor_version` + `formula_version` + 输入摘要去重。
- 修订封存后不可修改；更新结论须发布新修订并携带 `supersedes_summary_sha256`。
- `warehouse ingest --allow-artifact-upgrade` / `--allow-metadata-enrichment` 仅执行追加式补全。
- 在线 POST（`--portal-url`）使用 `INFERBENCH_LEDGER_TOKEN` 鉴权，由接收方执行同摘要幂等、同修订冲突与单调 revision CAS 校验。

## 3. v2 文档硬边界

- Schema：`tuning-evidence-publication/v2`（上限 **16 KiB**）。
- 允许内容：域分隔摘要、`sha256:` 引用、技术门禁结果、对比项与修订号。
- 禁止内容：本地文件系统路径、原始压测包、逐请求明细、Token/密码/私钥。
