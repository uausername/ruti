"""Flow continuation through Harness (WSL + tmux) -- Administrator's request, 2026-12-04."""

from __future__ import annotations

import json

import pytest

from ruti import flow, flow_harness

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


def test_start_spawns_a_detached_helper_without_session_credentials(tmp_path):
    calls = []
    env = {"TMUX_PANE": "%7", "HARNESS_NATIVE_LAUNCH_TOKEN": "t", "CLAUDE_CODE_SESSION_ID": "s",
           "CLAUDECODE": "1", "PATH": "/bin"}
    import subprocess as sp
    ps = json.dumps({"harnesses": [{"id": "old", "self": True}, {"id": "admin", "self": False}]})
    argv = flow_harness.start(tmp_path / "h.md", CWD, "auto", seat_args=["--model", "opus", "--effort", "high"],
                              name="Next step (flow 2/5)", env=env, spawn=lambda a, **k: calls.append((a, k)),
                              run=lambda a, **k: sp.CompletedProcess(a, 0, ps, ""))
    a, k = calls[0]
    assert a == argv and a[1:4] == ["-m", "ruti.flow_harness", "run"]
    assert a[a.index("--old") + 1] == "old" and a[a.index("--mode") + 1] == "auto"
    assert a[a.index("--model") + 1] == "opus" and "--effort" not in a
    assert k["start_new_session"] and set(k["env"]) == {"TMUX_PANE", "PATH"}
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


def test_helper_starts_the_continuation_then_closes_the_old_master(state):
    fake = FakeHarness()
    out = helper(fake).go("/h.md", CWD, "old", "auto", "opus", "Next (flow 2/5)")
    assert out["event"] == "done" and out["closed"] == "old" and out["new_id"] == "new"
    new = next(c for c in fake.calls if c[:2] == ["harness", "new"])
    assert new[2:4] == ["claude", CWD] and new[new.index("--mode") + 1] == "auto"
    assert "/h.md" in new[new.index("--task") + 1]
    # closed only after the new one is listed
    assert fake.calls.index(new) < next(i for i, c in enumerate(fake.calls) if c[:2] == ["harness", "close"])


def test_a_failed_start_goes_to_needs_admin_and_closes_nothing(state):
    fake = FakeHarness(new_ok=False)
    assert helper(fake).go("/h.md", CWD, "old")["event"] == "needs_admin"
    assert not any(c[:2] == ["harness", "close"] for c in fake.calls)
    assert (state / "operator" / "needs_admin.jsonl").exists()


def test_an_old_master_that_will_not_close_goes_to_needs_admin(state):
    fake = FakeHarness(closes=False)
    out = helper(fake).go("/h.md", CWD, "old")
    assert out["event"] == "needs_admin" and out["old_id"] == "old"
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
