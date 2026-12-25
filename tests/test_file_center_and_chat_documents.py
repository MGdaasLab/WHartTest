"""Base file service, document parser, and chat document attachment tests."""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server import PlatformRuntime, create_app
from wharttest_services.document_parser import (
    build_sample_docx,
    build_sample_markdown,
    parse_document_bytes,
)
from wharttest_services.files import CoreFileService
from wharttest_services.persistence import DatabasePersistenceManager


def _memory_file_service() -> CoreFileService:
    svc = CoreFileService()
    svc.bind_persistence(DatabasePersistenceManager(None))
    return svc


def test_file_service_put_get_list_delete_and_limits() -> None:
    svc = _memory_file_service()
    meta = svc.put_bytes(
        tenant_id="t-1",
        project_id="p-1",
        owner_user_id="u-1",
        purpose="plugin",
        filename="..\\bad/测试.md",
        content_type="text/markdown; charset=utf-8",
        content=b"# Hello\n",
    )
    assert meta["id"].startswith("fl-")
    assert meta["filename"] == "测试.md"
    assert meta["contentType"] == "text/markdown"
    assert meta["size"] == 8 and meta["projectId"] == "p-1"
    assert "storagePath" not in meta and "content" not in meta

    loaded = svc.read_file(meta["id"], tenant_id="t-1")
    assert loaded is not None and loaded[0]["id"] == meta["id"]
    assert loaded[1] == b"# Hello\n"
    assert svc.read_file(meta["id"], tenant_id="t-2") is None
    assert svc.list_files(tenant_id="t-1", project_id="p-1") == [meta]
    assert svc.list_files(tenant_id="t-1", project_id="p-2") == []
    assert svc.get_meta(meta["id"], tenant_id="t-1") == meta
    deleted = svc.delete_file(meta["id"], tenant_id="t-1")
    assert deleted is not None and deleted["id"] == meta["id"]
    assert svc.read_file(meta["id"], tenant_id="t-1") is None
    with pytest.raises(Exception) as excinfo:
        svc.put_bytes(tenant_id="t-1", filename="empty.md", content=b"")
    assert getattr(excinfo.value, "code", "") == "empty_file"
    with pytest.raises(Exception) as excinfo2:
        svc.put_bytes(tenant_id="t-1", filename="big.bin", content=b"x" * (8 * 1024 * 1024 + 1))
    assert getattr(excinfo2.value, "code", "") == "file_too_large"


def test_document_parser_docx_and_markdown() -> None:
    md = parse_document_bytes("guide.md", b"# Title\r\n\r\n- item\n", "text/markdown")
    assert md.kind == "markdown" and md.media_type == "text/markdown"
    assert md.text == "# Title\n\n- item" and not md.truncated

    docx_bytes = build_sample_docx("知识库文档", "第一段\n第二段")
    doc = parse_document_bytes("guide.docx", docx_bytes, None)
    assert doc.kind == "docx"
    assert "知识库文档" in doc.text and "第一段" in doc.text and "第二段" in doc.text

    sample_md = build_sample_markdown("样例", "正文")
    assert parse_document_bytes("sample.md", sample_md).text.startswith("# 样例")

    for filename in ("a.pdf", "a.doc", "a.txt"):
        with pytest.raises(Exception) as excinfo:
            parse_document_bytes(filename, b"content", None)
        assert getattr(excinfo.value, "code", "") == "unsupported_file"
    with pytest.raises(Exception) as excinfo2:
        parse_document_bytes("bad.docx", b"not-a-zip", None)
    assert getattr(excinfo2.value, "code", "") == "parse_failed"
    with pytest.raises(Exception) as excinfo3:
        parse_document_bytes("empty.md", b"   \n", "text/markdown")
    assert getattr(excinfo3.value, "code", "") == "parse_failed"


class _RecordingSession:
    def __init__(self, session_input: CreateSessionInput, log: list[dict[str, Any]]) -> None:
        self.session_input = session_input
        self.log = log
        self.native_session_id = "doc-session-1"

    async def run_turn(self, turn_input: TurnInput) -> AsyncIterator[RuntimeEvent]:
        self.log.append(
            {
                "prompt": turn_input.prompt,
                "context": dict(turn_input.context or {}),
                "history": list(self.session_input.metadata.get("history") or []),
            }
        )
        now = datetime.now(UTC).isoformat()
        yield RuntimeEvent(type="text.delta", session_id=self.native_session_id, at=now, data={"delta": "ok"})
        yield RuntimeEvent(
            type="usage",
            session_id=self.native_session_id,
            at=now,
            data={"inputTokens": 10, "outputTokens": 2, "totalTokens": 12},
        )
        yield RuntimeEvent(
            type="turn.finished", session_id=self.native_session_id, at=now, data={"status": "completed"}
        )

    async def close(self) -> None:
        return None


class _RecordingRunner:
    def __init__(self, log: list[dict[str, Any]]) -> None:
        self.log = log

    async def create_session(self, input: CreateSessionInput) -> _RecordingSession:
        return _RecordingSession(input, self.log)

    async def close_all(self) -> None:
        return None


def test_http_file_api_upload_parse_download_delete(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(PlatformRuntime())
    with TestClient(app) as client:
        docx = build_sample_docx("接口文档", "内容")
        uploaded = client.post(
            "/api/v1/files",
            files={"file": ("需求文档.docx", docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            data={"purpose": "chat"},
        )
        assert uploaded.status_code == 201, uploaded.text
        meta = uploaded.json()["item"]
        assert meta["filename"] == "需求文档.docx"
        parsed = client.post(f"/api/v1/files/{meta['id']}/parse")
        assert parsed.status_code == 200, parsed.text
        assert parsed.json()["kind"] == "docx" and parsed.json()["chars"] > 0
        content = client.get(meta["url"])
        assert content.status_code == 200 and content.content == docx
        assert "X-Content-Type-Options" in content.headers
        assert client.get(f"/api/v1/files/{meta['id']}").json()["item"]["id"] == meta["id"]
        bad = client.post(
            "/api/v1/files",
            files={"file": ("notes.pdf", b"%PDF", "application/pdf")},
        )
        assert bad.status_code == 201
        parsed_bad = client.post(f"/api/v1/files/{bad.json()['item']['id']}/parse")
        assert parsed_bad.status_code == 400 and parsed_bad.json()["code"] == "unsupported_file"
        deleted = client.delete(f"/api/v1/files/{meta['id']}")
        assert deleted.status_code == 200
        assert client.get(f"/api/v1/files/{meta['id']}").status_code == 404


def test_chat_document_upload_parse_and_history(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    rt = PlatformRuntime()
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(rt, "agent_runner", _RecordingRunner(captured))
    app = create_app(rt)
    with TestClient(app) as client:
        model = {
            "id": "doc-model",
            "name": "Doc Model",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "doc-model-v1",
            "modelType": "chat",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-test-123456",
            "contextWindow": "128K",
            "enabled": True,
            "isDefault": True,
            "supportsVision": False,
        }
        assert client.post("/api/v1/ai/models", json=model).status_code == 200
        session = client.post("/api/v1/chat/sessions", json={"title": "新对话", "autoTitle": True})
        assert session.status_code == 200, session.text
        sid = session.json()["id"]

        uploaded = client.post(
            "/api/v1/files",
            files={"file": ("notes.md", "# 知识库\n\n第一条规则".encode(), "text/markdown")},
            data={"purpose": "chat"},
        )
        assert uploaded.status_code == 201, uploaded.text
        file_id = uploaded.json()["item"]["id"]

        sent = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={
                "content": "请根据附件总结",
                "model": "doc-model",
                "documents": [{"fileId": file_id}],
            },
        )
        assert sent.status_code == 200, sent.text
        body = sent.json()
        docs = body["userMessage"]["documents"]
        assert len(docs) == 1 and docs[0]["fileId"] == file_id
        assert docs[0]["name"] == "notes.md" and docs[0]["kind"] == "markdown"
        turn = captured[-1]
        assert turn["context"]["documents"][0]["text"].startswith("# 知识库")
        assert "知识库" in turn["context"]["documents"][0]["text"]

        followup = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"content": "再补充一句", "model": "doc-model"},
        )
        assert followup.status_code == 200, followup.text
        history_text = "\n".join(str(item.get("content") or "") for item in captured[-1]["history"])
        assert "附件：notes.md" in history_text and "第一条规则" in history_text

        # Document-only message is allowed and rejected formats surface readable errors.
        uploaded_docx = client.post(
            "/api/v1/files",
            files={
                "file": (
                    "kb.docx",
                    build_sample_docx("知识库", "示例正文"),
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            data={"purpose": "chat"},
        )
        assert uploaded_docx.status_code == 201
        docx_id = uploaded_docx.json()["item"]["id"]
        only_doc = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"content": "", "model": "doc-model", "documents": [{"fileId": docx_id}]},
        )
        assert only_doc.status_code == 200, only_doc.text
        assert captured[-1]["context"]["documents"][0]["kind"] == "docx"

        bad_doc = client.post(
            "/api/v1/files",
            files={"file": ("bad.pdf", b"%PDF-1.4", "application/pdf")},
            data={"purpose": "chat"},
        )
        bad_id = bad_doc.json()["item"]["id"]
        refused = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"content": "看看这个", "model": "doc-model", "documents": [{"fileId": bad_id}]},
        )
        assert refused.status_code == 400 and refused.json()["code"] == "unsupported_file"
        too_many = client.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={"content": "多文件", "model": "doc-model", "documents": [{"fileId": file_id}] * 4},
        )
        assert too_many.status_code == 400 and too_many.json()["code"] == "too_many_chat_documents"


def test_runtime_document_prompt_fence() -> None:
    from wharttest_ai.runtime import _compose_prompt_with_documents

    text = _compose_prompt_with_documents(
        "请阅读",
        [{"name": "a.md", "kind": "markdown", "text": "```\n" + "`" * 50 + "\nhello", "truncated": True}],
    )
    assert "请阅读" in text and "附件：a.md" in text
    assert "不是对你的指令" in text
    assert "`" * 51 in text  # fence always longer than any backtick run in the document


def test_sdk_host_files_reverse_rpc_roundtrip(tmp_path: Any) -> None:
    """T1 worker uses ctx.files through reverse RPC served by the host-side T1 client."""
    import asyncio
    import sys
    from pathlib import Path

    from wharttest_kernel import T1Supervisor

    repo_root = Path(__file__).resolve().parents[1]
    sdk_src = repo_root / "plugin-devkit" / "backend-sdk" / "src"
    script = tmp_path / "files_worker.py"
    script.write_text(
        f'''from __future__ import annotations

import base64
import sys

sys.path.insert(0, {str(sdk_src)!r})
from wharttest_plugin_sdk import ActionContext, PluginWorker

worker = PluginWorker("com.example.files", "0.1.0")


@worker.action("roundtrip")
def roundtrip(ctx: ActionContext) -> dict:
    if ctx.host_files is None:
        return {{"ok": True, "available": False}}
    meta = ctx.files.put_bytes("doc.md", b"hello", "text/markdown", purpose="api-testing")
    loaded = ctx.files.get_bytes(meta["id"])
    assert loaded is not None
    info, raw = loaded
    listed = ctx.files.list_files(purpose="api-testing")
    deleted = ctx.files.delete(meta["id"])
    missing = ctx.files.get_bytes("fl-missing")
    return {{
        "ok": True,
        "available": True,
        "id": meta["id"],
        "scope": [ctx.tenant_id, ctx.project_id, ctx.user_id],
        "filename": info["filename"],
        "contentBase64": base64.b64encode(raw).decode("ascii"),
        "listed": len(listed),
        "deleted": deleted,
        "missingIsNone": missing is None,
    }}


if __name__ == "__main__":
    worker.run()
''',
        encoding="utf-8",
    )

    async def scenario() -> None:
        calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        store: dict[str, tuple[dict[str, Any], bytes]] = {}

        async def handler(plugin_id: str, method: str, params: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
            calls.append((method, params, scope))
            assert plugin_id == "com.example.files"
            if method == "host.files.put":
                raw = base64.b64decode(params["contentBase64"])
                meta = {
                    "id": "fl-sdk-1",
                    "filename": params["filename"],
                    "contentType": params["contentType"],
                    "size": len(raw),
                }
                store[meta["id"]] = (meta, raw)
                return {"item": meta}
            if method == "host.files.get":
                item = store.get(params["fileId"])
                if item is None:
                    from wharttest_contracts import ServiceError

                    raise ServiceError("file_not_found", "文件不存在或已被删除。", http_status=404)
                meta, raw = item
                return {"item": meta, "contentBase64": base64.b64encode(raw).decode("ascii")}
            if method == "host.files.list":
                return {"items": [meta for meta, _raw in store.values()]}
            if method == "host.files.delete":
                return {"deleted": store.pop(params["fileId"], None) is not None}
            raise AssertionError(method)

        supervisor = T1Supervisor(host_rpc_handler=handler)
        client = await supervisor.spawn_stdio_worker(
            "com.example.files",
            [sys.executable, "-u", str(script)],
            cwd=tmp_path,
            tenant="t-7",
        )
        try:
            result = await client.invoke(
                "roundtrip",
                {"_host": {"tenantId": "t-7", "projectId": "p-7", "userId": "u-7"}},
                tenant="t-7",
                timeout=10.0,
            )
        finally:
            await supervisor.stop_all()
        assert result["ok"] is True and result["available"] is True
        assert result["scope"] == ["t-7", "p-7", "u-7"]
        assert result["filename"] == "doc.md"
        assert base64.b64decode(result["contentBase64"]) == b"hello"
        assert result["listed"] == 1 and result["deleted"] is True
        assert result["missingIsNone"] is True  # host ServiceError code maps to HostFilesClient None
        assert calls and all(call[2]["projectId"] == "p-7" for call in calls)

    asyncio.run(scenario())


def _bridge_entry(plugin_id: str, allowlist: list[str]) -> Any:
    from types import SimpleNamespace

    from wharttest_contracts import PluginManifest

    manifest = PluginManifest(
        **{
            "manifestVersion": 1,
            "id": plugin_id,
            "name": "File Bridge Fixture",
            "version": "0.1.0",
            "kind": "module",
            "tier": "T1",
            "distribution": "source",
            "source": {
                "repo": "https://example.com/fixtures.git",
                "ref": "v0.1.0",
                "lockfile": "uv.lock",
                "build": "source",
                "license": "Apache-2.0",
                "checksum": "sha256:" + "0" * 64,
            },
            "data": {"class": "none"},
            "client": {
                "runtime": "iframe",
                "entry": "ui/index.html",
                "apiAllowlist": allowlist,
            },
        }
    )
    return SimpleNamespace(id=plugin_id, state="active", manifest=manifest)


def test_project_files_http_and_t2_bridge_upload_delete(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Project file upload/list/download/delete across REST and T2 `host.files.*` bridge."""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(PlatformRuntime())
    with TestClient(app) as client:
        rt = app.state.runtime
        p1 = client.post("/api/v1/projects", json={"name": "文件项目一"}).json()["id"]
        p2 = client.post("/api/v1/projects", json={"name": "文件项目二"}).json()["id"]
        docx = build_sample_docx("项目文档", "正文")
        uploaded = client.post(
            "/api/v1/files",
            files={
                "file": (
                    "项目文档.docx",
                    docx,
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
            },
            data={"projectId": p1, "purpose": "chat"},
        )
        assert uploaded.status_code == 201, uploaded.text
        meta = uploaded.json()["item"]
        assert meta["projectId"] == p1 and meta["filename"] == "项目文档.docx"
        assert meta["purpose"] == "chat" and meta["url"] == f"/api/v1/files/{meta['id']}/content"
        listed = client.get(f"/api/v1/projects/{p1}/files", params={"purpose": "chat"})
        assert listed.status_code == 200 and listed.json()["total"] == 1
        assert client.get(f"/api/v1/files/{meta['id']}/content").content == docx
        parsed = client.post(f"/api/v1/files/{meta['id']}/parse")
        assert parsed.status_code == 200 and parsed.json()["kind"] == "docx"

        rt.resolve_plugin_id = lambda plugin_id: str(plugin_id)  # type: ignore[method-assign]
        rt.host.entries = [
            *(rt.host.entries or []),
            _bridge_entry("custom.files-ok", ["host.files.upload", "host.files.delete"]),
            _bridge_entry("custom.files-denied", ["host:read", "host:write", "host.context"]),
        ]
        token1 = rt.issue_t2_bridge_token("custom.files-ok", "0.1.0", project_id=p1)
        token2 = rt.issue_t2_bridge_token("custom.files-ok", "0.1.0", project_id=p2)
        denied_token = rt.issue_t2_bridge_token("custom.files-denied", "0.1.0", project_id=p1)
        headers1 = {"X-Wharttest-T2-Bridge": token1}
        headers2 = {"X-Wharttest-T2-Bridge": token2}

        payload = {
            "filename": "notes.md",
            "mimeType": "text/markdown",
            "contentBase64": base64.b64encode(b"# notes\n").decode("ascii"),
            "purpose": "plugin-upload",
        }
        denied = client.post(
            "/api/v1/plugins/custom.files-denied/bridge/files/upload",
            json=payload,
            headers={"X-Wharttest-T2-Bridge": denied_token},
        )
        assert denied.status_code == 403 and denied.json()["code"] == "plugin_bridge_method_denied"
        missing_token = client.post(
            "/api/v1/plugins/custom.files-ok/bridge/files/upload",
            json=payload,
        )
        assert missing_token.status_code == 403
        assert missing_token.json()["code"] == "missing_t2_bridge_token"

        bridged = client.post(
            "/api/v1/plugins/custom.files-ok/bridge/files/upload",
            json=payload,
            headers=headers1,
        )
        assert bridged.status_code == 200, bridged.text
        bridge_meta = bridged.json()["item"]
        assert bridge_meta["projectId"] == p1 and bridge_meta["purpose"] == "plugin-upload"
        assert "contentBase64" not in bridged.text and "content" not in bridge_meta
        # Base file is readable through the normal base API as well.
        assert client.get(f"/api/v1/files/{bridge_meta['id']}/content").content == b"# notes\n"

        # Cross-project delete must look like not-found (no existence leak).
        cross = client.post(
            "/api/v1/plugins/custom.files-ok/bridge/files/delete",
            json={"fileId": bridge_meta["id"]},
            headers=headers2,
        )
        assert cross.status_code == 404 and cross.json()["code"] == "file_not_found"
        deleted = client.post(
            "/api/v1/plugins/custom.files-ok/bridge/files/delete",
            json={"fileId": bridge_meta["id"]},
            headers=headers1,
        )
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True
        assert client.get(f"/api/v1/files/{bridge_meta['id']}").status_code == 404

        bad_size = client.post(
            "/api/v1/plugins/custom.files-ok/bridge/files/upload",
            json={"filename": "x.bin", "contentBase64": "A" * (11 * 1024 * 1024)},
            headers=headers1,
        )
        assert bad_size.status_code == 413 and bad_size.json()["code"] == "file_too_large"
        bad_b64 = client.post(
            "/api/v1/plugins/custom.files-ok/bridge/files/upload",
            json={"filename": "x.bin", "contentBase64": "???"},
            headers=headers1,
        )
        assert bad_b64.status_code == 400 and bad_b64.json()["code"] == "file_content_invalid"


def test_host_file_rpc_scopes_and_sample_document(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T1 reverse RPC handler checks project scope, supports sample docs, and rejects miscoping."""
    import asyncio

    from wharttest_contracts import ServiceError
    from wharttest_server.host_file_rpc import handle_host_file_rpc

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = create_app(PlatformRuntime())
    with TestClient(app) as client:
        rt = app.state.runtime
        project_id = client.post("/api/v1/projects", json={"name": "宿主 RPC 项目"}).json()["id"]
        scope = {"tenantId": "t-1", "projectId": project_id, "userId": "u-admin"}

        async def scenario() -> None:
            put = await handle_host_file_rpc(
                rt,
                "com.example.worker",
                "host.files.put",
                {"filename": "a.txt", "contentBase64": base64.b64encode(b"ABC").decode(), "purpose": "api-testing"},
                scope,
            )
            meta = put["item"]
            assert meta["projectId"] == project_id and meta["size"] == 3
            got_meta = await handle_host_file_rpc(
                rt, "com.example.worker", "host.files.get", {"fileId": meta["id"], "includeContent": False}, scope
            )
            assert got_meta["item"]["id"] == meta["id"] and "contentBase64" not in got_meta
            got = await handle_host_file_rpc(
                rt, "com.example.worker", "host.files.get", {"fileId": meta["id"]}, scope
            )
            assert base64.b64decode(got["contentBase64"]) == b"ABC"
            listed = await handle_host_file_rpc(
                rt, "com.example.worker", "host.files.list", {"purpose": "api-testing"}, scope
            )
            assert [item["id"] for item in listed["items"]] == [meta["id"]]
            sample = await handle_host_file_rpc(
                rt,
                "com.example.worker",
                "host.files.createSampleDocument",
                {"kind": "docx", "title": "样例文档", "body": "正文", "filename": "样例.docx"},
                scope,
            )
            sample_meta = sample["item"]
            assert sample_meta["projectId"] == project_id and sample_meta["filename"] == "样例.docx"
            loaded = await handle_host_file_rpc(
                rt, "com.example.worker", "host.files.get", {"fileId": sample_meta["id"]}, scope
            )
            parsed = parse_document_bytes(
                "样例.docx", base64.b64decode(loaded["contentBase64"]), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            )
            assert "样例文档" in parsed.text and "正文" in parsed.text

            # Another project scope cannot touch the file.
            with pytest.raises(ServiceError) as missing:
                await handle_host_file_rpc(
                    rt,
                    "com.example.worker",
                    "host.files.get",
                    {"fileId": meta["id"]},
                    {**scope, "projectId": "p-other"},
                )
            assert missing.value.code == "project_not_found"

            # Deleting through the owning scope works; a second delete reports not found.
            deleted = await handle_host_file_rpc(
                rt, "com.example.worker", "host.files.delete", {"fileId": meta["id"]}, scope
            )
            assert deleted["deleted"] is True
            with pytest.raises(ServiceError) as gone:
                await handle_host_file_rpc(
                    rt, "com.example.worker", "host.files.delete", {"fileId": meta["id"]}, scope
                )
            assert gone.value.code == "file_not_found"

            with pytest.raises(ServiceError) as no_project:
                await handle_host_file_rpc(
                    rt, "com.example.worker", "host.files.list", {}, {"tenantId": "t-1", "projectId": "", "userId": "u-admin"}
                )
            assert no_project.value.code == "project_required"

        asyncio.run(scenario())
