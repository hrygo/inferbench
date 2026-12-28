---
name: inferbench-admin
description: InferBench 用户与个人 Token 管理：通过 HTTP API 列出、创建、轮换 Token、禁用/启用与删除控制面用户；仅限管理员身份，不负责节点部署或实验规划。
---

# InferBench 用户与权限管理

面向集群**管理员**，管理控制面用户账户、签发或轮换个人 Token、禁用/启用异常账户并审计当前访问身份。

## 认证与传输

使用管理员个人 Token（`INFERBENCH_TOKEN`，且 `/v1/me` 返回 `is_admin=true`）或引导集群 Token（`INFERBENCH_CLUSTER_TOKEN`）：

- 请求头：`X-Cluster-Token: ${INFERBENCH_TOKEN}`（或 `Authorization: Bearer ${INFERBENCH_TOKEN}`）
- 发现入口：`GET /v1/agent/manifest`、`GET /v1/agent/agents-md`、`GET /v1/agent/tool-contract`
- 身份核验：`GET /v1/me`

## 核心 HTTP 端点

| 动作 | 端点与说明 |
|---|---|
| 用户列表 | `GET /v1/users`（仅返回元数据，不含明文 Token 或哈希） |
| 创建用户 | `POST /v1/users`（body：`{"name":"<name>","note":"<note>","delivery":"inline\|file"}`） |
| 轮换 Token | `POST /v1/users/{user_id}/rotate-token` |
| 禁用用户 | `POST /v1/users/{user_id}/disable` |
| 启用用户 | `POST /v1/users/{user_id}/enable` |
| 删除用户 | `DELETE /v1/users/{user_id}` |

## 交付闭环（面向新用户/非管理员）

创建用户或轮换 Token 后，将以下三项一并交付给使用者以完成 `$inferbench-onboarding` 接入：

1. 可从使用者机器访问的控制面地址（`INFERBENCH_CONTROL_URL`，勿填 `127.0.0.1`）。
2. 其个人 Token（`INFERBENCH_TOKEN`，仅在创建/轮换响应中显示一次）。
3. 离线 Skills 包（`GET /v1/agent/bundle` 或 Web UI 下载的 `inferbench-agent-skills.zip`），提示按 `$inferbench-onboarding` 解压并完成 `GET /v1/me` 校验。

## 强制红线

- 明文 Token 仅在创建或轮换时返回一次；控制面以 `sha256:` 哈希写入 `users.json`（`0600`）。
- 禁止自禁用/自删除，禁止禁用或删除最后一个活跃管理员（接口返回 `409`）。
- 热加载与旧格式兼容细节见 [references/user-management.md](references/user-management.md)。
