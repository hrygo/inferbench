# 离线镜像导出、Upload-Once 导入与只读分析速查

本参考覆盖统一离线镜像平台（`inferbench.mirror.v2`）的零 CLI 纯 HTTP 闭环。所有接口位于 `/v1/mirrors/*`，数据隔离存储在每批次独立只读 `mirror.db`，绝不写入生产节点/服务/拓扑/遥测表；导入实验/Study 以 `origin=imported` 只读记录进入台账并与批次关联。

## 1. 导出镜像

```bash
BASE="$INFERBENCH_CONTROL_URL"
AUTH="X-Cluster-Token: $INFERBENCH_TOKEN"

# 预估导出（dry_run=true 同步返回四域计数与体积预估）
curl -fsS -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"mode":"recent_or_all","recent_days":7,"sensitivity_mode":"internal_raw","auto_redact":true,"dry_run":true}' \
  "$BASE/v1/mirrors/export"

# 导出指定 A/B/N Study 及关联臂实验（含 scorecard_snapshot）
curl -fsS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" -H "Content-Type: application/json" \
  -d '{"mode":"studies","study_ids":["<study_id>"],"sensitivity_mode":"internal_raw"}' \
  "$BASE/v1/mirrors/export?async=true"

# 创建异步导出任务并下载
curl -fsS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" -H "Content-Type: application/json" \
  -d '{"mode":"recent_or_all","recent_days":7,"bundle_label":"每日归档"}' \
  "$BASE/v1/mirrors/export?async=true"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/exports/<export_id>"
curl -fsS -H "$AUTH" -o ./mirror.tar.gz "$BASE/v1/mirrors/exports/<export_id>/download"
```

## 2. Upload-Once 导入：先暂存，再提交

```bash
# Step A1（跨实例）：单次上传并校验（必须用 --data-binary 发送原始字节流，不要用 multipart -F）
curl -fsS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @./mirror.tar.gz \
  "$BASE/v1/mirrors/import/stage?filename=mirror.tar.gz"

# Step A2（同实例一键暂存）：直接引用本机已完成导出，无需下载再上传
curl -fsS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" \
  "$BASE/v1/mirrors/import/stage?export_id=<export_id>"

# 返回 staged_token、TTL、四域预检摘要；确认后提交
curl -fsS -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"staged_token":"<staged_token>","conflict_policy":"skip"}' \
  "$BASE/v1/mirrors/import/commit"

# 取消暂存
curl -fsS -X DELETE -H "$AUTH" "$BASE/v1/mirrors/import/stage/<staged_token>"
```

## 3. 批次与只读分析

```bash
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/overview"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/nodes"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/nodes/<node_id>/telemetry?window=all&granularity=auto&limit=360"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/services"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/services/<service_id>/telemetry?window=all&granularity=auto"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/topology/global"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/topology/changes?limit=50"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/events?severity=warn&limit=100"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/linked-experiments?service_id=<service_id>"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/studies"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/studies/<study_id>"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/studies/<study_id>/scorecard"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/metrics/instances?page=1&page_size=50&sort=output_tok_s_avg:desc"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/metrics/instances/series?instance_id=<instance_id>&max_points=300"
curl -fsS -H "$AUTH" "$BASE/v1/mirrors/compare?left=<batch_left>&right=<batch_right>"

# 激活或删除批次（仅导入者本人或管理员可操作）
curl -fsS -X POST -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/activate"
curl -fsS -X DELETE -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>"
```

## 4. 契约与隔离红线

- `/v1/mirrors/*` 是唯一离线导出/导入/只读分析命名空间，统一通过上述 HTTP 端点与 `tool_contract.json` 调用。
- 导入批次元数据在主库，节点/服务/拓扑/遥测与分实例指标写入每批次独立只读 `mirror.db`，查询以 SQLite `mode=ro` 打开；生产表永不写入。
- 凭据永远剥离；`sensitivity_mode=redacted` 时节点 ID/IP 经确定性匿名化映射到 RFC 5737 网段，`internal_raw` 保留节点 IP。
- 缺失指标（如 `retracted_delta_total`）保持 `null`，前端展示为 `—`，严禁强转 `0`。
