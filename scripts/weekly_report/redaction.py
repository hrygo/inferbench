"""Pure stdlib redaction, fail-closed leak scanning, ISO-week window, and coercion helpers."""

from __future__ import annotations

import ipaddress
import json
import math
import re
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

# Default reporting timezone is Asia/Shanghai (UTC+8), matching team week boundaries.
DEFAULT_TZ = timezone(timedelta(hours=8))

_NS_PER_SEC = 1_000_000_000

_RFC5737_NETS = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("openai_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("inferbench_token", re.compile(r"\bib_[A-Za-z0-9_-]{16,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+(?!\*\*\*|\[REDACTED\])[A-Za-z0-9._~+/=-]{12,}")),
    (
        "cluster_token",
        re.compile(r"(?i)(X-Cluster-Token[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*|REDACTED|\[REDACTED\])([^\"'\s,}\]]{8,})"),
    ),
    (
        "url_query_secret",
        re.compile(
            r"(?i)([?&](?:ticket|token|api[_-]?key|access[_-]?token|auth[_-]?token|cluster[_-]?token)=)"
            r"(?!\*\*\*|\[REDACTED\])[^&#\s\"']{4,}"
        ),
    ),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|HF_TOKEN|SECRET_KEY|"
            r"SSH_PASSWORD|PASSWORD|PASSWD|CLUSTER_TOKEN|DATABASE_URL))\b[\"']?\s*[:=]\s*[\"']?"
            r"(?!\*\*\*|REDACTED|\[REDACTED\]|null|\"\"|''|\s*$)"
            r"(?:postgres(?:ql)?://[^/\s:@]+:[^/\s@]+@|[A-Za-z0-9._~+/=-]{8,})"
        ),
    ),
    ("dsn_password", re.compile(r"://[^/\s:@]+:(?!\*\*\*|\[REDACTED\])[^/\s@]{4,}@")),
)

_SECRET_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:api[_-]?key|authorization|bearer|password|passwd|ssh[_-]?password|secret|"
    r"credential|private[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"session[_-]?token|cluster[_-]?token|database[_-]?url|dsn|cookie|signing[_-]?key)(?:$|[^a-z0-9])"
)

_BENIGN_TOKEN_KEYS = frozenset(
    {
        "maxtokens",
        "prompttokens",
        "completiontokens",
        "totaltokens",
        "inputtokens",
        "outputtokens",
        "cachedtokens",
        "generationtokens",
        "reasoningtokens",
        "avgtokens",
        "avgtokencount",
        "tokencount",
        "tokeneventszerocount",
        "tokenizers",
        "speculativenumdrafttokens",
        "engineprompttokenstotal",
        "enginegenerationtokenstotal",
        "enginecachedtokenstotal",
        "engineprompttokensdelta",
        "enginegenerationtokensdelta",
        "enginehicachehostusedtokens",
        "enginehicacheloadbacktokenstotal",
        "prompttokenstotal",
        "generationtokenstotal",
        "cachedtokenstotal",
        "totaltokenstotal",
        "totalprompttokens",
        "totalgenerationtokens",
        "totalcachedtokens",
        "totaltokensall",
    }
)

FORBIDDEN_TRACE_BODY_KEYS = frozenset(
    {
        "prompt",
        "raw_prompt",
        "messages",
        "prompt_text",
        "input_text",
        "response_text",
    }
)

_IPV4_RE = re.compile(r"(?<![A-Za-z0-9.])(\d{1,3}(?:\.\d{1,3}){3})(?![A-Za-z0-9.])")
_IPV6_ULA_RE = re.compile(r"(?<![A-Za-z0-9:])(f[cd][0-9a-f]{2}:[0-9a-f:]{2,})(?![A-Za-z0-9:])", re.IGNORECASE)
_LOCAL_PATH_RE = re.compile(
    r"(?i)(?:file://|(?<![\w:</])(?:/(?:Users|home|root|var|tmp|private|opt|mnt)/|[A-Za-z]:\\)[^\s\"']+)"
)
_WEEK_RE = re.compile(r"^(\d{4})-W(0[1-9]|[1-4]\d|5[0-3])$")
_URL_HOST_RE = re.compile(r"(https?://)([^/\s:@?#]+)(:\d+)?")


def _replace_non_doc_ipv4(match: re.Match[str]) -> str:
    raw = match.group(1)
    try:
        addr = ipaddress.IPv4Address(raw)
    except ValueError:
        return raw
    if addr == ipaddress.IPv4Address("127.0.0.1"):
        return raw
    if any(addr in net for net in _RFC5737_NETS):
        return raw
    return "<redacted-ip>"


def _redact_url_host(match: re.Match[str]) -> str:
    scheme, host, port = match.group(1), match.group(2), match.group(3) or ""
    low = host.lower()
    if low in {"localhost", "127.0.0.1", "example.invalid", "github.com", "api.github.com"}:
        return match.group(0)
    if low.endswith(".example.invalid") or low == "<redacted-ip>":
        return match.group(0)
    try:
        addr = ipaddress.IPv4Address(host)
        if addr == ipaddress.IPv4Address("127.0.0.1") or any(addr in net for net in _RFC5737_NETS):
            return match.group(0)
        return f"{scheme}<redacted-ip>{port}"
    except ValueError:
        if "." not in low or low.endswith((".local", ".internal", ".corp", ".lan")):
            return f"{scheme}<redacted-host>{port}"
        return match.group(0)


def redact_text(text: str) -> str:
    """Redact credentials, non-example IPv4/ULA IPv6 literals, and internal URLs from text."""
    out = text
    for name, pat in _SECRET_PATTERNS:
        if name == "private_key":
            out = pat.sub("[REDACTED_PRIVATE_KEY]", out)
        elif name in {"cluster_token", "url_query_secret"}:
            out = pat.sub(r"\1[REDACTED]", out)
        elif name == "kv_secret":
            out = pat.sub(r"\1=[REDACTED]", out)
        elif name == "dsn_password":
            out = re.sub(r"(://[^/\s:@]+:)(?!\*\*\*|\[REDACTED\])[^/\s@]{4,}(@)", r"\1[REDACTED]\2", out)
        else:
            out = pat.sub("[REDACTED]", out)
    out = _URL_HOST_RE.sub(_redact_url_host, out)
    out = _IPV4_RE.sub(_replace_non_doc_ipv4, out)
    out = _IPV6_ULA_RE.sub("<redacted-ip>", out)
    return out


def sanitize_value(value: Any, *, drop_forbidden_keys: bool = True) -> Any:
    """Recursively sanitize mappings/lists/strings for safe offline report artifacts."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        clean: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            low = ks.lower()
            if drop_forbidden_keys and low in FORBIDDEN_TRACE_BODY_KEYS:
                continue
            norm = re.sub(r"[^a-z0-9]", "", low)
            if norm not in _BENIGN_TOKEN_KEYS and _SECRET_KEY_RE.search(ks) and v not in (None, "", [], {}):
                clean[ks] = "[REDACTED]"
            else:
                clean[ks] = sanitize_value(v, drop_forbidden_keys=drop_forbidden_keys)
        return clean
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item, drop_forbidden_keys=drop_forbidden_keys) for item in value]
    return value


def scan_for_leaks(value: Any, path: str = "$") -> list[str]:
    """Fail-closed scanner returning residual secrets, raw body keys, or non-doc IP literals."""
    findings: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            ks = str(k)
            low = ks.lower()
            cur = f"{path}.{ks}"
            if low in FORBIDDEN_TRACE_BODY_KEYS and v not in (None, "", [], {}):
                findings.append(f"FORBIDDEN_BODY_KEY:{cur}")
            norm = re.sub(r"[^a-z0-9]", "", low)
            if norm not in _BENIGN_TOKEN_KEYS and _SECRET_KEY_RE.search(ks) and v not in (
                None,
                "",
                [],
                {},
                "[REDACTED]",
                "***REDACTED***",
            ):
                findings.append(f"SECRET_KEY:{cur}")
            findings.extend(scan_for_leaks(v, cur))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            findings.extend(scan_for_leaks(item, f"{path}[{idx}]"))
    elif isinstance(value, str):
        for name, pat in _SECRET_PATTERNS:
            if pat.search(value):
                findings.append(f"SECRET_PATTERN:{name}:{path}")
        for match in _IPV4_RE.finditer(value):
            if _replace_non_doc_ipv4(match) == "<redacted-ip>":
                findings.append(f"NON_DOC_IPV4:{path}")
                break
        if _IPV6_ULA_RE.search(value):
            findings.append(f"NON_DOC_IPV6:{path}")
    return findings


def find_local_paths(value: Any, path: str = "$") -> list[str]:
    """Detect local filesystem path literals that should not leave the workstation."""
    hits: list[str] = []
    if isinstance(value, Mapping):
        for k, v in value.items():
            hits.extend(find_local_paths(v, f"{path}.{k}"))
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            hits.extend(find_local_paths(item, f"{path}[{idx}]"))
    elif isinstance(value, str) and _LOCAL_PATH_RE.search(value):
        hits.append(f"LOCAL_PATH:{path}")
    return hits


def parse_iso_dt(raw: str | None) -> datetime | None:
    """Parse ISO-8601 timestamps (including trailing Z) into timezone-aware datetimes."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def ns_to_utc_dt(ts_ns: Any) -> datetime | None:
    """Convert Unix epoch nanoseconds into a timezone-aware UTC datetime."""
    val = opt_int(ts_ns)
    if val is None or val <= 0:
        return None
    return datetime.fromtimestamp(val / _NS_PER_SEC, tz=timezone.utc)


def resolve_week_window(
    *,
    week: str | None = None,
    since: str | None = None,
    until: str | None = None,
    tz: timezone = DEFAULT_TZ,
) -> tuple[str, datetime, datetime]:
    """Resolve [start_utc, end_utc) for an ISO week (default UTC+8) or explicit bounds."""
    if week:
        m = _WEEK_RE.fullmatch(week.strip())
        if not m:
            raise ValueError(f"Invalid --week format {week!r}; expected YYYY-Www (e.g. 2026-W52)")
        year, wk = int(m.group(1)), int(m.group(2))
        start_local = datetime.fromisocalendar(year, wk, 1).replace(tzinfo=tz)
        end_local = start_local + timedelta(days=7)
        return week.strip(), start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
    if since and until:
        s_dt = parse_iso_dt(since)
        e_dt = parse_iso_dt(until)
        if not s_dt or not e_dt or e_dt <= s_dt:
            raise ValueError("Invalid --since/--until window; require valid ISO timestamps with until > since")
        iso = s_dt.astimezone(tz).isocalendar()
        return f"{iso.year}-W{iso.week:02d}", s_dt.astimezone(timezone.utc), e_dt.astimezone(timezone.utc)
    now_local = datetime.now(tz)
    iso = now_local.isocalendar()
    start_local = datetime.fromisocalendar(iso.year, iso.week, 1).replace(tzinfo=tz)
    end_local = start_local + timedelta(days=7)
    return f"{iso.year}-W{iso.week:02d}", start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def in_window(raw_ts: str | None, start_utc: datetime, end_utc: datetime) -> bool:
    """Return True if an ISO timestamp falls inside [start_utc, end_utc)."""
    dt = parse_iso_dt(raw_ts)
    if dt is None:
        return False
    dt_utc = dt.astimezone(timezone.utc)
    return start_utc <= dt_utc < end_utc


def dt_in_window(dt_utc: datetime | None, start_utc: datetime | None, end_utc: datetime | None) -> bool:
    """Return True if a UTC datetime is inside [start_utc, end_utc) (or window is unset)."""
    if not start_utc or not end_utc:
        return True
    if dt_utc is None:
        return False
    return start_utc <= dt_utc < end_utc


def opt_float(val: Any) -> float | None:
    """Parse finite numeric values as float; keep blanks/booleans/NaN strictly as None."""
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def opt_int(val: Any) -> int | None:
    """Parse finite numeric values as int; keep blanks/booleans/NaN strictly as None."""
    num = opt_float(val)
    return int(round(num)) if num is not None else None


def parse_json_field(raw: Any, fallback: Any) -> Any:
    """Decode JSON-encoded SQLite column values safely without raising."""
    if raw is None:
        return fallback
    if isinstance(raw, type(fallback)):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return fallback
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, type(fallback)) else fallback
        except (TypeError, ValueError):
            return fallback
    return fallback
