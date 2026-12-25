"""宿主实现的插件 AI 工具（清单 aiTools ``provider: host``）。

清单 aiTools 默认 provider=t1：声明与实现都在插件 worker。个别工具要写的是核心主数据
（项目配置域），而 T1 worker 对核心服务没有回写通道——这类工具改为「清单声明、宿主实现」：
可见性仍跟插件走（声明在清单 aiTools、权限登记 ``entry.actionPermissions`` 并挂平台权限点），
调用不经 T1 worker，由 invoker（``plugin_ai_tools.register_active_plugin_ai_tools`` 的
``host_action_invoker``）直接落到本模块。信任边界不变：权限门在 invoker 已按触发用户判过，
这里的写路径与项目配置页面写路由同源（同一个 ``CoreProjectConfigService.update_environment``，
同一把互斥锁、同一套校验、同一份变更集）。

当前只承载 ``environment.set-variables``：把 AI 自测得到的运行时值（登录 token 等）写进
**指定环境的**环境变量。只开环境级、不开全局——token 的效域是拿它的那次登录（对环境 A 的
baseUrl 用 A 的测试账号换来的），写全局会在「全局打底、环境覆盖」的合并规则下把 A 的 token
送进其它环境的请求；而「每个环境各一份同名变量」本来就是变量作用域的标准用法，不存在名字
冲突。已有同名变量的更新要求显式 ``overwrite: true``——防模型无意覆盖测试人员手工配置的
变量值；全部动作经服务层落操作日志与版本变更集。
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from wharttest_contracts import ServiceError

from .project_config_routes import _config_recheck

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

#: 宿主工具动作 → 本模块的注册表键。新增宿主工具在这里登记，并在 invoke_host_plugin_action 分派。
ENVIRONMENT_SET_VARIABLES_ACTION = "environment.set-variables"

_HOST_ACTIONS = (ENVIRONMENT_SET_VARIABLES_ACTION,)

# 与 CoreProjectConfigService._clean_entries(kind="variables") 同一条规则：这里的校验为的是
# 给模型可读的报错，服务层写库前会再校验一次（真正的边界）。
_VARIABLE_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_MAX_VALUE_CHARS = 4096
_MAX_SET_ITEMS = 20
_ALLOWED_VALUE_CONTROL = "\n\r\t"
# 回显给模型的已写值截断：模型自己刚提供这些值，回显只为确认，不承担传输职责。
_MAX_ECHO_VALUE_CHARS = 200


def _failure(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "code": code, "message": message}


async def invoke_host_plugin_action(
    rt: PlatformRuntime,
    plugin_id: str,
    action: str,
    payload: dict[str, Any],
    host_scope: dict[str, Any],
) -> dict[str, Any]:
    """宿主工具的统一入口（invoker 已做过触发用户的权限门）。"""
    if action == ENVIRONMENT_SET_VARIABLES_ACTION:
        return await _set_environment_variables(rt, payload, host_scope)
    return _failure("invalid_input", f"未知的宿主工具动作：{action}（可用：{', '.join(_HOST_ACTIONS)}）。")


def _clean_items(raw: Any) -> tuple[list[dict[str, str]], str] | tuple[None, str]:
    """请求体 items 的形状校验：[{key, value}]，键名规则与值字符集与服务层一致。返回 (items, "") 或 (None, 错误)。"""
    if not isinstance(raw, list) or not raw:
        return None, "items 必须是非空数组，每项形如 {key, value}。"
    if len(raw) > _MAX_SET_ITEMS:
        return None, f"一次最多写 {_MAX_SET_ITEMS} 个变量。"
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            return None, f"第 {index} 项必须是 {{key, value}} 对象。"
        key = str(item.get("key") or "").strip()
        value = item.get("value")
        if not key or not _VARIABLE_KEY_RE.match(key):
            return None, (
                f"第 {index} 项变量名不合法：{key[:64]}。变量名以字母或下划线开头，"
                "只含字母 / 数字 / 下划线 / 点 / 连字符，最长 64 字符。"
            )
        if not isinstance(value, str):
            return None, f"第 {index} 项（{key}）的 value 必须是字符串。"
        if len(value) > _MAX_VALUE_CHARS or any(
            ch != "\n" and ch != "\r" and ch != "\t" and not ch.isprintable() for ch in value
        ):
            return None, f"第 {index} 项（{key}）的 value 过长或包含不可打印字符。"
        folded = key.lower()
        if folded in seen:
            return None, f"items 里变量名重复（大小写不敏感）：{key}。"
        seen.add(folded)
        out.append({"key": key, "value": value})
    return out, ""


async def _set_environment_variables(
    rt: PlatformRuntime, payload: dict[str, Any], host_scope: dict[str, Any]
) -> dict[str, Any]:
    config = getattr(getattr(rt, "core", None), "project_config", None)
    list_environments = getattr(config, "list_environments", None)
    update_environment = getattr(config, "update_environment", None)
    if not (callable(list_environments) and callable(update_environment)):
        return _failure("environment_unavailable", "项目环境服务不可用，无法写入环境变量。")
    tenant_id = str(host_scope.get("tenantId") or "").strip() or "t-1"
    project_id = str(host_scope.get("projectId") or "").strip()
    if not project_id:
        return _failure("project_required", "缺少项目上下文，无法定位环境。")
    environment_id = str(payload.get("environmentId") or "").strip()
    if not environment_id:
        return _failure(
            "invalid_input",
            "缺少 environmentId：先经 get_environment 确认环境，把它的 id 带上再调用。",
        )
    items, error = _clean_items(payload.get("items"))
    if items is None:
        return _failure("invalid_input", error or "items 不合法。")
    overwrite = bool(payload.get("overwrite"))

    try:
        listing = await list_environments(tenant_id, project_id)
    except ServiceError as exc:
        return _failure(exc.code, exc.message)
    row = next(
        (item for item in listing.get("items") or [] if str(item.get("id") or "") == environment_id),
        None,
    )
    if row is None:
        return _failure("environment_not_found", "没有查到这个环境：用 get_environment 确认 id 后重试。")

    # 合并在现值上做：新键追加、同名键在 overwrite 时替换原位的值（保留测试人员起的原键名拼写）。
    # 同名判定大小写不敏感——与保存时「同组键不重复」的规则一致。
    merged: list[dict[str, str]] = [
        {"key": str(entry.get("key") or ""), "value": str(entry.get("value") or "")}
        for entry in row.get("variables") or []
        if isinstance(entry, dict) and str(entry.get("key") or "")
    ]
    index_by_key = {entry["key"].lower(): i for i, entry in enumerate(merged)}
    created: list[str] = []
    updated: list[str] = []
    for item in items:
        key = item["key"]
        position = index_by_key.get(key.lower())
        if position is None:
            merged.append(dict(item))
            index_by_key[key.lower()] = len(merged) - 1
            created.append(key)
        elif overwrite:
            merged[position]["value"] = item["value"]
            updated.append(key)
        else:
            return _failure(
                "variable_exists",
                f"变量 {key} 已存在且未改动。确要覆盖已有值，请带 overwrite: true 再调用。",
                # existing 键名单独返回，模型据此决定覆盖还是换名
            ) | {"existing": [key]}

    # 写路径与项目配置页面同源：同一个服务方法（互斥锁、校验、变更集都在里面）；
    # recheck 复用路由模块的入口级复查（可见 404 → 归档 400）。
    actor_id = str(host_scope.get("userId") or "").strip()
    actor_name = str(host_scope.get("userDisplayName") or "").strip() or actor_id
    try:
        await update_environment(
            tenant_id,
            project_id,
            (actor_id, actor_name),
            environment_id,
            {"variables": merged},
            recheck=_config_recheck(rt, project_id),
        )
    except ServiceError as exc:
        return _failure(exc.code, exc.message)

    written = [
        {"key": item["key"], "value": item["value"][:_MAX_ECHO_VALUE_CHARS]}
        for item in items
        if item["key"] in created or item["key"] in updated
    ]
    summary = (
        f"已写入 {len(created) + len(updated)} 个环境变量到「{row.get('name')}」"
        f"（新建 {len(created)}、覆盖 {len(updated)}）。"
    )
    if updated:
        summary += "覆盖的是已有变量值，注意这是测试人员可见的项目配置。"
    return {
        "ok": True,
        "environmentId": environment_id,
        "environmentName": str(row.get("name") or ""),
        "created": created,
        "updated": updated,
        "written": written,
        "totalVariables": len(merged),
        "message": summary,
    }
