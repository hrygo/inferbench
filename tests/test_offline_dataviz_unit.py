"""Regression unit tests for offline analysis data-viz JS/CSS helpers."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_UI = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"
NODE_BIN = shutil.which("node") or "/opt/homebrew/bin/node"


def _run_node(script: str) -> dict:
    if not Path(NODE_BIN).exists():
        pytest.skip("node binary not available")
    proc = subprocess.run(
        [NODE_BIN, "-e", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip())


def test_offline_dataviz_js_regressions() -> None:
    """Verify strict numeric coercion, sparkline geometry, topology SVG, keyboard a11y, and stale-batch guards."""
    js = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const base = path.join(process.cwd(), 'inferbench', 'interfaces', 'web_ui');
const files = [
  'app-offline-readonly.js',
  'app-offline-metrics.js',
  'app-offline-nodes.js',
  'app-offline-services.js',
  'app-offline-topology.js',
];

const listeners = {};
let openedNodes = [];
const pendingA = [];
class FakeElement {}

const escFn = (s) => String(s ?? '')
  .replace(/&/g, '&amp;')
  .replace(/</g, '&lt;')
  .replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;');

const sandbox = {
  Element: FakeElement,
  URLSearchParams,
  console,
  Math,
  Number,
  String,
  Boolean,
  Array,
  Object,
  Date,
  Set,
  Map,
  RegExp,
  JSON,
  encodeURIComponent,
  parseFloat,
  parseInt,
  isFinite,
  isNaN,
  setTimeout,
  clearTimeout,
  esc: escFn,
  escapeHtml: escFn,
  friendlyError: (e) => String(e),
  $: () => null,
  apiUrl: (p) => p,
  fetchJson: (url) => {
    if (url.includes('batch-A')) {
      return new Promise((res) => { pendingA.push(res); });
    }
    return Promise.resolve({ points: [] });
  },
  showToast: () => {},
  offlineState: {
    metrics: {
      batchId: 'batch-A',
      items: [],
      expanded: {},
      seriesCache: {},
      page: 1,
      pageSize: 20,
      total: 0,
    },
  },
  document: {
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  window: {},
};

const ctx = vm.createContext(sandbox);
for (const f of files) {
  const code = fs.readFileSync(path.join(base, f), 'utf8');
  vm.runInContext(code, ctx, { filename: f });
}

// Override setOfflineActiveNodeId / showOfflineReadonlyTab to capture keyboard activation
ctx.setOfflineActiveNodeId = (nodeId) => { openedNodes.push(nodeId); };
ctx.showOfflineReadonlyTab = () => {};

// 1. Strict _offNum coercion + chart/diff null safety
const numChecks = {
  nullVal: ctx._offNum(null),
  undefVal: ctx._offNum(undefined),
  emptyStr: ctx._offNum(''),
  spaceStr: ctx._offNum('   '),
  boolTrue: ctx._offNum(true),
  boolFalse: ctx._offNum(false),
  nanVal: ctx._offNum(NaN),
  infVal: ctx._offNum(Infinity),
  zeroNum: ctx._offNum(0),
  zeroStr: ctx._offNum('0'),
  negFloat: ctx._offNum('-3.5'),
  fmtNsNull: ctx._offFmtNs(null),
  fmtBytesEmpty: ctx._offFmtBytes(''),
  fmtNumBool: ctx._offFmtNum(false),
  percentBarNull: ctx._offPercentBar(null),
  radialNull: ctx._offRadialGauge(null, 44),
  tempPillNull: ctx._offTempPill(null),
  tempPillEmpty: ctx._offTempPill(''),
  latencyNull: ctx._buildLatencyCell(null),
  deltaNull: ctx._offFormatDelta(null),
  deltaPctNull: ctx._offFormatDeltaPct(null, 10),
};

const chartNullHtml = ctx.renderOfflineSvgChart(
  [
    { bucket_ts_ns: 1700000000000000000, hbm: null },
    { bucket_ts_ns: 1700000060000000000, hbm: '' },
    { bucket_ts_ns: 1700000120000000000, hbm: 80 },
  ],
  [{ key: 'hbm', label: 'HBM', color: 'var(--accent)' }],
  'bucket_ts_ns'
);
const diffNullHtml = ctx._renderMirrorDiffHtml({
  left_id: 'snap-a',
  right_id: 'snap-b',
  summary: { nodes: { left: null, right: '', delta: null } },
  changes: {},
});

// 5 & 6. Sparkline preserveAspectRatio + flat series centering
const flatSpark = ctx.buildSparklineSvg([{ v: 50 }, { v: 50 }, { v: 50 }], 'v', 'var(--accent)');

// 7 & 8. Throughput cell 0/negative width & queue ratio negative clamp
const tpZero = ctx._buildThroughputCell(0, 100);
const tpNeg = ctx._buildThroughputCell(-12, 100);
const tpPos = ctx._buildThroughputCell(50, 100);
const qNeg = ctx._buildQueueRatioCell(-3, -2);

// 4, 9, 10. Topology SVG unique markers, edges after nodes, border anchoring, overlap clamp, truncation + title
const topoInstances = [
  { instance_id: 'inst-1', node_id: 'node-alpha-very-long-identifier-exceeding-limit', host_ip: '10.0.0.1', engine: 'vllm-super-long-engine-name-for-truncation', role: 'prefill', parallelism: { tp_size: 4 } },
  { instance_id: 'inst-2', node_id: 'node-beta', host_ip: '10.0.0.2', engine: 'sglang', role: 'decode', parallelism: { tp_size: 2 } },
];
const topoEdges = [
  { source_id: 'node-alpha-very-long-identifier-exceeding-limit', target_id: 'node-beta', verified: true },
  { source_id: 'inst-1', target_id: 'inst-2', verified: false },
];
const topoSvg1 = ctx._buildTopologyDiagramSvg(topoInstances, topoEdges);
const topoSvg2 = ctx._buildTopologyDiagramSvg(topoInstances, topoEdges);
const overlapAnchor = ctx._offTopoBoxAnchor(
  { x: 100, y: 100, left: 0, right: 200, top: 50, bottom: 150 },
  { x: 120, y: 100, left: 80, right: 160, top: 80, bottom: 120 }
);

// 3. Topology keyboard delegation (Enter, Space, and nested native button pass-through)
const mockContainer = {
  dataset: {},
  addEventListener: (ev, fn) => { listeners[ev] = fn; },
};
ctx._ensureOfflineTopologyDelegation(mockContainer);
let prevented = 0;
const makeEvent = (key, nodeId, nestedNative = false) => {
  const nodeEl = {
    tagName: 'g',
    getAttribute: (a) => (a === 'data-off-jump-node' ? nodeId : null),
    closest: (sel) => (sel.includes('data-off-jump-node') ? nodeEl : null),
  };
  return {
    key,
    target: Object.assign(new FakeElement(), {
      closest: (sel) => {
        if (nestedNative && sel.includes('button')) return { tagName: 'BUTTON' };
        if (sel.includes('data-off-jump-node')) return nodeEl;
        return null;
      },
    }),
    preventDefault: () => { prevented += 1; },
  };
};
if (listeners.keydown) {
  listeners.keydown(makeEvent('Enter', 'node-enter'));
  listeners.keydown(makeEvent(' ', 'node-space'));
  listeners.keydown(makeEvent('Enter', 'node-nested-btn', true));
  listeners.keydown(makeEvent('Tab', 'node-ignored'));
}

// 2. toggleInstanceSeries: empty batchId guard, A->B discard, and A->B->A stale seq discard
const makeBtn = (key, instId) => ({
  getAttribute: (name) => ({
    'data-expand-instance': key,
    'data-inst-id': instId,
    'data-svc-id': 'svc1',
    'data-node-id': 'node1',
    'data-role': 'unified',
  }[name] || ''),
});
(async () => {
  // (a) Empty batchId should not expand into permanent loading state
  ctx.offlineState.metrics.batchId = '';
  await ctx.toggleInstanceSeries(makeBtn('svc1|inst-empty|node1|unified', 'inst-empty'));
  const expandedOnEmpty = Boolean(ctx.offlineState.metrics.expanded['svc1|inst-empty|node1|unified']);

  // (b) A -> B switch discards stale A response
  ctx.offlineState.metrics.batchId = 'batch-A';
  const pAB = ctx.toggleInstanceSeries(makeBtn('svc1|inst-ab|node1|unified', 'inst-ab'));
  ctx.offlineState.metrics.batchId = 'batch-B';
  pendingA.shift()({ points: [{ ts: 1, output_tok_s: 120 }] });
  await pAB;
  const staleABWritten = Object.prototype.hasOwnProperty.call(
    ctx.offlineState.metrics.seriesCache,
    'svc1|inst-ab|node1|unified'
  );

  // (c) A -> B -> A switch discards first stale A response in favor of second A response
  ctx.offlineState.metrics.batchId = 'batch-A';
  const keyABA = 'svc1|inst-aba|node1|unified';
  const btnABA = makeBtn(keyABA, 'inst-aba');
  const p1 = ctx.toggleInstanceSeries(btnABA); // req #1 for batch-A
  // Collapse and re-expand (simulating A -> B -> A where new req #2 supersedes #1)
  ctx.offlineState.metrics.expanded[keyABA] = false;
  const p2 = ctx.toggleInstanceSeries(btnABA); // req #2 for batch-A
  const resolve1 = pendingA.shift();
  const resolve2 = pendingA.shift();
  resolve2({ points: [{ ts: 2, output_tok_s: 222 }] });
  await p2;
  resolve1({ points: [{ ts: 1, output_tok_s: 111 }] });
  await p1;
  const abaPoints = ctx.offlineState.metrics.seriesCache[keyABA].points;

  console.log(JSON.stringify({
    numChecks,
    chartNullHtml,
    diffNullHtml,
    flatSpark,
    tpZero,
    tpNeg,
    tpPos,
    qNeg,
    topoSvg1,
    topoSvg2,
    overlapAnchor,
    openedNodes,
    prevented,
    expandedOnEmpty,
    staleABWritten,
    abaPoints,
  }));
})();
"""
    res = _run_node(js)

    # [1] Strict numeric coercion
    nc = res["numChecks"]
    for k in ("nullVal", "undefVal", "emptyStr", "spaceStr", "boolTrue", "boolFalse", "nanVal", "infVal"):
        assert nc[k] is None, f"_offNum should reject {k}, got {nc[k]!r}"
    assert nc["zeroNum"] == 0
    assert nc["zeroStr"] == 0
    assert nc["negFloat"] == -3.5
    assert nc["fmtNsNull"] == "—"
    assert nc["fmtBytesEmpty"] == "0 B"
    assert nc["fmtNumBool"] == "—"
    assert "—" in nc["percentBarNull"] and "0.0%" not in nc["percentBarNull"]
    assert "—" in nc["radialNull"] and "0%" not in nc["radialNull"]
    assert "—" in nc["tempPillNull"] and "°C" not in nc["tempPillNull"]
    assert "—" in nc["tempPillEmpty"] and "°C" not in nc["tempPillEmpty"]
    assert "—" in nc["latencyNull"] and "0.0" not in nc["latencyNull"]
    assert "—" in nc["deltaNull"] and "+0" not in nc["deltaNull"]
    assert nc["deltaPctNull"] == "—"
    assert "均值 80% · 峰值 80%" in res["chartNullHtml"]
    assert "width:0.0%" in res["diffNullHtml"] and "NaN" not in res["diffNullHtml"]

    # [2] Stale async race & empty batchId guards
    assert res["expandedOnEmpty"] is False
    assert res["staleABWritten"] is False
    assert len(res["abaPoints"]) == 1 and res["abaPoints"][0]["output_tok_s"] == 222

    # [3] Topology keyboard delegation + nested native button pass-through
    assert res["openedNodes"] == ["node-enter", "node-space"]
    assert res["prevented"] == 2

    # [5] & [6] Sparkline preserveAspectRatio + flat centering (h=60 -> cy=30.0)
    flat = res["flatSpark"]
    assert 'preserveAspectRatio="xMidYMid meet"' in flat
    assert 'preserveAspectRatio="none"' not in flat
    assert 'cy="30.0"' in flat

    # [7] & [8] Throughput 0/neg width & queue negative clamping
    assert "width:0.0%" in res["tpZero"]
    assert "width:0.0%" in res["tpNeg"]
    assert "width:4.0%" not in res["tpZero"]
    assert "width:50.0%" in res["tpPos"]
    assert "width:-" not in res["qNeg"]

    # [4], [9], [10] Topology SVG markers, draw order, overlap clamp, truncation tooltips
    svg1, svg2 = res["topoSvg1"], res["topoSvg2"]
    m1 = set(re.findall(r'id="(off-topo-arrow-[vi]-\d+)"', svg1))
    m2 = set(re.findall(r'id="(off-topo-arrow-[vi]-\d+)"', svg2))
    assert len(m1) == 2 and len(m2) == 2 and m1.isdisjoint(m2)
    assert 'marker-end="url(#off-topo-arrow-v-' in svg1
    assert 'marker-end="url(#off-topo-arrow-i-' in svg1
    last_node_idx = svg1.rfind('class="off-topo-node-group"')
    first_edge_idx = svg1.find('class="off-topo-edge"')
    assert last_node_idx != -1 and first_edge_idx > last_node_idx
    assert "<title>node-alpha-very-long-identifier-exceeding-limit</title>" in svg1
    assert "…</text>" in svg1
    assert res["overlapAnchor"]["x"] == 120 and res["overlapAnchor"]["y"] == 100


def test_offline_dataviz_css_hygiene() -> None:
    """Verify CSS fixes for threshold tick overflow, topology edge pointer-events, and no duplicate/dead rules."""
    css = (WEB_UI / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"\.off-micro-track--thresh\s*\{[^}]*overflow:\s*visible", css)
    assert re.search(r"\.off-topo-edge\s*\{[^}]*pointer-events:\s*none", css)
    assert len(re.findall(r"(?m)^\.off-status-pill\s*\{", css)) == 1
    assert ".off-hw-metric" not in css
    assert len(re.findall(r"(?m)^\.off-numeric-table\s+th:", css)) == 1
