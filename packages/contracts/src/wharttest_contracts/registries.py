from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from .paths import resolve_docs_dir, resolve_repo_root


class PermissionRegistryEntry(BaseModel):
    point: str
    domain: str
    # 侧栏主菜单分组 id（project-management / ai / nodes / plugin-market / user-management /
    # notifications / system-management）；null/缺失表示不在菜单中出现（前端隐藏，但已持有的授权仍生效）。
    menu: str | None = None
    # 按钮级 / 操作级点：`point = <resource>.<action>`（resource 可带命名空间，如 project.repo）。
    # 缺省按 point 拆分补齐——已下线业务域的占位条目没有登记这两个字段。契约见 CONTRACTS-v1 C4.3。
    resource: str = ""
    action: str = ""
    description: str
    # 英文说明：英文界面的角色权限树展示它（中文界面仍用 description），同样以注册表为单一事实源；
    # 未登记时为空串，消费方回落 description。操作级点都必须登记（tests 锁定）。
    description_en: str = Field(
        default="",
        validation_alias=AliasChoices("description_en", "descriptionEn"),
    )
    owner: str
    since: str = "3.0.0"
    # 已下线业务域：不再允许授予，仅兼容历史数据。过渡别名（带 replacedBy 的旧模块级点）不是 deprecated。
    deprecated: bool = False
    # 过渡别名被拆成哪些操作级点（换算取传递闭包，见 wharttest_services.identity.roles_permissions）；
    # 操作级点与占位条目为空列表。
    replaced_by: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("replaced_by", "replacedBy"),
    )

    @model_validator(mode="before")
    @classmethod
    def _derive_resource_action(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("point"), str):
            resource, _, action = data["point"].rpartition(".")
            data = {**data}
            data.setdefault("resource", resource)
            data.setdefault("action", action)
        return data


class PermissionRegistry(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_version: int = Field(
        default=1,
        validation_alias=AliasChoices("schema_version", "schemaVersion"),
    )
    permissions: list[PermissionRegistryEntry] = Field(default_factory=list)

    def points(self) -> set[str]:
        return {entry.point for entry in self.permissions}


class ServiceRegistryEntry(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    name: str
    protocol: str
    owner: str
    api_version: str = Field(
        default="1.x",
        validation_alias=AliasChoices("api_version", "apiVersion"),
    )
    description: str = ""


class ServiceRegistry(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    schema_version: int = Field(
        default=1,
        validation_alias=AliasChoices("schema_version", "schemaVersion"),
    )
    services: list[ServiceRegistryEntry] = Field(default_factory=list)

    def names(self) -> set[str]:
        return {entry.name for entry in self.services}

    def protocol_map(self) -> dict[str, str]:
        return {entry.name: entry.protocol for entry in self.services}


def default_docs_dir() -> Path:
    """docs 目录（权限 / 服务注册表的唯一事实源）走共享根路径解析。

    editable 安装时解析到源码树 `docs/`；非 editable 安装（容器里包在 site-packages）时由
    `WHARTTEST_ROOT` / 部署根 `/app` 命中，`WHARTTEST_DOCS_DIR` 可单独覆盖。
    """
    root = resolve_repo_root(
        package_file=__file__,
        # contracts 包位于 packages/contracts/src/wharttest_contracts/，旧写法是 parents[4]。
        editable_parents=4,
    )
    return resolve_docs_dir(root)


def load_permission_registry(path: Path | None = None) -> PermissionRegistry:
    target = path or (default_docs_dir() / "PERMISSION-REGISTRY.yaml")
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return PermissionRegistry.model_validate(raw)


def load_service_registry(path: Path | None = None) -> ServiceRegistry:
    target = path or (default_docs_dir() / "SERVICE-REGISTRY.yaml")
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return ServiceRegistry.model_validate(raw)
