"""推理服务前缀缓存命中率采集（自动识别 vLLM 与 SGLang `/metrics`）。

参考 ucm-system/Argus PR #435（aisbench-prefix 0.3.4/0.3.5）：
- 支持单节点自动从 `endpoint.base_url` 推导 `/metrics`，也支持 PD 分离场景的多端点配置；
- 自动探测后端：
  1. vLLM：`vllm:prefix_cache_{queries,hits}_total`（HBM）与
     `vllm:external_prefix_cache_{queries,hits}_total`（外部缓存 / UCM / KV Connector），
     HBM 与外部缓存独立判定，按 engine 汇总后做测试前后差分；
  2. SGLang 计数器：`sglang:prompt_tokens_total` 与 `sglang:cached_tokens_total`，
     按 label 序列求和做前后差分；若 `cached_tokens_total` 带 `cache_source` 标签且区分
     外部存储层（external / storage / hicache / host / disk / ssd / ucm / remote / l3 / cpu），
     同步拆出 HBM 与外部缓存两路命中率；
  3. SGLang 老版本 gauge 兜底：`sglang:cache_hit_rate`（取测试后快照均值，标注为 gauge）。
- 仅依赖 Python 标准库（urllib / ssl / concurrent.futures），离线与打包环境零额外依赖；
- 采集失败或服务未暴露 `/metrics` 时静默降级为 `available=False`，绝不中断验收流程。
"""

from __future__ import annotations

import math
import re
import ssl
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any
from urllib.parse import urlsplit, urlunsplit

DEFAULT_METRICS_PATH = "/metrics"

# vLLM 前缀缓存计数器（旧版本可能不带 vllm: 前缀）
VLLM_QUERY_NAMES = ("vllm:prefix_cache_queries_total", "prefix_cache_queries_total")
VLLM_HIT_NAMES = ("vllm:prefix_cache_hits_total", "prefix_cache_hits_total")
VLLM_EXTERNAL_QUERY_NAMES = (
    "vllm:external_prefix_cache_queries_total",
    "external_prefix_cache_queries_total",
    "gptzero:external_cache_query_tokens_total",
)
VLLM_EXTERNAL_HIT_NAMES = (
    "vllm:external_prefix_cache_hits_total",
    "external_prefix_cache_hits_total",
    "gptzero:external_cache_hit_tokens_total",
)

# SGLang 计数器与老版本 gauge
SGLANG_PROMPT_NAMES = ("sglang:prompt_tokens_total",)
SGLANG_CACHED_NAMES = ("sglang:cached_tokens_total",)
SGLANG_GAUGE_NAMES = ("sglang:cache_hit_rate",)

# UCM（Unified Cache Manager）同端口分层计数器（对齐 Argus aisbench-prefix v0.4.3）
UCM_QUERY_TOKEN_NAMES = ("ucm:total_prefix_query_tokens_total", "total_prefix_query_tokens_total")
UCM_GPU_HBM_HIT_TOKEN_NAMES = ("ucm:gpu_hbm_hit_tokens_total", "gpu_hbm_hit_tokens_total")
UCM_HIT_TOKEN_NAMES = ("ucm:ucm_hit_tokens_total", "ucm_hit_tokens_total")
UCM_CACHE_LOAD_SHARDS_NAMES = ("ucm:cache_load_shards_total", "cache_load_shards_total")
UCM_CACHE_LOAD_WAIT_SHARDS_NAMES = ("ucm:cache_load_wait_shards_total", "cache_load_wait_shards_total")
UCM_YUANRONG_METRICS = {
    "load_success_shards": (
        "ucm:yuanrong_load_success_shards_total",
        "yuanrong_load_success_shards_total",
    ),
    "lookup_miss_posix_load_success_shards": (
        "ucm:yuanrong_lookup_miss_posix_load_success_shards_total",
        "yuanrong_lookup_miss_posix_load_success_shards_total",
    ),
    "load_fallback_posix_load_success_shards": (
        "ucm:yuanrong_load_fallback_posix_load_success_shards_total",
        "yuanrong_load_fallback_posix_load_success_shards_total",
    ),
    "local_dram_load_hits": (
        "ucm:yuanrong_local_dram_load_hits_total",
        "yuanrong_local_dram_load_hits_total",
    ),
    "remote_load_hits": (
        "ucm:yuanrong_remote_load_hits_total",
        "yuanrong_remote_load_hits_total",
    ),
    "local_ssd_load_hits": (
        "ucm:yuanrong_local_ssd_load_hits_total",
        "yuanrong_local_ssd_load_hits_total",
    ),
}
_UCM_CONNECTOR_KEYS = (
    ("prefix_query_tokens", UCM_QUERY_TOKEN_NAMES),
    ("gpu_hbm_hit_tokens", UCM_GPU_HBM_HIT_TOKEN_NAMES),
    ("ucm_hit_tokens", UCM_HIT_TOKEN_NAMES),
)

# MemCache MetaService & Mooncake Store master 存储层 Get Key 级计数器
MEMCACHE_REQUEST_NAMES = ("memcache_get_requests_total", "memcache_get_requests")
MEMCACHE_DRAM_HIT_NAMES = ("memcache_get_hits_dram_total", "memcache_get_hits_dram")
MEMCACHE_SSD_HIT_NAMES = ("memcache_get_hits_ssd_total", "memcache_get_hits_ssd")

MOONCAKE_TOTAL_GET_NAMES = ("total_get_nums_", "total_get_nums", "total_get_nums_total")
MOONCAKE_MEMORY_HIT_NAMES = ("mem_cache_hit_nums_", "mem_cache_hit_nums", "mem_cache_hit_nums_total")
MOONCAKE_SSD_HIT_NAMES = ("file_cache_hit_nums_", "file_cache_hit_nums", "file_cache_hit_nums_total")

_STORE_FIELDS = {
    "memcache": {"label": "MemCache", "requests": "get_requests", "memory": "dram_hits", "ssd": "ssd_hits"},
    "mooncake": {"label": "Mooncake", "requests": "total_get", "memory": "memory_hits", "ssd": "ssd_hits"},
}

# SGLang cached_tokens_total 的 cache_source 标签中表示外部/分级缓存的常见关键字
_EXTERNAL_CACHE_SOURCES = frozenset({
    "external",
    "storage",
    "hicache",
    "host",
    "cpu",
    "disk",
    "ssd",
    "ucm",
    "remote",
    "l2",
    "l3",
    "mooncake",
    "lmcache",
    "offload",
})

_METRIC_NAME_RE = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]*")
_LABEL_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)\s*=\s*"((?:\\.|[^"\\])*)"')


def normalize_metrics_endpoint(spec: str) -> str:
    """把 metrics 端点归一为完整 URL。

    支持：
      - ``http://10.3.4.1:8090/metrics``
      - ``10.3.4.1:8090``（自动补 ``http://`` 与 ``/metrics``）
      - ``10.3.4.1:8090/custom/metrics``
    """
    text = str(spec or "").strip()
    if not text:
        raise ValueError("metrics 端点不能为空")
    if "://" not in text:
        text = "http://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError(f"metrics 端点只支持 http/https：{spec!r}")
    if not parts.netloc:
        raise ValueError(f"metrics 端点缺少 host：{spec!r}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("metrics 端点不支持在 URL 中携带凭据（user:pass@host）")
    path = parts.path or DEFAULT_METRICS_PATH
    if path == "/":
        path = DEFAULT_METRICS_PATH
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))


def normalize_custom_metrics(specs: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """归一化用户自定义的 Prometheus 指标采集配置。

    支持字段：
      - ``name``：唯一标识（默认取 metric 名）
      - ``label``：报告展示名称（默认取 name）
      - ``metric``：Prometheus 指标名（必填，ratio 时为分子）
      - ``denominator``：仅 ``kind="ratio"`` 时的分母指标名
      - ``kind``：``counter``（测试前后增量）| ``gauge``（测试后快照均值）| ``ratio``（Δ分子/Δ分母）
      - ``unit``：展示单位（如 ``%``、``MB``、``req``）
      - ``scale``：缩放系数（默认 1.0；如 0..1 比率转百分比可设 100）
      - ``endpoint``：可选独立 metrics 端点（留空则复用全局 metrics_endpoints）
    """
    out: list[dict[str, Any]] = []
    if not isinstance(specs, list):
        return out
    seen: set[str] = set()
    for idx, raw in enumerate(specs):
        if not isinstance(raw, dict):
            continue
        metric = str(raw.get("metric") or "").strip()
        if not metric:
            continue
        kind = str(raw.get("kind") or "counter").strip().lower()
        if kind not in {"counter", "gauge", "ratio"}:
            kind = "counter"
        denom = str(raw.get("denominator") or "").strip()
        if kind == "ratio" and not denom:
            continue
        name = str(raw.get("name") or "").strip() or f"{metric}_{idx}"
        if name in seen:
            name = f"{name}_{idx}"
        seen.add(name)
        label = str(raw.get("label") or "").strip() or name
        unit = str(raw.get("unit") or "").strip()
        try:
            scale = float(raw.get("scale", 1.0) if raw.get("scale") not in (None, "") else 1.0)
        except (TypeError, ValueError):
            scale = 1.0
        if not math.isfinite(scale) or scale == 0:
            scale = 1.0
        ep_raw = str(raw.get("endpoint") or "").strip()
        ep_norm = ""
        if ep_raw:
            try:
                ep_norm = normalize_metrics_endpoint(ep_raw)
            except ValueError:
                ep_norm = ""
        out.append(
            {
                "name": name,
                "label": label,
                "metric": metric,
                "denominator": denom,
                "kind": kind,
                "unit": unit,
                "scale": scale,
                "endpoint": ep_norm,
            }
        )
    return out


def derive_metrics_endpoints(
    base_url: str,
    configured: list[str] | str | None = None,
    custom_metrics: list[dict[str, Any]] | None = None,
) -> list[str]:
    """根据显式配置或 endpoint.base_url 推导要抓取的 metrics URL 列表（并入自定义指标独立端点）。"""
    raw_list: list[str] = []
    if isinstance(configured, str):
        raw_list = [tok.strip() for tok in re.split(r"[,，\s]+", configured.strip()) if tok.strip()]
    elif isinstance(configured, (list, tuple)):
        raw_list = [str(item).strip() for item in configured if str(item).strip()]
    out: list[str] = []
    if raw_list:
        for spec in raw_list:
            try:
                out.append(normalize_metrics_endpoint(spec))
            except ValueError:
                continue
    else:
        url = str(base_url or "").strip()
        if url:
            parts = urlsplit(url)
            if parts.scheme in ("http", "https") and parts.netloc:
                out.append(urlunsplit((parts.scheme, parts.netloc, DEFAULT_METRICS_PATH, "", "")))
    for cm in normalize_custom_metrics(custom_metrics):
        if cm["endpoint"]:
            out.append(cm["endpoint"])
    return list(dict.fromkeys(out))


def endpoint_label(spec: str, *, with_path: bool = False) -> str:
    parts = urlsplit(normalize_metrics_endpoint(spec))
    return parts.netloc + (parts.path if with_path else "")


def _decode_label_value(value: str) -> str:
    return value.replace("\\\\", "\\").replace('\\"', '"').replace("\\n", "\n")


def parse_prometheus_text(text: str) -> tuple[dict[str, list[tuple[dict[str, str], float]]], set[str]]:
    """解析 Prometheus 文本格式，返回 ``(samples, families)``。

    同时记录 `# HELP` / `# TYPE` 中的 family 名，避免 SGLang 预热前无样本行时误判为 unknown。
    """
    samples: dict[str, list[tuple[dict[str, str], float]]] = {}
    families: set[str] = set()
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            match = re.match(r"^#\s+(?:HELP|TYPE)\s+([A-Za-z_:][A-Za-z0-9_:]*)", line)
            if match:
                families.add(match.group(1))
            continue
        match = _METRIC_NAME_RE.match(line)
        if not match:
            continue
        name = match.group(0)
        idx = match.end()
        size = len(line)
        while idx < size and line[idx] in " \t":
            idx += 1
        labels: dict[str, str] = {}
        if idx < size and line[idx] == "{":
            idx += 1
            start = idx
            in_quote = False
            escaped = False
            while idx < size:
                char = line[idx]
                if in_quote:
                    if escaped:
                        escaped = False
                    elif char == "\\":
                        escaped = True
                    elif char == '"':
                        in_quote = False
                else:
                    if char == '"':
                        in_quote = True
                    elif char == "}":
                        break
                idx += 1
            if idx >= size:
                continue
            labels_text = line[start:idx]
            for key, value in _LABEL_RE.findall(labels_text):
                labels[key] = _decode_label_value(value)
            idx += 1
        fields = line[idx:].split()
        if not fields:
            continue
        try:
            value = float(fields[0])
        except ValueError:
            continue
        samples.setdefault(name, []).append((labels, value))
        families.add(name)
    return samples, families


def _has_family(samples: dict[str, Any], families: set[str], names: tuple[str, ...]) -> bool:
    return any(name in families or name in samples for name in names)


def _vllm_by_engine(samples: dict[str, list[tuple[dict[str, str], float]]], names: tuple[str, ...]) -> dict[str, float]:
    result: dict[str, float] = {}
    for name in names:
        for labels, value in samples.get(name, []):
            if not math.isfinite(value):
                continue
            engine = labels.get("engine")
            key = "0" if engine is None else str(engine)
            result[key] = result.get(key, 0.0) + value
    return result


def _sum_metric(samples: dict[str, list[tuple[dict[str, str], float]]], names: tuple[str, ...]) -> tuple[float, bool]:
    total = 0.0
    found = False
    for name in names:
        for _labels, value in samples.get(name, []):
            if math.isfinite(value):
                total += value
                found = True
    return total, found


def _sum_metric_or_none(samples: dict[str, list[tuple[dict[str, str], float]]], names: tuple[str, ...]) -> float | None:
    total, found = _sum_metric(samples, names)
    return total if found else None


def _sum_metric_first(
    samples: dict[str, list[tuple[dict[str, str], float]]],
    names: tuple[str, ...],
    prefer_without_label: str | None = None,
) -> float | None:
    """按顺序取第一个有样本的指标名并求和；MemCache 开启 per-rank 时优先使用聚合序列防双倍计数。"""
    for name in names:
        rows = samples.get(name) or []
        if not rows:
            continue
        if prefer_without_label:
            agg = [(lbls, val) for lbls, val in rows if prefer_without_label not in lbls]
            if agg:
                rows = agg
        total = 0.0
        found = False
        for _lbls, val in rows:
            if math.isfinite(val):
                total += val
                found = True
        if found:
            return total
    return None


def _sglang_split_cached(
    samples: dict[str, list[tuple[dict[str, str], float]]],
) -> tuple[float, float, bool]:
    """拆分 SGLang `cached_tokens_total` 的 HBM 与外部缓存命中量。

    - 若样本携带 `cache_source` 且出现外部缓存来源（external/hicache/storage/host/disk/ucm…），
      按 HBM vs 外部缓存分开累计；
    - 否则全部归为 HBM 命中（external_available=False，与 Argus PR #435 保持一致）。
    """
    hbm_total = 0.0
    ext_total = 0.0
    has_external_source = False
    for name in SGLANG_CACHED_NAMES:
        for labels, value in samples.get(name, []):
            if not math.isfinite(value):
                continue
            source = str(labels.get("cache_source") or "").strip().lower()
            is_ext = bool(source) and (
                source in _EXTERNAL_CACHE_SOURCES
                or any(token in source for token in ("ext", "disk", "ssd", "storage", "hicache", "ucm", "host", "remote", "offload"))
            )
            if is_ext:
                ext_total += value
                has_external_source = True
            else:
                hbm_total += value
    return hbm_total, ext_total, has_external_source


def _mean_gauge(samples: dict[str, list[tuple[dict[str, str], float]]], names: tuple[str, ...]) -> float | None:
    values = [
        value
        for name in names
        for _labels, value in samples.get(name, [])
        if math.isfinite(value)
    ]
    if not values:
        return None
    return sum(values) / len(values)


def fetch_metrics_text(
    spec: str,
    *,
    timeout_s: float = 8.0,
    no_proxy: bool = True,
    verify_ssl: bool = False,
    api_key: str = "",
) -> str:
    """抓取 Prometheus `/metrics` 文本（默认绕过系统代理，兼容内网自签证书与可选 Bearer 鉴权）。"""
    url = normalize_metrics_endpoint(spec)
    handlers: list[Any] = []
    if no_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://") and not verify_ssl:
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))  # noqa: S323
    opener = urllib.request.build_opener(*handlers)
    headers = {"Accept": "text/plain", "User-Agent": "ucm-accept/metrics"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(str(exc)) from exc


def parse_endpoint_snapshot(
    spec: str,
    text: str,
    *,
    custom_metrics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """从单个端点的 `/metrics` 文本解析后端类型、UCM 分层、存储层及自定义指标快照。"""
    snapshot: dict[str, Any] = {
        "endpoint": spec,
        "backend": "unknown",
        "query_tokens": {},
        "query_external": {},
        "hit_tokens": {},
        "hit_tokens_external": {},
        "external_available": False,
        "gauge_rate": None,
        "ucm": {
            "prefix_query_tokens": None,
            "gpu_hbm_hit_tokens": None,
            "ucm_hit_tokens": None,
            "cache_load_shards": None,
            "cache_load_wait_shards": None,
            "yuanrong": None,
        },
        "stores": None,
        "custom": {},
        "error": "",
    }
    samples, families = parse_prometheus_text(text)

    # 1) UCM 分层计数器（同端口独立采集，缺失保持 None）
    ucm = snapshot["ucm"]
    for key, names in _UCM_CONNECTOR_KEYS:
        ucm[key] = _sum_metric_or_none(samples, names)
    ucm["cache_load_shards"] = _sum_metric_or_none(samples, UCM_CACHE_LOAD_SHARDS_NAMES)
    ucm["cache_load_wait_shards"] = _sum_metric_or_none(samples, UCM_CACHE_LOAD_WAIT_SHARDS_NAMES)
    yr = {key: _sum_metric_or_none(samples, names) for key, names in UCM_YUANRONG_METRICS.items()}
    if all(v is not None for v in yr.values()):
        ucm["yuanrong"] = yr

    # 2) MemCache / Mooncake 存储层计数器
    snapshot["stores"] = {
        "memcache": {
            "get_requests": _sum_metric_first(samples, MEMCACHE_REQUEST_NAMES, prefer_without_label="rank"),
            "dram_hits": _sum_metric_first(samples, MEMCACHE_DRAM_HIT_NAMES, prefer_without_label="rank"),
            "ssd_hits": _sum_metric_first(samples, MEMCACHE_SSD_HIT_NAMES, prefer_without_label="rank"),
        },
        "mooncake": {
            "total_get": _sum_metric_first(samples, MOONCAKE_TOTAL_GET_NAMES),
            "memory_hits": _sum_metric_first(samples, MOONCAKE_MEMORY_HIT_NAMES),
            "ssd_hits": _sum_metric_first(samples, MOONCAKE_SSD_HIT_NAMES),
        },
    }

    # 3) 用户自定义 Prometheus 指标
    norm_custom = normalize_custom_metrics(custom_metrics)
    custom_vals: dict[str, dict[str, float | None]] = {}
    for cm in norm_custom:
        if cm["endpoint"] and normalize_metrics_endpoint(spec) != cm["endpoint"]:
            continue
        m_name = cm["metric"]
        if cm["kind"] == "gauge":
            val = _mean_gauge(samples, (m_name,))
            if val is not None:
                custom_vals[cm["name"]] = {"value": val}
        elif cm["kind"] == "counter":
            val = _sum_metric_or_none(samples, (m_name,))
            if val is not None:
                custom_vals[cm["name"]] = {"value": val}
        elif cm["kind"] == "ratio":
            num_v = _sum_metric_or_none(samples, (m_name,))
            den_v = _sum_metric_or_none(samples, (cm["denominator"],))
            if num_v is not None or den_v is not None:
                custom_vals[cm["name"]] = {"num": num_v, "den": den_v}
    snapshot["custom"] = custom_vals
    has_vllm = _has_family(samples, families, VLLM_QUERY_NAMES) and _has_family(samples, families, VLLM_HIT_NAMES)
    has_sglang_counters = _has_family(samples, families, SGLANG_PROMPT_NAMES) and _has_family(
        samples, families, SGLANG_CACHED_NAMES
    )
    has_sglang_gauge = _has_family(samples, families, SGLANG_GAUGE_NAMES)

    if has_vllm:
        snapshot["backend"] = "vllm"
        snapshot["query_tokens"] = _vllm_by_engine(samples, VLLM_QUERY_NAMES)
        snapshot["hit_tokens"] = _vllm_by_engine(samples, VLLM_HIT_NAMES)
        ext_q = _vllm_by_engine(samples, VLLM_EXTERNAL_QUERY_NAMES)
        ext_h = _vllm_by_engine(samples, VLLM_EXTERNAL_HIT_NAMES)
        ext_family = _has_family(samples, families, VLLM_EXTERNAL_QUERY_NAMES) and _has_family(
            samples, families, VLLM_EXTERNAL_HIT_NAMES
        )
        snapshot["query_external"] = ext_q
        snapshot["hit_tokens_external"] = ext_h
        snapshot["external_available"] = bool(ext_family or (ext_q and ext_h))
    elif has_sglang_counters:
        snapshot["backend"] = "sglang"
        prompt_total, _ = _sum_metric(samples, SGLANG_PROMPT_NAMES)
        hbm_cached, ext_cached, has_ext = _sglang_split_cached(samples)
        snapshot["query_tokens"] = {"total": prompt_total}
        snapshot["hit_tokens"] = {"total": hbm_cached}
        if has_ext:
            snapshot["query_external"] = {"total": prompt_total}
            snapshot["hit_tokens_external"] = {"total": ext_cached}
            snapshot["external_available"] = True
    elif has_sglang_gauge:
        snapshot["backend"] = "sglang_gauge"
        snapshot["gauge_rate"] = _mean_gauge(samples, SGLANG_GAUGE_NAMES)
    return snapshot


def collect_snapshot(
    endpoints: list[str],
    *,
    timeout_s: float = 8.0,
    no_proxy: bool = True,
    verify_ssl: bool = False,
    api_key: str = "",
    custom_metrics: list[dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """并发抓取所有 metrics 端点，返回 ``{endpoint_url: snapshot_dict}``。"""
    if not endpoints:
        return {}
    results: dict[str, dict[str, Any]] = {}

    def _one(spec: str) -> tuple[str, dict[str, Any]]:
        try:
            text = fetch_metrics_text(
                spec,
                timeout_s=timeout_s,
                no_proxy=no_proxy,
                verify_ssl=verify_ssl,
                api_key=api_key,
            )
            return spec, parse_endpoint_snapshot(spec, text, custom_metrics=custom_metrics)
        except Exception as exc:  # noqa: BLE001 - 单个端点失败不影响验收执行
            return spec, {
                "endpoint": spec,
                "backend": "unknown",
                "query_tokens": {},
                "query_external": {},
                "hit_tokens": {},
                "hit_tokens_external": {},
                "external_available": False,
                "gauge_rate": None,
                "ucm": None,
                "stores": None,
                "custom": {},
                "error": str(exc),
            }

    with ThreadPoolExecutor(max_workers=min(8, max(1, len(endpoints)))) as pool:
        futures = [pool.submit(_one, ep) for ep in endpoints]
        for fut in as_completed(futures):
            ep, snap = fut.result()
            results[ep] = snap
    return results


def _diff_counter_map(before: dict[str, float], after: dict[str, float]) -> tuple[float, bool]:
    """对按 engine/total 分组的计数器字典求非负增量和。"""
    keys = set(before) | set(after)
    if not keys:
        return 0.0, False
    total = 0.0
    for key in keys:
        b = float(before.get(key, 0.0) or 0.0)
        a = float(after.get(key, 0.0) or 0.0)
        delta = a - b
        # 服务重启导致计数器归零时取重启后的值，避免负增量
        if delta < 0:
            delta = max(0.0, a)
        total += delta
    return total, True


def _counter_delta_strict(before_value: Any, after_value: Any) -> float | None:
    """严格窗口增量：测后缺失 / 非有限 / 回落（重启）返回 None；测前缺失按 0 起算。"""
    if after_value is None:
        return None
    try:
        a = float(after_value)
        b = 0.0 if before_value is None else float(before_value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(a) or not math.isfinite(b) or a < b:
        return None
    return a - b


def _compute_ucm_layers(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    hbm_rate: float | None,
    ext_rate: float | None,
) -> dict[str, Any] | None:
    """按 Argus aisbench-prefix v0.4.3 口径汇总 UCM 分层命中率（缺失计数器不伪造 0）。"""
    conn_q = conn_hbm = conn_ucm = 0.0
    has_conn = False
    shards_load = shards_wait = 0.0
    has_shards = False
    yr_totals: dict[str, float] = {}
    has_yr = False

    for ep in set(before) | set(after):
        b_u = (before.get(ep) or {}).get("ucm") or {}
        a_u = (after.get(ep) or {}).get("ucm") or {}
        if not isinstance(a_u, dict):
            continue
        dq = _counter_delta_strict(b_u.get("prefix_query_tokens"), a_u.get("prefix_query_tokens"))
        dh = _counter_delta_strict(b_u.get("gpu_hbm_hit_tokens"), a_u.get("gpu_hbm_hit_tokens"))
        du = _counter_delta_strict(b_u.get("ucm_hit_tokens"), a_u.get("ucm_hit_tokens"))
        if dq is not None and dh is not None and du is not None:
            has_conn = True
            conn_q += dq
            conn_hbm += dh
            conn_ucm += du

        d_load = _counter_delta_strict(b_u.get("cache_load_shards"), a_u.get("cache_load_shards"))
        d_wait = _counter_delta_strict(b_u.get("cache_load_wait_shards"), a_u.get("cache_load_wait_shards"))
        if d_load is not None and d_wait is not None:
            has_shards = True
            shards_load += d_load
            shards_wait += d_wait

        a_yr = a_u.get("yuanrong")
        b_yr = b_u.get("yuanrong") if isinstance(b_u.get("yuanrong"), dict) else {}
        if isinstance(a_yr, dict):
            deltas = {k: _counter_delta_strict(b_yr.get(k), a_yr.get(k)) for k in UCM_YUANRONG_METRICS}
            if all(v is not None for v in deltas.values()):
                has_yr = True
                for k, v in deltas.items():
                    yr_totals[k] = yr_totals.get(k, 0.0) + float(v or 0.0)

    out: dict[str, Any] = {}
    if has_conn and conn_q > 0:
        miss = max(0.0, conn_q - conn_hbm - conn_ucm)
        out["connector"] = {
            "query_tokens": round(conn_q, 2),
            "hbm_tokens": round(conn_hbm, 2),
            "ucm_tokens": round(conn_ucm, 2),
            "miss_tokens": round(miss, 2),
            "hbm_rate": round(conn_hbm / conn_q, 6),
            "ucm_rate": round(conn_ucm / conn_q, 6),
            "miss_rate": round(miss / conn_q, 6),
        }

    if hbm_rate is not None and ext_rate is not None and (has_conn or has_shards or has_yr):
        ext_eff = ext_rate * max(0.0, 1.0 - hbm_rate)
        layers: dict[str, Any] = {
            "hbm_rate": round(hbm_rate, 6),
            "external_rate": round(ext_rate, 6),
            "total_rate": round(min(1.0, hbm_rate + ext_eff), 6),
        }
        if has_yr:
            yr_load = yr_totals.get("load_success_shards", 0.0)
            yr_posix = (
                yr_totals.get("lookup_miss_posix_load_success_shards", 0.0)
                + yr_totals.get("load_fallback_posix_load_success_shards", 0.0)
            )
            yr_total_shards = yr_load + yr_posix
            if yr_total_shards > 0:
                layers["posix_rate"] = round(ext_eff * yr_posix / yr_total_shards, 6)
                yr_share = ext_eff * yr_load / yr_total_shards
                dram_hits = yr_totals.get("local_dram_load_hits", 0.0) + yr_totals.get("remote_load_hits", 0.0)
                ssd_hits = yr_totals.get("local_ssd_load_hits", 0.0)
                hit_sum = dram_hits + ssd_hits
                if hit_sum > 0:
                    layers["yuanrong_dram_rate"] = round(yr_share * dram_hits / hit_sum, 6)
                    layers["yuanrong_ssd_rate"] = round(yr_share * ssd_hits / hit_sum, 6)
                else:
                    layers["cache_rate"] = round(yr_share, 6)
        elif has_shards and shards_load > 0:
            wait = min(shards_load, max(0.0, shards_wait))
            layers["cache_rate"] = round(ext_eff * (shards_load - wait) / shards_load, 6)
            layers["posix_rate"] = round(ext_eff * wait / shards_load, 6)
        out["layers"] = layers

    return out or None


def _compute_store_metrics(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]] | None:
    """汇总所有端点的 MemCache / Mooncake 存储层 Get Key 级命中率（缺失字段不伪造 0）。"""
    totals: dict[str, dict[str, float]] = {store: {} for store in _STORE_FIELDS}
    for ep in set(before) | set(after):
        b_s = (before.get(ep) or {}).get("stores")
        a_s = (after.get(ep) or {}).get("stores")
        if not isinstance(b_s, dict) or not isinstance(a_s, dict):
            continue
        for store, fields in _STORE_FIELDS.items():
            bs = b_s.get(store) if isinstance(b_s.get(store), dict) else {}
            as_ = a_s.get(store)
            if not isinstance(as_, dict):
                continue
            for key in (fields["requests"], fields["memory"], fields["ssd"]):
                d = _counter_delta_strict(bs.get(key), as_.get(key))
                if d is not None:
                    totals[store][key] = totals[store].get(key, 0.0) + d

    result: dict[str, dict[str, Any]] = {}
    for store, fields in _STORE_FIELDS.items():
        vals = totals.get(store) or {}
        reqs = vals.get(fields["requests"])
        if reqs is None:
            continue
        mem = vals.get(fields["memory"])
        ssd = vals.get(fields["ssd"])
        if mem is None and ssd is None:
            continue
        entry: dict[str, Any] = {
            "label": fields["label"],
            "queries": round(reqs, 2),
            "memory_hits": round(mem, 2) if mem is not None else None,
            "ssd_hits": round(ssd, 2) if ssd is not None else None,
            "memory_rate": round(mem / reqs, 6) if (mem is not None and reqs > 0) else None,
            "ssd_rate": round(ssd / reqs, 6) if (ssd is not None and reqs > 0) else None,
            "total_rate": None,
            "miss_rate": None,
        }
        if mem is not None and ssd is not None and reqs > 0:
            tot = mem + ssd
            entry["total_rate"] = round(min(1.0, tot / reqs), 6)
            entry["miss_rate"] = round(max(0.0, reqs - tot) / reqs, 6)
        result[store] = entry
    return result or None


def _compute_custom_metrics(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    custom_metrics: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """计算用户自定义 Prometheus 指标（counter 增量 / gauge 均值 / ratio 增量比）。"""
    specs = normalize_custom_metrics(custom_metrics)
    if not specs:
        return []
    out: list[dict[str, Any]] = []
    all_eps = sorted(set(before) | set(after))
    for cm in specs:
        name = cm["name"]
        kind = cm["kind"]
        scale = float(cm["scale"])
        if kind == "gauge":
            vals = []
            for ep in all_eps:
                c = ((after.get(ep) or {}).get("custom") or {}).get(name)
                if isinstance(c, dict) and c.get("value") is not None:
                    vals.append(float(c["value"]))
            if vals:
                avg_v = sum(vals) / len(vals)
                out.append(
                    {
                        "name": name,
                        "label": cm["label"],
                        "metric": cm["metric"],
                        "kind": kind,
                        "unit": cm["unit"],
                        "value": round(avg_v * scale, 4),
                        "raw": round(avg_v, 6),
                    }
                )
        elif kind == "counter":
            total_d = 0.0
            found = False
            for ep in all_eps:
                b_c = ((before.get(ep) or {}).get("custom") or {}).get(name) or {}
                a_c = ((after.get(ep) or {}).get("custom") or {}).get(name) or {}
                d = _counter_delta_strict(b_c.get("value"), a_c.get("value"))
                if d is not None:
                    total_d += d
                    found = True
            if found:
                out.append(
                    {
                        "name": name,
                        "label": cm["label"],
                        "metric": cm["metric"],
                        "kind": kind,
                        "unit": cm["unit"],
                        "value": round(total_d * scale, 4),
                        "raw": round(total_d, 6),
                    }
                )
        elif kind == "ratio":
            num_d = den_d = 0.0
            found = False
            for ep in all_eps:
                b_c = ((before.get(ep) or {}).get("custom") or {}).get(name) or {}
                a_c = ((after.get(ep) or {}).get("custom") or {}).get(name) or {}
                dn = _counter_delta_strict(b_c.get("num"), a_c.get("num"))
                dd = _counter_delta_strict(b_c.get("den"), a_c.get("den"))
                if dn is not None and dd is not None:
                    num_d += dn
                    den_d += dd
                    found = True
            if found and den_d > 0:
                ratio = num_d / den_d
                out.append(
                    {
                        "name": name,
                        "label": cm["label"],
                        "metric": f"{cm['metric']} / {cm['denominator']}",
                        "kind": kind,
                        "unit": cm["unit"],
                        "value": round(ratio * scale, 4),
                        "raw": round(ratio, 6),
                        "numerator_delta": round(num_d, 2),
                        "denominator_delta": round(den_d, 2),
                    }
                )
    return out


def diff_snapshots(
    before: dict[str, dict[str, Any]] | None,
    after: dict[str, dict[str, Any]] | None,
    *,
    custom_metrics: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """计算测试前后两个快照之间的 HBM、外部缓存、UCM 分层、存储层及自定义指标增量。"""
    before = before or {}
    after = after or {}
    all_eps = sorted(set(before) | set(after))
    if not all_eps:
        return {"available": False, "backend": "unknown", "note": "未配置或无法推导 metrics 端点"}

    labels: dict[str, str] = {}
    used_labels: set[str] = set()
    for ep in all_eps:
        lbl = endpoint_label(ep)
        if lbl in used_labels:
            lbl = endpoint_label(ep, with_path=True)
        used_labels.add(lbl)
        labels[ep] = lbl

    total_hbm_q = 0.0
    total_hbm_h = 0.0
    total_ext_q = 0.0
    total_ext_h = 0.0
    any_counter = False
    any_external = False
    gauge_rates: list[float] = []
    backends_seen: list[str] = []
    endpoint_rows: list[dict[str, Any]] = []
    errors: list[str] = []

    for ep in all_eps:
        b = before.get(ep) or {}
        a = after.get(ep) or {}
        backend = a.get("backend") if a.get("backend") not in (None, "", "unknown") else b.get("backend", "unknown")
        if a.get("error") or b.get("error"):
            err_msg = a.get("error") or b.get("error")
            errors.append(f"{labels[ep]}: {err_msg}")
            if backend == "unknown":
                continue
        if backend not in ("unknown", ""):
            backends_seen.append(backend)

        if backend in ("vllm", "sglang"):
            dq, q_ok = _diff_counter_map(b.get("query_tokens") or {}, a.get("query_tokens") or {})
            dh, _ = _diff_counter_map(b.get("hit_tokens") or {}, a.get("hit_tokens") or {})
            ext_ok = bool(a.get("external_available") or b.get("external_available"))
            if ext_ok:
                deq, _ = _diff_counter_map(b.get("query_external") or {}, a.get("query_external") or {})
                deh, _ = _diff_counter_map(b.get("hit_tokens_external") or {}, a.get("hit_tokens_external") or {})
                # SGLang cache_source 拆分时 query 复用 prompt_tokens_total 增量
                if backend == "sglang" and deq <= 0 and dq > 0:
                    deq = dq
            else:
                deq = deh = 0.0
            if q_ok:
                any_counter = True
                total_hbm_q += dq
                total_hbm_h += dh
                if ext_ok:
                    any_external = True
                    total_ext_q += deq
                    total_ext_h += deh
                endpoint_rows.append(
                    {
                        "endpoint": labels[ep],
                        "backend": backend,
                        "rate_kind": "counter",
                        "hbm_hits": round(dh, 2),
                        "hbm_queries": round(dq, 2),
                        "hbm_hit_rate": round(dh / dq, 6) if dq > 0 else None,
                        "external_available": ext_ok,
                        "external_hits": round(deh, 2),
                        "external_queries": round(deq, 2),
                        "external_hit_rate": round(deh / deq, 6) if (ext_ok and deq > 0) else None,
                    }
                )
        elif backend == "sglang_gauge":
            rate = a.get("gauge_rate")
            if rate is not None and math.isfinite(float(rate)):
                val = max(0.0, min(1.0, float(rate)))
                gauge_rates.append(val)
                endpoint_rows.append(
                    {
                        "endpoint": labels[ep],
                        "backend": backend,
                        "rate_kind": "gauge",
                        "hbm_hits": None,
                        "hbm_queries": None,
                        "hbm_hit_rate": round(val, 6),
                        "external_available": False,
                        "external_hits": None,
                        "external_queries": None,
                        "external_hit_rate": None,
                    }
                )

    unique_backends = list(dict.fromkeys(backends_seen))
    backend_summary = (
        unique_backends[0] if len(unique_backends) == 1 else ("mixed" if len(unique_backends) > 1 else "unknown")
    )
    hbm_rate_calc = round(total_hbm_h / total_hbm_q, 6) if (any_counter and total_hbm_q > 0) else None
    ext_rate_calc = round(total_ext_h / total_ext_q, 6) if (any_counter and any_external and total_ext_q > 0) else None
    ucm_layers = _compute_ucm_layers(before, after, hbm_rate_calc, ext_rate_calc)
    store_metrics = _compute_store_metrics(before, after)
    custom_results = _compute_custom_metrics(before, after, custom_metrics)

    if any_counter:
        return {
            "available": True,
            "backend": backend_summary,
            "rate_kind": "counter",
            "hbm_hits": round(total_hbm_h, 2),
            "hbm_queries": round(total_hbm_q, 2),
            "hbm_hit_rate": hbm_rate_calc,
            "external_available": any_external,
            "external_hits": round(total_ext_h, 2),
            "external_queries": round(total_ext_q, 2),
            "external_hit_rate": ext_rate_calc,
            "ucm_layers": ucm_layers,
            "store_metrics": store_metrics,
            "custom_metrics": custom_results,
            "endpoints": endpoint_rows,
            "note": "" if not errors else f"部分节点抓取异常：{'；'.join(errors)}",
        }
    if gauge_rates:
        avg_rate = round(sum(gauge_rates) / len(gauge_rates), 6)
        return {
            "available": True,
            "backend": backend_summary,
            "rate_kind": "gauge",
            "hbm_hits": None,
            "hbm_queries": None,
            "hbm_hit_rate": avg_rate,
            "external_available": False,
            "external_hits": None,
            "external_queries": None,
            "external_hit_rate": None,
            "ucm_layers": ucm_layers,
            "store_metrics": store_metrics,
            "custom_metrics": custom_results,
            "endpoints": endpoint_rows,
            "note": "SGLang 老版本 sglang:cache_hit_rate 为瞬时 gauge（最近 prefill 批次），不含外部缓存拆分。",
        }
    if ucm_layers or store_metrics or custom_results:
        return {
            "available": True,
            "backend": backend_summary if backend_summary != "unknown" else "custom",
            "rate_kind": "custom",
            "hbm_hits": None,
            "hbm_queries": None,
            "hbm_hit_rate": None,
            "external_available": False,
            "external_hits": None,
            "external_queries": None,
            "external_hit_rate": None,
            "ucm_layers": ucm_layers,
            "store_metrics": store_metrics,
            "custom_metrics": custom_results,
            "endpoints": endpoint_rows,
            "note": "" if not errors else f"部分节点抓取异常：{'；'.join(errors)}",
        }
    return {
        "available": False,
        "backend": backend_summary,
        "rate_kind": "",
        "hbm_hits": None,
        "hbm_queries": None,
        "hbm_hit_rate": None,
        "external_available": False,
        "external_hits": None,
        "external_queries": None,
        "external_hit_rate": None,
        "ucm_layers": None,
        "store_metrics": None,
        "custom_metrics": [],
        "endpoints": [],
        "note": (
            f"未获取到可识别的前缀缓存指标（{'；'.join(errors)}）"
            if errors
            else "目标服务未暴露可识别的 vLLM / SGLang 前缀缓存指标"
        ),
    }


def _aggregate_extra_metrics(valid: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]] | None, list[dict[str, Any]]]:
    """跨并发点 / 跨轮次汇总 UCM 分层、存储层与自定义指标。"""
    # 1) UCM 分层：connector 按 token 求和，layers 取均值
    conn_q = conn_hbm = conn_ucm = 0.0
    has_conn = False
    layer_buckets: dict[str, list[float]] = {}
    for m in valid:
        ul = m.get("ucm_layers")
        if not isinstance(ul, dict):
            continue
        conn = ul.get("connector")
        if isinstance(conn, dict) and conn.get("query_tokens"):
            has_conn = True
            conn_q += float(conn.get("query_tokens") or 0.0)
            conn_hbm += float(conn.get("hbm_tokens") or 0.0)
            conn_ucm += float(conn.get("ucm_tokens") or 0.0)
        layers = ul.get("layers")
        if isinstance(layers, dict):
            for k, v in layers.items():
                if v is not None:
                    layer_buckets.setdefault(k, []).append(float(v))
    agg_ucm: dict[str, Any] = {}
    if has_conn and conn_q > 0:
        miss = max(0.0, conn_q - conn_hbm - conn_ucm)
        agg_ucm["connector"] = {
            "query_tokens": round(conn_q, 2),
            "hbm_tokens": round(conn_hbm, 2),
            "ucm_tokens": round(conn_ucm, 2),
            "miss_tokens": round(miss, 2),
            "hbm_rate": round(conn_hbm / conn_q, 6),
            "ucm_rate": round(conn_ucm / conn_q, 6),
            "miss_rate": round(miss / conn_q, 6),
        }
    if layer_buckets:
        agg_ucm["layers"] = {k: round(sum(vs) / len(vs), 6) for k, vs in layer_buckets.items()}

    # 2) Store 指标：按 query/hits 求和重算
    agg_stores: dict[str, dict[str, Any]] = {}
    for store, fields in _STORE_FIELDS.items():
        q_sum = 0.0
        mem_vals: list[float] = []
        ssd_vals: list[float] = []
        seen = False
        for m in valid:
            sm = (m.get("store_metrics") or {}).get(store)
            if not isinstance(sm, dict):
                continue
            seen = True
            q_sum += float(sm.get("queries") or 0.0)
            if sm.get("memory_hits") is not None:
                mem_vals.append(float(sm["memory_hits"]))
            if sm.get("ssd_hits") is not None:
                ssd_vals.append(float(sm["ssd_hits"]))
        if seen:
            mem_sum = sum(mem_vals) if mem_vals else None
            ssd_sum = sum(ssd_vals) if ssd_vals else None
            entry: dict[str, Any] = {
                "label": fields["label"],
                "queries": round(q_sum, 2),
                "memory_hits": round(mem_sum, 2) if mem_sum is not None else None,
                "ssd_hits": round(ssd_sum, 2) if ssd_sum is not None else None,
                "memory_rate": round(mem_sum / q_sum, 6) if (mem_sum is not None and q_sum > 0) else None,
                "ssd_rate": round(ssd_sum / q_sum, 6) if (ssd_sum is not None and q_sum > 0) else None,
                "total_rate": None,
                "miss_rate": None,
            }
            if mem_sum is not None and ssd_sum is not None and q_sum > 0:
                tot = mem_sum + ssd_sum
                entry["total_rate"] = round(min(1.0, tot / q_sum), 6)
                entry["miss_rate"] = round(max(0.0, q_sum - tot) / q_sum, 6)
            agg_stores[store] = entry

    # 3) 自定义指标：counter 求和，gauge/ratio 取均值
    cm_order: list[str] = []
    cm_groups: dict[str, list[dict[str, Any]]] = {}
    for m in valid:
        for item in m.get("custom_metrics") or []:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            n = str(item["name"])
            if n not in cm_groups:
                cm_order.append(n)
                cm_groups[n] = []
            cm_groups[n].append(item)
    agg_custom: list[dict[str, Any]] = []
    for n in cm_order:
        rows = cm_groups[n]
        first = rows[0]
        kind = first.get("kind")
        vals = [float(r["value"]) for r in rows if r.get("value") is not None]
        if not vals:
            continue
        agg_val = sum(vals) if kind == "counter" else (sum(vals) / len(vals))
        agg_custom.append(
            {
                "name": n,
                "label": first.get("label", n),
                "metric": first.get("metric", ""),
                "kind": kind,
                "unit": first.get("unit", ""),
                "value": round(agg_val, 4),
            }
        )
    return (agg_ucm or None), (agg_stores or None), agg_custom


def aggregate_cache_metrics(items: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """把多轮/多并发点/多数据集的缓存命中、UCM 分层、存储层与自定义指标聚合为总览统计。"""
    valid = [m for m in items if isinstance(m, dict) and m.get("available")]
    if not valid:
        return None
    counters = [m for m in valid if m.get("rate_kind") == "counter"]
    backends = list(dict.fromkeys(str(m.get("backend") or "") for m in valid if m.get("backend")))
    backend_summary = backends[0] if len(backends) == 1 else ("mixed" if len(backends) > 1 else "unknown")
    agg_ucm, agg_stores, agg_custom = _aggregate_extra_metrics(valid)
    if counters:
        h_hits = sum(float(m.get("hbm_hits") or 0.0) for m in counters)
        h_queries = sum(float(m.get("hbm_queries") or 0.0) for m in counters)
        ext_items = [m for m in counters if m.get("external_available")]
        e_hits = sum(float(m.get("external_hits") or 0.0) for m in ext_items)
        e_queries = sum(float(m.get("external_queries") or 0.0) for m in ext_items)
        return {
            "available": True,
            "backend": backend_summary,
            "rate_kind": "counter",
            "hbm_hits": round(h_hits, 2),
            "hbm_queries": round(h_queries, 2),
            "hbm_hit_rate": round(h_hits / h_queries, 6) if h_queries > 0 else None,
            "external_available": bool(ext_items),
            "external_hits": round(e_hits, 2),
            "external_queries": round(e_queries, 2),
            "external_hit_rate": round(e_hits / e_queries, 6) if (ext_items and e_queries > 0) else None,
            "ucm_layers": agg_ucm,
            "store_metrics": agg_stores,
            "custom_metrics": agg_custom,
        }
    rates = [float(m["hbm_hit_rate"]) for m in valid if m.get("hbm_hit_rate") is not None]
    return {
        "available": True,
        "backend": backend_summary,
        "rate_kind": "gauge" if rates else "custom",
        "hbm_hits": None,
        "hbm_queries": None,
        "hbm_hit_rate": round(sum(rates) / len(rates), 6) if rates else None,
        "external_available": False,
        "external_hits": None,
        "external_queries": None,
        "external_hit_rate": None,
        "ucm_layers": agg_ucm,
        "store_metrics": agg_stores,
        "custom_metrics": agg_custom,
    }


def mock_cache_metrics(seed_key: str, *, hbm_rate: float = 0.62, ext_rate: float = 0.28, queries: int = 120000) -> dict[str, Any]:
    """模拟引擎用的确定性缓存命中统计（方便演示与端到端验证报表渲染）。"""
    offset = (sum(ord(ch) for ch in seed_key) % 9 - 4) * 0.01
    h_r = max(0.05, min(0.95, hbm_rate + offset))
    e_r = max(0.02, min(0.95, ext_rate + offset * 0.5))
    h_hits = round(queries * h_r)
    e_hits = round(queries * e_r)
    ext_eff = e_r * max(0.0, 1.0 - h_r)
    ucm_total = min(1.0, h_r + ext_eff)
    ucm_hits = round(queries * ext_eff)
    miss_tokens = max(0, queries - h_hits - ucm_hits)
    return {
        "available": True,
        "backend": "vllm (mock)",
        "rate_kind": "counter",
        "hbm_hits": float(h_hits),
        "hbm_queries": float(queries),
        "hbm_hit_rate": round(h_hits / queries, 6),
        "external_available": True,
        "external_hits": float(e_hits),
        "external_queries": float(queries),
        "external_hit_rate": round(e_hits / queries, 6),
        "ucm_layers": {
            "connector": {
                "query_tokens": float(queries),
                "hbm_tokens": float(h_hits),
                "ucm_tokens": float(ucm_hits),
                "miss_tokens": float(miss_tokens),
                "hbm_rate": round(h_hits / queries, 6),
                "ucm_rate": round(ucm_hits / queries, 6),
                "miss_rate": round(miss_tokens / queries, 6),
            },
            "layers": {
                "hbm_rate": round(h_hits / queries, 6),
                "external_rate": round(e_hits / queries, 6),
                "total_rate": round(ucm_total, 6),
                "cache_rate": round(ext_eff * 0.82, 6),
                "posix_rate": round(ext_eff * 0.18, 6),
            },
        },
        "endpoints": [
            {
                "endpoint": "127.0.0.1:8801",
                "backend": "vllm (mock)",
                "rate_kind": "counter",
                "hbm_hits": float(h_hits),
                "hbm_queries": float(queries),
                "hbm_hit_rate": round(h_hits / queries, 6),
                "external_available": True,
                "external_hits": float(e_hits),
                "external_queries": float(queries),
                "external_hit_rate": round(e_hits / queries, 6),
            }
        ],
        "note": "模拟缓存命中率（实机验收自动采集 vLLM / SGLang `/metrics` 前后差分）",
    }


def probe_metrics_backend(
    base_url: str,
    configured: list[str] | str | None = None,
    *,
    timeout_s: float = 5.0,
    no_proxy: bool = True,
    verify_ssl: bool = False,
    api_key: str = "",
    custom_metrics: list[dict[str, Any]] | None = None,
) -> tuple[bool, str, str]:
    """用于 --doctor --probe / GUI 连通探测的轻量 `/metrics` 后端、UCM 分层、存储层与自定义指标识别。

    返回 ``(detected, backend, message)``。
    """
    endpoints = derive_metrics_endpoints(base_url, configured, custom_metrics=custom_metrics)
    if not endpoints:
        return False, "unknown", "无法推导 metrics 端点"
    snaps = collect_snapshot(
        endpoints,
        timeout_s=timeout_s,
        no_proxy=no_proxy,
        verify_ssl=verify_ssl,
        api_key=api_key,
        custom_metrics=custom_metrics,
    )
    ok_parts = []
    backends = []
    for ep, snap in snaps.items():
        be = snap.get("backend", "unknown")
        extras = []
        if be != "unknown":
            backends.append(be)
            extras.append("含外部缓存" if snap.get("external_available") else "仅 HBM")
        ucm = snap.get("ucm") or {}
        if any(ucm.get(k) is not None for k in ("prefix_query_tokens", "cache_load_shards", "yuanrong")):
            extras.append("UCM 分层")
        stores = snap.get("stores") or {}
        for skey, sinfo in _STORE_FIELDS.items():
            sd = stores.get(skey) or {}
            if sd.get(sinfo["requests"]) is not None:
                extras.append(sinfo["label"] + " 存储层")
        c_hits = len(snap.get("custom") or {})
        if c_hits:
            extras.append(f"自定义指标 ×{c_hits}")
        if extras:
            tag = f"{be}（{' / '.join(extras)}）" if be != "unknown" else " / ".join(extras)
            ok_parts.append(f"{endpoint_label(ep)}: {tag}")
    if ok_parts:
        primary = backends[0] if len(set(backends)) == 1 and backends else ("mixed" if len(set(backends)) > 1 else "custom")
        return True, primary, "已识别指标 · " + "；".join(ok_parts)
    errs = [snap.get("error") for snap in snaps.values() if snap.get("error")]
    if errs:
        return False, "unknown", f"/metrics 不可达（{errs[0][:120]}），将跳过缓存命中统计"
    return False, "unknown", "/metrics 可达但未发现 vLLM / SGLang / UCM / 存储层或已配置的自定义指标"
