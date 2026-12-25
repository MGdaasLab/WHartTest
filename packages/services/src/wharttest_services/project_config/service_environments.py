"""项目环境（``/api/v1/projects/{project_id}/environments``）的服务规则。

本模块是 :class:`CoreProjectConfigService` 的环境这一面（mixin）：

- **全局环境**：每个项目至多一份变量与请求头，作为所有环境的公共基线；环境里的同名变量 / 同名
  请求头覆盖全局（请求头按名称大小写不敏感）。
- **环境**：名称、Base URL、自己的变量 / 请求头 / 函数、数据库配置与测试账号。函数只存名称、说明与代码，
  由依赖环境的插件自行执行；底座不执行脚本。
- **数据库账号密码只写不读**：``database_json`` 只存凭据 ID 与连接信息；新环境引用数据库凭证（``sdb-``，固定取
  它的用户名与密码，不再保存取值键名），旧环境引用键值对密钥（``skv-``）时另存取值键名（默认 ``username`` /
  ``password``）。运行时由 :meth:`resolve_environment_runtime` 从 ``core_project_secret_dbs`` / 兼容的
  ``core_project_secret_kvs`` 解出，接口 item 永不带明文或掩码值。
- **测试账号（账号 / 密码 / 角色）有意明文**（用户裁决 2026-12-16：不走凭据配置）：这是低敏感的测试
  凭据，用途就是让 AI 生成登录 / 权限类用例与插件执行时直接取用；``test_accounts_json`` 明文落库，
  REST 完整视图、AI 摘要与运行时视图都带原文。数据库账号密码仍走凭据只写不读，两者口径不同。
- 每个项目至多 50 个环境；第一个环境自动成为默认环境，删除默认环境后由最近创建的一个接任；
  默认环境只能有一个（``set_default_environment`` 原子切换）。
- 环境被数据库凭证或旧键值对引用时该凭据不可删除（``secret_in_use``，data.referencedBy 是环境名列表）。
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from wharttest_contracts import ServiceError

from .db_probe import probe_database
from .service_base import (
    _F_NAME,
    DATABASE_ID_PREFIX,
    KV_ID_PREFIX,
    Actor,
    Recheck,
    _fail,
    _guarded,
    _Lifecycle,
    _object,
    _Pending,
    _row_id,
    _settled,
    _text,
)
from .store import ConfigStore

ENVIRONMENT_ID_PREFIX = "env-"
GLOBAL_ID_PREFIX = "envg-"
MAX_ENVIRONMENTS = 50
MAX_ENTRIES = 100
MAX_FUNCTIONS = 50
MAX_VALUE_CHARS = 4096
MAX_HEADER_VALUE_CHARS = 8192
MAX_FUNCTION_CODE_CHARS = 65536
MAX_FUNCTION_DESCRIPTION_CHARS = 200
MAX_BASE_URL_CHARS = 2000
MAX_TEST_ACCOUNTS = 20
MAX_ACCOUNT_CHARS = 128
MAX_TEST_PASSWORD_CHARS = 256
MAX_ROLE_CHARS = 64
DATABASE_TYPES = ("postgresql", "mysql", "oracle", "sqlserver")
_VARIABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_HTTP_SCHEME_RE = re.compile(r"^https?://", re.IGNORECASE)
_DATABASE_FIELDS = {
    "type",
    "host",
    "port",
    "database",
    "schema",
    "secretId",
    "usernameKey",
    "passwordKey",
}


def _load_json(raw: Any, expected: type) -> Any:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) and raw else expected()
    except ValueError:
        return expected()
    return parsed if isinstance(parsed, expected) else expected()


def environment_database_secret_id(row: dict[str, Any]) -> str:
    """环境行引用的键值对密钥 ID（没有数据库配置或没引用时为空串）。"""
    database = _load_json(row.get("database_json"), dict)
    value = database.get("secretId")
    return value.strip() if isinstance(value, str) else ""


def _invalid(field: str, code: str, message: str) -> ServiceError:
    return _fail(code, data={"field": field}, message=message)


def _clean_entries(raw: Any, *, kind: str) -> list[dict[str, str]]:
    """变量 / 请求头：数组，键必填且同组内不重复（大小写不敏感），值必须是字符串。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _invalid(kind, f"invalid_{kind}", "变量与请求头必须是数组")
    if len(raw) > MAX_ENTRIES:
        raise _invalid(kind, f"invalid_{kind}", f"每组最多 {MAX_ENTRIES} 项")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid(kind, f"invalid_{kind}", "变量与请求头的每一项必须是对象")
        key = item.get("key")
        value = item.get("value")
        if not isinstance(key, str) or not isinstance(value, str):
            raise _invalid(kind, f"invalid_{kind}", "变量与请求头的键和值必须是字符串")
        key = key.strip()
        if not key:
            continue
        if kind == "variables":
            if not _VARIABLE_NAME_RE.match(key):
                raise _invalid(kind, "invalid_variables", "变量名必须以字母或下划线开头，且不超过 64 个字符")
            max_chars = MAX_VALUE_CHARS
        else:
            if not _HEADER_NAME_RE.match(key):
                raise _invalid(kind, "invalid_headers", "请求头名称不合法")
            max_chars = MAX_HEADER_VALUE_CHARS
        allowed = "\n\r\t" if kind == "variables" else ""
        if len(value) > max_chars or any(not ch.isprintable() and ch not in allowed for ch in value):
            raise _invalid(kind, f"invalid_{kind}", "值过长或包含不可打印字符")
        folded = key.lower()
        if folded in seen:
            raise _invalid(kind, f"invalid_{kind}", "同一组里的键不能重复")
        seen.add(folded)
        out.append({"key": key, "value": value})
    return out


def _clean_functions(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _invalid("functions", "invalid_functions", "函数配置必须是数组")
    if len(raw) > MAX_FUNCTIONS:
        raise _invalid("functions", "invalid_functions", f"函数最多 {MAX_FUNCTIONS} 个")
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("functions", "invalid_functions", "函数的每一项必须是对象")
        name = item.get("name")
        code = item.get("code")
        description = item.get("description", "")
        if not isinstance(name, str) or not isinstance(code, str) or not isinstance(description, str):
            raise _invalid("functions", "invalid_functions", "函数的名称、说明与代码必须是字符串")
        name = name.strip()
        if not _VARIABLE_NAME_RE.match(name):
            raise _invalid("functions", "invalid_functions", "函数名必须以字母或下划线开头，且不超过 64 个字符")
        if len(code) > MAX_FUNCTION_CODE_CHARS or "\x00" in code:
            raise _invalid("functions", "invalid_functions", "函数代码过长或包含非法字符")
        description = description.strip()
        if len(description) > MAX_FUNCTION_DESCRIPTION_CHARS:
            raise _invalid("functions", "invalid_functions", "函数说明不超过 200 个字符")
        folded = name.lower()
        if folded in seen:
            raise _invalid("functions", "invalid_functions", "函数名不能重复")
        seen.add(folded)
        out.append({"name": name, "description": description, "code": code})
    return out


def _clean_base_url(raw: Any, *, required: bool) -> str:
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        raise _invalid("baseUrl", "invalid_base_url", "Base URL 必须是字符串")
    url = raw.strip()
    if required and not url:
        raise _invalid("baseUrl", "invalid_base_url", "Base URL 必填")
    if not url:
        return ""
    if len(url) > MAX_BASE_URL_CHARS or any(not ch.isprintable() for ch in url):
        raise _invalid("baseUrl", "invalid_base_url", "Base URL 过长或包含不可打印字符")
    if not _HTTP_SCHEME_RE.match(url):
        raise _invalid("baseUrl", "invalid_base_url", "Base URL 必须以 http:// 或 https:// 开头")
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise _invalid("baseUrl", "invalid_base_url", "Base URL 端口不合法") from exc
    if not parts.hostname or parts.username or parts.password:
        raise _invalid("baseUrl", "invalid_base_url", "Base URL 不合法，且不能包含用户名或密码")
    return url


def _clean_database(raw: Any) -> dict[str, Any]:
    """数据库配置只保留结构化连接信息与密钥引用；账号密码永远不落这张表。"""
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict):
        raise _invalid("database", "invalid_database", "数据库配置必须是对象")
    unknown = sorted(set(raw) - _DATABASE_FIELDS)
    if unknown:
        raise _invalid("database", "invalid_database", "数据库配置包含未知字段")
    db_type = str(raw.get("type") or "").strip().lower()
    if db_type not in DATABASE_TYPES:
        raise _invalid("database", "invalid_database", "数据库类型只支持 postgresql / mysql / oracle / sqlserver")
    host = str(raw.get("host") or "").strip()
    if not host or len(host) > 255 or any(not ch.isprintable() for ch in host):
        raise _invalid("database", "invalid_database", "数据库主机必填，且不超过 255 个字符")
    raw_port = raw.get("port")
    if isinstance(raw_port, bool):
        raise _invalid("database", "invalid_database", "数据库端口必须是 1–65535 的整数")
    try:
        port = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise _invalid("database", "invalid_database", "数据库端口必须是 1–65535 的整数") from exc
    if not 1 <= port <= 65535:
        raise _invalid("database", "invalid_database", "数据库端口必须是 1–65535 的整数")
    database = str(raw.get("database") or "").strip()
    if not database or len(database) > 128 or any(not ch.isprintable() for ch in database):
        raise _invalid("database", "invalid_database", "数据库名必填，且不超过 128 个字符")
    schema = str(raw.get("schema") or "").strip()
    if len(schema) > 128 or any(not ch.isprintable() for ch in schema):
        raise _invalid("database", "invalid_database", "Schema 不超过 128 个字符")
    secret_id = str(raw.get("secretId") or "").strip()
    if not secret_id:
        raise _invalid("database", "invalid_database", "数据库账号密码必须引用一个数据库凭证")
    result: dict[str, Any] = {
        "type": db_type,
        "host": host,
        "port": port,
        "database": database,
        "schema": schema,
        "secretId": secret_id,
    }
    if secret_id.startswith(DATABASE_ID_PREFIX):
        return result  # 数据库凭证固定取用户名与密码，不再存取值键名
    username_key = str(raw.get("usernameKey") or "username").strip()
    password_key = str(raw.get("passwordKey") or "password").strip()
    for key in (username_key, password_key):
        if not key or len(key) > 128 or any(not ch.isprintable() for ch in key):
            raise _invalid("database", "invalid_database", "取值的键名不合法")
    if username_key.lower() == password_key.lower():
        raise _invalid("database", "invalid_database", "用户名与密码不能取同一个键")
    result["usernameKey"] = username_key
    result["passwordKey"] = password_key
    return result


def _clean_test_accounts(raw: Any) -> list[dict[str, str]]:
    """测试账号：有意明文的低敏感测试凭据（登录 / 权限类用例的测试数据），不是密钥——只做形状
    与长度校验，不做脱敏。账号必填，密码与角色可空；同环境内允许同名（不同角色场景），不设唯一约束。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise _invalid("testAccounts", "invalid_test_accounts", "测试账号必须是数组")
    if len(raw) > MAX_TEST_ACCOUNTS:
        raise _invalid("testAccounts", "invalid_test_accounts", f"每个环境最多 {MAX_TEST_ACCOUNTS} 个测试账号")
    out: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise _invalid("testAccounts", "invalid_test_accounts", "测试账号的每一项必须是对象")
        unknown = sorted(set(item) - {"account", "password", "role"})
        if unknown:
            raise _invalid("testAccounts", "invalid_test_accounts", "测试账号包含未知字段")
        account = item.get("account")
        password = item.get("password")
        role = item.get("role")
        if not isinstance(account, str) or not isinstance(password, str) or not isinstance(role, str):
            raise _invalid("testAccounts", "invalid_test_accounts", "测试账号的账号、密码与角色必须是字符串")
        account = account.strip()
        if not account:
            raise _invalid("testAccounts", "invalid_test_accounts", "测试账号的账号必填")
        if len(account) > MAX_ACCOUNT_CHARS or any(not ch.isprintable() for ch in account):
            raise _invalid("testAccounts", "invalid_test_accounts", "账号过长或包含不可打印字符")
        if len(password) > MAX_TEST_PASSWORD_CHARS or any(not ch.isprintable() for ch in password):
            raise _invalid("testAccounts", "invalid_test_accounts", "密码过长或包含不可打印字符")
        role = role.strip()
        if len(role) > MAX_ROLE_CHARS or any(not ch.isprintable() for ch in role):
            raise _invalid("testAccounts", "invalid_test_accounts", "角色过长或包含不可打印字符")
        out.append({"account": account, "password": password, "role": role})
    return out


def _environment_view(row: dict[str, Any], secret_names: dict[str, str]) -> dict[str, Any]:
    database = _load_json(row.get("database_json"), dict)
    view_database: dict[str, Any] | None = None
    if database:
        view_database = {
            "type": str(database.get("type") or ""),
            "host": str(database.get("host") or ""),
            "port": int(database.get("port") or 0),
            "database": str(database.get("database") or ""),
            "schema": str(database.get("schema") or ""),
            "secretId": str(database.get("secretId") or ""),
            "secretName": secret_names.get(str(database.get("secretId") or ""), ""),
            "hasSecret": str(database.get("secretId") or "") in secret_names,
        }
        if not str(database.get("secretId") or "").startswith(DATABASE_ID_PREFIX):
            view_database["usernameKey"] = str(database.get("usernameKey") or "username")
            view_database["passwordKey"] = str(database.get("passwordKey") or "password")
    return {
        "id": row["id"],
        "name": row["name"],
        "baseUrl": row.get("base_url") or "",
        "isDefault": bool(row.get("is_default")),
        "variables": _load_json(row.get("variables_json"), list),
        "headers": _load_json(row.get("headers_json"), list),
        "functions": _load_json(row.get("functions_json"), list),
        "database": view_database,
        "testAccounts": _load_json(row.get("test_accounts_json"), list),
        "insecureSkipVerify": bool(row.get("insecure_skip_verify")),
        "createdBy": row.get("created_by") or "",
        "createdByName": row.get("created_by_name") or "",
        "createdAt": row.get("created_at") or "",
        "updatedBy": row.get("updated_by") or "",
        "updatedByName": row.get("updated_by_name") or "",
        "updatedAt": row.get("updated_at") or "",
    }


def _global_view(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {
            "variables": [],
            "headers": [],
            "updatedBy": "",
            "updatedByName": "",
            "updatedAt": "",
        }
    return {
        "variables": _load_json(row.get("variables_json"), list),
        "headers": _load_json(row.get("headers_json"), list),
        "updatedBy": row.get("updated_by") or "",
        "updatedByName": row.get("updated_by_name") or "",
        "updatedAt": row.get("updated_at") or "",
    }


def _entry_names(raw: Any, *, field: str) -> list[str]:
    """条目清单只取名称：顺序保持存储顺序，缺字段 / 形状不对按空处理。"""
    items = raw if isinstance(raw, list) else _load_json(raw, list)
    names: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get(field) or "").strip()
        if name:
            names.append(name)
    return names


def _environment_ai_view(row: dict[str, Any], secret_names: dict[str, str]) -> dict[str, Any]:
    """AI 工具用的环境视图：请求头与函数只列名称，数据库只列密钥引用名与取值键名。

    请求头值可能携带敏感令牌、函数 code 是任意脚本、数据库账号密码只写不读——三者都不进本视图；
    变量键值本来就是非敏感配置，测试账号（账号 / 密码 / 角色）是有意明文的低敏感测试凭据
    （登录 / 权限类用例的测试数据，用户裁决不走凭据配置），两者都保持原文。
    """
    database = _load_json(row.get("database_json"), dict)
    view_database: dict[str, Any] | None = None
    if database:
        secret_id = str(database.get("secretId") or "")
        view_database = {
            "secretId": secret_id,
            "secretName": secret_names.get(secret_id, ""),
            "hasSecret": secret_id in secret_names,
        }
        if not secret_id.startswith(DATABASE_ID_PREFIX):
            view_database["usernameKey"] = str(database.get("usernameKey") or "username")
            view_database["passwordKey"] = str(database.get("passwordKey") or "password")
    return {
        "id": row["id"],
        "name": row["name"],
        "baseUrl": row.get("base_url") or "",
        "isDefault": bool(row.get("is_default")),
        "variables": _load_json(row.get("variables_json"), list),
        "headerNames": _entry_names(row.get("headers_json"), field="key"),
        "functionNames": _entry_names(row.get("functions_json"), field="name"),
        "database": view_database,
        "testAccounts": _load_json(row.get("test_accounts_json"), list),
    }


def _global_ai_view(row: dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {"variables": [], "headerNames": []}
    return {
        "variables": _load_json(row.get("variables_json"), list),
        "headerNames": _entry_names(row.get("headers_json"), field="key"),
    }


def _sort_environments(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (not bool(row.get("is_default")), row.get("created_at") or "", row["id"]),
    )


def _merge_runtime(
    environment: dict[str, Any],
    global_row: dict[str, Any] | None,
) -> dict[str, Any]:
    """全局变量 / 请求头打底，环境同名覆盖；请求头按名称大小写不敏感。"""
    global_vars = _load_json(global_row.get("variables_json") if global_row else "[]", list)
    env_vars = _load_json(environment.get("variables_json"), list)
    variables: dict[str, str] = {}
    for item in [*global_vars, *env_vars]:
        if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"]:
            variables[item["key"]] = str(item.get("value") or "")
    merged_headers: dict[str, dict[str, str]] = {}
    global_headers = _load_json(global_row.get("headers_json") if global_row else "[]", list)
    env_headers = _load_json(environment.get("headers_json"), list)
    for item in [*global_headers, *env_headers]:
        if isinstance(item, dict) and isinstance(item.get("key"), str) and item["key"].strip():
            key = item["key"].strip()
            merged_headers[key.lower()] = {"key": key, "value": str(item.get("value") or "")}
    return {
        "id": environment["id"],
        "name": environment["name"],
        "baseUrl": environment.get("base_url") or "",
        "isDefault": bool(environment.get("is_default")),
        "variables": [{"key": key, "value": value} for key, value in variables.items()],
        "headers": list(merged_headers.values()),
        "functions": _load_json(environment.get("functions_json"), list),
        "database": _load_json(environment.get("database_json"), dict),
        "testAccounts": _load_json(environment.get("test_accounts_json"), list),
        # 跳过 TLS 证书校验随运行时视图下发：接口测试的调试 / 批量执行 / URL 导入按它统一取用。
        "insecureSkipVerify": bool(environment.get("insecure_skip_verify")),
    }


class _EnvironmentsMixin:
    """项目环境（``/api/v1/projects/{project_id}/environments``）的公开方法。"""

    _store: ConfigStore
    _lifecycle: _Lifecycle
    _io: Callable[..., Any]
    _commit: Callable[..., Any]
    _stamp: Callable[[], str]
    _kv_keys_of: Callable[..., Any]

    async def _environment_secret_names(
        self, tenant_id: str, project_id: str
    ) -> dict[str, str]:
        rows = await self._io(self._store.list_secret_kvs, tenant_id, project_id)
        dbs = await self._io(self._store.list_secret_dbs, tenant_id, project_id)
        return {str(row["id"]): str(row["name"]) for row in (*rows, *dbs)}

    async def _validate_database_secret(
        self, tenant_id: str, project_id: str, database: dict[str, Any]
    ) -> None:
        if not database:
            return
        secret_id = str(database.get("secretId") or "")
        if secret_id.startswith(DATABASE_ID_PREFIX):
            row = await self._io(self._store.get_secret_db, tenant_id, project_id, secret_id)
            if row is None:
                raise _invalid("database", "invalid_database", "引用的数据库凭证不存在或不属于本项目")
            return
        if not secret_id.startswith(KV_ID_PREFIX):
            raise _invalid("database", "invalid_database", "数据库账号密码必须引用一个数据库凭证")
        row = await self._io(self._store.get_secret_kv, tenant_id, project_id, secret_id)
        if row is None:
            raise _invalid("database", "invalid_database", "引用的键值对密钥不存在或不属于本项目")
        kid = await self._kid()
        keys = (await self._io(self._kv_keys_of, tenant_id, project_id, kid, [row]))[row["id"]]
        if keys is None:
            raise _fail("secret_undecryptable", http_status=503)
        missing = [
            key
            for key in (database["usernameKey"], database["passwordKey"])
            if key not in keys
        ]
        if missing:
            raise _invalid("database", "invalid_database", "引用的密钥缺少用户名或密码键")

    async def _environment_payload(
        self,
        tenant_id: str,
        project_id: str,
        payload: dict[str, Any],
        *,
        existing: dict[str, Any] | None,
    ) -> tuple[str, str, list[dict], list[dict], list[dict], dict[str, Any], list[dict], bool]:
        if existing is None or "name" in payload:
            name = _text(payload.get("name"), _F_NAME, required=True)
        else:
            name = existing["name"]
        if existing is None or "baseUrl" in payload:
            base_url = _clean_base_url(payload.get("baseUrl"), required=True)
        else:
            base_url = existing.get("base_url") or ""
        variables = (
            _clean_entries(payload["variables"], kind="variables")
            if "variables" in payload
            else _load_json(existing.get("variables_json") if existing else "[]", list)
        )
        headers = (
            _clean_entries(payload["headers"], kind="headers")
            if "headers" in payload
            else _load_json(existing.get("headers_json") if existing else "[]", list)
        )
        functions = (
            _clean_functions(payload["functions"])
            if "functions" in payload
            else _load_json(existing.get("functions_json") if existing else "[]", list)
        )
        if "database" in payload:
            database = _clean_database(payload.get("database"))
        else:
            database = _load_json(existing.get("database_json") if existing else "{}", dict)
        test_accounts = (
            _clean_test_accounts(payload["testAccounts"])
            if "testAccounts" in payload
            else _load_json(existing.get("test_accounts_json") if existing else "[]", list)
        )
        # 跳过 TLS 证书校验：非敏感布尔（接口调试 / 批量执行 / URL 导入随环境统一管理），部分合并。
        if "insecureSkipVerify" in payload:
            raw_skip = payload.get("insecureSkipVerify")
            if not isinstance(raw_skip, bool):
                raise _invalid("insecureSkipVerify", "invalid_insecure_skip_verify", "跳过 TLS 证书校验必须是布尔值")
            skip_verify = raw_skip
        else:
            skip_verify = bool(existing.get("insecure_skip_verify")) if existing else False
        await self._validate_database_secret(tenant_id, project_id, database)
        return name, base_url, variables, headers, functions, database, test_accounts, skip_verify

    @_guarded
    @_settled
    async def list_environments(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        rows = await self._io(self._store.list_environments, tenant_id, project_id)
        global_row = await self._io(self._store.get_environment_global, tenant_id, project_id)
        secret_names = await self._environment_secret_names(tenant_id, project_id)
        items = [_environment_view(row, secret_names) for row in _sort_environments(rows)]
        return {"items": items, "total": len(items), "global": _global_view(global_row)}

    @_guarded
    @_settled
    async def list_environment_options(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        """插件页面只需要选择环境：只回 ID / 名称 / Base URL / 是否默认 / 是否跳过 TLS 证书校验，
        不带变量、请求头或数据库配置（跳过 TLS 是非敏感布尔，URL 导入跟随所选环境取用）。"""
        rows = await self._io(self._store.list_environments, tenant_id, project_id)
        items = [
            {
                "id": row["id"],
                "name": row["name"],
                "baseUrl": row.get("base_url") or "",
                "isDefault": bool(row.get("is_default")),
                "insecureSkipVerify": bool(row.get("insecure_skip_verify")),
            }
            for row in _sort_environments(rows)
        ]
        return {"items": items, "total": len(items)}

    @_guarded
    @_settled
    async def describe_environments_for_ai(self, tenant_id: str, project_id: str) -> dict[str, Any]:
        """AI 只读环境摘要（`wharttest__project_environments` 的唯一数据源）。

        与 REST 的 `list_environments` 不同：本方法在服务层就把请求头值、函数内容剥掉（只列名称），
        数据库只回密钥引用名与取值键名、绝不解密——AI 层拿不到这三类敏感原文；变量键值本来就是
        非敏感配置，测试账号是有意明文的低敏感测试凭据，两者都保持原文。
        """
        rows = await self._io(self._store.list_environments, tenant_id, project_id)
        global_row = await self._io(self._store.get_environment_global, tenant_id, project_id)
        secret_names = await self._environment_secret_names(tenant_id, project_id)
        items = [_environment_ai_view(row, secret_names) for row in _sort_environments(rows)]
        return {
            "items": items,
            "total": len(items),
            "global": _global_ai_view(global_row),
            "projectId": project_id,
        }

    @_guarded
    @_settled
    async def create_environment(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck,
    ) -> dict[str, Any]:
        payload = _object(body)
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                name, base_url, variables, headers, functions, database, test_accounts, skip_verify = (
                    await self._environment_payload(tenant_id, project_id, payload, existing=None)
                )
                rows = await self._io(self._store.list_environments, tenant_id, project_id)
                now = self._stamp()
                environment_id = f"{ENVIRONMENT_ID_PREFIX}{uuid4().hex[:12]}"
                row = await self._io(
                    self._store.insert_environment,
                    {
                        "id": environment_id,
                        "tenant_id": tenant_id,
                        "project_id": project_id,
                        "name": name,
                        "base_url": base_url,
                        "is_default": 0,
                        "variables_json": json.dumps(variables, ensure_ascii=False),
                        "headers_json": json.dumps(headers, ensure_ascii=False),
                        "functions_json": json.dumps(functions, ensure_ascii=False),
                        "database_json": json.dumps(database, ensure_ascii=False),
                        "test_accounts_json": json.dumps(test_accounts, ensure_ascii=False),
                        "insecure_skip_verify": 1 if skip_verify else 0,
                        "created_by": actor[0],
                        "created_by_name": actor[1],
                        "created_at": now,
                        "updated_by": actor[0],
                        "updated_by_name": actor[1],
                        "updated_at": now,
                    },
                )
                if not rows or payload.get("isDefault") is True:
                    default_row = await self._io(
                        self._store.set_default_environment,
                        tenant_id,
                        project_id,
                        environment_id,
                        updated_at=now,
                    )
                    if default_row is not None:
                        row = default_row
                return _environment_view(row, await self._environment_secret_names(tenant_id, project_id))

            return await self._commit(
                pending,
                recheck,
                _write,
                limit=("environments", MAX_ENVIRONMENTS, "environment_limit_reached"),
            )
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def update_environment(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        environment_id: str,
        body: Any,
        *,
        recheck: Recheck,
    ) -> dict[str, Any]:
        environment_id = _row_id(environment_id, "environment_not_found")
        payload = _object(body)
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                existing = await self._io(
                    self._store.get_environment, tenant_id, project_id, environment_id
                )
                if existing is None:
                    raise _fail("environment_not_found", http_status=404)
                name, base_url, variables, headers, functions, database, test_accounts, skip_verify = (
                    await self._environment_payload(tenant_id, project_id, payload, existing=existing)
                )
                now = self._stamp()
                updated = await self._io(
                    self._store.update_environment,
                    tenant_id,
                    project_id,
                    environment_id,
                    {
                        "name": name,
                        "base_url": base_url,
                        "variables_json": json.dumps(variables, ensure_ascii=False),
                        "headers_json": json.dumps(headers, ensure_ascii=False),
                        "functions_json": json.dumps(functions, ensure_ascii=False),
                        "database_json": json.dumps(database, ensure_ascii=False),
                        "test_accounts_json": json.dumps(test_accounts, ensure_ascii=False),
                        "insecure_skip_verify": 1 if skip_verify else 0,
                        "updated_by": actor[0],
                        "updated_by_name": actor[1],
                        "updated_at": now,
                    },
                )
                if updated is None:
                    raise _fail("environment_not_found", http_status=404)
                return _environment_view(updated, await self._environment_secret_names(tenant_id, project_id))

            return await self._commit(pending, recheck, _write)
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def delete_environment(
        self, tenant_id: str, project_id: str, environment_id: str, *, recheck: Recheck
    ) -> dict[str, Any]:
        environment_id = _row_id(environment_id, "environment_not_found")
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                deleted = await self._io(
                    self._store.delete_environment, tenant_id, project_id, environment_id
                )
                if deleted is None:
                    raise _fail("environment_not_found", http_status=404)
                remaining = await self._io(self._store.list_environments, tenant_id, project_id)
                if remaining and not any(row.get("is_default") for row in remaining):
                    newest = max(remaining, key=lambda row: (row.get("created_at") or "", row["id"]))
                    await self._io(
                        self._store.set_default_environment,
                        tenant_id,
                        project_id,
                        newest["id"],
                        updated_at=self._stamp(),
                    )
                return {"deleted": deleted["id"], "name": deleted["name"], "remainingTotal": len(remaining)}

            return await self._commit(pending, recheck, _write)
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def set_default_environment(
        self,
        tenant_id: str,
        project_id: str,
        environment_id: str,
        *,
        recheck: Recheck,
    ) -> dict[str, Any]:
        environment_id = _row_id(environment_id, "environment_not_found")
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                updated = await self._io(
                    self._store.set_default_environment,
                    tenant_id,
                    project_id,
                    environment_id,
                    updated_at=self._stamp(),
                )
                if updated is None:
                    raise _fail("environment_not_found", http_status=404)
                return _environment_view(updated, await self._environment_secret_names(tenant_id, project_id))

            return await self._commit(pending, recheck, _write)
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def update_environment_global(
        self, tenant_id: str, project_id: str, actor: Actor, body: Any, *, recheck: Recheck
    ) -> dict[str, Any]:
        payload = _object(body)
        pending: _Pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            async def _write() -> dict[str, Any]:
                existing = await self._io(self._store.get_environment_global, tenant_id, project_id)
                variables = (
                    _clean_entries(payload["variables"], kind="variables")
                    if "variables" in payload
                    else _load_json(existing.get("variables_json") if existing else "[]", list)
                )
                headers = (
                    _clean_entries(payload["headers"], kind="headers")
                    if "headers" in payload
                    else _load_json(existing.get("headers_json") if existing else "[]", list)
                )
                now = self._stamp()
                row = {
                    "id": existing["id"] if existing else f"{GLOBAL_ID_PREFIX}{uuid4().hex[:12]}",
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "variables_json": json.dumps(variables, ensure_ascii=False),
                    "headers_json": json.dumps(headers, ensure_ascii=False),
                    "created_by": existing["created_by"] if existing else actor[0],
                    "created_by_name": existing["created_by_name"] if existing else actor[1],
                    "created_at": existing["created_at"] if existing else now,
                    "updated_by": actor[0],
                    "updated_by_name": actor[1],
                    "updated_at": now,
                }
                saved = await self._io(self._store.put_environment_global, row)
                return _global_view(saved)

            return await self._commit(pending, recheck, _write)
        finally:
            self._lifecycle.end(pending)

    async def _resolve_database_credentials(
        self, tenant_id: str, project_id: str, database: dict[str, Any]
    ) -> tuple[str, str]:
        """数据库配置的账号密码解出：数据库凭证取固定字段；旧键值对按取值键名。

        引用的密钥不存在 / 解不开 / 缺键时抛静态错误 ``environment_secret_unavailable``（409），
        绝不回退成无凭据连接——运行时视图与「测试连接」共用这一条路径。
        """
        secret_id = str(database.get("secretId") or "")
        if secret_id.startswith(DATABASE_ID_PREFIX):
            db_row = await self._io(self._store.get_secret_db, tenant_id, project_id, secret_id)
            if db_row is None:
                raise _fail("environment_secret_unavailable", http_status=409)
            password = await self._io(
                self._decrypt_secret_db_password,
                tenant_id,
                project_id,
                secret_id,
                db_row["password_enc"],
            )
            return str(db_row["username"]), password
        kv_row = await self._io(self._store.get_secret_kv, tenant_id, project_id, secret_id)
        if kv_row is None:
            raise _fail("environment_secret_unavailable", http_status=409)
        items = await self._io(
            self._decrypt_items, tenant_id, project_id, secret_id, kv_row["items_cipher"]
        )
        values = {key: value for key, value in items}
        username_key = str(database.get("usernameKey") or "username")
        password_key = str(database.get("passwordKey") or "password")
        if username_key not in values or password_key not in values:
            raise _fail("environment_secret_unavailable", http_status=409)
        return values[username_key], values[password_key]

    @_guarded
    @_settled
    async def resolve_environment_runtime(
        self, tenant_id: str, project_id: str, environment_id: str
    ) -> dict[str, Any]:
        """宿主注入 T1 插件前调用的运行时视图：全局合并 + 数据库账号密码从密钥解出。

        仅供服务端执行层使用，严禁直接返回给客户端。数据库引用的密钥不存在 / 解不开 / 缺键时
        抛静态错误，绝不回退成无凭据连接。
        """
        environment_id = _row_id(environment_id, "environment_not_found")
        row = await self._io(self._store.get_environment, tenant_id, project_id, environment_id)
        if row is None:
            raise _fail("environment_not_found", http_status=404)
        global_row = await self._io(self._store.get_environment_global, tenant_id, project_id)
        runtime = _merge_runtime(row, global_row)
        database = runtime.get("database") or {}
        if database:
            username, password = await self._resolve_database_credentials(
                tenant_id, project_id, database
            )
            runtime["database"] = {**database, "username": username, "password": password}
        return runtime

    @_guarded
    @_settled
    async def test_environment_database(
        self, tenant_id: str, project_id: str, body: Any
    ) -> dict[str, Any]:
        """「测试连接」：按请求体的数据库配置真实连接一次，200 回探测结论（失败不是业务错误）。

        形状校验与保存同一条 ``_clean_database``；账号密码经 ``_resolve_database_credentials``
        从密钥解出（引用坏了回 409，绝不带着空凭据去连）；真实连接是阻塞 IO，经
        ``asyncio.to_thread`` 在线程里跑。探测结论里的 ``detail`` 是驱动原文（服务端消息可能回显
        用户名，绝不含密码）。
        """
        payload = _object(body)
        database = _clean_database(payload.get("database"))
        if not database:
            raise _invalid("database", "invalid_database", "数据库配置不能为空")
        username, password = await self._resolve_database_credentials(tenant_id, project_id, database)
        return await asyncio.to_thread(probe_database, database, username=username, password=password)
