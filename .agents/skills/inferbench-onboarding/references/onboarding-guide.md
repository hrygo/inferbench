# 远程 API 接入持久化、排障与按需 CLI 引导

## 推荐持久化方式（零 CLI）

将个人控制面地址与 Token 写入权限 `0600` 的私有文件，避免重复粘贴凭据：

```bash
mkdir -p ~/.config/inferbench
cat > ~/.config/inferbench/client.env <<'EOF'
INFERBENCH_CONTROL_URL=http://<control-plane-host>:8800
INFERBENCH_TOKEN=<YOUR_PERSONAL_TOKEN>
EOF
chmod 600 ~/.config/inferbench/client.env
```

每次会话前加载：

```bash
set -a; source ~/.config/inferbench/client.env; set +a
```

## 常见问题

- **`GET /v1/me` 返回 `401 Unauthorized`**：检查 `INFERBENCH_TOKEN` 是否存在尾随空白，或是否已被管理员轮换/禁用。
- **连接 `127.0.0.1:8800` 被拒**：控制面运行在独立主机上，请改为可从当前机器访问的内网地址（管理员可通过 `INFERBENCH_ADVERTISED_CONTROL_URL` 让 Web UI 自动生成可达地址）。
- **确认/中止实验或变更 Study 返回 `403 Forbidden`**：普通用户仅可确认/中止自己创建的实验、变更自己创建的 Study；节点管理、手工服务变更/拓扑刷新或干预他人实验/Study 需管理员权限。

## 按需 CLI 探测与下载矩阵

`inferbench-agent-skills-<version>.zip` 为纯文本包，**不含 wheel 或二进制**。所有控制面操作默认继续走 Remote HTTP API（`curl` + 本地 `tool_contract.json`）；仅命中本地专属场景时执行以下探测与引导：

### 1. 只读环境探测

```bash
command -v inferbench || { test -x ./bin/inferbench && echo ./bin/inferbench; } || echo "NO_CLI"
uname -s -m
python3 -c 'import sys; print(sys.version)' 2>/dev/null || echo "NO_PYTHON3"
python3 -c 'import pydantic, jinja2; print("ANALYSIS_DEPS_OK")' 2>/dev/null || echo "NO_ANALYSIS_DEPS"
```

### 2. 精确下载与安装矩阵

来源优先级：**本地已有包 / 内网镜像或管理员分发 → GitHub Release**（安装前校验 `SHA256SUMS`）：

| 场景 | 检测到的平台 / 环境 | 推荐产物 | 最小安装与校验 |
|---|---|---|---|
| 仅操作控制面（默认） | 任意 OS / Shell | 无需安装 | 直接使用 HTTP API + `tool_contract.json` |
| 离线证据分析（`inferbench.mirror.v2` / 旧 `handback_v2`） | `Darwin arm64`（Apple Silicon） | `inferbench-analysis-macos-arm64-<ver>-<date>.tar.gz` | 解压后运行 `./bin/inferbench --version`（内置 Python 3.14 + `pydantic`/`jinja2`） |
| 离线证据分析 | Linux/其他且 `Python >= 3.12` | `inferbench-<ver>-py3-none-any.whl`（气隙另备依赖 wheel） | `python3 -m pip install "./inferbench-<ver>-py3-none-any.whl[analysis]"` 并验 `--version` |
| 离线证据分析 | Linux 且无 `Python >= 3.12` | `inferbench-agent-<arch>-<ver>-<date>.tar.gz` | 解压后使用内置运行时与依赖 |
| 宿主机运维（`doctor --strict`、`inferbench-service`）或部署 | Linux `x86_64` / `aarch64` | `inferbench-installer-<arch>-<ver>-<date>.tar.gz` 或 `inferbench-agent-<arch>-<ver>-<date>.tar.gz` | 按 `$inferbench-init` / `$inferbench-fleet` 执行 |

### 3. 统一 HTTP 调用卫生

```bash
curl -fsS --max-time 95 \
  -H "X-Cluster-Token: $INFERBENCH_TOKEN" \
  -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  --data-binary @payload.json \
  "$INFERBENCH_CONTROL_URL/v1/<path>"
```

- 复杂或大 JSON 一律使用 `--data-binary @file`，避免 Shell 引号问题。
- 涉及确认、切臂、OTA 等变更操作时，按 `tool_contract.json` 附带 `If-Match` 与 `Idempotency-Key`。
- 有界轮询（`wait`）保持 `--max-time 95` 且 `max_wait=90`。

## 版本感知与自动同步

Control Plane 在所有 `/v1/*` 响应附带版本头 `X-InferBench-Version`、`X-InferBench-Protocol-Version` 与 `X-InferBench-Skills-Digest`（并支持 `/v1/agent/manifest` 与 `/v1/agent/bundle` 的 `ETag` / `If-None-Match` → `304 Not Modified`）。

### 1. 零 CLI 自动同步脚本（随包分发，纯 Python 3 标准库）

```bash
# 查看本地与远端差异（--exit-code 在不匹配时返回 3；--offline 仅查本地）
python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py status

# 自动下载、SHA-256 验签、原子替换并清理废弃 inferbench-* 目录（默认跳过 304）
python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync

# 预演 / 禁止降级 / 会话启动零阻断模式（仅忽略缺 URL 或断网，不吞掉 401/403 或验签失败）
python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync --dry-run
python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync --no-downgrade
python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync --best-effort
```

该脚本不接受命令行 `--token` 参数，仅从环境变量（`INFERBENCH_TOKEN`）或 `client.env`（`0600`）读取凭据；内置跨进程 `fcntl.flock` 排他锁与 ZIP 配额（最多 512 文件、单文件 ≤ 4 MiB、总解压 ≤ 32 MiB）；对工作区根目录 `./AGENTS.md` 仅在确认其属于 InferBench 托管文件时自动检测漂移并同步，绝不覆盖用户自定义 `AGENTS.md`，且默认拒绝写入 InferBench 源码仓库。

### 2. 已安装本地 CLI 时

```bash
inferbench skills status --exit-code
inferbench skills sync --best-effort
```

### 3. 无 Python 环境的纯 `curl` + `unzip` 兜底

```bash
tmp=$(mktemp -d)
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" \
  -o "$tmp/inferbench-agent-skills.zip" "$INFERBENCH_CONTROL_URL/v1/agent/bundle"
unzip -qo "$tmp/inferbench-agent-skills.zip" -d "$tmp/unpacked"
test -f "$tmp/unpacked/manifest.json" || { rm -rf "$tmp"; echo "invalid bundle" >&2; exit 1; }
rm -rf .agents/skills/inferbench-*
cp -R "$tmp/unpacked"/inferbench-* .agents/skills/
cp "$tmp/unpacked/tool_contract.json" "$tmp/unpacked/manifest.json" .agents/skills/
cp "$tmp/unpacked/AGENTS.md" .agents/skills/AGENTS.md
if [ -f ./AGENTS.md ] && grep -q "InferBench 运行时 Agent 指南" ./AGENTS.md; then
  cp "$tmp/unpacked/AGENTS.md" ./AGENTS.md
fi
rm -rf "$tmp"
```

同步完成后，请重新读取已更新的 `AGENTS.md`、当前任务目标 `SKILL.md` 与 `tool_contract.json`（热重载），再继续执行控制面操作。

## 可选：本地 CLI 环境文件查找顺序

1. `INFERBENCH_ENV_FILE`（显式覆盖）
2. `~/.config/inferbench/client.env`（`0600`，个人地址 + `INFERBENCH_TOKEN`）
3. `/etc/inferbench/dsh-client.env`（`0640`/`0644`，无管理员 Token 的共享默认配置）
