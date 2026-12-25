#!/usr/bin/env python3
"""API Key 可授予范围目录与权限矩阵对齐的回归（WHTEST-1349）。

缺陷：API 密钥的范围目录（API_KEY_GRANTABLE_SCOPES）缺项目管理域的操作级权限点——
project.member.view / project.member.manage / project.policy.view / project.policy.manage /
project.version.view 不在目录里，外部自动化拿着 API Key 无法获得这些点（权限矩阵里有、
密钥范围树里没有）。修复口径：目录补齐 docs/PERMISSION-ACTIONS.md §项目管理 的全部操作级点。
"""

from __future__ import annotations

from wharttest_contracts.auth import API_KEY_GRANTABLE_SCOPES
from wharttest_contracts.registries import load_permission_registry


def _project_management_operation_points() -> set[str]:
    registry = load_permission_registry()
    return {
        entry.point
        for entry in registry.permissions
        if entry.menu == "project-management"
        and not (entry.replaced_by or [])  # 过渡别名不进目录
    }


def test_grantable_scopes_cover_project_management_matrix() -> None:
    points = _project_management_operation_points()
    assert {
        "project.view",
        "project.create",
        "project.edit",
        "project.archive",
        "project.delete",
        "project.member.view",
        "project.member.manage",
        "project.policy.view",
        "project.policy.manage",
        "project.repo.view",
        "project.repo.manage",
        "project.secret.view",
        "project.secret.manage",
        "project.version.view",
        "project.version.manage",
        "project.environment.view",
        "project.environment.manage",
    } <= points, "权限矩阵的项目管理操作级点集合发生变化时同步更新本清单"
    missing = sorted(points - set(API_KEY_GRANTABLE_SCOPES))
    assert missing == [], f"API Key 范围目录缺项目管理权限点: {missing}"


def test_grantable_scopes_reject_legacy_aliases_and_star() -> None:
    """目录仍只收操作级点：旧别名（project.write 等）与 '*' 不在目录。"""
    catalog = set(API_KEY_GRANTABLE_SCOPES)
    assert "*" not in catalog
    assert "project.write" not in catalog
    assert "apikey.manage" not in catalog  # API Key 本身不能持有 apikey 点
