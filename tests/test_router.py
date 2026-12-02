import json

import pytest
from pydantic import BaseModel

from jobbot import db
from jobbot.config import ModelsConfig
from jobbot.models.providers import ProviderError
from jobbot.models.router import NeedsHuman, Router, est_cost, extract_json
from tests.conftest import FakeProvider


class ScoreResult(BaseModel):
    fit: int
    confidence: float


def cfg(mode: str = "hybrid", cap: float = 2.0) -> ModelsConfig:
    return ModelsConfig.model_validate(
        {
            "mode": mode,
            "providers": {
                "omlx": {"type": "openai_compat", "base_url": "http://x/v1", "local": True},
                "anthropic": {"type": "anthropic"},
            },
            "models": {
                "local": {"provider": "omlx", "model": "qwen", "max_tokens": 100},
                "haiku": {
                    "provider": "anthropic",
                    "model": "claude-haiku-4-5",
                    "price_in": 1,
                    "price_out": 5,
                },
                "sonnet": {
                    "provider": "anthropic",
                    "model": "claude-sonnet-5",
                    "price_in": 2,
                    "price_out": 10,
                    "enabled": False,
                },
                "opus": {"provider": "anthropic", "model": "claude-opus-5", "price_in": 5, "price_out": 25},
            },
            "tasks": {"score": ["local", "haiku", "sonnet", "opus"], "extract_requirements": ["local"]},
            "budgets": {"daily_usd_cap": cap, "warn_usd": 1.0},
        }
    )


def make_router(
    conn, prompts, local: FakeProvider, cloud: FakeProvider, mode="hybrid", cap=2.0, allow_opus=False
):
    return Router(cfg(mode, cap), prompts, conn, {"omlx": local, "anthropic": cloud}, allow_opus=allow_opus)


PAYLOAD = {"resume_summary": "10y planning", "posting_text": "x" * 20000}
GOOD = json.dumps({"fit": 80, "confidence": 0.9})


def test_ladder_filters_by_mode_and_flags(conn, prompts):
    r = make_router(conn, prompts, FakeProvider(), FakeProvider())
    assert r.ladder("score") == ["local", "haiku"]  # sonnet disabled, opus needs allow_opus
    r = make_router(conn, prompts, FakeProvider(), FakeProvider(), allow_opus=True)
    assert r.ladder("score") == ["local", "haiku", "opus"]
    r = make_router(conn, prompts, FakeProvider(), FakeProvider(), mode="local_only")
    assert r.ladder("score") == ["local"]
    with pytest.raises(KeyError):
        r.ladder("no_such_task")


def test_local_success_trims_and_logs(conn, prompts):
    local = FakeProvider(["```json\n" + GOOD + "\n```"])
    r = make_router(conn, prompts, local, FakeProvider())
    res = r.run("score", PAYLOAD, ScoreResult)
    assert res.data.fit == 80 and res.model == "qwen" and res.prompt_version == 3 and res.escalations == 0
    call = local.calls[0]
    assert call["thinking"] is False  # score is a volume task
    assert call["system"].startswith("You are a strict recruiter.")
    assert len(call["user"]) < 9000  # posting_text capped at 8000 chars
    assert "JSON Schema" in call["user"]
    rows = conn.execute("SELECT model, task, tokens_in, tokens_out, est_cost FROM model_usage").fetchall()
    assert [tuple(x) for x in rows] == [("qwen", "score", 100, 20, 0.0)]


def test_json_repair_retry_then_escalate(conn, prompts):
    local = FakeProvider(["not json", '{"fit": "high"}'])  # bad twice -> escalate
    cloud = FakeProvider([GOOD])
    r = make_router(conn, prompts, local, cloud)
    res = r.run("score", PAYLOAD, ScoreResult)
    assert res.model == "claude-haiku-4-5" and res.escalations == 1
    assert len(local.calls) == 2 and "not valid for the schema" in local.calls[1]["user"]
    assert cloud.calls[0]["prompt_cache"] is False
    # paid call cost: 100 in * $1/M + 20 out * $5/M
    assert db.spend_today(conn) == pytest.approx(0.0002)


def test_low_confidence_escalates_but_last_rung_is_accepted(conn, prompts):
    low = json.dumps({"fit": 50, "confidence": 0.2})
    local, cloud = FakeProvider([low]), FakeProvider([low])
    res = make_router(conn, prompts, local, cloud).run("score", PAYLOAD, ScoreResult)
    assert res.model == "claude-haiku-4-5"  # last rung: low confidence is returned, not rejected
    assert len(local.calls) == 1 and len(cloud.calls) == 1


def test_provider_error_moves_to_next_rung(conn, prompts):
    local, cloud = FakeProvider([ProviderError("down")]), FakeProvider([GOOD])
    res = make_router(conn, prompts, local, cloud).run("score", PAYLOAD, ScoreResult)
    assert res.model == "claude-haiku-4-5"


def test_local_only_exhausted_raises_needs_human(conn, prompts):
    local, cloud = FakeProvider(["nope", "nope"]), FakeProvider([GOOD])
    with pytest.raises(NeedsHuman) as e:
        make_router(conn, prompts, local, cloud, mode="local_only").run("score", PAYLOAD, ScoreResult)
    assert "invalid JSON" in e.value.reason and cloud.calls == []


def test_daily_cap_blocks_paid_models(conn, prompts):
    db.log_usage(conn, model="claude-haiku-4-5", task="score", tokens_in=1, tokens_out=1, est_cost=5.0)
    local, cloud = FakeProvider([ProviderError("down")]), FakeProvider([GOOD])
    with pytest.raises(NeedsHuman) as e:
        make_router(conn, prompts, local, cloud, cap=2.0).run("score", PAYLOAD, ScoreResult)
    assert "over daily cap" in e.value.reason and cloud.calls == []


def test_empty_ladder_is_needs_human(conn, prompts):
    r = Router(cfg("local_only"), prompts, conn, {"omlx": FakeProvider(), "anthropic": FakeProvider()})
    r.cfg.tasks["score"] = ["haiku"]
    with pytest.raises(NeedsHuman):
        r.run("score", PAYLOAD, ScoreResult)


def test_thinking_default_per_task_and_override(conn, prompts):
    local = FakeProvider([GOOD, GOOD])
    r = make_router(conn, prompts, local, FakeProvider())
    r.run("score", PAYLOAD, ScoreResult, thinking=True)
    assert local.calls[0]["thinking"] is True


def test_extract_json_and_cost():
    assert extract_json('Sure! ```json\n{"a": 1}\n``` done') == {"a": 1}
    with pytest.raises(json.JSONDecodeError):
        extract_json("nothing here")
    m = cfg().models["sonnet"]
    assert est_cost(m, tokens_in=1_000_000, tokens_out=0, cached=0) == 2.0
    m.price_cached_in = 0.2
    assert est_cost(m, tokens_in=1_000_000, tokens_out=0, cached=1_000_000) == pytest.approx(0.2)
