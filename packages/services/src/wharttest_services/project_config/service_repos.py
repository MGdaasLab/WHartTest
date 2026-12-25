"""代码仓库（``/repos``）的服务规则：入参校验、wire item 与 list / create / update / delete / refs / commits
（design-v2 §2.2、§2.4、§4.2、§6.5、§7.2）。

本模块是 :class:`CoreProjectConfigService` 的仓库这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_commit`` / ``_settle`` / ``_index`` …）、校验辅助与入口装饰器在 ``service`` / ``service_base``。

- 保存即解析：创建与「改地址 / 凭据」的编辑都会出站一次，拿到通告才落库；解析失败整单失败、不落库。
- 令牌只会发往与密钥 origin 三元组完全相同的仓库地址：出站前由 ``Outbound`` 重新读取密钥并复核
  （门面的 ``_credentials``），本模块只构造 ``Target``，不碰密钥值。
- 跨表的不变量在互斥区内按此刻的索引复核（``_commit``）：关联 / 编辑仓库落库前复核所绑定密钥的 origin 与入口一致
  （出站解析期间它可能被改了 origin）；改地址的锚点守卫也在这里做——按入口快照判定看不到解析期间刚落库的版本。
  版本落库的那一侧（``service_versions``）同样在互斥区内复核仓库地址没变，两侧谁后落库谁看到先落库的结果；编辑仓库
  要重新解析时（换凭据）落库前同样复核地址没变（409 ``repo_address_changed``），查重只查本次真正要写的列。
- 同步回写按 CAS（``_write_sync``）：仓库被并发改了地址 / 凭据就丢弃本次结果，锚点也不推进。
  同步入口在版本级（``service_sync.sync_version``，手动与 Webhook 都走它）；仓库级的 ``sync_repo`` 已随
  仓库 Webhook 一起删除。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from .. import git_refs
from ..git_refs import Advertisement, UrlValidationError
from . import remote
from .remote import Outcome, target_for
from .service_base import (
    _F_COMMIT_PAGE,
    _F_DESCRIPTION,
    _F_NAME,
    _F_REF,
    _F_SECRET_ID,
    _F_URL,
    _REF_FORBIDDEN,
    Actor,
    Recheck,
    _dump_anchors,
    _fail,
    _Field,
    _guarded,
    _invalid,
    _Lifecycle,
    _load_anchors,
    _object,
    _row_id,
    _settled,
    _text,
    sort_repos,
    sort_versions,
)
from .store import ConfigStore, RestrictViolation

if TYPE_CHECKING:
    from .service import _Index

MAX_REPOS = 50  # 每项目仓库上限
MAX_SUGGESTIONS = 500  # /repos/refs 的分支 / 标签建议各最多这么多条
MAX_COMMIT_PAGE = 100  # /repos/commits 一页的条数上限
MAX_COMMIT_OFFSET = 950  # /repos/commits 的 offset 上限（offset + limit ≤ git_refs.MAX_COMMIT_DEPTH）
# 同步回写撞 rev 后重读时，仓库的这两列变了就丢弃本次解析结果（解析是在入口那对地址 / 凭据上做的）。
_REPO_IDENTITY = ("url", "secret_id")


# ----------------------------------------------------------------------
# 入参校验
# ----------------------------------------------------------------------


def _url_input(value: Any) -> git_refs.NormalizedRepoUrl:
    if not isinstance(value, str):
        raise _invalid(_F_URL)
    try:
        return git_refs.normalize_repo_url(value)
    except UrlValidationError as exc:
        data = {"field": "url", "reason": exc.reason} if exc.reason else {"field": "url"}
        raise _fail(exc.code, data=data, message=exc.message) from None


def _check_ref_name(name: str, spec: _Field) -> str:
    """git check-ref-format 的硬规则（单段名同样适用）；不合格即 400，不出站。"""
    if (
        not name
        or name == "@"
        or name.startswith(("/", "."))
        or name.endswith(("/", ".", ".lock"))
        or ".." in name
        or "@{" in name
        or "//" in name
        or any(ch in _REF_FORBIDDEN or ord(ch) < 0x20 for ch in name)
        or any(part.startswith(".") or part.endswith(".lock") for part in name.split("/"))
    ):
        raise _invalid(spec)
    return name


def _ref_query(value: Any) -> str:
    """``/repos/commits`` 的引用：短名或完整名。规则与 ``service_versions`` 的 ``_ref_input`` 相同，但不从那个模块
    import（它 import 了本模块，会成环）：``refs/heads/<x>`` 归一成短名后校验，``refs/tags/<x>`` 原样保留并校验
    （解析时同名分支与标签并存取分支），其它 ``refs/`` 开头 400，短名直接校验。"""
    text = _text(value, _F_REF, required=True)
    if text.startswith(git_refs.HEADS):
        return _check_ref_name(text[len(git_refs.HEADS) :], _F_REF)
    if text.startswith(git_refs.TAGS):
        _check_ref_name(text[len(git_refs.TAGS) :], _F_REF)
        return text
    if text.startswith("refs/"):
        raise _invalid(_F_REF)
    return _check_ref_name(text, _F_REF)


def _commit_page(offset: Any, limit: Any) -> tuple[int, int]:
    """/repos/commits 的分页参数：``offset`` 0–950、``limit`` 1–100，且窗口整体不越过协议层的 deepen 上限。
    不是整数（``bool`` 不算）或越界 → 400 ``invalid_commit_page``（``data.field = "offset"``）。"""
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or not 0 <= offset <= MAX_COMMIT_OFFSET
        or isinstance(limit, bool)
        or not isinstance(limit, int)
        or not 1 <= limit <= MAX_COMMIT_PAGE
        or offset + limit > git_refs.MAX_COMMIT_DEPTH
    ):
        raise _invalid(_F_COMMIT_PAGE)
    return offset, limit


def _to_bool(value: Any) -> bool:
    """请求体里的可选布尔开关（``refresh``）：只有真布尔为真，其余（缺省 / 非布尔）一律按 False——
    与本模块「未知键被忽略」的口径一致，不给错误类型单独开码。"""
    return isinstance(value, bool) and value


def _remote_head(advertisement: Advertisement) -> tuple[str | None, str | None]:
    """远端 HEAD 的实时值：``(HEAD 所指分支的短名, 它的顶端提交)``。HEAD 不指向分支（detached / 空仓库）→
    ``(None, None)``；只看通告、不读仓库行。``/repos/refs`` 行的默认引用取它。

    分支名来自远端自己的 symref，没有可校验的输入：HEAD 指向的分支不在通告里时给不出引用顶端，提交为
    ``None``（``/repos/refs`` 行仍 ``ok``——通告到了就是成功，不替用户报「引用不存在」）。"""
    branch = advertisement.default_branch
    if branch is None:
        return None, None
    found = advertisement.resolve(f"{git_refs.HEADS}{branch}")
    return branch, found[1] if found is not None else None


def _ref_commits(advertisement: Advertisement, branches: list[str], tags: list[str]) -> list[dict[str, str]]:
    """``/repos/refs`` 行里的 ``commits``：建议里每个引用的完整名与它在远端的当前提交（附注标签取剥离后的提交，与锚点解析同一规则），
    分支在前、各自字典序。新建 / 编辑弹窗的「当前提交」列按所选引用从这里取——行上的 ``sha`` 只对应 HEAD 那一个引用。"""
    tips = [(f"{git_refs.HEADS}{name}", advertisement.resolve(f"{git_refs.HEADS}{name}")) for name in branches]
    tips += [(f"{git_refs.TAGS}{name}", advertisement.resolve(f"{git_refs.TAGS}{name}")) for name in tags]
    return [{"ref": ref, "sha": found[1]} for ref, found in tips if found is not None]


def _outcome_failure(error: dict[str, Any]) -> ServiceError:
    """关联 / 编辑仓库时解析失败：整单失败、不落库。"""
    code = str(error.get("code") or "remote_unreachable")
    message = str(error.get("message") or "")
    data = error.get("data")
    if code == "remote_busy":
        return _fail(code, data=data, http_status=503, message=message)
    if code.startswith("remote_") or code == "secret_undecryptable":
        return _fail(code, data=data, http_status=502, message=message)
    return _fail(code, data=data, message=message)


def _sync_error(text: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(text) if isinstance(text, str) and text else None
    except ValueError:
        return None
    if not isinstance(value, dict) or not value.get("code"):
        return None
    error: dict[str, Any] = {"code": str(value["code"]), "message": str(value.get("message") or "")}
    if isinstance(value.get("data"), dict) and value["data"]:
        error["data"] = value["data"]
    return error


@dataclass(frozen=True)
class _RepoPlan:
    """关联 / 编辑仓库时部分合并后的候选值。"""

    url: str
    name: str
    description: str
    secret_id: str | None
    resolve: bool  # url / secretId 相对原值有变化，要重新解析
    url_changed: bool


def _check_secret_origin(
    secret_by_id: dict[str, dict[str, Any]], url: str, secret_id: str | None
) -> None:
    """仓库绑定的密钥必须存在（404 ``secret_not_found``，``data.field = secretId``），且 origin 与仓库地址的三元组一致
    （400 ``secret_origin_mismatch``）。入口校验与互斥区内的落库前复核是同一道判定、同一个错误码。"""
    if secret_id is None:
        return
    secret = secret_by_id.get(secret_id)
    if secret is None:
        raise _fail("secret_not_found", data={"field": "secretId"}, http_status=404)
    if secret["origin"] != git_refs.normalize_repo_url(url).origin:
        raise _fail("secret_origin_mismatch")


def _repo_plan(
    body: dict[str, Any], row: dict[str, Any] | None, secret_by_id: dict[str, dict[str, Any]]
) -> _RepoPlan:
    """按 §7.0 的顺序：子资源（secretId）404 → 字段 400 → origin 不一致 400。上限与冲突由调用方接着判。"""
    creating = row is None
    if "secretId" in body:
        secret_id = body["secretId"]
        if secret_id is not None and (not isinstance(secret_id, str) or not secret_id):
            raise _invalid(_F_SECRET_ID)
    else:
        secret_id = None if creating else row["secret_id"]
    if secret_id and secret_id not in secret_by_id:
        raise _fail("secret_not_found", data={"field": "secretId"}, http_status=404)

    if creating or "url" in body:
        parts = _url_input(body.get("url"))
        url = parts.url
    else:
        parts, url = None, row["url"]
    # 改地址后 origin 变了而 secretId 缺省：沿用原密钥，命中不一致。不静默摘除。
    _check_secret_origin(secret_by_id, url, secret_id)
    if "name" in body:
        name = _text(body["name"], _F_NAME, required=True)
    elif not creating:
        name = row["name"]
    elif parts is not None and parts.name_hint:
        name = _text(parts.name_hint, _F_NAME, required=True)  # 推导值同样受 1–64 码点约束（§2.2）
    else:
        raise _fail(
            "repo_url_invalid",
            data={"field": "url", "reason": "empty_name"},
            message=git_refs.URL_INVALID_REASONS["empty_name"],
        )
    if "description" in body:
        description = _text(body["description"], _F_DESCRIPTION)
    else:
        description = "" if creating else row["description"]
    if creating:
        resolve = url_changed = True
    else:
        # ``defaultBranch`` 已随默认分支一起下线：请求里传了也忽略，不触发重新解析。
        resolve = url != row["url"] or (secret_id or None) != row["secret_id"]
        url_changed = url != row["url"]
    return _RepoPlan(url, name, description, secret_id, resolve, url_changed)


def _repo_conflicts(
    plan: _RepoPlan,
    row: dict[str, Any] | None,
    repos: list[dict[str, Any]],
    *,
    columns: tuple[str, ...] = ("url", "name"),
) -> None:
    """按规范化 URL 与不分大小写的名称查重（409）；改地址不自动改名。

    ``columns`` 限定查哪几列：互斥区内重查时只查本次真正要写的列——没改的那一列即使此刻与别的仓库重复，也不是这次写入
    造成的（表上的唯一索引另有兜底），不能拿入口快照里那一列的旧值去报冲突。"""
    for other in repos:
        if row is not None and other["id"] == row["id"]:
            continue
        if "url" in columns and other["url"] == plan.url:
            raise _fail("repo_url_conflict", http_status=409)
        if "name" in columns and other["name"].lower() == plan.name.lower():
            raise _fail("repo_name_conflict", http_status=409)


class _ReposMixin:
    """仓库的七个公开方法与同步回写。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；
    下面几行只是注解，不起赋值作用。"""

    _store: ConfigStore
    _outbound: remote.Outbound
    _lifecycle: _Lifecycle
    _syncing: set[tuple[str, str, str, str]]

    async def _resolve_one(self, tenant_id: str, project_id: str, target: remote.Target) -> Advertisement:
        """单个候选地址的解析（关联 / 编辑仓库）：失败即整单失败，不落库。"""
        outcomes = await self._outbound.resolve_batch(tenant_id, project_id, [target], budget_s=None)
        outcome = outcomes[target.key]
        if not outcome.ok:
            raise _outcome_failure(outcome.error or {})
        assert outcome.advertisement is not None
        return outcome.advertisement

    async def _write_sync(
        self, tenant_id: str, project_id: str, snapshot: dict[str, Any], outcome: Outcome
    ) -> tuple[dict[str, Any] | None, bool]:
        """把一次解析结果按 CAS 写回仓库行（§4.2），返回 ``(仓库当前的行, 本次结果是否写入)``。

        解析成功（含通告为空的空仓库）按成功写 ``sync_status`` / ``synced_at``；``head_sha`` 不再有「默认分支的最新提交」
        这个含义，成功时写 ``None``（列保留）。仓库被并发改了地址 / 凭据，或重试 ``remote.CAS_RETRIES`` 次仍撞 rev，
        就丢弃本次结果（第二个值为 ``False``，第一个是它当前的行；仓库已不存在为 ``None``）——调用方据此不推进锚点。
        """
        error = outcome.error
        stamp = self._stamp()
        current = snapshot
        for _ in range(remote.CAS_RETRIES):
            if error is None:
                changes = {
                    "head_sha": None,
                    "sync_status": "ok",
                    "sync_error_json": "",
                    "synced_at": stamp,
                    "updated_at": stamp,
                }
            else:
                changes = {
                    "sync_status": "failed",
                    "sync_error_json": json.dumps(error, ensure_ascii=False),
                    "updated_at": stamp,
                }
            updated = await self._io(
                self._store.update_repo,
                tenant_id,
                project_id,
                snapshot["id"],
                changes,
                expect_rev=current["rev"],
            )
            if updated is not None:
                return updated, True
            current = await self._io(self._store.get_repo, tenant_id, project_id, snapshot["id"])
            if current is None or any(current[col] != snapshot[col] for col in _REPO_IDENTITY):
                return current, False
        return current, False

    def _repo_item(self, row: dict[str, Any], index: _Index) -> dict[str, Any]:
        secret = index.secret_by_id.get(row["secret_id"] or "")
        return {
            "id": row["id"],
            "url": row["url"],
            "name": row["name"],
            "description": row["description"],
            "credential": (
                {"id": secret["id"], "name": secret["name"], "username": secret["username"]}
                if secret is not None
                else None
            ),
            "syncStatus": row["sync_status"],
            "syncError": _sync_error(row["sync_error_json"]),
            "syncedAt": row["synced_at"],
            "anchoredBy": [
                {"versionId": version["id"], "versionName": version["name"], "status": version["status"]}
                for version in index.anchored_by.get(row["id"], [])
            ],
            "createdBy": row["created_by"],
            "createdByName": row["created_by_name"],
            "createdAt": row["created_at"],
            "updatedBy": row["updated_by"],
            "updatedByName": row["updated_by_name"],
            "updatedAt": row["updated_at"],
        }

    @_guarded
    @_settled
    async def list_repos(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        index = await self._index(tenant_id, project_id)
        return [self._repo_item(repo, index) for repo in index.ordered_repos]

    @_guarded
    @_settled
    async def create_repo(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        """保存即解析：校验 → 出站 → 成功才落库（同时写入本次解析结果）。"""
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            body = _object(body)
            index = await self._index(tenant_id, project_id, versions=False)
            self._lifecycle.check(pending)  # 读表期间项目被删：报项目，不让凭据 / 冲突判定抢在前面
            plan = _repo_plan(body, None, index.secret_by_id)
            if len(index.repos) >= MAX_REPOS:
                raise _fail("repo_limit_reached")
            _repo_conflicts(plan, None, index.repos)
            # 出站解析一次：失败抛错、不落库；通告本身不再产出落库值（没有默认分支可写）
            await self._resolve_one(tenant_id, project_id, target_for("new", plan.url, plan.secret_id))
            stamp = self._stamp()
            values = {
                "id": f"repo-{uuid4().hex}",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "url": plan.url,
                "name": plan.name,
                "description": plan.description,
                "default_branch": "",  # 列是 NOT NULL 且无迁移通道：不再有默认分支，新建写空串
                "secret_id": plan.secret_id,
                "head_sha": None,  # 列保留但不再有含义
                "sync_status": "ok",
                "sync_error_json": "",
                "synced_at": stamp,
                "created_by": actor[0],
                "created_by_name": actor[1],
                "created_at": stamp,
                "updated_by": actor[0],
                "updated_by_name": actor[1],
                "updated_at": stamp,
            }

            async def land() -> dict[str, Any]:
                # 落库前在互斥区内复核所绑定的密钥：出站解析期间它可能被改了 origin（还没有仓库引用它时允许改）
                # ——按入口同一个错误码拒绝，不存下 origin 对不上的引用
                secrets = await self._index(tenant_id, project_id, repos=False, versions=False)
                _check_secret_origin(secrets.secret_by_id, plan.url, plan.secret_id)
                return await self._io(self._store.insert_repo, values)

            try:
                row = await self._commit(
                    pending, recheck, land, limit=("repos", MAX_REPOS, "repo_limit_reached")
                )
            except RestrictViolation:  # 复核之后、写库之前密钥被删（删除与本落库同在互斥区内，这是兜底）
                raise _fail("secret_not_found", data={"field": "secretId"}, http_status=404) from None
            return self._repo_item(row, index)
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def update_repo(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        repo_id: str,
        body: Any,
    ) -> dict[str, Any]:
        """编辑仓库（部分合并）。出站解析在互斥区外；落库走 ``_commit``，在互斥区内按此刻的索引重做判定——与版本落库、
        密钥的引用判定是同一把锁，谁后落库谁看到先落库的结果：

        - 解析期间仓库地址被别的请求改了（此刻的地址 ≠ 入口读到的）→ 409 ``repo_address_changed``：本次的同步字段是在
          入口那个地址上解析出来的。与版本落库前「仓库地址没变」的复核对称。
        - 查重只查本次真正要写的列（``url`` / ``name`` 在不在 ``changes`` 里）；改地址的锚点守卫与密钥 origin 复核照常。

        响应 item 也按这份索引组装：``anchoredBy`` 是落库那一刻的版本（含全部状态），与列表里的同一行一致。"""
        repo_id = _row_id(repo_id, "repo_not_found")
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            index = await self._index(tenant_id, project_id)
            self._lifecycle.check(pending)  # 读表期间项目被删：报项目，不让仓库 404 抢在前面
            row = index.repo_by_id.get(repo_id)
            if row is None:
                raise _fail("repo_not_found", http_status=404)
            body = _object(body)  # 判定顺序：子资源 404 → 400 校验
            plan = _repo_plan(body, row, index.secret_by_id)
            _repo_conflicts(plan, row, index.repos)
            changes: dict[str, Any] = {
                "url": plan.url,
                "name": plan.name,
                "description": plan.description,
                "secret_id": plan.secret_id,
                "updated_by": actor[0],
                "updated_by_name": actor[1],
                "updated_at": self._stamp(),
            }
            advertisement: Advertisement | None = None
            if plan.resolve:  # 仅当地址 / 凭据变了才重新解析并写入本次结果
                advertisement = await self._resolve_one(
                    tenant_id, project_id, target_for(row["id"], plan.url, plan.secret_id)
                )
                changes.update(
                    head_sha=None,
                    sync_status="ok",
                    sync_error_json="",
                    synced_at=self._stamp(),
                )
            # 落库不做 CAS：字段级后写覆盖并 rev + 1
            changes = {column: value for column, value in changes.items() if value != row[column]}
            if not changes:
                return self._repo_item(row, index)
            written = tuple(column for column in ("url", "name") if column in changes)  # 互斥区内只查这几列的冲突
            live: dict[str, _Index] = {}

            async def land() -> dict[str, Any]:
                # 互斥区内按此刻的索引重做判定（不出站）：解析期间可能落库了新的版本 / 仓库，或改了所绑定密钥的 origin。
                # 版本表不只在改地址时读：响应的 anchoredBy 取自落库那一刻的版本表，不是入口那份快照
                fresh = await self._index(tenant_id, project_id)
                current = fresh.repo_by_id.get(repo_id)
                if current is None:
                    raise _fail("repo_not_found", http_status=404)
                if plan.resolve and current["url"] != row["url"]:
                    # 本次的同步字段是在入口那个地址上解析的；地址被别的请求改过就不再对得上此刻的地址，
                    # 按入口快照覆盖别人刚改的地址也不合适——一行不写，刷新后重试
                    raise _fail("repo_address_changed", http_status=409)
                _repo_conflicts(plan, current, fresh.repos, columns=written)
                if plan.url_changed:
                    assert advertisement is not None
                    self._check_address_change(advertisement, repo_id, fresh.ordered_versions)
                _check_secret_origin(
                    fresh.secret_by_id,
                    changes.get("url", current["url"]),
                    changes.get("secret_id", current["secret_id"]),
                )
                live["index"] = fresh
                return await self._io(self._store.update_repo, tenant_id, project_id, repo_id, changes)

            try:
                updated = await self._commit(pending, None, land)
            except RestrictViolation:  # 复核之后、写库之前密钥被删（删除与本落库同在互斥区内，这是兜底）
                raise _fail("secret_not_found", data={"field": "secretId"}, http_status=404) from None
            return self._repo_item(updated, live["index"])
        finally:
            self._lifecycle.end(pending)

    @staticmethod
    def _check_address_change(
        advertisement: Advertisement, repo_id: str, versions: list[dict[str, Any]]
    ) -> None:
        """改地址时（§2.4）：任一进行中版本的锚点引用在新地址上不存在 → 409 ``repo_in_use``；
        不落库、不额外出站。在互斥区内按 ``versions``（落库那一刻的版本表）判定：解析期间刚落库的版本也在其中——
        版本落库的那一侧同样在互斥区内复核仓库地址没变，两种交错都不会存下新地址上不存在的锚点。"""
        blockers = [
            {"versionId": version["id"], "versionName": version["name"]}
            for version in versions
            if version["status"] == "active"
            and any(
                anchor.get("repoId") == repo_id
                and advertisement.resolve(str(anchor.get("ref") or "")) is None
                for anchor in _load_anchors(version["anchors_json"])
            )
        ]
        if blockers:
            raise _fail("repo_in_use", data={"anchoredBy": blockers}, http_status=409)

    @_guarded
    @_settled
    async def delete_repo(self, tenant_id: str, project_id: str, repo_id: str) -> dict[str, Any]:
        """解除关联（§2.4）：随时可解除；进行中版本里的该锚点一并移除，其余版本的锚点只把 repoId 置空。

        整段在互斥区内完成，与版本的新建 / 编辑落库互斥：读版本快照 → 改锚点 → 删仓库之间插不进一次版本落库。
        解除关联先完成，随后落库的版本在互斥区内复核到仓库已不在（404）；版本先落库，这里的快照一定读得到它的锚点
        并一并移除——两种交错都不会留下指向已删仓库的锚点。

        每项更新带快照里的 ``rev``：读了快照之后被别的请求改写的版本（锁定 / 直接归档 / 解锁）不覆盖、也不进
        ``affectedVersions``，原样保留——里面留下的悬空 ``repoId`` 读时输出 null，锁定时报 ``repo_unlinked``。
        """
        _row_id(repo_id, "repo_not_found")  # 形态不合法的 id 不进存储，也不占互斥区
        async with self._lifecycle.exclusive():
            return await self._unlink(tenant_id, project_id, repo_id)

    async def _unlink(self, tenant_id: str, project_id: str, repo_id: str) -> dict[str, Any]:
        """解除关联的正文（持互斥区调用）。"""
        row = await self._io(self._store.get_repo, tenant_id, project_id, repo_id)
        if row is None:
            raise _fail("repo_not_found", http_status=404)
        stamp = self._stamp()
        updates: list[dict[str, Any]] = []
        affected: list[dict[str, str]] = []
        for version in sort_versions(await self._io(self._store.list_versions, tenant_id, project_id)):
            anchors = _load_anchors(version["anchors_json"])
            if not any(anchor.get("repoId") == row["id"] for anchor in anchors):
                continue
            if version["status"] == "active":
                # 进行中版本是草稿：直接移除该锚点（它们已不可能再解析）
                kept = [anchor for anchor in anchors if anchor.get("repoId") != row["id"]]
                affected.append({"versionId": version["id"], "versionName": version["name"]})
            else:
                # 固化版本保留快照，只把 repoId 置空（不改写 repoName / repoUrl）
                kept = [
                    {**anchor, "repoId": None} if anchor.get("repoId") == row["id"] else anchor
                    for anchor in anchors
                ]
            updates.append(
                {
                    "version_id": version["id"],
                    "anchors_json": _dump_anchors(kept),
                    "updated_at": stamp,
                    "expect_rev": version["rev"],
                }
            )
        updated = set(await self._io(self._store.unlink_repo, tenant_id, project_id, row["id"], updates))
        return {
            "deleted": row["id"],
            "name": row["name"],
            "affectedVersions": [item for item in affected if item["versionId"] in updated],
        }

    @_guarded
    @_settled
    async def repo_refs(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        """出网读：对项目全部仓库各解析一次并逐行返回（实时，不落库）。不可达的仓库 ``ok: false``，不拖垮整单；
        解析成功的行 ``ok: true``——行上的默认引用取**远端 HEAD 的实时值**（``_remote_head``），HEAD 不指向分支的行
        只是没有默认引用（``defaultBranch`` / ``ref`` / ``sha`` / ``headSha`` 为 null），不算错误；空仓库 ``sha`` 为 null。
        行另带 ``commits``：建议里每个引用在远端的当前提交（``_ref_commits``）。"""
        repos = sort_repos(await self._io(self._store.list_repos, tenant_id, project_id))
        if not repos:
            return []
        outcomes = await self._outbound.resolve_batch(
            tenant_id,
            project_id,
            (target_for(repo["id"], repo["url"], repo["secret_id"]) for repo in repos),
            budget_s=remote.BATCH_BUDGET_S,
        )
        rows: list[dict[str, Any]] = []
        for repo in repos:
            outcome = outcomes[repo["id"]]
            row: dict[str, Any] = {
                "repoId": repo["id"],
                "repoName": repo["name"],
                "ref": None,
                "sha": None,
                "ok": False,
                "error": outcome.error,
                "defaultBranch": None,
                "headSha": None,
                "branches": [],
                "tags": [],
                "truncated": False,
                "commits": [],
            }
            if outcome.advertisement is not None:
                advertisement = outcome.advertisement
                branches, tags = advertisement.branch_names(), advertisement.tag_names()
                row.update(
                    branches=branches[:MAX_SUGGESTIONS],
                    tags=tags[:MAX_SUGGESTIONS],
                    truncated=len(branches) > MAX_SUGGESTIONS or len(tags) > MAX_SUGGESTIONS,
                    commits=_ref_commits(advertisement, branches[:MAX_SUGGESTIONS], tags[:MAX_SUGGESTIONS]),
                )
                branch, head_sha = _remote_head(advertisement)
                row.update(
                    defaultBranch=branch,
                    ref=f"{git_refs.HEADS}{branch}" if branch is not None else None,
                    sha=head_sha,
                    headSha=head_sha,
                    ok=True,
                    error=None,
                )
            rows.append(row)
        return rows

    @_guarded
    @_settled
    async def repo_commits(self, tenant_id: str, project_id: str, body: Any) -> dict[str, Any]:
        """出网读：某仓库某引用最近的提交（分页），不落库；供需要按引用回看最近提交的调用方使用。

        入参 ``{"repoId", "ref", "offset"?, "limit"?, "refresh"?}``；``ref`` 是短名或完整名（``Advertisement.resolve``
        同一规则：同名分支与标签并存时取分支）。先解析拿通告与 tip，再按 ``offset + limit`` 的深度取最近提交并在
        服务端分页：``items`` 新到旧，``nextOffset`` 为 ``null`` 表示后面没有了（历史取尽或到浅克隆边界）。
        ``depth`` 是 ``offset + limit``——每次翻页都重新出站，各自只取自己窗口需要的那段历史。
        ``refresh: true`` 穿透一次组合冷却（与显式的单仓库同步同口径），给「重试」用。"""
        body = _object(body)
        repo_id = body.get("repoId")
        if not isinstance(repo_id, str):
            raise _fail("repo_not_found", http_status=404)
        row = await self._io(self._store.get_repo, tenant_id, project_id, _row_id(repo_id, "repo_not_found"))
        if row is None:
            raise _fail("repo_not_found", http_status=404)
        ref = _ref_query(body.get("ref"))
        offset, limit = _commit_page(body.get("offset", 0), body.get("limit", 50))
        refresh = _to_bool(body.get("refresh"))
        target = target_for(repo_id, row["url"], row["secret_id"])
        outcomes = await self._outbound.resolve_batch(
            tenant_id, project_id, [target], budget_s=remote.BATCH_BUDGET_S, explicit=[repo_id] if refresh else []
        )
        outcome = outcomes[repo_id]
        if outcome.unstarted:  # 排队超时 / 预算用尽：整单 503（与版本同步遇冷却同一口径）
            raise _fail("remote_busy", http_status=503, message=(outcome.error or {}).get("message", ""))
        if not outcome.ok:
            raise _outcome_failure(outcome.error or {})
        assert outcome.advertisement is not None
        found = outcome.advertisement.resolve(ref)
        if found is None:
            raise _fail("remote_ref_missing", http_status=502)
        _, tip_sha = found
        result = await self._outbound.fetch_commits(
            tenant_id, project_id, target, want=tip_sha, depth=offset + limit, explicit=refresh
        )
        if not result.ok:
            raise _outcome_failure(result.error or {})
        assert result.changes is not None
        all_commits = result.changes.commits
        items = all_commits[offset : offset + limit]
        next_offset = offset + len(items)
        # 翻到协议上限就停：下一页的 offset 超过入口校验的上限（MAX_COMMIT_OFFSET）构造不出来，再给 nextOffset
        # 只会把调用方引到 400 invalid_commit_page（WHTEST-1057）——已到 deepen 上限，不能再往回了。
        has_more = (
            (result.changes.truncated or len(all_commits) > offset + limit) and next_offset <= MAX_COMMIT_OFFSET
        )
        return {
            "repoId": repo_id,
            "ref": found[0],
            "tipSha": tip_sha,
            "items": [
                {
                    "sha": commit.sha,
                    "summary": commit.summary,
                    "authorName": commit.author_name,
                    "authorTime": commit.author_time,
                }
                for commit in items
            ],
            "nextOffset": next_offset if has_more else None,
        }

    async def _resolve_repo_commit(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        *,
        ref: str | None = None,
        refresh: bool = False,
    ) -> tuple[dict[str, Any], remote.Target, str, str]:
        row = await self._io(self._store.get_repo, tenant_id, project_id, _row_id(repo_id, "repo_not_found"))
        if row is None:
            raise _fail("repo_not_found", http_status=404)
        target = target_for(repo_id, row["url"], row["secret_id"])
        clean_ref = str(ref or "").strip()
        if len(clean_ref) == 40 and all(c in "0123456789abcdefABCDEF" for c in clean_ref):
            return row, target, clean_ref.lower(), clean_ref.lower()
        outcomes = await self._outbound.resolve_batch(
            tenant_id, project_id, [target], budget_s=remote.BATCH_BUDGET_S, explicit=[repo_id] if refresh else []
        )
        outcome = outcomes[repo_id]
        if outcome.unstarted:
            raise _fail("remote_busy", http_status=503, message=(outcome.error or {}).get("message", ""))
        if not outcome.ok:
            raise _outcome_failure(outcome.error or {})
        assert outcome.advertisement is not None
        if clean_ref:
            found = outcome.advertisement.resolve(clean_ref)
            if found is None:
                raise _fail("remote_ref_missing", http_status=502)
            return row, target, found[0], found[1]
        branch, head_sha = _remote_head(outcome.advertisement)
        if not head_sha:
            # 无默认 HEAD 时退回首个分支
            branches = outcome.advertisement.branch_names()
            if not branches:
                raise _fail("remote_ref_missing", http_status=502)
            found = outcome.advertisement.resolve(branches[0])
            if found is None:
                raise _fail("remote_ref_missing", http_status=502)
            return row, target, found[0], found[1]
        resolved_ref = f"{git_refs.HEADS}{branch}" if branch else "HEAD"
        return row, target, resolved_ref, head_sha

    @_guarded
    @_settled
    async def repo_tree(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        *,
        ref: str | None = None,
        path_prefix: str = "",
        keyword: str = "",
        offset: int = 0,
        limit: int = 200,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """出网只读：列出项目代码仓库指定分支/提交的文件路径树（支持路径前缀、关键词过滤与分页）。"""
        row, target, resolved_ref, commit_sha = await self._resolve_repo_commit(
            tenant_id, project_id, repo_id, ref=ref, refresh=refresh
        )
        result = await self._outbound.fetch_tree(
            tenant_id, project_id, target, commit=commit_sha, explicit=refresh
        )
        if not result.ok:
            raise _outcome_failure(result.error or {})
        assert result.tree is not None
        prefix = str(path_prefix or "").strip().lstrip("/")
        kw = str(keyword or "").strip().lower()
        filtered = [
            entry.path
            for entry in result.tree.entries
            if (not prefix or entry.path.startswith(prefix))
            and (not kw or kw in entry.path.lower())
        ]
        safe_offset = max(0, int(offset or 0))
        safe_limit = max(1, min(500, int(limit or 200)))
        page = filtered[safe_offset : safe_offset + safe_limit]
        return {
            "repoId": row["id"],
            "repoName": row["name"],
            "ref": resolved_ref,
            "commitSha": commit_sha,
            "totalFiles": len(result.tree.entries),
            "matchedTotal": len(filtered),
            "offset": safe_offset,
            "limit": safe_limit,
            "hasMore": safe_offset + len(page) < len(filtered),
            "paths": page,
        }

    @_guarded
    @_settled
    async def repo_read_file(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        path: str,
        *,
        ref: str | None = None,
        start_line: int = 1,
        max_lines: int = 300,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """出网只读：按路径读取项目代码仓库指定源码文件的行片段（不落盘、不进日志）。"""
        clean_path = str(path or "").strip().lstrip("/")
        if not clean_path or ".." in clean_path.split("/"):
            raise _fail("invalid_file_path", message="文件路径不能为空或包含上级目录跳转。", http_status=400)
        row, target, resolved_ref, commit_sha = await self._resolve_repo_commit(
            tenant_id, project_id, repo_id, ref=ref, refresh=refresh
        )
        result = await self._outbound.fetch_files(
            tenant_id, project_id, target, commit=commit_sha, paths=(clean_path,), explicit=refresh
        )
        if not result.ok:
            raise _outcome_failure(result.error or {})
        assert result.files is not None
        if not result.files:
            raise _fail("repo_file_not_found", message=f"仓库中不存在文件：{clean_path}", http_status=404)
        file_obj = result.files[0]
        if file_obj.binary or file_obj.content is None:
            return {
                "repoId": row["id"],
                "repoName": row["name"],
                "ref": resolved_ref,
                "commitSha": commit_sha,
                "path": file_obj.path,
                "binary": True,
                "size": file_obj.size,
                "content": None,
                "message": "该文件为二进制文件，跳过文本展示。",
            }
        lines = file_obj.content.splitlines()
        total_lines = len(lines)
        start = max(1, int(start_line or 1))
        take = max(1, min(600, int(max_lines or 300)))
        sliced = lines[start - 1 : start - 1 + take]
        end_line = start - 1 + len(sliced)
        has_more = end_line < total_lines or file_obj.truncated
        return {
            "repoId": row["id"],
            "repoName": row["name"],
            "ref": resolved_ref,
            "commitSha": commit_sha,
            "path": file_obj.path,
            "binary": False,
            "size": file_obj.size,
            "totalLines": total_lines,
            "startLine": start,
            "endLine": end_line,
            "hasMore": has_more,
            "nextStartLine": (end_line + 1) if end_line < total_lines else None,
            "byteTruncated": file_obj.truncated,
            "content": "\n".join(sliced),
        }
