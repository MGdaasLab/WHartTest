"""模块版本化（t-1120）回归：拆分落库双版本标记、升版对账三分支、树查询两种口径。

覆盖：
1. 文档导入 / AI 拆分 / 手动新建的模块都带 doc_version_id + project_version_id 双标记
   （并记录首次出现的修订版 first_doc_version_id，升版刷新 doc_version_id 时保持不变）；
2. 文档升版自动对账三分支：存活同名模块刷新到最后修订版并更新描述；消失模块置 deleted=1
   + deleted_at_doc_version_id=新修订版（**不物理删除**，其下需求保留、module_id 不解除）；
   新增模块带新修订版标记；被打删模块在新修订重新出现时自动复活；
3. 模块树查询两种口径：「全部文档版本」并集（含已删除 + 标记）/ 指定修订版当时可见集合，
   moduleCount 随口径收敛（不含已删除模块）；
4. documents/outline 暴露模块版本标记；对话侧拆解范围（_active_outline_modules）排除已删除模块；
5. 旧库迁移：无版本列的存量 modules 表增量加列并按文档当前（最新）修订版回填。
"""

from __future__ import annotations

import base64
import sqlite3
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "requirements" / "backend"


def _load_plugin_modules():
    import sys

    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import store  # type: ignore[import-not-found]

    return store


def _load_worker_module():
    import importlib.util
    import sys

    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker_modver"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_ai_requirement_tools():
    """从本工作树加载 wharttest_ai.requirement_tools。

    共享 .venv 的可编辑安装把 wharttest_ai 指向主工作区；隔离工作树里跑本文件时，
    把本树 src 目录插到包搜索路径最前并清掉缓存条目，确保测的是本树的改动副本
    （合并回主工作区后 pkg_dir 与可编辑安装指向同一处，此函数为幂等无操作）。
    """
    import importlib
    import sys

    import wharttest_ai

    pkg_dir = str(REPO_ROOT / "packages" / "ai" / "src" / "wharttest_ai")
    if pkg_dir not in getattr(wharttest_ai, "__path__", []):
        wharttest_ai.__path__.insert(0, pkg_dir)
    sys.modules.pop("wharttest_ai.requirement_tools", None)
    return importlib.import_module("wharttest_ai.requirement_tools")


def _host(project_id: str) -> dict[str, str]:
    return {"tenantId": "t-1", "projectId": project_id, "userId": "u-1", "userDisplayName": "Alice"}


def _import_doc(rt: Any, project_id: str, *, name: str, md: str, pv_id: str) -> dict[str, Any]:
    res = rt.handle_invoke(
        "documents/import",
        {
            "_host": _host(project_id),
            "name": name,
            "docType": "PRD",
            "versionLabel": "v1.0",
            "projectVersionId": pv_id,
            "projectVersionName": pv_id,
            "filename": f"{name}.md",
            "fileBase64": base64.b64encode(md.encode("utf-8")).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert res["ok"] is True
    return res


def _mods_by_name(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {m["name"]: m for m in doc["modules"]}


def test_import_and_split_write_module_version_markers(tmp_path: Path) -> None:
    """导入解析与 AI 拆分落库的模块都带 docVersionId / projectVersionId 双版本标记。"""
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)

    imp = _import_doc(rt, "proj-mv", name="导入文档", md="# 模块甲\n内容。\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]
    v1_id = imp["versionId"]
    mod = _mods_by_name(imp["document"])["模块甲"]
    assert mod["docVersionId"] == v1_id
    assert mod["projectVersionId"] == "pv-1"
    assert mod["firstDocVersionId"] == v1_id
    assert mod["deleted"] is False and mod["deletedAtDocVersionId"] == ""

    # AI 拆分新增模块：绑定目标修订版 v1 + 项目版本 pv-1
    applied = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": _host("proj-mv"),
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [{"name": "AI 新模块", "confidence": 90, "requirements": []}],
            "createRequirements": False,
        },
    )
    assert applied["ok"] is True
    doc = rt.handle_invoke("documents/get", {"_host": _host("proj-mv"), "id": doc_id})["document"]
    ai_mod = _mods_by_name(doc)["AI 新模块"]
    assert ai_mod["docVersionId"] == v1_id and ai_mod["projectVersionId"] == "pv-1"
    assert ai_mod["firstDocVersionId"] == v1_id and ai_mod["deleted"] is False

    # 手动新建：绑定文档当前（最新）修订版
    created = rt.handle_invoke(
        "modules/create",
        {"_host": _host("proj-mv"), "documentId": doc_id, "name": "手动模块", "description": ""},
    )
    assert created["ok"] is True
    assert created["module"]["docVersionId"] == v1_id
    assert created["module"]["projectVersionId"] == "pv-1"
    assert created["module"]["deleted"] is False


def test_upload_version_reconciles_modules_three_branches(tmp_path: Path) -> None:
    """升版对账三分支：存活刷新 / 消失打「已删除」/ 新增带新修订版标记；其下需求保留。

    对齐需求点 change_tag 机制：消失模块不物理删除，模块行打 deleted=1 并记录最后所在修订版，
    其下已拆出的需求条目与 module_id 归属一律不动。
    """
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)
    host = _host("proj-mv")

    imp = _import_doc(rt, "proj-mv", name="主产品PRD", md="# 登录鉴权\n# 短信找回\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]
    v1_id = imp["versionId"]

    # v1 里给「短信找回」拆出一条需求，验证模块打删后需求保留
    applied1 = rt.handle_invoke(
        "modules/apply-ai-split",
        {
            "_host": host,
            "documentId": doc_id,
            "versionId": v1_id,
            "modules": [
                {
                    "name": "短信找回",
                    "confidence": 90,
                    "requirements": [
                        {"changeType": "added", "title": "短信验证码找回密码", "priority": "P1"},
                    ],
                },
            ],
            "createRequirements": True,
        },
    )
    assert applied1["ok"] is True
    reqs1 = rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]
    assert len(reqs1) == 1
    kept_req = reqs1[0]

    # 升版 v2：新大纲只有 登录鉴权 + 审计日志（短信找回消失，登录鉴权存活，审计日志新增）
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v2.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n与 MFA。\n# 审计日志\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    v2_id = up["versionId"]
    assert up["deletedModules"] == 1 and up["refreshedModules"] == 1 and up["addedModules"] == 1

    doc = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    mods = _mods_by_name(doc)
    # 存活：刷新到最后修订版 + 描述随新大纲更新
    assert mods["登录鉴权"]["docVersionId"] == v2_id and mods["登录鉴权"]["deleted"] is False
    assert mods["登录鉴权"]["firstDocVersionId"] == v1_id
    assert "MFA" in mods["登录鉴权"]["description"]
    # 消失：不物理删除，打「已删除」并记录最后所在修订版
    lost = mods["短信找回"]
    assert lost["deleted"] is True and lost["deletedAtDocVersionId"] == v2_id
    assert lost["docVersionId"] == v1_id
    # 新增：带新修订版 + 新项目版本标记
    added = mods["审计日志"]
    assert added["docVersionId"] == v2_id and added["projectVersionId"] == "pv-2"
    assert added["firstDocVersionId"] == v2_id and added["deleted"] is False

    # 已删除模块下的需求保留：module_id 不解除、仍可按模块过滤命中
    kept = rt.handle_invoke(
        "requirements/list", {"_host": host, "documentId": doc_id, "moduleId": lost["id"]},
    )["items"]
    assert [x["id"] for x in kept] == [kept_req["id"]]
    assert kept[0]["moduleId"] == lost["id"]

    # 复活分支：v3 大纲里「短信找回」重新出现 → 自动解除「已删除」并刷新到最后修订版
    up3 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v3.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n# 短信找回\n# 审计日志\n".encode()).decode("ascii"),
            "versionLabel": "v3.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up3["ok"] is True
    assert up3["revivedModules"] == 1 and up3["deletedModules"] == 0
    v3_id = up3["versionId"]
    doc3 = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    revived = _mods_by_name(doc3)["短信找回"]
    assert revived["deleted"] is False and revived["deletedAtDocVersionId"] == ""
    assert revived["docVersionId"] == v3_id and revived["firstDocVersionId"] == v1_id


def test_upload_version_partial_selection_marks_unchecked_deleted(tmp_path: Path) -> None:
    """J1dwnddMUNbk4UhX 回归（用户裁决 2026-12-19）：升版只勾选部分模块时，未勾选的存量模块
    一律打「已删除」标记（视作本修订已移除），但不删除旧版文档的模块。

    勾选集（selectedModules）与新大纲全量同口径：勾选的照常刷新 / 复活，未勾选的存量模块
    软删（deleted=1 + deleted_at_doc_version_id=新修订版，模块行不动、描述 / 修订版归属保留），
    按修订版口径选旧修订版查看时仍然可见。
    """
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)
    host = _host("proj-mv")

    imp = _import_doc(rt, "proj-mv", name="勾选升版PRD", md="# 登录鉴权\n# 短信找回\n# 报表中心\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]
    v1_id = imp["versionId"]

    # 升版 v2：新大纲含 登录鉴权（改描述）+ 审计日志（新增），用户勾选这两个模块；
    # 短信找回 / 报表中心未勾选——按裁决视作「v2 已移除」，软删打标。
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v2.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n与 MFA。\n# 审计日志\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 0}, {"moduleIndex": 1}],
        },
    )
    assert up["ok"] is True
    v2_id = up["versionId"]
    assert up["deletedModules"] == 2, "勾选集下未勾选的存量模块也要打「已删除」（短信找回 / 报表中心）"
    assert up["refreshedModules"] == 1 and up["addedModules"] == 1

    doc = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    mods = _mods_by_name(doc)
    # 勾选的模块照常刷新到最后修订版并更新描述
    assert mods["登录鉴权"]["docVersionId"] == v2_id and mods["登录鉴权"]["deleted"] is False
    assert "MFA" in mods["登录鉴权"]["description"]
    # 未勾选的存量模块软删：打删标 + 记录最后所在修订版；模块行 / 修订版归属不动
    for name in ("短信找回", "报表中心"):
        lost = mods[name]
        assert lost["deleted"] is True, f"未勾选模块 {name} 应被打「已删除」"
        assert lost["deletedAtDocVersionId"] == v2_id
        assert lost["docVersionId"] == v1_id and lost["firstDocVersionId"] == v1_id
    # 新增模块照常带新修订版标记
    assert mods["审计日志"]["docVersionId"] == v2_id and mods["审计日志"]["deleted"] is False

    # 修订版口径可见性：旧版文档的模块不被删除——选 v1 查看时未勾选模块仍在
    v1_doc = rt.handle_invoke("documents/list", {"_host": host, "docVersionId": v1_id})["items"][0]
    assert set(_mods_by_name(v1_doc)) == {"登录鉴权", "短信找回", "报表中心"}
    assert v1_doc["moduleCount"] == 3
    # 选 v2 查看时只剩勾选集合（登录鉴权 + 审计日志）
    v2_doc = rt.handle_invoke("documents/list", {"_host": host, "docVersionId": v2_id})["items"][0]
    assert set(_mods_by_name(v2_doc)) == {"登录鉴权", "审计日志"}
    assert v2_doc["moduleCount"] == 2
    # 并集视图：全量模块带删除标记，moduleCount 不含已删除
    union_doc = rt.handle_invoke("documents/list", {"_host": host})["items"][0]
    assert set(_mods_by_name(union_doc)) == {"登录鉴权", "短信找回", "报表中心", "审计日志"}
    assert union_doc["moduleCount"] == 2

    # 对照组：不传勾选集时，消失模块照旧打删（t-1120 全量对账口径不回退）
    up2 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "prd-v3.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n".encode()).decode("ascii"),
            "versionLabel": "v3.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up2["ok"] is True
    v3_id = up2["versionId"]
    # v3 全量对账只有 审计日志 尚未打删（短信找回 / 报表中心已在 v2 打删，不重复计数）
    assert up2["deletedModules"] == 1
    doc2 = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    mods2 = _mods_by_name(doc2)
    assert mods2["审计日志"]["deleted"] is True
    assert mods2["审计日志"]["deletedAtDocVersionId"] == v3_id
    # 已删模块保留最早删除修订版标记（v2），不随后续对账漂移
    for name in ("短信找回", "报表中心"):
        assert mods2[name]["deleted"] is True
        assert mods2[name]["deletedAtDocVersionId"] == v2_id


def test_module_tree_union_and_revision_scopes(tmp_path: Path) -> None:
    """documents/list 两种口径：并集（含已删除 + 标记）/ 指定修订版当时可见集合。

    moduleCount 随口径收敛：不含已删除模块；指定修订版视图显示「首次出现不晚于所选，
    且未删除、或删除发生在更晚修订版」的集合。
    """
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)
    host = _host("proj-mv")

    imp = _import_doc(rt, "proj-mv", name="树口径PRD", md="# 甲\n# 乙\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]
    v1_id = imp["versionId"]

    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "v2.md",
            "fileBase64": base64.b64encode("# 甲\n# 丙\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "pv-1",
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    v2_id = up["versionId"]

    # 「全部文档版本」并集：甲 + 乙(已删除) + 丙，moduleCount 不含已删除
    union_doc = rt.handle_invoke("documents/list", {"_host": host})["items"][0]
    union_mods = _mods_by_name(union_doc)
    assert set(union_mods) == {"甲", "乙", "丙"}
    assert union_mods["乙"]["deleted"] is True and union_mods["乙"]["deletedAtDocVersionId"] == v2_id
    assert union_doc["moduleCount"] == 2

    # 指定 v1：当时可见 = 甲 + 乙（乙在 v1 时点尚未删除；甲首次出现在 v1）
    v1_doc = rt.handle_invoke("documents/list", {"_host": host, "docVersionId": v1_id})["items"][0]
    assert set(_mods_by_name(v1_doc)) == {"甲", "乙"}
    assert v1_doc["moduleCount"] == 2

    # 指定 v2：当时可见 = 甲 + 丙（乙在 v2 被打删；丙首次出现在 v2）
    v2_doc = rt.handle_invoke("documents/list", {"_host": host, "docVersionId": v2_id})["items"][0]
    assert set(_mods_by_name(v2_doc)) == {"甲", "丙"}
    assert v2_doc["moduleCount"] == 2


def test_outline_exposes_module_version_markers(tmp_path: Path) -> None:
    """documents/outline 暴露模块版本标记；对话侧拆解范围排除已删除模块。"""
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    ai_tools = _load_ai_requirement_tools()

    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)
    host = _host("proj-mv")

    imp = _import_doc(rt, "proj-mv", name="大纲PRD", md="# 甲\n# 乙\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]
    v1_id = imp["versionId"]
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "v2.md",
            "fileBase64": base64.b64encode("# 甲\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "pv-1",
        },
    )
    assert up["ok"] is True
    v2_id = up["versionId"]

    outline = rt.handle_invoke(
        "documents/outline", {"_host": host, "documentId": doc_id, "versionId": v1_id},
    )
    assert outline["ok"] is True
    by_name = {m["name"]: m for m in outline["modules"]}
    # 存活模块的 docVersionId 已随升版刷新到最后修订版（v2），首次出现修订版保持 v1
    assert by_name["甲"]["docVersionId"] == v2_id and by_name["甲"]["projectVersionId"] == "pv-1"
    assert by_name["甲"]["firstDocVersionId"] == v1_id
    assert by_name["乙"]["deleted"] is True and by_name["乙"]["deletedAtDocVersionId"] == v2_id

    # 对话侧拆解范围：只保留活跃模块（已删除的乙不进候选）
    assert [m["id"] for m in ai_tools._active_outline_modules(outline)] == [by_name["甲"]["id"]]
    assert ai_tools._active_outline_modules(None) == []
    assert ai_tools._active_outline_modules({"modules": [{"name": "无 id"}]}) == []


def test_legacy_modules_backfill_migration(tmp_path: Path) -> None:
    """旧库增量迁移：无版本列的 modules 表加列并按文档当前修订版回填。

    doc_version_id / project_version_id 回填文档最新修订版；first_doc_version_id 回填
    最早修订版（旧模块视为从文档第一个修订版起可见）。
    """
    data_dir = tmp_path / "legacy-db"
    data_dir.mkdir()
    db_path = data_dir / "requirements.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE documents (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            project_version_id TEXT NOT NULL DEFAULT '',
            project_version_name TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL,
            doc_type TEXT NOT NULL DEFAULT 'PRD',
            current_version TEXT NOT NULL DEFAULT 'V1',
            review_status TEXT NOT NULL DEFAULT 'unreviewed',
            uploader TEXT NOT NULL DEFAULT '',
            file_size INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE document_versions (
            id TEXT PRIMARY KEY,
            document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            version_label TEXT NOT NULL,
            project_version_id TEXT NOT NULL DEFAULT '',
            project_version_name TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL,
            file_ext TEXT NOT NULL,
            file_size INTEGER NOT NULL DEFAULT 0,
            blob_sha256 TEXT NOT NULL DEFAULT '',
            extracted_text TEXT NOT NULL DEFAULT '',
            outline_json TEXT NOT NULL DEFAULT '{}',
            change_note TEXT NOT NULL DEFAULT '',
            change_ratio REAL NOT NULL DEFAULT 0,
            change_kind TEXT NOT NULL DEFAULT 'initial',
            ai_change_summary TEXT NOT NULL DEFAULT '',
            uploader TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE modules (
            id TEXT PRIMARY KEY,
            tenant_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL DEFAULT 'parsed',
            confidence INTEGER NOT NULL DEFAULT 100,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO documents (id, tenant_id, project_id, name, created_at, updated_at)
        VALUES ('doc-1', 't-1', 'p-1', '旧文档', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        INSERT INTO document_versions (id, document_id, version_label, filename, file_ext, created_at)
        VALUES ('dver-old', 'doc-1', 'v1.0', 'a.md', 'md', '2026-01-01T00:00:00Z');
        INSERT INTO document_versions (id, document_id, version_label, project_version_id, project_version_name, filename, file_ext, created_at)
        VALUES ('dver-new', 'doc-1', 'v2.0', 'pv-9', 'v9', 'b.md', 'md', '2026-02-01T00:00:00Z');
        INSERT INTO modules (id, tenant_id, project_id, document_id, name, created_at, updated_at)
        VALUES ('mod-1', 't-1', 'p-1', 'doc-1', '存量模块', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
        """
    )
    conn.commit()
    conn.close()

    store_mod = _load_plugin_modules()
    store = store_mod.RequirementsStore(data_dir)
    # 库文件改名迁移（requirements.db → requirements.sqlite3）先于加列回填执行：
    # 旧名文件被一次性原子改名，不再存在；回填发生在改名后的新库上。
    assert not db_path.exists()
    migrated_path = data_dir / "requirements.sqlite3"
    with sqlite3.connect(str(migrated_path)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(modules)")}
    assert {"doc_version_id", "project_version_id", "first_doc_version_id", "deleted", "deleted_at_doc_version_id"} <= cols
    doc = store.get_document("t-1", "p-1", "doc-1")
    mod = doc["modules"][0]
    # 回填口径：最新修订版 + 其项目版本；首次出现 = 最早修订版；未被删除
    assert mod["docVersionId"] == "dver-new"
    assert mod["projectVersionId"] == "pv-9"
    assert mod["firstDocVersionId"] == "dver-old"
    assert mod["deleted"] is False and mod["deletedAtDocVersionId"] == ""
    store_close = getattr(store, "close", None)
    if callable(store_close):
        store_close()


def test_deleted_module_name_recreate_revives(tmp_path: Path) -> None:
    """被升版对账打「已删除」的模块，手动同名重建即复活并重新绑定当前修订版。"""
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)
    host = _host("proj-mv")

    imp = _import_doc(rt, "proj-mv", name="复活PRD", md="# 甲\n# 乙\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]
    lost_id = _mods_by_name(imp["document"])["乙"]["id"]
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "v2.md",
            "fileBase64": base64.b64encode("# 甲\n".encode()).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
        },
    )
    assert up["ok"] is True and up["deletedModules"] == 1
    v2_id = up["versionId"]

    created = rt.handle_invoke(
        "modules/create", {"_host": host, "documentId": doc_id, "name": "乙", "description": "重建"},
    )
    assert created["ok"] is True
    assert created["module"]["id"] == lost_id and created["module"]["existed"] is True
    assert created["module"]["deleted"] is False
    assert created["module"]["docVersionId"] == v2_id
    assert created["module"]["projectVersionId"] == "pv-2"



def test_upload_version_orders_modules_by_new_outline(tmp_path: Path) -> None:
    """WHTEST-1634：升版对账后模块按 v2 大纲顺序排列，新增模块不再 max+1 排到最后。

    v1 = [登录鉴权, 短信找回]；v2 大纲 = [登录鉴权, 审计日志(新增), 短信找回]。
    对账后树顺序必须是 登录鉴权 → 审计日志 → 短信找回（新增模块落在大纲位置，
    存活模块按大纲重排，已移除模块沉到大纲集合之后仍可见）。
    """
    store_mod = _load_plugin_modules()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / "db")
    rt = worker_mod.RequirementsRuntime(store)
    host = _host("proj-mv-order")

    imp = _import_doc(rt, "proj-mv-order", name="顺序PRD", md="# 登录鉴权\n# 短信找回\n", pv_id="pv-1")
    doc_id = imp["document"]["id"]

    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "v2.md",
            "fileBase64": base64.b64encode(
                "# 登录鉴权\n支持 MFA。\n# 审计日志\n记录登录事件。\n# 短信找回\n".encode()
            ).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True
    assert up["addedModules"] == 1 and up["deletedModules"] == 0

    doc = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    order = [m["name"] for m in doc["modules"]]
    # documents/get 的模块列表按 sort_order ASC 返回：新增的「审计日志」必须落在
    # 登录鉴权与短信找回之间（修复前是 max+1 排到最后）。
    assert order == ["登录鉴权", "审计日志", "短信找回"]
    added = _mods_by_name(doc)["审计日志"]
    assert added["deleted"] is False and added["firstDocVersionId"] == up["versionId"]

    # 再升一版把「审计日志」从大纲移除：软删模块沉底，剩余模块仍按大纲顺序。
    up3 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "v3.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n# 短信找回\n".encode()).decode("ascii"),
            "versionLabel": "v3.0",
            "projectVersionId": "pv-2",
            "projectVersionName": "pv-2",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up3["ok"] is True and up3["deletedModules"] == 1
    doc3 = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]
    order3 = [m["name"] for m in doc3["modules"]]
    assert order3 == ["登录鉴权", "短信找回", "审计日志"]
    assert _mods_by_name(doc3)["审计日志"]["deleted"] is True
