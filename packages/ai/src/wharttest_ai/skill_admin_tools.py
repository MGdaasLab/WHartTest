"""技能管理内置工具：让对话里的 AI 自己查找 / 安装 / 卸载 Skill（写操作默认走人工审批）。

- wharttest__skill_store_search（读，approval=never）：按关键词查 SkillHub 技能商店目录；
- wharttest__skill_install（写，approval=always）：按 skillId 从技能商店安装，新装缺省 private，
  重装已存在技能未显式传 scope 时沿用其当前可见范围（不会把公共技能静默降为私有）；
- wharttest__skill_uninstall（写，approval=always）：按 skillId 卸载已安装技能。

三个工具都只经 AI 网关的服务层做事：可见性与管理权限由服务层按当前用户逐条判定
（私有仅本人、公共需 ai.skill.manage / plugin.manage、不可见一律 404），工具层不做任何放行判断；
SkillHub 令牌与内部异常堆栈不进入工具返回，ServiceError 统一映射为 {ok: false, code, message}。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .project_tool_scope import resolve_runtime_user_id
from .tools import ToolDefinition, define_tool

logger = logging.getLogger(__name__)

SKILL_STORE_SEARCH_TOOL_NAME = "wharttest__skill_store_search"
SKILL_INSTALL_TOOL_NAME = "wharttest__skill_install"
SKILL_UNINSTALL_TOOL_NAME = "wharttest__skill_uninstall"
SKILL_ADMIN_TOOL_NAMES: frozenset[str] = frozenset(
    {SKILL_STORE_SEARCH_TOOL_NAME, SKILL_INSTALL_TOOL_NAME, SKILL_UNINSTALL_TOOL_NAME}
)
SKILL_ADMIN_WRITE_TOOL_NAMES: frozenset[str] = frozenset(
    {SKILL_INSTALL_TOOL_NAME, SKILL_UNINSTALL_TOOL_NAME}
)

MAX_STORE_SEARCH_RESULTS = 20
MAX_SKILL_ID_LENGTH = 80
MAX_STORE_DESCRIPTION_LENGTH = 200
# 与服务层 require_slug 同一口径：SkillHub slug 只允许字母、数字、点、下划线与连字符。
_SAFE_SKILL_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")

NEXT_TURN_EFFECTIVE_HINT = "下一轮对话生效：本轮对话不会加载该技能，请提示用户发送下一条消息后再使用。"

SKILL_ADMIN_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": SKILL_STORE_SEARCH_TOOL_NAME,
        "mode": "读",
        "approval": "never",
        "category": "Skills",
        "risk": "低风险",
        "scope": "skill_admin",
        "projectMcpGovernable": False,
        "description": (
            "按关键词在 SkillHub 技能商店目录里查找可安装的技能"
            "（skillId / 名称 / 简介 / 最新版本 / 作者，最多 20 条）。"
        ),
    },
    {
        "name": SKILL_INSTALL_TOOL_NAME,
        "mode": "写",
        "approval": "always",
        "category": "Skills",
        "risk": "高风险",
        "scope": "skill_admin",
        "projectMcpGovernable": False,
        "description": (
            "按 skillId 从技能商店安装 Skill（高影响写操作，默认需用户审批；"
            "新装缺省 private，重装已存在技能未显式传 scope 时沿用其当前范围，下一轮对话生效）。"
        ),
    },
    {
        "name": SKILL_UNINSTALL_TOOL_NAME,
        "mode": "写",
        "approval": "always",
        "category": "Skills",
        "risk": "高风险",
        "scope": "skill_admin",
        "projectMcpGovernable": False,
        "description": (
            "按 skillId 卸载已安装的 Skill（高影响写操作，默认需用户审批；"
            "本人私有可删，公共需管理权限，不可见 404）。"
        ),
    },
)

_INVALID_SKILL_ID_MESSAGE = "技能 ID 只能包含字母、数字、点、下划线与连字符（最长 80 个字符）。"

# 服务层错误码 → 给模型看的可读处置建议；code / message 仍原样回传，便于模型如实转述。
_ERROR_HINTS: dict[str, str] = {
    "invalid_skill_id": _INVALID_SKILL_ID_MESSAGE,
    "skill_not_found": (
        "技能不存在、已卸载，或对当前用户不可见（他人的私有技能一律按不存在处理，不泄露是否存在）。"
    ),
    "public_item_forbidden": (
        "公共技能需要技能管理权限（ai.skill.manage 或 plugin.manage）才能创建、修改或卸载；"
        "可改为 private 仅装给自己。"
    ),
    "invalid_item_scope": "可见范围仅支持 private / public。",
    "skillhub_not_configured": (
        "平台尚未配置 SkillHub 访问令牌：请管理员先在「技能市场」的 SkillHub 配置里填写访问令牌。"
    ),
    "skillhub_unauthorized": "SkillHub 凭据缺失或失效：请管理员重新配置访问令牌后再试。",
    "skillhub_unreachable": "无法连接 SkillHub：请稍后重试，或请管理员检查网络与 SkillHub 地址配置。",
    "skillhub_not_found": "SkillHub 上找不到该技能：请用 wharttest__skill_store_search 重新确认 skillId。",
    "skillhub_version_missing": "SkillHub 上没有该技能的可用版本，暂时无法安装。",
    "skillhub_error": "SkillHub 请求失败：请稍后重试。",
    "skillhub_bad_response": "SkillHub 返回了无法解析的数据：请稍后重试或联系管理员。",
    "skill_package_invalid": "技能包不是有效的技能：缺少 SKILL.md 或包结构不合法，无法安装。",
    "skill_package_unsafe": "技能包未通过安全校验（路径穿越 / 软链 / 超限），已拒绝安装。",
}
_DEFAULT_ERROR_HINT = "请把 code 与 message 原样告知用户；必要时请管理员检查技能与 SkillHub 配置。"


class SkillStoreSearchInput(BaseModel):
    """Input schema for searching the SkillHub store catalog."""

    keyword: str | None = Field(
        default=None,
        max_length=80,
        description="可选关键词（按名称 / 简介 / 命名空间过滤）；留空则列出目录里的全部可安装技能。",
    )


class SkillInstallInput(BaseModel):
    """Input schema for installing a skill from the SkillHub store."""

    skillId: str = Field(
        ...,
        min_length=1,
        max_length=MAX_SKILL_ID_LENGTH,
        description=(
            "技能商店里的技能 ID（如 'test--api-automation'），取自 wharttest__skill_store_search 的结果。"
        ),
    )
    scope: Literal["private", "public"] = Field(
        default="private",
        description=(
            "安装范围：private 仅本人可用；public 全员可用，需要技能管理权限，"
            "非管理员请求 public 会被服务层拒绝。仅对新装技能缺省 private；"
            "重装已存在技能时省略本字段会沿用该技能当前范围（公共技能保持公共），"
            "只有显式传入才会变更范围。"
        ),
    )


class SkillUninstallInput(BaseModel):
    """Input schema for uninstalling an installed skill by id."""

    skillId: str = Field(
        ...,
        min_length=1,
        max_length=MAX_SKILL_ID_LENGTH,
        description="要卸载的已安装技能 ID（仅接受字母、数字、点、下划线与连字符）。",
    )


def safe_skill_id(raw: str) -> str | None:
    """Return the trimmed skill id when it is a safe slug-like string, else None."""
    text = str(raw or "").strip()
    if (
        not text
        or len(text) > MAX_SKILL_ID_LENGTH
        or text in {".", ".."}
        or not _SAFE_SKILL_ID_RE.match(text)
    ):
        return None
    return text


def _dump(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)


def _error_payload(code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "message": message,
        "hint": _ERROR_HINTS.get(code, _DEFAULT_ERROR_HINT),
    }


def _trim(text: str, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else f"{cleaned[: limit - 1]}…"


def _scope_label(scope: str) -> str:
    return "公共，全员可用" if scope == "public" else "私有，仅本人可用"


def _resolve_can_manage(resolver: Callable[[], bool] | None) -> bool:
    """管理权限由服务端注入的判定器在调用时给出；读不到或异常一律按无权限处理（fail-closed）。"""
    if resolver is None:
        return False
    try:
        return bool(resolver())
    except Exception as exc:  # noqa: BLE001 - 权限判定异常不能放大权限，按无管理权限处理
        logger.warning("读取技能管理权限失败（按无权限处理）：%s", type(exc).__name__)
        return False


async def _call_gateway(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke a sync gateway method off the event loop; async methods / fakes are awaited directly."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    raw = await asyncio.to_thread(fn, *args, **kwargs)
    return await raw if inspect.isawaitable(raw) else raw


def _store_total(raw: Any, fallback: int) -> int:
    total_raw = raw.get("total") if isinstance(raw, dict) else None
    if isinstance(total_raw, bool) or not isinstance(total_raw, int | float):
        return fallback
    return max(int(total_raw), fallback)


def _trim_store_items(raw: Any) -> tuple[list[dict[str, Any]], int]:
    """Reduce the store listing to compact entries capped at MAX_STORE_SEARCH_RESULTS."""
    items_raw = raw.get("items") if isinstance(raw, dict) else None
    source = items_raw if isinstance(items_raw, list) else []
    items: list[dict[str, Any]] = []
    for item in source:
        if not isinstance(item, dict):
            continue
        skill_id = str(item.get("id") or "").strip()
        if not skill_id:
            continue
        if len(items) >= MAX_STORE_SEARCH_RESULTS:
            break
        items.append(
            {
                "skillId": skill_id,
                "name": str(item.get("name") or skill_id),
                "description": _trim(str(item.get("description") or ""), MAX_STORE_DESCRIPTION_LENGTH),
                "version": str(item.get("version") or ""),
                "author": str(item.get("author") or ""),
                "installed": bool(item.get("installed")),
            }
        )
    return items, _store_total(raw, len(source))


def build_skill_admin_tools(
    *,
    ai_gateway: Any | None,
    current_user_resolver: Callable[[], str] | None = None,
    project_tool_scopes: Any | None = None,
    can_manage_resolver: Callable[[], bool] | None = None,
) -> list[ToolDefinition]:
    """Build the SkillHub store search / install / uninstall tools bound to the current user.

    user_id 取法与技能运行期装配一致（resolve_runtime_user_id：当前用户解析器优先，其次本轮
    服务端核实的聊天作用域），can_manage 由服务端注入的判定器给出；两者在每次调用时解析后交给
    服务层逐条判权。网关缺少对应方法时不挂载任何工具。
    """
    if ai_gateway is None or not all(
        hasattr(ai_gateway, method)
        for method in ("list_skill_store", "install_from_skill_store", "delete_skill")
    ):
        return []

    def _current_user_id() -> str:
        return resolve_runtime_user_id(current_user_resolver, project_tool_scopes)

    async def _store_search(payload: SkillStoreSearchInput) -> str:
        keyword = str(payload.keyword or "").strip() or None
        try:
            raw = await _call_gateway(
                ai_gateway.list_skill_store, keyword=keyword, user_id=_current_user_id()
            )
        except ServiceError as exc:
            return _dump(_error_payload(exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - 工具异常不能打断对话主循环；异常细节只进日志不进返回
            logger.warning("搜索技能商店失败：%s", type(exc).__name__)
            return _dump(_error_payload("skill_store_search_failed", "搜索技能商店失败，请稍后重试。"))
        items, total = _trim_store_items(raw)
        return _dump(
            {
                "ok": True,
                "keyword": keyword or "",
                "total": total,
                "returned": len(items),
                "truncated": total > len(items),
                "items": items,
                "hint": (
                    "用条目里的 skillId 调用 wharttest__skill_install 安装"
                    "（新装默认私有、重装沿用技能当前范围、需用户审批、下一轮对话生效）。"
                    if items
                    else "没有匹配的技能：换个关键词再试，或确认 SkillHub 目录里确有该技能。"
                ),
            }
        )

    async def _install(payload: SkillInstallInput) -> str:
        skill_id = safe_skill_id(payload.skillId)
        if skill_id is None:
            return _dump({"ok": False, "code": "invalid_skill_id", "message": _INVALID_SKILL_ID_MESSAGE})
        can_manage = _resolve_can_manage(can_manage_resolver)
        # WHTEST-1089：区分「模型显式传了 scope」与「取字段缺省」。Pydantic 缺省值一旦恒传，
        # 服务层「未传 scope → 沿用记录当前范围」的分支对 AI 工具永远不可达，管理员重装公共技能
        # 会被静默降为私有、全员失去该技能。未显式传 scope 时：已存在（对当前用户可见）→ 传 None
        # 沿用既有范围与归属；不存在 / 不可见 → 新装按保守缺省 private（他人私有随后仍被服务层 404）。
        scope: str | None
        if "scope" in payload.model_fields_set:
            scope = payload.scope
        elif not can_manage:
            # 无管理权限时不做存在性探针（WHTEST-1166）：探针要走 get_skill_detail 的技能目录文件清单
            # 扫描，而它的结论对无管理权限者不改变任何结果——新装的服务层缺省本就是 private；本人私有
            # 重装显式 private 等于沿用；公共技能重装 / 他人私有无论传什么都先被服务层 403 / 404。
            scope = "private"
        else:
            # 有管理权限时探针不可省：新装必须保守落 private，而已存在的公共技能要传 None 沿用，
            # 两者只能靠存在性区分。探针与安装之间若技能恰被并发卸载，服务层按新装处理、缺省
            # 可能是 public——窗口极窄，服务层仍是真实边界（留档知悉）。
            scope = None
            existing_probe = getattr(ai_gateway, "get_skill_detail", None)
            if callable(existing_probe):
                try:
                    await _call_gateway(existing_probe, skill_id, user_id=_current_user_id())
                except ServiceError as exc:
                    if exc.code != "skill_not_found":
                        return _dump(_error_payload(exc.code, exc.message))
                    scope = "private"
                except Exception as exc:  # noqa: BLE001 - 存在性判定失败按 fail-closed 拒绝安装，不赌缺省方向
                    logger.warning("读取技能 %s 既有记录失败：%s", skill_id, type(exc).__name__)
                    return _dump(
                        _error_payload("skill_install_failed", f"安装技能 {skill_id} 失败，请稍后重试。")
                    )
        try:
            record = await _call_gateway(
                ai_gateway.install_from_skill_store,
                skill_id,
                user_id=_current_user_id(),
                can_manage=can_manage,
                scope=scope,
            )
        except ServiceError as exc:
            return _dump(_error_payload(exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - 写工具异常不能打断对话主循环；异常细节只进日志不进返回
            logger.warning("安装技能 %s 失败：%s", skill_id, type(exc).__name__)
            return _dump(_error_payload("skill_install_failed", f"安装技能 {skill_id} 失败，请稍后重试。"))
        saved = record if isinstance(record, dict) else {}
        name = str(saved.get("name") or skill_id)
        version = str(saved.get("version") or "")
        saved_scope = str(saved.get("scope") or scope or "private")
        version_label = f" v{version}" if version else ""
        return _dump(
            {
                "ok": True,
                "skillId": str(saved.get("id") or skill_id),
                "name": name,
                "version": version,
                "scope": saved_scope,
                "enabled": bool(saved.get("enabled", True)),
                "effectiveFrom": "next_turn",
                "message": (
                    f"已安装技能「{name}」{version_label}（{_scope_label(saved_scope)}）。{NEXT_TURN_EFFECTIVE_HINT}"
                ),
            }
        )

    async def _uninstall(payload: SkillUninstallInput) -> str:
        skill_id = safe_skill_id(payload.skillId)
        if skill_id is None:
            return _dump({"ok": False, "code": "invalid_skill_id", "message": _INVALID_SKILL_ID_MESSAGE})
        try:
            await _call_gateway(
                ai_gateway.delete_skill,
                skill_id,
                user_id=_current_user_id(),
                can_manage=_resolve_can_manage(can_manage_resolver),
            )
        except ServiceError as exc:
            return _dump(_error_payload(exc.code, exc.message))
        except Exception as exc:  # noqa: BLE001 - 写工具异常不能打断对话主循环；异常细节只进日志不进返回
            logger.warning("卸载技能 %s 失败：%s", skill_id, type(exc).__name__)
            return _dump(_error_payload("skill_uninstall_failed", f"卸载技能 {skill_id} 失败，请稍后重试。"))
        return _dump(
            {
                "ok": True,
                "skillId": skill_id,
                "removed": True,
                "effectiveFrom": "next_turn",
                "message": f"已卸载技能「{skill_id}」。下一轮对话起不再加载该技能。",
            }
        )

    return [
        define_tool(
            domain="skill",
            action="store_search",
            description=(
                "按关键词在 SkillHub 技能商店目录里查找可安装的 Skill 技能（只读，不需要审批）。"
                "当用户想找 / 安装某种能力、询问有哪些技能可用，或你判断当前任务需要尚未启用的技能时调用；"
                "返回精简条目（skillId / 名称 / 简介 / 最新版本 / 作者，最多 20 条）。"
                "找到目标后用其中的 skillId 调用 wharttest__skill_install 安装。"
            ),
            input_model=SkillStoreSearchInput,
            handler=_store_search,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="skill",
            action="install",
            description=(
                "按 skillId 从 SkillHub 技能商店安装 Skill。这是高影响写操作：默认需要用户审批确认，"
                "仅当用户明确要求安装某个技能、且已通过 wharttest__skill_store_search 确认 skillId 后调用，"
                "调用前在回复中说明要安装的技能与范围。可选 scope：private（仅本人可用）或 "
                "public（全员可用，需要技能管理权限；非管理员请求 public 会被拒绝并把原因返回）。"
                "新装技能省略 scope 时默认 private；重装已存在技能省略 scope 时沿用其当前范围"
                "（公共技能保持公共，不会降为私有），确需变更范围才显式传 scope。"
                "安装成功后不会立即生效：下一轮对话才会加载该技能。"
            ),
            input_model=SkillInstallInput,
            handler=_install,
            approval="always",
            mode="写",
        ),
        define_tool(
            domain="skill",
            action="uninstall",
            description=(
                "按 skillId 卸载已安装的 Skill。这是高影响写操作：默认需要用户审批确认，"
                "仅当用户明确要求卸载 / 移除某个技能时调用，执行前在回复中确认目标技能"
                "（公共技能会影响全员使用，私有技能只影响本人）。本人安装的私有技能可直接卸载；"
                "公共技能需要技能管理权限；不存在或对当前用户不可见的技能按不存在处理。"
            ),
            input_model=SkillUninstallInput,
            handler=_uninstall,
            approval="always",
            mode="写",
        ),
    ]
