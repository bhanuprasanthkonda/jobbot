"""jobbot/reviews.py: append-only review log -> current state, and undo."""

from __future__ import annotations

from pathlib import Path

import pytest

from jobbot import db, reviews


@pytest.fixture
def conn(tmp_path: Path):
    c = db.connect(tmp_path / "t.db")
    db.migrate(c)
    c.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title)"
        " VALUES ('greenhouse','1','h1','queued','Acme','Backend Engineer')"
    )
    return c


def test_toggle_star_sets_and_unsets(conn):
    assert reviews.state_for(conn, 1).starred is False
    assert reviews.toggle_star(conn, 1, "example") is True
    assert reviews.state_for(conn, 1).starred is True
    assert reviews.toggle_star(conn, 1, "example") is False
    assert reviews.state_for(conn, 1).starred is False


def test_star_marks_posting_seen_so_digest_stops_relisting_it(conn):
    reviews.toggle_star(conn, 1, "example")
    assert conn.execute("SELECT seen FROM postings WHERE id = 1").fetchone()[0] == 1


def test_dismiss_sets_reason_and_legacy_not_interested_column(conn):
    reviews.dismiss(conn, 1, "example", "too_senior")
    state = reviews.state_for(conn, 1)
    assert state.dismissed is True
    assert state.dismiss_reason == "too_senior"
    row = conn.execute("SELECT not_interested, seen FROM postings WHERE id = 1").fetchone()
    assert (row["not_interested"], row["seen"]) == (1, 1)


def test_dismiss_rejects_unknown_reason(conn):
    with pytest.raises(ValueError):
        reviews.dismiss(conn, 1, "example", "not_a_real_reason")


def test_mark_applied_un_dismisses_and_sets_default_status(conn):
    reviews.dismiss(conn, 1, "example", "salary")
    reviews.mark_applied(conn, 1, "example", "2026-09-14", "referred by a friend")
    state = reviews.state_for(conn, 1)
    assert state.applied is True
    assert state.dismissed is False
    assert state.applied_at == "2026-09-14"
    assert state.applied_notes == "referred by a friend"
    assert state.status == "applied"
    assert conn.execute("SELECT not_interested FROM postings WHERE id = 1").fetchone()[0] == 0


def test_set_status_overrides_the_implicit_applied_status(conn):
    reviews.mark_applied(conn, 1, "example", "2026-09-14")
    reviews.set_status(conn, 1, "example", "phone_screen")
    assert reviews.state_for(conn, 1).status == "phone_screen"


def test_set_status_rejects_unknown_status(conn):
    with pytest.raises(ValueError):
        reviews.set_status(conn, 1, "example", "ghosted")


def test_notes_accumulate_in_order(conn):
    reviews.add_note(conn, 1, "example", "first note")
    reviews.add_note(conn, 1, "example", "second note")
    notes = reviews.state_for(conn, 1).notes
    assert [n["note"] for n in notes] == ["first note", "second note"]


def test_load_states_only_returns_postings_with_activity(conn):
    conn.execute(
        "INSERT INTO postings (source, external_id, dedupe_hash, status, company, title)"
        " VALUES ('lever','2','h2','queued','Other Co','Data Engineer')"
    )
    reviews.toggle_star(conn, 1, "example")
    states = reviews.load_states(conn, "example")
    assert set(states) == {1}


def test_undo_last_deletes_and_returns_the_most_recent_row(conn):
    reviews.toggle_star(conn, 1, "example")
    reviews.dismiss(conn, 1, "example", "location")
    undone = reviews.undo_last(conn, "example")
    assert undone["action"] == "dismiss"
    assert reviews.state_for(conn, 1).dismissed is False
    assert reviews.state_for(conn, 1).starred is True  # only the last action is undone


def test_undo_last_with_nothing_to_undo_returns_none(conn):
    assert reviews.undo_last(conn, "example") is None


def test_undo_last_is_scoped_to_profile(conn):
    reviews.toggle_star(conn, 1, "example")
    assert reviews.undo_last(conn, "someone_else") is None
    assert reviews.state_for(conn, 1).starred is True
