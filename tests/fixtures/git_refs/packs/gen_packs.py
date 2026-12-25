"""离线生成 ``tests/fixtures/git_refs/packs/`` 下的 fetch 回包夹具（用本机 git；测试运行时不调用 git）。

用法：``python tests/fixtures/git_refs/packs/gen_packs.py``（需要 git >= 2.30：协议 v2 与 ``uploadpack.allowFilter``）。

每组一个目录。``base.bin`` 是 ``command=fetch / want <have> / deepen 1 / filter blob:none / no-progress / done``
的回包，``range.bin`` 是 ``command=fetch / want <want> / have <have> / filter blob:none / no-progress / done`` 的回包，
都是 ``git upload-pack --stateless-rpc`` 在 ``GIT_PROTOCOL=version=2`` 下的原始输出：段头、``shallow`` 行、delim、
side-band 多路复用的 packfile 与结尾 flush 一律照线上格式。``linear/base-with-blobs.bin`` 是不带 ``filter`` 的基线回包（含 blob）。``ofs-delta`` 组的范围请求多带一行 ``ofs-delta``，
``ref-delta`` 组不带（git 服务端因此回 REF_DELTA），两组仓库内容相同。``expected.json`` 由 ``git log --format``
与 ``git diff --name-status`` 生成：``summary`` 与解析器一样截到 300 字符，``T``（类型变化）按 ``modified`` 记；
``deltaObjects`` 是 ``git verify-pack -v`` 数出的两个包里 delta 对象的个数。根目录的 ``info-refs.bin`` 是 v2
能力通告（``uploadpack.allowFilter=true``），前面补了 smart HTTP 的 ``# service`` 前导行与 flush。

提交人、时间、内容全部固定，重复运行得到同一组 SHA；改内容请整组重新生成并核对 ``README.md``。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
NAME, EMAIL = "Ada Lovelace", "ada@example.com"
ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,  # 全局 / 系统配置（签名、钩子、换行）不影响结果
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": NAME,
    "GIT_AUTHOR_EMAIL": EMAIL,
    "GIT_COMMITTER_NAME": NAME,
    "GIT_COMMITTER_EMAIL": EMAIL,
}


def git(cwd: Path, *args: str, stdin: bytes | None = None, date: str | None = None, v2: bool = False) -> bytes:
    env = dict(ENV)
    if date is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
    if v2:
        env["GIT_PROTOCOL"] = "version=2"
    done = subprocess.run(["git", *args], cwd=cwd, input=stdin, capture_output=True, env=env)
    if done.returncode:
        raise SystemExit(f"git {' '.join(args)} 失败：{done.stderr.decode(errors='replace')}")
    return done.stdout


def pkt(payload: bytes) -> bytes:
    return f"{len(payload) + 4:04x}".encode() + payload


def pkt_lines(buf: bytes) -> Iterator[tuple[int, bytes]]:
    """切成 (长度, 负载)；长度 0–2 是 flush / delim / end 标记，负载为空。"""
    pos = 0
    while pos < len(buf):
        length = int(buf[pos : pos + 4], 16)
        yield (length, buf[pos + 4 : pos + length] if length > 2 else b"")
        pos += 4 if length <= 2 else length


class Repo:
    def __init__(self, root: Path) -> None:
        self.path = root / "repo"
        self.path.mkdir(parents=True)
        git(self.path, "init", "-q", "-b", "main", ".")
        self.tick = 0

    def _date(self, tz: str) -> str:
        self.tick += 1
        return f"2026-11-20T10:{self.tick // 60:02d}:{self.tick % 60:02d}{tz}"

    def write(self, rel: str, text: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")

    def remove(self, rel: str) -> None:
        (self.path / rel).unlink()

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD").decode().strip()

    def commit(self, message: str, *, tz: str = "+08:00", allow_empty: bool = False) -> str:
        git(self.path, "add", "-A")
        extra = ("--allow-empty",) if allow_empty else ()
        git(self.path, "commit", "-q", "--allow-empty-message", *extra, "-m", message, date=self._date(tz))
        return self.head()

    def merge(self, branch: str, message: str) -> str:
        git(self.path, "merge", "-q", "--no-ff", "-m", message, branch, date=self._date("+08:00"))
        return self.head()

    def fetch(
        self, want: str, *, have: str | None, deepen: bool, ofs_delta: bool = False, blobless: bool = True
    ) -> bytes:
        lines = [f"want {want}\n"]
        if have is not None:
            lines.append(f"have {have}\n")
        if deepen:
            lines.append("deepen 1\n")
        if blobless:
            lines.append("filter blob:none\n")
        lines += ["no-progress\n", "done\n"]
        if ofs_delta:
            lines.append("ofs-delta\n")
        request = pkt(b"command=fetch\n") + b"0001" + b"".join(pkt(line.encode()) for line in lines) + b"0000"
        return git(
            self.path, "-c", "uploadpack.allowFilter=true", "upload-pack", "--stateless-rpc", ".",
            stdin=request, v2=True,
        )


def demux(response: bytes) -> bytes:
    """取出 band 1 拼成 packfile（与解析器无关的最小实现，只为 verify-pack）。"""
    return b"".join(payload[1:] for length, payload in pkt_lines(response) if length > 2 and payload[:1] == b"\x01")


def delta_objects(pack: bytes, scratch: Path, name: str) -> int:
    pack_file = scratch / name
    pack_file.write_bytes(pack)
    git(scratch, "index-pack", str(pack_file))
    report = git(scratch, "verify-pack", "-v", str(pack_file.with_suffix(".idx"))).decode()
    # delta 对象的行多两列（链深、基对象）：<sha> <type> <size> <size-in-pack> <offset> <depth> <base-sha>
    return sum(1 for line in report.splitlines() if len(line.split()) == 7)


def _offset(iso: str) -> int:
    """``2026-11-20T10:00:01+08:00`` 的时区 → 偏移分钟（东八区 +480，与 git 的符号一致）。"""
    match = re.search(r"([+-])(\d{2}):(\d{2})$", iso)
    if match is None:
        return 0
    return (-1 if match[1] == "-" else 1) * (int(match[2]) * 60 + int(match[3]))


def expected(repo: Repo, have: str, want: str) -> dict[str, Any]:
    fmt = "%H%x1f%P%x1f%an%x1f%ae%x1f%at%x1f%aI%x1f%cn%x1f%ce%x1f%ct%x1f%cI%x1f%s%x1e"
    raw = git(repo.path, "log", f"--format={fmt}", f"{have}..{want}").decode("utf-8")
    commits = []
    for record in raw.split("\x1e"):
        fields = record.lstrip("\n").split("\x1f")
        if len(fields) < 11:
            continue
        commits.append(
            {
                "sha": fields[0],
                "parents": fields[1].split(),
                "author_name": fields[2],
                "author_email": fields[3],
                "author_time": int(fields[4]),
                "author_offset": _offset(fields[5]),
                "committer_name": fields[6],
                "committer_email": fields[7],
                "committer_time": int(fields[8]),
                "committer_offset": _offset(fields[9]),
                "summary": fields[10][:300],
            }
        )
    status = git(repo.path, "-c", "core.quotePath=false", "diff", "--name-status", have, want).decode("utf-8")
    kinds = {"A": "added", "M": "modified", "D": "deleted", "T": "modified"}
    files = [{"path": path, "status": kinds[mark]} for mark, path in (line.split("\t", 1) for line in status.splitlines())]
    return {"have": have, "want": want, "commits": commits, "files": files}


def emit(group: str, repo: Repo, have: str, want: str, *, scratch: Path, ofs_delta: bool) -> None:
    base = repo.fetch(have, have=None, deepen=True)
    rng = repo.fetch(want, have=have, deepen=False, ofs_delta=ofs_delta)
    data = expected(repo, have, want)
    data["deltaObjects"] = {"base": delta_objects(demux(base), scratch, "base.pack"), "range": delta_objects(demux(rng), scratch, "range.pack")}
    target = HERE / group
    target.mkdir(exist_ok=True)
    (target / "base.bin").write_bytes(base)
    (target / "range.bin").write_bytes(rng)
    if group == "linear":  # 不带 filter 的基线回包（含 blob）：解析器只识别 blob 类型、不保留内容
        (target / "base-with-blobs.bin").write_bytes(repo.fetch(have, have=None, deepen=True, blobless=False))
    (target / "expected.json").write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(
        f"{group}: have={have[:10]} want={want[:10]} commits={len(data['commits'])} files={len(data['files'])} "
        f"base={len(base)}B range={len(rng)}B deltas={data['deltaObjects']}"
    )


def scenario_linear(root: Path) -> tuple[Repo, str, str]:
    """线性历史：子目录、增 / 改 / 删、文件变成目录、空消息、超长标题、负时区。"""
    repo = Repo(root)
    for i in range(1, 4):
        repo.write(f"src/f{i}.txt", f"file {i}\n")
    repo.write("src/old.txt", "to be replaced by a directory\n")
    repo.write("docs/intro.md", "# intro\n")
    have = repo.commit("root: 三个文件加一个将被目录替换的文件")

    repo.write("src/f1.txt", "file 1\nchanged\n")
    repo.write("src/new.c", "print('new')\n")
    repo.remove("src/f2.txt")
    repo.commit("add new.c, modify f1, delete f2", tz="-05:30")

    repo.remove("src/old.txt")
    repo.write("src/old.txt/inner.txt", "now a directory\n")
    repo.write("src/deep/nested/x.txt", "deep\n")
    repo.commit("")

    repo.commit("x" * 400, allow_empty=True)
    repo.write("docs/intro.md", "# intro\n\nmore\n")
    want = repo.commit("docs: extend intro", tz="+00:00")
    return repo, have, want


def scenario_merge(root: Path) -> tuple[Repo, str, str]:
    """范围内的合并提交：主干与特性分支各自前进，再合回。"""
    repo = Repo(root)
    repo.write("app.c", "print(1)\n")
    repo.write("lib/util.c", "def util(): pass\n")
    have = repo.commit("root")
    git(repo.path, "checkout", "-q", "-b", "feature", have)
    repo.write("lib/util.c", "def util(): return 1\n")
    repo.write("lib/feature.c", "FEATURE = True\n")
    repo.commit("feature: util returns 1")
    repo.remove("lib/feature.c")
    repo.commit("feature: drop feature.c")
    git(repo.path, "checkout", "-q", "main")
    repo.write("app.c", "print(2)\n")
    repo.commit("main: print 2")
    want = repo.merge("feature", "Merge branch 'feature'")
    return repo, have, want


def scenario_deltas(root: Path) -> tuple[Repo, str, str]:
    """三十个相似提交（同一批文件各改一行、长而相近的标题）：提交与树都成 delta。"""
    repo = Repo(root)
    for i in range(1, 61):
        repo.write(f"src/f{i}.txt", f"line {i}\n" + "padding padding padding\n" * 3)
    have = repo.commit("root " + "x" * 400)
    for i in range(2, 32):
        repo.write(f"src/f{i}.txt", f"changed {i}\n" + "padding padding padding\n" * 3)
        repo.commit(f"commit {i:02d} " + "y" * 400)
    return repo, have, repo.head()


Scenario = Callable[[Path], tuple[Repo, str, str]]


def main() -> None:
    found = re.search(r"(\d+)\.(\d+)", git(HERE, "--version").decode())
    if found is None or tuple(map(int, found.groups())) < (2, 30):
        raise SystemExit("需要 git >= 2.30（协议 v2 与 uploadpack.allowFilter）")
    groups: list[tuple[str, Scenario, bool]] = [
        ("linear", scenario_linear, False),
        ("merge", scenario_merge, False),
        ("ofs-delta", scenario_deltas, True),
        ("ref-delta", scenario_deltas, False),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        probe = Repo(root / "probe")
        advertisement = git(
            probe.path, "-c", "uploadpack.allowFilter=true", "upload-pack", "--advertise-refs", "--stateless-rpc", ".", v2=True,
        )
        (HERE / "info-refs.bin").write_bytes(pkt(b"# service=git-upload-pack\n") + b"0000" + advertisement)
        scratch = root / "scratch"
        scratch.mkdir()
        git(scratch, "init", "-q", ".")  # verify-pack 要在仓库里跑；夹具包自洽，不依赖仓库对象
        deltas: tuple[Repo, str, str] | None = None
        for group, build, ofs_delta in groups:
            if build is scenario_deltas:  # 两组共用同一个仓库，只有请求里的 ofs-delta 不同
                deltas = deltas or build(root / "deltas")
                repo, have, want = deltas
            else:
                repo, have, want = build(root / group)
            emit(group, repo, have, want, scratch=scratch, ofs_delta=ofs_delta)
    print(f"OK {HERE}")


if __name__ == "__main__":
    sys.exit(main())
