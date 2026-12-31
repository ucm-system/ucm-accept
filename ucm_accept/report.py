from __future__ import annotations

import html
import os
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from .errors import PDFExportError
from .models import (
    ITEM_KEYS,
    STATUS_LABELS,
    AcceptanceReport,
    ItemResult,
    Status,
    human_duration,
    percent,
)

CSS = r"""
:root{
  --ink:#1d1d1f; --muted:#86868b; --line:#e8e8ed; --bg:#f5f5f7; --card:#ffffff;
  --brand:#1d1d1f; --brand2:#0071e3; --accent:#0071e3; --accent-soft:#e5f0ff;
  --amber:#9a6a00; --amber-soft:#fff6e0; --red:#c21b17; --red-soft:#ffecec;
  --green:#1d7a3d; --green-soft:#e8f9ee;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{margin:0;background:var(--bg);color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display","SF Pro Text","Segoe UI","Microsoft YaHei",
  "Noto Sans CJK SC","PingFang SC","Hiragino Sans GB",sans-serif;font-size:14px;line-height:1.65;
  -webkit-font-smoothing:antialiased}
a{color:var(--brand2)}
code,pre{font-family:"SFMono-Regular",Consolas,"Liberation Mono",Menlo,monospace}
/* 长命令自动换行：避免单行命令把报告撑出横向滚动条 */
pre.code{white-space:pre-wrap;word-break:break-all;overflow-wrap:anywhere}
.hero{background:var(--card);color:var(--ink);
  padding:36px 40px 32px;position:relative;overflow:hidden;border-bottom:1px solid var(--line)}
.hero .wrap{max-width:1180px;margin:0 auto;position:relative;z-index:1}
.eyebrow{font-size:12px;letter-spacing:.18em;text-transform:uppercase;color:var(--muted);font-weight:600}
.hero h1{margin:10px 0 10px;font-size:32px;line-height:1.15;font-weight:700;letter-spacing:-.02em}
.hero .sub{color:var(--muted);max-width:820px;margin:0;font-size:14px}
.hero-meta{display:flex;flex-wrap:wrap;gap:8px 22px;margin-top:18px;color:var(--muted);font-size:12.5px}
.hero-meta b{color:var(--ink);font-weight:600}
.mode-pill{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);
  background:var(--accent-soft);border-radius:999px;padding:3px 11px;font-size:12px;color:#0062c4}
main{max-width:1180px;margin:0 auto;padding:24px 28px 56px}
.banner{border-radius:12px;padding:14px 18px;margin:18px 0;border:1px solid;font-size:13.5px}
.banner.warn{background:var(--amber-soft);border-color:#f3d19b;color:#7c4a03}
.banner.info{background:#eff6ff;border-color:#bfdbfe;color:#1e3a8a}
.banner strong{font-weight:700}
.verdict{display:grid;grid-template-columns:176px 1fr;gap:24px;align-items:center;
  background:var(--card);border:none;border-radius:24px;padding:24px 28px;
  margin-top:0;position:relative;box-shadow:0 4px 12px rgba(0,0,0,.04)}
.verdict-badge{border-radius:16px;padding:18px 12px;text-align:center;color:#fff;
  background:var(--accent);box-shadow:0 4px 14px rgba(0,113,227,.30)}
.verdict-badge .label{font-size:11px;letter-spacing:.16em;opacity:.85}
.verdict-badge .value{font-size:27px;font-weight:800;line-height:1.25;margin-top:3px}
.verdict h2{font-size:17px;margin:0 0 6px}
.verdict ul{margin:4px 0 0;padding-left:20px;color:var(--muted)}
.verdict li{margin:2px 0;overflow-wrap:anywhere;word-break:normal}
.section{background:var(--card);border:none;border-radius:24px;padding:24px 28px;
  margin-top:20px;box-shadow:0 4px 12px rgba(0,0,0,.04)}
.signoff{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-top:16px;padding-top:14px;border-top:1px dashed var(--line)}
.signoff .box{border:1px solid var(--line);border-radius:12px;padding:14px 16px;background:var(--bg)}
.signoff .box .title{font-weight:700;font-size:13px;margin-bottom:10px}
.signoff .box .line{font-size:12.5px;color:var(--muted);margin:10px 0 0;border-bottom:1px solid var(--line-2,#d2d2d7);padding-bottom:6px}
.section>h2{font-size:19px;margin:0 0 4px;display:flex;align-items:center;gap:9px}
.section>h2 .num{font-size:12px;color:#fff;background:var(--blue,#0071e3);border-radius:999px;
  min-width:24px;height:24px;display:inline-flex;align-items:center;justify-content:center;font-weight:700}
.section .lead{color:var(--muted);margin:0 0 16px;font-size:13px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px}
.kv{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:var(--bg)}
.kv .k{color:var(--muted);font-size:11.5px;letter-spacing:.03em}
.kv .v{font-weight:650;font-size:15px;margin-top:2px;overflow-wrap:anywhere}
.kv.endpoint{grid-column:span 2}
.kv.endpoint .v{font-size:13px}
.metric{background:var(--bg);border:1px solid var(--line);border-left:3px solid var(--blue,#0071e3);
  border-radius:12px;padding:13px 15px}
.metric .k{font-size:11.5px;color:var(--muted);font-weight:600}
.metric .v{font-size:22px;font-weight:750;color:var(--brand2);margin-top:3px;line-height:1.2;font-variant-numeric:tabular-nums}
.metric .s{font-size:11.5px;color:var(--muted);margin-top:3px}
table{width:100%;border-collapse:collapse;margin:10px 0 2px;font-size:12.6px}
th,td{border-bottom:1px solid var(--line);padding:8px 9px;text-align:left;vertical-align:top;overflow-wrap:anywhere;word-break:normal}
th{background:var(--bg);color:#424245;font-weight:650;white-space:nowrap}
tbody tr:nth-child(even) td{background:#fafbfd}
tbody tr:hover td{background:#f0f6ff}
tbody tr:last-child td{border-bottom:none}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.heat-wrap{position:relative;display:inline-flex;align-items:center;justify-content:flex-end;min-width:74px;padding:2px 6px;border-radius:6px;overflow:hidden}
.heat-bar{position:absolute;left:0;top:0;bottom:0;background:rgba(0,113,227,.14);border-radius:6px;pointer-events:none}
.heat-val{position:relative;z-index:1;font-weight:650}
.report-nav{position:sticky;top:0;z-index:30;background:rgba(255,255,255,.92);backdrop-filter:blur(12px);
  border-bottom:1px solid var(--line);padding:10px 28px}
.report-nav .nav-inner{max-width:1180px;margin:0 auto;display:flex;gap:14px;flex-wrap:wrap;align-items:center;font-size:12.5px;font-weight:600}
.report-nav a{color:#424245;text-decoration:none;padding:4px 10px;border-radius:999px}
.report-nav a:hover{background:rgba(0,113,227,.10);color:#0071e3}
.table-wrap{overflow-x:auto}
.stack-bar{display:flex;height:12px;border-radius:999px;overflow:hidden;background:#e9e9eb;margin:8px 0 6px}
.stack-bar span{display:block;height:100%}
.stack-legend{display:flex;gap:14px;flex-wrap:wrap;font-size:11.5px;color:var(--muted);margin-bottom:8px}
.stack-legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;vertical-align:middle}
.cache-ext{margin-top:12px;padding:12px 14px;border:1px solid var(--line);border-radius:12px;background:#fbfcfe}
.cache-ext h4{margin:0 0 6px;font-size:13px;color:#334155}
.pill{display:inline-flex;align-items:center;gap:5px;border-radius:999px;padding:2px 9px;
  font-size:11.5px;font-weight:650;border:1px solid}
.pill.passed{color:var(--green);background:var(--green-soft);border-color:#b7e4c3}
.pill.warning{color:var(--amber);background:var(--amber-soft);border-color:#f2d19a}
.pill.failed{color:var(--red);background:var(--red-soft);border-color:#f2c0c0}
.pill.pending,.pill.skipped{color:#475569;background:#f1f5f9;border-color:#dbe3ec}
.pill.running{color:#1d4ed8;background:#eff6ff;border-color:#bfdbfe}
.chart{margin:14px 0 4px;background:#fbfcfe;border:1px solid var(--line);border-radius:12px;padding:12px}
.chart h3{margin:0 0 4px;font-size:13.5px;color:#334155}
.chart p{margin:0 0 4px;color:var(--muted);font-size:11.5px}
.chart svg{width:100%;height:auto;display:block}
.charts-2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.callout{border-left:4px solid var(--amber);background:var(--amber-soft);padding:10px 14px;
  border-radius:0 9px 9px 0;margin:12px 0;color:#6b4103;font-size:13px}
.callout.bad{border-color:var(--red);background:var(--red-soft);color:#7f1d1d}
.callout.good{border-color:var(--green);background:var(--green-soft);color:#14532d}
.callout.info{border-color:#0071e3;background:#e5f0ff;color:#0062c4}
.details{border:1px solid var(--line);border-radius:10px;margin:10px 0;background:#fcfdff}
.details summary{cursor:pointer;padding:10px 14px;font-weight:600;color:#334155}
.details .body{padding:2px 14px 14px;border-top:1px solid var(--line)}
.raw-list{list-style:none;margin:8px 0 0;padding:0}
.raw-list li{display:flex;gap:10px;justify-content:space-between;border-bottom:1px dashed var(--line);
  padding:7px 0;font-size:12.5px;flex-wrap:wrap}
.raw-list li:last-child{border-bottom:none}
.raw-list .path{color:#334155;word-break:break-all}
.muted{color:var(--muted)}
.small{font-size:12px}
.right{text-align:right}
footer{max-width:1180px;margin:0 auto;padding:0 28px 40px;color:var(--muted);font-size:12px}
.print-btn{border:1px solid var(--line);background:#fff;color:var(--brand2);border-radius:9px;
  padding:7px 13px;font-size:12.5px;cursor:pointer}
.print-btn:hover{background:#f5f9ff}
.header-actions{display:flex;justify-content:flex-end;margin:14px 0 0}
.empty{padding:16px;border:1px dashed var(--line);border-radius:10px;color:var(--muted);background:#fbfcfe}
@media (max-width:800px){
  .hero{padding:26px 20px}
  main{padding:18px 14px 40px}
  .verdict{grid-template-columns:1fr;margin-top:0}
  .charts-2{grid-template-columns:1fr}
  .kv.endpoint{grid-column:span 1}
  .section{padding:18px 15px}
}
@media print{
  body{background:#fff;font-size:11.5px}
  .hero{padding:24px 26px}
  .hero:after{display:none}
  main{padding:16px 0 0;max-width:none}
  .verdict{margin-top:0;box-shadow:none;break-inside:avoid}
  .section{box-shadow:none;margin-top:14px;border-color:#cbd5e1}
  .chart,.metric,.signoff,tr{break-inside:avoid;page-break-inside:avoid}
  .print-btn,.no-print{display:none!important}
  .details .body{display:block!important}
  footer{max-width:none}
  *{-webkit-print-color-adjust:exact;print-color-adjust:exact}
}
"""


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _fmt(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}{suffix}"


def _fmt_int(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return esc(value)


def _status_pill(status: Status | str) -> str:
    if isinstance(status, str):
        try:
            status = Status(status)
        except ValueError:
            status = Status.PENDING
    return f'<span class="pill {status.value}">{esc(STATUS_LABELS[status])}</span>'


def _parse_dt(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _total_duration(report: AcceptanceReport) -> str:
    start = _parse_dt(report.started_at)
    end = _parse_dt(report.finished_at)
    if start and end:
        return human_duration((end - start).total_seconds())
    return "—"


def _time_text(value: str) -> str:
    dt = _parse_dt(value)
    if not dt:
        return esc(value or "—")
    return dt.strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------- charts
def _svg_text(x: float, y: float, text: str, **attrs: Any) -> str:
    options = {"font-size": "11", "fill": "#64748b", "text-anchor": "middle"}
    options.update(attrs)
    attr_text = " ".join(f'{key}="{esc(value)}"' for key, value in options.items())
    return f'<text x="{x:.1f}" y="{y:.1f}" {attr_text}>{esc(text)}</text>'


def _axis_label(value: float) -> str:
    if abs(value) >= 1000:
        return f"{value / 1000:g}k"
    if abs(value) >= 100:
        return f"{value:.0f}"
    if abs(value) >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}"


def svg_line_chart(
    points: Sequence[Any],
    value_fn,
    *,
    title: str,
    unit: str,
    color: str = "#2563eb",
    threshold: float | None = None,
    threshold_label: str = "",
    width: int = 760,
    height: int = 250,
) -> str:
    """单指标折线图；单点时退化为点图，避免出现误导性的斜率。"""
    values = []
    for point in points:
        value = value_fn(point)
        if value is not None:
            concurrency = point.get("concurrency") if isinstance(point, dict) else getattr(point, "concurrency", None)
            if concurrency is not None:
                values.append((float(concurrency), float(value)))
    if not values:
        return f'<div class="empty">暂无可绘制的{esc(title)}数据</div>'
    values.sort(key=lambda item: item[0])
    left, right, top, bottom = 58, 22, 18, 42
    plot_w, plot_h = width - left - right, height - top - bottom
    xs = [item[0] for item in values]
    ys = [item[1] for item in values]
    x_min, x_max = min(xs), max(xs)
    if x_max == x_min:
        x_min, x_max = max(0, x_min * 0.8), x_max * 1.2 or 1
    y_max = max(ys) * 1.12 or 1
    if threshold is not None:
        y_max = max(y_max, threshold * 1.18)
    y_min = 0.0

    def sx(value: float) -> float:
        return left + (value - x_min) / (x_max - x_min) * plot_w

    def sy(value: float) -> float:
        return top + plot_h - (value - y_min) / (y_max - y_min) * plot_h

    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{esc(title)}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff" rx="6"/>',
    ]
    for tick in range(5):
        value = y_min + (y_max - y_min) * tick / 4
        y = sy(value)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" stroke="#e6ebf2"/>')
        parts.append(_svg_text(left - 8, y + 3.5, _axis_label(value), **{"text-anchor": "end"}))
    if len(set(xs)) == 1:
        x_val = xs[0]
        cx = sx(x_val)
        parts.append(f'<line x1="{cx:.1f}" y1="{top}" x2="{cx:.1f}" y2="{top+plot_h}" stroke="#f0f3f8"/>')
        parts.append(_svg_text(cx, height - 22, f"{x_val:.0f}"))
    else:
        seen_x: set[str] = set()
        for tick in range(5):
            value = x_min + (x_max - x_min) * tick / 4
            label_x = f"{value:.0f}"
            if label_x in seen_x:
                continue
            seen_x.add(label_x)
            x = sx(value)
            parts.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top+plot_h}" stroke="#f0f3f8"/>')
            parts.append(_svg_text(x, height - 22, label_x))
    if threshold is not None:
        y = sy(threshold)
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" '
            f'stroke="#d97706" stroke-width="1.4" stroke-dasharray="6 4"/>'
        )
        label = threshold_label or f"目标 {threshold:g}{unit}"
        parts.append(_svg_text(width - right - 4, y - 7, label, **{"text-anchor": "end", "fill": "#b45309"}))
    if len(values) > 1:
        path = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in values)
        parts.append(f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="2.2"/>')
    for x, y in values:
        parts.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="4.2" fill="#fff" stroke="{color}" stroke-width="2"/>')
        label = f"{y:.2f}" if abs(y) < 10 else f"{y:.1f}"
        parts.append(_svg_text(sx(x), sy(y) - 9, label, fill=color, **{"font-weight": "600"}))
    parts.append(_svg_text(left + plot_w / 2, height - 4, "并发", fill="#94a3b8"))
    parts.append(_svg_text(13, top + plot_h / 2, unit, fill="#94a3b8", transform=f"rotate(-90 13 {top + plot_h / 2})"))
    parts.append("</svg>")
    return "".join(parts)


def svg_multi_line_chart(
    series: Sequence[dict[str, Any]],
    *,
    title: str,
    unit: str,
    threshold: float | None = None,
    threshold_label: str = "",
    width: int = 760,
    height: int = 265,
) -> str:
    """多组折线图：每组压测口径单独成线并带图例，避免多组同并发点连成锯齿。"""
    valid_series = [s for s in series if s.get("points")]
    if not valid_series:
        return f'<div class="empty">暂无可绘制的{esc(title)}数据</div>'
    all_xy = [(x, y) for s in valid_series for x, y in s["points"]]
    left, right, top, bottom = 58, 22, 18, 56
    plot_w, plot_h = width - left - right, height - top - bottom
    xs = [item[0] for item in all_xy]
    ys = [item[1] for item in all_xy]
    x_min, x_max = min(xs), max(xs)
    if x_max == x_min:
        x_min, x_max = max(0.0, x_min * 0.8), x_max * 1.2 or 1.0
    y_max = max(ys) * 1.12 or 1.0
    if threshold is not None:
        y_max = max(y_max, threshold * 1.18)
    y_min = 0.0

    def sx(value: float) -> float:
        return left + (value - x_min) / (x_max - x_min) * plot_w

    def sy(value: float) -> float:
        return top + plot_h - (value - y_min) / (y_max - y_min) * plot_h

    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{esc(title)}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff" rx="6"/>',
    ]
    for tick in range(5):
        value = y_min + (y_max - y_min) * tick / 4
        y = sy(value)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" stroke="#e6ebf2"/>')
        parts.append(_svg_text(left - 8, y + 3.5, _axis_label(value), **{"text-anchor": "end"}))
    if len(set(xs)) == 1:
        x_val = xs[0]
        cx = sx(x_val)
        parts.append(f'<line x1="{cx:.1f}" y1="{top}" x2="{cx:.1f}" y2="{top+plot_h}" stroke="#f0f3f8"/>')
        parts.append(_svg_text(cx, top + plot_h + 15, f"{x_val:.0f}"))
    else:
        seen_x = set()
        for tick in range(5):
            value = x_min + (x_max - x_min) * tick / 4
            label_x = f"{value:.0f}"
            if label_x in seen_x:
                continue
            seen_x.add(label_x)
            x = sx(value)
            parts.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top+plot_h}" stroke="#f0f3f8"/>')
            parts.append(_svg_text(x, top + plot_h + 15, label_x))
    if threshold is not None:
        y = sy(threshold)
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" '
            f'stroke="#d97706" stroke-width="1.4" stroke-dasharray="6 4"/>'
        )
        label = threshold_label or f"目标 {threshold:g}{unit}"
        parts.append(_svg_text(width - right - 4, y - 7, label, **{"text-anchor": "end", "fill": "#b45309"}))
    for s in valid_series:
        pts = sorted(s["points"], key=lambda item: item[0])
        color = s["color"]
        if len(pts) > 1:
            path = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in pts)
            parts.append(f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="2.2"/>')
        for x, y in pts:
            parts.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="4.0" fill="#fff" stroke="{color}" stroke-width="2"/>')
            val_label = f"{y:.2f}" if abs(y) < 10 else f"{y:.1f}"
            parts.append(_svg_text(sx(x), sy(y) - 8, val_label, fill=color, **{"font-weight": "600"}))
    parts.append(_svg_text(left + plot_w / 2, top + plot_h + 30, "并发", fill="#94a3b8"))
    legend_x = left
    legend_y = height - 8
    for s in valid_series:
        label = str(s.get("label", ""))
        parts.append(f'<rect x="{legend_x}" y="{legend_y - 9}" width="9" height="9" rx="2" fill="{s["color"]}"/>')
        parts.append(_svg_text(legend_x + 13, legend_y, label, **{"text-anchor": "start"}))
        legend_x += 22 + len(label) * 9 + 14
    parts.append(_svg_text(13, top + plot_h / 2, unit, fill="#94a3b8", transform=f"rotate(-90 13 {top + plot_h / 2})"))
    parts.append("</svg>")
    return "".join(parts)


def svg_accuracy_bars(
    labels: Sequence[str],
    series_list: Sequence[Sequence[float | None]],
    *,
    width: int = 760,
    height: int = 250,
) -> str:
    if not labels:
        return '<div class="empty">暂无精度数据</div>'
    left, right, top, bottom = 58, 22, 18, 46
    plot_w, plot_h = width - left - right, height - top - bottom
    colors = ["#0071e3", "#ff9500", "#34c759", "#af52de", "#30b0c7"]
    n_series = max(1, len(series_list))
    groups = len(labels)
    group_w = plot_w / max(1, groups)
    bar_w = min(28, (group_w * 0.72) / n_series)
    gap = 4
    total_w = n_series * bar_w + (n_series - 1) * gap
    parts = [
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="精度各遍结果对比">',
        '<rect width="100%" height="100%" fill="#ffffff" rx="6"/>',
    ]
    for tick in range(5):
        value = tick / 4
        y = top + plot_h - value * plot_h
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" stroke="#e6ebf2"/>')
        parts.append(_svg_text(left - 8, y + 3.5, f"{value*100:.0f}%", **{"text-anchor": "end"}))
    for index, label in enumerate(labels):
        center = left + group_w * (index + 0.5)
        parts.append(_svg_text(center, height - 20, label))
        start_x = center - total_w / 2
        for series_index, series in enumerate(series_list):
            value = series[index] if index < len(series) else None
            if value is None:
                continue
            value = max(0.0, min(1.0, float(value)))
            x = start_x + series_index * (bar_w + gap)
            y = top + plot_h - value * plot_h
            color = colors[series_index % len(colors)]
            parts.append(
                f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{top+plot_h-y:.1f}" '
                f'rx="3" fill="{color}" opacity="0.88"/>'
            )
            parts.append(_svg_text(x + bar_w / 2, y - 5, f"{value*100:.1f}", fill=color))
    legend_y = height - 4
    for index in range(n_series):
        x = left + index * 86
        color = colors[index % len(colors)]
        parts.append(f'<rect x="{x}" y="{legend_y-9}" width="9" height="9" rx="2" fill="{color}"/>')
        parts.append(_svg_text(x + 13, legend_y, f"第 {index + 1} 遍", **{"text-anchor": "start"}))
    parts.append("</svg>")
    return "".join(parts)


# -------------------------------------------------------------------- sections
def _cache_cell(metrics: dict[str, Any] | None, kind: str) -> str:
    """格式化 HBM 或外部缓存命中率单元格（含 hit/query token 提示）。"""
    if not isinstance(metrics, dict) or not metrics.get("available"):
        return "—"
    if kind == "hbm":
        rate = metrics.get("hbm_hit_rate")
        if rate is None:
            return "—"
        if metrics.get("rate_kind") == "gauge":
            return f"{percent(rate)} <span class='small muted'>(gauge)</span>"
        h, q = metrics.get("hbm_hits"), metrics.get("hbm_queries")
        tip = f" title='HBM {int(h):,}/{int(q):,} tokens'" if (h is not None and q is not None) else ""
        return f"<span{tip}>{percent(rate)}</span>"
    if not metrics.get("external_available"):
        return "—"
    rate = metrics.get("external_hit_rate")
    if rate is None:
        return "—"
    h, q = metrics.get("external_hits"), metrics.get("external_queries")
    tip = f" title='外部缓存 {int(h):,}/{int(q):,} tokens'" if (h is not None and q is not None) else ""
    return f"<span{tip}>{percent(rate)}</span>"


def _cache_summary_text(metrics: dict[str, Any] | None) -> str:
    if not isinstance(metrics, dict) or not metrics.get("available"):
        return "—"
    parts = []
    if metrics.get("hbm_hit_rate") is not None:
        suffix = " (gauge)" if metrics.get("rate_kind") == "gauge" else ""
        parts.append(f"HBM {percent(metrics['hbm_hit_rate'])}{suffix}")
    if metrics.get("external_available") and metrics.get("external_hit_rate") is not None:
        parts.append(f"外部 {percent(metrics['external_hit_rate'])}")
    if not parts:
        return "—"
    be = str(metrics.get("backend") or "")
    return " / ".join(parts) + (f" ({be})" if be else "")


def _cache_cards_html(metrics: dict[str, Any] | None) -> str:
    """单项指标卡片组中追加的 HBM + 外部缓存 + UCM 总命中 + 存储层 + 自定义指标卡片（有数据时展示）。"""
    if not isinstance(metrics, dict) or not metrics.get("available"):
        return ""
    be = esc(metrics.get("backend") or "metrics")
    cards = ""
    if metrics.get("hbm_hit_rate") is not None:
        hbm_rate = percent(metrics.get("hbm_hit_rate"))
        if metrics.get("rate_kind") == "gauge":
            hbm_sub = f"{be} · gauge 瞬时值"
        elif metrics.get("hbm_queries"):
            hbm_sub = f"{be} · {_fmt_int(metrics.get('hbm_hits'))}/{_fmt_int(metrics.get('hbm_queries'))} tok"
        else:
            hbm_sub = be
        cards += f'<div class="metric"><div class="k">HBM 缓存命中率</div><div class="v">{hbm_rate}</div><div class="s">{hbm_sub}</div></div>'
    if metrics.get("external_available"):
        ext_rate = percent(metrics.get("external_hit_rate"))
        ext_sub = (
            f"{be} · {_fmt_int(metrics.get('external_hits'))}/{_fmt_int(metrics.get('external_queries'))} tok"
            if metrics.get("external_queries")
            else f"{be} · 外部缓存"
        )
        cards += f'<div class="metric"><div class="k">外部缓存命中率</div><div class="v">{ext_rate}</div><div class="s">{ext_sub}</div></div>'
    ucm_layers = (metrics.get("ucm_layers") or {}).get("layers") or {}
    if ucm_layers.get("total_rate") is not None:
        cards += (
            f'<div class="metric"><div class="k">UCM 综合命中率</div>'
            f'<div class="v">{percent(ucm_layers["total_rate"])}</div>'
            f'<div class="s">HBM + 外部缓存分层汇总</div></div>'
        )
    for _sk, sd in (metrics.get("store_metrics") or {}).items():
        if isinstance(sd, dict) and sd.get("total_rate") is not None:
            cards += (
                f'<div class="metric"><div class="k">{esc(sd.get("label") or _sk)} 存储层命中率</div>'
                f'<div class="v">{percent(sd["total_rate"])}</div>'
                f'<div class="s">Get key 级 · {_fmt_int(sd.get("queries"))} 次查询</div></div>'
            )
    for cm in metrics.get("custom_metrics") or []:
        if not isinstance(cm, dict) or cm.get("value") is None:
            continue
        unit = str(cm.get("unit") or "")
        val_txt = f"{_fmt(cm['value'], 2)}{esc(unit)}"
        sub = esc(cm.get("metric") or cm.get("kind") or "")
        cards += f'<div class="metric"><div class="k">{esc(cm.get("label") or cm.get("name"))}</div><div class="v">{val_txt}</div><div class="s">{sub}</div></div>'
    return cards


def _cache_breakdown_html(metrics: dict[str, Any] | None) -> str:
    """渲染 UCM 分层命中率堆叠条与明细表、MemCache/Mooncake 存储层表及多节点明细（有数据时展示）。"""
    if not isinstance(metrics, dict) or not metrics.get("available"):
        return ""
    blocks: list[str] = []
    ucm = metrics.get("ucm_layers") or {}
    layers = ucm.get("layers") or {}
    conn = ucm.get("connector") or {}
    if layers or conn:
        parts_html = ""
        if layers:
            segs = []
            if layers.get("hbm_rate") is not None:
                segs.append(("HBM", float(layers["hbm_rate"]), "#0071e3"))
            if layers.get("yuanrong_dram_rate") is not None:
                segs.append(("YuanRong DRAM", float(layers["yuanrong_dram_rate"]), "#34c759"))
            if layers.get("yuanrong_ssd_rate") is not None:
                segs.append(("YuanRong SSD", float(layers["yuanrong_ssd_rate"]), "#30b0c7"))
            if layers.get("cache_rate") is not None:
                segs.append(("Cache", float(layers["cache_rate"]), "#34c759"))
            if layers.get("posix_rate") is not None:
                segs.append(("Posix", float(layers["posix_rate"]), "#ff9500"))
            used = sum(v for _, v, _ in segs)
            if used < 0.999:
                segs.append(("未命中", max(0.0, 1.0 - used), "#d2d2d7"))
            bar = "".join(f'<span style="width:{v * 100:.2f}%;background:{c}" title="{lbl} {v * 100:.1f}%"></span>' for lbl, v, c in segs if v > 0)
            legend = "".join(f'<span><i style="background:{c}"></i>{lbl} {v * 100:.1f}%</span>' for lbl, v, c in segs)
            parts_html += f'<div class="stack-bar">{bar}</div><div class="stack-legend">{legend}</div>'
        rows = []
        if conn:
            rows.append(
                f"<tr><td>Connector Token 构成</td>"
                f"<td class='num'>{percent(conn.get('hbm_rate'))}</td>"
                f"<td class='num'>{percent(conn.get('ucm_rate'))}</td>"
                f"<td class='num'>{percent(conn.get('miss_rate'))}</td>"
                f"<td class='num'>{_fmt_int(conn.get('query_tokens'))} tok</td></tr>"
            )
        if rows:
            parts_html += (
                '<div class="table-wrap"><table><thead><tr><th>口径</th>'
                '<th class="num">Connector HBM</th><th class="num">UCM 命中</th>'
                '<th class="num">未命中</th><th class="num">总查询量</th></tr></thead>'
                f"<tbody>{''.join(rows)}</tbody></table></div>"
            )
        blocks.append(f'<div class="cache-ext"><h4>UCM 分层缓存命中明细</h4>{parts_html}</div>')

    stores = metrics.get("store_metrics") or {}
    if stores:
        s_rows = []
        for sk, sd in stores.items():
            if not isinstance(sd, dict):
                continue
            s_rows.append(
                f"<tr><td>{esc(sd.get('label') or sk)}</td>"
                f"<td class='num'>{percent(sd.get('memory_rate')) if sd.get('memory_rate') is not None else '—'}</td>"
                f"<td class='num'>{percent(sd.get('ssd_rate')) if sd.get('ssd_rate') is not None else '—'}</td>"
                f"<td class='num'>{percent(sd.get('total_rate')) if sd.get('total_rate') is not None else '—'}</td>"
                f"<td class='num'>{percent(sd.get('miss_rate')) if sd.get('miss_rate') is not None else '—'}</td>"
                f"<td class='num'>{_fmt_int(sd.get('queries'))}</td></tr>"
            )
        if s_rows:
            blocks.append(
                '<div class="cache-ext"><h4>存储层命中率（MemCache / Mooncake · Get Key 级）</h4>'
                '<div class="table-wrap"><table><thead><tr><th>存储层</th><th class="num">内存层</th>'
                '<th class="num">SSD 层</th><th class="num">总命中</th><th class="num">未命中</th>'
                '<th class="num">Get 查询数</th></tr></thead>'
                f"<tbody>{''.join(s_rows)}</tbody></table></div></div>"
            )

    eps = metrics.get("endpoints") or []
    if len(eps) > 1:
        ep_rows = "".join(
            f"<tr><td>{esc(e.get('endpoint', ''))}</td><td>{esc(e.get('backend', ''))}</td>"
            f"<td class='num'>{percent(e.get('hbm_hit_rate')) if e.get('hbm_hit_rate') is not None else '—'}</td>"
            f"<td class='num'>{percent(e.get('external_hit_rate')) if e.get('external_hit_rate') is not None else '—'}</td></tr>"
            for e in eps
        )
        blocks.append(
            '<details class="details"><summary>多节点 `/metrics` 逐端点命中明细</summary><div class="body">'
            '<div class="table-wrap"><table><thead><tr><th>端点</th><th>后端</th>'
            '<th class="num">HBM 命中率</th><th class="num">外部缓存命中率</th></tr></thead>'
            f"<tbody>{ep_rows}</tbody></table></div></div></details>"
        )
    return "".join(blocks)


def _overview(report: AcceptanceReport) -> str:
    items = []
    has_any_cache = any(
        isinstance((it.detail or {}).get("cache_metrics"), dict)
        and (it.detail or {}).get("cache_metrics", {}).get("available")
        for it in report.items.values()
    )
    for key in ITEM_KEYS:
        item = report.items.get(key)
        if item:
            cm = (item.detail or {}).get("cache_metrics")
            cache_td = f"<td>{esc(_cache_summary_text(cm))}</td>" if has_any_cache else ""
            items.append(
                "<tr>"
                f"<td>{esc(ITEM_KEYS.index(key) + 1)}. {esc(item.meta.name)}</td>"
                f"<td>{_status_pill(item.status)}</td>"
                f"<td class='num'>{esc(human_duration(item.duration_s))}</td>"
                f"{cache_td}"
                f"<td>{esc(item.summary or item.error or '—')}</td>"
                "</tr>"
            )
        else:
            cache_td = "<td class='muted'>—</td>" if has_any_cache else ""
            items.append(
                "<tr>"
                f"<td>{esc(ITEM_KEYS.index(key) + 1)}. {esc(_item_name(key))}</td>"
                "<td><span class='pill pending'>待执行</span></td>"
                "<td class='num'>—</td>"
                f"{cache_td}"
                "<td class='muted'>尚未执行</td></tr>"
            )
    cache_th = "<th style='width:20%'>缓存命中（HBM / 外部）</th>" if has_any_cache else ""
    endpoint = report.endpoint or {}
    mode_text = "实机验收" if report.mode == "live" else "模拟演示"
    scope = report.selected_keys()
    scope_text = "全部五项" if len(scope) == len(ITEM_KEYS) else "、".join(_item_name(key) for key in scope)
    scope_cell = "" if len(scope) == len(ITEM_KEYS) else (
        f'<div class="kv"><div class="k">执行范围</div>'
        f'<div class="v">{esc(scope_text)}（部分执行，{len(scope)}/{len(ITEM_KEYS)} 项）</div></div>'
    )
    return f"""
<section class="section" id="overview">
  <h2><span class="num">01</span>验收概览</h2>
  <p class="lead">被测服务信息、执行方式与各项测试结论。单项详情见后续章节。</p>
  <div class="grid">
    <div class="kv endpoint"><div class="k">服务地址</div><div class="v">{esc(endpoint.get('base_url', '—'))}</div></div>
    <div class="kv"><div class="k">模型名称</div><div class="v">{esc(endpoint.get('model', '—'))}</div></div>
    <div class="kv"><div class="k">执行方式</div><div class="v">{esc(mode_text)}</div></div>
    {scope_cell}
    <div class="kv"><div class="k">开始时间</div><div class="v">{_time_text(report.started_at)}</div></div>
    <div class="kv"><div class="k">结束时间</div><div class="v">{_time_text(report.finished_at)}</div></div>
    <div class="kv"><div class="k">总耗时</div><div class="v">{esc(_total_duration(report))}</div></div>
  </div>
  <div class="table-wrap">
  <table>
    <thead><tr><th style="width:22%">测试项</th><th style="width:11%">状态</th><th class="num" style="width:11%">耗时</th>{cache_th}<th>结论摘要</th></tr></thead>
    <tbody>{''.join(items)}</tbody>
  </table>
  </div>
</section>
"""


def _item_name(key: str) -> str:
    from .models import ITEM_BY_KEY

    return ITEM_BY_KEY[key].name if key in ITEM_BY_KEY else key


def _empty_item(item: ItemResult | None) -> str:
    if item is None:
        return '<div class="empty">该项尚未执行。</div>'
    if item.status == Status.SKIPPED:
        return f'<div class="empty">{esc(item.summary or "该项已取消")}</div>'
    if item.error and not item.detail:
        return f'<div class="callout bad">{esc(item.error)}</div>'
    return '<div class="empty">该项暂无详细结果。</div>'


def _command_block(item: ItemResult | None) -> str:
    if not item:
        return ""
    command = (item.detail or {}).get("command")
    if not command:
        return ""
    return (
        '<details class="details"><summary>EvalScope 执行命令（可原样复现）</summary>'
        f'<div class="body"><pre class="code">{esc(command)}</pre>'
        '<p class="small muted">命令中的 API Key 已脱敏；原始输出目录见报告末尾“原始数据与复核”。</p>'
        "</div></details>"
    )


def _accuracy_commands(item: ItemResult | None) -> str:
    if not item:
        return ""
    commands = (item.detail or {}).get("commands") or []
    if not commands:
        return ""
    blocks = "".join(
        f"<div class='small muted' style='margin-top:10px'>{esc(entry.get('label', ''))} · "
        f"第 {esc(entry.get('run', ''))} 遍</div><pre class='code'>{esc(entry.get('command', ''))}</pre>"
        for entry in commands
    )
    return (
        '<details class="details"><summary>EvalScope 执行命令（逐数据集、逐遍可复现）</summary>'
        f'<div class="body">{blocks}<p class="small muted">API Key 已脱敏。</p></div></details>'
    )


def _artifact_link(report: AcceptanceReport, label: str, path: str) -> str:
    from urllib.parse import quote

    target = Path(report.output_dir) / path if report.output_dir and not Path(path).is_absolute() else Path(path)
    suffix = target.suffix.lower()
    if target.is_file() and suffix in {".html", ".json", ".jsonl", ".txt", ".log", ".md", ".csv", ".yaml", ".yml", ".jinja"}:
        href = quote(path.replace(os.sep, "/"), safe="/._-")
        return f'<a href="{esc(href)}" target="_blank" rel="noopener">{esc(label)}</a>'
    return esc(label)


def _perf_commands_block(item: ItemResult | None) -> str:
    if not item:
        return ""
    commands = ((item.detail or {}).get("config") or {}).get("commands") or []
    if commands:
        blocks = "".join(
            f"<div class='small muted' style='margin-top:10px'>{esc(entry.get('label', ''))}</div>"
            f"<pre class='code'>{esc(entry.get('command', ''))}</pre>"
            for entry in commands
        )
        return (
            '<details class="details"><summary>EvalScope 执行命令（逐组、逐并发点可原样复现）</summary>'
            f'<div class="body">{blocks}'
            '<p class="small muted">命令中的 API Key 已脱敏；原始输出目录见报告末尾“原始数据与复核”。</p>'
            "</div></details>"
        )
    return _command_block(item)


def _perf_section(report: AcceptanceReport, item: ItemResult | None) -> str:
    body = _empty_item(item)
    if item and item.detail and item.detail.get("points"):
        points = item.detail["points"]
        _sla_cfg = (report.config_snapshot.get("sla", {}) or {})
        _thr = (_sla_cfg.get("thresholds") or {})
        ttft_target = _thr.get("avg_ttft_s")  # 秒
        tpot_target = _thr.get("avg_tpot_ms")  # 毫秒
        # 按压测组切分，避免多组同并发画成锯齿线且表格中清晰标注所属组别
        grouped: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for point in points:
            g_idx = int(point.get("group_index") or 1)
            g_label = str(point.get("group_label") or "")
            if not g_label:
                inp_len = int(point.get("input_length") or 0)
                g_label = (
                    f"组{g_idx} · {inp_len // 1024}K"
                    if inp_len >= 1024 and inp_len % 1024 == 0
                    else (f"组{g_idx} · {inp_len}" if inp_len else f"组{g_idx}")
                )
            grouped.setdefault((g_idx, g_label), []).append(point)
        multi_group = len(grouped) > 1
        has_perf_cache = any(
            isinstance(p.get("cache_metrics"), dict) and p["cache_metrics"].get("available")
            for p in points
        )
        palette = ["#0071e3", "#af52de", "#34c759", "#ff9500", "#ff3b30"]
        rows = []
        max_tput = max((float(p.get("throughput_tok_s") or 0.0) for p in points), default=0.0) or 1.0
        for (_g_idx, g_label), g_points in grouped.items():
            for point in g_points:
                reqs = point.get("requests") or 0
                sr = (point.get("success_requests", 0) / reqs) if reqs else 0.0
                group_cell = f"<td>{esc(g_label)}</td>" if multi_group else ""
                cm = point.get("cache_metrics")
                cache_cells = (
                    f"<td class='num'>{_cache_cell(cm, 'hbm')}</td>"
                    f"<td class='num'>{_cache_cell(cm, 'external')}</td>"
                    if has_perf_cache
                    else ""
                )
                tput = float(point.get("throughput_tok_s") or 0.0)
                heat_pct = min(100.0, max(4.0, tput / max_tput * 100.0)) if tput > 0 else 0.0
                tput_cell = (
                    f"<span class='heat-wrap'><span class='heat-bar' style='width:{heat_pct:.1f}%'></span>"
                    f"<span class='heat-val'>{_fmt(tput, 1)}</span></span>"
                )
                rows.append(
                    "<tr>"
                    f"{group_cell}"
                    f"<td class='num'>{_fmt_int(point.get('concurrency'))}</td>"
                    f"<td class='num'>{_fmt_int(point.get('success_requests'))}/{_fmt_int(point.get('requests'))}</td>"
                    f"<td class='num'>{tput_cell}</td>"
                    f"<td class='num'>{_fmt(point.get('rps'), 2)}</td>"
                    f"<td class='num'>{_fmt(point.get('ttft_avg_ms'), 1)}</td>"
                    f"<td class='num'>{_fmt(point.get('ttft_p90_ms'), 1)}</td>"
                    f"<td class='num'>{_fmt(point.get('ttft_p99_ms'), 1)}</td>"
                    f"<td class='num'>{_fmt(point.get('tpot_avg_ms'), 2)}</td>"
                    f"<td class='num'>{_fmt(point.get('tpot_p90_ms'), 2)}</td>"
                    f"<td class='num'>{_fmt(point.get('tpot_p99_ms'), 2)}</td>"
                    f"<td class='num'>{_fmt(point.get('latency_p90_s'), 2)}</td>"
                    f"<td class='num'>{percent(sr)}</td>"
                    f"{cache_cells}"
                    "</tr>"
                )

        def _chart_for(value_fn, *, title: str, unit: str, color: str, threshold: float | None = None, threshold_label: str = "") -> str:
            if multi_group:
                series = []
                for idx, ((_g_idx, g_label), g_points) in enumerate(grouped.items()):
                    pts = [
                        (float(p.get("concurrency")), float(value_fn(p)))
                        for p in g_points
                        if p.get("concurrency") is not None and value_fn(p) is not None
                    ]
                    series.append({"label": g_label, "color": palette[idx % len(palette)], "points": pts})
                return svg_multi_line_chart(
                    series,
                    title=title,
                    unit=unit,
                    threshold=threshold,
                    threshold_label=threshold_label,
                )
            return svg_line_chart(
                points,
                value_fn,
                title=title,
                unit=unit,
                threshold=threshold,
                threshold_label=threshold_label,
                color=color,
            )

        ttft_thr_val = float(ttft_target) if ttft_target else None
        tpot_thr_val = float(tpot_target) if tpot_target else None
        charts = (
            '<div class="charts-2">'
            f'<div class="chart"><h3>TTFT avg（秒）</h3><p>首字延迟均值随并发变化；虚线为 SLA 的 TTFT avg 目标（如配置）</p>'
            f'{_chart_for(lambda p: (p.get("ttft_avg_ms") or 0) / 1000, title="TTFT avg", unit="秒", threshold=ttft_thr_val, threshold_label=f"目标 {ttft_thr_val:g}s" if ttft_thr_val else "", color="#0071e3")}</div>'
            f'<div class="chart"><h3>TPOT avg（毫秒）</h3><p>逐字延迟均值随并发变化；虚线为 SLA 的 TPOT avg 目标（如配置）</p>'
            f'{_chart_for(lambda p: p.get("tpot_avg_ms"), title="TPOT avg", unit="毫秒", threshold=tpot_thr_val, threshold_label=f"目标 {tpot_thr_val:g}ms" if tpot_thr_val else "", color="#ff9500")}</div>'
            "</div>"
            f'<div class="chart"><h3>输出吞吐（tok/s）</h3><p>不同并发下的稳态输出吞吐</p>'
            f'{_chart_for(lambda p: p.get("throughput_tok_s"), title="输出吞吐", unit="tok/s", color="#7c3aed")}</div>'
        )
        group_th = "<th>组别 / 口径</th>" if multi_group else ""
        cache_ths = '<th class="num">HBM 命中率</th><th class="num">外部缓存命中率</th>' if has_perf_cache else ""
        perf_cache_cards = _cache_cards_html(item.detail.get("cache_metrics"))
        perf_cache_breakdown = _cache_breakdown_html(item.detail.get("cache_metrics"))
        body = f"""
        <div class="grid">
          <div class="metric"><div class="k">最高并发</div><div class="v">{_fmt_int(max(p.get('concurrency', 0) for p in points))}</div><div class="s">{'共 ' + str(len(grouped)) + ' 组压测口径' if multi_group else '并发数'}</div></div>
          <div class="metric"><div class="k">峰值输出吞吐</div><div class="v">{_fmt(max(p.get('throughput_tok_s', 0) for p in points), 0)}</div><div class="s">tok/s</div></div>
          <div class="metric"><div class="k">TTFT avg / P99（最大）</div><div class="v">{_fmt(max(p.get('ttft_avg_ms', 0) for p in points) / 1000, 2)} / {_fmt(max(p.get('ttft_p99_ms', 0) for p in points) / 1000, 2)}</div><div class="s">秒</div></div>
          <div class="metric"><div class="k">TPOT avg / P99（最大）</div><div class="v">{_fmt(max(p.get('tpot_avg_ms', 0) for p in points), 1)} / {_fmt(max(p.get('tpot_p99_ms', 0) for p in points), 1)}</div><div class="s">毫秒</div></div>
          {perf_cache_cards}
        </div>
        {perf_cache_breakdown}
        <div class="table-wrap">
        <table>
          <thead><tr>{group_th}<th class="num">并发</th><th class="num">成功/请求</th><th class="num">吞吐 tok/s</th><th class="num">RPS</th>
          <th class="num">TTFT 均值</th><th class="num">TTFT P90</th><th class="num">TTFT P99</th>
          <th class="num">TPOT 均值</th><th class="num">TPOT P90</th><th class="num">TPOT P99</th>
          <th class="num">总延迟 P90(s)</th><th class="num">成功率</th>{cache_ths}</tr></thead>
          <tbody>{''.join(rows)}</tbody>
        </table></div>
        {charts}
        {_perf_commands_block(item)}
        """
    return f"""
<section class="section" id="perf">
  <h2><span class="num">02</span>基础性能 <span class="small muted" style="font-weight:400">EvalScope perf</span></h2>
  <p class="lead">多组配置逐组执行 EvalScope perf 并聚合；表格中 TTFT/TPOT 单位为毫秒。</p>
  {body}
</section>
"""


def _multiturn_commands_block(item: ItemResult | None) -> str:
    if not item:
        return ""
    commands = (item.detail or {}).get("commands") or []
    if commands:
        blocks = "".join(
            f"<div class='small muted' style='margin-top:10px'>{esc(entry.get('label', ''))}</div>"
            f"<pre class='code'>{esc(entry.get('command', ''))}</pre>"
            for entry in commands
        )
        return (
            '<details class="details"><summary>EvalScope 执行命令（逐场景可原样复现）</summary>'
            f'<div class="body">{blocks}<p class="small muted">API Key 已脱敏。</p></div></details>'
        )
    return _command_block(item)


def _multiturn_section(report: AcceptanceReport, item: ItemResult | None) -> str:
    body = _empty_item(item)
    if item and item.detail:
        detail = item.detail
        completion = (
            detail.get("load_success_conversations", 0) / detail.get("load_total_conversations", 1)
            if detail.get("load_total_conversations")
            else 0
        )
        scenarios_list = detail.get("scenarios") or []
        label_text = detail.get("label") or ("、".join(str(s.get("label", s.get("key", ""))) for s in scenarios_list) if scenarios_list else "—")
        parallel_val = detail.get("parallel") or (
            (scenarios_list[0].get("detail") or {}).get("parallel", 0) if scenarios_list else 0
        )
        # 单场景与多场景统一渲染完整明细表（不再因单场景省略表格）
        table_rows_src = scenarios_list or [
            {
                "key": detail.get("scenario") or "multiturn",
                "label": label_text,
                "status": item.status.value,
                "summary": item.summary,
                "detail": detail,
            }
        ]
        has_sc_cache = any(
            isinstance((sc.get("detail") or {}).get("cache_metrics"), dict)
            and (sc.get("detail") or {}).get("cache_metrics", {}).get("available")
            for sc in table_rows_src
        )
        sc_rows = []
        for sc in table_rows_src:
            sd = sc.get("detail") or {}
            s_tot = sd.get("load_total_conversations", 0) or 0
            s_ok = sd.get("load_success_conversations", 0) or 0
            s_comp = (s_ok / s_tot) if s_tot else 0.0
            sc_cm = sd.get("cache_metrics")
            sc_cache_tds = (
                f"<td class='num'>{_cache_cell(sc_cm, 'hbm')}</td>"
                f"<td class='num'>{_cache_cell(sc_cm, 'external')}</td>"
                if has_sc_cache
                else ""
            )
            ttft_cell = (
                f"{_fmt(sd.get('ttft_avg_ms'), 1)} / {_fmt(sd.get('ttft_p90_ms'), 1)} / {_fmt(sd.get('ttft_p99_ms'), 1)}"
                if sd.get("ttft_avg_ms")
                else "—"
            )
            tpot_cell = (
                f"{_fmt(sd.get('tpot_avg_ms'), 1)} / {_fmt(sd.get('tpot_p90_ms'), 1)} / {_fmt(sd.get('tpot_p99_ms'), 1)}"
                if sd.get("tpot_avg_ms")
                else "—"
            )
            lat_avg_s = (sd.get("avg_latency_ms") or 0) / 1000
            lat_cell = (
                f"{_fmt(lat_avg_s, 2)} / {_fmt(sd.get('latency_p99_s'), 2)}"
                if sd.get("latency_p99_s")
                else f"{_fmt(lat_avg_s, 2)}"
            )
            sc_rows.append(
                "<tr>"
                f"<td><strong>{esc(sc.get('label', sc.get('key', '')))}</strong><div class='small muted'>{esc(sc.get('key', ''))}</div></td>"
                f"<td>{_status_pill(sc.get('status', 'pending'))}</td>"
                f"<td class='num'>{_fmt_int(sd.get('parallel') or parallel_val)}</td>"
                f"<td class='num'>{esc(s_ok)}/{esc(s_tot)} ({percent(s_comp)})</td>"
                f"<td class='num'>{_fmt_int(sd.get('total_turns'))}</td>"
                f"<td class='num'>{_fmt(sd.get('throughput_tok_s'), 1) if sd.get('throughput_tok_s') else '—'}</td>"
                f"<td class='num'>{_fmt(sd.get('rps'), 2) if sd.get('rps') else '—'}</td>"
                f"<td class='num'>{ttft_cell}</td>"
                f"<td class='num'>{tpot_cell}</td>"
                f"<td class='num'>{lat_cell}</td>"
                f"<td class='num'>{percent(sd.get('cache_hit_rate'))}</td>"
                f"{sc_cache_tds}"
                "</tr>"
            )
        sc_cache_ths = '<th class="num">HBM 命中率</th><th class="num">外部缓存命中率</th>' if has_sc_cache else ""
        breakdown_html = (
            '<div class="table-wrap"><table>'
            '<thead><tr><th>场景</th><th>状态</th><th class="num">并发</th><th class="num">完成会话</th>'
            '<th class="num">总轮次</th><th class="num">吞吐 tok/s</th><th class="num">RPS</th>'
            '<th class="num">TTFT avg/P90/P99(ms)</th><th class="num">TPOT avg/P90/P99(ms)</th>'
            f'<th class="num">延迟 avg/P99(s)</th><th class="num">EvalScope 缓存</th>{sc_cache_ths}</tr></thead>'
            f"<tbody>{''.join(sc_rows)}</tbody></table></div>"
        )
        note_text = detail.get("note") or ""
        note_html = f'<div class="callout info">{esc(note_text)}</div>' if note_text else ""
        mt_cache_cards = _cache_cards_html(detail.get("cache_metrics"))
        mt_cache_breakdown = _cache_breakdown_html(detail.get("cache_metrics"))
        mt_tput_card = (
            f'<div class="metric"><div class="k">输出吞吐</div><div class="v">{_fmt(detail.get("throughput_tok_s"), 0)}</div><div class="s">tok/s · RPS {_fmt(detail.get("rps"), 2)}</div></div>'
            if detail.get("throughput_tok_s")
            else ""
        )
        mt_ttft_card = (
            f'<div class="metric"><div class="k">TTFT avg / P99</div><div class="v">{_fmt((detail.get("ttft_avg_ms") or 0) / 1000, 2)} / {_fmt((detail.get("ttft_p99_ms") or 0) / 1000, 2)}</div><div class="s">秒</div></div>'
            if detail.get("ttft_avg_ms")
            else ""
        )
        mt_tpot_card = (
            f'<div class="metric"><div class="k">TPOT avg / P99</div><div class="v">{_fmt(detail.get("tpot_avg_ms"), 1)} / {_fmt(detail.get("tpot_p99_ms"), 1)}</div><div class="s">毫秒</div></div>'
            if detail.get("tpot_avg_ms")
            else ""
        )
        body = f"""
        <div class="grid">
          <div class="metric"><div class="k">会话完成率</div><div class="v">{percent(completion)}</div><div class="s">{esc(detail.get('load_success_conversations', 0))}/{esc(detail.get('load_total_conversations', 0))} 组 · {_fmt_int(detail.get('total_turns'))} 轮 · {esc(parallel_val)} 并发</div></div>
          {mt_tput_card}
          {mt_ttft_card}
          {mt_tpot_card}
          <div class="metric"><div class="k">平均请求延迟</div><div class="v">{_fmt((detail.get('avg_latency_ms') or 0) / 1000, 2)}</div><div class="s">秒 · 场景 {esc(label_text)}</div></div>
          <div class="metric"><div class="k">EvalScope 缓存命中</div><div class="v">{percent(detail.get('cache_hit_rate'))}</div><div class="s">历史 token 占比</div></div>
          {mt_cache_cards}
        </div>
        {mt_cache_breakdown}
        {breakdown_html}
        {note_html}
        {_multiturn_commands_block(item)}
        """
    return f"""
<section class="section" id="multiturn">
  <h2><span class="num">03</span>多轮对话 <span class="small muted" style="font-weight:400">EvalScope multi-turn</span></h2>
  <p class="lead">由 EvalScope <code>perf --multi-turn</code> 执行内置/预构建多轮场景（ShareGPT / SWE-smith / Trie 轨迹等），统计上下文增长下的会话完成率、延迟与缓存命中。</p>
  {body}
</section>
"""


def _sla_target_text(target: dict) -> str:
    """SLA 目标摘要（avg / P99 任意档位组合）。"""
    labels = {
        "avg_ttft_s": ("TTFT avg", 1000.0, "s"),
        "avg_tpot_ms": ("TPOT avg", 1.0, "ms"),
        "p99_ttft_s": ("TTFT P99", 1000.0, "s"),
        "p99_tpot_ms": ("TPOT P99", 1.0, "ms"),
    }
    thresholds = target.get("thresholds") or {}
    parts = [
        f"{label} ≤ {_fmt(thresholds.get(key), 2)}{unit}"
        for key, (label, scale, unit) in labels.items()
        if thresholds.get(key)
    ]
    return "；".join(parts) or "未配置"


def _sla_section(report: AcceptanceReport, item: ItemResult | None) -> str:
    body = _empty_item(item)
    strategy_hint = "EvalScope 原生 · avg / P99"
    mode_note = (
        "调用 EvalScope 原生 <code>--sla-auto-tune</code>，按 avg / P99 阈值搜索满足 SLA 的最高并发。"
    )
    if item and item.detail:
        detail = item.detail
        target = detail.get("target") or {}
        probes = detail.get("probes") or []
        strategy = detail.get("strategy", "native")
        target_point = next((p for p in probes if p.get("concurrency") == target.get("concurrency")), None)
        if target_point is None and strategy in {"auto_tune", "native"} and detail.get("recommended_concurrency") == target.get("concurrency"):
            target_point = detail.get("best")
        if detail.get("target_met"):
            status, cls, color = "达标", "good", "#15803d"
        elif detail.get("satisfiable"):
            status, cls, color = "有条件", "info", "#b45309"
        else:
            status, cls, color = "不达标", "bad", "#b91c1c"
        # SLA 阈值 → (实测字段, 换算到显示单位, 单位名)；与 models.PerfPoint 一致
        _metrics = [
            ("avg_ttft_s", "TTFT avg", "ttft_avg_ms", 1000.0, "s"),
            ("avg_tpot_ms", "TPOT avg", "tpot_avg_ms", 1.0, "ms"),
            ("p99_ttft_s", "TTFT P99", "ttft_p99_ms", 1000.0, "s"),
            ("p99_tpot_ms", "TPOT P99", "tpot_p99_ms", 1.0, "ms"),
        ]
        thresholds = target.get("thresholds") or {}
        active = [(key, label, field, scale, unit) for key, label, field, scale, unit in _metrics
                  if thresholds.get(key)]

        def verdict(value: float | None, limit: float | None) -> str:
            if value is None or limit is None:
                return '<span class="pill pending">—</span>'
            return ('<span class="pill passed">通过</span>'
                    if value <= limit else '<span class="pill failed">未通过</span>')

        compare_rows = "".join(
            "<tr>"
            f"<td>{label}</td>"
            f"<td class='num'>≤ {_fmt(thresholds.get(key), 2)} {unit}</td>"
            f"<td class='num'>{_fmt((target_point.get(field) if target_point else None) / scale, 2) if target_point and target_point.get(field) is not None else '—'} {unit}</td>"
            f"<td>{verdict((target_point.get(field) / scale) if target_point and target_point.get(field) is not None else None, thresholds.get(key))}</td>"
            "</tr>"
            for key, label, field, scale, unit in active
        )
        gap_html = ""
        if detail.get("gaps"):
            gap_html = f'<div class="callout bad"><strong>差距：</strong>{esc("；".join(detail["gaps"]))}</div>'
        probe_rows = []
        for point in probes:
            ok = bool(active) and all(
                (point.get(field) is not None and float(point.get(field)) > 0 and float(point.get(field)) / scale <= thresholds.get(key))
                for key, _label, field, scale, _unit in active
                if thresholds.get(key)
            )
            verdict_html = (
                '<span class="pill passed">满足</span>' if ok else '<span class="pill failed">不满足</span>'
            )
            probe_rows.append(
                "<tr>"
                f"<td class='num'>{_fmt_int(point.get('concurrency'))}</td>"
                f"<td class='num'>{_fmt(point.get('ttft_avg_ms'), 1)} / {_fmt(point.get('ttft_p99_ms'), 1)}</td>"
                f"<td class='num'>{_fmt(point.get('tpot_avg_ms'), 1)} / {_fmt(point.get('tpot_p99_ms'), 1)}</td>"
                f"<td class='num'>{_fmt(point.get('throughput_tok_s'), 0)}</td>"
                f"<td>{verdict_html}</td>"
                "</tr>"
            )
        charts = ""
        if probes and active:
            cells = ""
            for (key, label, field, scale, unit), chart_color in zip(
                active, ["#0071e3", "#ff9500", "#af52de", "#30b0c7"], strict=False
            ):
                cells += (
                    f'<div class="chart"><h3>{label}（{unit}）</h3>'
                    f'{svg_line_chart(probes, lambda p, f=field, s=scale: (p.get(f) or 0)/s, title=label, unit=unit, threshold=(thresholds.get(key) or 0), threshold_label="目标", color=chart_color)}</div>'
                )
            charts = '<div class="charts-2">' + cells + "</div>"
        recommended = detail.get("recommended_concurrency")
        sla_cache_cards = _cache_cards_html(detail.get("cache_metrics"))
        sla_cache_breakdown = _cache_breakdown_html(detail.get("cache_metrics"))
        body = f"""
        <div class="grid">
          <div class="metric"><div class="k">结论</div><div class="v" style="font-size:21px;color:{color}">{esc(status)}</div><div class="s">{'目标并发下满足' if detail.get('target_met') else '目标并发下未满足'}</div></div>
          <div class="metric"><div class="k">目标并发</div><div class="v">{_fmt_int(target.get('concurrency'))}</div><div class="s">{esc(target.get('input_length'))} 输入 · {esc(target.get('output_tokens'))} 输出</div></div>
          <div class="metric"><div class="k">建议并发</div><div class="v">{_fmt_int(recommended)}</div><div class="s">EvalScope 原生搜索结果</div></div>
          {sla_cache_cards}
        </div>
        {sla_cache_breakdown}
        <div class="table-wrap">
        <table><thead><tr><th>指标</th><th class="num">目标（≤）</th><th class="num">实测（{_fmt_int(target.get('concurrency'))} 并发）</th><th>判定</th></tr></thead>
        <tbody>{compare_rows or '<tr><td colspan="4" class="muted">未配置阈值</td></tr>'}</tbody></table></div>
        <div class="callout {cls}">{esc(detail.get('note') or '')}</div>
        {gap_html}
        {_command_block(item)}
        <div class="table-wrap">
        <table><thead><tr><th class="num">并发</th><th class="num">TTFT avg/P99 (ms)</th><th class="num">TPOT avg/P99 (ms)</th><th class="num">吞吐 (tok/s)</th><th>判定</th></tr></thead>
        <tbody>{''.join(probe_rows) or '<tr><td colspan="5" class="muted">无有效探测点</td></tr>'}</tbody></table></div>
        {charts}
        """
    return f"""
<section class="section" id="sla">
  <h2><span class="num">04</span>SLA 自动调优 <span class="small muted" style="font-weight:400">{strategy_hint}</span></h2>
  <p class="lead">{mode_note}</p>
  {body}
</section>
"""


def _accuracy_section(report: AcceptanceReport, item: ItemResult | None) -> str:
    body = _empty_item(item)
    runs_per_dataset = 2
    if item and item.detail and item.detail.get("datasets"):
        datasets = item.detail["datasets"]
        runs_per_dataset = max(
            int(item.detail.get("runs_per_dataset") or 2),
            max((len(d.get("runs") or []) for d in datasets), default=1),
        )
        rows = []
        for dataset in datasets:
            runs = dataset.get("runs") or []
            run_cells = []
            for index in range(runs_per_dataset):
                run = runs[index] if index < len(runs) else None
                if run is None:
                    run_cells.append("<td class='num'>—</td>")
                elif run.get("score") is None:
                    err_tip = esc(run.get("error") or "执行失败")
                    run_cells.append(f"<td class='num' title='{err_tip}'>失败</td>")
                else:
                    run_cells.append(f"<td class='num'>{_fmt(run.get('score') * 100, 2)}%</td>")
            mean = dataset.get("mean")
            std = dataset.get("std")
            delta = dataset.get("delta")
            stable = dataset.get("stable")
            exc_thr = float(item.detail.get("excellent_threshold") or 0.01)
            stb_thr = float(item.detail.get("stability_threshold") or 0.03)
            fail_thr = float(item.detail.get("fail_threshold") or 0.05)
            any_failed = (not runs) or any(r.get("score") is None for r in runs)
            if any_failed:
                verdict = '<span class="pill failed">失败</span>'
            elif runs_per_dataset < 2:
                verdict = '<span class="pill warning">单轮</span>'
            elif delta is not None and delta > fail_thr:
                verdict = '<span class="pill failed">超差</span>'
            elif delta is not None and delta < exc_thr:
                verdict = '<span class="pill passed">优秀</span>'
            elif stable or (delta is not None and delta <= stb_thr):
                verdict = '<span class="pill passed">良好</span>'
            else:
                verdict = '<span class="pill warning">关注</span>'
            mean_cell = f"{_fmt(mean * 100, 2)}%" if mean is not None else "—"
            std_cell = _fmt(std * 100, 2) if std is not None else "—"
            delta_cell = f"{_fmt(delta * 100, 2)} pp" if delta is not None else "—"
            rows.append(
                "<tr>"
                f"<td><strong>{esc(dataset.get('label'))}</strong><div class='small muted'>{esc(dataset.get('dataset'))}"
                f"{(' · ' + esc(dataset.get('subset'))) if dataset.get('subset') else ''}</div></td>"
                f"{''.join(run_cells)}"
                f"<td class='num'>{mean_cell}</td>"
                f"<td class='num'>{std_cell}</td>"
                f"<td class='num'>{delta_cell}</td>"
                f"<td>{verdict}</td>"
                "</tr>"
            )
        labels = [str(dataset.get("label")) for dataset in datasets]
        series_list = [
            [
                ((dataset.get("runs") or [])[r_idx].get("score") if r_idx < len(dataset.get("runs") or []) else None)
                for dataset in datasets
            ]
            for r_idx in range(runs_per_dataset)
        ]
        run_headers = "".join(f"<th class='num'>第 {i + 1} 遍</th>" for i in range(runs_per_dataset))
        ds_summary = " / ".join(labels[:6]) + (" …" if len(labels) > 6 else "")
        valid_deltas = [d.get("delta") for d in datasets if d.get("delta") is not None]
        max_delta_text = _fmt(max(valid_deltas) * 100, 2) if valid_deltas else "—"
        # 逐轮 × 逐数据集缓存命中率明细表（验证第 2 轮 KVCache / 外部缓存命中提升）
        acc_cache_rows = []
        for dataset in datasets:
            for run in (dataset.get("runs") or []):
                cm = run.get("cache_metrics")
                if not isinstance(cm, dict) or not cm.get("available"):
                    continue
                h_detail = (
                    "gauge"
                    if cm.get("rate_kind") == "gauge"
                    else f"{_fmt_int(cm.get('hbm_hits'))}/{_fmt_int(cm.get('hbm_queries'))}"
                )
                e_detail = (
                    f"{_fmt_int(cm.get('external_hits'))}/{_fmt_int(cm.get('external_queries'))}"
                    if cm.get("external_available")
                    else "—"
                )
                acc_cache_rows.append(
                    "<tr>"
                    f"<td><strong>{esc(dataset.get('label'))}</strong> <span class='small muted'>第 {esc(run.get('index'))} 遍</span></td>"
                    f"<td>{esc(cm.get('backend') or '—')}</td>"
                    f"<td class='num'>{_cache_cell(cm, 'hbm')}</td>"
                    f"<td class='num'>{h_detail}</td>"
                    f"<td class='num'>{_cache_cell(cm, 'external')}</td>"
                    f"<td class='num'>{e_detail}</td>"
                    "</tr>"
                )
        acc_cache_table = (
            '<h3 style="font-size:15px;margin:18px 0 4px">逐轮 / 逐数据集缓存命中率（HBM 与外部缓存）</h3>'
            '<p class="small muted" style="margin:0 0 6px">每个数据集每遍执行前后分别抓取推理服务 <code>/metrics</code> 计算增量差分；对比第 1 遍与第 2 遍可直观核验 KV Cache 复用效果。</p>'
            '<div class="table-wrap"><table>'
            '<thead><tr><th>数据集 · 轮次</th><th>后端</th><th class="num">HBM 命中率</th><th class="num">HBM (hit/query)</th>'
            '<th class="num">外部缓存命中率</th><th class="num">外部缓存 (hit/query)</th></tr></thead>'
            f"<tbody>{''.join(acc_cache_rows)}</tbody></table></div>"
            if acc_cache_rows
            else ""
        )
        acc_cache_cards = _cache_cards_html(item.detail.get("cache_metrics"))
        exc_thr = float(item.detail.get("excellent_threshold") or 0.01)
        stb_thr = float(item.detail.get("stability_threshold") or 0.03)
        fail_thr = float(item.detail.get("fail_threshold") or 0.05)
        has_acc_failures = any(
            any(r.get("score") is None for r in (ds.get("runs") or []))
            for ds in datasets
        )
        max_delta_val = max(valid_deltas) if valid_deltas else None
        if has_acc_failures:
            cons_label, cons_color = "部分失败", "#c21b17"
        elif runs_per_dataset < 2:
            cons_label, cons_color = "单轮", "#b45309"
        elif max_delta_val is not None and max_delta_val > fail_thr:
            cons_label, cons_color = "超差", "#c21b17"
        elif max_delta_val is not None and max_delta_val < exc_thr:
            cons_label, cons_color = "优秀", "#15803d"
        elif item.detail.get("all_stable") or (max_delta_val is not None and max_delta_val <= stb_thr):
            cons_label, cons_color = "良好", "#15803d"
        else:
            cons_label, cons_color = "需关注", "#b45309"
        thr_sub = (
            f"优秀 &lt;{_fmt(exc_thr * 100, 1)} · 良好 ≤{_fmt(stb_thr * 100, 1)} · 超差 &gt;{_fmt(fail_thr * 100, 1)} pp"
        )
        acc_cache_breakdown = _cache_breakdown_html(item.detail.get("cache_metrics"))
        body = f"""
        <div class="grid">
          <div class="metric"><div class="k">数据集</div><div class="v">{len(datasets)}</div><div class="s">{esc(ds_summary)}</div></div>
          <div class="metric"><div class="k">执行遍数</div><div class="v">{esc(runs_per_dataset)}</div><div class="s">每项独立执行</div></div>
          <div class="metric"><div class="k">一致性</div><div class="v" style="font-size:20px;color:{cons_color}">{cons_label}</div><div class="s">{thr_sub}</div></div>
          <div class="metric"><div class="k">最大偏差</div><div class="v">{max_delta_text}</div><div class="s">百分点</div></div>
          {acc_cache_cards}
        </div>
        {acc_cache_breakdown}
        <div class="table-wrap">
        <table><thead><tr><th>数据集</th>{run_headers}<th class="num">均值</th><th class="num">标准差</th><th class="num">偏差</th><th>判定</th></tr></thead>
        <tbody>{''.join(rows)}</tbody></table></div>
        {acc_cache_table}
        <div class="chart"><h3>各遍结果对比</h3><p>重点观察同一数据集多遍得分的差异，以验证 KVCache 落盘/读取一致性。</p>{svg_accuracy_bars(labels, series_list)}</div>
        <div class="callout info">{esc(item.detail.get('note') or '')}</div>
        {_accuracy_commands(item)}
        """
    return f"""
<section class="section" id="accuracy">
  <h2><span class="num">05</span>精度测试 <span class="small muted" style="font-weight:400">每项 {esc(runs_per_dataset)} 遍</span></h2>
  <p class="lead">对所选精度数据集逐项执行并核验多遍得分一致性，以验证 KVCache 落盘与读取未引入精度退化。</p>
  {body}
</section>
"""


_AGENT_METRIC_LABELS = {
    "request_latency": "请求延迟（Request Latency）",
    "time_to_first_token": "首字延迟（TTFT）",
    "time_to_second_token": "第二 token 延迟",
    "inter_token_latency": "逐字延迟（ITL / TPOT）",
    "output_token_throughput": "输出吞吐",
    "output_token_throughput_per_user": "每用户输出吞吐",
    "request_throughput": "请求吞吐",
    "usage_prompt_tokens": "输入 token 数",
    "usage_completion_tokens": "输出 token 数",
    "usage_total_tokens": "总 token 数",
    "output_token_count": "输出 token 数",
    "input_sequence_length": "输入序列长度",
    "output_sequence_length": "输出序列长度",
    "request_count": "请求数",
    "error_request_count": "失败请求数",
    "goodput": "有效吞吐（Goodput）",
    "good_request_count": "有效请求数",
    "benchmark_duration": "压测时长",
    "total_output_tokens": "输出 token 总数",
    "total_isl": "输入 token 总数",
    "total_osl": "输出 token 总数",
}
_AGENT_METRIC_ORDER = tuple(_AGENT_METRIC_LABELS)


def _fmt_metric_value(value: Any, unit: str = "") -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return esc(value) if value not in (None, "") else "—"
    unit_l = str(unit or "").lower()
    if unit_l in {"tokens", "requests", "count", "token"} or abs(number) >= 1000:
        if abs(number - round(number)) < 1e-6:
            return f"{int(round(number)):,}"
        return f"{number:,.2f}"
    if abs(number) >= 100:
        return f"{number:.1f}"
    if abs(number) >= 1:
        return f"{number:.2f}"
    return f"{number:.3f}"


def _agent_metrics_html(detail: dict[str, Any]) -> str:
    blocks = detail.get("metric_blocks")
    if not isinstance(blocks, dict) or not blocks:
        nested = detail.get("metrics")
        if isinstance(nested, dict):
            blocks = nested.get("metric_blocks") if isinstance(nested.get("metric_blocks"), dict) else {}
    if not isinstance(blocks, dict) or not blocks:
        return ""
    def sort_key(name: str) -> tuple[int, str]:
        return (_AGENT_METRIC_ORDER.index(name), name) if name in _AGENT_METRIC_ORDER else (len(_AGENT_METRIC_ORDER), name)
    rows = []
    for name in sorted(blocks, key=sort_key):
        block = blocks[name]
        if not isinstance(block, dict):
            continue
        label = _AGENT_METRIC_LABELS.get(name, name)
        unit = str(block.get("unit") or "")
        cells = [
            f"<td><strong>{esc(label)}</strong><div class='small muted'>{esc(name)}</div></td>",
            f"<td>{esc(unit) or '—'}</td>",
            f"<td class='num'>{_fmt_metric_value(block.get('avg'), unit)}</td>",
            f"<td class='num'>{_fmt_metric_value(block.get('p50'), unit)}</td>",
            f"<td class='num'>{_fmt_metric_value(block.get('p90'), unit)}</td>",
            f"<td class='num'>{_fmt_metric_value(block.get('p99'), unit)}</td>",
            f"<td class='num'>{_fmt_metric_value(block.get('min'), unit)} / {_fmt_metric_value(block.get('max'), unit)}</td>",
            f"<td class='num'>{_fmt_int(block.get('count'))}</td>",
        ]
        rows.append("<tr>" + "".join(cells) + "</tr>")
    if not rows:
        return ""
    return f"""
        <h3 style="font-size:15px;margin:20px 0 4px">完整指标（来自 agentx_summary.json）</h3>
        <p class="small muted" style="margin:0 0 6px">延迟类指标单位以 EvalScope / AIPerf 原始输出为准；分位数缺失时显示「—」。</p>
        <div class="table-wrap">
        <table>
          <thead><tr><th>指标</th><th>单位</th><th class="num">均值</th><th class="num">P50</th>
          <th class="num">P90</th><th class="num">P99</th><th class="num">最小 / 最大</th><th class="num">样本数</th></tr></thead>
          <tbody>{''.join(rows)}</tbody>
        </table></div>
        """


def _agent_errors_html(detail: dict[str, Any]) -> str:
    errors = detail.get("error_summary")
    if not isinstance(errors, list) or not errors:
        return ""
    rows = []
    for entry in errors[:20]:
        if isinstance(entry, dict):
            message = entry.get("message") or entry.get("error") or entry.get("detail") or entry
            count = entry.get("count") or entry.get("value") or ""
        else:
            message, count = entry, ""
        rows.append(f"<tr><td>{esc(message)}</td><td class='num'>{_fmt_int(count) if count not in ('', None) else '—'}</td></tr>")
    return f"""
        <h3 style="font-size:15px;margin:20px 0 4px">错误摘要（error_summary）</h3>
        <div class="table-wrap"><table><thead><tr><th>错误</th><th class="num">次数</th></tr></thead>
        <tbody>{''.join(rows)}</tbody></table></div>
        """


def _agent_section(report: AcceptanceReport, item: ItemResult | None) -> str:
    body = _empty_item(item)
    if item and item.detail:
        detail = item.detail
        degraded = detail.get("degraded")
        degraded_reason = str(detail.get("degraded_reason") or "")
        req_k = _fmt_int((detail.get("context_required") or 262144) / 1024)
        if degraded and degraded_reason == "force_smoke":
            degraded_html = (
                '<div class="callout"><strong>降级执行（强制 smoke）：</strong>已手动勾选强制降级 smoke 模式，'
                "仅用于流程冒烟验证；smoke 指标不可与标准 256K 结果直接比较。</div>"
            )
        elif degraded:
            degraded_html = (
                f'<div class="callout"><strong>降级执行：</strong>被测服务可用上下文小于目标 {req_k}K，'
                "已使用 EvalScope AgentX smoke 模式；smoke 指标不可与标准 256K 结果直接比较。</div>"
            )
        else:
            degraded_html = f'<div class="callout good">按标准 {req_k}K 上下文执行，未触发降级。</div>'
        notes = detail.get("notes") or []
        notes_html = "".join(f"<li>{esc(note)}</li>" for note in notes)
        valid = detail.get("submission_valid")
        valid_text = "有效" if valid is True else ("无效/降级" if valid is False else "未提供")
        context_text = detail.get("context_display") or detail.get("context_label")
        if not context_text:
            detected_value = detail.get("context_detected")
            if detected_value is not None:
                try:
                    number = int(detected_value)
                    label = f"{number / 1024:.0f}K" if number >= 1024 else str(number)
                    context_text = f"{number:,} ({label})"
                except (TypeError, ValueError):
                    context_text = str(detected_value)
        context_text = context_text or "未知"
        run_meta = detail.get("run_meta") if isinstance(detail.get("run_meta"), dict) else {}
        scenario_meta = run_meta.get("scenario") if isinstance(run_meta.get("scenario"), dict) else {}
        dataset_meta = run_meta.get("dataset") if isinstance(run_meta.get("dataset"), dict) else {}
        meta_items = []
        if scenario_meta.get("variant"):
            meta_items.append(f"变体 {esc(scenario_meta.get('variant'))}")
        if scenario_meta.get("mode"):
            meta_items.append(f"模式 {esc(scenario_meta.get('mode'))}")
        if run_meta.get("concurrency"):
            meta_items.append(f"并发 {_fmt_int(run_meta.get('concurrency'))}")
        if run_meta.get("duration"):
            meta_items.append(f"时长 {_fmt_metric_value(run_meta.get('duration'), 's')}s")
        if run_meta.get("aiperf_version"):
            meta_items.append(f"AIPerf {esc(run_meta.get('aiperf_version'))}")
        if dataset_meta.get("source"):
            verified = "已校验" if dataset_meta.get("verified") is True else "未校验"
            meta_items.append(f"数据集 {esc(dataset_meta.get('source'))}（{verified}）")
        meta_html = (
            f'<div class="small muted" style="margin:8px 0 2px">运行信息：{" · ".join(meta_items)}</div>'
            if meta_items else ""
        )
        agent_cache_cards = _cache_cards_html(detail.get("cache_metrics"))
        agent_cache_breakdown = _cache_breakdown_html(detail.get("cache_metrics"))
        body = f"""
        <div class="grid">
          <div class="metric"><div class="k">服务级成功率</div><div class="v">{percent(detail.get('completion_rate'))}</div><div class="s">AgentX 请求成功率</div></div>
          <div class="metric"><div class="k">每会话请求数</div><div class="v">{_fmt(detail.get('avg_steps'), 1)}</div><div class="s">不是任务步数</div></div>
          <div class="metric"><div class="k">会话数</div><div class="v">{_fmt_int(detail.get('sessions'))}</div><div class="s">{_fmt_int(detail.get('requests'))} 次请求</div></div>
          <div class="metric"><div class="k">可用上下文</div><div class="v" style="font-size:18px">{esc(context_text)}</div><div class="s">目标 {_fmt_int((detail.get('context_required') or 0)/1024)}K</div></div>
          <div class="metric"><div class="k">提交有效性</div><div class="v" style="font-size:19px">{esc(valid_text)}</div><div class="s">EvalScope submission_valid</div></div>
          {agent_cache_cards}
        </div>
        {agent_cache_breakdown}
        {degraded_html}
        {meta_html}
        {_agent_metrics_html(detail)}
        {_agent_errors_html(detail)}
        <div class="callout info"><strong>口径说明：</strong>EvalScope AgentX 是 256K 长会话的服务级压测，不是模型任务质量评测。本工具不自行计算任务完成率、平均步数或工具调用成功率；如需这些指标，请使用独立的 Agent 评测任务集。</div>
        <details class="details"><summary>执行说明与原始口径</summary><div class="body"><ul>{notes_html or '<li>无</li>'}</ul></div></details>
        {_command_block(item)}
        """
    return f"""
<section class="section" id="agent">
  <h2><span class="num">06</span>Agent 场景 <span class="small muted" style="font-weight:400">AgentX-claudecode</span></h2>
  <p class="lead">由 EvalScope <code>perf --scenario agentx</code> 执行 256K 长会话负载；上下文不足时降级为 smoke 并明确标注。任务质量指标不在本工具范围。</p>
  {body}
</section>
"""


def _criteria_section(report: AcceptanceReport) -> str:
    config = report.config_snapshot or {}
    sla = config.get("sla", {}) or {}
    accuracy = config.get("accuracy", {}) or {}
    agent = config.get("agent", {}) or {}
    perf = config.get("perf", {}) or {}
    groups = perf.get("groups") or []
    if groups:
        parts = []
        for idx, g in enumerate(groups, 1):
            p_list = g.get("parallel") or []
            p_str = "/".join(str(x) for x in p_list) if isinstance(p_list, list) else str(p_list)
            inp = int(g.get("input") or 0)
            inp_tag = f"{inp // 1024}K" if inp >= 1024 and inp % 1024 == 0 else str(inp)
            parts.append(f"组{idx}: {inp_tag}→{g.get('output', 512)} / 并发 {p_str} / {g.get('number', 64)} 请求")
        perf_text = esc("；".join(parts))
    else:
        parallel = perf.get("parallel") or [8]
        perf_text = (
            f"{_fmt_int(perf.get('max_prompt_length') or 65536)} 上下文 / "
            f"{esc(','.join(str(item) for item in parallel))} 并发 / "
            f"{_fmt_int(perf.get('number') or 64)} 请求"
        )
    stab_thr = accuracy.get("stability_threshold")
    stab_thr = 0.03 if stab_thr is None else float(stab_thr)
    return f"""
<section class="section" id="criteria">
  <h2><span class="num">07</span>验收口径</h2>
  <p class="lead">本次执行采用的实际参数口径；所有参数均外置于 config.yaml，可在现场按合同口径调整。</p>
  <div class="grid">
    <div class="kv"><div class="k">性能口径</div><div class="v">{perf_text}</div></div>
    <div class="kv"><div class="k">SLA 目标</div><div class="v">{_sla_target_text({"thresholds": sla.get("thresholds")})}</div></div>
    <div class="kv"><div class="k">SLA 口径</div><div class="v">{_fmt_int(sla.get("target", {}).get("concurrency") or sla.get("auto_tune", {}).get("upper") or 256)} 目标并发（上限 {_fmt_int(sla.get("auto_tune", {}).get("upper") or 256)}） · {_fmt_int(sla.get("input_length") or 65536)} 输入 · {_fmt_int(sla.get("output_tokens") or 512)} 输出</div></div>
    <div class="kv"><div class="k">SLA 模式</div><div class="v">EvalScope 原生 auto_tune（avg / P99 口径）</div></div>
    <div class="kv"><div class="k">精度</div><div class="v">每项 {esc(accuracy.get('runs', 2))} 遍 · 并发 {esc(accuracy.get('eval_batch_size', 16))} · 稳定性阈值 {_fmt(stab_thr*100, 1)}pp</div></div>
    <div class="kv"><div class="k">Agent</div><div class="v">{_fmt_int((agent.get('context_required') or 262144)/1024)}K · {esc(agent.get('duration_s', 900))}s · 不设阈值（跑完即通过）</div></div>
    <div class="kv"><div class="k">报告模式</div><div class="v">{'实机' if report.mode == 'live' else '模拟（不作验收依据）'}</div></div>
  </div>
</section>
"""


def _raw_section(report: AcceptanceReport) -> str:
    blocks = []
    for item in report.ordered_items():
        if not item.artifacts:
            continue
        rows = "".join(
            f"<li><span>{_artifact_link(report, label, path)}</span>"
            f"<span class='path'>{esc(path)}</span></li>"
            for label, path in item.artifacts.items()
        )
        blocks.append(f"<h3 class='small'>{esc(item.name)}</h3><ul class='raw-list'>{rows}</ul>")
    items = "".join(
        f"<li><span>{esc(item.name)}</span><span class='path'>{esc(item.status.value)} · {esc(item.summary or item.error or '—')}</span></li>"
        for item in report.ordered_items()
    )
    return f"""
<section class="section" id="raw">
  <h2><span class="num">08</span>原始数据与复核</h2>
  <p class="lead">EvalScope 原始输出保留在验收输出目录，供交付复核与问题定位。</p>
  <div class="kv"><div class="k">本次输出目录</div><div class="v">{esc(report.output_dir)}</div></div>
  <ul class="raw-list">
    <li><span><a href="report.json" target="_blank" rel="noopener">验收报告 JSON</a></span><span class="path">report.json</span></li>
    <li><span><a href="run.log" target="_blank" rel="noopener">执行日志</a></span><span class="path">run.log</span></li>
    <li><span>逐项结果</span><span class="path">items/</span></li>
    <li><span>EvalScope 原始输出</span><span class="path">evalscope/</span></li>
  </ul>
  {''.join(blocks) if blocks else '<div class="empty">暂无原始数据索引。</div>'}
  <details class="details"><summary>查看逐项状态快照</summary><div class="body"><ul class="raw-list">{items}</ul></div></details>
</section>
"""


def render_report(report: AcceptanceReport, *, report_dir: str | Path | None = None) -> str:
    """渲染完全自包含的 HTML（内嵌 CSS/SVG，无外网依赖）。"""
    report.finalize()
    verdict_color = report.conclusion_color
    mode_text = "实机验收" if report.mode == "live" else "模拟演示"
    reasons = "".join(f"<li>{esc(reason)}</li>" for reason in report.reasons)
    mock_banner = (
        '<div class="banner warn"><strong>模拟数据声明：</strong>本报告由内置 Mock 引擎生成，'
        "仅用于界面走查、交付演示与 CI 虚跑，<strong>不能作为客户现网验收结论</strong>。"
        "实机验收请在配置中关闭 mock 并使用 EvalScope 引擎。</div>"
        if report.mode != "live"
        else ""
    )
    endpoint = report.endpoint or {}
    report_cfg = (report.config_snapshot or {}).get("report", {}) or {}
    company = str(report_cfg.get("company", "") or "").strip()
    operator = str(report_cfg.get("operator", "") or "").strip()
    env_cfg = report_cfg.get("environment") or {}
    hardware = str(env_cfg.get("hardware", "") or "").strip()
    inf_engine = str(env_cfg.get("inference_engine", "") or "").strip()
    ucm_version = str(env_cfg.get("ucm_version", "") or "").strip()
    env_notes = str(env_cfg.get("notes", "") or "").strip()
    footer_text = str(report_cfg.get("footer", "") or "").strip()
    customer_meta = ""
    if company:
        customer_meta += f"<span>客户/公司 <b>{esc(company)}</b></span>"
    if operator:
        customer_meta += f"<span>测试执行人 <b>{esc(operator)}</b></span>"
    if hardware:
        customer_meta += f"<span>硬件/卡型 <b>{esc(hardware)}</b></span>"
    if inf_engine:
        customer_meta += f"<span>推理框架 <b>{esc(inf_engine)}</b></span>"
    if ucm_version:
        customer_meta += f"<span>UCM 版本 <b>{esc(ucm_version)}</b></span>"
    if env_notes:
        customer_meta += f"<span>环境备注 <b>{esc(env_notes)}</b></span>"
    sections = [
        _overview(report),
        _perf_section(report, report.items.get("perf")),
        _multiturn_section(report, report.items.get("multiturn")),
        _sla_section(report, report.items.get("sla")),
        _accuracy_section(report, report.items.get("accuracy")),
        _agent_section(report, report.items.get("agent")),
        _criteria_section(report),
        _raw_section(report),
    ]
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(report.title)} · {esc(report.run_id)}</title>
<style>{CSS}</style>
</head>
<body>
<header class="hero">
  <div class="wrap">
    <div class="eyebrow">UCM INFERENCE ACCELERATION · ACCEPTANCE</div>
    <h1>{esc(report.title)}</h1>
    <p class="sub">面向客户现网的推理加速效果与服务质量验收 · 统一由 EvalScope 承载性能、SLA、精度与 Agent 测试</p>
    <div class="hero-meta">
      <span>任务编号 <b>{esc(report.run_id)}</b></span>
      {customer_meta}
      <span>被测模型 <b>{esc(endpoint.get('model', '—'))}</b></span>
      <span>生成时间 <b>{_time_text(report.finished_at or report.started_at)}</b></span>
      <span class="mode-pill">{esc(mode_text)}</span>
    </div>
  </div>
</header>
<nav class="report-nav no-print"><div class="nav-inner">
  <a href="#overview">01 概览</a>
  <a href="#perf">02 基础性能</a>
  <a href="#multiturn">03 多轮对话</a>
  <a href="#sla">04 SLA 调优</a>
  <a href="#accuracy">05 精度测试</a>
  <a href="#agent">06 Agent 场景</a>
  <a href="#criteria">07 验收口径</a>
  <a href="#raw">08 原始数据</a>
  <a href="#signoff">09 交付签字</a>
</div></nav>
<main>
  {mock_banner}
  <section class="verdict">
    <div class="verdict-badge" style="background:{verdict_color}">
      <div class="label">验收结论</div>
      <div class="value">{esc(report.conclusion)}</div>
    </div>
    <div>
      <h2>总体结论与依据</h2>
      <ul>{reasons or '<li>暂无结论。</li>'}</ul>
    </div>
  </section>
  {''.join(sections)}
  <section class="section" id="signoff">
    <h2><span class="num">09</span>现场交付确认</h2>
    <p class="lead">本验收报告可直接打印或另存为 PDF 归档签字。</p>
    <div class="signoff">
      <div class="box">
        <div class="title">客户方确认</div>
        <div class="line">客户单位：{esc(company or '　')}</div>
        <div class="line">验收确认人（签字）：</div>
        <div class="line">日期：　　　　年　　月　　日</div>
      </div>
      <div class="box">
        <div class="title">交付方确认</div>
        <div class="line">交付执行人：{esc(operator or '　')}</div>
        <div class="line">复核 / 签字：</div>
        <div class="line">日期：　　　　年　　月　　日</div>
      </div>
    </div>
  </section>
  <div class="header-actions no-print">
    <button class="print-btn" onclick="window.print()">打印 / 另存为 PDF</button>
  </div>
</main>
<footer>
  <p>{esc(report.title)} · 版本 {esc(report.version)} · 任务 {esc(report.run_id)}</p>
  <p>{esc(footer_text or '本报告为离线自包含 HTML，可直接归档。若需 PDF，请使用浏览器打印功能，或在安装 WeasyPrint/Chromium 后使用工具的导出功能。')}</p>
</footer>
<script>
window.addEventListener('beforeprint', function () {{
  document.querySelectorAll('details.details').forEach(function (d) {{ d.open = true; }});
}});
</script>
</body>
</html>
"""


def save_report(report: AcceptanceReport, path: str | Path, *, report_dir: str | Path | None = None) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_report(report, report_dir=report_dir), encoding="utf-8")
    return target


def export_pdf(html_path: str | Path, pdf_path: str | Path | None = None) -> Path:
    """可选 PDF 导出：优先 WeasyPrint，其次无头 Chromium。"""
    source = Path(html_path).resolve()
    if not source.exists():
        raise PDFExportError(f"HTML 报告不存在：{source}")
    target = Path(pdf_path) if pdf_path else source.with_suffix(".pdf")
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        from weasyprint import HTML  # type: ignore

        HTML(string=source.read_text(encoding="utf-8"), base_url=str(source.parent)).write_pdf(str(target))
        return target
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        raise PDFExportError(f"WeasyPrint 导出失败：{exc}") from exc

    candidates = ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge"]
    for name in candidates:
        executable = shutil.which(name)
        if not executable:
            continue
        with tempfile.TemporaryDirectory():
            try:
                subprocess.run(
                    [
                        executable,
                        "--headless",
                        "--disable-gpu",
                        "--no-sandbox",
                        "--no-pdf-header-footer",
                        f"--print-to-pdf={target}",
                        source.as_uri(),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=120,
                )
                if target.exists():
                    return target
            except (subprocess.SubprocessError, OSError):
                continue
    raise PDFExportError(
        "未找到可用的 PDF 导出组件。请使用浏览器打开 HTML 后打印为 PDF，"
        "或安装 weasyprint / chromium 后重试。"
    )
