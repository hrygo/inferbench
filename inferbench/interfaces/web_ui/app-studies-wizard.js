"use strict";
// 3-tab Study creation wizard, live atom/recipe catalog, aggregate picker & YAML/JSON subset parser.

(function (globalScope) {
  const STUDY_PRESETS = {
    ab: ["标准 A/B 推理参数对比", "two_arm_ab", ["baseline_smoke", "decode_steady_state"], [["A0", "control", "当前线上基线"], ["B0", "challenger", "候选调优参数"]]],
    matrix: ["多臂矩阵吞吐调优", "multi_arm_matrix", ["baseline_smoke", "concurrency_sweep"], [["A0", "control", "基线配置"], ["B0", "challenger", "候选方案 1"], ["B1", "challenger", "候选方案 2"]]],
    ofat: ["OFAT 单因子正交消融", "ofat_orthogonal", ["baseline_smoke", "ttft_cold_warm_matrix"], [["A0", "control", "基线母体"], ["B0", "challenger", "单因子变更 1"], ["B1", "challenger", "单因子变更 2"]]],
    tournament: ["多轨锦标赛与 Finals 复核", "multi_track_tournament", ["baseline_smoke", "decode_steady_state"], [["A0", "control", "基准组"], ["B0", "challenger", "探索轨候选"]]],
  };

  function studyEsc(value) {
    if (typeof esc === "function") return esc(value);
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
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

  function buildServiceOptions(services, emptyLabel) {
    if (typeof buildServiceSelectOptionsHtml === "function") {
      return buildServiceSelectOptionsHtml(services, emptyLabel || "跟随默认服务");
    }
    return '<option value="">' + studyEsc(emptyLabel || "跟随默认服务") + '</option>' + (services || []).map((s) =>
      '<option value="' + studyEsc(s.service_id || s.id) + '">' + studyEsc(s.display_name || s.name || s.service_id) + '</option>'
    ).join("");
  }

  function renderWizardArmsHtml(wizardArms, services, mode) {
    const isOfat = String(mode || "") === "ofat_orthogonal";
    const labels = (wizardArms || []).map((a) => String(a.label || "").trim()).filter(Boolean);
    const hdr = '<div class="study-arm-edit-hdr' + (isOfat ? " study-arm-edit-row--ofat" : "") + '">' +
      '<span>臂标签</span><span>角色</span><span>目标服务（可独立绑定）</span>' +
      (isOfat ? '<span>父臂基线</span>' : '') +
      '<span>参数差异 (k=v)</span><span>用途说明</span><span></span></div>';
    const rows = (wizardArms || []).map((arm, idx) => {
      const svcVal = String(arm.service_id || "");
      const svcOpts = buildServiceOptions(services || [], "跟随默认服务").replace(
        'value="' + studyEsc(svcVal) + '"',
        'value="' + studyEsc(svcVal) + '" selected'
      );
      const parentOpts = '<option value="">自动基线</option>' + labels.filter((l) => l !== arm.label).map((l) =>
        '<option value="' + studyEsc(l) + '"' + (arm.parent_label === l ? " selected" : "") + '>' + studyEsc(l) + '</option>'
      ).join("");
      return '<div class="study-arm-edit-row' + (isOfat ? " study-arm-edit-row--ofat" : "") + '" data-arm-idx="' + idx + '">' +
        '<input type="text" data-arm-field="label" value="' + studyEsc(arm.label) + '" placeholder="A0" aria-label="臂标签" />' +
        '<select data-arm-field="role" aria-label="臂角色">' +
          '<option value="control"' + (arm.role === "control" ? " selected" : "") + '>基线 (control)</option>' +
          '<option value="challenger"' + (arm.role === "challenger" ? " selected" : "") + '>挑战 (challenger)</option>' +
          '<option value="quality_anchor"' + (arm.role === "quality_anchor" ? " selected" : "") + '>质量锚点</option>' +
        '</select>' +
        '<select data-arm-field="service_id" aria-label="目标服务">' + svcOpts + '</select>' +
        (isOfat ? '<select data-arm-field="parent_label" aria-label="父臂">' + parentOpts + '</select>' : '') +
        '<input type="text" data-arm-field="cli_params_text" value="' + studyEsc(arm.cli_params_text || "") + '" placeholder="chunked_prefill=true" aria-label="参数差异" />' +
        '<input type="text" data-arm-field="notes" value="' + studyEsc(arm.notes || "") + '" placeholder="变量说明" aria-label="变量说明" />' +
        '<button class="btn btn--ghost btn--small" type="button" data-remove-arm="' + idx + '"' + (wizardArms.length <= 2 ? " disabled" : "") + ' aria-label="删除臂">×</button></div>';
    }).join("");
    return hdr + rows;
  }

  function updateSameServiceBanner(studyUi) {
    const banner = $("sc-same-svc-banner");
    if (!banner) return;
    const defaultSvc = ($("sc-service") && $("sc-service").value) || "";
    const counts = {};
    (studyUi.wizardArms || []).forEach((a) => {
      const sid = String(a.service_id || defaultSvc || "").trim();
      if (sid) counts[sid] = (counts[sid] || 0) + 1;
    });
    const shared = Object.entries(counts).filter(([, n]) => n >= 2);
    if (!shared.length) {
      banner.hidden = true;
      banner.textContent = "";
      return;
    }
    const fmtSvc = (sid) => (typeof resolveServiceDisplayName === "function" ? resolveServiceDisplayName(sid, studyUi.services || []) : sid);
    banner.hidden = false;
    banner.textContent = "检测到同服务多臂（" + shared.map(([s, n]) => fmtSvc(s) + " ×" + n).join("、") + "）：系统将自动串行调度。前一臂完成后将暂停在同服务切臂核验面板，供您切换配置并执行在线复探后放行下一臂。";
  }

  function shortZhTitle(raw) {
    return String(raw || "").replace(/\s*\([^)]*\)\s*$/, "").trim() || String(raw || "");
  }

  function renderAtomAndRecipeCatalog(catalog, selectedAtoms) {
    const atomHost = $("sc-atoms"), recipeHost = $("sc-recipes");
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
    const cntEl = $("sc-atoms-count");
    if (cntEl) cntEl.textContent = "已选 " + document.querySelectorAll("#sc-atoms .study-chip.is-selected").length + " 项";
  }

  function renderAggregateRunsHtml(runs, selectedMap, searchText) {
    const q = String(searchText || "").trim().toLowerCase();
    const list = (runs || []).filter((r) => {
      if (!q) return true;
      return `${r.run_id || ""} ${r.experiment_name || ""} ${r.experiment_id || ""} ${r.model || ""}`.toLowerCase().includes(q);
    });
    if (!list.length) return '<p class="study-muted">暂无符合条件的已完成运行记录。</p>';
    const hdr = '<div class="study-agg-hdr"><span></span><span>实验名称与模型</span><span>臂标签</span><span>角色</span><span>判定</span></div>';
    return hdr + list.map((r) => {
      const rid = String(r.run_id || "");
      const picked = selectedMap && selectedMap[rid];
      const lbl = picked ? picked.label : (r.suggested_label || rid.slice(-6));
      const role = picked ? picked.role : "challenger";
      return '<div class="study-agg-row" data-agg-run-id="' + studyEsc(rid) + '">' +
        '<input type="checkbox" data-agg-check="' + studyEsc(rid) + '"' + (picked ? " checked" : "") + ' aria-label="选择运行" />' +
        '<div><strong>' + studyEsc(r.experiment_name || r.experiment_id || rid) + '</strong><br><small class="study-muted" translate="no">' + studyEsc(rid) + ' · ' + studyEsc(r.model || "—") + '</small></div>' +
        '<input type="text" data-agg-label="' + studyEsc(rid) + '" value="' + studyEsc(lbl) + '" placeholder="臂标签" aria-label="臂标签" />' +
        '<select data-agg-role="' + studyEsc(rid) + '" aria-label="角色">' +
          '<option value="control"' + (role === "control" ? " selected" : "") + '>基线</option>' +
          '<option value="challenger"' + (role === "challenger" ? " selected" : "") + '>挑战</option>' +
          '<option value="quality_anchor"' + (role === "quality_anchor" ? " selected" : "") + '>质量锚点</option>' +
        '</select>' +
        '<span class="study-muted">' + studyEsc(r.overall_verdict || "已完成") + '</span></div>';
    }).join("");
  }

  function applyStudyPreset(key, studyUi, renderArms) {
    const pr = STUDY_PRESETS[key]; if (!pr) return;
    const [name, mode, atoms, arms] = pr;
    if ($("sc-name") && (!$("sc-name").value.trim() || Object.values(STUDY_PRESETS).some((x) => x[0] === $("sc-name").value.trim()))) $("sc-name").value = name;
    if ($("sc-mode")) $("sc-mode").value = mode;
    const defSvc = ($("sc-service") && $("sc-service").value) || "";
    studyUi.wizardArms = arms.map(([label, role, notes]) => ({ label, role, notes, service_id: defSvc, cli_params_text: "", parent_label: "" }));
    studyUi.wizardDirtySource = "form";
    document.querySelectorAll("#sc-atoms .study-chip").forEach((c) => c.classList.toggle("is-selected", atoms.includes(c.dataset.atom)));
    document.querySelectorAll("#sc-presets .study-preset-chip").forEach((c) => c.classList.toggle("is-active", c.dataset.studyPreset === key));
    if (typeof renderArms === "function") renderArms();
  }

  function buildSpecFromWizard(studyUi) {
    const mode = ($("sc-mode") && $("sc-mode").value) || "two_arm_ab";
    const trackName = ($("sc-track") && $("sc-track").value.trim()) || "exploration";
    const svc = ($("sc-service") && $("sc-service").value) || "";
    const alignment = ($("sc-alignment") && $("sc-alignment").value) || "same_host_serial";
    const switchMode = ($("sc-switch-mode") && $("sc-switch-mode").value) || "manual_gate";
    const reps = Math.max(1, Math.min(10, Number(($("sc-replicates") && $("sc-replicates").value) || 1) || 1));
    const cacheCleanup = $("sc-cache-cleanup") ? Boolean($("sc-cache-cleanup").checked) : true;
    const atoms = Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((b) => b.dataset.atom).filter((a) => a && a !== "env_probe");
    const controlLabel = (studyUi.wizardArms.find((a) => a.role === "control") || studyUi.wizardArms[0] || { label: "A0" }).label.trim() || "A0";
    const arms = studyUi.wizardArms.filter((a) => a.label.trim()).map((a) => {
      const out = { label: a.label.trim(), role: a.role || "challenger" };
      const armSvc = String(a.service_id || svc || "").trim();
      if (armSvc) out.service_id = armSvc;
      if (a.notes && a.notes.trim()) { out.purpose = a.notes.trim(); out.notes = a.notes.trim(); }
      const cli = parseCliParamsText(a.cli_params_text);
      if (Object.keys(cli).length) out.cli_params = cli;
      if (mode === "ofat_orthogonal" && out.role !== "control") {
        out.parent_label = String(a.parent_label || controlLabel).trim();
      }
      return out;
    });
    let tracks;
    if (mode === "multi_track_tournament") {
      const mid = Math.max(1, Math.ceil(arms.length / 2));
      tracks = [
        { name: trackName + "-1", track_kind: "exploration", waves: [{ wave_no: 1, arms: arms.slice(0, mid) }] },
        { name: trackName + "-2", track_kind: "exploration", waves: [{ wave_no: 1, arms: arms.slice(mid).length ? arms.slice(mid) : [{ label: "B1", role: "challenger" }] }] },
        { name: "finals", track_kind: "finals", waves: [{ wave_no: 1, arms: [] }] },
      ];
    } else {
      tracks = [{ name: trackName, track_kind: "exploration", waves: [{ wave_no: 1, arms }] }];
    }
    const spec = {
      name: ($("sc-name") && $("sc-name").value.trim()) || "未命名对照实验",
      topology_mode: mode,
      hardware_alignment: alignment,
      default_switch_mode: switchMode,
      common_invariants: { cache_cleanup_enabled: cacheCleanup },
      tracks,
    };
    if (atoms.length) spec.suite_spec = { atoms, replicates: reps };
    return spec;
  }

  function setCreateMode(mode, studyUi) {
    studyUi.createMode = mode;
    document.querySelectorAll("[data-create-mode]").forEach((b) => {
      const on = b.dataset.createMode === mode;
      b.classList.toggle("is-active", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.setAttribute("tabindex", on ? "0" : "-1");
    });
    if ($("study-create-visual")) $("study-create-visual").hidden = mode !== "visual";
    if ($("study-create-aggregate")) $("study-create-aggregate").hidden = mode !== "aggregate";
    if ($("study-create-yaml")) $("study-create-yaml").hidden = mode !== "yaml";
    if (mode === "yaml" && $("study-yaml") && studyUi.wizardDirtySource !== "yaml") {
      $("study-yaml").value = JSON.stringify(buildSpecFromWizard(studyUi), null, 2);
    }
  }

  globalScope.InferBenchStudyWizard = {
    STUDY_PRESETS,
    studyParseScalar,
    studyParseYamlSubset,
    parseCliParamsText,
    renderWizardArmsHtml,
    updateSameServiceBanner,
    renderAtomAndRecipeCatalog,
    renderAggregateRunsHtml,
    applyStudyPreset,
    buildSpecFromWizard,
    setCreateMode,
    buildServiceOptions,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
