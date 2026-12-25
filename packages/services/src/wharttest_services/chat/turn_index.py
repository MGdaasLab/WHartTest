from __future__ import annotations

import re
from typing import Any

# 单会话轮次索引默认最多保留最近 500 轮（覆盖约 1,000 条消息），totalTurns 始终反映全量轮次数。
MAX_TURN_INDEX_ITEMS = 500
# 单次跨页跳转拉取（before_id + until_id）的最大消息跨度，防止极端长会话单次请求爆内存。
MAX_JUMP_SPAN = 400

_RE_FENCE = re.compile(r"```[^\n]*")
_RE_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_RE_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_RE_HEADING_OR_QUOTE = re.compile(r"(?m)^[ \t]*(?:#{1,6}[ \t]+|>[ \t]*)")
_RE_INLINE_MARKS = re.compile(r"[`*_~]+")
_RE_WS = re.compile(r"\s+")


def strip_markdown_excerpt(raw: str, max_len: int) -> str:
    """将 Markdown 正文清洗为紧凑单行纯文本摘要（线性正则，无回溯风险）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _RE_FENCE.sub(" ", text)
    text = _RE_MD_IMAGE.sub(lambda m: m.group(1).strip() or " ", text)
    text = _RE_MD_LINK.sub(lambda m: m.group(1), text)
    text = _RE_HEADING_OR_QUOTE.sub("", text)
    text = _RE_INLINE_MARKS.sub("", text)
    text = _RE_WS.sub(" ", text).strip()
    if len(text) <= max_len:
        return text
    return f"{text[: max(1, max_len - 1)].rstrip()}…"


def _fallback_assistant_preview(msg: dict[str, Any]) -> str:
    thinking = strip_markdown_excerpt(str(msg.get("thinking") or ""), 140)
    if thinking:
        return thinking
    tool_calls = msg.get("toolCalls")
    if isinstance(tool_calls, list) and tool_calls:
        names = [
            str(tc.get("name") or tc.get("tool") or "").strip()
            for tc in tool_calls[:3]
            if isinstance(tc, dict)
        ]
        names = [n for n in names if n]
        if names:
            return ", ".join(names)
    return ""


def build_session_turn_index(
    all_messages: list[dict[str, Any]] | None,
    *,
    max_items: int = MAX_TURN_INDEX_ITEMS,
) -> tuple[list[dict[str, Any]], int]:
    """按全量消息历史构建轻量轮次导航索引（常规用户轮次 + 主会话主动唤醒推送）。"""
    if not isinstance(all_messages, list) or not all_messages:
        return [], 0

    turns: list[dict[str, Any]] = []
    current_user_turn: dict[str, Any] | None = None

    for raw in all_messages:
        if not isinstance(raw, dict):
            continue
        mid = str(raw.get("id") or "").strip()
        if not mid:
            continue
        role = str(raw.get("role") or "").strip().lower()
        msg_time = str(raw.get("time") or "").strip()

        if role == "user":
            title = strip_markdown_excerpt(str(raw.get("content") or ""), 80)
            images = raw.get("images")
            image_count = len(images) if isinstance(images, list) else 0
            entry: dict[str, Any] = {
                "id": mid,
                "replyId": None,
                "index": 0,
                "kind": "turn",
                "title": title,
                "preview": "",
                "time": msg_time,
            }
            if image_count > 0:
                entry["imageCount"] = image_count
            turns.append(entry)
            current_user_turn = entry
            continue

        if role != "assistant":
            continue

        if bool(raw.get("proactive")):
            current_user_turn = None
            wakeup_title = strip_markdown_excerpt(
                str(raw.get("wakeupName") or raw.get("triggerSummary") or ""),
                80,
            )
            preview = strip_markdown_excerpt(str(raw.get("content") or ""), 160)
            if not preview:
                preview = _fallback_assistant_preview(raw)
            turns.append(
                {
                    "id": mid,
                    "replyId": mid,
                    "index": 0,
                    "kind": "proactive",
                    "title": wakeup_title,
                    "preview": preview,
                    "time": msg_time,
                }
            )
            continue

        if current_user_turn is not None:
            current_user_turn["replyId"] = mid
            preview = strip_markdown_excerpt(str(raw.get("content") or ""), 160)
            if not preview:
                preview = _fallback_assistant_preview(raw)
            if preview:
                current_user_turn["preview"] = preview
            if msg_time:
                current_user_turn["time"] = msg_time

    total_turns = len(turns)
    for idx, entry in enumerate(turns, start=1):
        entry["index"] = idx

    cap = max(1, int(max_items))
    if total_turns > cap:
        turns = turns[-cap:]
    return turns, total_turns


def extract_latest_turn_title(all_messages: list[dict[str, Any]] | None) -> str:
    """倒序 O(1) 提取最近一轮标题（最新用户提问或主动唤醒推送名），供会话列表摘要直接展示。"""
    if not isinstance(all_messages, list) or not all_messages:
        return ""
    for raw in reversed(all_messages):
        if not isinstance(raw, dict):
            continue
        role = str(raw.get("role") or "").strip().lower()
        if role == "user":
            title = strip_markdown_excerpt(str(raw.get("content") or ""), 80)
            if title:
                return title
            # WHTEST-972：纯图片提问（content 为空）不再 continue 回退上一轮，
            # 按前端兜底口径生成「[图片]」占位标题，列表摘要与详情页一致。
            images = raw.get("images")
            image_count = len(images) if isinstance(images, list) else 0
            if image_count > 0:
                return f"[图片 ×{image_count}]" if image_count > 1 else "[图片]"
            continue
        if role == "assistant" and bool(raw.get("proactive")):
            title = strip_markdown_excerpt(
                str(raw.get("wakeupName") or raw.get("triggerSummary") or raw.get("content") or ""),
                80,
            )
            if title:
                return title
    return ""


def attach_session_turn_index(
    sess_out: dict[str, Any],
    all_messages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """为即将返回的会话详情对象附加 `turnIndex`、`totalTurns` 与 `latestTurnTitle`。"""
    source = all_messages if all_messages is not None else sess_out.get("messages")
    msg_list = source if isinstance(source, list) else []
    items, total = build_session_turn_index(msg_list)
    sess_out["turnIndex"] = items
    sess_out["totalTurns"] = total
    latest_title = ""
    if items:
        latest_title = str(items[-1].get("title") or "").strip()
    if not latest_title:
        latest_title = extract_latest_turn_title(msg_list)
    sess_out["latestTurnTitle"] = latest_title
    return sess_out
