"""Server-driven durable AI jobs for T1 plugins (docs/FRONTEND-PLUGIN-CONTRACT.md §8).

The page only creates a job, watches its progress, and may cancel it. The control plane owns the
batch loop: it asks the plugin worker for the next prompt, runs the model through the same core the
T2 bridge uses, hands the answer back for validation/persistence, and finally applies the settled
result to the plugin's own data. A navigation, version switch, refresh or closed tab therefore no
longer strands a running job, and a server restart resumes it on startup.

The runner is deliberately generic over the plugin's declared `aiJobs` actions; the payload shapes
are the contract (jobId / batchIndex / driverId). Business state stays in the plugin worker's
SQLite — this module only drives it and records apply bookkeeping.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
import weakref
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from wharttest_ai import TURN_LANE_BACKGROUND, enclosing_turn_lane, turn_lane
from wharttest_contracts import ServiceError
from wharttest_services.identity import (
    RequestIdentityContext,
    bind_request_context,
    reset_request_context,
)

from .chat_turn_hub import get_chat_turn_hub
from .plugin_ai_service import (
    _DEFAULT_AI_CONCURRENCY,
    _MAX_AI_CONCURRENCY,
    job_tools_allowed,
    prepare_plugin_ai_turn,
    run_plugin_ai_turn,
)
from .runtime.install_dispatch import _plugin_wants_environment

logger = logging.getLogger("wharttest_server.plugin_ai_jobs")

HEARTBEAT_SECONDS = 15.0
_MAX_ATTEMPTS = 3
_RETRY_DELAYS = (5.0, 20.0, 60.0)
_APPLY_CHUNK = 100
# WHTEST-2348: one batch observing an upstream rate limit means the model provider is saturated —
# every other in-flight / queued batch is about to hit the same wall. Cool the whole pool down so
# retries and new batch starts back off together instead of piling onto the limit.
_RATE_LIMIT_MESSAGE_MARKERS = (
    "429",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "限流",
    "速率限制",
    "请求过于频繁",
)
_RATE_LIMIT_COOLDOWN_SECONDS = 45.0
_COOLDOWN_POLL_SECONDS = 5.0
# 读任务状态 / 接管任务（worker 调用）遇到 worker 短暂不可用时的退避重试。执行器一旦在这里退出，
# 任务行就停在 running、没有任何东西再驱动它，页面一直显示「生成中」——短暂失联要自己扛过去。
_STATE_RETRY_DELAYS = (1.0, 2.0, 5.0, 10.0)
# 批次终态上报失败（应答丢失 / worker 不可用）的退避重试。这条上报丢了，被用户停止的批次会在
# 之后被重新拉起时再生成一遍；同任务其它在途的批次也不该因此被连带取消。
_REPORT_RETRY_DELAYS = (1.0, 2.0, 5.0, 10.0, 20.0)
# 批次回合被取消（不是执行器取消的）时写进批次错误的原因，与回合层的 plugin_ai_turn_stopped 同文案。
_TURN_STOPPED_MESSAGE = "该回复已在 AI 对话中被停止。"
# Worker calls are prompt preparation / parsing / bookkeeping, never model calls; the model runs in
# this process. The T1 client serializes calls per worker, so allow queueing behind a sibling batch.
_WORKER_TIMEOUT = 60.0
_TERMINAL_JOB_ERRORS = frozenset({"job_not_found", "job_superseded", "job_cancelled"})
_TRANSIENT_JOB_ERRORS = frozenset(
    {
        "plugin_ai_failed",
        "plugin_ai_timeout",
        "plugin_ai_stream_ended",
        "plugin_ai_rate_limited",
        "model_unavailable",
        "plugin_worker_unavailable",
    }
)
# WHTEST-1443: the settle error for a job that still holds pre-tool-mode JSON drafts (bilingual,
# by the owner's job language; the page surfaces it as applyError).
_LEGACY_DRAFTS_ERROR = {
    "zh": "该任务包含升级前的旧格式生成结果，系统已不再支持把它们自动保存为用例，请重新生成补齐这部分内容。",
    "en": "This job still holds pre-upgrade generation drafts in the old format, which can no "
    "longer be saved automatically; regenerate to recreate them.",
}
# Retrying these would only burn tokens / repeat a validation failure: the same prompt and model
# produce the same outcome, and the batch is reported as failed for the user to act on.
_PERMANENT_JOB_ERRORS = frozenset(
    {
        "ai_output_invalid",
        "invalid_input",
        "invalid_prompt",
        "prompt_too_long",
        "version_required",
        "too_many_requirements",
        "model_not_configured",
        "model_not_allowed_in_project",
        "model_disabled",
        "plugin_not_active",
        "plugin_readonly_in_project",
        "plugin_denied_by_project",
        "permission_denied",
        "forbidden",
        # Tool mode: a declaration / approval / model that can never satisfy the turn fails the
        # same way on every retry. `plugin_ai_tools_unavailable` is NOT here: it means the worker
        # is restarting or the plugin reloading, and the batch retries once it is back.
        "plugin_ai_tools_misconfigured",
        "plugin_ai_tools_blocked",
        "plugin_ai_tools_unsupported",
        # WHTEST-2348: abnormal turn-finish states surfaced by the shared turn core. Retrying
        # would burn another full tool budget (max_iters) or hit the same wall-clock budget
        # (timeout); the batch is reported failed with the reason for the user to act on.
        "plugin_ai_max_iters",
        "plugin_ai_turn_timeout",
    }
)


@dataclass(frozen=True)
class AiJobScope:
    """Everything one job needs to be driven on its owner's behalf."""

    plugin_id: str
    job_id: str
    tenant_id: str
    project_id: str
    project_version_id: str
    owner_id: str
    owner_display_name: str
    language: str
    driver_id: str


@dataclass
class _JobRun:
    task: asyncio.Task[Any] | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    batch_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    # Loop-monotonic deadline until which every batch of this job defers its next model attempt
    # (pool-wide rate-limit cooldown, see _note_rate_limit).
    cooldown_until: float = 0.0
    # Batch index → the system chat session its current (or last) attempt recorded. The page reads
    # it off the job view to open the AI conversation on the turn that is actually running; a
    # retried batch replaces its entry because the failed attempt's session is deleted.
    chat_sessions: dict[int, str] = field(default_factory=dict)
    # 终态上报被 worker 明确拒绝、再也记录不了的批次：驱动循环不再重排它们（重排只会原地再失败），
    # 收尾时把任务标成已中断交给用户决定。
    gave_up: set[int] = field(default_factory=set)
    # Lane the job's turns queue in at the model gate: background — unless the job was started from
    # inside a conversation (one of its tools), where someone is waiting on it, and it follows that
    # conversation's lane.
    lane: str = TURN_LANE_BACKGROUND


class PluginAiJobRunner:
    """One runner per runtime: task registry, batch pool, cancellation and startup recovery."""

    def __init__(self, rt: Any) -> None:
        self.rt = rt
        self._runs: dict[tuple[str, str], _JobRun] = {}
        self._recovered = False
        # 被取消的批次任务旁路跑的终态上报：事件循环对任务只持弱引用，这里留强引用直到结束。
        self._settlements: set[asyncio.Task[Any]] = set()

    # ---------- manifest / scope ----------

    def _entry(self, plugin_id: str) -> Any | None:
        return next(
            (entry for entry in (self.rt.host.entries if self.rt.host else []) if entry.id == plugin_id),
            None,
        )

    def spec(self, plugin_id: str) -> Any | None:
        entry = self._entry(plugin_id)
        manifest = getattr(entry, "manifest", None)
        spec = getattr(manifest, "ai_jobs", None)
        if spec is None or str(getattr(spec, "driver", "page")) != "server":
            return None
        return spec

    def _driver_id(self) -> str:
        return f"runner-{uuid.uuid4().hex[:16]}"

    # ---------- public operations ----------

    def ensure(
        self,
        *,
        plugin_id: str,
        job_id: str,
        tenant_id: str,
        project_id: str,
        project_version_id: str,
        owner_id: str,
        owner_display_name: str,
        language: str = "zh",
    ) -> None:
        """Start driving a job unless a runner already owns it (idempotent, no await)."""
        if self.spec(plugin_id) is None:
            return
        key = (plugin_id, str(job_id))
        current = self._runs.get(key)
        if current is not None and current.task is not None and not current.task.done():
            return
        scope = AiJobScope(
            plugin_id=plugin_id,
            job_id=str(job_id),
            tenant_id=tenant_id,
            project_id=project_id,
            project_version_id=project_version_id,
            owner_id=owner_id,
            owner_display_name=owner_display_name,
            language="en" if str(language).lower() == "en" else "zh",
            driver_id=self._driver_id(),
        )
        run = _JobRun(lane=enclosing_turn_lane() or TURN_LANE_BACKGROUND)
        self._runs[key] = run
        run.task = asyncio.create_task(self._run(scope, run), name=f"plugin-ai-job:{job_id}")

    def cancel(self, plugin_id: str, job_id: str) -> None:
        """Ask a running job to stop now; the runner still applies the completed batches."""
        run = self._runs.get((plugin_id, str(job_id)))
        if run is None:
            return
        run.stop.set()
        # Cancelling the batch tasks interrupts the in-flight turn (run_turn / the AgentScope
        # session is closed by the turn's own finally), which is enough to stop the model call.
        for task in list(run.batch_tasks):
            task.cancel()

    def chat_sessions(self, plugin_id: str, job_id: str) -> list[dict[str, Any]]:
        """The system chat sessions a live run has recorded for ``job_id``, in batch order.

        Only meaningful while this runner drives the job: the registry entry goes away with the
        run, so a settled job reports nothing (the page opens the conversation when the job starts).
        """
        run = self._runs.get((plugin_id, str(job_id)))
        if run is None or not run.chat_sessions:
            return []
        return [
            {"batchIndex": index, "sessionId": session_id}
            for index, session_id in sorted(run.chat_sessions.items())
        ]

    async def shutdown(self) -> None:
        runs = list(self._runs.values())
        for run in runs:
            run.stop.set()
            if run.task is not None:
                run.task.cancel()
        for run in runs:
            if run.task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(run.task), timeout=2.0)
                except Exception:  # noqa: BLE001 - shutdown must not hang on a stuck turn
                    pass
        self._runs.clear()
        for task in list(self._settlements):
            task.cancel()

    async def recover(self) -> None:
        """Startup sweep: resume jobs left unfinished by a previous process."""
        if self._recovered:
            return
        self._recovered = True
        for entry in list(self.rt.host.entries if self.rt.host else []):
            plugin_id = str(getattr(entry, "id", "") or "")
            spec = self.spec(plugin_id)
            if spec is None:
                continue
            try:
                result = await self._invoke_raw(
                    plugin_id,
                    str(spec.list_pending),
                    {"allTenants": True},
                    tenant="t-1",
                )
            except Exception as exc:  # noqa: BLE001 - one plugin must not block the sweep
                logger.warning("插件 AI 任务恢复跳过 %s：%s", plugin_id, exc)
                continue
            for row in result.get("jobs") or []:
                if not isinstance(row, dict):
                    continue
                job_id = str(row.get("id") or "")
                if not job_id:
                    continue
                self.ensure(
                    plugin_id=plugin_id,
                    job_id=job_id,
                    tenant_id=str(row.get("tenantId") or "t-1"),
                    project_id=str(row.get("projectId") or ""),
                    project_version_id=str(row.get("projectVersionId") or ""),
                    owner_id=str(row.get("ownerId") or ""),
                    owner_display_name=self._display_name(str(row.get("ownerId") or "")),
                    language=str(row.get("language") or "zh"),
                )

    # ---------- action hook (called by the plugin invoke route) ----------

    def on_plugin_action(
        self,
        *,
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        result: Any,
        tenant_id: str,
        user_id: str,
        project_id: str,
    ) -> None:
        spec = self.spec(plugin_id)
        if spec is None or not isinstance(result, dict):
            return
        norm = str(action or "").strip().strip("/").lower()
        job = result.get("job") if isinstance(result.get("job"), dict) else None
        if norm == str(spec.status).lower():
            # Safety net for a runner that died without settling (process crash, worker restart):
            # the next page poll re-drives the job. Idempotent while a runner is alive. Only the
            # server-driven page opts in; a legacy page polling its own job is left alone.
            job_status = str((job or {}).get("status") or "")
            needs_drive = job_status == "running" or (
                job_status in ("done", "partial", "cancelled")
                and not bool((job or {}).get("applied"))
                and not str((job or {}).get("applyError") or "")
            )
            if str(payload.get("driver") or "") == "server" and needs_drive:
                job_id = str((job or {}).get("id") or "")
                if job_id:
                    self.ensure(
                        plugin_id=plugin_id,
                        job_id=job_id,
                        tenant_id=tenant_id,
                        project_id=project_id,
                        project_version_id=str(payload.get("projectVersionId") or ""),
                        owner_id=user_id,
                        owner_display_name=self._display_name(user_id),
                        language=str((job or {}).get("language") or payload.get("language") or "zh"),
                    )
            return
        # The page opts in explicitly; anything else keeps the legacy page-driven contract.
        if str(payload.get("driver") or "") != "server":
            return
        if norm in {str(spec.start).lower(), str(spec.resume).lower()}:
            job_id = str((job or {}).get("id") or "")
            if job_id:
                self.ensure(
                    plugin_id=plugin_id,
                    job_id=job_id,
                    tenant_id=tenant_id,
                    project_id=project_id,
                    project_version_id=str(payload.get("projectVersionId") or ""),
                    owner_id=user_id,
                    owner_display_name=self._display_name(user_id),
                    language=str((job or {}).get("language") or payload.get("language") or "zh"),
                )
        elif norm == str(spec.cancel).lower():
            job_id = str(payload.get("jobId") or (job or {}).get("id") or "")
            if not job_id:
                return
            self.cancel(plugin_id, job_id)
            # No live runner (e.g. a job left interrupted by a previous process): start one so the
            # already completed batches still reach the case list before the page moves on.
            self.ensure(
                plugin_id=plugin_id,
                job_id=job_id,
                tenant_id=tenant_id,
                project_id=project_id,
                project_version_id=str(payload.get("projectVersionId") or ""),
                owner_id=user_id,
                owner_display_name=self._display_name(user_id),
                language=str((job or {}).get("language") or payload.get("language") or "zh"),
            )

    # ---------- worker calls ----------

    def _display_name(self, user_id: str) -> str:
        try:
            record = self.rt.core.identity._users.get(user_id)
        except Exception:  # noqa: BLE001 - display name is cosmetic
            record = None
        if isinstance(record, dict):
            name = str(record.get("displayName") or "").strip()
            if name:
                return name
        return user_id or "admin"

    def _t1_client(self, plugin_id: str) -> Any:
        contribution = next(
            (
                c
                for c in (self.rt.host.contributions if self.rt.host else [])
                if c.plugin_id == plugin_id and c.point == "t1.client" and c.value is not None
            ),
            None,
        )
        if contribution is None:
            raise ServiceError(
                "plugin_not_active", f"插件 {plugin_id!r} 后端工作进程不可用。", http_status=503
            )
        return contribution.value

    async def _invoke_raw(
        self,
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        *,
        tenant: str,
        timeout: float = _WORKER_TIMEOUT,
    ) -> dict[str, Any]:
        client = self._t1_client(plugin_id)
        try:
            result = await client.invoke(action, dict(payload), tenant=tenant, timeout=timeout)
        except ServiceError:
            raise
        except Exception as exc:  # noqa: BLE001 - kernel/rpc transport errors are retryable
            raise ServiceError(
                "plugin_worker_unavailable", str(exc) or "插件工作进程调用失败。", http_status=502
            ) from exc
        if isinstance(result, dict) and result.get("ok") is False:
            raise ServiceError(
                str(result.get("code") or "plugin_action_failed"),
                str(result.get("message") or ""),
                http_status=502,
            )
        return result if isinstance(result, dict) else {}

    async def _invoke(
        self,
        scope: AiJobScope,
        action: str,
        payload: dict[str, Any],
        *,
        with_test_accounts: bool = False,
    ) -> dict[str, Any]:
        limits = await self.rt._resolve_t1_ai_limits(scope.tenant_id, scope.project_id)
        host_ctx: dict[str, Any] = {
            "tenantId": scope.tenant_id,
            "projectId": scope.project_id,
            "userId": scope.owner_id,
            "userDisplayName": scope.owner_display_name,
            "aiLimits": {
                "contextWindowTokens": limits.context_window_tokens,
                "maxPromptChars": limits.max_prompt_chars,
                "maxSystemChars": limits.max_system_chars,
                "maxOutputTokens": limits.max_output_tokens,
                "concurrency": limits.concurrency,
            },
        }
        if with_test_accounts:
            accounts = await self._environment_test_accounts(scope)
            if accounts:
                host_ctx["environmentTestAccounts"] = accounts
        body = {
            **payload,
            "projectVersionId": scope.project_version_id,
            "language": scope.language,
            "driverId": scope.driver_id,
            "_host": host_ctx,
        }
        return await self._invoke_raw(scope.plugin_id, action, body, tenant=scope.tenant_id)

    async def _environment_test_accounts(self, scope: AiJobScope) -> list[dict[str, Any]]:
        """Generation prompts may carry the project's environment test accounts (docs/PROJECT-CONFIG.md §15).

        只给声明了 ``environment:read`` 的项目级插件（清单这份可信声明，与 ``_host.environment``
        同一门）；环境数据源不存在（裁剪过的运行时 / 测试桩）或取数失败时跳过注入，不阻塞生成——
        账号只是可选的生成上下文，不是执行凭据。
        """
        manifest = getattr(self._entry(scope.plugin_id), "manifest", None)
        if not _plugin_wants_environment(manifest):
            return []
        config = getattr(getattr(self.rt.core, "project_config", None), "describe_environments_for_ai", None)
        if not callable(config):
            logger.debug(
                "AI 任务 %s 跳过环境测试账号注入：运行时没有环境数据源", scope.job_id
            )
            return []
        try:
            summary = await config(scope.tenant_id, scope.project_id)
        except ServiceError:
            logger.debug(
                "AI 任务 %s 跳过环境测试账号注入：项目环境数据当前不可用", scope.job_id
            )
            return []
        items = summary.get("items") if isinstance(summary.get("items"), list) else []
        out: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            accounts = item.get("testAccounts")
            if not isinstance(accounts, list) or not accounts:
                continue
            out.append(
                {
                    "environmentId": str(item.get("id") or ""),
                    "environmentName": str(item.get("name") or ""),
                    "isDefault": bool(item.get("isDefault")),
                    "accounts": [entry for entry in accounts if isinstance(entry, dict)],
                }
            )
        return out

    # ---------- job loop ----------

    def _identity_context(self, scope: AiJobScope) -> RequestIdentityContext:
        try:
            record = self.rt.core.identity._users.get(scope.owner_id)
        except Exception:  # noqa: BLE001 - fall back to a minimal identity
            record = None
        record = record if isinstance(record, dict) else {}
        return RequestIdentityContext(
            user_id=scope.owner_id,
            tenant_id=scope.tenant_id,
            role=str(record.get("role") or "member"),
            display_name=scope.owner_display_name,
            email=str(record.get("email") or ""),
            org_id=str(record.get("orgId") or ""),
        )

    async def _run(self, scope: AiJobScope, run: _JobRun) -> None:
        token = bind_request_context(self._identity_context(scope))
        heartbeat: asyncio.Task[Any] | None = None
        try:
            spec = self.spec(scope.plugin_id)
            if spec is None:
                return
            # The job was created through the HTTP gate; re-check at drive time so a revoked
            # project membership / read-only policy also stops the background run. Mark the job
            # interrupted: leaving it running would make every page poll restart a runner that
            # fails the same check, and the UI would sit on "generating" forever.
            try:
                await self.rt.check_project_plugin_access_async(
                    scope.plugin_id, method="POST", project_id=scope.project_id
                )
            except ServiceError:
                await self._interrupt(scope, spec, reason=self._interrupt_reason(scope, "access"))
                return
            # The worker is reached through the T1 client (no HTTP action-permission gate), so
            # the runner must enforce the declared permission itself: a viewer must not save
            # cases, whichever way the job writes them.
            if not self._write_allowed(scope.plugin_id, spec):
                await self._interrupt(scope, spec, reason=self._interrupt_reason(scope, "write"))
                return
            heartbeat = asyncio.create_task(self._heartbeat(scope, run))
            await self._drive(scope, run)
        except asyncio.CancelledError:
            raise
        except ServiceError as exc:
            logger.info("插件 AI 任务 %s 停止：%s", scope.job_id, exc.message)
            await self._abandon(scope, run)
        except Exception:  # noqa: BLE001 - a job failure must never kill the runtime task silently
            logger.exception("插件 AI 任务 %s 异常退出", scope.job_id)
            await self._abandon(scope, run)
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                try:
                    await heartbeat
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            reset_request_context(token)
            key = (scope.plugin_id, scope.job_id)
            if self._runs.get(key) is run:
                self._runs.pop(key, None)

    def _apply_allowed(self, plugin_id: str, spec: Any) -> bool:
        entry = self._entry(plugin_id)
        entry_spec = getattr(getattr(entry, "manifest", None), "entry", None)
        declared = getattr(entry_spec, "action_permissions", None) or {}
        normalized = {
            str(key).strip().strip("/").lower(): str(value).strip()
            for key, value in declared.items()
            if str(value).strip()
        }
        permission = normalized.get(str(spec.apply).lower())
        if not permission:
            return False
        return bool(self.rt.allowed(permission))

    def _write_allowed(self, plugin_id: str, spec: Any) -> bool:
        """Does the owner hold what the job needs to write the plugin's data?

        JSON mode writes through `apply`; tool mode through the tools it declares, each checked
        for its own action's permission.
        """
        if getattr(spec, "tools", None):
            manifest = getattr(self._entry(plugin_id), "manifest", None)
            return job_tools_allowed(self.rt, caller_manifest=manifest, spec=spec)
        return self._apply_allowed(plugin_id, spec)

    # WHTEST-2348: the interrupted job's batches carry a human-readable pause reason so the page
    # can show why the job stopped instead of a bare "interrupted" state.
    _INTERRUPT_REASONS = {
        "access": {
            "zh": "项目访问校验未通过（插件停用、项目只读或已不在成员名单），生成任务已暂停。",
            "en": "Project access check failed (plugin disabled, read-only project or no longer "
            "a member); generation paused.",
        },
        "write": {
            "zh": "当前账号缺少用例写入权限，生成任务已暂停。",
            "en": "The job owner lacks case write permission; generation paused.",
        },
        "driver": {
            "zh": "生成任务执行中断（插件工作进程暂不可用），任务已暂停，可点击「继续生成」。",
            "en": "Generation was interrupted because the plugin worker is unavailable; "
            "the job is paused, click Continue to resume.",
        },
        "report": {
            "zh": "有批次的结束状态未能记录，生成任务已暂停，可点击「继续生成」。",
            "en": "The outcome of some batches could not be recorded; generation is paused, "
            "click Continue to resume.",
        },
    }

    def _interrupt_reason(self, scope: AiJobScope, kind: str) -> str:
        text = self._INTERRUPT_REASONS.get(kind) or self._INTERRUPT_REASONS["access"]
        return str(text.get(scope.language) or text["zh"])

    async def _interrupt(self, scope: AiJobScope, spec: Any, *, reason: str = "") -> None:
        """Mark an undrivable job (e.g. the owner lost write access) interrupted for the page."""
        try:
            await self._invoke(
                scope,
                str(spec.interrupt),
                {"jobId": scope.job_id, "staleSeconds": 0, "reason": str(reason or "")},
            )
        except ServiceError:
            return

    async def _abandon(self, scope: AiJobScope, run: _JobRun) -> None:
        """执行器带不动这个任务了（worker 一直不可用、驱动异常）：退出前把任务标成已中断。

        留着 running 没有任何东西会再驱动它，页面就一直显示「生成中」；已中断带原因与「继续生成」。
        页面取消 / 关停（stop 已置位）不是失联：任务自有归宿（已取消 / 重启后恢复），不碰。
        worker 仍然不可达时中断也写不进去（只告警），页面轮询发现没有执行器会重新拉起。
        """
        if run.stop.is_set():
            return
        spec = self.spec(scope.plugin_id)
        if spec is None:
            return
        try:
            await self._interrupt(scope, spec, reason=self._interrupt_reason(scope, "driver"))
        except Exception:  # noqa: BLE001 - 放弃任务时的兜底动作，失败只告警，不能再抛
            logger.warning("插件 AI 任务 %s 中断登记失败（任务行留在 running）", scope.job_id, exc_info=True)

    async def _heartbeat(self, scope: AiJobScope, run: _JobRun) -> None:
        spec = self.spec(scope.plugin_id)
        if spec is None:
            return
        while not run.stop.is_set():
            try:
                await asyncio.wait_for(run.stop.wait(), timeout=HEARTBEAT_SECONDS)
                return
            except TimeoutError:
                pass
            if run.stop.is_set():
                return
            try:
                await self._invoke(scope, str(spec.heartbeat), {"jobId": scope.job_id})
            except ServiceError as exc:
                if exc.code in _TERMINAL_JOB_ERRORS:
                    return
                # A transient failure (worker restart, timeout) must not stop every later beat:
                # keep the job's updated_at fresh for pages on the legacy interrupt threshold.
                logger.warning("插件 AI 任务 %s 心跳失败：%s", scope.job_id, exc.message)
            except Exception as exc:  # noqa: BLE001 - keep beating on unexpected transport errors
                logger.warning("插件 AI 任务 %s 心跳异常：%s", scope.job_id, exc)

    async def _drive(self, scope: AiJobScope, run: _JobRun) -> None:
        spec = self.spec(scope.plugin_id)
        if spec is None:
            return
        try:
            await self._call_worker(
                scope,
                run,
                "接管任务",
                lambda: self._invoke(
                    scope, str(spec.resume), {"jobId": scope.job_id, "driverId": scope.driver_id}
                ),
            )
        except ServiceError as exc:
            if exc.code in ("job_cancelled", "job_not_found", "job_superseded"):
                await self._settle(scope, spec, run)
                return
            raise
        state = await self._state(scope, spec, run)
        if state is None:
            return

        while not run.stop.is_set():
            status = str(state.get("status") or "")
            if status in ("done", "partial", "cancelled", "interrupted"):
                break
            pending = [
                int(batch.get("index"))
                for batch in state.get("batches") or []
                if isinstance(batch, dict)
                and str(batch.get("status")) == "pending"
                and int(batch.get("index")) not in run.gave_up
            ]
            if not pending:
                break
            # 批次池并发跟随平台唯一的并发旋钮：模型池配置的 `concurrency`（插件 worker 经
            # `_host.aiLimits.concurrency` 下发，缺省 8）。这里只做防呆 clamp，真实上限由
            # 模型闸（ModelConcurrencyLimiter）按同一配置兜底，批次不会绕过它。
            concurrency = max(
                1,
                min(
                    int(state.get("concurrency") or _DEFAULT_AI_CONCURRENCY),
                    _MAX_AI_CONCURRENCY,
                ),
            )
            semaphore = asyncio.Semaphore(concurrency)
            tasks = [
                asyncio.create_task(
                    self._run_batch(scope, spec, index, run, semaphore),
                    name=f"plugin-ai-batch:{scope.job_id}:{index}",
                )
                for index in pending
            ]
            run.batch_tasks.update(tasks)
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                run.batch_tasks.difference_update(tasks)
            if run.stop.is_set():
                break
            state = await self._state(scope, spec, run)
            if state is None:
                return

        if run.gave_up and not run.stop.is_set():
            # 有批次的终态没能记录：任务收敛不了（它们在 worker 里仍是 pending）。标成已中断交给
            # 用户——「继续生成」会把它们重排。页面取消 / 关停不走这里：照常收尾落库。
            await self._interrupt(scope, spec, reason=self._interrupt_reason(scope, "report"))
            return
        await self._settle(scope, spec, run)

    async def _run_batch(
        self,
        scope: AiJobScope,
        spec: Any,
        index: int,
        run: _JobRun,
        semaphore: asyncio.Semaphore,
    ) -> None:
        """Drive one batch; a cancellation that the runner did not ask for still settles the batch.

        页面取消 / 关停 / 任务终态错误都先置 ``run.stop`` 再取消批次任务，那种取消原样传播（任务行
        已是取消态，或重启后恢复）。不是执行器取消的取消来自回合层——对话面板停止后台回合后回合
        任务以「被取消」收场等：批次必须落一个终态，否则任务行停在生成中，驱动循环还会把这条被
        用户停掉的批次重新拉起来再生成一遍。
        """
        try:
            await self._attempt_batch(scope, spec, index, run, semaphore)
        except asyncio.CancelledError:
            if run.stop.is_set():
                raise
            current = asyncio.current_task()
            await self._settle_after_cancel(
                self._fail_batch(scope, spec, index, run, _TURN_STOPPED_MESSAGE)
            )
            if current is not None and current.cancelling():
                raise

    async def _attempt_batch(
        self,
        scope: AiJobScope,
        spec: Any,
        index: int,
        run: _JobRun,
        semaphore: asyncio.Semaphore,
    ) -> None:
        async with semaphore:
            if run.stop.is_set():
                return
            tool_mode = bool(getattr(spec, "tools", None))
            for attempt in range(_MAX_ATTEMPTS):
                # 冷却先行（含首次尝试）：别的批次刚撞过速率限制时，本批次不要紧接着往上挤。
                await self._wait_cooldown(run)
                if run.stop.is_set():
                    return
                try:
                    prep = await self._invoke(
                        scope,
                        str(spec.prepare),
                        {"jobId": scope.job_id, "batchIndex": index},
                        # 只有拼提示词这一步要测试账号（登录 / 权限类用例的测试数据）；
                        # 其余 worker 调用不注入，账号不随簿记调用扩散。
                        with_test_accounts=True,
                    )
                    body = {
                        "prompt": str(prep.get("prompt") or ""),
                        "systemPrompt": str(prep.get("systemPrompt") or ""),
                        "sessionTitle": str(prep.get("chatTitle") or ""),
                        "userMessage": str(prep.get("userMessage") or ""),
                        "enablePluginReadTools": True,
                        "recordToChat": True,
                    }
                    # 任务指定的执行环境（插件 prepare 响应带回）：放进 body 让回合准备把
                    # 它解析成 `_host.environment`，本轮 aiTool 的自测执行用这个环境。
                    environment_id = str(prep.get("environmentId") or "").strip()
                    if environment_id:
                        body["environmentId"] = environment_id
                    setup = await prepare_plugin_ai_turn(
                        self.rt,
                        plugin_id=scope.plugin_id,
                        tenant_id=scope.tenant_id,
                        user_id=scope.owner_id,
                        project_id=scope.project_id,
                        body=body,
                        # The job is bound to an explicit project: its private model pool applies.
                        model_project_id=scope.project_id or None,
                        # Tool mode only; None keeps the JSON-mode turn exactly as it was.
                        ai_job=spec if tool_mode else None,
                        job_context=(
                            {"jobId": scope.job_id, "batchIndex": index, "driverId": scope.driver_id}
                            if tool_mode
                            else None
                        ),
                    )
                    # The turn goes through the shared chat turn hub so the AI conversation page
                    # marks it in progress, can resume-subscribe to its stream and can stop it
                    # like any other chat turn; being stopped surfaces as `plugin_ai_turn_stopped`
                    # (not transient: a stopped turn must not auto-retry against the user's intent).
                    with turn_lane(run.lane):
                        result = await run_plugin_ai_turn(
                            self.rt,
                            setup,
                            turn_hub=get_chat_turn_hub(self.rt),
                            # The session id is handed over the moment the turn is registered in the
                            # hub (never before: the page would open a conversation with nothing running
                            # in it), so the job view can carry it to the plugin page.
                            on_turn_started=partial(self._note_chat_session, run, index),
                        )
                    if tool_mode:
                        # The model's tool calls already wrote the data (filed under this batch
                        # through `_host.aiJob`); there is nothing to parse or apply, the plugin
                        # only needs to hear that the batch's turn is over. The closing text
                        # rides along as `content` (optional for the plugin) so the result page
                        # can show the model's own summary.
                        await self._invoke(
                            scope,
                            str(spec.fail),
                            {
                                "jobId": scope.job_id,
                                "batchIndex": index,
                                "driverId": scope.driver_id,
                                "status": "done",
                                "content": str(result.get("text") or ""),
                            },
                        )
                        return
                    await self._invoke(
                        scope,
                        str(spec.parse),
                        {
                            "jobId": scope.job_id,
                            "batchIndex": index,
                            "driverId": scope.driver_id,
                            "content": str(result.get("text") or ""),
                        },
                    )
                    return
                except asyncio.CancelledError:
                    raise
                except ServiceError as exc:
                    self._note_rate_limit(run, exc.message or exc.code)
                    if exc.code in _TERMINAL_JOB_ERRORS:
                        self._stop_run(run)
                        return
                    if attempt + 1 < _MAX_ATTEMPTS and self._is_transient(exc):
                        # 自动重试前清掉这次失败尝试留下的对话会话：每个条目只应保留一条
                        # 生成会话（最终成功或最终失败），否则重试会把半截/失败记录留成多余会话。
                        await self._discard_failed_attempt(scope, index, run, exc)
                        await self._sleep(run, _RETRY_DELAYS[attempt])
                        if run.stop.is_set():
                            return
                        continue
                    logger.info(
                        "AI 任务批次 %s/%s 以 %s 收口（%s）",
                        scope.job_id,
                        index,
                        exc.code,
                        exc.message,
                    )
                    await self._fail_batch(scope, spec, index, run, exc.message or exc.code)
                    return
                except Exception as exc:  # noqa: BLE001 - unknown failures fail this batch only
                    self._note_rate_limit(run, str(exc) or type(exc).__name__)
                    if attempt + 1 < _MAX_ATTEMPTS:
                        await self._discard_failed_attempt(scope, index, run, exc)
                        await self._sleep(run, _RETRY_DELAYS[attempt])
                        if run.stop.is_set():
                            return
                        continue
                    await self._fail_batch(
                        scope, spec, index, run, str(exc) or type(exc).__name__
                    )
                    return

    async def _fail_batch(
        self, scope: AiJobScope, spec: Any, index: int, run: _JobRun, message: str
    ) -> None:
        """批次以失败收口：终态记不进去（worker 明确拒绝）时登记为放弃，由驱动循环标成已中断。"""
        if not await self._report_failure(scope, spec, index, run, message):
            run.gave_up.add(index)

    async def _settle_after_cancel(self, settlement: Coroutine[Any, Any, None]) -> None:
        """在被取消的批次任务里把收口跑完：收口放旁路任务，收尾期间的再次取消打不断它。"""
        task = asyncio.ensure_future(settlement)
        self._settlements.add(task)
        task.add_done_callback(self._settlements.discard)
        while True:
            try:
                await asyncio.shield(task)
                return
            except asyncio.CancelledError:
                if task.done():
                    return
            except Exception:  # noqa: BLE001 - 收口失败只记日志（见 _report_failure / _interrupt）
                return

    @staticmethod
    def _note_chat_session(run: _JobRun, index: int, session_id: str) -> None:
        clean = str(session_id or "").strip()
        if clean:
            run.chat_sessions[index] = clean

    async def _discard_failed_attempt(
        self,
        scope: AiJobScope,
        index: int,
        run: _JobRun,
        exc: BaseException,
    ) -> None:
        """Before a retry: forget and delete the session the failed attempt recorded.

        The registry entry goes first so the job view never advertises a session that is being
        deleted; the next attempt registers its own session through ``on_turn_started``.
        """
        run.chat_sessions.pop(index, None)
        await self._discard_failed_chat_session(scope, exc)

    async def _discard_failed_chat_session(self, scope: AiJobScope, exc: BaseException) -> None:
        """Remove the chat session an attempt just recorded before retrying the same batch."""
        session_id = str(getattr(exc, "chat_session_id", "") or "").strip()
        if not session_id:
            return
        chat = getattr(getattr(self.rt, "core", None), "chat", None)
        if chat is None:
            return
        try:
            deleter = getattr(chat, "delete_session_async", None)
            if callable(deleter):
                await deleter(
                    session_id, owner_user_id=scope.owner_id, tenant_id=scope.tenant_id
                )
            else:
                remover = getattr(chat, "delete_session", None)
                if not callable(remover):
                    return
                result = remover(
                    session_id, owner_user_id=scope.owner_id, tenant_id=scope.tenant_id
                )
                if hasattr(result, "__await__"):
                    await result
        except ServiceError as cleanup_exc:
            if cleanup_exc.code != "session_not_found":
                logger.warning(
                    "插件 AI 任务 %s 清理失败尝试会话 %s 失败：%s",
                    scope.job_id,
                    session_id,
                    cleanup_exc.message,
                )
            return
        except Exception as cleanup_exc:  # noqa: BLE001 - cleanup must not break the retry
            logger.warning(
                "插件 AI 任务 %s 清理失败尝试会话 %s 异常：%s",
                scope.job_id,
                session_id,
                type(cleanup_exc).__name__,
            )

    @staticmethod
    def _note_rate_limit(run: _JobRun, message: str) -> None:
        """Extend the pool-wide cooldown when a failure looks like an upstream rate limit."""
        text = str(message or "").strip().lower()
        if not text or not any(marker in text for marker in _RATE_LIMIT_MESSAGE_MARKERS):
            return
        run.cooldown_until = max(
            run.cooldown_until,
            asyncio.get_running_loop().time() + _RATE_LIMIT_COOLDOWN_SECONDS,
        )

    @staticmethod
    async def _wait_cooldown(run: _JobRun) -> None:
        """Defer until the pool's rate-limit cooldown clears (cancellable via run.stop).

        The wait is chunked so a cooldown extended by another batch's later failure is picked up
        on the next poll instead of sleeping straight through the old deadline.
        """
        while not run.stop.is_set():
            remaining = run.cooldown_until - asyncio.get_running_loop().time()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(
                    run.stop.wait(), timeout=min(remaining, _COOLDOWN_POLL_SECONDS)
                )
            except TimeoutError:
                continue

    @staticmethod
    def _stop_run(run: _JobRun) -> None:
        run.stop.set()
        current = asyncio.current_task()
        for task in list(run.batch_tasks):
            if task is not current:
                task.cancel()

    @staticmethod
    def _is_transient(exc: ServiceError) -> bool:
        if exc.code in _TERMINAL_JOB_ERRORS or exc.code in _PERMANENT_JOB_ERRORS:
            return False
        if exc.code in _TRANSIENT_JOB_ERRORS:
            return True
        # Transport / kernel failures have no stable code here; treat them as transient too.
        return exc.http_status in (429, 502, 503, 504)

    @staticmethod
    async def _sleep(run: _JobRun, seconds: float) -> None:
        try:
            await asyncio.wait_for(run.stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _report_failure(
        self,
        scope: AiJobScope,
        spec: Any,
        index: int,
        run: _JobRun,
        message: str,
    ) -> bool:
        """Record a failed batch in the job.

        True = 记下了，或任务已取消 / 被接管（无需再记）；False = 重试用尽 / worker 明确拒绝，
        调用方据此把批次登记为放弃。应答丢失、worker 重载这类瞬态失败在这里退避重试：这条上报
        丢了，被用户停止的批次会在之后被重新拉起时再生成一遍；同任务其它在途的批次也不该因此
        被连带取消（它们各自的回合还在跑）。
        """
        payload = {
            "jobId": scope.job_id,
            "batchIndex": index,
            "status": "failed",
            "error": str(message or "")[:500],
            "driverId": scope.driver_id,
        }
        attempts = len(_REPORT_RETRY_DELAYS) + 1
        for attempt in range(attempts):
            try:
                await self._invoke(scope, str(spec.fail), payload)
                return True
            except ServiceError as exc:
                if exc.code in _TERMINAL_JOB_ERRORS:
                    self._stop_run(run)
                    return True
                if not self._is_transient(exc):
                    logger.warning(
                        "插件 AI 任务 %s 上报批次失败被拒绝：%s", scope.job_id, exc.message
                    )
                    return False
                logger.warning(
                    "插件 AI 任务 %s 上报批次失败未成功（%s），稍后重试", scope.job_id, exc.code
                )
            except Exception as exc:  # noqa: BLE001 - 传输层未知失败同样按瞬态重试
                logger.warning("插件 AI 任务 %s 上报批次失败异常，稍后重试：%s", scope.job_id, exc)
            # 页面取消 / 关停：任务自有归宿（已取消 / 重启后恢复），不再重试。
            if run.stop.is_set():
                return True
            if attempt + 1 < attempts:
                await self._sleep(run, _REPORT_RETRY_DELAYS[attempt])
        logger.warning(
            "插件 AI 任务 %s 批次 %s 的失败状态未能记录：%s", scope.job_id, index, str(message)[:200]
        )
        return False

    async def _call_worker(
        self,
        scope: AiJobScope,
        run: _JobRun,
        label: str,
        call: Callable[[], Awaitable[dict[str, Any]]],
        *,
        delays: tuple[float, ...] | None = None,
    ) -> dict[str, Any]:
        """驱动循环里的 worker 调用：瞬态失败（worker 重载 / 重启 / 传输错误）按退避重试。

        永久错误与重试用尽原样上抛，由 `_run` 把任务标成已中断——执行器不能带着一个还显示
        「生成中」的任务悄悄退出。
        """
        backoff = _STATE_RETRY_DELAYS if delays is None else delays
        attempts = len(backoff) + 1
        for attempt in range(attempts):
            try:
                return await call()
            except ServiceError as exc:
                if (
                    exc.code in _TERMINAL_JOB_ERRORS
                    or not self._is_transient(exc)
                    or attempt + 1 >= attempts
                ):
                    raise
                logger.warning(
                    "插件 AI 任务 %s%s失败（%s），稍后重试", scope.job_id, label, exc.code
                )
                if run.stop.is_set():
                    raise
                await self._sleep(run, backoff[attempt])
        raise ServiceError("plugin_worker_unavailable", "插件工作进程调用失败。", http_status=503)

    # ---------- settle / apply ----------

    async def _state(
        self, scope: AiJobScope, spec: Any, run: _JobRun
    ) -> dict[str, Any] | None:
        view = await self._call_worker(
            scope,
            run,
            "读取任务状态",
            lambda: self._invoke(scope, str(spec.state), {"jobId": scope.job_id}),
        )
        job = view.get("job")
        return job if isinstance(job, dict) else None

    async def _settle(self, scope: AiJobScope, spec: Any, run: _JobRun) -> None:
        state = await self._state(scope, spec, run)
        if state is None:
            return
        status = str(state.get("status") or "")
        logger.info(
            "AI 任务 %s 驱动循环收尾：状态=%s，放弃批次=%s",
            scope.job_id,
            status or "unknown",
            sorted(run.gave_up) or "无",
        )
        if status not in ("done", "partial", "cancelled", "interrupted"):
            return
        if bool(state.get("applied")) or str(state.get("applyError") or ""):
            return
        # The compact state has no items; fetch the full view only for the apply step.
        view = await self._call_worker(
            scope, run, "读取任务视图", lambda: self._invoke(scope, str(spec.status), {})
        )
        job = view.get("job") if isinstance(view.get("job"), dict) else None
        if job is None:
            return
        if getattr(spec, "tools", None):
            # Tool mode has no apply step: every record a tool wrote is already in the plugin's
            # data, whatever became of its batch afterwards (a cancelled turn keeps what its
            # earlier tool calls saved). `progress.itemCount` is the full count, never trimmed.
            # An interrupted job that wrote nothing stays unapplied, as in JSON mode: the page
            # offers "continue" instead of a result.
            progress = job.get("progress")
            raw_count = progress.get("itemCount") if isinstance(progress, dict) else None
            if isinstance(raw_count, bool) or not isinstance(raw_count, (int, float)):
                count = 0
            else:
                count = max(0, int(raw_count))
            if status == "interrupted" and not count:
                return
            # A job created before this plugin declared `aiJobs.tools` can settle here with JSON
            # drafts that only the removed apply step could have saved: tool records carry
            # `saved`, those drafts do not. Marking the job applied would show "saved N" over an
            # empty case list and lose the drafts silently (WHTEST-1443). The worker reports the
            # split with the compact state (computed before any response trimming), so the runner
            # keeps such a job unapplied with an explicit error for the page instead.
            saved_raw = state.get("savedCount")
            if (
                isinstance(saved_raw, (int, float))
                and not isinstance(saved_raw, bool)
                and count > (saved := max(0, int(saved_raw)))
            ):
                await self._mark_applied(
                    scope,
                    spec,
                    applied=False,
                    count=saved,
                    error=_LEGACY_DRAFTS_ERROR.get(scope.language, _LEGACY_DRAFTS_ERROR["zh"]),
                )
                return
            await self._mark_applied(scope, spec, applied=True, count=count)
            return
        items = [item for item in (job.get("items") or []) if isinstance(item, dict)]
        if status not in ("done", "partial", "cancelled") and not items:
            return
        # `_apply` also handles zero items: a job whose batches all failed / produced nothing is
        # settled (applied, count 0) instead of leaving the page on "saving" forever.
        await self._apply(scope, spec, job)

    async def _apply(self, scope: AiJobScope, spec: Any, job: dict[str, Any]) -> None:
        items = [item for item in (job.get("items") or []) if isinstance(item, dict)]
        if not items:
            await self._mark_applied(scope, spec, applied=True, count=0)
            return
        created = 0
        try:
            for start in range(0, len(items), _APPLY_CHUNK):
                result = await self._invoke(
                    scope, str(spec.apply), {"items": items[start : start + _APPLY_CHUNK]}
                )
                raw = result.get("createdCount")
                if raw is None:
                    raw = len(result.get("created") or [])
                created += max(0, int(raw))
        except ServiceError as exc:
            if exc.code in _TERMINAL_JOB_ERRORS:
                return
            await self._mark_applied(
                scope, spec, applied=False, count=created, error=exc.message or exc.code
            )
            return
        except Exception as exc:  # noqa: BLE001 - surface the reason instead of silently keeping the job
            await self._mark_applied(scope, spec, applied=False, count=created, error=str(exc))
            return
        await self._mark_applied(scope, spec, applied=True, count=created)

    async def _mark_applied(
        self,
        scope: AiJobScope,
        spec: Any,
        *,
        applied: bool,
        count: int,
        error: str = "",
    ) -> None:
        try:
            await self._invoke(
                scope,
                str(spec.mark_applied),
                {
                    "jobId": scope.job_id,
                    "driverId": scope.driver_id,
                    "applied": applied,
                    "count": count,
                    "error": error[:500],
                },
            )
        except ServiceError as exc:
            if exc.code not in _TERMINAL_JOB_ERRORS:
                logger.warning("插件 AI 任务 %s 记录落库状态失败：%s", scope.job_id, exc.message)



# One runner per runtime (tests build several runtimes in one process). Weak keys let a discarded
# runtime take its registry with it instead of leaking into the next test.
_RUNNERS: weakref.WeakKeyDictionary[Any, PluginAiJobRunner] = weakref.WeakKeyDictionary()


def get_plugin_ai_job_runner(rt: Any) -> PluginAiJobRunner:
    runner = _RUNNERS.get(rt)
    if runner is None:
        runner = PluginAiJobRunner(rt)
        _RUNNERS[rt] = runner
    return runner


def on_plugin_action(
    rt: Any,
    *,
    plugin_id: str,
    action: str,
    payload: dict[str, Any],
    result: Any,
    tenant_id: str,
    user_id: str,
    project_id: str,
) -> None:
    """Route hook: the page opted into the server-driven contract for this action."""
    try:
        get_plugin_ai_job_runner(rt).on_plugin_action(
            plugin_id=plugin_id,
            action=action,
            payload=payload if isinstance(payload, dict) else {},
            result=result,
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=project_id,
        )
    except Exception:  # noqa: BLE001 - the plugin action already succeeded; never fail the request
        logger.exception("启动插件 AI 任务失败 plugin=%s action=%s", plugin_id, action)


def decorate_plugin_ai_job(rt: Any, *, plugin_id: str, result: Any) -> None:
    """Attach the live run's system chat sessions to a job view on its way back to the page.

    Adds ``job.chatSessions: [{batchIndex, sessionId}]`` (docs/前端插件契约.md §8.2)
    whenever the response carries the ``job`` of a job this runner is driving; any other response,
    a settled job or a runner that is not driving it leaves the payload untouched. Session ids are
    opaque here: the chat API still decides who may open a session.
    """
    try:
        job = result.get("job") if isinstance(result, dict) else None
        job_id = str(job.get("id") or "").strip() if isinstance(job, dict) else ""
        sessions = (
            get_plugin_ai_job_runner(rt).chat_sessions(plugin_id, job_id) if job_id else []
        )
        if sessions:
            job["chatSessions"] = sessions
    except Exception:  # noqa: BLE001 - decoration only; the job view must still reach the page
        logger.exception("补充插件 AI 任务会话失败 plugin=%s", plugin_id)
