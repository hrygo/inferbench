"""Regression tests for single-primary CTA deduplication across Overview, Runs, and Studies."""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


class TestWebUiPrimaryCtaDedup(unittest.TestCase):
    def test_static_header_primary_starts_hidden_and_hero_uses_unified_copy(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        header_btn = re.search(r'<button[^>]*id="btn-header-primary"[^>]*>', html)
        self.assertIsNotNone(header_btn)
        assert header_btn is not None
        self.assertIn("hidden", header_btn.group(0))

        hero_actions = re.search(
            r'<div class="hero-actions" id="overview-hero-actions">(.*?)</div>',
            html,
            re.S,
        )
        self.assertIsNotNone(hero_actions)
        assert hero_actions is not None
        self.assertIn("单次压测", hero_actions.group(1))
        self.assertNotIn("新建实验", hero_actions.group(1))

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_overview_recent_empty_card_omits_duplicate_compose_button(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const makeEl = () => ({
  hidden: false, innerHTML: "", textContent: "", style: { setProperty() {} },
  setAttribute() {}, classList: { toggle() {} },
});
const ui = {
  overviewHero: makeEl(), overviewHeroBadge: makeEl(), overviewHeroTitle: makeEl(),
  overviewHeroSub: makeEl(), overviewHeroActions: makeEl(), overviewCapacityLabel: makeEl(),
  overviewCapacityFill: makeEl(), overviewCapacityRing: makeEl(), overviewHeroPercent: makeEl(),
  overviewHeroRingCaption: makeEl(), overviewRecent: makeEl(), overviewFleetNote: makeEl(),
  overviewFleet: makeEl(), navRunsBadge: makeEl(), navNodesBadge: makeEl(),
};
const context = {
  console, Number, Math, String, Array, Object, Boolean,
  ui,
  state: {
    health: { runtime_mode: "online" },
    nodes: [{ node_id: "node-1", status: "online", card_count: 8, vendor: "hygon" }],
    experiments: [],
  },
  $: () => null,
  esc: (v) => String(v == null ? "" : v),
  iconSvg: () => "<svg></svg>",
  overviewEmptySvg: () => "<svg></svg>",
  vendorLabel: (v) => String(v || ""),
  nodeBadge: (s) => "<span>" + s + "</span>",
  expBadge: (s) => "<span>" + s + "</span>",
  formatDateTime: (v) => String(v || ""),
  countExperiments: () => ({ all: 0, draft: 0, running: 0, completed: 0, failed: 0, aborted: 0 }),
  sortExperiments: (list) => list,
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), context);
vm.runInContext("renderOverview();", context);
if (!ui.overviewHeroActions.innerHTML.includes("单次压测")) {
  throw new Error("ready hero must keep primary compose CTA: " + ui.overviewHeroActions.innerHTML);
}
if (ui.overviewRecent.innerHTML.includes('data-view-target="compose"')) {
  throw new Error("empty overview recent card must not duplicate compose button: " + ui.overviewRecent.innerHTML);
}
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "overview_cta_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-workspace.js")],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "OK")


if __name__ == "__main__":
    unittest.main()
