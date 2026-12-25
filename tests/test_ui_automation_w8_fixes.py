"""W8 批次（父任务 t-1184 最后一批）UI 自动化后端修复的回归测试。

覆盖本批 8 条修复的反例与正例：探页节点记忆降级（J1dwnddM9L3r1BEU，动作语义见
test_ui_automation_probe_page 的同名用例）、POM 导出显式失败（J1dwnddM4M8siB24）、
verify-cases 原始下标 / 危险步骤护栏 / 墙钟预算与异步任务（J1dwnddM38SzBhif /
J1dwnddMVwn11XFR / J1dwnddM2WeBM4J5）、_fit_frame 裁剪 verification（J1dwnddM9WsmTgRT）、
repairFeedback / 步骤 no 安全 int（J1dwnddMFooANxAL）。全程无真实浏览器、无真实网络。
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation" / "backend"


def _load_modules() -> dict[str, Any]:
    """Load ui-automation backend modules under isolated aliases (same pattern as siblings)."""
    cache_key = "_wharttest_ui_automation_w8_fixes_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved: dict[str, Any] = {}
    names = (
        "redact",
        "outbound",
        "outbound_proxy",
        "store",
        "probe_page",
        "browser_engine",
        "ai_prompts",
        "script_export",
        "host_context",
        "worker",
    )
    for name in names:
        if name in sys.modules:
            saved[name] = sys.modules.pop(name)
    sys.path.insert(0, str(BACKEND_DIR))
    loaded: dict[str, Any] = {}
    try:
        for name in names:
            spec = importlib.util.spec_from_file_location(name, BACKEND_DIR / (name + ".py"))
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            loaded[name] = mod
    finally:
        sys.path[:] = prev_path
        for name in names:
            sys.modules.pop(name, None)
        sys.modules.update(saved)
    sys.modules[cache_key] = loaded
    return loaded


ENV = {
    "id": "env-1",
    "name": "Staging",
    "baseUrl": "http://127.0.0.1:8080",
    "variables": [],
}

HOST = {"tenantId": "t-1", "projectId": "p-ui", "userId": "u-1", "userDisplayName": "Alice"}
NODE = {"nodeId": "node-1", "name": "CI 测试机", "status": "online", "osName": "posix", "arch": "amd64"}


def _env_host(**extra: Any) -> dict[str, Any]:
    mods = _load_modules()
    return {
        **HOST,
        "environment": mods["host_context"].narrow_environment(dict(ENV)),
        "executionNode": dict(NODE),
        **extra,
    }


# ---------- J1dwnddMFooANxAL：repairFeedback / 步骤 no 的安全 int ----------


def test_safe_step_no_falls_back_on_junk_numbers() -> None:
    engine = _load_modules()["browser_engine"]
    assert engine.safe_step_no(3) == 3
    assert engine.safe_step_no("7") == 7
    assert engine.safe_step_no("第二") == 0
    assert engine.safe_step_no("2a") == 0
    assert engine.safe_step_no("", 4) == 4
    assert engine.safe_step_no(None, 5) == 5
    assert engine.safe_step_no(True, 6) == 6  # bool 不是合法步骤号


def test_repair_feedback_section_tolerates_non_numeric_counters() -> None:
    """repairFeedback 是不可信回传数据：非数字计数此前 int() 抛错，整个 prepare 动作 500。"""
    prompts = _load_modules()["ai_prompts"]
    section = prompts._repair_feedback_section(
        [
            {
                "name": "删除订单",
                "passedStepCount": "两",
                "failedStepNo": "3a",
                "failedAction": "click",
                "steps": [{"action": "click", "name": "点删除"}],
            }
        ]
    )
    assert "已实操通过前 0 步" in section
    assert "第 0 步" in section


def test_verify_case_step_no_junk_does_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    """引擎 _run_single_step 对非数字 no 回退而不是抛 ValueError（结果行可正常生成）。"""
    engine = _load_modules()["browser_engine"]
    outbound = _load_modules()["outbound"]

    class FakeLocator:
        def __init__(self) -> None:
            self.first = self

        def click(self, timeout: int = 0) -> None:
            return None

    class FakePage:
        url = ""

        def locator(self, _expr: str) -> FakeLocator:
            return FakeLocator()

    res = engine._run_single_step(
        FakePage(),
        {"id": "s1", "no": "第二", "name": "点击", "action": "click", "locator": {"strategy": "css", "value": "#b"}},
        base_url="",
        variables={},
        secrets=set(),
        element_map={},
        default_timeout_ms=1000,
        artifact_saver=lambda _raw: "",
        allowlist=outbound.parse_allowlist(["127.0.0.0/8"]),
    )
    assert res["no"] == 0, res


# ---------- J1dwnddMVwn11XFR：删除/提交类危险步骤护栏 ----------


def test_destructive_hint_classification_is_conservative() -> None:
    engine = _load_modules()["browser_engine"]
    def _step(name: str, value: str = "") -> dict[str, Any]:
        return {"no": 1, "action": "click", "name": name, "value": value, "locator": {"strategy": "css", "value": "#b"}}

    assert engine._step_is_destructive(_step("删除项目"))
    assert engine._step_is_destructive(_step("批量删除用户"))
    assert engine._step_is_destructive(_step("确认支付订单"))
    assert engine._step_is_destructive(_step("提交订单", "submit order"))
    # 普通表单「提交 / 保存 / 登录」绝不误拦（否则常规流程会被整体挡死）。
    assert not engine._step_is_destructive(_step("提交表单"))
    assert not engine._step_is_destructive(_step("保存设置"))
    assert not engine._step_is_destructive(_step("点击登录"))


def test_verify_cases_blocks_destructive_steps_without_confirm_and_reports_original_indexes(
    tmp_path: Path,
) -> None:
    """全被拦的轮次完全不启动 Playwright：护栏在浏览器启动前直接出 fail-closed 结果。"""
    engine = _load_modules()["browser_engine"]
    cases = [
        {
            "code": "UIC-1",
            "name": "删除项目",
            "steps": [
                {"no": 1, "action": "goto", "value": "/"},
                {"no": 2, "action": "click", "name": "删除项目", "locator": {"strategy": "css", "value": "#del"}},
            ],
        },
        {
            "code": "UIC-2",
            "name": "清空回收站",
            "steps": [{"no": 1, "action": "click", "name": "清空回收站", "locator": {"strategy": "css", "value": "#purge"}}],
        },
    ]
    res = engine.verify_cases_playwright(
        cases,
        environment=None,
        data_dir=tmp_path,
        indexes=[3, 7],
        confirm_destructive=False,
    )
    assert res["allPassed"] is False and res["passedCount"] == 0
    assert [r["index"] for r in res["results"]] == [3, 7]
    assert all(r["verified"] is False and r["status"] == "failed" for r in res["results"])
    assert all(r.get("destructiveBlocked") is True for r in res["results"])
    assert "删除/提交类危险步骤" in res["results"][0]["error"]
    assert res["destructiveConfirmed"] is False
    # 用例没有可执行步骤同样在护栏层收口（不启动浏览器）。
    empty = engine.verify_cases_playwright(
        [{"code": "UIC-3", "name": "空用例", "steps": []}],
        environment=None,
        data_dir=tmp_path,
        indexes=[9],
    )
    assert empty["results"][0]["index"] == 9
    assert "用例不包含任何可执行步骤" in empty["results"][0]["error"]


# ---------- J1dwnddM38SzBhif + J1dwnddM2WeBM4J5：verify-cases 下标 / 预算 / 异步任务 ----------


def test_verify_time_budget_env_is_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _load_modules()["worker"]
    monkeypatch.delenv(worker.VERIFY_TIME_BUDGET_ENV, raising=False)
    assert worker.verify_time_budget_seconds() == 60.0
    monkeypatch.setenv(worker.VERIFY_TIME_BUDGET_ENV, "5")
    assert worker.verify_time_budget_seconds() == 10.0
    monkeypatch.setenv(worker.VERIFY_TIME_BUDGET_ENV, "300")
    # 无论如何不得调回「可能超过 T1 90s 上限」的区间。
    assert worker.verify_time_budget_seconds() == 75.0
    monkeypatch.setenv(worker.VERIFY_TIME_BUDGET_ENV, "not-a-number")
    assert worker.verify_time_budget_seconds() == 60.0


def _fake_verifier_capture(seen: list[dict[str, Any]]):
    def _verifier(cases: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append({"cases": cases, **kwargs})
        return {
            "allPassed": True,
            "passedCount": len(cases),
            "failedCount": 0,
            "results": [
                {"index": idx, "name": c.get("name", ""), "verified": True, "status": "passed"}
                for idx, c in zip(kwargs.get("indexes") or range(len(cases)), cases, strict=False)
            ],
        }

    return _verifier


def test_ai_verify_cases_passes_original_indexes_and_guard_flags(tmp_path: Path) -> None:
    """worker 先过滤非 dict 项后必须按原始 candidate_items 下标回传（J1dwnddM38SzBhif）。"""
    mods = _load_modules()
    seen: list[dict[str, Any]] = []
    st = mods["store"].UiAutomationStore(tmp_path / "ua.sqlite3")
    rt = mods["worker"].UiAutomationRuntime(st, case_verifier=_fake_verifier_capture(seen))
    items: list[Any] = [
        {"name": "登录", "steps": [{"action": "goto", "value": "/login"}]},
        "not-a-dict",
        {"name": "登出", "steps": [{"action": "click", "name": "退出登录", "locator": {"strategy": "css", "value": "#out"}}]},
    ]
    res = rt.handle_invoke(
        "ai/verify-cases",
        {
            "_host": _env_host(),
            "items": items,
            "nodeId": "node-1",
            "environmentId": "env-1",
            "confirmDestructive": True,
        },
    )
    assert res["ok"] is True, res
    assert seen[0]["indexes"] == [0, 2]
    assert seen[0]["confirm_destructive"] is True
    assert seen[0]["time_budget_seconds"] == pytest.approx(60.0)
    assert res["timeBudgetSeconds"] == pytest.approx(60.0)


def test_ai_verify_cases_async_job_roundtrip_and_scope_isolation(tmp_path: Path) -> None:
    """async=true 走 verifyJob 立即回执 + ai/verify-status 轮询；跨项目查不到（不泄露存在性）。"""
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua.sqlite3")
    rt = mods["worker"].UiAutomationRuntime(st, case_verifier=_fake_verifier_capture([]))
    items = [{"name": "登录", "steps": [{"action": "goto", "value": "/login"}]}]
    receipt = rt.handle_invoke(
        "ai/verify-cases",
        {
            "_host": _env_host(),
            "items": items,
            "nodeId": "node-1",
            "environmentId": "env-1",
            "async": True,
        },
    )
    assert receipt["ok"] is True, receipt
    job = receipt["verifyJob"]
    assert job["status"] == "running" and job["itemCount"] == 1
    assert job["pollAction"] == "ai/verify-status"
    assert job["timeBudgetSeconds"] == pytest.approx(300.0)
    deadline = time.monotonic() + 10.0
    status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = rt.handle_invoke(
            "ai/verify-status", {"_host": _env_host(), "verifyJobId": job["verifyJobId"]},
        )
        if status.get("verifyJob", {}).get("status") != "running":
            break
        time.sleep(0.02)
    assert status["verifyJob"]["status"] == "done", status
    assert status["verification"]["passedCount"] == 1
    # 跨项目 / 跨租户取不到：verify_job_not_found（不泄露存在性）。
    other = rt.handle_invoke(
        "ai/verify-status",
        {"_host": {**HOST, "projectId": "p-other"}, "verifyJobId": job["verifyJobId"]},
    )
    assert other["ok"] is False and other["code"] == "verify_job_not_found"
    missing = rt.handle_invoke(
        "ai/verify-status", {"_host": _env_host(), "verifyJobId": "vfy-none"},
    )
    assert missing["ok"] is False and missing["code"] == "verify_job_not_found"
    # 动作已登记到 worker 注册表（清单权限由 manifest 测试口径对齐 plugin.data.write）。
    assert "ai/verify-status" in mods["worker"]._HANDLERS


# ---------- J1dwnddM9WsmTgRT：_fit_frame 裁剪 verification 载荷 ----------


def test_fit_frame_shrinks_verification_snapshot_instead_of_failing() -> None:
    worker = _load_modules()["worker"]
    element = {
        "name": "删除按钮" * 80,
        "tag": "button",
        "locator": {"strategy": "css", "value": "#del" + "x" * 3000},
        "fallbacks": [{"strategy": "text", "value": "删" * 3000}],
        "description": "d" * 3000,
    }
    huge = {
        "verification": {
            "allPassed": False,
            "results": [
                {
                    "index": i,
                    "name": "删除订单",
                    "verified": False,
                    "status": "failed",
                    "pageSnapshot": {
                        "url": "http://127.0.0.1:8080/orders",
                        "title": "订单列表" * 500,
                        "elements": [dict(element) for _ in range(25)],
                    },
                }
                for i in range(10)
            ],
        },
    }
    assert worker._frame_size({"ok": True, **huge}) > worker.MAX_FRAME_BYTES
    framed = worker._fit_frame(huge)
    assert framed.get("truncated") is True
    assert worker._frame_size(framed) <= worker.MAX_FRAME_BYTES
    # 结果行与 verification 结构必须仍在（调用方按 results 回读），只是快照被裁剪。
    assert len(framed["verification"]["results"]) == 10
    snap = framed["verification"]["results"][0]["pageSnapshot"]
    assert len(snap["elements"]) <= 12
    assert len(json.dumps(snap, ensure_ascii=False)) < 20_000


# ---------- J1dwnddM4M8siB24：POM 存量步骤导出显式失败 ----------


def test_pom_export_emits_loud_failure_and_warnings(tmp_path: Path) -> None:
    mods = _load_modules()
    export_mod = mods["script_export"]
    env = {"baseUrl": "http://app.test", "variables": []}
    cases = [
        {
            "id": "c1",
            "code": "UIC-1",
            "name": "删除项目",
            "steps": [
                {"no": 1, "action": "goto", "value": "/"},
                {
                    "no": 2,
                    "action": "click",
                    "name": "点击删除",
                    "pageId": "pg-old",
                    "elementId": "el-gone",
                },
            ],
        }
    ]
    filename, code = export_mod.generate_playwright_script(cases, environment=env, element_map={})
    # 静默注释降级被替换成显式失败：导出脚本跑起来一定在缺失步骤上报错，绝不会悄悄少执行一步。
    assert "# Unbound step" not in code
    assert "raise AssertionError" in code
    assert "元素库条目 pg-old:el-gone 已不存在" in code
    compile(code, filename, "exec")
    warnings = export_mod.pom_export_warnings(cases, {})
    assert warnings == [
        {
            "caseCode": "UIC-1",
            "caseName": "删除项目",
            "stepNo": 2,
            "stepName": "点击删除",
            "elementRef": "pg-old:el-gone",
        }
    ]
    # 带内联定位器的步骤不受影响；元素映射还在的场景也不告警。
    assert export_mod.pom_export_warnings(
        [{"id": "c2", "code": "UIC-2", "name": "n", "steps": [
            {"no": 1, "action": "click", "pageId": "pg-old", "elementId": "el-gone",
             "locator": {"strategy": "css", "value": "#ok"}}]}], {},
    ) == []


def test_worker_script_preview_and_zip_report_pom_warnings(tmp_path: Path) -> None:
    mods = _load_modules()
    st = mods["store"].UiAutomationStore(tmp_path / "ua.sqlite3")
    rt = mods["worker"].UiAutomationRuntime(st)
    host = _env_host()
    created = rt.handle_invoke(
        "cases/create",
        {
            "_host": host,
            "projectVersionId": "v-1",
            "name": "存量 POM 用例",
            "steps": [
                {"no": 1, "action": "goto", "value": "/"},
                {"no": 2, "action": "click", "name": "点击删除", "pageId": "pg-old", "elementId": "el-gone"},
            ],
        },
    )
    assert created["ok"] is True, created
    preview = rt.handle_invoke(
        "exports/script-preview",
        {"_host": host, "caseIds": [created["item"]["id"]], "environmentId": "env-1", "projectVersionId": "v-1"},
    )
    assert preview["ok"] is True, preview
    assert preview["warnings"] and preview["warnings"][0]["elementRef"] == "pg-old:el-gone"
    assert "raise AssertionError" in preview["code"]


# ---------- J1dwnddMVzkii3q2 + J1dwnddM2uDSTswy：节点步进 runner 出网管控与探测缓存 ----------


def test_steps_runner_enforces_allowlist_on_every_request() -> None:
    """出网白名单在网络层强制：不再是 document-only；空白名单不再 fail-open。"""
    from wharttest_server.runtime.ui_steps_node_runner import NODE_STEPS_RUNNER_MJS

    # 每个请求（xhr/fetch/子资源/重定向每一跳）都过同一份 isHostAllowed 判定。
    assert "resourceType() === 'document'" not in NODE_STEPS_RUNNER_MJS
    assert "context.route('**/*'" in NODE_STEPS_RUNNER_MJS
    assert "if (!isHostAllowed(route.request().url()).ok)" in NODE_STEPS_RUNNER_MJS
    # WebSocket 握手同样管控（playwright>=1.48 routeWebSocket，可用时 fail-closed）。
    assert "routeWebSocket" in NODE_STEPS_RUNNER_MJS
    assert "connectToServer" in NODE_STEPS_RUNNER_MJS
    # 空白名单只剩「仅被测系统地址」这一档（baseUrl 启动期无条件并入），不再放行任意主机。
    assert "if (bh) allowedHosts.add(bh);" in NODE_STEPS_RUNNER_MJS
    assert "fail-closed 全部拒绝" in NODE_STEPS_RUNNER_MJS


def test_playwright_probe_cache_has_ttl_and_can_be_invalidated(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import wharttest_server.runtime.ui_steps_node_runner as runner_mod

    runner_mod._PLAYWRIGHT_PROBE_CACHE.clear()
    node = {"envReport": {"components": [
        {"name": "nodejs", "status": "ok", "path": "/usr/bin/node"},
        {"name": "playwright", "status": "ok", "path": "/opt/pw"},
    ], "browsers": []}}

    class FakeGateway:
        def __init__(self) -> None:
            self.probes = 0

        async def call_node(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            self.probes += 1
            return node["envReport"]

    class FakeRt:
        node_gateway = FakeGateway()

    rt = FakeRt()
    import asyncio

    async def _probe(node_arg: Any) -> Any:
        return await runner_mod.probe_node_playwright_runtime(
            rt, node=node_arg, node_id="n-1", tenant_id="t-1"
        )

    first = asyncio.run(_probe(node))
    second = asyncio.run(_probe(None))
    assert first.available and second.available
    assert rt.node_gateway.probes == 0  # TTL 内命中缓存，零额外 RPC
    # 失效后重新探测（托管 runner 环境损坏 → 回落旧 CLI 的通道）。
    runner_mod.invalidate_node_playwright_runtime("t-1", "n-1")
    third = asyncio.run(_probe(None))
    assert third.available
    assert rt.node_gateway.probes == 1
    # TTL 过期同样重探。
    key = ("t-1", "n-1")
    cached_runtime, cached_at = runner_mod._PLAYWRIGHT_PROBE_CACHE[key]
    runner_mod._PLAYWRIGHT_PROBE_CACHE[key] = (cached_runtime, cached_at - runner_mod.PLAYWRIGHT_PROBE_CACHE_TTL_SECONDS - 1)
    fourth = asyncio.run(_probe(None))
    assert fourth.available
    assert rt.node_gateway.probes == 2
    runner_mod._PLAYWRIGHT_PROBE_CACHE.clear()


def test_managed_runner_crash_invalidates_runtime_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """托管 runner 连步骤都没跑起来（无 out 记录）→ 探测缓存立即失效，下一条用例重探。"""
    import wharttest_server.runtime.plugin_host_nodes as host_nodes
    import wharttest_server.runtime.ui_steps_node_runner as runner_mod

    runner_mod._PLAYWRIGHT_PROBE_CACHE.clear()

    class FakeGateway:
        async def call_node(self, _node_id: str, method: str, _params: dict[str, Any], **_k: Any) -> dict[str, Any]:
            # fs.getcwd / exec.run / fs.read：托管 runner 崩溃路径按桥侧口径返回失败形状。
            if method == "fs.getcwd":
                return {"cwd": str(tmp_path)}
            if method == "exec.run":
                return {"exitCode": 1, "timedOut": False, "stdoutB64": "", "stderrB64": ""}
            if method == "fs.read":
                raise host_nodes.ServiceError("node_exec_failed", "out.json 不存在")
            return {}

        async def find_node_async(self, _node_id: str, **_k: Any) -> dict[str, Any] | None:
            return {"nodeId": "n-1", "name": "CI", "status": "online", "scope": "public"}

    class FakeRt:
        node_gateway = FakeGateway()

        def allowed(self, _point: str) -> bool:
            return True

    rt = FakeRt()
    manifest = type("M", (), {"capabilities": ["node:read", "node:exec"], "client": type("C", (), {"scope": "project"})()})()
    case = {
        "caseId": "c-1",
        "kind": "steps",
        "url": "http://127.0.0.1:8080/",
        "stepsSpec": {"steps": [{"no": 1, "action": "goto", "value": "/"}]},
    }
    runner_mod._PLAYWRIGHT_PROBE_CACHE.clear()
    result = host_nodes.run_node_ui_case(
        rt, manifest=manifest, node_id="n-1", tenant_id="t-1", user_id="u-1",
        run_id="r-1", case=case, allow_hosts=("127.0.0.1",),
    )
    import asyncio

    managed = asyncio.run(result)
    assert managed["ok"] is False
    # 崩溃形态（非零退出且无 out 记录 / 步骤行）：缓存被失效——下一条用例重新探测，
    # 探不到即按既有口径回落旧 whart-ui steps CLI。
    assert ("t-1", "n-1") not in runner_mod._PLAYWRIGHT_PROBE_CACHE
    runner_mod._PLAYWRIGHT_PROBE_CACHE.clear()
