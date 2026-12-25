"""密钥表（``core_project_secrets``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法；行校验、唯一性与外键的判定都在 ``store_base`` 的核心里。
"""

from __future__ import annotations

from .store_base import REPOS_TABLE, SECRETS, SECRETS_TABLE, check_repo_reference, find_row


class MemorySecretsMixin:
    """密钥表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_secrets(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(SECRETS, tenant_id, project_id)

    def get_secret(self, tenant_id: str, project_id: str, secret_id: str) -> dict | None:
        return self._get(SECRETS, tenant_id, project_id, secret_id)

    def insert_secret(self, row: dict) -> dict:
        return self._insert(SECRETS, row)

    def update_secret(
        self, tenant_id: str, project_id: str, secret_id: str, changes: dict
    ) -> dict | None:
        return self._update(SECRETS, tenant_id, project_id, secret_id, changes)

    def delete_secret(self, tenant_id: str, project_id: str, secret_id: str) -> bool:
        with self._lock:
            current = find_row(self._rows[SECRETS_TABLE], secret_id, tenant_id, project_id)
            if current is None:
                return False
            check_repo_reference(self._rows[REPOS_TABLE], current)
            return self._delete(SECRETS, current)

    def count_secrets(self) -> int:
        with self._lock:
            return len(self._rows[SECRETS_TABLE])


class PgSecretsMixin:
    """密钥表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_secrets(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(SECRETS, tenant_id, project_id)

    def get_secret(self, tenant_id: str, project_id: str, secret_id: str) -> dict | None:
        return self._get(SECRETS, tenant_id, project_id, secret_id)

    def insert_secret(self, row: dict) -> dict:
        return self._insert(SECRETS, row)

    def update_secret(
        self, tenant_id: str, project_id: str, secret_id: str, changes: dict
    ) -> dict | None:
        return self._update(SECRETS, tenant_id, project_id, secret_id, changes)

    def delete_secret(self, tenant_id: str, project_id: str, secret_id: str) -> bool:
        return self._delete(SECRETS, tenant_id, project_id, secret_id)

    def count_secrets(self) -> int:
        rows = self._read("SELECT COUNT(*) AS cnt FROM core_project_secrets", [], SECRETS)
        return int(rows[0]["cnt"])
