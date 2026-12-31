"use strict";
// Pure bundle normalization and arm collection helpers for the A/B/N Study workbench.
// Loaded before app-studies.js.

// GET /v1/studies/{id} returns a flat StudyBundle: { study, tracks, waves, arms, arm_runs, waivers }.
// Legacy responses nested everything under `study`. Rebuild the track -> wave -> arm tree (ordered by
// seq_no / wave_no) while keeping sibling arrays accessible on the returned study object.
function normalizeStudyBundle(data) {
  if (!data || typeof data !== "object") return data;
  const nested = (data.study && typeof data.study === "object") ? data.study : data;
  const pick = (key) => (Array.isArray(data[key]) ? data[key] : (Array.isArray(nested[key]) ? nested[key] : []));
  const rawTracks = pick("tracks");
  const rawWaves = pick("waves");
  const rawArms = pick("arms");
  const byOrder = (a, b) => Number(a.seq_no ?? a.wave_no ?? 0) - Number(b.seq_no ?? b.wave_no ?? 0);
  const group = (rows, key) => rows.reduce((map, row) => {
    if (row && row[key] != null) map.set(row[key], (map.get(row[key]) || []).concat(row));
    return map;
  }, new Map());
  const wavesByTrack = group(rawWaves, "track_id");
  const armsByWave = group(rawArms, "wave_id");
  const tracks = rawTracks.map((tr) => Object.assign({}, tr, {
    waves: (Array.isArray(tr.waves) && tr.waves.length ? tr.waves : (wavesByTrack.get(tr.track_id) || []).slice().sort(byOrder))
      .map((w) => Object.assign({}, w, {
        arms: Array.isArray(w.arms) && w.arms.length ? w.arms : (armsByWave.get(w.wave_id) || []).slice().sort(byOrder),
      })),
  }));
  return Object.assign({}, nested, {
    tracks,
    waves: rawWaves,
    arms: rawArms,
    arm_runs: pick("arm_runs"),
    waivers: pick("waivers"),
  });
}

// Flatten tracks/waves/arms for pickers and KPI counts; fall back to flat `study.arms`
// (resolving wave/track metadata and preserving seq_no ordering) when the track tree is empty.
function collectStudyArms(study) {
  const arms = [];
  ((study && Array.isArray(study.tracks)) ? study.tracks : []).forEach((tr) => {
    const tName = tr.name || tr.track_id || "default";
    (tr.waves || []).forEach((w) => {
      (w.arms || []).forEach((a) => arms.push(Object.assign({}, a, { _track: tName, _waveNo: w.wave_no || 1 })));
    });
  });
  if (arms.length || !study || !Array.isArray(study.arms)) return arms;
  const tracksById = new Map(((Array.isArray(study.tracks)) ? study.tracks : []).map((t) => [t.track_id, t]));
  const wavesById = new Map(((Array.isArray(study.waves)) ? study.waves : []).map((w) => [w.wave_id, w]));
  const bySeq = (a, b) => Number(a.seq_no ?? 0) - Number(b.seq_no ?? 0);
  return study.arms.slice().sort(bySeq).map((a) => {
    const w = wavesById.get(a.wave_id) || {};
    const trackId = w.track_id || a.track_id || "";
    const tr = tracksById.get(trackId) || {};
    return Object.assign({}, a, {
      _track: tr.name || tr.track_id || trackId || "default",
      _waveNo: w.wave_no || a.wave_no || 1,
    });
  });
}

// Service selector fallback used only when app-services-helpers.js is unavailable.
// Mirrors its filtering (drop noise/archived/stale) and "model · host:port" labels.
function _studyFallbackEsc(value) {
  if (typeof esc === "function") return esc(value);
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function _studyFallbackIsNoise(svc) {
  if (!svc || typeof svc !== "object") return true;
  if (String(svc.source || "") !== "discovered") return false;
  const models = Array.isArray(svc.models) ? svc.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  if (models.length > 0) return false;
  const name = String(svc.display_name || svc.name || svc.service_id || "").toLowerCase();
  if (/^unknown[-_]?cluster\b/.test(name) || name === "unknown") return true;
  if (/^nginx[-_]?gateway[-_]?cluster\b/.test(name)) return true;
  return false;
}

function _studyFallbackServiceLabel(svc) {
  const sid = String(svc.service_id || svc.id || "").trim();
  const name = String(svc.display_name || svc.name || "").trim() || sid;
  const models = Array.isArray(svc.models) ? svc.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  const title = models.length
    ? (models[0] + (models.length > 1 ? (" +" + (models.length - 1)) : ""))
    : name;
  let urls = [];
  if (Array.isArray(svc.effective_entry_urls) && svc.effective_entry_urls.length) urls = svc.effective_entry_urls;
  else if (Array.isArray(svc.entry_urls) && svc.entry_urls.length) urls = svc.entry_urls;
  else if (svc.entry_url) urls = [svc.entry_url];
  urls = urls.map((u) => String(u || "").trim()).filter(Boolean);
  const primary = String(urls[0] || "").replace(/^https?:\/\//i, "").replace(/\/+$/, "");
  let label;
  if (primary) {
    label = (primary + (urls.length > 1 ? (" (+" + (urls.length - 1) + ")") : "")) + " · " + title;
  } else {
    const nodes = Array.isArray(svc.member_node_ids) && svc.member_node_ids.length
      ? svc.member_node_ids.map((n) => String(n || "").trim()).filter(Boolean)
      : Array.from(new Set(
          (Array.isArray(svc.members) ? svc.members : [])
            .map((m) => String((m && m.node_id) || "").trim())
            .filter(Boolean)
        ));
    let nodesLabel = "";
    if (nodes.length === 1) nodesLabel = nodes[0];
    else if (nodes.length > 1) nodesLabel = nodes.slice(0, 2).join(",") + (nodes.length > 2 ? (" 等" + nodes.length + "节点") : "");
    label = nodesLabel ? (title + " · " + nodesLabel) : title;
  }
  const st = String(svc.status || "active").toLowerCase();
  if (st && st !== "active" && st !== "healthy" && st !== "online") {
    const stLabel = (typeof SVC_STATUS_LABELS !== "undefined" && SVC_STATUS_LABELS[st]) || st;
    label += " [" + stLabel + "]";
  }
  return label;
}

function studyServiceOptionFallbackHtml(services, emptyLabel) {
  const items = (Array.isArray(services) ? services : []).filter((s) => {
    if (_studyFallbackIsNoise(s)) return false;
    const st = String(s.status || "").toLowerCase();
    return st !== "archived" && st !== "stale";
  });
  const labels = items.map((s) => _studyFallbackServiceLabel(s));
  const counts = {};
  labels.forEach((lbl) => { counts[lbl] = (counts[lbl] || 0) + 1; });
  return '<option value="">' + _studyFallbackEsc(emptyLabel || "不限定 / 按臂指定") + '</option>' + items.map((s, idx) => {
    const sid = String(s.service_id || s.id || "").trim();
    const lbl = counts[labels[idx]] > 1 ? (labels[idx] + " (" + sid + ")") : labels[idx];
    return '<option value="' + _studyFallbackEsc(sid) + '">' + _studyFallbackEsc(lbl) + '</option>';
  }).join("");
}
