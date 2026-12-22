"use strict";
// Account identity, CLI onboarding helper, and admin user/token lifecycle modal.

let usersCache = [];

function _userControlOrigin() {
  try {
    const advertised = state && state.health && state.health.control_url ? String(state.health.control_url).trim().replace(/\/+$/, "") : "";
    if (advertised) return advertised;
    return window.location && window.location.origin ? window.location.origin : "http://127.0.0.1:8800";
  } catch (err) {
    return "http://127.0.0.1:8800";
  }
}

function _buildCliSetupCmd(tokenPlaceholder) {
  const tok = tokenPlaceholder || "<YOUR_TOKEN>";
  return "printf '%s\\n' '" + tok + "' | inferbench setup --control-url " + _userControlOrigin() + " --token-stdin";
}

async function _copyUserText(text, label) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      document.body.removeChild(ta);
    }
    showToast("已复制" + (label || "内容"), "ok");
  } catch (err) {
    showToast("复制失败，请手动选中复制", "error");
  }
}

function _showIssuedTokenBox(userName, token) {
  const box = $("users-issued-box");
  const titleEl = $("users-issued-title");
  const tokEl = $("users-issued-token");
  const cmdEl = $("users-issued-cmd");
  if (!box || !tokEl || !cmdEl) return;
  if (!token) {
    box.hidden = true;
    tokEl.textContent = "";
    cmdEl.textContent = "";
    return;
  }
  if (titleEl) titleEl.textContent = "新签发令牌（仅显示一次）：" + (userName || "");
  tokEl.textContent = token;
  cmdEl.textContent = _buildCliSetupCmd(token);
  box.hidden = false;
}

function renderUsersList() {
  const listEl = $("users-list");
  if (!listEl) return;
  if (!usersCache.length) {
    listEl.innerHTML = '<div class="field-hint">暂无用户记录。</div>';
    return;
  }
  listEl.innerHTML = usersCache.map((u) => {
    const uid = String(u.user_id || u.id || "");
    const name = String(u.name || uid);
    const role = String(u.role || "user").toLowerCase();
    const status = String(u.status || "active").toLowerCase();
    const isActive = status === "active";
    const roleBadge = role === "admin"
      ? '<span class="badge badge--accent">管理员</span>'
      : '<span class="badge badge--neutral">普通用户</span>';
    const statusBadge = isActive
      ? '<span class="badge badge--ok">启用</span>'
      : '<span class="badge badge--warn">已停用</span>';
    const lastUsed = u.last_used_at ? ("最近使用：" + formatDateTime(u.last_used_at)) : "尚未使用";
    const note = u.note ? (" · " + u.note) : "";
    return (
      '<div class="user-row" data-user-id="' + esc(uid) + '" style="display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 12px;border:1px solid var(--border-subtle,rgba(128,128,128,.2));border-radius:10px;margin-bottom:8px;">' +
        '<div style="min-width:0;flex:1;">' +
          '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">' +
            '<strong>' + esc(name) + '</strong>' + roleBadge + statusBadge +
          '</div>' +
          '<div class="field-hint" style="margin-top:4px;">' + esc(lastUsed + note) + '</div>' +
        '</div>' +
        '<div style="display:flex;gap:6px;flex-wrap:wrap;">' +
          '<button class="btn btn--ghost btn--small" type="button" data-user-rotate="' + esc(uid) + '">轮换令牌</button>' +
          '<button class="btn btn--ghost btn--small" type="button" data-user-toggle="' + esc(uid) + '" data-next-state="' + (isActive ? "disable" : "enable") + '">' + (isActive ? "停用" : "启用") + '</button>' +
          '<button class="btn btn--danger-ghost btn--small" type="button" data-user-delete="' + esc(uid) + '">删除</button>' +
        '</div>' +
      '</div>'
    );
  }).join("");
}

async function loadUsersList() {
  const statusEl = $("users-status");
  if (!isAdmin()) return;
  try {
    const res = await fetchJson("/v1/users");
    usersCache = Array.isArray(res) ? res : (Array.isArray(res && res.users) ? res.users : []);
    renderUsersList();
    if (statusEl) setFeedback(statusEl, "", "");
  } catch (err) {
    if (statusEl) setFeedback(statusEl, friendlyError(err), "error");
  }
}

async function openUsersDialog() {
  const dlg = $("users-dialog");
  if (!dlg) return;
  const meName = $("users-me-name");
  const meRole = $("users-me-role");
  const cliCmd = $("users-cli-cmd");
  const adminPanel = $("users-admin-panel");
  if (meName) meName.textContent = state.currentUser || "当前用户";
  if (meRole) meRole.textContent = isAdmin() ? "管理员（可管理节点、服务与用户）" : "普通用户（可查看集群、运行实验与实时观测）";
  if (cliCmd) cliCmd.textContent = _buildCliSetupCmd("<YOUR_PERSONAL_TOKEN>");
  _showIssuedTokenBox("", "");
  if (adminPanel) adminPanel.hidden = !isAdmin();
  if (typeof dlg.showModal === "function" && !dlg.open) dlg.showModal();
  if (isAdmin()) await loadUsersList();
}

async function handleCreateUser(ev) {
  ev.preventDefault();
  const nameInput = $("users-create-name");
  const noteInput = $("users-create-note");
  const statusEl = $("users-status");
  const btn = $("btn-users-create");
  const name = String(nameInput && nameInput.value || "").trim();
  const note = String(noteInput && noteInput.value || "").trim();
  if (!name) {
    if (statusEl) setFeedback(statusEl, "请输入用户名。", "error");
    return;
  }
  if (btn) btn.disabled = true;
  try {
    const res = await fetchJson("/v1/users", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify({ name: name, note: note, delivery: "inline" })
    });
    if (nameInput) nameInput.value = "";
    if (noteInput) noteInput.value = "";
    _showIssuedTokenBox((res && res.user && res.user.name) || name, res && res.token);
    showToast("已创建用户：" + name, "ok");
    await loadUsersList();
  } catch (err) {
    if (statusEl) setFeedback(statusEl, friendlyError(err), "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function handleUserActionClick(ev) {
  const target = ev.target;
  if (!target || typeof target.closest !== "function") return;
  const statusEl = $("users-status");

  const rotateBtn = target.closest("[data-user-rotate]");
  if (rotateBtn) {
    const uid = rotateBtn.getAttribute("data-user-rotate");
    const u = usersCache.find((item) => String(item.user_id || item.id || "") === uid);
    if (!window.confirm("确认为用户「" + ((u && u.name) || uid) + "」轮换令牌？旧令牌将立即失效。")) return;
    try {
      const res = await fetchJson("/v1/users/" + encodeURIComponent(uid) + "/rotate-token", {
        method: "POST",
        headers: { "X-Actor": "human" }
      });
      _showIssuedTokenBox((u && u.name) || uid, res && res.token);
      showToast("已轮换令牌", "ok");
      await loadUsersList();
    } catch (err) {
      if (statusEl) setFeedback(statusEl, friendlyError(err), "error");
    }
    return;
  }

  const toggleBtn = target.closest("[data-user-toggle]");
  if (toggleBtn) {
    const uid = toggleBtn.getAttribute("data-user-toggle");
    const nextState = toggleBtn.getAttribute("data-next-state");
    try {
      await fetchJson("/v1/users/" + encodeURIComponent(uid) + "/" + nextState, {
        method: "POST",
        headers: { "X-Actor": "human" }
      });
      showToast(nextState === "disable" ? "已停用用户" : "已启用用户", "ok");
      await loadUsersList();
    } catch (err) {
      if (statusEl) setFeedback(statusEl, friendlyError(err), "error");
    }
    return;
  }

  const delBtn = target.closest("[data-user-delete]");
  if (delBtn) {
    const uid = delBtn.getAttribute("data-user-delete");
    const u = usersCache.find((item) => String(item.user_id || item.id || "") === uid);
    if (!window.confirm("确认永久删除用户「" + ((u && u.name) || uid) + "」？该用户令牌将立即失效。")) return;
    try {
      await fetchJson("/v1/users/" + encodeURIComponent(uid), {
        method: "DELETE",
        headers: { "X-Actor": "human" }
      });
      showToast("已删除用户", "ok");
      await loadUsersList();
    } catch (err) {
      if (statusEl) setFeedback(statusEl, friendlyError(err), "error");
    }
  }
}

function wireUsersEvents() {
  const openBtn = $("btn-open-users");
  const dlg = $("users-dialog");
  const closeX = $("btn-users-close-x");
  const closeBtn = $("btn-users-close");
  const createForm = $("users-create-form");
  const listEl = $("users-list");
  const copyCliBtn = $("btn-users-copy-cli");
  const dlSkillsBtn = $("btn-users-download-skills");
  const copyTokBtn = $("btn-users-copy-token");
  const copyIssuedCmdBtn = $("btn-users-copy-issued-cmd");

  if (openBtn) openBtn.addEventListener("click", () => { void openUsersDialog(); });
  if (dlg) {
    bindDialogLightDismiss(dlg);
    dlg.addEventListener("close", () => { _showIssuedTokenBox("", ""); });
  }
  if (closeX && dlg) closeX.addEventListener("click", () => { void closeDialogSmooth(dlg); });
  if (closeBtn && dlg) closeBtn.addEventListener("click", () => { void closeDialogSmooth(dlg); });
  if (createForm) createForm.addEventListener("submit", (ev) => { void handleCreateUser(ev); });
  if (listEl) listEl.addEventListener("click", (ev) => { void handleUserActionClick(ev); });
  if (copyCliBtn) {
    copyCliBtn.addEventListener("click", () => {
      const cmd = $("users-cli-cmd");
      if (cmd && cmd.textContent) void _copyUserText(cmd.textContent, "CLI 配置命令");
    });
  }
  if (dlSkillsBtn) {
    dlSkillsBtn.addEventListener("click", async () => {
      dlSkillsBtn.disabled = true;
      try {
        const resp = await fetch("/v1/agent/bundle", { headers: authHeaders() });
        if (resp.status === 401) {
          setToken("");
          state.connected = false;
          window.dispatchEvent(new CustomEvent("inferbench:auth-expired"));
          throw new Error("Token 无效或已失效，请重新登录");
        }
        if (!resp.ok) throw new Error("下载失败（HTTP " + resp.status + "）");
        const blob = await resp.blob();
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "inferbench-agent-skills.zip";
        document.body.appendChild(a);
        a.click();
        a.remove();
        window.URL.revokeObjectURL(url);
        showToast("已开始下载 Agent Skills 包", "ok");
      } catch (err) {
        showToast("下载 Skills 失败：" + friendlyError(err), "error");
      } finally {
        dlSkillsBtn.disabled = false;
      }
    });
  }
  if (copyTokBtn) {
    copyTokBtn.addEventListener("click", () => {
      const tok = $("users-issued-token");
      if (tok && tok.textContent) void _copyUserText(tok.textContent, "访问令牌");
    });
  }
  if (copyIssuedCmdBtn) {
    copyIssuedCmdBtn.addEventListener("click", () => {
      const cmd = $("users-issued-cmd");
      if (cmd && cmd.textContent) void _copyUserText(cmd.textContent, "一键配置命令");
    });
  }
}
