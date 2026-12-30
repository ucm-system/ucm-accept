"""回归测试：覆盖全面审核中发现的配置、报告、对比、离线资产、引擎、服务与 CLI 修复项。"""
from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest

from ucm_accept import assetpack
from ucm_accept.cli import main as cli_main
from ucm_accept.compare import build_compare_html
from ucm_accept.config import Config, ConfigError
from ucm_accept.doctor import run_doctor
from ucm_accept.engine.base import AgentParams, Endpoint, MultiturnParams, SlaNativeParams
from ucm_accept.engine.chat import ChatClient
from ucm_accept.engine.evalscope_engine import EvalScopeEngine
from ucm_accept.engine.mock import MockEngine
from ucm_accept.models import AcceptanceReport, ItemResult, MultiturnDetail, PerfPoint, Status
from ucm_accept.orchestrator import Orchestrator
from ucm_accept.report import render_report
from ucm_accept.service import AcceptanceService
from ucm_accept.utils import clean_user_path, sanitize_log_line_utf8


def test_config_load_user_overrides_asset_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Config.load 合并优先级必须是 内置默认 < 资产包注册表 < 用户配置。"""
    pack = tmp_path / "pack"
    (pack / "datasets").mkdir(parents=True)
    (pack / "manifest.json").write_text("{}", encoding="utf-8")
    (pack / "datasets" / "registry.yaml").write_text(
        "accuracy:\n"
        "  datasets:\n"
        "    customer_qa:\n"
        "      label: 客户问答\n"
        "      dataset: customer_qa\n"
        "      limit: 50\n"
        "      enabled: true\n",
        encoding="utf-8",
    )
    user_yaml = tmp_path / "user.yaml"
    user_yaml.write_text(
        f"app:\n  assets_dir: {pack.as_posix()}\n"
        "accuracy:\n  datasets:\n    customer_qa:\n      limit: 10\n      enabled: false\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("UCM_ASSETS_DIR", raising=False)
    cfg = Config.load(user_yaml)
    assert cfg.get("accuracy.datasets.customer_qa.limit") == 10
    assert cfg.get("accuracy.datasets.customer_qa.enabled") is False


def test_config_validate_rejects_negative_sla_and_allows_force_smoke_short_duration():
    with pytest.raises(ConfigError, match="sla.thresholds"):
        Config.load(overrides={"run": {"items": ["sla"]}, "sla": {"thresholds": {"avg_ttft_s": -5}}})
    # force_smoke: true 允许 duration_s < 900
    cfg = Config.load(
        overrides={
            "run": {"items": ["agent"]},
            "agent": {"force_smoke": True, "duration_s": 120},
        }
    )
    assert cfg.get("agent.duration_s") == 120


def test_clean_user_path_strips_windows_copy_as_path_quotes():
    assert clean_user_path('"D:\\交付\\ucm-assets.tar.xz"') == "D:\\交付\\ucm-assets.tar.xz"
    assert clean_user_path("  '/opt/ucm/assets'  ") == "/opt/ucm/assets"


def test_import_asset_pack_accepts_quoted_path_and_updates_env(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """带双引号路径可导入，且当 UCM_ASSETS_DIR 指向旧目录时应同步更新以便新包生效。"""
    old_pack = tmp_path / "old-pack"
    old_pack.mkdir()
    (old_pack / "manifest.json").write_text('{"schema_version": 1, "assets": []}', encoding="utf-8")
    monkeypatch.setenv("UCM_ASSETS_DIR", str(old_pack))

    new_pack = tmp_path / "new-pack"
    new_pack.mkdir()
    (new_pack / "manifest.json").write_text('{"schema_version": 1, "assets": []}', encoding="utf-8")

    result = assetpack.import_asset_pack(config, f'"{new_pack}"')
    assert result["problems"] == []
    assert config.get("app.assets_dir") == str(new_pack)
    import os

    assert os.environ["UCM_ASSETS_DIR"] == str(new_pack)


def test_safe_extract_rejects_escaping_symlink(tmp_path: Path):
    evil = tmp_path / "symlink_evil.tar.gz"
    with tarfile.open(evil, "w:gz") as tar:
        info = tarfile.TarInfo("link_out")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../etc/passwd"
        tar.addfile(info)
    with pytest.raises(tarfile.TarError, match="链接越界"):
        assetpack.safe_extract(evil, tmp_path / "dest")


def test_load_latest_report_does_not_create_ghost_run_dir(config: Config):
    """重启加载最近报告不应在 runs/ 下创建新的空“未完成”幽灵目录。"""
    service = AcceptanceService(config, mode="mock", mock_delay_ms=0)
    service.run_all(keys=["perf"])
    runs_before = sorted(p.name for p in (service.outputs_root / "runs").iterdir())
    assert len(runs_before) == 1

    restored = AcceptanceService(config, mode="mock", mock_delay_ms=0, outputs_root=service.outputs_root)
    assert restored.load_latest_report() is True
    runs_after = sorted(p.name for p in (service.outputs_root / "runs").iterdir())
    assert runs_after == runs_before
    assert restored.report_path() is not None and restored.report_path().exists()


def test_service_rerun_from_merges_passed_items(config: Config):
    """基于历史 run 补跑指定项时，应沿用原报告其余项并生成新合并报告。"""
    service = AcceptanceService(config, mode="mock", mock_delay_ms=0)
    base = service.run_all(keys=["perf", "multiturn"])
    base_id = base.run_id

    merged = service.run_all(keys=["accuracy"], merge_from_run_id=base_id)
    assert merged.run_id != base_id
    assert set(merged.items.keys()) == {"perf", "multiturn", "accuracy"}
    assert merged.selected == ["perf", "multiturn", "accuracy"]
    assert merged.conclusion == "通过"
    assert base_id in merged.items["perf"].summary


def test_perf_report_ttft_threshold_not_divided_by_1000_and_multi_group_table(config: Config):
    """性能报告 TTFT 目标虚线应为 30s（非 0.03s），且多组压测表格带组别列与多线图。"""
    config.set("sla.thresholds.avg_ttft_s", 30)
    config.set(
        "perf.groups",
        [
            {"parallel": [4, 8], "number": 8, "input": 32768, "output": 512, "prefix_ratio": 0.9, "prefix_count": 4},
            {"parallel": [4, 8], "number": 8, "input": 65536, "output": 512, "prefix_ratio": 0.9, "prefix_count": 4},
        ],
    )
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    orch.run_all(keys=["perf"])
    html = (orch.run_dir / "report.html").read_text(encoding="utf-8")
    assert "目标 30s" in html
    assert "目标 0.0s" not in html
    assert "组别 / 口径" in html
    assert "组1 · 32K→512" in html
    assert "组2 · 64K→512" in html
    # 验收口径章节展示实际 perf.groups 而非旧回退值，且无残留单引号
    assert "组1: 32K→512" in html
    assert "'EvalScope 原生" not in html


def test_multiturn_multi_scenario_report_and_conversations_override(config: Config):
    """多场景多轮报告应展示分场景明细，且 conversations_override 应覆盖 swe_smith 默认 256。"""
    config.set("multiturn.conversations", 4)
    config.set("multiturn.conversations_override", True)
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    orch.run_item("multiturn", scenario=["share_gpt_zh", "share_gpt_en"])
    html = render_report(orch.report)
    assert "日常对话（中文）" in html
    assert "日常对话（英文）" in html
    assert "<th>场景</th><th>状态</th>" in html
    assert "0 并发" not in html


def test_agent_report_valid_details_tag_and_force_smoke_reason(config: Config):
    """Agent 报告 <details> 标签闭合正确，且强制 smoke 不误报上下文不足。"""
    config.set("agent.force_smoke", True)
    config.set("agent.context_detected", 262144)
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    orch.run_all(keys=["agent"])
    html = (orch.run_dir / "report.html").read_text(encoding="utf-8")
    assert '<div class="details">' not in html
    assert '<details class="details">' in html
    assert "降级执行（强制 smoke）" in html
    assert "262144 < 262144" not in html


def test_accuracy_report_supports_3_runs_and_marks_failed_properly(config: Config):
    """精度报告支持 3 遍渲染，且失败项显示“失败”和“—”而非“超差”和“0.00%”。"""
    report = AcceptanceReport(
        run_id="acc-test",
        mode="live",
        endpoint={"base_url": "http://127.0.0.1:8000/v1", "model": "m"},
        started_at="2026-01-01T00:00:00+08:00",
        selected=["accuracy"],
        items={
            "accuracy": ItemResult(
                key="accuracy",
                name="精度测试",
                status=Status.FAILED,
                detail={
                    "runs_per_dataset": 3,
                    "stability_threshold": 0.01,
                    "all_stable": False,
                    "datasets": [
                        {
                            "key": "gsm8k",
                            "label": "数学推理",
                            "dataset": "gsm8k",
                            "runs": [{"index": 1, "score": 0.8}, {"index": 2, "score": 0.8}, {"index": 3, "score": 0.81}],
                            "mean": 0.8033,
                            "std": 0.0047,
                            "delta": 0.01,
                            "stable": True,
                        },
                        {
                            "key": "gpqa",
                            "label": "基础问答",
                            "dataset": "gpqa_diamond",
                            "runs": [{"index": 1, "score": None, "error": "timeout"}],
                            "mean": None,
                            "std": None,
                            "delta": None,
                            "stable": False,
                        },
                    ],
                },
            )
        },
    )
    html = render_report(report)
    assert "第 3 遍" in html
    assert '<span class="pill failed">失败</span>' in html
    assert ">0.00%<" not in html
    assert "<td class='num' title='timeout'>失败</td>" in html


def test_compare_report_shows_success_rate_completion_rate_and_agent():
    """对比报告自动序列化/兜底计算成功率与完成率，并包含 Agent 对比表。"""
    pt = PerfPoint(concurrency=8, requests=100, success_requests=98, throughput_tok_s=1200.0, ttft_avg_ms=1000.0, tpot_avg_ms=20.0)
    mt = MultiturnDetail(scenario="share_gpt_zh", label="日常对话", load_total_conversations=10, load_success_conversations=9, avg_latency_ms=1500.0)
    assert pt.to_dict()["success_rate"] == pytest.approx(0.98)
    assert mt.to_dict()["completion_rate"] == pytest.approx(0.9)

    report = AcceptanceReport(
        run_id="cmp-1",
        mode="live",
        endpoint={"base_url": "http://127.0.0.1:8000/v1", "model": "qwen3"},
        started_at="2026-01-01T00:00:00+08:00",
        config_snapshot={"report": {"environment": {"hardware": "8x910B", "ucm_version": "1.6"}}},
        items={
            "perf": ItemResult(key="perf", name="基础性能测试", status=Status.PASSED, detail={"points": [pt.to_dict()]}),
            "multiturn": ItemResult(key="multiturn", name="多轮对话测试", status=Status.WARNING, detail=mt.to_dict()),
            "agent": ItemResult(
                key="agent",
                name="Agent 场景测试",
                status=Status.PASSED,
                detail={"completion_rate": 0.99, "avg_steps": 12.5, "sessions": 4, "requests": 50, "degraded": False, "context_display": "262,144 (256K)", "submission_valid": True},
            ),
        },
    )
    html = build_compare_html([{"label": "UCM", "report": report}])
    assert "98.0%" in html
    assert "90.0%" in html
    assert "Agent 场景" in html
    assert "99.0%" in html
    assert "8x910B" in html


def test_engine_sla_respects_target_concurrency_and_dedicated_override(
    tmp_path: Path, config: Config, fake_evalscope: Path
):
    """SLA 应使用 target_concurrency 判定且不误用 evalscope.perf_command 覆写。"""
    config.set("evalscope.executable", str(fake_evalscope))
    config.set("evalscope.perf_command", ["evalscope", "perf", "--custom-only-perf"])
    engine = EvalScopeEngine(config)
    params = SlaNativeParams(
        target_context=65536,
        upper=256,
        lower=2,
        number=200,
        num_runs=1,
        number_multiplier=2,
        target_concurrency=128,
        thresholds={"avg_ttft_s": 30},
        tokenizer_path="/models/tok",
    )
    argv = engine._sla_argv(Endpoint(base_url="http://127.0.0.1:8801/v1", model="m"), params, tmp_path / "sla")
    assert "--custom-only-perf" not in argv
    assert "--sla-auto-tune" in argv
    assert "--stream" in argv
    detail = engine.run_sla_native(Endpoint(base_url="http://127.0.0.1:8801/v1", model="m"), params, tmp_path / "sla")
    # fake_evalscope 建议并发 160 >= 目标 128 -> target_met 应为 True
    assert detail.recommended_concurrency == 160
    assert detail.target_met is True


def test_engine_agent_degraded_uses_detected_context_and_multiturn_min_tokens(
    tmp_path: Path, config: Config, fake_evalscope: Path
):
    config.set("evalscope.executable", str(fake_evalscope))
    engine = EvalScopeEngine(config)
    ep = Endpoint(base_url="http://127.0.0.1:8801/v1", model="m")
    ag_params = AgentParams(
        target_context=262144,
        context_detected=32768,
        parallel=4,
        duration_s=900,
        degraded=True,
        degraded_reason="context_insufficient",
        tokenizer_path="/models/tok",
    )
    argv = engine._agent_argv(ep, ag_params, tmp_path / "agent")
    scenario = json.loads(argv[argv.index("--scenario") + 1])
    assert scenario["max_context_length"] == 32768

    mt_params = MultiturnParams(
        scenario_key="share_gpt_zh",
        scenario_label="中文对话",
        dataset_name="share_gpt_zh_multi_turn",
        dataset_path=None,
        parallel=4,
        conversations=8,
        min_turns=None,
        max_turns=None,
        min_tokens=128,
        max_tokens=512,
    )
    mt_argv = engine._multiturn_argv(ep, mt_params, tmp_path / "mt")
    assert "--min-tokens" in mt_argv and "128" in mt_argv


def test_chat_client_find_context_does_not_leak_other_model():
    client = ChatClient(Endpoint(base_url="http://127.0.0.1:8000/v1", model="target-model"))
    entries = [
        {"id": "target-model"},
        {"id": "other-model", "max_model_len": 131072},
    ]
    assert client.find_context_window(entries) is None


def test_doctor_passes_no_proxy_and_verify_ssl(config: Config, monkeypatch: pytest.MonkeyPatch):
    captured = {}

    class _FakeClient:
        def __init__(self, endpoint: Endpoint) -> None:
            captured["endpoint"] = endpoint

        def probe(self):
            from ucm_accept.engine.base import ProbeResult

            return ProbeResult(connected=True, message="ok")

        def probe_tool_calling(self):
            return True, "ok"

    import ucm_accept.doctor as doc_mod

    monkeypatch.setattr(doc_mod, "ChatClient", _FakeClient)
    config.set("endpoint.no_proxy", False)
    config.set("endpoint.verify_ssl", True)
    run_doctor(config, probe=True, mock=False)
    assert captured["endpoint"].no_proxy is False
    assert captured["endpoint"].verify_ssl is True


def test_cli_new_flags_and_scenario_with_items(tmp_path: Path):
    outputs = tmp_path / "outputs"
    code = cli_main(
        [
            "--mock",
            "--fast",
            "--items",
            "multiturn",
            "--scenario",
            "share_gpt_en",
            "--company",
            "华为云",
            "--operator",
            "李四",
            "--hardware",
            "8x910B",
            "--ucm-version",
            "UCM-1.6",
            "--outputs",
            str(outputs),
        ]
    )
    assert code == 0
    reports = list((outputs / "runs").glob("*/report.json"))
    data = json.loads(reports[0].read_text(encoding="utf-8"))
    assert data["items"]["multiturn"]["detail"]["scenario"] == "share_gpt_en"
    assert data["config_snapshot"]["report"]["company"] == "华为云"
    assert data["config_snapshot"]["report"]["environment"]["hardware"] == "8x910B"


def test_sanitize_log_line_utf8_preserves_checkmarks():
    assert sanitize_log_line_utf8("│ ✓ 通过 │") == "| ✓ 通过 |"


def test_parse_tqdm_progress_ignores_table_percentage_rows():
    """EvalScope Performance Overview 行的 `100.0%|` 不得被误判为 0% tqdm 进度条。"""
    from ucm_accept.engine.parser import parse_tqdm_progress

    assert parse_tqdm_progress("|    2 |    - |   4 | 3.91 | 125.16 | 100.0%|") is None
    assert parse_tqdm_progress("│ 2 │ - │ 4 │ 3.91 │ 125.16 │ 100.0%│") is None
    assert parse_tqdm_progress("| Metric | 1% | 5% | 10% |") is None
    # 真正的 tqdm 进度条仍能正常解析
    hit1 = parse_tqdm_progress("Processing[parallel_2_number_4]  50%| 2/4 [00:01<00:01]")
    assert hit1 is not None and hit1[0] == pytest.approx(0.5)
    hit2 = parse_tqdm_progress(" 45%|█████     | 9/20 [00:02<00:03]")
    assert hit2 is not None and hit2[0] == pytest.approx(0.45)


def test_offline_accuracy_and_sharegpt_asset_resolution(tmp_path: Path):
    """资产包短名映射、物化精度目录、ShareGPT 离线文件及快速体积校验均可正确工作。"""
    from ucm_accept import assets as assets_hub

    hub = tmp_path / "ucm-assets"
    (hub / "datasets" / "accuracy" / "general_fc").mkdir(parents=True)
    (hub / "datasets" / "accuracy" / "general_fc" / "test.jsonl").write_text('{"a": 1}\n', encoding="utf-8")
    (hub / "datasets" / "accuracy" / "general_fc" / "dataset_infos.json").write_text("{}", encoding="utf-8")
    snap_gsm = hub / "modelscope-cache" / "datasets" / "AI-ModelScope--gsm8k" / "snapshots" / "master"
    snap_gsm.mkdir(parents=True)
    (snap_gsm / "README.md").write_text("# gsm8k", encoding="utf-8")
    snap_sg = hub / "modelscope-cache" / "datasets" / "swift--sharegpt" / "snapshots" / "master"
    snap_sg.mkdir(parents=True)
    (snap_sg / "common_zh_70k.jsonl").write_text('{"conversation":[]}\n', encoding="utf-8")

    # 1. 短名也能命中 SDK snapshot 与精度目录
    assert assets_hub.find_sdk_snapshot(hub, "gsm8k") == str(snap_gsm.resolve())
    assert assets_hub.find_accuracy_dataset_dir(hub, "general_fc") == str(
        (hub / "datasets" / "accuracy" / "general_fc").resolve()
    )
    assert assets_hub.find_accuracy_dataset_dir(hub, "gsm8k") == str(snap_gsm.resolve())
    # 2. ShareGPT 离线 JSONL 命中
    sg_zh = assets_hub.find_sharegpt_file(hub, "share_gpt_zh_multi_turn")
    assert sg_zh == (snap_sg / "common_zh_70k.jsonl").resolve()
    assert assets_hub.find_sharegpt_file(hub, "share_gpt_en_multi_turn") is None
    # 3. manifest 快速体积校验（check_hash=False）
    f_rel = "datasets/accuracy/general_fc/test.jsonl"
    f_size = (hub / f_rel).stat().st_size
    (hub / "manifest.json").write_text(
        json.dumps({"assets": [{"path": f_rel, "size": f_size, "sha256": "deadbeef"}]}),
        encoding="utf-8",
    )
    total_fast, probs_fast = assets_hub.verify_manifest(hub, check_hash=False)
    assert total_fast == 1 and probs_fast == []
    total_full, probs_full = assets_hub.verify_manifest(hub, check_hash=True)
    assert total_full == 1 and any("哈希不一致" in p for p in probs_full)


def test_stage_local_snapshot_skips_dataset_infos_and_aliases_general_fc(
    tmp_path: Path, config: Config, fake_evalscope: Path
):
    """精度本地布置跳过 dataset_infos.json（保护只读资产包），并为 general_fc 补齐 default_test.jsonl。"""
    hub = tmp_path / "assets"
    fc_dir = hub / "datasets" / "accuracy" / "general_fc"
    fc_dir.mkdir(parents=True)
    (fc_dir / "test.jsonl").write_text('{"id": 1}\n', encoding="utf-8")
    (fc_dir / "dataset_infos.json").write_text('{"broken": true}', encoding="utf-8")
    config.set("app.assets_dir", str(hub))
    config.set("evalscope.executable", str(fake_evalscope))
    orch = Orchestrator(config, EvalScopeEngine(config), outputs_root=tmp_path / "out")
    run_dir = tmp_path / "out" / "stage_test"
    run_dir.mkdir(parents=True)
    staged = orch._stage_local_snapshot(run_dir, "general_fc")
    assert staged
    staged_path = Path(staged)
    assert (staged_path / "test.jsonl").exists()
    assert (staged_path / "default_test.jsonl").exists()
    assert not (staged_path / "dataset_infos.json").exists()
    # 源资产包内的 dataset_infos.json 毫发无损
    assert (fc_dir / "dataset_infos.json").exists()
    params = orch._accuracy_params("general_fc", {"dataset": "general_fc"}, 1, local_dataset_dir=staged)
    assert params.dataset_args["dataset_id"] == staged
    # 离线本地布置时 dataset_dir 必须指向运行目录下可写缓存，避免只读 :ro 资产包报 Errno 30
    assert Path(params.dataset_dir) == (orch.run_dir / "_evalscope_cache")


def test_report_sla_passed_color_and_single_point_svg_ticks():
    """SLA 达标结论卡片不被图例循环覆盖为橙色；单并发点 SVG X 轴不重复打印刻度。"""
    from ucm_accept.report import svg_line_chart

    svg = svg_line_chart([{"concurrency": 2, "val": 100.0}], lambda p: p["val"], title="T", unit="tok/s")
    assert svg.count(">2<") == 1

    rep = AcceptanceReport(
        run_id="sla-color",
        mode="live",
        endpoint={"base_url": "http://127.0.0.1:8000/v1", "model": "qwen3"},
        started_at="2026-01-01T00:00:00+08:00",
        items={
            "sla": ItemResult(
                key="sla",
                name="SLA 自动调优",
                status=Status.PASSED,
                detail={
                    "target": {"concurrency": 4, "input_length": 256, "output_tokens": 32, "thresholds": {"avg_ttft_s": 30, "avg_tpot_ms": 50}},
                    "target_met": True,
                    "satisfiable": True,
                    "recommended_concurrency": 4,
                    "probes": [{"concurrency": 4, "ttft_avg_ms": 200, "ttft_p99_ms": 250, "tpot_avg_ms": 8, "tpot_p99_ms": 10, "throughput_tok_s": 240}],
                },
            )
        },
    )
    html = render_report(rep)
    assert 'color:#15803d">达标<' in html
    assert "3. SLA 自动调优" in html


def test_accuracy_consistency_tiers_excellent_good_warn_fail():
    """精度一致性分级：优秀 <1.0pp、良好 1.0–3.0pp、关注 3.0–5.0pp、超差 >5.0pp。"""
    rep = AcceptanceReport(
        run_id="acc-tiers",
        mode="live",
        endpoint={"base_url": "http://127.0.0.1:8000/v1", "model": "qwen3"},
        started_at="2026-01-01T00:00:00+08:00",
        items={
            "accuracy": ItemResult(
                key="accuracy",
                name="精度测试",
                status=Status.FAILED,
                detail={
                    "runs_per_dataset": 2,
                    "excellent_threshold": 0.01,
                    "stability_threshold": 0.03,
                    "fail_threshold": 0.05,
                    "all_stable": False,
                    "datasets": [
                        {"key": "a", "label": "极稳", "dataset": "gsm8k", "runs": [{"index": 1, "score": 0.80}, {"index": 2, "score": 0.805}], "mean": 0.8025, "std": 0.0025, "delta": 0.005, "stable": True},
                        {"key": "b", "label": "良好项", "dataset": "gpqa", "runs": [{"index": 1, "score": 0.80}, {"index": 2, "score": 0.82}], "mean": 0.81, "std": 0.01, "delta": 0.02, "stable": True},
                        {"key": "c", "label": "关注项", "dataset": "lb", "runs": [{"index": 1, "score": 0.80}, {"index": 2, "score": 0.84}], "mean": 0.82, "std": 0.02, "delta": 0.04, "stable": False},
                        {"key": "d", "label": "超差项", "dataset": "fc", "runs": [{"index": 1, "score": 0.80}, {"index": 2, "score": 0.86}], "mean": 0.83, "std": 0.03, "delta": 0.06, "stable": False},
                    ],
                },
            )
        },
    )
    html = render_report(rep)
    assert '<span class="pill passed">优秀</span>' in html
    assert '<span class="pill passed">良好</span>' in html
    assert '<span class="pill warning">关注</span>' in html
    assert '<span class="pill failed">超差</span>' in html
    assert 'color:#c21b17">超差<' in html
