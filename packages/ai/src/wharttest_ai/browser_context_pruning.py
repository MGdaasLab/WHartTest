"""浏览器探索快照上下文剪枝中间件（借鉴 browser-use MessageManager + Observation Masking）。

解决长程全站探索（50–100+ 步）中的上下文窗口爆炸问题：
1. **历史快照折叠（Observation Masking）**：发给模型前，仅保留最新 ``keep_latest``（默认 1）步
   浏览器工具（``ui_browser_open`` / ``ui_browser_step``）的页面元素与正文，更早步骤自动折叠为
   1 行轻量动作摘要（保留 ``url`` / ``ok`` / ``recordedStepIndex`` / ``capturedApiCount`` /
   ``networkRequests``，并剔除历史截图 ``DataBlock``），历史膨胀直接降低 80%+。
2. **最新快照紧凑序列化（类 browser-use 格式）**：对最新一步的 ``elements`` 去除冗余
   ``locator`` / ``matchCount`` 字段（服务端 ``session.last_elements`` 已保存真实定位器，模型
   仅需传 ``ref`` 即可操作），改写为单行紧凑索引文本 ``elementsCompact``，并把弹窗/抽屉内
   ``inOverlay`` 元素置顶分组，单步 Token 消耗再降 50%+。
3. **无副作用**：只在 ``on_model_call`` 发往模型的浅拷贝 ``messages`` 上变换，不修改
   ``agent.state.context``、不破坏工具原始返回值契约、跳过 ``action="network"`` 与
   ``action="scan_apis"`` 的接口清单结果。
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from agentscope.agent import Agent
from agentscope.message import DataBlock, Msg, TextBlock, ToolResultBlock
from agentscope.middleware import MiddlewareBase

BROWSER_SNAPSHOT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "wharttest__ui_browser_open",
        "wharttest__ui_browser_step",
    }
)


def _format_one_element_line(el: dict[str, Any]) -> str:
    ref = str(el.get("ref") or "").strip()
    tag = str(el.get("tag") or "el").strip()
    attrs: list[str] = []
    if el.get("type"):
        attrs.append(f"type={el['type']}")
    if el.get("role") and str(el["role"]) != tag:
        attrs.append(f"role={el['role']}")
    if el.get("inOverlay"):
        attrs.append("overlay")
    if el.get("disabled"):
        attrs.append("disabled")
    if el.get("checked") is True:
        attrs.append("checked")
    head = f"<{tag} {' '.join(attrs)}>" if attrs else f"<{tag}>"
    parts = [f"[{ref}]" if ref else "[?]", head]
    name = str(el.get("name") or "").strip()
    if name:
        parts.append(json.dumps(name, ensure_ascii=False))
    text = str(el.get("text") or "").strip()
    if text and text != name:
        parts.append(f"text={json.dumps(text, ensure_ascii=False)}")
    placeholder = str(el.get("placeholder") or "").strip()
    if placeholder and placeholder != name:
        parts.append(f"placeholder={json.dumps(placeholder, ensure_ascii=False)}")
    val = el.get("value")
    if val not in (None, ""):
        parts.append(f"val={json.dumps(str(val), ensure_ascii=False)}")
    return " ".join(parts)


def format_compact_elements(elements: list[dict[str, Any]]) -> str:
    """Serialize live page elements into compact browser-use style lines (omitting redundant locators)."""
    overlay_lines: list[str] = []
    normal_lines: list[str] = []
    for el in elements:
        if not isinstance(el, dict):
            continue
        line = _format_one_element_line(el)
        if el.get("inOverlay"):
            overlay_lines.append(line)
        else:
            normal_lines.append(line)
    if overlay_lines and normal_lines:
        return (
            "--- 顶层弹窗/抽屉元素（优先操作） ---\n"
            + "\n".join(overlay_lines)
            + "\n--- 底层页面元素 ---\n"
            + "\n".join(normal_lines)
        )
    return "\n".join(overlay_lines or normal_lines)


def _compact_network_summary(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw[:30]:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "method": item.get("method"),
                "path": item.get("path"),
                "status": item.get("status"),
            }
        )
    return out


def prune_historical_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Fold an older browser snapshot tool result into a lightweight 1-line summary dict."""
    summary: dict[str, Any] = {
        "ok": payload.get("ok"),
        "prunedNote": "历史页面快照已折叠，仅保留最新一步元素清单；请基于最新步骤的 elementsCompact 与 ref 操作。",
    }
    for key in (
        "exploreSessionId",
        "url",
        "title",
        "message",
        "error",
        "recordedStepIndex",
        "recordedStepsTotal",
        "capturedApiCount",
        "elementCount",
        "collapsedRowGroups",
        "scanResult",
    ):
        if key in payload and payload[key] not in (None, "", []):
            summary[key] = payload[key]
    net = _compact_network_summary(payload.get("networkRequests"))
    if net:
        summary["networkRequests"] = net
    return summary


def compact_latest_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    """Compact the latest browser snapshot by turning verbose elements JSON into compact ref lines."""
    elements = payload.get("elements")
    if not isinstance(elements, list) or not elements:
        return payload
    compacted = {k: v for k, v in payload.items() if k != "elements"}
    compacted["elementsCompact"] = format_compact_elements(elements)
    compacted["elementsHint"] = (
        "点击/输入请直接使用方括号中的 ref（如 ref='e1'），服务端会自动解析真实已验活定位器。"
    )
    return compacted


def _extract_json_payload(block: ToolResultBlock) -> tuple[dict[str, Any] | None, int | None]:
    """Parse JSON dict from ToolResultBlock.output; returns (dict, text_block_index_or_None)."""
    output = block.output
    if isinstance(output, str):
        raw = output.strip()
        if raw.startswith("{"):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed, None
            except Exception:  # noqa: BLE001
                return None, None
        return None, None
    if isinstance(output, list):
        for idx, sub in enumerate(output):
            if isinstance(sub, TextBlock):
                raw = str(sub.text or "").strip()
                if raw.startswith("{"):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, dict):
                            return parsed, idx
                    except Exception:  # noqa: BLE001
                        return None, None
    return None, None


def _replace_tool_result_payload(
    block: ToolResultBlock,
    new_payload: dict[str, Any],
    *,
    text_idx: int | None,
    strip_images: bool,
) -> ToolResultBlock:
    rendered = json.dumps(new_payload, ensure_ascii=False)
    output = block.output
    if isinstance(output, str):
        return block.model_copy(update={"output": rendered})
    if isinstance(output, list):
        new_items: list[Any] = []
        for idx, sub in enumerate(output):
            if idx == text_idx and isinstance(sub, TextBlock):
                new_items.append(sub.model_copy(update={"text": rendered}))
            elif strip_images and isinstance(sub, DataBlock):
                continue
            else:
                new_items.append(sub)
        return block.model_copy(update={"output": new_items})
    return block


class BrowserSnapshotPruningMiddleware(MiddlewareBase):
    """Prune historical browser snapshots and compact the latest snapshot before LLM calls."""

    def __init__(
        self,
        *,
        keep_latest: int = 1,
        canonical_tool_name: Callable[[str], str] | None = None,
    ) -> None:
        self._keep_latest = max(1, int(keep_latest))
        self._canonical_tool_name = canonical_tool_name or (lambda name: name)

    def prune_messages(self, messages: list[Msg]) -> list[Msg]:
        hits: list[tuple[int, int, dict[str, Any], int | None]] = []
        for msg_idx, msg in enumerate(messages):
            content = getattr(msg, "content", None)
            if not isinstance(content, list):
                continue
            for blk_idx, blk in enumerate(content):
                if not isinstance(blk, ToolResultBlock):
                    continue
                canonical = self._canonical_tool_name(str(blk.name or ""))
                if canonical not in BROWSER_SNAPSHOT_TOOL_NAMES:
                    continue
                payload, text_idx = _extract_json_payload(blk)
                if payload is None:
                    continue
                # 保留 action='network' 的 capturedApis 与 action='scan_apis' 结果，只处理带页面 elements 的快照。
                if "capturedApis" in payload or "elements" not in payload:
                    continue
                hits.append((msg_idx, blk_idx, payload, text_idx))

        if not hits:
            return messages

        keep_cutoff = max(0, len(hits) - self._keep_latest)
        replacements: dict[tuple[int, int], tuple[dict[str, Any], int | None, bool]] = {}
        for rank, (msg_idx, blk_idx, payload, text_idx) in enumerate(hits):
            if rank < keep_cutoff:
                replacements[(msg_idx, blk_idx)] = (prune_historical_snapshot(payload), text_idx, True)
            else:
                replacements[(msg_idx, blk_idx)] = (compact_latest_snapshot(payload), text_idx, False)

        new_messages: list[Msg] = []
        for msg_idx, msg in enumerate(messages):
            content = getattr(msg, "content", None)
            if not isinstance(content, list) or not any(
                (msg_idx, blk_idx) in replacements for blk_idx in range(len(content))
            ):
                new_messages.append(msg)
                continue
            new_content = []
            for blk_idx, blk in enumerate(content):
                rep = replacements.get((msg_idx, blk_idx))
                if rep is not None and isinstance(blk, ToolResultBlock):
                    new_payload, text_idx, strip_images = rep
                    new_content.append(
                        _replace_tool_result_payload(
                            blk,
                            new_payload,
                            text_idx=text_idx,
                            strip_images=strip_images,
                        )
                    )
                else:
                    new_content.append(blk)
            new_messages.append(msg.model_copy(update={"content": new_content}))
        return new_messages

    async def on_model_call(
        self,
        agent: Agent,
        input_kwargs: dict[str, Any],
        next_handler: Callable[..., Awaitable[Any]],
    ) -> Any:
        _ = agent
        messages = input_kwargs.get("messages")
        if not isinstance(messages, list) or not messages:
            return await next_handler()
        pruned = self.prune_messages(messages)
        if pruned is messages:
            return await next_handler()
        return await next_handler(messages=pruned)
