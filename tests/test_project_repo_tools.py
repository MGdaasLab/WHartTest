"""项目代码仓库只读 AI 工具与纯 HTTP Git 协议 tree/file 拉取测试（全离线 httpx.MockTransport）。"""

from __future__ import annotations

import asyncio
import hashlib
import struct
import zlib
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from wharttest_ai import (
    PROJECT_REPO_READ_FILE_TOOL_NAME,
    PROJECT_REPO_TREE_TOOL_NAME,
    PROJECT_REPOS_LIST_TOOL_NAME,
    get_platform_tool,
)
from wharttest_ai.sop import SOP_PROMPT_MAX_CHARS, build_sop_reference_prompt
from wharttest_server.app import create_app
from wharttest_services import git_refs
from wharttest_services.sops import BUILTIN_FULL_TEST_SOP_ID, builtin_sop_records

from tests.test_git_refs import (
    ADV,
    RESULT,
    fake_dns,  # noqa: F401 - autouse 假 DNS 夹具，彻底离线
    pkt,
)

REPO_URL = "https://github.com/team/demo-api"


def _git_oid(kind_name: bytes, payload: bytes) -> str:
    return hashlib.sha1(kind_name + b" " + str(len(payload)).encode("ascii") + b"\x00" + payload).hexdigest()


def _pack_header(kind_num: int, size: int) -> bytes:
    byte = ((kind_num & 7) << 4) | (size & 0x0F)
    size >>= 4
    out = bytearray()
    while size:
        out.append(byte | 0x80)
        byte = size & 0x7F
        size >>= 7
    out.append(byte)
    return bytes(out)


def _build_pack(objects: list[tuple[int, bytes]]) -> bytes:
    body = bytearray(b"PACK" + struct.pack(">II", 2, len(objects)))
    for kind_num, payload in objects:
        body += _pack_header(kind_num, len(payload))
        body += zlib.compress(payload)
    body += hashlib.sha1(body).digest()
    return bytes(body)


def _sideband_pack(pack_bytes: bytes) -> bytes:
    return pkt(b"packfile\n") + pkt(b"\x01" + pack_bytes) + b"0000"


def _tree_payload(entries: list[tuple[bytes, bytes, str]]) -> bytes:
    buf = bytearray()
    for mode, name, sha_hex in sorted(entries, key=lambda x: x[1]):
        buf += mode + b" " + name + b"\x00" + bytes.fromhex(sha_hex)
    return bytes(buf)


def _build_synthetic_repo() -> dict[str, Any]:
    """构造含 src/controllers/order_controller.py、src/enums/error_codes.py 与 assets/logo.bin 的最小 Git 仓库对象。"""
    ctrl_bytes = (
        b"from fastapi import APIRouter\n"
        b"router = APIRouter()\n"
        b"@router.post('/api/v1/orders')\n"
        b"def create_order(status: str):\n"
        b"    return {'code': 0}\n"
    )
    enum_bytes = (
        b"class ErrorCode:\n"
        b"    INVALID_PARAM = 40001\n"
        b"    PERMISSION_DENIED = 40301\n"
    )
    bin_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

    ctrl_sha = _git_oid(b"blob", ctrl_bytes)
    enum_sha = _git_oid(b"blob", enum_bytes)
    bin_sha = _git_oid(b"blob", bin_bytes)

    ctrl_tree = _tree_payload([(b"100644", b"order_controller.py", ctrl_sha)])
    ctrl_tree_sha = _git_oid(b"tree", ctrl_tree)
    enum_tree = _tree_payload([(b"100644", b"error_codes.py", enum_sha)])
    enum_tree_sha = _git_oid(b"tree", enum_tree)
    src_tree = _tree_payload([(b"40000", b"controllers", ctrl_tree_sha), (b"40000", b"enums", enum_tree_sha)])
    src_tree_sha = _git_oid(b"tree", src_tree)
    assets_tree = _tree_payload([(b"100644", b"logo.bin", bin_sha)])
    assets_tree_sha = _git_oid(b"tree", assets_tree)
    root_tree = _tree_payload([(b"40000", b"assets", assets_tree_sha), (b"40000", b"src", src_tree_sha)])
    root_tree_sha = _git_oid(b"tree", root_tree)

    commit_payload = (
        f"tree {root_tree_sha}\n"
        f"author Dev <dev@example.com> 1700000000 +0800\n"
        f"committer Dev <dev@example.com> 1700000000 +0800\n\n"
        f"init api\n"
    ).encode()
    commit_sha = _git_oid(b"commit", commit_payload)

    tree_pack = _build_pack(
        [
            (1, commit_payload),
            (2, root_tree),
            (2, src_tree),
            (2, ctrl_tree),
            (2, enum_tree),
            (2, assets_tree),
        ]
    )
    full_pack = _build_pack(
        [
            (1, commit_payload),
            (2, root_tree),
            (2, src_tree),
            (2, ctrl_tree),
            (2, enum_tree),
            (2, assets_tree),
            (3, ctrl_bytes),
            (3, enum_bytes),
            (3, bin_bytes),
        ]
    )
    blobs_by_sha = {ctrl_sha: ctrl_bytes, enum_sha: enum_bytes, bin_sha: bin_bytes}
    return {
        "commit_sha": commit_sha,
        "tree_pack": tree_pack,
        "full_pack": full_pack,
        "blobs": blobs_by_sha,
        "ctrl_bytes": ctrl_bytes,
    }


def _v2_capabilities_adv(commit_sha: str) -> bytes:
    return (
        pkt(b"version 2\n")
        + pkt(b"agent=git/2.45.0\n")
        + pkt(b"ls-refs=unborn\n")
        + pkt(b"fetch=shallow filter\n")
        + pkt(b"object-format=sha1\n")
        + b"0000"
    )


def _ls_refs_response(commit_sha: str) -> bytes:
    return (
        pkt(f"{commit_sha} HEAD symref-target:refs/heads/main\n".encode("ascii"))
        + pkt(f"{commit_sha} refs/heads/main\n".encode("ascii"))
        + b"0000"
    )


def _make_git_transport(repo_data: dict[str, Any], *, reject_direct_blob_want: bool = False) -> httpx.MockTransport:
    commit_sha = repo_data["commit_sha"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/info/refs"):
            return httpx.Response(200, headers={"Content-Type": ADV}, content=_v2_capabilities_adv(commit_sha))
        if request.method == "POST" and request.url.path.endswith("/git-upload-pack"):
            body = request.content
            if b"command=ls-refs" in body:
                return httpx.Response(200, headers={"Content-Type": RESULT}, content=_ls_refs_response(commit_sha))
            if b"filter blob:none" in body:
                return httpx.Response(
                    200, headers={"Content-Type": RESULT}, content=_sideband_pack(repo_data["tree_pack"])
                )
            if b"deepen 1" in body:
                return httpx.Response(
                    200, headers={"Content-Type": RESULT}, content=_sideband_pack(repo_data["full_pack"])
                )
            # Direct blob want
            if reject_direct_blob_want:
                return httpx.Response(400, text="want not valid")
            requested = [
                (3, raw)
                for sha, raw in repo_data["blobs"].items()
                if f"want {sha}".encode("ascii") in body
            ]
            return httpx.Response(
                200, headers={"Content-Type": RESULT}, content=_sideband_pack(_build_pack(requested))
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_git_protocol_fetch_tree_and_files_with_blob_fallback() -> None:
    repo_data = _build_synthetic_repo()
    commit_sha = repo_data["commit_sha"]

    # 1. fetch_tree + direct blob want
    transport = _make_git_transport(repo_data, reject_direct_blob_want=False)
    tree = git_refs.fetch_tree(REPO_URL, commit=commit_sha, transport=transport)
    assert [e.path for e in tree.entries] == [
        "assets/logo.bin",
        "src/controllers/order_controller.py",
        "src/enums/error_codes.py",
    ]
    files = git_refs.fetch_files(
        REPO_URL,
        commit=commit_sha,
        paths=["src/controllers/order_controller.py", "assets/logo.bin"],
        transport=transport,
    )
    assert len(files) == 2
    assert files[0].binary is False and "/api/v1/orders" in (files[0].content or "")
    assert files[1].binary is True and files[1].content is None

    # 2. 远端拒绝直接 blob want 时自动回退到 deepen 1 浅快照
    strict_transport = _make_git_transport(repo_data, reject_direct_blob_want=True)
    fallback_files = git_refs.fetch_files(
        REPO_URL,
        commit=commit_sha,
        paths=["src/enums/error_codes.py"],
        transport=strict_transport,
    )
    assert len(fallback_files) == 1
    assert "INVALID_PARAM = 40001" in (fallback_files[0].content or "")


def test_project_repo_ai_tools_end_to_end_and_sop_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    repo_data = _build_synthetic_repo()
    transport = _make_git_transport(repo_data)

    app = create_app(database_url=":memory:", require_auth=False)
    rt = app.state.runtime
    rt.core.project_config._outbound._transport = transport

    with TestClient(app) as client:
        proj_resp = client.post("/api/v1/projects", json={"name": "代码仓库联动项目"})
        assert proj_resp.status_code in (200, 201), proj_resp.text
        pid = proj_resp.json()["id"]

        list_tool = get_platform_tool(PROJECT_REPOS_LIST_TOOL_NAME)
        tree_tool = get_platform_tool(PROJECT_REPO_TREE_TOOL_NAME)
        read_tool = get_platform_tool(PROJECT_REPO_READ_FILE_TOOL_NAME)
        assert list_tool is not None and tree_tool is not None and read_tool is not None
        assert list_tool.mode == "读" and list_tool.approval == "never"
        assert tree_tool.mode == "读" and tree_tool.approval == "never"
        assert read_tool.mode == "读" and read_tool.approval == "never"

        # 1. 未配仓库时返回 total=0 + 降级提示
        empty_res = asyncio.run(list_tool.handler(list_tool.input_model(projectId=pid)))
        assert empty_res["ok"] is True and empty_res["total"] == 0

        # 2. 添加代码仓库后再查列表、检索目录树、分页读源码
        add_repo = client.post(
            f"/api/v1/projects/{pid}/repos",
            json={"name": "backend-api", "url": REPO_URL, "description": "后端接口源码"},
        )
        assert add_repo.status_code == 201, add_repo.text
        repo_id = add_repo.json()["id"]

        listed = asyncio.run(list_tool.handler(list_tool.input_model(projectId=pid)))
        assert listed["ok"] is True and listed["total"] == 1
        assert listed["repos"][0]["id"] == repo_id

        tree_res = asyncio.run(
            tree_tool.handler(tree_tool.input_model(projectId=pid, repoId=repo_id, keyword="controller"))
        )
        assert tree_res["ok"] is True, tree_res
        assert tree_res["paths"] == ["src/controllers/order_controller.py"]
        assert tree_res["totalFiles"] == 3

        file_res = asyncio.run(
            read_tool.handler(
                read_tool.input_model(
                    projectId=pid,
                    repoId=repo_id,
                    path="src/controllers/order_controller.py",
                    startLine=1,
                    maxLines=3,
                )
            )
        )
        assert file_res["ok"] is True, file_res
        assert file_res["binary"] is False
        assert file_res["hasMore"] is True and file_res["nextStartLine"] == 4
        assert "/api/v1/orders" in file_res["content"]
        assert "dataBoundary" in file_res

        # 二进制文件与路径穿越拦截
        bin_res = asyncio.run(
            read_tool.handler(read_tool.input_model(projectId=pid, repoId=repo_id, path="assets/logo.bin"))
        )
        assert bin_res["ok"] is True and bin_res["binary"] is True and bin_res["content"] is None

        bad_path = asyncio.run(
            read_tool.handler(read_tool.input_model(projectId=pid, repoId=repo_id, path="../secret.txt"))
        )
        assert bad_path["ok"] is False and bad_path["code"] == "invalid_file_path"

    # 3. 校验 SOP 联动文案与预算
    sop = next(item for item in builtin_sop_records() if item["id"] == BUILTIN_FULL_TEST_SOP_ID)
    rendered = build_sop_reference_prompt(
        sop["name"], sop["description"], sop["instructions"], sop["steps"]
    )
    assert PROJECT_REPOS_LIST_TOOL_NAME in rendered
    assert PROJECT_REPO_TREE_TOOL_NAME in rendered
    assert PROJECT_REPO_READ_FILE_TOOL_NAME in rendered
    assert len(rendered) <= SOP_PROMPT_MAX_CHARS
    assert "后续" not in rendered and "省略" not in rendered
