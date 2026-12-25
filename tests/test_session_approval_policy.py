"""回归测试：每个对话会话可独立覆盖工具审批默认策略（approvalPolicy）。

约束：
- 会话覆盖只改 defaultPolicy，显式工具级规则（禁止 / 需审批）仍然优先；
- 支持创建、PATCH 修改、空串清除回落全局默认、旧值「只读自动通过」归一与非法值 422；
- 对话接口出站附带 defaultApprovalPolicy / effectiveApprovalPolicy（不依赖 ai.approval.view）；
- 自动审批开关跟随会话级覆盖。
"""

from __future__ import annotations

import pytest
from agentscope.permission import PermissionBehavior
from httpx import ASGITransport, AsyncClient
from wharttest_ai.toolkit_bridge import apply_session_approval_policy, resolve_tool_permission
from wharttest_contracts import ServiceError
from wharttest_services.chat import CoreChatService


def test_session_approval_policy_crud_and_validation() -> None:
    svc = CoreChatService()
    created = svc.create_session(
        {"title": "policy test", "approvalPolicy": "全部需审批"},
        owner_user_id="u-1",
        tenant_id="t-1",
    )
    sid = created["id"]
    assert created["approvalPolicy"] == "全部需审批"

    # 旧值归并
    updated = svc.rename_session(
        sid, {"approvalPolicy": "只读自动通过"}, owner_user_id="u-1", tenant_id="t-1"
    )
    assert updated["approvalPolicy"] == "写操作需审批"

    # 切到完全权限
    updated = svc.rename_session(
        sid, {"approvalPolicy": "全部自动通过"}, owner_user_id="u-1", tenant_id="t-1"
    )
    assert updated["approvalPolicy"] == "全部自动通过"

    # 空串清除 → 恢复跟随全局默认
    cleared = svc.rename_session(
        sid, {"approvalPolicy": ""}, owner_user_id="u-1", tenant_id="t-1"
    )
    assert "approvalPolicy" not in cleared

    # 非法值拒绝
    with pytest.raises(ServiceError) as exc:
        svc.rename_session(
            sid, {"approvalPolicy": "不存在的策略"}, owner_user_id="u-1", tenant_id="t-1"
        )
    assert exc.value.code == "invalid_approval_policy"
    assert exc.value.http_status == 422


def test_session_override_preserves_explicit_deny_and_ask_rules() -> None:
    global_cfg = {
        "defaultPolicy": "写操作需审批",
        "rules": [
            {"tool": "danger_tool", "policy": "禁止"},
            {"tool": "review_tool", "policy": "需审批"},
        ],
    }
    session_cfg = apply_session_approval_policy(global_cfg, "全部自动通过")
    assert session_cfg["defaultPolicy"] == "全部自动通过"
    # 全局配置对象不被原地篡改
    assert global_cfg["defaultPolicy"] == "写操作需审批"

    # 未配置规则的写工具放行
    unruled = resolve_tool_permission(
        tool_name="write_doc",
        candidate_rule_keys=("write_doc",),
        source="platform",
        mode="写",
        tool_approval_flag="never",
        approval_config=session_cfg,
    )
    assert unruled.behavior == PermissionBehavior.ALLOW

    # 显式禁止 / 需审批规则在「完全权限」下仍然强制生效
    denied = resolve_tool_permission(
        tool_name="danger_tool",
        candidate_rule_keys=("danger_tool",),
        source="platform",
        mode="写",
        tool_approval_flag="never",
        approval_config=session_cfg,
    )
    assert denied.behavior == PermissionBehavior.DENY

    asked = resolve_tool_permission(
        tool_name="review_tool",
        candidate_rule_keys=("review_tool",),
        source="platform",
        mode="写",
        tool_approval_flag="never",
        approval_config=session_cfg,
    )
    assert asked.behavior == PermissionBehavior.ASK


def test_auto_approval_settings_follow_session_override() -> None:
    svc = CoreChatService()

    class _FakeGw:
        def __init__(self, policy: str) -> None:
            self._policy = policy

        def get_tool_approval_rules(self) -> dict[str, str]:
            return {"defaultPolicy": self._policy}

    # 全局是「写操作需审批」，会话覆盖为「自动审批」→ 开启
    assert svc.auto_approval_settings(_FakeGw("写操作需审批"), session_policy="自动审批") == {
        "enabled": True
    }
    # 全局是「自动审批」，会话覆盖为「全部需审批」→ 关闭
    assert svc.auto_approval_settings(_FakeGw("自动审批"), session_policy="全部需审批") == {
        "enabled": False
    }
    # 未覆盖 → 跟随全局
    assert svc.auto_approval_settings(_FakeGw("自动审批"), session_policy=None) == {
        "enabled": True
    }


def test_runtime_resolve_approval_policy_allows_clearing() -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from wharttest_ai.runtime import AgentScopeSession  # noqa: PLC0415

    sess = object.__new__(AgentScopeSession)
    sess.input = SimpleNamespace(metadata={"approvalPolicy": "全部自动通过"})
    assert sess._resolve_approval_policy({}) == "全部自动通过"  # noqa: SLF001
    # 显式传空串表示本轮已清除覆盖，不能回退到旧 metadata
    assert sess._resolve_approval_policy({"approvalPolicy": ""}) == ""  # noqa: SLF001
    assert sess._resolve_approval_policy({"approvalPolicy": "全部需审批"}) == "全部需审批"  # noqa: SLF001


async def test_chat_session_routes_expose_effective_approval_policy() -> None:
    from wharttest_server import create_app  # noqa: PLC0415

    app = create_app(database_url=":memory:")
    await app.state.runtime.start()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post("/api/v1/chat/sessions", json={"title": "per-session"})
            assert created.status_code == 200, created.text
            data = created.json()
            sid = data["id"]
            assert data["defaultApprovalPolicy"] == "写操作需审批"
            assert data["effectiveApprovalPolicy"] == "写操作需审批"

            patched = await client.patch(
                f"/api/v1/chat/sessions/{sid}", json={"approvalPolicy": "自动审批"}
            )
            assert patched.status_code == 200, patched.text
            pdata = patched.json()
            assert pdata["approvalPolicy"] == "自动审批"
            assert pdata["effectiveApprovalPolicy"] == "自动审批"

            cleared = await client.patch(
                f"/api/v1/chat/sessions/{sid}", json={"approvalPolicy": ""}
            )
            assert cleared.status_code == 200, cleared.text
            cdata = cleared.json()
            assert "approvalPolicy" not in cdata
            assert cdata["effectiveApprovalPolicy"] == "写操作需审批"
    finally:
        await app.state.runtime.stop()
