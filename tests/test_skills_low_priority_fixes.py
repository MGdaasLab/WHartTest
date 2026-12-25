"""Skills 低优先级缺陷回归测试（WHTEST-561 / WHTEST-560 / WHTEST-559）。

- WHTEST-561：`/api/v1/ai/skills/` 下单段静态子路由（`store`、`import`）登记为保留技能 ID，创建或导入返回 400
  `invalid_skill_id`；真实路由表静态段全覆盖断言；同时提供 `GET /api/v1/ai/skills/{skill_id}/detail` 无遮蔽读取。
- WHTEST-560：文件夹 multipart 上传显式传入 `max_files=MAX_SKILL_PACKAGE_FILES + 10`，支持 >1000（最高 2000）个文件导入，
  超过 2000（含 2001 及 >2010 触发 MultiPartException）均返回明确 400 `skill_package_too_many_files`。
- WHTEST-559：`_append_companion_manifest` 增加 `allow_node_sync: bool`，仅在当前会话实际注册并允许调用
  `wharttest__skill_sync_to_node` 时才引导调用该工具。
"""

from __future__ import annotations

import base64
import io
import json
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from agentscope.state import AgentState
from httpx import ASGITransport, AsyncClient
from wharttest_ai.skill_bridge import WHartTestSkillLoader, _append_companion_manifest
from wharttest_ai.toolkit_bridge import build_agent_toolkit
from wharttest_contracts import ServiceError
from wharttest_server import create_app
from wharttest_services.skill_packages import MAX_SKILL_PACKAGE_FILES
from wharttest_services.skillhub import RESERVED_SKILL_IDS, SkillHubClient

SKILLS_PREFIX = "/api/v1/ai/skills/"

SAMPLE_SKILL_MD = """---
name: api-check-runner
description: Run API contract checks with companion scripts and reference docs.
version: 1.0.0
tags: [api, check]
---
Read `references/spec.md` and run `scripts/check.py` when needed.
"""


def _new_client(app: Any) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _make_zip(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel_path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            zf.writestr(rel_path, raw)
    return buf.getvalue()


def _chunk_text(chunk: Any) -> str:
    first = chunk.content[0]
    if isinstance(first, dict):
        return str(first.get("text") or "")
    return str(getattr(first, "text", ""))


def _iter_routes(routes: Iterable[Any]) -> Iterator[Any]:
    """递归展开 FastAPI `app.routes`（兼容惰性 `_IncludedRouter` 与 `Mount`）。"""
    for route in routes:
        if isinstance(getattr(route, "path", None), str):
            yield route
            continue
        candidates = getattr(route, "effective_candidates", None)
        nested = [getattr(c, "route", c) for c in candidates()] if callable(candidates) else []
        yield from _iter_routes(nested or list(getattr(route, "routes", None) or []))


def _static_skill_segments(app: Any) -> set[str]:
    """提取 `/api/v1/ai/skills/` 下恰好一段、不含参数的静态路径段。"""
    segments: set[str] = set()
    for route in _iter_routes(app.routes):
        path = getattr(route, "path", "") or ""
        if not path.startswith(SKILLS_PREFIX):
            continue
        rest = path[len(SKILLS_PREFIX) :]
        if not rest or "/" in rest or "{" in rest:
            continue
        segments.add(rest.lower())
    return segments


# ---------------------------------------------------------------------------
# WHTEST-561：保留技能 ID 与无遮蔽详情路由
# ---------------------------------------------------------------------------
def test_whtest_561_every_static_skill_segment_is_reserved() -> None:
    app = create_app(require_auth=True)
    expanded = {getattr(route, "path", None) for route in _iter_routes(app.routes)}
    assert "/api/v1/ai/skills/store" in expanded
    assert "/api/v1/ai/skills/import" in expanded
    assert "/api/v1/ai/skills/{skill_id}/detail" in expanded

    segments = _static_skill_segments(app)
    assert segments >= {"store", "import"}
    assert "{skill_id}" not in segments
    assert isinstance(RESERVED_SKILL_IDS, frozenset)
    assert RESERVED_SKILL_IDS >= segments


@pytest.mark.asyncio
async def test_whtest_561_reserved_skill_ids_rejected_and_detail_route_unshadowed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.delenv("WHARTTEST_SKILLHUB_TOKEN", raising=False)

    app = create_app()
    gateway = app.state.runtime.core.ai_gateway

    def _mock_hub_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/skills":
            return httpx.Response(200, json={"items": []})
        if request.url.path == "/api/v1/namespaces":
            return httpx.Response(200, json={"items": []})
        return httpx.Response(404, json={"msg": "not found"})

    monkeypatch.setattr(
        gateway,
        "_skillhub",
        lambda: SkillHubClient(
            base_url="https://hub.example",
            token="",
            transport=httpx.MockTransport(_mock_hub_handler),
        ),
    )

    async with _new_client(app) as client:
        # 1. POST /api/v1/ai/skills 拒绝保留字（含大小写变体）
        for reserved in ("store", "Store", "STORE", "import", "Import"):
            resp = await client.post(
                "/api/v1/ai/skills",
                json={"id": reserved, "name": "Reserved Skill", "instructions": "Do work."},
            )
            assert resp.status_code == 400, f"expected 400 for {reserved!r}, got {resp.text}"
            assert resp.json()["code"] == "invalid_skill_id"

        # 2. POST /api/v1/ai/skills/import 显式传保留 skillId 被拒绝
        valid_zip = _make_zip({"demo/SKILL.md": SAMPLE_SKILL_MD})
        for reserved in ("store", "import"):
            imp_explicit = await client.post(
                "/api/v1/ai/skills/import",
                data={"skillId": reserved},
                files={"file": ("demo.zip", valid_zip, "application/zip")},
            )
            assert imp_explicit.status_code == 400
            assert imp_explicit.json()["code"] == "invalid_skill_id"

        # 3. 压缩包文件名或文件夹名自动推导命中保留字时同样返回 400 invalid_skill_id
        reserved_md = SAMPLE_SKILL_MD.replace("name: api-check-runner", "name: store")
        imp_derived_zip = await client.post(
            "/api/v1/ai/skills/import",
            files={"file": ("store.zip", _make_zip({"SKILL.md": reserved_md}), "application/zip")},
        )
        assert imp_derived_zip.status_code == 400
        assert imp_derived_zip.json()["code"] == "invalid_skill_id"

        imp_derived_folder = await client.post(
            "/api/v1/ai/skills/import",
            data={"pathsJson": json.dumps(["store/SKILL.md"]), "folderName": "store"},
            files=[("files", ("SKILL.md", reserved_md.encode("utf-8"), "text/markdown"))],
        )
        assert imp_derived_folder.status_code == 400
        assert imp_derived_folder.json()["code"] == "invalid_skill_id"

        # 4. 上传 store.zip 但显式指定非保留 skillId，以及带命名空间前缀的 store--helper 均正常成功
        imp_override = await client.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "store-custom"},
            files={"file": ("store.zip", _make_zip({"SKILL.md": reserved_md}), "application/zip")},
        )
        assert imp_override.status_code == 200, imp_override.text
        assert imp_override.json()["id"] == "store-custom"

        ns_resp = await client.post(
            "/api/v1/ai/skills",
            json={"id": "store--helper", "name": "Store Helper", "instructions": "Check catalog."},
        )
        assert ns_resp.status_code == 200, ns_resp.text

        # 5. /{skill_id} 与 /{skill_id}/detail 均可读取详情，/store 仍正常返回市场目录
        d1 = await client.get("/api/v1/ai/skills/store--helper")
        d2 = await client.get("/api/v1/ai/skills/store--helper/detail")
        assert d1.status_code == 200 and d2.status_code == 200
        assert d1.json()["id"] == "store--helper"
        assert d2.json()["id"] == "store--helper"
        assert isinstance(d2.json()["files"], list)

        market = await client.get("/api/v1/ai/skills/store")
        assert market.status_code == 200
        assert "categories" in market.json() and "items" in market.json()

        # 6. 即便历史快照遗留 id="store" 记录，仍可通过无遮蔽的 /store/detail 正常读取技能详情
        legacy_dir = tmp_path / "storage" / "skills" / "legacy-store"
        legacy_dir.mkdir(parents=True, exist_ok=True)
        (legacy_dir / "SKILL.md").write_text(SAMPLE_SKILL_MD, encoding="utf-8")
        gateway._skills["store"] = {
            "id": "store",
            "name": "Legacy Store Skill",
            "category": "other",
            "version": "1.0.0",
            "enabled": True,
            "description": "legacy",
            "tags": ["legacy"],
            "calls": 0,
            "source": "local",
            "packageName": "legacy-store",
            "path": str(legacy_dir),
        }
        legacy_detail = await client.get("/api/v1/ai/skills/store/detail")
        assert legacy_detail.status_code == 200
        assert legacy_detail.json()["id"] == "store"
        assert [f["path"] for f in legacy_detail.json()["files"]] == ["SKILL.md"]


# ---------------------------------------------------------------------------
# WHTEST-560：文件夹 multipart 上传上限对齐 2000 并返回明确超限错误码
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_whtest_560_folder_import_supports_over_1000_files_and_reports_too_many_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()

    assert MAX_SKILL_PACKAGE_FILES == 2000

    async with _new_client(app) as client:
        # 1. 上传 1005 个文件（超过 Starlette 默认 max_files=1000，低于 2000 上限）应成功导入
        ok_count = 1005
        ok_paths = ["large-folder-skill/SKILL.md"] + [
            f"large-folder-skill/scripts/step_{idx:04d}.py" for idx in range(1, ok_count)
        ]
        ok_files = [("files", ("SKILL.md", SAMPLE_SKILL_MD.encode("utf-8"), "text/markdown"))] + [
            ("files", (f"step_{idx:04d}.py", b"x = 1\n", "text/x-python"))
            for idx in range(1, ok_count)
        ]
        ok_resp = await client.post(
            "/api/v1/ai/skills/import",
            data={"pathsJson": json.dumps(ok_paths), "folderName": "large-folder-skill"},
            files=ok_files,
        )
        assert ok_resp.status_code == 200, ok_resp.text
        ok_body = ok_resp.json()
        assert ok_body["id"] == "large-folder-skill"
        assert ok_body["fileCount"] == ok_count
        assert ok_body["scriptCount"] == ok_count - 1

        # 2. 上传 2001 个文件（落在 MAX_SKILL_PACKAGE_FILES < N <= MAX_SKILL_PACKAGE_FILES + 10 区间）
        over_2001_count = MAX_SKILL_PACKAGE_FILES + 1
        over_2001_paths = ["over-2001/SKILL.md"] + [
            f"over-2001/assets/f_{idx:04d}.txt" for idx in range(1, over_2001_count)
        ]
        over_2001_files = [
            ("files", ("SKILL.md", SAMPLE_SKILL_MD.encode("utf-8"), "text/markdown"))
        ] + [
            ("files", (f"f_{idx:04d}.txt", b"a", "text/plain"))
            for idx in range(1, over_2001_count)
        ]
        resp_2001 = await client.post(
            "/api/v1/ai/skills/import",
            data={"pathsJson": json.dumps(over_2001_paths), "folderName": "over-2001"},
            files=over_2001_files,
        )
        assert resp_2001.status_code == 400
        assert resp_2001.json()["code"] == "skill_package_too_many_files"

        # 3. 上传 2015 个文件（超过 max_files=MAX_SKILL_PACKAGE_FILES + 10，触发 MultiPartException）
        over_2015_count = MAX_SKILL_PACKAGE_FILES + 15
        over_2015_files = [
            ("files", (f"f_{idx:04d}.txt", b"a", "text/plain")) for idx in range(over_2015_count)
        ]
        resp_2015 = await client.post(
            "/api/v1/ai/skills/import",
            data={"folderName": "over-2015"},
            files=over_2015_files,
        )
        assert resp_2015.status_code == 400
        assert resp_2015.json()["code"] == "skill_package_too_many_files"

        # 4. 真正畸形的 multipart 请求（缺失 boundary）仍返回 400 invalid_request_body
        malformed = await client.post(
            "/api/v1/ai/skills/import",
            content=b"--broken-multipart-payload",
            headers={"content-type": "multipart/form-data"},
        )
        assert malformed.status_code == 400
        assert malformed.json()["code"] == "invalid_request_body"


# ---------------------------------------------------------------------------
# WHTEST-559：资源清单按当前会话节点同步工具注册态条件引导
# ---------------------------------------------------------------------------
@dataclass
class _StubBoundNode:
    node_id: str = "node-1"
    name: str = "Stub Node"
    os_name: str = "posix"
    distro: str = "ubuntu"
    arch: str = "x86_64"
    read_only: bool = False
    workdir: str = "/workspace"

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


class _StubNodeGateway:
    def __init__(self, *, read_only: bool = False) -> None:
        self.node = _StubBoundNode(read_only=read_only)

    def resolve_node(
        self,
        *,
        node_id: str | None,
        tenant_id: str,
        allowed_node_ids: Any = None,
    ) -> _StubBoundNode:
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
        _ = (node_id, params, tenant_id, timeout)
        if method == "fs.getcwd":
            return {"cwd": self.node.workdir}
        if method == "fs.write":
            return {"ok": True, "size": len(base64.b64decode(params["contentB64"]))}
        raise AssertionError(f"Unexpected RPC method: {method}")


def test_whtest_559_append_companion_manifest_parameter_controls_sync_guidance() -> None:
    companions = [
        ("references/spec.md", "reference", 128),
        ("scripts/check.py", "script", 64),
    ]
    without_sync = _append_companion_manifest(
        "Follow instructions.",
        skill_id="api-check-runner",
        skill_name="api-check-runner",
        companions=companions,
        allow_node_sync=False,
    )
    assert "<skill-resources" in without_sync
    assert "wharttest__skill_read_file" in without_sync
    assert "wharttest__skill_sync_to_node" not in without_sync

    with_sync = _append_companion_manifest(
        "Follow instructions.",
        skill_id="api-check-runner",
        skill_name="api-check-runner",
        companions=companions,
        allow_node_sync=True,
    )
    assert "wharttest__skill_read_file" in with_sync
    assert "wharttest__skill_sync_to_node" in with_sync


@pytest.mark.asyncio
async def test_whtest_559_skill_viewer_only_emits_sync_hint_when_sync_tool_registered(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    app = create_app()
    gateway = app.state.runtime.core.ai_gateway

    gateway.import_skill_archive(
        "api-check-runner.zip",
        _make_zip(
            {
                "api-check-runner/SKILL.md": SAMPLE_SKILL_MD,
                "api-check-runner/scripts/check.py": "print('check')\n",
                "api-check-runner/references/spec.md": "# Spec\n",
            }
        ), user_id="u-admin", can_manage=True,
    )
    policy = {
        "skills": {"mode": "custom", "allowedSkillIds": ["api-check-runner"]},
        "nodes": {"allowedNodeIds": ["node-1"]},
    }

    async def _invoke_skill_viewer(built_tk: Any) -> str:
        viewer_tool = built_tk.toolkit.builtin_skill_viewer.tool
        state = AgentState()
        res = await viewer_tool(skill="api-check-runner", _agent_state=state)
        if hasattr(res, "__aiter__"):
            chunks = [chunk async for chunk in res]
            return _chunk_text(chunks[-1])
        return _chunk_text(res)

    # 1. 未绑定执行节点：不注册 sync 工具，Skill 清单不包含 wharttest__skill_sync_to_node
    tk_unbound = build_agent_toolkit(ai_gateway=gateway, project_policy=policy)
    assert "wharttest__skill_sync_to_node" not in tk_unbound.tool_meta
    md_unbound = await _invoke_skill_viewer(tk_unbound)
    assert "wharttest__skill_read_file" in md_unbound
    assert "wharttest__skill_sync_to_node" not in md_unbound

    # 2. 绑定只读执行节点（node.readOnly=True）：不注册 sync 工具，清单不包含引导
    tk_ro_node = build_agent_toolkit(
        ai_gateway=gateway,
        node_gateway=_StubNodeGateway(read_only=True),
        execution_target={"mode": "node", "nodeId": "node-1"},
        project_policy=policy,
    )
    assert "wharttest__skill_sync_to_node" not in tk_ro_node.tool_meta
    md_ro_node = await _invoke_skill_viewer(tk_ro_node)
    assert "wharttest__skill_read_file" in md_ro_node
    assert "wharttest__skill_sync_to_node" not in md_ro_node

    # 3. 会话级只读执行（read_only_execution=True）：不注册 sync 工具，清单不包含引导
    tk_ro_exec = build_agent_toolkit(
        ai_gateway=gateway,
        node_gateway=_StubNodeGateway(read_only=False),
        execution_target={"mode": "node", "nodeId": "node-1"},
        project_policy=policy,
        read_only_execution=True,
    )
    assert "wharttest__skill_sync_to_node" not in tk_ro_exec.tool_meta
    md_ro_exec = await _invoke_skill_viewer(tk_ro_exec)
    assert "wharttest__skill_sync_to_node" not in md_ro_exec

    # 4. 绑定可写执行节点且具备权限：注册 sync 工具，清单包含 wharttest__skill_sync_to_node 引导
    tk_writable = build_agent_toolkit(
        ai_gateway=gateway,
        node_gateway=_StubNodeGateway(read_only=False),
        execution_target={"mode": "node", "nodeId": "node-1"},
        project_policy=policy,
    )
    assert "wharttest__skill_sync_to_node" in tk_writable.tool_meta
    assert tk_writable.skill_loader is not None
    assert "wharttest__skill_sync_to_node" in (await tk_writable.skill_loader.list_skills())[0].markdown
    md_writable = await _invoke_skill_viewer(tk_writable)
    assert "wharttest__skill_read_file" in md_writable
    assert "wharttest__skill_sync_to_node" in md_writable

    # 5. 绑定可写节点但会话 allowed_tools 过滤掉了 sync 工具：SkillViewer 同样不引导调用该工具
    tk_filtered = build_agent_toolkit(
        ai_gateway=gateway,
        node_gateway=_StubNodeGateway(read_only=False),
        execution_target={"mode": "node", "nodeId": "node-1"},
        project_policy=policy,
        allowed_tools=["wharttest__skill_read_file"],
    )
    assert "wharttest__skill_sync_to_node" not in tk_filtered.tool_meta
    md_filtered = await _invoke_skill_viewer(tk_filtered)
    assert "wharttest__skill_read_file" in md_filtered
    assert "wharttest__skill_sync_to_node" not in md_filtered

    # 6. 直接实例化 WHartTestSkillLoader 默认 allow_node_sync=False，显式传 True 时开启
    standalone_default = WHartTestSkillLoader(ai_gateway=gateway)
    assert "wharttest__skill_sync_to_node" not in (await standalone_default.list_skills())[0].markdown
    standalone_enabled = WHartTestSkillLoader(ai_gateway=gateway, allow_node_sync=True)
    assert "wharttest__skill_sync_to_node" in (await standalone_enabled.list_skills())[0].markdown
