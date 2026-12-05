"""The master waker, driven by a fake harness/tmux and a fake clock."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from ruti import flow_harness, modes
from ruti.operator import waker
from ruti.operator.waker import Waker

FOLDER = "/mnt/c/mycode/haccp/.ruti/harness-local-20261109/worktrees/haccp-master-x"
NOW = 1_800_000_000.0


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class Fake:
    def __init__(self, state="idle", last=NOW - 600, pane=True, after_paste="working", new_ok=True,
                 new_state="working", screen="", close_needs_now=False):
        self.rows = [{"id": "old", "agent": "Claude Code", "state": state, "folder": FOLDER,
                      "lastActive": iso(last)}] if state else []
        self.pane, self.after_paste, self.new_ok = pane, after_paste, new_ok
        self.new_state, self.screen, self.close_needs_now = new_state, screen, close_needs_now
        self.calls: list[list[str]] = []
        self.trusted: list[str] = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:2] == ["harness", "ps"]:
            return json.dumps({"harnesses": self.rows})
        if argv[:2] == ["tmux", "list-panes"]:
            return f"%1|claude|{FOLDER}\n%0|bash|/home/dima\n" if self.pane else "%0|bash|/home/dima\n"
        if argv[:2] == ["tmux", "send-keys"] and argv[-1] == "Enter":
            if self.after_paste and self.rows:
                self.rows[0]["state"] = self.after_paste
            return ""
        if argv[:2] == ["tmux", "load-buffer"]:
            self.pasted = open(argv[-1], encoding="utf-8").read()
            return ""
        if argv[:2] == ["tmux", "capture-pane"]:
            return self.screen
        if argv[:1] == ["tmux"]:
            return ""
        if argv[:2] == ["harness", "new"]:
            if not self.new_ok:
                return json.dumps({"ok": False})
            self.rows.append({"id": "new", "agent": "Claude Code", "state": self.new_state, "folder": FOLDER})
            return json.dumps({"ok": True, "agent": {"id": "new"}})
        if argv[:2] == ["harness", "close"]:
            if self.close_needs_now and "--now" not in argv:
                return "1 background command running; --now closes anyway"
            self.rows = [r for r in self.rows if r["id"] != argv[2]]
            return ""
        raise AssertionError(argv)

    def names(self):
        return [" ".join(c[:2]) for c in self.calls]


@pytest.fixture(autouse=True)
def folder_exists(monkeypatch):
    monkeypatch.setattr(waker.Path, "is_dir",
                        lambda self: True if str(self).endswith("haccp-master-x") else os.path.isdir(self))


def test_missing_master_folder_fails_without_starting(tmp_path, monkeypatch):
    monkeypatch.setattr(waker.Path, "is_dir",
                        lambda self: False if str(self).endswith("haccp-master-x") else os.path.isdir(self))
    fake = Fake(state=None)
    w = make(tmp_path, fake)
    arm(w)
    row = w.tick()
    assert row["event"] == "failed" and "no longer exists" in row["reason"]
    assert not any(c[:2] == ["harness", "new"] for c in fake.calls)
    assert (tmp_path / "needs_admin.jsonl").exists()


def make(tmp_path, fake, quota=None, now=NOW):
    return Waker(run=fake, sleep=lambda s: None, now=lambda: now,
                 quota=lambda: quota or {}, root=tmp_path,
                 trust=getattr(fake, "trusted", []).extend)


def arm(w, after=NOW - 1, mode="auto"):
    w.save(waker.request(harness_id="old", folder=FOLDER, checkpoint="/x/MASTER_RESUME.md",
                         after=after, reason="weekly quota 96%", mode=mode, model="opus", now=NOW - 7200))


def test_not_due_does_nothing(tmp_path):
    fake = Fake()
    w = make(tmp_path, fake)
    arm(w, after=NOW + 60)
    assert w.tick() is None and fake.calls == []


def test_manual_is_never_woken(tmp_path):
    fake = Fake()
    w = make(tmp_path, fake)
    arm(w, mode="manual")
    assert w.tick() is None and fake.calls == []


def test_spent_quota_postpones_to_reset(tmp_path):
    fake = Fake()
    w = make(tmp_path, fake, quota={"seven_day": {"used_percentage": 98, "resets_at": NOW + 3600}})
    arm(w)
    row = w.tick()
    assert row["event"] == "postponed" and w.load()["after"] == NOW + 3600 + 120
    assert fake.calls == []


def test_stale_reading_uses_stricter_limits(tmp_path):
    q = {"captured_at_epoch": NOW - 5 * 86400,
         "five_hour": {"used_percentage": 85, "resets_at": NOW + 600}}
    fake = Fake()
    w = make(tmp_path, fake, quota=q)
    arm(w)
    assert w.tick()["event"] == "postponed"
    assert fake.calls == []


def test_fresh_reading_below_limit_does_not_block(tmp_path):
    q = {"captured_at_epoch": NOW - 60, "five_hour": {"used_percentage": 85, "resets_at": NOW + 600}}
    w = make(tmp_path, Fake(), quota=q)
    arm(w)
    assert w.tick()["event"] == "done"


def test_freshest_source_wins(tmp_path):
    old, new = tmp_path / "wsl.json", tmp_path / "win.json"
    old.write_text(json.dumps({"captured_at_epoch": NOW - 86400 * 5,
                               "five_hour": {"used_percentage": 61}}), encoding="utf-8")
    new.write_text(json.dumps({"captured_at_epoch": NOW - 60,
                               "five_hour": {"used_percentage": 81}}), encoding="utf-8")
    q = waker.load_quota([old, tmp_path / "missing.json", new])
    assert q["five_hour"]["used_percentage"] == 81 and q["_source"] == str(new)


def test_quota_that_already_reset_does_not_block(tmp_path):
    fake = Fake()
    w = make(tmp_path, fake, quota={"five_hour": {"used_percentage": 100, "resets_at": NOW - 10}})
    arm(w)
    assert w.tick()["event"] == "done"


def test_recent_idle_master_is_poked_in_its_pane(tmp_path):
    fake = Fake(last=NOW - 600)
    w = make(tmp_path, fake)
    arm(w)
    row = w.tick()
    assert row["event"] == "done" and row["how"] == "poked"
    assert "MASTER_RESUME.md" in fake.pasted
    assert "harness new" not in fake.names()
    assert w.load()["status"] == "done"


def test_long_idle_master_gets_a_fresh_session_and_old_is_closed(tmp_path):
    fake = Fake(last=NOW - 4 * 86400)
    w = make(tmp_path, fake)
    arm(w)
    row = w.tick()
    assert row["how"] == "new session" and row["new_id"] == "new" and row["closed"] == "old"
    new = next(c for c in fake.calls if c[:2] == ["harness", "new"])
    assert FOLDER in new and "--model" in new and "opus" in new
    assert "MASTER_RESUME.md" in new[new.index("--task") + 1]
    assert ["harness", "close", "old"] in fake.calls
    assert fake.trusted == [FOLDER]  # trusted before `harness new`


def test_new_master_stuck_on_trust_screen_fails_once_and_keeps_old(tmp_path):
    fake = Fake(last=NOW - 4 * 86400, new_state="unknown",
                screen="Quick safety check: Is this a project you created or one you trust?\n"
                       " ❯ No, exit\n   Yes, I trust this folder\n")
    w = make(tmp_path, fake)
    arm(w)
    row = w.tick()
    assert row["event"] == "failed" and "trust" in row["reason"] and row["old_kept"] == "old"
    assert not any(c[:2] == ["harness", "close"] for c in fake.calls)
    assert w.load()["status"] == "failed"  # no retry: it would start a second session
    assert (tmp_path / "needs_admin.jsonl").exists()


def test_old_master_with_background_loop_is_closed_with_now(tmp_path):
    fake = Fake(last=NOW - 4 * 86400, close_needs_now=True)
    w = make(tmp_path, fake)
    arm(w)
    row = w.tick()
    assert row["closed"] == "old"
    assert ["harness", "close", "old", "--now"] in fake.calls


def test_dead_master_gets_a_fresh_session(tmp_path):
    fake = Fake(state=None)
    w = make(tmp_path, fake)
    arm(w)
    assert w.tick()["how"] == "new session"
    assert not any(c[:2] == ["harness", "close"] for c in fake.calls)


def test_master_without_unique_pane_gets_a_fresh_session(tmp_path):
    fake = Fake(last=NOW - 60, pane=False)
    w = make(tmp_path, fake)
    arm(w)
    assert w.tick()["how"] == "new session"


def test_working_master_is_left_alone(tmp_path):
    fake = Fake(state="working")
    w = make(tmp_path, fake)
    arm(w)
    assert w.tick()["how"] == "already working"
    assert not any(c[0] == "tmux" or c[:2] == ["harness", "new"] for c in fake.calls)


def test_poke_that_does_not_start_work_retries_then_fails(tmp_path):
    fake = Fake(last=NOW - 60, after_paste=None)
    w = make(tmp_path, fake)
    arm(w)
    assert w.tick()["event"] == "retry"
    assert w.load()["after"] == NOW + 300
    for _ in range(2):
        req = w.load()
        req["after"] = NOW - 1
        w.save(req)
        row = w.tick()
    assert row["event"] == "failed" and w.load()["status"] == "failed"
    assert (tmp_path / "needs_admin.jsonl").exists()
    assert w.tick() is None  # failed requests are not retried forever


def test_failed_harness_new_keeps_old_master(tmp_path):
    fake = Fake(last=NOW - 86400, new_ok=False)
    w = make(tmp_path, fake)
    arm(w)
    assert w.tick()["event"] == "retry"
    assert not any(c[:2] == ["harness", "close"] for c in fake.calls)


def test_harness_ps_failure_sends_nothing(tmp_path):
    w = make(tmp_path, lambda argv: "not json")
    arm(w)
    assert w.tick()["event"] == "error"
    assert w.load()["status"] == "pending"


@pytest.mark.parametrize("value,expected", [
    ("+90m", NOW + 5400), ("+2h", NOW + 7200), ("+30s", NOW + 30),
    ("2027-01-15T15:00:00Z", 1_800_025_200.0), ("1800000100", 1_800_000_100.0),
])
def test_parse_after(value, expected):
    assert waker.parse_after(value, NOW) == expected


def test_parse_after_quota():
    q = {"five_hour": {"used_percentage": 96, "resets_at": NOW + 100},
         "seven_day": {"used_percentage": 98, "resets_at": NOW + 900}}
    assert waker.parse_after("quota", NOW, q) == NOW + 900
    assert waker.parse_after("quota", NOW, {}) == NOW


def test_cli_resume_at_and_cancel(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from ruti.cli import main

    fake = Fake()
    monkeypatch.setattr(waker, "Waker", lambda: Waker(run=fake, sleep=lambda s: None, root=tmp_path,
                                                      trust=fake.trusted.extend))
    monkeypatch.setattr(waker, "load_quota", lambda: {})
    r = CliRunner().invoke(main, ["operator", "resume-at", "--after", "+1h", "--checkpoint", "cp.md",
                                  "--folder", FOLDER, "--reason", "test"])
    assert r.exit_code == 0, r.output
    req = json.loads((tmp_path / "resume.json").read_text(encoding="utf-8"))
    assert req["harness_id"] == "old" and req["status"] == "pending" and req["checkpoint"].endswith("cp.md")
    r = CliRunner().invoke(main, ["operator", "resume-at", "--cancel"])
    assert json.loads((tmp_path / "resume.json").read_text(encoding="utf-8"))["status"] == "cancelled"


def test_ysk_store_change_is_collected_between_ticks(tmp_path, monkeypatch):
    # Claude 2.1.330 keeps a card's text only while it is shown: look every few seconds
    import json as _json
    from ruti.operator import admin, waker as waker_mod

    store = tmp_path / "cc-plugin-you-should-know_builtin-1.json"
    store.write_text(_json.dumps({"sessions": []}))
    monkeypatch.setattr(admin, "ysk_stores", lambda home=None: [store])
    collected = []
    monkeypatch.setattr(admin, "collect_ysk", lambda feed, stores=None: collected.append(feed) or [{}])
    steps = []

    def fake_sleep(s):
        steps.append(s)
        if len(steps) == 2:  # a card appears during the second slice
            store.write_text(_json.dumps({"sessions": [{"id": "s", "view": {"line": "x", "shownAt": 1}}]}))
            import os
            st = store.stat()
            os.utime(store, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))

    w = waker_mod.Waker.__new__(waker_mod.Waker)
    w.sleep = fake_sleep
    w._dir = lambda: tmp_path
    w.log = lambda *a, **k: {}
    w._sleep_watching_ysk(20, step=5)
    assert steps == [5, 5, 5, 5] and len(collected) == 1


def fresh_req(**over):
    base = dict(harness_id="old", folder=FOLDER, checkpoint="/h.md", after=NOW - 1,
                reason="ruti flow hand-off", fresh=True, permission_mode="auto",
                name="Next (flow 2/5)", flow_session="s", flow_handoff="/h.md", now=NOW)
    base.update(over)
    return waker.request(**base)


def test_a_fresh_request_skips_the_poke_and_records_the_successor(tmp_path, monkeypatch):
    fake = Fake(last=NOW - 60)  # idle and recently active: an ordinary request would poke
    w = make(tmp_path, fake)
    modes.set_flow_state("s", {"handoff": "/h.md", "launched": True})
    writes = []
    monkeypatch.setattr(flow_harness, "write_pending", lambda *a, **k: writes.append(a))
    w.save(fresh_req())
    row = w.tick()
    assert row["event"] == "done" and row["how"] == "new session" and row["new_id"] == "new"
    assert not any(c[:2] == ["tmux", "load-buffer"] for c in fake.calls)
    new = next(c for c in fake.calls if c[:2] == ["harness", "new"])
    assert new[new.index("--name") + 1] == "Next (flow 2/5)"
    assert modes.flow_state("s")["successor"] == "new"
    assert len(writes) == 1 and writes[0][1] == FOLDER
    assert str(writes[0][0]).replace("\\", "/").endswith("h.md")


def test_a_fresh_request_waits_while_the_old_session_is_still_working(tmp_path):
    fake = Fake(state="working")
    w = make(tmp_path, fake)
    w.save(fresh_req())
    assert w.tick() is None
    assert not any(c[:2] == ["harness", "new"] for c in fake.calls)


def test_a_fresh_flow_request_that_fails_for_good_releases_the_old_session(tmp_path, monkeypatch):
    fake = Fake(state=None, new_ok=False)
    monkeypatch.setattr(flow_harness, "write_pending", lambda *a, **k: None)
    modes.set_flow_state("s", {"handoff": "/h.md", "launched": True})
    w = Waker(run=fake, sleep=lambda s: None, now=lambda: NOW, quota=lambda: {},
              root=tmp_path, max_attempts=1, trust=fake.trusted.extend)
    w.save(fresh_req())
    row = w.tick()
    assert row["event"] == "failed"
    assert modes.flow_state("s")["launched"] is False
    assert modes.flow_state("s")["handoff"] is None


def test_a_fresh_flow_request_whose_start_times_out_gives_up_at_once(tmp_path, monkeypatch):
    import subprocess

    fake = Fake(state=None)

    def run(argv, *a, **k):
        if argv[:2] == ["harness", "new"]:
            raise subprocess.TimeoutExpired(argv, 60)
        return fake(argv, *a, **k)

    pending = tmp_path / "pending.json"
    monkeypatch.setattr(flow_harness, "write_pending", lambda *a, **k: pending.write_text("{}"))
    monkeypatch.setattr(flow_harness, "pending_path", lambda cwd: pending)
    modes.set_flow_state("s", {"handoff": "/h.md", "launched": True})
    w = Waker(run=run, sleep=lambda s: None, now=lambda: NOW, quota=lambda: {},
              root=tmp_path, trust=fake.trusted.extend)  # default max_attempts: no retry anyway
    w.save(fresh_req())
    row = w.tick()
    assert row["event"] == "failed" and "TimeoutExpired" in row["output"]
    assert w.load()["status"] == "failed"
    assert modes.flow_state("s")["launched"] is False
    assert not pending.exists()
    assert "failed" in (tmp_path / "needs_admin.jsonl").read_text(encoding="utf-8")
