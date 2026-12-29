"use strict";
// Remote API onboarding, Agent Skills distribution & admin user/token workbench.

const usersState = {
  tab: "directory",
  statusFilter: "all",
  query: "",
  users: [],
  issuedToken: "",
  secretRevealed: true,
  controlUrlOverride: "",
  pendingConfirm: null // { userId, action: "rotate" | "delete" }
};

function defaultControlOrigin() {
  const advertised = state && state.health && state.health.control_url;
  if (advertised && typeof advertised === "string") {
    const trimmed = advertised.trim().replace(/\/+$/, "");
    if (trimmed) return trimmed;
  }
  return window.location.origin || "http://127.0.0.1:8800";
}

function controlOrigin() {
  const manual = String(usersState.controlUrlOverride || "").trim().replace(/\/+$/, "");
  return manual || defaultControlOrigin();
}

function isLoopbackOrigin(url) {
  try {
    const h = String(new URL(url).hostname || "").toLowerCase();
    return h === "127.0.0.1" || h === "localhost" || h === "::1" || h === "[::1]" || h === "0.0.0.0";
  } catch (err) {
    return false;
  }
}

function shellSingleQuote(value) {
  return "'" + String(value || "").replace(/'/g, "'\\''") + "'";
}

function buildOnboardingGuide() {
  const origin = controlOrigin();
  const ver = (state && state.health && typeof state.health.version === "string" && state.health.version.trim()) || "";
  const zipName = ver ? "inferbench-agent-skills-" + ver + ".zip" : "inferbench-agent-skills.zip";
  return [
    "# 1. 解压 Skills",
    "mkdir -p .agents/skills && unzip -qo " + zipName + " -d .agents/skills && mv -f .agents/skills/AGENTS.md ./AGENTS.md",
    "",
    "# 2. 配置环境变量（替换 <YOUR_PERSONAL_TOKEN>）",
    "export INFERBENCH_CONTROL_URL=" + shellSingleQuote(origin),
    "export INFERBENCH_TOKEN='<YOUR_PERSONAL_TOKEN>'",
    "",
    "# 3. 校验连通性",
    "curl -fsS -H \"X-Cluster-Token: $INFERBENCH_TOKEN\" \"$INFERBENCH_CONTROL_URL/v1/me\"",
    "",
    "# 4. 后续版本不匹配时一键自动同步最新 Skills",
    "python3 .agents/skills/inferbench-onboarding/scripts/sync_skills.py sync"
  ].join("\n");
}

function highlightShellGuide(text) {
  return String(text || "").split("\n").map((line) => {
    if (!line) return "";
    if (/^\s*#/.test(line)) {
      return '<span class="sh-comment">' + esc(line) + '</span>';
    }
    const tokenRe = /('[^']*'|"[^"]*"|\$[A-Z_][A-Z0-9_]*|\b(?:export|mkdir|unzip|mv|curl|python3)\b|\b(?:INFERBENCH_CONTROL_URL|INFERBENCH_TOKEN)\b|\s-[A-Za-z]+|&&)/g;
    let out = "";
    let last = 0;
    let m;
    while ((m = tokenRe.exec(line)) !== null) {
      if (m.index > last) out += esc(line.slice(last, m.index));
      const tok = m[0];
      if (tok[0] === "'" || tok[0] === '"') {
        const inner = esc(tok).replace(/(&lt;YOUR_PERSONAL_TOKEN&gt;)/g, '<span class="sh-placeholder">$1</span>');
        out += '<span class="sh-str">' + inner + '</span>';
      } else if (tok[0] === "$" || /^INFERBENCH_/.test(tok)) {
        out += '<span class="sh-var">' + esc(tok) + '</span>';
      } else if (tok === "&&") {
        out += '<span class="sh-op">' + esc(tok) + '</span>';
      } else if (/^\s-/.test(tok)) {
        out += tok[0] + '<span class="sh-flag">' + esc(tok.slice(1)) + '</span>';
      } else {
        out += '<span class="sh-cmd">' + esc(tok) + '</span>';
      }
      last = tokenRe.lastIndex;
    }
    if (last < line.length) out += esc(line.slice(last));
    return out;
  }).join("\n");
}

function syncControlUrlViews(sourceEl) {
  const origin = controlOrigin();
  const guide = buildOnboardingGuide();
  const guideHtml = highlightShellGuide(guide);
  const loopback = isLoopbackOrigin(origin);
  ["users-issued-control-url", "users-account-control-url"].forEach((id) => {
    const input = $(id);
    if (input && input !== sourceEl) input.value = origin;
  });
  ["users-issued-url-warn", "users-account-url-warn"].forEach((id) => {
    const warn = $(id);
    if (warn) warn.hidden = !loopback;
  });
  const issuedGuide = $("users-issued-guide");
  if (issuedGuide) issuedGuide.innerHTML = guideHtml;
  const accGuide = $("users-onboarding-guide");
  if (accGuide) accGuide.innerHTML = guideHtml;
}

function userAvatarTone(name) {
  const text = String(name || "");
  let hash = 0;
  for (let i = 0; i < text.length; i += 1) {
    hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
  }
  return Math.abs(hash) % 5;
}

function userInitial(name) {
  const chars = Array.from(String(name || "").trim());
  return chars.length ? chars[0].toUpperCase() : "?";
}

function isSelfUser(u) {
  if (!u) return false;
  const uid = u.user_id || u.id || "";
  if (state.currentUserId && uid && uid === state.currentUserId) return true;
  if (state.currentUser && u.name && u.name === state.currentUser && state.isAdmin === Boolean(u.is_admin || u.role === "admin")) {
    return true;
  }
  return false;
}

function setUsersFeedback(message, tone) {
  const box = $("users-status");
  if (!box) return;
  if (!message) {
    box.hidden = true;
    setFeedback(box, "", "");
    return;
  }
  box.hidden = false;
  setFeedback(box, message, tone);
}

function setUsersTab(nextTab) {
  const tab = isAdmin() && nextTab === "directory" ? "directory" : "account";
  usersState.tab = tab;
  const dirPane = $("users-admin-panel");
  const accPane = $("users-account-panel");
  if (dirPane) dirPane.hidden = tab !== "directory";
  if (accPane) accPane.hidden = tab !== "account";
  const tabsWrap = $("users-tabs");
  if (tabsWrap) {
    tabsWrap.querySelectorAll("[data-users-tab]").forEach((btn) => {
      const selected = btn.getAttribute("data-users-tab") === tab;
      btn.setAttribute("aria-selected", selected ? "true" : "false");
    });
  }
}

function toggleCreateDrawer(forceOpen) {
  const panel = $("users-create-panel");
  const toggleBtn = $("btn-users-toggle-create");
  if (!panel) return;
  const open = typeof forceOpen === "boolean" ? forceOpen : panel.hidden;
  panel.hidden = !open;
  if (toggleBtn) toggleBtn.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    const nameInput = $("users-create-name");
    if (nameInput) nameInput.focus();
  }
}

function renderIssuedTokenVault() {
  const box = $("users-issued-box");
  if (!box) return;
  if (!usersState.issuedToken) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const tokEl = $("users-issued-token");
  const guideEl = $("users-issued-guide");
  const toggleBtn = $("btn-users-toggle-secret");
  const eyeUse = $("users-secret-eye-icon");
  if (tokEl) {
    tokEl.classList.toggle("is-masked", !usersState.secretRevealed);
    tokEl.textContent = usersState.secretRevealed
      ? usersState.issuedToken
      : "•".repeat(Math.min(36, Math.max(16, usersState.issuedToken.length)));
  }
  if (guideEl) {
    syncControlUrlViews(null);
  }
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-pressed", usersState.secretRevealed ? "true" : "false");
    setBtnLabel(toggleBtn, usersState.secretRevealed ? "隐藏" : "显示");
  }
  if (eyeUse) {
    eyeUse.setAttribute("href", usersState.secretRevealed ? "#ic-eye-off" : "#ic-eye");
  }
}

function showIssuedToken(title, token) {
  usersState.issuedToken = String(token || "");
  usersState.secretRevealed = true;
  const titleEl = $("users-issued-title");
  if (titleEl) titleEl.textContent = title || "新签发令牌";
  renderIssuedTokenVault();
  const box = $("users-issued-box");
  if (box) scrollToElement(box);
}

function hideIssuedToken() {
  usersState.issuedToken = "";
  usersState.secretRevealed = true;
  renderIssuedTokenVault();
}

function renderUsersMeHeader() {
  const admin = isAdmin();
  const name = state.currentUser || (admin ? "管理员" : "当前用户");

  const titleEl = $("users-dialog-title");
  const subEl = $("users-dialog-sub");
  const headIcon = $("users-head-icon");
  const tabsWrap = $("users-tabs-wrap");
  if (titleEl) titleEl.textContent = admin ? "用户与访问控制" : "账号与远程接入";
  if (subEl) {
    subEl.textContent = admin
      ? "管理成员个人访问令牌、状态与权限，并通过分发密钥与 Agent Skills 包指引用户接入。"
      : "查看当前身份、下载 Agent Skills 包，并按指引解压安装与配置远程访问令牌。";
  }
  if (headIcon) headIcon.setAttribute("href", admin ? "#ic-users" : "#ic-key");
  if (tabsWrap) tabsWrap.hidden = !admin;

  const avatarEl = $("users-me-avatar");
  if (avatarEl) {
    avatarEl.textContent = userInitial(name);
    avatarEl.classList.toggle("is-admin", admin);
  }
  const nameEl = $("users-me-name");
  if (nameEl) nameEl.textContent = name;

  const badgeEl = $("users-me-role-badge");
  if (badgeEl) {
    badgeEl.textContent = admin ? "管理员" : "普通用户";
    badgeEl.className = "user-role-tag" + (admin ? " user-role-tag--admin" : "");
  }

  const roleDesc = $("users-me-role");
  if (roleDesc) {
    roleDesc.textContent = admin
      ? "拥有全局节点管理、成员令牌签发与实验编排权限"
      : "可编排并执行推理压测实验、查看节点与拓扑遥测";
  }

  syncControlUrlViews(null);
}

function updateUsersCounts(users) {
  const list = Array.isArray(users) ? users : [];
  const total = list.length;
  const active = list.filter((u) => u.status === "active").length;
  const disabled = total - active;

  const setText = (id, val) => { const el = $(id); if (el) el.textContent = String(val); };
  setText("users-kpi-total", total);
  setText("users-kpi-active", active);
  setText("users-kpi-disabled", disabled);
  setText("users-tab-count", total);

  const filterBar = $("users-status-filters");
  if (filterBar) {
    const counts = { all: total, active: active, disabled: disabled };
    Object.keys(counts).forEach((k) => {
      const span = filterBar.querySelector('[data-user-count="' + k + '"]');
      if (span) span.textContent = String(counts[k]);
    });
  }
}

function renderUsersList() {
  const container = $("users-list");
  if (!container) return;
  const all = usersState.users || [];
  updateUsersCounts(all);

  const q = usersState.query.trim().toLowerCase();
  const filtered = all.filter((u) => {
    if (usersState.statusFilter === "active" && u.status !== "active") return false;
    if (usersState.statusFilter === "disabled" && u.status === "active") return false;
    if (q) {
      const hay = (String(u.name || "") + " " + String(u.note || "") + " " + String(u.role || "")).toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    const emptyTitle = all.length ? "没有匹配的成员" : "暂无成员账号";
    const emptyDesc = all.length
      ? "请调整状态筛选或清空搜索关键词。"
      : "点击右上角「新增用户」签发首个个人访问令牌。";
    container.innerHTML =
      '<div class="users-empty">' +
        "<strong>" + esc(emptyTitle) + "</strong>" +
        "<span>" + esc(emptyDesc) + "</span>" +
      "</div>";
    return;
  }

  container.innerHTML = filtered.map((u) => {
    const uid = u.user_id || u.id || "";
    const active = u.status === "active";
    const adminUser = Boolean(u.is_admin || u.role === "admin");
    const self = isSelfUser(u);
    const tone = userAvatarTone(u.name);
    const confirm = usersState.pendingConfirm && usersState.pendingConfirm.userId === uid
      ? usersState.pendingConfirm
      : null;

    const metaParts = [];
    if (u.note) metaParts.push('<span class="user-meta-note">' + esc(u.note) + "</span>");
    metaParts.push("<span>最近使用 " + esc(u.last_used_at ? formatRelative(u.last_used_at) : "从未使用") + "</span>");
    if (u.created_at) metaParts.push("<span>创建于 " + esc(formatDateTime(u.created_at)) + "</span>");

    const confirmHtml = confirm ? (
      '<div class="user-confirm-bar' + (confirm.action === "delete" ? " user-confirm-bar--danger" : "") + '">' +
        '<span class="user-confirm-copy">' +
          iconSvg("ic-alert", "ui-icon--xs") +
          "<span>" + (confirm.action === "delete"
            ? "删除后「" + esc(u.name) + "」的令牌将永久失效且不可恢复，确认删除？"
            : "轮换后「" + esc(u.name) + "」的旧令牌将立即失效，确认签发新令牌？") +
          "</span>" +
        "</span>" +
        '<div class="user-confirm-btns">' +
          '<button class="btn btn--ghost btn--small" type="button" data-user-confirm-cancel>取消</button>' +
          '<button class="btn ' + (confirm.action === "delete" ? "btn--danger" : "btn--primary") + ' btn--small" type="button" data-user-confirm-ok="' + esc(confirm.action) + '" data-user-id="' + esc(uid) + '" data-user-name="' + esc(u.name) + '">' +
            (confirm.action === "delete" ? "确认删除" : "确认轮换") +
          "</button>" +
        "</div>" +
      "</div>"
    ) : "";

    const cardClasses = [
      "user-card",
      active ? "" : "is-disabled",
      confirm ? "is-confirming" : ""
    ].filter(Boolean).join(" ");

    return (
      '<article class="' + cardClasses + '" role="listitem"' + (confirm ? ' data-confirm-kind="' + esc(confirm.action) + '"' : "") + ">" +
        '<div class="user-card-row">' +
          '<div class="user-card-identity">' +
            '<span class="user-avatar' + (adminUser ? " is-admin" : "") + '" data-tone="' + tone + '" aria-hidden="true">' + esc(userInitial(u.name)) + "</span>" +
            '<div class="user-card-info">' +
              '<div class="user-card-title">' +
                '<strong class="user-name">' + esc(u.name) + "</strong>" +
                '<span class="user-role-tag' + (adminUser ? " user-role-tag--admin" : "") + '">' + (adminUser ? "管理员" : "普通用户") + "</span>" +
                '<span class="badge ' + (active ? "badge--online" : "badge--aborted") + '">' + (active ? "启用" : "已停用") + "</span>" +
                (self ? '<span class="user-self-tag">当前账号</span>' : "") +
              "</div>" +
              '<div class="user-meta">' + metaParts.join("") + "</div>" +
            "</div>" +
          "</div>" +
          '<div class="user-card-actions">' +
            '<button class="btn btn--secondary btn--small" type="button" data-user-act="rotate" data-user-id="' + esc(uid) + '" data-user-name="' + esc(u.name) + '">' +
              iconSvg("ic-rotate-key", "ui-icon--xs") +
              "<span>轮换令牌</span>" +
            "</button>" +
            '<button class="btn btn--secondary btn--small" type="button" data-user-act="' + (active ? "disable" : "enable") + '" data-user-id="' + esc(uid) + '" data-user-name="' + esc(u.name) + '"' + (self ? ' disabled title="不能停用当前登录账号"' : "") + ">" +
              iconSvg("ic-power", "ui-icon--xs") +
              "<span>" + (active ? "停用" : "启用") + "</span>" +
            "</button>" +
            '<button class="btn btn--danger-ghost btn--small" type="button" data-user-act="delete" data-user-id="' + esc(uid) + '" data-user-name="' + esc(u.name) + '"' + (self ? ' disabled title="不能删除当前登录账号"' : "") + ">" +
              iconSvg("ic-trash", "ui-icon--xs") +
              "<span>删除</span>" +
            "</button>" +
          "</div>" +
        "</div>" +
        confirmHtml +
      "</article>"
    );
  }).join("");
}

async function refreshUsersList() {
  if (!isAdmin()) return;
  try {
    const data = await fetchJson("/v1/users");
    usersState.users = Array.isArray(data && data.users) ? data.users : [];
    renderUsersList();
  } catch (err) {
    setUsersFeedback(friendlyError(err), "error");
  }
}

async function openUsersDialog() {
  const dlg = $("users-dialog");
  if (!dlg) return;
  usersState.pendingConfirm = null;
  usersState.statusFilter = "all";
  usersState.query = "";
  const searchInput = $("users-search");
  if (searchInput) searchInput.value = "";
  const filterBar = $("users-status-filters");
  if (filterBar) {
    filterBar.querySelectorAll("[data-user-filter]").forEach((btn) => {
      btn.setAttribute("aria-pressed", btn.getAttribute("data-user-filter") === "all" ? "true" : "false");
    });
  }
  hideIssuedToken();
  toggleCreateDrawer(false);
  setUsersFeedback("", "");
  renderUsersMeHeader();
  setUsersTab(isAdmin() ? "directory" : "account");
  if (!dlg.open) dlg.showModal();
  if (isAdmin()) await refreshUsersList();
}

async function handleCreateUser(ev) {
  ev.preventDefault();
  const nameInput = $("users-create-name");
  const noteInput = $("users-create-note");
  const btn = $("btn-users-create");
  const name = String(nameInput ? nameInput.value : "").trim();
  const note = String(noteInput ? noteInput.value : "").trim();
  if (!name) {
    setUsersFeedback("请输入新用户名。", "error");
    if (nameInput) nameInput.focus();
    return;
  }
  if (btn) {
    btn.disabled = true;
    setBtnLabel(btn, "签发中…");
  }
  setUsersFeedback("", "");
  try {
    const resp = await fetchJson("/v1/users", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify({ name: name, note: note, delivery: "inline" })
    });
    if (nameInput) nameInput.value = "";
    if (noteInput) noteInput.value = "";
    toggleCreateDrawer(false);
    if (resp && resp.token) {
      showIssuedToken("已为 " + name + " 签发访问令牌", resp.token);
    }
    showToast("已创建用户 " + name + "，请立即保存令牌。", "ok");
    await refreshUsersList();
  } catch (err) {
    setUsersFeedback(friendlyError(err), "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      setBtnLabel(btn, "创建并签发令牌");
    }
  }
}

async function executeUserAction(action, userId, userName) {
  usersState.pendingConfirm = null;
  setUsersFeedback("", "");
  try {
    if (action === "rotate") {
      const resp = await fetchJson("/v1/users/" + encodeURIComponent(userId) + "/rotate-token", {
        method: "POST",
        headers: { "X-Actor": "human" }
      });
      if (resp && resp.token) {
        showIssuedToken("已为 " + userName + " 轮换访问令牌", resp.token);
      }
      showToast("已为 " + userName + " 签发新令牌，旧令牌已失效。", "ok");
    } else if (action === "disable" || action === "enable") {
      await fetchJson("/v1/users/" + encodeURIComponent(userId) + "/" + action, {
        method: "POST",
        headers: { "X-Actor": "human" }
      });
      showToast((action === "disable" ? "已停用 " : "已重新启用 ") + userName + "。", "ok");
    } else if (action === "delete") {
      await fetchJson("/v1/users/" + encodeURIComponent(userId), {
        method: "DELETE",
        headers: { "X-Actor": "human" }
      });
      showToast("已删除用户 " + userName + "。", "ok");
    }
    await refreshUsersList();
  } catch (err) {
    setUsersFeedback(friendlyError(err), "error");
    renderUsersList();
  }
}

async function handleUserRowClick(ev) {
  const cancelBtn = ev.target.closest("[data-user-confirm-cancel]");
  if (cancelBtn) {
    usersState.pendingConfirm = null;
    renderUsersList();
    return;
  }

  const okBtn = ev.target.closest("[data-user-confirm-ok]");
  if (okBtn) {
    const action = okBtn.getAttribute("data-user-confirm-ok");
    const userId = okBtn.getAttribute("data-user-id");
    const userName = okBtn.getAttribute("data-user-name") || userId;
    okBtn.disabled = true;
    await executeUserAction(action, userId, userName);
    return;
  }

  const btn = ev.target.closest("[data-user-act]");
  if (!btn || btn.disabled) return;
  const action = btn.getAttribute("data-user-act");
  const userId = btn.getAttribute("data-user-id");
  const userName = btn.getAttribute("data-user-name") || userId;
  if (!action || !userId) return;

  if (action === "rotate" || action === "delete") {
    usersState.pendingConfirm = { userId: userId, action: action };
    renderUsersList();
    return;
  }
  btn.disabled = true;
  await executeUserAction(action, userId, userName);
}

async function downloadAgentSkillsBundle(triggerBtn) {
  const btn = triggerBtn || $("btn-users-download-skills");
  const labelSpan = btn ? btn.querySelector("span") : null;
  const origLabel = labelSpan ? labelSpan.textContent : "下载 Skills 包";
  if (btn) {
    btn.disabled = true;
    setBtnLabel(btn, "下载中…");
  }
  try {
    const resp = await fetch("/v1/agent/bundle", { headers: authHeaders() });
    if (!resp.ok) throw new Error("下载失败（HTTP " + resp.status + "）");
    const disposition = resp.headers.get("Content-Disposition") || "";
    const fnMatch = disposition.match(/filename\*?=(?:UTF-8''|")?([^";\r\n]+)"?/i);
    const filename = (fnMatch && fnMatch[1] ? decodeURIComponent(fnMatch[1].trim()) : "") || "inferbench-agent-skills.zip";
    const version = (resp.headers.get("X-InferBench-Version") || "").trim();
    const digest = (resp.headers.get("X-InferBench-Skills-Digest") || "").trim().slice(0, 8);
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    const meta = [version ? "v" + version : "", digest ? "#" + digest : ""].filter(Boolean).join(" ");
    showToast("已开始下载 Agent Skills 包（" + filename + (meta ? " · " + meta : "") + "）。", "ok");
  } catch (err) {
    showToast(friendlyError(err), "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      setBtnLabel(btn, origLabel);
    }
  }
}

function wireUsersEvents() {
  const openBtn = $("btn-open-users");
  if (openBtn) openBtn.addEventListener("click", () => { void openUsersDialog(); });

  const dlg = $("users-dialog");
  bindDialogLightDismiss(dlg);
  if (dlg) {
    dlg.addEventListener("close", () => {
      hideIssuedToken();
      usersState.pendingConfirm = null;
    });
  }

  const closeDlg = () => {
    hideIssuedToken();
    usersState.pendingConfirm = null;
    if (dlg && dlg.open) void closeDialogSmooth(dlg);
  };
  const closeBtn = $("btn-users-close");
  const closeX = $("btn-users-close-x");
  if (closeBtn) closeBtn.addEventListener("click", closeDlg);
  if (closeX) closeX.addEventListener("click", closeDlg);

  const tabs = $("users-tabs");
  if (tabs) {
    tabs.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-users-tab]");
      if (!btn) return;
      setUsersTab(btn.getAttribute("data-users-tab"));
    });
  }

  const filterBar = $("users-status-filters");
  if (filterBar) {
    filterBar.addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-user-filter]");
      if (!btn) return;
      usersState.statusFilter = btn.getAttribute("data-user-filter") || "all";
      filterBar.querySelectorAll("[data-user-filter]").forEach((el) => {
        el.setAttribute("aria-pressed", el === btn ? "true" : "false");
      });
      renderUsersList();
    });
  }

  const searchInput = $("users-search");
  if (searchInput) {
    searchInput.addEventListener("input", () => {
      usersState.query = searchInput.value || "";
      renderUsersList();
    });
  }

  const jumpSkillsBtn = $("btn-users-jump-skills");
  if (jumpSkillsBtn) jumpSkillsBtn.addEventListener("click", () => setUsersTab("account"));

  ["users-issued-control-url", "users-account-control-url"].forEach((id) => {
    const input = $(id);
    if (input) {
      input.addEventListener("input", () => {
        usersState.controlUrlOverride = input.value || "";
        syncControlUrlViews(input);
      });
    }
  });

  const toggleCreateBtn = $("btn-users-toggle-create");
  if (toggleCreateBtn) toggleCreateBtn.addEventListener("click", () => toggleCreateDrawer());

  const cancelCreateBtn = $("btn-users-create-cancel");
  if (cancelCreateBtn) {
    cancelCreateBtn.addEventListener("click", () => {
      toggleCreateDrawer(false);
      setUsersFeedback("", "");
    });
  }

  const form = $("users-create-form");
  if (form) form.addEventListener("submit", (ev) => { void handleCreateUser(ev); });

  const list = $("users-list");
  if (list) list.addEventListener("click", (ev) => { void handleUserRowClick(ev); });

  const dismissIssued = $("btn-users-dismiss-issued");
  if (dismissIssued) dismissIssued.addEventListener("click", hideIssuedToken);

  const toggleSecret = $("btn-users-toggle-secret");
  if (toggleSecret) {
    toggleSecret.addEventListener("click", () => {
      usersState.secretRevealed = !usersState.secretRevealed;
      renderIssuedTokenVault();
    });
  }

  const copyGuide = $("btn-users-copy-guide");
  if (copyGuide) {
    copyGuide.addEventListener("click", () => {
      const text = ($("users-onboarding-guide") && $("users-onboarding-guide").textContent) || buildOnboardingGuide();
      copyTextWithToast(text, "Skills 安装指引");
    });
  }

  const copyTok = $("btn-users-copy-token");
  if (copyTok) {
    copyTok.addEventListener("click", () => {
      if (usersState.issuedToken) copyTextWithToast(usersState.issuedToken, "个人访问令牌");
    });
  }

  const copyIssuedGuide = $("btn-users-copy-issued-guide");
  if (copyIssuedGuide) {
    copyIssuedGuide.addEventListener("click", () => {
      const text = ($("users-issued-guide") && $("users-issued-guide").textContent) || buildOnboardingGuide();
      copyTextWithToast(text, "用户安装指引（不含明文令牌）");
    });
  }

  const issuedDlBtn = $("btn-users-issued-download-skills");
  if (issuedDlBtn) issuedDlBtn.addEventListener("click", () => { void downloadAgentSkillsBundle(issuedDlBtn); });

  const dlBtn = $("btn-users-download-skills");
  if (dlBtn) dlBtn.addEventListener("click", () => { void downloadAgentSkillsBundle(dlBtn); });

  const switchTokenBtn = $("btn-users-switch-token");
  if (switchTokenBtn) {
    switchTokenBtn.addEventListener("click", () => {
      closeDlg();
      if (typeof openConnectScreen === "function") openConnectScreen();
    });
  }
}
