"""WHTEST-2228 需求侧两条支线：

1. ``requirements/ack-changes``（export requirements.acknowledge_changes@1）：批量清除
   new / modified 修订标记——变更标记是「待处理」提示，消费方（测试用例插件）为需求
   （重新）生成过用例后调用；deleted 标记与归档行不动，未知 / 跨项目 id 进 missing。
2. ``documents/list`` 的 ``withRequirements``：模块附带活跃需求点（id / code / title /
   changeTag），供测试用例页把树按需求侧真实结构整棵展示；默认关闭保持目录精简。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = PLUGIN_DIR / "backend"

# 插件局部模块与其依赖顺序（store 依赖 ai_prompts、commit_impact 依赖 store）。
_REQ_LOCAL_MODULES = ("ai_prompts", "diff_engine", "parser", "store", "commit_impact", "exporter")
_REQ_LOADER_CACHE = "_wharttest_requirements_ack_changes_loaded"
_REQ_WORKER_MOD_NAME = "_wharttest_requirements_worker_ack_changes"


def _load_req_runtime() -> dict[str, Any]:
    """整组加载插件局部模块与 worker（隔离窗口，同 tests/test_requirements_split_batching.py）。

    worker.py 按顶层裸名 import 同目录模块（store / ai_prompts / …），所以加载期间插件目录要在
    sys.path 里、裸名要在 sys.modules 里可解析。此前这里只按唯一名加载两个文件，裸名 import 全靠
    别的测试文件残留在 sys.modules / sys.path 里的东西，单独跑本文件必挂
    （ModuleNotFoundError: ai_prompts）。窗口关闭即还原 sys.path 与 sys.modules，不与其它插件的
    同名局部模块串味；结果按唯一缓存名整组复用，进程内只加载一次。
    """
    cached = sys.modules.get(_REQ_LOADER_CACHE)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved = {name: sys.modules.pop(name) for name in _REQ_LOCAL_MODULES if name in sys.modules}
    sys.path.insert(0, str(REQ_BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in _REQ_LOCAL_MODULES:
            spec = importlib.util.spec_from_file_location(name, REQ_BACKEND_DIR / f"{name}.py")
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
        # worker 在同一窗口内 exec：模块级裸名 import 由窗口内的别名满足，exec 完成后引用已绑定。
        worker_spec = importlib.util.spec_from_file_location(
            _REQ_WORKER_MOD_NAME, REQ_BACKEND_DIR / "worker.py"
        )
        assert worker_spec is not None and worker_spec.loader is not None
        worker_mod = importlib.util.module_from_spec(worker_spec)
        sys.modules[_REQ_WORKER_MOD_NAME] = worker_mod
        worker_spec.loader.exec_module(worker_mod)
        loaded["worker"] = worker_mod
    finally:
        sys.path[:] = prev_path
        for name in _REQ_LOCAL_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[_REQ_LOADER_CACHE] = loaded  # type: ignore[assignment]
    return loaded


@pytest.fixture()
def rt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    runtime = _load_req_runtime()
    return runtime["worker"].RequirementsRuntime(runtime["store"].RequirementsStore(tmp_path / "req-ack"))


def _seed_document(rt: Any, host: dict[str, str], doc_id: str, name: str) -> str:
    """The catalog needs a document row; modules and requirements attach to it."""
    store = rt.store
    with store._lock, store._connect() as conn:
        conn.execute(
            "INSERT INTO documents (id, tenant_id, project_id, name, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '2026-12-20T00:00:00', '2026-12-20T00:00:00')",
            (doc_id, host["tenantId"], host["projectId"], name),
        )
    mod = rt.handle_invoke(
        "modules/create", {"_host": host, "documentId": doc_id, "name": "登录模块"}
    )["module"]
    return str(mod["id"])


def _create_req(
    rt: Any,
    host: dict[str, str],
    *,
    title: str,
    doc_id: str,
    mod_id: str,
    change_tag: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "_host": host,
        "title": title,
        "documentId": doc_id,
        "moduleId": mod_id,
    }
    if change_tag is not None:
        payload["changeTag"] = change_tag
    return rt.handle_invoke("requirements/create", payload)["requirement"]


def test_ack_changes_clears_new_and_modified_keeps_deleted_and_reports_missing(rt: Any) -> None:
    host = {"tenantId": "t-1", "projectId": "p-ack", "userId": "u-1"}
    mod_id = _seed_document(rt, host, "doc-ack", "登录文档")
    req_new = _create_req(rt, host, title="新增需求", doc_id="doc-ack", mod_id=mod_id)["id"]
    req_modified = _create_req(
        rt, host, title="修改需求", doc_id="doc-ack", mod_id=mod_id, change_tag="modified"
    )["id"]
    # An explicitly cleared point rides along: the UPDATE only matches new / modified rows.
    req_clean = _create_req(rt, host, title="已清标记需求", doc_id="doc-ack", mod_id=mod_id)["id"]
    rt.handle_invoke("requirements/update", {"_host": host, "id": req_clean, "changeTag": ""})

    res = rt.handle_invoke(
        "requirements/ack-changes",
        {"_host": host, "requirementIds": [req_new, req_modified, req_clean, "req-404"]},
    )
    assert res["ok"] is True
    assert res["cleared"] == 2
    assert res["missing"] == ["req-404"]

    listed = rt.handle_invoke("requirements/list", {"_host": host})["items"]
    tags = {r["id"]: r["changeTag"] for r in listed}
    assert tags[req_new] == ""
    assert tags[req_modified] == ""
    assert tags[req_clean] == ""

    # A second round is a no-op: the marks are already gone.
    again = rt.handle_invoke(
        "requirements/ack-changes", {"_host": host, "requirementIds": [req_new]}
    )
    assert again["cleared"] == 0
    assert again["missing"] == []

    # An empty id list is a readable rejection, not a silent wipe-all: handle_invoke turns the
    # StoreError into the business failure envelope (no stack) and every remaining mark is left
    # exactly as it was.
    req_kept = _create_req(
        rt, host, title="不应被清标记的需求", doc_id="doc-ack", mod_id=mod_id, change_tag="modified"
    )["id"]
    empty = rt.handle_invoke("requirements/ack-changes", {"_host": host, "requirementIds": []})
    assert empty["ok"] is False and empty["code"] == "invalid_request"
    kept = rt.handle_invoke("requirements/get", {"_host": host, "id": req_kept})["requirement"]
    assert kept["changeTag"] == "modified"


def test_documents_list_with_requirements_attaches_live_points(rt: Any) -> None:
    host = {"tenantId": "t-1", "projectId": "p-ack", "userId": "u-1"}
    mod_id = _seed_document(rt, host, "doc-ack", "登录文档")
    point = _create_req(rt, host, title="手机号登录", doc_id="doc-ack", mod_id=mod_id)
    _create_req(
        rt, host, title="修改过的需求", doc_id="doc-ack", mod_id=mod_id, change_tag="modified"
    )

    plain = rt.handle_invoke("documents/list", {"_host": host})
    row = next(d for d in plain["items"] if d["id"] == "doc-ack")
    assert all("requirements" not in m for m in row["modules"])

    full = rt.handle_invoke("documents/list", {"_host": host, "withRequirements": True})
    row = next(d for d in full["items"] if d["id"] == "doc-ack")
    mod = next(m for m in row["modules"] if m["id"] == mod_id)
    by_title = {r["title"]: r for r in mod["requirements"]}
    assert by_title["手机号登录"]["id"] == point["id"]
    assert by_title["手机号登录"]["changeTag"] == "new"
    assert by_title["修改过的需求"]["changeTag"] == "modified"
    # Only id / code / title / changeTag travel; descriptions stay behind.
    assert set(by_title["手机号登录"].keys()) == {"id", "code", "title", "changeTag"}
