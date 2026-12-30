"""CLI 非交互参数与交互式菜单（与 GUI 功能一致性）全面回归测试。"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
import yaml

from ucm_accept import cli as cli_mod
from ucm_accept.cli import main as cli_main
from ucm_accept.config import Config
from ucm_accept.service import AcceptanceService


def test_cli_smoke_bundle_compare_and_rerun_merge(tmp_path: Path):
    """覆盖 --smoke / --bundle / --report / --item --rerun-from / --compare 全链路。"""
    outputs = tmp_path / "outputs"
    html_out = tmp_path / "run1.html"
    zip_out = tmp_path / "run1.zip"

    # 1. --smoke + --items perf + --bundle + --report
    code = cli_main([
        "--mock", "--fast", "--smoke",
        "--items", "perf",
        "--company", "基准客户A",
        "--outputs", str(outputs),
        "--report", str(html_out),
        "--bundle", str(zip_out),
    ])
    assert code == 0
    assert html_out.is_file()
    assert zip_out.is_file()
    with zipfile.ZipFile(zip_out) as zf:
        names = zf.namelist()
        assert any(n.endswith("report.json") for n in names)
        assert any(n.endswith("report.html") for n in names)
        assert not any("_local_dataset" in n for n in names)

    run1_dirs = sorted((outputs / "runs").iterdir())
    assert len(run1_dirs) == 1
    run1_id = run1_dirs[0].name
    r1_data = json.loads((run1_dirs[0] / "report.json").read_text(encoding="utf-8"))
    assert r1_data["config_snapshot"]["perf"]["groups"][0]["input"] == 1024
    assert r1_data["config_snapshot"]["agent"]["force_smoke"] is True

    # 2. --item accuracy --rerun-from <run1_id>：单测项补跑也能合并历史 perf
    code2 = cli_main([
        "--mock", "--fast", "--smoke",
        "--item", "accuracy",
        "--rerun-from", run1_id,
        "--company", "升级客户B",
        "--outputs", str(outputs),
    ])
    assert code2 == 0
    run_dirs = sorted((outputs / "runs").iterdir())
    assert len(run_dirs) == 2
    run2_dir = next(d for d in run_dirs if d.name != run1_id)
    run2_id = run2_dir.name
    r2_data = json.loads((run2_dir / "report.json").read_text(encoding="utf-8"))
    assert r2_data["items"]["perf"]["status"] == "passed"
    assert r2_data["items"]["accuracy"]["status"] in {"passed", "warning"}

    # 3. --compare 非交互生成多结果对比报告
    cmp_html = tmp_path / "compare.html"
    code3 = cli_main([
        "--compare", f"{run1_id},{run2_id}",
        "--outputs", str(outputs),
        "--report", str(cmp_html),
    ])
    assert code3 == 0
    text = cmp_html.read_text(encoding="utf-8")
    assert "基准客户A" in text and "升级客户B" in text


def test_cli_agent_variant_force_smoke_and_save_config(tmp_path: Path):
    """覆盖 --agent-variant 1m / --force-smoke / --metrics-endpoints / --save-config。"""
    saved = tmp_path / "saved.yaml"
    code = cli_main([
        "--base-url", "http://10.0.0.1:8000/v1",
        "--model", "qwen3-32b",
        "--api-key", "sk-secret-do-not-save",
        "--agent-variant", "1m",
        "--force-smoke",
        "--metrics-endpoints", "10.0.0.1:8000,10.0.0.2:8000",
        "--verify-ssl",
        "--use-proxy",
        "--save-config", str(saved),
    ])
    assert code == 0
    data = yaml.safe_load(saved.read_text(encoding="utf-8"))
    assert data["agent"]["dataset_variant"] == "full"
    assert data["agent"]["force_smoke"] is True
    assert data["endpoint"]["api_key"] == ""
    assert data["endpoint"]["verify_ssl"] is True
    assert data["endpoint"]["no_proxy"] is False
    assert data["endpoint"]["metrics_endpoints"] == ["10.0.0.1:8000", "10.0.0.2:8000"]


def test_cli_interactive_perf_multigroup_and_preset_reset_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """交互式菜单支持多组 perf 增删改、快速冒烟、恢复标准默认与保存 YAML。"""
    cfg = Config.load()
    cfg.set("app.report_dir", str(tmp_path / "outputs"))
    service = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    saved_yaml = tmp_path / "interactive.yaml"

    # 依次进入：[1]基础性能 -> + 新增一组(16,32; 128; 16384; 256; 80; 16) -> -3 删除第3组 -> B返回
    # -> F 快速冒烟 -> R 恢复标准默认 -> W 保存配置 -> B退出配置菜单
    answers = iter([
        "1",
        "+", "16,32", "128", "16384", "256", "80", "16",
        "-3",
        "B",
        "F",
        "R",
        "W", str(saved_yaml),
        "B",
    ])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    monkeypatch.setattr(cli_mod, "_STDIN_EOF", False)

    cli_mod._config_menu(service)

    # 恢复标准默认后应回到 2 组且 saved_yaml 已落盘
    assert len(service.config.get("perf.groups")) == 2
    assert service.config.get("perf.groups")[0]["input"] == 32768
    assert saved_yaml.is_file()


def test_cli_interactive_service_and_agent_full_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """交互式 [S] 服务菜单与 [C]->[5] Agent 菜单覆盖全部 GUI 可配字段。"""
    cfg = Config.load()
    cfg.set("app.report_dir", str(tmp_path / "outputs"))
    service = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)

    # _service_menu 输入顺序：
    # base_url, model, api_key, no_proxy, verify_ssl, metrics_enabled, metrics_endpoints,
    # title, company, operator, hardware, inf_engine, ucm_ver, probe(N), tokenizer(q)
    svc_answers = iter([
        "http://10.1.2.3:8080/v1", "deepseek-v3", "",
        "n", "y", "y", "10.1.2.3:8080,10.1.2.4:8080",
        "定制验收报告", "某客户", "张三", "8x910B", "vLLM 0.8.5", "UCM-1.6.4",
        "N", "q",
    ])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(svc_answers))
    monkeypatch.setattr(cli_mod, "_STDIN_EOF", False)
    cli_mod._service_menu(service)

    assert service.config.get("endpoint.base_url") == "http://10.1.2.3:8080/v1"
    assert service.config.get("endpoint.no_proxy") is False
    assert service.config.get("endpoint.verify_ssl") is True
    assert service.config.get("endpoint.metrics_endpoints") == ["10.1.2.3:8080", "10.1.2.4:8080"]
    assert service.config.get("report.title") == "定制验收报告"
    assert service.config.get("report.environment.hardware") == "8x910B"

    # _config_agent 输入顺序：
    # context, duration(min), variant, force_smoke, parallel, dataset_path, workers, mem_enforce
    ag_answers = iter([
        "1048576", "20", "1m", "y", "2", "/tmp/my-traces", "2", "n",
    ])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(ag_answers))
    monkeypatch.setattr(cli_mod, "_STDIN_EOF", False)
    cli_mod._config_agent(service)

    assert service.config.get("agent.context_required") == 1048576
    assert service.config.get("agent.duration_s") == 1200
    assert service.config.get("agent.dataset_variant") == "full"
    assert service.config.get("agent.force_smoke") is True
    assert service.config.get("agent.dataset_path") == "/tmp/my-traces"
    assert service.config.get("agent.weka_parallel_workers") == "2"
    assert service.config.get("agent.memory.enforce") is False


def test_cli_interactive_rerun_merge_and_export_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """交互式 [M] 补跑合并与 [E] 选择历史报告打包 zip。"""
    outputs = tmp_path / "outputs"
    cfg = Config.load()
    cfg.set("app.report_dir", str(outputs))
    service = AcceptanceService(cfg, mode="mock", mock_delay_ms=0)
    service.run_all(keys=["perf"])

    # [M] 补跑合并：选第 1 份，输入 accuracy
    m_answers = iter(["1", "accuracy"])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(m_answers))
    monkeypatch.setattr(cli_mod, "_STDIN_EOF", False)
    cli_mod._rerun_merge_menu(service, cli_mod._progress_printer())

    rep = service.current_report()
    assert rep is not None
    assert rep.items["perf"].status.value == "passed"
    assert rep.items["accuracy"].status.value == "passed"

    # [E] 导出：2 份历史报告选第 1 份 -> [3] 打包 zip
    zip_dest = tmp_path / "exported.zip"
    e_answers = iter(["1", "3", str(zip_dest)])
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(e_answers))
    monkeypatch.setattr(cli_mod, "_STDIN_EOF", False)
    cli_mod._export_menu(service)
    assert zip_dest.is_file()
