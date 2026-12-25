"""按单条提交取改动（``git_refs.fetch_commit_changes`` / ``git_pack.fetch_commit_diff``）。

全部不联网：出站一律 ``httpx.MockTransport``，回包是本机 git ``upload-pack --stateless-rpc`` 的原始输出
（``tests/fixtures/git_refs/packs/commit-*/``，由 ``gen_commit_packs.py`` 离线生成；期望值由 ``git diff --numstat
--name-status -M100%`` 生成）。假服务端按请求体里的 ``want`` / ``have`` / ``filter`` 行路由到对应回包，并记录每次
POST 的形状（探测恒带 ``deepen 1`` 与 ``filter blob:none``；带 have 的内容请求不带 filter；旧侧对首父的父做排除）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from wharttest_services import git_refs
from wharttest_services.git_refs import GitRemoteError, OutboundPolicy, UrlValidationError

from tests.test_git_refs import ADV, RESULT, fake_dns  # noqa: F401 - autouse 的假 DNS 夹具

PACKS = Path(__file__).parent / "fixtures" / "git_refs" / "packs"
URL = "https://github.com/team/repo"
NOW = time.monotonic
FOREVER = NOW() + 3600
GROUPS = ("commit-amdr", "commit-many", "commit-merge", "commit-second", "commit-root")


def group(name: str) -> dict[str, Any]:
    return json.loads((PACKS / name / "expected.json").read_text(encoding="utf-8"))


class CommitPackServer:
    """按单提交取改动的 2-4 次 POST 路由回包夹具；``distort`` 可把某一笔换掉（服务端没按协议回包的情形）。"""

    def __init__(self, name: str, *, distort: str | None = None) -> None:
        self.name = name
        self.distort = distort
        self.posts: list[tuple[str, str | None, bool, bool]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return httpx.Response(200, headers={"Content-Type": ADV}, content=(PACKS / "info-refs.bin").read_bytes())
        assert request.url.path.endswith("/git-upload-pack")
        body = request.content
        want = have = None
        blob_filter = deepen = False
        pos = 0
        while pos < len(body):
            length = int(body[pos : pos + 4], 16)
            if length <= 2:
                pos += 4
                continue
            payload = body[pos + 4 : pos + length]
            pos += length
            line = payload.rstrip(b"\n")
            if line.startswith(b"want "):
                want = line[5:].decode("ascii")
            elif line.startswith(b"have "):
                have = line[5:].decode("ascii")
            elif line.startswith(b"deepen"):
                deepen = True
            elif line.startswith(b"filter"):
                blob_filter = True
        self.posts.append((want, have, blob_filter, deepen))
        if self.distort is not None and len(self.posts) == self.distort_index:
            return self.response(self.distort_file)
        return self.response(self.route(want, have, blob_filter))

    @property
    def data(self) -> dict[str, Any]:
        return group(self.name)

    @property
    def tip(self) -> str:
        return self.data["commit"]["sha"]

    @property
    def first_parent(self) -> str | None:
        parents = self.data["commit"]["parents"]
        return parents[0] if parents else None

    @property
    def grandparent(self) -> str | None:
        return self.data["commit"].get("grandparent")

    @property
    def distort_index(self) -> int:
        return int((self.distort or "").split(":")[0])

    @property
    def distort_file(self) -> str:
        return (self.distort or "").split(":", 1)[1]

    def route(self, want: str | None, have: str | None, blob_filter: bool) -> str:
        if want == self.tip and blob_filter and have is None:
            return "probe.bin"
        if self.first_parent is not None and want == self.tip and have == self.first_parent:
            return "newside.bin"
        if self.first_parent is not None and want == self.first_parent and blob_filter and have is None:
            return "oldtree.bin"
        if self.first_parent is not None and want == self.first_parent and have == self.grandparent:
            return "oldside.bin"
        if self.first_parent is not None and want == self.first_parent and have is None and not blob_filter:
            return "oldside.bin"  # 首父是根提交：旧侧退化为首父的完整快照
        if want == self.tip and have is None and not blob_filter:
            return "snapshot.bin"
        raise AssertionError(f"unrouted fetch: want={want} have={have} filter={blob_filter}")

    def response(self, name: str) -> httpx.Response:
        raw = (PACKS / self.name / name).read_bytes()
        return httpx.Response(200, headers={"Content-Type": RESULT}, content=raw)


class ErrServer:
    """upload-pack 直接回 ``ERR`` 明文行（提交在远端不存在）。"""

    def __init__(self) -> None:
        self.posts = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/info/refs"):
            return httpx.Response(200, headers={"Content-Type": ADV}, content=(PACKS / "info-refs.bin").read_bytes())
        self.posts += 1
        from tests.test_git_refs import pkt

        return httpx.Response(
            200, headers={"Content-Type": RESULT}, content=pkt(b"ERR access denied or not existing object")
        )


def run(server: CommitPackServer | ErrServer, commit: str) -> git_refs.CommitDiff:
    return git_refs.fetch_commit_changes(
        URL, commit=commit, policy=OutboundPolicy(), transport=httpx.MockTransport(server)
    )


def wire_files(diff: git_refs.CommitDiff) -> list[dict[str, Any]]:
    out = []
    for change in diff.files:
        item: dict[str, Any] = {
            "path": change.path,
            "status": change.status,
            "additions": change.additions,
            "deletions": change.deletions,
            "binary": change.binary,
            "sizeBefore": change.size_before,
            "sizeAfter": change.size_after,
        }
        if change.previous_path is not None:
            item["previousPath"] = change.previous_path
        out.append(item)
    return out


@pytest.mark.parametrize("name", GROUPS)
def test_commit_diff_matches_git(name: str) -> None:
    """五个场景的文件级差异与 ``git diff --numstat --name-status -M100%`` 完全一致（A/M/D/R、增删行数、
    二进制前后大小）；文本文件有统一 diff、二进制不出 patch。"""
    server = CommitPackServer(name)
    data = group(name)
    diff = run(server, data["commit"]["sha"])
    assert wire_files(diff) == data["files"]
    assert diff.commit.sha == data["commit"]["sha"]
    assert diff.commit.summary == data["commit"]["title"]
    assert diff.commit.committer_time == data["commit"]["committedAt"]
    assert diff.parent == data["commit"]["parents"][0] if data["commit"]["parents"] else diff.parent is None
    for change in diff.files:
        if change.binary:
            assert change.patch is None and change.additions == 0 and change.deletions == 0
        else:
            assert change.patch is not None
            assert change.patch.startswith("diff --git a/")
            assert "@@" in change.patch or change.status == "R"


def test_request_shapes_and_order() -> None:
    """四次 POST 的形状固定：探测（deepen 1 + blob:none）→ 新侧（have 首父，不带 filter）→ 首父的树
    （deepen 1 + blob:none）→ 旧侧（have 首父的父，不带 filter）；每笔都带 deepen 1，不带 deepen 会拖进
    整条祖先历史。"""
    server = CommitPackServer("commit-amdr")
    run(server, server.tip)
    assert server.posts == [
        (server.tip, None, True, True),
        (server.tip, server.first_parent, False, True),
        (server.first_parent, None, True, True),
        (server.first_parent, server.grandparent, False, True),
    ]


def test_root_commit_fetches_two_posts_and_all_added() -> None:
    """根提交没有父：探测 + 完整快照两笔，全部文件按新增算。"""
    server = CommitPackServer("commit-root")
    diff = run(server, server.tip)
    assert diff.parent is None
    assert [change.status for change in diff.files] == ["A", "A"]
    assert len(server.posts) == 2


def test_second_commit_falls_back_to_parent_snapshot() -> None:
    """首父是根提交（没有更早的一层）：旧侧退化为首父的完整快照，被改的旧内容照样可比。"""
    server = CommitPackServer("commit-second")
    diff = run(server, server.tip)
    assert wire_files(diff) == group("commit-second")["files"]
    assert server.posts[-1] == (server.first_parent, None, False, True)


def test_merge_commit_diffs_by_first_parent_only() -> None:
    """合并提交只与首父比：side.txt 是新增，第二父一侧之外的 trunk 改动不再出现。"""
    server = CommitPackServer("commit-merge")
    diff = run(server, server.tip)
    assert [change.path for change in diff.files] == ["side.txt"]
    assert server.posts[1] == (server.tip, server.first_parent, False, True)  # have 是首父，不是第二父


def test_missing_parent_tree_is_a_protocol_error() -> None:
    """服务端没按 deepen 回包（第 3 笔该回首父的树却回探测包）：协议错，不静默少算文件。"""
    server = CommitPackServer("commit-amdr", distort="3:probe.bin")
    with pytest.raises(GitRemoteError) as excinfo:
        run(server, server.tip)
    assert excinfo.value.code == "remote_protocol_error"
    assert len(server.posts) == 3


def test_missing_parent_commit_is_a_protocol_error() -> None:
    """第 3 笔回了空包（首父的提交对象不在包里）：同样协议错。"""
    server = CommitPackServer("commit-amdr", distort="3:empty.bin")
    (PACKS / "commit-amdr" / "empty.bin").write_bytes(b"")
    try:
        with pytest.raises(GitRemoteError) as excinfo:
            run(server, server.tip)
        assert excinfo.value.code == "remote_protocol_error"
    finally:
        (PACKS / "commit-amdr" / "empty.bin").unlink()


def test_commit_missing_remote_maps_to_client_error() -> None:
    """远端拒绝这次 want（``ERR`` 明文行）→ ``remote_client_error``，服务层映射成「远端没有这个提交」。"""
    server = ErrServer()
    with pytest.raises(GitRemoteError) as excinfo:
        run(server, "1" * 40)
    assert excinfo.value.code == "remote_client_error"
    assert server.posts == 1  # 探测被拒就停，不出后续请求


@pytest.mark.parametrize("sha", ["", "short", "z" * 40, "1" * 39, "1" * 41])
def test_invalid_commit_sha_never_goes_outbound(sha: str) -> None:
    server = ErrServer()
    with pytest.raises(ValueError):
        run(server, sha)
    assert server.posts == 0


def test_sha256_repo_oid_is_reported_unsupported() -> None:
    server = ErrServer()
    with pytest.raises(GitRemoteError) as excinfo:
        run(server, "a" * 64)
    assert excinfo.value.code == "remote_fetch_unsupported"
    assert server.posts == 0


def test_url_validation_error_zero_outbound() -> None:
    with pytest.raises(UrlValidationError):
        git_refs.fetch_commit_changes(
            "https://", commit="1" * 40, policy=OutboundPolicy(), transport=httpx.MockTransport(ErrServer())
        )


def test_exact_rename_pairs_and_patch_headers() -> None:
    """精确重命名按 blob 哈希配对：``R`` + ``previousPath``，补丁头是 rename from/to（无正文 hunk）。"""
    diff = run(CommitPackServer("commit-amdr"), group("commit-amdr")["commit"]["sha"])
    renamed = next(change for change in diff.files if change.status == "R")
    assert (renamed.path, renamed.previous_path) == ("src/main.py", "src/app.py")
    assert renamed.additions == 0 and renamed.deletions == 0
    assert renamed.patch is not None
    assert "rename from src/app.py" in renamed.patch and "rename to src/main.py" in renamed.patch
    assert "@@" not in renamed.patch


def test_text_patch_carries_content_and_no_newline_marker() -> None:
    """文本补丁带完整 hunk 正文；最后一行没有换行符时按 git 的写法补标记行。"""
    diff = run(CommitPackServer("commit-amdr"), group("commit-amdr")["commit"]["sha"])
    modified = next(change for change in diff.files if change.path == "docs/readme.md")
    assert modified.additions == 2 and modified.deletions == 1
    assert "@@ -1,3 +1,4 @@" in (modified.patch or "")
    assert "+line two changed" in (modified.patch or "")
