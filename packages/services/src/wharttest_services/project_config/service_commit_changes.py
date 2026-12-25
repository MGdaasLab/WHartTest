"""按单条提交取文件改动（``GET /repos/{id}/commits/{sha}/changes``）的服务规则：取数、分页与进程内缓存。

本模块是 :class:`CoreProjectConfigService` 的「单提交改动」这一面（mixin）：共享的内部方法（``_io`` 等）与入口
装饰器在 ``service`` / ``service_base``；出站走 ``Outbound.fetch_commit_changes``（与 ``fetch_changes`` /
``fetch_commits`` 同一条取数车道：同一个名额、专用执行器与取数熔断表）。

- **口径（2026-12-10 用户裁决）**：提交影响分析把该提交的代码改动**原样**发给模型——文本 diff 完整给出、
  不掩码（提交里是什么就发什么）、不截断（``patchTruncated`` 恒为 ``False``）；二进制文件（含子模块）不给
  正文，只给路径 / 改动类型 / 前后大小。合并提交只与首父比，根提交与空树比。
- **分页只为传输不丢内容**：按文件分页（``offset`` / ``limit``），响应带 ``totals.files`` 与 ``nextOffset``
  （翻到底为 ``null``）。不设产品体积上限，``limit`` 也不设产品级上限——单页唯一的上限依据是传输预算：一页里
  补丁正文累计超过 ``PAGE_PATCH_BUDGET_BYTES``（取 ``git_refs.MAX_RESPONSE_BYTES``，与一次远端响应体的既有
  传输预算同档）就切下一页并在 ``truncationReason = transport_limit`` 里说明；单个文件超预算时独占一页，
  内容照给、靠 ``nextOffset`` 续传，任何文件都不会丢。``DEFAULT_PAGE_LIMIT`` 只是缺省页大小（控制默认响应体），
  调用方可以用更大的 ``limit`` 一次取全。
- **缓存只在进程内**：提交的 diff 是不可变内容，按 ``(租户, 项目, 仓库, sha)`` 至多缓存
  ``MAX_COMMIT_DIFF_CACHE`` 条（LRU，超限丢最旧），翻页与近邻请求不再重复出站；缓存里只存取数结果本身
  （提交元信息 + 文件清单与补丁），不落库、不进 L1 快照、不进操作日志——diff 正文绝不进应用日志与操作日志。
  重启即空，``reset()`` 一并清空。``refresh=True`` 只穿透取数路径的组合冷却（重试），不使本地缓存失效
  （内容不可变，缓存命中不发起出站也就没有冷却可穿透）。
- **失败**：仓库不存在 / 不属于本项目 → 404；``sha`` 不是 40 位小写十六进制 → 400 ``invalid_commit_sha``；
  远端没有这个提交（``remote_client_error``）→ 502 ``remote_commit_missing``；排队 / 预算 503 ``remote_busy``；
  其余远端失败 502。错误码与文案都是静态的，不带远端返回的字节。
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any

from wharttest_contracts import ServiceError

from .. import git_refs
from ..git_refs import CommitDiff, CommitDiffFile
from . import remote
from .remote import target_for
from .service_base import _fail, _guarded, _row_id, _settled

DEFAULT_PAGE_LIMIT = 50  # 缺省页大小：只控制默认响应体，不是上限（调用方可用更大的 limit 一次取全）
MAX_COMMIT_DIFF_CACHE = 32  # 进程内 diff 缓存的条数上限（LRU；提交 diff 不可变，超出丢最旧）
PAGE_PATCH_BUDGET_BYTES = git_refs.MAX_RESPONSE_BYTES  # 单页补丁正文的传输预算（与一次远端响应体同档，非产品上限）
TRANSPORT_LIMIT = "transport_limit"  # truncationReason：这一页因传输预算提前切断，其余文件在 nextOffset 起

_CACHE_KEY = tuple[str, str, str, str]  # (tenant_id, project_id, repo_id, sha)


def _sha_input(value: Any) -> str:
    """路径参数里的 ``sha``：只收 40 位小写十六进制（大写归一成小写），其余 400 ``invalid_commit_sha``，零出站。"""
    text = str(value or "").strip().lower()
    if len(text) != 40 or any(ch not in "0123456789abcdef" for ch in text):
        raise _fail("invalid_commit_sha", data={"field": "sha"})
    return text


def _commit_item(diff: CommitDiff) -> dict[str, Any]:
    commit = diff.commit
    return {
        "sha": commit.sha,
        "shortSha": commit.sha[:8],
        "title": commit.summary,
        "committedAt": commit.committer_time,
        "parents": list(commit.parents),
        "firstParent": diff.parent,
    }


def _file_item(change: CommitDiffFile) -> dict[str, Any]:
    item: dict[str, Any] = {
        "path": change.path,
        "status": change.status,
        "additions": change.additions,
        "deletions": change.deletions,
        "binary": change.binary,
        "patchTruncated": False,  # 产品层不截断补丁；分页只按文件切
    }
    if change.previous_path is not None:
        item["previousPath"] = change.previous_path
    if change.binary:  # 二进制只给路径 / 改动类型 / 前后大小，不给正文
        item["sizeBefore"] = change.size_before
        item["sizeAfter"] = change.size_after
    if change.patch is not None:
        item["patch"] = change.patch
    return item


def _page(files: list[dict[str, Any]], offset: int, limit: int) -> tuple[list[dict[str, Any]], int | None, str | None]:
    """按文件切一页：``(本页文件, nextOffset, truncationReason)``。

    补丁正文累计超过传输预算就提前切断（至少含一个文件；单文件超预算时独占一页照给全文，内容不丢、
    靠 ``nextOffset`` 续传）；按 ``limit`` 自然翻完则 ``nextOffset`` 为 ``None``。"""
    if offset >= len(files) or offset < 0:
        return [], None, None
    window = files[offset : offset + limit]
    used = 0
    taken: list[dict[str, Any]] = []
    for item in window:
        patch = item.get("patch")
        size = len(patch.encode("utf-8", "replace")) if isinstance(patch, str) else 0
        if taken and used + size > PAGE_PATCH_BUDGET_BYTES:
            return taken, offset + len(taken), TRANSPORT_LIMIT
        taken.append(item)
        used += size
    has_more = offset + limit < len(files)
    return taken, (offset + len(taken)) if has_more else None, None


def _commit_failure(error: dict[str, Any]) -> ServiceError:
    """单提交取改动的行内错误 → ``ServiceError``：远端拒绝这次 want（提交不在远端）→ 502 ``remote_commit_missing``
    （与锚点确认同一口径）；排队 / 预算 503；其余远端失败 502。"""
    code = str(error.get("code") or "remote_unreachable")
    message = str(error.get("message") or "")
    data = error.get("data")
    if code == "remote_client_error":
        return _fail("remote_commit_missing", data=data, http_status=502)
    if code == "remote_busy":
        return _fail(code, data=data, http_status=503, message=message)
    if code.startswith("remote_") or code == "secret_undecryptable":
        return _fail(code, data=data, http_status=502, message=message)
    return _fail(code, data=data, message=message)


class _CommitChangesMixin:
    """单提交改动的公开方法。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；下面两行只是注解。"""

    _store: Any
    _outbound: remote.Outbound
    _commit_diff_cache: OrderedDict[_CACHE_KEY, dict[str, Any]]

    def _cache_get(self, key: _CACHE_KEY) -> dict[str, Any] | None:
        cached = self._commit_diff_cache.get(key)
        if cached is not None:
            self._commit_diff_cache.move_to_end(key)
        return cached

    def _cache_put(self, key: _CACHE_KEY, value: dict[str, Any]) -> None:
        self._commit_diff_cache[key] = value
        self._commit_diff_cache.move_to_end(key)
        while len(self._commit_diff_cache) > MAX_COMMIT_DIFF_CACHE:
            self._commit_diff_cache.popitem(last=False)

    @_guarded
    @_settled
    async def repo_commit_changes(
        self,
        tenant_id: str,
        project_id: str,
        repo_id: str,
        sha: str,
        *,
        offset: int = 0,
        limit: int = DEFAULT_PAGE_LIMIT,
        refresh: bool = False,
        on_fetch: Any = None,
    ) -> dict[str, Any]:
        """一条提交相对首父的文件改动（含统一 diff），按文件分页；命中进程内缓存不发起出站。

        ``on_fetch``：真的向 ``Outbound`` 发起取数的那一刻调用一次（在等结果之前），路由据此决定要不要记操作日志
        （口径与版本变更集一致：命中缓存不记）；``refresh=True`` 穿透一次组合冷却，给「重试」用。
        """
        commit_sha = _sha_input(sha)
        repo_id = _row_id(repo_id, "repo_not_found")
        row = await self._io(self._store.get_repo, tenant_id, project_id, repo_id)
        if row is None:
            raise _fail("repo_not_found", http_status=404)
        key: _CACHE_KEY = (tenant_id, project_id, repo_id, commit_sha)
        cached = self._cache_get(key)
        if cached is None:
            if on_fetch is not None:
                # 发起出站之前就交出去：之后的成败都算这次取过数，路由的留痕不依赖结果
                on_fetch()
            outcome = await self._outbound.fetch_commit_changes(
                tenant_id,
                project_id,
                target_for(repo_id, row["url"], row["secret_id"]),
                commit=commit_sha,
                explicit=refresh,
            )
            if not outcome.ok:
                raise _commit_failure(outcome.error or {})
            assert outcome.diff is not None
            cached = {
                "commit": _commit_item(outcome.diff),
                "files": [_file_item(change) for change in outcome.diff.files],
            }
            self._cache_put(key, cached)
        page, next_offset, reason = _page(cached["files"], offset, max(1, int(limit)))
        result: dict[str, Any] = {
            "repo": {"id": row["id"], "name": row["name"]},
            "commit": cached["commit"],
            "files": page,
            "totals": {"files": len(cached["files"])},
            "nextOffset": next_offset,
        }
        if reason is not None:
            result["truncationReason"] = reason
        return result
