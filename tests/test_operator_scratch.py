"""Codex scratch folders are swept once quiet for two days."""

from __future__ import annotations

import os

from ruti.operator import scratch

NOW = 1_800_000_000.0


def _dir(base, name, age):
    d = base / "cw" / name
    (d / "flutter").mkdir(parents=True)
    t = NOW - age
    os.utime(d / "flutter", (t, t))
    os.utime(d, (t, t))
    return d


def test_old_quiet_folder_is_removed_fresh_and_kept_stay(tmp_path):
    old = _dir(tmp_path, "sigweb", 3 * 86400)
    fresh = _dir(tmp_path, "pendovl4", 3600)
    keep = _dir(tmp_path, "briefs", 30 * 86400)
    removed = scratch.sweep(tmp_path / "cw", now=NOW, cwds=[])
    assert removed == ["sigweb"] and not old.exists() and fresh.exists() and keep.exists()


def test_recent_child_keeps_folder(tmp_path):
    d = _dir(tmp_path, "rv1", 5 * 86400)
    (d / "new.log").write_text("x")
    os.utime(d / "new.log", (NOW - 60, NOW - 60))
    assert scratch.stale(tmp_path / "cw", now=NOW, cwds=[]) == []


def test_folder_in_use_by_a_process_stays(tmp_path):
    d = _dir(tmp_path, "busy", 5 * 86400)
    assert scratch.stale(tmp_path / "cw", now=NOW, cwds=[str(d / "flutter")]) == []
    assert scratch.stale(tmp_path / "cw", now=NOW, cwds=[str(tmp_path / "cw" / "busy2")]) == [d]


def test_missing_root(tmp_path):
    assert scratch.sweep(tmp_path / "none", now=NOW, cwds=[]) == []
