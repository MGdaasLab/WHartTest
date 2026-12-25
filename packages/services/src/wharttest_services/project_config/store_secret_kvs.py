"""键值对类密文表（``core_project_secret_kvs``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法；行校验与唯一性的判定都在 ``store_base`` 的核心里。这张表不被任何表引用（没有外键），
所以删除没有 RESTRICT 检查；``items_cipher`` 对存储是不透明文本，条目的加解密在服务层。
"""

from __future__ import annotations

from .store_base import SECRET_KVS, SECRET_KVS_TABLE, find_row


class MemorySecretKvsMixin:
    """键值对密文表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_secret_kvs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(SECRET_KVS, tenant_id, project_id)

    def get_secret_kv(self, tenant_id: str, project_id: str, secret_kv_id: str) -> dict | None:
        return self._get(SECRET_KVS, tenant_id, project_id, secret_kv_id)

    def insert_secret_kv(self, row: dict) -> dict:
        return self._insert(SECRET_KVS, row)

    def update_secret_kv(
        self, tenant_id: str, project_id: str, secret_kv_id: str, changes: dict
    ) -> dict | None:
        return self._update(SECRET_KVS, tenant_id, project_id, secret_kv_id, changes)

    def delete_secret_kv(self, tenant_id: str, project_id: str, secret_kv_id: str) -> bool:
        with self._lock:
            current = find_row(self._rows[SECRET_KVS_TABLE], secret_kv_id, tenant_id, project_id)
            return current is not None and self._delete(SECRET_KVS, current)

    def count_secret_kvs(self) -> int:
        with self._lock:
            return len(self._rows[SECRET_KVS_TABLE])


class PgSecretKvsMixin:
    """键值对密文表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_secret_kvs(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(SECRET_KVS, tenant_id, project_id)

    def get_secret_kv(self, tenant_id: str, project_id: str, secret_kv_id: str) -> dict | None:
        return self._get(SECRET_KVS, tenant_id, project_id, secret_kv_id)

    def insert_secret_kv(self, row: dict) -> dict:
        return self._insert(SECRET_KVS, row)

    def update_secret_kv(
        self, tenant_id: str, project_id: str, secret_kv_id: str, changes: dict
    ) -> dict | None:
        return self._update(SECRET_KVS, tenant_id, project_id, secret_kv_id, changes)

    def delete_secret_kv(self, tenant_id: str, project_id: str, secret_kv_id: str) -> bool:
        return self._delete(SECRET_KVS, tenant_id, project_id, secret_kv_id)

    def count_secret_kvs(self) -> int:
        rows = self._read("SELECT COUNT(*) AS cnt FROM core_project_secret_kvs", [], SECRET_KVS)
        return int(rows[0]["cnt"])
