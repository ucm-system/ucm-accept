"""缓存命中率采集（vLLM / SGLang 自动识别与测试前后差分）及报告刷新回归测试。"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ucm_accept.compare import build_compare_html
from ucm_accept.config import Config
from ucm_accept.engine.mock import MockEngine
from ucm_accept.metrics import (
    collect_snapshot,
    derive_metrics_endpoints,
    diff_snapshots,
    parse_endpoint_snapshot,
    probe_metrics_backend,
)
from ucm_accept.orchestrator import Orchestrator
from ucm_accept.report import render_report


def test_derive_metrics_endpoints():
    assert derive_metrics_endpoints("http://10.0.0.1:8000/v1") == ["http://10.0.0.1:8000/metrics"]
    assert derive_metrics_endpoints("http://10.0.0.1:8000/v1", ["10.0.0.2:8090", "http://10.0.0.3:8091/custom"]) == [
        "http://10.0.0.2:8090/metrics",
        "http://10.0.0.3:8091/custom",
    ]


def test_vllm_hbm_and_external_cache_diff():
    before_text = """
# HELP vllm:prefix_cache_queries_total Prefix cache queries
# TYPE vllm:prefix_cache_queries_total counter
vllm:prefix_cache_queries_total{engine="0"} 1000
vllm:prefix_cache_queries_total{engine="1"} 500
vllm:prefix_cache_hits_total{engine="0"} 400
vllm:prefix_cache_hits_total{engine="1"} 100
vllm:external_prefix_cache_queries_total{engine="0"} 600
vllm:external_prefix_cache_queries_total{engine="1"} 400
vllm:external_prefix_cache_hits_total{engine="0"} 200
vllm:external_prefix_cache_hits_total{engine="1"} 100
"""
    after_text = """
vllm:prefix_cache_queries_total{engine="0"} 2000
vllm:prefix_cache_queries_total{engine="1"} 1500
vllm:prefix_cache_hits_total{engine="0"} 1000
vllm:prefix_cache_hits_total{engine="1"} 500
vllm:external_prefix_cache_queries_total{engine="0"} 1600
vllm:external_prefix_cache_queries_total{engine="1"} 1400
vllm:external_prefix_cache_hits_total{engine="0"} 700
vllm:external_prefix_cache_hits_total{engine="1"} 600
"""
    ep = "http://10.0.0.1:8000/metrics"
    before = {ep: parse_endpoint_snapshot(ep, before_text)}
    after = {ep: parse_endpoint_snapshot(ep, after_text)}
    diff = diff_snapshots(before, after)
    assert diff["available"] is True
    assert diff["backend"] == "vllm"
    assert diff["hbm_queries"] == 2000.0
    assert diff["hbm_hits"] == 1000.0
    assert diff["hbm_hit_rate"] == pytest.approx(0.5)
    assert diff["external_available"] is True
    assert diff["external_queries"] == 2000.0
    assert diff["external_hits"] == 1000.0
    assert diff["external_hit_rate"] == pytest.approx(0.5)


def test_vllm_without_external_still_reports_hbm():
    ep = "http://10.0.0.1:8000/metrics"
    before = {
        ep: parse_endpoint_snapshot(
            ep,
            "vllm:prefix_cache_queries_total 100\nvllm:prefix_cache_hits_total 20\n",
        )
    }
    after = {
        ep: parse_endpoint_snapshot(
            ep,
            "vllm:prefix_cache_queries_total 300\nvllm:prefix_cache_hits_total 180\n",
        )
    }
    diff = diff_snapshots(before, after)
    assert diff["available"] is True
    assert diff["backend"] == "vllm"
    assert diff["hbm_hit_rate"] == pytest.approx(0.8)
    assert diff["external_available"] is False


def test_sglang_counters_with_and_without_cache_source():
    ep = "http://10.0.0.2:30000/metrics"
    # 预热前仅 # HELP 行、无 cached_tokens_total 样本行仍应识别为 sglang
    pre_text = """
# HELP sglang:prompt_tokens_total Total prompt tokens
# TYPE sglang:prompt_tokens_total counter
sglang:prompt_tokens_total{model_name="qwen"} 0
# HELP sglang:cached_tokens_total Total cached tokens
# TYPE sglang:cached_tokens_total counter
"""
    post_text = """
sglang:prompt_tokens_total{model_name="qwen"} 10000
sglang:cached_tokens_total{cache_source="hbm"} 5000
sglang:cached_tokens_total{cache_source="hicache_storage"} 3000
"""
    b = {ep: parse_endpoint_snapshot(ep, pre_text)}
    a = {ep: parse_endpoint_snapshot(ep, post_text)}
    assert b[ep]["backend"] == "sglang"
    diff = diff_snapshots(b, a)
    assert diff["available"] is True
    assert diff["backend"] == "sglang"
    assert diff["hbm_hit_rate"] == pytest.approx(0.5)
    assert diff["external_available"] is True
    assert diff["external_hit_rate"] == pytest.approx(0.3)


def test_sglang_legacy_gauge_fallback():
    ep = "http://10.0.0.3:30000/metrics"
    b = {ep: parse_endpoint_snapshot(ep, "sglang:cache_hit_rate 0.1\n")}
    a = {ep: parse_endpoint_snapshot(ep, "sglang:cache_hit_rate 0.75\n")}
    diff = diff_snapshots(b, a)
    assert diff["available"] is True
    assert diff["backend"] == "sglang_gauge"
    assert diff["rate_kind"] == "gauge"
    assert diff["hbm_hit_rate"] == pytest.approx(0.75)
    assert diff["external_available"] is False


def test_live_http_metrics_probe_and_snapshot():
    metrics_payload = (
        b"# TYPE vllm:prefix_cache_queries_total counter\n"
        b"vllm:prefix_cache_queries_total 500\n"
        b"vllm:prefix_cache_hits_total 350\n"
        b"vllm:external_prefix_cache_queries_total 150\n"
        b"vllm:external_prefix_cache_hits_total 90\n"
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            if self.path == "/metrics":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(metrics_payload)))
                self.end_headers()
                self.wfile.write(metrics_payload)
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}/v1"
        ok, backend, msg = probe_metrics_backend(base_url)
        assert ok is True
        assert backend == "vllm"
        assert "外部缓存" in msg
        snaps = collect_snapshot(derive_metrics_endpoints(base_url))
        snap = next(iter(snaps.values()))
        assert snap["backend"] == "vllm"
        assert snap["hit_tokens"]["0"] == 350.0
    finally:
        server.shutdown()
        server.server_close()


def test_orchestrator_records_per_dataset_per_run_cache_metrics_and_renders_report(config: Config):
    """每一项测试及精度测试的每一轮、每一个数据集都记录 HBM/外部缓存命中率并渲染到报告与对比页。"""
    config.set("run.items", ["perf", "multiturn", "sla", "accuracy", "agent"])
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    report = orch.run_all()

    # perf 逐点 + 汇总
    perf_pts = report.items["perf"].detail["points"]
    assert all(pt["cache_metrics"]["available"] for pt in perf_pts)
    assert report.items["perf"].detail["cache_metrics"]["available"]

    # accuracy 逐轮 × 逐数据集
    acc_datasets = report.items["accuracy"].detail["datasets"]
    assert acc_datasets
    for ds in acc_datasets:
        assert len(ds["runs"]) == 2
        for run in ds["runs"]:
            assert run["cache_metrics"]["available"] is True
            assert run["cache_metrics"]["hbm_hit_rate"] is not None
            assert run["cache_metrics"]["external_hit_rate"] is not None

    # 报告 HTML 渲染：概览、性能、多轮、SLA、精度逐轮缓存表、Agent 均包含缓存命中率
    html = render_report(report)
    assert "缓存命中（HBM / 外部）" in html
    assert "HBM 缓存命中率" in html
    assert "外部缓存命中率" in html
    assert "逐轮 / 逐数据集缓存命中率" in html

    # 对比报告包含缓存命中率对比行
    cmp_html = build_compare_html([{"label": "UCM", "report": report}])
    assert "缓存命中" in cmp_html


def test_gptzero_external_cache_metrics_parsed_and_diffed():
    """GPT-Zero mock 的 vllm HBM 指标 + gptzero:external_cache_*_tokens_total 正确解析与差分。"""
    before_text = """
vllm:prefix_cache_queries_total{model_name="mock",engine="0"} 1000
vllm:prefix_cache_hits_total{model_name="mock",engine="0"} 200
gptzero:external_cache_query_tokens_total{model_name="mock"} 800
gptzero:external_cache_hit_tokens_total{model_name="mock"} 100
"""
    after_text = """
vllm:prefix_cache_queries_total{model_name="mock",engine="0"} 2000
vllm:prefix_cache_hits_total{model_name="mock",engine="0"} 950
gptzero:external_cache_query_tokens_total{model_name="mock"} 1300
gptzero:external_cache_hit_tokens_total{model_name="mock"} 350
"""
    b = {"127.0.0.1:8090": parse_endpoint_snapshot("127.0.0.1:8090", before_text)}
    a = {"127.0.0.1:8090": parse_endpoint_snapshot("127.0.0.1:8090", after_text)}
    diff = diff_snapshots(b, a)
    assert diff["available"] is True
    assert diff["backend"] == "vllm"
    assert diff["hbm_hit_rate"] == pytest.approx(0.75)
    assert diff["external_available"] is True
    assert diff["external_hit_rate"] == pytest.approx(0.5)
