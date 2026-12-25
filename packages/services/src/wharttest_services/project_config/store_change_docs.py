"""版本差异说明的两张表（周段摘要 ``core_project_change_digests``、文档 ``core_project_change_docs``）的读写：
内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

- 周段摘要按 ``(tenant_id, project_id, cache_key)`` 至多一行：``put_change_digest`` 是 upsert（同一个键再算只换掉内容各列，
  ``id`` 保持首次写入的值）；``get_change_digests`` 按一批键一次取回，表里没有的键不出现在结果里。它按内容寻址、
  不挂在任何版本上，只在删项目时随 ``purge_project`` 清（在 ``store``）。
- 文档按 ``(tenant_id, project_id, base_version_id, version_id, lang)`` 至多一行：``put_change_doc`` 同样是
  upsert；删版本时由 ``delete_version`` 同一次 execute() 连带删掉（作为起始版本或目标版本的行都算，在 ``store_versions``）。
"""

from __future__ import annotations

from typing import Any

from .store_base import (
    CHANGE_DIGESTS,
    CHANGE_DIGESTS_TABLE,
    CHANGE_DOCS,
    CHANGE_DOCS_TABLE,
    UniqueConflict,
    full_row,
    in_scope,
    unique_conflict,
)


def find_digest(
    rows: list[dict[str, Any]], tenant_id: str, project_id: str, cache_key: str
) -> dict[str, Any] | None:
    for row in rows:
        if in_scope(row, tenant_id, project_id) and row["cache_key"] == cache_key:
            return row
    return None


def find_doc(
    rows: list[dict[str, Any]],
    tenant_id: str,
    project_id: str,
    base_version_id: str,
    version_id: str,
    lang: str,
) -> dict[str, Any] | None:
    for row in rows:
        if not in_scope(row, tenant_id, project_id):
            continue
        if (row["base_version_id"], row["version_id"], row["lang"]) == (
            base_version_id,
            version_id,
            lang,
        ):
            return row
    return None


def _replaced(full: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """已有一行时的合并结果：整行换掉，只有 ``id`` 保持首次写入的值。"""
    return {**full, "id": current["id"]}


class MemoryChangeDocsMixin:
    """两张表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_change_digests(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGE_DIGESTS, tenant_id, project_id)

    def get_change_digests(
        self, tenant_id: str, project_id: str, cache_keys: list[str]
    ) -> list[dict]:
        wanted = set(cache_keys)
        if not wanted:
            return []
        with self._lock:
            return [
                dict(row)
                for row in self._rows[CHANGE_DIGESTS_TABLE]
                if in_scope(row, tenant_id, project_id) and row["cache_key"] in wanted
            ]

    def put_change_digest(self, row: dict) -> dict:
        full = full_row(CHANGE_DIGESTS, row)
        with self._lock:
            rows = self._rows[CHANGE_DIGESTS_TABLE]
            current = find_digest(rows, full["tenant_id"], full["project_id"], full["cache_key"])
            if current is not None:
                current.update(_replaced(full, current))
                return dict(current)
            conflict = unique_conflict(CHANGE_DIGESTS, rows, full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(CHANGE_DIGESTS.entity, conflict)
            rows.append(dict(full))
        return full

    def list_change_docs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGE_DOCS, tenant_id, project_id)

    def get_change_doc(
        self, tenant_id: str, project_id: str, base_version_id: str, version_id: str, lang: str
    ) -> dict | None:
        with self._lock:
            row = find_doc(
                self._rows[CHANGE_DOCS_TABLE],
                tenant_id,
                project_id,
                base_version_id,
                version_id,
                lang,
            )
            return dict(row) if row is not None else None

    def put_change_doc(self, row: dict) -> dict:
        full = full_row(CHANGE_DOCS, row)
        with self._lock:
            rows = self._rows[CHANGE_DOCS_TABLE]
            current = find_doc(
                rows,
                full["tenant_id"],
                full["project_id"],
                full["base_version_id"],
                full["version_id"],
                full["lang"],
            )
            if current is not None:
                current.update(_replaced(full, current))
                return dict(current)
            conflict = unique_conflict(CHANGE_DOCS, rows, full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(CHANGE_DOCS.entity, conflict)
            rows.append(dict(full))
        return full


class PgChangeDocsMixin:
    """两张表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_change_digests(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGE_DIGESTS, tenant_id, project_id)

    def get_change_digests(
        self, tenant_id: str, project_id: str, cache_keys: list[str]
    ) -> list[dict]:
        if not cache_keys:
            return []
        marks = ", ".join("?" for _ in cache_keys)
        return self._read(
            f"SELECT * FROM {CHANGE_DIGESTS_TABLE} "
            f"WHERE tenant_id = ? AND project_id = ? AND cache_key IN ({marks})",
            [tenant_id, project_id, *cache_keys],
            CHANGE_DIGESTS,
        )

    def put_change_digest(self, row: dict) -> dict:
        full = full_row(CHANGE_DIGESTS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        updates = [f"{column} = EXCLUDED.{column}" for column in full if column != "id"]
        rows = self._write(
            f"INSERT INTO {CHANGE_DIGESTS_TABLE} ({columns}) VALUES ({values}) "
            "ON CONFLICT (tenant_id, project_id, cache_key) "
            f"DO UPDATE SET {', '.join(updates)} RETURNING *",
            list(full.values()),
            CHANGE_DIGESTS,
        )
        return rows[0]

    def list_change_docs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGE_DOCS, tenant_id, project_id)

    def get_change_doc(
        self, tenant_id: str, project_id: str, base_version_id: str, version_id: str, lang: str
    ) -> dict | None:
        rows = self._read(
            f"SELECT * FROM {CHANGE_DOCS_TABLE} WHERE tenant_id = ? AND project_id = ? "
            "AND base_version_id = ? AND version_id = ? AND lang = ?",
            [tenant_id, project_id, base_version_id, version_id, lang],
            CHANGE_DOCS,
        )
        return rows[0] if rows else None

    def put_change_doc(self, row: dict) -> dict:
        full = full_row(CHANGE_DOCS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        updates = [f"{column} = EXCLUDED.{column}" for column in full if column != "id"]
        rows = self._write(
            f"INSERT INTO {CHANGE_DOCS_TABLE} ({columns}) VALUES ({values}) "
            "ON CONFLICT (tenant_id, project_id, base_version_id, version_id, lang) "
            f"DO UPDATE SET {', '.join(updates)} RETURNING *",
            list(full.values()),
            CHANGE_DOCS,
        )
        return rows[0]
