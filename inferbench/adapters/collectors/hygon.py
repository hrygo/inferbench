"""Hygon BW1100 CollectorPort adapter powered by hy-smi + psutil + Prometheus."""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics
from inferbench.adapters.collectors.host_psutil import collect_host_metrics
from inferbench.adapters.collectors.hy_smi import hy_smi_missing_message, resolve_hy_smi_bin
from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain
from inferbench.domain.calculators import compute_hbm_utilization_pct, mib_to_gib
from inferbench.domain.models import Arch, CardTelemetry, NodeCapabilities, TelemetrySample, Vendor
from inferbench.ports.runner import CommandResult, CommandRunnerPort

_UNIT = r"B|KiB|MiB|GiB|KB|MB|GB"
_HY_MEM_RE = re.compile(
    rf"VRAM\s+Total\s+Memory\s*\(\s*(?P<unit>{_UNIT})\s*\)\s*[\"']?\s*:\s*[\"']?(?P<value>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_USED_RE = re.compile(
    rf"VRAM\s+Total\s+Used\s+Memory\s*\(\s*(?P<unit>{_UNIT})\s*\)\s*[\"']?\s*:\s*[\"']?(?P<value>\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_MIB_ROW_RE = re.compile(r"(\d+(?:\.\d+)?)\s*MiB\s*/\s*(\d+(?:\.\d+)?)\s*MiB", re.IGNORECASE)
_HY_UTIL_RE = re.compile(
    r"(?:DCU|HCU|GPU)\s+use\s*\(%\)\s*[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_MEM_PCT_RE = re.compile(
    r"(?:DCU|HCU|GPU)\s+(?:memory|vram)\s+(?:use|usage)\s*\(%\)\s*[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_TEMP_RE = re.compile(
    r"Temperature\s*(?:\([^)]*\))?\s*(?:\(C\))?\s*[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_POWER_RE = re.compile(
    r"(?:Average\s+Graphics\s+Package\s+Power|Current\s+Socket\s+Graphics\s+Package\s+Power|Power)"
    r"\s*\(W\)\s*[\"']?\s*:\s*[\"']?(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_HY_CLOCK_RE = re.compile(
    r"(?:sclk|DCU\s+clock|GPU\s+clock)[^\n]*?\(?(\d+(?:\.\d+)?)\s*MHz\)?",
    re.IGNORECASE,
)
_HY_HEALTH_FAULT_RE = re.compile(
    r"\b(?:uncorrectable|hardware\s+fault|ras\s+error|ecc\s+error\s*:\s*[1-9]\d*)\b",
    re.IGNORECASE,
)
_DEVICE_PREFIX_RE = re.compile(r"^\s*(?:DCU|HCU|GPU|CARD)\s*\[?\s*(\d+)\s*\]?", re.IGNORECASE)

_JSON_TOTAL_RE = re.compile(
    r"^(?:vram\s+)?total\s+(?:vram\s+)?memory\s*\(\s*(?P<unit>b|kb|kib|mb|mib|gb|gib)\s*\)$"
)
_JSON_USED_RE = re.compile(
    r"^(?:vram\s+)?(?:total\s+)?used\s+(?:vram\s+)?memory\s*\(\s*(?P<unit>b|kb|kib|mb|mib|gb|gib)\s*\)$"
)
_JSON_UTIL_RE = re.compile(r"^(?:dcu|hcu|gpu)?\s*(?:core\s+)?(?:use|usage|utilization)\s*\(\s*%\s*\)$")
_JSON_MEM_PCT_RE = re.compile(
    r"^(?:dcu|hcu|gpu)\s+(?:memory|vram)\s+(?:use|usage|utilization)\s*\(\s*%\s*\)$"
)
_JSON_TEMP_RE = re.compile(r"^temperature\b.*\(\s*(?P<unit>mc|c|f)\s*\)$")
_JSON_POWER_RE = re.compile(r"power.*\(\s*(?P<unit>mw|w)\s*\)$")
_JSON_CARD_KEY_RE = re.compile(r"^(?:card|dcu|hcu|gpu|device)?\s*#?\s*(\d+)$", re.IGNORECASE)

_UNIT_TO_GIB: dict[str, float] = {
    "b": 1.0 / (1024.0**3),
    "kb": 1.0 / (1024.0**2),
    "kib": 1.0 / (1024.0**2),
    "mb": 1.0 / 1024.0,
    "mib": 1.0 / 1024.0,
    "gb": 1.0,
    "gib": 1.0,
}
_POWER_PRIORITY_KEYS = (
    "average graphics package power (w)",
    "current socket graphics package power (w)",
    "power (w)",
)
_MAX_ERROR_CHARS = 500
_METRIC_KEYS = ("memory", "temperature", "use", "utilization", "power", "clock", "sclk", "device id", "series")


@dataclass
class _CardReading:
    index: int
    total_gib: float | None = None
    used_gib: float | None = None
    util_pct: float | None = None
    mem_pct: float | None = None
    temp_c: float | None = None
    power_w: float | None = None
    clock_mhz: float | None = None


def _to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value)
        if match:
            return float(match.group(0))
    return None


def _to_gib(value: Any, unit: str) -> float | None:
    number = _to_float(value)
    if number is None:
        return None
    return number * _UNIT_TO_GIB.get(unit.strip().lower(), 1.0)


def _normalize_key(key: Any) -> str:
    return re.sub(r"\s+", " ", str(key).strip().lower())


def _extract_json_payload(text: str) -> Any | None:
    if "{" not in text:
        return None
    end = text.rfind("}")
    start = text.find("{")
    while 0 <= start < end:
        try:
            return json.loads(text[start : end + 1])
        except (json.JSONDecodeError, TypeError, ValueError):
            start = text.find("{", start + 1)
    return None


def _mapping_cards(mapping: Mapping[str, Any]) -> list[tuple[int, Mapping[str, Any]]]:
    cards: list[tuple[int, Mapping[str, Any]]] = []
    for key, value in mapping.items():
        if not isinstance(value, Mapping):
            continue
        match = _JSON_CARD_KEY_RE.match(str(key).strip())
        if match:
            cards.append((int(match.group(1)), value))
    cards.sort(key=lambda item: item[0])
    return cards


def _json_cards(payload: Any) -> list[tuple[int, Mapping[str, Any]]]:
    if isinstance(payload, Mapping):
        for container_key in ("cards", "gpus", "dcus", "hcus", "devices"):
            nested = payload.get(container_key)
            if isinstance(nested, Mapping):
                found = _mapping_cards(nested)
                if found:
                    return found
            elif isinstance(nested, (list, tuple)):
                listed = [(i, item) for i, item in enumerate(nested) if isinstance(item, Mapping)]
                if listed:
                    return listed
        found = _mapping_cards(payload)
        if found:
            return found
        keys = [str(key).lower() for key in payload]
        if any(any(token in key for token in _METRIC_KEYS) for key in keys):
            return [(0, payload)]
    elif isinstance(payload, (list, tuple)):
        return [(i, item) for i, item in enumerate(payload) if isinstance(item, Mapping)]
    return []


def _match_memory(norm: Mapping[str, Any], pattern: re.Pattern[str]) -> float | None:
    for key, value in norm.items():
        match = pattern.match(key)
        if match:
            gib = _to_gib(value, match.group("unit"))
            if gib is not None:
                return gib
    return None


def _match_percent(norm: Mapping[str, Any], pattern: re.Pattern[str]) -> float | None:
    for key, value in norm.items():
        if pattern.match(key):
            number = _to_float(value)
            if number is not None:
                return number
    return None


def _max_temperature(norm: Mapping[str, Any]) -> float | None:
    values: list[float] = []
    for key, value in norm.items():
        match = _JSON_TEMP_RE.match(key)
        if not match:
            continue
        number = _to_float(value)
        if number is None:
            continue
        unit = match.group("unit").lower()
        if unit == "mc":
            number /= 1000.0
        elif unit == "f":
            number = (number - 32.0) * 5.0 / 9.0
        values.append(number)
    return max(values) if values else None


def _pick_power(norm: Mapping[str, Any]) -> float | None:
    for candidate in _POWER_PRIORITY_KEYS:
        if candidate in norm:
            number = _to_float(norm[candidate])
            if number is not None:
                return number
    for key, value in norm.items():
        match = _JSON_POWER_RE.search(key)
        if not match:
            continue
        number = _to_float(value)
        if number is None:
            continue
        return number / 1000.0 if match.group("unit").lower() == "mw" else number
    return None


def _parse_clock(value: Any, key: str) -> float | None:
    if isinstance(value, str):
        match = re.search(r"(\d+(?:\.\d+)?)\s*(ghz|mhz)?", value, re.IGNORECASE)
        if not match:
            return None
        number = float(match.group(1))
        unit = (match.group(2) or "").lower()
        if unit == "ghz":
            return number * 1000.0
        if unit == "mhz":
            return number
    else:
        number = _to_float(value)
        if number is None:
            return None
    if "(ghz)" in key:
        return number * 1000.0
    if "(mhz)" in key:
        return number
    if key in ("sclk", "dcu clock", "gpu clock", "clock"):
        return number
    return None


def _pick_clock(norm: Mapping[str, Any]) -> float | None:
    for key, value in norm.items():
        if "sclk" not in key and "clock" not in key:
            continue
        clock = _parse_clock(value, key)
        if clock is not None:
            return clock
    return None


def _json_card_reading(index: int, data: Mapping[str, Any]) -> _CardReading:
    norm = {_normalize_key(key): value for key, value in data.items()}
    return _CardReading(
        index=index,
        total_gib=_match_memory(norm, _JSON_TOTAL_RE),
        used_gib=_match_memory(norm, _JSON_USED_RE),
        util_pct=_match_percent(norm, _JSON_UTIL_RE),
        mem_pct=_match_percent(norm, _JSON_MEM_PCT_RE),
        temp_c=_max_temperature(norm),
        power_w=_pick_power(norm),
        clock_mhz=_pick_clock(norm),
    )


def _cards_from_json(text: str) -> list[_CardReading]:
    payload = _extract_json_payload(text)
    if payload is None:
        return []
    readings: list[_CardReading] = []
    for index, data in _json_cards(payload):
        reading = _json_card_reading(index, data)
        if any(
            value is not None
            for value in (
                reading.total_gib,
                reading.used_gib,
                reading.util_pct,
                reading.mem_pct,
                reading.temp_c,
                reading.power_w,
                reading.clock_mhz,
            )
        ):
            readings.append(reading)
    return readings


def _apply_text_metric(target: _CardReading, line: str) -> None:
    match = _HY_MEM_RE.search(line)
    if match:
        gib = _to_gib(match.group("value"), match.group("unit"))
        if gib is not None:
            target.total_gib = gib
        return
    match = _HY_USED_RE.search(line)
    if match:
        gib = _to_gib(match.group("value"), match.group("unit"))
        if gib is not None:
            target.used_gib = gib
        return
    match = _HY_UTIL_RE.search(line)
    if match:
        target.util_pct = float(match.group(1))
        return
    match = _HY_MEM_PCT_RE.search(line)
    if match:
        target.mem_pct = float(match.group(1))
        return
    match = _HY_TEMP_RE.search(line)
    if match:
        value = float(match.group(1))
        target.temp_c = value if target.temp_c is None else max(target.temp_c, value)
        return
    match = _HY_POWER_RE.search(line)
    if match:
        value = float(match.group(1))
        target.power_w = value if target.power_w is None else max(target.power_w, value)
        return
    match = _HY_CLOCK_RE.search(line)
    if match:
        target.clock_mhz = float(match.group(1))


def _refresh_text_totals(targets: list[_CardReading], rows: Sequence[tuple[str, str]]) -> None:
    if not rows or any(item.total_gib is not None for item in targets):
        return
    for idx, (used_mib, total_mib) in enumerate(rows):
        if idx >= len(targets):
            targets.append(_CardReading(index=idx))
        targets[idx].used_gib = mib_to_gib(float(used_mib))
        targets[idx].total_gib = mib_to_gib(float(total_mib))


def _cards_from_text(text: str) -> list[_CardReading]:
    indexed: dict[int, _CardReading] = {}
    unindexed_totals: list[float] = []
    unindexed_used: list[float] = []
    unindexed_utils: list[float] = []
    unindexed_mem_pcts: list[float] = []
    unindexed_temps: list[float] = []
    unindexed_powers: list[float] = []
    unindexed_clocks: list[float] = []
    row_metrics: list[tuple[str, str]] = []

    for line in text.splitlines():
        if not line.strip():
            continue
        prefix = _DEVICE_PREFIX_RE.match(line)
        if prefix:
            idx = int(prefix.group(1))
            target = indexed.setdefault(idx, _CardReading(index=idx))
            _apply_text_metric(target, line)
            continue
        memo = _HY_MEM_RE.search(line)
        if memo:
            gib = _to_gib(memo.group("value"), memo.group("unit"))
            if gib is not None:
                unindexed_totals.append(gib)
            continue
        used = _HY_USED_RE.search(line)
        if used:
            gib = _to_gib(used.group("value"), used.group("unit"))
            if gib is not None:
                unindexed_used.append(gib)
            continue
        row = _HY_MIB_ROW_RE.search(line)
        if row:
            row_metrics.append((row.group(1), row.group(2)))
            continue
        util = _HY_UTIL_RE.search(line)
        if util:
            unindexed_utils.append(float(util.group(1)))
            continue
        mem_pct = _HY_MEM_PCT_RE.search(line)
        if mem_pct:
            unindexed_mem_pcts.append(float(mem_pct.group(1)))
            continue
        temp = _HY_TEMP_RE.search(line)
        if temp:
            unindexed_temps.append(float(temp.group(1)))
            continue
        power = _HY_POWER_RE.search(line)
        if power:
            unindexed_powers.append(float(power.group(1)))
            continue
        clock = _HY_CLOCK_RE.search(line)
        if clock:
            unindexed_clocks.append(float(clock.group(1)))

    if indexed:
        targets = [indexed[key] for key in sorted(indexed)]
        groups = (
            ("total_gib", unindexed_totals),
            ("used_gib", unindexed_used),
            ("util_pct", unindexed_utils),
            ("mem_pct", unindexed_mem_pcts),
            ("temp_c", unindexed_temps),
            ("power_w", unindexed_powers),
            ("clock_mhz", unindexed_clocks),
        )
        for field_name, values in groups:
            if not values:
                continue
            for idx, value in enumerate(values):
                if idx >= len(targets):
                    break
                if getattr(targets[idx], field_name) is None:
                    setattr(targets[idx], field_name, value)
        _refresh_text_totals(targets, row_metrics)
        return targets

    count = max(
        len(unindexed_totals),
        len(unindexed_used),
        len(unindexed_utils),
        len(unindexed_mem_pcts),
        len(unindexed_temps),
        len(unindexed_powers),
        len(unindexed_clocks),
    )
    targets = [_CardReading(index=i) for i in range(count)]
    for i, target in enumerate(targets):
        target.total_gib = unindexed_totals[i] if i < len(unindexed_totals) else None
        target.used_gib = unindexed_used[i] if i < len(unindexed_used) else None
        target.util_pct = unindexed_utils[i] if i < len(unindexed_utils) else None
        target.mem_pct = unindexed_mem_pcts[i] if i < len(unindexed_mem_pcts) else None
        target.temp_c = unindexed_temps[i] if i < len(unindexed_temps) else None
        target.power_w = unindexed_powers[i] if i < len(unindexed_powers) else None
        target.clock_mhz = unindexed_clocks[i] if i < len(unindexed_clocks) else None
    _refresh_text_totals(targets, row_metrics)
    return targets


def _cards_from_output(text: str) -> list[_CardReading]:
    if not text:
        return []
    return _cards_from_json(text) or _cards_from_text(text)


def _has_sensor_metrics(cards: Sequence[_CardReading]) -> bool:
    return any(card.temp_c is not None or card.power_w is not None for card in cards)


def _clip_error(text: str) -> str:
    cleaned = " ".join(text.split())
    return cleaned if len(cleaned) <= _MAX_ERROR_CHARS else cleaned[: _MAX_ERROR_CHARS - 1] + "…"


def _is_missing_driver(proc: CommandResult) -> bool:
    if proc.returncode in (126, 127):
        return True
    detail = f"{proc.error} {proc.stderr}".lower()
    return "no such file or directory" in detail and "hy-smi" in detail


def _command_error(proc: CommandResult) -> str:
    stderr = (proc.stderr or "").strip()
    if stderr:
        return stderr.splitlines()[-1]
    if proc.error:
        return proc.error
    if proc.returncode not in (0, None):
        return f"hy-smi exit {proc.returncode}"
    return ""


def _card_hbm_pct(card: _CardReading) -> float | None:
    if card.total_gib is not None and card.total_gib > 0 and card.used_gib is not None:
        return compute_hbm_utilization_pct(card.used_gib, card.total_gib)
    return card.mem_pct


class HygonCollector:
    """CollectorPort implementation for Hygon BW1100 (x86_64) hosts."""

    def __init__(
        self,
        runner: CommandRunnerPort,
        *,
        timeout_sec: float = 5.0,
        toolchain: ExternalToolchain | None = None,
        driver_bin: str | None = None,
    ) -> None:
        self._runner = runner
        self._timeout = timeout_sec
        self._toolchain = toolchain or ExternalToolchain.default()
        self._driver_override = driver_bin
        self._mode: str | None = None

    def _driver_bin(self) -> str:
        if self._driver_override:
            return self._driver_override
        return resolve_hy_smi_bin()

    def _run(self, driver: str, *args: str) -> CommandResult:
        return self._runner.run((driver, *args), timeout_sec=self._timeout)

    def probe(self) -> bool:
        res = self._run(self._driver_bin(), "--version")
        return res.ok

    def capabilities(self) -> NodeCapabilities:
        host = collect_host_metrics()
        driver = self._driver_bin()
        res = self._run(driver, "--showmeminfo", "vram")
        readings = _cards_from_output(res.stdout) if (res.ok or res.stdout) else []
        totals = [item.total_gib for item in readings if item.total_gib is not None]
        card_count = len(readings)
        hbm_per_card = round(totals[0], 2) if totals else 144.0 if card_count else 0.0
        detected = self._toolchain.detect(self._runner)
        ext_runners = tuple(engine.value for engine, item in detected.items() if item.available)
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_model="Hygon BW1100",
            card_count=card_count,
            hbm_per_card_gib=hbm_per_card,
            host_ram_gib=host.ram_total_gib or 0.0,
            cpu_cores=host.cpu_cores,
            driver_cli="hy-smi",
            external_runners=ext_runners,
            external_runner_versions={
                engine.value: item.version for engine, item in detected.items() if item.available
            },
            listening_ports=host.listening_ports,
        )

    def _collect_once(self, driver: str) -> tuple[list[_CardReading], str, str, str]:
        """Return ``(readings, status, error, raw_output)`` for one collection pass."""

        errors: list[str] = []
        chunks: list[str] = []
        confirmed = False

        if self._mode in (None, "json"):
            proc = self._run(
                driver,
                "--showmeminfo",
                "vram",
                "--showuse",
                "--showtemp",
                "--showpower",
                "--showclocks",
                "--json",
            )
            if proc.timed_out:
                return [], "timeout", proc.error or "hy-smi --json timed out", ""
            if not _is_missing_driver(proc):
                confirmed = True
            if proc.stdout:
                cards = _cards_from_output(proc.stdout)
                if cards:
                    self._mode = "json"
                    return cards, "ok", "", proc.stdout

        proc = self._run(driver, "--showmeminfo", "vram", "--showuse")
        if proc.timed_out:
            return [], "timeout", proc.error or "hy-smi timed out", ""
        if not _is_missing_driver(proc):
            confirmed = True
        if not confirmed:
            return [], "error", hy_smi_missing_message(driver), ""
        if proc.stdout:
            chunks.append(proc.stdout)
        elif not proc.ok:
            errors.append(_command_error(proc))

        cards = _cards_from_output("\n".join(chunks))
        if not cards or not _has_sensor_metrics(cards):
            sensor = self._run(driver, "--showtemp", "--showpower", "--showclocks")
            if sensor.timed_out and not cards:
                return [], "timeout", sensor.error or "hy-smi sensor query timed out", "\n".join(chunks)
            sensor_missing = _is_missing_driver(sensor)
            if not sensor_missing:
                confirmed = True
            if sensor.stdout:
                chunks.append(sensor.stdout)
            elif not sensor_missing and not sensor.ok:
                errors.append(_command_error(sensor))
            cards = _cards_from_output("\n".join(chunks))

        if not cards:
            for flags in (
                ("--showmeminfo", "vram"),
                ("--showuse",),
                ("--showtemp",),
                ("--showpower",),
                ("--showclocks",),
            ):
                extra = self._run(driver, *flags)
                if extra.timed_out:
                    return [], "timeout", extra.error or "hy-smi timed out", "\n".join(chunks)
                extra_missing = _is_missing_driver(extra)
                if not extra_missing:
                    confirmed = True
                if extra.stdout:
                    chunks.append(extra.stdout)
                elif not extra_missing and not extra.ok:
                    errors.append(_command_error(extra))
            cards = _cards_from_output("\n".join(chunks))

        raw_output = "\n".join(chunks)
        if cards:
            self._mode = "text"
            return cards, "ok", "", raw_output
        if not confirmed:
            return [], "error", hy_smi_missing_message(driver), raw_output
        detail = next((item for item in errors if item), "")
        if not detail:
            detail = "hy-smi 未返回可识别的加速卡指标（已尝试 JSON 与文本输出解析）"
        return [], "error", _clip_error(detail), raw_output

    def collect(
        self,
        *,
        node_id: str,
        metrics_urls: tuple[str, ...] = (),
        netns_pid_by_url: Mapping[str, int] | None = None,
    ) -> TelemetrySample:
        ts_ns = time.time_ns()
        host = collect_host_metrics()
        driver = self._driver_bin()

        readings, status, err_msg, raw_output = self._collect_once(driver)

        utils = [item.util_pct for item in readings if item.util_pct is not None]
        totals = [item.total_gib for item in readings if item.total_gib is not None]
        useds = [item.used_gib for item in readings if item.used_gib is not None]
        temps = [item.temp_c for item in readings if item.temp_c is not None]
        powers = [item.power_w for item in readings if item.power_w is not None]
        clocks = [item.clock_mhz for item in readings if item.clock_mhz is not None]
        card_pcts = [_card_hbm_pct(item) for item in readings]

        hbm_total_gib = round(sum(totals), 2) if totals else None
        hbm_used_gib = round(sum(useds), 2) if useds else None
        valid_pcts = [pct for pct in card_pcts if pct is not None]
        hbm_peak_pct = max(valid_pcts) if valid_pcts else None
        util_avg = round(sum(utils) / len(utils), 2) if utils else None
        util_min = round(min(utils), 2) if utils else None
        util_max = round(max(utils), 2) if utils else None
        util_imbalance = (
            round(util_max - util_min, 2) if util_max is not None and util_min is not None else None
        )
        temp_max_c = round(max(temps), 1) if temps else None
        power_total_w = round(sum(powers), 1) if powers else None
        clock_avg_mhz = round(sum(clocks) / len(clocks), 1) if clocks else None
        hw_health_ok = (not bool(_HY_HEALTH_FAULT_RE.search(raw_output))) if raw_output.strip() else None

        cards = tuple(
            CardTelemetry(
                card_index=item.index,
                hbm_used_gib=round(item.used_gib, 2) if item.used_gib is not None else None,
                hbm_total_gib=round(item.total_gib, 2) if item.total_gib is not None else None,
                hbm_pct=round(pct, 2) if pct is not None else None,
                util_pct=round(item.util_pct, 2) if item.util_pct is not None else None,
                temp_c=round(item.temp_c, 1) if item.temp_c is not None else None,
                power_w=round(item.power_w, 1) if item.power_w is not None else None,
                clock_mhz=round(item.clock_mhz, 1) if item.clock_mhz is not None else None,
                health_ok=hw_health_ok,
            )
            for item, pct in zip(readings, card_pcts, strict=True)
        )

        em = aggregate_engine_metrics(metrics_urls, netns_pid_by_url=netns_pid_by_url)

        return TelemetrySample(
            ts_ns=ts_ns,
            node_id=node_id,
            vendor=Vendor.HYGON,
            hbm_used_gib=hbm_used_gib,
            hbm_total_gib=hbm_total_gib,
            hbm_peak_pct=round(hbm_peak_pct, 2) if hbm_peak_pct is not None else None,
            card_util_avg_pct=util_avg,
            card_util_min_pct=util_min,
            card_util_max_pct=util_max,
            card_util_imbalance_pct=util_imbalance,
            card_temp_max_c=temp_max_c,
            card_power_total_w=power_total_w,
            card_clock_avg_mhz=clock_avg_mhz,
            hw_health_ok=hw_health_ok,
            host_ram_used_gib=host.ram_used_gib,
            host_ram_total_gib=host.ram_total_gib,
            host_ram_pct=host.ram_pct,
            cpu_util_pct=host.cpu_util_pct,
            net_err_total=host.net_err_total,
            net_drop_total=host.net_drop_total,
            engine_retracted_total=em.retracted_total,
            engine_cache_hit_rate=em.cache_hit_rate,
            engine_queue_depth=em.queue_depth,
            engine_running_requests=em.running_requests,
            engine_kv_cache_usage_pct=em.kv_cache_usage_pct,
            engine_prompt_tokens_total=em.prompt_tokens_total,
            engine_cached_tokens_total=em.cached_tokens_total,
            engine_hicache_host_used_tokens=em.hicache_host_used_tokens,
            engine_hicache_load_back_tokens_total=em.hicache_load_back_tokens_total,
            engine_queue_time_avg_ms=em.queue_time_avg_ms,
            engine_prefill_time_avg_ms=em.prefill_time_avg_ms,
            engine_decode_time_avg_ms=em.decode_time_avg_ms,
            collector_status=status,
            collector_error=err_msg if status != "ok" else "",
            cards=cards,
        )

    def preflight(self, *, node_id: str, output_dir: Path) -> Path:
        return build_readonly_preflight_tar(
            node_id=node_id,
            vendor=Vendor.HYGON.value,
            runner=self._runner,
            output_dir=output_dir,
            timeout_sec=self._timeout,
        )

    def _detect_external_runners(self) -> tuple[str, ...]:
        """Backward-compatible capability-name helper used by older callers."""

        return tuple(
            engine.value
            for engine, item in self._toolchain.detect(self._runner).items()
            if item.available
        )
