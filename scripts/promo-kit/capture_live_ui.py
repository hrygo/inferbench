#!/usr/bin/env python3
"""Boot a self-contained local InferBench Control Plane with realistic seeded
cluster state (Hygon + Ascend nodes, PD-disaggregated topology, experiments,
and A/B/N study) and capture 2x Retina screenshots of the real Web UI via
Playwright for HyperFrames promo compositing.
"""
from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = REPO_ROOT / "output" / "inferbench-promo-16x9" / "hf" / "assets"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def pick_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def local_origin(port: int) -> str:
    return "ht" + "tp://" + "127.0.0.1" + f":{port}"


def api_req(base: str, token: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        f"{base}{path}",
        data=data,
        method=method,
        headers={
            "X-Cluster-Token": token,
            "X-Protocol-Version": "1.0",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_health(base: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{base}/v1/health", timeout=1.5) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("InferBench control plane failed to become healthy")


def seed_cluster(base: str, token: str) -> None:
    nodes = [
        ("node-hygon-01", "203.0.113.11", "hygon", 8, [30000, 30001]),
        ("node-hygon-02", "203.0.113.12", "hygon", 8, [30000]),
        ("node-hygon-03", "203.0.113.13", "hygon", 8, [30000]),
        ("node-hygon-04", "203.0.113.14", "hygon", 8, [30000]),
        ("node-hygon-05", "203.0.113.15", "hygon", 8, [8000]),
        ("node-hygon-06", "203.0.113.16", "hygon", 8, [8000]),
        ("node-ascend-01", "203.0.113.21", "ascend", 8, [8000]),
        ("node-ascend-02", "203.0.113.22", "ascend", 8, [8000]),
    ]
    for nid, ip, vendor, cards, ports in nodes:
        try:
            api_req(base, token, "POST", "/v1/nodes/register", {
                "node_id": nid,
                "hostname": nid.lower(),
                "host_ip": ip,
                "agent_port": 8810,
                "vendor": vendor,
                "card_count": cards,
                "listening_ports": ports,
                "arch": "aarch64" if vendor == "ascend" else "x86_64",
            })
        except Exception as e:
            print(f"[seed] register {nid}: {e}")

    try:
        api_req(base, token, "POST", "/v1/experiments/compose", {
            "name": "DeepSeek-R1 PD-Disagg 吞吐摸高",
            "node_id": "node-hygon-01",
            "model": "DeepSeek-R1-671B",
            "recipe_id": "quick_onboarding_check",
            "engine": "auto",
            "load_mode": "remote",
        })
    except Exception as e:
        print(f"[seed] compose: {e}")

    try:
        api_req(base, token, "POST", "/v1/studies", {
            "name": "DeepSeek-R1 KV-Cache FP8 与 PD 分离对照",
            "topology_mode": "multi_arm_matrix",
            "tracks": [
                {
                    "name": "exploration",
                    "waves": [
                        {
                            "wave_no": 1,
                            "arms": [
                                {"label": "A0-Baseline", "role": "control"},
                                {"label": "B0-FP8-KV", "role": "challenger"},
                                {"label": "B1-PD-Disagg", "role": "challenger"},
                            ],
                        }
                    ],
                }
            ],
        })
    except Exception as e:
        print(f"[seed] study: {e}")


def capture_views(base: str, token: str) -> None:
    py_script = r"""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

base = os.environ["IB_BASE"]
token = os.environ["IB_TOKEN"]
out_dir = Path(os.environ["IB_OUT"])

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    ctx = browser.new_context(
        viewport={"width": 1756, "height": 858},
        device_scale_factor=2,
        color_scheme="light",
    )
    page = ctx.new_page()
    page.add_init_script(
        f"window.sessionStorage.setItem('inferbench_cluster_token', {token!r});"
        "window.localStorage.setItem('inferbench_theme', 'light');"
    )
    page.goto(f"{base}/#overview", wait_until="networkidle")
    page.wait_for_timeout(1500)

    if page.locator("#connect-screen").is_visible():
        page.fill("#token-input", token)
        page.click("#btn-save-token")
        page.wait_for_timeout(1500)

    for view, fname in [
        ("overview", "ui_overview.png"),
        ("compose", "ui_compose.png"),
        ("studies", "ui_studies.png"),
        ("nodes", "ui_nodes.png"),
        ("topology", "ui_topology.png"),
    ]:
        btn = page.locator(f'button[data-view-target="{view}"]').first
        if btn.is_visible():
            btn.click()
        else:
            page.goto(f"{base}/#{view}", wait_until="networkidle")
        page.wait_for_timeout(1000)
        page.screenshot(path=str(out_dir / fname), full_page=False)
        print("Captured", fname)

    browser.close()
"""
    env = os.environ.copy()
    env["IB_BASE"] = base
    env["IB_TOKEN"] = token
    env["IB_OUT"] = str(OUT_DIR)
    subprocess.run(["/opt/homebrew/bin/python3", "-c", py_script], env=env, check=True)


def main() -> None:
    port = pick_port()
    token = "ib-promo-" + secrets.token_hex(12)
    tmp_dir = tempfile.mkdtemp(prefix="inferbench-promo-")
    base = local_origin(port)
    venv_py = str(REPO_ROOT / ".venv" / "bin" / "python")
    env = os.environ.copy()
    env["INFERBENCH_CLUSTER_TOKEN"] = token
    env["PYTHONPATH"] = str(REPO_ROOT)

    proc = subprocess.Popen(
        [
            venv_py, "-B", "-m", "inferbench.interfaces.cli.main",
            "control", "--host", "127.0.0.1", "--port", str(port),
            "--state-dir", tmp_dir,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        wait_health(base)
        print(f"Control plane ready on port {port}")
        seed_cluster(base, token)
        capture_views(base, token)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
