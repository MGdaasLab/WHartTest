"""Regression tests for ONES WHTEST-1195 (requirements import dialog version-conflict prompt).

- WHTEST-1195  导入页面对「文档版本号冲突」没有任何提示：后端按 ``duplicate_version`` 拒绝、worker
  把 ``{ok: False, code, message}`` 传回页面、页面 ``submitImport`` 也确实调了 ``showToast``——但
  ``#toastRegion`` 是 body 级元素、在 modal ``<dialog>`` 的顶层（top layer）之下，导入弹窗开着时
  toast 永远画不出来，用户看到的就是「点了开始导入没任何反应」。

第一轮修复把失败原因内联在弹窗里，但现场仍然没有提示，两个原因：

1. 内联提示挂在可滚动正文的末尾：模块一多正文就很长，提示落在视口外，等于没有提示；
2. toast 仍在 modal `<dialog>` 的顶层之下，看不见。

现在的做法（React 版 ImportDialog.tsx 同口径）：提示紧贴出错的字段（版本号冲突 → 「文档版本号」，
文档重名 → 「文档名称」，其余 → 挂在弹窗头部下方的通用错误行），出错字段标红并获得焦点；提示经
antd message（App 顶层 portal，弹窗开着也看得见）弹出。弹窗保持打开、已填内容不丢，改完直接重试。

Backend contract is exercised against the real store/worker (isolated to tmp_path); the UI fix is
guarded by reading the React ImportDialog.tsx source markers（legacy app.js / markup.html 已迁
React 组件，不再存在）——两条导入路径（新建文档 / 更新现有文档）共用同一个错误出口。
"""

from __future__ import annotations

import base64
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_PLUGIN_DIR = REPO_ROOT / "bundled-plugins" / "requirements"
REQ_BACKEND_DIR = REQ_PLUGIN_DIR / "backend"
_TENANT, _PROJECT = "t-1", "p-whtest1195"


def _load_plugin_modules() -> tuple[Any, Any]:
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import store  # type: ignore[import-not-found]

    mod_name = "_wharttest_requirements_worker_whtest1195"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return store, cached
    spec = importlib.util.spec_from_file_location(mod_name, REQ_BACKEND_DIR / "worker.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return store, mod


def _runtime(tmp_path: Path, name: str):
    _store, worker_mod = _load_plugin_modules()
    store = worker_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": _TENANT, "projectId": _PROJECT, "userId": "u-1", "userDisplayName": "QA"}
    return rt, host


def _import_doc(rt, host: dict, *, label: str = "V1") -> str:
    res = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": "登录PRD.md",
            "filename": "登录PRD.md",
            "fileBase64": base64.b64encode("# 登录\n支持密码登录。\n".encode()).decode("ascii"),
            "versionLabel": label,
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert res["ok"] is True, res
    return res["document"]["id"]


def _upload(rt, host: dict, doc_id: str, *, label: str, text: str = "# 登录\n新版本内容。\n") -> dict:
    return rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": "登录PRD-v2.md",
            "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
            "versionLabel": label,
            "projectVersionId": "pv-2",
            "projectVersionName": "v2.0",
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )


def test_duplicate_version_label_is_rejected_with_actionable_message(tmp_path: Path) -> None:
    """后端契约：同名版本号（不区分大小写）必须被拒，且错误文案点名冲突的版本号。"""
    rt, host = _runtime(tmp_path, "req1195a")
    doc_id = _import_doc(rt, host, label="V1")

    res = _upload(rt, host, doc_id, label="v1")  # 大小写不同也撞同一条版本号
    assert res["ok"] is False
    assert res["code"] == "duplicate_version"
    assert "v1" in str(res["message"]).lower()
    # 一行不写：文档仍只有最初那一版
    doc = rt.handle_invoke("documents/get", {"_host": host, "id": doc_id})
    assert len(doc["document"]["versions"]) == 1


def test_empty_label_autofills_next_version_instead_of_conflicting(tmp_path: Path) -> None:
    """留空版本号走「自动顺延」（V1 → V2），与页面自动填充的预检一致，不会撞号。"""
    rt, host = _runtime(tmp_path, "req1195b")
    doc_id = _import_doc(rt, host, label="V1")

    res = _upload(rt, host, doc_id, label="")
    assert res["ok"] is True, res
    assert res["versionLabel"] == "V2"


# ---------- UI 守卫：React 版 ImportDialog 的错误提示（legacy app.js/markup.html 已迁 React） ----------

REQ_UI_DIR = REQ_PLUGIN_DIR / "frontend" / "src"
IMPORT_DIALOG_TSX = REQ_UI_DIR / "pages" / "requirements" / "components" / "ImportDialog.tsx"
REQ_PAGE_API_TS = REQ_UI_DIR / "pages" / "requirements" / "api.ts"
REQ_APP_TSX = REQ_UI_DIR / "pages" / "requirements" / "RequirementsApp.tsx"
REQ_CSS = REQ_UI_DIR / "styles" / "requirements.css"


def _import_dialog_src() -> str:
    return IMPORT_DIALOG_TSX.read_text(encoding="utf-8")


def _submit_body(src: str) -> str:
    """抽取 ImportDialog 的 submit 函数体（从声明起做花括号配对）。"""
    start = src.index("const submit = async () => {")
    depth = 0
    for j in range(src.index("{", start), len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start : j + 1]
    raise AssertionError("unbalanced submit body in ImportDialog.tsx")


def test_update_document_version_conflict_is_shown_under_the_version_field() -> None:
    """WHTEST-1195：更新现有文档时版本号冲突——红字紧贴「文档版本号」字段，弹窗不关，改完可重试。"""
    src = _import_dialog_src()
    submit = _submit_body(src)

    # 更新路径调 documents/upload-version（api.uploadDocumentVersion）；
    # worker 的 {ok:false, code, message} 归一成带 code 的 Error 后进 showError。
    assert "uploadDocumentVersion" in submit
    assert "documents/upload-version" in REQ_PAGE_API_TS.read_text(encoding="utf-8")
    assert "showError(e.message, e.code || '')" in submit
    # 版本号冲突挂在字段旁：输入框标红（status / aria-invalid）且 aria-describedby 指向紧邻的同名错误行
    assert "status={fieldErrors.docVersion ? 'error' : undefined}" in src
    assert "aria-invalid={fieldErrors.docVersion ? true : undefined}" in src
    assert "aria-describedby={fieldErrors.docVersion ? 'importDocVersionErrorLine' : undefined}" in src
    # 焦点落到出错字段（弹窗保持打开、已填内容不丢，改完直接重试）；提示同时经 antd message 弹出
    assert "else if (field?.field === 'docVersion') docVersionRef.current?.focus({ preventScroll: true });" in src
    assert "message.error(text);" in src
    # 失败路径不关弹窗：onClose 只出现在两条成功路径的收尾，finally 只恢复提交按钮
    catch_block = submit.split("} catch (err) {")[1].split("} finally {")[0]
    assert "showError(e.message, e.code || '')" in catch_block
    assert "onClose" not in catch_block, "失败时不关弹窗，用户能改完版本号直接重试"
    assert submit.count("onClose();") == 2
    assert "setSubmitting(false);" in submit
    # 变更说明输入受控：已填内容不丢
    assert "setChangeNote(e.target.value)" in src


def test_new_document_duplicate_name_is_shown_under_the_name_field() -> None:
    """WHTEST-1195：新建文档时文档重名——红字紧贴「文档名称」字段（两条导入路径都要有提示）。"""
    src = _import_dialog_src()
    submit = _submit_body(src)

    # 新建路径调 documents/import（api.importDocument）
    assert "importDocument" in submit
    assert "documents/import" in REQ_PAGE_API_TS.read_text(encoding="utf-8")
    # 名称字段标红 + 错误行贴字段（IMPORT_ERROR_FIELDS 把 duplicate_document_name 指到 docName）
    assert "{ codes: ['duplicate_document_name', 'invalid_document_name'], field: 'docName' }" in src
    assert "status={fieldErrors.docName ? 'error' : undefined}" in src
    assert "aria-invalid={fieldErrors.docName ? true : undefined}" in src
    assert "aria-describedby={fieldErrors.docName ? 'importDocNameErrorLine' : undefined}" in src
    # 焦点只落到文档名称字段（版本号字段只响应 docVersion 类错误码）
    assert "if (field?.field === 'docName') docNameRef.current?.focus({ preventScroll: true });" in src
    assert "else if (field?.field === 'docVersion') docVersionRef.current?.focus({ preventScroll: true });" in src
    # 两条导入路径共用同一个错误出口（submit 尾部唯一的 catch）
    assert submit.count("} catch (err) {") == 1
    assert submit.count("showError(e.message, e.code || '')") == 1


def test_unknown_import_failure_uses_the_dialog_level_error_line() -> None:
    """不属于某个字段的失败（如缺少项目上下文）落在弹窗头部下方的通用错误行。"""
    src = _import_dialog_src()
    # IMPORT_ERROR_FIELDS 只登记三个字段的错误码；未登记的（如 project_required）必须落到通用错误行
    fields_src = src.split("const IMPORT_ERROR_FIELDS")[1].split("= [", 1)[1].split("\n];")[0]
    assert "{ codes: ['duplicate_version', 'missing_doc_version'], field: 'docVersion' }" in fields_src
    assert "{ codes: ['missing_project_version'], field: 'projectVersion' }" in fields_src
    assert "{ codes: ['duplicate_document_name', 'invalid_document_name'], field: 'docName' }" in fields_src
    assert "project_required" not in fields_src
    assert "else setGeneralError(text);" in src
    # 通用错误行是 Modal 正文的第一个元素（在可滚动 dropzone 之前），带 role="alert"
    assert '<p className="dlg-error-line" role="alert" hidden={!generalError}>{generalError}</p>' in src
    general_at = src.index('hidden={!generalError}')
    body_at = src.index('className="dropzone"')
    assert general_at < body_at, "通用错误行挂在弹窗头部下方、正文（dropzone）之前，不随正文滚走"


# ---------- 结构守卫：提示挂在用户看得见的位置 ----------


def test_import_error_markup_sits_next_to_its_field() -> None:
    """WHTEST-1195 现场根因：挂在可滚动正文末尾的提示落在视口外——错误行必须紧跟出错字段。"""
    src = _import_dialog_src()
    version_field = src[src.index("{copy.docVersion}") : src.index("{copy.changeNote}")]
    assert "aria-describedby={fieldErrors.docVersion ? 'importDocVersionErrorLine' : undefined}" in version_field
    assert 'id="importDocVersionErrorLine"' in version_field, "版本号错误行必须紧跟字段"
    name_field = src[src.index("{copy.docName}") : src.index("{copy.targetDoc}")]
    assert "aria-describedby={fieldErrors.docName ? 'importDocNameErrorLine' : undefined}" in name_field
    assert 'id="importDocNameErrorLine"' in name_field, "文档名称错误行必须紧跟字段"
    assert src.count('id="importDocVersionErrorLine"') == 1
    assert src.count('id="importDocNameErrorLine"') == 1


def test_toast_is_raised_through_the_antd_top_layer_message_api() -> None:
    """弹窗开着时提示也要看得见：React 版 toast 语义由 antd message（App 顶层 portal，渲染在 Modal 之上）承接。

    legacy toastRegion 的 popover="manual" 置顶语义已随 markup.html / app.js / style.css 一并下线，
    这里改为守卫「ImportDialog 只经 App.useApp() 的 message 出提示」与迁移后的错误行样式。
    """
    src = _import_dialog_src()
    assert "const { message } = App.useApp();" in src
    assert "message.error(text);" in src
    assert "message.success(copy.importedOk(" in src
    assert "message.success(copy.versionUpdatedOk(" in src
    # legacy popover / toastRegion 在整棵 React 前端源码中不再有任何引用
    for path in REQ_UI_DIR.rglob("*"):
        if path.is_file() and path.suffix in {".ts", ".tsx", ".js"}:
            text = path.read_text(encoding="utf-8")
            assert "toastRegion" not in text, f"{path.name} 仍引用 legacy toastRegion"
            assert 'popover="manual"' not in text, f"{path.name} 仍带 legacy popover 属性"
    # 错误行与标红样式由迁移后的 requirements.css 提供（legacy style.css 原位迁移，类名沿用）
    css = REQ_CSS.read_text(encoding="utf-8")
    assert ".dlg-error-line {" in css
    assert '.input[aria-invalid="true"] {' in css


def test_retry_after_failure_clears_errors_and_success_closes_and_refreshes() -> None:
    """改掉冲突值后重试：成功路径要清掉内联错误（含 aria-invalid）、关弹窗、刷列表。"""
    src = _import_dialog_src()
    submit = _submit_body(src)
    # 每次提交先 clearErrors()（通用行 + 字段行一起清，aria-invalid 随 fieldErrors 复位）
    assert submit.index("clearErrors();") < submit.index("if (!version) {")
    clear_src = src.split("const clearErrors = useCallback(() => {")[1].split("}, []);")[0]
    assert "setGeneralError('')" in clear_src and "setFieldErrors({})" in clear_src
    # 两条成功路径各自 onClose() + onImported(...)；父级 handleImported 负责刷新文档列表
    app = REQ_APP_TSX.read_text(encoding="utf-8")
    assert "onImported={(targetDocId, nextView) => void handleImported(targetDocId, nextView)}" in app
    assert "await reloadDocuments();" in app, "导入成功后父级刷新文档与需求列表"


def test_opening_import_dialog_resets_a_stale_conflict_error() -> None:
    """重开导入弹窗不能残留上一次的冲突提示（打开时重置通用行、字段行与表单/目标文档）。"""
    src = _import_dialog_src()
    reset_start = src.index("setImportMode(mode);")
    reset_block = src[reset_start : src.index("}, [open, mode, presetDocId]);", reset_start)]
    assert "setGeneralError('')" in reset_block
    assert "setFieldErrors({})" in reset_block
    # 表单值一并重置：旧版本号 / 旧名称不残留
    assert "setDocVersion('V1')" in reset_block
    assert "setDocName('')" in reset_block
    # 预设文档带出目标文档（与 legacy openImportDialog('version', docId) 同语义）
    assert "setTargetDocId(presetDocId || documents[0]?.id || '')" in reset_block


def test_unlinked_import_is_not_blocked_by_project_version_gate() -> None:
    """J1dwnddMRtiqJzEu 回归：项目版本放宽为可选——未关联导入不被必填校验拦死。

    无版本项目此前无法导入文档（noVersionHint 文案承诺「可先导入为未关联」但提交前被
    ``if (!pvId)`` 拦截）。现在：提交不再校验项目版本，字段去必填星标、下拉可清空
    （allowClear），留空即未关联；「文档版本号」仍是唯一必填。
    """
    src = _import_dialog_src()
    submit = _submit_body(src)
    # 提交路径不再有项目版本必填闸门；「未关联导入」直接放行（pvId 可为空串）
    assert "if (!pvId)" not in submit, "项目版本不再是提交前必填，未关联导入不得被拦"
    assert "if (!version) {" in submit, "文档版本号仍必填"
    # 字段去必填星标 + 下拉可清空：留空 = 未关联（placeholder 复用必填文案提示可选语义）
    pv_field = src[src.index('ref={projectVersionSelectRef}') : src.index('{copy.docName}')]
    assert '<span className="req">*</span>' not in pv_field, "项目版本字段不再标必填星"
    assert "allowClear" in pv_field, "项目版本下拉可清空，清空即未关联"
    assert "onChange={(v) => setProjectVersionId(String(v || ''))}" in pv_field, "清空后回退到未关联空串"
    assert "placeholder={copy.importProjectVersionRequired}" in pv_field
    # 未关联口径有文案背书（中英各一份），且仍是「可先导入为未关联」的承诺
    copies = (REQ_UI_DIR / "i18n" / "copies.js").read_text(encoding="utf-8")
    assert copies.count("noVersionHint:") == 2
    assert "可先导入为未关联" in copies
    assert "import unassigned" in copies
