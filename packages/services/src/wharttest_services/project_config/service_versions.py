"""版本控制（``/versions``）的服务规则：入参校验、wire item 与 list / create / update / anchors / lock / unlock /
release / archive / delete（design-v2 §2.3、§2.4、§4.2、§6.5、§7.3）。

本模块是 :class:`CoreProjectConfigService` 的版本这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_commit`` / ``_settle`` / ``_index`` / ``_anchors_linked`` …）、校验辅助与入口装饰器在 ``service`` /
``service_base``；锚点回写用到的 ``_ref_input`` 依赖仓库模块的 ``_check_ref_name``。

- 锚点 ``[{repoId, ref, sha?}]``：仓库必须属于本项目（404、零出站）→ 引用名 400 → 同仓库只出现一次 400 → 实时解析，
  任一解析不了整单不落库。带 ``sha`` 的锚点再按 ``fetch_commits(want=sha, depth=1)`` 确认远端有这个提交（没有 → 行内
  ``remote_commit_missing`` 计入 unresolved，一行不写；其它远端失败整单失败）。只改名 / 改备注不出网。
- 状态机 ``active → locked → released → archived``（进行中可直接归档）：迁移带 ``status + rev`` 的 CAS 条件；
  离开进行中时把仓库当时的名称 / 地址写进锚点快照，之后读时不再覆盖。
- 编辑的并发保护：版本项输出 ``rev``；``PUT`` 请求体可带客户端打开编辑时的 ``rev``，与库里当前的不一致 → 409 ``version_stale``（与「状态不允许」
  的 ``version_state_conflict`` 分开，前端据此给「载入最新内容」而不提供覆盖），一行不写、零出站；落库仍带 ``rev + status`` 条件，判定与写入之间被
  并发改写同样不覆盖。不带 ``rev`` 的客户端照旧最后写入者胜。
- 条件写入（``status + rev``）0 行后重读这一行，按真实原因报（``_transition``）：版本已不在 → 404 ``version_not_found``；状态已不是条件里的那个
  （出网解析期间被锁定 / 发布 / 归档…）→ 409 ``version_state_conflict``；仍是那个状态只是 ``rev`` 变了（被别人改了内容）→ 409 ``version_stale``。
  每个错误码在所有路径上只用它自己的静态文案：``version_stale`` 只说「被别人改了内容」。
- 新建 / 编辑与「解除关联」「改地址」互斥：落库前在互斥区内复核每个锚点的仓库仍在（404）、此刻的地址与解析锚点时一致
  （409 ``repo_address_changed``，由调用方重试）——锚点的 ref / sha 是在旧地址上解析出来的，不能存到新地址上。
- 删除版本整段在互斥区内：与变更集落库前的「版本仍在」复核同在一把锁里（WHTEST-711，见 ``delete_version``）。
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from .. import git_refs
from ..git_refs import Advertisement
from . import remote
from .remote import Outcome, RangeOutcome, inline_error, target_for
from .service_base import (
    _F_ANCHORS,
    _F_NAME,
    _F_NOTE,
    _F_REF,
    _F_REV,
    Actor,
    Recheck,
    _dump_anchors,
    _fail,
    _guarded,
    _invalid,
    _Lifecycle,
    _load_anchors,
    _object,
    _Pending,
    _row_id,
    _settled,
    _text,
)
from .service_hooks import hook_url
from .service_repos import _check_ref_name, _outcome_failure
from .store import ConfigStore

if TYPE_CHECKING:
    from .service import _Index

MAX_VERSIONS = 200  # 每项目版本上限
_SHA_RE = re.compile(r"[0-9a-f]{40}")


# ----------------------------------------------------------------------
# 入参校验
# ----------------------------------------------------------------------


def _ref_input(value: Any) -> str:
    """锚点引用：短名或完整名（``refs/heads/<x>`` 归一成短名，同名分支与标签并存时取分支）。"""
    text = _text(value, _F_REF, required=True)
    if text.startswith(git_refs.HEADS):
        return _check_ref_name(text[len(git_refs.HEADS) :], _F_REF)
    if text.startswith(git_refs.TAGS):
        _check_ref_name(text[len(git_refs.TAGS) :], _F_REF)
        return text
    if text.startswith("refs/"):
        raise _invalid(_F_REF)
    return _check_ref_name(text, _F_REF)


def _rev_input(value: Any) -> int:
    """请求体里的 ``rev``（客户端打开编辑时的修订号）：不小于 0 的整数，``bool`` 不算；带了就参与并发保护。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _invalid(_F_REV)
    return value


def _anchors_input(value: Any) -> list[dict[str, str]]:
    """请求体里的 ``anchors``：``[{repoId, ref, sha?}]``；引用名在仓库确认存在之后再校验。

    ``sha`` 可选：给了就必须是 40 位小写十六进制（400 ``invalid_anchors``，零出站），
    远端有没有这个提交由 :meth:`_prepare_anchors` 按仓库解析之后确认。"""
    if not isinstance(value, list):
        raise _invalid(_F_ANCHORS)
    items: list[dict[str, str]] = []
    for item in value:
        repo_id = item.get("repoId") if isinstance(item, dict) else None
        if not isinstance(repo_id, str) or not repo_id:
            raise _fail("repo_not_found", data={"field": "anchors"}, http_status=404)
        entry = {"repoId": repo_id, "ref": item.get("ref")}
        sha = item.get("sha") if isinstance(item, dict) else None
        if sha is not None:
            if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
                # 独立错误码：通用的 invalid_anchors 那句（同一仓库只能出现一次）对提交号格式错词不达意。
                raise _fail("invalid_anchor_sha", data={"field": "anchors"})
            entry["sha"] = sha
        items.append(entry)
    return items


def _ref_key(value: Any) -> str:
    """``ref`` 的比较键（沿用库锚点的匹配用）：按 :func:`_ref_input` 的同一套归一——``refs/heads/<x>`` 归成短名 ``<x>``、
    ``refs/tags/<y>`` 与其它 ``refs/*`` 原样。非法引用归不出匹配就不沿用，到 :func:`_ref_input` 照常 400。"""
    text = value.strip() if isinstance(value, str) else ""
    if text.startswith(git_refs.HEADS):
        return text[len(git_refs.HEADS) :]
    return text


def _resolved_on(inputs: list[dict[str, Any]], index: _Index) -> dict[str, str]:
    """锚点是在哪些仓库地址上解析出来的（``repoId → url``，取入口那份索引）：落库前互斥区内复核仓库此刻的地址仍与之一致。"""
    return {item["repoId"]: index.repo_by_id[item["repoId"]]["url"] for item in inputs}


def _anchor_rows(
    anchors: list[dict[str, Any]],
    outcomes: dict[str, Outcome],
    repo_by_id: dict[str, dict[str, Any]],
    *,
    snapshot_names: bool = False,
) -> list[dict[str, Any]]:
    """逐行结果（§7.0）：``{repoId, repoName, ref, sha, ok, error}``。仓库已解除关联 → ``repo_unlinked``；
    引用不存在 → ``remote_ref_missing``；其余错误照抄出站结果。

    ``snapshot_names``：离开进行中的版本用锚点快照里的仓库名（读时不再覆盖）。
    """
    rows: list[dict[str, Any]] = []
    for anchor in anchors:
        repo = repo_by_id.get(anchor.get("repoId") or "")
        ref = str(anchor.get("ref") or "")
        if repo is None:
            rows.append(
                {
                    "repoId": None,
                    "repoName": str(anchor.get("repoName") or ""),
                    "ref": ref,
                    "sha": None,
                    "ok": False,
                    "error": inline_error("repo_unlinked"),
                }
            )
            continue
        outcome = outcomes.get(repo["id"])
        error = outcome.error if outcome is not None and not outcome.ok else None
        row: dict[str, Any] = {
            "repoId": repo["id"],
            "repoName": str(anchor.get("repoName") or "") if snapshot_names else repo["name"],
            "ref": ref if ref.startswith("refs/") else f"{git_refs.HEADS}{ref}",
            "sha": None,
            "ok": False,
            "error": error,
        }
        if error is None and outcome is not None and outcome.advertisement is not None:
            found = outcome.advertisement.resolve(ref)
            if found is None:
                row["error"] = inline_error("remote_ref_missing")
            else:
                row.update(ref=found[0], sha=found[1], ok=True)
        rows.append(row)
    return rows


def _snapshot(
    anchors: list[dict[str, Any]], repo_by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """离开进行中时：把仓库当时的名称 / 地址写进每个锚点（``repoId`` 为 null 的保持快照）。"""
    frozen = []
    for anchor in anchors:
        repo = repo_by_id.get(anchor.get("repoId") or "")
        frozen.append(
            {
                **anchor,
                "repoName": repo["name"] if repo is not None else str(anchor.get("repoName") or ""),
                "repoUrl": repo["url"] if repo is not None else str(anchor.get("repoUrl") or ""),
            }
        )
    return frozen


def _anchor_items(
    version: dict[str, Any],
    repo_by_id: dict[str, dict[str, Any]],
    hook_by_anchor: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """版本 item 里的锚点（对外唯一口径）：进行中版本的读时取仓库当前的名称 / 地址；离开进行中后用冻结的快照（§2.4）。

    每个锚点多带 Webhook 两个字段：``hookEnabled`` / ``hookUrl`` 按 ``(版本, 仓库)`` 查版本 Webhook 表
    （没传索引的调用方——变更集 / 差异说明的配对口径——恒为 False / null）。
    版本列表 / 详情给前端的、版本变更集选上一版与配对用的必须是同一份：两边各读各的（比如一边读锚点里存的旧地址、
    另一边读仓库当前的地址）时，界面展示的比较范围与实际取数的范围会对不上（WHTEST-710）。"""
    live = version["status"] == "active"
    hooks = hook_by_anchor if hook_by_anchor is not None else {}
    anchors: list[dict[str, Any]] = []
    for anchor in _load_anchors(version["anchors_json"]):
        repo = repo_by_id.get(anchor.get("repoId") or "")
        hook = hooks.get((version["id"], anchor.get("repoId") or "")) if repo is not None else None
        anchors.append(
            {
                # 并发残留的悬空 repoId：输出 null，名称与地址保持快照
                "repoId": repo["id"] if repo is not None else None,
                "repoName": (
                    repo["name"] if repo is not None and live else str(anchor.get("repoName") or "")
                ),
                "repoUrl": (
                    repo["url"] if repo is not None and live else str(anchor.get("repoUrl") or "")
                ),
                "ref": str(anchor.get("ref") or ""),
                "sha": str(anchor.get("sha") or ""),
                "hookEnabled": hook is not None,
                "hookUrl": hook_url(hook["id"]) if hook is not None else None,
            }
        )
    return anchors


class _VersionsMixin:
    """版本的九个公开方法与锚点回写。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；
    下面几行只是注解，不起赋值作用。"""

    _store: ConfigStore
    _outbound: remote.Outbound
    _lifecycle: _Lifecycle

    async def _resolve_anchors(
        self,
        tenant_id: str,
        project_id: str,
        anchors: list[dict[str, Any]],
        repo_by_id: dict[str, dict[str, Any]],
        *,
        snapshot_names: bool = False,
    ) -> list[dict[str, Any]]:
        """对锚点涉及的仓库各实时解析一次（批内去重、受熔断与预算约束），返回逐行结果。"""
        targets = [
            target_for(repo_id, repo["url"], repo["secret_id"])
            for repo_id, repo in repo_by_id.items()
            if any(anchor.get("repoId") == repo_id for anchor in anchors)
        ]
        outcomes = await self._outbound.resolve_batch(
            tenant_id, project_id, targets, budget_s=remote.BATCH_BUDGET_S
        )
        return _anchor_rows(anchors, outcomes, repo_by_id, snapshot_names=snapshot_names)

    async def _confirm_commits_on_remote(
        self,
        tenant_id: str,
        project_id: str,
        repo_by_id: dict[str, dict[str, Any]],
        checks: list[tuple[dict[str, Any], str]],
    ) -> None:
        """对 ``[(行, 要确认的 sha)]`` 整批并发确认远端还有这个提交：锚点保存与锁定共用同一套（WHTEST-1068 / 1081）——
        一个 ``BATCH_BUDGET_S`` 截止时间，超时整单 503 ``remote_busy``；取不到 / 远端拒绝这次 want（``remote_client_error``）→
        行内 ``remote_commit_missing``、``ok=False``、``sha=None``（整单码由调用方决定）；其它远端失败整单 502 / 503。
        确认成功的行**不动**——探测路径的行 ``sha`` 是实时顶端（「已前移」靠它显示），落库要用确认过的 sha 由保存路径自己写。
        不校验「这个提交在不在该分支上」。"""
        if not checks:
            return

        async def confirm(row: dict[str, Any], sha: str) -> tuple[dict[str, Any], str, RangeOutcome]:
            repo = repo_by_id[row["repoId"]]
            return (
                row,
                sha,
                await self._outbound.fetch_commits(
                    tenant_id,
                    project_id,
                    target_for(repo["id"], repo["url"], repo["secret_id"]),
                    want=sha,
                    depth=1,
                ),
            )

        try:
            settled = await asyncio.wait_for(
                asyncio.gather(*(confirm(row, sha) for row, sha in checks)), timeout=remote.BATCH_BUDGET_S
            )
        except TimeoutError:
            raise _fail("remote_busy", http_status=503) from None
        for row, sha, result in settled:
            code = str((result.error or {}).get("code") or "")
            commits = result.changes.commits if result.changes is not None else ()
            if result.ok and any(commit.sha == sha for commit in commits):
                continue
            if result.ok or code == "remote_client_error":
                row.update(sha=None, ok=False, error=inline_error("remote_commit_missing"))
            else:
                raise _outcome_failure(result.error or {})

    async def _prepare_anchors(
        self, tenant_id: str, project_id: str, inputs: list[dict[str, Any]], repo_by_id: dict[str, dict[str, Any]]
    ) -> str:
        """新建 / 编辑锚点：仓库必须属于本项目（404，且零出站）→ 引用名 400 → 同仓库只出现一次 400
        → 实时解析，任一解析不了整单不落库（400 + ``data.unresolved``）→ 带 ``sha`` 的锚点整批一个预算确认远端有它
        （没有同样 400 + ``data.unresolved``，一行不写）。返回可直接落库的 ``anchors_json``。"""
        for item in inputs:
            if item["repoId"] not in repo_by_id:
                raise _fail("repo_not_found", data={"field": "anchors"}, http_status=404)
        refs = [_ref_input(item["ref"]) for item in inputs]
        if len({item["repoId"] for item in inputs}) != len(inputs):
            raise _invalid(_F_ANCHORS)
        rows = await self._resolve_anchors(
            tenant_id,
            project_id,
            [{**item, "ref": ref} for item, ref in zip(inputs, refs, strict=True)],
            repo_by_id,
        )
        unresolved = [row for row in rows if not row["ok"]]
        if unresolved:
            raise _fail("version_anchors_unresolved", data={"unresolved": unresolved})
        # 带 ``carry`` 的行（编辑沿用库里那条锚点的提交）不出站：行上的 sha 用沿用的值而不是引用顶端。
        # 其余带显式 sha 的锚点整批确认远端有它（:meth:`_confirm_commits_on_remote`，WHTEST-1068 / 1081：一个总预算，
        # 并发不逐行串行）——取到了落库的就是这个提交（ref 仍是解析出的完整引用名）；取不到的行由上面的 unresolved 汇总。
        for item, row in zip(inputs, rows, strict=True):
            if item.get("sha") and item.get("carry"):
                row["sha"] = item["sha"]
        checks = [
            (row, item["sha"])
            for item, row in zip(inputs, rows, strict=True)
            if item.get("sha") and not item.get("carry")
        ]
        await self._confirm_commits_on_remote(tenant_id, project_id, repo_by_id, checks)
        # 确认过的行：落库的 sha 用确认过的那个（取不到的行已被标 ok=False、sha=None，不回写）。
        for item, row in zip(inputs, rows, strict=True):
            if row["ok"] and item.get("sha") and not item.get("carry"):
                row["sha"] = item["sha"]
        missing = [row for row in rows if not row["ok"]]
        if missing:
            raise _fail("version_anchors_unresolved", data={"unresolved": missing})
        return _dump_anchors(
            [
                {
                    "repoId": row["repoId"],
                    "repoName": row["repoName"],
                    "repoUrl": repo_by_id[row["repoId"]]["url"],
                    "ref": row["ref"],
                    "sha": row["sha"],
                }
                for row in rows
            ]
        )

    @staticmethod
    def _carry_stored_anchors(version: dict[str, Any], inputs: list[dict[str, Any]]) -> None:
        """编辑没带 ``sha`` 且引用与库里那条锚点相同的锚点：沿用库里的提交、不取顶端（WHTEST-1065）。

        ``PUT`` 不带 ``sha`` 曾经被解析成「取引用此刻的顶端」——只改备注外的其它锚点、或只是原样带上锚点的客户端，
        每存一次都把没动的锚点悄悄挪到顶端。现在落库的锚点 ``ref`` 与入参的 ``ref`` 按同一套归一比较
        （:func:`_ref_key`，分支短名相等即同引用、标签保留完整名），对上的行注入库里那个 ``sha`` 并标 ``carry``——
        :meth:`_prepare_anchors` 按它沿用提交、跳过出站确认（这个提交落库时确认过远端有它）。``carry`` 是服务端内部标记，
        :func:`_anchors_input` 只构造 ``{repoId, ref, sha?}``，API 调用方造不出来。想重置到引用顶端必须显式带顶端的 ``sha``。
        """
        stored: dict[tuple[str, str], str] = {}
        for anchor in _load_anchors(version["anchors_json"]):
            repo_id = anchor.get("repoId")
            sha = str(anchor.get("sha") or "")
            if repo_id and _SHA_RE.fullmatch(sha):
                stored.setdefault((str(repo_id), _ref_key(anchor.get("ref"))), sha)
        for item in inputs:
            if item.get("sha"):
                continue
            sha = stored.get((item["repoId"], _ref_key(item.get("ref"))))
            if sha is not None:
                item["sha"] = sha
                item["carry"] = True

    async def _advance_versions(
        self,
        tenant_id: str,
        project_id: str,
        versions: list[dict[str, Any]],
        advertisements: dict[str, Advertisement],
    ) -> None:
        """同步成功后把进行中版本里这些仓库的锚点推到引用当前顶端；引用不存在保持原值，
        已锁定及之后的版本不受影响。"""
        for snapshot in versions:
            if snapshot["status"] != "active":
                continue
            anchored = {anchor.get("repoId") for anchor in _load_anchors(snapshot["anchors_json"])}
            hits = [(repo_id, adv) for repo_id, adv in advertisements.items() if repo_id in anchored]
            if hits:
                await self._advance_version(tenant_id, project_id, snapshot, hits)

    async def _advance_version(
        self,
        tenant_id: str,
        project_id: str,
        snapshot: dict[str, Any],
        hits: list[tuple[str, Advertisement]],
    ) -> None:
        """锚点回写的 CAS：撞 rev 就重读重算，至多 ``remote.CAS_RETRIES`` 次；版本已离开进行中或仍冲突则放弃。"""
        current = snapshot
        for _ in range(remote.CAS_RETRIES):
            anchors = _load_anchors(current["anchors_json"])
            moved = False
            for index, anchor in enumerate(anchors):
                for repo_id, advertisement in hits:
                    if anchor.get("repoId") == repo_id:
                        found = advertisement.resolve(str(anchor.get("ref") or ""))
                        if found is not None and found[1] != anchor.get("sha"):
                            anchors[index] = {**anchor, "sha": found[1]}
                            moved = True
            if not moved:
                return
            updated = await self._io(
                self._store.update_version,
                tenant_id,
                project_id,
                current["id"],
                current["rev"],
                "active",
                {"anchors_json": _dump_anchors(anchors), "updated_at": self._stamp()},
            )
            if updated is not None:
                return
            current = await self._io(self._store.get_version, tenant_id, project_id, current["id"])
            if current is None or current["status"] != "active":
                return

    async def _transition(
        self,
        tenant_id: str,
        project_id: str,
        version: dict[str, Any],
        changes: dict[str, Any],
    ) -> dict[str, Any]:
        """版本的状态迁移 / 编辑：带 ``status`` 与 ``rev`` 条件（CAS），0 行即重读这一行按真实原因报（``_cas_failure``）。"""
        updated = await self._io(
            self._store.update_version,
            tenant_id,
            project_id,
            version["id"],
            version["rev"],
            version["status"],
            changes,
        )
        if updated is None:
            raise await self._cas_failure(tenant_id, project_id, version)
        return updated

    async def _cas_failure(
        self, tenant_id: str, project_id: str, version: dict[str, Any]
    ) -> ServiceError:
        """条件写入 0 行的原因：重读这一行，每个码只用自己的静态文案。

        版本已不在 → 404 ``version_not_found``；状态已不是写入条件里的那个（出网解析期间被锁定 / 发布 / 归档…）→ 409 ``version_state_conflict``；
        仍是那个状态只是 ``rev`` 变了（被别人改了内容）→ 409 ``version_stale``。修前按「客户端带没带 rev」猜：带 rev 的编辑在解析期间被锁定
        也报 ``version_stale``，不带的报 ``version_state_conflict`` 却复用 version_stale 的文案（WHTEST-568）。

        重读不依赖互斥区：编辑经 ``_commit`` 落库，它的重读发生在互斥区内；迁移（锁定 / 解锁 / 发布 / 归档）与同步回写不进互斥区，重读就在区外。
        分类只取决于重读到的那一行此刻的状态——条件写入在存储层是原子的、重读是一次的单行读，不论并发的谁先落库，读到的都是某一时刻的真实状态，
        三个结论在那一刻都成立；互斥区从来不排除同步回写，把迁移也圈进去换不来更准的分类。迁移路径上的 ``version_stale``（如从进行中归档时
        撞上并发的编辑 / 同步前移）由前端换成确认框自己的说法：确认框里没有「保存」，不说「载入最新内容后再保存」。
        """
        current = await self._io(self._store.get_version, tenant_id, project_id, version["id"])
        if current is None:
            return _fail("version_not_found", http_status=404)
        if current["status"] != version["status"]:
            return _fail("version_state_conflict", http_status=409)
        return _fail("version_stale", http_status=409)

    async def _anchor_hooks(self, tenant_id: str, project_id: str) -> dict[tuple[str, str], dict[str, Any]]:
        """版本 Webhook 的按锚点索引（``(version_id, repo_id) → 行``）：组装版本 item 的 ``hookEnabled`` /
        ``hookUrl`` 用；每张表一条查询。"""
        return {
            (row["version_id"], row["repo_id"]): row
            for row in await self._io(self._store.list_hooks, tenant_id, project_id)
        }

    async def _version_with_repos(self, tenant_id: str, project_id: str, version: dict[str, Any]) -> dict[str, Any]:
        repo_by_id = {repo["id"]: repo for repo in await self._io(self._store.list_repos, tenant_id, project_id)}
        return self._version_item(version, repo_by_id, await self._anchor_hooks(tenant_id, project_id))

    def _version_item(
        self,
        row: dict[str, Any],
        repo_by_id: dict[str, dict[str, Any]],
        hook_by_anchor: dict[tuple[str, str], dict[str, Any]] | None,
    ) -> dict[str, Any]:
        """版本的 wire item；锚点见 :func:`_anchor_items`。"""
        return {
            "id": row["id"],
            "name": row["name"],
            "note": row["note"],
            "status": row["status"],
            "anchors": _anchor_items(row, repo_by_id, hook_by_anchor),
            # 修订号：编辑保存时原样带回（PUT 的 rev），服务端据此拒绝覆盖别人刚保存的内容
            "rev": row["rev"],
            "createdBy": row["created_by"],
            "createdByName": row["created_by_name"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "lockedAt": row["locked_at"],
            "lockedByName": row["locked_by_name"],
            "releasedAt": row["released_at"],
            "archivedAt": row["archived_at"],
        }

    @_guarded
    @_settled
    async def list_versions(self, tenant_id: str, project_id: str) -> list[dict[str, Any]]:
        """全部状态的版本（含归档），最新在前；由前端过滤切换器。"""
        index = await self._index(tenant_id, project_id, secrets=False, hooks=True)
        return [self._version_item(version, index.repo_by_id, index.hook_by_anchor) for version in index.ordered_versions]

    @_guarded
    @_settled
    async def create_version(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        body: Any,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            body = _object(body)
            name = _text(body.get("name"), _F_NAME, required=True)
            note = _text(body.get("note", ""), _F_NOTE)
            inputs = _anchors_input(body.get("anchors", []))
            index = await self._index(tenant_id, project_id, secrets=False)
            self._lifecycle.check(pending)  # 读表期间项目被删：报项目，不让锚点仓库 404 抢在前面
            if len(index.versions) >= MAX_VERSIONS:
                raise _fail("version_limit_reached")
            for item in inputs:  # 先于引用名校验：仓库不存在或不属本项目 → 404，且零出站
                if item["repoId"] not in index.repo_by_id:
                    raise _fail("repo_not_found", data={"field": "anchors"}, http_status=404)
            if any(version["name"].lower() == name.lower() for version in index.versions):
                raise _fail("version_name_conflict", http_status=409)
            anchors_json = await self._prepare_anchors(tenant_id, project_id, inputs, index.repo_by_id)
            stamp = self._stamp()
            values = {
                "id": f"ver-{uuid4().hex}",
                "tenant_id": tenant_id,
                "project_id": project_id,
                "name": name,
                "note": note,
                "anchors_json": anchors_json,
                "created_by": actor[0],
                "created_by_name": actor[1],
                "created_at": stamp,
                "updated_at": stamp,
            }
            live: dict[str, dict[str, Any]] = {}

            async def land() -> dict[str, Any]:
                # 落库前在互斥区内复核：解析锚点期间仓库可能已被解除关联（404）或改了地址（409），一行不写
                live["repos"] = await self._anchors_linked(tenant_id, project_id, inputs, _resolved_on(inputs, index))
                return await self._io(self._store.insert_version, values)

            row = await self._commit(
                pending, recheck, land, limit=("versions", MAX_VERSIONS, "version_limit_reached")
            )
            # 新建那一刻不可能已有 Webhook（enable 的入口判不到不存在的版本）
            return self._version_item(row, live["repos"], {})
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def update_version(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        version_id: str,
        body: Any,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        """PUT 只对进行中版本开放（部分合并）；只有请求体带 ``anchors`` 才实时解析，只改名 / 改备注不出网。

        带锚点的 PUT 里没带 ``sha`` 且引用与库里相同的锚点沿用库里的提交（``_carry_stored_anchors``，WHTEST-1065）——
        不再被解析成「取引用此刻的顶端」，要重置到顶端必须显式带顶端的 ``sha``；带 ``sha`` 的确认整批一个
        ``BATCH_BUDGET_S`` 预算，超时整单 503（WHTEST-1068）。

        与新建走同一道互斥区（``_commit``）：写库前复查项目、带 ``anchors`` 时复核每个仓库仍在（否则 404）且地址没变
        （否则 409 ``repo_address_changed``）——解析锚点期间仓库被解除关联或改了地址，都不会留下错的锚点。
        带 ``anchors`` 时被移出锚点的仓库在这个版本上的 Webhook 与版本更新同一次落库删掉
        （``store.update_version_prune_hooks``；CAS 失败一行钩子都不删）。

        请求体带 ``rev``（客户端打开编辑时的修订号）时：与库里当前的不一致 → 409 ``version_stale``，在解析锚点之前判定（零出站）、一行不写；
        一致才往下走，落库仍以这个 ``rev`` 为条件——解析期间版本被锁定 / 发布 / 归档或被别人改了内容，条件写入撞上后按真实原因报
        （``_transition``）。
        """
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            return await self._edit_version(tenant_id, project_id, actor, version_id, body, pending, recheck)
        finally:
            self._lifecycle.end(pending)

    async def _edit_version(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        version_id: str,
        body: Any,
        pending: _Pending,
        recheck: Recheck | None,
    ) -> dict[str, Any]:
        """编辑版本的正文（在途登记由 :meth:`update_version` 负责）。"""
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        body = _object(body)  # 判定顺序：子资源 404 → 400 校验
        name = _text(body["name"], _F_NAME, required=True) if "name" in body else version["name"]
        note = _text(body["note"], _F_NOTE) if "note" in body else version["note"]
        inputs = _anchors_input(body["anchors"]) if "anchors" in body else None
        expected_rev = _rev_input(body["rev"]) if "rev" in body else None
        index = await self._index(tenant_id, project_id, secrets=False, hooks=True)
        if inputs is not None and any(item["repoId"] not in index.repo_by_id for item in inputs):
            raise _fail("repo_not_found", data={"field": "anchors"}, http_status=404)
        if version["status"] != "active":
            raise _fail("version_state_conflict", http_status=409)
        # 打开编辑之后被别人改过（改名、改备注、同步前移锚点、解锁回来…）：不替后保存的一方覆盖先保存的，让客户端载入最新内容再决定。
        if expected_rev is not None and expected_rev != version["rev"]:
            raise _fail("version_stale", http_status=409)
        if name.lower() != version["name"].lower() and any(
            other["name"].lower() == name.lower() for other in index.versions if other["id"] != version["id"]
        ):
            raise _fail("version_name_conflict", http_status=409)
        changes: dict[str, Any] = {"name": name, "note": note, "updated_at": self._stamp()}
        if inputs is not None:
            # 没带 sha 且引用与库里相同的锚点沿用库里的提交（WHTEST-1065）：先于 _prepare_anchors 注入 carry，
            # 全程不出站——判定顺序不变（子资源 404 → rev / 状态冲突 → 400 校验 → 出站）。
            self._carry_stored_anchors(version, inputs)
            changes["anchors_json"] = await self._prepare_anchors(
                tenant_id, project_id, inputs, index.repo_by_id
            )
        live: dict[str, dict[str, Any]] = {}

        async def land() -> dict[str, Any]:
            if inputs is None:
                return await self._transition(tenant_id, project_id, version, changes)
            # 解析锚点期间仓库可能已被解除关联（404）或改了地址（409）：互斥区内复核，一行不写
            live["repos"] = await self._anchors_linked(
                tenant_id, project_id, inputs, _resolved_on(inputs, index)
            )
            # 被移出锚点的仓库在这个版本上的 Webhook 与版本更新同一次落库删掉（``update_version_prune_hooks``）：
            # 否则旧地址 / 旧令牌在加回锚点后复活，详情里又没有关掉它的入口（WHTEST-1085）。
            updated = await self._io(
                self._store.update_version_prune_hooks,
                tenant_id,
                project_id,
                version["id"],
                version["rev"],
                version["status"],
                changes,
                [item["repoId"] for item in inputs],
            )
            if updated is None:
                raise await self._cas_failure(tenant_id, project_id, version)
            return updated

        updated = await self._commit(pending, recheck, land)
        return self._version_item(updated, live.get("repos", index.repo_by_id), index.hook_by_anchor)

    @_guarded
    @_settled
    async def version_anchors(self, tenant_id: str, project_id: str, version_id: str) -> list[dict[str, Any]]:
        """出网读：锚点实时解析（不落库）。前端据此显示一致 / 已前移 / 提交已不在远端（WHTEST-1081）/ 引用已不存在 / 仓库已解除关联。

        库里存了 sha 的锚点还要确认它仍在远端（顶端恰好等于库存 sha 的行不用再取——通告已经证明它在），与锁定共用同一套确认
        （:meth:`_confirm_commits_on_remote`，整批一个预算）：锁定核对弹窗在看的时候就能显示「提交已不在远端」并禁用确认。"""
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        repo_by_id = {
            repo["id"]: repo for repo in await self._io(self._store.list_repos, tenant_id, project_id)
        }
        loaded = _load_anchors(version["anchors_json"])
        rows = await self._resolve_anchors(
            tenant_id,
            project_id,
            loaded,
            repo_by_id,
            snapshot_names=version["status"] != "active",
        )
        checks = [
            (row, str(anchor.get("sha") or ""))
            for anchor, row in zip(loaded, rows, strict=True)
            if anchor.get("sha") and row["ok"] and row["sha"] != anchor.get("sha")
        ]
        await self._confirm_commits_on_remote(tenant_id, project_id, repo_by_id, checks)
        return rows

    @_guarded
    @_settled
    async def lock_version(
        self, tenant_id: str, project_id: str, actor: Actor, version_id: str
    ) -> dict[str, Any]:
        """锁定：至少一个锚点；每个锚点的 ``ref`` 实时解析，任一解析不了整体失败并列出原因（全有或全无）。
        解析前记下 ``rev``，提交条件 ``status = 'active' AND rev = ?``。

        固化的是**版本当前的锚点**（2026-12-07 起）：引用名用解析出的完整名，``sha`` 用库里存的那个提交，
        不再跳到引用此刻的顶端——刚选好的早期提交不会一锁就没；快照里的 ``repoName`` / ``repoUrl`` 照旧取仓库当前的值。
        要把锚点推进到最新提交先同步（或编辑时显式选「分支最新提交」）。库里存的提交还要确认仍在远端（WHTEST-1081）：
        force push 抹掉锚点提交后不许锁定出悬空锚点（顶端恰好等于库存 sha 的行不用再取——通告已经证明它在）。"""
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        if version["status"] != "active":
            raise _fail("version_state_conflict", http_status=409)
        anchors = _load_anchors(version["anchors_json"])
        if not anchors:
            raise _fail("version_anchors_empty")
        repo_by_id = {
            repo["id"]: repo for repo in await self._io(self._store.list_repos, tenant_id, project_id)
        }
        rows = await self._resolve_anchors(tenant_id, project_id, anchors, repo_by_id)
        unresolved = [row for row in rows if not row["ok"]]
        if unresolved:
            raise _fail("version_lock_unresolved", data={"unresolved": unresolved})
        # 库存提交仍在远端的确认（WHTEST-1081，:meth:`_confirm_commits_on_remote` 整批一个预算）：取不到的行行内
        # ``remote_commit_missing``，与解析不了的行一起 ``version_lock_unresolved``、一行不写。
        checks = [
            (row, str(anchor.get("sha") or ""))
            for anchor, row in zip(anchors, rows, strict=True)
            if anchor.get("sha") and row["sha"] != anchor.get("sha")
        ]
        await self._confirm_commits_on_remote(tenant_id, project_id, repo_by_id, checks)
        unresolved = [row for row in rows if not row["ok"]]
        if unresolved:
            raise _fail("version_lock_unresolved", data={"unresolved": unresolved})
        stamp = self._stamp()
        # 与 anchors 一一对应（_anchor_rows 保序）：引用名取解析出的完整名，提交固定为库里存的那个。
        frozen = [
            {
                "repoId": row["repoId"],
                "repoName": repo_by_id[row["repoId"]]["name"],
                "repoUrl": repo_by_id[row["repoId"]]["url"],
                "ref": row["ref"],
                "sha": str(anchor.get("sha") or ""),
            }
            for anchor, row in zip(anchors, rows, strict=True)
        ]
        updated = await self._transition(
            tenant_id,
            project_id,
            version,
            {
                "status": "locked",
                "anchors_json": _dump_anchors(frozen),
                "locked_at": stamp,
                "locked_by_name": actor[1],
                "updated_at": stamp,
            },
        )
        return self._version_item(updated, repo_by_id, await self._anchor_hooks(tenant_id, project_id))

    @_guarded
    @_settled
    async def unlock_version(self, tenant_id: str, project_id: str, version_id: str) -> dict[str, Any]:
        """仅已锁定 → 进行中：清空锁定时间与锁定人，移除 ``repoId`` 为 null 的锚点。"""
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        if version["status"] != "locked":
            raise _fail("version_state_conflict", http_status=409)
        kept = [anchor for anchor in _load_anchors(version["anchors_json"]) if anchor.get("repoId")]
        updated = await self._transition(
            tenant_id,
            project_id,
            version,
            {
                "status": "active",
                "anchors_json": _dump_anchors(kept),
                "locked_at": None,
                "locked_by_name": "",
                "updated_at": self._stamp(),
            },
        )
        return await self._version_with_repos(tenant_id, project_id, updated)

    @_guarded
    @_settled
    async def release_version(self, tenant_id: str, project_id: str, version_id: str) -> dict[str, Any]:
        """仅已锁定 → 已发布。已发布的基线不可变。"""
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        if version["status"] != "locked":
            raise _fail("version_state_conflict", http_status=409)
        stamp = self._stamp()
        updated = await self._transition(
            tenant_id, project_id, version, {"status": "released", "released_at": stamp, "updated_at": stamp}
        )
        return await self._version_with_repos(tenant_id, project_id, updated)

    @_guarded
    @_settled
    async def archive_version(self, tenant_id: str, project_id: str, version_id: str) -> dict[str, Any]:
        """进行中 / 已锁定 / 已发布 → 已归档；从进行中直接归档时先写入锚点快照再冻结。"""
        version = await self._io(
            self._store.get_version, tenant_id, project_id, _row_id(version_id, "version_not_found")
        )
        if version is None:
            raise _fail("version_not_found", http_status=404)
        if version["status"] == "archived":
            raise _fail("version_state_conflict", http_status=409)
        stamp = self._stamp()
        changes: dict[str, Any] = {"status": "archived", "archived_at": stamp, "updated_at": stamp}
        if version["status"] == "active":
            repo_by_id = {
                repo["id"]: repo for repo in await self._io(self._store.list_repos, tenant_id, project_id)
            }
            changes["anchors_json"] = _dump_anchors(_snapshot(_load_anchors(version["anchors_json"]), repo_by_id))
        updated = await self._transition(tenant_id, project_id, version, changes)
        return await self._version_with_repos(tenant_id, project_id, updated)

    @_guarded
    @_settled
    async def delete_version(self, tenant_id: str, project_id: str, version_id: str) -> dict[str, Any]:
        """任意状态均可删除；它的 Webhook 随存储层的级联一起删掉（``delete_version`` 同一次 execute）。

        整段在互斥区内：变更集落库前在同一把锁里复核版本仍在（门面上的 ``_require_versions``，WHTEST-711；差异说明的文档
        落库前同样过这一道，WHTEST-712）。删除先于那次落库 → 复核到版本已不在、一行不写；落库先于删除 → 级联清理看得到
        刚写的那一行。删除不进这段互斥时，它能插进「复核之后、写入之前」，留下一行指向已删版本的变更集。
        """
        _row_id(version_id, "version_not_found")  # 形态不合法的 id 不进存储，也不占互斥区
        async with self._lifecycle.exclusive():
            version = await self._io(self._store.get_version, tenant_id, project_id, version_id)
            if version is None:
                raise _fail("version_not_found", http_status=404)
            if not await self._io(self._store.delete_version, tenant_id, project_id, version["id"]):
                raise _fail("version_not_found", http_status=404)
            return {"deleted": version["id"], "name": version["name"]}
