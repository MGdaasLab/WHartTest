"""默认受众里的当事人解析（docs/NOTIFICATIONS.md §3 / §12）。

哪些写路由要在请求执行前取项目成员名单（删除项目、移出成员之后名单已经不在了），以及怎么从请求前后的名单
求出当事人。纯函数、零 IO：读身份服务由宿主与通知服务做，这里只认字典。
"""

from __future__ import annotations

import re
from urllib.parse import unquote

# (方法, 路径正则, 路由模板)。模板必须与 ROUTE_BINDINGS 里的真实路由一致（测试会校验）。
# 前六条是成员或项目生命周期事件，后两条是可能整份替换成员的路由（请求体带成员列表）。
SUBJECT_ROUTES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("DELETE", re.compile(r"^/api/v1/projects/([^/]+)$"), "/api/v1/projects/{project_id}"),
    (
        "POST",
        re.compile(r"^/api/v1/projects/([^/]+)/archive$"),
        "/api/v1/projects/{project_id}/archive",
    ),
    (
        "POST",
        re.compile(r"^/api/v1/projects/([^/]+)/restore$"),
        "/api/v1/projects/{project_id}/restore",
    ),
    (
        "POST",
        re.compile(r"^/api/v1/projects/([^/]+)/members$"),
        "/api/v1/projects/{project_id}/members",
    ),
    (
        "DELETE",
        re.compile(r"^/api/v1/projects/([^/]+)/members/([^/]+)$"),
        "/api/v1/projects/{project_id}/members/{member_name}",
    ),
    (
        "PUT",
        re.compile(r"^/api/v1/projects/([^/]+)/members/([^/]+)/owner$"),
        "/api/v1/projects/{project_id}/members/{member_name}/owner",
    ),
    (
        "PUT",
        re.compile(r"^/api/v1/projects/([^/]+)/members$"),
        "/api/v1/projects/{project_id}/members",
    ),
    ("PUT", re.compile(r"^/api/v1/projects/([^/]+)$"), "/api/v1/projects/{project_id}"),
)

# 请求成功后还要再取一次名单的路由（用来算整份替换的增删差集）。
# 新建项目也带成员（请求体内联建成员）：成功后按响应里的项目 id 取一次名单，合成「被加入项目」。
_AFTER_TEMPLATES: frozenset[str] = frozenset(
    {
        "/api/v1/projects",
        "/api/v1/projects/{project_id}/members",
        "/api/v1/projects/{project_id}",
    }
)


def subject_capture_route(method: str, path: str) -> tuple[str, str] | None:
    """需要「请求执行前取成员名单」的路由：返回 (路由模板, 项目 id)，否则 None。

    与 ``catalog.single_object_route`` 同一做法：请求还没进路由、拿不到路径参数，所以对原始路径做正则，
    匹配段 unquote（成员名、项目 id 可能带中文或百分号编码）。要不要真的取名单（有没有默认受众或
    规则订阅）由调用方结合 ``catalog`` 判断，这里只负责认路由。新建项目（POST /api/v1/projects）
    没有路径里的项目 id，请求前没有名单可取；它的名单在成功后按响应里的项目 id 取（见
    ``needs_members_after``）。
    """
    for http_method, pattern, template in SUBJECT_ROUTES:
        if http_method != method.upper():
            continue
        matched = pattern.match(path)
        if matched:
            return template, unquote(matched.group(1))
    return None


def needs_members_after(template: str) -> bool:
    """该路由成功后要不要再取一次成员名单（整份替换成员求差集 / 新建项目合成加入事件）。"""
    return template in _AFTER_TEMPLATES


def member_diff(
    before: dict[str, str], after: dict[str, str]
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """请求前后的成员名单差集：返回 (移出, 加入)，各是按成员名排序的 (成员名, user_id)。

    名单是 ``{成员名: user_id}``；按 user_id 比较（没有 user_id 的遗留成员行不参与）。
    """
    before_ids = {uid: name for name, uid in before.items() if uid}
    after_ids = {uid: name for name, uid in after.items() if uid}
    removed = sorted(
        ((name, uid) for uid, name in before_ids.items() if uid not in after_ids),
        key=lambda item: item[0],
    )
    added = sorted(
        ((name, uid) for uid, name in after_ids.items() if uid not in before_ids),
        key=lambda item: item[0],
    )
    return removed, added


def member_role_diff(before: dict[str, str], after: dict[str, str]) -> list[tuple[str, str]]:
    """请求前后成员角色有变化的行：按成员名排序的 (成员名, 新角色)。

    角色表是 ``{成员名: 项目角色}``；只在前后都存在的成员里比（增删由 ``member_diff`` 负责），
    角色值按服务端归一化后的现状比较。
    """
    changed = [
        (name, str(after[name] or ""))
        for name in after
        if name in before and str(before[name] or "") != str(after[name] or "")
    ]
    return sorted(changed, key=lambda item: item[0])
