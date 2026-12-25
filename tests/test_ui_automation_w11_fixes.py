"""W11 收尾切片（父任务 t-1184 · t-1197）UI 自动化与探索会话修复的回归测试。

覆盖本批修复的正反例：工具描述必须是 str（描述元组回归）、探索会话出网白名单
allowHosts 全链路下发与驱动侧网络层强制、探索会话「先校验后启动」的孤儿浏览器加固、
探页定位器「实测命中并标注命中数」口径与 css#id 优先级对齐（DK6mXB）、无图形环境两种
结局统一显式提示（29UoEm）。全程无真实浏览器、无真实网络。
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from test_domain_plugin_ai_tools import (
    UI_CASEGEN_BASE_INPUT,
    FakeInvoker,
    FakeOneShot,
    _run,
    default_results,
    make_deps,
)
from wharttest_ai.ui_automation_tools import (
    UI_CASE_GENERATE_TOOL_NAME,
    UiCaseGenerateInput,
    build_ui_automation_tools,
)
from wharttest_ai.ui_browser_session import (
    MAX_CONCURRENT_SESSIONS,
    MAX_SESSIONS_PER_USER,
    NODE_DRIVER_MJS,
    BrowserExploreSession,
    DomainActionError,
    NodeBrowserSessionManager,
    _normalize_allow_hosts,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "bundled-plugins" / "ui-automation" / "backend"


def _load_backend_modules() -> dict[str, Any]:
    """Isolated loader for ui-automation backend modules (same pattern as sibling tests)."""
    cache_key = "_wharttest_ui_automation_w11_fixes_loaded"
    cached = sys.modules.get(cache_key)
    if cached is not None:
        return cached  # type: ignore[return-value]
    prev_path = list(sys.path)
    saved: dict[str, Any] = {}
    names = ("redact", "outbound", "outbound_proxy", "store", "probe_page", "browser_engine", "ai_prompts")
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


# ---------------------------------------------------------------------------
# 1. 工具描述必须是 str（描述元组回归：审批清单 / 项目策略页曾显示 repr 乱码）
# ---------------------------------------------------------------------------


def test_builtin_tool_metadata_descriptions_are_str() -> None:
    """所有平台内置工具描述必须是 str：元组描述会让审批清单拿到 repr 乱码。"""
    from wharttest_ai.builtin_tools import list_builtin_tool_metadata

    items = list_builtin_tool_metadata()
    assert items, "内置工具元数据不应为空"
    for item in items:
        desc = item.get("description")
        assert isinstance(desc, str), f"{item.get('name')} 描述必须是 str，实为 {type(desc).__name__}"
        assert desc.strip(), f"{item.get('name')} 描述不能为空"


def test_ui_case_generate_description_is_plain_string() -> None:
    """wharttest__ui_case_generate 的描述必须是拼接后的完整字符串（曾经的行尾逗号把它变成了元组）。"""
    from wharttest_ai.ui_automation_tools import UI_AUTOMATION_TOOL_SPECS

    spec = next(s for s in UI_AUTOMATION_TOOL_SPECS if s["name"] == UI_CASE_GENERATE_TOOL_NAME)
    desc = spec["description"]
    assert isinstance(desc, str)
    assert "探真实页面" in desc and "写操作，默认需用户审批" in desc


# ---------------------------------------------------------------------------
# 2. 探索会话出网白名单：allowHosts 组装 + 驱动侧网络层强制
# ---------------------------------------------------------------------------


class _ScriptedLaunchGateway:
    """模拟节点侧到「守护进程启动就绪」为止：记录 fs.write 内容，config.json 写入即就绪。"""

    def __init__(self, tmp_path: Path, *, ready_ok: bool = True) -> None:
        self.workdir = str(tmp_path)
        self.written: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.killed: list[str] = []
        self._ready_ok = ready_ok
        self._close_event = asyncio.Event()

    async def call_node(
        self, node_id: str, method: str, params: dict[str, Any], *, tenant_id: str = "t-1", timeout: float = 30.0
    ) -> dict[str, Any]:
        _ = (node_id, tenant_id, timeout)
        if method == "fs.getcwd":
            return {"cwd": self.workdir}
        if method == "env.probe":
            return {"components": [{"name": "nodejs", "status": "ok", "path": "node"}], "browsers": []}
        if method == "fs.write":
            raw = base64.b64decode(params["contentB64"])
            self.written[params["path"]] = raw
            p = Path(params["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            if p.name == "config.json" and self._ready_ok:
                ready = {"ok": True, "url": "http://demo.local/login", "title": "登录", "alerts": [], "pageText": "", "elements": []}
                (p.parent / "ready.json").write_text(json.dumps(ready), encoding="utf-8")
            elif p.name == "cmd-close.json":
                (p.parent / "res-close.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
                self._close_event.set()
            return {"ok": True}
        if method == "fs.read":
            p = Path(params["path"])
            if not p.exists():
                raise FileNotFoundError(str(p))
            return {"contentB64": base64.b64encode(p.read_bytes()).decode("ascii")}
        if method == "fs.delete":
            self.deleted.append(str(params.get("path") or ""))
            return {"ok": True}
        if method == "exec.run":
            await self._close_event.wait()
            return {"exitCode": 0, "timedOut": False, "stdoutB64": "", "stderrB64": ""}
        if method == "exec.kill":
            self.killed.append(str(params.get("execId") or ""))
            self._close_event.set()
            return {"ok": True}
        raise RuntimeError(f"Unsupported method {method}")


def _open_kwargs(**over: Any) -> dict[str, Any]:
    kw: dict[str, Any] = dict(
        tenant_id="t-1",
        project_id="p-1",
        user_id="u-1",
        node_id="node-win",
        node_name="本地win",
        os_name="nt",
        environment={"id": "env-1", "name": "测试环境", "baseUrl": "http://demo.local"},
        start_url="",
        headless=True,
        capture_screenshot=False,
        allowed_targets=(),
        casegen_run_key="",
    )
    kw.update(over)
    return kw


def test_open_session_passes_normalized_allowhosts_to_driver(tmp_path: Path) -> None:
    """探索会话必须把项目出网白名单（规范化后）写进驱动 config.json，会话记录同样保留。"""
    gateway = _ScriptedLaunchGateway(tmp_path)
    manager = NodeBrowserSessionManager()
    session, _snap = _run(
        manager.open_session(
            node_gateway=gateway,
            **_open_kwargs(allowed_targets=("demo.local", "other.host")),
        )
    )
    config_path = next(p for p in gateway.written if p.endswith("config.json"))
    cfg = json.loads(gateway.written[config_path])
    assert cfg["allowHosts"] == ["demo.local", "other.host"]
    assert session.allow_hosts == ("demo.local", "other.host")
    # 收尾：关闭会话回收守护任务，不留悬挂协程。
    _run(
        manager.close_session(node_gateway=gateway, session_id=session.session_id, tenant_id="t-1", project_id="p-1", user_id="u-1")
    )


def test_allowhosts_normalization_drops_cidr_and_invalid_entries() -> None:
    """下发口径与托管 runner 同源：只带主机名 / IP 字面量（CIDR 与通配符条目丢弃——
    契约 ProjectOutboundPolicy 只允许 IP 字面量 / CIDR / 主机名精确匹配），小写、去尾点、去重。"""
    hosts = _normalize_allow_hosts(
        ("10.0.0.0/24", "Demo.Local.", "", "x" * 300, "127.0.0.1", "demo.local", "*.wild.card"),
    )
    assert hosts == ("demo.local", "127.0.0.1")


def test_explore_driver_enforces_allowhosts_at_network_layer() -> None:
    """驱动必须在网络层强制白名单：route 拦截 + WS 管控 + 元数据保护 + 空表 fail-closed，
    且路由守卫先于任何页面导航安装。"""
    assert "context.route(" in NODE_DRIVER_MJS
    assert "route.abort('blockedbyclient')" in NODE_DRIVER_MJS
    assert "routeWebSocket" in NODE_DRIVER_MJS
    assert "METADATA_HOSTS" in NODE_DRIVER_MJS
    assert "allowedHosts.size === 0" in NODE_DRIVER_MJS
    # baseUrl / startUrl 自身地址并入集合（空表兜底只剩被测系统自身这一档）。
    assert "for (const rawUrl of [baseUrl, startUrl])" in NODE_DRIVER_MJS
    guard_idx = NODE_DRIVER_MJS.index("context.route(")
    newpage_idx = NODE_DRIVER_MJS.index("activePage = await context.newPage()")
    assert guard_idx < newpage_idx


# ---------------------------------------------------------------------------
# 3. 孤儿浏览器加固：先校验后启动，拒绝路径绝不摘除 / 关不掉任何会话
# ---------------------------------------------------------------------------


async def _make_session(session_id: str, *, user_id: str, tmp_path: Path) -> BrowserExploreSession:
    done_task = asyncio.get_running_loop().create_task(asyncio.sleep(0))
    await done_task  # 守护任务立即完成：close/shutdown 路径不触碰跨循环任务
    return BrowserExploreSession(
        session_id=session_id,
        tenant_id="t-1",
        project_id="p-1",
        user_id=user_id,
        node_id="node-win",
        node_name="本地win",
        os_name="nt",
        environment_id="env-1",
        base_url="http://demo.local",
        headless=True,
        workdir=str(tmp_path),
        session_dir=str(tmp_path / session_id),
        node_exe="node",
        playwright_hint="",
        browser_exe="",
        allowed_targets=(),
        variables={},
        secrets=set(),
        exec_id="uiexplore-" + session_id,
        daemon_task=done_task,
        daemon_started_at=0.0,
    )


def test_global_cap_rejection_keeps_sessions_registered_and_closable(tmp_path: Path) -> None:
    """全局上限拒绝时，同用户待逐出会话必须仍注册在案、可正常关闭：
    绝不允许「先摘除再拒绝」留下注册表外无法关闭的孤儿浏览器。"""
    gateway = _ScriptedLaunchGateway(tmp_path, ready_ok=False)
    manager = NodeBrowserSessionManager()

    async def _scenario() -> None:
        for i in range(MAX_CONCURRENT_SESSIONS):  # 其他用户把注册表顶到超限（模拟历史并发开口的溢出状态）
            manager._sessions[f"uib-other{i}"] = await _make_session(f"uib-other{i}", user_id=f"u-other{i}", tmp_path=tmp_path)
        for i in range(MAX_SESSIONS_PER_USER):  # 本用户已有达到单用户上限的会话（触发逐出计划）
            manager._sessions[f"uib-mine{i}"] = await _make_session(f"uib-mine{i}", user_id="u-1", tmp_path=tmp_path)
        with pytest.raises(DomainActionError) as excinfo:
            await manager.open_session(node_gateway=gateway, **_open_kwargs())
        assert excinfo.value.code == "browser_busy"
        # 拒绝后本用户旧会话仍注册在案、可正常关闭
        assert {f"uib-mine{i}" for i in range(MAX_SESSIONS_PER_USER)} <= set(manager._sessions)
        closed = await manager.close_session(
            node_gateway=gateway, session_id="uib-mine0", tenant_id="t-1", project_id="p-1", user_id="u-1"
        )
        assert closed is not None and "uib-mine0" not in manager._sessions

    _run(_scenario())
    # 拒绝路径没有发生任何节点侧写 / 杀进程（校验先于一切启动动作）。
    assert gateway.killed == []
    assert not any(p.endswith("config.json") for p in gateway.written)


def test_invalid_url_rejection_happens_before_any_shutdown(tmp_path: Path) -> None:
    """startUrl 校验失败时必须先拒绝：旧会话既不摘除也不关闭（先校验后启动）。"""
    gateway = _ScriptedLaunchGateway(tmp_path)
    manager = NodeBrowserSessionManager()

    async def _scenario() -> None:
        for i in range(2):  # = 单用户上限，旧实现会先逐出关闭再走到 URL 校验
            manager._sessions[f"uib-mine{i}"] = await _make_session(f"uib-mine{i}", user_id="u-1", tmp_path=tmp_path)
        with pytest.raises(DomainActionError) as excinfo:
            await manager.open_session(
                node_gateway=gateway,
                **_open_kwargs(allowed_targets=("demo.local",), start_url="https://evil.example.com/"),
            )
        assert excinfo.value.code == "target_not_allowed"
        assert {"uib-mine0", "uib-mine1"} <= set(manager._sessions)
        assert gateway.killed == []
        assert not any(p.endswith("cmd-close.json") for p in gateway.written)

    _run(_scenario())


# ---------------------------------------------------------------------------
# 4. DK6mXB：定位器「实测命中并标注命中数」口径 + css#id 优先级与提示词同序
# ---------------------------------------------------------------------------


def test_probe_prompts_claim_measured_hits_with_counts() -> None:
    """提示词口径必须与实现一致：只说「实测命中 + 唯一命中优先 + 多命中标注」，
    绝不宣称「首位定位器已实测唯一命中」（实现会把多命中候选提为首位）。"""
    prompts = _load_backend_modules()["ai_prompts"]
    src = inspect.getsource(prompts)
    assert "唯一命中的页面元素" not in src
    assert "首位定位器已由 Playwright 实测唯一命中" not in src
    assert "实测命中" in src and "唯一命中的候选优先" in src
    section = prompts.probe_snapshot_section(
        {
            "url": "http://demo.local/",
            "title": "演示",
            "elements": [
                {
                    "name": "提交",
                    "tag": "button",
                    "locator": {"strategy": "css", "value": ".btn", "matchCount": 3},
                    "fallbacks": [{"strategy": "role", "value": "button:提交"}],
                }
            ],
        }
    )
    # 多命中候选必须标注真实命中数，唯一命中不打标。
    assert "css:.btn（实测命中3个元素）" in section
    assert "role:button:提交" in section
    assert "（实测命中1个元素）" not in section


def test_inspect_js_css_id_candidates_ranked_after_role_label_placeholder() -> None:
    """探页 JS 候选顺序必须与定位推荐提示词声明同序：testid > role > label/placeholder > 唯一 css（DK6mXB）。"""
    be = _load_backend_modules()["browser_engine"]
    js = be._INSPECT_JS
    testid_idx = js.index("strategy: 'testid'")
    role_idx = js.index("strategy: 'role'")
    placeholder_idx = js.index("strategy: 'placeholder'")
    stable_id_idx = js.index("isStableId(idAttr) && document.querySelectorAll")
    assert testid_idx < role_idx < stable_id_idx
    assert placeholder_idx < stable_id_idx


def test_locator_recommendation_prompt_priority_declaration_unchanged() -> None:
    """定位推荐提示词声明的优先级（testid > role > label/placeholder > 唯一 css > xpath）保持不变，
    漂移以实现侧 css#id 后移消除。"""
    prompts = _load_backend_modules()["ai_prompts"]
    prompt = prompts.build_locator_prompt(intent="提交按钮", dom_snapshot="<html></html>")
    text = str(prompt.get("systemPrompt") or "") + str(prompt.get("prompt") or "")
    assert "testid" in text and "唯一 css" in text


# ---------------------------------------------------------------------------
# 5. 29UoEm：无图形环境两种结局统一显式提示
# ---------------------------------------------------------------------------


def test_explore_driver_names_display_less_environment_before_launch() -> None:
    """驱动有头启动前必须自检图形环境并给出「无图形显示」可读原因（与基座引擎同口径）。"""
    guard_idx = NODE_DRIVER_MJS.index("没有图形显示")
    launch_idx = NODE_DRIVER_MJS.index("await pw.chromium.launch")
    assert guard_idx < launch_idx
    assert "WAYLAND_DISPLAY" in NODE_DRIVER_MJS


def test_casegen_probe_degrade_names_display_less_environment_explicitly() -> None:
    """探页在无图形环境失败降级时，必须在 warnings 里显式点名「没有图形显示」与改法
    （与 verify-cases 的显式失败同一口径，29UoEm）。"""
    invoker = FakeInvoker(default_results())
    invoker.set(
        "ai/probe-page",
        {
            "ok": False,
            "code": "browser_launch_failed",
            "message": "当前运行环境没有图形显示（DISPLAY / WAYLAND_DISPLAY 均未设置），无法以有头模式启动浏览器；请改用无头模式（headless）执行。",
        },
    )
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(
            UiCaseGenerateInput(goal="登录场景", headless=False, **UI_CASEGEN_BASE_INPUT)
        )
    )
    assert result["ok"] is True and result["probe"]["degraded"] is True
    assert any("降级为纯提示词生成" in w and "没有图形显示" in w for w in result["warnings"])
    assert any(
        "当前运行环境没有图形显示：有头模式（headless=false）无法打开真实页面" in w
        for w in result["warnings"]
    )


def test_casegen_probe_degrade_other_causes_do_not_get_display_hint() -> None:
    """非无图形原因的探页降级不得附带「无图形环境」提示（口径只对真实原因生效）。"""
    invoker = FakeInvoker(default_results())
    invoker.set("ai/probe-page", {"ok": False, "code": "node_offline", "message": "节点已离线"})
    deps = make_deps(invoker, FakeOneShot('{"cases":[{"name":"登录成功"}]}'))
    tools = {t.name: t for t in build_ui_automation_tools(deps=deps, default_project_version=lambda t, p: "pv-9")}
    result = _run(
        tools[UI_CASE_GENERATE_TOOL_NAME].handler(UiCaseGenerateInput(goal="登录场景", **UI_CASEGEN_BASE_INPUT))
    )
    assert result["ok"] is True
    assert not any("没有图形显示" in w for w in result["warnings"])
