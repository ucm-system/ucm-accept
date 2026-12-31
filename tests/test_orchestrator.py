from __future__ import annotations

import json
from pathlib import Path

import pytest

from ucm_accept.config import Config
from ucm_accept.engine.mock import MockEngine
from ucm_accept.models import Status
from ucm_accept.orchestrator import Orchestrator


def test_mock_full_acceptance(config: Config):
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(profile="nominal", delay_ms=0))
    report = orchestrator.run_all()
    assert report.conclusion == "通过"
    assert set(report.items) == {"perf", "multiturn", "accuracy"}
    assert all(item.status == Status.PASSED for item in report.items.values())
    assert (orchestrator.run_dir / "report.html").exists()
    assert (orchestrator.run_dir / "report.json").exists()
    data = json.loads((orchestrator.run_dir / "report.json").read_text(encoding="utf-8"))
    assert data["conclusion"] == "通过"
    assert len(data["items"]) == 3
    # 模拟模式也保留可追溯的执行命令
    assert data["items"]["perf"]["detail"]["command"]
    assert "模拟模式" in data["items"]["perf"]["detail"]["command"]


def test_mock_partial_report_is_incomplete(config: Config):
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator.run_item("perf")
    assert orchestrator.report.conclusion == "未完成"
    assert set(orchestrator.report.items) == {"perf"}


def test_run_all_with_subset_keys(config: Config):
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    report = orchestrator.run_all(["sla", "perf"])
    assert set(report.items) == {"perf", "sla"}
    assert report.selected == ["perf", "sla"]
    # 结论只按所选范围计算，不会因为其它三项未跑而判“未完成”
    assert report.conclusion == "通过"
    data = json.loads((orchestrator.run_dir / "report.json").read_text(encoding="utf-8"))
    assert data["selected"] == ["perf", "sla"]
    assert data["conclusion"] == "通过"


def test_run_all_respects_config_run_items(config: Config):
    config.set("run.items", ["perf", "multiturn"])
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    report = orchestrator.run_all()
    assert set(report.items) == {"perf", "multiturn"}
    assert report.conclusion == "通过"


def test_run_all_subset_drops_stale_items(config: Config):
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator.run_all()          # 先跑全部
    report = orchestrator.run_all(["perf", "sla"])  # 再跑子集
    assert set(report.items) == {"perf", "sla"}
    assert report.selected == ["perf", "sla"]
    assert report.conclusion == "通过"


def test_run_all_empty_keys_rejected(config: Config):
    from ucm_accept.errors import UCMAcceptError

    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    with pytest.raises(UCMAcceptError):
        orchestrator.run_all([])


def test_accuracy_respects_dataset_enabled(config: Config):
    config.set("accuracy.datasets.gpqa.enabled", False)
    config.set("accuracy.datasets.longbench_v2.enabled", False)
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    item = orchestrator.run_item("accuracy")
    assert item.status == Status.PASSED
    ran = {dataset["key"] for dataset in item.detail["datasets"]}
    assert ran == {"gsm8k", "general_fc"}


def test_mock_degraded_profile_fails_sla(config: Config):
    config.set("sla.mode", "auto_tune")
    config.set("run.items", ["perf", "multiturn", "sla", "accuracy", "agent"])
    orchestrator = Orchestrator(config, MockEngine(profile="degraded", delay_ms=0))
    report = orchestrator.run_all()
    assert report.items["sla"].status == Status.FAILED
    assert report.items["accuracy"].status == Status.WARNING
    assert report.conclusion == "不通过"


def test_multiturn_scenario_builtin(config: Config):
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    item = orchestrator.run_item("multiturn", scenario="share_gpt_zh")
    assert item.status == Status.PASSED
    assert item.detail["scenario"] == "share_gpt_zh"
    assert item.detail["label"] == "日常对话（中文）"


def test_accuracy_single_run_is_warning(config: Config):
    config.set("accuracy.runs", 1)
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    item = orchestrator.run_item("accuracy")
    assert item.status == Status.WARNING
    assert "无法判定" in item.summary


def test_agent_degraded_passes_when_completed(config: Config):
    config.set("agent.context_detected", 32768)
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    item = orchestrator.run_item("agent")
    assert item.status == Status.PASSED
    assert item.detail["degraded"] is True
    assert "smoke" in item.summary


def test_sla_auto_tune_mode(config: Config):
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    item = orchestrator.run_item("sla")
    assert item.detail["strategy"] == "native"
    assert item.status in {Status.PASSED, Status.WARNING, Status.FAILED}
    assert "avg / p99" in item.detail["note"]


def test_progress_events_are_monotonic(config: Config):
    events = []
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0), progress=events.append)
    orchestrator.run_item("perf")
    assert events
    overall = [event.overall for event in events]
    assert all(0 <= value <= 1 for value in overall)
    assert overall[-1] == 1.0


def test_cancel_flag_is_reset_for_next_run(config: Config):
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator.cancel()
    item = orchestrator.run_item("perf")
    assert item.status == Status.PASSED


def test_progress_snapshot_tracks_items_and_steps(config: Config):
    config.set("sla.mode", "auto_tune")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator.run_item("perf")
    snap = orchestrator.progress_snapshot()
    assert snap["run_id"] == orchestrator.run_id
    assert snap["running"] is False
    assert snap["overall"] == 1.0
    items = {item["key"]: item for item in snap["items"]}
    assert items["perf"]["status"] == "passed"
    assert items["perf"]["fraction"] == 1.0
    assert items["perf"]["summary"]
    assert items["multiturn"]["status"] == "skipped"
    assert items["multiturn"]["selected"] is False


def test_tqdm_heartbeat_updates_fraction_and_step(config: Config):
    """长 EvalScope 子进程的 tqdm 心跳行应推动项内进度，而不是停在步骤起始值。"""
    from ucm_accept.models import ItemResult, Status

    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator._current = ItemResult(key="perf", name="基础性能测试", status=Status.RUNNING)
    orchestrator._begin_step("第 1/1 组 · 并发 8", 0.0, 1.0)
    events = []
    orchestrator.progress = events.append
    log = orchestrator._log_fn()
    log("2026-12-21 23:00:00 - evalscope - INFO - Generating[requests]  50%| 32/64 [Elapsed: 00:02]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.10) < 0.01  # 生成阶段占步骤前 20%
    log("2026-12-21 23:00:00 - evalscope - INFO - Processing[parallel_8_number_64]  45%| 29/64 [Elapsed: 00:10]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.56) < 0.01  # 处理阶段 20% + 45% * 80%
    assert "Processing" in snap["step"]
    assert any(e.level == "progress" and abs(e.fraction - 0.56) < 0.01 for e in events)
    # 普通日志行仍然产出日志事件
    log("ordinary line")
    assert any(e.level == "info" and e.message == "ordinary line" for e in events)


def test_agentx_aiperf_progress_maps_phases_monotonically(config: Config):
    """AgentX 的 AIPerf 多阶段进度条应映射到项内进度并显示中文阶段，不刷普通日志。"""
    from ucm_accept.models import ItemResult, Status

    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator._current = ItemResult(key="agent", name="Agent 场景测试", status=Status.RUNNING)
    orchestrator._begin_step("Agent 长会话测试（标准 256K）", 0.0, 1.0)
    events = []
    orchestrator.progress = events.append
    log = orchestrator._log_fn()

    log("WekaTraceLoader: spawning 8 worker process(es) for parallel reconstruction of 400 trace(s)")
    snap = orchestrator.progress_snapshot()
    assert snap["fraction"] == 0.0
    assert "重建数据集 0/400" in snap["step"] and "worker" in snap["step"]

    log("WekaTraceLoader: reconstructed 100/400 (25%) in 1.0s (100.0 traces/s)")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.0375) < 0.01  # 重建阶段占 0~15%
    assert "重建数据集 100/400" in snap["step"]

    log("WekaTraceLoader: workers finished in 2.0s; assembling Conversation objects")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.147) < 0.01
    assert "汇总会话" in snap["step"]

    log("Warmup:  50% |██████| [00:01<00:01]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.165) < 0.01
    assert "预热" in snap["step"] and "50%" in snap["step"]
    assert snap["step"].count("Agent 长会话测试") == 1

    log("Profiling:  25% |█████| [00:20<01:00]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.375) < 0.01  # 20% + 25% * 70%
    assert "压测采样" in snap["step"] and "25%" in snap["step"]

    log("Profiling: 1,200/2,500 |████|  48% [00:30<01:30]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.536) < 0.01
    assert "压测采样 1200/2500" in snap["step"]

    log("Profiling: 100% |██████| [01:00<00:00]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.90) < 0.01
    assert snap["fraction"] < 1.0  # 采样结束不等于整项完成，后面还要汇总记录

    log("Processing Records: 50/100 |████| 50% [00:01<00:01]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.965) < 0.01
    assert "汇总记录" in snap["step"] and "50/100" in snap["step"]

    assert any(e.level == "progress" and "压测采样" in e.step for e in events)
    assert not any(
        e.level == "info" and ("Profiling" in e.message or "Processing Records" in e.message)
        for e in events
    )


def test_agentx_warmup_processing_records_does_not_jump_to_final(config: Config):
    """回归：Warmup 结束时的 Processing Records 0/N 不能把进度提前抬到最终 94%–99%。"""
    from ucm_accept.models import ItemResult, Status

    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator._current = ItemResult(key="agent", name="Agent 场景测试", status=Status.RUNNING)
    orchestrator._begin_step("Agent 长会话测试（标准 256K）", 0.0, 1.0)
    events = []
    orchestrator.progress = events.append
    log = orchestrator._log_fn()

    log("Warmup: 4/4 |██████| 100% [00:02<00:00]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.18) < 0.01

    # 实测 Warmup 结束会紧跟一条 Processing Records 0/4（属于预热收尾）
    log("Processing Records: 0/4 |          | 0% [00:00<00:01]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.18) < 0.01
    assert "预热收尾" in snap["step"]

    # 进入 Profiling 后不能因全局单调取大锁死在 94%
    log("Profiling:  1% |█         | [00:05<08:55]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.207) < 0.01
    assert "压测采样" in snap["step"] and "1%" in snap["step"]

    # 即使 Warmup 的 Processing Records 心跳晚到，也不应抢占最终汇总阶段
    log("Processing Records: 0/4 |          | 0% [00:00<00:01]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.207) < 0.01
    assert "压测采样" in snap["step"]

    log("Profiling: 97% |█████████ | [08:15<00:15]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.879) < 0.01

    # 压测采样接近结束后才进入最终汇总阶段
    log("Processing Records: 0/488 |          | 0% [00:00<00:03]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.94) < 0.01
    assert "汇总记录" in snap["step"] and "0/488" in snap["step"]

    log("Processing Records: 488/488 |██████| 100% [00:03<00:00]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.99) < 0.01
    assert "汇总记录" in snap["step"]

    fractions = [e.fraction for e in events]
    assert all(b >= a - 1e-9 for a, b in zip(fractions, fractions[1:], strict=False))


def test_agentx_profiling_grace_period_after_profiling(config: Config):
    """Profiling 完成后的 Grace Period 才能进入 90%–94% 区间。"""
    from ucm_accept.models import ItemResult, Status

    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator._current = ItemResult(key="agent", name="Agent 场景测试", status=Status.RUNNING)
    orchestrator._begin_step("Agent 长会话测试（标准 256K）", 0.0, 1.0)
    log = orchestrator._log_fn()

    # Profiling 还没怎么跑时，Grace Period 行属于异常早到，忽略
    log("Profiling:  1% |█         | [00:05<08:55]")
    log("Profiling Grace Period: 0% |          | [00:00<00:05]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.207) < 0.01
    assert "压测采样" in snap["step"]

    log("Profiling: 100% |██████████| [08:30<00:00]")
    log("Profiling Grace Period: 50% |█████     | [00:02<00:02]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.92) < 0.01
    assert "压测收尾" in snap["step"]

    log("Processing Records: 0/488 |          | 0% [00:00<00:03]")
    snap = orchestrator.progress_snapshot()
    assert abs(snap["fraction"] - 0.94) < 0.01
    assert "汇总记录" in snap["step"]


def test_multiturn_multi_scenario_overall_is_monotonic(config: Config):
    config.set("run.items", ["multiturn"])
    events = []
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0), progress=events.append)
    orchestrator.run_item("multiturn", scenario=["share_gpt_zh", "share_gpt_en"])
    overall = [event.overall for event in events]
    assert overall
    assert all(0.0 <= value <= 1.0 for value in overall)
    # 多场景不再每个子场景重置 overall 到 0（除最开始的启动事件）
    after_start = [value for value in overall if value > 0]
    assert all(b >= a - 1e-9 for a, b in zip(after_start, after_start[1:], strict=False))


def test_agent_memory_preflight_blocks_low_memory(config: Config, monkeypatch: pytest.MonkeyPatch):
    import ucm_accept.orchestrator as orch_mod
    config.set("agent.memory.enforce", True)
    config.set("agent.memory.min_available_gb", 12)
    config.set("agent.context_detected", 262144)  # 标准 256K 分支（非降级 smoke）
    monkeypatch.setattr(orch_mod, "available_memory_bytes", lambda: 7 * 2**30)
    engine = MockEngine(delay_ms=0)
    engine.mode = "live"  # 模拟实机引擎：触发内存预检拦截
    orchestrator = Orchestrator(config, engine)
    item = orchestrator.run_item("agent")
    assert item.status == Status.FAILED
    message = item.error
    assert "可用内存" in message
    assert "12" in message
    assert "force_smoke" in message


def test_agent_memory_preflight_warns_when_not_enforced(config: Config, monkeypatch: pytest.MonkeyPatch):
    import ucm_accept.orchestrator as orch_mod

    config.set("agent.memory.enforce", False)
    config.set("agent.context_detected", 262144)
    monkeypatch.setattr(orch_mod, "available_memory_bytes", lambda: 7 * 2**30)
    events = []
    engine = MockEngine(delay_ms=0)
    engine.mode = "live"
    orchestrator = Orchestrator(config, engine, progress=events.append)
    item = orchestrator.run_item("agent")
    assert item.status in {Status.PASSED, Status.WARNING}
    assert any(e.level == "warning" and "可用内存" in e.message for e in events)


def test_sla_structured_log_progress(config: Config):
    """SLA 阶段 tqdm 会按探针重置，进度应由 Testing / Binary search 结构化日志推进。"""
    from ucm_accept.models import ItemResult, Status

    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    orchestrator._current = ItemResult(key="sla", name="SLA 自动调优", status=Status.RUNNING)
    orchestrator._begin_step("SLA 自动调优（搜索并发 2–256）", 0.0, 1.0)
    log = orchestrator._log_fn()
    log("Starting SLA Auto-tune for parallel")
    assert orchestrator.progress_snapshot()["fraction"] == 0.02
    log("Binary search in [2, 256]")
    assert orchestrator.progress_snapshot()["fraction"] == 0.30
    log("Binary search checking: 128")
    assert orchestrator.progress_snapshot()["fraction"] == 0.38
    # 内部 Processing 进度条不应把进度拉回 0
    before = orchestrator.progress_snapshot()["fraction"]
    log("Processing[parallel_128_number_200]  10%| 20/200 [Elapsed: 00:01]")
    assert orchestrator.progress_snapshot()["fraction"] == before
    log("SLA Auto-tune finished. Best observed parallel: 160")
    assert orchestrator.progress_snapshot()["fraction"] == 0.98


def test_tokenizer_missing_chat_template_uses_runtime_overlay(config: Config, tmp_path):
    """内置/自定义 tokenizer 缺 chat_template 时，编排层返回带同族模板的运行目录覆盖。"""
    hub = tmp_path / "hub"
    tok_dir = hub / "tokenizers" / "DeepSeek-V4-Flash"
    tok_dir.mkdir(parents=True)
    (hub / "manifest.json").write_text("{}", encoding="utf-8")
    (tok_dir / "tokenizer.json").write_text("{}", encoding="utf-8")
    (tok_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    config.set("app.assets_dir", str(hub))
    config.set("endpoint.model", "DeepSeek-V4-Flash")
    config.set("perf.tokenizer_path", "DeepSeek-V4-Flash")
    orchestrator = Orchestrator(config, MockEngine(delay_ms=0))
    resolved = Path(orchestrator._tokenizer())
    assert resolved != tok_dir
    assert (resolved / "chat_template.jinja").is_file()
    assert (resolved / "tokenizer.json").exists()
    # 源资产包目录不被修改
    assert not (tok_dir / "chat_template.jinja").exists()
    # perf 参数拿到的是覆盖后的路径
    assert orchestrator._perf_params().tokenizer_path == str(resolved)


def test_empty_tokenizer_blocked_in_live_mode(config: Config):
    from ucm_accept.errors import AssetError

    config.set("run.items", ["accuracy"])
    config.set("perf.tokenizer_path", "")
    engine = MockEngine(delay_ms=0)
    engine.mode = "live"
    orchestrator = Orchestrator(config, engine)
    with pytest.raises(AssetError, match="Tokenizer"):
        orchestrator._tokenizer()


def test_doctor_fails_on_empty_tokenizer(config: Config):
    from ucm_accept.doctor import run_doctor

    config.set("run.items", ["accuracy"])
    config.set("perf.tokenizer_path", "")
    config.set("run.items", ["perf"])  # 直接 set 绕过 validate 模拟脏配置
    results = run_doctor(config, mock=True)
    tok = [r for r in results if r.name == "Tokenizer"]
    assert tok and tok[0].status == "fail"

