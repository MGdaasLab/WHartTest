"""Git 仓库地址与密钥 origin 的校验与规范化（design-v2 §6.2、§2.1）：纯函数，不出站、不读环境变量。

- ``normalize_repo_url``：只接受 HTTP(S) 地址，给出存储值（去 ``.git``）、请求值（补回 ``.git``）、``origin`` 与
  名称提示；SSH / ``git://`` / 本地路径不做归一回填，直接判不支持。
- ``normalize_origin``：密钥的绑定地址 ``scheme://主机[:端口]``，与仓库地址的 ``origin`` 是同一写法，出站前按它比对。
- 主机名严格校验：按点分标签（1–63 字符、字母 / 数字 / 连字符、首尾不是连字符）、主机不超过 253 字符、没有空标签；
  非 ASCII 主机按 IDNA 转成 A 标签，非法 punycode 一律拒绝（httpx 对 ASCII 主机不做这些校验，必须在这里拦下）。
- 非法输入抛 ``UrlValidationError``（400），``reason`` 是稳定英文键，前端按它映射双语提示；规范化与请求 URL 构造过程中
  残留的 ``UnicodeError``（idna / 编码）在本模块内一律归到 ``bad_host``，不外泄。

调用方一律从 ``git_refs`` 导入这些名字（门面原样再导出）。本模块是 ``git_refs`` 按职责分出的内部实现：
``_Parts``、``_validated``、``_parse_hostport``、``_DEFAULT_PORTS`` 由两个模块共用，不要在别处 import。
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import NoReturn

import httpx
import idna

MAX_URL_LENGTH = 2048

URL_INVALID_REASONS: Mapping[str, str] = {
    "userinfo": "地址不能包含用户名或密码",
    "query": "地址不能包含查询串",
    "fragment": "地址不能包含片段",
    "control_chars": "地址不能包含空白或控制字符",
    "non_ascii": "地址除主机名外只能包含 ASCII 字符",
    "backslash": "地址不能包含反斜杠",
    "percent": "地址不能包含百分号编码",
    "dot_segment": "地址路径不能包含 . 或 .. 段",
    "double_slash": "地址路径不能包含连续斜杠",
    "empty_path": "地址缺少仓库路径",
    "bad_host": "地址的主机名不合法",
    "bad_port": "地址的端口不合法",
    "too_long": "地址过长",
    "empty_name": "无法从地址末段推导仓库名称，请填写名称",
    "path_not_allowed": "绑定地址只能包含协议、主机与端口",
    "unsupported_scheme": "仅支持 HTTP(S)",
}
_URL_INVALID_CODE_MESSAGES: Mapping[str, str] = {
    "repo_unsupported_url": "仅支持 HTTP(S) 仓库地址",
    "invalid_origin": "密钥绑定地址不合法",
}


class UrlValidationError(ValueError):
    """仓库地址或密钥 origin 不合法（400）；``reason`` 是前端映射双语提示用的稳定英文键。"""

    def __init__(self, code: str, reason: str) -> None:
        message = URL_INVALID_REASONS.get(reason) or _URL_INVALID_CODE_MESSAGES.get(code, "地址不合法")
        super().__init__(f"{code}: {message}")
        self.code = code  # "repo_url_invalid" | "repo_unsupported_url" | "invalid_origin"
        self.reason = reason
        self.message = message


# ====================================================================
# URL / origin 规范化（§6.2、§2.1）
# ====================================================================

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_HOST_LENGTH = 253  # 不含 DNS 根的尾点
_MAX_LABEL_LENGTH = 63
# 标签：字母 / 数字 / 连字符，首尾不是连字符，至少 1 个字符（空标签因此不匹配）。
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")


@dataclass(frozen=True)
class NormalizedRepoUrl:
    scheme: str  # http | https
    host: str  # 小写、去尾点；IPv6 写 [地址]；IDN 写 A 标签
    port: int | None  # 默认端口（80 / 443）为 None
    path: str  # 以 / 开头，已去 .git 与尾斜杠
    url: str  # 存储值
    request_url: str  # 请求用（补回 .git）
    origin: str  # scheme://host[:port]，与密钥 origin 同一写法
    name_hint: str  # 路径末段


@dataclass(frozen=True)
class _Parts:
    """校验通过后的组件；``host`` 的 IPv6 写法带方括号。"""

    scheme: str
    host: str
    port: int | None
    path: str


def _fail(reason: str, code: str = "repo_url_invalid") -> NoReturn:
    raise UrlValidationError(code, reason)


def _check_text(raw: str, *, ascii_only: bool = True) -> None:
    """整串先过字符类检查：长度、空白 / 控制字符、非 ASCII、反斜杠、百分号。

    ``ascii_only=False`` 留给主机可以是 IDN 的场合：非 ASCII 只在主机之外的部分拒绝（``_normalize_host`` 负责把
    主机转成 A 标签）。
    """
    if not isinstance(raw, str):
        _fail("control_chars")
    if len(raw) > MAX_URL_LENGTH:
        _fail("too_long")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw):
        _fail("control_chars")
    if ascii_only and any(ord(ch) > 0x7E for ch in raw):
        _fail("non_ascii")
    if "\\" in raw:
        _fail("backslash")
    if "%" in raw:
        _fail("percent")


def _split_scheme(raw: str, *, default_scheme: str | None) -> tuple[str, str, str]:
    """→ (scheme, authority, rest)；rest 是路径部分，以 / ? # 开头或为空。

    ``default_scheme`` 只给 origin 用：没有 http(s) 前缀时按 ``https://`` 解释，
    所以 ``host:8443`` 不会被当成 scheme。仓库地址没有 scheme 或不是 http(s) 时返回空 scheme，
    由调用方归类为不支持（不做归一回填）。
    """
    match = _SCHEME_RE.match(raw)
    scheme_text = match.group(0)[:-1].lower() if match is not None else None
    has_scheme = scheme_text in _DEFAULT_PORTS
    if scheme_text is not None and not has_scheme and default_scheme is not None:
        # origin 省略 scheme 时 host:8443 会被正则当成 scheme：冒号后是端口（或为空）才是主机，否则是别的协议。
        if raw[match.end() :] and not raw[match.end() :].isdigit():
            _fail("unsupported_scheme")
    scheme = scheme_text if has_scheme else default_scheme or ""
    offset = match.end() if has_scheme else 0
    if raw.startswith("//", offset):
        offset += 2
    elif has_scheme:
        # http:host/x、http:/host/x、http:///host/x：浏览器会自动纠正，解析器之间理解不一律 → 拒绝。
        _fail("bad_host")
    end = len(raw)
    for index in range(offset, len(raw)):
        if raw[index] in "/?#":
            end = index
            break
    return scheme, raw[offset:end], raw[end:]


def _parse_port(text: str) -> int | None:
    if not text:
        return None
    if not text.isascii() or not text.isdigit():
        _fail("bad_port")
    value = int(text)
    if not 1 <= value <= 65535:
        _fail("bad_port")
    return value


def _normalize_host(text: str) -> str:
    """域名严格校验与归一：小写、去一个尾点（DNS 根）、非 ASCII 按 IDNA 转成 A 标签，再按点分标签逐个校验。

    httpx 构造请求地址时对 ASCII 主机不做任何标签 / punycode 校验：空标签、超长标签、首尾连字符会直接出站，
    非法 punycode 则在它取 ``url.host`` 时抛 ``UnicodeError``——都在这里按 ``bad_host`` 拦下。IDNA 与 httpx 用的是
    同一个调用（``idna.encode(host.lower())``），这里放行的主机到那里不会再被拒。
    """
    host = text.lower()
    if host.endswith("."):
        host = host[:-1]  # 只认 DNS 根的一个尾点：a.. 仍按空标签拒绝
    try:
        if not host.isascii():
            host = idna.encode(host).decode("ascii")
        for label in host.split("."):
            if label.startswith("xn--"):
                idna.ulabel(label)  # xn-- 后面不是合法 punycode，或解码后不是合法标签 → UnicodeError
    except UnicodeError:  # idna.IDNAError 及 punycode 编解码抛出的其它 UnicodeError
        raise UrlValidationError("repo_url_invalid", "bad_host") from None
    if len(host) > _MAX_HOST_LENGTH or any(
        len(label) > _MAX_LABEL_LENGTH or not _LABEL_RE.match(label) for label in host.split(".")
    ):
        _fail("bad_host")
    return host


def _parse_hostport(authority: str) -> tuple[str, int | None]:
    """``host[:port]`` → 规范化主机与端口；不做默认端口剥除（白名单条目要保留端口）。"""
    if "@" in authority:
        _fail("userinfo")
    port: int | None = None
    if authority.startswith("["):
        close = authority.find("]")
        if close == -1:
            _fail("bad_host")
        tail = authority[close + 1 :]
        if tail:
            if not tail.startswith(":"):
                _fail("bad_host")
            port = _parse_port(tail[1:])
        try:
            address = ipaddress.IPv6Address(authority[1:close])
        except ValueError:
            _fail("bad_host")
        host = f"[{address.compressed}]"
    else:
        host_text = authority
        if ":" in authority:
            host_text, _, port_text = authority.rpartition(":")
            port = _parse_port(port_text)
        host = _normalize_host(host_text)
    return host, port


def _parse_authority(authority: str, scheme: str) -> tuple[str, int | None]:
    host, port = _parse_hostport(authority)
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    return host, port


def _split_path(rest: str) -> str:
    """去掉查询串与片段，返回路径；查询串与片段出现即拒绝。"""
    positions = [index for index in (rest.find("?"), rest.find("#")) if index >= 0]
    cut = min(positions) if positions else len(rest)
    tail = rest[cut:]
    if tail.startswith("#"):
        _fail("fragment")
    if tail.startswith("?"):
        _fail("query")
    return rest[:cut]


def _repo_parts(raw: str) -> _Parts:
    scheme, authority, rest = _split_scheme(raw, default_scheme=None)
    if scheme == "":
        # 没有 scheme（git@host:path、host/path、本地路径）或不是 http(s)：不支持，也不做归一回填。
        # 先过一遍字符检查，首尾空格之类的录入问题按真实原因报。
        _check_text(raw)
        _fail("", "repo_unsupported_url")
    _check_text(raw, ascii_only=False)  # 主机可以是非 ASCII（IDN），其余部分仍只收 ASCII
    _check_text(rest)
    host, port = _parse_authority(authority, scheme)
    path = _split_path(rest).rstrip("/")
    if not path:
        _fail("empty_path")
    segments = path[1:].split("/")
    if any(segment == "" for segment in segments):
        _fail("double_slash")
    if any(segment in (".", "..") for segment in segments):
        _fail("dot_segment")
    # 剥到不再以 .git 结尾为止：x.git.git 与 x 是同一个仓库，规范化才幂等、URL 查重才对得上。
    while path.endswith(".git"):
        path = path[:-4]
        if path.endswith("/"):
            _fail("empty_name")
    return _Parts(scheme, host, port, path)


def _netloc(parts: _Parts) -> str:
    return parts.host if parts.port is None else f"{parts.host}:{parts.port}"


def _build_url(parts: _Parts, path: str) -> httpx.URL:
    """由校验过的组件构造请求 URL（不拼接字符串）；主机字符集之外的畸形输入（如 999.1.1.1）在此被拒。"""
    try:
        return httpx.URL(
            scheme=parts.scheme, host=parts.host.strip("[]"), port=parts.port, path=path
        )
    except (httpx.InvalidURL, UnicodeError):
        _fail("bad_host")


def _validated(raw: str) -> tuple[_Parts, httpx.URL]:
    """规范化并构造请求 URL（``normalize_repo_url`` 与 ``resolve`` 共用）。

    兜底：这两步里残留的 ``UnicodeError``（idna / 编码）一律按主机名不合法处理，不外泄成未捕获异常。
    """
    try:
        parts = _repo_parts(raw)
        return parts, _build_url(parts, f"{parts.path}.git")
    except UnicodeError:
        raise UrlValidationError("repo_url_invalid", "bad_host") from None


def normalize_repo_url(raw: str) -> NormalizedRepoUrl:
    """校验并规范化仓库地址（§6.2）；非法输入抛 ``UrlValidationError``。

    存储值 ``url`` 不含 ``.git``、不带尾斜杠（末段的小写 ``.git`` 后缀全部剥掉：``x.git.git`` 即 ``x``）；
    请求值 ``request_url`` 补回小写 ``.git``。结果是幂等的：``normalize_repo_url(normalize_repo_url(x).url).url`` 不变。
    """
    parts, base = _validated(raw)
    return NormalizedRepoUrl(
        scheme=parts.scheme,
        host=parts.host,
        port=parts.port,
        path=parts.path,
        url=f"{parts.scheme}://{_netloc(parts)}{parts.path}",
        request_url=str(base),
        origin=f"{parts.scheme}://{_netloc(parts)}",
        name_hint=parts.path.rsplit("/", 1)[-1],
    )


def normalize_origin(raw: str) -> str:
    """密钥 origin（§2.1）：``scheme://主机[:端口]``，小写、去尾点、去默认端口；只写主机时按 https 解释。

    非法输入抛 ``ValueError``（``UrlValidationError``，``code = "invalid_origin"``）。
    """
    try:
        scheme, authority, rest = _split_scheme(raw, default_scheme="https")
        _check_text(raw, ascii_only=False)
        _check_text(rest)
        host, port = _parse_authority(authority, scheme)
        if _split_path(rest) not in ("", "/"):
            _fail("path_not_allowed")
        parts = _Parts(scheme, host, port, "")
        _build_url(parts, "/")
    except UrlValidationError as exc:
        # origin 的任何一处不合法都是 invalid_origin；保留 reason 供前端映射双语提示。
        raise UrlValidationError("invalid_origin", exc.reason) from None
    except UnicodeError:
        raise UrlValidationError("invalid_origin", "bad_host") from None
    return f"{scheme}://{_netloc(parts)}"
