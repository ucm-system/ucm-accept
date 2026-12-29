"""FastAPI Web 前端接口测试（mock 引擎，不产生真实请求）。"""
from __future__ import annotations

from fastapi.testclient import TestClient

from ucm_accept.config import Config
from ucm_accept.service import AcceptanceService
from ucm_accept.webapp import create_app


def _client(tmp_path) -> tuple[TestClient, AcceptanceService]:
    config = Config.load()
    service = AcceptanceService(config, mode="mock", mock_delay_ms=0,
                                outputs_root=str(tmp_path / "outputs"))
    return TestClient(create_app(service)), service


def test_state_and_index(tmp_path):
    client, _ = _client(tmp_path)
    r = client.get("/")
    assert r.status_code == 200 and "UCM" in r.text
    r = client.get("/api/state")
    assert r.status_code == 200
    data = r.json()
    assert data["mode"] == "mock"
    assert len(data["multiturn"]["scenarios"]) >= 4
    assert data["perf"]["groups"]
    assert {item["key"] for item in data["accuracy"]["datasets"]} >= {"gsm8k", "gpqa"}


def test_probe_validation(tmp_path):
    client, _ = _client(tmp_path)
    r = client.post("/api/probe", json={"base_url": "", "model": ""})
    assert r.status_code in (200, 400)


def test_run_rejects_empty_items(tmp_path):
    client, _ = _client(tmp_path)
    payload = {"items": [], "endpoint": {"base_url": "http://127.0.0.1:8801/v1", "model": "m"}}
    r = client.post("/api/run", json={"payload": payload})
    assert r.status_code == 400


def test_run_mock_perf_end_to_end(tmp_path):
    client, service = _client(tmp_path)
    payload = {
        "items": ["perf"],
        "endpoint": {"base_url": "http://127.0.0.1:8801/v1", "model": "m", "api_key": ""},
        "tokenizer": {"use_builtin": False, "custom": "/models/tokenizer"},
        "perf": {"groups": [
            {"parallel": "1,2", "number": 8, "input": 512, "output": 64,
             "prefix_ratio": 90, "prefix_count": 4},
        ]},
    }
    r = client.post("/api/run", json={"payload": payload})
    assert r.status_code == 200
    assert service.config.get("perf.groups")[0]["input"] == 512
    assert service.config.get("perf.groups")[0]["prefix_ratio"] == 0.9
    # 等待执行完成
    import time
    for _ in range(120):
        if not service.running:
            break
        time.sleep(0.1)
    report = service.current_report()
    assert report is not None and "perf" in report.items
    assert report.items["perf"].status.value == "passed"
    # 报告可下载
    r = client.get("/api/report/download")
    assert r.status_code == 200 and b"report" in r.content.lower()


def test_progress_log_and_report_artifacts(tmp_path):
    import time

    client, service = _client(tmp_path)
    payload = {
        "items": ["perf", "agent"],
        "endpoint": {"base_url": "http://127.0.0.1:8801/v1", "model": "m", "api_key": ""},
        "tokenizer": {"use_builtin": False, "custom": "/models/tokenizer"},
        "perf": {"groups": [
            {"parallel": "1,2", "number": 4, "input": 512, "output": 64,
             "prefix_ratio": 90, "prefix_count": 4},
        ]},
        "agent": {"context": 262144, "duration": 15, "dataset_name": "AgentX-claudecode"},
    }
    r = client.post("/api/run", json={"payload": payload})
    assert r.status_code == 200
    seen_progress = []
    for _ in range(200):
        st = client.get("/api/state").json()
        prog = st.get("progress") or {}
        if prog:
            seen_progress.append(prog)
        if not st.get("running"):
            break
        time.sleep(0.05)
    assert seen_progress
    assert "items" in seen_progress[-1]
    assert seen_progress[-1]["overall"] == 1.0
    # /api/progress 与 /api/state.progress 同源
    prog = client.get("/api/progress").json()
    assert prog["run_id"]
    items = {item["key"]: item for item in prog["items"]}
    assert items["perf"]["status"] == "passed"
    assert items["agent"]["status"] == "passed"
    # /api/log 返回结构化条目，日志行带测试项前缀
    log = client.get("/api/log?offset=0").json()
    assert log["total"] == len(log["lines"]) == len(log["entries"])
    assert any("[perf]" in line for line in log["lines"])
    perf_entries = [entry for entry in log["entries"] if entry["item"] == "perf"]
    assert perf_entries and perf_entries[0]["text"].startswith("[")
    # 报告注入 <base>，原始产物链接经 /api/runs/<run_id>/files/ 可访问
    runs = client.get("/api/runs").json()
    rid = runs[0]["run_id"]
    report = client.get(f"/api/report?run_id={rid}")
    assert report.status_code == 200
    assert f'<base href="/api/runs/{rid}/files/">' in report.text
    # 报告内相对产物链接按 <base> 解析后必须可打开（issue #10：此前 404）
    import re

    base = re.search(r'<base href="([^"]+)"', report.text).group(1)
    links = re.findall(r'href="(evalscope/[^"]+)"', report.text)
    assert links
    for link in links[:2]:
        assert client.get(base + link).status_code == 200
    artifact = client.get(f"/api/runs/{rid}/files/report.json")
    assert artifact.status_code == 200
    assert artifact.headers["content-type"].startswith("application/json")
    # 路径穿越被拒绝
    assert client.get(f"/api/runs/{rid}/files/../../secret.txt").status_code == 404
    assert client.get("/api/runs/../files/report.json").status_code == 404


def test_run_rejects_missing_tokenizer_and_invalid_agent_url(tmp_path):
    client, _ = _client(tmp_path)
    # 缺少 tokenizer 时直接拦截返回 400
    payload = {
        "items": ["perf"],
        "endpoint": {"base_url": "http://127.0.0.1:8801/v1", "model": "m"},
        "tokenizer": {"use_builtin": False, "custom": ""},
        "perf": {"groups": [{"parallel": "1", "number": 4, "input": 512, "output": 64, "prefix_ratio": 90, "prefix_count": 2}]},
    }
    r = client.post("/api/run", json={"payload": payload})
    assert r.status_code == 400
    assert "Tokenizer" in r.json()["detail"]
    # Agent URL 缺少 /v1 时拦截
    payload_agent = {
        "items": ["agent"],
        "endpoint": {"base_url": "http://127.0.0.1:8801", "model": "m"},
        "tokenizer": {"use_builtin": False, "custom": "/models/tokenizer"},
        "agent": {"context": 262144, "duration": 15, "variant": "auto", "force_smoke": False},
    }
    r = client.post("/api/run", json={"payload": payload_agent})
    assert r.status_code == 400
    assert "/v1" in r.json()["detail"]


def test_state_exposes_report_meta_and_agent_variants(tmp_path):
    client, service = _client(tmp_path)
    service.config.set("report.company", "ACME")
    service.config.set("report.operator", "Alice")
    data = client.get("/api/state").json()
    assert data["report_meta"]["company"] == "ACME"
    assert data["report_meta"]["operator"] == "Alice"
    assert data["report_meta"]["title"]
    assert data["accuracy"]["eval_batch_size"] == 16
    assert "available_variants" in data["agent"]
    assert set(data["agent"]["available_variants"]) == {"256k", "full"}

