"""worker 动作的直测示例:不走宿主,直接对 ``worker.handle_request`` 发 JSON-RPC 帧。

这也是本地验证动作逻辑最快的方式;真实宿主上下文(``_host``)由平台在 invoke 时注入。
"""

from __future__ import annotations

import json
from typing import Any

from worker import PLUGIN_ID, worker

_REQUEST_ID = 0


def invoke(action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    global _REQUEST_ID
    _REQUEST_ID += 1
    response = worker.handle_request(
        {
            "jsonrpc": "2.0",
            "id": _REQUEST_ID,
            "method": "invoke",
            "params": {"action": action, "payload": {"projectId": "p-1", **(payload or {})}},
        }
    )
    assert response is not None, "invoke 必须有应答帧"
    assert "error" not in response, f"协议层错误: {json.dumps(response, ensure_ascii=False)}"
    return response["result"]


def test_status_reports_plugin_identity() -> None:
    result = invoke("status")
    assert result["ok"] is True
    assert result["plugin"] == PLUGIN_ID


def test_create_list_update_delete_roundtrip() -> None:
    created = invoke("tasks/create", {"title": "冒烟任务", "owner": "QA", "status": "todo"})
    task_id = created["item"]["id"]

    listed = invoke("tasks/list", {"page": 1, "pageSize": 100})
    assert listed["total"] >= 1
    assert any(item["id"] == task_id for item in listed["items"])

    updated = invoke("tasks/update", {"id": task_id, "status": "done"})
    assert updated["item"]["status"] == "done"
    assert updated["item"]["updatedAt"]

    deleted = invoke("tasks/delete", {"id": task_id})
    assert deleted == {"ok": True, "deleted": task_id}
    assert invoke("tasks/list")["total"] == 0


def test_business_failures_come_back_as_standard_envelope() -> None:
    missing = invoke("tasks/update", {"id": "no-such-task", "title": "x"})
    assert missing["ok"] is False
    assert missing["code"] == "task_not_found"

    blank = invoke("tasks/create", {"title": "  "})
    assert blank["ok"] is False
    assert blank["code"] == "title_required"
