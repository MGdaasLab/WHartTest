"""Host-side detached orchestration for API testing batch runs executed via an execution node.

Why host-orchestrated:
- A T1 plugin's reverse RPC (`host.node.httpRequest`) is only serviceable while a `client.invoke`
  is in flight on the stdio channel; a background thread inside the worker cannot write to stdout.
- Mirroring `ui_node_run.py`, when `api-testing` creates a node-mode batch run (`runs/start`,
  `suites/run`, `ai/run-cases` with `nodeId`), the worker persists the `queued` run row and
  returns immediately with `executionMode="node"`.
- This module spawns a detached asyncio task that drives `runs/node-step` one item / scenario
  iteration at a time. Each `runs/node-step` invoke holds the T1 channel while executing that
  single item/scenario (all HTTP steps, pre/post hooks, variable extraction, assertions run inside
  the worker with `ctx.node_http`), releasing the T1 lock between items so `runs/get` polling and
  `runs/cancel` stay responsive.
"""

from __future__ import annotations

import asyncio
from typing import Any

from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

from .common import logger
from .plugin_host_nodes import plugin_wants_node_exec

_STEP_TIMEOUT_SECONDS = 180.0
_FINALIZE_TIMEOUT_SECONDS = 30.0
# Defensive upper bound matching MAX_RUN_ITEMS (1000) + small margin.
_MAX_NODE_STEPS = 1024

_ACTIVE_API_NODE_RUNS: set[tuple[str, str, str]] = set()
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()


def _find_t1_client(rt: Any, plugin_id: str) -> Any | None:
    host = getattr(rt, "host", None)
    for contrib in getattr(host, "contributions", None) or ():
        if getattr(contrib, "plugin_id", None) == plugin_id and getattr(contrib, "point", None) == "t1.client":
            client = getattr(contrib, "value", None)
            if client is not None and hasattr(client, "invoke"):
                return client
    return None


def _trusted_scope(
    *, tenant_id: str, project_id: str, user_id: str, user_display_name: str
) -> dict[str, Any]:
    return {
        "tenantId": tenant_id,
        "projectId": project_id,
        "userId": user_id,
        "userDisplayName": user_display_name or user_id,
    }


def _extract_node_run_spec(result: Any) -> tuple[str, str] | None:
    """Detect a node-mode API batch run response from `runs/start`, `suites/run`, or `ai/run-cases`."""
    if not isinstance(result, dict):
        return None
    item = result.get("item") if isinstance(result.get("item"), dict) else None
    mode = str(result.get("executionMode") or (item.get("executionMode") if item else "") or "").strip()
    if mode != "node":
        return None
    run_id = str(
        result.get("runId")
        or (item.get("id") if item else "")
        or ""
    ).strip()
    node_id = str(
        result.get("nodeId")
        or (item.get("nodeId") if item else "")
        or ""
    ).strip()
    if not run_id or not node_id:
        return None
    return run_id, node_id


async def _run_api_node_loop(
    rt: Any,
    *,
    plugin_id: str,
    tenant_id: str,
    project_id: str,
    run_id: str,
    node_id: str,
    user_id: str,
    user_display_name: str,
    identity_ctx: RequestIdentityContext | None,
) -> None:
    key = (tenant_id, project_id, run_id)
    client = _find_t1_client(rt, plugin_id)
    if client is None:
        logger.warning("API 节点批量执行跳过：找不到插件 %s 的 T1 通道（run=%s）", plugin_id, run_id)
        _ACTIVE_API_NODE_RUNS.discard(key)
        return

    scope = _trusted_scope(
        tenant_id=tenant_id,
        project_id=project_id,
        user_id=user_id,
        user_display_name=user_display_name,
    )
    tok = bind_request_context(identity_ctx) if identity_ctx is not None else None
    try:
        for _ in range(_MAX_NODE_STEPS):
            step_res = await client.invoke(
                "runs/node-step",
                {"runId": run_id, "nodeId": node_id, "_host": dict(scope)},
                tenant=tenant_id,
                timeout=_STEP_TIMEOUT_SECONDS,
            )
            if not isinstance(step_res, dict) or step_res.get("done") is True:
                return
            if step_res.get("ok") is False:
                err_msg = str(step_res.get("message") or step_res.get("code") or "节点步骤执行失败")
                await _best_effort_finalize(client, tenant_id, scope, run_id, err_msg)
                return
            # Yield to the event loop so concurrent runs/get or runs/cancel calls can interleave.
            await asyncio.sleep(0)
        await _best_effort_finalize(
            client, tenant_id, scope, run_id, f"执行步数超过安全上限（{_MAX_NODE_STEPS}）。"
        )
    except asyncio.CancelledError:
        await _best_effort_finalize(client, tenant_id, scope, run_id, "节点执行被宿主取消。")
        raise
    except Exception as exc:  # noqa: BLE001 - detached task must always settle the run cleanly
        logger.warning(
            "API 节点批量执行异常 plugin=%s run=%s node=%s：%s",
            plugin_id,
            run_id,
            node_id,
            exc,
        )
        await _best_effort_finalize(client, tenant_id, scope, run_id, f"节点执行异常：{exc}")
    finally:
        _ACTIVE_API_NODE_RUNS.discard(key)
        if tok is not None:
            reset_request_context(tok)


async def _best_effort_finalize(
    client: Any,
    tenant_id: str,
    scope: dict[str, Any],
    run_id: str,
    error_message: str,
) -> None:
    try:
        await client.invoke(
            "runs/node-finalize",
            {"runId": run_id, "error": error_message[:500], "_host": dict(scope)},
            tenant=tenant_id,
            timeout=_FINALIZE_TIMEOUT_SECONDS,
        )
    except Exception:  # noqa: BLE001
        pass


def maybe_start_api_node_run(
    rt: Any,
    *,
    plugin_id: str,
    manifest: Any,
    result: Any,
    tenant_id: str,
    project_id: str,
    user_id: str,
    user_display_name: str = "",
    identity_ctx: RequestIdentityContext | None = None,
) -> bool:
    """Inspect a T1 action result and launch a detached node-step loop if it started a node API run."""
    spec = _extract_node_run_spec(result)
    if spec is None:
        return False
    if not plugin_wants_node_exec(manifest):
        return False
    run_id, node_id = spec
    key = (tenant_id, project_id, run_id)
    if key in _ACTIVE_API_NODE_RUNS:
        return False
    _ACTIVE_API_NODE_RUNS.add(key)
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _ACTIVE_API_NODE_RUNS.discard(key)
        return False
    task = loop.create_task(
        _run_api_node_loop(
            rt,
            plugin_id=plugin_id,
            tenant_id=tenant_id,
            project_id=project_id,
            run_id=run_id,
            node_id=node_id,
            user_id=user_id,
            user_display_name=user_display_name,
            identity_ctx=identity_ctx,
        ),
        name=f"wharttest-api-node-run-{run_id}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return True
