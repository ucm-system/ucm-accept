"""Vdbench config generator, runner, and result/bottleneck analyzer for UCM storage diagnosis."""

from __future__ import annotations

import os
import re
import shutil
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any


def find_vdbench_bin() -> Path | None:
    """Locate vdbench executable via VDBENCH_HOME, /opt/vdbench50407, or PATH."""
    candidates = [
        os.environ.get("VDBENCH_HOME", "").strip(),
        "/opt/vdbench50407",
        "/opt/vdbench",
    ]
    for base in candidates:
        if not base:
            continue
        p = Path(base) / "vdbench"
        if p.is_file():
            return p
    found = shutil.which("vdbench")
    return Path(found) if found else None


def build_vdbench_config(
    *,
    test_dir: str,
    mode: str = "wr",
    elapsed: int = 30,
    warmup: int = 5,
    interval: int = 1,
    threads: int = 32,
    xfersize: str = "64k",
    width: int = 64,
    depth: int = 1,
    files: int = 1,
    file_size: str = "8M",
    openflags: str = "o_direct",
) -> str:
    """Generate a vdbench .vdb config matching UCM storage benchmark patterns (w/r/rw/wr)."""
    mode_norm = mode.strip().lower()
    if mode_norm not in {"w", "r", "rw", "wr"}:
        raise ValueError(f"不支持的 vdbench 模式：{mode}（可选：w / r / rw / wr）")

    flag_clause = f",openflags={openflags}" if openflags and openflags.lower() != "none" else ""
    lines = [
        "messagescan=no",
        f"fsd=default{flag_clause},width={width},depth={depth},files={files},size={file_size}",
        f"fsd=fsd1,anchor={test_dir}",
        "",
        (
            f"fwd=format{flag_clause},fileio=sequential,fileselect=random,"
            f"xfersize={xfersize},threads={threads}"
        ),
    ]
    if mode_norm == "w":
        lines += [
            f"fwd=fwd1,fsd=fsd1,operation=write,xfersize={xfersize},threads={threads}{flag_clause}",
            "",
            f"rd=rd1,fwd=fwd1,fwdrate=max,format=yes,elapsed={elapsed},warmup={warmup},interval={interval}",
        ]
    elif mode_norm == "r":
        lines += [
            f"fwd=fwd_prep,fsd=fsd1,operation=write,xfersize={xfersize},threads={threads}{flag_clause}",
            f"fwd=fwd_read,fsd=fsd1,operation=read,xfersize={xfersize},threads={threads}{flag_clause}",
            "",
            "rd=rd_prep,fwd=fwd_prep,fwdrate=max,format=only,elapsed=1,warmup=0,interval=1",
            f"rd=rd_read,fwd=fwd_read,fwdrate=max,format=no,elapsed={elapsed},warmup={warmup},interval={interval}",
        ]
    elif mode_norm == "rw":
        lines += [
            f"fwd=fwd_write,fsd=fsd1,operation=write,xfersize={xfersize},threads={threads}{flag_clause}",
            f"fwd=fwd_read,fsd=fsd1,operation=read,xfersize={xfersize},threads={threads}{flag_clause}",
            "",
            f"rd=rd1,fwd=fwd_write fwd_read,fwdrate=max,format=yes,elapsed={elapsed},warmup={warmup},interval={interval}",
        ]
    else:  # wr
        lines += [
            f"fwd=fwd_write,fsd=fsd1,operation=write,xfersize={xfersize},threads={threads}{flag_clause}",
            f"fwd=fwd_read,fsd=fsd1,operation=read,xfersize={xfersize},threads={threads}{flag_clause}",
            "",
            f"rd=rd_write,fwd=fwd_write,fwdrate=max,format=yes,elapsed={elapsed},warmup={warmup},interval={interval}",
            f"rd=rd_read,fwd=fwd_read,fwdrate=max,format=no,elapsed={elapsed},warmup={warmup},interval={interval}",
        ]
    return "\n".join(lines) + "\n"


def parse_vdbench_config(text: str) -> dict[str, Any]:
    """Extract key storage workload parameters from a .vdb / .cfg file."""
    info: dict[str, Any] = {
        "anchors": [],
        "openflags": [],
        "xfersizes": [],
        "threads": [],
        "operations": [],
        "elapsed": [],
        "file_sizes": [],
        "widths": [],
    }
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("*", "#")):
            continue
        for key, pat in (
            ("anchors", r"anchor=([^\s,]+)"),
            ("openflags", r"openflags=([^\s,]+)"),
            ("xfersizes", r"xfersize=([^\s,]+)"),
            ("threads", r"threads=(\d+)"),
            ("operations", r"operation=([^\s,]+)"),
            ("elapsed", r"elapsed=(\d+)"),
            ("file_sizes", r"size=([^\s,]+)"),
            ("widths", r"width=(\d+)"),
        ):
            for m in re.findall(pat, line, flags=re.IGNORECASE):
                if m not in info[key]:
                    info[key].append(m)
    return info


# Matches vdbench summary/totals lines like:
# 16:42:01.001   avg_2-30   12500.50   781.28   64000   10.12   ...
_ROW_RE = re.compile(
    r"^\s*(\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+(\S+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)"
)


def parse_vdbench_summary(text: str) -> dict[str, Any]:
    """Parse vdbench summary.html / totals.html / stdout into structured throughput/IOPS/latency stats."""
    clean = re.sub(r"<[^>]+>", "", text)
    intervals: list[dict[str, Any]] = []
    averages: list[dict[str, Any]] = []
    current_rd = ""
    errors: list[str] = []

    for raw_line in clean.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "RD=" in line or line.startswith("Starting RD="):
            current_rd = line[:120]
        if any(tok in line.lower() for tok in ("error", "exception", "abort", "failed", "cannot open")):
            if len(errors) < 12:
                errors.append(line[:200])
        m = _ROW_RE.match(line)
        if not m:
            continue
        ts, interval_tok, iops_s, mbps_s, xfer_s, resp_s = m.groups()
        try:
            row = {
                "time": ts,
                "interval": interval_tok,
                "rd": current_rd,
                "iops": float(iops_s),
                "mb_per_sec": float(mbps_s),
                "xfer_bytes": float(xfer_s),
                "resp_ms": float(resp_s),
            }
        except ValueError:
            continue
        if interval_tok.lower().startswith("avg"):
            averages.append(row)
        elif interval_tok.isdigit():
            intervals.append(row)

    mb_vals = [r["mb_per_sec"] for r in intervals]
    iops_vals = [r["iops"] for r in intervals]
    resp_vals = [r["resp_ms"] for r in intervals]

    stats: dict[str, Any] = {}
    if mb_vals:
        mb_sorted = sorted(mb_vals)
        resp_sorted = sorted(resp_vals)
        stats = {
            "sample_count": len(intervals),
            "mb_per_sec": {
                "avg": round(statistics.mean(mb_vals), 2),
                "min": round(min(mb_vals), 2),
                "max": round(max(mb_vals), 2),
                "p10": round(mb_sorted[max(0, int(len(mb_sorted) * 0.1) - 1)], 2),
            },
            "iops": {
                "avg": round(statistics.mean(iops_vals), 2),
                "min": round(min(iops_vals), 2),
                "max": round(max(iops_vals), 2),
            },
            "resp_ms": {
                "avg": round(statistics.mean(resp_vals), 2),
                "min": round(min(resp_vals), 2),
                "p95": round(resp_sorted[min(len(resp_sorted) - 1, int(len(resp_sorted) * 0.95))], 2),
                "max": round(max(resp_vals), 2),
            },
        }

    hints = diagnose_vdbench_bottlenecks(stats, averages, errors)
    return {
        "averages": averages,
        "stats": stats,
        "errors": errors,
        "bottleneck_hints": hints,
    }


def diagnose_vdbench_bottlenecks(
    stats: dict[str, Any],
    averages: list[dict[str, Any]],
    errors: list[str],
) -> list[str]:
    """Generate deterministic storage bottleneck hints from parsed vdbench numbers."""
    hints: list[str] = []
    if errors:
        hints.append(f"检测到 {len(errors)} 条异常/报错日志，请优先检查权限、o_direct 支持或文件系统挂载状态。")
    mb_avg = (stats.get("mb_per_sec") or {}).get("avg")
    mb_min = (stats.get("mb_per_sec") or {}).get("min")
    resp_avg = (stats.get("resp_ms") or {}).get("avg")
    resp_max = (stats.get("resp_ms") or {}).get("max")

    if mb_avg is None and averages:
        mb_avg = averages[-1].get("mb_per_sec")
        resp_avg = averages[-1].get("resp_ms")

    if mb_avg is not None and resp_avg is not None:
        if resp_avg >= 50.0 and mb_avg < 200.0:
            hints.append(
                f"高延迟（平均 {resp_avg}ms）+ 低吞吐（{mb_avg} MB/s）：典型存储后端拥塞、NFS 单连接瓶颈或网络丢包；"
                "建议检查 mount 参数（nconnect=8/16、rsize/wsize=1048576）、网卡速率/丢包与后端存储队列深度。"
            )
        elif resp_avg < 5.0 and mb_avg < 300.0:
            hints.append(
                f"延迟很低（{resp_avg}ms）但吞吐偏低（{mb_avg} MB/s）：说明客户端未压满；"
                "建议调大 threads、width 或 xfersize（如 256k/1m）复测上限。"
            )
        if resp_max is not None and resp_avg > 0 and resp_max > resp_avg * 5 and resp_max > 30:
            hints.append(
                f"存在明显长尾毛刺（最大延迟 {resp_max}ms >> 平均 {resp_avg}ms）：可能由脏页刷盘、GC/compaction 或共享存储争抢引起。"
            )
        if mb_min is not None and mb_avg > 0 and mb_min < mb_avg * 0.35:
            hints.append(
                f"吞吐波动剧烈（最低 {mb_min} MB/s vs 平均 {mb_avg} MB/s）：建议核查共享存储带宽限流或后台周期任务。"
            )
    if not hints:
        hints.append("未发现明显异常毛刺；可结合具体存储类型（本地 NVMe / NFS / 分布式存储）对比标称带宽评估。")
    return hints


def run_vdbench_benchmark(
    *,
    outputs_root: Path,
    test_dir: str = "",
    config_path: str = "",
    mode: str = "wr",
    elapsed: int = 30,
    warmup: int = 5,
    interval: int = 1,
    threads: int = 32,
    xfersize: str = "64k",
    width: int = 64,
    file_size: str = "8M",
    openflags: str = "o_direct",
    timeout_s: int = 600,
) -> dict[str, Any]:
    """Execute vdbench and return parsed metrics, config, and output paths."""
    vdb_bin = find_vdbench_bin()
    if vdb_bin is None:
        return {
            "ok": False,
            "error": (
                "未找到 vdbench 可执行文件（已查 VDBENCH_HOME、/opt/vdbench50407、PATH）。"
                "请在内置 vdbench 的 Docker 镜像中运行，或设置 VDBENCH_HOME 指向解压目录。"
            ),
        }

    run_dir = outputs_root / "diagnostics" / "vdbench" / f"vdb-{time.strftime('%Y%m%d_%H%M%S')}-{mode}"
    run_dir.mkdir(parents=True, exist_ok=True)
    out_dir = run_dir / "output"
    out_dir.mkdir(parents=True, exist_ok=True)

    if config_path:
        cfg_file = Path(config_path).expanduser().resolve()
        if not cfg_file.is_file():
            return {"ok": False, "error": f"指定的 vdbench 配置文件不存在：{cfg_file}"}
        cfg_text = cfg_file.read_text(encoding="utf-8", errors="replace")
    else:
        target_dir = test_dir.strip() or str(run_dir / "scratch_anchor")
        Path(target_dir).mkdir(parents=True, exist_ok=True)
        cfg_text = build_vdbench_config(
            test_dir=target_dir,
            mode=mode,
            elapsed=max(5, min(int(elapsed), 3600)),
            warmup=max(0, min(int(warmup), 300)),
            interval=max(1, min(int(interval), 60)),
            threads=max(1, min(int(threads), 512)),
            xfersize=xfersize,
            width=max(1, min(int(width), 8192)),
            file_size=file_size,
            openflags=openflags,
        )
        cfg_file = run_dir / "workload.vdb"
        cfg_file.write_text(cfg_text, encoding="utf-8")

    cmd = [str(vdb_bin), "-f", str(cfg_file), "-o", str(out_dir)]
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(vdb_bin.parent),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(30, min(int(timeout_s), 3600)),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"vdbench 执行超时（>{timeout_s}s）", "run_dir": str(run_dir)}
    except OSError as exc:
        return {"ok": False, "error": f"启动 vdbench 失败：{exc}", "run_dir": str(run_dir)}

    duration_s = round(time.perf_counter() - started, 1)
    log_text = (proc.stdout or "") + ("\n--- stderr ---\n" + proc.stderr if proc.stderr else "")
    (run_dir / "vdbench.log").write_text(log_text, encoding="utf-8")

    summary_file = out_dir / "summary.html"
    totals_file = out_dir / "totals.html"
    raw_summary = ""
    if summary_file.is_file():
        raw_summary = summary_file.read_text(encoding="utf-8", errors="replace")
    elif totals_file.is_file():
        raw_summary = totals_file.read_text(encoding="utf-8", errors="replace")
    else:
        raw_summary = log_text

    parsed = parse_vdbench_summary(raw_summary)
    return {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "duration_s": duration_s,
        "run_dir": str(run_dir),
        "config_file": str(cfg_file),
        "config_parsed": parse_vdbench_config(cfg_text),
        "summary_file": str(summary_file) if summary_file.is_file() else "",
        "parsed": parsed,
        "log_tail": "\n".join(log_text.splitlines()[-40:]),
    }
