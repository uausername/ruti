"""Strict delegation mode: the PreToolUse gate that makes `ruti route` binding.

The prompt hook already reminds a session that a ranking named a delegate and nothing
was delegated -- and a reminder is something a model can read and carry on past. With
`ruti mode strict on` the reminder becomes a refusal, for code edits only:

* a ranking named a delegate and nothing was delegated, still running or declined
  since: Write/Edit is refused until the session runs the delegation, or records why it
  keeps the work with `ruti decline "<why>"` (kept in the ledger, shown by `ruti report`);
* more than `NO_ROUTE_LINES` lines of code written with no ranking in the session, or
  more than `PER_ROUTE_LINES` since the last ranking, decline or delegation: refused
  until `ruti route` is asked about the work. That is the global rule's own size test
  (~40 lines), applied by a machine instead of by memory.

Docs, task files, config and anything under `.claude/` do not count: the rule is about
implementation work. Bash writes are not inspected -- the gate is a guard rail against
drifting past the rule, not a sandbox. Like every ruti hook it fails open.
"""

from __future__ import annotations

from pathlib import PurePath
from typing import Any

NO_ROUTE_LINES = 40
PER_ROUTE_LINES = 400
EDIT_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
# Not implementation work: prose, task graphs, config, data.
EXEMPT_SUFFIXES = (".md", ".markdown", ".txt", ".html", ".htm", ".yaml", ".yml", ".json",
                   ".jsonl", ".toml", ".ini", ".cfg", ".csv", ".lock", ".svg", ".rst")
_ANCHORS = ("route", "decline", "delegation")


def _path(payload: dict[str, Any]) -> str:
    tool_input = payload.get("tool_input") or {}
    return str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")


def counts(payload: dict[str, Any]) -> bool:
    """Whether this tool call is a code edit the gate looks at."""
    if payload.get("tool_name") not in EDIT_TOOLS:
        return False
    path = _path(payload).replace("\\", "/")
    if not path:
        return False
    if "/.claude/" in f"/{path}" or PurePath(path).suffix.lower() in EXEMPT_SUFFIXES:
        return False
    return True


def lines_of(payload: dict[str, Any]) -> int:
    """Lines this call writes: the new text, not the file's size."""
    tool_input = payload.get("tool_input") or {}
    tool = payload.get("tool_name")
    if tool == "Write":
        text = str(tool_input.get("content") or "")
    elif tool == "Edit":
        text = str(tool_input.get("new_string") or "")
    elif tool == "MultiEdit":
        text = "\n".join(str(e.get("new_string") or "") for e in tool_input.get("edits") or []
                         if isinstance(e, dict))
    else:
        text = str(tool_input.get("new_source") or "")
    return text.count("\n") + 1 if text else 0


def _anchor(session_id: str) -> tuple[float | None, bool]:
    """(time of the latest route/decline/delegation in the session, any route at all)."""
    from . import ledger

    latest, routed = None, False
    for entry in ledger._session_tail(session_id):
        if entry.get("event") in _ANCHORS:
            latest = entry.get("at")
            routed = True
    return latest, routed


def _state(session_id: str, anchor: float | None) -> dict[str, Any]:
    from . import modes

    state = modes.strict_state(session_id)
    if state.get("anchor") != anchor or "anchor" not in state:
        return {"anchor": anchor, "lines": 0}
    return {"anchor": anchor, "lines": int(state.get("lines") or 0)}


def _deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def pre_tool_use(session_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    if not counts(payload):
        return None
    from . import ledger

    outstanding = ledger.unfollowed_route(session_id)
    if outstanding:
        alias = (outstanding.get("recommended") or "?").split("/")[-1]
        return _deny(
            f"ruti strict mode: the last `ruti route` recommended {alias} and nothing has "
            "been delegated since. Delegate it with the command route printed "
            f"(`ruti delegate --model {alias} --dir <path> --task \"<complete brief>\" --json`), "
            "or, if this work must stay in this session, record why: "
            "`ruti decline \"<reason>\"` -- then edit again.")

    anchor, routed = _anchor(session_id)
    state = _state(session_id, anchor)
    limit = PER_ROUTE_LINES if routed else NO_ROUTE_LINES
    adding = lines_of(payload)
    if state["lines"] + adding > limit:
        since = "since the last ranking" if routed else "with no ranking in this session"
        return _deny(
            f"ruti strict mode: {state['lines'] + adding} lines of code {since} (limit "
            f"{limit}). Rank this work first: `ruti route --kind <kind> --files N --loc N "
            "--json`, then delegate what it recommends -- or `ruti decline \"<reason>\"` "
            "to keep it here. Then edit again.")
    return None


def post_tool_use(session_id: str, payload: dict[str, Any]) -> None:
    """Count what a code edit actually wrote."""
    if not counts(payload):
        return
    from . import modes

    anchor, _ = _anchor(session_id)
    state = _state(session_id, anchor)
    state["lines"] += lines_of(payload)
    modes.set_strict_state(session_id, state)
