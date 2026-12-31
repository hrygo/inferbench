#!/usr/bin/env python3
"""RBAC-free Headless Service DNS -> sglang-router dynamic worker sync sidecar.

Python 3 stdlib only. Resolves a Kubernetes Headless Service DNS name (A records of
Ready worker Pods) and reconciles the active worker pool on a co-located sglang-router
via its HTTP management API.

Supports both modern REST endpoints (/workers) and legacy endpoints
(/list_workers, /add_worker, /remove_worker), and normalizes --dp-aware rank suffixes
(e.g., http://10.0.0.1:8000@0 -> http://10.0.0.1:8000) before diffing.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

LOG = logging.getLogger("dns-worker-sync")
_DP_RANK_SUFFIX_RE = re.compile(r"@\d+$")


def normalize_worker_url(raw_url: str) -> str:
    """Strip trailing slashes and --dp-aware '@<rank>' suffixes to get base Pod URL."""
    cleaned = raw_url.strip().rstrip("/")
    cleaned = _DP_RANK_SUFFIX_RE.sub("", cleaned)
    return cleaned.rstrip("/")


def resolve_headless_workers(
    dns_name: str,
    worker_port: int,
    scheme: str = "http",
) -> set[str]:
    """Resolve IPv4 A records for a Kubernetes Headless Service into base worker URLs."""
    try:
        infos = socket.getaddrinfo(dns_name, worker_port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        LOG.warning("DNS lookup failed for %s: %s", dns_name, exc)
        return set()
    urls: set[str] = set()
    for _family, _socktype, _proto, _canonname, sockaddr in infos:
        ip = sockaddr[0]
        urls.add(f"{scheme}://{ip}:{worker_port}")
    return urls


def _http_call(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> tuple[int, str]:
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def parse_worker_list(body_text: str) -> set[str]:
    """Extract normalized base worker URLs from /workers or /list_workers JSON responses."""
    try:
        parsed = json.loads(body_text)
    except json.JSONDecodeError:
        return set()

    raw_urls: list[str] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, str):
                raw_urls.append(item)
            elif isinstance(item, dict) and isinstance(item.get("url"), str):
                raw_urls.append(item["url"])
    elif isinstance(parsed, dict):
        for key in ("workers", "urls", "data"):
            val = parsed.get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        raw_urls.append(item)
                    elif isinstance(item, dict) and isinstance(item.get("url"), str):
                        raw_urls.append(item["url"])
                break
    return {normalize_worker_url(u) for u in raw_urls if u.strip()}


class RouterAdminClient:
    """Adapter supporting both modern (/workers) and legacy (/add_worker) router APIs."""

    def __init__(self, router_url: str, timeout: float = 10.0) -> None:
        self.router_url = router_url.rstrip("/")
        self.timeout = timeout
        self.api_mode: str | None = None  # "rest" or "legacy"

    def detect_and_list(self) -> set[str] | None:
        if self.api_mode in (None, "rest"):
            status, body = _http_call("GET", f"{self.router_url}/workers", timeout=self.timeout)
            if status == 200:
                self.api_mode = "rest"
                return parse_worker_list(body)
            if status not in (404, 405):
                LOG.warning("GET /workers returned %s: %s", status, body[:200])
                return None

        status, body = _http_call("GET", f"{self.router_url}/list_workers", timeout=self.timeout)
        if status == 200:
            self.api_mode = "legacy"
            return parse_worker_list(body)
        LOG.warning("GET /list_workers returned %s: %s", status, body[:200])
        return None

    def add_worker(self, worker_url: str) -> bool:
        if self.api_mode == "rest":
            status, body = _http_call(
                "POST",
                f"{self.router_url}/workers",
                payload={"url": worker_url},
                timeout=self.timeout,
            )
            if 200 <= status < 300:
                return True
            if status not in (404, 405):
                LOG.error("POST /workers failed (%s) for %s: %s", status, worker_url, body[:200])
                return False

        qs = urllib.parse.urlencode({"url": worker_url})
        status, body = _http_call("POST", f"{self.router_url}/add_worker?{qs}", timeout=self.timeout)
        if 200 <= status < 300:
            return True
        LOG.error("POST /add_worker failed (%s) for %s: %s", status, worker_url, body[:200])
        return False

    def remove_worker(self, worker_url: str) -> bool:
        if self.api_mode == "rest":
            encoded = urllib.parse.quote(worker_url, safe="")
            status, body = _http_call(
                "DELETE",
                f"{self.router_url}/workers/{encoded}",
                timeout=self.timeout,
            )
            if 200 <= status < 300 or status == 404:
                return True
            if status != 405:
                LOG.warning("DELETE /workers/{url} returned %s; trying legacy fallback: %s", status, body[:160])

        qs = urllib.parse.urlencode({"url": worker_url})
        status, body = _http_call("POST", f"{self.router_url}/remove_worker?{qs}", timeout=self.timeout)
        if 200 <= status < 300 or status == 404:
            return True
        LOG.error("POST /remove_worker failed (%s) for %s: %s", status, worker_url, body[:200])
        return False


def reconcile_once(
    client: RouterAdminClient,
    dns_name: str,
    worker_port: int,
    miss_counts: dict[str, int],
    remove_miss_threshold: int = 2,
    allow_empty_drain: bool = False,
) -> dict[str, Any]:
    """Run one DNS-to-router reconciliation cycle with miss debounce and empty-pool guard."""
    desired = resolve_headless_workers(dns_name, worker_port)
    current = client.detect_and_list()
    if current is None:
        return {"ok": False, "reason": "router_unreachable", "desired": sorted(desired)}

    added: list[str] = []
    removed: list[str] = []

    if not desired and current and not allow_empty_drain:
        LOG.warning(
            "Headless DNS %s returned 0 records while %d workers are registered; "
            "skipping drain (set ALLOW_EMPTY_DRAIN=true to override).",
            dns_name,
            len(current),
        )
        return {
            "ok": True,
            "api_mode": client.api_mode,
            "desired": [],
            "current": sorted(current),
            "added": [],
            "removed": [],
            "empty_guard_triggered": True,
        }

    # Immediately register newly Ready Pods and reset their miss counters.
    for url in sorted(desired - current):
        if client.add_worker(url):
            added.append(url)
            LOG.info("Registered worker: %s (mode=%s)", url, client.api_mode)
    for url in desired:
        miss_counts.pop(url, None)

    # Debounce removals so transient CoreDNS glitches do not evict warm workers.
    for url in sorted(current - desired):
        miss_counts[url] = miss_counts.get(url, 0) + 1
        if miss_counts[url] >= remove_miss_threshold:
            if client.remove_worker(url):
                removed.append(url)
                miss_counts.pop(url, None)
                LOG.info("Removed worker after %d misses: %s", remove_miss_threshold, url)
        else:
            LOG.info(
                "Worker %s absent from DNS (%d/%d before removal)",
                url,
                miss_counts[url],
                remove_miss_threshold,
            )

    return {
        "ok": True,
        "api_mode": client.api_mode,
        "desired": sorted(desired),
        "current": sorted(current),
        "added": added,
        "removed": removed,
        "empty_guard_triggered": False,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Headless DNS -> sglang-router dynamic worker sync sidecar.")
    parser.add_argument(
        "--router-url",
        default=os.getenv("ROUTER_URL", "http://127.0.0.1:8000"),
        help="Co-located sglang-router base URL.",
    )
    parser.add_argument(
        "--headless-dns",
        default=os.getenv("WORKER_HEADLESS_DNS", "deepseek-v4-flash-dp4-workers"),
        help="Kubernetes Headless Service DNS name returning Ready worker Pod IPs.",
    )
    parser.add_argument(
        "--worker-port",
        type=int,
        default=int(os.getenv("WORKER_PORT", "8000")),
        help="SGLang worker container HTTP port.",
    )
    parser.add_argument(
        "--interval-secs",
        type=float,
        default=float(os.getenv("SYNC_INTERVAL_SECS", "5")),
        help="DNS polling interval in seconds.",
    )
    parser.add_argument(
        "--remove-miss-threshold",
        type=int,
        default=int(os.getenv("REMOVE_MISS_THRESHOLD", "2")),
        help="Consecutive DNS misses required before removing a worker.",
    )
    parser.add_argument(
        "--allow-empty-drain",
        action="store_true",
        default=os.getenv("ALLOW_EMPTY_DRAIN", "false").lower() in ("1", "true", "yes"),
        help="Allow draining all workers if Headless DNS resolves to 0 records.",
    )
    parser.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds.")
    parser.add_argument("--once", action="store_true", help="Run a single reconciliation pass and exit.")
    args = parser.parse_args()

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        LOG.info("Received signal %d; stopping sync loop.", signum)
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    client = RouterAdminClient(args.router_url, timeout=args.timeout)
    miss_counts: dict[str, int] = {}

    if args.once:
        result = reconcile_once(
            client,
            args.headless_dns,
            args.worker_port,
            miss_counts,
            remove_miss_threshold=args.remove_miss_threshold,
            allow_empty_drain=args.allow_empty_drain,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["ok"] else 1

    LOG.info(
        "Starting Headless DNS sync: dns=%s:%d -> router=%s (interval=%.1fs, miss_threshold=%d)",
        args.headless_dns,
        args.worker_port,
        args.router_url,
        args.interval_secs,
        args.remove_miss_threshold,
    )
    while not stop_requested:
        reconcile_once(
            client,
            args.headless_dns,
            args.worker_port,
            miss_counts,
            remove_miss_threshold=args.remove_miss_threshold,
            allow_empty_drain=args.allow_empty_drain,
        )
        time.sleep(args.interval_secs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
