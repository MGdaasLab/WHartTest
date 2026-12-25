"""CoreProjectConfigService 的公共底座：错误与字段校验、入口装饰器、与项目删除的互斥（design-v2 §2、§4、§7）。

服务按职责拆成三个模块：

- 本模块：``_fail`` / ``_Field`` / ``_text`` 等校验辅助，``_guarded`` / ``_settled`` 两个入口装饰器，
  ``_Lifecycle``（删除项目 ↔ 写库类请求的互斥与在途登记）。各模块的错误码静态文案统一在 ``_MESSAGES``。
- ``service_secrets`` / ``service_repos`` / ``service_versions`` / ``service_overview`` / ``service_hooks`` / ``service_changesets`` /
  ``service_change_docs``：各实体公开方法的 mixin。
- ``service``：``CoreProjectConfigService`` 门面——构造、绑定持久化、共享的内部方法与删除项目的清表 / 补偿。

- 线程纪律：纯存储调用走门面的 ``_io``（绑定了 PG 才进工作线程，内存模式直接执行）；出站解析一律经
  ``remote.Outbound`` 的专用执行器；主密钥的首次确定（可能查库、读写密钥文件）同样在工作线程里。
- 与项目删除的衔接（``_Lifecycle``）：「清表 + 从 identity 删除项目」与「创建类请求的复查 + 写库」互斥。
  项目查过之后要经过若干次 ``await`` 才写库，期间项目可能已被删除；创建请求进服务时登记、写库前在互斥区内
  复查，删除成功后它的在途创建一律作废——不会留下指向已删项目的行，同名重建的新项目也不会被旧请求写进。
- 写库前的最后一道判定都在互斥区内（``_commit``），按**此刻**的索引：数量上限先数后写，并发创建不能一起越过上限；版本的新建 / 编辑
  落库前复核每个锚点的仓库仍在、地址与解析锚点时一致（404 ``repo_not_found`` / 409 ``repo_address_changed``）；改地址的锚点守卫、
  密钥的引用判定与仓库的 origin 校验同样在这里做——跨表的不变量两侧都在同一把锁里判定，谁后落库谁看到先落库的结果。
- 密钥值只写不读：接口 item 永不带 ``secret``；令牌只以 AES-256-GCM 密文落库，只发往同 origin 的仓库地址。
- 失败一律 ``ServiceError(code, message, data, http_status)``；文案是静态的，不拼接请求体的值
  （``message`` 会原样进操作日志）。
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from wharttest_contracts import ServiceError

from .. import git_refs
from .remote import MESSAGES
from .secretbox import SecretKeyUnavailable
from .store import StoreDataError, StoreUnavailable, UniqueConflict

logger = logging.getLogger("wharttest.project_config.service")

SOON_DAYS = 14  # 密钥到期预警窗口（天）
KV_ID_PREFIX = "skv-"
DATABASE_ID_PREFIX = "sdb-"

Actor = tuple[str, str]  # (user_id, display_name)，路由在事件循环线程上取好再传入
Recheck = Callable[[], Any]
"""创建类请求写库前的复查（路由提供，在事件循环线程上、互斥区内调用）：项目此刻仍可见且可写，
否则抛 ``ServiceError``（404 ``project_not_found`` / 400 ``project_archived``）。"""

# 服务层错误码的静态文案（remote_* 与出站前复核的码在 remote.MESSAGES）。
_MESSAGES: dict[str, str] = {
    **MESSAGES,
    "project_not_found": "项目不存在或已被删除",
    "secret_not_found": "密钥不存在或不属于本项目",
    "repo_not_found": "仓库不存在或不属于本项目",
    "version_not_found": "版本不存在或不属于本项目",
    "invalid_base": "起始版本与目标版本不能相同",
    "secret_origin_requires_value": "更换绑定地址需要重新输入令牌",
    "secret_name_conflict": "已有同名密钥",
    "repo_url_conflict": "该仓库已关联",
    "repo_name_conflict": "已有同名仓库",
    "version_name_conflict": "已有同名版本",
    "secret_in_use": "密钥正被仓库引用",
    "repo_in_use": "进行中的版本锚定了此仓库的引用，新地址上不存在",
    "repo_address_changed": "仓库地址刚被修改，请刷新后重试",
    "version_state_conflict": "版本当前状态不允许该操作",
    "version_stale": "这个版本已被别人修改，请载入最新内容后再保存",
    "sync_in_progress": "版本正在同步中",
    "hook_repo_not_anchored": "这个仓库不是该版本的锚点",
    "version_anchors_empty": "版本没有锚点，不能锁定",
    "version_anchors_unresolved": "有锚点的引用无法解析",
    "version_lock_unresolved": "有锚点无法解析，不能锁定",
    "secret_limit_reached": "密钥数量已达上限",
    "invalid_kind": "凭据类型只能是令牌（token）、键值对（kv）或数据库凭证（database）",
    "invalid_items": "条目不合法：1–50 条，键必填且不重复，值必填且不超限，不能与令牌字段混填，编辑时至少改动一处",
    "invalid_anchor_sha": "锚点的提交必须是 40 位小写十六进制",
    "invalid_commit_sha": "提交 SHA 必须是 40 位小写十六进制",
    "repo_limit_reached": "仓库数量已达上限",
    "version_limit_reached": "版本数量已达上限",
    "project_config_invalid": "数据未通过存储校验",
    "secret_key_unavailable": "主密钥不可用，无法加密或使用密钥",
    "project_config_unavailable": "配置存储暂不可用，请稍后重试",
    "project_delete_failed": "项目删除未完成，请稍后重试",
    "invalid_layout": "概览布局不合法",
    "layout_version_conflict": "布局已按新版保存，请刷新页面后重新编辑",
    "invalid_cards": "概览卡片集合不合法",
    "cards_version_conflict": "卡片集合刚被别人修改，请刷新后重试",
    "webhook_unauthorized": "Webhook 令牌无效",
    "invalid_lang": "差异说明的语言只能是 zh 或 en",
    "change_doc_empty": "这一对版本没有可说明的变更",
    "change_doc_model_unavailable": "没有可用的模型，无法生成差异说明",
    "change_doc_failed": "差异说明生成失败，请重试",
    "model_not_found": "模型不存在或不属于本项目",
    "model_name_conflict": "项目内已有同名模型",
    "project_model_limit_reached": "项目自定义模型数量已达上限",
    "environment_not_found": "环境不存在或不属于本项目",
    "environment_name_conflict": "项目内已有同名环境",
    "environment_limit_reached": "项目环境数量已达上限",
    "environment_secret_unavailable": "环境引用的数据库密钥不可用",
    "invalid_base_url": "Base URL 不合法",
    "invalid_variables": "变量配置不合法",
    "invalid_headers": "请求头配置不合法",
    "invalid_functions": "函数配置不合法",
    "invalid_database": "数据库配置不合法",
}
_CONFLICT_CODES = {
    ("secret", "name"): "secret_name_conflict",
    ("secret_kv", "name"): "secret_name_conflict",
    ("secret_db", "name"): "secret_name_conflict",
    ("repo", "url"): "repo_url_conflict",
    ("repo", "name"): "repo_name_conflict",
    ("version", "name"): "version_name_conflict",
    ("model", "name"): "model_name_conflict",
    ("environment", "name"): "environment_name_conflict",
    ("card", "project"): "cards_version_conflict",
}
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
# git check-ref-format 的硬规则里不得出现的字符：控制字符、空格、~ ^ : ? * [ \ 与 DEL。
_REF_FORBIDDEN = frozenset(" ~^:?*[\\\x7f")


# ----------------------------------------------------------------------
# 错误与字段校验
# ----------------------------------------------------------------------


def _fail(
    code: str, *, data: dict[str, Any] | None = None, http_status: int = 400, message: str = ""
) -> ServiceError:
    return ServiceError(code, message or _MESSAGES.get(code, code), data=data, http_status=http_status)


@dataclass(frozen=True)
class _Field:
    """wire 字段：``data.field`` 用 ``wire``，错误码用 ``invalid_<code>``，文案与上限随字段走。"""

    wire: str
    code: str
    max: int
    message: str
    multiline: bool = False


_F_NAME = _Field("name", "name", 64, "名称必填，且不超过 64 个字符")
_F_DESCRIPTION = _Field("description", "description", 200, "描述不超过 200 个字符")
_F_USERNAME = _Field("username", "username", 128, "用户名不超过 128 个字符，且不能包含冒号")
_F_DB_USERNAME = _Field("username", "username", 128, "用户名必填，且不超过 128 个字符，且不能包含冒号")
_F_SECRET = _Field("secret", "secret", 8192, "令牌长度需在 1 到 8192 个字符之间")
_F_ORIGIN = _Field(
    "origin", "origin", git_refs.MAX_URL_LENGTH, "绑定地址格式不正确，例如 https://gitlab.example.com"
)
_F_EXPIRES_ON = _Field("expiresOn", "expires_on", 10, "有效期必须是真实存在的日期（YYYY-MM-DD）")
_F_NOTE = _Field("note", "note", 200, "备注不超过 200 个字符", multiline=True)
_F_URL = _Field("url", "url", git_refs.MAX_URL_LENGTH, "仓库地址不合法")
_F_REF = _Field("ref", "ref", 255, "引用名不合法")
_F_COMMIT_PAGE = _Field(
    "offset", "commit_page", 0, "分页参数不合法：offset 在 0–950 之间，limit 在 1–100 之间，且 offset + limit 不超过 1000"
)
_F_SECRET_ID = _Field("secretId", "secret_id", 128, "密钥 ID 不合法")
_F_ANCHORS = _Field("anchors", "anchors", 0, "锚点不合法：同一仓库在一个版本里只能出现一次")
_F_REV = _Field("rev", "rev", 0, "修订号必须是不小于 0 的整数")
# 键值对类密文的条目：wire 字段恒为 ``items``、错误码恒为 ``invalid_items``（规格只给这一个码），文案随出错的那一列。
# 上限按 Unicode 码点计；值可多行（证书、私钥、多行配置）。
_F_KV_KEY = _Field("items", "items", 128, "键必填，且不超过 128 个可见字符")
_F_KV_VALUE = _Field("items", "items", 65536, "值必填，且不超过 64 KiB（65536 个字符）", multiline=True)


def _invalid(field: _Field) -> ServiceError:
    return _fail(f"invalid_{field.code}", data={"field": field.wire}, message=field.message)


def _object(body: Any) -> dict[str, Any]:
    """请求体必须是 JSON 对象；否则 400 ``invalid_body``（不回显请求体）。"""
    if not isinstance(body, dict):
        raise _fail("invalid_body", message="请求体必须是 JSON 对象")
    return body


def _row_id(entity_id: str, code: str, *, http_status: int = 404) -> str:
    """路径里的子资源 id，按 id 取行之前先过这一道。id 只由服务端生成（可打印 ASCII）：含 NUL 等不可打印
    字符的形态一律按「不存在」处理、不进存储——否则内存实现 404，PG 实现在建连前抛 ``ValueError`` 变成 500。
    公开的 Webhook 入口传 ``http_status=401``：它对一切「没认证通过」都回同一个码。"""
    if not entity_id.isprintable():
        raise _fail(code, http_status=http_status)
    return entity_id


def _text(value: Any, spec: _Field, *, required: bool = False) -> str:
    """§7.0 的文本校验：非字符串 → 400；trim；长度按 Unicode 码点计；不可打印字符即拒（emoji 放行）；
    单行字段另禁换行与制表，多行字段只放行它们。"""
    if not isinstance(value, str):
        raise _invalid(spec)
    text = value.strip()
    if required and not text:
        raise _invalid(spec)
    allowed = "\n\r\t" if spec.multiline else ""
    if len(text) > spec.max or any(not ch.isprintable() and ch not in allowed for ch in text):
        raise _invalid(spec)
    return text


def _conflict(exc: UniqueConflict) -> ServiceError:
    code = _CONFLICT_CODES.get((exc.entity, exc.constraint), "project_config_invalid")
    return _fail(code, http_status=409 if code != "project_config_invalid" else 400)


def sort_repos(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """仓库的统一顺序（创建时间，并列按 id）：列表接口、密钥的 ``referencedBy`` 与解除关联用同一顺序。"""
    return sorted(rows, key=lambda row: (row["created_at"], row["id"]))


def sort_versions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """版本最新在前；并列按 id。"""
    return sorted(sorted(rows, key=lambda row: row["id"]), key=lambda row: row["created_at"], reverse=True)


def _load_anchors(text: Any) -> list[dict[str, Any]]:
    try:
        value = json.loads(text) if isinstance(text, str) and text else []
    except ValueError:
        return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _dump_anchors(anchors: list[dict[str, Any]]) -> str:
    return json.dumps(anchors, ensure_ascii=False)


# ----------------------------------------------------------------------
# 入口装饰器
# ----------------------------------------------------------------------


def _guarded(fn: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[..., Coroutine[Any, Any, Any]]:
    """把存储 / 主密钥异常翻译成统一错误契约。异常文本可能带 PG 回显的行数据：只记类型名，不进响应。"""

    @functools.wraps(fn)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(self, *args, **kwargs)
        except StoreUnavailable as exc:
            logger.warning("项目配置存储不可用（%s）", type(exc).__name__)
            raise _fail("project_config_unavailable", http_status=503) from None
        except UniqueConflict as exc:
            raise _conflict(exc) from None
        except StoreDataError as exc:
            logger.warning("项目配置数据级错误（%s）", type(exc).__name__)
            raise _fail("project_config_invalid") from None
        except SecretKeyUnavailable as exc:
            logger.warning("主密钥不可用（%s）", type(exc).__name__)
            raise _fail("secret_key_unavailable", http_status=503) from None

    return wrapper


def _settled(fn: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[..., Coroutine[Any, Any, Any]]:
    """配置读写入口的闸（排在 ``_guarded`` 里层）：这个项目带着「待清理」标记时，先把旧项目的行清掉（清不掉 → 503），
    再进正文。前两个位置参数恒为 ``tenant_id`` / ``project_id``。"""

    @functools.wraps(fn)
    async def wrapper(self: Any, tenant_id: str, project_id: str, *args: Any, **kwargs: Any) -> Any:
        await self._settle(tenant_id, project_id)
        return await fn(self, tenant_id, project_id, *args, **kwargs)

    return wrapper


async def _drain(step: asyncio.Future[Any]) -> None:
    """等一个已经开始的步骤真正结束，不再响应取消（再被取消也只是继续等）；步骤自己的异常由调用方处理。"""
    while not step.done():
        try:
            await asyncio.shield(step)
        except asyncio.CancelledError:
            continue
        except Exception:  # noqa: BLE001 - 只负责等它结束
            return


def _unpurged(result: Any) -> Any:
    """降级状态下配置没清成：响应里标注 ``configPurged: false``，其余字段原样。"""
    return {**result, "configPurged": False} if isinstance(result, dict) else result


def _utc_now() -> datetime:
    return datetime.now(UTC)


# ----------------------------------------------------------------------
# 与项目删除的互斥
# ----------------------------------------------------------------------


class _Pending:
    """一个在途的写库请求（创建 / 版本编辑）；``stale`` 表示它登记之后项目被删除过（同名重建的是另一个项目）。"""

    __slots__ = ("key", "stale")

    def __init__(self, key: tuple[str, str]) -> None:
        self.key = key
        self.stale = False


class _Lifecycle:
    """删除项目与写库类请求（密钥 / 仓库 / 版本的创建、版本的编辑、改仓库地址）的互斥；状态只在事件循环线程上读写。

    - ``exclusive()``：同一时刻只有一个「清三张表 + 从 identity 删除项目」「复查 + 写库」「解除关联」「删除版本」或
      「密钥的读行 + 合并 + 引用判定 + 写库」在跑。跨表的不变量（锚点 ↔ 仓库地址、仓库 ↔ 密钥 origin、变更集 ↔ 版本仍在）
      的两侧都在这把锁里判定。
    - 创建 / 编辑请求进服务时登记（``begin``）、退出时注销（``end``）。项目删除成功时把它的在途请求全部作废
      （``forget``）：停在出站解析里的旧请求醒来后，即使同名 key 已经重建，也只会得到 404，不会写进新项目。
    """

    def __init__(self) -> None:
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pending: dict[tuple[str, str], set[_Pending]] = {}

    def exclusive(self) -> asyncio.Lock:
        """互斥区在绑定了 PG 时要跨一次工作线程调用。锁绑定事件循环：换了一个循环（同一个应用进出多次）就重建。"""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._lock, self._loop = asyncio.Lock(), loop
        return self._lock

    def begin(self, tenant_id: str, project_id: str) -> _Pending:
        key = (tenant_id, project_id)
        pending = _Pending(key)
        self._pending.setdefault(key, set()).add(pending)
        return pending

    def end(self, pending: _Pending) -> None:
        """注销在途创建；登记表已随 ``reset`` 清空时无事可做。"""
        waiting = self._pending.get(pending.key)
        if waiting is not None:
            waiting.discard(pending)
            if not waiting:
                del self._pending[pending.key]

    def check(self, pending: _Pending) -> None:
        """项目在登记之后被删除过 → 404 ``project_not_found``（一行不写）。"""
        if pending.stale:
            raise _fail("project_not_found", http_status=404)

    def forget(self, tenant_id: str, project_id: str) -> None:
        """项目已从 identity 删除：它的在途请求全部作废。须在 ``exclusive()`` 内、删除之后调用。"""
        for pending in self._pending.get((tenant_id, project_id), ()):
            pending.stale = True

    def reset(self) -> None:
        self._pending.clear()
