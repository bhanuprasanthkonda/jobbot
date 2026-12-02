"""S4: log rotation (jobbot/logs.py, for launchd's non-rotating StandardOutPath/
StandardErrorPath) and the shared macOS notify helper (jobbot/notify.py)."""

from __future__ import annotations

from pathlib import Path

from jobbot.logs import rotate
from jobbot.notify import notify


def test_rotate_noop_below_threshold(tmp_path: Path):
    p = tmp_path / "jobbot.out.log"
    p.write_text("small")
    rotate(p, max_bytes=1000)
    assert p.read_text() == "small"
    assert not (tmp_path / "jobbot.out.log.1").exists()


def test_rotate_noop_when_file_missing(tmp_path: Path):
    rotate(tmp_path / "nope.log", max_bytes=1)  # should not raise


def test_rotate_shifts_files_when_over_threshold(tmp_path: Path):
    p = tmp_path / "jobbot.out.log"
    p.write_text("x" * 100)
    (tmp_path / "jobbot.out.log.1").write_text("old-1")

    rotate(p, max_bytes=10, keep=5)

    assert not p.exists()  # rotated away, a fresh run starts a new file
    assert (tmp_path / "jobbot.out.log.1").read_text() == "x" * 100
    assert (tmp_path / "jobbot.out.log.2").read_text() == "old-1"


def test_rotate_drops_oldest_past_keep_limit(tmp_path: Path):
    p = tmp_path / "jobbot.out.log"
    p.write_text("x" * 100)
    for i in range(1, 4):
        (tmp_path / f"jobbot.out.log.{i}").write_text(f"gen{i}")

    rotate(p, max_bytes=10, keep=3)  # keep=3 rotated files survive (.1/.2/.3); gen3 falls off the end

    assert sorted(f.name for f in tmp_path.glob("jobbot.out.log.*")) == [
        "jobbot.out.log.1",
        "jobbot.out.log.2",
        "jobbot.out.log.3",
    ]
    assert (tmp_path / "jobbot.out.log.1").read_text() == "x" * 100
    assert (tmp_path / "jobbot.out.log.2").read_text() == "gen1"
    assert (tmp_path / "jobbot.out.log.3").read_text() == "gen2"


def test_notify_returns_false_when_osascript_missing(monkeypatch):
    import subprocess as sp

    def raise_missing(*a, **kw):
        raise FileNotFoundError("no osascript")

    monkeypatch.setattr(sp, "run", raise_missing)
    assert notify("jobbot", "hi") is False


def test_notify_returns_true_on_success(monkeypatch):
    import subprocess as sp

    calls = []
    monkeypatch.setattr(sp, "run", lambda *a, **kw: calls.append((a, kw)))
    assert notify("jobbot", "hi") is True
    assert len(calls) == 1
    argv = calls[0][0][0]
    assert argv[-2:] == ["jobbot", "hi"], "title/message as argv, not spliced into the script"


def test_notify_text_never_reaches_the_applescript_source(monkeypatch):
    import subprocess as sp

    calls = []
    monkeypatch.setattr(sp, "run", lambda *a, **kw: calls.append(a[0]))
    evil = 'Acme" & (do shell script "touch /tmp/x") & "'
    notify("jobbot", evil)
    script = " ".join(calls[0][:-2])
    assert evil not in script and calls[0][-1] == evil
