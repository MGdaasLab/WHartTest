"""Component 2 (speech-to-text-sensevoice): Local SenseVoice ONNX engine via sherpa-onnx."""

from __future__ import annotations

import array
import bz2
import gzip
import hashlib
import http.client
import importlib.metadata
import importlib.util
import io
import os
import re
import shutil
import ssl
import stat
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
import wave
import zipfile
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

from stt_registry import (
    DEFAULT_SENSEVOICE_FILE_SHA256,
    DEFAULT_SENSEVOICE_MIRRORS,
    DEFAULT_SENSEVOICE_MODEL_URL,
    VoiceConfigError,
    check_resolved_host_safe,
    resolve_safe_custom_model_dir,
    validate_model_download_url,
)

MAX_MODEL_ARCHIVE_BYTES = 600 * 1024 * 1024  # 600 MB compressed download ceiling
MAX_MODEL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB total uncompressed ceiling
MAX_MODEL_SINGLE_FILE_BYTES = 1024 * 1024 * 1024  # 1 GiB per-file uncompressed ceiling
MAX_MODEL_COMPRESSION_RATIO = 100  # reject >100:1 expansion above 10 MiB (zip/tar bomb guard)
_RATIO_CHECK_THRESHOLD_BYTES = 10 * 1024 * 1024
MAX_MODEL_FILES = 200

MAX_AUDIO_DURATION_SECONDS = 120.0
MIN_AUDIO_SAMPLE_RATE = 1000
MAX_AUDIO_SAMPLE_RATE = 96000
MAX_AUDIO_CHANNELS = 8
MAX_AUDIO_FRAMES = int(MAX_AUDIO_DURATION_SECONDS * 48000)  # 5,760,000 mono frames ceiling
MAX_AUDIO_INTERLEAVED_SAMPLES = MAX_AUDIO_FRAMES * 2

_SENSEVOICE_TAG_RE = re.compile(r"<\|([^|>]+)\|>")
_MANAGED_MODEL_DIR_NAME = "sensevoice-int8"
_ARCHIVE_SUFFIXES = (".tar.bz2", ".tar.gz", ".tgz", ".zip")
_DEFAULT_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class VoicePluginError(Exception):
    """Domain error with stable machine code and UI setup hint."""

    def __init__(self, code: str, message: str, *, needs_setup: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.needs_setup = needs_setup


def validate_wav_header(wav_bytes: bytes) -> tuple[int, int, int, int, int]:
    """Validate WAV header metadata and hard duration/sample ceilings before reading frames.

    Returns `(channels, sample_width, sample_rate, effective_frames, duration_ms)`.
    """
    if not wav_bytes or len(wav_bytes) < 44:
        raise VoicePluginError("invalid_audio", "音频数据为空或不是有效的 WAV 文件")
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            sample_rate = wf.getframerate()
            frame_count = wf.getnframes()
    except wave.Error as exc:
        raise VoicePluginError("invalid_audio", f"无法解析 WAV 音频: {exc}") from exc

    if channels < 1 or channels > MAX_AUDIO_CHANNELS:
        raise VoicePluginError("invalid_audio", f"不支持 {channels} 声道 WAV 音频（仅支持 1–{MAX_AUDIO_CHANNELS} 声道）")
    if sample_width not in (1, 2, 4):
        raise VoicePluginError("invalid_audio", f"不支持 {sample_width * 8}-bit WAV 位深（仅支持 8/16/32-bit PCM）")
    if sample_rate < MIN_AUDIO_SAMPLE_RATE or sample_rate > MAX_AUDIO_SAMPLE_RATE:
        raise VoicePluginError("invalid_audio", "WAV 音频采样率超出允许范围（1kHz–96kHz）")
    if frame_count <= 0:
        raise VoicePluginError("invalid_audio", "WAV 音频帧数无效")

    frame_bytes = channels * sample_width
    max_possible_frames = len(wav_bytes) // frame_bytes
    if max_possible_frames <= 0:
        raise VoicePluginError("invalid_audio", "WAV 音频内容为空")

    # Enforce hard duration and frame/sample ceilings BEFORE allocating or reading frames.
    if frame_count / sample_rate > MAX_AUDIO_DURATION_SECONDS:
        raise VoicePluginError(
            "audio_too_long",
            f"音频时长超过 {int(MAX_AUDIO_DURATION_SECONDS)} 秒上限，请分段录音",
        )
    if frame_count > MAX_AUDIO_FRAMES or frame_count * channels > MAX_AUDIO_INTERLEAVED_SAMPLES:
        raise VoicePluginError(
            "audio_too_long",
            "音频采样数超出安全上限，请缩短录音时长或降低采样率",
        )

    effective_frames = min(frame_count, max_possible_frames)
    if effective_frames <= 0:
        raise VoicePluginError("invalid_audio", "WAV 音频帧数无效")
    duration_ms = int(round((effective_frames / sample_rate) * 1000))
    return channels, sample_width, sample_rate, effective_frames, duration_ms


def decode_wav_bytes(wav_bytes: bytes) -> tuple[Any, int]:
    """Decode PCM WAV bytes into normalized mono float32 array [-1, 1] and sample rate.

    Uses vectorized numpy decoding (or compact `array('f')` fallback) so callers never
    expand millions of samples into a massive Python list of boxed floats.
    """
    channels, sample_width, sample_rate, effective_frames, _ = validate_wav_header(wav_bytes)
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            raw_frames = wf.readframes(effective_frames)
    except wave.Error as exc:
        raise VoicePluginError("invalid_audio", f"无法解析 WAV 音频: {exc}") from exc

    frame_bytes = channels * sample_width
    usable_frames = len(raw_frames) // frame_bytes
    if usable_frames <= 0:
        raise VoicePluginError("invalid_audio", "WAV 音频数据不完整")
    if usable_frames / sample_rate > MAX_AUDIO_DURATION_SECONDS or usable_frames > MAX_AUDIO_FRAMES:
        raise VoicePluginError(
            "audio_too_long",
            f"音频时长超过 {int(MAX_AUDIO_DURATION_SECONDS)} 秒上限，请分段录音",
        )
    raw_slice = memoryview(raw_frames)[: usable_frames * frame_bytes]

    try:
        import numpy as np

        if sample_width == 1:
            pcm = np.frombuffer(raw_slice, dtype=np.uint8).astype(np.float32)
            pcm = (pcm - 128.0) * (1.0 / 128.0)
        elif sample_width == 2:
            pcm = np.frombuffer(raw_slice, dtype="<i2").astype(np.float32)
            pcm *= 1.0 / 32768.0
        else:
            pcm = np.frombuffer(raw_slice, dtype="<i4").astype(np.float32)
            pcm *= 1.0 / 2147483648.0

        if channels == 1:
            return pcm, sample_rate
        mono_np = pcm.reshape(usable_frames, channels).mean(axis=1, dtype=np.float32)
        return mono_np, sample_rate
    except ImportError:
        pass

    # Compact C-array fallback when numpy is unavailable (4 bytes/sample instead of ~28+ bytes/float).
    if sample_width == 1:
        raw_arr = array.array("B")
        raw_arr.frombytes(raw_slice)
        scale = 1.0 / 128.0
        if channels == 1:
            return array.array("f", ((v - 128) * scale for v in raw_arr)), sample_rate
        inv = scale / channels
        mono = array.array("f")
        for idx in range(0, usable_frames * channels, channels):
            mono.append(sum(raw_arr[idx + ch] - 128 for ch in range(channels)) * inv)
        return mono, sample_rate

    typecode = "h" if sample_width == 2 else "i"
    scale = (1.0 / 32768.0) if sample_width == 2 else (1.0 / 2147483648.0)
    raw_signed = array.array(typecode)
    raw_signed.frombytes(raw_slice)
    if sys.byteorder == "big":
        raw_signed.byteswap()
    if channels == 1:
        return array.array("f", (v * scale for v in raw_signed)), sample_rate
    inv = scale / channels
    mono = array.array("f")
    for idx in range(0, usable_frames * channels, channels):
        mono.append(sum(raw_signed[idx + ch] for ch in range(channels)) * inv)
    return mono, sample_rate


def clean_sensevoice_text(raw: str, *, strip_tags: bool = True) -> tuple[str, dict[str, str]]:
    """Extract SenseVoice inline tags (<|zh|><|NEUTRAL|><|Speech|>) and return cleaned text."""
    text = str(raw or "")
    tags = _SENSEVOICE_TAG_RE.findall(text)
    meta: dict[str, str] = {}
    if len(tags) >= 1:
        meta["language"] = tags[0]
    if len(tags) >= 2:
        meta["emotion"] = tags[1]
    if len(tags) >= 3:
        meta["event"] = tags[2]
    cleaned = _SENSEVOICE_TAG_RE.sub("", text).strip() if strip_tags else text.strip()
    return cleaned, meta


def check_dependency() -> dict[str, Any]:
    """Inspect whether `sherpa_onnx` is importable in the worker's Python environment."""
    spec = importlib.util.find_spec("sherpa_onnx")
    installed = spec is not None
    version = ""
    if installed:
        try:
            version = importlib.metadata.version("sherpa-onnx")
        except importlib.metadata.PackageNotFoundError:
            version = "installed"
    return {
        "installed": installed,
        "package": "sherpa-onnx",
        "version": version,
        "pythonExecutable": Path(sys.executable).name,
    }


def _find_model_pair(root: Path) -> tuple[Path, Path, Path] | None:
    if not root.is_dir():
        return None
    candidates = [root]
    try:
        candidates.extend(sorted(p for p in root.iterdir() if p.is_dir()))
    except OSError:
        return None

    for candidate in candidates:
        tokens = candidate / "tokens.txt"
        if not tokens.is_file():
            continue
        for model_name in ("model.int8.onnx", "model.onnx"):
            model_file = candidate / model_name
            if model_file.is_file():
                return candidate, model_file, tokens
    return None


def _resolve_model_paths(
    models_root: Path,
    custom_dir: str = "",
    *,
    plugin_root: Path | None = None,
) -> tuple[str, str, Path | None, Path | None, Path | None]:
    """Resolve real filesystem paths for model loading while producing safe relative display labels."""
    data_root = models_root.parent.resolve()
    custom_clean = str(custom_dir or "").strip()
    if custom_clean:
        try:
            custom_path = resolve_safe_custom_model_dir(data_root, custom_clean)
        except VoiceConfigError:
            return "custom", "", None, None, None
        assert custom_path is not None
        rel_display = custom_path.relative_to(data_root).as_posix()
        found = _find_model_pair(custom_path)
        if found is not None:
            model_dir, model_file, tokens_file = found
            return "custom", rel_display, model_dir, model_file, tokens_file
        return "custom", rel_display, None, None, None

    bundled_root = (plugin_root or _DEFAULT_PLUGIN_ROOT) / "models"
    bundled_found = _find_model_pair(bundled_root)
    if bundled_found is not None:
        model_dir, model_file, tokens_file = bundled_found
        return "bundled", "bundled/models", model_dir, model_file, tokens_file

    managed_dir = models_root / _MANAGED_MODEL_DIR_NAME
    found = _find_model_pair(managed_dir)
    if found is not None:
        model_dir, model_file, tokens_file = found
        return "managed", f"models/{_MANAGED_MODEL_DIR_NAME}", model_dir, model_file, tokens_file
    return "managed", f"models/{_MANAGED_MODEL_DIR_NAME}", None, None, None


def inspect_model(
    models_root: Path,
    custom_dir: str = "",
    *,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Check custom directory (inside plugin data root), bundled weights, or managed local cache.

    Never exposes server absolute filesystem paths in returned metadata.
    """
    source, display_dir, model_dir, model_file, tokens_file = _resolve_model_paths(
        models_root,
        custom_dir,
        plugin_root=plugin_root,
    )
    if model_dir is not None and model_file is not None and tokens_file is not None:
        try:
            size_bytes = model_file.stat().st_size
        except OSError:
            size_bytes = 0
        return {
            "ready": True,
            "source": source,
            "modelDir": display_dir,
            "modelFile": model_file.name,
            "tokensFile": tokens_file.name,
            "sizeBytes": size_bytes,
        }
    return {
        "ready": False,
        "source": source,
        "modelDir": display_dir,
        "modelFile": "",
        "tokensFile": "",
        "sizeBytes": 0,
    }


def _safe_rel_target(root: Path, raw_name: str) -> Path | None:
    if not raw_name or "\x00" in raw_name:
        raise VoicePluginError("unsafe_archive", "模型压缩包包含空路径或空字符")
    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        raise VoicePluginError("unsafe_archive", f"模型压缩包禁止包含绝对路径: {raw_name!r}")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise VoicePluginError("unsafe_archive", f"模型压缩包禁止路径穿越: {raw_name!r}")
    if not parts:
        return None
    dest = (root / Path(*parts)).resolve()
    if not dest.is_relative_to(root.resolve()):
        raise VoicePluginError("unsafe_archive", f"模型压缩包路径越界: {raw_name!r}")
    return dest


class _BoundedDecompressStream:
    """Streaming decompressor wrapper enforcing uncompressed byte and ratio ceilings."""

    def __init__(
        self,
        raw: Any,
        *,
        compressed_size: int,
        max_total_bytes: int,
        max_ratio: int,
    ) -> None:
        self._raw = raw
        self._compressed_size = max(int(compressed_size), 1)
        self._max_total_bytes = max(int(max_total_bytes), 1)
        self._max_ratio = max(int(max_ratio), 1)
        self.total_read = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk:
            self.total_read += len(chunk)
            if self.total_read > self._max_total_bytes:
                raise VoicePluginError(
                    "unsafe_archive",
                    "模型压缩包解压体积超过安全上限，已拒绝",
                )
            if (
                self.total_read > _RATIO_CHECK_THRESHOLD_BYTES
                and self.total_read / self._compressed_size > self._max_ratio
            ):
                raise VoicePluginError(
                    "unsafe_archive",
                    "模型压缩包压缩比异常，疑似解压炸弹，已拒绝",
                )
        return chunk

    def close(self) -> None:
        self._raw.close()


def _stream_copy_bounded(
    src: Any,
    target: Path,
    *,
    running_total: int,
    archive_size: int,
    max_file_bytes: int,
    max_total_bytes: int,
    max_ratio: int,
) -> int:
    """Copy a single archive member with strict per-file, total, and ratio caps; delete partial on failure."""
    file_written = 0
    total_written = running_total
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                n = len(chunk)
                file_written += n
                total_written += n
                if file_written > max_file_bytes:
                    raise VoicePluginError("unsafe_archive", "模型压缩包单文件解压体积超过安全上限")
                if total_written > max_total_bytes:
                    raise VoicePluginError("unsafe_archive", "模型压缩包总解压体积超过安全上限")
                if (
                    total_written > _RATIO_CHECK_THRESHOLD_BYTES
                    and total_written / max(archive_size, 1) > max_ratio
                ):
                    raise VoicePluginError("unsafe_archive", "模型压缩包压缩比异常，疑似解压炸弹，已拒绝")
                dst.write(chunk)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return total_written


def safe_extract_model_archive(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_total_bytes: int = MAX_MODEL_UNCOMPRESSED_BYTES,
    max_file_bytes: int = MAX_MODEL_SINGLE_FILE_BYTES,
    max_ratio: int = MAX_MODEL_COMPRESSION_RATIO,
) -> None:
    """Safely extract .tar.bz2 / .tar.gz / .tgz / .zip archives with two-stage zip-bomb guards.

    Enforces entry-count caps, symlink/device/traversal blocks, declared-size & compression-ratio
    pre-checks, and streaming per-file + cumulative uncompressed byte ceilings. Any partially
    extracted file is deleted on limit overflow.
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive_size = max(archive_path.stat().st_size, 1)
    name_lower = archive_path.name.lower()
    total_written = 0
    declared_total = 0

    if name_lower.endswith(".zip"):
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > MAX_MODEL_FILES:
                    raise VoicePluginError("unsafe_archive", "模型压缩包内文件数过多")

                # Stage 1: pre-check declared sizes and compression ratios before writing anything.
                pre_declared = 0
                pre_compressed = 0
                for info in infos:
                    file_size = max(int(info.file_size), 0)
                    comp_size = max(int(info.compress_size), 0)
                    if file_size > max_file_bytes:
                        raise VoicePluginError("unsafe_archive", "模型压缩包单文件声明体积超过安全上限")
                    pre_declared += file_size
                    pre_compressed += comp_size
                    if pre_declared > max_total_bytes:
                        raise VoicePluginError("unsafe_archive", "模型压缩包总声明解压体积超过安全上限")
                ratio_denom = max(min(pre_compressed or archive_size, archive_size), 1)
                if pre_declared > _RATIO_CHECK_THRESHOLD_BYTES and pre_declared / ratio_denom > max_ratio:
                    raise VoicePluginError("unsafe_archive", "模型压缩包压缩比异常，疑似解压炸弹，已拒绝")

                # Stage 2: validate each member and stream-extract with live byte accounting.
                for info in infos:
                    mode = (info.external_attr >> 16) & 0o170000
                    if mode == stat.S_IFLNK:
                        raise VoicePluginError("unsafe_archive", f"模型压缩包禁止符号链接: {info.filename!r}")
                    target = _safe_rel_target(dest_dir, info.filename)
                    if target is None:
                        continue
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    with zf.open(info, "r") as src:
                        total_written = _stream_copy_bounded(
                            src,
                            target,
                            running_total=total_written,
                            archive_size=archive_size,
                            max_file_bytes=max_file_bytes,
                            max_total_bytes=max_total_bytes,
                            max_ratio=max_ratio,
                        )
        except VoicePluginError:
            raise
        except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, EOFError, RuntimeError, OSError) as exc:
            raise VoicePluginError("unsafe_archive", "模型 ZIP 压缩包损坏或格式无效") from exc
        return

    # Streaming tar extraction (bz2 / gz / raw) so high-ratio tar bombs cannot inflate in memory.
    try:
        if name_lower.endswith((".tar.bz2", ".tbz2")):
            raw_stream: Any = bz2.open(archive_path, "rb")
        elif name_lower.endswith((".tar.gz", ".tgz")):
            raw_stream = gzip.open(archive_path, "rb")
        else:
            raw_stream = archive_path.open("rb")

        with raw_stream:
            bounded = _BoundedDecompressStream(
                raw_stream,
                compressed_size=archive_size,
                max_total_bytes=max_total_bytes,
                max_ratio=max_ratio,
            )
            with tarfile.open(fileobj=bounded, mode="r|") as tf:
                count = 0
                while True:
                    member = tf.next()
                    if member is None:
                        break
                    count += 1
                    if count > MAX_MODEL_FILES:
                        raise VoicePluginError("unsafe_archive", "模型压缩包内条目数超过限制")
                    if (
                        member.issym()
                        or member.islnk()
                        or member.ischr()
                        or member.isblk()
                        or member.isfifo()
                        or not (member.isdir() or member.isreg())
                    ):
                        raise VoicePluginError("unsafe_archive", f"模型压缩包禁止链接或特殊设备文件: {member.name!r}")
                    target = _safe_rel_target(dest_dir, member.name)
                    if target is None:
                        continue
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if member.size < 0 or member.size > max_file_bytes:
                        raise VoicePluginError("unsafe_archive", "模型压缩包单文件声明体积超过安全上限")
                    declared_total += member.size
                    if declared_total > max_total_bytes:
                        raise VoicePluginError("unsafe_archive", "模型压缩包总声明解压体积超过安全上限")
                    if (
                        declared_total > _RATIO_CHECK_THRESHOLD_BYTES
                        and declared_total / archive_size > max_ratio
                    ):
                        raise VoicePluginError("unsafe_archive", "模型压缩包压缩比异常，疑似解压炸弹，已拒绝")
                    src = tf.extractfile(member)
                    if src is not None:
                        with src:
                            total_written = _stream_copy_bounded(
                                src,
                                target,
                                running_total=total_written,
                                archive_size=archive_size,
                                max_file_bytes=max_file_bytes,
                                max_total_bytes=max_total_bytes,
                                max_ratio=max_ratio,
                            )
    except VoicePluginError:
        raise
    except (tarfile.TarError, EOFError, OSError, zlib.error) as exc:
        raise VoicePluginError("unsafe_archive", "模型 TAR 压缩包损坏或格式无效") from exc


def _is_archive_url(url: str) -> bool:
    clean_path = url.split("?", 1)[0].split("#", 1)[0].lower()
    return clean_path.endswith(_ARCHIVE_SUFFIXES)


def _resolve_candidate_sources(raw_url: str | None) -> list[str]:
    clean = str(raw_url or "").strip().rstrip("/")
    if not clean:
        return list(DEFAULT_SENSEVOICE_MIRRORS)
    validated = validate_model_download_url(clean, field_name="模型下载地址")
    if validated in DEFAULT_SENSEVOICE_MIRRORS:
        rest = [m for m in DEFAULT_SENSEVOICE_MIRRORS if m != validated]
        return [validated, *rest]
    return [validated]


class _SafeModelRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler allowing only HTTPS redirects to trusted model/CDN hosts with public IPs."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        target_url = urljoin(req.full_url, newurl)
        try:
            validated = validate_model_download_url(
                target_url,
                field_name="模型下载重定向地址",
                allow_cdn_redirects=True,
            )
            parsed = urlsplit(validated)
            check_resolved_host_safe(
                parsed.hostname or "",
                parsed.port or 443,
                block_private=True,
                field_name="模型下载重定向地址",
            )
        except VoiceConfigError as exc:
            raise urllib.error.URLError(exc.message) from exc

        next_req = super().redirect_request(req, fp, code, msg, headers, validated)
        if next_req is not None:
            for sensitive in ("Authorization", "Cookie", "Proxy-Authorization"):
                next_req.remove_header(sensitive)
                next_req.unredirected_hdrs.pop(sensitive, None)
        return next_req


def _build_safe_model_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeModelRedirectHandler())


def _mirror_host_label(url: str) -> str:
    return (urlsplit(url).hostname or "").strip().lower() or "mirror"


def _format_network_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    raw = str(getattr(exc, "reason", None) or exc).replace("\r", " ").replace("\n", " ").strip()
    if len(raw) > 160:
        raw = raw[:157] + "..."
    return raw or type(exc).__name__


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_pinned_file_checksum(path: Path) -> None:
    expected = DEFAULT_SENSEVOICE_FILE_SHA256.get(path.name)
    if not expected:
        return
    actual = _sha256_file(path)
    if actual != expected:
        raise VoicePluginError(
            "checksum_mismatch",
            f"模型文件 {path.name} 完整性校验失败（SHA-256 不匹配）",
        )


def _verify_default_model_checksums(model_file: Path, tokens_file: Path) -> None:
    _verify_pinned_file_checksum(tokens_file)
    _verify_pinned_file_checksum(model_file)


_DOWNLOAD_NETWORK_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    ssl.SSLError,
    ConnectionError,
    TimeoutError,
)


class ModelDownloadManager:
    """Single-flight multi-mirror downloader and extractor for SenseVoice int8 ONNX weights."""

    def __init__(
        self,
        models_root: Path,
        on_ready_callback: Any | None = None,
        *,
        opener: Any | None = None,
        verify_checksums: bool | None = None,
    ) -> None:
        self.models_root = models_root
        self._on_ready_callback = on_ready_callback
        self._opener = opener
        self._verify_checksums = (opener is None) if verify_checksums is None else bool(verify_checksums)
        self._lock = threading.Lock()
        self._status: dict[str, Any] = {
            "state": "idle",
            "url": "",
            "downloadedBytes": 0,
            "totalBytes": 0,
            "percent": 0,
            "message": "",
            "error": "",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _set_status(self, **updates: Any) -> None:
        with self._lock:
            self._status.update(updates)

    def start_download(self, url: str | None = None) -> dict[str, Any]:
        candidates = _resolve_candidate_sources(url)
        primary_url = candidates[0] if candidates else DEFAULT_SENSEVOICE_MODEL_URL
        with self._lock:
            if self._status["state"] in ("downloading", "extracting"):
                return dict(self._status)
            self._status = {
                "state": "downloading",
                "url": primary_url,
                "downloadedBytes": 0,
                "totalBytes": 0,
                "percent": 0,
                "message": "正在自动连接模型下载源…",
                "error": "",
            }
            thread = threading.Thread(
                target=self._run_download,
                args=(candidates,),
                name="sensevoice-model-download",
                daemon=True,
            )
            thread.start()
            return dict(self._status)

    def _stream_to_file(
        self,
        file_url: str,
        dest_file: Path,
        *,
        base_bytes: int = 0,
        percent_floor: int = 0,
        percent_ceil: int = 95,
    ) -> tuple[int, int]:
        validated = validate_model_download_url(file_url, field_name="模型下载地址")
        host = _mirror_host_label(validated)
        if self._opener is None:
            parsed = urlsplit(validated)
            check_resolved_host_safe(
                parsed.hostname or "",
                parsed.port or 443,
                block_private=True,
                field_name="模型下载地址",
            )
        req = urllib.request.Request(
            validated,
            headers={"User-Agent": "wharttest-voice-input/0.1"},
        )
        open_fn = self._opener or _build_safe_model_opener().open
        downloaded = 0
        try:
            resp = open_fn(req, timeout=30)
        except _DOWNLOAD_NETWORK_ERRORS as exc:
            raise VoicePluginError("download_network_error", _format_network_error(exc)) from exc

        with resp, open(dest_file, "wb") as out:
            raw_len = resp.headers.get("Content-Length") if hasattr(resp, "headers") else None
            total = int(raw_len) if raw_len and str(raw_len).isdigit() else 0
            if total > MAX_MODEL_ARCHIVE_BYTES:
                raise VoicePluginError("model_too_large", "模型文件体积超出 600MB 限制")
            self._set_status(totalBytes=base_bytes + total)
            while True:
                try:
                    chunk = resp.read(128 * 1024)
                except _DOWNLOAD_NETWORK_ERRORS as exc:
                    raise VoicePluginError("download_network_error", _format_network_error(exc)) from exc
                if not chunk:
                    break
                downloaded += len(chunk)
                cum_bytes = base_bytes + downloaded
                if cum_bytes > MAX_MODEL_ARCHIVE_BYTES:
                    raise VoicePluginError("model_too_large", "下载体积超出 600MB 安全上限")
                out.write(chunk)
                pct = (
                    min(
                        percent_ceil,
                        percent_floor + int((downloaded / total) * (percent_ceil - percent_floor)),
                    )
                    if total > 0
                    else percent_floor
                )
                mb = cum_bytes / (1024 * 1024)
                self._set_status(
                    downloadedBytes=cum_bytes,
                    percent=pct,
                    message=f"正在从 {host} 下载 SenseVoice 模型（{mb:.1f} MB）…",
                )
        if total > 0 and downloaded != total:
            raise VoicePluginError(
                "incomplete_download",
                f"传输中断（已接收 {downloaded}/{total} 字节）",
            )
        return downloaded, total

    def _download_from_source(self, source_url: str, staging: Path) -> tuple[Path, int]:
        check_integrity = self._verify_checksums and source_url in DEFAULT_SENSEVOICE_MIRRORS
        host = _mirror_host_label(source_url)
        if _is_archive_url(source_url):
            filename = Path(urllib.request.url2pathname(source_url.split("?")[0])).name or "model.tar.bz2"
            archive_path = staging / filename
            self._set_status(url=source_url, message=f"正在从 {host} 下载 SenseVoice 模型归档…")
            downloaded, _ = self._stream_to_file(source_url, archive_path)
            self._set_status(state="extracting", percent=96, message="正在安全校验并解压模型文件…")
            extracted = staging / "extracted"
            safe_extract_model_archive(archive_path, extracted)
            found = _find_model_pair(extracted)
            if found is None:
                raise VoicePluginError(
                    "invalid_model_archive",
                    "解压目录中未找到 model.int8.onnx（或 model.onnx）与 tokens.txt",
                )
            if check_integrity:
                self._set_status(percent=98, message="正在校验模型文件 SHA-256 完整性…")
                _verify_default_model_checksums(found[1], found[2])
            return found[0], downloaded

        # Directory/base URL (ModelScope / hf-mirror / HuggingFace raw files): download tokens.txt + model.int8.onnx.
        direct_dir = staging / "direct"
        direct_dir.mkdir(parents=True, exist_ok=True)
        base = source_url.rstrip("/")
        self._set_status(url=source_url, message=f"正在从 {host} 获取 SenseVoice 词表 tokens.txt…")
        tokens_path = direct_dir / "tokens.txt"
        tok_bytes, _ = self._stream_to_file(
            f"{base}/tokens.txt",
            tokens_path,
            base_bytes=0,
            percent_floor=1,
            percent_ceil=4,
        )
        if check_integrity:
            _verify_pinned_file_checksum(tokens_path)
        self._set_status(message=f"正在从 {host} 下载 SenseVoice INT8 模型权重…")
        model_path = direct_dir / "model.int8.onnx"
        mod_bytes, _ = self._stream_to_file(
            f"{base}/model.int8.onnx",
            model_path,
            base_bytes=tok_bytes,
            percent_floor=5,
            percent_ceil=97,
        )
        found = _find_model_pair(direct_dir)
        if found is None:
            raise VoicePluginError("invalid_model_archive", "模型文件下载不完整")
        if check_integrity:
            self._set_status(percent=98, message="正在校验模型文件 SHA-256 完整性…")
            _verify_default_model_checksums(found[1], found[2])
        return found[0], tok_bytes + mod_bytes

    def _run_download(self, candidates: list[str]) -> None:
        staging: Path | None = None
        mirror_errors: list[str] = []
        total_sources = len(candidates)
        try:
            self.models_root.mkdir(parents=True, exist_ok=True)
            staging = self.models_root / f".staging-{uuid4().hex[:8]}"
            staging.mkdir(parents=True, exist_ok=True)
            model_dir: Path | None = None
            downloaded = 0
            for idx, source_url in enumerate(candidates):
                host = _mirror_host_label(source_url)
                self._set_status(
                    state="downloading",
                    url=source_url,
                    percent=0,
                    downloadedBytes=0,
                    message=f"正在连接镜像源（{idx + 1}/{total_sources}，{host}）…",
                )
                attempt_staging = staging / f"try-{idx}"
                attempt_staging.mkdir(parents=True, exist_ok=True)
                try:
                    model_dir, downloaded = self._download_from_source(source_url, attempt_staging)
                    break
                except (*_DOWNLOAD_NETWORK_ERRORS, VoicePluginError, VoiceConfigError) as exc:
                    err_detail = str(getattr(exc, "message", None) or _format_network_error(exc))
                    entry = f"{host}: {err_detail}"
                    if entry not in mirror_errors:
                        mirror_errors.append(entry)
                    shutil.rmtree(attempt_staging, ignore_errors=True)
                    if idx + 1 < total_sources:
                        next_host = _mirror_host_label(candidates[idx + 1])
                        self._set_status(
                            state="downloading",
                            percent=0,
                            downloadedBytes=0,
                            message=f"镜像源 {host} 暂不可用，正在切换备用源（{idx + 2}/{total_sources}，{next_host}）…",
                        )

            if model_dir is None:
                summary = "；".join(mirror_errors) if mirror_errors else "未知网络错误"
                raise VoicePluginError(
                    "download_failed",
                    f"所有模型下载源（共 {total_sources} 个）均不可达，请检查网络或配置镜像地址：{summary}",
                )

            dest = self.models_root / _MANAGED_MODEL_DIR_NAME
            backup = self.models_root / f".backup-{uuid4().hex[:6]}"
            if dest.exists():
                os.replace(dest, backup)
            try:
                shutil.move(str(model_dir), str(dest))
                if self._on_ready_callback is not None:
                    self._on_ready_callback()
            except BaseException:
                if backup.exists() and not dest.exists():
                    os.replace(backup, dest)
                raise
            finally:
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)

            self._set_status(
                state="ready",
                percent=100,
                downloadedBytes=downloaded,
                message="SenseVoice 模型已就绪",
                error="",
            )
        except (VoicePluginError, VoiceConfigError) as exc:
            self._set_status(state="error", message="", error=exc.message)
        except OSError:
            self._set_status(state="error", message="", error="无法写入模型存储目录，请检查服务数据目录权限")
        except Exception:  # noqa: BLE001 - isolate background thread errors without leaking host paths
            self._set_status(state="error", message="", error="模型下载过程发生内部异常")
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)

    def delete_managed_model(self) -> bool:
        dest = self.models_root / _MANAGED_MODEL_DIR_NAME
        with self._lock:
            if self._status["state"] in ("downloading", "extracting"):
                raise VoicePluginError("download_in_progress", "模型正在下载中，请稍后再删除")
            removed = dest.exists()
            if removed:
                shutil.rmtree(dest, ignore_errors=True)
            if self._on_ready_callback is not None:
                self._on_ready_callback()
            self._status = {
                "state": "idle",
                "url": "",
                "downloadedBytes": 0,
                "totalBytes": 0,
                "percent": 0,
                "message": "",
                "error": "",
            }
            return removed


class SenseVoiceEngine:
    """Lazy-loading cached sherpa-onnx OfflineRecognizer for SenseVoice transcription."""

    def __init__(self, models_root: Path, *, plugin_root: Path | None = None) -> None:
        self.models_root = models_root
        self.plugin_root = plugin_root or _DEFAULT_PLUGIN_ROOT
        self._lock = threading.Lock()
        self._cache_key: tuple[str, str, str, bool, int] | None = None
        self._recognizer: Any | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._cache_key = None
            self._recognizer = None

    def _get_recognizer(self, settings: dict[str, Any]) -> Any:
        dep = check_dependency()
        if not dep["installed"]:
            raise VoicePluginError(
                "dependency_missing",
                "语音引擎依赖 sherpa-onnx 尚未安装或仍在自动安装中，请稍候重试。",
                needs_setup=True,
            )

        _, _, _, model_file, tokens_file = _resolve_model_paths(
            self.models_root,
            str(settings.get("customModelDir") or ""),
            plugin_root=self.plugin_root,
        )
        if model_file is None or tokens_file is None:
            raise VoicePluginError(
                "model_not_ready",
                "SenseVoice 本地模型尚未就绪或仍在后台自动下载中，请稍候重试。",
                needs_setup=True,
            )

        raw_lang = str(settings.get("language") or "auto").strip().lower()
        sv_lang = "" if raw_lang in ("", "auto") else raw_lang
        use_itn = bool(settings.get("useItn", True))
        num_threads = max(1, min(16, int(settings.get("numThreads") or 2)))
        key = (
            str(model_file),
            str(tokens_file),
            sv_lang,
            use_itn,
            num_threads,
        )

        with self._lock:
            if self._recognizer is not None and self._cache_key == key:
                return self._recognizer
            import sherpa_onnx  # type: ignore[import-not-found]

            recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_file),
                tokens=str(tokens_file),
                language=sv_lang,
                use_itn=use_itn,
                num_threads=num_threads,
                debug=False,
            )
            self._recognizer = recognizer
            self._cache_key = key
            return recognizer

    def transcribe(
        self,
        wav_bytes: bytes,
        *,
        settings: dict[str, Any],
        strip_tags: bool = True,
    ) -> dict[str, Any]:
        started = time.monotonic()
        samples, sample_rate = decode_wav_bytes(wav_bytes)
        duration_ms = int(round((len(samples) / sample_rate) * 1000))
        recognizer = self._get_recognizer(settings)

        waveform: Any = samples
        try:
            import numpy as np

            if not isinstance(samples, np.ndarray) or samples.dtype != np.float32:
                waveform = np.asarray(samples, dtype=np.float32)
        except ImportError:
            pass

        stream = recognizer.create_stream()
        stream.accept_waveform(sample_rate, waveform)
        recognizer.decode_stream(stream)
        raw_text = str(getattr(getattr(stream, "result", None), "text", "") or "")
        cleaned, meta = clean_sensevoice_text(raw_text, strip_tags=strip_tags)
        elapsed_ms = int(round((time.monotonic() - started) * 1000))

        return {
            "ok": True,
            "provider": "sensevoice",
            "text": cleaned,
            "rawText": raw_text,
            "detectedLanguage": meta.get("language", ""),
            "emotion": meta.get("emotion", ""),
            "event": meta.get("event", ""),
            "durationMs": duration_ms,
            "elapsedMs": elapsed_ms,
        }
