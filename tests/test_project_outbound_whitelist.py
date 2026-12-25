"""WHTEST-826：项目出网目标白名单的存取、校验与宿主注入判定。

接口测试插件的出网目标默认全部拒绝（fail-closed），只有项目策略里的白名单条目
（IP / CIDR / 主机名）放行。这里锁住服务端这一侧：

- 写路由的条目校验（`outbound_target_invalid`）；
- 策略的归一化与读写回路（camelCase `allowedTargets`，旧快照缺键回落空表）；
- 宿主 `_host` 注入判定：只有声明了 `outbound:http` 能力位的项目级插件才拿得到白名单。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from wharttest_contracts import ProjectOutboundPolicy, ProjectPolicy
from wharttest_server.app import create_app
from wharttest_server.asgi_client import AsgiTestClient
from wharttest_server.project_routes import _is_valid_outbound_target
from wharttest_server.runtime import PlatformRuntime
from wharttest_server.runtime.install_dispatch import _plugin_wants_outbound_targets

# ---------- entry validation ----------


def test_outbound_target_accepts_ip_cidr_and_hostname() -> None:
    valid = [
        "10.0.0.5",
        "0.0.0.0",  # entry itself is not the block check; the guard still refuses blocked nets
        "::1",
        "::ffff:10.0.0.5",
        "fd12::1",
        "10.0.0.0/8",
        "10.0.0.1/24",  # host bits set: means its network (10.0.0.0/24)
        "fe80::/10",
        "api.example.com",
        "API.Example.COM.",
        "myhost",
        "my_host.intra",
        "localhost",
        # 253 chars spread over four labels (each label caps at 63).
        ".".join(["a" * 63, "b" * 63, "c" * 63, "d" * 61]),
    ]
    for target in valid:
        assert _is_valid_outbound_target(target), target

    invalid = [
        "",
        "   ",
        "10.0.0.0/8 open",
        "10.0.0.0/not-a-prefix",
        "10.0.0.0/-1",
        "10.0.0.0/33",
        # 10.0.0.256 is NOT in this list: it is not a valid IP, but it parses as a
        # hostname-shaped entry that can never resolve to anything — accepting it keeps the
        # rule identical on client and server and never widens access (fail-closed).
        "*.example.com",
        "exa mple.com",
        "-bad.example.com",
        "bad-.example.com",
        "a" * 64,  # single label over the 63-char cap
        "a" * 254,
        "not_host!.corp",
    ]
    for target in invalid:
        assert not _is_valid_outbound_target(target), target


# ---------- host injection decision ----------


def _fake_manifest(*, capabilities: list[str] | None = None, scope: Any = "project") -> Any:
    client = SimpleNamespace(scope=scope) if scope is not None else None
    return SimpleNamespace(capabilities=capabilities or [], client=client)


def test_only_declared_project_scoped_plugins_receive_the_whitelist() -> None:
    assert _plugin_wants_outbound_targets(
        _fake_manifest(capabilities=["outbound:http"], scope="project")
    )
    # capability plus an explicit platform scope: no policy data for platform plugins
    assert not _plugin_wants_outbound_targets(
        _fake_manifest(capabilities=["outbound:http"], scope="platform")
    )
    # client spec absent entirely
    assert not _plugin_wants_outbound_targets(
        _fake_manifest(capabilities=["outbound:http"], scope=None)
    )
    # no capability declared
    assert not _plugin_wants_outbound_targets(
        _fake_manifest(capabilities=[], scope="project")
    )
    assert not _plugin_wants_outbound_targets(
        _fake_manifest(capabilities=["other:thing"], scope="project")
    )
    # no manifest at all (never happens in dispatch, but must not raise)
    assert not _plugin_wants_outbound_targets(None)


# ---------- policy storage & route validation ----------


def test_policy_roundtrip_normalizes_and_rejects_bad_entries() -> None:
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        created = client.post("/api/v1/projects", json={"name": "Outbound P", "key": "outbound-p"})
        assert created.status_code == 200, created.text

        # Malformed entries are rejected by the write route before they ever reach the store.
        bad = client.put(
            "/api/v1/projects/outbound-p/policy",
            json={"outbound": {"allowedTargets": ["10.0.0.0/8", "not a target!"]}},
        )
        assert bad.status_code == 400, bad.text
        assert bad.json()["code"] == "outbound_target_invalid"

        saved = client.put(
            "/api/v1/projects/outbound-p/policy",
            json={
                "outbound": {
                    "allowedTargets": [" 10.0.0.5 ", "10.0.0.5", "", "api.example.com", "10.0.0.0/8"]
                }
            },
        )
        assert saved.status_code == 200, saved.text
        stored = saved.json()["policy"]["outbound"]["allowedTargets"]
        # Whitespace stripped, empties dropped, duplicates collapsed, order preserved.
        assert stored == ["10.0.0.5", "api.example.com", "10.0.0.0/8"]

        fetched = client.get("/api/v1/projects/outbound-p").json()["policy"]["outbound"]
        assert fetched["allowedTargets"] == stored

        # The other governance domains travel through the same write untouched.
        got = client.get("/api/v1/projects/outbound-p").json()["policy"]
        assert got["nodes"]["allowedNodeIds"] == []
        assert got["plugins"]["pluginRules"] == {}


def test_invalid_entry_echo_is_flattened_and_truncated() -> None:
    """WHTEST-914：回显进错误 message 的条目文本压缩空白并截断，保持单行，不污染审计日志。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        created = client.post(
            "/api/v1/projects", json={"name": "Outbound Echo", "key": "outbound-echo"}
        )
        assert created.status_code == 200, created.text

        long_entry = "x" * 200
        bad = client.put(
            "/api/v1/projects/outbound-echo/policy",
            json={"outbound": {"allowedTargets": ["bad one\nsecond line\ttabbed", long_entry]}},
        )
        assert bad.status_code == 400, bad.text
        assert bad.json()["code"] == "outbound_target_invalid"
        message = bad.json()["message"]
        # 换行 / 回车 / 制表都压成单空格；超长条目截到 60 字符，原文不再完整出现。
        assert not any(ch in message for ch in ("\n", "\r", "\t")), repr(message)
        assert "bad one second line tabbed" in message
        assert long_entry not in message
        assert "x" * 60 in message


def test_project_policy_defaults_to_an_empty_whitelist() -> None:
    # Old snapshots (and new projects) carry no outbound key: the model default is the
    # fail-closed empty list, not an open net.
    policy = ProjectPolicy()
    assert policy.outbound == ProjectOutboundPolicy(allowed_targets=[])
    assert policy.model_dump(by_alias=True)["outbound"]["allowedTargets"] == []
    # snake_case and camelCase spellings both populate the same field.
    assert ProjectPolicy.model_validate({"outbound": {"allowed_targets": ["10.0.0.5"]}}).outbound.allowed_targets == ["10.0.0.5"]
    assert ProjectPolicy.model_validate({"outbound": {"allowedTargets": ["10.0.0.5"]}}).outbound.allowed_targets == ["10.0.0.5"]


# ---------- config-time outbound hints on environments (WHTEST-826 提前提示) ----------


def test_environment_base_url_warns_until_whitelisted() -> None:
    """白名单外的 Base URL 在保存与列表时即带 outboundWarnings，不必等第一次调用被拒。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        client.post("/api/v1/projects", json={"name": "Env Hint", "key": "env-hint"})

        created = client.post(
            "/api/v1/projects/env-hint/environments",
            json={"name": "test env", "baseUrl": "http://api.example.com"},
        )
        assert created.status_code == 201, created.text
        warning = created.json()["outboundWarnings"]
        assert warning == [{"code": "target_not_allowed", "host": "api.example.com"}]

        listed = client.get("/api/v1/projects/env-hint/environments")
        assert listed.status_code == 200
        assert listed.json()["items"][0]["outboundWarnings"] == warning
        # /options 是给插件选环境的最小视图：不附带提示。
        for option in client.get("/api/v1/projects/env-hint/environments/options").json()["items"]:
            assert "outboundWarnings" not in option

        # 白名单加上主机名后，同一环境更新与列表都不再提示（判定与守卫同源）。
        saved = client.put(
            "/api/v1/projects/env-hint/policy",
            json={"outbound": {"allowedTargets": ["api.example.com"]}},
        )
        assert saved.status_code == 200, saved.text
        updated = client.put(
            "/api/v1/projects/env-hint/environments/" + created.json()["id"],
            json={"baseUrl": "https://API.Example.COM:8443"},
        )
        assert updated.status_code == 200, updated.text
        assert "outboundWarnings" not in updated.json()
        listed = client.get("/api/v1/projects/env-hint/environments")
        assert all("outboundWarnings" not in item for item in listed.json()["items"])


def test_environment_base_url_hint_codes_follow_the_guard() -> None:
    """IP / 网段条目回 not_listed（能否放行取决于解析地址）；受限网段回 blocked，白名单放不开。"""
    rt = PlatformRuntime()
    app = create_app(rt)
    with AsgiTestClient(app) as client:
        client.post("/api/v1/projects", json={"name": "Env Codes", "key": "env-codes"})

        ip_only = client.put(
            "/api/v1/projects/env-codes/policy",
            json={"outbound": {"allowedTargets": ["10.0.0.0/8"]}},
        )
        assert ip_only.status_code == 200, ip_only.text
        created = client.post(
            "/api/v1/projects/env-codes/environments",
            json={"name": "by ip", "baseUrl": "http://internal.corp"},
        )
        assert created.status_code == 201, created.text
        assert created.json()["outboundWarnings"] == [
            {"code": "target_not_listed", "host": "internal.corp"}
        ]

        # 受限网段：即使条目本身写进了白名单，守卫也先拒——配置时就明说。
        blocked = client.put(
            "/api/v1/projects/env-codes/policy",
            json={"outbound": {"allowedTargets": ["169.254.0.0/16"]}},
        )
        assert blocked.status_code == 200, blocked.text
        blocked_env = client.post(
            "/api/v1/projects/env-codes/environments",
            json={"name": "metadata", "baseUrl": "http://169.254.169.254/latest/meta-data/"},
        )
        assert blocked_env.status_code == 201, blocked_env.text
        assert blocked_env.json()["outboundWarnings"] == [
            {"code": "target_blocked", "host": "169.254.169.254"}
        ]
