"""密钥值的加密与主密钥的确定（``docs/PROJECT-CONFIG.md``）。

- 算法 AES-256-GCM（``cryptography`` 的 ``AESGCM``），每条密文随机 12 字节 nonce。
- 密文格式（文本，避开 pg_driver 的两个读取坑）：``v1:<kid>:<b64url(nonce)>:<b64url(ciphertext‖tag)>``，
  base64url **不带填充**；``kid = sha256(key).hex()[:8]``，解密前先比 ``kid``，不符即判「无法解密」。
- AAD = ``project-secret:<tenant_id>:<project_id>:<secret_id>``，把密文绑定到它所属的行。
- 只加密令牌值一个字段，``username`` 明文；主密钥只挂在 :class:`SecretBox` 实例与进程内登记表上，不进任何快照。
- 主密钥**惰性确定**：:class:`SecretBox` 构造不读任何东西；**未 ``bind`` 的实例处于待定状态**，
  ``encrypt`` / ``decrypt`` / ``kid`` 一律抛 ``SecretKeyUnavailable``、绝不产生密文（接线遗漏在第一次使用时就报错，
  而不是写出重启后不可解的数据）。绑定后首次加解密（或读 ``kid``）才在实例内的 ``threading.Lock`` 里求值一次并缓存。
- 主密钥是**部署级单例**：:func:`resolve_master_key` 把结果登记进进程级登记表（:class:`_MasterKeyRegistry`），
  同一来源（同一把环境变量密钥 / 内存模式 / 同一数据目录的密钥文件）整个进程只确定一次、所有实例共享，
  首次确定在进程级锁里串行化。它是部署级密钥的缓存，不随请求或用户变化。
- 密钥文件**独占创建**：32 字节先写进同目录临时文件，再以「目标已存在就失败」的原子操作发布；文件已被别的
  线程 / 进程建好就改读现有那一把，绝不覆盖。顺序见 :func:`resolve_master_key`。

异常文本与日志里绝不出现密钥材料或明文。
"""

from __future__ import annotations

import base64
import binascii
import errno
import hashlib
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger("wharttest.project_config.secretbox")

SECRET_KEY_ENV = "WHARTTEST_SECRET_KEY"
KEY_DIR_NAME = "keys"
KEY_FILE_NAME = "project-secrets.key"
KEY_BYTES = 32
NONCE_BYTES = 12
_BLOB_VERSION = "v1"
_BLOB_RE = re.compile(r"^v1:([0-9a-f]{8}):([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)$")
# 发布方式：Windows 的 rename 天然「目标已存在即失败」；POSIX 的 rename 会覆盖，改用 link（见 _publish_key_file）。
_PUBLISH_MODE = "rename" if os.name == "nt" else "link"
# os.link 在不支持硬链接的文件系统上的错误码：退回 rename。
_LINK_UNSUPPORTED = frozenset(
    code for code in (getattr(errno, name, None) for name in ("EPERM", "ENOTSUP", "EOPNOTSUPP", "EINVAL", "ENOSYS")) if code
)


class SecretKeyUnavailable(Exception):
    """主密钥不可用：实例尚未 ``bind``（待定），或状态为 missing / invalid。

    不得生成新钥、不得回退明文、不得产生密文；服务层映射 503 secret_key_unavailable。
    """


class SecretUndecryptable(Exception):
    """密文的 kid 与当前主密钥不符，或 AES-GCM 解密失败；服务层映射 secret_undecryptable。"""


@dataclass(frozen=True)
class MasterKey:
    key: bytes  # 32 字节；missing / invalid 时为 b""
    kid: str  # sha256(key).hex()[:8]；key 为空时为 ""
    source: str  # "env" | "file" | "memory" | "invalid" | "missing"

    @property
    def usable(self) -> bool:
        return bool(self.key)


def kid_of_key(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:8]


def key_file_path(data_dir: str) -> str:
    """主密钥文件的位置：``<数据目录>/keys/project-secrets.key``。"""
    return os.path.join(data_dir, KEY_DIR_NAME, KEY_FILE_NAME)


def secret_aad(tenant_id: str, project_id: str, secret_id: str) -> str:
    return f"project-secret:{tenant_id}:{project_id}:{secret_id}"


def model_credentials_aad(tenant_id: str, project_id: str, model_id: str) -> str:
    return f"project-model:{tenant_id}:{project_id}:{model_id}"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _decode_env_key(value: str) -> bytes | None:
    """环境变量的值：标准字母表的 base64（填充可省），必须恰好 32 字节，否则 ``None``。"""
    try:
        key = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None
    return key if len(key) == KEY_BYTES else None


def _read_key_file(path: str) -> bytes | None:
    """读主密钥文件：存在且恰好 32 字节返回原始字节；长度不对返回 ``None``（绝不覆盖）。"""
    with open(path, "rb") as handle:
        key = handle.read()
    return key if len(key) == KEY_BYTES else None


def _publish_key_file(tmp_path: str, path: str) -> None:
    """把写好的临时文件以「目标已存在就失败」的原子操作发布到 ``path``（已存在抛 ``FileExistsError``）。

    - Windows：``os.rename``，目标已存在即失败（天然的不覆盖）。
    - POSIX：``os.link`` 给临时文件再链接一个名字（目标已存在即 ``EEXIST``），再删掉临时名；文件系统不支持
      硬链接（``_LINK_UNSUPPORTED``）时退回「先查存在再 rename」——这种文件系统上跨进程的独占只能尽力而为，
      进程内仍由登记表的锁串行化。

    两个平台下发布都是一个原子操作：别的线程 / 进程看到的要么没有文件、要么是完整的 32 字节，绝不是半截。
    """
    if _PUBLISH_MODE == "rename":
        os.rename(tmp_path, path)
        return
    try:
        os.link(tmp_path, path)
    except OSError as exc:
        if exc.errno not in _LINK_UNSUPPORTED:
            raise
        logger.warning("数据目录所在文件系统不支持硬链接（errno %s），主密钥文件改用 rename 发布", exc.errno)
        if os.path.exists(path):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), path) from exc
        os.rename(tmp_path, path)
        return
    os.unlink(tmp_path)


def _write_key_file(path: str, key: bytes) -> tuple[bytes, bool]:
    """独占创建主密钥文件，返回 ``(落盘的密钥, 是否就是本次生成的这一把)``。

    ``key`` 先写进同目录的临时文件（``fsync``、权限 0600），再由 :func:`_publish_key_file` 发布。
    发布失败时：最终文件已存在且是 32 字节 → 它是别的线程 / 进程刚发布的，放弃本次这一把、返回它（``False``）；
    否则（建不了目录、写不进、发布失败且没有最终文件、最终文件长度不对）把 ``OSError`` 原样上抛。
    无论哪条路径都绝不覆盖已有文件，临时文件不留。
    """
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    handle_fd, tmp_path = tempfile.mkstemp(prefix=f".{KEY_FILE_NAME}.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(handle_fd, "wb") as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        try:
            _publish_key_file(tmp_path, path)
        except OSError:
            existing = None
            if os.path.exists(path):
                with suppress(OSError):
                    existing = _read_key_file(path)
            if existing is None:
                raise
            return existing, False
        return key, True
    finally:
        # 发布成功后临时文件已不在（rename 挪走 / link 后已删）；失败时在这里清掉。
        with suppress(OSError):
            os.unlink(tmp_path)


class _MasterKeyRegistry:
    """主密钥的进程内登记表：同一来源只确定一次，结果共享给所有 :class:`SecretBox`。

    部署级单例，不是请求上下文——键是来源（环境变量密钥的摘要 / 内存模式 / 密钥文件的规范路径），
    与请求、用户无关。确定在进程级锁里串行化：并发调用要么自己生成、要么拿到别人刚生成的那把。
    只登记可用的结果；``missing`` / ``invalid`` 不是确定下来的密钥，不登记，下次重新判定；
    来源抛异常时不登记、原样上抛。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._masters: dict[str, MasterKey] = {}

    def resolve(self, source: str, determine: Callable[[], MasterKey]) -> MasterKey:
        with self._lock:
            master = self._masters.get(source)
            if master is None:
                master = determine()
                if master.key and len(master.key) != KEY_BYTES:
                    raise ValueError("主密钥来源必须返回 32 字节或空密钥的 MasterKey")
                if master.usable:
                    self._masters[source] = master
            return master


_MASTER_KEYS = _MasterKeyRegistry()


def _env_master_key(env_key: str) -> MasterKey:
    key = _decode_env_key(env_key)
    if key is None:
        logger.error("%s 不是 32 字节的 base64，密钥功能不可用（invalid）", SECRET_KEY_ENV)
        return MasterKey(b"", "", "invalid")
    return MasterKey(key, kid_of_key(key), "env")


def _file_master_key(path: str, table_empty: Callable[[], bool]) -> MasterKey:
    try:
        if os.path.exists(path):
            key = _read_key_file(path)
            if key is None:
                logger.error("主密钥文件 %s 不是 %d 字节，密钥功能不可用（不覆盖）", path, KEY_BYTES)
                return MasterKey(b"", "", "invalid")
            return MasterKey(key, kid_of_key(key), "file")
    except OSError as exc:
        logger.error("主密钥文件 %s 读取失败，密钥功能不可用：%s", path, exc)
        return MasterKey(b"", "", "invalid")

    if not table_empty():
        logger.error(
            "主密钥文件 %s 不存在但 core_project_secrets 已有密文：拒绝生成新密钥（missing）。"
            "请恢复原密钥文件，或设置 %s",
            path,
            SECRET_KEY_ENV,
        )
        return MasterKey(b"", "", "missing")
    try:
        key, generated = _write_key_file(path, os.urandom(KEY_BYTES))
    except OSError as exc:
        logger.error("主密钥文件 %s 写入失败，密钥功能不可用：%s", path, exc)
        return MasterKey(b"", "", "invalid")
    if generated:
        logger.warning("已生成新的主密钥文件 %s（多实例部署请改用 %s）", path, SECRET_KEY_ENV)
    else:
        logger.info("主密钥文件 %s 已由别的进程创建，采用它", path)
    return MasterKey(key, kid_of_key(key), "file")


def resolve_master_key(
    *,
    data_dir: str,
    memory_only: bool,
    table_empty: Callable[[], bool],
    env_value: str | None,
) -> MasterKey:
    """按 1 → 2 → 3 确定主密钥，并以进程内单例的方式返回；密钥文件读不出或写不进按 ``invalid`` 处理，不抛给请求。

    1. ``env_value``（``WHARTTEST_SECRET_KEY`` 的原值，空白视为未设置）→ base64 解码必须恰好 32 字节，
       否则 ``invalid``。环境变量优先级最高，即使密钥文件存在。
    2. 否则显式内存模式 → 进程内随机 32 字节，不落盘（``memory``）；每个进程只生成一次。
    3. 否则（绑定了 PG）→ 读 ``<数据目录>/keys/project-secrets.key``（原始 32 字节）：存在且 32 字节
       → ``file``；长度不对 → ``invalid`` 且绝不覆盖；不存在 → ``table_empty()`` 为假（表里有密文）
       → ``missing``，不生成；为真 → 生成并**独占创建**密钥文件（``_write_key_file``）→ ``file``。

    进程内单例（``_MasterKeyRegistry``）：可用的结果按来源登记，之后同一来源不再查表、不再读文件；``missing`` /
    ``invalid`` 不登记。``table_empty()`` 自己抛出的异常（例如 PG 查询失败）原样上抛：没确定下来就不该有结论，
    调用方（:class:`SecretBox`）因此不缓存，下次重试。
    """
    env_key = (env_value or "").strip()
    if env_key:
        digest = hashlib.sha256(env_key.encode("utf-8")).hexdigest()
        return _MASTER_KEYS.resolve(f"env:{digest}", lambda: _env_master_key(env_key))
    if memory_only:
        return _MASTER_KEYS.resolve("memory", _memory_master_key)
    path = key_file_path(data_dir)
    return _MASTER_KEYS.resolve(
        f"file:{os.path.normcase(os.path.abspath(path))}", lambda: _file_master_key(path, table_empty)
    )


def _memory_master_key() -> MasterKey:
    key = os.urandom(KEY_BYTES)
    return MasterKey(key, kid_of_key(key), "memory")


def _parse_blob(blob: str) -> tuple[str, bytes, bytes] | None:
    """拆 ``v1:<kid>:<nonce>:<ciphertext‖tag>``；格式不符返回 ``None``。"""
    match = _BLOB_RE.match(blob) if isinstance(blob, str) else None
    if match is None:
        return None
    try:
        nonce = _b64url_decode(match.group(2))
        sealed = _b64url_decode(match.group(3))
    except (binascii.Error, ValueError):
        return None
    if len(nonce) != NONCE_BYTES or not sealed:
        return None
    return match.group(1), nonce, sealed


class SecretBox:
    """令牌值的加解密。无参可构造，但**未绑定来源前不可用**；主密钥惰性确定，首次使用时才求值并缓存。

    线程安全：首次确定在实例内的 ``threading.Lock`` 里做，``key_source`` 只被调用一次。
    ``key_source`` 抛异常时异常原样上抛且不缓存，下一次使用重试。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._key_source: Callable[[], MasterKey] | None = None
        self._master: MasterKey | None = None

    def bind(self, key_source: Callable[[], MasterKey]) -> None:
        """登记主密钥来源（服务在 ``bind_persistence`` 里调用；生产路径传 ``resolve_master_key``）。

        未登记时实例处于待定状态：``encrypt`` / ``decrypt`` / ``kid`` 抛 ``SecretKeyUnavailable``，
        绝不产生密文。重新 ``bind`` 以新来源为准：丢弃已缓存的主密钥，下一次使用重新确定。
        """
        with self._lock:
            self._key_source = key_source
            self._master = None

    def source(self) -> str:
        """``"pending"``（尚未确定，含未绑定）或 ``MasterKey.source``；不触发确定，供 ``/api/health``。"""
        master = self._master
        return master.source if master is not None else "pending"

    @property
    def kid(self) -> str:
        """当前主密钥的 ``kid``；触发确定（首次访问时在锁里求值 ``key_source`` 一次并缓存）。"""
        return self._resolve().kid

    def master_key(self) -> bytes:
        """当前已确定且可用的主密钥原始字节；未确定或不可用时抛 ``SecretKeyUnavailable``。

        仅供部署内的派生用途（如每插件密封密钥，:mod:`wharttest_services.project_config.plugin_seal`）：
        结果仍不出进程，绝不进日志、快照或任何响应。
        """
        return self._require_key().key

    def kid_of(self, blob: str) -> str | None:
        """只解析密文前缀里的 ``kid``，不解密；格式不符返回 ``None``。"""
        match = _BLOB_RE.match(blob) if isinstance(blob, str) else None
        return match.group(1) if match is not None else None

    def encrypt(self, plaintext: str, *, aad: str) -> str:
        master = self._require_key()
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(master.key).encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
        return f"{_BLOB_VERSION}:{master.kid}:{_b64url_encode(nonce)}:{_b64url_encode(sealed)}"

    def decrypt(self, blob: str, *, aad: str) -> str:
        master = self._require_key()
        parsed = _parse_blob(blob)
        if parsed is None:
            raise SecretUndecryptable("密文格式不符")
        kid, nonce, sealed = parsed
        if kid != master.kid:
            # 不必尝试解密：这把密钥打不开别的密钥加密的密文。
            raise SecretUndecryptable("密文不属于当前主密钥")
        try:
            plaintext = AESGCM(master.key).decrypt(nonce, sealed, aad.encode("utf-8"))
        except InvalidTag as exc:
            raise SecretUndecryptable("密文被改写或不属于这一行") from exc
        return plaintext.decode("utf-8")

    def _resolve(self) -> MasterKey:
        """持锁求值一次并缓存；未绑定、来源抛异常或返回不合法的主密钥时异常上抛、不缓存。"""
        with self._lock:
            if self._master is None:
                if self._key_source is None:
                    raise SecretKeyUnavailable("SecretBox 尚未绑定主密钥来源（bind）")
                master = self._key_source()
                if not isinstance(master, MasterKey) or (
                    master.key and len(master.key) != KEY_BYTES
                ):
                    raise ValueError("主密钥来源必须返回 32 字节或空密钥的 MasterKey")
                self._master = master
            return self._master

    def _require_key(self) -> MasterKey:
        master = self._resolve()
        if not master.usable:
            raise SecretKeyUnavailable(f"主密钥不可用（{master.source}）")
        return master


__all__ = [
    "KEY_FILE_NAME",
    "SECRET_KEY_ENV",
    "MasterKey",
    "SecretBox",
    "SecretKeyUnavailable",
    "SecretUndecryptable",
    "kid_of_key",
    "key_file_path",
    "resolve_master_key",
    "secret_aad",
]
