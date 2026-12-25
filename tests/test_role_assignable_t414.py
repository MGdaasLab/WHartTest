from __future__ import annotations

from wharttest_contracts import RoleRecord
from wharttest_server import AsgiTestClient, create_app


def _legacy_locked_role() -> RoleRecord:
    return RoleRecord(
        id="legacy_locked",
        code="legacy_locked",
        name="Legacy Locked",
        role_type="自定义",
        permissions=["project.view"],
        assignable=False,
    )


def test_legacy_non_assignable_role_can_still_be_assigned() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        identity = app.state.runtime.core.identity
        # 历史数据里 assignable=False 的角色：后端已不再据此限制分配。
        identity._roles["legacy_locked"] = _legacy_locked_role()

        invited = client.post(
            "/api/v1/users/invite",
            json={
                "email": "legacy-locked@example.com",
                "displayName": "Legacy Locked User",
                "role": "legacy_locked",
                "initialPassword": "LegacyLocked#2026",
            },
        )
        assert invited.status_code == 200, invited.text
        assert invited.json()["role"] == "legacy_locked"
        user_id = invited.json()["id"]

        # 已有用户也能改成该角色。
        switched = client.put(f"/api/v1/users/{user_id}", json={"role": "legacy_locked"})
        assert switched.status_code == 200, switched.text
        assert switched.json()["role"] == "legacy_locked"

        # 新建角色即便传 assignable=False，也恒为 True。
        created = client.post(
            "/api/v1/roles",
            json={
                "name": "New Role T414",
                "code": "new_role_t414",
                "permissions": ["project.view"],
                "assignable": False,
            },
        )
        assert created.status_code == 200, created.text
        assert created.json()["assignable"] is True

        # update_role 忽略 assignable：历史 False 不被改写，且不影响分配能力。
        updated = client.put("/api/v1/roles/legacy_locked", json={"assignable": True})
        assert updated.status_code == 200, updated.text
        assert updated.json()["assignable"] is False
        assert identity._roles["legacy_locked"].assignable is False

        reassigned = client.put(f"/api/v1/users/{user_id}", json={"role": "legacy_locked"})
        assert reassigned.status_code == 200, reassigned.text
