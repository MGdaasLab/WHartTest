"""用户级 UI 偏好路由（按账号持久化纯界面记忆，如侧栏菜单顺序、外观与语言）。

端点一览：
- ``GET /api/v1/me/ui-prefs/{pref_key}``  读当前用户自己的某条偏好（没有就回 null）
- ``PUT /api/v1/me/ui-prefs/{pref_key}``  写当前用户自己的某条偏好（body ``{"value": ...}``）

与 ``GET /api/v1/projects/me/current`` 同一口径：只要登录（认证由中间件统一做），不要求权限点——
返回 / 写入的都是该用户自己的偏好，不是任何业务数据。键与值的校验收口在服务层。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from wharttest_contracts import ServiceError

if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_user_prefs_router(rt: PlatformRuntime) -> APIRouter:
    router = APIRouter()

    def _owner() -> tuple[str, str]:
        return (
            rt.core.identity.current_tenant_id or "t-1",
            rt.core.identity.current_user_id or "u-admin",
        )

    @router.get("/api/v1/me/ui-prefs/{pref_key}")
    async def get_user_pref(pref_key: str) -> dict[str, Any]:
        tenant_id, user_id = _owner()
        text = await rt.core.user_ui_prefs.get_pref_async(tenant_id, user_id, pref_key)
        if text is None:
            return {"key": pref_key, "value": None}
        try:
            value: Any = json.loads(text)
        except ValueError:
            # 存储里的文本理论上总是 JSON；防御历史 / 手工数据，解析不了就原样回字符串。
            value = text
        return {"key": pref_key, "value": value}

    @router.put("/api/v1/me/ui-prefs/{pref_key}")
    async def put_user_pref(pref_key: str, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict) or "value" not in body:
            raise ServiceError(
                "invalid_pref_payload", "请求体必须包含 value 字段", http_status=400
            )
        tenant_id, user_id = _owner()
        await rt.core.user_ui_prefs.put_pref_async(tenant_id, user_id, pref_key, body["value"])
        return {"ok": True}

    return router
