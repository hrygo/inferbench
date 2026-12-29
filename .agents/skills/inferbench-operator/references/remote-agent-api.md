# 远程 Agent API 与个人 Token 接入

任意具备 HTTP 能力的 Agent（Claude Code、Codex、Cursor、云端 Agent 或脚本）都可以直接操作 InferBench Control Plane，**无需在本机安装 `inferbench` CLI 或配置 `dsh-client.env`**。

## 1. 配置（每位使用者一份）

| 配置 | 说明 |
|---|---|
| `INFERBENCH_CONTROL_URL` | Control Plane 基础地址，例如 `http://<control-host>:8800` |
| `INFERBENCH_TOKEN` | **使用者自己的个人 Token**；控制面按 Token 解析显示名，归属实验创建人、规划占用与租约 |
| `X-Actor` | 调用方类型：`human` / `dsh_agent` / `scheduler`；不负责身份 |

认证请求头二选一（同时出现时 `X-Cluster-Token` 优先）：

```http
X-Cluster-Token: $INFERBENCH_TOKEN
Authorization: Bearer $INFERBENCH_TOKEN
```

> `INFERBENCH_CLUSTER_TOKEN` 是管理员与 Control Plane → Node Agent 服务 Token；普通使用者使用 skills 时不要复用它。多人 Token 由控制面的 `users.json`（`token -> 显示名`）配置，详见 `docs/deployment.md`。

## 2. 远程发现入口

```bash
BASE="$INFERBENCH_CONTROL_URL"
AUTH="X-Cluster-Token: $INFERBENCH_TOKEN"

# 控制面能力、skills 索引、工具契约与 OpenAPI 地址
curl -sS -H "$AUTH" "$BASE/v1/agent/manifest"

# AGENTS.md 指南正文
curl -sS -H "$AUTH" "$BASE/v1/agent/agents-md"

# 单个 skill 的 SKILL.md 与 references（JSON files[]）
curl -sS -H "$AUTH" "$BASE/v1/agent/skills/inferbench-operator"

# 完整工具契约 / OpenAPI
curl -sS -H "$AUTH" "$BASE/v1/agent/tool-contract"
curl -sS "$BASE/openapi.json"

# 一次性下载全部 11 个 skills 与运行时 AGENTS.md（zip，可解压到任意 Agent 的 skills 目录）
curl -sS -H "$AUTH" -o inferbench-agent-skills.zip "$BASE/v1/agent/bundle"
```

`GET /v1/agent/manifest` 响应头 `X-InferBench-User` 为当前 Token 对应的显示名（URL 编码），可用于确认身份。所有 `/v1/*` 响应均附带版本感知头：

- `X-InferBench-Version`：控制面版本（如 `2.1.0`）
- `X-InferBench-Protocol-Version`：协议版本（如 `1.0`）
- `X-InferBench-Skills-Digest`：当前 Skills、运行时 `AGENTS.md` 与 `tool_contract.json` 的规范化 SHA-256 指纹
- `X-InferBench-Bundle-Digest`：版本 + 协议 + 内容指纹的联合摘要

`/v1/agent/manifest` 与 `/v1/agent/bundle` 均支持强 `ETag` 与条件请求 `If-None-Match`（命中返回 `304 Not Modified`，零带宽校验），`Cache-Control: no-cache`；`/v1/agent/bundle` 的 `Content-Disposition` 文件名自带版本号 `inferbench-agent-skills-<version>.zip`。本地检测到版本或摘要不匹配时，优先运行：

```bash
# 零 CLI（纯 Python 标准库）
python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync

# 或使用本地 CLI
inferbench skills sync
```

同步完成后请热重载 `AGENTS.md`、变更的 `SKILL.md` 与 `tool_contract.json`。

## 3. 远程执行闭环（纯 HTTP）

```bash
# 1) 体检与拓扑核验
curl -sS -H "$AUTH" "$BASE/v1/health"
curl -sS -H "$AUTH" "$BASE/v1/nodes"
curl -sS -H "$AUTH" "$BASE/v1/topology/global"
curl -sS -H "$AUTH" "$BASE/v1/nodes/<node_id>/models"

# 2) 规划（compose 预览不落库；去掉 create_draft:false 即创建 DRAFT）
curl -sS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" -H "Content-Type: application/json" \
  -d '{"node_id":"<node_id>","recipe_id":"coding_agent_full_suite","model":"<model>","engine":"auto","create_draft":false}' \
  "$BASE/v1/experiments/compose"

# 3) 人工确认后执行（If-Match = 当前 resource_version；Idempotency-Key 全局唯一）
curl -sS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" \
  -H "If-Match: <resource_version>" -H "Idempotency-Key: <unique-key>" \
  "$BASE/v1/experiments/<exp_id>/confirm"

# 4) 防黑洞等待（单次 <=95s；单回合累计轮询 <=100s）
curl -sS -H "$AUTH" "$BASE/v1/jobs/<job_id>/wait?max_wait=90"

# 5) 异步导出并下载统一离线镜像（inferbench.mirror.v2）
curl -sS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" -H "Content-Type: application/json" \
  -d '{"mode":"experiments","experiment_ids":["<exp_id>"]}' "$BASE/v1/mirrors/export?async=true"
curl -sS -H "$AUTH" "$BASE/v1/mirrors/exports/<export_id>"
curl -sS -H "$AUTH" -OJ "$BASE/v1/mirrors/exports/<export_id>/download"

# 6) Upload-Once 暂存导入（单次上传原始字节流，必须 --data-binary）→ 提交 → 隔离只读分析与对比
curl -sS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @./mirror.tar.gz \
  "$BASE/v1/mirrors/import/stage?filename=mirror.tar.gz"
curl -sS -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"staged_token":"<staged_token>","conflict_policy":"skip"}' \
  "$BASE/v1/mirrors/import/commit"
curl -sS -H "$AUTH" "$BASE/v1/mirrors/batches/<batch_id>/overview"
curl -sS -H "$AUTH" "$BASE/v1/mirrors/compare?left=<batch_left>&right=<batch_right>"
```

异常中止：`POST $BASE/v1/experiments/<exp_id>/abort`（仅实验创建人或管理员）；离线镜像批次激活/删除（`POST .../activate`、`DELETE /v1/mirrors/batches/<batch_id>`）仅限导入者或管理员。实时事件流不把 Token 放进 URL：先带认证头 `POST $BASE/v1/events/ticket` 换取短期票据，再连接 `GET $BASE/v1/events?ticket=<ticket>`。

## 4. 冲突与错误语义

- `401`：Token 缺失或无效；检查 `INFERBENCH_TOKEN` 是否与控制面 `users.json` 一致。
- `403`：Token 有效但无权限。普通用户个人 Token 可创建/聚合 Study（仅可变更自己创建的 Study）、触发 `POST /v1/services/sync` 同步服务、确认/中止自己创建的实验、激活/删除自己导入的离线镜像批次；节点注册、接入码管理（`/v1/nodes/enrollment-codes`）、上传安装包、SSH 预检、部署与取消、生成自举命令、删除节点、拓扑刷新/上报、手工服务增删改与 `rediscover`、遥测采样器启停、用户管理、Agent 批量 OTA 及控制面原地升级（`/v1/system/platform-upgrade`）均需要**管理员个人 Token（`is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**。
- `404` 且提示 skills directory unavailable：控制面未找到 `.agents/skills`，在控制面设置 `INFERBENCH_SKILLS_DIR` 或使用离线安装包部署。
- `409` + `LeaseConflictError`：目标节点被他人实验占用；响应/错误中包含占用者显示名、实验 ID 与到期时间，等待或改选节点，禁止强抢。
- 确认执行是原子的：任一目标节点被占，实验保持 `DRAFT`，可稍后重试。

## 5. 安全边界

- 远程访问请走 HTTPS 反向代理或受信内网/VPN；不要在聊天、URL、日志中暴露 Token 或 SSH 密码（SSE 只用短期票据）。
- `/v1/nodes/ssh-test` 与 `/v1/nodes/deploy-agent` 的 `ssh_password` 位于请求体；明文 HTTP 仅限受信本机/内网使用。
- 所有控制面操作统一通过 Remote HTTP API + 包内 `tool_contract.json` 发起。共享 `dsh-client.env` 不包含管理员 Token；管理员操作仅使用管理员个人 Token（`is_admin=true`）或进程环境 `INFERBENCH_CLUSTER_TOKEN`。
