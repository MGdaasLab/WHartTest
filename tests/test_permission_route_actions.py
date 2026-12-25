"""服务端路由鉴权迁移到操作级点的回归（波1 S1，对照 docs/PERMISSION-ACTIONS.md §4）。

每个迁移过的路由补三类用例：
- 正例：只持「该按钮」操作级点的新角色做得了这一步，做不了同模块的其它按钮（按钮彼此独立）；
- 反例：没有该点的角色一律 403 permission_denied；
- 兼容：旧模块级点的角色加载换算后能力不变；别名不放大，只拿单个按钮的角色不借旧点通过别的按钮。

私有 MCP / Skill / SOP 与个人快捷对话配置是登录用户的自助能力（AGENTS §3.10），这里只验证
「公共项按按钮要对应的操作级点」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from wharttest_server import create_app

PWD = "RouteAction#2026"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"

SKILL_MD = """---
name: route-action-skill
description: Sample skill used by the route permission regression.
version: 1.0.0
---
Run the companion script.
"""

SOP_STEPS: list[dict[str, Any]] = [
    {
        "id": "fact-check",
        "subject": "事实核查",
        "description": "检索关键文档与现状边界。",
        "toolAccess": "readonly",
        "verifyEnabled": False,
    }
]


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str = ADMIN_PWD) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, code: str, permissions: list[str], email: str) -> str:
    """建角色（保存即换算成操作级点）并邀请成员，返回成员 id。"""
    created = await admin.post(
        "/api/v1/roles",
        json={"name": code, "code": code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={
            "email": email,
            "displayName": email.split("@")[0],
            "role": code,
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text
    return str(invited.json()["id"])


async def _member(
    admin: AsyncClient, app: Any, code: str, permissions: list[str]
) -> tuple[AsyncClient, str]:
    """建角色并邀请成员，登录后返回 (客户端, 成员 id)。"""
    client = _new_client(app)
    uid = await _provision(admin, code, permissions, f"{code}@example.com")
    await _login(client, f"{code}@example.com", PWD)
    return client, uid


async def _join_project(
    admin: AsyncClient, project_id: str, members: list[tuple[str, str]]
) -> None:
    """项目可见性只认成员名单（WHTEST-821）：把测试成员挂进项目，第一个成员作负责人。"""
    resp = await admin.put(
        f"/api/v1/projects/{project_id}/members",
        json={
            "items": [
                {"name": email, "userId": uid, "owner": index == 0}
                for index, (uid, email) in enumerate(members)
            ]
        },
    )
    assert resp.status_code == 200, resp.text


def _denied(resp: Response) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["code"] == "permission_denied", resp.text


def _public_forbidden(resp: Response) -> None:
    """路由只要求登录、由服务层按记录归属判权：公共项缺对应按钮 → 403 public_item_forbidden。"""
    assert resp.status_code == 403, resp.text
    assert resp.json()["code"] == "public_item_forbidden", resp.text


def _passed_gate(resp: Response) -> None:
    """越过了路由的权限闸门：不是 403 permission_denied（后续判定由业务给出）。"""
    assert resp.status_code != 403 or resp.json().get("code") != "permission_denied", resp.text


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(require_auth=True)
    # composition 由内核 host 计算：异步用例没有 lifespan，先显式启动运行时。
    await app.state.runtime.start()
    admin = _new_client(app)
    await _login(admin, ADMIN_EMAIL)
    yield app, admin
    await admin.aclose()
    await app.state.runtime.stop()


# ---- 项目：新建 / 编辑 / 归档恢复 / 删除 / 界面存储 ----


async def test_project_delete_and_storage_follow_single_buttons(rig: Any) -> None:
    """删除与界面存储的服务层没有第二道旧点校验，单按钮角色直接生效；新建 / 编辑 / 归档恢复见下一个用例。"""
    app, admin = rig
    for key in ("ra-c", "ra-l"):
        assert (await admin.post("/api/v1/projects", json={"name": key, "key": key})).status_code == 200
    editor, _ = await _member(admin, app, "ra_editor", ["project.view", "project.edit"])
    archiver, _ = await _member(admin, app, "ra_archiver", ["project.view", "project.archive"])
    deleter, deleter_id = await _member(admin, app, "ra_deleter", ["project.view", "project.delete"])
    legacy, legacy_id = await _member(admin, app, "ra_legacy", ["project.view", "project.write"])
    viewer, _ = await _member(admin, app, "ra_viewer", ["project.view"])
    await _join_project(
        admin,
        "ra-c",
        [(deleter_id, "ra_deleter@example.com"), (legacy_id, "ra_legacy@example.com")],
    )
    await _join_project(admin, "ra-l", [(legacy_id, "ra_legacy@example.com")])

    # 路由闸门先于服务层：没拿删除点的角色在路由上就被拒（拿得到的再过服务层同一口径的闸门）。
    _denied(await editor.delete("/api/v1/projects/ra-l"))
    _denied(await archiver.delete("/api/v1/projects/ra-l"))
    _denied(await deleter.post("/api/v1/projects/ra-c/archive"))
    assert (await deleter.delete("/api/v1/projects/ra-c")).status_code == 200
    # 旧 project.write：换算后归档 / 恢复 / 删除都还在（服务层按换算出的操作级点放行，delete 处的别名口径保留过渡）。
    assert (await legacy.post("/api/v1/projects/ra-l/archive")).status_code == 200
    assert (await legacy.post("/api/v1/projects/ra-l/restore")).status_code == 200
    assert (await legacy.delete("/api/v1/projects/ra-l")).status_code == 200
    # 别名不放大：只拿 view 的角色什么都做不了。
    for resp in (
        await viewer.post("/api/v1/projects/ra-l/archive"),
        await viewer.post("/api/v1/projects/ra-l/restore"),
        await viewer.delete("/api/v1/projects/ra-l"),
    ):
        _denied(resp)

    # PUT /api/v1/ui/storage 随 project.edit（§4）。
    storage = {"items": {"wharttest.routeAction": "1"}}
    assert (await editor.put("/api/v1/ui/storage", json=storage)).status_code == 200
    assert (await legacy.put("/api/v1/ui/storage", json=storage)).status_code == 200
    _denied(await archiver.put("/api/v1/ui/storage", json=storage))
    _denied(await viewer.put("/api/v1/ui/storage", json=storage))


async def test_member_list_read_follows_member_view_and_writes_still_need_manage(rig: Any) -> None:
    """成员名单的读口径 = project.member.view ∪ project.member.manage（§2）；增删改与移交负责人仍只认
    project.member.manage，只拿 project.view 的角色照旧拿不到名单（WHTEST-728 的口径不变）。"""
    app, admin = rig
    assert (await admin.post("/api/v1/projects", json={"name": "ra-mem", "key": "ra-mem"})).status_code == 200
    reader, reader_id = await _member(admin, app, "ra_member_read", ["project.view", "project.member.view"])
    manager, manager_id = await _member(admin, app, "ra_member_mgr", ["project.view", "project.member.manage"])
    viewer, _ = await _member(admin, app, "ra_proj_view", ["project.view"])
    await _join_project(
        admin,
        "ra-mem",
        [(reader_id, "ra_member_read@example.com"), (manager_id, "ra_member_mgr@example.com")],
    )

    listed = await reader.get("/api/v1/projects/ra-mem/members")
    assert listed.status_code == 200, listed.text
    assert {item["userId"] for item in listed.json()["items"]} == {reader_id, manager_id}
    # 只读角色看得到名单；增删改与移交负责人在路由上被拒。
    _denied(await reader.post("/api/v1/projects/ra-mem/members", json={"name": "新成员"}))
    _denied(
        await reader.put(
            "/api/v1/projects/ra-mem/members",
            json={"items": [{"name": "ra_member_read", "userId": reader_id, "owner": True}]},
        )
    )
    _denied(await reader.delete("/api/v1/projects/ra-mem/members/ra_member_read@example.com"))
    _denied(await reader.put("/api/v1/projects/ra-mem/members/ra_member_read@example.com/owner"))
    assert (await manager.get("/api/v1/projects/ra-mem/members")).status_code == 200
    # 只拿 project.view 的角色仍拿不到成员名单。
    _denied(await viewer.get("/api/v1/projects/ra-mem/members"))
    # 项目列表的 membersByProject 仍只随管理点下发（供编辑抽屉改成员）：只读角色与仅 project.view 的角色拿到空映射。
    assert (await reader.get("/api/v1/projects")).json()["membersByProject"] == {}
    assert (await viewer.get("/api/v1/projects")).json()["membersByProject"] == {}
    assert "ra-mem" in (await manager.get("/api/v1/projects")).json()["membersByProject"]
    # 可见性仍按成员名单判定：被移出后，持有查看点的角色也读不到这个项目的名单（404）。
    removed = await manager.delete("/api/v1/projects/ra-mem/members/ra_member_read@example.com")
    assert removed.status_code == 200, removed.text
    assert (await reader.get("/api/v1/projects/ra-mem/members")).status_code == 404


async def test_single_button_roles_can_create_edit_archive_and_restore_projects(rig: Any) -> None:
    app, admin = rig
    assert (await admin.post("/api/v1/projects", json={"name": "ra-seed", "key": "ra-seed"})).status_code == 200
    creator, _ = await _member(admin, app, "ra_creator", ["project.view", "project.create"])
    editor, editor_id = await _member(admin, app, "ra_editor", ["project.view", "project.edit"])
    archiver, archiver_id = await _member(admin, app, "ra_archiver", ["project.view", "project.archive"])
    legacy, legacy_id = await _member(admin, app, "ra_legacy", ["project.view", "project.write"])
    # 项目可见性只认成员名单（WHTEST-821）：编辑者与归档者先进项目，才轮得到各自的按钮点。
    await _join_project(
        admin,
        "ra-seed",
        [
            (editor_id, "ra_editor@example.com"),
            (archiver_id, "ra_archiver@example.com"),
            (legacy_id, "ra_legacy@example.com"),
        ],
    )
    # 路由闸门与服务层（create_project / update_project）都按 project.create / edit / archive 判：
    # 归档 / 恢复复用 update_project，按 status 的实际切换归 project.archive。
    created = await creator.post("/api/v1/projects", json={"name": "ra-new", "key": "ra-new"})
    assert created.status_code == 200, created.text
    edited = await editor.put("/api/v1/projects/ra-seed", json={"description": "edited"})
    assert edited.status_code == 200, edited.text
    assert (await archiver.post("/api/v1/projects/ra-seed/archive")).status_code == 200
    assert (await archiver.post("/api/v1/projects/ra-seed/restore")).status_code == 200
    # 按钮彼此独立：只拿单个按钮的角色做不了同模块的其它按钮。
    _denied(await creator.put("/api/v1/projects/ra-new", json={"description": "nope"}))
    _denied(await editor.post("/api/v1/projects/ra-seed/archive"))
    _denied(await archiver.put("/api/v1/projects/ra-seed", json={"description": "nope"}))
    # 经 PUT 改状态同样按归档点判（路由闸门是 project.edit，服务层按 status 的实际切换再要 project.archive）。
    _denied(await editor.put("/api/v1/projects/ra-seed", json={"status": "archived"}))
    # 表单总是回填当前 status：值没变不算归档 / 恢复，只有编辑点的角色照旧保存得了基本信息。
    echoed = await editor.put(
        "/api/v1/projects/ra-seed", json={"description": "echo", "status": "active"}
    )
    assert echoed.status_code == 200, echoed.text
    assert echoed.json()["status"] == "active"
    # 旧 project.write：换算出全部四个点，一次请求同时改基本信息与状态照旧。
    both = await legacy.put(
        "/api/v1/projects/ra-seed", json={"description": "legacy", "status": "active"}
    )
    assert both.status_code == 200, both.text


# ---- 项目配置：仓库 / 密钥 / 版本 / 环境各自的 manage 点 + API Key 范围的读口径 ----

_ORIGIN = "https://git.example.com"


async def test_project_config_modules_follow_manage_points(rig: Any) -> None:
    app, admin = rig
    assert (await admin.post("/api/v1/projects", json={"name": "Cfg", "key": "ra-cfg"})).status_code == 200
    base = "/api/v1/projects/ra-cfg"
    secret = await admin.post(
        f"{base}/secrets", json={"name": "tok", "origin": _ORIGIN, "secret": "plain-token-value"}
    )
    assert secret.status_code == 201, secret.text
    repo_viewer, repo_viewer_id = await _member(
        admin, app, "ra_repo_view", ["project.view", "project.repo.view"]
    )
    repo_mgr, repo_mgr_id = await _member(admin, app, "ra_repo_mgr", ["project.view", "project.repo.manage"])
    secret_viewer, secret_viewer_id = await _member(
        admin, app, "ra_secret_view", ["project.view", "project.secret.view"]
    )
    secret_mgr, secret_mgr_id = await _member(
        admin, app, "ra_secret_mgr", ["project.view", "project.secret.manage"]
    )
    version_mgr, version_mgr_id = await _member(
        admin, app, "ra_version_mgr", ["project.view", "project.version.manage"]
    )
    version_viewer, version_viewer_id = await _member(
        admin, app, "ra_version_view", ["project.view", "project.version.view"]
    )
    env_viewer, env_viewer_id = await _member(
        admin, app, "ra_env_view", ["project.view", "project.environment.view"]
    )
    env_mgr, env_mgr_id = await _member(admin, app, "ra_env_mgr", ["project.view", "project.environment.manage"])
    await _join_project(
        admin,
        "ra-cfg",
        [
            (uid, f"{code}@example.com")
            for code, uid in (
                ("ra_repo_view", repo_viewer_id),
                ("ra_repo_mgr", repo_mgr_id),
                ("ra_secret_view", secret_viewer_id),
                ("ra_secret_mgr", secret_mgr_id),
                ("ra_version_mgr", version_mgr_id),
                ("ra_version_view", version_viewer_id),
                ("ra_env_view", env_viewer_id),
                ("ra_env_mgr", env_mgr_id),
            )
        ],
    )

    assert (await repo_viewer.get(f"{base}/repos")).status_code == 200
    _denied(await repo_viewer.post(f"{base}/repos", json={"url": f"{_ORIGIN}/a.git"}))
    # 关联仓库会真的出网校验主机：这里只验权限闸门——越过后的结局（连接失败 / 子资源 404）由业务给出。
    _passed_gate(await repo_mgr.post(f"{base}/repos", json={"url": f"{_ORIGIN}/a.git", "name": "a"}))
    _denied(await repo_mgr.post(f"{base}/secrets", json={"name": "x", "origin": _ORIGIN, "secret": "v"}))
    _passed_gate(await repo_mgr.put(f"{base}/repos/repo-missing", json={"name": "a"}))
    _denied(await repo_viewer.delete(f"{base}/repos/repo-missing"))
    _passed_gate(await repo_mgr.delete(f"{base}/repos/repo-missing"))

    # 密钥读：secret.view；密钥管理无超集。
    assert (await secret_viewer.get(f"{base}/secrets")).status_code == 200
    _denied(await secret_viewer.post(f"{base}/secrets", json={"name": "x", "origin": _ORIGIN, "secret": "v"}))
    # 仓库 / 环境管理者读得到密钥元数据（仓库关联弹窗的凭据选择器），但写不了密钥。
    assert (await repo_mgr.get(f"{base}/secrets")).status_code == 200
    _denied(await repo_mgr.put(f"{base}/secrets/{secret.json()['id']}", json={"name": "tok", "origin": _ORIGIN}))
    # 版本锚点表要列仓库（锚点仓库列表）：version.manage 保留读仓库，但读不到密钥。
    assert (await version_mgr.get(f"{base}/repos")).status_code == 200
    _denied(await version_mgr.get(f"{base}/secrets"))
    rotated = await secret_mgr.put(
        f"{base}/secrets/{secret.json()['id']}",
        json={"name": "tok", "origin": _ORIGIN, "secret": "rotated"},
    )
    assert rotated.status_code == 200, rotated.text

    version = await version_mgr.post(f"{base}/versions", json={"name": "v1"})
    assert version.status_code == 201, version.text
    assert (await version_viewer.get(f"{base}/versions")).status_code == 200
    _denied(await version_viewer.put(f"{base}/versions/{version.json()['id']}", json={"name": "v1b"}))
    assert (await version_mgr.delete(f"{base}/versions/{version.json()['id']}")).status_code == 200

    assert (await env_viewer.get(f"{base}/environments")).status_code == 200
    _denied(await env_viewer.post(f"{base}/environments", json={"name": "e", "baseUrl": "https://e.example.com"}))
    env = await env_mgr.post(f"{base}/environments", json={"name": "e", "baseUrl": "https://e.example.com"})
    assert env.status_code == 201, env.text
    # 环境选项是对话等处的只读选择器，随 project.view。
    assert (await version_viewer.get(f"{base}/environments/options")).status_code == 200


async def test_api_key_scope_keeps_explicit_read_points(rig: Any) -> None:
    """API Key 范围是收窄层、不补蕴含的 view：只带 project.secret.manage 的令牌仍读得到密钥列表。"""
    app, admin = rig
    assert (await admin.post("/api/v1/projects", json={"name": "K", "key": "ra-key"})).status_code == 200
    key = await admin.post(
        "/api/v1/api-keys", json={"name": "cfg-probe", "scopes": ["project.secret.manage"]}
    )
    assert key.status_code == 200, key.text
    headers = {"Authorization": f"Bearer {key.json()['rawToken']}"}
    async with _new_client(app) as bearer:
        listed = await bearer.get("/api/v1/projects/ra-key/secrets", headers=headers)
        assert listed.status_code == 200, listed.text
        # 范围只含 secret.manage：项目详情（project.view）与仓库列表都不放行。
        assert (await bearer.get("/api/v1/projects/ra-key", headers=headers)).status_code == 403
        assert (await bearer.get("/api/v1/projects/ra-key/repos", headers=headers)).status_code == 403


# ---- 智能中心：模型 / MCP / 技能 / 流程 / 工具审批规则 ----


async def test_model_pool_routes_follow_single_buttons(rig: Any) -> None:
    app, admin = rig
    model = {
        "name": "Route Action Model",
        "provider": "DeepSeek",
        "modelId": "route-action",
        "baseUrl": "https://api.example.com/v1",
        "apiKey": "sk-test",
    }
    author, _ = await _member(
        admin, app, "ra_model_author", ["project.view", "ai.model.view", "ai.model.create", "ai.model.edit"]
    )
    viewer, _ = await _member(admin, app, "ra_model_view", ["project.view", "ai.model.view"])
    legacy, _ = await _member(admin, app, "ra_model_legacy", ["project.view", "ai.model.manage"])

    assert (await author.get("/api/v1/ai/models")).status_code == 200
    created = await author.post("/api/v1/ai/models", json={**model, "id": "ra-model"})
    assert created.status_code == 200, created.text
    assert (await author.put("/api/v1/ai/models/ra-model", json={**model, "name": "Renamed"})).status_code == 200
    assert (await author.get("/api/v1/ai/module-routing")).status_code == 200
    assert (await author.put("/api/v1/ai/module-routing", json={})).status_code == 200
    # 新建弹窗的目录查询 / 推荐参数拉取随 view。
    assert (await viewer.get("/api/v1/ai/models/catalog/lookup")).status_code == 200
    assert (await viewer.post("/api/v1/ai/models/pull-levels", json={"provider": "DeepSeek"})).status_code == 200
    # 没拿删除 / 测试按钮：删除、连接测试 403（权限闸门在前，测试不会真的出网）。
    _denied(await author.delete("/api/v1/ai/models/ra-model"))
    _denied(await author.post("/api/v1/ai/models/ra-model/test"))
    _denied(await viewer.post("/api/v1/ai/models", json=model))
    _denied(await viewer.put("/api/v1/ai/module-routing", json={}))
    _denied(await viewer.post("/api/v1/ai/models/fetch-models", json={"baseUrl": "https://api.example.com/v1"}))
    # 旧 ai.model.manage：删除照旧可以。
    assert (await legacy.delete("/api/v1/ai/models/ra-model")).status_code == 200


async def test_public_mcp_skill_sop_need_the_matching_button(rig: Any) -> None:
    app, admin = rig
    mcp = await admin.post(
        "/api/v1/ai/mcp/external",
        json={
            "id": "ra-pub-mcp",
            "name": "Route Action MCP",
            "scope": "public",
            "transport": "HTTP",
            "command": "https://mcp.example.com/mcp",
        },
    )
    assert mcp.status_code == 200, mcp.text
    skill = await admin.post(
        "/api/v1/ai/skills",
        json={"id": "ra-pub-skill", "name": "Route Action Skill", "markdown": SKILL_MD, "scope": "public"},
    )
    assert skill.status_code == 200, skill.text
    sop = await admin.post(
        "/api/v1/ai/sops",
        json={"id": "ra-pub-sop", "name": "Route Action SOP", "steps": SOP_STEPS, "scope": "public"},
    )
    assert sop.status_code == 201, sop.text

    # 只拿查看点：三张清单可读，公共项一步都动不了。
    viewer, _ = await _member(
        admin, app, "ra_ai_view", ["project.view", "ai.mcp.view", "ai.skill.view", "sop.view"]
    )
    assert (await viewer.get("/api/v1/ai/mcp/external")).status_code == 200
    assert (await viewer.get("/api/v1/ai/skills")).status_code == 200
    assert (await viewer.get("/api/v1/ai/sops")).status_code == 200
    assert (await viewer.get("/api/v1/ai/skills/ra-pub-skill/detail")).status_code == 200
    for resp in (
        await viewer.post("/api/v1/ai/mcp/external/ra-pub-mcp/toggle", json={"enabled": False}),
        await viewer.delete("/api/v1/ai/mcp/external/ra-pub-mcp"),
        await viewer.post("/api/v1/ai/skills/ra-pub-skill/toggle", json={"enabled": False}),
        await viewer.delete("/api/v1/ai/skills/ra-pub-skill"),
        await viewer.put("/api/v1/ai/sops/ra-pub-sop", json={"name": "x", "steps": SOP_STEPS}),
        await viewer.delete("/api/v1/ai/sops/ra-pub-sop"),
    ):
        _public_forbidden(resp)

    # 修改按钮：开关 / 范围 / 设为默认可以，删除不行。
    editor, _ = await _member(
        admin,
        app,
        "ra_ai_edit",
        ["project.view", "ai.mcp.view", "ai.mcp.edit", "ai.skill.view", "ai.skill.edit", "sop.view", "sop.edit"],
    )
    assert (
        await editor.post("/api/v1/ai/mcp/external/ra-pub-mcp/toggle", json={"enabled": False})
    ).status_code == 200
    assert (
        await editor.post("/api/v1/ai/skills/ra-pub-skill/toggle", json={"enabled": False})
    ).status_code == 200
    renamed = await editor.put("/api/v1/ai/sops/ra-pub-sop", json={"name": "Renamed SOP", "steps": SOP_STEPS})
    assert renamed.status_code == 200, renamed.text
    for resp in (
        await editor.delete("/api/v1/ai/mcp/external/ra-pub-mcp"),
        await editor.delete("/api/v1/ai/skills/ra-pub-skill"),
        await editor.delete("/api/v1/ai/sops/ra-pub-sop"),
    ):
        _public_forbidden(resp)
    # OAuth 状态与断开归 ai.mcp.test：只拿 view / edit 的角色读不到。
    _denied(await editor.get("/api/v1/ai/mcp/external/ra-pub-mcp/oauth/status"))

    # 新建按钮：可以建公共项；建完也改不了（修改是另一个按钮）。
    creator, _ = await _member(admin, app, "ra_ai_create", ["project.view", "sop.view", "sop.create"])
    mine = await creator.post(
        "/api/v1/ai/sops", json={"name": "Created Public", "steps": SOP_STEPS, "scope": "public"}
    )
    assert mine.status_code == 201, mine.text
    _public_forbidden(
        await creator.put(f"/api/v1/ai/sops/{mine.json()['id']}", json={"name": "x", "steps": SOP_STEPS})
    )
    skill_creator, _ = await _member(
        admin, app, "ra_skill_create", ["project.view", "ai.skill.view", "ai.skill.create"]
    )
    published = await skill_creator.post(
        "/api/v1/ai/skills",
        json={"id": "ra-new-skill", "name": "Another Skill", "markdown": SKILL_MD, "scope": "public"},
    )
    assert published.status_code == 200, published.text
    _public_forbidden(await skill_creator.delete("/api/v1/ai/skills/ra-new-skill"))

    # 删除按钮：公共项删得掉。
    deleter, _ = await _member(
        admin,
        app,
        "ra_ai_delete",
        ["project.view", "ai.mcp.view", "ai.mcp.delete", "ai.skill.view", "ai.skill.delete", "sop.view", "sop.delete"],
    )
    assert (await deleter.delete("/api/v1/ai/mcp/external/ra-pub-mcp")).status_code == 200
    assert (await deleter.delete("/api/v1/ai/skills/ra-pub-skill")).status_code == 200
    assert (await deleter.delete("/api/v1/ai/sops/ra-pub-sop")).status_code == 200

    # 旧的模块级管理点：换算后能力不变（读 + 停用 + 删除）。
    legacy, _ = await _member(admin, app, "ra_ai_legacy", ["project.view", "ai.mcp.manage", "ai.skill.manage"])
    assert (await legacy.get("/api/v1/ai/mcp/external")).status_code == 200
    assert (await legacy.post("/api/v1/ai/skills/ra-new-skill/toggle", json={"enabled": False})).status_code == 200
    assert (await legacy.delete("/api/v1/ai/skills/ra-new-skill")).status_code == 200


async def test_tool_approval_rules_are_login_only(rig: Any) -> None:
    """工具审批偏好按用户隔离（ai.approval.* 已于 2026-12-23 退役）：登录即可读、即可保存自己的策略。"""
    app, admin = rig
    member, _ = await _member(admin, app, "ra_rules_plain", ["project.view"])
    assert (await member.get("/api/v1/ai/tool-approval-rules")).status_code == 200
    assert (await member.put("/api/v1/ai/tool-approval-rules", json={"timeoutMinutes": 30})).status_code == 200


# ---- 治理：成员 / 组织 / 角色 / API Key ----


async def test_governance_routes_follow_single_buttons(rig: Any) -> None:
    app, admin = rig
    recruiter, _ = await _member(
        admin, app, "ra_user_create", ["project.view", "user.view", "user.create", "user.export"]
    )
    user_editor, _ = await _member(admin, app, "ra_user_edit", ["user.view", "user.edit"])
    user_viewer, _ = await _member(admin, app, "ra_user_view", ["user.view"])
    target_id = await _provision(admin, "ra_target", ["project.view"], "ra-target@example.com")
    org_creator, _ = await _member(admin, app, "ra_org_create", ["org.view", "org.create"])
    org_exporter, _ = await _member(admin, app, "ra_org_export", ["org.view", "org.export"])
    role_creator, _ = await _member(admin, app, "ra_role_create", ["project.view", "role.view", "role.create"])
    key_member, _ = await _member(admin, app, "ra_key_member", ["project.view"])
    key_other, _ = await _member(admin, app, "ra_key_other", ["project.view"])

    invited = await recruiter.post(
        "/api/v1/users/invite",
        json={
            "email": "ra-invited@example.com",
            "displayName": "Invited",
            "role": "ra_target",
            "initialPassword": PWD,
        },
    )
    assert invited.status_code == 200, invited.text
    csv = await recruiter.get("/api/v1/users/export")
    assert csv.status_code == 200
    assert "ra-invited@example.com" in csv.text
    _denied(await recruiter.put(f"/api/v1/users/{target_id}", json={"displayName": "Nope"}))
    _denied(await recruiter.delete(f"/api/v1/users/{target_id}"))
    _denied(await recruiter.post("/api/v1/auth/unlock", json={"email": "ra-target@example.com"}))

    assert (await user_editor.put(f"/api/v1/users/{target_id}", json={"displayName": "Edited"})).status_code == 200
    _denied(await user_editor.delete(f"/api/v1/users/{target_id}"))
    _denied(await user_editor.get("/api/v1/users/export"))
    # 治理资源的任一写动作共享三页的读接口（WHTEST-730）；只读点仍只放行本模块。
    assert (await user_editor.get("/api/v1/users")).status_code == 200
    assert (await org_creator.get("/api/v1/organizations")).status_code == 200
    assert (await org_creator.get("/api/v1/roles")).status_code == 200
    assert (await user_viewer.get("/api/v1/users")).status_code == 200
    _denied(await user_viewer.get("/api/v1/organizations"))
    _denied(await user_viewer.get("/api/v1/roles"))
    # 代管他人快捷对话配置归 user.edit。
    _passed_gate(
        await user_editor.put("/api/v1/ai/quickchat-config", json={"userId": target_id, "mode": "float"})
    )
    _denied(
        await user_viewer.put("/api/v1/ai/quickchat-config", json={"userId": target_id, "mode": "float"})
    )

    org = await org_creator.post("/api/v1/organizations", json={"name": "Route Action Org"})
    assert org.status_code == 200, org.text
    _denied(await org_creator.put(f"/api/v1/organizations/{org.json()['id']}", json={"name": "Nope"}))
    _denied(await org_creator.get("/api/v1/organizations/export"))
    assert (await org_exporter.get("/api/v1/organizations/export")).status_code == 200

    role = await role_creator.post(
        "/api/v1/roles", json={"name": "Created Role", "code": "ra_created", "permissions": ["project.view"]}
    )
    assert role.status_code == 200, role.text
    _denied(
        await role_creator.put("/api/v1/roles/ra_created", json={"permissions": ["project.view", "user.view"]})
    )
    _denied(await role_creator.delete("/api/v1/roles/ra_created"))

    # API Key 管理路由登录即可（apikey.* 已于 2026-12-23 退役）：普通成员全流程自管自己的密钥。
    assert (await key_member.get("/api/v1/api-keys")).status_code == 200
    assert (await key_member.get("/api/v1/api-keys/scopes")).status_code == 200
    key = await key_member.post("/api/v1/api-keys", json={"name": "probe", "scopes": ["project.view"]})
    assert key.status_code == 200, key.text
    key_id = key.json()["record"]["id"]
    # 撤销按创建人隔离：别人撤销回 404（不是 403）——不是权限闸门，是归属判定。
    foreign = await key_other.delete(f"/api/v1/api-keys/{key_id}")
    assert (foreign.status_code, foreign.json()["code"]) == (404, "api_key_not_found"), foreign.text
    assert (await key_member.delete(f"/api/v1/api-keys/{key_id}")).status_code == 200


async def test_api_key_scope_catalog_is_action_level_and_still_accepts_legacy_names(rig: Any) -> None:
    """范围目录只给操作级点；旧范围名 project.write 仍受理（照原样保存，使用时按换算收窄）。"""
    app, admin = rig
    catalog = (await admin.get("/api/v1/api-keys/scopes")).json()["scopes"]
    points = [row["point"] for row in catalog]
    assert "project.write" not in points
    assert {
        "project.view",
        "project.create",
        "project.repo.view",
        "project.secret.view",
        "chat.prompt.create",
        "node.exec",
        "llmlog.read",
    } <= set(points)
    assert not {"user.create", "plugin.install", "system.config.edit", "apikey.view"} & set(points)

    legacy = await admin.post(
        "/api/v1/api-keys", json={"name": "legacy scope", "scopes": ["project.view", "project.write"]}
    )
    assert legacy.status_code == 200, legacy.text
    record = legacy.json()["record"]
    assert record["scopes"] == ["project.view", "project.write"]
    headers = {"Authorization": f"Bearer {legacy.json()['rawToken']}"}
    async with _new_client(app) as bearer:
        assert (await admin.post("/api/v1/projects", json={"name": "Scope", "key": "ra-scope"})).status_code == 200
        created = await bearer.post(
            "/api/v1/projects", json={"name": "By Legacy Key", "key": "ra-legacy-key"}, headers=headers
        )
        assert created.status_code == 200, created.text
        # 旧范围名能读密钥元数据（project.secret.view 在换算结果里），但换算不会把它放大到密钥管理。
        assert (await bearer.get("/api/v1/projects/ra-scope/secrets", headers=headers)).status_code == 200
        denied = await bearer.post(
            "/api/v1/projects/ra-scope/secrets",
            json={"name": "x", "origin": _ORIGIN, "secret": "v"},
            headers=headers,
        )
        assert denied.status_code == 403, denied.text

    bad = await admin.post("/api/v1/api-keys", json={"name": "bad", "scopes": ["not.a.point"]})
    assert bad.status_code == 400, bad.text
    assert bad.json()["code"] == "invalid_api_key_scopes"


# ---- 平台治理：通知 / 节点 / 插件 / 授权 / SSO / 系统配置 ----


async def test_notification_routes_split_view_and_edit(rig: Any) -> None:
    app, admin = rig
    viewer, _ = await _member(admin, app, "ra_notif_view", ["notification.view"])
    editor, _ = await _member(admin, app, "ra_notif_edit", ["notification.view", "notification.edit"])
    assert (await viewer.get("/api/v1/notifications/channels")).status_code == 200
    # 接收人含联系方式只给管理态（WHTEST-731）。
    options = (await viewer.get("/api/v1/notifications/recipients")).json()
    rows = options.get("users") if isinstance(options, dict) else None
    if isinstance(rows, list):
        assert all(not row.get("email") for row in rows)
    _denied(
        await viewer.post(
            "/api/v1/notifications/channels",
            json={"kind": "webhook", "name": "probe", "config": {"url": "https://hooks.example.com/x"}},
        )
    )
    channel = await editor.post(
        "/api/v1/notifications/channels",
        json={"kind": "webhook", "name": "Route Action Hook", "config": {"url": "https://hooks.example.com/x"}},
    )
    assert channel.status_code in (200, 201), channel.text
    _denied(await viewer.delete(f"/api/v1/notifications/channels/{channel.json()['id']}"))


async def test_node_routes_split_create_edit_delete_and_exec(rig: Any) -> None:
    app, admin = rig
    viewer, _ = await _member(admin, app, "ra_node_view", ["node.view"])
    creator, _ = await _member(admin, app, "ra_node_create", ["node.view", "node.create"])
    runner, _ = await _member(admin, app, "ra_node_exec", ["node.exec"])
    legacy, _ = await _member(admin, app, "ra_node_legacy", ["node.manage"])

    # 节点列表 = node.view ∪ 管理类动作 ∪ node.exec；exec 不蕴含 view，但列得了节点。
    assert (await viewer.get("/api/v1/nodes")).status_code == 200
    assert (await runner.get("/api/v1/nodes")).status_code == 200
    _denied(await viewer.post("/api/v1/nodes/tokens", json={"label": "denied"}))

    public_token = await creator.post("/api/v1/nodes/tokens", json={"label": "public", "scope": "public"})
    assert public_token.status_code == 200, public_token.text
    assert public_token.json()["scope"] == "public"
    # exec 只能为自己签发私有令牌。
    private_token = await runner.post("/api/v1/nodes/tokens", json={"label": "private"})
    assert private_token.status_code == 200, private_token.text
    assert private_token.json()["scope"] == "private"
    forbidden = await runner.post("/api/v1/nodes/tokens", json={"label": "x", "scope": "public"})
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["code"] == "public_item_forbidden"
    # 旧 node.manage：公共令牌照旧。
    assert (await legacy.post("/api/v1/nodes/tokens", json={"label": "legacy", "scope": "public"})).status_code == 200


async def test_plugin_license_sso_and_system_config_routes(rig: Any) -> None:
    app, admin = rig
    viewer, _ = await _member(
        admin, app, "ra_plat_view", ["plugin.view", "license.view", "sso.view", "system.config.view"]
    )
    editor, _ = await _member(
        admin,
        app,
        "ra_plat_edit",
        [
            "plugin.view",
            "plugin.edit",
            "license.view",
            "license.edit",
            "sso.view",
            "sso.edit",
            "system.config.view",
            "system.config.edit",
        ],
    )
    installer, _ = await _member(admin, app, "ra_plat_install", ["plugin.view", "plugin.install"])
    remover, _ = await _member(admin, app, "ra_plat_delete", ["plugin.view", "plugin.delete"])
    legacy, _ = await _member(admin, app, "ra_plat_legacy", ["plugin.manage"])

    assert (await viewer.get("/api/state")).status_code == 200
    for resp in (
        await viewer.post("/api/v1/plugins/wharttest.nope/enable"),
        await viewer.post("/api/v1/plugins/install", json={"pluginId": "wharttest.nope"}),
        await viewer.post("/api/v1/plugins/wharttest.nope/uninstall"),
        await viewer.post("/api/v1/licenses/import", json={"licBase64": "bm9wZQ=="}),
        await viewer.post("/api/v1/sso/providers", json={"name": "probe"}),
        await viewer.put("/api/v1/system/config", json={}),
        await viewer.post("/api/v1/system/runtime-env/init"),
    ):
        _denied(resp)
    assert (await viewer.get("/api/v1/system/config")).status_code == 200
    assert (await viewer.get("/api/v1/system/runtime-env")).json()["canManage"] is False

    # 越过权限闸门后的结局由业务判定（这里都是 404 / 400，不是 403 permission_denied）。
    _passed_gate(await editor.post("/api/v1/plugins/wharttest.nope/enable"))
    _passed_gate(await installer.post("/api/v1/plugins/install", json={"pluginId": "wharttest.nope"}))
    _passed_gate(await remover.post("/api/v1/plugins/wharttest.nope/uninstall"))
    # 按钮彼此独立：只拿安装点的卸载不了，只拿删除点的装不了。
    _denied(await installer.post("/api/v1/plugins/wharttest.nope/uninstall"))
    _denied(await remover.post("/api/v1/plugins/install", json={"pluginId": "wharttest.nope"}))
    _denied(await editor.post("/api/v1/plugins/install", json={"pluginId": "wharttest.nope"}))
    _denied(await editor.post("/api/v1/plugins/wharttest.nope/uninstall"))
    # 授权导入 / SSO / 系统配置写：过了闸门后是业务错误或成功。
    _passed_gate(await editor.post("/api/v1/licenses/import", json={"licBase64": "bm9wZQ=="}))
    _passed_gate(await editor.post("/api/v1/sso/providers", json={"name": "probe"}))
    assert (await editor.put("/api/v1/system/config", json={})).status_code == 200
    assert (await editor.get("/api/v1/system/runtime-env")).json()["canManage"] is True
    # 批量操作按动作分：启停归 plugin.edit、卸载归 plugin.delete。
    _passed_gate(await editor.post("/api/v1/plugins/batch", json={"action": "enable", "pluginIds": []}))
    _denied(await editor.post("/api/v1/plugins/batch", json={"action": "uninstall", "pluginIds": []}))
    _passed_gate(await remover.post("/api/v1/plugins/batch", json={"action": "uninstall", "pluginIds": []}))
    _denied(await remover.post("/api/v1/plugins/batch", json={"action": "disable", "pluginIds": []}))

    # 旧 plugin.manage：按注册表 replacedBy 换算出 system.config.edit（运行环境可写）与安装 / 卸载点。
    assert (await legacy.get("/api/v1/system/runtime-env")).json()["canManage"] is True
    _passed_gate(await legacy.post("/api/v1/plugins/install", json={"pluginId": "wharttest.nope"}))
    _passed_gate(await legacy.post("/api/v1/plugins/wharttest.nope/uninstall"))
    _passed_gate(await legacy.post("/api/v1/plugins/batch", json={"action": "uninstall", "pluginIds": []}))


# ---- 对话：提示词模板 ----


async def test_chat_prompt_templates_follow_single_buttons(rig: Any) -> None:
    app, admin = rig
    author, _ = await _member(admin, app, "ra_prompt_create", ["project.view", "chat.prompt.create"])
    editor, _ = await _member(admin, app, "ra_prompt_edit", ["project.view", "chat.prompt.edit"])
    remover, _ = await _member(admin, app, "ra_prompt_delete", ["project.view", "chat.prompt.delete"])
    viewer, _ = await _member(admin, app, "ra_prompt_view", ["project.view"])
    legacy, _ = await _member(admin, app, "ra_prompt_legacy", ["project.view", "project.write"])
    template = {"name": "Route Action Prompt", "type": "general", "desc": "d", "content": "c"}

    assert (await author.get("/api/v1/chat/prompts")).status_code == 200
    created = await author.post("/api/v1/chat/prompts", json=template)
    assert created.status_code == 200, created.text
    prompt_id = created.json()["id"]
    _denied(await author.put(f"/api/v1/chat/prompts/{prompt_id}", json={**template, "name": "Nope"}))
    _denied(await author.delete(f"/api/v1/chat/prompts/{prompt_id}"))
    _denied(await viewer.post("/api/v1/chat/prompts", json=template))
    assert (await editor.put(f"/api/v1/chat/prompts/{prompt_id}", json={**template, "name": "Edited"})).status_code == 200
    _denied(await editor.post("/api/v1/chat/prompts", json=template))
    assert (await remover.delete(f"/api/v1/chat/prompts/{prompt_id}")).status_code == 200
    _denied(await remover.post("/api/v1/chat/prompts", json=template))

    # 旧 project.write：提示词模板的增删改照旧。
    again = await legacy.post("/api/v1/chat/prompts", json=template)
    assert again.status_code == 200, again.text
    pid = again.json()["id"]
    assert (await legacy.put(f"/api/v1/chat/prompts/{pid}", json={**template, "name": "Legacy"})).status_code == 200
    assert (await legacy.delete(f"/api/v1/chat/prompts/{pid}")).status_code == 200
