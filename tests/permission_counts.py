"""权限点总数的唯一事实来源。

权限矩阵的 ``totalPermissions`` 不该在各个用例里写死成魔法数字（新增一个权限点就要改一遍）：
它恒等于「注册表里未废弃的点 + 保留授权的已下线点」的数量，与 ``permission_matrix`` 同口径。
"""

from __future__ import annotations

from wharttest_contracts import load_permission_registry
from wharttest_services.identity import RETAINED_LEGACY_PERMISSIONS


def registry_permission_total() -> int:
    return sum(
        1
        for entry in load_permission_registry().permissions
        if not entry.deprecated or entry.point in RETAINED_LEGACY_PERMISSIONS
    )
