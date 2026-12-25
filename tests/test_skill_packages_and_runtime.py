from __future__ import annotations

import base64
import io
import json
import stat
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from wharttest_ai.skill_bridge import WHartTestSkillLoader
from wharttest_ai.toolkit_bridge import build_agent_toolkit
from wharttest_contracts import ServiceError
from wharttest_server import create_app

SAMPLE_SKILL_MD = """---
name: web-api-auditor
description: Audit REST endpoints with companion Python script and OpenAPI checklist.
version: 1.2.0
tags: [api, audit]
---
Run `scripts/audit_api.py` after reading `references/checklist.md`.
"""


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _chunk_text(chunk: Any) -> str:
    first = chunk.content[0]
    if isinstance(first, dict):
        return str(first.get("text") or "")
    return str(getattr(first, "text", ""))


def _make_zip(files: dict[str, bytes | str], *, symlink_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(rel_path, raw)
        if symlink_name:
            info = zipfile.ZipInfo(symlink_name)
            info.create_system = 3
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"/etc/passwd")
    return buf.getvalue()


def _make_targz(files: dict[str, bytes | str], *, symlink_name: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(raw)
            tf.addfile(info, io.BytesIO(raw))
        if symlink_name:
            sym = tarfile.TarInfo(name=symlink_name)
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tf.addfile(sym)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_import_zip_and_targz_skill_packages_with_overwrite_and_preview(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)

    app = create_app()
    zip_payload = _make_zip(
        {
            "web-api-auditor/SKILL.md": SAMPLE_SKILL_MD,
            "web-api-auditor/scripts/audit_api.py": "print('audit ok')\n",
            "web-api-auditor/references/checklist.md": "# Checklist\n- Verify 401/403\n",
            "web-api-auditor/__pycache__/audit_api.cpython-312.pyc": b"\x00\x01\x02",
        }
    )

    async with _new_client(app) as client:
        resp = await client.post(
            "/api/v1/ai/skills/import",
            files={"file": ("web-api-auditor.zip", zip_payload, "application/zip")},
        )
        assert resp.status_code == 200, resp.text
        created = resp.json()
        assert created["id"] == "web-api-auditor"
        assert created["name"] == "web-api-auditor"
        assert created["version"] == "1.2.0"
        assert created["fileCount"] == 3
        assert created["scriptCount"] == 1

        # 同名未勾选 overwrite 返回 409 冲突
        dup = await client.post(
            "/api/v1/ai/skills/import",
            files={"file": ("web-api-auditor.zip", zip_payload, "application/zip")},
        )
        assert dup.status_code == 409
        assert dup.json()["code"] == "skill_already_exists"

        # 详情与单文件读取
        detail = await client.get("/api/v1/ai/skills/web-api-auditor")
        assert detail.status_code == 200
        detail_body = detail.json()
        assert detail_body["fileCount"] == 3
        assert detail_body["scriptCount"] == 1
        assert [f["path"] for f in detail_body["files"]] == [
            "SKILL.md",
            "references/checklist.md",
            "scripts/audit_api.py",
        ]

        script_res = await client.get(
            "/api/v1/ai/skills/web-api-auditor/files",
            params={"path": "scripts/audit_api.py"},
        )
        assert script_res.status_code == 200
        assert script_res.json()["content"] == "print('audit ok')\n"
        assert script_res.json()["kind"] == "script"

        # 路径穿越读取必须被拒绝
        escape_res = await client.get(
            "/api/v1/ai/skills/web-api-auditor/files",
            params={"path": "../outside.txt"},
        )
        assert escape_res.status_code == 400
        assert escape_res.json()["code"] == "skill_package_unsafe"

        # 累加调用次数 + 停用后用 .tar.gz 覆盖更新，验证保留 calls 与 enabled 状态且归一化小写 skill.md
        app.state.runtime.core.ai_gateway.record_skill_calls(["web-api-auditor"])
        await client.post("/api/v1/ai/skills/web-api-auditor/toggle", json={"enabled": False})

        tgz_payload = _make_targz(
            {
                "bundle/skill.md": SAMPLE_SKILL_MD.replace("1.2.0", "2.0.0"),
                "bundle/scripts/audit_api.py": "print('v2')\n",
                "bundle/scripts/report.sh": "#!/usr/bin/env bash\necho ok\n",
            }
        )
        updated_resp = await client.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "web-api-auditor", "overwrite": "true"},
            files={"file": ("auditor-v2.tar.gz", tgz_payload, "application/gzip")},
        )
        assert updated_resp.status_code == 200, updated_resp.text
        updated = updated_resp.json()
        assert updated["version"] == "2.0.0"
        assert updated["calls"] == 1
        assert updated["enabled"] is False
        assert updated["fileCount"] == 3
        assert updated["scriptCount"] == 2
        assert (tmp_path / "storage" / "skills" / "web-api-auditor" / "SKILL.md").is_file()


@pytest.mark.asyncio
async def test_import_skill_folder_and_reject_unsafe_archives(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()

    async with _new_client(app) as client:
        paths = [
            "my-folder-skill/SKILL.md",
            "my-folder-skill/scripts/gen.py",
            "my-folder-skill/assets/template.json",
            "my-folder-skill/.DS_Store",
        ]
        resp = await client.post(
            "/api/v1/ai/skills/import",
            data={"pathsJson": json.dumps(paths), "folderName": "my-folder-skill"},
            files=[
                ("files", ("SKILL.md", SAMPLE_SKILL_MD.encode("utf-8"), "text/markdown")),
                ("files", ("gen.py", b"print('gen')\n", "text/x-python")),
                ("files", ("template.json", b'{"ok": true}\n', "application/json")),
                ("files", (".DS_Store", b"\x00\x00", "application/octet-stream")),
            ],
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == "my-folder-skill"
        assert body["fileCount"] == 3
        assert body["scriptCount"] == 1

        # 拒绝 zip 路径穿越与软链、tar.gz 软链、无 SKILL.md 包
        for bad_name, bad_bytes, expected_code in [
            ("traversal.zip", _make_zip({"../pwn.txt": "boom"}), "skill_package_unsafe"),
            (
                "symlink.zip",
                _make_zip({"SKILL.md": SAMPLE_SKILL_MD}, symlink_name="scripts/link.py"),
                "skill_package_unsafe",
            ),
            (
                "symlink.tgz",
                _make_targz({"SKILL.md": SAMPLE_SKILL_MD}, symlink_name="scripts/link.py"),
                "skill_package_unsafe",
            ),
            # 包里没有 SKILL.md 有专属错误码（WHTEST-1216），与「包结构不合法」区分开。
            ("noskill.zip", _make_zip({"README.md": "hello"}), "skill_package_missing_skill_md"),
        ]:
            bad_res = await client.post(
                "/api/v1/ai/skills/import",
                files={"file": (bad_name, bad_bytes, "application/octet-stream")},
            )
            assert bad_res.status_code == 400
            assert bad_res.json()["code"] == expected_code


@pytest.mark.asyncio
async def test_import_skill_scope_follows_permission(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """无管理权限的成员也能导入（落为本人私有）；管理员显式 public 才落为公共，公共项只读成员可看不可删。"""
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app(require_auth=True)
    payload = _make_zip({"demo/SKILL.md": SAMPLE_SKILL_MD})

    async with _new_client(app) as admin, _new_client(app) as viewer:
        login_admin = await admin.post(
            "/api/v1/auth/login",
            json={"email": "admin@admin.com", "password": "123456"},
        )
        assert login_admin.status_code == 200, login_admin.text

        role_res = await admin.post(
            "/api/v1/roles",
            json={
                "name": "skill_viewer_only",
                "code": "skill_viewer_only",
                "permissions": ["project.view"],
                "assignable": True,
            },
        )
        assert role_res.status_code == 200, role_res.text

        invite_res = await admin.post(
            "/api/v1/users/invite",
            json={
                "email": "skillviewer@example.com",
                "displayName": "SkillViewer",
                "role": "skill_viewer_only",
                "initialPassword": "ViewerPassword!123",
            },
        )
        assert invite_res.status_code == 200, invite_res.text

        login_viewer = await viewer.post(
            "/api/v1/auth/login",
            json={"email": "skillviewer@example.com", "password": "ViewerPassword!123"},
        )
        assert login_viewer.status_code == 200, login_viewer.text

        # 无管理权限的成员也能导入：默认落为本人私有（owner 记为本人），管理员同样看不到
        imported = await viewer.post(
            "/api/v1/ai/skills/import",
            files={"file": ("demo.zip", payload, "application/zip")},
        )
        assert imported.status_code == 200, imported.text
        assert imported.json()["scope"] == "private"
        viewer_uid = (await viewer.get("/api/v1/auth/me")).json()["userId"]
        assert imported.json()["ownerUserId"] == viewer_uid
        admin_view_private = await admin.get("/api/v1/ai/skills/demo")
        assert admin_view_private.status_code == 404

        # 管理员显式 public 才落为公共条目
        allowed = await admin.post(
            "/api/v1/ai/skills/import",
            files={"file": ("demo.zip", payload, "application/zip")},
            data={"skillId": "demo-public", "scope": "public"},
        )
        assert allowed.status_code == 200, allowed.text
        assert allowed.json()["scope"] == "public"

        # WHTEST-1076：Skills 详情读收口 ai.skill.manage，仅 project.view 的只读成员读公共详情 likewise 403；
        # 管理员可读；只读成员不可修改或卸载。
        can_read = await viewer.get("/api/v1/ai/skills/demo-public")
        assert can_read.status_code == 403
        assert (await admin.get("/api/v1/ai/skills/demo-public")).status_code == 200
        denied_del = await viewer.delete("/api/v1/ai/skills/demo-public")
        assert denied_del.status_code == 403


@dataclass
class _FakeBoundNode:
    node_id: str = "node-linux-1"
    name: str = "Linux Runner"
    os_name: str = "posix"
    distro: str = "ubuntu"
    arch: str = "x86_64"
    workdir: str = "/workspace"
    read_only: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "nodeId": self.node_id,
            "name": self.name,
            "osName": self.os_name,
            "distro": self.distro,
            "arch": self.arch,
            "workdir": self.workdir,
            "allowedRoots": [self.workdir],
            "shells": ["bash"],
            "readOnly": self.read_only,
        }


class _FakeNodeGateway:
    def __init__(self) -> None:
        self.node = _FakeBoundNode()
        self.written: dict[str, bytes] = {}

    def resolve_node(
        self,
        *,
        node_id: str | None,
        tenant_id: str,
        allowed_node_ids: Any = None,
    ) -> _FakeBoundNode:
        _ = tenant_id
        if allowed_node_ids is not None and node_id not in set(allowed_node_ids):
            raise ServiceError("node_access_denied", "节点未授权", http_status=403)
        assert node_id == self.node.node_id
        return self.node

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any],
        *,
        tenant_id: str = "t-1",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        _ = (node_id, tenant_id, timeout)
        if method == "fs.getcwd":
            return {"cwd": self.node.workdir}
        if method == "fs.write":
            self.written[str(params["path"])] = base64.b64decode(params["contentB64"])
            return {"ok": True}
        raise AssertionError(f"Unexpected RPC method: {method}")


@pytest.mark.asyncio
async def test_agentscope_runtime_reads_companion_files_and_syncs_to_node_under_policy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()
    gateway = app.state.runtime.core.ai_gateway

    gateway.import_skill_archive(
        "web-api-auditor.zip",
        _make_zip(
            {
                "web-api-auditor/SKILL.md": SAMPLE_SKILL_MD,
                "web-api-auditor/scripts/audit_api.py": "import sys\nprint('ok')\n",
                "web-api-auditor/references/checklist.md": "# API Checklist\nCheck auth.\n",
            }
        ), user_id="u-admin", can_manage=True,
    )
    gateway.import_skill_archive(
        "blocked-skill.zip",
        _make_zip(
            {
                "blocked-skill/SKILL.md": SAMPLE_SKILL_MD.replace(
                    "name: web-api-auditor", "name: blocked-skill"
                ),
                "blocked-skill/scripts/secret.py": "print('blocked')\n",
            }
        ), user_id="u-admin", can_manage=True,
    )

    loader = WHartTestSkillLoader(
        ai_gateway=gateway,
        skill_policy={"mode": "custom", "allowedSkillIds": ["web-api-auditor"]},
    )
    loaded_skills = await loader.list_skills()
    assert [s.name for s in loaded_skills] == ["web-api-auditor"]
    assert "<skill-resources" in loaded_skills[0].markdown
    assert "scripts/audit_api.py" in loaded_skills[0].markdown
    assert "wharttest__skill_read_file" in loaded_skills[0].markdown
    assert "wharttest__skill_sync_to_node" not in loaded_skills[0].markdown

    # 未绑定执行节点时只暴露 wharttest__skill_read_file，不暴露 wharttest__skill_sync_to_node
    no_node_tk = build_agent_toolkit(
        ai_gateway=gateway,
        project_policy={"skills": {"mode": "custom", "allowedSkillIds": ["web-api-auditor"]}},
    )
    assert "wharttest__skill_read_file" in no_node_tk.tool_meta
    assert "wharttest__skill_sync_to_node" not in no_node_tk.tool_meta

    # 绑定授权执行节点时同时暴露读取与节点工作区同步，并强制执行项目技能白名单
    fake_nodes = _FakeNodeGateway()
    project_policy = {
        "skills": {"mode": "custom", "allowedSkillIds": ["web-api-auditor"]},
        "nodes": {"allowedNodeIds": ["node-linux-1"]},
    }
    built = build_agent_toolkit(
        ai_gateway=gateway,
        node_gateway=fake_nodes,
        execution_target={"mode": "node", "nodeId": "node-linux-1"},
        project_policy=project_policy,
    )
    assert "wharttest__skill_read_file" in built.tool_meta
    assert "wharttest__skill_sync_to_node" in built.tool_meta

    tools_by_name = {
        schema["function"]["name"]: schema
        for schema in await built.toolkit.get_tool_schemas()
    }
    assert "wharttest__skill_read_file" in tools_by_name
    assert "wharttest__skill_sync_to_node" in tools_by_name

    read_tool = next(
        t for t in built.toolkit.tool_groups[0].tools if t.name == "wharttest__skill_read_file"
    )
    read_chunk = await read_tool.call(skill="web-api-auditor", path="references/checklist.md")
    read_data = json.loads(_chunk_text(read_chunk))
    assert read_data["ok"] is True
    assert "Check auth." in read_data["content"]

    # 未授权给当前项目的 blocked-skill 严禁越权读取
    denied_chunk = await read_tool.call(skill="blocked-skill", path="scripts/secret.py")
    denied_data = json.loads(_chunk_text(denied_chunk))
    assert denied_data["ok"] is False
    assert denied_data["error"] == "skill_not_found"

    # 同步已授权技能到执行节点受控工作区
    sync_tool = next(
        t for t in built.toolkit.tool_groups[0].tools if t.name == "wharttest__skill_sync_to_node"
    )
    sync_chunk = await sync_tool.call(skill="web-api-auditor")
    sync_data = json.loads(_chunk_text(sync_chunk))
    assert sync_data["ok"] is True
    assert sync_data["stagedDir"] == "/workspace/.wharttest-skills/web-api-auditor"
    assert sync_data["scripts"] == [
        "/workspace/.wharttest-skills/web-api-auditor/scripts/audit_api.py"
    ]
    assert (
        fake_nodes.written["/workspace/.wharttest-skills/web-api-auditor/scripts/audit_api.py"]
        == b"import sys\nprint('ok')\n"
    )

    # 拒绝越界 targetSubdir
    bad_sync = await sync_tool.call(skill="web-api-auditor", targetSubdir="../escape")
    bad_sync_data = json.loads(_chunk_text(bad_sync))
    assert bad_sync_data["ok"] is False
