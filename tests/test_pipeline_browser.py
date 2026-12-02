"""S4: wiring LinkedIn/Indeed browser hits into `jobbot/discover/pipeline.py` — company
resolution/registration, the gating (enabled/due/blocked) that decides whether Playwright
even gets launched, and end-to-end storage through `run_discovery`. No live network calls;
`run_browser_discovery`'s "not logged in" path is exercised with a real (headless) Playwright
launch against an empty scratch profile dir, since that's exactly what it does live and
costs no network."""

from __future__ import annotations

from datetime import UTC

import httpx

from jobbot.config import CriteriaConfig, SourcesConfig
from jobbot.discover import pipeline
from jobbot.discover.base import RawPosting

GH_JOBS_ACME2 = """
{"jobs": [{
    "id": 555, "absolute_url": "https://boards.greenhouse.io/acme2/jobs/555",
    "location": {"name": "Remote"}, "title": "Senior Backend Engineer",
    "content": "<p>Full text from the ATS, not the LinkedIn snippet.</p>"
}]}
"""


def _criteria(**overrides) -> CriteriaConfig:
    base = {"functions": ["backend"], "queries": ["backend engineer"]}
    base.update(overrides)
    return CriteriaConfig.model_validate(base)


def _sources_cfg(**overrides) -> SourcesConfig:
    base = {"companies": [], "browser_sources": {}}
    base.update(overrides)
    return SourcesConfig.model_validate(base)


# --- _register_resolved_companies -----------------------------------------------------------


def test_register_resolved_companies_adds_new_and_skips_known():
    sources_cfg = _sources_cfg(companies=[{"name": "Already Known", "ats": "lever", "slug": "known"}])
    hits = [
        RawPosting(
            source="linkedin", external_id="1", company="Acme2", title="x",
            apply_url="https://boards.greenhouse.io/acme2/jobs/555",
        ),
        RawPosting(
            source="linkedin", external_id="2", company="Already Known", title="x",
            apply_url="https://jobs.lever.co/known/999",
        ),
        RawPosting(source="indeed", external_id="3", company="No Apply Link", title="x", apply_url=None),
    ]  # fmt: skip

    added = pipeline._register_resolved_companies(sources_cfg, hits)

    assert [c.name for c in added] == ["Acme2"]
    assert {c.name for c in sources_cfg.companies} == {"Already Known", "Acme2"}
    new = next(c for c in sources_cfg.companies if c.name == "Acme2")
    assert new.ats == "greenhouse" and new.slug == "acme2"


def test_register_resolved_companies_noop_when_nothing_resolves():
    sources_cfg = _sources_cfg()
    hits = [RawPosting(source="linkedin", external_id="1", company="X", title="t", apply_url=None)]
    assert pipeline._register_resolved_companies(sources_cfg, hits) == []
    assert sources_cfg.companies == []


# --- run_browser_discovery gating: no Playwright launch unless something is due -----------


def test_run_browser_discovery_no_sources_enabled_is_a_noop(tmp_path):
    postings, errors = pipeline.run_browser_discovery(
        criteria=_criteria(), sources_cfg=_sources_cfg(), profile_data_dir=tmp_path, only_source=None
    )
    assert postings == [] and errors == []


def test_run_browser_discovery_skips_blocked_source_without_launching_browser(tmp_path):
    from datetime import datetime, timedelta

    state = {"linkedin": {"blocked_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                           "reason": "captcha"}}  # fmt: skip
    pipeline.browser_.save_state(tmp_path, state)
    sources_cfg = _sources_cfg(browser_sources={"linkedin": {"enabled": True, "min_interval_hours": 3}})

    postings, errors = pipeline.run_browser_discovery(
        criteria=_criteria(), sources_cfg=sources_cfg, profile_data_dir=tmp_path, only_source=None
    )
    assert postings == []
    assert len(errors) == 1 and "blocked until" in errors[0] and "captcha" in errors[0]


def test_run_browser_discovery_only_source_filters_to_one_name(tmp_path):
    sources_cfg = _sources_cfg(
        browser_sources={
            "linkedin": {"enabled": True, "min_interval_hours": 3},
            "indeed": {"enabled": True, "min_interval_hours": 3},
        }
    )
    # only_source="greenhouse" (an ATS name, not a browser source) -> neither browser source
    # is a candidate, so this returns immediately without touching Playwright at all.
    postings, errors = pipeline.run_browser_discovery(
        criteria=_criteria(), sources_cfg=sources_cfg, profile_data_dir=tmp_path, only_source="greenhouse"
    )
    assert postings == [] and errors == []


def test_run_browser_discovery_skips_cleanly_when_not_logged_in(tmp_path):
    """Real (headless) Playwright launch against a fresh, empty profile dir — exactly what a
    live run does before `jobbot browser login` has ever been run. No network call: an empty
    persistent-context profile just has no cookies, so this never navigates anywhere."""
    sources_cfg = _sources_cfg(browser_sources={"linkedin": {"enabled": True, "min_interval_hours": 3}})

    postings, errors = pipeline.run_browser_discovery(
        criteria=_criteria(), sources_cfg=sources_cfg, profile_data_dir=tmp_path, only_source=None
    )

    assert postings == []
    assert len(errors) == 1
    assert "not logged in" in errors[0] and "jobbot browser login" in errors[0]
    # gating state (due-ness) is untouched by a skipped source - not a completed run
    state = pipeline.browser_.load_state(tmp_path)
    assert "linkedin" not in state


# --- end-to-end through run_discovery: browser hit -> resolved company -> ATS re-fetch -----


def _client_factory(routes: dict[tuple, str]):
    def handler(request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.host, request.url.path)
        body = routes.get(key)
        return httpx.Response(200, text=body) if body else httpx.Response(404, text="{}")

    def factory(timeout: float = 20.0) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    return factory


def test_run_discovery_stores_browser_hit_and_registers_resolved_company(conn, monkeypatch, tmp_path):
    browser_hit = RawPosting(
        source="linkedin",
        external_id="lnk1",
        company="Acme2",
        title="Senior Backend Engineer",
        location="Remote",
        apply_url="https://boards.greenhouse.io/acme2/jobs/555",
    )
    monkeypatch.setattr(
        pipeline, "run_browser_discovery", lambda **kw: ([browser_hit], ["indeed: not logged in — skipping"])
    )
    saved: list[SourcesConfig] = []
    monkeypatch.setattr(pipeline, "save_sources_config", lambda cfg: saved.append(cfg))
    monkeypatch.setattr(
        pipeline,
        "build_http_client",
        _client_factory({("GET", "boards-api.greenhouse.io", "/v1/boards/acme2/jobs"): GH_JOBS_ACME2}),
    )

    stats = pipeline.run_discovery(
        conn,
        criteria=_criteria(salary_floor=0, keep_if_salary_unknown=True),
        sources_cfg=_sources_cfg(),
        env={},
        cache_dir=tmp_path / "cache",
        browser_data_dir=tmp_path,
    )

    assert "indeed: not logged in — skipping" in stats.errors
    assert len(saved) == 1  # the newly-resolved company was persisted to sources.yaml
    assert saved[0].companies[0].name == "Acme2" and saved[0].companies[0].ats == "greenhouse"

    rows = {r["source"]: r for r in conn.execute("SELECT * FROM postings ORDER BY source")}
    assert set(rows) == {"linkedin", "greenhouse"}
    # the LinkedIn hit itself is stored (kept even though apply_url will lose the dedupe)...
    # ...but the real ATS record (fetched this same run because the company got registered)
    # wins the cross-source dedupe and carries the full description
    assert rows["greenhouse"]["status"] == "filtered"
    assert "Full text from the ATS" in rows["greenhouse"]["description"]
    assert rows["linkedin"]["status"] == "skipped"
    assert rows["linkedin"]["reason"] == "duplicate_of:greenhouse:555"


def test_run_discovery_browser_data_dir_none_never_touches_browser_module(conn, monkeypatch, tmp_path):
    """Default behaviour (no browser_data_dir passed) is unchanged from pre-S4 — the existing
    ATS/aggregator-only test suite in test_pipeline.py relies on this."""
    called = []
    monkeypatch.setattr(pipeline, "run_browser_discovery", lambda **kw: called.append(1) or ([], []))
    routes = {("GET", "boards-api.greenhouse.io", "/v1/boards/x/jobs"): "{}"}
    monkeypatch.setattr(pipeline, "build_http_client", _client_factory(routes))
    pipeline.run_discovery(
        conn, criteria=_criteria(), sources_cfg=_sources_cfg(), env={}, cache_dir=tmp_path / "cache"
    )
    assert called == []
