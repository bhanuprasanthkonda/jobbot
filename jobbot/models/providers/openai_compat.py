"""Any OpenAI-compatible /v1/chat/completions endpoint: oMLX, Ollama, LM Studio, OpenAI,
Gemini (compat endpoint), OpenRouter, ... For local endpoints `model: auto` resolves to the
loaded model (oMLX /v1/models/status, else the single entry in /v1/models)."""

from __future__ import annotations

import json
import re

import httpx

from . import Completion, ProviderError

_THINK = re.compile(r"<think>(.*?)</think>\s*", re.S)
TEMPERATURE = 0.2  # JSON tasks; low but not zero so Qwen's thinking mode still samples sanely


class OpenAICompatProvider:
    def __init__(self, base_url: str, api_key: str = "", local: bool = False, timeout: float = 300):
        self.base_url = base_url.rstrip("/")
        self.local = local
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.http = httpx.Client(base_url=self.base_url, headers=headers, timeout=timeout)
        self._auto: str | None = None

    # --- model discovery -------------------------------------------------
    def list_models(self) -> list[str]:
        r = self.http.get("/models")
        r.raise_for_status()
        return [m["id"] for m in r.json().get("data", [])]

    def loaded_models(self) -> list[str] | None:
        """oMLX-only: models actually resident in memory. None if the endpoint lacks it."""
        r = self.http.get("/models/status")
        if r.status_code != 200:
            return None
        return [m["id"] for m in r.json().get("models", []) if m.get("loaded")]

    def resolve_model(self, model: str) -> str:
        if model != "auto":
            return model
        if self._auto:
            return self._auto
        loaded = self.loaded_models()
        if loaded:
            self._auto = loaded[0]
            return self._auto
        all_models = self.list_models()
        if len(all_models) == 1:
            self._auto = all_models[0]
            return self._auto
        raise ProviderError(
            f"model: auto but nothing is loaded at {self.base_url} and {len(all_models)} models "
            f"are available ({all_models}); pin `model:` in models.yaml or load one"
        )

    # --- completion --------------------------------------------------------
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
        model = self.resolve_model(model)
        body: dict = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens,
            "temperature": TEMPERATURE,
        }
        if self.local:
            # Qwen3 thinking toggle. oMLX honours the top-level key (verified 2026-09-13);
            # chat_template_kwargs is the vLLM/Ollama spelling. Cloud APIs would 400 on both.
            body["enable_thinking"] = thinking
            body["chat_template_kwargs"] = {"enable_thinking": thinking}
        r = self.http.post("/chat/completions", json=body)
        if r.status_code >= 400:
            raise ProviderError(f"{self.base_url} {r.status_code}: {r.text[:300]}")
        data = r.json()
        msg = data["choices"][0]["message"]
        text = msg.get("content") or ""
        reasoning = msg.get("reasoning_content") or msg.get("reasoning")
        m = _THINK.search(text)
        if m:
            reasoning = (reasoning or "") + m.group(1)
            text = _THINK.sub("", text)
        usage = data.get("usage") or {}
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
        return Completion(
            text=text.strip(),
            tokens_in=int(usage.get("prompt_tokens", 0)),
            tokens_out=int(usage.get("completion_tokens", 0)),
            cached_tokens=int(cached),
            model=data.get("model", model),
            reasoning=reasoning or None,
        )


def schema_instruction(json_schema: dict | None) -> str:
    if not json_schema:
        return ""
    return "\n\nRespond with a single JSON object matching this JSON Schema, nothing else:\n" + json.dumps(
        json_schema, separators=(",", ":")
    )
