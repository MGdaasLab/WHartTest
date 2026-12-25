"""项目概览的指标注册表与系统指标取数（``docs/项目配置规范.md`` §11「指标」、``docs/前端插件契约.md`` §9）。

概览图表卡的数据源：插件不再绘制概览卡片，改为声明并供数「指标」；基座统一绘制图表。

- **指标来源两类**：系统指标（本模块的注册表，从版本 / 仓库表现算，不出网）与插件指标（清单顶层
  ``overview.metrics`` 声明，数据经插件 HTTP 通道转发 worker 动作 ``overview/metric``——转发与载荷校验在
  路由层 ``project_overview_routes``，本模块提供解析与归一的纯函数）。
- **指标 key**：``system:<metricId>`` / ``plugin:<pluginId>:<metricId>``。布局 charts 里的 ``metric`` 只存 key；
  服务端不解释它是否存在（与卡片 id 同一哲学），数据接口查不到才 404 ``metric_not_found``。
- **数据格式**三种（决定可选图表类型）：``number``（value + 可空 total）→ 数字卡 / 仪表盘 / 进度条；
  ``series``（≤200 点，可多序列）→ 折线 / 面积 / 柱状 / 条形；``distribution``（≤200 项）→ 饼 / 环 / 柱状 / 条形。
  比率类 ``number`` 指标的口径是「value 为百分比（0–100）、total 为 100」，分母为 0 时 total 为 ``None``；
  分母在**另一个插件**的比率指标经清单 ``overview.metrics[].denominator`` 声明，宿主取两边的数后合成
  （``compose_ratio_metric``）——两个插件互不可见。
  插件返回的载荷按不可信输入处理：形状不对整包 ``metric_data_invalid``（502），超限条目截断、超长文本截断、
  多余键剥掉（fail-closed，不透传 worker 的原始对象）。
- 系统指标的标签（分布项）双语固定：zh 直给中文、``labelEn`` 给英文，前端按界面语言取。
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any

from .service_base import _fail, _guarded, _settled

if TYPE_CHECKING:
    from .service import _Index

# 系统指标注册表：(metricId, format, zh 名, en 名, 适配图表)。按《质量指标》清单收口后只剩版本两条
# （仓库信息由底座「代码仓库」卡与汇总接口呈现，不再作为概览指标）；适配图表逐条声明——
# 计数只给数字卡，构成占比给饼 / 环 / 柱 / 条。
SYSTEM_METRICS: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
    ("versions-total", "number", "版本总数", "Total versions", ("stat",)),
    ("versions-by-status", "distribution", "版本状态分布", "Versions by status", ("pie", "donut", "column", "bar")),
)
SYSTEM_METRIC_IDS = frozenset(entry[0] for entry in SYSTEM_METRICS)

METRIC_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")
PLUGIN_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
MAX_METRIC_KEY = 160

#: series / distribution 条目上限（超出截断，与前端图表的显示密度匹配）。
MAX_METRIC_ENTRIES = 200
_LABEL_MAX = 120
_LABEL_EN_MAX = 120
_SERIES_NAME_MAX = 60
# 布局 charts 与查询参数里的指标 key；插件 id 里允许 ``.`` / ``-``（如 com.wharttest.test-cases）。
SYSTEM_METRIC_KEY_RE = re.compile(r"system:[a-z0-9][a-z0-9_-]{0,63}\Z")
PLUGIN_METRIC_KEY_RE = re.compile(r"plugin:[A-Za-z0-9][A-Za-z0-9_.-]{0,99}:[a-z0-9][a-z0-9_-]{0,63}\Z")

# 控制字符与 Unicode Bidi 覆写不进显示文本（对齐 interop_schema 的不可信文本清洗口径）。
_UNSAFE_TEXT_RE = re.compile(r"[\x00-\x1f\x7f\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069]")

_VERSION_STATUS_LABELS: tuple[tuple[str, str, str], ...] = (
    ("active", "进行中", "Active"),
    ("locked", "已锁定", "Locked"),
    ("released", "已发布", "Released"),
    ("archived", "已归档", "Archived"),
)
def system_metrics_meta() -> list[dict[str, str]]:
    """系统指标目录（插件部分由路由层按启用的插件清单装配）。"""
    return [
        {
            "key": f"system:{metric_id}",
            "format": fmt,
            "name": name,
            "nameEn": name_en,
            "charts": list(charts),
        }
        for metric_id, fmt, name, name_en, charts in SYSTEM_METRICS
    ]


def parse_metric_key(key: Any) -> tuple[str, str, str | None]:
    """指标 key → (来源, metricId, pluginId|None)。形状不过 → 400 ``invalid_metric``。"""
    if not isinstance(key, str) or not key or len(key) > MAX_METRIC_KEY:
        raise _fail("invalid_metric")
    if SYSTEM_METRIC_KEY_RE.fullmatch(key):
        return "system", key.removeprefix("system:"), None
    if PLUGIN_METRIC_KEY_RE.fullmatch(key):
        body = key.removeprefix("plugin:")
        plugin_id, _, metric_id = body.partition(":")
        # '..' 与首尾的点会让 key 在展示层造成路径穿越的错觉（也拦住 com.acme.. 这类坏 id）。
        if (
            ".." not in plugin_id
            and not plugin_id.startswith(".")
            and not plugin_id.endswith(".")
            and PLUGIN_ID_RE.fullmatch(plugin_id)
            and METRIC_ID_RE.fullmatch(metric_id)
        ):
            return "plugin", metric_id, plugin_id
    raise _fail("invalid_metric")


def validate_version_id_param(value: Any) -> str | None:
    """查询参数 ``versionId``：可选；给了就必须像卡片 id 一样干净（字母数字与 ``_.:-``，≤120）。"""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or len(value) > 120 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", value):
        raise _fail("invalid_version_id")
    return value


def _clean_text(value: Any, max_len: int) -> str | None:
    """不可信显示文本：剥控制字符 / Bidi 覆写、截到上限；空串按缺失处理。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise _fail("metric_data_invalid", http_status=502)
    cleaned = _UNSAFE_TEXT_RE.sub("", value).strip()
    return cleaned[:max_len] if cleaned else None


def _finite_number(value: Any) -> float:
    """有限数字（``bool`` 不是数字；NaN / Inf 拒绝——它们进不了 G2 的比例尺）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _fail("metric_data_invalid", http_status=502)
    return value


def normalize_metric_data(metric_key: str, declared_format: str, raw: Any) -> dict[str, Any]:
    """worker 返回的原始对象 → 归一后的指标载荷（``metric`` 键由宿主补上）。

    形状不过（非对象、``format`` 与声明不符、条目缺字段 / 值非法）整包 ``metric_data_invalid``（502）；
    条目数超 ``MAX_METRIC_ENTRIES`` 截断，``label`` / ``series`` 超长截断——只影响显示密度，不算形状错误。
    """
    if not isinstance(raw, dict):
        raise _fail("metric_data_invalid", http_status=502)
    if raw.get("format") != declared_format:
        raise _fail("metric_data_invalid", http_status=502)
    if declared_format == "number":
        total = raw.get("total")
        return {
            "metric": metric_key,
            "format": "number",
            "value": _finite_number(raw.get("value")),
            "total": None if total is None else _finite_number(total),
        }
    if declared_format == "series":
        points_raw = raw.get("points")
        if not isinstance(points_raw, list):
            raise _fail("metric_data_invalid", http_status=502)
        points: list[dict[str, Any]] = []
        for point in points_raw[:MAX_METRIC_ENTRIES]:
            if not isinstance(point, dict):
                raise _fail("metric_data_invalid", http_status=502)
            label = _clean_text(point.get("label"), _LABEL_MAX)
            if label is None:
                raise _fail("metric_data_invalid", http_status=502)
            entry: dict[str, Any] = {"label": label, "value": _finite_number(point.get("value"))}
            label_en = _clean_text(point.get("labelEn"), _LABEL_EN_MAX)
            if label_en:
                entry["labelEn"] = label_en
            series = _clean_text(point.get("series"), _SERIES_NAME_MAX)
            if series:
                entry["series"] = series
            series_en = _clean_text(point.get("seriesEn"), _SERIES_NAME_MAX)
            if series_en:
                entry["seriesEn"] = series_en
            points.append(entry)
        return {"metric": metric_key, "format": "series", "points": points}
    if declared_format == "distribution":
        items_raw = raw.get("items")
        if not isinstance(items_raw, list):
            raise _fail("metric_data_invalid", http_status=502)
        items: list[dict[str, Any]] = []
        for item in items_raw[:MAX_METRIC_ENTRIES]:
            if not isinstance(item, dict):
                raise _fail("metric_data_invalid", http_status=502)
            label = _clean_text(item.get("label"), _LABEL_MAX)
            if label is None:
                raise _fail("metric_data_invalid", http_status=502)
            entry = {"label": label, "value": _finite_number(item.get("value"))}
            label_en = _clean_text(item.get("labelEn"), _LABEL_EN_MAX)
            if label_en:
                entry["labelEn"] = label_en
            items.append(entry)
        return {"metric": metric_key, "format": "distribution", "items": items}
    raise _fail("metric_data_invalid", http_status=502)


def _distribution(items: list[tuple[str, str, str, int | float]]) -> dict[str, Any]:
    """分布载荷：zh 标签直给、``labelEn`` 给英文，前端按界面语言取（``(key, zh, en, value)`` 四元组）。"""
    return {
        "format": "distribution",
        "items": [{"label": zh, "labelEn": en, "value": value} for key, zh, en, value in items],
    }


def compose_ratio_metric(data: dict[str, Any], denominator: dict[str, Any]) -> dict[str, Any]:
    """跨插件比率：本指标的 ``value``（分子，一个计数）÷ 分母指标的 ``value`` → 比率类 ``number`` 载荷。

    比率类指标对前端的口径是「``value`` 为百分比（0–100 的整数）、``total`` 为 100」，仪表盘 / 进度条 /
    数字卡三种图都按百分比呈现。分母必须是计数指标（``total`` 为 ``null``）——拿一个比率当分母没有意义，
    按形状不对拒绝（502）。分母为 0（还没有可比的数据）时 ``total`` 给 ``null``：仪表盘 / 进度条回落数字卡，
    不画一个看起来像「测出来是 0%」的弧。四舍五入取整（``.5`` 进位），与前端 ``Math.round`` 同一口径。
    """
    if denominator.get("format") != "number" or denominator.get("total") is not None:
        raise _fail("metric_data_invalid", http_status=502)
    whole = float(denominator["value"])
    if whole <= 0:
        return {**data, "value": 0, "total": None}
    return {**data, "value": math.floor(float(data["value"]) / whole * 100 + 0.5), "total": 100}


def system_metric_data(
    index: _Index,
    tenant_id: str,
    project_id: str,
    metric_id: str,
) -> dict[str, Any]:
    """系统指标的当前值：只读版本表现算（``_summary`` 同一数据面），不出网。"""
    if metric_id == "versions-total":
        return {"format": "number", "value": len(index.versions), "total": None}
    if metric_id == "versions-by-status":
        by_status = {status: 0 for status, _, _ in _VERSION_STATUS_LABELS}
        for version in index.versions:
            if version["status"] in by_status:
                by_status[version["status"]] += 1
        return _distribution([(key, zh, en, by_status[key]) for key, zh, en in _VERSION_STATUS_LABELS])
    raise _fail("metric_not_found", http_status=404)


class _MetricsMixin:
    """概览指标的公开方法（系统部分）。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）。"""

    _syncing: set[tuple[str, str, str, str]]

    @_guarded
    @_settled
    async def overview_metric_data(
        self, tenant_id: str, project_id: str, metric_id: str
    ) -> dict[str, Any]:
        """系统指标的当前值；``metric_id`` 是剥掉 ``system:`` 前缀的短 id（路由层经 ``parse_metric_key`` 解析）。"""
        if metric_id not in SYSTEM_METRIC_IDS:
            raise _fail("metric_not_found", http_status=404)
        index = await self._index(tenant_id, project_id, secrets=False)
        return system_metric_data(index, tenant_id, project_id, metric_id)

    @_guarded
    @_settled
    async def overview_metric_host_context(
        self, tenant_id: str, project_id: str
    ) -> dict[str, Any]:
        """概览插件指标转发的 ``_host`` 增量：``projectVersions`` 版本清单（从旧到新）。

        跨版本的 series 指标（如「每个版本的需求数」）由 worker 用它把版本 id 翻译成显示名、逐版本出点；
        清单至多 ``MAX_VERSIONS`` 条（与版本表上限、指标载荷 200 点上限对齐）。仓库等其它表不读。
        """
        index = await self._index(tenant_id, project_id, secrets=False)
        return {
            "projectVersions": [
                {"id": row["id"], "name": row["name"]}
                for row in reversed(index.ordered_versions)
            ]
        }
