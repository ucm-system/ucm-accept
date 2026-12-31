from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import patch

import pytest

from ucm_accept.cli import main as cli_main
from ucm_accept.config import Config
from ucm_accept.engine.base import Endpoint
from ucm_accept.engine.chat import ChatResponse
from ucm_accept.errors import ConnectionError as UCMConnectionError
from ucm_accept.harness import (
    DiagnosticHarness,
    build_default_tools,
    load_image_attachment,
    redact_secrets,
)
from ucm_accept.service import AcceptanceService


def _make_config(tmp_path: Path) -> Config:
    cfg = Config.load()
    cfg.set("app.report_dir", str(tmp_path / "outputs"))
    (tmp_path / "outputs").mkdir(parents=True, exist_ok=True)
    cfg.apply_endpoint("http://127.0.0.1:18000/v1", "test-model", "sk-secret-token-123456789")
    return cfg


def test_redact_secrets() -> None:
    raw = "api_key: sk-abcdef1234567890\nAuthorization: Bearer my-secret-token\npassword=topsecret"
    cleaned = redact_secrets(raw)
    assert "sk-abcdef1234567890" not in cleaned
    assert "my-secret-token" not in cleaned
    assert "topsecret" not in cleaned
    assert "REDACTED" in cleaned


def test_tools_storage_and_read_file_allowlist(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    out_file = tmp_path / "outputs" / "sample.log"
    out_file.write_text("line1\napi_key=sk-1234567890abcdef\nERROR timeout\n", encoding="utf-8")

    registry = build_default_tools(lambda: cfg, log_provider=lambda: ["INFO start", "ERROR connect refused"])

    # Storage check
    res_storage = registry.execute("check_storage_mounts", {})
    assert res_storage.ok
    assert res_storage.data["outputs_dir"]["writable"] is True

    # Recent logs with keyword filter
    res_logs = registry.execute("read_recent_logs", {"keyword": "error"})
    assert res_logs.ok
    assert "connect refused" in res_logs.output

    # Read allowlisted file + secret redaction
    res_read = registry.execute("read_file", {"path": str(out_file)})
    assert res_read.ok
    assert "sk-1234567890abcdef" not in res_read.output
    assert "ERROR timeout" in res_read.output

    # Reject path outside allowlist
    outside = tmp_path / "outside.txt"
    outside.write_text("forbidden", encoding="utf-8")
    res_denied = registry.execute("read_file", {"path": str(outside)})
    assert not res_denied.ok
    assert "不在只读白名单" in res_denied.output

    # Controlled export_diag_note only writes under outputs/diagnostics/
    res_export = registry.execute("export_diag_note", {"title": "net-check", "content": "# 诊断\nok"})
    assert res_export.ok
    exported = Path(res_export.data["path"])
    assert exported.is_file()
    assert exported.parent == (tmp_path / "outputs" / "diagnostics")


def test_harness_tool_loop_and_interference_warning(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    running_flag = {"val": True}
    harness = DiagnosticHarness(
        lambda: cfg,
        log_provider=lambda: ["ERROR proxy 502"],
        is_running_provider=lambda: running_flag["val"],
    )

    assert "正在执行验收测试" in harness.interference_warning()
    harness.override_endpoint = Endpoint(base_url="http://10.0.0.99:8000/v1", model="helper-model")
    assert harness.interference_warning() == ""
    harness.override_endpoint = None

    responses = [
        ChatResponse(
            content="",
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_recent_logs", "arguments": '{"keyword": "502"}'},
                }
            ],
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        ),
        ChatResponse(
            content="检测到日志中存在代理 502 报错，建议确认 endpoint.no_proxy: true。",
            tool_calls=[],
            usage={"prompt_tokens": 150, "completion_tokens": 30, "total_tokens": 180},
        ),
    ]

    with patch("ucm_accept.harness.loop.ChatClient.chat", side_effect=responses):
        turn = harness.run_turn("为什么报 502？")

    assert turn.fallback_mode == ""
    assert len(turn.traces) == 1
    assert turn.traces[0].tool == "read_recent_logs"
    assert "502" in turn.reply
    assert "正在执行验收测试" in turn.warning
    assert turn.usage["total_tokens"] == 300


def test_harness_fallback_when_tools_unsupported(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    harness = DiagnosticHarness(lambda: cfg, log_provider=lambda: ["ERROR connection refused"])

    def _fake_chat(self, messages, *, max_tokens=512, temperature=0.0, timeout=None, tools=None):
        if tools:
            raise UCMConnectionError("对话请求失败（HTTP 400）：auto-tool-choice is not enabled")
        return ChatResponse(content="基于环境快照分析：请检查端口与挂载目录。")

    with patch("ucm_accept.harness.loop.ChatClient.chat", new=_fake_chat):
        turn = harness.run_turn("服务连不上怎么办？")

    assert turn.fallback_mode == "snapshot"
    assert len(turn.traces) == 3
    assert "基于环境快照分析" in turn.reply


def test_harness_vision_unsupported_message(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    img_file = tmp_path / "err.png"
    img_file.write_bytes(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="))
    att = load_image_attachment(img_file)
    assert att.data_url.startswith("data:image/png;base64,")

    harness = DiagnosticHarness(lambda: cfg)
    with patch(
        "ucm_accept.harness.loop.ChatClient.chat",
        side_effect=UCMConnectionError("对话请求失败（HTTP 400）：image_url is not supported by this model"),
    ):
        turn = harness.run_turn("帮我看这张截图", images=[att])

    assert "不支持图片输入" in turn.reply


def test_cli_ask_mock_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["--mock", "--ask", "检查存储与挂载", "--outputs", str(tmp_path / "out")])
    assert rc == 0
    out = capsys.readouterr().out
    assert "模拟排障助手" in out
    assert "check_storage_mounts" in out


@pytest.mark.gui
def test_webapp_assistant_endpoints(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from ucm_accept.webapp import create_app

    cfg = _make_config(tmp_path)
    service = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    app = create_app(service)
    client = TestClient(app)

    r_status = client.get("/api/assistant/status")
    assert r_status.status_code == 200
    assert r_status.json()["enabled"] is True

    r_chat = client.post(
        "/api/assistant/chat",
        json={
            "message": "检查网络与存储挂载",
            "session_id": "test-s1",
            "images": [
                {
                    "name": "shot.png",
                    "data_url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
                }
            ],
        },
    )
    assert r_chat.status_code == 200
    data = r_chat.json()
    assert data["fallback_mode"] == "mock"
    assert len(data["traces"]) == 3
    assert "已收到 1 张图片附件" in data["reply"]

    r_exp = client.post("/api/assistant/export", json={"session_id": "test-s1", "title": "diag-test"})
    assert r_exp.status_code == 200
    assert Path(r_exp.json()["path"]).is_file()

    r_reset = client.post("/api/assistant/reset", json={"session_id": "test-s1"})
    assert r_reset.status_code == 200
    assert r_reset.json()["ok"] is True

    # SSE streaming endpoint + session persistence
    r_stream = client.post(
        "/api/assistant/chat/stream",
        json={"message": "排查网络与存储", "session_id": "stream-s1"},
    )
    assert r_stream.status_code == 200
    body_text = r_stream.text
    assert '"type": "tool_start"' in body_text
    assert '"type": "tool_done"' in body_text
    assert '"type": "delta"' in body_text
    assert '"type": "done"' in body_text

    r_list = client.get("/api/assistant/sessions")
    assert r_list.status_code == 200
    ids = [s["id"] for s in r_list.json()["sessions"]]
    assert "stream-s1" in ids

    r_get = client.get("/api/assistant/sessions/stream-s1")
    assert r_get.status_code == 200
    assert len(r_get.json()["messages"]) >= 2

    r_del = client.delete("/api/assistant/sessions/stream-s1")
    assert r_del.status_code == 200
    assert r_del.json()["ok"] is True

    # Assistant probe endpoint
    r_probe = client.post("/api/assistant/probe", json={})
    assert r_probe.status_code == 200
    assert r_probe.json()["connected"] is True


def test_run_bash_opt_in_and_guardrail(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    harness_default = DiagnosticHarness(lambda: cfg)
    assert "run_bash" not in harness_default.active_tool_names()

    harness_bash = DiagnosticHarness(lambda: cfg, allow_bash=True)
    assert "run_bash" in harness_bash.active_tool_names()

    # Safe command runs
    ok_res = harness_bash.registry.execute("run_bash", {"command": "echo ucm-ok"})
    assert ok_res.ok
    assert "ucm-ok" in ok_res.output

    # Dangerous destructive command blocked
    blocked = harness_bash.registry.execute("run_bash", {"command": "rm -rf /"})
    assert not blocked.ok
    assert "已拦截高危" in blocked.output


def test_acceptance_configure_run_and_read_report(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    service = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    harness = DiagnosticHarness(
        lambda: service.config,
        is_running_provider=lambda: bool(service.running),
        service_provider=lambda: service,
    )

    # 1. Configure test items + smoke preset
    res_cfg = harness.registry.execute(
        "configure_acceptance",
        {"items": ["perf", "multiturn"], "smoke": True},
    )
    assert res_cfg.ok
    assert service.config.run_items() == ["perf", "multiturn"]
    assert res_cfg.data["smoke_applied"] is True

    # 2. Run acceptance test (same endpoint -> automatically blocks self)
    assert harness.is_same_endpoint() is True
    res_run = harness.registry.execute("run_acceptance_test", {"items": ["perf"]})
    assert res_run.ok
    assert res_run.data["blocked_self_for_same_endpoint"] is True
    assert "perf" in res_run.data["items"]
    run_id = res_run.data["run_id"]

    # 3. Read & analyze the generated report
    res_rep = harness.registry.execute("read_acceptance_report", {"run_id": run_id})
    assert res_rep.ok
    assert res_rep.data["run_id"] == run_id
    assert "perf" in res_rep.data["items"]


def test_vdbench_config_parser_and_bottleneck_analysis(tmp_path: Path) -> None:
    from ucm_accept.harness.vdbench import (
        build_vdbench_config,
        parse_vdbench_config,
        parse_vdbench_summary,
    )

    cfg_text = build_vdbench_config(test_dir="/mnt/fs1", mode="wr", elapsed=60, threads=64, xfersize="64k")
    assert "anchor=/mnt/fs1" in cfg_text
    assert "rd=rd_write" in cfg_text and "rd=rd_read" in cfg_text

    parsed_cfg = parse_vdbench_config(cfg_text)
    assert "/mnt/fs1" in parsed_cfg["anchors"]
    assert "64k" in parsed_cfg["xfersizes"]
    assert "o_direct" in parsed_cfg["openflags"]

    sample_summary = """
    <pre>
    Starting RD=rd_write; elapsed=10; fwdrate=max
    16:40:01.001         1     1200.00      75.00   65536   82.50   0.00
    16:40:02.001         2     1300.00      81.25   65536   78.10   0.00
    16:40:03.001         3     1100.00      68.75   65536   95.40   0.00
    16:40:04.001   avg_2-3     1200.00      75.00   65536   86.75   0.00
    </pre>
    """
    parsed = parse_vdbench_summary(sample_summary)
    assert parsed["stats"]["sample_count"] == 3
    assert parsed["stats"]["mb_per_sec"]["avg"] == 75.0
    assert any("高延迟" in h for h in parsed["bottleneck_hints"])

    # Tool: analyze_vdbench_result on a directory
    vdb_dir = tmp_path / "outputs" / "diagnostics" / "vdbench" / "vdb-demo"
    (vdb_dir / "output").mkdir(parents=True)
    (vdb_dir / "workload.vdb").write_text(cfg_text, encoding="utf-8")
    (vdb_dir / "output" / "summary.html").write_text(sample_summary, encoding="utf-8")

    cfg = _make_config(tmp_path)
    harness = DiagnosticHarness(lambda: cfg)
    res = harness.registry.execute("analyze_vdbench_result", {"path": str(vdb_dir)})
    assert res.ok
    assert res.data["parsed"]["stats"]["mb_per_sec"]["avg"] == 75.0
    assert "/mnt/fs1" in res.data["config_parsed"]["anchors"]
