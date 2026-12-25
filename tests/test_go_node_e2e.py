from __future__ import annotations

import asyncio
import base64
import os
import re
import shutil
import socket
import stat
import subprocess
from pathlib import Path

import httpx
import pytest
import uvicorn
from wharttest_contracts import ServiceError
from wharttest_server import create_app

pytestmark = pytest.mark.heavy

REPO_ROOT = Path(__file__).resolve().parents[1]
GO_NODE_DIR = REPO_ROOT / "apps" / "node"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _stop_process(proc: subprocess.Popen[str] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


@pytest.mark.asyncio
async def test_go_node_daemon_join_rpc_reconnect_and_revoke(tmp_path: Path) -> None:
    if shutil.which("go") is None:
        pytest.skip("go toolchain unavailable in PATH")

    bin_name = "wharttest-node.exe" if os.name == "nt" else "wharttest-node"
    bin_path = tmp_path / bin_name
    build = subprocess.run(
        ["go", "build", "-o", str(bin_path), "./cmd/wharttest-node"],
        cwd=GO_NODE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"go build failed:\n{build.stderr}\n{build.stdout}"

    workspace = tmp_path / "go-node-ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("top-secret", encoding="utf-8")
    state_file = tmp_path / "state" / "node.json"

    port = _free_port()
    ctrl_url = f"http://127.0.0.1:{port}"
    control_app = create_app(database_url=":memory:", require_auth=False)
    ctrl_server = uvicorn.Server(uvicorn.Config(control_app, host="127.0.0.1", port=port, log_level="warning"))
    ctrl_task = asyncio.create_task(ctrl_server.serve())

    proc1: subprocess.Popen[str] | None = None
    proc2: subprocess.Popen[str] | None = None

    try:
        async with httpx.AsyncClient(base_url=ctrl_url, timeout=15.0) as client:
            for _ in range(50):
                try:
                    if (await client.get("/api/health")).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.05)

            tok_resp = await client.post("/api/v1/nodes/tokens", json={"label": "go-node-e2e"})
            assert tok_resp.status_code == 200, tok_resp.text
            reg_token = tok_resp.json()["registrationToken"]

            proc1 = subprocess.Popen(
                [
                    str(bin_path),
                    "join",
                    "--server",
                    ctrl_url,
                    "--token",
                    reg_token,
                    "--root",
                    str(workspace),
                    "--state-file",
                    str(state_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            node_entry: dict | None = None
            for _ in range(100):
                if proc1.poll() is not None:
                    out, err = proc1.communicate()
                    pytest.fail(f"wharttest-node join exited unexpectedly ({proc1.returncode}):\n{err}\n{out}")
                nodes = (await client.get("/api/v1/nodes?online_only=true")).json()["items"]
                if nodes:
                    node_entry = nodes[0]
                    break
                await asyncio.sleep(0.1)

            assert node_entry is not None, "Go node never became online"
            node_id = node_entry["nodeId"]
            assert node_entry["name"] == "go-node-e2e"
            assert str(workspace.resolve()) in node_entry["allowedRoots"]
            assert node_entry["capabilities"] == ["shell", "fs"]

            # Bind node to active project policy.
            projects = (await client.get("/api/v1/projects")).json()
            current_pid = projects["currentProjectId"]
            bind_resp = await client.put(
                f"/api/v1/projects/{current_pid}/policy",
                json={"nodes": {"allowedNodeIds": [node_id]}},
            )
            assert bind_resp.status_code == 200, bind_resp.text

            gw = control_app.state.runtime.node_gateway

            # 1. File system round-trip & Path Jail.
            cwd_res = await gw.call_node(node_id, "fs.getcwd", tenant_id="t-1")
            assert cwd_res["cwd"] == str(workspace.resolve())

            payload_b64 = base64.b64encode(b"go-node-ok").decode("ascii")
            write_res = await gw.call_node(
                node_id,
                "fs.write",
                {"path": "sub/hello.txt", "contentB64": payload_b64},
                tenant_id="t-1",
            )
            assert write_res["ok"] is True
            assert (workspace / "sub" / "hello.txt").read_bytes() == b"go-node-ok"

            read_res = await gw.call_node(node_id, "fs.read", {"path": "sub/hello.txt"}, tenant_id="t-1")
            assert base64.b64decode(read_res["contentB64"]) == b"go-node-ok"

            stat_res = await gw.call_node(node_id, "fs.stat", {"path": "sub/hello.txt"}, tenant_id="t-1")
            assert stat_res["exists"] is True and stat_res["isDir"] is False and stat_res["sizeBytes"] == 10

            # Escaping symlink must fail fs.read and stay hidden in fs.list.
            escape_link = workspace / "leak.txt"
            escape_link.symlink_to(outside)

            with pytest.raises(ServiceError) as outside_err:
                await gw.call_node(node_id, "fs.read", {"path": str(outside)}, tenant_id="t-1")
            assert outside_err.value.code == "node_policy_denied"

            with pytest.raises(ServiceError) as sym_err:
                await gw.call_node(node_id, "fs.read", {"path": "leak.txt"}, tenant_id="t-1")
            assert sym_err.value.code == "node_policy_denied"

            list_res = await gw.call_node(node_id, "fs.list", {"path": "", "recursive": False}, tenant_id="t-1")
            entry_names = [item["name"] for item in list_res["entries"]]
            assert entry_names == ["sub"], entry_names

            with pytest.raises(ServiceError) as del_root_err:
                await gw.call_node(node_id, "fs.delete", {"path": str(workspace)}, tenant_id="t-1")
            assert del_root_err.value.code == "node_policy_denied"

            del_res = await gw.call_node(node_id, "fs.delete", {"path": "sub"}, tenant_id="t-1")
            assert del_res["ok"] is True
            assert not (workspace / "sub").exists()

            # 2. Shell execution, denylist guard, and exec.kill process-tree cancellation.
            sh_cmd = ["cmd", "/c", "echo GO_EXEC_OK"] if os.name == "nt" else ["sh", "-c", "echo GO_EXEC_OK"]
            exec_res = await gw.call_node(
                node_id,
                "exec.run",
                {"command": sh_cmd, "timeoutMs": 5000},
                tenant_id="t-1",
            )
            assert exec_res["exitCode"] == 0
            assert "GO_EXEC_OK" in base64.b64decode(exec_res["stdoutB64"]).decode("utf-8")

            with pytest.raises(ServiceError) as deny_err:
                await gw.call_node(
                    node_id,
                    "exec.run",
                    {"command": ["sh", "-c", "rm -rf /"], "timeoutMs": 5000},
                    tenant_id="t-1",
                )
            assert deny_err.value.code == "node_policy_denied"

            sleep_cmd = (
                ["powershell", "-Command", "Start-Sleep -Seconds 30"]
                if os.name == "nt"
                else ["sh", "-c", "sleep 30"]
            )
            sleep_task = asyncio.create_task(
                gw.call_node(
                    node_id,
                    "exec.run",
                    {"execId": "go-kill-1", "command": sleep_cmd, "timeoutMs": 60000},
                    tenant_id="t-1",
                    timeout=30.0,
                )
            )
            await asyncio.sleep(0.3)
            kill_res = await gw.call_node(
                node_id,
                "exec.kill",
                {"execId": "go-kill-1"},
                tenant_id="t-1",
            )
            assert kill_res["ok"] is True
            killed_result = await asyncio.wait_for(sleep_task, timeout=5.0)
            assert killed_result["exitCode"] == -1

            # 3. Verify saved state file permissions and restart reconnect via `run`.
            assert state_file.is_file()
            if os.name != "nt":
                assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

            _stop_process(proc1)
            proc1 = None

            for _ in range(50):
                offline_check = (await client.get("/api/v1/nodes?online_only=true")).json()["items"]
                if not offline_check:
                    break
                await asyncio.sleep(0.05)

            proc2 = subprocess.Popen(
                [
                    str(bin_path),
                    "run",
                    "--state-file",
                    str(state_file),
                    "--root",
                    str(workspace),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            reconnected = None
            for _ in range(100):
                if proc2.poll() is not None:
                    out, err = proc2.communicate()
                    pytest.fail(f"wharttest-node run exited prematurely ({proc2.returncode}):\n{err}\n{out}")
                online_nodes = (await client.get("/api/v1/nodes?online_only=true")).json()["items"]
                if online_nodes:
                    reconnected = online_nodes[0]
                    break
                await asyncio.sleep(0.1)

            assert reconnected is not None
            assert reconnected["nodeId"] == node_id
            cwd2 = await gw.call_node(node_id, "fs.getcwd", tenant_id="t-1")
            assert cwd2["cwd"] == str(workspace.resolve())

            # Audit log captured RPC calls cleanly.
            oplogs = (await client.get("/api/v1/security/oplogs?module=nodes")).json()["items"]
            actions = {item["action"] for item in oplogs}
            assert "node.fs.write" in actions
            assert "node.exec.run" in actions

            # 4. Revocation causes Go daemon to stop reconnecting cleanly (4401).
            del_node = await client.delete(f"/api/v1/nodes/{node_id}")
            assert del_node.status_code == 200
            exit_code = await asyncio.wait_for(asyncio.to_thread(proc2.wait), timeout=10.0)
            assert exit_code != 0
            proc2 = None
    finally:
        _stop_process(proc1)
        _stop_process(proc2)
        ctrl_server.should_exit = True
        await asyncio.gather(ctrl_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_go_node_local_web_ui_connect_and_shutdown(tmp_path: Path) -> None:
    if shutil.which("go") is None:
        pytest.skip("go toolchain unavailable in PATH")

    bin_name = "wharttest-node.exe" if os.name == "nt" else "wharttest-node"
    bin_path = tmp_path / bin_name
    build = subprocess.run(
        ["go", "build", "-o", str(bin_path), "./cmd/wharttest-node"],
        cwd=GO_NODE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"go build failed:\n{build.stderr}\n{build.stdout}"

    # Verify non-TTY headless 0-arg execution prints usage and exits cleanly with 2.
    headless_env = dict(os.environ)
    headless_env["WHARTTEST_NODE_HEADLESS"] = "1"
    zero_non_tty = subprocess.run(
        [str(bin_path)],
        env=headless_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert zero_non_tty.returncode == 2
    assert "Usage:" in zero_non_tty.stderr

    workspace = tmp_path / "ui-ws"
    workspace.mkdir()
    state_file = tmp_path / "ui-state" / "state.json"
    policy_file = tmp_path / "ui-state" / "node-policy.yaml"

    port = _free_port()
    ctrl_url = f"http://127.0.0.1:{port}"
    control_app = create_app(database_url=":memory:", require_auth=False)
    ctrl_server = uvicorn.Server(uvicorn.Config(control_app, host="127.0.0.1", port=port, log_level="warning"))
    ctrl_task = asyncio.create_task(ctrl_server.serve())

    ui_proc: subprocess.Popen[str] | None = None
    try:
        async with httpx.AsyncClient(base_url=ctrl_url, timeout=15.0) as ctrl_client:
            for _ in range(50):
                try:
                    if (await ctrl_client.get("/api/health")).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.05)

            tok_resp = await ctrl_client.post("/api/v1/nodes/tokens", json={"label": "go-ui-node"})
            assert tok_resp.status_code == 200, tok_resp.text
            reg_token = tok_resp.json()["registrationToken"]

            ui_proc = subprocess.Popen(
                [
                    str(bin_path),
                    "ui",
                    "--no-browser",
                    "--state-file",
                    str(state_file),
                    "--config",
                    str(policy_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            assert ui_proc.stdout is not None
            launch_line = await asyncio.wait_for(asyncio.to_thread(ui_proc.stdout.readline), timeout=10.0)
            m = re.search(r"(http://127\.0\.0\.1:\d+/\?token=[0-9a-f]+)", launch_line)
            assert m is not None, f"unexpected launch output: {launch_line!r}"
            launch_url = m.group(1)
            base_url = launch_url.split("?", 1)[0].rstrip("/")

            async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as ui_client:
                unauth = await ui_client.get(f"{base_url}/api/status")
                assert unauth.status_code == 403

                page = await ui_client.get(launch_url)
                assert page.status_code == 200
                assert "color-scheme" in page.text

                connect_resp = await ui_client.post(
                    f"{base_url}/api/connect",
                    json={
                        "server": ctrl_url,
                        "registrationToken": reg_token,
                        "allowedRoots": [str(workspace)],
                        "readOnly": False,
                        "allowShell": True,
                    },
                )
                assert connect_resp.status_code == 200, connect_resp.text
                assert "nodeToken" not in connect_resp.text

                snap: dict | None = None
                for _ in range(100):
                    st = (await ui_client.get(f"{base_url}/api/status")).json()
                    if st["status"] == "online":
                        snap = st
                        break
                    await asyncio.sleep(0.05)
                assert snap is not None
                assert snap["hasSavedCredential"] is True

                nodes = (await ctrl_client.get("/api/v1/nodes?online_only=true")).json()["items"]
                assert len(nodes) == 1
                assert nodes[0]["nodeId"] == snap["nodeId"]
                assert nodes[0]["name"] == "go-ui-node"

                shut = await ui_client.post(f"{base_url}/api/shutdown", json={})
                assert shut.status_code == 200
                assert shut.json()["ok"] is True

                exit_code = await asyncio.wait_for(asyncio.to_thread(ui_proc.wait), timeout=8.0)
                assert exit_code == 0
                ui_proc = None
    finally:
        _stop_process(ui_proc)
        ctrl_server.should_exit = True
        await asyncio.gather(ctrl_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_go_node_second_instance_takeover_whtest761(tmp_path: Path) -> None:
    """WHTEST-761: starting a second instance with the same saved credential while the
    first is still running must take over the tunnel. The superseded instance stops
    reconnecting and exits cleanly; the new instance stays online (no reconnect fight)."""
    if shutil.which("go") is None:
        pytest.skip("go toolchain unavailable in PATH")

    bin_name = "wharttest-node.exe" if os.name == "nt" else "wharttest-node"
    bin_path = tmp_path / bin_name
    build = subprocess.run(
        ["go", "build", "-o", str(bin_path), "./cmd/wharttest-node"],
        cwd=GO_NODE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert build.returncode == 0, f"go build failed:\n{build.stderr}\n{build.stdout}"

    workspace = tmp_path / "takeover-ws"
    workspace.mkdir()
    state_file = tmp_path / "state" / "node.json"

    port = _free_port()
    ctrl_url = f"http://127.0.0.1:{port}"
    control_app = create_app(database_url=":memory:", require_auth=False)
    ctrl_server = uvicorn.Server(uvicorn.Config(control_app, host="127.0.0.1", port=port, log_level="warning"))
    ctrl_task = asyncio.create_task(ctrl_server.serve())

    proc1: subprocess.Popen[str] | None = None
    proc2: subprocess.Popen[str] | None = None

    try:
        async with httpx.AsyncClient(base_url=ctrl_url, timeout=15.0) as client:
            for _ in range(50):
                try:
                    if (await client.get("/api/health")).status_code == 200:
                        break
                except Exception:
                    await asyncio.sleep(0.05)

            tok_resp = await client.post("/api/v1/nodes/tokens", json={"label": "takeover-761"})
            assert tok_resp.status_code == 200, tok_resp.text
            reg_token = tok_resp.json()["registrationToken"]

            proc1 = subprocess.Popen(
                [
                    str(bin_path),
                    "join",
                    "--server",
                    ctrl_url,
                    "--token",
                    reg_token,
                    "--root",
                    str(workspace),
                    "--state-file",
                    str(state_file),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            node_id = ""
            for _ in range(100):
                if proc1.poll() is not None:
                    out, err = proc1.communicate()
                    pytest.fail(f"first instance exited unexpectedly ({proc1.returncode}):\n{err}\n{out}")
                nodes = (await client.get("/api/v1/nodes?online_only=true")).json()["items"]
                if nodes:
                    node_id = nodes[0]["nodeId"]
                    break
                await asyncio.sleep(0.1)
            assert node_id, "first instance never became online"

            # Second instance reuses the same saved credential while the first still runs.
            proc2 = subprocess.Popen(
                [
                    str(bin_path),
                    "run",
                    "--state-file",
                    str(state_file),
                    "--root",
                    str(workspace),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            # The superseded first instance must stop reconnecting and exit cleanly (4409).
            exit_code = await asyncio.wait_for(asyncio.to_thread(proc1.wait), timeout=15.0)
            out1, err1 = proc1.communicate()
            proc1 = None
            assert exit_code == 0, f"superseded instance should exit cleanly:\n{err1}\n{out1}"
            assert "replaced" in err1, err1

            # The new instance must stay online continuously (no reconnect ping-pong).
            for _ in range(20):
                assert proc2.poll() is None, "second instance exited during stability window"
                items = (await client.get("/api/v1/nodes?online_only=true")).json()["items"]
                assert len(items) == 1 and items[0]["nodeId"] == node_id, items
                await asyncio.sleep(0.15)

            gw = control_app.state.runtime.node_gateway
            cwd = await gw.call_node(node_id, "fs.getcwd", tenant_id="t-1")
            assert cwd["cwd"] == str(workspace.resolve())

            _stop_process(proc2)
            out2, err2 = proc2.communicate()
            proc2 = None
            assert "reconnecting" not in err2, f"second instance kept reconnecting:\n{err2}\n{out2}"
    finally:
        _stop_process(proc1)
        _stop_process(proc2)
        ctrl_server.should_exit = True
        await asyncio.gather(ctrl_task, return_exceptions=True)
