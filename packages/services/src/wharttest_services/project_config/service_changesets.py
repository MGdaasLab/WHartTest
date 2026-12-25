"""版本变更集（``GET /versions/{id}/changeset``）的服务规则：「上一版」的口径、取数、缓存与固化（``docs/PROJECT-CONFIG.md`` §12）。

本模块是 :class:`CoreProjectConfigService` 的变更集这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_commit`` / ``_settle`` / ``_index`` / ``_stamp`` …）与入口装饰器在 ``service`` / ``service_base``。

- **上一版**：版本按创建时间从新到旧排，取比当前版本早、未归档、且有「同仓库同引用」锚点的第一个版本；没有 → ``no_baseline``
  （不计算、不落库）。同仓库 = ``repoId`` 相同，或（仓库解除后重新关联等 id 变了的情形）``repoUrl`` 相同；同引用 = ``ref`` 相同。
  配对（``_pair_by_target``）是全局两遍：先 ``repoId`` + ``ref``，剩下的再 ``repoUrl`` + ``ref``，每个锚点至多配一次。
- **锚点的口径**：选上一版与配对读的都是版本 item 里的锚点（``_anchor_items``：进行中版本的仓库地址取仓库当前的，离开进行中后
  是冻结的快照），不是锚点里存的旧快照——对比详情必须与前端对比弹窗同一份输入，自动上一版的选基线与配对必须是同一份。
- **逐对比较**：两端 sha 相同的锚点跳过；当前版本里有、基线里没有的锚点列入 ``withoutBaseline``；其余每对经
  ``Outbound.fetch_changes``（专用执行器、出站前复核、第二档预算、自己的名额与熔断表）取 ``have..want``。
- **显式起始版本（对比详情，``base=…``）**：比的是目标版本相对用户给定的起始版本，记录另落一张表
  ``core_project_changeset_pairs``（按起始版本 + 目标版本至多一行）。锚点按仓库全局两遍对齐（先 ``repoId`` 再 ``repoUrl``，
  每个锚点至多配一次），不要求同引用——与前端对比弹窗同一规则、同一份输入（``_pair_by_repo``）；
  没有任何可比较的对 → ``ready`` + 空清单（不设 ``no_baseline``，照落一条记录）。目标版本在某个仓库上落后于起始版本时
  这一对是反向范围
  （``changes_range_reversed``）：调换 have / want 再取一次，取到就把文件状态换算回「起始 → 目标」方向、这一对列进 ``reversed``；
  仍取不到保留原来的错误。自动上一版不做这一步（反向范围照旧进 ``failed``，``reversed`` 恒为空）。
- **缓存与固化**：``fingerprint`` 是输入（基线版本 id + 各对的条目 / 仓库地址 / from / to + 无基线对应的条目）的稳定哈希，
  覆盖响应里的全部输入。已有记录且（版本已锁定 / 已发布 / 已归档（固化），或指纹相同）→ 直接返回，不取数；否则现算并落库。
  对比详情要**两个版本都已固化**才算固化；没有可用的对记录、而目标版本「自动上一版」的记录与这次的输入完全相同时直接复用它，
  不取数、不写对记录。``refresh=True`` 对带失败的记录重算（干净的 ``ready`` 不重算）。
- **落库前复核**：取数可达几十秒，期间项目或版本可能已被删除。落库经互斥区（``_commit``）：项目被删除过 → 404
  ``project_not_found``；版本不在了 → 404 ``version_not_found``（互斥区内按此刻的版本表复核，``_require_versions``：自动上一版
  复核当前版本，对比详情复核起始版本与目标版本）。两种都是一行不写——级联清理只覆盖删除那一刻已经在表里的行，变更集表对
  版本表又没有外键，写下去就是指向已删版本的孤儿行（WHTEST-711）。``delete_version`` 与这段落库同在一段互斥里。
- **发起取数即交出去**：``version_changeset(on_fetch=…)`` 在真的向 ``Outbound`` 发起取数的那一刻调用 ``on_fetch`` 一次
  （在等结果之前；回退的第二次取数不再调用）。命中缓存、已固化、无基线、没有可取数的对、复用自动上一版的记录时不调用。
  路由据此决定要不要记操作日志（§8），返回值不受影响。
- 单对失败不影响其它对（``failed`` 里列出）；全失败 → ``unavailable`` + ``reason``（第一个失败的错误码）。
  提交超过 2000、文件超过 10000 时截断并置 ``truncated``。``extra`` 恒为空，留给插件补充（本片不写不读）。
- 失败一律行内错误 ``{code, message[, data]}``，文案静态、不含远端返回的字节。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ..git_refs import Commit, FileChange
from . import remote
from .remote import inline_error, target_for
from .service_base import _fail, _guarded, _Lifecycle, _Pending, _row_id, _settled
from .service_versions import _anchor_items
from .store import ConfigStore

if TYPE_CHECKING:
    from .service import _Index

MAX_CHANGESET_COMMITS = 2000  # 变更集里提交条数的上限（超出截断、truncated=true）
MAX_CHANGESET_FILES = 10_000  # 变更集里文件条数的上限
FROZEN_STATUSES = frozenset({"locked", "released", "archived"})  # 这些状态下记录视为固化
REVERSED_RANGE = "changes_range_reversed"  # 反向范围的行内错误码（目标版本在该仓库上落后于起始版本）
# 按反向范围（目标 → 起始）取到的文件状态换算回「起始 → 目标」方向：modified 不变。
_FLIPPED_STATUS = {"added": "deleted", "deleted": "added"}


# ----------------------------------------------------------------------
# 基线与逐对比较
# ----------------------------------------------------------------------


def _same_repo(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """两个锚点指向同一仓库：``repoId`` 相同，或 ``repoUrl`` 相同（仓库解除后重新关联、id 变了）。只用来判「有没有」。"""
    return bool(one.get("repoId") and one["repoId"] == other.get("repoId")) or bool(
        one.get("repoUrl") and one["repoUrl"] == other.get("repoUrl")
    )


def _same_target(one: dict[str, Any], other: dict[str, Any]) -> bool:
    """两个锚点指向同一仓库的同一引用。"""
    return bool(one.get("ref")) and one.get("ref") == other.get("ref") and _same_repo(one, other)


def _baseline(
    targets: list[dict[str, Any]],
    version_id: str,
    ordered_versions: list[dict[str, Any]],
    repo_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """上一版：按创建时间从新到旧排，取比当前版本早、未归档、且有「同仓库同引用」锚点的第一个版本。

    ``targets`` 是当前版本的锚点（版本 item 的口径，``_anchor_items``），候选版本的锚点按同一口径读——与随后的配对是同一份输入。
    各读各的时，按锚点里的旧地址判出来的基线，配上对时可能一对都对不上（反过来该有的基线也会被跳过）。"""
    seen = False
    for other in ordered_versions:
        if other["id"] == version_id:
            seen = True
            continue
        if not seen or other["status"] == "archived":
            continue
        theirs = _anchor_items(other, repo_by_id)
        if any(_same_target(anchor, mine) for mine in targets for anchor in theirs):
            return other
    return None


def _ref_item(anchor: dict[str, Any], repo: dict[str, Any] | None, *, live: bool) -> dict[str, Any]:
    """``failed`` / ``withoutBaseline`` / ``reversed`` 的条目。
    仓库已解除时 ``repoId`` 为 null、名称取锚点快照（与版本 item 一致）。"""
    return {
        "repoId": repo["id"] if repo is not None else None,
        "repoName": repo["name"] if repo is not None and live else str(anchor.get("repoName") or ""),
        "ref": str(anchor.get("ref") or ""),
    }


def _pair_in_two_passes(
    targets: list[dict[str, Any]],
    bases: list[dict[str, Any]],
    keys: tuple[tuple[str, ...], ...],
) -> list[dict[str, Any] | None]:
    """全局两遍配对（两个模式共用同一个裁决）：``keys`` 的每一项是一遍，按这几列都相同来配；靠前的遍优先，配上的锚点
    （两侧都是）不再参与后面的遍，所以**每个锚点至多配一次**。返回与 ``targets`` 一一对应的列表，每一项是配上的基线锚点、
    没配上为 ``None``。

    不是逐个目标锚点取首个命中（WHTEST-710）：仓库改过地址、另一个仓库用上它原来的地址时，「逐个取首个命中」会先按地址
    把别人抢走，按 ``repoId`` 本来能对上的那一对反被拆开。任一侧这几列里有空值的（仓库已解除关联、没有地址）不参与那一遍；
    同一个键在基线侧出现多次时（经接口造不出来，兜底同前端 ``compareVersions``）取最后一个，已被配走的不再往前找。"""
    pairs: list[dict[str, Any] | None] = [None] * len(targets)
    taken: set[int] = set()
    for columns in keys:
        lookup = {
            tuple(base[column] for column in columns): index
            for index, base in enumerate(bases)
            if all(base.get(column) for column in columns)
        }
        for index, target in enumerate(targets):
            if pairs[index] is None and all(target.get(column) for column in columns):
                found = lookup.get(tuple(target[column] for column in columns))
                if found is not None and found not in taken:
                    pairs[index] = bases[found]
                    taken.add(found)
    return pairs


def _pair_by_target(
    targets: list[dict[str, Any]], bases: list[dict[str, Any]]
) -> list[dict[str, Any] | None]:
    """自动上一版的配对——「同仓库同引用」：先按 ``repoId`` + ``ref``，剩下的再按 ``repoUrl`` + ``ref``
    （仓库解除后重新关联、id 变了的情形）。"""
    return _pair_in_two_passes(targets, bases, (("repoId", "ref"), ("repoUrl", "ref")))


def _pair_by_repo(
    targets: list[dict[str, Any]], bases: list[dict[str, Any]]
) -> list[dict[str, Any] | None]:
    """对比详情的配对——只按仓库、不要求同引用：与对比弹窗的 ``compareVersions``
    （``apps/web/src/pages/project/versions/VersionsPage.compare.ts``）是同一个规则，
    先按 ``repoId``、再按 ``repoUrl``。两边的结论才会相同——否则界面展示的比较范围与实际取数的范围不符（WHTEST-710）。
    规则相同了，输入还得是同一份（版本 item 里的 ``anchors``，见 ``_anchor_items``）。"""
    return _pair_in_two_passes(targets, bases, (("repoId",), ("repoUrl",)))


def _plan(
    version: dict[str, Any],
    repo_by_id: dict[str, dict[str, Any]],
    targets: list[dict[str, Any]],
    bases: list[dict[str, Any] | None],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """逐对比较：返回 (待取数的对, withoutBaseline)。``targets`` 是当前版本的锚点，``bases`` 与它一一对应——每一项是配上的
    基线锚点、没配上为 ``None``（配对见 ``_pair_by_target`` / ``_pair_by_repo``）。
    对 = ``{item, repo | None, url, have, want}``；仓库已解除的也在对里（``repo`` 为 None，取数阶段按 ``repo_unlinked``
    失败，不出站）。"""
    live = version["status"] == "active"
    pairs: list[dict[str, Any]] = []
    without: list[dict[str, Any]] = []
    for mine, base in zip(targets, bases, strict=True):
        if base is None:
            without.append(_ref_item(mine, repo_by_id.get(mine.get("repoId") or ""), live=live))
            continue
        if mine.get("sha") == base.get("sha"):
            continue
        repo = repo_by_id.get(mine.get("repoId") or "")
        pairs.append(
            {
                "item": _ref_item(mine, repo, live=live),
                "repo": repo,
                "url": repo["url"] if repo is not None else str(mine.get("repoUrl") or ""),
                "have": str(base.get("sha") or ""),
                "want": str(mine.get("sha") or ""),
            }
        )
    return pairs, without


def _canonical(entry: dict[str, Any]) -> str:
    """排序键：条目里的 ``repoId`` 可为 null，字典之间不能直接比大小，按规范串排。"""
    return json.dumps(entry, sort_keys=True)


def _fingerprint(baseline_id: str, pairs: list[dict[str, Any]], without: list[dict[str, Any]]) -> str:
    """输入的稳定哈希：基线版本 id + 各对的 (条目, 仓库地址, from, to) + 无基线对应的条目，与出现顺序无关。

    条目（``repoId`` / ``repoName`` / ``ref``）原样进响应，所以也是输入：版本新增 / 移除无基线对应的锚点、仓库改名、
    解除后重新关联（id 变了）都得让缓存失效——只看地址 / from / to 时这些变化会命中旧记录、返回过期清单。
    ``pair["repo"]`` 是仓库整行（含 ``secret_id`` 与同步状态），不进指纹。"""
    entries = [
        {"item": pair["item"], "url": pair["url"], "have": pair["have"], "want": pair["want"]} for pair in pairs
    ]
    payload = json.dumps(
        {
            "baseline": baseline_id,
            "pairs": sorted(entries, key=_canonical),
            "without": sorted(without, key=_canonical),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# ----------------------------------------------------------------------
# 结果形状
# ----------------------------------------------------------------------


def _loads(text: Any) -> list[dict[str, Any]]:
    try:
        value = json.loads(text) if isinstance(text, str) and text else []
    except ValueError:
        return []
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _commit_item(commit: Commit, item: dict[str, Any]) -> dict[str, Any]:
    return {
        "sha": commit.sha,
        "parents": list(commit.parents),
        "authorName": commit.author_name,
        "authorEmail": commit.author_email,
        "authorTime": commit.author_time,
        "committerName": commit.committer_name,
        "committerEmail": commit.committer_email,
        "commitTime": commit.committer_time,
        "summary": commit.summary,
        "repoId": item["repoId"],
        "repoName": item["repoName"],
    }


def _file_item(change: FileChange, item: dict[str, Any], *, flip: bool = False) -> dict[str, Any]:
    """``flip``：这一对是按反向范围（目标 → 起始）取到的，文件状态换算回「起始 → 目标」方向（added ↔ deleted）。"""
    status = _FLIPPED_STATUS.get(change.status, change.status) if flip else change.status
    return {
        "path": change.path,
        "status": status,
        "repoId": item["repoId"],
        "repoName": item["repoName"],
    }


def _contributors(commits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (姓名, 邮箱) 计提交数，提交数降序、再按姓名与邮箱。"""
    counts: dict[tuple[str, str], int] = {}
    for commit in commits:
        key = (commit["authorName"], commit["authorEmail"])
        counts[key] = counts.get(key, 0) + 1
    return [
        {"name": name, "email": email, "commits": counts[(name, email)]}
        for name, email in sorted(counts, key=lambda key: (-counts[key], key))
    ]


def _item(
    version_id: str,
    status: str,
    baseline: dict[str, Any] | None,
    *,
    commits: list[dict[str, Any]],
    files: list[dict[str, Any]],
    contributors: list[dict[str, Any]],
    failed: list[dict[str, Any]],
    without: list[dict[str, Any]],
    truncated: bool,
    computed_at: str | None,
    rolled_back: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    return {
        "versionId": version_id,
        "status": status,
        "baseline": {"versionId": baseline["id"], "name": baseline["name"]} if baseline is not None else None,
        "summary": {"commits": len(commits), "files": len(files), "contributors": len(contributors)},
        "commits": commits,
        "files": files,
        "contributors": contributors,
        "failed": failed,
        "withoutBaseline": without,
        "truncated": truncated,
        "computedAt": computed_at,
        "reversed": list(rolled_back),
    }


def _from_record(
    index: _Index, record: dict[str, Any], *, explicit: bool = False
) -> dict[str, Any]:
    """读回一条记录：基线名称按此刻的版本表取（基线已删除时为空串），其余各列原样。

    ``explicit``：这是对比详情的对记录——基线列叫 ``base_version_id``，按反向范围取到的那几对在 ``reversed_json``；
    自动上一版的记录没有回退。"""
    baseline_id = record["base_version_id"] if explicit else record["baseline_version_id"]
    baseline = (
        {"id": baseline_id, "name": next((v["name"] for v in index.versions if v["id"] == baseline_id), "")}
        if baseline_id
        else None
    )
    commits, files = _loads(record["commits_json"]), _loads(record["files_json"])
    contributors = _loads(record["contributors_json"])
    return _item(
        record["version_id"],
        record["status"],
        baseline,
        commits=commits,
        files=files,
        contributors=contributors,
        failed=_loads(record["failed_json"]),
        without=_loads(record["without_baseline_json"]),
        truncated=bool(record["truncated"]),
        computed_at=record["computed_at"],
        rolled_back=_loads(record["reversed_json"]) if explicit else [],
    )


def _result_columns(
    result: dict[str, Any], without: list[dict[str, Any]], computed_at: str
) -> dict[str, Any]:
    """落库的记录里随取数结果走的各列（自动上一版与对比详情两种记录共用）。"""
    return {
        "status": result["status"],
        "reason": result["reason"],
        "commits_json": json.dumps(result["commits"], ensure_ascii=False),
        "files_json": json.dumps(result["files"], ensure_ascii=False),
        "contributors_json": json.dumps(result["contributors"], ensure_ascii=False),
        "failed_json": json.dumps(result["failed"], ensure_ascii=False),
        "without_baseline_json": json.dumps(without, ensure_ascii=False),
        "truncated": 1 if result["truncated"] else 0,
        "extra_json": "{}",
        "computed_at": computed_at,
    }


def _has_failures(record: dict[str, Any]) -> bool:
    return bool(_loads(record["failed_json"]))


def _same_inputs(record: dict[str, Any], base_id: str, fingerprint: str) -> bool:
    """目标版本「自动上一版」的记录与这次的对是不是同一份输入：它的基线就是这个起始版本、指纹相同（指纹覆盖全部输入，
    相同即结果相同——相邻版本、引用没变时就是这种情况），且没有反向范围的对：对比详情对那种对会调换方向再取一次，
    结果不保证相同。"""
    return (
        record["baseline_version_id"] == base_id
        and record["fingerprint"] == fingerprint
        and all(entry["error"]["code"] != REVERSED_RANGE for entry in _loads(record["failed_json"]))
    )


class _ChangesetsMixin:
    """版本变更集的一个公开方法。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；下面几行只是注解。"""

    _store: ConfigStore
    _outbound: remote.Outbound
    _lifecycle: _Lifecycle

    @_guarded
    @_settled
    async def version_changeset(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        base: str | None = None,
        refresh: bool = False,
        on_fetch: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """相对上一版（或显式的起始版本）的提交 / 文件 / 参与人（见模块说明）。这是会写缓存的 GET：项目已归档照常可读；
        版本不在 → 404。

        ``base``：显式的起始版本（对比详情），比的是目标版本相对它；不给就是自动判定的上一版。起始版本与目标版本相同
        → 400 ``invalid_base``，不存在 → 404 ``version_not_found``。

        ``on_fetch``：真的向 ``Outbound`` 发起取数的那一刻调用一次（在等结果之前），此后的成败都算这次调用取过数；
        命中缓存、已固化、无基线、没有可取数的对、复用自动上一版的记录时不调用。路由据此决定要不要留痕，返回值不受影响。
        """
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            if base is None:
                return await self._from_previous(
                    tenant_id, project_id, version, pending, refresh=refresh, on_fetch=on_fetch
                )
            return await self._from_base(
                tenant_id, project_id, version, pending, base, refresh=refresh, on_fetch=on_fetch
            )
        finally:
            self._lifecycle.end(pending)

    async def _from_previous(
        self,
        tenant_id: str,
        project_id: str,
        version: dict[str, Any],
        pending: _Pending,
        *,
        refresh: bool,
        on_fetch: Callable[[], None] | None,
    ) -> dict[str, Any]:
        """自动判定的上一版：没有 → ``no_baseline``（不计算、不落库）；记录按 (租户, 项目, 版本) 至多一行。"""
        record = await self._io(self._store.get_changeset, tenant_id, project_id, version["id"])
        index = await self._index(tenant_id, project_id, secrets=False)
        forced = refresh and record is not None and _has_failures(record)
        # 已固化的记录原样返回（基线名称按此刻的版本表补）；只有带失败的记录才接受 refresh 重算
        if record is not None and version["status"] in FROZEN_STATUSES and not forced:
            return _from_record(index, record)
        # 选上一版与配对读的都是版本 item 里的锚点（进行中版本的仓库地址取仓库当前的，不是锚点里的旧快照）
        targets = _anchor_items(version, index.repo_by_id)
        baseline = _baseline(targets, version["id"], index.ordered_versions, index.repo_by_id)
        if baseline is None:
            return _item(
                version["id"],
                "no_baseline",
                None,
                commits=[],
                files=[],
                contributors=[],
                failed=[],
                without=[],
                truncated=False,
                computed_at=None,
            )
        pairs, without = _plan(
            version,
            index.repo_by_id,
            targets,
            _pair_by_target(targets, _anchor_items(baseline, index.repo_by_id)),
        )
        fingerprint = _fingerprint(baseline["id"], pairs, without)
        if record is not None and record["fingerprint"] == fingerprint and not forced:
            return _from_record(index, record)
        result = await self._compute(
            tenant_id, project_id, pairs, without, refresh=refresh, on_fetch=on_fetch
        )
        # 与删除项目、删除版本互斥：取数期间项目被删除过 → 404 project_not_found，当前版本被删除过 → 404 version_not_found，
        # 都一行不写（不会留下指向已删项目 / 已删版本的行）
        stored = await self._commit(
            pending,
            None,
            lambda: self._io(
                self._store.put_changeset,
                {
                    "id": f"chg-{uuid4().hex}",
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "version_id": version["id"],
                    "baseline_version_id": baseline["id"],
                    "fingerprint": fingerprint,
                    **_result_columns(result, without, self._stamp()),
                },
            ),
            guard=lambda: self._require_versions(tenant_id, project_id, version["id"]),
        )
        out = _from_record(index, stored)
        if result.get("status") == "ready":
            self._emit_event(
                "version_changeset",
                {
                    "tenantId": tenant_id,
                    "projectId": project_id,
                    "versionId": version["id"],
                    "versionName": str(version.get("name") or ""),
                    "baselineVersionId": baseline["id"],
                    "baselineVersionName": str(baseline.get("name") or ""),
                    "commitCount": len(result.get("commits") or ()),
                    "fileCount": len(result.get("files") or ()),
                    "truncated": bool(result.get("truncated")),
                },
            )
        return out

    async def _from_base(
        self,
        tenant_id: str,
        project_id: str,
        version: dict[str, Any],
        pending: _Pending,
        base: str,
        *,
        refresh: bool,
        on_fetch: Callable[[], None] | None,
    ) -> dict[str, Any]:
        """显式的起始版本（对比详情）：记录按 (租户, 项目, 起始版本, 版本) 至多一行；没有可比较的对也照算照落。"""
        base_id = _row_id(base, "version_not_found")
        if base_id == version["id"]:
            raise _fail("invalid_base")
        start = await self._io(self._store.get_version, tenant_id, project_id, base_id)
        if start is None:
            raise _fail("version_not_found", http_status=404)
        record = await self._io(
            self._store.get_changeset_pair, tenant_id, project_id, base_id, version["id"]
        )
        index = await self._index(tenant_id, project_id, secrets=False)
        # 配对读的是版本 item 里的那份锚点——对比弹窗拿到的就是它（进行中版本的仓库地址取仓库当前的，不是锚点里的旧快照）
        targets = _anchor_items(version, index.repo_by_id)
        pairs, without = _plan(
            version,
            index.repo_by_id,
            targets,
            _pair_by_repo(targets, _anchor_items(start, index.repo_by_id)),
        )
        fingerprint = _fingerprint(base_id, pairs, without)
        forced = record is not None and refresh and _has_failures(record)
        # 两个版本都已固化才算固化（输入变了也不重算）；只有带失败的记录才接受 refresh 重算
        frozen = version["status"] in FROZEN_STATUSES and start["status"] in FROZEN_STATUSES
        if record is not None and not forced and (frozen or record["fingerprint"] == fingerprint):
            return _from_record(index, record, explicit=True)
        # 没有可用的对记录：目标版本「自动上一版」的记录若与这次的输入完全相同，直接复用——不取数、不写对记录
        previous = (
            None
            if forced
            else await self._io(self._store.get_changeset, tenant_id, project_id, version["id"])
        )
        if (
            previous is not None
            and not (refresh and _has_failures(previous))
            and _same_inputs(previous, base_id, fingerprint)
        ):
            return _from_record(index, previous)
        result = await self._compute(
            tenant_id,
            project_id,
            pairs,
            without,
            refresh=refresh,
            on_fetch=on_fetch,
            reverse_fallback=True,
        )
        # 与删除项目、删除版本互斥：取数期间项目被删除过 → 404 project_not_found，起始版本或目标版本被删除过 →
        # 404 version_not_found，都一行不写（不会留下指向已删项目 / 已删版本的行）
        stored = await self._commit(
            pending,
            None,
            lambda: self._io(
                self._store.put_changeset_pair,
                {
                    "id": f"chp-{uuid4().hex}",
                    "tenant_id": tenant_id,
                    "project_id": project_id,
                    "version_id": version["id"],
                    "base_version_id": base_id,
                    "fingerprint": fingerprint,
                    **_result_columns(result, without, self._stamp()),
                    "reversed_json": json.dumps(result["reversed"], ensure_ascii=False),
                },
            ),
            guard=lambda: self._require_versions(tenant_id, project_id, version["id"], base_id),
        )
        return _from_record(index, stored, explicit=True)

    async def _compute(
        self,
        tenant_id: str,
        project_id: str,
        pairs: list[dict[str, Any]],
        without: list[dict[str, Any]],
        *,
        refresh: bool,
        on_fetch: Callable[[], None] | None = None,
        reverse_fallback: bool = False,
    ) -> dict[str, Any]:
        """逐对取数（并发受取数名额约束）→ 合并、排序、截断。单对失败只记进 ``failed``；全失败 → ``unavailable``。
        ``refresh`` 让每对穿透一次组合冷却（用户点了重试）。

        ``reverse_fallback``（对比详情）：按反向范围应答的那几对调换 have / want 再取一次（见模块说明）。"""
        failed: list[dict[str, Any]] = []
        fetchable = [pair for pair in pairs if pair["repo"] is not None]
        failed += [{**pair["item"], "error": inline_error("repo_unlinked")} for pair in pairs if pair["repo"] is None]
        if fetchable and on_fetch is not None:
            # 发起出站之前就交出去：之后的成败（整单失败、请求被取消）都算这次取过数，路由的留痕不依赖结果
            on_fetch()
        outcomes = await self._fetch_ranges(
            tenant_id,
            project_id,
            [(pair, pair["have"], pair["want"]) for pair in fetchable],
            refresh=refresh,
        )
        rolled_back: set[int] = set()
        if reverse_fallback:
            again = [
                index
                for index, outcome in enumerate(outcomes)
                if not outcome.ok and (outcome.error or {}).get("code") == REVERSED_RANGE
            ]
            if again:
                # 回退：目标版本在这个仓库上落后于起始版本（引用被回退过，或两个版本的先后反了），换一个方向取得到。
                # 提交是「起始版本里有、目标版本里没有」的，照列；文件状态在合并时换算回「起始 → 目标」方向。
                # 调换后仍取不到 → 保留原来的反向范围错误（确定性结果，重试不会变）。
                swapped = await self._fetch_ranges(
                    tenant_id,
                    project_id,
                    [
                        (fetchable[index], fetchable[index]["want"], fetchable[index]["have"])
                        for index in again
                    ],
                    refresh=refresh,
                )
                for index, outcome in zip(again, swapped, strict=True):
                    if outcome.ok:
                        outcomes[index] = outcome
                        rolled_back.add(index)
        commits: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        truncated = False
        for index, (pair, outcome) in enumerate(zip(fetchable, outcomes, strict=True)):
            if not outcome.ok:
                failed.append({**pair["item"], "error": outcome.error})
                continue
            changes = outcome.changes
            item, flip = pair["item"], index in rolled_back
            commits += [_commit_item(commit, item) for commit in changes.commits]
            files += [_file_item(change, item, flip=flip) for change in changes.files]
            truncated = truncated or changes.truncated
        commits.sort(key=lambda commit: (-commit["commitTime"], commit["sha"]))
        files.sort(key=lambda change: (change["repoName"], change["path"]))
        truncated = truncated or len(commits) > MAX_CHANGESET_COMMITS or len(files) > MAX_CHANGESET_FILES
        commits, files = commits[:MAX_CHANGESET_COMMITS], files[:MAX_CHANGESET_FILES]
        unavailable = bool(pairs) and len(failed) == len(pairs)
        return {
            "status": "unavailable" if unavailable else "ready",
            "reason": failed[0]["error"]["code"] if unavailable else None,
            "commits": commits,
            "files": files,
            "contributors": _contributors(commits),
            "failed": failed,
            "reversed": [fetchable[index]["item"] for index in sorted(rolled_back)],
            "truncated": truncated,
        }

    async def _fetch_ranges(
        self,
        tenant_id: str,
        project_id: str,
        ranges: list[tuple[dict[str, Any], str, str]],
        *,
        refresh: bool,
    ) -> list[remote.RangeOutcome]:
        """一批 ``(对, have, want)`` 同时取数，并发受取数名额约束。"""
        # return_exceptions：主密钥不可用 / 密钥不存在时每一对都会抛同一个错，先收齐再抛第一个，不留「异常从未被取回」的任务
        outcomes = await asyncio.gather(
            *(
                self._outbound.fetch_changes(
                    tenant_id,
                    project_id,
                    target_for(pair["item"]["repoId"], pair["url"], pair["repo"]["secret_id"]),
                    have=have,
                    want=want,
                    explicit=refresh,
                )
                for pair, have, want in ranges
            ),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        return [outcome for outcome in outcomes if isinstance(outcome, remote.RangeOutcome)]
