"""节点环境初始化包库（离派发切片一）：上传 / 列表 / 删除 / 节点令牌分片下载。

权限口径：上传 / 删除 = node.package.manage（内置管理员具备；测试里另建不含该点的角色验证 403）；
列表随节点读面（NODE_LIST_READ）；下载只认节点令牌（Bearer，无会话态——节点机器没有登录态），
Range 分片 fail-closed（畸形一律 416），响应带 X-Wharttest-Sha256 供整包校验。
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_server import create_app

ADMIN_EMAIL = "admin@admin.com"
ADMIN_PWD = "123456"
USER_PWD = "EnvPkg#2026"

PAYLOAD = b"wharttest-env-package-content-0123456789"


def _client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _login(client: AsyncClient, email: str, password: str) -> None:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


async def _mint_register(app: Any, client: AsyncClient, anon: AsyncClient, label: str) -> str:
    """注册一个节点并返回其长期节点令牌（下载端点的鉴权主体）。"""
    minted = await client.post("/api/v1/nodes/tokens", json={"label": label, "scope": "private"})
    assert minted.status_code == 200, minted.text
    reg = await anon.post(
        "/api/v1/nodes/register",
        json={
            "registrationToken": minted.json()["registrationToken"],
            "name": label,
            "osName": "posix",
        },
    )
    assert reg.status_code == 200, reg.text
    return str(reg.json()["nodeToken"])


@pytest.mark.asyncio
async def test_package_library_upload_download_and_permissions(
    tmp_path: Any, monkeypatch: Any
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(database_url=":memory:", require_auth=True)
    await app.state.runtime.start()
    try:
        async with _client(app) as admin, _client(app) as viewer, _client(app) as anon:
            await _login(admin, ADMIN_EMAIL, ADMIN_PWD)
            # 只给节点读面 + exec 的角色：无 node.package.manage。
            role_resp = await admin.post(
                "/api/v1/roles",
                json={
                    "name": "pkg_viewer",
                    "code": "pkg_viewer",
                    "permissions": ["project.view", "node.exec"],
                    "assignable": True,
                },
            )
            assert role_resp.status_code == 200, role_resp.text
            invite = await admin.post(
                "/api/v1/users/invite",
                json={
                    "email": "pkg-viewer@example.com",
                    "displayName": "pkg_viewer",
                    "role": "pkg_viewer",
                    "initialPassword": USER_PWD,
                },
            )
            assert invite.status_code == 200, role_resp.text
            await _login(viewer, "pkg-viewer@example.com", USER_PWD)

            # 1. 无权限点不能上传 / 删除；列表随节点读面放行。
            denied = await viewer.post(
                "/api/v1/nodes/env-packages",
                files={"file": ("node.zip", PAYLOAD)},
                data={"component": "nodejs", "os": "linux", "arch": "amd64", "version": "22.13.1"},
            )
            assert denied.status_code == 403, denied.text
            listed = await viewer.get("/api/v1/nodes/env-packages")
            assert listed.status_code == 200, listed.text

            # 2. 词表校验：component / os / arch 必须取封闭集合。
            bad = await admin.post(
                "/api/v1/nodes/env-packages",
                files={"file": ("node.zip", PAYLOAD)},
                data={"component": "browser", "os": "android", "arch": "amd64", "version": "1"},
            )
            assert bad.status_code == 400 and bad.json()["code"] == "node_package_invalid"
            empty = await admin.post(
                "/api/v1/nodes/env-packages",
                files={"file": ("node.zip", PAYLOAD)},
                data={"component": "nodejs", "os": "linux", "arch": "amd64", "version": ""},
            )
            assert empty.status_code == 400

            # 3. 管理员上传：记录字段与 sha256 一致。
            upload = await admin.post(
                "/api/v1/nodes/env-packages",
                files={"file": ("node v22.tar.gz", PAYLOAD)},
                data={
                    "component": "nodejs",
                    "os": "linux",
                    "arch": "amd64",
                    "version": "22.13.1",
                    "note": "离线运行时",
                },
            )
            assert upload.status_code == 200, upload.text
            record = upload.json()
            assert (
                record["component"] == "nodejs"
                and record["os"] == "linux"
                and record["arch"] == "amd64"
            )
            assert record["sizeBytes"] == len(PAYLOAD)
            assert record["sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
            assert "storage_path" not in record and "storagePath" not in record
            # 文件名中的空格被安全化，防落盘路径拼接。
            assert " " not in record["filename"]

            listed = await admin.get("/api/v1/nodes/env-packages")
            assert listed.status_code == 200 and listed.json()["total"] == 1

            node_token = await _mint_register(app, admin, anon, "pkg-node")

            # 4. 节点令牌整包下载（无会话态）：字节与 sha 头一致。
            download = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": f"Bearer {node_token}"},
            )
            assert download.status_code == 200, download.text
            assert download.content == PAYLOAD
            assert download.headers["x-wharttest-sha256"] == hashlib.sha256(PAYLOAD).hexdigest()
            assert download.headers["accept-ranges"] == "bytes"

            # 5. Range 分片：中段 / 后缀 / 越界，节点侧断点续传依赖这一行为。
            mid = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": f"Bearer {node_token}", "Range": "bytes=2-5"},
            )
            assert mid.status_code == 206
            assert mid.content == PAYLOAD[2:6]
            assert mid.headers["content-range"] == f"bytes 2-5/{len(PAYLOAD)}"
            tail = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": f"Bearer {node_token}", "Range": "bytes=-3"},
            )
            assert tail.status_code == 206 and tail.content == PAYLOAD[-3:]
            bogus = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": f"Bearer {node_token}", "Range": "bytes=99999-"},
            )
            assert bogus.status_code == 416
            huge = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": f"Bearer {node_token}", "Range": "bytes=999999999999999999999999-"},
            )
            assert huge.status_code == 416, "超长数字段必须 416 而不是 500"
            noauth = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": "Bearer wht_node_wrong"},
            )
            assert noauth.status_code == 401

            # 6. 鉴权边界：错令牌 401；没登录的普通 GET 无令牌同样 401；未知包 404。
            bad_token = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": "Bearer wht_node_wrong"},
            )
            assert bad_token.status_code == 401
            no_token = await anon.get(f"/api/v1/nodes/env-package-files/{record['id']}/download")
            assert no_token.status_code == 401
            missing = await anon.get(
                "/api/v1/nodes/env-package-files/nepkg_nonexistent/download",
                headers={"Authorization": f"Bearer {node_token}"},
            )
            assert missing.status_code == 404

            # 7. 删除：无点 403；有点删掉后文件与登记一起消失。
            deny_delete = await viewer.delete(f"/api/v1/nodes/env-packages/{record['id']}")
            assert deny_delete.status_code == 403
            removed = await admin.delete(f"/api/v1/nodes/env-packages/{record['id']}")
            assert removed.status_code == 200, removed.text
            gone = await anon.get(
                f"/api/v1/nodes/env-package-files/{record['id']}/download",
                headers={"Authorization": f"Bearer {node_token}"},
            )
            assert gone.status_code == 404
            pkg_dir = tmp_path / "storage" / "node-env-packages" / "files"
            assert not any(pkg_dir.glob(f"{record['id']}__*")) if pkg_dir.exists() else True
    finally:
        await app.state.runtime.stop()
