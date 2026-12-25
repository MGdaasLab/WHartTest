"""每插件密封密钥的派生（``WHARTTEST_PLUGIN_SEAL_KEY``，密封原语的宿主半边，WHTEST-827）。

- 派生：``HKDF-SHA256(主密钥, salt=plugin_id, info="plugin-seal-v1")`` → 32 字节，标准 base64 后
  交给 :class:`~wharttest_kernel.rpc.T1Supervisor` 注入 T1 worker 环境（``WHARTTEST_PLUGIN_SEAL_KEY``）。
  不同插件从同一把主密钥派生出不同数据密钥：跨插件的密文互解不开（A 插件的 worker 拿 B 插件的行
  只会得到 AES-GCM 认证失败）；worker 拿到的永远只是派生钥，主密钥不出进程。
- 派生很便宜（一次 HKDF），每次 spawn 现算即可；主密钥本体在 :class:`SecretBox` 里求值一次后缓存。
- 宿主侧不可得（未绑定来源、主密钥 ``missing`` / ``invalid``，或确定来源时的任何异常——比如密钥文件
  缺失时 ``table_empty`` 查库失败）一律返回 ``None``：不注入 → 插件按「密封不可用」失败关闭，
  保存新 secret 值直接报错，绝不静默回退明文。

异常文本与日志里绝不出现任何密钥材料。
"""

from __future__ import annotations

import base64
import logging
from collections.abc import Callable

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from wharttest_kernel import PLUGIN_SEAL_ENV

from .secretbox import SecretBox

logger = logging.getLogger("wharttest.project_config.plugin_seal")

PLUGIN_SEAL_INFO = b"plugin-seal-v1"

__all__ = ["PLUGIN_SEAL_ENV", "PLUGIN_SEAL_INFO", "derive_plugin_seal_key"]


def derive_plugin_seal_key(secret_box: SecretBox, plugin_id: str) -> str | None:
    """主密钥 → 每插件 32 字节数据密钥的标准 base64；宿主侧不可得时返回 ``None``（不抛）。

    ``None`` 的含义是「本次不给 worker 注入密封密钥」：插件保存新 secret 值时按
    ``seal_unavailable`` 失败关闭。派生结果不缓存——每次 spawn 现算（HKDF 微秒级），
    主密钥轮换后下一次 spawn 自然换到新派生钥。
    """
    try:
        master = secret_box.master_key()
    except Exception as exc:  # noqa: BLE001 - 主密钥不可得/来源查询失败都按「不注入」失败关闭，不阻塞 worker 启动
        logger.warning("插件 %s 的密封密钥不可派生（主密钥不可用），本次不注入：%s", plugin_id, type(exc).__name__)
        return None
    derived = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=(plugin_id or "").encode("utf-8"),
        info=PLUGIN_SEAL_INFO,
    ).derive(master)
    return base64.b64encode(derived).decode("ascii")


def plugin_seal_key_provider(secret_box: SecretBox) -> Callable[[str], str | None]:
    """给 :class:`T1Supervisor` 的 ``seal_key_resolver``：按 plugin_id 取派生密钥（不可得时 ``None``）。"""

    def resolve(plugin_id: str) -> str | None:
        return derive_plugin_seal_key(secret_box, plugin_id)

    return resolve
