"""The Claude Code status line, and the only local source of quota data.

Registered as `statusLine` in settings.json, this is invoked on every UI repaint with
a JSON payload on stdin. Two jobs: render one line, and persist `rate_limits` to
`quota.json` so the router has something to reason about. The second job is the
important one -- Claude Code writes those counters nowhere else. It also records the
session's context-window fill (`context_watch`) for the prompt hook to read back.

Three hard constraints follow from running on every repaint:

* never block -- a hung status line freezes the interface;
* never raise -- a traceback would be rendered as the status line;
* stay well under a repaint's worth of time, which rules out spawning `lms` (a Node
  CLI, hundreds of milliseconds to start) and means expensive facts are cached.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from typing import Any

from . import config, context_watch, manager, quota
from .config import LMSTUDIO_BASE, PROXY_BASE, STATE_ROOT, read_json, write_json

FACTS_FILE = STATE_ROOT / "facts.json"
FACTS_TTL_SECONDS = 30.0

# Generous enough to succeed against a healthy local service, tight enough that a
# hung one costs a frame rather than the session.
HTTP_TIMEOUT = 0.4

# How long the `✓`/`✗` after a route recommendation stays on the line.
ROUTE_OUTCOME_TTL = 1800.0

BAND_COLOUR = {
    quota.GREEN: "32", quota.YELLOW: "33", quota.ORANGE: "38;5;208",
    quota.RED: "31", quota.CRITICAL: "1;31", quota.UNKNOWN: "35",
}

# (ceiling, colour) per tier, ascending. A projection gets the highest tier it lands
# under: 75 and 90 are where quota.SEVEN_DAY_ESCALATION escalates the band, so crossing
# either changes what the manager is allowed to do; 100 is the week running out.
SEVEN_DAY_ARROW_TIERS: tuple[tuple[float, str], ...] = (
    (75.0, "33"), (90.0, "38;5;208"), (100.0, "31"),
)
# No tiers for five hours: the five-hour window resets on its own, so the only overrun
# that means anything is one that lands past 100 -- the window runs out before its reset.
FIVE_HOUR_ARROW_TIERS: tuple[tuple[float, str], ...] = ((100.0, "31"),)


def _last_age(at) -> str:
    """' 15h ago' for a delegation older than an hour, else ''. Never raises."""
    try:
        seconds = time.time() - float(at)
    except (TypeError, ValueError):
        return ""
    if seconds < 3600:
        return ""
    return f" {int(seconds // 3600)}h ago" if seconds < 2 * 86400 else f" {int(seconds // 86400)}d ago"


def _colour(text: str, code: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m"


def _arrow(used: float, projected: float | None,
           tiers: tuple[tuple[float, str], ...]) -> str:
    """`↗91%` in the colour of the highest tier the projection crosses, else "".

    Strictly between the current number and the projection: a tier the window has
    already passed says nothing about where it lands, and a projection at or below where
    it already is is not a projection at all.
    """
    if projected is None:
        return ""
    reached = [colour for ceiling, colour in tiers if used < ceiling <= projected]
    return _colour(f"↗{projected:.0f}%", reached[-1]) if reached else ""


def _get(url: str) -> Any:
    """A minimal local GET.

    Deliberately urllib rather than httpx: importing httpx costs ~480 ms and its first
    request another ~500 ms setting up connection pools and an SSL context. For an
    unencrypted call to localhost that is all waste, and it is waste paid on every
    repaint of the interface.
    """
    import urllib.request

    with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT) as response:
        if response.status != 200:
            return None
        return json.loads(response.read().decode("utf-8"))


def _refresh_facts() -> dict[str, Any]:
    """Local service state, cached so most repaints cost nothing."""
    cached = read_json(FACTS_FILE, default=None)
    if isinstance(cached, dict) and time.time() - cached.get("at", 0) < FACTS_TTL_SECONDS:
        return cached

    facts: dict[str, Any] = {"at": time.time(), "proxy": False, "loaded": [], "gpu": None}

    try:
        # /health/liveliness only. Bare /health dials every backend and hangs when one
        # is down, which is exactly when the status line most needs to render.
        facts["proxy"] = _get(f"{PROXY_BASE}/health/liveliness") is not None
    except Exception:
        pass

    try:
        # The REST API rather than the `lms` CLI: same information, but `lms` is a Node
        # program whose startup alone would blow the frame budget.
        data = _get(f"{LMSTUDIO_BASE}/api/v0/models") or {}
        facts["loaded"] = [
            {"id": m.get("id"), "ctx": m.get("loaded_context_length")}
            for m in data.get("data", [])
            if m.get("state") == "loaded"
        ]
    except Exception:
        pass

    try:
        from . import proc

        result = proc.run(
            ["nvidia-smi", "--query-gpu=memory.free,memory.total",
             "--format=csv,noheader,nounits"],
            timeout=2.0,
        )
        if result.ok and result.stdout.strip():
            free, total = (int(x.strip()) for x in result.stdout.strip().splitlines()[0].split(","))
            facts["gpu"] = {"free_mib": free, "total_mib": total}
    except Exception:
        pass

    try:
        write_json(FACTS_FILE, facts)
    except Exception:
        pass
    return facts


def _running_delegate() -> dict[str, Any] | None:
    """The delegate executing right now, or None if the marker is absent or stale."""
    from .delegate import RUNNING_FILE
    from . import runs

    entries = runs.active(RUNNING_FILE)
    return entries[0] if entries else None


def _short(executor: str) -> str:
    """`ruti-router/north-mini-code` -> `north-mini-code`; `claude:self` -> `self`."""
    return executor.split("/")[-1].split(":")[-1]


def _route_segment(session_id: str | None) -> tuple[str | None, dict[str, Any] | None]:
    """`-> north-mini-code ✓` for the session's latest ranking, and the delegation it
    shows (so the `last:` segment need not repeat it). Never raises."""
    try:
        if not session_id:
            return None, None
        from . import ledger

        route = ledger.last_route(session_id)
        if not route:
            return None, None
        target = _short(route.get("recommended") or "") or "none"
        outcome = route["outcome"]
        # What came of the ranking is news for a while, then it is history: a failure
        # from an hour ago, shown for the rest of the session, reads as a model that is
        # down today. After this long only the recommendation is left, dimmed.
        moments = [route.get("at"), (route.get("delegation") or {}).get("at")]
        newest = max((m for m in moments if isinstance(m, (int, float))), default=None)
        if newest is not None and time.time() - newest > ROUTE_OUTCOME_TTL:
            run = route.get("delegation") if outcome == "followed" else None
            return _colour(f"→ {target}", "90"), run
        if outcome == "followed":
            run = route["delegation"]
            if run.get("substituted"):
                return _colour(f"→ {target} SUBST", "31"), run
            if not run.get("ok"):
                return _colour(f"→ {target} ✗", "31"), run
            return _colour(f"→ {target} ✓", "32"), run
        if outcome == "in_session":
            return _colour(f"→ {target}", "90"), None
        if outcome == "instead":
            used = _short(str(route["instead"][-1].get("model") or "?"))
            return _colour(f"→ {target} ≠ {used}", "33"), None
        return _colour(f"→ {target} …", "33"), None
    except Exception:
        return None, None


def _visible_lines(payload: dict[str, Any]) -> int:
    """How many of the lines `ruti show` has left on for this session: all three unless
    it was told otherwise, and all three whenever that cannot be read."""
    try:
        from . import modes

        return modes.view(payload.get("session_id"))
    except Exception:
        return 3


CODEX_CACHE_S = 120


def codex_text(reading: dict, now: float) -> str | None:
    """`cx 81%/5h 85%/7d ⛔ till Mon 17:52` -- the account's Codex windows and the guard.

    16.12, Administrator: the Codex limit was visible only through `ruti operator quota`.
    The guard's own thresholds decide the stop sign; a reading too old to trust says so
    instead, since the guard then lets a probe of at most two workers through.
    """
    from .operator import quota as oq

    if not reading:
        return None
    if oq.codex_unknown(reading, now):
        age = now - float(reading.get("captured_at_epoch") or now)
        return f"cx ?{quota.format_left(age)} old: probe <={oq.PROBE_PARALLEL}"
    parts = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        w = reading.get(key) or {}
        try:
            used, reset = float(w.get("used_percentage")), float(w.get("resets_at"))
        except (TypeError, ValueError):
            continue
        parts.append(f"{label} reset" if reset <= now else f"{used:.0f}%/{label}")
    if not parts:
        return None
    text = "cx " + " ".join(parts)
    until = oq.block(reading, oq.CODEX_LIMITS, now)
    if until:
        text += " ⛔ till " + datetime.fromtimestamp(until).astimezone().strftime("%a %H:%M")
    return text


def codex_segment(now: float | None = None) -> str | None:
    """`codex_text`, cached for two minutes: finding the reading walks the rollouts."""
    now = time.time() if now is None else now
    cache = config.STATE_ROOT / "codex-status.json"
    cached = config.read_json(cache, default=None)
    if isinstance(cached, dict) and now - float(cached.get("at") or 0) < CODEX_CACHE_S:
        text = cached.get("text")
    else:
        from .operator import quota as oq

        text = codex_text(oq.codex_reading(now=now), now)
        config.write_json(cache, {"at": now, "text": text})
    if not text:
        return None
    return _colour(text, "31" if "⛔" in text else "90" if "?" in text else "37")


def render(payload: dict[str, Any], snapshot: quota.Quota) -> str:
    segments: list[str] = []
    binding = snapshot.seven_day_binding

    if snapshot.five_hour is not None:
        band = snapshot.band
        # Colour means "the band, and the window that caused it" -- nothing else. Hence
        # the band is a segment of its own, and each window below wears its colour only
        # when it is the reason the band is this tight. As one segment, `YELLOW 3% 5h`
        # painted the 3% in a colour the week had chosen.
        # "(7d)" when the week, not this window, is why the band is this tight.
        segments.append(_colour(f"{band}(7d)" if binding else band,
                                BAND_COLOUR.get(band, "37")))
        if snapshot.five_hour_reset_passed:
            # The percentage belongs to a window that has already reset and been idle
            # since, so it is the one number here that is certainly wrong. Say that
            # instead -- and drop the freshness marker with it, since the band is no
            # longer qualified by the reading it came from. Plain: nothing binds, so
            # there is nothing for a colour to say.
            segments.append("5h reset")
        else:
            used = snapshot.five_hour.used_percentage
            text = f"{used:.0f}% 5h"
            remaining = snapshot.five_hour.resets_in_seconds
            if remaining and remaining > 0:
                text += f"/{remaining / 3600:.1f}h"
            arrow = _arrow(used, snapshot.projected_at_reset, FIVE_HOUR_ARROW_TIERS)
            # Coloured only when the five-hour window is what set the band. When the week
            # did, this number is not what the colour is about, and painting it the same
            # is what read as a 3% window being tight.
            window = text if binding else _colour(text, BAND_COLOUR.get(band, "37"))
            segments.append(f"{window} {arrow}" if arrow else window)
            if snapshot.freshness != "live":
                # The band above was computed from this same stale reading, so the
                # number can be quietly wrong at the exact moment it is glanced at for
                # reassurance.
                segments.append(_colour(f"~{snapshot.freshness}", "90"))
    else:
        segments.append(_colour("quota n/a", "35"))

    if snapshot.seven_day is not None:
        if snapshot.seven_day_reset_passed:
            # Same reasoning as the five-hour segment: the week reset, and what is left
            # of the last one is not the week ahead. Plain, because nothing here binds.
            segments.append("7d reset")
        else:
            pct = snapshot.seven_day.used_percentage
            text = f"{pct:.0f}% 7d"
            # The time left as well, in the same `/` style as the five-hour segment above:
            # `7d` on its own reads as "7 days left", which is what made a week 23% spent
            # with four days to spare look the same as a week nearly gone.
            remaining = snapshot.seven_day.resets_in_seconds
            if remaining and remaining > 0:
                text += f"/{quota.format_left(remaining)}"
            arrow = _arrow(pct, snapshot.seven_day_projected_at_reset, SEVEN_DAY_ARROW_TIERS)
            # Only the week that set the band wears its colour. The old `pct >= 60.0`
            # amber painted a window yellow that was changing nothing -- that is a
            # number, not a warning.
            window = (_colour(text, BAND_COLOUR.get(snapshot.band, "37"))
                      if binding else text)
            segments.append(f"{window} {arrow}" if arrow else window)

    try:
        codex = codex_segment()
        if codex:
            segments.append(codex)
    except Exception:
        pass

    model = (payload.get("model") or {}).get("display_name")
    effort = (payload.get("effort") or {}).get("level")
    if model:
        segments.append(f"{model}{'/' + effort if effort else ''}")

    # A seat the manager would rather this session be on, shown only while it differs
    # from the one running -- it disappears the moment `/model` is typed, which is what
    # makes it worth glancing at. Its own try/except because the mode check and the
    # file read are both things a status line must survive.
    # The prompt cache: how much of the last request it served, and how long it has left.
    # Yellow when most of the context had to be written again, red when it is about to
    # expire -- the next request after that pays for the whole context once more.
    try:
        state = manager.cache_state(payload.get("session_id"), payload.get("context_window"))
        if state:
            hit, left = state
            text = f"cache {hit}%/{int(left // 60)}m" if left > 0 else f"cache {hit}% expired"
            colour = "31" if left < 600 else "33" if hit < 50 else "90"
            segments.append(_colour(text, colour))
    except Exception:
        pass

    try:
        session_id = payload.get("session_id")
        if session_id:
            from . import modes

            if modes.current(session_id).get("manager"):
                target = manager.recommended(session_id)
                current = manager.current_seat(session_id)
                if target and (current is None or target != current.label()):
                    from . import auto_seat

                    # `->` is a move the manager makes itself (cyan); `⇢` in yellow is one
                    # that waits for the user: a model switch held back by the size of
                    # the context (`/compact` shrinks it, and the move is then taken on
                    # the next prompt), or any move while auto-seat is not on, or a move
                    # down auto-seat holds (see `auto_seat.down_hold`).
                    if manager.recommended_verdict(session_id) == "boundary":
                        segments.append(_colour(f"⇢{target} /compact", "33"))
                    elif manager.recommended_verdict(session_id) == "held" or auto_seat.mode() != "on":
                        segments.append(_colour(f"⇢{target}", "33"))
                    else:
                        segments.append(_colour("->" + target, "36"))
                elif current is not None and manager.matched(session_id) == current.label():
                    # The advice was worked out for the seat the session is on and agrees
                    # with it. Shown only while that is still the seat: after a switch the
                    # mark goes until the next prompt has been ranked again.
                    segments.append(_colour("seat✓", "90"))
                elif current is not None:
                    # Nothing pending and no check on record for this seat -- e.g. just
                    # after the manager moved it itself. With auto-seat on the seat is
                    # being looked after, and the bare word says so: it is the
                    # difference between "managed" and "the manager is not running".
                    from . import auto_seat

                    if auto_seat.mode() == "on":
                        segments.append(_colour("seat", "90"))
    except Exception:
        pass

    # Same number `/context` reports -- how full the current turn's context window is,
    # not to be confused with the five-hour subscription budget above. Before the modes
    # because it is about this turn rather than about the session's settings, and because
    # it belongs on the line that is never cut off.
    ctx_used = (payload.get("context_window") or {}).get("used_percentage")
    if ctx_used is not None:
        colour = "31" if ctx_used >= 85 else "33" if ctx_used >= context_watch.WARN_PERCENT else "32"
        segments.append(_colour(f"{ctx_used:.0f}% ctx", colour))

    # Session task modes, shown only while active, on a line of their own. Never let this
    # raise -- a status line that throws is rendered as a traceback.
    mode_segments: list[str] = []
    try:
        session_id = payload.get("session_id")
        if session_id:
            from . import sessions

            if sessions.is_disabled(session_id):
                # The one toggle that matters most and used to have no presence here
                # at all -- `route`/`delegate` refuse outright, and previously the only
                # sign was a hook message that scrolls out of view within a prompt or
                # two. Shown first, loudest, so it cannot be scrolled past unnoticed.
                mode_segments.append(_colour("OFF", "31"))

            from . import modes

            active = modes.current(session_id)
            if active["coding"]:
                mode_segments.append(_colour("code", "36"))
            if active["free"] == "soft":
                mode_segments.append(_colour("free", "32"))
            elif active["free"] == "hard":
                mode_segments.append(_colour("free!", "33"))
            # Magenta, and the only mode shown that costs more rather than less --
            # worth reading at a glance before asking anything expensive.
            if active.get("council") == "on":
                mode_segments.append(_colour("council", "35"))
            elif active.get("council") == "auto":
                mode_segments.append(_colour("council?", "35"))
            if active.get("wait"):
                from . import quota as quota_mod, wait as wait_mod

                snap = quota_mod.load()
                paused = modes.wait_state(session_id).get("paused")
                if paused and paused == wait_mod.window_key(snap):
                    mode_segments.append(_colour(f"paused->{wait_mod.reset_clock(snap)}", "33"))
                else:
                    mode_segments.append(_colour("wait", "34"))
            if active.get("flow"):
                # The arrow once this session has passed the task on: the window stays
                # open, and should read as done rather than as still at work.
                launched = modes.flow_state(session_id).get("launched")
                mode_segments.append(_colour("flow→" if launched else "flow", "36"))
            # The seat hint above appears only while it differs from the running seat,
            # so without a mark of its own the mode reads as off whenever they agree.
            if active.get("manager"):
                # A mark for what the manager may do about it: `⚡` when it changes the
                # model and effort itself (`ruti seat mode on`), `~` when it only journals
                # what it would have done, bare when it only recommends.
                from . import auto_seat

                auto = auto_seat.mode()
                mark = "⚡" if auto == "on" else "~" if auto == "shadow" else ""
                mode_segments.append(_colour("mgr" + mark, "36"))

            if active.get("effplus"):
                mode_segments.append(_colour("eff+", "35"))

            # Shown always, not only while active, unlike the modes above: the whole
            # point is to be able to tell "off" from "silent because irrelevant" at a
            # glance, for the one toggle that quietly changes what `route --describe`
            # and the prompt hook's hint actually do.
            from . import jev as jev_mod

            jev_on = active.get("jev", True) and jev_mod.configured()
            mode_segments.append(_colour("jev", "32") if jev_on else _colour("jev", "90"))
    except Exception:
        pass

    # Three lines: the budget and the seat, the state of the machine, and the modes the
    # session is set to. They no longer fit a terminal's width on fewer, and the
    # right-hand end is what got cut off -- so what is cut is the machine's, not the
    # budget's. `ruti show` can drop the lower lines, or all of them.
    budget, segments = segments, []

    facts = _refresh_facts()
    loaded = facts.get("loaded") or []
    if loaded:
        first = loaded[0]
        segments.append(_colour(f"local:{first['id']}@{first.get('ctx') or '?'}", "36"))
    else:
        segments.append(_colour("local:none", "90"))

    # Read live rather than from the cached facts: a 30-second-old answer to "is a
    # delegate running right now" is the one thing this segment cannot afford.
    running = _running_delegate()
    if running:
        elapsed = max(0, int(time.time() - running.get("started_at", time.time())))
        model = str(running.get("model", "?")).split("/")[-1]
        segments.append(_colour(f"running:{model} {elapsed}s", "33"))

    # The session's latest ranking and what came of it. Read live, like `running`: the
    # point is to see the decision the moment it is made.
    route_text, route_run = _route_segment(payload.get("session_id"))
    if route_text:
        segments.append(route_text)

    # Scoped to this session, not `_refresh_facts`'s machine-wide cache: that file has
    # no session key (proxy/GPU genuinely are machine-global), and a delegation from a
    # different, possibly much older session next to this session's own route
    # recommendation reads as related when it is not. Read live for the same reason
    # `route_text` above is -- the point is to see it the moment it happens.
    try:
        from . import ledger

        last = ledger.last_delegation(payload.get("session_id"))
    except Exception:
        last = None
    # Not repeated when the route segment already shows this very run.
    if route_run and last and route_run.get("at") == last.get("at"):
        last = None
    if last and not running:
        # The model that actually answered, not just the one asked for -- a mismatch
        # here is the fallback substitution delegate.py checks for on every run.
        requested = str(last.get("model", "?")).split("/")[-1]
        if last.get("substituted"):
            segments.append(_colour(f"last:{requested} SUBST", "31"))
        elif not last.get("ok"):
            # With its age once it is old: a master read a day-old timeout as "delegate
            # is broken" and stopped delegating (2026-12-04).
            age = _last_age(last.get("at"))
            what = "TIMEOUT" if last.get("timed_out") else "FAILED"
            segments.append(_colour(f"last:{requested} {what}{age}", "31"))
        else:
            segments.append(_colour(f"last:{requested}", "36"))

    # Known Jev spend this session -- classification plus the council's own gate and
    # judge, never the council members' own answers (see `session_jev_cost`'s
    # docstring for why). Silent at exactly $0.00, like the other spend segments.
    try:
        from . import ledger

        jev_cost = ledger.session_jev_cost(payload.get("session_id"))
        if jev_cost > 0:
            segments.append(_colour(f"jev:${jev_cost:.4f}", "90"))
    except Exception:
        pass

    # The OpenRouter balance, from a cache a background process keeps (`balance`): the
    # status line never waits on the network for it. Absent until the first fetch lands.
    try:
        from . import balance

        credits = balance.cached()
        if credits:
            text, colour = balance.segment(credits)
            segments.append(_colour(text, colour))
    except Exception:
        pass

    gpu = facts.get("gpu")
    if gpu:
        segments.append(f"gpu {gpu['free_mib'] / 1024:.1f}G free")

    segments.append(_colour("proxy ok", "32") if facts.get("proxy")
                    else _colour("proxy DOWN", "31"))

    # The status line cannot afford to run `doctor` itself (schtasks calls, a TLS
    # chain walk -- seconds, not the milliseconds a repaint budget allows), so this
    # reads whatever the last run cached, passively and without a TTL. The prompt hook
    # keeps that run current in the background, so the badge has to say how old it is:
    # a problem from an hour ago and one the refresh has not reached yet are not the
    # same news. Silent when there is nothing to show.
    try:
        from . import doctor

        report = doctor.cached() or {}
        problems = [
            p for p in report.get("problems") or []
            # A stale status-line reading is its own proof the line is painting, and a
            # proxy that line 2 already reports live needs no second badge.
            if p.get("name") != "statusline"
            and not (p.get("name") == "proxy" and facts.get("proxy"))
        ]
        if problems:
            age = max(0.0, time.time() - float(report.get("at") or 0))
            if age < 3600:
                when = f"{int(age // 60)}m"
            elif age < 86400:
                when = f"{int(age // 3600)}h"
            else:
                when = f"{int(age // 86400)}d"
            # One problem names itself; several are a count, because there is no room
            # for a list and the count is the part worth reading at a glance.
            what = problems[0].get("name") or "?"
            label = what if len(problems) == 1 else str(len(problems))
            colour = "31" if any(p.get("status") == doctor.BAD for p in problems) else "33"
            segments.append(_colour(f"doctor:{label} {when}", colour))
    except Exception:
        pass

    lines = [line for line in (budget, segments, mode_segments) if line]
    return "\n".join(" · ".join(line) for line in lines[:_visible_lines(payload)])


def main() -> int:
    # Claude Code decodes this script's output as UTF-8, but Python on Windows encodes
    # stdout in the console code page when it is a pipe. The separator below is U+00B7,
    # which cp1251 happily encodes as a single byte -- and which then arrives as a
    # replacement character. Say what the encoding is rather than inheriting it.
    try:
        # newline="\n" as well: text mode would otherwise append a carriage return that
        # the interface has no reason to render.
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", newline="\n")
    except Exception:
        pass

    # Nothing below may raise: whatever happens, print something printable and exit 0.
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        payload = {}

    try:
        snapshot = quota.capture(payload)
    except Exception:
        try:
            snapshot = quota.load()
        except Exception:
            snapshot = quota.Quota(None, None, 0.0)

    # Per session, for the prompt hook: `quota.json` above is machine-wide and would
    # hand one session another's number.
    try:
        context_watch.record(
            payload.get("session_id"),
            (payload.get("context_window") or {}).get("used_percentage"),
        )
    except Exception:
        pass

    # Which model and effort this session is on, and how much context it carries: the
    # input `manager.advise` needs to say whether the seat is wrong for the work. Its
    # own try/except, because it is a separate caller with its own file to write.
    try:
        manager.record_seat(payload.get("session_id"), payload)
    except Exception:
        pass

    try:
        line = render(payload, snapshot)
    except Exception:
        line = "ruti: status unavailable"

    sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
