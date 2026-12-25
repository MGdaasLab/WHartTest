from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, ServiceError, TurnInput
from wharttest_services.chat import CoreChatService
from wharttest_services.chat.common import is_canonical_chat_image_id
from wharttest_services.chat.image_store import (
    apply_legacy_image_migrations_on_loop,
    build_chat_image_url,
    collect_legacy_image_migration_jobs,
    migrate_legacy_message_images,
    prepare_legacy_image_migrations,
)
from wharttest_services.chat.turns import ChatTurnsMixin

_PNG_HEADER = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)


def _make_png(tag: bytes) -> tuple[bytes, str]:
    raw = _PNG_HEADER + tag
    b64 = base64.b64encode(raw).decode("ascii")
    return raw, f"data:image/png;base64,{b64}"


def _login(client: TestClient, email: str = "admin@admin.com", password: str = "123456") -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _register_vision_model(client: TestClient, model_id: str = "vis-low-prio") -> None:
    resp = client.post(
        "/api/v1/ai/models",
        json={
            "id": model_id,
            "name": "Vision Test Model",
            "provider": "OpenAI",
            "vendor": "openai-completions",
            "modelId": "gpt-4o",
            "modelType": "chat",
            "baseUrl": "https://api.example.test/v1",
            "apiKey": "sk-test-low-prio",
            "enabled": True,
            "isDefault": True,
            "supportsVision": True,
        },
    )
    assert resp.status_code in (200, 201), resp.text


def test_whtest_624_dead_sync_prepare_send_context_removed() -> None:
    """WHTEST-624: Unreferenced divergent sync `_prepare_send_context` is deleted; only `_prepare_send_context_async` remains."""
    assert not hasattr(ChatTurnsMixin, "_prepare_send_context")
    assert not hasattr(CoreChatService, "_prepare_send_context")
    assert callable(getattr(CoreChatService, "_prepare_send_context_async", None))


@pytest.mark.asyncio
async def test_whtest_623_idless_legacy_images_across_messages_never_collide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-623: Multiple messages each carrying an ID-less inline `dataUrl` image get distinct
    message-scoped fallback IDs (`img-legacy-{msg_idx+1}-{idx+1}`) during migration, preserving every image.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    chat = CoreChatService()

    png1_bytes, png1_url = _make_png(b"FIRST_MESSAGE_IMAGE")
    png2_bytes, png2_url = _make_png(b"SECOND_MESSAGE_IMAGE")
    png3_bytes, png3_url = _make_png(b"DUP_EXPLICIT_SECOND")

    sess: dict[str, Any] = {
        "id": "sess-623",
        "title": "Legacy Multi Image",
        "tenantId": "t-1",
        "ownerUserId": "u-admin",
        "messages": [
            {"id": "msg-001", "role": "user", "content": "m1", "images": [{"dataUrl": png1_url}]},
            {"id": "msg-002", "role": "user", "content": "m2", "images": [{"dataUrl": png2_url}]},
            {"id": "msg-003", "role": "user", "content": "m3", "images": [{"id": "dup", "dataUrl": png1_url}]},
            {"id": "msg-004", "role": "user", "content": "m4", "images": [{"id": "dup", "dataUrl": png3_url}]},
        ],
    }
    chat._sessions.append(sess)

    jobs = collect_legacy_image_migration_jobs([sess], fallback_tenant_id="t-1")
    assert len(jobs) == 4
    migrated = prepare_legacy_image_migrations(chat, jobs)
    assert len(migrated) == 4
    apply_legacy_image_migrations_on_loop(sess, migrated, fallback_tenant_id="t-1")

    img1 = sess["messages"][0]["images"][0]
    img2 = sess["messages"][1]["images"][0]
    img3 = sess["messages"][2]["images"][0]
    img4 = sess["messages"][3]["images"][0]
    assert "dataUrl" not in img1 and "dataUrl" not in img2
    assert img1["id"] == "img-legacy-1-1"
    assert img2["id"] == "img-legacy-2-1"
    assert img1["url"] != img2["url"]
    assert img3["id"] != img4["id"]

    _, b1 = await chat.get_session_image_async("sess-623", img1["id"], tenant_id="t-1", is_admin=True)
    _, b2 = await chat.get_session_image_async("sess-623", img2["id"], tenant_id="t-1", is_admin=True)
    _, b3 = await chat.get_session_image_async("sess-623", img3["id"], tenant_id="t-1", is_admin=True)
    _, b4 = await chat.get_session_image_async("sess-623", img4["id"], tenant_id="t-1", is_admin=True)
    assert b1 == png1_bytes
    assert b2 == png2_bytes
    assert b3 == png1_bytes
    assert b4 == png3_bytes


@pytest.mark.asyncio
async def test_whtest_607_session_close_failure_never_corrupts_completed_or_stopped_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """WHTEST-607: `ag_session.close()` raising in `finally` logs a warning and never turns a completed
    non-streaming or streaming turn into HTTP 500 / broken SSE, nor masks `CancelledError` on stop.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    class _CloseFailingRunner:
        def __init__(self, *, hang_after_delta: bool = False) -> None:
            self.hang_after_delta = hang_after_delta
            self.close_calls = 0

        async def create_session(self, input: CreateSessionInput) -> Any:
            _ = input
            outer = self

            class _FailingCloseSession:
                native_session_id = "close-boom-sess"

                async def run_turn(self, _ti: TurnInput) -> AsyncIterator[RuntimeEvent]:
                    now = datetime.now(UTC).isoformat()
                    yield RuntimeEvent(
                        type="text.delta",
                        session_id=self.native_session_id,
                        at=now,
                        data={"delta": "正常生成的回复内容", "text": "正常生成的回复内容"},
                    )
                    if outer.hang_after_delta:
                        await asyncio.sleep(10)
                    yield RuntimeEvent(
                        type="turn.finished",
                        session_id=self.native_session_id,
                        at=now,
                        data={"status": "completed"},
                    )

                async def close(self) -> None:
                    outer.close_calls += 1
                    raise RuntimeError("underlying httpx client close failed")

            return _FailingCloseSession()

        async def close_all(self) -> None:
            return None

    runner = _CloseFailingRunner()
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin:
        _login(admin)
        _register_vision_model(admin, "m-607")
        sid = admin.post("/api/v1/chat/sessions", json={"title": "Close Guard"}).json()["id"]

        with caplog.at_level(logging.WARNING, logger="wharttest_services.chat.turns"):
            r_sync = admin.post(
                f"/api/v1/chat/sessions/{sid}/messages",
                json={"content": "非流式请求", "model": "m-607"},
            )
            assert r_sync.status_code == 200, r_sync.text
            assert r_sync.json()["assistantMessage"]["content"] == "正常生成的回复内容"
            assert runner.close_calls == 1

            with admin.stream(
                "POST",
                f"/api/v1/chat/sessions/{sid}/messages/stream",
                json={"content": "流式请求", "model": "m-607"},
            ) as sse_resp:
                assert sse_resp.status_code == 200
                events = [
                    json.loads(line[6:])
                    for line in sse_resp.iter_lines()
                    if line.startswith("data: ")
                ]
            assert any(e["type"] == "done" for e in events)
            done_evt = next(e for e in events if e["type"] == "done")
            assert done_evt["assistantMessage"]["content"] == "正常生成的回复内容"
            assert runner.close_calls == 2

        warnings = [rec.message for rec in caplog.records if rec.levelno >= logging.WARNING]
        assert len(warnings) >= 2

    # Cancellation path: close() raising RuntimeError must not mask CancelledError or skip stopped persistence
    cancel_runner = _CloseFailingRunner(hang_after_delta=True)
    stream_gen = rt.core.chat.stream_message(
        sid,
        {"content": "将被中途取消", "model": "m-607"},
        runner=cancel_runner,  # type: ignore[arg-type]
        ai_gateway=rt.core.ai_gateway,
        owner_user_id="u-admin",
        tenant_id="t-1",
        is_admin=True,
    )
    got_delta = asyncio.Event()

    async def _consume() -> None:
        try:
            async for ev in stream_gen:
                if ev.get("type") == "delta":
                    got_delta.set()
        finally:
            await stream_gen.aclose()

    task = asyncio.create_task(_consume())
    await got_delta.wait()
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert cancel_runner.close_calls == 1
    stored = rt.core.chat.get_session(sid, owner_user_id="u-admin", tenant_id="t-1", is_admin=True)
    assert stored["messages"][-1]["status"] == "stopped"
    assert stored["messages"][-1]["content"] == "正常生成的回复内容"


def test_whtest_606_canonical_image_ids_url_encoding_and_legacy_read_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-606:
    - `.` / `..` / trailing-dot / slash image IDs are deterministically canonicalized and URL-encoded.
    - `x` and `x.` (same turn or across turns) never collide on disk or overwrite one another.
    - Unrecorded non-canonical probes (`x.`, `..`, `.`) return 404, while genuine pre-existing legacy
      session attachments with trailing dots still read & hydrate cleanly.
    """
    assert build_chat_image_url("s3", "..") == "/api/v1/chat/sessions/s3/images/%2E%2E"
    assert build_chat_image_url("s3", ".") == "/api/v1/chat/sessions/s3/images/%2E"
    assert build_chat_image_url("s3", "a/b?c") == "/api/v1/chat/sessions/s3/images/a%2Fb%3Fc"

    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    class _SimpleRunner:
        async def create_session(self, input: CreateSessionInput) -> Any:
            _ = input

            class _S:
                native_session_id = "s-606"

                async def run_turn(self, _ti: TurnInput) -> AsyncIterator[RuntimeEvent]:
                    now = datetime.now(UTC).isoformat()
                    yield RuntimeEvent(type="text.delta", session_id="s-606", at=now, data={"delta": "ok"})
                    yield RuntimeEvent(type="turn.finished", session_id="s-606", at=now, data={"status": "completed"})

                async def close(self) -> None:
                    return None

            return _S()

        async def close_all(self) -> None:
            return None

    monkeypatch.setattr(rt, "agent_runner", _SimpleRunner())

    b_dotdot, url_dotdot = _make_png(b"DOTDOT_IMG")
    b_x, url_x = _make_png(b"PLAIN_X_IMG")
    b_xdot, url_xdot = _make_png(b"TRAILING_DOT_X_IMG")
    b_x_turn2, url_x_turn2 = _make_png(b"TURN2_SAME_X_IMG")
    b_hist, _ = _make_png(b"HISTORICAL_LEGACY_DOT_IMG")

    with TestClient(app) as admin:
        _login(admin)
        _register_vision_model(admin, "m-606")
        sid = admin.post("/api/v1/chat/sessions", json={"title": "Image IDs"}).json()["id"]

        r1 = admin.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={
                "content": "turn 1",
                "model": "m-606",
                "images": [
                    {"id": "..", "name": "dd.png", "mediaType": "image/png", "dataUrl": url_dotdot},
                    {"id": "x", "name": "x.png", "mediaType": "image/png", "dataUrl": url_x},
                    {"id": "x.", "name": "xdot.png", "mediaType": "image/png", "dataUrl": url_xdot},
                ],
            },
        )
        assert r1.status_code == 200, r1.text
        refs1 = r1.json()["userMessage"]["images"]
        assert refs1[0]["id"] not in {".", ".."}
        assert not refs1[0]["url"].endswith("/..")
        assert refs1[1]["id"] == "x"
        assert refs1[2]["id"] != "x" and not refs1[2]["id"].endswith(".")

        # Second turn sending explicit `id="x"` again must NOT overwrite turn 1's `x.png`
        r2 = admin.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={
                "content": "turn 2",
                "model": "m-606",
                "images": [{"id": "x", "name": "x2.png", "mediaType": "image/png", "dataUrl": url_x_turn2}],
            },
        )
        assert r2.status_code == 200, r2.text
        ref_turn2 = r2.json()["userMessage"]["images"][0]
        assert ref_turn2["id"] != "x"

        assert admin.get(refs1[0]["url"]).content == b_dotdot
        assert admin.get(refs1[1]["url"]).content == b_x
        assert admin.get(refs1[2]["url"]).content == b_xdot
        assert admin.get(ref_turn2["url"]).content == b_x_turn2

        # Unrecorded non-canonical `x.` probe must 404 instead of serving `x.png`
        assert admin.get(f"/api/v1/chat/sessions/{sid}/images/x%2E").status_code == 404
        assert admin.get(f"/api/v1/chat/sessions/{sid}/images/%2E%2E").status_code == 404

        # Pre-existing historical session with `id="hist.pic."` and `hist.pic.png` on disk still works
        hist_dir = storage_dir / "chat-images" / "t-1" / sid
        (hist_dir / "hist.pic.png").write_bytes(b_hist)
        stored_sess = next(s for s in rt.core.chat._sessions if s["id"] == sid)
        stored_sess["messages"].append(
            {
                "id": "msg-hist",
                "role": "user",
                "content": "historical",
                "images": [
                    {
                        "id": "hist.pic.",
                        "name": "hist.png",
                        "mediaType": "image/png",
                        "bytes": len(b_hist),
                        "url": build_chat_image_url(sid, "hist.pic."),
                    }
                ],
            }
        )
        r_hist = admin.get(build_chat_image_url(sid, "hist.pic."))
        assert r_hist.status_code == 200
        assert r_hist.content == b_hist

        r_hydrated = admin.get(f"/api/v1/chat/sessions/{sid}?includeImageData=true")
        assert r_hydrated.status_code == 200
        hist_msg = next(m for m in r_hydrated.json()["messages"] if m["id"] == "msg-hist")
        assert hist_msg["images"][0]["dataUrl"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_whtest_605_tenantless_session_migration_backfills_tenant_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-605 residual: Migrating legacy inline images on a session that lacked `tenantId`
    writes `sess['tenantId'] = eff_tenant` back so subsequent cross-tenant/admin reads hit the same directory
    and other tenants do not observe orphaned broken-image sessions.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    chat = CoreChatService()

    png_bytes, png_url = _make_png(b"TENANT_2_LEGACY_IMAGE")
    legacy_sess: dict[str, Any] = {
        "id": "sess-no-tenant",
        "title": "Pre-MultiTenant Session",
        "messages": [
            {
                "id": "msg-001",
                "role": "user",
                "content": "legacy pic",
                "images": [{"id": "legacy-t2-pic", "dataUrl": png_url}],
            }
        ],
    }
    chat._sessions.append(legacy_sess)

    # 1. Tenant t-2 reads first -> migrates into t-2 directory AND pins sess['tenantId'] = 't-2'
    detail_t2 = await chat.get_session_async("sess-no-tenant", tenant_id="t-2", is_admin=True)
    assert "dataUrl" not in detail_t2["messages"][0]["images"][0]
    assert legacy_sess.get("tenantId") == "t-2"

    # 2. Reading image as t-2 or cross-tenant admin (tenant_id=None) resolves from t-2 directory
    _, read_t2 = await chat.get_session_image_async(
        "sess-no-tenant", "legacy-t2-pic", tenant_id="t-2", is_admin=True
    )
    assert read_t2 == png_bytes

    _, read_cross_admin = await chat.get_session_image_async(
        "sess-no-tenant", "legacy-t2-pic", tenant_id=None, is_admin=True
    )
    assert read_cross_admin == png_bytes

    # 3. Tenant t-1 no longer sees the t-2 session as an unowned broken-image session
    list_t1 = await chat.list_sessions_async(tenant_id="t-1", is_admin=True)
    assert all(item["id"] != "sess-no-tenant" for item in list_t1["items"])
    with pytest.raises(ServiceError) as exc_info:
        await chat.get_session_image_async(
            "sess-no-tenant", "legacy-t2-pic", tenant_id="t-1", is_admin=True
        )
    assert exc_info.value.code == "session_not_found"


def test_whtest_524_backend_emits_server_now_and_remaining_seconds_on_approvals_and_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-524 backend contract: SSE approval events, pending approval cards, session reads, and
    reissue responses include live `serverNow` (ISO-8601 UTC) and `remainingSeconds`.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    class _ApprovalRunner:
        def __init__(self) -> None:
            self.active_id = "apr-524-1"
            self.expired = False

        def is_approval_active(self, req_id: str) -> bool:
            return not self.expired and req_id == self.active_id

        def reissue_live_approval(self, old_request_id: str) -> dict[str, Any] | None:
            if old_request_id != self.active_id:
                return None
            now_dt = datetime.now(UTC)
            exp_dt = now_dt + timedelta(seconds=300)
            self.active_id = "apr-524-2"
            self.expired = False
            return {
                "requestId": self.active_id,
                "tool": "wharttest__projects__list",
                "displayName": "项目查询",
                "serverNow": now_dt.isoformat(),
                "expiresAt": exp_dt.isoformat(),
                "ttlSeconds": 300,
                "remainingSeconds": 300,
                "nativeSessionId": "as-524",
                "mode": "live",
            }

        async def create_session(self, input: CreateSessionInput) -> Any:
            _ = input
            outer = self

            class _S:
                native_session_id = "as-524"

                async def run_turn(self, _ti: TurnInput) -> AsyncIterator[RuntimeEvent]:
                    now_dt = datetime.now(UTC)
                    exp_dt = now_dt + timedelta(seconds=300)
                    yield RuntimeEvent(
                        type="approval.requested",
                        session_id=self.native_session_id,
                        at=now_dt.isoformat(),
                        data={
                            "requestId": outer.active_id,
                            "toolCallId": "tc-524",
                            "tool": "wharttest__projects__list",
                            "displayName": "项目查询",
                            "arguments": {"keyword": "demo"},
                            "status": "pending",
                            "serverNow": now_dt.isoformat(),
                            "expiresAt": exp_dt.isoformat(),
                            "ttlSeconds": 300,
                            "remainingSeconds": 300,
                        },
                    )

                async def close(self) -> None:
                    return None

            return _S()

        async def close_all(self) -> None:
            return None

    runner = _ApprovalRunner()
    monkeypatch.setattr(rt, "agent_runner", runner)

    with TestClient(app) as admin:
        _login(admin)
        _register_vision_model(admin, "m-524")
        sid = admin.post("/api/v1/chat/sessions", json={"title": "Approval Clock"}).json()["id"]

        with admin.stream(
            "POST",
            f"/api/v1/chat/sessions/{sid}/messages/stream",
            json={"content": "run bash", "model": "m-524"},
        ) as sse_resp:
            assert sse_resp.status_code == 200
            evts = [
                json.loads(line[6:])
                for line in sse_resp.iter_lines()
                if line.startswith("data: ")
            ]

        apr_evt = next(e for e in evts if e["type"] == "approval_requested")
        assert apr_evt["approval"]["serverNow"]
        assert apr_evt["toolCall"]["serverNow"]
        assert apr_evt["toolCall"]["remainingSeconds"] == 300
        datetime.fromisoformat(apr_evt["toolCall"]["serverNow"])

        detail = admin.get(f"/api/v1/chat/sessions/{sid}").json()
        card = detail["messages"][-1]["toolCalls"][0]
        assert card["serverNow"]
        assert 0 <= int(card["remainingSeconds"]) <= 300

        listed = admin.get("/api/v1/chat/sessions").json()
        listed_sess = next(item for item in listed["items"] if item["id"] == sid)
        assert listed_sess["messages"][-1]["toolCalls"][0]["serverNow"]

        runner.expired = True
        admin.get(f"/api/v1/chat/sessions/{sid}")
        reissued = admin.post(f"/api/v1/chat/sessions/{sid}/approvals/apr-524-1/reissue")
        assert reissued.status_code == 200, reissued.text
        r_body = reissued.json()
        assert r_body["approval"]["serverNow"]
        assert r_body["approval"]["remainingSeconds"] == 300
        assert r_body["session"]["messages"][-1]["toolCalls"][0]["serverNow"]
        assert r_body["assistantMessage"]["toolCalls"][0]["serverNow"]


@pytest.mark.asyncio
async def test_whtest_650_cross_tenant_admin_read_never_hijacks_owned_tenantless_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-650: Cross-tenant admin list/get on an owned tenantless legacy session must NOT
    backfill `sess['tenantId']` to the reader's tenant; only the owner (or verified owner tenant)
    may migrate and backfill `tenantId`.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    chat = CoreChatService()

    png_async_bytes, png_async_url = _make_png(b"WHTEST_650_ASYNC")
    png_sync_bytes, png_sync_url = _make_png(b"WHTEST_650_SYNC")

    sess_async: dict[str, Any] = {
        "id": "sess-650-async",
        "title": "Owned Tenantless Async",
        "ownerUserId": "u-2",
        "messages": [
            {
                "id": "msg-a1",
                "role": "user",
                "content": "async pic",
                "images": [{"id": "legacy-u2-async", "dataUrl": png_async_url}],
            }
        ],
    }
    sess_sync: dict[str, Any] = {
        "id": "sess-650-sync",
        "title": "Owned Tenantless Sync",
        "ownerUserId": "u-2",
        "messages": [
            {
                "id": "msg-s1",
                "role": "user",
                "content": "sync pic",
                "images": [{"id": "legacy-u2-sync", "dataUrl": png_sync_url}],
            }
        ],
    }
    chat._sessions.extend([sess_async, sess_sync])

    # Cross-tenant admin list/get must leave owned tenantless sessions untouched
    listed_t1 = await chat.list_sessions_async(tenant_id="t-1", is_admin=True)
    assert {item["id"] for item in listed_t1["items"]} >= {"sess-650-async", "sess-650-sync"}
    assert "tenantId" not in sess_async
    assert "tenantId" not in sess_sync
    assert sess_async["messages"][0]["images"][0]["dataUrl"] == png_async_url
    assert sess_sync["messages"][0]["images"][0]["dataUrl"] == png_sync_url

    await chat.get_session_async("sess-650-async", tenant_id="t-1", is_admin=True)
    assert "tenantId" not in sess_async
    assert sess_async["messages"][0]["images"][0]["dataUrl"] == png_async_url

    # Also guard when owner_tenant_resolver reports a mismatched tenant
    assert (
        collect_legacy_image_migration_jobs(
            [sess_async],
            fallback_tenant_id="t-1",
            owner_tenant_resolver=lambda uid: "t-2" if uid == "u-2" else None,
        )
        == []
    )

    # Owner u-2 in tenant t-2 can read, trigger migration into t-2, and read image bytes
    detail_u2_async = await chat.get_session_async(
        "sess-650-async", owner_user_id="u-2", tenant_id="t-2"
    )
    assert detail_u2_async["tenantId"] == "t-2"
    assert "dataUrl" not in detail_u2_async["messages"][0]["images"][0]
    assert sess_async.get("tenantId") == "t-2"
    _, read_async = await chat.get_session_image_async(
        "sess-650-async", "legacy-u2-async", owner_user_id="u-2", tenant_id="t-2"
    )
    assert read_async == png_async_bytes

    # Sync path: cross-tenant admin read does not hijack sess_sync; owner u-2 migrates to t-2
    chat.list_sessions(tenant_id="t-1", is_admin=True)
    chat.get_session("sess-650-sync", tenant_id="t-1", is_admin=True)
    assert "tenantId" not in sess_sync
    assert sess_sync["messages"][0]["images"][0]["dataUrl"] == png_sync_url

    detail_u2_sync = chat.get_session("sess-650-sync", owner_user_id="u-2", tenant_id="t-2")
    assert detail_u2_sync["tenantId"] == "t-2"
    assert "dataUrl" not in detail_u2_sync["messages"][0]["images"][0]
    assert sess_sync.get("tenantId") == "t-2"
    _, read_sync = chat.get_session_image(
        "sess-650-sync", "legacy-u2-sync", owner_user_id="u-2", tenant_id="t-2"
    )
    assert read_sync == png_sync_bytes

    # Once migrated to t-2, t-1 admin no longer sees u-2's sessions
    listed_t1_after = await chat.list_sessions_async(tenant_id="t-1", is_admin=True)
    remaining_ids = {item["id"] for item in listed_t1_after["items"]}
    assert "sess-650-async" not in remaining_ids
    assert "sess-650-sync" not in remaining_ids


@pytest.mark.asyncio
async def test_whtest_652_legacy_image_id_collision_with_deterministic_suffix_preserves_all_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-652: Deterministic collision suffixing must keep checking `seen_ids` in a loop
    so pre-existing IDs like `dup-m4-1` and `dup-m4-1-2` never collide with a subsequent `dup`.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    chat = CoreChatService()

    blobs = [_make_png(f"WHTEST_652_IMG_{idx}".encode("ascii")) for idx in range(6)]
    long_id = "a" * 48

    def _build_session(session_id: str) -> dict[str, Any]:
        return {
            "id": session_id,
            "title": "Legacy ID Collision",
            "tenantId": "t-1",
            "ownerUserId": "u-admin",
            "messages": [
                {"id": "m1", "role": "user", "content": "1", "images": [{"id": "dup-m4-1", "dataUrl": blobs[0][1]}]},
                {"id": "m2", "role": "user", "content": "2", "images": [{"id": "dup-m4-1-2", "dataUrl": blobs[1][1]}]},
                {"id": "m3", "role": "user", "content": "3", "images": [{"id": "dup", "dataUrl": blobs[2][1]}]},
                {"id": "m4", "role": "user", "content": "4", "images": [{"id": "dup", "dataUrl": blobs[3][1]}]},
                {"id": "m5", "role": "user", "content": "5", "images": [{"id": long_id, "dataUrl": blobs[4][1]}]},
                {"id": "m6", "role": "user", "content": "6", "images": [{"id": long_id, "dataUrl": blobs[5][1]}]},
            ],
        }

    # Async collect -> prepare -> apply flow
    sess_async = _build_session("sess-652-async")
    chat._sessions.append(sess_async)
    jobs = collect_legacy_image_migration_jobs([sess_async], fallback_tenant_id="t-1")
    assert len(jobs) == 6
    migrated = prepare_legacy_image_migrations(chat, jobs)
    assert len(migrated) == 6
    apply_legacy_image_migrations_on_loop(sess_async, migrated, fallback_tenant_id="t-1")

    async_ids = [msg["images"][0]["id"] for msg in sess_async["messages"]]
    assert len(set(async_ids)) == 6
    assert async_ids[3] == "dup-m4-1-3"
    for idx, img_id in enumerate(async_ids):
        assert is_canonical_chat_image_id(img_id)
        assert "dataUrl" not in sess_async["messages"][idx]["images"][0]
        _, stored_bytes = await chat.get_session_image_async(
            "sess-652-async", img_id, tenant_id="t-1", is_admin=True
        )
        assert stored_bytes == blobs[idx][0]

    # Sync migration flow produces the exact same deterministic IDs and preserves every payload
    sess_sync = _build_session("sess-652-sync")
    chat._sessions.append(sess_sync)
    migrate_legacy_message_images(chat, sess_sync, fallback_tenant_id="t-1")

    sync_ids = [msg["images"][0]["id"] for msg in sess_sync["messages"]]
    assert sync_ids == async_ids
    for idx, img_id in enumerate(sync_ids):
        _, stored_bytes = chat.get_session_image(
            "sess-652-sync", img_id, tenant_id="t-1", is_admin=True
        )
        assert stored_bytes == blobs[idx][0]


def test_whtest_653_session_and_list_responses_emit_server_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-653: Both list (`GET /api/v1/chat/sessions`) and detail (`GET /api/v1/chat/sessions/{id}`)
    responses emit ISO-8601 `serverNow` at the response/session level even when no pending approval
    cards exist, without mutating persistent `self._sessions` entries.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    with TestClient(app) as admin:
        _login(admin)
        created = admin.post("/api/v1/chat/sessions", json={"title": "Plain Clock Session"}).json()
        sid = created["id"]

        listed = admin.get("/api/v1/chat/sessions").json()
        assert listed.get("serverNow")
        datetime.fromisoformat(listed["serverNow"])
        listed_item = next(item for item in listed["items"] if item["id"] == sid)
        assert listed_item.get("serverNow")
        datetime.fromisoformat(listed_item["serverNow"])

        detail = admin.get(f"/api/v1/chat/sessions/{sid}").json()
        assert detail.get("serverNow")
        datetime.fromisoformat(detail["serverNow"])

        sync_list = rt.core.chat.list_sessions(
            owner_user_id="u-admin", tenant_id="t-1", is_admin=True
        )
        assert sync_list.get("serverNow")
        datetime.fromisoformat(sync_list["serverNow"])
        sync_item = next(item for item in sync_list["items"] if item["id"] == sid)
        assert sync_item.get("serverNow")
        datetime.fromisoformat(sync_item["serverNow"])

        sync_detail = rt.core.chat.get_session(
            sid, owner_user_id="u-admin", tenant_id="t-1", is_admin=True
        )
        assert sync_detail.get("serverNow")
        datetime.fromisoformat(sync_detail["serverNow"])

        stored = next(s for s in rt.core.chat._sessions if s["id"] == sid)
        assert "serverNow" not in stored
