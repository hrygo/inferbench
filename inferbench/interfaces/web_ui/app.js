  "use strict";
  // Compose, confirm, export, event wiring and startup. Loaded last by index.html.

  async function loadAtomCatalog() {
    try {
      const data = await fetchJson("/v1/catalog/atoms");
      if (!data || !Array.isArray(data.atoms) || !Array.isArray(data.recipes)) {
        throw new Error("原子实验目录的返回格式不正确。");
      }
      const previousRecipe = ui.qpRecipe.value;
      const previousChecked = new Set(getCheckedAtomIds());
      catalogCache = {
        recipes: data.recipes,
        atoms: data.atoms,
        control_available_engines: Array.isArray(data.control_available_engines) ? data.control_available_engines : []
      };
      const engines = catalogCache.control_available_engines;
      ui.catalogEnginesHint.textContent = "控制面可用引擎：" + (engines.length ? engines.join("、") : "未声明");
      ui.catalogEnginesHint.removeAttribute("title");

      let recipeHtml = '<option value="">自定义勾选原子实验</option>';
      for (const recipe of data.recipes) {
        const count = Array.isArray(recipe.atom_ids) ? recipe.atom_ids.length : 0;
        recipeHtml += '<option value="' + esc(recipe.recipe_id) + '">' + esc(recipe.title || recipe.recipe_id) + ' · ' + count + ' 原子</option>';
      }
      ui.qpRecipe.innerHTML = recipeHtml;
      const stillThere = data.recipes.some((recipe) => recipe.recipe_id === previousRecipe);
      ui.qpRecipe.value = stillThere ? previousRecipe : "";

      ui.atomCardsGrid.innerHTML = data.atoms.length
        ? data.atoms.map(renderAtomCard).join("")
        : '<p class="empty-note">当前目录没有可用的原子实验。</p>';
      const boxes = Array.from(ui.atomCardsGrid.querySelectorAll(".atom-checkbox"));
      for (const cb of boxes) {
        if (previousChecked.has(cb.value)) cb.checked = true;
      }
      if (stillThere && previousChecked.size === 0) {
        const recipe = data.recipes.find((item) => item.recipe_id === previousRecipe);
        if (recipe && Array.isArray(recipe.atom_ids)) {
          const ids = new Set(recipe.atom_ids);
          for (const cb of boxes) cb.checked = ids.has(cb.value);
        }
      }
      updateAtomSummary();
      syncJourney();
      return true;
    } catch (err) {
      const message = friendlyError(err);
      ui.catalogEnginesHint.textContent = "目录加载失败";
      ui.catalogEnginesHint.title = message;
      showToast("原子实验目录加载失败：" + message, "error");
      return false;
    }
  }

  function onNodeSelectChange() {
    const nodeId = ui.qpNode.value;
    if (!nodeId) {
      if (state.selectedNode) {
        resetFlowForChoiceChange();
        state.selectedNode = "";
        renderFleet();
        syncJourney();
        setFeedback(ui.composeStatus, "已清除目标节点。请重新选择在线节点。", null);
      }
      return;
    }
    selectNode(nodeId);
  }

  function onRecipeChange() {
    const rid = ui.qpRecipe.value;
    const recipe = rid ? (catalogCache.recipes || []).find((item) => item.recipe_id === rid) : null;
    if (rid && recipe && Array.isArray(recipe.atom_ids)) {
      const wanted = new Set(recipe.atom_ids);
      const boxes = ui.atomCardsGrid.querySelectorAll(".atom-checkbox");
      for (const cb of boxes) cb.checked = wanted.has(cb.value);
    }
    updateAtomSummary();
    resetFlowForChoiceChange();
    syncJourney();
    if (recipe) {
      setFeedback(ui.composeStatus, "已套用场景「" + recipe.title + "」，可在原子实验中微调。", null);
    } else if (!rid) {
      setFeedback(ui.composeStatus, "可自定义勾选原子实验，或重新选择场景模板。", null);
    }
  }

  function onAtomChange(ev) {
    const input = ev.target;
    if (!input || !input.classList || !input.classList.contains("atom-checkbox")) return;
    if (ui.qpRecipe.value) ui.qpRecipe.value = "";
    updateAtomSummary();
    resetFlowForChoiceChange();
    syncJourney();
    const atom = (catalogCache.atoms || []).find((item) => item.atom_id === input.value);
    const label = atom && atom.title ? atom.title : input.value;
    if (input.checked) setFeedback(ui.composeStatus, "已加入原子实验：" + label + "。配置变更后请重新生成草稿。", null);
    else setFeedback(ui.composeStatus, "已移除原子实验：" + label + "。配置变更后请重新生成草稿。", null);
  }

  async function handleComposeSubmit(ev) {
    ev.preventDefault();
    if (ui.btnQuickPlan.disabled) return;
    const nodeId = ui.qpNode.value.trim();
    const recipeId = ui.qpRecipe.value.trim();
    const selectedAtoms = getCheckedAtomIds();
    const model = ui.qpModel.value.trim();
    const engine = ui.qpEngine.value.trim() || "auto";
    const targetUrls = parseTargetUrls(ui.qpTarget.value);
    const node = state.nodes.find((item) => String(item.node_id) === nodeId);
    if (!nodeId || !node || String(node.status || "").toLowerCase() !== "online") {
      setFeedback(ui.composeStatus, "请先选择一个在线节点。", "error");
      ui.qpNode.focus();
      return;
    }
    if (!recipeId && selectedAtoms.length === 0) {
      setFeedback(ui.composeStatus, "请选择场景模板，或至少勾选一个原子实验。", "error");
      ui.atomTray.open = true;
      ui.qpRecipe.focus();
      return;
    }
    if (!model) {
      setFeedback(ui.composeStatus, "请填写模型名。", "error");
      ui.qpModel.focus();
      return;
    }
    const badTarget = invalidTargetUrl(targetUrls);
    if (badTarget) {
      setFeedback(ui.composeStatus, "推理服务端点格式不正确：" + badTarget + "。请输入以 http:// 或 https:// 开头的完整地址。", "error");
      ui.qpTarget.focus();
      return;
    }
    state.selectedNode = nodeId;
    ui.btnQuickPlan.disabled = true;
    ui.btnQuickPlan.setAttribute("aria-busy", "true");
    ui.btnQuickPlan.textContent = "生成草稿中…";
    setFeedback(ui.composeStatus, "正在按复用优先策略生成草稿计划…", null);
    try {
      const res = await fetchJson("/v1/experiments/compose", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify({
          node_id: nodeId,
          recipe_id: recipeId || null,
          atom_ids: selectedAtoms,
          model,
          engine,
          target_urls: targetUrls,
          create_draft: true
        })
      });
      const exp = res && res.experiment ? res.experiment : null;
      const plan = res && res.plan ? res.plan : null;
      if (!exp || !exp.experiment_id) throw new Error("控制面未返回草稿标识。");
      state.flow = freshFlow();
      state.flow.draftCreated = true;
      state.lastDraftId = exp.experiment_id;
      setLastTargetsText(ui.qpTarget.value.trim());
      const stageCount = plan && Array.isArray(plan.stages) ? plan.stages.length : 0;
      ui.draftCalloutTitle.textContent = exp.name || "未命名草稿";
      ui.draftCalloutDetail.textContent = (exp.experiment_id || "") + " · " + stageCount + " 个阶段 · 预计 " + formatDuration(plan ? plan.estimated_duration_sec : null) + " · 节点 " + nodeId + " · 端点 " + (targetUrls.length ? targetUrls.join("、") : "节点默认") + " · 确认前不会执行";
      ui.draftCallout.hidden = false;
      setFeedback(ui.composeStatus, "草稿已生成。请在复核后确认启动，草稿不会自动执行。", "ok");
      showToast("草稿已生成：" + (exp.name || exp.experiment_id), "ok");
      if (!state.experiments.some((item) => item.experiment_id === exp.experiment_id)) {
        state.experiments = [exp].concat(state.experiments);
        renderMetrics();
        renderLedger();
        renderOverview();
      }
      syncJourney();
      await refreshAll();
      scrollToElement(ui.draftCallout);
      window.setTimeout(() => { ui.btnDraftConfirm.focus({ preventScroll: true }); }, 60);
    } catch (err) {
      const message = friendlyError(err);
      setFeedback(ui.composeStatus, "生成草稿失败：" + message, "error");
      showToast("生成草稿失败：" + message, "error");
    } finally {
      ui.btnQuickPlan.disabled = false;
      ui.btnQuickPlan.removeAttribute("aria-busy");
      ui.btnQuickPlan.textContent = "生成实验草稿";
    }
  }

  function focusDraftInLedger() {
    if (!state.lastDraftId) {
      showToast("还没有刚生成的草稿可查看。", "error");
      return;
    }
    state.filter = "draft";
    state.query = "";
    state.visibleLimit = PAGE_SIZE;
    ui.expSearch.value = "";
    renderLedger();
    setView("runs", { preserveScroll: true });
    scrollToElement($("ledger"));
    window.setTimeout(() => { ui.expSearch.focus({ preventScroll: true }); }, 120);
  }

  function isBackdropClick(dialog, ev) {
    if (ev.target !== dialog) return false;
    const rect = dialog.getBoundingClientRect();
    return ev.clientX < rect.left || ev.clientX > rect.right || ev.clientY < rect.top || ev.clientY > rect.bottom;
  }

  async function loadExperimentDetail(expId) {
    if (!expId) return;
    const seq = ++detailSeq;
    if (!ui.detailPanel.open) ui.detailPanel.showModal();
    ui.detailPanel.setAttribute("aria-busy", "true");
    ui.detailTitle.textContent = "正在读取实验详情…";
    ui.detailMeta.textContent = String(expId);
    ui.detailInsights.innerHTML = "";
    ui.detailStages.innerHTML = '<p class="empty-note">正在读取实验计划与运行结果…</p>';
    try {
      const data = await fetchJson("/v1/experiments/" + encodeURIComponent(expId));
      if (seq !== detailSeq || !ui.detailPanel.open) return;
      renderDetail(data);
      state.flow.detailViewed = true;
      syncJourney();
    } catch (err) {
      if (seq !== detailSeq) return;
      const message = friendlyError(err);
      ui.detailTitle.textContent = "实验详情加载失败";
      ui.detailMeta.textContent = String(expId);
      ui.detailInsights.innerHTML = "";
      ui.detailStages.innerHTML = '<p class="stage-error" role="alert">加载失败：' + esc(message) + '</p><p class="empty-note">关闭后重试；如果问题持续，请先刷新数据。</p>';
      showToast("实验详情加载失败：" + message, "error");
    } finally {
      if (seq === detailSeq) ui.detailPanel.removeAttribute("aria-busy");
    }
  }

  function uniqueJoin(values) {
    const unique = [];
    for (const value of values) {
      if (value === null || value === undefined || value === "") continue;
      const text = String(value);
      if (!unique.includes(text)) unique.push(text);
    }
    return unique.join("、");
  }

  async function openActionDialog(kind, expId) {
    if (!expId || (kind !== "confirm" && kind !== "abort")) return;
    if (ui.actionDialog.open || actionBusy) return;
    const seq = ++actionSeq;
    let data;
    try {
      data = await fetchJson("/v1/experiments/" + encodeURIComponent(expId));
    } catch (err) {
      if (seq !== actionSeq) return;
      showToast("读取实验当前状态失败：" + friendlyError(err), "error");
      return;
    }
    if (seq !== actionSeq || actionBusy || ui.actionDialog.open) return;
    const exp = data.experiment || {};
    const plan = data.plan || {};
    const current = String(exp.status || "").toUpperCase();
    if (kind === "confirm" && current !== "DRAFT") {
      showToast("状态已变化：这份实验当前是「" + expStatusLabel(current) + "」，不能再次确认。", "error");
      await refreshAll();
      return;
    }
    if (kind === "abort" && current !== "CONFIRMED" && current !== "RUNNING") {
      showToast("状态已变化：这份实验当前是「" + expStatusLabel(current) + "」，不需要中止。", "error");
      await refreshAll();
      return;
    }
    const planStages = Array.isArray(plan.stages) ? plan.stages : [];
    const isConfirm = kind === "confirm";
    const stageCount = planStages.length;
    const nodes = uniqueJoin(planStages.map((stage) => stage.node_id));
    const models = uniqueJoin(planStages.map((stage) => stage.model));
    const endpoints = uniqueJoin([].concat(...planStages.map((stage) => Array.isArray(stage.target_urls) ? stage.target_urls : [])));
    const version = exp.resource_version === undefined ? "" : String(exp.resource_version);
    const name = exp.name || expId;

    ui.actionKicker.textContent = isConfirm ? "待确认操作 · 启动实验" : "危险操作 · 中止实验";
    ui.actionTitle.textContent = isConfirm ? "确认启动这个实验？" : "确认中止这个正在执行的实验？";
    ui.actionCopy.textContent = isConfirm
      ? "确认后，节点会按计划阶段执行压测。草稿在确认前不会产生压测流量；启动后如需停止，只能中止整次实验。"
      : "中止会请求节点停止后续阶段；已经产出的阶段指标会保留在实验记录中。";

    const facts = [
      ["实验", name],
      ["实验 ID", exp.experiment_id || expId],
      ["当前状态", expStatusLabel(current)],
      ["资源版本", "v" + (version || "—")],
      ["阶段", stageCount ? stageCount + " 个" : "—"],
      ["目标节点", nodes || "—"],
      ["推理端点", endpoints || "—"],
      ["预计时长", formatDuration(plan.estimated_duration_sec)],
      ["模型", models || "—"]
    ];
    ui.actionFacts.innerHTML = facts.map((row) => '<dt>' + esc(row[0]) + '</dt><dd>' + esc(row[1]) + '</dd>').join("");
    ui.actionError.hidden = true;
    ui.actionError.textContent = "";
    ui.btnActionSubmit.className = isConfirm ? "btn btn--primary" : "btn btn--danger";
    ui.btnActionSubmit.disabled = false;
    ui.btnActionSubmit.removeAttribute("aria-busy");
    ui.btnActionCancel.disabled = false;
    ui.btnActionSubmit.textContent = isConfirm ? "确认并启动" : "确认中止";
    ui.btnActionCancel.textContent = isConfirm ? "先不启动" : "保留运行";

    actionContext = {
      kind,
      expId: exp.experiment_id || expId,
      version,
      idempotencyKey: "ui_" + (exp.experiment_id || expId) + "_" + Date.now(),
      name
    };
    ui.actionDialog.showModal();
    ui.btnActionSubmit.focus();
  }

  async function runActionTrigger(btn, kind, expId) {
    if (!btn || btn.disabled) return;
    const original = btn.textContent;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    btn.textContent = "读取中…";
    try {
      await openActionDialog(kind, expId);
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        btn.removeAttribute("aria-busy");
        btn.textContent = original;
      }
    }
  }

  async function submitAction() {
    if (!actionContext || actionBusy) return;
    const ctx = actionContext;
    actionBusy = true;
    ui.btnActionSubmit.disabled = true;
    ui.btnActionCancel.disabled = true;
    ui.btnActionSubmit.setAttribute("aria-busy", "true");
    ui.actionError.hidden = true;
    ui.actionError.textContent = "";
    const idleLabel = ctx.kind === "confirm" ? "确认并启动" : "确认中止";
    ui.btnActionSubmit.textContent = ctx.kind === "confirm" ? "正在启动…" : "正在中止…";
    let ok = false;
    try {
      if (ctx.kind === "confirm") {
        await fetchJson("/v1/experiments/" + encodeURIComponent(ctx.expId) + "/confirm", {
          method: "POST",
          headers: {
            "If-Match": String(ctx.version),
            "Idempotency-Key": ctx.idempotencyKey,
            "X-Actor": "human"
          }
        });
        state.flow.draftCreated = true;
        state.flow.confirmed = true;
        ui.draftCallout.hidden = true;
        showToast("已确认启动：" + ctx.name, "ok");
      } else {
        await fetchJson("/v1/experiments/" + encodeURIComponent(ctx.expId) + "/abort", {
          method: "POST",
          headers: { "X-Actor": "human" }
        });
        showToast("已中止：" + ctx.name, "ok");
      }
      ok = true;
    } catch (err) {
      const message = friendlyError(err);
      ui.actionError.textContent = "操作失败：" + message;
      ui.actionError.hidden = false;
      showToast("操作失败：" + message, "error");
      if (err && (err.status === 400 || err.status === 404 || err.status === 409 || err.status === 422)) {
        ui.btnActionSubmit.textContent = "状态已变化";
        ui.btnActionCancel.textContent = "关闭";
        void refreshAll();
      }
      return;
    } finally {
      actionBusy = false;
      ui.btnActionSubmit.removeAttribute("aria-busy");
      ui.btnActionCancel.disabled = false;
      if (!ok && ui.btnActionSubmit.textContent !== "状态已变化") {
        ui.btnActionSubmit.disabled = false;
        ui.btnActionSubmit.textContent = idleLabel;
      }
    }
    if (ok) {
      ui.actionDialog.close();
      if (ctx.kind === "confirm") {
        state.filter = "running";
        state.query = "";
        state.visibleLimit = PAGE_SIZE;
        ui.expSearch.value = "";
        setView("runs");
      }
      await refreshAll();
    }
  }

  function renderExportReady(res) {
    const filename = res.filename || res.export_id || "inferbench-export";
    state.flow.exported = true;
    syncJourney();
    ui.exportStatus.classList.remove("is-error");
    ui.exportStatus.classList.add("is-ok");
    ui.exportStatus.innerHTML = '快照包已生成：<code>' + esc(filename) + '</code> <button class="btn btn--primary btn--small" id="btn-download-export" type="button">下载快照包</button>';
    const dlBtn = $("btn-download-export");
    if (dlBtn) dlBtn.addEventListener("click", () => { void downloadExport(res.export_id, res.filename); });
  }

  async function handleExport() {
    if (ui.btnExportAll.disabled) return;
    ui.btnExportAll.disabled = true;
    ui.btnExportAll.setAttribute("aria-busy", "true");
    ui.btnExportAll.textContent = "正在生成快照…";
    setFeedback(ui.exportStatus, "正在生成脱敏快照包…", null);
    try {
      const res = await fetchJson("/v1/exports", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify({ include_handback_compat: true })
      });
      if (!res || !res.export_id) throw new Error("控制面未返回导出标识。");
      renderExportReady(res);
      showToast("快照包已生成，可下载保存。", "ok");
    } catch (err) {
      const message = friendlyError(err);
      setFeedback(ui.exportStatus, "导出失败：" + message, "error");
      showToast("导出失败：" + message, "error");
    } finally {
      ui.btnExportAll.disabled = false;
      ui.btnExportAll.removeAttribute("aria-busy");
      ui.btnExportAll.textContent = "导出快照包";
    }
  }

  async function downloadExport(exportId, filename) {
    const dlBtn = $("btn-download-export");
    if (dlBtn) {
      dlBtn.disabled = true;
      dlBtn.setAttribute("aria-busy", "true");
      dlBtn.textContent = "下载中…";
    }
    try {
      const resp = await fetch("/v1/exports/" + encodeURIComponent(exportId) + "/download", { headers: authHeaders() });
      if (!resp.ok) {
        let text = "";
        try { text = await resp.text(); } catch (err) { /* unreadable body */ }
        const err = new Error(extractErrorMessage(text) || ("下载失败（HTTP " + resp.status + "）"));
        err.status = resp.status;
        throw err;
      }
      const blob = await resp.blob();
      const objectUrl = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = filename || "inferbench-export";
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.setTimeout(() => URL.revokeObjectURL(objectUrl), 4000);
      if (dlBtn) {
        const previous = ui.exportStatus.querySelector(".download-error");
        if (previous) previous.remove();
        ui.exportStatus.classList.remove("is-error");
        ui.exportStatus.classList.add("is-ok");
        dlBtn.disabled = false;
        dlBtn.removeAttribute("aria-busy");
        dlBtn.textContent = "下载快照包";
      }
      showToast("已开始下载：" + (filename || "快照包"), "ok");
    } catch (err) {
      const message = friendlyError(err);
      showToast("下载失败：" + message, "error");
      if (dlBtn && dlBtn.isConnected) {
        dlBtn.disabled = false;
        dlBtn.removeAttribute("aria-busy");
        dlBtn.textContent = "重试下载";
        const previous = ui.exportStatus.querySelector(".download-error");
        if (previous) previous.remove();
        const span = document.createElement("span");
        span.className = "download-error";
        span.textContent = " 下载失败：" + message;
        ui.exportStatus.appendChild(span);
        ui.exportStatus.classList.remove("is-ok");
        ui.exportStatus.classList.add("is-error");
      }
    }
  }

  function connectSSE() {
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    const token = getToken();
    if (!token) return;
    eventStatus = "connecting";
    try {
      eventSource = new EventSource("/v1/events?token=" + encodeURIComponent(token));
    } catch (err) {
      eventStatus = "reconnecting";
      setEventsCountText();
      return;
    }
    const current = eventSource;
    current.onopen = function () {
      if (eventSource !== current) return;
      eventStatus = "open";
      setEventsCountText();
    };
    current.onmessage = function (ev) {
      if (eventSource !== current) return;
      logEventData(ev.data);
      scheduleRefresh(250);
    };
    current.onerror = function () {
      if (eventSource !== current) return;
      eventStatus = "reconnecting";
      setEventsCountText();
    };
  }

  async function runPreflight(btn) {
    const nodeId = btn.getAttribute("data-preflight") || "";
    if (!nodeId || btn.disabled) return;
    const original = btn.textContent;
    btn.disabled = true;
    btn.setAttribute("aria-busy", "true");
    btn.textContent = "预检中…";
    setFeedback(ui.nodeActionStatus, "正在运行 S0 预检：" + nodeId + "…", null);
    try {
      await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/preflight", {
        method: "POST",
        headers: { "X-Actor": "human" }
      });
      setFeedback(ui.nodeActionStatus, "S0 预检完成：" + nodeId + "。", "ok");
      showToast("S0 预检完成：" + nodeId, "ok");
      scheduleRefresh(150);
    } catch (err) {
      const message = friendlyError(err);
      setFeedback(ui.nodeActionStatus, "S0 预检失败：" + nodeId + " · " + message, "error");
      showToast("S0 预检失败：" + message, "error");
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        btn.removeAttribute("aria-busy");
        btn.textContent = original;
      }
    }
  }

  async function onFleetClick(ev) {
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target) return;
    const useBtn = target.closest("button[data-use-node]");
    if (useBtn) {
      selectNode(useBtn.getAttribute("data-use-node") || "");
      return;
    }
    const preflightBtn = target.closest("button[data-preflight]");
    if (preflightBtn) await runPreflight(preflightBtn);
  }

  async function onLedgerClick(ev) {
    const target = ev.target instanceof Element ? ev.target : null;
    if (!target) return;
    const btn = target.closest("button");
    if (!btn) return;
    const confirmId = btn.getAttribute("data-confirm");
    if (confirmId) {
      await runActionTrigger(btn, "confirm", confirmId);
      return;
    }
    const abortId = btn.getAttribute("data-abort");
    if (abortId) {
      await runActionTrigger(btn, "abort", abortId);
      return;
    }
    const detailId = btn.getAttribute("data-detail");
    if (detailId) await loadExperimentDetail(detailId);
  }

  function wireEvents() {
    ui.connectForm.addEventListener("submit", (ev) => {
      ev.preventDefault();
      void attemptConnect(ui.tokenInput.value, false);
    });
    ui.tokenInput.addEventListener("input", () => {
      if (!ui.connectError.hidden) hideConnectError();
    });
    ui.btnOpenConnect.addEventListener("click", openConnectScreen);
    if (ui.btnActivityConnect) ui.btnActivityConnect.addEventListener("click", openConnectScreen);
    ui.btnConnectBack.addEventListener("click", closeConnectScreen);
    ui.btnRefresh.addEventListener("click", () => { void handleManualRefresh(); });
    for (const button of ui.viewButtons) {
      button.addEventListener("click", (ev) => {
        ev.preventDefault();
        if (!state.connected && button.getAttribute("data-view-target")) return;
        setView(button.getAttribute("data-view-target") || "overview");
      });
    }
    if (ui.overviewRecent) {
      ui.overviewRecent.addEventListener("click", (ev) => {
        const target = ev.target instanceof Element ? ev.target.closest("[data-overview-detail]") : null;
        if (target) void loadExperimentDetail(target.getAttribute("data-overview-detail") || "");
      });
    }
    const handleKpiDrill = (el) => {
      const targetView = el.getAttribute("data-kpi-target");
      const filter = el.getAttribute("data-kpi-filter");
      if (!targetView || !state.connected) return;
      if (targetView === "runs" && filter) {
        state.filter = filter;
        state.query = "";
        state.visibleLimit = PAGE_SIZE;
        ui.expSearch.value = "";
        renderLedger();
      }
      setView(targetView);
    };
    for (const cell of document.querySelectorAll(".readout-cell[data-kpi-target]")) {
      cell.addEventListener("click", () => { handleKpiDrill(cell); });
      cell.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); handleKpiDrill(cell); }
      });
    }
    const handleJourneyJump = (stepKey) => {
      if (!state.connected) return;
      if (stepKey === "node") {
        const hasOnline = state.nodes.some((n) => String(n.status || "").toLowerCase() === "online");
        if (!hasOnline) { setView("nodes"); return; }
        ui.qpNode.focus({ preventScroll: true });
        return;
      }
      if (stepKey === "scenario") { ui.qpRecipe.focus({ preventScroll: true }); return; }
      if (stepKey === "draft") {
        if (state.flow.draftCreated && !ui.draftCallout.hidden) { scrollToElement(ui.draftCallout); ui.btnDraftConfirm.focus({ preventScroll: true }); }
        else { ui.btnQuickPlan.focus({ preventScroll: true }); }
        return;
      }
      if (stepKey === "confirm") {
        if (state.lastDraftId && !ui.draftCallout.hidden) { ui.btnDraftConfirm.focus({ preventScroll: true }); return; }
        state.filter = "draft";
        state.query = "";
        state.visibleLimit = PAGE_SIZE;
        ui.expSearch.value = "";
        renderLedger();
        setView("runs");
        return;
      }
      if (stepKey === "result") { setView("runs"); }
    };
    for (const stepEl of ui.journeyStepEls) {
      stepEl.addEventListener("click", () => { handleJourneyJump(stepEl.getAttribute("data-journey-step") || ""); });
      stepEl.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); handleJourneyJump(stepEl.getAttribute("data-journey-step") || ""); }
      });
    }
    window.addEventListener("hashchange", () => {
      if (state.connected) setView(resolveInitialView(), { skipHistory: true, preserveScroll: true });
    });
    wireAddNodeEvents();

    ui.qpNode.addEventListener("change", onNodeSelectChange);
    ui.qpRecipe.addEventListener("change", onRecipeChange);
    ui.atomCardsGrid.addEventListener("change", onAtomChange);
    ui.composeForm.addEventListener("submit", (ev) => { void handleComposeSubmit(ev); });

    ui.btnDraftReview.addEventListener("click", focusDraftInLedger);
    ui.btnDraftConfirm.addEventListener("click", () => {
      if (state.lastDraftId) void runActionTrigger(ui.btnDraftConfirm, "confirm", state.lastDraftId);
    });

    ui.expSearch.addEventListener("input", () => {
      state.query = ui.expSearch.value.trim();
      state.visibleLimit = PAGE_SIZE;
      renderLedger();
    });
    ui.expFilters.addEventListener("click", (ev) => {
      const target = ev.target instanceof Element ? ev.target.closest("button[data-exp-filter]") : null;
      if (!target) return;
      const filter = target.getAttribute("data-exp-filter") || "all";
      if (filter === state.filter) return;
      state.filter = filter;
      state.visibleLimit = PAGE_SIZE;
      renderLedger();
    });
    ui.btnShowMore.addEventListener("click", () => {
      state.visibleLimit += PAGE_SIZE;
      renderLedger();
    });
    ui.expsTbody.addEventListener("click", (ev) => { void onLedgerClick(ev); });
    ui.nodesTbody.addEventListener("click", (ev) => { void onFleetClick(ev); });

    ui.btnExportAll.addEventListener("click", () => { void handleExport(); });

    ui.btnCloseDetail.addEventListener("click", () => { ui.detailPanel.close(); });
    ui.detailPanel.addEventListener("click", (ev) => {
      if (isBackdropClick(ui.detailPanel, ev)) ui.detailPanel.close();
    });
    ui.detailPanel.addEventListener("close", () => {
      detailSeq += 1;
      ui.detailPanel.removeAttribute("aria-busy");
    });

    ui.btnActionCancel.addEventListener("click", () => {
      if (!actionBusy) ui.actionDialog.close();
    });
    ui.btnActionSubmit.addEventListener("click", () => { void submitAction(); });
    ui.actionDialog.addEventListener("cancel", (ev) => {
      if (actionBusy) ev.preventDefault();
    });
    ui.actionDialog.addEventListener("click", (ev) => {
      if (!actionBusy && isBackdropClick(ui.actionDialog, ev)) ui.actionDialog.close();
    });
    ui.actionDialog.addEventListener("close", () => {
      if (actionBusy) return;
      actionSeq += 1;
      actionContext = null;
      ui.actionError.hidden = true;
      ui.actionError.textContent = "";
      ui.btnActionSubmit.disabled = false;
      ui.btnActionSubmit.removeAttribute("aria-busy");
      ui.btnActionSubmit.className = "btn btn--primary";
      ui.btnActionSubmit.textContent = "确认并启动";
      ui.btnActionCancel.disabled = false;
      ui.btnActionCancel.textContent = "先不启动";
    });
  }

  function wireKeyboardShortcuts() {
    document.addEventListener("keydown", (ev) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        if (!state.connected) return;
        if (ui.addNodeDialog.open || ui.actionDialog.open || ui.detailPanel.open) return;
        ev.preventDefault();
        setView("runs", { preserveScroll: true });
        scrollToElement($("ledger"));
        ui.expSearch.focus({ preventScroll: true });
        ui.expSearch.select();
      }
    });
  }

  const THEME_KEY = "inferbench_theme";
  const THEME_ICONS = {
    system: '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/></svg>',
    light: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>',
    dark: '<svg viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>'
  };
  const THEME_LABELS = { system: "自动", light: "浅色", dark: "深色" };
  function applyTheme(mode) {
    const m = mode === "light" || mode === "dark" ? mode : "system";
    if (m === "system") document.documentElement.removeAttribute("data-theme");
    else document.documentElement.setAttribute("data-theme", m);
    const btn = $("btn-theme-toggle"), icon = $("theme-toggle-icon"), lbl = $("theme-toggle-label");
    if (icon) icon.innerHTML = THEME_ICONS[m];
    if (lbl) lbl.textContent = THEME_LABELS[m];
    if (btn) {
      const tip = "切换主题（当前：" + (m === "system" ? "跟随系统" : THEME_LABELS[m]) + "）";
      btn.setAttribute("aria-label", tip); btn.setAttribute("title", tip);
    }
  }
  function wireThemeToggle() {
    let saved = "system";
    try { const v = localStorage.getItem(THEME_KEY); if (v === "light" || v === "dark") saved = v; } catch (e) {}
    applyTheme(saved);
    const btn = $("btn-theme-toggle");
    if (btn) btn.addEventListener("click", () => {
      const cur = document.documentElement.getAttribute("data-theme") || "system";
      const next = cur === "system" ? "light" : (cur === "light" ? "dark" : "system");
      try { if (next === "system") localStorage.removeItem(THEME_KEY); else localStorage.setItem(THEME_KEY, next); } catch (e) {}
      applyTheme(next);
    });
  }

  function init() {
    initUi();
    wireThemeToggle();
    wireEvents();
    wireKeyboardShortcuts();
    setView(resolveInitialView(), { skipHistory: true, preserveScroll: true });
    ui.tokenInput.value = getToken();
    ui.qpTarget.value = getLastTargetsText();
    ui.btnRefresh.disabled = true;
    setHealthIdle("未连接");
    if (ui.tokenInput.value) {
      ui.connectProgress.textContent = "正在恢复连接…";
      void attemptConnect(ui.tokenInput.value, true);
    }
  }

  init();
