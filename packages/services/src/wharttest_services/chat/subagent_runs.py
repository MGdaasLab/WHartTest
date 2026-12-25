"""会话级子智能体运行记录与内部对话持久化服务（InMemory + PostgreSQL 16 直写，不进 pickle 快照）。

按 ``(tenant_id, session_id, run_id)`` 记录主会话每次 ``wharttest__subagent_run`` 的完整生命周期与内部过程：
- **实时可见**：运行中的子智能体实时写入进程内活跃态（思考、正文、工具调用入参/出参、耗时、Token），
  前端无需等待子智能体结束即可在顶栏状态入口打开抽屉实时查看内部对话；
- **历史可查**：启动与结束时直写 ``core_chat_subagent_runs`` 表，刷新页面或回看历史会话不丢失；
- **凭据脱敏**：工具调用入参中的敏感键自动掩码，出参按字符上限安全截断；
- **不进快照**：直写 PG 规范化表，不进入 ``core_domain_snapshots`` pickle。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

from ..pg_driver import PostgresWireConnection

logger = logging.getLogger("wharttest.chat_subagent_runs")

_PG_CONNECT_TIMEOUT = 5.0
_PG_STATEMENT_TIMEOUT_MS = 5000
MAX_RUNS_PER_SESSION = 50
MAX_EVENTS_PER_RUN = 400
MAX_TASK_CHARS = 8_000
MAX_EVENT_TEXT_CHARS = 12_000
MAX_TOOL_OUTPUT_CHARS = 4_000
MAX_FINAL_OUTPUT_CHARS = 12_000
_SENSITIVE_ARG_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[-_]?key|auth(orization)?|cookie|credential|private[-_]?key)",
    re.IGNORECASE,
)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _clip(text: str, limit: int) -> str:
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[:limit].rstrip() + f"\n…（已截断，共 {len(s)} 字符）"


def _redact_args(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 6:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks = str(k)
            if _SENSITIVE_ARG_KEY_RE.search(ks):
                out[ks] = "***"
            else:
                out[ks] = _redact_args(v, _depth=_depth + 1)
        return out
    if isinstance(value, list):
        return [_redact_args(item, _depth=_depth + 1) for item in value[:50]]
    if isinstance(value, str) and len(value) > 1200:
        return value[:1200] + "…"
    return value


def _summarize_latest_activity(run: dict[str, Any]) -> str:
    status = str(run.get("status") or "")
    events = run.get("events") if isinstance(run.get("events"), list) else []
    for ev in reversed(events):
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        if kind == "tool":
            tool_name = str(ev.get("tool") or "工具").strip()
            t_status = str(ev.get("status") or "")
            if t_status == "running":
                return f"正在调用 {tool_name}"
            if t_status == "denied":
                return f"已拒绝 {tool_name}"
            if t_status == "error":
                return f"调用失败 {tool_name}"
            return f"已调用 {tool_name}"
        if kind == "thinking":
            line = next((ln.strip() for ln in str(ev.get("text") or "").splitlines() if ln.strip()), "")
            if line:
                return f"思考：{line[:60]}"
        if kind == "text":
            line = next((ln.strip() for ln in str(ev.get("text") or "").splitlines() if ln.strip()), "")
            if line:
                return line[:60]
        if kind == "note":
            txt = str(ev.get("text") or "").strip()
            if txt:
                return txt[:60]
    if status == "running":
        return "正在思考…"
    if status == "error":
        err = str(run.get("errorMessage") or "").strip()
        return err[:60] if err else "执行异常"
    if status == "timeout":
        return "执行超时"
    return "已完成"


def _to_summary_item(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(run.get("id") or ""),
        "role": str(run.get("role") or "子智能体"),
        "access": str(run.get("access") or "readonly"),
        "status": str(run.get("status") or "running"),
        "task": _clip(str(run.get("task") or ""), 400),
        "toolCallCount": int(run.get("toolCallCount") or 0),
        "inputTokens": int(run.get("inputTokens") or 0),
        "outputTokens": int(run.get("outputTokens") or 0),
        "totalTokens": int(run.get("totalTokens") or 0),
        "maxSteps": int(run.get("maxSteps") or 15),
        "startedAt": str(run.get("startedAt") or ""),
        "finishedAt": str(run.get("finishedAt") or ""),
        "updatedAt": str(run.get("updatedAt") or ""),
        "errorMessage": str(run.get("errorMessage") or ""),
        "latestActivity": _summarize_latest_activity(run),
    }


class ChatSubagentRunsStore(Protocol):
    def upsert_run(self, tenant_id: str, session_id: str, run: dict[str, Any]) -> None: ...

    def list_runs(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]: ...

    def get_run(self, tenant_id: str, session_id: str, run_id: str) -> dict[str, Any] | None: ...

    def delete_session_runs(self, tenant_id: str, session_id: str) -> None: ...

    def reset(self) -> None: ...


class InMemoryChatSubagentRunsStore:
    """显式内存模式存储（测试/演示用），与 PG 版语义一致。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

    def upsert_run(self, tenant_id: str, session_id: str, run: dict[str, Any]) -> None:
        rid = str(run.get("id") or "").strip()
        if not rid:
            return
        with self._lock:
            bucket = self._sessions.setdefault((tenant_id, session_id), {})
            bucket[rid] = copy.deepcopy(run)
            if len(bucket) > MAX_RUNS_PER_SESSION:
                ordered = sorted(
                    bucket.items(),
                    key=lambda kv: str(kv[1].get("startedAt") or ""),
                    reverse=True,
                )
                self._sessions[(tenant_id, session_id)] = dict(ordered[:MAX_RUNS_PER_SESSION])

    def list_runs(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            bucket = self._sessions.get((tenant_id, session_id)) or {}
            items = [copy.deepcopy(v) for v in bucket.values()]
        items.sort(key=lambda r: str(r.get("startedAt") or ""), reverse=True)
        return items[:MAX_RUNS_PER_SESSION]

    def get_run(self, tenant_id: str, session_id: str, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = (self._sessions.get((tenant_id, session_id)) or {}).get(run_id)
            return copy.deepcopy(row) if row is not None else None

    def delete_session_runs(self, tenant_id: str, session_id: str) -> None:
        with self._lock:
            self._sessions.pop((tenant_id, session_id), None)

    def reset(self) -> None:
        with self._lock:
            self._sessions.clear()


class PgChatSubagentRunsStore:
    """PostgreSQL 16 直写存储（``core_chat_subagent_runs``）。"""

    def __init__(self, dsn: str, *, connect_timeout: float = _PG_CONNECT_TIMEOUT) -> None:
        self._dsn = str(dsn or "").strip()
        if not self._dsn:
            raise ValueError("dsn 不能为空")
        self._connect_timeout = float(connect_timeout)

    def _connect(self) -> PostgresWireConnection:
        return PostgresWireConnection(self._dsn, timeout=self._connect_timeout)

    @staticmethod
    def _row_to_run(row: dict[str, Any]) -> dict[str, Any]:
        raw_events = row.get("events_json")
        events: list[dict[str, Any]] = []
        if raw_events:
            try:
                parsed = json.loads(str(raw_events))
                if isinstance(parsed, list):
                    events = [dict(e) for e in parsed if isinstance(e, dict)]
            except Exception:  # noqa: BLE001
                events = []
        return {
            "id": str(row.get("id") or ""),
            "sessionId": str(row.get("session_id") or ""),
            "role": str(row.get("role") or "子智能体"),
            "access": str(row.get("access") or "readonly"),
            "status": str(row.get("status") or "done"),
            "task": str(row.get("task") or ""),
            "finalOutput": str(row.get("final_output") or ""),
            "errorMessage": str(row.get("error_message") or ""),
            "events": events,
            "toolCallCount": int(row.get("tool_call_count") or 0),
            "inputTokens": int(row.get("input_tokens") or 0),
            "outputTokens": int(row.get("output_tokens") or 0),
            "totalTokens": int(row.get("total_tokens") or 0),
            "maxSteps": int(row.get("max_steps") or 15),
            "startedAt": str(row.get("started_at") or ""),
            "finishedAt": str(row.get("finished_at") or ""),
            "updatedAt": str(row.get("updated_at") or ""),
        }

    def upsert_run(self, tenant_id: str, session_id: str, run: dict[str, Any]) -> None:
        rid = str(run.get("id") or "").strip()
        if not rid:
            return
        events_json = json.dumps(run.get("events") or [], ensure_ascii=False)
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                conn.execute(
                    "INSERT INTO core_chat_subagent_runs ("
                    "id, tenant_id, session_id, role, access, status, task, final_output, "
                    "error_message, events_json, tool_call_count, input_tokens, output_tokens, "
                    "total_tokens, max_steps, started_at, finished_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (id) DO UPDATE SET "
                    "status = EXCLUDED.status, final_output = EXCLUDED.final_output, "
                    "error_message = EXCLUDED.error_message, events_json = EXCLUDED.events_json, "
                    "tool_call_count = EXCLUDED.tool_call_count, input_tokens = EXCLUDED.input_tokens, "
                    "output_tokens = EXCLUDED.output_tokens, total_tokens = EXCLUDED.total_tokens, "
                    "finished_at = EXCLUDED.finished_at, updated_at = EXCLUDED.updated_at",
                    (
                        rid,
                        tenant_id,
                        session_id,
                        str(run.get("role") or "子智能体"),
                        str(run.get("access") or "readonly"),
                        str(run.get("status") or "running"),
                        str(run.get("task") or ""),
                        str(run.get("finalOutput") or ""),
                        str(run.get("errorMessage") or ""),
                        events_json,
                        int(run.get("toolCallCount") or 0),
                        int(run.get("inputTokens") or 0),
                        int(run.get("outputTokens") or 0),
                        int(run.get("totalTokens") or 0),
                        int(run.get("maxSteps") or 6),
                        str(run.get("startedAt") or _now_iso()),
                        str(run.get("finishedAt") or ""),
                        str(run.get("updatedAt") or _now_iso()),
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("保存子智能体运行记录失败: %s: %s", type(exc).__name__, str(exc)[:200])

    def list_runs(self, tenant_id: str, session_id: str) -> list[dict[str, Any]]:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    "SELECT id, session_id, role, access, status, task, final_output, "
                    "error_message, events_json, tool_call_count, input_tokens, output_tokens, "
                    "total_tokens, max_steps, started_at, finished_at, updated_at "
                    "FROM core_chat_subagent_runs "
                    "WHERE tenant_id = ? AND session_id = ? "
                    "ORDER BY started_at DESC LIMIT ?",
                    (tenant_id, session_id, MAX_RUNS_PER_SESSION),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取子智能体运行列表失败: %s: %s", type(exc).__name__, str(exc)[:200])
            return []
        return [self._row_to_run(r) for r in rows]

    def get_run(self, tenant_id: str, session_id: str, run_id: str) -> dict[str, Any] | None:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                rows = conn.execute(
                    "SELECT id, session_id, role, access, status, task, final_output, "
                    "error_message, events_json, tool_call_count, input_tokens, output_tokens, "
                    "total_tokens, max_steps, started_at, finished_at, updated_at "
                    "FROM core_chat_subagent_runs "
                    "WHERE tenant_id = ? AND session_id = ? AND id = ?",
                    (tenant_id, session_id, run_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取子智能体详情失败: %s: %s", type(exc).__name__, str(exc)[:200])
            return None
        if not rows:
            return None
        return self._row_to_run(rows[0])

    def delete_session_runs(self, tenant_id: str, session_id: str) -> None:
        try:
            with self._connect() as conn:
                conn.execute(f"SET statement_timeout = {_PG_STATEMENT_TIMEOUT_MS}")
                conn.execute(
                    "DELETE FROM core_chat_subagent_runs WHERE tenant_id = ? AND session_id = ?",
                    (tenant_id, session_id),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("删除子智能体运行记录失败: %s: %s", type(exc).__name__, str(exc)[:200])

    def reset(self) -> None:
        return None


class CoreChatSubagentRunsService:
    """Facade combining real-time in-memory active runs with InMemory / PG persistence."""

    def __init__(self, store: ChatSubagentRunsStore | None = None) -> None:
        self._store: ChatSubagentRunsStore = store or InMemoryChatSubagentRunsStore()
        self._lock = threading.RLock()
        self._live: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

    def bind_persistence(self, persistence: Any) -> None:
        dsn = str(getattr(persistence, "dsn", "") or "").strip() if persistence is not None else ""
        if dsn and not getattr(persistence, "memory_only", False):
            self._store = PgChatSubagentRunsStore(dsn)
        else:
            self._store = InMemoryChatSubagentRunsStore()

    def reset(self) -> None:
        with self._lock:
            self._live.clear()
        self._store.reset()

    @staticmethod
    def _key(tenant_id: str, session_id: str) -> tuple[str, str]:
        tid = str(tenant_id or "").strip() or "t-1"
        sid = str(session_id or "").strip()
        return tid, sid

    def start_run(
        self,
        tenant_id: str,
        session_id: str,
        *,
        run_id: str,
        role: str,
        access: str,
        task: str,
        max_steps: int,
    ) -> dict[str, Any] | None:
        tid, sid = self._key(tenant_id, session_id)
        rid = str(run_id or "").strip()
        if not sid or not rid:
            return None
        now = _now_iso()
        record: dict[str, Any] = {
            "id": rid,
            "sessionId": sid,
            "role": str(role or "子智能体").strip() or "子智能体",
            "access": str(access or "readonly").strip() or "readonly",
            "status": "running",
            "task": _clip(task, MAX_TASK_CHARS),
            "finalOutput": "",
            "errorMessage": "",
            "events": [],
            "toolCallCount": 0,
            "inputTokens": 0,
            "outputTokens": 0,
            "totalTokens": 0,
            "maxSteps": int(max_steps or 15),
            "startedAt": now,
            "finishedAt": "",
            "updatedAt": now,
        }
        with self._lock:
            self._live.setdefault((tid, sid), {})[rid] = record
            snapshot = copy.deepcopy(record)
        self._store.upsert_run(tid, sid, snapshot)
        return snapshot

    async def start_run_async(
        self,
        tenant_id: str,
        session_id: str,
        *,
        run_id: str,
        role: str,
        access: str,
        task: str,
        max_steps: int,
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(
            self.start_run,
            tenant_id,
            session_id,
            run_id=run_id,
            role=role,
            access=access,
            task=task,
            max_steps=max_steps,
        )

    def _get_live_unlocked(self, tenant_id: str, session_id: str, run_id: str) -> dict[str, Any] | None:
        tid, sid = self._key(tenant_id, session_id)
        return (self._live.get((tid, sid)) or {}).get(run_id)

    def append_stream_delta(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        kind: str,
        delta: str,
    ) -> None:
        if not delta or kind not in ("thinking", "text"):
            return
        with self._lock:
            rec = self._get_live_unlocked(tenant_id, session_id, run_id)
            if rec is None:
                return
            events: list[dict[str, Any]] = rec["events"]
            now = _now_iso()
            if events and events[-1].get("kind") == kind:
                cur = str(events[-1].get("text") or "")
                if len(cur) < MAX_EVENT_TEXT_CHARS:
                    events[-1]["text"] = _clip(cur + delta, MAX_EVENT_TEXT_CHARS)
            elif len(events) < MAX_EVENTS_PER_RUN:
                events.append(
                    {
                        "id": f"ev-{len(events) + 1}",
                        "kind": kind,
                        "text": _clip(delta, MAX_EVENT_TEXT_CHARS),
                        "at": now,
                    }
                )
            rec["updatedAt"] = now

    def record_tool_call(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        tool_call_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            rec = self._get_live_unlocked(tenant_id, session_id, run_id)
            if rec is None:
                return
            events: list[dict[str, Any]] = rec["events"]
            now = _now_iso()
            safe_args = _redact_args(arguments) if isinstance(arguments, dict) else {}
            for ev in reversed(events):
                if ev.get("kind") == "tool" and tool_call_id and ev.get("toolCallId") == tool_call_id:
                    ev["tool"] = tool_name or ev.get("tool") or "tool"
                    if safe_args:
                        ev["arguments"] = safe_args
                    rec["updatedAt"] = now
                    return
            if len(events) < MAX_EVENTS_PER_RUN:
                events.append(
                    {
                        "id": f"ev-{len(events) + 1}",
                        "kind": "tool",
                        "toolCallId": str(tool_call_id or ""),
                        "tool": str(tool_name or "tool"),
                        "arguments": safe_args,
                        "status": "running",
                        "output": "",
                        "at": now,
                        "finishedAt": "",
                    }
                )
            rec["toolCallCount"] = int(rec.get("toolCallCount") or 0) + 1
            rec["updatedAt"] = now

    def record_tool_result(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        tool_call_id: str,
        tool_name: str,
        status: str,
        output: str,
    ) -> None:
        with self._lock:
            rec = self._get_live_unlocked(tenant_id, session_id, run_id)
            if rec is None:
                return
            events: list[dict[str, Any]] = rec["events"]
            now = _now_iso()
            clipped_out = _clip(output, MAX_TOOL_OUTPUT_CHARS)
            for ev in reversed(events):
                if ev.get("kind") == "tool" and tool_call_id and ev.get("toolCallId") == tool_call_id:
                    ev["status"] = status
                    ev["output"] = clipped_out
                    ev["finishedAt"] = now
                    rec["updatedAt"] = now
                    return
            if len(events) < MAX_EVENTS_PER_RUN:
                events.append(
                    {
                        "id": f"ev-{len(events) + 1}",
                        "kind": "tool",
                        "toolCallId": str(tool_call_id or ""),
                        "tool": str(tool_name or "tool"),
                        "arguments": {},
                        "status": status,
                        "output": clipped_out,
                        "at": now,
                        "finishedAt": now,
                    }
                )
            rec["updatedAt"] = now

    def record_note(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        text: str,
        level: str = "warning",
    ) -> None:
        clean = str(text or "").strip()
        if not clean:
            return
        with self._lock:
            rec = self._get_live_unlocked(tenant_id, session_id, run_id)
            if rec is None:
                return
            events: list[dict[str, Any]] = rec["events"]
            now = _now_iso()
            if len(events) < MAX_EVENTS_PER_RUN:
                events.append(
                    {
                        "id": f"ev-{len(events) + 1}",
                        "kind": "note",
                        "level": level,
                        "text": _clip(clean, 2000),
                        "at": now,
                    }
                )
            rec["updatedAt"] = now

    def update_tokens(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        with self._lock:
            rec = self._get_live_unlocked(tenant_id, session_id, run_id)
            if rec is None:
                return
            rec["inputTokens"] = max(0, int(input_tokens or 0))
            rec["outputTokens"] = max(0, int(output_tokens or 0))
            rec["totalTokens"] = rec["inputTokens"] + rec["outputTokens"]
            rec["updatedAt"] = _now_iso()

    def finish_run(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        status: str,
        final_output: str,
        error_message: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> dict[str, Any] | None:
        tid, sid = self._key(tenant_id, session_id)
        if not sid or not run_id:
            return None
        now = _now_iso()
        with self._lock:
            bucket = self._live.get((tid, sid))
            rec = bucket.pop(run_id, None) if bucket is not None else None
            if bucket is not None and not bucket:
                self._live.pop((tid, sid), None)
            if rec is None:
                return None
            rec["status"] = status
            rec["finalOutput"] = _clip(final_output, MAX_FINAL_OUTPUT_CHARS)
            rec["errorMessage"] = _clip(error_message, 1000)
            rec["inputTokens"] = max(int(rec.get("inputTokens") or 0), max(0, int(input_tokens or 0)))
            rec["outputTokens"] = max(int(rec.get("outputTokens") or 0), max(0, int(output_tokens or 0)))
            rec["totalTokens"] = rec["inputTokens"] + rec["outputTokens"]
            rec["finishedAt"] = now
            rec["updatedAt"] = now
            snapshot = copy.deepcopy(rec)
        self._store.upsert_run(tid, sid, snapshot)
        return snapshot

    async def finish_run_async(
        self,
        tenant_id: str,
        session_id: str,
        run_id: str,
        *,
        status: str,
        final_output: str,
        error_message: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> dict[str, Any] | None:
        return await asyncio.to_thread(
            self.finish_run,
            tenant_id,
            session_id,
            run_id,
            status=status,
            final_output=final_output,
            error_message=error_message,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )

    def list_runs(self, tenant_id: str, session_id: str) -> dict[str, Any]:
        tid, sid = self._key(tenant_id, session_id)
        if not sid:
            return {
                "sessionId": "",
                "summary": {"total": 0, "running": 0, "done": 0, "error": 0},
                "runs": [],
            }
        persisted = self._store.list_runs(tid, sid)
        merged: dict[str, dict[str, Any]] = {}
        for row in persisted:
            rid = str(row.get("id") or "")
            if rid:
                merged[rid] = row
        with self._lock:
            live_bucket = self._live.get((tid, sid)) or {}
            for rid, rec in live_bucket.items():
                merged[rid] = copy.deepcopy(rec)
        # 进程重启后遗留在库里的 running 记录实际已中止，避免前端永远显示“运行中”。
        live_ids = set()
        with self._lock:
            live_ids = set((self._live.get((tid, sid)) or {}).keys())
        ordered = sorted(
            merged.values(),
            key=lambda r: str(r.get("startedAt") or ""),
            reverse=True,
        )[:MAX_RUNS_PER_SESSION]
        summaries: list[dict[str, Any]] = []
        running_cnt = 0
        done_cnt = 0
        error_cnt = 0
        for item in ordered:
            st = str(item.get("status") or "done")
            if st == "running" and str(item.get("id") or "") not in live_ids:
                item = dict(item)
                item["status"] = "interrupted"
                st = "interrupted"
            if st == "running":
                running_cnt += 1
            elif st == "done":
                done_cnt += 1
            else:
                error_cnt += 1
            summaries.append(_to_summary_item(item))
        return {
            "sessionId": sid,
            "summary": {
                "total": len(summaries),
                "running": running_cnt,
                "done": done_cnt,
                "error": error_cnt,
            },
            "runs": summaries,
        }

    async def list_runs_async(self, tenant_id: str, session_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.list_runs, tenant_id, session_id)

    def get_run(self, tenant_id: str, session_id: str, run_id: str) -> dict[str, Any] | None:
        tid, sid = self._key(tenant_id, session_id)
        rid = str(run_id or "").strip()
        if not sid or not rid:
            return None
        with self._lock:
            live = (self._live.get((tid, sid)) or {}).get(rid)
            if live is not None:
                return copy.deepcopy(live)
        row = self._store.get_run(tid, sid, rid)
        if row is not None and str(row.get("status") or "") == "running":
            row["status"] = "interrupted"
        return row

    async def get_run_async(self, tenant_id: str, session_id: str, run_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self.get_run, tenant_id, session_id, run_id)

    def delete_session_runs(self, tenant_id: str, session_id: str) -> None:
        tid, sid = self._key(tenant_id, session_id)
        if not sid:
            return
        with self._lock:
            self._live.pop((tid, sid), None)
        self._store.delete_session_runs(tid, sid)

    async def delete_session_runs_async(self, tenant_id: str, session_id: str) -> None:
        await asyncio.to_thread(self.delete_session_runs, tenant_id, session_id)
