from __future__ import annotations

import sys
from pathlib import Path

import pytest

from ucm_accept.config import Config
from ucm_accept.engine.base import (
    AccuracyParams,
    AgentParams,
    Endpoint,
    MultiturnParams,
    PerfParams,
    SlaNativeParams,
)
from ucm_accept.engine.evalscope_engine import EvalScopeEngine


@pytest.fixture
def engine(tmp_path: Path, fake_evalscope: Path, config: Config) -> EvalScopeEngine:
    config.set("evalscope.executable", str(fake_evalscope))
    return EvalScopeEngine(config)


def endpoint() -> Endpoint:
    return Endpoint(base_url="http://127.0.0.1:8801/v1", model="test-model")


def test_perf_uses_native_cli_and_parses_output(tmp_path: Path, engine: EvalScopeEngine):
    params = PerfParams(
        parallel=[200],
        number=200,
        min_prompt_length=65536,
        max_prompt_length=65536,
        min_tokens=256,
        max_tokens=256,
        tokenizer_path="/models/tokenizer",
    )
    detail = engine.run_perf(endpoint(), params, tmp_path / "perf")
    assert len(detail.points) == 1
    point = detail.points[0]
    assert point.concurrency == 200
    assert point.ttft_p90_ms == 8500
    assert point.tpot_p90_ms == 45
    assert point.success_rate == 1.0
    command = (tmp_path / "perf" / "command.txt").read_text(encoding="utf-8")
    assert "evalscope perf" in command or "fake_evalscope" in command
    assert "--tokenizer-path" in command
    assert "--outputs-dir" in command
    # 启动日志横幅标注实际使用的版本与来源（fake 经 --version 探测为 1.15.0）
    assert "evalscope 1.15.0" in engine.banner


def test_accuracy_parses_native_report(tmp_path: Path, engine: EvalScopeEngine):
    params = AccuracyParams(
        key="gsm8k",
        label="数学推理",
        dataset="gsm8k",
        subset="",
        limit=100,
        run_index=1,
    )
    run = engine.run_accuracy(endpoint(), params, tmp_path / "accuracy")
    assert run.score == 0.864
    command = (tmp_path / "accuracy" / "command.txt").read_text(encoding="utf-8")
    assert "evalscope eval" in command or "fake_evalscope" in command
    assert "--datasets gsm8k" in command
    assert "--eval-batch-size 16" in command
    assert (tmp_path / "accuracy" / "ucm_accuracy_run.json").exists()


def test_multiturn_uses_builtin_dataset_name(tmp_path: Path, engine: EvalScopeEngine):
    params = MultiturnParams(
        scenario_key="share_gpt_zh",
        scenario_label="真实对话数据集（中文）",
        dataset_name="share_gpt_zh_multi_turn",
        dataset_path=None,
        parallel=4,
        conversations=12,
        min_turns=2,
        max_turns=5,
        min_tokens=128,
        max_tokens=512,
    )
    detail = engine.run_multiturn(endpoint(), params, tmp_path / "multiturn")
    assert detail.load_total_conversations == 12
    assert detail.load_success_conversations == 12
    assert detail.total_turns > 0
    command = (tmp_path / "multiturn" / "command.txt").read_text(encoding="utf-8")
    assert "--multi-turn" in command
    assert "--dataset share_gpt_zh_multi_turn" in command
    assert "--dataset-path" not in command


def test_agentx_parses_summary(tmp_path: Path, engine: EvalScopeEngine):
    params = AgentParams(
        target_context=262144,
        context_detected=262144,
        parallel=4,
        duration_s=900,
        degraded=False,
        tokenizer_path="/models/tokenizer",
    )
    detail = engine.run_agent(endpoint(), params, tmp_path / "agent")
    assert detail.completion_rate == pytest.approx(0.98)
    assert detail.sessions == 4
    assert detail.requests == 200
    assert detail.avg_steps == pytest.approx(50)
    assert detail.submission_valid is True


def test_sla_native_uses_avg_p99_thresholds(tmp_path: Path, engine: EvalScopeEngine):
    params = SlaNativeParams(
        target_context=65536,
        upper=200,
        lower=2,
        number=200,
        num_runs=1,
        number_multiplier=2,
        output_tokens=512,
        prefix_ratio=0.9,
        prefix_count=8,
        thresholds={"avg_ttft_s": 30, "avg_tpot_ms": 50},
        tokenizer_path="/models/tokenizer",
    )
    detail = engine.run_sla_native(endpoint(), params, tmp_path / "sla")
    command = (tmp_path / "sla" / "command.txt").read_text(encoding="utf-8")
    assert "--sla-auto-tune" in command
    assert "avg_ttft" in command
    assert "avg_tpot" in command
    assert "<= 30s" in command
    assert "<= 50ms" in command
    # 压测口径：输入/输出/前缀
    assert "--max-model-len" not in command
    assert "--prefix-count 8" in command
    assert "--min-tokens 512" in command
    assert detail.strategy == "native"
    assert detail.recommended_concurrency == 160


def test_escape_api_key_in_command_log(tmp_path: Path, engine: EvalScopeEngine):
    secret = "sk-very-secret"
    ep = Endpoint(base_url="http://127.0.0.1:8801/v1", model="m", api_key=secret)
    params = PerfParams(
        parallel=[20],
        number=10,
        min_prompt_length=100,
        max_prompt_length=100,
        min_tokens=16,
        max_tokens=16,
    )
    engine.run_perf(ep, params, tmp_path / "perf")
    command = (tmp_path / "perf" / "command.txt").read_text(encoding="utf-8")
    assert secret not in command
    assert "***" in command


def test_env_injects_dataset_cache_from_asset_hub(
    engine: EvalScopeEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """资产包内的 evalscope-cache 应自动注入引擎环境变量。"""
    from ucm_accept import assets as hub

    pack = tmp_path / "ucm-assets"
    cache = pack / "evalscope-cache"
    cache.mkdir(parents=True)
    monkeypatch.delenv(hub.ENV_VAR, raising=False)
    monkeypatch.delenv("EVALSCOPE_CACHE", raising=False)
    engine.config.set("app.assets_dir", str(pack))
    env = engine._env()
    assert env["EVALSCOPE_CACHE"] == str(cache.resolve())
    # 资产包缓存强制覆盖镜像内置的只读默认路径
    monkeypatch.setenv("EVALSCOPE_CACHE", "/opt/ucm-accept/assets/evalscope-cache")
    env2 = engine._env()
    assert env2["EVALSCOPE_CACHE"] == str(cache.resolve())


# --------------------------------------------------------------------------
# EvalScope 版本门控与来源透明化（issue #7：PATH 旧版不识别 --prefix-count）
# --------------------------------------------------------------------------

SLA_FAILURE_OUTPUT = (
    "usage: evalscope <command> [<args>]\n"
    "EvalScope Command Line tool: error: unrecognized arguments: --prefix-count 8"
)


def _dummy_executable(tmp_path: Path) -> str:
    """构造一个存在的可执行文件路径，让外部模式通过存在性校验（CI 上 PATH 无 evalscope）。"""
    path = tmp_path / "dummy-evalscope"
    path.write_text("", encoding="utf-8")
    return str(path)


def test_external_version_not_policed(config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """源码/开发模式：外部环境版本由使用者自管，工具不拦截，只在日志中如实标注。"""
    from ucm_accept.engine import evalscope_engine as mod

    config.set("evalscope.executable", _dummy_executable(tmp_path))
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "1.8.0")
    eng = EvalScopeEngine(config)
    assert eng.version == "1.8.0"
    assert "evalscope 1.8.0（外部环境" in eng.banner


def test_version_unknown_does_not_block(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """外部环境读不到版本号（自定义脚本等）：不阻断，横幅如实标注版本未知。"""
    from ucm_accept.engine import evalscope_engine as mod

    config.set("evalscope.executable", _dummy_executable(tmp_path))
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "")
    eng = EvalScopeEngine(config)
    assert eng.version == ""
    assert "版本未知" in eng.banner


def test_bundled_mode_resolves_to_self_bootstrap(
    config: Config, monkeypatch: pytest.MonkeyPatch
):
    """打包态强制走 [自身 exe, --run-evalscope-cli] 自举：evalscope.executable 被忽略，
    即使现场装了同版本也不用。"""
    from ucm_accept.engine import evalscope_engine as mod

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(mod, "bundled_evalscope_available", lambda: True)
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "1.15.0")
    config.set("evalscope.executable", "/opt/some-external-env/bin/evalscope")
    eng = EvalScopeEngine(config)
    assert eng.bundled is True
    assert eng.base_argv == [sys.executable, mod.BUNDLED_CLI_FLAG]
    assert eng.source_label == "打包内置"
    assert eng.banner == "，evalscope 1.15.0（打包内置）"
    assert mod.BUNDLED_CLI_FLAG in " ".join(eng.base_argv)
    # PATH / config 上的可执行文件一律不使用
    assert "evalscope" not in eng.base_argv[0]
    assert "some-external-env" not in " ".join(eng.base_argv)


def test_bundled_missing_hard_fails_no_path_fallback(
    config: Config, monkeypatch: pytest.MonkeyPatch
):
    """打包产物缺内置 EvalScope：硬失败并明示不回退现场环境，绝不串用 PATH。"""
    from ucm_accept.engine import evalscope_engine as mod

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(mod, "bundled_evalscope_available", lambda: False)
    with pytest.raises(Exception) as excinfo:
        EvalScopeEngine(config)
    assert "打包版未内置 EvalScope" in str(excinfo.value)
    assert "不会回退" in str(excinfo.value)


def test_bundled_incomplete_package_fails_loudly(
    config: Config, monkeypatch: pytest.MonkeyPatch
):
    """内置自举连 --version 都读不出来：打包产物缺件，必须硬失败。"""
    from ucm_accept.engine import evalscope_engine as mod

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(mod, "bundled_evalscope_available", lambda: True)
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "")
    with pytest.raises(Exception) as excinfo:
        EvalScopeEngine(config)
    assert "内置 EvalScope 自举失败" in str(excinfo.value)


def test_bundled_override_reroutes_bare_evalscope(
    config: Config, monkeypatch: pytest.MonkeyPatch
):
    """打包态下覆写命令以裸 evalscope 开头时，重路由到内置自举前缀，不落回 PATH。"""
    from ucm_accept.engine import evalscope_engine as mod

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(mod, "bundled_evalscope_available", lambda: True)
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "1.15.0")
    eng = EvalScopeEngine(config)
    eng.command_overrides["perf"] = ["evalscope", "perf", "--model", "{model}"]
    argv = eng._override_argv(
        "perf", {"model": "test-model", "output_dir": "/tmp/x", "url": "http://x"}
    )
    assert argv[:2] == [sys.executable, mod.BUNDLED_CLI_FLAG]
    assert "evalscope" not in argv[2]


def test_unrecognized_arguments_hint_pure():
    """退出码 2 + unrecognized arguments 的定向提示：点名 flag、当前版本与出路。"""
    from ucm_accept.engine.evalscope_engine import unrecognized_arguments_hint

    hint = unrecognized_arguments_hint(
        SLA_FAILURE_OUTPUT, version="1.8.0", source_label="外部环境:C:\\x\\evalscope.exe"
    )
    assert "--prefix-count 8" in hint
    assert "不被当前 EvalScope 支持" in hint
    assert "evalscope 1.8.0" in hint
    assert "evalscope[perf]>=1.15" in hint
    # 正常失败输出不产生提示
    assert unrecognized_arguments_hint("Benchmarking failed", "1.15.0", "打包内置") == ""


def test_unrecognized_arguments_hint_in_error(
    tmp_path: Path, config: Config, monkeypatch: pytest.MonkeyPatch
):
    """引擎真实失败路径上附带定向提示：模拟子进程退出码 2 + argparse 参数报错。"""
    from ucm_accept.engine import evalscope_engine as mod

    class FakeProcess:
        def __init__(self) -> None:
            self.stdout = iter([SLA_FAILURE_OUTPUT + "\n"])
            self.pid = 0

        def poll(self) -> int:
            return 2

        def wait(self, timeout: float | None = None) -> int:
            return 2

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

    config.set("evalscope.executable", _dummy_executable(tmp_path))
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "1.15.0")
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kwargs: FakeProcess())
    eng = EvalScopeEngine(config)
    params = PerfParams(
        parallel=[2],
        number=4,
        min_prompt_length=65536,
        max_prompt_length=65536,
        min_tokens=512,
        max_tokens=512,
        tokenizer_path="/models/tokenizer",
    )
    with pytest.raises(mod.EvalScopeError) as excinfo:
        eng.run_perf(endpoint(), params, tmp_path / "perf")
    message = str(excinfo.value)
    assert "unrecognized arguments: --prefix-count 8" in message
    assert "不被当前 EvalScope 支持" in message
    assert "evalscope 1.15.0" in message
    assert "evalscope[perf]>=1.15" in message


def test_multiturn_prebuilt_passes_dataset_path(tmp_path: Path, engine: EvalScopeEngine):
    """预构建场景：dataset_name 选中插件 + --dataset-path 直读包内产物（swe_smith 预构建 / trie 合并）。"""
    prebuilt = tmp_path / "swe_smith_agentic.json"
    prebuilt.write_text("[]", encoding="utf-8")
    params = MultiturnParams(
        scenario_key="swe_smith",
        scenario_label="Agentic 代码修复（预构建）",
        dataset_name="swe_smith",
        dataset_path=prebuilt,
        parallel=4,
        conversations=256,
        min_turns=8,
        max_turns=20,
        min_tokens=128,
        max_tokens=512,
    )
    argv = engine._multiturn_argv(endpoint(), params, tmp_path / "mt")
    command = " ".join(argv)
    assert "--dataset swe_smith" in command
    assert f"--dataset-path {prebuilt}" in command


def test_banner_reports_external_version(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from ucm_accept.engine import evalscope_engine as mod

    config.set("evalscope.executable", _dummy_executable(tmp_path))
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "1.15.0")
    eng = EvalScopeEngine(config)
    assert "evalscope 1.15.0" in eng.banner
    assert "外部环境" in eng.banner


def test_engine_env_no_proxy_includes_endpoint_host(
    config: Config, tmp_path: Path, fake_evalscope: Path, monkeypatch: pytest.MonkeyPatch
):
    """验收端点绕过系统代理：NO_PROXY 注入端点主机（现场 HTTP_PROXY 拦截验收请求 504）。"""
    monkeypatch.setenv("HTTP_PROXY", "http://corporate-proxy:3128")
    monkeypatch.setenv("HTTPS_PROXY", "http://corporate-proxy:3128")
    config.set("evalscope.executable", str(fake_evalscope))  # CI 无 PATH evalscope
    config.set("endpoint.base_url", "http://tmp.test.huawei.com/v1")
    engine = EvalScopeEngine(config)
    env = engine._env()
    assert "tmp.test.huawei.com" in env["NO_PROXY"]
    assert "127.0.0.1" in env["NO_PROXY"]
    # 数据集在线下载不受影响：代理变量本体不删
    assert env["HTTP_PROXY"] == "http://corporate-proxy:3128"


def test_chat_client_no_proxy_direct_connect(monkeypatch: pytest.MonkeyPatch):
    """no_proxy=True 时 probe/request 直连（opener 不含带系统代理的 ProxyHandler）。"""
    import urllib.request

    from ucm_accept.engine.chat import ChatClient

    monkeypatch.setattr(
        urllib.request, "getproxies", lambda: {"http": "http://corporate-proxy:3128"}
    )
    direct = ChatClient(Endpoint(base_url="http://x/v1", model="m"))._opener()
    proxy_handlers = [h for h in direct.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert proxy_handlers == [] or all(not h.proxies for h in proxy_handlers), "不应继承系统代理"

    # 对照：no_proxy=False 时走系统代理
    ep = Endpoint(base_url="http://x/v1", model="m", no_proxy=False)
    via_proxy = ChatClient(ep)._opener()
    proxy_handlers = [h for h in via_proxy.handlers if isinstance(h, urllib.request.ProxyHandler)]
    assert proxy_handlers and any(
        h.proxies.get("http") == "http://corporate-proxy:3128" for h in proxy_handlers
    ), "no_proxy=False 应回落系统代理"


def test_env_auto_weka_workers_and_heartbeat(
    engine: EvalScopeEngine, monkeypatch: pytest.MonkeyPatch
):
    """AgentX 内存优化：按可用内存自动设置 WEKA_PARALLEL_WORKERS，并缩短 tqdm 心跳。"""
    monkeypatch.delenv("WEKA_PARALLEL_WORKERS", raising=False)
    monkeypatch.delenv("EVALSCOPE_HEARTBEAT_INTERVAL", raising=False)
    import ucm_accept.utils as utils_mod

    monkeypatch.setattr(utils_mod, "available_memory_bytes", lambda: 7 * 2**30)
    env = engine._env()
    assert env["WEKA_PARALLEL_WORKERS"] == "1"  # 低内存 → 串行重建
    assert env["EVALSCOPE_HEARTBEAT_INTERVAL"] == "10"
    # 配置显式指定时优先
    engine.config.set("agent.weka_parallel_workers", 3)
    assert engine._env()["WEKA_PARALLEL_WORKERS"] == "3"


def test_oom_failure_has_readable_hint(
    tmp_path: Path, config: Config, monkeypatch: pytest.MonkeyPatch
):
    """子进程 OOM（MemoryError / exit 137）失败时给出可读的 AgentX 内存提示。"""
    from ucm_accept.engine import evalscope_engine as mod

    class OomProcess:
        def __init__(self) -> None:
            self.stdout = iter([
                "WekaTraceLoader: spawning 16 worker process(es) for parallel reconstruction of 393 trace(s)\n",
                "MemoryError: Unable to allocate array\n",
            ])
            self.pid = 0

        def poll(self) -> int:
            return 137

        def wait(self, timeout: float | None = None) -> int:
            return 137

        def terminate(self) -> None:
            return None

        def kill(self) -> None:
            return None

    config.set("evalscope.executable", _dummy_executable(tmp_path))
    monkeypatch.setattr(mod, "probe_evalscope_version", lambda argv: "1.15.0")
    monkeypatch.setattr(mod.subprocess, "Popen", lambda argv, **kwargs: OomProcess())
    eng = EvalScopeEngine(config)
    params = PerfParams(
        parallel=[4], number=4, min_prompt_length=1024, max_prompt_length=1024,
        min_tokens=16, max_tokens=16, tokenizer_path="/models/tokenizer",
    )
    with pytest.raises(mod.EvalScopeError) as excinfo:
        eng.run_perf(endpoint(), params, tmp_path / "perf")
    message = str(excinfo.value)
    assert "退出码 137" in message
    assert "OOM" in message or "内存不足" in message
    assert "WEKA_PARALLEL_WORKERS" in message
    assert "12GB" in message
