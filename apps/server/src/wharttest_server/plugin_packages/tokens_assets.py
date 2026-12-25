"""Short-lived HMAC tokens for plugin static assets, T2 iframe bridge, and jailed asset lookup."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import posixpath
import time
from pathlib import Path
from typing import Any

from wharttest_contracts import ServiceError

from .common import (
    _B64URL_RE,
    _EXP_RE,
    ALLOWED_STATIC_ASSET_EXTS,
    PLUGIN_ID_RE,
    VERSION_RE,
    plugin_version_dir,
)

PLUGIN_ASSET_TOKEN_BUCKET_SECONDS = 900
_ASSET_TOKEN_PURPOSE = "wharttest.plugin.asset.v2"
_T2_BRIDGE_TOKEN_PURPOSE = "wharttest.t2.bridge.v1"


def _asset_token_mac(
    secret: bytes,
    *,
    plugin_id: str,
    version: str,
    claims_b64: str,
    exp: int,
) -> str:
    if any("\n" in val for val in (plugin_id, version, claims_b64)):
        raise ValueError("Token fields must not contain newlines")
    payload = f"{_ASSET_TOKEN_PURPOSE}\n{plugin_id}\n{version}\n{claims_b64}\n{exp}".encode()
    digest = hmac.new(secret, payload, hashlib.sha256).digest()[:18]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _t2_bridge_token_mac(secret: bytes, *, exp: int, claims_b64: str) -> str:
    payload = f"{_T2_BRIDGE_TOKEN_PURPOSE}\n{exp}\n{claims_b64}".encode("ascii")
    digest = hmac.new(secret, payload, hashlib.sha256).digest()[:24]
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def sign_t2_bridge_token(
    secret: bytes,
    *,
    plugin_id: str,
    version: str,
    user_id: str,
    tenant_id: str,
    project_id: str = "",
    now: float | None = None,
    exp: int | None = None,
) -> str:
    """Issue a deterministic HMAC-SHA256 T2 bridge token scoped to user/tenant/project/plugin."""
    now_ts = int(time.time() if now is None else now)
    resolved_exp = (
        int(exp)
        if exp is not None
        else (now_ts // PLUGIN_ASSET_TOKEN_BUCKET_SECONDS + 2) * PLUGIN_ASSET_TOKEN_BUCKET_SECONDS
    )
    claims_json = json.dumps(
        {
            "p": plugin_id,
            "v": version,
            "u": user_id,
            "t": tenant_id,
            "prj": project_id,
        },
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    claims_b64 = base64.urlsafe_b64encode(claims_json).decode("ascii").rstrip("=")
    sig = _t2_bridge_token_mac(secret, exp=resolved_exp, claims_b64=claims_b64)
    return f"{resolved_exp}.{claims_b64}.{sig}"


def verify_t2_bridge_token(
    secret: bytes,
    token: str,
    *,
    plugin_id: str | None = None,
    user_id: str | None = None,
    tenant_id: str | None = None,
    project_id: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify a T2 bridge token against expiry, signature, and principal/plugin scope.

    ``user_id`` / ``tenant_id`` 缺省（None）进入 standalone 口径：只验签、有效期与 claims
    完整性，不与请求级身份比对——供「无会话 Cookie 的插件上下文」用 ?bridge= 查询参数
    鉴权（如插件 trace 在线回放），主体一致性由调用方按返回的 claims 自行收口。
    """

    def _invalid() -> ServiceError:
        return ServiceError(
            "invalid_t2_bridge_token",
            "T2 插件桥接会话无效或已过期",
            http_status=403,
        )

    if (user_id is None) != (tenant_id is None):
        raise _invalid()
    if not isinstance(token, str) or not token:
        raise _invalid()
    parts = token.split(".")
    if len(parts) != 3:
        raise _invalid()
    exp_str, claims_b64, sig = parts
    if (
        not _EXP_RE.match(exp_str)
        or not _B64URL_RE.match(claims_b64)
        or not _B64URL_RE.match(sig)
    ):
        raise _invalid()
    exp = int(exp_str)
    now_ts = int(time.time() if now is None else now)
    if exp < now_ts:
        raise _invalid()
    expected_sig = _t2_bridge_token_mac(secret, exp=exp, claims_b64=claims_b64)
    if not hmac.compare_digest(sig, expected_sig):
        raise _invalid()
    try:
        padded = claims_b64 + "=" * (-len(claims_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (UnicodeDecodeError, binascii.Error, json.JSONDecodeError, ValueError) as exc:
        raise _invalid() from exc
    if not isinstance(claims, dict):
        raise _invalid()
    tok_pid = str(claims.get("p") or "")
    tok_ver = str(claims.get("v") or "")
    tok_user = str(claims.get("u") or "")
    tok_tenant = str(claims.get("t") or "")
    tok_project = str(claims.get("prj") or "")
    if not tok_pid or not tok_ver or not tok_user or not tok_tenant:
        raise _invalid()
    if user_id is not None and tok_user != user_id:
        raise _invalid()
    if tenant_id is not None and tok_tenant != tenant_id:
        raise _invalid()
    if project_id is not None and tok_project != project_id:
        raise _invalid()
    if plugin_id is not None and tok_pid != plugin_id:
        raise _invalid()
    return {
        "pluginId": tok_pid,
        "version": tok_ver,
        "userId": tok_user,
        "tenantId": tok_tenant,
        "projectId": tok_project,
        "exp": exp,
    }


def sign_plugin_asset_token(
    secret: bytes,
    *,
    plugin_id: str,
    version: str,
    project_id: str = "",
    user_id: str = "",
    tenant_id: str = "",
    now: float | None = None,
    exp: int | None = None,
) -> str:
    """Issue a short-lived HMAC-SHA256 path token scoped to (pluginId, version, projectId, userId, tenantId)."""
    now_ts = int(time.time() if now is None else now)
    resolved_exp = (
        int(exp)
        if exp is not None
        else (now_ts // PLUGIN_ASSET_TOKEN_BUCKET_SECONDS + 2) * PLUGIN_ASSET_TOKEN_BUCKET_SECONDS
    )
    claims_json = json.dumps(
        {"prj": project_id, "u": user_id, "t": tenant_id},
        separators=(",", ":"),
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    claims_b64 = base64.urlsafe_b64encode(claims_json).decode("ascii").rstrip("=")
    sig = _asset_token_mac(
        secret,
        plugin_id=plugin_id,
        version=version,
        claims_b64=claims_b64,
        exp=resolved_exp,
    )
    return f"{resolved_exp}.{claims_b64}.{sig}"


def verify_plugin_asset_token_claims(
    secret: bytes,
    token: str,
    *,
    plugin_id: str,
    version: str,
    now: float | None = None,
) -> dict[str, Any]:
    """Verify plugin asset path token & expiry, returning decoded scope claims."""

    def _invalid() -> ServiceError:
        return ServiceError(
            "invalid_asset_token",
            "插件静态资源访问令牌无效或已过期",
            http_status=401,
        )

    if not isinstance(token, str) or not token:
        raise _invalid()
    parts = token.split(".")
    if len(parts) != 3:
        raise _invalid()
    exp_str, claims_b64, sig = parts
    if (
        not _EXP_RE.match(exp_str)
        or not _B64URL_RE.match(sig)
        or not _B64URL_RE.match(claims_b64)
    ):
        raise _invalid()
    exp = int(exp_str)
    now_ts = int(time.time() if now is None else now)
    if exp < now_ts:
        raise _invalid()
    try:
        expected_sig = _asset_token_mac(
            secret,
            plugin_id=plugin_id,
            version=version,
            claims_b64=claims_b64,
            exp=exp,
        )
    except ValueError as exc:
        raise _invalid() from exc
    if not hmac.compare_digest(sig, expected_sig):
        raise _invalid()
    try:
        padded = claims_b64 + "=" * (-len(claims_b64) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (UnicodeDecodeError, binascii.Error, json.JSONDecodeError, ValueError) as exc:
        raise _invalid() from exc
    if not isinstance(claims, dict):
        raise _invalid()
    return {
        "projectId": str(claims.get("prj") or ""),
        "userId": str(claims.get("u") or ""),
        "tenantId": str(claims.get("t") or ""),
        "exp": exp,
    }


def verify_plugin_asset_token(
    secret: bytes,
    token: str,
    *,
    plugin_id: str,
    version: str,
    now: float | None = None,
) -> str:
    """Verify plugin asset path token & expiry, returning the bound projectId."""
    claims = verify_plugin_asset_token_claims(
        secret,
        token,
        plugin_id=plugin_id,
        version=version,
        now=now,
    )
    return str(claims["projectId"])


def resolve_plugin_asset_file(
    plugins_root: Path, plugin_id: str, version: str, asset_path: str
) -> Path:
    """Resolve an allowlisted static frontend asset strictly within a plugin version directory."""
    if not PLUGIN_ID_RE.match(plugin_id) or not VERSION_RE.match(version):
        raise ServiceError("plugin_asset_not_found", "非法插件标识或版本号", http_status=404)
    raw = (asset_path or "").replace("\\", "/").strip("/")
    if not raw or "\x00" in raw or ".." in raw.split("/"):
        raise ServiceError("plugin_asset_not_found", "无效静态资源路径", http_status=404)
    clean = posixpath.normpath(raw)
    if (
        clean.startswith("../")
        or clean == ".."
        or any(seg in ("__pycache__", ".pytest_cache") for seg in clean.split("/"))
    ):
        raise ServiceError("plugin_asset_not_found", "静态资源路径越界", http_status=404)

    ver_dir = plugin_version_dir(plugins_root, plugin_id, version).resolve()
    raw_candidate = ver_dir / clean
    if raw_candidate.is_symlink():
        raise ServiceError("plugin_asset_not_found", "插件静态资源不存在", http_status=404)
    candidate = raw_candidate.resolve()
    if not candidate.is_relative_to(ver_dir) or not candidate.is_file():
        raise ServiceError("plugin_asset_not_found", "插件静态资源不存在", http_status=404)
    if candidate.suffix.lower() not in ALLOWED_STATIC_ASSET_EXTS:
        raise ServiceError("plugin_asset_forbidden", "禁止访问非前端静态资源", http_status=404)
    return candidate
