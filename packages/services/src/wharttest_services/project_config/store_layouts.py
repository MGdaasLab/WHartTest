"""项目概览布局表（``core_project_overview_layouts``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法。布局按 ``(tenant_id, project_id, user_id)`` 至多一行：``put_layout`` 是 upsert
（同一用户同一项目再次保存只换掉 ``layout_json`` 与 ``updated_at``，``id`` / ``created_*`` 保持首次写入的值），
最后写入胜；跨表的 ``purge_project`` / ``restore_project`` 在 ``store`` 里。
"""

from __future__ import annotations

from typing import Any

from .store_base import LAYOUTS, LAYOUTS_TABLE, UniqueConflict, full_row, in_scope, unique_conflict


def find_layout(
    rows: list[dict[str, Any]], tenant_id: str, project_id: str, user_id: str
) -> dict[str, Any] | None:
    for row in rows:
        if in_scope(row, tenant_id, project_id) and row["user_id"] == user_id:
            return row
    return None


def _upserted(full: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """已有一行时的合并结果：只有布局与更新时间跟着本次保存变。"""
    return {**current, "layout_json": full["layout_json"], "updated_at": full["updated_at"]}


class MemoryLayoutsMixin:
    """布局表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_layouts(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(LAYOUTS, tenant_id, project_id)

    def get_layout(self, tenant_id: str, project_id: str, user_id: str) -> dict | None:
        with self._lock:
            row = find_layout(self._rows[LAYOUTS_TABLE], tenant_id, project_id, user_id)
            return dict(row) if row is not None else None

    def put_layout(self, row: dict) -> dict:
        full = full_row(LAYOUTS, row)
        with self._lock:
            rows = self._rows[LAYOUTS_TABLE]
            current = find_layout(rows, full["tenant_id"], full["project_id"], full["user_id"])
            if current is not None:
                current.update(_upserted(full, current))
                return dict(current)
            conflict = unique_conflict(LAYOUTS, rows, full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(LAYOUTS.entity, conflict)
            rows.append(dict(full))
        return full


class PgLayoutsMixin:
    """布局表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_layouts(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(LAYOUTS, tenant_id, project_id)

    def get_layout(self, tenant_id: str, project_id: str, user_id: str) -> dict | None:
        rows = self._read(
            f"SELECT * FROM {LAYOUTS_TABLE} WHERE tenant_id = ? AND project_id = ? AND user_id = ?",
            [tenant_id, project_id, user_id],
            LAYOUTS,
        )
        return rows[0] if rows else None

    def put_layout(self, row: dict) -> dict:
        full = full_row(LAYOUTS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        rows = self._write(
            f"INSERT INTO {LAYOUTS_TABLE} ({columns}) VALUES ({values}) "
            "ON CONFLICT (tenant_id, project_id, user_id) DO UPDATE "
            "SET layout_json = EXCLUDED.layout_json, updated_at = EXCLUDED.updated_at RETURNING *",
            list(full.values()),
            LAYOUTS,
        )
        return rows[0]
