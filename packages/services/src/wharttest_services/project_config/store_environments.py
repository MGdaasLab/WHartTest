"""项目环境表（``core_project_environments`` / ``core_project_environment_globals``）的读写。

只放这两张表的方法；行校验与唯一性判定在 ``store_base`` 的核心里。环境不引用任何表：数据库账号密码
只以密钥 ID + 键名存 ``database_json``，运行时由服务层从键值对密文解出，所以删除没有 RESTRICT 检查。
全局变量 / 请求头每个项目至多一行，``put_environment_global`` 按 ``(tenant_id, project_id)`` upsert。
"""

from __future__ import annotations

from .store_base import (
    ENVIRONMENT_GLOBALS,
    ENVIRONMENT_GLOBALS_TABLE,
    ENVIRONMENTS,
    ENVIRONMENTS_TABLE,
    UniqueConflict,
    find_row,
    full_row,
    in_scope,
    unique_conflict,
)


class MemoryEnvironmentsMixin:
    """项目环境表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类。"""

    def list_environments(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(ENVIRONMENTS, tenant_id, project_id)

    def get_environment(self, tenant_id: str, project_id: str, environment_id: str) -> dict | None:
        return self._get(ENVIRONMENTS, tenant_id, project_id, environment_id)

    def insert_environment(self, row: dict) -> dict:
        full = full_row(ENVIRONMENTS, row)
        with self._lock:
            conflict = unique_conflict(ENVIRONMENTS, self._rows[ENVIRONMENTS_TABLE], full, self_id=None)
            if conflict is not None:
                raise UniqueConflict(ENVIRONMENTS.entity, conflict)
            self._rows[ENVIRONMENTS_TABLE].append(dict(full))
        return full

    def update_environment(
        self, tenant_id: str, project_id: str, environment_id: str, changes: dict
    ) -> dict | None:
        return self._update(ENVIRONMENTS, tenant_id, project_id, environment_id, changes)

    def delete_environment(self, tenant_id: str, project_id: str, environment_id: str) -> dict | None:
        with self._lock:
            rows = self._rows[ENVIRONMENTS_TABLE]
            current = find_row(rows, environment_id, tenant_id, project_id)
            if current is None:
                return None
            deleted = dict(current)
            rows[:] = [row for row in rows if row is not current]
            return deleted

    def set_default_environment(
        self, tenant_id: str, project_id: str, environment_id: str, *, updated_at: str
    ) -> dict | None:
        with self._lock:
            rows = [row for row in self._rows[ENVIRONMENTS_TABLE] if in_scope(row, tenant_id, project_id)]
            target = find_row(self._rows[ENVIRONMENTS_TABLE], environment_id, tenant_id, project_id)
            if target is None:
                return None
            for row in rows:
                row["is_default"] = 1 if row is target else 0
            target["updated_at"] = updated_at
            target["rev"] = int(target.get("rev") or 0) + 1
            return dict(target)

    def list_environment_globals(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(ENVIRONMENT_GLOBALS, tenant_id, project_id)

    def get_environment_global(self, tenant_id: str, project_id: str) -> dict | None:
        with self._lock:
            for row in self._rows[ENVIRONMENT_GLOBALS_TABLE]:
                if in_scope(row, tenant_id, project_id):
                    return dict(row)
        return None

    def put_environment_global(self, row: dict) -> dict:
        full = full_row(ENVIRONMENT_GLOBALS, row)
        with self._lock:
            rows = self._rows[ENVIRONMENT_GLOBALS_TABLE]
            current = next(
                (item for item in rows if in_scope(item, full["tenant_id"], full["project_id"])),
                None,
            )
            if current is None:
                conflict = unique_conflict(ENVIRONMENT_GLOBALS, rows, full, self_id=None)
                if conflict is not None:
                    raise UniqueConflict(ENVIRONMENT_GLOBALS.entity, conflict)
                rows.append(dict(full))
                return full
            for column in ("variables_json", "headers_json", "updated_by", "updated_by_name", "updated_at"):
                current[column] = full[column]
            return dict(current)


class PgEnvironmentsMixin:
    """项目环境表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类。"""

    def list_environments(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(ENVIRONMENTS, tenant_id, project_id)

    def get_environment(self, tenant_id: str, project_id: str, environment_id: str) -> dict | None:
        return self._get(ENVIRONMENTS, tenant_id, project_id, environment_id)

    def insert_environment(self, row: dict) -> dict:
        return self._insert(ENVIRONMENTS, row)

    def update_environment(
        self, tenant_id: str, project_id: str, environment_id: str, changes: dict
    ) -> dict | None:
        return self._update(ENVIRONMENTS, tenant_id, project_id, environment_id, changes)

    def delete_environment(self, tenant_id: str, project_id: str, environment_id: str) -> dict | None:
        rows = self._write(
            f"DELETE FROM {ENVIRONMENTS_TABLE} "
            "WHERE id = ? AND tenant_id = ? AND project_id = ? RETURNING *",
            [environment_id, tenant_id, project_id],
            ENVIRONMENTS,
        )
        return rows[0] if rows else None

    def set_default_environment(
        self, tenant_id: str, project_id: str, environment_id: str, *, updated_at: str
    ) -> dict | None:
        # 目标存在才清别的默认：目标不存在时不能先把所有环境清成非默认再报 404。
        statement = (
            "WITH target AS ("
            f"UPDATE {ENVIRONMENTS_TABLE} SET is_default = 1, updated_at = ?, rev = rev + 1 "
            "WHERE id = ? AND tenant_id = ? AND project_id = ? RETURNING *"
            "), cleared AS ("
            f"UPDATE {ENVIRONMENTS_TABLE} SET is_default = 0 "
            "WHERE tenant_id = ? AND project_id = ? AND id <> ? "
            "AND EXISTS (SELECT 1 FROM target)"
            ") SELECT row_to_json(target) AS payload FROM target"
        )
        rows = self._run(
            [(statement, [updated_at, environment_id, tenant_id, project_id, tenant_id, project_id, environment_id])],
            ENVIRONMENTS,
        )
        return rows[0] if rows else None

    def list_environment_globals(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(ENVIRONMENT_GLOBALS, tenant_id, project_id)

    def get_environment_global(self, tenant_id: str, project_id: str) -> dict | None:
        rows = self._list(ENVIRONMENT_GLOBALS, tenant_id, project_id)
        return rows[0] if rows else None

    def put_environment_global(self, row: dict) -> dict:
        full_row(ENVIRONMENT_GLOBALS, row)
        columns = tuple(row)
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(
            f"{column} = excluded.{column}"
            for column in columns
            if column not in ("id", "tenant_id", "project_id", "created_by", "created_by_name", "created_at")
        )
        rows = self._write(
            f"INSERT INTO {ENVIRONMENT_GLOBALS_TABLE} ({', '.join(columns)}) "
            f"VALUES ({placeholders}) ON CONFLICT (tenant_id, project_id) DO UPDATE SET {updates} "
            "RETURNING *",
            list(row.values()),
            ENVIRONMENT_GLOBALS,
        )
        return rows[0]
