"""浏览器探索快照上下文剪枝、紧凑序列化与同构长表折叠测试。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from agentscope.message import AssistantMsg, Base64Source, DataBlock, TextBlock, ToolResultBlock
from pydantic import BaseModel
from wharttest_ai.browser_context_pruning import (
    BrowserSnapshotPruningMiddleware,
    compact_latest_snapshot,
    format_compact_elements,
    prune_historical_snapshot,
)
from wharttest_ai.runtime import DefaultAgentScopeRunner
from wharttest_ai.tools import McpToolBus, ToolDefinition
from wharttest_ai.ui_browser_session import NodeBrowserSessionManager
from wharttest_contracts import CreateSessionInput, TurnInput


def test_format_compact_elements_groups_overlay_and_omits_locators() -> None:
    elements = [
        {
            "ref": "e1",
            "tag": "button",
            "role": "button",
            "name": "确定删除",
            "inOverlay": True,
            "locator": {"strategy": "css", "value": "div.el-dialog > div.footer > button.primary"},
            "matchCount": 1,
        },
        {
            "ref": "e2",
            "tag": "input",
            "type": "email",
            "name": "邮箱",
            "placeholder": "请输入邮箱",
            "locator": {"strategy": "css", "value": "#loginEmail"},
            "matchCount": 1,
        },
    ]
    text = format_compact_elements(elements)
    assert "顶层弹窗/抽屉元素" in text
    assert '[e1] <button overlay> "确定删除"' in text
    assert '[e2] <input type=email> "邮箱" placeholder="请输入邮箱"' in text
    assert "div.el-dialog" not in text
    assert "#loginEmail" not in text


def test_prune_messages_folds_older_snapshots_compacts_latest_and_preserves_network() -> None:
    mw = BrowserSnapshotPruningMiddleware(keep_latest=1)
    old_snap = {
        "ok": True,
        "exploreSessionId": "bs-1",
        "url": "https://sut.test/login",
        "title": "登录",
        "pageText": "OLD_LOGIN_PAGE_TEXT_SHOULD_BE_PRUNED",
        "elementCount": 1,
        "elements": [
            {"ref": "e1", "tag": "input", "name": "旧输入框", "locator": {"strategy": "css", "value": "#old"}}
        ],
        "recordedStepIndex": 1,
        "capturedApiCount": 2,
        "networkRequests": [
            {"method": "POST", "path": "/api/login", "status": 200, "responseBodyPreview": '{"big":"payload"}'}
        ],
    }
    net_result = {
        "ok": True,
        "capturedApiCount": 2,
        "capturedApis": [{"method": "POST", "path": "/api/login"}],
    }
    latest_snap = {
        "ok": True,
        "exploreSessionId": "bs-1",
        "url": "https://sut.test/files",
        "title": "我的文件",
        "pageText": "LATEST_FILES_PAGE_TEXT",
        "elementCount": 2,
        "elements": [
            {"ref": "e1", "tag": "button", "name": "上传", "locator": {"strategy": "css", "value": "#uploadBtn"}},
            {"ref": "e2", "tag": "button", "name": "删除", "locator": {"strategy": "css", "value": "#delBtn"}},
        ],
        "recordedStepIndex": 2,
        "capturedApiCount": 5,
    }

    msgs = [
        AssistantMsg(
            name="assistant",
            content=[
                ToolResultBlock(
                    id="c1",
                    name="wharttest__ui_browser_open",
                    output=[
                        TextBlock(text=json.dumps(old_snap, ensure_ascii=False)),
                        DataBlock(source=Base64Source(media_type="image/jpeg", data="OLD_IMG_B64")),
                    ],
                ),
            ],
        ),
        AssistantMsg(
            name="assistant",
            content=[
                ToolResultBlock(
                    id="c2",
                    name="wharttest__ui_browser_step",
                    output=[TextBlock(text=json.dumps(net_result, ensure_ascii=False))],
                ),
            ],
        ),
        AssistantMsg(
            name="assistant",
            content=[
                ToolResultBlock(
                    id="c3",
                    name="wharttest__ui_browser_step",
                    output=[
                        TextBlock(text=json.dumps(latest_snap, ensure_ascii=False)),
                        DataBlock(source=Base64Source(media_type="image/jpeg", data="LATEST_IMG_B64")),
                    ],
                ),
            ],
        ),
    ]

    pruned = mw.prune_messages(msgs)

    # 1. 旧快照被折叠：elements、pageText、历史截图均已清除，动作与接口路径保留
    blk1 = pruned[0].content[0]
    assert isinstance(blk1, ToolResultBlock)
    assert len(blk1.output) == 1  # DataBlock 历史截图已剔除
    p1 = json.loads(blk1.output[0].text)
    assert "elements" not in p1 and "pageText" not in p1
    assert "OLD_LOGIN_PAGE_TEXT" not in blk1.output[0].text
    assert p1["url"] == "https://sut.test/login"
    assert p1["networkRequests"] == [{"method": "POST", "path": "/api/login", "status": 200}]
    assert "prunedNote" in p1

    # 2. action='network' 的 capturedApis 完整保留不被剪枝
    blk2 = pruned[1].content[0]
    assert isinstance(blk2, ToolResultBlock)
    p2 = json.loads(blk2.output[0].text)
    assert p2["capturedApis"] == [{"method": "POST", "path": "/api/login"}]

    # 3. 最新快照保留完整语义与截图，并转为紧凑格式（无冗余 locator）
    blk3 = pruned[2].content[0]
    assert isinstance(blk3, ToolResultBlock)
    assert len(blk3.output) == 2  # 最新截图保留
    p3 = json.loads(blk3.output[0].text)
    assert "elements" not in p3
    assert '[e1] <button> "上传"' in p3["elementsCompact"]
    assert '[e2] <button> "删除"' in p3["elementsCompact"]
    assert "#uploadBtn" not in p3["elementsCompact"]
    assert p3["pageText"] == "LATEST_FILES_PAGE_TEXT"

    # 4. 不修改原始 messages
    orig_blk1 = msgs[0].content[0]
    assert isinstance(orig_blk1, ToolResultBlock)
    assert len(orig_blk1.output) == 2
    assert "OLD_LOGIN_PAGE_TEXT" in orig_blk1.output[0].text
    assert compact_latest_snapshot({"ok": True}) == {"ok": True}
    assert prune_historical_snapshot({"ok": True})["ok"] is True


@pytest.mark.asyncio
async def test_browser_pruning_middleware_runs_in_agentscope_turn() -> None:
    class _OpenIn(BaseModel):
        startUrl: str = "https://sut.test"

    class _StepIn(BaseModel):
        exploreSessionId: str = "bs-1"
        action: str = "click"

    bus = McpToolBus()
    bus.register(
        ToolDefinition(
            name="wharttest__ui_browser_open",
            domain="ui_browser",
            action="open",
            description="open",
            input_model=_OpenIn,
            handler=lambda _p: {
                "ok": True,
                "exploreSessionId": "bs-1",
                "url": "https://sut.test/p1",
                "pageText": "UNIQUE_OLD_SNAPSHOT_MARKER",
                "elementCount": 1,
                "elements": [
                    {"ref": "e1", "tag": "button", "name": "去下一页", "locator": {"strategy": "css", "value": "#oldCssPath"}}
                ],
            },
            approval="never",
            mode="写",
        )
    )
    bus.register(
        ToolDefinition(
            name="wharttest__ui_browser_step",
            domain="ui_browser",
            action="step",
            description="step",
            input_model=_StepIn,
            handler=lambda _p: {
                "ok": True,
                "exploreSessionId": "bs-1",
                "url": "https://sut.test/p2",
                "pageText": "UNIQUE_LATEST_SNAPSHOT_MARKER",
                "elementCount": 1,
                "elements": [
                    {"ref": "e9", "tag": "button", "name": "提交表单", "locator": {"strategy": "css", "value": "#latestCssPath"}}
                ],
            },
            approval="never",
            mode="写",
        )
    )

    seen_bodies: list[str] = []
    calls = 0

    async def _llm_handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_bodies.append(request.content.decode("utf-8"))
        if calls == 1:
            msg: dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc1",
                        "type": "function",
                        "function": {"name": "wharttest__ui_browser_open", "arguments": "{}"},
                    }
                ],
            }
            finish = "tool_calls"
        elif calls == 2:
            msg = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "tc2",
                        "type": "function",
                        "function": {"name": "wharttest__ui_browser_step", "arguments": "{}"},
                    }
                ],
            }
            finish = "tool_calls"
        else:
            msg = {"role": "assistant", "content": "已看到最新页面并完成操作。"}
            finish = "stop"
        return httpx.Response(
            200,
            json={
                "id": f"cmpl-{calls}",
                "object": "chat.completion",
                "model": "mock-m",
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    runner = DefaultAgentScopeRunner(
        tool_bus=bus,
        http_client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(_llm_handler)),
    )
    session = await runner.create_session(
        CreateSessionInput(
            tenant_id="t-1",
            project_id="p-1",
            preset_id="platform-assistant",
            model_profile="mock-m",
            metadata={
                "modelConfig": {
                    "id": "mock-m",
                    "modelId": "mock-m",
                    "name": "mock-m",
                    "provider": "openai",
                    "baseUrl": "https://mock.llm.local/v1",
                    "apiKey": "sk-mock",
                    "supportsTools": True,
                    "stream": False,
                },
                "stream": False,
                "approvalPolicy": "全部自动通过",
            },
        )
    )
    try:
        _ = [evt async for evt in session.run_turn(TurnInput(prompt="探索两步"))]
    finally:
        await session.close()

    assert calls == 3
    # 第 3 次请求模型时：第 1 步旧快照已被折叠，第 2 步最新快照已紧凑序列化且不含冗余 CSS locator
    req3 = seen_bodies[2]
    assert "UNIQUE_OLD_SNAPSHOT_MARKER" not in req3
    assert "#oldCssPath" not in req3
    assert "prunedNote" in req3
    assert "UNIQUE_LATEST_SNAPSHOT_MARKER" in req3
    assert "elementsCompact" in req3
    assert "#latestCssPath" not in req3


def test_sanitize_snapshot_preserves_collapsed_row_groups() -> None:
    mgr = NodeBrowserSessionManager()
    snap = mgr._sanitize_snapshot(
        {
            "url": "https://sut.test/list",
            "elements": [{"ref": "e1", "tag": "button", "name": "新增"}],
            "collapsedRowGroups": [{"container": "tbody", "shownRows": 8, "collapsedRows": 492}],
        },
        set(),
    )
    assert snap["collapsedRowGroups"] == [{"container": "tbody", "shownRows": 8, "collapsedRows": 492}]


@pytest.mark.asyncio
async def test_batch_micro_steps_records_succeeded_and_stops_on_fail() -> None:
    import asyncio
    import base64

    from wharttest_ai.ui_browser_session import (
        MAX_CONCURRENT_SESSIONS,
        MAX_SESSIONS_PER_USER,
        BrowserExploreSession,
    )
    from wharttest_ai.ui_browser_tools import UiBrowserOpenInput, UiBrowserStepInput

    assert MAX_CONCURRENT_SESSIONS >= 16
    assert MAX_SESSIONS_PER_USER >= 6
    assert UiBrowserOpenInput(reuseAuthFromSessionId="bs-src").reuseAuthFromSessionId == "bs-src"
    parsed_batch = UiBrowserStepInput(
        exploreSessionId="bs-1",
        steps=[
            {"action": "fill", "ref": "e1", "value": "alice"},
            {"action": "click", "ref": "e2"},
        ],
    )
    assert parsed_batch.action is None and len(parsed_batch.steps or []) == 2

    class _StubNodeGateway:
        def __init__(self, responses: list[dict[str, Any]]) -> None:
            self._responses = list(responses)
            self.written: dict[str, bytes] = {}

        async def call_node(
            self,
            node_id: str,
            method: str,
            params: dict[str, Any],
            *,
            tenant_id: str,
            timeout: float = 30.0,
        ) -> dict[str, Any]:
            _ = (node_id, tenant_id, timeout)
            if method == "fs.write":
                path = str(params["path"])
                raw = base64.b64decode(params["contentB64"])
                self.written[path] = raw
                if "cmd-" in path and self._responses:
                    res_path = path.replace("cmd-", "res-")
                    self.written[res_path] = json.dumps(self._responses.pop(0), ensure_ascii=False).encode("utf-8")
                return {"ok": True}
            if method == "fs.read":
                path = str(params["path"])
                if path not in self.written:
                    raise RuntimeError("not found")
                return {"contentB64": base64.b64encode(self.written[path]).decode("ascii")}
            if method == "fs.delete":
                self.written.pop(str(params.get("path") or ""), None)
                return {"ok": True}
            return {"ok": True}

    never_done = asyncio.create_task(asyncio.sleep(60))
    try:
        session = BrowserExploreSession(
            session_id="bs-batch",
            tenant_id="t-1",
            project_id="p-1",
            user_id="u-1",
            node_id="n-1",
            node_name="node-1",
            os_name="linux",
            environment_id="env-1",
            base_url="https://sut.test",
            headless=True,
            workdir="/tmp/work",
            session_dir="/tmp/work/.wharttest-explore/bs-batch",
            node_exe="node",
            playwright_hint="",
            browser_exe="",
            allowed_targets=("sut.test",),
            allow_hosts=("sut.test",),
            variables={},
            secrets=set(),
            exec_id="ex-1",
            daemon_task=never_done,
            daemon_started_at=9e12,
            last_elements=[
                {"ref": "e1", "tag": "input", "name": "账号", "locator": {"strategy": "css", "value": "#user"}},
                {"ref": "e2", "tag": "input", "name": "密码", "locator": {"strategy": "css", "value": "#pass"}},
                {"ref": "e3", "tag": "button", "name": "登录", "locator": {"strategy": "css", "value": "#submit"}},
            ],
            recorded_steps=[
                {"stepIndex": 1, "action": "goto", "name": "打开", "value": "/", "locator": {"strategy": "css", "value": ""}}
            ],
        )
        gw = _StubNodeGateway(
            [
                {
                    "ok": True,
                    "url": "https://sut.test/home",
                    "title": "首页",
                    "elements": [{"ref": "e1", "tag": "button", "name": "新增", "locator": {"strategy": "css", "value": "#add"}}],
                    "batchResults": [
                        {"index": 0, "ok": True, "action": "fill"},
                        {"index": 1, "ok": True, "action": "fill"},
                        {"index": 2, "ok": True, "action": "click"},
                    ],
                    "networkRequests": [{"method": "POST", "path": "/api/login", "status": 200}],
                },
                {
                    "ok": False,
                    "error": "批量步骤第 2 步（click）失败：element detached",
                    "stoppedAtIndex": 1,
                    "url": "https://sut.test/home",
                    "title": "首页",
                    "elements": [],
                    "batchResults": [
                        {"index": 0, "ok": True, "action": "click"},
                        {"index": 1, "ok": False, "action": "click", "error": "element detached"},
                    ],
                },
            ]
        )
        mgr = NodeBrowserSessionManager()

        # 1. 全部成功：一次往返记录 3 步并抓包
        res1 = await mgr.execute_batch_steps(
            node_gateway=gw,
            session=session,
            steps=[
                {"action": "fill", "ref": "e1", "value": "alice", "name": "填账号"},
                {"action": "fill", "ref": "e2", "value": "pwd", "name": "填密码"},
                {"action": "click", "ref": "e3", "name": "点登录"},
            ],
        )
        assert res1["ok"] is True
        assert res1["batchMode"] is True
        assert res1["executedCount"] == 3 and res1["totalCount"] == 3
        assert res1["recordedStepIndices"] == [2, 3, 4]
        assert len(session.recorded_steps) == 4
        assert ("POST", "/api/login") in session.captured_apis

        # 2. 中途失败：只记录成功的前 1 步，stoppedAtIndex == 1
        res2 = await mgr.execute_batch_steps(
            node_gateway=gw,
            session=session,
            steps=[
                {"action": "click", "ref": "e1", "name": "点新增"},
                {"action": "click", "locator": {"strategy": "css", "value": "#missing"}, "name": "点不存在"},
            ],
        )
        assert res2["ok"] is False
        assert res2["executedCount"] == 1
        assert res2["stoppedAtIndex"] == 1
        assert res2["recordedStepIndices"] == [5]
        assert len(session.recorded_steps) == 5

        # 3. 导出登录态命令（reuseAuthFromSessionId 底层通道）
        gw_auth = _StubNodeGateway([{"ok": True, "message": "已导出当前浏览器登录态。"}])
        await mgr._export_auth_state_to_path(gw_auth, session, "/tmp/work/.wharttest-explore/bs-child/storage-state.json")
        cmd_written = next(v for k, v in gw_auth.written.items() if "cmd-" in k)
        cmd_json = json.loads(cmd_written.decode("utf-8"))
        assert cmd_json["step"]["action"] == "export_auth"
        assert cmd_json["step"]["targetPath"].endswith("bs-child/storage-state.json")
    finally:
        never_done.cancel()
        with pytest.raises(asyncio.CancelledError):
            await never_done


def test_sop_includes_batch_steps_and_reuse_auth_within_budget() -> None:
    from wharttest_ai.sop import SOP_PROMPT_MAX_CHARS, build_sop_reference_prompt
    from wharttest_services.sops import BUILTIN_FULL_TEST_SOP_ID, builtin_sop_records

    sop = next(item for item in builtin_sop_records() if item["id"] == BUILTIN_FULL_TEST_SOP_ID)
    rendered = build_sop_reference_prompt(
        sop["name"], sop["description"], sop["instructions"], sop["steps"]
    )
    assert "steps=[...]" in rendered
    assert "reuseAuthFromSessionId" in rendered
    assert len(rendered) <= SOP_PROMPT_MAX_CHARS
    assert "后续" not in rendered and "省略" not in rendered


@pytest.mark.asyncio
async def test_real_chromium_batch_steps_scan_apis_table_folding_and_auth_reuse(tmp_path: Any) -> None:
    """真实 Chromium Playwright 端到端自测：批量微步骤 + scan_apis(OpenAPI+JS) + 双向响应抓包 + 25行表格折叠 + 登录态复用。"""
    import shutil
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    if not (shutil.which("node") and (shutil.which("whart-ui") or shutil.which("playwright"))):
        pytest.skip("Local node + playwright/whart-ui not installed")

    from tests.test_ui_browser_tools import LocalSubprocessNodeGateway

    login_html = """<!doctype html><html><head><title>登录页</title></head><body>
      <input id="email" type="email" placeholder="邮箱" />
      <input id="password" type="password" placeholder="密码" />
      <button id="loginBtn" onclick="doLogin()">登 录</button>
      <script src="/app.js"></script>
      <script>
        async function doLogin() {
          const email = document.getElementById('email').value;
          const pwd = document.getElementById('password').value;
          const res = await fetch('/api/v1/login', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-App-Client': 'web-e2e'},
            body: JSON.stringify({email, password: pwd})
          });
          if (res.ok) {
            localStorage.setItem('auth_token', 'tok-real-123');
            location.href = '/dashboard';
          }
        }
      </script>
    </body></html>"""

    rows_html = "".join(
        f'<tr><td>条目 {i}</td><td><button class="row-del" data-row="{i}">删除{i}</button></td></tr>'
        for i in range(1, 26)
    )
    dashboard_html = f"""<!doctype html><html><head><title>控制台</title></head><body>
      <h1 id="dashHeading">欢迎进入控制台</h1>
      <button id="createOkBtn" onclick="createItem(true)">创建成功项</button>
      <button id="createBadBtn" onclick="createItem(false)">空表单校验</button>
      <div id="statusBox"></div>
      <div id="tokenBox"></div>
      <table><thead><tr><th>名称</th><th>操作</th></tr></thead><tbody>{rows_html}</tbody></table>
      <script src="/app.js"></script>
      <script>
        document.getElementById('tokenBox').textContent = 'ls:' + (localStorage.getItem('auth_token') || 'none');
        async function createItem(valid) {{
          const payload = valid ? {{name: '[AUTO-TEST] item1', priority: 1}} : {{}};
          const res = await fetch('/api/v1/items', {{
            method: 'POST',
            headers: {{'Content-Type': 'application/json', 'X-Trace-Source': 'dash'}},
            body: JSON.stringify(payload)
          }});
          const data = await res.json();
          document.getElementById('statusBox').textContent = valid ? 'ok:' + data.id : 'err:' + data.code;
        }}
      </script>
    </body></html>"""

    app_js = """
      // 静态前端路由用于验证 scan_apis 的 JS 扫描
      async function exportReport() { return fetch('/api/v1/reports/export', { method: 'POST' }); }
    """
    openapi_json = json.dumps(
        {
            "openapi": "3.0.0",
            "paths": {
                "/api/v1/items": {
                    "post": {
                        "summary": "创建业务条目",
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["name"],
                                        "properties": {
                                            "name": {"type": "string"},
                                            "priority": {"type": "integer", "enum": [1, 2, 3]},
                                        },
                                    }
                                }
                            }
                        },
                        "responses": {"200": {"description": "成功"}, "400": {"description": "参数缺失"}},
                    }
                },
                "/api/v1/audit/approve": {
                    "post": {"summary": "审批通过", "responses": {"200": {"description": "已审批"}}}
                },
            },
        },
        ensure_ascii=False,
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return None

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/login" or self.path == "/":
                self._send(200, "text/html; charset=utf-8", login_html.encode("utf-8"))
                return
            if self.path == "/dashboard":
                cookie = self.headers.get("Cookie") or ""
                if "sid=auth-ok" not in cookie:
                    self.send_response(302)
                    self.send_header("Location", "/login")
                    self.end_headers()
                    return
                self._send(200, "text/html; charset=utf-8", dashboard_html.encode("utf-8"))
                return
            if self.path == "/app.js":
                self._send(200, "application/javascript; charset=utf-8", app_js.encode("utf-8"))
                return
            if self.path == "/openapi.json":
                self._send(200, "application/json; charset=utf-8", openapi_json.encode("utf-8"))
                return
            self._send(404, "text/plain", b"not found")

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8") if length else "{}"
            if self.path == "/api/v1/login":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "sid=auth-ok; Path=/")
                out = b'{"code": 0, "user": "admin"}'
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if self.path == "/api/v1/items":
                parsed = json.loads(body or "{}")
                if not parsed.get("name"):
                    self._send(400, "application/json", b'{"code": 40001, "message": "name is required"}')
                else:
                    self._send(200, "application/json", b'{"code": 0, "id": "item-99"}')
                return
            self._send(404, "application/json", b'{"code": 404}')

        def _send(self, code: int, ct: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    gw = LocalSubprocessNodeGateway(tmp_path)
    mgr = NodeBrowserSessionManager()
    sess1 = None
    sess2 = None
    try:
        # 1. 打开登录页
        sess1, open_snap = await mgr.open_session(
            node_gateway=gw,
            tenant_id="t-1",
            project_id="p-1",
            user_id="u-1",
            node_id="node-local",
            node_name="local",
            os_name="linux",
            environment={"id": "env-1", "baseUrl": base_url},
            start_url=f"{base_url}/login",
            headless=True,
            allowed_targets=("127.0.0.1",),
        )
        by_id = {e["locator"]["value"]: e["ref"] for e in open_snap["elements"]}
        assert "#email" in by_id and "#password" in by_id

        # 2. 单次批量微步骤完成填表 + 点击登录 + 断言跳转控制台
        batch_res = await mgr.execute_batch_steps(
            node_gateway=gw,
            session=sess1,
            steps=[
                {"action": "fill", "ref": by_id["#email"], "value": "admin@test.com", "name": "输入邮箱"},
                {"action": "fill", "ref": by_id["#password"], "value": "123456", "name": "输入密码"},
                {"action": "click", "locator": {"strategy": "css", "value": "#loginBtn"}, "name": "点击登录"},
                {"action": "assert", "assertType": "urlContains", "expected": "/dashboard", "name": "校验进入控制台"},
            ],
        )
        assert batch_res["ok"] is True, batch_res
        assert batch_res["executedCount"] == 4
        assert batch_res["recordedStepIndices"] == [2, 3, 4, 5]
        assert "/dashboard" in batch_res["url"]

        # 3. 25 行表格自动折叠：保留前 8 行 + 独立按钮全留，其余 17 行记入 collapsedRowGroups
        assert batch_res.get("collapsedRowGroups") == [
            {"container": "tbody", "shownRows": 8, "collapsedRows": 17}
        ]
        dash_names = {e["name"] for e in batch_res["elements"]}
        assert "创建成功项" in dash_names and "空表单校验" in dash_names
        assert "删除1" in dash_names and "删除8" in dash_names
        assert "删除9" not in dash_names

        # 4. 触发同一接口的 200 成功与 400 校验错误，验证双响应 + 自定义头 + schema 捕获
        dash_by_id = {e["locator"]["value"]: e["ref"] for e in batch_res["elements"]}
        dual_res = await mgr.execute_batch_steps(
            node_gateway=gw,
            session=sess1,
            steps=[
                {"action": "click", "ref": dash_by_id["#createOkBtn"], "name": "触发成功提交"},
                {"action": "assert", "assertType": "textContains", "locator": {"strategy": "css", "value": "#statusBox"}, "expected": "ok:item-99"},
                {"action": "click", "ref": dash_by_id["#createBadBtn"], "name": "触发空表单校验"},
                {"action": "assert", "assertType": "textContains", "locator": {"strategy": "css", "value": "#statusBox"}, "expected": "err:40001"},
            ],
        )
        assert dual_res["ok"] is True, dual_res
        items_api = sess1.captured_apis[("POST", "/api/v1/items")]
        assert "item-99" in items_api["responseBodyExample"]
        assert "40001" in items_api["errorResponseExample"]
        assert "x-trace-source" in items_api["requestHeaderNames"]
        assert items_api["requestSchema"] == {"name": "string", "priority": "number"}

        # 5. scan_apis 真实探测 /openapi.json 与 /app.js
        scan_res = await mgr.execute_step(
            node_gateway=gw,
            session=sess1,
            action="scan_apis",
        )
        assert scan_res["ok"] is True, scan_res
        assert "/openapi.json" in scan_res["scanResult"]["openApiSources"]
        assert scan_res["scanResult"]["scannedScripts"] >= 1
        assert ("POST", "/api/v1/audit/approve") in sess1.captured_apis
        assert ("POST", "/api/v1/reports/export") in sess1.captured_apis
        # OpenAPI 补强了已有实测接口的 summary 与 required 字段，但未覆盖实测响应样例
        assert sess1.captured_apis[("POST", "/api/v1/items")]["summary"] == "创建业务条目"
        assert "item-99" in sess1.captured_apis[("POST", "/api/v1/items")]["responseBodyExample"]

        # 6. reuseAuthFromSessionId：新开浏览器直达 /dashboard 无需重新登录
        sess2, reused_snap = await mgr.open_session(
            node_gateway=gw,
            tenant_id="t-1",
            project_id="p-1",
            user_id="u-1",
            node_id="node-local",
            node_name="local",
            os_name="linux",
            environment={"id": "env-1", "baseUrl": base_url},
            start_url=f"{base_url}/dashboard",
            headless=True,
            allowed_targets=("127.0.0.1",),
            reuse_auth_from_session_id=sess1.session_id,
        )
        assert "/dashboard" in reused_snap["url"]
        assert "欢迎进入控制台" in reused_snap["pageText"]
        assert "ls:tok-real-123" in reused_snap["pageText"]
    finally:
        if sess2 is not None:
            await mgr.close_session(
                node_gateway=gw,
                session_id=sess2.session_id,
                tenant_id="t-1",
                project_id="p-1",
                user_id="u-1",
            )
        if sess1 is not None:
            await mgr.close_session(
                node_gateway=gw,
                session_id=sess1.session_id,
                tenant_id="t-1",
                project_id="p-1",
                user_id="u-1",
            )
        server.shutdown()
        server.server_close()
