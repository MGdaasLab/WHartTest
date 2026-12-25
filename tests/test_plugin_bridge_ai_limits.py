"""`host.ai.complete` quotas and limits are a platform-wide, documented decision.

WHTEST-806: the rate-limit values live in `wharttest_server.plugin_bridge_routes` and apply to every
active plugin (never per plugin). MR !257 raised them 12→30 / 20→45 for multi-dimension concurrent
document reviews without declaring it; the product decision is to keep the raised values for all
plugins and document the scope in docs/FRONTEND-PLUGIN-CONTRACT.md.

WHTEST-848: prompt/system/output limits are model-driven (`resolve_bridge_ai_limits` follows the
platform's model configuration). MR !290 replaced the fixed 32000/4000/8192 constants with that
derivation but left the old constants behind as dead code while the test and doc still cited them as
"fallback baselines". The tests below pin the real derivation branch by branch so any drift fails CI
and forces a conscious doc update.

WHTEST-853: MR !290 also retired the Plugin Studio draft-preview constants (8000 / 2000 / 1024) so that
drafts share the installed-plugin per-request limits. Product decision: keep that (drafts follow the
active model exactly like installed plugins) and make it explicit here and in the contract instead of
leaving it as an undeclared change; the draft path's cost guard is its much stricter call quota.

WHTEST-1087: the enlarged draft limits multiplied the per-user per-minute token cost ceiling ~16.5x
while the 6/10 call quotas stayed from the 1K-output era. Ruling (docs/FRONTEND-PLUGIN-CONTRACT.md):
keep the model-driven per-request limits as declared design, and add a fail-closed per-user token
budget (128,000 tokens / 60s across all drafts) reserved at admission from the call's worst-case cost
(estimated input chars / 1.5 rounded up + effective maxTokens). The tests below pin both layers.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import wharttest_server
from fastapi.testclient import TestClient
from wharttest_contracts import CreateSessionInput, RuntimeEvent, ServiceError, TurnInput
from wharttest_server import plugin_studio_routes
from wharttest_server.plugin_bridge_routes import (
    _AI_RATE_LIMIT,
    _AI_USER_GLOBAL_LIMIT,
    _DEFAULT_AI_CONCURRENCY,
    _DEFAULT_CONTEXT_WINDOW_TOKENS,
    _DEFAULT_HARD_PROMPT_CAP_CHARS,
    _MAX_AI_CONCURRENCY,
    _MIN_PROMPT_CHARS,
    _RATE_WINDOW_SECONDS,
    _resolve_hard_prompt_cap,
    _SlidingWindowLimiter,
    resolve_bridge_ai_limits,
)

_RATE_LIMITED = "plugin_ai_rate_limited"
_ENV_HARD_CAP = "WHARTTEST_BRIDGE_AI_MAX_PROMPT_CHARS"

# The default budget every plugin receives when the model declares nothing (also what
# `install_dispatch` injects as `_host.aiLimits` when model resolution fails): a 128K window,
# 16,000 output tokens.
_DEFAULT_LIMITS = (128_000, 134_400, 32_000, 16_000)


def _tuple(model_cfg: object) -> tuple[int, int, int, int]:
    limits = resolve_bridge_ai_limits(model_cfg)  # type: ignore[arg-type]
    assert limits.default_output_tokens == limits.max_output_tokens
    return (
        limits.context_window_tokens,
        limits.max_prompt_chars,
        limits.max_system_chars,
        limits.max_output_tokens,
    )


@pytest.fixture(autouse=True)
def _clean_hard_cap_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_ENV_HARD_CAP, raising=False)


# --------------------------------------------------------------------------------------------------
# WHTEST-806: rate-limit quotas
# --------------------------------------------------------------------------------------------------


def test_whtest_806_global_ai_quotas_match_documented_values() -> None:
    # Keep in lock-step with the `host.ai.complete` clause in docs/FRONTEND-PLUGIN-CONTRACT.md.
    assert (_AI_RATE_LIMIT, _AI_USER_GLOBAL_LIMIT) == (30, 45)
    assert _RATE_WINDOW_SECONDS == 60.0


def test_whtest_806_per_plugin_window_admits_limit_calls_then_rejects_429() -> None:
    limiter = _SlidingWindowLimiter(_AI_RATE_LIMIT)
    key = ("t-1", "com.wharttest.requirements", "u-admin")

    for _ in range(_AI_RATE_LIMIT):
        limiter.check_or_raise(key, code=_RATE_LIMITED, message="too many")

    with pytest.raises(ServiceError) as exc_info:
        limiter.check_or_raise(key, code=_RATE_LIMITED, message="too many")
    assert exc_info.value.code == _RATE_LIMITED
    assert exc_info.value.http_status == 429


def test_whtest_806_user_global_window_is_wider_than_per_plugin_window() -> None:
    # A user may spread calls across plugins; the cross-plugin ceiling must stay above any single
    # plugin's allowance, otherwise the per-plugin quota could never be reached.
    assert _AI_USER_GLOBAL_LIMIT > _AI_RATE_LIMIT

    user_limiter = _SlidingWindowLimiter(_AI_USER_GLOBAL_LIMIT)
    user_key = ("t-1", "*", "u-admin")
    for _ in range(_AI_RATE_LIMIT):
        user_limiter.check_or_raise(user_key, code=_RATE_LIMITED, message="too many")
    # Still room after exhausting one plugin's worth of calls.
    user_limiter.check_or_raise(user_key, code=_RATE_LIMITED, message="too many")


def test_whtest_806_quota_values_are_shared_by_all_plugins_not_per_plugin() -> None:
    # The limiter is keyed by (tenant, plugin, user) but its allowance is the single global constant:
    # an unrelated plugin gets exactly the same budget as the one that motivated the raise.
    limiter = _SlidingWindowLimiter(_AI_RATE_LIMIT)
    for plugin_id in ("com.wharttest.requirements", "com.wharttest.other"):
        for _ in range(_AI_RATE_LIMIT):
            limiter.check_or_raise(("t-1", plugin_id, "u-admin"), code=_RATE_LIMITED, message="x")
        with pytest.raises(ServiceError) as exc_info:
            limiter.check_or_raise(("t-1", plugin_id, "u-admin"), code=_RATE_LIMITED, message="x")
        assert exc_info.value.http_status == 429


# --------------------------------------------------------------------------------------------------
# WHTEST-848: model-driven limits, no fixed 32000/8192 fallback
# --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("model_cfg", [None, {}, "not-a-dict", ["not", "a", "dict"]])
def test_whtest_848_without_model_cfg_falls_back_to_128k_default_budget(model_cfg: object) -> None:
    # No model configuration at all: the 128K default window drives everything. The output default
    # is window/8 = 16,000 — the retired fixed 8192 "documented output cap" is NOT a fallback.
    assert _tuple(model_cfg) == _DEFAULT_LIMITS


def test_whtest_848_default_constants_are_the_only_static_baselines() -> None:
    assert _DEFAULT_CONTEXT_WINDOW_TOKENS == 128_000
    assert _DEFAULT_HARD_PROMPT_CAP_CHARS == 2_000_000
    assert _MIN_PROMPT_CHARS == 4096
    assert _resolve_hard_prompt_cap() == _DEFAULT_HARD_PROMPT_CAP_CHARS


@pytest.mark.parametrize(
    "model_cfg",
    [
        {"contextWindow": "abc", "maxOutput": "x"},
        {"contextWindow": None, "maxOutput": None},
        {"contextWindow": "128K", "maxOutput": 0},
        {"contextWindow": "128K", "maxOutput": -5},
        {"contextWindow": "128K", "maxOutput": True},  # bool is not a token count
        {"contextWindow": "128K", "maxOutput": "x"},  # non-numeric strings are rejected
    ],
)
def test_whtest_848_unusable_context_window_or_max_output_fall_back_to_defaults(
    model_cfg: dict,
) -> None:
    assert _tuple(model_cfg) == _DEFAULT_LIMITS


def test_whtest_848_numeric_string_max_output_is_coerced() -> None:
    # `int()` is attempted first, so "8192" behaves exactly like 8192.
    assert _tuple({"contextWindow": "128K", "maxOutput": "8192"}) == _tuple(
        {"contextWindow": "128K", "maxOutput": 8192}
    )


def test_whtest_848_context_window_is_floored_at_4096_and_drives_default_output() -> None:
    # A window below the 4096 floor is lifted to it; int and "4K" spellings agree.
    assert (
        _tuple({"contextWindow": 1000})
        == _tuple({"contextWindow": "4K"})
        == _tuple({"contextWindow": 4096})
    )
    assert _tuple({"contextWindow": "4K"}) == (4096, 4096, 4000, 1024)


def test_whtest_848_small_window_prompt_floor_exceeds_the_computed_budget() -> None:
    # 4K window without maxOutput: output = max(1024, 4096/8) = 1024, so the token-derived prompt
    # budget is int((4096 - 1024) * 0.8 * 1.5) = 3686 chars, below the 4096 floor — the floor wins.
    limits = resolve_bridge_ai_limits({"contextWindow": "4K"})
    assert limits.max_output_tokens == 1024
    assert limits.context_window_tokens - limits.max_output_tokens == 3072
    assert int(3072 * 0.8 * 1.5) == 3686 < _MIN_PROMPT_CHARS
    assert limits.max_prompt_chars == 4096
    assert limits.max_system_chars == 4000


def test_whtest_848_declared_max_output_is_clamped_to_half_the_context_window() -> None:
    # An oversized maxOutput may not starve the prompt: it is clamped to window/2 (never below 256).
    assert _tuple({"contextWindow": "4K", "maxOutput": 999_999}) == (4096, 4096, 4000, 2048)
    assert _tuple({"contextWindow": "128K", "maxOutput": 999_999}) == (
        128_000,
        76_800,
        19_200,
        64_000,
    )


def test_whtest_848_tiny_declared_max_output_is_lifted_to_256() -> None:
    assert _tuple({"contextWindow": "128K", "maxOutput": 100}) == (128_000, 153_292, 32_000, 256)
    assert _tuple({"contextWindow": "128K", "maxOutput": 1}) == (128_000, 153_292, 32_000, 256)


def test_whtest_848_legacy_max_tokens_key_is_honoured_like_max_output() -> None:
    assert _tuple({"contextWindow": "128K", "maxTokens": 5000}) == (128_000, 147_600, 32_000, 5000)
    # `maxOutput` wins when both are present.
    assert _tuple({"contextWindow": "128K", "maxTokens": 5000, "maxOutput": 8192}) == (
        128_000,
        143_769,
        32_000,
        8192,
    )


@pytest.mark.parametrize(
    ("model_cfg", "expected"),
    [
        ({"contextWindow": "8K", "maxOutput": 1024}, (8000, 8371, 4000, 1024)),
        ({"contextWindow": "16K", "maxOutput": 4096}, (16_000, 14_284, 4000, 4096)),
        ({"contextWindow": "32K"}, (32_000, 33_600, 8400, 4000)),  # output = 32000/8
        ({"contextWindow": "128K", "maxOutput": 8192}, (128_000, 143_769, 32_000, 8192)),
        ({"contextWindow": "1M", "maxOutput": 65536}, (1_000_000, 1_121_356, 32_000, 65_536)),
    ],
)
def test_whtest_848_limits_scale_with_context_window_and_max_output(
    model_cfg: dict, expected: tuple[int, int, int, int]
) -> None:
    assert _tuple(model_cfg) == expected


def test_whtest_848_undeclared_max_output_is_one_eighth_of_the_window_capped_at_16384() -> None:
    assert _tuple({"contextWindow": "32K"}) == (32_000, 33_600, 8400, 4000)
    assert _tuple({"contextWindow": "128K"}) == _DEFAULT_LIMITS
    assert _tuple({"contextWindow": "1M"})[3] == 16384


def test_whtest_848_system_chars_are_a_quarter_of_the_prompt_cap_clamped_to_4000_32000() -> None:
    assert resolve_bridge_ai_limits({"contextWindow": "4K"}).max_system_chars == 4000  # floor
    thirty_two_k = resolve_bridge_ai_limits({"contextWindow": "32K"})
    assert thirty_two_k.max_system_chars == thirty_two_k.max_prompt_chars // 4 == 8400
    assert resolve_bridge_ai_limits({"contextWindow": "128K"}).max_system_chars == 32_000  # ceiling


# --------------------------------------------------------------------------------------------------
# `max_output_chars`: the one-shot output truncation budget derived from the same model config.
# The domain tools' `run_one_shot` truncates its model output to this via the server-injected
# budget (`lifecycle_loader._domain_one_shot_output_char_budget`), never to a hardcoded constant.
# --------------------------------------------------------------------------------------------------


def _output_chars(model_cfg: object) -> int:
    return resolve_bridge_ai_limits(model_cfg).max_output_chars  # type: ignore[arg-type]


def test_max_output_chars_is_the_conservative_char_estimate_of_max_output_tokens() -> None:
    # Same 1.5 chars/token factor as the prompt budget: a 128K model without maxOutput defaults to
    # 16,000 output tokens → ceil(16000 * 1.5) = 24,000 chars; a declared maxOutput scales alike.
    assert _output_chars(None) == 24_000
    assert _output_chars({}) == 24_000
    assert _output_chars({"contextWindow": "128K"}) == 24_000
    assert _output_chars({"contextWindow": "128K", "maxOutput": 8192}) == 12_288
    assert _output_chars({"contextWindow": "1M", "maxOutput": 65536}) == 98_304
    # ceil, not floor: an odd token budget rounds up (5001 * 1.5 = 7501.5).
    assert _output_chars({"contextWindow": "128K", "maxOutput": 5001}) == 7502


def test_max_output_chars_never_drops_below_4000_for_tiny_configurations() -> None:
    # A 4K window defaults to 1024 output tokens → 1536 chars, lifted to the 4000 floor; an
    # oversized maxOutput clamped to window/2 (2048 → 3072 chars) is lifted too. The floor is a
    # lift only: larger budgets pass through untouched.
    assert _output_chars({"contextWindow": "4K"}) == 4000
    assert _output_chars({"contextWindow": "4K", "maxOutput": 999_999}) == 4000
    assert _output_chars({"contextWindow": "128K", "maxOutput": 16384}) == 24_576


def test_whtest_848_default_hard_cap_limits_huge_windows_without_any_env_override() -> None:
    # (2,000,000 - 16,384) * 0.8 * 1.5 ≈ 2.38M chars would exceed the default 2,000,000 hard cap.
    assert _tuple({"contextWindow": 2_000_000}) == (2_000_000, 2_000_000, 32_000, 16_384)


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "   ", "1.5"])
def test_whtest_848_invalid_hard_cap_env_values_fall_back_to_the_default(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(_ENV_HARD_CAP, raw)
    assert _resolve_hard_prompt_cap() == _DEFAULT_HARD_PROMPT_CAP_CHARS
    assert _tuple({"contextWindow": "1M", "maxOutput": 65536})[1] == 1_121_356


def test_whtest_848_hard_cap_env_value_caps_the_prompt_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_HARD_CAP, "50000")
    assert _resolve_hard_prompt_cap() == 50_000
    # Only lowers: large windows are cut to the cap, small ones are untouched, and the floor still
    # applies below it.
    assert _tuple({"contextWindow": "1M", "maxOutput": 65536})[1] == 50_000
    assert _tuple({"contextWindow": "128K"})[1] == 50_000
    assert _tuple({"contextWindow": "32K"})[1] == 33_600
    assert _tuple({"contextWindow": "4K"})[1] == 4096


def test_whtest_848_hard_cap_env_value_below_the_prompt_floor_is_lifted_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_HARD_CAP, "2000")
    assert _resolve_hard_prompt_cap() == 4096
    assert _tuple({"contextWindow": "128K"})[1] == 4096


def test_whtest_848_hard_cap_env_value_can_never_raise_the_prompt_above_the_model_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_HARD_CAP, "10000000")
    assert _tuple({"contextWindow": "128K"}) == _DEFAULT_LIMITS
    assert _tuple({"contextWindow": "4K"})[1] == 4096


def test_whtest_848_hard_cap_env_whitespace_and_boundary_values_are_honoured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(_ENV_HARD_CAP, "  60000  ")
    assert _resolve_hard_prompt_cap() == 60_000
    monkeypatch.setenv(_ENV_HARD_CAP, "4096")
    assert _resolve_hard_prompt_cap() == 4096


# --------------------------------------------------------------------------------------------------
# `_host.aiLimits.concurrency`: model-config queueing hint for plugin pages
# --------------------------------------------------------------------------------------------------


def _concurrency(model_cfg: object) -> int:
    return resolve_bridge_ai_limits(model_cfg).concurrency  # type: ignore[arg-type]


@pytest.mark.parametrize("model_cfg", [None, {}, "not-a-dict", ["not", "a", "dict"]])
def test_ai_concurrency_defaults_to_eight_when_absent(model_cfg: object) -> None:
    # Aligned with `ai_gateway.common`'s `out.setdefault("concurrency", 8)`.
    assert _DEFAULT_AI_CONCURRENCY == 8
    assert _concurrency(model_cfg) == 8
    # An unrelated model config (no `concurrency` key) gets the same default.
    assert _concurrency({"contextWindow": "128K"}) == 8


@pytest.mark.parametrize(("declared", "expected"), [(4, 4), (16, 16), (1, 1), (1024, 1024)])
def test_ai_concurrency_honours_explicit_values(declared: int, expected: int) -> None:
    assert _concurrency({"contextWindow": "128K", "concurrency": declared}) == expected


@pytest.mark.parametrize(("declared", "expected"), [(0, 1), (-1, 1), (5000, 1024)])
def test_ai_concurrency_out_of_range_values_are_clamped(declared: int, expected: int) -> None:
    assert _MAX_AI_CONCURRENCY == 1024
    assert _concurrency({"concurrency": declared}) == expected


@pytest.mark.parametrize("declared", ["abc", True, False, None, [], {"x": 1}, "1.5"])
def test_ai_concurrency_invalid_values_fall_back_to_eight(declared: object) -> None:
    assert _concurrency({"concurrency": declared}) == 8


def test_ai_concurrency_numeric_string_is_coerced() -> None:
    # `int()` is attempted first, so "4" behaves exactly like 4.
    assert _concurrency({"concurrency": "4"}) == 4


# --------------------------------------------------------------------------------------------------
# WHTEST-853: Plugin Studio draft preview shares the model-driven limits by decision
# --------------------------------------------------------------------------------------------------


def test_whtest_853_draft_preview_keeps_a_far_stricter_call_quota_than_installed_plugins() -> None:
    # The draft route reuses the very same per-request derivation as installed plugins — there is no
    # fixed 8000 / 2000 / 1024 draft ceiling any more, by decision.
    assert plugin_studio_routes.resolve_bridge_ai_limits is resolve_bridge_ai_limits
    # Its only cost guard on this low-trust path is the stricter call quota, which must never drift
    # towards the installed-plugin 30 / 45 values without a conscious doc update.
    assert plugin_studio_routes._DRAFT_AI_RATE_LIMIT == 6
    assert plugin_studio_routes._DRAFT_AI_USER_LIMIT == 10
    assert plugin_studio_routes._DRAFT_AI_RATE_LIMIT < _AI_RATE_LIMIT
    assert plugin_studio_routes._DRAFT_AI_USER_LIMIT < _AI_USER_GLOBAL_LIMIT
    assert plugin_studio_routes._DRAFT_RATE_WINDOW_SECONDS == _RATE_WINDOW_SECONDS == 60.0


class _DraftStubSession:
    def __init__(self) -> None:
        self.closed = False

    async def run_turn(self, turn: TurnInput) -> AsyncIterator[RuntimeEvent]:
        yield RuntimeEvent(
            type="text.delta", session_id="s-853", at="2026-12-08T00:00:00Z", data={"delta": "ok"}
        )
        yield RuntimeEvent(
            type="usage",
            session_id="s-853",
            at="2026-12-08T00:00:01Z",
            data={"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
        )

    async def close(self) -> None:
        self.closed = True


def test_whtest_853_draft_preview_ai_limits_follow_the_active_model_not_a_fixed_draft_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created_sessions: list[CreateSessionInput] = []

    async def _fake_create_session(inp: CreateSessionInput) -> _DraftStubSession:
        created_sessions.append(inp)
        return _DraftStubSession()

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    model_cfg: dict[str, object] = {
        "id": "m-853",
        "name": "gpt-4o-mini",
        "modelId": "gpt-4o-mini",
        "contextWindow": "128K",
    }
    monkeypatch.setattr(rt.core.ai_gateway, "resolve_chat_model", lambda *_a, **_kw: dict(model_cfg))

    with TestClient(app) as admin:
        login = admin.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
        )
        assert login.status_code == 200, login.text
        draft = asyncio.run(
            rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.draft-limits-853\nname: Draft Limits 853\n"
                        "version: 0.1.0\nkind: module\ntier: T2\ndistribution: source\n"
                        "data:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  apiAllowlist:\n    - host.ai.complete\n"
                        "  slots:\n    - slot: page.route\n      id: custom.draft-limits-853.page\n"
                        "      label: Draft 853\n      contract: page.route@1\n      path: /draft-853\n"
                    ),
                    "ui/index.html": "<html><body>draft 853</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = draft["draftId"]
        validated = admin.post(f"/api/v1/plugin-studio/drafts/{draft_id}/validate")
        assert validated.status_code == 200, validated.text
        headers = {"X-Wharttest-T2-Bridge": validated.json()["draftPreview"]["bridgeToken"]}
        url = f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/ai/complete"

        # 1) Far above the retired 8000-char prompt / 1024-token output draft caps, yet accepted: the
        #    draft preview follows the active 128K model exactly like installed plugins do.
        accepted = admin.post(url, json={"prompt": "x" * 100_000, "maxTokens": 5000}, headers=headers)
        assert accepted.status_code == 200, accepted.text
        assert accepted.json()["ok"] is True
        assert len(created_sessions) == 1
        assert created_sessions[-1].metadata["modelConfig"]["maxTokens"] == 5000

        # 2) The model-derived ceiling still binds (134,400 chars for a 128K window) and never reaches
        #    the model.
        rejected = admin.post(url, json={"prompt": "x" * 134_401}, headers=headers)
        assert rejected.status_code == 400
        assert rejected.json()["code"] == "prompt_too_long"
        assert len(created_sessions) == 1

        # 3) ...and it follows the model downward too: a 4K window shrinks the draft budget to 4096.
        model_cfg["contextWindow"] = "4K"
        small_window = admin.post(url, json={"prompt": "x" * 4097}, headers=headers)
        assert small_window.status_code == 400
        assert small_window.json()["code"] == "prompt_too_long"
        assert len(created_sessions) == 1


# --------------------------------------------------------------------------------------------------
# WHTEST-1087: draft preview keeps the model-driven limits; a fail-closed token budget caps the cost
# --------------------------------------------------------------------------------------------------


def test_whtest_1087_draft_token_budget_matches_documented_value() -> None:
    # Keep in lock-step with the draft clause of docs/FRONTEND-PLUGIN-CONTRACT.md.
    assert plugin_studio_routes._DRAFT_AI_USER_TOKEN_BUDGET == 128_000
    assert plugin_studio_routes._DRAFT_RATE_WINDOW_SECONDS == 60.0
    # One full-size 128K-model call must fit (134,400 prompt chars / 1.5 + 16,000 output = 105,600),
    # two must not — that is what collapses the ~1.27M/min ceiling back to ~128K/min.
    full_size_charge = 134_400 * 2 // 3 + 16_000
    assert full_size_charge <= plugin_studio_routes._DRAFT_AI_USER_TOKEN_BUDGET < 2 * full_size_charge
    # The call quotas stay as they are; the budget is an ADDITIONAL guard, not a replacement.
    assert plugin_studio_routes._DRAFT_AI_RATE_LIMIT == 6
    assert plugin_studio_routes._DRAFT_AI_USER_LIMIT == 10


def test_whtest_1087_token_budget_limiter_reserves_at_admission_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(plugin_studio_routes.time, "monotonic", lambda: clock[0])
    limiter = plugin_studio_routes._DraftTokenBudgetLimiter(128_000)
    key = ("t-1", "*", "u-admin")

    def charge(amount: int, k: tuple[str, str, str] = key) -> None:
        limiter.check_or_raise(k, charge=amount, code=_RATE_LIMITED, message="budget exhausted")

    charge(60_000)
    charge(60_000)  # 120,000 reserved — still within budget
    with pytest.raises(ServiceError) as exc_info:
        charge(60_000)  # would reach 180,000 — rejected BEFORE any model call
    assert exc_info.value.code == _RATE_LIMITED
    assert exc_info.value.http_status == 429
    # A rejected charge reserves nothing: a small call still fits the remaining 8,000.
    charge(8_000)
    with pytest.raises(ServiceError):
        charge(1)
    # A single over-budget charge is rejected outright.
    with pytest.raises(ServiceError):
        charge(128_001, ("t-1", "*", "u-other"))
    # Other users are independent.
    charge(128_000, ("t-1", "*", "u-fresh"))
    # Window expiry releases the reservations.
    clock[0] += 61.0
    charge(128_000)


def test_whtest_1087_draft_preview_full_size_calls_are_budget_limited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WHARTTEST_MEMORY_ONLY", "1")
    monkeypatch.setenv("WHARTTEST_STORAGE_DIR", str(tmp_path))
    app = wharttest_server.create_app(database_url=":memory:", require_auth=True)
    rt = app.state.runtime

    created_sessions: list[CreateSessionInput] = []

    async def _fake_create_session(inp: CreateSessionInput) -> _DraftStubSession:
        created_sessions.append(inp)
        return _DraftStubSession()

    monkeypatch.setattr(rt.agent_runner, "create_session", _fake_create_session)
    monkeypatch.setattr(
        rt.core.ai_gateway,
        "resolve_chat_model",
        lambda *_a, **_kw: {"id": "m-1087", "name": "gpt-4o-mini", "modelId": "gpt-4o-mini", "contextWindow": "128K"},
    )

    with TestClient(app) as admin:
        login = admin.post(
            "/api/v1/auth/login", json={"email": "admin@admin.com", "password": "123456"}
        )
        assert login.status_code == 200, login.text
        assert admin.portal is not None
        draft = admin.portal.call(
            lambda: rt.plugin_studio.write_draft_files_async(
                draft_id=None,
                files={
                    "wharttest.plugin.yaml": (
                        "manifestVersion: 1\nid: custom.draft-budget-1087\nname: Draft Budget 1087\n"
                        "version: 0.1.0\nkind: module\ntier: T2\ndistribution: source\n"
                        "data:\n  class: none\n"
                        "client:\n  runtime: iframe\n  entry: ui/index.html\n  scope: platform\n"
                        "  apiAllowlist:\n    - host.ai.complete\n"
                        "  slots:\n    - slot: page.route\n      id: custom.draft-budget-1087.page\n"
                        "      label: Draft 1087\n      contract: page.route@1\n      path: /draft-1087\n"
                    ),
                    "ui/index.html": "<html><body>draft 1087</body></html>",
                },
                delete_files=None,
                tenant_id="t-1",
                owner_user_id="u-admin",
            )
        )
        draft_id = draft["draftId"]
        validated = admin.post(f"/api/v1/plugin-studio/drafts/{draft_id}/validate")
        assert validated.status_code == 200, validated.text
        headers = {"X-Wharttest-T2-Bridge": validated.json()["draftPreview"]["bridgeToken"]}
        url = f"/api/v1/plugin-studio/drafts/{draft_id}/bridge/ai/complete"

        # 1) Length-rejected calls never reserve budget: the over-cap prompt fails before the budget.
        rejected = admin.post(url, json={"prompt": "x" * 134_401}, headers=headers)
        assert rejected.status_code == 400 and rejected.json()["code"] == "prompt_too_long"
        assert len(created_sessions) == 0

        # 2) One full-size call (134,400 chars + default 16,000 output ≈ 105.6K tokens) is admitted:
        #    the declared per-request limits are NOT tightened by the budget.
        first = admin.post(url, json={"prompt": "x" * 134_400}, headers=headers)
        assert first.status_code == 200, first.text
        assert len(created_sessions) == 1
        assert created_sessions[-1].metadata["modelConfig"]["maxTokens"] == 16_000

        # 3) 缺陷复现点：修复前第二次满额调用照样放行（每分钟成本可达 ~127 万 token）；
        #    修复后预算不足直接 429，且不创建模型会话。
        second = admin.post(url, json={"prompt": "x" * 134_400}, headers=headers)
        assert second.status_code == 429, second.text
        assert second.json()["code"] == _RATE_LIMITED
        assert len(created_sessions) == 1

        # 4) The budget caps total cost, not call count: a tiny call still fits the remainder.
        small = admin.post(url, json={"prompt": "hi", "maxTokens": 64}, headers=headers)
        assert small.status_code == 200, small.text
        assert len(created_sessions) == 2
