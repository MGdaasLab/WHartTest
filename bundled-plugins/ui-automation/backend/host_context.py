"""Project environment and execution node resolution for the UI Automation worker.

The plugin no longer owns an environment configuration. Its legacy ``environments`` table used to
mix two different things; they now come from the base platform through two separate channels:

* **Where the system under test is** — base URL + variables. They live in the *project
  environments* (`项目配置 › 环境`). The T2 page only reads the option list through the
  ``host.project.environments`` bridge; the worker receives the environment the host resolved
  in ``_host.environment`` (manifest capability ``environment:read``, docs/PROJECT-CONFIG.md §15).
  The legacy table is never written again. It is read once, names and addresses only, to drive
  the one-time migration notice and to map the old default environment onto a project environment.
* **Where a run executes** — the *execution node*. The host checks the node against the current
  user (public ∪ own-private visibility, ``node.exec``) and injects ``_host.executionNode`` /
  ``_host.executionNodes`` (manifest capability ``node:read``).

Only the keys this plugin really needs are kept from ``_host``: the request headers, functions
and database credentials of a project environment, and everything beyond a node's public profile,
never reach the worker's state, storage or responses. A selected id the host did not resolve is
never silently downgraded to "no environment / no node": it fails closed with a code the page
can explain.
"""

from __future__ import annotations

from typing import Any

from store import StoreError

ENVIRONMENT_MISSING = "environment_missing"
NODE_MISSING = "node_missing"
NODE_OFFLINE = "node_offline"

BROWSER = "chromium"
DEFAULT_VIEWPORT_WIDTH = 1440
DEFAULT_VIEWPORT_HEIGHT = 900
DEFAULT_TIMEOUT_MS = 15000
DEFAULT_SLOW_MO_MS = 0
NODE_PROFILE_KEYS = ("nodeId", "name", "status", "osName", "arch", "scope")
_RELATIVE_SCHEME_PREFIXES = ("javascript:", "data:", "file:", "chrome:", "about:")
# 环境测试账号（docs/PROJECT-CONFIG.md §15：有意明文的低敏感测试凭据）。worker 只取
# {account, password, role} 三个键；AI 探页登录尝试取第一条账号密码齐全的账号。
TEST_ACCOUNT_KEYS = ("account", "password", "role")
MAX_TEST_ACCOUNTS = 20
MAX_TEST_ACCOUNT_FIELD_CHARS = 256
# 环境摘要（只读 aiTool environment/summary 专用）：host.ai.complete 回合内的 aiTool 调用
# 不经 T1 HTTP dispatch、没有按所选 id 解析注入的 _host.environment，宿主改为把 AI 只读
# 环境摘要（describe_environments_for_ai，同 wharttest__project_environments 的数据源）整表
# 注入 _host.environmentSummaries。worker 端再按本插件的键位收窄一次（信任边界在两侧都有）。
MAX_ENVIRONMENT_SUMMARIES = 20

_MESSAGES = {
    ENVIRONMENT_MISSING: (
        "未选择项目环境，或所选环境已不存在：请到「项目配置 › 环境」里配置后重新选择。",
        "No project environment is selected, or the selected one no longer exists. "
        "Configure it under Project Config › Environments and select it again.",
    ),
    "environment_required": (
        "用例里的相对路径需要项目环境的基础地址：请先选择环境，或到「项目配置 › 环境」里配置。",
        "Relative paths in the cases need the base URL of a project environment: select one, "
        "or configure it under Project Config › Environments.",
    ),
    NODE_MISSING: (
        "未选择执行节点，或所选节点不可用：请到「执行节点」页确认节点在线后重新执行。",
        "No execution node is selected, or the selected one is unavailable. "
        "Make sure a node is online on the Execution Nodes page, then run again.",
    ),
    NODE_OFFLINE: (
        "所选执行节点离线：请启动该节点的 wharttest-node，或选择其它在线节点。",
        "The selected execution node is offline. Start wharttest-node on that host, "
        "or pick an online node.",
    ),
    "environment_ambiguous": (
        "项目配置了多个环境且未设置默认环境：请指定要使用的环境（environmentId）后重新查询。",
        "This project has several environments and no default: specify the environment to "
        "use (environmentId) and query again.",
    ),
}


def message(code: str, language: str = "zh") -> str:
    """Static bilingual text for one of the codes above (never carries request data)."""
    zh, en = _MESSAGES[code]
    return en if language == "en" else zh


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _run_option(payload: dict[str, Any], key: str, default: bool) -> bool:
    value = payload.get(key)
    if isinstance(value, bool):
        return value
    return default


# ---------- project environment (address + variables of the system under test) ----------


def _narrow_test_accounts(raw: Any) -> list[dict[str, str]]:
    """Keep only {account, password, role} of the environment's test accounts, capped.

    测试账号是有意明文的低敏感测试数据（不走密钥配置），但形状仍按不可信数据收口：
    只留三个已知键、逐字段限长、条数封顶，条目非字典或字段非字符串的整条丢弃。
    """
    if not isinstance(raw, list):
        return []
    accounts: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        account = _text(item.get("account"))
        if not account:
            continue
        entry = {
            key: _text(item.get(key))[:MAX_TEST_ACCOUNT_FIELD_CHARS]
            for key in TEST_ACCOUNT_KEYS
        }
        accounts.append(entry)
        if len(accounts) >= MAX_TEST_ACCOUNTS:
            break
    return accounts


def narrow_environment(raw: Any) -> dict[str, Any] | None:
    """Keep only the identity, base URL, variables and test accounts of a host environment.

    Headers, functions and the database block (which carries decrypted credentials) are dropped
    here, at the trust boundary: the browser engine needs none of them. Test accounts are kept
    narrowed (t-1095): the AI probe-page login attempt and the generate prompt need them, and
    they are deliberately plaintext low-sensitivity test data by design (not secrets).
    """
    if not isinstance(raw, dict):
        return None
    variables: list[dict[str, str]] = []
    for item in raw.get("variables") or []:
        if not isinstance(item, dict):
            continue
        key = _text(item.get("key"))
        if not key:
            continue
        variables.append({"key": key, "value": "" if item.get("value") is None else str(item["value"])})
    return {
        "id": _text(raw.get("id")),
        "name": _text(raw.get("name")),
        "baseUrl": _text(raw.get("baseUrl")),
        "isDefault": bool(raw.get("isDefault")),
        "variables": variables,
        "testAccounts": _narrow_test_accounts(raw.get("testAccounts")),
    }


def narrow_environment_summaries(raw: Any) -> list[dict[str, Any]]:
    """Keep only {id, name, baseUrl, isDefault, testAccounts} of host-injected AI summaries.

    environmentSummaries 只出现在 host.ai.complete 回合内的 aiTool 调用（该路径没有按
    所选 id 解析注入的 _host.environment）。宿主注入的已是 describe_environments_for_ai 的
    脱敏摘要（无请求头值 / 函数内容 / 数据库密钥值），这里仍按不可信数据收口一次：只留
    本工具用到的键、逐字段限长、条数封顶，形状不对的条目整条丢弃。
    """
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or not _text(item.get("id")):
            continue
        out.append(
            {
                "id": _text(item.get("id"))[:MAX_TEST_ACCOUNT_FIELD_CHARS],
                "name": _text(item.get("name"))[:MAX_TEST_ACCOUNT_FIELD_CHARS],
                "baseUrl": _text(item.get("baseUrl"))[:MAX_TEST_ACCOUNT_FIELD_CHARS],
                "isDefault": bool(item.get("isDefault")),
                "testAccounts": _narrow_test_accounts(item.get("testAccounts")),
            }
        )
        if len(out) >= MAX_ENVIRONMENT_SUMMARIES:
            break
    return out


def probe_account(environment: dict[str, Any] | None) -> dict[str, str] | None:
    """First test account that carries both a login name and a password (for the AI probe).

    没有环境、没有账号或账号缺密码都返回 None —— 探页在未登录状态下抓取并出可读警告，
    绝不因为缺账号而失败。
    """
    for account in (environment or {}).get("testAccounts") or []:
        if isinstance(account, dict) and _text(account.get("account")) and _text(account.get("password")):
            return {"account": _text(account.get("account")), "password": _text(account.get("password"))}
    return None


def selected_environment(environment: dict[str, Any] | None, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The environment the caller selected, or ``None`` when none was selected.

    ``environment`` is what the host injected for this very call. An id the host did not resolve
    (deleted in the project, or a legacy plugin id) raises ``environment_missing`` instead of
    falling back to the legacy table or to a run without a base URL.
    """
    selected = _text(payload.get("environmentId"))
    if not selected:
        return None
    if environment is None or environment["id"] != selected:
        raise StoreError(ENVIRONMENT_MISSING, message(ENVIRONMENT_MISSING, _language(payload)))
    return environment


def runtime_environment(
    environment: dict[str, Any] | None, payload: dict[str, Any]
) -> dict[str, Any] | None:
    """Shape the engine and the exporters consume: project environment + per-run options.

    Browser type and headless are run options, not environment settings; viewport, timeouts and
    slow motion take fixed defaults since they used to live in the removed environment form.
    """
    if environment is None:
        return None
    return {
        **environment,
        "browser": BROWSER,
        "headless": _run_option(payload, "headless", True),
        "ignoreHttpsErrors": _run_option(payload, "ignoreHttpsErrors", False),
        "viewportWidth": DEFAULT_VIEWPORT_WIDTH,
        "viewportHeight": DEFAULT_VIEWPORT_HEIGHT,
        "timeoutMs": DEFAULT_TIMEOUT_MS,
        "slowMoMs": DEFAULT_SLOW_MO_MS,
    }


def headless_option(payload: dict[str, Any]) -> bool:
    """Whether this run launches a headless browser (a run option; defaults to headless)."""
    return _run_option(payload, "headless", True)


def is_relative_target(raw: Any) -> bool:
    """Whether a ``goto`` value needs a base URL (same rule as ``outbound.combine_url``)."""
    value = _text(raw)
    if not value or "://" in value or value.lower().startswith(_RELATIVE_SCHEME_PREFIXES):
        return False
    return True


def needs_environment(cases: list[dict[str, Any]]) -> bool:
    """True when a case navigates to a literal relative path and therefore needs a base URL.

    A value that starts with a ``{{variable}}`` token is not provably relative (the variable may
    be extracted earlier in the run), so it is left to the per-step URL check as before.
    """
    for case in cases:
        for step in case.get("steps") or []:
            if not isinstance(step, dict) or step.get("disabled") or step.get("action") != "goto":
                continue
            value = _text(step.get("value"))
            if is_relative_target(value) and not value.startswith("{{"):
                return True
    return False


def require_environment_for(
    environment: dict[str, Any] | None, cases: list[dict[str, Any]], language: str = "zh"
) -> None:
    """Fail before a browser is launched when relative navigation has no base URL."""
    if environment is None and needs_environment(cases):
        raise StoreError(ENVIRONMENT_MISSING, message("environment_required", language))


# ---------- execution node (where the run executes) ----------


def narrow_node(raw: Any) -> dict[str, Any] | None:
    """Keep only the public profile of a node: no credential, token or policy fields exist here."""
    if not isinstance(raw, dict):
        return None
    node = {key: _text(raw.get(key)) for key in NODE_PROFILE_KEYS}
    if not node["nodeId"]:
        return None
    return node


def execution_node(node: dict[str, Any] | None, payload: dict[str, Any]) -> dict[str, Any] | None:
    """The node the caller selected for this run, or ``None`` when none was selected.

    ``node`` is the host-injected ``_host.executionNode``, already checked against the current
    user. A ``nodeId`` the host did not resolve and hand over raises ``node_missing``: a client-
    supplied node object is never trusted.
    """
    selected = _text(payload.get("nodeId"))
    if not selected:
        return None
    if node is None or node["nodeId"] != selected:
        raise StoreError(NODE_MISSING, message(NODE_MISSING, _language(payload)))
    return node


def require_online_node(node: dict[str, Any] | None, payload: dict[str, Any]) -> dict[str, Any]:
    """A run needs an explicitly selected, online node — never a guessed or offline one."""
    if node is None:
        raise StoreError(NODE_MISSING, message(NODE_MISSING, _language(payload)))
    if node.get("status") != "online":
        raise StoreError(NODE_OFFLINE, message(NODE_OFFLINE, _language(payload)))
    return node


def execution_nodes(raw: Any) -> list[dict[str, Any]]:
    """The host-injected list of nodes visible to the current user, narrowed to their profile."""
    if not isinstance(raw, list):
        return []
    nodes = [narrow_node(item) for item in raw]
    return [node for node in nodes if node is not None]


def _language(payload: dict[str, Any]) -> str:
    language = _text(payload.get("language")).lower()
    return language if language in ("zh", "en") else "zh"
