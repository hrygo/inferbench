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
