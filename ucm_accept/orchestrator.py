from __future__ import annotations

import json
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from . import assets as assets_hub
from .config import Config
from .engine.base import (
    AccuracyParams,
    AgentParams,
    Endpoint,
    Engine,
    MultiturnParams,
    PerfParams,
    SlaNativeParams,
)
from .engine.parser import parse_tqdm_progress
from .errors import AssetError, CancelledError, UCMAcceptError
from .events import ProgressCallback, emit
from .metrics import (
    aggregate_cache_metrics,
    collect_snapshot,
    derive_metrics_endpoints,
    diff_snapshots,
    mock_cache_metrics,
)
from .models import (
    ITEM_BY_KEY,
    ITEM_KEYS,
    AcceptanceReport,
    AccuracyDataset,
    AccuracyDetail,
    AccuracyRun,
    ItemResult,
    PerfDetail,
    SlaTarget,
    Status,
    human_duration,
    iso_now,
    percent,
)
from .report import render_report
from .tokenizer import ensure_chat_template
from .utils import (
    available_memory_bytes,
    clean_user_path,
    ensure_dir,
    memory_gb_text,
    new_run_id,
    relative_artifact,
    resolve_weka_workers,
    sanitize_log_line_utf8,
    set_latest_pointer,
    write_json_atomic,
)

# 兼容“精度数据集配置里没有显式 limit”的情况
_FALLBACK_LIMIT = 0  # 0 = 全量（不向 evalscope 传 --limit）


class Orchestrator:
    """五项验收测试的编排器；同一实例顺序执行，不并发调用引擎。"""

    def __init__(
        self,
        config: Config,
        engine: Engine,
        *,
        outputs_root: str | Path | None = None,
        run_id: str | None = None,
        progress: ProgressCallback | None = None,
    ):
        self.config = config
        self.engine = engine
        self.progress = progress
        self.run_id = run_id or new_run_id()
        root = Path(outputs_root) if outputs_root else config.report_dir
        self.outputs_root = ensure_dir(root)
        self.run_dir = ensure_dir(self.outputs_root / "runs" / self.run_id)
        self.raw_root = ensure_dir(self.run_dir / "evalscope")
        self.item_dir = ensure_dir(self.run_dir / "items")
        self.log_path = self.run_dir / "run.log"
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._busy = False
        self._fraction = 0.0
        self._overall_base = 0.0
        self._overall_span = 1.0
        self._current: ItemResult | None = None
        endpoint = self._endpoint()
        # 结构化进度状态（/api/state、/api/progress、前端进度条与逐项状态共用）
        self._progress_lock = threading.Lock()
        self._run_started = time.monotonic()
        self._step_label = ""
        self._step_start = 0.0
        self._step_end = 1.0
        self._last_progress_emit = 0.0
        self._last_progress_value = -1.0
        self._sla_checks = 0
        self._agent_stage = ""
        self._agent_profiling_pct = 0.0
        self._agent_phase_desc = ""
        self._selected_keys = list(ITEM_KEYS)
        self._progress: dict[str, Any] = {
            "run_id": self.run_id,
            "running": False,
            "selected": list(ITEM_KEYS),
            "current_item": "",
            "current_index": 0,
            "total_items": 0,
            "step": "",
            "message": "",
            "fraction": 0.0,
            "overall": 0.0,
            "started_at": iso_now(),
            "updated_at": iso_now(),
            "elapsed_s": 0.0,
        }
        self._progress_items: dict[str, dict[str, Any]] = {
            key: {
                "key": key,
                "name": ITEM_BY_KEY[key].name,
                "short": ITEM_BY_KEY[key].short,
                "status": Status.PENDING.value,
                "summary": "",
                "fraction": 0.0,
                "duration_s": None,
                "selected": True,
            }
            for key in ITEM_KEYS
        }
        self.report = AcceptanceReport(
            run_id=self.run_id,
            mode=engine.mode,
            endpoint=endpoint.to_public_dict(),
            started_at=iso_now(),
            config_snapshot=config.masked(),
            output_dir=str(self.run_dir),
            title=str(config.get("report.title", "UCM 推理加速产品验收报告")),
        )
        banner = getattr(engine, "banner", "")
        self._append_log(f"验收任务 {self.run_id} 启动（{engine.mode} 模式{banner}）")
        self.write_outputs()

    # ---------------------------------------------------------------- helpers
    def _endpoint(self) -> Endpoint:
        return Endpoint(
            base_url=str(self.config.get("endpoint.base_url")),
            model=str(self.config.get("endpoint.model")),
            api_key=str(self.config.get("endpoint.api_key", "") or ""),
            timeout_s=float(self.config.get("endpoint.timeout_s", 180)),
            connect_timeout_s=float(self.config.get("endpoint.connect_timeout_s", 8)),
            verify_ssl=bool(self.config.get("endpoint.verify_ssl", False)),
            no_proxy=bool(self.config.get("endpoint.no_proxy", True)),
            probe_mode=str(self.config.get("endpoint.probe_mode", "auto")),
        )

    def _cache_metrics_enabled(self) -> bool:
        return bool(self.config.get("endpoint.metrics_enabled", True))

    def _capture_cache_snapshot(self) -> dict[str, Any] | None:
        """测试前/后抓取一次推理服务及存储侧 `/metrics` 快照（mock 模式返回 None，由结束时生成模拟值）。"""
        if not self._cache_metrics_enabled() or getattr(self.engine, "mode", "live") == "mock":
            return None
        custom_metrics = self.config.get("endpoint.custom_metrics", []) or []
        endpoints = derive_metrics_endpoints(
            str(self.config.get("endpoint.base_url", "") or ""),
            self.config.get("endpoint.metrics_endpoints", []) or None,
            custom_metrics=custom_metrics,
        )
        if not endpoints:
            return None
        return collect_snapshot(
            endpoints,
            timeout_s=min(8.0, float(self.config.get("endpoint.connect_timeout_s", 8) or 8)),
            no_proxy=bool(self.config.get("endpoint.no_proxy", True)),
            verify_ssl=bool(self.config.get("endpoint.verify_ssl", False)),
            api_key=str(self.config.get("endpoint.api_key", "") or ""),
            custom_metrics=custom_metrics,
        )

    def _finish_cache_metrics(
        self,
        before: dict[str, Any] | None,
        seed_key: str,
        *,
        mock_hbm: float = 0.62,
        mock_ext: float = 0.28,
    ) -> dict[str, Any] | None:
        if not self._cache_metrics_enabled():
            return None
        if getattr(self.engine, "mode", "live") == "mock":
            return mock_cache_metrics(seed_key, hbm_rate=mock_hbm, ext_rate=mock_ext)
        after = self._capture_cache_snapshot()
        custom_metrics = self.config.get("endpoint.custom_metrics", []) or []
        return diff_snapshots(before, after, custom_metrics=custom_metrics)

    @staticmethod
    def _format_cache_brief(metrics: dict[str, Any] | None) -> str:
        if not isinstance(metrics, dict) or not metrics.get("available"):
            return ""
        parts = []
        if metrics.get("hbm_hit_rate") is not None:
            parts.append(f"HBM 命中 {percent(metrics['hbm_hit_rate'])}")
        if metrics.get("external_available") and metrics.get("external_hit_rate") is not None:
            parts.append(f"外部缓存命中 {percent(metrics['external_hit_rate'])}")
        if not parts:
            return ""
        be = metrics.get("backend") or ""
        return f"（{' / '.join(parts)}" + (f" · {be}" if be else "") + "）"

    def _tokenizer(self) -> str:
        raw = str(self.config.get("perf.tokenizer_path", "") or "").strip()
        if not raw:
            fallback = self._builtin_tokenizer()
            if fallback:
                self._emit(
                    f"未配置 tokenizer，自动改用资产包内置：{fallback}",
                    level="warning",
                )
                return self._ensure_tokenizer_template(Path(fallback))
            if getattr(self.engine, "mode", "live") != "mock":
                raise AssetError(
                    "未配置 Tokenizer：性能 / 多轮 / SLA / Agent 测试均需要 tokenizer。"
                    "请在配置中选择资产包内置 tokenizer，或填写有效的本地路径 / 模型 ID。"
                )
            return ""
        candidate = self.config.resolve_asset(raw)
        if candidate.exists():
            return self._ensure_tokenizer_template(candidate)
        # 配置的路径不存在（典型场景：离线模板写死 /opt/ucm-accept/assets，而资源包
        # 实际导到了应用同级 assets/ 或 ~/ucm-assets）时，回落到资产包内置 tokenizer，
        # 否则会把一个死路径交给 EvalScope，perf/multiturn/agent 全部起不来。
        fallback = self._builtin_tokenizer()
        if fallback:
            self._emit(f"配置的 tokenizer 路径不存在（{candidate}），改用资产包内置：{fallback}",
                       level="warning")
            return self._ensure_tokenizer_template(Path(fallback))
        is_local = (
            raw.startswith(("/", "./", "../", ".\\", "..\\", "~"))
            or Path(raw).is_absolute()
        )
        if is_local:
            if getattr(self.engine, "mode", "live") != "mock":
                raise AssetError(
                    f"配置的 tokenizer 路径不存在：{candidate}。"
                    "请检查路径是否正确，或导入包含对应内置 tokenizer 的资产包。"
                )
            return str(candidate)
        return raw

    def _ensure_tokenizer_template(self, path: Path) -> str:
        """本地 tokenizer 缺 chat_template 时生成运行目录覆盖（不修改只读资产包）。"""
        try:
            return ensure_chat_template(
                path,
                self.run_dir,
                emit=lambda message: self._emit(message, level="info"),
            )
        except Exception as exc:  # noqa: BLE001 - 模板补全失败不阻断，由 EvalScope 报原始错误
            self._emit(f"tokenizer chat_template 检查/补充失败：{exc}", level="warning")
            return str(path)

    def _builtin_tokenizer(self) -> str:
        """按被测模型名在资产包 tokenizers/ 下找内置 tokenizer，找不到返回空串。"""
        model = str(self.config.get("endpoint.model", "") or "").strip()
        tail = model.split("/")[-1].lower()
        if not tail:
            return ""
        try:
            hub = assets_hub.find_assets_root(
                str(self.config.get("app.assets_dir", "") or "") or None
            )
        except Exception:  # noqa: BLE001 - 资产发现失败不阻断，回落原值
            return ""
        if hub is None:
            return ""
        for name in assets_hub.builtin_tokenizers(hub):
            lowered = name.lower()
            if lowered == tail or tail in lowered or lowered in tail:
                path = hub / "tokenizers" / name
                if path.is_dir():
                    return str(path)
        return ""

    def _append_log(self, message: str) -> None:
        try:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(message.rstrip() + "\n")
        except OSError:
            pass

    def _sync_progress(
        self,
        *,
        message: str | None = None,
        fraction: float | None = None,
        overall: float | None = None,
        step: str | None = None,
        item_key: str | None = None,
    ) -> None:
        """更新结构化进度状态（线程安全；不产生日志/事件）。"""
        now_iso = iso_now()
        with self._progress_lock:
            if message is not None:
                self._progress["message"] = message
            if fraction is not None:
                self._progress["fraction"] = fraction
            if overall is not None:
                self._progress["overall"] = overall
            if step is not None:
                self._progress["step"] = step
            key = self._current.key if self._current is not None else ""
            if item_key is not None:
                key = item_key
            self._progress["current_item"] = key
            self._progress["updated_at"] = now_iso
            self._progress["elapsed_s"] = round(time.monotonic() - self._run_started, 1)
            if key and key in self._progress_items:
                item_state = self._progress_items[key]
                if fraction is not None:
                    item_state["fraction"] = fraction
                if self._current is not None:
                    item_state["status"] = self._current.status.value
                    if message is not None and self._current.status == Status.RUNNING:
                        item_state["summary"] = message[:240]

    def _progress_only(self, step_text: str, fraction: float) -> None:
        """长任务子进程心跳：只更新进度（不写日志行，避免刷屏）。"""
        fraction = max(0.0, min(1.0, fraction))
        self._fraction = fraction
        overall = self._overall_base + self._overall_span * self._fraction
        key = self._current.key if self._current else ""
        self._sync_progress(message=step_text, fraction=fraction, overall=overall, step=step_text)
        emit(
            self.progress,
            key,
            step_text,
            fraction=fraction,
            overall=overall,
            level="progress",
            step=step_text,
        )

    def _emit(
        self,
        message: str,
        *,
        level: str = "info",
        fraction: float | None = None,
        step: str | None = None,
        update_label: bool = True,
    ) -> None:
        # 日志编码兜底：制表符转 ASCII，保留 UTF-8 符号避免 run.log 与 Web GUI 变成 '?'
        message = sanitize_log_line_utf8(message)
        if fraction is not None:
            self._fraction = max(0.0, min(1.0, fraction))
        if step is not None:
            if update_label:
                self._step_label = step
            step_label = step
        else:
            step_label = self._step_label
        overall = self._overall_base + self._overall_span * self._fraction
        item_key = self._current.key if self._current else ""
        self._sync_progress(
            message=message,
            fraction=self._fraction,
            overall=overall,
            step=step_label,
        )
        emit(
            self.progress,
            item_key,
            message,
            fraction=self._fraction,
            overall=overall,
            level=level,
            step=step_label,
        )
        self._append_log(f"[{item_key or 'run'}] {message}")

    def _begin_step(
        self,
        label: str,
        start: float,
        end: float,
        *,
        message: str | None = None,
    ) -> None:
        """进入一个子步骤：设置步骤文案与该步骤的进度区间 [start, end]（0~1 项内比例）。"""
        self._step_label = label
        self._step_start = max(0.0, min(1.0, float(start)))
        self._step_end = max(self._step_start, min(1.0, float(end)))
        self._last_progress_emit = 0.0
        self._last_progress_value = -1.0
        if label.upper().startswith("SLA"):
            self._sla_checks = 0
        self._emit(message or label, fraction=self._step_start, step=label)

    def _sla_line_progress(self, line: str) -> tuple[float, str] | None:
        """从 EvalScope SLA 自动调优日志行提取进度（该阶段 tqdm 按探针重置，不能直接用）。"""
        if "Starting SLA Auto-tune" in line or "SLA Range:" in line:
            return 0.02, line
        match = re.search(r"Testing (upper|lower) bound:\s*(\d+)", line)
        if match:
            return (0.10 if match.group(1) == "upper" else 0.16), line
        if "Binary search in [" in line:
            return 0.30, line
        if re.search(r"Binary search checking:\s*\d+", line):
            self._sla_checks += 1
            return min(0.95, 0.30 + 0.08 * self._sla_checks), line
        if "SLA Auto-tune finished" in line:
            return 0.98, line
        return None

    @staticmethod
    def _map_tqdm_fraction(desc: str, pct: float) -> float:
        """把 EvalScope 分阶段 tqdm 百分比映射到单步内进度，避免阶段切换时回跳。

        perf / 多轮单步通常先 ``Generating[requests]`` / ``Loading[conversations]``
        再到 ``Processing[...]``；直接拿后者的 0% 会覆盖前者的 100%。生成阶段占前
        20%，处理阶段占后 80%；``Evaluating[...]``（精度）独占 0~100%。
        """
        lowered = (desc or "").lower()
        if "evaluating" in lowered:
            return pct
        if "generating" in lowered or "loading" in lowered:
            return pct * 0.2
        if "processing" in lowered:
            return 0.2 + pct * 0.8
        return pct

    # AgentX 先重建 Weka 数据集，再由 AIPerf 依次输出 Warmup / Profiling /
    # Processing Records 等进度条；每个阶段各自从 0% 开始。按阶段状态机映射到
    # 单步内区间，避免阶段切换回跳，也避免 Profiling 到 100% 时界面误显示整项
    # 已完成（后面还有记录汇总）；Warmup 结束时的 Processing Records 0/N 只算
    # 预热收尾，不占用最终汇总的 94%–99% 区间。
    _AGENT_REBUILD_END = 0.15
    _WEKA_COUNT_RE = re.compile(
        r"WekaTraceLoader: reconstructed\s+(\d+)/(\d+)\s+\("
    )
    _WEKA_SPAWN_RE = re.compile(
        r"WekaTraceLoader: spawning\s+(\d+)\s+worker process\(es\) for "
        r"parallel reconstruction of\s+(\d+)\s+trace\(s\)"
    )
    _WEKA_PARSING_RE = re.compile(r"WekaTraceLoader: parsing\s+(\d+)\s+trace file\(s\)")
    _WEKA_ASSEMBLE_RE = re.compile(
        r"WekaTraceLoader: workers finished .*assembling Conversation objects"
    )
    _WEKA_READY_RE = re.compile(
        r"WekaTraceLoader: reconstructed\s+\d+\s+conversation\(s\)"
    )

    def _agent_line_progress(self, line: str) -> tuple[float, str] | None:
        """从 AgentX 数据集重建日志提取进度，映射到项内 0~15% 区间。"""
        if self._agent_stage not in {"", "rebuild"}:
            return None
        result: tuple[float, str] | None = None
        match = self._WEKA_COUNT_RE.search(line)
        if match:
            done, total = int(match.group(1)), max(1, int(match.group(2)))
            pct = max(0.0, min(1.0, done / total))
            result = (
                self._AGENT_REBUILD_END * pct,
                f"重建数据集 {done}/{total}（{pct * 100:.0f}%）",
            )
        else:
            match = self._WEKA_SPAWN_RE.search(line)
            if match:
                workers, total = int(match.group(1)), int(match.group(2))
                result = (
                    0.0,
                    f"重建数据集 0/{total}（启动 {workers} 个 worker）",
                )
            elif (match := self._WEKA_PARSING_RE.search(line)) is not None:
                result = 0.0, f"读取 traces（{match.group(1)} 个文件）"
            elif self._WEKA_ASSEMBLE_RE.search(line):
                result = self._AGENT_REBUILD_END * 0.98, "重建数据集 · 汇总会话"
            elif self._WEKA_READY_RE.search(line):
                result = self._AGENT_REBUILD_END, "数据集重建完成"
        if result is not None:
            self._agent_stage = "rebuild"
        return result

    def _reset_agent_progress(self) -> None:
        """开始新的 AgentX 项时重置阶段状态机。"""
        self._agent_stage = ""
        self._agent_profiling_pct = 0.0
        self._agent_phase_desc = ""

    def _map_agent_progress(self, desc: str, pct: float) -> tuple[float, str] | None:
        """按 AIPerf 阶段顺序映射 AgentX 项内进度与中文步骤名。

        AIPerf 在每个 phase 结束时也会输出一条 ``Processing Records`` 进度条
        （Warmup 结束时同样会出现 0/N 起始），不能一看到它就映射到最终 94%–99%；
        只有压测采样接近/完成后出现的 Processing Records 才属于最终汇总阶段。
        返回 None 表示该行属于已过期的旧阶段进度条，应忽略。
        """
        lowered = (desc or "").strip().lower()
        if lowered.startswith("warmup grace period"):
            if self._agent_stage in {"profiling", "grace", "records"}:
                return None
            self._agent_stage = "warmup"
            return 0.18 + 0.02 * pct, "预热收尾"
        if lowered.startswith("warmup"):
            if self._agent_stage in {"profiling", "grace", "records"}:
                return None
            self._agent_stage = "warmup"
            return 0.15 + 0.03 * pct, "预热"
        if lowered.startswith("profiling grace period"):
            if self._agent_stage == "records" or self._agent_profiling_pct < 0.5:
                return None
            self._agent_stage = "grace"
            return 0.90 + 0.04 * pct, "压测收尾"
        if lowered.startswith("profiling"):
            if self._agent_stage in {"grace", "records"}:
                return None
            self._agent_stage = "profiling"
            self._agent_profiling_pct = max(self._agent_profiling_pct, pct)
            return 0.20 + 0.70 * pct, "压测采样"
        if lowered.startswith("processing records"):
            profiling_done = (
                self._agent_profiling_pct >= 0.5
                or self._agent_stage in {"grace", "records"}
            )
            if self._agent_stage in {"profiling", "grace", "records"} and profiling_done:
                self._agent_stage = "records"
                return 0.94 + 0.05 * pct, "汇总记录"
            if self._agent_stage == "profiling":
                # Warmup 阶段的 Processing Records 心跳晚到：忽略，避免抢占最终阶段区间
                return None
            self._agent_stage = "warmup"
            return 0.18 + 0.02 * pct, "预热收尾"
        return pct, desc

    def _log_fn(self):
        def log(message: str) -> None:
            clean = sanitize_log_line_utf8(str(message).rstrip()) if message else ""
            if not clean:
                return
            current_key = self._current.key if self._current is not None else ""
            # SLA 自动调优：按结构化日志（Testing / Binary search）推进，忽略内部 Processing 条
            if current_key == "sla":
                sla_progress = self._sla_line_progress(clean)
                if sla_progress is not None:
                    pct, text = sla_progress
                    self._fraction = max(
                        self._step_start,
                        min(self._step_end, self._step_start + (self._step_end - self._step_start) * pct),
                    )
                    self._emit(clean, step=f"{self._step_label} · {text}" if self._step_label else text)
                    return
                if parse_tqdm_progress(clean) is not None:
                    return
            # AgentX 数据集重建：WekaTraceLoader 的 reconstructed X/Y 日志
            if current_key == "agent":
                rebuild = self._agent_line_progress(clean)
                if rebuild is not None:
                    mapped, detail = rebuild
                    fraction = max(self._fraction, mapped)
                    step_text = (
                        f"{self._step_label} · {detail}"
                        if self._step_label and detail not in self._step_label
                        else (detail or self._step_label)
                    )
                    self._last_progress_emit = time.monotonic()
                    self._last_progress_value = fraction
                    self._emit(clean, fraction=fraction, step=step_text, update_label=False)
                    return
            # EvalScope / AIPerf 的 tqdm 心跳行：更新进度，不逐条刷日志
            progress = parse_tqdm_progress(clean)
            if progress is not None:
                pct, desc, n, total = progress
                phase_changed = False
                if current_key == "agent":
                    mapped_result = self._map_agent_progress(desc, pct)
                    if mapped_result is None:
                        return
                    mapped, phase_desc = mapped_result
                    phase_changed = phase_desc != self._agent_phase_desc
                    self._agent_phase_desc = phase_desc
                    fraction = self._step_start + (self._step_end - self._step_start) * mapped
                    # AgentX 多阶段可能各自重置进度条，保持单调
                    fraction = max(fraction, self._fraction)
                else:
                    mapped = self._map_tqdm_fraction(desc, pct)
                    fraction = self._step_start + (self._step_end - self._step_start) * mapped
                    # 同一步骤内 EvalScope 可能先后开启多个 tqdm（加载 → 评测 → 汇总），
                    # 保持单步内进度单调递增，避免百分比回跳
                    fraction = max(fraction, self._fraction)
                    phase_desc = desc
                fraction = max(0.0, min(1.0, fraction))
                if n is not None and total:
                    detail = (
                        f"{phase_desc} {n:.0f}/{total:.0f}"
                        if phase_desc
                        else f"{n:.0f}/{total:.0f}"
                    )
                elif phase_desc:
                    detail = f"{phase_desc} {pct * 100:.0f}%"
                else:
                    detail = f"{pct * 100:.0f}%"
                step_text = self._step_label or detail
                if detail and self._step_label and detail not in self._step_label:
                    step_text = f"{self._step_label} · {detail}"
                now = time.monotonic()
                if (
                    phase_changed
                    or pct >= 1.0
                    or now - self._last_progress_emit >= 1.0
                    or abs(fraction - self._last_progress_value) >= 0.005
                ):
                    self._last_progress_emit = now
                    self._last_progress_value = fraction
                    self._progress_only(step_text, fraction)
                return
            if self._current is not None:
                self._current.logs.append(clean)
                if len(self._current.logs) > 400:
                    del self._current.logs[:100]
            self._emit(clean, level="command" if clean.startswith("[EvalScope]") else "info")

        return log

    def progress_snapshot(self) -> dict[str, Any]:
        """返回当前结构化进度快照（GUI /api/state、/api/progress 使用）。"""
        with self._progress_lock:
            snapshot = dict(self._progress)
            snapshot["items"] = [dict(self._progress_items[key]) for key in ITEM_KEYS]
            snapshot["selected"] = list(self._selected_keys)
            snapshot["running"] = bool(self._busy)
            if self._busy:
                snapshot["elapsed_s"] = round(time.monotonic() - self._run_started, 1)
            return snapshot

    def sync_progress_from_report(self) -> None:
        """进程重启后从已加载的报告恢复进度面板（逐项状态/结论，避免显示空待执行）。"""
        report = self.report
        selected = report.selected_keys()
        with self._progress_lock:
            self._selected_keys = list(selected)
            self._progress.update(
                {
                    "run_id": report.run_id,
                    "running": False,
                    "selected": list(selected),
                    "current_item": "",
                    "current_index": 0,
                    "total_items": len(selected),
                    "step": "任务结束",
                    "message": "",
                    "fraction": 1.0 if report.conclusion != "未完成" else 0.0,
                    "overall": 1.0 if report.conclusion != "未完成" else 0.0,
                    "started_at": report.started_at,
                    "updated_at": report.finished_at or report.started_at,
                    "elapsed_s": 0.0,
                }
            )
            for key in ITEM_KEYS:
                item = report.items.get(key)
                state = self._progress_items[key]
                if item is not None:
                    state.update(
                        {
                            "selected": key in selected,
                            "status": item.status.value,
                            "summary": item.summary or item.error or "",
                            "fraction": 1.0,
                            "duration_s": item.duration_s,
                        }
                    )
                else:
                    chosen = key in selected
                    state.update(
                        {
                            "selected": chosen,
                            "status": Status.PENDING.value if chosen else Status.SKIPPED.value,
                            "summary": "" if chosen else "未纳入本次范围",
                            "fraction": 0.0,
                            "duration_s": None,
                        }
                    )

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise CancelledError("用户已取消")

    def cancel(self) -> None:
        self.cancel_event.set()
        self._append_log("收到取消请求")

    def _start_progress(self, selected: list[str]) -> None:
        self._selected_keys = list(selected)
        self._run_started = time.monotonic()
        with self._progress_lock:
            self._progress.update(
                {
                    "run_id": self.run_id,
                    "running": True,
                    "selected": list(selected),
                    "current_item": "",
                    "current_index": 0,
                    "total_items": len(selected),
                    "step": "准备开始",
                    "message": "",
                    "fraction": 0.0,
                    "overall": 0.0,
                    "started_at": iso_now(),
                    "updated_at": iso_now(),
                    "elapsed_s": 0.0,
                }
            )
            for key in ITEM_KEYS:
                state = self._progress_items[key]
                chosen = key in selected
                state.update(
                    {
                        "selected": chosen,
                        "status": Status.PENDING.value if chosen else Status.SKIPPED.value,
                        "summary": "" if chosen else "未纳入本次范围",
                        "fraction": 0.0,
                        "duration_s": None,
                    }
                )

    def _finish_progress(self) -> None:
        with self._progress_lock:
            self._progress.update(
                {
                    "running": False,
                    "overall": 1.0,
                    "fraction": 1.0,
                    "step": "任务结束",
                    "current_item": "",
                    "updated_at": iso_now(),
                    "elapsed_s": round(time.monotonic() - self._run_started, 1),
                }
            )

    # ------------------------------------------------------------ public runs
    def run_item(self, key: str, *, scenario: str | None = None) -> ItemResult:
        if key not in ITEM_BY_KEY:
            raise UCMAcceptError(f"未知测试项：{key}")
        if not self._lock.acquire(blocking=False):
            raise UCMAcceptError("已有验收任务正在执行，请等待完成")
        try:
            self._busy = True
            self.cancel_event.clear()
            self._overall_base = 0.0
            self._overall_span = 1.0
            self._start_progress([key])
            return self._execute_one(key, scenario=scenario)
        finally:
            # 任务结束（含失败/取消）：总体进度强制收口到 100%，避免停在中间值
            self._overall_base, self._overall_span = 1.0, 0.0
            self._finish_progress()
            try:
                emit(self.progress, "", "任务结束",
                     fraction=1.0, overall=1.0, level="info", step="任务结束")
            except Exception:  # noqa: BLE001 - 收尾通知失败不影响结果落盘
                pass
            self._busy = False
            self._lock.release()

    def run_all(self, keys: list[str] | None = None) -> AcceptanceReport:
        if not self._lock.acquire(blocking=False):
            raise UCMAcceptError("已有验收任务正在执行，请等待完成")
        try:
            self._busy = True
            self.cancel_event.clear()
            selected = [key for key in (self.config.run_items() if keys is None else keys) if key in ITEM_BY_KEY]
            selected = [key for key in ITEM_KEYS if key in selected]
            if not selected:
                raise UCMAcceptError("未选择任何测试项，无法执行")
            self.report.selected = selected
            self._start_progress(selected)
            # 显式指定范围时清理上次执行遗留、不在本次范围内的结果，避免旧数据混入
            if keys is not None:
                for key in list(self.report.items):
                    if key not in selected:
                        del self.report.items[key]
            total = len(selected)
            for index, key in enumerate(selected):
                self._check_cancel()
                self._overall_base = index / total
                self._overall_span = 1 / total
                self._execute_one(key)
                if self.cancel_event.is_set():
                    break
            self._overall_base = 0.0
            self._overall_span = 1.0
            self.report.finalize()
            self.write_outputs()
            return self.report
        finally:
            # 任务结束（含失败/取消）：总体进度强制收口到 100%，避免停在中间值
            self._overall_base, self._overall_span = 1.0, 0.0
            self._finish_progress()
            try:
                emit(self.progress, "", "任务结束",
                     fraction=1.0, overall=1.0, level="info", step="任务结束")
            except Exception:  # noqa: BLE001 - 收尾通知失败不影响结果落盘
                pass
            self._busy = False
            self._lock.release()

    def current_report(self) -> AcceptanceReport:
        self.report.finalize(update_finished_at=False)
        return self.report

    # ---------------------------------------------------------------- execute
    def _execute_one(self, key: str, *, scenario: str | None = None) -> ItemResult:
        meta = ITEM_BY_KEY[key]
        item = ItemResult(key=key, name=meta.name, status=Status.RUNNING, started_at=iso_now())
        self.report.items[key] = item
        self._current = item
        self._fraction = 0.0
        self._step_label = f"开始 {meta.name}"
        self._step_start, self._step_end = 0.0, 1.0
        self._last_progress_emit = 0.0
        self._last_progress_value = -1.0
        started = time.monotonic()
        with self._progress_lock:
            index = (
                self._selected_keys.index(key) + 1
                if key in self._selected_keys
                else 1
            )
            self._progress.update(
                {
                    "current_item": key,
                    "current_index": index,
                    "step": self._step_label,
                    "updated_at": iso_now(),
                }
            )
            self._progress_items[key].update(
                {
                    "selected": True,
                    "status": Status.RUNNING.value,
                    "summary": "",
                    "fraction": 0.0,
                    "duration_s": None,
                }
            )
        self._emit(f"开始 {meta.name}", level="start")
        self._append_log(f"===== {meta.name} 开始 =====")
        handler = getattr(self, f"_run_{key}")
        try:
            handler(item, scenario=scenario)
            if item.status == Status.RUNNING:
                item.status = Status.PASSED
        except CancelledError:
            item.status = Status.SKIPPED
            item.summary = "用户取消，未完成该项验收"
            item.error = "canceled"
            self._emit(item.summary, level="warning")
        except Exception as exc:  # noqa: BLE001 - 交付工具必须把异常转为可读结果
            item.status = Status.FAILED
            item.error = str(exc)
            item.summary = str(exc).splitlines()[0][:240] or "执行失败"
            trace_path = self.run_dir / "logs" / f"{key}.traceback.txt"
            ensure_dir(trace_path.parent)
            trace_path.write_text(traceback.format_exc(), encoding="utf-8")
            self._emit(f"{meta.name} 执行失败：{item.summary}", level="error")
            item.artifacts["异常堆栈"] = relative_artifact(trace_path, self.run_dir)
        finally:
            item.duration_s = round(time.monotonic() - started, 2)
            item.finished_at = iso_now()
            if len(item.logs) > 200:
                item.logs = item.logs[-200:]
            with self._progress_lock:
                self._progress_items[key].update(
                    {
                        "status": item.status.value,
                        "summary": item.summary or item.error or "",
                        "fraction": 1.0,
                        "duration_s": item.duration_s,
                    }
                )
                self._progress.update(
                    {
                        "message": item.summary or item.error or "",
                        "fraction": 1.0,
                        "overall": self._overall_base + self._overall_span,
                        "updated_at": iso_now(),
                        "elapsed_s": round(time.monotonic() - self._run_started, 1),
                    }
                )
            write_json_atomic(self.item_dir / f"{key}.json", item.to_dict())
            self.report.finalize()
            self.write_outputs()
            self._append_log(
                f"===== {meta.name} 结束：{item.status.value}，耗时 {human_duration(item.duration_s)} ====="
            )
            self._current = None
        return item

    # ------------------------------------------------------------------- perf
    def _perf_params(self, *, parallel: list[int] | None = None, number: int | None = None) -> PerfParams:
        context = int(self.config.get("defaults.context_length", 65536))
        min_prompt = int(self.config.get("perf.min_prompt_length", context))
        max_prompt = int(self.config.get("perf.max_prompt_length", context))
        hit_rate = float(self.config.get("defaults.hit_rate", 0.0) or 0.0)
        prefix_length = int(round(max_prompt * max(0.0, min(1.0, hit_rate)))) if hit_rate > 0 else 0
        return PerfParams(
            prefix_count=int(self.config.get("perf.prefix_count", 32)),
            parallel=list(parallel or self.config.get("perf.parallel", [8])),
            number=int(number or self.config.get("perf.number", 200)),
            min_prompt_length=min_prompt,
            max_prompt_length=max_prompt,
            min_tokens=int(self.config.get("perf.min_tokens", 256)),
            max_tokens=int(self.config.get("perf.max_tokens", 256)),
            prefix_length=prefix_length,
            tokenizer_path=self._tokenizer(),
            warmup_num=int(self.config.get("perf.warmup_num", 0)),
            request_timeout_s=int(self.config.get("perf.request_timeout_s", 21600)),
            dataset=str(self.config.get("perf.dataset", "random")),
            extra_args=[str(arg) for arg in (self.config.get("perf.extra_args", []) or [])],
            context_length=context,
        )

    def _run_perf(self, item: ItemResult, *, scenario: str | None = None) -> None:
        # 支持多组压测数据（perf.groups：每组独立并发/请求数/输入/输出/命中率/前缀种数），
        # 逐组执行 EvalScope perf 并聚合为一张性能曲线；未配置时回退为全局单组。
        groups = self.config.get("perf.groups", []) or []
        if not groups:
            groups = [
                {
                    "parallel": self.config.get("perf.parallel", [8]),
                    "number": self.config.get("perf.number", 64),
                    "input": self.config.get("perf.max_prompt_length", 65536),
                    "output": self.config.get("perf.max_tokens", 512),
                    "prefix_ratio": self.config.get("defaults.hit_rate", 0.9),
                    "prefix_count": self.config.get("perf.prefix_count", 32),
                }
            ]
        output_dir = ensure_dir(self.raw_root / "perf")
        log = self._log_fn()
        context = int(self.config.get("defaults.context_length", 65536))
        detail = PerfDetail(
            context_length=context,
            config={
                "口径": "多组压测（每组独立执行 EvalScope perf，逐组聚合）",
                "groups": len(groups),
            },
        )
        total_points = 0
        for group in groups:
            try:
                parallel = [int(v) for v in (group.get("parallel") or [8])]
            except (TypeError, ValueError):
                raise UCMAcceptError(
                    f"并发配置非法：{group.get('parallel')!r}"
                ) from None
            total_points += len(parallel)
        # 低内存提示：高并发压测 + 本机子进程/缓存同样吃内存，Windows 上尤其明显
        _avail = available_memory_bytes()
        try:
            _max_conc = max(
                [int(v) for g in groups for v in (g.get("parallel") or [8])] or [0]
            )
        except (TypeError, ValueError):
            _max_conc = 0
        if _avail is not None and _avail / 2**30 < 8 and _max_conc >= 32:
            self._emit(
                f"可用内存仅 {memory_gb_text(_avail)}，高并发（{_max_conc}）压测可能内存不足；"
                "建议降低并发梯度或先释放内存后再运行",
                level="warning",
            )
        done_points = 0
        perf_commands: list[dict[str, str]] = []
        for index, group in enumerate(groups):
            try:
                parallel = [int(v) for v in (group.get("parallel") or [8])]
            except (TypeError, ValueError):
                raise UCMAcceptError(
                    f"并发配置非法：{group.get('parallel')!r}"
                ) from None
            number = max(1, int(group.get("number", 64)))
            inp = int(group.get("input", 65536))
            out = int(group.get("output", 512))
            ratio = float(group.get("prefix_ratio", 0.9) or 0)
            prefix_length = round(inp * max(0.0, min(1.0, ratio))) if ratio > 0 else 0
            prefix_count = int(group.get("prefix_count", 32))
            inp_tag = f"{inp // 1024}K" if inp >= 1024 and inp % 1024 == 0 else str(inp)
            group_label = f"组{index + 1} · {inp_tag}→{out}"
            # 每个并发点独立执行 + 独立子目录：evalscope 多梯度共用 outputs 目录时
            # 会触发 benchmark_data.db FileExistsError
            for conc in parallel:
                self._check_cancel()
                params = self._perf_params(parallel=[conc], number=number)
                params.min_prompt_length = params.max_prompt_length = inp
                params.min_tokens = params.max_tokens = out
                params.prefix_length = prefix_length
                params.prefix_count = prefix_count
                self._begin_step(
                    f"第 {index + 1}/{len(groups)} 组 · 并发 {conc}（{done_points + 1}/{total_points}）",
                    done_points / total_points,
                    (done_points + 1) / total_points,
                    message=(
                        f"第 {index + 1} 组：并发 {conc}，请求 {number}，输入 {inp}，输出 {out}，"
                        f"命中率 {percent(ratio)}（前缀 {prefix_length} tokens）"
                    ),
                )
                conc_dir = ensure_dir(output_dir / f"group{index + 1}" / f"c{conc}")
                cache_before = self._capture_cache_snapshot()
                sub = self.engine.run_perf(
                    self._endpoint(), params,
                    conc_dir,
                    log, self.cancel_event,
                )
                point_cache = self._finish_cache_metrics(
                    cache_before,
                    f"perf:g{index + 1}:c{conc}",
                    mock_hbm=0.58 + min(0.25, ratio * 0.2),
                    mock_ext=0.25 + min(0.2, ratio * 0.15),
                )
                for pt in sub.points:
                    pt.group_index = index + 1
                    pt.group_label = group_label
                    pt.input_length = inp
                    pt.prefix_ratio = ratio
                    pt.cache_metrics = point_cache
                if point_cache and point_cache.get("available"):
                    self._emit(
                        f"第 {index + 1} 组 · 并发 {conc} 缓存统计{self._format_cache_brief(point_cache)}",
                        level="info",
                    )
                done_points += 1
                detail.points.extend(sub.points)
                detail.config.setdefault("source", sub.config.get("source", "evalscope"))
                detail.config[f"group{index + 1}_c{conc}"] = sub.config
                cmd_file = conc_dir / "command.txt"
                if cmd_file.exists():
                    try:
                        cmd_text = cmd_file.read_text(encoding="utf-8").strip()
                    except OSError:
                        cmd_text = ""
                    if cmd_text:
                        perf_commands.append(
                            {"label": f"{group_label} · 并发 {conc}", "command": cmd_text}
                        )
        if perf_commands:
            detail.config["commands"] = perf_commands
        agg_perf_cache = aggregate_cache_metrics([pt.cache_metrics for pt in detail.points])
        if agg_perf_cache:
            detail.config["cache_metrics"] = agg_perf_cache
        detail_dict = detail.to_dict()
        if agg_perf_cache:
            detail_dict["cache_metrics"] = agg_perf_cache
        write_json_atomic(output_dir / "ucm_perf.json", detail_dict)
        self._set_detail(item, detail_dict)
        for group_index in range(len(groups)):
            for conc_dir in sorted((output_dir / f"group{group_index + 1}").glob("c*")):
                self._attach_command(item, conc_dir,
                                     key=f"command_group{group_index + 1}_{conc_dir.name}")
        # 顶层 command 取第一个并发点（兼容报告字段）
        first_point = next(iter(sorted((output_dir / "group1").glob("c*"))), None)
        if first_point is not None:
            self._attach_command(item, first_point)
        item.artifacts["原始输出目录"] = relative_artifact(output_dir, self.run_dir)
        summary_file = output_dir / "ucm_perf.json"
        if summary_file.exists():
            item.artifacts["归一化指标"] = relative_artifact(summary_file, self.run_dir)
        self._collect_native_artifacts(item, output_dir)
        threshold = float(self.config.get("perf.success_threshold", 0.95))
        rates = [point.success_rate for point in detail.points]
        primary = detail.primary
        if not detail.points:
            item.status = Status.FAILED
            item.summary = "未获得任何性能指标"
            return
        if min(rates) <= 0:
            item.status = Status.FAILED
            item.summary = "压测请求全部失败，请检查服务状态与模型名称"
        elif min(rates) < threshold:
            item.status = Status.WARNING
            item.summary = f"压测成功率 {percent(min(rates))}，低于阈值 {percent(threshold)}"
        else:
            item.status = Status.PASSED
            item.summary = (
                f"{primary.concurrency} 并发：吞吐 {primary.throughput_tok_s:.0f} tok/s，"
                f"TTFT avg {primary.ttft_avg_ms / 1000:.2f}s / P99 {primary.ttft_p99_ms / 1000:.2f}s，"
                f"TPOT avg {primary.tpot_avg_ms:.1f}ms / P99 {primary.tpot_p99_ms:.1f}ms，"
                f"成功率 {percent(min(rates))}"
            )
        if len(detail.points) > 1:
            item.summary += f"；已完成 {len(detail.points)} 个并发梯度"
        self._emit(item.summary, level="success" if item.status == Status.PASSED else "warning", fraction=1.0)

    # -------------------------------------------------------------- multiturn
    def _run_multiturn(self, item: ItemResult, *, scenario: str | list[str] | None = None) -> None:
        """执行多轮对话测试；scenario 可为单键或多键列表（多场景顺序执行后聚合）。"""
        keys = [scenario] if isinstance(scenario, str) else list(scenario or [])
        if not keys:
            raw_selected = self.config.get("multiturn.scenarios_selected", None)
            if raw_selected is not None and isinstance(raw_selected, list):
                keys = [str(k) for k in raw_selected]
                if not keys:
                    raise UCMAcceptError("未选择任何多轮对话场景，请至少勾选一个场景")
        if not keys:
            keys = [str(self.config.get("multiturn.scenario", "dialogue"))]
        presets = self.config.get("multiturn.scenarios", {}) or {}
        unknown = [key for key in keys if key not in presets]
        if unknown:
            raise UCMAcceptError(f"未知多轮对话预设：{'、'.join(unknown)}")
        if len(keys) > 1:
            scenario_results = []
            total_conversations = 0
            total_turns = 0
            total_success = 0
            worst_completion = 1.0
            cache_hits = []
            weighted_latency_sum = 0.0
            weighted_latency_count = 0
            commands: list[dict[str, str]] = []
            worst_status = Status.PASSED
            # 保留外层 overall 区间，按场景数切分：多场景整体进度连续递增，不再回跳
            outer_base, outer_span = self._overall_base, self._overall_span
            for index, key in enumerate(keys):
                self._check_cancel()
                self._overall_base = outer_base + outer_span * index / len(keys)
                self._overall_span = outer_span / len(keys)
                self._fraction = 0.0
                sub_item = ItemResult(key=item.key, name=item.name, status=Status.RUNNING, started_at=iso_now())
                self._run_single_multiturn(sub_item, key, presets[key])
                label = str(presets[key].get("label", key))
                scenario_results.append({
                    "key": key,
                    "label": label,
                    "status": sub_item.status.value,
                    "summary": sub_item.summary,
                    "detail": sub_item.detail,
                })
                sub_convs = sub_item.detail.get("load_total_conversations", 0)
                total_conversations += sub_convs
                total_turns += sub_item.detail.get("total_turns", 0)
                total_success += sub_item.detail.get("load_success_conversations", 0)
                sub_lat = float(sub_item.detail.get("avg_latency_ms") or 0.0)
                if sub_lat > 0 and sub_convs > 0:
                    weighted_latency_sum += sub_lat * sub_convs
                    weighted_latency_count += sub_convs
                completion = sub_item.detail.get("completion_rate", 0.0) or 0.0
                worst_completion = min(worst_completion, completion)
                if sub_item.detail.get("cache_hit_rate") is not None:
                    cache_hits.append(sub_item.detail["cache_hit_rate"])
                if sub_item.detail.get("command"):
                    commands.append({"label": label, "command": str(sub_item.detail["command"])})
                if sub_item.status == Status.FAILED:
                    worst_status = Status.FAILED
                elif sub_item.status == Status.WARNING and worst_status != Status.FAILED:
                    worst_status = Status.WARNING
                for art_label, art_path in sub_item.artifacts.items():
                    item.artifacts[f"{label} · {art_label}"] = art_path
            labels = "、".join(str(presets[k].get("label", k)) for k in keys)
            avg_latency_ms = round(weighted_latency_sum / weighted_latency_count, 1) if weighted_latency_count else 0.0
            mt_threshold = float(self.config.get("multiturn.success_threshold", 0.99))
            agg_mt_cache = aggregate_cache_metrics(
                [(s.get("detail") or {}).get("cache_metrics") for s in scenario_results]
            )
            item.detail = {
                "scenario": ",".join(keys),
                "label": labels,
                "parallel": int(self.config.get("multiturn.parallel", 4)),
                "scenarios": scenario_results,
                "scenario_keys": keys,
                "load_total_conversations": total_conversations,
                "total_turns": total_turns,
                "load_success_conversations": total_success,
                "avg_latency_ms": avg_latency_ms,
                "completion_rate": total_success / total_conversations if total_conversations else 0.0,
                "cache_hit_rate": (sum(cache_hits) / len(cache_hits)) if cache_hits else None,
                "cache_metrics": agg_mt_cache,
                "commands": commands,
                "note": "多场景顺序执行并聚合统计；各场景明细与可复现命令见下表。",
            }
            completion = item.detail["completion_rate"]
            if worst_status == Status.FAILED or completion <= 0:
                item.status = Status.FAILED
                failed_labels = "、".join(
                    s["label"] for s in scenario_results if s["status"] == Status.FAILED.value
                )
                item.summary = f"多轮场景执行失败：{failed_labels or labels}"
            elif completion < mt_threshold or worst_status == Status.WARNING:
                item.status = Status.WARNING
                item.summary = f"多场景（{labels}）完成率 {percent(completion)}"
            else:
                item.status = Status.PASSED
                item.summary = (
                    f"多场景（{labels}）：{total_conversations} 组会话、{total_turns} 轮，"
                    f"完成率 {percent(completion)}"
                )
                if cache_hits:
                    item.summary += f"，缓存命中 {percent(sum(cache_hits) / len(cache_hits))}"
            mt_root = ensure_dir(self.raw_root / "multiturn")
            item.artifacts["原始输出目录"] = relative_artifact(mt_root, self.run_dir)
            self._collect_native_artifacts(item, mt_root)
            self._overall_base, self._overall_span = outer_base, outer_span
            write_json_atomic(self.item_dir / "multiturn.json", item.to_dict())
            self._emit(item.summary, level="success" if item.status == Status.PASSED else "warning", fraction=1.0)
            return
        key = keys[0]
        preset = presets[key]
        self._run_single_multiturn(item, key, preset)

    def _run_single_multiturn(self, item: ItemResult, key: str, preset: dict[str, Any]) -> None:
        dataset_name = str(preset.get("dataset", "") or "")
        dataset_path = self.config.resolve_asset(preset.get("dataset_path", "")) if preset.get("dataset_path") else None
        if preset.get("dataset_path") and not dataset_path.exists():
            raise AssetError(
                f"场景 {key} 的预构建数据缺失：{dataset_path}。请使用包含 "
                "datasets/multiturn/ 预构建产物的新资产包（构建机执行 "
                "scripts/build_multiturn_assets.py 生成）。"
            )
        # ShareGPT 内置场景自动解析资产包内离线 JSONL（common_zh_70k / common_en_70k），
        # 避免 EvalScope 忽略 swift--sharegpt 快照重新联网下载 480MB+ 并在内网失败。
        if dataset_path is None and dataset_name:
            try:
                hub = assets_hub.find_assets_root(
                    str(self.config.get("app.assets_dir", "") or "") or None
                )
            except Exception:  # noqa: BLE001
                hub = None
            if hub is not None:
                offline_sharegpt = assets_hub.find_sharegpt_file(hub, dataset_name)
                if offline_sharegpt is not None:
                    dataset_path = offline_sharegpt
                    self._emit(
                        f"已命中离线多轮数据集：{offline_sharegpt.name}（零网络加载）",
                        level="info",
                    )
        extra_args = [str(arg) for arg in (self.config.get("multiturn.extra_args", []) or [])]
        # 用户显式修改了会话组数（或应用快速冒烟预设）时优先服从用户设置，
        # 避免 swe_smith 预设的 256 覆盖用户的冒烟/小规模参数
        user_override_conv = bool(self.config.get("multiturn.conversations_override", False))
        cfg_conversations = int(self.config.get("multiturn.conversations", 12))
        if user_override_conv:
            conversations = cfg_conversations
        else:
            conversations = int(preset.get("conversations") or cfg_conversations)
        params = MultiturnParams(
            scenario_key=key,
            scenario_label=str(preset.get("label", key)),
            dataset_name=dataset_name,
            dataset_path=dataset_path,
            tokenizer_path=self._tokenizer(),
            parallel=int(self.config.get("multiturn.parallel", 4)),
            conversations=conversations,
            min_turns=self.config.get("multiturn.min_turns") or None,
            max_turns=self.config.get("multiturn.max_turns") or None,
            min_tokens=int(self.config.get("multiturn.min_tokens", 128)),
            max_tokens=int(self.config.get("multiturn.max_tokens", 512)),
            request_timeout_s=int(self.config.get("multiturn.request_timeout_s", 3600)),
            extra_args=extra_args,
        )
        output_dir = ensure_dir(self.raw_root / "multiturn" / key)
        self._begin_step(
            f"多轮场景「{params.scenario_label}」",
            0.0,
            1.0,
            message=(
                f"多轮场景「{params.scenario_label}」：{params.conversations} 组会话、"
                f"{params.parallel} 并发"
            ),
        )
        cache_before = self._capture_cache_snapshot()
        detail = self.engine.run_multiturn(self._endpoint(), params, output_dir, self._log_fn(), self.cancel_event)
        detail.cache_metrics = self._finish_cache_metrics(
            cache_before, f"multiturn:{key}", mock_hbm=0.55, mock_ext=0.31
        )
        if detail.cache_metrics and detail.cache_metrics.get("available"):
            self._emit(
                f"多轮场景「{params.scenario_label}」缓存统计{self._format_cache_brief(detail.cache_metrics)}",
                level="info",
            )
        self._set_detail(item, detail.to_dict())
        self._attach_command(item, output_dir)
        item.artifacts["原始输出目录"] = relative_artifact(output_dir, self.run_dir)
        summary_file = output_dir / "ucm_multiturn.json"
        if summary_file.exists():
            item.artifacts["归一化结果"] = relative_artifact(summary_file, self.run_dir)
        self._collect_native_artifacts(item, output_dir)
        completion = detail.completion_rate
        mt_threshold = float(self.config.get("multiturn.success_threshold", 0.99))
        if completion <= 0:
            item.status = Status.FAILED
            item.summary = "多轮会话全部失败"
        elif completion < mt_threshold:
            item.status = Status.WARNING
            item.summary = f"多轮会话完成率 {percent(completion)}（低于阈值 {percent(mt_threshold)}）"
        else:
            item.status = Status.PASSED
            item.summary = (
                f"{params.scenario_label}场景：{detail.load_total_conversations} 组会话、"
                f"{detail.total_turns} 轮，完成率 {percent(completion)}，"
                f"平均延迟 {detail.avg_latency_ms / 1000:.2f}s"
            )
            if detail.cache_hit_rate is not None:
                item.summary += f"，缓存命中 {percent(detail.cache_hit_rate)}"
        self._emit(item.summary, level="success" if item.status == Status.PASSED else "warning", fraction=1.0)

    # -------------------------------------------------------------------- SLA
    def _run_sla(self, item: ItemResult, *, scenario: str | None = None) -> None:
        thresholds = {
            key: float(value)
            for key, value in {
                "avg_ttft_s": self.config.get("sla.thresholds.avg_ttft_s"),
                "avg_tpot_ms": self.config.get("sla.thresholds.avg_tpot_ms"),
                "p99_ttft_s": self.config.get("sla.thresholds.p99_ttft_s"),
                "p99_tpot_ms": self.config.get("sla.thresholds.p99_tpot_ms"),
            }.items()
            if value not in (None, "", 0)
        }
        target = SlaTarget(
            input_length=int(self.config.get("sla.input_length", 65536)),
            output_tokens=int(self.config.get("sla.output_tokens", 512)),
            prefix_ratio=float(self.config.get("sla.prefix_ratio", 0.9)),
            prefix_count=int(self.config.get("sla.prefix_count", 8)),
            concurrency=int(self.config.get("sla.target.concurrency", 256)),
            thresholds=thresholds,
        )
        output_dir = ensure_dir(self.raw_root / "sla")
        mode = str(self.config.get("sla.mode", "auto_tune"))
        if mode != "auto_tune":
            raise UCMAcceptError(
                "SLA 验收仅支持 auto_tune（EvalScope --sla-auto-tune 原生判定）；"
                "请将 sla.mode 设为 auto_tune。"
            )
        if True:
            params = SlaNativeParams(
                target_context=target.input_length,
                upper=int(self.config.get("sla.auto_tune.upper", target.concurrency)),
                lower=int(self.config.get("sla.auto_tune.lower", 2)),
                number=max(1, int(self.config.get("sla.auto_tune.number", 200))),
                num_runs=int(self.config.get("sla.auto_tune.num_runs", 1)),
                number_multiplier=float(self.config.get("sla.auto_tune.number_multiplier", 2)),
                target_concurrency=target.concurrency,
                output_tokens=target.output_tokens,
                prefix_ratio=target.prefix_ratio,
                prefix_count=target.prefix_count,
                thresholds=target.thresholds,
                tokenizer_path=self._tokenizer(),
                variable=str(self.config.get("sla.auto_tune.variable", "parallel")),
                extra_args=[str(arg) for arg in (self.config.get("sla.auto_tune.extra_args", []) or [])],
            )
            self._begin_step(
                f"SLA 自动调优（搜索并发 {params.lower}–{params.upper}）",
                0.0,
                1.0,
                message="调用 EvalScope `perf --sla-auto-tune`（avg / p99 口径）…",
            )
            cache_before = self._capture_cache_snapshot()
            detail = self.engine.run_sla_native(
                self._endpoint(), params, output_dir, self._log_fn(), self.cancel_event
            )
            detail.cache_metrics = self._finish_cache_metrics(
                cache_before, "sla:auto_tune", mock_hbm=0.64, mock_ext=0.26
            )
            if detail.cache_metrics and detail.cache_metrics.get("available"):
                self._emit(
                    f"SLA 阶段缓存统计{self._format_cache_brief(detail.cache_metrics)}",
                    level="info",
                )
        self._set_detail(item, detail.to_dict())
        self._attach_command(item, output_dir)
        item.artifacts["原始输出目录"] = relative_artifact(output_dir, self.run_dir)
        sla_file = output_dir / "ucm_sla.json"
        if sla_file.exists():
            item.artifacts["归一化结果"] = relative_artifact(sla_file, self.run_dir)
        self._collect_native_artifacts(item, output_dir)
        point = next(
            (probe for probe in detail.probes if probe.concurrency == target.concurrency),
            detail.best or (detail.probes[0] if detail.probes else None),
        )
        if detail.target_met:
            item.status = Status.PASSED
            if point and point.concurrency == target.concurrency:
                item.summary = (
                    f"{target.concurrency} 并发达标：TTFT avg {point.ttft_avg_ms / 1000:.2f}s / "
                    f"P99 {point.ttft_p99_ms / 1000:.2f}s，TPOT avg {point.tpot_avg_ms:.1f}ms / "
                    f"P99 {point.tpot_p99_ms:.1f}ms"
                )
            else:
                item.summary = f"{target.concurrency} 并发满足 SLA（EvalScope 原生自动调优结果）"
        elif detail.satisfiable:
            item.status = Status.WARNING
            item.summary = (
                f"{target.concurrency} 并发未达标；EvalScope 原生自动调优建议并发 "
                f"{detail.recommended_concurrency}（avg / p99 口径）"
            )
        else:
            item.status = Status.FAILED
            gaps = "；".join(detail.gaps) if detail.gaps else "目标并发下无满足 SLA 的数据"
            item.summary = f"SLA 未达标：{gaps}"
        self._emit(item.summary, level="success" if item.status == Status.PASSED else "warning", fraction=1.0)

    # --------------------------------------------------------------- accuracy
    def _accuracy_params(
        self,
        key: str,
        cfg: dict[str, Any],
        run_index: int,
        *,
        local_dataset_dir: str = "",
    ) -> AccuracyParams:
        # 资产包内 ModelScope 数据集缓存 → evalscope --dataset-dir（离线直读本地）
        try:
            hub = assets_hub.find_assets_root(str(self.config.get("app.assets_dir", "") or "") or None)
        except Exception:  # noqa: BLE001 - 资产发现失败不阻断精度测试
            hub = None
        dataset_dir = assets_hub.evalscope_dataset_dir(hub) if hub is not None else ""
        dataset_args = dict(cfg.get("dataset_args", {}) or {})
        if local_dataset_dir and "dataset_id" not in dataset_args and "local_path" not in dataset_args:
            dataset_args["dataset_id"] = local_dataset_dir
            # 资产包可能是只读挂载（-v assets:/opt/ucm-accept/assets:ro）；
            # HuggingFace datasets 会在 --dataset-dir 下写 .lock / arrow 缓存，必须给可写目录。
            dataset_dir = str(ensure_dir(self.run_dir / "_evalscope_cache"))
        elif dataset_dir:
            import os as _os

            if not _os.access(dataset_dir, _os.W_OK):
                dataset_dir = str(ensure_dir(self.run_dir / "_evalscope_cache"))
        return AccuracyParams(
            key=key,
            label=str(cfg.get("label", key)),
            dataset=str(cfg.get("dataset", key)),
            subset=str(cfg.get("subset", "") or ""),
            limit=int(cfg.get("limit", self.config.get("accuracy.limit", _FALLBACK_LIMIT)) or 0),
            run_index=run_index,
            eval_batch_size=max(1, int(self.config.get("accuracy.eval_batch_size", 16) or 16)),
            dataset_dir=dataset_dir,
            request_timeout_s=int(self.config.get("accuracy.request_timeout_s", 14400)),
            extra_args=[str(arg) for arg in (self.config.get("accuracy.extra_args", []) or [])],
            dataset_args=dataset_args,
        )

    def _stage_local_snapshot(self, run_dir: Path, dataset: str) -> str:
        """把资产包内精度数据集布置到运行期临时可写目录并返回其路径。

        设计要点：
        1. 优先命中 ``datasets/accuracy/<dataset>/`` 物化镜像，其次回退
           ``modelscope-cache`` 中的 SDK snapshot（自动映射 ``ACCURACY_REPO_IDS``）。
        2. 布置到 ``run_dir/_local_dataset``（硬链接优先、回退复制），跳过易被 EvalScope
           删除或触发旧版 ``Value`` dtype 异常的 ``dataset_infos.json``——绝不修改只读资产包，
           也不破坏 ``manifest.json`` SHA256。
        3. ``general_fc`` 本地加载器按 ``<subset>_<split>.jsonl``（``default_test.jsonl``）
           查找文件，而物化/仓库源内为 ``test.jsonl``；布置时自动补齐 ``default_test.jsonl``
           别名，确保四项精度数据集均可零网络离线加载。
        """
        import os as _os
        import shutil as _shutil

        if getattr(self.engine, "mode", "live") == "mock":
            return ""
        try:
            hub = assets_hub.find_assets_root(str(self.config.get("app.assets_dir", "") or "") or None)
        except Exception:  # noqa: BLE001 - 布置失败不阻断（联网环境可正常下载）
            hub = None
        if hub is None:
            return ""
        source_dir_str = assets_hub.find_accuracy_dataset_dir(hub, dataset)
        if not source_dir_str:
            return ""
        source_dir = Path(source_dir_str)
        target = run_dir / "_local_dataset"
        try:
            target.mkdir(parents=True, exist_ok=True)
            for item in source_dir.rglob("*"):
                if item.is_dir():
                    continue
                rel = item.relative_to(source_dir)
                # 跳过 legacy dataset_infos.json（EvalScope 加载本地目录会直接尝试 unlink 它，
                # 只读挂载会报错，且 legacy Value 无 dtype 会触发 datasets>=4.x TypeError）
                if rel.name == "dataset_infos.json":
                    continue
                dest = target / rel
                if dest.exists():
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if _os.name != "nt":
                    try:
                        _os.symlink(item, dest)
                        continue
                    except OSError:
                        pass
                try:
                    _os.link(item, dest)
                except OSError:
                    _shutil.copy2(item, dest)
            # general_fc 等 LocalDataLoader 按 <subset>_<split>.jsonl 读取（default_test.jsonl）
            test_jsonl = target / "test.jsonl"
            default_test = target / "default_test.jsonl"
            if test_jsonl.is_file() and not default_test.exists():
                linked = False
                if _os.name != "nt":
                    try:
                        _os.symlink(test_jsonl.resolve(), default_test)
                        linked = True
                    except OSError:
                        pass
                if not linked:
                    try:
                        _os.link(test_jsonl, default_test)
                    except OSError:
                        _shutil.copy2(test_jsonl, default_test)
            self._emit(f"已布置离线精度数据集：{dataset}（零网络加载）", level="info")
            return str(target.resolve())
        except OSError as exc:
            self._emit(f"离线精度数据集布置失败（回退默认加载）：{exc}", level="warning")
            return ""

    def _run_accuracy(self, item: ItemResult, *, scenario: str | None = None) -> None:
        datasets_cfg: dict[str, Any] = self.config.enabled_accuracy_datasets()
        runs_per_dataset = max(1, int(self.config.get("accuracy.runs", 2)))
        excellent_threshold = float(self.config.get("accuracy.excellent_threshold", 0.01))
        threshold = float(self.config.get("accuracy.stability_threshold", 0.03))
        fail_threshold = float(self.config.get("accuracy.fail_threshold", 0.05))
        output_dir = ensure_dir(self.raw_root / "accuracy")
        total_steps = max(1, len(datasets_cfg) * runs_per_dataset)
        step = 0
        detail = AccuracyDetail(
            runs_per_dataset=runs_per_dataset,
            excellent_threshold=excellent_threshold,
            stability_threshold=threshold,
            fail_threshold=fail_threshold,
            note=(
                f"每项执行多遍，偏差用于核验 KVCache 落盘/读取一致性："
                f"优秀 < {excellent_threshold * 100:.1f}pp，良好 {excellent_threshold * 100:.1f}–{threshold * 100:.1f}pp，"
                f"关注 {threshold * 100:.1f}–{fail_threshold * 100:.1f}pp，超差 > {fail_threshold * 100:.1f}pp。"
            ),
        )
        commands: list[dict[str, Any]] = []
        # 按用户口径：两轮 = 先跑完一轮全部数据集，再跑第二轮全部数据集
        dataset_objects: dict[str, AccuracyDataset] = {}
        for key, cfg in datasets_cfg.items():
            dataset_objects[key] = AccuracyDataset(
                key=key,
                label=str(cfg.get("label", key)),
                dataset=str(cfg.get("dataset", key)),
                subset=str(cfg.get("subset", "") or ""),
                description=str(cfg.get("description", "")),
            )
        for run_index in range(1, runs_per_dataset + 1):
            for key, cfg in datasets_cfg.items():
                dataset = dataset_objects[key]
                self._check_cancel()
                step += 1
                self._begin_step(
                    f"精度测试 第 {run_index}/{runs_per_dataset} 轮 · {dataset.label}（{step}/{total_steps}）",
                    (step - 1) / total_steps,
                    step / total_steps,
                    message=f"精度测试 第 {run_index}/{runs_per_dataset} 轮 · {dataset.label}",
                )
                run_dir = ensure_dir(output_dir / key / f"run{run_index}")
                # 布置离线精度数据集到 run_dir/_local_dataset，通过 dataset_args.dataset_id 走 LOCAL 分支
                local_ds_dir = self._stage_local_snapshot(
                    run_dir, dataset=str(cfg.get("dataset", key))
                )
                cache_before = self._capture_cache_snapshot()
                try:
                    run = self.engine.run_accuracy(
                        self._endpoint(),
                        self._accuracy_params(
                            key, cfg, run_index, local_dataset_dir=local_ds_dir
                        ),
                        run_dir,
                        self._log_fn(),
                        self.cancel_event,
                    )
                except CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单次数据集失败仍继续其余项
                    run = AccuracyRun(index=run_index, error=str(exc))
                    self._emit(f"{dataset.label} 第 {run_index} 轮失败：{exc}", level="error")
                finally:
                    if local_ds_dir:
                        import shutil as _shutil

                        _shutil.rmtree(local_ds_dir, ignore_errors=True)
                # 每一轮、每一个数据集独立采集前后缓存命中率差分（验证第 2 轮 KVCache 复用）
                run.cache_metrics = self._finish_cache_metrics(
                    cache_before,
                    f"accuracy:{key}:run{run_index}",
                    mock_hbm=0.18 if run_index == 1 else 0.68,
                    mock_ext=0.05 if run_index == 1 else 0.27,
                )
                if run.cache_metrics and run.cache_metrics.get("available"):
                    self._emit(
                        f"{dataset.label} 第 {run_index} 轮缓存统计{self._format_cache_brief(run.cache_metrics)}",
                        level="info",
                    )
                dataset.runs.append(run)
                command_file = run_dir / "command.txt"
                if command_file.exists():
                    try:
                        commands.append(
                            {
                                "label": dataset.label,
                                "run": run_index,
                                "command": command_file.read_text(encoding="utf-8").strip(),
                            }
                        )
                    except OSError:
                        pass
        for dataset in dataset_objects.values():
            dataset.recompute()
            dataset.cache_metrics = aggregate_cache_metrics([run.cache_metrics for run in dataset.runs])
            dataset.stable = bool(
                runs_per_dataset >= 2
                and dataset.delta is not None
                and dataset.delta <= threshold
                and all(run.score is not None for run in dataset.runs)
            )
            detail.datasets.append(dataset)
            detail.total_runs += len(dataset.runs)
        detail.cache_metrics = aggregate_cache_metrics([ds.cache_metrics for ds in detail.datasets])
        detail.all_stable = bool(detail.datasets) and all(dataset.stable for dataset in detail.datasets)
        detail.commands = commands
        missing = [dataset.label for dataset in detail.datasets if any(run.score is None for run in dataset.runs)]
        out_of_tolerance = [
            dataset.label
            for dataset in detail.datasets
            if dataset.delta is not None and dataset.delta > fail_threshold
        ]
        unstable = [
            dataset.label
            for dataset in detail.datasets
            if not dataset.stable
            and dataset.delta is not None
            and threshold < dataset.delta <= fail_threshold
        ]
        if not detail.datasets:
            item.status = Status.FAILED
            item.summary = "未配置任何精度数据集"
        elif missing:
            item.status = Status.FAILED
            item.summary = f"精度测试未完成：{', '.join(missing)}"
        elif runs_per_dataset < 2:
            item.status = Status.WARNING
            item.summary = "精度测试仅执行一遍，无法判定 KVCache 落盘一致性"
        elif out_of_tolerance:
            item.status = Status.FAILED
            item.summary = f"精度一致性超差：{', '.join(out_of_tolerance)}（> {fail_threshold * 100:.1f}pp）"
        elif unstable:
            item.status = Status.WARNING
            item.summary = (
                f"精度一致性需关注：{', '.join(unstable)}"
                f"（{threshold * 100:.1f}–{fail_threshold * 100:.1f}pp，阈值 {threshold * 100:.1f}pp）"
            )
        else:
            max_delta = max((dataset.delta or 0.0) for dataset in detail.datasets)
            grade = "优秀" if max_delta < excellent_threshold else "良好"
            item.status = Status.PASSED
            item.summary = (
                f"{len(detail.datasets)} 项精度完成；KVCache 一致性{grade}，最大偏差 {max_delta * 100:.2f}pp"
            )
        detail.note = (
            f"一致性分级口径：优秀 < {excellent_threshold * 100:.1f}pp · "
            f"良好 {excellent_threshold * 100:.1f}–{threshold * 100:.1f}pp · "
            f"关注 {threshold * 100:.1f}–{fail_threshold * 100:.1f}pp · "
            f"超差 > {fail_threshold * 100:.1f}pp。"
        )
        write_json_atomic(output_dir / "accuracy_summary.json", detail.to_dict())
        # 清理运行期临时 arrow 缓存，避免增大输出目录或进入导出 zip
        import shutil as _shutil

        _shutil.rmtree(self.run_dir / "_evalscope_cache", ignore_errors=True)
        self._set_detail(item, detail.to_dict())
        item.artifacts["原始输出目录"] = relative_artifact(output_dir, self.run_dir)
        item.artifacts["归一化结果"] = relative_artifact(
            output_dir / "accuracy_summary.json", self.run_dir
        )
        self._collect_native_artifacts(item, output_dir)
        self._emit(item.summary, level="success" if item.status == Status.PASSED else "warning", fraction=1.0)

    # ------------------------------------------------------------------ agent
    # AgentX traces 在 ModelScope 上的两个官方变体：
    #   - 256k：过滤掉 >256K 请求的子集（适用于目标上下文 ≤256K）
    #   - full：完整未裁剪长轨迹，最高可达 ~1M tokens（适用于目标上下文 >256K，即 1M 档）
    _AGENT_TRACE_REPOS = {
        "256k": "evalscope/cc-traces-weka-062126-256k",
        "full": "evalscope/cc-traces-weka-062126",
    }

    def _agent_traces(self, target: int, preferred_variant: str = "auto") -> tuple[str, str]:
        """定位资源包内随包的 AgentX traces 快照，返回 (dataset_path, variant)。

        离线必须直读本地 traces：否则 AgentX 会去 ModelScope 在线解析仓库，内网直接
        失败。preferred_variant 为 ``"256k"`` / ``"full"``（或别名 ``"1m"``）时优先使用
        指定变体，否则按目标上下文长度自动推导（>256K 用 full/1M 全量版，≤256K 用 256k 版）。
        资源包缺目标变体时退回可用的那个并明确提示口径变化。
        """
        try:
            hub = assets_hub.find_assets_root(
                str(self.config.get("app.assets_dir", "") or "") or None
            )
        except Exception:  # noqa: BLE001 - 资产发现失败不阻断，回落在线解析
            hub = None
        if hub is None:
            return "", ""
        pref = str(preferred_variant or "auto").strip().lower()
        if pref == "1m":
            pref = "full"
        want = pref if pref in {"256k", "full"} else ("full" if target > 262144 else "256k")
        snapshot = assets_hub.find_agentx_traces(hub, want)
        if snapshot:
            return snapshot, want
        fallback_variant = "full" if want == "256k" else "256k"
        snapshot = assets_hub.find_agentx_traces(hub, fallback_variant)
        if snapshot:
            self._emit(
                f"资源包未随附 {want} AgentX traces，改用 {fallback_variant} 变体"
                "（trace 仍按目标上下文裁剪）",
                level="warning",
            )
            return snapshot, fallback_variant
        return "", ""

    def _run_agent(self, item: ItemResult, *, scenario: str | None = None) -> None:
        target = int(self.config.get("agent.context_required", 262144))
        configured = int(self.config.get("agent.context_detected", 0) or 0)
        detected = configured or None
        if detected is None:
            try:
                detected = self.engine.detect_context(self._endpoint())
            except Exception as exc:  # noqa: BLE001
                self._emit(f"自动探测上下文失败：{exc}", level="warning")
        force_smoke = bool(self.config.get("agent.force_smoke", False))
        context_insufficient = bool(detected and detected < target)
        degraded = context_insufficient or force_smoke
        degraded_reason = (
            "force_smoke"
            if force_smoke and not context_insufficient
            else ("context_insufficient" if context_insufficient else "")
        )
        if detected is None and not force_smoke:
            self._emit(
                "无法从 /v1/models 探测 max_model_len，按目标上下文执行，未触发降级",
                level="warning",
            )
        elif degraded_reason == "force_smoke":
            self._emit(
                "已启用强制降级 smoke 模式（agent.force_smoke: true），仅用于流程冒烟验证",
                level="warning",
            )
        elif context_insufficient:
            self._emit(
                f"可用上下文 {detected} < 目标 {target}，切换为 EvalScope AgentX smoke 模式",
                level="warning",
            )
        # 内存预检（issue #11）：AgentX 256K 重建数据集峰值约 12.4GB，7GB 实测 OOM；
        # 执行前给出可读提示，内存不足时默认拒绝标准 256K 运行（可配置 enforce: false 仅告警）。
        avail = available_memory_bytes()
        required_gb = float(
            self.config.get("agent.memory.smoke_min_available_gb", 4)
            if degraded
            else self.config.get("agent.memory.min_available_gb", 12)
        )
        enforce = bool(self.config.get("agent.memory.enforce", True))
        workers, workers_source = resolve_weka_workers(
            self.config.get("agent.weka_parallel_workers", "auto"), avail
        )
        if avail is not None:
            avail_gb = avail / 2**30
            self._emit(
                f"执行机可用内存 {memory_gb_text(avail)}；WEKA 并行重建 worker={workers}"
                f"（{workers_source}）",
                level="info",
            )
            if avail_gb < required_gb:
                message = (
                    f"可用内存 {avail_gb:.1f} GB 低于 AgentX "
                    f"{'smoke' if degraded else '256K'} 建议的 {required_gb:g} GB"
                    "（256K 实测峰值约 12.4GB）。请关闭高并发/其他进程后重试，"
                    "或设置 agent.force_smoke: true 跑 smoke、agent.weka_parallel_workers: 1 串行重建、"
                    "降低 agent.parallel；内存不足时不要运行高并发与 AgentX 测试。"
                )
                if enforce and getattr(self.engine, "mode", "live") != "mock":
                    raise UCMAcceptError(message)
                self._emit(message, level="warning")
        else:
            self._emit(
                "无法探测执行机可用内存；AgentX 256K 建议可用内存 ≥12GB（推荐 16GB）",
                level="warning",
            )
        duration_s = int(self.config.get("agent.duration_s", 900))
        if not degraded and duration_s < 900:
            self._emit(
                f"AgentX benchmark 模式要求持续时长 ≥ 900 秒，已将 {duration_s} 秒提升为 900 秒（15 分钟）",
                level="warning",
            )
            duration_s = 900
        dataset_path = clean_user_path(self.config.get("agent.dataset_path", "") or "")
        preferred_variant = str(self.config.get("agent.dataset_variant", "auto") or "auto").strip().lower()
        variant = ""
        if not dataset_path:
            dataset_path, variant = self._agent_traces(target, preferred_variant=preferred_variant)
            if not dataset_path and getattr(self.engine, "mode", "live") != "mock":
                self._emit(
                    "资产包中未找到 AgentX traces 快照（256k / full），EvalScope 将尝试在线解析；"
                    "离线环境请先导入包含 AgentX traces 的资产包，或在配置中指定 agent.dataset_path。",
                    level="warning",
                )
        elif not Path(dataset_path).expanduser().exists():
            if getattr(self.engine, "mode", "live") != "mock":
                raise AssetError(f"指定的 AgentX traces 路径不存在：{dataset_path}")
        else:
            variant = preferred_variant if preferred_variant in {"256k", "full"} else ""
        params = AgentParams(
            target_context=target,
            context_detected=detected,
            parallel=int(self.config.get("agent.parallel", 4)),
            duration_s=duration_s,
            degraded=degraded,
            degraded_reason=degraded_reason,
            degraded_mode=str(self.config.get("agent.degraded.mode", "smoke")),
            degraded_parallel=int(self.config.get("agent.degraded.parallel", 1)),
            scenario_name=str(self.config.get("agent.scenario_name", "agentx")),
            tokenizer_path=self._tokenizer(),
            dataset_path=dataset_path,
            variant=variant,
            extra_args=[str(arg) for arg in (self.config.get("agent.extra_args", []) or [])],
        )
        output_dir = ensure_dir(self.raw_root / "agent")
        self._reset_agent_progress()
        self._begin_step(
            f"Agent 长会话测试（{'降级 smoke' if degraded else '标准 256K'}）",
            0.0,
            1.0,
            message=f"Agent 长会话测试（{'降级 smoke' if degraded else '标准 256K'}）…",
        )
        cache_before = self._capture_cache_snapshot()
        detail = self.engine.run_agent(self._endpoint(), params, output_dir, self._log_fn(), self.cancel_event)
        detail.cache_metrics = self._finish_cache_metrics(
            cache_before, f"agent:{variant or 'auto'}", mock_hbm=0.51, mock_ext=0.39
        )
        if detail.cache_metrics and detail.cache_metrics.get("available"):
            self._emit(
                f"Agent 场景缓存统计{self._format_cache_brief(detail.cache_metrics)}",
                level="info",
            )
        threshold = float(self.config.get("agent.success_threshold", 0.95))
        if detail.completion_rate is None:
            item.status = Status.WARNING
            item.summary = "已执行 AgentX 负载，但未能解析服务级成功率"
        elif detail.completion_rate < threshold:
            item.status = Status.FAILED
            item.summary = f"AgentX 服务级成功率 {percent(detail.completion_rate)}，低于阈值 {percent(threshold)}"
        elif degraded:
            item.status = Status.WARNING
            reason_tag = (
                "已启用强制 smoke"
                if degraded_reason == "force_smoke"
                else f"可用上下文 {detail.context_label}"
            )
            item.summary = (
                f"降级 smoke 执行：{reason_tag}；"
                f"服务级成功率 {percent(detail.completion_rate)}（不可与 256K 标准结果直接比较）"
            )
        elif detail.submission_valid is False:
            item.status = Status.WARNING
            item.summary = (
                f"AgentX 结果被标记为 submission_valid=false；服务级成功率 "
                f"{percent(detail.completion_rate)}，请核对原始输出"
            )
        else:
            item.status = Status.PASSED
            item.summary = f"AgentX 服务级成功率 {percent(detail.completion_rate)}"
            if detail.avg_steps is not None:
                item.summary += f"，每会话 {detail.avg_steps:.1f} 次请求"
        self._set_detail(item, detail.to_dict())
        self._attach_command(item, output_dir)
        item.artifacts["原始输出目录"] = relative_artifact(output_dir, self.run_dir)
        agent_file = output_dir / "ucm_agent.json"
        if agent_file.exists():
            item.artifacts["归一化结果"] = relative_artifact(agent_file, self.run_dir)
        self._collect_native_artifacts(item, output_dir)
        self._emit(item.summary, level="success" if item.status == Status.PASSED else "warning", fraction=1.0)

    # ------------------------------------------------------------------ output
    def _collect_native_artifacts(self, item: ItemResult, output_dir: Path) -> None:
        """把 EvalScope 自己的报告挂到索引里，客户可直接打开复核。"""
        patterns = [
            ("EvalScope 原生报告", ("**/report.html", "**/*_report.html")),
            ("EvalScope 性能摘要", ("**/performance_summary.txt",)),
            ("EvalScope 结果 JSON", ("**/results.json", "**/agentx_summary.json")),
            ("AgentX 逐请求 CSV", ("**/profile_export_aiperf.csv",)),
            ("AgentX 逐请求 JSONL", ("**/profile_export.jsonl",)),
            ("AgentX 原始导出", ("**/profile_export_aiperf.json",)),
        ]
        if not output_dir.exists():
            return
        for label, globs in patterns:
            for pattern in globs:
                matches = sorted(output_dir.glob(pattern))
                if matches:
                    item.artifacts[label] = relative_artifact(matches[0], self.run_dir)
                    break

    def _attach_command(self, item: ItemResult, output_dir: Path, *, key: str = "command") -> None:
        command_file = output_dir / "command.txt"
        if command_file.exists():
            try:
                command = command_file.read_text(encoding="utf-8").strip()
            except OSError:
                command = ""
            if command:
                item.detail[key] = command
                item.artifacts["EvalScope 执行命令"] = relative_artifact(command_file, self.run_dir)

    @staticmethod
    def _set_detail(item: ItemResult, detail: dict[str, Any]) -> None:
        item.detail = detail

    def write_outputs(self) -> None:
        self.report.finalize()
        report_json = self.run_dir / "report.json"
        self.report.save_json(report_json)
        try:
            html = render_report(self.report, report_dir=self.run_dir)
            (self.run_dir / "report.html").write_text(html, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 - 报告渲染失败不应中断测试
            self._append_log(f"报告 HTML 渲染失败：{exc}")
            trace = self.run_dir / "logs" / "report.traceback.txt"
            ensure_dir(trace.parent)
            trace.write_text(traceback.format_exc(), encoding="utf-8")
        set_latest_pointer(self.outputs_root, self.run_dir)
        try:
            (self.run_dir / "summary.json").write_text(
                json.dumps(
                    {
                        "run_id": self.report.run_id,
                        "conclusion": self.report.conclusion,
                        "reasons": self.report.reasons,
                        "items": {
                            key: {
                                "status": value.status.value,
                                "summary": value.summary,
                                "duration_s": value.duration_s,
                            }
                            for key, value in self.report.items.items()
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        except OSError:
            pass
