"""Surface broken plumbing at the start of a session rather than mid-delegation.

Every failure this reports is one that otherwise stays quiet: a stopped LM Studio
server, an unrepaired certificate chain, a model list that no longer matches disk.
Delegation into a broken chain does not error -- it falls back to a remote provider and
returns a plausible answer -- so the only cheap moment to notice is before any work
has been assigned.

Deliberately silent when everything is healthy: a banner that always prints is a
banner nobody reads.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time

# The hook is registered with a 25 s timeout, and past it Claude Code drops everything
# the hook would have printed -- the flow continuation included. The time machine
# goes last and gets what is left of this budget.
TIME_MACHINE_DEADLINE = 18.0


def build_report() -> tuple[str, str] | None:
    """Returns (message for the user, context for the model), or None if all is well."""
    from ruti import doctor

    report = doctor.run_checks()
    # Cached unconditionally, healthy or not: the status line reads this passively
    # (`doctor.cached()`) and a stale BAD from a problem fixed since would otherwise
    # sit there for the rest of the session. The expected findings are the exception --
    # see `Check.expected_at_start`: the status line's last reading is stale here by
    # definition, and a `doctor:1` badge saying so would sit there all session for a
    # condition the first repaint is about to clear.
    try:
        report.cache(skip_expected=True)
    except Exception:
        pass

    problems = [c for c in report.checks
                if c.status != doctor.OK and not c.expected_at_start]
    if not problems:
        return None

    lines = []
    for check in problems:
        mark = "BROKEN" if check.status == doctor.BAD else "warning"
        lines.append(f"  [{mark}] {check.name}: {check.message}")
        if check.detail:
            lines.append(f"           {check.detail}")

    fixable = [c.name for c in report.fixable]
    hint = f"\n  `ruti doctor --fix` can repair: {', '.join(fixable)}" if fixable else ""

    user_message = "ruti found problems with the delegation chain:\n" + "\n".join(lines) + hint
    # Only a BAD check stops delegation; warnings are worth knowing about, but telling
    # the manager to stop delegating over them contradicts the policy it is given.
    if any(c.status == doctor.BAD for c in problems):
        verdict = ("\nDo not delegate work until the BROKEN items are resolved -- a broken "
                   "backend does not fail loudly, it silently answers from another provider.")
    else:
        verdict = "\nThese are warnings only; delegation still works."
    model_context = (
        "ruti health check at session start found problems:\n" + "\n".join(lines) + hint +
        verdict
    )
    return user_message, model_context


def time_machine(payload: dict) -> tuple[str, str] | None:
    """Letters from this project's past, for a project that keeps them and does not
    deliver them itself (`ruti.timemachine`). The user sees how long it has been since
    the last session; the model gets the whole brief."""
    from ruti import modes, timemachine

    if not modes.current(str(payload.get("session_id") or "") or None).get("timemachine"):
        return None
    proj = timemachine.Project(timemachine.event_root(payload))
    if not proj.has_letters() or timemachine.wired_here(proj, payload):
        return None
    text = timemachine.brief_text(proj, source=str(payload.get("source") or "startup"))
    if not text:
        return None
    first = text.splitlines()[0]
    return (first if first.startswith("⏳") else "⏳ time machine: letters restored"), text


def _mark_start() -> None:
    """Record where the window stood when this session began."""
    from ruti import ledger, quota

    snapshot = quota.load()
    ledger.record(
        "session_start",
        five_hour=snapshot.five_hour.used_percentage if snapshot.five_hour else None,
        seven_day=snapshot.seven_day.used_percentage if snapshot.seven_day else None,
        band=snapshot.band,
        freshness=snapshot.freshness,
    )

    # A new session gets a new id, so a stale `ruti off` toggle can never affect it --
    # this only keeps sessions.json from accreting entries for sessions long over.
    from ruti import sessions

    sessions.prune()


def _within(fn, payload: dict, seconds: float):
    """fn(payload) in a daemon thread, or None when it is not done in `seconds`: git in
    a huge or cold checkout must not cost the parts already computed."""
    if seconds <= 0:
        return None
    box: list = []

    def run() -> None:
        try:
            box.append(fn(payload))
        except Exception:
            pass

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(seconds)
    return box[0] if box else None


def twin_sessions(cwd: str, cwds=None) -> str | None:
    """A warning when another Claude session already runs in this folder (Linux/WSL only).

    14.12: two sessions of one Administrator conversation -- one in Harness, one from a
    manual `claude --continue` -- both wrote the same transcript, both scheduled checks and
    both messaged the master. Counting `claude` processes by working directory catches the
    second one at its start: this session's own process is one, anything past it is a twin.
    """
    if not cwd:
        return None
    if cwds is None:
        if not os.path.isdir("/proc"):
            return None
        from ruti.operator.sentinel import claude_cwds

        cwds = claude_cwds()
    key = cwd.rstrip("/")
    same = sum(1 for c in cwds if c.rstrip("/") == key)
    if same < 2:
        return None
    return (f"ruti: в этой папке уже работает другая сессия Claude ({same - 1} кроме этой). "
            "Если это та же переписка, обе пишут в один журнал и дублируют проверки и сообщения. "
            "Скажи пользователю и не ставь проверок и не пиши другим сессиям, пока лишняя не закрыта.")


def main() -> int:
    started = time.monotonic()
    payload: dict = {}
    try:
        raw = sys.stdin.read()
        parsed = json.loads(raw) if raw.strip() else {}
        payload = parsed if isinstance(parsed, dict) else {}
    except Exception:
        pass

    try:
        _mark_start()
    except Exception:
        pass

    # Before the health check: a flow continuation that loses its handoff because
    # `doctor` raised would start the new session with no idea what it was doing.
    parts: list[tuple[str, str]] = []
    try:
        from ruti import flow

        continued = flow.session_start(payload)
        if continued:
            parts.append(continued)
    except Exception:
        pass

    try:
        report = build_report()
        if report:
            parts.append(report)
    except Exception:
        pass

    try:
        twin = twin_sessions(str(payload.get("cwd") or os.getcwd()))
        if twin:
            parts.append((twin, twin))
    except Exception:
        pass

    letters = _within(time_machine, payload, TIME_MACHINE_DEADLINE - (time.monotonic() - started))
    if letters:
        parts.append(letters)

    if not parts:
        return 0
    json.dump(
        {
            "systemMessage": "\n\n".join(user for user, _ in parts),
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "\n\n".join(model for _, model in parts),
            },
            "suppressOutput": True,
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
