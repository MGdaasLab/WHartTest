"""公共 / 私有条目的归属与可见性规则（Skill、外部 MCP、执行节点、流程 SOP 共用）。

约定（各域必须共用同一口径，不得各自再写一套；流程 SOP 在此之上再按 tenant_id 硬隔离）：
- ``scope`` 取 ``"public"``（全局：所有人可见可用）或 ``"private"``（仅 ``ownerUserId`` 本人可见可用）；
- 历史记录缺 ``scope`` / ``ownerUserId`` 一律按 public 处理，不迁移旧数据；
- private 且没有 ``ownerUserId`` 的记录视为脏数据：对任何人不可见、不可用（fail-closed）；
- 管理权限不放大可见面：私有条目对管理员同样不可见、不可调用；不可见一律按「不存在」（404）回应，
  不向调用方泄露条目是否存在。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from wharttest_contracts import ServiceError

SCOPE_PUBLIC = "public"
SCOPE_PRIVATE = "private"
VALID_ITEM_SCOPES: tuple[str, ...] = (SCOPE_PUBLIC, SCOPE_PRIVATE)
SCOPE_FILTER_ALL = "all"
VALID_ITEM_SCOPE_FILTERS: tuple[str, ...] = (SCOPE_FILTER_ALL, SCOPE_PUBLIC, SCOPE_PRIVATE)

_OWNER_KEYS: tuple[str, ...] = ("ownerUserId", "owner_user_id")
_SCOPE_KEYS: tuple[str, ...] = ("scope", "visibility")


def normalize_scope(raw: Any) -> str:
    """任意输入归一到 public / private；未知或空值按 public（兼容历史记录）。"""
    text = str(raw or "").strip().lower()
    return text if text in VALID_ITEM_SCOPES else SCOPE_PUBLIC


def normalize_scope_filter(raw: Any) -> str:
    """列表查询的 scope 过滤值：all / public / private；未知按 all。"""
    text = str(raw or "").strip().lower()
    return text if text in VALID_ITEM_SCOPE_FILTERS else SCOPE_FILTER_ALL


def owner_user_id_of(item: Mapping[str, Any]) -> str:
    for key in _OWNER_KEYS:
        value = str(item.get(key) or "").strip()
        if value:
            return value
    return ""


def scope_of(item: Mapping[str, Any]) -> str:
    for key in _SCOPE_KEYS:
        if key in item:
            return normalize_scope(item.get(key))
    return SCOPE_PUBLIC


def is_item_visible_to(item: Mapping[str, Any], *, user_id: str) -> bool:
    """某用户能否看到 / 使用该条目：public 恒可见；private 仅 owner 本人。"""
    if scope_of(item) == SCOPE_PUBLIC:
        return True
    owner = owner_user_id_of(item)
    uid = str(user_id or "").strip()
    return bool(uid) and bool(owner) and owner == uid


def filter_visible_items(
    items: Iterable[Mapping[str, Any]],
    *,
    user_id: str,
    scope_filter: str = SCOPE_FILTER_ALL,
) -> list[Mapping[str, Any]]:
    """按可见性 + scope 过滤，保持输入顺序；用于列表接口与运行期装配。"""
    want = normalize_scope_filter(scope_filter)
    return [
        item
        for item in items
        if is_item_visible_to(item, user_id=user_id)
        and (want == SCOPE_FILTER_ALL or scope_of(item) == want)
    ]


def item_scope_fields(item: Mapping[str, Any]) -> dict[str, Any]:
    """对外统一的两个字段；public 的 owner 恒为 None。"""
    scope = scope_of(item)
    return {
        "scope": scope,
        "ownerUserId": owner_user_id_of(item) if scope == SCOPE_PRIVATE else None,
    }


def _require_user(user_id: str) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        raise ServiceError("unauthenticated", "无法识别当前用户", http_status=401)
    return uid


def resolve_item_scope(
    payload: Mapping[str, Any],
    *,
    user_id: str,
    can_manage: bool,
) -> tuple[str, str | None]:
    """创建时决定条目的 (scope, ownerUserId)。

    - 显式传 scope：public 需要管理权限，private 任何登录用户都可建（owner = 本人）；
    - 未传 scope：有管理权限默认 public（保持旧行为），没有则默认 private。
    """
    raw = str(payload.get("scope") or "").strip().lower()
    if raw and raw not in VALID_ITEM_SCOPES:
        raise ServiceError("invalid_item_scope", "可见范围仅支持 public / private", http_status=400)
    scope = raw or (SCOPE_PUBLIC if can_manage else SCOPE_PRIVATE)
    if scope == SCOPE_PUBLIC:
        if not can_manage:
            raise ServiceError(
                "public_item_forbidden",
                "仅管理权限持有者可创建或修改公共条目",
                http_status=403,
            )
        return SCOPE_PUBLIC, None
    return SCOPE_PRIVATE, _require_user(user_id)


def ensure_item_visible(
    item: Mapping[str, Any] | None,
    *,
    user_id: str,
    not_found_code: str,
    not_found_message: str,
) -> None:
    """详情 / 调用前置：不存在或不可见都抛同一个 404，不泄露存在性。"""
    if item is None or not is_item_visible_to(item, user_id=user_id):
        raise ServiceError(not_found_code, not_found_message, http_status=404)


def ensure_item_writable(
    item: Mapping[str, Any] | None,
    *,
    user_id: str,
    can_manage: bool,
    not_found_code: str,
    not_found_message: str,
) -> None:
    """修改 / 删除 / 开关前置：先过可见性，再按归属判权限。

    - 私有条目：只有 owner 本人可写（哪怕没有管理权限）；
    - 公共条目：需要管理权限。
    """
    ensure_item_visible(
        item,
        user_id=user_id,
        not_found_code=not_found_code,
        not_found_message=not_found_message,
    )
    assert item is not None
    if scope_of(item) == SCOPE_PUBLIC and not can_manage:
        raise ServiceError(
            "public_item_forbidden",
            "仅管理权限持有者可创建或修改公共条目",
            http_status=403,
        )


def resolve_scope_change(
    current: Mapping[str, Any] | None,
    payload: Mapping[str, Any],
    *,
    user_id: str,
    can_manage: bool,
) -> tuple[str, str | None]:
    """更新时若请求带了 scope，校验转换是否允许并返回新的 (scope, ownerUserId)。

    - 未传 scope：沿用当前值；
    - private → public：需要管理权限（owner 清空，条目对所有人开放）；
    - public → private：需要管理权限（owner = 操作者本人，条目从此只对其可见）；
    - private → private：owner 不变；public → public：owner 不变。
    """
    if current is None:
        return resolve_item_scope(payload, user_id=user_id, can_manage=can_manage)
    fields = item_scope_fields(current)
    if "scope" not in payload:
        return fields["scope"], fields["ownerUserId"]
    raw = str(payload.get("scope") or "").strip().lower()
    if raw and raw not in VALID_ITEM_SCOPES:
        raise ServiceError("invalid_item_scope", "可见范围仅支持 public / private", http_status=400)
    target = normalize_scope(raw)
    if target == fields["scope"]:
        return fields["scope"], fields["ownerUserId"]
    if not can_manage:
        raise ServiceError(
            "public_item_forbidden",
            "仅管理权限持有者可创建或修改公共条目",
            http_status=403,
        )
    if target == SCOPE_PUBLIC:
        return SCOPE_PUBLIC, None
    return SCOPE_PRIVATE, _require_user(user_id)


__all__ = [
    "SCOPE_FILTER_ALL",
    "SCOPE_PRIVATE",
    "SCOPE_PUBLIC",
    "VALID_ITEM_SCOPE_FILTERS",
    "VALID_ITEM_SCOPES",
    "ensure_item_visible",
    "ensure_item_writable",
    "filter_visible_items",
    "is_item_visible_to",
    "item_scope_fields",
    "normalize_scope",
    "normalize_scope_filter",
    "owner_user_id_of",
    "resolve_item_scope",
    "resolve_scope_change",
    "scope_of",
]
