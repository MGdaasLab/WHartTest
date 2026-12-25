"""Git 出站策略（design-v2 §6.3）：环境开关、``OutboundPolicy``、白名单清洗与黑名单规则。

纯定义，不出站、不抛 ``GitRemoteError``：按策略做出站前复核（``_check_host`` 等）、错误码与静态文案、
模块级默认策略都在 ``git_refs``。策略从环境变量读一次（``OutboundPolicy.from_env``）。

本模块是 ``git_refs`` 按职责分出的内部实现：``OutboundPolicy`` 与 ``ENV_*`` 由 ``git_refs`` 原样再导出，
``_is_blocked`` / ``_literal_ip`` 由 ``git_refs`` 的出站前复核使用，不要在别处 import。
"""

from __future__ import annotations

import ipaddress
import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass

from .git_url import UrlValidationError, _parse_hostport

# 日志沿用 git_refs 的 logger 名：部署按它路由与过滤 Git 出站日志，拆分前后不变。
logger = logging.getLogger("wharttest.git_refs")

# ---- 环境变量（§6.3）----
ENV_ALLOW_LOOPBACK = "WHARTTEST_GIT_ALLOW_LOOPBACK"
ENV_ALLOWED_HOSTS = "WHARTTEST_GIT_ALLOWED_HOSTS"
ENV_CA_FILE = "WHARTTEST_GIT_CA_FILE"
ENV_ALLOW_PLAINTEXT_CREDENTIALS = "WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
# 明文凭据开关只认 1 / true：其它开关的 yes / on 在这里不算数，避免被顺手带开。
_PLAINTEXT_TRUE = frozenset({"1", "true"})


# ====================================================================
# 白名单与黑名单规则（§6.3）
# ====================================================================

# 黑名单里 ipaddress 属性覆盖不到的网段：未指定地址 0.0.0.0/8（属性只认单个地址）、
# 阿里云 ECS 元数据、AWS IMDS IPv6 端点，以及可内嵌私有 IPv4 的 IPv6 6to4 / NAT64 过渡网段。
_EXTRA_BLOCKED_V4 = (ipaddress.ip_network("0.0.0.0/8"), ipaddress.ip_network("100.100.100.200/32"))
_EXTRA_BLOCKED_V6 = (
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("2002::/16"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


@dataclass(frozen=True)
class OutboundPolicy:
    """一次解析期间不变的出站策略；``resolve(policy=None)`` 用模块级默认值（首次使用时读环境变量）。"""

    allowed_hosts: frozenset[str] = frozenset()  # host[:port]，小写；空 = 未设置白名单，或全部非法（见下一项）
    # 白名单设置了但清洗后没有任何合法条目：任何主机都不放行（优先于 allowed_hosts），不因为清单是空的就
    # 退化成不限制主机。
    allowlist_invalid: bool = False
    allow_loopback: bool = False
    ca_file: str | None = None  # PEM bundle；仅 https 使用；没有关闭证书校验的开关
    # 明文 http 上发送 Basic 凭据：默认关（fail-closed），只给隔离内网里只能走 http 的托管平台用。
    allow_plaintext_credentials: bool = False

    @classmethod
    def from_env(cls) -> OutboundPolicy:
        """未设置、空串、全是空白 = 不限制主机（compose 透传时未设置即空串）；其余清洗后没有合法条目 = 全部拒绝。"""
        raw = os.environ.get(ENV_ALLOWED_HOSTS, "")
        allowed: frozenset[str] = frozenset()
        invalid = False
        if raw.strip():
            allowed = frozenset(_parse_allowed_hosts(raw))
            invalid = not allowed
            if invalid:
                # 不回显原始取值：非法条目可能带 userinfo。
                logger.error(
                    "git refs: %s is set but has no valid entry; every outbound request will be blocked",
                    ENV_ALLOWED_HOSTS,
                )
        loopback = os.environ.get(ENV_ALLOW_LOOPBACK, "").strip().lower() in _TRUTHY
        plaintext = os.environ.get(ENV_ALLOW_PLAINTEXT_CREDENTIALS, "").strip().lower() in _PLAINTEXT_TRUE
        ca_file = os.environ.get(ENV_CA_FILE, "").strip() or None
        return cls(
            allowed_hosts=allowed,
            allowlist_invalid=invalid,
            allow_loopback=loopback,
            ca_file=ca_file,
            allow_plaintext_credentials=plaintext,
        )


def _parse_allowed_hosts(raw: str) -> Iterator[str]:
    """逗号分隔的 ``host[:port]``：小写、去尾点、不剥端口；strip 后为空的条目跳过，非法条目记日志并忽略。"""
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            host, port = _parse_hostport(entry.lower())
            if port is not None:
                yield f"{host}:{port}"
            else:
                yield host
        except UrlValidationError:
            logger.warning("git refs: ignored invalid %s entry", ENV_ALLOWED_HOSTS)


def _is_blocked(address: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_loopback: bool) -> bool:
    """回环、未指定、链路本地、多播、保留、云元数据 → True；私网段与 CGNAT 放行。"""
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:  # IPv4-mapped IPv6 先还原成 IPv4 再判
        address = mapped
    if address.is_loopback:  # ::1 同时落在 IANA 保留段里，所以回环先判，开关才管得到它
        return not allow_loopback
    if address.is_unspecified or address.is_link_local or address.is_multicast or address.is_reserved:
        return True
    extra = _EXTRA_BLOCKED_V4 if address.version == 4 else _EXTRA_BLOCKED_V6
    return any(address in network for network in extra)


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """主机是 IP 字面量时直接返回；形如 127.1 / 0x7f.1 的非常规数字写法不算字面量，交给系统解析后逐个检查。"""
    text = host.strip("[]")
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None
