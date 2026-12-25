"""Regression tests for dashboard notification sentToday timezone offset propagation (WHTEST-468)."""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server.app import create_app
from wharttest_server.dashboard_metrics import collect_operational_overview_sync
from wharttest_services.notifications import store as store_module
from wharttest_services.notifications.store import DELIVERY_COLUMNS

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
MEMBER_PWD = "MemberPass#2026"


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _delivery_row(delivery_id: str, *, tenant_id: str, sent_at: str) -> dict[str, Any]:
    row: dict[str, Any] = {column: "" for column in DELIVERY_COLUMNS}
    row.update(
        {
            "id": delivery_id,
            "tenant_id": tenant_id,
            "user_id": "u-admin",
            "event": "system.config_changed",
            "level": "info",
            "channel_id": "inapp",
            "channel_kind": "inapp",
            "title": "配置变更通知",
            "status": "sent",
            "repeat_count": 1,
            "attempt_count": 1,
            "latency_ms": 12,
            "created_at": sent_at,
            "updated_at": sent_at,
            "sent_at": sent_at,
        }
    )
    return row


def _freeze_utc_now(monkeypatch: pytest.MonkeyPatch, fixed_utc: datetime) -> None:
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return fixed_utc.astimezone(tz) if tz is not None else fixed_utc.replace(tzinfo=None)

    monkeypatch.setattr(store_module, "datetime", _FrozenDatetime)


async def test_dashboard_overview_propagates_tz_offset_minutes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """UTC+8 凌晨 02:30（UTC 前一日 18:30）时，今日通知投递按客户端偏移分钟数切分日界。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    # 固定当前时刻为 2026-11-23T18:30:00Z（即东八区 2026-11-24 02:30:00+08:00）
    _freeze_utc_now(monkeypatch, datetime(2026, 11, 23, 18, 30, tzinfo=UTC))

    app = create_app()
    rt = app.state.runtime
    tenant_id = rt.core.identity.current_tenant_id or "t-1"
    rt.core.notifications.store.insert_deliveries(
        [
            # 东八区 2026-11-23 23:30（本地已是昨日，但仍在 UTC 2026-11-23 当日内）
            _delivery_row(
                "ntf-prev-local-day",
                tenant_id=tenant_id,
                sent_at="2026-11-23T15:30:00+00:00",
            ),
            # 东八区 2026-11-24 01:00（本地已是今日）
            _delivery_row(
                "ntf-curr-local-day",
                tenant_id=tenant_id,
                sent_at="2026-11-23T17:00:00+00:00",
            ),
        ]
    )

    async with _client(app) as client:
        # 未传时保持 None（兼容旧调用方，按 UTC 零点统计为 2 条）
        resp_default = await client.get("/api/v1/dashboard/overview")
        assert resp_default.status_code == 200, resp_default.text
        assert resp_default.json()["notifications"]["sentToday"] == 2

        # 前端传 camelCase tzOffsetMinutes=480（东八区）：仅计本地零点后的 1 条
        resp_camel = await client.get(
            "/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480}
        )
        assert resp_camel.status_code == 200, resp_camel.text
        assert resp_camel.json()["notifications"]["sentToday"] == 1

        # 兼容 snake_case tz_offset_minutes=480 与 /api/v1/projects/overview 别名路由
        resp_snake = await client.get(
            "/api/v1/dashboard/overview", params={"tz_offset_minutes": 480}
        )
        assert resp_snake.status_code == 200, resp_snake.text
        assert resp_snake.json()["notifications"]["sentToday"] == 1

        resp_projects_ov = await client.get(
            "/api/v1/projects/overview", params={"tzOffsetMinutes": 480}
        )
        assert resp_projects_ov.status_code == 200, resp_projects_ov.text
        assert resp_projects_ov.json()["notifications"]["sentToday"] == 1

        # 西八区（-480）：两条均在本地当日内
        resp_west = await client.get(
            "/api/v1/projects/overview", params={"tz_offset_minutes": -480}
        )
        assert resp_west.status_code == 200, resp_west.text
        assert resp_west.json()["notifications"]["sentToday"] == 2

        # 越界偏移（超出 ±840 分钟）返回 422
        assert (
            await client.get("/api/v1/dashboard/overview", params={"tzOffsetMinutes": 841})
        ).status_code == 422
        assert (
            await client.get("/api/v1/projects/overview", params={"tz_offset_minutes": -841})
        ).status_code == 422

    # 同步聚合入口同样透传 tz_offset_minutes
    sync_ops = collect_operational_overview_sync(rt, tz_offset_minutes=480)
    assert sync_ops["notifications"]["sentToday"] == 1
    sync_overview = rt.get_projects_overview(tz_offset_minutes=480)
    assert sync_overview["notifications"]["sentToday"] == 1


async def test_dashboard_overview_tz_offset_respects_rbac_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """附带 tzOffsetMinutes 时仍严格执行认证与权限裁剪（无权查看通知返回 None，缺 project.view 返回 403）。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    await app.state.runtime.start()

    async with _client(app) as admin, _client(app) as viewer, _client(app) as no_proj:
        login = await admin.post(
            "/api/v1/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PWD},
        )
        assert login.status_code == 200, login.text
        orgs = (await admin.get("/api/v1/organizations")).json()["items"]
        root_org = str(next(o for o in orgs if o.get("isRoot"))["name"])

        r_viewer = await admin.post(
            "/api/v1/roles",
            json={
                "name": "tz_viewer_only",
                "code": "tz_viewer_only",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        )
        assert r_viewer.status_code == 200, r_viewer.text
        u_viewer = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "tz-viewer@example.com",
                "displayName": "TZ Viewer",
                "orgName": root_org,
                "role": str(r_viewer.json()["id"]),
                "initialPassword": MEMBER_PWD,
            },
        )
        assert u_viewer.status_code == 200, u_viewer.text

        r_none = await admin.post(
            "/api/v1/roles",
            json={
                "name": "tz_no_project_view",
                "code": "tz_no_project_view",
                "dataScope": "仅本人",
                "permissions": ["oplog.read"],
                "assignable": True,
            },
        )
        assert r_none.status_code == 200, r_none.text
        u_none = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "tz-none@example.com",
                "displayName": "TZ NoProj",
                "orgName": root_org,
                "role": str(r_none.json()["id"]),
                "initialPassword": MEMBER_PWD,
            },
        )
        assert u_none.status_code == 200, u_none.text

        assert (
            await viewer.post(
                "/api/v1/auth/login",
                json={"email": "tz-viewer@example.com", "password": MEMBER_PWD},
            )
        ).status_code == 200
        viewer_ov = await viewer.get(
            "/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480}
        )
        assert viewer_ov.status_code == 200, viewer_ov.text
        assert viewer_ov.json()["notifications"] is None

        assert (
            await no_proj.post(
                "/api/v1/auth/login",
                json={"email": "tz-none@example.com", "password": MEMBER_PWD},
            )
        ).status_code == 200
        denied_ov = await no_proj.get(
            "/api/v1/dashboard/overview", params={"tzOffsetMinutes": 480}
        )
        assert denied_ov.status_code == 403
