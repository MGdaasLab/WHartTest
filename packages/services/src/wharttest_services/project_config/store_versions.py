"""版本表（``core_project_versions``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法。状态迁移是 ``rev + status`` 上的 CAS（0 行返回 ``None``）；``delete_version`` 连带删掉该版本的变更集，
以及以它为起始版本或目标版本的对比详情记录与差异说明文档，还有它的版本 Webhook（同一次 execute() / 同一把锁）；
跨表的 ``unlink_repo`` / ``purge_project`` / ``restore_project`` 在 ``store`` 里。
"""

from __future__ import annotations

from .store_base import (
    CHANGE_DOCS_TABLE,
    CHANGESET_PAIRS_TABLE,
    CHANGESETS_TABLE,
    HOOKS_TABLE,
    VERSIONS,
    VERSIONS_TABLE,
    check_int,
    check_text,
    find_row,
)


class MemoryVersionsMixin:
    """版本表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_versions(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(VERSIONS, tenant_id, project_id)

    def get_version(self, tenant_id: str, project_id: str, version_id: str) -> dict | None:
        return self._get(VERSIONS, tenant_id, project_id, version_id)

    def insert_version(self, row: dict) -> dict:
        return self._insert(VERSIONS, row)

    def update_version(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict,
    ) -> dict | None:
        expect = {
            "rev": check_int(expect_rev, "expect_rev"),
            "status": check_text(expect_status, "expect_status"),
        }
        return self._update(VERSIONS, tenant_id, project_id, version_id, changes, expect)

    def delete_version(self, tenant_id: str, project_id: str, version_id: str) -> bool:
        with self._lock:
            current = find_row(self._rows[VERSIONS_TABLE], version_id, tenant_id, project_id)
            if current is None:
                return False
            changesets = self._rows[CHANGESETS_TABLE]
            changesets[:] = [
                row
                for row in changesets
                if not (row["version_id"] == version_id and row["tenant_id"] == tenant_id and row["project_id"] == project_id)
            ]
            pairs = self._rows[CHANGESET_PAIRS_TABLE]
            pairs[:] = [
                row
                for row in pairs
                if not (
                    version_id in (row["base_version_id"], row["version_id"])
                    and row["tenant_id"] == tenant_id
                    and row["project_id"] == project_id
                )
            ]
            docs = self._rows[CHANGE_DOCS_TABLE]
            docs[:] = [
                row
                for row in docs
                if not (
                    version_id in (row["base_version_id"], row["version_id"])
                    and row["tenant_id"] == tenant_id
                    and row["project_id"] == project_id
                )
            ]
            hooks = self._rows[HOOKS_TABLE]
            hooks[:] = [
                row
                for row in hooks
                if not (row["version_id"] == version_id and row["tenant_id"] == tenant_id and row["project_id"] == project_id)
            ]
            return self._delete(VERSIONS, current)


class PgVersionsMixin:
    """版本表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_versions(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(VERSIONS, tenant_id, project_id)

    def get_version(self, tenant_id: str, project_id: str, version_id: str) -> dict | None:
        return self._get(VERSIONS, tenant_id, project_id, version_id)

    def insert_version(self, row: dict) -> dict:
        return self._insert(VERSIONS, row)

    def update_version(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict,
    ) -> dict | None:
        expect = {
            "rev": check_int(expect_rev, "expect_rev"),
            "status": check_text(expect_status, "expect_status"),
        }
        return self._update(VERSIONS, tenant_id, project_id, version_id, changes, expect)

    def delete_version(self, tenant_id: str, project_id: str, version_id: str) -> bool:
        """删版本连带删它的差异说明文档、对比详情记录、变更集与版本 Webhook（文档与记录都以「以它为起始版本或目标版本」为准）：
        四条 DELETE 放进同一次 execute()（同一隐式事务）。版本不在 → 0 行、False。"""
        rows = self._run(
            [
                (
                    f"DELETE FROM {CHANGE_DOCS_TABLE} WHERE tenant_id = ? AND project_id = ? "
                    "AND (base_version_id = ? OR version_id = ?)",
                    [tenant_id, project_id, version_id, version_id],
                ),
                (
                    f"DELETE FROM {CHANGESET_PAIRS_TABLE} WHERE tenant_id = ? AND project_id = ? "
                    "AND (base_version_id = ? OR version_id = ?)",
                    [tenant_id, project_id, version_id, version_id],
                ),
                (
                    f"DELETE FROM {CHANGESETS_TABLE} WHERE tenant_id = ? AND project_id = ? AND version_id = ?",
                    [tenant_id, project_id, version_id],
                ),
                (
                    f"DELETE FROM {HOOKS_TABLE} WHERE tenant_id = ? AND project_id = ? AND version_id = ?",
                    [tenant_id, project_id, version_id],
                ),
                (
                    "WITH gone AS (DELETE FROM core_project_versions WHERE id = ? AND tenant_id = ? AND project_id = ? "
                    "RETURNING id) SELECT row_to_json(gone) AS payload FROM gone",
                    [version_id, tenant_id, project_id],
                ),
            ],
            VERSIONS,
        )
        return bool(rows)
