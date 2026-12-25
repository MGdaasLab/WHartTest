"""远程 MCP 的 OAuth 2.0 授权实现（MCP 2025-03-26 授权流程）。

流程：401 + WWW-Authenticate → 受保护资源元数据（authorization_servers）
→ 授权服务器元数据（oauth-authorization-server / openid-configuration 兜底）
→ 动态客户端注册 → PKCE(S256) + state → 授权码换令牌 → 刷新令牌。

本模块只实现协议细节，不持有任何持久化状态；授权记录（客户端注册结果、令牌、
state/verifier）由 CoreAiGatewayService._external_mcp[sid]["oauth"] 保存。
所有 HTTP 请求都通过可注入的 httpx.Client 工厂发出，便于单测用 MockTransport。
异常文案与日志中绝不包含 access_token / refresh_token / client_secret / code /
code_verifier / state 原文。
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx
from wharttest_contracts import ServiceError

OAUTH_CALLBACK_PATH = "/api/v1/ai/mcp/oauth/callback"
PUBLIC_BASE_URL_ENV = "WHARTTEST_PUBLIC_BASE_URL"

# 浏览器无法回连平台时（callback_unreachable）仍然要给出可复制的授权地址，
# 因此注册一个约定俗成的 loopback 回调：浏览器跳转到该地址会连接失败，
# 但地址栏里保留了 code，用户把它复制回平台即可完成 manual 模式授权。
MANUAL_REDIRECT_URI = "http://127.0.0.1:8765/api/v1/ai/mcp/oauth/callback"

STATE_TTL_SECONDS = 600
DEFAULT_TIMEOUT_SECONDS = 10.0

_UNREACHABLE_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}


@dataclass(frozen=True)
class OAuthServerMetadata:
    """一次发现得到的授权服务器信息（只保留发起授权/token 请求所需字段）。"""

    resource: str
    authorization_server: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None = None
    scopes_supported: tuple[str, ...] = ()


class _MetadataNotFound(Exception):
    """元数据端点明确不存在（404/410），不代表网络故障。"""


# ----------------------------------------------------------------------
# 工具函数
# ----------------------------------------------------------------------
def iso_after(seconds: int) -> str:
    """返回「现在 + seconds」的 UTC ISO 时间（与存储里的 expiresAt 同口径）。"""
    return (datetime.now(UTC) + timedelta(seconds=int(seconds))).isoformat(timespec="seconds")


def _safe_url(url: str) -> str:
    """错误文案里只暴露 scheme://host/path，丢弃查询串与用户信息（可能含凭据）。"""
    parsed = urlparse(str(url or ""))
    if not parsed.scheme or not parsed.netloc:
        return "(invalid-url)"
    host = parsed.hostname or ""
    try:
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        port = ""
    return f"{parsed.scheme}://{host}{port}{parsed.path or ''}"


def _open_client(
    http_client_factory: Callable[..., httpx.Client] | None,
    timeout: float,
) -> httpx.Client:
    if http_client_factory is not None:
        return http_client_factory(timeout=timeout, follow_redirects=True)
    return httpx.Client(timeout=timeout, follow_redirects=True)


_AUTH_PARAM_RE = re.compile(
    r'(?P<key>[A-Za-z0-9_\-]+)\s*=\s*(?:"(?P<quoted>[^"]*)"|(?P<bare>[^,\s]+))'
)


def parse_www_authenticate(header: str | None) -> dict[str, str]:
    """解析 Bearer 挑战的认证参数（如 resource_metadata="https://..."）。"""
    text = (header or "").strip()
    if not text:
        return {}
    if text.lower().startswith("bearer "):
        text = text[len("bearer ") :]
    params: dict[str, str] = {}
    for match in _AUTH_PARAM_RE.finditer(text):
        value = match.group("quoted")
        if value is None:
            value = match.group("bare") or ""
        params[match.group("key").lower()] = value.strip()
    return params


def _origin_and_path(url: str) -> tuple[str, str]:
    parsed = urlparse(str(url or ""))
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ServiceError(
            "mcp_oauth_unsupported",
            "目标 MCP 服务地址不是合法的 http/https 地址，无法解析 OAuth 元数据。",
            http_status=400,
        )
    origin = f"{parsed.scheme}://{parsed.netloc}"
    return origin, (parsed.path or "").rstrip("/")


def _dedupe(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for url in urls:
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def resource_metadata_urls(resource_url: str, www_authenticate: str | None = None) -> list[str]:
    """按 RFC 9728 推导受保护资源元数据地址：挑战里声明的优先，其次 well-known。"""
    params = parse_www_authenticate(www_authenticate)
    origin, path = _origin_and_path(resource_url)
    urls: list[str] = []
    declared = str(params.get("resource_metadata") or "").strip()
    if declared:
        urls.append(declared)
    if path:
        urls.append(f"{origin}/.well-known/oauth-protected-resource{path}")
    urls.append(f"{origin}/.well-known/oauth-protected-resource")
    return _dedupe(urls)


def authorization_server_metadata_urls(issuer: str) -> list[str]:
    """RFC 8414 + OIDC Discovery：oauth-authorization-server 与 openid-configuration 双兜底。"""
    origin, path = _origin_and_path(issuer)
    urls: list[str] = []
    if path:
        urls.append(f"{origin}/.well-known/oauth-authorization-server{path}")
    urls.append(f"{origin}/.well-known/oauth-authorization-server")
    if path:
        urls.append(f"{issuer.rstrip('/')}/.well-known/oauth-authorization-server")
        urls.append(f"{origin}/.well-known/openid-configuration{path}")
    urls.append(f"{issuer.rstrip('/')}/.well-known/openid-configuration")
    if path:
        urls.append(f"{origin}/.well-known/openid-configuration")
    return _dedupe(urls)


def _fetch_json(client: httpx.Client, url: str, *, what: str) -> dict[str, Any]:
    try:
        resp = client.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise ServiceError(
            "mcp_oauth_failed",
            f"获取{what}时网络请求失败（{_safe_url(url)}，{type(exc).__name__}）。",
            http_status=502,
        ) from exc
    if resp.status_code in (404, 410):
        raise _MetadataNotFound(url)
    if resp.status_code >= 400:
        raise ServiceError(
            "mcp_oauth_failed",
            f"获取{what}失败：{_safe_url(url)} 返回 HTTP {resp.status_code}。",
            http_status=502,
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise ServiceError(
            "mcp_oauth_failed",
            f"{what}不是合法 JSON（{_safe_url(url)}）。",
            http_status=502,
        ) from exc
    if not isinstance(payload, dict):
        raise ServiceError(
            "mcp_oauth_failed",
            f"{what}格式不正确（{_safe_url(url)}）。",
            http_status=502,
        )
    return payload


def _authorization_server_metadata(
    client: httpx.Client,
    issuer: str,
    *,
    resource: str,
) -> OAuthServerMetadata | None:
    failures: list[ServiceError] = []
    for url in authorization_server_metadata_urls(issuer):
        try:
            doc = _fetch_json(client, url, what="授权服务器元数据")
        except _MetadataNotFound:
            continue
        except ServiceError as exc:
            failures.append(exc)
            continue
        authorization_endpoint = str(doc.get("authorization_endpoint") or "").strip()
        token_endpoint = str(doc.get("token_endpoint") or "").strip()
        if not authorization_endpoint or not token_endpoint:
            continue
        registration = str(doc.get("registration_endpoint") or "").strip() or None
        endpoints: list[tuple[str, str]] = [
            ("authorization_endpoint", authorization_endpoint),
            ("token_endpoint", token_endpoint),
        ]
        if registration:
            endpoints.append(("registration_endpoint", registration))
        for ep_name, ep_url in endpoints:
            parsed_ep = urlparse(ep_url)
            if parsed_ep.scheme.lower() not in ("http", "https") or not parsed_ep.netloc:
                raise ServiceError(
                    "mcp_oauth_failed",
                    f"授权服务器元数据中的 {ep_name} 非法（仅允许 http/https URL）。",
                    http_status=502,
                )
        scopes_raw = doc.get("scopes_supported")
        scopes = (
            tuple(str(s) for s in scopes_raw if str(s).strip())
            if isinstance(scopes_raw, list)
            else ()
        )
        return OAuthServerMetadata(
            resource=resource,
            authorization_server=issuer,
            authorization_endpoint=authorization_endpoint,
            token_endpoint=token_endpoint,
            registration_endpoint=registration,
            scopes_supported=scopes,
        )
    if failures:
        raise failures[-1]
    return None


def discover_oauth_metadata(
    *,
    resource_url: str,
    www_authenticate: str | None = None,
    http_client_factory: Callable[..., httpx.Client] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> OAuthServerMetadata | None:
    """完整发现：资源元数据 → authorization_servers[0] → 授权服务器元数据。

    返回 None 表示目标服务没有声明 OAuth（调用方按 mcp_oauth_unsupported 处理）；
    网络/HTTP 故障抛 mcp_oauth_failed，由调用方转成 502。
    """
    with _open_client(http_client_factory, timeout) as client:
        resource_doc: dict[str, Any] | None = None
        failures: list[ServiceError] = []
        for url in resource_metadata_urls(resource_url, www_authenticate):
            try:
                resource_doc = _fetch_json(client, url, what="OAuth 受保护资源元数据")
            except _MetadataNotFound:
                continue
            except ServiceError as exc:
                failures.append(exc)
                continue
            break
        if resource_doc is None:
            if failures:
                raise failures[-1]
            return None

        raw_servers = resource_doc.get("authorization_servers")
        servers = (
            [str(s).strip() for s in raw_servers if str(s).strip()]
            if isinstance(raw_servers, list)
            else []
        )
        if not servers:
            return None
        return _authorization_server_metadata(client, servers[0], resource=resource_url)


def discover_from_authorization_server(
    issuer: str,
    *,
    resource_url: str = "",
    http_client_factory: Callable[..., httpx.Client] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> OAuthServerMetadata:
    """已保存 authorizationServer 时重新取授权服务器元数据（换/刷令牌用）。"""
    with _open_client(http_client_factory, timeout) as client:
        metadata = _authorization_server_metadata(client, issuer, resource=resource_url)
    if metadata is None:
        raise ServiceError(
            "mcp_oauth_unsupported",
            "无法从授权服务器获取 OAuth 元数据（authorization_endpoint / token_endpoint 缺失）。",
            http_status=400,
        )
    return metadata


def probe_www_authenticate(
    *,
    resource_url: str,
    transport: str = "HTTP",
    http_client_factory: Callable[..., httpx.Client] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> str | None:
    """用不带凭据的探测请求拿 401/403 的 WWW-Authenticate 挑战。

    返回 None 表示服务未要求认证（因此没有声明 OAuth）；连接失败抛 mcp_oauth_failed。
    """
    method = "GET" if str(transport).strip().upper() == "SSE" else "POST"
    headers = {"User-Agent": "WHartTest-MCP/3.0", "Accept": "application/json, text/event-stream"}
    body: dict[str, Any] | None = None
    if method == "POST":
        body = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "WHartTest", "version": "3.0.0"},
            },
        }
    try:
        with _open_client(http_client_factory, timeout) as client:
            with client.stream(method, resource_url, headers=headers, json=body) as resp:
                status = resp.status_code
                challenge = resp.headers.get("www-authenticate")
    except httpx.HTTPError as exc:
        raise ServiceError(
            "mcp_oauth_failed",
            f"探测目标 MCP 服务失败（{_safe_url(resource_url)}，{type(exc).__name__}）。",
            http_status=502,
        ) from exc
    if status in (401, 403):
        return challenge or ""
    return None


def register_dynamic_client(
    metadata: OAuthServerMetadata,
    *,
    redirect_uris: list[str],
    client_name: str = "WHartTest",
    http_client_factory: Callable[..., httpx.Client] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, str | None] | None:
    """动态客户端注册（RFC 7591）。返回 None 表示失败，调用方据此降级 manual。"""
    endpoint = (metadata.registration_endpoint or "").strip()
    if not endpoint:
        return None
    payload: dict[str, Any] = {
        "client_name": client_name,
        "redirect_uris": list(redirect_uris),
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if metadata.scopes_supported:
        payload["scope"] = " ".join(metadata.scopes_supported)
    try:
        with _open_client(http_client_factory, timeout) as client:
            resp = client.post(endpoint, json=payload, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        return None
    if resp.status_code >= 400:
        return None
    try:
        doc = resp.json()
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    client_id = str(doc.get("client_id") or "").strip()
    if not client_id:
        return None
    client_secret = str(doc.get("client_secret") or "").strip() or None
    return {"clientId": client_id, "clientSecret": client_secret}


def generate_pkce_pair() -> tuple[str, str]:
    """生成 PKCE code_verifier 与 S256 code_challenge。"""
    verifier = secrets.token_urlsafe(48)[:64]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def generate_state() -> str:
    return secrets.token_urlsafe(32)


def build_authorize_url(
    metadata: OAuthServerMetadata,
    *,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str | None = None,
) -> str:
    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if scope:
        params["scope"] = scope
    separator = "&" if urlparse(metadata.authorization_endpoint).query else "?"
    return f"{metadata.authorization_endpoint}{separator}{urlencode(params)}"


def _normalize_token_payload(doc: dict[str, Any]) -> dict[str, Any]:
    access_token = str(doc.get("access_token") or "").strip()
    if not access_token:
        raise ServiceError(
            "mcp_oauth_token_failed",
            "OAuth 令牌端点未返回 access_token。",
            http_status=502,
        )
    raw_expires = doc.get("expires_in")
    expires_in: int | None = None
    if isinstance(raw_expires, (int, float)) and not isinstance(raw_expires, bool):
        expires_in = max(0, int(raw_expires))
    elif isinstance(raw_expires, str) and raw_expires.strip().isdigit():
        expires_in = int(raw_expires.strip())
    return {
        "accessToken": access_token,
        "refreshToken": str(doc.get("refresh_token") or "").strip() or None,
        "expiresIn": expires_in,
        "scope": str(doc.get("scope") or "").strip() or None,
        "tokenType": str(doc.get("token_type") or "Bearer").strip() or "Bearer",
    }


def _post_token_request(
    metadata: OAuthServerMetadata,
    data: dict[str, str],
    *,
    http_client_factory: Callable[..., httpx.Client] | None,
    timeout: float,
) -> httpx.Response:
    try:
        with _open_client(http_client_factory, timeout) as client:
            return client.post(
                metadata.token_endpoint,
                data=data,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            )
    except httpx.HTTPError as exc:
        raise ServiceError(
            "mcp_oauth_token_failed",
            f"请求 OAuth 令牌端点失败（{_safe_url(metadata.token_endpoint)}，{type(exc).__name__}）。",
            http_status=502,
        ) from exc


def _token_error_code(resp: httpx.Response) -> str:
    try:
        doc = resp.json()
    except ValueError:
        return ""
    if isinstance(doc, dict):
        return str(doc.get("error") or "").strip()
    return ""


def exchange_authorization_code(
    metadata: OAuthServerMetadata,
    *,
    code: str,
    client_id: str,
    client_secret: str | None,
    redirect_uri: str,
    code_verifier: str,
    http_client_factory: Callable[..., httpx.Client] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """用授权码换 token。无效/过期授权码抛 mcp_oauth_invalid_code（400）。"""
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if client_secret:
        data["client_secret"] = client_secret
    resp = _post_token_request(
        metadata, data, http_client_factory=http_client_factory, timeout=timeout
    )
    if resp.status_code >= 400:
        if _token_error_code(resp) == "invalid_grant" or resp.status_code in (400, 401):
            raise ServiceError(
                "mcp_oauth_invalid_code",
                "授权码无效或已过期，请重新发起授权。",
                http_status=400,
            )
        raise ServiceError(
            "mcp_oauth_token_failed",
            f"OAuth 令牌端点返回 HTTP {resp.status_code}。",
            http_status=502,
        )
    try:
        doc = resp.json()
    except ValueError as exc:
        raise ServiceError(
            "mcp_oauth_token_failed",
            "OAuth 令牌端点返回的不是合法 JSON。",
            http_status=502,
        ) from exc
    if not isinstance(doc, dict):
        raise ServiceError(
            "mcp_oauth_token_failed",
            "OAuth 令牌端点返回格式不正确。",
            http_status=502,
        )
    return _normalize_token_payload(doc)


def refresh_access_token(
    metadata: OAuthServerMetadata,
    *,
    refresh_token: str,
    client_id: str,
    client_secret: str | None,
    http_client_factory: Callable[..., httpx.Client] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """用 refresh_token 换新 access_token。失败抛 mcp_oauth_token_failed。"""
    data = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
    }
    if client_secret:
        data["client_secret"] = client_secret
    resp = _post_token_request(
        metadata, data, http_client_factory=http_client_factory, timeout=timeout
    )
    if resp.status_code >= 400:
        raise ServiceError(
            "mcp_oauth_token_failed",
            f"刷新 OAuth 令牌失败：令牌端点返回 HTTP {resp.status_code}。",
            http_status=502,
        )
    try:
        doc = resp.json()
    except ValueError as exc:
        raise ServiceError(
            "mcp_oauth_token_failed",
            "刷新 OAuth 令牌失败：令牌端点返回的不是合法 JSON。",
            http_status=502,
        ) from exc
    if not isinstance(doc, dict):
        raise ServiceError(
            "mcp_oauth_token_failed",
            "刷新 OAuth 令牌失败：令牌端点返回格式不正确。",
            http_status=502,
        )
    return _normalize_token_payload(doc)


def extract_authorization_code(raw: str) -> str | None:
    """支持粘贴完整回调 URL 或裸 code。"""
    text = (raw or "").strip()
    if not text:
        return None
    if "://" in text or "?" in text:
        parsed = urlparse(text)
        values = parse_qs(parsed.query).get("code")
        if values:
            cleaned = str(values[0]).strip()
            return cleaned or None
        return None
    return text


# ----------------------------------------------------------------------
# 回调地址推导（契约 §5）
# ----------------------------------------------------------------------
def _is_unreachable_host(host: str | None) -> bool:
    text = (host or "").strip().lower().strip("[]")
    if not text:
        return True
    if text in {h.strip("[]") for h in _UNREACHABLE_HOSTS}:
        return True
    if text.endswith(".localhost"):
        return True
    return text.startswith("127.")


def _normalize_base_url(raw: str | None) -> str | None:
    text = (raw or "").strip().rstrip("/")
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    if _is_unreachable_host(parsed.hostname):
        return None
    return text


def _first_header_value(value: str | None) -> str:
    return (value or "").split(",")[0].strip()


def resolve_callback_base_url(
    headers: Mapping[str, str],
    *,
    scheme: str = "http",
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """推导浏览器可访问的平台基地址；拿不到（或仅本机）时返回 None → 降级 manual。

    优先级：WHARTTEST_PUBLIC_BASE_URL → X-Forwarded-Proto + X-Forwarded-Host → Host。
    """
    env = environ if environ is not None else os.environ
    explicit = _normalize_base_url(env.get(PUBLIC_BASE_URL_ENV))
    if explicit:
        return explicit

    normalized = {str(k).lower(): str(v) for k, v in headers.items()}
    forwarded_proto = _first_header_value(normalized.get("x-forwarded-proto"))
    forwarded_host = _first_header_value(normalized.get("x-forwarded-host"))
    if forwarded_proto and forwarded_host:
        base = _normalize_base_url(f"{forwarded_proto}://{forwarded_host}")
        if base:
            return base

    host = _first_header_value(normalized.get("host"))
    if host:
        return _normalize_base_url(f"{scheme or 'http'}://{host}")
    return None


def callback_redirect_uri(base_url: str | None) -> str:
    """callback 模式用平台地址，manual 模式用 loopback 占位地址（保证授权地址可复制）。"""
    base = (base_url or "").rstrip("/")
    if base:
        return f"{base}{OAUTH_CALLBACK_PATH}"
    return MANUAL_REDIRECT_URI
