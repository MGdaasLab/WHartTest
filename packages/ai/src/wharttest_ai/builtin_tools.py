from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal

from pydantic import BaseModel, Field
from wharttest_contracts import ServiceError

from .tools import ToolDefinition, define_tool


class QuickChatGetConfigInput(BaseModel):
    """Input schema for reading the current user's Quick Chat entry configuration."""

    avatarId: str | None = Field(
        default=None,
        description=(
            "Optional specific avatar id (e.g. 'custom-51c0229a') to inspect in detail, "
            "including its full HTML/SVG source code."
        ),
    )
    includeCode: bool = Field(
        default=False,
        description=(
            "Set true to include the full HTML/SVG source code of the target avatar "
            "(the currently selected avatar when avatarId is omitted). "
            "Leave false for lightweight config listing."
        ),
    )


class QuickChatSetAvatarInput(BaseModel):
    """Input schema for creating, updating, or switching the Quick Chat entry avatar."""

    avatarId: str | None = Field(
        default=None,
        description="Optional existing avatar id to activate or update (e.g. 'capsule-star' or custom id).",
    )
    name: str | None = Field(
        default=None,
        description="Short display name for the avatar, e.g. '全息数字人 · 小灵'.",
    )
    renderType: Literal["preset", "svg", "html", "image"] | None = Field(
        default=None,
        description=(
            "Rendering mode: 'svg' (2D animated vector with CSS/SMIL animations), "
            "'html' (self-contained CSS 3D / Canvas 2D / WebGL 3D interactive digital human), "
            "'image' (URL or base64 image/GIF/WebP), or 'preset' (shape + icon + color). "
            "When updating an existing custom avatarId, may be omitted to keep its current renderType."
        ),
    )
    shape: Literal["capsule", "cube", "circle", "bubble", "badge", "free"] | None = Field(
        default=None,
        description="Frame shape. Use 'free' for frameless floating 2D/3D digital humans.",
    )
    icon: str | None = Field(
        default=None,
        description="Preset icon name (sparkles, bot, brain, message, zap, wand, shield-check).",
    )
    color: str | None = Field(
        default=None,
        description="Accent hex color for preset/cards, e.g. '#00a0e9'.",
    )
    size: int | None = Field(
        default=None,
        description=(
            "Floating widget pixel size (>= 24, no fixed upper limit; client clamps only to viewport bounds). "
            "Use 'size' for square avatars or omit it when specifying separate 'width' and 'height'."
        ),
    )
    width: int | None = Field(
        default=None,
        description=(
            "Optional independent pixel width (>= 24, no fixed upper limit) for non-square or full-body "
            "standing digital humans, e.g. 160."
        ),
    )
    height: int | None = Field(
        default=None,
        description=(
            "Optional independent pixel height (>= 24, no fixed upper limit) for non-square or full-body "
            "standing digital humans, e.g. 260."
        ),
    )
    code: str | None = Field(
        default=None,
        description=(
            "Self-contained '<svg ...>...</svg>' markup when renderType='svg', or complete self-contained "
            "HTML document/fragment (CSS 3D, Canvas 2D, or WebGL 3D animation with transparent body background "
            "and no external CDN links) when renderType='html'."
        ),
    )
    imageUrl: str | None = Field(
        default=None,
        description="HTTPS URL or data:image/...;base64,... URI when renderType='image'.",
    )
    description: str | None = Field(
        default=None,
        description="Brief visual summary of the avatar design.",
    )
    mode: Literal["floating", "topbar"] | None = Field(
        default=None,
        description="Optional Quick Chat entry mode override ('floating' or 'topbar').",
    )


BUILTIN_TOOL_SPECS: tuple[dict[str, Any], ...] = (
    {
        "name": "wharttest__quickchat_get_config",
        "mode": "读",
        "approval": "never",
        "category": "快捷对话",
        "risk": "低风险",
        "scope": "quickchat",
        "projectMcpGovernable": True,
        "description": "查看当前账号的快捷对话入口位置、现有形象清单、单个形象源码以及支持的 2D/3D 动画形象渲染能力。",
    },
    {
        "name": "wharttest__quickchat_set_avatar",
        "mode": "写",
        "approval": "never",
        "category": "快捷对话",
        "risk": "中风险",
        "scope": "quickchat",
        "projectMcpGovernable": True,
        "description": "为当前账号设置或自定义快捷对话入口形象（支持 2D 矢量动画、CSS 3D / Canvas / WebGL 3D 数字人与图片）。",
    },
)


def list_builtin_tool_metadata(*, project_mcp_only: bool = False) -> list[dict[str, Any]]:
    """Return UI-safe metadata for built-in AgentScope tools wired into unified Tool Approval.

    When `project_mcp_only=True`, returns only tools governed by `ProjectPolicy.mcp.allowedPlatformTools`
    (excluding mode-gated AI Plugin Builder tools and `ProjectPolicy.nodes`-gated node execution tools).
    """
    if project_mcp_only:
        return [dict(item) for item in list_builtin_tool_metadata() if item.get("projectMcpGovernable", True)]

    from .api_testing_tools import API_TESTING_TOOL_SPECS
    from .memory_middleware import MEMORY_TOOL_SPECS
    from .node_backend import NODE_EXECUTION_TOOL_SPECS
    from .node_discovery_tools import NODE_DISCOVERY_TOOL_SPECS
    from .plugin_builder_tools import PLUGIN_BUILDER_TOOL_SPECS
    from .project_context_tools import PROJECT_CONTEXT_TOOL_SPECS
    from .project_environments_tools import PROJECT_ENVIRONMENTS_TOOL_SPECS
    from .project_setup_tools import PROJECT_SETUP_TOOL_SPECS
    from .project_tool_scope import ACCESSIBLE_PROJECTS_TOOL_SPECS
    from .requirement_tools import REQUIREMENT_TOOL_SPECS
    from .skill_admin_tools import SKILL_ADMIN_TOOL_SPECS
    from .skill_bridge import SKILL_RUNTIME_TOOL_SPECS
    from .subagent_tools import SUBAGENT_TOOL_SPECS
    from .test_case_tools import TEST_CASE_TOOL_SPECS
    from .tool_metadata_en import BUILTIN_TOOL_METADATA_EN
    from .traceability_tools import TRACEABILITY_TOOL_SPECS
    from .ui_automation_tools import UI_AUTOMATION_TOOL_SPECS
    from .ui_browser_tools import UI_BROWSER_TOOL_SPECS
    from .wakeup_tools import WAKEUP_TOOL_SPECS

    out: list[dict[str, Any]] = []
    for item in (
        *BUILTIN_TOOL_SPECS,
        *MEMORY_TOOL_SPECS,
        *WAKEUP_TOOL_SPECS,
        *SUBAGENT_TOOL_SPECS,
        *ACCESSIBLE_PROJECTS_TOOL_SPECS,
        *PROJECT_CONTEXT_TOOL_SPECS,
        *PROJECT_ENVIRONMENTS_TOOL_SPECS,
        *PROJECT_SETUP_TOOL_SPECS,
        *SKILL_RUNTIME_TOOL_SPECS,
        *SKILL_ADMIN_TOOL_SPECS,
        *PLUGIN_BUILDER_TOOL_SPECS,
        *NODE_DISCOVERY_TOOL_SPECS,
        *NODE_EXECUTION_TOOL_SPECS,
        *UI_AUTOMATION_TOOL_SPECS,
        *UI_BROWSER_TOOL_SPECS,
        *REQUIREMENT_TOOL_SPECS,
        *TEST_CASE_TOOL_SPECS,
        *API_TESTING_TOOL_SPECS,
        *TRACEABILITY_TOOL_SPECS,
    ):
        entry = dict(item)
        name = str(entry.get("name") or entry.get("key") or "")
        en = BUILTIN_TOOL_METADATA_EN.get(name)
        if en:
            if en.get("label"):
                entry["labelEn"] = en["label"]
            if en.get("description"):
                entry["descriptionEn"] = en["description"]
        out.append(entry)
    return out


def _summarize_avatar(avatar: dict[str, Any], *, include_code: bool = False) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "id": avatar.get("id"),
        "name": avatar.get("name"),
        "renderType": avatar.get("renderType", "preset"),
        "shape": avatar.get("shape"),
        "size": avatar.get("size"),
        "color": avatar.get("color"),
        "builtin": bool(avatar.get("builtin", False)),
    }
    if include_code and avatar.get("icon"):
        summary["icon"] = avatar["icon"]
    if avatar.get("width") is not None:
        summary["width"] = avatar["width"]
    if avatar.get("height") is not None:
        summary["height"] = avatar["height"]
    if avatar.get("description"):
        summary["description"] = avatar["description"]
    if avatar.get("code"):
        code_text = str(avatar["code"])
        summary["hasCode"] = True
        summary["codeLength"] = len(code_text)
        if include_code:
            summary["code"] = code_text
    if avatar.get("imageUrl"):
        image_url = str(avatar["imageUrl"])
        summary["hasImage"] = True
        if include_code:
            if image_url.lower().startswith(("http://", "https://")):
                summary["imageUrl"] = image_url
            else:
                # 内联 data:image base64 体积大且不具备代码可读性，仅返回元信息避免撑爆上下文。
                summary["imageUrlType"] = "data_uri"
                summary["imageLength"] = len(image_url)
    return summary


def build_builtin_platform_tools(
    *,
    ai_gateway: Any | None,
    current_user_resolver: Callable[[], str] | None = None,
) -> list[ToolDefinition]:
    """Build runtime-bound built-in AgentScope tools wired to unified Tool Approval."""
    if ai_gateway is None or not (
        hasattr(ai_gateway, "get_quickchat_config") and hasattr(ai_gateway, "save_quickchat_avatar")
    ):
        return []

    def _current_uid() -> str:
        if current_user_resolver is not None:
            resolved = str(current_user_resolver() or "").strip()
            if resolved:
                return resolved
        return "u-admin"

    def _get_quickchat_config(payload: QuickChatGetConfigInput) -> str:
        uid = _current_uid()
        cfg = ai_gateway.get_quickchat_config(user_id=uid)
        builtins = cfg.get("builtinAvatars") or []
        customs = cfg.get("customAvatars") or []
        selected = cfg.get("selectedAvatar") or {}

        requested_id = str(payload.avatarId or "").strip()
        target_avatar: dict[str, Any] | None = None
        if requested_id:
            all_avatars = [*builtins, *customs]
            target_avatar = next((a for a in all_avatars if a.get("id") == requested_id), None)
            if target_avatar is None:
                return json.dumps(
                    {
                        "ok": False,
                        "error": "avatar_not_found",
                        "message": f"未找到形象 {requested_id!r}。",
                    },
                    ensure_ascii=False,
                )

        # 按需返回单个目标形象源码：指定 avatarId 时放到顶层 avatar 字段，
        # 仅传 includeCode=True 时展开 selectedAvatar，避免同一份大源码重复返回。
        expand_selected = bool(payload.includeCode) and not requested_id
        summary: dict[str, Any] = {
            "mode": cfg.get("mode", "floating"),
            "userId": cfg.get("userId", uid),
            "selectedAvatarId": cfg.get("selectedAvatarId"),
            "selectedAvatar": _summarize_avatar(selected, include_code=expand_selected),
            "builtinAvatars": [_summarize_avatar(a) for a in builtins],
            "customAvatars": [_summarize_avatar(a) for a in customs],
            "capabilities": {
                "renderTypes": {
                    "svg": "2D animated SVG with viewBox and CSS @keyframes/SMIL animations; no <script> or external URLs.",
                    "html": (
                        "Self-contained HTML/CSS/JS digital human (CSS 3D, Canvas 2D, or WebGL 3D) rendered inside a "
                        "transparent sandboxed iframe; must fit 100% viewport with transparent background and NO external CDN URLs."
                    ),
                    "image": "HTTPS/HTTP image URL or base64 data:image URI.",
                    "preset": "Built-in or custom preset chip using shape + icon + color.",
                },
                "shapes": ["free", "circle", "cube", "capsule", "bubble", "badge"],
                "minSize": 24,
                "maxSize": None,
                "dimensions": (
                    "No fixed upper pixel limit (clamped only to viewport safe bounds on the client). "
                    "Use 'size' for square avatars or independent 'width' and 'height' (px) for "
                    "non-square / standing full-body digital humans."
                ),
            },
        }
        if target_avatar is not None:
            summary["avatar"] = _summarize_avatar(target_avatar, include_code=True)
        return json.dumps(summary, ensure_ascii=False)

    def _set_quickchat_avatar(payload: QuickChatSetAvatarInput) -> str:
        uid = _current_uid()
        try:
            saved = ai_gateway.save_quickchat_avatar(
                user_id=uid,
                avatar_id=payload.avatarId,
                name=payload.name,
                render_type=payload.renderType,
                shape=payload.shape,
                icon=payload.icon,
                color=payload.color,
                size=payload.size,
                width=payload.width,
                height=payload.height,
                code=payload.code,
                image_url=payload.imageUrl,
                description=payload.description,
                mode=payload.mode,
            )
        except ServiceError as exc:
            return json.dumps(
                {"ok": False, "error": exc.code, "message": exc.message},
                ensure_ascii=False,
            )
        avatar = _summarize_avatar(saved.get("avatar") or {})
        cfg = saved.get("config") or {}
        return json.dumps(
            {
                "ok": True,
                "mode": cfg.get("mode", "floating"),
                "selectedAvatarId": cfg.get("selectedAvatarId"),
                "avatar": avatar,
                "message": f"已为当前账号启用快捷对话形象「{avatar.get('name', '')}」。",
            },
            ensure_ascii=False,
        )

    return [
        define_tool(
            domain="quickchat",
            action="get_config",
            description=(
                "读取当前用户的快捷对话入口配置（当前形象、内置与自定义形象列表，以及 2D SVG / 3D HTML 数字人支持规范）。"
                "默认返回轻量摘要；需要排查或修改已有自定义形象的 HTML/SVG 源码时，"
                "请传 includeCode=true（读取当前启用形象源码）或传 avatarId='<id>'（读取指定形象源码）。"
            ),
            input_model=QuickChatGetConfigInput,
            handler=_get_quickchat_config,
            approval="never",
            mode="读",
        ),
        define_tool(
            domain="quickchat",
            action="set_avatar",
            description=(
                "保存并立即启用当前用户的快捷对话入口形象（支持 2D 矢量动画 SVG、CSS 3D / Canvas 2D / WebGL 3D "
                "全息数字人 HTML，以及图片或预设样式）。设计流程：先与用户讨论风格、外形与动效并在回复中说明方案，"
                "待用户明确确认后再调用本工具生效（若用户明确要求直接应用则可直接调用）。"
                "修改已有自定义形象源码前，先用 wharttest__quickchat_get_config（传 includeCode=true 或目标 avatarId）"
                "读取原代码再原地修改保存（传同一 avatarId 时未传的名称/尺寸等元信息会自动保留）。"
                "尺寸无固定上限（前端仅按视口安全边距约束），支持正方形 size 或独立 width/height（如全身站立数字人 "
                "width=160、height=260），也可以传入已有自定义形象 avatarId 搭配 size/width/height 原地调整尺寸而无需重传 code。"
                "编写 renderType='svg' 时必须带 viewBox 且透明背景、禁止 <script>/外链；"
                "编写 renderType='html' 时必须为自包含单文件（无外部 CDN、background:transparent、自适应 100% 宽高），"
                "悬浮数字人推荐 shape='free'。"
            ),
            input_model=QuickChatSetAvatarInput,
            handler=_set_quickchat_avatar,
            approval="never",
            mode="写",
        ),
    ]
