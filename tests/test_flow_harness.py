"""Flow continuation through Harness (WSL + tmux) -- Administrator's request, 2026-12-04."""

from __future__ import annotations

import json

import pytest

from ruti import flow, flow_harness, modes

CWD = "/mnt/c/mycode/haccp/.ruti/harness-local-20261109/worktrees/haccp-master-20261116"


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setattr(flow_harness, "STATE_ROOT", tmp_path)
    return tmp_path


def test_under_harness_needs_tmux_a_harness_marker_and_the_command(monkeypatch):
    monkeypatch.setattr(flow_harness.sys, "platform", "linux")
    monkeypatch.setattr(flow_harness.shutil, "which", lambda n: "/usr/bin/harness")
    env = {"TMUX_PANE": "%3", "HARNESS_NATIVE_LAUNCH_TOKEN": "x"}
    assert flow_harness.under_harness(env)
    assert not flow_harness.under_harness({"TMUX_PANE": "%3"})
    assert not flow_harness.under_harness({"HARNESS_NATIVE_LAUNCH_TOKEN": "x"})
    monkeypatch.setattr(flow_harness.shutil, "which", lambda n: None)
    assert not flow_harness.under_harness(env)
    monkeypatch.setattr(flow_harness.sys, "platform", "win32")
    assert not flow_harness.under_harness(env)


def test_pending_is_claimed_once_and_expires(tmp_path):
    flow_harness.write_pending(tmp_path / "h.md", CWD, now=1000)
    assert flow_harness.claim_pending(CWD + "/", now=1010) == str(tmp_path / "h.md")
    assert flow_harness.claim_pending(CWD, now=1010) is None
    flow_harness.write_pending(tmp_path / "h.md", CWD, now=1000)
    assert flow_harness.claim_pending(CWD, now=1000 + flow_harness.PENDING_TTL + 1) is None


def test_start_spawns_a_detached_helper_that_harness_sees_as_the_person(tmp_path):
    calls = []
    env = {"TMUX_PANE": "%7", "TMUX": "/tmp/tmux-1000/default,1,0", "HARNESS_NATIVE_LAUNCH_TOKEN": "t",
           "CLAUDE_CODE_SESSION_ID": "s", "CLAUDECODE": "1", "PATH": "/bin"}
    import subprocess as sp
    ps = json.dumps({"harnesses": [{"id": "old", "self": True}, {"id": "admin", "self": False}]})
    argv = flow_harness.start(tmp_path / "h.md", CWD, "auto", seat_args=["--model", "opus", "--effort", "high"],
                              name="Next step (flow 2/5)", session_id="sess-old", env=env, spawn=lambda a, **k: calls.append((a, k)),
                              run=lambda a, **k: sp.CompletedProcess(a, 0, ps, ""))
    a, k = calls[0]
    assert a == argv and a[1:4] == ["-m", "ruti.flow_harness", "run"]
    assert a[a.index("--old") + 1] == "old" and a[a.index("--mode") + 1] == "auto"
    assert a[a.index("--model") + 1] == "opus" and "--effort" not in a
    assert a[a.index("--session") + 1] == "sess-old"
    # Harness knows its caller by the pane: with it the helper was the old master itself,
    # its continuation could not start Codex (DEPTH) and its close was refused (2026-12-04).
    assert k["start_new_session"] and set(k["env"]) == {"PATH"}
    assert flow_harness.claim_pending(CWD) == str(tmp_path / "h.md")


class FakeHarness:
    def __init__(self, old_states=("working", "idle"), new_ok=True, closes=True):
        self.old_states = list(old_states)
        self.new_ok, self.closes = new_ok, closes
        self.listed_new = False
        self.old_open = True
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        if argv[:2] == ["harness", "ps"]:
            rows = []
            if self.old_open:
                state = self.old_states.pop(0) if len(self.old_states) > 1 else self.old_states[0]
                rows.append({"id": "old", "agent": "Claude Code", "state": state, "folder": CWD})
            if self.listed_new:
                rows.append({"id": "new", "agent": "Claude Code", "state": "working", "folder": CWD})
            return json.dumps({"harnesses": rows})
        if argv[:2] == ["harness", "new"]:
            if not self.new_ok:
                return json.dumps({"ok": False, "error": "x"})
            self.listed_new = True
            return json.dumps({"ok": True, "agent": {"id": "new"}})
        if argv[:2] == ["harness", "close"]:
            if self.closes:
                self.old_open = False
            return "{}"
        raise AssertionError(argv)


def helper(fake):
    return flow_harness.Helper(run=fake, sleep=lambda s: None, trust=lambda f: None)


def handed_off(session="sess-old"):
    modes.set_flow_state(session, {"hop": 1, "handoff": "/h.md", "launched": True})
    return session


def test_helper_starts_the_continuation_then_closes_the_old_master(state):
    fake = FakeHarness()
    out = helper(fake).go("/h.md", CWD, "old", "auto", "opus", "Next (flow 2/5)", handed_off())
    assert modes.flow_state("sess-old")["successor"] == "new"
    assert modes.flow_state("sess-old")["launched"]
    assert out["event"] == "done" and out["closed"] == "old" and out["new_id"] == "new"
    new = next(c for c in fake.calls if c[:2] == ["harness", "new"])
    assert new[2:4] == ["claude", CWD] and new[new.index("--mode") + 1] == "auto"
    assert "/h.md" in new[new.index("--task") + 1]
    # closed only after the new one is listed
    assert fake.calls.index(new) < next(i for i, c in enumerate(fake.calls) if c[:2] == ["harness", "close"])


def test_a_failed_start_goes_to_needs_admin_closes_nothing_and_releases_the_old_one(state):
    fake = FakeHarness(new_ok=False)
    assert helper(fake).go("/h.md", CWD, "old", session=handed_off())["event"] == "needs_admin"
    st = modes.flow_state("sess-old")
    assert not st["launched"] and st["handoff"] is None and st["hop"] == 1
    assert not any(c[:2] == ["harness", "close"] for c in fake.calls)
    assert (state / "operator" / "needs_admin.jsonl").exists()


def test_an_old_master_that_will_not_close_goes_to_needs_admin(state):
    fake = FakeHarness(closes=False)
    out = helper(fake).go("/h.md", CWD, "old", session=handed_off())
    assert out["event"] == "needs_admin" and out["old_id"] == "old"
    # the continuation has the work: the old one stays handed off
    assert modes.flow_state("sess-old")["launched"]
    assert ["harness", "close", "old", "--now"] in fake.calls


def test_session_start_takes_the_pending_handoff_without_the_env(tmp_path, monkeypatch):
    handoff = tmp_path / "h.md"
    handoff.write_text("Title words here\nGoal: x", encoding="utf-8")
    handoff.with_suffix(".json").write_text(json.dumps({"hop": 2, "modes": {}}), encoding="utf-8")
    flow_harness.write_pending(handoff, CWD)
    seen = {}
    monkeypatch.setattr(flow.modes, "apply", lambda s, m: seen.setdefault("applied", s))
    monkeypatch.setattr(flow.modes, "set_flow_state", lambda s, st: seen.setdefault("state", st))
    out = flow.session_start({"source": "startup", "session_id": "n1", "cwd": CWD}, env={})
    assert out and "hop 2" in out[0] and seen["applied"] == "n1"
    assert flow.session_start({"source": "startup", "session_id": "n2", "cwd": CWD}, env={}) is None


def test_without_the_hooks_id_the_old_one_is_the_single_claude_in_the_folder():
    rows = [{"id": "a", "agent": "Claude Code", "state": "idle", "folder": CWD},
            {"id": "b", "agent": "Codex", "state": "idle", "folder": CWD}]
    assert flow_harness.Helper.old_of(rows, "", CWD + "/")["id"] == "a"
    assert flow_harness.Helper.old_of(rows + [dict(rows[0], id="c")], "", CWD) is None


def ps(*rows):
    import subprocess as sp
    return lambda a, **k: sp.CompletedProcess(a, 0, json.dumps({"harnesses": list(rows)}), "")


HARNESS_ENV = {"TMUX_PANE": "%0", "HARNESS_NATIVE_LAUNCH_TOKEN": "t"}


@pytest.fixture
def in_harness(monkeypatch):
    monkeypatch.setattr(flow_harness.sys, "platform", "linux")
    monkeypatch.setattr(flow_harness.shutil, "which", lambda n: "/usr/bin/harness")


def test_resumed_after_a_continuation_that_stopped_is_released(in_harness):
    modes.set_flow_state("s", {"hop": 1, "handoff": "/h.md", "launched": True, "successor": "new"})
    out = flow_harness.on_resume("s", CWD, env=HARNESS_ENV,
                                 run=ps({"id": "new", "agent": "Claude Code", "state": "stopped", "folder": CWD}))
    assert out and "released" in out[0] and "/h.md" in out[1]
    assert not modes.flow_state("s")["launched"] and modes.flow_state("s")["handoff"] is None


def test_resumed_while_the_continuation_works_stays_handed_off(in_harness):
    modes.set_flow_state("s", {"hop": 1, "handoff": "/h.md", "launched": True, "successor": "new"})
    run = ps({"id": "new", "agent": "Claude Code", "state": "working", "folder": CWD})
    assert flow_harness.on_resume("s", CWD, env=HARNESS_ENV, run=run) is None
    assert modes.flow_state("s")["launched"]


def test_resumed_without_a_recorded_successor_looks_for_another_claude_in_the_folder(in_harness):
    me = {"id": "me", "self": True, "agent": "Claude Code", "state": "idle", "folder": CWD}
    other = {"id": "o", "agent": "Claude Code", "state": "idle", "folder": CWD}
    modes.set_flow_state("s", {"handoff": "/h.md", "launched": True})
    assert flow_harness.on_resume("s", CWD, env=HARNESS_ENV, run=ps(me, other)) is None
    assert flow_harness.on_resume("s", CWD, env=HARNESS_ENV, run=ps(me)) is not None
    assert not modes.flow_state("s")["launched"]


def test_resume_outside_harness_or_not_handed_off_changes_nothing(in_harness):
    modes.set_flow_state("s", {"handoff": "/h.md", "launched": True})
    assert flow_harness.on_resume("s", CWD, env={}, run=ps()) is None
    assert modes.flow_state("s")["launched"]
    modes.set_flow_state("t", {"hop": 2})
    assert flow_harness.on_resume("t", CWD, env=HARNESS_ENV, run=ps()) is None


def test_session_start_on_resume_goes_to_on_resume(monkeypatch):
    seen = []
    monkeypatch.setattr(flow_harness, "on_resume", lambda s, c: seen.append((s, c)) or ("a", "b"))
    assert flow.session_start({"source": "resume", "session_id": "s", "cwd": CWD}, env={}) == ("a", "b")
    assert seen == [("s", CWD)]
