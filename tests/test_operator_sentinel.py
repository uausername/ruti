"""The sentinel: a master lost with the machine is resumed; one closed in the same boot
is only reported; the Admin is restarted when gone and poked when silent."""

from __future__ import annotations

import json
import os
import time

from ruti.operator.sentinel import ADMIN_ABSENT_S, ADMIN_IDLE_S, Sentinel, project_dir
from ruti.operator.waker import Waker, request

NOW = 1_800_000_000.0
FOLDER = "/w/haccp-master"


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


def setup(tmp_path, *, rows=None, cwds=(), boot="b1", run=None):
    clock = Clock()
    calls = []

    def fake(argv):
        calls.append(argv)
        if argv[:2] == ["harness", "ps"]:
            return json.dumps({"harnesses": rows or []})
        if argv[:2] == ["tmux", "list-panes"]:
            return ""
        return json.dumps({"ok": True, "agent": {"id": "new"}})

    w = Waker(run=run or fake, sleep=lambda s: None, now=clock, quota=lambda: {},
              root=tmp_path / "op", trust=lambda f: {})
    w.save({**request(harness_id="m1", folder=FOLDER, checkpoint="/cp/MASTER_RESUME.md",
                      after=NOW - 10, reason="x", now=NOW - 100), "status": "done"})
    state = {"boot": boot, "cwds": list(cwds)}
    s = Sentinel(w, boot=lambda: state["boot"], cwds=lambda: state["cwds"],
                 home=tmp_path / "home", admin=tmp_path / "no-admin")
    return w, s, state, clock, calls


def events(w):
    p = w._dir() / "waker.jsonl"
    return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []


def test_master_lost_with_a_reboot_is_resumed(tmp_path):
    w, s, state, clock, _ = setup(tmp_path, rows=[{"id": "m1", "agent": "Claude Code",
                                                   "state": "working", "folder": FOLDER}],
                                  cwds=[FOLDER])
    tr = project_dir(FOLDER, tmp_path / "home")
    tr.mkdir(parents=True)
    (tr / "s.jsonl").write_text(json.dumps({"message": {"model": "claude-opus-5-5"}}) + "\n")
    s.tick()
    state.update(boot="b2", cwds=[])
    clock.t += 3600
    s.tick()
    req = w.load()
    assert req["status"] == "pending" and req["harness_id"] == "m1"
    assert req["model"] == "opus" and req["checkpoint"] == "/cp/MASTER_RESUME.md"
    assert req["after"] > clock.t
    assert any(e["event"] == "needs_admin" and "rebooted" in e["reason"] for e in events(w))


def test_master_gone_in_the_same_boot_is_only_reported(tmp_path):
    w, s, state, clock, _ = setup(tmp_path, cwds=[FOLDER])
    s.tick()
    state["cwds"] = []
    s.tick()
    assert w.load()["status"] == "done"
    assert any("same boot" in e.get("reason", "") for e in events(w))
    s.tick()  # reported once
    assert sum("same boot" in e.get("reason", "") for e in events(w)) == 1


def test_hold_file_switches_the_master_watch_off(tmp_path):
    w, s, state, clock, _ = setup(tmp_path, cwds=[FOLDER])
    s.tick()
    (w._dir() / "hold-master").touch()
    state.update(boot="b2", cwds=[])
    s.tick()
    assert w.load()["status"] == "done"


def test_a_stale_sighting_is_not_resumed(tmp_path):
    w, s, state, clock, _ = setup(tmp_path, cwds=[FOLDER])
    s.tick()
    state.update(boot="b2", cwds=[])
    clock.t += 2 * 86400
    s.tick()
    assert w.load()["status"] == "done"


def test_admin_gone_is_restarted_after_two_sweeps(tmp_path):
    w, s, state, clock, calls = setup(tmp_path)
    s.admin = tmp_path / "haccp-admin"
    s.admin.mkdir()
    s.tick()
    assert not [c for c in calls if c[:2] == ["harness", "new"]]
    clock.t += ADMIN_ABSENT_S
    s.tick()
    new = [c for c in calls if c[:2] == ["harness", "new"]]
    assert len(new) == 1 and str(s.admin) in new[0]
    clock.t += ADMIN_ABSENT_S
    s.tick()  # rate-limited
    assert len([c for c in calls if c[:2] == ["harness", "new"]]) == 1


def test_silent_admin_in_tmux_is_poked_once_an_hour(tmp_path, monkeypatch):
    w, s, state, clock, calls = setup(tmp_path)
    s.admin = tmp_path / "haccp-admin"
    s.admin.mkdir()
    state["cwds"] = [str(s.admin)]
    tr = project_dir(str(s.admin), tmp_path / "home")
    tr.mkdir(parents=True)
    f = tr / "a.jsonl"
    f.write_text("{}\n")
    os.utime(f, (NOW - ADMIN_IDLE_S - 60, NOW - ADMIN_IDLE_S - 60))
    pasted = []
    monkeypatch.setattr(w, "master_pane", lambda folder: "%5")
    monkeypatch.setattr(w, "_paste", lambda pane, text: pasted.append((pane, text)))
    s.tick()
    assert len(pasted) == 1 and pasted[0][0] == "%5"
    clock.t += 600
    s.tick()
    assert len(pasted) == 1


def test_admin_absence_from_before_a_wsl_restart_does_not_count(tmp_path):
    w, s, state, clock, calls = setup(tmp_path)
    s.admin = tmp_path / "haccp-admin"
    s.admin.mkdir()
    s.tick()  # absent, mark set in boot b1
    clock.t += 3 * ADMIN_ABSENT_S
    s.boot = lambda: "b2"  # WSL restarted; harnessd is still restoring the Admin
    s.tick()
    assert not [c for c in calls if c[:2] == ["harness", "new"]]
    clock.t += ADMIN_ABSENT_S
    s.tick()  # still gone ten minutes into the new boot: now it is restarted
    assert len([c for c in calls if c[:2] == ["harness", "new"]]) == 1
