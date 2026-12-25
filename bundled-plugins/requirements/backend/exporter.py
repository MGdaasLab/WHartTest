"""Self-contained HTML (print/PDF-ready), Markdown, and Excel-safe CSV exporters for document review reports."""

from __future__ import annotations

import csv
import html
import io
import re
from typing import Any

# 去重展示口径与页面/worker 同源：主条目保留、来源条目隐藏、严重度取最高、位置与维度取并集。
from ai_prompts import apply_doc_dedupe_view

_UNSAFE_FILENAME_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_filename(stem: str, ext: str) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", str(stem or "").strip()).strip(". _")
    cleaned = re.sub(r"\s+", "-", cleaned)[:100] or "review-report"
    return f"{cleaned}.{ext}"


def _score_grade(score: int) -> str:
    if score >= 85:
        return "excellent"
    if score >= 70:
        return "good"
    if score >= 55:
        return "fair"
    return "poor"


def _grade_color(grade: str) -> str:
    return {
        "excellent": "#16a34a",
        "good": "#2563eb",
        "fair": "#d97706",
        "poor": "#dc2626",
    }.get(grade, "#2563eb")


def _grade_bg(grade: str) -> str:
    return {
        "excellent": "#dcfce7",
        "good": "#dbeafe",
        "fair": "#fef3c7",
        "poor": "#fee2e2",
    }.get(grade, "#dbeafe")


def _labels(is_en: bool) -> dict[str, Any]:
    if is_en:
        return {
            "reportTitle": "Document Review Report",
            "score": "Overall Score",
            "grade": {
                "excellent": "Excellent",
                "good": "Good",
                "fair": "Needs Work",
                "poor": "High Risk",
            },
            "conclusion": {
                "pass": "Approve",
                "pass_with_issues": "Approve with Notes",
                "reject": "Reject",
            },
            "docStatus": {
                "unreviewed": "Unreviewed",
                "approved": "Reviewed",
            },
            "checkResult": {"pass": "Pass", "warn": "Attention", "fail": "Fail", "na": "N/A"},
            "severity": {"high": "High", "medium": "Medium", "low": "Low"},
            "lblConclusion": "AI Verdict",
            "lblStatus": "Review Status",
            "lblCheckPass": "Checks Passed",
            "lblIssues": "Issues Found",
            "lblModel": "Model",
            "lblDocType": "Type",
            "lblVersion": "Version",
            "lblTime": "Reviewed At",
            "lblSummary": "AI Summary",
            "lblDimSection": "Dimension Breakdown",
            "lblIssueSection": "Review Issues",
            "colItem": "Dimension",
            "colScore": "Score",
            "colResult": "Result",
            "colNote": "Assessment",
            "colCode": "Code",
            "colTitle": "Issue Title",
            "colSeverity": "Severity",
            "colLocation": "Location",
            "colDesc": "Description",
            "colSuggest": "Recommendation",
            "colOwner": "Owner",
            "colDoc": "Document",
            "colVer": "Doc Version",
            "colOverallScore": "Overall Score",
            "pts": lambda n: f"{n} pts",
            "sevBreakdown": lambda h, m, low: f"{h} High · {m} Medium · {low} Low",
            "mergedBadge": lambda n: f"Merged {n}",
            "mergedSourcesLbl": "Merged Sources",
            "mergedNote": lambda n: f"{n} duplicate issues merged by root cause; deduped list below.",
            "noIssues": "No blocking issues were identified.",
            "footerNote": "Exported from WHartTest Requirements Management · Print or Save as PDF (Ctrl/Cmd+P)",
            "filePrefix": "review-report",
        }
    return {
        "reportTitle": "需求文档评审报告",
        "score": "综合评分",
        "grade": {
            "excellent": "优秀",
            "good": "良好",
            "fair": "待完善",
            "poor": "风险较高",
        },
        "conclusion": {
            "pass": "建议通过",
            "pass_with_issues": "有条件通过",
            "reject": "建议退回",
        },
        "docStatus": {
            "unreviewed": "未评审",
            "approved": "已评审",
        },
        "checkResult": {"pass": "通过", "warn": "需关注", "fail": "不通过", "na": "不适用"},
        "severity": {"high": "高危", "medium": "中危", "low": "低危"},
        "lblConclusion": "AI 结论",
        "lblStatus": "评审状态",
        "lblCheckPass": "检查项通过",
        "lblIssues": "发现问题",
        "lblModel": "评审模型",
        "lblDocType": "文档类型",
        "lblVersion": "文档版本",
        "lblTime": "评审时间",
        "lblSummary": "AI 摘要",
        "lblDimSection": "分维度审查明细",
        "lblIssueSection": "发现问题清单",
        "colItem": "检查维度",
        "colScore": "评分",
        "colResult": "结果",
        "colNote": "审查说明",
        "colCode": "编号",
        "colTitle": "问题标题",
        "colSeverity": "严重度",
        "colLocation": "位置",
        "colDesc": "问题描述",
        "colSuggest": "修改建议",
        "colOwner": "负责人",
        "colDoc": "文档名称",
        "colVer": "文档版本",
        "colOverallScore": "综合评分",
        "pts": lambda n: f"{n} 分",
        "sevBreakdown": lambda h, m, low: f"高危 {h} · 中危 {m} · 低危 {low}",
        "mergedBadge": lambda n: f"已合并 {n} 条",
        "mergedSourcesLbl": "已合并来源",
        "mergedNote": lambda n: f"已按根因合并 {n} 条重复问题，以下为去重后清单。",
        "noIssues": "未发现阻断性问题。",
        "footerNote": "由 WHartTest 需求管理导出 · 支持浏览器直接打印或另存为 PDF（Ctrl/Cmd + P）",
        "filePrefix": "需求评审报告",
    }


def _md_cell(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").strip()


def _csv_safe(value: Any) -> str:
    s = str(value if value is not None else "")
    if s and s[0] in _CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def _review_status_label(lb: dict[str, Any], doc: dict[str, Any]) -> str:
    # WHTEST-1198: 人工确认流程已移除，展示只剩未评审/已评审；遗留 pending_confirm/rejected 归一为已评审。
    raw = str(doc.get("reviewStatus") or "")
    status = "approved" if raw in ("pending_confirm", "rejected") else raw
    return str(lb["docStatus"].get(status, status or "-"))


def _render_markdown(
    doc: dict[str, Any],
    review: dict[str, Any],
    issues: list[dict[str, Any]],
    *,
    is_en: bool,
    merged_total: int = 0,
) -> str:
    lb = _labels(is_en)
    score = max(0, min(100, int(review.get("score") or 0)))
    grade = _score_grade(score)
    checklist = list(review.get("checklist") or [])
    passed = sum(1 for c in checklist if c.get("result") == "pass")
    applicable = sum(1 for c in checklist if c.get("result") != "na") or len(checklist)
    high_c = sum(1 for i in issues if i.get("severity") == "high")
    med_c = sum(1 for i in issues if i.get("severity") == "medium")
    low_c = sum(1 for i in issues if i.get("severity") == "low")
    ver_label = str(review.get("docVersionLabel") or doc.get("currentVersion") or "V1")
    conc_label = lb["conclusion"].get(review.get("aiConclusion"), str(review.get("aiConclusion") or "-"))
    status_label = _review_status_label(lb, doc)

    lines: list[str] = [
        f"# {lb['reportTitle']}：{doc.get('name', '')} ({ver_label})"
        if not is_en
        else f"# {lb['reportTitle']}: {doc.get('name', '')} ({ver_label})",
        "",
        f"| {lb['score']} | {lb['lblConclusion']} | {lb['lblStatus']} | {lb['lblCheckPass']} | {lb['lblIssues']} | {lb['lblModel']} |",
        "| :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| **{score} / 100** ({lb['grade'][grade]}) | {_md_cell(conc_label)} | {_md_cell(status_label)} | {passed}/{applicable} | {len(issues)} ({lb['sevBreakdown'](high_c, med_c, low_c)}) | `{_md_cell(review.get('modelName') or '-')}` |",
        "",
        f"- **{lb['lblDocType']}**: {doc.get('docType') or '-'}",
        f"- **{lb['lblVersion']}**: {ver_label}",
        f"- **{lb['lblTime']}**: {review.get('createdAt') or '-'}",
    ]
    if merged_total > 0:
        lines.append(f"- _{lb['mergedNote'](merged_total)}_")

    lines.extend(
        [
            "",
            f"## {lb['lblSummary']}",
            "",
            str(review.get("aiSummary") or "-").strip(),
            "",
            f"## {lb['lblDimSection']} ({len(checklist)})",
            "",
            f"| {lb['colItem']} | {lb['colScore']} | {lb['colResult']} | {lb['colNote']} |",
            "| :--- | :---: | :---: | :--- |",
        ]
    )
    for row in checklist:
        raw_sc = row.get("score")
        sc_txt = lb["pts"](int(raw_sc)) if isinstance(raw_sc, (int, float)) else "—"
        res_txt = lb["checkResult"].get(row.get("result"), str(row.get("result") or "-"))
        lines.append(
            f"| **{_md_cell(row.get('item'))}** | {sc_txt} | {_md_cell(res_txt)} | {_md_cell(row.get('note'))} |"
        )

    lines.extend(["", f"## {lb['lblIssueSection']} ({len(issues)})", ""])
    if not issues:
        lines.append(f"_{lb['noIssues']}_")
    else:
        for idx, iss in enumerate(issues, 1):
            sev_txt = lb["severity"].get(iss.get("severity"), str(iss.get("severity") or "-"))
            merged_n_md = int(iss.get("mergedCount") or 0)
            md_badge = f"\uff08{lb['mergedBadge'](merged_n_md)}\uff09" if merged_n_md > 0 else ""
            lines.extend(
                [
                    f"### {idx}. [{sev_txt}] {iss.get('code', '')} — {iss.get('title', '')}{md_badge}",
                    "",
                    f"- **{lb['colItem']}**: {iss.get('checkItem') or '-'}  ",
                    f"- **{lb['colLocation']}**: {iss.get('location') or '-'}  ",
                    f"- **{lb['colOwner']}**: {iss.get('owner') or '-'}",
                    "",
                    f"**{lb['colDesc']}**：{str(iss.get('description') or '-').strip()}"
                    if not is_en
                    else f"**{lb['colDesc']}**: {str(iss.get('description') or '-').strip()}",
                    "",
                    f"**{lb['colSuggest']}**：{str(iss.get('suggestion') or '-').strip()}"
                    if not is_en
                    else f"**{lb['colSuggest']}**: {str(iss.get('suggestion') or '-').strip()}",
                    "",
                ]
            )
            if int(iss.get("mergedCount") or 0) > 0:
                merged_txt = "、".join(str(c) for c in iss.get("mergedFrom") or [])
                reason_txt = str(iss.get("mergeReason") or "").strip()
                joined = f"{merged_txt}（{reason_txt}）" if reason_txt and not is_en else (
                    f"{merged_txt} ({reason_txt})" if reason_txt else merged_txt
                )
                lines.append(f"- **{lb['mergedSourcesLbl']}**: {joined}")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_csv(
    doc: dict[str, Any],
    review: dict[str, Any],
    issues: list[dict[str, Any]],
    *,
    is_en: bool,
) -> str:
    lb = _labels(is_en)
    score = max(0, min(100, int(review.get("score") or 0)))
    ver_label = str(review.get("docVersionLabel") or doc.get("currentVersion") or "V1")
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(
        [
            lb["colCode"],
            lb["colTitle"],
            lb["colSeverity"],
            lb["colItem"],
            lb["colLocation"],
            lb["colDesc"],
            lb["colSuggest"],
            lb["mergedSourcesLbl"],
            lb["colOwner"],
            lb["colDoc"],
            lb["colVer"],
            lb["colOverallScore"],
        ]
    )
    for iss in issues:
        merged_codes = "、".join(str(c) for c in iss.get("mergedFrom") or [])
        merged_reason = str(iss.get("mergeReason") or "").strip()
        merged_txt = f"{merged_codes}（{merged_reason}）" if merged_reason else merged_codes
        writer.writerow(
            [
                _csv_safe(iss.get("code") or ""),
                _csv_safe(iss.get("title") or ""),
                _csv_safe(lb["severity"].get(iss.get("severity"), iss.get("severity") or "")),
                _csv_safe(iss.get("checkItem") or ""),
                _csv_safe(iss.get("location") or ""),
                _csv_safe(iss.get("description") or ""),
                _csv_safe(iss.get("suggestion") or ""),
                _csv_safe(merged_txt),
                _csv_safe(iss.get("owner") or ""),
                _csv_safe(doc.get("name") or ""),
                _csv_safe(ver_label),
                f"{score}/100",
            ]
        )
    return buf.getvalue()


def _render_html(
    doc: dict[str, Any],
    review: dict[str, Any],
    issues: list[dict[str, Any]],
    *,
    is_en: bool,
    merged_total: int = 0,
) -> str:
    lb = _labels(is_en)
    e = lambda v: html.escape(str(v if v is not None else ""), quote=True)  # noqa: E731
    score = max(0, min(100, int(review.get("score") or 0)))
    grade = _score_grade(score)
    ring_color = _grade_color(grade)
    grade_bg = _grade_bg(grade)
    circumference = 2 * 3.14159265 * 44
    dash_offset = circumference * (1 - score / 100.0)

    checklist = list(review.get("checklist") or [])
    passed = sum(1 for c in checklist if c.get("result") == "pass")
    applicable = sum(1 for c in checklist if c.get("result") != "na") or len(checklist)
    high_c = sum(1 for i in issues if i.get("severity") == "high")
    med_c = sum(1 for i in issues if i.get("severity") == "medium")
    low_c = sum(1 for i in issues if i.get("severity") == "low")

    ver_label = str(review.get("docVersionLabel") or doc.get("currentVersion") or "V1")
    conc_label = lb["conclusion"].get(review.get("aiConclusion"), str(review.get("aiConclusion") or "-"))
    status_label = _review_status_label(lb, doc)

    res_badge_style = {
        "pass": "background:#dcfce7;color:#15803d;",
        "warn": "background:#fef3c7;color:#b45309;",
        "fail": "background:#fee2e2;color:#b91c1c;",
        "na": "background:#f1f5f9;color:#475569;",
    }
    sev_badge_style = {
        "high": "background:#fee2e2;color:#b91c1c;",
        "medium": "background:#fef3c7;color:#b45309;",
        "low": "background:#f1f5f9;color:#475569;",
    }

    check_rows_html: list[str] = []
    for row in checklist:
        raw_sc = row.get("score")
        if isinstance(raw_sc, (int, float)):
            sc_i = max(0, min(100, int(round(raw_sc))))
            sc_g = _score_grade(sc_i)
            sc_col = _grade_color(sc_g)
            score_cell = (
                f'<div class="score-cell">'
                f'<span class="score-num" style="color:{sc_col}">{e(lb["pts"](sc_i))}</span>'
                f'<span class="score-bar"><i style="width:{sc_i}%;background:{sc_col}"></i></span>'
                f"</div>"
            )
        else:
            score_cell = '<span class="muted">—</span>'
        res_key = str(row.get("result") or "warn")
        res_txt = lb["checkResult"].get(res_key, res_key)
        check_rows_html.append(
            "<tr>"
            f'<td><strong>{e(row.get("item"))}</strong></td>'
            f"<td>{score_cell}</td>"
            f'<td><span class="pill" style="{res_badge_style.get(res_key, res_badge_style["warn"])}">{e(res_txt)}</span></td>'
            f'<td>{e(row.get("note"))}</td>'
            "</tr>"
        )

    colon = ": " if is_en else "："
    issue_cards_html: list[str] = []
    if not issues:
        issue_cards_html.append(f'<div class="empty-note">{e(lb["noIssues"])}</div>')
    else:
        for iss in issues:
            sev_key = str(iss.get("severity") or "medium")
            sev_txt = lb["severity"].get(sev_key, sev_key)
            merged_n = int(iss.get("mergedCount") or 0)
            merged_pill_html = ""
            if merged_n > 0:
                merged_codes = "、".join(str(c) for c in iss.get("mergedFrom") or [])
                merged_reason = str(iss.get("mergeReason") or "").strip()
                merged_title = f"{lb['mergedSourcesLbl']}: {merged_codes}"
                if merged_reason:
                    merged_title += f" · {merged_reason}"
                merged_pill_html = (
                    f'<span class="pill" style="background:#f1f5f9;color:#475569;" '
                    f'title="{e(merged_title)}">{e(lb["mergedBadge"](merged_n))}</span>'
                )
            issue_cards_html.append(
                '<article class="issue-card">'
                '<div class="issue-head">'
                f'<span class="pill" style="{sev_badge_style.get(sev_key, sev_badge_style["medium"])}">{e(sev_txt)}</span>'
                f'<span class="mono code">{e(iss.get("code"))}</span>'
                f'<strong class="issue-title">{e(iss.get("title"))}</strong>'
                f"{merged_pill_html}"
                "</div>"
                '<div class="issue-meta">'
                f'<span><strong>{e(lb["colItem"])}{colon}</strong>{e(iss.get("checkItem") or "-")}</span>'
                f'<span><strong>{e(lb["colLocation"])}{colon}</strong>{e(iss.get("location") or "-")}</span>'
                f'<span><strong>{e(lb["colOwner"])}{colon}</strong>{e(iss.get("owner") or "-")}</span>'
                "</div>"
                '<div class="issue-grid">'
                f'<div><div class="lbl">{e(lb["colDesc"])}</div><p>{e(iss.get("description") or "-")}</p></div>'
                f'<div><div class="lbl">{e(lb["colSuggest"])}</div><p>{e(iss.get("suggestion") or "-")}</p></div>'
                "</div>"
                "</article>"
            )

    lang_attr = "en" if is_en else "zh-CN"
    merged_kpi_sub_html = f'<div class="kpi-sub">{e(lb["mergedNote"](merged_total))}</div>' if merged_total > 0 else ""
    return f"""<!doctype html>
<html lang="{lang_attr}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{e(lb["reportTitle"])} · {e(doc.get("name"))} ({e(ver_label)})</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 28px 24px 44px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      font-size: 13.5px;
      line-height: 1.6;
      color: #0f172a;
      background: #f8fafc;
      -webkit-print-color-adjust: exact;
      print-color-adjust: exact;
    }}
    .wrap {{ max-width: 1100px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }}
    .card {{ background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 20px 22px; }}
    .top {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; flex-wrap: wrap; }}
    h1 {{ margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.02em; }}
    .meta-row {{ display: flex; flex-wrap: wrap; gap: 14px; margin-top: 6px; font-size: 12.5px; color: #64748b; }}
    .pill {{ display: inline-flex; align-items: center; padding: 2px 9px; border-radius: 999px; font-size: 11.5px; font-weight: 600; white-space: nowrap; }}
    .hero {{ display: grid; grid-template-columns: 180px minmax(0, 1fr); gap: 18px; align-items: stretch; }}
    @media (max-width: 720px) {{ .hero {{ grid-template-columns: minmax(0, 1fr); }} }}
    .score-box {{ display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 8px; padding: 14px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; }}
    .ring-wrap {{ position: relative; width: 108px; height: 108px; display: grid; place-items: center; }}
    .ring-wrap svg {{ width: 108px; height: 108px; transform: rotate(-90deg); }}
    .ring-val {{ position: absolute; text-align: center; line-height: 1; }}
    .ring-num {{ display: block; font-size: 28px; font-weight: 700; font-variant-numeric: tabular-nums; }}
    .ring-max {{ display: block; margin-top: 3px; font-size: 11px; color: #64748b; }}
    .hero-right {{ display: flex; flex-direction: column; gap: 12px; }}
    .kpis {{ display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }}
    @media (max-width: 720px) {{ .kpis {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }} }}
    .kpi {{ padding: 10px 12px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; }}
    .kpi-lbl {{ font-size: 11.5px; color: #64748b; }}
    .kpi-val {{ margin-top: 2px; font-size: 16px; font-weight: 650; }}
    .kpi-sub {{ margin-top: 2px; font-size: 11px; color: #64748b; }}
    .callout {{ padding: 10px 14px; background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; font-size: 13px; color: #334155; }}
    h2 {{ margin: 0 0 12px; font-size: 15px; font-weight: 650; display: flex; align-items: center; gap: 8px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 10px 12px; border-bottom: 1px solid #e2e8f0; text-align: left; vertical-align: top; }}
    th {{ background: #f8fafc; font-size: 12px; font-weight: 600; color: #475569; }}
    tr:last-child td {{ border-bottom: 0; }}
    .score-cell {{ display: inline-flex; align-items: center; gap: 8px; white-space: nowrap; }}
    .score-num {{ min-width: 38px; font-weight: 650; font-variant-numeric: tabular-nums; }}
    .score-bar {{ width: 52px; height: 5px; border-radius: 999px; background: #e2e8f0; overflow: hidden; display: inline-block; }}
    .score-bar > i {{ display: block; height: 100%; border-radius: 999px; }}
    .issue-list {{ display: flex; flex-direction: column; gap: 10px; }}
    .issue-card {{ border: 1px solid #e2e8f0; border-radius: 10px; padding: 12px 14px; background: #ffffff; break-inside: avoid; }}
    .issue-head {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
    .issue-title {{ font-size: 13.5px; color: #0f172a; }}
    .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    .code {{ font-size: 12px; color: #64748b; }}
    .issue-meta {{ display: flex; flex-wrap: wrap; gap: 14px; margin-top: 6px; font-size: 12px; color: #64748b; }}
    .issue-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; margin-top: 10px; padding-top: 10px; border-top: 1px dashed #e2e8f0; }}
    @media (max-width: 720px) {{ .issue-grid {{ grid-template-columns: minmax(0, 1fr); }} }}
    .issue-grid .lbl {{ font-size: 11.5px; font-weight: 600; color: #475569; margin-bottom: 3px; }}
    .issue-grid p {{ margin: 0; font-size: 12.5px; color: #334155; white-space: pre-wrap; }}
    .muted {{ color: #94a3b8; }}
    .empty-note {{ text-align: center; padding: 20px; color: #64748b; }}
    .foot {{ text-align: center; font-size: 11.5px; color: #94a3b8; margin-top: 4px; }}
    @media print {{
      body {{ background: #ffffff; padding: 0; }}
      .card {{ border-color: #cbd5e1; box-shadow: none; }}
      tr, .issue-card, .hero {{ break-inside: avoid; }}
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header class="card">
      <div class="top">
        <div>
          <h1>{e(lb["reportTitle"])} · {e(doc.get("name"))}</h1>
          <div class="meta-row">
            <span>{e(lb["lblDocType"])}: {e(doc.get("docType") or "-")}</span>
            <span>{e(lb["lblVersion"])}: {e(ver_label)}</span>
            <span>{e(lb["lblTime"])}: {e(review.get("createdAt") or "-")}</span>
          </div>
        </div>
        <span class="pill" style="background:#f1f5f9;color:#334155;">{e(lb["lblStatus"])}: {e(status_label)}</span>
      </div>
    </header>

    <section class="card hero">
      <div class="score-box">
        <div class="kpi-lbl">{e(lb["score"])}</div>
        <div class="ring-wrap">
          <svg viewBox="0 0 100 100" aria-hidden="true">
            <circle cx="50" cy="50" r="44" fill="none" stroke="#e2e8f0" stroke-width="8"></circle>
            <circle cx="50" cy="50" r="44" fill="none" stroke="{ring_color}" stroke-width="8" stroke-linecap="round"
              stroke-dasharray="{circumference:.2f}" stroke-dashoffset="{dash_offset:.2f}"></circle>
          </svg>
          <div class="ring-val">
            <span class="ring-num">{score}</span>
            <span class="ring-max">/ 100</span>
          </div>
        </div>
        <span class="pill" style="background:{grade_bg};color:{ring_color};">{e(lb["grade"][grade])}</span>
      </div>
      <div class="hero-right">
        <div class="kpis">
          <div class="kpi"><div class="kpi-lbl">{e(lb["lblConclusion"])}</div><div class="kpi-val">{e(conc_label)}</div></div>
          <div class="kpi"><div class="kpi-lbl">{e(lb["lblCheckPass"])}</div><div class="kpi-val">{passed}/{applicable}</div></div>
          <div class="kpi"><div class="kpi-lbl">{e(lb["lblIssues"])}</div><div class="kpi-val">{len(issues)}</div><div class="kpi-sub">{e(lb["sevBreakdown"](high_c, med_c, low_c))}</div>{merged_kpi_sub_html}</div>
          <div class="kpi"><div class="kpi-lbl">{e(lb["lblModel"])}</div><div class="kpi-val mono" style="font-size:13.5px">{e(review.get("modelName") or "-")}</div></div>
        </div>
        <div class="callout"><strong>{e(lb["lblSummary"])}{colon}</strong>{e(review.get("aiSummary") or "-")}</div>
      </div>
    </section>

    <section class="card">
      <h2>{e(lb["lblDimSection"])} <span class="pill" style="background:#f1f5f9;color:#475569;">{len(checklist)}</span></h2>
      <table>
        <thead>
          <tr>
            <th style="width:180px">{e(lb["colItem"])}</th>
            <th style="width:130px">{e(lb["colScore"])}</th>
            <th style="width:92px">{e(lb["colResult"])}</th>
            <th>{e(lb["colNote"])}</th>
          </tr>
        </thead>
        <tbody>{"".join(check_rows_html)}</tbody>
      </table>
    </section>

    <section class="card">
      <h2>{e(lb["lblIssueSection"])} <span class="pill" style="background:#f1f5f9;color:#475569;">{len(issues)}</span></h2>
      <div class="issue-list">{"".join(issue_cards_html)}</div>
    </section>

    <footer class="foot">{e(lb["footerNote"])}</footer>
  </div>
</body>
</html>
"""


def export_document_review(
    report: dict[str, Any],
    *,
    fmt: str = "html",
    language: str = "zh",
) -> dict[str, str]:
    """Render a document review report into `html`, `md`, or `csv`."""
    doc = report.get("document") or {}
    review = report.get("review")
    # WHTEST-1198: 评审问题没有处理流程——三种格式都只输出问题的客观字段，不读 state / resolutionNote
    # （待处理 / 已处理 / 已忽略）与人工确认意见；数据里的状态字段原样保留，只是不进报告。
    issues = list(report.get("issues") or [])
    if not isinstance(review, dict):
        raise ValueError("review_not_found")

    # 末位去重：评审行存有合并分组时，导出与页面同口径展示去重后清单（主条目带「已合并 N 条」）。
    dedupe = review.get("dedupe")
    if isinstance(dedupe, dict) and dedupe.get("groups"):
        issues, merged_total = apply_doc_dedupe_view(issues, dedupe)
    else:
        merged_total = 0

    norm_fmt = str(fmt or "html").strip().lower()
    if norm_fmt == "markdown":
        norm_fmt = "md"
    if norm_fmt not in ("html", "md", "csv"):
        raise ValueError("invalid_export_format")

    is_en = str(language or "zh").strip().lower() == "en"
    lb = _labels(is_en)
    ver_label = str(review.get("docVersionLabel") or doc.get("currentVersion") or "V1")
    stem = f"{lb['filePrefix']}-{doc.get('name') or 'document'}-{ver_label}"

    if norm_fmt == "html":
        return {
            "format": "html",
            "filename": _safe_filename(stem, "html"),
            "mimeType": "text/html; charset=utf-8",
            "content": _render_html(doc, review, issues, is_en=is_en, merged_total=merged_total),
        }
    if norm_fmt == "md":
        return {
            "format": "md",
            "filename": _safe_filename(stem, "md"),
            "mimeType": "text/markdown; charset=utf-8",
            "content": _render_markdown(doc, review, issues, is_en=is_en, merged_total=merged_total),
        }
    return {
        "format": "csv",
        "filename": _safe_filename(stem, "csv"),
        "mimeType": "text/csv; charset=utf-8",
        "content": _render_csv(doc, review, issues, is_en=is_en),
    }
