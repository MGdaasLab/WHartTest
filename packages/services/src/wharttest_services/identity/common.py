"""Shared constants, password/TOTP primitives, and request identity ContextVar."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

# 新部署基线：任何租户都必须存在一个可用的默认根组织，内置管理员归属其中。
DEFAULT_ORGANIZATION_ID = "DEFAULT"
DEFAULT_ORGANIZATION_CODE = "DEFAULT"
DEFAULT_ORGANIZATION_NAME = "默认组织"
DEFAULT_ADMIN_USER_ID = "u-admin"

# 用户「创建时间」基线（WHTEST-1336）：种子管理员与旧快照恢复的存量用户没有真实创建时间，
# 统一回填这个可读的部署基线时间，保证列表「创建时间」列不出现空白（新邀请用户写真实时间戳）。
LEGACY_USER_CREATED_AT = "2026-11-17T00:00:00+08:00"

# 权限矩阵按侧栏主菜单分组聚合的顺序（工作区 → 核心能力 → 平台治理）；menu 为 null 排在最后。
PERMISSION_MENU_ORDER: tuple[str, ...] = (
    "project-management",
    "ai",
    "nodes",
    "plugin-market",
    "user-management",
    "notifications",
    "system-management",
)

# 已下线业务域但仍需保留的权限点：历史/既有角色持有，矩阵返回 menu=null 由前端隐藏，
# 但不清除既有授权，也不因 deprecated 在快照恢复时被剥离（对话采纳仍校验 case.write）。
RETAINED_LEGACY_PERMISSIONS: frozenset[str] = frozenset({"case.write"})

# 细分写权限对应的展示能力位（与权限点同名）：plugin.manage 作为超集同时发布这些能力位，
# 保证前端可按"页面/模块"粒度门控写入口，同时不破坏老角色的展示入口。
# （ai.approval.manage 已随审批偏好退化为登录即可而退役，见 PERMISSION-REGISTRY.yaml。）
GRANULAR_WRITE_CAPABILITIES: tuple[str, ...] = (
    "ai.model.manage",
    "ai.mcp.manage",
    "ai.skill.manage",
    "system.config.manage",
)

# 项目可见性统一口径：管理员全可见；其他用户只看自建或作为成员/所有者参与的项目。
# role.data_scope 已废弃语义，仅为老快照与接口契约兼容保留，不参与可见性判定。
PROJECT_VISIBILITY_SCOPE = "自建与参与的项目"

# 项目标识不能用的值：与 GET /api/v1/projects/ 下「恰好一段」的静态路径段重名时（目前 /projects/overview、
# /projects/options 登记在动态的 /projects/{project_id} 之前），该项目的详情请求会被静态接口抢走。
# 在 /api/v1/projects/ 下新增这类静态接口时必须同步登记这里（tests/test_project_current_context.py 从路由表反推核对）。
RESERVED_PROJECT_KEYS: frozenset[str] = frozenset({"overview", "options"})


def permission_menu(entry: Any) -> str | None:
    """读取注册表条目的侧栏菜单归属；字段缺失或取值不在约定集合内时归一为 null（不抛错）。"""
    menu = getattr(entry, "menu", None)
    return menu if menu in PERMISSION_MENU_ORDER else None


ROLES_CATALOG: dict[str, dict[str, Any]] = {
    "admin": {
        "label": "平台管理员",
        "permissions": {"*"},
        "uiCapabilities": [
            "export",
            "ai.chat",
            "user.manage",
            "org.manage",
            "role.manage",
            "plugin.manage",
            "license.manage",
            "dashboard.audit",
            "dashboard.token",
        ],
    },
}


_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAX_MEM = 64 * 1024 * 1024
_PBKDF2_ROUNDS = 600_000


def _legacy_sha256_hash(password: str, effective_salt: str) -> str:
    digest = hmac.new(
        effective_salt.encode("ascii"), password.encode("utf-8"), hashlib.sha256
    ).digest()
    for _ in range(1000):
        digest = hashlib.sha256(digest + effective_salt.encode("ascii")).digest()
    return f"argon2id$v=19$s={effective_salt}${digest.hex()}"


def hash_password(password: str, salt: str | None = None) -> str:
    """使用内存困难 KDF（scrypt）哈希用户密码；无 scrypt 时退化为高轮次 PBKDF2-HMAC-SHA256。"""
    effective_salt = salt or secrets.token_hex(16)
    pw_bytes = password.encode("utf-8")
    salt_bytes = effective_salt.encode("ascii")
    if hasattr(hashlib, "scrypt"):
        digest = hashlib.scrypt(
            pw_bytes,
            salt=salt_bytes,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            maxmem=_SCRYPT_MAX_MEM,
            dklen=_SCRYPT_DKLEN,
        )
        return f"scrypt$n={_SCRYPT_N},r={_SCRYPT_R},p={_SCRYPT_P}${effective_salt}${digest.hex()}"
    digest = hashlib.pbkdf2_hmac("sha256", pw_bytes, salt_bytes, _PBKDF2_ROUNDS, dklen=_SCRYPT_DKLEN)
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${effective_salt}${digest.hex()}"


def needs_password_rehash(stored_hash: str) -> bool:
    """非当前推荐 KDF（如历史 1000 轮伪 argon2id SHA-256）应在下次登录时透明升级。"""
    if hasattr(hashlib, "scrypt"):
        return not stored_hash.startswith("scrypt$")
    return not stored_hash.startswith("pbkdf2_sha256$")


def verify_password(password: str, stored_hash: str) -> bool:
    if not stored_hash:
        return False
    parts = stored_hash.split("$")
    if parts[0] == "scrypt" and len(parts) == 4 and hasattr(hashlib, "scrypt"):
        try:
            kv = dict(item.split("=", 1) for item in parts[1].split(","))
            n = int(kv["n"])
            r = int(kv["r"])
            p = int(kv["p"])
        except (KeyError, ValueError):
            return False
        if n < 1024 or (n & (n - 1)) != 0 or r < 1 or r > 32 or p < 1 or p > 8:
            return False
        if 128 * n * r > _SCRYPT_MAX_MEM:
            return False
        try:
            salt_bytes = parts[2].encode("ascii")
            expected = bytes.fromhex(parts[3])
        except (UnicodeEncodeError, ValueError):
            return False
        if len(expected) != _SCRYPT_DKLEN:
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_bytes,
            n=n,
            r=r,
            p=p,
            maxmem=_SCRYPT_MAX_MEM,
            dklen=_SCRYPT_DKLEN,
        )
        return hmac.compare_digest(derived, expected)

    if parts[0] == "pbkdf2_sha256" and len(parts) == 4:
        try:
            rounds = int(parts[1])
            salt_bytes = parts[2].encode("ascii")
            expected = bytes.fromhex(parts[3])
        except (UnicodeEncodeError, ValueError):
            return False
        if rounds < 10_000 or rounds > 5_000_000 or len(expected) != _SCRYPT_DKLEN:
            return False
        derived = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, rounds, dklen=_SCRYPT_DKLEN)
        return hmac.compare_digest(derived, expected)

    # 兼容历史存量账户密码格式（argon2id$v=19$s=<salt>$<hex>），登录成功后会自动重哈希升级。
    if len(parts) != 4 or not parts[2].startswith("s="):
        return False
    salt = parts[2][2:]
    expected = _legacy_sha256_hash(password, salt)
    return hmac.compare_digest(expected, stored_hash)


def compute_totp(secret_b32: str, timestamp: int | None = None, step: int = 30) -> str:
    padded = secret_b32.upper() + "=" * (-len(secret_b32) % 8)
    key = base64.b32decode(padded, casefold=True)
    counter = int(timestamp if timestamp is not None else time.time()) // step
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code_int:06d}"


@dataclass(frozen=True)
class RequestIdentityContext:
    """请求级身份上下文：绑定在模块级 ContextVar 上，不挂在服务实例属性，保证 L1 pickle 快照安全。"""

    user_id: str
    tenant_id: str
    role: str
    display_name: str
    email: str
    org_id: str = ""
    session_id: str | None = None
    api_key_scopes: frozenset[str] | None = None


_REQUEST_IDENTITY_CTX: ContextVar[RequestIdentityContext | None] = ContextVar(
    "wharttest_request_identity",
    default=None,
)


def bind_request_context(
    ctx: RequestIdentityContext | None,
) -> Token[RequestIdentityContext | None]:
    return _REQUEST_IDENTITY_CTX.set(ctx)


def reset_request_context(token: Token[RequestIdentityContext | None]) -> None:
    _REQUEST_IDENTITY_CTX.reset(token)


def current_request_context() -> RequestIdentityContext | None:
    return _REQUEST_IDENTITY_CTX.get()
