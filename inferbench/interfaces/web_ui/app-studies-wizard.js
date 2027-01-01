"use strict";
// 3-tab Study creation wizard, live atom/recipe catalog, aggregate picker & YAML/JSON subset parser.

(function (globalScope) {
  const STUDY_PRESETS = {
    ab: ["标准 A/B 推理参数对比", "two_arm_ab", ["baseline_smoke", "decode_steady_state"], [["A0", "control", "当前线上基线"], ["B0", "challenger", "候选调优参数"]]],
    matrix: ["多臂矩阵吞吐调优", "multi_arm_matrix", ["baseline_smoke", "concurrency_sweep"], [["A0", "control", "基线配置"], ["B0", "challenger", "候选方案 1"], ["B1", "challenger", "候选方案 2"]]],
    ofat: ["OFAT 单因子正交消融", "ofat_orthogonal", ["baseline_smoke", "ttft_cold_warm_matrix"], [["A0", "control", "基线母体"], ["B0", "challenger", "单因子变更 1"], ["B1", "challenger", "单因子变更 2"]]],
    tournament: ["多轨锦标赛与 Finals 复核", "multi_track_tournament", ["baseline_smoke", "decode_steady_state"], [["A0", "control", "探索轨 1 基线"], ["B0", "challenger", "探索轨 2 候选"]]],
  };
  const MODE_HINTS = {
    two_arm_ab: "双臂 A/B 需恰好 2 个方案臂（1 基线 + 1 挑战）",
    multi_arm_matrix: "多臂矩阵需 ≥ 3 个方案臂，横向选优",
    ofat_orthogonal: "单因子消融建议 ≥ 3 臂，每臂相对母体仅改 1 项参数",
    multi_track_tournament: "多轨锦标赛需至少分属 2 条探索轨，汇总决赛复测",
  };
  const VERDICT_ZH = { PASS: "通过", WARN: "告警", FAIL: "失败", ABORTED: "已中止", COMPLETED: "已完成" };
  const ALIGN_ZH = { same_host_serial: "同节点串行", matched_node_parallel: "同构节点并行", parallel_explore_serial_finals: "并行探索+串行决赛" };
  const SWITCH_ZH = { manual_gate: "切臂人工核验", managed_k8s: "K8s 托管切臂", managed_ssh: "SSH 托管切臂" };
  const LINKED_PAIR = new Set(["max_running_requests", "cuda_graph_max_bs"]);

  function _byId(id) { return typeof $ === "function" ? $(id) : (typeof document !== "undefined" ? document.getElementById(id) : null); }

  function studyEsc(value) {
    if (typeof esc === "function") return esc(value);
    return String(value == null ? "" : value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function studyParseScalar(raw) {
    const v = String(raw).trim();
    if (!v || v === "null" || v === "~") return null;
    if (v === "true") return true;
    if (v === "false") return false;
    if (/^[-+]?\d+(\.\d+)?$/.test(v)) return Number(v);
    if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) return v.slice(1, -1);
    if (v.startsWith("{") || v.startsWith("[")) {
      try { return JSON.parse(v); } catch (_) {
        if (v.startsWith("[") && v.endsWith("]")) return v.slice(1, -1).split(",").map((x) => x.trim()).filter(Boolean).map(studyParseScalar);
        if (v.startsWith("{") && v.endsWith("}")) {
          const obj = {};
          v.slice(1, -1).split(",").map((x) => x.trim()).filter(Boolean).forEach((pair) => {
            const i = pair.indexOf(":");
            if (i > 0) obj[pair.slice(0, i).trim()] = studyParseScalar(pair.slice(i + 1));
          });
          return obj;
        }
      }
    }
    return v;
  }

  function studyParseYamlSubset(text) {
    const trimmed = String(text || "").trim();
    if (!trimmed) throw new Error("Study 方案内容为空");
    if (trimmed.startsWith("{")) return JSON.parse(trimmed);
    const lines = trimmed.split(/\r?\n/).map((l) => l.replace(/#.*$/, "")).filter((l) => l.trim());
    if (!lines.length) throw new Error("Study 方案内容为空");
    const parseBlock = (idx, indent) => {
      if (lines[idx].search(/\S/) === indent && lines[idx].trim().startsWith("- ")) {
        const arr = [];
        while (idx < lines.length && lines[idx].search(/\S/) === indent && lines[idx].trim().startsWith("- ")) {
          const rest = lines[idx].trim().slice(2).trim();
          idx += 1;
          if (!rest) { const c = parseBlock(idx, lines[idx] ? lines[idx].search(/\S/) : indent + 2); arr.push(c.value); idx = c.next; continue; }
          const colon = rest.indexOf(":");
          if (colon > 0 && !rest.startsWith("{") && !rest.startsWith("[")) {
            const item = {}, k = rest.slice(0, colon).trim(), v = rest.slice(colon + 1).trim();
            if (v) item[k] = studyParseScalar(v);
            else if (idx < lines.length && lines[idx].search(/\S/) > indent) { const c = parseBlock(idx, lines[idx].search(/\S/)); item[k] = c.value; idx = c.next; }
            else item[k] = {};
            while (idx < lines.length && lines[idx].search(/\S/) > indent) {
              const ci = lines[idx].search(/\S/), t = lines[idx].trim(), c = t.indexOf(":");
              if (c < 0) break;
              const ck = t.slice(0, c).trim(), cv = t.slice(c + 1).trim();
              idx += 1;
              if (cv) item[ck] = studyParseScalar(cv);
              else if (idx < lines.length && lines[idx].search(/\S/) > ci) { const ch = parseBlock(idx, lines[idx].search(/\S/)); item[ck] = ch.value; idx = ch.next; }
              else item[ck] = {};
            }
            arr.push(item);
          } else arr.push(studyParseScalar(rest));
        }
        return { value: arr, next: idx };
      }
      const obj = {};
      while (idx < lines.length && lines[idx].search(/\S/) >= indent) {
        const ind = lines[idx].search(/\S/), t = lines[idx].trim(), c = t.indexOf(":");
        if (c < 0) throw new Error("YAML 语法错误: " + t);
        const k = t.slice(0, c).trim(), v = t.slice(c + 1).trim();
        idx += 1;
        if (v) obj[k] = studyParseScalar(v);
        else if (idx < lines.length && lines[idx].search(/\S/) > ind) { const ch = parseBlock(idx, lines[idx].search(/\S/)); obj[k] = ch.value; idx = ch.next; }
        else obj[k] = {};
      }
      return { value: obj, next: idx };
    };
    return parseBlock(0, lines[0].search(/\S/)).value;
  }

  function parseCliParamsText(raw) {
    const text = String(raw || "").trim();
    if (!text) return {};
    if (text.startsWith("{")) {
      try { const obj = JSON.parse(text); return (obj && typeof obj === "object" && !Array.isArray(obj)) ? obj : {}; } catch (_) { return {}; }
    }
    const out = {};
    text.split(/[,;\n]+/).map((p) => p.trim()).filter(Boolean).forEach((pair) => {
      const eq = pair.indexOf("=");
      if (eq > 0) out[pair.slice(0, eq).trim()] = studyParseScalar(pair.slice(eq + 1).trim());
    });
    return out;
  }

  function _armParamSig(arm) {
    const entries = Object.entries(parseCliParamsText(arm && arm.cli_params_text)).sort(([a], [b]) => a.localeCompare(b));
    return JSON.stringify(entries);
  }

  function _findSameServiceConflicts(wizardArms, defaultSvc) {
    const groups = {}, dupIdx = new Set(), shared = [];
    (wizardArms || []).forEach((a, idx) => {
      const sid = String(a.service_id || defaultSvc || "").trim();
      if (!sid) return;
      (groups[sid] = groups[sid] || []).push({ arm: a, idx, sig: _armParamSig(a) });
    });
    Object.entries(groups).forEach(([sid, rows]) => {
      if (rows.length < 2) return;
      shared.push([sid, rows.length]);
      const seen = {};
      rows.forEach((r) => {
        if (seen[r.sig] != null) { dupIdx.add(seen[r.sig]); dupIdx.add(r.idx); }
        else seen[r.sig] = r.idx;
      });
    });
    return { shared, dupIdx };
  }

  function _ofatDiffInfo(arm, arms) {
    if (!arm || arm.role === "control") return ["基线母体", "is-base"];
    const ctrl = (arms || []).find((x) => x.role === "control") || (arms || [])[0];
    const parent = (arms || []).find((x) => x.label === arm.parent_label) || ctrl;
    if (!parent || parent === arm) return ["待选母体", "is-warn"];
    const mine = parseCliParamsText(arm.cli_params_text), theirs = parseCliParamsText(parent.cli_params_text);
    const changed = Array.from(new Set([...Object.keys(mine), ...Object.keys(theirs)])).filter((k) => JSON.stringify(mine[k]) !== JSON.stringify(theirs[k]));
    if (!changed.length) return ["待填差异", "is-warn"];
    if (changed.length === 1 || changed.every((k) => LINKED_PAIR.has(k))) return ["单变量 ✓", "is-ok"];
    return ["改 " + changed.length + " 项 · 混杂", "is-warn"];
  }

  function buildServiceOptions(services, emptyLabel) {
    if (typeof buildServiceSelectOptionsHtml === "function") return buildServiceSelectOptionsHtml(services, emptyLabel || "跟随默认服务");
    if (typeof studyServiceOptionFallbackHtml === "function") return studyServiceOptionFallbackHtml(services, emptyLabel || "跟随默认服务");
    return '<option value="">' + studyEsc(emptyLabel || "跟随默认服务") + '</option>' + (services || []).map((s) => '<option value="' + studyEsc(s.service_id || s.id) + '">' + studyEsc(s.display_name || s.name || s.service_id) + '</option>').join("");
  }

  function _setModeCardsVisual(mode) {
    document.querySelectorAll("#sc-presets [data-mode-val]").forEach((btn) => {
      const on = btn.dataset.modeVal === mode;
      btn.classList.toggle("is-active", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    const hint = _byId("sc-arms-mode-hint");
    if (hint) hint.textContent = MODE_HINTS[mode] || "";
  }

  function syncModeUi(mode, studyUi, opts) {
    const o = opts || {};
    const m = String(mode || "two_arm_ab");
    if (_byId("sc-mode")) _byId("sc-mode").value = m;
    _setModeCardsVisual(m);
    const arms = studyUi.wizardArms || (studyUi.wizardArms = []);
    if (m === "two_arm_ab") {
      while (arms.length > 2) {
        const tail = arms[arms.length - 1];
        const clean = !String(tail.cli_params_text || "").trim() && !String(tail.notes || "").trim();
        if (clean || o.forceTrim) arms.pop();
        else break;
      }
      while (arms.length < 2) arms.push({ label: arms.length === 0 ? "A0" : "B0", role: arms.length === 0 ? "control" : "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "", track_group: "1" });
    } else if (m === "multi_arm_matrix" || m === "ofat_orthogonal") {
      if (arms.length < 3) arms.push({ label: "B" + Math.max(1, arms.length - 1), role: "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "", track_group: "1" });
    } else if (m === "multi_track_tournament") {
      arms.forEach((a, i) => { if (!a.track_group) a.track_group = i % 2 === 0 ? "1" : "2"; });
    }
    studyUi.wizardDirtySource = "form";
    if (typeof o.renderArms === "function") o.renderArms();
    if (o.toastHint && _byId("sc-arms-mode-hint")) _byId("sc-arms-mode-hint").textContent = o.toastHint;
    updateCreateSummary(studyUi);
  }

  function renderWizardArmsHtml(wizardArms, services, mode, defaultSvc) {
    const m = String(mode || "");
    const isOfat = m === "ofat_orthogonal", isMt = m === "multi_track_tournament";
    const defSvc = defaultSvc != null ? defaultSvc : ((_byId("sc-service") && _byId("sc-service").value) || "");
    const { dupIdx } = _findSameServiceConflicts(wizardArms, defSvc);
    const labels = (wizardArms || []).map((a) => String(a.label || "").trim()).filter(Boolean);
    const modCls = isOfat ? " study-arm-edit-row--ofat" : (isMt ? " study-arm-edit-row--mt" : "");
    const hdr = '<div class="study-arm-edit-hdr' + modCls + '">' +
      '<span>臂标签</span><span>角色</span><span>目标服务</span>' +
      (isOfat ? '<span>对照母体</span>' : (isMt ? '<span>所属探索轨</span>' : '')) +
      '<span>参数差异 (k=v, 逗号分隔)</span><span>变更说明</span><span></span></div>';
    const rows = (wizardArms || []).map((arm, idx) => {
      const svcVal = String(arm.service_id || "");
      const svcOpts = buildServiceOptions(services || [], "跟随默认服务").replace(
        'value="' + studyEsc(svcVal) + '"',
        'value="' + studyEsc(svcVal) + '" selected'
      );
      const isDup = dupIdx.has(idx);
      const extraCol = isOfat
        ? ('<select data-arm-field="parent_label" aria-label="对照母体"><option value="">自动基线</option>' +
            labels.filter((l) => l !== arm.label).map((l) => '<option value="' + studyEsc(l) + '"' + (arm.parent_label === l ? " selected" : "") + '>' + studyEsc(l) + '</option>').join("") + '</select>')
        : (isMt
            ? ('<select data-arm-field="track_group" aria-label="所属探索轨"><option value="1"' + (String(arm.track_group || "1") === "1" ? " selected" : "") + '>探索轨 1</option><option value="2"' + (String(arm.track_group) === "2" ? " selected" : "") + '>探索轨 2</option></select>')
            : "");
      let micro = "";
      if (isDup) micro = '<span class="study-arm-micro is-warn">需与同服务他臂参数区分</span>';
      else if (isOfat) { const [txt, tone] = _ofatDiffInfo(arm, wizardArms); micro = '<span class="study-ofat-pill ' + tone + '">' + studyEsc(txt) + '</span>'; }
      else if (arm.role === "control") micro = '<span class="study-ofat-pill is-base">基线锚点</span>';
      else if (arm.role === "quality_anchor") micro = '<span class="study-ofat-pill is-ok">锚点 ✓</span>';
      else if (String(arm.cli_params_text || "").trim()) micro = '<span class="study-ofat-pill is-ok">已区分 ✓</span>';
      const ph = arm.role === "control" ? "如 mode=base" : "如 chunked_prefill=true";
      const notePh = arm.role === "control" ? "如：当前线上基线" : "如：开启前缀缓存";
      const rawCli = String(arm.cli_params_text || "");
      const useTextarea = rawCli.length > 28 || rawCli.indexOf(",") >= 0 || rawCli.indexOf("\n") >= 0;
      const paramCtrl = useTextarea
        ? ('<textarea rows="2" class="study-arm-param-ta" data-arm-field="cli_params_text" placeholder="' + ph + '" aria-label="参数差异">' + studyEsc(rawCli) + '</textarea>')
        : ('<input type="text" data-arm-field="cli_params_text" value="' + studyEsc(rawCli) + '" placeholder="' + ph + '" aria-label="参数差异" />');
      return '<div class="study-arm-edit-row' + modCls + (isDup ? " is-dup-param" : "") + '" data-arm-idx="' + idx + '" data-role="' + studyEsc(arm.role || "challenger") + '">' +
        '<input type="text" data-arm-field="label" value="' + studyEsc(arm.label) + '" placeholder="A0" aria-label="臂标签" />' +
        '<select data-arm-field="role" aria-label="臂角色">' +
          '<option value="control"' + (arm.role === "control" ? " selected" : "") + '>基线</option>' +
          '<option value="challenger"' + (arm.role === "challenger" ? " selected" : "") + '>挑战</option>' +
          '<option value="quality_anchor"' + (arm.role === "quality_anchor" ? " selected" : "") + '>质量锚点</option>' +
        '</select>' +
        '<select data-arm-field="service_id" aria-label="目标服务">' + svcOpts + '</select>' +
        extraCol +
        '<div class="study-arm-param-cell">' + paramCtrl + micro + '</div>' +
        '<input type="text" data-arm-field="notes" value="' + studyEsc(arm.notes || "") + '" placeholder="' + notePh + '" aria-label="变更说明" />' +
        '<div class="study-arm-ops"><button class="btn btn--ghost btn--small" type="button" data-dup-arm="' + idx + '" title="复制臂" aria-label="复制臂">⧉</button>' +
        '<button class="btn btn--ghost btn--small" type="button" data-remove-arm="' + idx + '"' + (wizardArms.length <= 2 ? " disabled" : "") + ' title="删除臂" aria-label="删除臂">×</button></div></div>';
    }).join("");
    return hdr + rows;
  }

  function updateSameServiceBanner(studyUi) {
    const banner = _byId("sc-same-svc-banner");
    const defaultSvc = (_byId("sc-service") && _byId("sc-service").value) || "";
    const { shared, dupIdx } = _findSameServiceConflicts(studyUi.wizardArms || [], defaultSvc);
    if (!studyUi.advTouched) {
      if (_byId("sc-alignment")) _byId("sc-alignment").value = shared.length ? "same_host_serial" : ((studyUi.wizardArms || []).length >= 2 && defaultSvc === "" && (studyUi.wizardArms || []).some((a) => a.service_id) ? "matched_node_parallel" : "same_host_serial");
      if (_byId("sc-switch-mode")) _byId("sc-switch-mode").value = "manual_gate";
      updateAdvSummary();
    }
    if (!banner) return;
    if (!shared.length) { banner.hidden = true; banner.innerHTML = ""; return; }
    const fmtSvc = (sid) => (typeof resolveServiceDisplayName === "function" ? resolveServiceDisplayName(sid, studyUi.services || []) : sid);
    banner.hidden = false;
    const msg = "检测到同服务多臂（" + shared.map(([s, n]) => fmtSvc(s) + " ×" + n).join("、") + "），将自动串行并在切臂处等待核验。";
    const ico = '<svg class="ui-icon ui-icon--xs study-banner-ico" viewBox="0 0 24 24" aria-hidden="true"><use href="#ic-alert"></use></svg>';
    banner.innerHTML = '<div class="study-same-svc-copy">' + ico + '<span>' + studyEsc(msg) + (dupIdx.size ? ' 当前存在参数相同的方案臂，请补充区分参数。' : '') + '</span></div>' +
      (dupIdx.size ? '<button type="button" class="btn btn--secondary btn--small" data-quick-diff-params="1">一键填充参数区分</button>' : '');
  }

  function quickFillSameServiceParams(studyUi) {
    const arms = studyUi.wizardArms || [];
    let optSeq = 0;
    arms.forEach((a) => {
      if (a.role === "control") { if (!String(a.cli_params_text || "").trim()) a.cli_params_text = "mode=base"; }
      else {
        optSeq += 1;
        if (!String(a.cli_params_text || "").trim() || String(a.cli_params_text).trim() === "mode=base") {
          a.cli_params_text = optSeq === 1 ? "mode=opt" : ("mode=opt" + optSeq);
        }
      }
    });
    const { dupIdx } = _findSameServiceConflicts(arms, (_byId("sc-service") && _byId("sc-service").value) || "");
    if (dupIdx.size) arms.forEach((a, i) => { a.cli_params_text = i === 0 ? "mode=base" : ("mode=opt" + (i === 1 ? "" : i)); });
    studyUi.wizardDirtySource = "form";
  }

  function shortZhTitle(raw) {
    if (globalScope.InferBenchStageDisplay && typeof globalScope.InferBenchStageDisplay.cleanTitle === "function") return globalScope.InferBenchStageDisplay.cleanTitle(raw);
    if (typeof cleanCatalogTitle === "function") return cleanCatalogTitle(raw);
    return String(raw || "").replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim() || String(raw || "");
  }
  function _atomLabelById(id, catalog) {
    if (globalScope.InferBenchStageDisplay && typeof globalScope.InferBenchStageDisplay.resolveAtomTitle === "function") {
      const resolved = globalScope.InferBenchStageDisplay.resolveAtomTitle(id, catalog);
      if (resolved && resolved !== String(id)) return resolved;
    } else if (catalog && Array.isArray(catalog.atoms)) {
      const hit = catalog.atoms.find((a) => String(a.atom_id || a.id) === String(id));
      if (hit) return shortZhTitle(hit.title || hit.display_name || hit.name || id);
    }
    const btn = (typeof document !== "undefined" && typeof document.querySelector === "function") ? document.querySelector('#sc-atoms .study-chip[data-atom="' + id + '"]') : null;
    return btn ? btn.textContent.trim() : String(id);
  }
  function _stageLabelForAggregate(stageName, catalog) {
    if (globalScope.InferBenchStageDisplay && typeof globalScope.InferBenchStageDisplay.formatStageLabel === "function") return globalScope.InferBenchStageDisplay.formatStageLabel(stageName, { catalog });
    return _atomLabelById(String(stageName || "").replace(/^\d+_/, ""), catalog);
  }

  function renderSelectedAtomsStrip(catalog, studyUi) {
    const host = _byId("sc-selected-atoms");
    const tuneIds = (studyUi && globalScope.InferBenchStudyTune && typeof globalScope.InferBenchStudyTune.getSelectedAtomIds === "function") ? globalScope.InferBenchStudyTune.getSelectedAtomIds(studyUi) : [];
    const chips = (typeof document !== "undefined" && typeof document.querySelectorAll === "function") ? Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")) : [];
    const ids = tuneIds.length ? tuneIds : chips.map((c) => c.dataset.atom).filter(Boolean);
    const cntEl = _byId("sc-atoms-count");
    if (cntEl) cntEl.textContent = "已选 " + ids.length + " 项";
    if (host) {
      host.innerHTML = ids.length
        ? ids.map((id) => '<span class="study-sel-chip">' + studyEsc(_atomLabelById(id, catalog)) + '<button type="button" data-remove-atom="' + studyEsc(id) + '" aria-label="移除 ' + studyEsc(_atomLabelById(id, catalog)) + '">×</button></span>').join("")
        : '<span class="study-muted">尚未选择评测负载（请至少选 1 项）</span>';
    }
    const keyNow = ids.slice().sort().join(",");
    document.querySelectorAll("#sc-recipes [data-study-recipe]").forEach((btn) => {
      const rKey = String(btn.dataset.recipeAtoms || "").split(",").filter(Boolean).sort().join(",");
      btn.classList.toggle("is-active", Boolean(keyNow && rKey && keyNow === rKey));
    });
  }

  function filterAtomCatalog(query) {
    const q = String(query || "").trim().toLowerCase();
    document.querySelectorAll("#sc-atoms .study-atom-group").forEach((grp) => {
      let visible = 0;
      grp.querySelectorAll(".study-chip").forEach((chip) => {
        const hay = ((chip.textContent || "") + " " + (chip.title || "") + " " + (chip.dataset.atom || "")).toLowerCase();
        const show = !q || hay.includes(q);
        chip.hidden = !show;
        if (show) visible += 1;
      });
      grp.hidden = visible === 0;
    });
  }

  function syncReplicatesUi() {
    const val = String((_byId("sc-replicates") && _byId("sc-replicates").value) || "3");
    document.querySelectorAll("[data-rep-preset]").forEach((b) => {
      b.classList.toggle("is-active", b.dataset.repPreset === val);
    });
  }

  function updateAdvSummary() {
    const el = _byId("sc-adv-summary");
    if (!el) return;
    const al = (_byId("sc-alignment") && _byId("sc-alignment").value) || "same_host_serial";
    const sw = (_byId("sc-switch-mode") && _byId("sc-switch-mode").value) || "manual_gate";
    const cc = _byId("sc-cache-cleanup") ? _byId("sc-cache-cleanup").checked : true;
    const cv = (_byId("sc-cold-verify") && _byId("sc-cold-verify").value) || "auto";
    const cvLbl = cv === "strict" ? " · 冷态严格" : (cv === "lenient" ? " · 冷态宽松" : (cv === "off" ? " · 关冷态门禁" : ""));
    el.textContent = [ALIGN_ZH[al] || al, SWITCH_ZH[sw] || sw, (cc ? "自动清缓存" : "不清缓存") + cvLbl].join(" · ");
  }

  function renderAtomAndRecipeCatalog(catalog, selectedAtoms) {
    const atomHost = _byId("sc-atoms"), recipeHost = _byId("sc-recipes");
    const sel = new Set(selectedAtoms || ["baseline_smoke"]);
    const excluded = new Set(["env_probe", "env_probe_and_liveness"]);
    if (recipeHost && catalog && Array.isArray(catalog.recipes) && catalog.recipes.length) {
      recipeHost.innerHTML = catalog.recipes.map((rc) => {
        const rid = rc.recipe_id || rc.id || "";
        const fullTitle = rc.title || rc.display_name || rc.name || rid;
        const atoms = Array.isArray(rc.atom_ids || rc.atoms)
          ? (rc.atom_ids || rc.atoms).filter((id) => !excluded.has(String(id))).join(",")
          : "";
        const tip = fullTitle + (rc.description ? (" — " + rc.description) : "");
        return '<button type="button" class="study-preset-chip" data-study-recipe="' + studyEsc(rid) + '" data-recipe-atoms="' + studyEsc(atoms) + '" title="' + studyEsc(tip) + '">' + studyEsc(shortZhTitle(fullTitle)) + '</button>';
      }).join("");
    }
    if (atomHost && catalog && Array.isArray(catalog.atoms) && catalog.atoms.length) {
      const catNames = (catalog && catalog.categories && typeof catalog.categories === "object") ? catalog.categories : {};
      const workload = catalog.atoms.filter((a) => !excluded.has(String(a.atom_id || a.id || "")));
      const groups = {};
      workload.forEach((a) => {
        const cat = String(a.category || "benchmark");
        if (!groups[cat]) groups[cat] = [];
        groups[cat].push(a);
      });
      atomHost.innerHTML = Object.entries(groups).map(([cat, items]) =>
        '<div class="study-atom-group"><div class="study-atom-group-title">' + studyEsc(catNames[cat] || cat) + '</div><div class="study-atom-chips">' +
        items.map((a) => {
          const aid = String(a.atom_id || a.id || "");
          const fullTitle = String(a.title || a.display_name || a.name || aid);
          const tip = fullTitle + (a.purpose ? (" — " + a.purpose) : "") + " (" + aid + ")";
          const on = sel.has(aid) ? " is-selected" : "";
          return '<button type="button" class="study-chip' + on + '" data-atom="' + studyEsc(aid) + '" title="' + studyEsc(tip) + '">' + studyEsc(shortZhTitle(fullTitle)) + '</button>';
        }).join("") + '</div></div>'
      ).join("");
    }
    renderSelectedAtomsStrip(catalog);
  }

  function _fmtShortTime(iso) {
    if (!iso) return "";
    const s = String(iso).replace("T", " ");
    return s.length >= 16 ? s.slice(5, 16) : s.slice(0, 10);
  }

  function toggleAggregateRun(studyUi, rid, checked, lblVal, roleVal) {
    const sel = studyUi.aggSelected || (studyUi.aggSelected = {});
    if (!checked) { delete sel[rid]; return; }
    const existing = Object.values(sel);
    const hasCtrl = existing.some((x) => x.role === "control");
    const role = roleVal || (hasCtrl ? "challenger" : "control");
    let label = lblVal;
    if (!label || /^[0-9a-f]{6}$/i.test(label)) {
      const used = new Set(existing.map((x) => x.label));
      if (!hasCtrl && !used.has("A0")) label = "A0";
      else { let k = 0; while (used.has("B" + k)) k += 1; label = "B" + k; }
    }
    sel[rid] = { label, role };
  }

  function renderAggregateRunsHtml(runs, selectedMap, searchText, atomCatalog) {
    const q = String(searchText || "").trim().toLowerCase();
    const list = (runs || []).filter((r) => {
      if (!q) return true;
      const stages = Array.isArray(r.stage_names) ? r.stage_names.map((sn) => `${sn} ${_stageLabelForAggregate(sn, atomCatalog)}`).join(" ") : "";
      return `${r.run_id || ""} ${r.experiment_name || ""} ${r.experiment_id || ""} ${r.model || ""} ${stages}`.toLowerCase().includes(q);
    });
    if (!list.length) return '<p class="study-muted">暂无符合条件的已完成运行记录。</p>';
    const hdr = '<div class="study-agg-hdr"><span></span><span>实验记录、指标摘要与时间</span><span>臂标签</span><span>角色</span><span>结果</span></div>';
    return hdr + list.map((r) => {
      const rid = String(r.run_id || "");
      const picked = selectedMap && selectedMap[rid];
      const lbl = picked ? picked.label : "";
      const role = picked ? picked.role : "challenger";
      const timeStr = _fmtShortTime(r.finished_at);
      const mp = r.metrics_preview || {};
      const metricBits = [];
      if (typeof mp.agg_output_tps === "number") metricBits.push(mp.agg_output_tps.toFixed(1) + " tok/s");
      if (typeof mp.ttft_p95_ms === "number") metricBits.push("TTFT " + mp.ttft_p95_ms.toFixed(1) + "ms");
      if (typeof mp.tpot_p95_ms === "number") metricBits.push("TPOT " + mp.tpot_p95_ms.toFixed(1) + "ms");
      const stageStr = Array.isArray(r.stage_names) && r.stage_names.length
        ? r.stage_names.slice(0, 2).map((sn) => _stageLabelForAggregate(sn, atomCatalog)).join(" / ")
        : "";
      const vRaw = String(r.overall_verdict || "COMPLETED").toUpperCase();
      const vLbl = VERDICT_ZH[vRaw] || vRaw;
      const vTone = vRaw === "PASS" || vRaw === "COMPLETED" ? "ok" : (vRaw === "WARN" ? "warn" : "failed");
      return '<div class="study-agg-row' + (picked ? " is-picked" : "") + '" data-agg-run-id="' + studyEsc(rid) + '" data-role="' + studyEsc(role) + '">' +
        '<input type="checkbox" data-agg-check="' + studyEsc(rid) + '"' + (picked ? " checked" : "") + ' aria-label="选择运行" />' +
        '<div class="study-agg-main"><strong>' + studyEsc(r.experiment_name || r.experiment_id || rid) + '</strong>' +
        '<div class="study-agg-meta"><span translate="no">' + studyEsc(r.model || "—") + '</span>' +
        (timeStr ? (' · <span>' + studyEsc(timeStr) + '</span>') : '') +
        (stageStr ? (' · <span class="study-agg-tag">' + studyEsc(stageStr) + '</span>') : '') + '</div>' +
        (metricBits.length ? ('<div class="study-agg-metrics">' + studyEsc(metricBits.join(" · ")) + '</div>') : ('<div class="study-agg-metrics" translate="no">' + studyEsc(rid) + '</div>')) + '</div>' +
        '<input type="text" data-agg-label="' + studyEsc(rid) + '" value="' + studyEsc(lbl) + '" placeholder="勾选自动编号" aria-label="臂标签" />' +
        '<select data-agg-role="' + studyEsc(rid) + '" aria-label="角色">' +
          '<option value="control"' + (role === "control" ? " selected" : "") + '>基线</option>' +
          '<option value="challenger"' + (role === "challenger" ? " selected" : "") + '>挑战</option>' +
          '<option value="quality_anchor"' + (role === "quality_anchor" ? " selected" : "") + '>质量锚点</option>' +
        '</select>' +
        '<span class="status-pill study-agg-verdict" data-tone="' + vTone + '">' + studyEsc(vLbl) + '</span></div>';
    }).join("");
  }

  function buildYamlTemplate(mode) {
    const m = String(mode || "two_arm_ab");
    if (m === "multi_track_tournament") {
      return "name: 多轨锦标赛示例\ntopology_mode: multi_track_tournament\nhardware_alignment: parallel_explore_serial_finals\nsuite_spec:\n  atoms: [baseline_smoke, decode_steady_state]\n  replicates: 3\ntracks:\n  - name: exploration-1\n    track_kind: exploration\n    waves:\n      - wave_no: 1\n        arms:\n          - label: A0\n            role: control\n            cli_params: {mode: base}\n  - name: exploration-2\n    track_kind: exploration\n    waves:\n      - wave_no: 1\n        arms:\n          - label: B0\n            role: challenger\n            cli_params: {mode: opt}\n  - name: finals\n    track_kind: finals\n    waves:\n      - wave_no: 1\n        arms: []\n";
    }
    const titleMap = { two_arm_ab: "标准 A/B 对比示例", multi_arm_matrix: "多臂矩阵对比示例", ofat_orthogonal: "单因子消融 OFAT 示例" };
    return "name: " + (titleMap[m] || "对照实验示例") + "\ntopology_mode: " + m + "\nhardware_alignment: same_host_serial\ndefault_switch_mode: manual_gate\nsuite_spec:\n  atoms: [baseline_smoke, decode_steady_state]\n  replicates: 3\ntracks:\n  - name: exploration\n    track_kind: exploration\n    waves:\n      - wave_no: 1\n        arms:\n          - label: A0\n            role: control\n            cli_params: {mode: base}\n          - label: B0\n            role: challenger\n            cli_params: {mode: opt}\n" + (m === "two_arm_ab" ? "" : "          - label: B1\n            role: challenger\n            cli_params: {mode: opt2}\n");
  }

  function validateYamlEditorText(text) {
    try {
      const obj = studyParseYamlSubset(text);
      if (!obj || typeof obj !== "object" || Array.isArray(obj)) return { ok: false, message: "顶层必须为对象 / 键值映射" };
      if (!String(obj.name || "").trim()) return { ok: false, message: "缺少必填字段 name" };
      const tracks = Array.isArray(obj.tracks) ? obj.tracks : [];
      const armCount = tracks.reduce((n, t) => n + ((t.waves || []).reduce((m, w) => m + ((w.arms || []).length), 0)), 0);
      return { ok: true, message: "语法通过 · " + tracks.length + " 轨 · " + armCount + " 臂" };
    } catch (err) {
      return { ok: false, message: "语法错误：" + (err && err.message ? err.message : String(err)) };
    }
  }

  function updateCreateSummary(studyUi) {
    const el = _byId("sc-plan-summary");
    if (!el) return;
    if (studyUi.createMode === "aggregate") {
      const picked = Object.values(studyUi.aggSelected || {});
      const ctrls = picked.filter((x) => x.role === "control").length;
      const tone = picked.length < 2 ? "muted" : (ctrls < 1 ? "warn" : "ok");
      el.dataset.tone = tone;
      el.textContent = picked.length < 2
        ? "已选 " + picked.length + " 条 · 至少勾选 2 条已完成运行"
        : (ctrls < 1 ? ("已选 " + picked.length + " 条 · 请至少将 1 条设为「基线」") : ("已选 " + picked.length + " 条（" + ctrls + " 基线 + " + (picked.length - ctrls) + " 挑战）· 可创建"));
      return;
    }
    if (studyUi.createMode === "yaml") {
      el.dataset.tone = "muted";
      el.textContent = "编辑完成后可点「检查语法」或直接「校验并创建」";
      return;
    }
    const arms = studyUi.wizardArms || [];
    const reps = Math.max(1, Math.min(10, Number((_byId("sc-replicates") && _byId("sc-replicates").value) || 3) || 3));
    const tune = globalScope.InferBenchStudyTune;
    const atoms = (tune && typeof tune.getSelectedAtomIds === "function" && tune.getSelectedAtomIds(studyUi).length) ? tune.getSelectedAtomIds(studyUi).length : document.querySelectorAll("#sc-atoms .study-chip.is-selected").length;
    const defSvc = (_byId("sc-service") && _byId("sc-service").value) || "";
    const { shared, dupIdx } = _findSameServiceConflicts(arms, defSvc);
    const ciTxt = reps >= 3 ? "支持 95% CI" : (reps === 2 ? "双轮极差" : "单次点估计");
    const alignVal = (_byId("sc-alignment") && _byId("sc-alignment").value) || "same_host_serial";
    const sched = (shared.length || alignVal === "same_host_serial") ? "同节点串行" : (ALIGN_ZH[alignVal] || "独立服务并行");
    el.dataset.tone = dupIdx.size || atoms === 0 ? "warn" : "ok";
    const warn = dupIdx.size ? " · 同服务臂参数需区分" : (atoms === 0 ? " · 请至少选 1 项负载" : "");
    el.textContent = arms.length + " 臂 × " + reps + " 轮（共 " + (arms.length * reps) + " 次运行） · " + atoms + " 项负载 · " + sched + " · " + ciTxt + warn;
  }

  function validateWizardBeforeSubmit(studyUi) {
    if (studyUi.createMode === "aggregate") {
      const entries = Object.values(studyUi.aggSelected || {});
      if (entries.length < 2) return { ok: false, message: "请至少勾选 2 条已完成的运行记录", focusEl: _byId("sc-agg-search") };
      if (!entries.some((x) => x.role === "control")) return { ok: false, message: "请至少将 1 条历史运行的角色设为「基线」", focusEl: _byId("sc-agg-runs-list") };
      return { ok: true };
    }
    if (studyUi.createMode === "yaml") {
      const res = validateYamlEditorText(_byId("study-yaml") ? _byId("study-yaml").value : "");
      return res.ok ? { ok: true } : { ok: false, message: res.message, focusEl: _byId("study-yaml") };
    }
    const nameEl = _byId("sc-name");
    if (!nameEl || !nameEl.value.trim()) return { ok: false, message: "请填写实验名称", focusEl: nameEl };
    const mode = (_byId("sc-mode") && _byId("sc-mode").value) || "two_arm_ab";
    const arms = (studyUi.wizardArms || []).filter((a) => String(a.label || "").trim());
    const labels = arms.map((a) => a.label.trim());
    if (new Set(labels).size !== labels.length) return { ok: false, message: "方案臂标签存在重复，请修改为唯一名称", focusEl: _byId("sc-arms-list") };
    if (mode === "two_arm_ab" && arms.length !== 2) return { ok: false, message: "双臂 A/B 对照需恰好 2 个方案臂（请切换为多臂矩阵或删除多余臂）", focusEl: _byId("sc-arms-list") };
    if (mode === "multi_arm_matrix" && arms.length < 3) return { ok: false, message: "多臂矩阵模式需至少 3 个方案臂", focusEl: _byId("sc-add-arm") };
    const tune = globalScope.InferBenchStudyTune;
    const atoms = (tune && typeof tune.getSelectedAtomIds === "function" && tune.getSelectedAtomIds(studyUi).length)
      ? tune.getSelectedAtomIds(studyUi).length
      : document.querySelectorAll("#sc-atoms .study-chip.is-selected").length;
    if (!atoms) return { ok: false, message: "请至少选择 1 项评测负载或场景配方", focusEl: _byId("sc-recipes") };
    const { dupIdx } = _findSameServiceConflicts(studyUi.wizardArms || [], (_byId("sc-service") && _byId("sc-service").value) || "");
    if (dupIdx.size) return { ok: false, message: "同服务方案臂的参数完全相同，请补充区分参数或点击「一键填充参数区分」", focusEl: _byId("sc-same-svc-banner") };
    return { ok: true };
  }

  function applyStudyPreset(key, studyUi, renderArms) {
    const pr = STUDY_PRESETS[key]; if (!pr) return;
    const [name, mode, atoms, arms] = pr;
    const nameEl = _byId("sc-name");
    if (nameEl && (!nameEl.value.trim() || Object.values(STUDY_PRESETS).some((x) => x[0] === nameEl.value.trim()))) nameEl.value = name;
    if (_byId("sc-mode")) _byId("sc-mode").value = mode;
    _setModeCardsVisual(mode);
    studyUi.wizardArms = arms.map(([label, role, notes], i) => ({ label, role, notes, service_id: "", cli_params_text: "", parent_label: "", track_group: i % 2 === 0 ? "1" : "2" }));
    studyUi.wizardDirtySource = "form";
    if (globalScope.InferBenchStudyTune && typeof globalScope.InferBenchStudyTune.setSelectedAtomIds === "function") {
      studyUi.wizardRecipeId = "";
      globalScope.InferBenchStudyTune.setSelectedAtomIds(studyUi, atoms);
    } else {
      document.querySelectorAll("#sc-atoms .study-chip").forEach((c) => c.classList.toggle("is-selected", atoms.includes(c.dataset.atom)));
    }
    renderSelectedAtomsStrip(studyUi.atomCatalog);
    if (typeof renderArms === "function") renderArms();
    updateCreateSummary(studyUi);
  }

  function buildSpecFromWizard(studyUi) {
    const mode = (_byId("sc-mode") && _byId("sc-mode").value) || "two_arm_ab";
    const trackName = (_byId("sc-track") && _byId("sc-track").value.trim()) || "exploration";
    const svc = (_byId("sc-service") && _byId("sc-service").value) || "";
    const alignment = (_byId("sc-alignment") && _byId("sc-alignment").value) || "same_host_serial";
    const switchMode = (_byId("sc-switch-mode") && _byId("sc-switch-mode").value) || "manual_gate";
    const reps = Math.max(1, Math.min(10, Number((_byId("sc-replicates") && _byId("sc-replicates").value) || 3) || 3));
    const cacheCleanup = _byId("sc-cache-cleanup") ? Boolean(_byId("sc-cache-cleanup").checked) : true;
    const coldVerify = (_byId("sc-cold-verify") && String(_byId("sc-cold-verify").value || "").trim()) || "auto";
    const atoms = Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((b) => b.dataset.atom).filter((a) => a && a !== "env_probe");
    const controlLabel = (studyUi.wizardArms.find((a) => a.role === "control") || studyUi.wizardArms[0] || { label: "A0" }).label.trim() || "A0";
    const arms = studyUi.wizardArms.filter((a) => a.label.trim()).map((a) => {
      const out = { label: a.label.trim(), role: a.role || "challenger" };
      const armSvc = String(a.service_id || svc || "").trim();
      if (armSvc) out.service_id = armSvc;
      if (a.notes && a.notes.trim()) { out.purpose = a.notes.trim(); out.notes = a.notes.trim(); }
      const cli = parseCliParamsText(a.cli_params_text);
      if (Object.keys(cli).length) out.cli_params = cli;
      if (mode === "ofat_orthogonal" && out.role !== "control") out.parent_label = String(a.parent_label || controlLabel).trim();
      if (mode === "multi_track_tournament") out._tg = String(a.track_group || "1");
      return out;
    });
    let tracks;
    if (mode === "multi_track_tournament") {
      let t1 = arms.filter((a) => a._tg !== "2"), t2 = arms.filter((a) => a._tg === "2");
      if (!t1.length || !t2.length) { const mid = Math.max(1, Math.ceil(arms.length / 2)); t1 = arms.slice(0, mid); t2 = arms.slice(mid); }
      const strip = (arr) => arr.map(({ _tg, ...rest }) => rest);
      tracks = [
        { name: trackName + "-1", track_kind: "exploration", waves: [{ wave_no: 1, arms: strip(t1) }] },
        { name: trackName + "-2", track_kind: "exploration", waves: [{ wave_no: 1, arms: strip(t2).length ? strip(t2) : [{ label: "B1", role: "challenger" }] }] },
        { name: "finals", track_kind: "finals", waves: [{ wave_no: 1, arms: [] }] },
      ];
    } else {
      tracks = [{ name: trackName, track_kind: "exploration", waves: [{ wave_no: 1, arms }] }];
    }
    const invariants = { cache_cleanup_enabled: cacheCleanup };
    if (coldVerify && coldVerify !== "auto") invariants.cache_cleanup_cold_verification = coldVerify;
    const spec = {
      name: (_byId("sc-name") && _byId("sc-name").value.trim()) || "未命名对照实验",
      topology_mode: mode,
      hardware_alignment: alignment,
      default_switch_mode: switchMode,
      common_invariants: invariants,
      tracks,
    };
    const tune = globalScope.InferBenchStudyTune;
    const effAtoms = (tune && typeof tune.getSelectedAtomIds === "function" && tune.getSelectedAtomIds(studyUi).length)
      ? tune.getSelectedAtomIds(studyUi)
      : atoms;
    if (effAtoms.length) {
      spec.suite_spec = (tune && typeof tune.buildSuiteSpecPayload === "function")
        ? tune.buildSuiteSpecPayload(studyUi, effAtoms, reps)
        : { atoms: effAtoms, replicates: reps };
    }
    const polMod = globalScope.InferBenchStudyPolicy;
    if (polMod && typeof polMod.buildScoringPolicyPayload === "function") {
      const sp = polMod.buildScoringPolicyPayload(studyUi);
      if (sp) spec.scoring_policy = sp;
    }
    return spec;
  }

  function setWizardStep(step, studyUi) {
    const n = Math.max(1, Math.min(3, Number(step) || 1));
    studyUi.wizardStep = n;
    document.querySelectorAll("#sc-stepper [data-wizard-step]").forEach((btn) => {
      const s = Number(btn.dataset.wizardStep);
      btn.classList.toggle("is-active", s === n);
      btn.classList.toggle("is-done", s < n);
      if (s === n) btn.setAttribute("aria-current", "step"); else btn.removeAttribute("aria-current");
    });
    document.querySelectorAll("[data-wizard-step-pane]").forEach((pane) => { pane.hidden = Number(pane.dataset.wizardStepPane) !== n; });
    const isVisual = (studyUi.createMode || "visual") === "visual";
    const back = _byId("sc-btn-prev"), next = _byId("sc-btn-next"), sub = _byId("study-create");
    if (back) back.hidden = !isVisual || n <= 1;
    if (next) { next.hidden = !isVisual || n >= 3; next.textContent = n === 1 ? "下一步：配置场景负载与调参 →" : "下一步：配置打分与验收策略 →"; }
    if (sub) { sub.hidden = isVisual && n < 3; sub.textContent = isVisual ? "校验并创建对照实验" : "校验并创建"; }
    if (_byId("sc-btn-precheck")) _byId("sc-btn-precheck").hidden = !isVisual || n >= 3;
    if (_byId("sc-btn-export-yaml")) _byId("sc-btn-export-yaml").hidden = !isVisual || n < 3;
    if (globalScope.InferBenchStudyPolicy && globalScope.InferBenchStudyPolicy.refreshStudioPanels) globalScope.InferBenchStudyPolicy.refreshStudioPanels(studyUi);
    updateCreateSummary(studyUi);
  }

  function setCreateMode(mode, studyUi) {
    studyUi.createMode = mode;
    document.querySelectorAll("[data-create-mode]").forEach((b) => {
      const on = b.dataset.createMode === mode;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.setAttribute("tabindex", on ? "0" : "-1");
    });
    if (_byId("study-create-visual")) _byId("study-create-visual").hidden = mode !== "visual";
    if (_byId("study-create-aggregate")) _byId("study-create-aggregate").hidden = mode !== "aggregate";
    if (_byId("study-create-yaml")) _byId("study-create-yaml").hidden = mode !== "yaml";
    const stepper = _byId("sc-stepper");
    if (stepper) stepper.hidden = mode !== "visual";
    const errEl = _byId("study-create-error"); if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
    if (mode === "yaml" && _byId("study-yaml") && studyUi.wizardDirtySource !== "yaml") _byId("study-yaml").value = JSON.stringify(buildSpecFromWizard(studyUi), null, 2);
    setWizardStep(studyUi.wizardStep || 1, studyUi); updateCreateSummary(studyUi);
  }

  function bindWizardExtraEvents(studyUi, renderArms) {
    const on = (id, ev, fn) => { const el = _byId(id); if (el && el.addEventListener) el.addEventListener(ev, fn); };
    const nameEl = _byId("sc-name"), nameErr = _byId("sc-name-err");
    const syncNameErr = (show) => { if (!nameEl) return; const bad = show && !nameEl.value.trim(); if (nameEl.setAttribute) nameEl.setAttribute("aria-invalid", bad ? "true" : "false"); if (nameErr) nameErr.hidden = !bad; };
    const syncSide = () => { if (globalScope.InferBenchStudyPolicy && globalScope.InferBenchStudyPolicy.renderStudioSidebar) globalScope.InferBenchStudyPolicy.renderStudioSidebar(studyUi); };
    const syncPanels = () => { if (globalScope.InferBenchStudyPolicy && globalScope.InferBenchStudyPolicy.refreshStudioPanels) globalScope.InferBenchStudyPolicy.refreshStudioPanels(studyUi); else syncSide(); };
    on("sc-name", "blur", () => syncNameErr(true));
    on("sc-name", "input", () => { if (nameEl.value.trim()) syncNameErr(false); updateCreateSummary(studyUi); syncSide(); });
    on("sc-replicates", "input", () => { syncReplicatesUi(); updateCreateSummary(studyUi); syncPanels(); });
    on("sc-replicates", "change", () => { syncReplicatesUi(); updateCreateSummary(studyUi); syncPanels(); });
    ["sc-alignment", "sc-switch-mode", "sc-cache-cleanup", "sc-cold-verify"].forEach((id) => on(id, "change", () => { studyUi.advTouched = true; updateAdvSummary(); syncSide(); }));
    on("sc-atom-search", "input", (e) => filterAtomCatalog(e.target.value));
    on("sc-selected-atoms", "click", (e) => {
      const rm = e.target.closest("[data-remove-atom]");
      if (!rm) return;
      const chip = document.querySelector('#sc-atoms .study-chip[data-atom="' + rm.dataset.removeAtom + '"]');
      if (chip) chip.classList.remove("is-selected");
      const remIds = Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((c) => c.dataset && c.dataset.atom).filter(Boolean);
      if (globalScope.InferBenchStudyTune && typeof globalScope.InferBenchStudyTune.setSelectedAtomIds === "function") globalScope.InferBenchStudyTune.setSelectedAtomIds(studyUi, remIds);
      studyUi.wizardDirtySource = "form";
      renderSelectedAtomsStrip(studyUi.atomCatalog);
      syncPanels();
      updateCreateSummary(studyUi);
    });
    on("sc-same-svc-banner", "click", (e) => {
      if (!e.target.closest("[data-quick-diff-params]")) return;
      quickFillSameServiceParams(studyUi);
      if (typeof renderArms === "function") renderArms();
      updateCreateSummary(studyUi);
    });
    on("sc-arms-list", "input", () => {
      const m = (_byId("sc-mode") && _byId("sc-mode").value) || "two_arm_ab";
      const { dupIdx } = _findSameServiceConflicts(studyUi.wizardArms || [], (_byId("sc-service") && _byId("sc-service").value) || "");
      document.querySelectorAll("#sc-arms-list .study-arm-edit-row").forEach((row) => {
        const idx = Number(row.dataset.armIdx), arm = (studyUi.wizardArms || [])[idx];
        const cell = row.querySelector(".study-arm-param-cell");
        if (!arm || !cell) return;
        const isDup = dupIdx.has(idx);
        row.classList.toggle("is-dup-param", isDup);
        const old = cell.querySelector(".study-arm-micro, .study-ofat-pill");
        if (old) old.remove();
        let html = "";
        if (isDup) html = '<span class="study-arm-micro is-warn">需与同服务他臂参数区分</span>';
        else if (m === "ofat_orthogonal") { const [txt, tone] = _ofatDiffInfo(arm, studyUi.wizardArms); html = '<span class="study-ofat-pill ' + tone + '">' + studyEsc(txt) + '</span>'; }
        if (html && cell.insertAdjacentHTML) cell.insertAdjacentHTML("beforeend", html);
      });
    });
    document.querySelectorAll("[data-rep-preset]").forEach((btn) => btn.addEventListener("click", () => {
      if (_byId("sc-replicates")) _byId("sc-replicates").value = btn.dataset.repPreset;
      studyUi.wizardDirtySource = "form"; syncReplicatesUi(); updateCreateSummary(studyUi); syncPanels();
    }));
    const setYamlStatus = (ok, msg) => { const st = _byId("sc-yaml-status"); if (!st) return; st.dataset.tone = ok ? "ok" : "error"; st.textContent = msg; };
    on("sc-yaml-sync", "click", () => { if (_byId("study-yaml")) _byId("study-yaml").value = JSON.stringify(buildSpecFromWizard(studyUi), null, 2); studyUi.wizardDirtySource = "form"; setYamlStatus(true, "已从表单重新生成 JSON"); });
    on("sc-yaml-template", "click", () => { const mode = (_byId("sc-mode") && _byId("sc-mode").value) || "two_arm_ab"; if (_byId("study-yaml")) _byId("study-yaml").value = buildYamlTemplate(mode); studyUi.wizardDirtySource = "yaml"; setYamlStatus(true, "已载入 YAML 示例模板"); });
    on("sc-yaml-validate", "click", () => { const res = validateYamlEditorText(_byId("study-yaml") ? _byId("study-yaml").value : ""); setYamlStatus(res.ok, res.message); const sum = _byId("sc-plan-summary"); if (sum) { sum.dataset.tone = res.ok ? "ok" : "warn"; sum.textContent = res.message; } });
  }

  function resetCreateFormDefaults(studyUi, opts) {
    const o = opts || {};
    studyUi.wizardDirtySource = "form"; studyUi.advTouched = false; studyUi.aggSelected = {};
    const clr = (id, v) => { const el = _byId(id); if (el) el.value = v; };
    clr("sc-name", ""); clr("sc-replicates", "3"); clr("sc-track", "exploration"); clr("sc-atom-search", ""); clr("sc-cold-verify", "auto");
    if (_byId("sc-name") && _byId("sc-name").setAttribute) _byId("sc-name").setAttribute("aria-invalid", "false");
    if (_byId("sc-name-err")) _byId("sc-name-err").hidden = true;
    if (_byId("sc-atoms-drawer")) _byId("sc-atoms-drawer").open = false;
    if (_byId("sc-adv-panel")) _byId("sc-adv-panel").open = false;
    if (_byId("sc-yaml-status")) _byId("sc-yaml-status").textContent = "";
    if (_byId("study-create-error")) { _byId("study-create-error").hidden = true; _byId("study-create-error").textContent = ""; }
    if (typeof document !== "undefined" && typeof document.querySelector === "function") {
      const body = document.querySelector("#create-study-dialog .study-create-body");
      if (body) body.scrollTop = 0;
    }
    studyUi.wizardArms = [
      { label: "A0", role: "control", service_id: "", cli_params_text: "", notes: "", parent_label: "", track_group: "1" },
      { label: "B0", role: "challenger", service_id: "", cli_params_text: "", notes: "", parent_label: "", track_group: "2" },
    ];
    const initMode = o.topology_mode || "two_arm_ab";
    clr("sc-mode", initMode);
    return initMode;
  }

  function applyServiceAutoSelect(services, prefillServiceId) {
    const sel = _byId("sc-service"), hint = _byId("sc-service-hint");
    if (!sel) return;
    sel.innerHTML = buildServiceOptions(services, "不限定 / 按臂指定");
    const activeSvcs = (services || []).filter((s) => {
      const st = String(s.status || "active").toLowerCase();
      return st !== "archived" && st !== "stale" && !s.is_noise;
    });
    if (prefillServiceId) sel.value = prefillServiceId;
    else if (activeSvcs.length === 1) {
      sel.value = activeSvcs[0].service_id || activeSvcs[0].id || "";
      if (hint) hint.textContent = "已自动选定集群唯一在线服务";
    } else if (hint) hint.textContent = "多服务场景可在下方按臂分别绑定";
  }

  function handlePreSubmitValidation(studyUi) {
    const chk = validateWizardBeforeSubmit(studyUi);
    if (chk.ok) return true;
    const errEl = _byId("study-create-error");
    if (errEl) { errEl.hidden = false; errEl.textContent = chk.message; }
    if (chk.focusEl) {
      if (chk.focusEl.id === "sc-name") {
        if (chk.focusEl.setAttribute) chk.focusEl.setAttribute("aria-invalid", "true");
        if (_byId("sc-name-err")) _byId("sc-name-err").hidden = false;
      }
      if (typeof chk.focusEl.scrollIntoView === "function") chk.focusEl.scrollIntoView({ behavior: "smooth", block: "center" });
      if (typeof chk.focusEl.focus === "function") chk.focusEl.focus();
    }
    return false;
  }

  globalScope.InferBenchStudyWizard = {
    STUDY_PRESETS, studyParseScalar, studyParseYamlSubset, parseCliParamsText,
    renderWizardArmsHtml, updateSameServiceBanner, quickFillSameServiceParams,
    renderAtomAndRecipeCatalog, renderSelectedAtomsStrip, filterAtomCatalog,
    syncModeUi, syncReplicatesUi, updateAdvSummary, updateCreateSummary,
    validateWizardBeforeSubmit, handlePreSubmitValidation, resetCreateFormDefaults,
    applyServiceAutoSelect, toggleAggregateRun, renderAggregateRunsHtml,
    buildYamlTemplate, validateYamlEditorText, applyStudyPreset,
    buildSpecFromWizard, setWizardStep, setCreateMode, buildServiceOptions, bindWizardExtraEvents,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
