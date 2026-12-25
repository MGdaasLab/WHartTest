from __future__ import annotations

import base64
import pickle
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, TurnInput

_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2ZkAAAAASUVORK5CYII="
)
_PNG_B64 = base64.b64encode(_PNG_BYTES).decode("ascii")
_PNG_DATA_URL = f"data:image/png;base64,{_PNG_B64}"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


class _InspectingSession:
    def __init__(self, session_input: CreateSessionInput, log: list[dict[str, Any]]) -> None:
        self.session_input = session_input
        self.log = log
        self.native_session_id = "inspect-session-1"
        self.closed = False

    async def run_turn(self, turn_input: TurnInput) -> AsyncIterator[RuntimeEvent]:
        self.log.append(
            {
                "project_id": self.session_input.project_id,
                "layer": self.session_input.metadata.get("layer"),
                "system_prompt": self.session_input.metadata.get("systemPrompt"),
                "images": list((turn_input.context or {}).get("images") or []),
            }
        )
        now = datetime.now(UTC).isoformat()
        yield RuntimeEvent(
            type="text.delta",
            session_id=self.native_session_id,
            at=now,
            data={"delta": "ok", "text": "ok"},
        )
        yield RuntimeEvent(
            type="turn.finished",
            session_id=self.native_session_id,
            at=now,
            data={"status": "completed"},
        )

    async def close(self) -> None:
        self.closed = True


class _InspectingRunner:
    def __init__(self, log: list[dict[str, Any]]) -> None:
        self.log = log
        self.created_sessions: list[_InspectingSession] = []

    async def create_session(self, input: CreateSessionInput) -> _InspectingSession:
        sess = _InspectingSession(input, self.log)
        self.created_sessions.append(sess)
        return sess

    async def close_all(self) -> None:
        return None


def test_whtest_526_external_disk_images_keep_snapshots_small_and_enforce_session_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for WHTEST-526:
    1. Image bytes are stored on disk under `<storage>/chat-images/...` and omitted from
       `list_sessions`, `done.session`, and `pickle.dumps(rt.core.chat.__dict__)`.
    2. `GET /api/v1/chat/sessions/{id}/images/{imgId}` enforces owner/tenant visibility and nosniff CSP.
    3. Legacy inline `dataUrl` in restored snapshots is lazily migrated to disk references.
    4. Deleting a chat session purges its image directory from disk, and completed turns close
       the ephemeral AgentScope session immediately.
    """
    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(storage_dir))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    log: list[dict[str, Any]] = []
    runner = _InspectingRunner(log)
    monkeypatch.setattr(rt, "agent_runner", runner)

    # Construct a ~256 KB valid PNG payload (header + padding) so snapshot bloat would be obvious
    large_png_bytes = _PNG_BYTES + (b"\x00" * (256 * 1024))
    large_b64 = base64.b64encode(large_png_bytes).decode("ascii")
    large_data_url = f"data:image/png;base64,{large_b64}"

    with TestClient(app) as admin, TestClient(app) as other_user:
        _login(admin, "admin@admin.com", "123456")
        admin.post(
            "/api/v1/ai/models",
            json={
                "id": "vision-m",
                "name": "Vision M",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "gpt-4o",
                "modelType": "chat",
                "baseUrl": "https://api.example.test/v1",
                "apiKey": "sk-test-123456",
                "enabled": True,
                "isDefault": True,
                "supportsVision": True,
            },
        )
        sess = admin.post("/api/v1/chat/sessions", json={"title": "多图会话"}).json()
        sid = sess["id"]

        sent = admin.post(
            f"/api/v1/chat/sessions/{sid}/messages",
            json={
                "content": "看这张大图",
                "model": "vision-m",
                "images": [{"id": "big-shot", "name": "big.png", "mediaType": "image/png", "dataUrl": large_data_url}],
            },
        )
        assert sent.status_code == 200, sent.text
        img_ref = sent.json()["userMessage"]["images"][0]
        assert "dataUrl" not in img_ref
        assert img_ref["bytes"] == len(large_png_bytes)

        # Completed turn immediately closed AgentScopeSession and stripped hydrated history
        assert runner.created_sessions[-1].closed is True
        assert "history" not in runner.created_sessions[-1].session_input.metadata

        # L1 pickle snapshot of CoreChatService is tiny (< 16 KB instead of > 340 KB)
        snapshot_blob = pickle.dumps(rt.core.chat.__dict__)
        assert len(snapshot_blob) < 16 * 1024
        assert large_b64[:64].encode("ascii") not in snapshot_blob

        # Owner can download raw image bytes with strict security headers
        dl = admin.get(img_ref["url"])
        assert dl.status_code == 200
        assert dl.content == large_png_bytes
        assert dl.headers.get("x-content-type-options") == "nosniff"
        assert "default-src 'none'" in dl.headers.get("content-security-policy", "")

        # Another non-admin user cannot read admin's chat session image (404)
        role_id = admin.post(
            "/api/v1/roles",
            json={
                "name": "Member",
                "code": "chat_img_member",
                "dataScope": "本项目",
                "permissions": ["project.view"],
                "assignable": True,
            },
        ).json()["id"]
        admin.post(
            "/api/v1/users/invite",
            json={
                "email": "other_chat@example.com",
                "displayName": "Other Chat",
                "role": role_id,
                "initialPassword": "UserPass@12345",
            },
        )
        _login(other_user, "other_chat@example.com", "UserPass@12345")
        assert other_user.get(img_ref["url"]).status_code == 404

        # Legacy inline dataUrl on restored session is lazily externalized on list/get
        rt.core.chat._sessions[0]["messages"][0]["images"] = [
            {"id": "legacy-inline", "name": "old.png", "mediaType": "image/png", "dataUrl": _PNG_DATA_URL}
        ]
        listed = admin.get("/api/v1/chat/sessions").json()["items"]
        migrated_ref = listed[0]["messages"][0]["images"][0]
        assert "dataUrl" not in migrated_ref
        assert admin.get(migrated_ref["url"]).content == _PNG_BYTES

        # Deleting the session removes its on-disk image directory
        sess_img_dir = storage_dir / "chat-images" / "t-1" / sid
        assert sess_img_dir.is_dir()
        assert admin.delete(f"/api/v1/chat/sessions/{sid}").status_code == 200
        assert not sess_img_dir.exists()


def test_whtest_511_session_layer_and_project_preserved_across_platform_and_project_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for WHTEST-511:
    1. A project-layer session opened in full `/app/chat` (which sends `layer='platform'` when on
       platform shell) retains `layer='project'`, its bound `projectId`, rendered `{{projectName}}`,
       and project memories across follow-up messages and context drawer queries.
    2. A platform-layer session opened from QuickChat inside a project (sending `layer='project'`)
       retains `layer='platform'` without silently binding to project prompts/memories.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    log: list[dict[str, Any]] = []
    monkeypatch.setattr(rt, "agent_runner", _InspectingRunner(log))

    rt.core.chat._prompts = [
        {
            "id": "p-proj",
            "name": "项目用例专家",
            "type": "case",
            "desc": "项目提示词",
            "content": "你正在协助项目「{{projectName}}」设计测试方案。",
            "isDefault": True,
            "enabled": True,
            "updated": "刚刚",
            "tokens": 0.5,
        }
    ]
    rt.core.chat._active_prompt_id = "p-proj"
    rt.core.chat._memories = [
        {"id": "m-1", "type": "project", "text": "核心风控接口超时阈值为 800ms", "source": "项目记忆"}
    ]

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        admin.post(
            "/api/v1/ai/models",
            json={
                "id": "chat-m",
                "name": "Chat M",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "gpt-4o-mini",
                "modelType": "chat",
                "baseUrl": "https://api.example.test/v1",
                "apiKey": "sk-test-123456",
                "enabled": True,
                "isDefault": True,
            },
        )
        proj = admin.post(
            "/api/v1/projects",
            json={"name": "风控结算中心", "key": "risk-settle", "description": "test"},
        ).json()
        pid = proj["id"]

        # 1. Create session in Project QuickChat (`layer='project'`, `projectId=pid`)
        proj_sess = admin.post(
            "/api/v1/chat/sessions",
            json={"title": "项目会话", "layer": "project", "projectId": pid},
        ).json()
        psid = proj_sess["id"]
        assert proj_sess["layer"] == "project"
        assert proj_sess["projectId"] == pid

        # Continue from `/app/chat` platform surface (even if client payload sends `layer='platform'`)
        r_followup = admin.post(
            f"/api/v1/chat/sessions/{psid}/messages",
            json={"content": "继续补充边界用例", "model": "chat-m", "layer": "platform"},
        )
        assert r_followup.status_code == 200, r_followup.text
        after_proj = admin.get(f"/api/v1/chat/sessions/{psid}").json()
        assert after_proj["layer"] == "project"
        assert after_proj["projectId"] == pid
        assert log[-1]["layer"] == "project"
        assert log[-1]["project_id"] == pid
        assert "风控结算中心" in log[-1]["system_prompt"]
        assert "800ms" in log[-1]["system_prompt"]

        # Context drawer for `psid` also honors session's `project` layer even if `layer=platform` is passed
        ctx_proj = admin.get(
            "/api/v1/chat/context", params={"session_id": psid, "layer": "platform"}
        ).json()
        assert any(g["id"] == "memory" for g in ctx_proj["groups"])

        # 2. Create session on Platform surface (`layer='platform'`), then send from Project QuickChat
        #    and from Platform surface (`currentProjectId=''`): unified chat always applies active prompt
        #    & memories while respecting live `currentProjectId` for {{projectName}} rendering.
        plat_sess = admin.post(
            "/api/v1/chat/sessions",
            json={"title": "平台会话", "layer": "platform"},
        ).json()
        plat_sid = plat_sess["id"]
        assert plat_sess["layer"] == "platform"

        r_plat_followup = admin.post(
            f"/api/v1/chat/sessions/{plat_sid}/messages",
            json={"content": "查询平台配置", "model": "chat-m", "layer": "project", "projectId": pid},
        )
        assert r_plat_followup.status_code == 200
        after_plat = admin.get(f"/api/v1/chat/sessions/{plat_sid}").json()
        assert after_plat["layer"] == "platform"
        assert log[-1]["layer"] == "platform"
        assert "风控结算中心" in log[-1]["system_prompt"]
        assert "800ms" in log[-1]["system_prompt"]

        r_neutral = admin.post(
            f"/api/v1/chat/sessions/{plat_sid}/messages",
            json={"content": "在平台页继续对话", "model": "chat-m", "currentProjectId": ""},
        )
        assert r_neutral.status_code == 200
        assert "风控结算中心" not in log[-1]["system_prompt"]
        assert "{{projectName}}" not in log[-1]["system_prompt"]
        assert "800ms" in log[-1]["system_prompt"]
