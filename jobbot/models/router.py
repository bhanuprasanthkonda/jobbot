"""The only door to an LLM. `router.run(task, payload, schema)` picks the cheapest tier
that can do the task (ladder from models.yaml, filtered by mode), trims the payload, renders
the vault prompt, validates the JSON output, escalates on failure / low confidence, logs
usage with est_cost, and enforces the daily USD cap."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass

from pydantic import BaseModel, ValidationError

from jobbot import db
from jobbot.config import ModelCfg, ModelsConfig
from jobbot.models.prompts import PromptStore, render
from jobbot.models.providers import Provider, ProviderError
from jobbot.models.providers.openai_compat import schema_instruction

log = logging.getLogger("jobbot.router")

# Hard caps (chars, ~4 chars/token) on the big payload fields. Stages should trim before
# calling; this is the safety net that guarantees no raw page ever reaches a model.
TRIM_CHARS: dict[str, int] = {
    "posting_text": 8000,
    "page_text": 8000,
    "a11y_tree": 16000,
    "base_resume": 24000,
}
# Tasks where a few seconds of reasoning helps. Everything else: thinking off.
THINKING_TASKS = {"summarise_resume", "tailor_resume", "screening_answers", "cover_letter", "drive_form"}
LOW_CONFIDENCE = 0.6
MAX_ATTEMPTS_PER_MODEL = 2  # first try + one JSON-repair retry


class NeedsHuman(Exception):
    """Ladder exhausted. The caller marks the item needs_human; nothing is retried on a paid tier."""

    def __init__(self, task: str, reason: str):
        super().__init__(f"{task}: {reason}")
        self.task, self.reason = task, reason


@dataclass
class RouterResult[T: BaseModel]:
    data: T
    model: str  # model id actually used
    prompt_version: int
    tokens_in: int
    tokens_out: int
    escalations: int


def extract_json(text: str) -> dict:
    """Take the first {...} object out of a reply, tolerating ``` fences and chatter."""
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise json.JSONDecodeError("no JSON object found", text, 0)
    return json.loads(text[start : end + 1])


def est_cost(m: ModelCfg, tokens_in: int, tokens_out: int, cached: int) -> float:
    cached_price = m.price_cached_in if m.price_cached_in is not None else m.price_in
    fresh = max(tokens_in - cached, 0)
    return (fresh * m.price_in + cached * cached_price + tokens_out * m.price_out) / 1_000_000


class Router:
    def __init__(
        self,
        cfg: ModelsConfig,
        prompts: PromptStore,
        conn: sqlite3.Connection,
        providers: dict[str, Provider],
        allow_opus: bool = False,
    ):
        self.cfg, self.prompts, self.conn, self.providers = cfg, prompts, conn, providers
        self.allow_opus = allow_opus
        self._warned = False

    # --- ladder -----------------------------------------------------------
    def ladder(self, task: str) -> list[str]:
        names = self.cfg.tasks.get(task)
        if names is None:
            raise KeyError(f"task '{task}' has no ladder in models.yaml")
        out: list[str] = []
        for name in names:
            m = self.cfg.models.get(name)
            if m is None:
                raise KeyError(f"ladder for '{task}' names unknown model '{name}'")
            local = self.cfg.providers[m.provider].local
            if not m.enabled:
                continue
            if self.cfg.mode == "local_only" and not local:
                continue
            if "opus" in m.model and not self.allow_opus:
                continue
            out.append(name)
        return out

    def _over_budget(self, m: ModelCfg) -> bool:
        if not m.paid:
            return False
        spent = db.spend_today(self.conn)
        if spent >= self.cfg.budgets.warn_usd and not self._warned:
            log.warning("daily spend $%.2f past warn level $%.2f", spent, self.cfg.budgets.warn_usd)
            self._warned = True
        if spent >= self.cfg.budgets.daily_usd_cap:
            log.warning(
                "daily cap $%.2f reached (spent $%.2f); skipping %s",
                self.cfg.budgets.daily_usd_cap,
                spent,
                m.model,
            )
            return True
        return False

    # --- run --------------------------------------------------------------
    def run[T: BaseModel](
        self, task: str, payload: dict, schema: type[T], thinking: bool | None = None
    ) -> RouterResult[T]:
        prompt = self.prompts.get(task)
        payload = {
            k: (v[: TRIM_CHARS[k]] if k in TRIM_CHARS and isinstance(v, str) else v)
            for k, v in payload.items()
        }
        static, tail = prompt.split_static()
        # system = static instructions (cacheable); user = the variable tail + schema
        json_schema = schema.model_json_schema()
        system = static
        user_base = render(tail, payload) + schema_instruction(json_schema)
        think = thinking if thinking is not None else task in THINKING_TASKS

        ladder = self.ladder(task)
        if not ladder:
            raise NeedsHuman(task, f"no model available in mode {self.cfg.mode}")
        errors: list[str] = []
        escalations = 0
        for idx, name in enumerate(ladder):
            m = self.cfg.models[name]
            if self._over_budget(m):
                errors.append(f"{name}: over daily cap")
                continue
            provider = self.providers[m.provider]
            user = user_base
            last_is = idx == len(ladder) - 1
            for attempt in range(MAX_ATTEMPTS_PER_MODEL):
                try:
                    comp = provider.complete(
                        model=m.model,
                        system=system,
                        user=user,
                        max_tokens=m.max_tokens,
                        json_schema=json_schema,
                        thinking=think,
                        prompt_cache=m.prompt_cache,
                    )
                except ProviderError as e:
                    errors.append(f"{name}: {e}")
                    log.warning("%s %s failed: %s", task, name, e)
                    break
                cost = est_cost(m, comp.tokens_in, comp.tokens_out, comp.cached_tokens)
                db.log_usage(
                    self.conn,
                    model=comp.model or m.model,
                    task=task,
                    tokens_in=comp.tokens_in,
                    tokens_out=comp.tokens_out,
                    est_cost=cost,
                )
                try:
                    data = schema.model_validate(extract_json(comp.text))
                except (json.JSONDecodeError, ValidationError, ValueError) as e:
                    errors.append(f"{name} attempt {attempt + 1}: invalid JSON ({str(e)[:120]})")
                    user = user_base + _repair_note(e)
                    continue
                conf = getattr(data, "confidence", None)
                if conf is not None and conf < LOW_CONFIDENCE and not last_is:
                    errors.append(f"{name}: confidence {conf:.2f} < {LOW_CONFIDENCE}")
                    break
                return RouterResult(
                    data=data,
                    model=comp.model or m.model,
                    prompt_version=prompt.version,
                    tokens_in=comp.tokens_in,
                    tokens_out=comp.tokens_out,
                    escalations=escalations,
                )
            escalations += 1
        raise NeedsHuman(task, "; ".join(errors) or "ladder exhausted")


def _repair_note(err: Exception) -> str:
    return (
        "\n\nYour previous reply was not valid for the schema: "
        f"{str(err)[:300]}\nReply again with ONLY the corrected JSON object."
    )
