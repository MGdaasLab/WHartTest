"""Git Smart HTTP 引用通告（``wharttest_services.git_refs``）：协议解析、出站策略与错误分类。

全部不联网：出站一律 ``httpx.MockTransport``，主机名一律由假解析器应答。pkt-line 夹具是真实录制件
（``tests/fixtures/git_refs/``，见其 README）；边界形态（detached、空仓库、sha256）在测试里按同一线上格式构造。
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import socket
import ssl
import time
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path

import certifi
import httpx
import pytest
from wharttest_services import git_refs, git_url
from wharttest_services.git_refs import (
    Advertisement,
    GitRemoteError,
    NormalizedRepoUrl,
    OutboundPolicy,
    UrlValidationError,
    fetch_commits,
    normalize_origin,
    normalize_repo_url,
    resolve,
)

FIXTURES = Path(__file__).parent / "fixtures" / "git_refs"
PUBLIC = "93.184.216.34"
POLICY = OutboundPolicy()  # 测试一律显式传策略，不读环境变量
ADV = git_refs.ADVERTISEMENT_CONTENT_TYPE
RESULT = git_refs.RESULT_CONTENT_TYPE


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def pkt(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode("ascii") + payload


def oid(ch: str, width: int = 40) -> str:
    return ch * width


def v0(*lines: bytes, service: bool = True) -> bytes:
    """v0 通告：[# service 行 → flush →] 引用行 → flush。"""
    head = pkt(b"# service=git-upload-pack\n") + b"0000" if service else b""
    return head + b"".join(pkt(line) for line in lines) + b"0000"


def v2_info(*caps: bytes, fmt: bytes = b"sha1") -> bytes:
    """v2 能力通告（线上格式：# service 行 → flush → version 2 → 能力行 → flush）。"""
    lines = [b"version 2\n", b"ls-refs=unborn\n", b"fetch=shallow filter\n", b"object-format=" + fmt + b"\n", *caps]
    return pkt(b"# service=git-upload-pack\n") + b"0000" + b"".join(pkt(line) for line in lines) + b"0000"


def ls_refs(*rows: bytes) -> bytes:
    """ls-refs 回包：每行 ``<oid> <ref> [属性…]`` → flush。"""
    return b"".join(pkt(row + b"\n") for row in rows) + b"0000"


def drop_head(body: bytes) -> bytes:
    """从录制件里整行去掉 HEAD（保留其余行的原始字节）。"""
    out, pos = b"", 0
    while pos < len(body):
        length = int(body[pos : pos + 4], 16)
        if length == 0:
            out += b"0000"
            pos += 4
            continue
        if b" HEAD" not in body[pos + 4 : pos + length]:
            out += body[pos : pos + length]
        pos += length
    return out


def advertisement(body: bytes) -> httpx.Response:
    return httpx.Response(200, headers={"Content-Type": ADV}, content=body)


def result(body: bytes) -> httpx.Response:
    return httpx.Response(200, headers={"Content-Type": RESULT}, content=body)


class FakeGit:
    """按 Smart HTTP 路由应答的假服务端，并记录每个请求供断言。

    ``ls_refs`` 是三条 ref-prefix 那次 POST 的回包，``ls_refs_head_only`` 是只带 ``ref-prefix HEAD`` 的回包。
    没给 v2 通告时按 v0 回退应答。
    """

    def __init__(
        self,
        *,
        v2_advertisement: bytes | httpx.Response | None = None,
        ls_refs: bytes | httpx.Response = b"0000",
        ls_refs_head_only: bytes | httpx.Response = b"0000",
        v0_advertisement: bytes | httpx.Response | None = None,
    ) -> None:
        self.v2_advertisement = v2_advertisement
        self.ls_refs = ls_refs
        self.ls_refs_head_only = ls_refs_head_only
        self.v0_advertisement = v0_advertisement
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/info/refs"):
            wants_v2 = request.headers.get("git-protocol") == "version=2"
            if wants_v2 and self.v2_advertisement is not None:
                return send(self.v2_advertisement)
            return send(self.v0_advertisement if self.v0_advertisement is not None else b"")
        assert request.url.path.endswith("/git-upload-pack")
        if b"ref-prefix HEAD\n" in request.content and b"ref-prefix refs/heads/" not in request.content:
            return send(self.ls_refs_head_only, advertisement=False)
        return send(self.ls_refs, advertisement=False)


def send(body: bytes | httpx.Response, *, advertisement: bool = True) -> httpx.Response:
    """回包可以是现成的 Response（自定义流、异常状态），也可以是响应体字节。"""
    if isinstance(body, httpx.Response):
        return body
    return httpx.Response(200, headers={"Content-Type": ADV if advertisement else RESULT}, content=body)


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """假解析器：登记过的主机名返回给定地址（多地址原样返回），没登记的解析失败。IP 字面量不经过这里。"""
    table: dict[str, list[str]] = {"github.com": [PUBLIC], "gitea.com": [PUBLIC], "gitlab.com": [PUBLIC]}

    def getaddrinfo(host: str, port: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0):
        addresses = table.get(host)
        if not addresses:
            raise socket.gaierror(socket.EAI_NONAME, f"unknown host: {host}")
        infos = []
        for text in addresses:
            address = ipaddress.ip_address(text)
            sockaddr = (text, port) if address.version == 4 else (text, port, 0, 0)
            infos.append((socket.AF_INET6 if address.version == 6 else socket.AF_INET, socket.SOCK_STREAM, 6, "", sockaddr))
        return infos

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return table


def run(url: str, fake: FakeGit | Callable[[httpx.Request], httpx.Response], *, policy: OutboundPolicy | None = POLICY, **kwargs: object) -> Advertisement:
    return resolve(url, policy=policy, transport=httpx.MockTransport(fake), **kwargs)  # type: ignore[arg-type]


def fails(url: str, fake: FakeGit | Callable[[httpx.Request], httpx.Response], **kwargs: object) -> GitRemoteError:
    with pytest.raises(GitRemoteError) as excinfo:
        run(url, fake, **kwargs)
    return excinfo.value


# --------------------------------------------------------------------
# v2：一次 GET 探测 + 一次 POST ls-refs
# --------------------------------------------------------------------

GITHUB_V2 = dict(
    v2_advertisement=fixture("github-v2-info-refs.bin"),
    ls_refs=fixture("github-v2-ls-refs.bin"),
    ls_refs_head_only=fixture("github-v2-ls-refs-head.bin"),
    v0_advertisement=fixture("github-v0-info-refs.bin"),
)
MASTER = "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"


def test_v2_single_post_with_three_prefixes_returns_advertisement() -> None:
    fake = FakeGit(**GITHUB_V2)
    adv = run("https://github.com/octocat/Hello-World", fake)

    assert adv.default_branch == "master"
    assert adv.head == ("HEAD", MASTER)
    assert adv.object_format == "sha1"
    assert adv.branch_names() == ["master", "octocat-patch-1", "test"]
    assert adv.tag_names() == []
    assert adv.resolve("master") == ("refs/heads/master", MASTER)
    assert adv.resolve("refs/heads/master") == ("refs/heads/master", MASTER)
    assert adv.resolve("nope") is None
    assert adv.resolve("") is None

    assert [(r.method, r.url.path) for r in fake.requests] == [
        ("GET", "/octocat/Hello-World.git/info/refs"),
        ("POST", "/octocat/Hello-World.git/git-upload-pack"),
    ]
    first, second = fake.requests
    assert first.url.params["service"] == "git-upload-pack"
    assert first.headers["git-protocol"] == "version=2"  # 通告首包之后出现 version 2 即判定支持 v2
    assert second.headers["git-protocol"] == "version=2"  # POST 必须带 Git-Protocol
    assert second.headers["content-type"] == "application/x-git-upload-pack-request"
    assert second.headers["accept"] == RESULT
    assert second.content == git_refs.LS_REFS_BODY
    assert second.content == (
        b"0014command=ls-refs\n00010009peel\n000csymrefs\n001bref-prefix refs/heads/\n"
        b"001aref-prefix refs/tags/\n0014ref-prefix HEAD\n0000"
    )
    assert {r.headers["accept-encoding"] for r in fake.requests} == {"identity"}
    assert fake.requests[0].headers["user-agent"] == git_refs.USER_AGENT
    assert "authorization" not in fake.requests[1].headers


def test_v2_head_missing_in_first_post_triggers_head_only_post() -> None:
    fake = FakeGit(**{**GITHUB_V2, "ls_refs": drop_head(fixture("github-v2-ls-refs.bin"))})
    adv = run("https://github.com/octocat/Hello-World", fake)

    assert adv.head == ("HEAD", MASTER)  # 来自只带 ref-prefix HEAD 的那次 POST
    assert adv.default_branch == "master"
    assert sorted(adv.refs) == ["refs/heads/master", "refs/heads/octocat-patch-1", "refs/heads/test"]
    assert [r.method for r in fake.requests] == ["GET", "POST", "POST"]
    assert fake.requests[2].content == git_refs.LS_REFS_HEAD_BODY
    assert fake.requests[2].content == b"0014command=ls-refs\n00010009peel\n000csymrefs\n0014ref-prefix HEAD\n0000"
    assert fake.requests[2].headers["git-protocol"] == "version=2"


def test_v2_empty_repository_has_no_head_and_no_default_branch() -> None:
    fake = FakeGit(v2_advertisement=fixture("github-v2-info-refs.bin"))
    adv = run("https://github.com/octocat/Empty", fake)

    assert adv.head is None
    assert adv.default_branch is None
    assert dict(adv.refs) == {}
    assert [r.method for r in fake.requests] == ["GET", "POST", "POST"]


GITLAB_BRANCHES = [
    "#1404-scawood-duomerge-links",
    "#17126-saved-views-backend-poc",
    "master",
]
GITLAB_TAG = "11-10-0cfa69752d8-0d9531c80-ee"


@pytest.mark.parametrize(
    ("info", "ls", "default", "branches", "tags"),
    [
        ("gitea-v2-info-refs.bin", "gitea-v2-ls-refs.bin", "master", ["master"], []),
        ("gitlab-v2-info-refs.bin", "gitlab-v2-ls-refs.bin", "master", GITLAB_BRANCHES, [GITLAB_TAG]),
    ],
)
def test_v2_recorded_advertisements_from_gitea_and_gitlab(
    info: str, ls: str, default: str, branches: list[str], tags: list[str]
) -> None:
    fake = FakeGit(v2_advertisement=fixture(info), ls_refs=fixture(ls))
    adv = run("https://github.com/group/repo", fake)

    assert adv.default_branch == default
    assert adv.head == ("HEAD", adv.refs["refs/heads/master"])
    assert adv.branch_names() == branches  # 含 # 的分支名按位置切，不被当成注释
    assert adv.tag_names() == tags
    assert [r.method for r in fake.requests] == ["GET", "POST"]  # HEAD 随带三条前缀返回


def test_v2_peeled_tag_resolves_to_commit_not_tag_object() -> None:
    fake = FakeGit(v2_advertisement=fixture("gitlab-v2-info-refs.bin"), ls_refs=fixture("gitlab-v2-ls-refs.bin"))
    adv = run("https://github.com/group/repo", fake)

    assert adv.refs[f"refs/tags/{GITLAB_TAG}"] == "6a2e9e4ef89c4eb13f2eed4f9e973e1c99a59389"  # 标签对象
    assert adv.refs[f"refs/tags/{GITLAB_TAG}^{{}}"] == "0cfa69752d82b8e134bdb8e473c185bdae26ccc2"
    assert adv.resolve(GITLAB_TAG) == (f"refs/tags/{GITLAB_TAG}", "0cfa69752d82b8e134bdb8e473c185bdae26ccc2")


def test_v2_detached_head_keeps_sha_without_default_branch() -> None:
    fake = FakeGit(
        v2_advertisement=v2_info(),
        ls_refs=ls_refs(f"{oid('7')} HEAD".encode(), f"{oid('a')} refs/heads/x".encode()),
    )
    adv = run("https://github.com/group/repo", fake)

    assert adv.default_branch is None
    assert adv.head == ("HEAD", oid("7"))


def test_v2_sha256_advertisement_accepts_64_char_oids() -> None:
    fake = FakeGit(
        v2_advertisement=v2_info(fmt=b"sha256"),
        ls_refs=ls_refs(
            f"{oid('a', 64)} HEAD symref-target:refs/heads/main".encode(),
            f"{oid('b', 64)} refs/heads/main".encode(),
            f"{oid('c', 64)} refs/tags/v1 peeled:{oid('d', 64)}".encode(),
        ),
    )
    adv = run("https://github.com/group/repo", fake)

    assert adv.object_format == "sha256"
    assert adv.default_branch == "main"
    assert adv.resolve("main") == ("refs/heads/main", oid("b", 64))
    assert adv.resolve("v1") == ("refs/tags/v1", oid("d", 64))


def test_v2_object_format_mismatch_with_oid_width_is_protocol_error() -> None:
    fake = FakeGit(v2_advertisement=v2_info(fmt=b"sha256"), ls_refs=ls_refs(f"{oid('a')} refs/heads/x".encode()))
    assert fails("https://github.com/group/repo", fake).code == "remote_protocol_error"


def test_v2_refs_outside_prefixes_are_ignored_and_unknown_attributes_tolerated() -> None:
    fake = FakeGit(
        v2_advertisement=v2_info(),
        ls_refs=ls_refs(
            f"{oid('7')} HEAD symref-target:refs/heads/main future-attr:1".encode(),
            f"{oid('a')} refs/heads/main".encode(),
            f"{oid('b')} refs/pull/1/head".encode(),
            f"{oid('c')} refs/merge-requests/1/head".encode(),
        ),
    )
    adv = run("https://github.com/group/repo", fake)

    assert dict(adv.refs) == {"refs/heads/main": oid("a")}
    assert adv.default_branch == "main"


def test_v2_head_only_post_failure_is_reported_not_swallowed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return advertisement(fixture("github-v2-info-refs.bin"))
        if b"ref-prefix HEAD\n" in request.content and b"ref-prefix refs/heads/" not in request.content:
            return httpx.Response(403)
        return result(b"0000")

    assert fails("https://github.com/group/repo", handler).code == "remote_forbidden"


# --------------------------------------------------------------------
# v0 回退
# --------------------------------------------------------------------


def test_v0_fallback_resends_get_without_git_protocol_and_never_posts() -> None:
    fake = FakeGit(v0_advertisement=fixture("github-v0-info-refs.bin"))
    adv = run("https://github.com/octocat/Hello-World", fake)

    assert adv.default_branch == "master"  # 能力串 symref=HEAD:refs/heads/master
    assert adv.head == ("HEAD", MASTER)
    assert adv.branch_names() == ["master", "octocat-patch-1", "test"]
    assert all(not name.startswith("refs/pull/") for name in adv.refs)  # 只收 refs/heads/* 与 refs/tags/*
    assert [r.method for r in fake.requests] == ["GET", "GET"]
    assert fake.requests[0].headers["git-protocol"] == "version=2"
    assert "git-protocol" not in fake.requests[1].headers


def test_v0_annotated_tag_uses_following_peeled_line() -> None:
    fake = FakeGit(v0_advertisement=fixture("gitgit-v0-info-refs.bin"))
    adv = run("https://github.com/git/git", fake)

    assert adv.refs["refs/tags/gitgui-0.10.0"] == "d5aef6e4d58cfe1549adef5b436f3ace984e8c86"
    assert adv.refs["refs/tags/gitgui-0.10.0^{}"] == "3d654be48f65545c4d3e35f5d3bbed5489820930"
    assert adv.resolve("gitgui-0.10.0") == ("refs/tags/gitgui-0.10.0", "3d654be48f65545c4d3e35f5d3bbed5489820930")
    assert adv.tag_names() == ["gitgui-0.10.0"]
    assert adv.default_branch == "master"


def test_v0_lightweight_tag_resolves_to_its_own_oid() -> None:
    fake = FakeGit(
        v0_advertisement=v0(
            f"{oid('a')} HEAD\0symref=HEAD:refs/heads/main\n".encode(),
            f"{oid('a')} refs/heads/main\n".encode(),
            f"{oid('d')} refs/tags/v1\n".encode(),
        )
    )
    adv = run("https://github.com/group/repo", fake)
    assert adv.resolve("v1") == ("refs/tags/v1", oid("d"))
    assert adv.resolve("main") == ("refs/heads/main", oid("a"))


def test_default_branch_is_reported_even_when_its_ref_is_not_advertised() -> None:
    """HEAD 的 symref 目标不一定在通告里：default_branch 照实给出，取 SHA 必须走 resolve()。"""
    fake = FakeGit(v0_advertisement=v0(f"{oid('a')} HEAD\0symref=HEAD:refs/heads/main\n".encode()))
    adv = run("https://github.com/group/repo", fake)
    assert adv.default_branch == "main"
    assert adv.resolve("main") is None


def test_same_name_branch_and_tag_resolve_to_branch() -> None:
    fake = FakeGit(
        v2_advertisement=v2_info(),
        ls_refs=ls_refs(f"{oid('a')} refs/heads/x".encode(), f"{oid('d')} refs/tags/x".encode()),
    )
    adv = run("https://github.com/group/repo", fake)
    assert adv.resolve("x") == ("refs/heads/x", oid("a"))
    assert adv.resolve("refs/tags/x") == ("refs/tags/x", oid("d"))


def test_v0_detached_head_has_sha_but_no_default_branch() -> None:
    fake = FakeGit(
        v0_advertisement=v0(f"{oid('7')} HEAD\0multi_ack object-format=sha1\n".encode(), f"{oid('a')} refs/heads/x\n".encode())
    )
    adv = run("https://github.com/group/repo", fake)
    assert adv.default_branch is None
    assert adv.head == ("HEAD", oid("7"))


def test_v0_head_symref_to_non_branch_gives_no_default_branch() -> None:
    fake = FakeGit(
        v0_advertisement=v0(f"{oid('7')} HEAD\0symref=HEAD:refs/tags/v1\n".encode(), f"{oid('a')} refs/tags/v1\n".encode())
    )
    adv = run("https://github.com/group/repo", fake)
    assert adv.default_branch is None
    assert adv.head == ("HEAD", oid("7"))


def test_v0_empty_repository_advertisement() -> None:
    zero = "0" * 40
    fake = FakeGit(
        v0_advertisement=v0(f"{zero} capabilities^{{}}\0multi_ack object-format=sha1\n".encode(), service=False)
    )
    adv = run("https://github.com/group/repo", fake)
    assert adv.head is None
    assert adv.default_branch is None
    assert dict(adv.refs) == {}


def test_v0_sha256_advertisement() -> None:
    fake = FakeGit(
        v0_advertisement=v0(
            f"{oid('7', 64)} HEAD\0object-format=sha256 symref=HEAD:refs/heads/main\n".encode(),
            f"{oid('a', 64)} refs/heads/main\n".encode(),
        )
    )
    adv = run("https://github.com/group/repo", fake)
    assert adv.object_format == "sha256"
    assert adv.default_branch == "main"
    assert adv.resolve("main") == ("refs/heads/main", oid("a", 64))


# --------------------------------------------------------------------
# pkt-line 健壮性
# --------------------------------------------------------------------

NOW = time.monotonic


def test_pkt_line_markers_flush_delim_and_response_end() -> None:
    body = pkt(b"peel\n") + b"0001" + pkt(b"symrefs\n") + b"0002"
    assert list(git_refs._pkt_lines(body, NOW() + 5)) == [
        (git_refs.PKT_DATA, b"peel\n"),
        (git_refs.PKT_DELIM, b""),
        (git_refs.PKT_DATA, b"symrefs\n"),
        (git_refs.PKT_END, b""),
    ]


def test_v2_advertisement_tolerates_delim_and_response_end_markers() -> None:
    info = (
        pkt(b"# service=git-upload-pack\n") + b"0000" + pkt(b"version 2\n") + b"0001"
        + pkt(b"ls-refs=unborn\n") + b"0002"
    )
    fake = FakeGit(v2_advertisement=info, ls_refs=ls_refs(f"{oid('a')} refs/heads/main".encode()))
    assert run("https://github.com/group/repo", fake).branch_names() == ["main"]


@pytest.mark.parametrize(
    "body",
    [
        b"version 2\n",  # 首包不是 pkt-line
        b"zzzzversion 2\n",  # 长度非十六进制
        b"0003x",  # 长度 3：负载为负
        b"0006a",  # 负载被截断
        b"0010abc",
        b"00",  # 不足 4 字节
        b"001FAAAAAAAAAAA",  # 长度只认小写十六进制
        b"0010version 2",  # 截断在流尾
        b"0012version 2\nz",  # 长度声称的负载比实际多 2 字节
    ],
)
def test_malformed_pkt_lines_are_protocol_errors(body: bytes) -> None:
    fake = FakeGit(v2_advertisement=body)
    assert fails("https://github.com/group/repo", fake).code == "remote_protocol_error"
    assert len(fake.requests) == 1


def test_dumb_http_plain_text_is_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, content=f"{oid('a')}\tHEAD\n".encode())

    assert fails("https://github.com/group/repo", handler).code == "remote_protocol_error"


def test_content_type_parameters_and_case_are_tolerated() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return httpx.Response(
                200, headers={"Content-Type": "Application/X-Git-Upload-Pack-Advertisement; charset=utf-8"},
                content=fixture("github-v0-info-refs.bin"),
            )
        raise AssertionError("v0 回退不需要 POST")

    assert run("https://github.com/octocat/Hello-World", handler).default_branch == "master"


def test_post_content_type_must_be_upload_pack_result() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return advertisement(fixture("github-v2-info-refs.bin"))
        return advertisement(fixture("github-v2-ls-refs.bin"))

    assert fails("https://github.com/group/repo", handler).code == "remote_protocol_error"


def test_server_error_pkt_line_is_protocol_error() -> None:
    body = pkt(b"ERR access denied or no such repository\n") + b"0000"
    assert fails("https://github.com/group/repo", FakeGit(v0_advertisement=body)).code == "remote_protocol_error"


@pytest.mark.parametrize(
    "refname",
    [
        "refs/heads/has space",  # 空格会被当成属性分隔：这里直接构造负载
        "refs/heads/a~b",
        "refs/heads/a:b",
        "refs/heads/a?b",
        "refs/heads/a*b",
        "refs/heads/a[b",
        "refs/heads/a\\b",
        "refs/heads/a..b",
        "refs/heads/a@{b",
        "refs/heads/a.lock",
        "refs/heads/.hidden",
        "refs/heads/a/",
        "refs/heads/a//b",
        "refs/heads/a\x01b",
        "refs/heads/a\x7fb",
    ],
)
def test_invalid_ref_names_from_remote_are_rejected(refname: str) -> None:
    line = f"{oid('a')} {refname}\n".encode()
    fake = FakeGit(v0_advertisement=v0(f"{oid('7')} HEAD\0symref=HEAD:refs/heads/main\n".encode(), line))
    assert fails("https://github.com/group/repo", fake).code == "remote_protocol_error"


def test_remote_strings_are_validated_not_trusted() -> None:
    """远端给的 oid、symref 目标一律先校验：畸形值不进 refs / default_branch。"""
    bad_oid = FakeGit(v0_advertisement=v0(b"ZZZZ HEAD\0symref=HEAD:refs/heads/main\n"))
    assert fails("https://github.com/group/repo", bad_oid).code == "remote_protocol_error"
    zero_oid = FakeGit(v0_advertisement=v0(f"{'0' * 40} refs/heads/x\n".encode()))
    assert fails("https://github.com/group/repo", zero_oid).code == "remote_protocol_error"
    bad_target = FakeGit(v0_advertisement=v0(f"{oid('7')} HEAD\0symref=HEAD:..\\x\n".encode()))
    assert fails("https://github.com/group/repo", bad_target).code == "remote_protocol_error"
    upper_oid = FakeGit(v0_advertisement=v0(f"{'A' * 40} refs/heads/x\n".encode()))
    assert fails("https://github.com/group/repo", upper_oid).code == "remote_protocol_error"
    mixed_width = FakeGit(
        v0_advertisement=v0(f"{oid('7', 64)} HEAD\0object-format=sha256\n".encode(), f"{oid('a')} refs/heads/x\n".encode())
    )
    assert fails("https://github.com/group/repo", mixed_width).code == "remote_protocol_error"
    duplicate = FakeGit(
        v0_advertisement=v0(f"{oid('a')} refs/heads/x\n".encode(), f"{oid('b')} refs/heads/x\n".encode())
    )
    assert fails("https://github.com/group/repo", duplicate).code == "remote_protocol_error"


# --------------------------------------------------------------------
# 体积 / 条数上限与截止时间
# --------------------------------------------------------------------


class Endless(httpx.SyncByteStream):
    """按给定节奏无限吐字节的响应流；记录吐了几块、是否被关闭。"""

    def __init__(self, chunk: bytes, delay: float = 0.0) -> None:
        self.chunk, self.delay, self.yields, self.closed = chunk, delay, 0, False

    def __iter__(self) -> Iterator[bytes]:
        while not self.closed:
            if self.delay:
                time.sleep(self.delay)
            self.yields += 1
            yield self.chunk

    def close(self) -> None:
        self.closed = True


def test_response_size_limit_disconnects_at_16_mib() -> None:
    stream = Endless(b"x" * (1024 * 1024))
    fake = FakeGit(v2_advertisement=httpx.Response(200, headers={"Content-Type": ADV}, stream=stream))

    assert fails("https://github.com/group/repo", fake).code == "remote_too_large"
    assert stream.yields == git_refs.MAX_RESPONSE_BYTES // (1024 * 1024) + 1
    assert stream.closed


def test_ref_count_limit_counts_heads_and_tags_but_not_peeled_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "MAX_REFS", 3)
    head = f"{oid('7')} HEAD\0symref=HEAD:refs/heads/main\n".encode()
    tags = [line for index, ch in enumerate("abc") for line in (
        f"{oid(ch)} refs/tags/v{index}\n".encode(), f"{oid('1')} refs/tags/v{index}^{{}}\n".encode()
    )]
    within = v0(head, f"{oid('a')} refs/heads/main\n".encode(), *tags[:4])
    assert sorted(run("https://github.com/group/repo", FakeGit(v0_advertisement=within)).tag_names()) == ["v0", "v1"]

    over = v0(head, f"{oid('a')} refs/heads/main\n".encode(), *tags)
    assert fails("https://github.com/group/repo", FakeGit(v0_advertisement=over)).code == "remote_too_large"


def test_ref_count_limit_ignores_refs_outside_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "MAX_REFS", 1)
    lines = [f"{oid('a')} refs/pull/{index}/head\n".encode() for index in range(5)]
    fake = FakeGit(v0_advertisement=v0(f"{oid('7')} HEAD\0symref=HEAD:refs/heads/main\n".encode(), f"{oid('b')} refs/heads/main\n".encode(), *lines))
    assert run("https://github.com/group/repo", fake).branch_names() == ["main"]


def test_deadline_disconnects_when_peer_trickles_bytes() -> None:
    """对端每隔一会吐 1 字节、永不结束：绝对截止时间一到就断开并归类不可达（不真等 20 秒）。"""
    stream = Endless(b"x", delay=0.02)
    fake = FakeGit(v2_advertisement=httpx.Response(200, headers={"Content-Type": ADV}, stream=stream))

    started = time.perf_counter()
    error = fails("https://github.com/group/repo", fake, deadline=time.monotonic() + 0.3)
    assert error.code == "remote_unreachable"
    assert time.perf_counter() - started < 3
    assert 2 <= stream.yields <= 100
    assert stream.closed


def test_deadline_already_passed_never_calls_transport() -> None:
    fake = FakeGit(**GITHUB_V2)
    assert fails("https://github.com/octocat/Hello-World", fake, deadline=time.monotonic() - 1).code == "remote_unreachable"
    assert fake.requests == []


# --------------------------------------------------------------------
# 重定向
# --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("https://user:secret-token@git.example.com/login?token=abc&next=%2Fx#frag", "https://git.example.com/login?token=***&next=***"),
        ("/login?redirect_to=repo", "https://github.com/login?redirect_to=***"),
        ("", ""),
        ("http://[::bad", "***"),
    ],
)
def test_redirect_is_rejected_and_location_sanitized(location: str, expected: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": location} if location else {}, content=b"")

    error = fails("https://github.com/octocat/Hello-World", handler, username="alice", secret="pw")
    assert error.code == "remote_redirect_rejected"
    assert error.data == {"location": expected}
    assert error.message == git_refs.GIT_REMOTE_MESSAGES["remote_redirect_rejected"]


def test_redirect_on_post_is_rejected_and_not_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return advertisement(fixture("github-v2-info-refs.bin"))
        return httpx.Response(307, headers={"Location": "https://evil.example.net/upload"}, content=b"")

    with pytest.raises(GitRemoteError) as excinfo:
        run("https://github.com/octocat/Hello-World", handler, secret="tok")
    assert excinfo.value.code == "remote_redirect_rejected"
    assert excinfo.value.data["location"] == "https://evil.example.net/upload"


@pytest.mark.parametrize(
    "location",
    ["javascript:alert(1)", "data:text/html,1", "mailto:a@b", "https://xn--vil-qqaa.example/p?a=1"],
)
def test_redirect_to_an_unparseable_location_is_rejected_not_unreachable(location: str) -> None:
    """httpx 不跟随重定向也会解析 Location：畸形目标（非 http(s) scheme → ``InvalidURL``；非法 punycode 主机 →
    idna 的 ``UnicodeError``）同样归「拒绝重定向」、只给掩码，只发了这一跳。漏成 ``remote_protocol_error`` /
    ``remote_unreachable`` 的话，后者还会让服务层把这个 (origin, 密钥) 组合冷却 60 秒。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"Location": location}, content=b"")

    error = fails("https://github.com/octocat/Hello-World", handler, username="alice", secret="pw")
    assert (error.code, error.data) == ("remote_redirect_rejected", {"location": "***"})
    assert "alice" not in error.message and "pw" not in error.message
    assert len(calls) == 1


# --------------------------------------------------------------------
# 出站策略：黑名单、白名单、回环开关
# --------------------------------------------------------------------


def not_found(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404, content=b"")


BLOCKED_HOSTS = [
    "127.0.0.1",
    "127.255.255.254",
    "[::1]",
    "0.0.0.0",
    "0.1.2.3",
    "[::]",
    "169.254.169.254",
    "169.254.0.1",
    "[fe80::1]",
    "[febf::1]",
    "100.100.100.200",
    "[fd00:ec2::254]",
    "224.0.0.1",
    "239.255.255.255",
    "[ff02::1]",
    "240.0.0.1",
    "255.255.255.255",
    "[::ffff:127.0.0.1]",
    "[::ffff:169.254.169.254]",
]
ALLOWED_HOSTS = [
    "10.0.0.5",
    "172.16.0.1",
    "192.168.1.1",
    "[fc00::1]",
    "[fd12:3456::1]",
    "100.64.0.1",
    "100.127.255.254",
    "8.8.8.8",
    "[2001:db8::1]",
    "[2606:4700::1111]",
    "[::ffff:8.8.8.8]",
]


@pytest.mark.parametrize("host", BLOCKED_HOSTS)
def test_blocked_host_literals_never_reach_transport(host: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return not_found(request)

    assert fails(f"http://{host}/x", handler).code == "remote_host_blocked"
    assert calls == []


@pytest.mark.parametrize("host", ALLOWED_HOSTS)
def test_private_cgnat_and_public_addresses_are_allowed(host: str) -> None:
    assert fails(f"http://{host}/x", not_found).code == "remote_not_found"


def test_loopback_switch_only_releases_loopback() -> None:
    policy = OutboundPolicy(allow_loopback=True)

    for host in ("127.0.0.1", "[::1]", "[::ffff:127.0.0.1]"):
        assert fails(f"http://{host}/x", not_found, policy=policy).code == "remote_not_found"
    for host in ("0.0.0.0", "169.254.169.254", "[::ffff:169.254.169.254]"):
        assert fails(f"http://{host}/x", not_found, policy=policy).code == "remote_host_blocked"


def test_multi_address_host_with_any_blocked_address_is_blocked(fake_dns: dict[str, list[str]]) -> None:
    fake_dns["multi.example.com"] = [PUBLIC, "127.0.0.1"]
    assert fails("https://multi.example.com/x", not_found).code == "remote_host_blocked"
    fake_dns["multi.example.com"] = [PUBLIC, "10.0.0.1", "2001:db8::2"]
    assert fails("https://multi.example.com/x", not_found).code == "remote_not_found"


def test_nonstandard_numeric_hosts_are_judged_by_resolved_address(fake_dns: dict[str, list[str]]) -> None:
    fake_dns["127.1"] = ["127.0.0.1"]
    assert fails("http://127.1/x", not_found).code == "remote_host_blocked"
    fake_dns["0x7f.1"] = ["127.0.0.1"]
    assert fails("http://0x7f.1/x", not_found).code == "remote_host_blocked"


def test_dns_failure_is_unreachable_and_never_reaches_transport() -> None:
    assert fails("https://nx.example/x", not_found).code == "remote_unreachable"


def test_allowlist_permits_only_listed_hosts_without_resolving_others(fake_dns: dict[str, list[str]]) -> None:
    policy = OutboundPolicy(allowed_hosts=frozenset({"git.example.com"}))
    fake_dns["git.example.com"] = [PUBLIC]

    assert fails("https://git.example.com/x", not_found, policy=policy).code == "remote_not_found"
    assert fails("https://git.example.com:8443/x", not_found, policy=policy).code == "remote_not_found"
    assert fails("https://other.example.com/x", not_found, policy=policy).code == "remote_host_blocked"


def test_allowlist_entry_with_port_matches_only_that_port(fake_dns: dict[str, list[str]]) -> None:
    policy = OutboundPolicy(allowed_hosts=frozenset({"git.example.com:443", "[::1]:8080"}))
    fake_dns["git.example.com"] = [PUBLIC]

    assert fails("https://git.example.com/x", not_found, policy=policy).code == "remote_not_found"
    assert fails("http://git.example.com/x", not_found, policy=policy).code == "remote_host_blocked"
    assert fails("https://git.example.com:8443/x", not_found, policy=policy).code == "remote_host_blocked"
    assert fails("http://[::1]:8080/x", not_found, policy=policy).code == "remote_host_blocked"  # 清单解不开回环


def test_blacklist_wins_over_allowlist() -> None:
    policy = OutboundPolicy(allowed_hosts=frozenset({"127.0.0.1", "169.254.169.254", "[::1]"}))
    for host in ("127.0.0.1", "169.254.169.254", "[::1]", "100.100.100.200"):
        assert fails(f"http://{host}/x", not_found, policy=policy).code == "remote_host_blocked"


def test_policy_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", " Git.Example.COM. , git.example.com:8443, ,bad entry,http://x,under_score,host:abc,host:0,host:65536,[::1]:8080,host/path,u:p@h,")
    monkeypatch.setenv("WHARTTEST_GIT_ALLOW_LOOPBACK", "1")
    monkeypatch.setenv("WHARTTEST_GIT_CA_FILE", " C:/certs/ca.pem ")
    policy = OutboundPolicy.from_env()
    assert policy.allowed_hosts == frozenset({"git.example.com", "git.example.com:8443", "[::1]:8080"})
    assert policy.allowlist_invalid is False  # 部分非法：保留合法条目
    assert policy.allow_loopback is True
    assert policy.ca_file == "C:/certs/ca.pem"

    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", "  ")
    monkeypatch.delenv("WHARTTEST_GIT_CA_FILE", raising=False)
    for raw, expected in (("1", True), ("true", True), ("YES", True), (" on ", True), ("0", False), ("", False), ("no", False)):
        monkeypatch.setenv("WHARTTEST_GIT_ALLOW_LOOPBACK", raw)
        policy = OutboundPolicy.from_env()
        assert (policy.allowed_hosts, policy.allowlist_invalid, policy.allow_loopback, policy.ca_file) == (
            frozenset(), False, expected, None,
        )


def ok(request: httpx.Request) -> httpx.Response:
    """info/refs 一律回一份合法 v0 通告：让 resolve 走完，便于只断言请求侧细节。"""
    return advertisement(fixture("gitea-v0-info-refs.bin"))


def test_default_policy_is_read_from_env_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "_default_policy", None)
    transport = httpx.MockTransport(ok)

    monkeypatch.setenv("WHARTTEST_GIT_ALLOW_LOOPBACK", "1")
    resolve("http://127.0.0.1/x", policy=None, transport=transport)  # 首次使用时读环境变量并缓存
    monkeypatch.setenv("WHARTTEST_GIT_ALLOW_LOOPBACK", "0")
    resolve("http://127.0.0.1/x", policy=None, transport=transport)  # 已缓存：仍然放行回环


def test_default_policy_env_is_honoured_on_first_use(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "_default_policy", None)
    monkeypatch.setenv("WHARTTEST_GIT_ALLOW_LOOPBACK", "0")
    with pytest.raises(GitRemoteError) as excinfo:
        resolve("http://127.0.0.1/x", policy=None, transport=httpx.MockTransport(ok))
    assert excinfo.value.code == "remote_host_blocked"


def test_explicit_policy_wins_over_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "_default_policy", OutboundPolicy(allow_loopback=True))
    assert fails("http://127.0.0.1/x", not_found, policy=POLICY).code == "remote_host_blocked"


# --------------------------------------------------------------------
# 白名单设置了但没有合法条目：全部拒绝，不退化成不限制主机
# --------------------------------------------------------------------

HOST_BLOCKED_REASON = {"reason": "allowlist_invalid"}

# 设置了却没有一个合法条目的取值：全是非法主机，或只有分隔符。
NO_VALID_ENTRY = [
    "under_score",
    "http://git.example.com",
    "bad entry",
    "git.example.com:0",
    "git.example.com:65536",
    "git.example.com/path",
    "u:p@git.example.com",
    "[::1",
    "under_score,http://x,bad entry,git.example.com:65536,u:p@h",
    ",,,",
    " , , , ",
]


@pytest.mark.parametrize("raw", NO_VALID_ENTRY)
def test_allowlist_with_no_valid_entry_blocks_every_host(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    """清单清洗后为空不等于未设置：设置了但没有合法条目时，任何主机都不出站。"""
    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", raw)
    policy = OutboundPolicy.from_env()
    assert (policy.allowed_hosts, policy.allowlist_invalid) == (frozenset(), True)

    fake = FakeGit(**GITHUB_V2)  # 出得去就会成功：这里必须一步都不出
    for url in ("https://github.com/octocat/Hello-World", "http://10.0.0.5/x", "http://8.8.8.8/x", "http://[::1]/x"):
        error = fails(url, fake, policy=policy)
        assert (error.code, error.data) == ("remote_host_blocked", HOST_BLOCKED_REASON)
        assert error.message == git_refs.GIT_REMOTE_MESSAGES["remote_host_blocked"]
    assert fake.requests == []


def test_invalid_allowlist_is_decided_before_dns_and_wins_over_loopback_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_dns(*args: object, **kwargs: object) -> list[tuple]:
        raise AssertionError("白名单没有合法条目时不应解析主机名")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    fake = FakeGit(**GITHUB_V2)
    for policy in (OutboundPolicy(allowlist_invalid=True), OutboundPolicy(allowlist_invalid=True, allow_loopback=True)):
        for url in (
            "https://github.com/octocat/Hello-World", "http://10.0.0.5/x", "http://[2001:db8::1]/x", "http://127.0.0.1/x",
        ):
            error = fails(url, fake, policy=policy)
            assert (error.code, error.data) == ("remote_host_blocked", HOST_BLOCKED_REASON)
    assert fake.requests == []


def test_default_policy_with_no_valid_allowlist_entry_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "_default_policy", None)
    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", "under_score")
    fake = FakeGit(**GITHUB_V2)
    with pytest.raises(GitRemoteError) as excinfo:
        resolve("https://github.com/octocat/Hello-World", policy=None, transport=httpx.MockTransport(fake))
    assert (excinfo.value.code, excinfo.value.data) == ("remote_host_blocked", HOST_BLOCKED_REASON)
    assert fake.requests == []


def test_allowlist_with_no_valid_entry_logs_an_error_without_echoing_entries(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    password = "S3cret-Passw0rd"
    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", f"user:{password}@git.example.com, under_score")
    caplog.set_level(logging.DEBUG, logger="wharttest.git_refs")

    assert OutboundPolicy.from_env().allowlist_invalid is True

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1  # 构建策略时记一条 error；逐条的 warning 照旧
    assert errors[0].name == "wharttest.git_refs" and "WHARTTEST_GIT_ALLOWED_HOSTS" in errors[0].getMessage()
    assert password not in caplog.text  # 非法条目可能带 userinfo：日志不回显原始取值


def test_allowlist_with_some_invalid_entries_keeps_valid_ones_and_only_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fake_dns: dict[str, list[str]]
) -> None:
    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", " Git.Example.COM. , under_score, u:p@h , , git.example.com:8443")
    caplog.set_level(logging.DEBUG, logger="wharttest.git_refs")
    policy = OutboundPolicy.from_env()
    assert (policy.allowed_hosts, policy.allowlist_invalid) == (frozenset({"git.example.com", "git.example.com:8443"}), False)
    assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.WARNING]  # 非法条目各一条，空条目不告警
    assert "u:p@h" not in caplog.text

    fake_dns["git.example.com"] = [PUBLIC]
    assert fails("https://git.example.com/x", not_found, policy=policy).code == "remote_not_found"
    assert fails("http://git.example.com:8443/x", not_found, policy=policy).code == "remote_not_found"
    assert fails("https://git.example.com:8443/x", not_found, policy=policy).code == "remote_not_found"
    unlisted = fails("https://other.example.com/x", not_found, policy=policy)
    assert (unlisted.code, unlisted.data) == ("remote_host_blocked", {})  # 普通的「不在清单」不带原因


@pytest.mark.parametrize("raw", [None, "", "   ", " \t ", chr(0x3000)])  # 末项是全角空格
def test_allowlist_unset_or_blank_does_not_restrict_hosts(monkeypatch: pytest.MonkeyPatch, raw: str | None) -> None:
    """未设置、空串、全是空白 = 不限制主机（compose 透传时未设置即空串）；黑名单照常生效。"""
    if raw is None:
        monkeypatch.delenv("WHARTTEST_GIT_ALLOWED_HOSTS", raising=False)
    else:
        monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", raw)
    policy = OutboundPolicy.from_env()
    assert (policy.allowed_hosts, policy.allowlist_invalid) == (frozenset(), False)
    for url in ("https://github.com/octocat/Hello-World", "http://10.0.0.5/x"):
        assert fails(url, not_found, policy=policy).code == "remote_not_found"
    assert fails("http://127.0.0.1/x", not_found, policy=policy).data == {}


# --------------------------------------------------------------------
# 明文 HTTP 不发凭据（fail-closed）
# --------------------------------------------------------------------

INSECURE = {"reason": "plaintext_credentials"}


def test_credentials_over_plaintext_http_are_refused_before_dns_or_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认不对明文 http 发送任何凭据：用户名、令牌任一非空即在解析主机名之前拒绝，零出站。"""

    def no_dns(*args: object, **kwargs: object) -> list[tuple]:
        raise AssertionError("明文 http 带凭据：不应解析主机名")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    for credentials in ({"secret": "tok"}, {"username": "alice"}, {"username": "alice", "secret": "s3cr3t"}):
        fake = responding(httpx.Response(200))
        error = fails("http://github.com/octocat/Hello-World", fake, **credentials)
        assert (error.code, error.data) == ("remote_insecure_transport", INSECURE)
        assert error.message == git_refs.GIT_REMOTE_MESSAGES["remote_insecure_transport"] == (
            "明文 HTTP 不发送凭据，请改用 HTTPS，或由管理员显式开启"
        )
        assert "s3cr3t" not in f"{error} {error.message} {error.data!r}"
        assert fake.requests == []
    fake = responding(httpx.Response(200))
    assert fails("http://10.0.8.7/x", fake, secret="tok").code == "remote_insecure_transport"  # IP 字面量同样适用
    assert fake.requests == []


def test_plaintext_switch_lets_credentials_through_over_http() -> None:
    policy = OutboundPolicy(allow_plaintext_credentials=True)
    fake = FakeGit(**GITHUB_V2)
    adv = run("http://github.com/octocat/Hello-World", fake, policy=policy, secret="tok")

    assert adv.default_branch == "master"
    assert len(fake.requests) == 2
    assert {r.headers["authorization"] for r in fake.requests} == {f"Basic {base64.b64encode(b'git:tok').decode()}"}


def test_anonymous_http_is_not_affected() -> None:
    fake = responding(httpx.Response(401, content=b""))
    error = fails("http://github.com/octocat/Hello-World", fake)
    assert error.code == "remote_auth_required"  # 出站了，且不带 Authorization
    assert "authorization" not in fake.requests[0].headers


def test_https_with_credentials_is_not_affected() -> None:
    fake = responding(httpx.Response(401, content=b""))
    assert fails("https://github.com/octocat/Hello-World", fake, secret="tok").code == "remote_auth_failed"
    assert fake.requests[0].headers["authorization"].startswith("Basic ")


def test_plaintext_switch_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """只认 1 / true（不分大小写、去首尾空白）；未设置或其它取值一律关。"""
    name = "WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS"
    assert git_refs.ENV_ALLOW_PLAINTEXT_CREDENTIALS == name
    for raw, expected in (
        ("1", True), ("true", True), ("TRUE", True), (" true ", True),
        ("yes", False), ("on", False), ("0", False), ("false", False), ("", False),
    ):
        monkeypatch.setenv(name, raw)
        assert OutboundPolicy.from_env().allow_plaintext_credentials is expected, raw
    monkeypatch.delenv(name, raising=False)
    assert OutboundPolicy().allow_plaintext_credentials is False
    assert OutboundPolicy.from_env().allow_plaintext_credentials is False


def test_default_policy_honours_the_plaintext_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_refs, "_default_policy", None)
    monkeypatch.setenv("WHARTTEST_GIT_ALLOW_PLAINTEXT_CREDENTIALS", "1")
    fake = responding(httpx.Response(401, content=b""))
    assert fails("http://github.com/octocat/Hello-World", fake, policy=None, secret="tok").code == "remote_auth_failed"


# --------------------------------------------------------------------
# 错误分类
# --------------------------------------------------------------------


def responding(response: httpx.Response) -> FakeGit:
    class _Once(FakeGit):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return response

    return _Once()


@pytest.mark.parametrize(
    ("response", "code", "data"),
    [
        (httpx.Response(401), "remote_auth_required", {}),
        (httpx.Response(403), "remote_forbidden", {}),
        (httpx.Response(404), "remote_not_found", {}),
        (httpx.Response(429, headers={"Retry-After": "30"}), "remote_rate_limited", {"retryAfter": 30}),
        (httpx.Response(429), "remote_rate_limited", {"retryAfter": 60}),
        (httpx.Response(429, headers={"Retry-After": "Wed, 25 Nov 2026 12:00:00 GMT"}), "remote_rate_limited", {"retryAfter": 60}),
        (httpx.Response(429, headers={"Retry-After": "9" * 5000}), "remote_rate_limited", {"retryAfter": 60}),
        (httpx.Response(400), "remote_client_error", {"status": 400}),
        (httpx.Response(405), "remote_client_error", {"status": 405}),
        (httpx.Response(499), "remote_client_error", {"status": 499}),
        (httpx.Response(500), "remote_server_error", {"status": 500}),
        (httpx.Response(502), "remote_server_error", {"status": 502}),
        (httpx.Response(599), "remote_server_error", {"status": 599}),
        (httpx.Response(304), "remote_redirect_rejected", {"location": ""}),
    ],
)
def test_http_status_classification_requests_once(response: httpx.Response, code: str, data: dict) -> None:
    fake = responding(response)
    error = fails("https://github.com/octocat/Hello-World", fake)
    assert (error.code, error.data) == (code, data)
    assert len(fake.requests) == 1


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(" 30 ", 30), ("9" * 19, int("9" * 19)), ("9" * 20, 60), ("9" * 5000, 60), ("²", 60), ("", 60), (None, 60)],
)
def test_retry_after_only_trusts_short_ascii_digit_strings(raw: str | None, expected: int) -> None:
    """WHTEST-629 同类：``Retry-After`` 是远端给的数字串，转 int 之前先卡「ASCII 数字、最多 19 位」。

    更长的串会被 ``int()`` 的 4300 位上限判错（ValueError），传输层把它归成 ``remote_unreachable``：429 于是算成
    不可达。``²`` 这类 ``isdigit()`` 为真却转不了的字符同理。
    """
    assert git_refs._retry_after(raw) == expected

def test_401_with_credentials_is_auth_failed() -> None:
    fake = responding(httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="GitHub"'}, content=b""))
    error = fails("https://github.com/octocat/Hello-World", fake, secret="tok")
    assert error.code == "remote_auth_failed"
    assert len(fake.requests) == 1


def raising(exc: BaseException) -> FakeGit:
    class _Raising(FakeGit):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            raise exc

    return _Raising()


def test_tls_failures_along_exception_chain_are_tls_error() -> None:
    cert_error = httpx.ConnectError("ssl handshake")
    cert_error.__cause__ = ssl.SSLCertVerificationError(1, "certificate verify failed")
    handshake = httpx.ConnectError("ssl handshake")
    handshake.__context__ = ssl.SSLError("SSLV3_ALERT_HANDSHAKE_FAILURE")
    for exc in (cert_error, handshake):
        fake = raising(exc)
        assert fails("https://github.com/octocat/Hello-World", fake).code == "remote_tls_error"
        assert len(fake.requests) == 1


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("connection refused"),
        httpx.ConnectTimeout("timed out"),
        httpx.ReadTimeout("timed out"),
        httpx.RemoteProtocolError("peer closed connection"),
        httpx.PoolTimeout("pool"),
        OSError("network unreachable"),
        TimeoutError("timed out"),
        RuntimeError("boom"),
    ],
)
def test_transport_failures_are_unreachable_and_requested_once(exc: BaseException) -> None:
    fake = raising(exc)
    assert fails("https://github.com/octocat/Hello-World", fake).code == "remote_unreachable"
    assert len(fake.requests) == 1


# --------------------------------------------------------------------
# 凭据
# --------------------------------------------------------------------


def seen_requests() -> tuple[list[httpx.Request], httpx.MockTransport]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(401, content=b"")

    return requests, httpx.MockTransport(handler)


def test_basic_auth_details() -> None:
    url = "https://github.com/octocat/Hello-World"
    requests, transport = seen_requests()
    with pytest.raises(GitRemoteError):
        resolve(url, policy=POLICY, transport=transport)
    assert "authorization" not in requests[0].headers

    requests, transport = seen_requests()
    with pytest.raises(GitRemoteError):
        resolve(url, secret="tok", policy=POLICY, transport=transport)
    assert requests[0].headers["authorization"] == f"Basic {base64.b64encode(b'git:tok').decode()}"

    requests, transport = seen_requests()
    with pytest.raises(GitRemoteError):
        resolve(url, username="alice", secret="pässwörd", policy=POLICY, transport=transport)
    assert requests[0].headers["authorization"] == f"Basic {base64.b64encode('alice:pässwörd'.encode()).decode()}"


def test_credentials_never_reach_error_text_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    secret = "s3cr3t-T0ken-Value"
    encoded = base64.b64encode(f"alice:{secret}".encode()).decode()
    failures = {
        "401": responding(httpx.Response(401, headers={"Www-Authenticate": "Basic realm=x"})),
        "403": responding(httpx.Response(403, content=b"forbidden for alice s3cr3t")),
        "timeout": raising(httpx.ReadTimeout(f"read timed out for {secret}")),
        "redirect": responding(httpx.Response(302, headers={"Location": f"https://alice:{secret}@evil.example/x"})),
    }
    caplog.set_level(logging.DEBUG, logger="wharttest.git_refs")
    for label, fake in failures.items():
        with pytest.raises(GitRemoteError) as excinfo:
            run("https://github.com/octocat/Hello-World", fake, username="alice", secret=secret)
        error = excinfo.value
        emitted = " ".join(
            [str(error), error.message, repr(error.data), repr(error.__cause__), repr(error.__context__), caplog.text]
        )
        assert secret not in emitted, label
        assert encoded not in emitted, label
        assert error.__cause__ is None and error.__context__ is None, label


def spy_client(monkeypatch: pytest.MonkeyPatch) -> list[tuple[dict, httpx.Client]]:
    """截获 git_refs 构造 httpx.Client 的参数与实例。"""
    created: list[tuple[dict, httpx.Client]] = []
    original = httpx.Client

    def spy(*args: object, **kwargs: object) -> httpx.Client:
        client = original(*args, **kwargs)  # type: ignore[arg-type]
        created.append((kwargs, client))
        return client

    monkeypatch.setattr(httpx, "Client", spy)
    return created


def test_ca_file_is_used_only_for_https(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_bytes(Path(certifi.where()).read_bytes())
    created = spy_client(monkeypatch)
    policy = OutboundPolicy(ca_file=str(bundle))

    resolve("https://github.com/octocat/Hello-World", policy=policy, transport=httpx.MockTransport(ok))
    resolve("http://github.com/octocat/Hello-World", policy=policy, transport=httpx.MockTransport(ok))
    https, http = (kwargs["verify"] for kwargs, _ in created)
    assert isinstance(https, ssl.SSLContext) and https.verify_mode == ssl.CERT_REQUIRED and https.check_hostname
    assert http is True


def test_unreadable_ca_file_is_tls_error_without_outbound(tmp_path: Path) -> None:
    fake = responding(httpx.Response(200))
    error = fails(
        "https://github.com/octocat/Hello-World", fake, policy=OutboundPolicy(ca_file=str(tmp_path / "missing.pem"))
    )
    assert error.code == "remote_tls_error"
    assert fake.requests == []


def test_client_is_per_call_untrusted_env_and_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("SSL_CERT_FILE", "missing.pem")
    created = spy_client(monkeypatch)

    adv = resolve("https://github.com/octocat/Hello-World", policy=POLICY, transport=httpx.MockTransport(FakeGit(**GITHUB_V2)))
    assert adv.default_branch == "master"
    ((kwargs, client),) = created
    assert kwargs["trust_env"] is False  # 代理与 SSL_CERT_FILE 环境变量不改变连接目标与信任根
    assert kwargs["follow_redirects"] is False
    assert kwargs["verify"] is True
    assert client.is_closed  # 每次调用新建并关闭一个 Client，不挂服务属性
    assert client.headers["accept-encoding"] == "identity"
    assert client.headers["user-agent"] == git_refs.USER_AGENT


# --------------------------------------------------------------------
# URL / origin 规范化矩阵（§6.2、§2.1）
# --------------------------------------------------------------------

@pytest.mark.parametrize(
    ("raw", "scheme", "host", "port", "path", "url", "request_url", "origin", "name_hint"),
    [
        ("https://GitHub.com/octocat/Hello-World.git", "https", "github.com", None, "/octocat/Hello-World",
         "https://github.com/octocat/Hello-World", "https://github.com/octocat/Hello-World.git", "https://github.com", "Hello-World"),
        ("HTTPS://GitLab.Example.COM.:443/Group/Sub/repo.git//", "https", "gitlab.example.com", None, "/Group/Sub/repo",
         "https://gitlab.example.com/Group/Sub/repo", "https://gitlab.example.com/Group/Sub/repo.git", "https://gitlab.example.com", "repo"),
        ("http://git.example.com:80/a/b", "http", "git.example.com", None, "/a/b",
         "http://git.example.com/a/b", "http://git.example.com/a/b.git", "http://git.example.com", "b"),
        ("https://git.example.com:8443/a/b/", "https", "git.example.com", 8443, "/a/b",
         "https://git.example.com:8443/a/b", "https://git.example.com:8443/a/b.git", "https://git.example.com:8443", "b"),
        ("http://[2001:DB8::0001]:8080/x", "http", "[2001:db8::1]", 8080, "/x",
         "http://[2001:db8::1]:8080/x", "http://[2001:db8::1]:8080/x.git", "http://[2001:db8::1]:8080", "x"),
        ("http://[::1]/x", "http", "[::1]", None, "/x", "http://[::1]/x", "http://[::1]/x.git", "http://[::1]", "x"),
        ("https://h/x.GIT", "https", "h", None, "/x.GIT", "https://h/x.GIT", "https://h/x.GIT.git", "https://h", "x.GIT"),
        ("https://h/x.git.GIT", "https", "h", None, "/x.git.GIT", "https://h/x.git.GIT", "https://h/x.git.GIT.git", "https://h", "x.git.GIT"),
        ("https://h:0443/x", "https", "h", None, "/x", "https://h/x", "https://h/x.git", "https://h", "x"),
        ("https://h:65535/a-b_c/d.e+f", "https", "h", 65535, "/a-b_c/d.e+f",
         "https://h:65535/a-b_c/d.e+f", "https://h:65535/a-b_c/d.e+f.git", "https://h:65535", "d.e+f"),
        ("https://h:0443/x", "https", "h", None, "/x", "https://h/x", "https://h/x.git", "https://h", "x"),
        ("https://h/team/x.git.git", "https", "h", None, "/team/x",
         "https://h/team/x", "https://h/team/x.git", "https://h", "x"),
        ("https://h/team/x.git.git/", "https", "h", None, "/team/x",
         "https://h/team/x", "https://h/team/x.git", "https://h", "x"),
        ("https://h/" + "a" * 2038, "https", "h", None, "/" + "a" * 2038,
         "https://h/" + "a" * 2038, "https://h/" + "a" * 2038 + ".git", "https://h", "a" * 2038),
        # IP 字面量走原有的 IP 判定，不进 IDNA：IPv6 压缩成规范写法，IPv4 原样
        ("https://10.0.0.5/x", "https", "10.0.0.5", None, "/x", "https://10.0.0.5/x", "https://10.0.0.5/x.git",
         "https://10.0.0.5", "x"),
        ("https://[2001:DB8::1]:8443/x", "https", "[2001:db8::1]", 8443, "/x", "https://[2001:db8::1]:8443/x",
         "https://[2001:db8::1]:8443/x.git", "https://[2001:db8::1]:8443", "x"),
        # 非 ASCII 主机按 IDNA 转成 A 标签存储（与 httpx 构造请求地址用的是同一个调用）；已是 A 标签的原样保留
        ("https://例.com/x", "https", "xn--fsq.com", None, "/x", "https://xn--fsq.com/x", "https://xn--fsq.com/x.git",
         "https://xn--fsq.com", "x"),
        ("https://Örnkälöo.Example.:8443/g/r", "https", "xn--rnklo-ira6jf.example", 8443, "/g/r",
         "https://xn--rnklo-ira6jf.example:8443/g/r", "https://xn--rnklo-ira6jf.example:8443/g/r.git",
         "https://xn--rnklo-ira6jf.example:8443", "r"),
        ("https://XN--FSQU00A.com/x", "https", "xn--fsqu00a.com", None, "/x", "https://xn--fsqu00a.com/x",
         "https://xn--fsqu00a.com/x.git", "https://xn--fsqu00a.com", "x"),
    ],
)
def test_repo_url_normalization(
    raw: str, scheme: str, host: str, port: int | None, path: str, url: str, request_url: str, origin: str, name_hint: str
) -> None:
    normalized = normalize_repo_url(raw)
    assert normalized == NormalizedRepoUrl(scheme, host, port, path, url, request_url, origin, name_hint)
    assert normalize_repo_url(normalized.url) == normalized  # 幂等：存储值再次规范化不变


def test_git_suffix_is_stripped_repeatedly_so_normalization_stays_idempotent() -> None:
    """末段 x.git.git 就是仓库 x：.git 剥到不再以它结尾。只剥一层的话存储值是 …/x.git、再次规范化却得到 …/x，
    实际请求的与登记的、以及 URL 查重对上的会是两个不同的仓库。"""
    twice = normalize_repo_url("https://h/team/x.git.git")
    assert twice == normalize_repo_url("https://h/team/x")
    assert (twice.url, twice.request_url, twice.name_hint) == ("https://h/team/x", "https://h/team/x.git", "x")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return not_found(request)

    fails("https://10.0.8.7/team/x.git.git", handler)  # 存储值再规范化一次构造请求地址：打的仍是 x.git
    assert [str(request.url) for request in calls] == ["https://10.0.8.7/team/x.git/info/refs?service=git-upload-pack"]
    for raw in ("https://h/.git.git", "https://h/x/.git.git", "https://h/.git.git/"):
        with pytest.raises(UrlValidationError) as excinfo:
            normalize_repo_url(raw)
        assert (excinfo.value.code, excinfo.value.reason) == ("repo_url_invalid", "empty_name")


def test_stored_url_and_origin_match_secret_origin_writing() -> None:
    repo = normalize_repo_url("https://GitLab.Example.com:8443/g/r.git/")
    assert repo.origin == normalize_origin("gitlab.example.com:8443")
    assert normalize_origin("gitlab.example.com") == normalize_repo_url("https://gitlab.example.com/g/r").origin
    # http 与 https 同路径算两个仓库
    assert normalize_repo_url("http://h/x").url != normalize_repo_url("https://h/x").url


@pytest.mark.parametrize(
    ("raw", "code", "reason"),
    [
        ("ssh://git@github.com/x.git", "repo_unsupported_url", ""),
        ("git@github.com:x.git", "repo_unsupported_url", ""),
        ("git://github.com/x", "repo_unsupported_url", ""),
        ("github.com/octocat/Hello-World", "repo_unsupported_url", ""),
        ("/srv/git/x.git", "repo_unsupported_url", ""),
        ("file:///srv/git/x.git", "repo_unsupported_url", ""),
        ("ext::sh", "repo_unsupported_url", ""),
        ("", "repo_unsupported_url", ""),
        ("https://user:pw@h/x", "repo_url_invalid", "userinfo"),
        ("https://@h/x", "repo_url_invalid", "userinfo"),
        ("https://h/x?service=git-upload-pack", "repo_url_invalid", "query"),
        ("https://h/x?", "repo_url_invalid", "query"),
        ("https://h/x#frag", "repo_url_invalid", "fragment"),
        ("https://h/a b", "repo_url_invalid", "control_chars"),
        ("https://h/a\tb", "repo_url_invalid", "control_chars"),
        ("https://h/x\n", "repo_url_invalid", "control_chars"),
        (" https://h/x", "repo_url_invalid", "control_chars"),
        ("https://h/x\x00", "repo_url_invalid", "control_chars"),
        ("https://h/x\x7f", "repo_url_invalid", "control_chars"),
        ("https://h/x y", "repo_url_invalid", "control_chars"),
        ("https://h/é", "repo_url_invalid", "non_ascii"),
        ("https://xn--fsq.com/é", "repo_url_invalid", "non_ascii"),  # 主机可以是 IDN，路径仍只收 ASCII
        ("https://h/a\\b", "repo_url_invalid", "backslash"),
        ("https://h\\@evil.com/x", "repo_url_invalid", "backslash"),
        ("https://h/a%20b", "repo_url_invalid", "percent"),
        ("https://h/%2e%2e/x", "repo_url_invalid", "percent"),
        ("https://h/a/../b", "repo_url_invalid", "dot_segment"),
        ("https://h/a/./b", "repo_url_invalid", "dot_segment"),
        ("https://h/../x", "repo_url_invalid", "dot_segment"),
        ("https://h/./x", "repo_url_invalid", "dot_segment"),
        ("https://h/..", "repo_url_invalid", "dot_segment"),
        ("https://h/.", "repo_url_invalid", "dot_segment"),
        ("https://h/a//b", "repo_url_invalid", "double_slash"),
        ("https://h//a/b", "repo_url_invalid", "double_slash"),
        ("https://h", "repo_url_invalid", "empty_path"),
        ("https://h/", "repo_url_invalid", "empty_path"),
        ("https://h:8443", "repo_url_invalid", "empty_path"),
        ("https://h:0/x", "repo_url_invalid", "bad_port"),
        ("https://h:65536/x", "repo_url_invalid", "bad_port"),
        ("https://h:99999/x", "repo_url_invalid", "bad_port"),
        ("https://h:abc/x", "repo_url_invalid", "bad_port"),
        ("https://h:-1/x", "repo_url_invalid", "bad_port"),
        ("https://h:8443x/x", "repo_url_invalid", "bad_port"),
        ("https://under_score/x", "repo_url_invalid", "bad_host"),
        ("https://[::1/x", "repo_url_invalid", "bad_host"),
        ("https://::1/x", "repo_url_invalid", "bad_host"),
        ("https://[zz::1]/x", "repo_url_invalid", "bad_host"),
        ("https://999.1.1.1/x", "repo_url_invalid", "bad_host"),
        ("https:///x", "repo_url_invalid", "bad_host"),
        ("http:h/x", "repo_url_invalid", "bad_host"),
        ("http:/h/x", "repo_url_invalid", "bad_host"),
        ("http:///h/x", "repo_url_invalid", "bad_host"),
        ("https://h/" + "a" * 2040, "repo_url_invalid", "too_long"),
        ("https://h/.git", "repo_url_invalid", "empty_name"),
        ("https://h/x/.git", "repo_url_invalid", "empty_name"),
        ("https://h/.git/", "repo_url_invalid", "empty_name"),
    ],
)
def test_repo_url_rejections(raw: str, code: str, reason: str) -> None:
    with pytest.raises(UrlValidationError) as excinfo:
        normalize_repo_url(raw)
    error = excinfo.value
    assert (error.code, error.reason) == (code, reason)
    assert isinstance(error, ValueError)
    assert reason in git_refs.URL_INVALID_REASONS or code == "repo_unsupported_url"


def test_resolve_normalizes_input_and_rejects_bad_urls_before_outbound() -> None:
    fake = FakeGit(**GITHUB_V2)
    assert run("https://GitHub.com/octocat/Hello-World.git/", fake).default_branch == "master"
    assert fake.requests[0].url == "https://github.com/octocat/Hello-World.git/info/refs?service=git-upload-pack"

    for raw in ("ssh://git@github.com/x", "git@github.com:x", "https://u:p@github.com/x"):
        with pytest.raises(UrlValidationError):
            run(raw, fake)
    assert len(fake.requests) == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gitlab.example.com", "https://gitlab.example.com"),
        ("GitLab.Example.COM.:8443", "https://gitlab.example.com:8443"),
        ("http://Host.:80", "http://host"),
        ("HTTPS://X.com:443", "https://x.com"),
        ("https://x.com/", "https://x.com"),
        ("host:", "https://host"),
        ("[::1]:8443", "https://[::1]:8443"),
        ("[2001:DB8::1]", "https://[2001:db8::1]"),
        ("http://[::1]", "http://[::1]"),
        ("例.com", "https://xn--fsq.com"),  # IDN 主机与仓库地址同一写法
        ("https://例.com:8443", "https://xn--fsq.com:8443"),
    ],
)
def test_origin_normalization(raw: str, expected: str) -> None:
    assert normalize_origin(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["https://x.com/repo", "ftp://h", "ftp://h/x", "h/x", "h?x", "h#f", "u@h", "under_score", "", " ", "h:0", "h:abc",
     " h", "h:65536", "999.1.1.1", "例.com/路径", "h%20", "[::1", "x.com:8443/path"],
)
def test_origin_rejections(raw: str) -> None:
    with pytest.raises(ValueError) as excinfo:
        normalize_origin(raw)
    assert isinstance(excinfo.value, UrlValidationError)
    assert excinfo.value.code == "invalid_origin"


# --------------------------------------------------------------------
# 主机名严格校验：httpx 对 ASCII 主机不做标签 / IDNA 校验，必须在这里拦下
# --------------------------------------------------------------------

MAX_LABEL = "a" * 63
MAX_HOST = ".".join([MAX_LABEL] * 3 + ["a" * 61])  # 253
LONG_LABEL = "a" * 64
LONG_HOST = ".".join([MAX_LABEL] * 3 + ["a" * 62])  # 254

# httpx 一律放行的主机名：出去只会解析失败（被归成不可达、连坐同主机与同令牌的组合）或在取 url.host 时抛 UnicodeError。
BAD_HOSTS = [
    "a..example.com", ".example.com", "example.com..", "example.com...", "a...b", ".",  # 空标签：连续的点、首尾的点
    LONG_LABEL + ".example.com", "a." + LONG_LABEL,  # 标签超过 63 字符
    "-a.example.com", "a-.example.com", "a.-b.example.com", "-", "a-",  # 首尾连字符
    LONG_HOST, ".".join([MAX_LABEL] * 4),  # 主机超过 253 字符
    "xn--vil-qqaa.example", "xn--fsqu00a.xn--vil-qqaa", "xn--", "xn--a-", "xn--0", "xn--ab",  # xn-- 后面不是合法 punycode
    "例..com", "例_.com", "例-.com", "a_b.例.com", "ＥＸＡＭＰＬＥ.com", "a\ud800.example",  # IDNA 转换失败
]


@pytest.mark.parametrize("host", BAD_HOSTS)
def test_malformed_hostnames_are_rejected_as_bad_host(host: str) -> None:
    with pytest.raises(UrlValidationError) as repo:
        normalize_repo_url(f"https://{host}/x")
    with pytest.raises(UrlValidationError) as origin:
        normalize_origin(host)
    for error in (repo.value, origin.value):
        assert not isinstance(error, UnicodeError)
        assert error.reason == "bad_host"
    assert (repo.value.code, origin.value.code) == ("repo_url_invalid", "invalid_origin")


@pytest.mark.parametrize("host", [MAX_LABEL + ".example.com", MAX_HOST, "xn--fsqu00a.com", "xn--p1ai", "localhost", "a-b", "h"])
def test_hostnames_within_the_limits_are_accepted(host: str) -> None:
    assert normalize_repo_url(f"https://{host}/x").host == host
    assert normalize_origin(host) == f"https://{host}"


def test_malformed_hostnames_never_reach_dns_or_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_dns(*args: object, **kwargs: object) -> list[tuple]:
        raise AssertionError("主机名不合法时不应解析主机名")

    monkeypatch.setattr(socket, "getaddrinfo", no_dns)
    fake = FakeGit(**GITHUB_V2)
    for host in ("a..example.com", LONG_LABEL + ".example.com", "xn--vil-qqaa.example", LONG_HOST):
        with pytest.raises(UrlValidationError) as excinfo:
            run(f"https://{host}/x", fake, secret="tok")
        assert (excinfo.value.code, excinfo.value.reason) == ("repo_url_invalid", "bad_host")
    assert fake.requests == []


def test_idn_host_is_stored_as_a_label_and_matches_secret_origin(
    monkeypatch: pytest.MonkeyPatch, fake_dns: dict[str, list[str]]
) -> None:
    repo = normalize_repo_url("https://例.com/g/r.git")
    assert (repo.host, repo.url, repo.request_url, repo.origin) == (
        "xn--fsq.com", "https://xn--fsq.com/g/r", "https://xn--fsq.com/g/r.git", "https://xn--fsq.com",
    )
    assert normalize_repo_url(repo.url) == repo  # 幂等
    assert repo.origin == normalize_origin("例.com") == normalize_origin("xn--fsq.com")

    # 解析与请求用的都是 A 标签：getaddrinfo 收到 xn--fsq.com，httpx 取 url.host 时也不会再遇到 IDNA 错误。
    fake_dns["xn--fsq.com"] = [PUBLIC]
    resolved: list[str] = []
    inner = socket.getaddrinfo

    def spy(host: str, *args: object, **kwargs: object) -> list[tuple]:
        resolved.append(host)
        return inner(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", spy)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return not_found(request)

    assert fails("https://例.com/x", handler).code == "remote_not_found"
    assert resolved == ["xn--fsq.com"]
    assert [str(request.url) for request in calls] == ["https://xn--fsq.com/x.git/info/refs?service=git-upload-pack"]


def test_allowlist_entries_are_idna_normalized_and_malformed_ones_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WHARTTEST_GIT_ALLOWED_HOSTS", "例.com, xn--FSQ.com., xn--fsqu00a.org, xn--vil-qqaa.example, a..b")
    policy = OutboundPolicy.from_env()
    assert (policy.allowed_hosts, policy.allowlist_invalid) == (frozenset({"xn--fsq.com", "xn--fsqu00a.org"}), False)


def test_residual_unicode_errors_in_url_handling_become_bad_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """兜底：规范化与请求 URL 构造里残留的 UnicodeError（idna / 编码）不得外泄，一律归到主机名不合法。"""

    def broken(*args: object, **kwargs: object) -> httpx.URL:
        raise UnicodeError("idna: injected")

    monkeypatch.setattr(git_url, "_build_url", broken)
    fake = FakeGit(**GITHUB_V2)
    for call in (
        lambda: run("https://github.com/octocat/Hello-World", fake),
        lambda: normalize_repo_url("https://github.com/octocat/Hello-World"),
        lambda: normalize_origin("github.com"),
    ):
        with pytest.raises(UrlValidationError) as excinfo:
            call()
        assert (excinfo.value.code, excinfo.value.reason) in (("repo_url_invalid", "bad_host"), ("invalid_origin", "bad_host"))
        assert excinfo.value.__cause__ is None and excinfo.value.__suppress_context__ is True
    assert fake.requests == []


def test_credentials_that_cannot_be_encoded_are_a_local_error_without_outbound() -> None:
    """凭据含无法编码成 UTF-8 的字符（孤立代理项）：请求构造不出来，按本地协议错误归类（同 _LOCAL_ERRORS），零出站。"""
    fake = responding(httpx.Response(401, content=b""))
    error = fails("https://github.com/octocat/Hello-World", fake, secret="to\ud800ken")
    assert (error.code, error.data) == ("remote_protocol_error", {})
    assert error.__cause__ is None and error.__context__ is None
    assert fake.requests == []


def test_residual_unicode_errors_in_transport_are_local_protocol_errors() -> None:
    assert git_refs._transport_error(UnicodeError("idna")).code == "remote_protocol_error"  # 确定性答案，不触发冷却
    assert git_refs._transport_error(httpx.ConnectError("x")).code == "remote_unreachable"


def test_public_surface() -> None:
    assert git_refs.GIT_REMOTE_ERROR_CODES == frozenset(git_refs.GIT_REMOTE_MESSAGES) == frozenset(
        {
            "remote_unreachable", "remote_tls_error", "remote_auth_required", "remote_auth_failed",
            "remote_forbidden", "remote_rate_limited", "remote_not_found", "remote_client_error",
            "remote_server_error", "remote_redirect_rejected", "remote_protocol_error", "remote_too_large",
            "remote_host_blocked", "remote_ref_missing", "remote_auth_suspended", "remote_busy",
            "remote_insecure_transport", "remote_fetch_unsupported",
        }
    )
    assert git_refs.RESOLVE_DEADLINE_S == 20.0
    assert git_refs.MAX_RESPONSE_BYTES == 16 * 1024 * 1024 and git_refs.MAX_REFS == 100_000
    assert (git_refs.FETCH_DEADLINE_S, git_refs.MAX_PACK_BYTES) == (60.0, 32 * 1024 * 1024)  # 第二档预算，不替换上面的
    assert git_refs.MAX_COMMIT_DEPTH == 1000  # fetch_commits 的 deepen 上限
    error = GitRemoteError("remote_forbidden", {"x": 1})
    assert (error.code, error.data, error.args) == (
        "remote_forbidden", {"x": 1}, ("remote_forbidden: " + git_refs.GIT_REMOTE_MESSAGES["remote_forbidden"],)
    )


# --------------------------------------------------------------------
# fetch_commits：浅克隆式取最近提交（校验零出站 + MockTransport 往返）
# --------------------------------------------------------------------


def _commit_body(parent: str | None) -> bytes:
    """一个提交对象的内容（根目录树是全零占位、消息 ``subject``、同一作者时间）：``parent`` 非空则指到它。"""
    body = b"tree " + b"0" * 40 + b"\n"
    if parent is not None:
        body += b"parent " + parent.encode("ascii") + b"\n"
    return body + b"author A <a@example.com> 1795140004 +0000\ncommitter A <a@example.com> 1795140004 +0000\n\nsubject\n"


def _commit_sha(body: bytes) -> str:
    header = b"commit " + str(len(body)).encode("ascii") + b"\0"
    return hashlib.sha1(header + body, usedforsecurity=False).hexdigest()


def _pack_of(count: int, body: bytes) -> bytes:
    head = b"PACK" + (2).to_bytes(4, "big") + count.to_bytes(4, "big") + body
    return head + hashlib.sha1(head, usedforsecurity=False).digest()


def _obj_header(kind: int, size: int) -> bytes:
    byte, out = (kind << 4) | (size & 0x0F), bytearray()
    size >>= 4
    while size:
        out.append(byte | 0x80)
        byte, size = size & 0x7F, size >> 7
    out.append(byte)
    return bytes(out)


def _pack(*bodies: bytes) -> bytes:
    """若干提交对象拼成一个自洽 pack，按 side-band 包装成 fetch 回包。"""
    body = b"".join(_obj_header(1, len(payload)) + zlib.compress(payload) for payload in bodies)
    return pkt(b"packfile\n") + pkt(b"\x01" + _pack_of(len(bodies), body)) + b"0000"


def _recent_commits(
    fake: Callable[[httpx.Request], httpx.Response], *, want: str, depth: int
) -> git_refs.RangeChanges:
    return fetch_commits(
        "https://github.com/team/repo", want=want, depth=depth, policy=POLICY, transport=httpx.MockTransport(fake)
    )


@pytest.mark.parametrize(
    ("want", "depth"),
    [
        ("A" * 40, 5),  # 大写：不是 40 位小写十六进制
        ("g" * 40, 5),  # 非 hex
        ("abc", 5),
        (oid("a"), 0),
        (oid("a"), -1),
        (oid("a"), 1001),
        (oid("a"), True),  # bool 不算整数
        (oid("a"), "5"),
        (oid("a"), None),
    ],
)
def test_fetch_commits_rejects_bad_inputs_without_outbound(want: str, depth: object) -> None:
    """``want`` 不是 40 位小写十六进制、``depth`` 不是 1–``MAX_COMMIT_DEPTH`` 的整数：调用方的错，零出站。"""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"Content-Type": ADV}, content=v2_info())

    with pytest.raises(ValueError):
        _recent_commits(record, want=want, depth=depth)  # type: ignore[arg-type]
    assert seen == []  # 校验在出站之前，一次请求都不发


def test_fetch_commits_rejects_sha256_want_with_unsupported_without_outbound() -> None:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"Content-Type": ADV}, content=v2_info())

    with pytest.raises(GitRemoteError) as excinfo:
        _recent_commits(record, want="a" * 64, depth=5)
    assert excinfo.value.code == "remote_fetch_unsupported"  # SHA-256 仓库的提交
    assert seen == []  # 零出站


def test_fetch_commits_round_trips_over_mock_transport() -> None:
    base_body, tip_body = _commit_body(None), _commit_body(_commit_sha(_commit_body(None)))
    seen: list[httpx.Request] = []

    def fake(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/info/refs"):
            return httpx.Response(200, headers={"Content-Type": ADV}, content=v2_info())
        assert request.url.path.endswith("/git-upload-pack")
        return httpx.Response(200, headers={"Content-Type": RESULT}, content=_pack(tip_body, base_body))

    changes = _recent_commits(fake, want=_commit_sha(tip_body), depth=5)

    assert [c.sha for c in changes.commits] == [_commit_sha(tip_body), _commit_sha(base_body)]  # 新到旧
    assert changes.files == () and changes.truncated is False  # 到根提交为止：没有更早的历史
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/team/repo.git/info/refs"),
        ("POST", "/team/repo.git/git-upload-pack"),
    ]
    assert b"deepen 5\n" in seen[1].content and b"have " not in seen[1].content
    assert seen[1].headers["git-protocol"] == "version=2"
