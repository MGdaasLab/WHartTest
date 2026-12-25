from __future__ import annotations

import pytest
from wharttest_contracts import (
    ProjectCreateRequest,
    ProjectMember,
    RoleCreateRequest,
    RoleRecord,
    RoleUpdateRequest,
    ServiceError,
)
from wharttest_services.identity import PROJECT_VISIBILITY_SCOPE, CoreIdentityService


def _legacy_all_projects_role() -> RoleRecord:
    return RoleRecord(
        id="legacy_all",
        code="legacy_all",
        name="Legacy All",
        role_type="自定义",
        data_scope="全部项目",
        permissions=["project.view"],
    )


def test_principal_scope_is_fixed_regardless_of_role_data_scope() -> None:
    identity = CoreIdentityService()
    assert identity.current_principal().data_scope["scope"] == PROJECT_VISIBILITY_SCOPE == "自建与参与的项目"

    identity._roles["legacy_all"] = _legacy_all_projects_role()
    identity.set_role("legacy_all")
    principal = identity.current_principal()
    assert principal.data_scope["scope"] == PROJECT_VISIBILITY_SCOPE
    assert principal.data_scope["projects"] == []


def test_role_data_scope_field_is_retained_but_not_used_for_visibility() -> None:
    identity = CoreIdentityService()
    identity.set_role("admin")
    project = identity.create_project(ProjectCreateRequest(name="Admin Project", key="admin-proj"))

    identity._roles["legacy_all"] = _legacy_all_projects_role()
    identity.set_role("legacy_all")
    # dataScope="全部项目" 不再放开可见性：既非创建者也不是成员 -> 列表为空、详情 404。
    assert identity.list_projects() == []
    with pytest.raises(ServiceError) as denied:
        identity.get_project(project.id)
    assert denied.value.code == "project_not_found"
    assert denied.value.http_status == 404

    # 加入项目成员后即可见：名单只认绑定到账号的行（WHTEST-821），不再按姓名对号入座。
    identity._project_members[project.id] = [
        ProjectMember(name="Legacy All", user_id="u-legacy_all", system_role="测试工程师", owner=False)
    ]
    assert [p.id for p in identity.list_projects()] == ["admin-proj"]
    assert identity.get_project(project.id).id == "admin-proj"

    # 管理员（*）始终可见全部项目。
    identity.set_role("admin")
    assert "admin-proj" in {p.id for p in identity.list_projects()}

    # data_scope 字段仍保留在角色模型上，可读可写，但只是兼容字段。
    created = identity.create_role(
        RoleCreateRequest(
            name="All Scope",
            code="all_scope_role",
            data_scope="全部项目",
            permissions=["project.view"],
        )
    )
    assert created.data_scope == "全部项目"
    updated = identity.update_role(created.id, RoleUpdateRequest(data_scope="本项目"))
    assert updated.data_scope == "本项目"
