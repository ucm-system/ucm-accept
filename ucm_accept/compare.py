"""多结果对比报告：把 1~5 份验收结果（report.json）并排呈现。

- 每份结果一个标签 + 固定配色（Apple 色板）
- 总览表：验收项关键指标逐列对比
- perf 曲线叠加：吞吐 / TTFT avg / TPOT avg（x=并发，多色折线）
- 精度得分对比：按数据集逐行对比
"""

from __future__ import annotations

import html
from typing import Any

PALETTE = ["#0071e3", "#34c759", "#af52de", "#ff9500", "#ff3b30"]


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _svg_lines_chart(series: list[dict], *, title: str, unit: str,
                     width: int = 760, height: int = 280) -> str:
    """多序列折线图：series = [{label, color, points: [(x, y), ...]}]。"""
    left, right, top, bottom = 64, 24, 20, 62
    plot_w, plot_h = width - left - right, height - top - bottom
    all_xy = [(x, y) for s in series for x, y in s["points"]]
    if not all_xy:
        return f'<div class="chart"><h3>{_esc(title)}</h3><p class="muted">无可绘制数据</p></div>'
    xs = [x for x, _ in all_xy]
    ys = [y for _, y in all_xy]
    x_min, x_max = min(xs), max(xs)
    y_min = 0.0 if min(ys) >= 0 else min(ys)
    y_max = max(ys)
    if y_max == y_min:
        y_max = y_min + 1
    if x_max == x_min:
        x_max = x_min + 1

    # 动态计算多行图例高度，避免长中文标签或 3~5 份报告溢出视口
    legend_rows: list[list[dict]] = [[]]
    cur_x = left
    for s in series:
        item_w = 14 + 6 + len(str(s["label"])) * 10 + 16
        if legend_rows[-1] and cur_x + item_w > width - right:
            legend_rows.append([])
            cur_x = left
        legend_rows[-1].append(s)
        cur_x += item_w
    extra_legend_h = max(0, len(legend_rows) - 1) * 18
    total_height = height + extra_legend_h

    def sx(x: float) -> float:
        return left + (x - x_min) / (x_max - x_min) * plot_w

    def sy(y: float) -> float:
        return top + (1 - (y - y_min) / (y_max - y_min)) * plot_h

    parts = [f'<svg viewBox="0 0 {width} {total_height}" xmlns="http://www.w3.org/2000/svg" '
             f'font-family="-apple-system,Segoe UI,sans-serif" font-size="11">']
    parts.append(f'<text x="{width / 2}" y="12" text-anchor="middle" font-weight="600">{_esc(title)}</text>')
    for tick in range(5):
        value = y_min + (y_max - y_min) * tick / 4
        y = sy(value)
        parts.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width-right}" y2="{y:.1f}" stroke="#e6ebf2"/>')
        parts.append(f'<text x="{left - 8}" y="{y + 3.5}" text-anchor="end" fill="#86868b">{value:.2f}</text>')
    for tick in range(4):
        value = x_min + (x_max - x_min) * tick / 3
        x = sx(value)
        parts.append(f'<line x1="{x:.1f}" y1="{top}" x2="{x:.1f}" y2="{top+plot_h}" stroke="#f0f3f8"/>')
        parts.append(f'<text x="{x:.1f}" y="{top + plot_h + 16}" text-anchor="middle" fill="#86868b">{value:.0f}</text>')
    for s in series:
        dash = s.get("dash") or ""
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        if len(s["points"]) > 1:
            path = " ".join(f"{sx(x):.1f},{sy(y):.1f}" for x, y in s["points"])
            parts.append(f'<polyline points="{path}" fill="none" stroke="{s["color"]}" stroke-width="2.2"{dash_attr}/>')
        for x, y in s["points"]:
            parts.append(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="4" fill="#fff" '
                         f'stroke="{s["color"]}" stroke-width="2"/>')
    parts.append(f'<text x="{left + plot_w / 2}" y="{top + plot_h + 32}" text-anchor="middle" fill="#94a3b8">并发</text>')
    for row_idx, row_items in enumerate(legend_rows):
        legend_x = left
        legend_y = height - 8 + row_idx * 18
        for s in row_items:
            parts.append(f'<rect x="{legend_x}" y="{legend_y - 9}" width="10" height="10" rx="2" fill="{s["color"]}"/>')
            parts.append(f'<text x="{legend_x + 14}" y="{legend_y}" fill="#1d1d1f">{_esc(s["label"])}</text>')
            legend_x += 14 + 6 + len(str(s["label"])) * 10 + 16
    parts.append(f'<text x="13" y="{top + plot_h / 2}" fill="#94a3b8" '
                 f'transform="rotate(-90 13 {top + plot_h / 2})">{_esc(unit)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _primary_point(detail: dict | None) -> dict:
    points = (detail or {}).get("points") or []
    if not points:
        return {}
    return max(points, key=lambda p: p.get("concurrency", 0))


def build_compare_html(entries: list[dict]) -> str:
    """entries = [{label, report(AcceptanceReport)}]，1~5 个。"""
    for index, entry in enumerate(entries):
        entry["color"] = PALETTE[index % len(PALETTE)]
    header_cells = "\n".join(
        f'<th><span class="dot" style="background:{entry["color"]}"></span>'
        f'{_esc(entry["label"])}</th>'
        for entry in entries
    )

    def row(label: str, cells: list[str]) -> str:
        return f"<tr><td>{_esc(label)}</td>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"

    def item_status(entry: dict, key: str) -> str:
        item = entry["report"].items.get(key)
        if item is None:
            return '<span class="muted">—</span>'
        label = {"passed": "通过", "failed": "未通过", "warning": "需关注", "running": "执行中",
                 "pending": "待执行", "skipped": "已跳过", "canceled": "已取消"}.get(
                     item.status.value, item.status.value)
        color = {"passed": "#1d7a3d", "failed": "#c21b17", "warning": "#9a6a00"}.get(
            item.status.value, "#6e6e73")
        return f'<span style="color:{color};font-weight:600">{_esc(label)}</span>'

    def detail_of(entry: dict, key: str) -> dict:
        item = entry["report"].items.get(key)
        return (item.detail or {}) if item else {}

    def fmt(value: Any, digits: int = 2, suffix: str = "") -> str:
        if value is None or value == "":
            return '<span class="muted">—</span>'
        try:
            return f"{float(value):.{digits}f}{suffix}"
        except (TypeError, ValueError):
            return '<span class="muted">—</span>'

    def _cache_text(cm: dict | None) -> str:
        if not isinstance(cm, dict) or not cm.get("available"):
            return '<span class="muted">—</span>'
        parts = []
        if cm.get("hbm_hit_rate") is not None:
            parts.append(f"HBM {float(cm['hbm_hit_rate']) * 100:.1f}%")
        if cm.get("external_available") and cm.get("external_hit_rate") is not None:
            parts.append(f"外部 {float(cm['external_hit_rate']) * 100:.1f}%")
        ucm_tot = ((cm.get("ucm_layers") or {}).get("layers") or {}).get("total_rate")
        if ucm_tot is not None:
            parts.append(f"UCM 总命中 {float(ucm_tot) * 100:.1f}%")
        for _sk, sd in (cm.get("store_metrics") or {}).items():
            if isinstance(sd, dict) and sd.get("total_rate") is not None:
                parts.append(f"{sd.get('label', _sk)} {float(sd['total_rate']) * 100:.1f}%")
        for item in (cm.get("custom_metrics") or [])[:3]:
            if isinstance(item, dict) and item.get("value") is not None:
                u = item.get("unit") or ""
                parts.append(f"{item.get('label', item.get('name'))} {item['value']:g}{u}")
        return _esc(" / ".join(parts)) if parts else '<span class="muted">—</span>'

    # ---------- perf ----------
    perf_rows = []
    for label_of_row, key, digits, scale, suffix in (
        ("吞吐（tok/s）", "throughput_tok_s", 0, 1.0, " tok/s"),
        ("TTFT avg（秒）", "ttft_avg_ms", 2, 1000.0, " s"),
        ("TTFT P99（秒）", "ttft_p99_ms", 2, 1000.0, " s"),
        ("TPOT avg（毫秒）", "tpot_avg_ms", 1, 1.0, " ms"),
        ("TPOT P99（毫秒）", "tpot_p99_ms", 1, 1.0, " ms"),
        ("成功率", "success_rate", 1, 0.01, "%"),
    ):
        cells = []
        for entry in entries:
            point = _primary_point(detail_of(entry, "perf"))
            value = point.get(key)
            if key == "success_rate" and value is None and point:
                reqs = point.get("requests")
                if reqs:
                    value = (point.get("success_requests") or 0) / reqs
                elif point.get("concurrency"):
                    value = 1.0
            if value is None or value == "":
                cells.append(fmt(None, digits, suffix))
            else:
                try:
                    cells.append(fmt(float(value) / scale, digits, suffix))
                except (TypeError, ValueError):
                    cells.append(fmt(None, digits, suffix))
        perf_rows.append(row(label_of_row, cells))
    if any((detail_of(e, "perf").get("cache_metrics") or {}).get("available") for e in entries):
        perf_rows.append(row("缓存命中（HBM / 外部）", [
            _cache_text(detail_of(e, "perf").get("cache_metrics")) for e in entries
        ]))

    # ---------- multiturn ----------
    mt_rows = []
    for label_of_row, key, digits, scale, suffix in (
        ("完成率", "completion_rate", 1, 0.01, "%"),
        ("平均延迟（秒）", "avg_latency_ms", 2, 1000.0, " s"),
        ("缓存命中率", "cache_hit_rate", 1, 0.01, "%"),
    ):
        cells = []
        for entry in entries:
            detail = detail_of(entry, "multiturn")
            value = detail.get(key)
            if key == "completion_rate" and value is None and detail:
                tot = detail.get("load_total_conversations")
                if tot:
                    value = (detail.get("load_success_conversations") or 0) / tot
            if value is None or value == "":
                cells.append(fmt(None, digits, suffix))
            else:
                try:
                    cells.append(fmt(float(value) / scale, digits, suffix))
                except (TypeError, ValueError):
                    cells.append(fmt(None, digits, suffix))
        mt_rows.append(row(label_of_row, cells))
    if any((detail_of(e, "multiturn").get("cache_metrics") or {}).get("available") for e in entries):
        mt_rows.append(row("服务侧缓存命中（HBM / 外部）", [
            _cache_text(detail_of(e, "multiturn").get("cache_metrics")) for e in entries
        ]))

    # ---------- sla ----------
    sla_rows = []
    thresholds_seen: list[str] = []
    for entry in entries:
        target = (detail_of(entry, "sla").get("target") or {})
        for key in (target.get("thresholds") or {}):
            if key not in thresholds_seen:
                thresholds_seen.append(key)
    label_map = {"avg_ttft_s": "TTFT avg（秒）", "avg_tpot_ms": "TPOT avg（毫秒）",
                 "p99_ttft_s": "TTFT P99（秒）", "p99_tpot_ms": "TPOT P99（毫秒）"}
    if thresholds_seen:
        for key in thresholds_seen:
            cells = []
            for entry in entries:
                detail = detail_of(entry, "sla")
                target = detail.get("target") or {}
                limit = (target.get("thresholds") or {}).get(key)
                point = next((p for p in (detail.get("probes") or [])
                              if p.get("concurrency") == target.get("concurrency")),
                             detail.get("best") or (detail.get("probes") or [{}])[0])
                scale = 1000.0 if key.endswith("_s") else 1.0
                field = {"avg_ttft_s": "ttft_avg_ms", "avg_tpot_ms": "tpot_avg_ms",
                         "p99_ttft_s": "ttft_p99_ms", "p99_tpot_ms": "tpot_p99_ms"}.get(key)
                actual = (point.get(field) or 0) / scale if point and point.get(field) else None
                target_text = fmt(limit, 2, "") if limit else "—"
                cells.append(
                    f"{fmt(actual, 2, '')} / 目标 ≤ {target_text} · "
                    f"{_esc(detail.get('recommended_concurrency') or '—')}"
                )
            sla_rows.append(row(label_map.get(key, key), cells))
        sla_rows.append(row("建议并发", [
            _esc((detail_of(entry, "sla").get("recommended_concurrency")) or "—")
            for entry in entries
        ]))
        def _sla_verdict(detail: dict) -> str:
            if not detail:
                return "—"
            if detail.get("target_met"):
                return "达标"
            if detail.get("satisfiable"):
                rec = detail.get("recommended_concurrency")
                return f"有条件达标（建议并发 {rec}）" if rec else "有条件达标"
            return "未达标"

        sla_rows.append(row("结论", [
            _esc(_sla_verdict(detail_of(entry, "sla")))
            for entry in entries
        ]))

    # ---------- accuracy ----------
    dataset_names: list[str] = []
    for entry in entries:
        for ds in (detail_of(entry, "accuracy").get("datasets") or []):
            name = str(ds.get("label") or ds.get("key"))
            if name not in dataset_names:
                dataset_names.append(name)
    acc_rows = []
    for name in dataset_names:
        cells = []
        for entry in entries:
            score = None
            for ds in (detail_of(entry, "accuracy").get("datasets") or []):
                if str(ds.get("label") or ds.get("key")) == name:
                    scores = [r.get("score") for r in (ds.get("runs") or []) if r.get("score") is not None]
                    score = sum(scores) / len(scores) if scores else None
            cells.append(fmt(score * 100, 2, "%") if score is not None else fmt(None))
        acc_rows.append(row(name, cells))
    if any((detail_of(e, "accuracy").get("cache_metrics") or {}).get("available") for e in entries):
        acc_rows.append(row("缓存命中汇总（HBM / 外部）", [
            _cache_text(detail_of(e, "accuracy").get("cache_metrics")) for e in entries
        ]))

    # ---------- agent ----------
    agent_rows = []
    if any(detail_of(entry, "agent") for entry in entries):
        agent_rows.append(row("服务级成功率", [
            fmt(detail_of(entry, "agent").get("completion_rate") * 100, 1, "%")
            if detail_of(entry, "agent").get("completion_rate") is not None else fmt(None)
            for entry in entries
        ]))
        agent_rows.append(row("每会话请求数", [
            fmt(detail_of(entry, "agent").get("avg_steps"), 1)
            for entry in entries
        ]))
        agent_rows.append(row("会话 / 请求数", [
            (
                f"{int(detail_of(entry, 'agent').get('sessions') or 0)} / "
                f"{int(detail_of(entry, 'agent').get('requests') or 0)}"
                if detail_of(entry, "agent") else '<span class="muted">—</span>'
            )
            for entry in entries
        ]))
        agent_rows.append(row("模式 / 上下文", [
            (
                f"{'降级 smoke' if detail_of(entry, 'agent').get('degraded') else '标准 256K'} · "
                f"{_esc(detail_of(entry, 'agent').get('context_display') or detail_of(entry, 'agent').get('context_label') or '未知')}"
                if detail_of(entry, "agent") else '<span class="muted">—</span>'
            )
            for entry in entries
        ]))
        agent_rows.append(row("提交有效性", [
            (
                "有效" if detail_of(entry, "agent").get("submission_valid") is True
                else ("无效/降级" if detail_of(entry, "agent").get("submission_valid") is False else "—")
            )
            if detail_of(entry, "agent") else '<span class="muted">—</span>'
            for entry in entries
        ]))
        if any((detail_of(e, "agent").get("cache_metrics") or {}).get("available") for e in entries):
            agent_rows.append(row("缓存命中（HBM / 外部）", [
                _cache_text(detail_of(e, "agent").get("cache_metrics")) for e in entries
            ]))

    # ---------- perf 叠加曲线（按 (结果, 压测组) 分线，避免多组同并发锯齿） ----------
    def perf_series(field: str, scale: float) -> list[dict]:
        out = []
        for entry in entries:
            points = (detail_of(entry, "perf").get("points") or [])
            grouped: dict[tuple[int, str], list[tuple[float, float]]] = {}
            for p in points:
                if p.get("concurrency") is None:
                    continue
                g_idx = int(p.get("group_index") or 1)
                g_label = str(p.get("group_label") or "")
                grouped.setdefault((g_idx, g_label), []).append(
                    (float(p.get("concurrency", 0)), float(p.get(field, 0) or 0) / scale)
                )
            multi = len(grouped) > 1
            dashes = ["", "6 3", "2 3", "8 3 2 3"]
            for seq, ((_g_idx, g_label), pts) in enumerate(grouped.items()):
                pts.sort()
                if pts:
                    lbl = f"{entry['label']} ({g_label})" if multi and g_label else entry["label"]
                    dash = dashes[seq % len(dashes)] if multi else ""
                    out.append({"label": lbl, "color": entry["color"], "points": pts, "dash": dash})
        return out

    charts = (
        '<div class="charts-2">'
        + _svg_lines_chart(perf_series("throughput_tok_s", 1.0), title="输出吞吐（tok/s）", unit="tok/s")
        + _svg_lines_chart(perf_series("ttft_avg_ms", 1000.0), title="TTFT avg（秒）", unit="秒")
        + "</div>"
        '<div class="charts-2">'
        + _svg_lines_chart(perf_series("ttft_p99_ms", 1000.0), title="TTFT P99（秒）", unit="秒")
        + _svg_lines_chart(perf_series("tpot_avg_ms", 1.0), title="TPOT avg（毫秒）", unit="毫秒")
        + "</div>"
    )

    header_cells = "\n".join(
        f'<th><span class="dot" style="background:{entry["color"]}"></span>{_esc(entry["label"])}</th>'
        for entry in entries
    )
    meta_cells = "\n".join(
        f"<td class='mono'>{_esc(entry['report'].run_id)}<br>"
        f"<span class='muted'>{_esc(entry['report'].mode)} · {_esc(entry['report'].started_at)}</span></td>"
        for entry in entries
    )
    env_cells = "\n".join(
        (
            lambda rep: (
                f"<td>{_esc((rep.endpoint or {}).get('model', '—'))}"
                + (
                    "<br><span class='muted'>"
                    + _esc(" · ".join(
                        v for v in (
                            ((rep.config_snapshot or {}).get("report") or {}).get("environment", {}).get("hardware"),
                            ((rep.config_snapshot or {}).get("report") or {}).get("environment", {}).get("inference_engine"),
                            ((rep.config_snapshot or {}).get("report") or {}).get("environment", {}).get("ucm_version"),
                        )
                        if v
                    ))
                    + "</span>"
                    if any(
                        ((rep.config_snapshot or {}).get("report") or {}).get("environment", {}).get(k)
                        for k in ("hardware", "inference_engine", "ucm_version")
                    )
                    else ""
                )
                + "</td>"
            )
        )(entry["report"])
        for entry in entries
    )
    conclusion_cells = "\n".join(
        f"<td style='font-weight:700;color:{entry['color']}'>"
        f"{_esc(entry['report'].conclusion)}</td>"
        for entry in entries
    )
    status_cells = "\n".join(
        "<td>" + " · ".join(
            item_status(entry, key) for key in ("perf", "multiturn", "sla", "accuracy", "agent")
        ) + "</td>"
        for entry in entries
    )

    def two_col_table(title: str, rows_html: str) -> str:
        return (
            f"<h2>{_esc(title)}</h2>"
            "<div class='table-wrap'><table>"
            f"<thead><tr><th style='width:220px'>指标</th>{header_cells}</tr></thead>"
            f"<tbody>{rows_html}</tbody></table></div>"
        )

    legend = " ".join(
        f"<span class='legend' style='color:{entry['color']}'>■ {_esc(entry['label'])}</span>"
        for entry in entries
    )

    return f"""<!DOCTYPE html>
<html lang="zh_CN">
<head>
<meta charset="utf-8">
<title>验收结果对比</title>
<style>
:root{{--ink:#1d1d1f;--muted:#86868b;--line:#e8e8ed;--card:#fff}}
*{{box-sizing:border-box}}
body{{margin:0;background:#f5f5f7;color:var(--ink);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
  -webkit-font-smoothing:antialiased}}
main{{max-width:1180px;margin:0 auto;padding:0 24px 60px}}
.hero{{padding:40px 4px 8px}}
.hero h1{{margin:8px 0 4px;font-size:28px;font-weight:700;letter-spacing:-.02em}}
.hero p{{margin:0;color:var(--muted);font-size:13.5px}}
.legend-bar{{display:flex;gap:18px;flex-wrap:wrap;margin:14px 0 6px;font-size:14px;font-weight:600}}
h2{{font-size:19px;margin:34px 4px 12px}}
.card{{background:var(--card);border-radius:20px;box-shadow:0 1px 2px rgba(0,0,0,.03),0 4px 12px rgba(0,0,0,.04);
  padding:22px 26px;margin-bottom:18px}}
.table-wrap{{overflow-x:auto}}
table{{width:100%;border-collapse:separate;border-spacing:0;font-size:13px;
  border:1px solid var(--line);border-radius:12px;overflow:hidden}}
th{{background:#f5f5f7;color:#6e6e73;font-weight:600;text-align:left;padding:9px 12px;white-space:nowrap}}
th .dot{{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}}
td{{padding:9px 12px;border-top:1px solid var(--line);vertical-align:top}}
.muted{{color:#aeaeb2}}
.mono{{font-family:"SF Mono",ui-monospace,Consolas,monospace;font-size:11.5px}}
.charts-2{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
.chart{{background:#fff;border:1px solid var(--line);border-radius:14px;padding:12px}}
.chart svg{{width:100%;height:auto;display:block}}
@media print {{ body{{background:#fff}} .card{{box-shadow:none;border:1px solid var(--line)}} .no-print{{display:none!important}} }}
.print-btn{{border:1px solid var(--line);background:#fff;color:#0071e3;border-radius:999px;padding:7px 16px;font-size:12.5px;font-weight:600;cursor:pointer}}
</style>
</head>
<body>
<main>
  <div class="hero" style="display:flex;align-items:flex-end;justify-content:space-between;gap:12px;flex-wrap:wrap">
    <div>
      <h1>验收结果对比</h1>
      <p>{len(entries)} 份结果并排对比 · 生成自 UCM 推理加速验收工具</p>
      <div class="legend-bar">{legend}</div>
    </div>
    <button class="print-btn no-print" onclick="window.print()">打印 / 另存为 PDF</button>
  </div>

  <div class="card">
    <h2 style="margin-top:0">结果元信息</h2>
    <div class="table-wrap"><table>
      <thead><tr><th style="width:220px"></th>{header_cells}</tr></thead>
      <tbody>
        <tr><td>任务编号</td>{meta_cells}</tr>
        <tr><td>模型与环境</td>{env_cells}</tr>
        <tr><td>验收结论</td>{conclusion_cells}</tr>
        <tr><td>各项状态（性能 · 多轮 · SLA · 精度 · Agent）</td>{status_cells}</tr>
      </tbody></table></div>
  </div>

  {two_col_table("基础性能（最大并发点）", "".join(perf_rows))}
  <div class="card">{charts}</div>
  {two_col_table("多轮对话", "".join(mt_rows))}
  {two_col_table("SLA 自动调优", "".join(sla_rows))}
  {two_col_table("精度得分（均值）", "".join(acc_rows) or "<tr><td class='muted'>无精度数据</td></tr>")}
  {two_col_table("Agent 场景", "".join(agent_rows)) if agent_rows else ""}

  <p class="muted" style="font-size:11.5px">各结果的完整数据请下载对应 run 目录（打包下载），或查看单份验收报告。</p>
</main>
</body>
</html>"""
