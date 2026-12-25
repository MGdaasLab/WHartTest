"""Execution-node context the host hands to project-scoped T1 plugin workers.

A plugin that declares the manifest capability ``node:read`` (and ``client.scope: project``) may
ask, per invoke, for:

* ``listExecutionNodes`` — the nodes visible to the current user (public ∪ own private), for a
  "run on this node" picker. The caller must hold one of the node list read points, exactly like
  ``GET /api/v1/nodes`` (docs/PERMISSION-ACTIONS.md §4).
* ``nodeId`` — the node selected for this run. It must be visible to the current user (unknown,
  cross-tenant or invisible → ``404 node_not_found``, never revealing existence) and the user
  must hold ``node.exec``.

Only the public profile of a node is injected (id, name, status, OS, arch, scope): node
credentials never leave the base platform, and the worker never looks nodes up by itself. This
mirrors the ``_host.environment`` injection behind ``environment:read`` and is the single place
where a T1 worker learns about execution nodes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from wharttest_contracts import ServiceError
from wharttest_services.files import clean_filename
from wharttest_services.identity import RequestIdentityContext, current_request_context
from wharttest_services.item_scope import filter_visible_items, is_item_visible_to
from wharttest_services.node_gateway import NODE_NOT_FOUND_CODE, node_not_found_message

from .common import logger
from .ui_steps_node_runner import (
    NODE_STEPS_RUNNER_MJS,
    NODE_STEPS_RUNNER_NAME,
    NodePlaywrightRuntime,
    invalidate_node_playwright_runtime,
    probe_node_playwright_runtime,
)

#: Capability name follows C6.3 `<domain>:<action>`, like `outbound:http` / `environment:read`.
EXECUTION_NODE_CAPABILITY = "node:read"
NODE_LIST_READ = ("node.view", "node.create", "node.edit", "node.delete", "node.exec")
NODE_EXEC = "node.exec"
_PUBLIC_PROFILE_KEYS = ("nodeId", "name", "status", "osName", "arch", "scope")


def plugin_wants_execution_nodes(manifest: Any) -> bool:
    """True when the host may hand execution nodes to this plugin's worker.

    Both conditions come from the trusted manifest: the ``node:read`` capability and a
    project-level client scope. Platform-level plugins and plugins without the capability never
    receive node data, whatever they put in the payload.
    """
    if manifest is None:
        return False
    if EXECUTION_NODE_CAPABILITY not in (getattr(manifest, "capabilities", None) or []):
        return False
    return getattr(getattr(manifest, "client", None), "scope", None) == "project"


def public_node_profile(node: dict[str, Any]) -> dict[str, str]:
    """The allow-listed view of a node; anything not named here is dropped.

    A stored row carries no ``status`` (only a live session is online), so it reads as offline.
    """
    profile = {key: str(node.get(key) or "") for key in _PUBLIC_PROFILE_KEYS}
    profile["status"] = profile["status"] or "offline"
    return profile


def _flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


async def resolve_execution_node_context(
    rt: Any,
    *,
    manifest: Any,
    payload: dict[str, Any],
    tenant_id: str,
    user_id: str,
) -> dict[str, Any]:
    """Keys to merge into ``_host`` for one invoke; denials raise before the worker is called.

    Order per invoke: permission → visibility → hand-over. Nothing is cached: visibility and
    permissions are re-checked on every call, so a node turned private or revoked a moment ago is
    already refused (fail-closed).
    """
    if not plugin_wants_execution_nodes(manifest):
        return {}
    host: dict[str, Any] = {}
    if _flag(payload.get("listExecutionNodes")):
        if not any(rt.allowed(point) for point in NODE_LIST_READ):
            raise ServiceError(
                "permission_denied",
                f"Missing permission: any of {', '.join(NODE_LIST_READ)}",
                http_status=403,
            )
        items = await rt.node_gateway.list_nodes_async(tenant_id=tenant_id)
        host["executionNodes"] = [
            public_node_profile(item) for item in filter_visible_items(items, user_id=user_id)
        ]
    node_id = str(payload.get("nodeId") or "").strip()
    if node_id:
        if not rt.allowed(NODE_EXEC):
            raise ServiceError("permission_denied", f"Missing permission: {NODE_EXEC}", http_status=403)
        node = await rt.node_gateway.find_node_async(node_id, tenant_id=tenant_id)
        if node is None or not is_item_visible_to(node, user_id=user_id):
            raise ServiceError(NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404)
        host["executionNode"] = public_node_profile(node)
    return host


# ---------- node:exec structured command bridge (interactive scrape on a node) ----------

#: Capability name for the structured node-command bridge (C6.3 '<domain>:<action>'). Declaring
#: it is necessary but never sufficient: every bridge call re-checks 'node.exec' RBAC and node
#: visibility, exactly like the 'nodeId' hand-over above.
NODE_EXEC_CAPABILITY = "node:exec"

# The bridge carries exactly three fixed verbs. A client can never make the host run anything
# else: the argv template below is built here from allow-listed pieces, values travel as
# separate argv items (no shell, no string concatenation), and the state file path is derived
# from server-known ids only (tenant/project/node hash), never from client-controlled text.
_INSPECT_OPS = ("open", "extract", "close")
_INSPECT_SESSION_PREFIX = "uii-"
_INSPECT_STATE_DIRNAME = ".wharttest/ui-inspect"
# Per-op exec.run budgets (ms). open waits for the browser CDP port (15s) + navigation (45s);
# extract connects over CDP and evaluates; close stops the browser with grace. All fit the
# node's default maxExecTimeoutSeconds=300 clamp.
_INSPECT_TIMEOUT_MS = {"open": 90_000, "extract": 60_000, "close": 30_000}
# RPC envelope budget = exec budget + tunnel slack.
_INSPECT_RPC_TIMEOUT_PAD_SECONDS = 15.0
# Failure diagnostics excerpt kept in _host (CLI stderr/stdout), clipped so it cannot bloat
# every invoke payload; it may echo the CLI's own error text (which contains the user URL).
_INSPECT_MESSAGE_LIMIT = 600
# Defensive cap for extract elements: the CLI already limits to 200; re-clamp here so a future
# CLI change cannot push unbounded JSON into the invoke payload.
_INSPECT_ELEMENT_LIMIT = 200


def plugin_wants_node_exec(manifest: Any) -> bool:
    """True when the host may run structured node commands for this plugin's worker."""
    if manifest is None:
        return False
    if NODE_EXEC_CAPABILITY not in (getattr(manifest, "capabilities", None) or []):
        return False
    return getattr(getattr(manifest, "client", None), "scope", None) == "project"


def inspect_session_id(tenant_id: str, project_id: str, node_id: str) -> str:
    """Deterministic session id: one inspect session per (tenant, project, node).

    The state file path follows from this id, so a re-open always targets the same file: while
    the previous browser is still alive the node CLI refuses the open (its own guard), which
    makes orphaned browsers recoverable by closing the very same session - no host-side session
    registry, nothing to leak across worker or server restarts.
    """
    digest = hashlib.sha256(f"{tenant_id}|{project_id}|{node_id}".encode()).hexdigest()
    return f"{_INSPECT_SESSION_PREFIX}{digest[:12]}"


def _validate_inspect_url(raw: Any) -> str:
    """http/https absolute URL for the node browser; anything else is rejected fail-closed."""
    url = str(raw or "").strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ServiceError(
            "invalid_input",
            "节点抓取需要 http/https 绝对地址。",
            http_status=400,
        )
    return url


def _join_node_path(cwd: str, *parts: str) -> str:
    """Join under the node's authorized workdir, keeping the node's own separator style.

    The backslash is built via chr(92) so this file stays free of escaping tricks; Windows
    accepts forward slashes too, but matching the cwd separator keeps CLI logs readable.
    """
    backslash = chr(92)
    sep = backslash if backslash in cwd else "/"
    return sep.join((cwd.rstrip(backslash + "/"), *parts))


def _excerpt(raw: bytes, limit: int = _INSPECT_MESSAGE_LIMIT) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    return text[:limit]


def _node_inspect_argv(op: str, url: str, state_path: str) -> list[str]:
    """The fixed argv template per op; values are separate items (never one shell string)."""
    if op == "open":
        return ["whart-ui", "inspect", "open", "--url", url, "--state", state_path]
    if op == "extract":
        return ["whart-ui", "inspect", "extract", "--state", state_path]
    return ["whart-ui", "inspect", "close", "--state", state_path]


async def resolve_node_inspect_command(
    rt: Any,
    *,
    manifest: Any,
    payload: dict[str, Any],
    tenant_id: str,
    user_id: str,
    project_id: str,
) -> dict[str, Any] | None:
    """Run one structured 'nodeInspect' op on the selected node and return the bridge result.

    Request shape (client-controlled but strictly validated): 'payload["nodeInspect"]' is
    {"op": "open"|"extract"|"close", "url": ..., "sessionId": ...} - 'url' only for open,
    'sessionId' must echo the deterministic id for extract/close (cross-project or forged ids
    fail closed). Everything authoritative (permission, visibility, node liveness, argv, state
    path) is decided here on the server side.

    Returns None when the payload does not ask for a node op; otherwise the '_host.nodeExec'
    dict {op, ok, sessionId, statePath, exitCode, timedOut, message, result} where 'result'
    carries the parsed extract JSON (element list) when present.
    """
    raw = payload.get("nodeInspect")
    if not isinstance(raw, dict):
        # run 触发器（t-1014）：编排触发方在 payload["nodeRun"] 里带 runId；本桥不介入时落这里。
        return await resolve_node_run_command(
            rt,
            manifest=manifest,
            payload=payload,
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=project_id,
        )
    if not plugin_wants_node_exec(manifest):
        raise ServiceError(
            "capability_denied",
            f"Missing capability: {NODE_EXEC_CAPABILITY}",
            http_status=403,
        )
    op = str(raw.get("op") or "").strip().lower()
    if op not in _INSPECT_OPS:
        raise ServiceError(
            "invalid_input",
            f"不支持的节点抓取操作：{op or '（空）'}（可选：{', '.join(_INSPECT_OPS)}）。",
            http_status=400,
        )
    if not rt.allowed(NODE_EXEC):
        raise ServiceError("permission_denied", f"Missing permission: {NODE_EXEC}", http_status=403)
    node_id = str(payload.get("nodeId") or "").strip()
    if not node_id:
        raise ServiceError("invalid_input", "节点抓取需要选择执行节点（nodeId）。", http_status=400)
    node = await rt.node_gateway.find_node_async(node_id, tenant_id=tenant_id)
    if node is None or not is_item_visible_to(node, user_id=user_id):
        raise ServiceError(NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404)

    session_id = inspect_session_id(tenant_id, project_id, node_id)
    if op in ("extract", "close") and str(raw.get("sessionId") or "").strip() != session_id:
        # 会话归属校验：extract/close 只认本租户 + 本项目 + 本节点派生的确定性 id。
        raise ServiceError(
            "invalid_input",
            "节点抓取会话不匹配：请重新打开浏览器后再试。",
            http_status=400,
        )
    url = _validate_inspect_url(raw.get("url")) if op == "open" else ""

    cwd_res = await rt.node_gateway.call_node(
        node_id, "fs.getcwd", {}, tenant_id=tenant_id, timeout=15.0
    )
    cwd = str(cwd_res.get("cwd") or "").strip()
    if not cwd:
        raise ServiceError(
            "node_exec_failed",
            "无法定位节点授权工作目录（fs.getcwd 无返回），请检查节点本地策略。",
        )
    state_path = _join_node_path(cwd, _INSPECT_STATE_DIRNAME, f"{session_id}.json")

    timeout_ms = _INSPECT_TIMEOUT_MS[op]
    exec_res = await rt.node_gateway.call_node(
        node_id,
        "exec.run",
        {
            "execId": f"uiinspect-{op}-{session_id}",
            "command": _node_inspect_argv(op, url, state_path),
            "cwd": cwd,
            "timeoutMs": timeout_ms,
        },
        tenant_id=tenant_id,
        timeout=timeout_ms / 1000.0 + _INSPECT_RPC_TIMEOUT_PAD_SECONDS,
    )
    exit_code = int(exec_res.get("exitCode", -1))
    timed_out = bool(exec_res.get("timedOut"))
    stdout_raw = base64.b64decode(exec_res.get("stdoutB64") or "")
    stderr_raw = base64.b64decode(exec_res.get("stderrB64") or "")
    result: dict[str, Any] | None = None
    ok = exit_code == 0 and not timed_out
    message = "" if ok else _excerpt(stderr_raw) or _excerpt(stdout_raw) or (
        "节点命令超时，已终止。" if timed_out else f"节点命令失败（exit {exit_code}）。"
    )
    if op == "extract" and ok:
        try:
            parsed = json.loads(stdout_raw.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            ok = False
            message = "节点返回的元素数据无法解析，请重试一次抓取。"
        else:
            if not isinstance(parsed, dict) or not isinstance(parsed.get("elements"), list):
                ok = False
                message = "节点返回的元素数据缺少 elements 列表。"
            else:
                result = {
                    "url": str(parsed.get("url") or ""),
                    "title": str(parsed.get("title") or ""),
                    "capturedAt": str(parsed.get("capturedAt") or ""),
                    "elements": [e for e in parsed["elements"] if isinstance(e, dict)][
                        :_INSPECT_ELEMENT_LIMIT
                    ],
                }
    return {
        "op": op,
        "ok": ok,
        "sessionId": session_id,
        "statePath": state_path,
        "exitCode": exit_code,
        "timedOut": timed_out,
        "message": message,
        "result": result,
    }

# ---------- node:exec structured run bridge (whart-ui case execution on a node, t-1014) ----------

# One UI case run on the node follows the same fail-closed pattern as the inspect bridge above:
# every call re-checks the manifest 'node:exec' capability, 'node.exec' RBAC and node visibility,
# every path is derived from the node's authorized workdir (fs.getcwd) with server-known ids
# only, and the argv is a fixed template (values travel as separate argv items, never one shell
# string, no arbitrary command passthrough). The composed goal carries plaintext credentials, so
# it goes through a 0600 file when the node CLI advertises --goal-file (WHTEST-1407) and the
# argv then only carries the file path; oplog/audit never see the goal text (the node gateway
# audit logs a 3-token command summary and fs.write paths only).
#
# 依赖说明：节点侧 fs.write 的 mode 参数由本切片的 fsops 改动提供（tunnel.go 分派接通后生效）；
# 旧节点二进制会忽略 mode 并按 0644 落盘，节点升级后自动收紧——桥侧始终发送 mode=0600。

RUN_STATE_DIRNAME = ".wharttest/ui-node-runs"
# exec.run budgets (ms): health mirrors the base HEALTH_TIMEOUT_SECONDS (60s); the CLI capability
# probe mirrors the base CAPABILITY_PROBE_TIMEOUT_SECONDS (20s).
RUN_HEALTH_TIMEOUT_MS = 60_000
RUN_PROBE_TIMEOUT_MS = 20_000
# Per-case ceiling: WHARTTEST_UI_WHART_UI_CASE_TIMEOUT (seconds, base 口径) or 10 minutes,
# clamped to [30s, 3600s]; a per-case timeoutMs (ms) overrides the default with the same clamp.
RUN_CASE_TIMEOUT_ENV = "WHARTTEST_UI_WHART_UI_CASE_TIMEOUT"
RUN_CASE_TIMEOUT_DEFAULT_MS = 600_000
RUN_CASE_TIMEOUT_FLOOR_MS = 30_000
RUN_CASE_TIMEOUT_CEILING_MS = 3_600_000
# RPC envelope budget = exec budget + tunnel slack (same pad as the inspect bridge).
RUN_RPC_TIMEOUT_PAD_SECONDS = 15.0
# Failure diagnostics excerpt (CLI stderr/stdout) clipped like the inspect bridge; it may echo
# the CLI's own text but is never the goal itself.
RUN_MESSAGE_LIMIT = 600
# Screenshot collection: fixed every-step mode. WHTEST-2238: every step must leave its shot, so the
# cap is only a guard against a runaway producer — it sits at the platform's largest step budget
# (200 model steps for a goal run; step cases are capped at 100 steps by the plugin store).
RUN_SCREENSHOT_MODE = "every-step"
RUN_MAX_SCREENSHOTS = 200
RUN_SCREENSHOT_SUFFIXES = (".png", ".jpg", ".jpeg")
RUN_SCREENSHOT_STEM_MAX = 60
# The --out record rides the host→worker T1 channel (single frame < 900 KB): clamp its JSON
# size by trimming trace entries before it ever leaves the host.
RUN_OUT_RECORD_MAX_JSON_CHARS = 400_000
RUN_OUT_RECORD_MIN_TRACE_ENTRIES = 10

# Same one-shot --help capability probe as the base engine (t-968 / WHTEST-1407): a feature is
# only added to the argv when the installed CLI advertises its marker; old CLIs degrade exactly
# like the base (goal via argv, no screenshots, no allow-host) with a readable warning.
RUN_CAPABILITY_GOAL_FILE = "goal-file"
RUN_CAPABILITY_MAX_GOAL_CHARS = "max-goal-chars"
RUN_CAPABILITY_SCREENSHOTS = "screenshots"
RUN_CAPABILITY_ALLOW_HOST = "allow-host"
# Steps engine (t-1014 切片E)：`whart-ui steps --steps-file` 广告即支持确定性步骤下发；
# 探测不到该特征的节点上，steps 用例整条落 error（可读文案），同轮其余用例继续。
RUN_CAPABILITY_STEPS = "steps"
_RUN_CAPABILITY_HELP_MARKERS = {
    RUN_CAPABILITY_GOAL_FILE: "--goal-file",
    RUN_CAPABILITY_MAX_GOAL_CHARS: "--max-goal-chars",
    RUN_CAPABILITY_SCREENSHOTS: "--screenshot-dir",
    RUN_CAPABILITY_ALLOW_HOST: "--allow-host",
    RUN_CAPABILITY_STEPS: "--steps-file",
}
# 探测不到 steps 能力时整条用例落 error 的固定可读文案（fail-closed，不做 argv 降级）。
RUN_STEPS_UNSUPPORTED_MESSAGE = "节点 CLI 版本过旧，不支持步骤模式。"

# Run ids come from the worker (runs/start); the bridge only builds filesystem names from them,
# so anything outside this shape is rejected before it can steer a node path.
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_RUN_NAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
# --allow-host values: hostnames/IP literals only (no scheme, no slash, no port tricks); CIDR
# entries cannot be expressed and are dropped by the same filter.
_RUN_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_RUN_MAX_ALLOW_HOSTS = 32

# Successful probe results are cached per (tenant, node) with a TTL（J1dwnddM2uDSTswy 同根因：
# 进程级永久缓存会在节点 CLI 被降级/卸载后仍按旧能力面拼 argv）；failed probes are never
# cached so a newly installed/upgraded CLI is picked up on the next run without a restart.
RUN_PROBE_CACHE_TTL_SECONDS = 300.0
_RUN_PROBE_CACHE: dict[tuple[str, str], tuple[frozenset[str], float]] = {}

# Detached orchestration tasks started by resolve_node_run_command: kept referenced so the
# event loop cannot garbage-collect a running round, discarded as soon as it finishes.
_RUN_ORCHESTRATION_TASKS: set[asyncio.Task] = set()
# 防双启动（t-1017 验收收口）：每个 (tenantId, projectId, runId) 只允许一条在途编排循环。
# 重复触发幂等返回（{"started": false, "alreadyRunning": true}），绝不并行第二条循环；轮次
# 结束（finished/cancelled/halted/failed）注册表随即释放，是否允许对已收尾的 run 重新触发
# 由 worker 侧 node-next 状态机裁决（宿主不重放历史轮次）。
_RUN_ORCHESTRATION_KEYS: dict[tuple[str, str, str], asyncio.Task] = {}


def _node_rpc_token(tenant_id: str, node_id: str) -> str:
    """Stable short token for exec.run ids: derived from server-known ids only."""
    digest = hashlib.sha256(f"{tenant_id}|{node_id}".encode()).hexdigest()
    return digest[:12]


def node_run_dir_name(run_id: str) -> str:
    """Sanitized per-run directory name under the node's authorized workdir."""
    safe = _RUN_NAME_UNSAFE_RE.sub("_", str(run_id or "").strip())[:64].strip("._")
    if not safe:
        safe = hashlib.sha256(str(run_id or "").encode()).hexdigest()[:16]
    return f"run-{safe}"


def node_case_file_stem(case_id: str) -> str:
    """Sanitized per-case file stem; case ids come from the worker but never steer raw paths."""
    safe = _RUN_NAME_UNSAFE_RE.sub("_", str(case_id or "").strip())[:64].strip("._")
    if not safe:
        safe = hashlib.sha256(str(case_id or "").encode()).hexdigest()[:16]
    return f"case-{safe}"


def node_case_timeout_ms(raw: Any = None) -> int:
    """Per-case exec ceiling in ms (WHARTTEST_UI_WHART_UI_CASE_TIMEOUT 同口径).

    Default: the env value in seconds (float, clamped to [30s, 3600s]) or 10 minutes. A valid
    per-case ``timeoutMs`` (ms) overrides the default and is clamped to the same range.
    """
    if raw is not None and not isinstance(raw, bool):
        try:
            value_ms = float(raw)
        except (TypeError, ValueError):
            value_ms = 0.0
        if value_ms > 0:
            clamped = max(RUN_CASE_TIMEOUT_FLOOR_MS, min(RUN_CASE_TIMEOUT_CEILING_MS, value_ms))
            return int(clamped)
    seconds = RUN_CASE_TIMEOUT_DEFAULT_MS / 1000.0
    raw_env = str(os.environ.get(RUN_CASE_TIMEOUT_ENV) or "").strip()
    if raw_env:
        try:
            seconds = float(raw_env)
        except ValueError:
            seconds = RUN_CASE_TIMEOUT_DEFAULT_MS / 1000.0
    seconds = max(RUN_CASE_TIMEOUT_FLOOR_MS / 1000.0, min(RUN_CASE_TIMEOUT_CEILING_MS / 1000.0, seconds))
    return int(seconds * 1000)


async def ensure_node_run_access(
    rt: Any,
    *,
    manifest: Any,
    node_id: str,
    tenant_id: str,
    user_id: str,
) -> dict[str, Any]:
    """Capability → 'node.exec' RBAC → node visibility, re-checked on every call (fail-closed).

    Returns the node's public profile on success; unknown / cross-tenant / invisible nodes raise
    the same 404 as every other node RPC (existence never revealed).
    """
    if not plugin_wants_node_exec(manifest):
        raise ServiceError(
            "capability_denied",
            f"Missing capability: {NODE_EXEC_CAPABILITY}",
            http_status=403,
        )
    if not rt.allowed(NODE_EXEC):
        raise ServiceError("permission_denied", f"Missing permission: {NODE_EXEC}", http_status=403)
    node = await rt.node_gateway.find_node_async(node_id, tenant_id=tenant_id)
    if node is None or not is_item_visible_to(node, user_id=user_id):
        raise ServiceError(NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404)
    return node


def identity_snapshot(ctx: RequestIdentityContext | None) -> dict[str, str]:
    """Serialize the request identity for the execution queue handoff (WHTEST-2404).

    只保留链式编排重建身份需要的最小字段集，随 runs/queue-activate 请求与 finalize next
    响应在宿主↔worker 的 T1 通道内转交（同一信任边界，不落库、不进面向用户的响应）；
    有意不含 session_id 与 api_key_scopes——排队执行的链式接力不继承会话身份。
    """
    if ctx is None:
        return {}
    return {
        "userId": str(ctx.user_id or ""),
        "tenantId": str(ctx.tenant_id or ""),
        "role": str(ctx.role or ""),
        "displayName": str(ctx.display_name or ""),
        "email": str(ctx.email or ""),
        "orgId": str(ctx.org_id or ""),
    }


def identity_from_snapshot(
    snapshot: dict[str, Any] | None,
    *,
    fallback: RequestIdentityContext | None = None,
) -> RequestIdentityContext | None:
    """Rebuild a RequestIdentityContext from a queue snapshot; fall back when unusable."""
    if not isinstance(snapshot, dict) or not str(snapshot.get("userId") or "").strip():
        return fallback
    return RequestIdentityContext(
        user_id=str(snapshot.get("userId") or ""),
        tenant_id=str(snapshot.get("tenantId") or "") or (fallback.tenant_id if fallback else ""),
        role=str(snapshot.get("role") or ""),
        display_name=str(snapshot.get("displayName") or ""),
        email=str(snapshot.get("email") or ""),
        org_id=str(snapshot.get("orgId") or ""),
    )


def register_chained_run_orchestration(tenant_id: str, project_id: str, run_id: str) -> None:
    """Register the enclosing task under a chained runId (WHTEST-2404).

    链式接力在同一后台任务里运行下一个排队 run：把外层任务登记进防双启动注册表，接力期间
    对该 runId 的重复触发走 alreadyRunning 幂等回执，绝不并行第二条循环。登记随任务结束
    统一清理（与触发路径共用同一 done 回调）。
    """
    task = asyncio.current_task()
    if task is None:
        return
    key = (tenant_id, project_id, run_id)
    existing = _RUN_ORCHESTRATION_KEYS.get(key)
    if existing is not None and not existing.done():
        return
    _RUN_ORCHESTRATION_TASKS.add(task)
    _RUN_ORCHESTRATION_KEYS[key] = task
    task.add_done_callback(_forget_run_orchestration_task)


async def _node_cwd(rt: Any, node_id: str, tenant_id: str) -> str:
    """The node's authorized workdir; every bridge path is derived from it (never client text)."""
    cwd_res = await rt.node_gateway.call_node(
        node_id, "fs.getcwd", {}, tenant_id=tenant_id, timeout=15.0
    )
    cwd = str(cwd_res.get("cwd") or "").strip()
    if not cwd:
        raise ServiceError(
            "node_exec_failed",
            "无法定位节点授权工作目录（fs.getcwd 无返回），请检查节点本地策略。",
        )
    return cwd


async def probe_node_cli_capabilities(rt: Any, *, node_id: str, tenant_id: str) -> frozenset[str]:
    """One 'whart-ui --help' probe on the node, parsed by feature markers (base 口径).

    Caller must have passed :func:`ensure_node_run_access` first — the probe itself performs no
    RBAC check. exit 0 is required before markers are parsed; a failed probe returns an empty
    frozenset (full old-CLI downgrade) and is not cached.
    """
    key = (str(tenant_id or ""), str(node_id or ""))
    cached = _RUN_PROBE_CACHE.get(key)
    if cached is not None:
        if time.monotonic() - cached[1] < RUN_PROBE_CACHE_TTL_SECONDS:
            return cached[0]
        _RUN_PROBE_CACHE.pop(key, None)
    cwd = await _node_cwd(rt, node_id, tenant_id)
    token = _node_rpc_token(tenant_id, node_id)
    exec_res = await rt.node_gateway.call_node(
        node_id,
        "exec.run",
        {
            "execId": f"uirun-probe-{token}",
            "command": ["whart-ui", "--help"],
            "cwd": cwd,
            "timeoutMs": RUN_PROBE_TIMEOUT_MS,
        },
        tenant_id=tenant_id,
        timeout=RUN_PROBE_TIMEOUT_MS / 1000.0 + RUN_RPC_TIMEOUT_PAD_SECONDS,
    )
    if int(exec_res.get("exitCode", -1)) != 0 or bool(exec_res.get("timedOut")):
        return frozenset()
    help_text = base64.b64decode(exec_res.get("stdoutB64") or "").decode("utf-8", errors="replace")
    caps = frozenset(
        name for name, marker in _RUN_CAPABILITY_HELP_MARKERS.items() if marker in help_text
    )
    if caps:
        _RUN_PROBE_CACHE[key] = (caps, time.monotonic())
    return caps


async def node_health_probe(rt: Any, *, node_id: str, tenant_id: str) -> tuple[bool, str]:
    """exec.run 'whart-ui health' on the node: exit 0 means the model endpoint is usable.

    Returns (ok, readable hint); a raised ServiceError (node offline / policy denial / RPC
    timeout) is propagated so the orchestration fail-fasts with the gateway's own reason.
    """
    cwd = await _node_cwd(rt, node_id, tenant_id)
    token = _node_rpc_token(tenant_id, node_id)
    exec_res = await rt.node_gateway.call_node(
        node_id,
        "exec.run",
        {
            "execId": f"uirun-health-{token}",
            "command": ["whart-ui", "health"],
            "cwd": cwd,
            "timeoutMs": RUN_HEALTH_TIMEOUT_MS,
        },
        tenant_id=tenant_id,
        timeout=RUN_HEALTH_TIMEOUT_MS / 1000.0 + RUN_RPC_TIMEOUT_PAD_SECONDS,
    )
    exit_code = int(exec_res.get("exitCode", -1))
    timed_out = bool(exec_res.get("timedOut"))
    if exit_code == 0 and not timed_out:
        return True, ""
    detail = _excerpt(base64.b64decode(exec_res.get("stderrB64") or "")) or _excerpt(
        base64.b64decode(exec_res.get("stdoutB64") or "")
    )
    if timed_out:
        detail = detail or f"健康检查超时（>{RUN_HEALTH_TIMEOUT_MS // 1000}s），已终止。"
    hint = (
        "执行节点上的 whart-ui 模型端点不可用：请在该节点运行 whart-ui setup 初始化本地模型"
        "（或执行 whart-ui health 手动核查）后重试。"
    )
    if detail:
        hint = f"{hint}（{detail}）"
    return False, hint


def _run_allow_hosts(allow_hosts: Sequence[str]) -> tuple[str, ...]:
    """Normalize the host-side allowlist into CLI-safe --allow-host values (order kept)."""
    hosts: list[str] = []
    for raw in allow_hosts or ():
        token = str(raw or "").strip().lower().rstrip(".")
        if token and len(token) <= 253 and _RUN_HOST_RE.fullmatch(token):
            hosts.append(token)
    return tuple(dict.fromkeys(hosts[:_RUN_MAX_ALLOW_HOSTS]))


def _run_capability_warnings(caps: frozenset[str], allow_hosts: Sequence[str]) -> list[str]:
    """Readable one-liners for the degraded argv surface (base 同口径, WHTEST-1407)."""
    warnings: list[str] = []
    if RUN_CAPABILITY_GOAL_FILE not in caps:
        warnings.append(
            "节点 whart-ui 未声明 --goal-file（旧版 CLI）：目标文本经 argv 明文传递"
            "（与基座旧 CLI 降级口径一致），升级节点 CLI 后自动恢复 0600 文件通道。"
        )
    if RUN_CAPABILITY_SCREENSHOTS not in caps:
        warnings.append("节点 whart-ui 未声明 --screenshot-dir（旧版 CLI）：本用例不采集截图。")
    if allow_hosts and RUN_CAPABILITY_ALLOW_HOST not in caps:
        warnings.append(
            "节点 whart-ui 未声明 --allow-host（旧版 CLI）：出站主机白名单未随命令下发"
            "（环境地址仍由提交侧出站预检 fail-closed 把关）。"
        )
    return warnings


def _run_steps_capability_warnings(caps: frozenset[str], allow_hosts: Sequence[str]) -> list[str]:
    """Steps-mode degrade warnings: no --goal-file channel exists (steps always use a 0600 file)."""
    warnings: list[str] = []
    if RUN_CAPABILITY_SCREENSHOTS not in caps:
        warnings.append("节点 whart-ui 未声明 --screenshot-dir（旧版 CLI）：本用例不采集截图。")
    if allow_hosts and RUN_CAPABILITY_ALLOW_HOST not in caps:
        warnings.append(
            "节点 whart-ui 未声明 --allow-host（旧版 CLI）：出站主机白名单未随命令下发"
            "（环境地址仍由提交侧出站预检 fail-closed 把关）。"
        )
    return warnings


def node_run_case_argv(
    *,
    url: str,
    goal: str,
    goal_path: str,
    headed: bool,
    caps: frozenset[str],
    allow_hosts: Sequence[str],
    shots_dir: str,
    out_path: str,
    max_steps: int | None = None,
) -> list[str]:
    """The fixed argv template for one case; values are separate items (never one shell string).

    The goal channel follows the CLI capability probe exactly like the base: ``--goal-file`` when
    advertised (goal_path must be non-empty then), otherwise the legacy ``--goal`` argv fallback.
    ``max_steps`` rides through for goal runs (runs/start-goal, t-1014 切片E 节点化)：与基座
    引擎同口径按原值传递（CLI 侧自带上限钳制），不传则不带该旗标。
    """
    argv = ["whart-ui", "run", "--url", url]
    if RUN_CAPABILITY_GOAL_FILE in caps and goal_path:
        argv += ["--goal-file", goal_path]
    else:
        argv += ["--goal", goal]
    if headed:
        argv += ["--headed"]
    if RUN_CAPABILITY_MAX_GOAL_CHARS in caps:
        argv += ["--max-goal-chars", "0"]
    if isinstance(max_steps, (int, float)) and not isinstance(max_steps, bool) and max_steps > 0:
        argv += ["--max-steps", str(int(max_steps))]
    if RUN_CAPABILITY_SCREENSHOTS in caps and shots_dir:
        argv += ["--screenshot-dir", shots_dir, "--screenshot-mode", RUN_SCREENSHOT_MODE]
    if RUN_CAPABILITY_ALLOW_HOST in caps:
        for host in _run_allow_hosts(allow_hosts):
            argv += ["--allow-host", host]
    argv += ["--out", out_path]
    return argv


def node_run_steps_argv(
    *,
    url: str,
    steps_path: str,
    headed: bool,
    caps: frozenset[str],
    allow_hosts: Sequence[str],
    shots_dir: str,
    out_path: str,
) -> list[str]:
    """The fixed argv template for one steps case (t-1014 切片E, contract pinned with slice D).

    ``whart-ui steps --steps-file <0600> --url <baseUrl> --out <file> [--headed]
    [--allow-host …] [--screenshot-dir … --screenshot-mode …]``；步骤文件里已含 baseUrl、
    variables 与 secrets，argv 只携带文件路径与运行参数（明文永不进 argv）。
    """
    argv = ["whart-ui", "steps", "--steps-file", steps_path, "--url", url]
    if headed:
        argv += ["--headed"]
    if RUN_CAPABILITY_SCREENSHOTS in caps and shots_dir:
        argv += ["--screenshot-dir", shots_dir, "--screenshot-mode", RUN_SCREENSHOT_MODE]
    if RUN_CAPABILITY_ALLOW_HOST in caps:
        for host in _run_allow_hosts(allow_hosts):
            argv += ["--allow-host", host]
    argv += ["--out", out_path]
    return argv


def _run_shot_display_name(upstream_name: str, index: int) -> str:
    """Neutral artifact display name (base 口径): order prefix + sanitized upstream stem.

    Upstream file names may carry task/goal derived text; the stored name keeps only
    [A-Za-z0-9._-] and is clipped so goal plaintext never rides the artifact channel.
    """
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.splitext(upstream_name)[0]).strip("._")
    suffix = os.path.splitext(upstream_name)[1].lower()
    if suffix not in RUN_SCREENSHOT_SUFFIXES:
        suffix = ".png"
    return f"whart-ui-{index:02d}-{stem[:RUN_SCREENSHOT_STEM_MAX] or 'shot'}{suffix}"


def _run_shot_mime(suffix: str) -> str:
    return "image/png" if suffix == ".png" else "image/jpeg"


def _parse_node_out_record(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    """Best-effort parse of the CLI --out JSON (``{results: [...]}``, one task per run).

    Mirrors the base _load_out_record: any missing/broken file degrades to a one-line warning
    and pass/fail always stays with the exit code.
    """
    if not raw.strip():
        return None, "--out 结果文件未生成（CLI 未写入），跳过步骤轨迹。"
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None, "--out 结果文件解析失败，已忽略。"
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        return None, "--out results 为空或结构不符，已忽略。"
    return results[0], ""


def _clamp_out_record(record: dict[str, Any]) -> dict[str, Any] | None:
    """Keep the --out record inside the T1 frame budget by trimming trace entries.

    'trace'（或防御性接受的 'steps' 列表）从尾部往回删；删到下限还装不下就整体放弃
    （--out 只是可观测性补充，成败判定永远跟退出码走）。
    """
    try:
        encoded = json.dumps(record, ensure_ascii=False)
    except (TypeError, ValueError):
        return None
    if len(encoded) <= RUN_OUT_RECORD_MAX_JSON_CHARS:
        return record
    for key in ("trace", "steps"):
        entries = record.get(key)
        if not isinstance(entries, list):
            continue
        count = len(entries)
        while count > RUN_OUT_RECORD_MIN_TRACE_ENTRIES:
            count = max(RUN_OUT_RECORD_MIN_TRACE_ENTRIES, count // 2)
            trimmed = {**record, key: entries[:count]}
            try:
                encoded = json.dumps(trimmed, ensure_ascii=False)
            except (TypeError, ValueError):
                return None
            if len(encoded) <= RUN_OUT_RECORD_MAX_JSON_CHARS:
                return trimmed
    return None


async def _read_node_out_record(
    rt: Any, node_id: str, tenant_id: str, out_path: str
) -> tuple[dict[str, Any] | None, str]:
    """Read + parse the case's --out file on the node; any failure degrades to a warning."""
    try:
        read_res = await rt.node_gateway.call_node(
            node_id, "fs.read", {"path": out_path}, tenant_id=tenant_id, timeout=30.0
        )
        raw = base64.b64decode(read_res.get("contentB64") or "")
    except ServiceError as exc:
        # --out 缺失最常见于 CLI 早退（未写入）；读取失败不改变用例成败，只留一行可读告警。
        return None, f"--out 结果文件不可读（{exc.message}），跳过步骤轨迹。"
    record, warning = _parse_node_out_record(raw)
    if record is not None:
        record = _clamp_out_record(record)
        if record is None:
            return None, "--out 结果体积超出传输预算且无法裁剪，已跳过步骤轨迹。"
    return record, warning


async def _collect_node_screenshots(
    rt: Any, node_id: str, tenant_id: str, shots_dir: str
) -> tuple[list[dict[str, str]], list[str]]:
    """List + read the case's screenshot dir; returns (shots, warnings).

    与基座同口径：超时 / 失败落盘的截图同样收（卡住的现场最有价值）；单张读取失败静默跳过，
    截图采集永远不影响成败判定。
    """
    try:
        list_res = await rt.node_gateway.call_node(
            node_id, "fs.list", {"path": shots_dir}, tenant_id=tenant_id, timeout=30.0
        )
        entries = list_res.get("entries") if isinstance(list_res, dict) else None
    except ServiceError:
        return [], ["节点截图目录不可读，跳过截图采集。"]
    if not isinstance(entries, list):
        return [], []
    names = sorted(
        str(entry.get("name") or "")
        for entry in entries
        if isinstance(entry, dict)
        and not entry.get("isDir")
        and os.path.splitext(str(entry.get("name") or ""))[1].lower() in RUN_SCREENSHOT_SUFFIXES
    )
    shots: list[dict[str, str]] = []
    for index, name in enumerate(names[:RUN_MAX_SCREENSHOTS], start=1):
        try:
            read_res = await rt.node_gateway.call_node(
                node_id,
                "fs.read",
                {"path": _join_node_path(shots_dir, name)},
                tenant_id=tenant_id,
                timeout=30.0,
            )
            content_b64 = str(read_res.get("contentB64") or "")
        except ServiceError:
            continue
        if not content_b64:
            continue
        shots.append(
            {
                "name": _run_shot_display_name(name, index),
                "mime": _run_shot_mime(os.path.splitext(name)[1].lower()),
                "contentB64": content_b64,
                # 节点侧原始文件名（t-1014 切片E）：steps --out 的每步 screenshot 按文件名
                # 引用截图，worker 侧凭 srcName 基名把步骤映射回回流入库的 artifactId。
                "srcName": name,
            }
        )
    return shots, []


async def _cleanup_node_path(rt: Any, node_id: str, tenant_id: str, path: str) -> str:
    """Best-effort fs.delete; returns '' on success or the readable failure reason."""
    try:
        await rt.node_gateway.call_node(
            node_id, "fs.delete", {"path": path}, tenant_id=tenant_id, timeout=30.0
        )
    except ServiceError as exc:
        return exc.message
    return ""


async def remove_node_run_dir(
    rt: Any,
    *,
    manifest: Any,
    node_id: str,
    tenant_id: str,
    user_id: str,
    run_id: str,
) -> str:
    """Remove the run's temp dir on the node (access re-checked; returns '' or the reason)."""
    await ensure_node_run_access(
        rt, manifest=manifest, node_id=node_id, tenant_id=tenant_id, user_id=user_id
    )
    cwd = await _node_cwd(rt, node_id, tenant_id)
    run_dir = _join_node_path(cwd, RUN_STATE_DIRNAME, node_run_dir_name(run_id))
    return await _cleanup_node_path(rt, node_id, tenant_id, run_dir)


_UPLOAD_FILE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


def _has_upload_steps(steps_spec: dict[str, Any]) -> bool:
    steps = steps_spec.get("steps") if isinstance(steps_spec, dict) else None
    return isinstance(steps, list) and any(
        isinstance(step, dict) and str(step.get("action") or "").strip() == "upload"
        for step in steps
    )


async def _materialize_node_upload_files(
    rt: Any,
    *,
    node_id: str,
    tenant_id: str,
    project_id: str,
    user_id: str,
    steps_spec: dict[str, Any],
    case_dir: str,
) -> dict[str, dict[str, str]]:
    """Copy base-file-store upload attachments referenced by steps into the node case dir.

    Each file lands under ``case_dir/files/<fileId>/<original filename>`` with mode 0600;
    the runner receives the node-local paths in its config (never a host filesystem path).
    """
    raw_steps = steps_spec.get("steps") if isinstance(steps_spec, dict) else None
    if not isinstance(raw_steps, list):
        return {}
    mapping: dict[str, dict[str, str]] = {}
    for step in raw_steps:
        if not isinstance(step, dict) or str(step.get("action") or "").strip() != "upload":
            continue
        file_id = str(step.get("fileId") or "").strip()
        if not _UPLOAD_FILE_ID_RE.match(file_id):
            raise ServiceError("invalid_input", "上传步骤缺少有效的已上传文件。", http_status=400)
        if file_id in mapping:
            continue
        if not project_id:
            raise ServiceError("project_required", "缺少项目上下文，无法读取上传文件。", http_status=400)
        meta = rt.core.files.get_meta(file_id, tenant_id=tenant_id)
        if meta is None or str(meta.get("projectId") or "") != project_id:
            raise ServiceError(
                "file_not_found", "上传步骤引用的文件不存在或已被删除。", http_status=404
            )
        loaded = await asyncio.to_thread(rt.core.files.read_file, file_id, tenant_id=tenant_id)
        if loaded is None:
            raise ServiceError(
                "file_not_found", "上传步骤引用的文件不存在或已被删除。", http_status=404
            )
        _meta, raw = loaded
        filename = clean_filename(meta.get("filename"))
        node_path = _join_node_path(case_dir, "files", file_id, filename)
        try:
            await rt.node_gateway.call_node(
                node_id,
                "fs.write",
                {
                    "path": node_path,
                    "contentB64": base64.b64encode(raw).decode("ascii"),
                    "mode": "0600",
                },
                tenant_id=tenant_id,
                timeout=30.0,
            )
        except ServiceError as exc:
            raise ServiceError(
                "node_write_failed", f"节点写入上传文件失败：{exc.message}", http_status=502
            ) from exc
        mapping[file_id] = {"path": node_path, "filename": filename}
    return mapping


async def _run_steps_with_managed_playwright(
    rt: Any,
    *,
    node_id: str,
    tenant_id: str,
    project_id: str = "",
    user_id: str = "",
    case_id: str,
    url: str,
    steps_spec: dict[str, Any],
    headed: bool,
    timeout_ms: int,
    safe_hosts: tuple[str, ...],
    cwd: str,
    case_dir: str,
    out_path: str,
    shots_dir: str,
    pw_runtime: NodePlaywrightRuntime,
) -> dict[str, Any]:
    """Execute one steps case via the platform-managed Node.js Playwright runner.

    Writes ``steps.json``, ``runner.mjs`` and ``config.json`` with ``mode=0600`` under
    ``case_dir`` (zero credentials in argv), runs ``[node_exe, runner.mjs, config.json]``,
    reads ``--out`` JSON + per-step screenshots, and deletes ``case_dir`` in ``finally``.
    """
    steps_path = _join_node_path(case_dir, "steps.json")
    runner_path = _join_node_path(case_dir, "runner.mjs")
    config_path = _join_node_path(case_dir, "config.json")
    warnings: list[str] = []
    t0 = time.monotonic()
    try:
        steps_b64 = base64.b64encode(
            json.dumps(steps_spec, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")
        runner_b64 = base64.b64encode(NODE_STEPS_RUNNER_MJS.encode("utf-8")).decode("ascii")
        upload_files = await _materialize_node_upload_files(
            rt,
            node_id=node_id,
            tenant_id=tenant_id,
            project_id=project_id,
            user_id=user_id,
            steps_spec=steps_spec,
            case_dir=case_dir,
        )
        config_obj = {
            "stepsPath": steps_path,
            "url": url,
            "headed": headed,
            "outPath": out_path,
            "shotsDir": shots_dir,
            "allowHosts": list(safe_hosts),
            "playwrightHint": pw_runtime.playwright_hint,
            "browserExe": pw_runtime.browser_exe,
            "screenshotMode": RUN_SCREENSHOT_MODE,
            "maxScreenshots": RUN_MAX_SCREENSHOTS,
            **({"files": upload_files} if upload_files else {}),
        }
        config_b64 = base64.b64encode(
            json.dumps(config_obj, ensure_ascii=False).encode("utf-8")
        ).decode("ascii")

        for label, fpath, content_b64 in (
            ("步骤", steps_path, steps_b64),
            ("执行脚本", runner_path, runner_b64),
            ("执行配置", config_path, config_b64),
        ):
            try:
                await rt.node_gateway.call_node(
                    node_id,
                    "fs.write",
                    {"path": fpath, "contentB64": content_b64, "mode": "0600"},
                    tenant_id=tenant_id,
                    timeout=30.0,
                )
            except ServiceError as exc:
                raise ServiceError(
                    "node_write_failed",
                    f"节点写入 0600 {label}文件失败：{exc.message}",
                    http_status=502,
                ) from exc

        exec_res = await rt.node_gateway.call_node(
            node_id,
            "exec.run",
            {
                "execId": f"uirun-pw-{node_case_file_stem(case_id)}-{_node_rpc_token(tenant_id, node_id)}",
                "command": [pw_runtime.node_exe, runner_path, config_path],
                "cwd": cwd,
                "timeoutMs": timeout_ms,
            },
            tenant_id=tenant_id,
            timeout=timeout_ms / 1000.0 + RUN_RPC_TIMEOUT_PAD_SECONDS,
        )
        exit_code = int(exec_res.get("exitCode", -1))
        timed_out = bool(exec_res.get("timedOut"))
        stdout_raw = base64.b64decode(exec_res.get("stdoutB64") or "")
        stderr_raw = base64.b64decode(exec_res.get("stderrB64") or "")
        duration_ms = int((time.monotonic() - t0) * 1000)
        out_record, out_warning = await _read_node_out_record(rt, node_id, tenant_id, out_path)
        screenshots, shot_warnings = await _collect_node_screenshots(
            rt, node_id, tenant_id, shots_dir
        )
        warnings.extend(shot_warnings)
    finally:
        cleanup_error = await _cleanup_node_path(rt, node_id, tenant_id, case_dir)
        if cleanup_error:
            warnings.append(f"节点临时目录清理失败（{cleanup_error}），请检查节点本地策略。")

    if out_warning:
        warnings.append(out_warning)
    ok = exit_code == 0 and not timed_out
    out_status = str((out_record or {}).get("status") or "").strip().lower()
    if ok:
        outcome = "passed"
    elif out_status == "error" and not (out_record or {}).get("steps"):
        outcome = "error"
    else:
        outcome = "failed"
    engine_label = "Playwright 步骤引擎（Node.js）"
    if timed_out:
        verdict = f"节点 {engine_label} 执行超时（单用例上限 {timeout_ms // 1000} 秒），子进程已终止。"
    elif exit_code == 0:
        verdict = f"节点 {engine_label} 执行成功（exit 0）。"
    else:
        verdict = f"节点 {engine_label} 执行失败（exit {exit_code}）。"
    lines = [verdict, *warnings]
    diag = _excerpt(stderr_raw) or _excerpt(stdout_raw)
    if diag:
        lines.append(f"节点输出：{diag}")
    return {
        "caseId": case_id,
        "ok": ok,
        "exitCode": exit_code,
        "timedOut": timed_out,
        "durationMs": duration_ms,
        "message": "\n".join(lines),
        "outRecord": out_record,
        "screenshots": screenshots,
        "capabilities": [NODE_STEPS_RUNNER_NAME],
        "outcome": outcome,
        "outPath": out_path,
        "shotsDir": shots_dir,
        "runner": NODE_STEPS_RUNNER_NAME,
    }


async def run_node_ui_case(
    rt: Any,
    *,
    manifest: Any,
    node_id: str,
    tenant_id: str,
    user_id: str,
    run_id: str,
    case: dict[str, Any],
    project_id: str = "",
    allow_hosts: Sequence[str] = (),
    capabilities: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Run ONE UI case on the selected node and return the bridge result (fail-closed).

    Sequence per call: RBAC/visibility re-check → runtime/CLI capability probe → fs.getcwd →
    fs.write(0600 files) → exec.run → fs.read --out JSON + fs.list/fs.read screenshots →
    fs.delete temp files. For ``kind == "steps"`` (``engine=playwright``), prefers the
    platform-managed Node.js Playwright steps runner (auto-polling assertions, SPA hydration
    wait, 4-tier Chromium fallback) whenever Node.js is available on the node, falling back to
    the legacy ``whart-ui steps`` CLI otherwise. ``kind == "goal"`` always uses ``whart-ui run``.
    """
    case = case if isinstance(case, dict) else {}
    case_id = str(case.get("caseId") or "").strip()
    kind = str(case.get("kind") or "goal")
    if not case_id:
        raise ServiceError("invalid_input", "节点执行缺少用例标识（caseId）。", http_status=400)
    url = _validate_inspect_url(case.get("url"))
    timeout_ms = node_case_timeout_ms(case.get("timeoutMs"))
    headed = bool(case.get("headed"))
    node = await ensure_node_run_access(
        rt, manifest=manifest, node_id=node_id, tenant_id=tenant_id, user_id=user_id
    )
    steps_mode = kind == "steps"
    if steps_mode:
        steps_spec = case.get("stepsSpec")
        if not isinstance(steps_spec, dict):
            raise ServiceError(
                "invalid_input", f"用例 {case_id} 缺少步骤定义（stepsSpec）。", http_status=400
            )
        pw_runtime = await probe_node_playwright_runtime(
            rt, node=node, node_id=node_id, tenant_id=tenant_id
        )
        if pw_runtime.available:
            cwd = await _node_cwd(rt, node_id, tenant_id)
            case_dir = _join_node_path(
                cwd, RUN_STATE_DIRNAME, node_run_dir_name(run_id), node_case_file_stem(case_id)
            )
            managed = await _run_steps_with_managed_playwright(
                rt,
                node_id=node_id,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=user_id,
                case_id=case_id,
                url=url,
                steps_spec=steps_spec,
                headed=headed,
                timeout_ms=timeout_ms,
                safe_hosts=_run_allow_hosts(allow_hosts),
                cwd=cwd,
                case_dir=case_dir,
                out_path=_join_node_path(case_dir, "out.json"),
                shots_dir=_join_node_path(case_dir, "shots"),
                pw_runtime=pw_runtime,
            )
            # 托管 runner 连步骤都没跑起来（非零退出且没有 out 记录 / 步骤行）：多半是节点
            # Node/Playwright 环境在缓存生效期间损坏——立刻失效探测缓存（J1dwnddM2uDSTswy），
            # 同轮下一条用例重新探测，探不到就按既有口径回落旧 whart-ui steps CLI。
            out_record = managed.get("outRecord")
            if not managed.get("ok") and (
                not isinstance(out_record, dict) or not out_record.get("steps")
            ):
                invalidate_node_playwright_runtime(tenant_id=tenant_id, node_id=node_id)
            return managed

    if steps_mode and _has_upload_steps(steps_spec):
        return {
            "caseId": case_id,
            "ok": False,
            "exitCode": -1,
            "timedOut": False,
            "durationMs": 0,
            "message": "节点未初始化托管 Playwright 环境，无法执行文件上传步骤；请先在执行节点页完成 Playwright 环境初始化。",
            "outRecord": None,
            "screenshots": [],
            "capabilities": [],
            "outcome": "error",
            "outPath": "",
            "shotsDir": "",
        }
    caps = (
        frozenset(capabilities)
        if capabilities is not None
        else await probe_node_cli_capabilities(rt, node_id=node_id, tenant_id=tenant_id)
    )
    if steps_mode:
        if RUN_CAPABILITY_STEPS not in caps:
            return {
                "caseId": case_id,
                "ok": False,
                "exitCode": -1,
                "timedOut": False,
                "durationMs": 0,
                "message": RUN_STEPS_UNSUPPORTED_MESSAGE,
                "outRecord": None,
                "screenshots": [],
                "capabilities": sorted(caps),
                "outcome": "error",
                "outPath": "",
                "shotsDir": "",
            }
    else:
        goal = str(case.get("goal") or "")
        if not goal.strip():
            raise ServiceError(
                "invalid_input", f"用例 {case_id} 缺少执行目标（goal）。", http_status=400
            )
    cwd = await _node_cwd(rt, node_id, tenant_id)
    case_dir = _join_node_path(
        cwd, RUN_STATE_DIRNAME, node_run_dir_name(run_id), node_case_file_stem(case_id)
    )
    out_path = _join_node_path(case_dir, "out.json")
    shots_dir = _join_node_path(case_dir, "shots")
    safe_hosts = _run_allow_hosts(allow_hosts)
    warnings = (
        _run_steps_capability_warnings(caps, safe_hosts)
        if steps_mode
        else _run_capability_warnings(caps, safe_hosts)
    )

    t0 = time.monotonic()
    try:
        # goal：CLI 广告 --goal-file 才走 0600 文件（旧 CLI 保持 argv 既定降级口径）；
        # steps：文件通道是契约本体，恒写 0600 步骤文件（argv 只携带路径）。
        payload_written = False
        if steps_mode or RUN_CAPABILITY_GOAL_FILE in caps:
            payload_text = (
                json.dumps(steps_spec, ensure_ascii=False) if steps_mode else goal
            )
            payload_path = _join_node_path(case_dir, "steps.json" if steps_mode else "goal.txt")
            payload_b64 = base64.b64encode(payload_text.encode("utf-8")).decode("ascii")
            try:
                await rt.node_gateway.call_node(
                    node_id,
                    "fs.write",
                    {"path": payload_path, "contentB64": payload_b64, "mode": "0600"},
                    tenant_id=tenant_id,
                    timeout=30.0,
                )
            except ServiceError as exc:
                # 0600 文件写不进去（只读节点 / 策略拒绝）时绝不回落成 0644 明文文件，也不
                # 降级走 argv（那是旧 CLI 的既定口径，不是写失败的逃生门）——fail-closed 让用例失败。
                raise ServiceError(
                    "node_write_failed",
                    f"节点写入 0600 {'步骤' if steps_mode else '目标'}文件失败：{exc.message}",
                    http_status=502,
                ) from exc
            payload_written = True

        argv = (
            node_run_steps_argv(
                url=url,
                steps_path=payload_path,
                headed=headed,
                caps=caps,
                allow_hosts=safe_hosts,
                shots_dir=shots_dir if RUN_CAPABILITY_SCREENSHOTS in caps else "",
                out_path=out_path,
            )
            if steps_mode
            else node_run_case_argv(
                url=url,
                goal=goal,
                goal_path=payload_path if payload_written else "",
                headed=headed,
                caps=caps,
                allow_hosts=safe_hosts,
                shots_dir=shots_dir if RUN_CAPABILITY_SCREENSHOTS in caps else "",
                out_path=out_path,
                max_steps=case.get("maxSteps"),
            )
        )
        exec_res = await rt.node_gateway.call_node(
            node_id,
            "exec.run",
            {
                "execId": f"uirun-case-{node_case_file_stem(case_id)}-{_node_rpc_token(tenant_id, node_id)}",
                "command": argv,
                "cwd": cwd,
                "timeoutMs": timeout_ms,
            },
            tenant_id=tenant_id,
            timeout=timeout_ms / 1000.0 + RUN_RPC_TIMEOUT_PAD_SECONDS,
        )
        exit_code = int(exec_res.get("exitCode", -1))
        timed_out = bool(exec_res.get("timedOut"))
        stdout_raw = base64.b64decode(exec_res.get("stdoutB64") or "")
        stderr_raw = base64.b64decode(exec_res.get("stderrB64") or "")
        duration_ms = int((time.monotonic() - t0) * 1000)
        out_record, out_warning = await _read_node_out_record(rt, node_id, tenant_id, out_path)
        screenshots: list[dict[str, str]] = []
        if RUN_CAPABILITY_SCREENSHOTS in caps:
            screenshots, shot_warnings = await _collect_node_screenshots(
                rt, node_id, tenant_id, shots_dir
            )
            warnings.extend(shot_warnings)
    finally:
        # The goal/steps file carries plaintext credentials: the case dir is removed on every
        # path (success, failure, exception); a failed cleanup surfaces as a readable warning.
        cleanup_error = await _cleanup_node_path(rt, node_id, tenant_id, case_dir)
        if cleanup_error:
            warnings.append(f"节点临时目录清理失败（{cleanup_error}），请检查节点本地策略。")

    if out_warning:
        warnings.append(out_warning)
    ok = exit_code == 0 and not timed_out
    engine_label = "whart-ui steps" if steps_mode else "whart-ui"
    if timed_out:
        verdict = f"节点 {engine_label} 执行超时（单用例上限 {timeout_ms // 1000} 秒），子进程已终止。"
    elif exit_code == 0:
        verdict = f"节点 {engine_label} 执行成功（exit 0）。"
    else:
        verdict = f"节点 {engine_label} 执行失败（exit {exit_code}）。"
    lines = [verdict, *warnings]
    diag = _excerpt(stderr_raw) or _excerpt(stdout_raw)
    if diag:
        lines.append(f"节点输出：{diag}")
    result: dict[str, Any] = {
        "caseId": case_id,
        "ok": ok,
        "exitCode": exit_code,
        "timedOut": timed_out,
        "durationMs": duration_ms,
        "message": "\n".join(lines),
        "outRecord": out_record,
        "screenshots": screenshots,
        "capabilities": sorted(caps),
        # case 级判定随结果回传（passed/failed）：worker 的计数与终止语义按本地引擎口径消费。
        "outcome": "passed" if ok else "failed",
        "outPath": out_path,
        "shotsDir": shots_dir if RUN_CAPABILITY_SCREENSHOTS in caps else "",
    }
    if not steps_mode:
        result["downgraded"] = RUN_CAPABILITY_GOAL_FILE not in caps
        result["goalPath"] = payload_path if payload_written else ""
    return result


def _plugin_id_for_manifest(rt: Any, manifest: Any) -> str | None:
    """Resolve the plugin id behind one manifest object (registry first, entries as fallback)."""
    if manifest is None:
        return None
    host = getattr(rt, "host", None)
    if host is None:
        return None
    registry = getattr(host, "registry", None)
    if isinstance(registry, dict):
        for plugin_id, plugin in registry.items():
            if getattr(plugin, "manifest", None) is manifest:
                return str(plugin_id)
    for entry in getattr(host, "entries", None) or []:
        if getattr(entry, "manifest", None) is manifest:
            return str(getattr(entry, "id", "") or "")
    return None


async def resolve_node_run_command(
    rt: Any,
    *,
    manifest: Any,
    payload: dict[str, Any],
    tenant_id: str,
    user_id: str,
    project_id: str,
) -> dict[str, Any] | None:
    """Parse payload['nodeRun'] and start one detached node-run orchestration (t-1014).

    Trigger contract (原文见 ui_node_run 模块 docstring「nodeRun 触发契约」一节)：
    payload["nodeRun"] = {"runId": <worker run id>} + 载荷外层 "runId"（必须同值）与 "nodeId"。
    Everything authoritative happens here before the request returns: manifest 'node:exec'
    capability, 'node.exec' RBAC and node visibility are re-checked (fail-closed), the worker
    invoke channel is located from the runtime's own T1 contributions (never from payload), and
    the runs/start identity context is captured so every in-loop RBAC check stays bound to the
    starting user. The orchestration loop itself runs as a detached asyncio task and never
    raises into the request.

    WHTEST-2404 执行排队：门禁通过后先经 worker 动作 runs/queue-activate 询问激活时机——
    项目槽位空闲即激活并启动编排（激活目标可能是排得更早的队首，其身份快照随回执下发，
    编排按「该 run 自己的触发者」重建）；槽位被占则回执 {"started": False, "queued": True}
    （worker 的 runs/node-run 确认动作把它透传给前端作排队提示），触发者身份快照并入排队
    项供链式接力使用。询问与编排循环走同一条受信通道口径（载荷带 trusted_host_scope 的
    _host）。询问失败（旧版 worker / 测试桩无此动作）按既有语义直接尝试启动编排。
    Returns None when the payload does not ask for a node run; otherwise the hook receipt
    (which install_dispatch injects as _host.nodeExec for the triggering worker action).
    """
    raw = payload.get("nodeRun")
    if not isinstance(raw, dict):
        return None
    if not plugin_wants_node_exec(manifest):
        raise ServiceError(
            "capability_denied",
            f"Missing capability: {NODE_EXEC_CAPABILITY}",
            http_status=403,
        )
    if not rt.allowed(NODE_EXEC):
        raise ServiceError("permission_denied", f"Missing permission: {NODE_EXEC}", http_status=403)
    node_id = str(payload.get("nodeId") or "").strip()
    if not node_id:
        raise ServiceError("invalid_input", "节点执行需要选择执行节点（nodeId）。", http_status=400)
    node = await rt.node_gateway.find_node_async(node_id, tenant_id=tenant_id)
    if node is None or not is_item_visible_to(node, user_id=user_id):
        raise ServiceError(NODE_NOT_FOUND_CODE, node_not_found_message(node_id), http_status=404)
    run_id = str(raw.get("runId") or "").strip()
    if not run_id or not _RUN_ID_RE.fullmatch(run_id):
        raise ServiceError(
            "invalid_input",
            "nodeRun.runId 非法：仅接受 worker 生成的运行记录 id。",
            http_status=400,
        )
    # 触发载荷的 runId 必须存在且与 nodeRun.runId 一致：外层 runId 是 worker 动作侧的归属键，
    # nodeRun.runId 是编排触发键，两者劈叉会导致 worker 与宿主各说各话（fail-closed）。
    outer_run_id = str(payload.get("runId") or "").strip()
    if outer_run_id != run_id:
        raise ServiceError(
            "invalid_input",
            "触发载荷缺少 runId，或与 nodeRun.runId 不一致。",
            http_status=400,
        )

    # Lazy import: the orchestration module imports this bridge at module load time.
    from .ui_node_run import (
        execute_ui_node_run,
        project_allow_hosts,
        t1_worker_invoker,
        trusted_host_scope,
    )

    plugin_id = _plugin_id_for_manifest(rt, manifest)
    client = None
    if plugin_id:
        host = getattr(rt, "host", None)
        for contrib in (getattr(host, "contributions", None) or []):
            if getattr(contrib, "plugin_id", None) == plugin_id and getattr(contrib, "point", None) == "t1.client":
                client = getattr(contrib, "value", None)
                break
    if client is None or not hasattr(client, "invoke"):
        raise ServiceError(
            "node_run_gateway_missing",
            "未能定位该插件的 T1 worker 通道，无法在执行节点上编排本轮执行。",
            http_status=503,
        )

    display_name = ""
    core = getattr(rt, "core", None)
    if core is not None:
        display_name = str(getattr(getattr(core, "identity", None), "current_display_name", "") or "")

    request_ctx = current_request_context()
    # WHTEST-2404 排队询问：激活 / 排队判定 + 触发者身份快照并入排队项（链式接力用它重建
    # 编排身份）。worker 无此动作（旧版本 / 测试桩）时询问异常 → queue_res 置 None，走既有
    # 「直接启动编排」路径，行为与排队化之前一致。
    queue_res: dict[str, Any] | None = None
    try:
        queue_raw = await client.invoke(
            "runs/queue-activate",
            {
                "runId": run_id,
                "identity": identity_snapshot(request_ctx),
                # client.invoke 不经 dispatch 的 _host 注入，而 worker 只认载荷里的这份上下文：
                # 漏带会被回 project_required 并落进兜底直启——排队中的执行没有编排态，确认动作
                # 随即按 not_found 拒绝，被前端当成触发失败补偿取消（WHTEST-2517）。
                "_host": trusted_host_scope(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    user_id=user_id,
                    user_display_name=display_name,
                ),
            },
            tenant=tenant_id,
            timeout=10.0,
        )
        if isinstance(queue_raw, dict):
            queue_res = queue_raw
    except Exception as exc:  # noqa: BLE001 - 询问失败不改变既有触发语义（兜底直启）
        logger.warning("ui node run %s: queue-activate probe failed (%s: %s)", run_id, type(exc).__name__, exc)
    if isinstance(queue_res, dict) and queue_res.get("queued") and not queue_res.get("activated"):
        # 项目槽位被占：不启动编排，worker 的 runs/node-run 确认动作把 queued 透传给前端。
        return {"started": False, "queued": True, "runId": run_id, "nodeId": node_id}
    target_run = str((queue_res or {}).get("activatedRunId") or "").strip() or run_id
    singleton_key = (tenant_id, project_id, target_run)
    existing_task = _RUN_ORCHESTRATION_KEYS.get(singleton_key)
    if existing_task is not None and not existing_task.done():
        # 防双启动：在途轮次（含链式接力）的重复触发幂等返回，不并行第二条循环。
        return {
            "started": False,
            "alreadyRunning": True,
            "runId": target_run,
            "nodeId": node_id,
        }

    # 激活目标不是本次触发的 runId（排队队首被激活）时，编排身份改按队首自己的触发者
    # 快照重建（worker 回执 identity）；快照缺失沿用本次触发者。
    loop_identity = request_ctx
    loop_user = user_id
    loop_display = display_name
    activated_snapshot = (queue_res or {}).get("identity") if isinstance(queue_res, dict) else None
    if target_run != run_id or isinstance(activated_snapshot, dict):
        rebuilt = identity_from_snapshot(activated_snapshot, fallback=request_ctx)
        if rebuilt is not None:
            loop_identity = rebuilt
            loop_user = rebuilt.user_id or user_id
            loop_display = rebuilt.display_name or display_name
    invoke = t1_worker_invoker(
        client,
        tenant_id=tenant_id,
        project_id=project_id,
        user_id=loop_user,
        user_display_name=loop_display,
    )
    task = asyncio.create_task(
        execute_ui_node_run(
            rt,
            manifest=manifest,
            run_id=target_run,
            node_id=node_id,
            tenant_id=tenant_id,
            user_id=loop_user,
            project_id=project_id,
            invoke=invoke,
            identity_ctx=loop_identity,
            allow_hosts=project_allow_hosts(rt, project_id),
            invoker_factory=lambda uid, dn: t1_worker_invoker(
                client,
                tenant_id=tenant_id,
                project_id=project_id,
                user_id=uid,
                user_display_name=dn,
            ),
        )
    )
    _RUN_ORCHESTRATION_TASKS.add(task)
    _RUN_ORCHESTRATION_KEYS[singleton_key] = task
    task.add_done_callback(_forget_run_orchestration_task)
    return {"started": True, "runId": target_run, "nodeId": node_id}


def _forget_run_orchestration_task(task: asyncio.Task) -> None:
    """Drop the finished task reference; log any escape so background crashes stay visible."""
    _RUN_ORCHESTRATION_TASKS.discard(task)
    for key, known in list(_RUN_ORCHESTRATION_KEYS.items()):
        if known is task:
            _RUN_ORCHESTRATION_KEYS.pop(key, None)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "ui node run orchestration crashed (%s): %s", type(exc).__name__, exc
        )