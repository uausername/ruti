"""Under WSL, a fresher Windows quota.json beats this machine's frozen one."""

from __future__ import annotations

import time

from ruti import quota


def _write(path, captured, five, model):
    quota.write_json(path, {"captured_at_epoch": captured, "model": {"display_name": model},
                            "five_hour": {"used_percentage": five, "resets_at": time.time() + 3600},
                            "seven_day": {"used_percentage": 25, "resets_at": time.time() + 86400}})


def test_fresher_foreign_reading_wins_but_model_stays_local(tmp_path, monkeypatch):
    local, win = tmp_path / "quota.json", tmp_path / "win.json"
    _write(local, time.time() - 6 * 3600, 60, "Opus")
    _write(win, time.time() - 30, 3, "Sonnet")
    monkeypatch.setattr(quota, "QUOTA_FILE", local)
    monkeypatch.setattr(quota, "FOREIGN_QUOTA_FILES", [win])
    q = quota.load()
    assert q.five_hour.used_percentage == 3 and q.freshness == "live" and q.band != quota.UNKNOWN
    assert q.model == "Opus"


def test_older_foreign_reading_is_ignored(tmp_path, monkeypatch):
    local, win = tmp_path / "quota.json", tmp_path / "win.json"
    _write(local, time.time() - 30, 10, "Opus")
    _write(win, time.time() - 600, 90, "Sonnet")
    monkeypatch.setattr(quota, "QUOTA_FILE", local)
    monkeypatch.setattr(quota, "FOREIGN_QUOTA_FILES", [win])
    assert quota.load().five_hour.used_percentage == 10


def test_foreign_alone_when_local_missing(tmp_path, monkeypatch):
    win = tmp_path / "win.json"
    _write(win, time.time() - 30, 7, "Sonnet")
    monkeypatch.setattr(quota, "QUOTA_FILE", tmp_path / "none.json")
    monkeypatch.setattr(quota, "FOREIGN_QUOTA_FILES", [win])
    assert quota.load().five_hour.used_percentage == 7


def test_unknown_band_is_not_blamed_on_the_week():
    old = time.time() - 10 * 3600
    q = quota.Quota(quota.Window(20, time.time() + 3600), quota.Window(99, time.time() + 86400), old)
    assert q.band == quota.UNKNOWN and not q.seven_day_binding


def test_twin_session_warning():
    from ruti.hooks.session_start import twin_sessions

    assert twin_sessions("/h/admin", ["/h/admin", "/h/master"]) is None
    assert "другая сессия" in twin_sessions("/h/admin/", ["/h/admin", "/h/admin/"])
    assert twin_sessions("", ["/x", "/x"]) is None
