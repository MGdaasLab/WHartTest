"""The document → module → requirement navigation index of the bundled test-cases page.

The worker returns a flat requirement index on a list call (`withTree`): one node per linked
requirement with the coordinates of its source document and module. The page groups them as
document → module → requirement; clicking any level filters the list by that group's requirement
ids. Stale / missing coordinates are resolved in the page through `requirements.coords@1`
(a weak dependency) and fall back to the snapshot values.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from test_test_cases_defect_regressions_wave3 import _NODE_HARNESS

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "test-cases"
BACKEND_DIR = PLUGIN_DIR / "backend"
HOST = {"tenantId": "t-1", "projectId": "p-1", "userId": "u-1", "userDisplayName": "Tester"}
V1 = {"projectVersionId": "ver-1"}
V2 = {"projectVersionId": "ver-2"}

A1 = {"id": "req-a1", "code": "REQ-0001", "title": "手机号验证码登录"}
A2 = {"id": "req-a2", "code": "REQ-0002", "title": "账号锁定"}
B1 = {"id": "req-b1", "code": "REQ-0101", "title": "导出订单"}


# ---------- module loading (same isolation as test_test_cases_bundled_plugin) ----------


def _exec_module(key: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(key, BACKEND_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


@contextmanager
def _aliased(names: tuple[str, ...]) -> Iterator[None]:
    saved = {name: sys.modules.get(name) for name in names}
    try:
        for name in names:
            sys.modules[name] = sys.modules[f"_tc_tree_{name}"]
        yield
    finally:
        for name, mod in saved.items():
            if mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = mod


def _load() -> tuple[Any, Any]:
    """(worker, store) loaded by path under private names."""
    worker = sys.modules.get("_tc_tree_worker")
    if worker is None:
        for name in ("store", "ai_prompts", "xlsx"):
            _exec_module(f"_tc_tree_{name}", f"{name}.py")
        with _aliased(("xlsx",)):
            _exec_module("_tc_tree_exports", "exports.py")
        with _aliased(("store", "xlsx")):
            _exec_module("_tc_tree_imports", "imports.py")
        with _aliased(("store", "ai_prompts", "exports", "imports", "xlsx")):
            worker = _exec_module("_tc_tree_worker", "worker.py")
    return worker, sys.modules["_tc_tree_store"]


class _Page:
    """The worker runtime plus the store module behind it (tests reach for a few constants)."""

    def __init__(self, root: Path) -> None:
        worker, self.store_mod = _load()
        self.store = self.store_mod.TestCasesStore(root / "data")
        self.rt = worker.TestCasesRuntime(self.store)

    def create(self, title: str, refs: list[dict[str, str]], *, module: str = "", version: dict[str, Any] = V1) -> str:
        res = self.rt.handle_invoke(
            "cases/create",
            {**HOST, **version, "title": title, "module": module, "requirements": refs, "_host": HOST},
        )
        assert res.get("ok") is True, res
        return res["item"]["id"]

    def list(self, params: dict[str, Any] | None = None, *, version: dict[str, Any] = V1) -> Any:
        return self.rt.handle_invoke("cases/list", {**HOST, **version, **(params or {}), "_host": HOST})

    def tree(self, params: dict[str, Any] | None = None, *, version: dict[str, Any] = V1) -> Any:
        return self.list({"withTree": True, **(params or {})}, version=version)["tree"]

    def notify(self, deleted: list[str] | None = None, changed: list[dict[str, str]] | None = None) -> None:
        payload: dict[str, Any] = {**HOST, "_host": HOST}
        if deleted is not None:
            payload["deleted"] = deleted
        if changed is not None:
            payload["changed"] = changed
        assert self.rt.handle_invoke("cases/notify-requirement-change", payload)["ok"] is True


@pytest.fixture()
def page(tmp_path: Path) -> _Page:
    return _Page(tmp_path)


def _seed(page: _Page) -> None:
    """登录: one case on A1 and one on A2 in v1, one more on A1 in v2; 订单 / 导出: a case
    linking B1 and A1; plus a case without a module (it still shows up through its requirement)."""
    page.create("输入正确验证码登录成功", [A1], module="登录")
    page.create("连续输错 5 次锁定", [A2], module="登录")
    page.create("验证码过期提示重新获取", [A1], module="登录", version=V2)
    page.create("导出本月订单", [B1, A1], module="订单 / 导出")
    page.create("没填模块的用例", [A1])


# ---------- worker / store ----------


def test_tree_lists_each_linked_requirement_once(page: _Page) -> None:
    _seed(page)
    assert page.tree() == {
        "truncated": False,
        # One node per requirement (not per case / module): `count` is how many cases in the
        # current scope link it. The seed links carry no coordinates, so they read as empty
        # strings (legacy snapshots — the page resolves those live).
        "requirements": [
            {
                "id": "req-a1",
                "code": "REQ-0001",
                "title": "手机号验证码登录",
                "documentId": "",
                "documentName": "",
                "moduleId": "",
                "moduleName": "",
                "count": 3,
                "change": "",
            },
            {
                "id": "req-a2",
                "code": "REQ-0002",
                "title": "账号锁定",
                "documentId": "",
                "documentName": "",
                "moduleId": "",
                "moduleName": "",
                "count": 1,
                "change": "",
            },
            {
                "id": "req-b1",
                "code": "REQ-0101",
                "title": "导出订单",
                "documentId": "",
                "documentName": "",
                "moduleId": "",
                "moduleName": "",
                "count": 1,
                "change": "",
            },
        ],
    }
    # A case linking no requirement does not change the index; a case without a module still
    # contributes through its requirement.
    page.create("没有关联需求的用例", [], module="登录")
    assert [node["count"] for node in page.tree()["requirements"]] == [3, 1, 1]
    # Only the page asks for the tree: other consumers of cases/list keep the lean response.
    assert "tree" not in page.list()
    assert page.list({"withTree": False})["items"]


def test_tree_nodes_carry_the_document_and_module_coordinates(page: _Page) -> None:
    """The linked-requirement snapshot keeps the source document and its module: the page groups
    the tree by them. Oversized names are clipped and a malformed id reads as empty."""
    doc = {
        "id": "req-d1",
        "code": "REQ-10",
        "title": "登录验证码",
        "documentId": "doc-1",
        "documentName": "《登录模块需求说明书》",
        "moduleId": "mod-1",
        "moduleName": "登录模块",
    }
    page.create("验证码登录用例", [doc], module="登录")
    node = page.tree()["requirements"][0]
    assert (
        node["documentId"],
        node["documentName"],
        node["moduleId"],
        node["moduleName"],
    ) == ("doc-1", "《登录模块需求说明书》", "mod-1", "登录模块")
    # The snapshot survives a save round trip (the edit drawer submits it back verbatim).
    detail = page.list({"keyword": "验证码登录用例"})["items"][0]
    assert detail["requirements"][0]["moduleId"] == "mod-1"
    assert detail["requirements"][0]["moduleName"] == "登录模块"
    page.create(
        "超长的模块字段",
        [
            {
                "id": "req-d2",
                "code": "REQ-11",
                "title": "t",
                "documentId": "doc-2",
                "documentName": "文档",
                "moduleId": "mod-2",
                "moduleName": "名" * 300,
            }
        ],
        module="登录",
    )
    by_id = {item["id"]: item for item in page.tree({"keyword": "超长的模块字段"})["requirements"]}
    assert by_id["req-d2"]["moduleId"] == "mod-2"
    assert by_id["req-d2"]["moduleName"] == "名" * page.store_mod.MAX_REF_MODULE_NAME
    # A malformed / oversized moduleId never breaks the save: it reads as empty (ids from the
    # requirements plugin are <=128 and printable; anything else is corruption, not truncation).
    page.create(
        "坏的模块 id",
        [{"id": "req-d3", "code": "REQ-12", "title": "t", "moduleId": "bad\nid", "moduleName": "模块"}],
        module="登录",
    )
    page.create(
        "超长的模块 id",
        [{"id": "req-d4", "code": "REQ-13", "title": "t", "moduleId": "x" * 200, "moduleName": "模块"}],
        module="登录",
    )
    by_id = {
        node["id"]: node
        for node in page.tree({"keyword": "模块 id"})["requirements"]
    }
    assert (by_id["req-d3"]["moduleId"], by_id["req-d3"]["moduleName"]) == ("", "模块")
    assert (by_id["req-d4"]["moduleId"], by_id["req-d4"]["moduleName"]) == ("", "模块")


def test_tree_ignores_the_module_and_requirement_filters_but_follows_the_rest(page: _Page) -> None:
    """Choosing a node must not shrink the tree it was chosen from; the keyword / status filters
    and the version scope narrow it, exactly like the `modules` options."""
    _seed(page)
    for params in (
        {"module": "登录"},
        {"requirementId": "req-a1"},
        {"module": "登录", "requirementId": "req-a2"},
    ):
        assert [node["id"] for node in page.tree(params)["requirements"]] == [
            "req-a1",
            "req-a2",
            "req-b1",
        ], params
    # (`modules` keeps its old rule: the requirement filter does narrow those options.)
    assert page.list({"requirementId": "req-b1"})["modules"] == ["订单 / 导出"]

    keyword = page.tree({"keyword": "导出"})
    assert [node["id"] for node in keyword["requirements"]] == ["req-a1", "req-b1"]
    assert page.tree({"statuses": "pending"})["requirements"] == []
    assert [node["id"] for node in page.tree(version=V2)["requirements"]] == ["req-a1"]


def test_list_filter_handles_a_whole_document_of_requirement_ids(page: _Page) -> None:
    """Selecting a module sends every requirement id of it (up to the API's 300-id cap): the
    filter is one membership test over the snapshot array, not an INSTR OR chain. Malformed
    legacy values read as an empty array."""
    ids = [f"req-{index:04d}" for index in range(300)]
    page.create("整篇文档的用例", [{"id": ids[0], "code": "REQ-0000", "title": "t"}])
    page.create("无关用例", [{"id": "req-other", "code": "REQ-OTHER", "title": "t"}])
    res = page.list({"requirementIds": ",".join(ids), "pageSize": 200})
    assert [item["title"] for item in res["items"]] == ["整篇文档的用例"]
    # A corrupt legacy column never breaks the JSON membership test (or matches anything).
    with page.store._write_conn() as conn:
        conn.execute(
            "UPDATE cases SET requirement_ids_json = 'not-json' WHERE title = ?",
            ("整篇文档的用例",),
        )
    assert page.list({"requirementIds": ",".join(ids), "pageSize": 200})["items"] == []
    assert page.list({"requirementId": ids[0]})["items"] == []


def test_tree_merges_the_change_marks_of_one_requirement(page: _Page) -> None:
    """A requirement deleted / changed since the case linked it shows on its node; one node
    covers every case, so a deleted mark outweighs a changed one."""
    _seed(page)
    assert [node["change"] for node in page.tree()["requirements"]] == ["", "", ""]
    page.notify(deleted=["req-a1"], changed=[{"id": "req-b1"}])
    assert [(node["id"], node["change"]) for node in page.tree()["requirements"]] == [
        ("req-a1", "deleted"),
        ("req-a2", ""),
        ("req-b1", "changed"),
    ]
    # The mark on the tree node and on the list row come from the same snapshot.
    row = page.list({"keyword": "导出本月"})["items"][0]
    assert {ref["id"]: ref["change"]["state"] for ref in row["requirements"]} == {
        "req-b1": "changed",
        "req-a1": "deleted",
    }


def test_tree_is_bounded_and_says_so_when_it_was_cut(page: _Page) -> None:
    """More requirement nodes than the bound: the first ones are listed and the tree says it was
    cut — the response stays small however many requirements a project has."""
    store_mod = page.store_mod
    limit = store_mod.MAX_TREE_REQUIREMENT_NODES
    now = store_mod._utc_now()
    with page.store._write_conn() as conn:
        for index in range(limit + 5):
            page.store._insert_case(
                conn,
                tenant_id="t-1",
                project_id="p-1",
                project_version_id="ver-1",
                values={
                    "title": f"用例 {index}",
                    "module": "大模块",
                    "priority": "P1",
                    "requirement_ids": [
                        {"id": f"req-{index:05d}", "code": f"REQ-{index:05d}", "title": "需求"}
                    ],
                    "preconditions": "",
                    "steps": [],
                    "tags": [],
                    "remark": "",
                },
                origin="manual",
                status="approved",
                history=[],
                actor="Tester",
                now=now,
            )
    tree = page.tree()
    assert tree["truncated"] is True
    assert len(tree["requirements"]) == limit
    assert len(json.dumps(tree, ensure_ascii=False)) < 400_000
    # A node's title is clipped: it has to be recognised, not read in full.
    page.create("标题很长", [{"id": "req-long", "code": "REQ-L", "title": "很长的标题" * 20}], module="另一个模块")
    node = page.tree({"keyword": "标题很长"})["requirements"][0]
    assert node["title"] == ("很长的标题" * 20)[: store_mod._TREE_TITLE_CHARS]


# ---------- page ----------


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_page_shows_the_document_module_requirement_tree() -> None:
    ui = PLUGIN_DIR / "ui"
    cases_src = (ui / "cases.js").read_text(encoding="utf-8")
    picker_src = (ui / "reqpicker.js").read_text(encoding="utf-8")
    coords_src = (ui / "reqcoords.js").read_text(encoding="utf-8")
    html = (ui / "index.html").read_text(encoding="utf-8")
    css = (ui / "style.css").read_text(encoding="utf-8")

    # The tree's three levels: document (the requirement's source document) → module → requirement
    # rows. Requirement rows are the filter leaf and show the title only.
    assert "function buildDocTree(" in cases_src
    assert "function docTree(" in cases_src and "function treeRequirement(" in cases_src
    assert "function requirementRowHtml(" in cases_src
    assert 'data-tree-doc="${esc(doc.key)}"' in cases_src
    assert 'data-tree-mod="${esc(key)}"' in cases_src
    assert 'data-tree-req="${esc(req.id)}"' in cases_src
    requirement_level = cases_src[
        cases_src.index("function requirementRowHtml(") : cases_src.index("function moduleGroupHtml(")
    ]
    assert "tc-code" not in requirement_level
    assert "const text = req.title || req.code || req.id;" in cases_src

    # Every level filters by its requirement ids (the list API's requirementIds); the old
    # case-module filter is gone from the tree.
    assert "function scopeIdsFor(" in cases_src
    assert "requirementIds: selectedReqIds()" in cases_src
    assert "module: S.module" not in cases_src
    params = cases_src[cases_src.index("function listParams(") : cases_src.index("async function load(")]
    assert "withTree: 1" in params and "normalizeTree(res.tree)" in cases_src

    # Coordinates come from the snapshot first and are replaced by the live ones resolved through
    # Requirements Management (old snapshots / renamed documents / moved modules).
    assert "TC.reqcoords" in cases_src
    assert '<script src="reqcoords.js"></script>' in html
    assert "requirements.coords@1" in coords_src
    assert "PLUGIN_ID = 'com.wharttest.requirements'" in coords_src
    assert "requirements.coords@1" in (PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")

    # Folding / pinning: the document and module groups of the current selection cannot fold,
    # and focus comes back to the same row after a re-render.
    assert "function pinnedTree(" in cases_src
    assert 'data-tree-doc-toggle="${esc(docKey)}"' in cases_src
    assert 'data-tree-mod-toggle="${esc(moduleGroupKey(docKey, moduleKey))}"' in cases_src
    assert "pinnedTree(docTree()).docs.has(docKey)" in cases_src
    assert "pinnedTree(docTree()).modules.has(key)" in cases_src
    assert "['data-tree-all', 'data-tree-doc', 'data-tree-doc-toggle', 'data-tree-mod', 'data-tree-mod-toggle', 'data-tree-req']" in cases_src

    # A new case pre-links the selected requirement and defaults its module to that requirement's
    # module; the tree's clipped title is not written into the snapshot.
    blank = cases_src[cases_src.index("function blankForm(") : cases_src.index("function autoGrow(")]
    assert "module: selectedModuleName()," in blank
    assert "title: ''," in blank and "moduleId: str(req.moduleId)" in blank

    # The toolbar requirement dropdown is gone for good: markup, state and styles. What
    # replaces it where the tree is hidden is the narrow-layout select next to the module one.
    for gone in ("caseReqFilterBox", "reqFilters", "reqPopOpen", "toggleReqFilterGroup", "tc-req-filter-pop"):
        assert gone not in cases_src, gone
        assert gone not in html and gone not in css, gone
    assert "tc-tree-row--req" in css and ".tc-tree-note" in css
    # 侧栏没有「文档 N」抬头，树上各层也不挂数量（WHTEST-1511 / WHTEST-1512）
    assert "tc-tree-head" not in html and "caseTreeTotal" not in html
    assert "caseTreeTotal" not in cases_src
    assert "tc-count" not in html and "tc-count" not in cases_src and "tc-count" not in css
    assert 'class="tc-select tc-filter tc-only-compact" id="caseFilterRequirement"' in html
    assert ".tc-only-compact.tc-dd[hidden] { display: none !important; }" in css
    compact = cases_src[cases_src.index("function syncRequirementSelect(") :]
    assert "TC.syncOptions(select, options, t().allRequirements);" in compact[:900]
    assert "select.hidden = options.length === 0;" in compact[:1200]

    # AI generation picker: document groups on top, module sub-groups inside.
    assert "const moduleGroupsOfItems = (items) =>" in picker_src
    assert "data-pick-doc=" in picker_src and "data-pick-mod=" in picker_src
    assert "function docOpen(" in picker_src and "function modOpen(" in picker_src

    # The copy table names the tree in both languages.
    node = shutil.which("node")
    assert node is not None, "node is required to execute the bundled copy table"
    keys = [
        "treeLabel",
        "allCases",
        "treeTruncated",
        "noDocument",
        "noModule",
        "expandGroup",
        "collapseGroup",
    ]
    proc = subprocess.run(
        [
            node,
            "-e",
            "globalThis.window = {};"
            f"require({json.dumps(str(ui / 'i18n.js'))});"
            "const c = window.TC_I18N;"
            f"console.log(JSON.stringify(['zh', 'en'].map((lang) =>"
            f" {json.dumps(keys)}.every("
            "  (key) => typeof c[lang][key] === 'string' && c[lang][key]))));",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == [True, True]
    assert 'data-i18n-aria="treeLabel"' in html
    assert 'data-i18n="colDoc"' not in html


def test_the_tree_thins_before_the_rows_when_a_response_is_too_large() -> None:
    """The navigation tree is an index, the rows are the payload: over the frame budget the
    requirement nodes thin out first, so no page of cases becomes unreachable because of it."""
    worker, _store = _load()
    heavy = "用" * 1300  # ~3.9 KB per row in UTF-8
    items = [
        {"id": f"c{n}", "code": f"TC-{n:04d}", "title": heavy, "requirements": []} for n in range(200)
    ]
    requirements = [
        {"id": f"r{n}", "code": f"REQ-{n}", "title": heavy[:400], "count": 1, "change": ""}
        for n in range(200)
    ]
    over = {
        "ok": True,
        "items": items,
        "total": 200,
        "modules": ["模块"],
        "tree": {"requirements": requirements, "truncated": False},
    }
    assert worker._encoded_size(over) > worker.MAX_RESULT_BYTES

    fitted = worker._fit_response(over)
    assert worker._encoded_size(fitted) <= worker.MAX_RESULT_BYTES
    assert len(fitted["items"]) == 200, "no row is dropped while the tree can still thin"
    assert "truncated" not in fitted and "returned" not in fitted
    assert fitted["tree"]["truncated"] is True
    # Halved round by round, in place: the surviving nodes are a prefix of the original order.
    kept = fitted["tree"]["requirements"]
    assert 0 < len(kept) < len(requirements)
    assert [node["id"] for node in kept] == [node["id"] for node in requirements[: len(kept)]]
    assert requirements[0]["id"] == "r0" and len(over["tree"]["requirements"]) == 200, "the caller's tree is not mutated"

    # A tree with nothing to thin does not get the flag: when the rows alone are over the
    # budget it is the rows that are cut (as before), and the tree says nothing about itself.
    bare = {
        **over,
        "items": [*items, *items],
        "total": 400,
        "tree": {"requirements": [], "truncated": False},
    }
    assert worker._encoded_size(bare) > worker.MAX_RESULT_BYTES
    rows_only = worker._fit_response(bare)
    assert rows_only["tree"]["truncated"] is False
    assert len(rows_only["items"]) < 400 and rows_only["truncated"] is True


def test_exported_list_contract_gains_no_tree_field() -> None:
    """`withTree` / `tree` are page-facing details of cases/list, not part of the export."""
    manifest = yaml.safe_load((PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8"))
    listed = next(e for e in manifest["exports"] if e["name"] == "cases.list@1")
    assert not re.search(r"withTree|\btree\b", json.dumps(listed, ensure_ascii=False))


# ---------- behaviour: the real page scripts over the minimal DOM harness of wave3 ----------

# Appended to wave3's harness (minimal DOM + `setup` + `flush`): the real cases.js runs with a
# stubbed bridge, and every assertion goes through the tree's own click listener. Attribute
# values that are JSON (the module group key) are looked up by iterating: the selector engine
# does not parse quotes inside an attribute selector.
_TREE_TESTS = r"""/* =====================================================================================
 * 文档 → 模块 → 需求树（接在 wave3 的最小 DOM 台架后面）：三层都可按整组的需求 id 筛，
 * 树不随选择收窄；分组的折叠与固定、窄屏下拉都在这一组用例里。
 * ===================================================================================== */

const TREE = {
  truncated: false,
  requirements: [
    { id: 'r1', code: 'REQ-1', title: '登录成功', documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-auth', moduleName: '账号', count: 2, change: '' },
    { id: 'r2', code: 'REQ-2', title: '登录失败提示', documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-auth', moduleName: '账号', count: 3, change: 'changed' },
    { id: 'r3', code: 'REQ-3', title: '修改密码', documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-security', moduleName: '安全', count: 1, change: '' },
    { id: 'r4', code: 'REQ-4', title: '订单列表', documentId: 'doc-order', documentName: '订单需求', moduleId: 'mod-order', moduleName: '订单', count: 1, change: '' },
  ],
};
const LEGACY_TREE = {
  truncated: false,
  requirements: [
    { id: 'r9', code: 'REQ-9', title: '旧快照需求', count: 1, change: '' },
    { id: 'r8', code: 'REQ-8', title: '有文档没模块', documentId: 'doc-x', documentName: '文档X', count: 1, change: '' },
  ],
};
const LINK = (id, code, title, change) => ({ id, code, title, ...(change ? { change } : {}) });
const ROW = (id, code, title, module, requirements) => ({ id, code, title, module, priority: 'P1', status: 'approved', origin: 'manual', tags: [], versionId: 'pv-1', requirements, stepsCount: 1, requirementCount: requirements.length });
const TREE_ROWS = [
  ROW('c1', 'TC-0001', '登录成功', '登录', [LINK('r1', 'REQ-1', '登录成功')]),
  ROW('c2', 'TC-0002', '下单', '订单 / 下单', [LINK('r1', 'REQ-1', '登录成功', { state: 'deleted', at: '2026-12-11T00:00:00Z' })]),
  ROW('c3', 'TC-0003', '登录失败提示', '登录', [LINK('r2', 'REQ-2', '登录失败提示', { state: 'changed', at: '2026-12-11T00:00:00Z' })]),
  ROW('c4', 'TC-0004', '修改密码', '账号 / 安全', [LINK('r3', 'REQ-3', '修改密码')]),
  ROW('c5', 'TC-0005', '订单列表', '订单', [LINK('r4', 'REQ-4', '订单列表')]),
];
const TREE_RESPONSE = { items: TREE_ROWS, total: TREE_ROWS.length, modules: TREE.requirements.map((r) => r.moduleName), tree: TREE };

/** 取走在途的 cases/list（页面只发这一个读请求），返回它的应答句柄。 */
function takeList(env) {
  const at = env.pending.invoke.findIndex((p) => p.action === 'cases/list');
  assert.ok(at >= 0, 'expected a pending cases/list request');
  const [call] = env.pending.invoke.splice(at, 1);
  return call;
}

async function settleList(env, response = TREE_RESPONSE) {
  const call = takeList(env);
  call.resolve(response);
  await flush();
  return call.params;
}

function treeEnv() {
  const env = setup(CASES);
  env.TC.cases.bind();
  env.TC.cases.S.loaded = true;
  return env;
}

const byValue = (list, attr, value) => list.find((el) => el.getAttribute(attr) === value) || null;
const rowOf = (el) => el.closest('.tc-tree-row');
const moduleKey = (doc, mod) => doc + '\u0001' + mod;
const docLabel = (body, key) => byValue(body.querySelectorAll('[data-tree-doc]'), 'data-tree-doc', key);
const docRow = (body, key) => rowOf(docLabel(body, key));
const modLabel = (body, doc, mod) => byValue(body.querySelectorAll('[data-tree-mod]'), 'data-tree-mod', moduleKey(doc, mod));
const modRow = (body, doc, mod) => rowOf(modLabel(body, doc, mod));
const reqBtn = (body, id) => byValue(body.querySelectorAll('[data-tree-req]'), 'data-tree-req', id);
const reqRow = (body, id) => rowOf(reqBtn(body, id));
const docToggle = (body, key) => byValue(body.querySelectorAll('[data-tree-doc-toggle]'), 'data-tree-doc-toggle', key);
const modToggle = (body, doc, mod) => byValue(body.querySelectorAll('[data-tree-mod-toggle]'), 'data-tree-mod-toggle', moduleKey(doc, mod));
const docGroup = (body, key) => byValue(body.querySelectorAll('[data-tree-doc-group]'), 'data-tree-doc-group', key);
const modGroup = (body, doc, mod) => byValue(body.querySelectorAll('[data-tree-mod-group]'), 'data-tree-mod-group', moduleKey(doc, mod));

async function loadedTree() {
  const env = treeEnv();
  const load = env.TC.cases.load();
  const params = await settleList(env);
  await load;
  await flush();
  return { env, body: env.$('caseTreeBody'), tbody: env.$('caseTableBody'), params };
}

test('REQ-TREE node: document → module → requirement rows filter by that group', async () => {
  const { env, body, params } = await loadedTree();
  assert.equal(params.withTree, 1, 'the page asks for the tree on its own list call');
  const copy = env.TC.t();

  // 三层都在：文档（登录需求 / 订单需求）、模块（安全 / 账号 / 订单）、需求行
  assert.equal(docLabel(body, 'doc-login').textContent, '登录需求');
  assert.equal(docLabel(body, 'doc-order').textContent, '订单需求');
  assert.equal(modLabel(body, 'doc-login', 'mod-security').textContent, '安全');
  assert.equal(modLabel(body, 'doc-login', 'mod-auth').textContent, '账号');
  // 需求行只显示标题（不带编号）
  assert.equal(reqBtn(body, 'r1').textContent, '登录成功');
  assert.equal(reqBtn(body, 'r1').querySelector('.tc-code'), null, 'no requirement code in the tree');
  // 树上各层都不挂数量（WHTEST-1511）
  assert.equal(body.querySelectorAll('.tc-count').length, 0, 'no counts on the tree rows');
  assert.equal(docRow(body, 'doc-login').textContent, '登录需求');
  assert.equal(modRow(body, 'doc-login', 'mod-auth').textContent, '账号');
  assert.equal(reqRow(body, 'r1').textContent, '登录成功');
  // 文档按名称排序：登录需求（deng）在订单需求（ding）前
  const docNames = body.querySelectorAll('[data-tree-doc]').map((el) => el.textContent);
  assert.deepEqual(docNames, ['登录需求', '订单需求']);
  // 模块按名称排序：安全（an）在账号（zhang）前
  const loginMods = docGroup(body, 'doc-login').querySelectorAll('[data-tree-mod]').map((el) => el.textContent);
  assert.deepEqual(loginMods, ['安全', '账号']);
  assert.equal(body.querySelector('[data-tree-all="1"]').textContent, copy.allCases);
  assert.equal(body.querySelector('[data-tree-all="1"]').classList.contains('is-on'), true, 'nothing selected: the root row is on');

  // 点需求行：只按这条需求筛（不带模块筛选）
  body.dispatch('click', { target: reqBtn(body, 'r1') });
  const picked = await settleList(env);
  assert.equal(picked.requirementIds, 'r1');
  assert.equal(picked.module, undefined);
  assert.equal(picked.page, 1);
  assert.equal(reqRow(body, 'r1').classList.contains('is-on'), true);
  assert.equal(modRow(body, 'doc-login', 'mod-auth').classList.contains('is-on'), false, 'the module row yields to the requirement row under it');
  assert.equal(docRow(body, 'doc-login').classList.contains('is-on'), false);
  assert.ok(reqBtn(body, 'r2'), 'the tree is not narrowed by the selection: the sibling requirement is still listed');

  // 点模块行：按这个模块下的全部需求筛
  body.dispatch('click', { target: modLabel(body, 'doc-login', 'mod-auth') });
  const moduleOnly = await settleList(env);
  assert.equal(moduleOnly.requirementIds, 'r1,r2');
  assert.equal(modRow(body, 'doc-login', 'mod-auth').classList.contains('is-on'), true);
  assert.equal(body.querySelector('.tc-tree-row--req.is-on'), null, 'no requirement row stays lit after the module was chosen alone');

  // 点文档行：按这个文档下的全部需求筛（模块顺序：安全在前，所以 r3 先）
  body.dispatch('click', { target: docLabel(body, 'doc-login') });
  const docOnly = await settleList(env);
  assert.equal(docOnly.requirementIds, 'r3,r1,r2');
  assert.equal(docRow(body, 'doc-login').classList.contains('is-on'), true);
  assert.equal(body.querySelector('.tc-tree-row--module.is-on'), null);

  // 根行「全部用例」：清掉选择
  body.dispatch('click', { target: body.querySelector('[data-tree-all="1"]') });
  const all = await settleList(env);
  assert.equal(all.requirementIds, '');
  assert.equal(body.querySelector('[data-tree-all="1"]').classList.contains('is-on'), true);
});

test('REQ-TREE fallbacks: requirements without a document / module land in the fallback groups', async () => {
  const env = treeEnv();
  const load = env.TC.cases.load();
  await settleList(env, { items: TREE_ROWS, total: TREE_ROWS.length, modules: [], tree: LEGACY_TREE });
  await load;
  await flush();
  const body = env.$('caseTreeBody');
  const copy = env.TC.t();

  // 没有文档 / 模块的快照落到兜底组，不丢行；兜底文档组永远在最后
  const docNames = body.querySelectorAll('[data-tree-doc]').map((el) => el.textContent);
  assert.deepEqual(docNames, ['文档X', copy.noDocument]);
  const fallbackDoc = byValue(body.querySelectorAll('[data-tree-doc]'), 'data-tree-doc', '__no_doc__');
  assert.ok(fallbackDoc, 'the fallback document group exists');
  const fallbackMod = byValue(body.querySelectorAll('[data-tree-mod]'), 'data-tree-mod', '__no_doc__\u0001__no_module__');
  assert.ok(fallbackMod && fallbackMod.textContent === copy.noModule, 'the fallback module group exists');
  assert.equal(reqBtn(body, 'r9').textContent, '旧快照需求');
  // 有文档没模块的需求进文档组的「未分配模块」子组
  const docXMods = docGroup(body, 'doc-x').querySelectorAll('[data-tree-mod]').map((el) => el.textContent);
  assert.deepEqual(docXMods, [copy.noModule]);
  assert.ok(reqBtn(body, 'r8'));
});

test('REQ-TREE coords: old snapshots are regrouped from the coordinates resolved through Requirements Management', async () => {
  const PLAIN = {
    truncated: false,
    requirements: [
      { id: 'r1', code: 'REQ-1', title: '登录成功', count: 1, change: '' },
      { id: 'r2', code: 'REQ-2', title: '登录失败提示', count: 1, change: '' },
      { id: 'r3', code: 'REQ-3', title: '修改密码', count: 1, change: '' },
    ],
  };
  const COORDS = {
    r1: { documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-auth', moduleName: '账号' },
    r2: { documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-auth', moduleName: '账号' },
    r3: { documentId: 'doc-login', documentName: '登录需求', moduleId: 'mod-security', moduleName: '安全' },
  };
  let resolved = false;
  const asked = [];
  const env = treeEnv();
  env.TC.reqcoords = {
    get: (id) => (resolved ? COORDS[id] || null : null),
    resolve: async (ids) => {
      asked.push([...ids]);
      resolved = true;
      return true;
    },
  };
  const load = env.TC.cases.load();
  await settleList(env, { items: TREE_ROWS, total: TREE_ROWS.length, modules: [], tree: PLAIN });
  await load;
  await flush();
  const body = env.$('caseTreeBody');
  // 解析按需求 id 批量问了一次
  assert.deepEqual(asked, [['r1', 'r2', 'r3']]);
  // 坐标回来后树被重建成文档 → 模块 → 需求
  assert.equal(docLabel(body, 'doc-login').textContent, '登录需求');
  assert.deepEqual(docGroup(body, 'doc-login').querySelectorAll('[data-tree-mod]').map((el) => el.textContent), ['安全', '账号']);
  assert.equal(reqBtn(body, 'r1').textContent, '登录成功');
  // 快照已有的坐标先显示，解析回来的新坐标覆盖（需求侧改名 / 换模块）
  const RENAMED = {
    get: (id) => ({ documentId: 'doc-login', documentName: '登录需求（新）', moduleId: 'mod-auth', moduleName: '账号' }),
    resolve: async () => true,
  };
  const env2 = treeEnv();
  env2.TC.reqcoords = RENAMED;
  const load2 = env2.TC.cases.load();
  await settleList(env2, { items: TREE_ROWS, total: TREE_ROWS.length, modules: [], tree: PLAIN });
  await load2;
  await flush();
  assert.equal(docLabel(env2.$('caseTreeBody'), 'doc-login').textContent, '登录需求（新）');
});

test('REQ-TREE marks: nodes carry the change mark, the narrow-screen select picks a node, folded groups open', async () => {
  const { env, body, tbody } = await loadedTree();
  const copy = env.TC.t();

  // 列表不再有「关联需求」列（WHTEST-1516）：行里没有需求 chip；变更标记的合并只看树节点
  // （扁平索引里同一需求只有一行，标记取最重的）
  assert.equal(tbody.querySelectorAll('[data-req-filter]').length, 0, 'the list no longer renders requirement chips');
  const changed = reqRow(body, 'r2');
  assert.equal(changed.classList.contains('is-req-changed'), true);
  assert.ok(changed.querySelector('.tc-req-mark'), 'a changed requirement wears the change mark icon');
  const plain = reqRow(body, 'r1');
  assert.equal(plain.classList.contains('is-req-changed'), false);

  // 模块默认展开；点折叠后需求行收起，再点展开
  const authToggle = () => modToggle(body, 'doc-login', 'mod-auth');
  assert.equal(authToggle().getAttribute('aria-expanded'), 'true');
  body.dispatch('click', { target: authToggle() });
  assert.equal(reqBtn(body, 'r1'), null, 'folding a module hides its requirement rows');
  assert.equal(body.querySelectorAll('[data-tree-req]').length, 2, 'the other module and document keep their rows');
  assert.equal(authToggle().getAttribute('aria-expanded'), 'false');
  assert.equal(authToggle().getAttribute('aria-label'), copy.expandGroup);
  body.dispatch('click', { target: authToggle() });
  assert.ok(reqBtn(body, 'r1'));
  // 文档组也能折叠：子模块一起收起
  const loginToggle = () => docToggle(body, 'doc-login');
  body.dispatch('click', { target: loginToggle() });
  assert.equal(modLabel(body, 'doc-login', 'mod-auth'), null);
  assert.equal(reqBtn(body, 'r1'), null);
  body.dispatch('click', { target: loginToggle() });
  assert.ok(reqBtn(body, 'r1'));

  // 窄屏需求下拉选中一条需求：只按需求收窄；用户折起来的模块只要含这条需求就重新展开
  body.dispatch('click', { target: authToggle() });
  const reqSelect = env.$('caseFilterRequirement');
  reqSelect.value = 'r1';
  reqSelect.dispatch('change');
  const bySelect = await settleList(env);
  assert.equal(bySelect.requirementIds, 'r1');
  assert.equal(bySelect.module, undefined, 'the requirement select keeps the case-module filter empty');
  assert.equal(reqRow(body, 'r1').classList.contains('is-on'), true);
  assert.equal(authToggle().getAttribute('aria-expanded'), 'true', 'a folded module holding the selection opens again');
  assert.equal(body.querySelector('[data-tree-all="1"]').classList.contains('is-on'), false);
  // 根行「全部用例」：取消需求筛选
  body.dispatch('click', { target: body.querySelector('[data-tree-all="1"]') });
  const cleared = await settleList(env);
  assert.equal(cleared.requirementIds, '');
  assert.equal(body.querySelector('.tc-tree-row--req.is-on'), null);

  // 选择清掉后，之前被用户折叠的模块回到收起状态：先展开再点需求
  assert.equal(reqBtn(body, 'r2'), null);
  body.dispatch('click', { target: authToggle() });
  assert.ok(reqBtn(body, 'r2'));

  // 含着选中需求的文档 / 模块折不起来；别的组照常工作
  body.dispatch('click', { target: reqBtn(body, 'r2') });
  await settleList(env);
  body.dispatch('click', { target: loginToggle() });
  assert.equal(loginToggle().getAttribute('aria-expanded'), 'true', 'a pinned document group ignores its fold button');
  body.dispatch('click', { target: authToggle() });
  assert.equal(authToggle().getAttribute('aria-expanded'), 'true', 'a pinned module group ignores its fold button');
  // 另一个文档组的折叠按钮照常工作
  body.dispatch('click', { target: docToggle(body, 'doc-order') });
  assert.equal(docToggle(body, 'doc-order').getAttribute('aria-expanded'), 'false');
  assert.equal(env.TC.cases.S.reqFilter.id, 'r2');
});

test('REQ-TREE bounds: a cut tree says so, the empty-state reset clears the selection, a tree-less response is fine', async () => {
  const env = treeEnv();
  const load = env.TC.cases.load();
  await settleList(env, { items: [], total: 0, modules: [], tree: { requirements: TREE.requirements, truncated: true } });
  await load;
  await flush();
  const body = env.$('caseTreeBody');
  assert.equal(body.querySelector('.tc-tree-note').textContent, env.TC.t().treeTruncated);

  // 空态里的「重置筛选」把树上的选择一并清掉
  body.dispatch('click', { target: reqBtn(body, 'r2') });
  await settleList(env, { items: [], total: 0, modules: [], tree: TREE });
  assert.equal(env.TC.cases.S.reqFilter.id, 'r2');
  assert.equal(body.querySelector('.tc-tree-note'), null, 'the last response was not cut: no note');
  const reset = env.$('caseEmpty').querySelector('[data-empty-act="reset"]');
  assert.ok(reset, 'an empty list under a filter offers the reset action');
  env.$('caseEmpty').dispatch('click', { target: reset });
  await settleList(env, { items: TREE_ROWS, total: TREE_ROWS.length, modules: [] });
  assert.equal(env.TC.cases.S.reqFilter, null);
  assert.equal(env.TC.cases.S.scope.kind, 'all');
  assert.equal(body.querySelectorAll('[data-tree-req]').length, 0, 'a response without the tree leaves the root row alone');
  assert.ok(body.querySelector('[data-tree-all="1"]'));
});

test('REQ-TREE large: a group over the filter cap asks for a module instead of sending it', async () => {
  const big = {
    truncated: false,
    requirements: Array.from({ length: 301 }, (_, i) => ({
      id: 'r' + i,
      code: 'REQ-' + i,
      title: '需求 ' + i,
      documentId: 'doc-big',
      documentName: '大文档',
      moduleId: 'mod-' + (i % 2),
      moduleName: '模块' + (i % 2),
      count: 1,
      change: '',
    })),
  };
  const env = treeEnv();
  const load = env.TC.cases.load();
  await settleList(env, { items: TREE_ROWS, total: TREE_ROWS.length, modules: [], tree: big });
  await load;
  await flush();
  const body = env.$('caseTreeBody');
  const pendingLists = () => env.pending.invoke.filter((p) => p.action === 'cases/list').length;
  const before = pendingLists();
  // 整组 301 条超过 /cases/list 一次的 300 条上限：不发必然被拒的请求，提示改选模块 / 需求
  body.dispatch('click', { target: docLabel(body, 'doc-big') });
  assert.equal(pendingLists(), before, 'no list request for an over-cap document');
  assert.equal(env.TC.cases.S.scope.kind, 'all');
  const lastToast = env.calls.toasts[env.calls.toasts.length - 1];
  assert.equal(lastToast.tone, 'info');
  assert.ok(lastToast.message.includes('300'));
  // 它下面的模块只有 151 / 150 条：照常可选
  body.dispatch('click', { target: modLabel(body, 'doc-big', 'mod-0') });
  const picked = await settleList(env);
  assert.equal(picked.requirementIds.split(',').length, 151);
});

test('REQ-TREE narrow: the module select lists document › module and the requirement select lists requirements', async () => {
  const { env, body } = await loadedTree();
  const copy = env.TC.t();
  const reqSelect = env.$('caseFilterRequirement');
  const modSelect = env.$('caseFilterModule');
  const optionsOf = (select) => select.querySelectorAll('option');
  const textsOf = (select) => optionsOf(select).map((option) => option.textContent);
  const valuesOf = (select) => optionsOf(select).map((option) => option.getAttribute('value'));
  const pick = async (select, value) => {
    select.value = value;
    select.dispatch('change', { target: select });
    return settleList(env);
  };

  // 模块下拉：树里的「文档 › 模块」；值 = JSON [文档键, 模块键]
  assert.deepEqual(textsOf(modSelect), [
    copy.allModules,
    '登录需求 › 安全',
    '登录需求 › 账号',
    '订单需求 › 订单',
  ]);
  assert.deepEqual(valuesOf(modSelect).slice(1), [
    moduleKey('doc-login', 'mod-security'),
    moduleKey('doc-login', 'mod-auth'),
    moduleKey('doc-order', 'mod-order'),
  ]);
  // 需求下拉：带模块名前缀；值是需求 id
  assert.equal(reqSelect.hidden, false);
  assert.deepEqual(textsOf(reqSelect), [
    copy.allRequirements,
    '安全 › REQ-3 修改密码',
    '账号 › REQ-1 登录成功',
    '账号 › REQ-2 登录失败提示',
    '订单 › REQ-4 订单列表',
  ]);
  assert.deepEqual(valuesOf(reqSelect).slice(1), ['r3', 'r1', 'r2', 'r4']);

  // 选模块：按模块下的全部需求筛，需求下拉收窄到该模块
  const picked = await pick(modSelect, moduleKey('doc-login', 'mod-auth'));
  assert.equal(picked.requirementIds, 'r1,r2');
  assert.deepEqual(textsOf(reqSelect), [
    copy.allRequirements,
    '账号 › REQ-1 登录成功',
    '账号 › REQ-2 登录失败提示',
  ]);
  // 选需求：只按需求筛；模块下拉跟着亮出它所属的模块
  const byReq = await pick(reqSelect, 'r2');
  assert.equal(byReq.requirementIds, 'r2');
  assert.equal(modSelect.value, moduleKey('doc-login', 'mod-auth'));
  // 清空需求下拉：回到模块下拉选中的模块
  const cleared = await pick(reqSelect, '');
  assert.equal(cleared.requirementIds, 'r1,r2');
  assert.equal(modSelect.value, moduleKey('doc-login', 'mod-auth'));
  // 换模块：需求下拉跟着换选项
  const switched = await pick(modSelect, moduleKey('doc-login', 'mod-security'));
  assert.equal(switched.requirementIds, 'r3');
  assert.deepEqual(textsOf(reqSelect), [copy.allRequirements, '安全 › REQ-3 修改密码']);

  // 在树里（宽屏）点「全部用例」：两个下拉回到全部
  body.dispatch('click', { target: body.querySelector('[data-tree-all="1"]') });
  await settleList(env);
  assert.equal(env.TC.cases.S.scope.kind, 'all');
  assert.equal(modSelect.value, '');
  assert.equal(reqSelect.value, '');

  // 版本 / 项目切换后的重置：下拉清空并隐藏，等下一次取数回来再出现
  // （台架里表格与 tbody 是分开登记的两个元素，reset 会清表格的 tbody：先给它挂一个）
  env.$('caseTable').appendChild(new El('tbody'));
  env.TC.cases.reset();
  assert.equal(reqSelect.hidden, true);
  assert.equal(optionsOf(reqSelect).length, 0);
});

test('REQ-TREE columns: the list drops the requirement column and shows creator and updated time (WHTEST-1516)', async () => {
  const env = setup(CASES);
  env.TC.cases.bind();
  const S = env.TC.cases.S;
  S.loaded = true;
  S.total = 2;
  const updatedIso = '2026-12-15T01:02:03Z';
  S.items = [
    { id: 'c1', code: 'TC-0001', title: '登录成功', module: '登录', priority: 'P1', status: 'approved', origin: 'manual', tags: [], versionId: 'pv-1', requirements: [LINK('r1', 'REQ-1', '登录成功')], requirementCount: 1, stepsCount: 1, createdBy: '张工', updatedAt: updatedIso },
    { id: 'c2', code: 'TC-0002', title: '旧用例', module: '', priority: 'P2', status: 'pending', origin: 'manual', tags: [], versionId: 'pv-1', requirements: [], requirementCount: 0, stepsCount: 0 },
  ];
  env.TC.cases.render();
  const tbody = env.$('caseTableBody');
  const row = (id) => tbody.querySelector('tr[data-id="' + id + '"]');
  const first = row('c1');
  assert.equal(tbody.querySelectorAll('[data-req-filter]').length, 0, 'no requirement chips in the list');
  assert.equal(first.querySelector('.tc-c-reqs'), null, 'no requirement cell');
  assert.equal(first.querySelector('.tc-c-creator').textContent, '张工');
  const updated = first.querySelector('.tc-c-updated').textContent;
  assert.equal(updated, env.TC.formatTime(updatedIso), 'the updated time is shown in local time');
  assert.ok(/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(updated), updated);
  const second = row('c2');
  assert.equal(second.querySelector('.tc-c-creator').textContent, '—');
  assert.equal(second.querySelector('.tc-c-updated').textContent, '—');
});
"""


@pytest.mark.skip(reason="vanilla test-cases UI was replaced by React + antd; its behaviour is covered by the plugin Vitest suite")
def test_requirement_tree_behaviour(tmp_path: Path) -> None:
    """The tree's own click listener, the narrow-screen selects and the empty-state reset drive the real page."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node 不存在，跳过 test-cases 前端行为用例")
    harness = tmp_path / "tc_ui_requirement_tree.test.mjs"
    harness.write_text(_NODE_HARNESS + _TREE_TESTS, encoding="utf-8")
    result = subprocess.run(
        [node, "--test", "--test-reporter=tap", "--test-name-pattern=REQ-TREE", str(harness)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "TC_UI_DIR": str(PLUGIN_DIR / "ui")},
    )
    assert result.returncode == 0, (result.stdout + result.stderr)[-8000:]
    assert "# fail 0" in result.stdout, result.stdout[-4000:]
    assert "# pass 8" in result.stdout, result.stdout[-4000:]
