from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import assets as assets_hub
from .config import Config
from .engine.base import Endpoint
from .engine.chat import ChatClient
from .engine.evalscope_engine import probe_evalscope_version, resolve_evalscope_command
from .metrics import probe_metrics_backend
from .tokenizer import has_chat_template
from .utils import compare_versions, sha256_file


@dataclass
class CheckResult:
    name: str
    status: str  # ok | warn | fail | skip
    detail: str
    hint: str = ""


def _is_local_path(value: str) -> bool:
    """判断 tokenizer 字符串是否为本地路径（兼容 Windows 盘符路径如 D:\\...）。"""
    return (
        value.startswith(("/", "./", "../", ".\\", "..\\", "~"))
        or Path(value).is_absolute()
    )


def _ok(name: str, detail: str) -> CheckResult:
    return CheckResult(name, "ok", detail)


def _warn(name: str, detail: str, hint: str = "") -> CheckResult:
    return CheckResult(name, "warn", detail, hint)


def _fail(name: str, detail: str, hint: str = "") -> CheckResult:
    return CheckResult(name, "fail", detail, hint)


def _skip(name: str, detail: str) -> CheckResult:
    return CheckResult(name, "skip", detail)


def _manifest_checks(config: Config) -> list[CheckResult]:
    manifest_path = Path(__file__).resolve().parent / "resources" / "assets_manifest.json"
    if not manifest_path.exists():
        return [_warn("离线资产清单", "未找到 assets_manifest.json")]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [_fail("离线资产清单", f"无法读取：{exc}")]
    results: list[CheckResult] = []
    root = manifest_path.parent
    missing = 0
    mismatched = 0
    for asset in manifest.get("assets", []):
        path = root / asset.get("path", "")
        if not path.exists():
            missing += 1
            results.append(_fail("离线资产", f"缺失：{asset.get('path')}", "请重新构建离线包或补齐物料"))
            continue
        expected = asset.get("sha256")
        if expected:
            actual = sha256_file(path)
            if actual != expected:
                mismatched += 1
                results.append(_fail("离线资产", f"校验和不一致：{asset.get('path')}"))
    if not missing and not mismatched:
        results.append(_ok("离线资产", f"{len(manifest.get('assets', []))} 项内置资产完整"))
    return results


def _asset_hub_checks(config: Config, *, fast_manifest: bool = False) -> list[CheckResult]:
    """统一资产包检查：来源、manifest 校验、数据集缓存。"""
    configured = ""
    try:
        configured = str(config.get("app.assets_dir", "") or "")
    except Exception:  # noqa: BLE001 - 配置缺失时按未配置处理
        configured = ""
    hub = assets_hub.find_assets_root(configured or None)
    results: list[CheckResult] = []
    if hub is None:
        results.append(
            _warn(
                "资产包",
                "未发现统一资产包",
                "设置 UCM_ASSETS_DIR / app.assets_dir，或将 assets/ 放在可执行文件同级；"
                "内置多轮预设仍可用",
            )
        )
        results.extend(_manifest_checks(config))
        return results
    results.append(_ok("资产包", assets_hub.describe(hub)))
    total, problems = assets_hub.verify_manifest(hub, check_hash=not fast_manifest)
    if total == 0 and problems:
        results.append(_warn("资产包清单", problems[0], "用 scripts/prepare_assets.py 生成 manifest.json"))
    elif problems:
        for problem in problems:
            results.append(_fail("资产包校验", problem, "重新执行 scripts/prepare_assets.py 或补齐物料"))
        results.append(
            _warn(
                "资产包清单",
                f"共 {total} 项，仅展示前 {len(problems)} 个问题（遇到上限后提前停止）",
                "修复以上问题后再次运行 --doctor 复核",
            )
        )
    else:
        label = (
            f"{total} 项资产快速完整性校验通过（文件与体积一致）"
            if fast_manifest
            else f"{total} 项资产 SHA256 校验通过"
        )
        results.append(_ok("资产包清单", label))
    cache = assets_hub.cache_env(hub)
    if cache:
        detail = "；".join(f"{var}={Path(path)}" for var, path in cache.items())
        results.append(_ok("数据集缓存", detail))
    else:
        results.append(
            _warn(
                "数据集缓存",
                "资产包内无 evalscope-cache / modelscope-cache",
                "精度与 Agent 数据集需在构建机预热后放入；否则 evalscope 首次运行会尝试联网下载",
            )
        )
    # 离线 AgentX traces 快照就绪情况（256k = ≤256K 版，full = 1M 全量版）
    trace_repos = {
        "256k (≤256K)": "evalscope/cc-traces-weka-062126-256k",
        "full (1M 全量)": "evalscope/cc-traces-weka-062126",
    }
    found_variants = [
        name for name, repo in trace_repos.items() if assets_hub.find_sdk_snapshot(hub, repo)
    ]
    if found_variants:
        results.append(_ok("AgentX traces", f"已内置变体：{' / '.join(found_variants)}"))
    else:
        results.append(
            _warn(
                "AgentX traces",
                "资产包内未发现 AgentX traces 快照（256k / full 1M）",
                "离线运行 Agent 场景需提前导入含 AgentX traces 的资源包",
            )
        )
    # 精度数据集离线缓存就绪情况（优先 datasets/accuracy/<name>/ 物化镜像，其次 modelscope-cache 快照）
    if "accuracy" in config.run_items():
        missing_acc = []
        ready_acc = []
        for key, item in config.enabled_accuracy_datasets().items():
            ds_id = str(item.get("dataset", key))
            label = str(item.get("label", key))
            if assets_hub.find_accuracy_dataset_dir(hub, ds_id):
                ready_acc.append(label)
            else:
                missing_acc.append(label)
        if missing_acc:
            results.append(
                _warn(
                    "精度离线快照",
                    f"未发现本地镜像/快照：{'、'.join(missing_acc)}",
                    "离线环境跑精度测试需导入完整资产包，否则会尝试联网下载",
                )
            )
        else:
            results.append(_ok("精度离线快照", f"已就绪（{len(ready_acc)} 项：{'、'.join(ready_acc)}）"))
    # 多轮 ShareGPT 离线数据就绪情况
    if "multiturn" in config.run_items():
        mt_presets = config.get("multiturn.scenarios", {}) or {}
        missing_sg = []
        ready_sg = []
        for key, preset in mt_presets.items():
            ds_name = str(preset.get("dataset", "") or "")
            if ds_name in assets_hub.SHAREGPT_FILES:
                label = str(preset.get("label", key))
                if assets_hub.find_sharegpt_file(hub, ds_name):
                    ready_sg.append(label)
                else:
                    missing_sg.append(label)
        if missing_sg:
            results.append(
                _warn(
                    "多轮 ShareGPT 离线数据",
                    f"未发现离线文件：{'、'.join(missing_sg)}",
                    "离线运行 ShareGPT 场景需包含 swift/sharegpt 快照，否则会尝试联网下载",
                )
            )
        elif ready_sg:
            results.append(_ok("多轮 ShareGPT 离线数据", f"已就绪（{'、'.join(ready_sg)}）"))
    return results


def run_doctor(
    config: Config,
    *,
    probe: bool = False,
    mock: bool = False,
    fast_manifest: bool = False,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    version = sys.version_info
    if version >= (3, 10):
        results.append(_ok("Python", f"{version.major}.{version.minor}.{version.micro}"))
    else:
        results.append(_fail("Python", f"{version.major}.{version.minor}.{version.micro}", "需要 Python 3.10+"))

    try:
        config.validate()
        results.append(_ok("配置", str(config.source or "内置默认配置")))
    except Exception as exc:  # noqa: BLE001
        results.append(_fail("配置", str(exc)))

    report_dir = config.report_dir
    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=report_dir, prefix=".ucm-write-", delete=True):
            pass
        results.append(_ok("报告目录", f"{report_dir}（可写）"))
    except OSError as exc:
        results.append(_fail("报告目录", f"{report_dir} 不可写：{exc}"))

    if mock:
        results.append(_skip("EvalScope", "模拟模式不需要 EvalScope"))
    else:
        base_argv, source_label, bundled = resolve_evalscope_command(config)
        first = base_argv[0]
        resolved = "打包内置" if bundled else (first if Path(first).exists() else shutil.which(first))
        if resolved:
            results.append(_ok("EvalScope" if bundled else "EvalScope", f"{resolved}（{source_label}）"))
            version = probe_evalscope_version(base_argv)
            minimum = str(config.get("evalscope.min_version", "1.15.0"))
            if version:
                result = _ok("EvalScope 版本", f"{version}（{source_label}）")
                if compare_versions(version, minimum) < 0:
                    result = _warn(
                        "EvalScope 版本",
                        f"{version} 低于要求的 {minimum}",
                        "avg / P99 原生 SLA 参数与 --prefix-count 需要 EvalScope >= 1.15；"
                        "打包版已内置验证过的版本，源码运行请升级现场环境",
                    )
                results.append(result)
            elif bundled:
                results.append(
                    _fail("EvalScope 版本", "内置 EvalScope 无法读取版本号，打包产物可能不完整，请重新构建离线包")
                )
            else:
                results.append(_warn("EvalScope 版本", "无法读取版本号"))
        else:
            results.append(
                _fail(
                    "EvalScope",
                    f"未找到 {first}",
                    "请安装 evalscope，或在 config.yaml 中设置 evalscope.executable",
                )
            )

    gui_missing = [name for name in ("fastapi", "uvicorn")
                   if importlib.util.find_spec(name) is None]
    if gui_missing:
        results.append(_warn(
            "GUI 依赖", "未安装 " + "、".join(gui_missing),
            "CLI 不受影响；GUI 需 pip install 'ucm-accept[gui]'（gradio 已弃用）"))
    else:
        results.append(_ok("GUI 依赖", "fastapi / uvicorn 已安装"))

    results.extend(_asset_hub_checks(config, fast_manifest=fast_manifest))

    tokenizer = str(config.get("perf.tokenizer_path", "") or "").strip()
    hub = assets_hub.find_assets_root(str(config.get("app.assets_dir", "") or "") or None)
    needs_tokenizer = [k for k in config.run_items() if k in {"perf", "multiturn", "sla", "agent"}]
    if not tokenizer:
        if needs_tokenizer:
            results.append(
                _fail(
                    "Tokenizer",
                    "未配置 tokenizer（必填）",
                    f"已选 {'、'.join(needs_tokenizer)}，必须设置 perf.tokenizer_path 或选择资产包内置 tokenizer",
                )
            )
        else:
            results.append(_warn("Tokenizer", "未配置 tokenizer", "如后续启用性能/多轮/SLA/Agent 测试，此项必填"))
    elif _is_local_path(tokenizer):
        path = config.resolve_asset(tokenizer)
        if path.exists():
            results.append(_ok("Tokenizer", str(path)))
            if not has_chat_template(path):
                results.append(
                    _warn(
                        "Tokenizer 模板",
                        f"{path.name} 缺少 chat_template",
                        "运行时会在运行目录自动补充同族模板；重新构建资源包可固化补齐",
                    )
                )
        else:
            results.append(
                _fail(
                    "Tokenizer",
                    f"路径不存在：{path}",
                    "请检查 perf.tokenizer_path 或导入包含内置 tokenizer 的资产包",
                )
            )
    else:
        # 模型 ID 风格（如 Qwen/Qwen2.5-0.5B-Instruct）：先尝试从资产包按名称解析
        resolved = None
        if hub is not None:
            for name in (tokenizer.split("/")[-1], str(config.get("endpoint.model", "") or "")):
                if not name:
                    continue
                hit = assets_hub.resolve_in_hub(hub, name)
                if hit is not None and hit.is_dir():
                    resolved = hit
                    break
        if resolved is not None:
            results.append(_ok("Tokenizer", f"{resolved}（资产包自动解析：{tokenizer}）"))
            if not has_chat_template(resolved):
                results.append(
                    _warn(
                        "Tokenizer 模板",
                        f"{resolved.name} 缺少 chat_template",
                        "运行时会在运行目录自动补充同族模板；重新构建资源包可固化补齐",
                    )
                )
        else:
            results.append(_warn("Tokenizer", f"使用模型 ID：{tokenizer}", "离线环境需提前缓存或放入资产包 tokenizers/<模型名>/"))
    if hub is not None:
        missing_tpl = [
            name
            for name in assets_hub.builtin_tokenizers(hub)
            if not has_chat_template(hub / "tokenizers" / name)
        ]
        if missing_tpl:
            results.append(
                _warn(
                    "内置 tokenizer 模板",
                    f"{len(missing_tpl)} 个内置 tokenizer 缺少 chat_template：{'、'.join(missing_tpl[:5])}"
                    + ("…" if len(missing_tpl) > 5 else ""),
                    "运行时按同族模板自动兜底；建议用最新 scripts/fetch_datasets.py 重建资源包",
                )
            )
        elif assets_hub.builtin_tokenizers(hub):
            results.append(_ok("内置 tokenizer 模板", f"{len(assets_hub.builtin_tokenizers(hub))} 个均有 chat_template"))

    missing_prebuilt = []
    builtin_count = 0
    for key, preset in (config.get("multiturn.scenarios", {}) or {}).items():
        raw = preset.get("dataset_path", "")
        if not raw:
            builtin_count += 1  # 内置场景（shareGPT 等），随包预热
            continue
        path = config.resolve_asset(raw)
        if not path.exists():
            # 预构建数据由资产包提供（scripts/build_multiturn_assets.py 产物），
            # 纯源码/未导包环境缺失属预期，降级为提示而非失败
            missing_prebuilt.append(f"{key}:{path}")
    note = "；".join(missing_prebuilt) if missing_prebuilt else ""
    total = len(config.get("multiturn.scenarios", {}) or {})
    if missing_prebuilt:
        results.append(_warn(
            "多轮预设",
            f"{total} 个场景，{len(missing_prebuilt)} 个预构建数据缺失（{note}）",
            "预构建数据随资源包提供：导入资产包后可用；内置场景（shareGPT）不受影响",
        ))
    else:
        results.append(_ok("多轮预设", f"{total} 个场景数据可用（含 {builtin_count} 个内置）"))

    if probe and mock:
        results.append(_skip("服务连通", "模拟模式不探测真实服务"))
    elif probe:
        endpoint = Endpoint(
            base_url=str(config.get("endpoint.base_url")),
            model=str(config.get("endpoint.model")),
            api_key=str(config.get("endpoint.api_key", "") or ""),
            timeout_s=float(config.get("endpoint.timeout_s", 180)),
            connect_timeout_s=float(config.get("endpoint.connect_timeout_s", 8)),
            verify_ssl=bool(config.get("endpoint.verify_ssl", False)),
            no_proxy=bool(config.get("endpoint.no_proxy", True)),
            probe_mode=str(config.get("endpoint.probe_mode", "auto")),
        )
        result = ChatClient(endpoint).probe()
        results.append(
            _ok("服务连通", result.message) if result.connected else _fail("服务连通", result.message)
        )
        if result.connected and result.context_window:
            max_cfg_input = 0
            if "perf" in config.run_items():
                groups = config.get("perf.groups", []) or []
                for g in groups:
                    max_cfg_input = max(max_cfg_input, int(g.get("input", 0) or 0))
                if not groups:
                    max_cfg_input = max(max_cfg_input, int(config.get("perf.max_prompt_length", 0) or 0))
            if "sla" in config.run_items():
                max_cfg_input = max(max_cfg_input, int(config.get("sla.input_length", 0) or 0))
            if max_cfg_input and max_cfg_input > result.context_window:
                results.append(
                    _warn(
                        "上下文窗口匹配",
                        f"服务端 max_model_len={result.context_window} 小于已配置的压测输入长度 {max_cfg_input}",
                        "请调小性能/SLA 输入长度，或调大推理服务 --max-model-len，否则长上下文组会报 HTTP 400",
                    )
                )
            else:
                results.append(_ok("上下文窗口匹配", f"服务端 max_model_len={result.context_window}"))
        if (
            result.connected
            and "accuracy" in config.run_items()
            and "general_fc" in config.enabled_accuracy_datasets()
        ):
            tc_ok, tc_msg = ChatClient(endpoint).probe_tool_calling()
            results.append(_ok("工具调用", tc_msg) if tc_ok else _warn("工具调用", tc_msg))
        if result.connected and bool(config.get("endpoint.metrics_enabled", True)):
            m_ok, _m_be, m_msg = probe_metrics_backend(
                endpoint.base_url,
                config.get("endpoint.metrics_endpoints", []) or None,
                timeout_s=min(5.0, endpoint.connect_timeout_s),
                no_proxy=endpoint.no_proxy,
                verify_ssl=endpoint.verify_ssl,
                api_key=endpoint.api_key,
                custom_metrics=config.get("endpoint.custom_metrics", []) or None,
            )
            results.append(_ok("缓存命中指标", m_msg) if m_ok else _warn("缓存命中指标", m_msg))

    # 磁盘剩余空间与可用内存预检（提前暴露低配跳板机/满盘风险）
    try:
        report_dir = config.report_dir
        probe_dir = report_dir if report_dir.exists() else report_dir.parent
        while not probe_dir.exists() and probe_dir != probe_dir.parent:
            probe_dir = probe_dir.parent
        free_gb = shutil.disk_usage(probe_dir).free / (1024**3)
        if free_gb < 2.0:
            results.append(_fail("磁盘空间", f"输出目录所在盘剩余 {free_gb:.1f} GiB（不足 2 GiB）", "请清理磁盘或通过 --outputs 更换目录"))
        elif free_gb < 10.0:
            results.append(_warn("磁盘空间", f"输出目录所在盘剩余 {free_gb:.1f} GiB", "全量验收与离线资源包解压建议预留 ≥10 GiB"))
        else:
            results.append(_ok("磁盘空间", f"剩余 {free_gb:.1f} GiB"))
    except OSError:
        pass

    try:
        from .utils import available_memory_bytes

        avail = available_memory_bytes()
        if avail is not None:
            avail_gb = avail / (1024**3)
            need_high_mem = "agent" in config.run_items() and not bool(config.get("agent.force_smoke", False))
            if avail_gb < 12.0 and need_high_mem:
                results.append(
                    _warn(
                        "可用内存",
                        f"当前可用 {avail_gb:.1f} GiB（低于 AgentX 256K 要求的 12 GiB）",
                        "建议释放内存、切换高配执行机，或勾选 agent.force_smoke 降级冒烟",
                    )
                )
            elif avail_gb < 6.0:
                results.append(_warn("可用内存", f"当前可用 {avail_gb:.1f} GiB", "低内存环境不建议跑高并发（≥32）与 AgentX"))
            else:
                results.append(_ok("可用内存", f"可用 {avail_gb:.1f} GiB"))
    except Exception:  # noqa: BLE001
        pass

    proxy_vars = [k for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy") if os.environ.get(k)]
    if proxy_vars:
        no_proxy_on = bool(config.get("endpoint.no_proxy", True))
        if no_proxy_on:
            results.append(_ok("系统代理", f"检测到 {'/'.join(proxy_vars)}，endpoint.no_proxy=true 已自动绕过被测端点"))
        else:
            results.append(_warn("系统代理", f"检测到 {'/'.join(proxy_vars)} 且 endpoint.no_proxy=false", "若被测服务在内网直连，建议开启 endpoint.no_proxy 避免 502/504"))

    if importlib.util.find_spec("aiperf"):
        results.append(_ok("AgentX 依赖", "aiperf 已安装"))
    else:
        results.append(
            _warn(
                "AgentX 依赖",
                "未安装 aiperf",
                "Agent 场景需要 pip install 'evalscope[agentx]' 且 Python 3.11–3.13",
            )
        )

    if importlib.util.find_spec("weasyprint") or any(
        shutil.which(tool) for tool in ("chromium", "chromium-browser", "google-chrome", "microsoft-edge")
    ):
        results.append(_ok("PDF 导出", "可用"))
    else:
        results.append(_warn("PDF 导出", "未安装 weasyprint / chromium", "HTML 报告不受影响，可用浏览器打印为 PDF"))

    return results
