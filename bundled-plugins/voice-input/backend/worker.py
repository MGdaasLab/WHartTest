"""Component 3 (api-speech-to-text): T1 JSON-RPC 2.0 stdio worker for WHartTest Voice Input."""

from __future__ import annotations

import base64
import binascii
import json
import os
import sys
from typing import Any

from openai_engine import test_openai_provider, transcribe_openai_compatible
from sensevoice_engine import (
    ModelDownloadManager,
    SenseVoiceEngine,
    VoicePluginError,
    check_dependency,
    inspect_model,
)
from stt_registry import VoiceConfigError, VoiceConfigStore

PLUGIN_ID = "com.wharttest.voice-input"
PLUGIN_VERSION = "0.1.0"
MAX_AUDIO_BYTES = 10 * 1024 * 1024  # 10 MB WAV cap per utterance
MAX_AUDIO_BASE64_CHARS = ((MAX_AUDIO_BYTES + 2) // 3) * 4 + 64
RPC_TIMEOUT_SECONDS = 90


class VoiceInputRuntime:
    """In-worker coordinator binding STT registry, local SenseVoice, and remote OpenAI backend."""

    def __init__(self, store: VoiceConfigStore | None = None) -> None:
        self.store = store or VoiceConfigStore()
        self.engine = SenseVoiceEngine(self.store.models_dir)
        self.downloads = ModelDownloadManager(
            self.store.models_dir,
            on_ready_callback=self.engine.invalidate,
        )

    def build_status(self, tenant: str = "t-1") -> dict[str, Any]:
        cfg = self.store.get(tenant)
        pub = self.store.public_view(cfg)
        dep = check_dependency()
        model = inspect_model(
            self.store.models_dir,
            str(cfg["sensevoice"].get("customModelDir") or ""),
        )
        dl = self.downloads.status()
        comps = cfg["components"]
        master_on = bool(cfg["enabled"])
        active_provider = cfg["activeProvider"]

        sensevoice_ready = bool(dep["installed"] and model["ready"])
        openai_ready = bool(cfg["openai"].get("baseUrl"))
        provider_ready = sensevoice_ready if active_provider == "sensevoice" else openai_ready

        composer_enabled = bool(
            master_on
            and comps["speechToText"]
            and comps["apiSpeechToText"]
            and comps["chatVoiceInput"]
        )

        components_list = [
            {
                "id": "speech-to-text",
                "configKey": "speechToText",
                "title": "语音识别",
                "titleEn": "Speech Recognition",
                "packageName": "@wharttest/voice-speech-to-text",
                "description": "管理语音识别服务，并选择识别服务。",
                "descriptionEn": "Manage speech-to-text providers and select the active backend.",
                "enabled": bool(comps["speechToText"]),
                "status": (
                    "disabled"
                    if not (master_on and comps["speechToText"])
                    else ("ready" if provider_ready else "needs_setup")
                ),
            },
            {
                "id": "speech-to-text-sensevoice",
                "configKey": "sensevoice",
                "title": "SenseVoice 本地识别",
                "titleEn": "SenseVoice Local ASR",
                "packageName": "@wharttest/voice-sensevoice-local",
                "description": "使用本机 SenseVoice 将录音转写为文字。",
                "descriptionEn": "Transcribe recordings locally using SenseVoice ONNX.",
                "enabled": bool(comps["sensevoice"]),
                "status": (
                    "disabled"
                    if not (master_on and comps["sensevoice"])
                    else ("ready" if sensevoice_ready else "needs_setup")
                ),
            },
            {
                "id": "api-speech-to-text",
                "configKey": "apiSpeechToText",
                "title": "语音转写接口",
                "titleEn": "Speech-to-Text API",
                "packageName": "@wharttest/voice-api-speech-to-text",
                "description": "为浏览器提供录音转写接口。",
                "descriptionEn": "Expose the browser-facing audio transcription endpoint.",
                "enabled": bool(comps["apiSpeechToText"]),
                "status": (
                    "disabled"
                    if not (master_on and comps["apiSpeechToText"])
                    else ("ready" if comps["speechToText"] and provider_ready else "needs_setup")
                ),
            },
            {
                "id": "chat-voice-input",
                "configKey": "chatVoiceInput",
                "title": "录音输入",
                "titleEn": "Composer Voice Input",
                "packageName": "@wharttest/voice-chat-composer",
                "description": "录制语音并转写为文字填入输入框，可按需开启自动发送与持续对话。",
                "descriptionEn": "Record speech and transcribe into the composer (optional auto-send & continuous mode).",
                "enabled": bool(comps["chatVoiceInput"]),
                "status": (
                    "disabled"
                    if not (master_on and comps["chatVoiceInput"])
                    else ("ready" if composer_enabled and provider_ready else "needs_setup")
                ),
            },
        ]

        return {
            "ok": True,
            "plugin": {
                "id": PLUGIN_ID,
                "name": "语音输入",
                "nameEn": "Voice Input",
                "version": PLUGIN_VERSION,
                "badge": "experimental",
            },
            "enabled": master_on,
            "composerEnabled": composer_enabled,
            "activeProvider": active_provider,
            "providerReady": provider_ready,
            "components": components_list,
            "sensevoice": {
                "dependency": dep,
                "model": model,
                "download": dl,
                "settings": pub["sensevoice"],
            },
            "openai": pub["openai"],
            "composer": pub["composer"],
            "endpoint": {
                "path": f"/api/v1/x/{PLUGIN_ID}/transcribe",
                "timeoutSeconds": RPC_TIMEOUT_SECONDS,
            },
        }

    def handle_invoke(self, action: str, payload: dict[str, Any], *, tenant: str) -> dict[str, Any]:
        segments = [seg for seg in str(action or "").split("/") if seg]
        if any(seg in (".", "..") for seg in segments):
            raise ValueError("Invalid voice-input action path")
        norm = "/".join(segments).lower() or "status"

        if norm in ("status", "index"):
            return self.build_status(tenant)

        if norm == "setup":
            cfg = self.store.get(tenant)
            if not cfg["enabled"] or cfg["activeProvider"] != "sensevoice" or not cfg["components"]["sensevoice"]:
                return {"ok": True, "state": "ready", "skipped": True}
            model = inspect_model(
                self.store.models_dir,
                str(cfg["sensevoice"].get("customModelDir") or ""),
            )
            if model["ready"]:
                return {"ok": True, "state": "ready", "model": model}
            url_to_use = str(cfg["sensevoice"].get("downloadUrl") or "")
            try:
                job = self.downloads.start_download(url_to_use)
            except VoiceConfigError as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
            return {"ok": True, "state": "downloading", "job": job, "model": model}

        if norm == "config/update":
            try:
                self.store.update(tenant, payload)
                self.engine.invalidate()
            except VoiceConfigError as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
            return self.build_status(tenant)

        if norm == "model/status":
            cfg = self.store.get(tenant)
            return {
                "ok": True,
                "dependency": check_dependency(),
                "model": inspect_model(
                    self.store.models_dir,
                    str(cfg["sensevoice"].get("customModelDir") or ""),
                ),
                "download": self.downloads.status(),
            }

        if norm == "model/download":
            raw_url = str(payload.get("url") or "").strip()
            cfg = self.store.get(tenant)
            url_to_use = raw_url or str(cfg["sensevoice"].get("downloadUrl") or "")
            try:
                if raw_url:
                    self.store.update(tenant, {"sensevoice": {"downloadUrl": raw_url}})
                job = self.downloads.start_download(url_to_use)
            except VoiceConfigError as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
            return {
                "ok": True,
                "job": job,
                "model": inspect_model(
                    self.store.models_dir,
                    str(cfg["sensevoice"].get("customModelDir") or ""),
                ),
            }

        if norm == "model/delete":
            try:
                removed = self.downloads.delete_managed_model()
            except VoicePluginError as exc:
                return {"ok": False, "code": exc.code, "message": exc.message}
            cfg = self.store.get(tenant)
            return {
                "ok": True,
                "removed": removed,
                "model": inspect_model(
                    self.store.models_dir,
                    str(cfg["sensevoice"].get("customModelDir") or ""),
                ),
            }

        if norm == "provider/test":
            cfg = self.store.get(tenant)
            target = str(payload.get("provider") or cfg["activeProvider"]).strip().lower()
            if target == "openai":
                try:
                    return test_openai_provider(cfg["openai"])
                except VoiceConfigError as exc:
                    return {"ok": False, "provider": "openai", "message": exc.message}
            dep = check_dependency()
            if not dep["installed"]:
                return {
                    "ok": False,
                    "provider": "sensevoice",
                    "code": "dependency_missing",
                    "needsSetup": True,
                    "message": "sherpa-onnx 未安装，请先在「系统设置 → 环境依赖」安装 sherpa-onnx。",
                }
            model = inspect_model(
                self.store.models_dir,
                str(cfg["sensevoice"].get("customModelDir") or ""),
            )
            if not model["ready"]:
                return {
                    "ok": False,
                    "provider": "sensevoice",
                    "code": "model_not_ready",
                    "needsSetup": True,
                    "message": "SenseVoice ONNX 模型文件未就绪，请先下载或指定本地模型目录。",
                }
            return {
                "ok": True,
                "provider": "sensevoice",
                "message": "SenseVoice 本地识别环境与模型就绪",
            }

        if norm == "transcribe":
            return self._handle_transcribe(payload, tenant=tenant)

        raise ValueError(f"Unknown voice-input action: {action!r}")

    def _handle_transcribe(self, payload: dict[str, Any], *, tenant: str) -> dict[str, Any]:
        cfg = self.store.get(tenant)
        comps = cfg["components"]
        if not cfg["enabled"] or not comps["speechToText"] or not comps["apiSpeechToText"]:
            return {
                "ok": False,
                "code": "component_disabled",
                "needsSetup": True,
                "message": "语音转写服务已停用，请在「语音输入」插件页开启对应组件。",
            }

        audio_b64 = payload.get("audioBase64")
        if not isinstance(audio_b64, str) or not audio_b64.strip():
            return {"ok": False, "code": "invalid_audio", "message": "缺少 audioBase64 音频数据"}
        cleaned_b64 = audio_b64.strip()
        if len(cleaned_b64) > MAX_AUDIO_BASE64_CHARS:
            return {
                "ok": False,
                "code": "audio_too_large",
                "message": "音频文件超过 10MB 上限，请缩短单次录音时长",
            }

        try:
            wav_bytes = base64.b64decode(cleaned_b64, validate=True)
        except (binascii.Error, ValueError):
            return {"ok": False, "code": "invalid_audio", "message": "audioBase64 不是有效的 Base64 编码"}

        if len(wav_bytes) > MAX_AUDIO_BYTES:
            return {
                "ok": False,
                "code": "audio_too_large",
                "message": "音频文件超过 10MB 上限，请缩短单次录音时长",
            }

        strip_tags = bool(cfg["composer"].get("autoStripTags", True))
        provider = cfg["activeProvider"]
        try:
            if provider == "openai":
                return transcribe_openai_compatible(
                    wav_bytes,
                    settings=cfg["openai"],
                    strip_tags=strip_tags,
                )
            if not comps["sensevoice"]:
                return {
                    "ok": False,
                    "code": "component_disabled",
                    "needsSetup": True,
                    "message": "SenseVoice 本地识别组件已关闭，请开启或切换其他识别服务。",
                }
            return self.engine.transcribe(
                wav_bytes,
                settings=cfg["sensevoice"],
                strip_tags=strip_tags,
            )
        except (VoicePluginError, VoiceConfigError) as exc:
            return {
                "ok": False,
                "code": exc.code,
                "needsSetup": bool(getattr(exc, "needs_setup", False)),
                "message": exc.message,
            }


def _reply(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    runtime = VoiceInputRuntime()
    capability_token: str | None = None

    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            _reply({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue

        req_id = req.get("id")
        method = str(req.get("method") or "")
        params: dict[str, Any] = req.get("params") or {}

        if method == "hello":
            proto = str(params.get("protocolVersion") or "wharttest.rpc/1")
            if proto not in ("wharttest.rpc/1", "wharttest.rpc/0"):
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "status": "deny",
                            "pluginVersion": PLUGIN_VERSION,
                            "methods": [],
                            "pid": os.getpid(),
                            "reason": f"protocol_version_mismatch: {proto}",
                        },
                    }
                )
                continue
            capability_token = str(params.get("capabilityToken") or "") or None
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "status": "accept",
                        "pluginVersion": PLUGIN_VERSION,
                        "methods": ["hello", "health", "invoke", "renew", "shutdown"],
                        "pid": os.getpid(),
                    },
                }
            )
        elif method in ("health", "ping"):
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "ok": True,
                        "pid": os.getpid(),
                        "transport": "jsonrpc/stdio",
                        "protocolVersion": "wharttest.rpc/1",
                        "hasToken": capability_token is not None,
                    },
                }
            )
        elif method == "renew":
            new_token = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(new_token, str) and new_token:
                capability_token = new_token
            _reply({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True, "renewed": True}})
        elif method == "invoke":
            refreshed = params.get("capabilityToken") or params.get("capability_token")
            if isinstance(refreshed, str) and refreshed:
                capability_token = refreshed
            action = str(params.get("action") or "status")
            payload = params.get("payload") if isinstance(params.get("payload"), dict) else {}
            tenant = str(params.get("tenant") or "t-1")
            try:
                res = runtime.handle_invoke(action, payload, tenant=tenant)
                _reply({"jsonrpc": "2.0", "id": req_id, "result": res})
            except ValueError as exc:
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": str(exc)},
                    }
                )
            except Exception as exc:  # noqa: BLE001
                # Log full detail to stderr (captured by host logs), never echo server paths to callers.
                print(f"[voice-input] unhandled invoke error ({type(exc).__name__}): {exc}", file=sys.stderr, flush=True)
                _reply(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32603, "message": "Worker internal error"},
                    }
                )
        elif method == "shutdown":
            _reply({"jsonrpc": "2.0", "id": req_id, "result": {"ok": True}})
            break
        else:
            _reply(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


if __name__ == "__main__":
    main()
