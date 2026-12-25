"""需码对照（wharttest__requirement_code_compare）修订对与项目版本对落库回归。

修复缺陷一：ai/prepare-req-code-compare 的 incremental 分支响应只回 versionLabel、不回
fromVersionId / toVersionId，对话侧 save_payload 又没有入参兜底，compare/align/save 判定
无文档修订对（has_doc_pair=False）→ missing_compare_target，agent 每轮重试都白跑一次模型。

修复缺陷二（报障：AI 生成后「原版本 / 代码版本」没录入、切换版本范围后看不到报告）：
incremental 保存载荷此前从不带 baseProjectVersionId / targetProjectVersionId，而页面
getAlignQuery 恒带选中版本对、store 按 8 列全等回读——落库记录缺对即永远查不中（仅首挂载
latest=1 恢复能瞥见）。现在：页面转交指令携带的版本对（工具入参）优先，缺省回退 prepare
从修订版归属项目版本派生的对（对话直发场景）；两侧任一缺失即不落对，维持无版本对旧键形状。

覆盖：
1. worker handler 层：incremental prepare 响应回显解析后的 from/to 修订对（缺省取最新两版、
   显式传入时原样回显；code_only 无文档时两 id 为空串，落库走项目版本对不受影响）；
   并从修订版归属的项目版本派生回显版本对（两侧齐全才完整，未绑定为空串）。
2. 对话工具端到端：真实 worker prepare（含 id 回显）→ mock 一次性模型 → 真实
   compare/align/save，断言落库载荷含 documentId + from + to 修订对，并可按同一修订对回读；
   页面转交形状（入参带版本对）与对话直发形状（prepare 派生版本对）落库后都能按页面
   getAlignQuery 的精确形状（文档对 + 版本对）回读命中。
3. 双保险回退：prepared 响应缺 id（旧版 worker 形态）时 save_payload 回退工具入参修订对；
   两边都没有修订对时维持 fail-closed 可读错误；版本对两侧不齐全时不落对（旧键形状）。
4. 同类链路排查：wharttest__requirement_diff_analysis 的 prepare 本就回显修订对，无同款缺陷。
5. 增量带有效版本对（2026-12-24 用户裁决「代码也要获取对比」）：与 full / code_only 同路取
   变更集联合对照（prepare 载荷带提交清单与版本名），空变更集（就绪但零提交）照常落库，
   未就绪可读失败不落库。
全部进程内 tmp_path store + mock 模型，不起子进程、不监听端口（非 heavy）。
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "requirements" / "backend"

# 隔离工作树经软链共享主仓 .venv：wharttest_ai 的 editable 安装指向主工作区源码，
# 直接 import 会拿到主仓副本、测不到本工作树的修复。这里以私有包名把本工作树的
# requirement_tools（连同其相对导入的兄弟模块）装进独立模块对象：不触碰全局
# wharttest_ai 缓存与注册表，避免同会话其它用例出现跨副本身份混用。
_PAIR_PKG = "_pair_worktree_ai"
_pair_pkg = types.ModuleType(_PAIR_PKG)
_pair_pkg.__path__ = [str(REPO_ROOT / "packages" / "ai" / "src" / "wharttest_ai")]
sys.modules[_PAIR_PKG] = _pair_pkg
_pair_common = importlib.import_module(f"{_PAIR_PKG}.domain_plugin_common")
_pair_tools = importlib.import_module(f"{_PAIR_PKG}.requirement_tools")
DomainDeps = _pair_common.DomainDeps
RequirementCodeCompareInput = _pair_tools.RequirementCodeCompareInput
build_requirement_tools = _pair_tools.build_requirement_tools


def _load_store_module():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    import store  # type: ignore[import-not-found]

    return store


def _load_worker_module():
    plugin_path = str(REQ_BACKEND_DIR)
    if plugin_path not in sys.path:
        sys.path.insert(0, plugin_path)
    mod_name = "_wharttest_requirements_worker_pair"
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
    store_mod = _load_store_module()
    worker_mod = _load_worker_module()
    store = store_mod.RequirementsStore(tmp_path / name)
    rt = worker_mod.RequirementsRuntime(store)
    host = {"tenantId": "t-1", "projectId": "p-pair", "userId": "u-1", "userDisplayName": "QA"}
    return rt, host


def _import_doc(
    rt: Any, host: dict[str, str], *, name: str = "pair.md", text: str = "# 登录\n支持密码登录。\n", pv_id: str = ""
) -> str:
    res = rt.handle_invoke(
        "documents/import",
        {
            "_host": host,
            "name": name,
            "filename": name,
            "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
            "projectVersionId": pv_id,
            "autoSplitModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert res["ok"] is True, res
    return str(res["document"]["id"])


def _upload_version(rt, host, doc_id, *, text: str, label: str = "v2.0", pv_id: str = "pv-2") -> str:
    res = rt.handle_invoke(
        "documents/upload-version",
        {
            "_host": host,
            "documentId": doc_id,
            "filename": f"{label}.md",
            "fileBase64": base64.b64encode(text.encode()).decode("ascii"),
            "versionLabel": label,
            "projectVersionId": pv_id,
            "projectVersionName": label,
            "autoSplitNewModules": False,
            "autoSplitRequirements": False,
        },
    )
    assert res["ok"] is True, res
    return str(res["versionId"])


def _versions(rt, host, doc_id) -> list[dict[str, Any]]:
    return list(rt.handle_invoke("documents/versions", {"_host": host, "id": doc_id})["versions"])


def test_wharttest_ai_resolves_to_this_checkout() -> None:
    """守卫：被测工具模块必须加载自本工作树源码，否则回归测不到被测修复。"""
    assert Path(_pair_tools.__file__).resolve().is_relative_to(REPO_ROOT), _pair_tools.__file__


# ---------------- worker handler 层：incremental prepare 回显修订对 ----------------


def test_incremental_prepare_echoes_resolved_version_pair(tmp_path: Path) -> None:
    """修复点：不传修订对时按最新两版解析并回显 fromVersionId / toVersionId。

    版本对回显从修订版归属派生：v1 导入时未绑定项目版本（base 为空串）、v2 上传绑定
    pv-2——两侧不齐全即残缺对，落库侧不落对（见配套 e2e 用例）。
    """
    rt, host = _runtime(tmp_path, "pair-resolved")
    doc_id = _import_doc(rt, host)
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    versions = _versions(rt, host, doc_id)

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {"_host": host, "documentId": doc_id, "language": "zh"},
    )
    assert prep["ok"] is True
    assert prep["toVersionId"] == v2_id
    assert prep["fromVersionId"] == str(versions[1]["id"])
    assert prep["fromVersionId"] != prep["toVersionId"]
    assert prep["fromVersionLabel"] and prep["toVersionLabel"]
    assert prep["analysisScope"] == "prd_and_code"
    # 版本对回显随修订版归属派生：未绑定的一侧为空串。
    assert prep["baseProjectVersionId"] == ""
    assert prep["targetProjectVersionId"] == "pv-2"


def test_incremental_prepare_echoes_full_pv_pair_from_bound_revisions(tmp_path: Path) -> None:
    """两个修订版都绑定项目版本时，prepare 回显完整版本对（对话直发场景的落库对来源）。"""
    rt, host = _runtime(tmp_path, "pair-pv-echo")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {"_host": host, "documentId": doc_id, "language": "zh"},
    )
    assert prep["ok"] is True
    assert prep["baseProjectVersionId"] == "pv-1"
    assert prep["targetProjectVersionId"] == "pv-2"


def test_incremental_prepare_echoes_explicit_version_pair(tmp_path: Path) -> None:
    """显式传入修订对时原样回显（含反向 from/to）。"""
    rt, host = _runtime(tmp_path, "pair-explicit")
    doc_id = _import_doc(rt, host)
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])

    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v2_id,
            "toVersionId": v1_id,
            "language": "zh",
        },
    )
    assert prep["ok"] is True
    assert prep["fromVersionId"] == v2_id
    assert prep["toVersionId"] == v1_id


def test_incremental_prepare_code_only_pair_stays_empty(tmp_path: Path) -> None:
    """code_only（无文档）场景两 id 保持空串：落库走项目版本对，full / code_only 行为不变。"""
    rt, host = _runtime(tmp_path, "pair-codeonly")
    prep = rt.handle_invoke(
        "ai/prepare-req-code-compare",
        {
            "_host": host,
            "codeChangeset": {
                "commits": [{"sha": "abc1234567", "summary": "feat: x", "repoName": "repo"}],
                "files": [],
            },
            "language": "zh",
        },
    )
    assert prep["ok"] is True
    assert prep["analysisScope"] == "code_only"
    assert prep["fromVersionId"] == ""
    assert prep["toVersionId"] == ""


# ---------------- 对话工具端到端（真实 worker 动作 + mock 模型） ----------------


class _FakeOneShot:
    """一次性模型出口桩：按脚本返回文本。"""

    def __init__(self, text: str) -> None:
        self._text = text

    def model_key(self) -> str:
        return "mock-model-id"

    async def __call__(self, input: Any) -> Any:  # noqa: A002 - 契约形参名
        return type(
            "OneShotOutput",
            (),
            {"text": self._text, "model_name": "mock-model", "model_id": "mock-model-id"},
        )()


async def _resolved(one_shot: _FakeOneShot) -> _FakeOneShot:
    return one_shot


class _RealWorkerInvoker:
    """把工具的插件动作派发接进真实 worker handle_invoke（进程内，不起 T1 子进程）。

    ``strip_prepare_ids`` 模拟修复前的 prepare 响应：剥离回显的修订对 id，
    用来回归对话侧的入参兜底。
    """

    def __init__(
        self, rt: Any, host: dict[str, str], *, strip_prepare_ids: bool = False
    ) -> None:
        self._rt = rt
        self._host = host
        self._strip = strip_prepare_ids
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self, plugin_id: str, action: str, payload: dict[str, Any], *, project_id: str, method: str = "POST"
    ) -> Any:
        self.calls.append((action, dict(payload)))
        result = self._rt.handle_invoke(action, {**payload, "_host": self._host})
        if self._strip and action == "ai/prepare-req-code-compare":
            # 旧版 worker 形态：既没有修订对回显，也没有版本对回显。
            for key in ("fromVersionId", "toVersionId", "baseProjectVersionId", "targetProjectVersionId"):
                result.pop(key, None)
        return result


def _make_deps(
    invoker: _RealWorkerInvoker,
    one_shot: _FakeOneShot,
    *,
    versions: list[dict[str, Any]] | None = None,
    changeset: dict[str, Any] | None = None,
    change_doc: dict[str, Any] | None = None,
) -> DomainDeps:
    """fetch 类依赖缺省仍为 None：纯文档对照路径不触发取数；带版本对的用例显式传桩。"""
    fetchers: dict[str, Any] = {}
    if versions is not None:
        fetchers["list_project_versions"] = lambda tenant_id, project_id: versions
    if changeset is not None:
        fetchers["fetch_project_changeset"] = lambda tenant_id, project_id, target_pv, base_pv: changeset
    if change_doc is not None:
        fetchers["fetch_project_change_doc"] = lambda tenant_id, project_id, target_pv, base_pv, lang: change_doc
    return DomainDeps(
        resolve_project_context=lambda requested=None: ("t-1", "p-pair", "演示项目"),
        invoke_plugin_action=invoker,
        one_shot_factory=lambda tenant_id, project_id: _resolved(one_shot),
        **fetchers,
    )


def _pair_fetchers() -> dict[str, Any]:
    """带版本对增量的取数桩：版本清单 + 就绪变更集（一条提交）+ 差异说明。"""
    return {
        "versions": [
            {"id": "pv-1", "name": "V1", "status": "active", "createdAt": "2026-01-01T00:00:00Z"},
            {"id": "pv-2", "name": "V2", "status": "active", "createdAt": "2026-02-01T00:00:00Z"},
        ],
        "changeset": {
            "status": "ready",
            "commits": [{"sha": "abc1234567", "summary": "feat: 登录", "repoName": "repo"}],
            "files": [{"path": "src/login.ts", "status": "modified", "repoName": "repo"}],
            "failed": [],
        },
        "change_doc": {"status": "ready", "doc": {"content": "差异说明文本"}},
    }


def _run(coro: Any) -> dict[str, Any]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_code_compare_incremental_end_to_end_saves_document_pair(tmp_path: Path) -> None:
    """端到端：真实 prepare（回显 id）→ mock 模型 → 真实 save；修复前此链路报 missing_compare_target。"""
    rt, host = _runtime(tmp_path, "pair-e2e")
    doc_id = _import_doc(rt, host)
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "总体一致", "coverageRate": 80}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(documentId=doc_id)
        )
    )
    assert result["ok"] is True, result
    assert result["mode"] == "incremental"
    assert [a for a, _ in invoker.calls if a != "ai/page-run-save"] == [
        "ai/prepare-req-code-compare",
        "compare/align/save",
    ]
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["documentId"] == doc_id
    assert save["mode"] == "incremental"
    assert save["fromVersionId"] == v1_id
    assert save["toVersionId"] == v2_id
    assert save["fromVersionId"] != save["toVersionId"]
    # 落库可按同一修订对回读（文档 × from × to 成键）。
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 80


def test_code_compare_incremental_saves_page_version_pair(tmp_path: Path) -> None:
    """报障回归（页面转交形状）：入参携带页面选中的版本对 → save 落对 → 页面查询形状命中。

    页面 getAlignQuery（CompareWorkbench.tsx）在 incremental 模式下恒带
    baseProjectVersionId / targetProjectVersionId；此前 save 不落版本对，页面任何按版本对
    的查询都查不中（切换版本范围后报告消失）。
    """
    rt, host = _runtime(tmp_path, "pair-page")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "总体一致", "coverageRate": 80}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot, **_pair_fetchers()))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(
                documentId=doc_id,
                baseProjectVersionId="pv-1",
                targetProjectVersionId="pv-2",
            )
        )
    )
    assert result["ok"] is True, result
    # 带有效版本对的增量取代码变更集联合对照：prepare 载荷携带提交 / 文件清单与版本名；
    # 修订对未随入参携带（载荷两 id 为 None），由 prepare 按最新两版缺省解析后回显
    # （回显 id 经 save 落库，下方 get 全等命中已覆盖）。
    prepare = [p for a, p in invoker.calls if a == "ai/prepare-req-code-compare"][-1]
    assert prepare["codeChangeset"]["commits"] and prepare["codeChangeset"]["files"]
    assert prepare["baseProjectVersionName"] == "V1"
    assert prepare["targetProjectVersionName"] == "V2"
    assert prepare["fromVersionId"] is None and prepare["toVersionId"] is None
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["documentId"] == doc_id
    assert save["mode"] == "incremental"
    assert save["baseProjectVersionId"] == "pv-1"
    assert save["targetProjectVersionId"] == "pv-2"
    # 页面 getAlignQuery 的精确形状（文档对 + 版本对）全等命中。
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 80


def test_code_compare_incremental_empty_changeset_still_saves(tmp_path: Path) -> None:
    """增量带有效版本对但该范围代码零变更（变更集就绪、提交与文件均为空）是合法结论：
    文档侧照常出报告落库，不再被 full 口径的 empty_code_changes 拦截。"""
    rt, host = _runtime(tmp_path, "pair-empty-cs")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "代码零改动", "coverageRate": 60}, ensure_ascii=False))
    fetchers = _pair_fetchers()
    fetchers["changeset"] = {"status": "ready", "commits": [], "files": [], "failed": []}
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot, **fetchers))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(
                documentId=doc_id,
                baseProjectVersionId="pv-1",
                targetProjectVersionId="pv-2",
            )
        )
    )
    assert result["ok"] is True, result
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["baseProjectVersionId"] == "pv-1"
    assert save["targetProjectVersionId"] == "pv-2"


def test_code_compare_incremental_changeset_not_ready_fails_readable(tmp_path: Path) -> None:
    """增量带有效版本对但变更集未就绪（锚点未同步 / 远端不可达）：与 full 同口径可读失败，
    不落一份「代码 0 提交」的误导报告。"""
    rt, host = _runtime(tmp_path, "pair-cs-not-ready")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "x", "coverageRate": 0}, ensure_ascii=False))
    fetchers = _pair_fetchers()
    fetchers["changeset"] = {"status": "unavailable", "reason": "remote_unreachable", "failed": []}
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot, **fetchers))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(
                documentId=doc_id,
                baseProjectVersionId="pv-1",
                targetProjectVersionId="pv-2",
            )
        )
    )
    assert result["ok"] is False, result
    assert result["code"] == "changeset_not_ready"
    assert [a for a, _ in invoker.calls if a == "compare/align/save"] == []


def test_code_compare_incremental_derives_pv_pair_from_revisions(tmp_path: Path) -> None:
    """对话直发（不带版本对）且修订版绑定不同项目版本时：自动按派生版本对拉取代码变更集联合对照并落库。"""
    rt, host = _runtime(tmp_path, "pair-derived")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "总体一致", "coverageRate": 70}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot, **_pair_fetchers()))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(RequirementCodeCompareInput(documentId=doc_id))
    )
    assert result["ok"] is True, result
    prepare = [p for a, p in invoker.calls if a == "ai/prepare-req-code-compare"][-1]
    assert prepare["codeChangeset"]["commits"] and prepare["codeChangeset"]["files"]
    assert prepare["baseProjectVersionName"] == "V1"
    assert prepare["targetProjectVersionName"] == "V2"
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["baseProjectVersionId"] == "pv-1"
    assert save["targetProjectVersionId"] == "pv-2"
    assert save["baseProjectVersionName"] == "V1"
    assert save["targetProjectVersionName"] == "V2"
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 70


def test_code_compare_incremental_without_fetchers_does_not_poison_pv_pair_key(tmp_path: Path) -> None:
    """无代码取数依赖时纯文档对照不把未看代码的报告落进不同版本对（pv-1→pv-2）缓存键。"""
    rt, host = _runtime(tmp_path, "pair-no-poison")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "纯文档", "coverageRate": 70}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(RequirementCodeCompareInput(documentId=doc_id))
    )
    assert result["ok"] is True, result
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert "baseProjectVersionId" not in save
    assert "targetProjectVersionId" not in save


def test_code_compare_incremental_get_does_not_cross_read_different_pv_pair(tmp_path: Path) -> None:
    """不同代码版本对的增量报告绝不跨版本串读：查 pv-2→pv-3 不会回捞 pv-1→pv-2 的报告。"""
    rt, host = _runtime(tmp_path, "pair-no-cross")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "mode": "incremental",
            "rawText": json.dumps({"summary": "pv1->pv2", "coverageRate": 88}, ensure_ascii=False),
            "language": "zh",
        },
    )
    assert saved["ok"] is True
    got_other = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-2",
            "targetProjectVersionId": "pv-3",
            "mode": "incremental",
        },
    )
    assert got_other["ok"] is True
    assert got_other["comparison"] is None


def test_code_compare_incremental_single_revision_doc_with_code_pair(tmp_path: Path) -> None:
    """单版本文档 + 代码版本对走 incremental：拉取代码变更对照该文档存量需求并落库回读命中。"""
    rt, host = _runtime(tmp_path, "pair-single-rev")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "单版本文档+代码", "coverageRate": 85}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot, **_pair_fetchers()))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(
                mode="incremental",
                documentId=doc_id,
                baseProjectVersionId="pv-1",
                targetProjectVersionId="pv-2",
            )
        )
    )
    assert result["ok"] is True, result
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["documentId"] == doc_id
    assert save["fromVersionId"] == ""
    assert save["toVersionId"] == ""
    assert save["baseProjectVersionId"] == "pv-1"
    assert save["targetProjectVersionId"] == "pv-2"
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": "",
            "toVersionId": "",
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 85


def test_code_compare_incremental_accepts_same_pv_pair(tmp_path: Path) -> None:
    """既有缺陷一并修：单版本项目页面源/目标选择器默认同值，incremental 不再被同值校验拦下。

    此前 3791 行无条件拒绝 base==target，页面发起的增量对照在单版本项目必失败（可读错误
    「起始项目版本与目标项目版本不能相同」）。现在同值版本对随报告落库，页面同形状查询命中。
    """
    rt, host = _runtime(tmp_path, "pair-same-pv")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n", pv_id="pv-1")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "总体一致", "coverageRate": 90}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(
                documentId=doc_id,
                baseProjectVersionId="pv-1",
                targetProjectVersionId="pv-1",
            )
        )
    )
    assert result["ok"] is True, result
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["baseProjectVersionId"] == "pv-1"
    assert save["targetProjectVersionId"] == "pv-1"
    # 页面同值版本对的查询形状（单版本项目 getAlignQuery 的实际输出）全等命中。
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-1",
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 90


def test_code_compare_code_only_same_pv_pair_still_rejected(tmp_path: Path) -> None:
    """code_only 的同值版本对仍拒绝：它参与对照范围必须不同（full 同款校验不动）。"""
    rt, host = _runtime(tmp_path, "pair-same-pv-rejected")
    invoker = _RealWorkerInvoker(rt, host)
    one_shot = _FakeOneShot(json.dumps({"summary": "x", "coverageRate": 0}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(mode="code_only", baseProjectVersionId="pv-1", targetProjectVersionId="pv-1")
        )
    )
    assert result["ok"] is False
    assert result["code"] == "invalid_input"


def test_page_query_hits_legacy_pairless_record(tmp_path: Path) -> None:
    """存量兼容：缺陷期间落库的无版本对记录，页面带版本对的查询经修订对兜底命中。

    修复前生成的报告落库键为空版本对，页面切换版本范围后全等 miss；get 在全等 miss 且
    带文档修订对时按同一修订对回捞最新一条，存量报告不再「切换后消失」。
    """
    rt, host = _runtime(tmp_path, "pair-legacy")
    doc_id = _import_doc(rt, host)
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    # 按缺陷期形状直接落一条无版本对的报告（模拟存量数据，不经工具）。
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "mode": "incremental",
            "rawText": json.dumps({"summary": "存量报告", "coverageRate": 55}, ensure_ascii=False),
            "language": "zh",
        },
    )
    assert saved["ok"] is True
    assert saved["comparison"]["baseProjectVersionId"] == ""
    assert saved["comparison"]["targetProjectVersionId"] == ""
    # 页面 getAlignQuery 形状（带版本对）的全等查询经兜底命中同一份记录。
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 55


def test_page_query_without_pv_pair_hits_paired_record(tmp_path: Path) -> None:
    """恢复态兼容：latest=1 恢复把空版本对记录的选择器回填为空串，空版本对查询经修订对兜底
    命中带版本对的新记录——否则该状态下重新生成的报告在占位收口探针上永远 miss。"""
    rt, host = _runtime(tmp_path, "pair-empty-query")
    doc_id = _import_doc(rt, host, pv_id="pv-1")
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    saved = rt.handle_invoke(
        "compare/align/save",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "baseProjectVersionId": "pv-1",
            "targetProjectVersionId": "pv-2",
            "mode": "incremental",
            "rawText": json.dumps({"summary": "带版本对的报告", "coverageRate": 66}, ensure_ascii=False),
            "language": "zh",
        },
    )
    assert saved["ok"] is True
    # 页面恢复态（选择器被存量记录回填为空串）发出的空版本对查询经兜底命中。
    got = rt.handle_invoke(
        "compare/align/get",
        {
            "_host": host,
            "documentId": doc_id,
            "fromVersionId": v1_id,
            "toVersionId": v2_id,
            "mode": "incremental",
        },
    )
    assert got["ok"] is True
    assert got["comparison"]["report"]["coverageRate"] == 66


def test_code_compare_incremental_falls_back_to_tool_version_pair(tmp_path: Path) -> None:
    """双保险：prepared 响应缺 id（旧版 worker 形态）时 save 回退工具入参修订对，不再丢对。"""
    rt, host = _runtime(tmp_path, "pair-fallback")
    doc_id = _import_doc(rt, host)
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    v1_id = str(_versions(rt, host, doc_id)[1]["id"])
    invoker = _RealWorkerInvoker(rt, host, strip_prepare_ids=True)
    one_shot = _FakeOneShot(json.dumps({"summary": "总体一致", "coverageRate": 70}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(
            RequirementCodeCompareInput(documentId=doc_id, fromVersionId=v1_id, toVersionId=v2_id)
        )
    )
    assert result["ok"] is True, result
    save = [p for a, p in invoker.calls if a == "compare/align/save"][-1]
    assert save["documentId"] == doc_id
    assert save["fromVersionId"] == v1_id
    assert save["toVersionId"] == v2_id
    # 旧版 worker 形态下版本对回显同样被剥离、入参也不带版本对：两侧不齐全即不落对，
    # 落库键维持无版本对的旧形状（残缺版本对匹配不了页面的全等查询）。
    assert "baseProjectVersionId" not in save


def test_code_compare_incremental_without_any_pair_fails_readable(tmp_path: Path) -> None:
    """入参与 prepared 都没有修订对时维持 fail-closed：可读错误而不是静默落一条无键报告。"""
    rt, host = _runtime(tmp_path, "pair-none")
    doc_id = _import_doc(rt, host)
    # 文档补到两个修订版，让 prepare 正常产出提示词；修订对只在保存载荷被剥掉。
    _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    invoker = _RealWorkerInvoker(rt, host, strip_prepare_ids=True)
    one_shot = _FakeOneShot(json.dumps({"summary": "x", "coverageRate": 0}, ensure_ascii=False))
    tools = {t.name: t for t in build_requirement_tools(deps=_make_deps(invoker, one_shot))}

    result = _run(
        tools["wharttest__requirement_code_compare"].handler(RequirementCodeCompareInput(documentId=doc_id))
    )
    assert result["ok"] is False
    assert result["code"] == "missing_compare_target"


# ---------------- 同类链路排查：差异分析（prepare 本就回显修订对） ----------------


def test_doc_diff_analysis_prepare_already_echoes_pair(tmp_path: Path) -> None:
    """排查结论：wharttest__requirement_diff_analysis 的 prepare 本就回显修订对，无同款缺陷。"""
    rt, host = _runtime(tmp_path, "pair-docdiff")
    doc_id = _import_doc(rt, host)
    v2_id = _upload_version(rt, host, doc_id, text="# 登录\n支持密码登录与 MFA。\n")
    prep = rt.handle_invoke(
        "ai/prepare-doc-diff-analysis", {"_host": host, "documentId": doc_id, "language": "zh"},
    )
    assert prep["ok"] is True
    assert prep["fromVersionId"] and prep["toVersionId"]
    assert prep["fromVersionId"] != prep["toVersionId"]
    assert prep["toVersionId"] == v2_id
