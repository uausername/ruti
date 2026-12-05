"""Hand a flow continuation to the operator waker when the session runs under Harness.

`flow.launch` opens a Windows Terminal window, which does not exist in WSL, and a session
started that way would sit outside Harness: `harness ps` would not list it, so the operator
approver (needs a live master), `ruti operator tell-master` and the waker would not see it.

Under Harness (WSL + tmux) the Stop hook therefore files a *fresh* request for the operator
waker (`ruti.operator.waker`), a systemd user service that runs as the person, outside any
agent's process tree. The waker writes the pending record, runs `harness new claude`, waits
until the new master works, closes the old one, records the successor, or releases the old
session if the start failed.

Why not start it from the hook: anything spawned from a session's hook is seen by Harness as
that agent (by its pane and its process tree: dropping `TMUX_PANE` was not enough, PR #69,
live 2026-12-05 08:01 UTC), and Harness's rules are the person's to set, not to get round --
so the continuation would be
"agent-started", could not start harnesses itself (DEPTH: no Codex workers), and its
`harness close` of a person-started master would be refused. The founder chose the waker
route on 2026-12-05.

A process started by `harness new` does not inherit our environment, so the new session
finds its handoff through the pending record for its folder (`claim_pending`), not through
`RUTI_FLOW_HANDOFF`. A session resumed while marked handed off, with no live successor
(`on_resume`), is released the same way -- otherwise the Stop hook ends each of its turns.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .config import STATE_ROOT, read_json, write_json

PENDING_TTL = 30 * 60
# Claude Code's permission modes -> `harness new --mode`. Anything else: Harness default.
MODES = {"auto": "auto", "plan": "plan", "bypassPermissions": "full",
         "default": "ask", "acceptEdits": "ask"}
# Harness states in which a session is not there to work.
_GONE = ("closed", "stopped", "gone", "failed", "offline")


def _dir() -> Path:
    d = STATE_ROOT / "flow"
    d.mkdir(parents=True, exist_ok=True)
    return d


def under_harness(env: Mapping[str, str] | None = None) -> bool:
    """A session Harness started in tmux, on a system with the `harness` command."""
    env = os.environ if env is None else env
    if sys.platform == "win32" or not env.get("TMUX_PANE"):
        return False
    if not any(k.startswith("HARNESS_") for k in env):
        return False
    return shutil.which("harness") is not None


def _key(cwd: str) -> str:
    return hashlib.sha256(os.path.normpath(cwd).rstrip("/").encode()).hexdigest()[:16]


def pending_path(cwd: str) -> Path:
    return _dir() / f"pending-{_key(cwd)}.json"


def write_pending(handoff: Path, cwd: str, now: float | None = None) -> Path:
    path = pending_path(cwd)
    write_json(path, {"handoff": str(handoff), "cwd": cwd, "at": time.time() if now is None else now})
    return path


def claim_pending(cwd: str, now: float | None = None) -> str | None:
    """The handoff waiting for a new session in `cwd`, once; None if none or stale."""
    path = pending_path(cwd)
    data = read_json(path, default=None)
    if not isinstance(data, dict):
        return None
    try:
        path.unlink()
    except OSError:
        return None  # another session took it first
    now = time.time() if now is None else now
    if now - float(data.get("at") or 0) > PENDING_TTL:
        return None
    return str(data.get("handoff") or "") or None


def prompt(handoff: Path | str) -> str:
    return f"Continue the task from the ruti flow handoff in your context (file: {handoff})."


def _rows(run: Callable[..., Any] | None, env: Mapping[str, str]) -> list[dict]:
    try:
        out = (run or subprocess.run)(["harness", "ps", "--json"], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=15, env=dict(env))
        return json.loads(out.stdout or "{}").get("harnesses") or []
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        return []


def own_id(env: Mapping[str, str], run: Callable[..., Any] | None = None) -> str | None:
    """This session's harness id: `harness ps` marks the caller's own row `self` (it knows
    the caller by its launch token)."""
    mine = [r.get("id") for r in _rows(run, env) if r.get("self") is True and r.get("id")]
    return mine[0] if len(mine) == 1 else None


def live(rows: list[dict], harness_id: str) -> dict | None:
    return next((r for r in rows if r.get("id") == harness_id
                 and r.get("state") not in _GONE), None)


def old_of(rows: list[dict], old_id: str, cwd: str) -> dict | None:
    """The session being replaced: by the id the hook read, else the one live Claude
    session in the folder."""
    if old_id:
        return live(rows, old_id)
    hits = [r for r in rows if (r.get("folder") or "").rstrip("/") == cwd.rstrip("/")
            and "claude" in (r.get("agent") or "").lower() and r.get("state") not in _GONE]
    return hits[0] if len(hits) == 1 else None


def start(handoff: Path, cwd: str, permission_mode: str | None, *,
          seat_args: list[str] | None = None, name: str | None = None,
          session_id: str | None = None, env: Mapping[str, str] | None = None,
          run: Callable[..., Any] | None = None,
          save: Callable[[dict], Any] | None = None) -> dict:
    """From the Stop hook: file a fresh request for the operator waker to open the next
    session (see the module docstring). Nothing is spawned here, and no pending record is
    written -- the waker does that at start time, as the person rather than this agent."""
    from .operator import waker

    env = dict(os.environ if env is None else env)
    harness_id = own_id(env, run=run)
    if not harness_id:
        found = old_of(_rows(run, env), "", cwd)
        harness_id = found.get("id") if found else ""
    seat = list(seat_args or [])
    model = None
    if "--model" in seat and seat.index("--model") + 1 < len(seat):
        model = seat[seat.index("--model") + 1]
    req = waker.request(harness_id=harness_id or "", folder=cwd, checkpoint=str(handoff),
                        after=time.time(), reason="ruti flow hand-off", model=model,
                        fresh=True, permission_mode=MODES.get(permission_mode or "") or "auto",
                        name=name, flow_session=session_id, flow_handoff=str(handoff))
    if save is not None:
        save(req)
    else:
        w = waker.Waker()
        w.save(req)
        w.log("requested", source="flow", harness_id=harness_id or "", checkpoint=str(handoff))
    return req


def release(session_id: str | None) -> bool:
    """Undo a hand-off whose continuation is not there: the session works again and asks
    for a new handoff when flow's threshold comes round, as after `ruti mode flow off`/`on`."""
    if not session_id:
        return False
    from . import modes

    state = modes.flow_state(session_id)
    modes.set_flow_state(session_id, {**state, "noticed": False, "handoff": None,
                                      "launched": False, "successor": None})
    return True


def record_successor(session_id: str | None, new_id: str) -> None:
    if session_id:
        from . import modes

        modes.set_flow_state(session_id, {**modes.flow_state(session_id), "successor": new_id})


def on_resume(session_id: str, cwd: str | None, env: Mapping[str, str] | None = None,
              run: Callable[..., Any] | None = None) -> tuple[str, str] | None:
    """A session resumed while marked handed off: released unless its continuation is
    live. Under Harness only -- elsewhere there is no list to ask."""
    from . import modes

    state = modes.flow_state(session_id)
    if not state.get("launched") or not under_harness(env):
        return None
    try:
        out = (run or subprocess.run)(["harness", "ps", "--json"], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=15,
                                      env=dict(os.environ if env is None else env))
        rows = json.loads(out.stdout or "{}").get("harnesses") or []
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        return None  # cannot tell: leave it as it is
    successor = state.get("successor")
    if successor:
        alive = live(rows, successor) is not None
    else:  # handed off before successors were recorded: any other live Claude here
        alive = any(r for r in rows if not r.get("self") and r.get("state") not in _GONE
                    and "claude" in (r.get("agent") or "").lower()
                    and (r.get("folder") or "").rstrip("/") == (cwd or "").rstrip("/"))
    if alive:
        return None
    release(session_id)
    msg = ("ruti flow: this session had handed off, but no continuation is running -- "
           "released: carry on with the task here.")
    return msg, msg + (f" The handoff written then is at {state['handoff']}."
                       if state.get("handoff") else "")
