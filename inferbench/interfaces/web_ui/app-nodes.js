  "use strict";
  // Manual node registration & SSH agent package push/install controller.
  // Loaded after app-workspace.js and before app.js.

  const DEPLOY_PHASE_LABELS = {
    locating_package: "正在查找控制面 Agent 安装包…",
    pushing_package: "正在通过 SSH/SCP 推送安装包到目标节点…",
    installing_agent: "正在以 root 身份执行 Agent 安装…",
    verifying_agent: "安装包已执行完成，正在验证目标节点 Agent 连通性与能力…",
    done: "执行完成"
  };

  let cachedAgentPackages = [];
  let pkgUploadBusy = false;
  let sshTestBusy = false;
  let modelProbeBusy = false;
  let deleteNodeBusy = false;
  let pendingDeleteNodeId = "";

  function initAddNodeUi() {
    ui.btnProbeModels = $("btn-probe-models");
    ui.nodeDeployToggle = $("node-deploy-toggle");
    ui.nodeDeployFields = $("node-deploy-fields");
    ui.nodeSshUser = $("node-ssh-user");
    ui.nodeSshPassword = $("node-ssh-password");
    ui.nodeSshPort = $("node-ssh-port");
    ui.nodeControlUrl = $("node-control-url");
    ui.nodePackageSelect = $("node-package-select");
    ui.btnUploadAgentPkg = $("btn-upload-agent-pkg");
    ui.nodePackageFile = $("node-package-file");
    ui.nodeRemoteDir = $("node-remote-dir");
    ui.btnTestSsh = $("btn-test-ssh");
    ui.sshTestStatus = $("ssh-test-status");
    ui.nodeAutoInstall = $("node-auto-install");
    ui.nodeAutoInstallHint = $("node-auto-install-hint");
    ui.nodePackageHint = $("node-package-hint");
    ui.addNodeProgress = $("add-node-progress");
    ui.addNodeLogWrap = $("add-node-log-wrap");
    ui.addNodeLog = $("add-node-log");
    ui.btnAddNodeX = $("btn-add-node-x");
    ui.nodeDeleteDialog = $("node-delete-dialog");
    ui.nodeDeleteTitle = $("node-delete-title");
    ui.nodeDeleteFacts = $("node-delete-facts");
    ui.nodeDeleteError = $("node-delete-error");
    ui.btnNodeDeleteCancel = $("btn-node-delete-cancel");
    ui.btnNodeDeleteSubmit = $("btn-node-delete-submit");
  }

  function showAddNodeError(message) {
    ui.addNodeError.textContent = message;
    ui.addNodeError.hidden = false;
  }

  function hideAddNodeError() {
    ui.addNodeError.hidden = true;
    ui.addNodeError.textContent = "";
  }

  function setAddNodeProgress(message) {
    if (!ui.addNodeProgress) return;
    if (!message) {
      ui.addNodeProgress.hidden = true;
      ui.addNodeProgress.textContent = "";
      return;
    }
    ui.addNodeProgress.textContent = message;
    ui.addNodeProgress.hidden = false;
  }

  function setAddNodeLog(output) {
    if (!ui.addNodeLogWrap || !ui.addNodeLog) return;
    const text = String(output || "").trim();
    if (!text) {
      ui.addNodeLogWrap.hidden = true;
      ui.addNodeLogWrap.open = false;
      ui.addNodeLog.textContent = "";
      return;
    }
    ui.addNodeLog.textContent = text;
    ui.addNodeLogWrap.hidden = false;
    ui.addNodeLogWrap.open = true;
  }

  function formatPackageSize(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return "";
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  function syncSshInstallState() {
    const deployEnabled = Boolean(ui.nodeDeployToggle && ui.nodeDeployToggle.checked);
    if (ui.nodeDeployFields) ui.nodeDeployFields.hidden = !deployEnabled;
    if (!deployEnabled) {
      if (!addNodeBusy) ui.btnAddNodeSubmit.textContent = "确认添加";
      return;
    }
    const sshUser = ui.nodeSshUser ? ui.nodeSshUser.value.trim() : "";
    const isRoot = sshUser === "root";
    if (ui.nodeAutoInstall) {
      if (isRoot) {
        if (ui.nodeAutoInstall.disabled) ui.nodeAutoInstall.checked = true;
        ui.nodeAutoInstall.disabled = false;
      } else {
        ui.nodeAutoInstall.checked = false;
        ui.nodeAutoInstall.disabled = true;
      }
    }
    if (ui.nodeAutoInstallHint) {
      if (!sshUser) {
        ui.nodeAutoInstallHint.textContent = "填写 root 用户可推送后直接自动安装并验证上线；普通用户仅推送安装包并生成 sudo 安装命令。";
      } else if (isRoot) {
        ui.nodeAutoInstallHint.textContent = "检测到 root 用户：推送完成后将直接执行 Agent 安装并自动探测节点健康状态。";
      } else {
        ui.nodeAutoInstallHint.textContent = "当前用户为 " + sshUser + "（非 root）：仅推送安装包到远端目录，完成后返回 sudo 安装命令。";
      }
    }
    if (!addNodeBusy) {
      const autoInstall = Boolean(ui.nodeAutoInstall && ui.nodeAutoInstall.checked && isRoot);
      ui.btnAddNodeSubmit.textContent = autoInstall ? "推送并安装 Agent" : "添加并推送安装包";
    }
  }

  function renderAgentPackageOptions(arch, selectPath) {
    if (!ui.nodePackageSelect) return;
    const selectedArch = String(arch || "").toLowerCase();
    const sorted = cachedAgentPackages.slice().sort((a, b) => {
      const aMatch = a.arch === selectedArch ? 1 : 0;
      const bMatch = b.arch === selectedArch ? 1 : 0;
      if (aMatch !== bMatch) return bMatch - aMatch;
      return (b.kind === "run" ? 1 : 0) - (a.kind === "run" ? 1 : 0);
    });
    let html = '<option value="">自动匹配当前架构安装包（优先 .run）</option>';
    for (const pkg of sorted) {
      const sizeText = formatPackageSize(pkg.size_bytes);
      const meta = [pkg.arch || "unknown", pkg.kind === "run" ? "自解压 .run" : ".tar.gz", sizeText].filter(Boolean).join(" · ");
      html += '<option value="' + esc(pkg.path) + '">' + esc(pkg.filename) + '（' + esc(meta) + '）</option>';
    }
    ui.nodePackageSelect.innerHTML = html;
    if (selectPath) ui.nodePackageSelect.value = selectPath;
    if (ui.nodePackageHint) {
      if (sorted.length) {
        ui.nodePackageHint.textContent = "已在控制面检测到 " + sorted.length + " 个可用安装包，将优先推送匹配架构的 .run 安装包；也可点击右侧上传新包。";
      } else {
        ui.nodePackageHint.textContent = "控制面暂未检测到预置安装包；请点击右上角「上传安装包」上传 .run 或 .tar.gz。";
      }
    }
  }

  async function loadAgentPackages(selectPath) {
    try {
      const res = await fetchJson("/v1/nodes/agent-packages");
      cachedAgentPackages = Array.isArray(res && res.packages) ? res.packages : [];
    } catch (err) {
      cachedAgentPackages = [];
    }
    renderAgentPackageOptions(ui.nodeArchInput ? ui.nodeArchInput.value : "x86_64", selectPath);
  }

  async function handleAgentPackageUpload(file) {
    if (!file || pkgUploadBusy || addNodeBusy) return;
    const lower = String(file.name || "").toLowerCase();
    if (!lower.endsWith(".run") && !lower.endsWith(".tar.gz")) {
      showAddNodeError("仅支持上传 .run 或 .tar.gz 格式的 Agent 安装包。");
      return;
    }
    hideAddNodeError();
    pkgUploadBusy = true;
    if (ui.btnUploadAgentPkg) {
      ui.btnUploadAgentPkg.disabled = true;
      ui.btnUploadAgentPkg.textContent = "上传中…";
    }
    setAddNodeProgress("正在上传安装包 " + file.name + "（" + formatPackageSize(file.size) + "）到控制面…");
    try {
      const headers = {
        "Content-Type": "application/octet-stream",
        "X-Filename": file.name,
        "X-Actor": "human"
      };
      if (state.token) headers["X-Cluster-Token"] = state.token;
      const resp = await fetch("/v1/nodes/agent-packages/upload?filename=" + encodeURIComponent(file.name), {
        method: "POST",
        headers,
        body: file
      });
      if (!resp.ok) {
        let detail = "HTTP " + resp.status;
        try {
          const errJson = await resp.json();
          if (errJson && errJson.detail) detail = String(errJson.detail);
        } catch (ignore) {}
        throw new Error(detail);
      }
      const uploaded = await resp.json();
      await loadAgentPackages(uploaded && uploaded.path ? uploaded.path : "");
      showToast("安装包已上传到控制面：" + (uploaded.filename || file.name), "ok");
    } catch (err) {
      const msg = friendlyError(err);
      showAddNodeError("上传安装包失败：" + msg);
      showToast("上传安装包失败：" + msg, "error");
    } finally {
      pkgUploadBusy = false;
      setAddNodeProgress("");
      if (ui.btnUploadAgentPkg) {
        ui.btnUploadAgentPkg.disabled = false;
        ui.btnUploadAgentPkg.textContent = "上传安装包";
      }
      if (ui.nodePackageFile) ui.nodePackageFile.value = "";
    }
  }

  async function handleTestSshClick() {
    if (sshTestBusy || addNodeBusy) return;
    hideAddNodeError();
    const hostIp = ui.nodeIpInput.value.trim();
    const sshUser = ui.nodeSshUser ? ui.nodeSshUser.value.trim() : "";
    const sshPassword = ui.nodeSshPassword ? ui.nodeSshPassword.value : "";
    const sshPort = Number(ui.nodeSshPort ? ui.nodeSshPort.value : 22);
    if (!hostIp || /\s/.test(hostIp) || /^https?:\/\//i.test(hostIp)) {
      showAddNodeError("请先填写有效的节点 IP 或主机地址后再测试 SSH 连接。");
      ui.nodeIpInput.focus();
      return;
    }
    if (!sshUser || !sshPassword) {
      showAddNodeError("请先填写 SSH 用户名与密码后再测试连接。");
      (sshUser ? ui.nodeSshPassword : ui.nodeSshUser).focus();
      return;
    }
    sshTestBusy = true;
    if (ui.btnTestSsh) {
      ui.btnTestSsh.disabled = true;
      ui.btnTestSsh.textContent = "探测中…";
    }
    setFeedback(ui.sshTestStatus, "正在验证 SSH 凭据并探测远端架构…", null);
    try {
      const res = await fetchJson("/v1/nodes/ssh-test", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify({ ssh_host: hostIp, ssh_port: sshPort, ssh_user: sshUser, ssh_password: sshPassword })
      });
      if (!res || !res.ok) {
        const detail = (res && (res.error || res.message)) || "SSH 连接失败。";
        setFeedback(ui.sshTestStatus, "SSH 探测失败：" + shortError(detail), "error");
        if (res && res.error) setAddNodeLog(res.error);
        return;
      }
      setFeedback(ui.sshTestStatus, res.message || "SSH 连通成功。", "ok");
      if (res.arch === "x86_64" || res.arch === "aarch64") {
        ui.nodeArchInput.value = res.arch;
        addNodeArchTouched = true;
        renderAgentPackageOptions(res.arch);
      }
      if (res.hostname && !ui.nodeHostnameInput.value.trim()) {
        ui.nodeHostnameInput.value = res.hostname;
      }
      syncSshInstallState();
    } catch (err) {
      setFeedback(ui.sshTestStatus, "SSH 探测失败：" + friendlyError(err), "error");
    } finally {
      sshTestBusy = false;
      if (ui.btnTestSsh) {
        ui.btnTestSsh.disabled = false;
        ui.btnTestSsh.textContent = "测试 SSH 连接并探测架构";
      }
    }
  }

  function openAddNodeDialog(prefillNode) {
    if (!state.connected) {
      showToast("请先连接控制面后再添加节点。", "error");
      return;
    }
    if (ui.addNodeDialog.open || addNodeBusy) return;
    const node = prefillNode && typeof prefillNode === "object" && prefillNode.node_id ? prefillNode : null;
    ui.addNodeForm.reset();
    ui.nodeIdInput.value = node ? String(node.node_id || "") : "";
    ui.nodeIpInput.value = node ? String(node.host_ip || "") : "";
    ui.nodePortInput.value = node && node.agent_port ? String(node.agent_port) : "8810";
    ui.nodeCardsInput.value = node && node.card_count !== undefined && node.card_count !== null ? String(node.card_count) : "8";
    ui.nodeVendorInput.value = node && node.vendor ? String(node.vendor) : "hygon";
    ui.nodeArchInput.value = node && node.arch ? String(node.arch) : "x86_64";
    ui.nodeHostnameInput.value = node && node.hostname ? String(node.hostname) : "";
    const ports = node && node.capabilities && Array.isArray(node.capabilities.listening_ports) ? node.capabilities.listening_ports : [];
    ui.nodeListenPortsInput.value = ports.join(",");
    ui.nodeAutoSelect.checked = true;
    if (ui.nodeDeployToggle) ui.nodeDeployToggle.checked = Boolean(node);
    if (ui.nodeSshPort) ui.nodeSshPort.value = "22";
    if (ui.nodeRemoteDir) ui.nodeRemoteDir.value = "/tmp/inferbench-deploy";
    if (ui.nodeControlUrl) {
      const origin = (window.location && window.location.origin && /^https?:\/\//i.test(window.location.origin))
        ? window.location.origin
        : "";
      ui.nodeControlUrl.value = origin;
    }
    addNodeArchTouched = Boolean(node);
    hideAddNodeError();
    setAddNodeProgress("");
    setAddNodeLog("");
    if (ui.sshTestStatus) setFeedback(ui.sshTestStatus, "", null);
    ui.btnAddNodeSubmit.disabled = false;
    ui.btnAddNodeSubmit.removeAttribute("aria-busy");
    ui.btnAddNodeCancel.disabled = false;
    syncSshInstallState();
    ui.addNodeDialog.showModal();
    void loadAgentPackages();
    window.requestAnimationFrame(() => {
      if (node && ui.nodeSshUser) ui.nodeSshUser.focus();
      else ui.nodeIdInput.focus();
    });
  }

  function sleepMs(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
  }

  async function pollDeployJob(deployId) {
    const deadline = Date.now() + 360000;
    while (Date.now() < deadline) {
      const job = await fetchJson("/v1/nodes/deploy-agent/" + encodeURIComponent(deployId));
      const phaseText = DEPLOY_PHASE_LABELS[job.phase] || job.message || "正在执行远程部署…";
      setAddNodeProgress(phaseText + (job.package_name ? "（" + job.package_name + "）" : ""));
      if (job.status === "installed" || job.status === "pushed" || job.status === "failed") {
        return job;
      }
      await sleepMs(800);
    }
    throw new Error("推送或安装超时，请稍后检查目标节点状态。");
  }

  function renderPushedFeedback(nodeId, hostIp, agentPort, job) {
    if (!ui.nodeActionStatus) return;
    ui.nodeActionStatus.classList.remove("is-error");
    ui.nodeActionStatus.classList.add("is-ok");
    const cmd = job.manual_install_command || "";
    const baseText = "已添加节点 " + nodeId + "（" + hostIp + ":" + agentPort + "），安装包已推送至 " + (job.remote_path || "/tmp/inferbench-deploy") + "。";
    if (!cmd) {
      ui.nodeActionStatus.textContent = baseText;
      return;
    }
    ui.nodeActionStatus.innerHTML =
      esc(baseText) +
      '<div class="deploy-cmd-box"><span>非 root 用户请在目标节点执行：</span><code>' + esc(cmd) + '</code>' +
      '<button class="btn btn--ghost btn--small" type="button" id="btn-copy-install-cmd">复制命令</button></div>';
    const copyBtn = $("btn-copy-install-cmd");
    if (copyBtn && navigator.clipboard) {
      copyBtn.addEventListener("click", () => {
        void navigator.clipboard.writeText(cmd).then(() => {
          showToast("已复制安装命令到剪贴板。", "ok");
        });
      });
    }
  }

  async function handleAddNodeSubmit(ev) {
    ev.preventDefault();
    if (addNodeBusy || pkgUploadBusy) return;
    hideAddNodeError();
    setAddNodeProgress("");
    setAddNodeLog("");

    const nodeId = ui.nodeIdInput.value.trim();
    const hostIp = ui.nodeIpInput.value.trim();
    const hostname = ui.nodeHostnameInput.value.trim();
    const vendor = ui.nodeVendorInput.value.trim() || "hygon";
    const arch = ui.nodeArchInput.value.trim() || "x86_64";
    const agentPort = Number(ui.nodePortInput.value);
    const cardCount = Number(ui.nodeCardsInput.value);
    const autoSelect = Boolean(ui.nodeAutoSelect.checked);
    const deployEnabled = Boolean(ui.nodeDeployToggle && ui.nodeDeployToggle.checked);

    if (!nodeId || /\s/.test(nodeId)) {
      showAddNodeError("请填写有效的节点 ID（不可包含空格），例如 HG-234 或 NODE-8。");
      ui.nodeIdInput.focus();
      return;
    }
    if (!hostIp || /\s/.test(hostIp) || /^https?:\/\//i.test(hostIp)) {
      showAddNodeError("请填写节点的 IP 或主机名（不含协议前缀与端口），例如 10.10.20.234。");
      ui.nodeIpInput.focus();
      return;
    }
    if (!Number.isInteger(agentPort) || agentPort < 1 || agentPort > 65535) {
      showAddNodeError("Agent 端口必须是 1–65535 之间的整数。");
      ui.nodePortInput.focus();
      return;
    }
    if (!Number.isInteger(cardCount) || cardCount < 0 || cardCount > 256) {
      showAddNodeError("卡数必须是 0–256 之间的整数。");
      ui.nodeCardsInput.focus();
      return;
    }
    const parsedPorts = parseListeningPorts(ui.nodeListenPortsInput.value);
    if (parsedPorts.error) {
      showAddNodeError(parsedPorts.error);
      ui.nodeListenPortsInput.focus();
      return;
    }

    const basePayload = {
      node_id: nodeId,
      host_ip: hostIp,
      hostname: hostname || nodeId,
      agent_port: agentPort,
      vendor,
      arch,
      card_count: cardCount
    };
    if (parsedPorts.ports.length) {
      basePayload.capabilities = {
        arch,
        vendor,
        card_count: cardCount,
        listening_ports: parsedPorts.ports
      };
    }

    let deployPayload = null;
    if (deployEnabled) {
      const sshUser = ui.nodeSshUser.value.trim();
      const sshPassword = ui.nodeSshPassword.value;
      const sshPort = Number(ui.nodeSshPort.value);
      const controlUrl = ui.nodeControlUrl.value.trim();
      const remoteDir = ui.nodeRemoteDir.value.trim() || "/tmp/inferbench-deploy";
      const packagePath = ui.nodePackageSelect ? ui.nodePackageSelect.value.trim() : "";
      const autoInstall = sshUser === "root" && Boolean(ui.nodeAutoInstall && ui.nodeAutoInstall.checked);

      if (!sshUser || /\s/.test(sshUser)) {
        showAddNodeError("请填写 SSH 用户名（例如 root 或运维账号）。");
        ui.nodeSshUser.focus();
        return;
      }
      if (!sshPassword) {
        showAddNodeError("请填写 SSH 密码（仅用于本次推送/安装，不会落盘保存）。");
        ui.nodeSshPassword.focus();
        return;
      }
      if (!Number.isInteger(sshPort) || sshPort < 1 || sshPort > 65535) {
        showAddNodeError("SSH 端口必须是 1–65535 之间的整数。");
        ui.nodeSshPort.focus();
        return;
      }
      if (!controlUrl || !/^https?:\/\//i.test(controlUrl)) {
        showAddNodeError("请填写目标节点可访问的控制面回调地址（需以 http 或 https 协议开头）。");
        ui.nodeControlUrl.focus();
        return;
      }
      deployPayload = Object.assign({}, basePayload, {
        ssh_host: hostIp,
        ssh_port: sshPort,
        ssh_user: sshUser,
        ssh_password: sshPassword,
        auto_install: autoInstall,
        control_url: controlUrl,
        package_path: packagePath || null,
        remote_dir: remoteDir
      });
    }

    addNodeBusy = true;
    ui.btnAddNodeSubmit.disabled = true;
    ui.btnAddNodeCancel.disabled = true;
    ui.btnAddNodeSubmit.setAttribute("aria-busy", "true");
    ui.btnAddNodeSubmit.textContent = deployEnabled ? "推送中…" : "注册中…";

    try {
      if (!deployEnabled) {
        const created = await fetchJson("/v1/nodes/register", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Actor": "human" },
          body: JSON.stringify(basePayload)
        });
        const registeredId = (created && created.node_id) ? String(created.node_id) : nodeId;
        ui.addNodeDialog.close();
        setFeedback(ui.nodeActionStatus, "已添加目标节点 " + registeredId + "（" + hostIp + ":" + agentPort + "）。", "ok");
        showToast("已添加目标节点：" + registeredId, "ok");
        await refreshAll();
        if (autoSelect) selectNode(registeredId);
        return;
      }

      setAddNodeProgress("正在提交 SSH 推送任务…");
      const started = await fetchJson("/v1/nodes/deploy-agent", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Actor": "human" },
        body: JSON.stringify(deployPayload)
      });
      if (!started || !started.deploy_id) throw new Error("控制面未返回部署任务标识。");
      const finalJob = await pollDeployJob(started.deploy_id);
      if (finalJob.status === "failed") {
        const detail = finalJob.error || finalJob.message || "推送或安装失败。";
        showAddNodeError(detail);
        if (finalJob.output_tail) setAddNodeLog(finalJob.output_tail);
        showToast("推送/安装失败：" + shortError(detail), "error");
        return;
      }

      ui.addNodeDialog.close();
      if (finalJob.status === "installed") {
        const tone = finalJob.agent_verified ? "ok" : "";
        setFeedback(ui.nodeActionStatus, finalJob.message || ("已通过 root 完成 " + nodeId + " 的 Agent 安装并注册。"), tone);
        showToast(
          finalJob.agent_verified
            ? ("节点 " + nodeId + " 已安装并验证在线，可直接发起实验。")
            : ("节点 " + nodeId + " 已执行安装，等待 Agent 端口响应。"),
          "ok"
        );
      } else {
        renderPushedFeedback(nodeId, hostIp, agentPort, finalJob);
        showToast("安装包已推送至 " + nodeId + "，请使用 sudo 执行安装命令。", "ok");
      }
      await refreshAll();
      if (autoSelect) selectNode(nodeId);
    } catch (err) {
      const message = friendlyError(err);
      showAddNodeError((deployEnabled ? "推送/安装失败：" : "添加节点失败：") + message);
      showToast((deployEnabled ? "推送/安装失败：" : "添加节点失败：") + message, "error");
    } finally {
      addNodeBusy = false;
      setAddNodeProgress("");
      if (ui.nodeSshPassword) ui.nodeSshPassword.value = "";
      ui.btnAddNodeSubmit.disabled = false;
      ui.btnAddNodeCancel.disabled = false;
      ui.btnAddNodeSubmit.removeAttribute("aria-busy");
      syncSshInstallState();
    }
  }

  async function handleProbeModelsClick() {
    if (modelProbeBusy) return;
    const nodeId = (ui.qpNode && ui.qpNode.value) || state.selectedNode || "";
    if (!nodeId) {
      showToast("请先选择一个在线目标节点，再探测模型与端点。", "error");
      return;
    }
    modelProbeBusy = true;
    if (ui.btnProbeModels) {
      ui.btnProbeModels.disabled = true;
      ui.btnProbeModels.textContent = "探测中…";
    }
    try {
      const res = await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId) + "/models");
      const endpoints = Array.isArray(res && res.endpoints) ? res.endpoints : [];
      const discoveredUrls = [];
      const discoveredModels = [];
      for (const ep of endpoints) {
        if (ep && ep.base_url) discoveredUrls.push(String(ep.base_url));
        const mods = Array.isArray(ep && ep.models) ? ep.models : [];
        for (const m of mods) {
          const mid = typeof m === "string" ? m : (m && (m.id || m.model || m.name));
          if (mid && !discoveredModels.includes(String(mid))) discoveredModels.push(String(mid));
        }
      }
      if (Array.isArray(res && res.models)) {
        for (const m of res.models) {
          const mid = typeof m === "string" ? m : (m && (m.id || m.model || m.name));
          if (mid && !discoveredModels.includes(String(mid))) discoveredModels.push(String(mid));
        }
      }
      if (discoveredModels.length && ui.qpModel) ui.qpModel.value = discoveredModels[0];
      if (discoveredUrls.length && ui.qpTarget) ui.qpTarget.value = discoveredUrls.join(", ");
      if (discoveredModels.length || discoveredUrls.length) {
        const msg = "已从 " + nodeId + " 探测到 " + (discoveredModels[0] || "推理端点") +
          (discoveredUrls.length ? "（" + discoveredUrls.join(", ") + "）" : "");
        setFeedback(ui.composeStatus, msg, "ok");
        showToast(msg, "ok");
      } else {
        const msg = "节点 " + nodeId + " 暂未探测到运行中的推理服务模型。";
        setFeedback(ui.composeStatus, msg, null);
        showToast(msg, "error");
      }
    } catch (err) {
      const msg = "探测模型失败：" + friendlyError(err);
      setFeedback(ui.composeStatus, msg, "error");
      showToast(msg, "error");
    } finally {
      modelProbeBusy = false;
      if (ui.btnProbeModels) {
        ui.btnProbeModels.disabled = false;
        ui.btnProbeModels.textContent = "探测模型与端点";
      }
    }
  }

  function openDeleteNodeDialog(nodeId) {
    if (!nodeId || deleteNodeBusy || !ui.nodeDeleteDialog) return;
    const node = state.nodes.find((item) => String(item.node_id) === String(nodeId)) || { node_id: nodeId };
    const st = String(node.status || "unknown").toLowerCase();
    const endpoint = (node.host_ip || "—") + (node.agent_port !== undefined && node.agent_port !== null ? ":" + node.agent_port : "");
    const spec = vendorLabel(node.vendor) + " · " + (node.arch || "—") + (node.card_count !== undefined && node.card_count !== null ? " · " + node.card_count + " 卡" : "");
    pendingDeleteNodeId = String(nodeId);
    ui.nodeDeleteTitle.textContent = "确认移除节点 " + nodeId + "？";
    ui.nodeDeleteFacts.innerHTML =
      '<dt>节点 ID</dt><dd>' + esc(nodeId) + '</dd>' +
      '<dt>当前状态</dt><dd>' + esc(NODE_LABELS[st] || st) + '</dd>' +
      '<dt>地址</dt><dd>' + esc(endpoint) + '</dd>' +
      '<dt>规格</dt><dd>' + esc(spec) + '</dd>';
    ui.nodeDeleteError.hidden = true;
    ui.nodeDeleteError.textContent = "";
    ui.btnNodeDeleteSubmit.disabled = false;
    ui.btnNodeDeleteSubmit.removeAttribute("aria-busy");
    ui.btnNodeDeleteSubmit.textContent = "确认移除";
    ui.btnNodeDeleteCancel.disabled = false;
    ui.nodeDeleteDialog.showModal();
    ui.btnNodeDeleteCancel.focus();
  }

  async function confirmDeleteNode() {
    if (!pendingDeleteNodeId || deleteNodeBusy) return;
    const nodeId = pendingDeleteNodeId;
    deleteNodeBusy = true;
    ui.btnNodeDeleteSubmit.disabled = true;
    ui.btnNodeDeleteCancel.disabled = true;
    ui.btnNodeDeleteSubmit.setAttribute("aria-busy", "true");
    ui.btnNodeDeleteSubmit.textContent = "正在移除…";
    ui.nodeDeleteError.hidden = true;
    try {
      await fetchJson("/v1/nodes/" + encodeURIComponent(nodeId), {
        method: "DELETE",
        headers: { "X-Actor": "human" }
      });
      if (state.selectedNode === nodeId) state.selectedNode = "";
      ui.nodeDeleteDialog.close();
      setFeedback(ui.nodeActionStatus, "已移除节点 " + nodeId + "。", "ok");
      showToast("已移除节点：" + nodeId, "ok");
      await refreshAll();
    } catch (err) {
      const msg = "移除节点失败：" + friendlyError(err);
      ui.nodeDeleteError.textContent = msg;
      ui.nodeDeleteError.hidden = false;
      showToast(msg, "error");
    } finally {
      deleteNodeBusy = false;
      ui.btnNodeDeleteSubmit.disabled = false;
      ui.btnNodeDeleteCancel.disabled = false;
      ui.btnNodeDeleteSubmit.removeAttribute("aria-busy");
      ui.btnNodeDeleteSubmit.textContent = "确认移除";
    }
  }

  function wireAddNodeEvents() {
    initAddNodeUi();
    ui.btnOpenAddNode.addEventListener("click", () => { openAddNodeDialog(null); });
    ui.btnComposeAddNode.addEventListener("click", () => { openAddNodeDialog(null); });
    if (ui.btnProbeModels) ui.btnProbeModels.addEventListener("click", () => { void handleProbeModelsClick(); });
    ui.nodesTbody.addEventListener("click", (ev) => {
      const deployBtn = ev.target && ev.target.closest ? ev.target.closest("[data-deploy-node]") : null;
      if (deployBtn) {
        const nid = deployBtn.getAttribute("data-deploy-node");
        const found = state.nodes.find((item) => String(item.node_id) === String(nid));
        openAddNodeDialog(found || null);
        return;
      }
      const delBtn = ev.target && ev.target.closest ? ev.target.closest("[data-delete-node]") : null;
      if (delBtn) {
        openDeleteNodeDialog(delBtn.getAttribute("data-delete-node"));
      }
    });
    ui.nodeVendorInput.addEventListener("change", () => {
      if (!addNodeArchTouched) {
        ui.nodeArchInput.value = ui.nodeVendorInput.value === "ascend" ? "aarch64" : "x86_64";
        renderAgentPackageOptions(ui.nodeArchInput.value);
      }
    });
    ui.nodeArchInput.addEventListener("change", () => {
      addNodeArchTouched = true;
      renderAgentPackageOptions(ui.nodeArchInput.value);
    });
    if (ui.btnUploadAgentPkg && ui.nodePackageFile) {
      ui.btnUploadAgentPkg.addEventListener("click", () => {
        if (!pkgUploadBusy && !addNodeBusy) ui.nodePackageFile.click();
      });
      ui.nodePackageFile.addEventListener("change", () => {
        const file = ui.nodePackageFile.files && ui.nodePackageFile.files[0];
        if (file) void handleAgentPackageUpload(file);
      });
    }
    if (ui.btnTestSsh) ui.btnTestSsh.addEventListener("click", () => { void handleTestSshClick(); });
    if (ui.nodeDeployToggle) ui.nodeDeployToggle.addEventListener("change", syncSshInstallState);
    if (ui.nodeSshUser) ui.nodeSshUser.addEventListener("input", syncSshInstallState);
    if (ui.nodeAutoInstall) ui.nodeAutoInstall.addEventListener("change", syncSshInstallState);
    ui.addNodeForm.addEventListener("submit", (ev) => { void handleAddNodeSubmit(ev); });
    ui.addNodeForm.addEventListener("input", () => { if (!ui.addNodeError.hidden) hideAddNodeError(); });
    ui.btnAddNodeCancel.addEventListener("click", () => { if (!addNodeBusy && !pkgUploadBusy) ui.addNodeDialog.close(); });
    if (ui.btnAddNodeX) {
      ui.btnAddNodeX.addEventListener("click", () => { if (!addNodeBusy && !pkgUploadBusy) ui.addNodeDialog.close(); });
    }
    ui.addNodeDialog.addEventListener("cancel", (ev) => { if (addNodeBusy || pkgUploadBusy) ev.preventDefault(); });
    ui.addNodeDialog.addEventListener("click", (ev) => {
      if (!addNodeBusy && !pkgUploadBusy && isBackdropClick(ui.addNodeDialog, ev)) ui.addNodeDialog.close();
    });
    if (ui.btnNodeDeleteCancel) {
      ui.btnNodeDeleteCancel.addEventListener("click", () => { if (!deleteNodeBusy) ui.nodeDeleteDialog.close(); });
    }
    if (ui.btnNodeDeleteSubmit) {
      ui.btnNodeDeleteSubmit.addEventListener("click", () => { void confirmDeleteNode(); });
    }
    if (ui.nodeDeleteDialog) {
      ui.nodeDeleteDialog.addEventListener("cancel", (ev) => { if (deleteNodeBusy) ev.preventDefault(); });
      ui.nodeDeleteDialog.addEventListener("click", (ev) => {
        if (!deleteNodeBusy && isBackdropClick(ui.nodeDeleteDialog, ev)) ui.nodeDeleteDialog.close();
      });
      ui.nodeDeleteDialog.addEventListener("close", () => {
        if (deleteNodeBusy) return;
        pendingDeleteNodeId = "";
        ui.nodeDeleteError.hidden = true;
        ui.nodeDeleteError.textContent = "";
      });
    }
    ui.addNodeDialog.addEventListener("close", () => {
      if (addNodeBusy) return;
      hideAddNodeError();
      setAddNodeProgress("");
      setAddNodeLog("");
      if (ui.sshTestStatus) setFeedback(ui.sshTestStatus, "", null);
      if (ui.nodeSshPassword) ui.nodeSshPassword.value = "";
      addNodeArchTouched = false;
    });
  }
