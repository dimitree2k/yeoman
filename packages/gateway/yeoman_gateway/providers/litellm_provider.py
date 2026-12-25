"""LiteLLM provider implementation for multi-provider support."""

import asyncio
import json
import os
import time
from typing import Any

import litellm
from litellm import acompletion
from loguru import logger

from yeoman_gateway.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from yeoman_gateway.providers.registry import find_by_model, find_gateway


def _logged_token_count(usage: dict[str, int], name: str) -> int | str:
    """Return a numeric usage count or the log's explicit missing marker."""
    value = usage.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else "-"


class LiteLLMProvider(LLMProvider):
    """
    LLM provider using LiteLLM for multi-provider support.

    Supports OpenRouter, Anthropic, OpenAI, Gemini, and many other providers through
    a unified interface.  Provider-specific logic is driven by the registry
    (see providers/registry.py) — no if-elif chains needed here.
    """

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        default_model: str = "anthropic/claude-opus-4-5",
        extra_headers: dict[str, str] | None = None,
        provider_name: str | None = None,
    ):
        super().__init__(api_key, api_base)
        self.default_model = default_model
        self.extra_headers = extra_headers or {}

        # Detect gateway / local deployment from api_key and api_base
        self._gateway = find_gateway(api_key, api_base, default_model)
        spec = self._gateway or find_by_model(default_model)
        self.provider_name = provider_name or (spec.name if spec else "unknown")

        # Backwards-compatible flags (used by tests and possibly external code)
        self.is_openrouter = bool(self._gateway and self._gateway.name == "openrouter")
        self.is_aihubmix = bool(self._gateway and self._gateway.name == "aihubmix")
        self.is_vllm = bool(self._gateway and self._gateway.is_local)

        # Configure environment variables
        if api_key:
            self._setup_env(api_key, api_base, default_model)

        # Note: api_base is stored on the instance (self.api_base via super().__init__)
        # and passed per-call to acompletion/embedding. Do NOT set litellm.api_base
        # globally — it's a module-level attribute and would leak into every other
        # litellm call in the process (e.g. memory embeddings routed to the wrong
        # endpoint because the primary chat provider set a base URL).

        # Disable LiteLLM logging noise
        litellm.suppress_debug_info = True

        # Retry transient failures (429, 500, network errors) with exponential backoff
        litellm.num_retries = 2

    def _setup_env(self, api_key: str, api_base: str | None, model: str) -> None:
        """Set environment variables based on detected provider."""
        if self._gateway:
            # Gateway / local: direct set (not setdefault)
            os.environ[self._gateway.env_key] = api_key
            return

        # Standard provider: match by model name
        spec = find_by_model(model)
        if spec:
            os.environ.setdefault(spec.env_key, api_key)
            # Resolve env_extras placeholders:
            #   {api_key}  → user's API key
            #   {api_base} → user's api_base, falling back to spec.default_api_base
            effective_base = api_base or spec.default_api_base
            for env_name, env_val in spec.env_extras:
                resolved = env_val.replace("{api_key}", api_key)
                resolved = resolved.replace("{api_base}", effective_base)
                os.environ.setdefault(env_name, resolved)

    def _resolve_model(self, model: str) -> str:
        """Resolve model name by applying provider/gateway prefixes."""
        if self._gateway:
            # Gateway mode: apply gateway prefix, skip provider-specific prefixes
            prefix = self._gateway.litellm_prefix
            if self._gateway.strip_model_prefix:
                model = model.split("/")[-1]
            if prefix and not model.startswith(f"{prefix}/"):
                model = f"{prefix}/{model}"
            return model

        # Standard mode: auto-prefix for known providers
        spec = find_by_model(model)
        if spec and spec.litellm_prefix:
            if not any(model.startswith(s) for s in spec.skip_prefixes):
                model = f"{spec.litellm_prefix}/{model}"

        return model

    def _apply_model_overrides(self, model: str, kwargs: dict[str, Any]) -> None:
        """Apply model-specific parameter overrides from the registry."""
        model_lower = model.lower()
        spec = find_by_model(model)
        if spec:
            for pattern, overrides in spec.model_overrides:
                if pattern in model_lower:
                    kwargs.update(overrides)
                    return

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
        max_retries: int | None = None,
        route: str | None = None,
    ) -> LLMResponse:
        """
        Send a chat completion request via LiteLLM.

        Args:
            messages: List of message dicts with 'role' and 'content'.
            tools: Optional list of tool definitions in OpenAI format.
            model: Model identifier (e.g., 'anthropic/claude-sonnet-4-5').
            max_tokens: Maximum tokens in response.
            temperature: Sampling temperature.
            reasoning: Optional reasoning config for OpenRouter
                       (e.g. {"enabled": true} or {"effort": "high"}).
            response_format: Optional structured-output contract.
            timeout_seconds: Optional per-call provider timeout.
            max_retries: Optional per-call provider retry count.

        Returns:
            LLMResponse with content and/or tool calls.
        """
        started = time.monotonic()
        model = self._resolve_model(model or self.default_model)

        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if self.api_key:
            kwargs["api_key"] = self.api_key

        # Apply model-specific overrides (e.g. kimi-k2.5 temperature)
        self._apply_model_overrides(model, kwargs)

        # Pass api_base directly for custom endpoints (vLLM, etc.)
        if self.api_base:
            kwargs["api_base"] = self.api_base

        # Pass extra headers (e.g. APP-Code for AiHubMix)
        if self.extra_headers:
            kwargs["extra_headers"] = self.extra_headers

        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"

        if response_format is not None:
            kwargs["response_format"] = response_format
        if timeout_seconds is not None:
            kwargs["timeout"] = timeout_seconds
        if max_retries is not None:
            kwargs["num_retries"] = max_retries

        try:
            from yeoman_gateway.model_catalog import direct_card, reasoning_kwargs

            kwargs.update(reasoning_kwargs(self.provider_name, reasoning))
            if (
                self.is_openrouter
                and response_format is not None
                and response_format.get("type") == "json_schema"
            ):
                # OpenRouter filters every request parameter, including optional ones.
                kwargs.pop("temperature", None)
                kwargs.setdefault("extra_body", {}).setdefault("provider", {})[
                    "require_parameters"
                ] = True
            card = direct_card(self.provider_name, model.removeprefix("openai/"))
            enabled = (reasoning or {}).get("enabled", card.default_enabled)
            if enabled and card.temperature_with_reasoning is False:
                kwargs.pop("temperature", None)
            if timeout_seconds is None:
                response = await acompletion(**kwargs)
            else:
                async with asyncio.timeout(timeout_seconds):
                    response = await acompletion(**kwargs)
            parsed = self._parse_response(response)
            if response_format is not None:
                parsed.diagnostics.update({
                    "response_format": response_format.get("type"),
                    "strict_schema": response_format.get("json_schema", {}).get("strict") is True,
                    "require_parameters": kwargs.get("extra_body", {}).get(
                        "provider", {}
                    ).get("require_parameters") is True,
                    "temperature_sent": "temperature" in kwargs,
                    "max_tokens": max_tokens,
                })
            if route is None:
                usage = parsed.usage
                logger.info(
                    "model_call route={} model={} prompt_tokens={} cached_tokens={} "
                    "completion_tokens={} latency_ms={}",
                    "-",
                    model,
                    _logged_token_count(usage, "prompt_tokens"),
                    _logged_token_count(usage, "cached_tokens"),
                    _logged_token_count(usage, "completion_tokens"),
                    int((time.monotonic() - started) * 1000),
                )
            return parsed
        except Exception as e:
            logger.error(
                "LLM provider request failed provider={} model={} error_type={} error={}",
                self.provider_name,
                model,
                type(e).__name__,
                str(e)[:500],
            )
            return LLMResponse(content=None, finish_reason="error")

    def _parse_response(self, response: Any) -> LLMResponse:
        """Parse LiteLLM response into our standard format."""
        choice = response.choices[0]
        message = choice.message

        tool_calls = []
        if hasattr(message, "tool_calls") and message.tool_calls:
            for tc in message.tool_calls:
                # Parse arguments from JSON string if needed
                args = tc.function.arguments
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {"raw": args}

                tool_calls.append(ToolCallRequest(
                    id=tc.id,
                    name=tc.function.name,
                    arguments=args,
                ))

        usage = {}
        if hasattr(response, "usage") and response.usage:
            usage = {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens,
            }
            # Prompt tokens the provider served from its prefix cache (OpenAI-style
            # usage.prompt_tokens_details.cached_tokens); absent when not reported.
            cached = getattr(
                getattr(response.usage, "prompt_tokens_details", None), "cached_tokens", None
            )
            if isinstance(cached, int) and not isinstance(cached, bool):
                usage["cached_tokens"] = cached

        native_finish_reason = choice.finish_reason or "stop"
        finish_reason = native_finish_reason
        if not str(message.content or "").strip() and not tool_calls:
            finish_reason = "error"

        return LLMResponse(
            content=message.content,
            reasoning_content=getattr(message, "reasoning_content", None),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
            diagnostics={
                "native_finish_reason": native_finish_reason,
                "request_id": getattr(response, "id", None),
                "selected_provider": getattr(response, "provider", None),
                "refusal": bool(getattr(message, "refusal", None)),
                "reasoning_tokens": getattr(
                    getattr(getattr(response, "usage", None), "completion_tokens_details", None),
                    "reasoning_tokens", None,
                ),
            },
        )

    def get_default_model(self) -> str:
        """Get the default model."""
        return self.default_model
