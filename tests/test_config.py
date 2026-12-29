from __future__ import annotations

from pathlib import Path

import pytest

from ucm_accept.config import DEFAULT_CONFIG_PATH, Config, ConfigError, deep_merge


def test_default_config_loads(config: Config):
    assert config.get("schema_version") == 1
    assert config.get("endpoint.model")
    assert config.get("sla.mode") == "auto_tune"
    assert config.get("accuracy.runs") == 2
    assert config.source == DEFAULT_CONFIG_PATH or config.source.exists()


def test_partial_user_config_is_merged(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "endpoint:\n  base_url: http://10.0.0.1:9000/v1\n  model: test-model\n"
        "perf:\n  number: 12\n",
        encoding="utf-8",
    )
    cfg = Config.load(path)
    assert cfg.get("endpoint.base_url") == "http://10.0.0.1:9000/v1"
    assert cfg.get("perf.number") == 12
    assert cfg.get("sla.target.concurrency") == 256


def test_env_expansion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("UCM_TEST_URL", "http://127.0.0.1:9999/v1")
    path = tmp_path / "config.yaml"
    path.write_text(
        "endpoint:\n  base_url: ${UCM_TEST_URL}\n  model: ${UCM_MISSING:-fallback-model}\n",
        encoding="utf-8",
    )
    cfg = Config.load(path)
    assert cfg.get("endpoint.base_url") == "http://127.0.0.1:9999/v1"
    assert cfg.get("endpoint.model") == "fallback-model"


def test_missing_env_raises(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text("endpoint:\n  base_url: ${UCM_NOT_SET_ANYWHERE}\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        Config.load(path)


def test_invalid_url_rejected():
    with pytest.raises(ConfigError):
        Config.load(overrides={"endpoint": {"base_url": "ftp://bad"}})


def test_invalid_sla_mode_rejected():
    with pytest.raises(ConfigError):
        Config.load(overrides={"sla": {"mode": "wrong"}})


def test_parallel_normalized_to_int_list():
    cfg = Config.load(overrides={"perf": {"parallel": ["10", "20"]}})
    assert cfg.get("perf.parallel") == [10, 20]


def test_deep_merge_lists_replace():
    merged = deep_merge({"a": {"b": [1, 2], "c": 1}}, {"a": {"b": [3], "d": 2}})
    assert merged == {"a": {"b": [3], "c": 1, "d": 2}}


def test_masked_api_key():
    cfg = Config.load(overrides={"endpoint": {"api_key": "secret-key"}})
    assert cfg.masked()["endpoint"]["api_key"] == "***"


def test_run_items_defaults_to_all(config: Config):
    assert config.run_items() == ["perf", "multiturn", "accuracy"]


def test_run_items_subset_is_ordered():
    cfg = Config.load(overrides={"run": {"items": ["sla", "perf"]}})
    assert cfg.run_items() == ["perf", "sla"]


def test_run_items_unknown_key_rejected():
    with pytest.raises(ConfigError):
        Config.load(overrides={"run": {"items": ["perf", "boom"]}})


def test_run_items_empty_rejected():
    with pytest.raises(ConfigError):
        Config.load(overrides={"run": {"items": []}})


def test_run_items_accepts_comma_string():
    """用户手写 YAML 常见逗号串：归一化为列表，不按字符迭代。"""
    cfg = Config.load(overrides={"run": {"items": "perf,multiturn, accuracy"}})
    assert cfg.run_items() == ["perf", "multiturn", "accuracy"]


def test_env_vars_inject_endpoint_and_tokenizer(monkeypatch: pytest.MonkeyPatch):
    """现场环境变量注入（UCM_BASE_URL / UCM_TOKENIZER_PATH）：离线部署标准接入方式。"""
    monkeypatch.setenv("UCM_BASE_URL", "http://127.0.0.1:8090/v1")
    monkeypatch.setenv("UCM_TOKENIZER_PATH", "/opt/ucm-assets/tokenizers/Qwen2.5-0.5B-Instruct")
    cfg = Config.load()
    assert cfg.get("endpoint.base_url") == "http://127.0.0.1:8090/v1"
    assert cfg.get("perf.tokenizer_path") == "/opt/ucm-assets/tokenizers/Qwen2.5-0.5B-Instruct"


def test_accuracy_datasets_enabled_filter(config: Config):
    config.set("accuracy.datasets.gpqa.enabled", False)
    enabled = config.enabled_accuracy_datasets()
    assert "gpqa" not in enabled
    assert set(enabled) == {"gsm8k", "longbench_v2", "general_fc"}


def test_all_datasets_disabled_rejected_when_accuracy_selected():
    overrides = {
        "accuracy": {
            "datasets": {
                key: {"enabled": False} for key in ("gpqa", "gsm8k", "longbench_v2", "general_fc")
            }
        }
    }
    with pytest.raises(ConfigError):
        Config.load(overrides=overrides)


def test_all_datasets_disabled_ok_when_accuracy_not_selected():
    overrides = {
        "run": {"items": ["perf", "sla"]},
        "accuracy": {
            "datasets": {
                key: {"enabled": False} for key in ("gpqa", "gsm8k", "longbench_v2", "general_fc")
            }
        },
    }
    cfg = Config.load(overrides=overrides)
    assert cfg.enabled_accuracy_datasets() == {}


def test_save_and_reload_roundtrip(tmp_path: Path):
    cfg = Config.load(
        overrides={
            "endpoint": {"api_key": "secret-key", "base_url": "http://10.1.1.1:8000/v1"},
            "run": {"items": ["perf", "sla"]},
            "accuracy": {"datasets": {"gpqa": {"enabled": False}}},
        }
    )
    target = tmp_path / "user.yaml"
    saved = cfg.save(target)
    assert saved.exists()
    text = target.read_text(encoding="utf-8")
    assert "secret-key" not in text  # API Key 不落盘
    reloaded = Config.load(target)
    assert reloaded.run_items() == ["perf", "sla"]
    assert reloaded.get("endpoint.base_url") == "http://10.1.1.1:8000/v1"
    assert "gpqa" not in reloaded.enabled_accuracy_datasets()
    assert reloaded.get("endpoint.api_key", "") == ""


def test_empty_tokenizer_rejected_when_perf_selected():
    with pytest.raises(ConfigError, match="Tokenizer"):
        Config.load(overrides={"run": {"items": ["perf"]}, "perf": {"tokenizer_path": ""}})


def test_empty_tokenizer_allowed_when_only_accuracy_selected():
    cfg = Config.load(overrides={"run": {"items": ["accuracy"]}, "perf": {"tokenizer_path": ""}})
    assert cfg.run_items() == ["accuracy"]


def test_perf_groups_validation():
    with pytest.raises(ConfigError, match="perf.groups"):
        Config.load(overrides={"perf": {"groups": [{"parallel": [], "number": 8, "input": 512, "output": 64}]}})
    with pytest.raises(ConfigError, match="perf.groups"):
        Config.load(overrides={"perf": {"groups": [{"parallel": [4], "number": 8, "input": 0, "output": 64}]}})
    with pytest.raises(ConfigError, match="perf.groups"):
        Config.load(overrides={"perf": {"groups": [{"parallel": [4], "number": 8, "input": 512, "output": 64, "prefix_ratio": 1.5}]}})


def test_agent_requires_v1_endpoint():
    with pytest.raises(ConfigError, match="/v1"):
        Config.load(overrides={"run": {"items": ["agent"]}, "endpoint": {"base_url": "http://127.0.0.1:8000"}})


def test_multiturn_selected_empty_and_turns_order():
    with pytest.raises(ConfigError, match="多轮对话"):
        Config.load(overrides={"run": {"items": ["multiturn"]}, "multiturn": {"scenarios_selected": []}})
    with pytest.raises(ConfigError, match="min_turns"):
        Config.load(overrides={"multiturn": {"min_turns": 10, "max_turns": 5}})


def test_agent_dataset_variant_validation():
    with pytest.raises(ConfigError, match="dataset_variant"):
        Config.load(overrides={"agent": {"dataset_variant": "invalid"}})
    cfg = Config.load(overrides={"agent": {"dataset_variant": "256k"}})
    assert cfg.get("agent.dataset_variant") == "256k"


def test_compare_ttft_seconds_and_zero_success_rate():
    from ucm_accept.compare import build_compare_html
    from ucm_accept.models import AcceptanceReport, ItemResult, Status

    report = AcceptanceReport(
        run_id="r1",
        mode="live",
        endpoint={"base_url": "http://127.0.0.1:8000/v1", "model": "m"},
        started_at="2026-01-01T00:00:00+08:00",
        items={
            "perf": ItemResult(
                key="perf",
                name="基础性能测试",
                status=Status.FAILED,
                detail={
                    "points": [
                        {
                            "concurrency": 8,
                            "ttft_avg_ms": 2500.0,
                            "ttft_p99_ms": 5000.0,
                            "tpot_avg_ms": 40.0,
                            "tpot_p99_ms": 60.0,
                            "throughput_tok_s": 0.0,
                            "success_rate": 0.0,
                        }
                    ]
                },
            ),
            "sla": ItemResult(
                key="sla",
                name="SLA 自动调优",
                status=Status.WARNING,
                detail={
                    "target": {"concurrency": 256, "thresholds": {"avg_ttft_s": 30}},
                    "target_met": False,
                    "satisfiable": True,
                    "recommended_concurrency": 128,
                    "probes": [{"concurrency": 128, "ttft_avg_ms": 10000.0}],
                },
            ),
        },
    )
    html = build_compare_html([{"label": "A", "report": report}])
    assert "2.50 s" in html
    assert "5.00 s" in html
    assert "0.0%" in html
    assert "有条件达标（建议并发 128）" in html


def test_accuracy_eval_batch_size_default_and_validation(config: Config):
    assert config.get("accuracy.eval_batch_size") == 16
    with pytest.raises(ConfigError, match="eval_batch_size"):
        Config.load(overrides={"accuracy": {"eval_batch_size": 0}})

