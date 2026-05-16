"""
LLM provider abstraction.

Design:
  LLMProvider (ABC)        — complete() + stream() interface.
  AnthropicProvider        — Claude models via anthropic AsyncAnthropic.
  OpenAIProvider           — GPT models via openai AsyncOpenAI.
  LLMProviderRegistry      — maps provider names → classes; adding a new model
                             requires registering one class, no call-site changes.

Model selection (per HLD):
  Task                  Model                   Why
  ─────────────────────────────────────────────────────────────
  Query rewriting       claude-haiku-4-5        Fast, cheap, high-volume
  Answer generation     claude-sonnet-4-6       Best balance cost/quality
  Complex multi-doc     claude-opus-4-6         Maximum accuracy
  Per-tenant override   configurable            Some tenants need Azure/self-hosted
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import AsyncIterator

import structlog

from src.config import settings

logger = structlog.get_logger()

# Default models
HAIKU   = "claude-haiku-4-5-20251001"
SONNET  = "claude-sonnet-4-6"
OPUS    = "claude-opus-4-6"


# ---------------------------------------------------------------------------
# Abstract interface
# ---------------------------------------------------------------------------

class LLMProvider(ABC):

    @abstractmethod
    async def complete(
        self,
        messages:   list[dict],
        system:     str = "",
        max_tokens: int = 2000,
        **kwargs,
    ) -> tuple[str, int, int]:
        """
        Returns:
            (response_text, input_tokens, output_tokens)
        """

    @abstractmethod
    async def stream(
        self,
        messages:   list[dict],
        system:     str = "",
        max_tokens: int = 2000,
        **kwargs,
    ) -> AsyncIterator[str]:
        """Yields text deltas as they arrive from the model."""


# ---------------------------------------------------------------------------
# Anthropic implementation
# ---------------------------------------------------------------------------

class AnthropicProvider(LLMProvider):
    """
    Claude via Anthropic API.
    Uses AsyncAnthropic so streaming doesn't block the event loop.
    """

    def __init__(self, model: str = SONNET) -> None:
        from anthropic import AsyncAnthropic
        self._model  = model
        self._client = AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def complete(self, messages, system="", max_tokens=2000, **kwargs) -> tuple[str, int, int]:
        response = await self._client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            **kwargs,
        )
        text          = response.content[0].text
        input_tokens  = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        logger.debug("llm_complete", model=self._model, input=input_tokens, output=output_tokens)
        return text, input_tokens, output_tokens

    async def stream(self, messages, system="", max_tokens=2000, **kwargs) -> AsyncIterator[str]:
        async with self._client.messages.stream(
            model=self._model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            **kwargs,
        ) as stream:
            async for text in stream.text_stream:
                yield text


# ---------------------------------------------------------------------------
# OpenAI implementation
# ---------------------------------------------------------------------------

class OpenAIProvider(LLMProvider):
    """
    GPT models via OpenAI API.
    Fallback when Anthropic is unavailable or per-tenant override.
    """

    def __init__(self, model: str = "gpt-4o-mini") -> None:
        from openai import AsyncOpenAI
        self._model  = model
        self._client = AsyncOpenAI(api_key=settings.openai_api_key)

    async def complete(self, messages, system="", max_tokens=2000, **kwargs) -> tuple[str, int, int]:
        full_messages = ([{"role": "system", "content": system}] if system else []) + messages
        response = await self._client.chat.completions.create(
            model=self._model,
            max_tokens=max_tokens,
            messages=full_messages,
            **kwargs,
        )
        text          = response.choices[0].message.content or ""
        input_tokens  = response.usage.prompt_tokens
        output_tokens = response.usage.completion_tokens
        return text, input_tokens, output_tokens

    async def stream(self, messages, system="", max_tokens=2000, **kwargs) -> AsyncIterator[str]:
        full_messages = ([{"role": "system", "content": system}] if system else []) + messages
        async with await self._client.chat.completions.create(
            model=self._model,
            max_tokens=max_tokens,
            messages=full_messages,
            stream=True,
            **kwargs,
        ) as stream:
            async for chunk in stream:
                delta = chunk.choices[0].delta.content
                if delta:
                    yield delta


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

class LLMProviderRegistry:
    """
    Maps provider keys to (class, default_model) pairs.

    To add Azure OpenAI:
        LLMProviderRegistry.register("azure", AzureOpenAIProvider)
    Then set in tenant config: {"llm_provider": "azure"}
    """

    _registry: dict[str, tuple[type[LLMProvider], str]] = {}

    @classmethod
    def register(cls, name: str, provider_class: type[LLMProvider], default_model: str = "") -> None:
        cls._registry[name] = (provider_class, default_model)

    @classmethod
    def get(cls, name: str, model: str | None = None) -> LLMProvider:
        if name not in cls._registry:
            raise ValueError(
                f"Unknown LLM provider '{name}'. Registered: {list(cls._registry)}"
            )
        provider_class, default_model = cls._registry[name]
        resolved_model = model or default_model
        return provider_class(resolved_model) if resolved_model else provider_class()


# Default registrations
LLMProviderRegistry.register("anthropic", AnthropicProvider, default_model=SONNET)
LLMProviderRegistry.register("openai",    OpenAIProvider,    default_model="gpt-4o-mini")

# Placeholder key prefixes — these indicate unconfigured .env files
_PLACEHOLDER_PREFIXES = ("sk-your-", "sk-ant-your-", "your-")


def _is_placeholder(key: str) -> bool:
    return not key or any(key.startswith(p) for p in _PLACEHOLDER_PREFIXES)


class LLMConfigurationError(RuntimeError):
    """Raised when no usable LLM API key is configured."""


def get_llm_provider(
    provider_name: str = "anthropic",
    model:         str | None = None,
) -> LLMProvider:
    """
    Resolve an LLM provider, falling back from Anthropic → OpenAI.
    Raises LLMConfigurationError with clear instructions if neither key is set.
    """
    if provider_name == "anthropic":
        if not _is_placeholder(settings.anthropic_api_key):
            return LLMProviderRegistry.get("anthropic", model)
        # Anthropic not configured — try OpenAI
        logger.warning("anthropic_key_not_set_trying_openai")
        if not _is_placeholder(settings.openai_api_key):
            return LLMProviderRegistry.get("openai", model)
        raise LLMConfigurationError(
            "No LLM API key configured. "
            "Set ANTHROPIC_API_KEY or OPENAI_API_KEY in your .env file."
        )
    return LLMProviderRegistry.get(provider_name, model)
