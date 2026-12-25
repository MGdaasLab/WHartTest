"""版本对比详情的记录表（``core_project_changeset_pairs``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法。记录按 ``(tenant_id, project_id, base_version_id, version_id)`` 至多一行：``put_changeset_pair`` 是
upsert（同一对版本再次计算只换掉指纹 / 结果各列，``id`` 保持首次写入的值），最后写入胜；删版本时由 ``delete_version``
同一次 execute() 连带删掉（作为起始版本或目标版本的行都算），删项目随 ``purge_project``（都在 ``store`` / ``store_versions``）。
"""

from __future__ import annotations

from typing import Any

from .store_base import (
    CHANGESET_PAIRS,
    CHANGESET_PAIRS_TABLE,
    UniqueConflict,
    full_row,
    in_scope,
    unique_conflict,
)


def find_changeset_pair(
    rows: list[dict[str, Any]],
    tenant_id: str,
    project_id: str,
    base_version_id: str,
    version_id: str,
) -> dict[str, Any] | None:
    for row in rows:
        if not in_scope(row, tenant_id, project_id):
            continue
        if row["base_version_id"] == base_version_id and row["version_id"] == version_id:
            return row
    return None


def _replaced(full: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """已有一行时的合并结果：整行换掉，只有 ``id`` 保持首次写入的值。"""
    return {**full, "id": current["id"]}


class MemoryChangesetPairsMixin:
    """对比详情记录表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_changeset_pairs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGESET_PAIRS, tenant_id, project_id)

    def get_changeset_pair(
        self, tenant_id: str, project_id: str, base_version_id: str, version_id: str
    ) -> dict | None:
        with self._lock:
            row = find_changeset_pair(
                self._rows[CHANGESET_PAIRS_TABLE],
                tenant_id,
                project_id,
                base_version_id,
                version_id,
            )
            return dict(row) if row is not None else None

    def put_changeset_pair(self, row: dict) -> dict:
        full = full_row(CHANGESET_PAIRS, row)
        with self._lock:
            rows = self._rows[CHANGESET_PAIRS_TABLE]
            current = find_changeset_pair(
                rows,
                full["tenant_id"],
                full["project_id"],
                full["base_version_id"],
                full["version_id"],
            )
            if current is not None:
                current.update(_replaced(full, current))
                return dict(current)
            conflict = unique_conflict(CHANGESET_PAIRS, rows, full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(CHANGESET_PAIRS.entity, conflict)
            rows.append(dict(full))
        return full


class PgChangesetPairsMixin:
    """对比详情记录表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_changeset_pairs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CHANGESET_PAIRS, tenant_id, project_id)

    def get_changeset_pair(
        self, tenant_id: str, project_id: str, base_version_id: str, version_id: str
    ) -> dict | None:
        rows = self._read(
            f"SELECT * FROM {CHANGESET_PAIRS_TABLE} "
            "WHERE tenant_id = ? AND project_id = ? AND base_version_id = ? AND version_id = ?",
            [tenant_id, project_id, base_version_id, version_id],
            CHANGESET_PAIRS,
        )
        return rows[0] if rows else None

    def put_changeset_pair(self, row: dict) -> dict:
        full = full_row(CHANGESET_PAIRS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        updates = [f"{column} = EXCLUDED.{column}" for column in full if column != "id"]
        rows = self._write(
            f"INSERT INTO {CHANGESET_PAIRS_TABLE} ({columns}) VALUES ({values}) "
            "ON CONFLICT (tenant_id, project_id, base_version_id, version_id) "
            f"DO UPDATE SET {', '.join(updates)} RETURNING *",
            list(full.values()),
            CHANGESET_PAIRS,
        )
        return rows[0]
