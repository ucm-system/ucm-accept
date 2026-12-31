"""Layer 2: Tool Registry & Built-in Diagnostic Tools (network, storage, doctor, logs, files)."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import assets as assets_hub
from ..config import Config, ConfigError
from ..doctor import run_doctor
from ..engine.chat import ChatClient
from ..errors import UCMAcceptError
from ..events import ProgressEvent
from ..metrics import probe_metrics_backend
from ..models import ITEM_BY_KEY, ITEM_KEYS, AcceptanceReport
from ..utils import find_latest_report
from .context import endpoint_from_config, redact_secrets, truncate_text
from .types import ToolResult, ToolSpec


class ToolRegistry:
    """Dispatch table mapping tool names to ToolSpec handlers."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def specs(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def openai_schemas(self, enabled_names: set[str] | None = None) -> list[dict[str, Any]]:
        if enabled_names is None:
            return [spec.to_openai_schema() for spec in self._tools.values()]
        return [spec.to_openai_schema() for name, spec in self._tools.items() if name in enabled_names]

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def describe_all(self) -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "read_only": spec.read_only,
            }
            for spec in self._tools.values()
        ]

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> ToolResult:
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(ok=False, output=f"未知工具：{name}（可用工具：{', '.join(self._tools)}）")
        try:
            res = spec.handler(arguments or {})
            res.output = truncate_text(redact_secrets(res.output))
            return res
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, output=f"工具 {name} 执行异常：{exc}")


def _tcp_probe(host: str, port: int, timeout: float = 3.0) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        ip = socket.gethostbyname(host)
    except OSError as exc:
        return {"host": host, "port": port, "ok": False, "stage": "dns", "error": str(exc)}
    try:
        with socket.create_connection((host, port), timeout=timeout):
            ms = round((time.perf_counter() - started) * 1000, 1)
            return {"host": host, "ip": ip, "port": port, "ok": True, "latency_ms": ms}
    except OSError as exc:
        return {"host": host, "ip": ip, "port": port, "ok": False, "stage": "tcp", "error": str(exc)}


def _parse_host_port(url_or_addr: str) -> tuple[str, int] | None:
    raw = (url_or_addr or "").strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urlparse(raw)
        if not parsed.hostname:
            return None
        default_port = 443 if parsed.scheme == "https" else 80
        return parsed.hostname, parsed.port or default_port
    if ":" in raw:
        host, port_s = raw.rsplit(":", 1)
        if port_s.isdigit():
            return host.strip("[]"), int(port_s)
    return None


def _read_mounts_summary() -> list[str]:
    mounts_file = Path("/proc/mounts")
    if mounts_file.is_file():
        lines = []
        try:
            for line in mounts_file.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    src, target, fstype, opts = parts[0], parts[1], parts[2], parts[3]
                    if target in ("/", "/data", "/data/outputs", "/opt/ucm-accept/assets") or target.startswith(
                        ("/models", "/data/", "/mnt/", "/opt/ucm")
                    ):
                        mode = "ro" if "ro" in opts.split(",") else "rw"
                        lines.append(f"{target} ({fstype}, {mode}) <- {src}")
        except OSError:
            pass
        return lines[:30]
    return []


def _check_dir_writable(path: Path) -> tuple[bool, str]:
    if not path.exists():
        return False, "目录不存在"
    if not path.is_dir():
        return False, "路径不是目录"
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".ucm-diag-write-", dir=str(path))
        os.close(fd)
        Path(tmp_name).unlink(missing_ok=True)
        return True, "可写"
    except OSError as exc:
        return False, f"不可写：{exc}"


def _apply_smoke_overrides(cfg: Config) -> None:
    """Apply lightweight smoke parameters matching CLI/GUI quick-smoke preset."""
    cfg.set(
        "perf.groups",
        [{"parallel": [2], "number": 8, "input": 1024, "output": 128, "prefix_ratio": 0.5, "prefix_count": 2}],
    )
    cfg.set("multiturn.conversations", 4)
    cfg.set("multiturn.conversations_override", True)
    cfg.set("multiturn.parallel", 2)
    cfg.set("accuracy.runs", 1)
    cfg.set("accuracy.eval_batch_size", 8)
    ds_cfg = cfg.get("accuracy.datasets", {}) or {}
    for item in ds_cfg.values():
        if isinstance(item, dict):
            item["limit"] = 5
    cfg.set("accuracy.datasets", ds_cfg)
    cfg.set("agent.force_smoke", True)


def build_default_tools(
    config_provider: Callable[[], Config],
    *,
    log_provider: Callable[[], list[str]] | None = None,
    service_provider: Callable[[], Any] | None = None,
    same_endpoint_provider: Callable[[], bool] | None = None,
    progress_sink: Callable[[ProgressEvent], None] | None = None,
) -> ToolRegistry:
    """Build the default diagnostic + acceptance-control toolset."""
    registry = ToolRegistry()

    # 1. Network & endpoint connectivity diagnostic
    def _tool_check_network(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        ep = endpoint_from_config(cfg)
        metrics_enabled = bool(cfg.get("endpoint.metrics_enabled", True))
        metrics_endpoints = list(cfg.get("endpoint.metrics_endpoints", []) or [])
        extra_targets = args.get("targets") or []
        if isinstance(extra_targets, str):
            extra_targets = [t.strip() for t in extra_targets.split(",") if t.strip()]

        proxy_env = {
            k: os.environ.get(k, "")
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")
            if os.environ.get(k)
        }
        tcp_results: list[dict[str, Any]] = []
        primary_hp = _parse_host_port(ep.base_url)
        if primary_hp:
            tcp_results.append(_tcp_probe(*primary_hp))
        for item in metrics_endpoints + list(extra_targets):
            hp = _parse_host_port(str(item))
            if hp:
                tcp_results.append(_tcp_probe(*hp))

        # Check host.docker.internal DNS if running in container-like Linux environment
        docker_host_dns: dict[str, Any] | None = None
        if Path("/.dockerenv").exists():
            try:
                docker_host_dns = {"resolvable": True, "ip": socket.gethostbyname("host.docker.internal")}
            except OSError as exc:
                docker_host_dns = {"resolvable": False, "error": str(exc)}

        probe_info: dict[str, Any] = {}
        if ep.base_url:
            client = ChatClient(ep)
            res = client.probe()
            probe_info = {
                "connected": res.connected,
                "message": res.message,
                "latency_ms": round(res.latency_ms, 1) if res.latency_ms is not None else None,
                "models": res.models[:10],
                "context_window": res.context_window,
            }

        metrics_info: dict[str, Any] = {}
        if ep.base_url and metrics_enabled:
            try:
                m_ok, m_be, m_msg = probe_metrics_backend(
                    ep.base_url,
                    metrics_endpoints or None,
                    timeout_s=min(5.0, ep.connect_timeout_s),
                    no_proxy=ep.no_proxy,
                    verify_ssl=ep.verify_ssl,
                    api_key=ep.api_key,
                    custom_metrics=cfg.get("endpoint.custom_metrics", []) or None,
                )
                metrics_info = {"ok": m_ok, "backend": m_be, "message": m_msg}
            except Exception as exc:  # noqa: BLE001
                metrics_info = {"error": str(exc)}

        data = {
            "endpoint": {
                "base_url": ep.base_url,
                "model": ep.model,
                "no_proxy": ep.no_proxy,
                "verify_ssl": ep.verify_ssl,
                "metrics_enabled": metrics_enabled,
                "metrics_endpoints": metrics_endpoints,
            },
            "proxy_env": proxy_env,
            "in_docker": Path("/.dockerenv").exists(),
            "host_docker_internal": docker_host_dns,
            "tcp_probes": tcp_results,
            "api_probe": probe_info,
            "metrics_probe": metrics_info,
        }
        return ToolResult(ok=True, output=json.dumps(data, ensure_ascii=False, indent=2), data=data)

    registry.register(
        ToolSpec(
            name="check_network_connectivity",
            description=(
                "诊断网络与服务连通性：检查代理环境变量、Docker host.docker.internal 解析、"
                "目标端口 TCP 拨测、/v1/models 探测及 /metrics 采集连通性。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "targets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选：额外需要 TCP 拨测的地址（如 http://10.0.0.2:8000 或 10.0.0.2:9090）",
                    }
                },
            },
            handler=_tool_check_network,
        )
    )

    # 2. Storage, mounts & tokenizer path diagnostic
    def _tool_check_storage(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        extra_paths = args.get("paths") or []
        if isinstance(extra_paths, str):
            extra_paths = [p.strip() for p in extra_paths.split(",") if p.strip()]

        outputs_dir = cfg.report_dir
        outputs_writable, outputs_msg = _check_dir_writable(outputs_dir)
        disk_info: dict[str, Any] = {}
        try:
            usage = shutil.disk_usage(outputs_dir if outputs_dir.exists() else Path.cwd())
            disk_info = {
                "total_gb": round(usage.total / (1024**3), 2),
                "used_gb": round(usage.used / (1024**3), 2),
                "free_gb": round(usage.free / (1024**3), 2),
            }
        except OSError as exc:
            disk_info = {"error": str(exc)}

        configured_assets = str(cfg.get("app.assets_dir", "") or "")
        assets_root = assets_hub.find_assets_root(configured_assets or None)
        assets_info: dict[str, Any] = {
            "configured": configured_assets,
            "resolved": str(assets_root) if assets_root else None,
            "exists": bool(assets_root and assets_root.is_dir()),
        }
        if assets_root:
            total, problems = assets_hub.verify_manifest(assets_root, check_hash=False)
            assets_info["manifest_items"] = total
            assets_info["manifest_problems"] = problems[:10]

        tok_val = str(cfg.get("perf.tokenizer_path", "") or "").strip()
        tok_env = os.environ.get("UCM_TOKENIZER_PATH", "").strip()
        tok_target = tok_val or tok_env
        tok_info: dict[str, Any] = {"configured": tok_val, "env_UCM_TOKENIZER_PATH": tok_env}
        if tok_target:
            p = Path(tok_target).expanduser()
            tok_info["is_local_dir"] = p.is_dir()
            if p.is_dir():
                expected_files = ["tokenizer.json", "tokenizer_config.json", "tokenizer.model", "vocab.json"]
                tok_info["present_files"] = [f for f in expected_files if (p / f).is_file()]
                tok_info["missing_key_files"] = [
                    f for f in ("tokenizer_config.json",) if not (p / f).is_file()
                ]
                tok_info["has_tokenizer_data"] = any(
                    (p / f).is_file() for f in ("tokenizer.json", "tokenizer.model", "vocab.json", "spiece.model")
                )

        path_checks: list[dict[str, Any]] = []
        for raw_p in extra_paths[:10]:
            p = Path(raw_p).expanduser()
            entry: dict[str, Any] = {"path": raw_p, "exists": p.exists(), "is_dir": p.is_dir()}
            if p.is_dir():
                ok_w, msg_w = _check_dir_writable(p)
                entry["writable"] = ok_w
                entry["write_detail"] = msg_w
                try:
                    entry["sample_entries"] = sorted(x.name for x in p.iterdir())[:15]
                except OSError as exc:
                    entry["list_error"] = str(exc)
            path_checks.append(entry)

        user_info: dict[str, Any] = {"platform": platform.platform()}
        if hasattr(os, "getuid"):
            user_info["uid"] = os.getuid()
            user_info["gid"] = os.getgid()

        data = {
            "runtime_user": user_info,
            "outputs_dir": {
                "path": str(outputs_dir),
                "writable": outputs_writable,
                "detail": outputs_msg,
                "disk": disk_info,
            },
            "assets": assets_info,
            "tokenizer": tok_info,
            "mounts": _read_mounts_summary(),
            "extra_paths": path_checks,
        }
        return ToolResult(ok=True, output=json.dumps(data, ensure_ascii=False, indent=2), data=data)

    registry.register(
        ToolSpec(
            name="check_storage_mounts",
            description=(
                "诊断存储、目录挂载与权限：检查输出目录可写性与磁盘空间、资产包挂载与清单、"
                "Tokenizer 目录与关键文件、容器内可见挂载点（ro/rw）及指定路径状态。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选：额外检查存在性/权限的目录路径（如 /models/qwen、/mnt/nfs）",
                    }
                },
            },
            handler=_tool_check_storage,
        )
    )

    # 3. Full doctor check
    def _tool_run_doctor(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        probe = bool(args.get("probe", True))
        results = run_doctor(cfg, probe=probe, fast_manifest=True)
        rows = [
            {"name": r.name, "status": r.status, "detail": r.detail, "hint": r.hint}
            for r in results
        ]
        return ToolResult(ok=True, output=json.dumps(rows, ensure_ascii=False, indent=2), data={"checks": rows})

    registry.register(
        ToolSpec(
            name="run_doctor",
            description="运行 ucm-accept 内置现场自检（--doctor），返回所有检查项的状态与修复提示。",
            parameters={
                "type": "object",
                "properties": {
                    "probe": {"type": "boolean", "description": "是否同时探测服务连通性（默认 true）"}
                },
            },
            handler=_tool_run_doctor,
        )
    )

    # 4. Read recent logs
    def _tool_read_recent_logs(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        limit = max(10, min(int(args.get("lines") or 120), 400))
        keyword = str(args.get("keyword") or "").strip().lower()

        lines: list[str] = []
        source = "memory"
        if log_provider is not None:
            lines = list(log_provider() or [])
        if not lines:
            latest = find_latest_report(cfg.report_dir)
            if latest and (latest.parent / "run.log").is_file():
                source = str(latest.parent / "run.log")
                lines = (latest.parent / "run.log").read_text(encoding="utf-8", errors="replace").splitlines()
        if not lines:
            return ToolResult(ok=True, output="当前暂无运行日志（尚未执行验收任务或未找到 run.log）。")

        if keyword:
            matched = [ln for ln in lines if keyword in ln.lower()]
            selected = matched[-limit:]
            header = f"日志来源：{source}（共 {len(lines)} 行，命中 '{keyword}' {len(matched)} 行，展示最后 {len(selected)} 行）"
        else:
            selected = lines[-limit:]
            header = f"日志来源：{source}（共 {len(lines)} 行，展示最后 {len(selected)} 行）"
        return ToolResult(ok=True, output=header + "\n" + "\n".join(selected))

    registry.register(
        ToolSpec(
            name="read_recent_logs",
            description="读取最近一次验收运行日志（内存日志或最新 run.log），支持按关键词（如 error/timeout/oom）过滤。",
            parameters={
                "type": "object",
                "properties": {
                    "lines": {"type": "integer", "description": "返回最后多少行（默认 120，最大 400）"},
                    "keyword": {"type": "string", "description": "可选过滤关键词（不区分大小写）"},
                },
            },
            handler=_tool_read_recent_logs,
        )
    )

    # 5. Allowlisted read-only file reader
    def _allowed_roots(cfg: Config) -> list[Path]:
        roots = [cfg.report_dir.resolve()]
        src_path = getattr(cfg, "source_path", None) or getattr(cfg, "path", None)
        if src_path:
            roots.append(Path(src_path).resolve().parent)
        assets_root = assets_hub.find_assets_root(str(cfg.get("app.assets_dir", "") or "") or None)
        if assets_root:
            roots.append(assets_root.resolve())
        tok_val = str(cfg.get("perf.tokenizer_path", "") or os.environ.get("UCM_TOKENIZER_PATH", "")).strip()
        if tok_val:
            tp = Path(tok_val).expanduser()
            if tp.exists():
                roots.append(tp.resolve() if tp.is_dir() else tp.resolve().parent)
        return roots

    def _is_allowed_path(target: Path, roots: list[Path]) -> bool:
        resolved = target.resolve()
        for root in roots:
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _tool_read_file(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        raw_path = str(args.get("path") or "").strip()
        if not raw_path:
            # Special convenience: return current effective config YAML (redacted)
            return ToolResult(ok=True, output=cfg.to_yaml())
        target = Path(raw_path).expanduser()
        if not target.is_absolute():
            target = (cfg.report_dir / target).resolve()
        roots = _allowed_roots(cfg)
        if not _is_allowed_path(target, roots):
            allowed_str = ", ".join(str(r) for r in roots)
            return ToolResult(
                ok=False,
                output=f"路径不在只读白名单内：{target}（允许范围：{allowed_str}）",
            )
        if not target.is_file():
            return ToolResult(ok=False, output=f"文件不存在：{target}")
        start_line = max(1, int(args.get("start_line") or 1))
        end_line = max(start_line, min(int(args.get("end_line") or (start_line + 199)), start_line + 400))
        all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        chunk = all_lines[start_line - 1 : end_line]
        numbered = [f"{idx}: {line}" for idx, line in enumerate(chunk, start=start_line)]
        header = f"文件：{target}（共 {len(all_lines)} 行，显示 {start_line}-{min(end_line, len(all_lines))}）"
        return ToolResult(ok=True, output=header + "\n" + "\n".join(numbered))

    registry.register(
        ToolSpec(
            name="read_file",
            description=(
                "只读查看白名单目录内的配置文件、验收报告 JSON、日志文件或 tokenizer 配置（自动脱敏密钥）。"
                "path 留空时返回当前生效的 config.yaml。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "文件路径（留空则返回当前生效 config.yaml）"},
                    "start_line": {"type": "integer", "description": "起始行号（默认 1）"},
                    "end_line": {"type": "integer", "description": "结束行号（默认起始行 + 199）"},
                },
            },
            handler=_tool_read_file,
        )
    )

    # 6. Controlled diagnostic note export (only under outputs/diagnostics/)
    def _tool_export_diag_note(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        title = str(args.get("title") or "ucm-diag").strip()
        content = str(args.get("content") or "").strip()
        if not content:
            return ToolResult(ok=False, output="content 不能为空")
        safe_slug = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in title)[:40].strip("-") or "diag"
        diag_dir = cfg.report_dir / "diagnostics"
        diag_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d_%H%M%S")
        dest = diag_dir / f"diag-{ts}-{safe_slug}.md"
        dest.write_text(redact_secrets(content), encoding="utf-8")
        return ToolResult(ok=True, output=f"诊断记录已导出：{dest}", data={"path": str(dest)})

    registry.register(
        ToolSpec(
            name="export_diag_note",
            description="将排障结论导出为 Markdown 文件（仅限写入 outputs/diagnostics/ 目录）。",
            parameters={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "诊断标题（用于文件名）"},
                    "content": {"type": "string", "description": "Markdown 格式诊断内容"},
                },
                "required": ["content"],
            },
            handler=_tool_export_diag_note,
            read_only=False,
        )
    )

    # 7. Configure acceptance test items & parameters
    def _tool_configure_acceptance(args: dict[str, Any]) -> ToolResult:
        service = service_provider() if service_provider is not None else None
        if service is not None and getattr(service, "running", False):
            return ToolResult(ok=False, output="当前有验收任务正在运行，请等待完成后再修改配置。")
        cfg = service.config if service is not None else config_provider()
        candidate = cfg.clone()

        raw_items = args.get("items")
        if raw_items is not None:
            if isinstance(raw_items, str):
                raw_items = [t.strip() for t in raw_items.replace("，", ",").split(",") if t.strip()]
            valid_items = [k for k in raw_items if k in ITEM_BY_KEY]
            if not valid_items:
                return ToolResult(
                    ok=False,
                    output=f"items 无效：{raw_items}（可选值：{', '.join(ITEM_KEYS)}）",
                )
            candidate.set("run.items", valid_items)

        smoke_applied = False
        if bool(args.get("smoke", False)):
            _apply_smoke_overrides(candidate)
            smoke_applied = True

        if args.get("base_url") or args.get("model"):
            candidate.apply_endpoint(
                base_url=str(args.get("base_url") or candidate.get("endpoint.base_url", "")).strip(),
                model=str(args.get("model") or candidate.get("endpoint.model", "")).strip(),
                api_key=None,
            )
        if "no_proxy" in args and args["no_proxy"] is not None:
            candidate.set("endpoint.no_proxy", bool(args["no_proxy"]))
        if "verify_ssl" in args and args["verify_ssl"] is not None:
            candidate.set("endpoint.verify_ssl", bool(args["verify_ssl"]))
        if "metrics_enabled" in args and args["metrics_enabled"] is not None:
            candidate.set("endpoint.metrics_enabled", bool(args["metrics_enabled"]))
        if "metrics_endpoints" in args and args["metrics_endpoints"] is not None:
            raw_me = args["metrics_endpoints"]
            me_list = (
                [t.strip() for t in raw_me.replace("，", ",").split(",") if t.strip()]
                if isinstance(raw_me, str)
                else [str(t).strip() for t in raw_me if str(t).strip()]
            )
            candidate.set("endpoint.metrics_endpoints", me_list)
        if "tokenizer_path" in args and args["tokenizer_path"] is not None:
            candidate.set("perf.tokenizer_path", str(args["tokenizer_path"]).strip())
        if "accuracy_limit" in args and args["accuracy_limit"] is not None:
            lim = int(args["accuracy_limit"])
            ds_cfg = candidate.get("accuracy.datasets", {}) or {}
            for item in ds_cfg.values():
                if isinstance(item, dict):
                    item["limit"] = lim
            candidate.set("accuracy.datasets", ds_cfg)
        if "accuracy_runs" in args and args["accuracy_runs"] is not None:
            candidate.set("accuracy.runs", max(1, min(int(args["accuracy_runs"]), 2)))
        if "agent_force_smoke" in args and args["agent_force_smoke"] is not None:
            candidate.set("agent.force_smoke", bool(args["agent_force_smoke"]))

        try:
            candidate.validate()
        except (ConfigError, ValueError) as exc:
            return ToolResult(ok=False, output=f"配置校验未通过：{exc}")

        if service is not None:
            service.replace_config(candidate)
        else:
            cfg.data = candidate.data

        ds_limits = {
            k: v.get("limit")
            for k, v in (candidate.get("accuracy.datasets", {}) or {}).items()
            if isinstance(v, dict)
        }
        summary = {
            "items": candidate.run_items(),
            "smoke_applied": smoke_applied,
            "base_url": candidate.get("endpoint.base_url", ""),
            "model": candidate.get("endpoint.model", ""),
            "no_proxy": candidate.get("endpoint.no_proxy", True),
            "metrics_enabled": candidate.get("endpoint.metrics_enabled", True),
            "tokenizer_path": candidate.get("perf.tokenizer_path", ""),
            "accuracy_dataset_limits": ds_limits,
            "accuracy_runs": candidate.get("accuracy.runs", 2),
            "agent_force_smoke": candidate.get("agent.force_smoke", False),
        }
        return ToolResult(
            ok=True,
            output="验收配置已更新并通过校验：\n" + json.dumps(summary, ensure_ascii=False, indent=2),
            data=summary,
        )

    registry.register(
        ToolSpec(
            name="configure_acceptance",
            description=(
                "配置验收测试项与核心参数（自动校验后原子生效）：可设置测试范围 items（perf/multiturn/sla/accuracy/agent）、"
                "smoke 快速冒烟预设、tokenizer_path、metrics_enabled/metrics_endpoints、accuracy_limit/runs、agent_force_smoke 等。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要执行的测试项列表，可选：perf, multiturn, sla, accuracy, agent",
                    },
                    "smoke": {"type": "boolean", "description": "是否套用快速冒烟预设（小上下文/抽样5条/Agent smoke）"},
                    "base_url": {"type": "string", "description": "可选：更新被测服务地址"},
                    "model": {"type": "string", "description": "可选：更新被测模型名"},
                    "no_proxy": {"type": "boolean", "description": "是否绕过系统代理（默认 true）"},
                    "metrics_enabled": {"type": "boolean", "description": "是否采集缓存命中率 /metrics"},
                    "metrics_endpoints": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选：多节点 /metrics 地址列表",
                    },
                    "tokenizer_path": {"type": "string", "description": "可选：设置 Tokenizer 路径或模型 ID"},
                    "accuracy_limit": {"type": "integer", "description": "可选：精度每数据集抽样条数"},
                    "accuracy_runs": {"type": "integer", "description": "可选：精度执行轮数（1 或 2）"},
                    "agent_force_smoke": {"type": "boolean", "description": "可选：AgentX 是否降级 smoke 模式"},
                },
            },
            handler=_tool_configure_acceptance,
            read_only=False,
        )
    )

    # 8. Run acceptance test (automatically blocks self when sharing SUT endpoint)
    def _tool_run_acceptance_test(args: dict[str, Any]) -> ToolResult:
        service = service_provider() if service_provider is not None else None
        if service is None:
            return ToolResult(ok=False, output="当前上下文未挂载 AcceptanceService，无法直接发起验收测试。")
        if getattr(service, "running", False):
            return ToolResult(ok=False, output="已有验收任务正在运行，请等待其完成或先在界面取消。")

        raw_items = args.get("items")
        keys: list[str] | None = None
        if raw_items is not None:
            if isinstance(raw_items, str):
                raw_items = [t.strip() for t in raw_items.replace("，", ",").split(",") if t.strip()]
            keys = [k for k in raw_items if k in ITEM_BY_KEY]
            if not keys:
                return ToolResult(
                    ok=False,
                    output=f"items 无效：{raw_items}（可选值：{', '.join(ITEM_KEYS)}）",
                )

        if bool(args.get("smoke", False)):
            candidate = service.config.clone()
            _apply_smoke_overrides(candidate)
            if keys:
                candidate.set("run.items", keys)
            try:
                candidate.validate()
            except (ConfigError, ValueError) as exc:
                return ToolResult(ok=False, output=f"冒烟配置校验失败：{exc}")
            service.replace_config(candidate)

        merge_from = str(args.get("merge_from_run_id") or "").strip() or None
        same_ep = bool(same_endpoint_provider()) if same_endpoint_provider is not None else True

        # 核心防干扰机制：同端点必须阻塞当前 Agent 循环直到测试结束，避免压测期间发请求干扰被测 LLM
        captured_events: list[str] = []

        def _on_progress(ev: ProgressEvent) -> None:
            if ev.message:
                captured_events.append(f"[{ev.item or 'run'}] {ev.message}")
            if progress_sink is not None:
                try:
                    progress_sink(ev)
                except Exception:  # noqa: BLE001
                    pass

        try:
            report = service.run_all(
                progress=_on_progress,
                keys=keys,
                merge_from_run_id=merge_from,
            )
        except (UCMAcceptError, ConfigError, Exception) as exc:  # noqa: BLE001
            tail = "\n".join(captured_events[-20:])
            return ToolResult(
                ok=False,
                output=f"验收执行失败：{exc}" + (f"\n\n最近进度日志：\n{tail}" if tail else ""),
            )

        items_summary = {}
        for k, item in report.items.items():
            items_summary[k] = {
                "status": item.status.value,
                "summary": item.summary or "",
                "duration_s": round(item.duration_s, 1) if item.duration_s is not None else None,
                "error": item.error or "",
            }
        data = {
            "run_id": report.run_id,
            "mode": report.mode,
            "conclusion": report.conclusion,
            "reasons": report.reasons,
            "selected": report.selected_keys(),
            "output_dir": str(report.output_dir or ""),
            "blocked_self_for_same_endpoint": same_ep,
            "items": items_summary,
        }
        note = (
            "（检测到与被测服务共用同一 LLM 端点，已同步阻塞等待验收全部完成后才恢复对话，确保零压测干扰。）\n"
            if same_ep
            else ""
        )
        return ToolResult(
            ok=True,
            output=note + json.dumps(data, ensure_ascii=False, indent=2),
            data=data,
        )

    registry.register(
        ToolSpec(
            name="run_acceptance_test",
            description=(
                "启动并执行验收测试（支持指定 items、smoke 冒烟或 merge_from_run_id 补跑失败项）。"
                "当助手与被测服务共用同一 LLM 端点时，本工具会自动阻塞等待测试彻底完成，避免干扰性能与缓存命中率指标，"
                "并返回完整结论与逐项结果供排障与分析。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选：本次要执行的测试项（perf/multiturn/sla/accuracy/agent），留空按当前配置执行",
                    },
                    "smoke": {"type": "boolean", "description": "是否先套用快速冒烟预设再执行"},
                    "merge_from_run_id": {"type": "string", "description": "可选：基于历史 run_id 补跑并合并报告"},
                },
            },
            handler=_tool_run_acceptance_test,
            read_only=False,
        )
    )

    # 9. Read & analyze acceptance report (latest or specific run_id)
    def _tool_read_acceptance_report(args: dict[str, Any]) -> ToolResult:
        cfg = config_provider()
        run_id = str(args.get("run_id") or "").strip()
        if run_id:
            rjson = cfg.report_dir / "runs" / run_id / "report.json"
        else:
            rjson = find_latest_report(cfg.report_dir)
        if not rjson or not rjson.is_file():
            return ToolResult(ok=False, output=f"未找到验收报告（run_id={run_id or 'latest'}）。")
        try:
            rep = AcceptanceReport.load_json(rjson)
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, output=f"读取报告失败：{exc}")

        items_out: dict[str, Any] = {}
        for k, item in rep.items.items():
            raw_item = item.to_dict() if hasattr(item, "to_dict") else {}
            entry: dict[str, Any] = {
                "status": item.status.value,
                "summary": item.summary or "",
                "duration_s": round(item.duration_s, 1) if item.duration_s is not None else None,
                "error": item.error or "",
            }
            for extra_key in ("perf", "multiturn", "sla", "accuracy", "agent", "cache_metrics", "details", "metrics"):
                if raw_item.get(extra_key):
                    entry[extra_key] = raw_item[extra_key]
            items_out[k] = entry

        data = {
            "run_id": rep.run_id,
            "mode": rep.mode,
            "conclusion": rep.conclusion,
            "reasons": rep.reasons,
            "started_at": rep.started_at,
            "finished_at": rep.finished_at,
            "selected": rep.selected_keys(),
            "output_dir": str(rjson.parent),
            "items": items_out,
        }
        return ToolResult(ok=True, output=json.dumps(data, ensure_ascii=False, indent=2), data=data)

    registry.register(
        ToolSpec(
            name="read_acceptance_report",
            description="读取最新或指定 run_id 的验收报告（report.json），提取结论、各项吞吐/延迟/精度/SLA 指标与 HBM/外部缓存命中率，用于结果分析与排障。",
            parameters={
                "type": "object",
                "properties": {
                    "run_id": {"type": "string", "description": "可选：历史任务 run_id，留空则读取最新一份报告"}
                },
            },
            handler=_tool_read_acceptance_report,
            read_only=True,
        )
    )

    # 10. Vdbench storage benchmark runner & result analyzer
    def _tool_run_vdbench(args: dict[str, Any]) -> ToolResult:
        from .vdbench import run_vdbench_benchmark

        cfg = config_provider()
        res = run_vdbench_benchmark(
            outputs_root=cfg.report_dir,
            test_dir=str(args.get("test_dir") or ""),
            config_path=str(args.get("config_path") or ""),
            mode=str(args.get("mode") or "wr"),
            elapsed=int(args.get("elapsed") or 30),
            warmup=int(args.get("warmup") if args.get("warmup") is not None else 5),
            interval=int(args.get("interval") or 1),
            threads=int(args.get("threads") or 32),
            xfersize=str(args.get("xfersize") or "64k"),
            width=int(args.get("width") or 64),
            file_size=str(args.get("file_size") or "8M"),
            openflags=str(args.get("openflags") or "o_direct"),
            timeout_s=int(args.get("timeout_s") or 600),
        )
        ok = bool(res.get("ok"))
        return ToolResult(ok=ok, output=json.dumps(res, ensure_ascii=False, indent=2), data=res)

    registry.register(
        ToolSpec(
            name="run_vdbench",
            description=(
                "运行内置 vdbench 压测指定挂载目录（如 NFS/Posix/SSD），支持自动生成配置（w写/r读/rw混合/wr先写后读）"
                "或指定已有 .vdb/.cfg 文件，自动解析 IOPS、MB/s、延迟与存储瓶颈线索。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "test_dir": {"type": "string", "description": "要压测的挂载目录（如 /mnt/fs1 或 /data/outputs/vdb_test）"},
                    "config_path": {"type": "string", "description": "可选：直接使用已有 vdbench 配置文件路径"},
                    "mode": {"type": "string", "description": "压测模式：w(写) | r(读) | rw(混合) | wr(先写后读，默认 wr)"},
                    "elapsed": {"type": "integer", "description": "每阶段压测秒数（默认 30，快速摸底建议 30-60）"},
                    "warmup": {"type": "integer", "description": "预热秒数（默认 5）"},
                    "threads": {"type": "integer", "description": "并发线程数（默认 32，大压测可用 64/128）"},
                    "xfersize": {"type": "string", "description": "IO 块大小（默认 64k，可选 4k/64k/256k/1m）"},
                    "width": {"type": "integer", "description": "目录宽度（默认 64，全量 UCM 口径 4096）"},
                    "file_size": {"type": "string", "description": "单文件大小（默认 8M）"},
                    "openflags": {"type": "string", "description": "打开标志（默认 o_direct，传 none 则走 Page Cache）"},
                },
            },
            handler=_tool_run_vdbench,
            read_only=False,
        )
    )

    def _tool_analyze_vdbench(args: dict[str, Any]) -> ToolResult:
        from .vdbench import parse_vdbench_config, parse_vdbench_summary

        cfg = config_provider()
        raw_path = str(args.get("path") or "").strip()
        raw_cfg = str(args.get("config_path") or "").strip()

        target: Path | None = None
        if raw_path:
            target = Path(raw_path).expanduser().resolve()
        else:
            vdb_root = cfg.report_dir / "diagnostics" / "vdbench"
            if vdb_root.is_dir():
                runs = sorted([p for p in vdb_root.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)
                if runs:
                    target = runs[0]

        if target is None or not target.exists():
            return ToolResult(ok=False, output="未找到 vdbench 结果目录或文件，请先传 path 或运行 run_vdbench。")

        result_data: dict[str, Any] = {"target": str(target)}
        summary_file: Path | None = None
        cfg_file: Path | None = Path(raw_cfg).expanduser().resolve() if raw_cfg else None

        if target.is_file():
            if target.suffix.lower() in {".vdb", ".cfg"}:
                cfg_file = target
            else:
                summary_file = target
        else:
            for candidate in (
                target / "output" / "summary.html",
                target / "summary.html",
                target / "output" / "totals.html",
                target / "totals.html",
                target / "vdbench.log",
            ):
                if candidate.is_file():
                    summary_file = candidate
                    break
            if cfg_file is None:
                for c in (target / "workload.vdb", target / "test_conf.vdb"):
                    if c.is_file():
                        cfg_file = c
                        break

        if cfg_file and cfg_file.is_file():
            cfg_txt = cfg_file.read_text(encoding="utf-8", errors="replace")
            result_data["config_file"] = str(cfg_file)
            result_data["config_parsed"] = parse_vdbench_config(cfg_txt)
        if summary_file and summary_file.is_file():
            sum_txt = summary_file.read_text(encoding="utf-8", errors="replace")
            result_data["summary_file"] = str(summary_file)
            result_data["parsed"] = parse_vdbench_summary(sum_txt)

        if "config_parsed" not in result_data and "parsed" not in result_data:
            return ToolResult(ok=False, output=f"目录 {target} 中未找到 summary.html / totals.html / .vdb 文件。")
        return ToolResult(ok=True, output=json.dumps(result_data, ensure_ascii=False, indent=2), data=result_data)

    registry.register(
        ToolSpec(
            name="analyze_vdbench_result",
            description=(
                "读取并解析 vdbench 配置文件（.vdb/.cfg）与结果目录/summary.html/totals.html，"
                "统计吞吐(MB/s)、IOPS、平均/P95/最大延迟，并自动给出存储变慢的瓶颈诊断线索。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "vdbench 输出目录、summary.html 或 .vdb/.cfg 路径（留空自动取最近一次）"},
                    "config_path": {"type": "string", "description": "可选：额外指定对应的 vdbench 配置文件路径"},
                },
            },
            handler=_tool_analyze_vdbench,
            read_only=True,
        )
    )

    # 11. Opt-in shell/bash execution tool (DISABLED by default; requires explicit allow_bash=True)
    _DANGEROUS_CMD_PATTERNS = (
        re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$)"),
        re.compile(r"(?i)\bmkfs\b"),
        re.compile(r"(?i)\bdd\s+if="),
        re.compile(r"(?i)\b(shutdown|reboot|poweroff|halt|init\s+0)\b"),
        re.compile(r"(?i):\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
    )

    def _tool_run_bash(args: dict[str, Any]) -> ToolResult:
        cmd = str(args.get("command") or "").strip()
        if not cmd:
            return ToolResult(ok=False, output="command 不能为空")
        for pat in _DANGEROUS_CMD_PATTERNS:
            if pat.search(cmd):
                return ToolResult(ok=False, output=f"已拦截高危破坏性命令：{cmd}")
        timeout_s = max(1, min(int(args.get("timeout") or 15), 30))
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
        except subprocess.TimeoutExpired:
            return ToolResult(ok=False, output=f"命令执行超时（>{timeout_s}s）：{cmd}")
        except OSError as exc:
            return ToolResult(ok=False, output=f"命令执行失败：{exc}")
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        parts = [f"$ {cmd}", f"exit_code: {proc.returncode}"]
        if stdout:
            parts.append(f"--- stdout ---\n{stdout}")
        if stderr:
            parts.append(f"--- stderr ---\n{stderr}")
        return ToolResult(
            ok=(proc.returncode == 0),
            output="\n".join(parts),
            data={"command": cmd, "returncode": proc.returncode},
        )

    registry.register(
        ToolSpec(
            name="run_bash",
            description=(
                "在本机/容器内执行 Shell/Bash 排障命令（仅当用户手动开启 Bash 权限后可用；"
                "建议用于 curl/ping/dig/nc/ss/df/mount/ls 等诊断命令，超时上限 30s）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 Shell/Bash 命令"},
                    "timeout": {"type": "integer", "description": "超时秒数（默认 15，最大 30）"},
                },
                "required": ["command"],
            },
            handler=_tool_run_bash,
            read_only=False,
        )
    )

    return registry
