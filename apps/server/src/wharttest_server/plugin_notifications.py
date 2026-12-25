"""插件事件接入：轮询 T1 worker 的 ``notifications/drain``，过接入闸后交给通知服务。

设计要点（docs/NOTIFICATIONS.md §11）：

- **拉取而不是推送**：worker 把事件攒在自己的队列里、由它的主循环应答，stdout 上仍然只有
  「宿主请求、worker 应答」。T1 的读循环只在调用期间读 stdout，worker 主动写的帧会被丢弃。
- **默认拒绝**：没声明的事件键、未授权的项目、不在册的操作人，逐条丢弃并按原因计数，绝不进收件箱。
- **事件目录随 worker 生命周期对齐**：每个节拍按「已启用且在清单里声明了事件」的插件登记 / 注销，
  规则编辑器与个人订阅据此出现 / 消失；reload 收尾时也立即对齐一次（不走注销宽限）。
- **链接只落到插件页面本身**：项目级是 ``/app/projects/<projectId>/p/<slug><linkQuery>``（slug 取
  composition，与前端路由同源），平台级是 ``/app<path><linkQuery>``；事件没声明 ``link`` 就没有链接。
- 通知是旁路能力：这里的任何失败都不能影响 worker 本身（只告警）。

身份服务的内部字典不是线程安全的，本模块只跑在事件循环线程上。
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from wharttest_contracts import (
    NOTIFICATIONS_DRAIN_METHOD,
    ClientSlotSpec,
    PluginNotificationEvent,
    PluginNotificationsDrainResult,
    ServiceError,
    plugin_notification_link_page,
)
from wharttest_services import normalize_plugin_slug
from wharttest_services.notifications.catalog import (
    plugin_event_key,
    register_plugin_events,
    specs_from_manifest,
    unregister_plugin_events,
)
from wharttest_services.notifications.events import OperationEvent
from wharttest_services.notifications.links import project_plugin_page_link

if TYPE_CHECKING:
    from .runtime import PlatformRuntime

logger = logging.getLogger(__name__)

POLL_INTERVAL_ENV = "WHARTTEST_PLUGIN_NOTIFY_POLL_SECONDS"
DEFAULT_POLL_SECONDS = 3.0
# 轮询间隔的上限：没必要超过一小时，配大了多半是单位写错（毫秒 / 分钟）。
MAX_POLL_SECONDS = 3600.0
# drain 的拉取超时：worker 卡死时 drain 最多占锁 2 秒，业务请求最多多等 2 秒
# （worker 真卡死时业务调用自己也会超时，这是可接受的尾部）。
DRAIN_TIMEOUT_SECONDS = 2.0
# 已登记插件从 entries 消失后的宽限节拍数：reload 是「先清空 entries 再逐个激活」（带 await），
# 单拍的瞬态缺席不该把事件目录与订阅打掉；连续两个节拍都缺席才注销（WHTEST-940）。
ABSENT_TICKS_BEFORE_UNREGISTER = 2
# 每个插件每分钟最多接受的事件数（跨批累计的限频；单批超过 100 条由契约层整批拒绝，不在这里截断）。
MAX_EVENTS_PER_MINUTE = 300
RATE_WINDOW_SECONDS = 60.0
MAX_TARGET_ID = 128
MAX_TARGET_NAME = 120
MAX_FACT = 120
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def poll_interval() -> float:
    """轮询间隔（秒）。环境变量显式设为 ``0`` 表示关闭轮询；非法值回默认并告警。

    非法值包括：非数字、负数、非有限值（``nan`` / ``inf``，``asyncio.sleep`` 对它们的行为
    是永不触发或立即触发）、超过一小时（轮询间隔没必要更长）。
    """
    raw = str(os.environ.get(POLL_INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_POLL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("%s=%r 不是数字，按默认 %s 秒轮询", POLL_INTERVAL_ENV, raw, DEFAULT_POLL_SECONDS)
        return DEFAULT_POLL_SECONDS
    if value < 0 or not math.isfinite(value) or value > MAX_POLL_SECONDS:
        # 一律先告警再回默认：静默回退没法排查（.env.example 承诺「非法值回默认并告警」）。
        logger.warning(
            "%s=%r 不是合法的秒数（须为 0 到 %g 之间的有限数），按默认 %g 秒轮询",
            POLL_INTERVAL_ENV,
            raw,
            MAX_POLL_SECONDS,
            DEFAULT_POLL_SECONDS,
        )
        return DEFAULT_POLL_SECONDS
    return value


def _clean(value: Any, limit: int) -> str:
    """插件交来的自由文本只当单行短文本用：去控制字符、压缩空白、按长度截断。"""
    return " ".join(_CONTROL_RE.sub("", str(value or "")).split())[:limit]


@contextmanager
def _worker_tenant_scope(identity: Any, tenant_id: str) -> Iterator[None]:
    """把身份服务的「当前租户」临时切到 worker 的租户，退出时还原（WHTEST-932）。

    为什么安全：被包住的复核段整体跑在事件循环线程上、期间没有任何 ``await``——单线程
    事件循环里没有别的协程能插进来读到被改掉的默认租户；带请求上下文的调用走请求级
    ContextVar，本就不读这里改的默认值。存 / 还原都直接落在 setter 写的那个兜底字段上，
    不经过 getter（避免把请求上下文里的租户误存成兜底值）。
    """
    saved = getattr(identity, "_default_tenant_id", "t-1")
    identity.current_tenant_id = tenant_id
    try:
        yield
    finally:
        identity.current_tenant_id = saved


# 清单里代表「插件导航入口」的槽位契约（版本号后缀不参与匹配）。
_NAV_SLOT_CONTRACTS = frozenset({"project.nav.item", "nav.item"})


def _plugin_name_en(manifest: Any) -> str:
    """从清单导航槽位取插件英文名（``data.labelEn``）：目录分组的英文标签用；没有就空着，回退中文名。"""
    client = getattr(manifest, "client", None)
    for slot in getattr(client, "slots", ()) or ():
        contract = str(getattr(slot, "contract", "") or "").split("@", 1)[0].strip()
        if contract not in _NAV_SLOT_CONTRACTS:
            continue
        data = getattr(slot, "data", None)
        label_en = data.get("labelEn") if isinstance(data, dict) else None
        if isinstance(label_en, str) and label_en.strip():
            return label_en.strip()
        break
    return ""


class PluginNotificationIngestor:
    """按固定间隔拉取各 T1 worker 攒下的事件，逐条过闸后交给通知服务。"""

    def __init__(self, rt: PlatformRuntime, *, interval: float | None = None) -> None:
        self._rt = rt
        self._interval = poll_interval() if interval is None else float(interval)
        self._task: asyncio.Task[None] | None = None
        # plugin_id -> 登记时的事件声明指纹；指纹变了才重新登记。
        self._registered: dict[str, str] = {}
        # plugin_id -> 最近一分钟内处理过的事件时间戳（限频用）。
        self._stamps: dict[str, deque[float]] = {}
        # plugin_id -> 从 entries 连续缺席的节拍数（注销宽限用，重新出现清零）。
        self._absent: dict[str, int] = {}
        # 丢弃原因 -> 累计条数（诊断用）。
        self.rejected: dict[str, int] = {}

    @property
    def enabled(self) -> bool:
        return self._interval > 0

    @property
    def registered_plugin_ids(self) -> tuple[str, ...]:
        return tuple(self._registered)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """lifespan 启动：拉起轮询任务。重复调用无副作用；间隔为 0 时不轮询。"""
        if self._task is not None or not self.enabled:
            return
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        """停机：停止轮询并注销本运行时登记的全部插件事件。绝不抛错。"""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for plugin_id in list(self._registered):
            try:
                unregister_plugin_events(plugin_id)
            except Exception as exc:  # noqa: BLE001 - 停机路径上的注销失败只告警
                logger.warning("注销插件 %s 的事件失败（已忽略）：%s", plugin_id, exc)
        self._registered.clear()
        self._stamps.clear()
        self._absent.clear()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 轮询循环里的任何异常都不能让它退出
                logger.warning("插件事件轮询异常（已跳过本轮）：%s", exc)

    async def tick(self) -> None:
        """一个节拍：先对齐事件目录，再逐个拉取声明了 ``notifications/drain`` 且空闲的 worker。"""
        if getattr(self._rt, "_reloading", False):
            # reload 是「先清空 entries 再逐个激活」（带 await）：节拍落进窗口会把事件目录
            # 整体瞬态注销、窗口内 worker 的事件还会按 plugin_inactive 误丢。暂停一拍，
            # reload 完成（finally 复位标志）后自然恢复（WHTEST-940）。
            return
        self.reconcile()
        supervisor = getattr(self._rt, "supervisor", None)
        if supervisor is None:
            return
        for plugin_id, client in list(supervisor.clients.items()):
            if not client.supports_method(NOTIFICATIONS_DRAIN_METHOD) or client.busy:
                continue
            try:
                # 让路是尽力而为、两层各挡一层：busy 预检挡住「有调用在途」的大多数情况，
                # 预检与取锁之间的竞态窗口由 wait_for_lock=False 挡住——锁被业务调用占着就
                # 立刻放弃本 worker，绝不排在业务请求后面（WHTEST-938）。
                raw = await client.call(
                    NOTIFICATIONS_DRAIN_METHOD,
                    {},
                    timeout=DRAIN_TIMEOUT_SECONDS,
                    wait_for_lock=False,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - worker 崩溃 / 超时只影响这一轮，下一拍再试
                logger.debug("拉取插件 %s 的事件失败（已跳过本轮）：%s", plugin_id, exc)
                continue
            await self.handle(plugin_id, raw)

    # ------------------------------------------------------------------
    # 事件目录对齐
    # ------------------------------------------------------------------
    def reconcile(self, *, final: bool = False) -> None:
        """把事件目录对齐到「已启用、声明了事件」的插件：新出现 / 声明变了的登记，消失的注销。

        登记名用清单中文名，英文名从导航槽位的 ``labelEn`` 取（英文界面下分组名用）。
        ``final``：调用方拿到的已是 reload 的最终装载结果、没有瞬态缺席，消失的插件当场注销、不走宽限。
        """
        host = getattr(self._rt, "host", None)
        desired: dict[str, tuple[str, str, Any]] = {}
        for entry in getattr(host, "entries", ()) or ():
            manifest = getattr(entry, "manifest", None)
            events = getattr(getattr(manifest, "notifications", None), "events", None)
            if getattr(entry, "state", None) == "active" and events:
                desired[str(entry.id)] = (
                    str(getattr(manifest, "name", "") or entry.id),
                    _plugin_name_en(manifest),
                    events,
                )
        for plugin_id in [pid for pid in self._registered if pid not in desired]:
            # 注销宽限：单拍瞬态缺席（reload 的清空窗口）只记数，连续两拍都看不到才注销。
            misses = self._absent.get(plugin_id, 0) + 1
            if not final and misses < ABSENT_TICKS_BEFORE_UNREGISTER:
                self._absent[plugin_id] = misses
                continue
            unregister_plugin_events(plugin_id)
            self._registered.pop(plugin_id, None)
            self._stamps.pop(plugin_id, None)
            self._absent.pop(plugin_id, None)
        # 重新出现的插件清零缺席计数：要在指纹判断之前做——声明没变时登记路径会被跳过，
        # 清零放在那里就永远走不到。
        for plugin_id in self._registered:
            if plugin_id in desired:
                self._absent[plugin_id] = 0
        for plugin_id, (name, name_en, events) in desired.items():
            # 英文名并进指纹：槽位里的 labelEn 改了也要重新登记，英文界面下分组名才会跟着变。
            fingerprint = json.dumps(
                {
                    "events": [spec.model_dump(by_alias=True) for spec in events],
                    "nameEn": name_en,
                },
                sort_keys=True,
                ensure_ascii=False,
            )
            if self._registered.get(plugin_id) == fingerprint:
                continue
            try:
                register_plugin_events(
                    plugin_id, name, specs_from_manifest(events), plugin_name_en=name_en
                )
            except Exception as exc:  # noqa: BLE001 - 单个插件登记失败（如超过目录规模上限）不能带崩整个节拍
                logger.warning("登记插件 %s 的事件失败（本节拍跳过，下一拍重试）：%s", plugin_id, exc)
                continue
            self._registered[plugin_id] = fingerprint
            self._absent[plugin_id] = 0

    def align_after_reload(self) -> None:
        """reload 收尾时立即对齐事件目录。

        启用 / 停用 / 卸载 / 回滚都经 reload：装载结果已是最终态，这里对齐一次，管理接口返回时通知策略、
        规则编辑器与个人设置读到的就是最终态——不再等下一个轮询节拍加两拍注销宽限（那段时间里已停用的插件
        仍列在通知策略里）。

        只在轮询任务运行时生效：间隔为 0 表示关闭插件事件接入、目录不登记插件事件（见 ``.env.example``）；
        没启动的轮询任务也不认领登记（没有谁会在停机时替它注销）。通知是旁路能力：对齐失败只告警，不影响 reload。
        """
        if self._task is None:
            return
        try:
            self.reconcile(final=True)
        except Exception as exc:  # noqa: BLE001 - 对齐失败只告警，不能让调用方把 reload 当成没完成
            logger.warning("reload 后对齐插件事件目录失败（已忽略）：%s", exc)

    # ------------------------------------------------------------------
    # 接入闸
    # ------------------------------------------------------------------
    def _reject(self, reason: str) -> None:
        self.rejected[reason] = self.rejected.get(reason, 0) + 1

    def _over_rate(self, plugin_id: str, now: float) -> bool:
        stamps = self._stamps.setdefault(plugin_id, deque())
        while stamps and now - stamps[0] > RATE_WINDOW_SECONDS:
            stamps.popleft()
        if len(stamps) >= MAX_EVENTS_PER_MINUTE:
            return True
        stamps.append(now)
        return False

    def _admit(
        self,
        plugin_id: str,
        item: PluginNotificationEvent,
        *,
        tenant_id: str,
        nav_overrides: dict[str, dict[str, Any]] | None,
    ) -> OperationEvent | None:
        """逐条复核 worker 交来的事件（NOTIFICATIONS.md §11.3）。任何一条不过就返回 None 并计数。

        作用域判定与授权判定用调用方传入的 ``nav_overrides``（HTTP 分发同一条门控），
        本方法自身不做任何可能命中 PG 的同步读。
        """
        host = getattr(self._rt, "host", None)
        entry = next(
            (candidate for candidate in getattr(host, "entries", ()) or ()
             if getattr(candidate, "id", None) == plugin_id),
            None,
        )
        manifest = getattr(entry, "manifest", None) if entry is not None else None
        if getattr(entry, "state", None) != "active" or manifest is None:
            self._reject("plugin_inactive")
            return None
        declared = {
            spec.key: spec
            for spec in getattr(getattr(manifest, "notifications", None), "events", ()) or ()
        }
        spec = declared.get(item.event)
        if spec is None:
            self._reject("undeclared_event")
            return None
        # 没声明 link 的事件没有跳转（通知照发、不可点）；声明了就必须落在本插件自己的页面路由上。
        slots = getattr(getattr(manifest, "client", None), "slots", ()) or ()
        page = plugin_notification_link_page(spec.link, slots) if spec.link else None
        if spec.link and page is None:
            # 纵深防御：链接必须落在本插件自己的页面路由上（契约层与接入闸各校验一次），
            # 防止清单绕过契约校验（如手改的模型对象）把人带到别的插件的页面。
            self._reject("link_outside_plugin")
            return None
        # 只拼查询串、不拼锚点：锚点到不了插件页面（深链参数只走查询串），而 ``#/…`` 会被前端当成
        # hash 路由解析——等于让插件把人带到任意站内路径。链接能去哪只能由上面校验过的 link 决定。
        query = item.link_query if item.link_query.startswith("?") else ""

        project_id = item.project_id.strip()
        if self._rt.is_project_scoped_plugin(
            plugin_id, tenant_id=tenant_id, overrides=nav_overrides
        ):
            if not project_id:
                self._reject("project_required")
                return None
            try:
                # 显式带 worker 的租户查项目：轮询任务没有请求上下文，不传就恒回落默认租户，
                # 非默认租户 worker 上报的本租户项目会被误判成不存在。
                project = self._rt.core.identity.get_project(
                    project_id, tenant_id=tenant_id, apply_scope=False
                )
            except ServiceError:
                project = None
            if (
                project is None
                # 租户复核是纵深防御：身份服务按当前租户取项目，这里再核一次归属，
                # 防止跨租户的 projectId 借同名插件在对方策略里的授权入闸。
                or getattr(project, "tenant_id", "") != tenant_id
                or getattr(project, "status", "active") != "active"
            ):
                self._reject("project_unavailable")
                return None
            try:
                # method="GET"：项目把插件授权成「只读」时通知照样放行（只读只拦非幂等方法）。
                self._rt.check_project_plugin_access(
                    plugin_id,
                    method="GET",
                    project_id=project_id,
                    nav_overrides=nav_overrides,
                )
            except ServiceError as exc:
                # 授权判定失败按拒绝处理（当前只可能是 deny；readonly 对 GET 不触发）。
                logger.debug("插件 %s 在项目 %s 未授权（%s）", plugin_id, project_id, exc.code)
                self._reject("project_plugin_denied")
                return None
            link = self._project_page_link(
                plugin_id,
                project_id=project_id,
                page=page,
                query=query,
                nav_overrides=nav_overrides,
            )
        else:
            if project_id:
                self._reject("project_unexpected")
                return None
            # 只落到页面本身：前端没有插件内子路由，link 写成页面下的子路径时落到页面根。
            link = f"/app{str(page.path).strip()}{query}" if page is not None else ""

        actor_id = item.actor_id.strip()
        actor_name = ""
        if actor_id:
            # 操作人必须是在册的在用成员：否则插件可以冒充任何人、把通知推给任意的人。
            user = self._rt.core.identity._users.get(actor_id)
            if (
                not isinstance(user, dict)
                or user.get("tenantId") != tenant_id
                or user.get("status") != "active"
            ):
                self._reject("actor_unknown")
                return None
            actor_name = _clean(user.get("displayName"), 100)

        allowed = {fact.key for fact in spec.facts}
        facts = {
            key: _clean(value, MAX_FACT) for key, value in item.facts.items() if key in allowed
        }
        return OperationEvent(
            key=plugin_event_key(plugin_id, item.event),
            tenant_id=tenant_id,
            actor_id=actor_id,
            actor_name=actor_name,
            target_id=_clean(item.target_id, MAX_TARGET_ID),
            target_name=_clean(item.target_name, MAX_TARGET_NAME),
            facts=facts,
            project_id=project_id,
            plugin_id=plugin_id,
            link=link,
            instance_key=f"{plugin_id}/{item.event}:{item.instance_key}",
        )

    def _project_page_link(
        self,
        plugin_id: str,
        *,
        project_id: str,
        page: ClientSlotSpec | None,
        query: str,
        nav_overrides: dict[str, dict[str, Any]] | None,
    ) -> str:
        """项目级插件事件的站内链接：``/app/projects/<projectId>/p/<slug><query>``；事件没声明 link 时为空。

        前端项目层插件页只认 ``/p/<slug>`` 一种路由，slug 以 composition 为准（显式 ``slug``、撞名
        改写后都不等于清单 ``path`` 的末段）。composition 取不到时按清单推导：只降级链接的精度，
        通知本体照发。
        """
        if page is None:
            return ""
        try:
            slugs = self._rt.project_plugin_page_slugs(
                project_id=project_id, nav_overrides=nav_overrides
            )
        except Exception as exc:  # noqa: BLE001 - 通知是旁路能力，链接解析失败不能连带丢掉整条通知
            logger.warning(
                "插件 %s 在项目 %s 的插件页 slug 解析失败（链接改按清单 path 推导）：%s",
                plugin_id,
                project_id,
                exc,
            )
            slugs = {}
        if not slugs.get(page.id):
            logger.debug(
                "插件 %s 的页面 %s 不在项目 %s 的 composition 里，链接按清单 path 推导",
                plugin_id,
                page.id,
                project_id,
            )
        slug = slugs.get(page.id) or normalize_plugin_slug(
            str(page.data.get("slug") or page.path or ""), page.id
        )
        return project_plugin_page_link(project_id, slug, query)

    async def handle(
        self, plugin_id: str, result: dict[str, Any] | PluginNotificationsDrainResult
    ) -> dict[str, int]:
        """处理一次 ``notifications/drain`` 的应答。返回 ``{"accepted": n, "rejected": n}``。

        应答整体不合法（不是契约形态）时整批丢弃：worker 的输出是不可信输入。
        """
        try:
            parsed = (
                result
                if isinstance(result, PluginNotificationsDrainResult)
                else PluginNotificationsDrainResult.model_validate(result or {})
            )
        except Exception:  # noqa: BLE001 - 形态不对就是整批不可信，不逐条抢救
            self._reject("invalid_batch")
            return {"accepted": 0, "rejected": 1}
        if not parsed.events:
            return {"accepted": 0, "rejected": 0}
        client = getattr(getattr(self._rt, "supervisor", None), "clients", {}).get(plugin_id)
        if client is None:
            # 拉取与处理之间 worker 已经消失（停用 / 崩溃被回收）：队列已被 drain 清空、无从回放，
            # 整批丢弃（与「插件已停用」同口径），绝不回退默认租户继续入闸。
            self._reject("client_missing")
            return {"accepted": 0, "rejected": len(parsed.events)}
        tenant_id = str(getattr(client, "tenant", "") or "t-1")
        accepted = 0
        rejected = 0
        try:
            # 与 HTTP 分发同一条门控：先把作用域覆盖表异步读好，闸内不再做可能命中 PG 的同步 IO。
            nav_overrides = await self._rt.plugin_nav_store.list_for_tenant_async(tenant_id)
        except ServiceError as exc:
            # 作用域策略读不到就无法判定项目级插件：默认拒绝整批，绝不回退到事件循环上的同步读。
            logger.warning("插件 %s 的事件整批丢弃：作用域策略不可读（%s）", plugin_id, exc.code)
            self._reject("scope_unavailable")
            return {"accepted": 0, "rejected": len(parsed.events)}
        for item in parsed.events:
            if self._over_rate(plugin_id, time.monotonic()):
                self._reject("rate_limited")
                rejected += 1
                continue
            try:
                # 闸内所有依赖「当前租户」的身份服务调用（项目归属、项目策略、授权复核）都以
                # worker 的租户为准：轮询任务没有请求上下文，current_tenant_id 恒回落默认租户。
                # 切换只包住纯同步的复核段（_admit 期间无 await，见 _worker_tenant_scope）。
                with _worker_tenant_scope(self._rt.core.identity, tenant_id):
                    event = self._admit(
                        plugin_id, item, tenant_id=tenant_id, nav_overrides=nav_overrides
                    )
            except Exception as exc:  # noqa: BLE001 - 闸内未预期异常不能吞掉同批剩余事件（队列已被 drain 清空，丢弃必须留痕）
                logger.warning("插件 %s 的事件 %s 过闸异常（已丢弃）：%s", plugin_id, item.event, exc)
                self._reject("gate_error")
                rejected += 1
                continue
            if event is None:
                rejected += 1
                continue
            try:
                dispatch = await self._rt.core.notifications.submit_event_async(event)
            except Exception as exc:  # noqa: BLE001 - 通知是旁路能力，失败不能反过来影响 worker
                logger.warning("插件 %s 的事件 %s 分发失败（已放弃）：%s", plugin_id, item.event, exc)
                rejected += 1
                continue
            # submit 不抛错也可能零分发：事件键不在目录（登记失败 / reload 注销窗口）或配置
            # 没载入时返回全零——事件已被 drain 清空，丢了必须留痕，不能计成 accepted
            # （WHTEST-939）。deduplicated=1 是幂等折叠、matched>=1 是投给了零个或多个
            # 收件人（没人订阅 / 都被静音也算走完分发），两者照旧算 accepted。
            if dispatch.get("matched") == 0 and dispatch.get("deduplicated") == 0:
                logger.warning(
                    "插件 %s 的事件 %s 没有进入分发（事件键不在目录或通知配置未载入），已丢弃",
                    plugin_id,
                    item.event,
                )
                self._reject("dispatch_dropped")
                rejected += 1
                continue
            accepted += 1
        return {"accepted": accepted, "rejected": rejected}
