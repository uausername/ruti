"""Flow continuation through Harness (WSL + tmux) -- Administrator's request, 2026-12-04."""

from __future__ import annotations

import json
import subprocess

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


def test_start_files_a_fresh_waker_request_started_by_the_person(tmp_path):
    saved = []
    ps = json.dumps({"harnesses": [
        {"id": "self-id", "self": True, "agent": "Claude Code", "state": "working", "folder": CWD},
        {"id": "other", "self": False, "agent": "Claude Code", "state": "idle", "folder": CWD},
    ]})

    def run(argv, **kwargs):
        assert argv == ["harness", "ps", "--json"]
        return subprocess.CompletedProcess(argv, 0, ps, "")

    req = flow_harness.start(tmp_path / "h.md", CWD, "auto",
                             seat_args=["--model", "opus", "--effort", "high"],
                             name="Next step (flow 2/5)", session_id="sess-old",
                             env={"TMUX_PANE": "%7"}, run=run, save=saved.append)
    assert saved == [req]  # the injected saver, not a real Waker file
    assert req["harness_id"] == "self-id"
    assert req["folder"] == CWD.rstrip("/")
    assert req["checkpoint"] == req["flow_handoff"] == str(tmp_path / "h.md")
    assert req["fresh"] is True and req["mode"] == "auto"
    assert req["permission_mode"] == "auto"
    assert req["model"] == "opus"
    assert req["flow_session"] == "sess-old"
    assert req["name"] == "Next step (flow 2/5)" and req["reason"] == "ruti flow hand-off"


def test_start_falls_back_to_the_single_claude_in_the_folder(tmp_path):
    saved = []
    ps = json.dumps({"harnesses": [
        {"id": "only", "agent": "Claude Code", "state": "idle", "folder": CWD},
        {"id": "codex", "agent": "Codex", "state": "idle", "folder": CWD},
    ]})

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, ps, "")

    req = flow_harness.start(tmp_path / "h.md", CWD, "plan", run=run, save=saved.append)
    assert req["harness_id"] == "only"
    assert req["permission_mode"] == "plan"
    assert saved == [req]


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
    assert flow_harness.old_of(rows, "", CWD + "/")["id"] == "a"
    assert flow_harness.old_of(rows + [dict(rows[0], id="c")], "", CWD) is None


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
