"""版本级同步（``POST /versions/{id}/sync``）的服务规则：对版本锚点涉及的仓库各解析一次，把这个版本里
这些锚点的 ``sha`` 推到引用当前顶端（design-v2 §4.2）。

本模块是 :class:`CoreProjectConfigService` 的版本同步这一面（mixin）：公开方法与签名以门面为准，共享的内部方法
（``_io`` / ``_stamp`` / ``_emit_event``）、仓库行的同步回写（``_write_sync``：CAS 回写、仓库被并发改了地址 /
凭据就丢弃）与锚点推进的 CAS（``_advance_version``）分别在 ``service`` / ``service_repos`` /
``service_versions``。

- 同步只推进**这一个版本**的锚点：别的进行中版本不受影响。手动入口是版本路由上的 ``POST /versions/{id}/sync``；
  Webhook 触发的后台同步也走它（``service_hooks``，``source="webhook"``、``only_repo=仓库 id``——仓库级的
  ``sync_repo`` 已随仓库 Webhook 一起删除）。
- 出站经 ``Outbound.resolve_batch``（批内去重，总预算 ``remote.SYNC_ALL_BUDGET_S``）：手动同步以 ``explicit``
  穿透一次组合冷却，webhook 身份不穿透——与原手动同步同口径。
- 解析失败不算请求失败：逐行给 ``error``，请求 200；解析排队超时（预算用尽 / 名额排队）同样是行内 ``remote_busy``。
- 在途登记 ``_syncing`` 的键是 ``(tenant, project, version:<id>, 仓库 id)``：仓库 id 为空 = 整个版本（手动同步，
  全部仓库一起），非空 = 只同步这一个仓库（Webhook 的后台任务）。检查与占位之间没有 ``await``；范围重叠才算撞车
  （:func:`_overlaps`）：手动同步与同版本任何在途登记撞车，Webhook 只与版本键或同一个仓库键撞车——同版本里
  不同仓库的 Webhook 各推进各自的锚点、互不影响。``finally`` 里注销。
"""

from __future__ import annotations

from typing import Any, Literal

from .. import git_refs
from . import remote
from .remote import inline_error, target_for
from .service_base import _fail, _guarded, _Lifecycle, _load_anchors, _row_id, _settled
from .store import ConfigStore

SyncSource = Literal["manual", "webhook"]
"""同步的触发来源：``manual`` 是显式同步（版本列表的「同步」按钮，可穿透一次组合冷却）；
``webhook`` 是 Webhook 排队的后台同步（同一条 ``sync_version``，但不穿透——手动同步才是「用户想立刻验证」的动作）。"""

SyncKey = tuple[str, str, str, str]
"""同步在途登记的键：``(tenant_id, project_id, "version:<id>", 仓库 id)``。仓库 id 为空 = 整个版本（手动同步，
全部仓库一起）；非空 = 只同步这一个仓库（Webhook 的后台任务）。"""


def _sync_key(tenant_id: str, project_id: str, version_id: str, repo_id: str = "") -> SyncKey:
    """在途登记的键（``service_hooks`` 的排队前占位与本模块共用）。"""
    return (tenant_id, project_id, f"version:{version_id}", repo_id)


def _overlaps(keys: set[SyncKey], key: SyncKey) -> bool:
    """``keys`` 里有没有与 ``key`` 范围重叠的登记：版本键（末位为空）覆盖整个版本，仓库键只覆盖它自己。

    两个方向都判：查的是版本键时要看得见同版本任一仓库键（手动同步同步全部仓库），查的是仓库键时要看得见版本键
    （手动同步在途时 Webhook 不排队）；同版本里不同仓库的键互不影响——每个 Webhook 只推进自己仓库的锚点。"""
    return any(
        other[:3] == key[:3] and (other[3] == "" or key[3] == "" or other[3] == key[3])
        for other in keys
    )


def _short_ref(ref: str) -> str:
    """``repo_sync`` 事件里的 ``branch``：引用短名（``refs/heads/<x>`` / ``refs/tags/<y>`` 去前缀，其余原样）。"""
    for prefix in (git_refs.HEADS, git_refs.TAGS):
        if ref.startswith(prefix):
            return ref[len(prefix) :]
    return ref


class _SyncMixin:
    """版本级同步的公开方法。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；
    下面几行只是注解，不起赋值作用。"""

    _store: ConfigStore
    _outbound: remote.Outbound
    _lifecycle: _Lifecycle
    _syncing: set[SyncKey]
    _hook_syncing: set[SyncKey]

    @_guarded
    @_settled
    async def sync_version(
        self,
        tenant_id: str,
        project_id: str,
        version_id: str,
        *,
        source: SyncSource = "manual",
        only_repo: str | None = None,
    ) -> dict[str, Any]:
        """同步一个版本：对它锚点涉及的仓库各解析一次，把**这个版本**里这些锚点的 ``sha`` 推到引用当前顶端。

        - 版本不存在 → 404 ``version_not_found``；不在进行中 → 409 ``version_state_conflict``；在途登记范围重叠 →
          409 ``sync_in_progress``（占位先于任何 ``await``，``finally`` 注销）：手动同步与同版本任何在途登记撞车，
          Webhook 的后台任务（``only_repo``）只与版本键或同一个仓库键撞车——同版本里别的仓库在途不影响它。
        - 锚点 ``repoId`` 为空或仓库已不在 → 该行 ``repo_unlinked``；解析排队超时 → 行内 ``remote_busy``；
          引用不存在 → 行内 ``remote_ref_missing``（锚点不动）；其余解析失败照抄出站错误。全部 200。
        - 解析成功的仓库照旧回写仓库行的同步字段（``_write_sync``，CAS）：结果被并发改写丢弃 → 该行行内
          ``sync_result_discarded``；同步中仓库被解除关联 → ``repo_unlinked``。两种都计入 ``failed``、锚点不动
          （不冒充「已是最新」），回写成功才并发 ``repo_sync`` 事件（``branch`` 是这个版本里该仓库锚点引用的短名，
          另带 ``versionId`` / ``versionName``）。
        - 推进只动这一个版本（``_advance_version`` 的 CAS）：版本在同步期间离开进行中 → 409
          ``version_state_conflict``；CAS 撞满锚点仍没到顶端 → 409 ``version_stale``。
        """
        version_id = _row_id(version_id, "version_not_found")
        key = _sync_key(tenant_id, project_id, version_id, only_repo or "")
        if only_repo is None:
            # 手动同步同步整个版本：版本键或该版本任一仓库键（Webhook 已排队 / 在跑）在途都算撞车
            busy = _overlaps(self._syncing, key) or _overlaps(self._hook_syncing, key)
        else:
            # Webhook 的后台任务：它自己的排队键就在 ``_hook_syncing`` 里（不能把自己当撞车），只查正在跑的那张表
            busy = _overlaps(self._syncing, key)
        if busy:  # 占位先于任何 await：检查与占位之间不让出事件循环
            raise _fail("sync_in_progress", http_status=409)
        self._syncing.add(key)
        try:
            before = await self._io(self._store.get_version, tenant_id, project_id, version_id)
            if before is None:
                raise _fail("version_not_found", http_status=404)
            if before["status"] != "active":
                raise _fail("version_state_conflict", http_status=409)
            anchors = _load_anchors(before["anchors_json"])
            repo_by_id = {
                repo["id"]: repo for repo in await self._io(self._store.list_repos, tenant_id, project_id)
            }
            wanted: list[str] = []
            for anchor in anchors:  # 锚点里 repoId 非空且仍在项目里的仓库（去重）
                repo_id = str(anchor.get("repoId") or "")
                if repo_id in repo_by_id and repo_id not in wanted:
                    wanted.append(repo_id)
            if only_repo is not None:  # 给 Webhook 用：只处理这一个仓库
                wanted = [repo_id for repo_id in wanted if repo_id == only_repo]
            outcomes = await self._outbound.resolve_batch(
                tenant_id,
                project_id,
                (
                    target_for(repo_id, repo_by_id[repo_id]["url"], repo_by_id[repo_id]["secret_id"])
                    for repo_id in wanted
                ),
                budget_s=remote.SYNC_ALL_BUDGET_S,
                explicit=list(wanted) if source == "manual" else [],  # 手动同步可穿透一次组合冷却
            )
            repo_errors: dict[str, dict[str, Any]] = {}
            hits: list[tuple[str, Any]] = []
            events: list[dict[str, Any]] = []
            for repo_id in wanted:
                outcome = outcomes[repo_id]
                if not outcome.ok:
                    repo_errors[repo_id] = outcome.error or inline_error("remote_busy")
                    if outcome.unstarted:  # 排队超时 / 预算用尽：没出过站，也不回写仓库行
                        continue
                latest, written = await self._write_sync(tenant_id, project_id, repo_by_id[repo_id], outcome)
                if latest is None:
                    # 同步期间仓库被解除关联（仓库行已不在）：锚点不动，这一行给 repo_unlinked、计入 failed。
                    written = False
                    repo_errors[repo_id] = inline_error("repo_unlinked")
                elif not written and outcome.ok:
                    # 仓库行被并发改了地址 / 凭据 / 默认分支（或回写 CAS 重试用尽）：本次结果整体丢弃——
                    # 仓库行的同步字段没写、锚点也不动。给行内错误计入 failed，界面按「有失败」提示重试，
                    # 不冒充「已是最新」（解析本身失败的行已在上面带上出站错误，不覆盖）。
                    repo_errors[repo_id] = inline_error("sync_result_discarded")
                if written and outcome.advertisement is not None:
                    hits.append((repo_id, outcome.advertisement))
                    ref = next((str(a.get("ref") or "") for a in anchors if a.get("repoId") == repo_id), "")
                    # headSha 是这个版本里该仓库锚点同步后的新提交（引用顶端，与随后写进锚点的 sha 同源；
                    # 同一仓库取第一个锚点），引用解析不了给空串。仓库行的 head_sha 已不再有含义。
                    found = outcome.advertisement.resolve(ref)
                    events.append(
                        {
                            "tenantId": tenant_id,
                            "projectId": project_id,
                            "repoId": repo_id,
                            "repoName": str(latest.get("name") or ""),
                            "branch": _short_ref(ref),
                            "headSha": found[1] if found is not None else "",
                            "source": source,
                            "versionId": version_id,
                            "versionName": str(before.get("name") or ""),
                        }
                    )
            await self._advance_version(tenant_id, project_id, before, hits)
            for event in events:
                self._emit_event("repo_sync", event)
            after = await self._io(self._store.get_version, tenant_id, project_id, version_id)
            if after is None:
                raise _fail("version_not_found", http_status=404)
            if after["status"] != "active":
                raise _fail("version_state_conflict", http_status=409)
            hit_ads = dict(hits)
            for anchor in _load_anchors(after["anchors_json"]):  # CAS 撞满：锚点还没到顶端 → version_stale
                advertisement = hit_ads.get(anchor.get("repoId") or "")
                if advertisement is not None:
                    found = advertisement.resolve(str(anchor.get("ref") or ""))
                    if found is not None and found[1] != str(anchor.get("sha") or ""):
                        raise _fail("version_stale", http_status=409)
            before_shas = [
                str(anchor.get("sha") or "") for anchor in _load_anchors(before["anchors_json"])
            ]
            before_rows = {
                str(anchor.get("repoId") or ""): anchor for anchor in _load_anchors(before["anchors_json"])
            }
            rows: list[dict[str, Any]] = []
            for index, anchor in enumerate(_load_anchors(after["anchors_json"])):
                repo_id = str(anchor.get("repoId") or "")
                if only_repo is not None and repo_id != only_repo:  # 只处理这一个仓库：结果行同样只列它
                    continue
                repo = repo_by_id.get(repo_id)
                ref = str(anchor.get("ref") or "")
                sha = str(anchor.get("sha") or "")
                row: dict[str, Any] = {
                    "repoId": repo["id"] if repo is not None else None,
                    "repoName": repo["name"] if repo is not None else str(anchor.get("repoName") or ""),
                    "ref": ref,
                    "previousSha": before_shas[index] if index < len(before_shas) else sha,
                    "sha": sha,
                    "moved": False,
                    "error": None,
                }
                if repo is None:
                    row["error"] = inline_error("repo_unlinked")
                elif (error := repo_errors.get(repo_id)) is not None:
                    row["error"] = error
                elif repo_id in hit_ads and hit_ads[repo_id].resolve(ref) is None:
                    row["error"] = inline_error("remote_ref_missing")
                row["moved"] = row["error"] is None and sha != row["previousSha"]
                rows.append(row)
            after_ids = {str(anchor.get("repoId") or "") for anchor in _load_anchors(after["anchors_json"])}
            for repo_id, error in repo_errors.items():
                # 同步开始时还在锚点里、结束前整个锚点被摘掉的仓库（同步中被解除关联）：结果行按开始时的锚点补出，
                # 不让这次失败在响应里消失。仍在 after 锚点里的仓库已在上面的主循环里有一行，不重复。
                if repo_id in after_ids or (anchor := before_rows.get(repo_id)) is None:
                    continue
                sha = str(anchor.get("sha") or "")
                rows.append(
                    {
                        "repoId": None,  # 仓库行已不在：与锚点输出的悬空口径一致
                        "repoName": str(anchor.get("repoName") or ""),
                        "ref": str(anchor.get("ref") or ""),
                        "previousSha": sha,
                        "sha": sha,
                        "moved": False,
                        "error": error,
                    }
                )
            return {
                "item": self._version_item(after, repo_by_id, await self._anchor_hooks(tenant_id, project_id)),
                "results": rows,
                "failed": sum(1 for row in rows if row["error"] is not None),
            }
        finally:
            self._syncing.discard(key)
