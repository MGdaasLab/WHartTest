"""UI 自动化插件：目录实体（ui_modules）增删改查、用例归属与启动迁移（t-1182 / t-1242）。

左侧树是插件自己的目录树，用例归在目录下：
- store：ui_modules 表（层级 parent_id、sort 排序、时间戳）；名称在**同一上级下**唯一——
  按测试用例生成时要原样复制来源目录结构，不同文档下的同名功能模块必须能并存。旧库
  「项目内唯一」的表级约束由启动迁移重建掉，首次建表把存量用例的非空 DISTINCT module
  一次性幂等回填成目录行；
- 用例归属：ui_cases.module_id 是关联键，module 文本是末级目录名的冗余副本。保存载荷支持
  modulePath（目录链，逐级复制）/ moduleId（页面下拉）/ module（旧调用方的模块名）；
- worker：modules/create | rename | delete | list，rename 原子连带改写归在该目录下的用例，
  delete 先把用例挪回未分组（module=''）再删行、子目录上移一级；
- cases/list 的 modules 元数据读实体表并带项目全量用例计数，moduleId 筛选按目录 id 展开
  「节点 + 全部子孙」。
"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation"
BACKEND_DIR = PLUGIN_DIR / "backend"  # 后端 worker 与同级模块在 backend/
HOST = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
STEPS = [{"action": "goto", "value": "/login"}]


def _load_modules() -> dict[str, Any]:
    """Load ui-automation modules under isolated sys.modules aliases (same pattern as sibling tests)."""
    cache_key = "_wharttest_ui_automation_modules_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "worker",
    )
    saved = {name: sys.modules.pop(name) for name in names if name in sys.modules}
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        del sys.path[0]
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded  # type: ignore[return-value]
    return loaded


def _runtime(tmp_path: Path) -> tuple[dict[str, Any], Any, Any]:
    mods = _load_modules()
    store = mods["store"].UiAutomationStore(tmp_path / "data")
    rt = mods["worker"].UiAutomationRuntime(store)
    return mods, store, rt


def _case(store: Any, name: str, module: str = "", version: str = "v-1", project: str = "p-ui") -> dict[str, Any]:
    return store.create_case(
        "t-1",
        project,
        version,
        {"name": name, "module": module, "steps": [{"action": "goto", "value": "/login"}]},
        actor="u-1",
    )


def _module_names(store: Any, project: str = "p-ui") -> list[tuple[str, int]]:
    return [(m["name"], int(m["caseCount"])) for m in store.list_modules("t-1", project)]


# ---------- worker: modules/create | list ----------


def test_modules_create_list_and_duplicate_error(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    res = rt.handle_invoke("modules/create", {"_host": HOST, "name": " 登录 "})
    assert res["ok"] is True and res["item"]["name"] == "登录"
    assert res["item"]["id"].startswith("uim-")

    listing = rt.handle_invoke("modules/list", {"_host": HOST})
    assert listing["ok"] is True and listing["total"] == 1
    assert listing["items"][0]["caseCount"] == 0

    dup = rt.handle_invoke("modules/create", {"_host": HOST, "name": "登录"})
    assert dup["ok"] is False and dup["code"] == "module_exists"
    assert "登录" in dup["message"] and "已存在" in dup["message"]

    # 名称校验走既有 invalid_input 风格；重名后的新建仍可换名成功。
    blank = rt.handle_invoke("modules/create", {"_host": HOST, "name": "   "})
    assert blank["ok"] is False and blank["code"] == "invalid_input"
    ok2 = rt.handle_invoke("modules/create", {"_host": HOST, "name": "订单"})
    assert ok2["ok"] is True
    assert _module_names(store) == [("登录", 0), ("订单", 0)]


# ---------- worker/store: rename 连带改写用例 ----------


def test_modules_rename_moves_cases_and_stays_atomic(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    c1 = _case(store, "用例一", module="登录")
    c2 = _case(store, "用例二", module="登录")
    _case(store, "其他模块用例", module="个人中心")
    # 保存用例时模块行已自动注册，直接取「登录」的实体 id（重复 create 会撞 module_exists）。
    module_id = next(m["id"] for m in store.list_modules("t-1", "p-ui") if m["name"] == "登录")

    res = rt.handle_invoke("modules/rename", {"_host": HOST, "id": module_id, "name": "登录模块"})
    assert res["ok"] is True and res["movedCases"] == 2
    assert res["item"]["name"] == "登录模块"
    # 该模块下所有用例的 module 文本被连带改写；其他模块用例不受影响。
    assert store.get_case("t-1", "p-ui", c1["id"])["module"] == "登录模块"
    assert store.get_case("t-1", "p-ui", c2["id"])["module"] == "登录模块"
    assert _module_names(store) == [("登录模块", 2), ("个人中心", 1)]

    # 改名撞名：可读错误且两边数据都不变。
    rt.handle_invoke("modules/create", {"_host": HOST, "name": "订单"})
    dup = rt.handle_invoke("modules/rename", {"_host": HOST, "id": module_id, "name": "订单"})
    assert dup["ok"] is False and dup["code"] == "module_exists"
    assert store.get_case("t-1", "p-ui", c1["id"])["module"] == "登录模块"
    # 改成同名：直接幂等返回，不动用例。
    same = rt.handle_invoke("modules/rename", {"_host": HOST, "id": module_id, "name": "登录模块"})
    assert same["ok"] is True and same["movedCases"] == 0


# ---------- worker/store: delete 挪回未分组 ----------


def test_modules_delete_moves_cases_back_to_ungrouped(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    c1 = _case(store, "用例一", module="登录")
    c2 = _case(store, "用例二", module="登录")
    _case(store, "未分组用例")
    # 保存用例时模块行已自动注册，直接取「登录」的实体 id（重复 create 会撞 module_exists）。
    module_id = next(m["id"] for m in store.list_modules("t-1", "p-ui") if m["name"] == "登录")

    res = rt.handle_invoke("modules/delete", {"_host": HOST, "id": module_id})
    assert res["ok"] is True and res["movedCases"] == 2
    # 用例被挪回未分组（module=''），模块行删除；未分组用例不受影响。
    assert store.get_case("t-1", "p-ui", c1["id"])["module"] == ""
    assert store.get_case("t-1", "p-ui", c2["id"])["module"] == ""
    assert store.list_modules("t-1", "p-ui") == []

    again = rt.handle_invoke("modules/delete", {"_host": HOST, "id": module_id})
    assert again["ok"] is False and again["code"] == "not_found"


# ---------- 一次性幂等回填 ----------


def test_modules_backfill_from_existing_cases_is_one_time(tmp_path: Path) -> None:
    mods = _load_modules()
    store_mod = mods["store"]
    root = tmp_path / "data"
    store = store_mod.UiAutomationStore(root)
    c1 = _case(store, "用例一", module="登录")
    c2 = _case(store, "用例二", module="登录")
    _case(store, "跨项目用例", module="登录", project="p-other")
    # 模拟存量库：ui_cases 已有非空 module 文本，但 ui_modules 表还没建（旧版本库）。
    with store._conn() as conn:
        conn.execute("DROP TABLE ui_modules")

    store2 = store_mod.UiAutomationStore(root)
    # 回填按 (tenant, project, module) 分组成实体行，caseCount 与用例数一致。
    assert _module_names(store2) == [("登录", 2)]
    assert _module_names(store2, project="p-other") == [("登录", 1)]
    assert store2.get_case("t-1", "p-ui", c1["id"])["module"] == "登录"
    assert store2.get_case("t-1", "p-ui", c2["id"])["module"] == "登录"

    # 重开已建表的库不再回填：运行期删除的模块行不会被「复活」。
    row = store2.list_modules("t-1", "p-ui")[0]
    store2.delete_module("t-1", "p-ui", row["id"])
    store3 = store_mod.UiAutomationStore(root)
    assert store3.list_modules("t-1", "p-ui") == []
    # 跨项目行仍在（回填范围按项目隔离）。
    assert _module_names(store3, project="p-other") == [("登录", 1)]


# ---------- 用例保存 / AI 生成的模块自动注册（幂等） ----------


def test_case_save_auto_registers_module_idempotently(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    # 手工保存：引用未知模块名 → 自动注册一次。
    c1 = _case(store, "用例一", module="登录")
    assert _module_names(store) == [("登录", 1)]
    # 同名再保存 / 再 ensure：仍是同一行（幂等），caseCount 增长。
    _case(store, "用例二", module="登录")
    store.ensure_module("t-1", "p-ui", "登录", actor="u-1")
    assert _module_names(store) == [("登录", 2)]
    # 空模块名（挪回未分组）不建行。
    _case(store, "未分组用例")
    assert _module_names(store) == [("登录", 2)]
    # update_case 改挂新模块 → 新模块自动注册；改回未分组 → 不建行。
    store.update_case("t-1", "p-ui", c1["id"], {"module": "个人中心"}, actor="u-1")
    assert _module_names(store) == [("登录", 1), ("个人中心", 1)]
    store.update_case("t-1", "p-ui", c1["id"], {"module": ""}, actor="u-1")
    assert _module_names(store) == [("登录", 1), ("个人中心", 0)]

    # AI 批量落库引用未知模块名同样自动注册（cases/apply-ai → create_case）。
    ai = rt.handle_invoke(
        "cases/apply-ai",
        {
            "_host": HOST,
            "projectVersionId": "v-1",
            "origin": "ai",
            "items": [
                {"name": "AI 用例一", "module": "结算", "steps": []},
                {"name": "AI 用例二", "module": "结算", "steps": []},
            ],
        },
    )
    assert ai["ok"] is True and len(ai["created"]) == 2
    assert _module_names(store) == [("登录", 1), ("个人中心", 0), ("结算", 2)]


# ---------- cases/list 的 modules 元数据读实体表 ----------


def test_cases_list_modules_metadata_reads_table_with_counts(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    _case(store, "用例一", module="登录")
    _case(store, "用例二", module="登录")
    _case(store, "用例三", module="个人中心")
    _case(store, "未分组用例")
    # 还没有用例的空模块也出现在元数据里（caseCount=0）。
    rt.handle_invoke("modules/create", {"_host": HOST, "name": "订单"})

    res = rt.handle_invoke("cases/list", {"_host": HOST})
    assert res["ok"] is True
    modules = res["modules"]
    assert [(m["name"], m["caseCount"]) for m in modules] == [("登录", 2), ("个人中心", 1), ("订单", 0)]
    assert {m["id"] for m in modules} == {m["id"] for m in store.list_modules("t-1", "p-ui")}
    # allCount（t-1237 侧栏「全部模块」总数）与模块 caseCount 同口径：项目全量（含未分组、
    # 含空模块外用例），不随 keyword / module / priority 筛选变化。
    assert res["allCount"] == 4
    filtered = rt.handle_invoke(
        "cases/list", {"_host": HOST, "keyword": "用例一", "module": "登录", "priority": "P1"}
    )
    assert filtered["ok"] is True
    assert filtered["total"] == 1
    assert filtered["allCount"] == 4
    assert [(m["name"], m["caseCount"]) for m in filtered["modules"]] == [
        ("登录", 2),
        ("个人中心", 1),
        ("订单", 0),
    ]


# ---------- 层级化（t-1242）：parent_id / 树形聚合 / 防环 / 删除上移 / 存量迁移 ----------


def test_modules_create_with_parent_and_list_returns_parent_id(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    top = rt.handle_invoke("modules/create", {"_host": HOST, "name": "登录"})["item"]
    child = rt.handle_invoke("modules/create", {"_host": HOST, "name": "子模块", "parentId": top["id"]})
    assert child["ok"] is True and child["item"]["parentId"] == top["id"]
    # 缺省 / 空串 parentId = 顶级。
    top2 = rt.handle_invoke("modules/create", {"_host": HOST, "name": "订单", "parentId": ""})
    assert top2["ok"] is True and top2["item"]["parentId"] == ""
    items = {m["name"]: m for m in store.list_modules("t-1", "p-ui")}
    assert items["登录"]["parentId"] == ""
    assert items["子模块"]["parentId"] == top["id"]
    assert items["订单"]["parentId"] == ""
    # 父模块不存在：module_parent_missing（fail-closed，不静默挂顶级）。
    bad = rt.handle_invoke("modules/create", {"_host": HOST, "name": "孤儿", "parentId": "uim-ghost"})
    assert bad["ok"] is False and bad["code"] == "module_parent_missing"


def test_module_tree_counts_include_descendants(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    _case(store, "A 用例", module="登录")
    _case(store, "B 用例一", module="表单")
    _case(store, "B 用例二", module="表单")
    _case(store, "C 用例一", module="下拉")
    _case(store, "C 用例二", module="下拉")
    _case(store, "C 用例三", module="下拉")
    _case(store, "未分组用例")
    ids = {m["name"]: m["id"] for m in store.list_modules("t-1", "p-ui")}
    # 登录 → 表单 → 下拉 三级链（用例保存已自动注册同名模块行，这里用 rename 挂父）。
    assert rt.handle_invoke("modules/rename", {"_host": HOST, "id": ids["表单"], "name": "表单", "parentId": ids["登录"]})["ok"]
    assert rt.handle_invoke("modules/rename", {"_host": HOST, "id": ids["下拉"], "name": "下拉", "parentId": ids["表单"]})["ok"]

    listed = rt.handle_invoke("modules/list", {"_host": HOST})
    counts = {i["name"]: i["caseCount"] for i in listed["items"]}
    # 聚合口径：节点 = 自身 + 全部子孙（登录 1 + 表单 2 + 下拉 3 = 6；表单 5；下拉 3）。
    assert counts == {"登录": 6, "表单": 5, "下拉": 3}
    # cases/list 的 modules 元数据与 modules/list 同口径（收口在 store 单一方法）。
    res = rt.handle_invoke("cases/list", {"_host": HOST})
    assert [(m["name"], m["caseCount"], m["parentId"]) for m in res["modules"]] == [
        ("登录", 6, ""),
        ("表单", 5, ids["登录"]),
        ("下拉", 3, ids["表单"]),
    ]
    assert res["allCount"] == 7  # 项目全量（含未分组），不随聚合口径变化


def test_cases_list_module_id_filter_includes_descendants(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    _case(store, "登录用例", module="登录")
    _case(store, "表单用例", module="表单")
    _case(store, "下拉用例", module="下拉")
    _case(store, "别的用例", module="订单")
    ids = {m["name"]: m["id"] for m in store.list_modules("t-1", "p-ui")}
    assert rt.handle_invoke("modules/rename", {"_host": HOST, "id": ids["表单"], "name": "表单", "parentId": ids["登录"]})["ok"]
    assert rt.handle_invoke("modules/rename", {"_host": HOST, "id": ids["下拉"], "name": "下拉", "parentId": ids["表单"]})["ok"]

    def codes(payload: dict[str, Any]) -> set[str]:
        res = rt.handle_invoke("cases/list", {"_host": HOST, **payload})
        return {i["name"] for i in res["items"]}

    # 点父节点：命中节点 + 全部子孙；点中间节点：命中自身 + 其子孙；点叶子：仅自身。
    assert codes({"moduleId": ids["登录"]}) == {"登录用例", "表单用例", "下拉用例"}
    assert codes({"moduleId": ids["表单"]}) == {"表单用例", "下拉用例"}
    assert codes({"moduleId": ids["下拉"]}) == {"下拉用例"}
    # 与 keyword / priority 叠加仍是 AND。
    assert codes({"moduleId": ids["登录"], "keyword": "下拉用例"}) == {"下拉用例"}
    # moduleId 指向已删除模块：无可命中模块，返回空集（不静默变全量）。
    rt.handle_invoke("modules/delete", {"_host": HOST, "id": ids["下拉"]})
    assert codes({"moduleId": ids["下拉"]}) == set()


def test_module_parent_cycle_and_rename_keeps_hierarchy(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    top = rt.handle_invoke("modules/create", {"_host": HOST, "name": "登录"})["item"]
    mid = rt.handle_invoke("modules/create", {"_host": HOST, "name": "表单", "parentId": top["id"]})["item"]
    leaf = rt.handle_invoke("modules/create", {"_host": HOST, "name": "下拉", "parentId": mid["id"]})["item"]
    # 不能把自己设为父。
    self_p = rt.handle_invoke("modules/rename", {"_host": HOST, "id": mid["id"], "name": "表单", "parentId": mid["id"]})
    assert self_p["ok"] is False and self_p["code"] == "module_parent_cycle"
    # 不能把子孙设为父（防环）。
    cyc = rt.handle_invoke("modules/rename", {"_host": HOST, "id": top["id"], "name": "登录", "parentId": leaf["id"]})
    assert cyc["ok"] is False and cyc["code"] == "module_parent_cycle"
    # 不带 parentId 键的纯改名：层级不动。
    renamed = rt.handle_invoke("modules/rename", {"_host": HOST, "id": mid["id"], "name": "表单模块"})
    assert renamed["ok"] is True and renamed["item"]["parentId"] == top["id"]
    # 带 parentId 键 = 调整层级（含移到顶级）。
    moved = rt.handle_invoke("modules/rename", {"_host": HOST, "id": leaf["id"], "name": "下拉", "parentId": ""})
    assert moved["ok"] is True and moved["item"]["parentId"] == ""
    assert {m["name"]: m["parentId"] for m in store.list_modules("t-1", "p-ui")} == {
        "登录": "",
        "表单模块": top["id"],
        "下拉": "",
    }


def test_modules_delete_promotes_children_and_moves_cases(tmp_path: Path) -> None:
    _, store, rt = _runtime(tmp_path)
    _case(store, "A 用例", module="登录")
    _case(store, "B 用例", module="表单")
    ids = {m["name"]: m["id"] for m in store.list_modules("t-1", "p-ui")}
    assert rt.handle_invoke("modules/rename", {"_host": HOST, "id": ids["表单"], "name": "表单", "parentId": ids["登录"]})["ok"]

    res = rt.handle_invoke("modules/delete", {"_host": HOST, "id": ids["登录"]})
    assert res["ok"] is True and res["movedCases"] == 1 and res["movedSubmodules"] == 1
    # 子模块上移一级成顶级；子模块下的用例不受影响；被删模块用例挪回未分组。
    assert {m["name"]: m["parentId"] for m in store.list_modules("t-1", "p-ui")} == {"表单": ""}
    cases = {c["name"]: c["module"] for c in store.list_cases("t-1", "p-ui")["items"]}
    assert cases == {"A 用例": "", "B 用例": "表单"}


def test_modules_parent_id_migration_upgrades_existing_db(tmp_path: Path) -> None:
    mods = _load_modules()
    store_mod = mods["store"]
    root = tmp_path / "data"
    store = store_mod.UiAutomationStore(root)
    rt = mods["worker"].UiAutomationRuntime(store)
    top = rt.handle_invoke("modules/create", {"_host": HOST, "name": "登录"})["item"]
    rt.handle_invoke("modules/create", {"_host": HOST, "name": "表单", "parentId": top["id"]})
    # 模拟旧版本库：ui_modules 还没有 parent_id 列（数据已存在）。
    with store._conn() as conn:
        conn.executescript(
            "CREATE TABLE ui_modules_legacy AS SELECT id, tenant_id, project_id, name, sort, "
            "created_by, created_at, updated_at FROM ui_modules;"
            "DROP TABLE ui_modules;"
            "ALTER TABLE ui_modules_legacy RENAME TO ui_modules;"
        )

    store2 = store_mod.UiAutomationStore(root)
    with store2._conn() as conn:
        cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(ui_modules)").fetchall()}
        stored = {str(row["name"]): row["parent_id"] for row in conn.execute("SELECT * FROM ui_modules").fetchall()}
    assert "parent_id" in cols  # ALTER TABLE 原地补列
    # 存量行全部迁移为顶级（parent_id 为 NULL）。
    assert stored == {"登录": None, "表单": None}
    assert {m["name"]: m["parentId"] for m in store2.list_modules("t-1", "p-ui")} == {"登录": "", "表单": ""}


# ---------- 既有语义不回归 ----------


def test_module_actions_require_project_and_id(tmp_path: Path) -> None:
    _, _store, rt = _runtime(tmp_path)
    # 缺项目上下文：统一 project_required。
    no_project = rt.handle_invoke("modules/list", {"_host": {"tenantId": "t-1"}})
    assert no_project["ok"] is False and no_project["code"] == "project_required"
    # 缺 id：invalid_input。
    no_id = rt.handle_invoke("modules/rename", {"_host": HOST, "name": "x"})
    assert no_id["ok"] is False and no_id["code"] == "invalid_input"
    no_id_del = rt.handle_invoke("modules/delete", {"_host": HOST})
    assert no_id_del["ok"] is False and no_id_del["code"] == "invalid_input"
    # 不存在的模块：not_found（与既有 cases/get 同风格）。
    ghost = rt.handle_invoke("modules/rename", {"_host": HOST, "id": "uim-ghost", "name": "x"})
    assert ghost["ok"] is False and ghost["code"] == "not_found"


# ---------- 目录树：用例按目录 id 归属，名称同一上级下唯一 ----------


def _create(rt: Any, name: str, parent_id: str = "") -> dict[str, Any]:
    res = rt.handle_invoke("modules/create", {"_host": HOST, "name": name, "parentId": parent_id})
    assert res["ok"] is True, res
    return res["item"]


def _layout(store: Any, project: str = "p-ui") -> list[tuple[str, str]]:
    """目录树的 (名称, 上级 id) 先序列表：断言层级结构用。"""
    return [(m["name"], m["parentId"]) for m in store.list_modules("t-1", project)]


def _case_row(store: Any, case_id: str) -> tuple[str, str]:
    row = store.get_case("t-1", "p-ui", case_id)
    return row["moduleId"], row["module"]


def test_module_names_are_unique_per_parent_not_project_wide(tmp_path: Path) -> None:
    """复制来源目录结构的前提：不同文档下的同名功能模块必须能并存。"""
    _, store, rt = _runtime(tmp_path)
    doc_a = _create(rt, "V1.0 需求")
    doc_b = _create(rt, "V1.1 需求")
    login_a = _create(rt, "登录", doc_a["id"])
    login_b = _create(rt, "登录", doc_b["id"])
    assert login_a["id"] != login_b["id"]
    # 同一上级下重名仍然拒绝（唯一性口径从项目内收窄到同级）。
    dup = rt.handle_invoke("modules/create", {"_host": HOST, "name": "登录", "parentId": doc_a["id"]})
    assert dup["ok"] is False and dup["code"] == "module_exists"
    # 顶级与子级也可以同名。
    assert _create(rt, "登录")["parentId"] == ""
    assert _layout(store) == [("V1.0 需求", ""), ("V1.1 需求", ""), ("登录", doc_a["id"]), ("登录", doc_b["id"]), ("登录", "")]

    # 同级唯一由索引兜底：绕过 store 校验直插同级同名会被数据库拒绝；不同上级下放行。
    with pytest.raises(sqlite3.IntegrityError):
        with store._conn() as conn:
            conn.execute(
                "INSERT INTO ui_modules (id, tenant_id, project_id, name, parent_id, created_at, updated_at) "
                "VALUES ('uim-dup', 't-1', 'p-ui', '登录', ?, 'x', 'x')",
                (doc_a["id"],),
            )


def test_cases_belong_to_modules_by_id_across_same_named_directories(tmp_path: Path) -> None:
    """不同上级下的同名目录互不影响：筛选 / 计数 / 改名 / 删除 / 复制都只认目录 id。"""
    _, store, rt = _runtime(tmp_path)
    doc_a = _create(rt, "V1.0 需求")
    doc_b = _create(rt, "V1.1 需求")
    login_a = _create(rt, "登录", doc_a["id"])
    login_b = _create(rt, "登录", doc_b["id"])
    case_a = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "A 用例", "moduleId": login_a["id"], "steps": STEPS}, actor="u-1"
    )
    case_b = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "B 用例", "moduleId": login_b["id"], "steps": STEPS}, actor="u-1"
    )
    # 落库：module_id 是关联键，module 文本同步成末级目录名。
    assert _case_row(store, case_a["id"]) == (login_a["id"], "登录")
    counts = {m["id"]: m["caseCount"] for m in store.list_modules("t-1", "p-ui")}
    assert counts == {doc_a["id"]: 1, doc_b["id"]: 1, login_a["id"]: 1, login_b["id"]: 1}
    # 目录筛选按 id 展开：点 V1.1 需求只命中 B 用例。
    listed = rt.handle_invoke("cases/list", {"_host": HOST, "moduleId": doc_b["id"]})
    assert [i["name"] for i in listed["items"]] == ["B 用例"]
    # 按名筛（cases.list@1 开放接口的 module 入参）是「所有同名目录」：两条都命中。
    by_name = rt.handle_invoke("cases/list", {"_host": HOST, "module": "登录"})
    assert {i["name"] for i in by_name["items"]} == {"A 用例", "B 用例"}

    # 改名只动自己那一棵：A 文档下的「登录」改名，B 文档下的同名目录与用例不受影响。
    renamed = rt.handle_invoke("modules/rename", {"_host": HOST, "id": login_a["id"], "name": "登录模块"})
    assert renamed["ok"] is True and renamed["movedCases"] == 1
    assert _case_row(store, case_a["id"]) == (login_a["id"], "登录模块")
    assert _case_row(store, case_b["id"]) == (login_b["id"], "登录")
    # 复制用例按目录 id 归属，不会因为同名挂到别的上级下。
    dup_case = store.duplicate_case("t-1", "p-ui", case_b["id"], actor="u-1")
    assert _case_row(store, dup_case["id"]) == (login_b["id"], "登录")
    # 删除 B 文档下的「登录」：只把归在它下面的用例挪回未分组。
    deleted = rt.handle_invoke("modules/delete", {"_host": HOST, "id": login_b["id"]})
    assert deleted["ok"] is True and deleted["movedCases"] == 2
    assert _case_row(store, case_b["id"]) == ("", "")
    assert _case_row(store, case_a["id"]) == (login_a["id"], "登录模块")
    assert _layout(store) == [("V1.0 需求", ""), ("V1.1 需求", ""), ("登录模块", doc_a["id"])]


def test_case_module_write_keys_module_id_and_legacy_name(tmp_path: Path) -> None:
    """目录归属的三种写法：moduleId（页面下拉）/ module 文本（旧调用方）/ 都不带（沿用）。"""
    mods, store, rt = _runtime(tmp_path)
    store_error = mods["store"].StoreError
    top = _create(rt, "V1.0 需求")
    login = _create(rt, "登录", top["id"])
    created = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "A", "moduleId": login["id"], "steps": STEPS}, actor="u-1"
    )
    assert _case_row(store, created["id"]) == (login["id"], "登录")

    # 目录不存在 / 不属于本项目：fail-closed 拒绝，不静默落别处，也不建行。
    with pytest.raises(store_error) as missing:
        store.create_case(
            "t-1", "p-ui", "v-1", {"name": "B", "moduleId": "uim-ghost", "steps": STEPS}, actor="u-1"
        )
    assert missing.value.code == "module_not_found"
    with pytest.raises(store_error) as foreign:
        store.update_case("t-1", "p-ui", created["id"], {"moduleId": "uim-ghost"}, actor="u-1")
    assert foreign.value.code == "module_not_found"
    assert _case_row(store, created["id"]) == (login["id"], "登录")

    # 更新换挂目录：module 文本同步；不带归属键的更新沿用当前归属；moduleId 空串 = 未分组。
    other = _create(rt, "其它")
    store.update_case("t-1", "p-ui", created["id"], {"moduleId": other["id"]}, actor="u-1")
    assert _case_row(store, created["id"]) == (other["id"], "其它")
    store.update_case("t-1", "p-ui", created["id"], {"name": "A2"}, actor="u-1")
    assert _case_row(store, created["id"]) == (other["id"], "其它")
    store.update_case("t-1", "p-ui", created["id"], {"moduleId": ""}, actor="u-1")
    assert _case_row(store, created["id"]) == ("", "")

    # 旧调用方的 module 文本：同名目录已存在即复用（多个同名取顶级），不存在建为顶级。
    nested = _create(rt, "结算", top["id"])
    by_name = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "C", "module": "结算", "steps": STEPS}, actor="u-1"
    )
    assert _case_row(store, by_name["id"]) == (nested["id"], "结算")
    top_settle = _create(rt, "结算")
    by_name_again = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "D", "module": "结算", "steps": STEPS}, actor="u-1"
    )
    assert _case_row(store, by_name_again["id"]) == (top_settle["id"], "结算")
    fresh = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "E", "module": "新目录", "steps": STEPS}, actor="u-1"
    )
    assert _case_row(store, fresh["id"]) == (fresh["moduleId"], "新目录")
    assert ("新目录", "") in _layout(store)


def test_module_path_copies_source_directory_chain(tmp_path: Path) -> None:
    """按测试用例生成的归档：按目录链逐级复制来源目录结构，用例归到末级目录。"""
    _, store, rt = _runtime(tmp_path)
    _create(rt, "已有目录")
    items = [
        {"name": "登录成功", "modulePath": ["V1.0 需求", "登录"], "steps": STEPS},
        {"name": "登录失败", "modulePath": ["V1.0 需求", "登录"], "steps": STEPS},
        # 不同文档下的同名功能模块并存（同级唯一）。
        {"name": "V1.1 的登录", "modulePath": ["V1.1 需求", "登录"], "steps": STEPS},
        # 来源用例未归类：目录链为空 = 落未分组。
        {"name": "未归类用例", "modulePath": [], "steps": STEPS},
        # 坏段跳过、控制字符 / 空白折叠：null 与数字不是目录名，制表符压成空格。
        {"name": "冒烟用例", "modulePath": [None, 42, " 冒烟\t回归 "], "steps": STEPS},
        # 文档与功能模块同名：相邻同名段折叠，不产生「A / A」。
        {"name": "同名段用例", "modulePath": ["用户管理", "用户管理", "新增"], "steps": STEPS},
    ]
    res = rt.handle_invoke(
        "cases/apply-ai", {"_host": HOST, "projectVersionId": "v-1", "origin": "ai", "items": items}
    )
    assert res["ok"] is True and len(res["created"]) == len(items)
    listing = store.list_modules("t-1", "p-ui")
    doc_v10 = next(m for m in listing if m["name"] == "V1.0 需求")
    doc_v11 = next(m for m in listing if m["name"] == "V1.1 需求")
    login_v10 = next(m for m in listing if m["name"] == "登录" and m["parentId"] == doc_v10["id"])
    login_v11 = next(m for m in listing if m["name"] == "登录" and m["parentId"] == doc_v11["id"])
    smoke = next(m for m in listing if m["name"] == "冒烟 回归")
    assert _layout(store) == [
        ("已有目录", ""),
        ("V1.0 需求", ""),
        ("登录", doc_v10["id"]),
        ("V1.1 需求", ""),
        ("登录", doc_v11["id"]),
        ("冒烟 回归", ""),
        ("用户管理", ""),
        ("新增", next(m["id"] for m in listing if m["name"] == "用户管理")),
    ]
    assert [(m["name"], m["caseCount"]) for m in listing] == [
        ("已有目录", 0),
        ("V1.0 需求", 2),
        ("登录", 2),
        ("V1.1 需求", 1),
        ("登录", 1),
        ("冒烟 回归", 1),
        ("用户管理", 1),
        ("新增", 1),
    ]
    cases = {c["name"]: (c["moduleId"], c["module"]) for c in store.list_cases("t-1", "p-ui")["items"]}
    add_node = next(m for m in listing if m["name"] == "新增")
    assert cases == {
        "登录成功": (login_v10["id"], "登录"),
        "登录失败": (login_v10["id"], "登录"),
        "V1.1 的登录": (login_v11["id"], "登录"),
        "未归类用例": ("", ""),
        "冒烟用例": (smoke["id"], "冒烟 回归"),
        "同名段用例": (add_node["id"], "新增"),
    }
    # 再按同一目录链落一条：同级同名即同一目录，不重复建。
    again = rt.handle_invoke(
        "cases/apply-ai",
        {
            "_host": HOST,
            "projectVersionId": "v-1",
            "origin": "ai",
            "items": [{"name": "再来一条", "modulePath": ["V1.0 需求", "登录"], "steps": STEPS}],
        },
    )
    assert again["ok"] is True
    assert len(store.list_modules("t-1", "p-ui")) == 8
    # 目录链超过层数上限：截断到 MAX_MODULE_PATH_DEPTH 层，不报错。
    store_mod = _load_modules()["store"]
    deep = store.create_case(
        "t-1",
        "p-ui",
        "v-1",
        {"name": "深目录用例", "modulePath": [f"L{i}" for i in range(1, 13)], "steps": STEPS},
        actor="u-1",
    )
    depth = 0
    cursor = store.get_module("t-1", "p-ui", deep["moduleId"])
    while True:
        depth += 1
        if not cursor["parentId"]:
            break
        cursor = store.get_module("t-1", "p-ui", cursor["parentId"])
    assert depth == store_mod.MAX_MODULE_PATH_DEPTH and deep["module"] == "L8"
    # 目录链不是数组：无效输入。
    with pytest.raises(store_mod.StoreError) as invalid:
        store.create_case(
            "t-1", "p-ui", "v-1", {"name": "坏入参", "modulePath": "V1.0 需求/登录", "steps": STEPS}, actor="u-1"
        )
    assert invalid.value.code == "invalid_input"


def test_module_rename_and_delete_guard_sibling_names(tmp_path: Path) -> None:
    """名称同级唯一下的边界：拖挂 / 删除上移撞名时拒绝并提示，不替用户改名。"""
    _, store, rt = _runtime(tmp_path)
    _create(rt, "文档")
    _create(rt, "结算")  # 顶级已有「结算」
    login = _create(rt, "登录")
    settle_child = _create(rt, "结算", login["id"])  # 「登录」下也可以有一个「结算」
    # 把顶级「结算」拖到「登录」下：那一层已有同名 → 拒绝，层级不变。
    settle_top_id = next(m["id"] for m in store.list_modules("t-1", "p-ui") if m["name"] == "结算")
    moved = rt.handle_invoke(
        "modules/rename", {"_host": HOST, "id": settle_top_id, "name": "结算", "parentId": login["id"]}
    )
    assert moved["ok"] is False and moved["code"] == "module_exists"
    assert store.get_module("t-1", "p-ui", settle_top_id)["parentId"] == ""
    # 改名只在同级内查重：把「登录」下的「结算」改成「登录」没问题（上级不参与同级比较）。
    renamed = rt.handle_invoke("modules/rename", {"_host": HOST, "id": settle_child["id"], "name": "登录"})
    assert renamed["ok"] is True
    # 删除「登录」：子模块上移到被删模块让出的位置，不算撞名 → 成功。
    ok = rt.handle_invoke("modules/delete", {"_host": HOST, "id": login["id"]})
    assert ok["ok"] is True and ok["movedSubmodules"] == 1
    assert _layout(store) == [("文档", ""), ("结算", ""), ("登录", "")]

    # 真撞名：删「订单」时子模块「结算」上移，会与既有的顶级「结算」冲突 → 拒绝并提示先改名。
    orders = _create(rt, "订单")
    child2 = _create(rt, "结算", orders["id"])
    deleted = rt.handle_invoke("modules/delete", {"_host": HOST, "id": orders["id"]})
    assert deleted["ok"] is False and deleted["code"] == "module_exists"
    assert "重命名" in deleted["message"]
    assert store.get_module("t-1", "p-ui", orders["id"])["name"] == "订单"
    assert store.get_module("t-1", "p-ui", child2["id"])["parentId"] == orders["id"]
    # 子模块先改名，再删就成功（上移为顶级）。
    rt.handle_invoke("modules/rename", {"_host": HOST, "id": child2["id"], "name": "结算子"})
    done = rt.handle_invoke("modules/delete", {"_host": HOST, "id": orders["id"]})
    assert done["ok"] is True and done["movedSubmodules"] == 1
    assert _layout(store) == [("文档", ""), ("结算", ""), ("登录", ""), ("结算子", "")]


def test_clone_from_version_keeps_case_directory(tmp_path: Path) -> None:
    """目录是项目级的：跨版本复制用例时目录归属原样带过去。"""
    _, store, rt = _runtime(tmp_path)
    login = _create(rt, "登录")
    store.create_case(
        "t-1", "p-ui", "v-1", {"name": "A", "moduleId": login["id"], "steps": STEPS}, actor="u-1"
    )
    res = rt.handle_invoke(
        "library/clone-from-version", {"_host": HOST, "fromVersionId": "v-1", "projectVersionId": "v-2"}
    )
    assert res["ok"] is True and res["clonedCases"] == 1
    cloned = store.list_cases("t-1", "p-ui", project_version_id="v-2")["items"]
    assert [(c["name"], c["moduleId"], c["module"]) for c in cloned] == [("A", login["id"], "登录")]


def test_module_id_and_sibling_unique_migration_upgrades_legacy_db(tmp_path: Path) -> None:
    """旧库启动迁移：目录 id 不变、用例按模块名挂回目录、项目内唯一的表约束换成同级唯一索引。

    旧版本库的形态 = ui_modules 带 UNIQUE (tenant_id, project_id, name) 表约束 + ui_cases 没有
    module_id 列、用例只带模块名文本。
    """
    mods = _load_modules()
    store_mod = mods["store"]
    root = tmp_path / "data"
    store = store_mod.UiAutomationStore(root)
    rt = mods["worker"].UiAutomationRuntime(store)
    login = rt.handle_invoke("modules/create", {"_host": HOST, "name": "登录"})["item"]
    form = rt.handle_invoke("modules/create", {"_host": HOST, "name": "表单", "parentId": login["id"]})["item"]
    case_ids = [
        store.create_case(
            "t-1", "p-ui", "v-1", {"name": name, "module": "登录", "steps": STEPS}, actor="u-1"
        )["id"]
        for name in ("用例一", "用例二")
    ]
    ungrouped = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "未分组", "steps": STEPS}, actor="u-1"
    )["id"]
    with store._conn() as conn:
        conn.executescript(
            "CREATE TABLE ui_modules_legacy ("
            "id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL, name TEXT NOT NULL, "
            "parent_id TEXT, sort INTEGER NOT NULL DEFAULT 0, created_by TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, UNIQUE (tenant_id, project_id, name));"
            "INSERT INTO ui_modules_legacy SELECT * FROM ui_modules;"
            "DROP TABLE ui_modules;"
            "ALTER TABLE ui_modules_legacy RENAME TO ui_modules;"
            "ALTER TABLE ui_cases DROP COLUMN module_id;"
        )

    store2 = store_mod.UiAutomationStore(root)
    with store2._conn() as conn:
        case_columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(ui_cases)").fetchall()}
        indexes = {(str(row["name"]), str(row["origin"])) for row in conn.execute("PRAGMA index_list(ui_modules)")}
        stored = {str(row["id"]): str(row["module_id"]) for row in conn.execute("SELECT id, module_id FROM ui_cases")}
    assert "module_id" in case_columns
    assert ("idx_ua_modules_sibling_unique", "c") in indexes
    assert not any(origin == "u" for _, origin in indexes)  # 旧的项目内唯一约束已随重建消失
    # 目录行原样搬迁（id 不变，层级保留）；用例按模块名挂回目录，未分组仍是空串。
    assert {m["name"]: m["id"] for m in store2.list_modules("t-1", "p-ui")} == {"登录": login["id"], "表单": form["id"]}
    assert stored == {case_ids[0]: login["id"], case_ids[1]: login["id"], ungrouped: ""}
    assert [(m["name"], m["caseCount"]) for m in store2.list_modules("t-1", "p-ui")] == [("登录", 2), ("表单", 0)]

    # 迁移后：计数 / 筛选按目录 id 生效；不同上级下可以建同名目录，同一上级下仍被拒绝。
    rt2 = mods["worker"].UiAutomationRuntime(store2)
    listed = rt2.handle_invoke("cases/list", {"_host": HOST, "moduleId": login["id"]})
    assert {i["name"] for i in listed["items"]} == {"用例一", "用例二"}
    sibling = _create(rt2, "表单")
    assert sibling["parentId"] == ""
    dup = rt2.handle_invoke("modules/create", {"_host": HOST, "name": "表单", "parentId": login["id"]})
    assert dup["ok"] is False and dup["code"] == "module_exists"

    # 重复启动幂等：结构、id 与归属都不再变化。
    store3 = store_mod.UiAutomationStore(root)
    assert _layout(store3) == [("登录", ""), ("表单", login["id"]), ("表单", "")]
    assert _case_row(store3, case_ids[0]) == (login["id"], "登录")


def test_startup_relinks_cases_written_without_module_id(tmp_path: Path) -> None:
    """滚动升级期间旧版本 worker 写入的行只有模块名：下一次启动按名补挂目录归属。"""
    mods = _load_modules()
    root = tmp_path / "data"
    store = mods["store"].UiAutomationStore(root)
    rt = mods["worker"].UiAutomationRuntime(store)
    login = _create(rt, "登录")
    case_id = store.create_case(
        "t-1", "p-ui", "v-1", {"name": "A", "moduleId": login["id"], "steps": STEPS}, actor="u-1"
    )["id"]
    with store._conn() as conn:
        conn.execute("UPDATE ui_cases SET module_id = '' WHERE id = ?", (case_id,))
    reopened = mods["store"].UiAutomationStore(root)
    assert _case_row(reopened, case_id) == (login["id"], "登录")
    # module_id 指向已不存在的目录（悬空引用）也同样按名补挂。
    with reopened._conn() as conn:
        conn.execute("UPDATE ui_cases SET module_id = 'uim-gone' WHERE id = ?", (case_id,))
    reopened_again = mods["store"].UiAutomationStore(root)
    assert _case_row(reopened_again, case_id) == (login["id"], "登录")