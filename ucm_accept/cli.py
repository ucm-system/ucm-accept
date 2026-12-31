from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import sys
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Any

from . import __version__
from .assetpack import import_asset_pack
from .assets import builtin_tokenizers, describe, find_assets_root, verify_manifest
from .compare import build_compare_html
from .config import Config, ConfigError, load_config
from .doctor import run_doctor
from .errors import UCMAcceptError
from .events import ProgressEvent
from .models import (
    ITEM_BY_KEY,
    ITEM_KEYS,
    STATUS_LABELS,
    STATUS_MARKS,
    AcceptanceReport,
    Status,
    human_duration,
)
from .report import export_pdf, render_report
from .service import AcceptanceService
from .utils import clean_user_path, find_latest_report, render_table, shorten

# Windows 控制台默认可能是 GBK；统一为 UTF-8，避免中文表格/✓ 输出异常。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass

_USE_COLOR = sys.stdout.isatty() and not bool(os.environ.get("NO_COLOR"))


def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


GREEN = lambda text: _c(text, "32")  # noqa: E731
RED = lambda text: _c(text, "31")  # noqa: E731
YELLOW = lambda text: _c(text, "33")  # noqa: E731
DIM = lambda text: _c(text, "2")  # noqa: E731
BOLD = lambda text: _c(text, "1")  # noqa: E731
CYAN = lambda text: _c(text, "36")  # noqa: E731


def _status_text(status: Status) -> str:
    return f"{STATUS_MARKS[status]} {STATUS_LABELS[status]}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ucm-accept",
        description="UCM 推理加速产品 · 客户现网验收工具（EvalScope 统一承载）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  ucm-accept                         # 交互式菜单（容器 / 堡垒机）\n"
            "  ucm-accept --all                   # 按 run.items 范围跑完并生成报告\n"
            "  ucm-accept --items perf,sla        # 只跑基础性能 + SLA\n"
            "  ucm-accept --item perf             # 只跑基础性能\n"
            "  ucm-accept --save-config my.yaml   # 保存当前生效配置，之后 --config my.yaml 复用\n"
            "  ucm-accept --gui                   # 启动浏览器 GUI\n"
            "  ucm-accept --doctor --probe        # 现场自检\n"
            "  ucm-accept --mock --fast --all     # 演示 / CI 虚跑\n"
        ),
    )
    parser.add_argument("--config", help="外部 config.yaml 路径")
    parser.add_argument("--outputs", help="报告输出根目录（默认 ./outputs）")
    parser.add_argument("--base-url", help="覆盖服务地址，例如 http://127.0.0.1:8801/v1")
    parser.add_argument("--model", help="覆盖模型名称")
    parser.add_argument("--api-key", help="覆盖 API Key")
    parser.add_argument("--tokenizer", help="覆盖 Tokenizer 路径或模型 ID")
    parser.add_argument("--assets-dir", help="指定离线资产包目录")
    parser.add_argument("--company", help="报告署名：客户/公司名称")
    parser.add_argument("--operator", help="报告署名：测试执行人")
    parser.add_argument("--title", help="覆盖验收报告标题")
    parser.add_argument("--hardware", help="交付环境备注：硬件/卡型（如 8x Ascend 910B）")
    parser.add_argument("--inference-engine", help="交付环境备注：推理框架与版本（如 vLLM 0.8.5）")
    parser.add_argument("--ucm-version", help="交付环境备注：UCM 版本与开关状态")
    parser.add_argument("--use-proxy", action="store_true", help="端点请求走系统代理（默认绕过代理）")
    parser.add_argument("--verify-ssl", action="store_true", help="启用 HTTPS 证书校验（默认允许内网自签）")
    parser.add_argument("--metrics-endpoints", help="覆盖 /metrics 采集地址（逗号分隔，PD 分离多节点用）")
    parser.add_argument("--no-metrics", action="store_true", help="关闭测试前后 HBM / 外部缓存命中率采集")
    parser.add_argument("--import-assets", help="导入并校验离线资源包（tar.xz / tar.gz / part-00 / 目录）后退出")
    parser.add_argument("--rerun-from", help="基于指定历史 run_id 补跑本次 --items 并合并生成新报告")
    parser.add_argument("--compare", help="非交互对比 2–5 份历史报告（逗号分隔 run_id 或 report.json 路径）后退出")
    parser.add_argument("--smoke", action="store_true", help="一键套用快速冒烟预设（小上下文 / 抽样 5 条 / Agent smoke）")
    parser.add_argument("--agent-variant", choices=["auto", "256k", "full", "1m"], help="指定 AgentX traces 变体（auto / 256k / full / 1m）")
    parser.add_argument("--force-smoke", action="store_true", help="AgentX 强制降级 smoke 模式（仅流程验证）")
    parser.add_argument("--item", choices=list(ITEM_KEYS), help="只执行单个测试项")
    parser.add_argument(
        "--items",
        help="只执行指定测试项，逗号分隔，可用编号或名称，例如 perf,sla 或 1,3",
    )
    parser.add_argument("--save-config", help="把当前生效配置另存为 YAML 后退出（API Key 不落盘）")
    parser.add_argument(
        "--scenario",
        help="多轮对话场景预设（来自 config multiturn.scenarios，支持 --item / --items / --all）",
    )
    parser.add_argument("--all", action="store_true", help="按配置 run.items 的范围顺序执行验收")
    parser.add_argument("--sla-mode", choices=["auto_tune"], help="覆盖 SLA 模式（当前仅支持 auto_tune）")
    parser.add_argument("--report", help="将本次 HTML 报告（或 --compare 对比报告）另存到指定路径")
    parser.add_argument("--bundle", nargs="?", const="AUTO", help="将本次验收目录（报告 + 原始数据）打包为 zip（可指定路径）")
    parser.add_argument("--pdf", action="store_true", help="同时导出 PDF（需 weasyprint 或 chromium）")
    parser.add_argument("--mock", action="store_true", help="使用模拟引擎（演示 / 虚跑，报告会标注）")
    parser.add_argument("--fast", action="store_true", help="模拟模式零延迟")
    parser.add_argument("--profile", choices=["nominal", "degraded"], default="nominal", help="模拟画像")
    parser.add_argument("--gui", action="store_true", help="启动浏览器 GUI（交互菜单 [G] 同效）")
    parser.add_argument("--host", default="127.0.0.1", help="GUI 监听地址")
    parser.add_argument("--port", type=int, default=0, help="GUI 端口，0 表示随机可用端口")
    parser.add_argument("--no-browser", action="store_true", help="GUI 启动时不自动打开浏览器")
    parser.add_argument("--doctor", action="store_true", help="执行现场环境自检")
    parser.add_argument("--probe", action="store_true", help="自检时探测服务连通性")
    parser.add_argument("--assistant", action="store_true", help="启动现网 AI 排障助手（CLI 交互对话，诊断网络/挂载/日志）")
    parser.add_argument("--ask", help="向 AI 排障助手单次提问并退出（例：--ask '为什么连不上服务'）")
    parser.add_argument("--image", action="append", default=[], help="附带本地图片给 AI 排障助手（可重复传多张）")
    parser.add_argument("--assistant-url", help="AI 排障助手独立推理地址（可选，避免压测期间干扰被测服务）")
    parser.add_argument("--assistant-model", help="AI 排障助手独立模型名（可选）")
    parser.add_argument("--assistant-api-key", help="AI 排障助手独立 API Key（可选）")
    parser.add_argument("--allow-bash", action="store_true", help="允许 AI 排障助手执行 Shell/Bash 命令（默认关闭）")
    parser.add_argument("--version", action="version", version=f"ucm-accept {__version__}")
    return parser


def _apply_args(config: Config, args: argparse.Namespace) -> Config:
    if args.outputs:
        config.set("app.report_dir", str(Path(clean_user_path(args.outputs)).expanduser()))
    if getattr(args, "assets_dir", None):
        config.set("app.assets_dir", clean_user_path(args.assets_dir))
    config.apply_endpoint(args.base_url, args.model, args.api_key)
    if getattr(args, "tokenizer", None):
        config.set("perf.tokenizer_path", clean_user_path(args.tokenizer))
    if getattr(args, "use_proxy", False):
        config.set("endpoint.no_proxy", False)
    if getattr(args, "verify_ssl", False):
        config.set("endpoint.verify_ssl", True)
    if getattr(args, "no_metrics", False):
        config.set("endpoint.metrics_enabled", False)
    if getattr(args, "metrics_endpoints", None):
        eps = [tok.strip() for tok in str(args.metrics_endpoints).replace("，", ",").split(",") if tok.strip()]
        config.set("endpoint.metrics_endpoints", eps)
    if getattr(args, "company", None):
        config.set("report.company", str(args.company).strip())
    if getattr(args, "operator", None):
        config.set("report.operator", str(args.operator).strip())
    if getattr(args, "title", None):
        config.set("report.title", str(args.title).strip())
    if getattr(args, "hardware", None):
        config.set("report.environment.hardware", str(args.hardware).strip())
    if getattr(args, "inference_engine", None):
        config.set("report.environment.inference_engine", str(args.inference_engine).strip())
    if getattr(args, "ucm_version", None):
        config.set("report.environment.ucm_version", str(args.ucm_version).strip())
    if args.sla_mode:
        config.set("sla.mode", args.sla_mode)
    if getattr(args, "smoke", False):
        _apply_smoke_preset(config)
    if getattr(args, "agent_variant", None):
        v = str(args.agent_variant).strip().lower()
        config.set("agent.dataset_variant", "full" if v == "1m" else v)
    if getattr(args, "force_smoke", False):
        config.set("agent.force_smoke", True)
    if args.scenario:
        presets = config.get("multiturn.scenarios", {}) or {}
        if args.scenario not in presets:
            known = "、".join(presets.keys())
            raise ConfigError(f"未知多轮对话场景：{args.scenario}（可选：{known}）")
        config.set("multiturn.scenario", args.scenario)
        config.set("multiturn.scenarios_selected", [args.scenario])
    return config


def _apply_smoke_preset(cfg: Config) -> None:
    """套用快速冒烟预设（与 GUI「快速冒烟」完全一致）。"""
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
        item["limit"] = 5
    cfg.set("accuracy.datasets", ds_cfg)
    cfg.set("agent.force_smoke", True)


def _create_run_bundle(run_dir: Path, destination: Path) -> Path:
    """把 run 目录整体打包为 zip（与 GUI /api/report/bundle 口径一致，跳过符号链接与临时目录）。"""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.suffix.lower() != ".zip":
        destination = destination.with_suffix(".zip")
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(run_dir.rglob("*")):
            if "_local_dataset" in file_path.parts or "_evalscope_cache" in file_path.parts:
                continue
            if file_path.is_file() and not file_path.is_symlink():
                zf.write(file_path, file_path.relative_to(run_dir.parent))
    return destination


def _parse_selection(text: str) -> list[str]:
    """把 1,3-5 / perf,sla 之类的输入解析为去重且有序的测试项列表。"""
    tokens = [token for token in re.split(r"[,，、\s]+", str(text).strip()) if token]
    if not tokens:
        raise ValueError("测试项选择不能为空，例如 1,3-5 或 perf,sla")
    picked: set[str] = set()
    for token in tokens:
        for part in _expand_range(token):
            if part.isdigit():
                index = int(part)
                if not 1 <= index <= len(ITEM_KEYS):
                    raise ValueError(f"测试项编号超出范围：{index}（有效 1-{len(ITEM_KEYS)}）")
                picked.add(ITEM_KEYS[index - 1])
            elif part.lower() in ITEM_KEYS:
                picked.add(part.lower())
            else:
                known = "、".join(f"{index + 1}={key}" for index, key in enumerate(ITEM_KEYS))
                raise ValueError(f"未知测试项：{part}（可用：{known}）")
    ordered = [key for key in ITEM_KEYS if key in picked]
    return ordered


def _expand_range(token: str) -> list[str]:
    match = re.fullmatch(r"(\d+)-(\d+)", token)
    if not match:
        return [token]
    start, end = int(match.group(1)), int(match.group(2))
    if start > end:
        raise ValueError(f"编号区间写反：{token}（应为 起始-结束）")
    return [str(value) for value in range(start, end + 1)]


def _progress_printer():
    last_shown = {"fraction": -1.0}

    def callback(event: ProgressEvent) -> None:
        prefix = f"[{event.overall * 100:5.1f}%]"
        if event.level == "start":
            print()
            print(BOLD(f"▶ {event.message}"))
        elif event.level == "success":
            print(GREEN(f"  ✓ {event.message}"))
        elif event.level == "warning":
            print(YELLOW(f"  ! {event.message}"))
        elif event.level == "error":
            print(RED(f"  ✗ {event.message}"))
        elif event.level == "command":
            print(DIM(f"  {prefix} {shorten(event.message, 180)}"))
        elif event.level == "progress":
            # 子进程心跳进度：按 5% 步进刷新，不刷屏
            if event.fraction - last_shown["fraction"] >= 0.05 or event.fraction >= 1.0:
                last_shown["fraction"] = event.fraction
                print(DIM(f"  {prefix} {shorten(event.step or event.message, 160)}"))
        else:
            if event.fraction - last_shown["fraction"] >= 0.2 or event.fraction >= 1.0:
                last_shown["fraction"] = event.fraction
                print(DIM(f"  {prefix} {shorten(event.message, 160)}"))
            elif event.message:
                print(DIM(f"  {prefix} {shorten(event.message, 160)}"))
        last_shown["fraction"] = max(last_shown["fraction"], event.fraction)

    return callback


def _print_report_summary(report: AcceptanceReport, report_path: Path | None = None) -> None:
    print()
    print(BOLD("=" * 74))
    color = {"通过": GREEN, "有条件通过": YELLOW, "不通过": RED}.get(report.conclusion, DIM)
    print(BOLD("验收结论：") + color(report.conclusion))
    for reason in report.reasons:
        print(f"  · {reason}")
    print(BOLD("=" * 74))
    rows = []
    for key in ITEM_KEYS:
        item = report.items.get(key)
        if not item:
            rows.append([str(ITEM_KEYS.index(key) + 1), ITEM_BY_KEY[key].name, "○ 待执行", "—", "—"])
            continue
        rows.append(
            [
                str(ITEM_KEYS.index(key) + 1),
                item.name,
                _status_text(item.status),
                human_duration(item.duration_s) if item.finished_at else "—",
                shorten(item.summary or item.error or "—", 64),
            ]
        )
    print(
        render_table(
            ["#", "测试项", "状态", "耗时", "结论摘要"],
            rows,
            aligns=["center", "left", "center", "right", "left"],
            max_width=64,
        )
    )
    if report_path:
        print(f"报告：{report_path}")
        print(f"原始数据：{report.output_dir}")
    print()


def _exit_code(report: AcceptanceReport | None) -> int:
    if report is None:
        return 3
    return {"通过": 0, "有条件通过": 0, "不通过": 2, "未完成": 3}.get(report.conclusion, 3)


def _save_extra(report_path: Path | None, args: argparse.Namespace) -> None:
    if not report_path or not report_path.exists():
        return
    target = None
    if args.report:
        destination = Path(args.report).expanduser()
        if destination.is_dir() or args.report.endswith(("/", "\\")):
            destination = destination / "report.html"
        if destination.suffix.lower() not in {".html", ".htm"}:
            destination = destination.with_suffix(".html")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(report_path, destination)
        target = destination
        print(f"HTML 报告已另存：{target}")
    if getattr(args, "bundle", None):
        run_dir = report_path.parent
        if args.bundle == "AUTO":
            bundle_dest = run_dir.parent.parent / f"ucm-accept-run-{run_dir.name}.zip"
        else:
            bundle_dest = Path(clean_user_path(args.bundle)).expanduser()
            if bundle_dest.is_dir() or str(args.bundle).endswith(("/", "\\")):
                bundle_dest = bundle_dest / f"ucm-accept-run-{run_dir.name}.zip"
        try:
            bundled = _create_run_bundle(run_dir, bundle_dest)
            print(f"验收包（zip）已导出：{bundled}")
        except OSError as exc:
            print(YELLOW(f"打包 zip 失败：{exc}"))
    if args.pdf:
        html_source = target or report_path
        try:
            pdf = export_pdf(html_source)
            print(f"PDF 报告已导出：{pdf}")
        except Exception as exc:  # noqa: BLE001
            print(YELLOW(f"PDF 导出失败：{exc}"))
            print(DIM("可使用浏览器打开 HTML 后打印为 PDF。"))


def _doctor(config: Config, args: argparse.Namespace) -> int:
    print(BOLD("UCM 验收工具 · 现场自检"))
    print(DIM(f"配置：{config.source or '内置默认配置'}"))
    results = run_doctor(config, probe=args.probe, mock=args.mock)
    marks = {"ok": GREEN("✓ 通过"), "warn": YELLOW("! 关注"), "fail": RED("✗ 失败"), "skip": DIM("– 跳过")}
    rows = [[item.name, marks.get(item.status, item.status), item.detail, item.hint] for item in results]
    print(
        render_table(
            ["检查项", "状态", "说明", "建议"],
            rows,
            aligns=["left", "left", "left", "left"],
            max_width=60,
        )
    )
    failures = sum(1 for item in results if item.status == "fail")
    warnings = sum(1 for item in results if item.status == "warn")
    if failures:
        print(RED(f"自检发现 {failures} 项失败、{warnings} 项需关注。"))
        return 1
    print(GREEN(f"自检通过（{warnings} 项需关注）。"))
    return 0


def _run_noninteractive(service: AcceptanceService, args: argparse.Namespace) -> int:
    progress = _progress_printer()
    item_status: Status | None = None
    try:
        if args.items and args.item:
            print(RED("--item 与 --items 不能同时使用"))
            return 2
        if args.all or args.items:
            keys = _parse_selection(args.items) if args.items else None
            report = service.run_all(
                progress=progress,
                keys=keys,
                merge_from_run_id=getattr(args, "rerun_from", None) or None,
            )
        elif getattr(args, "rerun_from", None):
            report = service.run_all(
                progress=progress,
                keys=[args.item],
                merge_from_run_id=args.rerun_from,
            )
            item = report.items.get(args.item)
            if item is not None:
                item_status = item.status
                print(f"单项补跑合并结果：{item.name} · {STATUS_LABELS[item.status]}")
        else:
            item = service.run_item(
                args.item,
                scenario=args.scenario if args.item == "multiturn" else None,
                progress=progress,
            )
            item_status = item.status
            report = service.current_report()
            if report is None:
                raise UCMAcceptError("未生成验收报告")
            print(f"单项结果：{item.name} · {STATUS_LABELS[item.status]}")
    except KeyboardInterrupt:
        service.cancel()
        service.shutdown(timeout=10.0)
        print(YELLOW("\n已中断验收。报告与原始数据已保存到输出目录。"))
        return 130
    except UCMAcceptError as exc:
        print(RED(f"执行失败：{exc}"))
        return 3

    report_path = service.report_path()
    _print_report_summary(report, report_path)
    _save_extra(report_path, args)
    if item_status is not None and not args.all:
        if item_status in {Status.PASSED, Status.WARNING}:
            return 0
        return 2 if item_status == Status.FAILED else 3
    return _exit_code(report)


def _list_runs(service: AcceptanceService) -> list[tuple[str, Path, Path]]:
    """历史验收列表：(run_id, report.json, report.html)，新到旧。"""
    root = service.outputs_root / "runs"
    runs: list[tuple[str, Path, Path]] = []
    if not root.is_dir():
        return runs
    for run_dir in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
        report_json = run_dir / "report.json"
        if report_json.is_file():
            runs.append((run_dir.name, report_json, run_dir / "report.html"))
    return runs


def _print_menu(service: AcceptanceService) -> None:
    mode = "模拟演示（不产生真实请求）" if service.mode == "mock" else "EvalScope 实机"
    hub = find_assets_root(service.config.get("app.assets_dir") or None)
    assets_hint = "未配置（离线能力受限，可用 [P] 导入）" if hub is None else describe(hub)
    runs = _list_runs(service)
    scope = "、".join(str(ITEM_BY_KEY[key].short) for key in service.config.run_items())
    width = 62
    print()
    print(BOLD("=" * width))
    print(BOLD(f" UCM 推理加速验收工具 (CLI)  v{__version__}"))
    print(BOLD("=" * width))
    print(f" 引擎: {CYAN(mode)}    范围: {scope}")
    print(f" 服务: {service.config.get('endpoint.base_url')}    模型: {service.config.get('endpoint.model')}")
    print(f" 资产包: {assets_hint}")
    print(f" 输出: {service.outputs_root}（历史报告 {len(runs)} 份）")
    print(DIM("-" * width))
    for key in ITEM_KEYS:
        meta = ITEM_BY_KEY[key]
        print(f" [{meta.order}] {meta.name:<14}{DIM(meta.eta)}")
    print(DIM("-" * width))
    print(" 执行  [编号] 跑单项/组合（如 1,3-5）  [A] 执行所选范围  [M] 补跑并合并  [T] 选择范围")
    print(" 配置  [C] 每项测试配置  [S] 服务/模型/指标/署名  [P] 资产包导入与校验")
    print(" 结果  [R] 最近报告  [L] 历史对比  [E] 导出 HTML/PDF/打包")
    print(" 工具  [D] 环境自检  [H] AI 排障助手  [G] 打开 GUI（浏览器版）  [Q] 退出")
    print(DIM("-" * width))


def _show_latest(service: AcceptanceService) -> None:
    path = find_latest_report(service.outputs_root)
    if not path:
        print(YELLOW("暂无可查看的报告。"))
        return
    try:
        report = AcceptanceReport.load_json(path)
    except Exception as exc:  # noqa: BLE001
        print(RED(f"读取报告失败：{exc}"))
        return
    _print_report_summary(report, path.with_suffix(".html") if path.suffix == ".json" else path)


_STDIN_EOF = False


def _prompt(text: str, default: str = "") -> str:
    global _STDIN_EOF
    prompt = f"{text}" + (f"（默认 {default}）" if default else "") + "："
    try:
        value = input(prompt).strip()
    except EOFError:
        _STDIN_EOF = True  # 管道/无 stdin：菜单循环据此优雅退出，避免无限刷屏
        return default
    return value or default


def _prompt_int(text: str, default: int) -> int:
    raw = _prompt(text, str(default))
    try:
        return int(raw)
    except ValueError:
        print(YELLOW(f"输入「{raw}」不是整数，保留默认 {default}。"))
        return default


def _parse_numbers(text: str, upper: int, least: int = 1) -> list[int]:
    """把 1,3-5 之类的编号输入解析为有序去重列表（1-based）。"""
    tokens = [token for token in re.split(r"[,，、\s]+", str(text).strip()) if token]
    if not tokens:
        raise ValueError("选择不能为空")
    picked: set[int] = set()
    for token in tokens:
        match = re.fullmatch(r"(\d+)-(\d+)", token)
        if match:
            start, end = int(match.group(1)), int(match.group(2))
            if start > end:
                raise ValueError(f"编号区间写反：{token}")
            picked.update(range(start, end + 1))
        elif token.isdigit():
            picked.add(int(token))
        else:
            raise ValueError(f"无法识别的选择：{token}")
    ordered = sorted(value for value in picked if 1 <= value <= upper)
    if len(ordered) < least:
        raise ValueError(f"至少选择 {least} 项")
    return ordered


# ---------------------------------------------------------------- 配置子菜单


def _config_menu(service: AcceptanceService) -> None:
    editors = {"1": _config_perf, "2": _config_multiturn, "3": _config_sla,
               "4": _config_accuracy, "5": _config_agent}
    while True:
        cfg = service.config
        print(BOLD("\n── 每项测试配置（回车保留现值）──"))
        groups = cfg.get("perf.groups", []) or []
        if groups:
            perf_desc = "；".join("并发" + "/".join(str(v) for v in g.get("parallel") or []) for g in groups)
        else:
            perf_desc = "未配置"
        print(f" [1] 基础性能   {perf_desc} · 数据集 {cfg.get('perf.dataset')}")
        presets = cfg.get("multiturn.scenarios", {}) or {}
        selected = cfg.get("multiturn.scenarios_selected", []) or []
        if not selected and cfg.get("multiturn.scenario"):
            selected = [str(cfg.get("multiturn.scenario"))]
        sel_label = "、".join(
            str((presets.get(key) or {}).get("label", key)) for key in selected
        ) or "未选择"
        print(f" [2] 多轮对话   {sel_label} · 会话 {cfg.get('multiturn.conversations')}"
              f" · 并行 {cfg.get('multiturn.parallel')}"
              f" · 轮次 {cfg.get('multiturn.min_turns') or '不限'}-{cfg.get('multiturn.max_turns') or '不限'}")
        print(f" [3] SLA        {cfg.get('sla.mode')} · 输入 {cfg.get('sla.input_length')}"
              f" / 输出 {cfg.get('sla.output_tokens')}"
              f" · 并发 {cfg.get('sla.auto_tune.lower')}-{cfg.get('sla.auto_tune.upper')}")
        datasets = cfg.get("accuracy.datasets", {}) or {}
        enabled = sum(1 for item in datasets.values() if item.get("enabled", True))
        print(f" [4] 精度       {enabled}/{len(datasets)} 个数据集 · runs {cfg.get('accuracy.runs')}"
              f" · 并发 {cfg.get('accuracy.eval_batch_size', 16)}")
        print(f" [5] Agent      context {cfg.get('agent.context_required')}"
              f" · 时长 {int(cfg.get('agent.duration_s') or 900) // 60}min"
              f" · {cfg.get('agent.dataset_variant', 'auto')}")
        print(" [F] 一键快速冒烟预设（小上下文 / 抽样 5 条 / Agent smoke）")
        print(" [R] 恢复标准验收默认配置")
        print(" [W] 保存当前配置为 YAML")
        print(" [B] 返回")
        choice = _prompt("选择", "B").upper()
        if choice == "B":
            return
        if choice == "F":
            _apply_smoke_preset(cfg)
            print(GREEN("已应用「快速冒烟」预设。"))
            continue
        if choice == "R":
            fresh = load_config(cfg.source)
            # 保留当前服务端点与资产包目录，仅重置测试项默认口径
            for keep in ("endpoint", "app.assets_dir", "app.report_dir", "perf.tokenizer_path", "report"):
                val = cfg.get(keep)
                if val is not None:
                    fresh.set(keep, val)
            service.replace_config(fresh)
            print(GREEN("已恢复「标准验收」默认配置（服务端点与报告署名已保留）。"))
            continue
        if choice == "W":
            raw_path = _prompt("保存路径", "./ucm-accept.user.yaml")
            target = clean_user_path(raw_path) or "./ucm-accept.user.yaml"
            try:
                saved = cfg.save(target)
                print(GREEN(f"配置已保存：{saved}（API Key 未落盘）"))
            except (OSError, ConfigError) as exc:
                print(RED(f"保存失败：{exc}"))
            continue
        editor = editors.get(choice)
        if editor is None:
            print(YELLOW("无效选择，请输入 1-5 / F / R / W 或 B。"))
            continue
        editor(service)


def _edit_perf_group(base: dict, title: str) -> dict | None:
    print(BOLD(f"\n── {title} ──"))
    parallel_raw = _prompt(
        "并发档位（逗号分隔，如 8,16,32）",
        ",".join(str(v) for v in base.get("parallel") or [8]),
    )
    try:
        parallel_values = [int(v) for v in re.split(r"[,，\s]+", parallel_raw) if v.strip()]
        if not parallel_values or any(v <= 0 for v in parallel_values):
            raise ValueError
    except ValueError:
        print(RED(f"并发档位格式错误：{parallel_raw}（需为正整数，如 8,16,32）"))
        return None
    number = _prompt_int("每并发点请求数", int(base.get("number") or 64))
    input_tokens = _prompt_int("输入 tokens", int(base.get("input") or 65536))
    output_tokens = _prompt_int("输出 tokens", int(base.get("output") or 512))
    ratio = _prompt_int("前缀命中率 %（0-100）", int(round(float(base.get("prefix_ratio") or 0.9) * 100)))
    prefix_count = _prompt_int("前缀种数", int(base.get("prefix_count") or 32))
    return {
        "parallel": parallel_values,
        "number": max(1, number),
        "input": max(1, input_tokens),
        "output": max(1, output_tokens),
        "prefix_ratio": max(0.0, min(1.0, ratio / 100)),
        "prefix_count": max(1, prefix_count),
    }


def _config_perf(service: AcceptanceService) -> None:
    cfg = service.config
    while True:
        groups = [dict(g) for g in (cfg.get("perf.groups", []) or [])]
        if not groups:
            groups = [{
                "parallel": list(cfg.get("perf.parallel", [8]) or [8]),
                "number": int(cfg.get("perf.number", 64) or 64),
                "input": int(cfg.get("perf.max_prompt_length", 65536) or 65536),
                "output": int(cfg.get("perf.max_tokens", 512) or 512),
                "prefix_ratio": float(cfg.get("defaults.hit_rate", 0.9) or 0.9),
                "prefix_count": int(cfg.get("perf.prefix_count", 32) or 32),
            }]
        print(BOLD("\n── 基础性能（多组压测）──"))
        for idx, g in enumerate(groups, 1):
            p_str = ",".join(str(v) for v in (g.get("parallel") or []))
            ratio_pct = int(round(float(g.get("prefix_ratio") or 0) * 100))
            print(
                f" [{idx}] 并发 [{p_str}] · 请求 {g.get('number')} · 输入 {g.get('input')} → "
                f"输出 {g.get('output')} · 命中 {ratio_pct}% · 前缀种数 {g.get('prefix_count', 32)}"
            )
        print(
            f" 全局：数据集 {cfg.get('perf.dataset', 'random')} · 预热 {cfg.get('perf.warmup_num', 0)} · "
            f"超时 {cfg.get('perf.request_timeout_s', 21600)}s"
        )
        print(" 操作：[编号] 编辑该组  [+] 新增一组  [-编号] 删除组  [G] 全局参数  [B] 返回")
        action = _prompt("选择", "B").strip()
        if action.upper() == "B":
            return
        if action == "+":
            new_group = _edit_perf_group(groups[-1], f"新增第 {len(groups) + 1} 组")
            if new_group is not None:
                groups.append(new_group)
                cfg.set("perf.groups", groups)
                print(GREEN(f"已新增第 {len(groups)} 组"))
        elif action.startswith("-") and action[1:].isdigit():
            idx = int(action[1:])
            if len(groups) <= 1:
                print(RED("至少需保留 1 组压测数据"))
            elif 1 <= idx <= len(groups):
                groups.pop(idx - 1)
                cfg.set("perf.groups", groups)
                print(GREEN(f"已删除第 {idx} 组（剩余 {len(groups)} 组）"))
            else:
                print(RED(f"组编号超出范围：{idx}"))
        elif action.upper() == "G":
            warmup = _prompt_int("预热请求数", int(cfg.get("perf.warmup_num") or 0))
            dataset = _prompt("数据集", str(cfg.get("perf.dataset") or "random"))
            timeout = _prompt_int("单次压测总超时（秒）", int(cfg.get("perf.request_timeout_s", 21600) or 21600))
            cfg.set("perf.dataset", dataset.strip() or "random")
            cfg.set("perf.warmup_num", max(0, warmup))
            cfg.set("perf.request_timeout_s", max(60, timeout))
            print(GREEN("全局性能参数已更新"))
        elif action.isdigit() and 1 <= int(action) <= len(groups):
            idx = int(action)
            updated = _edit_perf_group(groups[idx - 1], f"编辑第 {idx} 组")
            if updated is not None:
                groups[idx - 1] = updated
                cfg.set("perf.groups", groups)
                print(GREEN(f"第 {idx} 组已更新"))
        else:
            print(YELLOW("无效选择。"))


def _config_multiturn(service: AcceptanceService) -> None:
    cfg = service.config
    print(BOLD("\n── 多轮对话 ──"))
    presets = cfg.get("multiturn.scenarios", {}) or {}
    raw_selected = cfg.get("multiturn.scenarios_selected", []) or []
    if not raw_selected and cfg.get("multiturn.scenario"):
        raw_selected = [str(cfg.get("multiturn.scenario"))]
    selected = set(raw_selected)
    keys = list(presets.keys())
    for index, (key, item) in enumerate(presets.items(), 1):
        mark = GREEN("✓") if key in selected else DIM("○")
        print(f" [{index}] {mark} {item.get('label', key)}")
    text = _prompt("启用场景编号（如 1,3；all=全部；回车保持）", "")
    if text:
        try:
            if text.strip().lower() == "all":
                chosen = set(keys)
            else:
                chosen = {keys[i - 1] for i in _parse_numbers(text, len(keys))}
        except ValueError as exc:
            print(RED(str(exc)))
            return
        cfg.set("multiturn.scenarios_selected", [key for key in keys if key in chosen])
    prev_conv = int(cfg.get("multiturn.conversations", 12) or 12)
    conversations = _prompt_int("会话组数", prev_conv)
    parallel = _prompt_int("并发会话", int(cfg.get("multiturn.parallel", 4) or 4))
    min_turns = _prompt_int("最少轮数（0 = 不限）", int(cfg.get("multiturn.min_turns") or 0))
    max_turns = _prompt_int("最多轮数（0 = 不限）", int(cfg.get("multiturn.max_turns") or 0))
    if min_turns > 0 and max_turns > 0 and min_turns > max_turns:
        print(RED("最少轮数不能大于最多轮数"))
        return
    cfg.set("multiturn.conversations", max(1, conversations))
    if conversations != prev_conv:
        cfg.set("multiturn.conversations_override", True)
    cfg.set("multiturn.parallel", max(1, parallel))
    cfg.set("multiturn.min_turns", None if min_turns <= 0 else min_turns)
    cfg.set("multiturn.max_turns", None if max_turns <= 0 else max_turns)
    print(GREEN("多轮对话配置已更新"))


def _prompt_optional_float(text: str, current: float | None) -> float | None:
    default_str = f"{current:g}" if current not in (None, "", 0) else "留空"
    raw = _prompt(f"{text}（0=取消该档；回车保留）", default_str).strip()
    if raw == default_str:
        return current
    if raw in {"", "0", "none", "null", "留空"}:
        return None
    try:
        val = float(raw)
        if val <= 0:
            return None
        return val
    except ValueError:
        print(YELLOW(f"输入「{raw}」不是数字，保留现值 {default_str}。"))
        return current


def _config_sla(service: AcceptanceService) -> None:
    cfg = service.config
    print(BOLD("\n── SLA 自动调优 ──"))
    input_len = _prompt_int("输入长度（tokens）", int(cfg.get("sla.input_length") or 65536))
    output = _prompt_int("输出 tokens", int(cfg.get("sla.output_tokens") or 512))
    ratio = _prompt_int("前缀命中率 %", int(round(float(cfg.get("sla.prefix_ratio") or 0.9) * 100)))
    prefix_count = _prompt_int("前缀种数", int(cfg.get("sla.prefix_count") or 8))
    lower = _prompt_int("调优下限并发", int(cfg.get("sla.auto_tune.lower") or 2))
    upper = _prompt_int("调优上限并发", int(cfg.get("sla.auto_tune.upper") or 256))
    if lower <= 0 or upper <= 0 or lower > upper:
        print(RED("调优并发区间非法：需满足 0 < 下限 <= 上限"))
        return
    thresholds = dict(cfg.get("sla.thresholds", {}) or {})
    avg_ttft = _prompt_optional_float("TTFT avg 阈值（秒）", thresholds.get("avg_ttft_s"))
    avg_tpot = _prompt_optional_float("TPOT avg 阈值（毫秒）", thresholds.get("avg_tpot_ms"))
    p99_ttft = _prompt_optional_float("TTFT P99 阈值（秒）", thresholds.get("p99_ttft_s"))
    p99_tpot = _prompt_optional_float("TPOT P99 阈值（毫秒）", thresholds.get("p99_tpot_ms"))
    if not any(v for v in (avg_ttft, avg_tpot, p99_ttft, p99_tpot)):
        print(RED("SLA 至少需要配置一档达标阈值"))
        return
    cfg.set("sla.mode", "auto_tune")
    cfg.set("sla.input_length", max(1, input_len))
    cfg.set("sla.output_tokens", max(1, output))
    cfg.set("sla.prefix_ratio", max(0.0, min(1.0, ratio / 100)))
    cfg.set("sla.prefix_count", max(1, prefix_count))
    cfg.set("sla.auto_tune.lower", lower)
    cfg.set("sla.auto_tune.upper", upper)
    cfg.set("sla.target.concurrency", upper)
    cfg.set("sla.thresholds.avg_ttft_s", avg_ttft)
    cfg.set("sla.thresholds.avg_tpot_ms", avg_tpot)
    cfg.set("sla.thresholds.p99_ttft_s", p99_ttft)
    cfg.set("sla.thresholds.p99_tpot_ms", p99_tpot)
    print(GREEN("SLA 配置已更新（判定完全由 EvalScope --sla-auto-tune 原生执行）"))


def _config_accuracy(service: AcceptanceService) -> None:
    cfg = service.config
    print(BOLD("\n── 精度 ──"))
    datasets = cfg.get("accuracy.datasets", {}) or {}
    keys = list(datasets.keys())
    for index, (key, item) in enumerate(datasets.items(), 1):
        mark = GREEN("✓") if item.get("enabled", True) else DIM("○")
        lim_str = f" · {item['limit']} 条" if item.get("limit") else ""
        print(f" [{index}] {mark} {item.get('label', key)}（{item.get('dataset', key)}{lim_str}）")
    text = _prompt("启用数据集编号（如 1,2,4；all=全部；回车保持）", "")
    if text:
        try:
            if text.strip().lower() == "all":
                chosen = set(keys)
            else:
                chosen = {keys[i - 1] for i in _parse_numbers(text, len(keys))}
        except ValueError as exc:
            print(RED(str(exc)))
            return
        for key, item in datasets.items():
            item["enabled"] = key in chosen
        cfg.set("accuracy.datasets", datasets)
    runs = _prompt_int("执行轮数（KVCache 一致性判定需 ≥2）", int(cfg.get("accuracy.runs") or 2))
    batch_size = _prompt_int("并发请求数（--eval-batch-size）", int(cfg.get("accuracy.eval_batch_size", 16) or 16))
    existing_limits = {item.get("limit") for item in datasets.values() if item.get("limit")}
    cur_limit = next(iter(existing_limits)) if len(existing_limits) == 1 else 0
    limit = _prompt_int("每数据集样本上限（0 = 全量）", int(cur_limit or 0))
    cfg.set("accuracy.runs", max(1, runs))
    cfg.set("accuracy.eval_batch_size", max(1, batch_size))
    datasets = cfg.get("accuracy.datasets", {}) or {}
    if limit > 0 or (cur_limit > 0 and limit == 0):
        for item in datasets.values():
            if limit > 0:
                item["limit"] = limit
            else:
                item.pop("limit", None)
        cfg.set("accuracy.datasets", datasets)
    print(GREEN("精度配置已更新（判定由 EvalScope 原生执行）"))


def _config_agent(service: AcceptanceService) -> None:
    from .assets import find_sdk_snapshot

    cfg = service.config
    print(BOLD("\n── Agent（AgentX）──"))
    hub = find_assets_root(cfg.get("app.assets_dir") or None)
    avail = {
        "256k": bool(hub and find_sdk_snapshot(hub, "evalscope/cc-traces-weka-062126-256k")),
        "full": bool(hub and find_sdk_snapshot(hub, "evalscope/cc-traces-weka-062126")),
    }
    print(
        f"  资产包 traces：256k(≤256K)={'已内置' if avail['256k'] else '缺失'} / "
        f"full(1M全量)={'已内置' if avail['full'] else '缺失'}"
    )
    context = _prompt_int("目标上下文窗口（tokens，256K=262144 / 1M=1048576）", int(cfg.get("agent.context_required") or 262144))
    duration = _prompt_int("benchmark 时长（分钟，EvalScope 要求 ≥15）",
                           int(cfg.get("agent.duration_s") or 900) // 60)
    variant = _prompt(
        "traces 变体（auto 按长度 / 256k / full 或 1m）",
        str(cfg.get("agent.dataset_variant") or "auto"),
    ).strip().lower()
    if variant == "1m":
        variant = "full"
    if variant not in {"auto", "256k", "full"}:
        print(YELLOW(f"未知变体「{variant}」，保留 auto"))
        variant = "auto"
    smoke_raw = _prompt(
        "强制降级 smoke 模式（y/N）",
        "y" if cfg.get("agent.force_smoke", False) else "N",
    ).strip().lower()
    parallel = _prompt_int("并发", int(cfg.get("agent.parallel") or 4))
    cur_ds_path = str(cfg.get("agent.dataset_path") or "")
    ds_path_raw = _prompt("自定义本地 traces 路径（clear=自动从资产包发现；回车保持）", cur_ds_path or "自动")
    if ds_path_raw.strip().lower() in {"clear", "自动"}:
        ds_path = ""
    elif ds_path_raw == cur_ds_path:
        ds_path = cur_ds_path
    else:
        ds_path = clean_user_path(ds_path_raw)
    workers = _prompt(
        "WEKA 重建并发 worker（auto / 1-64）",
        str(cfg.get("agent.weka_parallel_workers") or "auto"),
    ).strip() or "auto"
    mem_enforce_raw = _prompt(
        "低内存强制拦截标准 256K（Y/n）",
        "Y" if cfg.get("agent.memory.enforce", True) else "n",
    ).strip().lower()
    cfg.set("agent.context_required", max(1, context))
    cfg.set("agent.duration_s", max(900, max(1, duration) * 60))
    cfg.set("agent.dataset_variant", variant)
    cfg.set("agent.force_smoke", smoke_raw in {"y", "yes", "1", "true"})
    cfg.set("agent.parallel", max(1, parallel))
    cfg.set("agent.dataset_path", ds_path)
    cfg.set("agent.weka_parallel_workers", workers)
    cfg.set("agent.memory.enforce", mem_enforce_raw not in {"n", "no", "0", "false"})
    print(GREEN("Agent 配置已更新（traces 与判定由 EvalScope 原生执行）"))


# ---------------------------------------------------------------- 服务 / Tokenizer


def _service_menu(service: AcceptanceService) -> None:
    cfg = service.config
    print(BOLD("\n── 服务、指标与报告署名 ──"))
    base_url = _prompt("服务地址", str(cfg.get("endpoint.base_url")))
    model = _prompt("模型名称", str(cfg.get("endpoint.model")))
    has_key = bool(cfg.get("endpoint.api_key"))
    api_key_raw = _prompt(
        "API Key（clear=清空；回车保持）",
        "已设置" if has_key else "",
    )
    api_key = None if api_key_raw == "已设置" else ("" if api_key_raw.lower() == "clear" else api_key_raw)
    no_proxy_raw = _prompt(
        "端点绕过系统代理（Y/n）",
        "Y" if cfg.get("endpoint.no_proxy", True) else "n",
    ).strip().lower()
    verify_ssl_raw = _prompt(
        "启用 HTTPS 证书校验（y/N）",
        "y" if cfg.get("endpoint.verify_ssl", False) else "N",
    ).strip().lower()
    metrics_raw = _prompt(
        "采集测试前后 HBM / 外部缓存命中率（Y/n）",
        "Y" if cfg.get("endpoint.metrics_enabled", True) else "n",
    ).strip().lower()
    cur_meps = ",".join(str(x) for x in (cfg.get("endpoint.metrics_endpoints", []) or []))
    meps_raw = _prompt(
        "自定义 /metrics 端点（PD 分离多节点逗号分隔；clear=自动推导）",
        cur_meps or "自动",
    ).strip()
    if meps_raw.lower() in {"clear", "自动", ""}:
        metrics_endpoints: list[str] = []
    else:
        metrics_endpoints = [tok.strip() for tok in meps_raw.replace("，", ",").split(",") if tok.strip()]
    title = _prompt("报告标题", str(cfg.get("report.title", "UCM 推理加速产品验收报告") or ""))
    company = _prompt("客户/公司名称（可选）", str(cfg.get("report.company", "") or ""))
    operator = _prompt("测试执行人（可选）", str(cfg.get("report.operator", "") or ""))
    hardware = _prompt("硬件/卡型备注（可选，如 8x Ascend 910B）", str(cfg.get("report.environment.hardware", "") or ""))
    inf_engine = _prompt("推理框架备注（可选，如 vLLM 0.8.5）", str(cfg.get("report.environment.inference_engine", "") or ""))
    ucm_ver = _prompt("UCM 版本备注（可选）", str(cfg.get("report.environment.ucm_version", "") or ""))
    try:
        service.update_endpoint(base_url=base_url, model=model, api_key=api_key)
    except (UCMAcceptError, ConfigError) as exc:
        print(RED(str(exc)))
        return
    cfg.set("endpoint.no_proxy", no_proxy_raw not in {"n", "no", "0", "false"})
    cfg.set("endpoint.verify_ssl", verify_ssl_raw in {"y", "yes", "1", "true"})
    cfg.set("endpoint.metrics_enabled", metrics_raw not in {"n", "no", "0", "false"})
    cfg.set("endpoint.metrics_endpoints", metrics_endpoints)
    if title.strip():
        cfg.set("report.title", title.strip())
    cfg.set("report.company", company.strip())
    cfg.set("report.operator", operator.strip())
    cfg.set("report.environment.hardware", hardware.strip())
    cfg.set("report.environment.inference_engine", inf_engine.strip())
    cfg.set("report.environment.ucm_version", ucm_ver.strip())
    print(GREEN("服务、指标与署名配置已更新；下一项测试将开启新报告。"))
    if _prompt("立即测试服务连通性与缓存指标？(y/N)", "N").strip().lower() == "y":
        from .engine.base import Endpoint
        from .engine.chat import ChatClient
        from .metrics import probe_metrics_backend

        ep = Endpoint(
            base_url=str(cfg.get("endpoint.base_url")),
            model=str(cfg.get("endpoint.model")),
            api_key=str(cfg.get("endpoint.api_key", "") or ""),
            connect_timeout_s=float(cfg.get("endpoint.connect_timeout_s", 8)),
            verify_ssl=bool(cfg.get("endpoint.verify_ssl", False)),
            no_proxy=bool(cfg.get("endpoint.no_proxy", True)),
        )
        res = ChatClient(ep).probe()
        if res.connected:
            print(GREEN(f"  ✓ {res.message}") + (f"（{res.latency_ms:.0f} ms）" if res.latency_ms else ""))
            if cfg.get("endpoint.metrics_enabled", True):
                m_ok, _m_be, m_msg = probe_metrics_backend(
                    ep.base_url,
                    metrics_endpoints or None,
                    no_proxy=ep.no_proxy,
                    verify_ssl=ep.verify_ssl,
                )
                print((GREEN("  ✓ ") if m_ok else YELLOW("  ! ")) + m_msg)
        else:
            print(RED(f"  ✗ {res.message}") + (f"（{res.detail}）" if res.detail else ""))
    _tokenizer_menu(service)


def _tokenizer_menu(service: AcceptanceService) -> None:
    cfg = service.config
    hub = find_assets_root(cfg.get("app.assets_dir") or None)
    builtin = builtin_tokenizers(hub) if hub else []
    current = str(cfg.get("perf.tokenizer_path") or "")
    print(f"\n当前 tokenizer（perf / multiturn / sla / agent 必填）：{current or '（未配置）'}")
    if builtin:
        print(" 资产包内置：")
        for index, name in enumerate(builtin, 1):
            print(f"  [{index}] {name}")
    text = _prompt("选择编号 / 输入路径或 hub id（回车保持；q 取消）", "")
    if not text or text.lower() in {"q", "quit", "exit"}:
        return
    if text.isdigit() and builtin:
        number = int(text)
        if not (1 <= number <= len(builtin)):
            print(RED(f"编号超出范围：{number}（有效 1–{len(builtin)}）"))
            return
        path = str(hub / "tokenizers" / builtin[number - 1])
        cfg.set("perf.tokenizer_path", path)
        print(GREEN(f"tokenizer 已设为资产包内置：{path}"))
        return
    if text.lower() in {"0", "clear", "none"}:
        print(RED("perf / multiturn / sla / agent 测试必须配置 tokenizer，不允许清空。"))
        return
    cleaned_tok = clean_user_path(text)
    candidate = Path(cleaned_tok).expanduser()
    if candidate.exists():
        cfg.set("perf.tokenizer_path", str(candidate.resolve()))
    else:
        cfg.set("perf.tokenizer_path", cleaned_tok)  # hub id 形式，在线时由 evalscope 下载
    print(GREEN(f"tokenizer 已更新：{cfg.get('perf.tokenizer_path')}"))


# ---------------------------------------------------------------- 资产包


STAGE_LABELS = {"merge": "合并", "extract": "解压", "verify": "校验"}


def _print_pack_summary(summary: dict) -> None:
    if not summary:
        return
    from .assetpack import human_size

    print(f"  包生成时间：{summary.get('generated_at') or '未知'}")
    categories = summary.get("categories") or {}
    parts = []
    if categories.get("tokenizer"):
        parts.append(f"tokenizer {categories['tokenizer']} 个文件")
    if categories.get("dataset-cache"):
        parts.append(f"数据集缓存 {categories['dataset-cache']} 个文件")
    if categories.get("dataset"):
        parts.append(f"多轮预设 {categories['dataset']} 个文件")
    if categories.get("other"):
        parts.append(f"其他 {categories['other']} 个")
    parts.append(f"合计 {human_size(float(summary.get('total_size') or 0))}")
    print("  内容：" + "；".join(parts))
    tokenizers = summary.get("tokenizers") or []
    if tokenizers:
        head = "、".join(tokenizers[:5]) + ("…" if len(tokenizers) > 5 else "")
        print(f"  内置 tokenizer（{len(tokenizers)} 个）：{head}")


def _import_asset_pack(service: AcceptanceService) -> None:
    raw = _prompt("资源包路径（tar.xz / tar.gz / part-00 分卷 / 已解压目录）", "")
    if not raw:
        return

    def progress(stage: str, message: str) -> None:
        print(f"  [{STAGE_LABELS.get(stage, stage)}] {message}", flush=True)

    print(DIM("导入流程：合并分卷 → 解压 → SHA256 校验；大包约需几分钟，进度见下。"))
    try:
        result = import_asset_pack(service.config, raw, progress=progress)
    except (FileNotFoundError, ValueError, tarfile.TarError, OSError) as exc:
        print(RED(f"导入失败：{exc}"))
        return
    total, problems = result["total"], result["problems"]
    if problems:
        print(RED(f"校验失败：manifest {total} 项中 {len(problems)} 个问题："))
        for problem in problems[:10]:
            print(f"  · {problem}")
        if len(problems) > 10:
            print(f"  · … 其余 {len(problems) - 10} 个问题见完整输出")
        print(DIM("排查：分卷缺失或下载损坏时请重新下载后重导；目录被改动过时请恢复原始内容。"))
        return
    reused = "（检测到已导入过，秒级复用）" if result.get("reused") else ""
    print(GREEN(f"资产包已导入并校验通过（manifest {total} 项）：{result['hub']}{reused}"))
    _print_pack_summary(result.get("summary") or {})
    print(DIM(f"持久化方式：export UCM_ASSETS_DIR={result['hub']}"))


def _assets_menu(service: AcceptanceService) -> None:
    full_hash = False
    while True:
        hub = find_assets_root(service.config.get("app.assets_dir") or None)
        print(BOLD("\n── 资产包 ──"))
        print(f" 当前：{describe(hub)}")
        if hub:
            total, problems = verify_manifest(hub, check_hash=full_hash)
            full_hash = False
            if problems:
                print(YELLOW(f" 校验：manifest {total} 项，发现 {len(problems)} 个问题："))
                for problem in problems:
                    print(f"   · {problem}")
            else:
                print(GREEN(f" 校验：manifest {total} 项全部完整"))
            toks = builtin_tokenizers(hub)
            head = "、".join(toks[:4]) + ("…" if len(toks) > 4 else "")
            print(f" 内置 tokenizer：{len(toks)} 个" + (f"（{head}）" if toks else ""))
        print(" [1] 导入资源包（tar.xz / tar.gz / part-00 分卷 / 目录）")
        print(" [2] 完整 SHA256 深度校验")
        print(" [3] 设置 Tokenizer（内置列表 / 自定义）")
        print(" [B] 返回")
        choice = _prompt("选择", "B").upper()
        if choice == "B":
            return
        if choice == "1":
            _import_asset_pack(service)
        elif choice == "2":
            full_hash = True
            continue
        elif choice == "3":
            _tokenizer_menu(service)
        else:
            print(YELLOW("无效选择，请输入 1-3 或 B。"))


# ---------------------------------------------------------------- 结果


def _compare_menu(service: AcceptanceService) -> None:
    runs = _list_runs(service)
    if len(runs) < 2:
        print(YELLOW("历史报告不足 2 份，先完成几次验收再来对比。"))
        return
    print(BOLD("\n── 历史验收 ──"))
    for index, (run_id, report_json, _html) in enumerate(runs[:12], 1):
        try:
            conclusion = AcceptanceReport.load_json(report_json).conclusion
        except Exception:  # noqa: BLE001
            conclusion = "?"
        print(f" [{index}] {run_id}   {conclusion}")
    text = _prompt("选择 2-5 份对比（如 1,2,3；回车返回）", "")
    if not text:
        return
    try:
        picks = _parse_numbers(text, min(len(runs), 12), least=2)
    except ValueError as exc:
        print(RED(str(exc)))
        return
    entries = [{"label": runs[i - 1][0], "report": AcceptanceReport.load_json(runs[i - 1][1])}
               for i in picks[:5]]
    target = service.outputs_root / f"compare-{time.strftime('%Y%m%d_%H%M%S')}.html"
    target.write_text(build_compare_html(entries), encoding="utf-8")
    print(GREEN(f"对比报告已生成：{target}"))


def _export_menu(service: AcceptanceService) -> None:
    runs = _list_runs(service)
    if not runs:
        print(YELLOW("暂无验收报告可导出。"))
        return
    if len(runs) > 1:
        print(BOLD("\n── 选择要导出的验收 ──"))
        for idx, (rid, rj, _rh) in enumerate(runs[:10], 1):
            try:
                con = AcceptanceReport.load_json(rj).conclusion
            except Exception:  # noqa: BLE001
                con = "?"
            print(f" [{idx}] {rid}   {con}")
        pick_idx = _prompt_int("选择编号（默认最新 1）", 1)
        if not 1 <= pick_idx <= min(len(runs), 10):
            print(RED("编号超出范围"))
            return
        run_id, report_json, report_html = runs[pick_idx - 1]
    else:
        run_id, report_json, report_html = runs[0]
    print(f"\n导出目标：{run_id}")
    print(" [1] HTML 另存   [2] 导出 PDF   [3] 打包 zip（报告+原始数据）   [B] 返回")
    choice = _prompt("选择", "B").upper()
    if choice == "1":
        raw_t = _prompt("另存为", str(service.outputs_root / f"export-{run_id}.html"))
        target = Path(clean_user_path(raw_t)).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        if not report_html.exists():
            rep = AcceptanceReport.load_json(report_json)
            report_html.write_text(render_report(rep, report_dir=report_json.parent), encoding="utf-8")
        shutil.copyfile(report_html, target)
        print(GREEN(f"已导出：{target}"))
    elif choice == "2":
        try:
            html_source = report_html
            if not html_source.exists():
                rep = AcceptanceReport.load_json(report_json)
                html_source = report_json.with_name("report.html")
                html_source.write_text(render_report(rep, report_dir=report_json.parent), encoding="utf-8")
            print(GREEN(f"已导出：{export_pdf(html_source)}"))
        except Exception as exc:  # noqa: BLE001
            print(YELLOW(f"PDF 导出失败：{exc}"))
            print(DIM("需要 weasyprint 或 chromium（pip install '.[pdf]'）。"))
    elif choice == "3":
        raw_z = _prompt("打包输出路径", str(service.outputs_root / f"ucm-accept-run-{run_id}.zip"))
        bundled = _create_run_bundle(report_json.parent, Path(clean_user_path(raw_z)).expanduser())
        print(GREEN(f"已打包：{bundled}"))


def _rerun_merge_menu(service: AcceptanceService, progress) -> None:
    runs = _list_runs(service)
    if not runs:
        print(YELLOW("暂无历史报告可补跑合并。"))
        return
    print(BOLD("\n── 基于历史报告补跑并合并 ──"))
    for idx, (rid, rj, _rh) in enumerate(runs[:10], 1):
        try:
            rep = AcceptanceReport.load_json(rj)
            con = rep.conclusion
        except Exception:  # noqa: BLE001
            con = "?"
        print(f" [{idx}] {rid}   {con}")
    pick = _prompt_int("选择基准报告编号（默认最新 1）", 1)
    if not 1 <= pick <= min(len(runs), 10):
        print(RED("编号超出范围"))
        return
    base_id, base_json, _ = runs[pick - 1]
    try:
        base_rep = AcceptanceReport.load_json(base_json)
    except Exception as exc:  # noqa: BLE001
        print(RED(f"读取基准报告失败：{exc}"))
        return
    suggested = [
        k for k in base_rep.selected_keys()
        if (k not in base_rep.items) or base_rep.items[k].status in {Status.FAILED, Status.PENDING, Status.SKIPPED}
    ]
    default_sel = ",".join(suggested) if suggested else ",".join(base_rep.selected_keys())
    sel_raw = _prompt("输入要补跑的测试项（如 1,4 / perf,accuracy）", default_sel)
    try:
        keys = _parse_selection(sel_raw)
    except ValueError as exc:
        print(RED(str(exc)))
        return
    try:
        report = service.run_all(keys=keys, progress=progress, merge_from_run_id=base_id)
        if report is not None:
            _print_report_summary(report, service.report_path())
    except UCMAcceptError as exc:
        print(RED(f"补跑失败：{exc}"))


# ---------------------------------------------------------------- Assistant (Diagnostic Harness)


def _build_assistant_override(config: Config, args: argparse.Namespace):
    from .engine.base import Endpoint
    from .harness.context import endpoint_from_config

    url = getattr(args, "assistant_url", None) or os.environ.get("UCM_ASSISTANT_BASE_URL", "")
    model = getattr(args, "assistant_model", None) or os.environ.get("UCM_ASSISTANT_MODEL", "")
    key = getattr(args, "assistant_api_key", None) or os.environ.get("UCM_ASSISTANT_API_KEY", "")
    if not url and not model:
        return None
    base = endpoint_from_config(config)
    return Endpoint(
        base_url=(url or base.base_url).strip(),
        model=(model or base.model).strip(),
        api_key=(key if key else base.api_key),
        timeout_s=base.timeout_s,
        connect_timeout_s=base.connect_timeout_s,
        no_proxy=base.no_proxy,
        verify_ssl=base.verify_ssl,
    )


def _try_rich():
    """Return rich primitives if installed, else None (zero hard dependency)."""
    try:
        from rich.console import Console
        from rich.live import Live
        from rich.markdown import Markdown
        from rich.panel import Panel
        from rich.table import Table

        return Console, Live, Markdown, Panel, Table
    except ImportError:
        return None


def _run_assistant_cli(
    config: Config,
    args: argparse.Namespace,
    *,
    is_mock: bool = False,
) -> int:
    from .engine.chat import ChatClient
    from .harness import DiagnosticHarness, load_image_attachment

    override_ep = _build_assistant_override(config, args)
    assist_service = AcceptanceService(
        config,
        mode="mock" if is_mock else "live",
        mock_profile=getattr(args, "profile", "nominal") or "nominal",
        mock_delay_ms=0 if getattr(args, "fast", False) else None,
    )
    harness = DiagnosticHarness(
        lambda: assist_service.config,
        is_running_provider=lambda: bool(assist_service.running),
        service_provider=lambda: assist_service,
        override_endpoint=override_ep,
        mock_mode=is_mock,
        allow_bash=bool(getattr(args, "allow_bash", False)),
    )

    rich_mods = _try_rich()
    console = rich_mods[0]() if rich_mods is not None else None
    use_rich_live = bool(rich_mods is not None and sys.stdout.isatty())

    stream_state: dict[str, Any] = {"streamed": False, "buf": "", "live": None}

    def _stop_live() -> None:
        live = stream_state.get("live")
        if live is not None:
            try:
                live.stop()
            except Exception:  # noqa: BLE001
                pass
            stream_state["live"] = None
        stream_state["buf"] = ""

    def _on_event(ev: dict[str, Any]) -> None:
        etype = ev.get("type")
        if etype == "tool_start":
            _stop_live()
            if stream_state["streamed"] and not use_rich_live:
                print()
                stream_state["streamed"] = False
            if console is not None:
                console.print(f"  [dim]⏳ [工具 #{ev.get('step')}] 正在执行 [cyan]{ev.get('tool')}[/cyan] ...[/dim]")
            else:
                print(DIM(f"  [工具 #{ev.get('step')}] 正在执行 {ev.get('tool')} ..."), flush=True)
        elif etype == "tool_done":
            tr = ev.get("trace") or {}
            ok = bool(tr.get("ok"))
            if console is not None:
                mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
                console.print(f"  {mark} [bold]{tr.get('tool')}[/bold] [dim]({tr.get('duration_ms')}ms)[/dim]")
            else:
                mark = GREEN("✓") if ok else RED("✗")
                print(DIM(f"  {mark} {tr.get('tool')} ({tr.get('duration_ms')}ms)"), flush=True)
        elif etype == "delta":
            chunk = str(ev.get("content", ""))
            if not chunk:
                return
            stream_state["streamed"] = True
            if use_rich_live and rich_mods is not None and console is not None:
                _, LiveCls, MarkdownCls, _, _ = rich_mods
                stream_state["buf"] += chunk
                if stream_state["live"] is None:
                    live = LiveCls(
                        MarkdownCls(stream_state["buf"]),
                        console=console,
                        refresh_per_second=15,
                        vertical_overflow="visible",
                    )
                    live.start()
                    stream_state["live"] = live
                else:
                    stream_state["live"].update(MarkdownCls(stream_state["buf"]))
            else:
                if not stream_state["buf"]:
                    print()
                stream_state["buf"] += chunk
                print(chunk, end="", flush=True)

    def _print_final_markdown(text: str) -> None:
        if rich_mods is not None and console is not None:
            _, _, MarkdownCls, _, _ = rich_mods
            console.print()
            console.print(MarkdownCls(text))
        else:
            print("\n" + text)

    def _print_tools_table() -> None:
        active = harness.active_tool_names()
        specs = harness.registry.describe_all()
        if rich_mods is not None and console is not None:
            _, _, _, _, TableCls = rich_mods
            tbl = TableCls(title="内置排障与验收工具", show_lines=False)
            tbl.add_column("工具名", style="cyan", no_wrap=True)
            tbl.add_column("状态", no_wrap=True)
            tbl.add_column("类型", no_wrap=True)
            tbl.add_column("说明")
            for s in specs:
                name = s["name"]
                status = "[green]✓ 启用[/green]" if name in active else "[yellow]✗ 关闭[/yellow]"
                kind = "只读" if s["read_only"] else ("高危 Shell" if name == "run_bash" else "受控执行")
                tbl.add_row(name, status, kind, s["description"][:70])
            console.print(tbl)
        else:
            print(BOLD("\n── 内置排障与验收工具 ──"))
            for s in specs:
                name = s["name"]
                mark = GREEN("✓") if name in active else YELLOW("✗")
                print(f"  {mark} {name:<28} {DIM(s['description'][:60])}")

    def _print_help() -> None:
        lines = [
            "/doctor            一键巡检网络 + 存储挂载 + 最近日志",
            "/probe             检测当前模型连通性与 Tool Calling 支持",
            "/tools             查看所有内置工具及启用状态",
            "/bash \\[on|off]    切换允许执行 Shell/Bash 命令权限（默认关闭）"
            if rich_mods is not None
            else "/bash [on|off]     切换允许执行 Shell/Bash 命令权限（默认关闭）",
            "/image <路径>      附带本地截图（将在下一条提问一并发送）",
            "/export            导出当前排障对话为 Markdown 记录",
            "/new               开启全新排障对话（清空上下文）",
            "/reset             清空当前对话上下文",
            "/exit              退出排障助手",
        ]
        if rich_mods is not None and console is not None:
            _, _, _, PanelCls, _ = rich_mods
            console.print(PanelCls("\n".join(lines), title="可用斜杠命令", border_style="cyan"))
        else:
            print(BOLD("\n── 可用斜杠命令 ──"))
            for ln in lines:
                print(f"  {ln}")

    def _run_probe_cmd() -> None:
        ep = harness.active_endpoint()
        if not ep.base_url or not ep.model:
            print(YELLOW("尚未配置服务地址或模型名。"))
            return
        if is_mock:
            print(GREEN(f"✓ 模拟模式连通（{ep.model}） · 工具调用可用"))
            return
        client = ChatClient(ep)
        res = client.probe()
        if not res.connected:
            print(RED(f"✗ {res.message}"))
            return
        lat = f" ({res.latency_ms:.1f}ms)" if res.latency_ms is not None else ""
        tc_ok, tc_msg = client.probe_tool_calling()
        tc_note = GREEN("工具调用可用") if tc_ok else YELLOW(f"不支持工具调用（将自动降级）：{tc_msg}")
        print(GREEN(f"✓ {res.message}{lat}") + " · " + tc_note)

    def _load_images(paths: list[str]) -> list[Any]:
        loaded = []
        for raw in paths:
            try:
                loaded.append(load_image_attachment(clean_user_path(raw)))
            except Exception as exc:  # noqa: BLE001
                print(RED(f"加载图片失败（{raw}）：{exc}"))
        return loaded

    initial_images = _load_images(list(getattr(args, "image", None) or []))
    ask_text = getattr(args, "ask", None)
    if ask_text:
        stream_state.update(streamed=False, buf="", live=None)
        turn = harness.run_turn(str(ask_text), images=initial_images, on_event=_on_event, stream=True)
        _stop_live()
        if turn.warning:
            print(YELLOW(f"\n⚠ {turn.warning}"))
        if turn.fallback_mode == "snapshot":
            print(DIM("\n（服务未开启 Tool Calling，已自动切换环境快照降级模式）"))
        if stream_state["streamed"]:
            if not use_rich_live:
                print()
        else:
            _print_final_markdown(turn.reply)
        return 0

    ep = harness.active_endpoint()
    bash_tag = "⚠ Bash 已开启" if harness.allow_bash else "只读安全模式（Bash 默认关闭）"
    mode_tag = " · 模拟模式" if is_mock else ""
    if rich_mods is not None and console is not None:
        _, _, _, PanelCls, _ = rich_mods
        header_txt = (
            f"[bold]端点：[/bold]{ep.base_url or '未配置'}   [bold]模型：[/bold][green]{ep.model or '未配置'}[/green]{mode_tag}\n"
            f"[bold]权限：[/bold]{bash_tag}   [bold]工具：[/bold]{len(harness.active_tool_names())}/{len(harness.registry.names())}\n"
            "[dim]命令：/help 帮助  /new 新对话  /doctor 巡检  /probe 测连通  /tools 工具  /bash on|off  /image <图>  /export 导出  /exit 退出[/dim]"
        )
        console.print(PanelCls(header_txt, title="UCM 现网 AI 排障助手 (CLI)", border_style="blue"))
    else:
        print(BOLD("\n── UCM 现网 AI 排障助手 (CLI) ──"))
        print(DIM(f"  端点：{ep.base_url or '未配置'}   模型：{ep.model or '未配置'}{mode_tag}   [{bash_tag}]"))
        print(DIM("  命令：/help 帮助  /new 新对话  /doctor 巡检  /probe 测连通  /tools 工具  /bash on|off  /image <图>  /export  /exit\n"))

    pending_images = list(initial_images)
    while True:
        try:
            prompt_prefix = f"[+{len(pending_images)}图] " if pending_images else ""
            raw = input(CYAN(f"排障> {prompt_prefix}")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not raw:
            continue
        low = raw.lower()
        if low in {"/exit", "/quit", "exit", "quit"}:
            return 0
        if low in {"/help", "/?"}:
            _print_help()
            continue
        if low == "/tools":
            _print_tools_table()
            continue
        if low == "/probe":
            _run_probe_cmd()
            continue
        if low == "/bash" or low.startswith("/bash "):
            arg = low[5:].strip()
            if arg in {"on", "1", "true", "enable"}:
                harness.allow_bash = True
            elif arg in {"off", "0", "false", "disable"}:
                harness.allow_bash = False
            else:
                harness.allow_bash = not harness.allow_bash
            print(
                YELLOW("⚠ 已开启 Bash 命令执行权限（已拦截高危破坏指令，单次超时 ≤30s）。")
                if harness.allow_bash
                else GREEN("✓ 已关闭 Bash 命令执行权限（恢复默认只读安全模式）。")
            )
            continue
        if low in {"/new", "/reset"}:
            harness.reset()
            pending_images.clear()
            print(GREEN("已开启全新排障对话。" if low == "/new" else "对话上下文已清空。"))
            continue
        if low == "/doctor":
            snap, _ = harness.collect_preflight_snapshot(on_event=_on_event)
            print("\n" + snap + "\n")
            continue
        if low == "/export":
            try:
                dest = harness.export_conversation()
                print(GREEN(f"排障记录已导出：{dest}"))
            except Exception as exc:  # noqa: BLE001
                print(RED(f"导出失败：{exc}"))
            continue
        if low.startswith("/image "):
            img_path = raw[7:].strip()
            loaded = _load_images([img_path])
            if loaded:
                pending_images.extend(loaded)
                print(GREEN(f"已附带图片：{loaded[0].name}（将在下一条提问一并发送）"))
            continue

        stream_state.update(streamed=False, buf="", live=None)
        turn = harness.run_turn(raw, images=pending_images or None, on_event=_on_event, stream=True)
        _stop_live()
        pending_images.clear()
        if turn.warning:
            print(YELLOW(f"\n⚠ {turn.warning}"))
        if turn.fallback_mode == "snapshot":
            print(DIM("\n（服务未开启 Tool Calling，已自动切换环境快照降级模式）"))
        if stream_state["streamed"]:
            if not use_rich_live:
                print("\n")
            else:
                print()
        else:
            _print_final_markdown(turn.reply)
            print()


# ---------------------------------------------------------------- GUI


def _launch_gui(service: AcceptanceService, args: argparse.Namespace) -> None:
    from .webapp import main as web_main

    print(BOLD("\n启动浏览器 GUI（Ctrl+C 返回菜单）…"))
    print(DIM(f"  地址：http://{args.host}:{args.port or '随机端口'}"))
    print(DIM("  GUI 与 CLI 共用同一配置与输出目录；菜单内 [Q] 之外的改动会同步生效。"))
    try:
        web_main(
            config=service.config,
            mode=service.mode,
            mock_profile=args.profile,
            mock_delay_ms=0 if args.fast else None,
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
        )
    except KeyboardInterrupt:
        pass
    print(GREEN("GUI 已退出，返回菜单。"))


def _interactive(service: AcceptanceService, args: argparse.Namespace) -> int:
    progress = _progress_printer()
    while True:
        if _STDIN_EOF:
            print(DIM("stdin 已结束（管道/重定向），交互菜单退出。用 --items 非交互执行或重新打开终端。"))
            return 0
        _print_menu(service)
        try:
            choice = input("请选择: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not choice:
            continue
        normalized = choice.upper()
        if normalized == "Q":
            return 0
        looks_like_selection = bool(re.search(r"\d", choice)) or any(
            token in choice.lower() for token in ITEM_KEYS
        )
        if normalized == "A" or looks_like_selection:
            if normalized == "A":
                keys = service.config.run_items()
            else:
                try:
                    keys = _parse_selection(choice)
                except ValueError as exc:
                    print(RED(str(exc)))
                    continue
            names = "、".join(ITEM_BY_KEY[k].name for k in keys)
            print(BOLD("\n── 执行确认 ──"))
            print(f"  服务：{service.config.get('endpoint.base_url')}  模型：{service.config.get('endpoint.model')}")
            print(f"  Tokenizer：{service.config.get('perf.tokenizer_path') or '未配置'}")
            print(f"  范围：{names}")
            if "accuracy" in keys:
                print(f"  精度并发：{service.config.get('accuracy.eval_batch_size', 16)} · 轮数：{service.config.get('accuracy.runs', 2)}")
            confirm = _prompt("确认开始执行？(Y/n)", "Y").strip().lower()
            if confirm in {"n", "no"}:
                print(DIM("已取消启动。"))
                continue
            try:
                report = service.run_all(keys=keys, progress=progress)
                if report is not None:
                    _print_report_summary(report, service.report_path())
            except KeyboardInterrupt:
                service.cancel()
                service.shutdown(timeout=10.0)
                report = service.current_report()
                _print_report_summary(report, service.report_path())
                print(YELLOW("\n已中断当前验收。报告与原始数据已保存到输出目录。"))
            except UCMAcceptError as exc:
                print(RED(f"执行失败：{exc}"))
                if "EvalScope" in str(exc):
                    print(DIM("提示：可先运行 [D] 自检；演示可用 --mock --fast。"))
            except Exception as exc:  # noqa: BLE001
                print(RED(f"执行失败：{exc}"))
            try:
                input(DIM("按回车返回菜单…"))
            except EOFError:
                return 0
        elif normalized == "M":
            _rerun_merge_menu(service, progress)
        elif normalized == "T":
            current = "、".join(ITEM_BY_KEY[k].short for k in service.config.run_items())
            print(DIM(f"当前范围：{current}"))
            text = _prompt("输入要执行的测试项（如 1,3-5 / perf,sla；回车保持不变）", "")
            if not text:
                continue
            try:
                keys = _parse_selection(text)
            except ValueError as exc:
                print(RED(str(exc)))
                continue
            service.config.set("run.items", keys)
            print(GREEN("验收范围已更新：" + "、".join(ITEM_BY_KEY[key].name for key in keys)))
        elif normalized == "C":
            _config_menu(service)
        elif normalized == "S":
            _service_menu(service)
        elif normalized == "P":
            _assets_menu(service)
        elif normalized == "R":
            _show_latest(service)
        elif normalized == "L":
            _compare_menu(service)
        elif normalized == "E":
            _export_menu(service)
        elif normalized == "D":
            probe = _prompt("探测服务连通性 y/N", "N").lower() == "y"
            _doctor(service.config, argparse.Namespace(mock=service.mode == "mock", probe=probe))
        elif normalized == "H":
            _run_assistant_cli(service.config, args, is_mock=(service.mode == "mock"))
        elif normalized == "G":
            _launch_gui(service, args)
        else:
            print(YELLOW("无效选择，请输入 1-5 / A / M / T / C / S / P / R / L / E / D / H / G / Q。"))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pre_overrides: dict[str, Any] = {}
    if getattr(args, "assets_dir", None):
        pre_overrides.setdefault("app", {})["assets_dir"] = clean_user_path(args.assets_dir)
    if getattr(args, "outputs", None):
        pre_overrides.setdefault("app", {})["report_dir"] = str(Path(clean_user_path(args.outputs)).expanduser())
    skip_strict_validate = bool(
        getattr(args, "import_assets", None)
        or getattr(args, "compare", None)
        or getattr(args, "doctor", False)
        or getattr(args, "assistant", False)
        or getattr(args, "ask", None)
    )
    try:
        config = load_config(args.config, overrides=pre_overrides or None, validate=False)
        config = _apply_args(config, args)
        if getattr(args, "items", None):
            try:
                config.set("run.items", _parse_selection(args.items))
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
        if not skip_strict_validate:
            if getattr(args, "item", None):
                # 单项执行时仅按该项校验，避免被未运行项配置阻断，同时保留原 run.items 口径
                tmp_cfg = config.clone()
                tmp_cfg.set("run.items", [args.item])
                tmp_cfg.validate()
            else:
                config.validate()
    except ConfigError as exc:
        print(RED(f"配置错误：{exc}"))
        return 1
    except Exception as exc:  # noqa: BLE001
        print(RED(f"加载配置失败：{exc}"))
        return 1

    if getattr(args, "import_assets", None):
        def _progress(stage: str, message: str) -> None:
            print(f"  [{STAGE_LABELS.get(stage, stage)}] {message}", flush=True)
        try:
            res = import_asset_pack(config, args.import_assets, progress=_progress)
        except Exception as exc:  # noqa: BLE001
            print(RED(f"导入失败：{exc}"))
            return 1
        if res["problems"]:
            print(RED(f"校验失败：manifest {res['total']} 项中 {len(res['problems'])} 个问题"))
            for problem in res["problems"][:10]:
                print(f"  · {problem}")
            return 1
        print(GREEN(f"资产包已导入并校验通过（manifest {res['total']} 项）：{res['hub']}"))
        _print_pack_summary(res.get("summary") or {})
        return 0

    if getattr(args, "compare", None):
        tokens = [t.strip() for t in re.split(r"[,，\s]+", str(args.compare).strip()) if t.strip()]
        if not 2 <= len(tokens) <= 5:
            print(RED("--compare 需要提供 2–5 个 run_id 或 report.json 路径（逗号分隔）"))
            return 1
        entries = []
        for tok in tokens:
            cleaned = clean_user_path(tok)
            candidate = Path(cleaned).expanduser()
            if candidate.is_dir():
                candidate = candidate / "report.json"
            if not candidate.is_file():
                candidate = config.report_dir / "runs" / cleaned / "report.json"
            if not candidate.is_file():
                print(RED(f"找不到报告：{tok}"))
                return 1
            try:
                rep = AcceptanceReport.load_json(candidate)
            except Exception as exc:  # noqa: BLE001
                print(RED(f"读取报告失败（{tok}）：{exc}"))
                return 1
            label = rep.config_snapshot.get("report", {}).get("company") or rep.run_id
            if any(e["label"] == label for e in entries):
                label = rep.run_id
            entries.append({"label": label, "report": rep})
        dest = (
            Path(clean_user_path(args.report)).expanduser()
            if args.report
            else (config.report_dir / f"compare-{time.strftime('%Y%m%d_%H%M%S')}.html")
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(build_compare_html(entries), encoding="utf-8")
        print(GREEN(f"对比报告已生成：{dest}"))
        return 0

    if args.save_config:
        try:
            target = config.save(args.save_config)
            print(GREEN(f"配置已保存：{target}"))
            print(DIM(f"下次使用：ucm-accept --config {target}"))
            return 0
        except OSError as exc:
            print(RED(f"保存配置失败：{exc}"))
            return 1

    if args.doctor:
        return _doctor(config, args)
    if getattr(args, "assistant", False) or getattr(args, "ask", None):
        return _run_assistant_cli(config, args, is_mock=bool(args.mock))
    if args.gui:
        from .webapp import main as web_main

        return web_main(
            config=config,
            mode="mock" if args.mock else "live",
            mock_profile=args.profile,
            mock_delay_ms=0 if args.fast else None,
            host=args.host,
            port=args.port,
            open_browser=not args.no_browser,
        )

    if not (args.all or args.item or args.items):
        if not sys.stdin.isatty():
            parser.print_help()
            print(RED("\n非交互环境请使用 --all、--items 或 --item，或显式 --gui。"))
            return 2

    service = AcceptanceService(
        config,
        mode="mock" if args.mock else "live",
        mock_profile=args.profile,
        mock_delay_ms=0 if args.fast else None,
    )
    # SIGTERM（终端关闭 / kill）：停止当前任务、终止子进程并落盘报告
    def _graceful(signum: int, _frame: object) -> None:
        service.shutdown(timeout=10.0)
        print(YELLOW("\n收到退出信号，验收已中断，报告与原始数据已保存到输出目录。"))
        raise SystemExit(130)

    for _sig in (signal.SIGTERM,):
        try:
            signal.signal(_sig, _graceful)
        except (ValueError, OSError):  # noqa: BLE001 - 非主线程等场景忽略
            pass

    if args.all or args.item or args.items:
        return _run_noninteractive(service, args)
    return _interactive(service, args)


if __name__ == "__main__":
    raise SystemExit(main())
