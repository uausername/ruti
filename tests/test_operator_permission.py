"""Codex PermissionRequest hook: the exact command, the approver's rules, no screen."""

from __future__ import annotations

import json

import pytest

from ruti.operator import permission
from ruti.operator.approver import Approver

ROOT = "/mnt/c/mycode/haccp/.ruti/harness-local-20261109/worktrees/codex-dco"
LIVE = {"harnesses": [{"agent": "Claude Code", "state": "idle", "folder": "/x/master"},
                      {"agent": "Codex", "state": "working", "folder": ROOT}]}
NL = chr(10)


def make(tmp_path, harness=LIVE):
    def run(argv):
        if argv[:2] == ["harness", "ps"]:
            if harness is None:
                raise OSError("no harness")
            return json.dumps(harness)
        raise AssertionError(argv)  # never tmux: nothing is read off a screen or typed
    return Approver(run=run, sleep=lambda s: None, log_dir=tmp_path)


def request(command, cwd=ROOT, tool="exec_command", key="cmd"):
    return {"hook_event_name": "PermissionRequest", "cwd": cwd, "session_id": "s1",
            "tool_name": tool, "tool_input": {key: command}}


def events(tmp_path, name="approver.jsonl"):
    p = tmp_path / name
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


# long commands the pane wrapped -- refused on the screen since 2026-12-03 -- pass here,
# because the hook sees them on one line
LONG = [
    "export PATH=/home/dima/actions-runner/_work/_tool/flutter/stable-3.41.9-x64/flutter/bin:$PATH",
    "cp /tmp/codex-dco-review-01a1c5d0/REVIEW.md /mnt/c/mycode/haccp/.ruti/harness-local-20261109/codex-runs/dco/REVIEW.md",
    "PGHOST=localhost PGPORT=55432 PGUSER=postgres PGPASSWORD=postgres PGDATABASE=codex_dco psql -X -Atc "
    "'SELECT current_database(), version();'",
    "git --no-optional-locks rev-parse HEAD" + NL + "git --no-optional-locks status --short --branch",
]


@pytest.mark.parametrize("command", LONG)
def test_allowlisted_exact_commands_are_allowed(tmp_path, command):
    out = permission.handle(request(command), make(tmp_path))
    assert out == {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                          "decision": {"behavior": "allow"}}}
    assert events(tmp_path)[-1]["event"] == "approved"
    assert events(tmp_path)[-1]["source"] == "hook"


@pytest.mark.parametrize("command", [
    "cat /tmp/codex-dco-a" + NL + "rm -rf /home/dima",
    "docker run --rm --network none postgres:16 true" + NL + "rm -rf /home/dima",
    "git push origin main",
    "rm -rf /",
])
def test_anything_else_gets_no_answer_and_is_left_to_the_prompt(tmp_path, command):
    assert permission.handle(request(command), make(tmp_path)) is None
    assert events(tmp_path)[-1]["event"] == "hook_declined"
    assert events(tmp_path)[-1]["command"] == command
    # the prompt Codex then shows is queued by the screen approver, not a second time here
    assert events(tmp_path, "needs_admin.jsonl") == []


def test_argv_form_is_read_as_shell_text(tmp_path):
    req = request(["bash", "-lc", "git --no-optional-locks status --short"], key="command")
    assert permission.handle(req, make(tmp_path)) is not None
    assert permission.command_of("exec_command", {"command": ["git", "status", "x y"]}) == "git status 'x y'"


def test_no_master_no_answer(tmp_path):
    harness = {"harnesses": [{"agent": "Codex", "state": "working", "folder": ROOT}]}
    assert permission.handle(request("git status --short"), make(tmp_path, harness)) is None
    assert permission.handle(request("git status --short"), make(tmp_path, None)) is None


def test_folder_not_a_listed_harness_no_answer(tmp_path):
    other = ROOT.replace("codex-dco", "codex-oxp")
    assert permission.handle(request("git status --short", cwd=other), make(tmp_path)) is None


def test_other_folders_and_events_are_ignored_silently(tmp_path):
    assert permission.handle(request("git status", cwd="/mnt/c/mycode/haccp"), make(tmp_path)) is None
    assert permission.handle({**request("git status"), "hook_event_name": "PreToolUse"}, make(tmp_path)) is None
    assert permission.handle("junk", make(tmp_path)) is None
    assert events(tmp_path) == []


def test_unknown_request_shape_is_noted(tmp_path):
    req = {**request("x"), "tool_name": "apply_patch", "tool_input": {"patch": "..."}}
    assert permission.handle(req, make(tmp_path)) is None
    assert "unknown shape" in events(tmp_path)[-1]["reason"]


def test_install_hook_adds_once_and_keeps_others(tmp_path):
    hooks = tmp_path / "hooks.json"
    hooks.write_text(json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "g"}]}]}}))
    first = permission.install_hook(hooks, command="py -m ruti.operator.permission")
    again = permission.install_hook(hooks, command="py -m ruti.operator.permission")
    data = json.loads(hooks.read_text())
    assert first["changed"] and not again["changed"] and first["backup"]
    assert data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "g"
    assert data["hooks"]["PermissionRequest"][0]["hooks"][0]["command"] == "py -m ruti.operator.permission"
