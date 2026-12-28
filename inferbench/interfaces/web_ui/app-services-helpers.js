"use strict";
// Pure formatting, filtering, and display-name resolution helpers for InferenceService selectors.
// Loaded before app-services.js.

const _SVC_SELECT_STATUS_RANK = {
  active: 0,
  healthy: 0,
  online: 0,
  degraded: 1,
  stale: 2,
  unknown: 3,
  offline: 4,
  unhealthy: 4,
};

function _svcHelperEscape(value) {
  if (typeof esc === "function") return esc(value);
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function _svcHelperEntryUrls(svc) {
  if (typeof _svcEntryUrls === "function") return _svcEntryUrls(svc);
  if (Array.isArray(svc.effective_entry_urls) && svc.effective_entry_urls.length) {
    return svc.effective_entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (Array.isArray(svc.entry_urls) && svc.entry_urls.length) {
    return svc.entry_urls.map((u) => String(u)).filter(Boolean);
  }
  if (svc.entry_url) return [String(svc.entry_url)];
  return [];
}

function _svcHelperIsNoise(svc) {
  if (typeof _isNoiseService === "function") return _isNoiseService(svc);
  return !svc || typeof svc !== "object";
}

function getSelectableServices(services) {
  const fallback = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const list = Array.isArray(services) ? services : fallback;
  return list
    .filter((s) => !_svcHelperIsNoise(s) && String(s.status || "").toLowerCase() !== "archived")
    .sort((a, b) => {
      const ra = _SVC_SELECT_STATUS_RANK[String(a.status || "active").toLowerCase()] ?? 3;
      const rb = _SVC_SELECT_STATUS_RANK[String(b.status || "active").toLowerCase()] ?? 3;
      if (ra !== rb) return ra - rb;
      const na = String(a.display_name || a.name || a.service_id || a.id || "");
      const nb = String(b.display_name || b.name || b.service_id || b.id || "");
      return na.localeCompare(nb);
    });
}

function _svcOptionBaseLabel(svc) {
  const sid = String(svc.service_id || svc.id || "").trim();
  const name = String(svc.display_name || svc.name || "").trim() || sid;
  const parts = [];
  const models = Array.isArray(svc.models) ? svc.models.map((m) => String(m || "").trim()).filter(Boolean) : [];
  if (models.length && name.toLowerCase().indexOf(models[0].toLowerCase()) < 0) {
    parts.push(models.length > 1 ? (models[0] + " +" + (models.length - 1)) : models[0]);
  }
  const nodes = Array.isArray(svc.member_node_ids) && svc.member_node_ids.length
    ? svc.member_node_ids.map((n) => String(n || "").trim()).filter(Boolean)
    : Array.from(new Set(
        (Array.isArray(svc.members) ? svc.members : [])
          .map((m) => String((m && m.node_id) || "").trim())
          .filter(Boolean)
      ));
  const topo = typeof _svcTopologyLabel === "function" ? _svcTopologyLabel(svc) : "";
  const urls = _svcHelperEntryUrls(svc);
  const st = String(svc.status || "active").toLowerCase();
  if (nodes.length === 1) parts.push(nodes[0]);
  else if (nodes.length > 1) parts.push(nodes.slice(0, 2).join(",") + (nodes.length > 2 ? (" 等" + nodes.length + "节点") : ""));
  if (topo && topo !== "单机直连") parts.push(topo);
  if (!nodes.length && urls.length) parts.push(urls[0].replace(/^https?:\/\//i, "").replace(/\/+$/, ""));
  if (st && st !== "active" && st !== "healthy" && st !== "online") {
    const stLabel = (typeof SVC_STATUS_LABELS !== "undefined" && SVC_STATUS_LABELS[st]) || st;
    parts.push("[" + stLabel + "]");
  }
  return parts.length ? (name + " · " + parts.join(" · ")) : name;
}

function buildServiceSelectOptionsHtml(services, emptyLabel) {
  const items = getSelectableServices(services);
  const counts = {};
  const hintCounts = {};
  const labels = items.map((s) => {
    const lbl = _svcOptionBaseLabel(s);
    counts[lbl] = (counts[lbl] || 0) + 1;
    return lbl;
  });
  const hints = items.map((s, idx) => {
    let lbl = labels[idx];
    if (counts[lbl] > 1) {
      const url = (_svcHelperEntryUrls(s)[0] || "").replace(/^https?:\/\//i, "").replace(/\/+$/, "");
      if (url && lbl.indexOf(url) < 0) lbl += " (" + url + ")";
    }
    hintCounts[lbl] = (hintCounts[lbl] || 0) + 1;
    return lbl;
  });
  return '<option value="">' + _svcHelperEscape(emptyLabel || "不限定 / 按臂指定") + '</option>' + items.map((s, idx) => {
    const sid = String(s.service_id || s.id || "").trim();
    const lbl = hintCounts[hints[idx]] > 1 ? (hints[idx] + " (" + sid + ")") : hints[idx];
    return '<option value="' + _svcHelperEscape(sid) + '">' + _svcHelperEscape(lbl) + '</option>';
  }).join("");
}

function resolveServiceDisplayName(serviceId, services) {
  const sid = String(serviceId || "").trim();
  if (!sid) return "";
  const extra = typeof SVC_STATE !== "undefined" && Array.isArray(SVC_STATE.items) ? SVC_STATE.items : [];
  const pool = (Array.isArray(services) ? services : []).concat(extra);
  const hit = pool.find((s) => s && String(s.service_id || s.id || "") === sid);
  return hit ? String(hit.display_name || hit.name || sid) : sid;
}
