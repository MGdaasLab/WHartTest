"""Excel (.xlsx) import for the Test Cases plugin: template, parser and row validation.

Only the standard library is used (`zipfile` + `xml.etree`), so the bundled plugin needs no
extra packages: the template is a minimal OOXML workbook written with inline strings, and the
reader understands the shared-string / inline-string cells Excel and WPS produce. A CSV file is
accepted as well (older plugin versions exported CSV), decoded as UTF-8 with a GB18030 fallback.
The export uses the same workbook writer and the same header style (see `xlsx.py`).

The first worksheet is read. Steps and expected results live in two columns; both carry the same
"1." / "2." line numbers, so the two sides are paired by number when every line is numbered
(the template's convention) and by line position otherwise.
"""

from __future__ import annotations

import base64
import binascii
import csv
import io
import posixpath
import re
import zipfile
from collections.abc import Sequence
from typing import Any
from xml.etree import ElementTree
from xml.sax.saxutils import escape as _xml_sax_escape

from store import (
    MAX_IMPORT_ROWS,
    MAX_MODULE,
    MAX_STEP_TEXT,
    MAX_STEPS,
    MAX_TAG,
    MAX_TAGS,
    MAX_TEXT,
    MAX_TITLE,
    StoreError,
    canonical_module_path,
)
from xlsx import MAIN_NS, PKG_REL_NS, REL_NS, XLSX_MIME, workbook_bytes, worksheet_xml

MAX_IMPORT_BYTES = 2 * 1024 * 1024

# A workbook is a zip: the parts we read are small, the sheet itself is bounded by the import
# limit; anything that inflates past this is not a test-case sheet and is refused.
_MAX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
_MAX_PREVIEW_SAMPLE = 20
_MAX_PREVIEW_ERRORS = 100

TEMPLATE_HEADERS = {
    "zh": ("标题", "模块", "优先级", "前置条件", "步骤", "预期", "标签", "备注"),
    "en": ("Title", "Module", "Priority", "Preconditions", "Steps", "Expected", "Tags", "Remark"),
}

# Header text -> case field. Both languages are accepted for every import, so a template filled
# in one language imports fine on a page showing the other.
_HEADER_FIELDS = {
    "标题": "title",
    "title": "title",
    "模块": "module",
    "module": "module",
    "优先级": "priority",
    "priority": "priority",
    "前置条件": "preconditions",
    "preconditions": "preconditions",
    "步骤": "steps",
    "操作": "steps",
    "steps": "steps",
    "action": "steps",
    "预期": "expected",
    "预期结果": "expected",
    "期望": "expected",
    "expected": "expected",
    "expected result": "expected",
    "标签": "tags",
    "tags": "tags",
    "备注": "remark",
    "remark": "remark",
    "remarks": "remark",
}

_TEMPLATE_NOTES = {
    "zh": (
        "填写说明（本页只是说明，导入时只读取第一个工作表）：",
        "1. 从「用例」工作表的第二行开始，每一行是一条用例。",
        "2. 标题必填；模块、前置条件、标签、备注可选。优先级填 P0 / P1 / P2，留空按 P1。",
        "3. 步骤与预期各占一列：每行一个步骤，用「1. 」「2. 」这样的编号开头；编号相同的步骤与预期一一对应。",
        "4. 每一步都必须有「操作」；只写预期、没有对应操作的行会被判为无效行，并在导入预览里指出。",
        "5. 单次最多导入 500 条用例，文件不超过 2 MB；导入的用例默认为「已通过」。",
        "6. 关联需求不在导入范围内，导入后可在用例详情里补充。",
    ),
    "en": (
        "How to fill this template (only the first worksheet is read):",
        "1. Starting from the second row of the Cases sheet, each row is one test case.",
        "2. Title is required; module, preconditions, tags and remark are optional. Priority is P0 / P1 / P2 and defaults to P1.",
        "3. Steps and Expected are two columns: one step per line, numbered like \"1. \" and \"2. \"; lines with the same number belong together.",
        "4. Every step needs an action; a line with only an expected result is reported as an invalid row in the preview.",
        "5. At most 500 cases per import and 2 MB per file; imported cases start as Approved.",
        "6. Linked requirements are not part of the import; add them to the case afterwards.",
    ),
}

# Appended when the template carries module candidates: the tip points at the dropdown itself.
_TEMPLATE_MODULE_NOTE = {
    "zh": "※ 「模块」列已带下拉，候选是右侧「现有模块」列（本项目已保存过的模块名）；也可以直接输入新模块名。",
    "en": "※ The Module column has a dropdown listing the existing modules of this project (see the Existing modules column on this sheet); typing a brand-new module name works too.",
}

_NUMBER_PREFIX = re.compile(r"^(\d{1,3})\s*[.、．)）:：]\s*(.*)$")
_HEADER_NOISE = re.compile(r"[\s*＊]+")
# The CSV export prefixes a formula-looking cell with an apostrophe; importing that file again
# removes exactly that prefix so a round trip restores the original text.
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def _unneutralize(text: str) -> str:
    return text[1:] if len(text) >= 2 and text[0] == "'" and text[1] in _FORMULA_PREFIXES else text


def _lang(language: str | None) -> str:
    return "en" if str(language or "").strip().lower() == "en" else "zh"


def _xml_attr(text: str) -> str:
    return _xml_sax_escape(str(text), {'"': "&quot;"})


def _norm_header(text: Any) -> str:
    return _HEADER_NOISE.sub("", str(text or "")).strip().lower()


_HEADER_LOOKUP = {_norm_header(key): value for key, value in _HEADER_FIELDS.items()}


def _column_index(reference: str) -> int:
    """Cell reference -> 0-based column index ("A1" -> 0, "AB7" -> 27)."""
    letters = ""
    for char in reference:
        if char.isalpha():
            letters += char.upper()
        else:
            break
    index = 0
    for char in letters:
        index = index * 26 + (ord(char) - 64)
    return max(0, index - 1)


def build_import_template(
    language: str | None = "zh",
    *,
    modules: Sequence[str] = (),
) -> dict[str, Any]:
    """The downloadable template: headers on the first sheet, filling notes on the second.

    `modules` are the scope's existing module names; when present they ride along in a column of
    the notes sheet and the cases sheet's Module column gets a list dropdown over that range
    (typing is still allowed — `showErrorMessage` stays off — so a brand-new module imports fine).
    """
    lang = _lang(language)
    headers = list(TEMPLATE_HEADERS[lang])
    notes_lines = list(_TEMPLATE_NOTES[lang])
    sheet_name = "用例" if lang == "zh" else "Cases"
    notes_name = "填写说明" if lang == "zh" else "Instructions"

    candidates: list[str] = []
    seen: set[str] = set()
    for module in modules:
        text = str(module or "").strip()
        if text and text not in seen:
            seen.add(text)
            candidates.append(text)

    validations = ""
    note_rows = [[note, ""] for note in notes_lines]
    if candidates:
        # Column B of the notes sheet: header + one candidate per row; the dropdown on the cases
        # sheet references exactly that range. `showDropDown` is deliberately not written: in
        # OOXML that attribute means "suppress the in-cell dropdown".
        header = "现有模块" if lang == "zh" else "Existing modules"
        column_b = [header, *candidates]
        notes_lines.append(_TEMPLATE_MODULE_NOTE[lang])
        note_rows = [
            [notes_lines[row] if row < len(notes_lines) else "", column_b[row] if row < len(column_b) else ""]
            for row in range(max(len(notes_lines), len(column_b)))
        ]
        formula = f"'{notes_name}'!$B$2:$B${len(candidates) + 1}"
        validations = (
            '<dataValidation type="list" allowBlank="1" showInputMessage="1" '
            'showErrorMessage="0" sqref="B2:B'
            f"{MAX_IMPORT_ROWS + 1}"
            f'"><formula1>{_xml_attr(formula)}</formula1></dataValidation>'
        )

    content = workbook_bytes(
        [
            (
                sheet_name,
                worksheet_xml(
                    [headers],
                    widths=[28, 20, 10, 32, 42, 42, 18, 28],
                    header=True,
                    data_validations=validations,
                ),
            ),
            (
                notes_name,
                worksheet_xml(
                    note_rows,
                    widths=[110, 30],
                    wrap=True,
                    row_heights=[30] * len(note_rows),
                ),
            ),
        ]
    )
    filename = (
        "测试用例导入模板.xlsx" if lang == "zh" else "test-cases-import-template.xlsx"
    )
    return {
        "filename": filename,
        "mimeType": XLSX_MIME,
        "contentBase64": base64.b64encode(content).decode("ascii"),
    }


def _decode_content(content_base64: Any) -> bytes:
    if not isinstance(content_base64, str) or not content_base64.strip():
        raise StoreError("invalid_input", "缺少要导入的文件内容。")
    compact = re.sub(r"[\s]+", "", content_base64)
    try:
        content = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise StoreError("parse_failed", "文件内容不是有效的 base64。") from exc
    if len(content) > MAX_IMPORT_BYTES:
        raise StoreError(
            "file_too_large",
            f"文件不能超过 {MAX_IMPORT_BYTES // 1024 // 1024} MB。",
        )
    return content


def _read_xml(archive: zipfile.ZipFile, name: str) -> ElementTree.Element:
    # Read through a capped handle: the central directory's declared sizes are not trusted for a
    # decompression bomb, but `ZipExtFile.read(n)` never expands past `n` bytes.
    with archive.open(name) as handle:
        raw = handle.read(_MAX_UNCOMPRESSED_BYTES + 1)
    if len(raw) > _MAX_UNCOMPRESSED_BYTES:
        raise StoreError("parse_failed", "工作簿解压后过大，无法导入。")
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise StoreError("parse_failed", "工作簿含有不支持的外部实体声明。")
    return ElementTree.fromstring(raw)


def _first_sheet_path(archive: zipfile.ZipFile, names: set[str]) -> str:
    fallback = "xl/worksheets/sheet1.xml"
    if "xl/workbook.xml" not in names:
        if fallback in names:
            return fallback
        raise StoreError("parse_failed", "工作簿里没有工作表。")
    workbook = _read_xml(archive, "xl/workbook.xml")
    sheet = workbook.find(f"{{{MAIN_NS}}}sheets/{{{MAIN_NS}}}sheet")
    relation_id = sheet.get(f"{{{REL_NS}}}id") if sheet is not None else None
    if relation_id and "xl/_rels/workbook.xml.rels" in names:
        rels = _read_xml(archive, "xl/_rels/workbook.xml.rels")
        for relation in rels.findall(f"{{{PKG_REL_NS}}}Relationship"):
            if relation.get("Id") != relation_id:
                continue
            target = str(relation.get("Target") or "")
            path = (
                target.lstrip("/")
                if target.startswith("/")
                else posixpath.normpath(posixpath.join("xl", target))
            )
            if path in names and not path.startswith(".."):
                return path
    if fallback in names:
        return fallback
    raise StoreError("parse_failed", "工作簿里没有工作表。")


def _shared_strings(archive: zipfile.ZipFile, names: set[str]) -> list[str]:
    if "xl/sharedStrings.xml" not in names:
        return []
    root = _read_xml(archive, "xl/sharedStrings.xml")
    return [
        "".join(node.text or "" for node in item.iter(f"{{{MAIN_NS}}}t"))
        for item in root.findall(f"{{{MAIN_NS}}}si")
    ]


def _cell_text(cell: ElementTree.Element, shared: list[str]) -> str:
    cell_type = cell.get("t") or ""
    if cell_type == "inlineStr":
        return "".join(node.text or "" for node in cell.iter(f"{{{MAIN_NS}}}t"))
    value = cell.find(f"{{{MAIN_NS}}}v")
    raw = value.text if value is not None and value.text is not None else ""
    if cell_type == "s":
        try:
            index = int(raw)
        except ValueError:
            return ""
        return shared[index] if 0 <= index < len(shared) else ""
    if cell_type == "b":
        return "TRUE" if raw.strip() == "1" else "FALSE"
    if cell_type == "e":
        return ""
    return raw


def _read_xlsx(content: bytes) -> list[tuple[int, list[str]]]:
    if not content.startswith(b"PK"):
        raise StoreError("parse_failed", "文件不是有效的 Excel 工作簿。")
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise StoreError("parse_failed", "文件不是有效的 Excel 工作簿。") from exc
    with archive:
        names = set(archive.namelist())
        total_size = sum(info.file_size for info in archive.infolist())
        if total_size > _MAX_UNCOMPRESSED_BYTES:
            raise StoreError("parse_failed", "工作簿解压后过大，无法导入。")
        sheet_path = _first_sheet_path(archive, names)
        shared = _shared_strings(archive, names)
        root = _read_xml(archive, sheet_path)
        sheet_data = root.find(f"{{{MAIN_NS}}}sheetData")
        if sheet_data is None:
            return []
        rows: list[tuple[int, list[str]]] = []
        for position, row in enumerate(sheet_data.findall(f"{{{MAIN_NS}}}row"), 1):
            raw_number = row.get("r")
            try:
                row_number = int(raw_number) if raw_number else position
            except ValueError:
                row_number = position
            cells: dict[int, str] = {}
            column = -1
            for cell in row.findall(f"{{{MAIN_NS}}}c"):
                reference = cell.get("r")
                column = _column_index(reference) if reference else column + 1
                text = _cell_text(cell, shared)
                if text != "":
                    cells[column] = text
            width = max(cells) + 1 if cells else 0
            rows.append((row_number, [cells.get(index, "") for index in range(width)]))
        return rows


def _read_csv(content: bytes) -> list[tuple[int, list[str]]]:
    text: str | None = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise StoreError("parse_failed", "文件编码无法识别，请另存为 UTF-8 后重试。")
    rows: list[tuple[int, list[str]]] = []
    for index, row in enumerate(csv.reader(io.StringIO(text)), 1):
        rows.append((index, [str(cell) for cell in row]))
    return rows


def _numbered_entries(text: str) -> list[tuple[int | None, str]]:
    entries: list[tuple[int | None, str]] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _NUMBER_PREFIX.match(line)
        if match:
            value = match.group(2).strip()
            if value:
                entries.append((int(match.group(1)), value))
        else:
            entries.append((None, line))
    return entries


def _pair_steps(
    actions: list[tuple[int | None, str]], expected: list[tuple[int | None, str]]
) -> tuple[list[tuple[str, str]] | None, list[tuple[str, str]]]:
    """Pair actions with expected results; returns (pairs, errors as (code, detail))."""
    if not actions:
        return [], [("step_action_missing", "1")] if expected else []
    if not expected:
        return [(text, "") for _, text in actions], []
    if all(number is not None for number, _ in actions) and all(
        number is not None for number, _ in expected
    ):
        by_number: dict[int, str] = {}
        for number, text in actions:
            if number in by_number:
                return None, [("step_no_duplicate", str(number))]
            by_number[number] = text
        expected_by_number: dict[int, str] = {}
        for number, text in expected:
            expected_by_number[number] = text
        missing = sorted(set(expected_by_number) - set(by_number))
        if missing:
            return None, [("step_action_missing", str(missing[0]))]
        return [
            (by_number[number], expected_by_number.get(number, ""))
            for number in sorted(by_number)
        ], []
    pairs: list[tuple[str, str]] = []
    count = max(len(actions), len(expected))
    for index in range(count):
        action = actions[index][1] if index < len(actions) else ""
        result = expected[index][1] if index < len(expected) else ""
        if not action:
            return None, [("step_action_missing", str(index + 1))]
        pairs.append((action, result))
    return pairs, []


def _clean_tags(raw: str) -> tuple[list[str], list[tuple[str, str]]]:
    tags: list[str] = []
    errors: list[tuple[str, str]] = []
    for part in re.split(r"[,，\n]", str(raw or "")):
        tag = part.strip()
        if not tag or tag in tags:
            continue
        if len(tag) > MAX_TAG:
            errors.append(("tag_too_long", tag[:32]))
            continue
        tags.append(tag)
    if len(tags) > MAX_TAGS:
        errors.append(("too_many_tags", str(MAX_TAGS)))
        tags = tags[:MAX_TAGS]
    return tags, errors


def _validate_row(values: dict[str, str], row_number: int) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []

    def fail(code: str, detail: str = "") -> None:
        errors.append({"row": row_number, "code": code, "detail": detail})

    title = str(values.get("title") or "").strip()
    if not title:
        fail("title_required")
    elif len(title) > MAX_TITLE:
        fail("title_too_long", str(MAX_TITLE))
    module = canonical_module_path(values.get("module"))
    if len(module) > MAX_MODULE:
        fail("module_too_long", str(MAX_MODULE))
    raw_priority = str(values.get("priority") or "").strip()
    priority = raw_priority.upper() if raw_priority else "P1"
    if priority not in ("P0", "P1", "P2"):
        fail("priority_invalid")
    preconditions = str(values.get("preconditions") or "").strip()
    if len(preconditions) > MAX_TEXT:
        fail("preconditions_too_long", str(MAX_TEXT))
    remark = str(values.get("remark") or "").strip()
    if len(remark) > MAX_TEXT:
        fail("remark_too_long", str(MAX_TEXT))
    tags, tag_errors = _clean_tags(values.get("tags") or "")
    for code, detail in tag_errors:
        fail(code, detail)

    actions = _numbered_entries(values.get("steps") or "")
    expected = _numbered_entries(values.get("expected") or "")
    if len(actions) > MAX_STEPS:
        fail("too_many_steps", str(MAX_STEPS))
    pairs, step_errors = _pair_steps(actions, expected)
    for code, detail in step_errors:
        fail(code, detail)
    steps: list[dict[str, str]] = []
    if pairs is not None:
        if len(pairs) > MAX_STEPS:
            fail("too_many_steps", str(MAX_STEPS))
        for index, (action, result) in enumerate(pairs[:MAX_STEPS], 1):
            if len(action) > MAX_STEP_TEXT:
                fail("step_too_long", str(index))
            if len(result) > MAX_STEP_TEXT:
                fail("step_too_long", str(index))
            steps.append({"action": action, "expected": result})

    if errors:
        return None, errors
    return (
        {
            "row": row_number,
            "title": title,
            "module": module,
            "priority": priority,
            "preconditions": preconditions,
            "steps": steps,
            "tags": tags,
            "remark": remark,
        },
        [],
    )


def _parse_grid(grid: list[tuple[int, list[str]]], language: str) -> dict[str, Any]:
    header_index = -1
    columns: dict[int, str] = {}
    for index, (_row_number, cells) in enumerate(grid[:20]):
        mapping: dict[int, str] = {}
        seen: set[str] = set()
        for column, text in enumerate(cells):
            field = _HEADER_LOOKUP.get(_norm_header(text))
            if field and field not in seen:
                mapping[column] = field
                seen.add(field)
        if "title" in seen:
            header_index = index
            columns = mapping
            break
    if header_index < 0:
        raise StoreError("template_invalid", "模板不匹配：没有找到「标题」列。")

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    total = 0
    for row_number, cells in grid[header_index + 1 :]:
        values = {
            field: _unneutralize(cells[column].strip()) if column < len(cells) else ""
            for column, field in columns.items()
        }
        if not any(values.values()):
            continue
        total += 1
        if total > MAX_IMPORT_ROWS:
            raise StoreError("too_many_rows", f"单次最多导入 {MAX_IMPORT_ROWS} 条用例。")
        row, row_errors = _validate_row(values, row_number)
        if row_errors:
            errors.extend(row_errors)
        elif row is not None:
            rows.append(row)
    return {
        "total": total,
        "rows": rows,
        "errors": errors,
        "invalid": total - len(rows),
    }


def parse_import_file(
    *, filename: Any, content_base64: Any, language: str | None = "zh"
) -> dict[str, Any]:
    """Parse one uploaded workbook into validated rows plus row-level errors."""
    lang = _lang(language)
    name = str(filename or "").strip()
    suffix = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    content = _decode_content(content_base64)
    if suffix == "xlsx":
        grid = _read_xlsx(content)
    elif suffix == "csv":
        grid = _read_csv(content)
    else:
        raise StoreError("unsupported_file", "只支持 .xlsx / .csv 文件。")
    return _parse_grid(grid, lang)


def preview_of(parsed: dict[str, Any]) -> dict[str, Any]:
    """A bounded preview: counts, the first few valid rows and the first errors only."""
    sample = [
        {
            "row": row["row"],
            "title": row["title"],
            "module": row["module"],
            "priority": row["priority"],
            "stepsCount": len(row["steps"]),
        }
        for row in parsed["rows"][:_MAX_PREVIEW_SAMPLE]
    ]
    errors = parsed["errors"]
    return {
        "total": parsed["total"],
        "valid": len(parsed["rows"]),
        "invalid": parsed["invalid"],
        "sample": sample,
        "errors": errors[:_MAX_PREVIEW_ERRORS],
        "errorsTruncated": len(errors) > _MAX_PREVIEW_ERRORS,
    }
