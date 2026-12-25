"""数据库凭据表（``core_project_secret_dbs``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法；行校验与唯一性的判定都在 ``store_base`` 的核心里。这张表不被任何表引用（没有外键），
环境按 ``database_json.secretId`` 引用、由服务层在互斥区内判定；``password_enc`` 对存储是不透明文本，加解密在服务层。
"""

from __future__ import annotations

from .store_base import SECRET_DBS, SECRET_DBS_TABLE, find_row


class MemorySecretDbsMixin:
    """数据库凭据表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_secret_dbs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(SECRET_DBS, tenant_id, project_id)

    def get_secret_db(self, tenant_id: str, project_id: str, secret_db_id: str) -> dict | None:
        return self._get(SECRET_DBS, tenant_id, project_id, secret_db_id)

    def insert_secret_db(self, row: dict) -> dict:
        return self._insert(SECRET_DBS, row)

    def update_secret_db(
        self, tenant_id: str, project_id: str, secret_db_id: str, changes: dict
    ) -> dict | None:
        return self._update(SECRET_DBS, tenant_id, project_id, secret_db_id, changes)

    def delete_secret_db(self, tenant_id: str, project_id: str, secret_db_id: str) -> bool:
        with self._lock:
            current = find_row(self._rows[SECRET_DBS_TABLE], secret_db_id, tenant_id, project_id)
            return current is not None and self._delete(SECRET_DBS, current)

    def count_secret_dbs(self) -> int:
        with self._lock:
            return len(self._rows[SECRET_DBS_TABLE])


class PgSecretDbsMixin:
    """数据库凭据表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_secret_dbs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(SECRET_DBS, tenant_id, project_id)

    def get_secret_db(self, tenant_id: str, project_id: str, secret_db_id: str) -> dict | None:
        return self._get(SECRET_DBS, tenant_id, project_id, secret_db_id)

    def insert_secret_db(self, row: dict) -> dict:
        return self._insert(SECRET_DBS, row)

    def update_secret_db(
        self, tenant_id: str, project_id: str, secret_db_id: str, changes: dict
    ) -> dict | None:
        return self._update(SECRET_DBS, tenant_id, project_id, secret_db_id, changes)

    def delete_secret_db(self, tenant_id: str, project_id: str, secret_db_id: str) -> bool:
        return self._delete(SECRET_DBS, tenant_id, project_id, secret_db_id)

    def count_secret_dbs(self) -> int:
        rows = self._read("SELECT COUNT(*) AS cnt FROM core_project_secret_dbs", [], SECRET_DBS)
        return int(rows[0]["cnt"])
