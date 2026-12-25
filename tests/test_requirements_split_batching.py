"""需求管理 · AI 拆分需求：直接落库（页面与平台工具同管线）回归。

用户拍板：页面拆解入口改成工具同款直接落库，不保留人工复核。逐模块批 prepare → 模型
（recordToChat=false，每批 JSON 不再刷进系统对话）→ parse → 逐批 modules/apply-ai-split
入库（t-1180：拆完一个模块落一个模块；某批失败不作废已入库批次，如实报告并支持限定
模块范围续跑补齐）。

拆解草稿服务端链路整链下线（ai/split-job-*：worker 动作、store 读写方法、租约/心跳常量、
yaml 声明都已移除；历史数据表 ai_split_jobs 保留，不迁移不 drop）。这里覆盖：
1. ai/prepare-split「全部模块」应答仍带与 targetModules 对齐的 targetModuleIds（分批依据）；
2. worker / store / yaml 不再携带 split-job 链路，历史表保留，page-runs（评审 / 对照）不受影响；
3. ui（React 版页面）不再调用拆解任务动作、不再有草稿复核接线，模型调用统一 recordToChat=false；
4. 拆解直写文案 zh / en 成对。
行为级用例（转交指令组装 / 防重入 / 占位抢占）在 apps/web/tests/requirementsSplitHandoff.test.ts。
"""

from __future__ import annotations

import base64
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"
FRONT_DIR = REQ_PLUGIN_DIR / "frontend"
UI_DIR = FRONT_DIR / "src"


# 插件局部模块与其依赖顺序（store 依赖 ai_prompts、commit_impact 依赖 store）。
_REQ_LOCAL_MODULES = ("ai_prompts", "diff_engine", "parser", "store", "commit_impact", "exporter")
_REQ_LOADER_CACHE = "_wharttest_requirements_batching_loaded"
_REQ_WORKER_MOD_NAME = "_wharttest_requirements_worker_batching"


def _load_req_runtime() -> dict[str, Any]:
    """整组加载插件局部模块与 worker（WHTEST-1377/1373/1383 隔离窗口）。

    裸名（store / ai_prompts / …）只在加载窗口内临时借用，供模块间 import 解析；窗口关闭即
    还原 sys.path 与 sys.modules（先前驻留的同名模块原样归还），不再跨测试文件驻留，避免与
    其它插件 / 其它测试文件的同名局部模块串味。结果按唯一缓存名整组复用，进程内只加载一次。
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
        # worker 在同一窗口内 exec：其模块级裸名 import（store / ai_prompts / …）由窗口内
        # 别名满足，exec 完成后引用已绑定，窗口关闭不影响已加载的模块对象。
        worker_spec = importlib.util.spec_from_file_location(_REQ_WORKER_MOD_NAME, REQ_BACKEND_DIR / "worker.py")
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


def _load_req_modules() -> tuple[Any, Any, Any, Any]:
    runtime = _load_req_runtime()
    return runtime["parser"], runtime["diff_engine"], runtime["ai_prompts"], runtime["store"]


def _load_req_worker() -> Any:
    return _load_req_runtime()["worker"]


def _runtime(tmp_path: Path, name: str) -> tuple[Any, Any]:
    _parser, _diff, _ai, store_mod = _load_req_modules()
    worker_mod = _load_req_worker()
    store = store_mod.RequirementsStore(tmp_path / name)
    return worker_mod.RequirementsRuntime(store), store


def _host(user: str = "u-1", project: str = "p-batch") -> dict[str, str]:
    return {"tenantId": "t-1", "projectId": project, "userId": user, "userDisplayName": "QA"}


def _import_two_module_doc(rt: Any, host: dict[str, str]) -> str:
    md = (
        "# 修订记录\n"
        "2026-01-01 初稿\n\n"
        "# 用户注册\n"
        "支持手机号和短信验证码注册。\n\n"
        "# 用户登录\n"
        "支持账号密码与 SSO 单点登录。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec.md",
            "fileBase64": base64.b64encode(md).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
        },
    )
    assert imp["ok"] is True and imp["createdModules"] == 2
    return str(imp["document"]["id"])


def test_prepare_split_all_modules_returns_module_ids_aligned_with_names(tmp_path: Path) -> None:
    """页面按模块分批取提示词：模块 id 与 targetModules 逐项对齐（文档模块顺序），单模块时就是那一项。"""
    rt, _store = _runtime(tmp_path, "prepare-ids")
    host = _host()
    doc_id = _import_two_module_doc(rt, host)
    mods = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})["document"]["modules"]

    prep_all = rt.handle_invoke("ai/prepare-split", {"_host": host, "documentId": doc_id, "language": "zh"})
    assert prep_all["ok"] is True
    assert prep_all["targetModules"] == ["用户注册", "用户登录"]
    assert prep_all["targetModuleIds"] == [m["id"] for m in mods]
    assert len(prep_all["targetModuleIds"]) == len(prep_all["targetModules"])

    login_id = mods[1]["id"]
    prep_one = rt.handle_invoke(
        "ai/prepare-split", {"_host": host, "documentId": doc_id, "moduleId": login_id, "language": "zh"}
    )
    assert prep_one["targetModules"] == ["用户登录"]
    assert prep_one["targetModuleIds"] == [login_id], "单模块应答里 id 与名称一一对应"
    assert "SSO 单点登录" in prep_one["prompt"]
    assert "短信验证码注册" not in prep_one["prompt"], "一批只带这一个模块的章节正文"


# ---------- 拆解草稿链路下线：worker / store / yaml / ui 同步守卫 ----------


def test_split_job_pipeline_removed_everywhere_but_history_table_kept() -> None:
    """ai/split-job-* 整链下线：worker 动作、store 读写、yaml 声明移除；历史表与 page-runs 保留。"""
    worker = (REQ_BACKEND_DIR / "worker.py").read_text(encoding="utf-8")
    store = (REQ_BACKEND_DIR / "store.py").read_text(encoding="utf-8")
    yaml_text = (REQ_PLUGIN_DIR / "wharttest.plugin.yaml").read_text(encoding="utf-8")

    assert "ai/split-job" not in worker, "worker 不再提供拆解任务三个动作"
    assert "split-jobs" not in yaml_text, "yaml 拆解任务权限声明已移除"
    for method in ("save_split_job", "list_split_jobs", "delete_split_job", "_split_job_view"):
        assert f"def {method}" not in store, f"store 不再有 {method}"
    for const in ("SPLIT_JOB_LEASE_SECONDS", "SPLIT_JOB_MAX_PER_OWNER", "SPLIT_JOB_STATUSES"):
        assert const not in store, f"store 租约 / 心跳常量 {const} 已移除"
    # 历史数据表保留（不迁移不 drop）
    assert "CREATE TABLE IF NOT EXISTS ai_split_jobs" in store
    # 评审 / 对照运行链路不受影响
    assert "ai/page-runs" in worker
    assert "def save_page_run" in store
    # 拆解入库入口保留
    assert "modules/apply-ai-split" in worker
    assert "ai/prepare-split" in worker


def _read_ui(name: str) -> str:
    """React 版 UI 源码（legacy app.js / markup.html 已迁 React 组件；bridge 与 i18n 位置不变）。"""
    if name == "bridge.js":
        return (FRONT_DIR / "public" / "bridge.js").read_text(encoding="utf-8")
    if name == "i18n.js":
        return (UI_DIR / "i18n" / "copies.js").read_text(encoding="utf-8")
    if name == "split_dialog.tsx":
        return (UI_DIR / "pages" / "requirements" / "components" / "SplitHandoffDialog.tsx").read_text(
            encoding="utf-8"
        )
    if name == "api.ts":
        return (UI_DIR / "api.ts").read_text(encoding="utf-8")
    if name == "all":
        return "\n".join(
            p.read_text(encoding="utf-8")
            for p in sorted(UI_DIR.rglob("*"))
            if p.is_file() and p.suffix in {".ts", ".tsx", ".js"}
        )
    raise KeyError(name)


def test_ui_no_split_job_calls_and_no_draft_review_wiring() -> None:
    """React 页面不再调用拆解任务动作、不再有草稿复核接线；转交弹窗（三个范围下拉 + 转交按钮）保留。"""
    all_ui = _read_ui("all")
    dialog = _read_ui("split_dialog.tsx")
    i18n = _read_ui("i18n.js")

    for gone in ("ai/split-job-save", "ai/split-job-delete", "ai/split-jobs", "splitDrafts.js", "btnConfirmAiSplit"):
        assert gone not in all_ui, f"React UI 源码仍引用 {gone}"
    for gone in ("data-split-goto-draft", "data-split-resume-job", "data-split-abandon-job", "data-split-discard-draft"):
        assert gone not in all_ui, f"草稿复核接线 {gone} 已移除"
    # 拆解入库由对话里的需求生成工具收口（直写入口在工具 / worker 侧，页面只转交）
    assert "wharttest__requirement_generate" in i18n
    # 转交弹窗保留：文档 / 修订版本 / 模块三个范围下拉 + 「转交对话执行」按钮（含「全部模块」档位）
    assert "aria-label={copy.colDoc}" in dialog
    assert "aria-label={copy.docVerCol}" in dialog
    assert "aria-label={copy.colModules}" in dialog
    assert "{copy.splitHandoffBtn}" in dialog
    assert "copy.splitAllModules" in dialog


def test_ui_bridge_no_fixed_five_minute_timeout() -> None:
    bridge = _read_ui("bridge.js")
    assert "300000" not in bridge, "写死的 5 分钟上限已去掉"
    assert "const AI_COMPLETE_MAX_WAIT_MS = 30 * 60 * 1000;" in bridge


def test_split_dialog_hands_off_to_chat_instead_of_running_locally() -> None:
    """页面本地跑批整链下线：不再自己调模型 / 发起拆解调用，只经 host.openChat 转交对话。"""
    all_ui = _read_ui("all")
    bridge = _read_ui("bridge.js")
    api_ts = _read_ui("api.ts")
    dialog = _read_ui("split_dialog.tsx")
    # WHTEST-1524 全量转交：页面不再有任何本地模型调用（recordToChat=false 的末位去重也已随评审转交下线）。
    assert all_ui.count("recordToChat: false") == 0, "页面不再有本地模型调用，全部经 host.openChat 转交对话执行"
    assert "ai/prepare-split" not in all_ui, "页面不再调用 ai/prepare-split（工具仍用，页面不用）"
    assert "modules/apply-ai-split" not in all_ui, "页面不再调用 apply（由对话里的工具收口）"
    assert "rpc('host.openChat', payload" in bridge, "桥封装 host.openChat（透传标题 / 工具白名单）"
    # 页面壳经 src/api.ts 的 openChat(prompt, true, { title, tools }) 一键转交（桥层再转 host.openChat）
    assert "await openChat(prompt, true, {" in dialog, "弹窗一键转交（系统会话标题 + 工具白名单）"
    assert "getBridge().openChat(payload)" in api_ts
    assert "'wharttest__requirement_generate'" in dialog, "转交白名单包含需求生成工具"
    # 转交白名单同时放开需求插件只读工具：模型可回查原文 / 章节后再拆解。
    for read_tool in (
        "wharttest__plugin_com_wharttest_requirements__search_document_content",
        "wharttest__plugin_com_wharttest_requirements__read_document_section",
    ):
        assert read_tool in dialog, f"转交白名单缺少只读工具 {read_tool}"
    assert "{copy.splitHandoffBtn}" in dialog, "按钮文案为「转交对话执行」"


def test_split_handoff_copy_is_bilingual() -> None:
    """直写新文案与保留文案中英各一份、两份不同（键取「key:」到下一键 / 注释 / 块尾的整段定义）。"""
    i18n = _read_ui("i18n.js")
    for key in (
        "splitHandoffBtn",
        "splitHandoffTitle",
        "splitHandoffHint",
        "splitHandoffToast",
        "splitHandoffScopeAll",
        "splitHandoffPrompt",
   ):
        values = [
            re.sub(r"\s+", " ", match.group(1)).strip().rstrip(",").strip()
            for match in re.finditer(rf"{key}:(.*?)(?=\n\s*(?:[A-Za-z_\u4e00-\u9fff]+:|//|\}}))", i18n, re.DOTALL)
        ]
        assert len(values) == 2, f"{key} 中英两份文案必须都在且各一份"
        assert values[0] != values[1], key
    for gone in (
        "splitDraftPersistFailed",
        "splitResumeJobBtn",
        "splitLiveBtn",
        "splitRerunConfirmTitle",
        "splitDraftBanner",
        "lblSelectedSplit",
        "splitDraftFailedTag",
        "splitInterruptedHint",
        "runAiSplit",
        "rerunAiSplit",
        "splitRunningBtn",
        "splitRunningHeader",
        "splitRunningTitle",
        "splitBatchStep",
        "splitBatchFailed",
        "splitBatchTruncated",
        "splitBatchNoCandidates",
        "splitRemovedSkipped",
        "splitRetryApply",
        "splitApplyingTitle",
        "splitNoCandidates",
        "splitBatchProgress",
        "splitBatchCurrent",
        "splitBatchScopeChanged",
        "splitModeIncremental",
        "splitModeFull",
        "ariaSplitMode",
        "noSplitYet",
        "modulesCreatedOk",
        "chatTitleSplit",
        "chatUserMsgSplit",
        "chatTitleSplitImpact",
        "chatUserMsgSplitImpact",
        "chatUserMsgSplitImpactModule",
    ):
        assert len(re.findall(rf"^\s+{gone}:", i18n, re.MULTILINE)) == 0, f"{gone} 应已删除"


# ---------- 整份文档拆分清旧修订版变更标记（t-1345 / 用户裁决 2026-12-19） ----------


def _apply_split(
    rt: Any,
    host: dict[str, str],
    doc_id: str,
    version_id: str,
    modules: list[dict[str, Any]],
    *,
    document_scope: bool | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "_host": host,
        "documentId": doc_id,
        "versionId": version_id,
        "modules": modules,
        "createRequirements": True,
    }
    if document_scope is not None:
        payload["documentScope"] = document_scope
    return rt.handle_invoke("modules/apply-ai-split", payload)


def _tag_of(rt: Any, host: dict[str, str], req_id: str) -> str:
    return str(rt.handle_invoke("requirements/get", {"_host": host, "id": req_id})["requirement"]["changeTag"])


def _stale_tag_doc(rt: Any, host: dict[str, str]) -> dict[str, Any]:
    """搭出「V3 已移除模块名下 V2 需求带旧『修改』标」的场景（登录鉴权 / 重置密码）。

    V1 基线两模块各拆一条（new）；V2 只原地改重置密码那条（modified，docVersion=V2）；
    V3 大纲只剩登录鉴权——重置密码模块软删，其需求行原样保留（archived=0、modified、V2）。
    """
    md = "# 登录鉴权\n支持账号密码登录。\n\n# 重置密码\n支持短信验证码重置密码。\n"
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec.md",
            "fileBase64": base64.b64encode(md.encode()).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
            "selectedModules": [{"moduleIndex": 1}, {"moduleIndex": 2}],
            "versionLabel": "v1.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
        },
    )
    assert imp["ok"] is True
    doc_id = str(imp["document"]["id"])
    v1_id = str(imp["versionId"])

    applied1 = _apply_split(
        rt,
        host,
        doc_id,
        v1_id,
        [
            {
                "name": "登录鉴权",
                "confidence": 95,
                "requirements": [
                    {"changeType": "added", "title": "账号密码登录", "description": "账号密码登录", "priority": "P1", "acceptanceCriteria": []},
                ],
            },
            {
                "name": "重置密码",
                "confidence": 95,
                "requirements": [
                    {"changeType": "added", "title": "短信重置密码", "description": "验证码重置密码", "priority": "P1", "acceptanceCriteria": []},
                ],
            },
        ],
    )
    assert applied1["ok"] is True
    by_title = {x["title"]: x for x in rt.handle_invoke("requirements/list", {"_host": host, "documentId": doc_id})["items"]}
    login_id = str(by_title["账号密码登录"]["id"])
    reset_id = str(by_title["短信重置密码"]["id"])
    assert by_title["账号密码登录"]["changeTag"] == "new"
    assert by_title["短信重置密码"]["changeTag"] == "new"

    up2 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "spec-v2.md",
            "fileBase64": base64.b64encode(
                "# 登录鉴权\n支持账号密码登录。\n\n# 重置密码\n支持短信与邮箱重置。\n".encode()
            ).decode("ascii"),
            "versionLabel": "v2.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up2["ok"] is True
    v2_id = str(up2["versionId"])
    applied2 = _apply_split(
        rt,
        host,
        doc_id,
        v2_id,
        [
            {
                "name": "重置密码",
                "confidence": 95,
                "requirements": [
                    {
                        "changeType": "modified",
                        "impactedReqId": reset_id,
                        "title": "短信重置密码（支持邮箱）",
                        "description": "短信或邮箱重置",
                        "priority": "P1",
                        "acceptanceCriteria": [],
                    },
                ],
            },
        ],
    )
    assert applied2["ok"] is True
    assert _tag_of(rt, host, reset_id) == "modified"
    assert _tag_of(rt, host, login_id) == "new"

    up3 = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "spec-v3.md",
            "fileBase64": base64.b64encode("# 登录鉴权\n支持账号密码登录与 MFA。\n".encode()).decode("ascii"),
            "versionLabel": "v3.0",
            "projectVersionId": "pv-1",
            "projectVersionName": "v1.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert up3["ok"] is True
    assert int(up3.get("deletedModules") or 0) == 1, "重置密码模块在 V3 已被移除（软删）"
    v3_id = str(up3["versionId"])
    reset_row = rt.handle_invoke("requirements/get", {"_host": host, "id": reset_id})["requirement"]
    assert reset_row["archived"] is False and reset_row["changeTag"] == "modified"
    assert reset_row["docVersionId"] == v2_id, "旧标挂在 V2 名下，V3 拆分批次写不到它"
    return {"docId": doc_id, "v1": v1_id, "v2": v2_id, "v3": v3_id, "loginId": login_id, "resetId": reset_id}


def test_whole_document_split_clears_stale_tags_of_removed_modules(tmp_path: Path) -> None:
    """t-1345 回归：整份文档范围拆分清掉全文档旧修订版变更标记。

    线上现象：文档拆 V3 只写 V3 可见模块，「重置密码」在 V3 已软删、不进任何批次，
    其名下 V2 需求的「修改」徽标残留不清。整份模式（对话侧 moduleIds 为空自动切批，
    apply 随批带 documentScope=True）把清除范围放开到全文档；写入模块的新标不受影响，
    同一目标修订版的重复 apply（多批切批）也不互清新标。
    """
    rt, _store = _runtime(tmp_path, "whole-scope-clear")
    host = _host(project="p-whole-clear")
    ctx = _stale_tag_doc(rt, host)

    # 整份模式拆 V3：批次只写 V3 可见的「登录鉴权」模块（重置密码不进任何批次）
    applied = _apply_split(
        rt,
        host,
        ctx["docId"],
        ctx["v3"],
        [
            {
                "name": "登录鉴权",
                "confidence": 95,
                "requirements": [
                    {
                        "changeType": "modified",
                        "impactedReqId": ctx["loginId"],
                        "title": "账号密码登录（MFA）",
                        "description": "支持 MFA",
                        "priority": "P1",
                        "acceptanceCriteria": [],
                    },
                ],
            },
        ],
        document_scope=True,
    )
    assert applied["ok"] is True
    assert _tag_of(rt, host, ctx["resetId"]) == "", "已移除模块（重置密码）名下 V2 需求的旧「修改」标必须清掉"
    reset_row = rt.handle_invoke("requirements/get", {"_host": host, "id": ctx["resetId"]})["requirement"]
    assert reset_row["archived"] is False, "清标只清徽标，不得误归档需求行"
    assert _tag_of(rt, host, ctx["loginId"]) == "modified", "写入模块新打的标不受影响"

    # 同一目标修订版的第二批 apply（模拟切批）：第一批新标不得被互清
    applied_b = _apply_split(
        rt,
        host,
        ctx["docId"],
        ctx["v3"],
        [
            {
                "name": "审计日志",
                "confidence": 90,
                "requirements": [
                    {"changeType": "added", "title": "操作审计记录", "description": "记录关键操作", "priority": "P2", "acceptanceCriteria": []},
                ],
            },
        ],
        document_scope=True,
    )
    assert applied_b["ok"] is True
    assert _tag_of(rt, host, ctx["loginId"]) == "modified", "多批切批不得清掉本运行已打的新标"
    assert _tag_of(rt, host, ctx["resetId"]) == ""


def test_module_scoped_split_keeps_stale_tags_outside_written_modules(tmp_path: Path) -> None:
    """J1dwnddMTtG7gWiH 增量保护不回退：指定模块（不带 documentScope）只清本批写入模块。

    未写入模块（含 V3 已移除的重置密码）名下需求的旧修订版徽标保持不动。
    """
    rt, _store = _runtime(tmp_path, "module-scope-keep")
    host = _host(project="p-module-scope")
    ctx = _stale_tag_doc(rt, host)

    applied = _apply_split(
        rt,
        host,
        ctx["docId"],
        ctx["v3"],
        [
            {
                "name": "登录鉴权",
                "confidence": 95,
                "requirements": [
                    {
                        "changeType": "modified",
                        "impactedReqId": ctx["loginId"],
                        "title": "账号密码登录（MFA）",
                        "description": "支持 MFA",
                        "priority": "P1",
                        "acceptanceCriteria": [],
                    },
                ],
            },
        ],
    )
    assert applied["ok"] is True
    assert _tag_of(rt, host, ctx["resetId"]) == "modified", "指定模块模式不得误清未写入模块的旧标"
    assert _tag_of(rt, host, ctx["loginId"]) == "modified", "本批写入模块照常清除旧标并重打"


def test_prepare_split_scope_excludes_deleted_modules(tmp_path: Path) -> None:
    """WHTEST-1634：升版对账打「已删除」的模块不进整份拆分范围（targetModules / 分批计划）。

    已移除模块在当前修订版没有章节正文，进了范围 / 分批计划只会拆出空候选并占用批次；
    与对话侧 _active_outline_modules（活跃模块口径）保持一致。模块批次（moduleId）不受影响。
    """
    rt, _store = _runtime(tmp_path, "db-split-scope")
    host = _host(project="p-scope")
    md_v1 = (
        "# 用户注册\n"
        "支持手机号注册。\n\n"
        "# 用户登录\n"
        "支持账号密码登录。\n"
    ).encode()
    imp = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "filename": "spec.md",
            "fileBase64": base64.b64encode(md_v1).decode("ascii"),
            "autoSplitModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert imp["ok"] is True
    doc_id = str(imp["document"]["id"])

    md_v2 = (
        "# 用户注册\n"
        "支持手机号注册。\n\n"
        "# 操作审计\n"
        "记录所有登录事件。\n"
    ).encode()
    up = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "spec-v2.md",
            "fileBase64": base64.b64encode(md_v2).decode("ascii"),
            "versionLabel": "v2.0",
            "autoSplitNewModules": True,
            "autoSplitRequirements": False,
        },
    )
    assert up["ok"] is True and up["deletedModules"] == 1 and up["addedModules"] == 1

    prep = rt.handle_invoke(
        "ai/prepare-split", {"_host": host, "documentId": doc_id, "language": "zh"}
    )
    assert prep["ok"] is True
    # 「用户登录」已软删：不进整份拆分范围；新增的「操作审计」与存活的「用户注册」保留。
    assert prep["targetModules"] == ["用户注册", "操作审计"]
    ids = prep.get("targetModuleIds") or []
    assert isinstance(ids, list) and len(ids) == len(prep["targetModules"])
    # 分批计划与工具侧活跃模块口径一致：每个名字都能在 documents/outline 的活跃模块里找到。
    outline = rt.handle_invoke(
        "documents/outline", {"_host": host, "documentId": doc_id}
    )
    active = {m["name"]: m["id"] for m in outline.get("modules") or [] if not m.get("deleted")}
    assert set(prep["targetModules"]) <= set(active)
