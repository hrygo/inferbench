"""Regression: `inferbench doctor` accepts the live health payload and detected toolchains."""

from __future__ import annotations

import contextlib
import io
import json


def test_doctor_strict_passes_with_live_health_shape_and_detected_toolchains(monkeypatch, tmp_path):
    from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain, ToolAvailability
    from inferbench.domain.models import LoadGenEngine
    from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient
    from inferbench.interfaces.cli.main import main as cli_main

    monkeypatch.setattr(
        ControlPlaneHttpClient,
        "health",
        lambda self: {"status": "ok", "version": "0.1.0", "protocol_version": "1.0", "node_count": 0},
    )
    monkeypatch.setattr(ControlPlaneHttpClient, "list_nodes", lambda self: [])
    monkeypatch.setattr(
        ExternalToolchain,
        "detect",
        lambda self, runner, *, refresh=False: {
            LoadGenEngine.EVALSCOPE: ToolAvailability(
                engine=LoadGenEngine.EVALSCOPE,
                available=True,
                version="1.16.0",
                source="bundled",
                executable=("/bin/true",),
            )
        },
    )

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli_main([
            "doctor",
            "--control-url", "http://127.0.0.1:8800",
            "--cluster-token", "tok",
            "--env-file", str(tmp_path / "missing.env"),
            "--strict",
        ])
    report = json.loads(buf.getvalue())
    by_name = {check["check"]: check for check in report["checks"]}
    assert rc == 0
    assert report["overall"] == "PASS"
    assert by_name["control_plane"]["status"] == "PASS"
    assert by_name["external_toolchains"]["status"] == "PASS"
    assert by_name["external_toolchains"]["detail"]["available"] == ["evalscope"]
