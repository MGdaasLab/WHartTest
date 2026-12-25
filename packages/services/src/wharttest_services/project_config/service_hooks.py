"""版本 Webhook 主动同步的服务规则：管理接口（开 / 重新生成 / 关）与公开入口的认证、合并与后台排队。

Webhook 挂在「版本 × 仓库」上：版本里的每个锚点仓库各一条，通知到来只同步这个仓库在这个版本里绑定的引用。
本模块是 :class:`CoreProjectConfigService` 的 Webhook 这一面（mixin）。令牌是随机 256 位，库里只存 SHA-256，
公开入口用常数时间比较校验；明文只在「开 / 重新生成」那一次响应里出现。

- 地址里的标识就是行 ``id``（随机 32 位十六进制），不是秘密；没有令牌什么都触发不了。
- 只对**进行中**的版本开放，且仓库必须是这个版本的锚点之一：Webhook 同步的取数口径就是版本锚点，
  不是锚点仓库的通知没有意义。触发走与版本级手动同步**同一条** ``sync_version``（``source="webhook"``、
  ``only_repo=仓库 id``，不穿透冷却），在后台任务里跑、异常在这里兜住。在途登记（``_hook_syncing``）按
  ``(租户, 项目, version:<id>, 仓库 id)`` 记（:func:`service_sync._sync_key`）：同一个仓库已在排队 / 在跑、
  或手动同步（版本键，全部仓库在途）在途、或组合冷却中 → 不重复排队，回 ``coalesced``；同版本里**别的仓库**
  在途不影响这一条——每个 Webhook 只同步自己的仓库，不能把别人的通知吞掉。登记在任何 ``await`` 之前同步占位——
  读表会让出事件循环，不先占位的话并发的几条通知会各自排一个任务。
- 排队前复核仓库此刻仍是这个版本的锚点（编辑版本会把摘掉锚点的 Webhook 行一起删掉，这里兜住残留行：
  升级前的旧行、降级状态下没清掉的行）——不是锚点 → ``skipped``，不排队、零出站。
- Webhook 不穿透冷却、也不消耗显式同步每个冷却期那一次穿透——手动同步才是「用户想立刻验证」的那个动作。
  排队前的 ``Outbound.cooling()`` 只是预检；后台任务以 ``source="webhook"`` 走 ``sync_version``，真正出站前的
  闸门遇冷却照旧短路，预检之后才进入的冷却也穿不过去。
- 版本已离开进行中 / 仓库已解除 → 静默丢弃（``skipped``，仍算收到）；其余失败记结构化日志（带 ``tenant_id`` /
  ``project_id`` / ``version_id`` / ``repo_id``，只有错误码，不带凭据与远端字节）。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from datetime import datetime
from typing import Any
from uuid import uuid4

from wharttest_contracts import ServiceError

from . import remote
from .remote import target_for
from .service_base import (
    Actor,
    Recheck,
    _fail,
    _guarded,
    _Lifecycle,
    _load_anchors,
    _row_id,
    _settled,
)
from .service_sync import SyncKey, _overlaps, _sync_key
from .store import ConfigStore

logger = logging.getLogger("wharttest.project_config.service")

HOOK_PATH = "/api/v1/hooks/versions"  # 公开入口的路径前缀；``hookUrl`` / ``hook.url`` 都以它开头
RECEIVED_THROTTLE_S = 60.0  # ``last_received_at`` 的回写节流窗口
# 后台同步里这些码是预期内的结局（项目已删 / 已归档、版本已不在或已离开进行中、撞上在途）：
# 只记 debug，不算故障。出站排队超时的 remote_busy 不在其中：那是出站名额饱和，值得一条告警。
_QUIET_CODES = frozenset(
    {
        "project_not_found",
        "project_archived",
        "version_not_found",
        "version_state_conflict",
        "sync_in_progress",
    }
)


def hook_url(hook_id: str) -> str:
    """通知地址（站内根相对路径）：客户端按自己的访问源拼成完整地址。"""
    return f"{HOOK_PATH}/{hook_id}"


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _stale(stamp: str | None, now: datetime) -> bool:
    """上次回写距今不足 ``RECEIVED_THROTTLE_S`` → 不回写；没有或认不出 → 回写。"""
    if not stamp:
        return True
    try:
        return (now - datetime.fromisoformat(stamp)).total_seconds() >= RECEIVED_THROTTLE_S
    except (ValueError, TypeError):
        return True


class _HooksMixin:
    """Webhook 的三个公开方法与后台任务。共享成员由门面 ``CoreProjectConfigService`` 提供（``service.py``）；
    下面几行只是注解，不起赋值作用。"""

    _store: ConfigStore
    _outbound: remote.Outbound
    _lifecycle: _Lifecycle
    _syncing: set[SyncKey]
    _hook_syncing: set[SyncKey]
    _background: set[asyncio.Task[None]]

    @_guarded
    @_settled
    async def enable_version_hook(
        self,
        tenant_id: str,
        project_id: str,
        actor: Actor,
        version_id: str,
        repo_id: str,
        *,
        recheck: Recheck | None = None,
    ) -> dict[str, Any]:
        """开启（没有则创建）或重新生成令牌：每次都换新的 ``id`` 与令牌、清空 ``last_received_at``。
        明文令牌只在这次响应里出现一次；库里只有哈希。

        版本不存在 → 404 ``version_not_found``；不在进行中 → 409 ``version_state_conflict``；
        仓库不在项目里 → 404 ``repo_not_found``；在项目里但不是这个版本的锚点 → 400 ``hook_repo_not_anchored``
        （Webhook 同步的取数口径就是版本锚点，不是锚点仓库的通知没有意义）。"""
        version_id = _row_id(version_id, "version_not_found")
        repo_id = _row_id(repo_id, "repo_not_found")
        pending = self._lifecycle.begin(tenant_id, project_id)
        try:
            version = await self._io(self._store.get_version, tenant_id, project_id, version_id)
            self._lifecycle.check(pending)  # 读表期间项目被删：报项目，不让版本 404 抢在前面
            if version is None:
                raise _fail("version_not_found", http_status=404)
            if version["status"] != "active":
                raise _fail("version_state_conflict", http_status=409)
            if await self._io(self._store.get_repo, tenant_id, project_id, repo_id) is None:
                raise _fail("repo_not_found", http_status=404)
            if not any(anchor.get("repoId") == repo_id for anchor in _load_anchors(version["anchors_json"])):
                raise _fail("hook_repo_not_anchored")
            secret = secrets.token_hex(32)
            values = {
                "id": uuid4().hex,
                "tenant_id": tenant_id,
                "project_id": project_id,
                "version_id": version_id,
                "repo_id": repo_id,
                "secret_hash": _token_hash(secret),
                "created_by": actor[0],
                "created_at": self._stamp(),
                "last_received_at": None,
            }

            async def land() -> dict[str, Any]:
                # 落库前在互斥区内复核仓库仍在、版本仍在进行中且仍锚定该仓库：读完到落库之间仓库可能被解除
                # 关联（解除关联同在这把锁里）、版本可能被编辑摘掉锚点或锁定 / 归档
                current = await self._io(self._store.get_version, tenant_id, project_id, version_id)
                if current is None:
                    raise _fail("version_not_found", http_status=404)
                if current["status"] != "active":
                    raise _fail("version_state_conflict", http_status=409)
                if await self._io(self._store.get_repo, tenant_id, project_id, repo_id) is None:
                    raise _fail("repo_not_found", http_status=404)
                if not any(anchor.get("repoId") == repo_id for anchor in _load_anchors(current["anchors_json"])):
                    raise _fail("hook_repo_not_anchored")
                return await self._io(self._store.put_hook, values)

            stored = await self._commit(pending, recheck, land)
            return {"hook": self._hook_item(stored), "secret": secret}
        finally:
            self._lifecycle.end(pending)

    @_guarded
    @_settled
    async def disable_version_hook(
        self, tenant_id: str, project_id: str, version_id: str, repo_id: str
    ) -> dict[str, Any]:
        """关闭：幂等——没开过也成功。仓库不存在照旧 404。"""
        _row_id(version_id, "version_not_found")
        repo_id = _row_id(repo_id, "repo_not_found")
        async with self._lifecycle.exclusive():
            if await self._io(self._store.get_repo, tenant_id, project_id, repo_id) is None:
                raise _fail("repo_not_found", http_status=404)
            await self._io(self._store.delete_hook, tenant_id, project_id, version_id, repo_id)
            return {"enabled": False}

    @_guarded
    async def authenticate_hook(self, hook_id: str, tokens: list[str]) -> dict[str, Any]:
        """公开入口的令牌认证：hook 存在且任一令牌的哈希与库里的相等（常数时间比较）→ 返回定位信息（不含哈希）；
        否则 401 ``webhook_unauthorized``。hook 不存在与令牌不对是同一个码、同一句文案，不可枚举；两种头都没带
        时根本不查库。"""
        _row_id(hook_id, "webhook_unauthorized", http_status=401)
        row = await self._io(self._store.find_hook, hook_id) if tokens else None
        if row is None or not any(
            secrets.compare_digest(_token_hash(token), row["secret_hash"]) for token in tokens
        ):
            raise _fail("webhook_unauthorized", http_status=401)
        return {
            key: row[key]
            for key in ("id", "tenant_id", "project_id", "version_id", "repo_id", "last_received_at")
        }

    @_guarded
    @_settled
    async def trigger_webhook_sync(
        self, tenant_id: str, project_id: str, hook: dict[str, Any], *, recheck: Recheck
    ) -> dict[str, Any]:
        """认证通过后排队：同一个仓库已在排队 / 在跑、手动同步在途（版本键）或组合冷却中 → ``coalesced``、
        不排队；版本已不在进行中 / 仓库已解除 / 仓库已不是这个版本的锚点 → ``skipped``、不排队。两种都仍算收到。
        ``recheck`` 在后台任务开头调用（事件循环线程上）：项目此刻已归档 / 已删 → 抛 ``ServiceError``，任务静默丢弃。"""
        version_id, repo_id = hook["version_id"], hook["repo_id"]
        key = _sync_key(tenant_id, project_id, version_id, repo_id)
        spawned = False
        if _overlaps(self._syncing, key) or _overlaps(self._hook_syncing, key):
            result = "coalesced"
        else:
            # 占位必须先于任何 await：下面的读表会让出事件循环，期间同一仓库的后续通知只能看到「在途」，
            # 否则每条都会各排一个后台任务——合并失效，这些任务再去穿冷却。别的仓库有各自的键，不会被吞掉。
            self._hook_syncing.add(key)
            try:
                version = await self._io(self._store.get_version, tenant_id, project_id, version_id)
                repo = None
                if version is not None and version["status"] == "active":
                    repo = await self._io(self._store.get_repo, tenant_id, project_id, repo_id)
                anchored = repo is not None and any(
                    anchor.get("repoId") == repo_id for anchor in _load_anchors(version["anchors_json"])
                )
                if version is None or version["status"] != "active" or repo is None or not anchored:
                    # 版本离开进行中 / 仓库已解除 / 仓库已不是这个版本的锚点（编辑摘掉锚点后残留的钩子行）：
                    # 后两种的钩子行由编辑 / 解除关联清掉，这里兜住升级前的旧行与降级状态下的残留。
                    result = "skipped"
                elif self._outbound.cooling(target_for(repo_id, repo["url"], repo["secret_id"])):
                    result = "coalesced"
                else:
                    self._spawn_webhook_sync(key, repo_id, recheck)
                    spawned = True
                    result = "queued"
            finally:
                if not spawned:
                    # 没排上队（含读表抛错 / 请求被取消）：占位交还。排上了就归任务注销。
                    self._hook_syncing.discard(key)
        if _stale(hook["last_received_at"], self._now()):
            await self._io(self._store.touch_hook, hook["id"], self._stamp())
        return {"accepted": True, "coalesced": result == "coalesced", "result": result}

    def _hook_item(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"enabled": True, "url": hook_url(row["id"]), "createdAt": row["created_at"]}

    def _spawn_webhook_sync(self, key: SyncKey, repo_id: str, recheck: Recheck) -> None:
        """key 已由 ``trigger_webhook_sync`` 登记在途，这里只起任务；注销在任务的 ``finally``。"""
        task = asyncio.create_task(self._run_webhook_sync(key, repo_id, recheck))
        self._background.add(task)  # 持强引用：否则任务可能在跑完前被回收
        task.add_done_callback(self._background.discard)

    async def _run_webhook_sync(self, key: SyncKey, repo_id: str, recheck: Recheck) -> None:
        """后台任务正文：先复查项目仍可写，再以 ``webhook`` 身份走与版本级手动同步同一条 ``sync_version``
        （``only_repo`` 只处理这个仓库；不穿透冷却）；异常只在这里兜。"""
        tenant_id, project_id, version_key, _repo = key
        version_id = version_key.removeprefix("version:")
        try:
            recheck()
            await self.sync_version(
                tenant_id, project_id, version_id, source="webhook", only_repo=repo_id
            )
        except ServiceError as exc:
            logger.log(
                logging.DEBUG if exc.code in _QUIET_CODES else logging.WARNING,
                "version webhook sync not completed: version_id=%s repo_id=%s tenant_id=%s project_id=%s code=%s",
                version_id,
                repo_id,
                tenant_id,
                project_id,
                exc.code,
            )
        except Exception:  # noqa: BLE001 - 后台任务没有调用方接住异常；只记类型与定位信息，不带凭据
            logger.exception(
                "version webhook sync crashed: version_id=%s repo_id=%s tenant_id=%s project_id=%s",
                version_id,
                repo_id,
                tenant_id,
                project_id,
            )
        finally:
            self._hook_syncing.discard(key)
