"""Dashboard: routes render 200, GET never mutates, POST requires the CSRF header, actions
persist to the `reviews` table, and the share-mode password gate works. Two fixture profiles
("alice", "bob") exercise the multi-profile `/` picker and `/p/<name>/...` routing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from jobbot import db
from jobbot.config import Profile, Settings
from jobbot.web.app import create_app


def _make_profile(profiles_dir: Path, name: str) -> Profile:
    d = profiles_dir / name
    d.mkdir(parents=True)
    (d / "criteria.yaml").write_text("functions: []\n")
    prof = Profile(name=name, dir=d)
    conn = db.connect(prof.db_path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
        " remote, near_home, salary_min, salary_max, apply_url, description)"
        " VALUES ('greenhouse','1','h1','queued','Acme','Senior Backend Engineer','Remote',"
        "1,0,140000,160000,'https://acme.example.com/1','Full description text here.')"
    )
    conn.execute(
        "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags)"
        " VALUES (1,'qwen',3,85,'[\"match\"]','[]','[]')"
    )
    conn.close()
    return prof


@dataclass
class Rig:
    client: TestClient
    profiles_dir: Path
    alice: Profile
    bob: Profile


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    profiles_dir = tmp_path / "profiles"
    alice = _make_profile(profiles_dir, "alice")
    bob = _make_profile(profiles_dir, "bob")
    settings = Settings(vault_path=tmp_path / "vault", score_threshold=60, port=8787)
    app = create_app(settings, profiles_dir=profiles_dir)
    return Rig(client=TestClient(app), profiles_dir=profiles_dir, alice=alice, bob=bob)


def _csrf(rig: Rig) -> str:
    return rig.client.app.state.csrf_token


# --- profile picker ------------------------------------------------------------------------


def test_home_lists_both_fixture_profiles(rig: Rig):
    resp = rig.client.get("/")
    assert resp.status_code == 200
    assert "alice" in resp.text
    assert "bob" in resp.text


def test_unknown_profile_404s(rig: Rig):
    resp = rig.client.get("/p/nobody/queue")
    assert resp.status_code == 404


# --- per-profile pages, for both fixture profiles -------------------------------------------


@pytest.mark.parametrize("name", ["alice", "bob"])
def test_queue_returns_200_and_renders_the_card(rig: Rig, name: str):
    resp = rig.client.get(f"/p/{name}/queue")
    assert resp.status_code == 200
    assert "Senior Backend Engineer" in resp.text


def test_queue_filter_form_submit_with_blank_fields(rig: Rig):
    # the browser sends every field, blank ones as "" (min_fit= must not 422)
    resp = rig.client.get("/p/alice/queue?location=&source=&min_fit=&q=Backend")
    assert resp.status_code == 200
    assert "Senior Backend Engineer" in resp.text


@pytest.mark.parametrize("name", ["alice", "bob"])
def test_all_returns_200(rig: Rig, name: str):
    resp = rig.client.get(f"/p/{name}/all")
    assert resp.status_code == 200
    assert "Acme" in resp.text


def test_all_csv_export(rig: Rig):
    resp = rig.client.get("/p/alice/all?export=csv")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    assert "Acme" in resp.text


@pytest.mark.parametrize("page", ["shortlist", "applied", "dismissed", "stats", "usage", "settings"])
def test_other_pages_return_200(rig: Rig, page: str):
    resp = rig.client.get(f"/p/alice/{page}")
    assert resp.status_code == 200


def test_job_detail_returns_200_with_open_posting_link(rig: Rig):
    resp = rig.client.get("/p/alice/job/1")
    assert resp.status_code == 200
    assert "Open posting" in resp.text
    assert "https://acme.example.com/1" in resp.text


def test_job_detail_404_for_missing_posting(rig: Rig):
    resp = rig.client.get("/p/alice/job/999")
    assert resp.status_code == 404


def test_no_route_lets_get_mutate_a_posting(rig: Rig):
    mutating_get_routes = [
        r
        for r in rig.client.app.routes
        if isinstance(r, Route) and "GET" in r.methods and "/postings/{" in r.path
    ]
    assert mutating_get_routes == []


# --- actions: CSRF + persistence ------------------------------------------------------------


def test_post_without_csrf_is_refused(rig: Rig):
    resp = rig.client.post("/p/alice/postings/1/star")
    assert resp.status_code == 403
    conn = db.connect(rig.alice.db_path)
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_star_toggles_and_persists(rig: Rig):
    token = _csrf(rig)
    resp = rig.client.post("/p/alice/postings/1/star", headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert "Unstar" in resp.text
    conn = db.connect(rig.alice.db_path)
    assert conn.execute("SELECT action FROM reviews ORDER BY id DESC LIMIT 1").fetchone()[0] == "star"
    resp2 = rig.client.post("/p/alice/postings/1/star", headers={"X-CSRF-Token": token})
    assert "Unstar" not in resp2.text


def test_dismiss_persists_reason_and_drops_out_of_queue(rig: Rig):
    token = _csrf(rig)
    resp = rig.client.post(
        "/p/alice/postings/1/dismiss", headers={"X-CSRF-Token": token}, data={"reason": "too_senior"}
    )
    assert resp.status_code == 200
    assert "dismissed" in resp.text
    queue = rig.client.get("/p/alice/queue")
    assert "Senior Backend Engineer" not in queue.text
    dismissed = rig.client.get("/p/alice/dismissed")
    assert "too_senior" in dismissed.text


def test_mark_applied_persists_and_shows_on_applied_page(rig: Rig):
    token = _csrf(rig)
    resp = rig.client.post(
        "/p/alice/postings/1/applied",
        headers={"X-CSRF-Token": token},
        data={"applied_date": "2026-09-14", "notes": "referred"},
    )
    assert resp.status_code == 200
    applied_page = rig.client.get("/p/alice/applied")
    assert "2026-09-14" in applied_page.text
    assert "referred" in applied_page.text


def test_actions_on_one_profile_do_not_affect_the_other(rig: Rig):
    token = _csrf(rig)
    rig.client.post("/p/alice/postings/1/star", headers={"X-CSRF-Token": token})
    bob_conn = db.connect(rig.bob.db_path)
    assert bob_conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_undo_reverts_the_last_action(rig: Rig):
    token = _csrf(rig)
    rig.client.post("/p/alice/postings/1/star", headers={"X-CSRF-Token": token})
    resp = rig.client.post("/p/alice/undo", headers={"X-CSRF-Token": token})
    assert resp.status_code == 200
    assert "star" in resp.text
    conn = db.connect(rig.alice.db_path)
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


# --- share-mode password gate ----------------------------------------------------------------


@pytest.fixture
def shared_rig(tmp_path: Path) -> Rig:
    from jobbot.web.auth import hash_password

    profiles_dir = tmp_path / "profiles"
    alice = _make_profile(profiles_dir, "alice")
    bob = _make_profile(profiles_dir, "bob")
    settings = Settings(
        vault_path=tmp_path / "vault",
        score_threshold=60,
        port=8787,
        share=True,
        dashboard_password=hash_password("s3cret"),
    )
    app = create_app(settings, profiles_dir=profiles_dir)
    return Rig(client=TestClient(app), profiles_dir=profiles_dir, alice=alice, bob=bob)


def test_share_mode_redirects_unauthenticated_get_to_login(shared_rig: Rig):
    resp = shared_rig.client.get("/p/alice/queue", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")


def test_share_mode_refuses_unauthenticated_post(shared_rig: Rig):
    resp = shared_rig.client.post("/p/alice/postings/1/star")
    assert resp.status_code == 401


def test_login_with_wrong_password_is_rejected(shared_rig: Rig):
    resp = shared_rig.client.post("/login", data={"password": "wrong", "next": "/"})
    assert resp.status_code == 401


def test_login_with_correct_password_grants_access(shared_rig: Rig):
    resp = shared_rig.client.post(
        "/login", data={"password": "s3cret", "next": "/p/alice/queue"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert "jobbot_session" in resp.cookies
    resp2 = shared_rig.client.get("/p/alice/queue")
    assert resp2.status_code == 200
    assert "Senior Backend Engineer" in resp2.text


# --- S8 source switches -------------------------------------------------------------------


def test_settings_page_shows_source_toggles(rig: Rig):
    resp = rig.client.get("/p/alice/settings")
    assert resp.status_code == 200
    assert "settings/sources/linkedin/toggle" in resp.text
    # one toggle per source (counted by URL: the page has other checkboxes, e.g. Search criteria)
    assert resp.text.count("/settings/sources/") == 11


def test_toggle_source_flips_vault_settings_yaml(rig: Rig, tmp_path: Path):
    # the vault's Config/settings.yaml is the only copy the toggle writes (never the repo's)
    settings_file = tmp_path / "vault" / "Config" / "settings.yaml"
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text("# comment\nsources: {linkedin: false}\n")
    resp = rig.client.post("/p/alice/settings/sources/linkedin/toggle", headers={"X-CSRF-Token": _csrf(rig)})
    assert resp.status_code == 200
    assert "# comment" in settings_file.read_text() and "linkedin: true" in settings_file.read_text()
    assert (
        rig.client.post(
            "/p/alice/settings/sources/myspace/toggle", headers={"X-CSRF-Token": _csrf(rig)}
        ).status_code
        == 404
    )
    assert rig.client.post("/p/alice/settings/sources/linkedin/toggle").status_code == 403


def test_queue_sorts_by_posted_and_added_date(rig: Rig):
    conn = db.connect(rig.alice.db_path)
    # (title, posted_at, first_seen, fit): posted_at mixes ISO and Lever's epoch-ms on purpose
    rows = [
        ("Old post, added today", "2026-08-01T10:00:00-04:00", "2026-10-05 10:00:00", 70),
        ("New post (epoch ms), added long ago", "1790000000000", "2026-09-01 10:00:00", 65),
    ]
    for i, (title, posted, seen, fit) in enumerate(rows, start=2):
        conn.execute(
            "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
            " remote, apply_url, posted_at, first_seen)"
            " VALUES ('lever',?,?,'queued','Beta',?,'Remote',1,?,?,?)",
            (str(i), f"h{i}", title, f"https://beta.example.com/{i}", posted, seen),
        )
        conn.execute(
            "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags)"
            " VALUES (?,'qwen',3,?,'[]','[]','[]')",
            (i, fit),
        )
    conn.execute("UPDATE postings SET first_seen = '2026-08-15 09:00:00' WHERE id = 1")  # seed: added first
    conn.commit()

    def order(sort: str) -> list[str]:
        html = rig.client.get(f"/p/alice/queue?sort={sort}").text
        titles = ["Senior Backend Engineer", rows[0][0], rows[1][0]]
        return sorted(titles, key=html.index)

    assert order("fit") == ["Senior Backend Engineer", rows[0][0], rows[1][0]]  # 85, 70, 65
    assert order("posted")[0] == rows[1][0]  # epoch-ms 1790000000000 = 2026-09-21, newest
    assert order("added") == [rows[0][0], rows[1][0], "Senior Backend Engineer"]  # 10-05, 09-01, 08-15
    # sort travels in chip URLs but is never a chip itself
    html = rig.client.get("/p/alice/queue?sort=posted&q=Beta").text
    assert "sort=posted" in html and "Remove filter “Beta”" in html and "Remove filter sort" not in html


def test_queue_sorts_by_pay_and_hides_known_pay_under_target(rig: Rig):
    conn = db.connect(rig.alice.db_path)
    # (title, salary_min, salary_max, fit); the seed posting is fit 85, $140k-$160k
    rows = [("Rich Co role", 230_000, 260_000, 60), ("No salary role", None, None, 70)]
    for i, (title, lo, hi, fit) in enumerate(rows, start=2):
        conn.execute(
            "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title, location,"
            " remote, apply_url, salary_min, salary_max)"
            " VALUES ('lever',?,?,'queued','Beta',?,'Remote',1,?,?,?)",
            (str(i), f"h{i}", title, f"https://beta.example.com/{i}", lo, hi),
        )
        conn.execute(
            "INSERT INTO scores (posting_id, model, prompt_version, fit, reasons, gaps, red_flags)"
            " VALUES (?,'qwen',3,?,'[]','[]','[]')",
            (i, fit),
        )
    conn.commit()
    (rig.alice.dir / "criteria.yaml").write_text("functions: []\ntc_floor: 200000\n")
    html = rig.client.get("/p/alice/queue?sort=pay").text
    titles = ["Rich Co role", "Senior Backend Engineer", "No salary role"]
    assert sorted(titles, key=html.index) == titles  # pay beats fit; unknown pay sinks
    html = rig.client.get("/p/alice/queue?sort=pay&pay_target=1").text
    assert "Rich Co role" in html and "Senior Backend Engineer" not in html
    assert "No salary role" in html  # unknown pay is never hidden
    assert "pay ≥ target" in html  # chip


def test_mark_applied_writes_a_record_shown_on_the_detail_page(rig: Rig):
    (rig.alice.dir / "resume.pdf").write_bytes(b"%PDF")
    resp = rig.client.post(
        "/p/alice/postings/1/applied",
        headers={"X-CSRF-Token": _csrf(rig)},
        data={"applied_date": "2026-12-01"},
    )
    assert resp.status_code == 200
    html = rig.client.get("/p/alice/job/1").text
    assert "Application record" in html and "https://acme.example.com/1" in html
    assert "resume@" in html and "Full description text here." in html
