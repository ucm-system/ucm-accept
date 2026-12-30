from __future__ import annotations

import json
from pathlib import Path

from ucm_accept.config import Config
from ucm_accept.engine.base import AgentParams, Endpoint
from ucm_accept.engine.evalscope_engine import EvalScopeEngine
from ucm_accept.engine.mock import MockEngine
from ucm_accept.orchestrator import Orchestrator

FULL_REPO = "evalscope--cc-traces-weka-062126"
K256_REPO = "evalscope--cc-traces-weka-062126-256k"


def _make_hub(root: Path, *, full: bool, k256: bool) -> Path:
    """造一个最小资产包：manifest + AgentX traces 快照。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    for enabled, repo in ((full, FULL_REPO), (k256, K256_REPO)):
        if not enabled:
            continue
        snap = root / "modelscope-cache" / "datasets" / repo / "snapshots" / "rev1"
        snap.mkdir(parents=True, exist_ok=True)
        (snap / "traces.jsonl").write_text('{"id": "t1"}\n', encoding="utf-8")
    return root


def _orchestrator(config: Config, hub: Path) -> Orchestrator:
    config.set("app.assets_dir", str(hub))
    return Orchestrator(config, MockEngine(delay_ms=0))


def test_agent_traces_prefers_256k_when_present(config: Config, tmp_path: Path):
    """目标上下文 ≥128K 且资源包带 256k traces：直读本地 256k 快照。"""
    hub = _make_hub(tmp_path / "hub", full=True, k256=True)
    orch = _orchestrator(config, hub)
    path, variant = orch._agent_traces(262144)
    assert variant == "256k"
    assert K256_REPO in path and path.endswith("rev1")


def test_agent_traces_falls_back_to_full(config: Config, tmp_path: Path):
    """资源包只带 full（v1.5.6 及更早的包）：退回 full 并给出告警，绝不去联网。"""
    hub = _make_hub(tmp_path / "hub", full=True, k256=False)
    orch = _orchestrator(config, hub)
    messages: list[str] = []
    orch.progress = lambda event: messages.append(getattr(event, "message", ""))  # type: ignore[assignment]
    path, variant = orch._agent_traces(262144)
    assert variant == "full"
    assert FULL_REPO in path
    assert any("256k" in m and "full" in m for m in messages), messages


def test_agent_traces_uses_full_1m_for_large_target(config: Config, tmp_path: Path):
    """目标上下文 >256K（如 512K / 1M）按长度自动选用 full（1M 全量版）；≤256K 用 256k 版。"""
    hub = _make_hub(tmp_path / "hub", full=True, k256=True)
    orch = _orchestrator(config, hub)
    path_1m, variant_1m = orch._agent_traces(1048576)
    assert variant_1m == "full"
    assert FULL_REPO in path_1m
    path_small, variant_small = orch._agent_traces(65536)
    assert variant_small == "256k"
    assert K256_REPO in path_small
    # 支持 1m 作为 full 的友好别名
    path_alias, variant_alias = orch._agent_traces(262144, preferred_variant="1m")
    assert variant_alias == "full"
    assert FULL_REPO in path_alias


def test_agent_traces_empty_hub_returns_blank(config: Config, tmp_path: Path):
    """资源包里两个变体都没有：返回空，交给 AgentX 在线解析（保持既有行为）。"""
    hub = _make_hub(tmp_path / "hub", full=False, k256=False)
    orch = _orchestrator(config, hub)
    assert orch._agent_traces(262144) == ("", "")


def test_engine_uses_explicit_variant(tmp_path: Path, config: Config, fake_evalscope: Path):
    """编排层显式指定变体时，引擎不能再按目标上下文推回 256k。"""
    config.set("evalscope.executable", str(fake_evalscope))
    engine = EvalScopeEngine(config)
    params = AgentParams(
        target_context=262144,
        context_detected=262144,
        parallel=4,
        duration_s=900,
        degraded=False,
        variant="full",
        dataset_path="/tmp/traces",
    )
    argv = engine._agent_argv(
        Endpoint(base_url="http://127.0.0.1:8801/v1", model="m"), params, tmp_path / "agent"
    )
    scenario = json.loads(argv[argv.index("--scenario") + 1])
    assert scenario["variant"] == "full"
    assert scenario["max_context_length"] == 262144
    assert "--dataset-path" in argv


def test_engine_defaults_variant_from_context(tmp_path: Path, config: Config, fake_evalscope: Path):
    config.set("evalscope.executable", str(fake_evalscope))
    engine = EvalScopeEngine(config)
    ep = Endpoint(base_url="http://127.0.0.1:8801/v1", model="m")
    params_256k = AgentParams(
        target_context=262144,
        context_detected=262144,
        parallel=4,
        duration_s=900,
        degraded=False,
    )
    argv = engine._agent_argv(ep, params_256k, tmp_path / "agent")
    scenario = json.loads(argv[argv.index("--scenario") + 1])
    assert scenario["variant"] == "256k"
    assert "--dataset-path" not in argv

    params_1m = AgentParams(
        target_context=1048576,
        context_detected=1048576,
        parallel=4,
        duration_s=900,
        degraded=False,
    )
    argv_1m = engine._agent_argv(ep, params_1m, tmp_path / "agent-1m")
    scenario_1m = json.loads(argv_1m[argv_1m.index("--scenario") + 1])
    assert scenario_1m["variant"] == "full"


def _hub_with_tokenizer(root: Path, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    (root / "tokenizers" / name).mkdir(parents=True, exist_ok=True)
    (root / "tokenizers" / name / "tokenizer.json").write_text("{}", encoding="utf-8")
    (root / "tokenizers" / name / "chat_template.jinja").write_text("{{ messages }}", encoding="utf-8")
    return root


def test_tokenizer_falls_back_to_builtin_when_configured_path_missing(
    config: Config, tmp_path: Path
):
    """离线模板写死的绝对路径不存在时，按模型名回落到资产包内置 tokenizer。"""
    hub = _hub_with_tokenizer(tmp_path / "hub", "Qwen2.5-0.5B-Instruct")
    config.set("app.assets_dir", str(hub))
    config.set("endpoint.model", "Qwen2.5-0.5B-Instruct")
    config.set("perf.tokenizer_path", "/opt/ucm-accept/assets/tokenizers/Qwen2.5-0.5B-Instruct")
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    assert orch._tokenizer() == str(hub / "tokenizers" / "Qwen2.5-0.5B-Instruct")


def test_tokenizer_keeps_configured_path_when_it_exists(config: Config, tmp_path: Path):
    """配置路径存在时保持原样，不做回落。"""
    hub = _hub_with_tokenizer(tmp_path / "hub", "Qwen2.5-0.5B-Instruct")
    real = tmp_path / "custom-tokenizer"
    real.mkdir()
    (real / "chat_template.jinja").write_text("{{ messages }}", encoding="utf-8")
    config.set("app.assets_dir", str(hub))
    config.set("endpoint.model", "Qwen2.5-0.5B-Instruct")
    config.set("perf.tokenizer_path", str(real))
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    assert orch._tokenizer() == str(real)


def test_tokenizer_without_hub_match_keeps_raw_value(config: Config, tmp_path: Path):
    """资产包里没有匹配的 tokenizer 时保持原值，报错信息仍然指向配置本身。"""
    hub = _hub_with_tokenizer(tmp_path / "hub", "Other-Model")
    config.set("app.assets_dir", str(hub))
    config.set("endpoint.model", "Qwen2.5-0.5B-Instruct")
    config.set("perf.tokenizer_path", "Qwen/Qwen2.5-0.5B-Instruct")
    orch = Orchestrator(config, MockEngine(delay_ms=0))
    assert orch._tokenizer() == "Qwen/Qwen2.5-0.5B-Instruct"


def test_multiturn_uses_tokenizer_fallback(config: Config, tmp_path: Path):
    """多轮路径也必须走 _tokenizer()：直接读配置会绕过内置回落（v1.5.8 漏掉这一处）。"""
    hub = _hub_with_tokenizer(tmp_path / "hub", "Qwen2.5-0.5B-Instruct")
    config.set("app.assets_dir", str(hub))
    config.set("endpoint.model", "Qwen2.5-0.5B-Instruct")
    config.set("perf.tokenizer_path", "/opt/ucm-accept/assets/tokenizers/Qwen2.5-0.5B-Instruct")

    captured: dict = {}

    class _RecordingEngine(MockEngine):
        def run_multiturn(self, endpoint, params, output_dir, log=None, cancel=None):
            captured["params"] = params
            return super().run_multiturn(endpoint, params, output_dir, log, cancel)

    orch = Orchestrator(config, _RecordingEngine(delay_ms=0))
    orch.run_item("multiturn", scenario="share_gpt_zh")
    assert captured["params"].tokenizer_path == str(hub / "tokenizers" / "Qwen2.5-0.5B-Instruct")
