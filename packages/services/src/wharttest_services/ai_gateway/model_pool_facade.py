"""网关门面的模型池部分：运行期投影维护、服务商 CRUD、批量添加与服务商级探测。

职责边界：

- 事实源是 CoreModelPoolService（core_ai_providers / core_ai_models）；网关的 _models 是它的
  运行期投影（扁平记录，键集与旧 save_model 一致），加载成功时整体换上，不在原对象上增删。
- 池没加载成功之前，_models 就是启动时从旧快照恢复的那一份：读按它运行，落盘写回快照的也还是它
  （回退旧版本时模型池不会是空的）；写一律 503，绝不把写静默落进这份快照副本。
- 旧写接口（不带 providerId）仍可用：按 vendor + 规范化 Base URL 找服务商，没有就建，
  多个且 Key 指纹都对不上就 400 provider_ambiguous。
- 出站 HTTP（探测 / 拉取模型列表）留在网关，复用 _http_request 的既有纪律。
- 线程：读写池的调用方在工作线程里（路由层 asyncio.to_thread），持池的写锁
  （CoreModelPoolService.write_lock）串行化；事件循环线程上的读路径只做无锁读 + 非阻塞尝试，
  绝不等锁、绝不做数据库 IO。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from wharttest_contracts import ServiceError

from ..model_pool.service import MESSAGES as POOL_MESSAGES
from ..model_pool.store import PoolStoreUnavailable
from .common import (
    PROVIDER_REASONING_PRESETS,
    _normalize_model_custom_headers,
    _serialize_model_record,
)

logger = logging.getLogger("wharttest.ai_gateway.model_pool")

# 池加载失败后的重试间隔（秒）：读路径每次都会问「加载了吗」，失败后按这个间隔在后台线程重试，
# 不让每个请求都去撞一次正在超时的数据库，也不让事件循环线程停下来等它。
_POOL_LOAD_RETRY_SECONDS = 5.0


def _json_list(raw: Any) -> list[Any]:
    try:
        parsed = json.loads(str(raw or "[]"))
    except ValueError:
        return []
    return list(parsed) if isinstance(parsed, list) else []


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _describe_pool_failure(exc: BaseException) -> str:
    """日志 / 运维状态里的失败摘要：异常类型 + 截断后的原文（PG 报错只回显密文与名称，不含明文 Key）。"""
    return f"{type(exc).__name__}: {exc}"[:300]


class AiGatewayModelPoolMixin:
    """Provider/model pool facade: projection maintenance, provider CRUD, probes, batch add."""

    def bind_model_pool_persistence(self, manager: Any, *, secret_box: Any | None = None) -> None:
        """启动期把模型池绑到持久化管理器；主密钥复用项目配置服务持有的那一个实例。"""
        with self._pool.write_lock:
            self._pool.bind_persistence(manager, secret_box=secret_box)
            self._pool_loaded = False
            self._pool_retry_at = 0.0
            self._pool_error = ""

    def stage_legacy_models(self, records: Any) -> None:
        """persistence 恢复旧快照时调用：_models 已原样回灌，这里把同一份交给池当一次性迁移源。"""
        self._pool_pending_legacy = True
        self._pool.set_pending_legacy(records)

    def reset_model_pool_state(self) -> None:
        """reset_to_clean_state 用：内存池清空后立刻按空池重建投影；PG 表不动、投影留到下次加载。"""
        self._pool.reset()
        if self._pool.postgres:
            return
        with self._pool.write_lock:
            self._models = {}
            self._pool_projection_ids = frozenset()
            self._pool_loaded = False
            self._pool_retry_at = 0.0
            self._pool_error = ""
            self._pool_pending_legacy = False
            self._load_pool_locked(actor="system", force=True)

    # ------------------------------------------------------------------
    # 投影维护
    # ------------------------------------------------------------------
    @property
    def model_pool(self) -> Any:
        """模型池服务（服务商路由 / CLI 直接用它做读写）。"""
        return self._pool

    def _reload_projection_locked(self) -> None:
        """用池里的行整体换掉投影（含解密后的 Key / 请求头，只在进程内）。

        赋值换对象而不是在原 dict 上增删：别的线程（事件循环上的读、落盘线程的 pickle）拿到的
        要么是旧的完整一份、要么是新的完整一份，不会读到清空到一半的投影。
        换完投影顺手把仍按名称存的模块路由固化成记录 ID（WHTEST-1293）：每次池变更都重新点名，
        存量名称路由不再在同名模型并存后漂移到别的服务商。
        """
        records = self._pool.runtime_records()
        self._models = records
        self._pool_projection_ids = frozenset(records)
        self.pin_module_routes_to_records()

    @contextmanager
    def _pool_errors(self) -> Iterator[None]:
        """池存储这一次没完成读写（连接 / 超时 / 表缺失）→ 503 model_pool_unavailable（静态文案）。"""
        try:
            yield
        except PoolStoreUnavailable as exc:
            raise ServiceError(
                "model_pool_unavailable", POOL_MESSAGES["model_pool_unavailable"], http_status=503
            ) from exc

    def _migration_notice(self) -> dict[str, Any] | None:
        """迁移完成行 → 列表响应里的 migration 提示（没有完成行或没有告警时为 None）。"""
        done = [
            row
            for row in self._pool.list_migrations()
            if str(row.get("status") or "") == "done"
        ]
        if not done:
            return None
        latest = done[-1]
        warnings = [
            dict(item) if isinstance(item, dict) else {"modelId": _text(item), "reason": ""}
            for item in _json_list(latest.get("warnings_json"))
        ]
        if not warnings:
            return None
        return {
            "providers": int(latest.get("provider_count") or 0),
            "models": int(latest.get("model_count") or 0),
            "warnings": warnings,
        }

    def _load_pool_locked(self, *, actor: str, force: bool = False) -> bool:
        """在持写锁的线程里加载：迁移待迁的旧快照 → 读池 → 换投影。失败时 _models 原样不动。"""
        if self._pool_loaded:
            return True
        if not force and time.monotonic() < self._pool_retry_at:
            return False
        try:
            records, migration = self._pool.load_runtime_records(actor=actor)
        except Exception as exc:  # noqa: BLE001 - 池不可用不阻断启动与读路径：旧快照那份 _models 继续可用
            self._pool_retry_at = time.monotonic() + _POOL_LOAD_RETRY_SECONDS
            self._pool_error = _describe_pool_failure(exc)
            logger.error(
                "模型池加载失败（%s）：模型列表暂按旧快照运行，快照里的模型池不会被清空；"
                "%.0f 秒后自动重试，期间写模型 / 服务商返回 503。"
                "可用 wharttest model-pool status 查看迁移标记与备份，model-pool rollback --backup <id> 可回退。",
                self._pool_error,
                _POOL_LOAD_RETRY_SECONDS,
            )
            return False
        self._models = records
        self._pool_projection_ids = frozenset(records)
        self.pin_module_routes_to_records()
        self._pool_pending_legacy = False
        self._pool_loaded = True
        self._pool_retry_at = 0.0
        self._pool_error = ""
        self._pool_last_migration = migration if migration and migration.get("migrated") else None
        return True

    def _schedule_pool_load(self) -> None:
        if not self._pool.write_lock.acquire(blocking=False):
            return
        try:
            if self._pool_loading or time.monotonic() < self._pool_retry_at:
                return
            self._pool_loading = True
        finally:
            self._pool.write_lock.release()
        threading.Thread(
            target=self._background_pool_load, name="wharttest-model-pool-load", daemon=True
        ).start()

    def _background_pool_load(self) -> None:
        try:
            with self._pool.write_lock:
                self._load_pool_locked(actor="system")
        except Exception as exc:  # noqa: BLE001 - 后台线程的异常不能静默丢在 Thread 里
            logger.warning("模型池后台加载异常：%s", _describe_pool_failure(exc))
        finally:
            self._pool_loading = False

    def _sync_legacy_writes(self) -> None:
        """把直接写进 _models 的记录（测试 / 旧代码）搬进池里，再按池换投影。

        _models 是投影而不是事实源：绕过写接口的赋值不再只改内存，而是当场补齐服务商与模型行，
        让列表、解析与探测看到同一份数据。没有新增 id 时是纯内存操作，不产生任何 IO。
        调用方可能在事件循环线程上：池没加载或拿不到写锁（有线程正在写池）就直接返回，绝不等待。
        """
        if not self._pool_loaded:
            self._schedule_pool_load()
            return
        if not self._pool.write_lock.acquire(blocking=False):
            return
        try:
            self._absorb_direct_writes_locked()
        except PoolStoreUnavailable as exc:
            # 只有「直接写 _models」才会走到这里搬记录；搬不进去就按当前投影读，不让读路径 500。
            logger.warning("直接写进 _models 的记录暂时搬不进模型池（按当前投影读）：%s", _describe_pool_failure(exc))
        finally:
            self._pool.write_lock.release()

    def _absorb_direct_writes_locked(self) -> None:
        extra = [mid for mid in self._models if mid not in self._pool_projection_ids]
        if not extra:
            return
        changed = False
        for mid in extra:
            record = self._models.get(mid)
            if not isinstance(record, dict):
                continue
            try:
                self._ingest_flat_record(str(mid), record)
                changed = True
            except ServiceError as exc:
                logger.warning("模型 %s 的扁平记录无法写入模型池（%s）", mid, exc.code)
            except Exception as exc:  # noqa: BLE001 - 单条脏记录不能拖垮整份列表
                logger.warning("模型 %s 的扁平记录无法写入模型池：%s", mid, type(exc).__name__)
        if changed:
            self._reload_projection_locked()

    @contextmanager
    def _pool_write(self) -> Iterator[None]:
        """写路径（在工作线程里调用）：持写锁串行化池上的读改写。

        池必须先加载成功，否则 503——绝不把写静默落进旧快照那份 _models（它只是迁移源与回退兜底）。
        """
        with self._pool.write_lock, self._pool_errors():
            if not self._pool_loaded and not self._load_pool_locked(actor="system", force=True):
                raise ServiceError(
                    "model_pool_unavailable", POOL_MESSAGES["model_pool_unavailable"], http_status=503
                )
            self._absorb_direct_writes_locked()
            yield

    def _ingest_flat_record(self, model_id: str, record: dict[str, Any]) -> None:
        """扁平记录 → 服务商 + 模型行（已存在则按 id 更新）。"""
        from ..model_pool.migration import model_row_fields

        provider_id = _text(record.get("providerId"))
        if not provider_id or self._pool.find_provider_row(provider_id) is None:
            raw_headers = record.get("customHeaders")
            provider = self._pool.resolve_provider_for_legacy(
                vendor=_text(record.get("vendor")),
                base_url=_text(record.get("baseUrl")),
                provider_key=_text(record.get("provider")) or "custom",
                api_key=_text(record.get("apiKey")),
                # 记录里没有 customHeaders 就不动服务商现有请求头（模型共用服务商的连接信息）。
                custom_headers=(
                    {str(k): str(v) for k, v in raw_headers.items() if _text(k) and _text(v)}
                    if isinstance(raw_headers, dict)
                    else None
                ),
            )
            provider_id = str(provider["id"])
        fields = model_row_fields({**record, "id": model_id}, provider_id)
        if self._pool.find_model_row(model_id) is None:
            self._pool.create_model(fields, model_id=model_id)
        else:
            self._pool.update_model(model_id, fields)

    def bootstrap_model_pool(self, *, actor: str = "system") -> dict[str, Any]:
        """启动期收尾：把旧快照里的 _models 迁进池（一次性、幂等、单事务），再建投影。

        不阻断启动：失败时 _models 仍是旧快照那一份（落盘写回的也还是它），读按它运行、写报 503，
        之后由读路径在后台按间隔重试；再次启动也会重试（迁移可重复执行）。
        """
        with self._pool.write_lock:
            self._load_pool_locked(actor=actor, force=True)
            migration = self._pool_last_migration
            return {
                "migrated": dict(migration) if migration else None,
                "loaded": self._pool_loaded,
                "error": self._pool_error,
            }

    def legacy_projection(self) -> dict[str, dict[str, Any]]:
        """当前扁平投影的浅拷贝（项目模型侧只读用，不直接暴露可变容器）。"""
        self._sync_legacy_writes()
        return dict(self._models)

    def model_pool_health(self) -> dict[str, Any]:
        """只读已缓存的状态（/api/health），不做 IO：池是否已加载、最近一次失败原因、是否还有没迁的旧快照。"""
        return {
            "loaded": self._pool_loaded,
            "error": self._pool_error or None,
            "pendingMigration": bool(self._pool_pending_legacy),
        }

    def model_pool_status(self) -> dict[str, Any]:
        """迁移与备份的概览（运维只读接口用）。"""
        status = dict(self._pool.status())
        status["loaded"] = self._pool_loaded
        status["error"] = self._pool_error or None
        status["migrations"] = [
            {
                "id": str(row.get("id") or ""),
                "status": str(row.get("status") or ""),
                "source": str(row.get("source") or ""),
                "providerCount": int(row.get("provider_count") or 0),
                "modelCount": int(row.get("model_count") or 0),
                "warnings": _json_list(row.get("warnings_json")),
                "createdAt": str(row.get("created_at") or ""),
            }
            for row in self._pool.list_migrations()
        ]
        status["backups"] = [
            {
                "id": str(row.get("id") or ""),
                "providerCount": int(row.get("provider_count") or 0),
                "modelCount": int(row.get("model_count") or 0),
                "note": str(row.get("note") or ""),
                "createdAt": str(row.get("created_at") or ""),
            }
            for row in self._pool.list_backups()
        ]
        return status

    def _refresh_projection(self) -> None:
        """写路径内部用（已持写锁）：按池换投影。"""
        self._reload_projection_locked()

    # ------------------------------------------------------------------
    # 服务商
    # ------------------------------------------------------------------
    def list_providers(self) -> dict[str, Any]:
        with self._pool_errors():
            rows = self._pool.provider_views()
            out: dict[str, Any] = {
                "items": rows,
                "total": len(rows),
                "providers": list(PROVIDER_REASONING_PRESETS.keys()),
            }
            # 只有「迁移完成行带告警」才下发 migration：页面据此显示一条可关闭提示，
            # 没告警 / 没迁移过时不下发该键（前端据此本就不渲染横幅）。
            notice = self._migration_notice()
            if notice is not None:
                out["migration"] = notice
            return out

    def get_provider(self, provider_id: str) -> dict[str, Any]:
        with self._pool_errors():
            row = self._pool.get_provider_row(provider_id)
            models = [
                flat
                for flat in self._pool.runtime_records().values()
                if _text(flat.get("providerId")) == str(row["id"])
            ]
            return {
                "provider": self._pool.provider_view(row, model_count=len(models)),
                "models": [_serialize_model_record(flat) for flat in models],
            }

    def create_provider(
        self, payload: dict[str, Any], *, actor: str = "", actor_name: str = ""
    ) -> dict[str, Any]:
        """新建服务商；可顺手用 modelIds[] + defaults 批量添加模型。"""
        with self._pool_write():
            fields = _provider_fields(payload)
            row = self._pool.create_provider(fields, actor=actor, actor_name=actor_name)
            created: list[dict[str, Any]] = []
            skipped: list[dict[str, str]] = []
            raw_ids = payload.get("modelIds")
            if isinstance(raw_ids, list) and raw_ids:
                created, skipped = self._pool.add_models(
                    str(row["id"]),
                    [str(item) for item in raw_ids],
                    defaults=payload.get("defaults"),
                    actor=actor,
                    actor_name=actor_name,
                )
            self._reload_projection_locked()
            return {
                "provider": self._pool.provider_view(
                    self._pool.get_provider_row(str(row["id"])), model_count=len(created)
                ),
                # 与模型读接口同一序列化：批量创建结果里绝不带明文 Key / 请求头（只给掩码）。
                "created": [_serialize_model_record(item) for item in created],
                "skipped": skipped,
            }

    def update_provider(
        self,
        provider_id: str,
        payload: dict[str, Any],
        *,
        actor: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        with self._pool_write():
            existing = self._pool.get_provider_row(provider_id)
            previous_headers = self._pool.open_headers(existing)
            fields = _provider_fields(payload, previous_headers=previous_headers)
            row = self._pool.update_provider(provider_id, fields, actor=actor, actor_name=actor_name)
            self._reload_projection_locked()
            count = sum(
                1
                for item in self._pool.list_model_rows()
                if _text(item.get("provider_id")) == str(row["id"])
            )
            return self._pool.provider_view(row, model_count=count)

    def delete_provider(self, provider_id: str) -> dict[str, Any]:
        """删除服务商并级联删除其下全部模型（不可恢复的写操作）。

        行级级联在 CoreModelPoolService.delete_provider；这里在同一个写锁内完成与
        「删单个模型」相同的收尾：清理用量统计、把被删默认模型的类型提升到下一个已启用模型。
        """
        with self._pool_write():
            result = self._delete_provider_in_pool(provider_id)
            self._reload_projection_locked()
            return result

    def _delete_provider_in_pool(self, provider_id: str) -> dict[str, Any]:
        result = self._pool.delete_provider(provider_id)
        removed = [item for item in result.pop("removedModels", []) if isinstance(item, dict)]
        stats = getattr(self, "_ai_usage_stats", None)
        promoted_defaults: list[str] = []
        for item in removed:
            if isinstance(stats, dict) and isinstance(stats.get("modelUsage"), dict):
                stats["modelUsage"].pop(str(item.get("name") or ""), None)
                raw_mid = str(item.get("modelId") or "").strip()
                if raw_mid:
                    stats["modelUsage"].pop(raw_mid, None)
            if bool(item.get("wasDefault")):
                promoted = self._promote_next_default(str(item.get("modelType") or "chat"))
                if promoted:
                    promoted_defaults.append(promoted)
        result["promotedDefaults"] = promoted_defaults
        return result

    def add_provider_models(
        self,
        provider_id: str,
        payload: dict[str, Any],
        *,
        actor: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        with self._pool_write():
            raw_ids = payload.get("modelIds")
            if not isinstance(raw_ids, list) or not raw_ids:
                raise ServiceError("invalid_model_param", "请至少选择一个模型", http_status=400)
            created, skipped = self._pool.add_models(
                provider_id,
                [str(item) for item in raw_ids],
                defaults=payload.get("defaults"),
                actor=actor,
                actor_name=actor_name,
            )
            self._reload_projection_locked()
            return {
                "created": [_serialize_model_record(item) for item in created],
                "skipped": skipped,
            }

    # ------------------------------------------------------------------
    # 服务商级探测 / 拉取
    # ------------------------------------------------------------------
    def test_provider(self, provider_id: str, *, actor: str = "", actor_name: str = "") -> dict[str, Any]:
        """服务商级探测：GET base_url/models 的可达性与延迟，结果落回服务商行。"""
        from . import _http_request

        with self._pool_errors():
            row = self._pool.get_provider_row(provider_id)
        base_url = _text(row.get("base_url"))
        if not base_url.startswith(("http://", "https://")):
            raise ServiceError("invalid_base_url", POOL_MESSAGES["invalid_base_url"], http_status=400)
        api_key = self._pool.open_key(row)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "WHartTest/3.0 (OpenAI-Compatible)",
        }
        headers.update(self._pool.open_headers(row))
        if api_key:
            headers.setdefault("Authorization", f"Bearer {api_key}")
            if _text(row.get("protocol")) == "anthropic" or "anthropic" in base_url.lower():
                headers.setdefault("x-api-key", api_key)
                headers.setdefault("anthropic-version", "2023-06-01")
        t0 = time.perf_counter()
        message = "探测未响应"
        for url in self._candidate_models_urls(base_url):
            try:
                status_code, _resp = _http_request("GET", url, headers=headers, timeout=12.0)
            except Exception as exc:  # noqa: BLE001 - 探测失败按结果返回，不抛给调用方
                message = f"连接异常：{type(exc).__name__}"
                continue
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))
            if status_code < 300:
                with self._pool_write():
                    self._pool.record_probe(
                        provider_id,
                        ok=True,
                        latency_ms=latency_ms,
                        message="OK",
                        actor=actor,
                        actor_name=actor_name,
                    )
                return {"ok": True, "latencyMs": latency_ms, "message": "服务商可达"}
            message = f"HTTP {status_code}"
        with self._pool_write():
            self._pool.record_probe(
                provider_id,
                ok=False,
                latency_ms=0,
                message=message,
                actor=actor,
                actor_name=actor_name,
            )
        return {"ok": False, "latencyMs": None, "message": message}

    def fetch_provider_models(self, provider_id: str) -> dict[str, Any]:
        """按服务商拉取上游模型列表（取代按草稿拉取；Key 只发往该服务商的 Base URL）。"""
        with self._pool_errors():
            row = self._pool.get_provider_row(provider_id)
            result = self.fetch_remote_models(
                {
                    "baseUrl": _text(row.get("base_url")),
                    "apiKey": self._pool.open_key(row),
                    "vendor": _text(row.get("protocol")),
                    "customHeaders": self._pool.open_headers(row),
                }
            )
        return {
            "items": [{"modelId": str(item)} for item in result.get("models", [])],
            "ok": bool(result.get("ok")),
            "total": int(result.get("total") or 0),
            "message": str(result.get("message") or ""),
        }


def _provider_fields(payload: dict[str, Any], *, previous_headers: dict[str, str] | None = None) -> dict[str, Any]:
    """服务商写请求体 → 池字段：Key 只写不读，customHeaders 整体上收。

    只做取值与整形；名称非空、协议枚举这类不变量由池服务在落笔前校验（单一入口，CLI 与路由同一口径）。
    """
    fields: dict[str, Any] = {}
    if "name" in payload:
        fields["name"] = _text(payload.get("name"))
    if "providerKey" in payload:
        fields["provider_key"] = _text(payload.get("providerKey")) or "custom"
    if "protocol" in payload:
        fields["protocol"] = _text(payload.get("protocol")) or "openai-completions"
    if "baseUrl" in payload:
        base_url = _text(payload.get("baseUrl"))
        # 空串保留（还没有地址的服务商可以建），非空则必须是 http(s)：与探测口径一致。
        if base_url and not base_url.lower().startswith(("http://", "https://")):
            raise ServiceError(
                "invalid_base_url", POOL_MESSAGES["invalid_base_url"], http_status=400
            )
        fields["base_url"] = base_url
    if "enabled" in payload:
        fields["enabled"] = bool(payload.get("enabled"))
    if "sortOrder" in payload:
        try:
            fields["sort_order"] = int(payload.get("sortOrder") or 0)
        except (TypeError, ValueError) as exc:
            raise ServiceError("invalid_provider_param", "排序必须是整数", http_status=400) from exc
    api_key = _text(payload.get("apiKey"))
    if api_key:
        fields["api_key"] = api_key
    elif payload.get("clearApiKey"):
        fields["clear_api_key"] = True
    if "customHeaders" in payload:
        fields["custom_headers"] = _normalize_model_custom_headers(
            payload.get("customHeaders"), previous_headers or {}, allow_empty_new=True
        )
    return fields
