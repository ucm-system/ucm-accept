#!/usr/bin/env python3
"""构建期对已安装 evalscope 打「交付环境适配补丁」（幂等，pip install 后、打包前执行）。

当前补丁：
1. general_fc adapter 布尔容错——数据集 GeneralFunctionCall-Test 的 should_call_tool
   字段是字符串 "True"/"False"，evalscope 1.15.0 直接 int() 导致
   `ValueError: invalid literal for int() with base 10: 'false'`（盲测确认）。
   修复为大小写不敏感的布尔解析。

执行位置：products.yml / release.yml Linux 构建、build_windows.ps1、Dockerfile——
pip install evalscope 之后、PyInstaller/docker 打包之前。
"""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

OLD_RECORD = "should_call_tool = record.get('should_call_tool', False)"
OLD_META = "should_call_tool = task_state.metadata.get('should_call_tool', False)"
NEW = (
    "should_call_tool = (str(record.get('should_call_tool', False)).strip().lower() "
    "in {'true', '1', 'yes'} if not isinstance(record.get('should_call_tool', False), bool) "
    "else bool(record.get('should_call_tool', False)))"
)
NEW_META = (
    "should_call_tool = (str(task_state.metadata.get('should_call_tool', False)).strip().lower() "
    "in {'true', '1', 'yes'} if not isinstance(task_state.metadata.get('should_call_tool', False), bool) "
    "else bool(task_state.metadata.get('should_call_tool', False)))"
)


def main() -> int:
    spec = importlib.util.find_spec("evalscope")
    if spec is None or not spec.submodule_search_locations:
        print("patch_evalscope_runtime: evalscope not installed, skip")
        return 0
    pkg_root = Path(list(spec.submodule_search_locations)[0])
    adapter = pkg_root / "benchmarks" / "general_fc" / "general_fc_adapter.py"
    if not adapter.exists():
        print(f"patch_evalscope_runtime: {adapter} not found, skip")
        return 0
    src = adapter.read_text(encoding="utf-8")
    if "patch_evalscope_runtime" in src:
        print("patch_evalscope_runtime: already patched, skip")
        return 0
    expr_record = (
        "should_call_tool = (bool(record.get('should_call_tool', False)) "
        "if isinstance(record.get('should_call_tool', False), bool) "
        "else str(record.get('should_call_tool', False)).strip().lower() in {'true', '1', 'yes'})"
    )
    expr_meta = (
        "should_call_tool = (bool(task_state.metadata.get('should_call_tool', False)) "
        "if isinstance(task_state.metadata.get('should_call_tool', False), bool) "
        "else str(task_state.metadata.get('should_call_tool', False)).strip().lower() in {'true', '1', 'yes'})"
    )
    patched = re.compile(r"( *)should_call_tool = record\.get\('should_call_tool', False\)").sub(
        lambda m: f"{m.group(1)}{expr_record}", src, count=1
    )
    patched = re.compile(r"( *)should_call_tool = task_state\.metadata\.get\('should_call_tool', False\)").sub(
        lambda m: f"{m.group(1)}{expr_meta}", patched, count=1
    )
    if patched == src:
        print("patch_evalscope_runtime: target pattern not found, skip")
        return 0
    adapter.write_text(patched, encoding="utf-8")
    print(f"patch_evalscope_runtime: patched {adapter}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
