"""Human-readable Chinese labels for InferBench weekly HTML5 briefings.

Pure Python 3.12 stdlib. Translates internal enums, schema identifiers, CLI flags,
metric codes, error codes, and git prefixes into natural executive Chinese so no
raw script or implementation artifacts leak into visible report copy.
"""

from __future__ import annotations

import re

_VENDOR_MAP: dict[str, str] = {
    "hygon": "海光 Hygon",
    "ascend": "昇腾 Ascend",
    "nvidia": "英伟达 NVIDIA",
    "kunlun": "昆仑芯",
    "metax": "沐曦",
    "iluvatar": "天数智芯",
    "biren": "壁仞",
    "cambricon": "寒武纪",
}

_VENDOR_SHORT: dict[str, str] = {
    "hygon": "海光",
    "ascend": "昇腾",
    "nvidia": "英伟达",
    "kunlun": "昆仑芯",
    "metax": "沐曦",
}

_ENGINE_MAP: dict[str, str] = {
    "sglang": "SGLang",
    "vllm": "vLLM",
    "mindie": "MindIE",
    "httpx": "HTTPX",
    "evalscope": "EvalScope",
    "sglang_bench": "SGLang Bench",
    "vllm_bench": "vLLM Bench",
}

_TOPOLOGY_MODE_MAP: dict[str, str] = {
    "two_arm_ab": "双方案 A/B 对照",
    "multi_arm_matrix": "多方案矩阵对照",
    "ofat_orthogonal": "单因子正交对照",
    "multi_track_tournament": "多赛道淘汰赛",
}

_VERDICT_MAP: dict[str, tuple[str, str]] = {
    "PASS": ("通过", "pill-teal"),
    "PASS_GREEN": ("达标通过", "pill-teal"),
    "PASSED": ("复核通过", "pill-teal"),
    "SINGLE_WINNER": ("最优方案胜出", "pill-cobalt"),
    "PROMOTED": ("已采纳上线", "pill-teal"),
    "PUBLISHED": ("已验收发布", "pill-teal"),
    "SEALED": ("已定版", "pill-cobalt"),
    "WARN": ("需关注", "pill-amber"),
    "PASS_YELLOW": ("有条件通过", "pill-amber"),
    "DUAL_POOL_COMPLEMENTARY": ("建议分场景并行", "pill-amber"),
    "RUNNING": ("进行中", "pill-amber"),
    "FAIL": ("未通过", "pill-crimson"),
    "FAIL_RED": ("未达标拦截", "pill-crimson"),
    "FAILED": ("失败", "pill-crimson"),
    "ERROR": ("异常", "pill-crimson"),
    "INCOMPARABLE": ("条件不可比", "pill-slate"),
    "INCONCLUSIVE": ("待定", "pill-slate"),
    "UNSEALED": ("待定版", "pill-slate"),
    "PENDING": ("待裁决", "pill-slate"),
}

_S4_STATUS_MAP: dict[str, str] = {
    "PASSED": "复核通过",
    "FAILED": "复核未过",
    "PENDING": "待复核",
    "SKIPPED": "免复核",
}

_RELIABILITY_MAP: dict[str, str] = {
    "high": "高置信",
    "medium": "中置信",
    "low": "低置信",
}

_SUITE_MAP: dict[str, str] = {
    "intel_500": "500 题综合能力评测",
    "parity_kl": "输出分布一致性核验",
    "s0_audit": "环境基线审计",
    "s1_gate": "上线准入门禁",
}

_METRIC_MAP: dict[str, str] = {
    "goodput_tok_s_per_gpu": "单卡达标产出",
    "agg_output_tps": "整体输出吞吐",
    "output_tok_s_per_gpu": "单卡输出速度",
    "ttft_p50_ms": "首字响应（中位）",
    "ttft_p95_ms": "首字响应（P95）",
    "tpot_p95_ms": "逐词生成（P95）",
    "hbm_peak_pct": "显存峰值占用",
    "cache_hit_rate": "前缀缓存命中率",
    "goodput_rps": "达标并发吞吐",
}

_UNIT_MAP: dict[str, str] = {
    "tok/s/card": "tok/s·卡",
    "tok/s": "tok/s",
    "ms": "ms",
}

_ERROR_LAYER_MAP: dict[str, str] = {
    "target_llm": "推理服务侧",
    "loadgen": "压测客户端",
    "node_agent": "节点代理",
    "control_plane": "控制平台",
    "network": "网络链路",
    "hardware": "算力硬件",
}

_ERROR_CODE_MAP: dict[str, str] = {
    "HTTP_503": "服务过载拒流（HTTP 503）",
    "HTTP_504": "上游响应超时（HTTP 504）",
    "HTTP_502": "网关连接异常（HTTP 502）",
    "HTTP_500": "服务内部报错（HTTP 500）",
    "HTTP_429": "请求触发限流（HTTP 429）",
    "TIMEOUT": "请求超时",
    "OOM": "显存溢出",
}

_RISK_FLAG_MAP: dict[str, str] = {
    "long_cot_truncation_watch": "长思考回答易被截断",
    "retracted_spike_at_burst": "突发高峰易触发请求驱逐",
    "hbm_near_limit": "显存逼近上限",
    "quality_regression": "回答质量回退",
    "latency_tail_spike": "长尾响应抖动",
    "cache_hit_drop": "缓存命中下滑",
}

_WAIVER_MAP: dict[str, str] = {
    "MINOR_CACHE_DELTA": "缓存微小波动豁免",
    "MINOR_ENV_DRIFT": "环境微小差异豁免",
    "TEMP_TRAFFIC_JITTER": "短暂流量抖动豁免",
}

_SCENARIO_MAP: dict[str, str] = {
    "chat_16k": "长对话 16K",
    "coding_32k": "代码生成 32K",
    "chat": "常规对话",
    "rag_8k": "知识检索 8K",
    "reasoning": "长思考推理",
}

_SCOPE_MAP: dict[str, str] = {
    "mirror_cluster_state": "全池统计",
    "observed_in_mirrors": "抽样观测",
    "unavailable": "待接入",
}

_GRANULARITY_MAP: dict[str, str] = {
    "15m": "每 15 分钟",
    "1m": "每 1 分钟",
    "raw": "原始采样",
}

_CAMPAIGN_TOKEN_MAP: dict[str, str] = {
    "hygon": "海光",
    "ascend": "昇腾",
    "nvidia": "英伟达",
    "pd": "P/D 分离",
    "quant": "量化",
    "fp8": "FP8",
    "int8": "INT8",
    "int4": "INT4",
    "tp4": "TP4",
    "tp8": "TP8",
    "dp4": "DP4",
    "chat": "对话",
    "coding": "代码",
    "coder": "代码",
}

_CONC_BAND_MAP: dict[str, str] = {
    "low": "低并发档",
    "high": "高并发档",
    "mid": "中并发档",
}

_CONVENTIONAL_PREFIX_RE = re.compile(
    r"^(?:feat|fix|docs|chore|refactor|perf|test|ci|build|ops|bug)(?:\([^)]*\))?:\s*",
    re.IGNORECASE,
)
_ALL_CAPS_ENUM_RE = re.compile(r"^[A-Z0-9]+(?:_[A-Z0-9]+)*$")
_SIZE_TOKEN_RE = re.compile(r"^\d+[bmBM]$")
_DATE_OR_WEEK_TOKEN_RE = re.compile(r"^\d{4}w\d{2}$", re.IGNORECASE)


def humanize_vendor(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "未知厂商"
    mapped = _VENDOR_MAP.get(raw.lower())
    if mapped:
        return mapped
    return raw.replace("_", " ").capitalize()


def humanize_engine(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "推理引擎"
    return _ENGINE_MAP.get(raw.lower(), raw.replace("_", " "))


def humanize_topology_mode(mode: str) -> str:
    raw = str(mode or "").strip().lower()
    return _TOPOLOGY_MODE_MAP.get(raw, "多方案对照")


def humanize_verdict(verdict: str) -> tuple[str, str]:
    raw = str(verdict or "PENDING").strip().upper()
    if raw in _VERDICT_MAP:
        return _VERDICT_MAP[raw]
    if _ALL_CAPS_ENUM_RE.match(raw):
        return ("待核查", "pill-slate")
    return (raw, "pill-slate")


def humanize_s4_status(status: str) -> str:
    raw = str(status or "").strip().upper()
    return _S4_STATUS_MAP.get(raw, "待复核")


def humanize_reliability(rel: str) -> str:
    raw = str(rel or "").strip().lower()
    return _RELIABILITY_MAP.get(raw, "常规样本")


def humanize_suite(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "质量评测"
    return _SUITE_MAP.get(raw.lower(), raw.replace("_", " "))


def humanize_metric_code(code: str) -> str:
    raw = str(code or "").strip()
    return _METRIC_MAP.get(raw, raw.replace("_", " "))


def humanize_unit(unit: str) -> str:
    raw = str(unit or "").strip()
    return _UNIT_MAP.get(raw, raw)


def humanize_error_layer(layer: str) -> str:
    raw = str(layer or "").strip().lower()
    return _ERROR_LAYER_MAP.get(raw, "运行环境")


def humanize_error_code(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "未知异常"
    mapped = _ERROR_CODE_MAP.get(raw.upper())
    if mapped:
        return mapped
    return raw.replace("_", " ")


def humanize_risk_flag(flag: str) -> str:
    raw = str(flag or "").strip()
    if not raw:
        return ""
    return _RISK_FLAG_MAP.get(raw.lower(), raw.replace("_", " "))


def humanize_waiver(code: str) -> str:
    raw = str(code or "").strip()
    if not raw:
        return "条件豁免"
    upper = raw.upper()
    if upper in _WAIVER_MAP:
        return _WAIVER_MAP[upper]
    if _ALL_CAPS_ENUM_RE.match(upper):
        return "条件豁免"
    return raw


def humanize_cli_params(cli_summary: str) -> str:
    raw = str(cli_summary or "").strip()
    if not raw:
        return ""
    parts: list[str] = []
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            continue
        if "=" not in item:
            parts.append(item.replace("_", " "))
            continue
        k, v = (seg.strip() for seg in item.split("=", 1))
        kl = k.lower()
        vl = v.lower()
        if kl == "tp":
            parts.append(f"{v} 卡张量并行")
        elif kl == "dp":
            parts.append(f"{v} 路数据并行")
        elif kl == "ep":
            parts.append(f"{v} 路专家并行")
        elif kl == "pp":
            parts.append(f"{v} 段流水并行")
        elif kl == "pd_split":
            parts.append(f"P/D 分离（{v}）")
        elif kl == "prefix_cache":
            parts.append("开启前缀缓存" if vl == "on" else ("关闭前缀缓存" if vl == "off" else f"前缀缓存 {v}"))
        elif kl == "spec":
            parts.append("多词元投机解码" if vl == "mtp" else f"投机解码（{v}）")
        elif kl == "quant":
            parts.append("FP8 权重量化" if vl in {"fp8", "fp8_e4m3"} else f"{v.upper()} 量化")
        elif kl == "kv_fp8":
            parts.append("KV 缓存 FP8" if vl == "on" else f"KV 缓存 {v}")
        elif kl == "conc_band":
            parts.append(_CONC_BAND_MAP.get(vl, f"{v} 并发档"))
        else:
            parts.append(f"{k.replace('_', ' ')} {v}")
    return " · ".join(parts)


def humanize_campaign_name(campaign_id: str, title: str = "") -> str:
    t = str(title or "").strip()
    if t:
        return t
    raw = str(campaign_id or "").strip()
    if not raw:
        return "调优专项"
    for prefix in ("cmp_", "pub_"):
        if raw.lower().startswith(prefix):
            raw = raw[len(prefix) :]
            break
    out: list[str] = []
    for tok in raw.split("_"):
        tl = tok.lower()
        if not tok or _DATE_OR_WEEK_TOKEN_RE.match(tl):
            continue
        if tl in _CAMPAIGN_TOKEN_MAP:
            out.append(_CAMPAIGN_TOKEN_MAP[tl])
        elif tl in _VENDOR_SHORT:
            out.append(_VENDOR_SHORT[tl])
        elif _SIZE_TOKEN_RE.match(tl):
            out.append(tl.upper())
        else:
            out.append(tok)
    return " ".join(out) if out else "调优专项"


def humanize_scenario(scenario_key: str) -> str:
    raw = str(scenario_key or "").strip()
    if not raw:
        return ""
    return _SCENARIO_MAP.get(raw.lower(), raw.replace("_", " "))


def humanize_pr_title(title: str) -> str:
    raw = str(title or "").strip()
    if not raw:
        return ""
    return _CONVENTIONAL_PREFIX_RE.sub("", raw).strip()


def humanize_scope(scope: str) -> str:
    raw = str(scope or "").strip().lower()
    return _SCOPE_MAP.get(raw, "抽样观测")


def humanize_granularity(gran: str) -> str:
    raw = str(gran or "").strip().lower()
    return _GRANULARITY_MAP.get(raw, "周期聚合")
