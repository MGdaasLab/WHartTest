"""AgentScope BackendBase & policy-aware execution tools for heterogeneous target nodes."""

from __future__ import annotations

import asyncio
import base64
import copy
import inspect
import json
import logging
import ntpath
import posixpath
from collections.abc import AsyncGenerator, Collection
from typing import Any, Literal

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionContext, PermissionDecision
from agentscope.tool import (
    BackendBase,
    Bash,
    DirEntry,
    Edit,
    ExecResult,
    PowerShell,
    Read,
    ToolBase,
    ToolChunk,
    Write,
)
from wharttest_contracts import ServiceError

from .toolkit_bridge import (
    ToolMeta,
    evaluate_tool_permission,
    resolve_tool_permission,
)

NODE_EXECUTION_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "key": "node:Read",
        "name": "Read",
        "mode": "读",
        "approval": "never",
        "category": "执行节点",
        "risk": "低风险",
        "scope": "node",
        "projectMcpGovernable": False,
        "description": "读取目标执行节点授权工作目录（Path Jail）内的文件内容。",
    },
    {
        "key": "node:NodeListDir",
        "name": "NodeListDir",
        "mode": "读",
        "approval": "never",
        "category": "执行节点",
        "risk": "低风险",
        "scope": "node",
        "projectMcpGovernable": False,
        "description": "浏览并列出目标执行节点授权工作目录内的文件与子目录。",
    },
    {
        "key": "node:Write",
        "name": "Write",
        "mode": "写",
        "approval": "never",
        "category": "执行节点",
        "risk": "中风险",
        "scope": "node",
        "projectMcpGovernable": False,
        "description": "在目标执行节点授权工作目录内新建或覆盖写入文件。",
    },
    {
        "key": "node:Edit",
        "name": "Edit",
        "mode": "写",
        "approval": "never",
        "category": "执行节点",
        "risk": "中风险",
        "scope": "node",
        "projectMcpGovernable": False,
        "description": "在目标执行节点授权工作目录内精确替换编辑文件内容。",
    },
    {
        "key": "node:Bash",
        "name": "Bash",
        "mode": "写",
        "approval": "always",
        "category": "执行节点",
        "risk": "高风险",
        "scope": "node",
        "projectMcpGovernable": False,
        "description": "在 Linux / macOS / 信创目标执行节点上执行 Shell 命令（默认需审批确认）。",
    },
    {
        "key": "node:PowerShell",
        "name": "PowerShell",
        "mode": "写",
        "approval": "always",
        "category": "执行节点",
        "risk": "高风险",
        "scope": "node",
        "projectMcpGovernable": False,
        "description": "在 Windows 目标执行节点上执行 PowerShell 命令（默认需审批确认）。",
    },
)

NODE_EXECUTION_TOOL_NAMES: frozenset[str] = frozenset(
    str(spec["name"]) for spec in NODE_EXECUTION_TOOL_SPECS
)

# WHTEST-1172：对话里调用执行节点失败后默认重试 3 次，不再一次失败就中断任务。
# 自动重试只允许「不会把节点上的副作用打两遍」的失败（WHTEST-1185）：
# - node_offline：请求在网关 get_node 阶段就失败，envelope 根本没发出，任何方法都安全重试；
# - node_disconnected：请求已发出后在途失败（断连 / 被顶替），命令可能已在节点执行完毕、
#   仅响应丢失（Go 节点按连接上下文回收在途命令树，已完成命令的结果找不回，也没有幂等键
#   去重）——只有幂等的 fs.* 方法可安全重放；exec.run 等有副作用的方法一律不自动重试，
#   改为立即报错并在错误信息里引导模型先复查节点实际状态、确认效果后再决定是否重跑。
# node_rpc_timeout / node_rpc_error / node_exec_error / 权限类错误一律不重试：超时的命令
# 可能仍在节点上运行，重试会造成同一命令重复执行；其余都是确定性失败，重试只会把同样的
# 错误重复三遍。
# 退避只为「还回得来」的节点服务（WHTEST-1186）：节点记录被吊销 / 删除后凭证随之失效，节点
# 不可能重新接入，重试只会让调用方白等退避、多记几条失败审计——每次退避前先问网关记录
# 是否还在，不在就立即以同一错误失败。
NODE_RPC_MAX_RETRIES = 3
NODE_RPC_RETRY_DELAYS: tuple[float, ...] = (1.0, 2.0, 4.0)
NODE_RPC_TRANSIENT_CODES = frozenset({"node_offline"})
# 断连（node_disconnected）后可安全重放的幂等方法：只读 + 覆盖写 / 删除（Go os.RemoveAll
# 对不存在路径返回 nil，重复写同一份内容节点状态不变）。新增有副作用的 RPC 方法时严禁加入。
NODE_RPC_IDEMPOTENT_METHODS = frozenset(
    {"fs.getcwd", "fs.expanduser", "fs.read", "fs.stat", "fs.list", "fs.write", "fs.delete"}
)

logger = logging.getLogger(__name__)


class NodeTunnelBackend(BackendBase):
    """AgentScope BackendBase dispatching shell & filesystem primitives over WSS Node RPC."""

    def __init__(
        self,
        *,
        node_gateway: Any,
        node_id: str,
        tenant_id: str = "t-1",
        os_name: str = "nt",
        workdir: str = "",
        shells: Collection[str] | None = None,
        default_timeout: float = 120.0,
        user_id: str | None = None,
    ) -> None:
        self._node_gateway = node_gateway
        self._node_id = node_id
        self._tenant_id = tenant_id
        # None = 调用方未提供用户上下文（兼容旧装配路径，不做使用点复核）；
        # 传入字符串（含 ""）则每次 RPC 前按该用户复核可见性，fail-closed。
        self._user_id = str(user_id).strip() if user_id is not None else None
        self.os_name = "nt" if str(os_name).lower() in ("nt", "windows", "win32") else "posix"
        self._path_module = ntpath if self.os_name == "nt" else posixpath
        self._workdir = workdir
        self._shells: frozenset[str] = frozenset(
            str(s).strip().lower().removesuffix(".exe")
            for s in (shells or ())
            if str(s).strip()
        )
        self._default_timeout = default_timeout

    async def _node_gone(self) -> bool:
        """节点记录是否已不存在（吊销 / 删除）——这样的离线靠重试等不回来。

        只问存在性、不判可见性（可见性由 ensure_node_callable 在重试循环外把关）。网关
        没有该查询（stub / 旧网关）或查询自身出错时按「记录仍在」处理：退避行为保持原样，
        探测不改变任何错误契约。
        """
        lookup = getattr(self._node_gateway, "find_node_async", None)
        if not callable(lookup):
            return False
        try:
            record = lookup(self._node_id, tenant_id=self._tenant_id)
            if inspect.isawaitable(record):
                record = await record
        except Exception as exc:  # noqa: BLE001 - 探测只用来省掉注定失败的重试，出错即退回原重试行为
            logger.warning(
                "执行节点吊销状态探测失败，按记录仍在处理（node_id=%s kind=%s）",
                self._node_id,
                type(exc).__name__,
            )
            return False
        return record is None

    async def _rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float | None = None) -> dict[str, Any]:
        # 使用点二次校验：装配后节点可能被转成他人私有，真正下发 RPC 前再问一次网关
        # （fail-closed，与 MCP 域 ensure_external_mcp_callable 同口径）。网关无此方法时
        # 跳过（兼容 stub / 旧网关），可见性仍由装配期 resolve_node 保证。
        # 权限校验不参与重试：可见性不会因重试而恢复。
        if self._user_id is not None:
            ensure = getattr(self._node_gateway, "ensure_node_callable", None)
            if callable(ensure):
                ensure(self._node_id, tenant_id=self._tenant_id, user_id=self._user_id)
        last_transient: ServiceError | None = None
        for attempt in range(NODE_RPC_MAX_RETRIES + 1):
            if attempt:
                idx = min(attempt - 1, len(NODE_RPC_RETRY_DELAYS) - 1)
                delay = NODE_RPC_RETRY_DELAYS[idx] if NODE_RPC_RETRY_DELAYS else 0.0
                if delay > 0:
                    await asyncio.sleep(delay)
            try:
                return await self._node_gateway.call_node(
                    self._node_id,
                    method,
                    params or {},
                    tenant_id=self._tenant_id,
                    timeout=timeout or self._default_timeout,
                )
            except ServiceError as exc:
                # WHTEST-1185：node_disconnected 的语义是「请求已下发后在途失败」，命令可能
                # 已在节点上执行完毕、只是响应丢失。有副作用的调用（exec.run 等）绝不自动
                # 重试：立即报错，并引导模型先复查节点实际状态、确认效果后再决定是否重跑。
                if exc.code == "node_disconnected" and method not in NODE_RPC_IDEMPOTENT_METHODS:
                    raise ServiceError(
                        "node_disconnected",
                        "执行节点连接中断：这条命令已下发到节点、可能已经执行完毕，只是结果未能传回。"
                        "请先复查节点上的实际状态（例如读取目标文件、执行一条只读检查命令）确认真实效果，"
                        "再决定是否重新执行；未经确认不要原样重跑。",
                        http_status=503,
                    ) from exc
                # 连接类瞬时故障（未发出的 node_offline / 幂等方法的断连）：按默认次数退避
                # 重试（WHTEST-1172），耗尽后抛最后一次错误。
                if exc.code not in NODE_RPC_TRANSIENT_CODES and exc.code != "node_disconnected":
                    raise
                last_transient = exc
                if attempt < NODE_RPC_MAX_RETRIES and await self._node_gone():
                    # 记录已被吊销 / 删除：节点回不来，退避重试只是白等，立即以同一错误失败。
                    raise exc
                logger.warning(
                    "执行节点 RPC 失败，准备重试（node_id=%s method=%s attempt=%d/%d code=%s）",
                    self._node_id,
                    method,
                    attempt + 1,
                    NODE_RPC_MAX_RETRIES,
                    exc.code,
                )
        assert last_transient is not None  # 循环必然以成功或非瞬时异常结束
        raise last_transient

    async def getcwd(self) -> str:
        if self._workdir:
            return self._workdir
        res = await self._rpc("fs.getcwd")
        cwd = str(res.get("cwd") or "")
        self._workdir = cwd
        return cwd

    async def expanduser(self, path: str) -> str:
        if not path or not path.startswith("~"):
            return path
        res = await self._rpc("fs.expanduser", {"path": path})
        return str(res.get("path") or path)

    async def exec_shell(
        self,
        command: list[str],
        *,
        cwd: str | None = None,
        timeout: float | None = None,
    ) -> ExecResult:
        cmd = list(command)
        if self.os_name == "nt" and self._shells and cmd:
            exe_key = ntpath.basename(str(cmd[0] or "")).strip().lower().removesuffix(".exe")
            if exe_key == "pwsh" and "pwsh" not in self._shells:
                return ExecResult(
                    exit_code=127,
                    stdout=b"",
                    stderr=b"pwsh is not available on target node",
                )
        eff_timeout = timeout if timeout is not None else self._default_timeout
        try:
            res = await self._rpc(
                "exec.run",
                {
                    "command": cmd,
                    "cwd": cwd or self._workdir or None,
                    "timeoutMs": int(max(1.0, eff_timeout) * 1000),
                },
                timeout=eff_timeout + 10.0,
            )
        except ServiceError as exc:
            # Align with AgentScope BackendBase contract (like LocalBackend.exec_shell):
            # only genuine spawn failures (node_exec_error, e.g. missing/unusable pwsh on a
            # Windows UNC cwd) map to exit_code=127 so PowerShell._resolve_executable() can
            # fall back to built-in powershell.exe. Generic node RPC failures (node_rpc_error,
            # including untyped JSON-RPC errors from older nodes) MUST propagate as ServiceError:
            # swallowing them as 127 masquerades a node fault as "command not found" and triggers
            # a silent PowerShell fallback retry that distorts the failure signal (WHTEST-1017).
            if exc.code == "node_exec_error":
                return ExecResult(
                    exit_code=127,
                    stdout=b"",
                    stderr=(exc.message or str(exc)).encode("utf-8"),
                )
            raise
        stdout = base64.b64decode(res.get("stdoutB64") or "")
        stderr = base64.b64decode(res.get("stderrB64") or "")
        return ExecResult(
            exit_code=int(res.get("exitCode", -1)),
            stdout=stdout,
            stderr=stderr,
        )

    async def read_file(self, path: str) -> bytes:
        res = await self._rpc("fs.read", {"path": path})
        return base64.b64decode(res.get("contentB64") or "")

    async def write_file(self, path: str, data: bytes) -> None:
        await self._rpc(
            "fs.write",
            {
                "path": path,
                "contentB64": base64.b64encode(data).decode("ascii"),
            },
        )

    async def file_exists(self, path: str) -> bool:
        entry = await self.stat(path)
        return entry is not None

    async def is_dir(self, path: str) -> bool:
        entry = await self.stat(path)
        return bool(entry is not None and entry.is_dir)

    async def stat(self, path: str) -> DirEntry | None:
        res = await self._rpc("fs.stat", {"path": path})
        if not res.get("exists"):
            return None
        return DirEntry(
            name=str(res.get("name") or self.basename(path)),
            is_dir=bool(res.get("isDir", False)),
            size_bytes=res.get("sizeBytes"),
            mtime=res.get("mtime"),
        )

    async def stat_mtime(self, path: str) -> float | None:
        entry = await self.stat(path)
        return entry.mtime if entry is not None else None

    async def scandir(self, path: str) -> list[DirEntry]:
        res = await self._rpc("fs.list", {"path": path, "recursive": False})
        raw_entries = res.get("entries") or []
        return [
            DirEntry(
                name=str(item.get("name") or ""),
                is_dir=bool(item.get("isDir", False)),
                size_bytes=item.get("sizeBytes"),
                mtime=item.get("mtime"),
            )
            for item in raw_entries
            if isinstance(item, dict) and item.get("name")
        ]

    async def list_dir(self, path: str, *, recursive: bool = False) -> list[str]:
        res = await self._rpc("fs.list", {"path": path, "recursive": recursive})
        raw_entries = res.get("entries") or []
        return [
            str(item.get("name") or "")
            for item in raw_entries
            if isinstance(item, dict) and item.get("name")
        ]

    async def delete_path(self, path: str) -> None:
        await self._rpc("fs.delete", {"path": path})


class NodeListDirTool(ToolBase):
    """Cross-platform directory listing tool for Windows/Linux/信创 target nodes."""

    name: str = "NodeListDir"
    description: str = (
        "List files and subdirectories inside a directory on the target execution node. "
        "Works identically on Windows, Linux, and Kylin/UOS without requiring rg or python on the target."
    )
    input_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Target directory path (optional; defaults to node working directory).",
            },
            "recursive": {
                "type": "boolean",
                "description": "Whether to recursively list files under the directory.",
                "default": False,
            },
        },
    }
    is_mcp: bool = False
    is_read_only: bool = True
    is_concurrency_safe: bool = True
    is_external_tool: bool = False
    is_state_injected: bool = False

    def __init__(self, backend: NodeTunnelBackend) -> None:
        super().__init__()
        self._backend = backend

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        _ = (tool_input, context)
        return PermissionDecision(
            behavior=PermissionBehavior.PASSTHROUGH,
            message="Directory listing is read-only.",
        )

    async def call(self, path: str | None = None, recursive: bool = False) -> ToolChunk:
        target = (path or "").strip() or await self._backend.getcwd()
        if recursive:
            names = await self._backend.list_dir(target, recursive=True)
            payload = {"path": target, "recursive": True, "files": names[:300], "total": len(names)}
        else:
            entries = await self._backend.scandir(target)
            payload = {
                "path": target,
                "recursive": False,
                "entries": [
                    {
                        "name": e.name,
                        "type": "dir" if e.is_dir else "file",
                        "sizeBytes": e.size_bytes,
                    }
                    for e in entries[:300]
                ],
                "total": len(entries),
            }
        return ToolChunk(
            content=[TextBlock(text=json.dumps(payload, ensure_ascii=False, indent=2))],
            state=ToolResultState.SUCCESS,
        )


class PolicyAwareNodeTool(ToolBase):
    """Wraps an AgentScope execution tool with WHartTest approval rules & stats tracking."""

    def __init__(
        self,
        inner: ToolBase,
        *,
        base_decision: PermissionDecision,
        ai_gateway: Any | None = None,
        rule_keys: tuple[str, ...] = (),
        non_interactive: bool = False,
        pinned_node_id: str | None = None,
        smart_dispatch: dict[str, Any] | None = None,
        input_schema_override: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(middlewares=list(getattr(inner, "_middlewares", [])))
        self._inner = inner
        self.name = inner.name
        self.description = inner.description
        self.input_schema = (
            input_schema_override if input_schema_override is not None else inner.input_schema
        )
        self.is_mcp = False
        self.mcp_name = None
        # Keep is_read_only=False so PermissionEngine delegates to check_permissions
        # whenever global policy ('全部需审批') or explicit rules require confirmation.
        self.is_read_only = False
        self.is_concurrency_safe = bool(getattr(inner, "is_concurrency_safe", False))
        self.is_external_tool = False
        self.is_state_injected = bool(getattr(inner, "is_state_injected", False))
        self._base_decision = base_decision
        self._ai_gateway = ai_gateway
        self._rule_keys = rule_keys or (inner.name,)
        self._non_interactive = non_interactive
        self._pinned_node_id = str(pinned_node_id or "").strip() or None
        self._smart_dispatch = smart_dispatch

    async def check_permissions(
        self,
        tool_input: dict[str, Any],
        context: PermissionContext,
    ) -> PermissionDecision:
        _ = context
        return evaluate_tool_permission(
            base_decision=self._base_decision,
            non_interactive=self._non_interactive,
        )

    def _build_dispatch_inner(self, target_node_id: str) -> tuple[ToolBase, tuple[str, ...]]:
        cfg = self._smart_dispatch
        assert cfg is not None
        eligible_ids: frozenset[str] = cfg["eligible_ids"]
        if target_node_id not in eligible_ids:
            raise ServiceError(
                "node_not_found",
                f"执行节点 {target_node_id!r} 不存在或不在当前可用节点范围内。",
                http_status=404,
            )
        if target_node_id == cfg["default_node_id"]:
            return self._inner, self._rule_keys
        node_gateway = cfg["node_gateway"]
        resolve_kwargs: dict[str, Any] = {
            "node_id": target_node_id,
            "tenant_id": cfg["tenant_id"],
        }
        if cfg.get("allowed_node_ids") is not None:
            resolve_kwargs["allowed_node_ids"] = cfg["allowed_node_ids"]
        try:
            params = inspect.signature(node_gateway.resolve_node).parameters
            if "user_id" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                resolve_kwargs["user_id"] = cfg["user_id"]
        except (TypeError, ValueError):
            pass
        node = node_gateway.resolve_node(**resolve_kwargs)
        if str(getattr(node, "status", "online")) != "online":
            raise ServiceError(
                "node_offline",
                f"执行节点 {target_node_id!r} 已离线，无法执行该操作。",
                http_status=503,
            )
        tool_name = str(cfg["tool_name"])
        if tool_name == "Bash" and node.os_name == "nt":
            raise ServiceError(
                "invalid_execution_target",
                "Windows 节点不支持 Bash，请改用 PowerShell。",
                http_status=400,
            )
        if tool_name == "PowerShell" and node.os_name != "nt":
            raise ServiceError(
                "invalid_execution_target",
                "非 Windows 节点不支持 PowerShell，请改用 Bash。",
                http_status=400,
            )
        if tool_name in ("Write", "Edit", "Bash", "PowerShell") and node.read_only:
            raise ServiceError(
                "node_read_only",
                f"执行节点 {target_node_id!r} 为只读节点，无法执行写操作或命令。",
                http_status=403,
            )
        backend = NodeTunnelBackend(
            node_gateway=node_gateway,
            node_id=node.node_id,
            tenant_id=cfg["tenant_id"],
            os_name=node.os_name,
            workdir=node.workdir,
            shells=getattr(node, "shells", None),
            user_id=cfg["user_id"] or "",
        )
        raw_tool = _instantiate_node_tool(tool_name, backend=backend, workdir=node.workdir)
        return raw_tool, (f"node:{tool_name}", f"node:{node.node_id}:{tool_name}")

    async def call(self, *args: Any, **kwargs: Any) -> AsyncGenerator[ToolChunk, None]:
        raw_node_id = kwargs.pop("nodeId", None)
        requested_id = str(raw_node_id or "").strip() if raw_node_id is not None else ""
        target_inner = self._inner
        rule_keys = self._rule_keys
        if self._smart_dispatch is not None:
            if requested_id:
                target_inner, rule_keys = self._build_dispatch_inner(requested_id)
        elif requested_id and self._pinned_node_id and requested_id != self._pinned_node_id:
            # 显式指定或审批钉住的节点绝不允许切换执行到其他节点。
            raise ServiceError(
                "invalid_execution_target",
                f"当前会话已锁定执行节点 {self._pinned_node_id!r}，拒绝切换到 {requested_id!r}。",
                http_status=400,
            )
        if self._ai_gateway is not None and hasattr(self._ai_gateway, "record_tool_rule_call"):
            self._ai_gateway.record_tool_rule_call(rule_keys)
        result = target_inner.call(*args, **kwargs)
        if inspect.isasyncgen(result):
            async for chunk in result:
                yield chunk
        else:
            if inspect.isawaitable(result):
                result = await result
            yield result


def _instantiate_node_tool(tool_name: str, *, backend: NodeTunnelBackend, workdir: str) -> ToolBase:
    if tool_name == "Read":
        return Read(backend=backend)
    if tool_name == "NodeListDir":
        return NodeListDirTool(backend=backend)
    if tool_name == "Write":
        return Write(backend=backend)
    if tool_name == "Edit":
        return Edit(backend=backend)
    if tool_name == "PowerShell":
        return PowerShell(cwd=workdir or None, backend=backend)
    return Bash(cwd=workdir or None, backend=backend)


def _with_node_id_schema(
    raw_schema: Any,
    *,
    eligible: list[Any],
    default_node: Any,
) -> dict[str, Any]:
    schema = (
        copy.deepcopy(raw_schema)
        if isinstance(raw_schema, dict)
        else {"type": "object", "properties": {}}
    )
    props = schema.setdefault("properties", {})
    if isinstance(props, dict):
        props["nodeId"] = {
            "type": "string",
            "enum": [n.node_id for n in eligible],
            "description": (
                f"可选：目标执行节点 ID（仅智能选择模式可用）。省略时默认使用 {default_node.name}（{default_node.node_id}）。"
            ),
        }
    return schema


def build_node_execution_tools(
    *,
    node_gateway: Any,
    node_id: str | None,
    tenant_id: str,
    approval_config: dict[str, Any] | None,
    ai_gateway: Any | None = None,
    allowed_tools: list[str] | None = None,
    read_only_only: bool = False,
    allowed_node_ids: Collection[str] | None = None,
    user_id: str | None = None,
    non_interactive: bool = False,
    auto_select_allowed: bool = False,
) -> tuple[list[ToolBase], dict[str, ToolMeta], dict[str, Any]]:
    """Construct policy-aware AgentScope tools bound to a target execution node.

    WHTEST-1049：node_id 为空且 auto_select_allowed（服务端已核实 node.exec / node.manage）
    时进入智能选择模式：列出当前用户可见的全部在线节点（仅 1 个时保持单节点形态；多个时
    提供可选 nodeId 参数由智能体按任务自行选择，审批续跑仍钉住被批准的那台宿主机）。
    无权限或无可用节点 → 空装配，对话照常。
    WHTEST-1054：显式指定的离线节点不再抛错——返回空工具 + 离线 node_info，由系统上下文
    告知模型执行不可用；在线节点中途掉线仍由 call_node 按 node_offline(503) 收口。
    """
    clean_id = str(node_id or "").strip()
    auto_selected = False
    available_nodes: list[Any] = []
    if not clean_id:
        if not auto_select_allowed:
            return [], {}, {}
        lister = getattr(node_gateway, "list_available_nodes", None)
        picker = getattr(node_gateway, "pick_available_node", None)
        if callable(lister):
            available_nodes = list(lister(tenant_id=tenant_id, user_id=user_id) or [])
        node = picker(tenant_id=tenant_id, user_id=user_id) if callable(picker) else None
        if node is None and available_nodes:
            node = available_nodes[0]
        if node is None:
            return [], {}, {}
        if not available_nodes:
            available_nodes = [node]
        auto_selected = True
    else:
        resolve_kwargs: dict[str, Any] = {
            "node_id": clean_id,
            "tenant_id": tenant_id,
        }
        if allowed_node_ids is not None:
            resolve_kwargs["allowed_node_ids"] = allowed_node_ids
        try:
            params = inspect.signature(node_gateway.resolve_node).parameters
            if "user_id" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                resolve_kwargs["user_id"] = user_id
        except (TypeError, ValueError):
            pass
        node = node_gateway.resolve_node(**resolve_kwargs)
    if str(getattr(node, "status", "online")) != "online":
        # 离线：不装配执行工具（避免对必然失败的命令走审批），node_info 保留给系统上下文。
        return [], {}, node.to_public_dict()

    smart_multi_node = auto_selected and len(available_nodes) > 1
    backend_cache: dict[str, NodeTunnelBackend] = {}

    def _backend_for(target_node: Any) -> NodeTunnelBackend:
        cached = backend_cache.get(target_node.node_id)
        if cached is not None:
            return cached
        inst = NodeTunnelBackend(
            node_gateway=node_gateway,
            node_id=target_node.node_id,
            tenant_id=tenant_id,
            os_name=target_node.os_name,
            workdir=target_node.workdir,
            shells=getattr(target_node, "shells", None),
            # 装配路径始终带用户上下文（匿名收敛为 ""，只放行 public），使用点逐次复核。
            user_id=user_id or "",
        )
        backend_cache[target_node.node_id] = inst
        return inst

    def _pick_default(eligible: list[Any]) -> Any:
        for item in eligible:
            if item.node_id == node.node_id:
                return item
        return eligible[0]

    candidates: list[tuple[str, Literal["读", "写"], Literal["always", "never"], list[Any]]] = []
    if smart_multi_node:
        read_nodes = list(available_nodes)
        write_nodes = [n for n in available_nodes if not n.read_only]
        posix_write = [n for n in write_nodes if n.os_name != "nt"]
        nt_write = [n for n in write_nodes if n.os_name == "nt"]
        candidates.append(("Read", "读", "never", read_nodes))
        candidates.append(("NodeListDir", "读", "never", read_nodes))
        if not read_only_only and write_nodes:
            candidates.append(("Write", "写", "never", write_nodes))
            candidates.append(("Edit", "写", "never", write_nodes))
            if posix_write:
                candidates.append(("Bash", "写", "always", posix_write))
            if nt_write:
                candidates.append(("PowerShell", "写", "always", nt_write))
    else:
        candidates.append(("Read", "读", "never", [node]))
        candidates.append(("NodeListDir", "读", "never", [node]))
        if not read_only_only and not node.read_only:
            shell_name = "PowerShell" if node.os_name == "nt" else "Bash"
            candidates.extend(
                [
                    ("Write", "写", "never", [node]),
                    ("Edit", "写", "never", [node]),
                    (shell_name, "写", "always", [node]),
                ]
            )

    display_prefix = {
        "Read": "读取文件",
        "NodeListDir": "浏览目录",
        "Write": "写入文件",
        "Edit": "编辑文件",
        "Bash": "终端执行 (Bash)",
        "PowerShell": "终端执行 (PowerShell)",
    }

    allow_filter = {name.strip() for name in (allowed_tools or []) if str(name).strip()}
    wrapped_tools: list[ToolBase] = []
    tool_meta: dict[str, ToolMeta] = {}

    for tname, mode, approval_flag, eligible in candidates:
        if allow_filter and tname not in allow_filter:
            continue
        default_node = _pick_default(eligible)
        raw_tool = _instantiate_node_tool(
            tname,
            backend=_backend_for(default_node),
            workdir=default_node.workdir,
        )
        display_name = (
            f"{display_prefix[tname]} · 智能选择"
            if smart_multi_node and len(eligible) > 1
            else f"{display_prefix[tname]} · {default_node.name}"
        )
        candidate_keys = (f"node:{default_node.node_id}:{tname}", f"node:{tname}")
        decision = resolve_tool_permission(
            tool_name=f"node:{tname}",
            candidate_rule_keys=candidate_keys,
            source="platform",
            mode=mode,
            tool_approval_flag=approval_flag,
            approval_config=approval_config,
        )
        schema_override = (
            _with_node_id_schema(raw_tool.input_schema, eligible=eligible, default_node=default_node)
            if smart_multi_node and len(eligible) > 1
            else None
        )
        smart_dispatch = (
            {
                "node_gateway": node_gateway,
                "tenant_id": tenant_id,
                "user_id": user_id,
                "default_node_id": default_node.node_id,
                "eligible_ids": frozenset(n.node_id for n in eligible),
                "tool_name": tname,
                "allowed_node_ids": allowed_node_ids,
            }
            if smart_multi_node and len(eligible) > 1
            else None
        )
        wrapped = PolicyAwareNodeTool(
            raw_tool,
            base_decision=decision,
            ai_gateway=ai_gateway,
            rule_keys=(f"node:{tname}", f"node:{default_node.node_id}:{tname}"),
            non_interactive=non_interactive,
            pinned_node_id=None if smart_dispatch is not None else default_node.node_id,
            smart_dispatch=smart_dispatch,
            input_schema_override=schema_override,
        )
        wrapped_tools.append(wrapped)
        tool_meta[tname] = ToolMeta(
            name=tname,
            display_name=display_name,
            source="platform",
            mode=mode,
            server_id=default_node.node_id,
            raw_tool_name=tname,
            rule_keys=(f"node:{tname}", f"node:{default_node.node_id}:{tname}"),
        )

    info = node.to_public_dict()
    if auto_selected:
        info["autoSelected"] = True
        if smart_multi_node:
            info["availableNodes"] = [n.to_public_dict() for n in available_nodes]
    return wrapped_tools, tool_meta, info


def format_node_system_context(node_info: dict[str, Any]) -> str:
    """Build a concise target-host context snippet appended to the Agent system prompt."""
    if str(node_info.get("status") or "online") != "online":
        return (
            "\n\n### 当前执行目标宿主机（Node Tunnel）\n"
            f"- 节点名称：{node_info.get('name')}（ID: `{node_info.get('nodeId')}`）\n"
            "- 状态：离线（未连接控制面）\n"
            "- 本轮未装配任何节点执行工具（Shell / 文件读写不可用）；普通对话照常进行。\n"
            "- 若任务需要在该节点执行命令或读写文件，请如实告知用户：节点离线、任务无法继续执行，"
            "建议上线该节点或在对话框改选其它在线节点；不要虚构执行结果。"
        )
    available = node_info.get("availableNodes")
    if isinstance(available, list) and len(available) > 1:
        lines = [
            "\n\n### 当前执行目标宿主机（Node Tunnel · 智能选择）",
            "- 选择方式：用户未显式指定节点，系统已开放全部有权限的在线节点。"
            f"请根据任务需求（操作系统、工作目录、读写权限）自行选择目标节点，调用工具时传入 `nodeId`；"
            f"省略 `nodeId` 时默认使用推荐节点 `{node_info.get('name')}`（`{node_info.get('nodeId')}`）。",
            "- Linux / macOS 节点请使用 `Bash`，Windows 节点请使用 `PowerShell`；读写文件优先用 `Read` / `Write` / `Edit` / `NodeListDir`。",
            "- 可用在线节点列表：",
        ]
        for item in available:
            if not isinstance(item, dict):
                continue
            item_roots = ", ".join(item.get("allowedRoots") or []) or (item.get("workdir") or "")
            item_shells = ", ".join(item.get("shells") or [])
            ro_tag = "（只读）" if item.get("readOnly") else ""
            lines.append(
                f"  - **{item.get('name')}**（ID: `{item.get('nodeId')}`{ro_tag}）："
                f"OS `{item.get('osName')}` / {item.get('distro') or 'unknown'} / `{item.get('arch') or 'unknown'}`"
                f"；Shell：{item_shells or 'default'}"
                f"；工作目录：`{item.get('workdir') or ''}`"
                f"；允许根目录：{item_roots}"
            )
        return "\n".join(lines)
    roots = ", ".join(node_info.get("allowedRoots") or []) or (node_info.get("workdir") or "")
    shells = ", ".join(node_info.get("shells") or [])
    shell_hint = (
        "请优先使用 `PowerShell` 工具执行命令，路径请使用 Windows 反斜杠风格（如 `D:\\\\...`），"
        "读写文件优先用 `Read` / `Write` / `Edit` / `NodeListDir`。"
        if node_info.get("osName") == "nt"
        else "请使用 `Bash` 执行命令，读写文件优先用 `Read` / `Write` / `Edit` / `NodeListDir`。"
    )
    auto_note = (
        "\n- 选择方式：智能选择（用户未显式指定节点，系统已自动选择当前唯一可用的在线节点）；"
        "如任务需要其它节点，请提示用户在对话框中选择。"
        if node_info.get("autoSelected")
        else ""
    )
    return (
        "\n\n### 当前执行目标宿主机（Node Tunnel）\n"
        f"- 节点名称：{node_info.get('name')}（ID: `{node_info.get('nodeId')}`）\n"
        f"- 操作系统：`{node_info.get('osName')}` / {node_info.get('distro') or 'unknown'} / `{node_info.get('arch') or 'unknown'}`\n"
        f"- 可用 Shell：{shells}\n"
        f"- 默认工作目录：`{node_info.get('workdir') or ''}`\n"
        f"- 允许访问根目录：{roots}\n"
        f"- 操作约定：{shell_hint}"
        f"{auto_note}"
    )
