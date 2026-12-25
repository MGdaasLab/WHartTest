from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx
from wharttest_contracts import ServiceError

# SkillHub（https://skillhub.mgdaas.com）是技能包的公开目录站点：
#   GET /api/v1/skills                              -> 目录（page / limit 分页；page 是 0 基偏移量）
#   GET /api/v1/skills/{slug}                      -> 技能详情（含 latestVersion）
#   GET /api/v1/skills/{ns}/{name}/versions/{v}/download -> 技能包 zip（需要 Bearer token，匿名 401）
#
# 实测（2026-11-21）：keyword / q / search / category 等服务端一律忽略，搜索与分类
# 只能在平台侧本地过滤；总目录 67 条（page=0&limit=100 一次取完）。
DEFAULT_BASE_URL = "https://skillhub.mgdaas.com"
BASE_URL_ENV = "WHARTTEST_SKILLHUB_URL"
TOKEN_ENV = "WHARTTEST_SKILLHUB_TOKEN"

DEFAULT_TIMEOUT_SECONDS = 10.0
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_PACKAGE_BYTES = 20 * 1024 * 1024


def _normalize_base_url(raw: str | None) -> str:
    text = (raw or "").strip() or DEFAULT_BASE_URL
    text = text.rstrip("/")
    if not text.startswith(("http://", "https://")):
        raise ServiceError(
            "skillhub_not_configured",
            f"SkillHub 地址配置无效（{BASE_URL_ENV} 必须是 http(s) 地址）。",
            http_status=503,
        )
    return text


MAX_SKILL_ID_LENGTH = 80
# 与 /api/v1/ai/skills/ 下单段静态子路由重名的保留字（新增单段静态子路由须同步登记）。
RESERVED_SKILL_IDS: frozenset[str] = frozenset({"store", "import"})


def require_slug(slug: str) -> str:
    """校验技能 slug（SkillHub 口径为 'namespace--name'），拒绝路径分隔符、危险字符、超长与保留字。"""
    text = (slug or "").strip()
    if not text:
        raise ServiceError("invalid_skill_id", "技能 ID 不能为空", http_status=400)
    if len(text) > MAX_SKILL_ID_LENGTH:
        raise ServiceError(
            "invalid_skill_id",
            f"技能 ID 长度不能超过 {MAX_SKILL_ID_LENGTH} 个字符。",
            http_status=400,
        )
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    if not set(text) <= allowed or text in {".", ".."}:
        raise ServiceError(
            "invalid_skill_id",
            f"技能 ID {text!r} 不是合法的 SkillHub slug（只允许字母、数字、点、下划线与连字符）。",
            http_status=400,
        )
    if text.lower() in RESERVED_SKILL_IDS:
        raise ServiceError(
            "invalid_skill_id",
            "技能 ID 与系统保留路由段重名，请更换其它标识。",
            http_status=400,
        )
    return text


class SkillHubClient:
    """SkillHub 目录读取 / 技能包下载客户端。

    凭据只来自环境变量 WHARTTEST_SKILLHUB_TOKEN（Bearer），地址来自
    WHARTTEST_SKILLHUB_URL；两者都不写死、也不回显到日志或异常文案里。
    所有失败都归类成 ServiceError，调用方与前端可以直接展示中文原因：
    未配置凭据 / 凭据失效 / 技能不存在 / 网络不可达 / 远端返回异常。
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = _normalize_base_url(
            base_url if base_url is not None else os.environ.get(BASE_URL_ENV, "")
        )
        self._token = (token if token is not None else os.environ.get(TOKEN_ENV, "")).strip()
        self.timeout = timeout
        self._transport = transport

    def __repr__(self) -> str:  # pragma: no cover - 只用于调试输出，绝不泄露 token
        return f"SkillHubClient(base_url={self.base_url!r}, hasToken={bool(self._token)})"

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------
    def list_skills(self, keyword: str | None = None) -> list[dict[str, Any]]:
        """读取 SkillHub 完整目录（自动翻页）。

        目录是匿名可读的：没有配置令牌也能浏览；只有下载技能包与校验账号需要令牌。
        远端没有搜索接口（q 参数会被忽略），关键词在本地按
        名称 / slug / 摘要 / 标签做大小写不敏感的子串过滤。
        """
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        # 注意：SkillHub 的分页是 0 基的（offset = page * limit），page=0 才是第一页。
        for page in range(MAX_PAGES):
            payload = self._get_json(
                "/api/v1/skills",
                params={"page": str(page), "limit": str(PAGE_SIZE)},
                requires_token=False,
            )
            batch = payload.get("items")
            if not isinstance(batch, list):
                raise ServiceError(
                    "skillhub_bad_response",
                    "SkillHub 返回的技能目录格式异常（缺少 items 列表）。",
                    http_status=502,
                )
            added = 0
            for raw in batch:
                if not isinstance(raw, dict):
                    continue
                slug = str(raw.get("slug") or "").strip()
                if slug and slug in seen:
                    continue
                if slug:
                    seen.add(slug)
                items.append(raw)
                added += 1
            # 空页（翻到末页）或远端忽略 page 参数时立刻收敛，避免无限翻页。
            if not batch or added == 0:
                break
        return _filter_by_keyword(items, keyword)

    def get_skill(self, slug: str) -> dict[str, Any]:
        """读取单个技能详情（skill / latestVersion / owner / moderation），匿名可读。"""
        clean = require_slug(slug)
        payload = self._get_json(
            f"/api/v1/skills/{quote(clean, safe='')}", requires_token=False
        )
        if not isinstance(payload.get("skill"), dict):
            raise ServiceError(
                "skillhub_bad_response",
                f"SkillHub 返回的技能详情格式异常（{clean}）。",
                http_status=502,
            )
        return payload

    def list_namespaces(self) -> list[dict[str, str]]:
        """读取 SkillHub 命名空间清单（需要令牌）→ [{slug, label, description}]。

        失败（未配置令牌 / 401 / 网络不可达 / 返回格式异常）一律返回空列表：
        技能列表页会退回用 slug 当分类名，不能因为分类字典取不到就让整个市场报错。
        """
        try:
            payload = self._get_json("/api/v1/namespaces")
        except ServiceError:
            return []
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            return []
        rows: list[dict[str, str]] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            slug = str(raw.get("slug") or "").strip()
            if not slug:
                continue
            rows.append(
                {
                    "slug": slug,
                    "label": str(raw.get("displayName") or raw.get("label") or slug),
                    "description": str(raw.get("description") or ""),
                }
            )
        return rows

    def get_current_user(self) -> dict[str, Any]:
        """校验当前令牌是否有效，并返回远端账号信息（displayName / email / userId）。

        用于设置页的"先测后存"：401/403 会归类成 skillhub_unauthorized。
        """
        payload = self._get_json("/api/v1/auth/me")
        # 实测响应是统一信封：{"code":0,"msg":"Fetched successfully","data":{userId,displayName,email,...}}
        code = payload.get("code")
        if code not in (None, 0):
            raise ServiceError(
                "skillhub_error",
                f"SkillHub 账号校验失败：{payload.get('msg') or '未知错误'}",
                http_status=502,
            )
        data = payload.get("data")
        if isinstance(data, dict):
            user = data
        elif isinstance(payload.get("user"), dict):
            user = payload["user"]
        else:
            user = payload
        display = user.get("displayName") or user.get("name") or user.get("username") or ""
        return {
            "displayName": str(display),
            "email": str(user.get("email") or ""),
            "userId": str(user.get("userId") or ""),
        }

    def download_version(self, slug: str, version: str) -> bytes:
        """下载技能包 zip 字节。SkillHub 要求登录态，匿名请求会返回 401。"""
        clean = require_slug(slug)
        clean_version = (version or "").strip()
        if not clean_version:
            raise ServiceError("invalid_skill_version", "技能版本不能为空", http_status=400)
        # 实测（2026-11-21）：下载路由要的是 namespace + name 两段路径，
        # 直接用整段 slug（namespace--name）拼 /skills/{slug}/versions/.../download 会 404。
        url = (
            f"{self.base_url}/api/v1/skills/{_download_path(clean)}"
            f"/versions/{quote(clean_version, safe='')}/download"
        )
        resp = self._send("GET", url)
        if resp.status_code in (401, 403):
            raise ServiceError(
                "skillhub_unauthorized",
                "SkillHub 凭据缺失或失效：下载技能包需要有效的访问令牌，"
                "请在 Skills 市场的 SkillHub 配置里重新填写（环境变量 WHARTTEST_SKILLHUB_TOKEN 仅作备用）。",
                http_status=503,
            )
        if resp.status_code == 404:
            raise ServiceError(
                "skillhub_not_found",
                f"SkillHub 上不存在技能包 {clean}@{clean_version}。",
                http_status=404,
            )
        if resp.status_code >= 400:
            raise ServiceError(
                "skillhub_error",
                f"SkillHub 下载技能包失败（HTTP {resp.status_code}）。",
                http_status=502,
            )
        data = resp.content or b""
        if not data:
            raise ServiceError(
                "skillhub_bad_response",
                f"SkillHub 返回了空的技能包（{clean}@{clean_version}）。",
                http_status=502,
            )
        if len(data) > MAX_PACKAGE_BYTES:
            raise ServiceError(
                "skill_package_too_large",
                f"技能包超过 {MAX_PACKAGE_BYTES // (1024 * 1024)}MB 上限，已拒绝安装。",
                http_status=400,
            )
        return data

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _require_token(self) -> str:
        if not self._token:
            raise ServiceError(
                "skillhub_not_configured",
                "尚未配置 SkillHub 访问令牌：请在 Skills 市场的 SkillHub 配置里填写访问令牌"
                "（SkillHub 账号设置中生成）。环境变量 WHARTTEST_SKILLHUB_TOKEN 仅作备用。",
                http_status=503,
            )
        return self._token

    def _send(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        requires_token: bool = True,
    ) -> httpx.Response:
        if requires_token:
            self._require_token()
        try:
            with httpx.Client(
                timeout=self.timeout,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                return client.request(method, url, headers=self._headers(), params=params)
        except (httpx.HTTPError, OSError) as exc:
            raise ServiceError(
                "skillhub_unreachable",
                f"无法连接 SkillHub（{self.base_url}）：{type(exc).__name__}。"
                "请检查网络或 WHARTTEST_SKILLHUB_URL 配置。",
                http_status=503,
            ) from exc

    def _get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        requires_token: bool = True,
    ) -> dict[str, Any]:
        resp = self._send(
            "GET", f"{self.base_url}{path}", params=params, requires_token=requires_token
        )
        if resp.status_code in (401, 403):
            raise ServiceError(
                "skillhub_unauthorized",
                "SkillHub 凭据缺失或失效：请在 Skills 市场的 SkillHub 配置里检查访问令牌是否正确、是否过期"
                "（环境变量 WHARTTEST_SKILLHUB_TOKEN 仅作备用）。",
                http_status=503,
            )
        if resp.status_code == 404:
            raise ServiceError("skillhub_not_found", "SkillHub 上找不到对应的技能。", http_status=404)
        if resp.status_code >= 400:
            raise ServiceError(
                "skillhub_error",
                f"SkillHub 请求失败（HTTP {resp.status_code}）。",
                http_status=502,
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ServiceError(
                "skillhub_bad_response",
                "SkillHub 返回的内容不是合法 JSON。",
                http_status=502,
            ) from exc
        if not isinstance(payload, dict):
            raise ServiceError(
                "skillhub_bad_response",
                "SkillHub 返回的 JSON 顶层不是对象。",
                http_status=502,
            )
        return payload


def _download_path(slug: str) -> str:
    """把 namespace--name 形式的 slug 拆成下载路由需要的两段路径；无命名空间时原样使用。"""
    if "--" in slug:
        namespace, name = slug.split("--", 1)
        if namespace and name:
            return f"{quote(namespace, safe='')}/{quote(name, safe='')}"
    return quote(slug, safe='')


def _filter_by_keyword(items: list[dict[str, Any]], keyword: str | None) -> list[dict[str, Any]]:
    text = (keyword or "").strip().lower()
    if not text:
        return items
    matched: list[dict[str, Any]] = []
    for raw in items:
        haystack = [
            str(raw.get("slug") or ""),
            str(raw.get("displayName") or ""),
            str(raw.get("summary") or ""),
        ]
        tags = raw.get("tags")
        if isinstance(tags, dict):
            haystack.extend(str(key) for key in tags)
        elif isinstance(tags, list):
            haystack.extend(str(tag) for tag in tags)
        if any(text in part.lower() for part in haystack):
            matched.append(raw)
    return matched
