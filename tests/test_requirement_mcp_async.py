"""远程 MCP 通道下 wharttest__requirement_generate 的异步句柄与 wharttest__requirement_job_get 回归。"""

from __future__ import annotations

import asyncio
from typing import Any

from wharttest_ai import (
    REQUIREMENT_GENERATE_TOOL_NAME,
    REQUIREMENT_JOB_GET_TOOL_NAME,
    build_requirement_tools,
    platform_mcp_call_channel,
)
from wharttest_ai.domain_plugin_common import DomainDeps
from wharttest_ai.tool_progress import report_tool_progress


class _FakeOneShot:
    def __init__(self, text: str) -> None:
        self._text = text

    def model_key(self) -> str:
        return "fake-model"

    async def __call__(self, inp: Any) -> Any:
        _ = inp
        return type("Out", (), {"text": self._text, "model_name": "fake-model"})()


def _make_tools(
    *,
    gate: asyncio.Event | None = None,
    user_holder: list[str] | None = None,
    project_seen: list[str] | None = None,
    fail_apply: bool = False,
) -> tuple[Any, Any]:
    holder = user_holder if user_holder is not None else ["u-alice"]

    async def _invoke(
        plugin_id: str,
        action: str,
        payload: dict[str, Any],
        *,
        project_id: str,
        method: str = "POST",
    ) -> dict[str, Any]:
        _ = plugin_id, method
        if project_seen is not None:
            project_seen.append(project_id)
        if action == "documents/list":
            return {"ok": True, "items": []}
        if action == "documents/import":
            return {"ok": True, "document": {"id": "doc-1", "name": "AI 生成需求"}, "versionId": "dv-1"}
        if action == "ai/prepare-split":
            if "parseRawText" in payload:
                return {
                    "ok": True,
                    "candidates": [
                        {
                            "name": "登录模块",
                            "confidence": 90,
                            "requirements": [
                                {"title": "用户登录", "priority": "P0", "changeType": "added"}
                            ],
                        }
                    ],
                }
            if gate is not None:
                await report_tool_progress("拆解中 第 1/1 批（模块「登录模块」）")
                await gate.wait()
            return {"ok": True, "versionId": "dv-1", "mode": "full", "systemPrompt": "s", "prompt": "p"}
        if action == "modules/apply-ai-split":
            if fail_apply:
                return {"ok": False, "code": "store_failed", "message": "落库失败"}
            return {
                "ok": True,
                "createdRequirementCount": 1,
                "updatedRequirementCount": 0,
                "createdModuleCount": 1,
                "archivedRequirementCount": 0,
            }
        if action == "requirements/list":
            return {
                "ok": True,
                "items": [{"id": "req-1", "code": "REQ-1", "title": "用户登录", "moduleName": "登录模块"}],
            }
        return {"ok": True}

    def _resolve(requested_project_id: str | None = None) -> tuple[str, str, str]:
        return ("t-1", requested_project_id or "proj-a", "项目 A")

    async def _one_shot_factory(tenant_id: str, project_id: str) -> _FakeOneShot:
        _ = tenant_id, project_id
        return _FakeOneShot("{}")

    deps = DomainDeps(
        resolve_project_context=_resolve,
        invoke_plugin_action=_invoke,
        one_shot_factory=_one_shot_factory,
        current_user_id=lambda: holder[0],
    )
    tools = {t.name: t for t in build_requirement_tools(deps=deps)}
    return tools[REQUIREMENT_GENERATE_TOOL_NAME], tools[REQUIREMENT_JOB_GET_TOOL_NAME]


def test_requirement_generate_remote_mcp_returns_async_handle_and_completes() -> None:
    async def _run() -> None:
        gate = asyncio.Event()
        user_holder = ["u-alice"]
        project_seen: list[str] = []
        gen_tool, job_get_tool = _make_tools(
            gate=gate, user_holder=user_holder, project_seen=project_seen
        )

        # 远程 MCP 通道：立即返回任务句柄，不阻塞等待 gate。
        with platform_mcp_call_channel():
            handle = await gen_tool.handler(
                gen_tool.input_model(projectId="proj-target", content="# 登录\n支持账号登录")
            )
        assert handle["ok"] is True
        assert handle["accepted"] is True
        assert handle["status"] == "running"
        assert handle["projectId"] == "proj-target"
        job_id = handle["jobId"]

        # 给后台任务一个调度拍，确认停在 gate 上、running 态可读到最新进度。
        await asyncio.sleep(0.05)
        running = await job_get_tool.handler(job_get_tool.input_model(jobId=job_id))
        assert running["ok"] is True
        assert running["status"] == "running"
        assert "登录模块" in running["progress"]

        # 跨用户 fail-closed：看不到他人的任务。
        user_holder[0] = "u-bob"
        denied = await job_get_tool.handler(job_get_tool.input_model(jobId=job_id))
        assert denied["ok"] is False
        assert denied["code"] == "job_not_found"

        # 显式传错 projectId 同样 fail-closed。
        user_holder[0] = "u-alice"
        wrong_proj = await job_get_tool.handler(
            job_get_tool.input_model(jobId=job_id, projectId="proj-other")
        )
        assert wrong_proj["ok"] is False
        assert wrong_proj["code"] == "job_not_found"

        # 放行 gate，等后台任务完成；全程只写入最初锁定的 proj-target。
        gate.set()
        done: dict[str, Any] = {}
        for _ in range(40):
            done = await job_get_tool.handler(
                job_get_tool.input_model(jobId=job_id, projectId="proj-target")
            )
            if done.get("status") != "running":
                break
            await asyncio.sleep(0.02)

        assert done["ok"] is True
        assert done["status"] == "completed"
        assert done["projectId"] == "proj-target"
        assert done["createdRequirementCount"] == 1
        assert set(project_seen) == {"proj-target"}

    asyncio.run(_run())


def test_requirement_generate_in_process_remains_blocking() -> None:
    async def _run() -> None:
        gen_tool, _job_get_tool = _make_tools()
        res = await gen_tool.handler(
            gen_tool.input_model(projectId="proj-sync", content="# 登录\n支持账号登录")
        )
        assert res["ok"] is True
        assert "accepted" not in res
        assert res["projectId"] == "proj-sync"
        assert res["createdRequirementCount"] == 1

    asyncio.run(_run())
