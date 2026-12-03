"""Answer Codex's own approval requests from a `PermissionRequest` hook (Codex 0.171+).

The screen approver (`approver.py`) reads the command off a tmux pane, where the TUI's
wrap and a real newline look the same, so a wrapped long command had to go to a
person (2026-12-03). Codex hands this hook the exact command instead: newlines are
real, nothing is cut, and no key is pressed. The rules are the approver's own:

* the session's cwd is a Codex worker worktree (`.../worktrees/codex-*`);
* `harness ps` lists a Codex harness in that folder and a live master;
* `policy.decide` allows the exact command.

Then the answer is "allow" for this one request. Anything else gets no answer, so
Codex shows its usual prompt and the screen approver files it in `needs_admin`; the
hook itself only notes `hook_declined` in `approver.jsonl`.
Every failure answers nothing.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from pathlib import Path

from . import policy
from .approver import Approver

EVENT = "PermissionRequest"
# Not "needs_admin": a request the hook does not allow still shows Codex's prompt, and the
# screen approver queues that prompt itself -- the hook queuing it too doubled every entry
# (live test 2026-12-03). The hook's line in approver.jsonl keeps the exact command.
DECLINED = "hook_declined"
SHELL_TOOLS = ("exec_command", "shell", "shell_command", "local_shell", "Bash", "unified_exec")
MAX_INPUT = 1024 * 1024


def command_of(tool_name: str, tool_input) -> str | None:
    """The shell text of a command request, or None when the request is not one."""
    if tool_name not in SHELL_TOOLS or not isinstance(tool_input, dict):
        return None
    value = tool_input.get("cmd", tool_input.get("command"))
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        if len(value) == 3 and value[0] in ("bash", "sh", "/bin/bash", "/bin/sh") and value[1] in ("-c", "-lc"):
            return value[2]
        return shlex.join(value)
    return None


def allow() -> dict:
    return {"hookSpecificOutput": {"hookEventName": EVENT, "decision": {"behavior": "allow"}}}


def handle(payload, approver: Approver | None = None) -> dict | None:
    if not isinstance(payload, dict) or payload.get("hook_event_name") != EVENT:
        return None
    approver = approver or Approver()
    cwd = str(payload.get("cwd") or "")
    worktree = approver.worktree_of(cwd)
    if not worktree:
        return None  # not a worker: nothing to say about it
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")
    command = command_of(tool_name, tool_input)
    where = {"source": "hook", "worktree": worktree, "session": str(payload.get("session_id") or "")[:64]}
    if command is None:
        keys = sorted(tool_input) if isinstance(tool_input, dict) else type(tool_input).__name__
        approver.log(DECLINED, reason=f"approval request of an unknown shape: {tool_name} {keys}", **where)
        return None
    folders = approver.harness_folders()
    if folders is None:
        approver.log(DECLINED, reason="no live master harness or `harness ps` failed",
                     command=command[-400:], **where)
        return None
    root = re.sub(r"/app/?$", "", cwd.rstrip("/"))
    if root not in folders:
        approver.log(DECLINED, reason="session folder is not a Codex harness in `harness ps`",
                     command=command[-400:], **where)
        return None
    decision = policy.decide(command, worktree, approver.layout)
    if not decision.allowed:
        approver.log(DECLINED, reason=decision.reason, command=command[-400:], **where)
        return None
    approver.log("approved", command=command[-400:], **where)
    return allow()


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            return 0
        result = handle(json.loads(raw or b"{}"))
    except Exception:  # noqa: BLE001 -- a hook that fails must answer nothing
        return 0
    if result:
        print(json.dumps(result))
    return 0


# -- installing the hook -----------------------------------------------------------------
LABEL = "Ruti operator: approve allowlisted commands of Codex workers"


def hook_command(python: str | None = None) -> str:
    return shlex.join([python or sys.executable, "-I", "-X", "utf8", "-m", "ruti.operator.permission"])


def install_hook(path: Path | None = None, command: str | None = None) -> dict:
    """Add the hook to the user's ~/.codex/hooks.json (a person trusts it once in /hooks)."""
    from .guard import codex_hooks_path
    import time

    path = path or codex_hooks_path()
    command = command or hook_command()
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    data = json.loads(before) if before.strip() else {}
    groups = data.setdefault("hooks", {}).setdefault(EVENT, [])
    if any(h.get("command") == command for g in groups for h in g.get("hooks", [])):
        return {"path": str(path), "changed": False, "backup": None}
    groups.append({"hooks": [{"type": "command", "command": command, "timeout": 20, "statusMessage": LABEL}]})
    backup = None
    if before:
        backup = path.with_name(path.name + ".backup-" + time.strftime("%Y%m%dT%H%M%S"))
        backup.write_text(before, encoding="utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"path": str(path), "changed": True, "backup": str(backup) if backup else None}


if __name__ == "__main__":
    raise SystemExit(main())
