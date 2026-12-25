"""项目私有自定义模型表（``core_project_models``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法；行校验与唯一性的判定都在 ``store_base`` 的核心里。这张表不被任何表引用（没有外键），
所以删除没有 RESTRICT 检查；``credentials_enc`` 对存储是不透明密文，凭据加解密在服务层。
"""

from __future__ import annotations

from .store_base import MODELS, MODELS_TABLE, find_row


class MemoryModelsMixin:
    """项目自定义模型表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类。"""

    def list_models(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(MODELS, tenant_id, project_id)

    def get_model(self, tenant_id: str, project_id: str, model_id: str) -> dict | None:
        return self._get(MODELS, tenant_id, project_id, model_id)

    def insert_model(self, row: dict) -> dict:
        return self._insert(MODELS, row)

    def update_model(
        self, tenant_id: str, project_id: str, model_id: str, changes: dict
    ) -> dict | None:
        return self._update(MODELS, tenant_id, project_id, model_id, changes)

    def delete_model(self, tenant_id: str, project_id: str, model_id: str) -> bool:
        with self._lock:
            current = find_row(self._rows[MODELS_TABLE], model_id, tenant_id, project_id)
            return current is not None and self._delete(MODELS, current)

    def count_encrypted_models(self) -> int:
        with self._lock:
            return sum(1 for row in self._rows[MODELS_TABLE] if row.get("credentials_enc"))


class PgModelsMixin:
    """项目自定义模型表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类。"""

    def list_models(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(MODELS, tenant_id, project_id)

    def get_model(self, tenant_id: str, project_id: str, model_id: str) -> dict | None:
        return self._get(MODELS, tenant_id, project_id, model_id)

    def insert_model(self, row: dict) -> dict:
        return self._insert(MODELS, row)

    def update_model(
        self, tenant_id: str, project_id: str, model_id: str, changes: dict
    ) -> dict | None:
        return self._update(MODELS, tenant_id, project_id, model_id, changes)

    def delete_model(self, tenant_id: str, project_id: str, model_id: str) -> bool:
        return self._delete(MODELS, tenant_id, project_id, model_id)

    def count_encrypted_models(self) -> int:
        rows = self._read(
            "SELECT COUNT(*) AS cnt FROM core_project_models WHERE credentials_enc <> ''",
            [],
            MODELS,
        )
        return int(rows[0]["cnt"])
