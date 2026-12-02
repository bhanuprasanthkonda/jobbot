"""Native Anthropic SDK client with prompt caching on the system block."""

from __future__ import annotations

import anthropic

from . import Completion, ProviderError


class AnthropicProvider:
    def __init__(self, api_key: str | None = None, timeout: float = 300):
        self.client = anthropic.Anthropic(api_key=api_key, timeout=timeout)

    def complete(
        self,
        *,
        model: str,
        system: str,
        user: str,
        max_tokens: int,
        json_schema: dict | None,
        thinking: bool,
        prompt_cache: bool,
    ) -> Completion:
        kwargs: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": user}],
        }
        if prompt_cache:
            kwargs["system"] = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        else:
            kwargs["system"] = system
        if json_schema:
            kwargs["output_config"] = {"format": {"type": "json_schema", "schema": json_schema}}
        # Haiku 4.5 still needs budget_tokens and is only used for tiny JSON tasks -> no thinking.
        if thinking and "haiku" not in model:
            kwargs["thinking"] = {"type": "adaptive"}
        try:
            resp = self.client.messages.create(**kwargs)
        except anthropic.APIStatusError as e:
            raise ProviderError(f"anthropic {e.status_code}: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise ProviderError(f"anthropic connection error: {e}") from e
        if resp.stop_reason == "refusal":
            raise ProviderError("anthropic refused the request")
        text = "".join(b.text for b in resp.content if b.type == "text")
        u = resp.usage
        return Completion(
            text=text.strip(),
            tokens_in=u.input_tokens
            + (u.cache_read_input_tokens or 0)
            + (u.cache_creation_input_tokens or 0),
            tokens_out=u.output_tokens,
            cached_tokens=u.cache_read_input_tokens or 0,
            model=resp.model,
        )
