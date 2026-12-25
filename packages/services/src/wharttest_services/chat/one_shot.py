"""One-shot model calls over AgentScope: no session state, no tools, one prompt in, one text out.

给「不是对话、但要调模型」的调用方用（版本差异说明）。仍然只有 AgentScope 这一个执行层（CONTRACTS-v1 C9）：
调用方拿到的是 ``wharttest_contracts.agentscope.OneShotGenerator``，领域服务因此不必 import 任何 AI 模块。

- ``one_shot_generator``（``ChatOneShotMixin``）：路由每个会生成的请求造一个，交给领域服务。造它不解析任何东西、不抛错。
- ``model_key()``：缓存键里用的模型 id。先问它再决定缓存缺了什么——没配可用模型 / 模型不在项目可用范围 →
  400 ``one_shot_model_unavailable``，运行时未就绪 → 503 ``agent_runner_unavailable``。
- 调用：一次性会话、禁用工具（调用方给的提示里有不可信文本，不能让它驱动工具）、不流式、不思考；
  模型复用「LLM 对话」路由（不新增模块路由项），用量照标题总结那样记到网关。失败或没有输出 → 502 ``one_shot_failed``。
  这条路径上的文案全部静态：细节（错误码、异常类型名）只进日志。
"""

from __future__ import annotations

import logging
from typing import Any

from wharttest_contracts import (
    AgentScopeRunner,
    CreateSessionInput,
    OneShotGenerator,
    OneShotInput,
    OneShotOutput,
    ServiceError,
    TurnInput,
)

from .common import (
    _is_keyless_url,
    call_gateway_model_resolver,
    safe_nonneg_int,
    serialize_project_policy,
)

logger = logging.getLogger(__name__)

ONE_SHOT_MODULE = "llm_chat"  # 与快捷对话同一条模块路由：用量记在它名下

# 这条路径上的错误码与静态文案（``message`` 会原样进操作日志）→ HTTP 状态。
_ERRORS: dict[str, tuple[str, int]] = {
    "one_shot_model_unavailable": ("请先配置可用的对话模型或 API Key", 400),
    "agent_runner_unavailable": ("AgentScope 执行运行时未就绪", 503),
    "one_shot_failed": ("一次性模型调用失败或没有返回内容", 502),
}


def _fail(code: str) -> ServiceError:
    message, http_status = _ERRORS[code]
    return ServiceError(code, message, http_status=http_status)


class _OneShotGenerator:
    """``OneShotGenerator`` 的实现：一个请求一个实例，绑定此刻的运行时 / 网关 / 项目策略与作用域。"""

    def __init__(
        self,
        *,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None,
        project_policy: Any | None,
        tenant_id: str,
        project_id: str,
        project_models: list[dict[str, Any]] | None = None,
        preferred_model: str | None = None,
        call_source: str = "change_doc",
    ) -> None:
        self._runner = runner
        self._ai_gateway = ai_gateway
        self._project_policy = project_policy
        self._tenant_id = tenant_id
        self._project_id = project_id
        self._project_models = project_models
        self._preferred_model = str(preferred_model or "").strip() or None
        self._call_source = str(call_source or "").strip() or "change_doc"
        # 首次用到时解析一次并记住：同一次生成里的各次调用（以及缓存键）用的是同一个模型。
        self._model: dict[str, Any] | None = None

    def _resolve(self) -> tuple[dict[str, Any], AgentScopeRunner]:
        """此刻可用的模型配置与运行时（首次用到时解析一次并记住）；任一不可用即抛静态码的 ``ServiceError``。"""
        if self._model is not None and self._runner is not None:
            return self._model, self._runner
        gateway = self._ai_gateway
        resolved: Any = None
        if gateway is not None and hasattr(gateway, "resolve_module_model"):
            if self._preferred_model:
                resolved = call_gateway_model_resolver(
                    gateway.resolve_module_model,
                    ONE_SHOT_MODULE,
                    self._preferred_model,
                    project_policy=self._project_policy,
                    project_models=self._project_models,
                )
            else:
                resolved = call_gateway_model_resolver(
                    gateway.resolve_module_model,
                    ONE_SHOT_MODULE,
                    project_policy=self._project_policy,
                    project_models=self._project_models,
                )
        model = resolved if isinstance(resolved, dict) else None
        base_url = str((model or {}).get("baseUrl") or "").strip()
        api_key = str((model or {}).get("apiKey") or "").strip()
        if model is None or not base_url or not (api_key or _is_keyless_url(base_url)):
            raise _fail("one_shot_model_unavailable")
        if self._runner is None:
            raise _fail("agent_runner_unavailable")
        self._model = model
        return model, self._runner

    @staticmethod
    def _identity(model: dict[str, Any]) -> tuple[str, str]:
        """(缓存键用的模型 id, 给人看的显示名)：模型池条目的 ``modelId`` / ``name``，缺省回落到条目 id。"""
        model_id = str(model.get("modelId") or model.get("id") or "default")
        name = str(model.get("name") or model.get("modelId") or model.get("id") or "")
        return model_id, name

    def model_key(self) -> str:
        return self._identity(self._resolve()[0])[0]

    async def __call__(self, input: OneShotInput) -> OneShotOutput:
        model, runner = self._resolve()
        model_id, model_name = self._identity(model)
        # 输出上限与超时都取模型配置（模型池是唯一的配置处），调用方不再各带一套预算；
        # 不走备用降级模型：缓存键与文档里写的模型必须就是实际生成的这一个，主模型失败就按失败结束。
        run_cfg = {**model}
        run_cfg.pop("fallbackEnabled", None)
        metadata: dict[str, Any] = {
            "modelConfig": run_cfg,
            "systemPrompt": input.system_prompt,
            "stream": False,
            "disableTools": True,
            "disableMemory": True,
            "thinkingLevel": "off",
            "maxIters": 2,
            "senderName": model_name or "OneShot",
            "callSource": self._call_source,
        }
        policy = serialize_project_policy(self._project_policy)
        if policy is not None:
            metadata["projectPolicy"] = policy
        session_input = CreateSessionInput(
            tenant_id=self._tenant_id,
            project_id=self._project_id,
            preset_id="platform-assistant",
            model_profile=str(model.get("modelId") or "default"),
            metadata=metadata,
        )
        parts: list[str] = []
        in_tokens = out_tokens = cache_read = cache_write = total_tokens = 0
        error_code = ""
        try:
            session = await runner.create_session(session_input)
            try:
                async for evt in session.run_turn(TurnInput(prompt=input.prompt)):
                    if evt.type == "text.delta":
                        delta = str(evt.data.get("delta") or evt.data.get("text") or "")
                        if delta:
                            parts.append(delta)
                    elif evt.type == "usage":
                        step_in = safe_nonneg_int(evt.data.get("inputTokens"))
                        step_out = safe_nonneg_int(evt.data.get("outputTokens"))
                        step_total = evt.data.get("totalTokens")
                        in_tokens += step_in
                        out_tokens += step_out
                        cache_read += safe_nonneg_int(evt.data.get("cacheReadTokens"))
                        cache_write += safe_nonneg_int(evt.data.get("cacheWriteTokens"))
                        if step_total is None:
                            total_tokens += step_in + step_out
                        else:
                            total_tokens += safe_nonneg_int(step_total)
                    elif evt.type == "error":
                        error_code = str(evt.data.get("code") or "error")
            finally:
                try:
                    await session.close()
                except Exception as close_exc:  # noqa: BLE001 - 关闭会话的异常不得盖过这次调用的真实结局
                    logger.warning(
                        "关闭一次性调用会话异常，已忽略（tenant_id=%s, err=%s）",
                        self._tenant_id,
                        type(close_exc).__name__,
                    )
        except Exception as exc:  # noqa: BLE001 - 运行时的任何失败都是这一次调用失败；细节只进日志
            logger.warning(
                "一次性模型调用异常（tenant_id=%s, project_id=%s, err=%s）",
                self._tenant_id,
                self._project_id,
                type(exc).__name__,
            )
            raise _fail("one_shot_failed") from None
        text = "".join(parts).strip()
        if error_code or not text:
            logger.warning(
                "一次性模型调用没有拿到可用输出（tenant_id=%s, project_id=%s, code=%s）",
                self._tenant_id,
                self._project_id,
                error_code or "empty",
            )
            raise _fail("one_shot_failed")
        gateway = self._ai_gateway
        if gateway is not None and hasattr(gateway, "record_module_call"):
            gateway.record_module_call(
                ONE_SHOT_MODULE,
                input_tokens=in_tokens,
                output_tokens=out_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                total_tokens=total_tokens,
                model_name=model_name,
            )
        return OneShotOutput(
            text=text,
            model_id=model_id,
            model_name=model_name,
            input_tokens=in_tokens,
            output_tokens=out_tokens,
        )


class ChatOneShotMixin:
    """One-shot model calls: the per-request ``one_shot_generator`` factory (module docstring)."""

    def one_shot_generator(
        self,
        *,
        runner: AgentScopeRunner | None,
        ai_gateway: Any | None,
        project_policy: Any | None,
        tenant_id: str,
        project_id: str,
        project_models: list[dict[str, Any]] | None = None,
        preferred_model: str | None = None,
        call_source: str = "change_doc",
    ) -> OneShotGenerator:
        """造一个绑定此刻运行时 / 网关 / 项目策略的出口。本方法不解析任何东西、不抛错：模型与运行时是否可用
        由返回值的 ``model_key()`` 回答，排不排在领域服务自己的判定（404、有没有变更）之后由调用方决定。"""
        return _OneShotGenerator(
            runner=runner,
            ai_gateway=ai_gateway,
            project_policy=project_policy,
            tenant_id=tenant_id,
            project_id=project_id,
            project_models=project_models,
            preferred_model=preferred_model,
            call_source=call_source,
        )
