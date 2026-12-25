"""通知管理（服务 · notifications）回归。

覆盖：
1. 事件目录：每条路由绑定都对应真实存在的控制面写路由，同一路由按请求体细分事件；
2. 渠道：站内信内置单例恒启用且不可改删，邮件 / Webhook 配置校验、密钥脱敏与留空保留；
3. 规则：事件 / 通道 / 接收人校验，接收人候选不依赖用户管理权限；
4. 分发：写请求成功后按规则落站内信（全体 / 角色 / 组织 / 指定成员 / 操作人），登录成功 / 失败 / 锁定，
   通道停用与规则停用不投递，去重窗口折叠重复事件，自定义模板渲染；
5. 投递 worker：Webhook 签名与请求头、失败退避重试与死信、手动重发、自定义请求体；邮件 SMTP 各类结果；
6. 权限与脱敏：notification.manage 门禁、个人收件箱隔离、操作日志里不出现明文密钥；
7. PG 真实落表与重启存活（postgres_test_dsn，无 PG 自动 skip），以及 PG 不可用时的降级口径。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import smtplib
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_services.notifications import (
    EVENTS,
    ROUTE_BINDINGS,
    CoreNotificationService,
    events_for_route,
    match_route,
)
from wharttest_services.notifications.catalog import FACT_LABELS, GROUPS, event_spec
from wharttest_services.notifications.service import MAX_ATTEMPTS

ADMIN_PWD = "123456"
PWD = "Notify#2026"
ADMIN_EMAIL = "admin@admin.com"


# ----------------------------------------------------------------------
# 测试替身
# ----------------------------------------------------------------------
class _HookServer:
    """本地 Webhook 接收端：可切换响应状态 / 响应体 / 延迟，记录收到的请求。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        # 响应体：固定字节，或按请求路径生成的函数（模拟把请求路径回显出来的 404 页面）。
        self.body: bytes | Any = b"ok"
        # 响应前的延迟（秒）：用来制造「发送进行中」的窗口（停机收尾用例）。
        self.delay = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length)
                outer.requests.append(
                    {
                        "body": body,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "path": self.path,
                    }
                )
                if outer.delay:
                    time.sleep(outer.delay)
                payload = outer.body(self.path) if callable(outer.body) else outer.body
                try:
                    self.send_response(outer.status)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except OSError:
                    pass  # 客户端在延迟期间断开（停机取消用例）：接收端照常服务下一个请求

            def log_message(self, *_args: Any) -> None:
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/hook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def wait_for(self, count: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if len(self.requests) >= count:
                return True
            time.sleep(0.02)
        return len(self.requests) >= count


async def _await_hook_request(hook_server: _HookServer, count: int = 1, timeout: float = 5.0) -> None:
    """异步等待接收端收到请求。

    ``hook_server.wait_for`` 是同步轮询，只能在事件循环之外用：放在协程里会把后台 worker 任务
    一起卡住，反而永远等不到「发送正在进行中」。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(hook_server.requests) < count:
        await asyncio.sleep(0.02)
    assert len(hook_server.requests) >= count, "发送正在进行中"


class _FakeSmtp:
    """SMTP 替身：记录会话步骤与邮件原文，可模拟认证失败 / 连接失败 / 发件人被拒。"""

    behaviour: dict[str, Any] = {}
    sent: list[dict[str, Any]] = []

    def __init__(self, host: str, port: int, timeout: float = 10.0, context: Any = None) -> None:
        if self.behaviour.get("connect_error"):
            raise ConnectionRefusedError(f"cannot connect to {host}:{port}")
        self.host = host
        self.port = port
        self.from_addr = ""
        self.rcpt_to = ""

    def __enter__(self) -> _FakeSmtp:
        return self

    def __exit__(self, *_exc: Any) -> bool:
        return False

    def ehlo(self) -> tuple[int, bytes]:
        return 250, b"ok"

    def starttls(self, context: Any = None) -> tuple[int, bytes]:
        return 220, b"ready"

    def login(self, user: str, password: str) -> tuple[int, bytes]:
        if self.behaviour.get("auth_fail"):
            raise smtplib.SMTPAuthenticationError(535, b"5.7.8 Authentication failed")
        return 235, b"ok"

    def mail(self, from_addr: str) -> tuple[int, bytes]:
        if self.behaviour.get("refuse_sender"):
            return 550, b"sender refused"
        self.from_addr = from_addr
        return 250, b"ok"

    def rcpt(self, to: str) -> tuple[int, bytes]:
        self.rcpt_to = to
        return 250, b"ok"

    def data(self, body: bytes) -> tuple[int, bytes]:
        _FakeSmtp.sent.append(
            {
                "from": self.from_addr,
                "to": self.rcpt_to,
                "raw": body,
                "host": self.host,
                "port": self.port,
            }
        )
        return 250, b"2.0.0 OK: queued as 1A2B3C"


@pytest.fixture
def hook_server():
    server = _HookServer()
    yield server
    server.close()


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[_FakeSmtp]:
    _FakeSmtp.behaviour = {}
    _FakeSmtp.sent = []
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    return _FakeSmtp


# ----------------------------------------------------------------------
# 辅助函数
# ----------------------------------------------------------------------
def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, role_code: str, permissions: list[str], email: str) -> str:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": role_code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


def _channel_payload(kind: str, name: str, config: dict[str, Any] | None) -> dict[str, Any]:
    if config is None:
        config = {"url": "https://hooks.example.com/robot/send?access_token=abcd1234"}
    return {"kind": kind, "name": name, "config": config}


def _rule_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "测试规则",
        "events": ["user.invited"],
        "channels": ["inapp"],
        "recipients": {"mode": "actor"},
        "dedupeMinutes": 0,
    }
    payload.update(overrides)
    return payload


def _add_channel(
    client: Any, kind: str = "webhook", name: str = "测试通道", config: dict[str, Any] | None = None
) -> dict[str, Any]:
    resp = client.post("/api/v1/notifications/channels", json=_channel_payload(kind, name, config))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _add_rule(client: Any, **overrides: Any) -> dict[str, Any]:
    resp = client.post("/api/v1/notifications/rules", json=_rule_payload(**overrides))
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _aadd_channel(
    client: Any, kind: str = "webhook", name: str = "测试通道", config: dict[str, Any] | None = None
) -> dict[str, Any]:
    resp = await client.post(
        "/api/v1/notifications/channels", json=_channel_payload(kind, name, config)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _aadd_rule(client: Any, **overrides: Any) -> dict[str, Any]:
    resp = await client.post("/api/v1/notifications/rules", json=_rule_payload(**overrides))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _inbox(client: Any, **params: Any) -> dict[str, Any]:
    resp = client.get("/api/v1/notifications/me", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _ainbox(client: Any, **params: Any) -> dict[str, Any]:
    resp = await client.get("/api/v1/notifications/me", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _alog(client: Any, **params: Any) -> dict[str, Any]:
    resp = await client.get("/api/v1/notifications/deliveries", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _force_due(app: Any, delivery_id: str) -> None:
    """把一条等待重试的记录拨到「已到期」（测试里不真的等 30 秒 / 2 分钟 / 10 分钟）。"""
    service = app.state.runtime.core.notifications
    service.store._deliveries[delivery_id]["next_attempt_at"] = ""
    service._pending[delivery_id] = 0.0


async def _drain(app: Any) -> int:
    """直接驱动一轮后台投递（异步用例没有 lifespan，worker 不会自己跑）。"""
    return await app.state.runtime.core.notifications.process_due()


# ----------------------------------------------------------------------
# 1. 事件目录
# ----------------------------------------------------------------------
def _iter_app_routes(routes: Any) -> Any:
    """展开 FastAPI 惰性 `_IncludedRouter` / `Mount` 子路由，覆盖独立 `APIRouter` 注册的端点。"""
    for route in routes:
        candidates = getattr(route, "effective_candidates", None)
        if callable(candidates):
            yield from _iter_app_routes(candidates())
            continue
        yield route


def test_every_route_binding_matches_a_real_control_plane_route() -> None:
    """绑定的路由模板必须真实存在：接口改名 / 下线后，目录不能留下指向空路由的事件。"""
    app = create_app()
    routes = {
        (method, str(route.path))
        for route in _iter_app_routes(app.routes)
        for method in sorted(getattr(route, "methods", None) or [])
        if method in ("POST", "PUT", "PATCH", "DELETE")
    }
    stale = [
        (binding.method, binding.template)
        for binding in ROUTE_BINDINGS
        if (binding.method, binding.template) not in routes
    ]
    assert stale == [], f"事件目录绑定了不存在的写路由：{stale}"


def test_event_catalog_is_internally_consistent() -> None:
    keys = [spec.key for spec in EVENTS]
    assert len(keys) == len(set(keys)), "事件键必须唯一"
    groups = {group.key for group in GROUPS}
    bound = {binding.event for binding in ROUTE_BINDINGS}
    for spec in EVENTS:
        assert spec.group in groups, spec.key
        assert spec.label_zh and spec.label_en and spec.verb_zh and spec.verb_en, spec.key
        assert spec.level in ("info", "warning", "critical"), spec.key
        assert all(fact in FACT_LABELS for fact in spec.facts), spec.key
    # 登录类事件与对话工具审批（待审批 / 已决定）由对话路由显式触发，不走路由绑定；其余事件都必须有绑定，否则规则订阅了也永远不会触发。
    # project.member_role_changed 由整份替换成员的路由按请求前后的角色差集合成（WHTEST-1107），没有单成员改角色的路由。
    # 主动唤醒回合收尾事件由 proactive_runtime 显式触发（NOTIFICATIONS.md §12.5），同样不绑路由。
    explicit = {
        "auth.login",
        "auth.login_failed",
        "auth.account_locked",
        "tool_approval.decided",
        "tool_approval.requested",
        "project.member_role_changed",
        "wakeup.turn_completed",
        "wakeup.turn_failed",
    }
    unbound = sorted(set(keys) - bound - explicit)
    assert unbound == [], f"这些事件没有任何触发点：{unbound}"


def test_catalog_has_no_events_without_a_platform_operation() -> None:
    """通知管理只列平台真有操作入口的事件（WHTEST-1106）。

    解锁账号、单点登录提供方管理、审批中心单据、授权席位导入 / 分配 / 回收这些接口还在，
    但平台上没有对应的操作入口；事件保留会让管理员给不存在的功能配策略。等操作入口交付时
    再随 UI 一起登记。平台的新建用户操作则按实际动作命名为「新建成员」。
    「变更插件配置」随插件抽屉的「菜单与挂载位置」改为只读展示（WHTEST-1109）后同样没有
    操作入口：`/plugins/{id}/config` 与 placement 的写路由只剩 API，界面不再调用，一并下线，
    等插件配置编辑入口交付时再登记。
    """
    removed = {
        "user.unlocked",
        "sso.created",
        "sso.updated",
        "sso.toggled",
        "sso.default_changed",
        "sso.deleted",
        "approval.created",
        "approval.approved",
        "approval.rejected",
        "approval.forwarded",
        "approval.reminded",
        "approval.withdrawn",
        "license.imported",
        "license.seat_assigned",
        "license.seats_reclaimed",
        "license.seat_revoked",
        "plugin.config_changed",
    }
    keys = {spec.key for spec in EVENTS}
    assert removed.isdisjoint(keys), sorted(removed & keys)
    assert {"tool_approval.decided", "tool_approval.requested"} <= keys
    invited = event_spec("user.invited")
    assert invited is not None and (invited.label_zh, invited.verb_zh) == ("新建成员", "新建了成员")


def test_route_matching_refines_event_by_request_body() -> None:
    update = ("PUT", "/api/v1/users/{user_id}")
    assert match_route(*update, {"status": "disabled"}) == "user.disabled"
    assert match_route(*update, {"role": "viewer"}) == "user.role_changed"
    assert match_route(*update, {"displayName": "新名字"}) == "user.updated"
    assert match_route("PATCH", update[1], None) == "user.updated"
    assert (
        match_route("PUT", "/api/v1/roles/{role_id}", {"permissions": ["project.view"]})
        == "role.permissions_changed"
    )
    assert match_route("PUT", "/api/v1/roles/{role_id}", {"name": "新角色名"}) == "role.updated"
    tool = ("POST", "/api/v1/chat/sessions/{session_id}/approvals/{request_id}")
    # 对话工具审批挂在流式响应上：由审批路由显式触发，不走路由绑定（否则断流时事件丢失，或触发两次）。
    assert match_route(*tool, {"decision": "deny"}) is None
    assert match_route(tool[0], tool[1] + "/stream", {"decision": "deny"}) is None
    # 未登记的路由不产生事件；预判函数返回该路由可能出现的全部变体。
    assert match_route("POST", "/api/v1/chat/quick", {}) is None
    assert set(events_for_route(*update)) == {"user.disabled", "user.role_changed", "user.updated"}
    # API Key：撤销即删行，只有这一条路由、一个事件。
    assert match_route("DELETE", "/api/v1/api-keys/{key_id}", None) == "apikey.revoked"


# ----------------------------------------------------------------------
# 2. 渠道
# ----------------------------------------------------------------------
def test_inapp_channel_is_a_builtin_singleton_that_cannot_be_changed() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        data = client.get("/api/v1/notifications/channels").json()
        # 零演示数据：新部署只有内置的站内信，没有任何邮件 / Webhook 通道与规则。
        assert data["total"] == 1
        inapp = data["items"][0]
        assert (inapp["id"], inapp["kind"], inapp["builtin"], inapp["enabled"]) == (
            "inapp",
            "inapp",
            True,
            True,
        )
        meta = client.get("/api/v1/notifications/meta").json()
        assert [kind["key"] for kind in meta["channelKinds"]] == ["email", "webhook"], (
            "站内信不出现在新增通道的类型里"
        )
        assert meta["inappChannelId"] == "inapp"
        assert client.get("/api/v1/notifications/rules").json()["total"] == 0

        duplicated = client.post(
            "/api/v1/notifications/channels",
            json={"kind": "inapp", "name": "又一个站内信", "config": {}},
        )
        assert duplicated.status_code == 400
        assert duplicated.json()["code"] == "notification_channel_builtin_protected"
        assert (
            client.post(
                "/api/v1/notifications/channels/inapp/toggle", json={"enabled": False}
            ).status_code
            == 400
        )
        assert client.delete("/api/v1/notifications/channels/inapp").status_code == 400
        assert (
            client.put("/api/v1/notifications/channels/inapp", json={"name": "改名"}).status_code
            == 400
        )
        assert client.get("/api/v1/notifications/channels").json()["items"][0]["enabled"] is True


@pytest.mark.parametrize(
    ("config", "field"),
    [
        ({"host": "", "fromAddress": "noreply@example.com"}, "host"),
        ({"host": "smtp.example.com", "port": 70000, "fromAddress": "noreply@example.com"}, "port"),
        ({"host": "smtp.example.com", "fromAddress": "not-an-email"}, "fromAddress"),
        (
            {"host": "smtp.example.com", "fromAddress": "noreply@example.com", "security": "magic"},
            "security",
        ),
        (
            {
                "host": "smtp.example.com",
                "fromAddress": "noreply@example.com",
                "recipients": ["bad-email"],
            },
            "recipients",
        ),
    ],
)
def test_email_channel_rejects_invalid_config_and_names_the_field(
    config: dict[str, Any], field: str
) -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        resp = client.post(
            "/api/v1/notifications/channels",
            json={"kind": "email", "name": "邮件", "config": config},
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "notification_channel_invalid"
        assert body["data"]["field"] == field
        assert client.get("/api/v1/notifications/channels").json()["total"] == 1


def test_email_password_is_masked_kept_when_left_blank_and_cleared_by_null() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        created = _add_channel(
            client,
            "email",
            "质量工程邮件组",
            {
                "host": "smtp.example.com",
                "port": 465,
                "security": "ssl",
                "username": "qa",
                "password": "SmtpPass#2026",
                "fromAddress": "qa-noreply@example.com",
                "recipients": ["oncall@example.com", "qa-team@example.com"],
            },
        )
        config = created["config"]
        assert config["hasPassword"] is True
        assert config["passwordMasked"] == "Smt••••2026"
        assert config["recipients"] == ["oncall@example.com", "qa-team@example.com"]
        assert "SmtpPass" not in json.dumps(created, ensure_ascii=False)

        # 编辑时密码留空：保留原密码，其余字段按请求体更新。
        updated = client.put(
            f"/api/v1/notifications/channels/{created['id']}",
            json={"config": {"fromAddress": "dev-noreply@example.com"}},
        )
        assert updated.status_code == 200, updated.text
        view = updated.json()
        assert view["config"]["fromAddress"] == "dev-noreply@example.com"
        assert view["config"]["host"] == "smtp.example.com"
        assert view["config"]["hasPassword"] is True
        stored = app.state.runtime.core.notifications._channels[created["id"]]["config"]
        assert stored["password"] == "SmtpPass#2026"

        # 显式 null 才清除；留空字符串同样表示保留。
        kept = client.put(
            f"/api/v1/notifications/channels/{created['id']}", json={"config": {"password": ""}}
        ).json()
        assert kept["config"]["hasPassword"] is True
        cleared = client.put(
            f"/api/v1/notifications/channels/{created['id']}", json={"config": {"password": None}}
        ).json()
        assert cleared["config"]["hasPassword"] is False
        assert cleared["config"]["passwordMasked"] == ""


def test_webhook_url_headers_and_secret_are_masked_in_every_response() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        created = _add_channel(
            client,
            "webhook",
            "运维群",
            {
                "url": "https://oapi.dingtalk.com/robot/send?access_token=0123456789abcdef&sign=zz-signature",
                "secret": "dingtalk-secret",
                "headers": {"X-Auth": "token-value"},
            },
        )
        config = created["config"]
        assert config["url"] == "https://oapi.dingtalk.com/robot/send?access_token=***&sign=***"
        assert config["urlHost"] == "oapi.dingtalk.com"
        assert config["headerNames"] == ["x-auth"]
        assert (config["hasHeaders"], config["hasSecret"]) == (True, True)
        dumped = json.dumps(client.get("/api/v1/notifications/channels").json())
        for secret in ("0123456789abcdef", "zz-signature", "dingtalk-secret", "token-value"):
            assert secret not in dumped

        # 飞书 / Slack 把密钥放在路径末段：长的不透明令牌只留末 4 位。
        feishu = _add_channel(
            client,
            "webhook",
            "飞书",
            {
                "url": "https://open.feishu.cn/open-apis/bot/v2/hook/2d4e6f80-9a1b-3c4d-5e6f-708192a3b4c5"
            },
        )
        assert feishu["config"]["url"] == "https://open.feishu.cn/open-apis/bot/v2/hook/…****b4c5"
        # 普通的短路径完整显示，方便管理员核对地址。
        plain = _add_channel(
            client, "webhook", "内部系统", {"url": "https://ci.example.com/api/notify"}
        )
        assert plain["config"]["url"] == "https://ci.example.com/api/notify"


@pytest.mark.parametrize(
    ("config", "field"),
    [
        ({"url": ""}, "url"),
        ({"url": "ftp://example.com/hook"}, "url"),
        ({"url": "https://user:pass@example.com/hook"}, "url"),
        ({"url": "https://example.com/hook", "payloadTemplate": '{"a":'}, "payloadTemplate"),
        ({"url": "https://example.com/hook", "headers": {"Host": "evil.example.com"}}, "headers"),
        ({"url": "https://example.com/hook", "timeoutSeconds": 99}, "timeoutSeconds"),
    ],
)
def test_webhook_channel_rejects_unsafe_config(config: dict[str, Any], field: str) -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        resp = client.post(
            "/api/v1/notifications/channels",
            json={"kind": "webhook", "name": "钩子", "config": config},
        )
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "notification_channel_invalid"
        assert body["data"]["field"] == field


def test_unknown_channel_kind_and_missing_channel_are_reported() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        unknown = client.post(
            "/api/v1/notifications/channels",
            json={"kind": "carrier-pigeon", "name": "x", "config": {}},
        )
        assert unknown.status_code == 400
        assert unknown.json()["code"] == "notification_channel_kind_unknown"
        missing = client.delete("/api/v1/notifications/channels/ch-missing")
        assert missing.status_code == 404
        assert missing.json()["code"] == "notification_channel_not_found"


def test_new_channel_can_be_created_disabled() -> None:
    """新增通道弹窗里的「启用该通道」开关必须生效：关着保存的通道不能一建出来就启用。"""
    app = create_app()
    with AsgiTestClient(app) as client:
        staged = client.post(
            "/api/v1/notifications/channels",
            json={
                "kind": "webhook",
                "name": "备用通道",
                "config": {"url": "https://hooks.example.com/send"},
                "enabled": False,
            },
        )
        assert staged.status_code == 200, staged.text
        assert staged.json()["enabled"] is False
        staged_id = staged.json()["id"]
        # 规则可以引用它，但停用的通道不投递。
        rule = _add_rule(client, events=["system.config_changed"], channels=[staged_id])
        assert client.put("/api/v1/system/config", json={"theme": "dark"}).status_code == 200
        assert client.get("/api/v1/notifications/deliveries").json()["total"] == 0
        assert (
            client.post(f"/api/v1/notifications/channels/{staged_id}/toggle", json={"enabled": True}).status_code
            == 200
        )
        listed = next(
            item
            for item in client.get("/api/v1/notifications/channels").json()["items"]
            if item["id"] == staged_id
        )
        assert (listed["enabled"], listed["ruleCount"]) == (True, 1)
        assert rule["channels"] == [staged_id]
        # 缺省仍然启用；开关只接受布尔值。
        default = _add_channel(client, "webhook", "默认通道", {"url": "https://hooks.example.com/send"})
        assert default["enabled"] is True
        invalid = client.post(
            "/api/v1/notifications/channels",
            json={
                "kind": "webhook",
                "name": "x",
                "config": {"url": "https://hooks.example.com/send"},
                "enabled": "no",
            },
        )
        assert invalid.status_code == 400
        assert invalid.json()["data"]["field"] == "enabled"


def test_deleting_a_channel_keeps_rules_and_they_skip_it() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        channel = _add_channel(client)
        rule = _add_rule(client, channels=["inapp", channel["id"]])
        listed = client.get("/api/v1/notifications/channels").json()
        assert (
            next(item for item in listed["items"] if item["id"] == channel["id"])["ruleCount"] == 1
        )
        deleted = client.delete(f"/api/v1/notifications/channels/{channel['id']}")
        assert deleted.status_code == 200
        assert deleted.json() == {"ok": True, "deletedChannelId": channel["id"], "affectedRules": 1}
        # 规则配置保持不变（悬空引用），站内信照常投递。
        kept = client.get("/api/v1/notifications/rules").json()["items"]
        assert kept[0]["channels"] == rule["channels"]
        invited = client.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200
        assert _inbox(client)["total"] == 1


def test_a_retired_event_keeps_old_rules_editable_and_is_dropped_on_save() -> None:
    """事件从目录里下线后（如 apikey.deleted 随 /permanent 路由一起摘掉），存量规则里留下的那个键不该把规则锁死：
    列表不再下发它（编辑器据此刻画表单）；原样带回它或只改名字的保存照常通过，顺手把它清掉；
    清掉以后它就是「这次提交新出现的未登记事件」，照旧被拒；只订阅了它的规则开关照常，再保存前要先重新选事件。"""
    retired = "apikey.deleted"
    assert event_spec(retired) is None  # 前提：它确实已不在目录里

    app = create_app()
    rules = app.state.runtime.core.notifications._rules
    with AsgiTestClient(app) as client:
        rule = _add_rule(client, events=["apikey.revoked"])
        only_retired = _add_rule(client, name="只订阅了失效事件", events=["apikey.created"])
        # 模拟旧版本保存的规则：存量里还带着后来下线的事件
        rules[rule["id"]]["events"] = ["apikey.revoked", retired]
        rules[only_retired["id"]]["events"] = [retired]

        listed = {
            item["id"]: item for item in client.get("/api/v1/notifications/rules").json()["items"]
        }
        assert listed[rule["id"]]["events"] == ["apikey.revoked"]
        assert listed[only_retired["id"]]["events"] == []

        # 原样带回存量里的失效键不算新加：保存通过，并把它清掉
        echoed = client.put(
            f"/api/v1/notifications/rules/{rule['id']}",
            json={"name": "改个名字", "events": ["apikey.revoked", retired]},
        )
        assert echoed.status_code == 200, echoed.text
        assert echoed.json()["events"] == ["apikey.revoked"]
        renamed = client.put(
            f"/api/v1/notifications/rules/{rule['id']}", json={"name": "再改个名字"}
        )
        assert (renamed.status_code, renamed.json()["name"]) == (200, "再改个名字")

        # 清掉以后再提交它：是这次提交新出现的未登记事件，照旧被拒
        again = client.put(
            f"/api/v1/notifications/rules/{rule['id']}",
            json={"events": ["apikey.revoked", retired]},
        )
        assert (again.status_code, again.json()["data"]["field"]) == (400, "events")

        # 只订阅了失效事件的规则：开关不走校验、照常可用；再保存前要先重新选事件
        toggled = client.post(
            f"/api/v1/notifications/rules/{only_retired['id']}/toggle", json={"enabled": False}
        )
        assert (toggled.status_code, toggled.json()["enabled"]) == (200, False)
        blocked = client.put(
            f"/api/v1/notifications/rules/{only_retired['id']}", json={"name": "改不动"}
        )
        assert (blocked.status_code, blocked.json()["data"]["field"]) == (400, "events")
        fixed = client.put(
            f"/api/v1/notifications/rules/{only_retired['id']}",
            json={"name": "改动了", "events": ["user.invited"]},
        )
        assert fixed.status_code == 200, fixed.text
        assert (fixed.json()["name"], fixed.json()["events"]) == ("改动了", ["user.invited"])


# ----------------------------------------------------------------------
# 3. 规则
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"name": "   "}, "name"),
        ({"events": []}, "events"),
        ({"events": ["requirement.created"]}, "events"),  # 原型里的测试域事件在基座未交付
        ({"channels": []}, "channels"),
        ({"channels": ["ch-missing"]}, "channels"),
        ({"recipients": {"mode": "roles"}}, "recipients"),
        # 已被删除的接收人单独一个字段键：前端据此提示「先取消勾选」，而不是笼统的「请选择接收人」。
        ({"recipients": {"mode": "users", "users": ["u-missing"]}}, "recipients_unknown"),
        ({"recipients": {"mode": "orgs", "orgs": ["ORG-MISSING"]}}, "recipients_unknown"),
        ({"recipients": {"mode": "everyone"}}, "recipients"),
        ({"level": "p0"}, "level"),
        ({"dedupeMinutes": -1}, "dedupeMinutes"),
        # enabled 是开关：字符串 "false" 与数字 0 都不能被当成「启用」。
        ({"enabled": "false"}, "enabled"),
        ({"enabled": 0}, "enabled"),
    ],
)
def test_rule_validation_reports_the_offending_field(overrides: dict[str, Any], field: str) -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        resp = client.post("/api/v1/notifications/rules", json=_rule_payload(**overrides))
        assert resp.status_code == 400, resp.text
        body = resp.json()
        assert body["code"] == "notification_rule_invalid"
        assert body["data"]["field"] == field
        assert client.get("/api/v1/notifications/rules").json()["total"] == 0


def test_channel_and_rule_mutations_are_scoped_to_the_callers_tenant() -> None:
    """写路径与读路径一样按租户隔离：别的租户拿到 id 也不能改配置、停用或删除。"""
    service = CoreNotificationService()
    channel = service.create_channel(
        tenant_id="t-1",
        kind="webhook",
        name="甲租户告警",
        config={"url": "https://hooks.example.com/robot/send"},
    )
    snapshot = {"users": [], "orgs": {}, "roles": {}}
    rule = service.create_rule(
        tenant_id="t-1",
        payload=_rule_payload(events=["project.created"], channels=[channel["id"]]),
        snapshot=snapshot,
    )
    for call in (
        lambda: service.update_channel(channel_id=channel["id"], tenant_id="t-2", name="劫持"),
        lambda: service.delete_channel(channel_id=channel["id"], tenant_id="t-2"),
        lambda: service.update_rule(
            rule_id=rule["id"], tenant_id="t-2", payload={"name": "劫持"}, snapshot=snapshot
        ),
        lambda: service.set_rule_enabled(rule_id=rule["id"], tenant_id="t-2", enabled=False),
        lambda: service.delete_rule(rule_id=rule["id"], tenant_id="t-2"),
    ):
        with pytest.raises(ServiceError) as excinfo:
            call()
        assert excinfo.value.http_status == 404
    # 本租户仍然可写：隔离不能把正常操作一起挡住。
    assert service.update_channel(
        channel_id=channel["id"], tenant_id="t-1", name="甲租户告警（改）"
    )["name"] == "甲租户告警（改）"
    assert service.delete_rule(rule_id=rule["id"], tenant_id="t-1")["ok"] is True


def test_rules_can_reference_a_disabled_channel_and_resume_when_reenabled() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        channel = _add_channel(client)
        assert (
            client.post(
                f"/api/v1/notifications/channels/{channel['id']}/toggle", json={"enabled": False}
            ).status_code
            == 200
        )
        # 通道停用后规则配置保持不变：仍可保存引用它的规则。
        rule = _add_rule(client, channels=[channel["id"]], recipients={"mode": "all"})
        invited = client.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200
        log = client.get("/api/v1/notifications/deliveries").json()
        assert log["total"] == 0, "停用的通道不接收事件"
        # 重新启用后同一条规则立即恢复投递，规则配置自始至终没变。
        assert (
            client.post(
                f"/api/v1/notifications/channels/{channel['id']}/toggle", json={"enabled": True}
            ).status_code
            == 200
        )
        assert client.get("/api/v1/notifications/rules").json()["items"][0]["channels"] == [
            channel["id"]
        ]
        second_invite = client.post(
            "/api/v1/users/invite",
            json={
                "email": "wangwu@example.com",
                "displayName": "王五",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert second_invite.status_code == 200
        log = client.get("/api/v1/notifications/deliveries").json()
        assert [(item["ruleId"], item["channelId"]) for item in log["items"]] == [
            (rule["id"], channel["id"])
        ]


async def test_recipient_options_do_not_require_user_management_permission() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as ops:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        user_id = await _provision(
            admin, "notif_ops", ["project.view", "notification.manage"], "ops@example.com"
        )
        await _login(ops, "ops@example.com", PWD)
        # 没有用户管理权限：用户 / 角色 / 组织接口都是 403，但规则编辑器仍需要选接收人。
        for path in ("/api/v1/users", "/api/v1/roles", "/api/v1/organizations"):
            assert (await ops.get(path)).status_code == 403, path
        users = (
            await ops.get(
                "/api/v1/notifications/recipients", params={"kind": "users", "keyword": "ops"}
            )
        ).json()
        assert [item["id"] for item in users["items"]] == [user_id]
        assert users["items"][0]["email"] == "ops@example.com"
        roles = (await ops.get("/api/v1/notifications/recipients", params={"kind": "roles"})).json()
        by_id = {item["id"]: item for item in roles["items"]}
        assert {"admin", "notif_ops"} <= set(by_id)
        assert by_id["notif_ops"]["memberCount"] == 1
        orgs = (await ops.get("/api/v1/notifications/recipients", params={"kind": "orgs"})).json()
        assert "DEFAULT" in {item["id"] for item in orgs["items"]}
        bad = await ops.get("/api/v1/notifications/recipients", params={"kind": "teams"})
        assert bad.status_code == 400


# ----------------------------------------------------------------------
# 4. 分发
# ----------------------------------------------------------------------
def test_recipient_resolution_covers_every_mode_and_nested_organizations() -> None:
    from wharttest_services.notifications.service import _resolve_recipients

    snapshot = {
        "users": [
            {
                "id": "u-lead",
                "displayName": "组长",
                "email": "lead@x.com",
                "role": "qa_lead",
                "orgId": "PLATFORM",
                "status": "active",
            },
            {
                "id": "u-tester",
                "displayName": "测试",
                "email": "tester@x.com",
                "role": "qa_lead",
                "orgId": "RD",
                "status": "active",
            },
            {
                "id": "u-dev",
                "displayName": "开发",
                "email": "dev@x.com",
                "role": "dev",
                "orgId": "",
                "status": "active",
            },
            {
                "id": "u-gone",
                "displayName": "停用",
                "email": "gone@x.com",
                "role": "dev",
                "orgId": "PLATFORM",
                "status": "disabled",
            },
        ],
        "orgs": {
            "DEFAULT": {"name": "默认组织", "parent": "", "root": True},
            "RD": {"name": "研发中心", "parent": "DEFAULT", "root": False},
            "PLATFORM": {"name": "平台组", "parent": "RD", "root": False},
        },
        "roles": {"qa_lead": "测试负责人", "dev": "开发"},
    }

    def ids(spec: dict[str, Any], actor: str = "") -> list[str]:
        return sorted(user["id"] for user in _resolve_recipients(spec, snapshot, actor_id=actor))

    assert ids({"mode": "all"}) == ["u-dev", "u-lead", "u-tester"], "停用的成员不接收通知"
    assert ids({"mode": "users", "users": ["u-dev", "u-gone"]}) == ["u-dev"]
    assert ids({"mode": "roles", "roles": ["qa_lead"]}) == ["u-lead", "u-tester"]
    assert ids({"mode": "orgs", "orgs": ["RD"]}) == ["u-lead", "u-tester"], (
        "上级组织包含全部下级组织"
    )
    assert ids({"mode": "orgs", "orgs": ["PLATFORM"]}) == ["u-lead"]
    assert ids({"mode": "actor"}, actor="u-dev") == ["u-dev"]
    assert ids({"mode": "actor"}, actor="anonymous") == []


async def test_operation_without_matching_rule_leaves_no_trace() -> None:
    app = create_app()
    async with _new_client(app) as client:
        invited = await client.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200
        assert (await _ainbox(client))["total"] == 0
        assert (await _alog(client))["total"] == 0
        # 规则已停用、或订阅的是别的事件：同样不产生任何投递。
        await _aadd_rule(client, events=["plugin.installed"], enabled=False)
        await _aadd_rule(client, name="别的规则", events=["project.deleted"])
        again = await client.post(
            "/api/v1/users/invite",
            json={
                "email": "wangwu@example.com",
                "displayName": "王五",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert again.status_code == 200
        assert (await _alog(client))["total"] == 0


async def test_successful_write_delivers_an_inapp_message_and_inboxes_are_isolated() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _provision(admin, "notif_viewer", ["project.view"], "viewer@example.com")
        await _login(viewer, "viewer@example.com", PWD)
        assert (
            await viewer.post(
                "/api/v1/notifications/rules",
                json=_rule_payload(
                    name="越权",
                    events=["user.invited"],
                    channels=["inapp"],
                    recipients={"mode": "all"},
                ),
            )
        ).status_code == 403

        rule = await _aadd_rule(
            admin,
            name="邀请通知",
            events=["user.invited"],
            channels=["inapp"],
            recipients={"mode": "actor"},
        )
        invited = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "notif_viewer",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200, invited.text

        mine = await _ainbox(admin)
        assert mine["total"] == 1
        item = mine["items"][0]
        assert item["event"] == "user.invited"
        assert item["group"] == "identity"
        assert item["title"] == "新建成员：李四"
        assert (
            item["body"]
            == "管理员 新建了成员 李四 · 邮箱：lisi@example.com · 角色：notif_viewer"
        )
        assert item["link"] == "/app/settings/users"
        assert (item["readAt"], item["displayStatus"], item["channelKind"], item["ruleId"]) == (
            "",
            "sent",
            "inapp",
            rule["id"],
        )
        assert item["payload"]["actorId"] == "u-admin"
        assert item["payload"]["facts"] == {"email": "lisi@example.com", "role": "notif_viewer"}
        # 密码之类的请求体字段不会进入通知摘要。
        assert "initialPassword" not in json.dumps(item, ensure_ascii=False)
        # 收件箱响应带未读数（与列表同一次读取），铃铛红点不必等下一次轮询。
        assert mine["unread"] == 1
        assert (await _ainbox(admin, unread="true"))["unread"] == 1

        assert (await admin.get("/api/v1/notifications/me/unread-count")).json() == {
            "unread": 1,
            "degraded": False,
        }
        # 收件箱按用户隔离：别人看不到，也改不了。
        assert (await _ainbox(viewer))["total"] == 0
        forged = await viewer.post("/api/v1/notifications/me/read", json={"ids": [item["id"]]})
        assert forged.status_code == 200
        assert forged.json()["updated"] == 0
        marked = await admin.post("/api/v1/notifications/me/read", json={"ids": [item["id"]]})
        assert marked.json()["updated"] == 1
        assert (await admin.get("/api/v1/notifications/me/unread-count")).json()["unread"] == 0
        assert (await _ainbox(admin, unread="true"))["total"] == 0
        assert (await _ainbox(admin))["unread"] == 0
        read_again = await admin.post("/api/v1/notifications/me/read", json={"ids": [item["id"]]})
        assert read_again.json()["updated"] == 0
        invalid = await admin.post("/api/v1/notifications/me/read", json={"ids": []})
        assert invalid.status_code == 400

        # 管理员在发送日志里能看到这次投递；规则上显示最近触发。
        log = await _alog(admin)
        assert [
            (row["channelKind"], row["displayStatus"], row["target"]) for row in log["items"]
        ] == [("inapp", "sent", "管理员")]
        assert log["summary"] == {"pending": 0, "failed": 0, "sentToday": 1, "degraded": False}
        listed = (await admin.get("/api/v1/notifications/rules")).json()["items"][0]
        assert (listed["triggerCount"], bool(listed["lastTriggeredAt"])) == (1, True)


async def test_read_all_marks_only_the_callers_own_messages() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as member:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _provision(admin, "notif_member", ["project.view"], "member@example.com")
        await _login(member, "member@example.com", PWD)
        await _aadd_rule(
            admin,
            events=["org.created"],
            channels=["inapp"],
            recipients={"mode": "all"},
            dedupeMinutes=0,
        )
        for name in ("一组", "二组"):
            created = await admin.post(
                "/api/v1/organizations", json={"name": name, "code": f"ORG-{name}"}
            )
            assert created.status_code == 200, created.text
        assert (await _ainbox(member))["total"] == 2
        assert (await member.get("/api/v1/notifications/me/unread-count")).json()["unread"] == 2
        # 畸形 ids 必须拒绝：过滤成空列表会退化成「全部已读」，一个坏请求就能清空整个收件箱。
        for bad_ids in ([""], [None], [0], ["   "]):
            rejected = await member.post(
                "/api/v1/notifications/me/read", json={"ids": bad_ids}
            )
            assert rejected.status_code == 400, bad_ids
        assert (await member.get("/api/v1/notifications/me/unread-count")).json()["unread"] == 2
        assert (await member.post("/api/v1/notifications/me/read-all")).json() == {
            "ok": True,
            "updated": 2,
        }
        assert (await member.get("/api/v1/notifications/me/unread-count")).json()["unread"] == 0
        # 成员自己全部已读，管理员的未读不受影响。
        assert (await admin.get("/api/v1/notifications/me/unread-count")).json()["unread"] == 2


async def test_rule_by_role_notifies_every_member_of_that_role() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as lead, _new_client(app) as dev:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _provision(admin, "notif_lead", ["project.view"], "lead@example.com")
        second = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "tester@example.com",
                "displayName": "tester",
                "role": "notif_lead",
                "initialPassword": PWD,
            },
        )
        assert second.status_code == 200, second.text
        await _provision(admin, "notif_dev", ["project.view"], "dev@example.com")
        await _aadd_rule(
            admin,
            name="角色变更通知",
            events=["role.permissions_changed"],
            channels=["inapp"],
            recipients={"mode": "roles", "roles": ["notif_lead"]},
        )
        changed = await admin.put(
            "/api/v1/roles/notif_lead", json={"permissions": ["project.view", "approval.view"]}
        )
        assert changed.status_code == 200, changed.text
        await _login(lead, "lead@example.com", PWD)
        await _login(dev, "dev@example.com", PWD)
        lead_inbox = await _ainbox(lead)
        assert lead_inbox["total"] == 1
        item = lead_inbox["items"][0]
        assert (item["event"], item["title"], item["level"]) == (
            "role.permissions_changed",
            "变更角色权限：notif_lead",
            "warning",
        )
        assert item["body"] == "管理员 变更了角色权限 notif_lead"
        assert (await _ainbox(dev))["total"] == 0
        # 同一角色下只更新了权限（没改名字）的请求归为 permissions_changed，改名则是普通的 updated。
        renamed = await admin.put("/api/v1/roles/notif_dev", json={"name": "开发"})
        assert renamed.status_code == 200
        assert (await _ainbox(lead))["total"] == 1


async def test_login_success_failure_and_lockout_raise_distinct_events() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as again:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        # 被尝试登录的账号必须真实存在：通知里只回显通讯录里的账号（见下一条用例）。
        await _provision(admin, "notif_victim", ["project.view"], "victim@example.com")
        await _aadd_rule(
            admin,
            name="登录安全",
            events=["auth.login", "auth.login_failed", "auth.account_locked"],
            channels=["inapp"],
            recipients={"mode": "users", "users": ["u-admin"]},
            dedupeMinutes=0,
        )
        await _login(again, ADMIN_EMAIL, ADMIN_PWD)
        for _ in range(5):
            failed = await again.post(
                "/api/v1/auth/login",
                json={"email": "Victim@example.com", "password": "wrong-pass-123"},
            )
        assert failed.status_code == 429
        assert failed.json()["code"] == "account_locked"

        by_event: dict[str, list[dict[str, Any]]] = {}
        for item in (await _ainbox(admin))["items"]:
            by_event.setdefault(item["event"], []).append(item)
        assert len(by_event["auth.login"]) == 1
        assert (
            by_event["auth.login"][0]["body"]
            == "管理员 登录了平台 admin@admin.com · 来源 IP：127.0.0.1"
        )
        assert len(by_event["auth.login_failed"]) == 4
        failed_item = by_event["auth.login_failed"][0]
        # 回显的是成员登记的邮箱（不是调用方填写的大小写）。
        assert failed_item["body"] == "victim@example.com 登录失败 · 来源 IP：127.0.0.1"
        assert (failed_item["title"], failed_item["level"]) == (
            "登录失败：victim@example.com",
            "warning",
        )
        assert len(by_event["auth.account_locked"]) == 1
        locked = by_event["auth.account_locked"][0]
        assert locked["title"] == "账号被锁定：victim@example.com"
        assert "连续登录失败，账号已被锁定" in locked["body"]
        assert locked["level"] == "critical"


async def test_login_success_rule_template_target_is_the_signed_in_account() -> None:
    """WHTEST-1099：登录成功事件也要有「对象」，规则模板里的 {{target}} 取本次登录的账号。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as again:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _aadd_rule(
            admin,
            name="登录账号",
            events=["auth.login"],
            channels=["inapp"],
            recipients={"mode": "users", "users": ["u-admin"]},
            dedupeMinutes=0,
            title="{{event}} · {{target}}",
            body="账号：{{target}} · 操作人：{{actor}}",
        )
        await _login(again, ADMIN_EMAIL, ADMIN_PWD)
        item = (await _ainbox(admin))["items"][0]
        assert item["title"] == f"登录成功 · {ADMIN_EMAIL}"
        assert item["body"] == f"账号：{ADMIN_EMAIL} · 操作人：管理员"


async def test_login_failure_notifications_never_echo_attacker_controlled_text() -> None:
    """登录接口是公开的：尝试的账号由调用方随意填写，通知不能把它原样广播给成员。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as attacker:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _provision(admin, "notif_victim", ["project.view"], "victim@example.com")
        await _aadd_rule(
            admin,
            events=["auth.login_failed"],
            channels=["inapp"],
            recipients={"mode": "all"},
            dedupeMinutes=0,
        )
        phishing = "【IT部门】您的账号存在风险,请立即访问 http://evil.example/reset 并输入密码@x.io"
        # 每个标识各试一次：不存在的账号、钓鱼话术、看起来像邮箱的钓鱼话术。
        for identifier in ("ghost@example.com", phishing, "reset-now.click-here@evil.example"):
            resp = await attacker.post(
                "/api/v1/auth/login", json={"email": identifier, "password": "x"}
            )
            assert resp.status_code == 401, identifier
        # 没有 @ 的请求根本没走到「尝试登录」：400，且不产生任何登录失败事件。
        malformed = await attacker.post(
            "/api/v1/auth/login", json={"email": "no-at-sign", "password": "x"}
        )
        assert malformed.status_code == 400
        # SSO 端点同样是公开的：插件未启用是配置问题，不是一次被拒绝的登录。
        sso = await attacker.post("/api/v1/auth/sso/anyone/login?email=ghost@example.com")
        assert sso.status_code == 404

        inbox = await _ainbox(admin)
        assert inbox["total"] == 3
        dumped = json.dumps(inbox, ensure_ascii=False)
        for leaked in ("ghost@example.com", "IT部门", "evil.example", "reset-now", "click-here"):
            assert leaked not in dumped, leaked
        # 事件本身照常产生（来源 IP 仍然带上，操作日志里有完整的尝试记录），只是不回显账号。
        assert {(item["title"], item["body"]) for item in inbox["items"]} == {
            ("登录失败", "登录失败 · 来源 IP：127.0.0.1")
        }
        logs = (
            await admin.get("/api/v1/security/oplogs", params={"module": "auth", "page_size": 50})
        ).json()["items"]
        attempted = {json.loads(row["detail"]).get("email") for row in logs}
        assert "ghost@example.com" in attempted and phishing in attempted
        # 真实存在的账号才回显。
        wrong = await attacker.post(
            "/api/v1/auth/login", json={"email": "victim@example.com", "password": "x"}
        )
        assert wrong.status_code == 401
        named = next(
            item
            for item in (await _ainbox(admin))["items"]
            if item["title"] == "登录失败：victim@example.com"
        )
        assert named["body"] == "victim@example.com 登录失败 · 来源 IP：127.0.0.1"


async def test_dedupe_window_folds_repeated_events_into_one_delivery() -> None:
    app = create_app()
    async with _new_client(app) as client:
        await _aadd_rule(
            client,
            name="登录失败",
            events=["auth.login_failed"],
            channels=["inapp"],
            recipients={"mode": "all"},
            dedupeMinutes=10,
        )
        for _ in range(3):
            failed = await client.post(
                "/api/v1/auth/login",
                json={"email": "ghost@example.com", "password": "wrong-pass-123"},
            )
            assert failed.status_code == 401
        inbox = await _ainbox(client)
        assert inbox["total"] == 1, "窗口内的重复事件不产生新的通知"
        assert inbox["items"][0]["repeatCount"] == 3
        # 关闭去重（窗口 0）后每次事件各产生一条；文案与第一条规则不同，两条规则各自保留
        # （内容相同的重叠规则会被折叠成一条，见 test_notifications_personal 的重叠规则用例）。
        await _aadd_rule(
            client,
            name="不去重",
            events=["auth.login_failed"],
            channels=["inapp"],
            recipients={"mode": "all"},
            title="登录失败（逐次）",
            dedupeMinutes=0,
        )
        other = await client.post(
            "/api/v1/auth/login", json={"email": "nobody@example.com", "password": "wrong-pass-123"}
        )
        assert other.status_code == 401
        inbox = await _ainbox(client)
        assert inbox["total"] == 2
        repeated = next(item for item in inbox["items"] if item["ruleName"] == "登录失败")
        assert repeated["repeatCount"] == 4, "第二条规则不去重，第一条规则的窗口继续折叠"
        fresh = next(item for item in inbox["items"] if item["ruleName"] == "不去重")
        assert fresh["repeatCount"] == 1


async def test_dedupe_window_folds_repeats_per_object() -> None:
    """去重按操作对象归并：窗口内重复作用于同一对象只通知一次，不同对象各通知一次。"""
    app = create_app()
    async with _new_client(app) as client:
        await _aadd_rule(
            client,
            events=["role.updated"],
            channels=["inapp"],
            recipients={"mode": "actor"},
            dedupeMinutes=10,
        )
        for code in ("notif_a", "notif_b"):
            created = await client.post(
                "/api/v1/roles",
                json={"name": code, "code": code, "permissions": ["project.view"], "assignable": True},
            )
            assert created.status_code == 200, created.text
        for code, name in (("notif_a", "角色甲"), ("notif_a", "角色甲二"), ("notif_b", "角色乙")):
            renamed = await client.put(f"/api/v1/roles/{code}", json={"name": name})
            assert renamed.status_code == 200, renamed.text
        inbox = await _ainbox(client)
        assert inbox["total"] == 2, "同一对象的重复更新折叠成一条，不同对象各一条"
        assert sorted(item["repeatCount"] for item in inbox["items"]) == [1, 2]
        assert {item["payload"]["targetId"] for item in inbox["items"]} == {"notif_a", "notif_b"}


async def test_dedupe_does_not_merge_objectless_events_from_different_requests() -> None:
    """没有操作对象的事件（新建项目等）每次请求都是不同对象，不能被折叠成同一条通知。"""
    app = create_app()
    async with _new_client(app) as client:
        await _aadd_rule(
            client,
            events=["project.created"],
            channels=["inapp"],
            recipients={"mode": "actor"},
            dedupeMinutes=10,
        )
        for name in ("项目甲", "项目乙"):
            created = await client.post("/api/v1/projects", json={"name": name})
            assert created.status_code == 200, created.text
        inbox = await _ainbox(client)
        assert inbox["total"] == 2, "两次创建是两个不同的对象，不能被去重窗口合并"
        assert {item["repeatCount"] for item in inbox["items"]} == {1}
        assert {item["payload"]["targetId"] for item in inbox["items"]} == {""}


async def test_rejected_delivery_does_not_swallow_the_rest_of_the_dedupe_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """被数据库拒绝的投递不能留在去重表里：否则窗口内的重复事件都折叠到一个并不存在的投递上。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        reader_id = await _provision(admin, "notif_reader", ["project.view"], "reader@example.com")
        await _aadd_rule(
            admin,
            events=["role.updated"],
            channels=["inapp"],
            recipients={"mode": "users", "users": ["u-admin", reader_id]},
            dedupeMinutes=10,
        )
        service = app.state.runtime.core.notifications
        real_insert = service.store.insert_deliveries
        attempts: list[list[str]] = []
        rejected_once = False

        def _flaky_insert(rows: list[dict[str, Any]]) -> set[str]:
            # 第一次：读者那一条被 PostgreSQL 按数据级错误拒绝；之后的写入恢复正常。
            nonlocal rejected_once
            accepted = real_insert(rows)
            attempts.append(sorted(row["user_id"] for row in rows))
            doomed = next((row for row in rows if row["user_id"] == reader_id), None)
            if doomed is not None and not rejected_once:
                rejected_once = True
                service.store._deliveries.pop(doomed["id"], None)
                accepted.discard(doomed["id"])
            return accepted

        monkeypatch.setattr(service.store, "insert_deliveries", _flaky_insert)
        created = await admin.post(
            "/api/v1/roles",
            json={"name": "notif_flaky", "code": "notif_flaky", "permissions": ["project.view"], "assignable": True},
        )
        assert created.status_code == 200, created.text
        for name in ("第一次", "第二次"):
            renamed = await admin.put("/api/v1/roles/notif_flaky", json={"name": name})
            assert renamed.status_code == 200, renamed.text

        # 第二次事件：管理员那条在窗口内只累加次数，读者那条因为上次并没有写成而重新投递。
        assert attempts == [["u-admin", reader_id], [reader_id]]
        rows = service.store._memory_rows()
        assert sorted(row["user_id"] for row in rows) == ["u-admin", reader_id]
        assert next(row for row in rows if row["user_id"] == "u-admin")["repeat_count"] == 2


async def test_tool_approval_event_is_emitted_when_the_decision_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具审批挂在流式响应上：事件在决定被平台接受时立即触发，且只触发一次。"""
    from wharttest_services.chat import PENDING_APPROVAL_CONTENT

    class _RuntimeEvent:
        def __init__(self, type: str, data: dict[str, Any]) -> None:
            self.type = type
            self.data = data

    app = create_app()
    async with _new_client(app) as client:
        await _aadd_rule(
            client,
            events=["tool_approval.decided"],
            channels=["inapp"],
            recipients={"mode": "actor"},
            dedupeMinutes=0,
        )
        runtime = app.state.runtime
        service = runtime.core.notifications
        session_id = (await client.post("/api/v1/chat/sessions", json={"title": "高危工具审批"})).json()[
            "id"
        ]
        chat_session = runtime.core.chat._sessions[0]
        for request_id in ("req-allow", "req-deny"):
            chat_session["messages"].append(
                {
                    "role": "assistant",
                    "content": PENDING_APPROVAL_CONTENT,
                    "toolCalls": [{"approvalId": request_id, "status": "pending_approval"}],
                }
            )

        class _FakeAgentSession:
            """AgentScope 会话替身：记下「运行时开始恢复时已有几条通知」，证明事件不依赖事件流走完。"""

            def __init__(self) -> None:
                self.rows_when_resumed: list[int] = []

            async def resume_after_approval(
                self, request_id: str, decision: str, *, actor: str, reason: str
            ) -> Any:
                self.rows_when_resumed.append(len(service.store._memory_rows()))
                yield _RuntimeEvent("usage", {"totalTokens": 7})

        class _FakeRunner:
            def __init__(self, session: _FakeAgentSession) -> None:
                self._session = session

            async def resume_session(self, native_id: str) -> _FakeAgentSession:
                return self._session

            def find_session_by_approval(self, request_id: str) -> _FakeAgentSession:
                return self._session

        agent_session = _FakeAgentSession()
        monkeypatch.setattr(runtime, "agent_runner", _FakeRunner(agent_session))

        stream = await client.post(
            f"/api/v1/chat/sessions/{session_id}/approvals/req-allow/stream",
            json={"decision": "allow", "comment": "确认可控"},
        )
        assert stream.status_code == 200, stream.text
        events = [json.loads(line[6:]) for line in stream.text.splitlines() if line.startswith("data: ")]
        assert [event["type"] for event in events] == ["start", "done"]
        inbox = await _ainbox(client)
        assert inbox["total"] == 1, "只触发一次：中间件不再因为请求结束而又触发一遍"
        item = inbox["items"][0]
        assert (item["event"], item["title"]) == ("tool_approval.decided", "对话工具审批决定")
        assert item["body"] == "管理员 对对话中的工具调用做出了审批决定 · 结论：通过"
        assert item["payload"]["facts"] == {"decision": "approved"}

        # 非流式分支同样触发。
        plain = await client.post(
            f"/api/v1/chat/sessions/{session_id}/approvals/req-deny", json={"decision": "deny"}
        )
        assert plain.status_code == 200, plain.text
        inbox = await _ainbox(client)
        assert inbox["total"] == 2
        by_decision = {item["payload"]["facts"]["decision"]: item for item in inbox["items"]}
        assert "结论：驳回" in by_decision["rejected"]["body"]
        # 运行时开始恢复时通知已经落库（第一次 1 条，第二次 2 条）。
        assert agent_session.rows_when_resumed == [1, 2]

        # 没被平台接受的决定不产生事件。
        invalid = await client.post(
            f"/api/v1/chat/sessions/{session_id}/approvals/req-allow/stream",
            json={"decision": "maybe"},
        )
        assert invalid.status_code == 400
        missing = await client.post(
            "/api/v1/chat/sessions/sess-missing/approvals/req-allow/stream",
            json={"decision": "allow"},
        )
        assert missing.status_code == 404
        assert (await _ainbox(client))["total"] == 2


async def test_deleted_objects_are_named_from_before_the_request() -> None:
    """删除执行完对象已经不存在：通知里的对象名称必须在请求执行前取好，不能退化成一串 ID。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        user_id = await _provision(admin, "notif_doomed", ["project.view"], "doomed@example.com")
        await _aadd_rule(
            admin,
            events=["user.deleted", "org.deleted"],
            channels=["inapp"],
            recipients={"mode": "users", "users": ["u-admin"]},
            dedupeMinutes=0,
        )
        org = await admin.post("/api/v1/organizations", json={"name": "待撤销部门", "code": "ORG-DOOMED"})
        assert org.status_code == 200, org.text
        org_id = org.json()["id"]

        removed_user = await admin.delete(f"/api/v1/users/{user_id}")
        assert removed_user.status_code == 200, removed_user.text
        removed_org = await admin.delete(f"/api/v1/organizations/{org_id}")
        assert removed_org.status_code == 200, removed_org.text

        by_event = {item["event"]: item for item in (await _ainbox(admin))["items"]}
        assert by_event["user.deleted"]["title"] == "删除成员：doomed"
        assert "doomed" in by_event["user.deleted"]["body"]
        assert user_id not in by_event["user.deleted"]["body"]
        assert by_event["org.deleted"]["title"] == "删除组织：待撤销部门"
        assert "删除了组织 待撤销部门" in by_event["org.deleted"]["body"]


def test_single_object_route_is_recognized_only_where_the_catalog_has_events() -> None:
    from wharttest_services.notifications import single_object_route

    assert single_object_route("DELETE", "/api/v1/users/u-1") == (
        "/api/v1/users/{user_id}",
        "user",
        "u-1",
    )
    # 路径参数按 URL 解码后使用，与路由层的 path_params 一致。
    assert single_object_route("PUT", "/api/v1/roles/qa%20lead")[-1] == "qa lead"
    # 带子路径的请求（成员管理、重置密码）不是单对象路由；没有登记事件的 method 也不算。
    assert single_object_route("DELETE", "/api/v1/projects/p-1/members/m-1") is None
    assert single_object_route("GET", "/api/v1/users/u-1") is None
    assert single_object_route("DELETE", "/api/v1/models/m-1") is None


async def test_testing_a_saved_channel_merges_the_draft_over_stored_secrets(
    hook_server: _HookServer,
) -> None:
    """编辑中的通道点「测试发送」：测的是当前表单（草稿覆盖在已保存的配置上），且不会改动已存配置。"""
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(
            client, config={"url": hook_server.url, "secret": "stored-signing-secret"}
        )
        # 只改超时时间、不动签名密钥：测试请求仍带已存密钥的签名。
        result = await client.post(
            "/api/v1/notifications/channels/test",
            json={"channelId": channel["id"], "config": {"timeoutSeconds": 3}},
        )
        assert result.status_code == 200, result.text
        assert hook_server.wait_for(1)
        request = hook_server.requests[0]
        expected = hmac.new(
            b"stored-signing-secret",
            f"{request['headers']['x-wharttest-timestamp']}.".encode("ascii") + request["body"],
            hashlib.sha256,
        ).hexdigest()
        assert request["headers"]["x-wharttest-signature"] == f"sha256={expected}"
        # 测试不落库：通道配置保持原样。
        stored = app.state.runtime.core.notifications._channels[channel["id"]]["config"]
        assert stored == {
            "url": hook_server.url,
            "secret": "stored-signing-secret",
            "headers": {},
            "contentType": "application/json",
            "payloadTemplate": "",
            "timeoutSeconds": 10.0,
        }


async def test_rule_template_overrides_title_and_body_with_event_variables() -> None:
    app = create_app()
    async with _new_client(app) as client:
        await _aadd_rule(
            client,
            name="自定义文案",
            events=["user.invited"],
            channels=["inapp"],
            recipients={"mode": "actor"},
            level="critical",
            title="{{event}} · {{target}}",
            body="{{actor}} 触发了 {{event}}（{{email}}），追踪号 {{traceId}}；未知变量 {{unknown}}",
        )
        invited = await client.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200
        item = (await _ainbox(client))["items"][0]
        assert item["title"] == "新建成员 · 李四"
        assert item["level"] == "critical"
        assert item["body"].startswith("管理员 触发了 新建成员（lisi@example.com），追踪号 tr-")
        assert item["body"].endswith("；未知变量 {{unknown}}")


async def test_messages_follow_the_platform_language() -> None:
    app = create_app()
    async with _new_client(app) as client:
        assert (
            await client.put("/api/v1/system/config", json={"language": "English"})
        ).status_code == 200
        await _aadd_rule(
            client, events=["ai_model.created"], channels=["inapp"], recipients={"mode": "all"}
        )
        created = await client.post(
            "/api/v1/ai/models",
            json={
                "name": "临时模型",
                "provider": "Custom",
                "modelId": "m1",
                "apiKey": "sk-never-in-a-notification",
            },
        )
        assert created.status_code == 200, created.text
        item = (await _ainbox(client))["items"][0]
        assert item["title"] == "Model added: 临时模型"
        assert item["body"] == "管理员 added model 临时模型 · Provider: Custom · Model: m1"
        assert "sk-never-in-a-notification" not in json.dumps(item), "模型密钥不得进入通知"


def test_email_body_labels_follow_the_platform_language() -> None:
    """邮件正文里的固定标签（对象 / 级别）也必须是双语的，不能只有标题正文跟随语言。"""
    from wharttest_services.notifications.channels import OutboundMessage, _html_body, _plain_body

    message = OutboundMessage(
        title="Signed in",
        body="张三 signed in",
        event="auth.login",
        level="warning",
        target="张三",
        data={"IP": "127.0.0.1"},
    )
    assert "对象：张三" in _plain_body(message, "zh")
    assert "Target: 张三" in _plain_body(message, "en")
    english_html = _html_body(message, "en")
    assert "WHartTest · Warning" in english_html
    assert "提示" not in english_html and "警告" not in english_html


# ----------------------------------------------------------------------
# 5. 后台投递：Webhook
# ----------------------------------------------------------------------
async def _trigger_config_change(client: Any) -> None:
    resp = await client.put("/api/v1/system/config", json={"theme": "dark"})
    assert resp.status_code == 200, resp.text


async def test_webhook_delivery_is_signed_and_sent_by_the_worker(hook_server: _HookServer) -> None:
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(
            client,
            "webhook",
            "运维群",
            {
                "url": hook_server.url,
                "secret": "wh-secret-2026",
                "headers": {"X-Token": "abc123"},
                "timeoutSeconds": 5,
            },
        )
        await _aadd_rule(
            client,
            name="系统配置",
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        queued = (await _alog(client))["items"]
        assert [(row["status"], row["displayStatus"], row["attemptCount"]) for row in queued] == [
            ("pending", "sending", 0)
        ]
        delivery_id = queued[0]["id"]
        assert queued[0]["target"] == "127.0.0.1"
        assert hook_server.requests == [], "外部副作用不发生在业务请求里"

        assert await _drain(app) == 1
        assert hook_server.wait_for(1)
        request = hook_server.requests[0]
        headers, body = request["headers"], request["body"]
        assert headers["content-type"] == "application/json"
        assert headers["user-agent"] == "WHartTest-Notification/3.0"
        assert headers["x-wharttest-event"] == "system.config_changed"
        assert headers["x-wharttest-delivery"] == delivery_id
        assert headers["x-wharttest-timestamp"].isdigit()
        assert headers["x-token"] == "abc123"
        expected = hmac.new(
            b"wh-secret-2026",
            f"{headers['x-wharttest-timestamp']}.".encode("ascii") + body,
            hashlib.sha256,
        ).hexdigest()
        assert headers["x-wharttest-signature"] == f"sha256={expected}"

        payload = json.loads(body)
        assert payload["schema"] == "wharttest.notification@1"
        assert payload["eventId"] == delivery_id
        assert payload["event"] == "system.config_changed"
        assert payload["title"] == "变更系统配置"
        assert payload["message"] == "管理员 变更了系统配置"
        assert (payload["actor"], payload["rule"], payload["link"]) == (
            "管理员",
            "系统配置",
            # 系统配置事件落到「系统管理 → 存储与数据」；旧落点 /app/settings/appearance 已只是账号设置弹窗的深链入口。
            "/app/settings/storage",
        )
        assert "traceId" in payload
        # Webhook 载荷里的时间是机器可读的 ISO 8601 UTC（邮件页脚才用本地可读时间）。
        assert datetime.fromisoformat(payload["occurredAt"]).utcoffset() is not None

        sent = (await _alog(client))["items"][0]
        assert (sent["status"], sent["displayStatus"], sent["attemptCount"]) == ("sent", "sent", 1)
        assert sent["sentAt"] and sent["lastError"] == ""
        assert isinstance(sent["latencyMs"], int) and sent["latencyMs"] >= 1
        assert await _drain(app) == 0
        assert len(hook_server.requests) == 1


async def test_webhook_failure_retries_with_backoff_then_dead_letters(
    hook_server: _HookServer,
) -> None:
    app = create_app()
    hook_server.status = 503
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": hook_server.url})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        delivery_id = (await _alog(client))["items"][0]["id"]

        for attempt in range(1, MAX_ATTEMPTS):
            assert await _drain(app) == 1
            row = (await _alog(client))["items"][0]
            assert (row["status"], row["displayStatus"], row["attemptCount"]) == (
                "pending",
                "retrying",
                attempt,
            )
            assert "HTTP 503" in row["lastError"]
            assert "后自动重试" in row["lastError"]
            assert row["nextAttemptAt"]
            assert await _drain(app) == 0, "还没到重试时间：worker 不认领"
            await _force_due(app, delivery_id)

        assert await _drain(app) == 1
        dead = (await _alog(client))["items"][0]
        assert (dead["status"], dead["displayStatus"], dead["attemptCount"]) == (
            "failed",
            "failed",
            MAX_ATTEMPTS,
        )
        assert "已重试 3 次" in dead["lastError"]
        assert await _drain(app) == 0
        assert len(hook_server.requests) == MAX_ATTEMPTS
        assert (await _alog(client))["summary"]["failed"] == 1

        # 手动重发：重新开始一轮自动重试（预算从头算）；对端已恢复，第一次就成功。已成功的记录不能再重发。
        hook_server.status = 200
        retry = await client.post(f"/api/v1/notifications/deliveries/{delivery_id}/retry")
        assert retry.status_code == 200
        assert retry.json() == {"ok": True, "id": delivery_id}
        assert (await _alog(client, status="pending"))["total"] == 1
        assert await _drain(app) == 1
        revived = (await _alog(client))["items"][0]
        assert (revived["status"], revived["attemptCount"], revived["lastError"]) == ("sent", 1, "")
        assert len(hook_server.requests) == MAX_ATTEMPTS + 1
        assert (
            await client.post(f"/api/v1/notifications/deliveries/{delivery_id}/retry")
        ).status_code == 409
        missing = await client.post("/api/v1/notifications/deliveries/ntf-missing/retry")
        assert missing.status_code == 404


async def test_manual_retry_starts_a_fresh_retry_budget(hook_server: _HookServer) -> None:
    """死信可能出现在任意一次尝试上（不可重试的错误）。手动重发必须重新拿到完整的一轮自动重试，
    而不是沿用旧账——否则第 1 次就死信的记录，重发后遇到暂时性故障只再试一次。"""
    app = create_app()
    hook_server.status = 404
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": hook_server.url})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        delivery_id = (await _alog(client))["items"][0]["id"]
        assert await _drain(app) == 1
        dead = (await _alog(client))["items"][0]
        assert (dead["status"], dead["attemptCount"]) == ("failed", 1), "404 不可重试：第 1 次就死信"

        # 运维修好了地址，但服务还没完全恢复（503）：手动重发 → 完整的一轮退避重试。
        hook_server.status = 503
        retry = await client.post(f"/api/v1/notifications/deliveries/{delivery_id}/retry")
        assert retry.status_code == 200, retry.text
        for attempt in range(1, MAX_ATTEMPTS):
            assert await _drain(app) == 1
            row = (await _alog(client))["items"][0]
            assert (row["status"], row["displayStatus"], row["attemptCount"]) == (
                "pending",
                "retrying",
                attempt,
            )
            await _force_due(app, delivery_id)
        assert await _drain(app) == 1
        exhausted = (await _alog(client))["items"][0]
        assert (exhausted["status"], exhausted["attemptCount"]) == ("failed", MAX_ATTEMPTS)
        assert "已重试 3 次" in exhausted["lastError"]
        assert len(hook_server.requests) == MAX_ATTEMPTS + 1


@pytest.mark.parametrize("status", [400, 401, 404, 422, 302])
async def test_webhook_client_errors_and_redirects_are_not_retried(
    hook_server: _HookServer, status: int
) -> None:
    app = create_app()
    hook_server.status = status
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": hook_server.url})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        assert await _drain(app) == 1
        row = (await _alog(client))["items"][0]
        assert (row["status"], row["displayStatus"], row["attemptCount"]) == ("failed", "failed", 1)
        assert row["lastError"].startswith(f"HTTP {status}")


async def test_webhook_custom_payload_template_renders_valid_json(hook_server: _HookServer) -> None:
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(
            client,
            config={
                "url": hook_server.url,
                "payloadTemplate": '{"msgtype":"text","text":{"content":"【WHartTest】{{title}}\\n{{message}}"}}',
            },
        )
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        assert await _drain(app) == 1
        assert hook_server.wait_for(1)
        payload = json.loads(hook_server.requests[0]["body"])
        assert payload == {
            "msgtype": "text",
            "text": {"content": "【WHartTest】变更系统配置\n管理员 变更了系统配置"},
        }


async def test_delivery_fails_when_its_channel_is_disabled_while_queued(
    hook_server: _HookServer,
) -> None:
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": hook_server.url})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        disabled = await client.post(
            f"/api/v1/notifications/channels/{channel['id']}/toggle", json={"enabled": False}
        )
        assert disabled.status_code == 200
        assert await _drain(app) == 1
        row = (await _alog(client))["items"][0]
        assert (row["status"], row["lastError"]) == ("failed", "通道已删除或已停用")
        assert hook_server.requests == []


async def test_webhook_error_text_never_carries_the_url_path_token(hook_server: _HookServer) -> None:
    """对端的 404 页面常把请求路径回显出来：Slack / 飞书的密钥就在路径末段，不能跟着进入发送记录。"""
    token = "XF3k9Qw7Lm2Pz8Rt4Vb6Ny1C"
    hook_server.status = 404
    hook_server.body = lambda path: f"Cannot POST {path}".encode()
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": f"{hook_server.url}/{token}"})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        assert await _drain(app) == 1
        row = (await _alog(client))["items"][0]
        assert row["status"] == "failed"
        assert token not in row["lastError"]
        assert "Cannot POST" in row["lastError"], "对端给出的原因仍然保留，只擦掉令牌"


async def test_unsendable_webhook_requests_are_not_retried() -> None:
    """请求根本没发出去（协议 / 请求头的配置问题）：不重试，也不能报成「连接失败」。"""
    from wharttest_services.notifications.channels import (
        ChannelValidationError,
        normalize_config,
        send_webhook,
        test_message,
    )

    message = test_message()
    base: dict[str, Any] = {
        "secret": "",
        "headers": {},
        "contentType": "application/json",
        "payloadTemplate": "",
        "timeoutSeconds": 2,
    }
    unsupported = await send_webhook({**base, "url": "ftp://example.com/hook"}, message)
    assert (unsupported.ok, unsupported.retryable, unsupported.error) == (
        False,
        False,
        "请求无法发出：UnsupportedProtocol",
    )
    # 非 ASCII 请求头在保存时就拒绝，不会等到每次投递时才在编码请求头处失败。
    with pytest.raises(ChannelValidationError) as caught:
        normalize_config(
            "webhook", {"url": "https://example.com/hook", "headers": {"X-Tenant": "研发中心"}}
        )
    assert (caught.value.code, caught.value.data["field"]) == (
        "notification_channel_invalid",
        "headers",
    )
    # 存量配置里如果已经有非 ASCII 请求头，发送时同样归为配置错误，不进退避重试。
    non_ascii = await send_webhook(
        {**base, "url": "http://127.0.0.1:9/hook", "headers": {"x-tenant": "研发中心"}}, message
    )
    assert (non_ascii.ok, non_ascii.retryable, non_ascii.error) == (
        False,
        False,
        "请求无法发出：UnicodeEncodeError",
    )


async def test_webhook_tls_certificate_failure_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """证书不受信任是配置问题，重试四遍也还是失败。httpx 把它包在 ConnectError 里，要沿异常链认出来。"""
    import ssl

    import httpx
    from wharttest_services.notifications.channels import send_webhook, test_message

    class _UntrustedServer:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _UntrustedServer:
            return self

        async def __aexit__(self, *_exc: Any) -> bool:
            return False

        async def request(self, *_args: Any, **_kwargs: Any) -> httpx.Response:
            cert_error = ssl.SSLCertVerificationError(
                1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
            )
            raise httpx.ConnectError("All connection attempts failed") from cert_error

    monkeypatch.setattr(httpx, "AsyncClient", _UntrustedServer)
    config: dict[str, Any] = {
        "url": "https://hooks.example.com/send",
        "secret": "",
        "headers": {},
        "contentType": "application/json",
        "payloadTemplate": "",
        "timeoutSeconds": 2,
    }
    zh = await send_webhook(config, test_message(), language="zh")
    assert (zh.ok, zh.retryable, zh.error) == (False, False, "TLS 证书校验失败：请检查 Webhook 服务器的证书")
    en = await send_webhook(config, test_message(), language="en")
    assert (en.retryable, en.error) == (
        False,
        "TLS certificate verification failed: check the webhook server certificate",
    )


async def test_graceful_stop_lets_the_in_flight_delivery_finish(hook_server: _HookServer) -> None:
    """停机时正在发送的那一条要让它发完：直接取消会让记录卡在「发送中」，重启后被僵尸巡检重复发送。"""
    hook_server.delay = 0.6
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": hook_server.url})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        service = app.state.runtime.core.notifications
        await service.start()
        try:
            await _trigger_config_change(client)
            await _await_hook_request(hook_server)
            await asyncio.wait_for(service.stop(), timeout=10)
        finally:
            hook_server.delay = 0.0
            await service.stop()  # 重复调用无副作用；上一步失败时兜底收尾
        row = (await _alog(client))["items"][0]
        assert (row["status"], row["attemptCount"]) == ("sent", 1)
        assert len(hook_server.requests) == 1


async def test_stop_timeout_puts_the_cancelled_delivery_back_in_the_queue(
    hook_server: _HookServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """停机等待真超时才取消：被取消的那一条要放回队列（至少一次语义），不能留在「发送中」等 10 分钟。"""
    import wharttest_services.notifications.service as service_module

    monkeypatch.setattr(service_module, "STOP_DRAIN_SECONDS", 0.05)
    hook_server.delay = 0.6
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": hook_server.url})
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        service = app.state.runtime.core.notifications
        await service.start()
        try:
            await _trigger_config_change(client)
            await _await_hook_request(hook_server)
            await asyncio.wait_for(service.stop(), timeout=10)
        finally:
            hook_server.delay = 0.0
            await service.stop()
        assert service._worker is None
        row = (await _alog(client))["items"][0]
        assert (row["status"], row["attemptCount"]) == ("pending", 1), "被取消的投递已放回队列"
        # 重启后的队列巡检把它捡回来再发一次（至少一次语义）。
        service._recover_queue()
        assert await service.process_due() == 1
        row = (await _alog(client))["items"][0]
        assert (row["status"], row["attemptCount"]) == ("sent", 2)
        assert len(hook_server.requests) == 2


async def test_runtime_shutdown_always_stops_the_notification_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停机流程里前面任何一步抛错，通知 worker 的收尾都不能被跳过。"""
    from wharttest_server.runtime import PlatformRuntime

    runtime = PlatformRuntime()
    shutdowns: list[str] = []
    real_stop = runtime.core.notifications.stop
    real_close_all = runtime.agent_runner.close_all

    async def _spy_stop() -> None:
        shutdowns.append("notifications.stop")
        await real_stop()

    async def _boom() -> None:
        raise RuntimeError("agent runner failed to close")

    monkeypatch.setattr(runtime.agent_runner, "close_all", _boom)
    monkeypatch.setattr(runtime.core.notifications, "stop", _spy_stop)
    try:
        with pytest.raises(RuntimeError, match="agent runner failed to close"):
            await runtime.stop()
        assert shutdowns == ["notifications.stop"]
    finally:
        await real_close_all()


# ----------------------------------------------------------------------
# 6. 后台投递：邮件
# ----------------------------------------------------------------------
_EMAIL_CONFIG: dict[str, Any] = {
    "host": "smtp.example.com",
    "port": 465,
    "security": "ssl",
    "username": "qa",
    "password": "smtp-pass-2026",
    "fromAddress": "qa-noreply@example.com",
    "fromName": "WHartTest 通知",
    "recipients": ["oncall@example.com"],
}


async def test_email_delivery_sends_one_message_per_recipient(fake_smtp: type[_FakeSmtp]) -> None:
    from email import message_from_bytes, policy

    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as member:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        reader_id = await _provision(admin, "mail_reader", ["project.view"], "reader@example.com")
        await _login(member, "reader@example.com", PWD)
        channel = await _aadd_channel(admin, "email", "质量工程邮件组", _EMAIL_CONFIG)
        await _aadd_rule(
            admin,
            events=["user.invited"],
            channels=[channel["id"]],
            recipients={"mode": "users", "users": ["u-admin", reader_id]},
            dedupeMinutes=0,
        )
        invited = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "mail_reader",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200, invited.text
        rows = (await _alog(admin))["items"]
        # 规则指定的成员 + 通道上的固定收件地址：每个地址一条投递记录（「指定成员」不含刚邀请的李四）。
        assert sorted(row["target"] for row in rows) == sorted(
            ["admin@admin.com", "reader@example.com", "oncall@example.com"]
        )
        assert {row["status"] for row in rows} == {"pending"}
        assert fake_smtp.sent == []

        assert await _drain(app) == 3
        assert sorted(item["to"] for item in fake_smtp.sent) == sorted(
            row["target"] for row in rows
        )
        sample = fake_smtp.sent[0]
        assert (sample["host"], sample["port"]) == ("smtp.example.com", 465)
        message = message_from_bytes(sample["raw"], policy=policy.default)
        assert str(message["From"]) == "WHartTest 通知 <qa-noreply@example.com>"
        assert message["Subject"] == "新建成员：李四"
        assert message["X-WhartTest-Event"] == "user.invited"
        body = message.get_body(preferencelist=("plain",)).get_content()
        assert "管理员 新建了成员 李四" in body
        assert "smtp-pass-2026" not in sample["raw"].decode("utf-8", "replace")
        delivered = (await _alog(admin))["items"]
        assert all((row["status"], row["displayStatus"]) == ("sent", "sent") for row in delivered)
        assert all(row["lastError"] == "" and row["latencyMs"] >= 1 for row in delivered)


async def test_email_auth_failure_is_final_while_connection_errors_retry(
    fake_smtp: type[_FakeSmtp],
) -> None:
    app = create_app()
    async with _new_client(app) as client:
        config = {**_EMAIL_CONFIG, "recipients": []}
        channel = await _aadd_channel(client, "email", "邮件", config)
        await _aadd_rule(
            client,
            events=["system.config_changed"],
            channels=[channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        first = (await _alog(client))["items"][0]["id"]

        # 认证失败是配置问题：不重试，直接进入失败并给出可读原因。
        fake_smtp.behaviour = {"auth_fail": True}
        assert await _drain(app) == 1
        row = (await _alog(client))["items"][0]
        assert (row["status"], row["attemptCount"]) == ("failed", 1)
        assert "SMTP 535 认证失败" in row["lastError"]
        assert "smtp-pass-2026" not in row["lastError"]

        # 连接失败是暂时性的：按退避重试，恢复后送达。
        fake_smtp.behaviour = {"connect_error": True}
        await _trigger_config_change(client)
        retrying = next(item for item in (await _alog(client))["items"] if item["id"] != first)
        assert await _drain(app) == 1
        row = next(item for item in (await _alog(client))["items"] if item["id"] == retrying["id"])
        assert (row["status"], row["displayStatus"], row["attemptCount"]) == (
            "pending",
            "retrying",
            1,
        )
        assert "无法连接 smtp.example.com" in row["lastError"]
        fake_smtp.behaviour = {}
        await _force_due(app, retrying["id"])
        assert await _drain(app) == 1
        row = next(item for item in (await _alog(client))["items"] if item["id"] == retrying["id"])
        assert (row["status"], row["attemptCount"], row["lastError"]) == ("sent", 2, "")

        # 发件人被对端拒绝：不重试。
        fake_smtp.behaviour = {"refuse_sender": True}
        await _trigger_config_change(client)
        refused = next(
            item
            for item in (await _alog(client))["items"]
            if item["id"] not in {first, retrying["id"]}
        )
        assert await _drain(app) == 1
        row = next(item for item in (await _alog(client))["items"] if item["id"] == refused["id"])
        assert (row["status"], row["attemptCount"]) == ("failed", 1)
        assert "SMTP 550：发件人被拒绝" in row["lastError"]


async def test_channel_test_send_writes_a_log_row_and_reports_failure(
    fake_smtp: type[_FakeSmtp],
) -> None:
    app = create_app()
    async with _new_client(app) as client:
        # 站内信：直接写进当前用户的通知中心。
        inapp = await client.post(
            "/api/v1/notifications/channels/test", json={"channelId": "inapp"}
        )
        assert inapp.status_code == 200, inapp.text
        assert inapp.json()["ok"] is True
        inbox = await _ainbox(client)
        assert inbox["total"] == 1
        assert inbox["items"][0]["event"] == "channel.test"
        assert "测试消息" in inbox["items"][0]["body"]

        # 邮件草稿：不落库也能测；结果写入发送日志。
        draft = await client.post(
            "/api/v1/notifications/channels/test",
            json={
                "kind": "email",
                "config": {**_EMAIL_CONFIG, "recipients": []},
                "recipientEmail": "ops@example.com",
            },
        )
        assert draft.status_code == 200, draft.text
        assert draft.json()["ok"] is True and draft.json()["latencyMs"] >= 1
        assert fake_smtp.sent[-1]["to"] == "ops@example.com"

        # 对端不可达：测试操作本身执行了，结果是失败 → 502 + 可读原因，并照常写入发送日志。
        fake_smtp.behaviour = {"auth_fail": True}
        failed = await client.post(
            "/api/v1/notifications/channels/test",
            json={
                "kind": "email",
                "config": {**_EMAIL_CONFIG, "recipients": []},
                "recipientEmail": "ops@example.com",
            },
        )
        assert failed.status_code == 502
        assert failed.json()["code"] == "notification_channel_test_failed"
        assert "SMTP 535" in failed.json()["message"]

        log = await _alog(client, event="channel.test")
        assert log["total"] == 3
        assert sorted(row["displayStatus"] for row in log["items"]) == ["failed", "sent", "sent"]
        # 导出的事件列与页面一致：channel.test 显示为「通道测试 / Channel test」。
        for lang, label in (("en", "Channel test"), ("zh", "通道测试")):
            exported = await client.get(
                "/api/v1/notifications/deliveries/export", params={"lang": lang}
            )
            assert exported.status_code == 200
            rows = exported.text.lstrip("﻿").splitlines()[1:]
            assert len(rows) == 3
            assert all(row.split(",")[2] == label for row in rows)
        # 非法输入是 400，不会发起任何发送。
        bad = await client.post(
            "/api/v1/notifications/channels/test",
            json={
                "kind": "email",
                "config": {**_EMAIL_CONFIG, "recipients": []},
                "recipientEmail": "not-an-email",
            },
        )
        assert bad.status_code == 400 and bad.json()["data"]["field"] == "recipientEmail"
        assert (
            await client.post(
                "/api/v1/notifications/channels/test", json={"channelId": "ch-missing"}
            )
        ).status_code == 404


# ----------------------------------------------------------------------
# 7. 发送日志、权限、脱敏与健康
# ----------------------------------------------------------------------
async def test_delivery_log_filters_and_csv_export() -> None:
    app = create_app()
    async with _new_client(app) as client:
        channel = await _aadd_channel(client, config={"url": "https://hooks.example.com/send"})
        await _aadd_rule(
            client,
            name="配置变更",
            events=["system.config_changed"],
            channels=["inapp", channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        assert (await _alog(client))["total"] == 2
        assert (await _alog(client, channel=channel["id"]))["total"] == 1
        assert (await _alog(client, status="pending"))["total"] == 1, "pending 筛选包含发送中的记录"
        assert (await _alog(client, status="sent"))["total"] == 1
        assert (await _alog(client, keyword="配置变更"))["total"] == 2
        assert (await _alog(client, keyword="nothing-matches"))["total"] == 0
        assert (await _alog(client, event="system.config_changed"))["total"] == 2
        assert (await _alog(client, event="user.invited"))["total"] == 0
        assert (await _alog(client, start="2999-01-01T00:00:00Z"))["total"] == 0
        assert (await _alog(client, end="2000-01-01T00:00:00Z"))["total"] == 0
        paged = await _alog(client, page_size=1, page=2)
        assert (paged["total"], len(paged["items"]), paged["page"]) == (2, 1, 2)
        # 「今日送达」按查看者时区算日界：偏移量跟随请求下发，越界直接 422。
        assert (await _alog(client, tz_offset_minutes=480))["summary"] == {
            "pending": 1,
            "failed": 0,
            "sentToday": 1,
            "degraded": False,
        }
        assert (
            await client.get("/api/v1/notifications/deliveries", params={"tz_offset_minutes": 841})
        ).status_code == 422

        exported = await client.get(
            "/api/v1/notifications/deliveries/export",
            params={"lang": "en", "tz_offset_minutes": 480},
        )
        assert exported.status_code == 200, exported.text
        assert exported.headers["content-type"].startswith("text/csv")
        assert "wharttest-notification-log.csv" in exported.headers["content-disposition"]
        lines = exported.text.lstrip("﻿").splitlines()
        assert lines[0] == "Time,Channel,Event,Recipient,Status,Attempts,Error"
        assert len(lines) == 3
        assert all("System config changed" in line for line in lines[1:])
        statuses = {line.split(",")[4] for line in lines[1:]}
        assert statuses == {"Sent", "Sending"}
        # 通道列：内置站内信的名称跟随导出语言；管理员起的通道名原样输出。
        assert sorted(line.split(",")[1] for line in lines[1:]) == sorted(["In-app", "测试通道"])
        exported_zh = await client.get("/api/v1/notifications/deliveries/export", params={"lang": "zh"})
        zh_lines = exported_zh.text.lstrip("﻿").splitlines()
        assert zh_lines[0] == "时间,通道,事件,接收方,状态,尝试次数,失败原因"
        assert sorted(line.split(",")[1] for line in zh_lines[1:]) == sorted(["站内信", "测试通道"])
        # 事件列与页面一致：显示本地化事件名，而不是内部事件键（WHTEST-1174）。
        assert all("变更系统配置" in line for line in zh_lines[1:])


def test_delivery_log_sorting_whitelist_fallback_and_pagination() -> None:
    app = create_app()
    with AsgiTestClient(app) as client:
        channel_alpha = _add_channel(client, name="Alpha")
        channel_bravo = _add_channel(client, name="Bravo")

        row1 = _delivery_row("ntf-sort-1")
        row1.update(
            {
                "channel_id": channel_alpha["id"],
                "channel_kind": "webhook",
                "event": "zeta.event",
                "target": "b@example.com",
                "status": "failed",
                "attempt_count": 2,
                "last_error": "bbb",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                "sent_at": "2026-01-01T00:00:00+00:00",
            }
        )
        row2 = _delivery_row("ntf-sort-2")
        row2.update(
            {
                "channel_id": "inapp",
                "channel_kind": "inapp",
                "event": "alpha.event",
                "target": "c@example.com",
                "status": "sent",
                "attempt_count": 0,
                "last_error": "ccc",
                "created_at": "2026-01-02T00:00:00+00:00",
                "updated_at": "2026-01-02T00:00:00+00:00",
                "sent_at": "2026-01-02T00:00:00+00:00",
            }
        )
        row3 = _delivery_row("ntf-sort-3")
        row3.update(
            {
                "channel_id": channel_bravo["id"],
                "channel_kind": "webhook",
                "event": "beta.event",
                "target": "a@example.com",
                "status": "failed",
                "attempt_count": 1,
                "last_error": "aaa",
                "created_at": "2026-01-03T00:00:00+00:00",
                "updated_at": "2026-01-03T00:00:00+00:00",
                "sent_at": "2026-01-03T00:00:00+00:00",
            }
        )
        inserted = app.state.runtime.core.notifications.store.insert_deliveries(
            [row1, row2, row3]
        )
        assert inserted == {"ntf-sort-1", "ntf-sort-2", "ntf-sort-3"}

        def _log(**params: Any) -> dict[str, Any]:
            resp = client.get("/api/v1/notifications/deliveries", params=params)
            assert resp.status_code == 200, resp.text
            return resp.json()

        default_ids = [item["id"] for item in _log()["items"]]
        assert default_ids == ["ntf-sort-3", "ntf-sort-2", "ntf-sort-1"]

        assert [
            item["id"]
            for item in _log(sort_by="createdAt", sort_dir="asc")["items"]
        ] == ["ntf-sort-1", "ntf-sort-2", "ntf-sort-3"]
        assert [item["id"] for item in _log(sort_by="event", sort_dir="asc")["items"]] == [
            "ntf-sort-2",
            "ntf-sort-3",
            "ntf-sort-1",
        ]
        assert [item["id"] for item in _log(sort_by="event", sort_dir="desc")["items"]] == [
            "ntf-sort-1",
            "ntf-sort-3",
            "ntf-sort-2",
        ]
        assert [
            item["id"] for item in _log(sort_by="channelName", sort_dir="asc")["items"]
        ] == ["ntf-sort-1", "ntf-sort-3", "ntf-sort-2"]
        assert [
            item["id"] for item in _log(sort_by="attemptCount", sort_dir="asc")["items"]
        ] == ["ntf-sort-2", "ntf-sort-3", "ntf-sort-1"]
        assert [item["id"] for item in _log(sort_by="target", sort_dir="asc")["items"]] == [
            "ntf-sort-3",
            "ntf-sort-1",
            "ntf-sort-2",
        ]
        assert [item["id"] for item in _log(sort_by="lastError", sort_dir="asc")["items"]] == [
            "ntf-sort-3",
            "ntf-sort-1",
            "ntf-sort-2",
        ]

        # 排序在分页切片之前：逐页拼接与整表升序一致。
        page1 = _log(sort_by="event", sort_dir="asc", page=1, page_size=2)
        page2 = _log(sort_by="event", sort_dir="asc", page=2, page_size=2)
        assert [item["id"] for item in page1["items"] + page2["items"]] == [
            "ntf-sort-2",
            "ntf-sort-3",
            "ntf-sort-1",
        ]
        assert page1["total"] == 3 and page2["total"] == 3

        # 白名单外的 sort_by 整体回落默认排序，非法 sort_dir 回落默认方向（desc）。
        fallback = _log(sort_by="notAField", sort_dir="asc")
        assert [item["id"] for item in fallback["items"]] == default_ids
        bad_dir = _log(sort_by="event", sort_dir="sideways")
        assert [item["id"] for item in bad_dir["items"]] == [
            "ntf-sort-1",
            "ntf-sort-3",
            "ntf-sort-2",
        ]


def test_sent_today_follows_the_viewers_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    """"今日送达"的日界跟随查看者时区：东八区早上 7 点之前，UTC 的「今天」还从前一天 08:00 算起。"""
    from wharttest_services.notifications import store as store_module
    from wharttest_services.notifications.store import NotificationStore, day_start

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: datetime.tzinfo | None = None) -> datetime:
            fixed = datetime(2026, 11, 23, 18, 30, tzinfo=UTC)  # 东八区的 11-24 02:30
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(store_module, "datetime", _Frozen)
    assert day_start(datetime(2026, 11, 23, 18, 30, tzinfo=UTC), 480).isoformat() == (
        "2026-11-23T16:00:00+00:00"
    )
    assert day_start(datetime(2026, 11, 23, 18, 30, tzinfo=UTC), None).isoformat() == (
        "2026-11-23T00:00:00+00:00"
    )

    evening = _delivery_row("ntf-evening")  # 东八区 11-23 23:30：本地已经是昨天
    evening.update(
        {"sent_at": "2026-11-23T15:30:00+00:00", "created_at": "2026-11-23T15:30:00+00:00"}
    )
    after_midnight = _delivery_row("ntf-after-midnight")  # 东八区 11-24 01:00
    after_midnight.update(
        {"sent_at": "2026-11-23T17:00:00+00:00", "created_at": "2026-11-23T17:00:00+00:00"}
    )
    store = NotificationStore()
    store.insert_deliveries([evening, after_midnight])
    assert store.summary(tenant_id="t-1")["sentToday"] == 2
    assert store.summary(tenant_id="t-1", tz_offset_minutes=480)["sentToday"] == 1
    assert store.summary(tenant_id="t-1", tz_offset_minutes=-480)["sentToday"] == 2


async def test_notification_manage_gates_admin_api_but_not_personal_inbox() -> None:
    app = create_app(require_auth=True)
    # composition 由内核 host 计算：异步用例没有 lifespan，先显式启动运行时。
    await app.state.runtime.start()
    async with _new_client(app) as admin, _new_client(app) as member, _new_client(app) as anon:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _provision(admin, "plain_member", ["project.view"], "plain@example.com")
        await _login(member, "plain@example.com", PWD)
        guarded = [
            "GET /api/v1/notifications/meta",
            "GET /api/v1/notifications/recipients",
            "GET /api/v1/notifications/channels",
            "POST /api/v1/notifications/channels",
            "POST /api/v1/notifications/channels/test",
            "PUT /api/v1/notifications/channels/inapp",
            "POST /api/v1/notifications/channels/inapp/toggle",
            "DELETE /api/v1/notifications/channels/ch-x",
            "GET /api/v1/notifications/rules",
            "POST /api/v1/notifications/rules",
            "PUT /api/v1/notifications/rules/rl-x",
            "POST /api/v1/notifications/rules/rl-x/toggle",
            "DELETE /api/v1/notifications/rules/rl-x",
            "GET /api/v1/notifications/deliveries",
            "GET /api/v1/notifications/deliveries/export",
            "POST /api/v1/notifications/deliveries/ntf-x/retry",
        ]
        for path in guarded:
            method, url = path.split(" ", 1)
            body: dict[str, Any] = {"enabled": False} if url.endswith("/toggle") else {}
            resp = await member.request(method, url, json=body)
            assert resp.status_code == 403, f"{path} -> {resp.status_code}"
            assert resp.json()["code"] == "permission_denied"
        # 个人通知中心只需要登录态。
        for path in ("/api/v1/notifications/me", "/api/v1/notifications/me/unread-count"):
            assert (await member.get(path)).status_code == 200, path
        assert (await member.post("/api/v1/notifications/me/read-all")).status_code == 200
        assert (await anon.get("/api/v1/notifications/me")).status_code == 401

        # 能力位由服务端发布：管理员与被授予该权限点的角色都能在 composition 里看到。
        assert (
            "notification.manage"
            in (await admin.get("/api/ui/composition")).json()["uiCapabilities"]
        )
        assert (
            "notification.manage"
            not in (await member.get("/api/ui/composition")).json()["uiCapabilities"]
        )
        await _provision(
            admin, "notif_admin", ["project.view", "notification.manage"], "notif@example.com"
        )
        async with _new_client(app) as manager:
            await _login(manager, "notif@example.com", PWD)
            assert (
                "notification.manage"
                in (await manager.get("/api/ui/composition")).json()["uiCapabilities"]
            )
            assert (await manager.get("/api/v1/notifications/channels")).status_code == 200
    await app.state.runtime.stop()


async def test_operation_log_never_contains_channel_secrets() -> None:
    app = create_app()
    async with _new_client(app) as client:
        mail = await _aadd_channel(client, "email", "邮件", _EMAIL_CONFIG)
        hook = await _aadd_channel(
            client,
            "webhook",
            "钩子",
            {
                "url": "https://hooks.example.com/send?key=hook-key-value",
                "secret": "hook-secret-value",
                "headers": {"Authorization": "Bearer abcdefghijklmnop"},
            },
        )
        # 草稿测试同样会把凭据放进请求体：操作日志里必须是掩码。
        draft = await client.post(
            "/api/v1/notifications/channels/test",
            json={
                "kind": "webhook",
                "config": {
                    "url": "http://127.0.0.1:9/hook",
                    "secret": "draft-secret-value",
                    "timeoutSeconds": 1,
                },
            },
        )
        assert draft.status_code == 502
        assert draft.json()["code"] == "notification_channel_test_failed"
        assert "draft-secret-value" not in draft.text

        logs = (await client.get("/api/v1/security/oplogs", params={"page_size": 50})).json()
        rows = [row for row in logs["items"] if row["module"] == "notifications"]
        assert len(rows) == 3, "两个新增通道 + 一次测试发送都留痕，并归到 notifications 模块"
        dumped = json.dumps(rows, ensure_ascii=False)
        for secret in (
            "smtp-pass-2026",
            "hook-key-value",
            "hook-secret-value",
            "abcdefghijklmnop",
            "draft-secret-value",
        ):
            assert secret not in dumped, secret
        webhook_row = next(
            row for row in rows if row["action"] == "POST /api/v1/notifications/channels"
        )
        detail = json.loads(webhook_row["detail"])
        assert detail["request"]["config"]["secret"] == "***"
        assert detail["request"]["config"]["headers"] == {"Authorization": "***"}
        assert "hook-key-value" not in detail["request"]["config"]["url"]
        # 日志里是掩码，但库里存的是原值：脱敏只能发生在「留痕」这一步，不能把要发往对端的配置改坏。
        stored = app.state.runtime.core.notifications._channels
        assert stored[hook["id"]]["config"] == {
            "url": "https://hooks.example.com/send?key=hook-key-value",
            "secret": "hook-secret-value",
            "headers": {"authorization": "Bearer abcdefghijklmnop"},
            "contentType": "application/json",
            "payloadTemplate": "",
            "timeoutSeconds": 10.0,
        }
        assert stored[mail["id"]]["config"]["password"] == "smtp-pass-2026"
        test_row = next(
            row for row in rows if row["action"] == "POST /api/v1/notifications/channels/test"
        )
        assert json.loads(test_row["detail"])["request"]["config"]["secret"] == "***"
        assert test_row["status"] == "failure", "对端不可达的测试发送是一条失败的操作记录"
        assert test_row["statusCode"] == 502


async def test_operation_log_masks_webhook_tokens_hidden_in_the_url_path() -> None:
    """Slack / 飞书把 Webhook 密钥放在地址的路径末段：操作日志不能比通道接口多露出任何一段。"""
    from wharttest_services.oplogs import encode_detail

    token = "XF3k9Qw7Lm2Pz8Rt4Vb6Ny1C"
    slack_url = f"https://hooks.slack.com/services/T0AAAA/B0BBBB/{token}"
    app = create_app()
    async with _new_client(app) as client:
        created = await _aadd_channel(client, "webhook", "Slack 告警", {"url": slack_url})
        assert created["config"]["url"] == f"https://hooks.slack.com/services/T0AAAA/B0BBBB/…****{token[-4:]}"
        # 草稿测试同样把整条地址放进了请求体（指向不可达的本机端口，不产生外部请求）。
        draft = await client.post(
            "/api/v1/notifications/channels/test",
            json={"kind": "webhook", "config": {"url": f"http://127.0.0.1:9/hook/{token}", "timeoutSeconds": 1}},
        )
        assert draft.status_code == 502
        logs = (await client.get("/api/v1/security/oplogs", params={"page_size": 50})).json()["items"]
        rows = [row for row in logs if row["module"] == "notifications"]
        assert len(rows) == 2
        assert token not in json.dumps(rows, ensure_ascii=False)
        created_row = next(
            row for row in rows if row["action"] == "POST /api/v1/notifications/channels"
        )
        assert json.loads(created_row["detail"])["request"]["config"]["url"] == (
            f"https://hooks.slack.com/services/T0AAAA/B0BBBB/…****{token[-4:]}"
        )
        # 日志里是掩码，库里存的是原值：地址要原样发往对端。
        assert app.state.runtime.core.notifications._channels[created["id"]]["config"]["url"] == slack_url

    # 只对通知通道路径生效：别处的长路径段（下载地址、回调地址）照常完整留痕。
    long_url = "https://example.com/api/abcdefghijklmnopqrstuvwxyz012345"
    elsewhere = json.loads(encode_detail({"request": {"url": long_url}}, path="/api/v1/ai/mcp/external"))
    assert elsewhere["request"]["url"] == long_url
    mine = json.loads(encode_detail({"request": {"url": long_url}}, path="/api/v1/notifications/channels"))
    assert mine["request"]["url"] == "https://example.com/api/…****2345"

    # 查询串里的签名 / 鉴权参数：接口展示与操作日志留痕必须露出同样多的信息（都掩码）。
    from wharttest_services.notifications.channels import mask_webhook_url

    signed_url = (
        "https://hooks.example.com/notify?access_token=Tok3nValue&sign=SuperSecretSign&auth=AuthValue"
    )
    shown = mask_webhook_url(signed_url)
    logged = json.loads(
        encode_detail({"request": {"config": {"url": signed_url}}}, path="/api/v1/notifications/channels")
    )["request"]["config"]["url"]
    for secret in ("Tok3nValue", "SuperSecretSign", "AuthValue"):
        assert secret not in shown and secret not in logged, secret
    assert "sign=%2A%2A%2A" in logged and "auth=%2A%2A%2A" in logged


def test_health_reports_notification_state_and_service_stays_out_of_snapshots() -> None:
    from wharttest_services.persistence import CORE_SCHEMA_DDL, DatabasePersistenceManager

    app = create_app()
    with AsgiTestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["notifications"] == {
            "backend": "memory",
            "buffered": 0,
            "degraded": False,
            "queued": 0,
            "configLoaded": True,
        }
        # 操作日志的状态块不受影响（另一个功能对它有精确断言）。
        assert set(health["operationLog"]) == {"backend", "buffered", "degraded", "retentionDays"}
    # 通知服务持有锁与 asyncio 对象，永远不能进入 L1 pickle 快照。
    assert "notifications" not in DatabasePersistenceManager.SERVICE_NAMES
    for table in (
        "core_notification_channels",
        "core_notification_rules",
        "core_notification_deliveries",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in CORE_SCHEMA_DDL
    assert "core_notification_deliveries" in DatabasePersistenceManager._COUNTED_TABLES


# ----------------------------------------------------------------------
# 8. PG 不可用时的降级口径
# ----------------------------------------------------------------------
def _delivery_row(delivery_id: str = "ntf-row-1") -> dict[str, Any]:
    from wharttest_services.notifications.store import DELIVERY_COLUMNS

    row: dict[str, Any] = {column: "" for column in DELIVERY_COLUMNS}
    row.update(
        {
            "id": delivery_id,
            "tenant_id": "t-1",
            "user_id": "u-1",
            "event": "user.invited",
            "level": "info",
            "channel_id": "inapp",
            "channel_kind": "inapp",
            "title": "邀请成员：李四",
            "status": "sent",
            "repeat_count": 1,
            "attempt_count": 0,
            "latency_ms": None,
            "created_at": "2026-11-24T00:00:00+00:00",
            "updated_at": "2026-11-24T00:00:00+00:00",
            "sent_at": "2026-11-24T00:00:00+00:00",
        }
    )
    return row


def test_store_buffers_deliveries_and_degrades_reads_while_postgres_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wharttest_services.notifications.store import (
        DELIVERY_COLUMNS,
        NotificationStore,
        StoreUnavailable,
        now_iso,
    )

    def refuse() -> None:
        raise ConnectionRefusedError("connection refused")

    store = NotificationStore()
    store._dsn = (
        "postgresql://u:p@127.0.0.1:1/wharttest"  # 已配置 PG：按「不可用」处理，绝不变成内存模式
    )
    monkeypatch.setattr(store, "_connection", refuse)
    row = _delivery_row()
    store.insert_deliveries([row])
    assert list(store._deliveries) == [row["id"]], "连接类故障：投递记录进入有界缓冲"
    assert store.status()["backend"] == "postgresql" and store.status()["buffered"] == 1

    # 读路径显式降级：只可见缓冲中的记录，并打上 degraded 标记。
    inbox = store.list_inbox(tenant_id="t-1", user_id="u-1")
    assert (inbox["degraded"], inbox["total"]) == (True, 1)
    assert store.unread_count(tenant_id="t-1", user_id="u-1") == {"unread": 1, "degraded": True}
    assert store.list_log(tenant_id="t-1")["degraded"] is True
    assert store.summary(tenant_id="t-1")["degraded"] is True

    # 投递本身不依赖 PG：缓冲中的外部投递照常可以认领和更新（站内信行不是待发送记录，认领不到）。
    assert store.claim_delivery(row["id"], now=now_iso()) is None
    outbound = _delivery_row("ntf-row-2")
    outbound.update(
        {"user_id": "", "channel_id": "ch-1", "channel_kind": "webhook", "status": "pending"}
    )
    store.insert_deliveries([outbound])
    assert store.claim_delivery(outbound["id"], now=now_iso())["status"] == "sending"
    store.update_delivery(outbound["id"], {"status": "sent"})
    assert store.get_delivery(outbound["id"])["status"] == "sent"
    assert store.claim_delivery(outbound["id"], now=now_iso()) is None

    # 配置是管理员写的、必须可靠落盘：读写都明确失败，不能静默当成空。
    with pytest.raises(StoreUnavailable):
        store.load_channels()
    with pytest.raises(StoreUnavailable):
        store.save_channel({"id": "ch-x", "tenant_id": "t-1", "kind": "email", "name": "x"})

    # PG 恢复：下一次读先把缓冲补写进去（带着最新状态），读不再降级。
    statements: list[tuple[str, Any]] = []

    class _FakeConnection:
        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            statements.append((sql, params))
            return []

    monkeypatch.setattr(store, "_connection", lambda: _FakeConnection())
    store._write_retry_after = store._read_retry_after = 0.0
    inbox = store.list_inbox(tenant_id="t-1", user_id="u-1")
    assert inbox["degraded"] is False
    assert store._deliveries == {}
    sql, params = next(
        (statement, values)
        for statement, values in statements
        if statement.startswith("INSERT INTO core_notification_deliveries")
        and values[DELIVERY_COLUMNS.index("id")] == "ntf-row-2"
    )
    assert "ON CONFLICT (id) DO UPDATE" in sql, "缓冲补写是至少一次语义，重放不能产生重复行"
    assert params[DELIVERY_COLUMNS.index("status")] == "sent"
    assert params[DELIVERY_COLUMNS.index("attempt_count")] == 1
    assert store.status()["degraded"] is False


def test_mark_read_distinguishes_all_from_no_ids_and_never_mutates_a_failed_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """None = 全部已读，[] = 什么都不改；PG 写失败时缓冲里的行不能先被改成已读。"""
    from wharttest_services.notifications.store import NotificationStore, StoreUnavailable

    memory = NotificationStore()
    memory.insert_deliveries([_delivery_row("ntf-a"), _delivery_row("ntf-b")])
    assert memory.mark_read(tenant_id="t-1", user_id="u-1", delivery_ids=[]) == 0
    assert memory.unread_count(tenant_id="t-1", user_id="u-1")["unread"] == 2
    assert memory.mark_read(tenant_id="t-1", user_id="u-1", delivery_ids=["ntf-a"]) == 1
    assert memory.unread_count(tenant_id="t-1", user_id="u-1")["unread"] == 1
    assert memory.mark_read(tenant_id="t-1", user_id="u-1") == 1

    def refuse() -> None:
        raise ConnectionRefusedError("connection refused")

    store = NotificationStore()
    store._dsn = "postgresql://u:p@127.0.0.1:1/wharttest"
    monkeypatch.setattr(store, "_connection", refuse)
    row = _delivery_row()
    store.insert_deliveries([row])
    with pytest.raises(StoreUnavailable):
        store.mark_read(tenant_id="t-1", user_id="u-1")
    assert store._deliveries[row["id"]]["read_at"] == "", "写失败不能在缓冲里留下已读痕迹"
    assert store.unread_count(tenant_id="t-1", user_id="u-1") == {"unread": 1, "degraded": True}


async def test_api_reports_postgres_outage_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    import wharttest_services.persistence as persistence_module
    from wharttest_services.notifications import store as store_module

    class _RefusingConnection:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(persistence_module, "PostgresWireConnection", _RefusingConnection)
    monkeypatch.setattr(store_module, "PostgresWireConnection", _RefusingConnection)
    app = create_app(database_url="postgresql://wharttest:wharttest@127.0.0.1:1/wharttest")
    async with _new_client(app) as client:
        health = (await client.get("/api/health")).json()
        assert health["databaseBackend"] == "postgresql-unavailable"
        assert (health["notifications"]["backend"], health["notifications"]["configLoaded"]) == (
            "postgresql",
            False,
        )

        unavailable = await client.get("/api/v1/notifications/channels")
        assert unavailable.status_code == 503
        assert unavailable.json()["code"] == "notification_backend_unavailable"
        denied = await client.post(
            "/api/v1/notifications/rules",
            json=_rule_payload(
                name="不会保存",
                events=["user.invited"],
                channels=["inapp"],
                recipients={"mode": "all"},
            ),
        )
        assert denied.status_code == 503, "配置写入不能「看起来保存成功」"
        # 个人通知中心仍可读：明确告知结果是降级的。
        inbox = await client.get("/api/v1/notifications/me")
        assert inbox.status_code == 200
        assert inbox.json()["degraded"] is True
        # 业务写操作完全不受影响。
        invited = await client.post(
            "/api/v1/users/invite",
            json={
                "email": "lisi@example.com",
                "displayName": "李四",
                "role": "admin",
                "initialPassword": PWD,
            },
        )
        assert invited.status_code == 200, invited.text


def test_statement_timeout_buffers_the_batch_instead_of_dropping_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """语句被超时取消只是这一次没写完：行本身没有问题，进缓冲等补写；这也不是实例不可用，不进退避。"""
    from wharttest_services.notifications.store import NotificationStore

    class _SlowConnection:
        def close(self) -> None:
            pass

        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            raise RuntimeError(
                "PostgreSQL query error: ERROR | 57014 | canceling statement due to statement timeout"
            )

    class _RejectingConnection:
        def close(self) -> None:
            pass

        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            if any(isinstance(item, str) and item == "ntf-bad" for item in params):
                raise RuntimeError(
                    "PostgreSQL query error: ERROR | 22021 | invalid byte sequence for encoding"
                )
            return []

    store = NotificationStore()
    store._dsn = "postgresql://u:p@127.0.0.1:1/wharttest"
    monkeypatch.setattr(store, "_connection", lambda: _SlowConnection())
    accepted = store.insert_deliveries([_delivery_row("ntf-slow-1"), _delivery_row("ntf-slow-2")])
    assert accepted == {"ntf-slow-1", "ntf-slow-2"}, "进缓冲同样算「已收下」：恢复后补写并照常投递"
    assert (store.status()["buffered"], store.status()["degraded"]) == (2, False)

    # 真正的数据级错误才丢行：被拒绝的行不在返回值里，调用方据此摘掉它的去重条目。
    monkeypatch.setattr(store, "_connection", lambda: _RejectingConnection())
    accepted = store.insert_deliveries([_delivery_row("ntf-bad"), _delivery_row("ntf-good")])
    assert accepted == {"ntf-good"}
    # 这次写入成功：先前缓冲的两行一并补写完毕，缓冲清空。
    assert store._deliveries == {}
    assert (store.status()["buffered"], store.status()["degraded"]) == (0, False)


def test_status_never_waits_for_the_io_lock() -> None:
    """健康检查跑在事件循环上：PG 挂起时工作线程会长时间持有 IO 锁，status() 绝不能跟着卡住。"""
    from wharttest_services.notifications.store import NotificationStore

    store = NotificationStore()
    held, release = threading.Event(), threading.Event()

    def _hold_the_lock() -> None:
        with store._lock:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=_hold_the_lock, daemon=True)
    holder.start()
    assert held.wait(5)
    try:
        started = time.perf_counter()
        assert store.status()["backend"] == "memory", "拿不到锁就回报上一次的快照"
        assert time.perf_counter() - started < 1.0
    finally:
        release.set()
        holder.join(5)
    store._dsn = "postgresql://u:p@127.0.0.1:1/wharttest"
    assert store.status()["backend"] == "postgresql", "锁空出来后立即反映真实状态"


async def test_data_level_postgres_errors_degrade_reads_and_fail_writes_explicitly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PG 连得上，但这次读写被拒绝（表缺失 / 没权限 / 语句超时）：读按降级返回、写明确报 503，
    既不能变成 500，也不能拖垮启动。"""
    import wharttest_services.persistence as persistence_module
    from wharttest_services.notifications import store as store_module

    class _RefusingConnection:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise ConnectionRefusedError("connection refused")

    class _RejectedConnection:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def close(self) -> None:
            pass

        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            raise RuntimeError(
                'PostgreSQL query error: ERROR | 42P01 | relation "core_notification_channels" does not exist'
            )

    monkeypatch.setattr(persistence_module, "PostgresWireConnection", _RefusingConnection)
    monkeypatch.setattr(store_module, "PostgresWireConnection", _RejectedConnection)
    app = create_app(database_url="postgresql://wharttest:wharttest@127.0.0.1:1/wharttest")
    async with _new_client(app) as client:
        service = app.state.runtime.core.notifications
        assert service.status()["configLoaded"] is False, "启动不被拖垮：按「已配置但暂不可用」处理"
        for method, path, body in (
            ("GET", "/api/v1/notifications/channels", None),
            ("GET", "/api/v1/notifications/rules", None),
            (
                "POST",
                "/api/v1/notifications/channels",
                _channel_payload("webhook", "x", {"url": "https://example.com/hook"}),
            ),
        ):
            resp = await client.request(method, path, json=body)
            assert resp.status_code == 503, (method, path, resp.status_code, resp.text)
            assert resp.json()["code"] == "notification_backend_unavailable"
        inbox = await client.get("/api/v1/notifications/me")
        assert (inbox.status_code, inbox.json()["degraded"]) == (200, True)
        unread = await client.get("/api/v1/notifications/me/unread-count")
        assert (unread.status_code, unread.json()["degraded"]) == (200, True)
        # 这不是实例不可用：不进入退避窗口，下一次调用照常尝试。
        assert service.status()["degraded"] is False


async def test_outage_reports_unavailable_instead_of_not_found_or_fake_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配置已在启动时载入，之后 PG 断开：手动重发不能误报 404，标记已读不能假报成功。"""
    import wharttest_services.persistence as persistence_module
    from wharttest_services.notifications import store as store_module

    link: dict[str, bool] = {"down": False}

    class _RefusingConnection:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            raise ConnectionRefusedError("connection refused")

    class _SwitchableConnection:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def close(self) -> None:
            pass

        def execute(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
            if link["down"]:
                raise ConnectionRefusedError("connection refused")
            return []

    monkeypatch.setattr(persistence_module, "PostgresWireConnection", _RefusingConnection)
    monkeypatch.setattr(store_module, "PostgresWireConnection", _SwitchableConnection)
    app = create_app(database_url="postgresql://wharttest:wharttest@127.0.0.1:1/wharttest")
    async with _new_client(app) as client:
        assert (await client.get("/api/v1/notifications/channels")).status_code == 200
        link["down"] = True
        retry = await client.post("/api/v1/notifications/deliveries/ntf-x/retry")
        assert (retry.status_code, retry.json()["code"]) == (503, "notification_backend_unavailable")
        read = await client.post("/api/v1/notifications/me/read", json={"ids": ["ntf-x"]})
        assert (read.status_code, read.json()["code"]) == (503, "notification_backend_unavailable")
        read_all = await client.post("/api/v1/notifications/me/read-all")
        assert (read_all.status_code, read_all.json()["code"]) == (503, "notification_backend_unavailable")


# ----------------------------------------------------------------------
# 9. PG 真实落表与重启存活
async def test_notification_state_survives_restart_in_postgres(
    postgres_test_dsn: str, hook_server: _HookServer
) -> None:
    from types import SimpleNamespace

    from wharttest_server.runtime import PlatformRuntime
    from wharttest_services.notifications.store import NotificationStore, now_iso

    # 异步用例没有 lifespan：worker 不运行，外部投递停在 pending，正好模拟「进程在发送前退出」。
    first = PlatformRuntime(database_url=postgres_test_dsn)
    app = create_app(first)
    async with _new_client(app) as client:
        assert (await client.get("/api/health")).json()["notifications"]["backend"] == "postgresql"
        channel = await _aadd_channel(
            client, config={"url": hook_server.url, "secret": "restart-secret"}
        )
        rule = await _aadd_rule(
            client,
            name="配置变更",
            events=["system.config_changed"],
            channels=["inapp", channel["id"]],
            recipients={"mode": "actor"},
        )
        await _trigger_config_change(client)
        inbox = await _ainbox(client)
        assert (inbox["total"], inbox["degraded"]) == (1, False)
        assert (await client.post("/api/v1/notifications/me/read-all")).json()["updated"] == 1
        rows = await _alog(client)
        assert sorted((row["channelKind"], row["status"]) for row in rows["items"]) == [
            ("inapp", "sent"),
            ("webhook", "pending"),
        ]
    await first.stop()

    # 模拟重启：全新运行时从 PG 载入渠道 / 规则 / 已读状态，遗留的待发送记录由新进程的 worker 接手。
    second = PlatformRuntime(database_url=postgres_test_dsn)
    app2 = create_app(second)
    service = second.core.notifications
    async with _new_client(app2) as client:
        channels = (await client.get("/api/v1/notifications/channels")).json()["items"]
        assert [item["id"] for item in channels] == ["inapp", channel["id"]]
        stored = next(item for item in channels if item["id"] == channel["id"])
        assert stored["config"]["hasSecret"] is True, "签名密钥随配置落库，重启后仍然可用"
        assert stored["ruleCount"] == 1
        rules = (await client.get("/api/v1/notifications/rules")).json()["items"]
        assert [item["id"] for item in rules] == [rule["id"]]
        assert rules[0]["events"] == ["system.config_changed"]
        assert rules[0]["triggerCount"] == 2, "最近触发由投递记录推导，重启后仍然正确"
        assert (await _ainbox(client))["total"] == 1
        assert (await client.get("/api/v1/notifications/me/unread-count")).json()["unread"] == 0
        log = await _alog(client)
        assert (log["total"], log["degraded"]) == (2, False)
        sorted_names = await _alog(client, sort_by="channelName", sort_dir="asc")
        reverse_names = await _alog(client, sort_by="channelName", sort_dir="desc")
        assert [row["id"] for row in sorted_names["items"]] == list(
            reversed([row["id"] for row in reverse_names["items"]])
        )
        fallback_pg = await _alog(client, sort_by="notAField", sort_dir="asc")
        assert [row["id"] for row in fallback_pg["items"]] == [
            row["id"] for row in log["items"]
        ]

        await service.start()
        assert await service.process_due() == 1, "启动时恢复队列：遗留的 pending 记录被接手发送"
        assert hook_server.wait_for(1)
        assert hook_server.requests[0]["headers"]["x-wharttest-signature"].startswith("sha256=")
        statuses = sorted(
            (row["channelKind"], row["status"]) for row in (await _alog(client))["items"]
        )
        assert statuses == [("inapp", "sent"), ("webhook", "sent")]
        await service.stop()

        # 认领是原子的：两个进程同时抢同一条待发送记录，只有一个成功。
        manager = SimpleNamespace(dsn=postgres_test_dsn, memory_only=False)
        store_a, store_b = NotificationStore(), NotificationStore()
        store_a.bind_persistence(manager)
        store_b.bind_persistence(manager)
        row = _delivery_row("ntf-claim-race")
        row.update(
            {
                "user_id": "",
                "channel_id": channel["id"],
                "channel_kind": "webhook",
                "status": "pending",
            }
        )
        store_a.insert_deliveries([row])
        now = now_iso()
        claims = [
            store_a.claim_delivery(row["id"], now=now),
            store_b.claim_delivery(row["id"], now=now),
        ]
        assert sorted(item is None for item in claims) == [False, True]
        winner = next(item for item in claims if item is not None)
        assert winner["attempt_count"] == 1
        assert store_b.get_delivery(row["id"])["status"] == "sending"
        store_a.close()
        store_b.close()
    await second.stop()


# ----------------------------------------------------------------------
# 10. 留存、僵尸投递恢复与部署配置
# ----------------------------------------------------------------------
def test_retention_precedence_and_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    from wharttest_services.notifications.service import _retention_days

    monkeypatch.delenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", raising=False)
    assert _retention_days() == 30
    monkeypatch.setenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", "7")
    assert _retention_days() == 7
    monkeypatch.setenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", "0")
    assert _retention_days() == 0, "0 表示永久保留"
    # 负数 / 非整数是配置错误：不能悄悄折成 0（那等于永久保留）。
    monkeypatch.setenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", "-30")
    assert _retention_days() == 30
    monkeypatch.setenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", "soon")
    assert _retention_days() == 30


def test_purge_removes_only_expired_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    service = CoreNotificationService()
    expired = _delivery_row("ntf-expired")
    expired["created_at"] = "2020-01-01T00:00:00+00:00"
    fresh = _delivery_row("ntf-fresh")
    # _delivery_row 默认 created_at 写死 2026-11-24，而留存窗口（默认 30 天）随真实时钟滚动，
    # 越过该日期后「fresh」也会被判过期（2026-12-24 起该用例必炸）。fresh 行改成昨天的动态时间。
    fresh["created_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    service.store.insert_deliveries([expired, fresh])
    monkeypatch.setenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", "0")
    assert service.purge_expired() == 0, "0 表示永久保留"
    monkeypatch.setenv("WHARTTEST_NOTIFICATION_RETENTION_DAYS", "30")
    assert service.purge_expired() == 1
    assert service.store.get_delivery("ntf-expired") is None
    assert service.store.get_delivery("ntf-fresh") is not None


def test_stale_sending_rows_are_requeued_by_the_queue_sweep() -> None:
    """进程在发送途中退出会留下 sending 僵尸行：超过宽限期后由巡检放回队列，不会永远卡住。"""
    from wharttest_services.notifications.store import STALE_SENDING_AFTER, now_iso

    service = CoreNotificationService()
    stuck = _delivery_row("ntf-stuck")
    stuck.update(
        {
            "user_id": "",
            "channel_id": "ch-1",
            "channel_kind": "webhook",
            "status": "sending",
            "updated_at": (datetime.fromisoformat(now_iso()) - STALE_SENDING_AFTER * 2).isoformat(),
        }
    )
    service.store.insert_deliveries([stuck])
    assert service.store.due_delivery_ids(now=now_iso()) == ["ntf-stuck"]
    assert service.store.get_delivery("ntf-stuck")["status"] == "pending"
    # 刚被认领的行还在宽限期内：不会被别的进程重复认领。
    claimed = service.store.claim_delivery("ntf-stuck", now=now_iso())
    assert claimed is not None
    assert service.store.due_delivery_ids(now=now_iso()) == []


def test_compose_forwards_notification_retention_setting() -> None:
    compose = yaml.safe_load((Path(__file__).resolve().parents[1] / "docker-compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["control-plane"]["environment"]
    assert environment["WHARTTEST_NOTIFICATION_RETENTION_DAYS"] == "${WHARTTEST_NOTIFICATION_RETENTION_DAYS:-}"
