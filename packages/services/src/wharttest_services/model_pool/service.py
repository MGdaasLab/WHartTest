"""CoreModelPoolService：平台模型池（服务商 → 模型）的行服务与运行期记录拼装。

职责边界：

- 本模块只做「行 + 视图 + 运行期扁平记录」：参数解析与校验仍在网关门面（ai_gateway.models），
  出站 HTTP（探测 / 拉取模型列表）也在网关，避免 model_pool 反向依赖 ai_gateway。
- 事实源是两张规范化表（core_ai_providers / core_ai_models，DDL 在 CORE_SCHEMA_DDL），
  本服务不进 DatabasePersistenceManager.SERVICE_NAMES：它持有锁与 SecretBox 主密钥对象。
- 密钥只写不读：api_key_enc / custom_headers_enc 存 SecretBox 密文（AAD = model-provider:<id>），
  对外只有 hasApiKey / apiKeyMasked / customHeaderNames；只有拼运行期记录时才解密（每次解析现解，不缓存明文）。
- 全部同步、线程安全；PG 每次操作建连属阻塞 IO，路由层用 _io 进工作线程。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from wharttest_contracts import ServiceError
from wharttest_contracts.auth import resolve_default_data_directory

from ..project_config.secretbox import (
    SECRET_KEY_ENV,
    SecretBox,
    SecretKeyUnavailable,
    SecretUndecryptable,
    resolve_master_key,
)
from .store import (
    SEALED_BACKUP_MARKER,
    MemoryPoolStore,
    MigrationBatch,
    PgPoolStore,
    PoolStoreUnavailable,
    PoolUniqueConflict,
)

logger = logging.getLogger("wharttest.model_pool.service")

PROTOCOLS = ("openai-completions", "openai-responses", "anthropic")
MODEL_TYPES = ("chat", "embedding")

# 这些 message 会原样进操作日志（ServiceError.message 不脱敏），只允许静态文案。
MESSAGES: dict[str, str] = {
    "provider_not_found": "服务商不存在",
    "provider_ambiguous": "同协议同 Base URL 下存在多个服务商，无法确定归属，请显式指定 providerId",
    "provider_name_conflict": "服务商名称已存在（不区分大小写）",
    # 名称不再是模型的身份：只有存量库里残留的旧唯一索引 uq_ai_models_name 才会触发（见 _model_conflict_error）。
    "model_name_conflict": "模型名称已存在（不区分大小写）",
    "model_upstream_conflict": "同一服务商下已存在相同的模型 ID",
    "invalid_base_url": "Base URL 必须以 http:// 或 https:// 开头",
    "invalid_model_param": "模型参数不合法",
    "invalid_provider_param": "服务商参数不合法",
    "provider_name_required": "服务商名称不能为空",
    "provider_protocol_invalid": "协议仅支持 openai-completions、openai-responses、anthropic",
    "model_not_found": "模型不存在",
    "model_pool_unavailable": "模型池存储暂不可用，请稍后重试",
    "secret_key_unavailable": "主密钥不可用，无法加密保存密钥",
    "backup_undecryptable": "迁移备份无法解密（主密钥已更换或密文被改写）",
}


def _static(*codes: str) -> dict[str, str]:
    return {code: MESSAGES[code] for code in codes}


def provider_aad(provider_id: str) -> str:
    """服务商密文的 AAD：与行 id 绑定，密文不能在行之间搬用。"""
    return f"model-provider:{provider_id}"


def backup_aad(backup_id: str) -> str:
    """迁移备份密文的 AAD：与备份行 id（= 内容摘要）绑定，密文不能被挪到别的行上冒充。"""
    return f"model-pool-backup:{backup_id}"


def normalize_provider_name(value: Any) -> str:
    """服务商名称：去首尾空白后必须非空。

    空名服务商在页面上不可辨识，唯一索引还会把「第二个空名」变成误导性的 409 provider_name_conflict。
    """
    text = str(value or "").strip()
    if not text:
        raise ServiceError("invalid_provider_param", MESSAGES["provider_name_required"], http_status=400)
    return text


def normalize_protocol(value: Any) -> str:
    """服务商协议：只认 PROTOCOLS 白名单（小写归一）。

    未知值会让运行期静默回落 openai-completions、服务商探活的 anthropic 分支与页面协议徽标失真。
    """
    text = str(value or "").strip().lower()
    if text not in PROTOCOLS:
        raise ServiceError("invalid_provider_param", MESSAGES["provider_protocol_invalid"], http_status=400)
    return text


def infer_protocol(vendor: Any, base_url: Any) -> str:
    """旧记录的协议：vendor 是合法协议就用它，否则按 Base URL 推断（存量迁移与兼容写接口同一口径）。

    /responses → openai-responses；anthropic 主机或 /messages 结尾 → anthropic；其余按 OpenAI 兼容处理。
    旧写接口的 vendor 常是预设键（deepseek / qwen …），不是协议，绝不能原样写进 protocol 列。
    """
    text = str(vendor or "").strip().lower()
    if text in PROTOCOLS:
        return text
    url = str(base_url or "").strip().lower()
    if "/responses" in url:
        return "openai-responses"
    if "anthropic" in url or url.endswith("/messages"):
        return "anthropic"
    return "openai-completions"


def fingerprint_of(api_key: str) -> str:
    """密钥指纹（SHA-256 前 16 位）：只用于迁移归组与同 Key 判定，绝不回显。"""
    text = str(api_key or "")
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def normalize_base_url(raw: str) -> str:
    """规范化 Base URL：去尾斜杠、协议与主机小写（路径大小写保留）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    parts = urlsplit(text)
    if not parts.scheme or not parts.netloc:
        return text.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


def mask_key(api_key: str) -> str:
    text = str(api_key or "")
    if not text:
        return ""
    if len(text) < 8:
        return "****"
    return f"{text[:4]}****{text[-4:]}"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _short(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:200]


def new_provider_id() -> str:
    return f"aprov-{uuid4().hex[:8]}"


def new_model_id() -> str:
    return f"amdl-{uuid4().hex[:8]}"


class CoreModelPoolService:
    """平台服务商 / 模型的唯一事实源；网关门面与路由都经它读写。"""

    def __init__(
        self,
        *,
        store: Any | None = None,
        secret_box: SecretBox | None = None,
        now: Callable[[], str] = _now_iso,
    ) -> None:
        self._store: Any = store if store is not None else MemoryPoolStore()
        self._store_injected = store is not None
        self._pg = False
        self._secret_box_injected = secret_box is not None
        self._secret_box = secret_box if secret_box is not None else SecretBox()
        if not self._secret_box_injected:
            # 没注入（独立构造的网关 / 测试）时按内存形态确定来源：主密钥不可用会让写 Key 直接 503。
            self._rebind_secret_box(memory_only=True)
        self._now = now
        # 池级读改写（默认模型唯一、备用模型悬空、迁移）在同一把锁内完成；服务不在快照里，可以持锁。
        self._lock = threading.RLock()
        self._persistence: Any = None
        # 启动期从旧快照带过来的扁平记录（迁移源）；迁移完成后清空。
        self._pending_legacy: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # 装配 / 生命周期
    # ------------------------------------------------------------------
    def bind_persistence(self, manager: Any, *, secret_box: SecretBox | None = None) -> None:
        """绑定持久化（启动期调用一次，同步、不做 IO）。

        未注入 store 时按 manager.memory_only / manager.dsn 选内存或 PG；有 PG 就直写表，失败即 503，
        绝不静默退回内存。secret_box 传项目配置服务持有的那个实例：主密钥是部署级单例，不新造。
        """
        self._persistence = manager
        dsn = getattr(manager, "dsn", None)
        memory_only = bool(getattr(manager, "memory_only", False))
        if memory_only or not isinstance(dsn, str) or not dsn:
            dsn, self._pg = None, False
        else:
            self._pg = True
        if not self._store_injected:
            self._store = MemoryPoolStore() if dsn is None else PgPoolStore(dsn)
        if secret_box is not None:
            self._secret_box = secret_box
            self._secret_box_injected = True
        elif not self._secret_box_injected:
            # 生产路径由项目配置服务注入同一个实例；独立构造时在这里按部署形态重新确定来源。
            self._rebind_secret_box(memory_only=dsn is None)

    def _rebind_secret_box(self, *, memory_only: bool) -> None:
        """主密钥来源：与项目密钥同一套（怀境变量 → 内存随机 → 数据目录密钥文件），部署级单例。

        table_empty 看服务商表与迁移备份表（本域是唯一往这两张表里写密文的地方）：表里有密文而
        密钥文件丢失时绝不生成新钥，宁可 503，也不能写出重启后解不开的密钥、让旧密文再也打不开。
        """
        data_dir = resolve_default_data_directory()
        env_value = os.environ.get(SECRET_KEY_ENV)
        self._secret_box.bind(
            lambda: resolve_master_key(
                data_dir=data_dir,
                memory_only=memory_only,
                table_empty=self.secret_table_empty,
                env_value=env_value,
            )
        )

    def set_pending_legacy(self, records: Any) -> None:
        """persistence 恢复旧快照时投递迁移源（ai_gateway._models 的扁平记录）。

        这份记录在迁移被确认完成之前一直留着：启动期或首次访问时搬进池，失败则等下次重试；
        期间网关的 _models 仍是这一份，落盘写回快照的也还是它——回退旧版本时模型池不会是空的。
        """
        with self._lock:
            self._pending_legacy = {
                str(key): dict(value)
                for key, value in dict(records or {}).items()
                if isinstance(value, dict)
            }

    @property
    def pending_legacy_count(self) -> int:
        """还没搬进池的旧快照记录条数（运维只读）。"""
        with self._lock:
            return len(self._pending_legacy)

    @property
    def secret_box(self) -> SecretBox:
        return self._secret_box

    @property
    def postgres(self) -> bool:
        return self._pg

    @property
    def write_lock(self) -> threading.RLock:
        """池上「读改写」的串行化锁（可重入）。

        网关的写路径与池加载都持它（期间有数据库 IO）；事件循环线程上的读路径只对它做非阻塞尝试，
        绝不等待。锁本身不进快照（__getstate__ 只交出空壳状态）。
        """
        return self._lock

    def __getstate__(self) -> dict[str, Any]:
        """网关要能 pickle（它进 L1 快照）：池只交出一份空壳状态。

        事实源是两张表，池本身不承载任何需要随快照走的用户数据；锁、存储句柄与主密钥对象都不可序列化，
        重启后由 lifecycle 重新 bind + bootstrap。
        """
        return {"_pg": bool(self._pg), "_bound": self._persistence is not None}

    def __setstate__(self, state: dict[str, Any]) -> None:
        self.__init__()
        self._pg = bool(dict(state or {}).get("_pg"))

    def reset(self) -> None:
        """清内存态（reset_to_clean_state 用）；PG 表数据不受影响。"""
        with self._lock:
            self._pending_legacy.clear()
        if isinstance(self._store, MemoryPoolStore):
            self._store.reset()

    def status(self) -> dict[str, Any]:
        """只读已缓存的状态（/api/health），不做 IO。"""
        source = self._secret_box.source()
        return {
            "backend": "postgresql" if self._pg else "memory",
            "secretKeySource": source,
            "secretKeyId": self._secret_box.kid if source != "pending" else None,
        }

    async def _io(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """纯存储调用：绑定了 PG 才进工作线程（每次建连是阻塞 IO）。"""
        try:
            if self._pg:
                return await asyncio.to_thread(fn, *args, **kwargs)
            return fn(*args, **kwargs)
        except PoolStoreUnavailable as exc:
            raise ServiceError(
                "model_pool_unavailable", MESSAGES["model_pool_unavailable"], http_status=503
            ) from exc

    # ------------------------------------------------------------------
    # 密文
    # ------------------------------------------------------------------
    def seal_key(self, provider_id: str, api_key: str) -> tuple[str, str]:
        """返回 (密文, 指纹)；空 Key 返回 ("", "")。主密钥不可用抛 503。"""
        text = str(api_key or "")
        if not text:
            return "", ""
        try:
            return self._secret_box.encrypt(text, aad=provider_aad(provider_id)), fingerprint_of(text)
        except SecretKeyUnavailable as exc:
            raise ServiceError(
                "secret_key_unavailable", MESSAGES["secret_key_unavailable"], http_status=503
            ) from exc

    def seal_headers(self, provider_id: str, headers: dict[str, str]) -> str:
        payload = json.dumps({str(k): str(v) for k, v in headers.items()}, ensure_ascii=False, sort_keys=True)
        if payload in ("{}", ""):
            return ""
        try:
            return self._secret_box.encrypt(payload, aad=provider_aad(provider_id))
        except SecretKeyUnavailable as exc:
            raise ServiceError(
                "secret_key_unavailable", MESSAGES["secret_key_unavailable"], http_status=503
            ) from exc

    def open_key(self, row: dict[str, Any]) -> str:
        blob = str(row.get("api_key_enc") or "")
        if not blob:
            return ""
        try:
            return self._secret_box.decrypt(blob, aad=provider_aad(str(row.get("id") or "")))
        except SecretUndecryptable:
            logger.warning("服务商 %s 的密钥无法解密（换过主密钥或密文被改写）", row.get("id"))
            return ""
        except SecretKeyUnavailable:
            logger.warning("服务商 %s 的密钥读取失败：主密钥不可用", row.get("id"))
            return ""

    def open_headers(self, row: dict[str, Any]) -> dict[str, str]:
        blob = str(row.get("custom_headers_enc") or "")
        if not blob:
            return {}
        try:
            raw = self._secret_box.decrypt(blob, aad=provider_aad(str(row.get("id") or "")))
        except (SecretUndecryptable, SecretKeyUnavailable):
            logger.warning("服务商 %s 的自定义请求头读取失败", row.get("id"))
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items() if str(k).strip() and str(v)}

    # ------------------------------------------------------------------
    # 服务商
    # ------------------------------------------------------------------
    def list_provider_rows(self) -> list[dict[str, Any]]:
        return self._store.list_providers()

    def get_provider_row(self, provider_id: str) -> dict[str, Any]:
        pid = str(provider_id or "").strip()
        row = self._store.get_provider(pid) if pid else None
        if row is None:
            raise ServiceError("provider_not_found", MESSAGES["provider_not_found"], http_status=404)
        return row

    def find_provider_row(self, provider_id: str) -> dict[str, Any] | None:
        pid = str(provider_id or "").strip()
        return self._store.get_provider(pid) if pid else None

    def provider_view(self, row: dict[str, Any], *, model_count: int = 0) -> dict[str, Any]:
        """对外的服务商读对象：密钥与请求头只给掩码 / 名称。"""
        api_key = self.open_key(row)
        headers = self.open_headers(row)
        return {
            "id": str(row.get("id") or ""),
            "name": str(row.get("name") or ""),
            "providerKey": str(row.get("provider_key") or ""),
            "protocol": str(row.get("protocol") or ""),
            "baseUrl": str(row.get("base_url") or ""),
            "hasApiKey": bool(row.get("api_key_enc")),
            "apiKeyMasked": mask_key(api_key),
            "customHeaderNames": sorted(headers.keys()),
            "customHeadersMasked": {k: mask_key(v) for k, v in headers.items()},
            "enabled": bool(row.get("enabled", 1)),
            "probeStatus": str(row.get("probe_status") or "never"),
            "probeAt": row.get("probe_at") or None,
            "probeLatencyMs": row.get("probe_latency_ms"),
            "probeMessage": str(row.get("probe_message") or ""),
            "modelCount": int(model_count),
            "sortOrder": int(row.get("sort_order") or 0),
            "createdAt": str(row.get("created_at") or ""),
            "updatedAt": str(row.get("updated_at") or ""),
            "rev": int(row.get("rev") or 0),
        }

    def provider_views(self) -> list[dict[str, Any]]:
        rows = self.list_provider_rows()
        counts: dict[str, int] = {}
        for model in self._store.list_models():
            pid = str(model.get("provider_id") or "")
            counts[pid] = counts.get(pid, 0) + 1
        return [self.provider_view(row, model_count=counts.get(str(row["id"]), 0)) for row in rows]

    def create_provider(
        self,
        fields: dict[str, Any],
        *,
        actor: str = "",
        actor_name: str = "",
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        """新建服务商行；名称非空与协议枚举在 _provider_row 校验，名称唯一（不区分大小写）由唯一索引兜住。"""
        pid = str(provider_id or "").strip() or new_provider_id()
        row = self._provider_row(pid, fields, actor=actor, actor_name=actor_name, now=self._now())
        try:
            return self._store.insert_provider(row)
        except PoolUniqueConflict as exc:
            raise ServiceError(
                "provider_name_conflict", MESSAGES["provider_name_conflict"], http_status=409
            ) from exc

    def update_provider(
        self,
        provider_id: str,
        fields: dict[str, Any],
        *,
        actor: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        """局部更新；api_key 出现即换（空串不清）、clear_api_key 显式清空。

        名称传了就必须非空、协议传了就必须是 PROTOCOLS 里的合法枚举（否则 400，静态文案）：
        校验落笔前做完，任何一条不过都不写这一行。
        """
        row = self.get_provider_row(provider_id)
        pid = str(row["id"])
        changes: dict[str, Any] = {}
        if "name" in fields:
            changes["name"] = normalize_provider_name(fields.get("name"))
        if "provider_key" in fields:
            changes["provider_key"] = str(fields.get("provider_key") or "custom").strip() or "custom"
        if "protocol" in fields:
            changes["protocol"] = normalize_protocol(fields.get("protocol") or "openai-completions")
        if "base_url" in fields:
            changes["base_url"] = normalize_base_url(str(fields.get("base_url") or ""))
        if "enabled" in fields:
            changes["enabled"] = 1 if fields.get("enabled") else 0
        if "sort_order" in fields:
            changes["sort_order"] = int(fields.get("sort_order") or 0)
        api_key = str(fields.get("api_key") or "")
        if api_key:
            changes["api_key_enc"], changes["key_fingerprint"] = self.seal_key(pid, api_key)
        elif fields.get("clear_api_key"):
            changes["api_key_enc"], changes["key_fingerprint"] = "", ""
        if "custom_headers" in fields:
            raw_headers = fields.get("custom_headers")
            headers = (
                {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
            )
            changes["custom_headers_enc"] = self.seal_headers(pid, headers)
        if not changes:
            return row
        changes["updated_by"] = actor
        changes["updated_by_name"] = actor_name
        changes["updated_at"] = self._now()
        try:
            updated = self._store.update_provider(pid, changes)
        except PoolUniqueConflict as exc:
            raise ServiceError(
                "provider_name_conflict", MESSAGES["provider_name_conflict"], http_status=409
            ) from exc
        if updated is None:
            raise ServiceError("provider_not_found", MESSAGES["provider_not_found"], http_status=404)
        return updated

    def _provider_row(
        self,
        pid: str,
        fields: dict[str, Any],
        *,
        actor: str,
        actor_name: str,
        now: str,
    ) -> dict[str, Any]:
        """服务商字段 → 完整行（密钥 / 请求头在此加密）；不落库，写接口与存量迁移共用。"""
        row = {
            "id": pid,
            "name": normalize_provider_name(fields.get("name")),
            "provider_key": str(fields.get("provider_key") or "custom").strip() or "custom",
            "protocol": normalize_protocol(fields.get("protocol") or "openai-completions"),
            "base_url": normalize_base_url(str(fields.get("base_url") or "")),
            "api_key_enc": "",
            "key_fingerprint": "",
            "custom_headers_enc": "",
            "enabled": 1 if fields.get("enabled", True) else 0,
            "probe_status": "never",
            "probe_at": None,
            "probe_latency_ms": -1,
            "probe_message": "",
            "sort_order": int(fields.get("sort_order") or 0),
            "created_by": actor,
            "created_by_name": actor_name,
            "created_at": now,
            "updated_by": actor,
            "updated_by_name": actor_name,
            "updated_at": now,
            "rev": 0,
        }
        api_key = str(fields.get("api_key") or "")
        if api_key:
            row["api_key_enc"], row["key_fingerprint"] = self.seal_key(pid, api_key)
        headers = fields.get("custom_headers")
        if isinstance(headers, dict) and headers:
            row["custom_headers_enc"] = self.seal_headers(pid, {str(k): str(v) for k, v in headers.items()})
        return row

    def record_probe(
        self,
        provider_id: str,
        *,
        ok: bool,
        latency_ms: int,
        message: str,
        actor: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        """记一次服务商级探测结果；message 只放静态文案或上游状态码摘要（由网关裁剪）。"""
        row = self.get_provider_row(provider_id)
        changes = {
            "probe_status": "ok" if ok else "error",
            "probe_at": self._now(),
            "probe_latency_ms": int(latency_ms) if ok else -1,
            "probe_message": str(message or "")[:300],
            "updated_by": actor,
            "updated_by_name": actor_name,
            "updated_at": self._now(),
        }
        updated = self._store.update_provider(str(row["id"]), changes)
        return updated if updated is not None else row

    def delete_provider(self, provider_id: str) -> dict[str, Any]:
        """删除服务商并级联删除其下全部模型（不可恢复；调用方持写锁）。

        每个模型与「删单个模型」（delete_model_row）同一引用口径：清掉其它模型指向它们的
        备用模型引用（本服务商内部互相指向的行随删除消失，不必清理）；默认模型的提升与
        用量统计清理在网关门面的同一写锁内完成（facade._delete_provider_in_pool）。
        模块路由不清理：路由点名已删模型时按 resolve_module_model 既有口径回落默认模型。
        """
        row = self.get_provider_row(provider_id)
        pid = str(row["id"])
        models = self._store.list_models()
        owned = [m for m in models if str(m.get("provider_id") or "") == pid]
        owned_ids = {str(m["id"]) for m in owned}
        # 悬空备用引用的清理目标（其它服务商模型里指向待删集合的行）：不再逐行先清——
        # 连同模型删除与服务商删除一起交给 store 的级联事务（KV3sQFeu）：任一步失败整批
        # 回滚，绝不留下「删了一半模型、服务商还在」的中间态；重试看到的是删除前的完整
        # 状态。清理行在事务里同时清引用并 rev+1，与 update_model 语义一致。
        clear_fallback_ids = [
            str(other["id"])
            for other in models
            if str(other.get("id") or "") not in owned_ids
            and str(other.get("fallback_model_id") or "") in owned_ids
        ]
        try:
            deleted = self._store.delete_provider_cascade(
                pid,
                owned_model_ids=sorted(owned_ids),
                clear_fallback_model_ids=clear_fallback_ids,
                cleared_at=self._now(),
            )
        except PoolStoreUnavailable:
            raise
        return {
            "deleted": pid,
            "name": str(row.get("name") or ""),
            "ok": bool(deleted),
            # 网关门面按这份清单清用量统计 / 提升默认模型；modelsRemoved 给前端提示删除规模。
            "removedModels": [
                {
                    "id": str(m["id"]),
                    "name": str(m.get("name") or m["id"]),
                    "modelType": str(m.get("model_type") or "chat"),
                    "modelId": str(m.get("model_id") or ""),
                    "wasDefault": bool(int(m.get("is_default") or 0)),
                }
                for m in owned
            ],
            "modelsRemoved": len(owned),
        }

    # ------------------------------------------------------------------
    # 模型
    # ------------------------------------------------------------------
    def list_model_rows(self) -> list[dict[str, Any]]:
        return self._store.list_models()

    def find_model_row(self, model_id: str) -> dict[str, Any] | None:
        mid = str(model_id or "").strip()
        return self._store.get_model(mid) if mid else None

    def get_model_row(self, model_id: str) -> dict[str, Any]:
        row = self.find_model_row(model_id)
        if row is None:
            raise ServiceError("model_not_found", MESSAGES["model_not_found"], http_status=404)
        return row

    def create_model(
        self,
        fields: dict[str, Any],
        *,
        actor: str = "",
        actor_name: str = "",
        model_id: str | None = None,
    ) -> dict[str, Any]:
        """插入模型行；provider_id 必须已存在，「服务商 × 上游模型 ID」唯一先在这里显式判。"""
        mid = str(model_id or "").strip() or new_model_id()
        provider_id = str(fields.get("provider_id") or "").strip()
        if provider_id:
            self.get_provider_row(provider_id)
        self._reject_upstream_conflict(mid, provider_id=provider_id, upstream=fields.get("model_id"))
        row = self._model_row(
            mid,
            {**fields, "sort_order": self._next_sort_order(fields.get("sort_order"))},
            actor=actor,
            actor_name=actor_name,
            now=self._now(),
        )
        try:
            return self._store.insert_model(row)
        except PoolUniqueConflict as exc:
            raise _model_conflict_error(exc) from exc

    def _reject_upstream_conflict(self, model_id: str, *, provider_id: Any, upstream: Any) -> None:
        """模型的唯一性按「服务商 × 上游模型 ID」判（WHTEST-1242）。

        同一个模型 ID 挂在不同服务商下是不同的模型（各用各的协议 / 地址 / 密钥），必须允许并存；
        只有同一服务商下重复的模型 ID 才算重复。模型名称只是展示名，不参与唯一性。
        上游 ID 为空的行无法按它判重，不参与。
        """
        key = str(upstream or "").strip().lower()
        if not key:
            return
        pid = str(provider_id or "").strip()
        for other in self._store.list_models():
            if str(other.get("id") or "") == str(model_id):
                continue
            if str(other.get("provider_id") or "") != pid:
                continue
            if str(other.get("model_id") or "").strip().lower() == key:
                raise ServiceError(
                    "model_upstream_conflict", MESSAGES["model_upstream_conflict"], http_status=409
                )

    def _model_row(
        self,
        mid: str,
        fields: dict[str, Any],
        *,
        actor: str,
        actor_name: str,
        now: str,
    ) -> dict[str, Any]:
        """模型字段 → 完整行；不落库，写接口与存量迁移共用（sort_order 由调用方定好）。"""
        fallback = str(fields.get("fallback_model_id") or "").strip() or None
        if fallback and fallback == mid:
            fallback = None
        return {
            "id": mid,
            "provider_id": str(fields.get("provider_id") or "").strip(),
            "name": str(fields.get("name") or "").strip() or mid,
            "model_id": str(fields.get("model_id") or "").strip(),
            "model_type": str(fields.get("model_type") or "chat").strip(),
            "context_window": str(fields.get("context_window") or "128K").strip(),
            "max_output": int(fields.get("max_output") or 8192),
            "reasoning_levels_json": json.dumps(list(fields.get("reasoning_levels") or []), ensure_ascii=False),
            "default_reasoning_level": str(fields.get("default_reasoning_level") or ""),
            "level_mapping_json": json.dumps(
                {str(k): str(v) for k, v in (fields.get("level_mapping") or {}).items()},
                ensure_ascii=False,
                sort_keys=True,
            ),
            "supports_vision": 1 if fields.get("supports_vision") else 0,
            "supports_tools": 1 if fields.get("supports_tools", True) else 0,
            "temperature": float(fields.get("temperature", 0.3)),
            "top_p": float(fields.get("top_p", 0.95)),
            "max_iters": fields.get("max_iters"),
            "timeout": int(fields.get("timeout") or 300),
            "concurrency": int(fields.get("concurrency") or 8),
            "stream": 1 if fields.get("stream", True) else 0,
            "fallback_model_id": fallback,
            "system_prompt": str(fields.get("system_prompt") or ""),
            "enabled": 1 if fields.get("enabled", True) else 0,
            "is_default": 1 if fields.get("is_default") else 0,
            "sort_order": int(fields.get("sort_order") or 0),
            "created_by": actor,
            "created_by_name": actor_name,
            "created_at": now,
            "updated_by": actor,
            "updated_by_name": actor_name,
            "updated_at": now,
            "rev": 0,
        }

    def _next_sort_order(self, wanted: Any) -> int:
        """排序值缺省时取「当前最大 + 1」：列表按创建顺序稳定，与旧的 dict 插入序一致。"""
        if wanted is not None:
            return int(wanted)
        rows = self._store.list_models()
        return max((int(row.get("sort_order") or 0) for row in rows), default=0) + 1

    def update_model(
        self,
        model_id: str,
        fields: dict[str, Any],
        *,
        actor: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        row = self.get_model_row(model_id)
        mid = str(row["id"])
        changes: dict[str, Any] = {}
        if "provider_id" in fields:
            provider_id = str(fields.get("provider_id") or "").strip()
            if provider_id:
                self.get_provider_row(provider_id)
            changes["provider_id"] = provider_id
        if "name" in fields:
            changes["name"] = str(fields.get("name") or "").strip() or mid
        if "model_id" in fields:
            changes["model_id"] = str(fields.get("model_id") or "").strip()
        if "model_type" in fields:
            changes["model_type"] = str(fields.get("model_type") or "chat").strip()
        if "context_window" in fields:
            changes["context_window"] = str(fields.get("context_window") or "128K").strip()
        if "max_output" in fields:
            changes["max_output"] = int(fields.get("max_output") or 8192)
        if "reasoning_levels" in fields:
            changes["reasoning_levels_json"] = json.dumps(
                list(fields.get("reasoning_levels") or []), ensure_ascii=False
            )
        if "default_reasoning_level" in fields:
            changes["default_reasoning_level"] = str(fields.get("default_reasoning_level") or "")
        if "level_mapping" in fields:
            changes["level_mapping_json"] = json.dumps(
                {str(k): str(v) for k, v in (fields.get("level_mapping") or {}).items()},
                ensure_ascii=False,
                sort_keys=True,
            )
        if "supports_vision" in fields:
            changes["supports_vision"] = 1 if fields.get("supports_vision") else 0
        if "supports_tools" in fields:
            changes["supports_tools"] = 1 if fields.get("supports_tools") else 0
        if "temperature" in fields:
            changes["temperature"] = float(fields.get("temperature", 0.3))
        if "top_p" in fields:
            changes["top_p"] = float(fields.get("top_p", 0.95))
        if "max_iters" in fields:
            changes["max_iters"] = fields.get("max_iters")
        if "timeout" in fields:
            changes["timeout"] = int(fields.get("timeout") or 300)
        if "concurrency" in fields:
            changes["concurrency"] = int(fields.get("concurrency") or 8)
        if "stream" in fields:
            changes["stream"] = 1 if fields.get("stream", True) else 0
        if "fallback_model_id" in fields:
            fallback = str(fields.get("fallback_model_id") or "").strip() or None
            changes["fallback_model_id"] = None if fallback == mid else fallback
        if "system_prompt" in fields:
            changes["system_prompt"] = str(fields.get("system_prompt") or "")
        if "enabled" in fields:
            changes["enabled"] = 1 if fields.get("enabled", True) else 0
        if "is_default" in fields:
            changes["is_default"] = 1 if fields.get("is_default") else 0
        if "sort_order" in fields:
            changes["sort_order"] = int(fields.get("sort_order") or 0)
        if not changes:
            return row
        # 换服务商或改上游模型 ID 时按改后的「服务商 × 上游模型 ID」重新判重（同一服务商下重复才算重复）。
        if "provider_id" in changes or "model_id" in changes:
            self._reject_upstream_conflict(
                mid,
                provider_id=changes.get("provider_id", row.get("provider_id")),
                upstream=changes.get("model_id", row.get("model_id")),
            )
        changes["updated_by"] = actor
        changes["updated_by_name"] = actor_name
        changes["updated_at"] = self._now()
        try:
            updated = self._store.update_model(mid, changes)
        except PoolUniqueConflict as exc:
            raise _model_conflict_error(exc) from exc
        if updated is None:
            raise ServiceError("model_not_found", MESSAGES["model_not_found"], http_status=404)
        return updated

    def delete_model_row(self, model_id: str) -> dict[str, Any]:
        """删除模型行，并清掉指向它的备用模型引用（与旧 delete_model 同口径）。"""
        row = self.get_model_row(model_id)
        mid = str(row["id"])
        for other in self._store.list_models():
            if other["id"] == mid:
                continue
            if str(other.get("fallback_model_id") or "") == mid:
                try:
                    self._store.update_model(
                        str(other["id"]), {"fallback_model_id": None, "updated_at": self._now()}
                    )
                except PoolStoreUnavailable:
                    raise
                except Exception as exc:  # noqa: BLE001 - 悬空引用清理失败不该阻断删除本身
                    logger.warning("清理模型 %s 的备用模型引用失败：%s", other["id"], _short(exc))
        self._store.delete_model(mid)
        return row

    def set_default_model(self, model_id: str, *, model_type: str) -> None:
        """同类型默认唯一：先把同类其它行清掉，再设这一行（调用方持锁）。"""
        for row in self._store.list_models():
            if str(row.get("model_type") or "chat") != model_type:
                continue
            want = 1 if str(row["id"]) == str(model_id) else 0
            if int(row.get("is_default") or 0) != want:
                self._store.update_model(str(row["id"]), {"is_default": want})

    def clear_default(self, model_type: str) -> None:
        for row in self._store.list_models():
            if str(row.get("model_type") or "chat") == model_type and int(row.get("is_default") or 0):
                self._store.update_model(str(row["id"]), {"is_default": 0})

    # ------------------------------------------------------------------
    # 行 → 运行期扁平记录
    # ------------------------------------------------------------------
    @staticmethod
    def _json_list(raw: Any) -> list[str]:
        try:
            parsed = json.loads(str(raw or "[]"))
        except ValueError:
            return []
        return [str(item) for item in parsed] if isinstance(parsed, list) else []

    @staticmethod
    def _json_map(raw: Any) -> dict[str, str]:
        try:
            parsed = json.loads(str(raw or "{}"))
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {str(k): str(v) for k, v in parsed.items() if str(k).strip() and str(v).strip()}

    def model_fields(self, row: dict[str, Any]) -> dict[str, Any]:
        """模型行的表列 → 领域字段（不含服务商提供的连接信息）。"""
        return {
            "id": str(row.get("id") or ""),
            "provider_id": str(row.get("provider_id") or ""),
            "name": str(row.get("name") or ""),
            "model_id": str(row.get("model_id") or ""),
            "model_type": str(row.get("model_type") or "chat"),
            "context_window": str(row.get("context_window") or "128K"),
            "max_output": int(row.get("max_output") or 0),
            "reasoning_levels": self._json_list(row.get("reasoning_levels_json")),
            "default_reasoning_level": str(row.get("default_reasoning_level") or ""),
            "level_mapping": self._json_map(row.get("level_mapping_json")),
            "supports_vision": bool(row.get("supports_vision")),
            "supports_tools": bool(row.get("supports_tools", 1)),
            "temperature": float(row.get("temperature") or 0.0),
            "top_p": float(row.get("top_p") or 0.0),
            "max_iters": row.get("max_iters"),
            "timeout": int(row.get("timeout") or 0),
            "concurrency": int(row.get("concurrency") or 0),
            "stream": bool(row.get("stream", 1)),
            "fallback_model_id": str(row.get("fallback_model_id") or ""),
            "system_prompt": str(row.get("system_prompt") or ""),
            "enabled": bool(row.get("enabled", 1)),
            "is_default": bool(row.get("is_default")),
            "sort_order": int(row.get("sort_order") or 0),
            "created_at": str(row.get("created_at") or ""),
            "updated_at": str(row.get("updated_at") or ""),
            "rev": int(row.get("rev") or 0),
        }

    def compose(self, model_row: dict[str, Any], provider_row: dict[str, Any] | None) -> dict[str, Any]:
        """模型行 + 服务商行 → 运行期扁平记录（键集与旧 save_model 的记录一致）。"""
        fields = self.model_fields(model_row)
        enabled = fields["enabled"] and bool((provider_row or {}).get("enabled", 1))
        return {
            "id": fields["id"],
            "name": fields["name"],
            "provider": str((provider_row or {}).get("provider_key") or ""),
            "vendor": str((provider_row or {}).get("protocol") or ""),
            "modelId": fields["model_id"],
            "modelType": fields["model_type"],
            "baseUrl": str((provider_row or {}).get("base_url") or ""),
            "apiKey": self.open_key(provider_row) if provider_row else "",
            "contextWindow": fields["context_window"],
            "enabled": enabled,
            "isDefault": fields["is_default"],
            "reasoningLevels": fields["reasoning_levels"],
            "defaultReasoningLevel": fields["default_reasoning_level"] or None,
            "levelMapping": fields["level_mapping"],
            "temperature": fields["temperature"],
            "topP": fields["top_p"],
            "maxOutput": fields["max_output"],
            "timeout": fields["timeout"],
            "_legacyTimeoutUpgraded": True,
            "concurrency": fields["concurrency"],
            "maxIters": fields["max_iters"],
            "stream": fields["stream"],
            "fallbackEnabled": bool(fields["fallback_model_id"]),
            "fallbackModel": fields["fallback_model_id"] or None,
            "systemPrompt": fields["system_prompt"],
            "supportsVision": fields["supports_vision"],
            "supportsTools": fields["supports_tools"],
            "customHeaders": self.open_headers(provider_row) if provider_row else {},
            "providerId": str((provider_row or {}).get("id") or fields["provider_id"]),
            "providerName": str((provider_row or {}).get("name") or ""),
            "providerEnabled": bool((provider_row or {}).get("enabled", 1)),
            "scope": "platform",
        }

    def runtime_records(self) -> dict[str, dict[str, Any]]:
        """全部模型的扁平记录（含明文 Key，只在进程内用；绝不直接进响应）。"""
        providers = {str(row["id"]): row for row in self._store.list_providers()}
        out: dict[str, dict[str, Any]] = {}
        for row in self._store.list_models():
            provider = providers.get(str(row.get("provider_id") or ""))
            record = self.compose(row, provider)
            out[str(row["id"])] = record
        return out

    def flat_record(self, model_id: str) -> dict[str, Any] | None:
        row = self.find_model_row(model_id)
        if row is None:
            return None
        provider = self.find_provider_row(str(row.get("provider_id") or ""))
        return self.compose(row, provider)

    # ------------------------------------------------------------------
    # 服务商归属（旧写接口的兼容期）
    # ------------------------------------------------------------------
    def resolve_provider_for_legacy(
        self,
        *,
        vendor: str,
        base_url: str,
        provider_key: str,
        api_key: str,
        custom_headers: dict[str, str] | None = None,
        actor: str = "",
        actor_name: str = "",
    ) -> dict[str, Any]:
        """旧写接口（不带 providerId）按 vendor + 规范化 Base URL 找服务商。

        vendor 先归一成合法协议（预设键 deepseek / qwen … 不是协议，按 Base URL 推断），匹配与新建都只用
        合法协议：protocol 列里绝不出现旧 vendor 字符串。唯一命中即挂上；没有就按预设键自动建一个并带走
        Key / 请求头；多个且 Key 指纹都不匹配 → 400 provider_ambiguous（绝不猜）。
        """
        wanted_protocol = infer_protocol(vendor, base_url)
        wanted_url = normalize_base_url(base_url)
        rows = [
            row
            for row in self._store.list_providers()
            if str(row.get("protocol") or "").strip().lower() == wanted_protocol
            and normalize_base_url(str(row.get("base_url") or "")) == wanted_url
        ]
        if len(rows) == 1:
            return self._adopt_legacy_credentials(rows[0], api_key, custom_headers)
        fingerprint = fingerprint_of(api_key)
        if rows and fingerprint:
            same_key = [row for row in rows if str(row.get("key_fingerprint") or "") == fingerprint]
            if len(same_key) == 1:
                return self._adopt_legacy_credentials(same_key[0], api_key, custom_headers)
        if rows:
            raise ServiceError(
                "provider_ambiguous",
                MESSAGES["provider_ambiguous"],
                data={"candidates": [str(row["id"]) for row in rows]},
                http_status=400,
            )
        name = self._unique_provider_name(str(provider_key or "custom"))
        return self.create_provider(
            {
                "name": name,
                "provider_key": str(provider_key or "custom"),
                "protocol": wanted_protocol,
                "base_url": wanted_url,
                "api_key": api_key,
                "custom_headers": custom_headers or {},
            },
            actor=actor,
            actor_name=actor_name,
        )

    def _adopt_legacy_credentials(
        self,
        row: dict[str, Any],
        api_key: str,
        custom_headers: dict[str, str] | None,
    ) -> dict[str, Any]:
        """旧写接口命中已有服务商时，把这次的 Key / 请求头补上去（旧语义是每条记录各带一份）。

        - 请求头是全服务商共享的，旧写接口只有「明确的非空集合」才整包替换；没提（None）、空对象、
          过滤后为空都不动服务商已存的那份——旧语义里「空 = 本记录无头」，放到服务商上会一次清掉
          全部模型的网关鉴权头（WHTEST-1219）。要清空请走服务商接口。
        - 密钥：服务商还没有密钥时才补，已有密钥绝不被旧写接口悄悄换掉。
        """
        changes: dict[str, Any] = {}
        wanted = {str(k): str(v) for k, v in (custom_headers or {}).items() if str(k).strip() and str(v)}
        if wanted and wanted != self.open_headers(row):
            changes["custom_headers"] = wanted
        key = str(api_key or "")
        if key and not str(row.get("api_key_enc") or ""):
            changes["api_key"] = key
        if not changes:
            return row
        return self.update_provider(str(row["id"]), changes)

    def _unique_provider_name(self, base: str) -> str:
        """名称唯一（不区分大小写）：重名追加「· 主机名」与序号。"""
        used = {str(row.get("name") or "").lower() for row in self._store.list_providers()}
        candidate = str(base or "custom").strip() or "custom"
        if candidate.lower() not in used:
            return candidate
        index = 2
        while True:
            candidate = f"{base} · {index}"
            if candidate.lower() not in used:
                return candidate
            index += 1

    def normalize_provider_protocols(self, *, outage_is_fatal: bool = False) -> int:
        """把 protocol 列里的非枚举值归一成合法协议（修复前旧写接口按 vendor 建出的行），返回改过的行数。

        按「原值优先、否则按 Base URL 推断」取协议，与存量迁移同一口径；幂等，池加载时调用。
        存储这一次没完成只告警、不阻断加载（下次加载再试），期间这些行照常可读可用。
        `outage_is_fatal`：连服务商表都读不出来时原样上抛——池本来就加载不了，不多做后面的无效查询。
        """
        try:
            rows = self._store.list_providers()
        except PoolStoreUnavailable:
            if outage_is_fatal:
                raise
            logger.warning("服务商协议归一未完成（读不到服务商表），下次加载模型池时重试")
            return 0
        changed = 0
        try:
            for row in rows:
                raw = str(row.get("protocol") or "")
                fixed = infer_protocol(raw, str(row.get("base_url") or ""))
                # 合法枚举原样保留；大小写 / 首尾空白变体与非枚举值一并归一。
                if raw == fixed:
                    continue
                self._store.update_provider(str(row["id"]), {"protocol": fixed})
                changed += 1
        except PoolStoreUnavailable as exc:
            logger.warning("服务商协议归一未完成，下次加载模型池时重试：%s", _short(exc))
            return changed
        if changed:
            logger.warning(
                "已把 %d 个服务商的非法协议值归一成合法枚举（core_ai_providers.protocol）", changed
            )
        return changed

    # ------------------------------------------------------------------
    # 批量添加 / 存量迁移 / 密钥表空判定
    # ------------------------------------------------------------------
    def add_models(
        self,
        provider_id: str,
        model_ids: list[str],
        *,
        defaults: dict[str, Any] | None = None,
        actor: str = "",
        actor_name: str = "",
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        """按上游模型 ID 批量建模型行；单条冲突只跳过并记原因，不影响其余条目。

        去重只按「服务商 × 上游模型 ID」判（WHTEST-1242）：本服务商下已有同一个上游 ID（含本次请求里
        重复勾选的）才跳过，别的服务商下的同名 / 同模型 ID 是另一条模型，照常创建。
        只有冲突类错误可以变成「跳过」；其余 ServiceError（存储不可用等）原样上抛，不被批量结果吞掉。
        """
        provider = self.get_provider_row(provider_id)
        preset = _preset_fields(defaults)
        existing = {
            str(row.get("model_id") or "").strip().lower()
            for row in self._store.list_models()
            if str(row.get("provider_id") or "") == str(provider["id"])
        }
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for raw in model_ids:
            upstream = str(raw or "").strip()
            if not upstream:
                continue
            if upstream.lower() in existing:
                skipped.append({"modelId": upstream, "reason": "model_upstream_conflict"})
                continue
            existing.add(upstream.lower())
            fields = {
                "provider_id": str(provider["id"]),
                "name": upstream,
                "model_id": upstream,
                "model_type": str(preset.get("model_type") or "chat"),
                "context_window": str(preset.get("context_window") or "128K"),
                "max_output": int(preset.get("max_output") or 8192),
                "reasoning_levels": list(preset.get("reasoning_levels") or []),
                "default_reasoning_level": str(preset.get("default_reasoning_level") or ""),
                "supports_vision": bool(preset.get("supports_vision")),
                "supports_tools": bool(preset.get("supports_tools", True)),
            }
            try:
                row = self.create_model(fields, actor=actor, actor_name=actor_name)
            except ServiceError as exc:
                if exc.code not in _BATCH_CONFLICT_CODES:
                    raise
                skipped.append({"modelId": upstream, "reason": str(exc.code)})
                continue
            created.append(self.compose(row, provider))
        return created, skipped

    def list_migrations(self) -> list[dict[str, Any]]:
        """迁移标记行（CLI / 运维只读）。"""
        return self._store.list_migrations()

    def list_backups(self) -> list[dict[str, Any]]:
        """迁移备份行的元数据（运维只读）：不回 payload。

        备份里是旧快照的明文 Key 与请求头，明文只在 get_backup 里解密给回滚路径；
        `sealed` 为 false 的是修复前落库的明文行（主密钥不可用时没能就地换掉，见 reseal_plaintext_backups）。
        """
        return [
            {
                "id": str(row.get("id") or ""),
                "provider_count": int(row.get("provider_count") or 0),
                "model_count": int(row.get("model_count") or 0),
                "note": str(row.get("note") or ""),
                "created_by": str(row.get("created_by") or ""),
                "created_at": str(row.get("created_at") or ""),
                "sealed": bool(str(row.get("payload_enc") or "")),
            }
            for row in self._store.list_backups()
        ]

    def get_backup(self, backup_id: str) -> dict[str, Any] | None:
        """备份行 + 解密后的 payload_json（旧快照明文，含 Key 与请求头）。

        只供 `wharttest model-pool rollback` 还原 _models 快照：明文绝不进日志、接口或任何回显。
        解不开 → 409 secret_undecryptable、主密钥不可用 → 503 secret_key_unavailable（都是静态文案）。
        """
        row = self._store.get_backup(str(backup_id or "").strip())
        if row is None:
            return None
        opened = dict(row)
        opened.pop("payload_enc", None)
        opened["payload_json"] = self._backup_payload_json(row)
        return opened

    def _backup_payload_json(self, row: dict[str, Any]) -> str:
        """备份行里保存的旧快照 JSON：密文行解密；修复前落库的明文行原样读（下次池加载时就地换成密文）。"""
        sealed = str(row.get("payload_enc") or "")
        if not sealed:
            return str(row.get("payload_json") or "{}")
        try:
            return self._secret_box.decrypt(sealed, aad=backup_aad(str(row.get("id") or "")))
        except SecretUndecryptable as exc:
            raise ServiceError(
                "secret_undecryptable", MESSAGES["backup_undecryptable"], http_status=409
            ) from exc
        except SecretKeyUnavailable as exc:
            raise ServiceError(
                "secret_key_unavailable", MESSAGES["secret_key_unavailable"], http_status=503
            ) from exc

    def _seal_backup(self, backup_id: str, payload_json: str) -> str:
        try:
            return self._secret_box.encrypt(payload_json, aad=backup_aad(backup_id))
        except SecretKeyUnavailable as exc:
            raise ServiceError(
                "secret_key_unavailable", MESSAGES["secret_key_unavailable"], http_status=503
            ) from exc

    def reseal_plaintext_backups(self) -> int:
        """把修复前落库的明文备份行就地换成密文（payload_json 换成封存标记、密文进 payload_enc），返回换掉的行数。

        幂等：已是密文的行不动。池加载时调用；主密钥不可用或存储这一次没完成只告警、不阻断加载
        （下次加载再试，期间这些行照常可经 get_backup 读到，回滚路径不受影响）。
        """
        resealed = 0
        try:
            for row in self._store.list_backups():
                if str(row.get("payload_enc") or ""):
                    continue
                text = str(row.get("payload_json") or "")
                if text.strip() in ("", "{}"):
                    continue
                backup_id = str(row.get("id") or "")
                sealed = self._seal_backup(backup_id, text)
                if self._store.seal_backup(backup_id, sealed=sealed, plaintext=text):
                    resealed += 1
        # 只可能是主密钥不可用（_seal_backup → 503）或存储这一次没完成：都不该拖垮池加载。
        except (ServiceError, PoolStoreUnavailable) as exc:
            logger.warning("明文迁移备份未能换成密文，下次加载模型池时重试：%s", _short(exc))
        if resealed:
            logger.warning(
                "已把 %d 行明文迁移备份换成密文（core_ai_pool_migration_backups.payload_enc）", resealed
            )
        return resealed

    def migration_state(self) -> dict[str, Any]:
        """迁移闸门所需的最小事实：是否已有完成行、两张表的当前行数。"""
        done = [row for row in self._store.list_migrations() if str(row.get("status") or "") == "done"]
        return {
            "done": bool(done),
            "providers": len(self._store.list_providers()),
            "models": len(self._store.list_models()),
        }

    def load_runtime_records(
        self, *, actor: str = "system"
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
        """「把待迁移的旧快照搬进池 → 读出运行期扁平记录」，整段在池锁内完成。

        返回（全部模型的扁平记录, 本次迁移摘要）；没有待迁移源时摘要为 None。
        迁移失败原样上抛，待迁移源留着下次重试。池早已迁移过、而这份快照又和池对不上时
        （回退旧版本后改过 / 落盘滞后）以池为准，但把这份快照另存一条备份再告警，见
        _preserve_drifted_snapshot。

        每次加载顺手做两件幂等的就地修正（失败只告警、不阻断加载）：服务商协议列里的历史非枚举值
        归一（normalize_provider_protocols）、修复前落库的明文迁移备份换成密文（reseal_plaintext_backups）。
        """
        with self._lock:
            if not self._pending_legacy:
                # 存储不可用时这一次读原样上抛：走与没有这两件修正时完全相同的失败路径（一次失败的查询）。
                self.normalize_provider_protocols(outage_is_fatal=True)
                self.reseal_plaintext_backups()
                return self.runtime_records(), None
            pending = dict(self._pending_legacy)
            migration = self.migrate_legacy(pending, actor=actor)
            records = self.runtime_records()
            if migration.get("reason") == "already_migrated":
                self._preserve_drifted_snapshot(pending, records, actor=actor)
            self._pending_legacy.clear()
            if self.normalize_provider_protocols():
                # 协议列改过：交给运行期的投影按归一后的协议给 vendor，不等下一次写或重启。
                records = self.runtime_records()
            self.reseal_plaintext_backups()
            return records, migration

    def _preserve_drifted_snapshot(
        self,
        snapshot: dict[str, dict[str, Any]],
        current: dict[str, dict[str, Any]],
        *,
        actor: str,
    ) -> None:
        """池已迁移、快照里的模型记录却与池不一致：不覆盖池，另存一份备份并告警。

        与迁移前的备份逐字相同属正常（迁移完成后还没落过盘）；其余情况说明这份快照带着
        旧版本里的改动（回退后新建 / 修改过模型）或是滞后的落盘，不能悄悄丢——池是事实源，
        快照留档在 core_ai_pool_migration_backups，需要时可人工找回。备份 id 由内容摘要决定，
        同一份快照不会重复留档。
        """
        from .migration import backup_id_for, snapshot_digest

        if snapshot == current:
            return
        digest = snapshot_digest(snapshot)
        # 备份 id 就是内容摘要：同一份漂移快照只留档一次（不必解密逐行比对，明文不出库）。
        wanted_id = backup_id_for(digest)
        if any(str(row.get("id") or "") == wanted_id for row in self._store.list_backups()):
            return
        added = sorted(set(snapshot) - set(current))
        removed = sorted(set(current) - set(snapshot))
        changed = sorted(key for key in set(snapshot) & set(current) if snapshot[key] != current[key])
        backup_id = self._write_verified_backup(
            snapshot, note="model pool snapshot drift", actor=actor, digest=digest
        )
        logger.warning(
            "快照里的模型记录与模型池不一致：已按模型池运行，这份快照另存为备份 %s"
            "（快照多出 %d 条、池内多出 %d 条、内容不同 %d 条；回退旧版本后改过模型请核对）",
            backup_id,
            len(added),
            len(removed),
            len(changed),
        )

    def _write_verified_backup(
        self,
        payload: dict[str, dict[str, Any]],
        *,
        note: str,
        actor: str,
        digest: str | None = None,
    ) -> str:
        """备份先行且校验：写入后回读，摘要对不上就当备份失败（不继续迁移）。"""
        from .migration import backup_id_for, snapshot_digest, snapshot_digest_of_json

        wanted = digest or snapshot_digest(payload)
        backup_id = backup_id_for(wanted)
        # 与服务商表同一套密文纪律（WHTEST-1220）：旧快照里有明文 Key 与请求头，落库的只有 SecretBox
        # 密文（AAD 绑备份 id），payload_json 列不再写明文（只留非 JSON 的封存标记，旧版本读到即报错、
        # 不会把空对象当备份还原）；回滚路径经 get_backup 解密还原。
        self._store.insert_backup(
            {
                "id": backup_id,
                "payload_json": SEALED_BACKUP_MARKER,
                "payload_enc": self._seal_backup(backup_id, json.dumps(payload, ensure_ascii=False)),
                "provider_count": 0,
                "model_count": len(payload),
                "note": note,
                "created_by": actor,
                "created_at": self._now(),
            }
        )
        stored = self._store.get_backup(backup_id)
        stored_digest = snapshot_digest_of_json(self._backup_payload_json(stored)) if stored else None
        if stored_digest != wanted:
            raise PoolStoreUnavailable("迁移前备份回读校验不一致，已中止（未写入任何模型行）")
        return backup_id

    def _match_provider_row(
        self,
        rows: list[dict[str, Any]],
        protocol: str,
        base_url: str,
        api_key: str,
        headers: dict[str, str],
    ) -> dict[str, Any] | None:
        """池里是否已有同一连接信息的服务商（协议 + 规范化 Base URL + 同一把 Key + 同一组请求头）。"""
        fingerprint = fingerprint_of(api_key)
        for row in rows:
            if str(row.get("protocol") or "").strip().lower() != protocol.strip().lower():
                continue
            if normalize_base_url(str(row.get("base_url") or "")) != base_url:
                continue
            if str(row.get("key_fingerprint") or "") != fingerprint:
                continue
            if self.open_headers(row) != headers:
                continue
            return row
        return None

    def migrate_legacy(
        self,
        records: Any,
        *,
        actor: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """旧快照 _models → 两张表的行：先整包备份并回读校验，再一个事务写完服务商、模型与完成标记。

        幂等（可重复执行、中断后可重试）：
        - 已有完成行 → 什么都不做；
        - 池里已有同连接信息的服务商 / 同 id 的模型（上一次迁移中断留下的行）→ 复用，不重复建；
        - 写入按主键 DO NOTHING：事务其实已提交、只是调用方超时的那一次，重试时原样接上；
        - 并发的另一路迁移先完成时，本批整批空转（见 store.apply_migration）。

        任何一步失败都抛出且不留半截状态：调用方保留迁移源，下次启动重试。
        dry-run 只算分组与告警，不写任何行。
        """
        from .migration import (
            WARN_DANGLING_FALLBACK,
            model_row_fields,
            plan_migration,
            unique_model_name,
            unique_provider_name,
        )

        plan = plan_migration(records)
        summary: dict[str, Any] = {
            "migrated": False,
            "providerCount": len(plan.groups),
            "modelCount": len(plan.models),
            "warnings": list(plan.warnings),
        }
        with self._lock:
            state = self.migration_state()
            if state["done"]:
                summary.update(
                    reason="already_migrated",
                    providerCount=state["providers"],
                    modelCount=state["models"],
                    warnings=[],
                )
                return summary
            if dry_run or not plan.models:
                summary["reason"] = "dry_run" if dry_run else "empty"
                return summary

            existing_providers = self._store.list_providers()
            existing_models = {str(row["id"]): row for row in self._store.list_models()}
            payload = {
                str(key): dict(value)
                for key, value in dict(records or {}).items()
                if isinstance(value, dict)
            }
            planned_ids = {model_id for model_id, _group in plan.models}
            now = self._now()
            warnings = list(plan.warnings)

            # 服务商：能对上已有行的复用（上一轮迁移留下的），否则按组新建；名称避开池里已有的。
            provider_rows: list[dict[str, Any]] = []
            provider_by_group: dict[int, str] = {}
            used_names = {str(row.get("name") or "").strip().lower() for row in existing_providers}
            for group in plan.groups:
                reused = self._match_provider_row(
                    existing_providers, group.protocol, group.base_url, group.api_key, group.custom_headers
                )
                if reused is not None:
                    provider_by_group[id(group)] = str(reused["id"])
                    continue
                name = unique_provider_name(group.provider_key, used_names, host=group.host)
                used_names.add(name.lower())
                pid = new_provider_id()
                provider_by_group[id(group)] = pid
                provider_rows.append(
                    self._provider_row(
                        pid,
                        {
                            "name": name,
                            "provider_key": group.provider_key,
                            "protocol": group.protocol,
                            "base_url": group.base_url,
                            "api_key": group.api_key,
                            "custom_headers": group.custom_headers,
                        },
                        actor=actor,
                        actor_name="",
                        now=now,
                    )
                )

            # 模型：池里已有同 id 的行保留不动，其余按旧 id 新建；名称避开池里已有的，重名加序号。
            model_rows: list[dict[str, Any]] = []
            used_model_names = {
                str(row.get("name") or "").strip().lower() for row in existing_models.values()
            }
            next_order = max((int(row.get("sort_order") or 0) for row in existing_models.values()), default=-1)
            for model_id, group in plan.models:
                if model_id in existing_models:
                    continue
                fields = model_row_fields(payload.get(model_id) or {}, provider_by_group[id(group)])
                fields["name"] = unique_model_name(fields["name"], used_model_names, fallback=model_id)
                used_model_names.add(str(fields["name"]).lower())
                next_order += 1
                fields["sort_order"] = next_order
                # 备用模型只认迁移后池里存在的模型：指向不存在的模型时置空并关掉降级（告警只记 id）。
                fallback = str(fields.get("fallback_model_id") or "")
                if fallback and fallback not in existing_models and fallback not in planned_ids:
                    fields["fallback_model_id"] = None
                    warnings.append({"modelId": model_id, "reason": WARN_DANGLING_FALLBACK})
                model_rows.append(self._model_row(model_id, fields, actor=actor, actor_name="", now=now))

            # 备份先行：回读校验通过才写模型行。
            backup_id = self._write_verified_backup(payload, note="model pool migration backup", actor=actor)
            inserted = self._store.apply_migration(
                MigrationBatch(
                    tuple(provider_rows),
                    tuple(model_rows),
                    {
                        "id": f"amig-{uuid4().hex[:8]}",
                        "status": "done",
                        "source": "snapshot",
                        "provider_count": len(set(provider_by_group.values())),
                        "model_count": len(planned_ids),
                        "warnings_json": json.dumps(warnings, ensure_ascii=False),
                        "created_by": actor,
                        "created_at": now,
                        "finished_at": self._now(),
                    },
                )
            )
            if not inserted:
                # 等锁期间别的进程已经迁完：以它为准，本批一行都没写。
                state = self.migration_state()
                summary.update(
                    reason="already_migrated",
                    providerCount=state["providers"],
                    modelCount=state["models"],
                    warnings=[],
                )
                return summary

            landed = {str(row["id"]) for row in self._store.list_models()}
            missing = sorted(planned_ids - landed)
            if missing or not self.migration_state()["done"]:
                raise PoolStoreUnavailable(
                    f"迁移后校验失败（缺 {len(missing)} 个模型或没有完成标记），本次迁移不计完成"
                )
            provider_count = len(set(provider_by_group.values()))
            model_count = len(planned_ids)
            logger.info(
                "模型池迁移完成：服务商 %d 个、模型 %d 个、告警 %d 条、备份 %s",
                provider_count,
                model_count,
                len(warnings),
                backup_id,
            )
            summary.update(
                {
                    "migrated": True,
                    "backupId": backup_id,
                    "providerCount": provider_count,
                    "modelCount": model_count,
                    "warnings": warnings,
                }
            )
            return summary

    def secret_table_empty(self) -> bool:
        """服务商表与迁移备份表里是否都没有密文（主密钥来源判定用；查询失败原样上抛，让密钥保持未定）。"""
        if any(str(row.get("api_key_enc") or "") for row in self._store.list_providers()):
            return False
        return not any(str(row.get("payload_enc") or "") for row in self._store.list_backups())


# 批量添加的 defaults 走对外 camelCase 契约，内部一律 snake_case；两层都收，取到的值再按字段名各自转型。
_PRESET_KEYS: dict[str, str] = {
    "modelType": "model_type",
    "model_type": "model_type",
    "contextWindow": "context_window",
    "context_window": "context_window",
    "maxOutput": "max_output",
    "max_output": "max_output",
    "reasoningLevels": "reasoning_levels",
    "reasoning_levels": "reasoning_levels",
    "defaultReasoningLevel": "default_reasoning_level",
    "default_reasoning_level": "default_reasoning_level",
    "supportsVision": "supports_vision",
    "supports_vision": "supports_vision",
    "supportsTools": "supports_tools",
    "supports_tools": "supports_tools",
}


def _preset_fields(defaults: Any) -> dict[str, Any]:
    """批量添加的默认值：只认已知字段，其余一律忽略（避免把任意键写进模型行）。"""
    if not isinstance(defaults, dict):
        return {}
    out: dict[str, Any] = {}
    for raw_key, value in defaults.items():
        key = _PRESET_KEYS.get(str(raw_key))
        if key is not None and value is not None:
            out[key] = value
    return out


# 批量添加里只有「重复」类冲突可以落成跳过条目（带原因回给调用方），其余 ServiceError 一律上抛。
_BATCH_CONFLICT_CODES = frozenset({"model_upstream_conflict", "model_name_conflict"})


def _model_conflict_error(exc: PoolUniqueConflict) -> ServiceError:
    """唯一约束冲突（并发写入兜底）→ 409 静态文案。

    ``upstream`` 是「服务商 × 上游模型 ID」；其余只可能是存量库里残留的旧名称唯一索引
    ``uq_ai_models_name``（启动期 DDL 已幂等删除，见 persistence.CORE_SCHEMA_DDL），按名称冲突回给调用方。
    """
    code = "model_upstream_conflict" if exc.constraint == "upstream" else "model_name_conflict"
    return ServiceError(code, MESSAGES[code], http_status=409)


__all__ = [
    "CoreModelPoolService",
    "MESSAGES",
    "MODEL_TYPES",
    "PROTOCOLS",
    "backup_aad",
    "fingerprint_of",
    "infer_protocol",
    "mask_key",
    "new_model_id",
    "new_provider_id",
    "normalize_base_url",
    "provider_aad",
]

