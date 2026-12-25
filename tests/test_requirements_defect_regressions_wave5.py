"""第三批 G-A 回归（WHTEST-1256 / 1259 / 1260 / 1274）：

- 评审 / 需码对照的「进行中」状态原先只活在页面 iframe 内存里：切走再回来进度被重置（1256 / 1260），
  退出项目再进进行中的评审显示回「未评审」（1274）。修复把进行中的运行按「租户 × 项目 × 发起人 ×
  kind × run_key」落插件库（ai_page_runs），running 是唯一落库状态、收尾即删行，页面按租期判
  「进行中」还是孤儿行。这里覆盖 store 落库语义与 worker 透传（含发起人隔离）；页面侧租期判定、
  恢复条目与接线的行为级用例在 apps/web/tests/requirementsPageRuns.test.ts。
- 文档预览页历史版本补删除（1259）：至少保留一个版本；删最新版时把文档上的最新版镜像字段对齐到
  剩余的最新版本；worker 动作 documents/version-delete 带删后的完整文档视图。

WHTEST-1251 / 1252 / 1267 的页面侧与桥侧修复分别在 apps/web/tests/requirementsSplitDrafts.test.ts
（done 无结果行在租期内不判 live）与 requirementsAiBridge.test.ts（host.ai.complete 的 30 分钟兜底）。
"""

from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"


def _load_plugin_modules() -> tuple[Any, Any]:
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import store  # type: ignore[import-not-found]

    return store, store  # type: ignore[return-value]


def _load_worker_module() -> Any:
    _load_plugin_modules()
    mod_name = "_wharttest_requirements_worker_wave5"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _runtime(tmp_path: Path, name: str):
    store_mod, _ = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-wave5", "userId": "u-1", "userDisplayName": "QA"}
    return rt, store, host


def _import_doc(rt, host, *, name="doc.md", text="# 登录\n支持密码登录。\n", **kw) -> str:
    payload = {
        "_host": host,
        "name": name,
        "filename": name,
        "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
        "autoSplitModules": False,
        "autoSplitRequirements": False,
    }
    payload.update(kw)
    res = rt.handle_invoke("documents/import", payload)
    assert res["ok"] is True, res
    return res["document"]["id"]


def _two_version_doc(rt, host, *, name="hist.md") -> tuple[str, str]:
    doc_id = _import_doc(
        rt, host,
        name=name,
        text="# 登录\n支持密码登录。\n",
        versionLabel="V1",
        projectVersionId="pv-1",
        projectVersionName="v1.0",
    )
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "hist-v2.md",
            "fileBase64": base64.b64encode(
                "# 登录\n支持密码登录与 MFA 二次验证。\n登录失败提示剩余重试次数。\n".encode()
            ).decode("ascii"),
            "versionLabel": "V2",
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True, up
    return doc_id, str(up["versionId"])


# ---------- ai_page_runs：落库语义（WHTEST-1256 / 1260 / 1274） ----------


def test_page_run_save_updates_the_same_row_and_lists_newest_first(tmp_path: Path) -> None:
    _, store, _ = _runtime(tmp_path, "pagerun-upsert")
    first = store.save_page_run(
        "t-1", "p-wave5", "u-1", kind="doc_review", run_key="doc-1",
        progress={"tasks": [{"id": "dim-1", "status": "running"}]},
    )
    assert first["status"] == "running"
    assert first["progress"] == {"tasks": [{"id": "dim-1", "status": "running"}]}

    beat = store.save_page_run(
        "t-1", "p-wave5", "u-1", kind="doc_review", run_key="doc-1",
        progress={"tasks": [{"id": "dim-1", "status": "done"}, {"id": "dim-2", "status": "running"}]},
    )
    assert beat["id"] == first["id"], "同一 (kind, run_key) 心跳重存是同一行"
    assert beat["updatedAt"] >= first["updatedAt"], "心跳刷新 updated_at，租期才续得上"

    store.save_page_run("t-1", "p-wave5", "u-1", kind="compare_align", run_key="doc-1:pv:full:")
    runs = store.list_page_runs("t-1", "p-wave5", "u-1")
    assert [r["runKey"] for r in runs] == ["doc-1:pv:full:", "doc-1"], "按 updated_at 倒序"
    assert [r["kind"] for r in store.list_page_runs("t-1", "p-wave5", "u-1", kind="doc_review")] == ["doc_review"]


def test_page_run_rows_are_strictly_per_owner(tmp_path: Path) -> None:
    _, store, _ = _runtime(tmp_path, "pagerun-owner")
    mine = store.save_page_run("t-1", "p-wave5", "u-1", kind="doc_review", run_key="doc-1")
    theirs = store.save_page_run("t-1", "p-wave5", "u-2", kind="doc_review", run_key="doc-1")
    assert mine["id"] != theirs["id"]
    assert [r["id"] for r in store.list_page_runs("t-1", "p-wave5", "u-1")] == [mine["id"]]
    assert [r["id"] for r in store.list_page_runs("t-1", "p-wave5", "u-2")] == [theirs["id"]]
    # 删行按发起人隔离：u-2 删的是自己那条同键行，u-1 的原样保留
    assert store.delete_page_run("t-1", "p-wave5", "u-2", kind="doc_review", run_key="doc-1") is True
    assert [r["id"] for r in store.list_page_runs("t-1", "p-wave5", "u-1")] == [mine["id"]], "别人删不掉我的行"
    assert store.delete_page_run("t-1", "p-wave5", "u-2", kind="doc_review", run_key="doc-1") is False
    assert store.delete_page_run("t-1", "p-wave5", "u-1", kind="doc_review", run_key="doc-1") is True
    assert store.list_page_runs("t-1", "p-wave5", "u-1") == []


def test_page_run_rejects_bad_kind_and_empty_key_and_drops_oversized_progress(tmp_path: Path) -> None:
    _, store, _ = _runtime(tmp_path, "pagerun-guard")
    try:
        store.save_page_run("t-1", "p-wave5", "u-1", kind="split", run_key="doc-1")
        raise AssertionError("无效的运行类型必须被拒绝")
    except Exception as err:  # StoreError
        assert getattr(err, "code", "") == "invalid_request"
    try:
        store.save_page_run("t-1", "p-wave5", "u-1", kind="doc_review", run_key="  ")
        raise AssertionError("空 run_key 必须被拒绝")
    except Exception as err:
        assert getattr(err, "code", "") == "invalid_request"

    oversized = store.save_page_run(
        "t-1", "p-wave5", "u-1", kind="doc_review", run_key="doc-big",
        progress={"tasks": [{"id": "dim-1", "name": "x" * (64 * 1024 + 10), "status": "running"}]},
    )
    assert oversized["status"] == "running"
    assert oversized["progress"] is None, "超大进度不落库：行保留做状态记账"


def test_page_run_per_owner_kind_cap_keeps_the_newest_rows(tmp_path: Path) -> None:
    from store import PAGE_RUN_MAX_PER_OWNER  # type: ignore[import-not-found]

    _, store, _ = _runtime(tmp_path, "pagerun-cap")
    for i in range(PAGE_RUN_MAX_PER_OWNER + 3):
        store.save_page_run("t-1", "p-wave5", "u-1", kind="doc_review", run_key=f"doc-{i}")
    runs = store.list_page_runs("t-1", "p-wave5", "u-1", kind="doc_review")
    assert len(runs) == PAGE_RUN_MAX_PER_OWNER
    kept = {r["runKey"] for r in runs}
    assert "doc-0" not in kept and f"doc-{PAGE_RUN_MAX_PER_OWNER + 2}" in kept


# ---------- worker：ai/page-runs 透传与发起人注入 ----------


def test_worker_page_run_roundtrip_uses_host_user_as_owner(tmp_path: Path) -> None:
    rt, store, host = _runtime(tmp_path, "pagerun-worker")
    saved = rt.handle_invoke(
        "ai/page-run-save",
        {"_host": host, "kind": "doc_review", "runKey": "doc-9", "progress": {"tasks": []}},
    )
    assert saved["ok"] is True and saved["run"]["runKey"] == "doc-9"
    listed = rt.handle_invoke("ai/page-runs", {"_host": host})
    assert listed["ok"] is True and listed["serverNow"]
    assert [r["runKey"] for r in listed["runs"]] == ["doc-9"]
    # 其它用户看不到也删不了这一行
    other = {**host, "userId": "u-9"}
    assert rt.handle_invoke("ai/page-runs", {"_host": other})["runs"] == []
    deleted = rt.handle_invoke(
        "ai/page-run-delete", {"_host": other, "kind": "doc_review", "runKey": "doc-9"}
    )
    assert deleted == {"ok": True, "deleted": False}
    deleted = rt.handle_invoke(
        "ai/page-run-delete", {"_host": host, "kind": "doc_review", "runKey": "doc-9"}
    )
    assert deleted == {"ok": True, "deleted": True}
    assert store.list_page_runs("t-1", "p-wave5", "u-1") == []


# ---------- documents/version-delete：历史版本删除（WHTEST-1259） ----------


def test_delete_middle_version_keeps_latest_mirrors(tmp_path: Path) -> None:
    rt, _, host = _runtime(tmp_path, "verdel-middle")
    doc_id, v2_id = _two_version_doc(rt, host)
    rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "hist-v3.md",
            "fileBase64": base64.b64encode("# 登录\n支持 SSO。\n".encode()).decode("ascii"),
            "versionLabel": "V3",
            "projectVersionId": "pv-3",
            "projectVersionName": "v3.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    doc = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    v1_id = doc["versions"][-1]["id"]
    assert doc["currentVersion"] == "V3"

    res = rt.handle_invoke(
        "documents/version-delete", {"_host": host, "documentId": doc_id, "versionId": v1_id}
    )
    assert res["ok"] is True and res["deleted"] == v1_id
    assert res["deletedWasLatest"] is False
    after = res["document"]
    assert [v["versionLabel"] for v in after["versions"]] == ["V3", "V2"]
    assert after["currentVersion"] == "V3", "删中间版本不影响最新版镜像"


def test_delete_latest_version_repoints_document_mirrors(tmp_path: Path) -> None:
    rt, store, host = _runtime(tmp_path, "verdel-latest")
    doc_id, v2_id = _two_version_doc(rt, host)
    res = rt.handle_invoke(
        "documents/version-delete", {"_host": host, "documentId": doc_id, "versionId": v2_id}
    )
    assert res["ok"] is True and res["deletedWasLatest"] is True
    after = res["document"]
    assert [v["versionLabel"] for v in after["versions"]] == ["V1"]
    assert after["currentVersion"] == "V1", "删最新版后 current_version 对齐到剩余的最新版"
    assert after["projectVersionId"] == "pv-1"
    with store._lock, store._connect() as conn:  # noqa: SLF001 - 测试直读镜像字段
        row = conn.execute(
            "SELECT current_version, project_version_id, project_version_name FROM documents WHERE id = ?",
            (doc_id,),
        ).fetchone()
    assert row["current_version"] == "V1"
    assert row["project_version_id"] == "pv-1"
    assert row["project_version_name"] == "v1.0"


def test_delete_refuses_the_last_version_and_missing_rows(tmp_path: Path) -> None:
    rt, _, host = _runtime(tmp_path, "verdel-guard")
    doc_id, v2_id = _two_version_doc(rt, host)
    doc = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    v1_id = doc["versions"][-1]["id"]

    res = rt.handle_invoke(
        "documents/version-delete", {"_host": host, "documentId": doc_id, "versionId": v2_id}
    )
    assert res["ok"] is True
    # handle_invoke 把 StoreError 归一成 {"ok": False, code, message}：错误码逐一对上
    res = rt.handle_invoke(
        "documents/version-delete", {"_host": host, "documentId": doc_id, "versionId": v1_id}
    )
    assert res["ok"] is False and res["code"] == "last_version_undeletable"

    res = rt.handle_invoke(
        "documents/version-delete", {"_host": host, "documentId": doc_id, "versionId": "ver-none"}
    )
    assert res["ok"] is False and res["code"] == "version_not_found"
    res = rt.handle_invoke(
        "documents/version-delete", {"_host": host, "documentId": "doc-none", "versionId": v1_id}
    )
    assert res["ok"] is False and res["code"] == "document_not_found"
    res = rt.handle_invoke("documents/version-delete", {"_host": host, "documentId": doc_id, "versionId": ""})
    assert res["ok"] is False and res["code"] == "invalid_request"
