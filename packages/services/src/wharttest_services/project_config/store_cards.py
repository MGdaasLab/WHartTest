"""项目概览卡片集合表（``core_project_overview_cards``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法。卡片集合是项目级共享文档：按 ``(tenant_id, project_id)`` 至多一行，``put_cards`` 是 upsert
（再次保存只换掉 ``cards_json`` / ``rev`` / ``updated_at``，``id`` / ``created_*`` 保持首次写入的值）；
``rev`` 由服务层推进（读现存 +1），存储只原样落库。跨表的 ``purge_project`` / ``restore_project`` 在 ``store`` 里。
"""

from __future__ import annotations

from typing import Any

from .store_base import CARDS, CARDS_TABLE, UniqueConflict, full_row, in_scope, unique_conflict


def find_cards(rows: list[dict[str, Any]], tenant_id: str, project_id: str) -> dict[str, Any] | None:
    for row in rows:
        if in_scope(row, tenant_id, project_id):
            return row
    return None


def _upserted(full: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """已有一行时的合并结果：只有卡片集合、版本号与更新时间跟着本次保存变。"""
    return {**current, "cards_json": full["cards_json"], "rev": full["rev"], "updated_at": full["updated_at"]}


class MemoryCardsMixin:
    """卡片集合表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_cards(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CARDS, tenant_id, project_id)

    def get_cards(self, tenant_id: str, project_id: str) -> dict | None:
        with self._lock:
            row = find_cards(self._rows[CARDS_TABLE], tenant_id, project_id)
            return dict(row) if row is not None else None

    def put_cards(self, row: dict) -> dict:
        full = full_row(CARDS, row)
        with self._lock:
            rows = self._rows[CARDS_TABLE]
            current = find_cards(rows, full["tenant_id"], full["project_id"])
            if current is not None:
                current.update(_upserted(full, current))
                return dict(current)
            conflict = unique_conflict(CARDS, rows, full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(CARDS.entity, conflict)
            rows.append(dict(full))
        return full


class PgCardsMixin:
    """卡片集合表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_cards(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(CARDS, tenant_id, project_id)

    def get_cards(self, tenant_id: str, project_id: str) -> dict | None:
        rows = self._read(
            f"SELECT * FROM {CARDS_TABLE} WHERE tenant_id = ? AND project_id = ?",
            [tenant_id, project_id],
            CARDS,
        )
        return rows[0] if rows else None

    def put_cards(self, row: dict) -> dict:
        full = full_row(CARDS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        rows = self._write(
            f"INSERT INTO {CARDS_TABLE} ({columns}) VALUES ({values}) "
            "ON CONFLICT (tenant_id, project_id) DO UPDATE "
            "SET cards_json = EXCLUDED.cards_json, rev = EXCLUDED.rev, updated_at = EXCLUDED.updated_at RETURNING *",
            list(full.values()),
            CARDS,
        )
        return rows[0]
