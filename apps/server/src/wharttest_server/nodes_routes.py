"""Dedicated FastAPI router for Agent host execution node tunnels (`/api/v1/nodes/*`, `/api/ws/nodes/connect`)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from wharttest_contracts import ServiceError
from wharttest_services.item_scope import (
    ensure_item_writable,
    filter_visible_items,
    is_item_visible_to,
    resolve_item_scope,
)
from wharttest_services.node_gateway import NODE_NOT_FOUND_CODE, node_not_found_message


def _now_iso_helper() -> str:
    return datetime.now(UTC).isoformat()

# 节点列表读口径（docs/PERMISSION-ACTIONS.md §4）：node.view ∪ 管理类动作 ∪ node.exec。
# create / edit / delete / exec 在注册表里都不蕴含 view，所以逐点列出。
NODE_LIST_READ = ("node.view", "node.create", "node.edit", "node.delete", "node.exec")


class _NodeScopeBody(BaseModel):
    scope: str


if TYPE_CHECKING:
    from .runtime import PlatformRuntime


def build_nodes_router(
    rt: PlatformRuntime,
    *,
    require_permission: Callable[[str], None],
    require_any_permission: Callable[..., None],
) -> APIRouter:
    """Create routes for node registration tokens, live node inspection, revocation, and WSS tunnels."""
    router = APIRouter()

    # 环境初始化批次（内存态）：POST 秒回批次号、后台任务逐包 env.init、GET 轮询取结果。
    # 进程重启丢批次属可接受（结果以节点重探快照为准）；条目带 _task 引用防 GC。
    env_init_batches: dict[str, dict[str, Any]] = {}

    @router.get("/api/v1/nodes")
    async def list_execution_nodes(
        online_only: bool = False,
        project_scope: bool = False,
        chat_scope: bool = False,
        scope: str = "all",
    ) -> dict[str, Any]:
        # 节点已取消项目绑定：可见面统一为 public ∪ 本人 private（project_scope/chat_scope 参数保留兼容但不再按项目收窄）。
        _ = (project_scope, chat_scope)
        require_any_permission(*NODE_LIST_READ)
        tenant_id = rt.core.identity.current_tenant_id
        user_id = rt.core.identity.current_user_id
        items = await rt.node_gateway.list_nodes_async(
            tenant_id=tenant_id,
            online_only=online_only,
        )
        enriched = filter_visible_items(items, user_id=user_id, scope_filter=scope)

        online_count = sum(1 for item in enriched if item.get("status") == "online")
        return {
            "items": enriched,
            "total": len(enriched),
            "onlineCount": online_count,
            "backend": rt.node_gateway.status()["backend"],
        }

    @router.post("/api/v1/nodes/tokens")
    async def mint_node_registration_token(body: dict[str, Any] | None = None) -> dict[str, Any]:
        # 公共节点的令牌签发需 node.create；私有节点任何持 node.exec 的登录用户都可为自己签发（owner = 本人）。
        require_any_permission("node.create", "node.exec")
        payload = body or {}
        can_manage = rt.allowed("node.create")
        user_id = rt.core.identity.current_user_id
        item_scope, owner_user_id = resolve_item_scope(
            payload, user_id=user_id, can_manage=can_manage
        )
        return rt.node_gateway.mint_registration_token(
            tenant_id=rt.core.identity.current_tenant_id,
            project_id="",
            label=str(payload.get("label") or payload.get("name") or ""),
            ttl_seconds=int(payload.get("ttlSeconds") or 900),
            scope=item_scope,
            owner_user_id=owner_user_id or "",
        )

    @router.post("/api/v1/nodes/register")
    async def register_execution_node(body: dict[str, Any]) -> dict[str, Any]:
        return await rt.node_gateway.register_node_async(
            registration_token=str(body.get("registrationToken") or body.get("token") or ""),
            name=str(body.get("name") or ""),
            os_name=str(body.get("osName") or body.get("os") or "posix"),
            distro=str(body.get("distro") or ""),
            arch=str(body.get("arch") or ""),
        )

    @router.delete("/api/v1/nodes/{node_id}")
    async def revoke_execution_node(node_id: str) -> dict[str, Any]:
        # 本人可吊销自己的私有节点；公共节点需 node.delete；他人私有一律 404（不泄露存在性）。
        require_any_permission("node.delete", "node.exec")
        tenant_id = rt.core.identity.current_tenant_id
        item = await rt.node_gateway.find_node_async(node_id, tenant_id=tenant_id)
        ensure_item_writable(
            item,
            user_id=rt.core.identity.current_user_id,
            can_manage=rt.allowed("node.delete"),
            not_found_code=NODE_NOT_FOUND_CODE,
            not_found_message=node_not_found_message(node_id),
        )
        result = await rt.node_gateway.revoke_node_async(node_id, tenant_id=tenant_id)
        rt.core.identity.prune_revoked_node_from_policies(node_id, tenant_id=tenant_id)
        return result

    @router.post("/api/v1/nodes/{node_id}/scope")
    async def set_execution_node_scope(node_id: str, body: _NodeScopeBody) -> dict[str, Any]:
        # 与吊销同口径：本人可改自己的私有节点，公共节点 / 改成公共需 node.edit，他人私有一律 404；
        # 逐条判权在网关（find_node_async → ensure_item_writable → resolve_scope_change）。
        require_any_permission("node.edit", "node.exec")
        return await rt.node_gateway.set_node_scope_async(
            node_id,
            body.scope,
            user_id=rt.core.identity.current_user_id,
            can_manage=rt.allowed("node.edit"),
            tenant_id=rt.core.identity.current_tenant_id,
        )

    @router.post("/api/v1/nodes/{node_id}/env/probe")
    async def probe_execution_node_environment(node_id: str) -> dict[str, Any]:
        # 触发节点重探环境并返回最新快照（节点页「重新检测」）。读面权限即可：探测是节点
        # 本地的只读遥测（--version 类固定探测），不接受任何控制面 argv；可见性 404 在网关。
        require_any_permission(*NODE_LIST_READ)
        report = await rt.node_gateway.probe_node_environment_async(
            node_id,
            user_id=rt.core.identity.current_user_id,
            tenant_id=rt.core.identity.current_tenant_id,
        )
        return {"envReport": report}

    @router.post("/api/v1/nodes/{node_id}/env/init")
    async def init_execution_node_environment(node_id: str, body: dict[str, Any]) -> dict[str, Any]:
        # 环境初始化编排：本人私有节点可发起，公共节点需 node.edit（与可见范围切换同口径）。
        # 平台只派「组件 + 包」；下载 URL 由节点按自己的服务端地址拼装并复核同源，
        # 安装逻辑全部在节点二进制内（docs/AGENT-EXECUTION-ARCHITECTURE.md §5.5）。
        require_any_permission("node.edit", "node.exec")
        artifact_ids = body.get("artifactIds")
        if not isinstance(artifact_ids, list) or not artifact_ids or len(artifact_ids) > 8:
            raise ServiceError(
                "node_env_init_invalid", "artifactIds 必须是 1–8 个安装包 id。", http_status=400
            )
        node = await rt.node_gateway.find_node_async(
            node_id, tenant_id=rt.core.identity.current_tenant_id
        )
        ensure_item_writable(
            node,
            user_id=rt.core.identity.current_user_id,
            can_manage=rt.allowed("node.edit"),
            not_found_code=NODE_NOT_FOUND_CODE,
            not_found_message=node_not_found_message(node_id),
        )
        assert node is not None
        # 平台精确匹配：goos（runtime.GOOS）优先；旧节点没带时按 osName 回落推导。
        node_goos = str(node.get("goos") or "").strip().lower()
        if node_goos not in ("windows", "linux", "darwin"):
            node_goos = "windows" if node.get("osName") == "nt" else "linux"

        # 逐包核对（同步、快）：登记必须存在，且 os / arch 与目标节点精确一致（错平台 400 不下发）。
        plans: list[dict[str, Any]] = []
        for artifact_id in artifact_ids[:8]:
            record = await asyncio.to_thread(
                rt.node_env_packages.get_artifact, str(artifact_id), rt.core.identity.current_tenant_id
            )
            if record is None:
                raise ServiceError(
                    "node_package_not_found", f"安装包 {artifact_id} 不存在或已删除。", http_status=404
                )
            if record["os"] != node_goos:
                raise ServiceError(
                    "node_env_init_invalid",
                    f"安装包 {record['id']} 的目标系统（{record['os']}）与节点平台（{node_goos}）不符。",
                    http_status=400,
                )
            if record["arch"] != node.get("arch"):
                raise ServiceError(
                    "node_env_init_invalid",
                    f"安装包 {record['id']} 的架构（{record['arch']}）与节点架构（{node.get('arch')}）不符。",
                    http_status=400,
                )
            plans.append(
                {
                    "component": record["component"],
                    "version": record["version"],
                    "packagePath": f"/api/v1/nodes/env-package-files/{record['id']}/download",
                    "sha256": record["sha256"],
                    "sizeBytes": record["sizeBytes"],
                    "artifactId": record["id"],
                }
            )

        # 异步批次（WHTEST-1674 根治）：POST 秒回批次号，逐包 env.init 在后台任务里跑，
        # 前端经 GET env/init/{batch_id} 轮询——同步长挂（反代超时断连拿不到结果）从此不存在。
        # 批次清扫：done 超 1 小时的条目与超额最旧条目就地淘汰，字典不无限增长（WHTEST-1682）。
        now_mono = asyncio.get_running_loop().time()
        for stale_id in [k for k, v in env_init_batches.items() if v.get("status") == "done"]:
            entry_stale = env_init_batches[stale_id]
            if entry_stale.get("status") == "done":
                created = entry_stale.get("_created_mono") or 0
                if now_mono - created > 3600:
                    env_init_batches.pop(stale_id, None)
        while len(env_init_batches) > 50:
            oldest = min(
                (k for k, v in env_init_batches.items() if v.get("status") == "done"),
                key=lambda k: env_init_batches[k].get("_created_mono") or 0,
                default=None,
            )
            if oldest is None:
                break
            env_init_batches.pop(oldest, None)
        batch_id = f"envinit_{uuid4().hex[:12]}"
        env_init_batches[batch_id] = {
            "batchId": batch_id,
            "nodeId": node_id,
            "status": "running",
            "results": None,
            "envReport": None,
            "createdAt": _now_iso_helper(),
            "_created_mono": now_mono,
        }
        user_id = rt.core.identity.current_user_id
        tenant_id = rt.core.identity.current_tenant_id

        async def _run_env_init_batch() -> None:
            entry = env_init_batches[batch_id]
            results: list[dict[str, Any]] = []
            deadline = asyncio.get_running_loop().time() + 30 * 60
            for plan in plans:
                artifact_id = plan.get("artifactId") or ""
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 30:
                    results.append(
                        {
                            "artifactId": artifact_id,
                            "component": plan.get("component") or "",
                            "ok": False,
                            "message": "总时限已用尽，本包未下发；请对其余安装包再次发起初始化。",
                        }
                    )
                    continue
                try:
                    outcome = await rt.node_gateway.call_node(
                        node_id,
                        "env.init",
                        plan,
                        tenant_id=tenant_id,
                        timeout=min(1500.0, remaining - 20),
                    )
                    outcome["artifactId"] = artifact_id
                    results.append(outcome)
                except ServiceError as exc:
                    results.append(
                        {"artifactId": artifact_id, "component": plan.get("component") or "", "ok": False, "message": exc.message}
                    )
                except Exception as exc:  # noqa: BLE001 - 隧道竞态等非业务异常按单包失败收口
                    results.append(
                        {
                            "artifactId": artifact_id,
                            "component": plan.get("component") or "",
                            "ok": False,
                            "message": f"节点通信失败：{type(exc).__name__}",
                        }
                    )
            entry["results"] = results
            # 全部完成后拉一次最新快照（展示性数据，失败只降级为 None）。
            try:
                entry["envReport"] = await rt.node_gateway.probe_node_environment_async(
                    node_id, user_id=user_id, tenant_id=tenant_id
                )
            except Exception:  # noqa: BLE001
                entry["envReport"] = None
            entry["status"] = "done"

        init_task = asyncio.create_task(_run_env_init_batch())
        env_init_batches[batch_id]["_task"] = init_task  # 保活引用，防 GC
        return {"batchId": batch_id, "status": "running", "planned": len(plans)}

    @router.get("/api/v1/nodes/{node_id}/env/init/{batch_id}")
    async def get_execution_node_env_init(node_id: str, batch_id: str) -> dict[str, Any]:
        # 批次轮询：发起人与可读该节点的用户都能看（读写门在 POST）。
        require_any_permission(*NODE_LIST_READ)
        node = await rt.node_gateway.find_node_async(node_id, tenant_id=rt.core.identity.current_tenant_id)
        if node is None or not is_item_visible_to(node, user_id=rt.core.identity.current_user_id):
            raise ServiceError(NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404)
        entry = env_init_batches.get(batch_id)
        if entry is None or entry.get("nodeId") != node_id:
            raise ServiceError("node_env_init_invalid", "初始化批次不存在。", http_status=404)
        return {
            "batchId": batch_id,
            "status": entry.get("status"),
            "results": entry.get("results"),
            "envReport": entry.get("envReport"),
        }

    @router.websocket("/api/ws/nodes/connect")
    async def node_ws_tunnel(websocket: WebSocket) -> None:
        auth_header = websocket.headers.get("authorization", "")
        raw_token = (
            auth_header.removeprefix("Bearer ").strip()
            if auth_header.startswith("Bearer ")
            else str(websocket.query_params.get("token") or "").strip()
        )
        await websocket.accept()
        node_id = ""
        try:
            hello_raw = await asyncio.wait_for(websocket.receive_text(), timeout=15.0)
            hello_msg = json.loads(hello_raw)
            if not isinstance(hello_msg, dict) or hello_msg.get("method") != "node.hello":
                await websocket.close(code=4400, reason="Expected node.hello handshake")
                return
            params = hello_msg.get("params") if isinstance(hello_msg.get("params"), dict) else {}
            if not raw_token:
                raw_token = str(params.get("token") or "").strip()
            cred = await rt.node_gateway.verify_node_token_async(raw_token)
            node_id = cred.node_id
            session = await rt.node_gateway.attach_node(
                credential=cred,
                websocket=websocket,
                hello=params,
            )
            req_id = hello_msg.get("id")
            if req_id is not None:
                await websocket.send_text(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "status": "accepted",
                                "nodeId": session.node_id,
                                "tenantId": session.tenant_id,
                                "heartbeatSeconds": 5,
                            },
                        },
                        ensure_ascii=False,
                    )
                )
            while True:
                raw_text = await websocket.receive_text()
                await rt.node_gateway.handle_ws_message(node_id, raw_text)
        except ServiceError as exc:
            try:
                await websocket.close(code=4401, reason=exc.code)
            except Exception:  # noqa: BLE001
                pass
        except (WebSocketDisconnect, TimeoutError, json.JSONDecodeError):
            pass
        finally:
            if node_id:
                await rt.node_gateway.detach_node(node_id, websocket=websocket)

    return router
