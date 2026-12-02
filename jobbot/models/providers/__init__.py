"""Provider clients. Two client types cover everything (openai_compat, anthropic) plus
claude_code, which shells out to the Claude Code CLI on your own Claude subscription."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from jobbot.config import ModelsConfig


@dataclass
class Completion:
    text: str
    tokens_in: int
    tokens_out: int
    cached_tokens: int = 0
    model: str = ""
    reasoning: str | None = None  # thinking text if the endpoint returned it separately


class Provider(Protocol):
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
    ) -> Completion: ...


class ProviderError(RuntimeError):
    pass


def build_providers(cfg: ModelsConfig, env: dict[str, str]) -> dict[str, Provider]:
    from .anthropic import AnthropicProvider
    from .claude_code import ClaudeCodeProvider
    from .openai_compat import OpenAICompatProvider

    out: dict[str, Provider] = {}
    for name, p in cfg.providers.items():
        key = env.get(p.api_key_env, "") if p.api_key_env else ""
        if p.type == "openai_compat":
            out[name] = OpenAICompatProvider(base_url=p.base_url or "", api_key=key, local=p.local)
        elif p.type == "anthropic":
            out[name] = AnthropicProvider(api_key=key or None)
        else:
            out[name] = ClaudeCodeProvider()
    return out
