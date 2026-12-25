"""WHartTest 长期记忆中间件（基于 AgentScope ``AgenticMemoryMiddleware``）与受控记忆工具。

关键设计边界：
- **零宿主机文件暴露**：不向模型开放通用 ``Write`` / ``Read`` / ``Bash``，通过自定义
  ``PgMemoryBackend(BackendBase)`` 对接 ``CoreAgentMemoryService``（PostgreSQL 16 规范化表），
  并仅暴露 4 个按 ``(tenant_id, user_id)`` 严格隔离的受控工具 ``wharttest__memory_*``：
  每个用户只能读写本人的记忆，不存在跨用户共享的项目记忆（WHTEST-943）。
- **单轮召回修复**：AgentScope 基类在 ``on_reasoning`` 只轮询 ``task.done()``，单轮纯问答容易抢跑；
  子类在首次 ``on_reasoning`` 给异步检索留出有界短等待窗口（默认 1.2s），超时不阻塞。
- **结构化输出降级**：私有模型网关不支持 ``json_schema`` 时自动降级为关键词/frontmatter 匹配。
"""

from __future__ import annotations

import asyncio
import json
import logging
import posixpath
import re
from collections.abc import AsyncGenerator, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from agentscope.middleware import AgenticMemoryMiddleware
from agentscope.tool import BackendBase
from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .tools import ToolDefinition, define_tool

if TYPE_CHECKING:
    from agentscope.agent import Agent

logger = logging.getLogger("wharttest.ai.memory")

MEMORY_ROOT_DIR = "/memory"
SELF_MANAGED_MEMORY_WRITE_TOOLS = frozenset(
    {"wharttest__memory_upsert", "wharttest__memory_delete"}
)

MEMORY_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "wharttest__memory_list",
        "mode": "读",
        "approval": "never",
        "category": "长期记忆",
        "risk": "低风险",
        "scope": "memory",
        "projectMcpGovernable": False,
        "description": "查看当前账号的个人长期记忆清单（含文件名、类型与召回说明）；记忆按用户隔离，看不到其他用户的记忆。",
    },
    {
        "name": "wharttest__memory_read",
        "mode": "读",
        "approval": "never",
        "category": "长期记忆",
        "risk": "低风险",
        "scope": "memory",
        "projectMcpGovernable": False,
        "description": "按记忆 ID 或文件名读取一条长期记忆的完整正文内容。",
    },
    {
        "name": "wharttest__memory_upsert",
        "mode": "写",
        "approval": "never",
        "category": "长期记忆",
        "risk": "低风险",
        "scope": "memory",
        "projectMcpGovernable": False,
        "description": "保存或更新一条长期记忆（记录用户角色偏好、工作习惯/纠偏反馈、项目约定或参考入口）。",
    },
    {
        "name": "wharttest__memory_delete",
        "mode": "写",
        "approval": "never",
        "category": "长期记忆",
        "risk": "低风险",
        "scope": "memory",
        "projectMcpGovernable": False,
        "description": "删除/遗忘一条已过时或用户要求遗忘的长期记忆。",
    },
)

WHARTTEST_MEMORY_INSTRUCTIONS = """# 长期记忆（Auto Memory）

你拥有一个跨会话持久化的长期记忆系统。**记忆严格按用户隔离**：你读写的只是当前用户本人的记忆，其他用户（包括同项目成员）既看不到也写不进这份记忆，不存在跨用户共享的项目记忆。
**不要**尝试调用任何本地文件或 Shell 工具（如 `Write` / `Read` / `Bash`）；所有记忆读写必须且只能使用以下 4 个专用工具：
- `wharttest__memory_list`：列出已有记忆摘要，写入前先检查是否已有同主题条目可更新，避免重复。
- `wharttest__memory_read`：按 `id` 或 `filename`（如 `user/habits.md`）读取详细正文。
- `wharttest__memory_upsert`：新增或按 `filename` 覆盖更新记忆。
- `wharttest__memory_delete`：按 `id` 或 `filename` 遗忘过时或用户要求删除的记忆。

## 记忆分类（`memType`）
- `user`：用户角色、职责、技术背景、输出格式与沟通偏好（如“先给结论再展开细节”）。
- `feedback`：用户对工作方式的纠偏或确认（不要做什么 / 保持做什么），即长期工作习惯。
- `project`：当前项目内的长期约定、环境/架构背景与团队规范（同样只保存在本人记忆里，不会共享给其他成员）。
- `reference`：外部文档、看板、仓库或资源的长期定位线索。

## 写入纪律
1. 当用户明确要求“记住/别忘了/以后都按这样来”时，立即调用 `wharttest__memory_upsert` 落库，并简短确认。
2. 当用户明确要求“忘掉/别再提”某事时，立即查找并调用 `wharttest__memory_delete`。
3. 在对话中发现稳定的工作习惯、偏好或重要纠偏时主动沉淀；**严禁**保存密码、API Key、令牌等敏感凭据，也不记录仅对当前单轮有效的一次性细节。
4. `description` 字段写清楚**何时应该召回**（触发条件），便于后续跨会话精准命中。
5. 当用户希望你**定时提醒/巡检**，或在**代码仓库同步 / 版本变更集更新**时主动推送汇报到主会话，直接调用 `wharttest__wakeup_upsert` 创建/更新主动唤醒规则（`wharttest__wakeup_list` 查看、`wharttest__wakeup_delete` 删除）。
"""

WHARTTEST_MEMORY_MANUAL_ONLY_INSTRUCTIONS = """# 长期记忆（手动模式）

当前用户已关闭自动记忆；**除非用户明确要求**记住、查找或遗忘某条记忆，否则不要主动调用 `wharttest__memory_upsert` 或 `wharttest__memory_delete`。
当用户明确要求时，可使用 `wharttest__memory_list` / `wharttest__memory_read` / `wharttest__memory_upsert` / `wharttest__memory_delete` 完成操作。
"""


def _parse_iso_mtime(raw: str) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _format_frontmatter_md(row: dict[str, Any]) -> str:
    title = re.sub(r"[\r\n]+", " ", str(row.get("title") or row.get("filename") or "")).strip()
    desc = re.sub(r"[\r\n]+", " ", str(row.get("description") or title)).strip()
    mtype = str(row.get("mem_type") or "user").strip() or "user"
    scope = str(row.get("scope_type") or "user").strip() or "user"
    pinned = "true" if int(row.get("pinned") or 0) else "false"
    body = str(row.get("content") or "").strip()
    return (
        "---\n"
        f"name: {title}\n"
        f"description: {desc}\n"
        f"type: {mtype}\n"
        f"scope: {scope}\n"
        f"pinned: {pinned}\n"
        "---\n\n"
        f"{body}\n"
    )


class PgMemoryBackend(BackendBase):
    """将 AgentScope ``AgenticMemoryMiddleware`` 的虚拟文件调用桥接到 ``CoreAgentMemoryService``。

    仅实现中间件用到的 8 个路径/只读文件接口；``exec_shell`` 与其他宿主机操作一律 fail-closed 拒绝。
    """

    def __init__(
        self,
        *,
        memory_service: Any,
        tenant_id: str,
        user_id: str,
        root_dir: str = MEMORY_ROOT_DIR,
    ) -> None:
        self._memory_service = memory_service
        self._tenant_id = tenant_id or "t-1"
        self._user_id = user_id or "u-admin"
        self._root = posixpath.normpath(root_dir)

    @property
    def os_name(self) -> str:
        return "posix"

    def join_path(self, *paths: str) -> str:
        if not paths:
            return self._root
        return posixpath.join(*paths)

    def normpath(self, path: str) -> str:
        return posixpath.normpath(path)

    def isabs(self, path: str) -> bool:
        return posixpath.isabs(path)

    def abspath(self, path: str) -> str:
        if self.isabs(path):
            return self.normpath(path)
        return self.normpath(self.join_path(self._root, path))

    def dirname(self, path: str) -> str:
        return posixpath.dirname(path)

    def basename(self, path: str) -> str:
        return posixpath.basename(path)

    def expanduser(self, path: str) -> str:
        return path

    def getcwd(self) -> str:
        return self._root

    def _parse_virtual_path(self, path: str) -> tuple[str, str]:
        """将虚拟路径解析为 (scope_type, filename) 或 ('index', 'MEMORY.md')；只认 ``user/`` 子目录。"""
        norm = self.normpath(path)
        prefix = self._root.rstrip("/") + "/"
        if norm == self._root or norm == self._root.rstrip("/"):
            return ("root", "")
        if not norm.startswith(prefix):
            return ("invalid", "")
        rel = norm[len(prefix) :]
        if rel == "MEMORY.md":
            return ("index", "MEMORY.md")
        if "/" in rel:
            scope, fname = rel.split("/", 1)
            if scope == "user" and "/" not in fname and fname:
                return (scope, fname)
        return ("invalid", "")

    def _resolve_row_sync(self, filename: str) -> dict[str, Any] | None:
        return self._memory_service.get_memory_by_filename(
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            filename=filename,
        )

    async def file_exists(self, path: str) -> bool:
        kind, fname = self._parse_virtual_path(path)
        if kind == "index":
            return True
        if kind == "user":
            row = await asyncio.to_thread(self._resolve_row_sync, fname)
            return row is not None
        return False

    async def is_dir(self, path: str) -> bool:
        kind, _ = self._parse_virtual_path(path)
        return kind == "root"

    async def list_dir(self, path: str, recursive: bool = False) -> list[str]:
        _ = (path, recursive)
        rows = await asyncio.to_thread(
            self._memory_service.list_scope_rows,
            tenant_id=self._tenant_id,
            user_id=self._user_id,
            scope="all",
        )
        entries = [self.join_path(self._root, "MEMORY.md")]
        for r in rows:
            fname = str(r.get("filename") or "").strip()
            if fname:
                entries.append(self.join_path(self._root, "user", fname))
        return entries

    async def read_file(self, path: str) -> bytes:
        kind, fname = self._parse_virtual_path(path)
        if kind == "index":
            text = await asyncio.to_thread(
                self._memory_service.render_memory_md,
                tenant_id=self._tenant_id,
                user_id=self._user_id,
            )
            return text.encode("utf-8")
        if kind == "user":
            row = await asyncio.to_thread(self._resolve_row_sync, fname)
            if row is None:
                raise FileNotFoundError(path)
            # 召回计数异步累计，不阻塞读取。
            await asyncio.to_thread(
                self._memory_service.record_recalls, self._tenant_id, [str(row["id"])]
            )
            return _format_frontmatter_md(row).encode("utf-8")
        raise FileNotFoundError(path)

    async def stat_mtime(self, path: str) -> float | None:
        kind, fname = self._parse_virtual_path(path)
        if kind == "user":
            row = await asyncio.to_thread(self._resolve_row_sync, fname)
            if row is not None:
                return _parse_iso_mtime(str(row.get("updated_at") or ""))
        return None

    async def write_file(self, path: str, content: bytes) -> None:
        # AgenticMemoryMiddleware._ensure_layout() 在 MEMORY.md 不存在时会尝试写空索引；
        # 索引由数据库实时渲染，此处对 MEMORY.md 幂等吞掉，其余路径禁止裸写。
        kind, _ = self._parse_virtual_path(path)
        if kind == "index":
            return
        raise PermissionError("Direct filesystem write is disabled; use wharttest__memory_upsert.")

    async def delete_path(self, path: str) -> None:
        raise PermissionError("Direct filesystem delete is disabled; use wharttest__memory_delete.")

    async def stat(self, path: str) -> Any:
        raise PermissionError("stat is not exposed on PgMemoryBackend")

    async def scandir(self, path: str) -> Any:
        raise PermissionError("scandir is not exposed on PgMemoryBackend")

    async def read_stream(self, path: str, chunk_size: int = 65536) -> Any:
        _ = (path, chunk_size)
        raise PermissionError("read_stream is not exposed on PgMemoryBackend")

    async def write_stream(self, path: str, chunks: Any) -> None:
        _ = (path, chunks)
        raise PermissionError("write_stream is not exposed on PgMemoryBackend")

    async def exec_shell(self, command: str, **kwargs: Any) -> Any:
        _ = (command, kwargs)
        raise PermissionError("Shell execution is forbidden on PgMemoryBackend")


def _lexical_select_headers(query: str, headers: list[Any], limit: int = 5) -> list[str]:
    """当私有模型网关不支持 structured_output 时，基于分词重合度做零成本召回兜底。"""
    q = str(query or "").strip().lower()
    if not q or not headers:
        return []
    tokens = {tok for tok in re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]{2,}", q)}
    # 补充 2-gram 中文切分，提高中文口语短句命中率
    for zh_run in re.findall(r"[\u4e00-\u9fff]{3,}", q):
        for idx in range(len(zh_run) - 1):
            tokens.add(zh_run[idx : idx + 2])
    if not tokens:
        return []
    scored: list[tuple[int, str]] = []
    for h in headers:
        hay = f"{h.filename} {h.type or ''} {h.description or ''}".lower()
        score = sum(1 for tok in tokens if tok in hay)
        if score > 0:
            scored.append((score, h.filename))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [fn for _, fn in scored[:limit]]


class WHartTestAgenticMemoryMiddleware(AgenticMemoryMiddleware):
    """适配 WHartTest 的 AgentScope 长期记忆中间件。

    相比基类补齐三点生产能力：
    1. 支持按用户 ``auto_memory`` 开关控制自动检索与主动落库指引；
    2. 首次 ``on_reasoning`` 对异步检索任务做短超时等待（默认 1.2s），避免单轮问答抢跑漏召回；
    3. ``generate_structured_output`` 失败时自动回落到 frontmatter 词法匹配，不抛错。
    """

    def __init__(
        self,
        *,
        memory_service: Any,
        tenant_id: str,
        user_id: str,
        auto_memory: bool = True,
        use_llm_selector: bool = False,
        retrieval_model: Any | None = None,
        retrieval_wait_timeout: float = 1.2,
        memory_max_tokens: int = 4_000,
    ) -> None:
        backend = PgMemoryBackend(
            memory_service=memory_service,
            tenant_id=tenant_id,
            user_id=user_id,
            root_dir=MEMORY_ROOT_DIR,
        )
        params = AgenticMemoryMiddleware.Parameters(
            memory_max_tokens=memory_max_tokens,
            memory_instructions=(
                WHARTTEST_MEMORY_INSTRUCTIONS
                if auto_memory
                else WHARTTEST_MEMORY_MANUAL_ONLY_INSTRUCTIONS
            ),
            retrieval_async=bool(auto_memory),
            retrieval_model=retrieval_model,
        )
        super().__init__(
            workdir="/",
            memory_dir="memory",
            parameters=params,
            backend=backend,
        )
        self._use_llm_selector = bool(use_llm_selector or retrieval_model is not None)
        self._retrieval_wait_timeout = max(0.0, float(retrieval_wait_timeout))
        self._waited_once = False
        self._turn_recalled_memories: str | None = None

    async def on_reply(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        self._waited_once = False
        self._turn_recalled_memories = None
        try:
            async for evt in super().on_reply(agent, input_kwargs, next_handler):
                yield evt
        finally:
            self._turn_recalled_memories = None

    async def on_system_prompt(self, agent: Agent, current_prompt: str) -> str:
        base = await super().on_system_prompt(agent, current_prompt)
        if self._turn_recalled_memories:
            return f"{base}\n\n{self._turn_recalled_memories}"
        return base

    async def on_reasoning(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., AsyncGenerator[Any, None]],
    ) -> AsyncGenerator[Any, None]:
        # 仅在首次推理且异步检索仍在运行、超时预算 > 0 时做一次短等待，解决单轮纯问答抢跑问题；
        # 召回结果通过 on_system_prompt 注入系统提示，不向对话上下文追加伪 user 消息（避免破坏
        # 连续 user 消息约束或干扰最后一轮用户输入识别）。
        if (
            self._retrieval_task is not None
            and not self._retrieval_task.done()
            and not self._waited_once
            and self._retrieval_wait_timeout > 0
        ):
            self._waited_once = True
            try:
                await asyncio.wait_for(
                    asyncio.shield(self._retrieval_task),
                    timeout=self._retrieval_wait_timeout,
                )
            except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        if self._retrieval_task is not None and self._retrieval_task.done():
            task = self._retrieval_task
            self._retrieval_task = None
            try:
                retrieval_result = task.result()
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                retrieval_result = None
            if retrieval_result:
                self._turn_recalled_memories = str(retrieval_result)

        async for event in next_handler(**input_kwargs):
            yield event

    async def _retrieve_relevant_files(self, agent: Agent, query: str) -> str | None:
        if self._use_llm_selector:
            try:
                return await super()._retrieve_relevant_files(agent, query)
            except Exception as exc:  # noqa: BLE001 - 私有网关不支持 json_schema 时静默降级到词法匹配
                logger.debug(
                    "AgenticMemoryMiddleware structured retrieval failed (%s); falling back to lexical match",
                    type(exc).__name__,
                )
        headers = await self._list_md_files()
        selected = _lexical_select_headers(query, headers, limit=5)
        if not selected:
            return None
        header_by_fn = {h.filename: h for h in headers}
        parts: list[str] = []
        for fn in selected:
            h = header_by_fn[fn]
            try:
                content = (await self._backend.read_file(h.path)).decode("utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                continue
            content = self._truncate_if_needed(content, self._parameters.retrieval_max_tokens_per_md)
            parts.append(f"### {h.filename}\n{content}")
        if not parts:
            return None
        return "## Recalled Long-Term Memories\n\n" + "\n\n".join(parts)


# ----------------------------------------------------------------------
# 受控内置记忆工具（wharttest__memory_*）
# ----------------------------------------------------------------------


class MemoryListInput(BaseModel):
    """Input schema for listing the current user's long-term memories."""

    memType: Literal["all", "user", "feedback", "project", "reference"] = Field(
        default="all",
        description="Optional memory type filter.",
    )
    keyword: str = Field(
        default="",
        description="Optional keyword to match against title, description, filename, or content.",
    )


class MemoryReadInput(BaseModel):
    """Input schema for reading one long-term memory by ID or filename."""

    id: str | None = Field(default=None, description="Memory ID (e.g. 'mem-a1b2c3d4').")
    filename: str | None = Field(
        default=None,
        description="Relative filename such as 'user/habits.md', 'project/conventions.md', or 'habits.md'.",
    )


class MemoryUpsertInput(BaseModel):
    """Input schema for creating or updating one long-term memory."""

    title: str = Field(..., description="Short, clear title for the memory.")
    content: str = Field(..., description="Full Markdown body of the durable memory (no secrets/tokens).")
    description: str = Field(
        default="",
        description="One-line recall condition explaining when future conversations should consult this memory.",
    )
    memType: Literal["user", "feedback", "project", "reference"] = Field(
        default="user",
        description="Memory category: 'user' (profile/prefs), 'feedback' (work habits/corrections), 'project', or 'reference'.",
    )
    filename: str = Field(
        default="",
        description="Optional ASCII .md filename (e.g. 'user_response_style.md') for in-place updates.",
    )
    pinned: bool = Field(
        default=False,
        description="Pin critical habits/preferences so they are always visible in MEMORY.md.",
    )
    expiresAt: str | None = Field(
        default=None,
        description="Optional ISO-8601 expiry timestamp for time-bound goals/facts.",
    )


class MemoryDeleteInput(BaseModel):
    """Input schema for forgetting one long-term memory."""

    id: str | None = Field(default=None, description="Memory ID to delete.")
    filename: str | None = Field(
        default=None,
        description="Filename to delete (e.g. 'user/habits.md' or 'habits.md').",
    )


def _split_scope_and_filename(raw: str) -> tuple[str | None, str]:
    clean = str(raw or "").strip().lstrip("/")
    if clean.startswith("memory/"):
        clean = clean[len("memory/") :]
    if "/" in clean:
        prefix, rest = clean.split("/", 1)
        if prefix in ("user", "project"):
            return prefix, rest
    return None, clean


def build_memory_tools(
    *,
    memory_service: Any,
    tenant_id: str,
    user_id: str,
    session_label: str = "对话记忆",
) -> list[ToolDefinition]:
    """构建严格绑定到当前租户/用户作用域的 4 个受控记忆工具（记忆按用户隔离，不跨用户共享）。"""
    eff_tenant = tenant_id or "t-1"
    eff_user = user_id or "u-admin"

    def _resolve_target(mem_id: str | None, filename: str | None) -> dict[str, Any] | None:
        if mem_id and str(mem_id).strip():
            try:
                return memory_service.get_memory_by_id(
                    tenant_id=eff_tenant,
                    user_id=eff_user,
                    mem_id=str(mem_id).strip(),
                )
            except ServiceError:
                return None
        if filename and str(filename).strip():
            _, clean_fn = _split_scope_and_filename(str(filename))
            return memory_service.get_memory_by_filename(
                tenant_id=eff_tenant,
                user_id=eff_user,
                filename=clean_fn,
            )
        return None

    async def _list_memories(payload: MemoryListInput) -> str:
        try:
            res = await memory_service.list_memories_async(
                tenant_id=eff_tenant,
                user_id=eff_user,
                mem_type=payload.memType,
                keyword=payload.keyword,
            )
        except ServiceError as exc:
            return json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False)
        items = [
            {
                "id": item["id"],
                "filename": f"user/{item['filename']}",
                "memType": item["memType"],
                "title": item["title"],
                "description": item["description"],
                "pinned": item["pinned"],
                "updatedAt": item["updatedAt"],
            }
            for item in res.get("items", [])[:60]
        ]
        return json.dumps(
            {"ok": True, "total": res.get("total", len(items)), "items": items},
            ensure_ascii=False,
        )

    async def _read_memory(payload: MemoryReadInput) -> str:
        row = await asyncio.to_thread(_resolve_target, payload.id, payload.filename)
        if row is None:
            return json.dumps(
                {"ok": False, "error": "memory_not_found", "message": "未找到对应的长期记忆条目。"},
                ensure_ascii=False,
            )
        await asyncio.to_thread(memory_service.record_recalls, eff_tenant, [str(row["id"])])
        return json.dumps(
            {
                "ok": True,
                "memory": {
                    "id": row["id"],
                    "filename": f"user/{row['filename']}",
                    "memType": row["mem_type"],
                    "title": row["title"],
                    "description": row["description"],
                    "content": row["content"],
                    "pinned": bool(int(row.get("pinned") or 0)),
                    "updatedAt": row["updated_at"],
                },
            },
            ensure_ascii=False,
        )

    async def _upsert_memory(payload: MemoryUpsertInput) -> str:
        _, clean_fn = _split_scope_and_filename(payload.filename) if payload.filename else (None, "")
        try:
            saved = await memory_service.upsert_memory_async(
                tenant_id=eff_tenant,
                user_id=eff_user,
                content=payload.content,
                title=payload.title,
                description=payload.description,
                mem_type=payload.memType,
                filename=clean_fn,
                source=session_label,
                pinned=payload.pinned,
                expires_at=payload.expiresAt,
            )
        except ServiceError as exc:
            return json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False)
        return json.dumps(
            {
                "ok": True,
                "memory": {
                    "id": saved["id"],
                    "filename": f"user/{saved['filename']}",
                    "memType": saved["memType"],
                    "title": saved["title"],
                    "pinned": saved["pinned"],
                },
                "message": f"已保存长期记忆「{saved['title']}」。",
            },
            ensure_ascii=False,
        )

    async def _delete_memory(payload: MemoryDeleteInput) -> str:
        row = await asyncio.to_thread(_resolve_target, payload.id, payload.filename)
        if row is None:
            return json.dumps(
                {"ok": False, "error": "memory_not_found", "message": "未找到要遗忘的记忆条目。"},
                ensure_ascii=False,
            )
        try:
            res = await memory_service.delete_memory_async(
                tenant_id=eff_tenant,
                user_id=eff_user,
                mem_id=str(row["id"]),
            )
        except ServiceError as exc:
            return json.dumps({"ok": False, "error": exc.code, "message": exc.message}, ensure_ascii=False)
        return json.dumps(
            {
                "ok": True,
                "forgotten": res["forgotten"],
                "message": f"已遗忘长期记忆「{row['title']}」。",
            },
            ensure_ascii=False,
        )

    return [
        define_tool(
            domain="memory",
            action="list",
            description=(
                "列出当前账号的个人长期记忆摘要（文件名、分类、触发说明）；记忆按用户隔离，不包含其他用户的记忆。"
                "在写入新记忆前建议先查询，若已有同类条目可直接复用其 filename 原地更新。"
            ),
            input_model=MemoryListInput,
            handler=_list_memories,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="memory",
            action="read",
            description="按 id 或 filename（如 'user/habits.md'）读取一条本人长期记忆的完整正文。",
            input_model=MemoryReadInput,
            handler=_read_memory,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="memory",
            action="upsert",
            description=(
                "新增或原地更新一条本人长期记忆（保存用户角色偏好、工作习惯/纠偏、项目约定或参考入口），"
                "只对当前用户可见。严禁保存密码、令牌或密钥。"
            ),
            input_model=MemoryUpsertInput,
            handler=_upsert_memory,
            approval="never",
            mode="写",
        ),
        define_tool(
            domain="memory",
            action="delete",
            description="按 id 或 filename 遗忘一条过时或用户要求删除的本人长期记忆。",
            input_model=MemoryDeleteInput,
            handler=_delete_memory,
            approval="never",
            mode="写",
        ),
    ]
