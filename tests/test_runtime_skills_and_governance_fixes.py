"""Regression tests for runtime plugin nav caching/degradation, fail-closed AI opt-in,
unique project slugs, dashboard metrics, skills import hardening, approval cleanup,
disabled fallback model validation, and notification docstrings/noqa comments.
"""

from __future__ import annotations

import ast
import io
import zipfile
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from pydantic import BaseModel
from wharttest_ai import (
    PLATFORM_TOOL_REGISTRY,
    DefaultAgentScopeRunner,
    define_tool,
    register_platform_tool,
)
from wharttest_ai.toolkit_bridge import build_agent_toolkit
from wharttest_ai.tools import platform_tool_bus
from wharttest_contracts import (
    CompositionProject,
    CompositionResponse,
    CompositionTenant,
    CompositionUser,
    CreateSessionInput,
    ServiceError,
    SlotItem,
)
from wharttest_services import apply_nav_placements_to_composition
from wharttest_services.governance import CoreApprovalService
from wharttest_services.plugin_nav_store import PgPluginNavPlacementStore


class _DummyInput(BaseModel):
    q: str = "ok"


def _login(client: TestClient, email: str, password: str) -> None:
    resp = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text


def _make_skill_zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_whtest_538_and_540_nav_store_tenant_cache_and_graceful_read_degradation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-538 & WHTEST-540:
    1. `PgPluginNavPlacementStore` caches tenant placements in memory (avoiding N+1 PG queries)
       and invalidates immediately on `upsert` / `delete`.
    2. When PG nav store raises `plugin_nav_store_unavailable`, read endpoints (`composition`,
       `market/plugins`, `projects/options`, `dashboard/overview`) degrade gracefully to 200
       using last-good cache or manifest defaults, while write endpoints stay fail-closed 503.
    """
    import wharttest_services.plugin_nav_store as nav_mod

    select_count = 0
    fail_pg = False

    class _StubPgConn:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            nonlocal select_count
            _ = params
            if fail_pg and not sql.startswith("SET statement_timeout"):
                raise OSError("connection refused")
            if "SELECT row_to_json" in sql:
                select_count += 1
                return []
            if sql.startswith("WITH deleted AS"):
                return [{"cnt": 1}]
            return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(nav_mod, "PostgresWireConnection", lambda *_a, **_kw: _StubPgConn())
    store = PgPluginNavPlacementStore()
    store._dsn = "postgresql://stub/nav"

    # First read hits PG once; subsequent reads for tenant or single plugins hit cache (0 extra SQL)
    assert store.list_for_tenant("t-1") == {}
    assert select_count == 1
    assert store.get("t-1", "com.acme.one") is None
    assert store.get("t-1", "com.acme.two") is None
    assert store.list_for_tenant("t-1") == {}
    assert select_count == 1

    # Upsert invalidates cache and updates last-good snapshot
    saved = store.upsert("t-1", "com.acme.one", {"scope": "project", "mode": "standalone"})
    assert saved["scope"] == "project"

    # Simulate PG outage: write fails closed (503), read falls back cleanly without raising
    fail_pg = True
    with pytest.raises(ServiceError) as exc_info:
        store.upsert("t-1", "com.acme.one", {"scope": "platform", "mode": "standalone"})
    assert exc_info.value.http_status == 503

    fallback_rows = store.list_for_tenant_or_fallback("t-1")
    assert fallback_rows["com.acme.one"]["scope"] == "project"
    assert store.list_for_tenant_or_fallback("t-cold-tenant") == {}

    # Full HTTP verification on composition / market / options when nav store is unavailable
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    rt.plugin_nav_store._dsn = "postgresql://unreachable/nav"

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        assert admin.get("/api/ui/composition").status_code == 200
        assert admin.get("/api/v1/market/plugins").status_code == 200
        assert admin.get("/api/v1/projects/options").status_code == 200
        assert admin.get("/api/v1/dashboard/overview").status_code == 200


@pytest.mark.asyncio
async def test_whtest_539_project_plugin_opt_in_resolver_failure_is_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-539: When `project_scoped_plugins_resolver` fails (e.g. cold PG 503), non-core
    plugin AI tools are denied fail-closed instead of being silently allowed under `mode='all'`.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    try:
        plug_tool = define_tool(
            domain="projplug",
            action="query",
            description="Project plugin query",
            input_model=_DummyInput,
            handler=lambda a: a.q,
            mode="读",
        )
        core_tool = define_tool(
            domain="coreprobe",
            action="ping",
            description="Core probe",
            input_model=_DummyInput,
            handler=lambda a: a.q,
            mode="读",
        )
        register_platform_tool(plug_tool, owner="com.acme.scopedplug")
        register_platform_tool(core_tool, owner="wharttest.core.identity")

        def _failing_resolver(_tid: str) -> set[str]:
            raise ServiceError("plugin_nav_store_unavailable", "PG down", http_status=503)

        runner = DefaultAgentScopeRunner(
            tool_bus=platform_tool_bus(),
            project_scoped_plugins_resolver=_failing_resolver,
        )
        sess = await runner.create_session(
            CreateSessionInput(
                tenant_id="t-1",
                project_id="p-1",
                metadata={"projectPolicy": {"plugins": {"mode": "all", "pluginRules": {}}}},
            )
        )
        enriched = sess._enrich_project_policy({"plugins": {"mode": "all", "pluginRules": {}}})
        assert enriched is not None
        assert enriched["plugins"].get("optInUnavailable") is True

        built = build_agent_toolkit(tool_bus=platform_tool_bus(), project_policy=enriched)
        assert plug_tool.name not in built.tool_meta
        assert core_tool.name in built.tool_meta
        await runner.close_all()
    finally:
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("direct", "com.acme.scopedplug")
        PLATFORM_TOOL_REGISTRY.remove_all_for_owner("direct", "wharttest.core.identity")


def test_whtest_541_manifest_slug_respected_and_colliding_project_slugs_disambiguated() -> None:
    """WHTEST-541: Explicit `data.slug` is honored, and colliding `/cases` project plugins
    receive deterministic unique slugs across both `project.nav.item` and `project.page.route`.
    """
    comp = CompositionResponse(
        etag="c-1-test",
        generated_at="2026-01-01T00:00:00Z",
        expires_at="2026-01-01T00:05:00Z",
        user=CompositionUser(id="u-1", display_name="Admin"),
        tenant=CompositionTenant(id="t-1", name="Tenant"),
        project=CompositionProject(id="p-1", name="Proj"),
        slots={
            "project.nav.item": [
                SlotItem(
                    id="com.acme.alpha.nav",
                    label="Alpha Cases",
                    order=10,
                    contract="project.nav.item@1",
                    path="/cases",
                    data={"pluginId": "com.acme.alpha"},
                ),
                SlotItem(
                    id="com.acme.beta.nav",
                    label="Beta Cases",
                    order=20,
                    contract="project.nav.item@1",
                    path="/cases",
                    data={"pluginId": "com.acme.beta"},
                ),
                SlotItem(
                    id="com.acme.gamma.nav",
                    label="Gamma Custom",
                    order=30,
                    contract="project.nav.item@1",
                    path="/ignored-path",
                    data={"pluginId": "com.acme.gamma", "slug": "custom-suite"},
                ),
            ],
            "project.page.route": [
                SlotItem(
                    id="com.acme.alpha.page",
                    label="Alpha Cases",
                    order=10,
                    contract="project.page.route@1",
                    path="/cases",
                    data={"pluginId": "com.acme.alpha"},
                ),
                SlotItem(
                    id="com.acme.beta.page",
                    label="Beta Cases",
                    order=20,
                    contract="project.page.route@1",
                    path="/cases",
                    data={"pluginId": "com.acme.beta"},
                ),
                SlotItem(
                    id="com.acme.gamma.page",
                    label="Gamma Custom",
                    order=30,
                    contract="project.page.route@1",
                    path="/ignored-path",
                    data={"pluginId": "com.acme.gamma", "slug": "custom-suite"},
                ),
            ],
        },
        routes=[],
        menu=[],
    )
    out = apply_nav_placements_to_composition(
        comp,
        resolve_placement=lambda _pid: (
            {"scope": "project", "mode": "standalone", "groupKey": ""},
            None,
        ),
        is_core_plugin=lambda _pid: False,
    )
    nav_by_id = {s.id: s for s in out.slots["project.nav.item"]}
    route_by_id = {s.id: s for s in out.slots["project.page.route"]}
    assert nav_by_id["com.acme.gamma.nav"].data["slug"] == "custom-suite"
    assert route_by_id["com.acme.gamma.page"].data["slug"] == "custom-suite"

    alpha_slug = nav_by_id["com.acme.alpha.nav"].data["slug"]
    beta_slug = nav_by_id["com.acme.beta.nav"].data["slug"]
    assert alpha_slug == "cases"
    assert beta_slug == "beta-cases"
    assert route_by_id["com.acme.alpha.page"].data["slug"] == alpha_slug
    assert route_by_id["com.acme.beta.page"].data["slug"] == beta_slug


def test_whtest_552_and_571_dashboard_builtin_tools_respect_node_rbac_and_enabled_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-552 & WHTEST-571:
    - Regular member WITHOUT `node.exec`/`node.manage` sees `tools.builtin == 2` even when project
      `allowedNodeIds` is non-empty.
    - Member WITH `node.exec` + bound node + 1 enabled skill sees `2 + 6 + 2 = 10` built-in tools.
    """
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    with TestClient(app) as admin, TestClient(app) as viewer, TestClient(app) as exec_member:
        _login(admin, "admin@admin.com", "123456")
        tok = admin.post("/api/v1/nodes/tokens", json={"name": "Node 1"}).json()["registrationToken"]
        node_id = admin.post(
            "/api/v1/nodes/register",
            json={"registrationToken": tok, "name": "Node 1", "os": "linux", "arch": "amd64"},
        ).json()["nodeId"]

        r_view = admin.post(
            "/api/v1/roles",
            json={"name": "Viewer", "code": "r_view_552", "permissions": ["project.view"]},
        ).json()["id"]
        r_exec = admin.post(
            "/api/v1/roles",
            json={"name": "Exec", "code": "r_exec_552", "permissions": ["project.view", "node.exec"]},
        ).json()["id"]
        u_view = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "v552@example.com",
                "displayName": "V552",
                "role": r_view,
                "initialPassword": "UserPass@12345",
            },
        ).json()
        u_exec = admin.post(
            "/api/v1/users/invite",
            json={
                "email": "e552@example.com",
                "displayName": "E552",
                "role": r_exec,
                "initialPassword": "UserPass@12345",
            },
        ).json()
        proj = admin.post(
            "/api/v1/projects",
            json={
                "name": "Node Skill Proj",
                "key": "ns-proj",
                "members": [
                    {"name": u_view["displayName"], "userId": u_view["id"]},
                    {"name": u_exec["displayName"], "userId": u_exec["id"]},
                ],
                "policy": {"nodes": {"allowedNodeIds": [node_id]}},
            },
        ).json()
        pid = proj["id"]

        from wharttest_ai.builtin_tools import list_builtin_tool_metadata

        # Base built-in tools always available to a regular viewer (quickchat + memory + wakeup + project_discovery)
        base_builtin = len(
            [
                b
                for b in list_builtin_tool_metadata()
                if b.get("scope") not in ("node", "skill", "plugin_builder")
            ]
        )

        _login(viewer, "v552@example.com", "UserPass@12345")
        viewer.post(f"/api/v1/projects/{pid}/select")
        assert viewer.get("/api/v1/dashboard/overview").json()["tools"]["builtin"] == base_builtin

        _login(exec_member, "e552@example.com", "UserPass@12345")
        exec_member.post(f"/api/v1/projects/{pid}/select")
        # Node allowed + node.exec, still 0 skills -> base + 6 (node)
        assert exec_member.get("/api/v1/dashboard/overview").json()["tools"]["builtin"] == base_builtin + 6

        # Install 1 enabled skill -> viewer gets +1 (skill_read_file), exec_member gets +6 (node) + 2 (skill)
        admin.post(
            "/api/v1/ai/skills",
            json={"id": "s-demo", "name": "Demo Skill", "instructions": "Follow checklist."},
        )
        assert viewer.get("/api/v1/dashboard/overview").json()["tools"]["builtin"] == base_builtin + 1
        assert exec_member.get("/api/v1/dashboard/overview").json()["tools"]["builtin"] == base_builtin + 8


def test_whtest_556_557_558_skills_import_hardening_caching_and_id_length_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-556, WHTEST-557 & WHTEST-558:
    - File/dir collision in zip or folder import and corrupt CRC zip return 400 (never 500).
    - 300-char `skillId` on `/api/v1/ai/skills` and `/api/v1/ai/skills/import` returns 400 `invalid_skill_id`.
    - `list_skills` uses stored counts without walking disk, and `get_skill_detail` caps `SKILL.md` preview.
    """
    import wharttest_services.ai_gateway.skills as gw_skills_mod

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)

    valid_md = b"---\nname: Safe Skill\ndescription: demo\n---\n\nRun checks.\n"
    collide_zip = _make_skill_zip({"SKILL.md": valid_md, "foo": b"file", "foo/bar.txt": b"nested"})

    # Corrupt CRC inside zip entry payload
    raw_good_zip = bytearray(_make_skill_zip({"SKILL.md": valid_md, "scripts/a.py": b"print('hello world')\n" * 20}))
    raw_good_zip[-30] ^= 0xFF

    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")

        # 1. File/dir collision in zip -> 400
        r_col = admin.post(
            "/api/v1/ai/skills/import",
            files={"file": ("collide.zip", collide_zip, "application/zip")},
        )
        assert r_col.status_code == 400
        assert r_col.json()["code"] == "skill_package_invalid"

        # 2. Corrupt zip stream -> 400
        r_crc = admin.post(
            "/api/v1/ai/skills/import",
            files={"file": ("corrupt.zip", bytes(raw_good_zip), "application/zip")},
        )
        assert r_crc.status_code == 400

        # 3. Folder import with parent/child path conflict -> 400
        r_folder_col = admin.post(
            "/api/v1/ai/skills/import",
            data={"pathsJson": '["SKILL.md", "f/a", "f/a/b.txt"]'},
            files=[
                ("files", ("SKILL.md", valid_md, "text/markdown")),
                ("files", ("a", b"1", "text/plain")),
                ("files", ("b.txt", b"2", "text/plain")),
            ],
        )
        assert r_folder_col.status_code == 400

        # 4. Oversized 300-char skillId -> 400 invalid_skill_id (never 500 OSError)
        long_id = "a" * 300
        r_long_create = admin.post(
            "/api/v1/ai/skills",
            json={"id": long_id, "name": "Long", "instructions": "body"},
        )
        assert r_long_create.status_code == 400
        assert r_long_create.json()["code"] == "invalid_skill_id"

        r_long_import = admin.post(
            "/api/v1/ai/skills/import",
            data={"skillId": long_id},
            files={"file": ("ok.zip", _make_skill_zip({"SKILL.md": valid_md}), "application/zip")},
        )
        assert r_long_import.status_code == 400
        assert r_long_import.json()["code"] == "invalid_skill_id"

        # 5. Valid skill import caches fileCount/scriptCount so list_skills never calls summarize_skill_files
        ok_zip = _make_skill_zip({"SKILL.md": valid_md, "scripts/run.py": b"print(1)\n"})
        r_ok = admin.post(
            "/api/v1/ai/skills/import",
            data={"skillId": "cached-skill"},
            files={"file": ("ok.zip", ok_zip, "application/zip")},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["fileCount"] == 2
        assert r_ok.json()["scriptCount"] == 1

        def _forbid_summarize(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise AssertionError("list_skills should not scan disk when fileCount/scriptCount are stored")

        orig_sum = gw_skills_mod.summarize_skill_files
        monkeypatch.setattr(gw_skills_mod, "summarize_skill_files", _forbid_summarize)
        listed = admin.get("/api/v1/ai/skills").json()
        assert listed["items"][0]["fileCount"] == 2
        monkeypatch.setattr(gw_skills_mod, "summarize_skill_files", orig_sum)

        # Oversized SKILL.md on disk is bounded to 256KB in get_skill_detail
        skill_md_on_disk = Path(app.state.runtime.core.ai_gateway._skills["cached-skill"]["path"]) / "SKILL.md"
        skill_md_on_disk.write_bytes(valid_md + (b"x" * (300 * 1024)))
        detail = admin.get("/api/v1/ai/skills/cached-skill").json()
        assert detail["markdownTruncated"] is True
        assert len(detail["markdown"].encode("utf-8")) <= 256 * 1024 + 4


def test_whtest_522_and_528_approval_cleanup_cap_and_disabled_fallback_model_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-522 & WHTEST-528:
    - Expired/reissued approval items transition to `expired` and `CoreApprovalService._items` is capped.
    - Saving a model with `fallbackEnabled=True` pointing to a disabled fallback model returns 400.
    """
    approvals = CoreApprovalService()
    created_ids: list[str] = []
    for i in range(CoreApprovalService.MAX_APPROVAL_ITEMS + 50):
        aid = approvals.create_request(approval_type="tool", subject=f"t-{i}").id
        created_ids.append(aid)
        if i < 60:
            assert approvals.expire_request(aid, reason="timeout") is True
    assert len(approvals._items) <= CoreApprovalService.MAX_APPROVAL_ITEMS
    last_id = created_ids[-1]
    assert approvals.expire_request(last_id, reason="reissued") is True
    assert approvals.get(last_id).state == "expired"

    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        admin.post(
            "/api/v1/ai/models",
            json={
                "id": "disabled-backup",
                "name": "Disabled Backup",
                "provider": "OpenAI",
                "modelId": "gpt-4o-mini",
                "baseUrl": "https://api.example.test/v1",
                "apiKey": "sk-123456",
                "enabled": False,
            },
        )
        bad_fb = admin.post(
            "/api/v1/ai/models",
            json={
                "id": "primary-m",
                "name": "Primary M",
                "provider": "OpenAI",
                "modelId": "gpt-4o",
                "baseUrl": "https://api.example.test/v1",
                "apiKey": "sk-123456",
                "enabled": True,
                "fallbackEnabled": True,
                "fallbackModel": "disabled-backup",
            },
        )
        assert bad_fb.status_code == 400
        assert bad_fb.json()["code"] == "invalid_fallback_model"


def test_whtest_575_notifications_docstrings_and_noqa_reasons_preserved() -> None:
    """WHTEST-575: Security/invariant docstrings and `# noqa: BLE001 - <reason>` comments exist."""
    notif_dir = Path("packages/services/src/wharttest_services/notifications")
    required_doc_markers = {
        "service_common.py": {
            "_single_line": "NUL",
            "_dedupe_object": "obj:",
            "_login_identifier": "钓鱼",
        },
        "service_config.py": {
            "stop": "STOP_DRAIN_SECONDS",
            "update_channel": "跨租户",
        },
        "service_dispatch.py": {
            "_fold_anonymous": "_anon",
        },
    }
    for fname, checks in required_doc_markers.items():
        source = (notif_dir / fname).read_text(encoding="utf-8")
        tree = ast.parse(source)
        funcs = {
            node.name: (ast.get_docstring(node) or "")
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for fn_name, marker in checks.items():
            assert marker in funcs.get(fn_name, ""), f"{fname}:{fn_name} missing docstring marker {marker!r}"

    for py_file in notif_dir.glob("*.py"):
        for lineno, line in enumerate(py_file.read_text(encoding="utf-8").splitlines(), 1):
            if "noqa: BLE001" in line:
                assert "-" in line.split("noqa: BLE001", 1)[1], (
                    f"{py_file.name}:{lineno} has bare `# noqa: BLE001` without reason comment"
                )


@pytest.mark.asyncio
async def test_whtest_608_plugin_nav_async_never_blocks_event_loop_while_io_lock_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHTEST-608: Holding `store._lock` (PG IO lock) in a worker thread must NEVER block the
    asyncio event loop during `get_cached`, cached `list_for_tenant_async`, or cold-miss
    `list_for_tenant_or_fallback_async`.
    """
    import asyncio
    import threading
    import time

    import wharttest_services.plugin_nav_store as nav_mod

    class _FastStubConn:
        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            _ = (sql, params)
            return []

        def close(self) -> None:
            pass

    monkeypatch.setattr(nav_mod, "PostgresWireConnection", lambda *_a, **_kw: _FastStubConn())
    store = PgPluginNavPlacementStore()
    store._dsn = "postgresql://stub/nav"
    # Warm up t-hot in cache; leave t-cold uncached
    assert store.list_for_tenant("t-hot") == {}

    held = threading.Event()
    release = threading.Event()

    def _hold_io_lock() -> None:
        with store._lock:
            held.set()
            release.wait(5.0)

    holder = threading.Thread(target=_hold_io_lock, daemon=True)
    holder.start()
    assert held.wait(2.0)

    ticks = 0
    stop_ticker = False

    async def _ticker() -> None:
        nonlocal ticks
        while not stop_ticker:
            await asyncio.sleep(0.01)
            ticks += 1

    ticker_task = asyncio.create_task(_ticker())
    try:
        # 1. Cache hit returns immediately without touching _lock
        t0 = time.perf_counter()
        assert store.get_cached("t-hot", "com.acme.alpha") == (True, None)
        assert await store.list_for_tenant_async("t-hot") == {}
        assert time.perf_counter() - t0 < 0.1

        # 2. Cold miss awaits worker thread in background while event loop keeps ticking freely
        miss_task = asyncio.create_task(store.list_for_tenant_async("t-cold"))
        await asyncio.sleep(0.15)
        assert ticks >= 5, f"event loop was blocked while IO lock was held (ticks={ticks})"
        release.set()
        assert await miss_task == {}
    finally:
        release.set()
        stop_ticker = True
        await ticker_task
        holder.join(2.0)


def test_whtest_609_and_610_and_611_multi_slugs_split_session_tokens_and_empty_role_perms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-609, WHTEST-610 & WHTEST-611:
    - Backend `apply_nav_placements_to_composition` preserves distinct slugs (`cases` and
      `recent-cases`) across multiple `project.nav.item`s pointing to one `project.page.route`.
    - Dashboard `tokens` reconciles session `inputTokens`/`outputTokens` when gateway counters
      were reset, keeping `input + output + unsplit == total` and `avgTokensPerCall` coherent.
    - Explicit empty-permission custom role (`permissions=[]`) stays `[]` after
      `sanitize_legacy_roles()`, whereas a bound legacy built-in role with only deprecated points
      receives the minimal `["project.view"]` fallback.
    """
    from wharttest_contracts import RoleCreateRequest, RoleRecord, RoleUpdateRequest
    from wharttest_services.identity import CoreIdentityService

    # 1. WHTEST-609 backend composition slug check
    comp = CompositionResponse(
        etag="c-609",
        generated_at="2026-01-01T00:00:00Z",
        expires_at="2026-01-01T00:05:00Z",
        user=CompositionUser(id="u-1", display_name="Admin"),
        tenant=CompositionTenant(id="t-1", name="Tenant"),
        project=CompositionProject(id="p-1", name="Proj"),
        slots={
            "project.nav.item": [
                SlotItem(
                    id="com.acme.alpha.nav1",
                    label="Cases",
                    order=10,
                    contract="project.nav.item@1",
                    path="/cases",
                    data={"pluginId": "com.acme.alpha"},
                ),
                SlotItem(
                    id="com.acme.alpha.nav2",
                    label="Recent Cases",
                    order=20,
                    contract="project.nav.item@1",
                    path="/recent-cases",
                    data={"pluginId": "com.acme.alpha"},
                ),
            ],
            "project.page.route": [
                SlotItem(
                    id="com.acme.alpha.page",
                    label="Cases Page",
                    order=10,
                    contract="project.page.route@1",
                    path="/cases",
                    data={"pluginId": "com.acme.alpha"},
                ),
            ],
        },
        routes=[],
        menu=[],
    )
    out = apply_nav_placements_to_composition(
        comp,
        resolve_placement=lambda _pid: ({"scope": "project", "mode": "standalone", "groupKey": ""}, None),
        is_core_plugin=lambda _pid: False,
    )
    assert [s.data["slug"] for s in out.slots["project.nav.item"]] == ["cases", "recent-cases"]

    # 2. WHTEST-611 explicit empty-permission role vs bound legacy built-in role
    identity = CoreIdentityService()
    zero_role = identity.create_role(RoleCreateRequest(name="Zero Access", code="zero_access"))
    zero_role = identity.update_role(
        zero_role.id,
        RoleUpdateRequest(permissions=[], module_tags=[]),
    )
    assert zero_role.permissions == []
    identity._roles["security"] = RoleRecord(
        id="security",
        code="security_auditor",
        name="安全测试",
        role_type="内置",
        permissions=["security.view", "security.agent"],
    )
    identity._users["u-sec"] = {"id": "u-sec", "tenantId": "t-1", "role": "security"}
    identity.sanitize_legacy_roles()
    assert identity._roles[zero_role.id].permissions == []
    assert identity._roles[zero_role.id].module_tags == []
    assert identity._roles["security"].permissions == ["project.view"]

    # 3. WHTEST-610 split-telemetry session reconciliation when gateway counters were cleared
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    rt.core.chat._sessions.append(
        {
            "id": "sess-split-restored",
            "title": "Restored Session",
            "tenantId": rt.core.identity.current_tenant_id,
            "ownerUserId": rt.core.identity.current_user_id,
            "stats": {
                "tokenTotal": 1000,
                "inputTokens": 600,
                "outputTokens": 400,
                "cacheReadTokens": 300,
                "cacheWriteTokens": 50,
            },
            "messages": [
                {"role": "assistant", "realLlm": True, "tokens": 500},
                {"role": "assistant", "realLlm": True, "tokens": 500},
            ],
        }
    )
    with TestClient(app) as admin:
        _login(admin, "admin@admin.com", "123456")
        ov = admin.get("/api/v1/dashboard/overview").json()
        assert ov["tokens"]["total"] == 1000
        assert ov["tokens"]["input"] == 600
        assert ov["tokens"]["output"] == 400
        assert ov["tokens"]["unsplit"] == 0
        assert ov["tokens"]["inputRatio"] == 60.0
        assert ov["tokens"]["outputRatio"] == 40.0
        assert ov["tokens"]["cacheHitRate"] == 50.0
        assert ov["ai"]["totalCalls"] == 2
        assert ov["tokens"]["avgTokensPerCall"] == 500
