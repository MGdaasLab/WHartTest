from __future__ import annotations

import asyncio
import pickle
import time
from pathlib import Path
from typing import Any

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_services.ai_gateway.model_catalog import (
    DEFAULT_MODEL_CATALOG_URL,
    ModelCatalogService,
    format_exact_token_count,
    parse_models_dev_payload,
)

SAMPLE_MODELS_DEV_API_PAYLOAD: dict[str, Any] = {
    # 第三方转售商 orcarouter 也收录了 qwen4-max：匹配只看模型 ID，
    # 多 provider 收录时按 provider 键名升序取首个（此处恰好 alibaba < orcarouter，与「官方」无关）
    "orcarouter": {
        "id": "orcarouter",
        "models": {
            "qwen/qwen4-max": {
                "id": "qwen/qwen4-max",
                "name": "Qwen4 Max (Reseller)",
                "reasoning": True,
                "tool_call": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 1_000_000, "output": 65_536},
            }
        },
    },
    "alibaba": {
        "id": "alibaba",
        "models": {
            "qwen4-max": {
                "id": "qwen4-max",
                "name": "Qwen4 Max",
                "reasoning": True,
                "reasoning_options": [
                    {"type": "effort", "values": ["none", "low", "high", "xhigh"]},
                    {"type": "budget_tokens", "min": 1, "max": 262_144},
                ],
                "tool_call": True,
                "modalities": {"input": ["text", "image", "video", "pdf"], "output": ["text"]},
                "limit": {"context": 1_000_000, "output": 262_144},
            },
            "qwen3-vl-plus": {
                "id": "qwen3-vl-plus",
                "name": "Qwen3-VL Plus",
                "reasoning": True,
                "reasoning_options": [{"type": "toggle"}, {"type": "budget_tokens"}],
                "tool_call": True,
                "modalities": {"input": ["text", "image", "video"], "output": ["text"]},
                "limit": {"context": 262_144, "output": 32_768},
            },
        },
    },
    "deepseek": {
        "id": "deepseek",
        "models": {
            "deepseek-flash": {
                "id": "deepseek-flash",
                "name": "DeepSeek V4.1 Flash 1017",
                "canonical_model_id": "deepseek/deepseek-v4.1-flash-1017",
                "reasoning": True,
                "reasoning_options": [
                    {"type": "toggle"},
                    {"type": "effort", "values": ["low", "high", "max"]},
                ],
                "tool_call": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 1_048_576, "output": 393_216},
            },
        },
    },
    "openai": {
        "id": "openai",
        "models": {
            "gpt-5.4-pro": {
                "id": "gpt-5.4-pro",
                "name": "GPT-5.4 Pro",
                "reasoning": True,
                "reasoning_options": [{"type": "effort", "values": ["medium", "high", "xhigh"]}],
                "tool_call": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 1_050_000, "output": 128_000},
            },
            "gpt-4o": {
                "id": "gpt-4o",
                "name": "GPT-4o",
                "reasoning": False,
                "tool_call": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 128_000, "output": 16_384},
            },
            "weird-overflow-model": {
                "id": "weird-overflow-model",
                "name": "Weird Overflow",
                "reasoning": False,
                "tool_call": False,
                "modalities": {"input": ["text"], "output": ["text"]},
                "limit": {"context": 32_000, "output": 999_999},
            },
        },
    },
    "google": {
        "id": "google",
        "models": {
            "gemini-embedding-001": {
                "id": "gemini-embedding-001",
                "type": "embedding",
                "name": "Gemini Embedding 001",
                "reasoning": False,
                "tool_call": False,
                "modalities": {"input": ["text"], "output": ["text"]},
                "limit": {"context": 2_048, "output": 768},
            },
        },
    },
}


def test_parse_and_match_models_dev_specs_by_model_id_across_providers() -> None:
    svc = ModelCatalogService(enable_remote=False)
    count = svc.load_from_payload(SAMPLE_MODELS_DEV_API_PAYLOAD)
    assert count == 8

    # 1. Qwen4 Max: alibaba 与 orcarouter 均收录，按 provider 键名升序取 alibaba（262144 输出）
    q4 = svc.lookup("qwen4-max", provider="Qwen")
    assert q4["found"] is True
    assert q4["matchedProvider"] == "alibaba"
    assert q4["contextWindow"] == "1M"
    assert q4["contextTokens"] == 1_000_000
    assert q4["maxOutput"] == 262_144
    assert q4["supportsVision"] is True
    assert q4["supportsTools"] is True
    assert q4["reasoningLevels"] == ["off", "low", "high", "xhigh"]
    assert q4["defaultReasoningLevel"] == "high"

    # 带 vendor 前缀同样命中同一目录条目
    q4_prefixed = svc.lookup("qwen/qwen4-max", provider="自定义网关")
    assert q4_prefixed["found"] is True
    assert q4_prefixed["matchedProvider"] == "alibaba"
    assert q4_prefixed["maxOutput"] == 262_144

    # 1b. 匹配只看模型 ID、不看服务商：任意 provider 名（含目录外自定义名与留空）结果完全一致
    for provider_name in ("Qwen", "orcarouter", "Moonshot", "完全自定义的服务商", ""):
        same = svc.lookup("qwen4-max", provider=provider_name)
        assert same["found"] is True, provider_name
        assert same["matchedProvider"] == "alibaba"
        assert same["maxOutput"] == 262_144

    # 2. 自定义服务商下的 deepseek-v4.1-flash（无日期后缀）与带日期后缀均通过 canonical_model_id 命中
    for candidate in ("deepseek-v4.1-flash", "deepseek-v4.1-flash-1017", "deepseek-v4-1-flash"):
        ds = svc.lookup(candidate, provider="自定义模型")
        assert ds["found"] is True, candidate
        assert ds["matchedProvider"] == "deepseek"
        assert ds["contextWindow"] == "1048576"  # 精确无损保留 1Mi
        assert ds["maxOutput"] == 393_216
        assert ds["supportsVision"] is True
        assert ds["reasoningLevels"] == ["off", "low", "high", "max"]
        assert ds["defaultReasoningLevel"] == "high"

    # 3. 仅 toggle / budget_tokens 的模型映射为四档 ["off", "low", "medium", "high"]
    vl = svc.lookup("qwen3-vl-plus", provider="Qwen")
    assert vl["found"] is True
    assert vl["contextWindow"] == "262144"
    assert vl["reasoningLevels"] == ["off", "low", "medium", "high"]
    assert vl["defaultReasoningLevel"] == "medium"

    # 4. 日期后缀剥离（YYYY-MM-DD）与非推理模型
    gpt4o_dated = svc.lookup("gpt-4o-2024-08-06", provider="OpenAI")
    assert gpt4o_dated["found"] is True
    assert gpt4o_dated["matchedModelId"] == "gpt-4o"
    assert gpt4o_dated["reasoning"] is False
    assert gpt4o_dated["reasoningLevels"] == ["off"]
    assert gpt4o_dated["defaultReasoningLevel"] == "off"

    # 5. 异常脏数据（output > context）被自动收口到 context 上限，确保推荐值必过自身校验
    weird = svc.lookup("weird-overflow-model", provider="OpenAI")
    assert weird["found"] is True
    assert weird["maxOutput"] == 32_000
    assert weird["supportsTools"] is False
    assert weird["supportsVision"] is False

    # 6. 向量模型识别
    emb = svc.lookup("gemini-embedding-001", provider="Google Gemini")
    assert emb["found"] is True
    assert emb["modelType"] == "embedding"
    assert emb["reasoningLevels"] == []
    assert emb["defaultReasoningLevel"] is None
    assert emb["supportsTools"] is False
    assert emb["supportsVision"] is False

    # 7. 未收录模型返回 found=False（绝不抛错）
    miss = svc.lookup("corp-private-llm-v9", provider="自定义")
    assert miss == {"found": False, "source": "models.dev", "catalogReady": True}

    # 8. 同时兼容 provider-agnostic 的 models.json 扁平结构
    flat = parse_models_dev_payload(
        {
            "alibaba/qwen4-max": {
                "id": "alibaba/qwen4-max",
                "name": "Qwen4 Max",
                "reasoning": True,
                "tool_call": True,
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "limit": {"context": 1_000_000, "output": 262_144},
            }
        }
    )
    assert flat["alibaba"]["qwen4-max"]["maxOutput"] == 262_144
    assert format_exact_token_count(1_000_000) == "1M"
    assert format_exact_token_count(128_000) == "128K"
    assert format_exact_token_count(1_048_576) == "1048576"


def test_lookup_by_model_id_only_with_deterministic_provider_tiebreak() -> None:
    """只按模型 ID 跨服务商匹配：任一 provider 收录即命中；同一模型多 provider 收录时
    按 provider 键名升序取首个（确定性，不随刷新漂移），与用户配置的服务商名无关。"""
    payload: dict[str, Any] = {
        # provider 键名升序 aaa-cloud < beta-cloud < zzz-cloud：
        # 多 provider 收录 nova-x1 时恒取 aaa-cloud 的条目——即便它是规格更低的转售商（无任何官方优先）
        "zzz-cloud": {
            "id": "zzz-cloud",
            "models": {
                "nova-x1": {
                    "id": "nova-x1",
                    "name": "Nova X1 (Premium)",
                    "reasoning": True,
                    "tool_call": True,
                    "modalities": {"input": ["text"], "output": ["text"]},
                    "limit": {"context": 512_000, "output": 128_000},
                }
            },
        },
        "aaa-cloud": {
            "id": "aaa-cloud",
            "models": {
                "nova-x1": {
                    "id": "nova-x1",
                    "name": "Nova X1 (Reseller)",
                    "reasoning": False,
                    "tool_call": True,
                    "modalities": {"input": ["text"], "output": ["text"]},
                    "limit": {"context": 64_000, "output": 8_192},
                }
            },
        },
        "beta-cloud": {
            "id": "beta-cloud",
            "models": {
                "solo-7b": {
                    "id": "solo-7b",
                    "name": "Solo 7B",
                    "reasoning": False,
                    "tool_call": False,
                    "modalities": {"input": ["text"], "output": ["text"]},
                    "limit": {"context": 32_768, "output": 4_096},
                }
            },
        },
    }
    svc = ModelCatalogService(enable_remote=False)
    svc.load_from_payload(payload)

    # 多 provider 收录同一模型 ID：无论配置哪个服务商（收录方/未收录方/留空），都取键名最小的 aaa-cloud
    for provider_name in ("zzz-cloud", "aaa-cloud", "OpenAI", "完全自定义", ""):
        hit = svc.lookup("nova-x1", provider=provider_name)
        assert hit["found"] is True, provider_name
        assert hit["matchedProvider"] == "aaa-cloud"
        assert hit["matchedModelId"] == "nova-x1"
        assert hit["name"] == "Nova X1 (Reseller)"
        assert hit["contextTokens"] == 64_000
        assert hit["maxOutput"] == 8_192
        assert hit["reasoning"] is False

    # 跨服务商回归：模型仅收录在 beta-cloud，用户配置其它服务商仍能拿到推荐
    cross = svc.lookup("solo-7b", provider="OpenAI")
    assert cross["found"] is True
    assert cross["matchedProvider"] == "beta-cloud"
    assert cross["maxOutput"] == 4_096

    # 匹配不到（目录中没有该模型 ID）依旧无推荐
    miss = svc.lookup("ghost-model", provider="aaa-cloud")
    assert miss == {"found": False, "source": "models.dev", "catalogReady": True}


@pytest.mark.asyncio
async def test_catalog_disk_cache_single_flight_and_failure_cooldown(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache" / "models-dev-catalog.json"
    fetch_calls = 0

    async def _slow_fetcher(url: str, timeout: float) -> dict[str, Any]:
        nonlocal fetch_calls
        _ = (url, timeout)
        fetch_calls += 1
        await asyncio.sleep(0.03)
        return SAMPLE_MODELS_DEV_API_PAYLOAD

    svc = ModelCatalogService(
        cache_path=cache_file,
        source_url="https://models.dev/api.json",
        ttl_seconds=3600.0,
        fetcher=_slow_fetcher,
    )

    # 1. 无缓存时并发按需查询立即返回 found=False（绝不阻塞请求等外网），且只排队一次后台拉取（单飞去重）；
    #    后台拉取完成后原子写入本地缓存，之后的查询直接命中。
    res_a, res_b = await asyncio.gather(
        svc.lookup_async("qwen4-max", provider="Qwen"),
        svc.lookup_async("gpt-5.4-pro", provider="OpenAI"),
    )
    assert res_a == {"found": False, "source": "models.dev", "catalogReady": False}
    assert res_b == {"found": False, "source": "models.dev", "catalogReady": False}
    bg_task = svc._bg_oneshot_task
    assert bg_task is not None
    await bg_task
    assert fetch_calls == 1
    assert cache_file.is_file()
    hit_a = await svc.lookup_async("qwen4-max", provider="Qwen")
    hit_b = await svc.lookup_async("gpt-5.4-pro", provider="OpenAI")
    assert hit_a["found"] is True and hit_a["maxOutput"] == 262_144
    assert hit_b["found"] is True and hit_b["maxOutput"] == 128_000

    # 2. 进程重启后直接从本地磁盘缓存冷启动命中，0 次外网请求
    async def _never_fetch(url: str, timeout: float) -> dict[str, Any]:
        raise AssertionError(f"should have served from fresh disk cache: {url} {timeout}")

    restarted = ModelCatalogService(
        cache_path=cache_file,
        source_url="https://models.dev/api.json",
        ttl_seconds=3600.0,
        fetcher=_never_fetch,
    )
    warm = await restarted.lookup_async("qwen4-max", provider="Qwen")
    assert warm["found"] is True and warm["contextWindow"] == "1M"
    assert restarted._bg_oneshot_task is None

    # 3. 远端不可达时静默降级并进入失败冷却：查询同样立即返回；在途与冷却期内都不再重复排队拉取
    fail_calls = 0

    async def _failing_fetcher(url: str, timeout: float) -> dict[str, Any]:
        nonlocal fail_calls
        _ = (url, timeout)
        fail_calls += 1
        raise RuntimeError("offline intranet")

    offline = ModelCatalogService(
        cache_path=tmp_path / "missing-cache.json",
        source_url="https://models.dev/api.json",
        ttl_seconds=3600.0,
        fetcher=_failing_fetcher,
        failure_cooldown_seconds=60.0,
    )
    miss1 = await offline.lookup_async("qwen4-max", provider="Qwen")
    miss2 = await offline.lookup_async("qwen4-max", provider="Qwen")  # 首次后台拉取在途
    offline_bg = offline._bg_oneshot_task
    assert offline_bg is not None
    await offline_bg
    miss3 = await offline.lookup_async("qwen4-max", provider="Qwen")  # 失败冷却期内
    assert fail_calls == 1
    assert miss1 == miss2 == miss3 == {
        "found": False,
        "source": "models.dev",
        "catalogReady": False,
    }

    # 4. 显式传 source_url="off" 时彻底关闭外网请求
    disabled = ModelCatalogService(source_url="off", fetcher=_failing_fetcher)
    assert await disabled.refresh_async(force=True) is False
    assert fail_calls == 1

    # 5. 定时同步 start()/stop() 正常启动和优雅退出
    svc._fetched_at = time.time() - 10.0
    await svc.start()
    await svc.stop()


@pytest.mark.asyncio
async def test_lookup_async_never_blocks_when_remote_catalog_hangs(tmp_path: Path) -> None:
    """WHTEST-812：无磁盘缓存且远端挂起时，按需查询必须立即返回 found=False，而不是同步等待拉取超时。"""
    never_released = asyncio.Event()

    async def _hanging_fetcher(url: str, timeout: float) -> dict[str, Any]:
        _ = (url, timeout)
        await never_released.wait()
        return SAMPLE_MODELS_DEV_API_PAYLOAD

    svc = ModelCatalogService(
        cache_path=tmp_path / "missing-cache.json",
        source_url="https://models.dev/api.json",
        ttl_seconds=3600.0,
        fetcher=_hanging_fetcher,
    )
    try:
        miss = await asyncio.wait_for(svc.lookup_async("qwen4-max", provider="Qwen"), timeout=1.0)
        assert miss == {"found": False, "source": "models.dev", "catalogReady": False}
        # 后台拉取仍在途（未被请求等待），stop() 能把它优雅取消
        assert svc._bg_oneshot_task is not None and not svc._bg_oneshot_task.done()
    finally:
        await svc.stop()
    assert svc._bg_oneshot_task is None


def test_catalog_source_defaults_to_mirror_and_explicit_off_disables() -> None:
    """服务层默认源是内置 GitHub 镜像；显式传 None / "off" 或内存模式才彻底关闭远端。"""
    assert DEFAULT_MODEL_CATALOG_URL == "https://raw.githubusercontent.com/duanxiangchun/models/main/api.json"
    assert ModelCatalogService()._source_url == DEFAULT_MODEL_CATALOG_URL
    assert ModelCatalogService(source_url=None)._source_url is None
    assert ModelCatalogService(source_url="off")._source_url is None
    # 内存模式（单测 / 演示）一律不开外网
    assert ModelCatalogService(enable_remote=False)._source_url is None


def test_lifecycle_wiring_restores_catalog_url_env_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归（J1dwnddMKqVt5FGg）：控制面接线保留 WHARTTEST_MODEL_CATALOG_URL 运维开关。

    未设置 / 空串走内置默认镜像；off 等禁用标记彻底关闭远端同步（离线 / 内网部署）；
    其余值作为内网 / 自建镜像地址透传。
    """
    from wharttest_server.runtime.lifecycle_loader import model_catalog_source_kwargs

    monkeypatch.delenv("WHARTTEST_MODEL_CATALOG_URL", raising=False)
    assert model_catalog_source_kwargs() == {}
    assert ModelCatalogService(**model_catalog_source_kwargs())._source_url == DEFAULT_MODEL_CATALOG_URL

    monkeypatch.setenv("WHARTTEST_MODEL_CATALOG_URL", "  ")
    assert model_catalog_source_kwargs() == {}

    monkeypatch.setenv("WHARTTEST_MODEL_CATALOG_URL", "off")
    assert ModelCatalogService(**model_catalog_source_kwargs())._source_url is None

    monkeypatch.setenv("WHARTTEST_MODEL_CATALOG_URL", "http://intra-mirror.corp/models/api.json")
    assert model_catalog_source_kwargs() == {"source_url": "http://intra-mirror.corp/models/api.json"}
    assert (
        ModelCatalogService(**model_catalog_source_kwargs())._source_url
        == "http://intra-mirror.corp/models/api.json"
    )


def test_http_catalog_lookup_route_auth_and_gateway_pickle_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    rt.model_catalog.load_from_payload(SAMPLE_MODELS_DEV_API_PAYLOAD)

    # CoreAiGatewayService 保持纯粹可 pickle，不挂载目录服务或 asyncio 锁
    assert pickle.loads(pickle.dumps(rt.core.ai_gateway)) is not None

    with TestClient(app) as client:
        # 未登录返回 401
        unauth = client.get("/api/v1/ai/models/catalog/lookup?modelId=qwen4-max&provider=Qwen")
        assert unauth.status_code == 401

        login = client.post("/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"})
        assert login.status_code == 200

        hit = client.get("/api/v1/ai/models/catalog/lookup", params={"modelId": "qwen4-max", "provider": "Qwen"})
        assert hit.status_code == 200
        body = hit.json()
        assert body["found"] is True
        assert body["contextWindow"] == "1M"
        assert body["maxOutput"] == 262_144
        assert body["supportsVision"] is True
        assert body["supportsTools"] is True
        assert body["reasoningLevels"] == ["off", "low", "high", "xhigh"]

        empty = client.get("/api/v1/ai/models/catalog/lookup", params={"modelId": "   "})
        assert empty.status_code == 200
        assert empty.json()["found"] is False

        unknown = client.get("/api/v1/ai/models/catalog/lookup", params={"modelId": "nonexistent-local-7b"})
        assert unknown.status_code == 200
        assert unknown.json() == {"found": False, "source": "models.dev", "catalogReady": True}


@pytest.mark.asyncio
async def test_whtest_816_annotate_recommended_max_output_only_adds_recommendation_never_clamps() -> None:
    """WHTEST-816：列表只补 models.dev 推荐值 ``recommendedMaxOutput``，记录自己的 ``maxOutput`` 原样保留
    （服务商硬上限移除后「跟着模型配置走」，不夹不拦）；目录未命中 / 向量模型不补字段，入参不被修改。"""
    svc = ModelCatalogService(enable_remote=False)
    svc.load_from_payload(SAMPLE_MODELS_DEV_API_PAYLOAD)
    items: list[dict[str, Any]] = [
        {"id": "gpt4o-high", "modelType": "chat", "provider": "OpenAI", "modelId": "gpt-4o", "maxOutput": 65_536},
        {"id": "gpt4o-ok", "modelType": "chat", "provider": "OpenAI", "modelId": "gpt-4o", "maxOutput": 16_384},
        # 服务商与目录不一致（gpt-4o 只收录在 openai 下）：只按模型 ID 匹配仍补推荐
        {"id": "gpt4o-cross", "modelType": "chat", "provider": "自定义网关", "modelId": "gpt-4o", "maxOutput": 65_536},
        {"id": "unknown", "modelType": "chat", "provider": "自定义", "modelId": "corp-private-llm-v9", "maxOutput": 65_536},
        {
            "id": "emb",
            "modelType": "embedding",
            "provider": "Google Gemini",
            "modelId": "gemini-embedding-001",
            "maxOutput": 768,
        },
    ]

    out = await svc.annotate_recommended_max_output(items)

    assert out[0] == {**items[0], "recommendedMaxOutput": 16_384}
    assert out[0]["maxOutput"] == 65_536  # 超出推荐值也不夹，管理员在列表上看见提示后自行决定
    assert out[1]["recommendedMaxOutput"] == 16_384
    assert out[2] == {**items[2], "recommendedMaxOutput": 16_384}  # 跨服务商命中 openai 的 gpt-4o 推荐
    assert "recommendedMaxOutput" not in out[3]
    assert "recommendedMaxOutput" not in out[4]
    assert all("recommendedMaxOutput" not in item for item in items)
    assert out is not items and out[0] is not items[0]

    # 目录为空（离线且无缓存）时整列原样返回，绝不抛错
    empty = ModelCatalogService(enable_remote=False)
    assert await empty.annotate_recommended_max_output([dict(items[0])]) == [items[0]]


def test_whtest_816_model_list_carries_recommendation_but_keeps_configured_max_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """WHTEST-816：存量误配记录（gpt-4o 填了 65536、实际推荐 16384）在 ``GET /api/v1/ai/models`` 里原样返回
    ``maxOutput=65536``（不夹到推荐值），只额外带 ``recommendedMaxOutput`` 给前端醒目提示；目录未命中的记录不带该字段。"""
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path / "storage"))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime
    rt.model_catalog.load_from_payload(SAMPLE_MODELS_DEV_API_PAYLOAD)
    rt.core.ai_gateway._models["legacy-gpt4o"] = {
        "id": "legacy-gpt4o",
        "name": "Legacy GPT-4o Overflow",
        "provider": "OpenAI",
        "vendor": "openai-completions",
        "modelId": "gpt-4o",
        "modelType": "chat",
        "baseUrl": "https://api.openai.com/v1",
        "apiKey": "sk-openai-12345678",
        "contextWindow": "128K",
        "maxOutput": 65_536,
        "enabled": True,
        "isDefault": False,
        "reasoningLevels": ["off"],
        "defaultReasoningLevel": "off",
    }
    rt.core.ai_gateway._models["custom-llm"] = {
        "id": "custom-llm",
        "name": "Corp Private LLM",
        "provider": "自定义",
        "vendor": "openai-completions",
        "modelId": "corp-private-llm-v9",
        "modelType": "chat",
        "baseUrl": "https://llm.corp.example/v1",
        "apiKey": "sk-corp-12345678",
        "contextWindow": "128K",
        "maxOutput": 65_536,
        "enabled": True,
        "isDefault": False,
        "reasoningLevels": ["off"],
        "defaultReasoningLevel": "off",
    }

    with TestClient(app) as client:
        unauth = client.get("/api/v1/ai/models")
        assert unauth.status_code == 401
        login = client.post("/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"})
        assert login.status_code == 200

        items = client.get("/api/v1/ai/models").json()["items"]
        gpt4o = next(m for m in items if m["id"] == "legacy-gpt4o")
        assert gpt4o["maxOutput"] == 65_536
        assert gpt4o["recommendedMaxOutput"] == 16_384
        custom = next(m for m in items if m["id"] == "custom-llm")
        assert custom["maxOutput"] == 65_536
        assert "recommendedMaxOutput" not in custom

        # 项目作用域列表走同一份补充逻辑，响应形状一致
        scoped = client.get("/api/v1/ai/models", params={"project_scope": "true"}).json()["items"]
        scoped_gpt4o = next((m for m in scoped if m["id"] == "legacy-gpt4o"), None)
        if scoped_gpt4o is not None:
            assert scoped_gpt4o["maxOutput"] == 65_536
            assert scoped_gpt4o["recommendedMaxOutput"] == 16_384
