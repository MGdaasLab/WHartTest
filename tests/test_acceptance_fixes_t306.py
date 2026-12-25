from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from wharttest_contracts import ServiceError
from wharttest_contracts.auth import SystemConfigModel
from wharttest_server.app import WEB_DIST_DIR, create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services import ai_gateway as ai_gateway_module
from wharttest_services import mcp_client as mcp_client_module
from wharttest_services.ai_gateway import CoreAiGatewayService
from wharttest_services.identity import CoreIdentityService

WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]")


def test_model_connection_without_api_key_fails_without_fake_latency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未配置 API Key 的云端模型：返回可读失败结果，且不得发出请求 / 伪造 118ms。"""
    svc = CoreAiGatewayService()

    def _forbidden(*args: object, **kwargs: object) -> tuple[int, str]:
        raise AssertionError("未配置 API Key 时不应发起任何 HTTP 请求")

    monkeypatch.setattr(ai_gateway_module, "_http_request", _forbidden)

    result = svc.test_model_connection(
        {
            "name": "Keyless-Cloud",
            "modelId": "gpt-4o-mini",
            "baseUrl": "https://api.example.com/v1",
            "apiKey": "",
        }
    )

    assert result["ok"] is False
    assert result["realConnection"] is False
    assert result["needsApiKey"] is True
    assert "API Key" in result["message"]
    assert result.get("latencyMs") is None
    assert result.get("latencyMs") != 118


def test_local_keyless_endpoint_still_attempts_real_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本地推理端点（Ollama / localhost）无需密钥，仍走真实请求路径。"""
    svc = CoreAiGatewayService()
    calls: list[str] = []

    def _fake_request(method: str, url: str, **kwargs: object) -> tuple[int, str]:
        calls.append(url)
        return 200, '{"choices":[{"message":{"content":"hi"}}]}'

    monkeypatch.setattr(ai_gateway_module, "_http_request", _fake_request)

    result = svc.test_model_connection(
        {
            "name": "Local-Ollama",
            "modelId": "llama3",
            "baseUrl": "http://127.0.0.1:11434/v1",
            "apiKey": "",
        }
    )

    assert calls, "本地端点应真实发起请求"
    assert result["ok"] is True
    assert result["latencyMs"] >= 1


def test_role_member_counts_match_user_directory() -> None:
    """角色页成员数必须与用户页口径一致（不再使用种子里的写死数字）。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        users = client.get("/api/v1/users", params={"page": 1, "pageSize": 200}).json()
        roles = client.get("/api/v1/roles").json()

    total_users = users["summary"]["totalMembers"]
    assert roles["totalMembers"] == total_users
    assert sum(role["memberCount"] for role in roles["items"]) == total_users

    user_items = users["items"]
    for role in roles["items"]:
        expected = sum(1 for user in user_items if user["role"] == role["id"])
        assert role["memberCount"] == expected, role["id"]
    # 旧实现把内置角色成员数写死成 2/3/15/2/2（合计 24），与 7 位真实用户不一致。
    assert roles["totalMembers"] != 24


def test_role_member_counts_follow_invited_user() -> None:
    """邀请用户后角色成员数同步变化，与用户页保持一致。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    email = "t306.role.sync@example.com"

    with AsgiTestClient(app) as client:
        before_users = client.get("/api/v1/users", params={"pageSize": 200}).json()["summary"]["totalMembers"]
        invited = client.post(
            "/api/v1/users/invite",
            json={"email": email, "displayName": "角色同步", "role": "tester", "orgName": "支付组"},
        )
        assert invited.status_code == 200
        after_users = client.get("/api/v1/users", params={"pageSize": 200}).json()["summary"]["totalMembers"]
        after_roles_payload = client.get("/api/v1/roles").json()
        tester = next(role for role in after_roles_payload["items"] if role["id"] == "tester")
        tester_users = sum(
            1
            for user in client.get("/api/v1/users", params={"pageSize": 200}).json()["items"]
            if user["role"] == "tester"
        )

    assert after_users == before_users + 1
    assert after_roles_payload["totalMembers"] == after_users
    assert tester["memberCount"] == tester_users


def test_system_config_data_directory_is_runtime_derived() -> None:
    """存储目录默认值按当前环境推导，Linux 下不得是 Windows 盘符路径。"""
    default_dir = SystemConfigModel().data_directory
    assert default_dir
    assert not WINDOWS_PATH.match(default_dir)
    assert Path(default_dir).is_absolute()


def test_system_config_data_directory_prefers_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    assert SystemConfigModel().data_directory == str((tmp_path / "storage").resolve())


def test_persisted_windows_data_directory_is_migrated() -> None:
    """旧快照里冻结的 Windows 数据目录在读取时按当前环境归一化。"""
    svc = CoreIdentityService()
    svc._system_config = svc._system_config.model_copy(
        update={"data_directory": r"D:\WhartTest\workspace"}
    )

    migrated = svc.get_system_config().data_directory
    assert migrated != r"D:\WhartTest\workspace"
    assert not WINDOWS_PATH.match(migrated)
    assert Path(migrated).is_absolute()


def test_mcp_average_latency_absent_without_real_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有真实探测样本时不得返回写死的平均响应时间（旧值 142ms）。"""
    svc = CoreAiGatewayService()
    summary = svc.list_external_mcp()["summary"]
    assert summary["avgLatencyMs"] is None
    assert summary["latencySampleCount"] == 0


def test_mcp_average_latency_uses_measured_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实探测过的 MCP 延迟才进入平均值。"""
    svc = CoreAiGatewayService()
    svc.add_external_mcp(
        {
            "id": "gitlab",
            "name": "gitlab",
            "transport": "HTTP",
            "command": "https://mcp.example.com/gitlab/mcp",
        }, user_id="u-admin", can_manage=True,
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26"}})
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}})
        return httpx.Response(404)

    orig_client = httpx.Client

    # 自带传输的注入替身：签名不声明 transport，按既有契约视为自带传输、只构造一次（WHTEST-1206）。
    def _mock_client(*, timeout: object = None, follow_redirects: bool = True) -> httpx.Client:
        return orig_client(
            transport=httpx.MockTransport(_handler),
            timeout=timeout,
            follow_redirects=follow_redirects,
        )

    monkeypatch.setattr(mcp_client_module.httpx, "Client", _mock_client)
    tested = svc.test_external_mcp("gitlab", user_id="u-admin", can_manage=True)

    assert tested["ok"] is True
    assert tested["measured"] is True
    assert isinstance(tested["latencyMs"], int)
    summary = svc.list_external_mcp()["summary"]
    assert summary["latencySampleCount"] == 1
    assert summary["avgLatencyMs"] == tested["latencyMs"]
    assert summary["avgLatencyMs"] != 142


def test_mcp_stdio_is_rejected_without_fake_status() -> None:
    svc = CoreAiGatewayService()
    with pytest.raises(ServiceError) as exc_info:
        svc.add_external_mcp(
            {
                "id": "filesystem",
                "name": "filesystem",
                "transport": "stdio",
                "command": "npx @modelcontextprotocol/server-filesystem ~/workspace",
            }, user_id="u-admin", can_manage=True,
        )
    assert exc_info.value.code == "unsupported_mcp_transport"
    assert exc_info.value.http_status == 400


@pytest.mark.skipif(not WEB_DIST_DIR.exists(), reason="apps/web/dist 未构建时无 SPA 路由")
def test_legacy_langgraph_chat_deeplink_redirects_to_chat() -> None:
    """/app/langgraph-chat 旧深链重定向到现行对话页 /app/chat（页面 id 不变）。"""
    rt = PlatformRuntime()
    app = create_app(rt)

    with AsgiTestClient(app) as client:
        resp = client.get("/app/langgraph-chat")

    assert resp.status_code in (307, 302, 308)
    assert resp.headers.get("location") == "/app/chat"
