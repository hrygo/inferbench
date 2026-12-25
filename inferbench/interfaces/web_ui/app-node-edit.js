"use strict";
// Lightweight modal for editing mutable node display fields (display_name, description)
// without triggering Agent reinstall or modifying node_id/network identity.

let editingNodeId = "";
let editNodeBusy = false;

function getNodeEditEls() {
  return {
    dialog: $("node-edit-dialog"),
    form: $("node-edit-form"),
    idInput: $("node-edit-id-readonly"),
    nameInput: $("node-edit-display-name"),
    descInput: $("node-edit-description"),
    errorEl: $("node-edit-error"),
    btnCancel: $("btn-node-edit-cancel"),
    btnClose: $("btn-node-edit-x"),
    btnSubmit: $("btn-node-edit-submit"),
    nodesTbody: $("nodes-tbody"),
  };
}

function openEditNodeDialog(nodeId) {
  if (!state.connected) {
    showToast("请先连接控制面后再编辑节点。", "error");
    return;
  }
  const els = getNodeEditEls();
  if (!els.dialog || editNodeBusy) return;
  const node = (state.nodes || []).find((n) => String(n.node_id) === String(nodeId));
  if (!node) return;
  editingNodeId = String(node.node_id);
  if (els.idInput) els.idInput.value = editingNodeId;
  if (els.nameInput) els.nameInput.value = String(node.display_name || "");
  if (els.descInput) els.descInput.value = String(node.description || "");
  if (els.errorEl) {
    els.errorEl.textContent = "";
    els.errorEl.hidden = true;
  }
  if (els.btnSubmit) {
    els.btnSubmit.disabled = false;
    setBtnLabel(els.btnSubmit, "保存");
  }
  if (els.btnCancel) els.btnCancel.disabled = false;
  els.dialog.showModal();
  if (els.nameInput) els.nameInput.focus();
}

async function handleEditNodeSubmit(ev) {
  ev.preventDefault();
  if (!editingNodeId || editNodeBusy) return;
  const els = getNodeEditEls();
  if (els.errorEl) els.errorEl.hidden = true;
  const displayName = els.nameInput ? els.nameInput.value.trim() : "";
  const description = els.descInput ? els.descInput.value.trim() : "";
  if (displayName.length > 128) {
    if (els.errorEl) {
      els.errorEl.textContent = "节点名最多 128 个字符。";
      els.errorEl.hidden = false;
    }
    if (els.nameInput) els.nameInput.focus();
    return;
  }
  if (description.length > 500) {
    if (els.errorEl) {
      els.errorEl.textContent = "备注最多 500 个字符。";
      els.errorEl.hidden = false;
    }
    if (els.descInput) els.descInput.focus();
    return;
  }

  editNodeBusy = true;
  if (els.btnSubmit) {
    els.btnSubmit.disabled = true;
    setBtnLabel(els.btnSubmit, "保存中…");
  }
  if (els.btnCancel) els.btnCancel.disabled = true;
  const targetNodeId = editingNodeId;
  try {
    const updated = await fetchJson("/v1/nodes/" + encodeURIComponent(targetNodeId), {
      method: "PATCH",
      headers: { "Content-Type": "application/json", "X-Actor": "human" },
      body: JSON.stringify({
        display_name: displayName,
        description: description,
      }),
    });
    const idx = (state.nodes || []).findIndex((n) => String(n.node_id) === targetNodeId);
    if (idx >= 0 && updated) {
      state.nodes[idx] = Object.assign({}, state.nodes[idx], {
        display_name: String(updated.display_name || ""),
        description: String(updated.description || ""),
      });
    }
    editNodeBusy = false;
    await closeDialogSmooth(els.dialog);
    if (typeof renderFleet === "function") renderFleet();
    if (typeof scheduleScopedRefresh === "function") {
      scheduleScopedRefresh({ type: "node_updated", node_id: targetNodeId });
    }
    const label = displayName || targetNodeId;
    if (typeof setFeedback === "function" && ui.nodeActionStatus) {
      setFeedback(ui.nodeActionStatus, "已更新节点显示信息：" + label + "（未触发重新安装）。", "ok");
    }
    showToast("已更新节点：" + label, "ok");
  } catch (err) {
    if (els.errorEl) {
      els.errorEl.textContent = friendlyError(err);
      els.errorEl.hidden = false;
    }
  } finally {
    editNodeBusy = false;
    if (els.btnSubmit) {
      els.btnSubmit.disabled = false;
      setBtnLabel(els.btnSubmit, "保存");
    }
    if (els.btnCancel) els.btnCancel.disabled = false;
  }
}

function wireEditNodeEvents() {
  const els = getNodeEditEls();
  if (!els.dialog || els.dialog.dataset.wired === "1") return;
  els.dialog.dataset.wired = "1";
  bindDialogLightDismiss(els.dialog, () => !editNodeBusy);
  if (els.nodesTbody) {
    els.nodesTbody.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target.closest("[data-edit-node]") : null;
      if (!target) return;
      ev.stopPropagation();
      openEditNodeDialog(target.getAttribute("data-edit-node") || "");
    });
  }
  if (els.form) els.form.addEventListener("submit", (ev) => { void handleEditNodeSubmit(ev); });
  if (els.btnCancel) els.btnCancel.addEventListener("click", () => { if (!editNodeBusy) void closeDialogSmooth(els.dialog); });
  if (els.btnClose) els.btnClose.addEventListener("click", () => { if (!editNodeBusy) void closeDialogSmooth(els.dialog); });
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", wireEditNodeEvents, { once: true });
} else {
  wireEditNodeEvents();
}
