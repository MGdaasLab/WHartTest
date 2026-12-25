"""WHTEST-1270 普通用户对话内审批没有「允许执行 / 拒绝」按钮回归。

根因：对话内审批的裁决门原来只认审批中心的治理点 approval.decide——普通角色（只有 project.view）
自己会话里的工具调用停在「待审批」，既看不到按钮（前端按能力位隐藏），有渠道点也会 403。
修复口径：对话内审批的裁决者 = approval.decide 持有者 或 会话主人本人（自己这轮对话的工具调用
必须有审批出口）；三条路由（resume / reissue / stream resume）服务端同一强校验，前端只装配。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app


async def _login(client: AsyncClient, email: str, password: str) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _seed_admin(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": "admin@admin.com", "password": "123456"},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_session_owner_without_decide_cap_can_reissue_own_approval() -> None:
    """会话主人没有 approval.decide：重签自己会话里的待审批必须放行（修复前 403）。"""
    app = create_app(require_auth=True)
    await app.state.runtime.start()
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as admin, \
                   AsyncClient(transport=transport, base_url="http://test") as member:
            await _seed_admin(admin)
            role = (
                await admin.post(
                    "/api/v1/roles",
                    json={
                        "name": "普通成员-1270",
                        "code": "member_1270",
                        "dataScope": "all",
                        "permissions": ["project.view"],
                        "assignable": True,
                    },
                )
            ).json()
            assert (
                await admin.post(
                    "/api/v1/users/invite",
                    json={
                        "email": "member1270@example.com",
                        "displayName": "普通成员",
                        "role": role.get("id") or "member_1270",
                        "initialPassword": "Member#2026",
                    },
                )
            ).status_code == 200
            await _login(member, "member1270@example.com", "Member#2026")

            # 会话归普通成员所有；手动落一条已失效的审批工具卡（审批中心治理点与它无关）。
            sess = await member.post(
                "/api/v1/chat/sessions",
                json={"title": "普通成员的审批会话"},
            )
            assert sess.status_code == 200, sess.text
            sid = sess.json()["id"]
            raw = next(
                s for s in app.state.runtime.core.chat._sessions if s["id"] == sid
            )
            raw["messages"].append(
                {
                    "id": "m-1270",
                    "role": "assistant",
                    "sender": "助手",
                    "content": "工具执行需要人工审批，请确认允许或拒绝后继续。",
                    "tag": "已失效",
                    "toolCalls": [
                        {
                            "id": "tc-1270",
                            "approvalId": "apr-1270",
                            "name": "wharttest__list_accessible_projects",
                            "tool": "wharttest__list_accessible_projects",
                            "arguments": {},
                            "status": "expired",
                            "badge": "已失效",
                        },
                    ],
                },
            )

            # 修复前：require_permission("approval.decide") 直接 403；现在主人可以重签。
            reissue = await member.post(
                f"/api/v1/chat/sessions/{sid}/approvals/apr-1270/reissue",
            )
            assert reissue.status_code == 200, reissue.text
            new_req = reissue.json()["approval"]["requestId"]
            assert new_req and new_req != "apr-1270"

            # 主人随后对重签出的待审批做「拒绝」：同一裁决门放行（拒绝不做执行权限复核）。
            deny = await member.post(
                f"/api/v1/chat/sessions/{sid}/approvals/{new_req}",
                json={"decision": "deny"},
            )
            assert deny.status_code == 200, deny.text

            # 组合能力位随角色变化：composition 对普通成员不含 approval.decide（前端按主人口径显示按钮）。
            comp = await member.get("/api/ui/composition")
            caps = comp.json().get("uiCapabilities") or []
            assert "approval.decide" not in caps
    finally:
        await app.state.runtime.stop()