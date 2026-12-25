"""宿主桥方法 `host.openChat`（插件转交对话执行，t-915）的服务端钉住。

覆盖：桥接令牌 + apiAllowlist fail-closed（未声明 403）、prompt 清洗限长、
操作日志留痕（只记元信息不落 prompt 正文）、project 归属透传。插件实体用最小 fake entry
（真实 PluginManifest）+ 真实签发的桥接令牌构造；oplog 经 monkeypatch 捕获断言。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import PluginManifest
from wharttest_server import create_app


def _fake_entry(plugin_id: str, allowlist: list[str]) -> SimpleNamespace:
    manifest = PluginManifest(
        **{
            "manifestVersion": 1,
            "id": plugin_id,
            "name": "Chat Handoff Fixture",
            "version": "0.1.0",
            "kind": "module",
            "tier": "T1",
            "distribution": "source",
            "source": {
                "repo": "https://example.com/fixtures.git",
                "ref": "v0.1.0",
                "lockfile": "uv.lock",
                "build": "source",
                "license": "Apache-2.0",
                "checksum": "sha256:" + "0" * 64,
            },
            "data": {"class": "none"},
            "client": {
                "runtime": "iframe",
                "entry": "ui/index.html",
                "apiAllowlist": allowlist,
            },
        }
    )
    return SimpleNamespace(id=plugin_id, state="active", manifest=manifest)





def _route_entries(recorded: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只挑本路由自己留的痕（detail.pluginId 是路由专属键；应用中间件的留痕没有它）。"""
    return [e for e in recorded if isinstance(e.get("detail"), dict) and "pluginId" in e["detail"]]

@pytest.fixture
def handoff_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """内存应用 + lifespan 启动后注入 fake 插件实体与 oplog 捕获；返回操作句柄容器。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app()
    with TestClient(app) as client:
        rt = app.state.runtime
        rt.resolve_plugin_id = lambda plugin_id: str(plugin_id)  # type: ignore[method-assign]
        recorded: list[dict[str, Any]] = []

        async def capture_record(**kwargs: Any) -> dict[str, Any]:
            recorded.append(kwargs)
            return {"id": "oplog-stub"}

        monkeypatch.setattr(rt.core.oplogs, "record_async", capture_record)
        container = SimpleNamespace(rt=rt, recorded=recorded, client=client)

        def add_entry(plugin_id: str, allowlist: list[str], project_id: str | None = None) -> str:
            rt.host.entries = [*(rt.host.entries or []), _fake_entry(plugin_id, allowlist)]
            return rt.issue_t2_bridge_token(plugin_id, "0.1.0", project_id=project_id)

        container.add_entry = add_entry
        yield container
        rt.host.entries = []


def test_chat_handoff_requires_manifest_allowlist_declaration(handoff_env: Any) -> None:
    """未在 client.apiAllowlist 声明 host.openChat 的插件一律 403（fail-closed）。"""
    token = handoff_env.add_entry("custom.no-handoff", ["host.context"])
    resp = handoff_env.client.post(
        "/api/v1/plugins/custom.no-handoff/bridge/chat-handoff",
        json={"prompt": "帮我拆解"},
        headers={"X-Wharttest-T2-Bridge": token},
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "plugin_bridge_method_denied"
    assert _route_entries(handoff_env.recorded) == []


def test_chat_handoff_requires_bridge_token(handoff_env: Any) -> None:
    handoff_env.add_entry("custom.chat-tool", ["host.openChat", "host.context"])
    resp = handoff_env.client.post(
        "/api/v1/plugins/custom.chat-tool/bridge/chat-handoff",
        json={"prompt": "帮我拆解"},
    )
    assert resp.status_code == 403
    assert resp.json()["code"] == "missing_t2_bridge_token"
    assert _route_entries(handoff_env.recorded) == []


def test_chat_handoff_sanitizes_and_records_oplog_without_prompt_body(handoff_env: Any) -> None:
    token = handoff_env.add_entry("custom.chat-tool", ["host.openChat", "host.context"])
    prompt = "  帮我拆解《AI 生成需求》：\u0007模块 mod-1、mod-2\n全部成功后入库。 "
    resp = handoff_env.client.post(
        "/api/v1/plugins/custom.chat-tool/bridge/chat-handoff",
        json={"prompt": prompt, "autoSend": False},
        headers={"X-Wharttest-T2-Bridge": token},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["pluginId"] == "custom.chat-tool"
    assert body["autoSend"] is False
    expected = "帮我拆解《AI 生成需求》：模块 mod-1、mod-2\n全部成功后入库。"
    assert body["promptChars"] == len(expected)
    entries = _route_entries(handoff_env.recorded)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["actor"] == "u-admin"
    assert entry["module"] == "plugins"
    assert "chat-handoff" in entry["action"]
    detail = entry["detail"]
    assert detail["pluginId"] == "custom.chat-tool"
    assert detail["autoSend"] is False
    assert detail["promptChars"] == len(expected)
    # prompt 正文绝不进操作日志
    assert "帮我拆解" not in json.dumps(entry, ensure_ascii=False, default=str)


def test_chat_handoff_normalizes_scoped_title_and_tools_for_the_log(handoff_env: Any) -> None:
    """task scope (title + tool allow-list) is normalized and only counted in the audit log."""
    token = handoff_env.add_entry("custom.chat-tool", ["host.openChat", "host.context"])
    resp = handoff_env.client.post(
        "/api/v1/plugins/custom.chat-tool/bridge/chat-handoff",
        json={
            "prompt": "请调用 wharttest__requirement_generate 拆解需求",
            "title": "  AI 拆分需求\u0007 ",
            "tools": [
                " wharttest__requirement_generate ",
                "bad tool",
                "wharttest__requirement_generate",
                3,
            ],
        },
        headers={"X-Wharttest-T2-Bridge": token},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["toolsCount"] == 1
    entries = _route_entries(handoff_env.recorded)
    assert len(entries) == 1
    detail = entries[0]["detail"]
    assert detail["toolsCount"] == 1
    assert detail["titleChars"] == len("AI 拆分需求")
    dumped = json.dumps(entries[0], ensure_ascii=False, default=str)
    assert "AI 拆分需求" not in dumped
    assert "wharttest__requirement_generate" not in dumped


def test_chat_handoff_empty_prompt_rejected(handoff_env: Any) -> None:
    token = handoff_env.add_entry("custom.chat-tool", ["host.openChat", "host.context"])
    resp = handoff_env.client.post(
        "/api/v1/plugins/custom.chat-tool/bridge/chat-handoff",
        json={"prompt": "   \u0007\u001f "},
        headers={"X-Wharttest-T2-Bridge": token},
    )
    assert resp.status_code == 400
    assert resp.json()["code"] == "invalid_chat_handoff"
    assert _route_entries(handoff_env.recorded) == []


def test_chat_handoff_records_project_attribution(handoff_env: Any) -> None:
    """project 归属：桥接令牌签发时的 projectId 随响应与 oplog detail 透传。"""
    created = handoff_env.client.post("/api/v1/projects", json={"name": "T915 项目"})
    assert created.status_code in (200, 201), created.text
    project_id = created.json()["id"]
    token = handoff_env.add_entry("custom.chat-tool", ["host.openChat", "host.context"], project_id=project_id)
    resp = handoff_env.client.post(
        "/api/v1/plugins/custom.chat-tool/bridge/chat-handoff",
        json={"prompt": "按文档范围拆解"},
        headers={"X-Wharttest-T2-Bridge": token},
    )
    assert resp.status_code == 200
    assert resp.json()["projectId"] == project_id
    entries = _route_entries(handoff_env.recorded)
    assert entries and entries[0]["detail"]["projectId"] == project_id

