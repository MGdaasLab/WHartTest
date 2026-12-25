"""T1 JSON-RPC 2.0 stdio worker 模板(WHartTest 插件后端)。

SDK(``wharttest_plugin_sdk``)负责协议循环、宿主上下文与通知队列,本文件只写动作处理器。
约定:

- stdout 只承载 JSON-RPC 帧,任何 ``print`` / 日志都会破坏协议;诊断信息一律走 stderr( ``ctx.log`` )。
- 业务失败抛 ``PluginError(code, message)``,协议层会转成标准业务结果 ``{"ok": False, ...}``,
  不会让 worker 崩溃;传输层错误才由协议层回 JSON-RPC 错误。
- 宿主会把 ``projectId`` / ``language`` / ``projectVersionId`` 等上下文字段一并塞进 payload,
  用不到就忽略;需要项目 / 用户身份时读 ``ctx.project_id`` / ``ctx.user_id``。
- 单帧结果默认 900KB 上限:列表动作务必分页,超限会被替换成 ``response_too_large`` 失败。

示例数据只存在本进程内存里(worker 随宿主常驻);接入真实存储时替换 ``_TASKS`` 的读写即可。
动作名与前端 ``src/api.ts`` 的 ``read`` / ``write`` 调用一一对应(如 ``tasks/list``)。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from wharttest_plugin_sdk import ActionContext, PluginError, PluginWorker

PLUGIN_ID = "__PLUGIN_ID__"
PLUGIN_VERSION = "__PLUGIN_VERSION__"

MAX_PAGE_SIZE = 100
MAX_TITLE_LENGTH = 200
MAX_OWNER_LENGTH = 100
VALID_STATUSES = ("todo", "doing", "done")

worker = PluginWorker(PLUGIN_ID, PLUGIN_VERSION)

# 演示数据:新建的排前面。生产实现换成数据库 / 文件 / 出站 API 都行,动作契约保持不变。
_TASKS: dict[str, dict[str, Any]] = {}


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _text_field(payload: dict[str, Any], key: str, *, default: str = "") -> str:
    value = payload.get(key)
    return value.strip() if isinstance(value, str) else default


def _validated_fields(ctx: ActionContext, *, partial: bool) -> dict[str, str]:
    """校验并取出任务字段。create 时 partial=False(全部必查),update 时只查给出的字段。"""
    payload = ctx.payload
    fields: dict[str, str] = {}
    if "title" in payload or not partial:
        title = _text_field(payload, "title")
        if not title:
            raise PluginError("title_required", "任务标题不能为空")
        if len(title) > MAX_TITLE_LENGTH:
            raise PluginError("title_too_long", f"任务标题不能超过 {MAX_TITLE_LENGTH} 个字符")
        fields["title"] = title
    if "owner" in payload or not partial:
        owner = _text_field(payload, "owner")
        if len(owner) > MAX_OWNER_LENGTH:
            raise PluginError("owner_too_long", f"负责人不能超过 {MAX_OWNER_LENGTH} 个字符")
        fields["owner"] = owner
    if "status" in payload or not partial:
        status_value = _text_field(payload, "status", default="todo")
        if status_value not in VALID_STATUSES:
            raise PluginError("invalid_status", "status 必须是 todo / doing / done")
        fields["status"] = status_value
    return fields


def _clean_task(task: dict[str, Any]) -> dict[str, Any]:
    """只回传约定字段,不把内部结构原样漏给前端。"""
    return {
        "id": task["id"],
        "title": task["title"],
        "owner": task["owner"],
        "status": task["status"],
        "updatedAt": task["updatedAt"],
    }


@worker.action("status")
def status(_: ActionContext) -> dict[str, Any]:
    return {"ok": True, "plugin": PLUGIN_ID, "version": PLUGIN_VERSION, "tasks": len(_TASKS)}


@worker.action("tasks/list")
def tasks_list(ctx: ActionContext) -> dict[str, Any]:
    """分页返回任务,响应形状须与前端 ``asTaskList`` 的校验一致(items/total/page/pageSize)。"""
    try:
        page = max(int(ctx.payload.get("page") or 1), 1)
        page_size = min(max(int(ctx.payload.get("pageSize") or 20), 1), MAX_PAGE_SIZE)
    except (TypeError, ValueError):
        raise PluginError("invalid_page", "page / pageSize 必须是整数") from None
    items = [_clean_task(task) for task in _TASKS.values()]
    items.reverse()
    start = (page - 1) * page_size
    return {
        "ok": True,
        "items": items[start : start + page_size],
        "total": len(items),
        "page": page,
        "pageSize": page_size,
    }


@worker.action("tasks/create")
def tasks_create(ctx: ActionContext) -> dict[str, Any]:
    fields = _validated_fields(ctx, partial=False)
    task: dict[str, Any] = {
        "id": uuid.uuid4().hex[:12],
        **fields,
        "updatedAt": _now_text(),
    }
    _TASKS[task["id"]] = task
    ctx.log(f"task created: {task['id']}")
    return {"ok": True, "item": _clean_task(task)}


@worker.action("tasks/update")
def tasks_update(ctx: ActionContext) -> dict[str, Any]:
    task_id = _text_field(ctx.payload, "id")
    task = _TASKS.get(task_id)
    if task is None:
        raise PluginError("task_not_found", f"任务不存在: {task_id}")
    task.update(_validated_fields(ctx, partial=True))
    task["updatedAt"] = _now_text()
    return {"ok": True, "item": _clean_task(task)}


@worker.action("tasks/delete")
def tasks_delete(ctx: ActionContext) -> dict[str, Any]:
    task_id = _text_field(ctx.payload, "id")
    if task_id not in _TASKS:
        raise PluginError("task_not_found", f"任务不存在: {task_id}")
    del _TASKS[task_id]
    return {"ok": True, "deleted": task_id}


if __name__ == "__main__":
    worker.run()
