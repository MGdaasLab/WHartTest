"""WHTEST-1306：平台层新建对话不绑定「最近进入的项目」标签。

现象：用户在服务端的「当前项目」指针（快捷对话与新会话按它归属的指针）在进入项目层后一直指向
最近项目；平台层新建对话未带项目参数时，create_chat_session 回落到 effective_project_id()，
把新会话悄悄绑上那个项目——列表里出现「最近进入的项目」标签。

修复口径：
- 显式带项目（projectId / currentProjectId）：照旧校验并绑定（项目层与旧客户端不变）。
- layer=platform 且未带项目：不回落指针，会话保持无项目归属。
- 未声明 layer 的旧客户端：维持旧行为（回落指针），不做破坏性变更。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"


def _boot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    return wharttest_server.create_app(database_url=":memory:", require_auth=True)


def _new_session(client: TestClient, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "口径探测",
        "autoTitle": False,
        "layer": "platform",
        "currentProjectId": "",
    }
    body.update(overrides)
    resp = client.post("/api/v1/chat/sessions", json=body)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_platform_layer_session_keeps_no_project_tag_whtest1306(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _boot(tmp_path, monkeypatch)
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PWD}
        )
        assert login.status_code == 200, login.text

        created = client.post("/api/v1/projects", json={"name": "最近项目", "key": "whtest1306"})
        assert created.status_code == 200, created.text
        pid = created.json()["id"]
        # 模拟「最近进入的项目」：把服务端当前项目指针指到它（currentProjectSync 的服务端落点）。
        selected = client.post(f"/api/v1/projects/{pid}/select")
        assert selected.status_code == 200, selected.text
        pointer = client.get("/api/v1/projects/me/current").json()
        assert pointer["projectId"] == pid

        # 平台层新建对话：指针还指着最近项目，但平台层会话不绑定任何项目。
        sess = _new_session(client, layer="platform")
        assert "projectId" not in sess, sess.get("projectId")
        assert sess["layer"] == "platform"

        # 显式带项目（项目层口径）：照旧绑定，修复不收窄既有能力。
        bound = _new_session(client, layer="project", projectId=pid, currentProjectId=pid)
        assert bound["projectId"] == pid and bound["layer"] == "project"

        # 项目层且未带项目参数：回落指针（快捷对话与新会话按服务端当前项目归属的既有口径不变）。
        fallback = _new_session(client, layer="project")
        assert fallback["projectId"] == pid and fallback["layer"] == "project"

