"""平台模型池（服务商 → 模型）领域包。

事实源是 core_ai_providers / core_ai_models 两张规范化表（DDL 在 wharttest_services.persistence），
网关门面 CoreAiGatewayService 保留既有方法签名，把读写转给这里的 CoreModelPoolService。
"""

from __future__ import annotations

from .service import (
    MESSAGES as MODEL_POOL_MESSAGES,
)
from .service import (
    MODEL_TYPES,
    PROTOCOLS,
    CoreModelPoolService,
    fingerprint_of,
    infer_protocol,
    mask_key,
    new_model_id,
    new_provider_id,
    normalize_base_url,
    normalize_protocol,
    provider_aad,
)
from .store import (
    MIGRATIONS_TABLE,
    MODELS_TABLE,
    PROVIDERS_TABLE,
    MemoryPoolStore,
    PgPoolStore,
    PoolStoreUnavailable,
    PoolUniqueConflict,
)

__all__ = [
    "CoreModelPoolService",
    "MODELS_TABLE",
    "MODEL_POOL_MESSAGES",
    "MODEL_TYPES",
    "MIGRATIONS_TABLE",
    "MemoryPoolStore",
    "PROTOCOLS",
    "PROVIDERS_TABLE",
    "PgPoolStore",
    "PoolStoreUnavailable",
    "PoolUniqueConflict",
    "fingerprint_of",
    "infer_protocol",
    "mask_key",
    "new_model_id",
    "new_provider_id",
    "normalize_base_url",
    "normalize_protocol",
    "provider_aad",
]
