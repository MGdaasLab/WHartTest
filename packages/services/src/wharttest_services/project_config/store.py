"""项目配置行存储的对外门面：``ConfigStore`` 协议与内存 / PostgreSQL 两个实现。

十一张表：密钥 / 键值对类密文 / 仓库 / 版本 / 项目概览布局 / 版本 Webhook / 版本变更集 / 版本对比详情的记录 /
版本差异说明的周段摘要 / 版本差异说明的文档 / 项目私有自定义模型。

服务层只从本模块导入。包内按表拆分：

- ``store_base``：异常、表规格、行校验、SQLSTATE 翻译与表无关的内存 / PG 核心。
- ``store_secrets`` / ``store_secret_kvs`` / ``store_repos`` / ``store_versions`` / ``store_layouts`` / ``store_cards`` /
  ``store_version_hooks`` / ``store_changesets`` / ``store_changeset_pairs`` / ``store_change_docs`` / ``store_models``：
  各表的读写（mixin）。
- 本模块：``ConfigStore`` 协议；把上面组合成 ``MemoryConfigStore`` / ``PgConfigStore``；跨表的三个操作
  （``unlink_repo`` / ``purge_project`` / ``restore_project``）。

行是普通 ``dict``，键 = 列名；两个实现语义一致。设计要点与 pg_driver 的坑见 ``store_base``，
数据模型见 ``docs/PROJECT-CONFIG.md``。
"""

from __future__ import annotations

from typing import Any, Protocol

from .store_base import (
    HOOKS_TABLE,
    PURGE_ORDER,
    REPOS,
    REPOS_TABLE,
    SECRETS,
    SECRETS_TABLE,
    TABLE_BY_NAME,
    VERSIONS,
    VERSIONS_TABLE,
    MemoryStoreCore,
    PgStoreCore,
    RestrictViolation,
    Statement,
    StoreDataError,
    StoreUnavailable,
    UniqueConflict,
    check_changes,
    check_int,
    check_purge_allowed,
    check_secret_reference,
    check_text,
    empty_purged,
    find_row,
    in_scope,
    pg_error_fields,
    plan_restore,
    rows_key,
    translate_pg_error,
    unique_conflict,
    version_update_item,
)
from .store_cards import MemoryCardsMixin, PgCardsMixin
from .store_change_docs import MemoryChangeDocsMixin, PgChangeDocsMixin
from .store_changeset_pairs import MemoryChangesetPairsMixin, PgChangesetPairsMixin
from .store_changesets import MemoryChangesetsMixin, PgChangesetsMixin
from .store_environments import MemoryEnvironmentsMixin, PgEnvironmentsMixin
from .store_layouts import MemoryLayoutsMixin, PgLayoutsMixin
from .store_models import MemoryModelsMixin, PgModelsMixin
from .store_repos import MemoryReposMixin, PgReposMixin
from .store_secret_dbs import MemorySecretDbsMixin, PgSecretDbsMixin
from .store_secret_kvs import MemorySecretKvsMixin, PgSecretKvsMixin
from .store_secrets import MemorySecretsMixin, PgSecretsMixin
from .store_version_hooks import MemoryHooksMixin, PgHooksMixin
from .store_versions import MemoryVersionsMixin, PgVersionsMixin


class ConfigStore(Protocol):
    """十一张表的行操作：密钥 / 键值对类密文 / 仓库 / 版本 / 概览布局 / 版本 Webhook / 版本变更集 / 版本对比详情的记录 /
    版本差异说明的周段摘要 / 文档 / 项目私有自定义模型。行是普通 dict（键 = 列名）；全部同步、线程安全。

    - 作用域：除 ``insert_*``、``count_secrets``、``count_secret_kvs``、``put_layout``、``find_hook``、``touch_hook`` 外，
      一律按 ``tenant_id + project_id + id`` 定位（布局按 ``tenant_id + project_id + user_id``，Webhook 按版本 × 仓库，
      变更集按版本，对比详情的记录按起始版本 + 版本，周段摘要按缓存键，差异说明的文档按起始版本 + 版本 + 语言），
      不命中即 ``None`` / ``False``，不区分「不存在」与「不在本项目」。
    - ``insert_*(row)``：带默认值的列可缺省，返回补齐后的整行；名称唯一性不分大小写，
      冲突抛 ``UniqueConflict``（主键冲突为 ``constraint="id"``）。
    - ``update_*(changes)``：部分合并，键必须是该表的可更新列（不含 ``id`` / ``tenant_id`` /
      ``project_id`` / ``rev``）；仓库、版本与键值对密文每次更新 ``rev + 1``。
    - ``put_layout(row)``：按 ``(tenant_id, project_id, user_id)`` upsert，返回落库后的整行。
    - ``put_hook(row)``：按 ``(tenant_id, project_id, version_id, repo_id)`` upsert（整行换掉），返回落库后的整行。
    - ``put_changeset(row)``：按 ``(tenant_id, project_id, version_id)`` upsert（整行换掉、``id`` 不变），返回落库后的
      整行；``delete_version`` 连带删掉该版本的变更集。
    - ``put_changeset_pair(row)``：按 ``(tenant_id, project_id, base_version_id, version_id)`` upsert
      （整行换掉、``id`` 不变），返回落库后的整行；``delete_version`` 连带删掉以它为起始版本或目标版本的记录。
    - ``put_change_digest(row)``：按 ``(tenant_id, project_id, cache_key)`` upsert（整行换掉、``id`` 不变），
      返回落库后的整行；``get_change_digests`` 按一批缓存键取回表里有的那几行（顺序不保证），空的键列表不进存储。
    - ``put_change_doc(row)``：按 ``(tenant_id, project_id, base_version_id, version_id, lang)`` upsert
      （整行换掉、``id`` 不变），返回落库后的整行；``delete_version`` 连带删掉以它为起始版本或目标版本的行。
    - ``list_*`` 不保证顺序（由服务层排序）；返回的行都是副本，改它不影响存储。
    - ``purge_project`` / ``restore_project`` 是一对：前者返回它删掉的整行，后者把这些行逐列原样写回。
    - 违反上述约定（未知列、空 changes、NUL 字符、JSON 未序列化……）抛 ``ValueError``。
    """

    def list_secrets(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_secret(self, tenant_id: str, project_id: str, secret_id: str) -> dict | None: ...

    def insert_secret(self, row: dict) -> dict: ...

    def update_secret(
        self, tenant_id: str, project_id: str, secret_id: str, changes: dict
    ) -> dict | None: ...

    def delete_secret(self, tenant_id: str, project_id: str, secret_id: str) -> bool:
        # 被仓库引用时抛 RestrictViolation
        ...

    def count_secrets(self) -> int:
        # 全表行数（不分租户 / 项目）：secretbox 判「表是否为空」
        ...

    def list_secret_kvs(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_secret_kv(self, tenant_id: str, project_id: str, secret_kv_id: str) -> dict | None: ...

    def insert_secret_kv(self, row: dict) -> dict: ...

    def update_secret_kv(
        self, tenant_id: str, project_id: str, secret_kv_id: str, changes: dict
    ) -> dict | None: ...

    def delete_secret_kv(self, tenant_id: str, project_id: str, secret_kv_id: str) -> bool: ...

    def count_secret_kvs(self) -> int:
        # 全表行数（不分租户 / 项目）：与 count_secrets 一起判「表是否为空」
        ...

    def list_secret_dbs(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_secret_db(self, tenant_id: str, project_id: str, secret_db_id: str) -> dict | None: ...

    def insert_secret_db(self, row: dict) -> dict: ...

    def update_secret_db(
        self, tenant_id: str, project_id: str, secret_db_id: str, changes: dict
    ) -> dict | None: ...

    def delete_secret_db(self, tenant_id: str, project_id: str, secret_db_id: str) -> bool: ...

    def count_secret_dbs(self) -> int:
        # 全表行数（不分租户 / 项目）：与 count_secrets / count_secret_kvs 一起判「表是否为空」
        ...

    def list_models(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_model(self, tenant_id: str, project_id: str, model_id: str) -> dict | None: ...

    def insert_model(self, row: dict) -> dict: ...

    def update_model(
        self, tenant_id: str, project_id: str, model_id: str, changes: dict
    ) -> dict | None: ...

    def delete_model(self, tenant_id: str, project_id: str, model_id: str) -> bool: ...

    def count_encrypted_models(self) -> int:
        # 全表含密文行数（不分租户 / 项目）：与 count_secrets / count_secret_kvs 一起判「表是否为空」
        ...

    def list_environments(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_environment(self, tenant_id: str, project_id: str, environment_id: str) -> dict | None: ...

    def insert_environment(self, row: dict) -> dict: ...

    def update_environment(
        self, tenant_id: str, project_id: str, environment_id: str, changes: dict
    ) -> dict | None: ...

    def delete_environment(self, tenant_id: str, project_id: str, environment_id: str) -> dict | None: ...

    def set_default_environment(
        self, tenant_id: str, project_id: str, environment_id: str, *, updated_at: str
    ) -> dict | None:
        # 清掉同项目其它环境的 is_default，再把目标置 1；目标不存在返回 None
        ...

    def list_environment_globals(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_environment_global(self, tenant_id: str, project_id: str) -> dict | None: ...

    def put_environment_global(self, row: dict) -> dict:
        # 按 (tenant_id, project_id) upsert：已有则只换 variables_json / headers_json / updated_*；返回落库后的整行
        ...

    def list_repos(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_repo(self, tenant_id: str, project_id: str, repo_id: str) -> dict | None: ...

    def insert_repo(self, row: dict) -> dict: ...

    def update_repo(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        changes: dict,
        *,
        expect_rev: int | None = None,
    ) -> dict | None:
        # expect_rev=None：字段级覆盖并 rev + 1，恒返回更新后的行（仓库不存在返回 None）
        # expect_rev=<int>：同步回写的 CAS，rev 不等返回 None
        ...

    def list_versions(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_version(self, tenant_id: str, project_id: str, version_id: str) -> dict | None: ...

    def insert_version(self, row: dict) -> dict: ...

    def update_version(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict,
    ) -> dict | None:  # CAS：0 行返回 None
        ...

    def delete_version(self, tenant_id: str, project_id: str, version_id: str) -> bool: ...

    def update_version_prune_hooks(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict,
        keep_repo_ids: list[str],
    ) -> dict | None:
        # 与 update_version 同一套 CAS，并在同一次 execute() 里删掉这个版本上仓库已不在 keep_repo_ids 里的
        # Webhook 行（编辑版本把仓库移出锚点）；CAS 0 行返回 None，且一行 Webhook 都不删
        ...

    def list_changesets(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_changeset(self, tenant_id: str, project_id: str, version_id: str) -> dict | None: ...

    def put_changeset(self, row: dict) -> dict: ...

    def list_changeset_pairs(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_changeset_pair(
        self, tenant_id: str, project_id: str, base_version_id: str, version_id: str
    ) -> dict | None: ...

    def put_changeset_pair(self, row: dict) -> dict: ...

    def list_change_digests(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_change_digests(
        self, tenant_id: str, project_id: str, cache_keys: list[str]
    ) -> list[dict]: ...

    def put_change_digest(self, row: dict) -> dict: ...

    def list_change_docs(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_change_doc(
        self, tenant_id: str, project_id: str, base_version_id: str, version_id: str, lang: str
    ) -> dict | None: ...

    def put_change_doc(self, row: dict) -> dict: ...

    def list_layouts(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_layout(self, tenant_id: str, project_id: str, user_id: str) -> dict | None: ...

    def put_layout(self, row: dict) -> dict:
        # 按 (tenant_id, project_id, user_id) upsert：已有则只换 layout_json / updated_at；返回落库后的整行
        ...

    def list_cards(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def get_cards(self, tenant_id: str, project_id: str) -> dict | None: ...

    def put_cards(self, row: dict) -> dict:
        # 按 (tenant_id, project_id) upsert：已有则只换 cards_json / rev / updated_at（rev 由服务层推进）；返回落库后的整行
        ...

    def list_hooks(self, tenant_id: str, project_id: str) -> list[dict]: ...

    def find_hook(self, hook_id: str) -> dict | None:
        # 按主键定位（公开入口地址里只有 id，没有租户 / 项目）
        ...

    def put_hook(self, row: dict) -> dict:
        # 按 (tenant_id, project_id, version_id, repo_id) upsert：已有则整行换掉（新 id / 新哈希）；返回落库后的整行
        ...

    def delete_hook(self, tenant_id: str, project_id: str, version_id: str, repo_id: str) -> bool: ...

    def touch_hook(self, hook_id: str, received_at: str) -> bool:
        # 只改 last_received_at；hook 已不在返回 False
        ...

    def unlink_repo(
        self, tenant_id: str, project_id: str, repo_id: str, version_updates: list[dict]
    ) -> list[str]:
        # 原子地「逐版本更新锚点（rev + 1）→ 删除该仓库在各版本上的 Webhook → 删除仓库」，返回实际更新的版本 id；
        # 每项可带 expect_rev：版本已被并发改写 / 已不存在只是不进返回值，仓库照删
        ...

    def purge_project(self, tenant_id: str, project_id: str) -> dict[str, list[dict]]:
        # change_docs → change_digests → changeset_pairs → changesets → versions → hooks → repos →
        # secrets → secret_kvs → layouts，同一次 execute()；返回被清掉的整行
        # {secrets, secret_kvs, repos, versions, layouts, hooks, changesets, changeset_pairs,
        #  change_digests, change_docs}
        ...

    def restore_project(self, tenant_id: str, project_id: str, purged: dict[str, list[dict]]) -> None:
        # 把 purge_project 返回的行原样写回：layouts → secret_kvs → secrets → repos → hooks → versions →
        # changesets → changeset_pairs → change_digests → change_docs，同一次 execute()；
        # 任一行不属于该作用域 / 列不齐全 → ValueError（先全部校验，一行不写）
        ...


class MemoryConfigStore(
    MemorySecretsMixin,
    MemorySecretKvsMixin,
    MemorySecretDbsMixin,
    MemoryModelsMixin,
    MemoryEnvironmentsMixin,
    MemoryReposMixin,
    MemoryVersionsMixin,
    MemoryLayoutsMixin,
    MemoryCardsMixin,
    MemoryHooksMixin,
    MemoryChangesetsMixin,
    MemoryChangesetPairsMixin,
    MemoryChangeDocsMixin,
    MemoryStoreCore,
):
    """内存实现：十张表各一个行列表，一把锁护住全部读写。语义与 :class:`PgConfigStore` 一致。

    十张表各自的读写来自 ``store_secrets`` / ``store_secret_kvs`` / ``store_repos`` / ``store_versions`` /
    ``store_layouts`` / ``store_hooks`` / ``store_changesets`` / ``store_changeset_pairs`` / ``store_change_docs``
    的 mixin；这里只放跨表的操作。
    """

    def unlink_repo(
        self, tenant_id: str, project_id: str, repo_id: str, version_updates: list[dict]
    ) -> list[str]:
        items = [version_update_item(item) for item in version_updates]
        updated: list[str] = []
        with self._lock:
            for version_id, changes, expect_rev in items:
                current = find_row(self._rows[VERSIONS_TABLE], version_id, tenant_id, project_id)
                # 持锁块内自己比对 rev：不能再调 _update（它会重新取这把不可重入的锁）。
                if current is None or (expect_rev is not None and current["rev"] != expect_rev):
                    continue
                self._merge(VERSIONS, current, changes)
                updated.append(version_id)
            repos = self._rows[REPOS_TABLE]
            repos[:] = [
                row
                for row in repos
                if not (row["id"] == repo_id and in_scope(row, tenant_id, project_id))
            ]
            hooks = self._rows[HOOKS_TABLE]
            hooks[:] = [
                row
                for row in hooks
                if not (row["repo_id"] == repo_id and in_scope(row, tenant_id, project_id))
            ]
        return updated

    def update_version_prune_hooks(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict,
        keep_repo_ids: list[str],
    ) -> dict | None:
        expect = {
            "rev": check_int(expect_rev, "expect_rev"),
            "status": check_text(expect_status, "expect_status"),
        }
        check_changes(VERSIONS, changes)
        with self._lock:
            current = find_row(self._rows[VERSIONS_TABLE], version_id, tenant_id, project_id)
            if current is None or any(current[column] != value for column, value in expect.items()):
                return None
            merged = self._merge(VERSIONS, current, changes)
            keep = set(keep_repo_ids)
            hooks = self._rows[HOOKS_TABLE]
            hooks[:] = [
                row
                for row in hooks
                if not (
                    in_scope(row, tenant_id, project_id)
                    and row["version_id"] == version_id
                    and row["repo_id"] not in keep
                )
            ]
        return merged

    def purge_project(self, tenant_id: str, project_id: str) -> dict[str, list[dict]]:
        """清空一个项目的差异说明（文档与周段摘要）、对比详情记录、变更集、版本、Webhook、仓库、密钥与概览布局
        （持锁一次完成）。返回被清掉的整行（按表分组）。

        与 PG 的 ``ON DELETE RESTRICT`` 一致：将被清掉的密钥仍被本项目之外的仓库引用时抛 ``RestrictViolation``，
        且一行不删（经公开接口造不出这种悬空引用，这里是兜底）。
        """
        purged = empty_purged()
        with self._lock:
            check_purge_allowed(self._rows[REPOS_TABLE], self._rows[SECRETS_TABLE], tenant_id, project_id)
            for table in PURGE_ORDER:
                rows = self._rows[table.name]
                kept: list[dict[str, Any]] = []
                for row in rows:
                    if in_scope(row, tenant_id, project_id):
                        purged[rows_key(table)].append(dict(row))
                    else:
                        kept.append(row)
                rows[:] = kept
        return purged

    def restore_project(self, tenant_id: str, project_id: str, purged: dict[str, list[dict]]) -> None:
        plan = plan_restore(tenant_id, project_id, purged)
        with self._lock:
            # 持锁先把整批校验一遍（唯一性、同批内不重复、外键——被引用的密钥可以出现在同一批里，但必须是本项目内的），全部通过才落笔：
            # 内存路径不留半截状态。校验里不能调 _insert / _update（它们会重新取这把不可重入的锁）。
            seen: dict[str, set[str]] = {}
            secrets = [*self._rows[SECRETS_TABLE], *(row for table, row in plan if table is SECRETS)]
            for table, full in plan:
                conflict = unique_conflict(table, self._rows[table.name], full, self_id=None)
                if conflict is None and full["id"] in seen.setdefault(table.name, set()):
                    conflict = "id"
                if conflict is not None:
                    raise UniqueConflict(table.entity, conflict)
                if table is REPOS:
                    check_secret_reference(secrets, full)
                seen[table.name].add(full["id"])
            for table, full in plan:
                self._rows[table.name].append(dict(full))


class PgConfigStore(
    PgSecretsMixin,
    PgSecretKvsMixin,
    PgSecretDbsMixin,
    PgModelsMixin,
    PgEnvironmentsMixin,
    PgReposMixin,
    PgVersionsMixin,
    PgLayoutsMixin,
    PgCardsMixin,
    PgHooksMixin,
    PgChangesetsMixin,
    PgChangesetPairsMixin,
    PgChangeDocsMixin,
    PgStoreCore,
):
    """PostgreSQL 实现：每次操作新开一个连接，无常驻连接、无锁、无退避；构造不做任何 IO。

    全部失败都翻译成 ``StoreUnavailable`` / ``StoreDataError`` 及其子类（见 ``translate_pg_error``）；
    唯一性与外键交给数据库的唯一索引与外键约束判定，内存实现用等价的应用层检查。
    十张表各自的读写来自 ``store_secrets`` / ``store_secret_kvs`` / ``store_repos`` / ``store_versions`` /
    ``store_layouts`` / ``store_hooks`` / ``store_changesets`` / ``store_changeset_pairs`` / ``store_change_docs``
    的 mixin；这里只放跨表的操作（需要原子性，多条语句放进同一次 ``execute()``）。
    """

    def unlink_repo(
        self, tenant_id: str, project_id: str, repo_id: str, version_updates: list[dict]
    ) -> list[str]:
        """原子地「逐版本更新锚点（``rev + 1``）→ 删除该仓库在各版本上的 Webhook → 删除仓库」，返回实际更新的版本 id。

        带 ``expect_rev`` 的项按 ``rev`` 做 CAS：版本自调用方读了快照之后被改写（或已不存在）→ 这一项 0 行，
        只是不进返回值，不算失败，仓库照删（留下的悬空 ``repoId`` 读时校正为 null）。
        """
        statements = self._unlink_statements(tenant_id, project_id, repo_id, version_updates)
        return [row["id"] for row in self._run(statements, VERSIONS)]

    def update_version_prune_hooks(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict,
        keep_repo_ids: list[str],
    ) -> dict | None:
        statements = self._version_prune_statements(
            tenant_id, project_id, version_id, expect_rev, expect_status, changes, keep_repo_ids
        )
        rows = self._run(statements, VERSIONS)
        return rows[0] if rows else None

    def _version_prune_statements(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        expect_rev: int,
        expect_status: str,
        changes: dict[str, Any],
        keep_repo_ids: list[str],
    ) -> list[Statement]:
        """同一次 ``execute()`` 里的语句（测试可覆写以注入失败语句）：版本更新（``rev + status`` 的 CAS）与
        「删掉这个版本上不再锚定的 Webhook 行」合成一条——DELETE 放在以 ``changed`` 非空为前提的 CTE 里，
        CAS 0 行时一行 Webhook 都不删（失败的编辑不能顺手清掉钩子）。"""
        check_changes(VERSIONS, changes)
        expect = {
            "rev": check_int(expect_rev, "expect_rev"),
            "status": check_text(expect_status, "expect_status"),
        }
        assignments = ", ".join(f"{column} = ?" for column in changes)
        conditions = "".join(f" AND {column} = ?" for column in expect)
        keep = list(keep_repo_ids)
        prune = (
            f"DELETE FROM {HOOKS_TABLE} WHERE tenant_id = ? AND project_id = ? AND version_id = ?"
            + ("" if not keep else f" AND repo_id NOT IN ({', '.join('?' for _ in keep)})")
            + " AND EXISTS (SELECT 1 FROM changed)"
        )
        return [
            (
                f"WITH changed AS (UPDATE {VERSIONS_TABLE} SET {assignments}, rev = rev + 1 "
                f"WHERE id = ? AND tenant_id = ? AND project_id = ?{conditions} RETURNING *), "
                f"pruned AS ({prune}) "
                "SELECT row_to_json(changed) AS payload FROM changed",
                [
                    *changes.values(),
                    version_id,
                    tenant_id,
                    project_id,
                    *expect.values(),
                    tenant_id,
                    project_id,
                    version_id,
                    *keep,
                ],
            )
        ]

    def purge_project(self, tenant_id: str, project_id: str) -> dict[str, list[dict]]:
        """原子地清空一个项目的差异说明（文档与周段摘要）、对比详情记录、变更集、版本、Webhook、仓库、密钥与概览布局；
        任一语句失败整体回滚。返回被清掉的整行（按表分组）。"""
        purged = empty_purged()
        for row in self._run(self._purge_statements(tenant_id, project_id), SECRETS):
            table = TABLE_BY_NAME[row.pop("_table")]
            purged[rows_key(table)].append(row)
        return purged

    def restore_project(self, tenant_id: str, project_id: str, purged: dict[str, list[dict]]) -> None:
        """把 :meth:`purge_project` 刚返回的行逐列原样写回：同一次 ``execute()``，任一语句失败整体回滚。"""
        statements = self._restore_statements(tenant_id, project_id, purged)
        if statements:  # 没有行要写回时不建连
            self._run(statements, SECRETS)

    def _unlink_statements(
        self, tenant_id: str, project_id: str, repo_id: str, version_updates: list[dict]
    ) -> list[Statement]:
        """同一次 ``execute()`` 里的语句序列（测试可覆写以注入失败语句）。"""
        statements: list[Statement] = []
        for item in version_updates:
            version_id, changes, expect_rev = version_update_item(item)
            assignments = ", ".join(f"{column} = ?" for column in changes)
            params = [*changes.values(), version_id, tenant_id, project_id]
            if expect_rev is not None:
                params.append(expect_rev)
            statements.append(
                (
                    "WITH changed AS (UPDATE core_project_versions "
                    f"SET {assignments}, rev = rev + 1 "
                    "WHERE id = ? AND tenant_id = ? AND project_id = ?"
                    + ("" if expect_rev is None else " AND rev = ?")
                    + " RETURNING id) "
                    "SELECT row_to_json(changed) AS payload FROM changed",
                    params,
                )
            )
        statements.append(
            (
                f"DELETE FROM {HOOKS_TABLE} WHERE tenant_id = ? AND project_id = ? AND repo_id = ?",
                [tenant_id, project_id, repo_id],
            )
        )
        statements.append(
            (
                "DELETE FROM core_project_repos WHERE id = ? AND tenant_id = ? AND project_id = ?",
                [repo_id, tenant_id, project_id],
            )
        )
        return statements

    def _purge_statements(self, tenant_id: str, project_id: str) -> list[Statement]:
        """同一次 ``execute()`` 里的语句序列（测试可覆写以注入失败语句）：差异说明的文档 → 周段摘要 → 对比详情的记录
        → 变更集 → 版本 → Webhook → 仓库 → 密钥 → 键值对密文 → 布局。

        每条 ``DELETE … RETURNING *`` 带上一列表名（``_table``），读回的行才知道属于哪张表。
        """
        return [
            (
                "WITH deleted AS ("
                f"DELETE FROM {table.name} WHERE tenant_id = ? AND project_id = ? "
                f"RETURNING *, '{table.name}' AS _table"
                ") SELECT row_to_json(deleted) AS payload FROM deleted",
                [tenant_id, project_id],
            )
            for table in PURGE_ORDER
        ]

    def _restore_statements(
        self, tenant_id: str, project_id: str, purged: dict[str, list[dict]]
    ) -> list[Statement]:
        """同一次 ``execute()`` 里的语句序列（测试可覆写以注入失败语句）：布局 → 键值对密文 → 密钥 → 仓库 → Webhook → 版本
        → 变更集 → 对比详情的记录 → 周段摘要 → 差异说明的文档。

        整批先过 ``plan_restore``（作用域、列齐全），值一律走参数。
        """
        return [
            (
                f"INSERT INTO {table.name} ({', '.join(row)}) "
                f"VALUES ({', '.join('?' for _ in row)})",
                list(row.values()),
            )
            for table, row in plan_restore(tenant_id, project_id, purged)
        ]


__all__ = [
    "REPOS_TABLE",
    "SECRETS_TABLE",
    "VERSIONS_TABLE",
    "ConfigStore",
    "MemoryConfigStore",
    "PgConfigStore",
    "RestrictViolation",
    "StoreDataError",
    "StoreUnavailable",
    "UniqueConflict",
    "pg_error_fields",
    "translate_pg_error",
]
