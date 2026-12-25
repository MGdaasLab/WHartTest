"""Platform MCP JSON-RPC Server and Tool Approval Policy rules."""

from __future__ import annotations

import inspect
import json
import os
import secrets
import time
import weakref
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from wharttest_contracts import ServiceError

from ..mcp_client import MCP_PROTOCOL_VERSION
from .common import (
    _DEFAULT_PLATFORM_ENDPOINT,
    _LEGACY_PLATFORM_ENDPOINT,
)

_PLATFORM_MCP_RATE_WINDOWS: weakref.WeakKeyDictionary[Any, list[float]] = weakref.WeakKeyDictionary()
# WHTEST-1011：未认证（OAuth 前缀令牌）请求的按来源 IP 预限流窗口，与合法客户端共享的
# 全局配额分离——伪造令牌洪泛只压满攻击者自己 IP 的窗口，不能把合法 OAuth 客户端打成 429。
# 结构：服务实例 -> {"sweep_at": float, "ips": {ip: [timestamps]}}，定期清扫 + 条目数有界。
_PLATFORM_MCP_UNAUTH_IP_WINDOWS: weakref.WeakKeyDictionary[Any, dict[str, Any]] = (
    weakref.WeakKeyDictionary()
)
_UNAUTH_IP_WINDOW_SECONDS = 60.0
_UNAUTH_IP_SWEEP_INTERVAL_SECONDS = 60.0
_UNAUTH_IP_MAX_ENTRIES = 4096
# 预限流阈值下限：给合法客户端的 GET/DELETE 会话管理与 POST 配额留足余量；
# 目的是拦匿名洪泛与封顶 PG 查询频率，不是业务配额。
_UNAUTH_IP_MIN_PER_MIN = 120
_LEGACY_DEMO_APPROVAL_TOOLS = frozenset(
    {"web_fetch", "http_request", "db_query", "file_write", "run_command", "git_push", "create_case"}
)
_LEGACY_FAKE_LAST_CALLED = frozenset(
    {"3 小时前", "10-24 11:08", "1 小时前", "10-25 16:44", "昨天 18:20", "12 分钟前", "2 分钟前"}
)
# WHTEST-2425：项目上下文导航工具（wharttest__projects_switch）只改调用者本人的「当前工作区」
# 指针，不读写任何业务数据，目标项目必须对调用者可见（服务端 select_project 按 404 语义拒绝
# 不可见 / 已归档）。外部 MCP 通道没有交互式审批，若按默认「写操作需审批」fail-closed 拦死，
# 外部客户端将永远无法切换项目。这里只对这批导航工具抬起来自「默认策略」的写门禁：工具行上
# 显式配置的「需审批 / 禁止」规则在上游已经生效（本函数更早的分支），管理员仍可单独管住它。
_PLATFORM_MCP_CONTEXT_NAV_TOOLS: frozenset[str] = frozenset({"wharttest__projects_switch"})
_TOOL_SCOPE_PLUGIN_IDS: dict[str, str] = {
    "api_testing": "com.wharttest.api-testing",
    "requirements": "com.wharttest.requirements",
    "requirement": "com.wharttest.requirements",
    "test_cases": "com.wharttest.test-cases",
    "test_case": "com.wharttest.test-cases",
    "ui_automation": "com.wharttest.ui-automation",
    "ui": "com.wharttest.ui-automation",
}


class AiGatewayPlatformMcpApprovalsMixin:
    """Platform MCP JSON-RPC 2.0 endpoint, token/rate-limit guard, and tool approval rules."""

    if TYPE_CHECKING:
        _platform_mcp: dict[str, Any]
        _platform_tool_exposure: dict[str, bool]
        _tool_approval_config: dict[str, Any]
        _tool_last_called: dict[str, str]
        _tool_call_counts: dict[str, int]

        def record_tool_rule_call(self, tool_names: list[str] | tuple[str, ...]) -> None: ...

    @staticmethod
    def _registered_platform_tools() -> list[dict[str, Any]]:
        """实时读取 packages/ai 的工具注册表。"""
        try:
            from wharttest_ai.tools import platform_tool_entries
        except Exception:
            return []
        try:
            return list(platform_tool_entries())
        except Exception:
            return []

    def platform_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        for entry in self._registered_platform_tools():
            item = dict(entry)
            item["exposed"] = self._platform_tool_exposure.get(item["name"], bool(item.get("exposed", True)))
            tools.append(item)
        return tools

    def _resolve_platform_mcp_endpoint(self, base_url: str | None = None) -> str:
        if base_url:
            clean_base = base_url.strip().rstrip("/")
            parsed = urlparse(clean_base)
            hostname = (parsed.hostname or "").lower()
            if (
                parsed.scheme in {"http", "https"}
                and hostname
                and hostname not in {"test", "testserver"}
            ):
                return f"{clean_base}/mcp"
        env_base = os.environ.get("WHARTTEST_PUBLIC_BASE_URL", "").strip().rstrip("/")
        if env_base:
            return f"{env_base}/mcp"
        saved = str(self._platform_mcp.get("endpoint") or "").strip()
        if saved and saved != _LEGACY_PLATFORM_ENDPOINT:
            return saved
        return _DEFAULT_PLATFORM_ENDPOINT

    def _platform_user_tokens(self) -> dict[str, str]:
        """每用户个人访问令牌（user_id → wht_live_* 明文，只在内存与快照里，绝不回显）。

        WHTEST-1301：旧设计只有一枚全局共享令牌（self._platform_mcp["token"]），任何能打开
        「MCP 服务器」页的用户看到 / 重置的都是同一枚——A 轮换后 B 看到的是 A 的新令牌。
        个人令牌按用户隔离；旧共享令牌仅在入站校验里继续放行（存量客户端迁移窗口），不再展示。
        """
        tokens = getattr(self, "_platform_mcp_user_tokens", None)
        if not isinstance(tokens, dict):
            tokens = {}
            self._platform_mcp_user_tokens = tokens
        return tokens

    @staticmethod
    def _mask_platform_token(raw: str) -> str:
        text = (raw or "").strip()
        return f"wht_live_••••••••{text[-4:]}" if text else ""

    def get_platform_mcp(self, *, base_url: str | None = None, user_id: str = "") -> dict[str, Any]:
        tools = self.platform_tools()
        exposed_tools = [t for t in tools if t["exposed"]]
        endpoint = self._resolve_platform_mcp_endpoint(base_url)
        uid = str(user_id or "").strip()
        own_token = str(self._platform_user_tokens().get(uid) or "").strip() if uid else ""
        masked = self._mask_platform_token(own_token)
        public_meta = {k: v for k, v in self._platform_mcp.items() if k != "token"}
        public_meta["endpoint"] = endpoint
        public_meta["authType"] = "OAuth 2.1 / Bearer Token"
        public_meta["rateLimitPerMin"] = 0
        public_meta["hasToken"] = bool(own_token)
        public_meta["maskedToken"] = masked
        public_meta["tokenScope"] = "user"
        # WHTEST-1301 迁移口径：旧共享令牌仍可入站调用（存量客户端不断），但不再对任何人展示。
        public_meta["legacySharedTokenActive"] = bool(
            str(self._platform_mcp.get("token") or "").strip()
        )
        token_headers = {"Authorization": f"Bearer {masked}"} if masked else {}
        client_config = {
            "mcpServers": {
                "wharttest": {
                    "type": "streamable-http",
                    "url": endpoint,
                    **({"headers": token_headers} if token_headers else {}),
                }
            }
        }
        oauth_client_config = {
            "mcpServers": {
                "wharttest": {
                    "type": "streamable-http",
                    "url": endpoint,
                }
            }
        }
        return {
            **public_meta,
            "tools": tools,
            "exposedCount": len(exposed_tools),
            "totalToolsCount": len(tools),
            "clientConfig": client_config,
            "oauthClientConfig": oauth_client_config,
            # 工具为空时的可读说明：端点与令牌已可用，缺的是业务工具插件。
            "emptyHint": ""
            if tools
            else "当前基座未注册任何业务域工具：平台 MCP 端点与令牌已可用，安装提供工具的插件后会自动出现。",
        }

    def toggle_platform_mcp(
        self, enabled: bool, *, base_url: str | None = None, user_id: str = ""
    ) -> dict[str, Any]:
        self._platform_mcp["enabled"] = bool(enabled)
        return self.get_platform_mcp(base_url=base_url, user_id=user_id)

    def regenerate_platform_mcp_token(self, *, user_id: str = "") -> dict[str, Any]:
        """轮换「当前用户自己」的个人访问令牌（WHTEST-1301）；明文只在本次响应出现一次。"""
        uid = str(user_id or "").strip()
        if not uid:
            raise ServiceError(
                "mcp_token_owner_required",
                "缺少当前用户，无法生成个人访问令牌",
                http_status=401,
            )
        raw = f"wht_live_{secrets.token_hex(8)}"
        self._platform_user_tokens()[uid] = raw
        return {
            "ok": True,
            "rawToken": raw,
            "maskedToken": self._mask_platform_token(raw),
            "regeneratedAt": datetime.now(UTC).isoformat(),
        }

    def toggle_platform_mcp_tool(
        self, tool_name: str, exposed: bool, *, base_url: str | None = None, user_id: str = ""
    ) -> dict[str, Any]:
        target = next(
            (t for t in self.platform_tools() if t["name"] == tool_name or t["mcpName"] == tool_name),
            None,
        )
        if not target:
            raise ServiceError("mcp_tool_not_found", f"Platform MCP tool {tool_name!r} not found", http_status=404)
        self._platform_tool_exposure[target["name"]] = bool(exposed)
        return self.get_platform_mcp(base_url=base_url, user_id=user_id)

    def toggle_platform_mcp_tools(
        self, tool_names: list[str], exposed: bool, *, base_url: str | None = None, user_id: str = ""
    ) -> dict[str, Any]:
        """按模块批量开关工具：先整体校验再写入，避免批量中途部分生效。"""
        if not isinstance(tool_names, list):
            raise ServiceError("mcp_tool_names_required", "缺少要操作的工具列表", http_status=400)
        requested = [str(name or "").strip() for name in tool_names]
        names = [name for name in requested if name]
        if not names:
            raise ServiceError("mcp_tool_names_required", "至少选择一个工具", http_status=400)
        by_alias: dict[str, str] = {}
        for tool in self.platform_tools():
            if not isinstance(tool, dict):
                continue
            canonical = str(tool.get("name") or "")
            if not canonical:
                continue
            by_alias[canonical] = canonical
            mcp_name = str(tool.get("mcpName") or "")
            if mcp_name:
                by_alias[mcp_name] = canonical
        missing = [name for name in names if name not in by_alias]
        if missing:
            raise ServiceError(
                "mcp_tool_not_found",
                f"Platform MCP tool not found: {', '.join(missing)}",
                http_status=404,
            )
        for name in names:
            self._platform_tool_exposure[by_alias[name]] = bool(exposed)
        return self.get_platform_mcp(base_url=base_url, user_id=user_id)

    def enforce_platform_mcp_enabled(self) -> None:
        if not self._platform_mcp.get("enabled", True):
            raise ServiceError(
                "mcp_server_disabled",
                "平台 MCP Server 已停用",
                http_status=503,
            )

    def enforce_platform_mcp_quota(self, *, consume_quota: bool = True) -> None:
        """已认证平台 MCP 请求不再限流（保留方法签名兼容调用方）。

        未认证 OAuth 令牌洪泛仍由 enforce_platform_mcp_unauth_ip_limit 按来源 IP 拦截。
        """
        _ = consume_quota
        return

    def enforce_platform_mcp_unauth_ip_limit(self, client_ip: str) -> None:
        """未认证 OAuth 令牌请求在查库前按来源 IP 滑动窗口预限流（WHTEST-1011）。

        保留 WHTEST-808 的边界：匿名洪泛在进入令牌查库前就被 429 拦下，PG 查询频率按 IP 封顶；
        但不再占用合法客户端共享的全局配额。窗口定期清扫、条目有界，防变换来源 IP 撑爆内存。
        """
        rate_limit = max(1, int(self._platform_mcp.get("rateLimitPerMin") or 60))
        limit = max(_UNAUTH_IP_MIN_PER_MIN, 2 * rate_limit)
        key = (client_ip or "unknown").strip()[:64]
        now = time.monotonic()
        cutoff = now - _UNAUTH_IP_WINDOW_SECONDS
        state = _PLATFORM_MCP_UNAUTH_IP_WINDOWS.get(self)
        if state is None:
            state = {"sweep_at": 0.0, "ips": {}}
            _PLATFORM_MCP_UNAUTH_IP_WINDOWS[self] = state
        windows: dict[str, list[float]] = state["ips"]
        if now - state["sweep_at"] >= _UNAUTH_IP_SWEEP_INTERVAL_SECONDS:
            state["sweep_at"] = now
            stale = [k for k, stamps in windows.items() if not stamps or stamps[-1] <= cutoff]
            for k in stale:
                del windows[k]
        if len(windows) >= _UNAUTH_IP_MAX_ENTRIES:
            windows.clear()
        window = [ts for ts in windows.get(key, []) if ts > cutoff]
        if len(window) >= limit:
            windows[key] = window
            raise ServiceError(
                "mcp_rate_limited",
                f"平台 MCP 未认证请求超出来源 IP 限流（{limit} 次/分钟）",
                http_status=429,
            )
        window.append(now)
        windows[key] = window

    def verify_platform_mcp_access(
        self, auth_header: str | None, *, consume_quota: bool = True
    ) -> dict[str, str]:
        """校验静态 Bearer 凭据并返回身份：{"mode": "user"|"legacy", "userId": ...}。

        WHTEST-1301：每用户个人令牌命中即绑定归属账号（与 OAuth 分支同一身份语义，审计与
        工具执行都记到令牌主人名下）；旧全局共享令牌在迁移窗口内继续放行（actor 保持
        mcp:static-token）。两者都不命中 → 401（fail-closed）。
        """
        self.enforce_platform_mcp_enabled()
        raw_hdr = str(auth_header or "").strip()
        scheme, _, provided = raw_hdr.partition(" ")
        provided_tok = provided.strip()
        if scheme.lower() != "bearer" or not provided_tok:
            raise ServiceError(
                "mcp_auth_failed",
                "无效或缺失的平台 MCP 访问令牌",
                http_status=401,
            )
        for uid, token in self._platform_user_tokens().items():
            clean = str(token or "").strip()
            if clean and secrets.compare_digest(provided_tok, clean):
                self.enforce_platform_mcp_quota(consume_quota=consume_quota)
                return {"mode": "user", "userId": uid}
        expected = str(self._platform_mcp.get("token") or "").strip()
        if expected and secrets.compare_digest(provided_tok, expected):
            self.enforce_platform_mcp_quota(consume_quota=consume_quota)
            return {"mode": "legacy", "userId": ""}
        raise ServiceError(
            "mcp_auth_failed",
            "无效或缺失的平台 MCP 访问令牌",
            http_status=401,
        )

    def tool_approval_config_for(self, user_id: str | None = None) -> dict[str, Any]:
        """按当前用户解析审批配置；无用户级配置时回落到平台默认模板。"""
        uid = str(user_id or "").strip()
        if not uid:
            try:
                from ..identity import DEFAULT_ADMIN_USER_ID, current_request_context

                ctx = current_request_context()
                uid = str(getattr(ctx, "user_id", "") or "").strip() or DEFAULT_ADMIN_USER_ID
            except Exception:  # noqa: BLE001 - 无请求上下文时按默认配置解析
                uid = ""
        configs = getattr(self, "_tool_approval_configs", None)
        if uid and isinstance(configs, dict):
            cfg = configs.get(uid)
            if isinstance(cfg, dict):
                return cfg
        default = getattr(self, "_tool_approval_config", None)
        return default if isinstance(default, dict) else {}

    def iter_tool_approval_configs(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        default = getattr(self, "_tool_approval_config", None)
        if isinstance(default, dict):
            out.append(default)
        configs = getattr(self, "_tool_approval_configs", None)
        if isinstance(configs, dict):
            for cfg in configs.values():
                if isinstance(cfg, dict) and all(cfg is not item for item in out):
                    out.append(cfg)
        return out

    @staticmethod
    def _copy_tool_approval_config(cfg: dict[str, Any]) -> dict[str, Any]:
        copied = {key: value for key, value in cfg.items() if key != "rules"}
        rules = cfg.get("rules")
        copied["rules"] = (
            [dict(rule) if isinstance(rule, dict) else rule for rule in rules]
            if isinstance(rules, list)
            else []
        )
        return copied

    def _is_platform_tool_denied_by_policy(
        self,
        tool_name: str,
        *,
        tool_approval: str | None = None,
        tool_mode: str = "读",
        grant_approved: bool = False,
    ) -> str | None:
        cfg = self.tool_approval_config_for()
        default_policy = str(cfg.get("defaultPolicy") or "").strip().lower()
        rules = cfg.get("rules") if isinstance(cfg.get("rules"), list) else []
        explicit_map: dict[str, str] = {}
        for entry in rules:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("tool") or "").strip()
            if not key or key.startswith("__meta__:"):
                continue
            # 前缀规则（prefix:* / prefix-off:*）已随 WHTEST-1348 下线：存量规则行不再参与判定。
            if key.startswith(("prefix:", "prefix-off:", "cmd:")):
                continue
            policy = str(entry.get("policy") or "").strip()
            if policy:
                explicit_map[key] = policy

        deny_policies = {"禁止", "deny"}
        ask_policies = {"需审批", "ask"}
        allow_policies = {"自动通过", "allow"}

        row_policy = explicit_map.get(tool_name, "").strip().lower()
        if row_policy in deny_policies:
            return f"工具 {tool_name} 已被平台安全策略禁止执行。"
        if row_policy in ask_policies:
            if grant_approved:
                return None
            return f"工具 {tool_name} 需要人工审批，外部 MCP 通道不支持交互式审批，已拒绝执行。"

        if row_policy in allow_policies:
            return None
        # 用户在 OAuth 授权页明确勾选的工具即视为对该客户端的一次性授权，
        # 不再因默认"需审批"策略在无交互审批通道中 fail-closed（显式"禁止"仍在此前拦截）。
        if grant_approved:
            return None
        if default_policy not in {"全部自动通过", "allow_all", "auto_approve_all"}:
            if tool_approval == "always":
                return f"工具 {tool_name} 默认需要人工审批确认，外部 MCP 通道已按 fail-closed 策略拒绝执行。"
            if default_policy in {"全部需审批", "ask_all"}:
                return f"全局审批策略要求确认工具 {tool_name}，外部 MCP 通道不支持交互式审批，已拒绝执行。"
            if tool_name in _PLATFORM_MCP_CONTEXT_NAV_TOOLS:
                return None
            # WHTEST-1309: 写工具必须过工具审批——外部 MCP 通道没有交互式审批入口，
            # 默认策略要求写审批（写操作需审批 / 只读自动通过 / 自动审批）时一律 fail-closed 拒绝执行；
            # 显式「自动通过」工具级规则已在上面放行，此处只拦未配置规则的写工具。
            if (
                str(tool_mode or "").strip() == "写"
                and default_policy
                in {"写操作需审批", "只读自动通过", "自动审批", "ask_writes", "write_ask"}
            ):
                return (
                    f"工具 {tool_name} 是写操作，全局审批策略要求写操作人工审批；"
                    "外部 MCP 通道不支持交互式审批，已按 fail-closed 策略拒绝执行。"
                )
        return None

    @staticmethod
    def _tool_allowed_for_scope(entry: dict[str, Any], scope: str | None) -> bool:
        if scope == "mcp:read":
            return str(entry.get("mode") or "") != "写"
        return True

    @staticmethod
    def _tool_allowed_for_grant(entry: dict[str, Any], allowed_tools: list[str] | None) -> bool:
        names = {str(name).strip() for name in (allowed_tools or []) if str(name).strip()}
        if not names:
            return True
        return str(entry.get("name") or "") in names or str(entry.get("mcpName") or "") in names

    @staticmethod
    def _normalize_plugin_key(value: str) -> str:
        cleaned = "".join(ch.lower() if ch.isalnum() else "_" for ch in str(value or ""))
        return "_".join(part for part in cleaned.split("_") if part)

    @classmethod
    def _tool_plugin_key(cls, entry: dict[str, Any]) -> str:
        scope = str(entry.get("scope") or "").strip()
        domain = str(entry.get("domain") or "").strip()
        plugin_id = _TOOL_SCOPE_PLUGIN_IDS.get(scope) or _TOOL_SCOPE_PLUGIN_IDS.get(domain.lower(), "")
        if plugin_id:
            return cls._normalize_plugin_key(plugin_id)
        if domain.lower().startswith("plugin_"):
            return cls._normalize_plugin_key(domain[len("plugin_"):])
        return ""

    @classmethod
    def _tool_plugin_available(
        cls, entry: dict[str, Any], disabled_plugin_ids: list[str] | set[str] | None
    ) -> bool:
        if not disabled_plugin_ids:
            return True
        disabled = {cls._normalize_plugin_key(plugin_id) for plugin_id in disabled_plugin_ids}
        key = cls._tool_plugin_key(entry)
        return not key or key not in disabled

    async def _execute_platform_mcp_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        *,
        scope: str | None = None,
        allowed_tools: list[str] | None = None,
        disabled_plugin_ids: list[str] | set[str] | None = None,
    ) -> dict[str, Any]:
        entry = next(
            (
                t
                for t in self.platform_tools()
                if t.get("name") == tool_name or t.get("mcpName") == tool_name
            ),
            None,
        )
        if not entry or not entry.get("exposed"):
            raise KeyError(tool_name)
        if not self._tool_plugin_available(entry, disabled_plugin_ids):
            raise PermissionError(f"工具 {entry['name']} 所属插件未启用，已拒绝执行。")
        if not self._tool_allowed_for_scope(entry, scope):
            raise PermissionError(
                f"当前授权范围（{scope}）仅允许调用只读工具，已拒绝执行写入工具 {entry['name']}。"
            )
        canonical_name = str(entry["name"])
        if not self._tool_allowed_for_grant(entry, allowed_tools):
            raise PermissionError(f"当前客户端授权未包含工具 {canonical_name}，已拒绝执行。")
        from wharttest_ai.tools import get_platform_tool, platform_mcp_call_channel

        tool_def = get_platform_tool(canonical_name)
        if tool_def is None:
            raise KeyError(canonical_name)
        deny_msg = self._is_platform_tool_denied_by_policy(
            canonical_name,
            tool_approval=getattr(tool_def, "approval", None),
            tool_mode=str(entry.get("mode") or "读"),
            grant_approved=bool(allowed_tools),
        )
        if deny_msg:
            return {"content": [{"type": "text", "text": deny_msg}], "isError": True}
        try:
            parsed = tool_def.input_model.model_validate(arguments or {})
        except Exception as exc:  # noqa: BLE001 - 将 Pydantic 参数校验错误转为 MCP 工具错误
            return {
                "content": [{"type": "text", "text": f"参数校验失败：{exc}"}],
                "isError": True,
            }
        try:
            # 远程通道标记：长任务工具据此改走「立即返回任务句柄」收口（外部客户端的单次
            # 读取超时不可控，阻塞式轮询必被掐断）。进程内通道不经过这里，语义不变。
            with platform_mcp_call_channel():
                raw_result = tool_def.handler(parsed)
                if inspect.isawaitable(raw_result):
                    raw_result = await raw_result
        except ServiceError as exc:
            return {
                "content": [{"type": "text", "text": exc.message or str(exc)}],
                "isError": True,
            }
        except Exception as exc:  # noqa: BLE001 - 工具执行异常不中断 MCP 会话
            return {
                "content": [{"type": "text", "text": f"工具执行失败：{exc}"}],
                "isError": True,
            }
        self.record_tool_rule_call([canonical_name])
        if isinstance(raw_result, str):
            text = raw_result
        else:
            try:
                text = json.dumps(raw_result, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                text = str(raw_result)
        return {"content": [{"type": "text", "text": text}], "isError": False}

    def _build_platform_mcp_protocol_result(
        self,
        method: str,
        *,
        scope: str | None = None,
        allowed_tools: list[str] | None = None,
        disabled_plugin_ids: list[str] | set[str] | None = None,
    ) -> dict[str, Any]:
        if method == "initialize":
            return {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "wharttest-platform-mcp", "version": "3.0.0"},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {
                "tools": [
                    {
                        "name": t["name"],
                        "description": t.get("description") or "",
                        "inputSchema": t.get("inputSchema")
                        or {"type": "object", "properties": {}},
                    }
                    for t in self.platform_tools()
                    if t.get("exposed")
                    and self._tool_allowed_for_scope(t, scope)
                    and self._tool_allowed_for_grant(t, allowed_tools)
                    and self._tool_plugin_available(t, disabled_plugin_ids)
                ]
            }
        raise KeyError(method)

    async def _handle_single_platform_mcp_rpc(
        self,
        msg: Any,
        *,
        scope: str | None = None,
        allowed_tools: list[str] | None = None,
        disabled_plugin_ids: list[str] | set[str] | None = None,
    ) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            req_id = msg.get("id") if isinstance(msg, dict) else None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        method = msg["method"]
        has_id = "id" in msg and msg["id"] is not None
        if not has_id and (method.startswith("notifications/") or "id" not in msg):
            return None
        req_id = msg.get("id")
        params = msg.get("params")
        if method in {"initialize", "ping", "tools/list"}:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": self._build_platform_mcp_protocol_result(
                    method,
                    scope=scope,
                    allowed_tools=allowed_tools,
                    disabled_plugin_ids=disabled_plugin_ids,
                ),
            }
        if method == "tools/call":
            if not isinstance(params, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: expected object"},
                }
            raw_name = params.get("name")
            raw_args = params.get("arguments")
            if not isinstance(raw_name, str) or not raw_name.strip():
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "Invalid params: missing tool name"},
                }
            if raw_args is not None and not isinstance(raw_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: arguments must be an object",
                    },
                }
            tool_name = raw_name.strip()
            try:
                call_result = await self._execute_platform_mcp_tool_call(
                    tool_name,
                    raw_args,
                    scope=scope,
                    allowed_tools=allowed_tools,
                    disabled_plugin_ids=disabled_plugin_ids,
                )
            except PermissionError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32003,
                        "message": str(exc),
                    },
                }
            except KeyError:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": f"Tool {tool_name!r} is not exposed or not found",
                    },
                }
            return {"jsonrpc": "2.0", "id": req_id, "result": call_result}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def sanitize_legacy_tool_approval_state(self) -> bool:
        """Clean legacy demo built-in tools and fake timestamps carried in old PG snapshots."""
        changed = False
        if not hasattr(self, "_tool_last_called") or not isinstance(self._tool_last_called, dict):
            self._tool_last_called = {}
            changed = True
        if not hasattr(self, "_tool_call_counts") or not isinstance(self._tool_call_counts, dict):
            self._tool_call_counts = {}
            changed = True
        raw_tool_total = getattr(self, "_tool_total_calls", None)
        if not isinstance(raw_tool_total, int) or isinstance(raw_tool_total, bool) or raw_tool_total < 0:
            self._tool_total_calls = 0
            changed = True
        ensure_usage = getattr(self, "_ensure_usage_stats", None)
        if callable(ensure_usage):
            if not hasattr(self, "_ai_usage_stats") or not isinstance(self._ai_usage_stats, dict):
                ensure_usage()
                changed = True
            else:
                ensure_usage()
        ensure_daily = getattr(self, "_ensure_daily_activity", None)
        if callable(ensure_daily):
            raw_daily = getattr(self, "_daily_activity", None)
            if not isinstance(raw_daily, dict):
                ensure_daily()
                changed = True
            else:
                ensure_daily()
                # 规范化重建了字典（含把 WHTEST-766 写在桶内的分项抬到旁路属性，WHTEST-792）：
                # 结果必须立刻回写，否则库里的形状一直经不起回滚旧版本，分项会被剥离。
                # 回滚上一版 main 期间旧版本会往桶内新写分项（WHTEST-819）：快照整体 pickle +
                # 逐键 setattr 原样保留对象同一性与形状版本标记，上面的规范化不会重跑，桶内
                # 孤儿分项永不被抬升、读取端只归集旁路属性导致区间排行少计。此钩子只在加载期
                # 跑一次，这里补扫一次桶内是否残留分项，有则清掉形状版本标记强制重跑规范化
                # （分项加法并入旁路、不重复计数），字典被重建即由下面的同一性比较触发回写。
                inline_daily = getattr(self, "_daily_activity", None)
                if isinstance(inline_daily, dict) and any(
                    isinstance(bucket, dict) and ("toolCounts" in bucket or "modelUsage" in bucket)
                    for bucket in inline_daily.values()
                ):
                    self._daily_activity_shape_version = None
                    ensure_daily()
                if getattr(self, "_daily_activity", None) is not raw_daily:
                    changed = True
        for cfg in self.iter_tool_approval_configs():
            raw_rules = cfg.get("rules")
            if not isinstance(raw_rules, list):
                cfg["rules"] = []
                changed = True
                continue
            kept: list[dict[str, Any]] = []
            for rule in raw_rules:
                if not isinstance(rule, dict):
                    changed = True
                    continue
                tname = str(rule.get("tool") or "").strip()
                last_called = str(rule.get("lastCalled") or "").strip()
                is_legacy_demo = tname in _LEGACY_DEMO_APPROVAL_TOOLS and (
                    not rule.get("ruleKind") or last_called in _LEGACY_FAKE_LAST_CALLED
                )
                if is_legacy_demo:
                    changed = True
                    continue
                if last_called in _LEGACY_FAKE_LAST_CALLED:
                    rule["lastCalled"] = "暂无调用"
                    rule.pop("callCount", None)
                    changed = True
                kept.append(rule)
            if len(kept) != len(raw_rules):
                cfg["rules"] = kept
        return changed

    async def handle_platform_mcp_jsonrpc(
        self,
        payload: Any,
        *,
        session_id: str | None = None,
        scope: str | None = None,
        allowed_tools: list[str] | None = None,
        disabled_plugin_ids: list[str] | set[str] | None = None,
    ) -> tuple[dict[str, Any] | list[dict[str, Any]] | None, str]:
        active_session = (session_id or "").strip() or f"wht-mcp-{secrets.token_hex(8)}"
        if isinstance(payload, list):
            if not payload:
                return (
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    },
                    active_session,
                )
            responses: list[dict[str, Any]] = []
            for item in payload:
                reply = await self._handle_single_platform_mcp_rpc(
                    item,
                    scope=scope,
                    allowed_tools=allowed_tools,
                    disabled_plugin_ids=disabled_plugin_ids,
                )
                if reply is not None:
                    responses.append(reply)
            return (responses or None), active_session
        if isinstance(payload, dict):
            return (
                await self._handle_single_platform_mcp_rpc(
                    payload,
                    scope=scope,
                    allowed_tools=allowed_tools,
                    disabled_plugin_ids=disabled_plugin_ids,
                )
            ), active_session
        return (
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            },
            active_session,
        )

    def test_platform_mcp_endpoint(
        self,
        *,
        base_url: str | None = None,
        disabled_plugin_ids: list[str] | set[str] | None = None,
    ) -> dict[str, Any]:
        state = self.get_platform_mcp(base_url=base_url)
        if not state["enabled"]:
            return {
                "ok": False,
                "emptyHint": state["emptyHint"],
                "measured": False,
                "endpoint": state["endpoint"],
                "transport": state["transport"],
                "exposedTools": [],
                "latencyMs": None,
            }
        t0 = time.perf_counter()
        self.verify_platform_mcp_access(
            f"Bearer {self._platform_mcp.get('token') or ''}",
            consume_quota=False,
        )
        self._build_platform_mcp_protocol_result("initialize")
        listed = self._build_platform_mcp_protocol_result(
            "tools/list", disabled_plugin_ids=disabled_plugin_ids
        )
        latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
        return {
            "ok": True,
            "emptyHint": state["emptyHint"],
            "measured": True,
            "endpoint": state["endpoint"],
            "transport": state["transport"],
            "exposedTools": [t["name"] for t in listed["tools"]],
            "latencyMs": latency_ms,
        }

    # ------------------------------------------------------------------
    # 6. Tool Approval Rules
    # ------------------------------------------------------------------
    _NODE_BARE_TOOL_NAMES: frozenset[str] = frozenset(
        {"Read", "NodeListDir", "Write", "Edit", "Bash", "PowerShell"}
    )

    @classmethod
    def _normalize_approval_rule_key(cls, raw_tool: Any, category: Any = None) -> str:
        tname = str(raw_tool or "").strip()
        if (
            tname in cls._NODE_BARE_TOOL_NAMES
            and str(category or "").strip() == "执行节点"
        ):
            return f"node:{tname}"
        return tname

    def get_tool_approval_rules(self, user_id: str | None = None) -> dict[str, Any]:
        last_called = getattr(self, "_tool_last_called", {})
        raw_call_counts = getattr(self, "_tool_call_counts", {})
        call_count_map = (
            {
                str(k).strip(): v
                for k, v in raw_call_counts.items()
                if str(k).strip() and isinstance(v, int) and not isinstance(v, bool) and v > 0
            }
            if isinstance(raw_call_counts, dict)
            else {}
        )
        try:
            from wharttest_ai.builtin_tools import list_builtin_tool_metadata

            builtin_tools = list_builtin_tool_metadata()
        except Exception:  # noqa: BLE001
            builtin_tools = []
        cfg = self.tool_approval_config_for(user_id)
        normalized_rules: list[dict[str, Any]] = []
        for r in cfg.get("rules", []):
            if not isinstance(r, dict):
                continue
            item = dict(r)
            norm_tool = self._normalize_approval_rule_key(item.get("tool"), item.get("category"))
            if norm_tool:
                item["tool"] = norm_tool
            normalized_rules.append(item)
        out = {
            **cfg,
            "rules": normalized_rules,
            "lastCalledMap": dict(last_called) if isinstance(last_called, dict) else {},
            "callCountMap": call_count_map,
            "builtinTools": builtin_tools,
        }
        # 旧版独立的 AI 自动审批开关 / 审批模型已收口为 defaultPolicy=「自动审批」且跟随对话模型。
        out.pop("aiAutoApproval", None)
        out.pop("aiAutoApprovalModelId", None)
        return out

    def update_tool_approval_rules(
        self, payload: dict[str, Any], *, user_id: str | None = None
    ) -> dict[str, Any]:
        if not hasattr(self, "_tool_last_called") or not isinstance(self._tool_last_called, dict):
            self._tool_last_called = {}
        if not hasattr(self, "_tool_call_counts") or not isinstance(self._tool_call_counts, dict):
            self._tool_call_counts = {}
        uid = str(user_id or "").strip()
        if not uid:
            try:
                from ..identity import DEFAULT_ADMIN_USER_ID, current_request_context

                ctx = current_request_context()
                uid = str(getattr(ctx, "user_id", "") or "").strip() or DEFAULT_ADMIN_USER_ID
            except Exception:  # noqa: BLE001
                uid = ""
        if uid:
            configs = getattr(self, "_tool_approval_configs", None)
            if not isinstance(configs, dict):
                self._tool_approval_configs = {}
                configs = self._tool_approval_configs
            target = configs.get(uid)
            if not isinstance(target, dict):
                target = self._copy_tool_approval_config(self._tool_approval_config)
                configs[uid] = target
        else:
            target = self._tool_approval_config
        for legacy_key in ("aiAutoApproval", "aiAutoApprovalModelId"):
            target.pop(legacy_key, None)
            self._tool_approval_config.pop(legacy_key, None)
        for key in ("defaultPolicy", "scope", "notification", "timeoutMinutes", "aiJudgeEnabled"):
            if key in payload:
                target[key] = payload[key]
        if "rules" in payload and isinstance(payload["rules"], list):
            rules_list: list[dict[str, Any]] = target.setdefault("rules", [])
            for existing_rule in rules_list:
                if isinstance(existing_rule, dict):
                    existing_rule["tool"] = self._normalize_approval_rule_key(
                        existing_rule.get("tool"), existing_rule.get("category")
                    )
            rule_map = {
                str(r.get("tool") or "").strip(): r
                for r in rules_list
                if isinstance(r, dict) and r.get("tool")
            }
            for upd in payload["rules"]:
                if not isinstance(upd, dict):
                    continue
                tname = self._normalize_approval_rule_key(upd.get("tool"), upd.get("category"))
                if not tname:
                    continue
                if "policy" in upd:
                    policy_val = str(upd.get("policy") or "").strip()
                    if not policy_val:
                        # 传空策略表示移除该工具的显式规则，恢复沿用当前用户的 defaultPolicy。
                        if tname in rule_map:
                            rules_list[:] = [
                                r
                                for r in rules_list
                                if str(r.get("tool") or "").strip() != tname
                            ]
                            rule_map.pop(tname, None)
                        continue
                    if tname in rule_map:
                        rule_map[tname]["policy"] = policy_val
                        for meta_key in ("category", "risk"):
                            if upd.get(meta_key):
                                rule_map[tname][meta_key] = upd[meta_key]
                    else:
                        new_rule = dict(upd)
                        new_rule["tool"] = tname
                        new_rule["policy"] = policy_val
                        rules_list.append(new_rule)
                        rule_map[tname] = new_rule
                elif tname not in rule_map:
                    new_rule = dict(upd)
                    new_rule["tool"] = tname
                    rules_list.append(new_rule)
                    rule_map[tname] = new_rule
        return self.get_tool_approval_rules(user_id=uid or None)
