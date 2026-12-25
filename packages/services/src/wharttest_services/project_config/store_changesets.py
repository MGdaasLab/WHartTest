"""版本变更集表（``core_project_changesets``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法。变更集按 ``(tenant_id, project_id, version_id)`` 至多一行：``put_changeset`` 是 upsert
（同一版本再次计算只换掉基线 / 指纹 / 结果各列，``id`` 保持首次写入的值），最后写入胜；删版本时由
``delete_version`` 同一次 execute() 连带删掉，删项目随 ``purge_project``（都在 ``store`` / ``store_versions``）。
"""

from __future__ import annotations

from typing import Any

from .store_base import (
    CHANGESETS,
    CHANGESETS_TABLE,
    UniqueConflict,
    full_row,
    in_scope,
    unique_conflict,
)


def find_changeset(
    rows: list[dict[str, Any]], tenant_id: str, project_id: str, version_id: str
) -> dict[str, Any] | None:
    for row in rows:
        if in_scope(row, tenant_id, project_id) and row["version_id"] == version_id:
            return row
    return None


def _replaced(full: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """已有一行时的合并结果：整行换掉，只有 ``id`` 保持首次写入的值。"""
    return {**full, "id": current["id"]}


class MemoryChangesetsMixin:
    """变更集表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_changesets(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGESETS, tenant_id, project_id)

    def get_changeset(self, tenant_id: str, project_id: str, version_id: str) -> dict | None:
        with self._lock:
            row = find_changeset(self._rows[CHANGESETS_TABLE], tenant_id, project_id, version_id)
            return dict(row) if row is not None else None

    def put_changeset(self, row: dict) -> dict:
        full = full_row(CHANGESETS, row)
        with self._lock:
            rows = self._rows[CHANGESETS_TABLE]
            current = find_changeset(rows, full["tenant_id"], full["project_id"], full["version_id"])
            if current is not None:
                current.update(_replaced(full, current))
                return dict(current)
            conflict = unique_conflict(CHANGESETS, rows, full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(CHANGESETS.entity, conflict)
            rows.append(dict(full))
        return full


class PgChangesetsMixin:
    """变更集表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_changesets(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGESETS, tenant_id, project_id)

    def get_changeset(self, tenant_id: str, project_id: str, version_id: str) -> dict | None:
        rows = self._read(
            f"SELECT * FROM {CHANGESETS_TABLE} WHERE tenant_id = ? AND project_id = ? AND version_id = ?",
            [tenant_id, project_id, version_id],
            CHANGESETS,
        )
        return rows[0] if rows else None

    def put_changeset(self, row: dict) -> dict:
        full = full_row(CHANGESETS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        assignments = ", ".join(f"{column} = EXCLUDED.{column}" for column in full if column != "id")
        rows = self._write(
            f"INSERT INTO {CHANGESETS_TABLE} ({columns}) VALUES ({values}) "
            f"ON CONFLICT (tenant_id, project_id, version_id) DO UPDATE SET {assignments} RETURNING *",
            list(full.values()),
            CHANGESETS,
        )
        return rows[0]
