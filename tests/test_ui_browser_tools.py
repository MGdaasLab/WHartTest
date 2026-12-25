"""Unit + real Node.js Playwright E2E tests for step-by-step interactive node browser tools."""

from __future__ import annotations

import asyncio
import base64
import http.server
import json
import shutil
import socketserver
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest
from agentscope.message import DataBlock, TextBlock
from agentscope.permission import PermissionBehavior
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.toolkit_bridge import _wrap_platform_tool, resolve_tool_permission
from wharttest_ai.ui_browser_session import (
    NodeBrowserSessionManager,
    _validate_browser_url,
)
from wharttest_ai.ui_browser_tools import (
    UI_BROWSER_CLOSE_TOOL_NAME,
    UI_BROWSER_OPEN_TOOL_NAME,
    UI_BROWSER_SAVE_CASE_TOOL_NAME,
    UI_BROWSER_STEP_TOOL_NAME,
    build_ui_browser_tools,
    source_case_directory,
)

# ---------------------------------------------------------------------------
# Helpers: FakeNodeGateway (in-memory FS + simulated or real Node subprocess)
# ---------------------------------------------------------------------------

class LocalSubprocessNodeGateway:
    """In-process gateway executing real fs.* and exec.run/exec.kill on a temp workdir."""

    def __init__(self, workdir: Path) -> None:
        self.workdir = workdir
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self.calls: list[tuple[str, str]] = []

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any],
        *,
        tenant_id: str = "t-1",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        _ = (tenant_id, timeout)
        self.calls.append((node_id, method))
        if method == "fs.getcwd":
            return {"cwd": str(self.workdir)}
        if method == "env.probe":
            node_path = shutil.which("node") or "node"
            whart_ui_path = shutil.which("whart-ui") or ""
            return {
                "components": [
                    {"name": "nodejs", "status": "ok", "path": node_path},
                    {"name": "playwright", "status": "ok", "path": whart_ui_path},
                ],
                "browsers": [],
            }
        if method == "fs.write":
            p = Path(params["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(base64.b64decode(params["contentB64"]))
            return {"ok": True}
        if method == "fs.read":
            p = Path(params["path"])
            if not p.exists():
                raise FileNotFoundError(str(p))
            return {"contentB64": base64.b64encode(p.read_bytes()).decode("ascii")}
        if method == "fs.delete":
            p = Path(params["path"])
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink(missing_ok=True)
            return {"ok": True}
        if method == "exec.run":
            exec_id = str(params.get("execId") or "")
            cmd = list(params["command"])
            cwd = str(params.get("cwd") or self.workdir)

            def _run() -> dict[str, Any]:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self._procs[exec_id] = proc
                try:
                    out, err = proc.communicate(timeout=max(5.0, float(params.get("timeoutMs", 60_000)) / 1000.0))
                    return {
                        "exitCode": proc.returncode,
                        "timedOut": False,
                        "stdoutB64": base64.b64encode(out).decode("ascii"),
                        "stderrB64": base64.b64encode(err).decode("ascii"),
                    }
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, err = proc.communicate()
                    return {
                        "exitCode": -1,
                        "timedOut": True,
                        "stdoutB64": base64.b64encode(out).decode("ascii"),
                        "stderrB64": base64.b64encode(err).decode("ascii"),
                    }
                finally:
                    self._procs.pop(exec_id, None)

            return await asyncio.to_thread(_run)
        if method == "exec.kill":
            exec_id = str(params.get("execId") or "")
            proc = self._procs.get(exec_id)
            if proc is not None and proc.poll() is None:
                proc.kill()
            return {"ok": True}
        raise RuntimeError(f"Unsupported method {method}")


class FakeScriptedNodeGateway:
    """Deterministic unit-test gateway simulating driver.mjs responses over the file mailbox."""

    def __init__(self, workdir: Path, step_outcomes: list[dict[str, Any]]) -> None:
        self.workdir = workdir
        self.step_outcomes = list(step_outcomes)
        self._step_cursor = 0
        self.deleted_paths: list[str] = []
        self.killed_execs: list[str] = []
        self._close_event = asyncio.Event()

    async def call_node(
        self,
        node_id: str,
        method: str,
        params: dict[str, Any],
        *,
        tenant_id: str = "t-1",
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        _ = (node_id, tenant_id, timeout)
        if method == "fs.getcwd":
            return {"cwd": str(self.workdir)}
        if method == "env.probe":
            return {"components": [{"name": "nodejs", "status": "ok", "path": "node"}], "browsers": []}
        if method == "fs.write":
            p = Path(params["path"])
            p.parent.mkdir(parents=True, exist_ok=True)
            raw = base64.b64decode(params["contentB64"])
            p.write_bytes(raw)
            if p.name == "config.json":
                # Simulate driver immediately becoming ready on startup.
                ready = {
                    "ok": True,
                    "url": "http://demo.local/login",
                    "title": "登录",
                    "alerts": [],
                    "pageText": "账号密码登录 邮箱 密码 登录",
                    "elements": [
                        {"ref": "e1", "tag": "input", "type": "email", "name": "邮箱", "locator": {"strategy": "css", "value": "#loginEmail"}, "matchCount": 1},
                        {"ref": "e2", "tag": "input", "type": "password", "name": "密码", "locator": {"strategy": "css", "value": "#loginPassword"}, "matchCount": 1},
                        {"ref": "e3", "tag": "button", "role": "button", "name": "登 录", "locator": {"strategy": "role", "value": "button:登 录"}, "matchCount": 1},
                    ],
                    "screenshotB64": base64.b64encode(b"\xff\xd8\xff\xe0FAKEJPEG").decode("ascii"),
                }
                (p.parent / "ready.json").write_text(json.dumps(ready), encoding="utf-8")
            elif p.name == "cmd-close.json":
                (p.parent / "res-close.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
                self._close_event.set()
            elif p.name.startswith("cmd-") and p.name.endswith(".json"):
                seq = p.name[4:-5]
                outcome = (
                    self.step_outcomes[self._step_cursor]
                    if self._step_cursor < len(self.step_outcomes)
                    else {"ok": True, "url": "http://demo.local/home", "title": "首页", "elements": []}
                )
                self._step_cursor += 1
                (p.parent / f"res-{seq}.json").write_text(json.dumps(outcome), encoding="utf-8")
            return {"ok": True}
        if method == "fs.read":
            p = Path(params["path"])
            if not p.exists():
                raise FileNotFoundError(str(p))
            return {"contentB64": base64.b64encode(p.read_bytes()).decode("ascii")}
        if method == "fs.delete":
            p = Path(params["path"])
            self.deleted_paths.append(str(p))
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink(missing_ok=True)
            return {"ok": True}
        if method == "exec.run":
            await self._close_event.wait()
            return {"exitCode": 0, "timedOut": False, "stdoutB64": "", "stderrB64": ""}
        if method == "exec.kill":
            self.killed_execs.append(str(params.get("execId") or ""))
            self._close_event.set()
            return {"ok": True}
        raise RuntimeError(f"Unsupported method {method}")


# ---------------------------------------------------------------------------
# 1. Approval & Multimodal bridge tests
# ---------------------------------------------------------------------------

def test_ui_browser_tool_approval_policy() -> None:
    """open & save_case ask for approval; step & close auto-allow inside default write-ask policy."""
    default_cfg = {"defaultPolicy": "写操作需审批", "rules": {}}
    assert (
        resolve_tool_permission(
            tool_name=UI_BROWSER_OPEN_TOOL_NAME,
            candidate_rule_keys=(UI_BROWSER_OPEN_TOOL_NAME,),
            source="platform",
            mode="写",
            tool_approval_flag="always",
            approval_config=default_cfg,
        ).behavior
        == PermissionBehavior.ASK
    )
    assert (
        resolve_tool_permission(
            tool_name=UI_BROWSER_SAVE_CASE_TOOL_NAME,
            candidate_rule_keys=(UI_BROWSER_SAVE_CASE_TOOL_NAME,),
            source="platform",
            mode="写",
            tool_approval_flag="always",
            approval_config=default_cfg,
        ).behavior
        == PermissionBehavior.ASK
    )
    assert (
        resolve_tool_permission(
            tool_name=UI_BROWSER_STEP_TOOL_NAME,
            candidate_rule_keys=(UI_BROWSER_STEP_TOOL_NAME,),
            source="platform",
            mode="写",
            tool_approval_flag="never",
            approval_config=default_cfg,
        ).behavior
        == PermissionBehavior.ALLOW
    )
    assert (
        resolve_tool_permission(
            tool_name=UI_BROWSER_CLOSE_TOOL_NAME,
            candidate_rule_keys=(UI_BROWSER_CLOSE_TOOL_NAME,),
            source="platform",
            mode="写",
            tool_approval_flag="never",
            approval_config=default_cfg,
        ).behavior
        == PermissionBehavior.ALLOW
    )
    # Explicit global 全部需审批 / explicit deny rule still overrides self-managed tools.
    assert (
        resolve_tool_permission(
            tool_name=UI_BROWSER_STEP_TOOL_NAME,
            candidate_rule_keys=(UI_BROWSER_STEP_TOOL_NAME,),
            source="platform",
            mode="写",
            tool_approval_flag="never",
            approval_config={"defaultPolicy": "全部需审批", "rules": {}},
        ).behavior
        == PermissionBehavior.ASK
    )
    assert (
        resolve_tool_permission(
            tool_name=UI_BROWSER_STEP_TOOL_NAME,
            candidate_rule_keys=(UI_BROWSER_STEP_TOOL_NAME,),
            source="platform",
            mode="写",
            tool_approval_flag="never",
            approval_config={
                "defaultPolicy": "写操作需审批",
                "rules": [{"tool": UI_BROWSER_STEP_TOOL_NAME, "policy": "禁止"}],
            },
        ).behavior
        == PermissionBehavior.DENY
    )


def test_multimodal_tool_chunk_vision_vs_text_only(tmp_path: Path) -> None:
    """Vision-enabled models receive DataBlock; text-only models get screenshotNote with no DataBlock."""
    gateway = FakeScriptedNodeGateway(tmp_path, [])
    manager = NodeBrowserSessionManager()
    deps = DomainDeps(
        resolve_project_context=lambda _: ("t-1", "p-1", "测试项目"),
        invoke_plugin_action=lambda *a, **kw: asyncio.sleep(0, result={"ok": True}),
        one_shot_factory=lambda *a: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        current_user_id=lambda: "u-1",
        node_gateway=gateway,
        resolve_execution_node=lambda t, u, nid: {"node": {"nodeId": "node-win", "name": "本地win", "osName": "nt", "status": "online"}},
        resolve_project_environment=lambda t, p, eid: {
            "environment": {"id": "env-1", "name": "测试环境", "baseUrl": "http://demo.local", "testAccounts": []},
            "outboundTargets": [],
        },
    )
    tools = {t.name: t for t in build_ui_browser_tools(deps=deps, session_manager=manager)}
    open_def = tools[UI_BROWSER_OPEN_TOOL_NAME]

    async def _run() -> None:
        wrapped_vision, _ = _wrap_platform_tool(
            open_def, approval_config={"defaultPolicy": "全部自动通过"}, ai_gateway=None, vision_enabled=True
        )
        chunk_v = await wrapped_vision._func(environmentId="env-1", nodeId="node-win", captureScreenshot=True)
        assert any(isinstance(b, TextBlock) for b in chunk_v.content)
        data_blocks = [b for b in chunk_v.content if isinstance(b, DataBlock)]
        assert len(data_blocks) == 1
        assert data_blocks[0].source.media_type == "image/jpeg"
        # Ensure raw base64 was stripped from the TextBlock JSON
        text_v = next(b.text for b in chunk_v.content if isinstance(b, TextBlock))
        assert "_multimodalImages" not in text_v
        assert "FAKEJPEG" not in text_v

        wrapped_text, _ = _wrap_platform_tool(
            open_def, approval_config={"defaultPolicy": "全部自动通过"}, ai_gateway=None, vision_enabled=False
        )
        chunk_t = await wrapped_text._func(environmentId="env-1", nodeId="node-win", captureScreenshot=True)
        assert not any(isinstance(b, DataBlock) for b in chunk_t.content)
        text_t = next(b.text for b in chunk_t.content if isinstance(b, TextBlock))
        assert "screenshotNote" in text_t

    asyncio.run(_run())


def test_url_validation_blocks_unsafe_schemes_and_disallowed_hosts() -> None:
    with pytest.raises(Exception, match="http/https"):
        _validate_browser_url("file:///etc/passwd", base_url="http://demo.local")
    with pytest.raises(Exception, match="禁止访问"):
        _validate_browser_url("http://169.254.169.254/latest/meta-data", base_url="http://demo.local")
    with pytest.raises(Exception, match="不在当前项目允许出网名单"):
        _validate_browser_url("https://evil.example.com", base_url="http://demo.local", allowed_targets=("demo.local",))
    # Configured baseUrl host is always permitted
    assert _validate_browser_url("/app/login", base_url="http://demo.local", allowed_targets=("other.local",)) == "http://demo.local/app/login"


# ---------------------------------------------------------------------------
# 2. Full interactive lifecycle, hard verification gate & duplicate-name retry
# ---------------------------------------------------------------------------

def test_interactive_lifecycle_enforces_only_passed_steps_and_keeps_session_on_duplicate(tmp_path: Path) -> None:
    gateway = FakeScriptedNodeGateway(
        tmp_path,
        step_outcomes=[
            {"ok": True, "url": "http://demo.local/login", "title": "登录", "elements": [
                {"ref": "e1", "tag": "input", "name": "邮箱", "locator": {"strategy": "css", "value": "#loginEmail"}, "matchCount": 1},
                {"ref": "e2", "tag": "input", "name": "密码", "locator": {"strategy": "css", "value": "#loginPassword"}, "matchCount": 1},
                {"ref": "e3", "tag": "button", "name": "登 录", "locator": {"strategy": "role", "value": "button:登 录"}, "matchCount": 1},
            ]},
            # Failed step (must NOT be recorded!)
            {"ok": False, "error": "TimeoutError: button not found", "url": "http://demo.local/login", "title": "登录", "elements": [
                {"ref": "e3", "tag": "button", "name": "登 录", "locator": {"strategy": "role", "value": "button:登 录"}, "matchCount": 1},
            ]},
            # Succeeded click
            {"ok": True, "url": "http://demo.local/dashboard", "title": "工作台", "elements": []},
            # Succeeded assertion
            {"ok": True, "url": "http://demo.local/dashboard", "title": "工作台", "elements": []},
        ],
    )
    manager = NodeBrowserSessionManager()
    plugin_calls: list[tuple[str, dict[str, Any]]] = []
    apply_attempts = {"count": 0}
    current_user = {"id": "u-1"}

    async def fake_invoke(plugin_id: str, action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        _ = (plugin_id, kwargs)
        plugin_calls.append((action, payload))
        if action == "cases/apply-ai":
            apply_attempts["count"] += 1
            if apply_attempts["count"] == 1:
                return {"ok": True, "created": [], "skipped": [{"name": payload["items"][0]["name"], "reason": "duplicate"}]}
            item = dict(payload["items"][0])
            item["id"] = "case-1"
            item["code"] = "UIC-0099"
            return {"ok": True, "created": [item], "skipped": []}
        return {"ok": True}

    deps = DomainDeps(
        resolve_project_context=lambda _: ("t-1", "p-1", "测试项目"),
        invoke_plugin_action=fake_invoke,
        one_shot_factory=lambda *a: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        current_user_id=lambda: current_user["id"],
        node_gateway=gateway,
        resolve_execution_node=lambda t, u, nid: {"node": {"nodeId": "node-win", "name": "本地win", "osName": "nt", "status": "online"}},
        resolve_project_environment=lambda t, p, eid: {
            "environment": {
                "id": "env-1",
                "name": "测试环境",
                "baseUrl": "http://demo.local",
                "testAccounts": [{"account": "admin@demo.local", "password": "secret", "role": "管理员"}],
            },
            "outboundTargets": [],
        },
    )
    tools = {t.name: t for t in build_ui_browser_tools(deps=deps, default_project_version=lambda t, p: "pv-1", session_manager=manager)}

    async def _run() -> None:
        opened = await tools[UI_BROWSER_OPEN_TOOL_NAME].handler(
            tools[UI_BROWSER_OPEN_TOOL_NAME].input_model(
                environmentId="env-1", nodeId="node-win", headless=False, runKey="rk-1"
            )
        )
        assert opened["ok"] is True
        sid = opened["exploreSessionId"]
        assert opened["environment"]["testAccounts"][0]["account"] == "admin@demo.local"
        assert opened["recordedStepsTotal"] == 1  # initial goto

        # Cannot save before any real DOM interaction step!
        no_interact = await tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].handler(
            tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].input_model(exploreSessionId=sid, name="空操作用例")
        )
        assert no_interact["ok"] is False
        assert no_interact["code"] == "no_real_element_interaction"

        # Step 1: fill email via ref="e1" -> succeeds -> recordedStepIndex=2
        s1 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="fill", ref="e1", value="admin@demo.local", name="填写邮箱"
            )
        )
        assert s1["ok"] is True
        assert s1["recordedStepIndex"] == 2
        assert s1["usedLocator"] == {"strategy": "css", "value": "#loginEmail"}

        # Step 2: failing click -> must NOT be recorded!
        s_fail = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="click", locator={"strategy": "css", "value": "#nonexistent"}
            )
        )
        assert s_fail["ok"] is False
        assert s_fail["recordedStepIndex"] is None
        assert s_fail["recordedStepsTotal"] == 2

        # Step 3: click login button via ref="e3" -> recordedStepIndex=3
        s3 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="click", ref="e3", name="点击登录"
            )
        )
        assert s3["ok"] is True
        assert s3["recordedStepIndex"] == 3

        # Step 4: assert urlContains -> recordedStepIndex=4
        s4 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="assert", assertType="urlContains", expected="/dashboard", name="校验进入工作台"
            )
        )
        assert s4["ok"] is True
        assert s4["recordedStepIndex"] == 4

        # Cross-user access denied (fail-closed)
        current_user["id"] = "u-other"
        stolen = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(exploreSessionId=sid, action="wait", value="100")
        )
        assert stolen["ok"] is False
        assert stolen["code"] == "explore_session_not_found"
        current_user["id"] = "u-1"

        # Unverified stepIndex rejected
        bad_idx = await tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].handler(
            tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].input_model(
                exploreSessionId=sid, name="篡改步骤", stepIndices=[1, 2, 99]
            )
        )
        assert bad_idx["ok"] is False
        assert bad_idx["code"] == "unverified_step_index"

        # Duplicate name -> returns case_duplicate AND keeps browser open!
        dup = await tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].handler(
            tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].input_model(exploreSessionId=sid, name="重复用例名")
        )
        assert dup["ok"] is False
        assert dup["code"] == "case_duplicate"
        assert dup["browserClosed"] is False

        # Retry with new name & OMITTING stepIndex=1 -> server must auto-prepend initial goto step!
        saved = await tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].handler(
            tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].input_model(
                exploreSessionId=sid,
                name="管理员登录工作台",
                module="登录认证",
                priority="P0",
                stepIndices=[2, 3, 4],
                stepNames=[{"stepIndex": 2, "name": "输入管理员测试邮箱"}],
            )
        )
        assert saved["ok"] is True
        assert saved["createdCount"] == 1
        assert saved["created"][0]["code"] == "UIC-0099"
        assert saved["browserClosed"] is True

        apply_payload = [p for a, p in plugin_calls if a == "cases/apply-ai"][-1]
        saved_steps = apply_payload["items"][0]["steps"]
        assert len(saved_steps) == 4
        assert [st["action"] for st in saved_steps] == ["goto", "fill", "click", "assert"]
        assert saved_steps[0]["value"] == "/"
        assert saved_steps[1]["name"] == "输入管理员测试邮箱"
        assert saved_steps[1]["locator"] == {"strategy": "css", "value": "#loginEmail"}
        assert saved_steps[2]["locator"] == {"strategy": "role", "value": "button:登 录"}
        assert any(a == "ai/page-run-delete" and p.get("runKey") == "rk-1" for a, p in plugin_calls)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2b. 「从测试用例导入」生成：按参考测试用例的目录结构归档
# ---------------------------------------------------------------------------


def test_source_case_directory_follows_test_case_tree_position() -> None:
    """目录链 = 测试用例在测试用例插件左侧树里的位置（不含需求点这一层叶子）。"""
    linked = {
        "module": "",
        "requirements": [
            {
                "id": "req-1",
                "code": "REQ-1",
                "title": "登录成功",
                "documentId": "doc-1",
                "documentName": "电商需求",
                "moduleId": "mod-1",
                "moduleName": "登录",
            }
        ],
    }
    # 关联了需求：需求文档 → 功能模块。
    assert source_case_directory(linked) == ["电商需求", "登录"]
    # 用例自己的模块路径首段与功能模块同名时接在后面；不同名的模块路径不参与（以需求坐标为准）。
    assert source_case_directory({**linked, "module": "登录 / 异常登录"}) == ["电商需求", "登录", "异常登录"]
    assert source_case_directory({**linked, "module": "冒烟 / 回归"}) == ["电商需求", "登录"]
    # 未关联需求：用例自己的模块路径（` / ` 分隔，反斜杠同样当分隔符）；没有 = 未分类。
    assert source_case_directory({"module": "冒烟\\回归 /  支付 ", "requirements": []}) == ["冒烟", "回归", "支付"]
    assert source_case_directory({"module": "", "requirements": []}) == []
    assert source_case_directory({}) == []
    # 旧快照只有需求 id：按回补的当前坐标落位；回补不到就按未关联处理（自己的模块路径）。
    legacy = {"module": "兜底目录", "requirements": [{"id": "req-9", "code": "", "title": ""}]}
    coords = {"req-9": {"documentId": "doc-9", "documentName": "V2 文档", "moduleId": "mod-9", "moduleName": "结算"}}
    assert source_case_directory(legacy, coords) == ["V2 文档", "结算"]
    assert source_case_directory(legacy) == ["兜底目录"]
    two = {
        "module": "",
        "requirements": [
            {"id": "r0"},
            {"id": "r1", "documentId": "d", "documentName": "快照文档", "moduleId": "m", "moduleName": "快照模块"},
        ],
    }
    # 多条需求取首条带坐标的（回补坐标也算）；同一条需求上快照坐标优先于回补坐标。
    # 多条需求取首条带坐标的（回补坐标也算）；同一条需求上快照坐标优先于回补坐标。
    assert source_case_directory(two, {"r0": coords["req-9"], "r1": coords["req-9"]}) == ["V2 文档", "结算"]
    assert source_case_directory(two, {"r1": coords["req-9"]}) == ["快照文档", "快照模块"]
    assert source_case_directory({"module": "", "requirements": two["requirements"][1:]}, {"r1": coords["req-9"]}) == [
        "快照文档",
        "快照模块",
    ]
    # 文档与功能模块同名折叠（不产生「A / A」）；超深截断。
    same_name = {"module": "", "requirements": [{"id": "r", "documentId": "d", "documentName": "用户管理", "moduleId": "m", "moduleName": "用户管理"}]}
    assert source_case_directory(same_name) == ["用户管理"]
    deep = {"module": " / ".join(f"L{i}" for i in range(1, 13)), "requirements": []}
    assert source_case_directory(deep) == [f"L{i}" for i in range(1, 9)]
    # 半截快照（工具链旧批次：有 documentId/moduleId/moduleName、缺 documentName）：回补的坐标
    # 补全文档名；名字补不到也不落裸 id——id 当目录名是用户不可读的脏数据（线上「doc-xxx」目录）。
    half = {
        "module": "",
        "requirements": [{"id": "r", "documentId": "d-8", "moduleId": "m", "moduleName": "8.1 项目管理"}],
    }
    assert source_case_directory(
        half, {"r": {"documentId": "d-8", "documentName": "需求规格说明书", "moduleId": "m", "moduleName": "8.1 项目管理"}}
    ) == ["需求规格说明书", "8.1 项目管理"]
    assert source_case_directory(half) == ["8.1 项目管理"]


def test_save_case_files_case_under_source_test_case_directory(tmp_path: Path) -> None:
    """save_case 带参考测试用例（sourceCaseId / sourceCaseCode）→ 按它的目录链归档。

    目录链交给 UI 自动化 worker 逐级复制（cases/apply-ai 的 modulePath）；查不到参考用例不阻断
    保存，回落到模型填的 module；不带参考用例的生成行为不变。
    """
    gateway = FakeScriptedNodeGateway(
        tmp_path,
        step_outcomes=[{"ok": True, "url": "http://demo.local/login", "title": "登录", "elements": []}],
    )
    manager = NodeBrowserSessionManager()
    plugin_calls: list[tuple[str, str, dict[str, Any]]] = []
    state: dict[str, Any] = {
        "source": {
            "code": "TC-0012",
            "title": "登录成功",
            "module": "登录 / 异常登录",
            "requirements": [{"id": "req-1", "code": "REQ-1", "title": "登录成功"}],
        },
        "coords": {
            "req-1": {
                "documentId": "doc-1",
                "documentName": "电商需求",
                "moduleId": "mod-1",
                "moduleName": "登录",
            }
        },
        "test_cases_down": False,
    }

    async def fake_invoke(
        plugin_id: str, action: str, payload: dict[str, Any], **kwargs: Any
    ) -> dict[str, Any]:
        _ = kwargs
        plugin_calls.append((plugin_id, action, payload))
        if action == "cases/tool-get":
            if state["test_cases_down"]:
                raise RuntimeError("worker unreachable")
            return {"ok": True, "case": {**state["source"], "id": payload.get("caseId") or "tc-auto"}}
        if action == "requirements/get":
            coords = state["coords"].get(payload.get("id"))
            if coords is None:
                raise RuntimeError("requirement gone")
            return {"ok": True, "requirement": {"id": payload.get("id"), **coords}}
        if action == "cases/apply-ai":
            item = dict(payload["items"][0])
            item.update({"id": "case-1", "code": "UIC-0099"})
            return {"ok": True, "created": [item], "skipped": []}
        return {"ok": True}

    deps = DomainDeps(
        resolve_project_context=lambda _: ("t-1", "p-1", "测试项目"),
        invoke_plugin_action=fake_invoke,
        one_shot_factory=lambda *a: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        current_user_id=lambda: "u-1",
        node_gateway=gateway,
        resolve_execution_node=lambda t, u, nid: {"node": {"nodeId": "node-win", "name": "本地win", "osName": "nt", "status": "online"}},
        resolve_project_environment=lambda t, p, eid: {
            "environment": {"id": "env-1", "name": "测试环境", "baseUrl": "http://demo.local", "testAccounts": []},
            "outboundTargets": [],
        },
    )
    tools = {t.name: t for t in build_ui_browser_tools(deps=deps, default_project_version=lambda t, p: "pv-1", session_manager=manager)}

    def last_saved_entry() -> dict[str, Any]:
        entries = [p for _pid, action, p in plugin_calls if action == "cases/apply-ai"]
        return entries[-1]["items"][0]

    async def _save(**save_kwargs: Any) -> dict[str, Any]:
        """开一个探索会话、做一步真实交互（过保存门槛）后按给定入参保存。"""
        open_tool = tools[UI_BROWSER_OPEN_TOOL_NAME]
        opened = await open_tool.handler(
            open_tool.input_model(environmentId="env-1", nodeId="node-win", headless=True)
        )
        assert opened["ok"] is True, opened
        step_tool = tools[UI_BROWSER_STEP_TOOL_NAME]
        stepped = await step_tool.handler(
            step_tool.input_model(exploreSessionId=opened["exploreSessionId"], action="fill", ref="e1", value="admin@demo.local")
        )
        assert stepped["ok"] is True, stepped
        save_tool = tools[UI_BROWSER_SAVE_CASE_TOOL_NAME]
        return await save_tool.handler(
            save_tool.input_model(exploreSessionId=opened["exploreSessionId"], name="登录成功用例", **save_kwargs)
        )

    async def _run() -> None:
        # 1) 带参考测试用例：按它的目录链归档，模型填的 module 不参与；旧快照缺坐标时回查需求插件。
        saved = await _save(module="模型自己填的模块", sourceCaseId="tc-12")
        assert saved["ok"] is True, saved
        assert saved["moduleDirectory"] == "电商需求 / 登录 / 异常登录"
        entry = last_saved_entry()
        assert entry["modulePath"] == ["电商需求", "登录", "异常登录"]
        assert entry["sourceRef"] == {"caseId": "tc-12", "caseCode": "TC-0012"}
        assert "module" not in entry
        calls = [(pid, action, p) for pid, action, p in plugin_calls]
        assert ("com.wharttest.test-cases", "cases/tool-get", {"caseId": "tc-12", "caseCode": None}) in calls
        assert ("com.wharttest.requirements", "requirements/get", {"id": "req-1"}) in calls

        # 2) 来源用例未分类（无需求、无模块）：以来源为准落未分组，不回落模型填的 module。
        state["source"] = {"code": "TC-0013", "title": "散用例", "module": "", "requirements": []}
        saved = await _save(module="模型自己填的模块", sourceCaseCode="TC-0013")
        assert saved["ok"] is True and saved["moduleDirectory"] == ""
        entry = last_saved_entry()
        assert "modulePath" not in entry and "module" not in entry
        assert entry["sourceRef"] == {"caseId": "tc-auto", "caseCode": "TC-0013"}
        assert ("com.wharttest.test-cases", "cases/tool-get", {"caseId": None, "caseCode": "TC-0013"}) in [
            (pid, action, p) for pid, action, p in plugin_calls
        ]

        # 3) 回查需求坐标失败（需求已删 / 需求插件停用）不阻断：按用例自己的模块路径落位。
        state["source"] = {
            "code": "TC-0014",
            "title": "旧快照",
            "module": "冒烟 / 回归",
            "requirements": [{"id": "req-gone", "code": "REQ-9", "title": "已删需求"}],
        }
        saved = await _save(module="不该用", sourceCaseId="tc-14")
        assert saved["ok"] is True and saved["moduleDirectory"] == "冒烟 / 回归"

        # 4) 查不到参考用例（测试用例插件停用 / 用例已删）：不阻断保存，回落模型填的 module。
        state["test_cases_down"] = True
        saved = await _save(module="模型自己填的模块", sourceCaseId="tc-gone")
        assert saved["ok"] is True and "moduleDirectory" not in saved
        entry = last_saved_entry()
        assert entry["module"] == "模型自己填的模块"
        assert "modulePath" not in entry and "sourceRef" not in entry

        # 5) 没带参考用例（自由描述目标）：行为不变。
        saved = await _save(module="自由目录")
        assert saved["ok"] is True and "moduleDirectory" not in saved
        assert last_saved_entry()["module"] == "自由目录"

        # 6) 半截快照（有 documentId/moduleName、缺 documentName）：仍回查需求补名——补到按
        #    「文档名 / 模块名」落位；补不到只落模块级，绝不拿 documentId 当目录名。
        state["test_cases_down"] = False
        state["source"] = {
            "code": "TC-0015",
            "title": "半截快照",
            "module": "",
            "requirements": [
                {
                    "id": "req-half",
                    "code": "REQ-8",
                    "title": "项目批量归档",
                    "documentId": "doc-8",
                    "moduleId": "mod-8",
                    "moduleName": "8.1 项目管理",
                }
            ],
        }
        state["coords"] = {
            "req-half": {"documentId": "doc-8", "documentName": "需求规格说明书", "moduleId": "mod-8", "moduleName": "8.1 项目管理"}
        }
        saved = await _save(module="不该用", sourceCaseId="tc-15")
        assert saved["ok"] is True and saved["moduleDirectory"] == "需求规格说明书 / 8.1 项目管理"
        assert ("com.wharttest.requirements", "requirements/get", {"id": "req-half"}) in [
            (pid, action, p) for pid, action, p in plugin_calls
        ]
        state["coords"] = {}
        saved = await _save(module="不该用", sourceCaseId="tc-15b")
        assert saved["ok"] is True and saved["moduleDirectory"] == "8.1 项目管理"
        entry = last_saved_entry()
        assert entry["modulePath"] == ["8.1 项目管理"]

    asyncio.run(_run())


def test_upload_step_materializes_project_file_and_records_case(tmp_path: Path) -> None:
    """upload action: file bytes land on the node, the step is recorded + saved with fileId/fileName."""
    gateway = FakeScriptedNodeGateway(
        tmp_path,
        step_outcomes=[
            {"ok": True, "url": "http://demo.local/import", "title": "导入", "elements": [], "message": "已上传文件 需求手册.pdf"},
            {"ok": True, "url": "http://demo.local/import", "title": "导入", "elements": []},
        ],
    )
    manager = NodeBrowserSessionManager()
    plugin_calls: list[tuple[str, dict[str, Any]]] = []
    stored_files = {
        "fl-abc123": {
            "id": "fl-abc123",
            "filename": "需求手册.pdf",
            "contentType": "application/pdf",
            "size": 7,
            "purpose": "ui-automation",
            "createdAt": "2026-12-22T00:00:00Z",
            "content": b"PDFDATA",
        },
    }

    async def fake_invoke(plugin_id: str, action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        _ = (plugin_id, kwargs)
        plugin_calls.append((action, payload))
        if action == "cases/apply-ai":
            item = dict(payload["items"][0])
            item["id"] = "case-upload-1"
            item["code"] = "UIC-0100"
            return {"ok": True, "created": [item], "skipped": []}
        return {"ok": True}

    deps = DomainDeps(
        resolve_project_context=lambda _: ("t-1", "p-1", "测试项目"),
        invoke_plugin_action=fake_invoke,
        one_shot_factory=lambda *a: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        current_user_id=lambda: "u-1",
        node_gateway=gateway,
        resolve_execution_node=lambda t, u, nid: {"node": {"nodeId": "node-win", "name": "本地win", "osName": "nt", "status": "online"}},
        resolve_project_environment=lambda t, p, eid: {
            "environment": {"id": "env-1", "name": "测试环境", "baseUrl": "http://demo.local"},
            "outboundTargets": [],
        },
        list_project_files=lambda t, p, limit: list(stored_files.values()),
        read_project_file=lambda t, p, fid: stored_files.get(fid),
    )
    tools = {t.name: t for t in build_ui_browser_tools(deps=deps, default_project_version=lambda t, p: "pv-1", session_manager=manager)}

    async def _run() -> None:
        opened = await tools[UI_BROWSER_OPEN_TOOL_NAME].handler(
            tools[UI_BROWSER_OPEN_TOOL_NAME].input_model(environmentId="env-1", nodeId="node-win")
        )
        assert opened["ok"] is True
        sid = opened["exploreSessionId"]
        assert opened["uploadFiles"][0]["fileId"] == "fl-abc123"
        assert opened["uploadFiles"][0]["filename"] == "需求手册.pdf"
        assert "content" not in opened["uploadFiles"][0]

        # Missing fileId / unknown fileId are rejected with readable codes (fail-closed).
        missing = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="upload", locator={"strategy": "css", "value": "input[type=file]"}
            )
        )
        assert missing["ok"] is False and missing["code"] == "missing_file_id"
        unknown = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="upload", fileId="fl-missing", locator={"strategy": "css", "value": "input[type=file]"}
            )
        )
        assert unknown["ok"] is False and unknown["code"] == "file_not_found"

        uploaded = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid,
                action="upload",
                fileId="fl-abc123",
                locator={"strategy": "css", "value": 'input[type="file"]'},
                name="上传需求手册",
            )
        )
        assert uploaded["ok"] is True
        assert uploaded["recordedStepIndex"] == 2
        assert uploaded["uploadedFile"] == {"fileId": "fl-abc123", "fileName": "需求手册.pdf"}

        # File bytes were written into the session dir and the command carried the node-local path.
        session_dir = tmp_path / ".wharttest" / "ui-explore" / sid
        node_file = session_dir / "files" / "fl-abc123" / "需求手册.pdf"
        assert node_file.read_bytes() == b"PDFDATA"
        cmds = sorted(session_dir.glob("cmd-*.json"))
        cmd_payload = json.loads(cmds[-1].read_text(encoding="utf-8"))
        assert cmd_payload["step"]["action"] == "upload"
        assert Path(cmd_payload["step"]["filePath"]) == node_file
        assert cmd_payload["step"]["fileName"] == "需求手册.pdf"

        last_ok = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="assert", assertType="urlContains", expected="/import"
            )
        )
        assert last_ok["ok"] is True and last_ok["recordedStepIndex"] == 3

        saved = await tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].handler(
            tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].input_model(
                exploreSessionId=sid, name="导入需求手册", stepIndices=[1, 2, 3]
            )
        )
        assert saved["ok"] is True
        saved_steps = [p for a, p in plugin_calls if a == "cases/apply-ai"][-1]["items"][0]["steps"]
        assert [st["action"] for st in saved_steps] == ["goto", "upload", "assert"]
        assert saved_steps[1]["fileId"] == "fl-abc123"
        assert saved_steps[1]["fileName"] == "需求手册.pdf"
        assert saved_steps[1]["locator"] == {"strategy": "css", "value": 'input[type="file"]'}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. REAL Node.js + Playwright + Chromium end-to-end test of NODE_DRIVER_MJS
# ---------------------------------------------------------------------------

_E2E_HTML = """<!doctype html>
<html lang="zh">
<head><meta charset="utf-8"><title>测试站点 - 登录</title></head>
<body>
  <div id="login-view">
    <form id="login-form" onsubmit="return false;">
      <label for="loginEmail">*邮箱</label>
      <input id="loginEmail" type="email" placeholder="请输入邮箱" />
      <label for="loginPassword">*密码</label>
      <input id="loginPassword" type="password" placeholder="请输入密码" />
      <button id="submitBtn" type="button" onclick="doLogin()">登 录</button>
    </form>
  </div>
  <div id="dash-view" style="display:none;">
    <h1>工作台</h1>
    <button id="openModalBtn" type="button" onclick="openCreateModal()">新建项目</button>
    <ul id="projectList"></ul>
  </div>
  <div id="createModal" class="ant-modal-content" role="dialog" style="display:none; position:fixed; top:40px; left:40px; background:#fff; padding:16px;">
    <div class="ant-modal-title">新建项目弹窗</div>
    <input id="projNameInput" type="text" placeholder="请输入项目名称" />
    <button id="confirmCreateBtn" type="button" onclick="createProject()">确 定</button>
  </div>
  <script>
    function doLogin() {
      const email = document.getElementById('loginEmail').value;
      const pwd = document.getElementById('loginPassword').value;
      if (email === 'qa@example.com' && pwd === 'Pass123!') {
        document.getElementById('login-view').style.display = 'none';
        document.getElementById('dash-view').style.display = 'block';
        history.pushState({}, '', '/dashboard');
        document.title = '工作台';
      }
    }
    function openCreateModal() {
      document.getElementById('createModal').style.display = 'block';
    }
    function createProject() {
      const name = document.getElementById('projNameInput').value;
      const li = document.createElement('li');
      li.className = 'proj-item';
      li.textContent = name;
      document.getElementById('projectList').appendChild(li);
      document.getElementById('createModal').style.display = 'none';
    }
  </script>
</body>
</html>
"""


def _can_run_real_node_playwright() -> bool:
    if not shutil.which("node"):
        return False
    # Probe whether NODE_DRIVER_MJS's resolver can find playwright on this machine
    return bool(shutil.which("whart-ui") or shutil.which("playwright"))


@pytest.mark.skipif(not _can_run_real_node_playwright(), reason="Local node + playwright/whart-ui not installed")
def test_real_node_playwright_driver_multistep_login_and_modal(tmp_path: Path) -> None:
    """Real Chromium via NODE_DRIVER_MJS: login -> dashboard -> open modal -> create item -> assert -> screenshot -> close."""

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = _E2E_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            _ = (format, args)

    httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    gateway = LocalSubprocessNodeGateway(tmp_path)
    manager = NodeBrowserSessionManager()
    saved_cases: list[dict[str, Any]] = []

    async def fake_invoke(plugin_id: str, action: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        _ = (plugin_id, kwargs)
        if action == "cases/apply-ai":
            item = dict(payload["items"][0])
            item["id"] = "case-real-1"
            item["code"] = "UIC-0100"
            saved_cases.append(item)
            return {"ok": True, "created": [item], "skipped": []}
        return {"ok": True}

    deps = DomainDeps(
        resolve_project_context=lambda _: ("t-1", "p-1", "E2E项目"),
        invoke_plugin_action=fake_invoke,
        one_shot_factory=lambda *a: asyncio.sleep(0, result=None),  # type: ignore[arg-type]
        current_user_id=lambda: "u-e2e",
        node_gateway=gateway,
        resolve_execution_node=lambda t, u, nid: {"node": {"nodeId": "node-local", "name": "本机", "osName": "posix", "status": "online"}},
        resolve_project_environment=lambda t, p, eid: {
            "environment": {"id": "env-e2e", "name": "本地", "baseUrl": f"http://127.0.0.1:{port}", "testAccounts": []},
            "outboundTargets": [],
        },
    )
    tools = {t.name: t for t in build_ui_browser_tools(deps=deps, default_project_version=lambda t, p: "pv-1", session_manager=manager)}

    async def _run() -> None:
        opened = await tools[UI_BROWSER_OPEN_TOOL_NAME].handler(
            tools[UI_BROWSER_OPEN_TOOL_NAME].input_model(
                environmentId="env-e2e", nodeId="node-local", headless=True, captureScreenshot=True
            )
        )
        assert opened["ok"] is True, opened
        sid = opened["exploreSessionId"]
        assert opened.get("hasScreenshot") is True
        img_bytes = base64.b64decode(opened["_multimodalImages"][0]["dataB64"])
        assert img_bytes[:2] == b"\xff\xd8"  # valid JPEG header

        by_id = {e["locator"]["value"]: e["ref"] for e in opened["elements"]}
        assert "#loginEmail" in by_id
        assert "#loginPassword" in by_id
        assert "#submitBtn" in by_id

        # Step 1: fill email
        r1 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="fill", ref=by_id["#loginEmail"], value="qa@example.com", name="填写邮箱"
            )
        )
        assert r1["ok"] is True, r1

        # Step 2: fill password
        r2 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="fill", ref=by_id["#loginPassword"], value="Pass123!", name="填写密码"
            )
        )
        assert r2["ok"] is True, r2

        # Step 3: click spaced Ant Design button "登 录"
        r3 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="click", ref=by_id["#submitBtn"], name="点击登录"
            )
        )
        assert r3["ok"] is True, r3
        assert "/dashboard" in r3["url"]
        dash_by_id = {e["locator"]["value"]: e["ref"] for e in r3["elements"]}
        assert "#openModalBtn" in dash_by_id

        # Step 4: open modal (verify overlay elements are surfaced & prioritized)
        r4 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="click", ref=dash_by_id["#openModalBtn"], name="点击新建项目"
            )
        )
        assert r4["ok"] is True, r4
        modal_els = {e["locator"]["value"]: e for e in r4["elements"]}
        assert "#projNameInput" in modal_els and modal_els["#projNameInput"].get("inOverlay") is True
        assert "#confirmCreateBtn" in modal_els

        # Step 5: fill project name inside modal
        r5 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="fill", ref=modal_els["#projNameInput"]["ref"], value="自动化长流程项目", name="填写项目名"
            )
        )
        assert r5["ok"] is True, r5

        # Step 6: confirm create
        r6 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid, action="click", ref=modal_els["#confirmCreateBtn"]["ref"], name="点击确定"
            )
        )
        assert r6["ok"] is True, r6

        # Step 7: assert newly created project appears
        r7 = await tools[UI_BROWSER_STEP_TOOL_NAME].handler(
            tools[UI_BROWSER_STEP_TOOL_NAME].input_model(
                exploreSessionId=sid,
                action="assert",
                assertType="textContains",
                locator={"strategy": "css", "value": "#projectList"},
                expected="自动化长流程项目",
                name="校验项目创建成功",
            )
        )
        assert r7["ok"] is True, r7

        # Save all 8 verified recorded steps (1 goto + 7 live steps) and auto-close browser
        saved = await tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].handler(
            tools[UI_BROWSER_SAVE_CASE_TOOL_NAME].input_model(
                exploreSessionId=sid,
                name="登录后新建项目完整链路",
                module="项目管理",
                priority="P0",
            )
        )
        assert saved["ok"] is True, saved
        assert saved["verifiedStepCount"] == 8
        assert saved["browserClosed"] is True
        assert len(saved_cases) == 1
        assert [s["action"] for s in saved_cases[0]["steps"]] == [
            "goto", "fill", "fill", "click", "click", "fill", "click", "assert"
        ]

    try:
        asyncio.run(_run())
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_browser_network_capture_deduplicates_redacts_and_skips_ui_step_recording() -> None:
    """Playwright 网络捕获归并：按 (method, path) 去重、脱敏敏感参数与会话凭据，且 action='network' 不污染 UI 录制步骤。"""
    from wharttest_ai.ui_browser_session import BrowserExploreSession

    async def _noop() -> None:
        return None

    async def _run() -> None:
        mgr = NodeBrowserSessionManager()
        task = asyncio.create_task(_noop())
        session = BrowserExploreSession(
            session_id="uib-net-1",
            tenant_id="t-1",
            project_id="p-1",
            user_id="u-1",
            node_id="n-1",
            node_name="node-1",
            os_name="linux",
            environment_id="env-1",
            base_url="http://127.0.0.1:8080",
            headless=True,
            workdir="/tmp",
            session_dir="/tmp/uib-net-1",
            node_exe="node",
            playwright_hint="",
            browser_exe="",
            allowed_targets=("127.0.0.1",),
            variables={},
            secrets={"TopSecretPass!99"},
            exec_id="exec-1",
            daemon_task=task,
            daemon_started_at=0.0,
            current_url="http://127.0.0.1:8080/dashboard",
            last_title="控制台",
            recorded_steps=[{"stepIndex": 1, "action": "goto", "name": "打开首页", "value": "/"}],
        )

        delta1 = mgr._record_network_requests(
            session,
            [
                {
                    "method": "POST",
                    "path": "/api/v1/auth/login",
                    "status": 200,
                    "query": [{"key": "token", "value": "raw-tok"}, {"key": "locale", "value": "zh"}],
                    "requestContentType": "application/json",
                    "requestBodyPreview": '{"user":"admin","pwd":"TopSecretPass!99"}',
                    "responseContentType": "application/json",
                    "responseBodyPreview": '{"ok":true}',
                },
                {
                    "method": "GET",
                    "path": "/api/v1/projects",
                    "status": 200,
                    "query": [{"key": "page", "value": "1"}],
                },
            ],
        )
        assert len(delta1) == 2
        assert delta1[0]["query"][0] == {"key": "token", "value": "***"}
        assert "TopSecretPass!99" not in delta1[0]["requestBodyPreview"]

        # Duplicate endpoint increments hitCount & merges statuses without creating duplicate rows.
        mgr._record_network_requests(
            session,
            [{"method": "get", "path": "/api/v1/projects", "status": 304}],
        )
        assert len(session.captured_apis) == 2
        proj_api = session.captured_apis[("GET", "/api/v1/projects")]
        assert proj_api["hitCount"] == 2
        assert proj_api["statuses"] == [200, 304]

        # action="network" returns deduplicated capturedApis without touching recorded_steps.
        net_res = await mgr.execute_step(node_gateway=None, session=session, action="network")
        assert net_res["ok"] is True
        assert net_res["capturedApiCount"] == 2
        assert len(net_res["capturedApis"]) == 2
        assert net_res["recordedStepIndex"] is None
        assert net_res["recordedStepsTotal"] == 1
        assert len(session.recorded_steps) == 1
        await task

    asyncio.run(_run())
