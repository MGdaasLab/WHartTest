"""Exports of the Test Cases plugin: the case workbook (.xlsx).

The export is written with the same workbook builder and the same bold header row as the import
template (`imports.py`), so the two files look alike and an exported workbook can be imported
back. The template only carries the editable columns; the export adds the system-generated ones
(code, status, linked requirements, author, updated at) after the editable ones. The import
reader ignores those extra columns.

Steps and expected results are two columns, each line numbered "1." / "2." like the template,
so a round trip keeps the pairing.
"""

from __future__ import annotations

import base64
import re
from datetime import UTC, datetime
from typing import Any

from xlsx import XLSX_MIME, workbook_bytes, worksheet_xml

# Raw bytes allowed for one exported file. It travels base64-encoded inside a single T1 stdout
# frame; the worker caps one response at 900 KB, so 640 KB raw (about 874 KB of base64) leaves
# room for the JSON envelope.
MAX_EXPORT_BYTES = 640 * 1024

# Same names as the template for every editable column, in the same relative order; the five
# system-generated columns are appended after them.
HEADERS = {
    "zh": (
        "编号",
        "标题",
        "模块",
        "优先级",
        "状态",
        "关联需求",
        "前置条件",
        "步骤",
        "预期",
        "标签",
        "备注",
        "创建人",
        "更新时间",
    ),
    "en": (
        "Code",
        "Title",
        "Module",
        "Priority",
        "Status",
        "Requirements",
        "Preconditions",
        "Steps",
        "Expected",
        "Tags",
        "Remark",
        "Author",
        "Updated at",
    ),
}
# Shared columns keep the template's widths; the system columns get compact ones.
WIDTHS = (14, 28, 20, 10, 10, 20, 32, 42, 42, 18, 28, 14, 20)
# Columns whose text may wrap over several lines: requirements, preconditions, steps,
# expected, tags, remark.
_WRAPPED_COLUMNS = (5, 6, 7, 8, 9, 10)
STATUS_LABELS = {
    "zh": {"pending": "待评审", "approved": "已通过", "rejected": "已驳回"},
    "en": {"pending": "Pending", "approved": "Approved", "rejected": "Rejected"},
}

# Filename hazards: path separators / reserved characters, ASCII + C1 controls, and the Unicode
# format characters (zero-width, bidi overrides, BOM) the host's download validator refuses.
_UNSAFE_FILENAME_RE = re.compile(
    r'[\\/:*?"<>|\x00-\x1f\x7f-\x9f​-‏‪-‮⁠-⁩⁪-⁯﻿]'
)


def _lang(language: str | None) -> str:
    return "en" if str(language or "").strip().lower() == "en" else "zh"


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _local_time(value: Any, *, with_zone: bool = False) -> str:
    """Render an ISO UTC timestamp from the store in the viewer's local time."""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        local = parsed.astimezone()
    except ValueError:
        return text
    if with_zone:
        return local.strftime("%Y-%m-%d %H:%M:%S (%z)")
    return local.strftime("%Y-%m-%d %H:%M:%S")


def _name_part(text: Any, limit: int = 40) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", str(text or "")).strip(" ._")
    return cleaned[:limit].strip(" ._")


def _file_result(content: bytes, *, filename: str, **extra: Any) -> dict[str, Any]:
    return {
        "filename": filename,
        "mimeType": XLSX_MIME,
        "contentBase64": base64.b64encode(content).decode("ascii"),
        **extra,
    }


def _step_lines(steps: list[dict[str, Any]], key: str) -> str:
    """One step column as numbered lines: "1. ..." on its own line, aligned by the step number.

    Steps and expected values live in two columns of the same row; both carry the same numbers,
    so step 1 lines up with expected 1 even when one side is empty for a step.
    """
    lines: list[str] = []
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict):
            continue
        value = str(step.get(key) or "").strip()
        if not value:
            continue
        no = step.get("no")
        number = no if isinstance(no, int) and not isinstance(no, bool) and no >= 1 else index
        lines.append(f"{number}. {value}")
    return "\n".join(lines)


def _ref_label(ref: Any) -> str:
    """A linked-requirement reference as it prints in exports: the code, or the id when empty."""
    if not isinstance(ref, dict):
        return ""
    return str(ref.get("code") or ref.get("id") or "")


def _tags_text(tags: Any) -> str:
    if not isinstance(tags, list):
        return ""
    return ", ".join(str(tag).strip() for tag in tags if str(tag).strip())


def _record(row: dict[str, Any], status_labels: dict[str, str]) -> list[str]:
    requirements = "\n".join(
        label for label in (_ref_label(r) for r in row.get("requirements") or []) if label
    )
    return [
        str(row.get("code") or ""),
        str(row.get("title") or ""),
        str(row.get("module") or ""),
        str(row.get("priority") or ""),
        status_labels.get(str(row.get("status") or ""), str(row.get("status") or "")),
        requirements,
        str(row.get("preconditions") or ""),
        _step_lines(row.get("steps") or [], "action"),
        _step_lines(row.get("steps") or [], "expected"),
        _tags_text(row.get("tags")),
        str(row.get("remark") or ""),
        str(row.get("createdBy") or ""),
        _local_time(row.get("updatedAt")),
    ]


def _row_height(record: list[str]) -> int:
    """Height for a wrapped row: one line per newline, capped so a long case cannot fill a page."""
    lines = max(
        (len(record[index].splitlines()) for index in _WRAPPED_COLUMNS),
        default=1,
    )
    return min(max(lines, 1), 20) * 15 if lines > 1 else 0


def _workbook(records: list[list[str]], lang: str) -> bytes:
    sheet = [list(HEADERS[lang]), *records]
    heights = [0, *(_row_height(record) for record in records)]
    return workbook_bytes(
        [
            (
                "用例" if lang == "zh" else "Cases",
                worksheet_xml(sheet, widths=WIDTHS, header=True, wrap=True, row_heights=heights),
            )
        ]
    )


def build_cases_xlsx(
    rows: list[dict[str, Any]], *, language: str = "zh", version_name: str = ""
) -> dict[str, Any]:
    """Workbook of case rows, cut at MAX_EXPORT_BYTES so one T1 frame still carries it."""
    lang = _lang(language)
    status_labels = STATUS_LABELS[lang]
    records = [_record(row, status_labels) for row in rows]

    # The compressed size grows with the row count but not linearly; binary-search the largest
    # prefix that fits instead of guessing from the uncompressed XML.
    exported = len(records)
    content = _workbook(records, lang)
    if len(content) > MAX_EXPORT_BYTES and records:
        low, high = 0, len(records)
        while low < high:
            middle = (low + high + 1) // 2
            candidate = _workbook(records[:middle], lang)
            if len(candidate) <= MAX_EXPORT_BYTES:
                low = middle
                content = candidate
            else:
                high = middle - 1
        exported = low
        content = _workbook(records[:exported], lang)

    filename = (
        ("测试用例" if lang == "zh" else "test-cases")
        + (f"_{_name_part(version_name)}" if _name_part(version_name) else "")
        + f"_{_stamp()}.xlsx"
    )
    return _file_result(
        content,
        filename=filename,
        exported=exported,
        total=len(rows),
        truncated=exported < len(rows),
    )
