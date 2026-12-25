"""项目概览（``/overview``）的服务规则：汇总数字、项目级共享的卡片集合与按用户保存的卡片摆放（``docs/PROJECT-CONFIG.md`` §11）。

本模块是 :class:`CoreProjectConfigService` 的概览这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_commit`` / ``_settle`` / ``_index`` / ``_stamp`` …）、校验辅助与入口装饰器在 ``service`` /
``service_base``；仓库的同步错误形状沿用仓库模块的 ``_sync_error``。

- 汇总数字全部从现有的版本表 / 仓库表直接算，**不出网**；``repos.syncing`` 是进程内正在同步的仓库数。
- 卡片集合（``core_project_overview_cards``）是项目级共享文档：图表卡的定义清单（id / 指标 / 类型 / 样式）按
  ``(tenant_id, project_id)`` 至多一行，写权限在路由层收口（RBAC 点 ``project.overview.manage`` ∪ 项目内负责人 /
  成员系统角色「管理员」）；底座两卡恒在、不在文档里。保存带乐观锁 ``version``（GET 回给前端的那份行内 ``rev``），
  后到的保存者 409 ``cards_version_conflict``——共享文档最后写入胜会把别人刚加 / 刚删的卡静默吞掉。
- 布局（摆放偏好）是用户自己的视图偏好：按认证上下文里的用户 id 存取（不信任请求体里的用户标识），同一用户同一项目
  至多一行，最后写入胜；不改项目数据，所以只要求 ``project.view``。
- 布局是自由网格：``items`` 里每张卡是 ``{id, x, y, w, h}``，``x`` / ``y`` 是格子坐标（0 起），``w`` / ``h`` 是跨格数。
  画布有几列由前端按窗口宽度决定并存成格子坐标，服务端只做形状与边界校验、不解释布局（上限只防滥用）。
- 布局带模型版本 ``v``：``2`` = 12 列方形格（当前前端），缺省 / ``1`` = 旧版 3 列 / 240px 行高。
  服务端只原样存取；旧版换算（放大）由前端在读取时做，这样缓存里的旧页面照常能读、新页面读到旧存档也不丢位置。
  但旧口径请求不能覆盖已经按 v2 存下的那份（409 ``layout_version_conflict``）：旧缓存页读到 v2 坐标后
  按 3 列钳制再写回来会把坐标口径整体写坏（WHTEST-1258）；旧页面刷新拿到新 bundle 后即可继续编辑。
- v2 布局可带 ``charts``（兼容部署窗口里的旧 bundle：图表定义随个人布局存的那一份）；新前端的图表定义只存
  项目级卡片集合，保存布局不再携带 ``charts``，读取时前端也只认 ``items`` / ``hidden``。
- 校验任一处不过即 400 ``invalid_layout`` / ``invalid_cards``：静态文案、不回显请求体（布局与卡片集合里的 id 都是用户可控字符串）。
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .service_base import Actor, Recheck, _fail, _guarded, _Lifecycle, _object, _settled
from .service_metrics import MAX_METRIC_KEY, PLUGIN_METRIC_KEY_RE, SYSTEM_METRIC_KEY_RE
from .service_repos import _sync_error
from .store import ConfigStore

if TYPE_CHECKING:
    from .service import _Index

MAX_LAYOUT_ITEMS = 100  # items、hidden 与 charts 各自的上限
MAX_CARD_ID = 120  # 卡片 id 的最大长度
MAX_CHART_TITLE = 60  # 图表标题的最长字符数
_CARD_ID_RE = re.compile(r"[A-Za-z0-9_.:-]+")
_CHART_COLOR_RE = re.compile(r"#[0-9a-fA-F]{6}")
# 图形粗细 / 尺寸都按整数范围收口，前端换算成 G2 需要的比例或像素值。
_CHART_STYLE_RANGES = {
    "lineWidth": (1, 8),
    "barWidth": (20, 90),
    "pointSize": (3, 10),
    "ringWidth": (15, 70),
    "gaugeWidth": (10, 40),
    "progressHeight": (20, 90),
    "chartWidth": (40, 100),
    "chartHeight": (40, 100),
}


def _chart_color_count(chart_type: str) -> int:
    """图表颜色数量跟前端示例的分类数走：数字卡 / 仪表盘 / 进度条 1、饼 / 环图 4、序列图 2。"""
    if chart_type in {"stat", "gauge", "progress"}:
        return 1
    if chart_type in {"pie", "donut"}:
        return 4
    return 2

# 图表类型与示例变体只作为视图偏好存取；渲染组件与数据都在前端（指标取数见 service_metrics / 路由层）。
CHART_TYPES = ("stat", "line", "area", "column", "bar", "pie", "donut", "scatter", "radar", "gauge", "progress")
CHART_VARIANTS = {
    "stat": ("stat-basic",),
    "line": ("line-basic", "line-smooth", "line-square", "line-filled"),
    "area": ("area-basic", "area-gradient", "area-percent", "area-stack"),
    "column": ("column-basic", "column-background", "column-value", "column-stack"),
    "bar": ("bar-basic", "bar-background", "bar-shadow", "bar-spacing"),
    "pie": ("pie-basic", "pie-label", "pie-quarter", "pie-pattern"),
    "donut": ("donut-basic", "donut-thick", "donut-half", "donut-label"),
    "scatter": ("scatter-basic", "scatter-bubble", "scatter-soft", "scatter-grid"),
    "radar": ("radar-basic", "radar-points", "radar-filled", "radar-smooth"),
    "gauge": ("gauge-basic", "gauge-segment", "gauge-gradient", "gauge-thick"),
    "progress": ("progress-bar", "progress-ring", "progress-area", "progress-column"),
}
# 自由网格的边界（只防滥用）：格子坐标 0..999，跨格 1..99。画布实际列数（12 / 2 / 1）由前端按窗口决定。
MAX_GRID_POS = 999
MAX_GRID_SPAN = 99
# 布局模型版本：2 = 12 列方形格（当前）；1 / 缺省 = 旧版 3 列、240px 行高
LAYOUT_VERSIONS = (1, 2)
VERSION_STATUSES = ("active", "locked", "released", "archived")
FAILING_LIMIT = 5  # 汇总里失败仓库清单最多列几条


# ----------------------------------------------------------------------
# 入参 / 出参形状
# ----------------------------------------------------------------------


def _card_id(value: Any, code: str = "invalid_layout") -> str:
    """卡片 id：1–120 个字符，只许 ``A-Za-z0-9_.:-``（``fullmatch`` 把结尾换行也挡在外面）。"""
    if not isinstance(value, str) or len(value) > MAX_CARD_ID or _CARD_ID_RE.fullmatch(value) is None:
        raise _fail(code)
    return value


def _grid_int(value: Any, low: int, high: int) -> int:
    """格子坐标 / 跨格数：整数、落在 ``low..high`` 里（``bool`` 是 ``int`` 的子类，先挡掉）。"""
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _fail("invalid_layout")
    return value


def _legacy_width(value: Any) -> int | None:
    """旧版 ``{id, w}`` 里的宽度（部署窗口里旧缓存页面还会这么存）：1 / 2 / 3，其余返回 None。"""
    if isinstance(value, bool) or not isinstance(value, int) or value not in (1, 2, 3):
        return None
    return value


def _chart_input(value: Any, code: str = "invalid_layout") -> dict[str, Any]:
    """归一一张图表配置：只保留契约里的样式键（id 是否在场 / 全局唯一由调用方判定）。

    标题去首尾空白后至多 60 字；旧 ``color`` 与新 ``colors`` 只收 ``#RRGGBB``；三个开关只收布尔值；线宽、柱宽、点大小、环宽、弧带厚度、进度条厚度与图表宽高按整数范围收口。
    空配置不会出现（空数组在外层省略）。``code`` 是本路径校验失败的错误码（布局 ``invalid_layout`` / 卡片集合 ``invalid_cards``）。
    """
    if not isinstance(value, dict):
        raise _fail(code)
    chart_id = _card_id(value.get("id"), code)
    chart_type = value.get("type")
    if chart_type not in CHART_TYPES:
        raise _fail(code)
    chart: dict[str, Any] = {"id": chart_id, "type": chart_type}
    # metric 是图表卡绑定的指标 key（service_metrics 的两条正则）：服务端只校验形状、不解释指标是否存在。
    raw_metric = value.get("metric")
    if raw_metric is not None:
        if not isinstance(raw_metric, str) or len(raw_metric) > MAX_METRIC_KEY or (
            SYSTEM_METRIC_KEY_RE.fullmatch(raw_metric) is None
            and PLUGIN_METRIC_KEY_RE.fullmatch(raw_metric) is None
        ):
            raise _fail(code)
        chart["metric"] = raw_metric
    raw_variant = value.get("variant")
    if raw_variant is not None:
        if not isinstance(raw_variant, str) or raw_variant not in CHART_VARIANTS[chart_type]:
            raise _fail(code)
        chart["variant"] = raw_variant
    raw_title = value.get("title")
    if raw_title is not None:
        if not isinstance(raw_title, str):
            raise _fail(code)
        title = raw_title.strip()
        if len(title) > MAX_CHART_TITLE:
            raise _fail(code)
        if title:
            chart["title"] = title
    raw_color = value.get("color")
    if raw_color is not None and (
        not isinstance(raw_color, str) or _CHART_COLOR_RE.fullmatch(raw_color) is None
    ):
        raise _fail(code)
    raw_colors = value.get("colors")
    if raw_colors is not None:
        color_count = _chart_color_count(chart_type)
        if (
            not isinstance(raw_colors, list)
            or len(raw_colors) != color_count
            or any(not isinstance(color, str) or _CHART_COLOR_RE.fullmatch(color) is None for color in raw_colors)
        ):
            raise _fail(code)
        chart["colors"] = raw_colors
    elif raw_color is not None:
        chart["color"] = raw_color
    for key in ("smooth", "stack", "legend"):
        flag = value.get(key)
        if flag is None:
            continue
        if not isinstance(flag, bool):
            raise _fail(code)
        chart[key] = flag
    for key, (minimum, maximum) in _CHART_STYLE_RANGES.items():
        number = value.get(key)
        if number is None:
            continue
        if isinstance(number, bool) or not isinstance(number, int) or not minimum <= number <= maximum:
            raise _fail(code)
        chart[key] = number
    return chart


def _layout_input(value: Any) -> dict[str, Any]:
    """请求体里的 ``layout``：``{v?, items: [...], hidden: [id], charts?: [...]}``，三个数组都可省略。

    ``v`` 是布局模型版本（1 / 2，缺省 1 = 旧版 3 列画布）；服务端只原样存取，不换算坐标。
    ``items`` 与 ``hidden`` 各 ≤ 100 项；``x`` / ``y`` 是 0..999 的格子坐标，``w`` / ``h`` 是 1..99 的跨格数；
    两处各自不得重复，同一个 id 也不能既在 ``items`` 又在 ``hidden``。返回归一后的布局（item 只保留五个键）。
    ``charts`` 只属于 v2，至多 100 项；id 全局唯一且必须在 ``items`` / ``hidden`` 里。空数组在返回值里省略，
    但调用方仍可用原始请求键是否存在区分「显式清空」与「省略后保留现存样式」。
    部署窗口里旧缓存页面的 item 只有 ``{id, w}``（w 1 / 2 / 3）：按旧口径的宽高（3 列 = 两行高）归一化，
    x = 0、按条目顺序纵向叠在已有矩形下方——旧前端保存不再整份 400，刷新后自愈。旧形状只属于 v1，
    ``v`` 声明为 2 却夹带 ``{id, w}`` 条目时整份 400（不猜坐标口径）。
    """
    if not isinstance(value, dict):
        raise _fail("invalid_layout")
    version = value.get("v", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version not in LAYOUT_VERSIONS:
        raise _fail("invalid_layout")
    items, hidden = value.get("items", []), value.get("hidden", [])
    if (
        not isinstance(items, list)
        or not isinstance(hidden, list)
        or len(items) > MAX_LAYOUT_ITEMS
        or len(hidden) > MAX_LAYOUT_ITEMS
    ):
        raise _fail("invalid_layout")
    seen: set[str] = set()
    parsed: list[tuple[str, dict[str, int] | None, int]] = []
    # 已经显式落位的矩形占到哪一行：旧版条目从它下面开始叠
    bottom = 0
    legacy_seen = False
    for item in items:
        if not isinstance(item, dict):
            raise _fail("invalid_layout")
        card_id = _card_id(item.get("id"))
        if card_id in seen:
            raise _fail("invalid_layout")
        seen.add(card_id)
        if any(key in item for key in ("x", "y", "h")):
            # 带位置 / 高度键就按新形状整体校验：缺一个都 400（不把半新半旧的形状猜成旧版）
            rect = {
                "x": _grid_int(item.get("x"), 0, MAX_GRID_POS),
                "y": _grid_int(item.get("y"), 0, MAX_GRID_POS),
                "w": _grid_int(item.get("w"), 1, MAX_GRID_SPAN),
                "h": _grid_int(item.get("h"), 1, MAX_GRID_SPAN),
            }
            bottom = max(bottom, rect["y"] + rect["h"])
            parsed.append((card_id, rect, 0))
            continue
        legacy = _legacy_width(item.get("w"))
        if legacy is None:
            raise _fail("invalid_layout")
        legacy_seen = True
        parsed.append((card_id, None, legacy))
    if legacy_seen and version != 1:
        # 旧形状的 w 是旧口径（3 列 = 两行高），v2 里没有这个口径：声明 v2 还带旧条目就不猜
        raise _fail("invalid_layout")
    ordered: list[dict[str, Any]] = []
    for card_id, rect, legacy in parsed:
        if rect is None:
            rect = {"x": 0, "y": bottom, "w": legacy, "h": 2 if legacy == 3 else 1}
            bottom += rect["h"]
        ordered.append({"id": card_id, **rect})
    hidden_ids: list[str] = []
    for raw in hidden:
        card_id = _card_id(raw)
        if card_id in seen:
            raise _fail("invalid_layout")
        seen.add(card_id)
        hidden_ids.append(card_id)
    charts: list[dict[str, Any]] = []
    if "charts" in value:
        raw_charts = value.get("charts")
        if version != 2 or not isinstance(raw_charts, list) or len(raw_charts) > MAX_LAYOUT_ITEMS:
            raise _fail("invalid_layout")
        chart_ids: set[str] = set()
        for raw_chart in raw_charts:
            chart = _chart_input(raw_chart)
            if chart["id"] not in seen or chart["id"] in chart_ids:
                raise _fail("invalid_layout")
            chart_ids.add(chart["id"])
            charts.append(chart)
    layout: dict[str, Any] = {"v": version, "items": ordered, "hidden": hidden_ids}
    if charts:
        layout["charts"] = charts
    return layout


def _load_layout(text: Any) -> dict[str, Any] | None:
    """读回 ``layout_json`` / ``cards_json``；认不出（不是 JSON 对象）按「没存过」处理，前端回落到默认值。"""
    try:
        value = json.loads(text) if isinstance(text, str) and text else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# 卡片集合里图表卡 id 的保留字：底座两卡恒在、`changes` 已退役（与前端 OverviewPage.layout.ts 同一份口径）——
# 一个 id 只对应一张卡，撞名的图表定义整份 400。
_RESERVED_CARD_IDS = frozenset({"versions", "repos", "changes"})


def _cards_input(value: Any) -> dict[str, Any]:
    """请求体里的 ``cards``：``{charts: [...]}``（项目级卡片集合；底座两卡恒在、不在文档里）。

    ``charts`` 可省略（= 清空，显式存一份空集合）；每项与布局里的图表配置同一条校验（``_chart_input``），
    id 全局唯一、不得与保留字撞名。返回归一后的文档（只含 ``charts``）。
    """
    if not isinstance(value, dict):
        raise _fail("invalid_cards")
    raw_charts = value.get("charts", [])
    if not isinstance(raw_charts, list) or len(raw_charts) > MAX_LAYOUT_ITEMS:
        raise _fail("invalid_cards")
    charts: list[dict[str, Any]] = []
    chart_ids: set[str] = set()
    for raw_chart in raw_charts:
        chart = _chart_input(raw_chart, "invalid_cards")
        if chart["id"] in chart_ids or chart["id"] in _RESERVED_CARD_IDS:
            raise _fail("invalid_cards")
        chart_ids.add(chart["id"])
        charts.append(chart)
    return {"charts": charts}


def _summary(
    index: _Index, tenant_id: str, project_id: str, syncing: set[tuple[str, str, str, str]]
) -> dict[str, Any]:
    """汇总：版本总数与各状态数量、仓库的同步成败与在途数、最近一次成功同步时间、失败仓库清单（最多 5 条）。"""
    by_status: dict[str, int] = dict.fromkeys(VERSION_STATUSES, 0)
    for version in index.versions:
        if version["status"] in by_status:
            by_status[version["status"]] += 1
    failed = [repo for repo in index.ordered_repos if repo["sync_status"] == "failed"]
    synced = [repo["synced_at"] for repo in index.repos if repo["synced_at"]]
    return {
        "versions": {"total": len(index.versions), "byStatus": by_status},
        "repos": {
            "total": len(index.repos),
            "ok": sum(1 for repo in index.repos if repo["sync_status"] == "ok"),
            "failed": len(failed),
            "syncing": sum(1 for key in syncing if key[:2] == (tenant_id, project_id)),
            "lastSyncedAt": max(synced) if synced else None,
            "failing": [
                {"id": repo["id"], "name": repo["name"], "error": _sync_error(repo["sync_error_json"])}
                for repo in failed[:FAILING_LIMIT]
            ],
        },
    }


class _OverviewMixin:
    """概览汇总、布局与卡片集合的五个公开方法。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；
    下面几行只是注解，不起赋值作用。"""

    _store: ConfigStore
    _syncing: set[tuple[str, str, str, str]]
    _lifecycle: _Lifecycle

    @_guarded
    @_settled
    async def overview_summary(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        """项目概览的汇总数字：只读版本表 / 仓库表与进程内的同步在途记录，不出网。"""
        index = await self._index(tenant_id, project_id, secrets=False)
        return _summary(index, tenant_id, project_id, self._syncing)

    @_guarded
    @_settled
    async def get_overview_layout(self, tenant_id: str, project_id: str, user_id: str) -> dict[str, Any]:
        """这个用户在这个项目上的布局；从没存过 → ``{"layout": None}``。"""
        row = await self._io(self._store.get_layout, tenant_id, project_id, user_id)
        if row is None:
            return {"layout": None}
        return {"layout": _load_layout(row["layout_json"]), "updatedAt": row["updated_at"]}

    @_guarded
    @_settled
    async def save_overview_layout(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        """保存布局（最后写入胜）：用户取 ``actor[0]``（认证上下文），请求体里的任何用户标识都不看。

        与其它创建类请求一样登记在途、经互斥区落库：项目在校验请求体期间被删除过 → 404，一行不写。
        """
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            raw_layout = _object(body).get("layout")
            layout = _layout_input(raw_layout)
            # 归一化会省略空数组；用原始键区分「显式 charts: [] 清空」和「旧/新页面省略该键时保留现存样式」。
            charts_provided = isinstance(raw_layout, dict) and "charts" in raw_layout
            stamp = self._stamp()

            async def _put() -> dict[str, Any]:
                # 旧口径请求（v1 / 不带 v）不能覆盖已经按 v2 存下的那份：部署窗口里旧缓存页读到的是 v2 坐标，
                # 被它按 3 列钳制后再原样写回，新页面会把这份错位坐标再按 v1 → v2 放大，位置全错且无法还原。
                # 读现存与写入在同一互斥区内，新旧两个标签页的并发请求不会互相穿过（WHTEST-1258）。
                if layout["v"] == 1:
                    existing = await self._io(self._store.get_layout, tenant_id, project_id, actor[0])
                    stored = _load_layout(existing["layout_json"]) if existing is not None else None
                    if isinstance(stored, dict) and stored.get("v") == 2:
                        raise _fail("layout_version_conflict", http_status=409)
                elif layout["v"] == 2 and not charts_provided:
                    # 请求省略 charts 时在同一互斥区内读现存并带过来，避免旧前端 / 只改位置的保存把图表样式抹掉。
                    existing = await self._io(self._store.get_layout, tenant_id, project_id, actor[0])
                    stored = _load_layout(existing["layout_json"]) if existing is not None else None
                    stored_charts = stored.get("charts") if isinstance(stored, dict) else None
                    if isinstance(stored_charts, list) and stored_charts:
                        # 不重新绑定嵌套函数外的 layout；归一后的布局本来就是这次请求独占的字典。
                        layout["charts"] = stored_charts
                return await self._io(
                    self._store.put_layout,
                    {
                        "id": f"pol-{uuid4().hex}",
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "user_id": actor[0],
                        "layout_json": json.dumps(layout, ensure_ascii=False),
                        "created_at": stamp,
                        "created_by": actor[0],
                        "updated_at": stamp,
                    },
                )

            row = await self._commit(pending, recheck, _put)
            return {"layout": layout, "updatedAt": row["updated_at"]}
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def get_overview_cards(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        """这个项目的卡片集合（项目级共享）；从没存过 → ``{"cards": None, "version": None}``。"""
        row = await self._io(self._store.get_cards, tenant_id, project_id)
        if row is None:
            return {"cards": None, "version": None}
        return {"cards": _load_layout(row["cards_json"]), "version": row["rev"], "updatedAt": row["updated_at"]}

    @_guarded
    @_settled
    async def save_overview_cards(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        """保存卡片集合（项目级共享文档，乐观锁）：请求体必须带 ``version``（GET 回给前端的那份 ``version``）。

        现存行的 ``rev`` 与它不等（或没带）→ 409 ``cards_version_conflict``、一行不写——卡片集合是共享文档，
        最后写入胜会把别人刚加 / 刚删的图表卡静默吞掉，必须让后到的保存者先刷新。首次创建没有可比对的现存行，
        任何 ``version`` 都收；并发的首次创建由唯一索引挡住（``UniqueConflict`` → 409）。与其它创建类请求一样
        登记在途、经互斥区落库：项目在校验请求体期间被删除过 → 404，一行不写。
        """
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            payload = _object(body)
            cards = _cards_input(payload.get("cards"))
            version = payload.get("version")
            if version is not None and (isinstance(version, bool) or not isinstance(version, int) or version < 0):
                raise _fail("invalid_cards")
            stamp = self._stamp()

            async def _put() -> dict[str, Any]:
                # 读现存与写入在同一互斥区内：两个管理员并发保存不会互相穿过（先到的落库，后到的 409）。
                existing = await self._io(self._store.get_cards, tenant_id, project_id)
                if existing is not None:
                    if version is None or existing["rev"] != version:
                        raise _fail("cards_version_conflict", http_status=409)
                    rev = existing["rev"] + 1
                else:
                    rev = 1
                return await self._io(
                    self._store.put_cards,
                    {
                        "id": f"poc-{uuid4().hex}",
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "cards_json": json.dumps(cards, ensure_ascii=False),
                        "rev": rev,
                        "created_at": stamp,
                        "created_by": actor[0],
                        "updated_at": stamp,
                    },
                )

            row = await self._commit(pending, recheck, _put)
            return {"cards": cards, "version": row["rev"], "updatedAt": row["updated_at"]}
        finally:
            self._lifecycle.end(pending)
