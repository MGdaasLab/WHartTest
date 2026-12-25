"""默认流转与个人静音（服务 · notifications，docs/NOTIFICATIONS.md §12 / §13）。

覆盖：
1. 默认发当事人：插件事件（subject=actor）默认发发起人，投递 ruleId 为空、payload.origin 是 personal；
2. 平台操作事件默认流转：``user.updated`` / ``user.role_changed`` 的当事人收到当事人视角标题，
   操作人也是当事人时不发；投递摘要带 origin / projectId / pluginId / instanceKey；
3. 项目成员事件：移出 / 加入（解析器）/ 换负责人 / 删除 / 归档 / 恢复，当事人与项目名口径；
4. 整份替换成员：主事件无当事人、规则照常触发，合成的增 / 删事件各自走默认流转；
5. 个人静音：default=off 不发；项目级事件按项目覆盖；平台级事件求值不看项目；插件事件按事件带的 project_id；
6. 静音压过规则：按人投的（站内信 / 邮件）静音生效，Webhook 与邮件通道固定地址照发，covered 去重不变；
7. 早返回：当事人为空且无规则 → ``matched=1``、零 IO；当事人为空但有规则 → 规则照常展开；
8. ``cares_about``：路由下有带默认受众的事件时零规则也为真；
9. ``subject == "none"`` 的事件不受个人开关影响；
10. 邮件渠道、instance 幂等、管理员规则叠加去重、对外访问地址、语言、外发事实标签、租户隔离、
    身份服务未注入时当事人照样解析。
"""

from __future__ import annotations

import json
import smtplib
import threading
from collections.abc import Iterator
from email import message_from_bytes, policy
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_contracts import PluginNotificationEventSpec, PluginNotificationFactSpec
from wharttest_server import create_app
from wharttest_services.notifications import CoreNotificationService, OperationEvent
from wharttest_services.notifications.catalog import (
    plugin_event_key,
    register_plugin_events,
    specs_from_manifest,
    unregister_plugin_events,
)
from wharttest_services.notifications.channels import OutboundMessage, webhook_payload
from wharttest_services.notifications.service_common import (
    DEFAULT_TENANT,
    PUBLIC_BASE_URL_ENV,
    public_base_url,
)

ADMIN_PWD = "123456"
PWD = "Notify#2026"
ADMIN_EMAIL = "admin@admin.com"

# 测试插件与它声明的事件（登记 / 注销见 plugin_event 夹具：目录是模块级全局状态）。
_PLUGIN_ID = "com.x.p"
_EVENT_SPEC = PluginNotificationEventSpec(
    key="run.finished",
    title="执行结束",
    titleEn="Run finished",
    level="info",
    link="/api-testing",
    facts=[PluginNotificationFactSpec(key="status", label="状态", labelEn="Status")],
)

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


# ----------------------------------------------------------------------
# 测试替身
# ----------------------------------------------------------------------
class _FakeSmtp:
    """SMTP 替身：抓取发出的邮件原文（照存量 test_notifications.py 的做法）。"""

    sent: list[dict[str, Any]] = []

    def __init__(self, host: str, port: int, timeout: float = 10.0, context: Any = None) -> None:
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
        return 235, b"ok"

    def mail(self, from_addr: str) -> tuple[int, bytes]:
        self.from_addr = from_addr
        return 250, b"ok"

    def rcpt(self, to: str) -> tuple[int, bytes]:
        self.rcpt_to = to
        return 250, b"ok"

    def data(self, body: bytes) -> tuple[int, bytes]:
        _FakeSmtp.sent.append({"from": self.from_addr, "to": self.rcpt_to, "raw": body})
        return 250, b"2.0.0 OK"


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> type[_FakeSmtp]:
    _FakeSmtp.sent = []
    monkeypatch.setattr(smtplib, "SMTP_SSL", _FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP", _FakeSmtp)
    return _FakeSmtp


class _HookServer:
    """本地 Webhook 接收端：记录收到的请求（照存量 test_notifications.py 的做法）。"""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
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
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", len(b"ok"))
                    self.end_headers()
                    self.wfile.write(b"ok")
                except OSError:
                    pass  # 客户端中途断开：接收端照常服务下一个请求

            def log_message(self, *_args: Any) -> None:
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}/hook"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def hook_server() -> Iterator[_HookServer]:
    server = _HookServer()
    yield server
    server.close()


@pytest.fixture
def plugin_event() -> Iterator[str]:
    """登记测试插件的一个事件，用完即注销：不能漏进同进程的其他用例。"""
    register_plugin_events(_PLUGIN_ID, "接口测试", specs_from_manifest([_EVENT_SPEC]))
    try:
        yield plugin_event_key(_PLUGIN_ID, "run.finished")
    finally:
        unregister_plugin_events(_PLUGIN_ID)


# ----------------------------------------------------------------------
# 辅助函数
# ----------------------------------------------------------------------
def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _invite(admin: AsyncClient, email: str, name: str) -> str:
    """邀请一名成员并返回 id（默认流转测试里通常作发起人 / 当事人）。"""
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": name, "role": "admin", "initialPassword": PWD},
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


def _notifications(app: Any) -> CoreNotificationService:
    return app.state.runtime.core.notifications


def _run_event(
    key: str,
    *,
    actor_id: str,
    actor_name: str,
    instance_key: str,
    project_id: str = "",
    link: str = "/x",
    plugin_id: str = _PLUGIN_ID,
    target_name: str = "回归冒烟",
    tenant_id: str = DEFAULT_TENANT,
) -> OperationEvent:
    return OperationEvent(
        key=key,
        tenant_id=tenant_id,
        actor_id=actor_id,
        actor_name=actor_name,
        target_name=target_name,
        project_id=project_id,
        plugin_id=plugin_id,
        link=link,
        instance_key=instance_key,
        facts={"status": "failed"},
    )


def _op(
    method: str,
    template: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    actor_id: str = "u-admin",
    actor_name: str = "段先生",
    tenant_id: str = DEFAULT_TENANT,
    trace_id: str = "tr-1",
    prior_names: dict[str, str] | None = None,
    members_before: dict[str, dict[str, str]] | None = None,
    members_after: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """构造一次写操作的观测值（observe_operation 的入参，形状与中间件一致）。"""
    out: dict[str, Any] = {
        "method": method,
        "template": template,
        "path": template,
        "params": params or {},
        "body": body or {},
        "tenant_id": tenant_id,
        "actor_id": actor_id,
        "actor_name": actor_name,
        "trace_id": trace_id,
        "ip": "10.0.0.1",
        "prior_names": prior_names or {},
    }
    if members_before is not None:
        out["members_before"] = members_before
    if members_after is not None:
        out["members_after"] = members_after
    return out


async def _ainbox_of(
    service: CoreNotificationService, user_id: str, tenant: str = DEFAULT_TENANT
) -> dict[str, Any]:
    return await service.inbox_async(tenant_id=tenant, user_id=user_id)


async def _alog(client: AsyncClient, **params: Any) -> dict[str, Any]:
    resp = await client.get("/api/v1/notifications/deliveries", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _aadd_channel(
    client: AsyncClient, kind: str = "webhook", name: str = "测试通道", config: dict[str, Any] | None = None
) -> dict[str, Any]:
    resp = await client.post("/api/v1/notifications/channels", json={"kind": kind, "name": name, "config": config})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _aadd_rule(client: AsyncClient, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "测试规则",
        "events": ["user.invited"],
        "channels": ["inapp"],
        "recipients": {"mode": "actor"},
        "dedupeMinutes": 0,
    }
    payload.update(overrides)
    resp = await client.post("/api/v1/notifications/rules", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _drain(app: Any) -> int:
    """直接驱动一轮后台投递（异步用例没有 lifespan，worker 不会自己跑）。"""
    return await app.state.runtime.core.notifications.process_due()


# ----------------------------------------------------------------------
# 1. 默认发当事人：插件事件（subject=actor）
# ----------------------------------------------------------------------
async def test_actor_gets_a_personal_inapp_row_by_default(plugin_event: str) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")

        result = await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="i-1")
        )
        assert result == {"matched": 1, "delivered": 1, "deduplicated": 0}

        inbox = await _ainbox_of(service, actor_id)
        assert inbox["total"] == 1
        item = inbox["items"][0]
        assert (item["ruleId"], item["ruleName"], item["event"]) == ("", "", plugin_event)
        assert item["payload"]["origin"] == "personal"
        assert item["payload"]["pluginId"] == _PLUGIN_ID
        assert item["payload"]["instanceKey"] == "i-1"
        assert item["link"] == "/x"
        assert item["title"] == "执行结束：回归冒烟"
        assert "李四" in item["body"] and "状态" in item["body"] and "failed" in item["body"]
        # 当事人只有发起人：别的成员（管理员）不收。
        assert (await _ainbox_of(service, "u-admin"))["total"] == 0


# ----------------------------------------------------------------------
# 2. 平台操作事件默认流转（走 observe_operation）
# ----------------------------------------------------------------------
async def test_platform_operation_events_flow_to_the_target_user() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        target_id = await _invite(admin, "runner@example.com", "李四")

        result = await service.observe_operation(
            _op("PUT", "/api/v1/users/{user_id}", params={"user_id": target_id}, body={"displayName": "李四新名"})
        )
        assert result == {"matched": 1, "delivered": 1, "deduplicated": 0}
        items = (await _ainbox_of(service, target_id))["items"]
        assert len(items) == 1
        item = items[0]
        # 当事人视角短文案做标题（平台级不带对象名）；正文带操作人。
        assert item["title"] == "成员信息已更新"
        assert "段先生" in item["body"]
        # 默认流转行的摘要：origin=personal、ruleId 为空、projectId / pluginId / instanceKey 恒带（这里为空）。
        assert item["ruleId"] == ""
        assert item["payload"]["origin"] == "personal"
        assert item["payload"]["projectId"] == ""
        assert item["payload"]["pluginId"] == ""
        assert item["payload"]["instanceKey"] == ""
        # 操作人不收自己刚做的事。
        assert (await _ainbox_of(service, "u-admin"))["total"] == 0

        # 角色变更是另一条事件（level 跟随目录默认 warning），同样发当事人。
        await service.observe_operation(
            _op(
                "PUT",
                "/api/v1/users/{user_id}",
                params={"user_id": target_id},
                body={"role": "member"},
                trace_id="tr-2",
            )
        )
        items = (await _ainbox_of(service, target_id))["items"]
        assert {row["title"] for row in items} == {"角色已变更", "成员信息已更新"}
        by_title = {row["title"]: row for row in items}
        assert by_title["角色已变更"]["level"] == "warning"

        # 操作人也是当事人（管理员改自己）：不发。
        result = await service.observe_operation(
            _op("PUT", "/api/v1/users/{user_id}", params={"user_id": "u-admin"}, body={"displayName": "段先生"}, trace_id="tr-3")
        )
        assert result == {"matched": 1, "delivered": 0, "deduplicated": 0}
        assert (await _ainbox_of(service, "u-admin"))["total"] == 0


async def test_platform_operation_titles_follow_the_platform_language() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        target_id = await _invite(admin, "runner@example.com", "李四")
        assert (
            await admin.put("/api/v1/system/config", json={"language": "English"})
        ).status_code == 200
        await service.observe_operation(
            _op("PUT", "/api/v1/users/{user_id}", params={"user_id": target_id}, body={"displayName": "Li Si"})
        )
        item = (await _ainbox_of(service, target_id))["items"][0]
        assert item["title"] == "Profile updated"
        assert "段先生" in item["body"]
        assert "已更新" not in item["body"]


async def test_personal_rows_follow_each_recipient_language(plugin_event: str) -> None:
    """默认流转按收件人的界面语言渲染（WHTEST-2580）：中文用户收中文、英文用户收英文。

    平台语言保持默认中文；Tom 把自己的外观偏好（ui-prefs/appearance）切到英文后，
    同一目录事件的站内信标题 / 正文 / 事实标签按他的语言渲染，李四不受影响。
    """
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        zh_user = await _invite(admin, "zh-runner@example.com", "李四")
        en_user = await _invite(admin, "en-runner@example.com", "Tom")

        # Tom 登录后把个人外观语言切到英文（外观偏好按账号存，登录即可写）。
        async with _new_client(app) as tom:
            await _login(tom, "en-runner@example.com", PWD)
            saved = await tom.put(
                "/api/v1/me/ui-prefs/appearance",
                json={
                    "value": {
                        "theme": "light",
                        "language": "en",
                        "density": "comfortable",
                        "dateFormat": "YYYY-MM-DD",
                    }
                },
            )
            assert saved.status_code == 200, saved.text

        assert (
            await service.submit_event_async(
                _run_event(plugin_event, actor_id=zh_user, actor_name="李四", instance_key="i-zh")
            )
        )["delivered"] == 1
        assert (
            await service.submit_event_async(
                _run_event(plugin_event, actor_id=en_user, actor_name="Tom", instance_key="i-en")
            )
        )["delivered"] == 1

        zh_item = (await _ainbox_of(service, zh_user))["items"][0]
        assert zh_item["title"].startswith("执行结束")
        assert "状态" in zh_item["body"] and "李四" in zh_item["body"]

        en_item = (await _ainbox_of(service, en_user))["items"][0]
        assert en_item["title"].startswith("Run finished")
        assert "Status" in en_item["body"] and "Tom" in en_item["body"]
        assert "执行结束" not in en_item["title"] and "状态" not in en_item["body"]


async def test_rule_rows_follow_each_recipient_language() -> None:
    """管理员规则的行同样按收件人的界面语言渲染：标题 / 正文 / 分组名都跟人走（WHTEST-2580 同口径）。

    平台语言保持中文；subject=none 的事件（不在个人设置里）经规则发给中文王五与英文 Tom，
    两人各按自己的语言收到同一事件，规则行（ruleId 非空）的分组名随 payload.groupLabel 本地化。
    """
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        zh_user = await _invite(admin, "zh-watcher@example.com", "王五")
        en_user = await _invite(admin, "en-watcher@example.com", "Tom")
        async with _new_client(app) as tom:
            await _login(tom, "en-watcher@example.com", PWD)
            saved = await tom.put(
                "/api/v1/me/ui-prefs/appearance",
                json={
                    "value": {
                        "theme": "light",
                        "language": "en",
                        "density": "comfortable",
                        "dateFormat": "YYYY-MM-DD",
                    }
                },
            )
            assert saved.status_code == 200, saved.text

        await _aadd_rule(
            admin,
            name="审批规则播报",
            events=["tool_approval_rules.changed"],
            channels=["inapp"],
            recipients={"mode": "users", "users": [zh_user, en_user]},
            dedupeMinutes=0,
        )
        result = await service.dispatch_async(
            OperationEvent(
                key="tool_approval_rules.changed",
                tenant_id=DEFAULT_TENANT,
                actor_id="u-admin",
                actor_name="段先生",
            )
        )
        assert result["delivered"] == 2

        zh_item = (await _ainbox_of(service, zh_user))["items"][0]
        assert zh_item["ruleId"] != ""
        assert zh_item["title"] == "变更工具审批规则"
        assert zh_item["body"] == "段先生 变更了工具审批规则"
        assert zh_item["payload"]["groupLabel"] == "AI 网关"

        en_item = (await _ainbox_of(service, en_user))["items"][0]
        assert en_item["ruleId"] != ""
        assert en_item["title"] == "Tool approval rules changed"
        assert en_item["body"] == "段先生 changed the tool approval rules"
        assert en_item["payload"]["groupLabel"] == "AI gateway"


async def test_channel_test_message_follows_the_requester_language() -> None:
    """通道「测试发送」的样例消息与结果文案跟发起人的界面语言走（WHTEST-2580 同口径）。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        en_user = await _invite(admin, "en-tester@example.com", "Tom")
        async with _new_client(app) as tom:
            await _login(tom, "en-tester@example.com", PWD)
            saved = await tom.put(
                "/api/v1/me/ui-prefs/appearance",
                json={
                    "value": {
                        "theme": "light",
                        "language": "en",
                        "density": "comfortable",
                        "dateFormat": "YYYY-MM-DD",
                    }
                },
            )
            assert saved.status_code == 200, saved.text
            tested = await tom.post("/api/v1/notifications/channels/test", json={"channelId": "inapp"})
            assert tested.status_code == 200, tested.text
            assert tested.json()["detail"] == "Written to the notification center"

        items = (await service.inbox_async(tenant_id=DEFAULT_TENANT, user_id=en_user))["items"]
        assert items[0]["title"] == "WHartTest notification channel test"
        assert items[0]["body"].startswith("This is a test message")

        # 对照：中文发起人收到的仍是中文（平台语言中文 + 无个人偏好）。
        chinese = await admin.post("/api/v1/notifications/channels/test", json={"channelId": "inapp"})
        assert chinese.status_code == 200, chinese.text
        own = (await _ainbox_of(service, "u-admin"))["items"][0]
        assert own["title"] == "WHartTest 通知通道测试"


# ----------------------------------------------------------------------
# 3. 项目成员事件
# ----------------------------------------------------------------------
async def test_member_removed_goes_to_the_removed_member() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    removed_id: str = ""
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        removed_id = await _invite(admin, "runner@example.com", "李四")
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        created = await admin.post("/api/v1/projects", json={"name": "电商后台"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]

    result = await service.observe_operation(
        _op(
            "DELETE",
            "/api/v1/projects/{project_id}/members/{member_name}",
            params={"project_id": pid, "member_name": "李四"},
            members_before={pid: {"李四": removed_id, "王五": watcher_id, "段先生": "u-admin"}},
            trace_id="tr-rm",
        )
    )
    assert result == {"matched": 1, "delivered": 1, "deduplicated": 0}
    items = (await _ainbox_of(service, removed_id))["items"]
    assert len(items) == 1
    # 当事人视角标题带项目名；操作人（管理员自己也是成员）不收。
    assert items[0]["title"] == "被移出项目：电商后台"
    assert (await _ainbox_of(service, "u-admin"))["total"] == 0
    assert (await _ainbox_of(service, watcher_id))["total"] == 0


async def test_member_added_resolves_the_subject_via_the_identity_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        added_id = await _invite(admin, "runner@example.com", "李四")
        created = await admin.post("/api/v1/projects", json={"name": "电商后台"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]

    seen: dict[str, Any] = {}

    def _lookup(**kwargs: Any) -> str:
        seen.update(kwargs)
        return str(kwargs.get("user_id") or "")

    monkeypatch.setattr(service._identity, "notification_member_user_id", _lookup, raising=False)
    result = await service.observe_operation(
        _op(
            "POST",
            "/api/v1/projects/{project_id}/members",
            params={"project_id": pid},
            body={"name": "李四", "userId": added_id},
            trace_id="tr-add",
        )
    )
    assert result == {"matched": 1, "delivered": 1, "deduplicated": 0}
    # 解析器回调带了请求体标识与路径里的项目 id。
    assert seen == {"user_id": added_id, "name": "李四", "project_id": pid}
    items = (await _ainbox_of(service, added_id))["items"]
    assert len(items) == 1
    assert items[0]["title"] == "被加入项目：电商后台"

    # 身份服务查不到（返回空）：当事人为空、零规则 → 早返回 matched=1、零投递。
    monkeypatch.setattr(service._identity, "notification_member_user_id", lambda **_kw: "", raising=False)
    result = await service.observe_operation(
        _op(
            "POST",
            "/api/v1/projects/{project_id}/members",
            params={"project_id": pid},
            body={"name": "李四", "userId": added_id},
            trace_id="tr-add-2",
        )
    )
    assert result == {"matched": 1, "delivered": 0, "deduplicated": 0}


async def test_owner_changed_goes_to_the_new_owner() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        owner_id = await _invite(admin, "runner@example.com", "李四")
        created = await admin.post("/api/v1/projects", json={"name": "电商后台"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]

    await service.observe_operation(
        _op(
            "PUT",
            "/api/v1/projects/{project_id}/members/{member_name}/owner",
            params={"project_id": pid, "member_name": "李四"},
            members_before={pid: {"李四": owner_id, "段先生": "u-admin"}},
            trace_id="tr-owner",
        )
    )
    items = (await _ainbox_of(service, owner_id))["items"]
    assert len(items) == 1
    assert items[0]["title"] == "成为项目负责人：电商后台"


async def test_project_lifecycle_events_go_to_the_members_before_the_request() -> None:
    """删除 / 归档 / 恢复：请求执行前名单里的人都收到；删除后项目名取请求前取到的那一个。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        uid_a = await _invite(admin, "runner@example.com", "李四")
        uid_b = await _invite(admin, "watcher@example.com", "王五")
        created = await admin.post("/api/v1/projects", json={"name": "电商后台"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]

    roster = {pid: {"李四": uid_a, "王五": uid_b, "段先生": "u-admin"}}
    result = await service.observe_operation(
        _op(
            "POST",
            "/api/v1/projects/{project_id}/archive",
            params={"project_id": pid},
            members_before=roster,
            trace_id="tr-arch",
        )
    )
    # 三名成员都是当事人，操作人（段先生）被去掉：李四、王五各一条。
    assert result == {"matched": 1, "delivered": 2, "deduplicated": 0}
    assert {row["title"] for row in (await _ainbox_of(service, uid_a))["items"]} == {"项目已归档：电商后台"}
    assert {row["title"] for row in (await _ainbox_of(service, uid_b))["items"]} == {"项目已归档：电商后台"}
    assert (await _ainbox_of(service, "u-admin"))["total"] == 0

    await service.observe_operation(
        _op(
            "POST",
            "/api/v1/projects/{project_id}/restore",
            params={"project_id": pid},
            members_before=roster,
            trace_id="tr-rest",
        )
    )
    assert {row["title"] for row in (await _ainbox_of(service, uid_a))["items"]} == {
        "项目已归档：电商后台",
        "项目已恢复：电商后台",
    }

    # 删除：项目已经不在身份服务里，resolve_name 解析不到，项目名回退请求前取到的 target_name。
    service._identity._projects.pop(pid, None)
    result = await service.observe_operation(
        _op(
            "DELETE",
            "/api/v1/projects/{project_id}",
            params={"project_id": pid},
            prior_names={pid: "电商后台"},
            members_before=roster,
            trace_id="tr-del",
        )
    )
    assert result == {"matched": 1, "delivered": 2, "deduplicated": 0}
    assert {row["title"] for row in (await _ainbox_of(service, uid_a))["items"]} == {
        "项目已归档：电商后台",
        "项目已恢复：电商后台",
        "项目已删除：电商后台",
    }
    assert (await _ainbox_of(service, uid_b))["total"] == 3


# ----------------------------------------------------------------------
# 4. 整份替换成员：主事件走规则，合成增删事件走默认流转
# ----------------------------------------------------------------------
async def test_members_replacement_emits_diff_events_and_the_main_event() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        uid_a = await _invite(admin, "runner@example.com", "李四")
        uid_b = await _invite(admin, "watcher@example.com", "王五")
        uid_c = await _invite(admin, "newbie@example.com", "赵六")
        created = await admin.post("/api/v1/projects", json={"name": "电商后台"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        # 管理员规则订阅主事件（project.members_updated，无当事人）：照常触发。
        await _aadd_rule(
            admin,
            name="成员变动播报",
            events=["project.members_updated"],
            channels=["inapp"],
            recipients={"mode": "all"},
            dedupeMinutes=0,
        )

    result = await service.observe_operation(
        _op(
            "PUT",
            "/api/v1/projects/{project_id}/members",
            params={"project_id": pid},
            body={"members": [{"name": "王五", "userId": uid_b}, {"name": "赵六", "userId": uid_c}]},
            members_before={pid: {"李四": uid_a, "王五": uid_b, "段先生": "u-admin"}},
            members_after={pid: {"王五": uid_b, "赵六": uid_c, "段先生": "u-admin"}},
            trace_id="tr-rep",
        )
    )
    # 主事件（规则 1 条）+ 移出李四 + 加入赵六 各 matched=1。
    assert result["matched"] == 3
    # 李四：默认流转的被移出项目 + 规则的成员变动播报（不同事件，不互斥）。
    li = (await _ainbox_of(service, uid_a))["items"]
    assert {row["title"] for row in li} == {"被移出项目：电商后台", "更新项目成员：电商后台"}
    assert any(row["payload"]["origin"] == "personal" for row in li)
    # 赵六：被加入项目（默认流转）+ 规则播报。
    zhao = (await _ainbox_of(service, uid_c))["items"]
    assert {row["title"] for row in zhao} == {"被加入项目：电商后台", "更新项目成员：电商后台"}
    # 王五前后都在名单里：不是当事人，只收规则播报。
    wang = (await _ainbox_of(service, uid_b))["items"]
    assert [row["title"] for row in wang] == ["更新项目成员：电商后台"]
    assert (await _ainbox_of(service, "u-admin"))["total"] == 1


async def test_members_replacement_without_rules_notifies_the_removed_member() -> None:
    """零规则下整份替换成员：主事件（members_updated）没有当事人、零投递，
    合成的增 / 删事件各自走默认流转——被移出的人照样收到。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        uid_a = await _invite(admin, "runner@example.com", "李四")
        uid_c = await _invite(admin, "newbie@example.com", "赵六")
        created = await admin.post("/api/v1/projects", json={"name": "电商后台"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]

    result = await service.observe_operation(
        _op(
            "PUT",
            "/api/v1/projects/{project_id}/members",
            params={"project_id": pid},
            body={"members": [{"name": "赵六", "userId": uid_c}]},
            members_before={pid: {"李四": uid_a, "段先生": "u-admin"}},
            members_after={pid: {"赵六": uid_c, "段先生": "u-admin"}},
            trace_id="tr-rep-zero",
        )
    )
    # 主事件没有规则也没有当事人（零）；移出李四、加入赵六各 matched=1、delivered=1。
    assert result == {"matched": 2, "delivered": 2, "deduplicated": 0}
    assert {row["title"] for row in (await _ainbox_of(service, uid_a))["items"]} == {"被移出项目：电商后台"}
    assert {row["title"] for row in (await _ainbox_of(service, uid_c))["items"]} == {"被加入项目：电商后台"}
    # 操作人（段先生）既不是增删当事人、主事件也无当事人：不收。
    assert (await _ainbox_of(service, "u-admin"))["total"] == 0


# ----------------------------------------------------------------------
# 5. 个人静音
# ----------------------------------------------------------------------
async def test_mute_overrides_the_default_flow(plugin_event: str) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        service._prefs[(DEFAULT_TENANT, actor_id)] = {
            "channels": ["inapp"],
            "events": {plugin_event: {"default": "off", "projects": {}}},
        }
        result = await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="m-1", project_id="p-1")
        )
        assert result["delivered"] == 0
        assert (await _ainbox_of(service, actor_id))["total"] == 0

        # 只静音 p-1：p-1 不收、p-2 照收。
        service._prefs[(DEFAULT_TENANT, actor_id)] = {
            "channels": ["inapp"],
            "events": {plugin_event: {"default": "own", "projects": {"p-1": "off"}}},
        }
        await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="m-2", project_id="p-1")
        )
        assert (await _ainbox_of(service, actor_id))["total"] == 0
        result = await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="m-3", project_id="p-2")
        )
        assert result["delivered"] == 1
        assert (await _ainbox_of(service, actor_id))["total"] == 1


async def test_platform_event_mute_ignores_project_overrides() -> None:
    """平台级事件求值不看项目：项目覆盖不写也拦不住 default=own 的当事人。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        target_id = await _invite(admin, "runner@example.com", "李四")
        # 用户改了自己的静音偏好里带了一条项目覆盖（服务层会拒绝平台事件带覆盖，这里直接注入内存态
        # 是为了证明求值路径本身不看项目）。
        service._prefs[(DEFAULT_TENANT, target_id)] = {
            "channels": ["inapp"],
            "events": {"user.updated": {"default": "own", "projects": {"p-x": "off"}}},
        }
        result = await service.observe_operation(
            _op("PUT", "/api/v1/users/{user_id}", params={"user_id": target_id}, body={"displayName": "李四"})
        )
        assert result["delivered"] == 1
        assert (await _ainbox_of(service, target_id))["total"] == 1


async def test_subject_none_events_ignore_personal_mute() -> None:
    """subject == "none" 的事件（不在个人设置里）不受个人开关影响：规则照发。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        await _aadd_rule(
            admin,
            name="角色变更播报",
            events=["role.updated"],
            channels=["inapp"],
            recipients={"mode": "users", "users": [watcher_id]},
            dedupeMinutes=0,
        )
        service._prefs[(DEFAULT_TENANT, watcher_id)] = {
            "channels": ["inapp"],
            "events": {"role.updated": {"default": "off", "projects": {}}},
        }
        result = await service.dispatch_async(
            OperationEvent(key="role.updated", tenant_id=DEFAULT_TENANT, actor_id="u-admin", target_id="r-1")
        )
        assert result["delivered"] == 1
        assert (await _ainbox_of(service, watcher_id))["total"] == 1


# ----------------------------------------------------------------------
# 6. 静音压过规则；Webhook 与邮件固定地址不受影响
# ----------------------------------------------------------------------
async def test_mute_blocks_rule_rows_for_the_person_but_not_hooks(
    plugin_event: str, fake_smtp: type[_FakeSmtp], hook_server: _HookServer
) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        email_channel = await _aadd_channel(admin, "email", "邮件通道", dict(_EMAIL_CONFIG))
        hook_channel = await _aadd_channel(admin, "webhook", "群机器人", {"url": hook_server.url})
        await _aadd_rule(
            admin,
            name="执行播报",
            events=[plugin_event],
            channels=["inapp", email_channel["id"], hook_channel["id"]],
            recipients={"mode": "all"},
            dedupeMinutes=0,
        )
        # 王五对这一类事件静音；李四没静音。
        service._prefs[(DEFAULT_TENANT, watcher_id)] = {
            "channels": ["inapp"],
            "events": {plugin_event: {"default": "off", "projects": {}}},
        }

        result = await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="s-1", project_id="p-1")
        )
        # 默认流转 1 次 + 规则 1 条。
        assert result["matched"] == 2
        # 规则 mode=all 会投给全部在册成员：静音只挡王五自己的站内信 / 邮件行，别人照常。
        assert await _drain(app) >= 3

        # 李四只收一条站内信（默认流转优先，covered 去重挡掉规则的站内信）。
        mine = (await _ainbox_of(service, actor_id))["items"]
        assert len(mine) == 1
        assert mine[0]["payload"]["origin"] == "personal" and mine[0]["ruleId"] == ""
        # 王五静音：站内信一条都没有。
        assert (await _ainbox_of(service, watcher_id))["total"] == 0
        # 邮件发给了李四与通道固定地址，没发给王五。
        recipients = {mail["to"] for mail in fake_smtp.sent}
        assert "runner@example.com" in recipients
        assert "oncall@example.com" in recipients
        assert "watcher@example.com" not in recipients
        # Webhook 照发（不受任何个人设置影响）。
        assert len(hook_server.requests) == 1


# ----------------------------------------------------------------------
# 7. 早返回：当事人为空
# ----------------------------------------------------------------------
async def test_empty_subjects_without_rules_short_circuits(monkeypatch: pytest.MonkeyPatch) -> None:
    """当事人为空且零规则：matched=1、零 IO（insert_deliveries 不被调用）。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    calls = {"insert": 0}
    real_insert = service.store.insert_deliveries

    def _counting(rows: list[dict[str, Any]]) -> Any:
        calls["insert"] += 1
        return real_insert(rows)

    monkeypatch.setattr(service.store, "insert_deliveries", _counting)
    # 遗留成员行没有 user_id：当事人解析为空。
    result = await service.observe_operation(
        _op(
            "DELETE",
            "/api/v1/projects/{project_id}/members/{member_name}",
            params={"project_id": "p-1", "member_name": "李四"},
            members_before={"p-1": {"李四": ""}},
            trace_id="tr-empty",
        )
    )
    assert result == {"matched": 1, "delivered": 0, "deduplicated": 0}
    assert calls["insert"] == 0


async def test_empty_subjects_with_rules_still_expand_the_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        await _aadd_rule(
            admin,
            name="移出播报",
            events=["project.member_removed"],
            channels=["inapp"],
            recipients={"mode": "all"},
            dedupeMinutes=0,
        )
    calls = {"insert": 0}
    real_insert = service.store.insert_deliveries

    def _counting(rows: list[dict[str, Any]]) -> Any:
        calls["insert"] += 1
        return real_insert(rows)

    monkeypatch.setattr(service.store, "insert_deliveries", _counting)
    result = await service.observe_operation(
        _op(
            "DELETE",
            "/api/v1/projects/{project_id}/members/{member_name}",
            params={"project_id": "p-1", "member_name": "李四"},
            members_before={"p-1": {"李四": ""}},
            trace_id="tr-empty-rule",
        )
    )
    # 当事人为空（无默认流转）但有规则：matched = 规则 1 条 + 默认流转 1 次，规则照常展开。
    assert result["matched"] == 2
    assert result["delivered"] >= 1
    assert calls["insert"] >= 1
    assert (await _ainbox_of(service, watcher_id))["total"] == 1


# ----------------------------------------------------------------------
# 8. cares_about 预判
# ----------------------------------------------------------------------
async def test_cares_about_routes_with_default_audience_events() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    # PUT /users/{user_id} 有带默认受众的事件（user.updated / user.role_changed）：零规则也为真。
    assert service.cares_about("PUT", "/api/v1/users/{user_id}") is True
    # 整份替换成员的两条路由：主事件（members_updated / updated）没有当事人，
    # 但零规则也要放行——成功后要按名单差集合成带当事人的增 / 删事件，中间件得预读名单。
    assert service.cares_about("PUT", "/api/v1/projects/{project_id}/members") is True
    assert service.cares_about("PUT", "/api/v1/projects/{project_id}") is True
    # POST /api/v1/roles 只有 subject=none 的事件（role.created）：没有规则时为假。
    assert service.cares_about("POST", "/api/v1/roles") is False
    # 有了订阅 role.created 的启用规则后为真。
    rule = service.create_rule(
        tenant_id=DEFAULT_TENANT,
        payload={
            "name": "角色创建播报",
            "events": ["role.created"],
            "channels": ["inapp"],
            "recipients": {"mode": "actor"},
            "dedupeMinutes": 0,
        },
        snapshot=service._snapshot(DEFAULT_TENANT),
    )
    assert rule["id"]
    assert service.cares_about("POST", "/api/v1/roles") is True


# ----------------------------------------------------------------------
# 9. 提醒方式：邮件
# ----------------------------------------------------------------------
async def test_personal_email_row_follows_the_selected_channels(plugin_event: str) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        await _aadd_channel(admin, "email", "邮件通道", dict(_EMAIL_CONFIG))
        service._prefs[(DEFAULT_TENANT, actor_id)] = {
            "channels": ["inapp", "email"],
            "events": {},
        }

        await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="e-1")
        )
        rows = (await _alog(admin))["items"]
        mine = [row for row in rows if row["payload"].get("instanceKey") == "e-1"]
        by_kind = {row["channelKind"]: row for row in mine}
        assert set(by_kind) == {"inapp", "email"}
        assert (by_kind["inapp"]["status"], by_kind["inapp"]["target"]) == ("sent", "李四")
        assert (by_kind["email"]["status"], by_kind["email"]["target"]) == (
            "pending",
            "runner@example.com",
        )
        assert by_kind["email"]["ruleId"] == ""

        # 成员没有邮箱时不出邮件行，站内信照发。
        service._identity._users[actor_id]["email"] = ""
        await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="e-2")
        )
        rows = (await _alog(admin))["items"]
        mine = [row for row in rows if row["payload"].get("instanceKey") == "e-2"]
        assert [row["channelKind"] for row in mine] == ["inapp"]


# ----------------------------------------------------------------------
# 10. 幂等窗口
# ----------------------------------------------------------------------
async def test_instance_key_deduplicates_within_the_window(plugin_event: str) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")

        event = _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="dup-1")
        assert (await service.submit_event_async(event))["delivered"] == 1
        again = await service.submit_event_async(event)
        assert again == {"matched": 0, "delivered": 0, "deduplicated": 1}
        assert (await _ainbox_of(service, actor_id))["total"] == 1

        replay = await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="dup-2")
        )
        assert replay["delivered"] == 1
        assert (await _ainbox_of(service, actor_id))["total"] == 2


# ----------------------------------------------------------------------
# 11. 与管理员规则叠加
# ----------------------------------------------------------------------
async def test_admin_rule_does_not_duplicate_the_personal_delivery(plugin_event: str) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        other_id = await _invite(admin, "other@example.com", "王五")
        await _aadd_rule(
            admin,
            name="全部执行通知",
            events=[plugin_event],
            channels=["inapp"],
            recipients={"mode": "all"},
            dedupeMinutes=0,
        )

        result = await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="r-1")
        )
        # matched = 默认流转 1 次 + 规则 1 条；规则 mode=all 会投给快照里的全部在用成员。
        assert result["matched"] == 2
        log_rows = [
            row for row in (await _alog(admin))["items"] if row["payload"].get("instanceKey") == "r-1"
        ]
        assert result["delivered"] == len(log_rows)
        assert sum(1 for row in log_rows if row["payload"]["origin"] == "personal") == 1

        # 发起人只有一条：默认流转优先，规则不重复发。
        mine = (await _ainbox_of(service, actor_id))["items"]
        assert len(mine) == 1
        assert mine[0]["payload"]["origin"] == "personal" and mine[0]["ruleId"] == ""
        # 其他成员各有一条来自规则的投递。
        theirs = (await _ainbox_of(service, other_id))["items"]
        assert len(theirs) == 1
        assert theirs[0]["ruleId"] and theirs[0]["payload"]["origin"] == "rule"
        admins = (await _ainbox_of(service, "u-admin"))["items"]
        assert len(admins) == 1
        assert admins[0]["ruleId"] and admins[0]["payload"]["origin"] == "rule"


async def test_overlapping_rules_do_not_duplicate_identical_notifications() -> None:
    """多条规则同时覆盖同一个人、同一种渠道且渲染内容一致时只留先展开的一条（WHTEST-1296）；
    自定义文案不同则各发各自的——那是有意的两条，不是重复。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        await _aadd_rule(
            admin,
            name="角色播报-1",
            events=["role.created"],
            channels=["inapp"],
            recipients={"mode": "users", "users": [watcher_id]},
            dedupeMinutes=0,
        )
        second = await _aadd_rule(
            admin,
            name="角色播报-2",
            events=["role.created"],
            channels=["inapp"],
            recipients={"mode": "users", "users": [watcher_id]},
            dedupeMinutes=0,
        )
        result = await service.emit_async(
            key="role.created",
            tenant_id=DEFAULT_TENANT,
            actor_id="u-admin",
            actor_name="段先生",
            target_name="回归组",
        )
        # 两条规则都命中，但内容完全一致：只产生一条投递，另一条按重复折叠。
        assert result == {"matched": 2, "delivered": 1, "deduplicated": 1}
        inbox = await _ainbox_of(service, watcher_id)
        assert inbox["total"] == 1
        assert inbox["unread"] == 1

        # 第二条规则配了自己的标题：两条通知不再相同，各自投递。
        updated = await admin.put(
            f"/api/v1/notifications/rules/{second['id']}",
            json={
                "name": second["name"],
                "events": second["events"],
                "channels": second["channels"],
                "recipients": second["recipients"],
                "level": second["level"],
                "title": "{{target}} · 角色变更",
                "body": "",
                "dedupeMinutes": 0,
            },
        )
        assert updated.status_code == 200, updated.text
        result = await service.emit_async(
            key="role.created",
            tenant_id=DEFAULT_TENANT,
            actor_id="u-admin",
            actor_name="段先生",
            target_name="回归组",
        )
        assert result["delivered"] == 2
        assert (await _ainbox_of(service, watcher_id))["total"] == 3


# ----------------------------------------------------------------------
# 12. 入口约束
# ----------------------------------------------------------------------
async def test_business_events_must_enter_through_submit_event_async() -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    zeros = {"matched": 0, "delivered": 0, "deduplicated": 0}
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        await _aadd_rule(
            admin,
            name="待审批转达",
            events=["tool_approval.requested"],
            channels=["inapp"],
            recipients={"mode": "actor"},
            dedupeMinutes=0,
        )
        emitted = await service.emit_async(
            key="tool_approval.requested",
            tenant_id=DEFAULT_TENANT,
            actor_id="u-admin",
            actor_name="段先生",
            target_name="sess-1",
            facts={"tool": "web_search"},
        )
        assert emitted == zeros
        dispatched = await service.dispatch_async(
            OperationEvent(
                key="tool_approval.requested",
                tenant_id=DEFAULT_TENANT,
                actor_id="u-admin",
                actor_name="段先生",
                target_name="sess-1",
                facts={"tool": "web_search"},
            )
        )
        assert dispatched == zeros
        assert (await _ainbox_of(service, "u-admin"))["total"] == 0

        delivered = await service.submit_event_async(
            OperationEvent(
                key="tool_approval.requested",
                tenant_id=DEFAULT_TENANT,
                actor_id="u-admin",
                actor_name="段先生",
                target_name="sess-1",
                link="/app/chat?session=sess-1",
                facts={"tool": "web_search"},
            )
        )
        assert delivered["delivered"] == 1
        items = (await _ainbox_of(service, "u-admin"))["items"]
        assert len(items) == 1
        item = items[0]
        assert item["title"].startswith("对话工具待审批")
        assert "工具：web_search" in item["body"]
        assert item["link"] == "/app/chat?session=sess-1"
        assert item["payload"]["origin"] == "personal"


# ----------------------------------------------------------------------
# 13. 对外访问地址（NOTIFICATIONS.md §13）
# ----------------------------------------------------------------------
def test_public_base_url_normalization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PUBLIC_BASE_URL_ENV, raising=False)
    assert public_base_url() == ""
    monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "")
    assert public_base_url() == ""
    monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "ftp://example.com")
    assert public_base_url() == ""
    monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "https://wharttest.example.com/")
    assert public_base_url() == "https://wharttest.example.com"
    monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "https://wharttest.example.com/app")
    assert public_base_url() == "https://wharttest.example.com/app"


async def test_email_link_follows_the_public_base_url(
    plugin_event: str, fake_smtp: type[_FakeSmtp], monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        await _aadd_channel(admin, "email", "邮件通道", dict(_EMAIL_CONFIG))
        service._prefs[(DEFAULT_TENANT, actor_id)] = {
            "channels": ["inapp", "email"],
            "events": {},
        }

        # 配置了对外访问地址：链接是能点开的绝对地址（结尾斜已被去掉）。
        monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "https://wharttest.example.com/")
        await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="l-1")
        )
        assert await _drain(app) == 1
        sent = message_from_bytes(fake_smtp.sent[0]["raw"], policy=policy.default)
        plain = sent.get_body(preferencelist=("plain",)).get_content()
        assert "https://wharttest.example.com/x" in plain
        html_body = sent.get_body(preferencelist=("html",)).get_content()
        assert 'href="https://wharttest.example.com/x"' in html_body

        # 没配置对外地址：邮件与改动前逐字相同，不追加任何链接行（WHTEST-929）。
        monkeypatch.delenv(PUBLIC_BASE_URL_ENV, raising=False)
        await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="l-2")
        )
        assert await _drain(app) == 1
        sent = message_from_bytes(fake_smtp.sent[1]["raw"], policy=policy.default)
        plain = sent.get_body(preferencelist=("plain",)).get_content()
        assert "状态：failed" in plain, "其余内容不变"
        assert "页面" not in plain and "打开页面" not in plain
        html_body = sent.get_body(preferencelist=("html",)).get_content()
        assert "状态：failed" in html_body
        assert "页面" not in html_body and "打开页面" not in html_body and "/x" not in html_body


def test_webhook_payload_link_url_follows_the_public_base_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = OutboundMessage(
        title="执行结束：回归冒烟",
        body="李四 · 状态：failed",
        event="com.x.p/run.finished",
        level="info",
        target="李四",
        link="/x",
    )
    config: dict[str, Any] = {"url": "https://hooks.example.com/hook"}

    monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "https://wharttest.example.com")
    body_text, _content_type = webhook_payload(config, message)
    payload = json.loads(body_text)
    assert (payload["link"], payload["linkUrl"]) == ("/x", "https://wharttest.example.com/x")

    monkeypatch.delenv(PUBLIC_BASE_URL_ENV, raising=False)
    body_text, _content_type = webhook_payload(config, message)
    payload = json.loads(body_text)
    assert payload["link"] == "/x"
    assert "linkUrl" not in payload, "没配对外地址时默认载荷与从前逐键相同"

    # 模板变量同样拿得到绝对地址。
    monkeypatch.setenv(PUBLIC_BASE_URL_ENV, "https://wharttest.example.com")
    body_text, _content_type = webhook_payload(
        {**config, "payloadTemplate": '{"page": "{{linkUrl}}"}'}, message
    )
    assert json.loads(body_text) == {"page": "https://wharttest.example.com/x"}


# ----------------------------------------------------------------------
# 14. 文案跟随平台语言；外发事实键用清单声明标签
# ----------------------------------------------------------------------
async def test_personal_copy_follows_the_platform_language(
    plugin_event: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """平台语言是英文时，默认流转的固定文案（标题 / 正文标签 / 项目前缀）全英文；项目名是数据，不翻译。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        assert (
            await admin.put("/api/v1/system/config", json={"language": "English"})
        ).status_code == 200
        await service.submit_event_async(
            _run_event(
                plugin_event,
                actor_id=actor_id,
                actor_name="Zhang San",
                instance_key="lang-1",
                project_id="ecommerce",
                target_name="Smoke run",
            )
        )
        item = (await _ainbox_of(service, actor_id))["items"][0]
        assert item["title"] == "Run finished: Smoke run"
        body = item["body"]
        assert body == "Zhang San · Project: 电商平台自动化测试 · Status: failed"
        assert "项目：" not in body and "状态" not in body


async def test_outbound_fact_labels_use_the_declared_plugin_labels(
    plugin_event: str, fake_smtp: type[_FakeSmtp], hook_server: _HookServer
) -> None:
    """插件事件经管理员规则发往邮件 / Webhook：事实键按清单声明的标签渲染，不回落成原始键名。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        email_channel = await _aadd_channel(admin, "email", "邮件通道", dict(_EMAIL_CONFIG))
        hook_channel = await _aadd_channel(admin, "webhook", "群机器人", {"url": hook_server.url})
        await _aadd_rule(
            admin,
            name="插件事件外发",
            events=[plugin_event],
            channels=[email_channel["id"], hook_channel["id"]],
            recipients={"mode": "users", "users": [actor_id]},
            dedupeMinutes=0,
        )
        await service.submit_event_async(
            _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="o-1")
        )
        # 个人站内信直接 sent；规则展开出两条邮件（成员 + 通道附加地址）与一条 Webhook，全 pending。
        assert await _drain(app) == 3

        mine = next(item for item in fake_smtp.sent if item["to"] == "runner@example.com")
        sent = message_from_bytes(mine["raw"], policy=policy.default)
        plain = sent.get_body(preferencelist=("plain",)).get_content()
        assert "状态：failed" in plain
        assert "status" not in plain

        hook_payload = json.loads(hook_server.requests[0]["body"])
        assert hook_payload["data"] == {"状态": "failed"}


# ----------------------------------------------------------------------
# 15. 规则模板与偏好的租户口径
# ----------------------------------------------------------------------
async def test_rule_template_receives_the_project_name(plugin_event: str) -> None:
    """管理员规则的自定义模板里 ``{{project}}`` 拿得到项目名（默认流转与规则共用同一次解析）。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        await _aadd_rule(
            admin,
            name="按项目播报",
            events=[plugin_event],
            channels=["inapp"],
            recipients={"mode": "users", "users": [watcher_id]},
            body="{{project}} 有新的执行结果",
            dedupeMinutes=0,
        )
        await service.submit_event_async(
            _run_event(
                plugin_event,
                actor_id=actor_id,
                actor_name="李四",
                instance_key="pj-1",
                project_id="ecommerce",
            )
        )
        items = (await _ainbox_of(service, watcher_id))["items"]
        assert len(items) == 1
        assert items[0]["ruleId"] != ""
        assert items[0]["body"] == "电商平台自动化测试 有新的执行结果"
        # 发起人自己的站内信正文里也带项目名（默认流转固定文案）。
        mine = (await _ainbox_of(service, actor_id))["items"]
        assert len(mine) == 1
        assert "项目：电商平台自动化测试" in mine[0]["body"]


async def test_instance_dedupe_key_includes_the_tenant(plugin_event: str) -> None:
    """同一个 (事件键, instance_key) 在两个租户各是独立的一件事：各自投递一次。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    # 最小方式造第二个租户的成员：通讯录快照按 tenantId 过滤，有这一条就够默认流转展开。
    service._identity._users["u-t2"] = {
        "id": "u-t2",
        "tenantId": "t-2",
        "email": "t2-runner@example.com",
        "displayName": "租户二成员",
        "role": "admin",
        "status": "active",
    }
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")

        first = _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="x-1")
        assert (await service.submit_event_async(first))["delivered"] == 1
        same_key_other_tenant = _run_event(
            plugin_event,
            actor_id="u-t2",
            actor_name="租户二成员",
            instance_key="x-1",
            tenant_id="t-2",
        )
        assert (await service.submit_event_async(same_key_other_tenant))["delivered"] == 1
        # 同租户再交同一实例才折叠。
        again = await service.submit_event_async(same_key_other_tenant)
        assert again == {"matched": 0, "delivered": 0, "deduplicated": 1}
        assert (await _ainbox_of(service, actor_id))["total"] == 1
        other_tenant_inbox = await service.inbox_async(tenant_id="t-2", user_id="u-t2")
        assert other_tenant_inbox["total"] == 1


async def test_personal_mute_is_isolated_per_tenant(plugin_event: str) -> None:
    """_prefs 按 (租户, 用户) 隔离：另一租户的静音不作用于本租户的事件。"""
    app = create_app(require_auth=True)
    service = _notifications(app)
    service._identity._users["u-t2"] = {
        "id": "u-t2",
        "tenantId": "t-2",
        "email": "t2-runner@example.com",
        "displayName": "租户二成员",
        "role": "admin",
        "status": "active",
    }
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")

        # u-t2 在 t-2 静音：只作用于 t-2 里他的事件。
        service._prefs[("t-2", "u-t2")] = {
            "channels": ["inapp"],
            "events": {plugin_event: {"default": "off", "projects": {}}},
        }
        t2_event = _run_event(
            plugin_event, actor_id="u-t2", actor_name="租户二成员", instance_key="pt-1", tenant_id="t-2"
        )
        assert (await service.submit_event_async(t2_event))["delivered"] == 0
        # t-1 的李四没有静音：照收（u-t2 的 t-2 静音不跨租户）。
        first = _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="pt-2")
        assert (await service.submit_event_async(first))["delivered"] == 1
        # 换成李四本租户的同款静音：立即生效。
        service._prefs[(DEFAULT_TENANT, actor_id)] = {
            "channels": ["inapp"],
            "events": {plugin_event: {"default": "off", "projects": {}}},
        }
        muted = _run_event(plugin_event, actor_id=actor_id, actor_name="李四", instance_key="pt-3")
        assert (await service.submit_event_async(muted))["delivered"] == 0
        assert (await _ainbox_of(service, actor_id))["total"] == 1


# ----------------------------------------------------------------------
# 16. 身份服务未注入时当事人照样解析
# ----------------------------------------------------------------------
async def test_without_identity_service_the_subjects_still_resolve(
    plugin_event: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """当事人按事件声明解析、不依赖身份服务的访问权判定：身份服务未注入时 actor 事件当事人就是发起人。

    通讯录快照为空时端到端发不出，用一份手搓快照直接进分发层验证：当事人照收，别的成员不收。
    """
    app = create_app(require_auth=True)
    service = _notifications(app)
    async with _new_client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
        actor_id = await _invite(admin, "runner@example.com", "李四")
        watcher_id = await _invite(admin, "watcher@example.com", "王五")
        monkeypatch.setattr(service, "_identity", None)
        event = _run_event(
            plugin_event, actor_id=actor_id, actor_name="李四", instance_key="ni-1", project_id="p-1"
        )
        assert service._default_subjects(event) == frozenset({actor_id})
        snapshot = {
            "users": [
                {
                    "id": actor_id,
                    "displayName": "李四",
                    "email": "runner@example.com",
                    "status": "active",
                },
                {
                    "id": watcher_id,
                    "displayName": "王五",
                    "email": "watcher@example.com",
                    "status": "active",
                },
            ],
            "orgs": {},
            "roles": {},
        }
        result = service.dispatch(
            event, snapshot, "zh", personal_allowed=service._default_subjects(event), project_name=""
        )
        assert result["delivered"] == 1
        assert (await _ainbox_of(service, actor_id))["total"] == 1
        assert (await _ainbox_of(service, watcher_id))["total"] == 0


async def test_delivery_log_filters_by_the_full_long_event_key() -> None:
    """事件键总长超过旧 80 字符上限的插件事件：按完整键筛选要能筛到（WHTEST-925）。"""
    long_plugin_id = "com.example.guardian.whtest925.very.long.plugin.identifier.for.filter"
    long_key = plugin_event_key(long_plugin_id, "run.finished")
    assert len(long_key) > 80
    register_plugin_events(
        long_plugin_id,
        "超长键插件",
        specs_from_manifest(
            [
                PluginNotificationEventSpec(
                    key="run.finished", title="长键执行", titleEn="Long-key run", facts=[]
                )
            ]
        ),
    )
    try:
        app = create_app(require_auth=True)
        service = _notifications(app)
        async with _new_client(app) as admin:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            actor_id = await _invite(admin, "runner@example.com", "李四")
            await service.submit_event_async(
                _run_event(
                    long_key,
                    actor_id=actor_id,
                    actor_name="李四",
                    instance_key="lf-1",
                    plugin_id=long_plugin_id,
                )
            )
            assert (await _ainbox_of(service, actor_id))["total"] == 1
            hit = await admin.get("/api/v1/notifications/deliveries", params={"event": long_key})
            assert hit.status_code == 200, hit.text
            page = hit.json()
            assert page["total"] == 1
            assert page["items"][0]["event"] == long_key
    finally:
        unregister_plugin_events(long_plugin_id)
