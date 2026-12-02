"""S4: launchd scheduling. Plist rendering is pure; install/uninstall/status are tested with
`launchctl`/`shutil.which` mocked out — no real LaunchAgents dir or launchctl call (the
human runs `jobbot schedule install` themselves, per this phase's build instructions)."""

from __future__ import annotations

from pathlib import Path

import pytest

from jobbot import schedule


def test_schedule_hours_three_times_a_day():
    assert schedule.schedule_hours() == [9, 13, 16]


def test_render_plist_runs_all_profiles_at_the_hours_with_log_paths():
    xml = schedule.render_plist(
        uv_path="/opt/homebrew/bin/uv",
        repo=Path("/repo"),
        logs_dir=Path("/repo/data/logs"),
    )
    assert "<string>com.jobbot.agent</string>" in xml
    assert "<string>/opt/homebrew/bin/uv</string>" in xml
    assert "<string>run</string>\n        <string>--all</string>" in xml
    assert "--profile" not in xml  # one job for every profile, not one per profile
    assert "/repo/data/logs/jobbot.out.log" in xml
    assert "/repo/data/logs/jobbot.err.log" in xml
    for h in (9, 13, 16):
        assert f"<integer>{h}</integer>" in xml
    assert xml.count("<key>Hour</key>") == 3


def test_install_raises_without_uv_on_path(monkeypatch, tmp_path):
    monkeypatch.setattr(schedule.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="uv not found"):
        schedule.install(tmp_path, tmp_path / "logs")


def test_install_writes_plist_and_calls_launchctl_bootstrap(monkeypatch, tmp_path):
    launch_agents = tmp_path / "LaunchAgents"
    plist_path = launch_agents / "com.jobbot.agent.plist"
    monkeypatch.setattr(schedule, "LAUNCH_AGENTS_DIR", launch_agents)
    monkeypatch.setattr(schedule, "PLIST_PATH", plist_path)
    monkeypatch.setattr(schedule.shutil, "which", lambda name: "/usr/local/bin/uv")

    calls = []

    def fake_run(*a, **kw):
        calls.append((a, kw))
        return _FakeCompleted()

    monkeypatch.setattr(schedule.subprocess, "run", fake_run)
    path = schedule.install(tmp_path, tmp_path / "logs")

    assert path == plist_path
    assert plist_path.exists()
    assert "com.jobbot.agent" in plist_path.read_text()
    assert (tmp_path / "logs").is_dir()
    argv = [c[0][0] for c in calls if c[0][0][0] == "launchctl"]
    assert [a[1] for a in argv] == ["bootout", "bootstrap"]  # reinstall replaces the loaded job
    assert str(plist_path) in argv[-1]


def test_uninstall_returns_false_when_not_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(schedule, "PLIST_PATH", tmp_path / "nope.plist")
    assert schedule.uninstall() is False


def test_uninstall_removes_plist_and_calls_bootout(monkeypatch, tmp_path):
    plist_path = tmp_path / "com.jobbot.agent.plist"
    plist_path.write_text("<plist/>")
    monkeypatch.setattr(schedule, "PLIST_PATH", plist_path)
    calls = []
    monkeypatch.setattr(schedule.subprocess, "run", lambda *a, **kw: calls.append(a) or _FakeCompleted())

    assert schedule.uninstall() is True
    assert not plist_path.exists()
    assert any("bootout" in c[0] for c in calls)


def test_status_not_installed_when_no_plist(monkeypatch, tmp_path):
    monkeypatch.setattr(schedule, "PLIST_PATH", tmp_path / "nope.plist")
    assert schedule.status() == "not installed"


def test_status_loaded_when_launchctl_list_succeeds(monkeypatch, tmp_path):
    plist_path = tmp_path / "com.jobbot.agent.plist"
    plist_path.write_text("<plist/>")
    monkeypatch.setattr(schedule, "PLIST_PATH", plist_path)
    monkeypatch.setattr(schedule.subprocess, "run", lambda *a, **kw: _FakeCompleted(returncode=0))
    assert schedule.status() == "loaded"


def test_status_plist_present_but_not_loaded(monkeypatch, tmp_path):
    plist_path = tmp_path / "com.jobbot.agent.plist"
    plist_path.write_text("<plist/>")
    monkeypatch.setattr(schedule, "PLIST_PATH", plist_path)
    monkeypatch.setattr(schedule.subprocess, "run", lambda *a, **kw: _FakeCompleted(returncode=1))
    assert schedule.status() == "plist present but not loaded"


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "0"):
        self.returncode = returncode
        self.stdout = stdout
