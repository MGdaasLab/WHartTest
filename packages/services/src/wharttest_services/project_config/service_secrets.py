"""凭据配置（``/secrets``）的服务规则：入参校验、wire item 与 list / create / update / delete（design-v2 §2.1、§7.1）。

本模块是 :class:`CoreProjectConfigService` 的凭据这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_kid`` / ``_commit`` / ``_settle`` …）、校验辅助与入口装饰器在 ``service`` / ``service_base``。

密文分三类，共用这四条路由，请求体的 ``kind`` 分发（缺省 ``token``，旧调用方不受影响）：

- **令牌**（``token``，表 ``core_project_secrets``，id 前缀 ``sec-``）：现状不变——名称、仓库地址来源、用户名、令牌，
  供代码仓库的出站使用。密钥值只写不读：``secret`` 缺省或 ``""`` = 保留原值，``null`` → 400；接口 item 永不带 ``secret``。
  ``origin`` 与令牌是一对：留空保留令牌时换 origin → 400 ``secret_origin_requires_value``；被仓库引用的密钥
  不可改 origin、不可删除（409 ``secret_in_use``）。引用判定与写库同在互斥区内按此刻的仓库表做——与仓库落库前
  复核密钥 origin（``service_repos``）是同一把锁的两端。令牌值变更后让出站熔断里它的冷却记录作废
  （``_outbound.forget_secret``）：用户轮换令牌后要能立刻重试。
- **键值对**（``kv``，表 ``core_project_secret_kvs``，id 前缀 ``skv-``）：一个名称 + 1–50 个「键 / 值」条目
  （如数据库的 host / port / username / password），不绑定仓库地址、底座自己不拿它出站，只做存取的管理。
  条目整体是一个 JSON，用与令牌相同的主密钥 AES-256-GCM 加密后存一列。值同样只写不读：任何接口都不回显值
  （明文和掩码都不回），只告诉有哪些键（``keys`` 要解出来，解不开时为 ``null``）；编辑是「新增或覆盖 + 删除键」，
  删除键不需要输入旧值。环境里旧的数据库账号密码引用仍兼容它。
- **数据库凭证**（``database``，表 ``core_project_secret_dbs``，id 前缀 ``sdb-``）：一个名称 + 用户名 + 密码，
  供环境数据库配置直接下拉选择；用户名可见、密码只以密文落库（``secret`` 同样只写不读，缺省或 ``""`` = 保留原值）。
  被环境引用时不可删除（``secret_in_use``，``referencedBy`` 为环境名列表）。

三类的名称在同一个项目里合在一起唯一（不分大小写，409 ``secret_name_conflict``）、数量上限合在一起算
（每项目 100）：数据库管不了跨表，所以两道判定都在互斥区内按此刻的三张表做（``_secret_guard``）。
三类的编辑（``update_secret`` / ``_update_kv`` / ``_update_database``）都是「读行 → 按此刻的行合并请求体（更复杂的
类别还会解密 / 重新加密）→ 写库」整段在同一个互斥区内：并发编辑同一个密文时后到的按先落库的结果合并，谁也不会
把谁整列覆盖。代码仓库的凭据选择、引用判定、「换地址必须重填值」只针对令牌类：仓库的 ``secretId`` 永远查不到
键值对 / 数据库凭证的 id。
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from .. import git_refs
from . import remote
from .secretbox import SecretBox, SecretUndecryptable, secret_aad
from .service_base import (
    _DATE_RE,
    _F_DB_USERNAME,
    _F_DESCRIPTION,
    _F_EXPIRES_ON,
    _F_KV_KEY,
    _F_KV_VALUE,
    _F_NAME,
    _F_ORIGIN,
    _F_SECRET,
    _F_USERNAME,
    DATABASE_ID_PREFIX,
    KV_ID_PREFIX,
    SOON_DAYS,
    Actor,
    Recheck,
    _fail,
    _guarded,
    _invalid,
    _Lifecycle,
    _object,
    _Pending,
    _row_id,
    _settled,
    _text,
    sort_repos,
)
from .service_environments import environment_database_secret_id
from .store import ConfigStore, RestrictViolation

MAX_SECRETS = 100  # 每项目凭据上限（令牌 + 键值对 + 数据库凭证合计）
MAX_KV_ITEMS = 50  # 一个键值对密文里的条目数上限
KV_TOTAL_MAX = 262144  # 条目值合计的码点上限（256 KiB）
KINDS = ("token", "kv", "database")
# 三类各自的专属字段：请求体带了另一类的字段即「混填」（400 invalid_items，data.field 指出那个字段）。
_TOKEN_FIELDS = ("origin", "secret", "username", "expiresOn")
_KV_FIELDS = ("items", "removeKeys")
_DATABASE_FORBIDDEN_FIELDS = ("origin", "description", "expiresOn", "items", "removeKeys")

KvItems = list[tuple[str, str]]  # [(key, value)]，键在列表内唯一、顺序即录入顺序


# ----------------------------------------------------------------------
# 入参校验
# ----------------------------------------------------------------------


def _username(value: Any, *, required: bool = False, field: Any = _F_USERNAME) -> str:
    text = _text(value, field, required=required)
    if ":" in text:
        raise _invalid(field)
    return text


def _secret_input(body: dict[str, Any]) -> str | None:
    """请求体里的新令牌值：缺省或 ``""`` = 保留原值（返回 None），``null`` → 400。只去首尾空白。"""
    if "secret" not in body:
        return None
    return _text(body["secret"], _F_SECRET) or None


def _origin_input(value: Any) -> str:
    """绑定地址经 ``git_refs.normalize_origin`` 规范化（``scheme://主机[:端口]``）；文案取它按原因给出的那一句。"""
    text = _text(value, _F_ORIGIN, required=True)
    try:
        return git_refs.normalize_origin(text)
    except ValueError as exc:
        # 不带 message 的话接口与操作日志里只会看到码本身。
        raise _fail(
            "invalid_origin",
            data={"field": "origin", "reason": getattr(exc, "reason", "")},
            message=getattr(exc, "message", "") or _F_ORIGIN.message,
        ) from None


def _expires_input(value: Any) -> str | None:
    """``YYYY-MM-DD`` 且必须是真实日历日；``null`` / ``""`` = 未填；过去日期照收。"""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise _invalid(_F_EXPIRES_ON)
    try:
        date.fromisoformat(value)
    except ValueError:
        raise _invalid(_F_EXPIRES_ON) from None
    return value


def _expiry(expires_on: str | None, today: date) -> tuple[str, int | None]:
    """到期状态（§2.1）：到期日当天零点即失效；``daysLeft`` 是到期日与 UTC 今天的日差。"""
    if not expires_on:
        return "none", None
    days_left = (date.fromisoformat(expires_on) - today).days
    if days_left <= 0:
        return "expired", days_left
    return ("soon" if days_left <= SOON_DAYS else "ok"), days_left


def sort_secrets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda row: (row["name"].lower(), row["name"]))


def _referencing(repos: list[dict[str, Any]], secret_id: str) -> list[dict[str, str]]:
    """引用这个密钥的仓库（``secret_in_use`` 的 ``data.referencedBy``，按仓库顺序）。"""
    return [{"repoId": repo["id"], "repoName": repo["name"]} for repo in repos if repo["secret_id"] == secret_id]


def _invalid_items(field: str = "items") -> ServiceError:
    return _fail("invalid_items", data={"field": field})


def _reject_mixed(body: dict[str, Any], kind: str) -> None:
    """混填判定：另一类的专属字段不得出现（400 ``invalid_items``，``data.field`` 指出那个字段）。"""
    if kind == "token":
        fields = _KV_FIELDS
    elif kind == "kv":
        fields = _TOKEN_FIELDS
    else:
        fields = _DATABASE_FORBIDDEN_FIELDS
    for field in fields:
        if field in body:
            raise _invalid_items(field)


def _kind_input(body: dict[str, Any]) -> str:
    """请求体的 ``kind``（缺省 ``token``）。"""
    kind = body.get("kind", "token")
    if kind not in KINDS:
        raise _fail("invalid_kind", data={"field": "kind"})
    _reject_mixed(body, kind)
    return kind


def _kv_items_input(raw: Any, *, allow_empty: bool) -> KvItems:
    """``items``：list，每项 ``{key, value}`` 两个字符串。键 trim 后 1–128 个可见字符、在同一密文内精确唯一
    （``Host`` 与 ``host`` 是两个键）；值 trim 后 1–65536 码点、可多行。任何一处不对都是 400 ``invalid_items``。"""
    if not isinstance(raw, list) or (not raw and not allow_empty):
        raise _invalid_items()
    items: KvItems = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise _invalid_items()
        key = _text(entry.get("key"), _F_KV_KEY, required=True)
        if key in seen:
            raise _invalid_items()
        seen.add(key)
        items.append((key, _text(entry.get("value"), _F_KV_VALUE, required=True)))
    return items


def _kv_remove_keys(raw: Any) -> set[str]:
    """``removeKeys``：要删除的键名列表（去重；不存在的键忽略——幂等）。元素形态不对时报的字段是 ``removeKeys`` 而不是 ``items``。"""
    if not isinstance(raw, list):
        raise _invalid_items("removeKeys")
    try:
        return {_text(key, _F_KV_KEY, required=True) for key in raw}
    except ServiceError:
        raise _invalid_items("removeKeys") from None


def _check_kv_size(items: KvItems) -> None:
    """合并后的条目数与值的合计上限（条目数 1–50、合计 ≤ 256 KiB 码点）。"""
    if not 1 <= len(items) <= MAX_KV_ITEMS or sum(len(value) for _, value in items) > KV_TOTAL_MAX:
        raise _invalid_items()


def _dump_items(items: KvItems) -> str:
    return json.dumps([{"key": key, "value": value} for key, value in items], ensure_ascii=False)


def _load_items(plain: str) -> KvItems:
    """解密后的明文 → 条目；形态不对按「解不开」处理（密文只由本服务写入且带行绑定的 AAD，走到这里意味着密文被改写）。

    过的是与请求体 ``items`` 同一条校验（本服务写进去的明文都经它过）：只看结构不够——键或值是数字、
    ``null``、嵌套的条目会被原样透传进 ``keys`` 与随后的合并。"""
    try:
        return _kv_items_input(json.loads(plain), allow_empty=False)
    except (ServiceError, ValueError):
        raise SecretUndecryptable("条目密文内容不合法") from None


def _merge_items(current: KvItems, items: KvItems, remove: set[str]) -> KvItems:
    """编辑的合并：先删（``remove``）再新增或覆盖（``items``）；已有键保持原顺序，新键追加在末尾。"""
    merged = {key: value for key, value in current if key not in remove}
    merged.update(dict(items))
    return list(merged.items())


class _SecretsMixin:
    """密钥的四个公开方法。共享成员（``_store`` / ``_secret_box`` / ``_outbound`` / ``_lifecycle`` 与 ``_io`` / ``_kid`` /
    ``_commit`` 等内部方法）由门面 ``CoreProjectConfigService`` 提供（``service.py``）；下面几行只是注解，不起赋值作用。"""

    _store: ConfigStore
    _secret_box: SecretBox
    _outbound: remote.Outbound
    _lifecycle: _Lifecycle

    # ------------------------------------------------------------------
    # item
    # ------------------------------------------------------------------

    def _secret_item(self, row: dict[str, Any], repos: list[dict[str, Any]], kid: str) -> dict[str, Any]:
        state, days_left = _expiry(row["expires_on"], self._today())
        return {
            "id": row["id"],
            "name": row["name"],
            "kind": "token",
            "description": row["description"],
            "origin": row["origin"],
            "username": row["username"],
            "expiresOn": row["expires_on"],
            "expireState": state,
            "daysLeft": days_left,
            "decryptable": bool(kid) and self._secret_box.kid_of(row["secret_enc"]) == kid,
            "keys": [],
            "itemCount": None,
            "referencedBy": [
                {"repoId": repo["id"], "repoName": repo["name"]}
                for repo in repos
                if repo["secret_id"] == row["id"]
            ],
            "createdBy": row["created_by"],
            "createdByName": row["created_by_name"],
            "createdAt": row["created_at"],
            "updatedBy": row["updated_by"],
            "updatedByName": row["updated_by_name"],
            "updatedAt": row["updated_at"],
        }

    def _database_item(
        self, row: dict[str, Any], kid: str, referenced_by: list[str]
    ) -> dict[str, Any]:
        """数据库凭证类 item：用户名可见、密码只写不读；``referencedBy`` 是引用它的环境名列表。"""
        return {
            "id": row["id"],
            "name": row["name"],
            "kind": "database",
            "description": "",
            "origin": None,
            "username": row["username"],
            "expiresOn": None,
            "expireState": "none",
            "daysLeft": None,
            "decryptable": bool(kid) and self._secret_box.kid_of(row["password_enc"]) == kid,
            "keys": [],
            "itemCount": None,
            "referencedBy": referenced_by,
            "createdBy": row["created_by"],
            "createdByName": row["created_by_name"],
            "createdAt": row["created_at"],
            "updatedBy": row["updated_by"],
            "updatedByName": row["updated_by_name"],
            "updatedAt": row["updated_at"],
        }

    async def _environment_refs(
        self, tenant_id: str, project_id: str, secret_db_id: str
    ) -> list[str]:
        """引用这个数据库凭证的环境名（排序；列表与删除 / 更新响应共用同一口径）。"""
        rows = await self._io(self._store.list_environments, tenant_id, project_id)
        return sorted(
            env["name"]
            for env in rows
            if environment_database_secret_id(env) == secret_db_id
        )

    def _kv_item(self, row: dict[str, Any], kid: str, keys: list[str] | None) -> dict[str, Any]:
        """键值对类 item：令牌专用字段恒为 ``null``；``keys`` / ``itemCount`` 来自解密结果，解不开时为 ``null``。"""
        return {
            "id": row["id"],
            "name": row["name"],
            "kind": "kv",
            "description": "",
            "origin": None,
            "username": None,
            "expiresOn": None,
            "expireState": "none",
            "daysLeft": None,
            "decryptable": bool(kid) and self._secret_box.kid_of(row["items_cipher"]) == kid,
            "keys": keys,
            "itemCount": len(keys) if keys is not None else None,
            "referencedBy": [],
            "createdBy": row["created_by"],
            "createdByName": row["created_by_name"],
            "createdAt": row["created_at"],
            "updatedBy": row["updated_by"],
            "updatedByName": row["updated_by_name"],
            "updatedAt": row["updated_at"],
        }

    def _kv_keys_of(
        self, tenant_id: str, project_id: str, kid: str, rows: list[dict[str, Any]]
    ) -> dict[str, list[str] | None]:
        """解出每一行的键名（纯计算，经 ``_io`` 跑在工作线程里）。主密钥不可用、kid 不符或密文解不开 → ``None``，
        列表照常返回、不让一行拖垮整张表（令牌类在主密钥 missing 时同样照常列出）。"""
        keys: dict[str, list[str] | None] = {}
        for row in rows:
            keys[row["id"]] = None
            if kid and self._secret_box.kid_of(row["items_cipher"]) == kid:
                try:
                    items = _load_items(
                        self._secret_box.decrypt(
                            row["items_cipher"], aad=secret_aad(tenant_id, project_id, row["id"])
                        )
                    )
                except SecretUndecryptable:
                    continue
                keys[row["id"]] = [key for key, _ in items]
        return keys

    # ------------------------------------------------------------------
    # 跨两张表的两道判定
    # ------------------------------------------------------------------

    async def _read_secret_tables(
        self, tenant_id: str, project_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        tokens = await self._io(self._store.list_secrets, tenant_id, project_id)
        kvs = await self._io(self._store.list_secret_kvs, tenant_id, project_id)
        dbs = await self._io(self._store.list_secret_dbs, tenant_id, project_id)
        return tokens, kvs, dbs

    @staticmethod
    def _check_secret_room(
        tokens: list[dict[str, Any]],
        kvs: list[dict[str, Any]],
        dbs: list[dict[str, Any]],
        name: str,
        *,
        creating: bool,
        exclude: str | None = None,
    ) -> None:
        """三类合在一起算的数量上限与名称唯一（不分大小写）；``exclude`` 是改名时自己那一行。"""
        if creating and len(tokens) + len(kvs) + len(dbs) >= MAX_SECRETS:
            raise _fail("secret_limit_reached")
        if any(
            row["name"].lower() == name.lower()
            for row in (*tokens, *kvs, *dbs)
            if row["id"] != exclude
        ):
            raise _fail("secret_name_conflict", http_status=409)

    async def _entry_check(
        self, pending: _Pending, tenant_id: str, project_id: str, name: str
    ) -> None:
        """入口的尽早失败（互斥区内的 ``_secret_guard`` 才作数）。"""
        tokens, kvs, dbs = await self._read_secret_tables(tenant_id, project_id)
        self._lifecycle.check(pending)  # 读表期间项目被删：报项目，不让后面的上限 / 同名判定抢在前面
        self._check_secret_room(tokens, kvs, dbs, name, creating=True)

    async def _secret_guard(
        self, tenant_id: str, project_id: str, name: str, *, creating: bool, exclude: str | None = None
    ) -> None:
        """互斥区内的判定（``_commit`` 的 ``guard``，或编辑时显式持锁调用）：按此刻的三张表判上限与跨表同名。
        数据库只有各表自己的唯一索引兜底，跨表的名称唯一全靠这里。"""
        tokens, kvs, dbs = await self._read_secret_tables(tenant_id, project_id)
        self._check_secret_room(tokens, kvs, dbs, name, creating=creating, exclude=exclude)

    # ------------------------------------------------------------------
    # 四个公开方法
    # ------------------------------------------------------------------

    @_guarded
    @_settled
    async def list_secrets(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        tokens, kvs, dbs = await self._read_secret_tables(tenant_id, project_id)
        if not tokens and not kvs and not dbs:
            return []
        kid = await self._kid()
        keys_by_id = await self._io(self._kv_keys_of, tenant_id, project_id, kid, kvs)
        items: list[dict[str, Any]] = [
            self._kv_item(row, kid, keys_by_id[row["id"]]) for row in kvs
        ]
        if dbs:
            environments = await self._io(self._store.list_environments, tenant_id, project_id)
            env_names: dict[str, list[str]] = {}
            for env in environments:
                secret_id = environment_database_secret_id(env)
                if secret_id:
                    env_names.setdefault(secret_id, []).append(str(env["name"]))
            items.extend(
                self._database_item(row, kid, sorted(env_names.get(row["id"], [])))
                for row in dbs
            )
        if tokens:
            repos = sort_repos(await self._io(self._store.list_repos, tenant_id, project_id))
            items.extend(self._secret_item(row, repos, kid) for row in tokens)
        return sort_secrets(items)

    @_guarded
    @_settled
    async def create_secret(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            body = _object(body)
            kind = _kind_input(body)
            name = _text(body.get("name"), _F_NAME, required=True)
            if kind == "kv":
                return await self._create_kv(pending, recheck, tenant_id, project_id, actor, body, name)
            if kind == "database":
                return await self._create_database(
                    pending, recheck, tenant_id, project_id, actor, body, name
                )
            description = _text(body.get("description", ""), _F_DESCRIPTION)
            origin = _origin_input(body.get("origin"))
            username = _username(body.get("username", ""))
            secret = _secret_input(body)
            if secret is None:  # 新建必填
                raise _invalid(_F_SECRET)
            expires_on = _expires_input(body.get("expiresOn"))
            await self._entry_check(pending, tenant_id, project_id, name)
            secret_id = f"sec-{uuid4().hex}"
            secret_enc = await self._io(
                self._secret_box.encrypt, secret, aad=secret_aad(tenant_id, project_id, secret_id)
            )
            stamp = self._stamp()
            values = {
                "id": secret_id,
                "tenant_id": tenant_id,
                "project_id": project_id,
                "name": name,
                "description": description,
                "origin": origin,
                "username": username,
                "secret_enc": secret_enc,
                "expires_on": expires_on,
                "created_by": actor[0],
                "created_by_name": actor[1],
                "created_at": stamp,
                "updated_by": actor[0],
                "updated_by_name": actor[1],
                "updated_at": stamp,
            }
            row = await self._commit(
                pending,
                recheck,
                lambda: self._io(self._store.insert_secret, values),
                guard=lambda: self._secret_guard(tenant_id, project_id, name, creating=True),
            )
            repos = sort_repos(await self._io(self._store.list_repos, tenant_id, project_id))
            return self._secret_item(row, repos, await self._kid())
        finally:
            self._lifecycle.end(pending)

    async def _create_kv(
        self,
        pending: _Pending,
        recheck: Recheck | None,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: dict[str, Any],
        name: str,
    ) -> dict[str, Any]:
        """创建键值对类密文（``create_secret`` 的 ``kind=kv`` 分支；登记与注销由调用方做）。"""
        items = _kv_items_input(body.get("items"), allow_empty=False)
        _check_kv_size(items)
        await self._entry_check(pending, tenant_id, project_id, name)
        kv_id = f"{KV_ID_PREFIX}{uuid4().hex}"
        items_cipher = await self._io(
            self._secret_box.encrypt, _dump_items(items), aad=secret_aad(tenant_id, project_id, kv_id)
        )
        stamp = self._stamp()
        values = {
            "id": kv_id,
            "tenant_id": tenant_id,
            "project_id": project_id,
            "name": name,
            "items_cipher": items_cipher,
            "created_by": actor[0],
            "created_by_name": actor[1],
            "created_at": stamp,
            "updated_by": actor[0],
            "updated_by_name": actor[1],
            "updated_at": stamp,
        }
        row = await self._commit(
            pending,
            recheck,
            lambda: self._io(self._store.insert_secret_kv, values),
            guard=lambda: self._secret_guard(tenant_id, project_id, name, creating=True),
        )
        return self._kv_item(row, await self._kid(), [key for key, _ in items])

    async def _create_database(
        self,
        pending: _Pending,
        recheck: Recheck | None,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: dict[str, Any],
        name: str,
    ) -> dict[str, Any]:
        """创建数据库凭证（``create_secret`` 的 ``kind=database`` 分支；登记与注销由调用方做）。"""
        username = _username(body.get("username"), required=True, field=_F_DB_USERNAME)
        secret = _secret_input(body)
        if secret is None:
            raise _invalid(_F_SECRET)
        await self._entry_check(pending, tenant_id, project_id, name)
        db_id = f"{DATABASE_ID_PREFIX}{uuid4().hex}"
        password_enc = await self._io(
            self._secret_box.encrypt, secret, aad=secret_aad(tenant_id, project_id, db_id)
        )
        stamp = self._stamp()
        values = {
            "id": db_id,
            "tenant_id": tenant_id,
            "project_id": project_id,
            "name": name,
            "username": username,
            "password_enc": password_enc,
            "created_by": actor[0],
            "created_by_name": actor[1],
            "created_at": stamp,
            "updated_by": actor[0],
            "updated_by_name": actor[1],
            "updated_at": stamp,
        }
        row = await self._commit(
            pending,
            recheck,
            lambda: self._io(self._store.insert_secret_db, values),
            guard=lambda: self._secret_guard(tenant_id, project_id, name, creating=True),
        )
        return self._database_item(row, await self._kid(), [])

    @_guarded
    @_settled
    async def update_secret(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        secret_id: str,
        body: Any,
    ) -> dict[str, Any]:
        secret_id = _row_id(secret_id, "secret_not_found")
        if secret_id.startswith(KV_ID_PREFIX):
            return await self._update_kv(tenant_id, project_id, actor, secret_id, body)
        if secret_id.startswith(DATABASE_ID_PREFIX):
            return await self._update_database(tenant_id, project_id, actor, secret_id, body)
        # 读行、按此刻的行合并请求体、加密与写库同在互斥区内：并发编辑同一个密钥时后到的按先落库的结果合并（请求体没带的
        # 字段取此刻的值），不会用旧值把先写的那次改掉的字段盖回去。同名判定、引用判定也在这里、按此刻的表做：改名 / 改 origin
        # 与「关联 / 编辑仓库落库」互斥，判定之后插不进一个引用它的仓库（镜像的一侧：仓库落库前在互斥区内复核密钥的 origin
        # 没变）；同名也只能在这里判——名称跨两张表唯一，数据库兜不住。
        async with self._lifecycle.exclusive():
            row = await self._io(self._store.get_secret, tenant_id, project_id, secret_id)
            if row is None:
                raise _fail("secret_not_found", http_status=404)
            body = _object(body)  # 判定顺序：子资源 404 → 400 校验
            if "kind" in body and body["kind"] != "token":
                raise _fail("invalid_kind", data={"field": "kind"})
            _reject_mixed(body, "token")
            name = _text(body["name"], _F_NAME, required=True) if "name" in body else row["name"]
            description = _text(body["description"], _F_DESCRIPTION) if "description" in body else row["description"]
            origin = _origin_input(body["origin"]) if "origin" in body else row["origin"]
            username = _username(body["username"]) if "username" in body else row["username"]
            expires_on = _expires_input(body["expiresOn"]) if "expiresOn" in body else row["expires_on"]
            secret = _secret_input(body)  # None = 保留原值
            if secret is None and origin != row["origin"]:
                # origin 与令牌是一对：换 origin 必须重新录入令牌值
                raise _fail("secret_origin_requires_value")
            changes: dict[str, Any] = {
                "name": name,
                "description": description,
                "origin": origin,
                "username": username,
                "expires_on": expires_on,
                "updated_by": actor[0],
                "updated_by_name": actor[1],
                "updated_at": self._stamp(),
            }
            if secret is not None:
                changes["secret_enc"] = await self._io(
                    self._secret_box.encrypt, secret, aad=secret_aad(tenant_id, project_id, row["id"])
                )
            origin_changed = origin != row["origin"]
            await self._secret_guard(tenant_id, project_id, name, creating=False, exclude=row["id"])
            repos = sort_repos(await self._io(self._store.list_repos, tenant_id, project_id))
            referenced = _referencing(repos, row["id"])
            if referenced and origin_changed:
                raise _fail("secret_in_use", data={"referencedBy": referenced}, http_status=409)
            updated = await self._io(self._store.update_secret, tenant_id, project_id, row["id"], changes)
        if updated is None:
            raise _fail("secret_not_found", http_status=404)
        if secret is not None:
            # 令牌值变了：旧的冷却记录不再成立（用户轮换令牌后要能立刻重试）
            self._outbound.forget_secret(row["id"])
        return self._secret_item(updated, repos, await self._kid())

    async def _update_kv(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        secret_id: str,
        body: Any,
    ) -> dict[str, Any]:
        """编辑键值对类密文：``{name?, items?, removeKeys?}``。``items`` 是新增或覆盖的条目、``removeKeys`` 是要删除的键，
        同一个键不能既改又删；至少改动一处。改条目要先解出当前条目再合并再加密——解不开 → 409 ``secret_undecryptable``
        （只能改名，或删除后重建）；只改名不碰密文。

        读行、解密、合并、加密与写库同在互斥区内：条目整体是一列密文，「读 → 合并 → 写」若有一段在互斥区外，两个并发编辑
        都从旧密文各自合并、后写的把先写的整列覆盖，先写新增的键就静默丢了。整段在互斥区内时后到的按先落库的结果合并。"""
        async with self._lifecycle.exclusive():
            row = await self._io(self._store.get_secret_kv, tenant_id, project_id, secret_id)
            if row is None:
                raise _fail("secret_not_found", http_status=404)
            body = _object(body)  # 判定顺序：子资源 404 → 400 校验
            if "kind" in body and body["kind"] != "kv":
                raise _fail("invalid_kind", data={"field": "kind"})
            _reject_mixed(body, "kv")
            name = _text(body["name"], _F_NAME, required=True) if "name" in body else row["name"]
            items = _kv_items_input(body["items"], allow_empty=True) if "items" in body else []
            remove = _kv_remove_keys(body["removeKeys"]) if "removeKeys" in body else set()
            both = remove & {key for key, _ in items}
            if both:
                raise _invalid_items()
            changes: dict[str, Any] = {
                "name": name,
                "updated_by": actor[0],
                "updated_by_name": actor[1],
                "updated_at": self._stamp(),
            }
            keys: list[str] | None
            if items or remove:
                current = await self._io(
                    self._decrypt_items, tenant_id, project_id, row["id"], row["items_cipher"]
                )
                merged = _merge_items(current, items, remove)
                if not items and name == row["name"] and len(merged) == len(current):
                    raise _invalid_items()  # 只删了不存在的键：什么都没改
                _check_kv_size(merged)
                changes["items_cipher"] = await self._io(
                    self._secret_box.encrypt,
                    _dump_items(merged),
                    aad=secret_aad(tenant_id, project_id, row["id"]),
                )
                keys = [key for key, _ in merged]
            elif name == row["name"]:
                raise _invalid_items()  # 什么都没改
            else:
                keys = (await self._io(self._kv_keys_of, tenant_id, project_id, await self._kid(), [row]))[row["id"]]
            await self._secret_guard(tenant_id, project_id, name, creating=False, exclude=row["id"])
            updated = await self._io(self._store.update_secret_kv, tenant_id, project_id, row["id"], changes)
        if updated is None:
            raise _fail("secret_not_found", http_status=404)
        return self._kv_item(updated, await self._kid(), keys)

    async def _update_database(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        secret_id: str,
        body: Any,
    ) -> dict[str, Any]:
        """编辑数据库凭证：``{name?, username?, secret?}``（``secret`` 缺省或 ``""`` = 保留原密码，``null`` → 400）。
        读行、合并、加密与写库整段在互斥区内：并发编辑同一个凭证时后到的按先落库的结果合并，改名只能在这里判跨表同名。"""
        async with self._lifecycle.exclusive():
            row = await self._io(self._store.get_secret_db, tenant_id, project_id, secret_id)
            if row is None:
                raise _fail("secret_not_found", http_status=404)
            body = _object(body)  # 判定顺序：子资源 404 → 400 校验
            if "kind" in body and body["kind"] != "database":
                raise _fail("invalid_kind", data={"field": "kind"})
            _reject_mixed(body, "database")
            name = _text(body["name"], _F_NAME, required=True) if "name" in body else row["name"]
            username = (
                _username(body["username"], required=True, field=_F_DB_USERNAME)
                if "username" in body
                else row["username"]
            )
            secret = _secret_input(body)  # None = 保留原值
            changes: dict[str, Any] = {
                "name": name,
                "username": username,
                "updated_by": actor[0],
                "updated_by_name": actor[1],
                "updated_at": self._stamp(),
            }
            if secret is not None:
                changes["password_enc"] = await self._io(
                    self._secret_box.encrypt,
                    secret,
                    aad=secret_aad(tenant_id, project_id, row["id"]),
                )
            await self._secret_guard(tenant_id, project_id, name, creating=False, exclude=row["id"])
            updated = await self._io(
                self._store.update_secret_db, tenant_id, project_id, row["id"], changes
            )
        if updated is None:
            raise _fail("secret_not_found", http_status=404)
        return self._database_item(
            updated, await self._kid(), await self._environment_refs(tenant_id, project_id, row["id"])
        )

    def _decrypt_items(self, tenant_id: str, project_id: str, secret_id: str, items_cipher: str) -> KvItems:
        """解出当前条目（经 ``_io`` 跑在工作线程里）；解不开映射成 409 ``secret_undecryptable``。"""
        try:
            return _load_items(
                self._secret_box.decrypt(items_cipher, aad=secret_aad(tenant_id, project_id, secret_id))
            )
        except SecretUndecryptable:
            raise _fail("secret_undecryptable", http_status=409) from None

    def _decrypt_secret_db_password(
        self, tenant_id: str, project_id: str, secret_id: str, password_enc: str
    ) -> str:
        """解出数据库凭证的密码（经 ``_io`` 跑在工作线程里）；解不开映射成 409 ``secret_undecryptable``。"""
        try:
            return self._secret_box.decrypt(
                password_enc, aad=secret_aad(tenant_id, project_id, secret_id)
            )
        except SecretUndecryptable:
            raise _fail("secret_undecryptable", http_status=409) from None

    @_guarded
    @_settled
    async def delete_secret(self, tenant_id: str, project_id: str, secret_id: str) -> dict[str, Any]:
        secret_id = _row_id(secret_id, "secret_not_found")
        if secret_id.startswith(KV_ID_PREFIX):
            # 键值对不再「不被引用」：项目环境可以把它当作数据库账号密码（database_json 只存 ID + 键名）。
            # 判定与删除同在互斥区内：删除后环境解析到的是 409，绝不会静默换成无凭据连接。
            async with self._lifecycle.exclusive():
                row = await self._io(self._store.get_secret_kv, tenant_id, project_id, secret_id)
                if row is None:
                    raise _fail("secret_not_found", http_status=404)
                environments = await self._io(self._store.list_environments, tenant_id, project_id)
                referenced = sorted(
                    env["name"]
                    for env in environments
                    if environment_database_secret_id(env) == row["id"]
                )
                if referenced:
                    raise _fail("secret_in_use", data={"referencedBy": referenced}, http_status=409)
                if not await self._io(self._store.delete_secret_kv, tenant_id, project_id, secret_id):
                    raise _fail("secret_not_found", http_status=404)
                return {"deleted": row["id"], "name": row["name"]}
        if secret_id.startswith(DATABASE_ID_PREFIX):
            # 数据库凭证被环境引用时不可删除（与旧键值对引用同一口径：data.referencedBy 是环境名列表）。
            async with self._lifecycle.exclusive():
                row = await self._io(self._store.get_secret_db, tenant_id, project_id, secret_id)
                if row is None:
                    raise _fail("secret_not_found", http_status=404)
                referenced = await self._environment_refs(tenant_id, project_id, row["id"])
                if referenced:
                    raise _fail("secret_in_use", data={"referencedBy": referenced}, http_status=409)
                if not await self._io(self._store.delete_secret_db, tenant_id, project_id, secret_id):
                    raise _fail("secret_not_found", http_status=404)
                return {"deleted": row["id"], "name": row["name"]}
        row = await self._io(self._store.get_secret, tenant_id, project_id, secret_id)
        if row is None:
            raise _fail("secret_not_found", http_status=404)
        # 判定与删除同在互斥区内：关联它的仓库要等删除结束（随后落库时复核到密钥已不在 → 404）。删除本身仍以数据库的
        # ON DELETE RESTRICT 为准，这里的判定只为给出带 referencedBy 的友好 409。
        async with self._lifecycle.exclusive():
            repos = sort_repos(await self._io(self._store.list_repos, tenant_id, project_id))
            referenced = _referencing(repos, row["id"])
            if referenced:
                raise _fail("secret_in_use", data={"referencedBy": referenced}, http_status=409)
            try:
                deleted = await self._io(self._store.delete_secret, tenant_id, project_id, row["id"])
            except RestrictViolation:  # 应用层检查之后仍撞外键：并发关联
                raise _fail("secret_in_use", data={"referencedBy": []}, http_status=409) from None
        if not deleted:
            raise _fail("secret_not_found", http_status=404)
        self._outbound.forget_secret(row["id"])
        return {"deleted": row["id"], "name": row["name"]}
