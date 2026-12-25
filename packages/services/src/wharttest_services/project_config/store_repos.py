"""仓库表（``core_project_repos``）的读写：内存与 PG 各一个 mixin，由 ``store`` 组合成完整的 store。

只放这一张表的方法；``secret_id`` 的外键 RESTRICT、地址与名称的唯一性都在 ``store_base`` 的核心里判定
（内存路径是应用层检查，PG 路径交给数据库约束）。
"""

from __future__ import annotations

from .store_base import REPOS, check_int


class MemoryReposMixin:
    """仓库表的内存读写；与 ``store_base.MemoryStoreCore`` 一起组成 store 类（锁、行列表与通用方法由核心提供）。"""

    def list_repos(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(REPOS, tenant_id, project_id)

    def get_repo(self, tenant_id: str, project_id: str, repo_id: str) -> dict | None:
        return self._get(REPOS, tenant_id, project_id, repo_id)

    def insert_repo(self, row: dict) -> dict:
        return self._insert(REPOS, row)

    def update_repo(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        changes: dict,
        *,
        expect_rev: int | None = None,
    ) -> dict | None:
        expect = None if expect_rev is None else {"rev": check_int(expect_rev, "expect_rev")}
        return self._update(REPOS, tenant_id, project_id, repo_id, changes, expect)


class PgReposMixin:
    """仓库表的 PG 读写；与 ``store_base.PgStoreCore`` 一起组成 store 类（连接与通用方法由核心提供）。"""

    def list_repos(self, tenant_id: str, project_id: str) -> list[dict]:
        return self._list(REPOS, tenant_id, project_id)

    def get_repo(self, tenant_id: str, project_id: str, repo_id: str) -> dict | None:
        return self._get(REPOS, tenant_id, project_id, repo_id)

    def insert_repo(self, row: dict) -> dict:
        return self._insert(REPOS, row)

    def update_repo(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        changes: dict,
        *,
        expect_rev: int | None = None,
    ) -> dict | None:
        expect = None if expect_rev is None else {"rev": check_int(expect_rev, "expect_rev")}
        return self._update(REPOS, tenant_id, project_id, repo_id, changes, expect)
