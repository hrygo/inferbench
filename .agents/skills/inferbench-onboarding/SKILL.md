---
name: inferbench-onboarding
description: InferBench 新用户零 CLI 首次接入：解压纯文本 Skills 包、配置 `client.env`（0600）与个人 Token、核验 `GET /v1/me` 角色并路由后续技能；不负责服务端部署。
---

# InferBench 新用户零安装接入

面向初次接入已有 InferBench 控制面的操作者或本地 AI Agent，只需管理员分发的离线 Skills 包（`inferbench-agent-skills.zip`）与个人 Token，无需安装本地 `inferbench` CLI。

## 认证与传输（Remote HTTP API 单真源）

- 控制面地址：`INFERBENCH_CONTROL_URL`（跨机访问请填局域网/可达地址，勿填 `127.0.0.1`）
- 个人 Token：`INFERBENCH_TOKEN`
- 请求头：`X-Cluster-Token: ${INFERBENCH_TOKEN}`（或 `Authorization: Bearer ${INFERBENCH_TOKEN}`）
- 发现端点：`GET /v1/agent/manifest`、`GET /v1/agent/agents-md`、`GET /v1/agent/bundle`

## 快速接入流程

1. 在工作目录解压管理员分发的 `inferbench-agent-skills.zip`，并将运行时 `AGENTS.md` 放到工作目录根（`./AGENTS.md`）：
   ```bash
   mkdir -p .agents/skills \
     && unzip -qo inferbench-agent-skills.zip -d .agents/skills \
     && mv -f .agents/skills/AGENTS.md ./AGENTS.md
   ```
2. 导出控制面地址与个人 Token（建议写入 `~/.config/inferbench/client.env` 并 `chmod 600`）：
   ```bash
   export INFERBENCH_CONTROL_URL='http://<control-plane-host>:8800'
   export INFERBENCH_TOKEN='<YOUR_PERSONAL_TOKEN>'
   ```
3. 核验连通性与身份角色：
   ```bash
   curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/me"
   curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
   ```
   按 `/v1/me` 返回的 `role` / `is_admin` 进入对应技能：
   - **普通用户（`role == "user"`，`is_admin == false`）**：可进入 `$inferbench-operator`（单次/配方实验闭环）、`$inferbench-study`（创建/聚合与操作自己创建的 Study）、`$inferbench-observability` / `$inferbench-topology`（只读查询、`POST /v1/services/sync` 同步服务、导出 `/v1/mirrors/export`、Upload-Once 导入与隔离镜像对比分析）或 `$inferbench-analysis`（本地离线分析）；节点/平台管理与手工服务登记变更需联系管理员。
   - **管理员（`role == "admin"`，`is_admin == true`）**：若 `GET /v1/nodes` 无远程算力节点，优先进入 `$inferbench-fleet` 完成节点纳管；用户与 Token 管理转 `$inferbench-admin`，控制面升级转 `$inferbench-init`。
4. **版本感知与自动同步（含热重载）**：
   - 保留 `.agents/skills/` 下的 `tool_contract.json`、`manifest.json` 与 `.inferbench-skills-state.json`；连接控制面时对比本地 `manifest.json`（`version` / `protocol_version` / `content_sha256`）与服务端响应头（`X-InferBench-Version` / `X-InferBench-Protocol-Version` / `X-InferBench-Skills-Digest`）或 `GET /v1/agent/manifest`（支持 `If-None-Match` → `304`）。
   - **不匹配时自动同步**：零 CLI 环境执行 `python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync`（仅检查加 `--check-only`）；已装 CLI 可执行 `inferbench skills status` / `inferbench skills sync`。若为纯 Shell 无 Python 环境，按 [references/onboarding-guide.md](references/onboarding-guide.md) 用 `curl` + `unzip` 在临时目录校验后替换。
   - **热重载约束**：同步返回 `reload_required=true` 后，先重读 `reload_files` 中的 `AGENTS.md`、目标 `SKILL.md` 与 `tool_contract.json`，简报版本变化后再执行业务操作。InferBench 源码仓库内默认拒绝覆盖，仅告警。
   - **控制面操作一律走 HTTP API**，不要要求用户为观测、压测、Study、导出/导入或管理任务安装本地 CLI。
   - 仅当命中本地专属场景（`inferbench.mirror.v2` / 旧 `handback_v2` 离线证据仓分析、宿主机 `doctor --strict`/`inferbench-service`、服务端部署或打包）时，才执行只读环境探测并按 [references/onboarding-guide.md](references/onboarding-guide.md) 引导下载匹配发行包（优先内网镜像/管理员分发，其次 GitHub Release 并校验 `SHA256SUMS`）。

持久化配置、常见问题排障、环境探测与 HTTP 调用卫生详见 [references/onboarding-guide.md](references/onboarding-guide.md)。
