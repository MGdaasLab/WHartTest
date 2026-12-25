"""通知里的站内链接：项目层插件页地址的拼装与旧格式归一（零依赖叶子模块）。

前端项目层插件页只认 ``/app/projects/:projectId/p/<slug>`` 一种路由
（``apps/web/src/projectRouteMeta.ts``）；宿主在别处拼这类地址时必须走这里，不能按清单 ``path`` 直拼。
"""

from __future__ import annotations

import re
from urllib.parse import quote, unquote

PROJECTS_PATH = "/app/projects"
# 项目层插件页里把插件 slug 与宿主内置模块（overview / versions / …）隔开的固定段，与前端 PROJECT_PLUGIN_SEGMENT 一致。
PROJECT_PLUGIN_SEGMENT = "p"


def project_plugin_page_link(project_id: str, slug: str, query: str = "") -> str:
    """项目层插件页的站内链接：``/app/projects/<projectId>/p/<slug><query>``。

    ``slug`` 必须是 composition 下发给前端的那一个（显式 ``slug``、撞名改写后都不等于清单 ``path`` 的末段）；
    ``query`` 是以 ``?`` 开头的查询串，形态由调用方保证。
    """
    return (
        f"{PROJECTS_PATH}/{quote(project_id, safe='')}/{PROJECT_PLUGIN_SEGMENT}"
        f"/{quote(slug, safe='')}{query}"
    )


# 2026-12-22 之前宿主把项目级插件事件拼成 ``/app/projects/<projectId><清单 link><linkQuery>``：项目 id 之后
# 直接跟清单 path，少了 ``/p/<slug>`` 段，前端路由认不出（点了是 404）。
_LEGACY_PLUGIN_LINK_RE = re.compile(
    r"^/app/projects/(?P<project>[^/?#]+)/(?P<page>[^/?#]+)(?P<tail>[^?#]*)(?P<query>\?.*)?$"
)


def normalize_legacy_plugin_link(link: str, *, plugin_id: str, project_id: str) -> str:
    """把升级前落库的项目级插件事件链接归一到现行路由；其余链接原样返回。

    只认「插件事件 × 链接里的项目 id 与事件的项目一致 × 项目 id 之后的第一段不是 ``p``」这一种形状，
    新格式链接、平台级事件链接都不受影响。slug 取那第一段（清单 ``path`` 的末段）：内置插件的 slug 都等于它；
    显式声明了别的 slug 或撞名被改写的第三方插件仍落空，与修复前一样。投递记录默认保留 30 天，
    2027-01 之后不再有这种存量，届时可以连同这段一起删掉。
    """
    if not link or not plugin_id or not project_id:
        return link
    match = _LEGACY_PLUGIN_LINK_RE.match(link)
    if match is None or match["page"] == PROJECT_PLUGIN_SEGMENT:
        return link
    if unquote(match["project"]) != project_id:
        return link
    return project_plugin_page_link(project_id, match["page"], match["query"] or "")
