"""权限注册表的英文说明（`descriptionEn`）与矩阵下发（docs/PERMISSION-ACTIONS.md §2）。

注册表是唯一事实源：81 个操作级点都必须登记 `descriptionEn`（英文，不含中文），矩阵的平铺行与三级树原样下发，
英文界面的角色权限树据此展示英文说明；过渡别名与已下线业务域的占位条目不进树，不要求登记。
"""

from __future__ import annotations

import re

from wharttest_contracts import load_permission_registry
from wharttest_server import AsgiTestClient, create_app
from wharttest_services.identity import CoreIdentityService

_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\uff00-\uffef\u3000-\u303f]")


def _action_points() -> list[str]:
    """进权限树的操作级点：归入菜单、不是过渡别名、未下线。"""
    return [
        entry.point
        for entry in load_permission_registry().permissions
        if entry.menu and not entry.replaced_by and not entry.deprecated
    ]


def test_every_action_point_has_an_english_description() -> None:
    points = _action_points()
    assert len(points) == 85
    for entry in load_permission_registry().permissions:
        if entry.point not in points:
            continue
        text = entry.description_en
        assert text and text == text.strip(), f"{entry.point}: descriptionEn 缺失或首尾有空白"
        assert not _CJK.search(text), f"{entry.point}: descriptionEn 含中文"
        assert "\n" not in text, f"{entry.point}: descriptionEn 应是单行"
        assert text != entry.description, f"{entry.point}: 中英文说明不应是同一份文案"


def test_matrix_rows_and_tree_carry_description_en() -> None:
    svc = CoreIdentityService()
    by_point = {entry.point: entry for entry in load_permission_registry().permissions}
    matrix = svc.permission_matrix()
    rows = {row["point"]: row for row in matrix["permissions"]}
    for point in _action_points():
        assert rows[point]["descriptionEn"] == by_point[point].description_en
    tree_actions = {
        action["point"]: action
        for node in matrix["tree"]
        for resource in node["resources"]
        for action in resource["actions"]
    }
    assert set(tree_actions) == set(_action_points())
    for point, action in tree_actions.items():
        assert action["descriptionEn"] == by_point[point].description_en


def test_permission_matrix_endpoint_returns_description_en() -> None:
    with AsgiTestClient(create_app()) as client:
        payload = client.get("/api/v1/permissions/matrix").json()
    by_point = {row["point"]: row for row in payload["permissions"]}
    assert by_point["project.create"]["descriptionEn"].startswith("Create a project")
    assert by_point["project.write"]["descriptionEn"] == ""  # 过渡别名不进树，未登记
    tree_points = {
        action["point"]
        for node in payload["tree"]
        for resource in node["resources"]
        for action in resource["actions"]
    }
    assert "project.write" not in tree_points
