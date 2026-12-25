"""Tests for project-scoped private custom LLM models (`/api/v1/projects/{project_id}/models*`).

Covers:
1. CRUD, case-insensitive name uniqueness per project, cross-project same-name allowed,
   partial enable/disable toggle preserving encrypted credentials, and archived project write block.
2. Strict RBAC & tenant/member isolation (project.view read-only vs project.policy.manage write).
3. AES-256-GCM encryption at rest (`credentials_enc` ciphertext, zero plaintext in `config_json`,
   API responses, or `oplogs`).
4. Strict project visibility isolation:
   - Never exposed in platform `GET /api/v1/ai/models`, `/api/v1/ai/models?project_scope=true` (no project_id),
     `/api/v1/projects/options`, `/api/v1/search`, or other projects.
   - Usable ONLY inside its owning project (project-scoped `GET /api/v1/ai/models?project_scope=true&project_id=A`,
     project-layer chat turns, project default model, `mode=custom` with empty platform allowlist,
     `one_shot_generator` for version change docs, and project-scoped plugin bridge AI).
   - Cross-project / platform-layer explicit `pmdl-*` requests fail closed (404).
5. Deleting a project model clears dangling `policy.models.defaultModelId`; deleting a project cascades
   and removes all `core_project_models` rows for that project only.
6. Endpoint probes (`test`, `{id}/test`, `fetch-models`) with mocked HTTP and same-endpoint credential guard.
7. PostgreSQL persistence & restart survival (when `postgres_test_dsn` is available).
"""

from __future__ import annotations

import json
import os
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import pytest
from fastapi.testclient import TestClient
from wharttest_contracts import AgentScopeRunner, CreateSessionInput, RuntimeEvent, TurnInput
from wharttest_server import create_app
from wharttest_services.persistence import CORE_SCHEMA_DDL
from wharttest_services.pg_driver import PostgresWireConnection
from wharttest_services.project_config.secretbox import MasterKey, SecretBox
from wharttest_services.project_config.service import CoreProjectConfigService
from wharttest_services.project_config.store import PgConfigStore


def _make_memory_app(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_REQUIRE_AUTH", "0")
    app = create_app()
    rt = app.state.runtime
    return app, rt


def _create_project(client: TestClient, *, key: str, name: str) -> str:
    res = client.post("/api/v1/projects", json={"key": key, "name": name})
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _model_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "Proj Private DeepSeek",
        "provider": "DeepSeek",
        "vendor": "openai-completions",
        "modelId": "deepseek-v4.1-flash",
        "modelType": "chat",
        "baseUrl": "https://private.example.com/v1",
        "apiKey": "sk-proj-secret-abcdef123456",
        "contextWindow": "128K",
        "enabled": True,
        "reasoningLevels": ["off", "low", "medium", "high"],
        "defaultReasoningLevel": "high",
        "customHeaders": {"X-Project-Auth": "hdr-secret-9999"},
    }
    base.update(overrides)
    return base


class _CaptureRunner(AgentScopeRunner):
    """Lightweight fake AgentScopeRunner capturing the exact `modelConfig` passed to the LLM."""

    def __init__(self) -> None:
        self.captured_inputs: list[CreateSessionInput] = []

    async def close_all(self) -> None:
        return None

    async def create_session(self, input: CreateSessionInput) -> Any:
        self.captured_inputs.append(input)
        runner = self

        class _FakeSession:
            native_session_id = f"native-{len(runner.captured_inputs)}"

            async def run_turn(self, turn: TurnInput):
                model_cfg = input.metadata.get("modelConfig") or {}
                sid = self.native_session_id
                yield RuntimeEvent(
                    type="text.delta",
                    session_id=sid,
                    at="2026-12-02T00:00:00Z",
                    data={"delta": f"echo:{model_cfg.get('id')}:{model_cfg.get('apiKey')}"},
                )
                yield RuntimeEvent(
                    type="usage",
                    session_id=sid,
                    at="2026-12-02T00:00:00Z",
                    data={"inputTokens": 10, "outputTokens": 5, "totalTokens": 15},
                )
                yield RuntimeEvent(
                    type="turn.finished",
                    session_id=sid,
                    at="2026-12-02T00:00:00Z",
                    data={},
                )

            async def close(self) -> None:
                return None

        return _FakeSession()


def test_project_custom_model_crud_encryption_and_oplog_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        pid_a = _create_project(client, key="alpha", name="Alpha")
        pid_b = _create_project(client, key="beta", name="Beta")

        # Create in Project A
        res = client.post(f"/api/v1/projects/{pid_a}/models", json=_model_payload())
        assert res.status_code == 201, res.text
        created = res.json()
        mid = created["id"]
        assert mid.startswith("pmdl-")
        assert created["scope"] == "project"
        assert created["projectId"] == pid_a
        assert created["hasApiKey"] is True
        assert created["apiKeyMasked"] == "sk-p****3456"
        assert "apiKey" not in created
        assert "customHeaders" not in created
        assert created["customHeaderNames"] == ["X-Project-Auth"]
        assert "hdr-secret-9999" not in json.dumps(created)

        # Verify raw stored row encrypts credentials and keeps config_json free of secrets
        raw_row = rt.core.project_config._store.get_model("t-1", pid_a, mid)
        assert raw_row is not None
        assert raw_row["credentials_enc"].startswith("v1:")
        assert "sk-proj-secret-abcdef123456" not in raw_row["credentials_enc"]
        assert "sk-proj-secret-abcdef123456" not in raw_row["config_json"]
        assert "hdr-secret-9999" not in raw_row["credentials_enc"]
        assert "hdr-secret-9999" not in raw_row["config_json"]

        # Operation log omits request body for /api/v1/projects/{id}/models*
        logs = rt.core.oplogs.query(tenant_id="t-1", page=1, page_size=50)["items"]
        model_logs = [entry for entry in logs if f"/api/v1/projects/{pid_a}/models" in str(entry.get("path") or "")]
        assert model_logs, "expected oplog entry for project model write"
        dumped_logs = json.dumps(model_logs, ensure_ascii=False)
        assert "sk-proj-secret-abcdef123456" not in dumped_logs
        assert "hdr-secret-9999" not in dumped_logs

        # Duplicate name (case-insensitive) in same project -> 409
        dup = client.post(
            f"/api/v1/projects/{pid_a}/models",
            json=_model_payload(name="proj private deepseek"),
        )
        assert dup.status_code == 409
        dup_body = dup.json()
        assert (dup_body.get("code") or (dup_body.get("error") or {}).get("code")) == "model_name_conflict"

        # Same name in Project B -> allowed!
        res_b = client.post(f"/api/v1/projects/{pid_b}/models", json=_model_payload())
        assert res_b.status_code == 201
        assert res_b.json()["projectId"] == pid_b

        # Partial toggle preserves encrypted apiKey and customHeaders
        toggled = client.put(f"/api/v1/projects/{pid_a}/models/{mid}", json={"enabled": False})
        assert toggled.status_code == 200
        assert toggled.json()["enabled"] is False
        assert toggled.json()["hasApiKey"] is True
        assert toggled.json()["apiKeyMasked"] == "sk-p****3456"
        assert toggled.json()["customHeaderNames"] == ["X-Project-Auth"]

        # Re-enable
        reenabled = client.put(f"/api/v1/projects/{pid_a}/models/{mid}", json={"enabled": True})
        assert reenabled.status_code == 200
        assert reenabled.json()["enabled"] is True

        # Archived project blocks writes while GET remains readable
        assert client.post(f"/api/v1/projects/{pid_a}/archive").status_code == 200
        assert client.get(f"/api/v1/projects/{pid_a}/models").status_code == 200
        arch_create = client.post(
            f"/api/v1/projects/{pid_a}/models",
            json=_model_payload(name="After Archive"),
        )
        assert arch_create.status_code == 400
        arch_body = arch_create.json()
        assert (arch_body.get("code") or (arch_body.get("error") or {}).get("code")) == "project_archived"
        assert client.put(f"/api/v1/projects/{pid_a}/models/{mid}", json={"enabled": False}).status_code == 400
        assert client.delete(f"/api/v1/projects/{pid_a}/models/{mid}").status_code == 400


def test_project_custom_model_max_iters_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    """项目私有模型的「每轮最大步数」与平台模型池同一套规则：可选、1–100000（WHTEST-1218），留空回显 null，运行期记录原样带给回合侧。"""
    import asyncio

    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        pid = _create_project(client, key="iters", name="Iters")

        created = client.post(f"/api/v1/projects/{pid}/models", json=_model_payload(maxIters=12))
        assert created.status_code == 201, created.text
        mid = created.json()["id"]
        assert created.json()["maxIters"] == 12

        # 不带字段：回显 null（= 沿用对话侧缺省），不是写死的 8
        blank = client.post(f"/api/v1/projects/{pid}/models", json=_model_payload(name="Blank Iters"))
        assert blank.status_code == 201, blank.text
        blank_mid = blank.json()["id"]
        assert blank.json()["maxIters"] is None

        # 运行期记录（回合侧据此取每轮步数）带上该字段；局部更新保留、显式 null 清掉
        runtime = {m["id"]: m for m in asyncio.run(rt.core.project_config.list_project_models_runtime("t-1", pid))}
        assert runtime[mid]["maxIters"] == 12
        assert runtime[blank_mid].get("maxIters") is None
        toggled = client.put(f"/api/v1/projects/{pid}/models/{mid}", json={"enabled": False})
        assert toggled.status_code == 200
        assert toggled.json()["maxIters"] == 12
        cleared = client.put(f"/api/v1/projects/{pid}/models/{mid}", json={"maxIters": None})
        assert cleared.status_code == 200
        assert cleared.json()["maxIters"] is None
        assert {m["id"]: m for m in client.get(f"/api/v1/projects/{pid}/models").json()["items"]}[mid]["maxIters"] is None

        # 非法值保存即拒绝
        for bad in (0, 100001, "abc"):
            res = client.post(f"/api/v1/projects/{pid}/models", json=_model_payload(name=f"Bad {bad!r}", maxIters=bad))
            assert res.status_code == 400, f"maxIters={bad!r}: {res.status_code} {res.text}"
            body = res.json()
            assert (body.get("code") or (body.get("error") or {}).get("code")) == "invalid_model_param"


def test_project_custom_model_strict_visibility_and_runtime_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, rt = _make_memory_app(monkeypatch)
    fake_runner = _CaptureRunner()
    rt.agent_runner = fake_runner

    with TestClient(app) as client:
        # Platform global model
        plat = client.post(
            "/api/v1/ai/models",
            json={
                "id": "plat-global",
                "name": "Platform Global Model",
                "provider": "OpenAI",
                "modelId": "gpt-4o",
                "baseUrl": "https://api.openai.com/v1",
                "apiKey": "sk-platform-global-0000",
                "enabled": True,
                "isDefault": True,
            },
        )
        assert plat.status_code == 200

        pid_a = _create_project(client, key="alpha", name="Alpha")
        pid_b = _create_project(client, key="beta", name="Beta")

        # Select Alpha as user's current project to verify platform layer STILL hides Alpha's private model
        assert client.post(f"/api/v1/projects/{pid_a}/select").status_code == 200

        # Add private model to Alpha
        res_a = client.post(
            f"/api/v1/projects/{pid_a}/models",
            json=_model_payload(name="Alpha Secret Model", apiKey="sk-alpha-only-1111"),
        )
        assert res_a.status_code == 201
        mid_a = res_a.json()["id"]

        # 1) Platform global model list MUST NOT contain Alpha's model
        plat_ids = {m["id"] for m in client.get("/api/v1/ai/models").json()["items"]}
        assert "plat-global" in plat_ids
        assert mid_a not in plat_ids

        # 2) Platform-layer chat model list (`project_scope=true` without project_id) MUST NOT contain Alpha's model
        plat_scoped_ids = {
            m["id"] for m in client.get("/api/v1/ai/models?project_scope=true").json()["items"]
        }
        assert mid_a not in plat_scoped_ids

        # 3) Project policy options MUST NOT contain Alpha's model
        opt_ids = {m["id"] for m in client.get("/api/v1/projects/options").json()["models"]}
        assert mid_a not in opt_ids

        # 4) Global search MUST NOT return Alpha's private model
        search_res = client.get("/api/v1/search", params={"q": "Alpha Secret Model"})
        assert search_res.status_code == 200
        assert mid_a not in json.dumps(search_res.json())

        # 5) Project B MUST NOT see Alpha's model (management list or runtime list)
        assert client.get(f"/api/v1/projects/{pid_b}/models").json()["items"] == []
        beta_scoped_ids = {
            m["id"]
            for m in client.get(
                "/api/v1/ai/models", params={"project_scope": "true", "project_id": pid_b}
            ).json()["items"]
        }
        assert mid_a not in beta_scoped_ids

        # 6) Project A sees Alpha's model with scope="project"
        alpha_scoped = client.get(
            "/api/v1/ai/models", params={"project_scope": "true", "project_id": pid_a}
        ).json()["items"]
        alpha_by_id = {m["id"]: m for m in alpha_scoped}
        assert mid_a in alpha_by_id
        assert alpha_by_id[mid_a]["scope"] == "project"
        assert alpha_by_id[mid_a]["projectId"] == pid_a

        # 7) Platform-layer chat CANNOT invoke Alpha's private model (fail-closed 404)
        plat_sess = client.post(
            "/api/v1/chat/sessions", json={"title": "Platform Chat", "layer": "platform"}
        ).json()["id"]
        plat_msg = client.post(
            f"/api/v1/chat/sessions/{plat_sess}/messages",
            json={"content": "hi", "model": mid_a, "layer": "platform"},
        )
        assert plat_msg.status_code == 404

        # 8) Project B chat CANNOT invoke Alpha's private model (fail-closed 404)
        beta_sess = client.post(
            "/api/v1/chat/sessions",
            json={"title": "Beta Chat", "layer": "project", "projectId": pid_b},
        ).json()["id"]
        beta_msg = client.post(
            f"/api/v1/chat/sessions/{beta_sess}/messages",
            json={"content": "hi", "model": mid_a, "layer": "project", "projectId": pid_b},
        )
        assert beta_msg.status_code == 404

        # 9) Project A chat CAN invoke Alpha's private model with decrypted credentials
        alpha_sess = client.post(
            "/api/v1/chat/sessions",
            json={"title": "Alpha Chat", "layer": "project", "projectId": pid_a},
        ).json()["id"]
        alpha_msg = client.post(
            f"/api/v1/chat/sessions/{alpha_sess}/messages",
            json={"content": "hi", "model": mid_a, "layer": "project", "projectId": pid_a},
        )
        assert alpha_msg.status_code == 200, alpha_msg.text
        assert mid_a in alpha_msg.text
        assert fake_runner.captured_inputs
        last_cfg = fake_runner.captured_inputs[-1].metadata["modelConfig"]
        assert last_cfg["id"] == mid_a
        assert last_cfg["apiKey"] == "sk-alpha-only-1111"
        assert last_cfg["customHeaders"] == {"X-Project-Auth": "hdr-secret-9999"}

        # 10) Project A sets mode="custom" with ZERO platform models and defaultModelId = mid_a
        pol_res = client.put(
            f"/api/v1/projects/{pid_a}/policy",
            json={
                "models": {
                    "mode": "custom",
                    "allowedModelIds": [],
                    "defaultModelId": mid_a,
                }
            },
        )
        assert pol_res.status_code == 200
        alpha_only = client.get(
            "/api/v1/ai/models", params={"project_scope": "true", "project_id": pid_a}
        ).json()
        assert [m["id"] for m in alpha_only["items"]] == [mid_a]
        assert alpha_only["items"][0]["isDefault"] is True
        assert alpha_only["defaultChatModel"] == "Alpha Secret Model"

        # Project A chat without explicit model resolves mid_a automatically
        alpha_default_msg = client.post(
            f"/api/v1/chat/sessions/{alpha_sess}/messages",
            json={"content": "use default", "layer": "project", "projectId": pid_a},
        )
        assert alpha_default_msg.status_code == 200, alpha_default_msg.text
        assert fake_runner.captured_inputs[-1].metadata["modelConfig"]["id"] == mid_a

        # Project A one_shot_generator (used by version change docs) also resolves mid_a
        import asyncio

        from wharttest_contracts import OneShotInput

        alpha_runtime_models = asyncio.run(
            rt.core.project_config.list_project_models_runtime("t-1", pid_a)
        )
        gen = rt.core.chat.one_shot_generator(
            runner=fake_runner,
            ai_gateway=rt.core.ai_gateway,
            project_policy=rt.core.identity.get_project_policy(pid_a),
            tenant_id="t-1",
            project_id=pid_a,
            project_models=alpha_runtime_models,
        )
        assert gen.model_key() == "deepseek-v4.1-flash"
        one_shot_out = asyncio.run(gen(OneShotInput(system_prompt="sys", prompt="summarize")))
        assert mid_a in one_shot_out.text
        assert fake_runner.captured_inputs[-1].metadata["modelConfig"]["id"] == mid_a

        # Disabling mid_a blocks Project A from invoking it AND hides it from project_scope=true list
        assert client.put(f"/api/v1/projects/{pid_a}/models/{mid_a}", json={"enabled": False}).status_code == 200
        after_disable_scoped = client.get(
            "/api/v1/ai/models", params={"project_scope": "true", "project_id": pid_a}
        ).json()["items"]
        assert mid_a not in {m["id"] for m in after_disable_scoped}
        disabled_msg = client.post(
            f"/api/v1/chat/sessions/{alpha_sess}/messages",
            json={"content": "try disabled", "model": mid_a, "layer": "project", "projectId": pid_a},
        )
        assert disabled_msg.status_code == 403
        assert disabled_msg.json()["code"] == "model_disabled"

        # Deleting mid_a clears policy.models.defaultModelId on Project A
        assert client.delete(f"/api/v1/projects/{pid_a}/models/{mid_a}").status_code == 200
        proj_after = client.get(f"/api/v1/projects/{pid_a}").json()
        assert proj_after["policy"]["models"]["defaultModelId"] == ""


def test_project_custom_model_probes_and_same_endpoint_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _rt = _make_memory_app(monkeypatch)
    captured_requests: list[tuple[str, str, dict[str, str]]] = []

    def _fake_http(
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> tuple[int, str]:
        _ = (json_body, timeout)
        captured_requests.append((method, url, dict(headers or {})))
        if url.endswith("/models"):
            return 200, json.dumps({"data": [{"id": "deepseek-v4.1-flash"}, {"id": "qwen4-max"}]})
        return 200, json.dumps({"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr("wharttest_services.ai_gateway._http_request", _fake_http)

    with TestClient(app) as client:
        pid = _create_project(client, key="probe-proj", name="Probe Project")
        created = client.post(
            f"/api/v1/projects/{pid}/models",
            json=_model_payload(
                name="Probe Target",
                baseUrl="https://private.example.com/v1",
                apiKey="sk-saved-probe-key-8888",
            ),
        ).json()
        mid = created["id"]

        # Saved model connection test decrypts saved API key
        t1 = client.post(f"/api/v1/projects/{pid}/models/{mid}/test")
        assert t1.status_code == 200
        assert t1.json()["ok"] is True
        assert captured_requests[-1][2].get("Authorization") == "Bearer sk-saved-probe-key-8888"

        # Draft fetch-models with SAME endpoint inherits saved API key when apiKey is empty
        f1 = client.post(
            f"/api/v1/projects/{pid}/models/fetch-models",
            json={
                "id": mid,
                "vendor": "openai-completions",
                "baseUrl": "https://private.example.com/v1",
                "apiKey": "",
            },
        )
        assert f1.status_code == 200
        assert f1.json()["ok"] is True
        assert "deepseek-v4.1-flash" in f1.json()["models"]
        assert captured_requests[-1][2].get("Authorization") == "Bearer sk-saved-probe-key-8888"

        # Draft test pointing to a DIFFERENT host MUST NOT inherit saved API key!
        before_len = len(captured_requests)
        t2 = client.post(
            f"/api/v1/projects/{pid}/models/test",
            json={
                "id": mid,
                "name": "SSRF Attempt",
                "provider": "OpenAI",
                "vendor": "openai-completions",
                "modelId": "gpt-4o",
                "baseUrl": "https://attacker.example.org/v1",
                "apiKey": "",
            },
        )
        assert t2.status_code == 200
        assert t2.json()["ok"] is False
        assert t2.json().get("needsApiKey") is True
        assert len(captured_requests) == before_len  # never sent request with saved key!


def test_project_custom_model_rbac_and_cascade_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, rt = _make_memory_app(monkeypatch)
    with TestClient(app) as client:
        pid_a = _create_project(client, key="rbac-a", name="RBAC A")
        pid_b = _create_project(client, key="rbac-b", name="RBAC B")
        res_a = client.post(f"/api/v1/projects/{pid_a}/models", json=_model_payload(name="A Model"))
        res_b = client.post(f"/api/v1/projects/{pid_b}/models", json=_model_payload(name="B Model"))
        assert res_a.status_code == 201 and res_b.status_code == 201

        # Create a read-only member (only project.view, no project.policy.manage)
        monkeypatch.setattr(rt, "allowed", lambda perm: perm == "project.view")
        assert client.get(f"/api/v1/projects/{pid_a}/models").status_code == 200
        assert client.post(f"/api/v1/projects/{pid_a}/models", json=_model_payload(name="Denied")).status_code == 403
        assert (
            client.put(f"/api/v1/projects/{pid_a}/models/{res_a.json()['id']}", json={"enabled": False}).status_code
            == 403
        )
        assert client.delete(f"/api/v1/projects/{pid_a}/models/{res_a.json()['id']}").status_code == 403
        assert client.post(f"/api/v1/projects/{pid_a}/models/{res_a.json()['id']}/test").status_code == 403

        # Restore admin and delete Project A -> cascades Project A models, keeps Project B models
        monkeypatch.undo()
        del_proj = client.delete(f"/api/v1/projects/{pid_a}")
        assert del_proj.status_code == 200
        assert rt.core.project_config._store.list_models("t-1", pid_a) == []
        remaining_b = client.get(f"/api/v1/projects/{pid_b}/models").json()["items"]
        assert len(remaining_b) == 1
        assert remaining_b[0]["name"] == "B Model"


def _make_ephemeral_pg_db(postgres_test_dsn: str, db_name: str):
    parts = urlsplit(postgres_test_dsn)
    admin_dsn = urlunsplit((parts.scheme, parts.netloc, "/postgres", "", ""))
    target_dsn = urlunsplit((parts.scheme, parts.netloc, f"/{db_name}", "", ""))
    with PostgresWireConnection(admin_dsn, timeout=5.0) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        conn.execute(f'CREATE DATABASE "{db_name}"')
    with PostgresWireConnection(target_dsn, timeout=5.0) as conn:
        conn.executescript(CORE_SCHEMA_DDL)
    return admin_dsn, target_dsn


@pytest.mark.asyncio
async def test_project_custom_models_pg_persistence_and_restart_survival(
    postgres_test_dsn: str,
) -> None:
    db_name = f"wht_proj_models_{os.urandom(4).hex()}"
    admin_dsn, target_dsn = _make_ephemeral_pg_db(postgres_test_dsn, db_name)
    master = MasterKey(key=b"\x42" * 32, kid="deadbeef", source="memory")
    try:
        box1 = SecretBox()
        box1.bind(lambda: master)
        svc1 = CoreProjectConfigService(store=PgConfigStore(target_dsn), secret_box=box1)
        created = await svc1.create_project_model(
            "t-1",
            "proj-pg",
            ("u-admin", "Admin"),
            _model_payload(name="PG Private Model", apiKey="sk-pg-persist-7777"),
            recheck=lambda: "t-1",
        )
        mid = created["id"]

        # Verify raw PG row stores ciphertext only (no plaintext apiKey)
        with PostgresWireConnection(target_dsn, timeout=5.0) as conn:
            rows = conn.execute(
                "SELECT id, name, config_json, credentials_enc FROM core_project_models WHERE id = ?",
                (mid,),
            )
        assert len(rows) == 1
        assert "sk-pg-persist-7777" not in rows[0]["config_json"]
        assert rows[0]["credentials_enc"].startswith("v1:")

        # Simulate process restart with brand-new service & store instance pointing at same PG DB
        box2 = SecretBox()
        box2.bind(lambda: master)
        svc2 = CoreProjectConfigService(store=PgConfigStore(target_dsn), secret_box=box2)
        listed = await svc2.list_project_models("t-1", "proj-pg")
        assert len(listed) == 1
        assert listed[0]["id"] == mid
        assert listed[0]["hasApiKey"] is True
        assert listed[0]["apiKeyMasked"] == "sk-p****7777"
        assert "apiKey" not in listed[0]

        runtime_models = await svc2.list_project_models_runtime("t-1", "proj-pg")
        assert len(runtime_models) == 1
        assert runtime_models[0]["apiKey"] == "sk-pg-persist-7777"
        assert runtime_models[0]["customHeaders"] == {"X-Project-Auth": "hdr-secret-9999"}
        assert runtime_models[0]["scope"] == "project"
        assert runtime_models[0]["projectId"] == "proj-pg"
    finally:
        with PostgresWireConnection(admin_dsn, timeout=5.0) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)')


def test_disabled_platform_model_hidden_from_chat_scope_and_blocked_at_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disabling a platform model must:
    1. Keep it visible in admin `GET /api/v1/ai/models` (for re-enabling) while clearing & promoting `isDefault`.
    2. Exclude it from `GET /api/v1/ai/models?project_scope=true` (chat & quickchat selector).
    3. Reject explicit chat invocations with 403 `model_disabled` instead of calling upstream.
    4. Allow an enabled project-private model sharing the same name/modelId to win inside its project.
    """
    app, rt = _make_memory_app(monkeypatch)
    fake_runner = _CaptureRunner()
    monkeypatch.setattr(rt, "agent_runner", fake_runner)

    with TestClient(app) as client:
        pid = _create_project(client, key="same-name-proj", name="Same Name Proj")

        # Seed two platform models: glm-5-3-flash (default) and deepseek-chat
        r1 = client.post(
            "/api/v1/ai/models",
            json={
                "id": "glm-5-3-flash",
                "name": "glm-5.3-flash",
                "provider": "NewAPI",
                "vendor": "openai-completions",
                "modelId": "glm-5.3-flash",
                "modelType": "chat",
                "baseUrl": "https://old-platform.example.com/v1",
                "apiKey": "sk-plat-glm-1111",
                "enabled": True,
                "isDefault": True,
            },
        )
        assert r1.status_code == 200
        r2 = client.post(
            "/api/v1/ai/models",
            json={
                "id": "deepseek-chat",
                "name": "deepseek-v4.1-flash",
                "provider": "DeepSeek",
                "vendor": "openai-completions",
                "modelId": "deepseek-v4.1-flash",
                "modelType": "chat",
                "baseUrl": "https://ds.example.com/v1",
                "apiKey": "sk-plat-ds-2222",
                "enabled": True,
                "isDefault": False,
            },
        )
        assert r2.status_code == 200

        # Disable platform glm-5-3-flash -> isDefault moves to deepseek-chat
        tog = client.put("/api/v1/ai/models/glm-5-3-flash", json={"enabled": False})
        assert tog.status_code == 200
        assert tog.json()["enabled"] is False
        assert tog.json()["isDefault"] is False

        # Admin pool still sees both, but defaultChatModel is the enabled model (not the disabled one)
        admin_pool = client.get("/api/v1/ai/models").json()
        assert {m["id"] for m in admin_pool["items"]} == {"glm-5-3-flash", "deepseek-chat"}
        assert admin_pool["defaultChatModel"] == "deepseek-v4.1-flash"

        # Chat / QuickChat scoped list excludes disabled platform model completely
        scoped_pool = client.get("/api/v1/ai/models", params={"project_scope": "true"}).json()
        assert [m["id"] for m in scoped_pool["items"]] == ["deepseek-chat"]
        assert scoped_pool["defaultChatModel"] == "deepseek-v4.1-flash"

        # Explicit platform-layer chat request naming disabled model fails closed with 403 model_disabled
        plat_sess = client.post(
            "/api/v1/chat/sessions", json={"title": "Platform Disabled Check", "layer": "platform"}
        ).json()["id"]
        blocked = client.post(
            f"/api/v1/chat/sessions/{plat_sess}/messages",
            json={"content": "hi", "model": "glm-5-3-flash", "layer": "platform"},
        )
        assert blocked.status_code == 403
        assert blocked.json()["code"] == "model_disabled"
        assert fake_runner.captured_inputs == []

        # Create an enabled project custom model with the SAME name/modelId ("glm-5.3-flash")
        proj_created = client.post(
            f"/api/v1/projects/{pid}/models",
            json=_model_payload(
                name="glm-5.3-flash",
                modelId="glm-5.3-flash",
                baseUrl="https://project-aigw.example.com/v1",
                apiKey="sk-proj-glm-9999",
            ),
        )
        assert proj_created.status_code == 201
        pmid = proj_created.json()["id"]

        # Inside project, scoped list shows enabled project glm-5.3-flash + enabled platform deepseek,
        # NOT the disabled platform glm-5-3-flash
        proj_scoped = client.get(
            "/api/v1/ai/models", params={"project_scope": "true", "project_id": pid}
        ).json()["items"]
        assert {m["id"] for m in proj_scoped} == {pmid, "deepseek-chat"}

        # Requesting "glm-5.3-flash" inside project resolves the enabled project model (NOT disabled platform one)
        proj_sess = client.post(
            "/api/v1/chat/sessions",
            json={"title": "Proj Same Name", "layer": "project", "projectId": pid},
        ).json()["id"]
        ok_msg = client.post(
            f"/api/v1/chat/sessions/{proj_sess}/messages",
            json={"content": "hi", "model": "glm-5.3-flash", "layer": "project", "projectId": pid},
        )
        assert ok_msg.status_code == 200, ok_msg.text
        assert fake_runner.captured_inputs[-1].metadata["modelConfig"]["id"] == pmid
        assert fake_runner.captured_inputs[-1].metadata["modelConfig"]["apiKey"] == "sk-proj-glm-9999"
