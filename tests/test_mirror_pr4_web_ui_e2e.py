"""PR-4 Web UI & E2E acceptance tests: E-01, E-02, E-03."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB_UI_DIR = Path(__file__).resolve().parents[1] / "inferbench" / "interfaces" / "web_ui"


def _read_ui(name: str) -> str:
    return (WEB_UI_DIR / name).read_text(encoding="utf-8")


def test_e01_offline_dual_machine_landing_and_hero() -> None:
    """E-01: B-machine offline mode lands on #offline?tab=import (empty) or #offline?tab=history (with batch),
    Overview Hero shows active mirror batch and hides SSH deploy/bootstrap."""
    workspace_js = _read_ui("app-workspace.js")
    html = _read_ui("index.html")

    # 1. Offline mode routing in attemptConnect
    assert 'runtime_mode' in workspace_js
    assert 'offlineLandingTab = health && health.active_mirror_batch ? "history" : "import"' in workspace_js
    assert 'navigateToOffline({ tab: offlineLandingTab })' in workspace_js

    # 2. Overview Hero offline branch renders active mirror batch without SSH deploy
    assert 'if (isOfflineMode)' in workspace_js
    assert 'data-hero-action="offline-import"' in workspace_js
    assert 'data-hero-action="offline-history"' in workspace_js
    assert '导入首份集群运行镜像包' in workspace_js

    # 3. Sidebar includes #offline navigation item
    assert 'data-view-target="offline"' in html
    assert 'id="view-offline"' in html
    assert 'app-offline.js' in html
    assert not (WEB_UI_DIR / "app-export.js").exists()

    # 4. Offline JS syntax validation (if node is installed)
    node = shutil.which("node")
    if node:
        for fn in ["app-offline.js", "app-workspace.js", "app-runs.js", "app-runs-helpers.js", "app.js"]:
            res = subprocess.run([node, "--check", str(WEB_UI_DIR / fn)], capture_output=True, text=True)
            assert res.returncode == 0, f"{fn} syntax error: {res.stderr}"


def test_e02_offline_export_four_modes_capsules_and_quick_cta() -> None:
    """E-02: #offline Export tab has 4 orthogonal scenario cards, clickable default capsules jumping
    to Step 2/3 controls, and primary CTA skipping Step 2/3."""
    html = _read_ui("index.html")
    offline_js = _read_ui("app-offline.js")

    # 4 orthogonal scenario cards
    for mode in ("recent_or_all", "studies", "experiments", "cluster_metrics_only"):
        assert f'data-mirror-mode="{mode}"' in html

    # Clickable default-convention summary capsules jumping to Step 2/3 controls
    assert 'id="offline-cap-cluster"' in html and 'data-cap-jump="offline-opt-cluster"' in html
    assert 'id="offline-cap-metrics"' in html and 'data-cap-jump="offline-opt-granularity"' in html
    assert 'id="offline-cap-redact"' in html and 'data-cap-jump="offline-opt-redact"' in html
    assert 'id="offline-cap-profile"' in html and 'data-cap-jump="offline-opt-profile"' in html
    assert 'id="offline-export-advanced"' in html

    # Primary CTA skipping Step 2/3
    assert 'id="btn-offline-export-now"' in html
    assert '立即打包导出' in html
    assert '/v1/mirrors/export?async=true' in offline_js

    # Zero legacy /v1/exports references across entire web_ui
    for js_file in WEB_UI_DIR.glob("*.js"):
        txt = js_file.read_text(encoding="utf-8")
        assert "/v1/exports" not in txt, f"Legacy /v1/exports still referenced in {js_file.name}"
        assert "include_handback_compat" not in txt, f"Legacy handback_compat in {js_file.name}"


def test_e03_sticky_banner_instance_metrics_pagination_mobile_tabbar_and_clean_runs_topbar() -> None:
    """E-03: Sticky Mirror Banner batch switcher, paginated sortable instance metrics with lazy SVG
    series expand, mobile tabbar <= 5 tabs, and zero standalone import/export buttons on runs top bar."""
    html = _read_ui("index.html")
    offline_js = _read_ui("app-offline.js")
    metrics_js = _read_ui("app-offline-metrics.js")
    readonly_js = _read_ui("app-offline-readonly.js")

    # 1. Sticky Mirror Banner + batch switcher
    assert 'id="mirror-context-banner"' in html
    assert 'id="mirror-banner-batch-select"' in html
    assert '/v1/mirrors/batches/' in offline_js and '/activate' in offline_js

    # 2. Backend-paginated sortable instance metrics + lazy-loaded SVG series
    assert 'id="offline-instance-tbody"' in html
    assert 'id="offline-metrics-sort"' in html
    assert 'id="btn-offline-metrics-prev"' in html
    assert 'id="btn-offline-metrics-next"' in html
    assert '/metrics/instances?' in offline_js
    assert '/series?' in metrics_js
    assert 'buildSparklineSvg' in metrics_js
    assert 'data-expand-instance' in metrics_js
    # Centralized read-only views live inside the single #offline workspace.
    for token in ('data-offline-detail-tab="nodes"', 'data-offline-detail-tab="services"', 'data-offline-detail-tab="topology"', 'data-offline-detail-tab="compare"', 'id="offline-nodes-table-body"', 'id="offline-services-table-body"', 'id="offline-topology-content"', 'id="offline-compare-result"'):
        assert token in html, token
    assert 'wireOfflineReadonlyUi' in readonly_js

    # 2b. Contract guard: sort options, summary row columns, and sparkline series keys match backend.
    from inferbench.adapters.export.cluster_metrics_io import SUMMARY_CSV_COLUMNS, _project_series_point
    from inferbench.adapters.storage.offline_snapshot_store import INSTANCE_METRICS_SORT_WHITELIST

    sort_select = re.search(r'<select id="offline-metrics-sort"[^>]*>(.*?)</select>', html, re.S)
    assert sort_select is not None
    sort_values = re.findall(r'<option value="([^"]+)"', sort_select.group(1))
    assert sort_values
    for val in sort_values:
        assert val in INSTANCE_METRICS_SORT_WHITELIST, f"Invalid sort option {val!r} not in INSTANCE_METRICS_SORT_WHITELIST"
    summary_cols = set(SUMMARY_CSV_COLUMNS)
    for field in re.findall(r'\brow\.([a-z0-9_]+)\b', metrics_js):
        assert field in summary_cols, f"Unknown summary column row.{field} in app-offline-metrics.js"
    series_keys = set(_project_series_point({"ts_ns": 0}).keys())
    for field in re.findall(r'_buildSparklineCard\(\s*series\.points\s*,\s*"([^"]+)"', metrics_js):
        assert field in series_keys, f"Unknown series key {field!r} in app-offline-metrics.js"

    # 3. Mobile tabbar has <= 5 tabs and includes offline
    m = re.search(r'<nav class="mobile-tabbar"[^>]*>(.*?)</nav>', html, re.S)
    assert m is not None
    tabs = re.findall(r'class="mobile-tab[^"]*"[^>]*data-view-target="([^"]+)"', m.group(1))
    assert len(tabs) <= 5, f"Expected <= 5 mobile tabs, got {len(tabs)}: {tabs}"
    assert "offline" in tabs

    # 4. Runs top bar has zero standalone import/export buttons and #batch-export-dialog is removed
    assert 'id="btn-import-snapshot"' not in html
    assert 'id="btn-export-all"' not in html
    assert 'id="batch-export-dialog"' not in html
    assert 'id="btn-batch-export-modal"' not in html
    # Batch selection bar redirects to #offline?tab=export&preset=selected
    assert 'id="btn-batch-export-selected"' in html
    assert 'navigateToOffline({ tab: "export", preset: "selected" })' in offline_js


def test_e01_e03_live_fastapi_offline_mode_health_and_ui_serving(tmp_path: Path) -> None:
    """Live FastAPI check: --offline runtime_mode exposes active_mirror_batch on /v1/health and serves index.html + app-offline.js."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from inferbench.interfaces.control_api.app import create_control_fastapi_app
    from inferbench.interfaces.control_api.service import ControlPlaneService

    svc = ControlPlaneService(state_dir=tmp_path / "offline_state", runtime_mode="offline")
    app = create_control_fastapi_app(svc)
    client = TestClient(app)

    # 1. Health reports runtime_mode=offline and active_mirror_batch=None before import
    h = client.get("/v1/health").json()
    assert h["runtime_mode"] == "offline"
    assert h["active_mirror_batch"] is None

    # 2. Static UI serves updated index.html and app-offline.js (and 404s deleted app-export.js)
    r_html = client.get("/")
    assert r_html.status_code == 200
    assert "mirror-context-banner" in r_html.text
    assert "app-offline.js" in r_html.text

    r_js = client.get("/app-offline.js")
    assert r_js.status_code == 200
    assert "wireOfflineMirrorEvents" in r_js.text

    r_old = client.get("/app-export.js")
    assert r_old.status_code == 404
