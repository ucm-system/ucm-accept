from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import sys
import unicodedata
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import iso_now


def new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(2)


def ensure_dir(path: str | Path) -> Path:
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True)
    return target


def write_text_atomic(path: str | Path, text: str) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(target)
    return target


def write_json_atomic(path: str | Path, data: Any) -> Path:
    return write_text_atomic(path, json.dumps(data, ensure_ascii=False, indent=2))


def read_json(path: str | Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def shell_join(argv: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(arg)) for arg in argv)


def display_width(text: str) -> int:
    width = 0
    for char in str(text):
        if unicodedata.combining(char):
            continue
        width += 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
    return width


def pad_display(text: Any, width: int, align: str = "left") -> str:
    text = str(text)
    current = display_width(text)
    if current > width:
        text = truncate_display(text, width)
        current = display_width(text)
    space = max(0, width - current)
    if align == "right":
        return " " * space + text
    if align == "center":
        left = space // 2
        return " " * left + text + " " * (space - left)
    return text + " " * space


def truncate_display(text: str, width: int) -> str:
    if display_width(text) <= width:
        return text
    if width <= 1:
        return text[:width]
    result = ""
    current = 0
    for char in str(text):
        char_width = 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1
        if current + char_width > width - 1:
            break
        result += char
        current += char_width
    return result + "…"


def render_table(
    headers: Sequence[str],
    rows: Iterable[Sequence[Any]],
    *,
    aligns: Sequence[str] | None = None,
    max_width: int = 56,
) -> str:
    """用 prettytable 渲染终端表格：正确处理中文全角宽度与 ANSI 颜色码对齐。

    prettytable 内置 wcwidth 宽度计算与 ANSI 转义识别，修复旧自绘表格在着色
    单元格（doctor 状态列）下边框错位的问题；单元格超过 ``max_width`` 先截断，
    避免长路径/长说明把终端撑爆。
    """
    from prettytable import PrettyTable

    table = PrettyTable()
    table.field_names = [str(header) for header in headers]
    table.align = "l"
    table.valign = "m"
    table.padding_width = 1
    align_map = {"left": "l", "center": "c", "right": "r"}
    align_list = list(aligns or ["left"] * len(headers))
    for index, name in enumerate(table.field_names):
        align = align_list[index] if index < len(align_list) else "left"
        table.align[name] = align_map.get(align, "l")
    for row in rows:
        cells: list[str] = []
        for index in range(len(table.field_names)):
            value = str(row[index]) if index < len(row) else ""
            visible = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", value)
            if display_width(visible) > max_width:
                value = truncate_display(visible, max_width)
            cells.append(value)
        table.add_row(cells)
    return table.get_string()


def find_latest_report(outputs_root: str | Path = "./outputs") -> Path | None:
    root = Path(outputs_root)
    pointer = root / "latest.txt"
    if pointer.exists():
        try:
            candidate = Path(pointer.read_text(encoding="utf-8").strip())
            if candidate.is_file():
                return candidate
            candidate = pointer.parent / candidate
            if candidate.is_file():
                return candidate
        except OSError:
            pass
    runs = root / "runs"
    if not runs.exists():
        return None
    reports = sorted(runs.glob("*/report.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    return reports[0] if reports else None


def latest_run_dir(outputs_root: str | Path = "./outputs") -> Path | None:
    report = find_latest_report(outputs_root)
    return report.parent if report else None


def set_latest_pointer(outputs_root: str | Path, run_dir: str | Path) -> None:
    root = ensure_dir(outputs_root)
    try:
        relative = Path(run_dir).resolve().relative_to(root.resolve())
        text = str(relative)
    except ValueError:
        text = str(Path(run_dir).resolve())
    write_text_atomic(root / "latest.txt", text + "\n")


def compare_versions(left: str, right: str) -> int:
    def parts(value: str) -> list[int]:
        return [int(item) for item in re.findall(r"\d+", value)[:3]]

    a, b = parts(left), parts(right)
    a += [0] * (3 - len(a))
    b += [0] * (3 - len(b))
    return (a > b) - (a < b)



# Unicode 制表符 → ASCII 映射：evalscope 表格用的是 Unicode 制表符，GBK 终端/查看器
# 按 GBK 解码即成乱码；统一转成 ASCII 结构符，任何编码环境都清晰可读
_BOX_TRANSLATION = str.maketrans({
    "─": "-", "━": "-", "╴": "-", "╶": "-",
    "│": "|", "┃": "|", "║": "|", "╵": "|", "╷": "|",
    "┌": "+", "┐": "+", "└": "+", "┘": "+", "├": "+", "┤": "+",
    "┬": "+", "┴": "+", "┼": "+", "╭": "+", "╮": "+", "╯": "+", "╰": "+",
    "╔": "+", "╗": "+", "╚": "+", "╝": "+", "╠": "+", "╣": "+",
    "╦": "+", "╩": "+", "╬": "+", "╒": "+", "╓": "+", "╕": "+",
    "╘": "+", "╛": "+", "╙": "+", "╞": "+", "╡": "+", "╤": "+", "╧": "+",
    "╪": "+", "╫": "+", "═": "=", "■": "#", "●": "o", "◆": "*",
})


def sha256_file(path: str | Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    """流式计算文件 SHA256，避免多 GB 资产文件整块读入内存导致 OOM。"""
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def clean_user_path(raw: str | Path) -> str:
    """清理用户粘贴的文件路径：去除首尾空白及 Windows「复制文件地址」自带的首尾引号。"""
    text = str(raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
        text = text[1:-1].strip()
    return text


def sanitize_log_line_utf8(text: str) -> str:
    """UTF-8 日志与 Web GUI 清理：仅将 Unicode 制表符转为 ASCII，保留 ✓/✗/▶ 等常用符号。"""
    return text.translate(_BOX_TRANSLATION)


def sanitize_log_line(text: str) -> str:
    """日志行编码兜底：制表符转 ASCII + 无法 GBK 编码的残留字符替换为 '?'，
    保证在 GBK 控制台/查看器下不再出现乱码。"""
    text = text.translate(_BOX_TRANSLATION)
    try:
        text.encode("gbk")
    except UnicodeEncodeError:
        text = text.encode("gbk", errors="replace").decode("gbk")
    return text

def has_desktop() -> bool:
    if sys.platform.startswith("win") or sys.platform == "darwin":
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def tool_available(name: str) -> bool:
    return shutil.which(name) is not None


def redact_secret(text: str, secret: str | None) -> str:
    if secret and len(secret) >= 4:
        return text.replace(secret, "***")
    return text


def safe_filename(text: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z._-]+", "_", text.strip())
    return cleaned or "report"


def relative_artifact(path: str | Path, base: str | Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path(base).resolve()))
    except (ValueError, OSError):
        return str(Path(path))


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def now_text() -> str:
    return iso_now()


def shorten(text: str, limit: int = 160) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def deep_get(data: Any, *keys: str, default: Any = None) -> Any:
    node = data
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return default
        node = node[key]
    return node


def coerce_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("%", "")
    if not text or text in {"-", "—", "N/A", "nan", "None"}:
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    return float(match.group(0)) if match else None


def coerce_int(value: Any) -> int | None:
    number = coerce_float(value)
    return int(number) if number is not None else None


# ---------------------------------------------------------------- 内存与进度辅助
def available_memory_bytes() -> int | None:
    """当前执行机可用内存（字节）；跨 Linux / Windows / cgroup，无法探测返回 None。

    AgentX 256K 在重建数据集阶段会一次性占用大量内存（7GB 机器实测 OOM，16GB 峰值
    约 12.4GB），执行前据此做预检与 ``WEKA_PARALLEL_WORKERS`` 自动降档。
    """
    candidates: list[int] = []
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
        match = re.search(r"MemAvailable:\s+(\d+)\s+kB", meminfo)
        if match:
            candidates.append(int(match.group(1)) * 1024)
    except OSError:
        pass
    # cgroup v2 / v1 内存上限：容器内必须按 limit - usage 估算，不能只看宿主机 MemAvailable
    for limit_path, usage_path in (
        ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory.current"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", "/sys/fs/cgroup/memory/memory.usage_in_bytes"),
    ):
        try:
            raw = Path(limit_path).read_text(encoding="utf-8").strip()
            if not raw or raw == "max":
                continue
            limit = int(raw)
            if limit >= 1 << 50:  # 未设上限的哨兵值
                continue
            usage = int(Path(usage_path).read_text(encoding="utf-8").strip())
            candidates.append(max(0, limit - usage))
        except (OSError, ValueError):
            continue
    if candidates:
        return min(candidates)
    if os.name == "nt":
        try:
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullAvailPhys)
        except Exception:  # noqa: BLE001 - 探测失败按未知处理
            return None
    return None


def memory_gb_text(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "未知"
    return f"{num_bytes / 2**30:.1f} GB"


def auto_weka_workers(available_bytes: int | None) -> int:
    """按可用内存给出 WEKA_PARALLEL_WORKERS 建议值（1 = 串行重建，最省内存）。"""
    if not available_bytes or available_bytes <= 0:
        return 2
    gb = available_bytes / 2**30
    if gb < 10:
        return 1
    if gb < 14:
        return 2
    if gb < 20:
        return 4
    cpu = os.cpu_count() or 4
    return max(4, min(8, cpu - 1))


def resolve_weka_workers(
    configured: Any = "auto", available_bytes: int | None = None
) -> tuple[int, str]:
    """解析 WEKA_PARALLEL_WORKERS 配置，返回 (worker 数, 来源 auto|config)。"""
    raw = str(configured if configured not in (None, "") else "auto").strip().lower()
    avail = available_memory_bytes() if available_bytes is None else available_bytes
    if raw in {"auto", "0", ""}:
        return auto_weka_workers(avail), "auto"
    try:
        return max(1, min(64, int(raw))), "config"
    except (TypeError, ValueError):
        return auto_weka_workers(avail), "auto"
