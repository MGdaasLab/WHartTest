"""Exports for the API Testing plugin: a self-contained HTML run report.

The report is a single file: inline CSS only, no external resources and no scripts, so it can be
archived, mailed or opened anywhere without leaking anything to the network.
"""

from __future__ import annotations

import html
import json
from datetime import datetime
from typing import Any

# The report travels base64-encoded inside one JSON-RPC frame (1 MiB): the decoded file stays
# around 600 KB, measured in UTF-8 bytes (CJK text is three bytes per character).
MAX_REPORT_BYTES = 560 * 1024
_RESULT_COLUMNS = ("#", "kind", "method", "itemName", "status", "httpStatus", "time", "assertions")

_LABELS: dict[str, dict[str, Any]] = {
    "zh": {
        "lang": "zh-CN",
        "title": "接口测试执行报告",
        "project": "项目",
        "version": "版本",
        "name": "执行名称",
        "environment": "环境",
        "generated": "生成时间",
        "duration": "耗时",
        "total": "总数",
        "passed": "通过",
        "failed": "失败",
        "error": "异常",
        "passRate": "通过率",
        "kind": "类型",
        "method": "方法",
        "itemName": "名称",
        # The result table's status column carries the passed / failed badge, hence "result".
        "status": "结果",
        "httpStatus": "状态码",
        "time": "耗时",
        "assertions": "断言",
        "item": "接口用例",
        "scenario": "场景用例",
        "request": "请求",
        "response": "响应",
        "assertionDetail": "断言明细",
        "extracted": "提取的变量",
        "step": "步骤",
        "source": "来源",
        "property": "属性",
        "operator": "算子",
        "expected": "期望",
        "actual": "实际",
        "result": "结果",
        "errorColumn": "错误",
        "headers": "请求头",
        "none": "（无）",
        "iteration": "第 {index} / {total} 行",
        "truncated": "已截断",
        "omitted": "报告体积超限，其余明细已省略；完整内容请在系统中查看该执行记录。",
        "runStatus": {"done": "已完成", "cancelled": "已取消", "failed": "执行失败", "running": "执行中", "queued": "排队中"},
        "resultStatus": {"passed": "通过", "failed": "失败", "error": "异常", "skipped": "跳过", "cancelled": "已取消"},
    },
    "en": {
        "lang": "en",
        "title": "API Test Run Report",
        "project": "Project",
        "version": "Version",
        "name": "Run",
        "environment": "Environment",
        "generated": "Generated",
        "duration": "Duration",
        "total": "Total",
        "passed": "Passed",
        "failed": "Failed",
        "error": "Error",
        "passRate": "Pass rate",
        "kind": "Kind",
        "method": "Method",
        "itemName": "Name",
        "status": "Result",
        "httpStatus": "HTTP",
        "time": "Time",
        "assertions": "Assertions",
        "item": "API case",
        "scenario": "Scenario case",
        "request": "Request",
        "response": "Response",
        "assertionDetail": "Assertion details",
        "extracted": "Extracted variables",
        "step": "Step",
        "source": "Source",
        "property": "Property",
        "operator": "Operator",
        "expected": "Expected",
        "actual": "Actual",
        "result": "Result",
        "errorColumn": "Error",
        "headers": "Headers",
        "none": "(none)",
        "iteration": "Row {index} of {total}",
        "truncated": "truncated",
        "omitted": "The report reached its size limit; remaining details were left out. Open the run in the system for the full content.",
        "runStatus": {"done": "Finished", "cancelled": "Cancelled", "failed": "Failed", "running": "Running", "queued": "Queued"},
        "resultStatus": {"passed": "Passed", "failed": "Failed", "error": "Error", "skipped": "Skipped", "cancelled": "Cancelled"},
    },
}

_CSS = """
*{box-sizing:border-box}
body{margin:0;padding:32px;background:#f5f6f7;color:#1f2329;
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,
  "PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1200px;margin:0 auto;padding:24px 32px;background:#fff;border:1px solid #e5e6eb;border-radius:8px}
h1{margin:0 0 14px;font-size:20px}
.meta{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:6px 24px;margin:0 0 20px;font-size:13px}
.meta div{display:flex;gap:8px}.meta dt{min-width:64px;color:#86909c}.meta dd{margin:0;font-weight:600;word-break:break-all}
.cards{display:flex;flex-wrap:wrap;gap:12px;margin:0 0 8px}
.card{flex:1 1 120px;padding:10px 14px;border:1px solid #e5e6eb;border-radius:8px}
.card b{display:block;font-size:22px}.card span{font-size:12px;color:#86909c}
.card.passed b{color:#00b42a}.card.failed b{color:#f53f3f}.card.error b{color:#ff7d00}
.note{margin:0 0 16px;padding:8px 12px;border-radius:6px;background:#fff7e8;color:#7e4b05}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 10px;border:1px solid #e5e6eb;text-align:left;vertical-align:top;word-break:break-word}
th{background:#f7f8fa;font-weight:600;white-space:nowrap}
td.detail{background:#fafbfc}
td.detail table{margin:6px 0;font-size:12px;background:#fff}
.st{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;white-space:nowrap}
.st-passed{background:#e8ffea;color:#00b42a}.st-failed{background:#ffece8;color:#f53f3f}
.st-error{background:#fff3e8;color:#ff7d00}.st-skipped,.st-cancelled{background:#f2f3f5;color:#86909c}
details{margin:6px 0}summary{cursor:pointer;font-weight:600;color:#165dff}
details.step{padding:8px 10px;margin:8px 0;border:1px solid #e5e6eb;border-radius:6px;background:#fff}
pre{margin:6px 0 10px;padding:10px 12px;background:#f7f8fa;border:1px solid #e5e6eb;border-radius:6px;
  white-space:pre-wrap;word-break:break-all;max-height:360px;overflow:auto;
  font:12px/1.5 ui-monospace,SFMono-Regular,Consolas,"Courier New",monospace}
.mono{font-family:ui-monospace,SFMono-Regular,Consolas,"Courier New",monospace}
@media print{body{padding:0;background:#fff}.wrap{border:0;padding:0}details{break-inside:avoid}}
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _mono(value: Any) -> str:
    return f'<span class="mono">{_e(value)}</span>'


def _table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_e(item)}</th>" for item in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _status_badge(status: str, labels: dict[str, Any]) -> str:
    text = labels["resultStatus"].get(status, status or "-")
    return f'<span class="st st-{_e(status)}">{_e(text)}</span>'


def _status_code(response: dict[str, Any] | None) -> str:
    code = (response or {}).get("statusCode")
    return "-" if code is None else str(code)


def _pretty(text: str, limit: int) -> str:
    """Body preview: pretty JSON when it parses, raw text otherwise, always bounded."""
    body = str(text or "")
    cut = ""
    if len(body) > limit:
        body, cut = body[:limit], "…"
    stripped = body.strip()
    if stripped[:1] in ("{", "["):
        try:
            pretty = json.dumps(json.loads(stripped), ensure_ascii=False, indent=2)
        except ValueError:
            return body + cut
        if len(pretty) <= limit * 1.2:
            return pretty + cut
    return body + cut


def _headers_block(headers: Any, labels: dict[str, Any]) -> str:
    pairs = headers.items() if isinstance(headers, dict) else []
    rows = [[_mono(name), _mono(value)] for name, value in pairs]
    return _table([labels["headers"], ""], rows or [[_e(labels["none"]), ""]])


def _details(summary: str, inner: str) -> str:
    return f"<details><summary>{summary}</summary>{inner}</details>"


def _exchange_detail(
    request: dict[str, Any] | None,
    response: dict[str, Any] | None,
    labels: dict[str, Any],
    body_chars: int,
) -> str:
    """Collapsible request / response blocks of one executed step."""
    parts: list[str] = []
    if request:
        summary = f"{_e(labels['request'])} · {_e(request.get('method') or '')} {_e(request.get('url') or '')}"
        body = str(request.get("body") or "")
        inner = _headers_block(request.get("headers") or {}, labels)
        inner += f"<pre>{_e(body)}</pre>" if body else ""
        parts.append(_details(summary, inner))
    if response:
        marks = [f"{int(response.get('size') or 0)} B"]
        if response.get("truncated"):
            marks.append(str(labels["truncated"]))
        summary = (
            f"{_e(labels['response'])} · {_e(response.get('statusCode'))} "
            f"{_e(response.get('statusText') or '')} · {int(response.get('durationMs') or 0)} ms · "
            + _e(" · ".join(marks))
        )
        body = _pretty(str(response.get("body") or ""), body_chars)
        inner = _headers_block(response.get("headers") or {}, labels)
        inner += f"<pre>{_e(body)}</pre>" if body else ""
        parts.append(_details(summary, inner))
    return "".join(parts)


def _assertion_details(assertions: list[dict[str, Any]], labels: dict[str, Any]) -> str:
    if not assertions:
        return ""
    rows = [
        [
            _e(item.get("source")),
            _mono(item.get("property")),
            _e(item.get("operator")),
            _mono(item.get("expected")),
            _mono(json.dumps(item.get("actual"), ensure_ascii=False)),
            _e(labels["passed"] if item.get("success") else labels["failed"]),
            _e(item.get("error")),
        ]
        for item in assertions
    ]
    table = _table(
        [
            labels["source"], labels["property"], labels["operator"], labels["expected"],
            labels["actual"], labels["result"], labels["errorColumn"],
        ],
        rows,
    )
    return _details(_e(labels["assertionDetail"]), table)


def _extract_details(extracts: list[dict[str, Any]], labels: dict[str, Any]) -> str:
    if not extracts:
        return ""
    rows = [[_mono(item.get("variable")), _mono(item.get("value"))] for item in extracts]
    return _details(_e(labels["extracted"]), _table(["", ""], rows))


def _result_markup(index: int, result: dict[str, Any], labels: dict[str, Any], body_chars: int) -> str:
    """One result row plus its collapsible detail row."""
    assertions = result.get("assertions") or []
    passed = sum(1 for item in assertions if item.get("success"))
    request = result.get("request") or {}
    # ``case`` is the kind stored by the old case design: it is shown as a test item too.
    kind = str(result.get("kind") or "")
    name_cell = f"{_mono(result.get('code'))} {_e(result.get('name'))}"
    iteration = result.get("iteration") if isinstance(result.get("iteration"), dict) else None
    if iteration:
        template = str(labels.get("iteration") or "")
        label = template.format(index=iteration.get("index"), total=iteration.get("total"))
        name_cell += f" <span class='mono'>{_e(label)}</span>"
    cells = [
        str(index),
        _e(labels["scenario"] if kind == "scenario" else labels["item"]),
        _mono(request.get("method") or ""),
        name_cell,
        _status_badge(str(result.get("status") or ""), labels),
        _e(_status_code(result.get("response"))),
        f"{int(result.get('durationMs') or 0)} ms",
        f"{passed}/{len(assertions)}",
    ]
    main = "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"

    detail: list[str] = []
    if result.get("error"):
        detail.append(f"<p class='note'>{_e(result['error'])}</p>")
    steps = result.get("steps") if result.get("kind") == "scenario" else None
    if steps is not None:
        for position, step in enumerate(steps, 1):
            summary = (
                f"{_e(labels['step'])} {position} · {_e(step.get('code'))} {_e(step.get('name'))} · "
                f"{_status_badge(str(step.get('status') or ''), labels)} · "
                f"{_e(_status_code(step.get('response')))} · {int(step.get('durationMs') or 0)} ms"
            )
            if step.get("error"):
                summary += f" · {_e(step['error'])}"
            inner = _exchange_detail(step.get("request"), step.get("response"), labels, body_chars)
            inner += _assertion_details(step.get("assertions") or [], labels)
            inner += _extract_details(step.get("extracts") or [], labels)
            detail.append(f"<details class='step'><summary>{summary}</summary>{inner}</details>")
    else:
        detail.append(_exchange_detail(request, result.get("response"), labels, body_chars))
        detail.append(_assertion_details(assertions, labels))
        detail.append(_extract_details(result.get("extracts") or [], labels))
    return main + f"<tr><td class='detail' colspan='{len(_RESULT_COLUMNS)}'>{''.join(detail)}</td></tr>"


def _local_timestamp() -> str:
    """Local time with its offset, as the test-cases plugin's report writes it."""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S (%z)")


def build_run_report(
    run: dict[str, Any],
    *,
    project_name: str,
    version_name: str,
    language: str = "zh",
    body_chars: int = 4096,
    generated_at: str = "",
) -> tuple[str, int]:
    """Self-contained HTML report for one run (inline CSS, no links, no scripts).

    Returns the document and how many results carry their details (the rest hit the size budget).
    ``generated_at`` defaults to the local time with its offset.
    """
    labels = _LABELS.get(language, _LABELS["zh"])
    total = int(run.get("total") or 0)
    passed = int(run.get("passed") or 0)
    duration = run.get("durationMs")
    meta = [
        (labels["project"], project_name),
        (labels["version"], version_name),
        (labels["name"], f"{run.get('code') or ''} {run.get('name') or ''}".strip()),
        (labels["environment"], run.get("environmentName") or "-"),
        (labels["generated"], generated_at or _local_timestamp()),
        (labels["duration"], f"{duration} ms" if duration is not None else "-"),
    ]
    meta_html = "".join(f"<div><dt>{_e(key)}</dt><dd>{_e(value)}</dd></div>" for key, value in meta)
    cards = [
        ("", labels["total"], str(total)),
        ("passed", labels["passed"], str(passed)),
        ("failed", labels["failed"], str(run.get("failed") or 0)),
        ("error", labels["error"], str(run.get("error") or 0)),
        ("", labels["passRate"], f"{round(passed * 100 / total) if total else 0}%"),
    ]
    cards_html = "".join(
        f"<div class='card {cls}'><b>{_e(value)}</b><span>{_e(label)}</span></div>"
        for cls, label, value in cards
    )
    run_status = str(run.get("status"))
    run_status_text = labels["runStatus"].get(run_status, run_status)
    note = ""
    if run_status != "done" or run.get("errorMessage"):
        message = run.get("errorMessage")
        note = "<p class='note'>" + _e(run_status_text)
        note += _e(f"：{message}" if message else "") + "</p>"

    rows: list[str] = []
    used = 0
    exported = 0
    omitted = False
    for index, result in enumerate(run.get("results") or [], 1):
        if not isinstance(result, dict):
            continue
        markup = _result_markup(index, result, labels, body_chars)
        size = len(markup.encode("utf-8"))
        if used + size > MAX_REPORT_BYTES:
            omitted = True
            break
        rows.append(markup)
        used += size
        exported += 1
    if omitted:
        rows.append(
            f"<tr><td class='detail' colspan='{len(_RESULT_COLUMNS)}'>{_e(labels['omitted'])}</td></tr>"
        )
    head = "".join(f"<th>{_e(labels.get(key) or '#')}</th>" for key in _RESULT_COLUMNS)
    html = (
        "<!doctype html>"
        f'<html lang="{_e(labels["lang"])}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(labels['title'])} · {_e(run.get('code'))}</title>"
        f"<style>{_CSS}</style></head><body><div class='wrap'>"
        f"<h1>{_e(labels['title'])}</h1>"
        f"<dl class='meta'>{meta_html}</dl>"
        f"<div class='cards'>{cards_html}</div>{note}"
        f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(rows)}</tbody></table>"
        "</div></body></html>"
    )
    return html, exported


# ---------- OpenAPI 3 export of API definitions ----------

_OPENAPI_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


def _openapi_schema(type_text: Any) -> dict[str, Any]:
    """Turn the display type stored on a parameter (string / integer / array<string>) into a schema."""
    text = str(type_text or "").strip()
    if not text:
        return {"type": "string"}
    base = text.split("(", 1)[0].strip().lower()
    if base.startswith("array"):
        inner = base[5:].strip("<>") or "string"
        return {"type": "array", "items": _openapi_schema(inner)}
    if base in ("integer", "number", "boolean", "object", "string"):
        schema: dict[str, Any] = {"type": base}
        if base == "string" and "(" in text and ")" in text:
            fmt = text[text.find("(") + 1 : text.rfind(")")].strip()
            if fmt:
                schema["format"] = fmt
        return schema
    return {"type": "string"}


def _json_example(body: str, content_type: str) -> Any:
    text = str(body or "")
    if "json" in content_type.lower():
        try:
            return json.loads(text)
        except ValueError:
            return text
    return text


def build_openapi_export(apis: list[dict[str, Any]]) -> dict[str, Any]:
    """Build an OpenAPI 3.0 document from stored API definitions (re-importable by this plugin)."""
    doc: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "WHartTest API Definitions", "version": "1.0.0"},
        "paths": {},
    }
    paths: dict[str, Any] = doc["paths"]
    for api in apis:
        path = str(api.get("path") or "").strip()
        method = str(api.get("method") or "").strip().lower()
        if not path or method not in _OPENAPI_METHODS:
            continue
        path_item = paths.setdefault(path, {})
        if method in path_item:
            # OpenAPI cannot carry the same method+path twice; keep the first exported definition.
            continue
        operation: dict[str, Any] = {
            "operationId": str(api.get("code") or "").strip() or f"{method}-{path}"[:120],
            "summary": str(api.get("summary") or api.get("name") or "").strip(),
            "description": str(api.get("description") or ""),
            "responses": {"200": {"description": "OK"}},
        }
        module = str(api.get("module") or "").strip()
        if module:
            operation["tags"] = [module]
        parameters: list[dict[str, Any]] = []
        for param in api.get("params") or []:
            if not isinstance(param, dict):
                continue
            name = str(param.get("name") or "").strip()
            location = str(param.get("in") or "query").strip().lower()
            if not name or location not in ("query", "path", "header", "cookie"):
                continue
            entry: dict[str, Any] = {
                "name": name,
                "in": location,
                "required": bool(param.get("required")) or location == "path",
                "description": str(param.get("description") or ""),
                "schema": _openapi_schema(param.get("type")),
            }
            example = param.get("example")
            if example not in (None, ""):
                entry["example"] = example
            parameters.append(entry)
        if parameters:
            operation["parameters"] = parameters
        body = api.get("bodyExample")
        if body is not None and str(body).strip() != "":
            content_type = str(api.get("contentType") or "").strip() or "application/json"
            operation["requestBody"] = {
                "content": {
                    content_type: {"example": _json_example(str(body), content_type)}
                }
            }
        path_item[method] = operation
    return doc
