"""协议级取提交与文件变更（``git_refs.fetch_changes`` / ``wharttest_services.git_pack``）。

全部不联网：出站一律 ``httpx.MockTransport``，主机名由 ``tests/test_git_refs.py`` 的假解析器应答（autouse 夹具经导入
进本模块生效）。回包夹具是本机 git 2.56 ``upload-pack --stateless-rpc`` 的原始输出（``tests/fixtures/git_refs/packs/``，
见其 README），期望值由 ``git log --format`` 与 ``git diff --name-status`` 生成；分段、进度行、坏包、预算在测试里按线上格式构造。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import zlib
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
import pytest
from wharttest_services import git_pack, git_refs
from wharttest_services.git_refs import GitRemoteError, OutboundPolicy, fetch_changes

from tests.test_git_refs import (
    ADV,  # noqa: F401
    PUBLIC,  # noqa: F401
    RESULT,  # noqa: F401
    Endless,
    fake_dns,  # noqa: F401 - autouse 的假 DNS 夹具
    pkt,
)

PACKS = Path(__file__).parent / "fixtures" / "git_refs" / "packs"
URL = "https://github.com/team/repo"
ADVERTISEMENT = (PACKS / "info-refs.bin").read_bytes()
GROUPS = ("linear", "merge", "ofs-delta", "ref-delta")
NOW = time.monotonic
FOREVER = NOW() + 3600


def group(name: str) -> dict[str, Any]:
    return json.loads((PACKS / name / "expected.json").read_text(encoding="utf-8"))


def raw(name: str, which: str) -> bytes:
    return (PACKS / name / which).read_bytes()


def result(body: bytes | httpx.Response) -> httpx.Response:
    if isinstance(body, httpx.Response):
        return body
    return httpx.Response(200, headers={"Content-Type": RESULT}, content=body)


class FakeUploadPack:
    """按 Smart HTTP 路由应答的假 upload-pack：info/refs 回能力通告，带 ``deepen 1`` 的 POST 回基线包，否则回范围包。"""

    def __init__(self, *, base: bytes | httpx.Response, rng: bytes | httpx.Response, advertisement: bytes | httpx.Response | None = None) -> None:
        self.base, self.rng, self.advertisement = base, rng, advertisement
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/info/refs"):
            return advertisement_response(self.advertisement if self.advertisement is not None else ADVERTISEMENT)
        assert request.url.path.endswith("/git-upload-pack"), request.url.path
        return result(self.base if b"deepen 1\n" in request.content else self.rng)


def advertisement_response(body: bytes | httpx.Response) -> httpx.Response:
    if isinstance(body, httpx.Response):
        return body
    return httpx.Response(200, headers={"Content-Type": ADV}, content=body)


def fake(name: str) -> FakeUploadPack:
    return FakeUploadPack(base=raw(name, "base.bin"), rng=raw(name, "range.bin"))


def run(server: object, data: dict[str, Any], **kwargs: object) -> git_refs.RangeChanges:
    kwargs = {"have": data["have"], "want": data["want"], **kwargs}
    return fetch_changes(URL, policy=OutboundPolicy(), transport=httpx.MockTransport(server), **kwargs)  # type: ignore[arg-type]


def fails(server: object, data: dict[str, Any], **kwargs: object) -> GitRemoteError:
    with pytest.raises(GitRemoteError) as excinfo:
        run(server, data, **kwargs)
    return excinfo.value


def demux_pack(response: bytes) -> bytes:
    return git_pack.demux(response, FOREVER)


def commit_dicts(changes: git_refs.RangeChanges) -> dict[str, dict[str, Any]]:
    return {c.sha: {**asdict(c), "parents": list(c.parents)} for c in changes.commits}


def file_dicts(changes: git_refs.RangeChanges) -> list[dict[str, Any]]:
    return [asdict(f) for f in changes.files]


def sideband(pack: bytes, *, chunk: int = 65519, progress: int = 0, preamble: bytes = b"") -> bytes:
    """按 side-band-64k 包装 packfile：可选的进度行（band 2）穿插在数据块之间。"""
    out = preamble + pkt(b"packfile\n")
    for index, start in enumerate(range(0, len(pack), chunk)):
        if progress and index % 2 == 1:
            out += pkt(b"\x02Enumerating objects: some, done.\n")
        out += pkt(b"\x01" + pack[start : start + chunk])
    return out + b"0000"


def entry_types(pack: bytes) -> list[int]:
    """独立于解析器的最小对象头遍历：只看类型位（6 = OFS_DELTA，7 = REF_DELTA），用整段解压算流的终点。"""
    types, pos, end = [], 12, len(pack) - 20
    while pos < end:
        start = pos
        byte = pack[pos]
        pos += 1
        kind = (byte >> 4) & 7
        while byte & 0x80:
            byte = pack[pos]
            pos += 1
        if kind == 6:
            while pack[pos] & 0x80:
                pos += 1
            pos += 1
        elif kind == 7:
            pos += 20
        types.append(kind)
        rest = pack[pos:end]
        decompressor = zlib.decompressobj()
        decompressor.decompress(rest)
        pos = end - len(decompressor.unused_data)
        assert pos > start
    assert pos == end
    return types


# --------------------------------------------------------------------
# 录制件：提交清单与文件变更逐项等于 git log / git diff
# --------------------------------------------------------------------


@pytest.mark.parametrize("name", GROUPS)
def test_recorded_packs_parse_to_expected_commits_and_files(name: str) -> None:
    data, server = group(name), fake(name)
    changes = run(server, data)

    assert commit_dicts(changes) == {c["sha"]: c for c in data["commits"]}
    assert file_dicts(changes) == data["files"]
    assert changes.truncated is False
    assert changes.commits[0].sha == data["want"]
    assert [r.method for r in server.requests] == ["GET", "POST", "POST"]
    first, baseline, rng = server.requests
    assert first.url.path == "/team/repo.git/info/refs" and first.url.params["service"] == "git-upload-pack"
    assert {r.url.path for r in (baseline, rng)} == {"/team/repo.git/git-upload-pack"}
    assert baseline.content == (
        b"0012command=fetch\n00010032want " + data["have"].encode() + b"\n000ddeepen 1\n0015filter blob:none\n0010no-progress\n0009done\n0000"
    )
    assert rng.content == (
        b"0012command=fetch\n00010032want " + data["want"].encode() + b"\n0032have " + data["have"].encode()
        + b"\n0015filter blob:none\n0010no-progress\n0009done\n0000"
    )
    for request in server.requests:
        assert request.headers["git-protocol"] == "version=2"
        assert request.headers["user-agent"] == git_refs.USER_AGENT
        assert "authorization" not in request.headers
    for request in (baseline, rng):
        assert request.headers["content-type"] == "application/x-git-upload-pack-request"
        assert request.headers["accept"] == RESULT
        assert b"thin-pack" not in request.content and b"ofs-delta" not in request.content


def test_fixture_packs_really_contain_the_two_delta_flavours() -> None:
    """夹具里的范围包确实带 delta：ofs-delta 组只有 OFS_DELTA（类型 6），ref-delta 组只有 REF_DELTA（类型 7）。"""
    for name, kind, other in (("ofs-delta", 6, 7), ("ref-delta", 7, 6)):
        types = entry_types(demux_pack(raw(name, "range.bin")))
        assert types.count(kind) == 58 and other not in types, name
        assert group(name)["deltaObjects"]["range"] == 58
    small = entry_types(demux_pack(raw("linear", "range.bin")))  # 小范围包：13 个对象里两个提交成 REF_DELTA
    assert len(small) == 13 and small.count(7) == 2 and 6 not in small


def test_blobs_are_typed_but_not_kept() -> None:
    blobless = git_pack.parse_pack(demux_pack(raw("linear", "base.bin")), FOREVER)
    with_blobs = git_pack.parse_pack(demux_pack(raw("linear", "base-with-blobs.bin")), FOREVER)
    blobs = [obj for obj in with_blobs.values() if obj.kind == 3]
    assert blobs and all(obj.payload == b"" for obj in blobs)
    assert {sha: obj for sha, obj in with_blobs.items() if obj.kind != 3} == blobless


def test_same_root_tree_gives_no_files() -> None:
    """have 之上一个空提交（根目录树相同）：只有这一条提交、没有文件变化。"""
    base = git_pack.parse_pack(demux_pack(raw("linear", "base.bin")), FOREVER)
    (have, obj), = [(sha, o) for sha, o in base.items() if o.kind == 1]
    head = obj.payload.partition(b"\n\n")[0] + b"\nparent " + have.encode()
    rng = {"b" * 40: git_pack.Object(1, head + b"\n\nempty commit on top\n")}
    changes = git_pack.range_changes(base, rng, have=have, want="b" * 40)
    assert [(c.sha, c.summary, c.parents) for c in changes.commits] == [("b" * 40, "empty commit on top", (have,))]
    assert changes.files == () and changes.truncated is False


def test_same_have_and_want_is_no_change() -> None:
    """两端是同一个提交：服务端认为客户端已有 want、范围包是空包（0 个对象），这就是「没有变化」而不是协议错。"""
    data = group("linear")
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=sideband(pack_of(0, b"")))
    changes = run(server, data, want=data["have"])
    assert changes == git_refs.RangeChanges(commits=(), files=(), truncated=False)
    assert [r.method for r in server.requests] == ["GET", "POST", "POST"]
    have = data["have"].encode()
    assert server.requests[2].content == (
        b"0012command=fetch\n00010032want " + have + b"\n0032have " + have
        + b"\n0015filter blob:none\n0010no-progress\n0009done\n0000"
    )


def test_reverse_range_is_reported_as_reversed_not_as_a_remote_failure() -> None:
    """WHTEST-627：want 在 have 的历史里（引用被回退后再比较）。服务端同样回空范围包（本机 git 2.56
    ``upload-pack --stateless-rpc`` 实测：``want <祖先> have <后代>`` 回 0 个对象），远端没有出错——是调用方要的比较方向
    取不到。抛可区分的 ``RangeReversedError``（调用方这一侧的错，不是 ``GitRemoteError``），不归成 ``remote_protocol_error``。
    """
    data = group("linear")
    (tip,) = [commit for commit in data["commits"] if commit["sha"] == data["want"]]
    rolled_back = tip["parents"][0]  # 录制仓库里 tip 的父提交：引用被回退到它，上一版锚在 tip、当前版本锚在这里
    assert rolled_back != data["want"]
    # 基线包只要含 have 的提交：直接用范围包夹具（里面有 tip 的提交对象）；范围包是空包
    server = FakeUploadPack(base=raw("linear", "range.bin"), rng=sideband(pack_of(0, b"")))
    with pytest.raises(git_refs.RangeReversedError) as excinfo:
        run(server, data, have=data["want"], want=rolled_back)
    error = excinfo.value
    assert (error.code, error.message) == (
        "changes_range_reversed",
        "目标提交在基准提交的历史里（引用被回退过），暂不支持反向比较",
    )
    assert isinstance(error, ValueError) and not isinstance(error, GitRemoteError)
    assert str(error) == f"changes_range_reversed: {error.message}"  # 只有静态文案：不带远端返回的任何字节
    assert [r.method for r in server.requests] == ["GET", "POST", "POST"]
    have, want = data["want"].encode(), rolled_back.encode()
    assert server.requests[1].content == (
        b"0012command=fetch\n00010032want " + have + b"\n000ddeepen 1\n0015filter blob:none\n0010no-progress\n0009done\n0000"
    )
    assert server.requests[2].content == (
        b"0012command=fetch\n00010032want " + want + b"\n0032have " + have
        + b"\n0015filter blob:none\n0010no-progress\n0009done\n0000"
    )


def test_missing_want_or_have_in_the_packs_is_a_protocol_error() -> None:
    data = group("linear")
    same_as_base = FakeUploadPack(base=raw("linear", "base.bin"), rng=raw("linear", "base.bin"))
    assert fails(same_as_base, data).code == "remote_protocol_error"  # 范围包里有对象却没有 want 的提交（want 也不等于 have）
    same_as_range = FakeUploadPack(base=raw("linear", "range.bin"), rng=raw("linear", "range.bin"))
    assert fails(same_as_range, data).code == "remote_protocol_error"  # have 不在基线包里
    nothing = FakeUploadPack(base=sideband(pack_of(0, b"")), rng=sideband(pack_of(0, b"")))
    assert fails(nothing, data, want=data["have"]).code == "remote_protocol_error"  # 两端相同也要 have 的提交在基线包里
    (tip,) = [commit for commit in data["commits"] if commit["sha"] == data["want"]]
    reversed_without_base = fails(nothing, data, have=data["want"], want=tip["parents"][0])
    assert reversed_without_base.code == "remote_protocol_error"  # 反向同理：先要 have 的提交在基线包里，再谈是不是反向


def test_commits_over_the_soft_limit_are_truncated_but_files_stay_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    data, server = group("ofs-delta"), fake("ofs-delta")
    monkeypatch.setattr(git_pack, "MAX_RANGE_COMMITS", 5)
    changes = run(server, data)
    assert changes.truncated is True
    assert len(changes.commits) == 5 and changes.commits[0].sha == data["want"]
    assert file_dicts(changes) == data["files"]
    assert all(c.sha in {e["sha"] for e in data["commits"]} for c in changes.commits)
    monkeypatch.setattr(git_pack, "MAX_RANGE_COMMITS", 30)
    assert run(server, data).truncated is False


# --------------------------------------------------------------------
# 回包形态：分段、进度行、切块、远端错误
# --------------------------------------------------------------------


def test_sections_progress_lines_and_small_chunks_are_tolerated() -> None:
    pack = demux_pack(raw("linear", "range.bin"))
    preamble = pkt(b"shallow-info\n") + pkt(b"shallow " + b"a" * 40 + b"\n") + b"0001"  # 段头的 delim 不是 flush
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=sideband(pack, chunk=7, progress=1, preamble=preamble))
    changes = run(server, group("linear"))
    assert file_dicts(changes) == group("linear")["files"]


def test_demux_reassembles_65519_byte_chunks_with_interleaved_progress() -> None:
    payload = bytes(range(256)) * 1000  # 256,000 字节：四块 65519 加一个尾巴
    assert git_pack.demux(sideband(payload, progress=1), FOREVER) == payload
    assert git_pack.demux(sideband(payload, chunk=65519), FOREVER) == payload


def test_band3_error_is_a_protocol_error_and_its_text_never_leaks(caplog: pytest.LogCaptureFixture) -> None:
    secret, path_hint = "s3cr3t-T0ken", "src/deep/nested/x.txt"
    caplog.set_level(logging.DEBUG, logger="wharttest.git_refs")
    body = pkt(b"packfile\n") + pkt(b"\x02Enumerating objects: 3, done.\n") + pkt(b"\x03fatal: bad object " + secret.encode() + b" " + path_hint.encode() + b"\n") + b"0000"
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=body)
    error = fails(server, group("linear"), secret=secret)
    assert (error.code, error.data) == ("remote_protocol_error", {})
    emitted = f"{error} {error.message} {error.data!r} {error.__cause__!r} {error.__context__!r} {caplog.text}"
    assert secret not in emitted and path_hint not in emitted
    assert base64.b64encode(f"git:{secret}".encode()).decode() not in emitted


def test_plain_err_line_is_a_client_error_without_echoing_text() -> None:
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=pkt(b"ERR upload-pack: not our ref 0000secret\n"))
    error = fails(server, group("linear"))
    assert (error.code, error.data) == ("remote_client_error", {})
    assert "secret" not in f"{error} {error.data!r}"


@pytest.mark.parametrize(
    "body",
    [
        b"",  # 空回包
        pkt(b"packfile\n") + b"0000",  # 没有 pack 数据
        pkt(b"\x01PACK") + b"0000",  # 太短
        pkt(b"\x02progress\n") + pkt(b"plain line after sideband\n") + b"0000",  # side-band 开始后混进明文
    ],
)
def test_responses_without_a_complete_packfile_are_protocol_errors(body: bytes) -> None:
    assert fails(FakeUploadPack(base=raw("linear", "base.bin"), rng=body), group("linear")).code == "remote_protocol_error"


# --------------------------------------------------------------------
# 协议协商：只走 v2 + filter + shallow + sha1
# --------------------------------------------------------------------


def advertisement(*lines: bytes) -> bytes:
    return pkt(b"# service=git-upload-pack\n") + b"0000" + b"".join(pkt(line) for line in lines) + b"0000"


@pytest.mark.parametrize(
    "info",
    [
        pytest.param(advertisement(b"version 2\n", b"fetch=shallow wait-for-done\n"), id="no-filter"),
        pytest.param(advertisement(b"version 2\n", b"fetch=shallow filter\n", b"object-format=sha256\n"), id="sha256"),
        pytest.param(advertisement(b"0" * 40 + b" HEAD\0multi_ack thin-pack\n"), id="v0"),
        pytest.param(advertisement(b"version 2\n"), id="no-fetch-command"),
    ],
)
def test_servers_without_v2_filter_or_sha1_are_unsupported_without_further_requests(info: bytes) -> None:
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=raw("linear", "range.bin"), advertisement=info)
    error = fails(server, group("linear"))
    assert (error.code, error.data) == ("remote_fetch_unsupported", {})
    assert [r.method for r in server.requests] == ["GET"]  # 不回退 v0、不发 POST


FILTER_ONLY = advertisement(b"version 2\n", b"ls-refs=unborn\n", b"fetch=filter wait-for-done\n")  # 有 filter、没有 shallow


class StrictUploadPack(FakeUploadPack):
    """按通告办事的假 upload-pack（第三方严格实现）：通告里没有 ``shallow`` 却收到 ``deepen 1``，以 ``ERR`` 拒绝。"""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        advertised = self.advertisement if isinstance(self.advertisement, bytes) else b""
        if request.url.path.endswith("/git-upload-pack") and b"deepen 1\n" in request.content and b"shallow" not in advertised:
            self.requests.append(request)
            return result(pkt(b"ERR unexpected line: deepen 1\n") + b"0000")
        return super().__call__(request)


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param(FakeUploadPack, id="tolerates-deepen"),
        pytest.param(StrictUploadPack, id="rejects-deepen"),
    ],
)
def test_servers_without_the_shallow_capability_are_unsupported_before_any_post(kind: type[FakeUploadPack]) -> None:
    """基线请求带 ``deepen 1``，它依赖 ``fetch`` 的 ``shallow`` 能力：通告只有 ``filter`` 时不能发 POST——
    严格的服务端以 ``ERR`` 拒绝（归成 ``remote_client_error``，误导排障），宽容的照常回包。"""
    server = kind(base=raw("linear", "base.bin"), rng=raw("linear", "range.bin"), advertisement=FILTER_ONLY)
    error = fails(server, group("linear"))
    assert (error.code, error.data) == ("remote_fetch_unsupported", {})
    assert [r.method for r in server.requests] == ["GET"]  # 零 POST


def test_a_strict_server_that_advertises_shallow_accepts_the_deepened_baseline() -> None:
    data = group("linear")
    server = StrictUploadPack(
        base=raw("linear", "base.bin"), rng=raw("linear", "range.bin"),
        advertisement=advertisement(b"version 2\n", b"fetch=filter shallow\n"),
    )
    changes = run(server, data)
    assert [r.method for r in server.requests] == ["GET", "POST", "POST"]
    assert commit_dicts(changes) == {c["sha"]: c for c in data["commits"]}


def test_v2_advertisement_keeps_the_capability_lists() -> None:
    refs = git_refs._parse_v2_advertisement(ADVERTISEMENT, FOREVER)
    assert refs is not None and refs.object_format == "sha1"
    assert refs.capabilities[b"fetch"] == {b"shallow", b"wait-for-done", b"filter"}
    assert refs.capabilities[b"ls-refs"] == {b"unborn"} and refs.capabilities[b"server-option"] == set()


def test_oids_must_be_40_hex_sha1() -> None:
    server = fake("linear")
    data = group("linear")
    assert fails(server, data, have="a" * 64).code == "remote_fetch_unsupported"  # SHA-256 仓库的提交
    for bad in ("A" * 40, "g" * 40, "abc", data["want"] + "0"):
        with pytest.raises(ValueError):
            run(server, data, have=bad)
    assert server.requests == []  # 全部零出站


# --------------------------------------------------------------------
# 预算与坏包：对不可信字节处处设界
# --------------------------------------------------------------------


def test_basic_auth_is_sent_on_every_request() -> None:
    server = fake("linear")
    run(server, group("linear"), username="alice", secret="tok")
    assert {r.headers["authorization"] for r in server.requests} == {f"Basic {base64.b64encode(b'alice:tok').decode()}"}


def test_deadline_disconnects_while_the_pack_trickles() -> None:
    stream = Endless(b"\x01x", delay=0.02)
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=httpx.Response(200, headers={"Content-Type": RESULT}, stream=stream))
    started = time.perf_counter()
    error = fails(server, group("linear"), deadline=NOW() + 0.3)
    assert error.code == "remote_unreachable"
    assert time.perf_counter() - started < 3 and stream.closed


def test_pack_over_32_mib_is_too_large_and_the_advertisement_keeps_its_own_limit() -> None:
    stream = Endless(b"x" * (1024 * 1024))
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=httpx.Response(200, headers={"Content-Type": RESULT}, stream=stream))
    assert fails(server, group("linear")).code == "remote_too_large"
    assert stream.yields == git_refs.MAX_PACK_BYTES // (1024 * 1024) + 1 and stream.closed
    assert git_refs.MAX_PACK_BYTES == 32 * 1024 * 1024 and git_refs.FETCH_DEADLINE_S == 60.0


def corrupt(response: bytes, mutate: object) -> bytes:
    """只改 packfile 字节（band 1），其余 pkt-line 原样重包。"""
    pack = demux_pack(response)
    pack = mutate(pack)  # type: ignore[call-arg]
    return pkt(b"packfile\n") + pkt(b"\x01" + pack) + b"0000"


def flip_trailer(pack: bytes) -> bytes:
    return pack[:-1] + bytes([pack[-1] ^ 0xFF])


def bad_type(pack: bytes) -> bytes:
    return pack[:12] + bytes([(pack[12] & 0x8F) | (5 << 4)]) + pack[13:]  # 类型 5 保留、非法


def bad_version(pack: bytes) -> bytes:
    return pack[:4] + (4).to_bytes(4, "big") + pack[8:]


def extra_count(pack: bytes) -> bytes:
    return pack[:8] + (99).to_bytes(4, "big") + pack[12:]


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda pack: pack[:-5], "remote_protocol_error"),  # 截断
        (flip_trailer, "remote_protocol_error"),  # 校验和错
        (bad_type, "remote_protocol_error"),  # 非法类型
        (bad_version, "remote_protocol_error"),
        (extra_count, "remote_protocol_error"),  # 头部条数比实际多
    ],
)
def test_corrupt_packs_are_protocol_errors(mutate: object, code: str) -> None:
    server = FakeUploadPack(base=raw("linear", "base.bin"), rng=corrupt(raw("linear", "range.bin"), mutate))
    assert fails(server, group("linear")).code == code


def test_delta_chain_over_the_depth_limit_is_a_protocol_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(git_pack, "MAX_DELTA_DEPTH", 0)
    for name in ("ofs-delta", "ref-delta"):
        assert fails(fake(name), group(name)).code == "remote_protocol_error"


@pytest.mark.parametrize("limit", ["MAX_PACK_OBJECTS", "MAX_OBJECT_BYTES", "MAX_EXPANDED_BYTES"])
def test_object_count_and_size_limits_are_too_large(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    monkeypatch.setattr(git_pack, limit, 2)
    assert fails(fake("linear"), group("linear")).code == "remote_too_large"


# 对象头 / OFS_DELTA 偏移 / delta 长度三处 varint 的续位：读满 _MAX_VARINT_BYTES 即止，不随头长平方耗时
RUN = 1024 * 1024  # 续位字节数：修前 400KB 头就要 12.7 秒，1MiB 按平方外推一分半以上


def pack_of(count: int, body: bytes) -> bytes:
    head = b"PACK" + (2).to_bytes(4, "big") + count.to_bytes(4, "big") + body
    return head + hashlib.sha1(head, usedforsecurity=False).digest()


def obj_header(kind: int, size: int) -> bytes:
    byte, out = (kind << 4) | (size & 0x0F), bytearray()
    size >>= 4
    while size:
        out.append(byte | 0x80)
        byte, size = size & 0x7F, size >> 7
    out.append(byte)
    return bytes(out)


def delta_pack(run: int) -> bytes:
    """blob ``ab`` 加一个以它为基的 REF_DELTA，delta 正文是 ``run`` 个续位字节：源长度 varint 超长。"""
    blob = b"ab"
    base = hashlib.sha1(b"blob 2\0" + blob, usedforsecurity=False).digest()
    delta = zlib.compress(b"\xff" * run + b"\x00")
    return pack_of(2, obj_header(3, 2) + zlib.compress(blob) + obj_header(7, run + 1) + base + delta)


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(lambda run: pack_of(1, b"\x9f" + b"\xff" * run), id="object-header"),
        pytest.param(lambda run: pack_of(1, b"\x61" + b"\xff" * run), id="ofs-delta-offset"),
        pytest.param(delta_pack, id="delta-size"),
    ],
)
def test_overlong_varints_fail_fast_at_the_byte_cap(build: Callable[[int], bytes]) -> None:
    """三处 varint 连续 1MiB 字节都是续位（用 ``0xFF``：``0x80`` 的低 7 位是 0，移位不产生大整数，测不出平方级）。

    读满 ``_MAX_VARINT_BYTES`` 即 ``remote_protocol_error``，耗时与头长无关。
    """
    data = build(RUN)
    started = time.perf_counter()
    with pytest.raises(GitRemoteError) as excinfo:
        git_pack.parse_pack(data, FOREVER)
    assert excinfo.value.code == "remote_protocol_error"
    assert time.perf_counter() - started < 1


def test_an_object_header_exactly_at_the_byte_cap_is_still_read() -> None:
    """恰好 ``_MAX_VARINT_BYTES`` 字节、末字节无续位的头在上限内：声明的长度超大，由解压上限报 ``remote_too_large``。"""
    header = b"\x90" + b"\xff" * (git_pack._MAX_VARINT_BYTES - 2) + b"\x01"
    with pytest.raises(GitRemoteError) as excinfo:
        git_pack.parse_pack(pack_of(1, header), FOREVER)
    assert excinfo.value.code == "remote_too_large"


def test_parse_pack_counts_objects_by_kind() -> None:
    def kinds(name: str, which: str) -> dict[int, int]:
        objects = git_pack.parse_pack(demux_pack(raw(name, which)), FOREVER)
        return {kind: sum(1 for obj in objects.values() if obj.kind == kind) for kind in (1, 2, 3, 4)}

    assert kinds("ref-delta", "range.bin") == {1: 30, 2: 60, 3: 0, 4: 0}
    assert kinds("linear", "base.bin") == {1: 1, 2: 3, 3: 0, 4: 0}
    assert kinds("linear", "base-with-blobs.bin") == {1: 1, 2: 3, 3: 5, 4: 0}


# --------------------------------------------------------------------
# 目录树条目：结构非法即协议错，不产出文件变更
# --------------------------------------------------------------------

# 条目是 ``mode SP name NUL <20 字节 sha>``。sha 里带 NUL 与空格：条目分帧只能靠位置，不能被 sha 里的字节带偏
TREE_SHA = b"\x00 !\x7f" + bytes(range(4, 20))
MALFORMED_TREES = {
    "no-space": b"100644\0",
    "no-space-later-entry": b"100644 a\0" + TREE_SHA + b"100644\0",
    "nul-before-space": b"100644\0 a" + TREE_SHA,
    "sha-19-bytes": b"100644 a\0" + TREE_SHA[:19],
    "sha-10-bytes": b"100644 a\0" + TREE_SHA[:10],
    "sha-missing": b"100644 a\0",
    "tree-sha-10-bytes": b"40000 a\0" + TREE_SHA[:10],
}


@pytest.mark.parametrize("payload", MALFORMED_TREES.values(), ids=MALFORMED_TREES)
def test_malformed_tree_entries_are_protocol_errors(payload: bytes) -> None:
    """WHTEST-626：缺空格、空格在 NUL 之后、sha 不足 20 字节的条目都是协议错。

    分隔符找不到时 ``find`` 回 -1，负下标让切片从尾部起算；sha 不足 20 字节时切片静默截短——两者都不该被接受。
    """
    with pytest.raises(GitRemoteError) as excinfo:
        git_pack._tree_entries(payload)
    assert (excinfo.value.code, excinfo.value.data) == ("remote_protocol_error", {})


def test_well_formed_tree_entries_keep_spaces_in_names_and_odd_bytes_in_shas() -> None:
    payload = b"100644 keep.txt\0" + TREE_SHA + b"40000 a b\0" + TREE_SHA + b"120000 link\0" + TREE_SHA
    assert git_pack._tree_entries(payload) == {
        b"keep.txt": (b"100644", TREE_SHA.hex()),
        b"a b": (b"40000", TREE_SHA.hex()),
        b"link": (b"120000", TREE_SHA.hex()),
    }
    assert git_pack._tree_entries(b"") == {}


def pack_object(kind: int, payload: bytes) -> bytes:
    return obj_header(kind, len(payload)) + zlib.compress(payload)


def object_sha(kind: bytes, payload: bytes) -> str:
    header = kind + b" " + str(len(payload)).encode("ascii") + b"\0"
    return hashlib.sha1(header + payload, usedforsecurity=False).hexdigest()


def commit_on(
    tree: bytes, parent: str | None, *, who: bytes = b"Dev <dev@example.com> 1795140004 +0800"
) -> tuple[str, bytes]:
    """根目录树是 ``tree``、父提交是 ``parent`` 的提交 → (sha, 对象内容)；``who`` 是作者 / 提交者行键名之后的完整值
    （``Name <email> stamp zone``，author 与 committer 两行用的是同一个值）。"""
    body = b"tree " + object_sha(b"tree", tree).encode("ascii")
    body += b"" if parent is None else b"\nparent " + parent.encode("ascii")
    body += b"\nauthor " + who + b"\ncommitter " + who + b"\n\nsubject\n"
    return object_sha(b"commit", body), body


def fetch_with_want_tree(tail: bytes) -> git_refs.RangeChanges:
    """离线取数：have 的根目录树只有 ``keep.txt``，want 的根目录树在它后面接上 ``tail``。"""
    keep = b"100644 keep.txt\0" + TREE_SHA
    have, have_body = commit_on(keep, None)
    want, want_body = commit_on(keep + tail, have)
    server = FakeUploadPack(
        base=sideband(pack_of(2, pack_object(1, have_body) + pack_object(2, keep))),
        rng=sideband(pack_of(2, pack_object(1, want_body) + pack_object(2, keep + tail))),
    )
    return run(server, {"have": have, "want": want})


# --------------------------------------------------------------------
# 提交时间：1970 年前的提交、畸形时间戳
# --------------------------------------------------------------------


def fetch_dated(who: bytes) -> git_refs.RangeChanges:
    """离线取数：have 之上一个空提交（根目录树相同），作者 / 提交者行是 ``who``；范围包里只有这一条提交。"""
    keep = b"100644 keep.txt\0" + TREE_SHA
    have, have_body = commit_on(keep, None)
    want, want_body = commit_on(keep, have, who=who)
    server = FakeUploadPack(
        base=sideband(pack_of(2, pack_object(1, have_body) + pack_object(2, keep))),
        rng=sideband(pack_of(1, pack_object(1, want_body))),
    )
    return run(server, {"have": have, "want": want})


@pytest.mark.parametrize(
    ("who", "epoch", "offset"),
    [
        (b"Dev <dev@example.com> -100 +0000", -100, 0),
        (b"Dev <dev@example.com> -100 -0530", -100, -330),
        (b"Dev <dev@example.com> 8640000000000 +1400", 8640000000000, 840),  # 13 位：量级上限（JS 的 Date 能表示的最后一秒）
        (b"Dev <dev@example.com> -8640000000000 -0530", -8640000000000, -330),  # 量级下限
    ],
    ids=["pre-1970-utc", "pre-1970-minus-0530", "range-max", "range-min"],
)
def test_person_accepts_negative_epoch_and_timestamps_up_to_the_date_range(
    who: bytes, epoch: int, offset: int
) -> None:
    """WHTEST-629：时间戳可带前导 ``-``（1970 年前的提交）；量级上限内的正负两端（WHTEST-697）都收。"""
    assert git_pack._person(who) == ("Dev", "dev@example.com", epoch, offset)


@pytest.mark.parametrize(
    "when",
    [
        b"-9999999999999999999",
        b"9999999999999999999",
        b"-8640000000001",
        b"8640000000001",
        b"9223372036854775807",  # 19 位：64 位时间的上限，WHTEST-629 放行过，WHTEST-697 起越界
    ],
    ids=["extreme-negative", "extreme-positive", "just-under", "just-over", "int64-max"],
)
def test_out_of_range_commit_timestamps_are_protocol_errors(when: bytes) -> None:
    """WHTEST-697：时间戳形态合法、量级越界——同样是协议错。

    前端把秒乘 1000 交给 ``new Date``，它只表示得了 ±8.64e15 毫秒；越界是 Invalid Date，``toISOString`` 抛 RangeError，
    对比详情渲染到就整片崩。越界的值不钳制（钳出来的假时间会落进变更集缓存），直接判协议错。
    """
    with pytest.raises(GitRemoteError) as excinfo:
        git_pack._person(b"Dev <dev@example.com> " + when + b" +0000")
    assert (excinfo.value.code, excinfo.value.data) == ("remote_protocol_error", {})


@pytest.mark.parametrize(
    "when",
    [b"-9999999999999999999", b"9999999999999999999"],
    ids=["extreme-negative", "extreme-positive"],
)
def test_out_of_range_commit_timestamp_in_a_range_is_a_protocol_error(when: bytes) -> None:
    """WHTEST-697：范围包里一条提交的时间戳量级越界——整次取数 ``remote_protocol_error``，这个时间不进结果、不落变更集缓存。"""
    with pytest.raises(GitRemoteError) as excinfo:
        fetch_dated(b"Dev <dev@example.com> " + when + b" +0000")
    assert (excinfo.value.code, excinfo.value.data) == ("remote_protocol_error", {})


@pytest.mark.parametrize(
    "when",
    [b"9" * 5000, b"-" + b"9" * 5000, b"1" * 20, b"-", b"- 100", b"+100", b"1e9", b""],
    ids=["5000-digits", "negative-5000-digits", "20-digits", "sign-only", "sign-space", "plus-sign", "exponent", "missing"],
)
def test_malformed_commit_timestamps_are_protocol_errors(when: bytes) -> None:
    """WHTEST-629：时间戳不是「可选的 ``-`` 加 1–19 位数字」就是协议错。

    5000 位的数字串曾经通过 ``isdigit()``、一路走到 ``int()``，被 Python 的 4300 位上限判错（ValueError）。
    """
    with pytest.raises(GitRemoteError) as excinfo:
        git_pack._person(b"Dev <dev@example.com> " + when)
    assert (excinfo.value.code, excinfo.value.data) == ("remote_protocol_error", {})


def test_pre_1970_commit_in_a_range_does_not_fail_the_fetch() -> None:
    """WHTEST-629：范围里有一条 1970 年前的提交——取数照常成功，时间原样是负的 epoch 秒，不再整次判成协议错。"""
    changes = fetch_dated(b"Dev <dev@example.com> -100 -0530")
    assert [(c.author_time, c.author_offset, c.committer_time, c.committer_offset) for c in changes.commits] == [
        (-100, -330, -100, -330)
    ]
    assert changes.files == () and changes.truncated is False


def test_overlong_commit_timestamp_in_a_range_is_a_protocol_error_not_unreachable() -> None:
    """WHTEST-629：范围包里一条提交的时间戳是 5000 位数字串——远端字节畸形，归 ``remote_protocol_error``（确定性、
    不冷却）；不是 ``remote_unreachable``（那会让同组合 60 秒内不再出站）。"""
    with pytest.raises(GitRemoteError) as excinfo:
        fetch_dated(b"Dev <dev@example.com> " + b"9" * 5000 + b" +0000")
    assert (excinfo.value.code, excinfo.value.data) == ("remote_protocol_error", {})


@pytest.mark.parametrize("tail", [b"100644\0", b"100644 ghost\0" + b"\xaa" * 10], ids=["no-space", "short-sha"])
def test_malformed_tree_in_a_pack_is_a_protocol_error_not_fake_file_changes(tail: bytes) -> None:
    """WHTEST-626：范围包里 want 的根目录树末条目结构非法——整次取数报协议错，不把凭空多出来的路径记成文件变更。"""
    added = [{"path": "ghost", "status": "added"}]
    assert file_dicts(fetch_with_want_tree(b"100644 ghost\0" + TREE_SHA)) == added  # 对照：条目齐全就是一条新增
    try:
        changes = fetch_with_want_tree(tail)
    except GitRemoteError as error:
        assert (error.code, error.data) == ("remote_protocol_error", {})
    else:
        pytest.fail(f"结构非法的树被接受，产出了文件变更：{file_dicts(changes)}")


# --------------------------------------------------------------------
# 文件变更条数的硬上限：解压预算只约束字节数，约束不了结果里的条数
# --------------------------------------------------------------------

WIDE = 100_001  # 默认上限再多一条：宽树用例按默认值构造，不调小上限
BLOB = bytes(range(20))  # 文件条目指向的 blob：filter blob:none 不下 blob，diff 也不看文件条目的 sha


def entry(mode: bytes, name: bytes, sha: bytes) -> bytes:
    """目录树条目：``mode SP name NUL <20 字节 sha>``。"""
    return mode + b" " + name + b"\0" + sha


def files_tree(count: int) -> bytes:
    """``count`` 个文件的目录树：名字是序号的十六进制，互不相同、不含 ``/``。"""
    return b"".join(entry(b"100644", f"{index:x}".encode(), BLOB) for index in range(count))


def packed(*objects: bytes) -> bytes:
    """若干非 delta 对象拼成一个 pack（空字节不是对象），按 side-band 包装成回包。"""
    return sideband(pack_of(sum(1 for obj in objects if obj), b"".join(objects)))


def wide_upload_pack(
    *, files: int = 0, dirs: int = 0, per_dir: int = 1000
) -> tuple[FakeUploadPack, dict[str, Any]]:
    """基线包是根目录树为空的提交 have；范围包是它的子提交 want，根目录树直接放 ``files`` 个文件，或放 ``dirs`` 个
    子目录条目、都指向同一棵有 ``per_dir`` 个文件的树（同一个 sha，包里只有一份）。"""
    have, have_body = commit_on(b"", None)
    if files:
        root, subtree = files_tree(files), b""
    else:
        payload = files_tree(per_dir)
        subtree, sub_sha = pack_object(2, payload), bytes.fromhex(object_sha(b"tree", payload))
        root = b"".join(entry(b"40000", f"d{index:x}".encode(), sub_sha) for index in range(dirs))
    want, want_body = commit_on(root, have)
    base = packed(pack_object(1, have_body), pack_object(2, b""))
    rng = packed(pack_object(1, want_body), pack_object(2, root), subtree)
    return FakeUploadPack(base=base, rng=rng), {"have": have, "want": want}


def test_wide_tree_over_the_file_limit_is_too_large() -> None:
    """宽树放大：回包只有几百 KB，文件变更却一条不少地全建出来（守护实测 1 MB 的树出 3 万条）。超过
    ``MAX_RANGE_FILES`` 即 ``remote_too_large``，与其余预算同一口径：失败、不截断。"""
    error = fails(*wide_upload_pack(files=WIDE))
    assert (error.code, error.data) == ("remote_too_large", {})
    assert git_pack.MAX_RANGE_FILES == WIDE - 1


def test_file_changes_exactly_at_the_limit_are_returned_complete() -> None:
    limit = git_pack.MAX_RANGE_FILES
    changes = run(*wide_upload_pack(files=limit))
    assert len(changes.files) == limit and {f.status for f in changes.files} == {"added"}
    assert changes.files[0].path == "0" and changes.truncated is False
    # 同一棵子树被多个条目引用：每引用一次整棵重记一遍，条数与解压字节数无关（包里只有一千多个条目）
    dirs = limit // 1000
    changes = run(*wide_upload_pack(dirs=dirs, per_dir=1000))
    assert len(changes.files) == limit
    assert len({f.path.partition("/")[0] for f in changes.files}) == dirs
    assert fails(*wide_upload_pack(dirs=dirs + 1, per_dir=1000)).code == "remote_too_large"


def test_recorded_range_at_the_file_limit_is_complete_and_one_less_is_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """录制件里增 / 改 / 删都有：上限恰好等于条数时整份返回，再少一条就 ``remote_too_large``。"""
    data, server = group("linear"), fake("linear")
    monkeypatch.setattr(git_pack, "MAX_RANGE_FILES", len(data["files"]))
    changes = run(server, data)
    assert file_dicts(changes) == data["files"] and changes.truncated is False
    monkeypatch.setattr(git_pack, "MAX_RANGE_FILES", len(data["files"]) - 1)
    assert fails(server, data).code == "remote_too_large"


# --------------------------------------------------------------------
# fetch_commits：浅克隆式取某提交起最近 depth 层的提交
# --------------------------------------------------------------------


class CommitsUploadPack(FakeUploadPack):
    """``fetch_commits`` 的假 upload-pack：唯一的 fetch POST 回 ``pack``（side-band 包装好的回包，如 ``packed()`` 的产物），
    并记录每个请求供断言。"""

    def __init__(self, pack: bytes, advertisement: bytes | None = None) -> None:
        super().__init__(base=b"", rng=b"", advertisement=advertisement if advertisement is not None else ADVERTISEMENT)
        self.pack = pack

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/info/refs"):
            return advertisement_response(self.advertisement)
        assert request.url.path.endswith("/git-upload-pack"), request.url.path
        return result(self.pack)


def chain(count: int) -> list[tuple[str, bytes]]:
    """一条线性提交链（根目录树为空、作者 / 提交者时间同一）：index 0 是根提交，越靠后越新 → [(sha, 对象内容) …]。"""
    commits: list[tuple[str, bytes]] = []
    parent: str | None = None
    for _ in range(count):
        sha, body = commit_on(b"", parent)
        commits.append((sha, body))
        parent = sha
    return commits


def run_commits(server: CommitsUploadPack, *, want: str, depth: int) -> git_refs.RangeChanges:
    # 协议层拿到的 base 是规范化后带 ``.git`` 的请求基址（``git_refs._session`` 的产物）；这里按同一形态构造。
    with httpx.Client(transport=httpx.MockTransport(server), trust_env=False, follow_redirects=False) as client:
        return git_pack.fetch_commits(
            client, httpx.URL(f"{URL}.git"), has_credentials=False, want=want, depth=depth, deadline=FOREVER
        )


def commits_fails(server: CommitsUploadPack, *, want: str, depth: int) -> GitRemoteError:
    with pytest.raises(GitRemoteError) as excinfo:
        run_commits(server, want=want, depth=depth)
    return excinfo.value


def test_fetch_commits_returns_recent_commits_newest_first() -> None:
    root, middle, tip = chain(3)
    server = CommitsUploadPack(packed(pack_object(1, tip[1]), pack_object(1, middle[1]), pack_object(1, root[1])))
    changes = run_commits(server, want=tip[0], depth=3)

    assert [c.sha for c in changes.commits] == [tip[0], middle[0], root[0]]  # 从 want 起按父提交广度优先（新到旧）
    assert changes.files == () and changes.truncated is False  # 到根提交为止：没有更早的历史
    assert [(r.method, r.url.path) for r in server.requests] == [
        ("GET", "/team/repo.git/info/refs"),
        ("POST", "/team/repo.git/git-upload-pack"),
    ]
    get, post = server.requests
    assert get.url.params["service"] == "git-upload-pack"
    assert post.headers["git-protocol"] == "version=2"
    assert post.headers["content-type"] == "application/x-git-upload-pack-request"
    assert post.headers["accept"] == RESULT
    assert b"have " not in post.content  # 浅克隆式：不带 have 行
    assert post.content == (
        b"0012command=fetch\n00010032want " + tip[0].encode() + b"\n000ddeepen 3\n"
        b"0015filter blob:none\n0010no-progress\n0009done\n0000"
    )


def test_fetch_commits_accepts_the_maximum_depth() -> None:
    (tip,) = chain(1)
    server = CommitsUploadPack(packed(pack_object(1, tip[1])))
    changes = run_commits(server, want=tip[0], depth=git_pack.MAX_COMMIT_DEPTH)
    assert [c.sha for c in changes.commits] == [tip[0]] and changes.truncated is False
    assert b"deepen 1000\n" in server.requests[1].content


def test_fetch_commits_at_the_shallow_boundary_is_truncated() -> None:
    """``deepen`` 截断的边界：包里有提交引用了包外的父提交 → ``truncated=True``（更早的历史没取）。"""
    root, middle, tip = chain(3)
    server = CommitsUploadPack(packed(pack_object(1, tip[1]), pack_object(1, middle[1])))
    changes = run_commits(server, want=tip[0], depth=2)
    assert [c.sha for c in changes.commits] == [tip[0], middle[0]]
    assert changes.truncated is True and changes.files == ()  # middle 的父提交不在包里


@pytest.mark.parametrize(
    "info",
    [
        pytest.param(advertisement(b"version 2\n", b"fetch=shallow wait-for-done\n"), id="no-filter"),
        pytest.param(advertisement(b"version 2\n", b"fetch=shallow filter\n", b"object-format=sha256\n"), id="sha256"),
        pytest.param(advertisement(b"0" * 40 + b" HEAD\0multi_ack thin-pack\n"), id="v0"),
        pytest.param(advertisement(b"version 2\n"), id="no-fetch-command"),
    ],
)
def test_fetch_commits_without_required_capabilities_never_posts(info: bytes) -> None:
    """能力协商与 ``fetch_range`` 同一套：缺 ``filter`` / ``shallow`` / v2 / sha1 都不发 POST。"""
    middle, tip = chain(3)[1:]
    server = CommitsUploadPack(packed(pack_object(1, tip[1]), pack_object(1, middle[1])), advertisement=info)
    error = commits_fails(server, want=tip[0], depth=2)
    assert (error.code, error.data) == ("remote_fetch_unsupported", {})
    assert [r.method for r in server.requests] == ["GET"]  # 能力协商不过，一次 POST 都不发


@pytest.mark.parametrize("depth", [0, -1, 1001, True, "3", 2.0, None])
def test_fetch_commits_rejects_out_of_range_depths_without_outbound(depth: object) -> None:
    """``depth`` 不是 1–``MAX_COMMIT_DEPTH`` 的整数（``bool`` 不算）→ ``ValueError``，一次请求都不发。"""
    (tip,) = chain(1)
    server = CommitsUploadPack(packed(pack_object(1, tip[1])))
    with pytest.raises(ValueError):
        run_commits(server, want=tip[0], depth=depth)  # type: ignore[arg-type]
    assert server.requests == []  # 零出站


def test_fetch_commits_without_the_wanted_commit_is_a_protocol_error() -> None:
    """回包里没有 ``want`` 的提交（这里给一个合法的空包）：服务端没按 deepen / filter 回包，协议错。"""
    (tip,) = chain(1)
    server = CommitsUploadPack(packed())
    assert commits_fails(server, want=tip[0], depth=1).code == "remote_protocol_error"
