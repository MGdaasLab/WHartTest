"""WHTEST-2503：需求管理补「删除需求」工具 ``wharttest__requirement_delete``。

外部 MCP 客户端此前只有生成 / 查看 / 编辑，没有删除——AI 生成需求的重试循环刷出成批重复条目
后清不掉（页面能删、工具不能删）。工具与页面「删除需求」同口径，这里钉住：

1. 工具 → 真实 worker 的入参形状对得上（桩测试钉不住这一层）：``requirements/coords`` 核对 →
   ``requirements/batch`` ``batchAction=delete`` 永久删除（条目连变更历史）→ 通知测试用例插件
   ``cases/notify-requirement-change``；
2. 只删点名的 ID：不存在 / 跨项目的 ID 不处理并进 missing，一条都不存在时报错且不动任何数据；
3. 通知是弱依赖：测试用例插件不可用不影响已落库的删除；删除失败则错误原码透出且绝不发通知；
4. 外部 MCP 通道：tools/list 可见、默认策略下写工具 fail-closed 拒绝、显式「自动通过」规则后
   真正执行并落库。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from wharttest_ai import (
    REQUIREMENT_DELETE_TOOL_NAME,
    ensure_domain_plugin_tools_registered,
)
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.domain_plugin_registration import unregister_domain_plugin_tools
from wharttest_ai.requirement_tools import RequirementDeleteInput, build_requirement_tools
from wharttest_contracts import ServiceError
from wharttest_server import PlatformRuntime, create_app
from wharttest_server.asgi_client import AsgiTestClient

REPO_ROOT = Path(__file__).resolve().parents[1]
REQ_BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "requirements" / "backend"
REQ_PLUGIN_ID = "com.wharttest.requirements"
TEST_CASES_PLUGIN_ID = "com.wharttest.test-cases"

# 插件局部模块与其依赖顺序（store 依赖 ai_prompts、commit_impact 依赖 store）。
_REQ_LOCAL_MODULES = ("ai_prompts", "diff_engine", "parser", "store", "commit_impact", "exporter")
_REQ_LOADER_CACHE = "_wharttest_requirements_delete_tool_loaded"
_REQ_WORKER_MOD_NAME = "_wharttest_requirements_worker_delete_tool"


def _load_req_runtime() -> dict[str, Any]:
    """整组加载插件局部模块与 worker（隔离窗口，同 tests/test_requirements_split_batching.py）。

    裸名（store / ai_prompts / …）只在加载窗口内临时借用，窗口关闭即还原 sys.path 与
    sys.modules，不与其它插件 / 测试文件的同名局部模块串味。结果按唯一缓存名整组复用。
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


class _Env:
    """进程内真实需求 worker + 把领域工具的插件派发接到它上面的依赖。"""

    def __init__(self, tmp_path: Path) -> None:
        runtime = _load_req_runtime()
        self.store_mod = runtime["store"]
        self.rt = runtime["worker"].RequirementsRuntime(self.store_mod.RequirementsStore(tmp_path / "req"))
        # (plugin_id, action, payload, project_id)：按调用顺序记录工具发出的每一次派发。
        self.calls: list[tuple[str, str, dict[str, Any], str]] = []
        self.notified: list[dict[str, Any]] = []
        self.cases_available = True
        self.fail_batch = False

    def host(self, project_id: str = "p-del") -> dict[str, str]:
        return {"tenantId": "t-1", "projectId": project_id, "userId": "u-1", "userDisplayName": "QA"}

    def call(self, action: str, body: dict[str, Any], *, project_id: str = "p-del") -> dict[str, Any]:
        """直调 worker（测试内造数 / 核对落库结果用，不经过工具）。"""
        return self.rt.handle_invoke(action, {"_host": self.host(project_id), **body})

    async def invoke(
        self,
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        *,
        project_id: str,
        method: str = "POST",
    ) -> Any:
        """服务端注入的插件派发替身：需求插件落到真实 worker，StoreError 按 T1 业务失败信封转 ok:False。"""
        self.calls.append((plugin_id, action, dict(payload), project_id))
        if plugin_id == TEST_CASES_PLUGIN_ID:
            if not self.cases_available:
                raise ServiceError("plugin_not_active", "插件未启用")
            self.notified.append(dict(payload))
            # 第一条需求有 2 个关联用例，其余没有：核对工具汇总的打标数。
            return {
                "ok": True,
                "changes": [
                    {"id": req_id, "change": "deleted", "cases": 2 if idx == 0 else 0}
                    for idx, req_id in enumerate(payload.get("deleted") or [])
                ],
            }
        if action == "requirements/batch" and self.fail_batch:
            return {"ok": False, "code": "store_busy", "message": "存储忙，请稍后重试。"}
        try:
            return self.rt.handle_invoke(action, {"_host": self.host(project_id), **payload})
        except self.store_mod.StoreError as exc:
            return {"ok": False, "code": exc.code, "message": exc.message}

    def deps(self, *, resolve_sink: list[str | None] | None = None) -> DomainDeps:
        def _resolve(requested: str | None = None) -> tuple[str, str, str]:
            if resolve_sink is not None:
                resolve_sink.append(requested)
            return ("t-1", "p-del", "删除工具项目")

        return DomainDeps(
            resolve_project_context=_resolve,
            invoke_plugin_action=self.invoke,  # type: ignore[arg-type]
            one_shot_factory=None,  # type: ignore[arg-type]
        )

    def actions(self) -> list[str]:
        return [action for _, action, _, _ in self.calls]


def _create(env: _Env, title: str, *, project_id: str = "p-del") -> str:
    return str(env.call("requirements/create", {"title": title}, project_id=project_id)["requirement"]["id"])


def _history_count(env: _Env, req_id: str) -> int:
    with env.rt.store._lock, env.rt.store._connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM requirement_history WHERE requirement_id = ?", (req_id,)
            ).fetchone()[0]
        )


def _exists(env: _Env, req_id: str) -> bool:
    """条目是否还在库里（requirements/get 查不到时回空对象而不是报错，所以直接数行）。"""
    with env.rt.store._lock, env.rt.store._connect() as conn:
        return bool(
            conn.execute("SELECT COUNT(*) FROM requirements WHERE id = ?", (req_id,)).fetchone()[0]
        )


def _run(env: _Env, requirement_ids: list[str], **extra: Any) -> dict[str, Any]:
    tool = next(t for t in build_requirement_tools(deps=env.deps()) if t.name == REQUIREMENT_DELETE_TOOL_NAME)
    return asyncio.run(tool.handler(RequirementDeleteInput(requirementIds=requirement_ids, **extra)))


def test_delete_removes_named_requirements_with_history_and_notifies_test_cases(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    keep = _create(env, "保留的需求")
    gone_a = _create(env, "重复需求 A")
    gone_b = _create(env, "重复需求 B")
    env.call("requirements/update", {"id": gone_a, "priority": "P0"})
    assert _history_count(env, gone_a) >= 1
    other = _create(env, "别的项目的需求", project_id="p-other")

    # 首尾空白与重复归一；不存在的 ID 与别的项目的 ID 都不处理。
    result = _run(env, [f" {gone_a} ", gone_b, gone_a, "ghost", other])

    assert result["ok"] is True
    assert [item["id"] for item in result["deleted"]] == [gone_a, gone_b]
    assert result["deleted"][0]["title"] == "重复需求 A"
    assert result["deleted"][0]["code"]
    assert result["deletedCount"] == 2
    assert result["missing"] == ["ghost", other]
    assert result["linkedCasesMarked"] == 2
    assert "不可恢复" in result["message"]

    # 落库口径与页面「删除需求」一致：条目连变更历史一并清掉，未点名的（含别的项目的）原样保留。
    assert _history_count(env, gone_a) == 0
    assert _history_count(env, gone_b) == 0
    assert not _exists(env, gone_a) and not _exists(env, gone_b)
    assert env.call("requirements/get", {"id": keep})["requirement"]["id"] == keep
    assert env.call("requirements/get", {"id": other}, project_id="p-other")["requirement"]["id"] == other

    # 调用序列与入参形状：核对 → 批量删除 → 通知测试用例（只带真正删掉的 ID）。
    assert env.actions() == [
        "requirements/coords",
        "requirements/batch",
        "cases/notify-requirement-change",
    ]
    assert env.calls[0][:2] == (REQ_PLUGIN_ID, "requirements/coords")
    assert env.calls[0][2] == {"requirementIds": [gone_a, gone_b, "ghost", other]}
    assert env.calls[1][:2] == (REQ_PLUGIN_ID, "requirements/batch")
    assert env.calls[1][2] == {"ids": [gone_a, gone_b], "batchAction": "delete"}
    assert env.calls[2][:2] == (TEST_CASES_PLUGIN_ID, "cases/notify-requirement-change")
    assert env.notified == [{"deleted": [gone_a, gone_b]}]

    # 重复清理（同一批再删一次）：全部已不存在，按未找到拒绝，不发任何写请求。
    env.calls.clear()
    again = _run(env, [gone_a, gone_b])
    assert again["ok"] is False
    assert again["code"] == "requirement_not_found"
    assert env.actions() == ["requirements/coords"]
    assert len(env.notified) == 1


def test_none_found_leaves_store_untouched(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    keep = _create(env, "保留的需求")

    result = _run(env, ["ghost-1", "ghost-2"])

    assert result["ok"] is False
    assert result["code"] == "requirement_not_found"
    assert "未找到对应的需求条目" in result["message"]
    assert env.actions() == ["requirements/coords"]
    assert env.call("requirements/get", {"id": keep})["requirement"]["id"] == keep


def test_blank_ids_rejected_before_any_dispatch(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    keep = _create(env, "保留的需求")

    result = _run(env, ["  ", ""])

    assert result == {"ok": False, "code": "invalid_input", "message": "requirementIds 不能全是空白 ID。"}
    assert env.calls == []
    assert env.call("requirements/get", {"id": keep})["requirement"]["id"] == keep


def test_notify_is_best_effort_and_never_sent_when_delete_fails(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    gone = _create(env, "需求 A")
    stays = _create(env, "需求 B")

    # 测试用例插件未启用：删除照常落库，只如实标注关联用例未打标。
    env.cases_available = False
    result = _run(env, [gone])
    assert result["ok"] is True
    assert result["deletedCount"] == 1
    assert result["linkedCasesMarked"] is None
    assert "未打删除标记" in result["message"]
    assert not _exists(env, gone)

    # 删除失败：错误原码透出、条目还在，且绝不通知测试用例（没删成就不能让关联用例显示「需求已删除」）。
    env.cases_available = True
    env.fail_batch = True
    failed = _run(env, [stays])
    assert failed == {"ok": False, "code": "store_busy", "message": "存储忙，请稍后重试。"}
    assert env.call("requirements/get", {"id": stays})["requirement"]["id"] == stays
    assert env.actions()[-2:] == ["requirements/coords", "requirements/batch"]
    assert env.notified == []


def test_threads_explicit_project_id_to_dispatch(tmp_path: Path) -> None:
    env = _Env(tmp_path)
    gone = _create(env, "需求 A")
    sink: list[str | None] = []
    tool = next(
        t for t in build_requirement_tools(deps=env.deps(resolve_sink=sink)) if t.name == REQUIREMENT_DELETE_TOOL_NAME
    )

    result = asyncio.run(tool.handler(RequirementDeleteInput(requirementIds=[gone], projectId="  p-9  ")))

    assert result["ok"] is True
    assert sink == ["p-9"]


def test_platform_mcp_channel_lists_gates_and_executes_delete_tool(tmp_path: Path) -> None:
    """端到端：外部 MCP 客户端 tools/list 看得到删除工具；默认策略拒绝，显式自动通过后真正删掉。"""
    env = _Env(tmp_path)
    keep = _create(env, "保留的需求")
    gone = _create(env, "经 MCP 删除的需求")
    rt = PlatformRuntime()
    app = create_app(rt)
    ensure_domain_plugin_tools_registered(
        invoke_plugin_action=env.invoke,  # type: ignore[arg-type]
        one_shot_factory=None,  # type: ignore[arg-type]
        resolve_project_context=lambda requested=None: ("t-1", "p-del", "删除工具项目"),
    )

    try:
        with AsgiTestClient(app) as client:
            regen = client.post("/api/v1/ai/mcp/platform/regenerate-token")
            assert regen.status_code == 200, regen.text
            headers = {"Authorization": f"Bearer {regen.json()['rawToken']}"}

            def rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                resp = client.post(
                    "/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 7, "method": method, "params": params}
                )
                assert resp.status_code == 200, resp.text
                return resp.json()

            # tools/list：MCP 客户端可见，入参是 1–100 个 ID 的数组。
            listed = {t["name"]: t for t in rpc("tools/list")["result"]["tools"]}
            assert REQUIREMENT_DELETE_TOOL_NAME in listed
            schema = listed[REQUIREMENT_DELETE_TOOL_NAME]["inputSchema"]["properties"]["requirementIds"]
            assert (schema["type"], schema["minItems"], schema["maxItems"]) == ("array", 1, 100)
            assert "不可恢复" in listed[REQUIREMENT_DELETE_TOOL_NAME]["description"]

            # 审批清单：需求管理分类下的高风险写工具，默认必经审批。
            catalog = client.get("/api/v1/ai/tool-approval-rules").json()
            row = next(i for i in catalog["builtinTools"] if i["name"] == REQUIREMENT_DELETE_TOOL_NAME)
            assert (row["category"], row["mode"], row["approval"], row["risk"]) == (
                "需求管理",
                "写",
                "always",
                "高风险",
            )

            call_args = {"name": REQUIREMENT_DELETE_TOOL_NAME, "arguments": {"requirementIds": [gone]}}

            # 默认策略：外部通道没有交互式审批，写工具 fail-closed，执行器未被触达。
            denied = rpc("tools/call", call_args)
            assert denied["result"]["isError"] is True
            assert "默认需要人工审批确认" in denied["result"]["content"][0]["text"]
            assert env.calls == []
            assert env.call("requirements/get", {"id": gone})["requirement"]["id"] == gone

            # 显式「自动通过」工具级规则是管理员的选择：真正执行并落库。
            ruled = client.put(
                "/api/v1/ai/tool-approval-rules",
                json={"rules": [{"tool": REQUIREMENT_DELETE_TOOL_NAME, "policy": "自动通过"}]},
            )
            assert ruled.status_code == 200, ruled.text
            done = rpc("tools/call", call_args)
            assert done["result"]["isError"] is False
            payload = json.loads(done["result"]["content"][0]["text"])
            assert payload["ok"] is True
            assert payload["deletedCount"] == 1
            assert payload["deleted"][0]["id"] == gone
            assert not _exists(env, gone)
            assert env.call("requirements/get", {"id": keep})["requirement"]["id"] == keep
            assert env.notified == [{"deleted": [gone]}]
    finally:
        unregister_domain_plugin_tools()
