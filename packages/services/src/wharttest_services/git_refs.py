"""Git Smart HTTP 引用通告（只读）：出站策略、pkt-line 解析与错误分类。

唯一职责：给定仓库地址与可选 Basic 凭据，返回一次引用通告（``resolve``）。不持久化、不碰服务状态；
熔断、批次去重、CAS 都在服务层。只依赖 httpx 与标准库，不用 git 二进制、不起子进程。

URL / origin 的校验与规范化在同包的 ``git_url``，出站策略的定义（环境开关、``OutboundPolicy``、白名单清洗与黑名单规则）
在同包的 ``git_policy``；它们的公开名（``normalize_repo_url``、``normalize_origin``、``UrlValidationError``、
``OutboundPolicy``、``ENV_*`` 等）由本模块原样再导出，调用方一律从 ``git_refs`` 导入。同包的 ``git_pack``
（协议级取两个提交之间的提交清单与文件变更）建在本模块的传输原语之上，公开入口 ``fetch_changes`` 与结果类型
``RangeChanges`` 同样从这里导出（``docs/GIT-OUTBOUND.md`` §11）；取某引用最近的提交（``fetch_commits``，§12）
与按单条提交取改动（``fetch_commit_changes``，合并提交按首父比较，文件级 A/M/D/R + 统一 diff，结果类型
``CommitDiff``）同样建在它上面并从这里导出。

- 传输：Smart HTTP。v2（``Git-Protocol: version=2`` + ls-refs）优先，通告里没有 ``version 2`` 时回退 v0；
  每个阶段只请求一次、不重试（v0 回退与 HEAD 追加 POST 是协议步骤，不算重试）。
- 出站：``trust_env=False``、不跟随重定向、``Accept-Encoding: identity``、流式读取并逐块检查绝对截止时间
  与体积上限；黑名单（回环 / 未指定 / 链路本地 / 多播 / 保留 / 云元数据）+ 可选白名单 + 可选 CA 文件
  （``OutboundPolicy``）。私网段放行：企业自建 GitLab 就在私网。白名单只有未设置（含空串、全空白）才是
  不限制主机；设置了但没有一个合法条目时全部拒绝（``allowlist_invalid``）。
- 明文凭据：默认不对明文 http 地址发送任何凭据（用户名 / 令牌任一非空即 ``remote_insecure_transport``，在解析主机名之前
  拒绝、零出站）；只有部署级开关 ``WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS`` 才放开。不带凭据的 http 不受影响。
- 错误：``GitRemoteError``（``remote_*``）与 ``UrlValidationError``（400）。文案是静态中文、按 ``code``
  映射双语；文案与日志只出现规范化后的地址与错误码，绝不出现凭据。
"""

from __future__ import annotations

import base64
import ipaddress
import logging
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import httpx

from .git_policy import (
    ENV_ALLOW_LOOPBACK,
    ENV_ALLOW_PLAINTEXT_CREDENTIALS,
    ENV_ALLOWED_HOSTS,
    ENV_CA_FILE,
    OutboundPolicy,
    _is_blocked,
    _literal_ip,
)
from .git_url import (
    _DEFAULT_PORTS,
    MAX_URL_LENGTH,
    URL_INVALID_REASONS,
    NormalizedRepoUrl,
    UrlValidationError,
    _Parts,
    _validated,
    normalize_origin,
    normalize_repo_url,
)

__all__ = [
    "ADVERTISEMENT_CONTENT_TYPE",
    "CONNECT_TIMEOUT_S",
    "Commit",
    "CommitDiff",
    "CommitDiffFile",
    "ENV_ALLOW_LOOPBACK",
    "ENV_ALLOW_PLAINTEXT_CREDENTIALS",
    "ENV_ALLOWED_HOSTS",
    "ENV_CA_FILE",
    "FETCH_DEADLINE_S",
    "FileChange",
    "GIT_PROTOCOL_V2",
    "GIT_REMOTE_ERROR_CODES",
    "GIT_REMOTE_MESSAGES",
    "HEADS",
    "LS_REFS_BODY",
    "LS_REFS_HEAD_BODY",
    "MAX_COMMIT_DEPTH",
    "MAX_PACK_BYTES",
    "MAX_REFS",
    "MAX_RESPONSE_BYTES",
    "MAX_URL_LENGTH",
    "OID_WIDTHS",
    "PKT_DATA",
    "PKT_DELIM",
    "PKT_END",
    "PKT_FLUSH",
    "PEELED_SUFFIX",
    "PEELED_SUFFIX_BYTES",
    "READ_TIMEOUT_S",
    "REQUEST_CONTENT_TYPE",
    "RESOLVE_DEADLINE_S",
    "RESULT_CONTENT_TYPE",
    "RangeChanges",
    "RangeReversedError",
    "TAGS",
    "URL_INVALID_REASONS",
    "USER_AGENT",
    "Advertisement",
    "GitRemoteError",
    "NormalizedRepoUrl",
    "OutboundPolicy",
    "UrlValidationError",
    "fetch_changes",
    "fetch_commit_changes",
    "fetch_commits",
    "normalize_origin",
    "normalize_repo_url",
    "resolve",
]

logger = logging.getLogger("wharttest.git_refs")

# ---- 出站预算（design-v2 §6.3）----
CONNECT_TIMEOUT_S = 5.0  # 连接超时
READ_TIMEOUT_S = 10.0  # 单次 socket 读超时
RESOLVE_DEADLINE_S = 20.0  # 每次解析的绝对截止时间（GET、POST、流式读取共享）
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 单个响应体上限
MAX_REFS = 100_000  # 引用条数上限（只计 refs/heads/* 与 refs/tags/*，剥离行不计）
# ---- 第二档预算：按协议取提交与文件变更（git_pack.fetch_range），与上面的引用解析预算并列而不是替换 ----
FETCH_DEADLINE_S = 60.0  # 能力通告、两次 POST 与 pack 解析共享的绝对截止时间
MAX_PACK_BYTES = 32 * 1024 * 1024  # 单个 fetch 回包（side-band 多路复用）的上限；其余上限在 git_pack
MAX_COMMIT_DEPTH = 1000  # deepen 的最大层数：取某引用最近的提交（fetch_commits）一次最多向后数 1000 层

# ---- 协议常量（§6.1）----
GIT_PROTOCOL_V2 = "version=2"
ADVERTISEMENT_CONTENT_TYPE = "application/x-git-upload-pack-advertisement"
RESULT_CONTENT_TYPE = "application/x-git-upload-pack-result"
REQUEST_CONTENT_TYPE = "application/x-git-upload-pack-request"
# 与 git 客户端同形的 UA：部分托管平台按 UA 里的 git 版本做协议协商与最低版本拦截。
USER_AGENT = "git/2.47.0 (wharttest-git-refs/3.0)"

GIT_REMOTE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "remote_unreachable",
        "remote_tls_error",
        "remote_auth_required",
        "remote_auth_failed",
        "remote_forbidden",
        "remote_rate_limited",
        "remote_not_found",
        "remote_client_error",
        "remote_server_error",
        "remote_redirect_rejected",
        "remote_protocol_error",
        "remote_too_large",
        "remote_host_blocked",
        "remote_ref_missing",
        "remote_auth_suspended",
        "remote_busy",
        "remote_insecure_transport",
        "remote_fetch_unsupported",
    }
)

# 静态中文文案：前端按 code 映射双语，这里不拼接任何远端返回的字节。
GIT_REMOTE_MESSAGES: Mapping[str, str] = {
    "remote_unreachable": "无法连接仓库主机或响应超时",
    "remote_tls_error": "证书校验失败：自签或企业 CA 需配置信任",
    "remote_auth_required": "仓库需要认证，请选择密钥",
    "remote_auth_failed": "认证失败，请检查密钥",
    "remote_forbidden": "仓库拒绝访问，令牌权限不足或无权查看该地址",
    "remote_rate_limited": "请求过于频繁，已被远端限流",
    "remote_not_found": "仓库不存在或无权访问",
    "remote_client_error": "远端拒绝了本次请求",
    "remote_server_error": "远端 Git 服务出错",
    "remote_redirect_rejected": "远端返回了重定向，已拒绝跟随",
    "remote_protocol_error": "远端响应不是有效的 Git 协议数据",
    "remote_too_large": "远端引用通告超过体积或条数上限",
    "remote_host_blocked": "仓库主机在出站黑名单内或不在白名单内",
    "remote_ref_missing": "引用在远端不存在",
    "remote_auth_suspended": "该主机认证失败次数过多，已暂停出站",
    "remote_busy": "出站解析繁忙，请稍后重试",
    "remote_insecure_transport": "明文 HTTP 不发送凭据，请改用 HTTPS，或由管理员显式开启",
    "remote_fetch_unsupported": "远端不支持按协议取提交与文件变更（需要 Git 协议 v2 与 filter、shallow 能力）",
}

class GitRemoteError(Exception):
    """远端访问失败；``code`` 取自 §6.4，``data`` 为结构化补充（如 location / status / retryAfter）。"""

    def __init__(self, code: str, data: dict[str, Any] | None = None) -> None:
        message = GIT_REMOTE_MESSAGES.get(code, code)
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.data = data or {}


class RangeReversedError(ValueError):
    """``fetch_changes`` 要的比较方向取不到：``want`` 在 ``have`` 的历史里（引用被回退后再比较）。

    服务端认为客户端已有 ``want`` 可达的全部对象、回空范围包——远端没有出错，所以不是 ``GitRemoteError``：
    不归成远端失败、不进熔断表，``Outbound`` 把它映射成行内错误（``code`` 可区分）。与 ``UrlValidationError`` 一样
    属于调用方这一侧的错；文案是静态的，不带远端返回的任何字节。
    """

    def __init__(self) -> None:
        self.code = "changes_range_reversed"
        self.message = "目标提交在基准提交的历史里（引用被回退过），暂不支持反向比较"
        super().__init__(f"{self.code}: {self.message}")

# ====================================================================
# 出站前复核（§6.3；策略与环境开关的定义在 git_policy）
# ====================================================================

_default_policy: OutboundPolicy | None = None
_default_policy_lock = threading.Lock()


def _effective_policy(policy: OutboundPolicy | None) -> OutboundPolicy:
    global _default_policy
    if policy is not None:
        return policy
    with _default_policy_lock:
        if _default_policy is None:
            _default_policy = OutboundPolicy.from_env()
        return _default_policy


def _host_allowed(parts: _Parts, policy: OutboundPolicy) -> bool:
    """白名单是否放行；未设置白名单（空清单）时一律放行。"""
    if policy.allowlist_invalid:
        # 设置了却没有合法条目：全部拒绝（fail closed），错误里带上可区分的原因。
        # 空清单同时表示「未设置」，所以必须先看这个标记，不能落到下面的「空清单 = 放行」。
        raise GitRemoteError("remote_host_blocked", {"reason": "allowlist_invalid"})
    if not policy.allowed_hosts:
        return True
    port = parts.port if parts.port is not None else _DEFAULT_PORTS[parts.scheme]
    # 不带端口的条目匹配该主机的任意端口，带端口的条目只匹配该端口。
    return parts.host in policy.allowed_hosts or f"{parts.host}:{port}" in policy.allowed_hosts


def _check_transport(scheme: str, *, has_credentials: bool, policy: OutboundPolicy) -> None:
    """明文 http 上不发凭据（fail-closed）：带凭据的 http 目标在解析主机名之前拒绝，只有部署级开关能放开。

    Basic 凭据只是 base64，http→https 的重定向又不跟随，明文链路上令牌等于直接暴露。
    """
    if scheme == "http" and has_credentials and not policy.allow_plaintext_credentials:
        raise GitRemoteError("remote_insecure_transport", {"reason": "plaintext_credentials"})


def _check_host(parts: _Parts, policy: OutboundPolicy, deadline: float, *, has_credentials: bool) -> None:
    """出站前复核目标：明文凭据 → 白名单 → 解析主机名得到全部 IP 逐个过黑名单。任一命中即拒绝。"""
    _check_transport(parts.scheme, has_credentials=has_credentials, policy=policy)
    if not _host_allowed(parts, policy):
        raise GitRemoteError("remote_host_blocked")
    literal = _literal_ip(parts.host)
    if literal is not None:
        addresses = [literal]
    else:
        port = parts.port if parts.port is not None else _DEFAULT_PORTS[parts.scheme]
        try:
            infos = socket.getaddrinfo(parts.host, port, type=socket.SOCK_STREAM)
        except OSError:
            raise GitRemoteError("remote_unreachable") from None
        addresses = []
        for info in infos:
            try:
                addresses.append(ipaddress.ip_address(info[4][0].split("%", 1)[0]))
            except ValueError:
                continue
        if not addresses or time.monotonic() > deadline:
            raise GitRemoteError("remote_unreachable")
    if any(_is_blocked(address, allow_loopback=policy.allow_loopback) for address in addresses):
        logger.info("git refs: host blocked host=%s", parts.host)
        raise GitRemoteError("remote_host_blocked")


# ====================================================================
# 引用通告与 pkt-line 解析（§6.1）
# ====================================================================

HEADS = "refs/heads/"
TAGS = "refs/tags/"
PEELED_SUFFIX = "^{}"
PEELED_SUFFIX_BYTES = b"^{}"
OID_WIDTHS = {"sha1": 40, "sha256": 64}

# pkt-line 种类：数据、flush-pkt（0000）、delim-pkt（0001，v2）、response-end-pkt（0002）。
PKT_DATA, PKT_FLUSH, PKT_DELIM, PKT_END = 0, 1, 2, 3
_HEX_OID_RE = re.compile(rb"^[0-9a-f]+$")
# git check-ref-format 禁止出现在引用名里的字节：控制字符、空格、~ ^ : ? * [ \
_FORBIDDEN_REF_BYTES = frozenset(range(0x21)) | {0x7F} | frozenset(b"~^:?*[\\")


def _protocol_error() -> GitRemoteError:
    return GitRemoteError("remote_protocol_error")


def _pkt_lines(buf: bytes, deadline: float) -> Iterator[tuple[int, bytes]]:
    """把 pkt-line 流切成 (kind, payload)；长度含自身 4 字节，只认小写十六进制。

    长度非十六进制、越界（负载被截断）、流里剩下不足 4 字节都是协议错误。
    """
    pos, size = 0, len(buf)
    while pos < size:
        if size - pos < 4:
            raise _protocol_error()
        head = buf[pos : pos + 4]
        if any(byte not in b"0123456789abcdef" for byte in head):
            raise _protocol_error()
        length = int(head, 16)
        if length <= 2:
            yield (PKT_FLUSH, PKT_DELIM, PKT_END)[length], b""
            pos += 4
            continue
        if pos + length > size:
            raise _protocol_error()
        yield PKT_DATA, buf[pos + 4 : pos + length]
        pos += length
        if time.monotonic() > deadline:
            raise GitRemoteError("remote_unreachable")


def _pkt(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def _ls_refs_body(prefixes: tuple[bytes, ...]) -> bytes:
    """ls-refs 请求体：command → delim → 参数各占一行（peel、symrefs、ref-prefix …）→ flush。"""
    return (
        _pkt(b"command=ls-refs\n")
        + b"0001"
        + b"".join(_pkt(line) for line in (b"peel\n", b"symrefs\n", *(b"ref-prefix " + p + b"\n" for p in prefixes)))
        + b"0000"
    )


# 优先一次 POST 带三条前缀；HEAD 不随带返回时再追加一次只带 ref-prefix HEAD 的 POST。
LS_REFS_BODY = _ls_refs_body((b"refs/heads/", b"refs/tags/", b"HEAD"))
LS_REFS_HEAD_BODY = _ls_refs_body((b"HEAD",))


def _check_ref_name(raw: bytes) -> str:
    """远端给的引用名先校验再使用：按 git check-ref-format 的硬规则，不合格即协议错误。

    v0 的剥离行 ``refs/tags/x^{}`` 带协议自有的 ``^{}`` 后缀：校验去掉后缀的标签名，返回时补回。
    """
    peeled = raw.endswith(PEELED_SUFFIX_BYTES)
    base = raw[: -len(PEELED_SUFFIX_BYTES)] if peeled else raw
    if not base or len(base) > 1024 or any(byte in _FORBIDDEN_REF_BYTES for byte in base):
        raise _protocol_error()
    try:
        name = base.decode("utf-8")
    except UnicodeDecodeError:
        raise _protocol_error() from None
    segments = name.split("/")
    if (
        not name.isprintable()
        or ".." in name
        or "@{" in name
        or name.endswith(".lock")
        or "" in segments
        or any(segment.startswith(".") for segment in segments)
    ):
        raise _protocol_error()
    return name + PEELED_SUFFIX if peeled else name


def _split_oid(line: bytes) -> tuple[bytes, bytes]:
    """oid 按位置切（40 或 64 位小写十六进制后跟一个空格），不按空格 split：引用名可含 #，能力表里也有空格。"""
    for width in (64, 40):
        if len(line) > width and line[width : width + 1] == b" " and _HEX_OID_RE.match(line[:width]):
            return line[:width], line[width + 1 :]
    raise _protocol_error()


class _Refs:
    """通告解析过程中的累积状态。oid 宽度由通告决定（v2 取 object-format 能力，v0 取首条），全程必须一致。"""

    def __init__(self) -> None:
        self.refs: dict[str, str] = {}
        self.head: tuple[str, str] | None = None
        self.head_target: str | None = None
        self.oid_width: int | None = None
        self.object_format = "sha1"
        self.count = 0
        # v2 能力通告：命令名 → 能力清单（``fetch=shallow filter`` → {fetch: {shallow, filter}}）；
        # 没有等号的行（``server-option``）清单为空。引用解析不用它，fetch 取包前据此判断 filter / shallow 支持。
        self.capabilities: dict[bytes, set[bytes]] = {}

    def fork(self) -> _Refs:
        """同一次解析的后续回包：沿用已确定的 oid 宽度，引用各自独立累计。"""
        other = _Refs()
        other.oid_width, other.object_format = self.oid_width, self.object_format
        return other

    def set_object_format(self, raw: bytes) -> None:
        try:
            width = OID_WIDTHS[raw.decode("ascii")]
        except (UnicodeDecodeError, KeyError):
            raise _protocol_error() from None
        if self.oid_width is None:
            self.oid_width, self.object_format = width, raw.decode("ascii")
        elif self.oid_width != width:
            raise _protocol_error()

    def oid(self, raw: bytes) -> str:
        if self.oid_width is None:
            self.set_object_format(b"sha256" if len(raw) == 64 else b"sha1")
        if len(raw) != self.oid_width or not _HEX_OID_RE.match(raw):
            raise _protocol_error()
        if raw.count(b"0") == len(raw):  # 全零 oid 只是空仓库 / unborn 通告的占位，不是有效引用
            raise _protocol_error()
        return raw.decode("ascii")

    def add(self, name: str, oid: str, *, peeled: bool = False) -> None:
        if name in self.refs:
            raise _protocol_error()
        self.refs[name] = oid
        if not peeled:  # 剥离行不计入条数上限
            self.count += 1
            if self.count > MAX_REFS:
                raise GitRemoteError("remote_too_large")

    def set_head(self, oid: str, target: str | None) -> None:
        if self.head is not None:
            raise _protocol_error()
        self.head, self.head_target = ("HEAD", oid), target

    def store(self, name: str, oid: str, *, peeled: str | None = None) -> None:
        """只收 refs/heads/* 与 refs/tags/*（附注标签另带 ^{} 行）；前缀之外的引用忽略。"""
        if name.endswith(PEELED_SUFFIX):  # v0 紧跟在标签后面的 <commit> refs/tags/x^{} 行
            base = name[: -len(PEELED_SUFFIX)]
            if not base.startswith(TAGS) or base not in self.refs:
                raise _protocol_error()
            self.add(name, oid, peeled=True)
        elif name.startswith(HEADS) or name.startswith(TAGS):
            self.add(name, oid)
            if peeled is not None:  # v2 行内 peeled:<oid>
                if not name.startswith(TAGS):
                    raise _protocol_error()
                self.add(name + PEELED_SUFFIX, peeled, peeled=True)

    def advertisement(self) -> Advertisement:
        default = None
        if self.head is not None and self.head_target is not None and self.head_target.startswith(HEADS):
            default = self.head_target[len(HEADS) :]
        return Advertisement(default, self.head, dict(self.refs), self.object_format)


def _strip_lf(payload: bytes) -> bytes:
    return payload[:-1] if payload.endswith(b"\n") else payload


def _parse_v0_capabilities(caps: bytes, refs: _Refs) -> None:
    for token in caps.split(b" "):
        if token.startswith(b"symref=HEAD:"):
            refs.head_target = _check_ref_name(token[len(b"symref=HEAD:") :])
        elif token.startswith(b"object-format="):
            refs.set_object_format(token[len(b"object-format=") :])


def _parse_v0(buf: bytes, deadline: float) -> Advertisement:
    """v0 通告：[# service 行 → flush →] 首条 ``<oid> HEAD\\0<capabilities>`` → 其余 ``<oid> <ref>`` → flush。"""
    refs = _Refs()
    seen_ref = False
    for kind, payload in _pkt_lines(buf, deadline):
        if kind == PKT_FLUSH:
            if seen_ref:
                break  # 引用列表结束；此前的 flush 只是 smart HTTP 前导注释之后的分隔
            continue
        if kind != PKT_DATA:
            raise _protocol_error()
        line = _strip_lf(payload)
        if line.startswith(b"#"):
            continue
        oid_raw, rest = _split_oid(line)
        name_raw, nul, caps = rest.partition(b"\0")
        if oid_raw.count(b"0") == len(oid_raw):
            if name_raw == b"capabilities^{}":  # 空仓库通告：解析成功，head / default_branch 均为 None
                continue
            raise _protocol_error()
        name = _check_ref_name(name_raw)
        oid = refs.oid(oid_raw)
        if nul:
            _parse_v0_capabilities(caps, refs)
        if name == "HEAD":
            refs.set_head(oid, refs.head_target)
        else:
            refs.store(name, oid)
            seen_ref = True
    return refs.advertisement()


def _parse_v2_advertisement(buf: bytes, deadline: float) -> _Refs | None:
    """带 ``Git-Protocol: version=2`` 的 info/refs：出现 ``version 2`` 即支持 v2，否则返回 None（回退 v0）。

    每行 ``name[=value…]`` 记进 ``capabilities``（``version 2`` 除外），``object-format=`` 另定 oid 宽度。
    """
    refs = _Refs()
    version2 = False
    for kind, payload in _pkt_lines(buf, deadline):
        if kind != PKT_DATA:
            continue
        line = _strip_lf(payload)
        if line.startswith(b"#"):
            continue
        if line == b"version 2":
            version2 = True
            continue
        name, _, value = line.partition(b"=")
        refs.capabilities.setdefault(name, set()).update(value.split())
        for token in line.split(b" "):
            if token.startswith(b"object-format="):
                refs.set_object_format(token[len(b"object-format=") :])
    return refs if version2 else None


def _parse_ls_refs(buf: bytes, deadline: float, refs: _Refs) -> _Refs:
    """ls-refs 回包：每行 ``<oid> SP <ref> [SP symref-target:<target>] [SP peeled:<oid>]`` → flush。"""
    for kind, payload in _pkt_lines(buf, deadline):
        if kind in (PKT_FLUSH, PKT_END):
            break
        if kind != PKT_DATA:
            raise _protocol_error()
        oid_raw, rest = _split_oid(_strip_lf(payload))
        fields = rest.split(b" ")
        name = _check_ref_name(fields[0])
        oid = refs.oid(oid_raw)
        peeled = target = None
        for field in fields[1:]:  # 未知的扩展属性忽略
            if field.startswith(b"peeled:"):
                peeled = refs.oid(field[len(b"peeled:") :])
            elif field.startswith(b"symref-target:"):
                target = _check_ref_name(field[len(b"symref-target:") :])
        if name == "HEAD":
            refs.set_head(oid, target)
        else:
            refs.store(name, oid, peeled=peeled)
    return refs


@dataclass(frozen=True)
class Advertisement:
    """一次引用通告。``refs`` 只含 refs/heads/* 与 refs/tags/*，附注标签另带 ``refs/tags/x^{}`` 行。"""

    default_branch: str | None  # 远端 HEAD 指向的分支短名；HEAD 不是分支或空仓库为 None
    head: tuple[str, str] | None  # HEAD 的 (完整引用名, 提交 SHA)；空仓库为 None
    refs: Mapping[str, str]
    object_format: str  # "sha1" | "sha256"

    def resolve(self, ref: str) -> tuple[str, str] | None:
        """短名或完整名 → (完整引用名, 提交 SHA)：先 refs/heads/、其次 refs/tags/；
        附注标签取剥离后的提交，没有剥离行则取标签对象 id；找不到返回 None。"""
        candidates = (ref,) if ref.startswith("refs/") else (HEADS + ref, TAGS + ref)
        for full in candidates:
            if full in self.refs:
                return full, self.refs.get(full + PEELED_SUFFIX, self.refs[full])
        return None

    def branch_names(self) -> list[str]:
        return sorted(name[len(HEADS) :] for name in self.refs if name.startswith(HEADS))

    def tag_names(self) -> list[str]:
        return sorted(name[len(TAGS) :] for name in self.refs if name.startswith(TAGS) and not name.endswith(PEELED_SUFFIX))


@dataclass(frozen=True)
class Commit:
    """范围内的一条提交。时间是 epoch 秒，时区偏移是分钟（东八区 480）；``summary`` 是消息首行、截到 300 字符。"""

    sha: str
    parents: tuple[str, ...]  # 全部父提交（范围外的也在）
    author_name: str
    author_email: str
    author_time: int
    author_offset: int
    committer_name: str
    committer_email: str
    committer_time: int
    committer_offset: int
    summary: str


@dataclass(frozen=True)
class FileChange:
    """两个提交的根目录树之间一个路径的净变化：``added`` / ``modified`` / ``deleted``（不识别重命名）。"""

    path: str
    status: str


@dataclass(frozen=True)
class RangeChanges:
    """``fetch_changes`` 的结果：``commits`` 从 want 起按父提交广度优先（新到旧），``files`` 按路径排序。"""

    commits: tuple[Commit, ...]
    files: tuple[FileChange, ...]
    truncated: bool  # 范围内提交数超过 git_pack.MAX_RANGE_COMMITS 时只保留前 N 条


@dataclass(frozen=True)
class CommitDiffFile:
    """单条提交改动里的一个文件。``status`` 是契约口径的 ``A`` / ``M`` / ``D`` / ``R``；``R``（精确重命名，
    两边 blob 哈希相同）另带 ``previous_path``。文本文件带增删行数与统一 diff（``patch``，提交里的原始字节按
    UTF-8 宽松解码，只进响应、不进日志）；二进制文件（含子模块）不出 patch，只有前后大小。产品层不截断、
    不掩码补丁（2026-12-10 用户裁决：提交影响分析把该提交的代码改动原样发给模型）；分页由服务层按文件切。"""

    path: str
    status: str
    previous_path: str | None
    additions: int
    deletions: int
    binary: bool
    size_before: int
    size_after: int
    patch: str | None


@dataclass(frozen=True)
class CommitDiff:
    """``fetch_commit_changes`` 的结果：单条提交相对首父（根提交相对空树）的文件改动，``files`` 按路径排序。"""

    commit: Commit
    parent: str | None  # 首父；根提交为 None
    files: tuple[CommitDiffFile, ...]


@dataclass(frozen=True)
class RepoTreeEntry:
    """某次提交根目录树下的单个文件条目。"""

    path: str
    blob_sha: str
    mode: str


@dataclass(frozen=True)
class RepoTree:
    """``fetch_tree`` 的结果：某次提交下所有文件按路径排序的清单。"""

    commit: str
    entries: tuple[RepoTreeEntry, ...]


@dataclass(frozen=True)
class RepoFileContent:
    """``fetch_files`` 的单个文件读取结果（内容只进响应/模型上下文，绝不进日志）。"""

    path: str
    blob_sha: str
    size: int
    binary: bool
    content: str | None
    truncated: bool = False


# ====================================================================
# 出站请求与错误分类（§6.3、§6.4）
# ====================================================================

# 本地就处理不了的请求（解码 / 编码 / 地址），不是对端的问题：归类协议错误，不触发冷却。
# UnicodeError 是 idna / 编码残留的兜底：请求地址已在 git_url 校验过，到这里的只可能是 httpx 内部再次处理地址时抛出的。
_LOCAL_ERRORS = (
    httpx.DecodingError,
    httpx.InvalidURL,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
    UnicodeError,
)


def _basic_auth(username: str, secret: str) -> str | None:
    """只用 Basic（UTF-8）；username 为空用 git；两者都空不带 Authorization。"""
    username, secret = username or "", secret or ""
    if not username and not secret:
        return None
    try:
        # 凭据按 UTF-8 编码后整体 base64，头值里不会出现控制字符。
        pair = f"{username or 'git'}:{secret}".encode()
    except UnicodeEncodeError:
        pair = None  # 含无法编码成 UTF-8 的字符（孤立代理项）：请求构造不出来
    if pair is None:
        # 在 except 块之外抛出：异常链上不挂原始异常。本地编码失败按协议错误归类（同 _LOCAL_ERRORS），不触发冷却。
        raise GitRemoteError("remote_protocol_error")
    return f"Basic {base64.b64encode(pair).decode('ascii')}"


def _tls_context(scheme: str, policy: OutboundPolicy) -> ssl.SSLContext | bool:
    """https 且配置了 CA 文件才自建信任根；其余用默认校验。没有关闭证书校验的开关。"""
    if scheme != "https" or not policy.ca_file:
        return True
    try:
        return ssl.create_default_context(cafile=policy.ca_file)
    except (OSError, ssl.SSLError, ValueError):
        logger.warning("git refs: %s is unusable", ENV_CA_FILE)
        raise GitRemoteError("remote_tls_error") from None


# ``Retry-After`` 的十进制位数上限（64 位整数最多 19 位）：只为把畸形长串挡在 ``int()`` 之外——更长的串会被 Python 的
# 4300 位上限判错（ValueError），_run 把它归成 remote_unreachable，429 于是报成不可达
_MAX_RETRY_AFTER_DIGITS = 19


def _retry_after(raw: str | None) -> int:
    text = raw.strip() if raw else ""
    value = int(text) if text.isascii() and text.isdigit() and len(text) <= _MAX_RETRY_AFTER_DIGITS else 60
    return max(0, value)


def _sanitize_location(response: httpx.Response) -> str:
    """重定向目标脱敏后再回显：去 userinfo、去片段，查询参数的值一律掩码；解析不了只给掩码。"""
    raw = response.headers.get("Location", "")
    if not raw:
        return ""
    try:
        target = response.url.join(httpx.URL(raw))
        # 参数名保持原样（已是转义后的字节），值一律换成掩码。
        names = [pair.split(b"=", 1)[0] for pair in target.query.split(b"&")] if target.query else []
        query = b"&".join(name + b"=***" for name in names)
        clean = httpx.URL(
            scheme=target.scheme, host=target.host, port=target.port, path=target.path, query=query or None
        )
        return str(clean)[:300]
    except (httpx.InvalidURL, UnicodeError, ValueError):  # 畸形目标地址：只给掩码
        return "***"


def _status_error(response: httpx.Response, *, has_credentials: bool) -> GitRemoteError | None:
    """2xx 返回 None；其余按 §6.4 归类。文案不替用户下结论（401 / 404 都区分不了「无权限」）。"""
    status = response.status_code
    if 200 <= status < 300:
        return None
    if 300 <= status < 400:
        return GitRemoteError("remote_redirect_rejected", {"location": _sanitize_location(response)})
    if status == 401:
        return GitRemoteError("remote_auth_failed" if has_credentials else "remote_auth_required")
    if status == 403:
        return GitRemoteError("remote_forbidden")
    if status == 429:
        return GitRemoteError("remote_rate_limited", {"retryAfter": _retry_after(response.headers.get("Retry-After"))})
    if status == 404:
        return GitRemoteError("remote_not_found")
    if 400 <= status < 500:
        return GitRemoteError("remote_client_error", {"status": status})
    return GitRemoteError("remote_server_error", {"status": status})


def _request(
    client: httpx.Client,
    method: str,
    url: httpx.URL,
    *,
    content: bytes | None,
    headers: dict[str, str],
    content_type: str,
    has_credentials: bool,
    deadline: float,
    max_bytes: int | None = None,
) -> bytes:
    """一次请求：只发一次、不重试、不跟随重定向；流式读取原始字节，每收到一块就检查截止时间与体积上限。

    ``max_bytes`` 缺省用 ``MAX_RESPONSE_BYTES``（引用通告）；fetch 回包由调用方传第二档的 ``MAX_PACK_BYTES``。
    """
    try:
        return _exchange(
            client, method, url, content, headers, content_type, has_credentials, deadline, max_bytes
        )
    except httpx.RemoteProtocolError as exc:
        # httpx 即便不跟随重定向也会解析 3xx 的 Location；目标地址畸形时仍按「拒绝重定向」归类，不算不可达。
        if "location header" not in str(exc).lower():
            raise
    except (httpx.InvalidURL, UnicodeError):
        # 同样出自畸形的 Location：非 http(s) scheme（javascript: / data: / mailto:）是 InvalidURL，非法 punycode
        # 主机是 idna.InvalidCodepoint（UnicodeError 子类），httpx 都直接抛出来。请求地址进 _exchange 之前已经由
        # _build_url 构造并校验过，所以这两个异常在这里只可能来自 Location——归到「拒绝重定向」，不触发冷却。
        pass
    raise GitRemoteError("remote_redirect_rejected", {"location": "***"})


def _exchange(
    client: httpx.Client,
    method: str,
    url: httpx.URL,
    content: bytes | None,
    headers: dict[str, str],
    content_type: str,
    has_credentials: bool,
    deadline: float,
    max_bytes: int | None = None,
) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GitRemoteError("remote_unreachable")
    limit = MAX_RESPONSE_BYTES if max_bytes is None else max_bytes
    timeout = httpx.Timeout(
        connect=min(CONNECT_TIMEOUT_S, remaining),
        read=min(READ_TIMEOUT_S, remaining),
        write=min(READ_TIMEOUT_S, remaining),
        pool=remaining,
    )
    with client.stream(method, url, content=content, headers=headers, timeout=timeout) as response:
        error = _status_error(response, has_credentials=has_credentials)
        if error is not None:
            logger.info("git refs: %s %s -> %s %s", method, url, response.status_code, error.code)
            raise error
        media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if media_type != content_type:
            raise _protocol_error()  # 哑 HTTP（text/plain）等非 Git 协议响应
        chunks: list[bytes] = []
        received = 0
        # 不按块缓冲：对端慢速吐字节时每块都能检查截止时间。已带完整内容的响应（如 MockTransport）只有一块。
        stream = [response.content] if response.is_stream_consumed else response.iter_raw()
        for chunk in stream:
            received += len(chunk)
            if received > limit:
                raise GitRemoteError("remote_too_large")
            if time.monotonic() > deadline:
                raise GitRemoteError("remote_unreachable")
            chunks.append(chunk)
        return b"".join(chunks)


def _transport_error(exc: BaseException) -> GitRemoteError:
    """连接类异常归类：沿异常链找到 ssl 层即 TLS 错误（证书校验失败 / 握手失败），其余不可达。

    只记异常类型名，不记 ``str(exc)``：文案可能带地址或凭据。
    """
    root: BaseException | None = exc
    for _ in range(16):
        if root is None:
            break
        if isinstance(root, (ssl.SSLCertVerificationError, ssl.SSLError)):
            logger.info("git refs: transport failure code=remote_tls_error cause=%s", type(root).__name__)
            return GitRemoteError("remote_tls_error")
        root = root.__cause__ or root.__context__
    error = _protocol_error() if isinstance(exc, _LOCAL_ERRORS) else GitRemoteError("remote_unreachable")
    logger.info("git refs: transport failure code=%s cause=%s", error.code, type(exc).__name__)
    return error


def _capabilities(client: httpx.Client, base: httpx.URL, *, has_credentials: bool, deadline: float) -> _Refs | None:
    """带 ``Git-Protocol: version=2`` 的 info/refs：支持 v2 时返回登记了能力清单的状态，否则 None（回退 v0）。"""
    info_refs = base.copy_with(path=base.path + "/info/refs", query=b"service=git-upload-pack")
    body = _request(
        client, "GET", info_refs, content=None, headers={"Git-Protocol": GIT_PROTOCOL_V2},
        content_type=ADVERTISEMENT_CONTENT_TYPE, has_credentials=has_credentials, deadline=deadline,
    )
    return _parse_v2_advertisement(body, deadline)


def _advertise(client: httpx.Client, base: httpx.URL, *, has_credentials: bool, deadline: float) -> Advertisement:
    refs = _capabilities(client, base, has_credentials=has_credentials, deadline=deadline)
    if refs is None:
        # v0 回退：不带 Git-Protocol 头重发 GET，直接解析 v0 通告，不需要 POST。
        info_refs = base.copy_with(path=base.path + "/info/refs", query=b"service=git-upload-pack")
        body = _request(
            client, "GET", info_refs, content=None, headers={},
            content_type=ADVERTISEMENT_CONTENT_TYPE, has_credentials=has_credentials, deadline=deadline,
        )
        return _parse_v0(body, deadline)
    upload_pack = base.copy_with(raw_path=base.raw_path + b"/git-upload-pack")
    post_headers = {
        "Git-Protocol": GIT_PROTOCOL_V2,
        "Content-Type": REQUEST_CONTENT_TYPE,
        "Accept": RESULT_CONTENT_TYPE,
    }
    body = _request(
        client, "POST", upload_pack, content=LS_REFS_BODY, headers=post_headers,
        content_type=RESULT_CONTENT_TYPE, has_credentials=has_credentials, deadline=deadline,
    )
    refs = _parse_ls_refs(body, deadline, refs)
    if refs.head is None:
        # 部分服务端给了前缀后不返回 HEAD：追加一次只带 ref-prefix HEAD 的 POST。
        body = _request(
            client, "POST", upload_pack, content=LS_REFS_HEAD_BODY, headers=post_headers,
            content_type=RESULT_CONTENT_TYPE, has_credentials=has_credentials, deadline=deadline,
        )
        extra = _parse_ls_refs(body, deadline, refs.fork())
        if extra.head is not None:
            refs.head, refs.head_target = extra.head, extra.head_target
    return refs.advertisement()


@contextmanager
def _session(
    url: str,
    *,
    username: str,
    secret: str,
    policy: OutboundPolicy | None,
    transport: httpx.Transport | None,
    deadline: float | None,
    budget_s: float,
) -> Iterator[tuple[httpx.Client, httpx.URL, bool, float]]:
    """一次出站的公共前奏：地址校验 → 策略 → 截止时间（缺省 now + ``budget_s``）→ Basic 凭据 → 出站前复核 →
    建 Client；退出时关闭。产出 (client, 请求基址, 是否带了凭据, 截止时间)。``resolve`` 与 ``fetch_changes`` 共用。
    """
    parts, base = _validated(url)
    policy = _effective_policy(policy)
    if deadline is None:
        deadline = time.monotonic() + budget_s
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    authorization = _basic_auth(username, secret)
    if authorization is not None:
        headers["Authorization"] = authorization
    _check_host(parts, policy, deadline, has_credentials=authorization is not None)
    client = httpx.Client(
        transport=transport,
        trust_env=False,  # HTTP(S)_PROXY / SSL_CERT_FILE 不得改变实际连接目标与信任根
        follow_redirects=False,
        verify=_tls_context(parts.scheme, policy),
        headers=headers,
    )
    try:
        yield client, base, authorization is not None, deadline
    finally:
        client.close()


def _run[T](
    exchange: Callable[..., T],
    url: str,
    *,
    username: str,
    secret: str,
    policy: OutboundPolicy | None,
    transport: httpx.Transport | None,
    deadline: float | None,
    budget_s: float,
) -> T:
    """跑一次出站：``GitRemoteError`` / ``RangeReversedError`` 原样抛，其余异常归 ``_transport_error``；在 except 块之外
    抛出，异常链上不挂原始异常（其文案可能带凭据，也防日志沿 ``__context__`` 带出去）。

    ``exchange(client, base, *, has_credentials, deadline)`` 只负责协议交换，凭据、策略、TLS 都在 Client 上。
    """
    failure: GitRemoteError | None = None
    with _session(
        url, username=username, secret=secret, policy=policy, transport=transport, deadline=deadline, budget_s=budget_s
    ) as (client, base, has_credentials, deadline):
        try:
            return exchange(client, base, has_credentials=has_credentials, deadline=deadline)
        except (GitRemoteError, RangeReversedError):
            raise  # RangeReversedError 是调用方这一侧的错：不能落到下面被归成传输失败（那会记成远端不可达并进冷却）
        except Exception as exc:  # noqa: BLE001 - 网络 / TLS / 超时统一归类
            failure = _transport_error(exc)
    raise failure


def resolve(
    url: str,
    *,
    username: str = "",
    secret: str = "",
    policy: OutboundPolicy | None = None,
    transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> Advertisement:
    """取一次引用通告（只读）。

    ``url`` 是规范化后的存储值（不含 ``.git``）；内部重新规范化得到请求地址，非法输入照样抛
    ``UrlValidationError``。``policy=None`` 用模块级默认策略（首次使用时读环境变量并缓存），测试一律显式传。
    带（用户名或令牌任一非空的）凭据、而地址是明文 http 时，除非策略显式放开，否则在解析主机名之前抛
    ``remote_insecure_transport``，零出站。``transport`` 供测试注入 ``httpx.MockTransport``。
    ``deadline`` 是 ``time.monotonic()`` 绝对值，缺省 now + ``RESOLVE_DEADLINE_S``。失败抛 ``GitRemoteError``；
    每个阶段只请求一次、不重试。
    """
    return _run(
        _advertise, url, username=username, secret=secret, policy=policy, transport=transport,
        deadline=deadline, budget_s=RESOLVE_DEADLINE_S,
    )


def _check_commit_oid(oid: str) -> None:
    """``have`` / ``want`` 必须是 40 位小写十六进制：64 位是 SHA-256 仓库的提交（不支持），其余是调用方的错。"""
    raw = oid.encode("utf-8", "replace")
    if len(raw) == 64 and _HEX_OID_RE.match(raw):
        raise GitRemoteError("remote_fetch_unsupported")
    if len(raw) != 40 or not _HEX_OID_RE.match(raw):
        raise ValueError("have / want 必须是 40 位小写十六进制的提交 SHA")


def fetch_changes(
    url: str,
    *,
    have: str,
    want: str,
    username: str = "",
    secret: str = "",
    policy: OutboundPolicy | None = None,
    transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> RangeChanges:
    """按协议取 ``have``（基线提交）到 ``want`` 之间的提交清单与文件变更（只读，协议 v2）。

    凭据、策略、``transport``、``deadline`` 的写法与 ``resolve`` 相同；缺省截止时间是 now + ``FETCH_DEADLINE_S``。
    ``have`` / ``want`` 是 ``resolve`` 给出的 40 位提交 SHA（64 位即 SHA-256 仓库 → ``remote_fetch_unsupported``；
    其它非十六进制值是调用方的错 → ``ValueError``，零出站）。远端不是 v2、或 ``fetch`` 缺 ``filter`` / ``shallow`` 能力
    → ``remote_fetch_unsupported``，不回退 v0。``want`` 在 ``have`` 的历史里（引用被回退后再比较）→
    ``RangeReversedError``：远端正常应答（空范围包），不是远端的错。其余失败抛 ``GitRemoteError``，每个阶段只请求一次、
    不重试。细节（请求体、预算、失败口径）见 ``docs/GIT-OUTBOUND.md`` §11。
    """
    _check_commit_oid(have)
    _check_commit_oid(want)
    from .git_pack import fetch_range  # 延迟导入：git_pack 建在本模块之上，模块级互相导入会成环

    def exchange(client: httpx.Client, base: httpx.URL, has_credentials: bool, deadline: float) -> RangeChanges:
        return fetch_range(client, base, has_credentials=has_credentials, have=have, want=want, deadline=deadline)

    return _run(
        exchange, url, username=username, secret=secret, policy=policy, transport=transport,
        deadline=deadline, budget_s=FETCH_DEADLINE_S,
    )


def fetch_commits(
    url: str,
    *,
    want: str,
    depth: int,
    username: str = "",
    secret: str = "",
    policy: OutboundPolicy | None = None,
    transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> RangeChanges:
    """按协议取 ``want`` 起最近 ``depth`` 层的提交清单（只读，协议 v2；供按引用回看最近提交的调用方使用）。

    凭据、策略、``transport``、``deadline`` 的写法与 ``fetch_changes`` 相同，缺省截止时间是 now + ``FETCH_DEADLINE_S``。
    ``want`` 是 40 位提交 SHA（64 位即 SHA-256 仓库 → ``remote_fetch_unsupported``；其它不合法 → ``ValueError``）；
    ``depth`` 不是 1–``MAX_COMMIT_DEPTH`` 的整数 → ``ValueError``——都在出站之前判定，零出站。
    ``commits`` 从 ``want`` 起按父提交广度优先（新到旧），``files`` 恒为空；``truncated`` 表示还有更早的历史没取
    （浅克隆边界：包里有提交引用了包外的父提交；到根提交为止的历史是 ``False``）。其余失败抛 ``GitRemoteError``，
    每个阶段只请求一次、不重试。细节见 ``docs/GIT-OUTBOUND.md`` §12。
    """
    _check_commit_oid(want)
    if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= MAX_COMMIT_DEPTH:
        raise ValueError(f"depth 必须是 1 到 {MAX_COMMIT_DEPTH} 的整数")
    from .git_pack import (  # 延迟导入：git_pack 建在本模块之上，模块级互相导入会成环
        fetch_commits as pack_fetch_commits,
    )

    def exchange(client: httpx.Client, base: httpx.URL, has_credentials: bool, deadline: float) -> RangeChanges:
        return pack_fetch_commits(
            client, base, has_credentials=has_credentials, want=want, depth=depth, deadline=deadline
        )

    return _run(
        exchange, url, username=username, secret=secret, policy=policy, transport=transport,
        deadline=deadline, budget_s=FETCH_DEADLINE_S,
    )


def fetch_commit_changes(
    url: str,
    *,
    commit: str,
    username: str = "",
    secret: str = "",
    policy: OutboundPolicy | None = None,
    transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> CommitDiff:
    """按协议取单条提交相对首父的文件改动（只读，协议 v2；供提交影响分析一类的调用方使用）。

    凭据、策略、``transport``、``deadline`` 的写法与 ``fetch_changes`` 相同，缺省截止时间是 now + ``FETCH_DEADLINE_S``。
    ``commit`` 是 40 位提交 SHA（64 位即 SHA-256 仓库 → ``remote_fetch_unsupported``；其它不合法 → ``ValueError``），
    都在出站之前判定，零出站。合并提交只与首父比；根提交与空树比（全部文件按新增算）。提交不在远端 →
    ``remote_client_error``（服务层映射成「远端没有这个提交」）。文本文件的统一 diff 完整给出，不做掩码与截断
    （2026-12-10 用户裁决）；分页由服务层按文件切、只为传输不丢内容。其余失败抛 ``GitRemoteError``，
    每个阶段只请求一次、不重试。
    """
    _check_commit_oid(commit)
    from .git_pack import (
        fetch_commit_diff,  # 延迟导入：git_pack 建在本模块之上，模块级互相导入会成环
    )

    def exchange(client: httpx.Client, base: httpx.URL, has_credentials: bool, deadline: float) -> CommitDiff:
        return fetch_commit_diff(client, base, has_credentials=has_credentials, commit=commit, deadline=deadline)

    return _run(
        exchange, url, username=username, secret=secret, policy=policy, transport=transport,
        deadline=deadline, budget_s=FETCH_DEADLINE_S,
    )


def fetch_tree(
    url: str,
    *,
    commit: str,
    username: str = "",
    secret: str = "",
    policy: OutboundPolicy | None = None,
    transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> RepoTree:
    """按协议 v2 取某次提交的完整文件路径树（``deepen 1`` + ``filter blob:none``，不下载文件内容）。"""
    _check_commit_oid(commit)
    from .git_pack import fetch_tree as pack_fetch_tree

    def exchange(client: httpx.Client, base: httpx.URL, has_credentials: bool, deadline: float) -> RepoTree:
        return pack_fetch_tree(client, base, has_credentials=has_credentials, commit=commit, deadline=deadline)

    return _run(
        exchange, url, username=username, secret=secret, policy=policy, transport=transport,
        deadline=deadline, budget_s=FETCH_DEADLINE_S,
    )


def fetch_files(
    url: str,
    *,
    commit: str,
    paths: list[str] | tuple[str, ...],
    max_file_bytes: int = 200_000,
    username: str = "",
    secret: str = "",
    policy: OutboundPolicy | None = None,
    transport: httpx.Transport | None = None,
    deadline: float | None = None,
) -> tuple[RepoFileContent, ...]:
    """按协议 v2 只读拉取某次提交下指定路径的文件内容（优先精确 blob want，不兼容时回退浅快照）。"""
    _check_commit_oid(commit)
    clean_paths = tuple(str(p or "").strip().lstrip("/") for p in paths if str(p or "").strip().lstrip("/"))
    if not clean_paths:
        return ()
    from .git_pack import fetch_files as pack_fetch_files

    def exchange(
        client: httpx.Client, base: httpx.URL, has_credentials: bool, deadline: float
    ) -> tuple[RepoFileContent, ...]:
        return pack_fetch_files(
            client,
            base,
            has_credentials=has_credentials,
            commit=commit,
            paths=clean_paths,
            max_file_bytes=max_file_bytes,
            deadline=deadline,
        )

    return _run(
        exchange, url, username=username, secret=secret, policy=policy, transport=transport,
        deadline=deadline, budget_s=FETCH_DEADLINE_S,
    )
