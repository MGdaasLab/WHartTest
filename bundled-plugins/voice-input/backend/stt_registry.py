"""Component 1 (speech-to-text): Per-tenant STT provider registry, encrypted secret persistence, and URL/path guards."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

DEFAULT_SENSEVOICE_MODEL_URL = (
    "https://modelscope.cn/models/pengzhendong/sherpa-onnx-sense-voice-zh-en-ja-ko-yue/resolve/master"
)
DEFAULT_SENSEVOICE_MIRRORS: tuple[str, ...] = (
    "https://modelscope.cn/models/pengzhendong/sherpa-onnx-sense-voice-zh-en-ja-ko-yue/resolve/master",
    "https://hf-mirror.com/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
    "https://modelscope.cn/models/WEAAEW/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/master",
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2",
    "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main",
)
# Pinned SHA-256 checksums for the official sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17 INT8 release.
# Enforced whenever downloading from built-in DEFAULT_SENSEVOICE_MIRRORS to prevent tampered/corrupt weights.
DEFAULT_SENSEVOICE_FILE_SHA256: dict[str, str] = {
    "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
}
ALLOWED_MODEL_DOWNLOAD_HOSTS: tuple[str, ...] = (
    "modelscope.cn",
    "hf-mirror.com",
    "huggingface.co",
    "github.com",
)
# Official CDN / LFS redirect hosts used by ModelScope, GitHub Releases, and HuggingFace.
ALLOWED_MODEL_REDIRECT_HOSTS: tuple[str, ...] = (
    *ALLOWED_MODEL_DOWNLOAD_HOSTS,
    "githubusercontent.com",
    "hf.co",
)
VALID_PROVIDERS = ("sensevoice", "openai")
VALID_LANGUAGES = ("auto", "zh", "en", "ja", "ko", "yue")
_TENANT_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SECRET_KEY_FILENAME = ".secret.key"
_SECRET_KEY_BYTES = 32
_ENC_VERSION = "v1"


class VoiceConfigError(Exception):
    """Structured error raised for invalid configuration updates."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_data_root() -> Path:
    """Resolve persistent managed data directory for config and downloaded models."""
    managed = os.environ.get("WHARTTEST_PLUGIN_DATA_DIR", "").strip()
    if managed:
        return Path(managed).expanduser().resolve()
    override = os.environ.get("WHARTTEST_VOICE_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".cache"
    return (base / "wharttest-voice-input").resolve()


def _host_matches_allowlist(host: str, allowlist: tuple[str, ...]) -> bool:
    clean = host.strip().lower().rstrip(".")
    if not clean:
        return False
    return any(clean == allowed or clean.endswith(f".{allowed}") for allowed in allowlist)


def _parse_literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    clean = host.strip().strip("[]")
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean)
    except ValueError:
        return None


def _is_forbidden_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    block_private: bool = False,
) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if (
        addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    ):
        return True
    if block_private and (addr.is_private or not addr.is_global):
        return True
    return False


def _is_forbidden_hostname_literal(host: str) -> bool:
    clean = host.strip().lower().rstrip(".")
    return clean in ("localhost", "localhost.localdomain") or clean.endswith((".localhost", ".local"))


def check_resolved_host_safe(
    host: str,
    port: int = 443,
    *,
    block_private: bool = False,
    field_name: str = "URL",
) -> None:
    """Resolve host via DNS and reject loopback/link-local/cloud-metadata (and private IPs when requested)."""
    clean = host.strip().lower().rstrip(".")
    if _is_forbidden_hostname_literal(clean):
        raise VoiceConfigError("forbidden_host", f"{field_name} 禁止访问本机或保留主机地址")
    literal = _parse_literal_ip(clean)
    if literal is not None:
        if _is_forbidden_ip(literal, block_private=block_private):
            raise VoiceConfigError("forbidden_host", f"{field_name} 禁止访问内网或受限 IP 地址")
        return
    try:
        infos = socket.getaddrinfo(clean, port, type=socket.SOCK_STREAM)
    except OSError:
        return
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        resolved_ip = _parse_literal_ip(str(sockaddr[0]))
        if resolved_ip is not None and _is_forbidden_ip(resolved_ip, block_private=block_private):
            raise VoiceConfigError("forbidden_host", f"{field_name} 解析到受限网络地址，已拒绝")


def validate_https_url(
    url: str,
    *,
    field_name: str = "URL",
    block_private: bool = False,
) -> str:
    """Validate that a user-provided URL uses HTTPS, has a safe host, and carries no userinfo."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise VoiceConfigError("invalid_url", f"{field_name} 不能为空")
    if any(ch in cleaned for ch in ("\r", "\n", "\x00", " ", "\t")):
        raise VoiceConfigError("invalid_url", f"{field_name} 包含非法空白或控制字符")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https":
        raise VoiceConfigError("insecure_url", f"{field_name} 必须使用 https:// 安全协议")
    if parsed.username is not None or parsed.password is not None:
        raise VoiceConfigError("invalid_url", f"{field_name} 不允许包含内嵌凭据")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or not parsed.netloc:
        raise VoiceConfigError("invalid_url", f"{field_name} 必须是合法的 https:// 地址")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise VoiceConfigError("invalid_url", f"{field_name} 端口无效") from exc
    if _is_forbidden_hostname_literal(host):
        raise VoiceConfigError("forbidden_host", f"{field_name} 禁止访问本机或保留主机地址")
    literal = _parse_literal_ip(host)
    if literal is not None and _is_forbidden_ip(literal, block_private=block_private):
        raise VoiceConfigError("forbidden_host", f"{field_name} 禁止访问内网或受限 IP 地址")
    return cleaned.rstrip("/")


def validate_http_url(url: str, *, field_name: str = "URL") -> str:
    """Backward-compatible alias enforcing HTTPS-only validation."""
    return validate_https_url(url, field_name=field_name)


def validate_openai_base_url(url: str, *, field_name: str = "OpenAI STT Base URL") -> str:
    """Validate an OpenAI-compatible STT endpoint (HTTPS required; loopback/link-local blocked)."""
    return validate_https_url(url, field_name=field_name, block_private=False)


def validate_model_download_url(
    url: str,
    *,
    field_name: str = "模型下载地址",
    allow_cdn_redirects: bool = False,
) -> str:
    """Validate a SenseVoice model download URL against HTTPS + manifest capability host allowlist."""
    validated = validate_https_url(url, field_name=field_name, block_private=True)
    host = (urlsplit(validated).hostname or "").strip().lower().rstrip(".")
    if _parse_literal_ip(host) is not None:
        raise VoiceConfigError("forbidden_host", f"{field_name} 禁止使用裸 IP 地址，仅允许受信任模型源域名")
    allowlist = ALLOWED_MODEL_REDIRECT_HOSTS if allow_cdn_redirects else ALLOWED_MODEL_DOWNLOAD_HOSTS
    if not _host_matches_allowlist(host, allowlist):
        allowed_desc = ", ".join(ALLOWED_MODEL_DOWNLOAD_HOSTS)
        raise VoiceConfigError(
            "forbidden_host",
            f"{field_name} 仅允许受信任的模型下载源域名（{allowed_desc}）",
        )
    return validated


def resolve_safe_custom_model_dir(data_root: Path, raw_dir: str) -> Path | None:
    """Resolve `customModelDir` strictly inside `data_root`, blocking traversal and host probes."""
    cleaned = str(raw_dir or "").strip()
    if not cleaned:
        return None
    if "\x00" in cleaned or cleaned.startswith("~"):
        raise VoiceConfigError("invalid_model_dir", "自定义模型目录必须位于插件数据目录内")
    root_resolved = data_root.resolve()
    raw_path = Path(cleaned)
    try:
        candidate = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (root_resolved / raw_path).resolve()
        )
    except OSError as exc:
        raise VoiceConfigError("invalid_model_dir", "自定义模型目录无效") from exc
    if not candidate.is_relative_to(root_resolved):
        raise VoiceConfigError("invalid_model_dir", "自定义模型目录必须位于插件数据目录内")
    return candidate


def mask_api_key(key: str) -> str:
    """Mask an API key for display; never return raw secret material."""
    cleaned = str(key or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "***"
    return f"{cleaned[:3]}***{cleaned[-4:]}"


def default_config() -> dict[str, Any]:
    """Return fresh default configuration aligned with the 4 voice-input components."""
    return {
        "enabled": True,
        "activeProvider": "sensevoice",
        "components": {
            "speechToText": True,
            "sensevoice": True,
            "apiSpeechToText": True,
            "chatVoiceInput": True,
        },
        "sensevoice": {
            "language": "auto",
            "useItn": True,
            "numThreads": 2,
            "customModelDir": "",
            "downloadUrl": DEFAULT_SENSEVOICE_MODEL_URL,
        },
        "openai": {
            "baseUrl": "https://api.openai.com/v1",
            "model": "whisper-1",
            "language": "",
            "apiKey": "",
        },
        "composer": {
            "language": "auto",
            "autoStripTags": True,
            "autoStopOnSilence": True,
            "silenceMs": 1500,
            "autoSend": False,
            "continuous": False,
        },
    }


def _safe_tenant_filename(tenant: str) -> str:
    cleaned = _TENANT_SAFE_RE.sub("_", str(tenant or "t-1").strip())
    return cleaned.strip("._") or "t-1"


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _prf_ctr_xor(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    """Pure-stdlib HMAC-SHA256 CTR stream cipher (works identically in host Python and isolated plugin-venv)."""
    if not data:
        return b""
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        take = min(len(block), len(data) - offset)
        for idx in range(take):
            out[offset + idx] = data[offset + idx] ^ block[idx]
        offset += take
        counter += 1
    return bytes(out)


def _encrypt_secret_blob(master_key: bytes, plaintext: str, *, tenant: str) -> str:
    if not plaintext:
        return ""
    enc_key = hmac.new(master_key, b"wharttest-voice:enc:v1", hashlib.sha256).digest()
    mac_key = hmac.new(master_key, b"wharttest-voice:mac:v1", hashlib.sha256).digest()
    nonce = os.urandom(16)
    ciphertext = _prf_ctr_xor(enc_key, nonce, plaintext.encode("utf-8"))
    aad = f"voice-openai-key:{tenant}".encode()
    tag = hmac.new(mac_key, b"v1|" + aad + b"|" + nonce + ciphertext, hashlib.sha256).digest()
    return f"{_ENC_VERSION}:{_b64u_encode(nonce)}:{_b64u_encode(ciphertext)}:{_b64u_encode(tag)}"


def _decrypt_secret_blob(master_key: bytes, blob: str, *, tenant: str) -> str:
    if not isinstance(blob, str) or not blob:
        return ""
    parts = blob.split(":")
    if len(parts) != 4 or parts[0] != _ENC_VERSION:
        return ""
    try:
        nonce = _b64u_decode(parts[1])
        ciphertext = _b64u_decode(parts[2])
        tag = _b64u_decode(parts[3])
    except (binascii.Error, ValueError):
        return ""
    if len(nonce) != 16 or len(tag) != 32:
        return ""
    enc_key = hmac.new(master_key, b"wharttest-voice:enc:v1", hashlib.sha256).digest()
    mac_key = hmac.new(master_key, b"wharttest-voice:mac:v1", hashlib.sha256).digest()
    aad = f"voice-openai-key:{tenant}".encode()
    expected_tag = hmac.new(mac_key, b"v1|" + aad + b"|" + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        return ""
    try:
        return _prf_ctr_xor(enc_key, nonce, ciphertext).decode("utf-8")
    except UnicodeDecodeError:
        return ""


class VoiceConfigStore:
    """Thread-safe, per-tenant JSON configuration store with encrypted API key storage."""

    def __init__(self, data_root: Path | None = None) -> None:
        self.data_root = (data_root or resolve_data_root()).resolve()
        self.tenants_dir = self.data_root / "tenants"
        self.models_dir = self.data_root / "models"
        self._key_path = self.data_root / _SECRET_KEY_FILENAME
        self._cached_key: bytes | None = None
        self._lock = threading.RLock()

    def _config_path(self, tenant: str) -> Path:
        return self.tenants_dir / f"{_safe_tenant_filename(tenant)}.json"

    def _get_or_create_secret_key(self, *, create: bool) -> bytes | None:
        with self._lock:
            if self._cached_key is not None:
                return self._cached_key
            try:
                if self._key_path.is_file():
                    raw = self._key_path.read_bytes()
                    if len(raw) == _SECRET_KEY_BYTES:
                        self._cached_key = raw
                        return raw
                    if not create:
                        return None
                    raise VoiceConfigError("storage_error", "语音插件密钥文件损坏，无法加解密凭据")
            except VoiceConfigError:
                raise
            except OSError as exc:
                if not create:
                    return None
                raise VoiceConfigError("storage_error", "无法访问语音插件存储目录，请检查目录权限") from exc

            if not create:
                return None

            try:
                self.data_root.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(self.data_root, 0o700)
                except OSError:
                    pass
                new_key = secrets.token_bytes(_SECRET_KEY_BYTES)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                try:
                    fd = os.open(str(self._key_path), flags, 0o600)
                except FileExistsError:
                    raw = self._key_path.read_bytes()
                    if len(raw) != _SECRET_KEY_BYTES:
                        raise VoiceConfigError("storage_error", "语音插件密钥文件损坏，无法加解密凭据") from None
                    self._cached_key = raw
                    return raw
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(new_key)
                        handle.flush()
                        os.fsync(handle.fileno())
                except BaseException:
                    self._key_path.unlink(missing_ok=True)
                    raise
                try:
                    os.chmod(self._key_path, 0o600)
                except OSError:
                    pass
                self._cached_key = new_key
                return new_key
            except VoiceConfigError:
                raise
            except OSError as exc:
                raise VoiceConfigError("storage_error", "无法写入语音插件配置存储，请检查服务数据目录权限") from exc

    def get(self, tenant: str = "t-1") -> dict[str, Any]:
        with self._lock:
            base = default_config()
            path = self._config_path(tenant)
            if not path.is_file():
                return base
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return base
            if not isinstance(loaded, dict):
                return base
            merged = self._merge_config(base, loaded)
            raw_oa = loaded.get("openai")
            if isinstance(raw_oa, dict):
                enc_blob = str(raw_oa.get("apiKeyEncrypted") or "").strip()
                if enc_blob:
                    key = self._get_or_create_secret_key(create=False)
                    merged["openai"]["apiKey"] = (
                        _decrypt_secret_blob(key, enc_blob, tenant=tenant) if key is not None else ""
                    )
            return merged

    def update(self, tenant: str, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise VoiceConfigError("invalid_config", "配置更新载荷必须是 JSON 对象")
        with self._lock:
            current = self.get(tenant)
            next_cfg = copy.deepcopy(current)

            if "enabled" in patch:
                next_cfg["enabled"] = bool(patch["enabled"])

            if "activeProvider" in patch:
                provider = str(patch["activeProvider"] or "").strip().lower()
                if provider not in VALID_PROVIDERS:
                    raise VoiceConfigError(
                        "invalid_provider",
                        f"不支持的语音识别服务: {provider!r}（可选: {', '.join(VALID_PROVIDERS)}）",
                    )
                next_cfg["activeProvider"] = provider

            if isinstance(patch.get("components"), dict):
                for key in ("speechToText", "sensevoice", "apiSpeechToText", "chatVoiceInput"):
                    if key in patch["components"]:
                        next_cfg["components"][key] = bool(patch["components"][key])

            if isinstance(patch.get("sensevoice"), dict):
                sv = patch["sensevoice"]
                if "language" in sv:
                    lang = str(sv["language"] or "auto").strip().lower()
                    if lang not in VALID_LANGUAGES:
                        raise VoiceConfigError(
                            "invalid_language",
                            f"SenseVoice 不支持语言选项 {lang!r}",
                        )
                    next_cfg["sensevoice"]["language"] = lang
                if "useItn" in sv:
                    next_cfg["sensevoice"]["useItn"] = bool(sv["useItn"])
                if "numThreads" in sv:
                    try:
                        threads = int(sv["numThreads"])
                    except (TypeError, ValueError) as exc:
                        raise VoiceConfigError("invalid_threads", "线程数必须是整数") from exc
                    next_cfg["sensevoice"]["numThreads"] = max(1, min(16, threads))
                if "customModelDir" in sv:
                    raw_dir = str(sv["customModelDir"] or "").strip()
                    if not raw_dir:
                        next_cfg["sensevoice"]["customModelDir"] = ""
                    else:
                        resolved_custom = resolve_safe_custom_model_dir(self.data_root, raw_dir)
                        assert resolved_custom is not None
                        rel_dir = resolved_custom.relative_to(self.data_root.resolve()).as_posix()
                        next_cfg["sensevoice"]["customModelDir"] = "" if rel_dir == "." else rel_dir
                if "downloadUrl" in sv:
                    raw_dl = str(sv["downloadUrl"] or "").strip()
                    if not raw_dl:
                        next_cfg["sensevoice"]["downloadUrl"] = DEFAULT_SENSEVOICE_MODEL_URL
                    else:
                        next_cfg["sensevoice"]["downloadUrl"] = validate_model_download_url(
                            raw_dl, field_name="模型下载地址"
                        )

            if isinstance(patch.get("openai"), dict):
                oa = patch["openai"]
                if "baseUrl" in oa:
                    next_cfg["openai"]["baseUrl"] = validate_openai_base_url(
                        str(oa["baseUrl"] or ""), field_name="OpenAI STT Base URL"
                    )
                if "model" in oa:
                    model_name = str(oa["model"] or "").strip()
                    if not model_name or len(model_name) > 120:
                        raise VoiceConfigError("invalid_model", "模型名称不能为空且不超过 120 字符")
                    next_cfg["openai"]["model"] = model_name
                if "language" in oa:
                    next_cfg["openai"]["language"] = str(oa["language"] or "").strip()[:16]
                if oa.get("clearApiKey") is True:
                    next_cfg["openai"]["apiKey"] = ""
                elif "apiKey" in oa:
                    new_key = str(oa["apiKey"] or "").strip()
                    # Omit/blank apiKey preserves previously saved key unless clearApiKey=True.
                    if new_key:
                        next_cfg["openai"]["apiKey"] = new_key

            if isinstance(patch.get("composer"), dict):
                comp = patch["composer"]
                if "language" in comp:
                    c_lang = str(comp["language"] or "auto").strip().lower()
                    if c_lang not in VALID_LANGUAGES:
                        raise VoiceConfigError("invalid_language", f"不支持的默认语言 {c_lang!r}")
                    next_cfg["composer"]["language"] = c_lang
                if "autoStripTags" in comp:
                    next_cfg["composer"]["autoStripTags"] = bool(comp["autoStripTags"])
                if "autoStopOnSilence" in comp:
                    next_cfg["composer"]["autoStopOnSilence"] = bool(comp["autoStopOnSilence"])
                if "autoSend" in comp:
                    next_cfg["composer"]["autoSend"] = bool(comp["autoSend"])
                if "continuous" in comp:
                    next_cfg["composer"]["continuous"] = bool(comp["continuous"])
                if "silenceMs" in comp:
                    raw_ms = comp["silenceMs"]
                    if isinstance(raw_ms, bool):
                        raise VoiceConfigError("invalid_silence_ms", "停顿检测时长必须是整数（毫秒）")
                    try:
                        ms = int(raw_ms)
                    except (TypeError, ValueError) as exc:
                        raise VoiceConfigError("invalid_silence_ms", "停顿检测时长必须是整数（毫秒）") from exc
                    next_cfg["composer"]["silenceMs"] = max(600, min(5000, ms))

            disk_payload = copy.deepcopy(next_cfg)
            raw_api_key = str((disk_payload.get("openai") or {}).pop("apiKey", "") or "").strip()
            if raw_api_key:
                master_key = self._get_or_create_secret_key(create=True)
                assert master_key is not None
                disk_payload["openai"]["apiKeyEncrypted"] = _encrypt_secret_blob(
                    master_key,
                    raw_api_key,
                    tenant=tenant,
                )
            else:
                disk_payload["openai"]["apiKeyEncrypted"] = ""

            self._write_atomic(self._config_path(tenant), disk_payload)
            return next_cfg

    @staticmethod
    def public_view(cfg: dict[str, Any]) -> dict[str, Any]:
        """Return a redacted copy suitable for API responses (strips raw openai.apiKey)."""
        out = copy.deepcopy(cfg)
        raw_key = str((out.get("openai") or {}).pop("apiKey", "") or "").strip()
        (out.get("openai") or {}).pop("apiKeyEncrypted", None)
        out["openai"]["hasApiKey"] = bool(raw_key)
        out["openai"]["apiKeyMasked"] = mask_api_key(raw_key)
        return out

    @staticmethod
    def _merge_config(base: dict[str, Any], loaded: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(base)
        if "enabled" in loaded:
            merged["enabled"] = bool(loaded["enabled"])
        if loaded.get("activeProvider") in VALID_PROVIDERS:
            merged["activeProvider"] = loaded["activeProvider"]
        for section in ("components", "sensevoice", "openai", "composer"):
            if isinstance(loaded.get(section), dict):
                for key, val in loaded[section].items():
                    if key in merged[section]:
                        merged[section][key] = val
        return merged

    @staticmethod
    def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
            try:
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
                os.replace(tmp, path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        except OSError as exc:
            raise VoiceConfigError(
                "storage_error",
                "无法写入语音插件配置存储，请检查服务数据目录权限",
            ) from exc
