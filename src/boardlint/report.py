"""Render a run_all() result as Markdown (demo-video friendly) or JSON."""
from __future__ import annotations

import json

ICON = {"error": "❌", "warning": "⚠️", "info": "ℹ️"}


def to_markdown(result: dict) -> str:
    counts = result["counts"]
    lines = [
        f"# 投板体检报告：{result['project']}",
        "",
        (f"**健康分：{result['score']}/100**" if result['score'] is not None else "**健康分：无法评分（数据不完整，禁止放行）**")
        + f"（错误 {counts.get('error', 0)} · 警告 {counts.get('warning', 0)}"
        f" · 提示 {counts.get('info', 0)}）",
        "",
    ]
    if not result["findings"]:
        lines.append("✅ 未发现问题，可以进入投板前人工复核。")
    for f in result["findings"]:
        lines.append(f"- {ICON[f['severity']]} **[{f['rule']}] {f['designator']}**：{f['message']}")
        lines.append(f"  - 建议：{f['suggestion']}")
    lines += ["", "> 本报告由确定性规则生成；启发式项（如去耦）只提示风险，不替代工程师判断。"]
    return "\n".join(lines) + "\n"


def to_json(result: dict) -> str:
    return json.dumps(result, ensure_ascii=False, indent=2) + "\n"


def to_html(result: dict) -> str:
    """Standalone HTML sign-off report (no external assets), for judges/users
    who will not open a terminal. All dynamic text is escaped."""
    import html as _h
    counts=result["counts"]
    score="无法评分（数据不完整）" if result["score"] is None else f"{result['score']}/100"
    rows="".join(
        f"<tr><td>{_h.escape(f['severity'])}</td><td>{_h.escape(f['rule'])}</td>"
        f"<td>{_h.escape(f['designator'])}</td><td>{_h.escape(f['message'])}<br>"
        f"<small>{_h.escape(f['suggestion'])}</small></td>"
        f"<td><input type=checkbox aria-label=复核></td></tr>"
        for f in result["findings"]) or "<tr><td colspan=5>未发现问题，进入投板前人工复核。</td></tr>"
    return ("<!doctype html><html lang=zh-CN><meta charset=utf-8>"
      f"<title>投板体检报告 {_h.escape(str(result['project']))}</title>"
      "<style>body{font-family:system-ui,sans-serif;margin:2rem;line-height:1.6}"
      "table{border-collapse:collapse;width:100%}td,th{border:1px solid #ccc;padding:.5rem;text-align:left}"
      ".score{font-size:2rem;font-weight:700}</style>"
      f"<h1>投板体检报告：{_h.escape(str(result['project']))}</h1>"
      f"<p class=score>健康分 {score}</p>"
      f"<p>错误 {counts.get('error',0)} · 警告 {counts.get('warning',0)} · 提示 {counts.get('info',0)}</p>"
      "<table><tr><th>级别</th><th>规则</th><th>位号</th><th>问题与建议</th><th>人工复核</th></tr>"
      f"{rows}</table><p>确定性规则生成；启发式项只提示风险，不替代工程师判断与原生 DRC。</p></html>\n")
