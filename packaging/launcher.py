"""PyInstaller / 安装包统一入口。"""

from __future__ import annotations

import multiprocessing
import sys


def _run_bundled_evalscope() -> bool:
    """`ucm-accept.exe --run-evalscope-cli <args>`：把冻结 exe 自举为内置 EvalScope CLI。

    引擎在打包态拼接命令时自动加此前缀，保证打包版只使用构建时钉版验证过的
    EvalScope（见 evalscope_engine.resolve_evalscope_command），绝不回退到 PATH 上
    版本不受控的环境——否则会出现旧版不识别 --prefix-count 之类的参数报错。
    """
    if len(sys.argv) < 2 or sys.argv[1] != "--run-evalscope-cli":
        return False
    sys.argv = sys.argv[:1] + sys.argv[2:]
    try:
        from evalscope.cli.cli import run_cmd
    except ImportError as exc:  # pragma: no cover - 打包产物缺件时才触发
        print(
            f"ucm-accept 未内置 EvalScope（{exc}）；请重新构建离线包，"
            "或在 config.yaml 中设置 evalscope.executable 指向现场环境。",
            file=sys.stderr,
        )
        raise SystemExit(3) from None
    run_cmd()
    return True


def _run_module_passthrough() -> bool:
    """`ucm-accept.exe -m <module> <args>`：冻结态 `-m` 直通。

    evalscope 的 AgentX 插件经 `sys.executable -m aiperf profile ...` 派生 aiperf
    子进程（win 回测确认：冻结态 sys.executable 是本 exe，缺此直通时 aiperf 从未
    启动、Agent 项 6 秒失败）。runpy 在冻结环境下可执行包内模块。
    """
    if len(sys.argv) < 3 or sys.argv[1] != "-m":
        return False
    module = sys.argv[2]
    sys.argv = [module] + sys.argv[3:]
    import runpy

    runpy.run_module(module, run_name="__main__", alter_sys=True)
    return True


if __name__ == "__main__":
    multiprocessing.freeze_support()
    if _run_bundled_evalscope() or _run_module_passthrough():
        raise SystemExit(0)
    from ucm_accept.cli import main

    raise SystemExit(main())
