"""Minimal OOXML (.xlsx) writer shared by the import template and the case export.

Only the standard library is used (`zipfile` + string templates), so the bundled plugin needs no
extra packages. Cells are inline strings; the first row can be the bold header, and text cells can
be wrapped. `imports.py` reads these workbooks back with the same conventions, so the template and
the export stay one format with one header style.
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Sequence
from xml.sax.saxutils import escape as xml_escape

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_CONTENT_TYPES_HEAD = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/xl/workbook.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
)

_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<Relationships xmlns="{PKG_REL_NS}">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/>'
    "</Relationships>"
)

# 0 = normal, 1 = bold (header), 2 = wrapped text (top-aligned).
_STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<styleSheet xmlns="{MAIN_NS}">'
    '<fonts count="2"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="3"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
    '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0" applyAlignment="1">'
    '<alignment wrapText="1" vertical="top"/></xf></cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)


def _attr(value: str) -> str:
    return xml_escape(str(value), {'"': "&quot;"})


def column_name(index: int) -> str:
    """0-based column index -> spreadsheet letters (0 -> A, 26 -> AA)."""
    name = ""
    number = index + 1
    while number:
        number, remainder = divmod(number - 1, 26)
        name = chr(65 + remainder) + name
    return name


def _cell_xml(reference: str, value: str, style: int) -> str:
    style_attr = f' s="{style}"' if style else ""
    return (
        f'<c r="{reference}" t="inlineStr"{style_attr}>'
        f'<is><t xml:space="preserve">{xml_escape(str(value))}</t></is></c>'
    )


def worksheet_xml(
    rows: Sequence[Sequence[str]],
    *,
    widths: Sequence[int],
    header: bool = False,
    wrap: bool = False,
    row_heights: Sequence[int] | None = None,
    data_validations: str = "",
) -> str:
    """One worksheet. `header` bolds row 1; `wrap` wraps every data cell.

    `row_heights` is aligned with `rows`; a falsy entry keeps the default height.
    `data_validations` is a pre-rendered `<dataValidation>` element fragment (already counted by
    the caller); it lands after `sheetData`, which is its schema position in CT_Worksheet.
    """
    cols = "".join(
        f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>'
        for index, width in enumerate(widths, 1)
    )
    body: list[str] = []
    for row_index, row in enumerate(rows, 1):
        height = ""
        if row_heights and row_index - 1 < len(row_heights) and row_heights[row_index - 1]:
            height = f' ht="{int(row_heights[row_index - 1])}" customHeight="1"'
        cells: list[str] = []
        for col_index, value in enumerate(row):
            if value == "":
                continue
            style = 1 if (header and row_index == 1) else (2 if wrap else 0)
            cells.append(_cell_xml(f"{column_name(col_index)}{row_index}", value, style))
        body.append(f'<row r="{row_index}"{height}>' + "".join(cells) + "</row>")
    validations = (
        f'<dataValidations count="1">{data_validations}</dataValidations>'
        if data_validations
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{MAIN_NS}">'
        f"<cols>{cols}</cols>"
        f'<sheetData>{"".join(body)}</sheetData>'
        f"{validations}"
        "</worksheet>"
    )


def workbook_bytes(sheets: Sequence[tuple[str, str]]) -> bytes:
    """Package one or more `(sheet name, worksheet xml)` pairs into an .xlsx file."""
    if not sheets:
        raise ValueError("a workbook needs at least one sheet")
    names = [name for name, _ in sheets]
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}">'
        "<sheets>"
        + "".join(
            f'<sheet name="{_attr(name)}" sheetId="{index}" r:id="rId{index}"/>'
            for index, name in enumerate(names, 1)
        )
        + "</sheets></workbook>"
    )
    sheet_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{index}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for index in range(1, len(sheets) + 1)
    )
    content_types = (
        _CONTENT_TYPES_HEAD
        + sheet_overrides
        + '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{PKG_REL_NS}">'
        + "".join(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{index}.xml"/>'
            for index in range(1, len(sheets) + 1)
        )
        + f'<Relationship Id="rId{len(sheets) + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        "</Relationships>"
    )
    parts = {
        "[Content_Types].xml": content_types,
        "_rels/.rels": _ROOT_RELS,
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": rels,
        "xl/styles.xml": _STYLES,
    }
    for index, (_, sheet) in enumerate(sheets, 1):
        parts[f"xl/worksheets/sheet{index}.xml"] = sheet
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content.encode("utf-8"))
    return buffer.getvalue()
