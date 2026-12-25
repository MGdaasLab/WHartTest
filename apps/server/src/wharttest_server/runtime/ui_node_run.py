"""Host-side orchestration for whart-ui case runs on an execution node (t-1014, 切片A).

用户裁决（2026-12-15）：UI 用例执行必须在所选执行节点上真实运行；节点访问全部收口在宿主
（T1 worker 的运行线程无法回调节点 RPC）。本模块在宿主进程内编排一轮 run：

1. 编排预检按 plan 分派（t-1030）：轮次内含 kind=goal 用例 → 首个 goal 用例前 exec.run
   'whart-ui health'（goal 模式真需要模型端点，口径不变；失败整轮 fail-fast，可读原因经
   runs/node-finalize(error=…) 落进执行记录）；纯 steps 轮次 → 跳过模型健康预检（确定性
   步骤不需要模型端点），CLI 可用性以既有 'whart-ui --help' 能力探测为依据（桥侧按
   (tenant, node) 缓存，不重复跑）。
2. 循环：worker invoke 'runs/node-next'（worker 状态机逐条返回用例或 done）→ 节点桥
   run_node_ui_case（每条用例重查 node:exec 能力位 / node.exec RBAC / 节点可见性）→ 截图经
   'artifacts/import-chunk' 分块导入（≤600KB base64/块，T1 单帧 <900KB）→ worker invoke
   'runs/node-result'。取消与 stop_on_fail 由 worker 状态机经 node-next 的
   done:true(status=cancelled|halted) 决定，本模块只如实验报。
3. 收尾：清节点临时目录（best-effort）→ worker invoke 'runs/node-finalize'。

worker 动作契约（宿主→worker；真实实现由切片B交付，测试按契约 fake）：

- runs/node-next {runId} → {done:false, case:{caseId,code,name,goal,headed,timeoutMs,url}}
  | {done:true,status:"finished"|"cancelled"|"halted"}
- runs/node-result {runId,caseId,exitCode,timedOut,message,outRecord,durationMs,screenshotArtifactIds}
- runs/node-finalize {runId,error?}
- artifacts/import-chunk {runId,name,mime,seq,total,contentB64} → {artifactId}（末块返回 id；
  seq 从 1 起、total 为总块数）

审计红线（WHTEST-1407）：goal 明文只存在于节点 0600 目标文件（旧 CLI 降级时在 argv）、worker
状态机与本模块的内存里；worker 调用载荷只带 runId 与结果字段（node-result 不含 goal），
本模块不写任何日志/审计输出 goal 文本。

nodeRun 触发契约（t-1017 验收钉死；切片B 按此对齐，双方不得改字段名）：

1. 触发方与动作：切片B 前端在 runs/start 响应 {"mode":"node","runId":…} 后，POST 插件桥动作
   runs/node-run（即 /api/v1/x/com.wharttest.ui-automation/runs/node-run，manifest 权限与
   runs/start 同级 project.write），载荷
   {"runId":"<run id>","nodeId":"<node id>","nodeRun":{"runId":"<run id>"}}——外层 runId 是
   worker 动作侧归属键，nodeRun.runId 是宿主触发键，二者必须一致（不一致宿主 400 拒绝）。
2. 拦截语义：宿主 node:exec 分派钩子（resolve_node_inspect_command → resolve_node_run_command）
   fail-closed 顺序校验：node:exec 能力位(403 capability_denied) → node.exec RBAC(403
   permission_denied) → 节点可见性(404 node_not_found，不泄存在性) → runId 形状与一致性(400
   invalid_input) → 排队询问（见 6）→ 防双启动幂等（见 4）→ T1 worker 通道定位(503
   node_run_gateway_missing)；校验失败同步抛给 HTTP 调用方。通过后在宿主启动 detached
   asyncio 编排循环。钩子【不短路】：worker 动作照常执行、其响应即 HTTP 响应体——建议 worker
   把 runs/node-run 实现为立即返回的确认动作 {"ok":true,"queued":…,"nodeRun":scope.node_exec}
   （把 _host.nodeExec 回执与排队标记透出给前端）。
3. 钩子回执（_host.nodeExec，worker 可透传）：
   {"started":true,"runId":…,"nodeId":…} 新启动｜
   {"started":false,"alreadyRunning":true,"runId":…,"nodeId":…} 在途重复触发（幂等）｜
   {"started":false,"queued":true,"runId":…,"nodeId":…} 项目槽位被占、本 run 保持排队（见 6）。
4. 防双启动：宿主进程内按 (tenantId, projectId, runId) 单例注册表——同一轮在途期间重复触发
   幂等返回、绝不并行第二条循环；轮次结束（finished/cancelled/halted/failed）注册表即释放，
   对已收尾 run 的再次触发由 worker 侧 node-next 状态机拒绝（宿主不重放历史轮次）。链式接力
   的排队 run 由同一后台任务按 FIFO 逐轮执行，接力前把外层任务登记进同一注册表（防双启动）。
5. 编排循环自身经宿主既有 T1 invoke 通道调用 worker 动作（载荷带 _host：runs/start 的
   tenant/project/user 上下文）：runs/node-next → 节点桥 run-case → artifacts/import-chunk →
   runs/node-result → … → runs/node-finalize；进度落 worker 执行记录，前端照常 runs/get 轮询。
6. 排队（WHTEST-2404）：门禁通过后钩子先经 worker 动作 runs/queue-activate
   {runId, identity: 触发者身份快照, _host: 受信上下文} 询问激活时机（_host 与编排循环同一
   定义 trusted_host_scope——client.invoke 不经 dispatch 注入，漏带即被 worker 回
   project_required）。槽位空闲即激活队首（可能是更早排队的别人，回执 activatedRunId +
   identity，编排按「该 run 自己的触发者」重建通道与身份上下文）；
   槽位被占回执 {"activated":false,"queued":true}，触发者身份并入排队项。runs/node-finalize
   响应可携带 next {runId, nodeId, identity}（worker 就地激活的队首排队项），编排循环在同一
   后台任务里按 FIFO 接力。询问失败（旧版 worker）按既有语义直接启动编排。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from wharttest_contracts import ServiceError
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

from .common import logger
from .plugin_host_nodes import (
    ensure_node_run_access,
    identity_from_snapshot,
    node_health_probe,
    probe_node_cli_capabilities,
    remove_node_run_dir,
    run_node_ui_case,
)

# worker 侧动作都是 store 级读写（无节点 IO）：单次 30s 足够，含 600KB 分块帧的传输时间。
WORKER_INVOKE_TIMEOUT_SECONDS = 30.0
# artifacts/import-chunk 分块上限：≤600KB base64/块，加信封开销仍在 T1 单帧 <900KB 之内。
IMPORT_CHUNK_B64_LIMIT = 600_000

_WORKER_ACTION_NEXT = "runs/node-next"
_WORKER_ACTION_RESULT = "runs/node-result"
_WORKER_ACTION_FINALIZE = "runs/node-finalize"
_WORKER_ACTION_IMPORT_CHUNK = "artifacts/import-chunk"
_DONE_STATUSES = ("finished", "cancelled", "halted")

# worker 调用通道形状：(action, payload) -> result dict；由 t1_worker_invoker 或测试 fake 提供。
WorkerInvoker = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def trusted_host_scope(
    *,
    tenant_id: str,
    project_id: str,
    user_id: str,
    user_display_name: str = "",
) -> dict[str, Any]:
    """The trusted ``_host`` context every host→worker invoke of a node run must carry.

    宿主直接持 client 调 worker（不经 dispatch 的剥伪/注入）时，worker 的 _scope 只认载荷里的
    这份上下文：缺 projectId 的动作一律 project_required 拒绝。编排循环与触发钩子的排队询问
    共用这一定义——各写各的曾让询问漏带 _host（WHTEST-2517）。
    """
    return {
        "tenantId": tenant_id,
        "projectId": project_id,
        "userId": user_id,
        "userDisplayName": user_display_name,
    }


def t1_worker_invoker(
    client: Any,
    *,
    tenant_id: str,
    project_id: str,
    user_id: str,
    user_display_name: str = "",
    timeout: float = WORKER_INVOKE_TIMEOUT_SECONDS,
) -> WorkerInvoker:
    """Wrap the runtime's existing T1 client into this module's worker invoke channel.

    沿用宿主既有插件 invoke 通道（client.invoke，信封带 tenant），并按 install_dispatch 的
    注入口径把 runs/start 时的用户/租户/项目上下文放进 payload['_host']——编排循环直接持
    client，不经 dispatch 的剥伪/注入，所以由本通道按受信来源补齐（worker 的 _scope 只认
    这份上下文，缺 projectId 的动作一律 project_required 拒绝）。
    """
    host_ctx = trusted_host_scope(
        tenant_id=tenant_id, project_id=project_id, user_id=user_id, user_display_name=user_display_name
    )

    async def invoke(action: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = dict(payload or {})
        body["_host"] = host_ctx
        return await client.invoke(action, body, tenant=tenant_id, timeout=timeout)

    return invoke


def project_allow_hosts(rt: Any, project_id: str) -> tuple[str, ...]:
    """项目出站白名单原始条目（宿主权威源，绝不取自请求）。

    --allow-host 只接受主机名 / IP 字面量；CIDR 表达不了，由桥侧 _run_allow_hosts 统一过滤
    丢弃。策略读取失败一律返回空表——白名单缺失不应阻断编排启动（环境地址的出站预检在
    worker 提交侧已 fail-closed 把关，这里只是缩小节点 CLI 可达面的纵深防御）。
    """
    if not str(project_id or "").strip():
        return ()
    try:
        policy = rt.core.identity.get_project_policy(project_id)
        targets = list(getattr(getattr(policy, "outbound", None), "allowed_targets", None) or [])
    except Exception:  # noqa: BLE001 - policy lookup failure must not block the orchestration start
        return ()
    return tuple(str(item).strip() for item in targets if str(item).strip())


def _chunk_base64(content_b64: str) -> list[str]:
    """Split one base64 payload into ≤IMPORT_CHUNK_B64_LIMIT chunks (order kept)."""
    if not content_b64:
        return []
    return [content_b64[i : i + IMPORT_CHUNK_B64_LIMIT] for i in range(0, len(content_b64), IMPORT_CHUNK_B64_LIMIT)]


async def _import_screenshot_artifacts(
    invoke: WorkerInvoker, run_id: str, screenshots: Sequence[dict[str, str]]
) -> list[dict[str, str]]:
    """Import screenshots into the worker artifact store, chunked; return import refs.

    每张成功入库的截图回传 ``{artifactId, name, srcName}``（顺序与入参一致）：goal 行只用
    artifactId 列表；steps 行（t-1014 切片E）凭 srcName 基名把 CLI ``--out`` 每步的
    screenshot 文件名映射回 artifactId。单张失败（通道异常 / 末块缺 id）只丢那张截图并留
    一条不含任何 goal 文本的告警——与基座同口径，截图采集永远不影响用例成败。
    """
    refs: list[dict[str, str]] = []
    for shot in screenshots:
        name = str(shot.get("name") or "")
        mime = str(shot.get("mime") or "image/png")
        chunks = _chunk_base64(str(shot.get("contentB64") or ""))
        if not name or not chunks:
            continue
        total = len(chunks)
        artifact_id = ""
        try:
            for seq, chunk in enumerate(chunks, start=1):
                res = await invoke(
                    _WORKER_ACTION_IMPORT_CHUNK,
                    {
                        "runId": run_id,
                        "name": name,
                        "mime": mime,
                        "seq": seq,
                        "total": total,
                        "contentB64": chunk,
                    },
                )
                if seq == total and isinstance(res, dict):
                    artifact_id = str(res.get("artifactId") or "")
        except Exception as exc:  # noqa: BLE001 - artifact import is observability-only
            logger.warning(
                "ui node run %s: screenshot import failed for %s (%s: %s)",
                run_id,
                name,
                type(exc).__name__,
                exc,
            )
            continue
        if artifact_id:
            refs.append(
                {
                    "artifactId": artifact_id,
                    "name": name,
                    "srcName": str(shot.get("srcName") or ""),
                }
            )
    return refs


async def _bridge_failure_result(case_id: str, exc: ServiceError) -> dict[str, Any]:
    """Map a bridge ServiceError (offline / policy / permission) onto one failed case result."""
    return {
        "caseId": case_id,
        "ok": False,
        "exitCode": -1,
        "timedOut": False,
        "durationMs": 0,
        "message": exc.message,
        "outRecord": None,
        "screenshots": [],
    }


async def execute_ui_node_run(
    rt: Any,
    *,
    manifest: Any,
    run_id: str,
    node_id: str,
    tenant_id: str,
    user_id: str,
    project_id: str,
    invoke: WorkerInvoker,
    identity_ctx: RequestIdentityContext | None = None,
    allow_hosts: Sequence[str] = (),
    invoker_factory: Callable[[str, str], WorkerInvoker] | None = None,
) -> dict[str, Any]:
    """Orchestrate node-side UI runs end to end; never raises into the caller.

    WHTEST-2404 执行排队：runs/node-finalize 的响应可能携带 next（worker 在收尾后就地激活
    的队首排队项）。本函数在同一个后台任务里按 FIFO 接力编排：每个排队 run 以「它自己的
    触发者身份快照」重建 T1 通道与身份上下文（谁的执行按谁的权限跑；快照缺失时沿用当前
    循环身份——双方都已通过 runs/start 与触发门禁），并在防双启动注册表登记链式 runId
    （接力期间对同一 runId 的重复触发幂等）。返回最后一个 run 的摘要（chained 列出接力过
    的 runId）；单个 run 的摘要字段与旧契约一致，identity_ctx 是 runs/node-run 触发时捕获
    的请求身份上下文：整轮循环重新绑定，保证每一步的 rt.allowed()（node.exec）都按当时的
    角色现算——权限被收走后后续用例即刻失败（fail-closed），而不是沿用触发时刻的快照。
    """
    summaries: list[dict[str, Any]] = []
    chained: list[str] = []
    current_run = run_id
    current_node = node_id
    current_user = user_id
    current_invoke = invoke
    current_identity = identity_ctx
    seen: set[str] = set()
    while current_run and current_run not in seen:
        seen.add(current_run)
        if current_run != run_id:
            # 防双启动：链式接力期间对同一 runId 的重复触发走 alreadyRunning 幂等回执。
            # 延迟导入避免模块加载环（plugin_host_nodes 也在函数体内延迟导入本模块）。
            from .plugin_host_nodes import register_chained_run_orchestration

            register_chained_run_orchestration(tenant_id, project_id, current_run)
        summary, next_info = await _execute_single_ui_node_run(
            rt,
            manifest=manifest,
            run_id=current_run,
            node_id=current_node,
            tenant_id=tenant_id,
            user_id=current_user,
            project_id=project_id,
            invoke=current_invoke,
            identity_ctx=current_identity,
            allow_hosts=allow_hosts,
        )
        summaries.append(summary)
        # finalize 响应的 next 字段才是排队交接信息（响应本体还含 finished/ok 等键）。
        next_info = next_info.get("next") if isinstance(next_info, dict) else None
        if not isinstance(next_info, dict):
            break
        next_run = str(next_info.get("runId") or "").strip()
        if not next_run or next_run in seen:
            break
        snapshot = next_info.get("identity") if isinstance(next_info.get("identity"), dict) else None
        rebuilt = identity_from_snapshot(snapshot, fallback=current_identity)
        if rebuilt is not None and rebuilt is not current_identity:
            current_user = rebuilt.user_id or current_user
            current_identity = rebuilt
            if invoker_factory is not None:
                current_invoke = invoker_factory(rebuilt.user_id or current_user, rebuilt.display_name)
        current_run = next_run
        current_node = str(next_info.get("nodeId") or "").strip() or current_node
        chained.append(next_run)
    final = summaries[-1] if summaries else {
        "runId": run_id,
        "nodeId": node_id,
        "status": "failed",
        "error": "编排未启动。",
        "cases": 0,
        "finalized": False,
    }
    final["chained"] = chained
    return final


async def _execute_single_ui_node_run(
    rt: Any,
    *,
    manifest: Any,
    run_id: str,
    node_id: str,
    tenant_id: str,
    user_id: str,
    project_id: str,
    invoke: WorkerInvoker,
    identity_ctx: RequestIdentityContext | None,
    allow_hosts: Sequence[str],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Orchestrate ONE node-side UI run; return (summary, next) for queue chaining.

    返回摘要 {runId, nodeId, status, error, cases, finalized}：status 取 node-next 的 done
    状态（finished/cancelled/halted），健康预检失败 / 硬失败为 "failed" 且 error 带可读原因。
    next 是 finalize 响应里的排队交接信息（无排队项时为 None）。
    """
    summary: dict[str, Any] = {
        "runId": run_id,
        "nodeId": node_id,
        "status": "failed",
        "error": "",
        "cases": 0,
        "finalized": False,
    }
    token = bind_request_context(identity_ctx) if identity_ctx is not None else None
    try:
        try:
            await ensure_node_run_access(
                rt, manifest=manifest, node_id=node_id, tenant_id=tenant_id, user_id=user_id
            )
        except ServiceError as exc:
            return await _finalize_failed(invoke, run_id, summary, exc.message), None
        caps: frozenset[str] | None = None
        # 编排预检按 plan 分派（t-1030）：health 探针延迟到轮次内首个 goal 用例前执行
        # （纯 steps 轮次整轮不触碰模型端点）；每轮至多一次。
        health_checked = False
        while True:
            next_res = await invoke(_WORKER_ACTION_NEXT, {"runId": run_id})
            if not isinstance(next_res, dict):
                return (
                    await _finalize_failed(
                        invoke, run_id, summary, "worker 返回的 node-next 载荷不是对象，本轮终止。"
                    ),
                    None,
                )
            if next_res.get("done"):
                status = str(next_res.get("status") or "").strip() or "finished"
                if status not in _DONE_STATUSES:
                    return (
                        await _finalize_failed(
                            invoke, run_id, summary, f"worker 返回了未知的结束状态：{status or '（空）'}。"
                        ),
                        None,
                    )
                summary["status"] = status
                break
            case = next_res.get("case")
            case_id = str(case.get("caseId") or "").strip() if isinstance(case, dict) else ""
            if not case_id:
                return (
                    await _finalize_failed(
                        invoke, run_id, summary, "worker 返回的用例缺少 caseId，本轮终止。"
                    ),
                    None,
                )
            # 编排预检按 plan 分派（t-1030）：goal 用例需要模型端点——轮次内首个 goal 用例前
            # 保留 whart-ui health 预检（失败整轮 fail-fast，可读原因落执行记录）；纯 steps
            # 轮次跳过 health，CLI 可用性由下方既有 --help 能力探测兜底（不重复跑）。worker
            # 侧 kind 缺省按 goal 口径（str(item.get("kind") or "goal")）。
            if str(case.get("kind") if isinstance(case, dict) else "") != "steps" and not health_checked:
                health_checked = True
                try:
                    healthy, health_hint = await node_health_probe(rt, node_id=node_id, tenant_id=tenant_id)
                except ServiceError as exc:
                    healthy, health_hint = False, exc.message
                if not healthy:
                    return (await _finalize_failed(invoke, run_id, summary, health_hint), None)
            try:
                case_is_steps = isinstance(case, dict) and str(case.get("kind") or "") == "steps"
                if not case_is_steps and caps is None:
                    caps = await probe_node_cli_capabilities(rt, node_id=node_id, tenant_id=tenant_id)
                bridge = await run_node_ui_case(
                    rt,
                    manifest=manifest,
                    node_id=node_id,
                    tenant_id=tenant_id,
                    user_id=user_id,
                    run_id=run_id,
                    case=case,
                    project_id=project_id,
                    allow_hosts=allow_hosts,
                    capabilities=None if case_is_steps else caps,
                )
            except ServiceError as exc:
                bridge = await _bridge_failure_result(case_id, exc)
            artifact_refs = await _import_screenshot_artifacts(
                invoke, run_id, bridge.get("screenshots") or []
            )
            await invoke(
                _WORKER_ACTION_RESULT,
                {
                    "runId": run_id,
                    "caseId": bridge["caseId"],
                    "exitCode": bridge["exitCode"],
                    "timedOut": bridge["timedOut"],
                    "message": bridge["message"],
                    "outRecord": bridge["outRecord"],
                    "durationMs": bridge["durationMs"],
                    "screenshotArtifactIds": [
                        str(ref.get("artifactId") or "") for ref in artifact_refs
                    ],
                    # 桥侧 case 级判定（passed/failed；steps 旧 CLI 为 error，t-1014 切片E）与
                    # 截图引用（srcName 基名 ↔ artifactId 映射）随结果回传，worker 侧适配。
                    "caseStatus": str(bridge.get("outcome") or ""),
                    "screenshots": artifact_refs,
                },
            )
            summary["cases"] += 1
        await _cleanup_run_dir_best_effort(rt, manifest=manifest, run_id=run_id, node_id=node_id, tenant_id=tenant_id, user_id=user_id)
        finalize_res = await invoke(_WORKER_ACTION_FINALIZE, {"runId": run_id})
        summary["finalized"] = True
        # WHTEST-2404 链式交接：finalize 响应可能携带 worker 就地激活的队首排队项。
        return summary, finalize_res if isinstance(finalize_res, dict) else None
    except Exception as exc:  # noqa: BLE001 - background orchestration must end in a readable failure
        reason = f"节点执行编排异常（{type(exc).__name__}）：{exc}"
        if not summary["finalized"]:
            await _cleanup_run_dir_best_effort(
                rt, manifest=manifest, run_id=run_id, node_id=node_id, tenant_id=tenant_id, user_id=user_id
            )
            try:
                await invoke(_WORKER_ACTION_FINALIZE, {"runId": run_id, "error": reason})
                summary["finalized"] = True
            except Exception:  # noqa: BLE001 - finalize failure must not mask the original reason
                pass
        summary["status"] = "failed"
        summary["error"] = reason
        return summary, None
    finally:
        if token is not None:
            reset_request_context(token)


async def _finalize_failed(
    invoke: WorkerInvoker,
    run_id: str,
    summary: dict[str, Any],
    error_message: str,
) -> dict[str, Any]:
    """Report one readable failure into the run record via runs/node-finalize(error=…).

    收尾调用自身失败也只并入 error 文案：执行记录由 worker 侧的超时兜底另行收口，
    本函数永不抛异常。
    """
    summary["status"] = "failed"
    summary["error"] = error_message
    try:
        await invoke(_WORKER_ACTION_FINALIZE, {"runId": run_id, "error": error_message})
        summary["finalized"] = True
    except Exception as exc:  # noqa: BLE001 - never raise out of the orchestration
        summary["error"] = f"{error_message}；收尾调用失败（{type(exc).__name__}）。"
    return summary


async def _cleanup_run_dir_best_effort(
    rt: Any,
    *,
    manifest: Any,
    run_id: str,
    node_id: str,
    tenant_id: str,
    user_id: str,
) -> None:
    """Best-effort removal of the run's temp dir on the node; never raises."""
    try:
        await remove_node_run_dir(
            rt,
            manifest=manifest,
            node_id=node_id,
            tenant_id=tenant_id,
            user_id=user_id,
            run_id=run_id,
        )
    except ServiceError as exc:
        logger.warning(
            "ui node run %s: node temp dir cleanup skipped (%s)",
            run_id,
            exc.message,
        )
