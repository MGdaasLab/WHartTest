"""CoreProjectConfigService：项目配置（密钥 / 仓库 / 版本）的门面——装配、共享的内部方法与删除项目的清表 / 补偿。

- 全部走直写表（``store.py``），不进 pickle 快照：本服务不在 ``DatabasePersistenceManager.SERVICE_NAMES``，
  因此可以持有出站执行器、信号量与主密钥对象。
- 路由层只做三件事（权限、项目可见与归档、取 tenant_id / actor）；请求体形状在服务层的 ``_object()`` 判
  （排在子资源 404 之后）。这里按 §7.0 的顺序判定：子资源 404 → 400 校验 → 409 冲突 → 出站 → 落库。
- 线程纪律：纯存储调用走 ``_io``（绑定了 PG 才进工作线程，内存模式直接执行）；出站解析一律经
  ``remote.Outbound`` 的专用执行器（永不进 asyncio 默认执行器、不在事件循环上同步执行）；主密钥的首次确定
  （可能查库、读写密钥文件）同样在工作线程里。
- 写库前的最后一道判定都在互斥区内（``_commit``），按此刻的索引：数量上限先数后写，并发创建不能一起越过上限；版本的新建 / 编辑
  落库前复核每个锚点的仓库仍在、地址与解析锚点时一致，并与「解除关联」互斥——不会留下指向已删仓库或新地址上不存在的锚点；
  挂在版本上的行（变更集、对比详情的记录、差异说明的文档）落库前复核版本仍在（``_require_versions``）——不会留下指向已删版本的孤儿行。
- 删除项目是不该半途失败的一步：清表前先确认删除身份项目必然成功，万一仍失败就把刚清掉的行原样写回。持久化已停用的
  降级状态下删项目不再被配置表拖住（清表失败只告警、记为待清理），同名重建后的配置入口先把旧行清掉才放行。
- 各实体的公开方法按职责拆在 ``service_secrets`` / ``service_repos`` / ``service_versions`` / ``service_overview`` / ``service_hooks`` /
  ``service_changesets``（版本变更集：相对上一版，或相对显式的起始版本）/ ``service_change_docs``（版本差异说明：周段缓存、
  生成与过期判定；调模型只经路由注入的 ``OneShotGenerator``）/ ``service_sync``（版本级同步），校验辅助、入口装饰器与
  ``_Lifecycle`` 在 ``service_base``。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import httpx
from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from .. import git_refs
from ..git_refs import Advertisement, CommitDiff, OutboundPolicy, RangeChanges
from . import remote
from .remote import MESSAGES, Outbound, inline_error
from .secretbox import (
    SECRET_KEY_ENV,
    SecretBox,
    SecretKeyUnavailable,
    SecretUndecryptable,
    resolve_master_key,
    secret_aad,
)
from .service_base import (
    Recheck,
    _drain,
    _fail,
    _guarded,
    _Lifecycle,
    _load_anchors,
    _Pending,
    _unpurged,
    _utc_now,
    sort_repos,
    sort_versions,
)
from .service_change_docs import _ChangeDocsMixin
from .service_changesets import _ChangesetsMixin
from .service_commit_changes import _CommitChangesMixin
from .service_environments import _EnvironmentsMixin
from .service_hooks import _HooksMixin
from .service_metrics import _MetricsMixin
from .service_models import _ModelsMixin
from .service_overview import _OverviewMixin
from .service_repos import _ReposMixin
from .service_secrets import _SecretsMixin
from .service_sync import SyncKey, _SyncMixin
from .service_versions import _VersionsMixin
from .store import (
    ConfigStore,
    MemoryConfigStore,
    PgConfigStore,
    StoreDataError,
    StoreUnavailable,
)

logger = logging.getLogger("wharttest.project_config.service")


@dataclass
class _Index:
    """一次读到的几张表 + 派生索引（列表接口每张表至多一条查询）。``hooks`` 只在要组装版本 item 的锚点
    （``hookEnabled`` / ``hookUrl``）时读。"""

    secrets: list[dict[str, Any]] = field(default_factory=list)
    repos: list[dict[str, Any]] = field(default_factory=list)
    versions: list[dict[str, Any]] = field(default_factory=list)
    hooks: list[dict[str, Any]] = field(default_factory=list)
    secret_by_id: dict[str, dict[str, Any]] = field(init=False)
    repo_by_id: dict[str, dict[str, Any]] = field(init=False)
    ordered_repos: list[dict[str, Any]] = field(init=False)
    ordered_versions: list[dict[str, Any]] = field(init=False)
    anchored_by: dict[str, list[dict[str, Any]]] = field(init=False)
    hook_by_anchor: dict[tuple[str, str], dict[str, Any]] = field(init=False)

    def __post_init__(self) -> None:
        self.secret_by_id = {row["id"]: row for row in self.secrets}
        self.repo_by_id = {row["id"]: row for row in self.repos}
        self.ordered_repos = sort_repos(self.repos)
        self.ordered_versions = sort_versions(self.versions)
        self.anchored_by = {}
        for version in self.ordered_versions:
            for repo_id in {anchor.get("repoId") for anchor in _load_anchors(version["anchors_json"])}:
                if repo_id:
                    self.anchored_by.setdefault(repo_id, []).append(version)
        self.hook_by_anchor = {(row["version_id"], row["repo_id"]): row for row in self.hooks}


class CoreProjectConfigService(
    _SecretsMixin,
    _ModelsMixin,
    _EnvironmentsMixin,
    _ReposMixin,
    _VersionsMixin,
    _OverviewMixin,
    _MetricsMixin,
    _HooksMixin,
    _ChangesetsMixin,
    _CommitChangesMixin,
    _ChangeDocsMixin,
    _SyncMixin,
):
    """L1 核心服务：项目密钥 / 仓库 / 版本与项目概览的汇总、布局、版本 Webhook 同步、版本变更集与版本差异说明。
    不进 pickle 快照；出站纪律与熔断见 ``remote.py``。"""

    def __init__(
        self,
        *,
        store: ConfigStore | None = None,
        secret_box: SecretBox | None = None,
        resolver: Callable[..., Advertisement] | None = None,
        fetcher: Callable[..., RangeChanges] | None = None,
        commit_differ: Callable[..., CommitDiff] | None = None,
        policy: OutboundPolicy | None = None,
        transport: httpx.Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._store: ConfigStore = store if store is not None else MemoryConfigStore()
        self._store_injected = store is not None
        self._policy_injected = policy is not None
        self._pg = False
        self._secret_box = secret_box if secret_box is not None else SecretBox()
        self._now = now
        # 出站前复核（``_credentials``）是闭包：在工作线程里现读 ``self._store`` 与 ``self._secret_box``，
        # 所以绑定持久化换了 store 之后不需要再向执行器重绑。
        self._outbound = Outbound(
            credentials=self._credentials,
            resolver=resolver if resolver is not None else git_refs.resolve,
            fetcher=fetcher,
            commit_differ=commit_differ,
            policy=policy,
            transport=transport,
            clock=clock,
        )
        # 同步在途的登记（键见 ``service_sync._sync_key``）：(tenant_id, project_id, "version:" + version_id, 仓库 id)。
        # 仓库 id 为空 = 手动同步（整个版本）；非空 = Webhook 只同步这一个仓库。范围重叠 → sync_in_progress。
        self._syncing: set[SyncKey] = set()
        # Webhook 触发、已排队或正在跑的后台同步（同样的键，仓库键）：排在 ``_syncing`` 之前就登记，同一个仓库再来
        # 的 Webhook 不重复排队；任务结束（含异常）才注销。同版本里别的仓库在途不影响（各自的键）。
        self._hook_syncing: set[SyncKey] = set()
        self._background: set[asyncio.Task[None]] = set()
        # 与项目删除的互斥、在途的写库请求（见 _Lifecycle）。
        self._lifecycle = _Lifecycle()
        # 「待清理」(tenant_id, project_id)：持久化已停用的降级状态下删项目时配置表没清成。只在进程内存里，
        # 不进快照；该项目 id（同名重建）的任何配置读写入口都先把它清掉（见 _settle）。
        self._pending_purges: set[tuple[str, str]] = set()
        # 在途的文档生成（差异说明）：键 = (tenant_id, project_id, 起始版本, 版本, 语言) → 先到的请求交结果的 Future。
        # 同一对版本 × 语言的并发生成只调一遍模型、后到的等同一份结果（见 ``service_change_docs``）；只在进程内存里、
        # 不进快照。Future 绑定事件循环：换了一个循环（同一个应用进出多次）就作废重来。
        self._doc_inflight: dict[tuple[str, str, str, str, str], asyncio.Future[dict[str, Any]]] = {}
        self._doc_loop: asyncio.AbstractEventLoop | None = None
        # 单提交改动的进程内缓存（键见 service_commit_changes）：内容不可变，LRU 有界，重启即空、不进快照。
        self._commit_diff_cache: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()
        # 绑定的持久化管理器（bind_persistence）：删除项目时现读它的 enabled / memory_only 判定降级状态。
        self._persistence: Any = None
        # 可选旁路事件监听器（供主动唤醒订阅 repo_sync / version_changeset，零强耦合）。
        self._event_listener: Callable[[str, dict[str, Any]], None] | None = None

    def set_event_listener(
        self, listener: Callable[[str, dict[str, Any]], None] | None
    ) -> None:
        self._event_listener = listener

    def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        listener = self._event_listener
        if listener is None:
            return
        try:
            listener(event_type, payload)
        except Exception as exc:  # noqa: BLE001 - 旁路监听异常绝不干扰仓库/版本主流程
            logger.warning("项目配置旁路事件回调异常（event=%s, err=%s）", event_type, exc)

    # ------------------------------------------------------------------
    # 装配 / 生命周期
    # ------------------------------------------------------------------
    def bind_persistence(self, manager: Any) -> None:
        """绑定持久化（启动期在 ``PlatformRuntime`` 里调用一次；同步、不做 IO）。

        ① 未注入 store → 按 ``manager.memory_only`` / ``manager.dsn`` 选内存或 PG；
        ② 未注入 policy → ``OutboundPolicy.from_env()`` 求值一次并缓存，之后不再读环境变量；
        ③ 向 SecretBox（即使是被注入的那个）登记主密钥来源，四项都在此刻取值
           （首次加解密时才求值，且只在工作线程里）。
        ④ 记住这个管理器：删除项目时现读它的 ``enabled`` / ``memory_only`` 判定「持久化已停用」的降级状态（``_degraded``）。
        """
        self._persistence = manager
        dsn = getattr(manager, "dsn", None)
        memory_only = bool(getattr(manager, "memory_only", False))
        if memory_only or not isinstance(dsn, str) or not dsn:
            dsn, self._pg = None, False
        else:
            self._pg = True
        if not self._store_injected:
            self._store = MemoryConfigStore() if dsn is None else PgConfigStore(dsn)
        self._outbound.bind(policy=None if self._policy_injected else OutboundPolicy.from_env())
        data_dir = resolve_default_data_directory()
        env_value = os.environ.get(SECRET_KEY_ENV)
        store = self._store
        self._secret_box.bind(
            lambda: resolve_master_key(
                data_dir=data_dir,
                memory_only=memory_only,
                # 四张密文表都空才敢在密钥文件丢失时生成新钥：只有键值对 / 数据库凭据 / 项目私有模型密文的环境同样不能静默换钥。
                table_empty=lambda: (
                    store.count_secrets() == 0
                    and store.count_secret_kvs() == 0
                    and store.count_secret_dbs() == 0
                    and store.count_encrypted_models() == 0
                ),
                env_value=env_value,
            )
        )

    def reset(self) -> None:
        """清内存态与熔断 / 冷却 / 在途记录 / 待清理标记（``reset_to_clean_state`` 用）；PG 表数据不受影响。
        仍在跑的 Webhook 后台任务不取消：它们醒来后读到的是空表，按仓库已解除静默丢弃。在途的文档生成登记一并清掉：
        仍在跑的那次生成照常结束（它的等待方照样拿到结果），只是此后同一对不再与它去重。"""
        self._outbound.reset()
        self._syncing.clear()
        self._hook_syncing.clear()
        self._lifecycle.reset()
        self._pending_purges.clear()
        self._doc_inflight.clear()
        self._doc_loop = None
        self._commit_diff_cache.clear()
        if isinstance(self._store, MemoryConfigStore):
            self._store.reset()

    def status(self) -> dict[str, Any]:
        """``/api/health`` 的 ``projectConfig``：只读已缓存的状态，不触发主密钥确定、不做 IO。"""
        source = self._secret_box.source()
        kid = self._secret_box.kid if source != "pending" else ""
        return {
            "backend": "postgresql" if self._pg else "memory",
            "secretKeySource": source,
            "secretKeyId": kid or None,
        }

    @property
    def secret_box(self) -> SecretBox:
        """本服务持有的 ``SecretBox``（主密钥已按部署绑定）：供部署内的密钥派生（每插件密封密钥）。"""
        return self._secret_box

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    async def _io(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """纯存储调用：绑定了 PG 才进工作线程（每次操作都要建连），内存模式直接执行。"""
        if self._pg:
            return await asyncio.to_thread(fn, *args, **kwargs)
        return fn(*args, **kwargs)

    async def _kid(self) -> str:
        """当前主密钥的 kid；首次访问才确定主密钥（可能查库、读写密钥文件），所以经 ``_io``。"""
        return await self._io(lambda: self._secret_box.kid)

    def _today(self) -> date:
        current = self._now()
        return (current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)).date()

    def _stamp(self) -> str:
        return self._now().isoformat()

    def _credentials(
        self, tenant_id: str, project_id: str, target: remote.Target
    ) -> tuple[str, str] | remote.Outcome:
        """出站前复核（``remote.CredentialLookup``；在专用执行器的工作线程里、每次出站前调用）——这才是安全边界：
        令牌只会被发往与密钥 origin 三元组完全相同的仓库地址，写入时的校验只是为了给出友好报错。

        主密钥 missing / invalid → 任何出站路径都不可用（``SecretKeyUnavailable``，绝不回退，整单 503）；
        密钥已不存在 → 404；origin 不等 → 行内 ``secret_origin_mismatch``、令牌不发出；解不开 → 行内
        ``secret_undecryptable``。不带密钥的仓库只过主密钥这一道。返回 ``(username, secret)`` 交给解析器。
        """
        if not self._secret_box.kid:
            raise SecretKeyUnavailable("主密钥不可用")
        username = secret = ""
        if target.secret_id is not None:
            row = self._store.get_secret(tenant_id, project_id, target.secret_id)
            if row is None:
                raise ServiceError(
                    "secret_not_found",
                    str(MESSAGES["secret_not_found"]),
                    data={"field": "secretId"},
                    http_status=404,
                )
            if row["origin"] != target.origin:
                return remote.Outcome(error=inline_error("secret_origin_mismatch"))
            try:
                secret = self._secret_box.decrypt(
                    row["secret_enc"], aad=secret_aad(tenant_id, project_id, row["id"])
                )
            except SecretUndecryptable:
                return remote.Outcome(error=inline_error("secret_undecryptable"))
            username = row["username"]
        return username, secret

    async def _index(
        self,
        tenant_id: str,
        project_id: str,
        *,
        secrets: bool = True,
        repos: bool = True,
        versions: bool = True,
        hooks: bool = False,
    ) -> _Index:
        """读需要的表；每张表一条查询。``hooks`` 只有要组装版本 item 的锚点（``hookEnabled`` / ``hookUrl``）的入口才读。"""
        secret_rows = await self._io(self._store.list_secrets, tenant_id, project_id) if secrets else []
        repo_rows = await self._io(self._store.list_repos, tenant_id, project_id) if repos else []
        version_rows = await self._io(self._store.list_versions, tenant_id, project_id) if versions else []
        hook_rows = await self._io(self._store.list_hooks, tenant_id, project_id) if hooks else []
        return _Index(secrets=secret_rows, repos=repo_rows, versions=version_rows, hooks=hook_rows)

    async def _commit(
        self,
        pending: _Pending,
        recheck: Recheck | None,
        write: Callable[[], Awaitable[Any]],
        *,
        limit: tuple[str, int, str] | None = None,
        guard: Callable[[], Awaitable[None]] | None = None,
    ) -> Any:
        """写库，与删除项目 / 解除关联互斥：登记之后项目被删除过、或此刻已不可写 → 404 / 400，一行不写。

        ``limit`` 是 ``(表, 上限, 错误码)``（表是 ``list_<表>`` 的那一段）：数量上限在这里再判一次。入口那次只是尽早失败
        （仓库 / 版本还要出站），这一次才作数——先数后写在同一把锁内，并发的 N + 1 个创建不可能一起越过上限。
        ``guard`` 是另一道只在互斥区内做的判定（数据库兜不住的不变量，如密钥名称跨两张表唯一），同样过了才调 ``write()``。
        """
        async with self._lifecycle.exclusive():
            self._lifecycle.check(pending)
            if recheck is not None:
                recheck()
            if limit is not None:
                await self._within_limit(*pending.key, *limit)
            if guard is not None:
                await guard()
            return await write()

    async def _within_limit(self, tenant_id: str, project_id: str, table: str, maximum: int, code: str) -> None:
        """互斥区内的数量上限判定（``_commit`` 用）。"""
        rows = await self._io(getattr(self._store, f"list_{table}"), tenant_id, project_id)
        if len(rows) >= maximum:
            raise _fail(code)

    async def _anchors_linked(
        self, tenant_id: str, project_id: str, inputs: list[dict[str, Any]], resolved_on: dict[str, str]
    ) -> dict[str, dict[str, Any]]:
        """互斥区内的复核：每个锚点的仓库此刻仍在且属于本项目，否则 404 ``repo_not_found``（``data.field = anchors``）；
        仓库此刻的地址与入口解析锚点时用的地址（``resolved_on``，``repoId → url``）不同 → 409 ``repo_address_changed``。
        一行不写，由调用方重试。入口判定之后、落库之前，仓库可能已被解除关联（解除关联只改它当时读到的版本）或改了地址
        （改地址的守卫按它落库时的索引判定，看不到还在解析里的这次落库；锚点的 ref / sha 是在旧地址上解析出来的）。"""
        repo_by_id = {repo["id"]: repo for repo in await self._io(self._store.list_repos, tenant_id, project_id)}
        for item in inputs:
            repo = repo_by_id.get(item["repoId"])
            if repo is None:
                raise _fail("repo_not_found", data={"field": "anchors"}, http_status=404)
            if repo["url"] != resolved_on.get(item["repoId"]):
                raise _fail("repo_address_changed", http_status=409)
        return repo_by_id

    async def _require_versions(self, tenant_id: str, project_id: str, *version_ids: str) -> None:
        """互斥区内的复核（``_commit`` 的 ``guard``）：这些版本此刻都还在，否则 404 ``version_not_found``，一行不写。

        挂在版本上的行（变更集、对比详情的记录、差异说明的文档）写入之前都要过这一道：它们可能在一次几十秒到几分钟的
        取数 / 生成之后才落库，期间版本可能已被删除，而级联清理只覆盖删除那一刻已经在表里的行、这些表对版本表又没有外键——
        不在落库前按此刻的版本表复核，这一行就成了指向已删版本的孤儿行（WHTEST-711 / WHTEST-712）。复核与写入同在互斥区内，
        ``delete_version`` 也进这段互斥（``service_versions``），删除才插不进「复核之后、写入之前」。"""
        rows = await self._io(self._store.list_versions, tenant_id, project_id)
        if not set(version_ids) <= {row["id"] for row in rows}:
            raise _fail("version_not_found", http_status=404)

    async def _settle(self, tenant_id: str, project_id: str) -> None:
        """入口闸：这个项目带着「待清理」标记（降级状态下删项目时配置表没清成）→ 先把旧项目的行清掉，清成功才摘标记；
        清表仍不可用 → ``StoreUnavailable``（``_guarded`` 转 503），请求不进正文。"""
        key = (tenant_id, project_id)
        if key not in self._pending_purges:
            return
        async with self._lifecycle.exclusive():
            if key in self._pending_purges:
                await self._io(self._store.purge_project, tenant_id, project_id)
                self._pending_purges.discard(key)

    def _degraded(self) -> bool:
        """持久化已停用的降级状态：配置了 PG、``enabled`` 为 False（启动时不可达，或运行中落盘失败），且不是显式内存模式。
        这种状态下任何写入重启都会丢，删除项目不再被配置表拖住（见 :meth:`purge_project`）。"""
        manager = self._persistence
        return (
            self._pg
            and manager is not None
            and not getattr(manager, "memory_only", True)
            and not getattr(manager, "enabled", True)
        )

    # ------------------------------------------------------------------
    # 与项目生命周期的衔接
    # ------------------------------------------------------------------
    @_guarded
    async def purge_project(
        self,
        tenant_id: str,
        project_id: str,
        *,
        ensure: Callable[[], Any] | None = None,
        forget: Callable[[], Any] | None = None,
    ) -> Any:
        """清空一个项目的版本、仓库、密钥与概览布局（同一次 execute，任一失败整体回滚 → 503，项目保持不变）。

        给了 ``forget``（路由用它从 identity 删除项目）就在同一互斥区内接着调用并原样返回它的结果：清表与删除
        项目之间写不进任何行——并发的创建要么先于清表落库（一并清掉），要么在互斥区内复查到项目已删（404）。
        删除成功后，这个项目登记在途的请求全部作废。

        「校验项目存在 → 清表 → 删除身份项目」是不该半途失败的一步：

        - ``ensure``（路由传入与 ``forget`` 同一套可见性 / 租户判定）在互斥区内、清表之前调用：项目此刻已不在 → 404，
          一行不清。先确认删除身份项目必然成功，再动配置。
        - 万一 ``forget`` 仍失败，刚清掉的行原样写回（补偿），绝不让项目在、配置没了：抛出的是 ``ServiceError``
          且已写回时原样返回它的码，其余一律 503 ``project_delete_failed``（``data.configRestored`` 说明写回是否成功）。
        - 请求在清表途中被取消：这一步照常走完（PG 下清表在工作线程里，取消拦不住它），互斥区等它结束才放开。
        - 持久化已停用的降级状态（``_degraded``）下清表不可用不再拦住删除：只告警、记为待清理，项目照常删除，响应
          标注 ``configPurged: false``；此后该项目 id（同名重建）的配置读写入口先处理标记（``_settle``）。
          持久化正常、显式内存模式、或清表遇到数据级错误时保持 503、项目不动。
        """
        async with self._lifecycle.exclusive():
            if forget is not None and ensure is not None:
                ensure()
            step = asyncio.ensure_future(self._purge_step(tenant_id, project_id, forget))
            try:
                return await asyncio.shield(step)
            except asyncio.CancelledError:
                await _drain(step)
                raise

    async def _purge_step(
        self, tenant_id: str, project_id: str, forget: Callable[[], Any] | None
    ) -> Any:
        """「清表 → 删除身份项目 → 作废在途请求」这一步的正文（互斥区内、被 :meth:`purge_project` 的调用方护住取消）。"""
        key = (tenant_id, project_id)
        try:
            purged = await self._io(self._store.purge_project, tenant_id, project_id)
        except StoreUnavailable:
            if forget is None or not self._degraded():
                raise  # _guarded → 503 project_config_unavailable；项目保持不变
            logger.warning(
                "持久化已停用：项目 %s 的版本 / 仓库 / 密钥没能清掉（将记为待清理），项目照常删除", project_id
            )
            try:
                result = forget()  # 失败时行没清、项目也没删：什么都没变
            except Exception as exc:
                if not isinstance(exc, ServiceError):
                    raise _fail("project_delete_failed", http_status=503) from exc
                raise
            # 项目真的从 identity 删掉之后才记「待清理」：forget 失败时项目还在，这些行仍属于它
            self._pending_purges.add(key)
            self._lifecycle.forget(tenant_id, project_id)
            return _unpurged(result)
        except StoreDataError as exc:  # 含 UniqueConflict / RestrictViolation：不是「存储不可用」，任何状态下都 503
            logger.warning("清空项目配置遇到数据级错误（%s）", type(exc).__name__)
            raise _fail("project_config_unavailable", http_status=503) from None
        self._pending_purges.discard(key)  # 行已经清掉，不再需要待清理
        if forget is None:
            return None
        try:
            result = forget()  # 事件循环线程上：identity 的字典不是线程安全的
        except BaseException as exc:
            restored = await self._compensate(tenant_id, project_id, purged)
            if not isinstance(exc, Exception):  # 取消 / 中断：补偿后原样上抛
                raise
            logger.error(
                "从 identity 删除项目失败（%s），刚清掉的版本 / 仓库 / 密钥%s：project=%s",
                type(exc).__name__,
                "已原样写回" if restored else "未能写回",
                project_id,
            )
            if isinstance(exc, ServiceError) and restored:
                raise
            raise _fail("project_delete_failed", data={"configRestored": restored}, http_status=503) from exc
        self._lifecycle.forget(tenant_id, project_id)
        return result

    async def _compensate(self, tenant_id: str, project_id: str, purged: dict[str, list[dict[str, Any]]]) -> bool:
        """把刚清掉的行原样写回。写不回去只记 ERROR 并返回 False（调用方据此给出明确的错误码）；这一步自己不再抛。"""
        try:
            await self._io(self._store.restore_project, tenant_id, project_id, purged)
        except Exception as exc:  # noqa: BLE001 - 结论由调用方给出，不能让补偿失败盖过它
            logger.error(
                "删除项目失败后写回版本 / 仓库 / 密钥也失败了（%s）：project=%s", type(exc).__name__, project_id
            )
            return False
        return True
