"""WHTEST-1478：创建项目时携带插件 / 大模型策略的保存链路回归。

项目管理抽屉在「新建项目」时把勾选好的插件 / 模型策略随创建请求一并提交
（POST /api/v1/projects 带 policy 字段）；本用例锁住「创建即落库 + 再编辑整份保存」
两条链路都不会丢配置、也不会报 project_not_found。
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from wharttest_server.app import create_app
from wharttest_server.runtime import PlatformRuntime


def test_create_project_with_policy_persists_and_roundtrips(tmp_path: Path) -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    policy = {
        "plugins": {
            "mode": "custom",
            "pluginRules": {
                "com.acme.demo": {"enabled": True, "access": "full"},
            },
        },
        "models": {"mode": "all", "allowedModelIds": [], "defaultModelId": ""},
    }

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/projects",
            json={"name": "插件配置项目", "policy": policy},
        )
        assert created.status_code == 200, created.text
        body = created.json()
        # 未填项目标识时服务端生成 proj-xxxxxx：创建后立即可见、可编辑。
        project_id = body["id"]
        assert project_id.startswith("proj-")
        rule = body["policy"]["plugins"]["pluginRules"].get("com.acme.demo")
        assert rule is not None and rule["enabled"] is True

        got = client.get(f"/api/v1/projects/{project_id}")
        assert got.status_code == 200, got.text
        assert (
            got.json()["policy"]["plugins"]["pluginRules"]["com.acme.demo"]["enabled"]
            is True
        )

        # 编辑抽屉的保存链路：整份策略 PUT 回服务端。
        saved = client.put(f"/api/v1/projects/{project_id}/policy", json=got.json()["policy"])
        assert saved.status_code == 200, saved.text
        assert (
            saved.json()["policy"]["plugins"]["pluginRules"]["com.acme.demo"]["enabled"]
            is True
        )


def test_create_project_with_outbound_whitelist_persists_and_roundtrips() -> None:
    """出网白名单两态回归（新建项目白名单保存 bug 的钉子）：

    - 「创建即带白名单」：新建项目抽屉在出网页签添加的条目随 POST /projects 的 policy 一次落库，
      详情与列表（编辑抽屉的取数来源）都能回读得到；
    - 「白名单在创建后可编辑」：整份策略 PUT 追加 / 收窄条目都落库。
    """
    rt = PlatformRuntime()
    app = create_app(rt)
    policy = {"outbound": {"allowedTargets": ["10.0.0.5", "api.example.com"]}}

    with TestClient(app) as client:
        created = client.post("/api/v1/projects", json={"name": "白名单项目", "policy": policy})
        assert created.status_code == 200, created.text
        project_id = created.json()["id"]

        # 创建即带白名单：详情回读得到。
        got = client.get(f"/api/v1/projects/{project_id}")
        assert got.status_code == 200, got.text
        assert got.json()["policy"]["outbound"]["allowedTargets"] == [
            "10.0.0.5",
            "api.example.com",
        ]

        # 列表（编辑抽屉打开时的数据源）同样带出，不出现「保存后看像没保存」。
        listed = client.get("/api/v1/projects")
        assert listed.status_code == 200, listed.text
        hit = [item for item in listed.json()["items"] if item["id"] == project_id]
        assert hit and hit[0]["policy"]["outbound"]["allowedTargets"] == [
            "10.0.0.5",
            "api.example.com",
        ]

        # 第二态：创建后再编辑白名单（追加 CIDR、收窄到最终清单）。
        saved = client.put(
            f"/api/v1/projects/{project_id}/policy",
            json={**got.json()["policy"], "outbound": {"allowedTargets": ["10.0.0.5", "10.0.0.0/8"]}},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["policy"]["outbound"]["allowedTargets"] == ["10.0.0.5", "10.0.0.0/8"]
        reread = client.get(f"/api/v1/projects/{project_id}")
        assert reread.json()["policy"]["outbound"]["allowedTargets"] == ["10.0.0.5", "10.0.0.0/8"]