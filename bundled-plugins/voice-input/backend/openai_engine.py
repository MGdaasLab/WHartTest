"""Optional OpenAI-compatible remote STT backend (/audio/transcriptions)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from sensevoice_engine import VoicePluginError, clean_sensevoice_text, validate_wav_header
from stt_registry import check_resolved_host_safe, validate_openai_base_url


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect handler: never follow redirects or forward Authorization headers."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirect blocked ({code})",
            headers,
            fp,
        )


def build_safe_openai_opener() -> urllib.request.OpenerDirector:
    """Build a urllib opener that refuses HTTP redirects so Authorization/audio cannot leak."""
    return urllib.request.build_opener(_NoRedirectHandler())


def build_multipart_audio_body(
    wav_bytes: bytes,
    *,
    model: str,
    language: str = "",
    boundary: str | None = None,
) -> tuple[bytes, str]:
    """Encode an OpenAI-compatible `multipart/form-data` payload for `/audio/transcriptions`."""
    bnd = boundary or f"----wharttest-voice-{uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            (
                f"--{bnd}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode()
        )

    add_field("model", model)
    add_field("response_format", "json")
    clean_lang = str(language or "").strip()
    if clean_lang and clean_lang.lower() != "auto":
        add_field("language", clean_lang)

    parts.append(
        (
            f"--{bnd}\r\n"
            'Content-Disposition: form-data; name="file"; filename="recording.wav"\r\n'
            "Content-Type: audio/wav\r\n\r\n"
        ).encode()
    )
    parts.append(wav_bytes)
    parts.append(f"\r\n--{bnd}--\r\n".encode())

    body = b"".join(parts)
    content_type = f"multipart/form-data; boundary={bnd}"
    return body, content_type


def transcribe_openai_compatible(
    wav_bytes: bytes,
    *,
    settings: dict[str, Any],
    strip_tags: bool = True,
    opener: Any | None = None,
) -> dict[str, Any]:
    """Send WAV recording to `<baseUrl>/audio/transcriptions` and normalize transcript."""
    started = time.monotonic()
    _, _, _, _, duration_ms = validate_wav_header(wav_bytes)

    base_url = validate_openai_base_url(
        str(settings.get("baseUrl") or ""),
        field_name="OpenAI STT Base URL",
    )
    if opener is None:
        parsed = urlsplit(base_url)
        check_resolved_host_safe(
            parsed.hostname or "",
            parsed.port or 443,
            block_private=False,
            field_name="OpenAI STT Base URL",
        )

    model = str(settings.get("model") or "whisper-1").strip() or "whisper-1"
    language = str(settings.get("language") or "").strip()
    api_key = str(settings.get("apiKey") or "").strip()

    body, content_type = build_multipart_audio_body(
        wav_bytes,
        model=model,
        language=language,
    )
    headers = {
        "Content-Type": content_type,
        "Accept": "application/json",
        "User-Agent": "wharttest-voice-input/0.1",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    endpoint = f"{base_url}/audio/transcriptions"
    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    open_fn = opener or build_safe_openai_opener().open
    try:
        with open_fn(req, timeout=60) as resp:
            raw_resp = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            raise VoicePluginError(
                "remote_stt_redirect_blocked",
                f"远程 STT 服务返回重定向（HTTP {exc.code}），出于凭据安全策略已拒绝自动跟随重定向",
                needs_setup=True,
            ) from exc
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        raise VoicePluginError(
            "remote_stt_http_error",
            f"远程 STT 服务返回 HTTP {exc.code}: {detail or exc.reason}",
            needs_setup=exc.code in (401, 403, 404),
        ) from exc
    except urllib.error.URLError as exc:
        raise VoicePluginError(
            "remote_stt_network_error",
            f"无法连接远程 STT 服务: {exc.reason}",
            needs_setup=True,
        ) from exc

    raw_text = ""
    try:
        parsed_resp = json.loads(raw_resp)
        if isinstance(parsed_resp, dict):
            raw_text = str(parsed_resp.get("text") or "")
        elif isinstance(parsed_resp, str):
            raw_text = parsed_resp
    except ValueError:
        raw_text = raw_resp

    cleaned, meta = clean_sensevoice_text(raw_text, strip_tags=strip_tags)
    elapsed_ms = int(round((time.monotonic() - started) * 1000))
    return {
        "ok": True,
        "provider": "openai",
        "model": model,
        "text": cleaned,
        "rawText": raw_text,
        "detectedLanguage": meta.get("language", ""),
        "emotion": meta.get("emotion", ""),
        "event": meta.get("event", ""),
        "durationMs": duration_ms,
        "elapsedMs": elapsed_ms,
    }


def test_openai_provider(
    settings: dict[str, Any],
    *,
    opener: Any | None = None,
) -> dict[str, Any]:
    """Probe `<baseUrl>/models` with configured key without echoing any secret back."""
    base_url = validate_openai_base_url(
        str(settings.get("baseUrl") or ""),
        field_name="OpenAI STT Base URL",
    )
    if opener is None:
        parsed = urlsplit(base_url)
        check_resolved_host_safe(
            parsed.hostname or "",
            parsed.port or 443,
            block_private=False,
            field_name="OpenAI STT Base URL",
        )
    api_key = str(settings.get("apiKey") or "").strip()
    headers = {"Accept": "application/json", "User-Agent": "wharttest-voice-input/0.1"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(f"{base_url}/models", headers=headers, method="GET")
    open_fn = opener or build_safe_openai_opener().open
    try:
        with open_fn(req, timeout=8) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
        return {
            "ok": 200 <= status_code < 300,
            "provider": "openai",
            "statusCode": status_code,
            "message": "远程 STT 接口连通正常",
        }
    except urllib.error.HTTPError as exc:
        if 300 <= int(exc.code) < 400:
            return {
                "ok": False,
                "provider": "openai",
                "statusCode": int(exc.code),
                "message": f"远程 STT 服务返回重定向（HTTP {exc.code}），已拒绝自动跟随重定向",
            }
        return {
            "ok": False,
            "provider": "openai",
            "statusCode": int(exc.code),
            "message": f"远程 STT 服务返回 HTTP {exc.code}，请核对 Base URL 与 API Key",
        }
    except urllib.error.URLError as exc:
        return {
            "ok": False,
            "provider": "openai",
            "statusCode": 0,
            "message": f"无法连接远程 STT 服务: {exc.reason}",
        }
