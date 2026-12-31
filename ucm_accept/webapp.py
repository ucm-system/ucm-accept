"""FastAPI Web 前端（替代 Gradio）：单页 HTML + REST/SSE API。

页面：GET /（单文件 index.html，Apple 风格，无外部依赖）
接口：
    GET  /api/state            当前配置 + 最近报告摘要（页面初始化）
    POST /api/probe            检测连通（真实探测 /v1/models + 上下文）
    POST /api/run              应用配置并启动验收（后台线程；执行中返回 409）
    POST /api/cancel           请求停止当前任务（当前项标记已取消，报告落盘）
    GET  /api/events           SSE：log / status / done 三类事件
    GET  /api/report           最近报告 HTML（iframe 内嵌）
    GET  /api/report/download  报告 HTML 下载
    GET  /api/config/export    当前生效配置 YAML 下载
    POST /api/config/save      保存配置到指定路径

达标判定全部由 EvalScope 原生命令完成；本模块只做参数编排与结果呈现。
"""

from __future__ import annotations

import json
import os
import queue
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from . import __version__
from . import assets as assets_hub
from .config import Config, ConfigError
from .doctor import run_doctor
from .engine.base import Endpoint
from .errors import UCMAcceptError
from .events import ProgressEvent
from .models import ITEM_BY_KEY, ITEM_KEYS, AcceptanceReport
from .report import render_report
from .service import AcceptanceService
from .utils import clean_user_path, find_latest_report

_WEB_DIR = Path(__file__).resolve().parent / "resources" / "web"
_ARTIFACT_MEDIA_TYPES = {
    ".html": "text/html",
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".log": "text/plain",
    ".md": "text/markdown",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".jinja": "text/plain",
    ".png": "image/png",
    ".svg": "image/svg+xml",
}


class ProbeBody(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    clear_api_key: bool = False
    no_proxy: bool | None = None
    verify_ssl: bool | None = None
    check_tool_calling: bool | None = None
    metrics_enabled: bool | None = None
    metrics_endpoints: str | list[str] | None = None
    custom_metrics: list[dict[str, Any]] | None = None


class RunBody(BaseModel):
    payload: dict[str, Any] = {}
    merge_run_id: str = ""


class SaveBody(BaseModel):
    path: str = ""
    payload: dict[str, Any] | None = None


class AssetImportBody(BaseModel):
    path: str = ""


class ReportMetaBody(BaseModel):
    title: str | None = None
    company: str | None = None
    operator: str | None = None
    hardware: str | None = None
    inference_engine: str | None = None
    ucm_version: str | None = None
    notes: str | None = None


class AssistantImageItem(BaseModel):
    name: str = "image.png"
    data_url: str = ""


class AssistantOverrideEndpoint(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""


class AssistantChatBody(BaseModel):
    message: str = ""
    session_id: str = "default"
    images: list[AssistantImageItem] = []
    override_endpoint: AssistantOverrideEndpoint | None = None
    allow_bash: bool = False
    enabled_tools: list[str] | None = None


class AssistantProbeBody(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    check_tool_calling: bool = True


class AssistantSessionBody(BaseModel):
    session_id: str = "default"
    title: str = "web-diag"


def _tokenizer_value(service: AcceptanceService, use_builtin: bool, builtin: str | None, custom: str) -> str:
    if use_builtin and builtin:
        hub = assets_hub.find_assets_root(str(service.config.get("app.assets_dir", "") or "") or None)
        if hub is not None:
            return str(hub / "tokenizers" / str(builtin).strip())
        return str(builtin).strip()
    return clean_user_path(custom or "")


def _build_candidate_config(service: AcceptanceService, payload: dict[str, Any]) -> tuple[Config, list[str]]:
    """前端提交的运行载荷 → 校验后的配置副本，返回 (candidate, items)。"""
    candidate = service.config.clone()
    endpoint = payload.get("endpoint") or {}
    raw_key = str(endpoint.get("api_key", "") or "")
    clear_key = bool(endpoint.get("clear_api_key", False))
    effective_key: str | None = "" if clear_key else (raw_key if raw_key else None)
    candidate.apply_endpoint(
        base_url=str(endpoint.get("base_url", "") or "").strip(),
        model=str(endpoint.get("model", "") or "").strip(),
        api_key=effective_key,
    )
    if "no_proxy" in endpoint and endpoint.get("no_proxy") is not None:
        candidate.set("endpoint.no_proxy", bool(endpoint.get("no_proxy")))
    if "verify_ssl" in endpoint and endpoint.get("verify_ssl") is not None:
        candidate.set("endpoint.verify_ssl", bool(endpoint.get("verify_ssl")))
    if "metrics_enabled" in endpoint and endpoint.get("metrics_enabled") is not None:
        candidate.set("endpoint.metrics_enabled", bool(endpoint.get("metrics_enabled")))
    if "metrics_endpoints" in endpoint:
        raw_me = endpoint.get("metrics_endpoints")
        if isinstance(raw_me, str):
            me_list = [tok.strip() for tok in raw_me.replace("，", ",").split(",") if tok.strip()]
        elif isinstance(raw_me, list):
            me_list = [str(tok).strip() for tok in raw_me if str(tok).strip()]
        else:
            me_list = []
        candidate.set("endpoint.metrics_endpoints", me_list)
    if "custom_metrics" in endpoint:
        from .metrics import normalize_custom_metrics

        candidate.set("endpoint.custom_metrics", normalize_custom_metrics(endpoint.get("custom_metrics")))

    tok = payload.get("tokenizer") or {}
    tok_value = _tokenizer_value(service, bool(tok.get("use_builtin")), tok.get("builtin"), tok.get("custom", ""))
    candidate.set("perf.tokenizer_path", tok_value)

    items = [key for key in (payload.get("items") or []) if key in ITEM_BY_KEY]
    if not items:
        raise UCMAcceptError("请至少勾选一个测试项")
    candidate.set("run.items", items)

    if "perf" in payload or "perf" in items:
        perf = payload.get("perf") or {}
        if "groups" in perf or "perf" in items:
            groups = []
            for idx, group in enumerate(perf.get("groups") or [], 1):
                raw_ratio = group.get("prefix_ratio", 90)
                try:
                    ratio = float(raw_ratio if raw_ratio not in (None, "") else 0)
                except (TypeError, ValueError) as exc:
                    raise UCMAcceptError(f"基础性能第 {idx} 组的前缀命中率必须是数字") from exc
                if ratio < 0 or ratio > 100:
                    raise UCMAcceptError(f"基础性能第 {idx} 组的前缀命中率需在 0–100% 之间（当前：{ratio:g}）")
                raw_parallel = group.get("parallel", "")
                try:
                    if isinstance(raw_parallel, (list, tuple)):
                        parallel_values = [int(v) for v in raw_parallel]
                    else:
                        parallel_values = [
                            int(v) for v in str(raw_parallel).replace("，", ",").split(",") if str(v).strip()
                        ]
                except (TypeError, ValueError) as exc:
                    raise UCMAcceptError(f"基础性能第 {idx} 组的并发格式错误：{raw_parallel!r}（需为正整数，逗号分隔）") from exc
                if not parallel_values or any(v <= 0 for v in parallel_values):
                    raise UCMAcceptError(f"基础性能第 {idx} 组的并发值必须是大于 0 的整数")
                try:
                    g_number = int(group.get("number") or 0)
                    g_input = int(group.get("input") or 0)
                    g_output = int(group.get("output") or 0)
                    g_count = int(group.get("prefix_count") or 0)
                except (TypeError, ValueError) as exc:
                    raise UCMAcceptError(f"基础性能第 {idx} 组的数值参数必须是整数") from exc
                groups.append(
                    {
                        "parallel": parallel_values,
                        "number": g_number,
                        "input": g_input,
                        "output": g_output,
                        # 前端栏位明确为「命中率 %（0–100）」，统一按百分数除以 100（消除 1% 被误判为 100% 的歧义）
                        "prefix_ratio": max(0.0, min(1.0, ratio / 100.0)),
                        "prefix_count": g_count,
                    }
                )
            if "perf" in items and not groups:
                raise UCMAcceptError("基础性能测试至少需要一组压测数据")
            candidate.set("perf.groups", groups)
        if "dataset" in perf:
            candidate.set("perf.dataset", str(perf.get("dataset", "random")).strip() or "random")
        if "warmup" in perf:
            candidate.set("perf.warmup_num", max(0, int(perf.get("warmup", 0) or 0)))
        if "timeout_s" in perf:
            timeout_raw = perf.get("timeout_s", 21600)
            try:
                timeout_val = int(float(timeout_raw)) if timeout_raw not in (None, "", 0) else 21600
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("基础性能超时时间必须是正整数（秒）") from exc
            if timeout_val <= 0:
                raise UCMAcceptError("基础性能超时时间必须大于 0")
            candidate.set("perf.request_timeout_s", timeout_val)

    if "multiturn" in payload or "multiturn" in items:
        mt = payload.get("multiturn") or {}
        presets = candidate.get("multiturn.scenarios", {}) or {}
        label_to_key = {str(item.get("label", key)): key for key, item in presets.items()}
        if "scenarios" in mt or "multiturn" in items:
            selected = [label_to_key.get(sel, sel) for sel in (mt.get("scenarios") or [])]
            if "multiturn" in items and not selected:
                raise UCMAcceptError("多轮对话测试至少需要勾选一个场景")
            candidate.set("multiturn.scenarios_selected", selected)
        if "conversations" in mt:
            try:
                mt_conv = int(mt.get("conversations"))
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("多轮对话会话组数必须是正整数") from exc
            if mt_conv < 1:
                raise UCMAcceptError("多轮对话会话组数必须大于等于 1")
            prev_conv = int(candidate.get("multiturn.conversations", 12) or 12)
            candidate.set("multiturn.conversations", mt_conv)
            if mt.get("conversations_override") or mt_conv != prev_conv:
                candidate.set("multiturn.conversations_override", True)
        if "parallel" in mt:
            try:
                mt_par = int(mt.get("parallel"))
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("多轮对话并发会话数必须是正整数") from exc
            if mt_par < 1:
                raise UCMAcceptError("多轮对话并发会话数必须大于等于 1")
            candidate.set("multiturn.parallel", mt_par)
        if "min_turns" in mt:
            mt_min = mt.get("min_turns")
            candidate.set("multiturn.min_turns", int(mt_min) if mt_min not in (None, "", 0) else None)
        if "max_turns" in mt:
            mt_max = mt.get("max_turns")
            candidate.set("multiturn.max_turns", int(mt_max) if mt_max not in (None, "", 0) else None)

    if "sla" in payload or "sla" in items:
        sla = payload.get("sla") or {}
        if "input" in sla:
            candidate.set("sla.input_length", int(sla.get("input") or 65536))
        if "output" in sla:
            candidate.set("sla.output_tokens", int(sla.get("output") or 512))
        if "prefix_ratio" in sla:
            raw_sla_ratio = sla.get("prefix_ratio", 90)
            try:
                sla_ratio = float(raw_sla_ratio if raw_sla_ratio not in (None, "") else 0)
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("SLA 前缀命中率必须是数字（0–100%）") from exc
            if sla_ratio < 0 or sla_ratio > 100:
                raise UCMAcceptError(f"SLA 前缀命中率需在 0–100% 之间（当前：{sla_ratio:g}）")
            candidate.set("sla.prefix_ratio", sla_ratio / 100.0)
        if "prefix_count" in sla:
            candidate.set("sla.prefix_count", max(1, int(sla.get("prefix_count") or 8)))
        if "upper" in sla:
            sla_upper = int(sla.get("upper") or 256)
            candidate.set("sla.target.concurrency", sla_upper)
            candidate.set("sla.auto_tune.upper", sla_upper)
        if "lower" in sla:
            candidate.set("sla.auto_tune.lower", int(sla.get("lower") or 2))
        for key, field_name in (
            ("avg_ttft_s", "avg_ttft_s"),
            ("avg_tpot_ms", "avg_tpot_ms"),
            ("p99_ttft_s", "p99_ttft_s"),
            ("p99_tpot_ms", "p99_tpot_ms"),
        ):
            if field_name in sla:
                value = sla.get(field_name)
                if value in (None, "", 0):
                    candidate.set(f"sla.thresholds.{key}", None)
                else:
                    fval = float(value)
                    if fval < 0:
                        raise UCMAcceptError(f"SLA 阈值 {key} 必须大于 0（当前：{fval:g}）")
                    candidate.set(f"sla.thresholds.{key}", fval)

    if "accuracy" in payload or "accuracy" in items:
        acc = payload.get("accuracy") or {}
        datasets_cfg = candidate.get("accuracy.datasets", {}) or {}
        if "datasets" in acc or "accuracy" in items:
            label_map = {str(item.get("label", key)): key for key, item in datasets_cfg.items()}
            chosen = {label_map.get(sel, sel) for sel in (acc.get("datasets") or [])}
            for key, item in datasets_cfg.items():
                item["enabled"] = key in chosen
        # 仅当用户修改过样本上限输入框或显式传入正整数时才更新每数据集 limit，避免静默清空 YAML 独立 limit
        if "limit" in acc and (acc.get("limit_touched", True) or acc.get("limit") not in (None, "", 0)):
            limit_raw = acc.get("limit")
            try:
                limit = int(limit_raw) if limit_raw not in (None, "", 0) else 0
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("精度样本上限（limit）必须是正整数（留空表示全量）") from exc
            if limit < 0:
                raise UCMAcceptError("精度样本上限（limit）不能为负数（留空表示全量）")
            for item in datasets_cfg.values():
                if limit > 0:
                    item["limit"] = limit
                else:
                    item.pop("limit", None)
        candidate.set("accuracy.datasets", datasets_cfg)
        if "runs" in acc:
            try:
                acc_runs = int(acc.get("runs"))
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("精度执行轮数必须是正整数") from exc
            if acc_runs < 1:
                raise UCMAcceptError("精度执行轮数必须大于等于 1")
            candidate.set("accuracy.runs", acc_runs)
        if "eval_batch_size" in acc:
            try:
                bs = int(acc.get("eval_batch_size") or 0)
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("精度并发数（eval_batch_size）必须是正整数") from exc
            candidate.set("accuracy.eval_batch_size", bs)

    if "agent" in payload or "agent" in items:
        agent = payload.get("agent") or {}
        if "context" in agent:
            candidate.set("agent.context_required", int(agent.get("context") or 262144))
        if "force_smoke" in agent:
            candidate.set("agent.force_smoke", bool(agent.get("force_smoke")))
        force_smoke_val = bool(candidate.get("agent.force_smoke", False))
        if "duration" in agent:
            duration_min = int(agent.get("duration") or 15)
            if "agent" in items and not force_smoke_val and duration_min < 15:
                raise UCMAcceptError("Agent 场景 benchmark 模式要求持续时长至少 15 分钟（smoke 模式请先勾选强制降级 smoke）")
            candidate.set("agent.duration_s", max(60, duration_min * 60) if force_smoke_val else max(900, duration_min * 60))
        if "parallel" in agent and agent.get("parallel") not in (None, ""):
            try:
                ag_par = int(agent.get("parallel"))
            except (TypeError, ValueError) as exc:
                raise UCMAcceptError("Agent 并发数必须是正整数") from exc
            if ag_par < 1:
                raise UCMAcceptError("Agent 并发数必须大于等于 1")
            candidate.set("agent.parallel", ag_par)
        if "memory_enforce" in agent and agent.get("memory_enforce") is not None:
            candidate.set("agent.memory.enforce", bool(agent.get("memory_enforce")))
        if "weka_parallel_workers" in agent and agent.get("weka_parallel_workers") not in (None, ""):
            candidate.set("agent.weka_parallel_workers", str(agent.get("weka_parallel_workers")).strip() or "auto")
        if "variant" in agent:
            variant = str(agent.get("variant") or "auto").strip().lower()
            if variant == "1m":
                variant = "full"
            candidate.set("agent.dataset_variant", variant or "auto")
        if "dataset_path" in agent:
            candidate.set("agent.dataset_path", clean_user_path(agent.get("dataset_path") or ""))
        if agent.get("dataset_name"):
            candidate.set("agent.dataset_name", str(agent.get("dataset_name")).strip())

    report_cfg = payload.get("report") or {}
    report_title = str(report_cfg.get("title", "") or "").strip()
    if report_title:
        candidate.set("report.title", report_title)
    if "company" in report_cfg:
        candidate.set("report.company", str(report_cfg.get("company", "") or "").strip())
    if "operator" in report_cfg:
        candidate.set("report.operator", str(report_cfg.get("operator", "") or "").strip())
    env_cfg = report_cfg.get("environment") or {}
    if isinstance(env_cfg, dict):
        for env_key in ("hardware", "inference_engine", "ucm_version", "notes"):
            if env_key in env_cfg:
                candidate.set(f"report.environment.{env_key}", str(env_cfg.get(env_key, "") or "").strip())

    # 统一执行配置校验（包括 Tokenizer 必填、perf.groups、SLA 区间、Agent /v1 等）
    candidate.validate()
    return candidate, items


def _apply_payload(service: AcceptanceService, payload: dict[str, Any]) -> list[str]:
    """前端提交的运行载荷 → 会话配置；校验全部通过后原子提交，返回本次执行范围 keys。"""
    candidate, items = _build_candidate_config(service, payload)
    service.replace_config(candidate)
    return items


def create_app(service: AcceptanceService) -> FastAPI:
    app = FastAPI(title="UCM Acceptance", version=__version__, docs_url=None, redoc_url=None)
    state: dict[str, Any] = {
        "thread": None,
        "events": None,  # 当前运行的 SSE 队列
        "log_lines": [],  # 当前执行的日志（轮询通道用）
        "log_entries": [],  # 与 log_lines 对齐的结构化日志（item/level/overall）
        "last_progress": {},  # 最近一次结构化进度快照（页面重开/进程重启后恢复）
        "error": None,
        "lock": threading.Lock(),
        "import_job": {  # 资源包导入后台任务（轮询 /api/assets/import/status）
            "running": False,
            "stage": "",
            "message": "",
            "started_at": None,
            "result": None,
            "error": None,
        },
        "import_lock": threading.Lock(),
        "import_thread": None,
        "assistant_lock": threading.Lock(),
        "assistant_sessions": {},  # session_id -> DiagnosticHarness
    }
    # 页面重开 / 进程重启后恢复最近一次执行的日志现场
    _last_log = find_latest_report(service.outputs_root)
    if _last_log:
        _run_log = _last_log.parent / "run.log"
        if _run_log.exists():
            try:
                _lines = _run_log.read_text(encoding="utf-8").splitlines()
                restored = [f"[恢复] {line}" for line in _lines[-2000:]]
                state["log_lines"] = restored
                state["log_entries"] = [
                    {"text": line, "item": "", "item_name": "", "level": "info",
                     "overall": None, "fraction": None, "step": "", "message": line}
                    for line in restored
                ]
            except OSError:
                pass

    def _report_snapshot() -> dict[str, Any]:
        report = service.current_report()
        if report is None:
            return {}
        items_brief = {
            key: {"status": item.status.value, "summary": item.summary or ""}
            for key, item in report.items.items()
        }
        sig = "|".join([
            str(report.run_id or ""),
            str(report.conclusion or ""),
            str(report.finished_at or ""),
            ",".join(f"{k}:{v['status']}" for k, v in sorted(items_brief.items())),
        ])
        return {
            "run_id": report.run_id,
            "conclusion": report.conclusion,
            "reasons": report.reasons,
            "mode": report.mode,
            "started_at": report.started_at,
            "finished_at": report.finished_at,
            "signature": sig,
            "output_dir": str(report.output_dir or ""),
            "items": items_brief,
        }

    def _progress_snapshot() -> dict[str, Any]:
        """当前结构化进度：优先取编排器实时状态，其次最近一次事件快照/当前报告。"""
        snapshot = service.progress_snapshot()
        if snapshot:
            return snapshot
        with state["lock"]:
            cached = state.get("last_progress") or {}
        if cached:
            return cached
        report = service.current_report()
        if report is None:
            return {}
        items = []
        for key in ITEM_KEYS:
            item = report.items.get(key)
            meta = ITEM_BY_KEY[key]
            items.append(
                {
                    "key": key,
                    "name": meta.name,
                    "short": meta.short,
                    "status": item.status.value if item else "pending",
                    "summary": (item.summary or item.error or "") if item else "",
                    "fraction": 1.0 if item else 0.0,
                    "duration_s": item.duration_s if item else None,
                    "selected": key in report.selected_keys(),
                }
            )
        return {
            "run_id": report.run_id,
            "running": False,
            "selected": report.selected_keys(),
            "current_item": "",
            "current_index": 0,
            "total_items": len(report.selected_keys()),
            "step": "任务结束",
            "message": "",
            "fraction": 1.0 if report.conclusion != "未完成" else 0.0,
            "overall": 1.0 if report.conclusion != "未完成" else 0.0,
            "started_at": report.started_at,
            "updated_at": report.finished_at or report.started_at,
            "elapsed_s": 0.0,
            "items": items,
        }

    def _state_payload(config_override: Config | None = None) -> dict[str, Any]:
        config: Config = config_override or service.config
        hub = None
        try:
            hub = assets_hub.find_assets_root(str(config.get("app.assets_dir", "") or "") or None)
        except Exception:  # noqa: BLE001
            hub = None
        builtin = assets_hub.builtin_tokenizers(hub) if hub else []
        tok_path = str(config.get("perf.tokenizer_path", "") or "")
        builtin_match = next(
            (name for name in builtin
             if name and (name in tok_path or tok_path.endswith("/" + name))),
            None,
        )
        if builtin_match not in builtin:  # 路径残留已不存在的候选时视为自定义路径
            builtin_match = None
        presets = config.get("multiturn.scenarios", {}) or {}
        datasets_cfg = config.get("accuracy.datasets", {}) or {}
        raw_groups = config.get("perf.groups", []) or []
        groups = []
        if raw_groups:
            for g in raw_groups:
                p = g.get("parallel", [8])
                p_str = ",".join(str(v) for v in p) if isinstance(p, (list, tuple)) else str(p)
                raw_ratio = float(g.get("prefix_ratio", 0.9) or 0.0)
                ratio_pct = round(raw_ratio * 100, 2) if raw_ratio <= 1.0 else round(raw_ratio, 2)
                if ratio_pct == int(ratio_pct):
                    ratio_pct = int(ratio_pct)
                groups.append(
                    {
                        "parallel": p_str,
                        "number": int(g.get("number", 64)),
                        "input": int(g.get("input", 65536)),
                        "output": int(g.get("output", 512)),
                        "prefix_ratio": ratio_pct,
                        "prefix_count": int(g.get("prefix_count", 32)),
                    }
                )
        else:
            groups = [
                {
                    "parallel": ",".join(str(v) for v in config.get("perf.parallel", [8])),
                    "number": config.get("perf.number", 64),
                    "input": config.get("perf.max_prompt_length", 65536),
                    "output": config.get("perf.max_tokens", 512),
                    "prefix_ratio": round(float(config.get("defaults.hit_rate", 0.9)) * 100),
                    "prefix_count": config.get("perf.prefix_count", 32),
                }
            ]
        selected = [str(k) for k in (config.get("multiturn.scenarios_selected", []) or [])]
        limits_seen = {
            item.get("limit")
            for item in datasets_cfg.values()
            if item.get("enabled", True) and item.get("limit")
        }
        all_have_limit = all(
            bool(item.get("limit"))
            for item in datasets_cfg.values()
            if item.get("enabled", True)
        )
        uniform_limit = next(iter(limits_seen)) if (all_have_limit and len(limits_seen) == 1) else None
        env_meta = config.get("report.environment", {}) or {}
        return {
            "version": __version__,
            "mode": service.mode,
            "title": str(config.get("app.title")),
            "subtitle": str(config.get("app.subtitle")),
            "endpoint": {
                "base_url": str(config.get("endpoint.base_url", "")),
                "model": str(config.get("endpoint.model", "")),
                "has_api_key": bool(config.get("endpoint.api_key", "")),
                "no_proxy": bool(config.get("endpoint.no_proxy", True)),
                "verify_ssl": bool(config.get("endpoint.verify_ssl", False)),
                "metrics_enabled": bool(config.get("endpoint.metrics_enabled", True)),
                "metrics_endpoints": [str(x) for x in (config.get("endpoint.metrics_endpoints", []) or [])],
                "custom_metrics": list(config.get("endpoint.custom_metrics", []) or []),
                "probe": None,
            },
            "tokenizer": {
                "has_builtin": bool(builtin),
                "builtin_choices": builtin,
                "use_builtin": builtin_match is not None,
                "builtin": builtin_match,
                "custom": "" if builtin_match else tok_path,
            },
            "assets": {
                "configured": hub is not None,
                "path": str(hub) if hub is not None else "",
                "tokenizers_count": len(builtin),
                "has_evalscope_cache": bool(hub and (hub / "evalscope-cache").is_dir()),
                "has_modelscope_cache": bool(hub and (hub / "modelscope-cache").is_dir()),
            },
            "items_default": [key for key in ITEM_KEYS if key in (config.run_items() or [])],
            "perf": {
                "groups": groups,
                "dataset": str(config.get("perf.dataset", "random")),
                "warmup": int(config.get("perf.warmup_num", 0)),
                "timeout_s": int(config.get("perf.request_timeout_s", 21600)),
            },
            "multiturn": {
                "scenarios": [
                    {
                        "key": key,
                        "label": str(item.get("label", key)),
                        "dataset": str(item.get("dataset", "")),
                        "description": str(item.get("description", "")),
                    }
                    for key, item in presets.items()
                ],
                "selected": selected
                or [str(config.get("multiturn.scenario", ""))],
                "conversations": int(config.get("multiturn.conversations", 12)),
                "parallel": int(config.get("multiturn.parallel", 4)),
                "min_turns": config.get("multiturn.min_turns") or None,
                "max_turns": config.get("multiturn.max_turns") or None,
            },
            "sla": {
                "input": int(config.get("sla.input_length", 65536)),
                "output": int(config.get("sla.output_tokens", 512)),
                "prefix_ratio": round(float(config.get("sla.prefix_ratio", 0.9)) * 100),
                "prefix_count": int(config.get("sla.prefix_count", 8)),
                "upper": int(config.get("sla.auto_tune.upper", 256)),
                "lower": int(config.get("sla.auto_tune.lower", 2)),
                "thresholds": config.get("sla.thresholds", {}) or {},
            },
            "accuracy": {
                "datasets": [
                    {
                        "key": key,
                        "label": str(item.get("label", key)),
                        "dataset": str(item.get("dataset", key)),
                        "description": str(item.get("description", "")),
                        "enabled": bool(item.get("enabled", True)),
                        "limit": item.get("limit"),
                    }
                    for key, item in datasets_cfg.items()
                ],
                "runs": int(config.get("accuracy.runs", 2)),
                "eval_batch_size": int(config.get("accuracy.eval_batch_size", 16) or 16),
                "limit": uniform_limit,
            },
            "agent": {
                "context": int(config.get("agent.context_required", 262144)),
                "duration": max(1, int(config.get("agent.duration_s", 900)) // 60),
                "parallel": int(config.get("agent.parallel", 4)),
                "memory_enforce": bool(config.get("agent.memory.enforce", True)),
                "weka_parallel_workers": str(config.get("agent.weka_parallel_workers", "auto") or "auto"),
                "dataset_name": str(config.get("agent.dataset_name", "AgentX-claudecode")),
                "variant": str(config.get("agent.dataset_variant", "auto") or "auto"),
                "dataset_path": str(config.get("agent.dataset_path", "") or ""),
                "force_smoke": bool(config.get("agent.force_smoke", False)),
                "available_variants": {
                    "256k": bool(hub and assets_hub.find_agentx_traces(hub, "256k")),
                    "full": bool(hub and assets_hub.find_agentx_traces(hub, "full")),
                },
            },
            "report_meta": {
                "title": str(config.get("report.title", "UCM 推理加速产品验收报告") or ""),
                "company": str(config.get("report.company", "") or ""),
                "operator": str(config.get("report.operator", "") or ""),
                "environment": {
                    "hardware": str(env_meta.get("hardware", "") or ""),
                    "inference_engine": str(env_meta.get("inference_engine", "") or ""),
                    "ucm_version": str(env_meta.get("ucm_version", "") or ""),
                    "notes": str(env_meta.get("notes", "") or ""),
                },
            },
            "running": bool(service.running or state.get("starting")),
            "progress": _progress_snapshot(),
            "report": _report_snapshot(),
        }

    @app.get("/api/defaults")
    def defaults_api() -> dict[str, Any]:
        """返回初始标准配置视图（供 GUI「标准验收」一键还原，不受上次冒烟运行影响）。"""
        base_cfg = Config.load(service.config.source)
        return _state_payload(base_cfg)

    @app.get("/api/doctor")
    def doctor_api(probe: bool = False, full_hash: bool = False) -> dict[str, Any]:
        """GUI 一键环境自检接口（默认快速体积校验资产包，避免 6GB+ 资产包卡顿十余秒）。"""
        results = run_doctor(
            service.config,
            probe=probe,
            mock=(service.mode == "mock"),
            fast_manifest=not full_hash,
        )
        return {
            "items": [
                {"name": r.name, "status": r.status, "detail": r.detail, "hint": r.hint}
                for r in results
            ],
            "failures": sum(1 for r in results if r.status == "fail"),
            "warnings": sum(1 for r in results if r.status == "warn"),
        }

    @app.post("/api/probe")
    def probe(body: ProbeBody) -> dict[str, Any]:
        base_url = body.base_url.strip().rstrip("/")
        model = body.model.strip()
        if not base_url or not (base_url.startswith("http://") or base_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="服务地址必须以 http:// 或 https:// 开头")
        if not model:
            raise HTTPException(status_code=400, detail="模型名称不能为空")
        no_proxy = (
            bool(body.no_proxy)
            if body.no_proxy is not None
            else bool(service.config.get("endpoint.no_proxy", True))
        )
        verify_ssl = (
            bool(body.verify_ssl)
            if body.verify_ssl is not None
            else bool(service.config.get("endpoint.verify_ssl", False))
        )
        existing_key = str(service.config.get("endpoint.api_key", "") or "")
        effective_key = "" if body.clear_api_key else (body.api_key if body.api_key else existing_key)
        # 仅在空闲时顺带同步端点到会话配置；任务运行中不阻塞连通探测
        if not service.running:
            try:
                service.update_endpoint(
                    base_url=base_url,
                    model=model,
                    api_key="" if body.clear_api_key else (body.api_key if body.api_key else None),
                )
                service.config.set("endpoint.no_proxy", no_proxy)
                service.config.set("endpoint.verify_ssl", verify_ssl)
            except (UCMAcceptError, ConfigError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        ep = Endpoint(
            base_url=base_url,
            model=model,
            api_key=effective_key,
            timeout_s=float(service.config.get("endpoint.timeout_s", 180)),
            connect_timeout_s=float(service.config.get("endpoint.connect_timeout_s", 8)),
            verify_ssl=verify_ssl,
            no_proxy=no_proxy,
            probe_mode=str(service.config.get("endpoint.probe_mode", "auto")),
        )
        if service.mode == "mock":
            from .engine.mock import MockEngine

            result = MockEngine(profile=service.mock_profile, delay_ms=0).probe(ep)
        else:
            from .engine.chat import ChatClient

            result = ChatClient(ep).probe()
        tc_supported = None
        tc_message = ""
        want_tc = (
            body.check_tool_calling
            if body.check_tool_calling is not None
            else ("general_fc" in service.config.enabled_accuracy_datasets())
        )
        if service.mode == "live" and result.connected and want_tc:
            from .engine.chat import ChatClient

            tc_supported, tc_message = ChatClient(ep).probe_tool_calling()
        metrics_backend = ""
        metrics_message = ""
        want_metrics = (
            bool(body.metrics_enabled)
            if body.metrics_enabled is not None
            else bool(service.config.get("endpoint.metrics_enabled", True))
        )
        if service.mode == "live" and result.connected and want_metrics:
            from .metrics import probe_metrics_backend

            m_eps = body.metrics_endpoints if body.metrics_endpoints is not None else service.config.get("endpoint.metrics_endpoints", [])
            m_custom = body.custom_metrics if body.custom_metrics is not None else service.config.get("endpoint.custom_metrics", [])
            _m_ok, metrics_backend, metrics_message = probe_metrics_backend(
                base_url,
                m_eps,
                timeout_s=min(5.0, ep.connect_timeout_s),
                no_proxy=no_proxy,
                verify_ssl=verify_ssl,
                api_key=effective_key,
                custom_metrics=m_custom,
            )
        return {
            "connected": result.connected,
            "message": result.message,
            "detail": result.detail,
            "latency_ms": result.latency_ms,
            "context_window": result.context_window,
            "tool_calling_supported": tc_supported,
            "tool_calling_message": tc_message,
            "metrics_backend": metrics_backend,
            "metrics_message": metrics_message,
        }

    @app.get("/api/assets/status")
    def assets_status(verify: str = "fast") -> dict[str, Any]:
        hub = assets_hub.find_assets_root(
            str(service.config.get("app.assets_dir", "") or "") or None
        )
        if hub is None:
            return {"configured": False, "path": "", "description": "未发现资产包",
                    "manifest_total": 0, "problems": [], "tokenizers": []}
        total, problems = assets_hub.verify_manifest(hub, check_hash=(verify == "full"))
        return {
            "configured": True,
            "path": str(hub),
            "description": assets_hub.describe(hub),
            "manifest_total": total,
            "problems": problems,
            "tokenizers": assets_hub.builtin_tokenizers(hub),
        }

    @app.post("/api/assets/import")
    def assets_import(body: AssetImportBody) -> dict[str, Any]:
        """后台启动资源包导入（合并分卷 → 解压 → SHA256 校验），前端轮询 status。

        大包解压动辄数分钟，同步请求易被浏览器/代理掐断；改为后台任务 +
        轮询后导入过程可感知、页面可关闭重开再查。
        """
        raw = str(body.path or "").strip()
        if not raw:
            raise HTTPException(status_code=400, detail="资源包路径为空")
        job = state["import_job"]
        with state["import_lock"]:
            if job["running"]:
                raise HTTPException(status_code=409, detail="已有资源包导入任务正在进行，请等待完成")
            job.update(
                running=True, stage="prepare", message="准备导入…",
                percent=0, started_at=time.time(), result=None, error=None,
            )

        from .assetpack import import_asset_pack

        def progress(stage: str, message: str) -> None:
            import re as _re

            with state["import_lock"]:
                job["stage"] = stage
                job["message"] = message
                m = _re.search(r"(\d{1,3})%", str(message or ""))
                if m:
                    job["percent"] = max(0, min(100, int(m.group(1))))
                elif stage == "verify":
                    job["percent"] = 99
                elif stage == "done":
                    job["percent"] = 100

        def runner() -> None:
            try:
                result = import_asset_pack(service.config, raw, progress=progress)
                hub = Path(result["hub"])
                total, problems = assets_hub.verify_manifest(hub)
                with state["import_lock"]:
                    job["result"] = {
                        "configured": not problems,
                        "path": str(hub),
                        "description": assets_hub.describe(hub),
                        "manifest_total": total,
                        "problems": problems,
                        "tokenizers": assets_hub.builtin_tokenizers(hub),
                        "summary": result.get("summary") or {},
                        "reused": bool(result.get("reused")),
                    }
                    job["stage"] = "done"
            except Exception as exc:  # noqa: BLE001 - 导入异常进入轮询结果
                import errno as _errno

                err_msg = str(exc)
                if isinstance(exc, PermissionError) or getattr(exc, "errno", None) in {_errno.EROFS, _errno.EACCES}:
                    err_msg = f"{err_msg}（目标目录不可写或为 Docker 只读挂载 :ro，请改用宿主机解压后挂载或更换可写目录）"
                with state["import_lock"]:
                    job["error"] = err_msg
                    job["stage"] = "error"
            finally:
                with state["import_lock"]:
                    job["running"] = False

        thread = threading.Thread(target=runner, name="ucm-assets-import", daemon=True)
        state["import_thread"] = thread
        thread.start()
        return {"started": True}

    @app.get("/api/assets/import/status")
    def assets_import_status() -> dict[str, Any]:
        with state["import_lock"]:
            job = dict(state["import_job"])
        started_at = job.get("started_at")
        job["elapsed_s"] = (
            round(time.time() - float(started_at), 1)
            if job.get("running") and started_at else None
        )
        return job

    @app.post("/api/run")
    def run(body: RunBody) -> JSONResponse:
        with state["lock"]:
            if service.running or state.get("starting"):
                raise HTTPException(status_code=409, detail="已有验收任务正在执行")
            state["starting"] = True
        try:
            items = _apply_payload(service, body.payload)
            service.preflight_live(items)
        except (UCMAcceptError, ConfigError, ValueError) as exc:
            with state["lock"]:
                state["starting"] = False
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            with state["lock"]:
                state["starting"] = False
            raise

        events: queue.Queue = queue.Queue(maxsize=256)

        def _push_event(ev: dict[str, Any]) -> None:
            # 有界队列：无人消费 SSE 时丢弃最旧事件，避免长跑任务内存无界增长
            try:
                events.put_nowait(ev)
            except queue.Full:
                try:
                    events.get_nowait()
                except queue.Empty:
                    pass
                try:
                    events.put_nowait(ev)
                except queue.Full:
                    pass

        with state["lock"]:
            state["events"] = events
            state["error"] = None
            state["log_lines"] = []
            state["log_entries"] = []
            state["log_dropped"] = 0
            state["last_progress"] = {}

        _LOG_MEM_LIMIT = 20000
        _LOG_MEM_TRIM = 2000

        def on_progress(event: ProgressEvent) -> None:
            snapshot = service.progress_snapshot() or {}
            if snapshot:
                with state["lock"]:
                    state["last_progress"] = snapshot
            if event.level == "progress":
                # 子进程心跳进度：只刷新进度，不产生日志行
                _push_event({"type": "progress", "progress": snapshot})
                return
            meta = ITEM_BY_KEY.get(event.item)
            item_label = meta.short if meta else event.item
            prefix = f"[{event.item}] " if event.item else ""
            line = f"[{event.overall * 100:5.1f}%] {prefix}{event.message}"
            entry = {
                "text": line,
                "item": event.item,
                "item_name": item_label,
                "level": event.level,
                "overall": round(event.overall, 4),
                "fraction": round(event.fraction, 4),
                "step": event.step,
                "message": event.message,
            }
            with state["lock"]:
                state["log_lines"].append(line)
                state["log_entries"].append(entry)
                if len(state["log_lines"]) > _LOG_MEM_LIMIT:
                    del state["log_lines"][:_LOG_MEM_TRIM]
                    del state["log_entries"][:_LOG_MEM_TRIM]
                    state["log_dropped"] = int(state.get("log_dropped", 0)) + _LOG_MEM_TRIM
            _push_event({"type": "log", "line": line, "entry": entry})
            _push_event({"type": "status"})

        merge_run_id = str(body.merge_run_id or "").strip() or None

        def runner() -> None:
            try:
                report: AcceptanceReport = service.run_all(
                    keys=items,
                    progress=on_progress,
                    skip_preflight=True,
                    merge_from_run_id=merge_run_id,
                )
                _push_event({"type": "done", "conclusion": report.conclusion, "run_id": report.run_id})
            except Exception as exc:  # noqa: BLE001 - 执行异常转为 SSE 事件
                with state["lock"]:
                    state["error"] = str(exc)
                    state["log_lines"].append(f"✗ 执行失败：{exc}")
                    state["log_entries"].append(
                        {"text": f"✗ 执行失败：{exc}", "item": "", "item_name": "",
                         "level": "error", "overall": None, "fraction": None,
                         "step": "", "message": str(exc)}
                    )
                _push_event({"type": "error", "message": str(exc)})
            finally:
                with state["lock"]:
                    state["starting"] = False

        thread = threading.Thread(target=runner, name="ucm-run", daemon=True)
        state["thread"] = thread
        thread.start()
        return JSONResponse({"started": True, "items": items})

    @app.post("/api/cancel")
    def cancel() -> dict[str, Any]:
        service.cancel()
        return {"canceled": True}

    @app.get("/api/events")
    def events() -> StreamingResponse:
        def stream() -> Iterator[str]:
            q: queue.Queue | None = state.get("events")
            if q is None:
                yield "data: " + json.dumps({"type": "idle"}, ensure_ascii=False) + "\n\n"
                return
            import time as _time

            deadline_idle = 600.0
            last = _time.monotonic()
            while True:
                try:
                    item = q.get(timeout=1.0)
                    last = _time.monotonic()
                except queue.Empty:
                    if not service.running and q.empty():
                        yield "data: " + json.dumps({"type": "status"}) + "\n\n"
                        yield "data: " + json.dumps({"type": "done"}, ensure_ascii=False) + "\n\n"
                        return
                    if _time.monotonic() - last > deadline_idle:
                        return
                    continue
                yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
                if item.get("type") in {"done", "error"}:
                    yield "data: " + json.dumps({"type": "status"}, ensure_ascii=False) + "\n\n"
                    return

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                     "Connection": "keep-alive"},
        )

    @app.get("/api/log")
    def run_log(offset: int = 0) -> dict[str, Any]:
        """增量日志：offset 为前端已接收行数，返回之后的行；供前端 1s 轮询（公网代理可能缓冲 SSE）。"""
        with state["lock"]:
            lines = list(state.get("log_lines", []))
            entries = list(state.get("log_entries", []))
            dropped = int(state.get("log_dropped", 0))
            run_error = state.get("error")
        total = dropped + len(lines)
        rel = offset - dropped
        start = rel if 0 <= rel <= len(lines) else 0
        new_lines = lines[start:]
        new_entries = entries[start:] if len(entries) == len(lines) else []
        return {
            "total": total,
            "lines": new_lines,
            "entries": new_entries,
            "running": bool(service.running or state.get("starting")),
            "progress": _progress_snapshot(),
            "report": _report_snapshot(),
            "error": run_error,
        }

    @app.get("/api/progress")
    def progress_api() -> dict[str, Any]:
        """结构化进度：当前测试项、步骤、进度比例与逐项状态。"""
        return _progress_snapshot()

    @app.get("/api/state")
    def state_api() -> dict[str, Any]:
        return _state_payload()

    def _safe_run_dir(run_id: str) -> Path | None:
        """校验 run_id 不含路径穿越且落在 outputs/runs/ 内。"""
        cleaned = str(run_id or "").strip()
        if not cleaned or any(token in cleaned for token in ("/", "\\", "..")):
            return None
        runs_root = (service.outputs_root / "runs").resolve()
        candidate = (runs_root / cleaned).resolve()
        if not candidate.is_relative_to(runs_root):
            return None
        return candidate

    def _report_paths(run_id: str = "") -> tuple[Path | None, Path | None]:
        """报告 JSON/HTML 路径：优先会话当前报告（与 /api/state 同源），
        其次 ?run_id= 指定的历史 run，最后回退磁盘最新。"""
        report = service.current_report()
        if report is not None and not run_id:
            run_dir = Path(report.output_dir) if report.output_dir else None
            if run_dir and (run_dir / "report.json").exists():
                return run_dir / "report.json", run_dir / "report.html"
        if run_id:
            run_dir = _safe_run_dir(run_id)
            if run_dir and (run_dir / "report.json").exists():
                return run_dir / "report.json", run_dir / "report.html"
            return None, None
        latest = find_latest_report(service.outputs_root)
        if latest:
            return latest, latest.with_name("report.html")
        return None, None

    @app.get("/api/runs")
    def runs_list() -> list[dict[str, Any]]:
        """列出输出目录中所有已完成验收 run 的摘要（供结果对比选择）。"""
        out = []
        runs_root = service.outputs_root / "runs"
        if runs_root.is_dir():
            for run_dir in sorted(runs_root.iterdir(), reverse=True):
                rj = run_dir / "report.json"
                if not rj.exists():
                    continue
                try:
                    report = AcceptanceReport.load_json(rj)
                except Exception:  # noqa: BLE001 - 损坏报告跳过
                    continue
                items = {
                    key: item.status.value
                    for key, item in report.items.items()
                }
                out.append({
                    "run_id": report.run_id,
                    "conclusion": report.conclusion,
                    "mode": report.mode,
                    "started_at": report.started_at,
                    "selected": report.selected_keys(),
                    "items": items,
                })
        return out

    @app.post("/api/compare", response_class=HTMLResponse)
    def compare_page(payload: dict[str, Any] = Body(default={})) -> HTMLResponse:  # noqa: B008
        """多结果对比报告（1~5 个结果，标签着色；支持盘上 run_id 与上传 JSON）。"""
        entries_raw = (payload or {}).get("entries") or []
        entries = []
        for entry in entries_raw[:5]:
            label = str(entry.get("label") or "").strip() or str(entry.get("run_id") or "结果")
            report: AcceptanceReport | None = None
            if entry.get("report_json"):
                try:
                    report = AcceptanceReport.from_dict(entry["report_json"])
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(status_code=400,
                                        detail=f"{label}：上传的 report.json 无效（{exc}）") from exc
            elif entry.get("run_id"):
                run_dir = _safe_run_dir(str(entry["run_id"]))
                rj = (run_dir / "report.json") if run_dir else None
                if not rj or not rj.exists():
                    raise HTTPException(status_code=404, detail=f"{label}：找不到 {entry['run_id']} 的报告")
                try:
                    report = AcceptanceReport.load_json(rj)
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(status_code=400,
                                        detail=f"{label}：报告读取失败（{exc}）") from exc
            if report is not None:
                entries.append({"label": label, "report": report})
        if not 1 <= len(entries) <= 5:
            raise HTTPException(status_code=400, detail="请选择 1~5 个结果进行对比")
        from .compare import build_compare_html
        return HTMLResponse(build_compare_html(entries))

    @app.get("/api/runs/{run_id}/files/{file_path:path}")
    def run_artifact(run_id: str, file_path: str) -> FileResponse:
        """安全读取某次 run 目录内的原始产物（报告内相对链接经 <base> 解析到这里）。

        路径限制在 ``<outputs>/runs/<run_id>/`` 内并拒绝 ``..``/符号链接逃逸；
        报告在 GUI 内点击原始 JSON/CSV/TXT 不再 404（issue #10）。
        """
        if not run_id or any(token in run_id for token in ("/", "\\", "..")):
            raise HTTPException(status_code=404, detail="无效的任务编号")
        runs_root = (service.outputs_root / "runs").resolve()
        run_dir = (runs_root / run_id).resolve()
        if not run_dir.is_relative_to(runs_root) or not run_dir.is_dir():
            raise HTTPException(status_code=404, detail="任务目录不存在")
        target = (run_dir / file_path).resolve()
        if not target.is_relative_to(run_dir) or not target.is_file():
            raise HTTPException(status_code=404, detail="原始产物不存在")
        media_type = _ARTIFACT_MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
        return FileResponse(str(target), media_type=media_type)

    @app.get("/api/report", response_class=HTMLResponse)
    def report_html(run_id: str = "") -> HTMLResponse:
        json_path, html_path = _report_paths(run_id)
        # 历史 run 只有 report.json 时现场渲染报告（不依赖预先落盘的 report.html）
        if (not html_path or not html_path.exists()) and json_path and json_path.exists():
            try:
                report = AcceptanceReport.load_json(json_path)
                html_path = json_path.with_name("report.html")
                html_path.write_text(render_report(report, report_dir=json_path.parent), encoding="utf-8")
            except Exception:  # noqa: BLE001 - 渲染失败回退占位页
                html_path = None
        if not html_path or not html_path.exists():
            # 尚无报告：返回 200 占位页（404 会成为浏览器 console 常驻报错噪音）
            return HTMLResponse(
                '<div style="font:13px sans-serif;color:#888;padding:24px">'
                "执行测试后，这里会显示完整验收报告。</div>"
            )
        html_text = html_path.read_text(encoding="utf-8")
        # 报告内原始产物链接是相对路径；嵌入 iframe srcdoc 时按页面源解析会 404。
        # 注入 <base> 让相对链接落到 /api/runs/<run_id>/files/...（落盘 HTML 本身不变）。
        base_tag = f'<base href="/api/runs/{html_path.parent.name}/files/">'
        if "<base " not in html_text:
            if "<head>" in html_text:
                html_text = html_text.replace("<head>", f"<head>\n{base_tag}", 1)
            else:
                html_text = base_tag + html_text
        return HTMLResponse(html_text, headers={"Cache-Control": "no-store"})

    @app.get("/api/report/download")
    def report_download(run_id: str = "") -> Response:
        _json_path, html_path = _report_paths(run_id)
        if not html_path or not html_path.exists():
            raise HTTPException(status_code=404, detail="尚未生成报告")
        return Response(
            content=html_path.read_bytes(),
            media_type="text/html",
            headers={"Content-Disposition": f'attachment; filename="report-{html_path.parent.name}.html"'},
        )

    @app.post("/api/runs/{run_id}/meta")
    def update_run_meta(run_id: str, body: ReportMetaBody) -> dict[str, Any]:
        """事后更新指定 run 的交付元信息（客户、硬件、UCM 版本、备注等）并重新渲染 report.html。"""
        run_dir = _safe_run_dir(run_id)
        if not run_dir or not (run_dir / "report.json").is_file():
            raise HTTPException(status_code=404, detail="找不到指定验收任务")
        json_path = run_dir / "report.json"
        try:
            report = AcceptanceReport.load_json(json_path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"读取报告失败：{exc}") from exc
        rep_cfg = report.config_snapshot.setdefault("report", {})
        env_cfg = rep_cfg.setdefault("environment", {})
        if body.title is not None and body.title.strip():
            report.title = body.title.strip()
            rep_cfg["title"] = body.title.strip()
        if body.company is not None:
            rep_cfg["company"] = body.company.strip()
        if body.operator is not None:
            rep_cfg["operator"] = body.operator.strip()
        if body.hardware is not None:
            env_cfg["hardware"] = body.hardware.strip()
        if body.inference_engine is not None:
            env_cfg["inference_engine"] = body.inference_engine.strip()
        if body.ucm_version is not None:
            env_cfg["ucm_version"] = body.ucm_version.strip()
        if body.notes is not None:
            env_cfg["notes"] = body.notes.strip()
        report.save_json(json_path)
        html_path = run_dir / "report.html"
        html_path.write_text(render_report(report, report_dir=run_dir), encoding="utf-8")
        # 若当前会话展示的正是该 run，同步更新内存快照
        cur = service.current_report()
        if cur is not None and cur.run_id == report.run_id:
            cur.title = report.title
            cur.config_snapshot = report.config_snapshot
        return {
            "run_id": report.run_id,
            "title": report.title,
            "company": rep_cfg.get("company", ""),
            "operator": rep_cfg.get("operator", ""),
            "environment": env_cfg,
        }

    @app.post("/api/config/save")
    def config_save(body: SaveBody) -> dict[str, Any]:
        target = clean_user_path(body.path) or "./ucm-accept.user.yaml"
        target_path = Path(target).expanduser()
        if ".." in target_path.parts:
            raise HTTPException(status_code=400, detail="保存路径不允许包含 ..")
        if target_path.suffix.lower() not in {".yaml", ".yml"}:
            raise HTTPException(status_code=400, detail="配置文件后缀须为 .yaml 或 .yml")
        cfg_to_save = service.config
        if body.payload:
            try:
                cfg_to_save, _ = _build_candidate_config(service, body.payload)
                if not service.running:
                    service.replace_config(cfg_to_save)
            except (UCMAcceptError, ConfigError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f"配置校验失败：{exc}") from exc
        try:
            saved = cfg_to_save.save(target)
        except (OSError, ConfigError) as exc:
            raise HTTPException(status_code=400, detail=f"保存失败：{exc}") from exc
        return {"saved": str(saved)}

    @app.get("/api/report/json")
    def report_json_download(run_id: str = "") -> Response:
        json_path, _html_path = _report_paths(run_id)
        if not json_path or not json_path.exists():
            raise HTTPException(status_code=404, detail="尚未生成报告")
        return Response(
            content=json_path.read_bytes(),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="report-{json_path.parent.name}.json"'},
        )

    @app.get("/api/log/download")
    def log_download() -> Response:
        report = service.current_report()
        if report is not None and report.output_dir:
            disk_log = Path(report.output_dir) / "run.log"
            if disk_log.is_file():
                return FileResponse(
                    str(disk_log),
                    media_type="text/plain; charset=utf-8",
                    filename="ucm-run.log",
                )
        with state["lock"]:
            text = "\n".join(state.get("log_lines", []))
        return Response(
            content=text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="ucm-run.log"'},
        )

    @app.get("/api/report/bundle")
    def report_bundle(run_id: str = "") -> FileResponse:
        """把当前 run 目录整体打包为 zip（落临时文件流式返回，避免大产物在内存中 OOM）。"""
        _json_path, html_path = _report_paths(run_id)
        run_dir = html_path.parent if html_path else None
        if not run_dir or not run_dir.is_dir():
            raise HTTPException(status_code=404, detail="报告目录不存在")
        fd, tmp_name = tempfile.mkstemp(prefix="ucm-bundle-", suffix=".zip")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for file_path in sorted(run_dir.rglob("*")):
                    if "_local_dataset" in file_path.parts or "_evalscope_cache" in file_path.parts:
                        continue
                    if file_path.is_file() and not file_path.is_symlink():
                        zf.write(file_path, file_path.relative_to(run_dir.parent))
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
        filename = f"ucm-accept-run-{run_dir.name}.zip"
        return FileResponse(
            str(tmp_path),
            media_type="application/zip",
            filename=filename,
            background=BackgroundTask(lambda p: Path(p).unlink(missing_ok=True), str(tmp_path)),
        )

    @app.get("/api/report/export/pdf")
    def report_pdf(run_id: str = "") -> Response:
        _json_path, html_path = _report_paths(run_id)
        if not html_path or not html_path.exists():
            raise HTTPException(status_code=404, detail="尚未生成报告")
        try:
            from .report import export_pdf as export_report_pdf

            pdf_path = export_report_pdf(html_path)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"PDF 导出失败：{exc}") from exc
        return Response(
            content=pdf_path.read_bytes(),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="report-{html_path.parent.name}.pdf"'},
        )

    @app.get("/api/config/export")
    def config_export() -> Response:
        content = service.config.to_yaml() if hasattr(service.config, "to_yaml") else None
        if content is None:
            raise HTTPException(status_code=500, detail="导出失败")
        return Response(
            content=content,
            media_type="application/yaml",
            headers={"Content-Disposition": 'attachment; filename="ucm-accept.export.yaml"'},
        )

    def _sessions_dir() -> Path:
        d = service.outputs_root / "diagnostics" / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _safe_sid(session_id: str) -> str:
        raw = (session_id or "default").strip() or "default"
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in raw)[:48]
        return safe or "default"

    def _persist_session(sid: str, harness: Any, title: str = "") -> None:
        try:
            payload = harness.export_state()
            path = _sessions_dir() / f"{sid}.json"
            existing_title = ""
            if path.is_file():
                try:
                    existing_title = str(json.loads(path.read_text(encoding="utf-8")).get("title") or "")
                except Exception:  # noqa: BLE001
                    existing_title = ""
            if not existing_title and title:
                existing_title = title[:36]
            if not existing_title:
                for m in payload.get("messages") or []:
                    if m.get("role") == "user" and m.get("content"):
                        existing_title = str(m["content"])[:36]
                        break
            payload["id"] = sid
            payload["title"] = existing_title or "新建排障对话"
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _get_assistant_harness(
        session_id: str,
        override: AssistantOverrideEndpoint | None = None,
        *,
        allow_bash: bool | None = None,
        enabled_tools: list[str] | None = None,
    ):
        from .harness import DiagnosticHarness
        from .harness.context import endpoint_from_config

        sid = _safe_sid(session_id)
        with state["assistant_lock"]:
            sessions: dict[str, Any] = state["assistant_sessions"]
            harness = sessions.get(sid)
            if harness is None:
                if len(sessions) >= 12:
                    oldest = next(iter(sessions))
                    sessions.pop(oldest, None)
                def _assist_progress(ev: ProgressEvent) -> None:
                    line = f"[{ev.item or 'run'}] {ev.message}" if ev.message else ""
                    if not line:
                        return
                    with state["lock"]:
                        state["log_lines"].append(line)
                        if len(state["log_lines"]) > 8000:
                            state["log_lines"] = state["log_lines"][-8000:]

                harness = DiagnosticHarness(
                    lambda: service.config,
                    log_provider=lambda: list(state.get("log_lines", [])),
                    is_running_provider=lambda: bool(service.running),
                    service_provider=lambda: service,
                    progress_sink=_assist_progress,
                    mock_mode=(service.mode == "mock"),
                )
                saved_path = _sessions_dir() / f"{sid}.json"
                if saved_path.is_file():
                    try:
                        harness.load_state(json.loads(saved_path.read_text(encoding="utf-8")))
                    except Exception:  # noqa: BLE001
                        pass
                sessions[sid] = harness
        if override and (override.base_url.strip() or override.model.strip()):
            base = endpoint_from_config(service.config)
            harness.override_endpoint = Endpoint(
                base_url=(override.base_url.strip() or base.base_url),
                model=(override.model.strip() or base.model),
                api_key=(override.api_key if override.api_key else base.api_key),
                timeout_s=base.timeout_s,
                connect_timeout_s=base.connect_timeout_s,
                no_proxy=base.no_proxy,
                verify_ssl=base.verify_ssl,
            )
        elif override is not None and not override.base_url.strip() and not override.model.strip():
            harness.override_endpoint = None
        if allow_bash is not None:
            harness.allow_bash = bool(allow_bash)
        if enabled_tools is not None:
            harness.enabled_tools = set(enabled_tools)
        return sid, harness

    @app.get("/api/assistant/status")
    def assistant_status() -> dict[str, Any]:
        from .harness import build_default_tools
        from .harness.context import endpoint_from_config

        ep = endpoint_from_config(service.config)
        pi_enabled = os.environ.get("UCM_ENABLE_PI", "").strip().lower() in {"1", "true", "yes", "on"}
        pi_port = os.environ.get("UCM_PI_WEB_PORT", "8081").strip() or "8081"
        reg = build_default_tools(lambda: service.config)
        return {
            "enabled": True,
            "mode": service.mode,
            "running": bool(service.running),
            "endpoint": {"base_url": ep.base_url, "model": ep.model, "has_api_key": bool(ep.api_key)},
            "tools": reg.names(),
            "tool_specs": reg.describe_all(),
            "pi_web_enabled": pi_enabled,
            "pi_web_port": int(pi_port) if pi_port.isdigit() else 8081,
        }

    @app.post("/api/assistant/probe")
    def assistant_probe(body: AssistantProbeBody) -> dict[str, Any]:
        from .engine.chat import ChatClient
        from .harness.context import endpoint_from_config

        base = endpoint_from_config(service.config)
        ep = Endpoint(
            base_url=(body.base_url.strip() or base.base_url),
            model=(body.model.strip() or base.model),
            api_key=(body.api_key if body.api_key else base.api_key),
            timeout_s=base.timeout_s,
            connect_timeout_s=base.connect_timeout_s,
            no_proxy=base.no_proxy,
            verify_ssl=base.verify_ssl,
        )
        if not ep.base_url or not ep.model:
            return {"connected": False, "message": "请先填写服务地址与模型名称"}
        if service.mode == "mock" and not body.base_url.strip():
            return {
                "connected": True,
                "message": f"模拟模式连通（{ep.model}）",
                "latency_ms": 1.0,
                "tool_calling_ok": True,
                "tool_calling_msg": "模拟模式支持工具调用",
            }
        client = ChatClient(ep)
        res = client.probe()
        tc_ok: bool | None = None
        tc_msg = ""
        if res.connected and body.check_tool_calling:
            tc_ok, tc_msg = client.probe_tool_calling()
        return {
            "connected": res.connected,
            "message": res.message,
            "latency_ms": round(res.latency_ms, 1) if res.latency_ms is not None else None,
            "models": res.models[:15],
            "context_window": res.context_window,
            "tool_calling_ok": tc_ok,
            "tool_calling_msg": tc_msg,
        }

    @app.get("/api/assistant/sessions")
    def assistant_list_sessions() -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        sdir = _sessions_dir()
        for f in sorted(sdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:30]:
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                msgs = data.get("messages") or []
                items.append(
                    {
                        "id": str(data.get("id") or f.stem),
                        "title": str(data.get("title") or "排障对话"),
                        "updated_at": str(data.get("updated_at") or ""),
                        "message_count": len(msgs),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return {"sessions": items}

    @app.get("/api/assistant/sessions/{session_id}")
    def assistant_get_session(session_id: str) -> dict[str, Any]:
        sid = _safe_sid(session_id)
        path = _sessions_dir() / f"{sid}.json"
        if not path.is_file():
            return {"id": sid, "title": "新建排障对话", "messages": []}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"读取会话失败：{exc}") from exc

    @app.delete("/api/assistant/sessions/{session_id}")
    def assistant_delete_session(session_id: str) -> dict[str, Any]:
        sid = _safe_sid(session_id)
        with state["assistant_lock"]:
            state["assistant_sessions"].pop(sid, None)
        path = _sessions_dir() / f"{sid}.json"
        path.unlink(missing_ok=True)
        return {"ok": True, "session_id": sid}

    @app.post("/api/assistant/chat")
    def assistant_chat(body: AssistantChatBody) -> dict[str, Any]:
        from .harness import ImageAttachment

        msg = (body.message or "").strip()
        images = [
            ImageAttachment(name=item.name or "image.png", data_url=item.data_url)
            for item in (body.images or [])
            if item.data_url and item.data_url.startswith("data:image/")
        ]
        if not msg and not images:
            raise HTTPException(status_code=400, detail="请输入排障问题或粘贴截图")
        sid, harness = _get_assistant_harness(
            body.session_id,
            body.override_endpoint,
            allow_bash=body.allow_bash,
            enabled_tools=body.enabled_tools,
        )
        turn = harness.run_turn(msg or "请帮我分析这张截图中的报错或异常。", images=images or None)
        _persist_session(sid, harness, title=msg)
        res = turn.to_dict()
        res["session_id"] = sid
        return res

    @app.post("/api/assistant/chat/stream")
    def assistant_chat_stream(body: AssistantChatBody) -> StreamingResponse:
        """SSE streaming endpoint for real-time tool progress + typewriter token streaming."""
        from .harness import ImageAttachment

        msg = (body.message or "").strip()
        images = [
            ImageAttachment(name=item.name or "image.png", data_url=item.data_url)
            for item in (body.images or [])
            if item.data_url and item.data_url.startswith("data:image/")
        ]
        if not msg and not images:
            raise HTTPException(status_code=400, detail="请输入排障问题或粘贴截图")
        sid, harness = _get_assistant_harness(
            body.session_id,
            body.override_endpoint,
            allow_bash=body.allow_bash,
            enabled_tools=body.enabled_tools,
        )
        ev_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

        def _worker() -> None:
            try:
                turn = harness.run_turn(
                    msg or "请帮我分析这张截图中的报错或异常。",
                    images=images or None,
                    on_event=lambda ev: ev_queue.put(ev),
                    stream=True,
                )
                _persist_session(sid, harness, title=msg)
                done_payload = turn.to_dict()
                done_payload["type"] = "done"
                done_payload["session_id"] = sid
                ev_queue.put(done_payload)
            except Exception as exc:  # noqa: BLE001
                ev_queue.put({"type": "error", "message": str(exc)})
            finally:
                ev_queue.put(None)

        threading.Thread(target=_worker, daemon=True).start()

        def _iter() -> Iterator[bytes]:
            while True:
                item = ev_queue.get()
                if item is None:
                    break
                yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode()

        return StreamingResponse(
            _iter(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/assistant/reset")
    def assistant_reset(body: AssistantSessionBody) -> dict[str, Any]:
        sid = _safe_sid(body.session_id)
        with state["assistant_lock"]:
            harness = state["assistant_sessions"].get(sid)
            if harness is not None:
                harness.reset()
        (_sessions_dir() / f"{sid}.json").unlink(missing_ok=True)
        return {"ok": True, "session_id": sid}

    @app.post("/api/assistant/export")
    def assistant_export(body: AssistantSessionBody) -> dict[str, Any]:
        sid, harness = _get_assistant_harness(body.session_id)
        try:
            dest = harness.export_conversation(title=body.title or "web-diag")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"导出失败：{exc}") from exc
        return {"ok": True, "path": str(dest), "session_id": sid}

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse((_WEB_DIR / "index.html").read_text(encoding="utf-8"))

    return app


def main(
    config: Config | None = None,
    *,
    mode: str = "live",
    mock_profile: str = "nominal",
    mock_delay_ms: int | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    open_browser: bool = True,
) -> int:
    import signal
    import socket
    import time as _time
    import webbrowser

    import uvicorn

    from .utils import has_desktop

    config = config or Config.load()
    service = AcceptanceService(config, mode=mode, mock_profile=mock_profile, mock_delay_ms=mock_delay_ms)
    if service.load_latest_report():
        print("已加载最近一次验收报告。", flush=True)

    def _find_free_port(host_: str) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((host_, 0))
            return sock.getsockname()[1]

    chosen_port = port or _find_free_port(host)
    app = create_app(service)

    def _graceful(signum: int, _frame: Any) -> None:
        print("\n收到退出信号，正在停止当前验收任务并保存报告…")
        service.shutdown(timeout=10.0)
        signal.signal(signum, signal.SIG_DFL)
        import os

        os.kill(os.getpid(), signum)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _graceful)
        except (ValueError, OSError):  # noqa: BLE001
            pass

    url = f"http://{host}:{chosen_port}"
    print(f"UCM 验收工具已启动：{url}", flush=True)
    if open_browser and has_desktop():
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()

    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=chosen_port, log_level="warning", access_log=False)
    )
    try:
        server.run()
    except KeyboardInterrupt:
        service.shutdown(timeout=10.0)
        return 0
    _time.sleep(0.1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
