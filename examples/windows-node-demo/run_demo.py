"""One-click end-to-end demo: Server-side AgentScope Loop -> WSS Node Tunnel -> Local Windows Host.

Run from the repository root:
    .venv\\Scripts\\python.exe examples\\windows-node-demo\\run_demo.py
    # Or with a real OpenAI-compatible LLM:
    .venv\\Scripts\\python.exe examples\\windows-node-demo\\run_demo.py --base-url https://api.deepseek.com/v1 --api-key sk-... --model deepseek-chat
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from node_agent import LocalNodeExecutor, register_node_token, run_node_loop  # noqa: E402
from wharttest_server import create_app  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _sse_line(payload: dict[str, Any]) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _build_mock_openai_app(workspace: Path) -> FastAPI:
    """Minimal OpenAI-compatible SSE server scripting a 3-step Windows tool demo."""
    mock_app = FastAPI()
    step_counter = {"n": 0}
    target_file = str(workspace / "windows_demo_probe.txt")

    @mock_app.post("/v1/chat/completions")
    async def chat_completions(request: Request) -> StreamingResponse:
        _ = await request.json()
        step_counter["n"] += 1
        step = step_counter["n"]

        async def _stream():
            if step == 1:
                tool_args = json.dumps(
                    {
                        "command": "$PSVersionTable.PSVersion.ToString(); [System.Environment]::OSVersion.VersionString; Get-Location | Select-Object -ExpandProperty Path",
                        "description": "Inspect local Windows PowerShell version, OS, and working directory",
                    },
                    ensure_ascii=False,
                )
                yield _sse_line(
                    {
                        "id": "demo-1",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_ps_1",
                                            "type": "function",
                                            "function": {"name": "PowerShell", "arguments": tool_args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "demo-1",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 35, "total_tokens": 155},
                    }
                )
            elif step == 2:
                write_args = json.dumps(
                    {
                        "file_path": target_file,
                        "content": "WHartTest 3.0 Windows Node Tunnel Demo\nExecuted directly on local Windows host!\n",
                    },
                    ensure_ascii=False,
                )
                yield _sse_line(
                    {
                        "id": "demo-2",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_write_2",
                                            "type": "function",
                                            "function": {"name": "Write", "arguments": write_args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "demo-2",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 180, "completion_tokens": 40, "total_tokens": 220},
                    }
                )
            elif step == 3:
                read_args = json.dumps({"file_path": target_file}, ensure_ascii=False)
                yield _sse_line(
                    {
                        "id": "demo-3",
                        "object": "chat.completion.chunk",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_read_3",
                                            "type": "function",
                                            "function": {"name": "Read", "arguments": read_args},
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield _sse_line(
                    {
                        "id": "demo-3",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 220, "completion_tokens": 20, "total_tokens": 240},
                    }
                )
            else:
                text = (
                    "已完成本地 Windows 宿主机验证：已通过 PowerShell 采集本机环境信息，"
                    f"并成功写入且回读校验文件 `{target_file}`。"
                )
                yield _sse_line(
                    {
                        "id": "demo-4",
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 260, "completion_tokens": 45, "total_tokens": 305},
                    }
                )
            yield "data: [DONE]\n\n"

        return StreamingResponse(_stream(), media_type="text/event-stream")

    return mock_app


async def _consume_sse(client: httpx.AsyncClient, url: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    async with client.stream("POST", url, json=body, timeout=120.0) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                continue
            raw = line[6:].strip()
            if not raw or raw == "[DONE]":
                continue
            evt = json.loads(raw)
            events.append(evt)
            etype = evt.get("type")
            if etype == "delta" and evt.get("content"):
                print(evt["content"], end="", flush=True)
            elif etype == "tool_call":
                tc = evt.get("toolCall") or {}
                print(f"\n[tool] {tc.get('name')} status={tc.get('status')} args={tc.get('arguments')}", flush=True)
                if tc.get("output"):
                    print(f"[output]\n{tc['output'][:600]}", flush=True)
            elif etype == "approval_requested":
                apr = evt.get("approval") or {}
                print(f"\n[approval_requested] requestId={apr.get('requestId')} tool={apr.get('tool')}", flush=True)
    print("", flush=True)
    return events


async def main_async(args: argparse.Namespace) -> None:
    workspace = Path(args.workdir).resolve() if args.workdir else Path(tempfile.mkdtemp(prefix="wharttest-win-demo-"))
    workspace.mkdir(parents=True, exist_ok=True)
    print(f"[demo] Local Windows workspace: {workspace}")

    server_port = _free_port()
    server_url = f"http://127.0.0.1:{server_port}"
    control_app = create_app(database_url=":memory:", require_auth=False)

    mock_server: uvicorn.Server | None = None
    mock_task: asyncio.Task[Any] | None = None
    if args.base_url:
        llm_base_url = args.base_url
        llm_api_key = args.api_key or "sk-live"
        llm_model = args.model or "gpt-4o-mini"
    else:
        mock_port = _free_port()
        llm_base_url = f"http://127.0.0.1:{mock_port}/v1"
        llm_api_key = "sk-demo-mock"
        llm_model = "demo-windows-agent"
        mock_cfg = uvicorn.Config(_build_mock_openai_app(workspace), host="127.0.0.1", port=mock_port, log_level="warning")
        mock_server = uvicorn.Server(mock_cfg)
        mock_task = asyncio.create_task(mock_server.serve())

    ctrl_cfg = uvicorn.Config(control_app, host="127.0.0.1", port=server_port, log_level="warning")
    ctrl_server = uvicorn.Server(ctrl_cfg)
    ctrl_task = asyncio.create_task(ctrl_server.serve())

    stop_node = asyncio.Event()
    node_task: asyncio.Task[Any] | None = None
    try:
        async with httpx.AsyncClient(base_url=server_url, timeout=30.0) as client:
            for _ in range(50):
                try:
                    if (await client.get("/api/health")).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.1)

            # 1. Configure model in WHartTest AI Gateway
            await client.post(
                "/api/v1/ai/models",
                json={
                    "id": "win-demo-model",
                    "name": "Windows Demo LLM",
                    "provider": "OpenAI",
                    "modelId": llm_model,
                    "baseUrl": llm_base_url,
                    "apiKey": llm_api_key,
                    "enabled": True,
                    "isDefault": True,
                },
            )

            # 2. Mint node registration token & connect local Windows node daemon over WebSocket
            tok_resp = (await client.post("/api/v1/nodes/tokens", json={"label": "my-windows-pc"})).json()
            reg = await register_node_token(server_url, tok_resp["registrationToken"], name=f"local-win-{os.environ.get('COMPUTERNAME', 'pc')}")
            executor = LocalNodeExecutor(allowed_roots=[str(workspace)], workdir=str(workspace))
            connected_evt = asyncio.Event()
            node_task = asyncio.create_task(
                run_node_loop(
                    server_url=server_url,
                    node_token=reg["nodeToken"],
                    executor=executor,
                    name=reg["name"],
                    stop_event=stop_node,
                    on_connected=connected_evt,
                )
            )
            await asyncio.wait_for(connected_evt.wait(), timeout=10.0)
            nodes = (await client.get("/api/v1/nodes")).json()["items"]
            print(f"[demo] Connected Windows node: {nodes[0]['nodeId']} ({nodes[0]['distro']} / {nodes[0]['arch']})")

            # 3. Create chat session bound to this Windows node & run Agent Loop
            sess = (
                await client.post(
                    "/api/v1/chat/sessions",
                    json={
                        "title": "Windows 本地环境 Demo",
                        "executionTarget": {"mode": "node", "nodeId": nodes[0]["nodeId"]},
                    },
                )
            ).json()
            prompt = args.prompt or "检查我本地 Windows 环境信息，并在工作区创建再读取 demo 探针文件。"
            print(f"\n[user] {prompt}")
            events = await _consume_sse(
                client,
                f"/api/v1/chat/sessions/{sess['id']}/messages/stream",
                {"content": prompt, "model": "win-demo-model"},
            )

            # 4. Handle high-risk tool approval loop (PowerShell requires approval by default)
            while True:
                pending = [e["approval"] for e in events if e.get("type") == "approval_requested"]
                if not pending:
                    break
                req_id = pending[-1]["requestId"]
                if not args.auto_approve:
                    ans = input(f"\nApprove tool execution {pending[-1].get('tool')}? [Y/n]: ").strip().lower()
                    decision = "deny" if ans in ("n", "no") else "allow"
                else:
                    decision = "allow"
                print(f"[demo] Submitting approval decision={decision} for {req_id}")
                events = await _consume_sse(
                    client,
                    f"/api/v1/chat/sessions/{sess['id']}/approvals/{req_id}/stream",
                    {"decision": decision, "reason": "Windows demo approved"},
                )
    finally:
        stop_node.set()
        if node_task is not None:
            node_task.cancel()
            await asyncio.gather(node_task, return_exceptions=True)
        ctrl_server.should_exit = True
        await asyncio.gather(ctrl_task, return_exceptions=True)
        if mock_server is not None and mock_task is not None:
            mock_server.should_exit = True
            await asyncio.gather(mock_task, return_exceptions=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Run WHartTest Server + Local Windows Node Demo")
    parser.add_argument("--workdir", default="", help="Local Windows folder exposed to the node")
    parser.add_argument("--base-url", default="", help="Optional real OpenAI-compatible base URL")
    parser.add_argument("--api-key", default="", help="API key for --base-url")
    parser.add_argument("--model", default="", help="Model ID for --base-url")
    parser.add_argument("--prompt", default="", help="Custom prompt to send to the agent")
    parser.add_argument("--auto-approve", action="store_true", help="Automatically approve PowerShell tool calls")
    args = parser.parse_args()
    asyncio.run(main_async(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
