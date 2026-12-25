"""只读 trace 回放路由的回归（apps/server/plugin_trace_routes.py，在线回放免下载）。

对着验收口径逐条验证（不落真实数据目录、不依赖真实插件启用）：

- viewer 静态资源免会话可读，但插件必须 active（WHTEST-1411 fail-closed：无会话 / 无令牌
  时 200 的前提是宿主里该插件处于 active；jail 与 mime 白名单仍然收口）；
- zip 鉴权二选一：未登录且无 bridge 参数 401；?bridge=<T2 桥令牌> 合法令牌 200（PK 头、
  按令牌 tenant+project 收口归属）、坏令牌 401、令牌项目与登记行不一致 404；
- 会话路径：登录用户按 project.view + 项目可见性判定（非成员读不可见项目 404）；
- 插件未激活 / 未知 pid 404（fail-closed，不区分未安装与已停用）；
- 未登记 id / 非 art- 前缀文件名 / 非 zip 产物 / storage 非 file / 跨租户行 404。
"""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app
from wharttest_server.runtime import PlatformRuntime

PLUGIN_ID = "com.wharttest.ui-automation"
ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
USER_PWD = "TraceReplay#2026"
USER_EMAIL = "trace-viewer@example.com"
# zip 头合法（PK\x03\x04 local-file-header magic）。
TRACE_ZIP = b"PK\x03\x04fake-trace-bytes-for-replay\x1a"


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _inject_active_host(rt: PlatformRuntime, *, plugin_ids: list[str] | None = None) -> None:
    """运行时停机会调 host.stop()：替身补空实现，用例结束照常收尾（同 MFA 回归口径）。"""

    async def _stop() -> None:
        return None

    ids = plugin_ids if plugin_ids is not None else [PLUGIN_ID]
    rt.host = SimpleNamespace(
        entries=[SimpleNamespace(id=pid, state="active") for pid in ids], stop=_stop
    )


def _seed_plugin_data(data_dir: Path, proj_a: str, proj_b: str) -> dict[str, str]:
    """按插件真实落盘形态造数据：trace-viewer 静态资源 + 产物库（文件 + 登记）。

    返回各场景 artifact id：main（正常 zip，项目 A）、hidden（项目 B）、shot（截图 mime）、
    blob（storage='db'）、foreign（跨租户行）。
    """
    viewer = data_dir / "trace-viewer"
    (viewer / "assets").mkdir(parents=True)
    (viewer / "index.html").write_text("<!doctype html><title>Trace Viewer</title>", encoding="utf-8")
    (viewer / "sw.bundle.js").write_text("//service-worker", encoding="utf-8")
    (viewer / "assets" / "app.js").write_text("//app", encoding="utf-8")
    # 软链逃逸探针：viewer 目录内的软链指向 viewer 目录之外的登记库文件。
    (viewer / "link.html").symlink_to(data_dir / "ui_automation.sqlite3")

    artifacts = data_dir / "artifacts"
    rows: list[tuple[str, str, str, str, str, str]] = []
    ids: dict[str, str] = {}

    def _make_zip(key: str, project: str, tenant: str = "t-1", mime: str = "application/zip", storage: str = "file") -> str:
        art_id = f"art-{key}"
        rel = f"{tenant}/{project}/run-1/{art_id}.zip"
        target = artifacts / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(TRACE_ZIP)
        rows.append((art_id, tenant, project, mime, rel, storage))
        ids[key] = art_id
        return art_id

    _make_zip("main", proj_a)
    _make_zip("hidden", proj_b)
    _make_zip("shot", proj_a, mime="image/jpeg")
    _make_zip("blob", proj_a, storage="db")
    _make_zip("foreign", proj_a, tenant="t-other")

    conn = sqlite3.connect(str(data_dir / "ui_automation.sqlite3"))
    try:
        conn.execute(
            "CREATE TABLE artifacts (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, "
            "run_id TEXT NOT NULL DEFAULT '', mime_type TEXT NOT NULL DEFAULT 'image/jpeg', rel_path TEXT NOT NULL, "
            "size_bytes INTEGER NOT NULL DEFAULT 0, filename TEXT NOT NULL DEFAULT '', "
            "storage TEXT NOT NULL DEFAULT 'file', created_at TEXT NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO artifacts (id, tenant_id, project_id, run_id, mime_type, rel_path, size_bytes, "
            "filename, storage, created_at) VALUES (?, ?, ?, 'run-1', ?, ?, ?, ?, ?, '2026-12-13T00:00:00Z')",
            [(a, t, p, m, rel, len(TRACE_ZIP), "trace-UIC-0001-20260101-000000.zip", s) for (a, t, p, m, rel, s) in rows],
        )
        conn.commit()
    finally:
        conn.close()
    return ids


@dataclass
class Harness:
    rt: PlatformRuntime
    admin: AsyncClient
    member: AsyncClient
    anon: AsyncClient
    proj_a: str
    proj_b: str
    data_dir: Path
    ids: dict[str, str]

    def viewer(self, asset: str) -> str:
        return f"/api/v1/plugin-trace/{PLUGIN_ID}/viewer/{asset}"

    def artifact(self, filename: str) -> str:
        return f"/api/v1/plugin-trace/{PLUGIN_ID}/artifact/{filename}"


@asynccontextmanager
async def _harness(tmp_path: Path) -> AsyncIterator[Harness]:
    rt = PlatformRuntime(plugins_dir=tmp_path / "plugins")
    app = create_app(rt, require_auth=True)
    await rt.start()
    try:
        _inject_active_host(rt)
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as admin,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as member,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon,
        ):
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            role = await admin.post(
                "/api/v1/roles",
                json={"name": "trace-viewer", "code": "trace-viewer", "permissions": ["project.view"], "assignable": True},
            )
            assert role.status_code == 200, role.text
            invited = await admin.post(
                "/api/v1/users/invite",
                json={"email": USER_EMAIL, "displayName": "trace-viewer", "role": "trace-viewer", "initialPassword": USER_PWD},
            )
            assert invited.status_code == 200, invited.text
            user_id = str(invited.json()["id"])
            await _login(member, USER_EMAIL, USER_PWD)
            proj_a = (await admin.post("/api/v1/projects", json={"name": "Trace A", "key": "trace-a"})).json()
            proj_b = (await admin.post("/api/v1/projects", json={"name": "Trace B", "key": "trace-b"})).json()
            added = await admin.post(
                f"/api/v1/projects/{proj_a['id']}/members",
                json={"userId": user_id, "name": "trace-viewer", "email": USER_EMAIL, "role": "trace-viewer"},
            )
            assert added.status_code == 200, added.text
            # 数据目录走运行时同一条解析口径（内存模式 plugins_dir.parent/plugin-data/<pid>）。
            data_dir = Path(rt._resolve_plugin_data_dir(PLUGIN_ID))  # noqa: SLF001 — 测试装配
            ids = _seed_plugin_data(data_dir, proj_a["id"], proj_b["id"])
            yield Harness(
                rt=rt,
                admin=admin,
                member=member,
                anon=anon,
                proj_a=str(proj_a["id"]),
                proj_b=str(proj_b["id"]),
                data_dir=data_dir,
                ids=ids,
            )
    finally:
        await rt.stop()


def _mint_bridge_token(rt: PlatformRuntime, project_id: str) -> str:
    """按 composition 同一口径签发一枚 T2 桥令牌（绑定 u-admin / t-1 / 指定项目）。"""
    from wharttest_services.identity import (
        RequestIdentityContext,
        bind_request_context,
        reset_request_context,
    )

    ctx = bind_request_context(
        RequestIdentityContext(
            user_id="u-admin",
            tenant_id="t-1",
            role="admin",
            display_name="admin",
            email=ADMIN_EMAIL,
        )
    )
    try:
        return rt.issue_t2_bridge_token(PLUGIN_ID, "0.1.0", project_id=project_id)
    finally:
        reset_request_context(ctx)


@pytest.mark.asyncio
async def test_viewer_assets_are_public_and_artifact_needs_credential(tmp_path: Path) -> None:
    """viewer 公开可读（无会话 / 无令牌也 200）；zip 无会话且无 bridge 参数一律 401。"""
    async with _harness(tmp_path) as h:
        index = await h.anon.get(h.viewer("index.html"))
        assert index.status_code == 200 and index.headers["cache-control"] == "no-cache"
        resp = await h.anon.get(h.artifact(f"{h.ids['main']}.zip"))
        assert resp.status_code == 401


@pytest.mark.asyncio
async def test_trace_artifact_bridge_token_auth(tmp_path: Path) -> None:
    """?bridge=<T2 桥令牌>：合法令牌 200（PK 头 + 按令牌项目收口）、坏令牌 401、viewer 不看令牌。"""
    async with _harness(tmp_path) as h:
        token = _mint_bridge_token(h.rt, h.proj_a)
        ok = await h.anon.get(h.artifact(f"{h.ids['main']}.zip?bridge={quote(token, safe='')}"))
        assert ok.status_code == 200, ok.text
        assert ok.content[:4] == b"PK\x03\x04"
        assert ok.headers["content-type"].startswith("application/zip")
        # 令牌绑定的项目上下文与登记行不一致 → 404（不泄露存在性）。
        cross = await h.anon.get(h.artifact(f"{h.ids['hidden']}.zip?bridge={quote(token, safe='')}"))
        assert cross.status_code == 404
        # 坏令牌：401（认证失败口径）；viewer 公开，与令牌无关。
        bad = await h.anon.get(h.artifact(f"{h.ids['main']}.zip?bridge=not-a-token"))
        assert bad.status_code == 401
        assert (await h.anon.get(h.viewer("index.html"))).status_code == 200
        # 会话 + 失效令牌：令牌验签失败回落会话鉴权，本项目登记 zip 照常 200。
        stale = await h.member.get(h.artifact(f"{h.ids['main']}.zip?bridge=not-a-token"))
        assert stale.status_code == 200 and stale.content[:4] == b"PK\x03\x04"


@pytest.mark.asyncio
async def test_trace_routes_require_active_plugin(tmp_path: Path) -> None:
    """插件未激活 / 未知 pid：zip 与 viewer 一律 404（WHTEST-1411：viewer 同一 fail-closed 闸门）。"""
    async with _harness(tmp_path) as h:
        _inject_active_host(h.rt, plugin_ids=["com.wharttest.other"])
        # WHTEST-1411：viewer 不再豁免——停用 / 卸载的插件连框架静态资源都不再提供。
        assert (await h.member.get(h.viewer("index.html"))).status_code == 404
        assert (await h.member.get(h.artifact(f"{h.ids['main']}.zip"))).status_code == 404
        _inject_active_host(h.rt)
        # 恢复 active：viewer 与 zip 同闸门恢复。
        assert (await h.member.get(h.viewer("index.html"))).status_code == 200
        unknown = "/api/v1/plugin-trace/com.unknown.plugin/viewer/index.html"
        # 未知 pid：数据目录不存在 → 404（viewer 与 zip 同口径）。
        assert (await h.member.get(unknown)).status_code == 404
        assert (await h.member.get("/api/v1/plugin-trace/com.unknown.plugin/artifact/art-main.zip")).status_code == 404


@pytest.mark.asyncio
async def test_whattest_1411_viewer_route_requires_active_plugin(tmp_path: Path) -> None:
    """WHTEST-1411 正反例：viewer 路由在插件 active 时 200、停用后 404，与会话无关。"""
    async with _harness(tmp_path) as h:
        # 正例：插件 active，未登录匿名请求也照常拿到静态资源（认证仍由中间件放行）。
        ok_anon = await h.anon.get(h.viewer("sw.bundle.js"))
        assert ok_anon.status_code == 200 and ok_anon.content == b"//service-worker"
        # 反例：宿主 entries 里没有本插件（停用 / 卸载 / 未安装同口径）→ 404，不泄露存在性。
        _inject_active_host(h.rt, plugin_ids=["com.wharttest.other"])
        assert (await h.anon.get(h.viewer("index.html"))).status_code == 404
        assert (await h.admin.get(h.viewer("assets/app.js"))).status_code == 404
        # 反例：host 未就绪（None）同样 fail-closed。
        stop = h.rt.host.stop
        h.rt.host = None
        assert (await h.admin.get(h.viewer("index.html"))).status_code == 404
        h.rt.host = SimpleNamespace(entries=[], stop=stop)
        assert (await h.admin.get(h.viewer("index.html"))).status_code == 404


@pytest.mark.asyncio
async def test_viewer_assets_serve_with_no_cache(tmp_path: Path) -> None:
    """viewer 静态资源：index 200 text/html、js 200，统一 no-cache。"""
    async with _harness(tmp_path) as h:
        index = await h.member.get(h.viewer("index.html"))
        assert index.status_code == 200 and index.headers["content-type"].startswith("text/html")
        assert index.headers["cache-control"] == "no-cache"
        js = await h.member.get(h.viewer("assets/app.js"))
        assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
        assert js.headers["cache-control"] == "no-cache"


@pytest.mark.asyncio
async def test_viewer_path_jail_fail_closed(tmp_path: Path) -> None:
    """path 严格 jail：软链逃逸、目录穿越、未收录后缀与 viewer 目录本身一律 404。"""
    async with _harness(tmp_path) as h:
        # 软链：viewer 目录内的 link.html 指向数据目录里的登记库文件（resolve 后越出 viewer 根）。
        assert (await h.member.get(h.viewer("link.html"))).status_code == 404
        # 目录穿越：无论客户端是否先做 URL 规整，都不能读到 viewer 目录之外的文件。
        assert (await h.member.get(h.viewer("..%2Fui_automation.sqlite3"))).status_code == 404
        assert (await h.member.get(h.viewer("../../../etc/passwd"))).status_code == 404
        # 未收录后缀（含 SW 拦截的 contexts 探测路径）与目录本身：404，不回目录列表。
        assert (await h.member.get(h.viewer("contexts"))).status_code == 404
        assert (await h.member.get(h.viewer("evila.exe"))).status_code == 404
        assert (await h.member.get(f"/api/v1/plugin-trace/{PLUGIN_ID}/viewer/")).status_code == 404


@pytest.mark.asyncio
async def test_trace_artifact_serves_registered_zip(tmp_path: Path) -> None:
    """登记 zip：200 + PK 头 + application/zip + 登记的下载名，绝不回显文件系统路径。"""
    async with _harness(tmp_path) as h:
        resp = await h.member.get(h.artifact(f"{h.ids['main']}.zip"))
        assert resp.status_code == 200, resp.text
        assert resp.content == TRACE_ZIP and resp.content[:4] == b"PK\x03\x04"
        assert resp.headers["content-type"].startswith("application/zip")
        disposition = resp.headers.get("content-disposition", "")
        assert "attachment" in disposition and "trace-UIC-0001-20260101-000000.zip" in disposition
        assert "/plugin-data" not in disposition and "artifacts/" not in disposition
        # 管理员全可见：项目 B 的登记 zip 同样可取（跨项目对照见下一条用例）。
        admin_resp = await h.admin.get(h.artifact(f"{h.ids['hidden']}.zip"))
        assert admin_resp.status_code == 200 and admin_resp.content[:4] == b"PK\x03\x04"


@pytest.mark.asyncio
async def test_trace_artifact_fail_closed(tmp_path: Path) -> None:
    """未登记 / 非 art- 前缀 / 非 zip 产物 / storage 非 file / 跨租户行一律 404。"""
    async with _harness(tmp_path) as h:
        for key in ("shot", "blob", "foreign"):
            assert (await h.admin.get(h.artifact(f"{h.ids[key]}.zip"))).status_code == 404, key
        assert (await h.admin.get(h.artifact("art-unregistered.zip"))).status_code == 404
        assert (await h.admin.get(h.artifact("not-an-art.zip"))).status_code == 404
        assert (await h.admin.get(h.artifact("art-main"))).status_code == 404


@pytest.mark.asyncio
async def test_trace_artifact_cross_project_404_for_non_member(tmp_path: Path) -> None:
    """跨项目：非成员用户读不可见项目的登记 zip 404；本项目的照常 200。"""
    async with _harness(tmp_path) as h:
        ok = await h.member.get(h.artifact(f"{h.ids['main']}.zip"))
        assert ok.status_code == 200, ok.text
        hidden = await h.member.get(h.artifact(f"{h.ids['hidden']}.zip"))
        assert hidden.status_code == 404
        # 404 文案沿用项目可见性判定（get_project），不泄露文件系统路径。
        assert "/plugin-data" not in hidden.text and "artifacts/" not in hidden.text
