"""版本 Webhook 表（``core_project_version_hooks``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法。一个「版本 × 仓库」至多一条：``put_hook`` 按 ``(tenant_id, project_id, version_id, repo_id)``
upsert，重新生成令牌时整行换掉（新的 ``id`` / ``secret_hash`` / ``created_*``，``last_received_at`` 清空）。
``find_hook`` / ``touch_hook`` 按主键定位——公开入口地址里只有 ``id``，没有租户与项目。
删除版本时的级联在 ``store_versions.delete_version``（与删版本同一次 execute()）；解除关联时删该仓库在各版本上的
Webhook 在 ``store.unlink_repo`` 里（与删仓库同一次 execute()）；编辑版本把仓库移出锚点时，该版本上这些仓库的
Webhook 在 ``store.update_version_prune_hooks`` 里与版本更新同一次 execute() 删掉（CAS 失败一行不删）；
跨表的 ``purge_project`` / ``restore_project`` 同样在 ``store`` 里。仓库级的旧表 ``core_project_repo_hooks``
已由本表取代：存量库里的旧表不删、不参与任何功能读写（启动期只读探测一次，行数非零时打迁移提醒，
WHTEST-1086）。
"""

from __future__ import annotations

from typing import Any

from .store_base import (
    HOOKS,
    HOOKS_TABLE,
    UniqueConflict,
    check_value,
    full_row,
    in_scope,
    unique_conflict,
)


def find_by_anchor(
    rows: list[dict[str, Any]], tenant_id: str, project_id: str, version_id: str, repo_id: str
) -> dict[str, Any] | None:
    for row in rows:
        if (
            in_scope(row, tenant_id, project_id)
            and row["version_id"] == version_id
            and row["repo_id"] == repo_id
        ):
            return row
    return None


class MemoryHooksMixin:
    """Webhook 表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_hooks(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(HOOKS, tenant_id, project_id)

    def find_hook(self, hook_id: str) -> dict | None:
        with self._lock:
            row = next((row for row in self._rows[HOOKS_TABLE] if row["id"] == hook_id), None)
            return dict(row) if row is not None else None

    def put_hook(self, row: dict) -> dict:
        full = full_row(HOOKS, row)
        with self._lock:
            rows = self._rows[HOOKS_TABLE]
            current = find_by_anchor(
                rows, full["tenant_id"], full["project_id"], full["version_id"], full["repo_id"]
            )
            # 已有则整行换掉（新的 id 不得撞上别的行）；没有则按主键与「每版本 × 仓库一条」查重
            conflict = unique_conflict(HOOKS, rows, full, self_id=current["id"] if current is not None else None)
            if conflict is not None:
                raise UniqueConflict(HOOKS.entity, conflict)
            if current is not None:
                current.clear()
                current.update(full)
            else:
                rows.append(dict(full))
        return full

    def delete_hook(self, tenant_id: str, project_id: str, version_id: str, repo_id: str) -> bool:
        with self._lock:
            rows = self._rows[HOOKS_TABLE]
            kept = [
                row
                for row in rows
                if not (
                    in_scope(row, tenant_id, project_id)
                    and row["version_id"] == version_id
                    and row["repo_id"] == repo_id
                )
            ]
            deleted = len(kept) != len(rows)
            rows[:] = kept
        return deleted

    def touch_hook(self, hook_id: str, received_at: str) -> bool:
        check_value(HOOKS, "last_received_at", received_at)
        with self._lock:
            row = next((row for row in self._rows[HOOKS_TABLE] if row["id"] == hook_id), None)
            if row is None:
                return False
            row["last_received_at"] = received_at
        return True


class PgHooksMixin:
    """Webhook 表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_hooks(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(HOOKS, tenant_id, project_id)

    def find_hook(self, hook_id: str) -> dict | None:
        rows = self._read(f"SELECT * FROM {HOOKS_TABLE} WHERE id = ?", [hook_id], HOOKS)
        return rows[0] if rows else None

    def put_hook(self, row: dict) -> dict:
        full = full_row(HOOKS, row)
        columns = ", ".join(full)
        values = ", ".join("?" for _ in full)
        rows = self._write(
            f"INSERT INTO {HOOKS_TABLE} ({columns}) VALUES ({values}) "
            "ON CONFLICT (tenant_id, project_id, version_id, repo_id) DO UPDATE SET id = EXCLUDED.id, "
            "secret_hash = EXCLUDED.secret_hash, created_by = EXCLUDED.created_by, "
            "created_at = EXCLUDED.created_at, last_received_at = EXCLUDED.last_received_at RETURNING *",
            list(full.values()),
            HOOKS,
        )
        return rows[0]

    def delete_hook(self, tenant_id: str, project_id: str, version_id: str, repo_id: str) -> bool:
        rows = self._write(
            f"DELETE FROM {HOOKS_TABLE} WHERE tenant_id = ? AND project_id = ? AND version_id = ? "
            "AND repo_id = ? RETURNING id",
            [tenant_id, project_id, version_id, repo_id],
            HOOKS,
        )
        return bool(rows)

    def touch_hook(self, hook_id: str, received_at: str) -> bool:
        check_value(HOOKS, "last_received_at", received_at)
        rows = self._write(
            f"UPDATE {HOOKS_TABLE} SET last_received_at = ? WHERE id = ? RETURNING id",
            [received_at, hook_id],
            HOOKS,
        )
        return bool(rows)
