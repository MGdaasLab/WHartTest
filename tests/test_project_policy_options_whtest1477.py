"""WHTEST-1477 / 1321：项目策略选项目录的口径回归。

- 已停用的插件不再出现在 /api/v1/projects/options 的 plugins 里（前端配置界面只面向可启用插件）；
- 模型条目携带服务商身份（providerId / providerName），项目编辑页的指定模型树与默认对话模型
  两级选择按服务商分组，与模型配置页同一口径（WHTEST-1321/1322 的数据基础）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime


def test_options_exclude_disabled_plugins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)
    monkeypatch.setattr(
        rt,
        "list_market_plugins",
        lambda **kwargs: {
            "items": [
                {
                    "pluginId": "com.acme.on",
                    "name": "Enabled Plugin",
                    "version": "1.0.0",
                    "kind": "functional",
                    "enabled": True,
                    "desc": "installed & enabled",
                },
                {
                    "pluginId": "com.acme.off",
                    "name": "Disabled Plugin",
                    "version": "0.9.0",
                    "kind": "functional",
                    "enabled": False,
                    "desc": "installed but disabled",
                },
            ],
        },
    )
    monkeypatch.setattr(
        rt,
        "resolve_plugin_placement",
        lambda pid, **kwargs: {"scope": "platform"},
    )

    with TestClient(app) as client:
        resp = client.get("/api/v1/projects/options")
        assert resp.status_code == 200, resp.text
        plugins = {item["id"]: item for item in resp.json()["plugins"]}
        assert "com.acme.on" in plugins
        # WHTEST-1477: 已停用的插件不在项目管理里展示。
        assert "com.acme.off" not in plugins


def test_options_models_carry_provider_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    app = create_app(rt)
    save = rt.core.ai_gateway.save_model(
        {
            "name": "Gateway Chat",
            "provider": "custom",
            "modelId": "gateway-chat",
            "baseUrl": "https://gateway.example.com/v1",
            "apiKey": "sk-options-secret-0001",
            "enabled": True,
        }
    )
    provider_id = str(save.get("providerId") or "")
    assert provider_id, save
    model_record_id = str(save.get("id") or "")

    with TestClient(app) as client:
        resp = client.get("/api/v1/projects/options")
        assert resp.status_code == 200, resp.text
        models = {item["id"]: item for item in resp.json()["models"]}
        assert model_record_id in models
        row = models[model_record_id]
        # WHTEST-1321/1322: 服务商身份随条目下发，前端按它分组。
        assert row["providerId"] == provider_id
        assert str(row["providerName"] or "").strip() != ""
        assert row["enabled"] is True
        assert row["modelType"] == "chat"
