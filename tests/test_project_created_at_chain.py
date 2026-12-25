"""项目 created_at 数据链路（t-1319）：契约字段、创建写入、更新不动、镜像与存量回填。

项目此前只有 updated_at 一个时间字段，前端「按创建时间排序 / 创建时间列」没有数据源；
本链路补齐 created_at：
- 契约 Project 增加 created_at（serialization_alias="createdAt"，默认空串）；
- identity.create_project 创建时写入一次，更新 / 归档 / 恢复不动它；
- core_projects 镜像表加列并对存量行回填 updated_at（历史创建时间不可考，「至少有值可排序」）；
- 旧快照恢复出的项目对象同样按 updated_at 回填。
"""

from __future__ import annotations

from wharttest_contracts import Project
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.runtime import PlatformRuntime
from wharttest_services.persistence import (
    CORE_SCHEMA_DDL,
    DatabasePersistenceManager,
    _backfill_project_created_at,
    _project_mirror_created_at,
)


def test_create_project_writes_created_at_once_and_update_keeps_it() -> None:
    """创建返回 createdAt；更新只动 updatedAt，created_at 保持创建时的值。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        r_create = client.post(
            "/api/v1/projects",
            json={"name": "创建时间链路", "key": "created-at-chain"},
        )
        assert r_create.status_code == 200
        proj = r_create.json()
        assert proj["createdAt"], "创建响应必须带 createdAt"
        assert proj["createdAt"] == proj["updatedAt"], "创建时刻两者同源"

        created_at = proj["createdAt"]
        r_update = client.put(
            "/api/v1/projects/created-at-chain",
            json={"name": "创建时间链路-改名"},
        )
        assert r_update.status_code == 200
        assert r_update.json()["createdAt"] == created_at, "更新不动 created_at"

        r_list = client.get("/api/v1/projects")
        assert r_list.status_code == 200
        items = r_list.json()["items"]
        assert items, "列表非空"
        assert all("createdAt" in item for item in items), "列表逐项下发 createdAt"
        assert all(item["createdAt"] for item in items), "存量口径：每行都有可排序的 created_at 值"


def test_capture_snapshot_projects_carry_created_at() -> None:
    """快照采集的 projects dict 带 createdAt（core_projects 镜像列的取数来源）。"""
    rt = PlatformRuntime()
    manager = DatabasePersistenceManager(":memory:")
    captured = manager.capture_runtime_snapshot(rt)
    projects = captured["projects"]
    assert projects, "采集到种子项目"
    assert all("createdAt" in p for p in projects), "model_dump(by_alias) 下发 createdAt 键"


def test_mirror_created_at_prefers_created_at_and_falls_back() -> None:
    """镜像行取值：优先 createdAt，旧快照回退 updatedAt，再兜底快照时间。"""
    assert _project_mirror_created_at({"createdAt": "A", "updatedAt": "B"}, "N") == "A"
    assert _project_mirror_created_at({"updatedAt": "B"}, "N") == "B", "存量快照无 createdAt 回退 updatedAt"
    assert _project_mirror_created_at({}, "N") == "N", "两者皆缺兜底快照时间"


def test_backfill_restored_project_without_created_at() -> None:
    """旧 pickle 恢复的项目对象缺 created_at：回填 updated_at 并登记 fields_set。"""
    proj = Project(
        id="legacy",
        tenant_id="t-1",
        name="存量项目",
        status="active",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-06-01T00:00:00+00:00",
    )
    # 模拟旧类定义的实例：__dict__ 里没有 created_at（unpickle 不重跑校验）。
    proj.__dict__.pop("created_at", None)
    proj.__pydantic_fields_set__.discard("created_at")

    assert _backfill_project_created_at(proj) is True, "缺字段时执行回填"
    assert proj.created_at == "2026-06-01T00:00:00+00:00", "回填该行的 updated_at"
    assert "created_at" in proj.__pydantic_fields_set__
    assert proj.model_dump(by_alias=True)["createdAt"] == proj.updated_at

    assert _backfill_project_created_at(proj) is False, "已有值不覆盖"


def test_core_schema_ddl_creates_and_backfills_created_at() -> None:
    """core_projects 建表带 created_at；存量库 ALTER 加列并回填 updated_at。"""
    assert "created_at TEXT NOT NULL DEFAULT '';" in CORE_SCHEMA_DDL.replace("\n    ", " ") or (
        "created_at TEXT NOT NULL" in CORE_SCHEMA_DDL
    ), "建表语句包含 created_at 列"
    assert (
        "ALTER TABLE core_projects ADD COLUMN IF NOT EXISTS created_at" in CORE_SCHEMA_DDL
    ), "存量库幂等加列"
    assert (
        "UPDATE core_projects SET created_at = updated_at WHERE created_at = '';" in CORE_SCHEMA_DDL
    ), "存量行按 updated_at 回填（历史创建时间不可考）"
