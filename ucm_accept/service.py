from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from .config import Config
from .engine.base import Endpoint, ProbeResult
from .engine.chat import ChatClient
from .engine.evalscope_engine import EvalScopeEngine
from .engine.mock import MockEngine
from .errors import UCMAcceptError
from .events import ProgressCallback
from .models import ITEM_BY_KEY, ITEM_KEYS, AcceptanceReport, ItemResult, Status
from .orchestrator import Orchestrator
from .report import export_pdf, render_report
from .utils import find_latest_report


class AcceptanceService:
    """GUI / CLI 共用的会话式验收服务。

    - 每次执行独立生成新 run_id 与报告目录，避免多次运行互相覆盖；
    - 支持基于历史 run 补跑失败/指定项并合并生成新报告（rerun_from）；
    - 同一时刻只允许一个验收任务。
    """

    def __init__(
        self,
        config: Config,
        *,
        mode: str = "live",
        mock_profile: str = "nominal",
        mock_delay_ms: int | None = None,
        outputs_root: str | Path | None = None,
    ):
        self.config = config
        self.mode = mode if mode in {"live", "mock"} else "live"
        self.mock_profile = mock_profile
        self.mock_delay_ms = (
            int(config.get("app.mock.delay_ms", 180)) if mock_delay_ms is None else int(mock_delay_ms)
        )
        self.outputs_root = Path(outputs_root) if outputs_root else config.report_dir
        self.outputs_root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._orchestrator: Orchestrator | None = None
        self._loaded_report: AcceptanceReport | None = None
        self._loaded_progress: dict[str, Any] | None = None
        self._engine = None
        self._config_fingerprint = self._fingerprint()
        self._running = False
        self._last_probe: ProbeResult | None = None

    # ---------------------------------------------------------------- session
    def _fingerprint(self) -> str:
        endpoint = self.config.get("endpoint", {}) or {}
        relevant = {
            "base_url": endpoint.get("base_url"),
            "model": endpoint.get("model"),
            "api_key": endpoint.get("api_key"),
            "no_proxy": endpoint.get("no_proxy"),
            "verify_ssl": endpoint.get("verify_ssl"),
            "timeout_s": endpoint.get("timeout_s"),
            "assets_dir": self.config.get("app.assets_dir", ""),
            "outputs": str(self.outputs_root),
            "perf": self.config.get("perf", {}),
            "sla": self.config.get("sla", {}),
            "accuracy": self.config.get("accuracy", {}),
            "agent": self.config.get("agent", {}),
            "multiturn": self.config.get("multiturn", {}),
            "evalscope": self.config.get("evalscope", {}),
            "report": self.config.get("report", {}),
        }
        return repr(relevant)

    def _reset_if_config_changed(self) -> None:
        fingerprint = self._fingerprint()
        if fingerprint != self._config_fingerprint:
            self._config_fingerprint = fingerprint
            self._orchestrator = None
            self._engine = None

    def _build_engine(self):
        if self.mode == "mock":
            return MockEngine(profile=self.mock_profile, delay_ms=self.mock_delay_ms)
        return EvalScopeEngine(self.config)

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

    def _ensure_orchestrator(self, progress: ProgressCallback | None) -> Orchestrator:
        self._reset_if_config_changed()
        if self._orchestrator is None:
            self._engine = self._build_engine()
            self._orchestrator = Orchestrator(
                self.config,
                self._engine,
                outputs_root=self.outputs_root,
                progress=progress,
            )
        else:
            self._orchestrator.progress = progress
        return self._orchestrator

    # ------------------------------------------------------------- operations
    def check_connection(self) -> ProbeResult:
        if self.mode == "mock":
            result = MockEngine(
                profile=self.mock_profile, delay_ms=0
            ).probe(self._endpoint())
        else:
            result = ChatClient(self._endpoint()).probe()
        self._last_probe = result
        return result

    @property
    def last_probe(self) -> ProbeResult | None:
        return self._last_probe

    def preflight_live(self, keys: list[str] | None = None) -> None:
        """实机模式启动前预检：依赖（AgentX 需要 aiperf）+ 服务连通与模型名校验。"""
        if self.mode != "live":
            return
        import importlib.util

        selected = list(self.config.run_items() if keys is None else keys)
        if "agent" in selected and importlib.util.find_spec("aiperf") is None:
            raise UCMAcceptError(
                "已选择 Agent 场景测试，但当前环境未安装 aiperf。"
                "请执行 pip install 'evalscope[agentx]'（需 Python 3.11–3.13）或取消勾选 Agent 场景。"
            )
        result = self.check_connection()
        if not result.connected:
            raise UCMAcceptError(f"启动前连通性校验未通过：{result.message}")

    def run_item(
        self,
        key: str,
        *,
        scenario: str | None = None,
        progress: ProgressCallback | None = None,
    ) -> ItemResult:
        if not self._lock.acquire(blocking=False):
            raise UCMAcceptError("已有验收任务正在执行，请等待完成")
        self._running = True
        try:
            self.preflight_live([key])
            # 每次执行都使用全新的 run（新 run_id/目录/报告），避免多次执行互相覆盖
            self._orchestrator = None
            self._engine = None
            orchestrator = self._ensure_orchestrator(progress)
            return orchestrator.run_item(key, scenario=scenario)
        finally:
            self._running = False
            self._lock.release()

    def run_all(
        self,
        progress: ProgressCallback | None = None,
        keys: list[str] | None = None,
        *,
        skip_preflight: bool = False,
        merge_from_run_id: str | None = None,
    ) -> AcceptanceReport:
        """执行验收；keys 为空时使用配置 run.items 声明的测试范围。

        指定 merge_from_run_id 时：仅执行 keys，完成后从该历史报告继承其余已完成的测试项
        结果，生成一份包含完整测试范围的新验收报告（用于失败单项补跑）。
        """
        if not self._lock.acquire(blocking=False):
            raise UCMAcceptError("已有验收任务正在执行，请等待完成")
        self._running = True
        try:
            base_report: AcceptanceReport | None = None
            if merge_from_run_id:
                base_json = self.outputs_root / "runs" / merge_from_run_id / "report.json"
                if not base_json.is_file():
                    raise UCMAcceptError(f"找不到要补跑合并的历史报告：{merge_from_run_id}")
                try:
                    base_report = AcceptanceReport.load_json(base_json)
                except Exception as exc:  # noqa: BLE001
                    raise UCMAcceptError(f"读取历史报告失败：{exc}") from exc
            if not skip_preflight:
                self.preflight_live(keys)
            # 每次执行都使用全新的 run（新 run_id/目录/报告），避免多次执行互相覆盖
            self._orchestrator = None
            self._engine = None
            self._loaded_report = None
            self._loaded_progress = None
            orchestrator = self._ensure_orchestrator(progress)
            report = orchestrator.run_all(keys)
            if base_report is not None:
                base_run_dir = self.outputs_root / "runs" / merge_from_run_id
                new_run_dir = Path(orchestrator.run_dir)
                merged_selected = [
                    key for key in ITEM_KEYS
                    if key in set(base_report.selected_keys()) | set(report.selected_keys())
                ]
                for key, old_item in base_report.items.items():
                    if key not in report.items and key in merged_selected:
                        inherited = ItemResult.from_dict(old_item.to_dict())
                        note = f"（沿用自 {base_report.run_id}）"
                        if note not in (inherited.summary or ""):
                            inherited.summary = (inherited.summary or "").rstrip() + note
                        self._copy_inherited_artifacts(base_run_dir, new_run_dir, key, inherited)
                        report.items[key] = inherited
                report.selected = merged_selected
                orchestrator.write_outputs()
            return report
        finally:
            self._running = False
            self._lock.release()

    @staticmethod
    def _copy_inherited_artifacts(
        base_run_dir: Path,
        new_run_dir: Path,
        key: str,
        inherited: ItemResult,
    ) -> None:
        """补跑合并时同步沿用项的原始产物到新 run_dir，避免报告断链与归档 zip 缺失。"""
        if not base_run_dir.is_dir():
            return

        def _link_or_copy_file(src: Path, dst: Path) -> None:
            if not src.is_file() or src.is_symlink() or dst.exists():
                return
            dst.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(src, dst)
            except OSError:
                try:
                    shutil.copy2(src, dst)
                except OSError:
                    pass

        # 1. items/<key>.json
        _link_or_copy_file(base_run_dir / "items" / f"{key}.json", new_run_dir / "items" / f"{key}.json")

        # 2. evalscope/<key>/...
        src_es = base_run_dir / "evalscope" / key
        if src_es.is_dir():
            for fp in src_es.rglob("*"):
                if "_local_dataset" in fp.parts or "_evalscope_cache" in fp.parts:
                    continue
                if fp.is_file() and not fp.is_symlink():
                    rel = fp.relative_to(base_run_dir)
                    _link_or_copy_file(fp, new_run_dir / rel)

        # 3. 兼容自定义 artifacts 相对路径
        for rel_str in inherited.artifacts or []:
            rel_path = Path(str(rel_str))
            if rel_path.is_absolute() or ".." in rel_path.parts:
                continue
            _link_or_copy_file(base_run_dir / rel_path, new_run_dir / rel_path)

    def cancel(self) -> None:
        """请求停止当前验收任务（置位取消事件，由执行线程终止子进程并落盘）。"""
        if self._orchestrator is not None:
            self._orchestrator.cancel()

    def shutdown(self, timeout: float = 10.0) -> None:
        """请求停止并等待当前任务收尾（报告落盘），供进程退出前的信号处理调用。"""
        if not self._running:
            return
        self.cancel()
        deadline = time.monotonic() + max(0.0, timeout)
        while self._running and time.monotonic() < deadline:
            time.sleep(0.1)

    def load_latest_report(self) -> bool:
        """从输出目录加载最近一次报告（页面重开 / 进程重启后恢复现场）。

        不创建新的 Orchestrator 或空 run 目录，避免每次重启都在 runs/ 下留下幽灵目录。
        成功返回 True；无报告、读取失败或任务执行中返回 False。
        """
        if self._running:
            return False
        path = find_latest_report(self.outputs_root)
        if not path:
            return False
        try:
            report = AcceptanceReport.load_json(path)
        except Exception:  # noqa: BLE001 - 报告损坏时静默回退到空现场
            return False
        if not report.output_dir:
            report.output_dir = str(path.parent)
        self._loaded_report = report
        selected = report.selected_keys()
        items = []
        for key in ITEM_KEYS:
            item = report.items.get(key)
            meta = ITEM_BY_KEY[key]
            if item is not None:
                items.append(
                    {
                        "key": key,
                        "name": meta.name,
                        "short": meta.short,
                        "selected": key in selected,
                        "status": item.status.value,
                        "summary": item.summary or item.error or "",
                        "fraction": 1.0,
                        "duration_s": item.duration_s,
                    }
                )
            else:
                chosen = key in selected
                items.append(
                    {
                        "key": key,
                        "name": meta.name,
                        "short": meta.short,
                        "selected": chosen,
                        "status": Status.PENDING.value if chosen else Status.SKIPPED.value,
                        "summary": "" if chosen else "未纳入本次范围",
                        "fraction": 0.0,
                        "duration_s": None,
                    }
                )
        self._loaded_progress = {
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
            "items": items,
        }
        return True

    def reset(self) -> None:
        if self._running:
            raise UCMAcceptError("任务执行中，无法重置")
        self._orchestrator = None
        self._loaded_report = None
        self._loaded_progress = None
        self._engine = None

    def update_endpoint(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
    ) -> None:
        if self._running:
            raise UCMAcceptError("任务执行中，无法修改服务配置")
        self.config.apply_endpoint(base_url, model, api_key)
        self._reset_if_config_changed()

    def apply_overrides(self, overrides: dict[str, Any]) -> None:
        if self._running:
            raise UCMAcceptError("任务执行中，无法修改高级参数")
        if overrides:
            merged = self.config.with_overrides(overrides)
            self.config = merged
            self._reset_if_config_changed()

    def replace_config(self, config: Config) -> None:
        """整体替换会话配置（GUI 导入配置文件 / 恢复默认值时使用）。"""
        if self._running:
            raise UCMAcceptError("任务执行中，无法替换配置")
        self.config = config
        self._reset_if_config_changed()

    # ------------------------------------------------------------------ state
    @property
    def running(self) -> bool:
        return self._running

    @property
    def orchestrator(self) -> Orchestrator | None:
        return self._orchestrator

    def current_report(self) -> AcceptanceReport | None:
        if self._orchestrator is not None:
            return self._orchestrator.current_report()
        return self._loaded_report

    def progress_snapshot(self) -> dict[str, Any] | None:
        """结构化进度快照（GUI /api/state、/api/progress 使用）。"""
        if self._orchestrator is not None:
            try:
                return self._orchestrator.progress_snapshot()
            except Exception:  # noqa: BLE001 - 进度读取失败不应影响状态接口
                return None
        return dict(self._loaded_progress) if self._loaded_progress else None

    def current_report_html(self) -> str:
        path = self.report_path()
        if path is None:
            return ""
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def report_path(self) -> Path | None:
        if self._orchestrator is not None:
            path = self._orchestrator.run_dir / "report.html"
            return path if path.exists() else None
        if self._loaded_report is not None and self._loaded_report.output_dir:
            path = Path(self._loaded_report.output_dir) / "report.html"
            return path if path.exists() else None
        return None

    def report_json_path(self) -> Path | None:
        if self._orchestrator is not None:
            path = self._orchestrator.run_dir / "report.json"
            return path if path.exists() else None
        if self._loaded_report is not None and self._loaded_report.output_dir:
            path = Path(self._loaded_report.output_dir) / "report.json"
            return path if path.exists() else None
        return None

    def latest_report(self) -> Path | None:
        return find_latest_report(self.outputs_root)

    def export_pdf(self) -> Path:
        path = self.report_path()
        if path is None:
            latest_json = self.latest_report()
            if latest_json is not None:
                candidate = latest_json.with_name("report.html")
                if not candidate.exists() and latest_json.suffix.lower() == ".json":
                    report = AcceptanceReport.load_json(latest_json)
                    candidate.write_text(
                        render_report(report, report_dir=latest_json.parent),
                        encoding="utf-8",
                    )
                path = candidate if candidate.exists() else None
        if path is None:
            raise UCMAcceptError("暂无可用报告，请先执行验收测试")
        return export_pdf(path)
