"""针对现网审计修复（P0/P1/P2）的回归测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ucm_accept.config import load_config
from ucm_accept.engine.parser import _extract_metrics_from_dict, _point_from_summary
from ucm_accept.models import AcceptanceReport, PerfPoint
from ucm_accept.service import AcceptanceService
from ucm_accept.tokenizer import ensure_chat_template


def test_zero_success_requests_not_overwritten_to_100_percent():
    summary = {
        "Concurrency": 8,
        "Total Requests": 64,
        "Success Requests": 0,
        "Output Throughput (tok/s)": 0.0,
        "Avg TTFT (ms)": 100.0,
        "Avg TPOT (ms)": 20.0,
    }
    pt = _point_from_summary(summary)
    assert pt is not None
    assert pt.requests == 64
    assert pt.success_requests == 0
    assert pt.success_rate == 0.0

    pt2 = _extract_metrics_from_dict(
        {
            "Concurrency": 8,
            "Total Requests": 64,
            "Success Requests": 0,
            "Avg TTFT (ms)": 100.0,
            "Avg TPOT (ms)": 20.0,
            "TTFT P90": 150.0,
            "TPOT P90": 30.0,
        }
    )
    assert pt2 is not None
    assert pt2.success_requests == 0
    assert pt2.success_rate == 0.0

    assert PerfPoint(concurrency=8, requests=0, success_requests=0).success_rate == 0.0


def test_ensure_chat_template_never_mutates_source_tokenizer_config(tmp_path: Path):
    src = tmp_path / "assets" / "tokenizers" / "Qwen3-0.6B"
    src.mkdir(parents=True)
    orig_cfg = {"tokenizer_class": "Qwen2TokenizerFast", "chat_template": None}
    cfg_file = src / "tokenizer_config.json"
    cfg_file.write_text(json.dumps(orig_cfg), encoding="utf-8")
    (src / "tokenizer.json").write_text("{}", encoding="utf-8")

    work = tmp_path / "work"
    overlay = Path(ensure_chat_template(src, work))
    assert overlay != src
    assert (overlay / "chat_template.jinja").is_file()
    # 源资产包文件必须保持原样（含 chat_template: None）
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == orig_cfg
    # overlay 内副本应已移除 null chat_template
    patched = json.loads((overlay / "tokenizer_config.json").read_text(encoding="utf-8"))
    assert "chat_template" not in patched


def test_explicit_single_item_scope_passes(tmp_path: Path):
    cfg = load_config(overrides={"app": {"report_dir": str(tmp_path)}})
    svc = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    rep = svc.run_all(keys=["perf"])
    assert rep.selected == ["perf"]
    assert rep.conclusion == "通过"


def test_rerun_merge_copies_inherited_artifacts(tmp_path: Path):
    cfg = load_config(overrides={"app": {"report_dir": str(tmp_path)}})
    svc = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    first = svc.run_all(keys=["perf", "multiturn"])
    first_dir = Path(first.output_dir)
    # 写入一个模拟原始产物
    raw_file = first_dir / "evalscope" / "perf" / "marker.txt"
    raw_file.parent.mkdir(parents=True, exist_ok=True)
    raw_file.write_text("hello-perf", encoding="utf-8")

    merged = svc.run_all(keys=["multiturn"], merge_from_run_id=first.run_id)
    merged_dir = Path(merged.output_dir)
    assert merged.run_id != first.run_id
    assert (merged_dir / "evalscope" / "perf" / "marker.txt").is_file()
    assert (merged_dir / "items" / "perf.json").is_file()


def test_report_from_dict_preserves_version():
    rep = AcceptanceReport.from_dict({"run_id": "r1", "version": "1.2.3"})
    assert rep.version == "1.2.3"


def test_pages_draft_rendering_uses_assets_version_and_passes_self_check(tmp_path: Path):
    import sys

    scripts_dir = str(Path(__file__).resolve().parents[1] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import capture_gui as cg

    av = cg._resolve_assets_version("1.6.5")
    assert av == "1.6.4"
    shots = tmp_path / "screenshots"
    shots.mkdir()
    # 写一张占位 png 以验证 offline html 内嵌
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    pages = []
    for name in list(cg.SHOT_CAPTIONS.keys()) + list(cg.DOCKER_CAPTIONS.keys()):
        (shots / f"{name}.png").write_bytes(png_bytes)
        pages.append({"file": f"screenshots/{name}.png", "caption": name})

    cg.write_index(tmp_path, pages, "https://github.com/ucm-system/ucm-accept/releases/tag/v1.6.5", None, "1.6.5")
    index_html = (tmp_path / "index.html").read_text(encoding="utf-8")
    offline_html = (tmp_path / "ucm-accept-guide-offline.html").read_text(encoding="utf-8")
    assert "ucm-assets-1.6.4.tar.xz" in index_html
    assert "ucm-assets-1.6.5.tar.xz" not in index_html
    assert "<org>/<repo>" not in index_html
    assert "data:image/png;base64," in offline_html
    assert not (tmp_path / "guide-pack").exists()


@pytest.mark.gui
def test_webapp_log_poll_no_duplicate_and_meta_update(tmp_path: Path):
    try:
        from fastapi.testclient import TestClient
    except Exception:  # noqa: BLE001
        pytest.skip("fastapi unavailable")
    from ucm_accept.webapp import create_app

    cfg = load_config(overrides={"app": {"report_dir": str(tmp_path), "endpoint": {"api_key": "secret-123"}}})
    cfg.set("endpoint.api_key", "secret-123")
    svc = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    app = create_app(svc)
    client = TestClient(app)

    # has_api_key 暴露且不泄露原文；空 api_key probe 不清空原 key
    st = client.get("/api/state").json()
    assert st["endpoint"]["has_api_key"] is True
    assert "api_key" not in st["endpoint"]
    r_probe = client.post("/api/probe", json={"base_url": "http://127.0.0.1:8801/v1", "model": "m1", "api_key": ""})
    assert r_probe.status_code == 200
    assert svc.config.get("endpoint.api_key") == "secret-123"

    # 路径穿越防护
    assert client.get("/api/report/bundle?run_id=..").status_code == 404
    assert client.post("/api/config/save", json={"path": "../evil.yaml"}).status_code == 400

    # 运行一次并验证 /api/log 空闲轮询不重复返回 + /api/runs/{run_id}/meta 事后编辑
    rep = svc.run_all(keys=["perf"])
    log0 = client.get("/api/log?offset=0").json()
    log_same = client.get(f"/api/log?offset={log0['total']}").json()
    assert log_same["lines"] == []

    r_meta = client.post(
        f"/api/runs/{rep.run_id}/meta",
        json={"company": "测试客户A", "hardware": "8x H20", "ucm_version": "UCM 1.6.5"},
    )
    assert r_meta.status_code == 200
    html = (Path(rep.output_dir) / "report.html").read_text(encoding="utf-8")
    assert "测试客户A" in html
    assert "8x H20" in html
    assert os.path.isfile(Path(rep.output_dir) / "report.json")


def test_ucm_layers_store_and_custom_metrics_diff_and_report():
    from ucm_accept.metrics import (
        aggregate_cache_metrics,
        diff_snapshots,
        parse_endpoint_snapshot,
    )
    from ucm_accept.report import _cache_breakdown_html, _cache_cards_html

    custom_specs = [
        {"name": "kv_usage", "label": "GPU KV 占用率", "metric": "vllm:gpu_cache_usage_perc", "kind": "gauge", "unit": "%", "scale": 100},
        {"name": "offload_mb", "label": "UCM 卸载量", "metric": "ucm:offload_bytes_total", "kind": "counter", "unit": " MB", "scale": 1 / (1024 * 1024)},
        {"name": "hit_ratio", "label": "自定义命中比", "metric": "custom_hits_total", "denominator": "custom_queries_total", "kind": "ratio", "unit": "%", "scale": 100},
    ]

    ep_vllm = "http://10.0.0.1:8000/metrics"
    ep_store = "http://10.0.0.5:9090/metrics"

    before_vllm = """
vllm:prefix_cache_queries_total{engine="0"} 1000
vllm:prefix_cache_hits_total{engine="0"} 500
vllm:external_prefix_cache_queries_total{engine="0"} 500
vllm:external_prefix_cache_hits_total{engine="0"} 250
ucm:total_prefix_query_tokens_total 1000
ucm:gpu_hbm_hit_tokens_total 500
ucm:ucm_hit_tokens_total 250
ucm:cache_load_shards_total 100
ucm:cache_load_wait_shards_total 20
vllm:gpu_cache_usage_perc 0.40
ucm:offload_bytes_total 1048576
custom_hits_total 10
custom_queries_total 20
"""
    after_vllm = """
vllm:prefix_cache_queries_total{engine="0"} 2000
vllm:prefix_cache_hits_total{engine="0"} 1000
vllm:external_prefix_cache_queries_total{engine="0"} 1000
vllm:external_prefix_cache_hits_total{engine="0"} 550
ucm:total_prefix_query_tokens_total 2000
ucm:gpu_hbm_hit_tokens_total 1000
ucm:ucm_hit_tokens_total 550
ucm:cache_load_shards_total 200
ucm:cache_load_wait_shards_total 40
vllm:gpu_cache_usage_perc 0.72
ucm:offload_bytes_total 5242880
custom_hits_total 50
custom_queries_total 100
"""
    # MemCache 带聚合序列 + rank 序列（应优先聚合序列避免双倍计数）
    before_store = """
memcache_get_requests_total 100
memcache_get_requests_total{rank="0"} 100
memcache_get_hits_dram_total 60
memcache_get_hits_dram_total{rank="0"} 60
memcache_get_hits_ssd_total 20
memcache_get_hits_ssd_total{rank="0"} 20
total_get_nums_ 50
mem_cache_hit_nums_ 30
file_cache_hit_nums_ 10
"""
    after_store = """
memcache_get_requests_total 300
memcache_get_requests_total{rank="0"} 300
memcache_get_hits_dram_total 180
memcache_get_hits_dram_total{rank="0"} 180
memcache_get_hits_ssd_total 60
memcache_get_hits_ssd_total{rank="0"} 60
total_get_nums_ 150
mem_cache_hit_nums_ 90
file_cache_hit_nums_ 30
"""

    b_snaps = {
        ep_vllm: parse_endpoint_snapshot(ep_vllm, before_vllm, custom_metrics=custom_specs),
        ep_store: parse_endpoint_snapshot(ep_store, before_store, custom_metrics=custom_specs),
    }
    a_snaps = {
        ep_vllm: parse_endpoint_snapshot(ep_vllm, after_vllm, custom_metrics=custom_specs),
        ep_store: parse_endpoint_snapshot(ep_store, after_store, custom_metrics=custom_specs),
    }

    diff = diff_snapshots(b_snaps, a_snaps, custom_metrics=custom_specs)
    assert diff["available"] is True
    assert diff["hbm_hit_rate"] == pytest.approx(0.5)
    assert diff["external_hit_rate"] == pytest.approx(0.6)

    # UCM 分层：total = 0.5 + 0.6 * (1 - 0.5) = 0.8；cache = 0.3 * 0.8 = 0.24；posix = 0.3 * 0.2 = 0.06
    ucm_layers = diff["ucm_layers"]
    assert ucm_layers["connector"]["hbm_rate"] == pytest.approx(0.5)
    assert ucm_layers["connector"]["ucm_rate"] == pytest.approx(0.3)
    assert ucm_layers["connector"]["miss_rate"] == pytest.approx(0.2)
    assert ucm_layers["layers"]["total_rate"] == pytest.approx(0.8)
    assert ucm_layers["layers"]["cache_rate"] == pytest.approx(0.24)
    assert ucm_layers["layers"]["posix_rate"] == pytest.approx(0.06)

    # MemCache / Mooncake 存储层（聚合序列防双倍计数：Δreq=200, Δdram=120, Δssd=40 → 0.6 / 0.2 / 0.8 / 0.2）
    stores = diff["store_metrics"]
    assert stores["memcache"]["memory_rate"] == pytest.approx(0.6)
    assert stores["memcache"]["ssd_rate"] == pytest.approx(0.2)
    assert stores["memcache"]["total_rate"] == pytest.approx(0.8)
    assert stores["mooncake"]["memory_rate"] == pytest.approx(0.6)
    assert stores["mooncake"]["ssd_rate"] == pytest.approx(0.2)

    # 自定义指标：gauge=72%, counter=4MB, ratio=40/80=50%
    cm_by_name = {c["name"]: c for c in diff["custom_metrics"]}
    assert cm_by_name["kv_usage"]["value"] == pytest.approx(72.0)
    assert cm_by_name["offload_mb"]["value"] == pytest.approx(4.0)
    assert cm_by_name["hit_ratio"]["value"] == pytest.approx(50.0)

    # 聚合与 HTML 渲染验证
    agg = aggregate_cache_metrics([diff, diff])
    assert agg is not None
    assert agg["ucm_layers"]["layers"]["total_rate"] == pytest.approx(0.8)
    assert agg["store_metrics"]["memcache"]["total_rate"] == pytest.approx(0.8)
    cards_html = _cache_cards_html(agg)
    breakdown_html = _cache_breakdown_html(agg)
    assert "UCM 综合命中率" in cards_html
    assert "MemCache 存储层命中率" in cards_html
    assert "GPU KV 占用率" in cards_html
    assert "UCM 分层缓存命中明细" in breakdown_html
    assert "存储层命中率" in breakdown_html
