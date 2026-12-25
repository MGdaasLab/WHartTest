"""项目卡片时间口径回归：updated_at 必须是带时区的 ISO-8601 UTC 时刻。

历史版本把 UTC 时刻 strftime 成 "MM-DD HH:MM" 展示串（丢时区与年份），前端原样渲染后
东八区用户看到的时间差 8 小时（用户反馈：项目管理页卡片显示 12-17 05:35，实际下午创建）。
口径收口在 identity/projects.py 的 _project_timestamp，渲染在前端 lib/format.ts。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def _parse_tz_aware(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    assert parsed.tzinfo is not None, f"updated_at 缺少时区信息: {value!r}"
    return parsed


def test_project_updated_at_is_timezone_aware_iso() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        created = client.post(
            "/api/v1/projects",
            json={"name": "时区口径项目", "key": "tz-check"},
        )
        assert created.status_code == 200, created.text
        first = _parse_tz_aware(created.json()["updatedAt"])
        # 写入口径是真实时刻：与当前 UTC 的偏差必须远小于旧版会造成的 8 小时。
        assert abs(first - datetime.now(UTC)) < timedelta(minutes=5)
        # 旧格式（纯 "MM-DD HH:MM" 展示串）不得再出现。
        assert "T" in created.json()["updatedAt"]

        updated = client.put(
            "/api/v1/projects/tz-check",
            json={"description": "更新后的描述"},
        )
        assert updated.status_code == 200, updated.text
        second = _parse_tz_aware(updated.json()["updatedAt"])
        assert second >= first

        listed = client.get("/api/v1/projects")
        assert listed.status_code == 200
        item = next(p for p in listed.json()["items"] if p["id"] == "tz-check")
        _parse_tz_aware(item["updatedAt"])
