"""WHTEST-1235：对话选模型器的项目范围口径要把「策略挡掉了哪些模型」随列表下发。

根因：GET /api/v1/ai/models?project_scope=true 按项目策略的大模型白名单（mode = custom）过滤后只回
放行的模型，其余被静默丢掉，选模型浮层里看不出少了几项、为什么少（现场：模型池 6 个服务商 8 个模型，
浮层只剩 2 个）。可用与否仍由服务端判定：放行的照常进 items；被挡在外的已启用对话模型另出一份摘要
projectPolicy.restrictedModels（只含标识与归属服务商，不含连接信息），前端据此说明并给策略配置入口。
"""

from __future__ import annotations

from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime


def _chat_model(model_id: str, name: str, upstream: str, base_url: str, **extra: object) -> dict:
    body: dict = {
        "id": model_id,
        "name": name,
        "provider": "custom",
        "vendor": "openai-completions",
        "modelId": upstream,
        "modelType": "chat",
        "baseUrl": base_url,
        "apiKey": "sk-test-abcdef123456",
        "enabled": True,
    }
    body.update(extra)
    return body


# 现场数据：两个都叫 GLM 的服务商（不同地址）+ DeepSeek + Qwen + zw（4 个模型），其中 qwen4 已停用。
MODELS: list[dict] = [
    _chat_model("m-deepseek", "llm-a17a4e", "deepseek-chat", "https://api.deepseek.com/v1"),
    _chat_model("m-glm-flash", "glm-5.3-flash", "glm-5.3-flash", "https://aigw-a.example/v1"),
    _chat_model("m-glm-2", "glm-5.2", "glm-5.2", "https://aigw-b.example/v1"),
    _chat_model("m-zw-53", "glm-5.3", "glm-5.3", "https://aigw-c.example/v1"),
    _chat_model("m-zw-flashx", "glm-5.3-flashx", "glm-5.3-flashx", "https://aigw-c.example/v1"),
    _chat_model("m-zw-legal", "glm-5.3-flashx-legal", "glm-5.3-flashx-legal", "https://aigw-c.example/v1"),
    _chat_model("m-zw-54", "glm-5.4", "glm-5.4", "https://aigw-c.example/v1"),
    _chat_model("m-qwen", "qwen4-35b1", "qwen4-35b1", "https://qwen.example/v1", enabled=False),
]


def _seed_models(client: AsgiTestClient) -> None:
    for body in MODELS:
        created = client.post("/api/v1/ai/models", json=body)
        assert created.status_code == 200, created.text


def test_project_scoped_list_reports_models_blocked_by_policy() -> None:
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        _seed_models(client)
        project = client.post(
            "/api/v1/projects",
            json={
                "name": "Picker Scoped",
                "key": "picker-scoped",
                "policy": {
                    "models": {
                        "mode": "custom",
                        "allowedModelIds": ["m-glm-flash", "m-zw-53"],
                        "defaultModelId": "m-glm-flash",
                    }
                },
            },
        )
        assert project.status_code == 200, project.text

        scoped = client.get(
            "/api/v1/ai/models", params={"project_scope": "true", "project_id": "picker-scoped"}
        )
        assert scoped.status_code == 200, scoped.text
        data = scoped.json()
        # 放行的照常进 items；已停用的 qwen4 不在任何清单里（它不是策略挡的）。
        assert [m["id"] for m in data["items"]] == ["m-glm-flash", "m-zw-53"]
        policy = data["projectPolicy"]
        assert policy["mode"] == "custom"
        assert [m["id"] for m in policy["restrictedModels"]] == [
            "m-deepseek",
            "m-glm-2",
            "m-zw-flashx",
            "m-zw-legal",
            "m-zw-54",
        ]
        # 摘要只给说明要用的标识与归属服务商，不带连接信息（地址 / 密钥掩码 / 请求头）。
        glm_two = next(m for m in policy["restrictedModels"] if m["id"] == "m-glm-2")
        assert glm_two["name"] == "glm-5.2"
        assert set(glm_two) == {"id", "name", "modelId", "providerId", "providerName"}
        for item in policy["restrictedModels"]:
            assert set(item) == {"id", "name", "modelId", "providerId", "providerName"}

        # 继承全部（mode = all）：没有限制，摘要为空。
        relaxed = client.put(
            "/api/v1/projects/picker-scoped/policy",
            json={
                "mcp": {"mode": "all"},
                "skills": {"mode": "all"},
                "plugins": {"mode": "all", "pluginRules": {}},
                "models": {"mode": "all", "allowedModelIds": []},
            },
        )
        assert relaxed.status_code == 200, relaxed.text
        relaxed_data = client.get(
            "/api/v1/ai/models", params={"project_scope": "true", "project_id": "picker-scoped"}
        ).json()
        assert len(relaxed_data["items"]) == 7, "7 个已启用的对话模型全部在列"
        assert relaxed_data["projectPolicy"] == {"mode": "all", "restrictedModels": []}

        # 管理态完整模型池不带策略摘要（它不受项目策略过滤）。
        admin_pool = client.get("/api/v1/ai/models").json()
        assert "projectPolicy" not in admin_pool
        assert admin_pool["total"] == 8
