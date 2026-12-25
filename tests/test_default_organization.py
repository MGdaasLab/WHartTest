from __future__ import annotations

from wharttest_contracts import OrganizationRecord
from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.identity import (
    DEFAULT_ORGANIZATION_CODE,
    DEFAULT_ORGANIZATION_ID,
    DEFAULT_ORGANIZATION_NAME,
    CoreIdentityService,
)


def test_clean_baseline_has_a_single_default_root_organization() -> None:
    svc = CoreIdentityService()
    orgs = list(svc._organizations.values())
    assert len(orgs) == 1
    org = orgs[0]
    assert org.id == DEFAULT_ORGANIZATION_ID == "DEFAULT"
    assert org.code == DEFAULT_ORGANIZATION_CODE == "DEFAULT"
    assert org.name == DEFAULT_ORGANIZATION_NAME == "默认组织"
    assert org.is_root is True
    assert org.status == "启用"
    assert org.parent_id is None
    admin = svc._users["u-admin"]
    assert admin["orgId"] == DEFAULT_ORGANIZATION_ID
    assert admin["orgName"] == DEFAULT_ORGANIZATION_NAME
    assert svc._default_org_id == DEFAULT_ORGANIZATION_ID
    assert svc._organizations[DEFAULT_ORGANIZATION_ID].member_count == 1
    # 幂等：重复调用不会创建第二个组织，也不会改名。
    assert svc.ensure_default_organization() is False
    assert set(svc._organizations) == {DEFAULT_ORGANIZATION_ID}


def test_default_organization_backfilled_when_snapshot_has_no_orgs() -> None:
    # 老快照恢复后组织字典为空 -> 补建默认根组织并把内置管理员归入。
    svc = CoreIdentityService()
    svc._organizations.clear()
    svc._users["u-admin"]["orgId"] = ""
    svc._users["u-admin"]["orgName"] = ""
    svc._default_org_id = ""
    assert svc.ensure_default_organization() is True
    assert set(svc._organizations) == {DEFAULT_ORGANIZATION_ID}
    assert svc._users["u-admin"]["orgId"] == DEFAULT_ORGANIZATION_ID
    assert svc._default_org_id == DEFAULT_ORGANIZATION_ID


def test_existing_non_root_org_gets_a_default_root_and_is_adopted() -> None:
    # 线上库场景：已有 1 个用户手工创建的非根顶层组织（id/code=ORG-2045）-> 补出根组织并接管它。
    svc = CoreIdentityService()
    svc._organizations.clear()
    svc._organizations["ORG-2045"] = OrganizationRecord(
        id="ORG-2045",
        tenant_id="t-1",
        code="ORG-2045",
        name="1231231",
        leader="段先生",
        member_count=0,
        parent_id=None,
        is_root=False,
        status="启用",
        created_at="2026-11-22",
    )
    svc._users["u-admin"]["orgId"] = ""
    svc._users["u-admin"]["orgName"] = ""
    svc._default_org_id = ""

    assert svc.ensure_default_organization() is True
    assert set(svc._organizations) == {DEFAULT_ORGANIZATION_ID, "ORG-2045"}
    root = svc._organizations[DEFAULT_ORGANIZATION_ID]
    assert root.is_root is True
    assert root.parent_id is None
    adopted = svc._organizations["ORG-2045"]
    assert adopted.parent_id == DEFAULT_ORGANIZATION_ID
    assert adopted.name == "1231231"
    assert adopted.status == "启用"
    assert adopted.is_root is False
    assert svc._users["u-admin"]["orgId"] == DEFAULT_ORGANIZATION_ID
    assert svc._default_org_id == DEFAULT_ORGANIZATION_ID

    # 管理员已有有效归属时不被改写。
    svc2 = CoreIdentityService()
    svc2._organizations.clear()
    svc2._organizations["ORG-KEEP"] = OrganizationRecord(
        id="ORG-KEEP",
        tenant_id="t-1",
        code="ORG-KEEP",
        name="保留部门",
        leader="段先生",
        is_root=False,
        status="启用",
    )
    svc2._users["u-admin"]["orgId"] = "ORG-KEEP"
    svc2._users["u-admin"]["orgName"] = "保留部门"
    assert svc2.ensure_default_organization() is True
    assert svc2._organizations["ORG-KEEP"].parent_id == DEFAULT_ORGANIZATION_ID
    assert svc2._users["u-admin"]["orgId"] == "ORG-KEEP"


def test_backfill_adopts_only_top_level_organizations() -> None:
    svc = CoreIdentityService()
    svc._organizations.clear()
    svc._organizations["ORG-TOP"] = OrganizationRecord(
        id="ORG-TOP",
        tenant_id="t-1",
        code="ORG-TOP",
        name="顶层部门",
        leader="段先生",
        is_root=False,
        status="启用",
    )
    svc._organizations["ORG-CHILD"] = OrganizationRecord(
        id="ORG-CHILD",
        tenant_id="t-1",
        code="ORG-CHILD",
        name="子部门",
        leader="段先生",
        parent_id="ORG-TOP",
        is_root=False,
        status="停用",
    )
    svc._users["u-admin"]["orgId"] = "ORG-TOP"
    svc._users["u-admin"]["orgName"] = "顶层部门"

    assert svc.ensure_default_organization() is True
    assert svc._organizations["ORG-TOP"].parent_id == DEFAULT_ORGANIZATION_ID
    # 已有层级的子组织保持不变（上级仍是顶层部门，状态/成员不动）。
    assert svc._organizations["ORG-CHILD"].parent_id == "ORG-TOP"
    assert svc._organizations["ORG-CHILD"].status == "停用"
    assert svc._organizations["ORG-TOP"].member_count == 1
    assert svc._users["u-admin"]["orgId"] == "ORG-TOP"

    # 幂等：再次调用不产生任何变化。
    before = {
        org_id: org.model_copy(deep=True) for org_id, org in svc._organizations.items()
    }
    assert svc.ensure_default_organization() is False
    after = {
        org_id: org.model_copy(deep=True) for org_id, org in svc._organizations.items()
    }
    assert before == after


def test_ensure_is_idempotent_when_root_already_exists() -> None:
    svc = CoreIdentityService()
    before = {org_id: org.model_copy(deep=True) for org_id, org in svc._organizations.items()}
    assert svc.ensure_default_organization() is False
    after = {org_id: org.model_copy(deep=True) for org_id, org in svc._organizations.items()}
    assert before == after

    # 已有自定义根组织（非 DEFAULT）时同样不补建、不改名。
    svc2 = CoreIdentityService()
    svc2._organizations.clear()
    svc2._organizations["ORG-ROOT"] = OrganizationRecord(
        id="ORG-ROOT",
        tenant_id="t-1",
        code="ORG-ROOT",
        name="自定义根组织",
        leader="段先生",
        is_root=True,
        status="启用",
    )
    assert svc2.ensure_default_organization() is False
    assert set(svc2._organizations) == {"ORG-ROOT"}
    assert svc2._organizations["ORG-ROOT"].name == "自定义根组织"


def test_existing_non_root_org_is_fixed_through_api() -> None:
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        identity = app.state.runtime.core.identity
        # 线上库复现：库里只有用户手工建的非根顶层组织，管理员归属悬空。
        identity._organizations.clear()
        identity._organizations["ORG-2045"] = OrganizationRecord(
            id="ORG-2045",
            tenant_id="t-1",
            code="ORG-2045",
            name="1231231",
            leader="段先生",
            is_root=False,
            status="启用",
            created_at="2026-11-22",
        )
        identity._users["u-admin"]["orgId"] = "ORG-DELETED"
        identity._users["u-admin"]["orgName"] = "已删除组织"
        identity._default_org_id = "ORG-DELETED"

        assert identity.ensure_default_organization() is True

        payload = client.get("/api/v1/organizations").json()
        by_id = {o["id"]: o for o in payload["items"]}
        assert set(by_id) == {"DEFAULT", "ORG-2045"}
        assert by_id["DEFAULT"]["isRoot"] is True
        assert by_id["DEFAULT"]["parentId"] is None
        assert by_id["ORG-2045"]["parentId"] == "DEFAULT"
        assert by_id["ORG-2045"]["isRoot"] is False
        assert payload["rootSummary"]["code"] == "DEFAULT"
        assert payload["rootSummary"]["name"] == "默认组织"
        admin = next(u for u in client.get("/api/v1/users").json()["items"] if u["id"] == "u-admin")
        assert admin["orgId"] == "DEFAULT"
        assert admin["orgName"] == "默认组织"


def test_first_created_organization_becomes_root_when_none_exists() -> None:
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        # 模拟"删库后再建组织"：清空组织表后，第一个创建的组织必须自动成为根组织。
        app.state.runtime.core.identity._organizations.clear()

        first = client.post(
            "/api/v1/organizations",
            json={"name": "新根组织", "code": "ORG-NEW", "parentId": "无关上级"},
        )
        assert first.status_code == 200, first.text
        assert first.json()["isRoot"] is True
        assert first.json()["parentId"] is None
        assert client.get("/api/v1/organizations").json()["rootSummary"]["code"] == "ORG-NEW"

        second = client.post(
            "/api/v1/organizations",
            json={"name": "子组织", "code": "ORG-SUB", "parentId": "ORG-NEW"},
        )
        assert second.status_code == 200, second.text
        assert second.json()["isRoot"] is False
        assert second.json()["parentId"] == "ORG-NEW"

        disable = client.put("/api/v1/organizations/ORG-NEW", json={"status": "停用"})
        assert disable.status_code == 400
        assert disable.json()["code"] == "root_org_immutable"
        delete = client.delete("/api/v1/organizations/ORG-NEW")
        assert delete.status_code == 400
        assert delete.json()["code"] == "root_org_immutable"
