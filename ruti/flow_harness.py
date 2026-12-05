"""Open a flow continuation through Harness when the session runs under it (WSL + tmux).

`flow.launch` opens a Windows Terminal window, which does not exist in WSL, and a session
started that way would sit outside Harness: `harness ps` would not list it, so the
operator approver (needs a live master), `ruti operator tell-master` and the waker would
not see it, and the old master's harness would never close (Administrator, 2026-12-04).

Under Harness the Stop hook instead writes a *pending* record and starts a detached
helper (`python -m ruti.flow_harness run ...`), because the hook must return at once and
the old session must end its turn before it can be closed. The helper does what the
waker does for a fresh master:

1. `harness new claude <folder> --mode <mode> [--model m] --task "<continue from handoff>"`;
2. waits until `harness ps` lists the new session;
3. waits until the old one (its id, read by the hook from `harness ps`) is no longer working, then
   `harness close` -- with `--now` if a background command still holds it;
4. on any failure writes `needs_admin` and never starts a second continuation. When the
   continuation did not start, the old session is released (its flow state reset, as
   `ruti mode flow off`/`on` would) so it can work again; when only the close failed, the
   new one keeps the work and `needs_admin` names the old one to close by hand.

The helper must reach Harness as the person, not as the session it replaces: `harness`
knows its caller by `TMUX_PANE`, so a helper that kept it acted as the old master. Its
`harness new` then made the continuation "started by an agent", which may not start
harnesses itself (DEPTH -- no Codex workers), and its `harness close` of a master the
person started was refused (an agent closes only what it started). Live on 2026-12-04.

The successor's id is recorded in the old session's flow state. A session resumed while
marked handed off, with no live successor (`on_resume`), is released the same way --
otherwise the Stop hook ends each of its turns (Administrator, 2026-12-05).

A process started by `harness new` does not inherit our environment, so the new session
finds its handoff through the pending record for its folder (`claim_pending`), not
through `RUTI_FLOW_HANDOFF`.
"""

from __future__ import annotations

import argparse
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

PENDING_TTL = 15 * 60
LISTED_WAIT = 90
OLD_IDLE_WAIT = 180
# Claude Code's permission modes -> `harness new --mode`. Anything else: Harness default.
MODES = {"auto": "auto", "plan": "plan", "bypassPermissions": "full",
         "default": "ask", "acceptEdits": "ask"}

Runner = Callable[[list[str]], str]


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


# What a helper must not carry: this session's credentials, and what Harness knows a
# caller by (the pane) -- see the module docstring.
_NOT_INHERITED = ("CLAUDECODE", "HARNESS_NATIVE_LAUNCH_TOKEN", "TMUX_PANE", "TMUX")
# Harness states in which a session is not there to work.
_GONE = ("closed", "stopped", "gone", "failed", "offline")


def prompt(handoff: Path | str) -> str:
    return f"Continue the task from the ruti flow handoff in your context (file: {handoff})."


def start(handoff: Path, cwd: str, permission_mode: str | None, *,
          seat_args: list[str] | None = None, name: str | None = None,
          session_id: str | None = None, env: Mapping[str, str] | None = None,
          spawn: Callable[..., Any] = subprocess.Popen,
          run: Callable[..., Any] | None = None) -> list[str]:
    """From the Stop hook: record the pending handoff and start the detached helper."""
    env = dict(os.environ if env is None else env)
    write_pending(handoff, cwd)
    argv = [sys.executable, "-m", "ruti.flow_harness", "run", "--handoff", str(handoff),
            "--cwd", cwd, "--old", own_id(env, run=run) or ""]
    mode = MODES.get(permission_mode or "")
    if mode:
        argv += ["--mode", mode]
    seat = list(seat_args or [])
    if "--model" in seat and seat.index("--model") + 1 < len(seat):
        argv += ["--model", seat[seat.index("--model") + 1]]
    if name:
        argv += ["--name", name]
    if session_id:
        argv += ["--session", session_id]
    child_env = {k: v for k, v in env.items()
                 if not (k.startswith("CLAUDE_CODE_") or k in _NOT_INHERITED)}
    log = open(_dir() / "harness-helper.log", "a", encoding="utf-8")  # noqa: SIM115 -- handed to the child
    spawn(argv, env=child_env, cwd=cwd if os.path.isdir(cwd) else None,
          stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, close_fds=True)
    return argv


def own_id(env: Mapping[str, str], run: Callable[..., Any] | None = None) -> str | None:
    """This session's harness id: `harness ps` marks the caller's own row `self` (it knows
    the caller by its launch token, which the detached helper no longer carries)."""
    try:
        out = (run or subprocess.run)(["harness", "ps", "--json"], capture_output=True, text=True,
                                      encoding="utf-8", errors="replace", timeout=15, env=dict(env))
        rows = json.loads(out.stdout or "{}").get("harnesses") or []
    except (OSError, ValueError, subprocess.SubprocessError, AttributeError):
        return None
    mine = [r.get("id") for r in rows if r.get("self") is True and r.get("id")]
    return mine[0] if len(mine) == 1 else None


# -- the detached helper -------------------------------------------------------------------
def _run(argv: list[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=120).stdout


class Helper:
    def __init__(self, run: Runner = _run, sleep: Callable[[float], None] = time.sleep,
                 trust: Callable[[list[str]], Any] | None = None):
        self.run, self.sleep, self.trust = run, sleep, trust

    def log(self, event: str, **fields) -> dict:
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **fields}
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with open(_dir() / "harness.jsonl", "a", encoding="utf-8") as fh:
            fh.write(line)
        if event == "needs_admin":
            ops = STATE_ROOT / "operator"
            ops.mkdir(parents=True, exist_ok=True)
            with open(ops / "needs_admin.jsonl", "a", encoding="utf-8") as fh:
                fh.write(line)
        return row

    def rows(self) -> list[dict]:
        try:
            return json.loads(self.run(["harness", "ps", "--json"]) or "{}").get("harnesses") or []
        except (ValueError, OSError, subprocess.SubprocessError):
            return []

    @staticmethod
    def live(rows: list[dict], harness_id: str) -> dict | None:
        return next((r for r in rows if r.get("id") == harness_id
                     and r.get("state") not in _GONE), None)

    @staticmethod
    def old_of(rows: list[dict], old_id: str, cwd: str) -> dict | None:
        """The session being replaced: by the id the hook read, else the one live Claude
        session in the folder."""
        if old_id:
            return Helper.live(rows, old_id)
        hits = [r for r in rows if (r.get("folder") or "").rstrip("/") == cwd.rstrip("/")
                and "claude" in (r.get("agent") or "").lower() and r.get("state") not in _GONE]
        return hits[0] if len(hits) == 1 else None

    def go(self, handoff: str, cwd: str, old_id: str, mode: str | None = None,
           model: str | None = None, name: str | None = None, session: str | None = None) -> dict:
        old = self.old_of(self.rows(), old_id, cwd)
        try:
            (self.trust or _trust)([cwd])
        except Exception as exc:  # noqa: BLE001 -- Claude's own trust question still shows
            self.log("error", error=f"pre-trusting the folder failed: {exc!r}")
        argv = ["harness", "new", "claude", cwd, "--json", "--name", name or "ruti flow",
                "--task", prompt(handoff)]
        if mode:
            argv += ["--mode", mode]
        if model:
            argv += ["--model", model]
        self.log("start", cwd=cwd, handoff=handoff, replaces=(old or {}).get("id"))
        try:
            out = json.loads(self.run(argv) or "{}")
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            out = {"error": repr(exc)}
        new_id = (out.get("agent") or {}).get("id")
        if not out.get("ok") or not new_id:
            release(session)
            return self.log("needs_admin", reason="ruti flow: harness new did not start the continuation; "
                            f"start it by hand from {handoff}", output=str(out)[:300], cwd=cwd)
        for _ in range(LISTED_WAIT // 5):
            if self.live(self.rows(), new_id):
                break
            self.sleep(5)
        else:
            release(session)
            return self.log("needs_admin", reason="ruti flow: the continuation is not listed by `harness ps`; "
                            "old session released to go on", new_id=new_id, old_id=(old or {}).get("id"))
        record_successor(session, new_id)
        if not old:
            return self.log("done", new_id=new_id, closed=None, note="old session not found")
        for _ in range(OLD_IDLE_WAIT // 5):
            now = next((r for r in self.rows() if r.get("id") == old["id"]), None)
            if not now or now.get("state") != "working":
                break
            self.sleep(5)
        for close in (["harness", "close", old["id"]], ["harness", "close", old["id"], "--now"]):
            self.run(close)
            self.sleep(3)
            if not self.live(self.rows(), old["id"]):
                return self.log("done", new_id=new_id, closed=old["id"])
        return self.log("needs_admin", reason="ruti flow: the old session could not be closed; two masters "
                        "may be listed", new_id=new_id, old_id=old["id"])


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
        alive = Helper.live(rows, successor) is not None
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


def _trust(folders: list[str]) -> Any:
    from .operator import trust as trust_mod
    return trust_mod.trust_everywhere(folders)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ruti.flow_harness")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    for flag in ("--handoff", "--cwd"):
        r.add_argument(flag, required=True)
    for flag in ("--old", "--mode", "--model", "--name", "--session"):
        r.add_argument(flag, default="")
    a = p.parse_args(argv)
    try:
        Helper().go(a.handoff, a.cwd, a.old, a.mode or None, a.model or None, a.name or None,
                    a.session or None)
    except Exception as exc:  # noqa: BLE001 -- a detached helper has nobody to raise to
        Helper().log("needs_admin", reason=f"ruti flow: helper crashed: {exc!r}", cwd=a.cwd)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
