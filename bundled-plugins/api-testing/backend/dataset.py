"""Scenario CSV dataset parsing and validation.

A scenario case may carry one CSV dataset saved with it (``scenarios.dataset_json``). The first
non-empty row is the header: each column name becomes a ``{{variable}}`` injected into the
scenario's shared variable context. Every following non-empty row is one iteration — the whole
scenario runs once per row, in order, with an independent context (extracts from step to step
stay inside that row). Parsing happens once at upload (``scenarios/parse-dataset``) and the
parsed rows are stored; the store re-validates whatever rows are submitted on save.
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

from executor import clean_filename, is_valid_variable_name

MAX_DATASET_FILE_BYTES = 1024 * 1024
MAX_DATASET_ROWS = 500
MAX_DATASET_COLUMNS = 50
MAX_DATASET_CELL_CHARS = 4096
MAX_DATASET_JSON_CHARS = 256 * 1024

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class DatasetError(Exception):
    """Invalid CSV file or dataset shape; ``message`` is user-facing (Chinese)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = str(message)


def _dataset_filename(raw: Any) -> str:
    name = clean_filename(_CONTROL_RE.sub("", str(raw or "")))
    return name or "dataset.csv"


def _normalize_columns(raw: list[Any]) -> list[str]:
    if not raw:
        raise DatasetError("CSV 至少需要一行表头（列名）。")
    if len(raw) > MAX_DATASET_COLUMNS:
        raise DatasetError(f"CSV 最多 {MAX_DATASET_COLUMNS} 列。")
    columns: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        name = str(item or "").strip()
        if not name:
            raise DatasetError(f"CSV 第 {index} 列表头为空。")
        if not is_valid_variable_name(name):
            raise DatasetError(
                f"CSV 第 {index} 列表头「{name[:40]}」不是合法变量名："
                "需以字母或下划线开头，只含字母、数字、_ . -，最长 64 字符。"
            )
        if name in seen:
            raise DatasetError(f"CSV 表头「{name[:40]}」重复。")
        seen.add(name)
        columns.append(name)
    return columns


def _normalize_rows(columns: list[str], raw: list[Any]) -> list[list[str]]:
    if not raw:
        raise DatasetError("CSV 至少需要一行数据（第一行为表头）。")
    if len(raw) > MAX_DATASET_ROWS:
        raise DatasetError(f"CSV 最多 {MAX_DATASET_ROWS} 行数据。")
    width = len(columns)
    rows: list[list[str]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, (list, tuple)):
            raise DatasetError(f"CSV 第 {index} 行数据必须是数组。")
        values = ["" if value is None else str(value) for value in item]
        if len(values) > width:
            if any(value.strip() for value in values[width:]):
                raise DatasetError(
                    f"CSV 第 {index} 行列数（{len(values)}）超过表头列数（{width}）。"
                )
            values = values[:width]
        elif len(values) < width:
            values.extend([""] * (width - len(values)))
        for col_index, value in enumerate(values):
            if len(value) > MAX_DATASET_CELL_CHARS:
                raise DatasetError(
                    f"CSV 第 {index} 行第 {col_index + 1} 列单元格超过 {MAX_DATASET_CELL_CHARS} 字符。"
                )
        rows.append(values)
    return rows


def _checked(dataset: dict[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(dataset, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) > MAX_DATASET_JSON_CHARS:
        raise DatasetError("CSV 数据集过大（解析后上限 256 KB），请精简数据行。")
    return dataset


def normalize_dataset(raw: Any) -> dict[str, Any] | None:
    """Validate a dataset object submitted by the client (already parsed rows)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise DatasetError("场景数据集必须是对象。")
    columns_raw = raw.get("columns")
    rows_raw = raw.get("rows")
    if not isinstance(columns_raw, list) or not isinstance(rows_raw, list):
        raise DatasetError("场景数据集缺少 columns 或 rows。")
    columns = _normalize_columns(columns_raw)
    rows = _normalize_rows(columns, rows_raw)
    return _checked(
        {
            "filename": _dataset_filename(raw.get("filename")),
            "columns": columns,
            "rows": rows,
        }
    )


def _decode_csv(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        # Excel on Chinese Windows often saves CSV as GBK/GB18030; accept it when UTF-8 fails.
        return raw.decode("gb18030")
    except UnicodeDecodeError as exc:
        raise DatasetError("CSV 文件编码无法识别，请另存为 UTF-8 后重试。") from exc


def parse_csv_bytes(filename: str, raw: bytes) -> dict[str, Any]:
    """Parse an uploaded CSV file into ``{filename, columns, rows}``.

    The first non-empty row is the header, blank rows are skipped, short rows are padded with
    empty strings and extra non-empty cells are rejected with the row number.
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise DatasetError("CSV 文件内容不合法。")
    if len(raw) > MAX_DATASET_FILE_BYTES:
        raise DatasetError("CSV 文件不能超过 1 MB。")
    if b"\x00" in raw:
        raise DatasetError("CSV 文件不是文本内容（包含空字节），请使用 CSV / 文本文件。")
    text = _decode_csv(bytes(raw))
    reader = csv.reader(io.StringIO(text, newline=""))
    header: list[str] | None = None
    data_rows: list[list[str]] = []
    try:
        for raw_row in reader:
            if not raw_row or not any(str(cell).strip() for cell in raw_row):
                continue
            if header is None:
                header = [str(cell).strip() for cell in raw_row]
                continue
            if len(data_rows) >= MAX_DATASET_ROWS:
                raise DatasetError(f"CSV 最多 {MAX_DATASET_ROWS} 行数据。")
            data_rows.append([str(cell) for cell in raw_row])
    except csv.Error as exc:
        raise DatasetError(f"CSV 格式解析失败：{exc}") from exc
    if header is None:
        raise DatasetError("CSV 文件为空：第一行应为表头（列名）。")
    columns = _normalize_columns(header)
    rows = _normalize_rows(columns, data_rows)
    return _checked({"filename": _dataset_filename(filename), "columns": columns, "rows": rows})
