"""Strict delegation mode: `ruti route` made binding for code edits."""

from __future__ import annotations

import json
import time

import pytest
from click.testing import CliRunner

from ruti import cli, ledger, modes, strict
from ruti.hooks import wait_gate

S = "session-strict"


@pytest.fixture
def write():
    clock = [time.time() - 3600]

    def append(event: str, session: str = S, **fields):
        clock[0] += 1
        entry = {"at": clock[0], "event": event, "session": session, **fields}
        with ledger.LEDGER.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        return entry

    return append


def _edit(path="app/lib/x.dart", lines=1, event="PreToolUse", tool="Edit"):
    text = "\n".join(["x"] * lines)
    key = "content" if tool == "Write" else "new_string"
    return {"session_id": S, "hook_event_name": event, "tool_name": tool,
            "tool_input": {"file_path": path, key: text}}


def _denied(result):
    return bool(result) and result["hookSpecificOutput"].get("permissionDecision") == "deny"


@pytest.fixture
def on():
    modes.set_strict(S, True)


def test_off_by_default_changes_nothing(write):
    write("route", recommended="ruti-router/free")
    assert modes.current(S)["strict"] is False
    assert wait_gate.handle(_edit()) is None


def test_unfollowed_ranking_refuses_code_edits(write, on):
    write("route", recommended="ruti-router/free")
    result = wait_gate.handle(_edit())
    assert _denied(result)
    assert "ruti decline" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_delegation_or_decline_lifts_it(write, on):
    write("route", recommended="ruti-router/free")
    write("delegation", model="ruti-router/free", ok=True)
    assert wait_gate.handle(_edit()) is None
    write("route", recommended="ruti-router/free")
    assert _denied(wait_gate.handle(_edit()))
    write("decline", reason="security work stays in session")
    assert wait_gate.handle(_edit()) is None
    assert ledger.last_route(S)["outcome"] == "declined"


def test_in_session_ranking_is_not_a_violation(write, on):
    write("route", recommended="claude:self")
    assert wait_gate.handle(_edit(lines=100)) is None


def test_docs_config_and_claude_files_never_count(write, on):
    write("route", recommended="ruti-router/free")
    for path in ("docs/a.md", "docs/tasks/x.yaml", ".claude/settings.json",
                 "/home/u/.claude/projects/m/memory/x.py", "notebook.html"):
        assert wait_gate.handle(_edit(path=path, lines=500)) is None, path


def test_no_ranking_allows_a_small_edit_then_refuses(on):
    assert wait_gate.handle(_edit(lines=30)) is None
    wait_gate.handle(_edit(lines=30, event="PostToolUse"))
    result = wait_gate.handle(_edit(lines=15))
    assert _denied(result)
    assert "ruti route" in result["hookSpecificOutput"]["permissionDecisionReason"]


def test_a_ranking_resets_the_count_and_raises_the_limit(write, on):
    wait_gate.handle(_edit(lines=39, event="PostToolUse"))
    write("route", recommended="claude:self")
    assert wait_gate.handle(_edit(lines=300)) is None
    wait_gate.handle(_edit(lines=300, event="PostToolUse"))
    assert _denied(wait_gate.handle(_edit(lines=150)))


def test_write_counts_its_content(on):
    assert _denied(wait_gate.handle(_edit(tool="Write", lines=41)))


def test_hook_fails_open_on_a_bad_payload(on, monkeypatch):
    monkeypatch.setattr(strict, "pre_tool_use", lambda *a: 1 / 0)
    import io, sys
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(_edit())))
    assert wait_gate.main() == 0


def test_decline_command_needs_a_reason_and_records_it(write, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", S)
    write("route", recommended="ruti-router/free")
    runner = CliRunner()
    assert runner.invoke(cli.main, ["decline", "no"]).exit_code == 2
    out = runner.invoke(cli.main, ["decline", "RLS change stays here", "--json"])
    assert out.exit_code == 0, out.output
    assert ledger.last_route(S)["outcome"] == "declined"
    compliance = ledger.route_compliance(ledger.read_events())
    assert compliance["declined"] == 1 and compliance["ignored"] == 0


def test_mode_strict_can_target_another_session():
    out = CliRunner().invoke(cli.main, ["mode", "strict", "on", "--session", "other"])
    assert out.exit_code == 0, out.output
    assert modes.current("other")["strict"] is True
