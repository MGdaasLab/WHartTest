"""项目层相关的服务端契约：轻量「当前项目」读接口、项目标识保留字、保留字与路由表的对应关系。

- ``GET /api/v1/projects/me/current``：只要登录、不要求权限点，只回该用户自己的服务端指针 ``{"projectId": id | null}``。
  路径是两段，不会被单段的 ``/api/v1/projects/{project_id}`` 抢走（id 为 ``me`` 的项目照常能取到详情）。
  前端回到标签页的核对读改读它（WHTEST-498），不再为了核对去拉整个项目列表（含各项目成员）。
- 项目标识不能与 ``/api/v1/projects/`` 下恰好一段的静态路径段重名（目前 overview / options）：这类项目的详情请求会被
  静态接口抢走（合并守护指出）。保留字集中登记在 ``identity.RESERVED_PROJECT_KEYS``；这里从真实路由表反推一遍，
  以后 main 再加静态接口而忘了登记，用例会红。
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_services.identity import RESERVED_PROJECT_KEYS

ADMIN_PWD = "123456"
VIEWER_PWD = "Viewer#2026"
CURRENT_PATH = "/api/v1/projects/me/current"
PROJECTS_PREFIX = "/api/v1/projects/"


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _provision(admin: AsyncClient, role_code: str, permissions: list[str], email: str, name: str) -> None:
    created = await admin.post(
        "/api/v1/roles",
        json={"name": role_code, "code": role_code, "permissions": permissions, "assignable": True},
    )
    assert created.status_code == 200, created.text
    invited = await admin.post(
        "/api/v1/users/invite",
        json={"email": email, "displayName": name, "role": role_code, "initialPassword": VIEWER_PWD},
    )
    assert invited.status_code == 200, invited.text


def _iter_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """展开 app.routes：带 path 的条目原样产出；没有 path 的条目递归进去。

    新版 FastAPI 把 ``include_router`` 挂进来的路由惰性地记成一个条目（没有 path，真实路由在
    ``effective_candidates()`` 里），旧版是平铺的、Mount 的子路由在 ``.routes`` 里。两种都展开，
    保证以后有人在别的 router 里加静态接口也查得到。
    """
    for route in routes:
        if isinstance(getattr(route, "path", None), str):
            yield route
            continue
        candidates = getattr(route, "effective_candidates", None)
        nested = [getattr(c, "route", c) for c in candidates()] if callable(candidates) else []
        yield from _iter_routes(nested or list(getattr(route, "routes", None) or []))


def _static_project_segments(app: Any) -> set[str]:
    """从真实路由表推导「/api/v1/projects/ 下恰好一段、不含参数的静态路径段」（各种方法都算）。"""
    segments: set[str] = set()
    for route in _iter_routes(app.routes):
        path = getattr(route, "path", "") or ""
        if not path.startswith(PROJECTS_PREFIX):
            continue
        rest = path[len(PROJECTS_PREFIX) :]
        if not rest or "/" in rest or "{" in rest:
            continue
        segments.add(rest)
    return segments


def test_every_static_segment_under_projects_is_a_reserved_project_key() -> None:
    """静态路径段都登记成保留字：以后 main 在 /api/v1/projects/ 下新加恰好一段的静态接口而忘了登记，这里会红。"""
    app = create_app(require_auth=True)
    # 展开必须真的走到了 include_router 挂进来的路由（新接口就是这么挂的），否则下面的推导会空转假绿。
    expanded = {getattr(route, "path", None) for route in _iter_routes(app.routes)}
    assert CURRENT_PATH in expanded, "路由表展开没有走到 include_router 挂进来的路由"
    assert "/api/v1/nodes" in expanded, "路由表展开没有走到 nodes_routes 挂进来的路由"
    segments = _static_project_segments(app)
    # 推导本身要推得出东西（防空集合假绿），动态的 {project_id} 与两段的 me/current 不在其中。
    assert segments, "路由表里应当能推导出 /api/v1/projects/ 下的静态路径段"
    assert "{project_id}" not in segments
    assert "me" not in segments
    assert isinstance(RESERVED_PROJECT_KEYS, frozenset)
    assert RESERVED_PROJECT_KEYS >= segments


@pytest.mark.asyncio
async def test_current_project_read_requires_login() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as anon:
        resp = await anon.get(CURRENT_PATH)
        assert resp.status_code == 401, resp.text
        assert resp.json()["code"] == "unauthenticated"


@pytest.mark.asyncio
async def test_current_project_read_returns_the_raw_pointer_and_follows_select() -> None:
    """只回该用户的原始指针（一个键）：select 之后跟着变；删掉当前项目后指针清空（null），不回落到别的项目。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        before = await admin.get(CURRENT_PATH)
        assert before.status_code == 200, before.text
        assert set(before.json()) == {"projectId"}

        created = await admin.post("/api/v1/projects", json={"name": "Ctx Raw", "key": "ctx-raw"})
        assert created.status_code == 200, created.text
        assert (await admin.post("/api/v1/projects/ctx-raw/select")).status_code == 200
        assert (await admin.get(CURRENT_PATH)).json() == {"projectId": "ctx-raw"}

        assert (await admin.delete("/api/v1/projects/ctx-raw")).status_code == 200
        # 列表里的 currentProjectId 是回落后的有效项目；轻量读回的是指针本身，这里已被清空。
        listing = await admin.get("/api/v1/projects")
        assert "currentProjectId" in listing.json()
        assert (await admin.get(CURRENT_PATH)).json() == {"projectId": None}


@pytest.mark.asyncio
async def test_current_project_pointer_is_per_user() -> None:
    """指针按（租户，用户）记：甲选 P、乙选 Q，互不影响；乙只凭 project.view 就能读自己的指针（不要求别的权限点）。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin, _new_client(app) as viewer:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        await _provision(admin, "ctx_viewer", ["project.view"], "ctx-viewer@example.com", "Ctx Viewer")
        for key in ("ctx-p", "ctx-q"):
            created = await admin.post("/api/v1/projects", json={"name": f"Ctx {key}", "key": key})
            assert created.status_code == 200, created.text
        added = await admin.post(
            "/api/v1/projects/ctx-q/members",
            json={"name": "Ctx Viewer", "systemRole": "测试工程师"},
        )
        assert added.status_code == 200, added.text
        await _login(viewer, "ctx-viewer@example.com", VIEWER_PWD)

        assert (await admin.post("/api/v1/projects/ctx-p/select")).status_code == 200
        assert (await viewer.get(CURRENT_PATH)).json() == {"projectId": None}
        assert (await viewer.post("/api/v1/projects/ctx-q/select")).status_code == 200

        assert (await admin.get(CURRENT_PATH)).json() == {"projectId": "ctx-p"}
        assert (await viewer.get(CURRENT_PATH)).json() == {"projectId": "ctx-q"}


@pytest.mark.asyncio
async def test_project_named_me_keeps_its_detail_route() -> None:
    """新接口没有抢占动态路由：标识为 me 的项目照常能取到详情，/me/current 仍是指针。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        created = await admin.post("/api/v1/projects", json={"name": "Ctx Me", "key": "me"})
        assert created.status_code == 200, created.text
        detail = await admin.get("/api/v1/projects/me")
        assert detail.status_code == 200, detail.text
        assert detail.json()["id"] == "me"

        current = await admin.get(CURRENT_PATH)
        assert current.status_code == 200 and set(current.json()) == {"projectId"}

        assert (await admin.delete("/api/v1/projects/me")).status_code == 200


@pytest.mark.parametrize("key", ["overview", "options", "Overview", "OPTIONS"])
@pytest.mark.asyncio
async def test_reserved_project_keys_are_rejected(key: str) -> None:
    """标识与静态路径段重名（含大小写变体，服务端会先转小写）→ 400 reserved_project_key，静态文案，项目没有被创建。"""
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        created = await admin.post("/api/v1/projects", json={"name": "Reserved", "key": key})
        assert created.status_code == 400, created.text
        body = created.json()
        assert body["code"] == "reserved_project_key"
        # message 是静态文案（它会原样进操作日志），不夹带具体标识。
        assert key not in body["message"]
        ids = {p["id"] for p in (await admin.get("/api/v1/projects")).json()["items"]}
        assert key.lower() not in ids


@pytest.mark.asyncio
async def test_normal_and_generated_keys_are_unaffected() -> None:
    app = create_app(require_auth=True)
    async with _new_client(app) as admin:
        await _login(admin, "admin@admin.com", ADMIN_PWD)
        normal = await admin.post("/api/v1/projects", json={"name": "Ctx Ok", "key": "Ctx-Normal-Key"})
        assert normal.status_code == 200, normal.text
        assert normal.json()["id"] == "ctx-normal-key"
        generated = await admin.post("/api/v1/projects", json={"name": "Ctx Auto"})
        assert generated.status_code == 200, generated.text
        assert generated.json()["id"].startswith("proj-")
