"""执行节点「公共 / 私有」后端契约（严格私有：管理员也看不到；普通用户可自建私有项）。

统一口径见 wharttest_services.item_scope：可见面 = public ∪ 本人 private；
public 需 node.manage 签发 / 吊销；private 只需 node.exec（owner = 本人）；
他人私有一律 404 node_not_found（不泄露存在性）。
行内切换可见范围 POST /api/v1/nodes/{id}/scope 与吊销同口径：改 scope 需 node.manage，
落库后在线会话副本同步刷新，GET /api/v1/nodes 与聊天作用域立即反映。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.identity.common import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
USER_PWD = "NodeRole#2026"


class _DummyNodeWebSocket:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        _ = (code, reason)
        self.closed = True


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _create_role_and_user(admin: AsyncClient, *, role_code: str, permissions: list[str], email: str) -> None:
    role_resp = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert role_resp.status_code == 200, role_resp.text
    user_resp = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": role_code, "role": role_code, "initialPassword": USER_PWD},
    )
    assert user_resp.status_code == 200, user_resp.text


async def _mint_and_register(
    client: AsyncClient,
    anon: AsyncClient,
    *,
    label: str,
    scope: str | None = None,
    expect_status: int = 200,
) -> dict[str, Any]:
    body: dict[str, Any] = {"label": label}
    if scope is not None:
        body["scope"] = scope
    minted = await client.post("/api/v1/nodes/tokens", json=body)
    assert minted.status_code == expect_status, minted.text
    if expect_status != 200:
        return {"mint": minted.json()}
    reg = await anon.post(
        "/api/v1/nodes/register",
        json={"registrationToken": minted.json()["registrationToken"], "name": label, "osName": "posix"},
    )
    assert reg.status_code == 200, reg.text
    return {"mint": minted.json(), "reg": reg.json()}


async def _attach(app: Any, node_token: str, *, workdir: str) -> None:
    cred = await app.state.runtime.node_gateway.verify_node_token_async(node_token)
    await app.state.runtime.node_gateway.attach_node(
        credential=cred,
        websocket=_DummyNodeWebSocket(),
        hello={"name": cred.label, "osName": "posix", "workdir": workdir, "allowedRoots": [workdir]},
    )


def _ids(payload: dict[str, Any]) -> list[str]:
    return [item["nodeId"] for item in payload["items"]]


def _search_ids(payload: dict[str, Any]) -> set[str]:
    return {item["id"] for item in payload["nodes"]}


def _node_item(payload: dict[str, Any], node_id: str) -> dict[str, Any]:
    return next(item for item in payload["items"] if item["nodeId"] == node_id)


@contextmanager
def _as_user(rt: Any, email: str, tenant_id: str = "t-1") -> Iterator[None]:
    user = next(u for u in rt.core.identity._users.values() if u.get("email") == email)  # noqa: SLF001 - test helper
    tok = bind_request_context(
        RequestIdentityContext(
            user_id=str(user["id"]),
            tenant_id=tenant_id,
            role=str(user.get("role") or ""),
            display_name=str(user.get("displayName") or ""),
            email=str(user.get("email") or ""),
        )
    )
    try:
        yield
    finally:
        reset_request_context(tok)


@pytest.mark.asyncio
async def test_private_node_lifecycle_and_strict_privacy() -> None:
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as exec_a,
            _client(app) as exec_b,
            _client(app) as plain,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin, role_code="scope_exec_a", permissions=["project.view", "node.exec"], email="scope-a@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_exec_b", permissions=["project.view", "node.exec"], email="scope-b@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_plain", permissions=["project.view"], email="scope-plain@example.com"
            )
            await _login(exec_a, "scope-a@example.com", USER_PWD)
            await _login(exec_b, "scope-b@example.com", USER_PWD)
            await _login(plain, "scope-plain@example.com", USER_PWD)

            # 1. 普通（仅 node.exec）用户签公共令牌 → 403 public_item_forbidden；无 node.exec → 403；非法 scope → 403 前置。
            forbidden = await _mint_and_register(exec_a, anon, label="pub-denied", scope="public", expect_status=403)
            assert forbidden["mint"]["code"] == "public_item_forbidden"
            assert (await plain.post("/api/v1/nodes/tokens", json={"scope": "private"})).status_code == 403
            invalid = await exec_a.post("/api/v1/nodes/tokens", json={"scope": "bogus"})
            assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_item_scope"

            # 未传 scope：有 node.manage 默认 public，否则默认 private（owner = 本人）。
            default_scope = await _mint_and_register(exec_a, anon, label="default-scope")
            assert default_scope["mint"]["scope"] == "private"
            assert default_scope["reg"]["scope"] == "private"
            owner_a = default_scope["mint"]["ownerUserId"]
            assert owner_a

            mine = await _mint_and_register(exec_a, anon, label="mine-private", scope="private")
            private_id = mine["reg"]["nodeId"]
            assert mine["mint"]["ownerUserId"] == owner_a
            assert mine["reg"]["scope"] == "private" and mine["reg"]["ownerUserId"] == owner_a
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/a")

            # 2. 管理员签公共 → 所有人可见，owner 恒为 None。
            public = await _mint_and_register(admin, anon, label="shared-host")
            public_id = public["reg"]["nodeId"]
            assert public["mint"]["scope"] == "public" and public["mint"]["ownerUserId"] is None
            assert public["reg"]["scope"] == "public" and public["reg"]["ownerUserId"] is None

            # 3. 列表：公共节点 + 本人私有节点可见（无需绑项目）；管理员与另一个 exec 用户看不到 exec_a 的私有节点；scope query 过滤。
            a_all = (await exec_a.get("/api/v1/nodes")).json()
            assert set(_ids(a_all)) == {public_id, private_id, default_scope["reg"]["nodeId"]}
            by_id = {item["nodeId"]: item for item in a_all["items"]}
            assert by_id[private_id]["scope"] == "private" and by_id[private_id]["ownerUserId"] == owner_a
            assert _ids((await exec_a.get("/api/v1/nodes?scope=private")).json()) == [
                private_id,
                default_scope["reg"]["nodeId"],
            ]
            assert _ids((await exec_a.get("/api/v1/nodes?scope=public")).json()) == [public_id]

            admin_items = (await admin.get("/api/v1/nodes")).json()["items"]
            assert {item["nodeId"] for item in admin_items} == {public_id}
            assert all(item["scope"] == "public" and item["ownerUserId"] is None for item in admin_items)
            assert (await admin.get("/api/v1/nodes?scope=private")).json()["items"] == []
            assert private_id not in _ids((await exec_b.get("/api/v1/nodes")).json())
            assert (await plain.get("/api/v1/nodes")).status_code == 403

            # 4. 他人 / 管理员吊销私有 → 404 node_not_found；公共节点吊销仍需 node.manage。
            other_del = await exec_b.delete(f"/api/v1/nodes/{private_id}")
            assert other_del.status_code == 404 and other_del.json()["code"] == "node_not_found"
            admin_del = await admin.delete(f"/api/v1/nodes/{private_id}")
            assert admin_del.status_code == 404 and admin_del.json()["code"] == "node_not_found"
            assert (await exec_a.delete(f"/api/v1/nodes/{public_id}")).status_code == 403
            assert (await plain.delete(f"/api/v1/nodes/{private_id}")).status_code == 403
            # 不可见即不存在：吊销后 store 里仍然在（证明上面不是真删掉了）。
            assert app.state.runtime.node_gateway._store.get_node(private_id) is not None

            # 5. 作为 executionTarget：本人 OK（无需绑项目）；他人与管理员 → 404 node_not_found。
            ok_sess = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "own private", "executionTarget": {"mode": "node", "nodeId": private_id}},
            )
            assert ok_sess.status_code == 200, ok_sess.text
            for other in (exec_b, admin):
                resp = await other.post(
                    "/api/v1/chat/sessions",
                    json={"title": "peek", "executionTarget": {"mode": "node", "nodeId": private_id}},
                )
                assert resp.status_code == 404, resp.text
                assert resp.json()["code"] == "node_not_found"

            # 6. 本人吊销私有节点（无需 node.manage）→ 列表消失；已不存在的 id 报 404 node_not_found
            # （WHTEST-1054 起离线不再拒绝发送，吊销 / 不存在统一按不泄露存在性的 404 收口）。
            assert (await exec_a.delete(f"/api/v1/nodes/{private_id}")).status_code == 200
            assert private_id not in _ids((await exec_a.get("/api/v1/nodes")).json())
            gone = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "revoked", "executionTarget": {"mode": "node", "nodeId": private_id}},
            )
            assert gone.status_code == 404
            assert gone.json()["code"] == "node_not_found"
            assert (await exec_a.delete(f"/api/v1/nodes/{private_id}")).status_code == 404
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_own_private_node_offline_still_chats_and_others_get_404() -> None:
    """WHTEST-1054：本人私有节点掉线（只断开在线会话，存储行仍在）后，绑定它的会话续跑与新建会话
    都应照常放行（离线只影响节点 RPC 执行，不影响正常对话），绝不能退回 403
    node_not_allowed_in_project（WHTEST-951 口径保留）；他人离线私有与不存在的 id 同一响应
    404 node_not_found，不泄露存在性。"""
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as exec_a,
            _client(app) as exec_b,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin, role_code="scope_exec_a", permissions=["project.view", "node.exec"], email="scope-a@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_exec_b", permissions=["project.view", "node.exec"], email="scope-b@example.com"
            )
            await _login(exec_a, "scope-a@example.com", USER_PWD)
            await _login(exec_b, "scope-b@example.com", USER_PWD)

            mine = await _mint_and_register(exec_a, anon, label="mine-offline", scope="private")
            private_id = mine["reg"]["nodeId"]
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/a")
            sess = await exec_a.post(
                "/api/v1/chat/sessions",
                json={"title": "own private", "executionTarget": {"mode": "node", "nodeId": private_id}},
            )
            assert sess.status_code == 200, sess.text
            session_id = sess.json()["id"]

            gateway = app.state.runtime.node_gateway
            await gateway.detach_node(private_id)
            assert gateway.get_node(private_id) is None
            assert gateway._store.get_node(private_id) is not None

            target = {"mode": "node", "nodeId": private_id}
            # 修复前这里 404 node_offline（发送被拒）；修复后离线不阻断对话。
            for resp in (
                await exec_a.post(f"/api/v1/chat/sessions/{session_id}/messages", json={"content": "继续"}),
                await exec_a.post(
                    f"/api/v1/chat/sessions/{session_id}/messages/stream", json={"content": "继续"}
                ),
                await exec_a.post("/api/v1/chat/sessions", json={"title": "offline", "executionTarget": target}),
            ):
                assert resp.status_code == 200, resp.text

            other = await exec_b.post("/api/v1/chat/sessions", json={"title": "peek", "executionTarget": target})
            ghost = await exec_b.post(
                "/api/v1/chat/sessions",
                json={"title": "ghost", "executionTarget": {"mode": "node", "nodeId": "no-such-node"}},
            )
            assert other.status_code == ghost.status_code == 404
            assert other.json()["code"] == ghost.json()["code"] == "node_not_found"
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_nodes_require_no_project_binding_and_toolkit_enforces_scope_visibility() -> None:
    """公共节点与本人私有节点均无需绑定项目即可在列表、对话目标与 build_agent_toolkit 中直接可用；他人私有一律 404。"""
    from wharttest_ai.project_tool_scope import normalize_chat_tool_scopes
    from wharttest_ai.toolkit_bridge import build_agent_toolkit
    from wharttest_server.chat_scope import (
        allowed_node_ids_for_chat,
        build_chat_project_tool_scopes,
    )

    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a, _client(app) as exec_b, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin, role_code="scope_exec", permissions=["project.view", "node.exec"], email="scope-exec@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_exec_b", permissions=["project.view", "node.exec"], email="scope-exec-b@example.com"
            )
            await _login(exec_a, "scope-exec@example.com", USER_PWD)
            await _login(exec_b, "scope-exec-b@example.com", USER_PWD)

            public = await _mint_and_register(admin, anon, label="shared-host")
            await _attach(app, public["reg"]["nodeToken"], workdir="/srv/shared")
            mine = await _mint_and_register(exec_a, anon, label="mine-private", scope="private")
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/a")
            public_id, private_id = public["reg"]["nodeId"], mine["reg"]["nodeId"]

            # 没有任何项目绑定：exec_a 可见 public + 本人 private，exec_b 与 admin 只见 public。
            assert set(_ids((await exec_a.get("/api/v1/nodes")).json())) == {public_id, private_id}
            assert set(_ids((await exec_a.get("/api/v1/nodes?project_scope=true")).json())) == {public_id, private_id}
            assert set(_ids((await exec_a.get("/api/v1/nodes?chat_scope=true")).json())) == {public_id, private_id}
            assert _ids((await exec_a.get("/api/v1/nodes?chat_scope=true&scope=private")).json()) == [private_id]
            assert _ids((await exec_b.get("/api/v1/nodes")).json()) == [public_id]
            assert _ids((await admin.get("/api/v1/nodes")).json()) == [public_id]

            # 即使项目策略 nodes.allowedNodeIds 为空，公共节点与本人私有节点均可直接用于对话，且 build_agent_toolkit 均放行。
            created = await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Scope Proj",
                    "key": "scope-proj",
                    "members": [{"name": "scope_exec", "owner": True}],
                    "policy": {"nodes": {"allowedNodeIds": []}},
                },
            )
            assert created.status_code == 200, created.text
            assert (await exec_a.post("/api/v1/projects/scope-proj/select")).status_code == 200

            for nid in (public_id, private_id):
                ok_sess = await exec_a.post(
                    "/api/v1/chat/sessions",
                    json={"title": f"use {nid}", "executionTarget": {"mode": "node", "nodeId": nid}},
                )
                assert ok_sess.status_code == 200, ok_sess.text

            rt = app.state.runtime
            exec_a_uid = str((await exec_a.get("/api/v1/auth/me")).json()["userId"])
            exec_b_uid = str((await exec_b.get("/api/v1/auth/me")).json()["userId"])

            with _as_user(rt, "scope-exec@example.com"):
                assert set(allowed_node_ids_for_chat(rt)) == {public_id, private_id}
                scopes_a = normalize_chat_tool_scopes(build_chat_project_tool_scopes(rt))
                for nid in (public_id, private_id):
                    built = build_agent_toolkit(
                        ai_gateway=rt.core.ai_gateway,
                        project_tool_scopes=scopes_a,
                        current_user_resolver=lambda uid=exec_a_uid: uid,
                        node_gateway=rt.node_gateway,
                        execution_target={"mode": "node", "nodeId": nid},
                        tenant_id="t-1",
                    )
                    assert built.node_info is not None and built.node_info["nodeId"] == nid
            with _as_user(rt, ADMIN_EMAIL):
                assert set(allowed_node_ids_for_chat(rt)) == {public_id}

            # 他人（exec_b / admin）与未传 user_id（fail-closed）装配他人私有节点 → 404 node_not_found。
            with _as_user(rt, "scope-exec-b@example.com"):
                scopes_b = normalize_chat_tool_scopes(build_chat_project_tool_scopes(rt))
                with pytest.raises(ServiceError) as b_err:
                    build_agent_toolkit(
                        ai_gateway=rt.core.ai_gateway,
                        project_tool_scopes=scopes_b,
                        current_user_resolver=lambda uid=exec_b_uid: uid,
                        node_gateway=rt.node_gateway,
                        execution_target={"mode": "node", "nodeId": private_id},
                        tenant_id="t-1",
                    )
                assert b_err.value.http_status == 404 and b_err.value.code == "node_not_found"

            with pytest.raises(ServiceError) as anon_err:
                rt.node_gateway.resolve_node(node_id=private_id, tenant_id="t-1")
            assert anon_err.value.http_status == 404 and anon_err.value.code == "node_not_found"

            # /api/v1/projects/options 不再返回项目节点绑定候选项。
            opts = (await admin.get("/api/v1/projects/options")).json()
            assert opts["nodes"] == []
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_set_node_scope_admin_switches_public_and_private() -> None:
    """管理员行内切换节点可见范围：存储行与在线会话副本同步改，GET /api/v1/nodes 与聊天作用域立即反映。"""
    from wharttest_server.chat_scope import allowed_node_ids_for_chat

    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as exec_a, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin, role_code="scope_exec_a", permissions=["project.view", "node.exec"], email="scope-a@example.com"
            )
            await _login(exec_a, "scope-a@example.com", USER_PWD)
            rt = app.state.runtime
            gateway = rt.node_gateway
            admin_uid = str((await admin.get("/api/v1/auth/me")).json()["userId"])

            shared = await _mint_and_register(admin, anon, label="shared-host")
            await _attach(app, shared["reg"]["nodeToken"], workdir="/srv/shared")
            mine = await _mint_and_register(admin, anon, label="admin-private", scope="private")
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/admin")
            offline = await _mint_and_register(admin, anon, label="offline-host")
            shared_id, mine_id, offline_id = (n["reg"]["nodeId"] for n in (shared, mine, offline))
            with _as_user(rt, ADMIN_EMAIL):
                assert set(allowed_node_ids_for_chat(rt)) == {shared_id, mine_id}
            with _as_user(rt, "scope-a@example.com"):
                assert set(allowed_node_ids_for_chat(rt)) == {shared_id}

            # 切换前：公共节点对普通用户「可见但不可改」→ 403
            forbidden = await exec_a.post(f"/api/v1/nodes/{shared_id}/scope", json={"scope": "private"})
            assert forbidden.status_code == 403 and forbidden.json()["code"] == "public_item_forbidden"

            # 公共 → 私有（在线）：owner 记为管理员本人，响应是列表条目形态且会话仍在线；存储行与会话副本同步改
            switched = await admin.post(f"/api/v1/nodes/{shared_id}/scope", json={"scope": "private"})
            assert switched.status_code == 200, switched.text
            assert switched.json()["scope"] == "private"
            assert switched.json()["ownerUserId"] == admin_uid
            assert switched.json()["status"] == "online"
            assert gateway._store.get_node(shared_id)["ownerUserId"] == admin_uid
            assert gateway._live_nodes[shared_id].scope == "private"
            assert gateway._live_nodes[shared_id].owner_user_id == admin_uid
            # GET /api/v1/nodes 立即反映（不必等节点重连）；切换后对普通用户不可见即不存在（404）
            admin_view = (await admin.get("/api/v1/nodes")).json()
            row = _node_item(admin_view, shared_id)
            assert row["scope"] == "private" and row["ownerUserId"] == admin_uid
            assert row["status"] == "online"
            assert shared_id not in _ids((await admin.get("/api/v1/nodes?scope=public")).json())
            hidden = await exec_a.post(f"/api/v1/nodes/{shared_id}/scope", json={"scope": "public"})
            assert hidden.status_code == 404 and hidden.json()["code"] == "node_not_found"
            # 只读内存态的聊天作用域读的是会话副本：切为私有后他人不可见，管理员本人仍可见
            with _as_user(rt, ADMIN_EMAIL):
                assert set(allowed_node_ids_for_chat(rt)) == {mine_id, shared_id}
            with _as_user(rt, "scope-a@example.com"):
                assert allowed_node_ids_for_chat(rt) == []

            # 离线节点同样可切：响应 status=offline，列表立即反映
            off = await admin.post(f"/api/v1/nodes/{offline_id}/scope", json={"scope": "private"})
            assert off.status_code == 200, off.text
            assert off.json()["scope"] == "private" and off.json()["status"] == "offline"
            assert _node_item((await admin.get("/api/v1/nodes")).json(), offline_id)["scope"] == "private"

            # 私有 → 公共：owner 清空；存储行、会话副本、列表与聊天作用域一起变化
            public = await admin.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": "public"})
            assert public.status_code == 200, public.text
            assert public.json()["scope"] == "public" and public.json()["ownerUserId"] is None
            assert gateway._store.get_node(mine_id)["ownerUserId"] == ""
            assert gateway._live_nodes[mine_id].scope == "public"
            assert gateway._live_nodes[mine_id].owner_user_id == ""
            assert _node_item((await admin.get("/api/v1/nodes")).json(), mine_id)["ownerUserId"] is None
            assert set(_ids((await admin.get("/api/v1/nodes?scope=private")).json())) == {shared_id, offline_id}
            assert set(_ids((await admin.get("/api/v1/nodes?scope=public")).json())) == {mine_id}
            with _as_user(rt, ADMIN_EMAIL):
                assert set(allowed_node_ids_for_chat(rt)) == {mine_id, shared_id}
            with _as_user(rt, "scope-a@example.com"):
                assert set(allowed_node_ids_for_chat(rt)) == {mine_id}

            # 同值切换是幂等 no-op；非法值 / 空值 → 400 且不落库（置为 public 必须显式）
            again = await admin.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": "public"})
            assert again.status_code == 200 and again.json()["ownerUserId"] is None
            for bad in ("team", ""):
                invalid = await admin.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": bad})
                assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_item_scope"
            assert gateway._store.get_node(mine_id)["scope"] == "public"
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_set_node_scope_requires_manage_and_hides_others_private() -> None:
    """POST /api/v1/nodes/{id}/scope 与吊销同口径：owner 改成公共 403、公共项 403、他人私有（含管理员）404。"""
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as exec_a,
            _client(app) as exec_b,
            _client(app) as plain,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin, role_code="scope_exec_a", permissions=["project.view", "node.exec"], email="scope-a@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_exec_b", permissions=["project.view", "node.exec"], email="scope-b@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_plain", permissions=["project.view"], email="scope-plain@example.com"
            )
            await _login(exec_a, "scope-a@example.com", USER_PWD)
            await _login(exec_b, "scope-b@example.com", USER_PWD)
            await _login(plain, "scope-plain@example.com", USER_PWD)
            gateway = app.state.runtime.node_gateway

            mine = await _mint_and_register(exec_a, anon, label="mine-private", scope="private")
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/a")
            shared = await _mint_and_register(admin, anon, label="shared-host")
            mine_id, shared_id = mine["reg"]["nodeId"], shared["reg"]["nodeId"]
            owner_a = mine["mint"]["ownerUserId"]

            # 路由闸门与签发 / 吊销同口径：没有 node.manage / node.exec → 403
            gated = await plain.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": "private"})
            assert gated.status_code == 403

            # owner 把自己的私有节点改成公共 → 403 public_item_forbidden，存储行与会话副本都不变
            denied = await exec_a.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": "public"})
            assert denied.status_code == 403 and denied.json()["code"] == "public_item_forbidden"
            assert gateway._store.get_node(mine_id)["scope"] == "private"
            assert gateway._live_nodes[mine_id].scope == "private"
            # 同值切换是 owner 本人可用的 no-op（无需 node.manage）
            kept = await exec_a.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": "private"})
            assert kept.status_code == 200, kept.text
            assert kept.json()["scope"] == "private" and kept.json()["ownerUserId"] == owner_a
            # 公共节点对普通用户 → 403
            forbidden = await exec_a.post(f"/api/v1/nodes/{shared_id}/scope", json={"scope": "private"})
            assert forbidden.status_code == 403 and forbidden.json()["code"] == "public_item_forbidden"

            # 他人私有（含管理员）→ 404 node_not_found，不泄露存在性；不存在的 id 同口径
            for client in (exec_b, admin):
                resp = await client.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": "public"})
                assert resp.status_code == 404 and resp.json()["code"] == "node_not_found"
            missing = await admin.post("/api/v1/nodes/node-missing/scope", json={"scope": "private"})
            assert missing.status_code == 404 and missing.json()["code"] == "node_not_found"

            # 非法值 / 空值 → 400 invalid_item_scope（置为 public 必须显式）
            for bad in ("team", ""):
                invalid = await exec_a.post(f"/api/v1/nodes/{mine_id}/scope", json={"scope": bad})
                assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_item_scope"

            # 自始至终都是 a 的私有节点：本人列表照旧可见，他人看不到
            row = _node_item((await exec_a.get("/api/v1/nodes")).json(), mine_id)
            assert row["scope"] == "private" and row["ownerUserId"] == owner_a
            assert mine_id not in _ids((await exec_b.get("/api/v1/nodes")).json())
    finally:
        await app.state.runtime.stop()


@pytest.mark.asyncio
async def test_global_search_nodes_follow_item_scope_visibility() -> None:
    """全局搜索的节点区块与 GET /api/v1/nodes 同口径（WHTEST-950）：可见面 = public ∪ 本人 private。

    node.manage 不放大可见面；项目策略 nodes.allowedNodeIds 的残留（节点绑定后转私有）也不会让非管理者
    搜到他人私有节点的名称 / 在线状态 / 平台。
    """
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as exec_a,
            _client(app) as exec_b,
            _client(app) as plain,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin, role_code="scope_exec_a", permissions=["project.view", "node.exec"], email="scope-a@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_exec_b", permissions=["project.view", "node.exec"], email="scope-b@example.com"
            )
            await _create_role_and_user(
                admin, role_code="scope_plain", permissions=["project.view"], email="scope-plain@example.com"
            )
            await _login(exec_a, "scope-a@example.com", USER_PWD)
            await _login(exec_b, "scope-b@example.com", USER_PWD)
            await _login(plain, "scope-plain@example.com", USER_PWD)
            rt = app.state.runtime

            mine = await _mint_and_register(exec_a, anon, label="mine-private", scope="private")
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/a")
            shared = await _mint_and_register(admin, anon, label="shared-host")
            await _attach(app, shared["reg"]["nodeToken"], workdir="/srv/shared")
            # 白名单残留：公共节点先绑进 exec_b 可见的项目策略，再被管理员转为私有（项目策略不会随之清理）。
            bound = await _mint_and_register(admin, anon, label="bound-then-private")
            await _attach(app, bound["reg"]["nodeToken"], workdir="/srv/bound")
            mine_id, shared_id, bound_id = mine["reg"]["nodeId"], shared["reg"]["nodeId"], bound["reg"]["nodeId"]
            created = await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Scope Proj",
                    "key": "scope-proj",
                    "members": [{"name": "scope_exec_b"}],
                    "policy": {"nodes": {"allowedNodeIds": [bound_id]}},
                },
            )
            assert created.status_code == 200, created.text
            switched = await admin.post(f"/api/v1/nodes/{bound_id}/scope", json={"scope": "private"})
            assert switched.status_code == 200, switched.text
            with _as_user(rt, "scope-b@example.com"):
                assert bound_id in rt.core.identity.visible_allowed_node_ids(tenant_id="t-1")

            async def search(client: AsyncClient, q: str) -> set[str]:
                resp = await client.get("/api/v1/search", params={"q": q})
                assert resp.status_code == 200, resp.text
                return _search_ids(resp.json())

            # 他人与 node.manage 都搜不到他人私有节点（名称 / 在线状态 / 平台一个都不泄露）。
            assert await search(exec_b, "mine-private") == set()
            assert await search(admin, "mine-private") == set()
            # 白名单残留不放大：exec_b 的项目策略里仍挂着 bound_id，但搜索不得命中。
            assert await search(exec_b, "bound-then-private") == set()
            # 本人能搜到自己的私有节点（名称 / 在线状态 / 平台齐全）。
            own = (await exec_a.get("/api/v1/search", params={"q": "mine-private"})).json()["nodes"]
            assert own == [{"id": mine_id, "name": "mine-private", "status": "online", "platform": "posix"}]
            assert await search(admin, "bound-then-private") == {bound_id}
            # 公共节点对所有持节点权限的用户可搜；无节点权限的用户整个类别为空。
            assert await search(exec_a, "shared-host") == {shared_id}
            assert await search(exec_b, "shared-host") == {shared_id}
            assert await search(plain, "shared-host") == set()
            # 与 GET /api/v1/nodes 列表的可见面一致（空查询列出全部可见节点）。
            for client in (exec_a, exec_b, admin):
                listed = set(_ids((await client.get("/api/v1/nodes")).json()))
                assert await search(client, "") == listed
    finally:
        await app.state.runtime.stop()


def _overview_nodes_expectation(items: list[dict[str, Any]]) -> dict[str, int]:
    """按 GET /api/v1/nodes 的可见条目推出总览 nodes 聚合应得的数字（同一可见面、同一口径）。"""
    total = len(items)
    online = sum(1 for item in items if item["status"] == "online")
    private = sum(1 for item in items if item["scope"] == "private")
    return {
        "total": total,
        "online": online,
        "offline": max(0, total - online),
        "readOnly": sum(1 for item in items if item["readOnly"]),
        "public": total - private,
        "private": private,
        "projectAllowed": total,
    }


@pytest.mark.asyncio
async def test_dashboard_overview_nodes_follow_item_scope_visibility() -> None:
    """首页运营总览的 nodes 聚合与 GET /api/v1/nodes 同口径（WHTEST-956）：可见面 = public ∪ 本人 private。

    他人新建私有节点上线 / 掉线后，node.manage 持有者与其他用户的 total / online / readOnly / private
    一个都不能变（否则可从数字推断他人私有节点的存在与上下线）；项目策略白名单残留同样不放大。
    HTTP（异步聚合）与同步聚合两个入口同口径；无节点权限的用户 nodes 为 None。
    """
    from wharttest_server.dashboard_metrics import collect_operational_overview_sync

    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with (
            _client(app) as admin,
            _client(app) as exec_a,
            _client(app) as exec_b,
            _client(app) as plain,
            _client(app) as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            await _create_role_and_user(
                admin,
                role_code="scope_exec_a",
                permissions=["project.view", "node.exec"],
                email="scope-a@example.com",
            )
            await _create_role_and_user(
                admin,
                role_code="scope_exec_b",
                permissions=["project.view", "node.exec"],
                email="scope-b@example.com",
            )
            await _create_role_and_user(
                admin,
                role_code="scope_plain",
                permissions=["project.view"],
                email="scope-plain@example.com",
            )
            await _login(exec_a, "scope-a@example.com", USER_PWD)
            await _login(exec_b, "scope-b@example.com", USER_PWD)
            await _login(plain, "scope-plain@example.com", USER_PWD)
            rt = app.state.runtime

            await _mint_and_register(admin, anon, label="shared-host")
            # 白名单残留：公共节点先绑进 exec_b 可见的项目策略，再被管理员转为私有（项目策略不会随之清理）。
            bound = await _mint_and_register(admin, anon, label="bound-then-private")
            bound_id = bound["reg"]["nodeId"]
            created = await admin.post(
                "/api/v1/projects",
                json={
                    "name": "Scope Proj",
                    "key": "scope-proj",
                    "members": [{"name": "scope_exec_b"}],
                    "policy": {"nodes": {"allowedNodeIds": [bound_id]}},
                },
            )
            assert created.status_code == 200, created.text
            switched = await admin.post(
                f"/api/v1/nodes/{bound_id}/scope", json={"scope": "private"}
            )
            assert switched.status_code == 200, switched.text
            with _as_user(rt, "scope-b@example.com"):
                assert bound_id in rt.core.identity.visible_allowed_node_ids(tenant_id="t-1")

            async def overview_nodes(client: AsyncClient) -> dict[str, int]:
                listed = await client.get("/api/v1/nodes")
                assert listed.status_code == 200, listed.text
                overview = await client.get("/api/v1/dashboard/overview")
                assert overview.status_code == 200, overview.text
                summary = overview.json()["nodes"]
                assert summary == _overview_nodes_expectation(listed.json()["items"])
                return summary

            # 基线：管理员（node.manage）只多看到自己转私有的 bound；exec_b 的白名单残留不计入。
            admin_baseline = await overview_nodes(admin)
            exec_b_baseline = await overview_nodes(exec_b)
            assert admin_baseline == {
                "total": 2,
                "online": 0,
                "offline": 2,
                "readOnly": 0,
                "public": 1,
                "private": 1,
                "projectAllowed": 2,
            }
            assert exec_b_baseline == {
                "total": 1,
                "online": 0,
                "offline": 1,
                "readOnly": 0,
                "public": 1,
                "private": 0,
                "projectAllowed": 1,
            }

            # 他人新建私有节点并上线：只有本人 exec_a 的数字变化，管理员与 exec_b 一个都不变。
            mine = await _mint_and_register(exec_a, anon, label="mine-private", scope="private")
            await _attach(app, mine["reg"]["nodeToken"], workdir="/home/a")
            exec_a_online = await overview_nodes(exec_a)
            assert (
                exec_a_online["total"] == 2
                and exec_a_online["online"] == 1
                and exec_a_online["private"] == 1
            )
            assert await overview_nodes(admin) == admin_baseline
            assert await overview_nodes(exec_b) == exec_b_baseline

            # 上线 → 掉线：本人 online 归零，他人数字同样不变（无法从总览推断他人私有节点的上下线）。
            await rt.node_gateway.detach_node(mine["reg"]["nodeId"])
            exec_a_offline = await overview_nodes(exec_a)
            assert exec_a_offline["online"] == 0 and exec_a_offline["total"] == 2
            assert await overview_nodes(admin) == admin_baseline
            assert await overview_nodes(exec_b) == exec_b_baseline

            # 同步聚合入口同口径；无节点权限的用户拿到 None 而不是 0 或全量。
            with _as_user(rt, "scope-b@example.com"):
                assert collect_operational_overview_sync(rt)["nodes"] == exec_b_baseline
            plain_overview = await plain.get("/api/v1/dashboard/overview")
            assert plain_overview.status_code == 200, plain_overview.text
            assert plain_overview.json()["nodes"] is None
    finally:
        await app.state.runtime.stop()


def test_pg_schema_ddl_has_idempotent_scope_columns() -> None:
    from wharttest_services.persistence import CORE_SCHEMA_DDL

    assert "scope TEXT NOT NULL DEFAULT 'public'" in CORE_SCHEMA_DDL
    assert "owner_user_id TEXT NOT NULL DEFAULT ''" in CORE_SCHEMA_DDL
    assert (
        "ALTER TABLE core_execution_nodes ADD COLUMN IF NOT EXISTS scope TEXT NOT NULL DEFAULT 'public';"
        in CORE_SCHEMA_DDL
    )
    assert (
        "ALTER TABLE core_execution_nodes ADD COLUMN IF NOT EXISTS owner_user_id TEXT NOT NULL DEFAULT '';"
        in CORE_SCHEMA_DDL
    )


def test_node_store_memory_rows_carry_scope_and_legacy_defaults_to_public() -> None:
    from wharttest_services.item_scope import ensure_item_visible
    from wharttest_services.node_store import NodeRegistryStore

    store = NodeRegistryStore()
    row = store.insert_node({"id": "node-1", "credential_hash": "h1", "scope": "private", "owner_user_id": "u-a"})
    assert row["scope"] == "private" and row["ownerUserId"] == "u-a"
    legacy = store.insert_node({"id": "node-legacy", "credential_hash": "h2"})
    assert legacy["scope"] == "public" and legacy["ownerUserId"] == ""
    assert store.get_node("node-1")["scope"] == "private"
    assert {n["scope"] for n in store.list_nodes()} == {"private", "public"}

    with pytest.raises(ServiceError) as exc:
        ensure_item_visible(
            {"scope": "private", "ownerUserId": "u-a"},
            user_id="u-b",
            not_found_code="node_not_found",
            not_found_message="节点不存在。",
        )
    assert exc.value.http_status == 404 and exc.value.code == "node_not_found"
