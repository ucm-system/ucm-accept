from __future__ import annotations

import importlib.util
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import assets as assets_hub
from ..config import Config
from ..errors import AssetError, CancelledError, EvalScopeError, EvalScopeNotFound
from ..models import (
    AccuracyRun,
    AgentDetail,
    MultiturnDetail,
    PerfDetail,
    SlaDetail,
    SlaTarget,
)
from ..utils import (
    coerce_float,
    redact_secret,
    resolve_weka_workers,
    shell_join,
)
from .base import (
    AccuracyParams,
    AgentParams,
    Endpoint,
    Engine,
    LogFn,
    MultiturnParams,
    PerfParams,
    ProbeResult,
    SlaNativeParams,
)
from .chat import ChatClient
from .parser import (
    extract_score,
    iter_json_files,
    parse_accuracy_output,
    parse_agent_output,
    parse_multiturn_metrics,
    parse_perf_output_dir,
    parse_perf_tables,
    parse_sla_output,
    parse_sla_selection,
    read_json_safe,
    strip_ansi,
)


def unrecognized_arguments_hint(
    text: str, version: str = "", source_label: str = ""
) -> str:
    """从 EvalScope 失败输出中识别「参数不被支持」并给出定向修复建议；未命中返回空串。"""
    unrecognized = _UNRECOGNIZED_RE.search(text)
    if not unrecognized:
        return ""
    return (
        f"参数不被当前 EvalScope 支持：{unrecognized.group(1).strip()}；"
        f"当前使用 evalscope {version or '未知版本'}（{source_label or '来源未知'}）。"
        "请升级现场 EvalScope 到打包验证基线（pip install 'evalscope[perf]>=1.15,<2'），"
        "或用 config.yaml 中 evalscope.*_command 覆写适配旧版参数。"
    )


@dataclass
class CommandResult:
    returncode: int
    text: str
    log_path: Path


# 打包版（PyInstaller）自举内置 EvalScope CLI 的隐藏开关：packaging/launcher.py 识别该
# 参数后直接调用内置 evalscope.cli:run_cmd。引擎在冻结环境下统一走此前缀，保证打包版
# 只使用构建时钉版验证过的 EvalScope，绝不回退到 PATH 上版本不受控的环境（issue #7：
# 现场 PATH 上 1.8.0 旧版不识别 --prefix-count 导致退出码 2）。
BUNDLED_CLI_FLAG = "--run-evalscope-cli"

_VERSION_RE = re.compile(r"evalscope[^\d]*(\d+(?:\.\d+)+)", re.IGNORECASE)
_BARE_VERSION_RE = re.compile(r"\d+(?:\.\d+)+")
_UNRECOGNIZED_RE = re.compile(r"unrecognized arguments:\s*(.+)", re.IGNORECASE)
# 子进程 OOM 迹象：cgroup OOM kill / MemoryError / worker 被杀 / 被 SIGKILL（137）
_OOM_RE = re.compile(
    r"(out of memory|oom[-_ ]?kill|memoryerror|cannot allocate memory|"
    r"killed process|exit code 137|return code 137|worker.{0,40}(?:killed|exited)|"
    r"signal 9|SIGKILL)",
    re.IGNORECASE,
)
_OOM_GRACE_S = 20.0


def memory_oom_hint() -> str:
    return (
        "疑似内存不足（OOM）：EvalScope / AIPerf 子进程或重建 worker 被系统终止。"
        "AgentX 256K 数据集重建阶段峰值可达约 12GB，建议执行机可用内存 ≥12GB（推荐 16GB）；"
        "可降低 agent.parallel、设置 agent.weka_parallel_workers: 1（环境变量 WEKA_PARALLEL_WORKERS=1，串行重建）"
        "或启用 agent.force_smoke: true 跑 smoke 模式；"
        "Windows 上内存不足时请勿运行高并发与 AgentX 测试。"
    )


def bundled_evalscope_available() -> bool:
    """冻结环境下是否内置了 evalscope 库（spec 中 collect_all 打包）。"""
    return importlib.util.find_spec("evalscope") is not None


def resolve_evalscope_command(config: Config) -> tuple[list[str], str, bool]:
    """解析 EvalScope 调用前缀，返回 (base_argv, 来源描述, 是否打包内置)。

    打包版只使用内置自举（[自身 exe, --run-evalscope-cli, ...]）：evalscope.executable
    一律忽略、不探测 PATH、不回退现场环境——现场装了同版本也不用，避免任何「串环境」
    （issue #7）。仅源码/开发模式才允许 evalscope.executable 指向外部环境（开发者自管，
    工具不做版本拦截，只在日志中如实标注版本与来源）。
    """
    if getattr(sys, "frozen", False):
        if not bundled_evalscope_available():
            raise EvalScopeError(
                "打包版未内置 EvalScope（打包产物缺件或为演示版产物），live 模式不可用；"
                "请重新构建离线包。打包版不会回退使用现场环境的 evalscope。"
            )
        return [sys.executable, BUNDLED_CLI_FLAG], "打包内置", True
    executable = str(config.get("evalscope.executable", "evalscope")).strip()
    if executable.startswith('"') and executable.endswith('"'):
        executable = executable[1:-1]
    if executable and Path(executable).exists():
        # 开发/测试环境允许把 evalscope.executable 指向 Python 脚本（如测试桩）：
        # Windows 不能直接 CreateProcess 执行 .py，统一用当前解释器拉起
        if Path(executable).suffix.lower() == ".py":
            return [sys.executable, executable], f"外部环境:{executable}", False
        return [executable], f"外部环境:{executable}", False
    base = shlex.split(executable, posix=os.name != "nt") if executable else ["evalscope"]
    return base, f"外部环境:{base[0] if base else 'evalscope'}", False


def parse_version_output(text: str) -> str:
    """从 `evalscope --version` 输出解析版本号；解析失败返回空串。"""
    match = _VERSION_RE.search(text)
    if match:
        return match.group(1)
    bare = _BARE_VERSION_RE.search(text)
    return bare.group(0) if bare else ""


def probe_evalscope_version(base_argv: list[str]) -> str:
    """运行 `<调用前缀> --version` 并解析版本号；探测失败返回空串。"""
    try:
        proc = subprocess.run(
            [*base_argv, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return parse_version_output(f"{proc.stdout or ''}\n{proc.stderr or ''}")


class EvalScopeEngine(Engine):
    """通过官方 CLI 调用 EvalScope，避免绑死其内部 Python API。

    打包版只使用构建时钉版验证过的内置 EvalScope（--run-evalscope-cli 自举），
    忽略 evalscope.executable、不回退 PATH/现场环境；源码/开发模式才使用
    evalscope.executable 指定的环境（版本由使用者自管，日志如实标注来源与版本）。
    每个测试项均支持在 config.yaml 中整体覆写 argv；打包态下覆写命令若以裸
    evalscope 开头，会重路由到内置自举前缀。
    """

    mode = "live"
    name = "evalscope"

    def __init__(self, config: Config):
        self.config = config
        self.base_argv, self.source_label, self.bundled = resolve_evalscope_command(config)
        self._validate_executable()
        self.env_extra = {
            str(key): str(value)
            for key, value in (config.get("perf.env", {}) or {}).items()
        }
        self.env_extra.update(
            {
                str(key): str(value)
                for key, value in (config.get("evalscope.env", {}) or {}).items()
            }
        )
        self.command_overrides = {
            "perf": list(config.get("evalscope.perf_command", []) or []),
            "sla": list(config.get("evalscope.sla_command", []) or []),
            "accuracy": list(config.get("evalscope.accuracy_command", []) or []),
            "multiturn": list(config.get("evalscope.multiturn_command", []) or []),
            "agent": list(config.get("evalscope.agent_command", []) or []),
        }
        self.version = self._detect_version()

    # ------------------------------------------------------------------ setup
    def _detect_version(self) -> str:
        """探测版本号，仅用于日志透明化（标注实际使用的版本与来源），不做拦截。

        打包版连 --version 都读不出来时说明产物缺件，必须硬失败；
        外部环境读不到版本号（自定义脚本等）则如实标注「版本未知」。
        """
        version = probe_evalscope_version(self.base_argv)
        if not version:
            if self.bundled:
                raise EvalScopeError(
                    "内置 EvalScope 自举失败：无法读取版本号。打包产物可能不完整，请重新构建离线包。"
                )
            return ""
        return version

    @property
    def banner(self) -> str:
        """验收启动日志中标注实际使用的 EvalScope 版本与来源，现场一眼可查是否串了环境。"""
        version = self.version or "版本未知"
        return f"，evalscope {version}（{self.source_label}）"

    def _validate_executable(self) -> None:
        first = self.base_argv[0]
        if os.path.sep in first or (os.path.altsep and os.path.altsep in first):
            if Path(first).exists():
                return
            raise EvalScopeNotFound(f"EvalScope 可执行文件不存在：{first}")
        if shutil.which(first) is None:
            raise EvalScopeNotFound(
                "未找到 EvalScope 命令。请在离线包内安装 evalscope，或修改 "
                "config.yaml 中 evalscope.executable（例如指向虚拟环境内的可执行文件）。"
            )

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self.env_extra)
        # 统一资产包内的数据集缓存自动注入（显式设置的环境变量 / config env 优先）
        try:
            hub = assets_hub.find_assets_root(
                str(self.config.get("app.assets_dir", "") or "") or None
            )
        except Exception:  # noqa: BLE001 - 资产发现失败不应影响压测启动
            hub = None
        if hub is not None:
            # 资产包缓存路径覆盖镜像内置默认（容器 ENV 指向只读路径时必须强制切换）
            for var, value in assets_hub.cache_env(hub).items():
                env[var] = value
        # 验收端点绕过代理：现场 HTTP_PROXY 拦截验收请求（502/504，用户实测）。
        # 数据集下载仍走代理（仅把端点主机加入 NO_PROXY），在线预热不受影响
        if bool(self.config.get("endpoint.no_proxy", True)):
            from urllib.parse import urlparse

            hosts = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
            endpoint_host = urlparse(str(self.config.get("endpoint.base_url", "") or "")).hostname
            if endpoint_host:
                hosts.add(endpoint_host)
            existing = [h.strip() for h in (env.get("NO_PROXY") or env.get("no_proxy") or "").split(",") if h.strip()]
            env["NO_PROXY"] = env["no_proxy"] = ",".join(dict.fromkeys([*existing, *sorted(hosts)]))
        env.setdefault("PYTHONUNBUFFERED", "1")
        # Windows 控制台默认 cp936：aiperf/evalscope 的 UTF-8 输出会触发
        # UnicodeEncodeError（aiperf 秒崩、错误信息变 U+FFFD 乱码），强制 UTF-8
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        # Windows 不支持 ipc://：aiperf 的 ZMQ 端点回退到确定性 TCP 端口
        # （默认窗口 28000-48000，与现场服务/TIME_WAIT 撞 port 即 Address in use，
        # win 盲测 2/2 复现）——官方环境变量换到高位窗口避让
        env.setdefault("AIPERF_SERVICE_WINDOWS_TCP_BASE_PORT", "51000")
        env.setdefault("AIPERF_SERVICE_WINDOWS_TCP_PORT_RANGE", "14000")
        # 精度/压测均为 API 驱动，子进程不需要本机 GPU：禁用 CUDA 避免
        # torch.cuda.is_available() 在部分 WSL/CUDA 组合下段错误（精度评测依赖链带入 torch）
        env.setdefault("CUDA_VISIBLE_DEVICES", "")
        env.setdefault("EVALSCOPE_LANGUAGE", "zh")
        env.setdefault("TERM", "dumb")
        # EvalScope TqdmLogging 心跳日志间隔（默认 60s）：压到 10s，GUI 进度条在长压测
        # 子进程期间也能持续刷新百分比（issue #9）
        env.setdefault("EVALSCOPE_HEARTBEAT_INTERVAL", "10")
        # AgentX WekaTraceLoader 并行重建 worker 数：按可用内存自动降档（issue #11：
        # 默认 min(cpu-1,16,traces) 在 7GB 机器上直接 OOM；1 = 串行重建最省内存）。
        if (
            "WEKA_PARALLEL_WORKERS" not in self.env_extra
            and "WEKA_PARALLEL_WORKERS" not in os.environ
        ):
            workers, _source = resolve_weka_workers(
                self.config.get("agent.weka_parallel_workers", "auto")
            )
            env["WEKA_PARALLEL_WORKERS"] = str(workers)
        return env

    # ------------------------------------------------------------------ probe
    def probe(self, endpoint: Endpoint) -> ProbeResult:
        return ChatClient(endpoint).probe()

    def detect_context(self, endpoint: Endpoint) -> int | None:
        return ChatClient(endpoint).detect_context()

    # --------------------------------------------------------------- command
    def _render(self, tokens: Iterable[str], mapping: dict[str, Any]) -> list[str]:
        rendered: list[str] = []
        pattern = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
        for token in tokens:
            key_match = pattern.fullmatch(str(token))
            if key_match:
                value = mapping.get(key_match.group(1))
                if isinstance(value, (list, tuple)):
                    rendered.extend(str(item) for item in value)
                elif value is not None:
                    rendered.append(str(value))
                continue

            def repl(match: re.Match[str]) -> str:
                value = mapping.get(match.group(1))
                if value is None:
                    return match.group(0)
                if isinstance(value, (list, tuple)):
                    return " ".join(str(item) for item in value)
                return str(value)

            rendered.append(pattern.sub(repl, str(token)))
        return rendered

    def _override_argv(self, kind: str, mapping: dict[str, Any]) -> list[str] | None:
        override = self.command_overrides.get(kind) or []
        if not override:
            return None
        rendered = self._render([str(token) for token in override], mapping)
        if not rendered:
            return None
        first = Path(rendered[0]).name
        if self.bundled and first == "evalscope":
            # 打包版覆写命令若以裸 evalscope 开头，重路由到内置自举前缀，不落回 PATH
            return [*self.base_argv, *rendered[1:]]
        if first in {"evalscope", Path(self.base_argv[0]).name} or rendered[0].startswith("python"):
            return rendered
        if rendered[0] in {"perf", "eval"}:
            return [*self.base_argv, *rendered]
        return [*self.base_argv, *rendered]

    def _base_mapping(self, endpoint: Endpoint, output_dir: Path) -> dict[str, Any]:
        return {
            "model": endpoint.model,
            "url": endpoint.chat_url,
            "base_url": endpoint.base_url,
            "api_url": endpoint.base_url,
            "api_key": endpoint.api_key or "EMPTY",
            "output_dir": str(output_dir),
            "work_dir": str(output_dir),
        }

    # ------------------------------------------------------------------- exec
    def _run(
        self,
        argv: list[str],
        output_dir: Path,
        log: LogFn | None,
        cancel: threading.Event | None,
        *,
        timeout_s: float,
        secret: str = "",
        cwd: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> CommandResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        log_path = output_dir / "evalscope.log"
        effective_secret = secret or self.config.get("endpoint.api_key", "")
        redacted_argv = []
        for index, arg in enumerate(argv):
            if index > 0 and argv[index - 1] == "--api-key":
                redacted_argv.append("***")
            else:
                redacted_argv.append(redact_secret(str(arg), effective_secret))
        command_line = shell_join(redacted_argv)
        if log:
            log(f"[EvalScope] $ {command_line}")
        try:
            (output_dir / "command.txt").write_text(command_line + "\n", encoding="utf-8")
        except OSError:
            pass
        with log_path.open("w", encoding="utf-8") as log_file:
            log_file.write(f"$ {command_line}\n\n")
            log_file.flush()
            run_env = self._env()
            if extra_env:
                run_env.update(extra_env)
            try:
                process = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=run_env,
                    start_new_session=not os.name == "nt",
                )
            except OSError as exc:
                raise EvalScopeError(f"启动 EvalScope 失败：{exc}") from exc

            lines: queue.Queue[str | None] = queue.Queue()

            def reader() -> None:
                assert process.stdout is not None
                try:
                    for line in process.stdout:
                        lines.put(line)
                finally:
                    lines.put(None)

            thread = threading.Thread(target=reader, name="evalscope-reader", daemon=True)
            thread.start()
            from collections import deque

            collected: deque[str] = deque(maxlen=100_000)
            deadline = time.monotonic() + timeout_s if timeout_s and timeout_s > 0 else None
            timed_out = False
            oom_seen_at: float | None = None
            oom_hang = False
            exited_at: float | None = None
            try:
                while True:
                    try:
                        item = lines.get(timeout=0.25)
                    except queue.Empty:
                        item = ""
                        # 孙进程继承 stdout 句柄未关闭时，主进程已退出但永远收不到 EOF：
                        # 宽限 3 秒排空缓冲后主动跳出，避免死等到数小时超时
                        if process.poll() is not None:
                            exited_at = exited_at or time.monotonic()
                            if time.monotonic() - exited_at > 3.0:
                                break
                    if item is None:
                        break
                    if item:
                        exited_at = None
                        clean = redact_secret(strip_ansi(item), effective_secret)
                        log_file.write(clean)
                        log_file.flush()
                        collected.append(clean)
                        stripped = clean.rstrip()
                        if _OOM_RE.search(clean):
                            oom_seen_at = oom_seen_at or time.monotonic()
                        if log and stripped:
                            log(stripped[:1200])
                    if cancel is not None and cancel.is_set():
                        self._terminate(process)
                        raise CancelledError("用户已取消，已终止 EvalScope 进程")
                    if deadline is not None and time.monotonic() > deadline:
                        timed_out = True
                        self._terminate(process)
                        break
                    # 子进程已出现 OOM 迹象却迟迟不退出（worker 被杀后主进程卡住）：
                    # 宽限 20s 后主动终止并给出可读的 OOM 失败原因（issue #11）
                    if (
                        oom_seen_at is not None
                        and time.monotonic() - oom_seen_at > _OOM_GRACE_S
                        and process.poll() is None
                    ):
                        oom_hang = True
                        self._terminate(process)
                        break

                try:
                    returncode = process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    self._terminate(process)
                    returncode = -9
            except KeyboardInterrupt:
                # 进程级中断（Ctrl+C / 关闭终端）：终止子进程并转为可处理的取消语义，
                # 由上层 _execute_one 的 finally 落盘报告
                self._terminate(process)
                if cancel is not None:
                    cancel.set()
                raise CancelledError("执行被中断，已终止 EvalScope 进程") from None
            finally:
                # 任何异常退出路径都不允许留下孤儿子进程
                if process.poll() is None:
                    self._terminate(process)
            text = "".join(collected)
            if oom_hang:
                raise EvalScopeError(
                    f"EvalScope 子进程疑似内存不足（OOM）后卡住，已自动终止。日志：{log_path}\n"
                    + memory_oom_hint()
                )
            if timed_out:
                raise EvalScopeError(
                    f"EvalScope 执行超时（{int(timeout_s)}s），详见 {log_path}"
                    + (f"\n{memory_oom_hint()}" if oom_seen_at is not None else "")
                )
            if cancel is not None and cancel.is_set():
                raise CancelledError("用户已取消")
            if returncode != 0:
                tail = "\n".join(text.strip().splitlines()[-30:])
                hints = [unrecognized_arguments_hint(text, self.version, self.source_label)]
                if oom_seen_at is not None or returncode in (137, -9):
                    hints.append(memory_oom_hint())
                hint = "\n".join(item for item in hints if item)
                raise EvalScopeError(
                    f"EvalScope 执行失败（退出码 {returncode}）。日志：{log_path}\n{tail}"
                    + (f"\n{hint}" if hint else "")
                )
            return CommandResult(returncode=returncode, text=text, log_path=log_path)

    @staticmethod
    def _terminate(process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt" and getattr(process, "pid", 0):
            # Windows 下 process.terminate() 无法杀掉 evalscope 派生的 aiperf / worker 子进程树
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(process.pid)],
                    capture_output=True,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            else:
                process.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            process.terminate()
        try:
            process.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            pass
        try:
            if os.name != "nt":
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            else:
                process.kill()
        except (ProcessLookupError, PermissionError, OSError):
            process.kill()

    # ------------------------------------------------------------------- perf
    def _perf_argv(self, endpoint: Endpoint, params: PerfParams, output_dir: Path) -> list[str]:
        mapping = self._base_mapping(endpoint, output_dir)
        mapping.update(
            {
                "dataset": params.dataset,
                "tokenizer": params.tokenizer_path,
                "tokenizer_path": params.tokenizer_path,
                "limit": params.number,
                "parallel": params.parallel,
                "number": [params.number] * len(params.parallel),
                "prompt_length": params.max_prompt_length,
                "max_tokens": params.max_tokens,
            }
        )
        override = self._override_argv("perf", mapping)
        if override:
            return override
        argv = [
            *self.base_argv,
            "perf",
            "--model",
            endpoint.model,
            "--url",
            endpoint.chat_url,
            "--api",
            "openai",
            "--dataset",
            params.dataset,
            "--parallel",
            *[str(value) for value in params.parallel],
            "--number",
            *[str(params.number)] * len(params.parallel),
            "--min-tokens",
            str(params.min_tokens),
            "--max-tokens",
            str(params.max_tokens),
            "--stream",
            "--outputs-dir",
            str(output_dir),
            "--no-timestamp",
            "--total-timeout",
            str(params.request_timeout_s),
        ]
        if endpoint.api_key:
            argv.extend(["--api-key", endpoint.api_key])
        if params.tokenizer_path:
            argv.extend(["--tokenizer-path", params.tokenizer_path])
        if params.dataset == "random":
            argv.extend(
                [
                    "--min-prompt-length",
                    str(params.min_prompt_length),
                    "--max-prompt-length",
                    str(params.max_prompt_length),
                ]
            )
            if params.prefix_length > 0:
                argv.extend(["--prefix-length", str(params.prefix_length)])
                if params.prefix_count > 1:
                    argv.extend(["--prefix-count", str(params.prefix_count)])
        if params.warmup_num > 0:
            argv.extend(["--warmup-num", str(params.warmup_num)])
        argv.extend([str(arg) for arg in params.extra_args])
        return argv

    def run_perf(
        self,
        endpoint: Endpoint,
        params: PerfParams,
        output_dir: Path,
        log: LogFn | None = None,
        cancel: threading.Event | None = None,
    ) -> PerfDetail:
        output_dir.mkdir(parents=True, exist_ok=True)
        argv = self._perf_argv(endpoint, params, output_dir)
        result = self._run(
            argv,
            output_dir,
            log,
            cancel,
            timeout_s=max(600, int(params.request_timeout_s) + 300),
            secret=endpoint.api_key,
        )
        points = parse_perf_tables(result.text)
        if not points:
            points = parse_perf_output_dir(output_dir)
        if not points:
            tail = "\n".join(result.text.strip().splitlines()[-20:])
            raise EvalScopeError(
                f"未能从 EvalScope 输出中解析性能指标。原始输出：{output_dir}\n{tail}"
            )
        for point in points:
            if not point.requests:
                point.requests = params.number
                if point.throughput_tok_s > 0 or point.ttft_avg_ms > 0 or point.latency_avg_s > 0:
                    point.success_requests = params.number
            point.input_tokens = point.input_tokens or float(params.max_prompt_length)
            point.output_tokens = point.output_tokens or float(params.max_tokens)
            point.raw_dir = str(output_dir)
        detail = PerfDetail(
            context_length=params.max_prompt_length,
            points=points,
            config={
                "parallel": params.parallel,
                "number": params.number,
                "min_prompt_length": params.min_prompt_length,
                "max_prompt_length": params.max_prompt_length,
                "max_tokens": params.max_tokens,
                "prefix_length": params.prefix_length,
                "source": "evalscope",
            },
            output_dir=str(output_dir),
        )
        (output_dir / "ucm_perf.json").write_text(
            json.dumps(detail.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return detail

    # -------------------------------------------------------------- multiturn
    def _multiturn_argv(self, endpoint: Endpoint, params: MultiturnParams, output_dir: Path) -> list[str]:
        mapping = self._base_mapping(endpoint, output_dir)
        mapping.update(
            {
                "dataset": params.dataset_name or "custom_multi_turn",
                "dataset_path": str(params.dataset_path or ""),
                "parallel": params.parallel,
                "number": params.conversations,
                "max_turns": params.max_turns,
                "scenario": params.scenario_key,
            }
        )
        override = self._override_argv("multiturn", mapping)
        if override:
            return override
        argv = [
            *self.base_argv,
            "perf",
            "--model",
            endpoint.model,
            "--url",
            endpoint.chat_url,
            "--api",
            "openai",
            "--dataset",
            params.dataset_name or "custom_multi_turn",
        ]
        if params.dataset_path:
            # 本地镜像与内置场景名可并存：--dataset-path 让 evalscope 零网络直读资产包
            argv.extend(["--dataset-path", str(params.dataset_path)])
        if params.tokenizer_path:
            argv.extend(["--tokenizer-path", params.tokenizer_path])
        argv.extend(["--multi-turn"])
        if params.min_turns is not None:
            argv.extend(["--min-turns", str(params.min_turns)])
        if params.max_turns is not None:
            argv.extend(["--max-turns", str(params.max_turns)])
        argv.extend([
            "--parallel",
            str(params.parallel),
            "--number",
            str(params.conversations),
            "--max-tokens",
            str(params.max_tokens),
            "--stream",
            "--outputs-dir",
            str(output_dir),
            "--no-timestamp",
            "--total-timeout",
            str(params.request_timeout_s),
        ])
        if params.min_tokens and params.min_tokens > 0:
            argv.extend(["--min-tokens", str(params.min_tokens)])
        if endpoint.api_key:
            argv.extend(["--api-key", endpoint.api_key])
        argv.extend([str(arg) for arg in params.extra_args])
        return argv

    def run_multiturn(
        self,
        endpoint: Endpoint,
        params: MultiturnParams,
        output_dir: Path,
        log: LogFn | None = None,
        cancel: threading.Event | None = None,
    ) -> MultiturnDetail:
        if not params.dataset_name:
            if params.dataset_path is None or not params.dataset_path.exists():
                raise AssetError(f"多轮对话预设数据不存在：{params.dataset_path}")
        output_dir.mkdir(parents=True, exist_ok=True)
        argv = self._multiturn_argv(endpoint, params, output_dir)
        result = self._run(
            argv,
            output_dir,
            log,
            cancel,
            timeout_s=max(900, int(params.request_timeout_s) + 300),
            secret=endpoint.api_key,
        )
        metrics = parse_multiturn_metrics(result.text)
        for summary_path in sorted(output_dir.rglob("benchmark_summary.json")):
            summary = read_json_safe(summary_path)
            if not isinstance(summary, dict):
                continue
            turns_value = coerce_float(summary.get("Avg Turns/Request"))
            if turns_value:
                metrics["turns_per_request"] = turns_value
            cache_value = coerce_float(summary.get("KV Cache Hit Rate (%)"))
            if cache_value is not None:
                metrics["cache_hit_rate"] = cache_value / 100.0
            break
        turns_per_request = metrics.get("turns_per_request", 0.0)
        total_turns = (
            int(round(turns_per_request * params.conversations))
            if turns_per_request
            else params.conversations
        )
        success = params.conversations
        perf_points = parse_perf_tables(result.text)
        if not perf_points:
            perf_points = parse_perf_output_dir(output_dir)
        pt = perf_points[0] if perf_points else None
        if pt and pt.requests:
            success = round(params.conversations * pt.success_rate)
        avg_latency = pt.latency_avg_s * 1000 if pt else 0.0
        detail = MultiturnDetail(
            scenario=params.scenario_key,
            label=params.scenario_label,
            parallel=params.parallel,
            conversations_requested=params.conversations,
            total_turns=total_turns,
            success_turns=success,
            avg_latency_ms=round(avg_latency, 1),
            cache_hit_rate=metrics.get("cache_hit_rate"),
            load_total_conversations=params.conversations,
            load_success_conversations=success,
            throughput_tok_s=round(pt.throughput_tok_s, 2) if pt else 0.0,
            rps=round(pt.rps, 4) if pt else 0.0,
            ttft_avg_ms=round(pt.ttft_avg_ms, 2) if pt else 0.0,
            ttft_p90_ms=round(pt.ttft_p90_ms, 2) if pt else 0.0,
            ttft_p99_ms=round(pt.ttft_p99_ms, 2) if pt else 0.0,
            tpot_avg_ms=round(pt.tpot_avg_ms, 2) if pt else 0.0,
            tpot_p90_ms=round(pt.tpot_p90_ms, 2) if pt else 0.0,
            tpot_p99_ms=round(pt.tpot_p99_ms, 2) if pt else 0.0,
            latency_p90_s=round(pt.latency_p90_s, 3) if pt else 0.0,
            latency_p99_s=round(pt.latency_p99_s, 3) if pt else 0.0,
            input_tokens=round(pt.input_tokens, 1) if pt else 0.0,
            output_tokens=round(pt.output_tokens, 1) if pt else 0.0,
            turns_per_request=round(turns_per_request, 2) if turns_per_request else 0.0,
            output_dir=str(output_dir),
            note="对话回放不属于 EvalScope 原生输出，本工具不再自行编造；完整吞吐/TTFT/TPOT 均取自 EvalScope 原始汇总。",
        )
        (output_dir / "ucm_multiturn.json").write_text(
            json.dumps(detail.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return detail

    # --------------------------------------------------------------- accuracy
    def _accuracy_argv(self, endpoint: Endpoint, params: AccuracyParams, output_dir: Path) -> list[str]:
        mapping = self._base_mapping(endpoint, output_dir)
        mapping.update(
            {
                "dataset": params.dataset,
                "limit": params.limit,
                "run": params.run_index,
                "eval_batch_size": params.eval_batch_size,
                "dataset_dir": params.dataset_dir,
            }
        )
        override = self._override_argv("accuracy", mapping)
        if override:
            return override
        argv = [
            *self.base_argv,
            "eval",
            "--model",
            endpoint.model,
            "--api-url",
            endpoint.base_url,
            "--datasets",
            params.dataset,
            "--work-dir",
            str(output_dir),
            "--no-timestamp",
        ]
        if params.eval_batch_size and params.eval_batch_size > 0:
            argv.extend(["--eval-batch-size", str(params.eval_batch_size)])
        if endpoint.api_key:
            argv.extend(["--api-key", endpoint.api_key])
        if params.dataset_dir:
            # 资产包内数据集缓存直读本地，离线环境不访问 ModelScope hub
            argv.extend(["--dataset-dir", params.dataset_dir])
        if params.limit and params.limit > 0:
            argv.extend(["--limit", str(params.limit)])
        dataset_args: dict[str, Any] = dict(params.dataset_args or {})
        if params.subset:
            existing = dataset_args.get("subset_list") or []
            if not isinstance(existing, list):
                existing = [existing]
            if params.subset not in existing:
                existing.append(params.subset)
            dataset_args["subset_list"] = existing
        if dataset_args:
            argv.extend(["--dataset-args", json.dumps({params.dataset: dataset_args}, ensure_ascii=False)])
        if params.request_timeout_s:
            # --generation-config.timeout 是单条 HTTP 请求超时，不应直接传 4 小时总超时
            per_req_timeout = min(max(int(endpoint.timeout_s or 180), 180), int(params.request_timeout_s), 1800)
            argv.extend(
                [
                    "--generation-config",
                    json.dumps({"timeout": per_req_timeout}, ensure_ascii=False),
                ]
            )
        argv.extend([str(arg) for arg in params.extra_args])
        return argv

    def run_accuracy(
        self,
        endpoint: Endpoint,
        params: AccuracyParams,
        output_dir: Path,
        log: LogFn | None = None,
        cancel: threading.Event | None = None,
    ) -> AccuracyRun:
        output_dir.mkdir(parents=True, exist_ok=True)
        argv = self._accuracy_argv(endpoint, params, output_dir)
        started = time.monotonic()
        acc_extra_env: dict[str, str] | None = None
        if params.dataset_dir and os.access(params.dataset_dir, os.W_OK):
            # 防止环境变量中预先存在的只读/无权限 HF_DATASETS_CACHE 覆盖 --dataset-dir 导致 .lock 写入失败
            acc_extra_env = {"HF_DATASETS_CACHE": params.dataset_dir}
        try:
            result = self._run(
                argv,
                output_dir,
                log,
                cancel,
                timeout_s=max(600, int(params.request_timeout_s) + 300),
                secret=endpoint.api_key,
                cwd=str(output_dir),
                extra_env=acc_extra_env,
            )
        except CancelledError:
            raise
        duration = time.monotonic() - started
        score, source = parse_accuracy_output(output_dir, params.dataset, result.text)
        if score is None:
            # 最后尝试直接扫描所有 JSON
            for path in iter_json_files(output_dir):
                data = read_json_safe(path)
                if data is None:
                    continue
                candidate = extract_score(data, params.dataset)
                if candidate is not None:
                    score, source = candidate, str(path)
                    break
        if score is None:
            raise EvalScopeError(
                f"未能在 EvalScope 输出中解析到 {params.dataset} 得分，请查看 {output_dir}"
            )
        if log:
            log(f"{params.label} 第 {params.run_index} 遍得分：{score:.4f}（来源：{source}）")
        run = AccuracyRun(
            index=params.run_index,
            score=score,
            duration_s=round(duration, 2),
            raw_dir=str(output_dir),
        )
        (output_dir / "ucm_accuracy_run.json").write_text(
            json.dumps(
                {
                    "dataset": params.dataset,
                    "subset": params.subset,
                    "run": params.run_index,
                    "score": score,
                    "source": source,
                    "duration_s": round(duration, 2),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        return run

    # ------------------------------------------------------------------ agent
    def _agent_argv(self, endpoint: Endpoint, params: AgentParams, output_dir: Path) -> list[str]:
        # AgentX 场景统一以 JSON 传入（evalscope 支持完整字段）：
        # - variant 按目标上下文长度自动选择：>256K 用 full（1M 全量版），≤256K 用 256k 版
        # - 上下文不足降级时按实测上下文裁剪，避免超长请求直接 400
        # - 上下文不足/强制 smoke 时进入 smoke 模式（trace_limit 用内置默认）
        effective_max_ctx = params.target_context
        if (
            params.degraded
            and params.context_detected
            and 0 < params.context_detected < params.target_context
        ):
            effective_max_ctx = params.context_detected
        resolved_variant = str(params.variant or "").strip().lower()
        if resolved_variant == "1m":
            resolved_variant = "full"
        if resolved_variant not in {"256k", "full"}:
            resolved_variant = "full" if params.target_context > 262144 else "256k"
        scenario_obj: dict[str, Any] = {
            "name": params.scenario_name,
            "variant": resolved_variant,
            "max_context_length": effective_max_ctx,
        }
        if params.degraded:
            scenario_obj["mode"] = params.degraded_mode
            if params.degraded_mode == "smoke":
                scenario_obj["trace_limit"] = 4
        scenario = json.dumps(scenario_obj, ensure_ascii=False)
        mapping = self._base_mapping(endpoint, output_dir)
        mapping.update(
            {
                "scenario": scenario,
                "parallel": params.degraded_parallel if params.degraded else params.parallel,
                "duration": params.duration_s,
            }
        )
        override = self._override_argv("agent", mapping)
        if override:
            return override
        argv = [
            *self.base_argv,
            "perf",
            "--scenario",
            scenario,
            "--model",
            endpoint.model,
            "--url",
            endpoint.chat_url,
            "--api",
            "openai",
            "--parallel",
            str(params.degraded_parallel if params.degraded else params.parallel),
            "--outputs-dir",
            str(output_dir),
            "--no-timestamp",
        ]
        if params.tokenizer_path:
            argv.extend(["--tokenizer-path", params.tokenizer_path])
        if params.dataset_path:
            # 离线资产包：traces.jsonl 快照目录直读，跳过 ModelScope 在线探测
            argv.extend(["--dataset-path", params.dataset_path])
        if params.duration_s > 0 and not params.degraded:
            argv.extend(["--duration", str(params.duration_s)])
        if endpoint.api_key:
            argv.extend(["--api-key", endpoint.api_key])
        argv.extend([str(arg) for arg in params.extra_args])
        return argv

    def run_agent(
        self,
        endpoint: Endpoint,
        params: AgentParams,
        output_dir: Path,
        log: LogFn | None = None,
        cancel: threading.Event | None = None,
    ) -> AgentDetail:
        if not endpoint.chat_url.rstrip("/").endswith("/v1/chat/completions"):
            raise EvalScopeError(
                "EvalScope AgentX 要求服务地址以 /v1 结尾（实际请求 /v1/chat/completions）；"
                f"当前为 {endpoint.chat_url}"
            )
        output_dir.mkdir(parents=True, exist_ok=True)
        argv = self._agent_argv(endpoint, params, output_dir)
        result = self._run(
            argv, output_dir, log, cancel,
            timeout_s=max(900, params.duration_s + 600), secret=endpoint.api_key,
        )
        metrics = parse_agent_output(output_dir, result.text)
        completion = metrics.get("completion_rate")
        sessions = int(metrics.get("sessions") or 0)
        requests = int(metrics.get("requests") or 0)
        avg_steps = metrics.get("avg_steps")
        if avg_steps is None and sessions and requests:
            avg_steps = requests / sessions
        notes: list[str] = [
            "数据来源：EvalScope `perf --scenario agentx`，属于服务级 256K 长会话压测。"
        ]
        notes.append(
            "AgentX 不输出任务质量分；本工具不自行计算任务完成率或工具调用成功率，"
            "如需任务级指标请使用独立 Agent 评测流程。"
        )
        if params.degraded:
            if params.degraded_reason == "force_smoke":
                notes.append(
                    "已手动启用强制降级 smoke 模式（agent.force_smoke: true）；"
                    "smoke 指标仅用于流程冒烟，不可与标准 256K 结果直接比较。"
                )
            else:
                notes.append(
                    f"检测到可用上下文 {params.context_detected or '未知'} < {params.target_context}，"
                    "已切换 smoke 模式；smoke 指标不可与标准 256K 结果直接比较。"
                )
        status = str(metrics.get("status") or "completed")
        if status != "completed":
            notes.append(f"AgentX 运行状态为 {status}；该结果不可用于验收结论。")
        if metrics.get("submission_valid") is False and not params.degraded:
            notes.append("EvalScope 标记 submission_valid=false；请检查数据集快照、时长或运行环境。")
        if completion is None:
            notes.append("未能从 AgentX 输出中解析成功率，请核对 EvalScope 版本与结果目录。")
        detail = AgentDetail(
            dataset_name=str(self.config.get("agent.dataset_name", "AgentX-claudecode") or "AgentX-claudecode"),
            context_required=params.target_context,
            context_detected=params.context_detected,
            degraded=params.degraded,
            degraded_reason=params.degraded_reason,
            completion_rate=completion,
            avg_steps=avg_steps,
            sessions=sessions,
            requests=requests,
            source="evalscope-agentx",
            submission_valid=metrics.get("submission_valid"),
            notes=notes,
            metrics={key: value for key, value in metrics.items() if key != "raw"},
            metric_blocks=dict(metrics.get("metric_blocks") or {}),
            error_summary=list(metrics.get("error_summary") or []),
            run_meta=dict(metrics.get("run_meta") or {}),
            output_dir=str(output_dir),
        )
        (output_dir / "ucm_agent.json").write_text(
            json.dumps(detail.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return detail

    # -------------------------------------------------------------- SLA native
    def _sla_argv(self, endpoint: Endpoint, params: SlaNativeParams, output_dir: Path) -> list[str]:
        # EvalScope SLA 指标：avg_latency/avg_ttft/avg_tpot/p99_latency/p99_ttft/p99_tpot
        # 阈值键单位：ttft 秒、tpot 毫秒；同一组内全部满足才算达标
        unit = {"avg_ttft_s": "s", "p99_ttft_s": "s", "avg_tpot_ms": "ms", "p99_tpot_ms": "ms"}
        criteria: dict[str, str] = {}
        for key, value in params.thresholds.items():
            if not value or key not in unit:
                continue
            criteria[key.removesuffix("_s").removesuffix("_ms")] = f"<= {value:g}{unit[key]}"
        if not criteria:
            raise EvalScopeError("SLA 阈值未配置（avg_ttft_s / avg_tpot_ms / p99_ttft_s / p99_tpot_ms 至少一项）")
        sla_params = json.dumps([criteria], ensure_ascii=False)
        mapping = self._base_mapping(endpoint, output_dir)
        mapping.update(
            {
                "sla_params": sla_params,
                "lower": params.lower,
                "upper": params.upper,
                "parallel": params.lower,
                "number": params.number,
                "context": params.target_context,
            }
        )
        override = self._override_argv("sla", mapping)
        if override:
            return override
        if not str(params.tokenizer_path or "").strip():
            raise EvalScopeError(
                "SLA 自动调优必须配置 Tokenizer（--tokenizer-path）。"
                "请在配置中选择资产包内置 tokenizer 或填写有效路径。"
            )
        argv = [
            *self.base_argv,
            "perf",
            "--model",
            endpoint.model,
            "--url",
            endpoint.chat_url,
            "--api",
            "openai",
            "--dataset",
            "random",
            "--tokenizer-path",
            params.tokenizer_path,
            "--parallel",
            str(params.lower),
            "--min-prompt-length",
            str(params.target_context),
            "--max-prompt-length",
            str(params.target_context),
            "--min-tokens",
            str(params.output_tokens),
            "--max-tokens",
            str(params.output_tokens),
            "--stream",
            "--sla-auto-tune",
            "--sla-variable",
            params.variable,
            "--sla-params",
            sla_params,
            "--sla-lower-bound",
            str(params.lower),
            "--sla-upper-bound",
            str(params.upper),
            "--sla-num-runs",
            str(params.num_runs),
            "--sla-number-multiplier",
            str(params.number_multiplier),
            "--outputs-dir",
            str(output_dir),
            "--no-timestamp",
        ]
        if endpoint.api_key:
            argv.extend(["--api-key", endpoint.api_key])
        prefix_length = round(params.target_context * max(0.0, min(1.0, params.prefix_ratio)))
        if params.prefix_ratio > 0 and prefix_length > 0:
            argv.extend(["--prefix-length", str(prefix_length)])
            if params.prefix_count > 1:
                argv.extend(["--prefix-count", str(params.prefix_count)])
        argv.extend([str(arg) for arg in params.extra_args])
        return argv

    def run_sla_native(
        self,
        endpoint: Endpoint,
        params: SlaNativeParams,
        output_dir: Path,
        log: LogFn | None = None,
        cancel: threading.Event | None = None,
    ) -> SlaDetail:
        output_dir.mkdir(parents=True, exist_ok=True)
        argv = self._sla_argv(endpoint, params, output_dir)
        result = self._run(argv, output_dir, log, cancel, timeout_s=12 * 3600, secret=endpoint.api_key)
        points = parse_sla_output(output_dir, result.text)
        selection = parse_sla_selection(result.text)
        recommended = selection.get("recommended_concurrency")
        effective_target = params.target_concurrency or params.upper
        target_point = next((point for point in points if point.concurrency == effective_target), None)

        def _point_meets(point: Any) -> bool:
            mapping = {
                "avg_ttft_s": (point.ttft_avg_ms, 1000.0),
                "p99_ttft_s": (point.ttft_p99_ms, 1000.0),
                "avg_tpot_ms": (point.tpot_avg_ms, 1.0),
                "p99_tpot_ms": (point.tpot_p99_ms, 1.0),
            }
            checked = 0
            for key, limit in (params.thresholds or {}).items():
                if not limit or key not in mapping:
                    continue
                actual_ms, scale = mapping[key]
                checked += 1
                if actual_ms <= 0 or actual_ms > float(limit) * scale:
                    return False
            return checked > 0

        if recommended is None:
            passing = [point for point in points if _point_meets(point)]
            if passing:
                recommended = max(point.concurrency for point in passing)
        if recommended is not None:
            target_met = recommended >= effective_target
        else:
            target_met = bool(target_point and _point_meets(target_point))
        best = None
        if recommended is not None:
            best = next((point for point in points if point.concurrency == recommended), None)
        gaps: list[str] = []
        if recommended is not None and recommended < effective_target:
            gaps.append(
                f"EvalScope 原生建议并发 {recommended} 低于目标 {effective_target}，目标并发未达标"
            )
        if target_point is None and not target_met:
            gaps.append(
                f"EvalScope 未探测目标并发 {effective_target}；原生建议并发为 "
                f"{recommended if recommended is not None else '无'}"
            )
        detail = SlaDetail(
            target=SlaTarget(
                input_length=params.target_context,
                output_tokens=params.output_tokens,
                prefix_ratio=params.prefix_ratio,
                prefix_count=params.prefix_count,
                concurrency=effective_target,
                thresholds=params.thresholds,
            ),
            strategy="native",
            target_met=target_met,
            satisfiable=recommended is not None,
            recommended_concurrency=recommended,
            probes=points,
            best=best,
            gaps=gaps,
            note=(
                "数值与达标判定均来自 EvalScope 原生 `perf --sla-auto-tune`（avg / p99 口径）；"
                "建议并发为 EvalScope 原生搜索结果，可原样复现。"
            ),
            output_dir=str(output_dir),
        )
        (output_dir / "ucm_sla.json").write_text(
            json.dumps(detail.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return detail
