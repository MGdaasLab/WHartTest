from __future__ import annotations

from wharttest_contracts import OrganizationRecord, OrganizationUpdateRequest
from wharttest_server import AsgiTestClient, create_app
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.identity import (
    DEFAULT_ORGANIZATION_ID,
    DEFAULT_ORGANIZATION_NAME,
    CoreIdentityService,
)


def _identity(app: object) -> CoreIdentityService:
    return app.state.runtime.core.identity  # type: ignore[attr-defined]


def test_reparent_by_id_survives_parent_rename() -> None:
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        root = client.get("/api/v1/organizations").json()["items"][0]
        assert root["id"] == DEFAULT_ORGANIZATION_ID

        created = client.post(
            "/api/v1/organizations",
            json={"name": "一级部门", "code": "ORG-L1", "parentId": root["id"]},
        )
        assert created.status_code == 200, created.text
        assert created.json()["parentId"] == root["id"]

        renamed = client.put(
            f"/api/v1/organizations/{root['id']}", json={"name": "改名后的根组织"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "改名后的根组织"

        items = {item["id"]: item for item in client.get("/api/v1/organizations").json()["items"]}
        # 父组织改名不影响 ID 关联，子组织仍挂在其下。
        assert items["ORG-L1"]["parentId"] == root["id"]

        renamed_child = client.put(
            "/api/v1/organizations/ORG-L1",
            json={"name": "改名后的一级部门", "parentId": root["id"]},
        )
        assert renamed_child.status_code == 200, renamed_child.text
        assert renamed_child.json()["parentId"] == root["id"]


def test_invalid_or_cyclic_parent_id_is_rejected() -> None:
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        root_id = DEFAULT_ORGANIZATION_ID
        a = client.post(
            "/api/v1/organizations",
            json={"name": "组织A", "code": "ORG-A", "parentId": root_id},
        ).json()
        b = client.post(
            "/api/v1/organizations",
            json={"name": "组织B", "code": "ORG-B", "parentId": root_id},
        ).json()
        assert a["parentId"] == root_id

        missing = client.put(
            "/api/v1/organizations/ORG-A", json={"parentId": "ORG-NOPE"}
        )
        assert (missing.status_code, missing.json()["code"]) == (400, "invalid_parent_org")
        after_missing = {
            item["id"]: item for item in client.get("/api/v1/organizations").json()["items"]
        }
        assert after_missing["ORG-A"]["parentId"] == root_id

        root_reparent = client.put(
            f"/api/v1/organizations/{root_id}", json={"parentId": "ORG-A"}
        )
        assert (root_reparent.status_code, root_reparent.json()["code"]) == (
            400,
            "root_org_immutable",
        )

        self_cycle = client.put(
            "/api/v1/organizations/ORG-A", json={"parentId": "ORG-A"}
        )
        assert (self_cycle.status_code, self_cycle.json()["code"]) == (400, "org_cycle")

        # B 挂到 A 下后，A 不能再挂到 B 下（间接成环）。
        moved_b = client.put(
            "/api/v1/organizations/ORG-B", json={"parentId": a["id"]}
        )
        assert moved_b.status_code == 200, moved_b.text
        assert moved_b.json()["parentId"] == "ORG-A"
        indirect_cycle = client.put(
            "/api/v1/organizations/ORG-A", json={"parentId": b["id"]}
        )
        assert (indirect_cycle.status_code, indirect_cycle.json()["code"]) == (
            400,
            "org_cycle",
        )
        assert _identity(app)._organizations["ORG-A"].parent_id == root_id

        bad_create = client.post(
            "/api/v1/organizations",
            json={"name": "非法上级组织", "code": "ORG-BAD", "parentId": "ORG-NOPE"},
        )
        assert (bad_create.status_code, bad_create.json()["code"]) == (400, "invalid_parent_org")

        cleared = client.put("/api/v1/organizations/ORG-A", json={"parentId": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["parentId"] is None


def test_cross_tenant_parent_id_is_rejected() -> None:
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        identity = _identity(app)
        identity._organizations["ORG-T2"] = OrganizationRecord(
            id="ORG-T2",
            tenant_id="t-2",
            code="ORG-T2",
            name="其他租户组织",
            is_root=True,
            status="启用",
        )
        created = client.post(
            "/api/v1/organizations",
            json={"name": "默认租户子组织", "code": "ORG-T1", "parentId": "ORG-T2"},
        )
        assert (created.status_code, created.json()["code"]) == (400, "invalid_parent_org")


def test_legacy_parent_name_snapshot_migrates_to_parent_id() -> None:
    svc = CoreIdentityService()
    svc._organizations["ORG-LEG"] = OrganizationRecord(
        id="ORG-LEG",
        tenant_id="t-1",
        code="ORG-LEG",
        name="质量工程部",
        is_root=False,
        status="启用",
        parent_id=None,
    )
    svc._organizations["ORG-LEG-CHILD"] = OrganizationRecord(
        id="ORG-LEG-CHILD",
        tenant_id="t-1",
        code="ORG-LEG-CHILD",
        name="支付组",
        is_root=False,
        status="启用",
        parent_id=None,
    )
    # 模拟旧版持久化快照反序列化后的形态：__dict__ 带 parent_name、没有 parent_id。
    for org_id, legacy_parent in (
        ("ORG-LEG", DEFAULT_ORGANIZATION_NAME),
        ("ORG-LEG-CHILD", "质量工程部"),
    ):
        state = svc._organizations[org_id].__dict__
        state.pop("parent_id", None)
        state["parent_name"] = legacy_parent

    assert svc.sanitize_legacy_organizations() is True
    assert svc._organizations["ORG-LEG"].parent_id == DEFAULT_ORGANIZATION_ID
    assert svc._organizations["ORG-LEG-CHILD"].parent_id == "ORG-LEG"
    # parent_name 已是声明字段：迁移后归零（None），不再从 __dict__ 里 pop 掉。
    assert svc._organizations["ORG-LEG"].__dict__["parent_name"] is None
    assert svc._descendant_org_ids(DEFAULT_ORGANIZATION_ID) >= {"ORG-LEG", "ORG-LEG-CHILD"}
    # 已迁移的快照再次清洗不再变化。
    assert svc.sanitize_legacy_organizations() is False


def test_legacy_parent_code_snapshot_migrates_to_parent_id() -> None:
    svc = CoreIdentityService()
    svc._organizations["ORG-PARENT-ID"] = OrganizationRecord(
        id="ORG-PARENT-ID",
        tenant_id="t-1",
        code="ORG-PARENT-CODE",
        name="一级部门",
        is_root=False,
        status="启用",
    )
    svc._organizations["ORG-CHILD-ID"] = OrganizationRecord(
        id="ORG-CHILD-ID",
        tenant_id="t-1",
        code="ORG-CHILD-CODE",
        name="支付组",
        is_root=False,
        status="启用",
        parent_id="ORG-PARENT-CODE",
    )
    svc._organizations["ORG-GRANDCHILD-ID"] = OrganizationRecord(
        id="ORG-GRANDCHILD-ID",
        tenant_id="t-1",
        code="ORG-GRANDCHILD-CODE",
        name="对账组",
        is_root=False,
        status="启用",
        parent_id="ORG-CHILD-CODE",
    )

    assert svc.sanitize_legacy_organizations() is True
    assert svc._organizations["ORG-CHILD-ID"].parent_id == "ORG-PARENT-ID"
    assert svc._organizations["ORG-GRANDCHILD-ID"].parent_id == "ORG-CHILD-ID"
    assert svc._descendant_org_ids("ORG-PARENT-ID") >= {
        "ORG-CHILD-ID",
        "ORG-GRANDCHILD-ID",
    }
    # 归一化后的快照再次清洗不再变化。
    assert svc.sanitize_legacy_organizations() is False


def test_legacy_parent_code_cycle_is_left_for_tree_fallback() -> None:
    svc = CoreIdentityService()
    svc._organizations["ORG-CYCLE-A-ID"] = OrganizationRecord(
        id="ORG-CYCLE-A-ID",
        tenant_id="t-1",
        code="ORG-CYCLE-A",
        name="组织A",
        is_root=False,
        status="启用",
        parent_id="ORG-CYCLE-B",
    )
    svc._organizations["ORG-CYCLE-B-ID"] = OrganizationRecord(
        id="ORG-CYCLE-B-ID",
        tenant_id="t-1",
        code="ORG-CYCLE-B",
        name="组织B",
        is_root=False,
        status="启用",
        parent_id="ORG-CYCLE-A",
    )

    assert svc.sanitize_legacy_organizations() is False
    assert svc._organizations["ORG-CYCLE-A-ID"].parent_id == "ORG-CYCLE-B"
    assert svc._organizations["ORG-CYCLE-B-ID"].parent_id == "ORG-CYCLE-A"


def test_legacy_parent_name_missing_target_becomes_top_level() -> None:
    svc = CoreIdentityService()
    svc._organizations["ORG-ORPHAN"] = OrganizationRecord(
        id="ORG-ORPHAN",
        tenant_id="t-1",
        code="ORG-ORPHAN",
        name="孤儿组织",
        is_root=False,
        status="启用",
    )
    state = svc._organizations["ORG-ORPHAN"].__dict__
    state.pop("parent_id", None)
    state["parent_name"] = "已不存在的上级"

    assert svc.sanitize_legacy_organizations() is True
    assert svc._organizations["ORG-ORPHAN"].parent_id is None
    # parent_name 已是声明字段：迁移后归零（None），不再从 __dict__ 里 pop 掉。
    assert svc._organizations["ORG-ORPHAN"].__dict__["parent_name"] is None


def test_legacy_root_org_without_parent_id_is_backfilled() -> None:
    """旧快照根组织没有 parent_id：恢复时补默认顶层，登录链路读取组织链不能崩溃。"""
    svc = CoreIdentityService()
    legacy_root = svc._organizations[DEFAULT_ORGANIZATION_ID]
    state = legacy_root.__dict__
    state.pop("parent_id", None)
    # 极早期快照连 parent_name 键也没有。
    state.pop("parent_name", None)
    legacy_root.__pydantic_fields_set__.discard("parent_id")

    assert svc.sanitize_legacy_organizations() is True
    assert "parent_id" in legacy_root.__dict__
    assert legacy_root.parent_id is None
    assert svc._is_org_chain_disabled(DEFAULT_ORGANIZATION_ID) is False
    assert svc.sanitize_legacy_organizations() is False


def test_parent_name_alias_accepted_on_create_and_update() -> None:
    """回归（MKYiXP 请求侧）：parentName / parent_name 别名恢复——按名称解析成 parentId，不再静默忽略。"""
    app = create_app(PlatformRuntime())
    with AsgiTestClient(app) as client:
        root_id = DEFAULT_ORGANIZATION_ID
        created = client.post(
            "/api/v1/organizations",
            json={"name": "按名称挂载", "code": "ORG-NAME", "parentName": "默认组织（根）"},
        )
        assert created.status_code == 200, created.text
        assert created.json()["parentId"] == root_id
        # 响应契约只保留 parentId，不再回显 parentName。
        assert "parentName" not in created.json()

        reparented = client.put(
            "/api/v1/organizations/ORG-NAME",
            json={"parentName": "默认组织"},
        )
        assert reparented.status_code == 200, reparented.text
        assert reparented.json()["parentId"] == root_id

        missing = client.put(
            "/api/v1/organizations/ORG-NAME",
            json={"parentName": "不存在的组织"},
        )
        assert (missing.status_code, missing.json()["code"]) == (400, "invalid_parent_org")
        after_missing = client.get("/api/v1/organizations").json()["items"]
        assert next(item for item in after_missing if item["id"] == "ORG-NAME")["parentId"] == root_id

        # 显式 parentId 优先于 parentName（名称解析不了也不影响显式 ID 请求）。
        child = client.post(
            "/api/v1/organizations",
            json={"name": "组织C", "code": "ORG-C", "parentId": root_id},
        ).json()
        both = client.put(
            "/api/v1/organizations/ORG-NAME",
            json={"parentId": child["id"], "parentName": "不存在的组织"},
        )
        assert both.status_code == 200, both.text
        assert both.json()["parentId"] == child["id"]


def test_parent_name_alias_on_request_contract() -> None:
    """回归（MKYiXP 请求侧）：请求模型同时接受 parent_name / parentName，且记录进 model_fields_set。"""
    camel = OrganizationUpdateRequest.model_validate({"parentName": "质量工程部"})
    assert camel.parent_name == "质量工程部"
    assert "parent_name" in camel.model_fields_set
    snake = OrganizationUpdateRequest.model_validate({"parent_name": "质量工程部"})
    assert snake.parent_name == "质量工程部"


def test_legacy_parent_name_snapshot_record_migrates_to_parent_id() -> None:
    """回归（MKYiXP 迁移侧）：带 parentName 的旧快照记录可反序列化，迁移成 parentId 且可幂等重放。"""
    svc = CoreIdentityService()
    svc._organizations["DEFAULT"] = OrganizationRecord(
        id="DEFAULT",
        tenant_id="t-1",
        code="DEFAULT",
        name="默认组织",
        is_root=True,
        status="启用",
    )
    legacy = OrganizationRecord.model_validate(
        {
            "id": "ORG-LEGACY",
            "tenantId": "t-1",
            "code": "ORG-LEGACY",
            "name": "遗留组织",
            "parentName": "默认组织（根）",
        }
    )
    assert legacy.parent_name == "默认组织（根）"
    # 序列化不再输出 parentName / parent_name（响应 / 新快照契约只带 parentId）。
    dumped = legacy.model_dump(by_alias=True)
    assert "parentName" not in dumped and "parent_name" not in dumped

    svc._organizations["ORG-LEGACY"] = legacy
    assert svc.sanitize_legacy_organizations() is True
    migrated = svc._organizations["ORG-LEGACY"]
    assert migrated.parent_id == "DEFAULT"
    assert migrated.parent_name is None

    # 幂等：第二次迁移不再产生变更，也不会把 parent_id 清掉。
    svc.sanitize_legacy_organizations()
    assert svc._organizations["ORG-LEGACY"].parent_id == "DEFAULT"
    assert svc._organizations["ORG-LEGACY"].parent_name is None
