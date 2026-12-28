"use strict";
// Study creation wizard, YAML/JSON subset parser, and preset helpers.

(function (globalScope) {
  const STUDY_PRESETS = {
    ab: ["标准 A/B 推理参数对比", "two_arm_ab", ["prefill", "decode"], [["A0", "control", "当前线上基线"], ["B0", "challenger", "候选调优参数"]]],
    matrix: ["多臂矩阵吞吐调优", "multi_arm_matrix", ["prefill", "decode", "concurrency"], [["A0", "control", "基线配置"], ["B0", "challenger", "候选方案 1"], ["B1", "challenger", "候选方案 2"]]],
    ofat: ["OFAT 单因子正交消融", "ofat_orthogonal", ["prefill", "decode", "latency"], [["A0", "control", "基线母体"], ["B0", "challenger", "单因子变更 1"], ["B1", "challenger", "单因子变更 2"]]],
    tournament: ["多轨锦标赛与 Finals 复核", "multi_track_tournament", ["prefill", "decode", "throughput"], [["A0", "control", "基准组"], ["B0", "challenger", "探索轨候选"]]],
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

  function renderWizardArmsHtml(wizardArms) {
    return wizardArms.map((arm, idx) =>
      '<div class="study-arm-edit-row" data-arm-idx="' + idx + '">' +
        '<input type="text" data-arm-field="label" value="' + studyEsc(arm.label) + '" placeholder="A0" aria-label="臂标签" />' +
        '<select data-arm-field="role" aria-label="臂角色"><option value="control"' + (arm.role === "control" ? " selected" : "") + '>基准组 (control)</option><option value="challenger"' + (arm.role !== "control" ? " selected" : "") + '>实验组 (challenger)</option></select>' +
        '<input type="text" data-arm-field="notes" value="' + studyEsc(arm.notes || "") + '" placeholder="参数/变量说明（如 fp8 kv-cache）" aria-label="变量说明" />' +
        '<button class="btn btn--ghost btn--small" type="button" data-remove-arm="' + idx + '"' + (wizardArms.length <= 2 ? " disabled" : "") + ' aria-label="删除臂">×</button></div>'
    ).join("");
  }

  function applyStudyPreset(key, studyUi, renderArms) {
    const pr = STUDY_PRESETS[key]; if (!pr) return;
    const [name, mode, atoms, arms] = pr;
    if ($("sc-name") && (!$("sc-name").value.trim() || Object.values(STUDY_PRESETS).some((x) => x[0] === $("sc-name").value.trim()))) $("sc-name").value = name;
    if ($("sc-mode")) $("sc-mode").value = mode;
    studyUi.wizardArms = arms.map(([label, role, notes]) => ({ label, role, notes }));
    document.querySelectorAll("#sc-atoms .study-chip").forEach((c) => c.classList.toggle("is-selected", atoms.includes(c.dataset.atom)));
    document.querySelectorAll("#sc-presets .study-preset-chip").forEach((c) => c.classList.toggle("is-active", c.dataset.studyPreset === key));
    if (typeof renderArms === "function") renderArms();
  }

  function buildSpecFromWizard(studyUi) {
    const mode = ($("sc-mode") && $("sc-mode").value) || "two_arm_ab";
    const trackName = ($("sc-track") && $("sc-track").value.trim()) || "exploration";
    const svc = ($("sc-service") && $("sc-service").value) || "";
    const atoms = Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((b) => b.dataset.atom);
    const controlLabel = (studyUi.wizardArms.find((a) => a.role === "control") || studyUi.wizardArms[0] || { label: "A0" }).label.trim() || "A0";
    const arms = studyUi.wizardArms.filter((a) => a.label.trim()).map((a) => {
      const out = { label: a.label.trim(), role: a.role || "challenger" };
      if (svc) out.service_id = svc;
      if (a.notes && a.notes.trim()) out.notes = a.notes.trim();
      if (mode === "ofat_orthogonal") {
        if (out.role === "control") out.arm_id = "ARM-" + controlLabel;
        else out.parent_arm_id = "ARM-" + controlLabel;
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
    const spec = { name: ($("sc-name") && $("sc-name").value.trim()) || "未命名对照实验", topology_mode: mode, tracks };
    if (atoms.length) spec.suite_spec = { atoms };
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
    if ($("study-create-yaml")) $("study-create-yaml").hidden = mode !== "yaml";
    if (mode === "yaml" && $("study-yaml")) $("study-yaml").value = JSON.stringify(buildSpecFromWizard(studyUi), null, 2);
  }

  function buildServiceOptions(services) {
    if (typeof buildServiceSelectOptionsHtml === "function") {
      return buildServiceSelectOptionsHtml(services, "不限定 / 按臂指定");
    }
    return '<option value="">不限定 / 按臂指定</option>' + services.map((s) =>
      '<option value="' + studyEsc(s.service_id || s.id) + '">' + studyEsc(s.display_name || s.name || s.service_id) + '</option>'
    ).join("");
  }

  globalScope.InferBenchStudyWizard = {
    STUDY_PRESETS,
    studyParseScalar,
    studyParseYamlSubset,
    renderWizardArmsHtml,
    applyStudyPreset,
    buildSpecFromWizard,
    setCreateMode,
    buildServiceOptions,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
