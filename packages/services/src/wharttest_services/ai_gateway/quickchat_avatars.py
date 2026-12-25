"""Quick Chat mode and custom avatar management."""

from __future__ import annotations

import hashlib
import re
import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from wharttest_contracts import ServiceError

from .quickchat_default_avatar import DEFAULT_AVATAR_HTML, DEFAULT_AVATAR_TOPBAR_HTML
from .quickchat_guard_avatar import DEFAULT_GUARD_AVATAR_HTML
from .quickchat_jelly_avatar import DEFAULT_JELLY_AVATAR_HTML

BUILTIN_QUICKCHAT_AVATARS: list[dict[str, Any]] = [
    {
        "id": "capsule-star",
        "name": "星蓝",
        "renderType": "html",
        "shape": "free",
        "icon": "sparkles",
        "color": "#00a0e9",
        "size": 120,
        "width": 120,
        "height": 120,
        "builtin": True,
        "description": "星蓝",
        "code": DEFAULT_AVATAR_HTML,
        "topbarCode": DEFAULT_AVATAR_TOPBAR_HTML,
    },
    {
        "id": "shield-guard",
        "name": "盾牌守卫小宝",
        "renderType": "html",
        "shape": "free",
        "icon": "shield-check",
        "color": "#19aeff",
        "size": 120,
        "width": 120,
        "height": 120,
        "builtin": True,
        "description": "盾牌守卫小宝",
        "code": DEFAULT_GUARD_AVATAR_HTML,
    },
    {
        "id": "jelly-spirit",
        "name": "软胶放大镜小精灵",
        "renderType": "html",
        "shape": "free",
        "icon": "wand",
        "color": "#22a8f2",
        "size": 120,
        "width": 120,
        "height": 120,
        "builtin": True,
        "description": "软胶放大镜小精灵",
        "code": DEFAULT_JELLY_AVATAR_HTML,
    },
]

AVATAR_RENDER_TYPES = frozenset({"preset", "svg", "html", "image"})
AVATAR_SHAPES = frozenset({"capsule", "cube", "circle", "bubble", "badge", "free"})
AVATAR_ICONS = frozenset({"sparkles", "bot", "brain", "message", "zap", "wand", "shield-check"})
MAX_AVATAR_CODE_BYTES = 2 * 1024 * 1024
MAX_AVATAR_CODE_LABEL = "2MB"
MAX_AVATAR_IMAGE_URL_BYTES = 524_288
MIN_AVATAR_SIZE = 24
_AVATAR_UNSET: Any = object()

_SVG_DANGEROUS_TAG_RE = re.compile(
    r"<\s*(?:script|foreignobject|iframe|object|embed|applet|meta|base)\b",
    re.IGNORECASE,
)
_SVG_EVENT_ATTR_RE = re.compile(r"(?:^|[\s/])on[a-z]+\s*=", re.IGNORECASE)
_SVG_DANGEROUS_SCHEME_RE = re.compile(r"(?:javascript|vbscript)\s*:|data\s*:\s*text/html", re.IGNORECASE)
_SVG_EXTERNAL_REF_RE = re.compile(
    r"""(?:xlink:)?href\s*=\s*(?:["']\s*(?:https?:|//)|(?:https?:|//))""",
    re.IGNORECASE,
)
_SVG_EXTERNAL_CSS_RE = re.compile(
    r"""@import\b|expression\s*\(|url\(\s*["']?\s*(?:https?:|//)""",
    re.IGNORECASE,
)
_HTML_EXTERNAL_SRC_RE = re.compile(r"""<\s*script\b[^>]*\bsrc\s*=""", re.IGNORECASE)
_HTML_EXTERNAL_ATTR_RE = re.compile(
    r"""\b(?:href|src|action|formaction|poster)\s*=\s*["']?\s*(?:https?:|//|ftp:)""",
    re.IGNORECASE,
)
_HTML_EXTERNAL_CSS_RE = re.compile(
    r"""@import\b|url\(\s*["']?\s*(?:https?:|//)""",
    re.IGNORECASE,
)
_HTML_CSP_META_RE = re.compile(
    r"""<\s*meta\b[^>]*http-equiv\s*=\s*["']?content-security-policy["']?[^>]*>""",
    re.IGNORECASE,
)
_IMAGE_DATA_URL_RE = re.compile(
    r"^data:image/(?:png|jpeg|jpg|gif|webp|avif|svg\+xml);base64,[A-Za-z0-9+/=]+$",
    re.IGNORECASE,
)


def _sanitize_avatar_svg(raw: str) -> str:
    code = str(raw or "").strip()
    if not code:
        raise ServiceError("invalid_avatar_code", "SVG 形象代码不能为空", http_status=400)
    if len(code.encode("utf-8")) > MAX_AVATAR_CODE_BYTES:
        raise ServiceError(
            "invalid_avatar_code", f"SVG 形象代码不能超过 {MAX_AVATAR_CODE_LABEL}", http_status=400
        )
    lower = code.lower()
    if "<svg" not in lower or "</svg" not in lower:
        raise ServiceError("invalid_avatar_code", "请提供完整的 <svg>...</svg> 矢量代码", http_status=400)
    if (
        _SVG_DANGEROUS_TAG_RE.search(code)
        or _SVG_EVENT_ATTR_RE.search(code)
        or _SVG_DANGEROUS_SCHEME_RE.search(code)
        or _SVG_EXTERNAL_REF_RE.search(code)
        or _SVG_EXTERNAL_CSS_RE.search(code)
    ):
        raise ServiceError(
            "invalid_avatar_code",
            "SVG 形象禁止包含脚本、事件属性或外链资源",
            http_status=400,
        )
    return code


def _validate_avatar_html(raw: str) -> str:
    code = str(raw or "").strip()
    if not code:
        raise ServiceError("invalid_avatar_code", "HTML/3D 形象代码不能为空", http_status=400)
    if len(code.encode("utf-8")) > MAX_AVATAR_CODE_BYTES:
        raise ServiceError(
            "invalid_avatar_code", f"HTML/3D 形象代码不能超过 {MAX_AVATAR_CODE_LABEL}", http_status=400
        )
    if (
        _HTML_EXTERNAL_SRC_RE.search(code)
        or _HTML_EXTERNAL_ATTR_RE.search(code)
        or _HTML_EXTERNAL_CSS_RE.search(code)
    ):
        raise ServiceError(
            "invalid_avatar_code",
            "交互式数字人 HTML 必须为离线自包含代码，禁止加载外部脚本或外链资源",
            http_status=400,
        )
    cleaned = _HTML_CSP_META_RE.sub("", code).strip()
    if not cleaned:
        raise ServiceError("invalid_avatar_code", "HTML/3D 形象代码不能为空", http_status=400)
    return cleaned


def _validate_avatar_image_url(raw: str) -> str:
    url = str(raw or "").strip()
    if not url:
        raise ServiceError("invalid_avatar_image", "图片形象地址不能为空", http_status=400)
    if len(url.encode("utf-8")) > MAX_AVATAR_IMAGE_URL_BYTES:
        raise ServiceError("invalid_avatar_image", "图片形象体积过大（上限 512KB）", http_status=400)
    if _IMAGE_DATA_URL_RE.match(url):
        return url
    parsed = urlparse(url)
    if parsed.scheme.lower() in {"http", "https"} and parsed.netloc:
        return url
    raise ServiceError(
        "invalid_avatar_image",
        "图片地址只允许 http/https 链接或 base64 图片数据",
        http_status=400,
    )


def _clamp_avatar_size(raw: Any, default: int) -> int:
    if raw is None or isinstance(raw, bool):
        value = default
    else:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = default
    return max(MIN_AVATAR_SIZE, value)


def _clamp_optional_avatar_dim(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return max(MIN_AVATAR_SIZE, value)


def _normalize_avatar_record(item: dict[str, Any]) -> dict[str, Any]:
    raw_rt = str(item.get("renderType") or "preset").strip().lower()
    render_type = raw_rt if raw_rt in AVATAR_RENDER_TYPES else "preset"
    default_size = 40 if render_type == "preset" else (120 if render_type == "html" else 68)
    default_shape = "free" if render_type in {"svg", "html"} else "circle"
    raw_shape = str(item.get("shape") or default_shape).strip().lower()
    shape = raw_shape if raw_shape in AVATAR_SHAPES else default_shape
    out: dict[str, Any] = {
        "id": str(item.get("id") or ""),
        "name": str(item.get("name") or item.get("id") or "AI 定制形象"),
        "renderType": render_type,
        "shape": shape,
        "icon": str(item.get("icon") or "sparkles"),
        "color": str(item.get("color") or ""),
        "size": _clamp_avatar_size(item.get("size"), default_size),
        "builtin": bool(item.get("builtin", False)),
    }
    for dim_key in ("width", "height"):
        dim_val = _clamp_optional_avatar_dim(item.get(dim_key))
        if dim_val is not None:
            out[dim_key] = dim_val
    for opt_key in ("prompt", "description", "code", "topbarCode", "imageUrl", "ownerUserId"):
        val = item.get(opt_key)
        if isinstance(val, str) and val:
            out[opt_key] = val
    return out


class AiGatewayQuickchatAvatarsMixin:
    """Quick Chat settings and custom avatar CRUD/sanitization."""

    if TYPE_CHECKING:
        _quickchat_mode: str
        _user_avatars: dict[str, str]
        _custom_avatars: list[dict[str, Any]]

    # ------------------------------------------------------------------
    # 3. Quick Chat Settings & Custom Avatar Generation
    # ------------------------------------------------------------------
    def _visible_custom_avatars(self, user_id: str) -> list[dict[str, Any]]:
        return [
            _normalize_avatar_record(a)
            for a in self._custom_avatars
            if isinstance(a, dict) and (not a.get("ownerUserId") or a.get("ownerUserId") == user_id)
        ]

    def get_quickchat_config(self, user_id: str = "u-admin") -> dict[str, Any]:
        builtins = [_normalize_avatar_record(a) for a in BUILTIN_QUICKCHAT_AVATARS]
        customs = self._visible_custom_avatars(user_id)
        default_avatar = builtins[0]
        stored_avatar_id = self._user_avatars.get(user_id)
        selected_avatar_id = stored_avatar_id or default_avatar["id"]
        all_avatars = [*builtins, *customs]
        selected_avatar = next((a for a in all_avatars if a["id"] == selected_avatar_id), None)
        if selected_avatar is None:
            # 旧快照可能残留已下线的内置形象 id，展示回落默认形象并把选择就
            # 地自愈，避免脏 id 继续被持久化或参与后续校验。
            selected_avatar = default_avatar
            if stored_avatar_id is not None:
                self._user_avatars[user_id] = default_avatar["id"]
        return {
            "mode": self._quickchat_mode,
            "userId": user_id,
            "selectedAvatarId": selected_avatar["id"],
            "selectedAvatar": selected_avatar,
            "builtinAvatars": builtins,
            "customAvatars": customs,
        }

    def update_quickchat_config(
        self,
        *,
        user_id: str = "u-admin",
        mode: str | None = None,
        avatar_id: str | None = None,
    ) -> dict[str, Any]:
        if mode is not None:
            if mode not in ("floating", "topbar"):
                raise ServiceError("invalid_quickchat_mode", f"Unsupported mode: {mode!r}", http_status=400)
            self._quickchat_mode = mode
        if avatar_id is not None:
            customs = self._visible_custom_avatars(user_id)
            all_ids = {a["id"] for a in (*BUILTIN_QUICKCHAT_AVATARS, *customs)}
            if avatar_id not in all_ids:
                raise ServiceError("avatar_not_found", f"Avatar {avatar_id!r} not found", http_status=404)
            self._user_avatars[user_id] = avatar_id
        return self.get_quickchat_config(user_id=user_id)

    def generate_custom_avatar(self, prompt: str, *, user_id: str = "u-admin") -> dict[str, Any]:
        text = prompt.strip()
        if not text:
            raise ServiceError("empty_avatar_prompt", "请输入形象描述", http_status=400)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        shapes = ["capsule", "cube", "circle", "bubble", "badge"]
        icons = ["sparkles", "bot", "brain", "wand", "shield-check", "zap"]
        colors = ["#00a0e9", "#722ed1", "#00b42a", "#ff7d00", "#13c2c2", "#eb2f96"]
        idx = int(digest[:4], 16)
        avatar = {
            "id": f"custom-{digest[:8]}",
            "name": f"自定义 · {text[:10]}",
            "renderType": "preset",
            "prompt": text,
            "shape": shapes[idx % len(shapes)],
            "icon": icons[(idx >> 3) % len(icons)],
            "color": colors[(idx >> 6) % len(colors)],
            "size": 40,
            "builtin": False,
            "ownerUserId": user_id,
        }
        self._custom_avatars = [
            a for a in self._custom_avatars if isinstance(a, dict) and a.get("id") != avatar["id"]
        ]
        self._custom_avatars.append(avatar)
        self._user_avatars[user_id] = avatar["id"]
        return _normalize_avatar_record(avatar)

    def _patch_custom_quickchat_avatar(
        self,
        existing: dict[str, Any],
        *,
        user_id: str,
        name: str | None,
        shape: str | None,
        icon: str | None,
        color: str | None,
        size: int | None,
        width: int | None,
        height: int | None,
        description: str | None,
        mode: str | None,
    ) -> dict[str, Any]:
        target_id = existing["id"]
        raw_existing = next(
            (
                a
                for a in self._custom_avatars
                if isinstance(a, dict)
                and a.get("id") == target_id
                and (not a.get("ownerUserId") or a.get("ownerUserId") == user_id)
            ),
            existing,
        )
        patched = _normalize_avatar_record(raw_existing)
        if name is not None:
            clean_name = str(name).strip()
            if clean_name:
                patched["name"] = clean_name[:40]
        if description is not None:
            clean_desc = str(description).strip()
            if clean_desc:
                patched["description"] = clean_desc[:200]
            else:
                patched.pop("description", None)
        if color is not None:
            patched["color"] = str(color).strip()
        if icon is not None:
            clean_icon = str(icon).strip()
            if clean_icon in AVATAR_ICONS:
                patched["icon"] = clean_icon
        if shape is not None:
            resolved_shape = str(shape).strip().lower()
            if resolved_shape in AVATAR_SHAPES:
                patched["shape"] = resolved_shape

        w_val = _clamp_optional_avatar_dim(width)
        h_val = _clamp_optional_avatar_dim(height)
        if w_val is not None:
            patched["width"] = w_val
        if h_val is not None:
            patched["height"] = h_val
        if size is not None:
            patched["size"] = _clamp_avatar_size(size, patched["size"])
            if w_val is None and h_val is None:
                patched.pop("width", None)
                patched.pop("height", None)
        elif w_val is not None or h_val is not None:
            patched["size"] = max(
                patched.get("width", patched["size"]),
                patched.get("height", patched["size"]),
            )

        normalized = _normalize_avatar_record(patched)
        self._custom_avatars = [
            a for a in self._custom_avatars if isinstance(a, dict) and a.get("id") != target_id
        ]
        self._custom_avatars.append(normalized)
        self._user_avatars[user_id] = target_id
        if mode is not None:
            self._quickchat_mode = mode
        return {"avatar": normalized, "config": self.get_quickchat_config(user_id=user_id)}

    def _find_visible_custom_avatar_index(self, avatar_id: str, user_id: str) -> int:
        return next(
            (
                i
                for i, a in enumerate(self._custom_avatars)
                if isinstance(a, dict)
                and a.get("id") == avatar_id
                and (not a.get("ownerUserId") or a.get("ownerUserId") == user_id)
            ),
            -1,
        )

    def _upsert_custom_avatar_record(self, record: dict[str, Any]) -> None:
        target_id = record["id"]
        idx = next(
            (i for i, a in enumerate(self._custom_avatars) if isinstance(a, dict) and a.get("id") == target_id),
            -1,
        )
        if idx >= 0:
            self._custom_avatars[idx] = record
        else:
            self._custom_avatars.append(record)

    def _build_custom_avatar_record(
        self,
        *,
        target_id: str,
        user_id: str,
        name: str | None,
        require_name: bool = False,
        render_type: str = "preset",
        shape: str | None = None,
        icon: str | None = None,
        color: str | None = None,
        size: int | None = None,
        width: int | None = None,
        height: int | None = None,
        code: str | None = None,
        image_url: str | None = None,
        description: str | None = None,
        prompt: str | None = None,
    ) -> dict[str, Any]:
        rt_val = str(render_type or "preset").strip().lower()
        if rt_val not in AVATAR_RENDER_TYPES:
            raise ServiceError("invalid_avatar_type", f"Unsupported renderType: {render_type!r}", http_status=400)

        clean_desc = str(description or "").strip()
        raw_name = str(name or "").strip()
        if require_name and not raw_name:
            raise ServiceError("empty_avatar_name", "请输入形象名称", http_status=400)
        clean_name = raw_name or (clean_desc[:18] if clean_desc else "AI 定制形象")
        clean_color = str(color or "").strip()
        clean_icon = str(icon or "sparkles").strip()
        if clean_icon not in AVATAR_ICONS:
            clean_icon = "sparkles"

        clean_code = ""
        clean_image = ""
        if rt_val == "svg":
            clean_code = _sanitize_avatar_svg(code or "")
            default_shape = "free"
            default_size = 68
        elif rt_val == "html":
            clean_code = _validate_avatar_html(code or "")
            default_shape = "free"
            default_size = 120
        elif rt_val == "image":
            clean_image = _validate_avatar_image_url(image_url or "")
            default_shape = "circle"
            default_size = 64
        else:
            default_shape = "capsule"
            default_size = 40

        resolved_shape = str(shape or default_shape).strip().lower()
        if resolved_shape not in AVATAR_SHAPES:
            resolved_shape = default_shape

        resolved_width = _clamp_optional_avatar_dim(width)
        resolved_height = _clamp_optional_avatar_dim(height)
        if size is None and (resolved_width is not None or resolved_height is not None):
            size_fallback = max(resolved_width or default_size, resolved_height or default_size)
        else:
            size_fallback = default_size

        record: dict[str, Any] = {
            "id": target_id,
            "name": clean_name[:40],
            "renderType": rt_val,
            "shape": resolved_shape,
            "icon": clean_icon,
            "color": clean_color,
            "size": _clamp_avatar_size(size, size_fallback),
            "builtin": False,
            "ownerUserId": user_id,
        }
        if resolved_width is not None:
            record["width"] = resolved_width
        if resolved_height is not None:
            record["height"] = resolved_height
        if clean_desc:
            record["description"] = clean_desc[:200]
        if prompt and str(prompt).strip():
            record["prompt"] = str(prompt).strip()
        if clean_code:
            record["code"] = clean_code
        if clean_image:
            record["imageUrl"] = clean_image
        return record

    def create_custom_quickchat_avatar(
        self,
        *,
        user_id: str = "u-admin",
        name: str | None = None,
        render_type: str = "html",
        shape: str | None = None,
        icon: str | None = None,
        color: str | None = None,
        size: int | None = None,
        width: int | None = None,
        height: int | None = None,
        code: str | None = None,
        image_url: str | None = None,
        description: str | None = None,
        activate: bool = True,
    ) -> dict[str, Any]:
        target_id = f"custom-{secrets.token_hex(4)}"
        record = self._build_custom_avatar_record(
            target_id=target_id,
            user_id=user_id,
            name=name,
            require_name=True,
            render_type=render_type,
            shape=shape,
            icon=icon,
            color=color,
            size=size,
            width=width,
            height=height,
            code=code,
            image_url=image_url,
            description=description,
        )
        self._custom_avatars.append(record)
        if activate:
            self._user_avatars[user_id] = target_id
        normalized = _normalize_avatar_record(record)
        return {"avatar": normalized, "config": self.get_quickchat_config(user_id=user_id)}

    def update_custom_quickchat_avatar(
        self,
        avatar_id: str,
        *,
        user_id: str = "u-admin",
        name: Any = _AVATAR_UNSET,
        render_type: Any = _AVATAR_UNSET,
        shape: Any = _AVATAR_UNSET,
        icon: Any = _AVATAR_UNSET,
        color: Any = _AVATAR_UNSET,
        size: Any = _AVATAR_UNSET,
        width: Any = _AVATAR_UNSET,
        height: Any = _AVATAR_UNSET,
        code: Any = _AVATAR_UNSET,
        image_url: Any = _AVATAR_UNSET,
        description: Any = _AVATAR_UNSET,
        activate: bool = False,
    ) -> dict[str, Any]:
        clean_id = str(avatar_id or "").strip()
        if clean_id in {a["id"] for a in BUILTIN_QUICKCHAT_AVATARS}:
            raise ServiceError("builtin_avatar_readonly", "内置形象不可编辑", http_status=400)
        idx = self._find_visible_custom_avatar_index(clean_id, user_id)
        if idx < 0:
            raise ServiceError("avatar_not_found", f"Avatar {clean_id!r} not found", http_status=404)

        raw_existing = self._custom_avatars[idx]
        existing = _normalize_avatar_record(raw_existing)

        next_name = existing["name"] if name is _AVATAR_UNSET else name
        next_rt = existing["renderType"] if render_type is _AVATAR_UNSET else render_type
        next_shape = existing["shape"] if shape is _AVATAR_UNSET else shape
        next_icon = existing["icon"] if icon is _AVATAR_UNSET else icon
        next_color = existing["color"] if color is _AVATAR_UNSET else color
        next_desc = existing.get("description", "") if description is _AVATAR_UNSET else description
        next_code = existing.get("code", "") if code is _AVATAR_UNSET else code
        next_image = existing.get("imageUrl", "") if image_url is _AVATAR_UNSET else image_url

        if width is _AVATAR_UNSET and height is _AVATAR_UNSET:
            if size is _AVATAR_UNSET:
                next_size = existing.get("size")
                next_width = existing.get("width")
                next_height = existing.get("height")
            else:
                next_size = size
                next_width = None
                next_height = None
        else:
            next_width = existing.get("width") if width is _AVATAR_UNSET else width
            next_height = existing.get("height") if height is _AVATAR_UNSET else height
            next_size = None if size is _AVATAR_UNSET else size

        record = self._build_custom_avatar_record(
            target_id=clean_id,
            user_id=str(raw_existing.get("ownerUserId") or user_id),
            name=next_name,
            require_name=True,
            render_type=next_rt,
            shape=next_shape,
            icon=next_icon,
            color=next_color,
            size=next_size,
            width=next_width,
            height=next_height,
            code=next_code,
            image_url=next_image,
            description=next_desc,
            prompt=existing.get("prompt"),
        )
        self._custom_avatars[idx] = record
        if activate:
            self._user_avatars[user_id] = clean_id
        normalized = _normalize_avatar_record(record)
        return {"avatar": normalized, "config": self.get_quickchat_config(user_id=user_id)}

    def save_quickchat_avatar(
        self,
        *,
        user_id: str = "u-admin",
        avatar_id: str | None = None,
        name: str | None = None,
        render_type: str | None = None,
        shape: str | None = None,
        icon: str | None = None,
        color: str | None = None,
        size: int | None = None,
        width: int | None = None,
        height: int | None = None,
        code: str | None = None,
        image_url: str | None = None,
        description: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        if mode is not None and mode not in ("floating", "topbar"):
            raise ServiceError("invalid_quickchat_mode", f"Unsupported mode: {mode!r}", http_status=400)

        clean_aid = str(avatar_id or "").strip()
        builtin_ids = {a["id"] for a in BUILTIN_QUICKCHAT_AVATARS}
        if clean_aid and code is None and image_url is None:
            customs = self._visible_custom_avatars(user_id)
            matched = next(
                (a for a in (*BUILTIN_QUICKCHAT_AVATARS, *customs) if a["id"] == clean_aid),
                None,
            )
            if not matched:
                raise ServiceError("avatar_not_found", f"Avatar {clean_aid!r} not found", http_status=404)
            has_patch_fields = any(
                v is not None for v in (name, shape, icon, color, size, width, height, description)
            )
            if not has_patch_fields or clean_aid in builtin_ids:
                if mode is not None:
                    self._quickchat_mode = mode
                self._user_avatars[user_id] = clean_aid
                return {"avatar": matched, "config": self.get_quickchat_config(user_id=user_id)}
            return self._patch_custom_quickchat_avatar(
                matched,
                user_id=user_id,
                name=name,
                shape=shape,
                icon=icon,
                color=color,
                size=size,
                width=width,
                height=height,
                description=description,
                mode=mode,
            )

        existing_custom = next(
            (a for a in self._visible_custom_avatars(user_id) if clean_aid and a["id"] == clean_aid),
            None,
        )
        is_updating_existing = existing_custom is not None and clean_aid not in builtin_ids
        target_id = existing_custom["id"] if is_updating_existing and existing_custom is not None else f"custom-{secrets.token_hex(4)}"

        if render_type is not None:
            resolved_rt = render_type
        elif (
            is_updating_existing
            and existing_custom is not None
            and (
                (code is not None and existing_custom["renderType"] in {"svg", "html"})
                or (image_url is not None and existing_custom["renderType"] == "image")
                or (code is None and image_url is None)
            )
        ):
            resolved_rt = existing_custom["renderType"]
        elif image_url is not None and code is None:
            resolved_rt = "image"
        elif code is not None:
            resolved_rt = "svg" if code.lstrip().lower().startswith("<svg") else "html"
        else:
            resolved_rt = "preset"

        if is_updating_existing and existing_custom is not None:
            # 原地替换已有自定义形象的源码/图片时，保留未显式传入的名称、尺寸与样式元信息。
            next_name = existing_custom["name"] if name is None else name
            next_shape = existing_custom["shape"] if shape is None else shape
            next_icon = existing_custom["icon"] if icon is None else icon
            next_color = existing_custom["color"] if color is None else color
            next_desc = existing_custom.get("description") if description is None else description
            next_prompt = existing_custom.get("prompt")
            owner_uid = str(existing_custom.get("ownerUserId") or user_id)
            if width is None and height is None:
                if size is None:
                    next_size = existing_custom.get("size")
                    next_width = existing_custom.get("width")
                    next_height = existing_custom.get("height")
                else:
                    next_size = size
                    next_width = None
                    next_height = None
            else:
                next_width = existing_custom.get("width") if width is None else width
                next_height = existing_custom.get("height") if height is None else height
                next_size = size
        else:
            next_name = name
            next_shape = shape
            next_icon = icon
            next_color = color
            next_desc = description
            next_prompt = None
            owner_uid = user_id
            next_size = size
            next_width = width
            next_height = height

        record = self._build_custom_avatar_record(
            target_id=target_id,
            user_id=owner_uid,
            name=next_name,
            require_name=False,
            render_type=resolved_rt,
            shape=next_shape,
            icon=next_icon,
            color=next_color,
            size=next_size,
            width=next_width,
            height=next_height,
            code=code,
            image_url=image_url,
            description=next_desc,
            prompt=next_prompt,
        )
        self._upsert_custom_avatar_record(record)
        self._user_avatars[user_id] = target_id
        if mode is not None:
            self._quickchat_mode = mode
        normalized = _normalize_avatar_record(record)
        return {"avatar": normalized, "config": self.get_quickchat_config(user_id=user_id)}

    def delete_custom_quickchat_avatar(self, avatar_id: str, *, user_id: str = "u-admin") -> dict[str, Any]:
        clean_id = str(avatar_id or "").strip()
        if clean_id in {a["id"] for a in BUILTIN_QUICKCHAT_AVATARS}:
            raise ServiceError("builtin_avatar_readonly", "内置形象不可删除", http_status=400)
        idx = self._find_visible_custom_avatar_index(clean_id, user_id)
        if idx < 0:
            raise ServiceError("avatar_not_found", f"Avatar {clean_id!r} not found", http_status=404)
        self._custom_avatars.pop(idx)
        for uid, sel_id in list(self._user_avatars.items()):
            if sel_id == clean_id:
                self._user_avatars[uid] = "capsule-star"
        return self.get_quickchat_config(user_id=user_id)

    def reset_quickchat_config(self, user_id: str = "u-admin") -> dict[str, Any]:
        self._quickchat_mode = "floating"
        self._user_avatars[user_id] = "capsule-star"
        return self.get_quickchat_config(user_id=user_id)
