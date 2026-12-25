"""packfile 与 side-band 解析：从 ``git-upload-pack`` 的 fetch 回包里取提交与树，算出两个提交之间的提交清单与文件变更。

只依赖标准库与 ``git_refs`` 的传输原语（``_request`` / ``_pkt_lines`` / ``GitRemoteError``）；不入库、不碰服务状态、
不用 git 二进制。远端字节处处设界：pack 体积与绝对截止时间在传输层（``git_refs``），对象总数、单个对象解压上限、
解压总量、文件变更条数、varint 字节数、delta 链深、目录树嵌套深度在这里；范围内提交数超过上限只截断
（``RangeChanges.truncated``）。
blob 只识别类型不保留内容（``parse_pack(..., keep_blobs=True)`` 才保留 blob 载荷，供按单条提交取改动生成 diff 用）；
范围比较不做行级 diff、不识别重命名（重命名表现为一删一增）。

协议只走 v2：能力通告的 ``fetch`` 里没有 ``filter`` 或 ``shallow``、或 object-format 不是 sha1 即 ``remote_fetch_unsupported``。
两次 POST：
- 基线：``want <have>`` + ``deepen 1``——拿到 have 的提交、根目录树及其全部子树（``blob:none`` 不下 blob）；
  回包带 ``shallow-info`` 段（``shallow <oid>`` 行）与 ``packfile`` 段。
- 范围：``want <want>`` + ``have <have>``——拿到范围内全部提交与变化的树；不请求 ``thin-pack``，包自洽；
  也不请求 ``ofs-delta``，git 服务端因此回 REF_DELTA，解析器两种 delta 都支持。
取某引用最近的提交（``fetch_commits``）共用同一套能力协商，只要一次 POST：``want <tip>`` + ``deepen <depth>`` +
``filter blob:none`` + ``no-progress`` + ``done``——浅克隆式取 tip 起最近 depth 层的提交清单（``files`` 恒为空，
``truncated`` 表示还有更早的历史没取）。
按单条提交取改动（``fetch_commit_diff``，父未知先取提交对象解析）用 2-4 次 POST，探测恒在第一笔：
- 探测：``want <commit>`` + ``deepen 1`` + ``filter blob:none``——``deepen 1`` 只到提交本身（父在浅边界外），
  拿到提交对象（解析出首父与根树）和它的全部子树；没有父（根提交）→ 再取一次不带 ``filter`` 的完整快照，
  所有文件按新增算。
- 新侧内容：``want <commit>`` + ``have <首父>`` + ``deepen 1``（不带 filter）——首父可达的对象全被 have 排除，
  剩下的正是这个提交改到的新 blob 与变化的子树；``deepen 1`` 把合并提交另一条父链的整段历史截在边界外。
- 首父的树：``want <首父>`` + ``deepen 1`` + ``filter blob:none``——拿到首父提交对象（树 sha 在它身上）与它的
  全部子树；两棵树重合的子树是同一个对象（探测包里已有），两包合并必覆盖两棵完整的树。
- 旧侧内容：``want <首父>`` + ``have <首父的父>`` + ``deepen 1``（不带 filter）——被删 / 被改路径的旧 blob
  可从首父（经由提交）可达，对提交做 have 排除拿不到它们（``want <首父> + have <commit>`` 恒为空包：可达性
  沿父链单向包含），必须再退一层、对首父的父做 have 排除；``deepen 1`` 把首父自己的改动圈在浅边界内，
  不把更早的历史拖进来。首父是根提交（没有更早的一层）→ 退不成 have，直接取一次首父的完整快照（根提交的
  树都很小）。协议不支持按 oid 点名要 blob（那要 ``allow-any-sha1-in-want``，各家托管开关不一），
  这是既有能力集里传输量最小的取法。
diff 按两棵树逐路径比对 blob 哈希：A / M / D，删除与新增里同哈希的对成对记 R（精确重命名，``previousPath`` 是
旧路径）；文本文件用标准库 difflib 生成统一 diff（git 风格 ``diff --git`` 头 + 模式行），二进制文件不出 patch、
只给前后大小。
回包按 side-band-64k 多路复用：band 1 拼成 packfile、band 2 进度丢弃、band 3 是远端错误（文本不进异常）；
``ERR`` 开头的明文行是服务端拒绝请求（``remote_client_error``）。
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import time
import zlib
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from .git_refs import (
    GIT_PROTOCOL_V2,
    MAX_COMMIT_DEPTH,
    MAX_PACK_BYTES,
    PKT_DATA,
    PKT_FLUSH,
    REQUEST_CONTENT_TYPE,
    RESULT_CONTENT_TYPE,
    Commit,
    CommitDiff,
    CommitDiffFile,
    FileChange,
    GitRemoteError,
    RangeChanges,
    RangeReversedError,
    RepoFileContent,
    RepoTree,
    RepoTreeEntry,
    _capabilities,
    _pkt,
    _pkt_lines,
    _Refs,
    _request,
)

logger = logging.getLogger("wharttest.git_refs")

__all__ = [
    "MAX_COMMIT_DEPTH",
    "MAX_DELTA_DEPTH",
    "MAX_EXPANDED_BYTES",
    "MAX_OBJECT_BYTES",
    "MAX_PACK_OBJECTS",
    "MAX_RANGE_COMMITS",
    "MAX_RANGE_FILES",
    "CommitDiff",
    "Object",
    "commit_diff",
    "demux",
    "fetch_commit_diff",
    "fetch_commits",
    "fetch_range",
    "parse_pack",
    "range_changes",
]

# ---- 第二档预算：对不可信字节的硬上限（超出即失败，不截断）----
MAX_PACK_OBJECTS = 100_000  # 单个 pack 的对象总数（头部声明值）
MAX_OBJECT_BYTES = 4 * 1024 * 1024  # 单个对象解压后的字节数
MAX_EXPANDED_BYTES = 128 * 1024 * 1024  # 单个 pack 解压后的总字节数（防 zlib 炸弹）
MAX_RANGE_FILES = 100_000  # 两个根目录树之间的文件变更条数：解压总量约束不了它（同一棵子树每被引用一次就整棵重记一遍）
MAX_DELTA_DEPTH = 50  # delta 链深（与 git 打包默认一致）
_MAX_TREE_DEPTH = 64  # 目录树嵌套深度（git 路径上限 4096 字符，正常仓库远到不了）
# 三处 varint（对象头 / OFS_DELTA 偏移 / delta 长度）的字节数上限，含首字节：合法值 4 字节就到顶。续位不设上限时
# 大整数逐轮左移、耗时随头长平方增长（实测 400KB 头 12.7 秒），恶意服务端能靠一个长头把出站线程占死
_MAX_VARINT_BYTES = 8
# 提交时间戳的十进制位数上限（不含前导 ``-``）：git 的时间是 64 位整数，最多 19 位。转 int 之前先卡位数——更长的
# 数字串会被 Python 的 4300 位上限判错（ValueError），_run 把这类异常归成 remote_unreachable，还连坐 60 秒组合冷却
_MAX_STAMP_DIGITS = 19
# 提交时间戳的量级上限（epoch 秒）：前端把秒乘 1000 交给 JS 的 Date，而 Date 只表示得了 ±8.64e15 毫秒——越界就是 Invalid Date，
# 对比详情渲染时 toISOString 抛 RangeError、整页白屏。值随变更集落缓存、跨刷新持续，所以在这头判协议错
# 而不是钳制（钳出来的假时间同样会落库）；现实的提交时间离这个量级十几个数量级
_MAX_EPOCH_SECONDS = 8_640_000_000_000
# ---- 软上限：范围内提交数超过只保留从 want 起广度优先的前 N 条，并置 truncated ----
MAX_RANGE_COMMITS = 10_000

_INFLATE_CHUNK = 64 * 1024
# pack 对象类型：1 commit / 2 tree / 3 blob / 4 tag / 6 OFS_DELTA / 7 REF_DELTA（5 保留、非法）
_OBJ_COMMIT, _OBJ_TREE, _OBJ_BLOB, _OBJ_TAG, _OBJ_OFS_DELTA, _OBJ_REF_DELTA = 1, 2, 3, 4, 6, 7
_KIND_NAMES = {_OBJ_COMMIT: b"commit", _OBJ_TREE: b"tree", _OBJ_BLOB: b"blob", _OBJ_TAG: b"tag"}
_TREE_MODE = b"40000"
_GITLINK_MODE = b"160000"
_ADDED, _MODIFIED, _DELETED = "added", "modified", "deleted"
_AD, _MD, _DL, _RN = "A", "M", "D", "R"  # 单提交文件级差异的状态字母（契约口径）
_BINARY_WINDOW = 8192  # 二进制探测窗口：前 8 KiB 出现 NUL 即按二进制处理（与 git 的启发式一致）
_HEX40 = frozenset(b"0123456789abcdef")


@dataclass(frozen=True)
class Object:
    """pack 里的一个对象：``kind`` 取 ``_OBJ_*``；blob 的 ``payload`` 缺省为空（只识别类型），
    ``parse_pack(..., keep_blobs=True)`` 才保留（供单提交 diff 生成补丁用，总量仍受解压预算约束）。"""

    kind: int
    payload: bytes


def _protocol_error() -> GitRemoteError:
    return GitRemoteError("remote_protocol_error")


# ====================================================================
# side-band 多路复用
# ====================================================================


def demux(buf: bytes, deadline: float) -> bytes:
    """fetch 回包 → packfile 字节。

    side-band 开始前的明文行（``shallow-info`` / ``wanted-refs`` / ``packfile`` 段头、``shallow <oid>``）与段间的
    delim / flush 一律跳过；开始后只收 band 1，band 2 丢弃，band 3 是远端错误（文本丢弃），flush 结束。
    ``ERR`` 开头的明文行是服务端拒绝请求（如 want 不是它的引用可达对象），同样不回显文本。
    """
    chunks: list[bytes] = []
    started = False
    for kind, payload in _pkt_lines(buf, deadline):
        if kind != PKT_DATA:
            if kind == PKT_FLUSH and started:
                break
            if started:
                raise _protocol_error()
            continue
        band, data = payload[:1], payload[1:]
        if band == b"\x01":
            started = True
            chunks.append(data)
        elif band == b"\x02":
            started = True
        elif band == b"\x03":
            logger.info("git pack: remote reported a sideband error (%d bytes)", len(data))
            raise _protocol_error()
        elif started:
            raise _protocol_error()
        elif payload.startswith(b"ERR "):
            logger.info("git pack: remote rejected the fetch request (%d bytes)", len(payload))
            raise GitRemoteError("remote_client_error")
    return b"".join(chunks)


# ====================================================================
# packfile
# ====================================================================


class _Budget:
    """解析期间的绝对截止时间与解压总量。"""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.expanded = 0

    def charge(self, size: int) -> None:
        self.expanded += size
        if self.expanded > MAX_EXPANDED_BYTES:
            raise GitRemoteError("remote_too_large")


def _object_id(kind: int, payload: bytes) -> str:
    header = _KIND_NAMES[kind] + b" " + str(len(payload)).encode("ascii") + b"\0"
    return hashlib.sha1(header + payload, usedforsecurity=False).hexdigest()


def _varint(data: bytes, pos: int, bits: int) -> tuple[int, int, int]:
    """小端 base-128 varint：首字节低 ``bits`` 位起步、续位每字节 7 位；返回 (首字节, 值, 之后的位置)。

    最多读 ``_MAX_VARINT_BYTES`` 字节，读满仍是续位即协议错误：不设上限时耗时随头长平方增长。
    """
    first = byte = data[pos]
    value, shift = first & ((1 << bits) - 1), bits
    limit = pos + _MAX_VARINT_BYTES
    pos += 1
    while byte & 0x80:
        if pos == limit:
            raise _protocol_error()
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
    return first, value, pos


def _object_header(data: bytes, pos: int) -> tuple[int, int, int]:
    """对象头：高 3 位类型、低 4 位起始长度，后续字节每字节 7 位（小端）。"""
    first, size, pos = _varint(data, pos, 4)
    return (first >> 4) & 0x7, size, pos


def _ofs_delta_base(data: bytes, pos: int, start: int) -> tuple[int, int]:
    """OFS_DELTA 的基对象在包内 ``start - offset`` 处（一定更靠前）；偏移是大端 base-128，字节数上限同对象头。"""
    byte = data[pos]
    offset, limit = byte & 0x7F, pos + _MAX_VARINT_BYTES
    pos += 1
    while byte & 0x80:
        if pos == limit:
            raise _protocol_error()
        byte = data[pos]
        pos += 1
        offset = ((offset + 1) << 7) | (byte & 0x7F)
    base = start - offset
    if base < 12:
        raise _protocol_error()
    return base, pos


def _inflate(data: bytes, pos: int, size: int, end: int, budget: _Budget) -> tuple[bytes, int]:
    """从 ``pos`` 流式解一个 zlib 流，输出恰好 ``size`` 字节；返回 (内容, 流结束后的位置)。"""
    if size > MAX_OBJECT_BYTES:
        raise GitRemoteError("remote_too_large")
    decompressor = zlib.decompressobj()
    out = bytearray()
    try:
        while not decompressor.eof:
            if time.monotonic() > budget.deadline:
                raise GitRemoteError("remote_unreachable")
            if pos >= end:
                raise _protocol_error()
            piece = data[pos : min(pos + _INFLATE_CHUNK, end)]
            out += decompressor.decompress(piece, _INFLATE_CHUNK)
            if len(out) > size:
                raise _protocol_error()  # 解出的比声明的多
            pos += len(piece) - len(decompressor.unconsumed_tail) - len(decompressor.unused_data)
    except zlib.error:
        raise _protocol_error() from None
    if len(out) != size:
        raise _protocol_error()  # 解完比声明的少
    budget.charge(size)
    return bytes(out), pos


def _delta_size(delta: bytes, pos: int) -> tuple[int, int]:
    _, size, pos = _varint(delta, pos, 7)
    return size, pos


def _apply_delta(base: bytes, delta: bytes) -> bytes:
    """git delta 格式：源长、目标长（小端 base-128），然后是一串复制 / 插入指令。"""
    try:
        pos = 0
        source, pos = _delta_size(delta, pos)
        target, pos = _delta_size(delta, pos)
        if source != len(base):
            raise _protocol_error()
        if target > MAX_OBJECT_BYTES:
            raise GitRemoteError("remote_too_large")
        out = bytearray()
        while pos < len(delta):
            op = delta[pos]
            pos += 1
            if op & 0x80:  # 复制：偏移与长度各字节由低位掩码指示，长度 0 表示 65536
                cp_off = 0
                for bit, shift in ((0x01, 0), (0x02, 8), (0x04, 16), (0x08, 24)):
                    if op & bit:
                        cp_off |= delta[pos] << shift
                        pos += 1
                cp_size = 0
                for bit, shift in ((0x10, 0), (0x20, 8), (0x40, 16)):
                    if op & bit:
                        cp_size |= delta[pos] << shift
                        pos += 1
                cp_size = cp_size or 0x10000
                if cp_off + cp_size > len(base):
                    raise _protocol_error()
                out += base[cp_off : cp_off + cp_size]
            elif op:  # 插入：后面 op 字节字面量
                if pos + op > len(delta):
                    raise _protocol_error()
                out += delta[pos : pos + op]
                pos += op
            else:
                raise _protocol_error()
            if len(out) > target:
                raise _protocol_error()
        if len(out) != target:
            raise _protocol_error()
        return bytes(out)
    except IndexError:
        raise _protocol_error() from None


def parse_pack(data: bytes, deadline: float, *, keep_blobs: bool = False) -> dict[str, Object]:
    """packfile（自洽、非 thin）→ ``{sha: Object}``。

    先验头（``PACK``、版本 2 / 3、对象数）与尾校验和，再按头部条数逐对象：读头、流式解压、算 SHA-1；delta 的
    基对象必须已在包里且先于 delta 出现（git 打包保证，thin pack 不在此列），就地还原后再算 SHA-1。
    ``keep_blobs=True`` 保留 blob 的解压内容（单提交 diff 要用它生成补丁；每个 blob 仍受 ``MAX_OBJECT_BYTES``、
    全包仍受 ``MAX_EXPANDED_BYTES`` 约束）。
    """
    if len(data) < 32 or data[:4] != b"PACK" or int.from_bytes(data[4:8], "big") not in (2, 3):
        raise _protocol_error()
    count = int.from_bytes(data[8:12], "big")
    if count > MAX_PACK_OBJECTS:
        raise GitRemoteError("remote_too_large")
    if hashlib.sha1(data[:-20], usedforsecurity=False).digest() != data[-20:]:
        raise _protocol_error()
    budget = _Budget(deadline)
    end = len(data) - 20
    pos = 12
    by_offset: dict[int, tuple[str, int, bytes, int]] = {}  # 对象起点 → (sha, 类型, 内容, delta 链深)
    by_sha: dict[str, tuple[str, int, bytes, int]] = {}
    objects: dict[str, Object] = {}
    try:
        for _ in range(count):
            if pos >= end:
                raise _protocol_error()
            if time.monotonic() > budget.deadline:  # 对象头与偏移 varint 的读取也在截止时间内
                raise GitRemoteError("remote_unreachable")
            start = pos
            kind, size, pos = _object_header(data, pos)
            base: tuple[str, int, bytes, int] | None
            if kind == _OBJ_OFS_DELTA:
                base_offset, pos = _ofs_delta_base(data, pos, start)
                base = by_offset.get(base_offset)
            elif kind == _OBJ_REF_DELTA:
                base_sha, pos = data[pos : pos + 20].hex(), pos + 20
                base = by_sha.get(base_sha)
            elif kind in _KIND_NAMES:
                base = None
            else:
                raise _protocol_error()
            body, pos = _inflate(data, pos, size, end, budget)
            if base is None:
                if kind not in _KIND_NAMES:
                    raise _protocol_error()
                actual, payload, depth = kind, body, 0
            else:
                actual, payload, depth = base[1], _apply_delta(base[2], body), base[3] + 1
                if depth > MAX_DELTA_DEPTH:
                    raise _protocol_error()
                budget.charge(len(payload))
            sha = _object_id(actual, payload)
            record = (sha, actual, payload, depth)
            by_offset[start] = by_sha[sha] = record
            objects[sha] = Object(actual, payload if keep_blobs or actual != _OBJ_BLOB else b"")
    except IndexError:
        raise _protocol_error() from None
    if pos != end:
        raise _protocol_error()  # 头部条数之后还有字节，或最后一个对象越过了校验和
    return objects


# ====================================================================
# 提交与目录树
# ====================================================================


def _person(value: bytes) -> tuple[str, str, int, int]:
    """``Name <email> 1795140004 +08:00`` → (name, email, epoch 秒, 时区偏移分钟)。

    时间戳是可选的前导 ``-`` 加 1–19 位数字，量级不超过 ``_MAX_EPOCH_SECONDS``：1970 年前的提交是负的 epoch 秒，照常解析
    （拒绝它，一条这样的提交就让整个仓库取不了数）；其余形态是协议错。
    """
    name, lt, rest = value.partition(b"<")
    email, gt, when = rest.partition(b">")
    if not lt or not gt:
        raise _protocol_error()
    stamp, _, zone = when.lstrip(b" ").partition(b" ")
    digits = stamp[1:] if stamp[:1] == b"-" else stamp
    if (
        not digits.isdigit()
        or len(digits) > _MAX_STAMP_DIGITS
        or len(zone) != 5
        or zone[:1] not in b"+-"
        or not zone[1:].isdigit()
    ):
        raise _protocol_error()
    epoch = int(stamp)
    if not -_MAX_EPOCH_SECONDS <= epoch <= _MAX_EPOCH_SECONDS:
        raise _protocol_error()
    return (
        name.rstrip(b" ").decode("utf-8", "replace"),
        email.decode("utf-8", "replace"),
        epoch,
        (-1 if zone[:1] == b"-" else 1) * (int(zone[1:3]) * 60 + int(zone[3:5])),
    )


def _oid(raw: bytes) -> str:
    if len(raw) != 40 or not set(raw) <= _HEX40:
        raise _protocol_error()
    return raw.decode("ascii")


def _parse_commit(sha: str, payload: bytes) -> tuple[Commit, str]:
    """commit 对象 → (Commit, 根目录树 sha)。续行（gpgsig 等）跳过；tree / author / committer 缺一不可。"""
    head, sep, message = payload.partition(b"\n\n")
    if not sep:
        raise _protocol_error()
    tree = author = committer = None
    parents: list[str] = []
    for line in head.split(b"\n"):
        if line.startswith(b" "):
            continue
        key, _, value = line.partition(b" ")
        if key == b"tree":
            tree = _oid(value)
        elif key == b"parent":
            parents.append(_oid(value))
        elif key == b"author":
            author = _person(value)
        elif key == b"committer":
            committer = _person(value)
    if tree is None or author is None or committer is None:
        raise _protocol_error()
    commit = Commit(
        sha=sha,
        parents=tuple(parents),
        author_name=author[0],
        author_email=author[1],
        author_time=author[2],
        author_offset=author[3],
        committer_name=committer[0],
        committer_email=committer[1],
        committer_time=committer[2],
        committer_offset=committer[3],
        summary=message.split(b"\n", 1)[0].decode("utf-8", "replace")[:300],
    )
    return commit, tree


def _tree_entries(payload: bytes) -> dict[bytes, tuple[bytes, str]]:
    """tree 对象 → {名字: (mode, sha)}；条目是 ``mode SP name NUL <20 字节 sha>``。"""
    entries: dict[bytes, tuple[bytes, str]] = {}
    pos = 0
    while pos < len(payload):
        space, nul = payload.find(b" ", pos), payload.find(b"\0", pos)
        # 分隔符找不到时 find 回 -1，负下标让切片从尾部起算：b"100644\0" 会凑出一条假条目。先卡位置再切
        if not pos < space < nul:
            raise _protocol_error()
        mode, name, raw = payload[pos:space], payload[space + 1 : nul], payload[nul + 1 : nul + 21]
        if (
            len(raw) != 20  # sha 不足 20 字节：切片到对象末尾静默截短
            or set(mode) - set(b"01234567")
            or not name
            or b"/" in name
            or name in entries
        ):
            raise _protocol_error()
        entries[name] = (mode, raw.hex())
        pos = nul + 21
    return entries


def _tree(objects: Mapping[str, Object], sha: str) -> dict[bytes, tuple[bytes, str]]:
    obj = objects.get(sha)
    if obj is None or obj.kind != _OBJ_TREE:
        raise _protocol_error()  # diff 需要的树不在两个包里：服务端没按 deepen 1 / filter 回包
    return _tree_entries(obj.payload)


def _record(out: list[FileChange], path: str, status: str) -> None:
    """记一条文件变更。条数是解压预算管不到的放大面（每条结果对象比它在树里的字节大得多，子树重复引用时更是
    与字节数无关），所以按条数另设硬上限：超出的那一条不落进结果，整个范围按 ``remote_too_large`` 失败。"""
    if len(out) >= MAX_RANGE_FILES:
        raise GitRemoteError("remote_too_large")
    out.append(FileChange(path, status))


def _collect(
    objects: Mapping[str, Object], entry: tuple[bytes, str], path: str, status: str, depth: int, out: list[FileChange]
) -> None:
    """整棵子树里的每个文件各记一条（树本身不是文件）。"""
    if entry[0] == _TREE_MODE:
        _diff(objects, {}, _tree(objects, entry[1]), path + "/", depth + 1, out, status)
    else:
        _record(out, path, status)


def _diff(
    objects: Mapping[str, Object],
    a: dict[bytes, tuple[bytes, str]],
    b: dict[bytes, tuple[bytes, str]],
    prefix: str,
    depth: int,
    out: list[FileChange],
    status: str | None = None,
) -> None:
    """逐层比较两棵树。``status`` 给定时整棵 ``b`` 都是新增或删除（文件变成目录 / 目录变成文件的情形）。"""
    if depth > _MAX_TREE_DEPTH:
        raise _protocol_error()
    for name in sorted(set(a) | set(b)):
        ea, eb = a.get(name), b.get(name)
        if ea == eb:
            continue
        path = prefix + name.decode("utf-8", "replace")
        a_tree, b_tree = ea is not None and ea[0] == _TREE_MODE, eb is not None and eb[0] == _TREE_MODE
        if status is not None:
            _collect(objects, eb, path, status, depth, out)
        elif a_tree and b_tree:
            _diff(objects, _tree(objects, ea[1]), _tree(objects, eb[1]), path + "/", depth + 1, out)
        elif ea is not None and eb is not None and not (a_tree or b_tree):
            _record(out, path, _MODIFIED)  # 两个文件不同（含只改 mode、文件与符号链接互换）
        else:  # 一边是树另一边不是（或只在一边）：树那边整棵子树逐文件记，与 git diff --name-status 一致
            if ea is not None:
                _collect(objects, ea, path, _DELETED, depth, out)
            if eb is not None:
                _collect(objects, eb, path, _ADDED, depth, out)


def _walk(commits: Mapping[str, tuple[Commit, str]], want: str) -> tuple[list[Commit], bool]:
    """从 want 起按父提交广度优先（新到旧）走范围内提交；超过软上限只留前 N 条并标记截断。"""
    order: list[Commit] = []
    seen = {want}
    queue = deque([want])
    truncated = False
    while queue:
        commit = commits[queue.popleft()][0]
        order.append(commit)
        for parent in commit.parents:
            if parent in commits and parent not in seen:
                seen.add(parent)
                queue.append(parent)
        if len(order) >= MAX_RANGE_COMMITS:
            truncated = bool(queue)
            break
    return order, truncated


def range_changes(
    base: Mapping[str, Object], rng: Mapping[str, Object], *, have: str, want: str
) -> RangeChanges:
    """基线包（have 的提交与全部子树）+ 范围包（want 可达而 have 不可达的对象）→ 提交清单与根目录树的净变化。

    ``have`` 不是 ``want`` 的祖先时服务端回的是 ``want`` 全部可达历史减 ``have`` 可达集，照样按软上限截断。
    ``have`` 与 ``want`` 是同一个提交时服务端认为客户端已有 ``want``、范围包是空包：这就是「没有变化」，回空的
    ``RangeChanges``。两端不同而范围包仍是空包：``want`` 在 ``have`` 的历史里（引用被回退后再比较），远端同样没有
    出错，但两个包里都没有 ``want`` 的目录树、算不出文件变化——抛 ``RangeReversedError``，由调用方区分。
    范围包里有对象却没有 ``want`` 的提交才是协议错。
    """
    commits: dict[str, tuple[Commit, str]] = {}
    for sha, obj in rng.items():
        if obj.kind == _OBJ_COMMIT:
            commits[sha] = _parse_commit(sha, obj.payload)
    have_obj = base.get(have)
    if have_obj is None or have_obj.kind != _OBJ_COMMIT:
        raise _protocol_error()
    if want not in commits:
        if want == have:
            return RangeChanges(commits=(), files=(), truncated=False)
        if not rng:
            raise RangeReversedError()  # 空范围包：服务端认为客户端已有 want 可达的全部对象，即 want 在 have 的历史里
        raise _protocol_error()  # 范围包里有对象却没有 want 的提交：基线包按 deepen 1 只含 have 那一条，两个包都没有它
    ordered, truncated = _walk(commits, want)
    b_tree = commits[want][1]
    files: tuple[FileChange, ...] = ()
    a_tree = _parse_commit(have, have_obj.payload)[1]
    if a_tree != b_tree:
        objects = {**base, **rng}  # have 的子树在基线包、变化的树在范围包，diff 两边都要
        collected: list[FileChange] = []
        _diff(objects, _tree(objects, a_tree), _tree(objects, b_tree), "", 0, collected)
        files = tuple(sorted(collected, key=lambda change: change.path))
    return RangeChanges(tuple(ordered), files, truncated)


# ====================================================================
# 协议：两次 POST 取基线包与范围包
# ====================================================================


def _fetch_body(
    *, want: str, have: str | None = None, deepen: bool = False, depth: int | None = None, blob_filter: bool = True
) -> bytes:
    """v2 fetch 请求体：command → delim → want / have / deepen → filter → no-progress → done → flush。

    ``deepen=True`` 是 ``fetch_range`` 基线请求的既有写法（恒 ``deepen 1``）；``depth`` 是 ``fetch_commits``
    的浅克隆深度（写 ``deepen <depth>``），两处既有调用保持不变。``blob_filter=False`` 不写 ``filter`` 行
    （``fetch_commit_diff`` 的新侧 / 旧侧 / 快照请求要下 blob），既有调用不受影响。
    """
    lines = [f"want {want}\n".encode("ascii")]
    if have is not None:
        lines.append(f"have {have}\n".encode("ascii"))
    if depth is not None:
        lines.append(f"deepen {depth}\n".encode("ascii"))
    elif deepen:
        lines.append(b"deepen 1\n")
    if blob_filter:
        lines.append(b"filter blob:none\n")
    lines += [b"no-progress\n", b"done\n"]
    return _pkt(b"command=fetch\n") + b"0001" + b"".join(_pkt(line) for line in lines) + b"0000"


def _check_fetch_capabilities(refs: _Refs | None) -> None:
    """fetch 前的能力协商：不是 v2、``fetch`` 缺 ``filter`` 或 ``shallow``、或 object-format 不是 sha1，即
    ``remote_fetch_unsupported``——``fetch_range`` 与 ``fetch_commits`` 共用同一套，缺哪个能力都不发 POST。"""
    if (
        refs is None
        or b"filter" not in refs.capabilities.get(b"fetch", ())
        or b"shallow" not in refs.capabilities.get(b"fetch", ())
        or refs.object_format != "sha1"
    ):
        raise GitRemoteError("remote_fetch_unsupported")


def fetch_range(
    client: httpx.Client,
    base: httpx.URL,
    *,
    has_credentials: bool,
    have: str,
    want: str,
    deadline: float,
) -> RangeChanges:
    """在现成的 Client 上取 ``have..want`` 的提交清单与文件变更（协议 v2；认证、策略、TLS 都在 Client 上）。

    先取一次能力通告（``_check_fetch_capabilities``），然后两次 POST ``git-upload-pack``：基线（``want have`` +
    ``deepen 1``）与范围（``want want`` + ``have have``）。
    """
    refs = _capabilities(client, base, has_credentials=has_credentials, deadline=deadline)
    # deepen 依赖 shallow：基线请求恒带 deepen 1，只协商 filter 就发，不支持的 v2 服务端会以 ERR 拒绝，
    # 被归成 remote_client_error（「远端拒绝了请求」）。请求用到的可选能力在这里一次协商齐，缺哪个都不发 POST。
    _check_fetch_capabilities(refs)
    upload_pack = base.copy_with(raw_path=base.raw_path + b"/git-upload-pack")
    headers = {"Git-Protocol": GIT_PROTOCOL_V2, "Content-Type": REQUEST_CONTENT_TYPE, "Accept": RESULT_CONTENT_TYPE}

    def post(body: bytes) -> dict[str, Object]:
        raw = _request(
            client, "POST", upload_pack, content=body, headers=headers, content_type=RESULT_CONTENT_TYPE,
            has_credentials=has_credentials, deadline=deadline, max_bytes=MAX_PACK_BYTES,
        )
        return parse_pack(demux(raw, deadline), deadline)

    base_objects = post(_fetch_body(want=have, deepen=True))
    range_objects = post(_fetch_body(want=want, have=have))
    return range_changes(base_objects, range_objects, have=have, want=want)


def fetch_commits(
    client: httpx.Client,
    base: httpx.URL,
    *,
    has_credentials: bool,
    want: str,
    depth: int,
    deadline: float,
) -> RangeChanges:
    """在现成的 Client 上取 ``want`` 起最近 ``depth`` 层的提交（协议 v2；认证、策略、TLS 都在 Client 上）。

    一次 POST：``want <want>`` + ``deepen <depth>`` + ``filter blob:none`` + ``no-progress`` + ``done``——
    ``filter blob:none`` 只是不下 blob，树仍会随包下发，解析时只取提交。``commits`` 从 ``want`` 起按父提交
    广度优先（新到旧），``files`` 恒为空；``truncated`` 表示还有更早的历史没取：包里有提交引用了包外的父提交
    （浅克隆边界），或超过 ``MAX_RANGE_COMMITS`` 软上限。``depth`` 不是 1–``MAX_COMMIT_DEPTH`` 的整数 →
    ``ValueError``，零出站。
    """
    if isinstance(depth, bool) or not isinstance(depth, int) or not 1 <= depth <= MAX_COMMIT_DEPTH:
        raise ValueError(f"depth 必须是 1 到 {MAX_COMMIT_DEPTH} 的整数")
    refs = _capabilities(client, base, has_credentials=has_credentials, deadline=deadline)
    _check_fetch_capabilities(refs)
    upload_pack = base.copy_with(raw_path=base.raw_path + b"/git-upload-pack")
    headers = {"Git-Protocol": GIT_PROTOCOL_V2, "Content-Type": REQUEST_CONTENT_TYPE, "Accept": RESULT_CONTENT_TYPE}
    raw = _request(
        client, "POST", upload_pack, content=_fetch_body(want=want, depth=depth), headers=headers,
        content_type=RESULT_CONTENT_TYPE, has_credentials=has_credentials, deadline=deadline, max_bytes=MAX_PACK_BYTES,
    )
    objects = parse_pack(demux(raw, deadline), deadline)
    commits: dict[str, tuple[Commit, str]] = {}
    for sha, obj in objects.items():
        if obj.kind == _OBJ_COMMIT:
            commits[sha] = _parse_commit(sha, obj.payload)
    if want not in commits:
        raise _protocol_error()  # 包里没有 want 的提交：服务端没按 deepen / filter 回包
    ordered, over_soft_limit = _walk(commits, want)
    shallow_edge = any(parent not in commits for commit, _tree in commits.values() for parent in commit.parents)
    return RangeChanges(tuple(ordered), (), over_soft_limit or shallow_edge)


# ====================================================================
# 按单条提交取改动：首父比较与统一 diff
# ====================================================================


def _is_binary(content: bytes) -> bool:
    return b"\x00" in content[:_BINARY_WINDOW]


def _flatten(objects: Mapping[str, Object], sha: str, prefix: str, depth: int, out: dict[str, tuple[bytes, str]]) -> None:
    """一棵根目录树摊平成 ``{路径: (mode, blob sha)}``（树本身不是文件）。需要的子树对象不在包里
    （服务端没按 deepen / filter 回包）即协议错——不静默少算文件。"""
    if depth > _MAX_TREE_DEPTH:
        raise _protocol_error()
    for name, (mode, entry) in sorted(_tree(objects, sha).items()):
        path = prefix + name.decode("utf-8", "replace")
        if mode == _TREE_MODE:
            _flatten(objects, entry, path + "/", depth + 1, out)
        else:
            out[path] = (mode, entry)


def _quoted_path(path: str) -> bytes:
    # 补丁头里的路径：可打印 ASCII 原样；含非 ASCII / 控制字符 / 引号 / 反斜杠时按 git 的 C 引用逐字节八进制
    # 转义并整体加双引号（core.quotePath 的默认行为），解析方按同一条规则就能还原。
    raw = path.encode("utf-8", "replace")
    if not any(byte < 0x20 or byte > 0x7E or byte in b'\\"' for byte in raw):
        return raw
    escaped = b"".join(
        bytes([byte]) if 0x20 <= byte <= 0x7E and byte not in b'\\"' else f"\\{byte:03o}".encode("ascii")
        for byte in raw
    )
    return b'"' + escaped + b'"'


def _unified_patch(
    old: bytes,
    new: bytes,
    path: str,
    *,
    previous_path: str | None,
    status: str,
    old_mode: bytes | None,
    new_mode: bytes | None,
) -> tuple[str | None, int, int]:
    """一个文本文件的统一 diff：``(补丁文本或 None, 增行数, 删行数)``。

    git 风格 ``diff --git`` 头 + 扩展头（new file mode / deleted file mode / rename from|to / 模式变化），
    正文是标准库 difflib 的统一 diff（3 行上下文）；字节级安全（``difflib.diff_bytes``，不要求 UTF-8 可解码）。
    最后一行没有换行符时按 git 的写法补反斜杠开头的 ``No newline at end of file`` 标记行。补丁正文是提交里的原始字节按
    UTF-8 宽松解码的结果——只进响应，不进日志（用户裁决：原样给出，不做掩码与截断）。
    """
    shown = _quoted_path(previous_path if status == _RN and previous_path else path)
    target = _quoted_path(path)
    head = [b"diff --git a/" + shown + b" b/" + target + b"\n"]
    if status == _AD:
        head.append(b"new file mode " + (new_mode or b"100644") + b"\n")
    elif status == _DL:
        head.append(b"deleted file mode " + (old_mode or b"100644") + b"\n")
    elif status == _RN and previous_path:
        head += [b"rename from " + _quoted_path(previous_path) + b"\n", b"rename to " + target + b"\n"]
    if old_mode is not None and new_mode is not None and old_mode != new_mode and status == _MD:
        head += [b"old mode " + old_mode + b"\n", b"new mode " + new_mode + b"\n"]
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    from_name, to_name = b"a/" + shown, b"b/" + target
    if status == _AD:
        from_name = b"/dev/null"
    if status == _DL:
        to_name = b"/dev/null"
    body = difflib.diff_bytes(
        difflib.unified_diff, old_lines, new_lines, from_name, to_name, n=3, lineterm=b"\n"
    )
    additions = deletions = 0
    out: list[bytes] = []
    for line in body:
        if line.startswith(b"+") and not line.startswith(b"+++"):
            additions += 1
        elif line.startswith(b"-") and not line.startswith(b"---"):
            deletions += 1
        if not line.endswith(b"\n"):
            line += b"\n\\ No newline at end of file\n"
        out.append(line)
    if not out and status == _MD:
        return None, 0, 0  # 只有模式变化（或内容相同）：没有正文就不给 patch 字段
    return (b"".join(head + out).decode("utf-8", "replace"), additions, deletions)


def _pair_renames(deleted: dict[str, tuple[bytes, str]], added: dict[str, tuple[bytes, str]]) -> dict[str, str]:
    """精确重命名配对：删除与新增里 blob 哈希相同的旧路径 → 新路径（各路径至多配一次）。

    按路径字典序配对，结论与遍历顺序无关；这只覆盖哈希完全相同的移动（git 100% 相似），内容有改动的迁移
    仍表现为一删一增（与 ``fetch_range`` 的口径一致）。
    """
    by_sha: dict[str, list[str]] = {}
    for path in sorted(added):
        by_sha.setdefault(added[path][1], []).append(path)
    pairs: dict[str, str] = {}
    taken: set[str] = set()
    for old_path in sorted(deleted):
        for new_path in by_sha.get(deleted[old_path][1], ()):  # 已按字典序
            if new_path not in taken:
                pairs[old_path] = new_path
                taken.add(new_path)
                break
    return pairs


def commit_diff(objects: Mapping[str, Object], *, commit_sha: str) -> CommitDiff:
    """合并后的对象集（提交 + 首父的两棵完整树 + 这条 diff 两边的 blob）→ 文件级差异（按路径排）。

    提交没有父（根提交）→ 与空树比，全部文件按新增算。合并提交只与首父比（``parents[0]``）；首父的提交对象
    或任一需要的子树不在对象集里（服务端没按 deepen / have 回包）→ 协议错。改动条数超过 ``MAX_RANGE_FILES``
    照范围比较的口径按 ``remote_too_large`` 失败（解压预算管不到结果的放大面）。
    """
    obj = objects.get(commit_sha)
    if obj is None or obj.kind != _OBJ_COMMIT:
        raise _protocol_error()  # 服务端没回 want 的提交
    commit, tree = _parse_commit(commit_sha, obj.payload)
    parent = commit.parents[0] if commit.parents else None
    new_files: dict[str, tuple[bytes, str]] = {}
    _flatten(objects, tree, "", 0, new_files)
    old_files: dict[str, tuple[bytes, str]] = {}
    if parent is not None:
        parent_obj = objects.get(parent)
        if parent_obj is None or parent_obj.kind != _OBJ_COMMIT:
            raise _protocol_error()  # 首父的提交不在包里：服务端没按 deepen 回包
        _flatten(objects, _parse_commit(parent, parent_obj.payload)[1], "", 0, old_files)
    if len(new_files) > MAX_RANGE_FILES or len(old_files) > MAX_RANGE_FILES:
        raise GitRemoteError("remote_too_large")
    deleted = {path: entry for path, entry in old_files.items() if path not in new_files}
    added = {path: entry for path, entry in new_files.items() if path not in old_files}
    renames = _pair_renames(deleted, added)
    changed: list[tuple[str, str, str | None, bytes | None, bytes | None, bytes | None, bytes | None]] = []
    for path in sorted(deleted):
        old_entry = deleted[path]
        new_path = renames.get(path)
        if new_path is not None:
            changed.append((new_path, _RN, path, old_entry[0], new_files[new_path][0], old_entry[1], new_files[new_path][1]))
        else:
            changed.append((path, _DL, None, old_entry[0], None, old_entry[1], None))
    for path in sorted(added):
        if path not in set(renames.values()):
            changed.append((path, _AD, None, None, new_files[path][0], None, new_files[path][1]))
    for path in sorted(set(old_files) & set(new_files)):
        old_entry, new_entry = old_files[path], new_files[path]
        if old_entry != new_entry:
            changed.append((path, _MD, None, old_entry[0], new_entry[0], old_entry[1], new_entry[1]))
    changed.sort(key=lambda item: item[0])
    if len(changed) > MAX_RANGE_FILES:
        raise GitRemoteError("remote_too_large")
    files: list[CommitDiffFile] = []
    for path, status, previous, old_mode, new_mode, old_sha, new_sha in changed:
        old_content = objects[old_sha].payload if old_sha is not None else b""
        new_content = objects[new_sha].payload if new_sha is not None else b""
        binary = (
            (old_sha is not None and objects[old_sha].kind != _OBJ_BLOB)  # 子模块（gitlink）：没有内容可比
            or (new_sha is not None and objects[new_sha].kind != _OBJ_BLOB)
            or _is_binary(old_content)
            or _is_binary(new_content)
        )
        if binary:
            files.append(
                CommitDiffFile(
                    path=path, status=status, previous_path=previous, additions=0, deletions=0,
                    binary=True, size_before=len(old_content), size_after=len(new_content), patch=None,
                )
            )
            continue
        patch, additions, deletions = _unified_patch(
            old_content, new_content, path, previous_path=previous, status=status,
            old_mode=old_mode, new_mode=new_mode,
        )
        files.append(
            CommitDiffFile(
                path=path, status=status, previous_path=previous, additions=additions, deletions=deletions,
                binary=False, size_before=len(old_content), size_after=len(new_content), patch=patch,
            )
        )
    return CommitDiff(commit=commit, parent=parent, files=tuple(files))


def fetch_commit_diff(
    client: httpx.Client,
    base: httpx.URL,
    *,
    has_credentials: bool,
    commit: str,
    deadline: float,
) -> CommitDiff:
    """在现成的 Client 上取单条提交相对首父的文件改动（协议 v2；认证、策略、TLS 都在 Client 上）。

    2-4 次 POST（见模块说明）：探测（含首父解析）→ 根提交补一次提交自己的完整快照；否则新侧内容（have 首父）、
    首父的树（blob:none）、旧侧内容（have 首父的父；首父是根提交时退化为首父的完整快照）。
    blob 全部保留（``keep_blobs=True``）供 ``commit_diff`` 生成补丁；远端拒绝这次 want（提交不在远端）→
    ``remote_client_error``，与 ``fetch_commits`` 的口径一致。
    """
    refs = _capabilities(client, base, has_credentials=has_credentials, deadline=deadline)
    _check_fetch_capabilities(refs)
    upload_pack = base.copy_with(raw_path=base.raw_path + b"/git-upload-pack")
    headers = {"Git-Protocol": GIT_PROTOCOL_V2, "Content-Type": REQUEST_CONTENT_TYPE, "Accept": RESULT_CONTENT_TYPE}

    def post(body: bytes) -> dict[str, Object]:
        raw = _request(
            client, "POST", upload_pack, content=body, headers=headers, content_type=RESULT_CONTENT_TYPE,
            has_credentials=has_credentials, deadline=deadline, max_bytes=MAX_PACK_BYTES,
        )
        return parse_pack(demux(raw, deadline), deadline, keep_blobs=True)

    # 探测：deepen 1 只到提交本身（父在浅边界外），提交对象 + 它的全部子树（blob:none 不下 blob）；
    # 不带 deepen 会把整条祖先历史连树一起拖进包里。
    objects = post(_fetch_body(want=commit, deepen=True))
    if commit not in objects:
        raise _protocol_error()  # 包里没有 want 的提交：服务端没按 deepen / filter 回包
    parsed, _tree = _parse_commit(commit, objects[commit].payload)
    parent = parsed.parents[0] if parsed.parents else None
    if parent is None:  # 根提交：整棵快照（含 blob），全部文件按新增算
        objects.update(post(_fetch_body(want=commit, deepen=True, blob_filter=False)))
    else:
        objects.update(post(_fetch_body(want=commit, have=parent, deepen=True, blob_filter=False)))  # 新侧 blob
        objects.update(post(_fetch_body(want=parent, deepen=True)))  # 首父提交对象（旧树 sha 与它的父都在它身上）+ 首父的树
        parent_obj = objects.get(parent)
        if parent_obj is None or parent_obj.kind != _OBJ_COMMIT:
            raise _protocol_error()  # 首父的提交不在包里：服务端没按 deepen 回包
        parent_commit, _parent_tree = _parse_commit(parent, parent_obj.payload)
        grandparent = parent_commit.parents[0] if parent_commit.parents else None
        if grandparent is not None:  # 旧侧 blob：对首父的父做 have 排除（对提交排除恒得空包，可达性沿父链包含）
            objects.update(post(_fetch_body(want=parent, have=grandparent, deepen=True, blob_filter=False)))
        else:  # 首父是根提交：退不成 have，取首父的完整快照（根提交的树很小）
            objects.update(post(_fetch_body(want=parent, deepen=True, blob_filter=False)))
    return commit_diff(objects, commit_sha=commit)


def _fetch_blobs_body(oids: tuple[str, ...]) -> bytes:
    """v2 fetch 请求体：精确按 blob OID 列表拉取对象（不带 filter/deepen，最小传输体积）。"""
    lines = [f"want {oid}\n".encode("ascii") for oid in oids]
    lines += [b"no-progress\n", b"done\n"]
    return _pkt(b"command=fetch\n") + b"0001" + b"".join(_pkt(line) for line in lines) + b"0000"


def fetch_tree(
    client: httpx.Client,
    base: httpx.URL,
    *,
    has_credentials: bool,
    commit: str,
    deadline: float,
) -> RepoTree:
    """在现成的 Client 上取单次提交的完整文件路径树（``deepen 1`` + ``filter blob:none``，不下 blob）。"""
    refs = _capabilities(client, base, has_credentials=has_credentials, deadline=deadline)
    _check_fetch_capabilities(refs)
    upload_pack = base.copy_with(raw_path=base.raw_path + b"/git-upload-pack")
    headers = {"Git-Protocol": GIT_PROTOCOL_V2, "Content-Type": REQUEST_CONTENT_TYPE, "Accept": RESULT_CONTENT_TYPE}
    raw = _request(
        client,
        "POST",
        upload_pack,
        content=_fetch_body(want=commit, deepen=True),
        headers=headers,
        content_type=RESULT_CONTENT_TYPE,
        has_credentials=has_credentials,
        deadline=deadline,
        max_bytes=MAX_PACK_BYTES,
    )
    objects = parse_pack(demux(raw, deadline), deadline, keep_blobs=False)
    commit_obj = objects.get(commit)
    if commit_obj is None or commit_obj.kind != _OBJ_COMMIT:
        raise _protocol_error()
    _, tree_sha = _parse_commit(commit, commit_obj.payload)
    flat: dict[str, tuple[bytes, str]] = {}
    _flatten(objects, tree_sha, "", 0, flat)
    entries = tuple(
        RepoTreeEntry(path=p, blob_sha=blob_sha, mode=mode.decode("ascii", "replace"))
        for p, (mode, blob_sha) in sorted(flat.items())
        if mode != _GITLINK_MODE
    )
    return RepoTree(commit=commit, entries=entries)


def fetch_files(
    client: httpx.Client,
    base: httpx.URL,
    *,
    has_credentials: bool,
    commit: str,
    paths: tuple[str, ...],
    max_file_bytes: int,
    deadline: float,
) -> tuple[RepoFileContent, ...]:
    """在现成的 Client 上按路径只读拉取指定文件内容：先取目录树映射 blob SHA，再精确 want blob（远端不支持时回退浅快照）。"""
    refs = _capabilities(client, base, has_credentials=has_credentials, deadline=deadline)
    _check_fetch_capabilities(refs)
    upload_pack = base.copy_with(raw_path=base.raw_path + b"/git-upload-pack")
    headers = {"Git-Protocol": GIT_PROTOCOL_V2, "Content-Type": REQUEST_CONTENT_TYPE, "Accept": RESULT_CONTENT_TYPE}

    def post(body: bytes, *, keep_blobs: bool) -> dict[str, Object]:
        raw = _request(
            client,
            "POST",
            upload_pack,
            content=body,
            headers=headers,
            content_type=RESULT_CONTENT_TYPE,
            has_credentials=has_credentials,
            deadline=deadline,
            max_bytes=MAX_PACK_BYTES,
        )
        return parse_pack(demux(raw, deadline), deadline, keep_blobs=keep_blobs)

    tree_objects = post(_fetch_body(want=commit, deepen=True), keep_blobs=False)
    commit_obj = tree_objects.get(commit)
    if commit_obj is None or commit_obj.kind != _OBJ_COMMIT:
        raise _protocol_error()
    _, tree_sha = _parse_commit(commit, commit_obj.payload)
    flat: dict[str, tuple[bytes, str]] = {}
    _flatten(tree_objects, tree_sha, "", 0, flat)

    targets: list[tuple[str, str]] = []
    wanted_oids: list[str] = []
    seen_oids: set[str] = set()
    for p in paths:
        hit = flat.get(p)
        if hit is None:
            continue
        mode, blob_sha = hit
        if mode == _GITLINK_MODE:
            continue
        targets.append((p, blob_sha))
        if blob_sha not in seen_oids:
            seen_oids.add(blob_sha)
            wanted_oids.append(blob_sha)
    if not targets:
        return ()

    try:
        blob_objects = post(_fetch_blobs_body(tuple(wanted_oids)), keep_blobs=True)
    except GitRemoteError as exc:
        if exc.code != "remote_client_error":
            raise
        # 部分严格配置的 git-http-backend 不允许直接 want 非引用 blob OID：回退浅快照并取对应 blob。
        blob_objects = post(_fetch_body(want=commit, deepen=True, blob_filter=False), keep_blobs=True)

    cap = max(1024, int(max_file_bytes or 200_000))
    results: list[RepoFileContent] = []
    for p, blob_sha in targets:
        obj = blob_objects.get(blob_sha)
        if obj is None or obj.kind != _OBJ_BLOB:
            raise _protocol_error()
        raw_bytes = obj.payload
        size = len(raw_bytes)
        if _is_binary(raw_bytes):
            results.append(RepoFileContent(path=p, blob_sha=blob_sha, size=size, binary=True, content=None))
            continue
        truncated = size > cap
        view = raw_bytes[:cap] if truncated else raw_bytes
        results.append(
            RepoFileContent(
                path=p,
                blob_sha=blob_sha,
                size=size,
                binary=False,
                content=view.decode("utf-8", "replace"),
                truncated=truncated,
            )
        )
    return tuple(results)
