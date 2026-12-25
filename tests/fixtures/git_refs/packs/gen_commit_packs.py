"""离线生成「按单条提交取改动」的 fetch 回包夹具（``tests/fixtures/git_refs/packs/commit-*/``；用本机 git）。

用法：``python tests/fixtures/git_refs/packs/gen_commit_packs.py``（需要 git >= 2.30）。测试运行时不调用 git。

与 ``gen_packs.py`` 同一套做法：``git upload-pack --stateless-rpc``（``GIT_PROTOCOL=version=2``、
``uploadpack.allowFilter=true``）的原始输出整段存盘；提交人、时间、内容全部固定，重复运行得到同一组 SHA。
每组四个（根提交三个）回包，对应 ``git_pack.fetch_commit_diff`` 的 2-4 次 POST：

- ``probe.bin``   ：``want <C> / deepen 1 / filter blob:none / no-progress / done``——提交对象 + 它的全部子树；
- ``newside.bin`` ：``want <C> / have <P> / deepen 1 / no-progress / done``（不带 filter）——提交改到的新 blob；
- ``oldtree.bin`` ：``want <P> / deepen 1 / filter blob:none / no-progress / done``——首父提交对象 + 它的全部子树；
- ``oldside.bin`` ：``want <P> / have <P 的父> / deepen 1 / no-progress / done``（不带 filter）——被删 / 被改路径的
  旧 blob（可达性沿父链单向包含，``have <C>`` 恒得空包，必须对首父的父做排除）；
- ``snapshot.bin``：``want <C> / deepen 1 / no-progress / done``（根提交组，代替上面三笔）——整棵快照。

``expected.json`` 由 ``git diff --numstat / --name-status -M100%`` 与 ``git cat-file -s`` 生成：状态是契约口径的
A / M / D / R，``additions`` / ``deletions`` 是 numstat 的行数（二进制为 0），``sizeBefore`` / ``sizeAfter`` 是
blob 字节数。
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
NAME, EMAIL = "Ada Lovelace", "ada@example.com"
ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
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


class Repo:
    def __init__(self, root: Path, name: str = "repo") -> None:
        self.path = root / name
        self.path.mkdir(parents=True)
        git(self.path, "init", "-q", "-b", "main", ".")
        self.tick = 0

    def _date(self) -> str:
        self.tick += 1
        return f"2026-12-01T09:{self.tick // 60:02d}:{self.tick % 60:02d}+08:00"

    def write(self, rel: str, data: bytes | str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)

    def remove(self, rel: str) -> None:
        (self.path / rel).unlink()

    def move(self, old: str, new: str) -> None:
        target = self.path / new
        target.parent.mkdir(parents=True, exist_ok=True)
        (self.path / old).rename(target)

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD").decode().strip()

    def commit(self, message: str) -> str:
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", message, date=self._date())
        return self.head()

    def merge(self, branch: str, message: str) -> str:
        git(self.path, "merge", "-q", "--no-ff", "-m", message, branch, date=self._date())
        return self.head()

    def branch(self, name: str, point: str | None = None) -> None:
        git(self.path, "branch", name, *( [point] if point else [] ))

    def checkout(self, target: str) -> None:
        git(self.path, "checkout", "-q", target)

    def blob_size(self, commit: str, rel: str) -> int:
        out = git(self.path, "cat-file", "-s", f"{commit}:{rel}")
        return int(out)

    def fetch(self, want: str, *, have: str | None = None, blob_filter: bool) -> bytes:
        lines = [f"want {want}\n"]
        if have is not None:
            lines.append(f"have {have}\n")
        lines.append("deepen 1\n")
        if blob_filter:
            lines.append("filter blob:none\n")
        lines += ["no-progress\n", "done\n"]
        request = pkt(b"command=fetch\n") + b"0001" + b"".join(pkt(line.encode()) for line in lines) + b"0000"
        return git(
            self.path, "-c", "uploadpack.allowFilter=true", "upload-pack", "--stateless-rpc", ".",
            stdin=request, v2=True,
        )


def numstat(repo: Repo, old: str, new: str) -> dict[str, dict[str, Any]]:
    """``git diff --numstat -M100%`` + ``--name-status`` → ``{路径: 条目}``（R 的键是新路径）。"""
    files: dict[str, dict[str, Any]] = {}
    raw = git(repo.path, "-c", "core.quotePath=false", "diff", "--name-status", "-M100%", old, new).decode("utf-8")
    for line in raw.splitlines():
        parts = line.split("\t")
        mark = parts[0][0]
        if mark == "R":
            files[parts[2]] = {"path": parts[2], "previousPath": parts[1], "status": "R"}
        elif mark == "A":
            files[parts[1]] = {"path": parts[1], "status": "A"}
        elif mark == "D":
            files[parts[1]] = {"path": parts[1], "status": "D"}
        else:  # M（含 T：类型变化按 modified 记）
            files[parts[1]] = {"path": parts[1], "status": "M"}
    # -z 的记录以 NUL 分隔：普通记录是 ``adds\tdels\tpath``；重命名记录的路径槽为空
    # （``adds\tdels\t``），旧路径与新路径各占一个 NUL 段。
    raw = git(repo.path, "-c", "core.quotePath=false", "diff", "--numstat", "-M100%", "-z", old, new).decode("utf-8")
    fields = raw.split("\0")
    index = 0
    while index < len(fields) and fields[index]:
        head = fields[index].split("\t")
        adds, dels = head[0], head[1]
        if head[-1] == "":  # 路径槽为空：重命名，后两段是旧路径与新路径
            path = fields[index + 2]
            index += 3
        else:
            path = head[2]
            index += 1
        entry = files[path]
        binary = adds == "-"
        entry["binary"] = binary
        entry["additions"] = 0 if binary else int(adds)
        entry["deletions"] = 0 if binary else int(dels)
        entry["sizeBefore"] = 0 if entry["status"] == "A" else repo.blob_size(old, entry.get("previousPath", path))
        entry["sizeAfter"] = 0 if entry["status"] == "D" else repo.blob_size(new, path)
    return files


def commit_meta(repo: Repo, commit: str) -> dict[str, Any]:
    fmt = "%H%x1f%P%x1f%ct%x1f%s"
    fields = git(repo.path, "log", "--format=" + fmt, "-1", commit).decode("utf-8").rstrip("\n").split("\x1f")
    return {"sha": fields[0], "parents": fields[1].split(), "committedAt": int(fields[2]), "title": fields[3]}


def emit(group: str, repo: Repo, base: str, tip: str) -> None:
    target = HERE / group
    target.mkdir(exist_ok=True)
    (target / "probe.bin").write_bytes(repo.fetch(tip, blob_filter=True))
    parent = commit_meta(repo, tip)["parents"]
    if parent:
        first = parent[0]
        (target / "newside.bin").write_bytes(repo.fetch(tip, have=first, blob_filter=False))
        (target / "oldtree.bin").write_bytes(repo.fetch(first, blob_filter=True))
        grandparent = commit_meta(repo, first)["parents"]
        if grandparent:
            (target / "oldside.bin").write_bytes(repo.fetch(first, have=grandparent[0], blob_filter=False))
        else:  # 首父是根提交：旧侧退化为首父的完整快照（同文件名，请求形状不同，假服务端按 want/have 路由）
            (target / "oldside.bin").write_bytes(repo.fetch(first, blob_filter=False))
    else:
        (target / "snapshot.bin").write_bytes(repo.fetch(tip, blob_filter=False))
    meta = commit_meta(repo, tip)
    grandparent = None
    if meta["parents"]:
        gp = commit_meta(repo, meta["parents"][0])["parents"]
        grandparent = gp[0] if gp else None
    data = {"commit": {**meta, "grandparent": grandparent}, "files": list(numstat(repo, base, tip).values())}
    (target / "expected.json").write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{group}: tip={tip[:10]} files={len(data['files'])}")


def scenario_amdr(root: Path) -> None:
    """增 / 改 / 删 / 精确重命名 / 新增二进制，一条提交里全有。"""
    repo = Repo(root)
    repo.write("docs/readme.md", "line one\nline two\nline three\n")
    repo.write("old/removed.txt", "gone soon\n")
    repo.write("src/app.py", "print('v1')\n")
    repo.commit("base state")
    base = repo.head()
    repo.write("docs/readme.md", "line one\nline two changed\nline three\nline four\n")
    repo.write("notes/added.txt", "fresh\nlines\n")
    repo.remove("old/removed.txt")
    repo.move("src/app.py", "src/main.py")
    repo.write("assets/logo.bin", bytes(range(256)) * 4)
    tip = repo.commit("change: add modify delete rename binary")
    emit("commit-amdr", repo, base, tip)


def scenario_many(root: Path) -> None:
    """一次提交新增 12 个文件（分页取全）。"""
    repo = Repo(root, "many")
    repo.write("keep.txt", "kept\n")
    repo.commit("base")
    base = repo.head()
    for index in range(1, 13):
        repo.write(f"pages/page-{index:02d}.txt", f"page {index}\nbody line\n")
    tip = repo.commit("add twelve pages")
    emit("commit-many", repo, base, tip)


def scenario_merge(root: Path) -> None:
    """合并提交：只与首父比（第二父一侧的树不算数）。"""
    repo = Repo(root, "merge")
    repo.write("main.txt", "trunk v1\n")
    repo.commit("trunk")
    repo.branch("side")
    repo.write("main.txt", "trunk v1\ntrunk v2\n")
    repo.write("trunk-only.txt", "on trunk\n")
    tip = repo.commit("trunk moves on")
    repo.checkout("side")
    repo.write("side.txt", "side work\n")
    repo.commit("side work")
    repo.checkout("main")
    merge = repo.merge("side", "merge side into main")
    emit("commit-merge", repo, tip, merge)


def scenario_second(root: Path) -> None:
    """第二条提交：首父是根提交——旧侧取不到 have，退化为首父的完整快照。"""
    repo = Repo(root, "second")
    repo.write("seed.txt", "root file\nstays\n")
    base = repo.commit("root commit")  # 首父（根提交）：第二条提交的 diff 基准
    repo.write("seed.txt", "root file\nchanged\n")
    repo.write("next.txt", "second commit adds\n")
    tip = repo.commit("second commit")
    emit("commit-second", repo, base, tip)


def scenario_root(root: Path) -> None:
    """根提交：没有父，与空树比，全部文件按新增算。"""
    repo = Repo(root, "root")
    repo.write("init.txt", "first\n")
    repo.write("sub/seed.md", "# seed\n")
    tip = repo.commit("initial commit")
    # 与空树比：git 的空树对象有固定 sha，diff 对它有效
    emit("commit-root", repo, "4b825dc642cb6eb9a060e54bf8d69288fbee4904", tip)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="wharttest-commit-packs-") as tmp:
        root = Path(tmp)
        scenario_amdr(root)
        scenario_many(root)
        scenario_merge(root)
        scenario_second(root)
        scenario_root(root)


if __name__ == "__main__":
    main()
