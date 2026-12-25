# tests/fixtures/git_refs/

`git_refs` 协议解析用的 **真实录制件**：2026-11-26 对公网仓库做只读匿名请求（`GET info/refs`、
`POST git-upload-pack` 的 ls-refs），按线上原始字节保存。大响应只做了「整行丢弃」的裁剪，留下的每一行
pkt-line 仍是原始字节（含长度前缀），没有重新编码。不要手工编辑：行尾一旦被转换，长度前缀就对不上。

| 文件 | 来源 | 内容 |
|---|---|---|
| `github-v2-info-refs.bin` | github.com/octocat/Hello-World | v2 能力通告（`Git-Protocol: version=2` 的 info/refs） |
| `github-v2-ls-refs.bin` | 同上 | 三条 ref-prefix 一次拿全：HEAD（带 symref-target）+ 3 个分支 |
| `github-v2-ls-refs-head.bin` | 同上 | 只带 `ref-prefix HEAD` 的 ls-refs 回包 |
| `github-v0-info-refs.bin` | 同上（裁剪） | v0 通告：`symref=HEAD:`、`refs/pull/*`（解析器应忽略） |
| `gitea-v2-info-refs.bin` / `gitea-v2-ls-refs.bin` | gitea.com/gitea/gitea | 另一家的 v2 能力通告与 ls-refs 回包 |
| `gitea-v0-info-refs.bin` | gitea.com/gitea/gitea | 完整 v0 通告（单分支） |
| `gitlab-v2-info-refs.bin` | gitlab.com/gitlab-org/gitlab | GitLab 的 v2 能力通告 |
| `gitlab-v2-ls-refs.bin` | 同上（裁剪） | 含 `#` 开头字符的分支名与附注标签的 `peeled:` 行 |
| `gitgit-v0-info-refs.bin` | github.com/git/git（裁剪） | v0 通告里附注标签的 `^{}` 剥离行 |

## `packs/`：fetch 回包（离线生成，不是录制件）

由 `packs/gen_packs.py` 用本机 git 2.56 在临时仓库里离线生成（`git upload-pack --stateless-rpc`，`GIT_PROTOCOL=version=2`），**测试运行时不调用 git**；重复运行脚本得到同一组 SHA。改内容请整组重新生成本目录。

| 文件 | 内容 |
|---|---|
| `info-refs.bin` | v2 能力通告（`uploadpack.allowFilter=true`：`fetch=shallow wait-for-done filter`），前面补了 smart HTTP 的 `# service` 前导行 |
| `<组>/base.bin` | `command=fetch / want <have> / deepen 1 / filter blob:none / no-progress / done` 的回包：`shallow-info` 段 + side-band 的 packfile |
| `<组>/range.bin` | `command=fetch / want <want> / have <have> / filter blob:none / no-progress / done` 的回包；`ofs-delta` 组多带 `ofs-delta` 行 |
| `<组>/expected.json` | `have` / `want`、`git log --format` 生成的提交清单（`summary` 截到 300 字符）、`git diff --name-status` 生成的文件变更、`git verify-pack -v` 数出的 delta 对象数 |

四组：`linear`（线性历史：子目录、增 / 改 / 删、文件变成目录、空消息、超长标题、负时区；另有 `base-with-blobs.bin` 是不带 `filter` 的基线回包）、`merge`（范围内的合并提交）、`ofs-delta` 与 `ref-delta`（同一仓库的三十个相似提交，范围包各含 58 个 delta 对象，分别是 OFS_DELTA 与 REF_DELTA）。

`commit-*` 五组是「按单条提交取改动」（`git_pack.fetch_commit_diff`，生成脚本 ``gen_commit_packs.py``）的回包：
`probe.bin`（探测：``deepen 1`` + ``filter blob:none``）、`newside.bin`（``have`` 首父，不带 filter）、`oldtree.bin`
（首父的树）、`oldside.bin`（``have`` 首父的父；首父是根提交时是首父的完整快照），根提交组只有 `probe.bin` 与
`snapshot.bin`（整棵快照）。五组：`commit-amdr`（增 / 改 / 删 / 精确重命名 / 二进制）、`commit-many`（12 个文件，分页）、
`commit-merge`（合并提交按首父）、`commit-second`（首父是根提交，旧侧退化为快照）、`commit-root`（根提交全部按新增）。
