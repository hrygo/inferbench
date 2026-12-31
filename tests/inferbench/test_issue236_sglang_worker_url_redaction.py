"""Regression tests for Issue #236: preserve SGLang worker URL port@dp_rank during redaction."""

from __future__ import annotations

import pytest

from inferbench.adapters.collectors.host_psutil import redact_cmdline
from inferbench.domain.policies import redact_text, scan_text_for_secrets


def _dsn(scheme: str, authority: str, tail: str = "") -> str:
    return f"{scheme}://{authority}{tail}"


@pytest.mark.parametrize(
    "worker_url",
    [
        _dsn("http", "198.51.100.10:8000@0"),
        _dsn("http", "198.51.100.10:30001@15"),
        _dsn("http", "198.51.100.10:8000@0", "/"),
        _dsn("http", "198.51.100.10:8000@2", "/metrics"),
        _dsn("https", "worker-0.sglang.svc.example.invalid:8080@3"),
        _dsn("http", "sglang-worker-0:30000@7"),
        _dsn("http", "localhost:8000@1"),
        _dsn("http", "[::1]:8000@0"),
        _dsn("https", "[2001:db8::10]:30000@7"),
        "-" + _dsn("http", "198.51.100.10:8000@0"),
    ],
)
def test_sglang_dp_worker_urls_preserve_port_and_pass_secret_scan(worker_url: str) -> None:
    assert redact_text(worker_url) == worker_url
    assert scan_text_for_secrets(worker_url) == []


def test_sglang_router_cmdline_and_structured_lists_preserve_worker_ports() -> None:
    u0 = _dsn("http", "198.51.100.10:8000@0")
    u1 = _dsn("http", "198.51.100.10:8000@1")
    u2 = _dsn("http", "198.51.100.11:30001@15")

    argv = [
        "python3",
        "-m",
        "sglang_router.launch_router",
        "--worker-urls",
        u0,
        u1,
        u2,
        "--api-key",
        "sk-abcdefghijklmnopqrstuvwxyz123456",
    ]
    redacted_cmd = redact_cmdline(argv)
    assert u0 in redacted_cmd
    assert u1 in redacted_cmd
    assert u2 in redacted_cmd
    joined_cmd = " ".join(redacted_cmd)
    assert "sk-abcdefghijklmnopqrstuvwxyz123456" not in joined_cmd
    assert scan_text_for_secrets(joined_cmd) == []

    for wrapped in (
        f'["{u0}", "{u1}", "{u2}"]',
        f"('{u0}', '{u1}')",
        f"--worker-urls={u0},{u1};{u2}",
    ):
        assert redact_text(wrapped) == wrapped
        assert scan_text_for_secrets(wrapped) == []


@pytest.mark.parametrize(
    ("raw_dsn", "expected_redacted"),
    [
        (
            _dsn("http", "admin:8000@198.51.100.10:8000"),
            _dsn("http", "admin:***REDACTED***@198.51.100.10:8000"),
        ),
        (
            _dsn("http", "admin:8000@198.51.100.10:8000@0"),
            _dsn("http", "admin:***REDACTED***@198.51.100.10:8000@0"),
        ),
        (
            _dsn("http", "user:8000@localhost"),
            _dsn("http", "user:***REDACTED***@localhost"),
        ),
        (
            _dsn("http", "admin:8000@0"),
            _dsn("http", "admin:***REDACTED***@0"),
        ),
        (
            _dsn("https", "root:12345@2130706433"),
            _dsn("https", "root:***REDACTED***@2130706433"),
        ),
        (
            _dsn("http", "token:9999@123456"),
            _dsn("http", "token:***REDACTED***@123456"),
        ),
        (
            "-" + _dsn("http", "user:secret@198.51.100.10:8000"),
            "-" + _dsn("http", "user:***REDACTED***@198.51.100.10:8000"),
        ),
        (
            "--" + _dsn("http", "user:8000@localhost"),
            "--" + _dsn("http", "user:***REDACTED***@localhost"),
        ),
        (
            "+" + _dsn("https", "admin:secret@db.example.invalid:5432"),
            "+" + _dsn("https", "admin:***REDACTED***@db.example.invalid:5432"),
        ),
        (
            _dsn("http", "user:secret@0"),
            _dsn("http", "user:***REDACTED***@0"),
        ),
        (
            _dsn("http", "user:99999@0"),
            _dsn("http", "user:***REDACTED***@0"),
        ),
        (
            _dsn("http", "user:0000@0"),
            _dsn("http", "user:***REDACTED***@0"),
        ),
        (
            _dsn("http", ":8000@0"),
            _dsn("http", ":***REDACTED***@0"),
        ),
        (
            _dsn("postgresql", "user:123456@db.example.invalid:5432", "/app"),
            _dsn("postgresql", "user:***REDACTED***@db.example.invalid:5432", "/app"),
        ),
        (
            _dsn("postgresql", "dbuser:8000@0"),
            _dsn("postgresql", "dbuser:***REDACTED***@0"),
        ),
        (
            _dsn("redis", ":1234@127.0.0.1:6379", "/0"),
            _dsn("redis", ":***REDACTED***@127.0.0.1:6379", "/0"),
        ),
    ],
)
def test_real_credentials_including_numeric_decimal_ip_and_leading_dash_passwords_are_redacted(
    raw_dsn: str,
    expected_redacted: str,
) -> None:
    assert "dsn_password" in scan_text_for_secrets(raw_dsn)
    cleaned = redact_text(raw_dsn)
    assert cleaned == expected_redacted
    assert scan_text_for_secrets(cleaned) == []
    assert redact_text(cleaned) == expected_redacted
