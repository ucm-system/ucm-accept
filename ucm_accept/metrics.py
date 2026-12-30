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


def derive_metrics_endpoints(base_url: str, configured: list[str] | str | None = None) -> list[str]:
    """根据显式配置或 endpoint.base_url 推导要抓取的 metrics URL 列表。"""
    raw_list: list[str] = []
    if isinstance(configured, str):
        raw_list = [tok.strip() for tok in re.split(r"[,，\s]+", configured.strip()) if tok.strip()]
    elif isinstance(configured, (list, tuple)):
        raw_list = [str(item).strip() for item in configured if str(item).strip()]
    if raw_list:
        out: list[str] = []
        for spec in raw_list:
            try:
                out.append(normalize_metrics_endpoint(spec))
            except ValueError:
                continue
        return list(dict.fromkeys(out))
    url = str(base_url or "").strip()
    if not url:
        return []
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return []
    return [urlunsplit((parts.scheme, parts.netloc, DEFAULT_METRICS_PATH, "", ""))]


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
) -> str:
    """抓取 Prometheus `/metrics` 文本（默认绕过系统代理，兼容内网自签证书）。"""
    url = normalize_metrics_endpoint(spec)
    handlers: list[Any] = []
    if no_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    if url.startswith("https://") and not verify_ssl:
        handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))  # noqa: S323
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"Accept": "text/plain", "User-Agent": "ucm-accept/metrics"})
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(str(exc)) from exc


def parse_endpoint_snapshot(spec: str, text: str) -> dict[str, Any]:
    """从单个端点的 `/metrics` 文本解析后端类型与计数器快照。"""
    snapshot: dict[str, Any] = {
        "endpoint": spec,
        "backend": "unknown",
        "query_tokens": {},
        "query_external": {},
        "hit_tokens": {},
        "hit_tokens_external": {},
        "external_available": False,
        "gauge_rate": None,
        "error": "",
    }
    samples, families = parse_prometheus_text(text)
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
) -> dict[str, dict[str, Any]]:
    """并发抓取所有 metrics 端点，返回 ``{endpoint_url: snapshot_dict}``。"""
    if not endpoints:
        return {}
    results: dict[str, dict[str, Any]] = {}

    def _one(spec: str) -> tuple[str, dict[str, Any]]:
        try:
            text = fetch_metrics_text(spec, timeout_s=timeout_s, no_proxy=no_proxy, verify_ssl=verify_ssl)
            return spec, parse_endpoint_snapshot(spec, text)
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


def diff_snapshots(
    before: dict[str, dict[str, Any]] | None,
    after: dict[str, dict[str, Any]] | None,
) -> dict[str, Any]:
    """计算测试前后两个快照之间的 HBM 与外部缓存命中率增量。"""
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

    if any_counter:
        hbm_rate = round(total_hbm_h / total_hbm_q, 6) if total_hbm_q > 0 else None
        ext_rate = round(total_ext_h / total_ext_q, 6) if (any_external and total_ext_q > 0) else None
        return {
            "available": True,
            "backend": backend_summary,
            "rate_kind": "counter",
            "hbm_hits": round(total_hbm_h, 2),
            "hbm_queries": round(total_hbm_q, 2),
            "hbm_hit_rate": hbm_rate,
            "external_available": any_external,
            "external_hits": round(total_ext_h, 2),
            "external_queries": round(total_ext_q, 2),
            "external_hit_rate": ext_rate,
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
            "endpoints": endpoint_rows,
            "note": "SGLang 老版本 sglang:cache_hit_rate 为瞬时 gauge（最近 prefill 批次），不含外部缓存拆分。",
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
        "endpoints": [],
        "note": (
            f"未获取到可识别的前缀缓存指标（{'；'.join(errors)}）"
            if errors
            else "目标服务未暴露可识别的 vLLM / SGLang 前缀缓存指标"
        ),
    }


def aggregate_cache_metrics(items: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """把多轮/多并发点/多数据集的缓存命中统计聚合为总览统计。"""
    valid = [m for m in items if isinstance(m, dict) and m.get("available")]
    if not valid:
        return None
    counters = [m for m in valid if m.get("rate_kind") != "gauge"]
    backends = list(dict.fromkeys(str(m.get("backend") or "") for m in valid if m.get("backend")))
    backend_summary = backends[0] if len(backends) == 1 else ("mixed" if len(backends) > 1 else "unknown")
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
        }
    rates = [float(m["hbm_hit_rate"]) for m in valid if m.get("hbm_hit_rate") is not None]
    return {
        "available": True,
        "backend": backend_summary,
        "rate_kind": "gauge",
        "hbm_hits": None,
        "hbm_queries": None,
        "hbm_hit_rate": round(sum(rates) / len(rates), 6) if rates else None,
        "external_available": False,
        "external_hits": None,
        "external_queries": None,
        "external_hit_rate": None,
    }


def mock_cache_metrics(seed_key: str, *, hbm_rate: float = 0.62, ext_rate: float = 0.28, queries: int = 120000) -> dict[str, Any]:
    """模拟引擎用的确定性缓存命中统计（方便演示与端到端验证报表渲染）。"""
    offset = (sum(ord(ch) for ch in seed_key) % 9 - 4) * 0.01
    h_r = max(0.05, min(0.95, hbm_rate + offset))
    e_r = max(0.02, min(0.95, ext_rate + offset * 0.5))
    h_hits = round(queries * h_r)
    e_hits = round(queries * e_r)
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
) -> tuple[bool, str, str]:
    """用于 --doctor --probe / GUI 连通探测的轻量 `/metrics` 后端识别。

    返回 ``(detected, backend, message)``。
    """
    endpoints = derive_metrics_endpoints(base_url, configured)
    if not endpoints:
        return False, "unknown", "无法推导 metrics 端点"
    snaps = collect_snapshot(endpoints, timeout_s=timeout_s, no_proxy=no_proxy, verify_ssl=verify_ssl)
    ok_parts = []
    backends = []
    for ep, snap in snaps.items():
        be = snap.get("backend", "unknown")
        if be != "unknown":
            backends.append(be)
            ext_tag = "（含外部缓存指标）" if snap.get("external_available") else "（仅 HBM 指标）"
            ok_parts.append(f"{endpoint_label(ep)}: {be}{ext_tag}")
    if ok_parts:
        primary = backends[0] if len(set(backends)) == 1 else "mixed"
        return True, primary, "已识别缓存指标 · " + "；".join(ok_parts)
    errs = [snap.get("error") for snap in snaps.values() if snap.get("error")]
    if errs:
        return False, "unknown", f"/metrics 不可达（{errs[0][:120]}），将跳过缓存命中统计"
    return False, "unknown", "/metrics 可达但未发现 vLLM / SGLang 前缀缓存指标"
