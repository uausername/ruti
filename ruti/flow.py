"""Flow mode: hand a long task to a fresh session before this one's context fills.

A conversation past half its context window still works, but the room left to act on
anything shrinks, and a summary written at 90% under pressure is worse than one written
with room to spare. `/compact` keeps the session and drops whatever the summariser chose
not to keep; flow keeps exactly what the manager itself writes down, and starts the next
session from that.

Hook-driven, like wait mode, so none of it depends on the manager remembering a rule it
read an hour ago:

* **50%** -- `PostToolUse` injects one notice: finish the step in hand, write a handoff
  with `ruti flow handoff`, end the turn.
* **60% without a handoff** -- `PreToolUse` refuses every tool except `ruti` and the task
  list, so the notice cannot be scrolled past indefinitely. Once a handoff exists every
  other tool is refused too: the one thing left to do is end the turn, and two sessions
  must never work the same task at once.
* **Stop** -- the hook writes a PowerShell launcher and opens it in a new Windows
  Terminal window: `claude` in the same directory, in the same permission mode, with
  `RUTI_FLOW_HANDOFF` naming the handoff. The old window stays open, idle.
* **SessionStart** in the new process sees the variable, gives the new session the old
  one's modes, and puts the handoff into its context.

The permission mode is carried over because the user chose that: a long autonomous task
should not stall at the first prompt of the window it moved to. `MAX_HOPS` bounds the
chain -- a flow that keeps handing off without finishing is a loop, not progress, and
every hop spends the same five-hour window. In manager mode the model and effort go with
it, which is the one moment in ruti where a model switch costs nothing: the context has
not been read yet.

The new session is named after the work it is about to do, which the handoff says in
its own first section: the manager writes `Title:` knowing what comes next. A name the
user set themselves with `/rename` still wins, and that name is read out of the old
session's transcript, the JSONL file whose path the Stop hook is handed in
`transcript_path`; so is Remote Control, which the user turned on with
`/remote-control`. A fresh session would otherwise take its name from the continuation
prompt, so every flow session would be called the same thing, and Remote Control would
silently be off in the window that takes the task over.

That title is enforced where the handoff is written, not asked for in the instructions,
because instructions go stale inside a running session: one that wrote its handoff from
the section list as it read it hours earlier ended up named from its Goal, cut mid-word
("...(answer in Russia\u2026 (flow 2/5)"). So `ruti flow handoff` refuses a handoff without a
usable `Title:`, keeps the text it was given so only `--title` has to follow, and
`session_title` never falls back to the Goal at all -- the project folder's own name
describes a session better than a prose sentence cut at 60 characters.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from . import context_watch, manager, modes, wait
from .config import STATE_ROOT, read_json, write_json

FLOW_AT = context_watch.WARN_PERCENT
FORCE_AT = 60.0
# Below this, `ruti flow handoff` refuses without `--early`. A model counts its own tokens
# against the window it assumes, not the one it has: on a 1M window a session at 161K
# tokens (16%) once handed off believing its context was "almost exhausted".
EARLY_AT = 40.0
MAX_HOPS = 5

FLOW_DIR = STATE_ROOT / "flow"
HANDOFF_ENV = "RUTI_FLOW_HANDOFF"
KEEP_SECONDS = 14 * 86400
# A refused handoff's text, kept for one day: long enough for the model that wrote it to
# add the one missing line, short enough not to outlive the session it belongs to.
DRAFT_SECONDS = 86400

# Where Claude Code keeps per-folder state, trust among it.
CLAUDE_CONFIG = Path.home() / ".claude.json"

# Claude Code's per-process markers outside the `CLAUDE_CODE_` prefix, as found in the
# environment of its children on this machine.
# NO_COLOR: Claude Code sets it for its children (tools, hooks); inherited, it turned the
# whole next session monochrome. One the user set in Windows is kept (persistent names).
_MARKER_NAMES = frozenset({"CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "NO_COLOR"})

# What `claude --permission-mode` accepts, checked against `claude --help` on this
# machine. Anything else -- "default", or a mode a later version adds -- is left out
# rather than passed to a CLI that would refuse to start over it.
PERMISSION_MODES = frozenset({"acceptEdits", "auto", "bypassPermissions", "manual",
                              "dontAsk", "plan"})

TITLE_MAX = 80
# Stripped from a carried-over title before the next hop's own suffix goes on, so hop 3
# of a chain does not end up called "fix auth (flow 2/5) (flow 3/5)".
_FLOW_SUFFIX = re.compile(r"\s*\(flow \d+/\d+\)\s*$")
# A title from the handoff is meant to be one narrow phrase, so it is cut here before the
# suffix goes on rather than being left to the overall cap with a half-word at the end.
HANDOFF_TITLE_MAX = 60

# What a title has to be to be usable as a session name. The upper word and character
# bounds exist because `--name` goes into a window title and a launcher line, both of
# which are read at a glance; the lower bound because one word is not a description.
TITLE_MIN_WORDS, TITLE_MAX_WORDS, TITLE_MAX_CHARS = 2, 10, 70
# The words that make a title an instruction to carry on rather than a name of the work
# ahead -- which is what the window would then say, in every hop of the chain. Matched at
# the start only: "fix the handoff template" names work, "continue" does not.
_TITLE_BAD_START = re.compile(
    r"(continue|resume|handoff|hand-off|carry on|\u043f\u0440\u043e\u0434\u043e\u043b\u0436|"
    r"\u0432\u043e\u0437\u043e\u0431\u043d\u043e\u0432)", re.IGNORECASE)

# Markdown punctuation at the edge of a heading or list item, which says nothing about
# what the line is for.
_MD_MARKERS = "#*_>`- \t"
_WHITESPACE = re.compile(r"\s+")
# The word boundary is what keeps "Titles are ..." from being read as a title, and the
# separator is required: "Title of the session: ..." is prose, not the title itself.
_TITLE_HEAD = re.compile(r"title(?![0-9a-z])[ \t]*[:\u2013\u2014-]", re.IGNORECASE)
# What a title may be wrapped in, which is the model's styling rather than its name.
_WRAPPERS = "\"'`\u2018\u2019\u201c\u201d \t"
_LEAD_MD = "*_`# \t"

# Title first, because it is read back out of the written handoff and becomes the name of
# the session that continues: what that session will do, which the old session's own title
# cannot say -- it says how this one began. Enforced, not asked for: a handoff without one
# is refused, and the text kept.
SECTIONS = ("Title (first line `Title: <the specific next piece of work>`, 2-10 words, in "
            "the language you and the user speak, never `Continue ...` -- `ruti flow "
            "handoff` refuses a handoff without one); "
            "Goal; Done; In progress (exactly where you stopped); Next steps, in order; "
            "Key files, commands and state; Decisions and constraints; Instructions to "
            "your next self")

# Shown to the model whose handoff was refused. It is the one thing the writer has to add
# and the one thing it cannot guess: the name of the session this handoff opens.
HANDOFF_TITLE_HELP = (
    "A handoff must name the session that continues it: a first line `Title: <2-10 words "
    "naming the specific next piece of work>`, in the language you and the user speak. "
    "Narrow, not general -- `Title: fix flow session names`, not `Continue the project`."
)

# The handoff has to get through the same gate that refuses everything else, and a
# heredoc is exactly what `wait._ruti_only` rejects as chaining. So this one shape is let
# through whole: `ruti flow handoff`, one quoted heredoc, and nothing after its end.
_BASH_HANDOFF = re.compile(
    r"ruti flow handoff\s*<<-?\s*'(?P<tag>\w+)'\n.*\n(?P=tag)\s*", re.DOTALL)
_PWSH_HANDOFF = re.compile(r"@'\r?\n.*\r?\n'@\s*\|\s*ruti flow handoff\s*", re.DOTALL)


def _notice(used: float) -> str:
    return (
        f"ruti flow: {used:.0f}% of this conversation's context window is used. Finish "
        "the step you are on (start nothing large), then hand off -- `ruti flow handoff "
        "<<'EOF'` ... `EOF` -- with these sections: "
        f"{SECTIONS}. Then end your turn: a fresh session opens in a new window with the "
        "handoff and this session's modes, and continues."
    )


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _allowed(payload: dict[str, Any]) -> bool:
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input")
    if wait.tool_allowed_while_paused(tool_name, tool_input):
        return True
    if tool_name in wait.SHELL_TOOLS and isinstance(tool_input, dict):
        command = str(tool_input.get("command") or "").strip()
        return bool(_BASH_HANDOFF.fullmatch(command) or _PWSH_HANDOFF.fullmatch(command))
    return False


def post_tool_use(session_id: str) -> dict[str, Any] | None:
    """Once per session, at the line: finish the step, hand off, end the turn."""
    used = context_watch.used(session_id)
    if used is None or used < FLOW_AT:
        return None
    state = modes.flow_state(session_id)
    if state.get("noticed") or state.get("handoff"):
        return None
    modes.set_flow_state(session_id, {**state, "noticed": True})
    return {
        "hookSpecificOutput": {"hookEventName": "PostToolUse",
                               "additionalContext": _notice(used)}
    }


def pre_tool_use(session_id: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Refuse tools once handed off, or past the force line with no handoff yet."""
    if modes.flow_state(session_id).get("handoff"):
        reason = ("ruti flow: the handoff is written -- end your turn now; the next "
                  "session continues from it. (`ruti mode flow off` releases this "
                  "session and drops a handoff not yet launched.) A `/goal` set here is not a reason to "
                  "go on: its work moved with the handoff, and ruti ends this session once "
                  "the next one is open.")
    else:
        used = context_watch.used(session_id)
        if used is None or used < FORCE_AT:
            return None
        reason = (_notice(used) + f" Past {FORCE_AT:.0f}%, tools other than `ruti` are "
                  "refused until the handoff is written.")
    if _allowed(payload):
        return None
    return _deny(reason)


def _prune(now: float) -> None:
    try:
        for path in FLOW_DIR.iterdir():
            # A draft is a handoff nobody has sent yet: worth a day, not a fortnight,
            # because the session that wrote it is long gone by then.
            keep = DRAFT_SECONDS if path.name.endswith("-draft.md") else KEEP_SECONDS
            if now - path.stat().st_mtime > keep:
                path.unlink()
    except OSError:
        pass


def _draft_path(session_id: str) -> Path:
    return FLOW_DIR / f"{_file_identity(session_id)}-draft.md"


def _file_identity(session_id: str) -> str:
    # Codex uses a namespaced identity containing a colon (invalid on Windows).
    # Keep existing UUID-shaped Claude names, hash all other identities.
    if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        return session_id
    import hashlib
    return hashlib.sha256(session_id.encode()).hexdigest()


def save_draft(session_id: str, text: str) -> bool:
    """Keep the handoff text that could not be written, so only its title is missing.

    A refused handoff costs nothing to keep and a whole context to write again, so the
    text is put aside before the error goes out; `ruti flow handoff --title "..."` then
    finishes it with nothing to re-send. False when it could not be written at all --
    which only means the completion has to send the text as well.
    """
    try:
        FLOW_DIR.mkdir(parents=True, exist_ok=True)
        _draft_path(session_id).write_text(text, encoding="utf-8")
        return True
    except OSError:
        return False


def load_draft(session_id: str) -> str | None:
    try:
        text = _draft_path(session_id).read_text(encoding="utf-8")
    except OSError:
        return None
    return text if text.strip() else None


def clear_draft(session_id: str) -> None:
    try:
        _draft_path(session_id).unlink()
    except OSError:
        pass


def write_handoff(session_id: str, text: str, cwd: str, *, early: str | None = None) -> Path:
    """Save the handoff and what the next session needs besides it. `early` is why it was
    written before the context needed it, kept so an early hand-off can be audited."""
    text = (text or "").strip()
    if not text:
        raise ValueError("the handoff is empty -- nothing for the next session to go on")
    state = modes.flow_state(session_id)
    if state.get("launched"):
        raise ValueError("this session already handed off to a new one -- "
                         "`ruti mode flow off`, then on, to start over")

    now = time.time()
    FLOW_DIR.mkdir(parents=True, exist_ok=True)
    _prune(now)
    path = FLOW_DIR / f"{_file_identity(session_id)}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}.md"
    path.write_text(text + "\n", encoding="utf-8")
    write_json(path.with_suffix(".json"), {
        "from_session": session_id,
        "cwd": cwd,
        "hop": int(state.get("hop") or 0) + 1,
        "modes": modes.current(session_id),
        "written_at": now,
        **({"early": early} if early else {}),
    })
    modes.set_flow_state(session_id, {**state, "handoff": str(path), "launched": False})
    return path


def transcript_facts(path: str | None) -> dict[str, Any]:
    """{"remote_control": bool, "title": str | None, "custom_title": str | None}. Never
    raises; a missing or unreadable file gives all three at their empty values.

    Claude Code records these facts in the session's own transcript, one JSON object per
    line, and a transcript is written continuously and can be several MB -- so it is read
    line by line, and any line that will not parse (Claude Code writes those too) is
    passed over. The last title wins because `/rename` writes a new record, and the last
    bridge status wins because a disconnect is logged as one.

    `title` is what the session is called: the user's own name if there is one, else the
    generated one, which describes how the session began. `custom_title` is only that
    user's own name, kept apart because a name a previous flow hop put on with `--name`
    is not the user's -- it is the last hop's handoff title, which says nothing about the
    work this one is about to do.
    """
    facts: dict[str, Any] = {"remote_control": False, "title": None, "custom_title": None}
    if not path:
        return facts
    custom = auto = None
    bridged = False
    status: bool | None = None
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                kind = record.get("type")
                if kind == "custom-title":
                    # Only a name that is there: a record with an empty one says the
                    # session was renamed back to nothing, not that the earlier name goes.
                    named = str(record.get("customTitle") or "").strip()
                    if named:
                        custom = named
                elif kind == "ai-title":
                    auto = record.get("aiTitle")
                elif kind == "bridge-session":
                    # Written every turn while the bridge is up: proof of it, but no proof
                    # that it is still up.
                    bridged = True
                elif kind == "system" and record.get("subtype") == "bridge_status":
                    # A disconnect is a status too, so the last one decides; a file that
                    # only ever got per-turn markers falls back to them.
                    status = "is active" in str(record.get("content") or "").lower()
    except OSError:
        return facts

    facts["custom_title"] = custom
    for candidate in (custom, auto):
        title = str(candidate or "").strip()
        if title:
            facts["title"] = title
            break
    facts["remote_control"] = bridged if status is None else status
    return facts


def handoff_title(text: str) -> str | None:
    """The handoff's Title line, read out of the markdown the model wrote. None without one.

    A heading scan rather than a parse: markdown markers off both ends, the word "title"
    with a separator after it, and the rest of that same line. No look-ahead -- a title has
    to be on the line that says so or the next heading's text would be read as the name of
    the session.
    """
    for line in str(text or "").splitlines():
        plain = line.strip().strip(_MD_MARKERS)
        head = _TITLE_HEAD.match(plain)
        if not head:
            continue
        rest = _WHITESPACE.sub(" ", plain[head.end():].lstrip(_LEAD_MD)).strip()
        return rest.strip(_WRAPPERS) or None
    return None


class TitleError(ValueError):
    """The handoff has no title that can name the session that continues it."""


def title_problem(title: str | None) -> str | None:
    """Why `title` will not do as a session name, or None when it will.

    One sentence, because it is read by the model that wrote the handoff, next to what to
    do about it: a title is the name of a window, so it has to be short, and it has to
    name work rather than instruct the reader to carry on.
    """
    title = _WHITESPACE.sub(" ", str(title or "")).strip()
    if not title:
        return "there is no title"
    words = len(title.split())
    if not TITLE_MIN_WORDS <= words <= TITLE_MAX_WORDS:
        return f"a title is {TITLE_MIN_WORDS}-{TITLE_MAX_WORDS} words, this is {words}"
    if len(title) > TITLE_MAX_CHARS:
        return f"a title is at most {TITLE_MAX_CHARS} characters"
    if _TITLE_BAD_START.match(title):
        return ("a title names the work ahead, not an instruction to continue -- say WHAT "
                "it will work on")
    return None


def _without_title_line(text: str) -> str:
    """`text` with its first `Title:` line gone, whether or not that line was where the
    title belongs -- one Title line, whichever of the two the writer meant."""
    kept = []
    dropped = False
    for line in str(text or "").splitlines():
        # Only the first: the same words further down are the writer's own content (a task
        # called "Title: ..."), and dropping those would silently cut text out of a handoff.
        if not dropped and _TITLE_HEAD.match(line.strip().strip(_MD_MARKERS)):
            dropped = True
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def prepare_handoff(text: str, title: str | None = None) -> str:
    """`text` with a valid `Title:` as its first line, or `TitleError` naming the problem.

    The `title` argument is the writer's own answer (`--title`) and wins over the line in
    the text, so the whole handoff does not have to be sent again to fix one word in it.
    Whitespace is collapsed because the name goes into a window title, and the existing
    line is removed rather than left under the new one: two titles in one handoff means
    the next session is named after whichever the reader happened to find first.
    """
    chosen = _WHITESPACE.sub(" ", str(title or "")).strip() or handoff_title(text) or ""
    chosen = _WHITESPACE.sub(" ", chosen).strip()
    problem = title_problem(chosen)
    if problem:
        raise TitleError(problem)
    return f"Title: {chosen}\n\n{_without_title_line(text)}".strip()


def _word_cut(value: str, limit: int) -> str:
    """`value` shortened to `limit` at a whole word, not mid-word."""
    if len(value) <= limit:
        return value
    head = value[:limit]
    space = head.rfind(" ")
    return (head[:space] if space > 0 else head).rstrip()


def session_title(handoff_text: str, hop: int, *, custom: str | None = None,
                  folder: str | None = None) -> str:
    """What `--name` to open the next session under: the narrowest description of the work
    there will be -- a name the user set, else the handoff's Title, else the project
    folder, else nothing in particular.

    What the next session will do comes first, because that is what a name is for, and the
    manager writing the handoff is the only one who knows it. A custom title is the user's
    own and outranks it -- unless it carries a hop's suffix, which means the previous hop
    put it there with `--name` and it would stick to every hop after that, naming none of
    them.

    The handoff's Goal is never used, however good the handoff's Title is: a Goal is prose
    written as an instruction to the next session ("Continue the HACCP work ... answer in
    Russian"), and cutting that to fit a window title once produced a name ending
    mid-word. A Title that would not pass the same gate is skipped rather than used -- a
    handoff written before there was a gate still gets a name, just not that one -- which
    leaves the folder the session runs in, which at least says where the work is.

    The hop number is in the title because the window says nothing else about where it
    sits in the chain, and everything is cut at a word: half a word in a window title is
    the failure this whole chain of choices exists to prevent.
    """
    base = ""
    if custom:
        own = _WHITESPACE.sub(" ", str(custom)).strip()
        # A name with a hop's suffix on it was written by this machine, not by the user.
        if own and not _FLOW_SUFFIX.search(own):
            base = own
    if not base:
        title = handoff_title(handoff_text)
        if title and title_problem(title) is None:
            base = _word_cut(title, HANDOFF_TITLE_MAX)
    if not base and folder:
        base = _WHITESPACE.sub(" ", str(folder)).strip()
    if not base:
        base = "ruti flow"
    suffix = f" (flow {hop}/{MAX_HOPS})"
    room = TITLE_MAX - len(suffix)
    if len(base) > room:
        base = _word_cut(base, room - 1) + "\u2026"
    return base + suffix


def _git_toplevel(cwd: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                              capture_output=True, text=True, timeout=5)
    except Exception:  # incl. a patched subprocess; never break the hook
        return None
    top = (done.stdout or "").strip()
    return top if done.returncode == 0 and top else None


def session_root(payload: dict[str, Any], meta: dict[str, Any]) -> str:
    """Where the continuation opens: the folder this session was started in. The handoff's
    own cwd is the shell's where `ruti flow handoff` ran, often a subfolder (repo/app).
    The first transcript record with a cwd is the start folder (else the handoff's cwd),
    lifted to its git toplevel when there is one. Never raises."""
    start = None
    try:
        with open(payload.get("transcript_path") or "", encoding="utf-8",
                  errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and isinstance(record.get("cwd"), str) and record["cwd"]:
                    start = record["cwd"]
                    break
    except (OSError, TypeError, ValueError):
        pass
    # The repository's root even then: a session once opened in app/ by this very bug
    # would otherwise hand every later hop on to app/ too.
    guess = start or meta.get("cwd") or payload.get("cwd")
    if guess:
        top = _git_toplevel(str(guess))
        if top:
            return top
    return str(guess or os.getcwd())


def stop(session_id: str, payload: dict[str, Any], *,
         spawn: Callable[..., Any] | None = None) -> dict[str, Any] | None:
    """Open the next session once a handoff exists. Never blocks the stop."""
    state = modes.flow_state(session_id)
    handoff = state.get("handoff")
    if not handoff:
        return None
    if state.get("launched"):
        # Already handed off: whatever else wants this session to go on -- a `/goal`,
        # whose check reads the work as unfinished because it moved -- it ends here.
        busy = background_work(payload)
        modes.set_flow_state(session_id, {**state, "busy": busy})
        return _end("ruti flow: this session has handed off; the work goes on in the next "
                    "one. " + close_note(busy))
    path = Path(handoff)
    meta = read_json(path.with_suffix(".json"), default=None)
    meta = meta if isinstance(meta, dict) else {}
    hop = int(meta.get("hop") or 1)

    if hop > MAX_HOPS:
        # Not marked launched: nothing was, and a "handed off, window closes itself" dead
        # end would leave this session stuck behind flow's tool block. Flow goes off for
        # it instead (which also drops the handoff), so it carries on where it is.
        modes.set_flow(session_id, False)
        from . import flow_harness

        if flow_harness.under_harness():
            try:
                from .operator.waker import Waker

                Waker().log("needs_admin", reason="flow chain limit reached; flow turned off "
                            "in the session", session=session_id, handoff=str(path))
            except Exception:
                pass
        msg = (f"ruti flow: chain limit ({MAX_HOPS} sessions) reached -- no new session is "
               f"opened and flow is now off in this session: carry on here (the handoff is at "
               f"{path}); /clear and `ruti mode flow on` start a new chain.")
        # `block` hands the text to the model and keeps it working; the handoff is gone,
        # so the next stop returns None and cannot loop.
        return {"decision": "block", "reason": msg, "systemMessage": msg}

    # Marked before launching, not after: a launch that half-worked and a retry on the
    # next stop would put two sessions on the same task.
    busy = background_work(payload)
    modes.set_flow_state(session_id, {**state, "launched": True, "busy": busy})

    cwd = session_root(payload, meta)
    # The one place the next session's seat is chosen without asking: a handoff is the
    # clearest description of the work there will be, and a new session is the one
    # moment a model switch is free. Anything that goes wrong -- mode off, no
    # classifier, a band with nothing eligible -- launches exactly as it did before.
    seat = _seat_for(session_id, path)
    # Remote Control, and any name the user set themselves, are what was set up in the
    # session being left, so reading them is part of opening the continuation; the rest of
    # the name comes from the handoff, which describes the work better, and the folder it
    # is written in, which at least says where. A naming problem must not cost the
    # continuation itself: anything unreadable here just launches unnamed, without Remote
    # Control, exactly as it did before.
    title: str | None = None
    remote_control = False
    try:
        facts = transcript_facts(payload.get("transcript_path"))
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        title = session_title(text, hop, custom=facts.get("custom_title"),
                              folder=Path(cwd).name or None)
        remote_control = bool(facts.get("remote_control"))
    except Exception:
        title, remote_control = None, False
    from . import flow_harness

    harness = flow_harness.under_harness()
    try:
        if harness:
            # Under Harness (WSL + tmux) a new window would be a session Harness does not
            # know: the operator approver, tell-master and the waker would miss it.
            flow_harness.start(path, cwd, payload.get("permission_mode"),
                               seat_args=seat.cli_args() if seat else None, name=title,
                               session_id=session_id)
        else:
            launch(path, cwd, payload.get("permission_mode"), spawn=spawn or subprocess.Popen,
                   seat_args=seat.cli_args() if seat else None, name=title,
                   remote_control=remote_control)
    except Exception as exc:
        return {"systemMessage": f"ruti flow: could not open a new session ({exc}). The "
                                 f"handoff is at {path} -- start `claude` in {cwd} and ask "
                                 "it to continue from that file."}
    if harness:
        message = (f"ruti flow: handed off -- the operator waker opens the next session in "
                   f"this folder within a minute or two (hop {hop} of {MAX_HOPS}) and then "
                   "closes this one.")
    else:
        message = (f"ruti flow: handed off -- a new session is opening in a new window (hop "
                   f"{hop} of {MAX_HOPS}). {close_note(busy)}")
    if seat is not None:
        message += f" on {seat.label()}"
    if title:
        message += f' Named "{title}".'
    if remote_control:
        message += " Remote Control is on there too."
    if trusted(cwd) is False:
        message += " " + untrusted_note(cwd)
    return _end(message)


def background_work(payload: dict[str, Any]) -> list[str]:
    """What still runs in this session, from the Stop hook's `background_tasks`: closing
    the window would kill it (a keep-alive, a dev server, a subagent)."""
    busy: list[str] = []
    tasks = payload.get("background_tasks")
    for task in tasks if isinstance(tasks, list) else []:
        if not isinstance(task, dict):
            continue
        what = task.get("command") or task.get("description") or task.get("id") or "?"
        busy.append(f"{task.get('type') or 'task'}: {str(what)[:120]}")
    return busy


def close_note(busy: list[str]) -> str:
    if not busy:
        return "This window closes itself."
    return ("This window stays open -- closing it would stop what still runs here: "
            + "; ".join(busy) + ". Close it yourself once that is no longer needed.")


def may_close(session_id: str | None) -> dict[str, Any]:
    """Whether the `ruti-seat` mod may `/exit` this session: handed off, the next session
    launched, and nothing left running here (as the last Stop hook saw it)."""
    state = modes.flow_state(session_id)
    if not state.get("launched"):
        return {"close": False, "why": "not handed off"}
    busy = state.get("busy") or []
    if busy:
        return {"close": False, "why": "background work still runs", "busy": busy}
    return {"close": True, "why": "handed off, nothing running"}


def _end(message: str) -> dict[str, Any]:
    """Stop the session for good. `continue: false` wins over another Stop hook's block,
    which is what a `/goal` set before the handoff returns: its check judges the task
    unfinished -- it is, in the next session -- and would keep this one working on it."""
    return {"continue": False, "stopReason": message, "systemMessage": message}


def _seat_for(session_id: str, handoff: Path) -> manager.Seat | None:
    """The seat the handoff says the next session should open on, or None.

    Never raises: a launch that failed over a seat recommendation would cost the user
    the continuation itself, which is the one thing this hook exists to hand over.
    """
    try:
        if not modes.current(session_id).get("manager"):
            return None
        return manager.seat_for_handoff(handoff.read_text(encoding="utf-8"), session_id)
    except Exception:
        return None


def trusted(cwd: str) -> bool | None:
    """Has Claude Code recorded `cwd` as trusted? None when it cannot tell.

    An untrusted folder does not stop the launch -- the new window opens on Claude
    Code's trust question, and SessionStart, so the handoff, waits behind it. Measured
    on this machine: the home folder is recorded with the question unanswered, however
    often it has been accepted, while project folders keep the answer.
    """
    data = read_json(CLAUDE_CONFIG, default=None)
    if not isinstance(data, dict):
        return None
    want = os.path.normcase(os.path.normpath(cwd))
    for path, project in (data.get("projects") or {}).items():
        if isinstance(project, dict) and os.path.normcase(os.path.normpath(path)) == want:
            return bool(project.get("hasTrustDialogAccepted"))
    return False


def untrusted_note(cwd: str) -> str:
    return (f"Claude Code has not recorded {cwd} as trusted, so the new window first asks "
            "whether to trust the folder -- answer there, or the handoff will not start.")


def session_markers(env: Mapping[str, str] | None = None,
                    persistent: set[str] | None = None) -> list[str]:
    """What Claude Code set in this process for its own children, to leave behind.

    The hook that opens the next session is such a child, and whatever it hands down
    makes the new session believe it is nested inside the old one: seen on this
    machine, an inherited `CLAUDE_CODE_CHILD_SESSION` switched the new session's
    transcript off, so `/resume` would never have found it. `CLAUDE_CODE_MESSAGING_TOKEN`
    is the old session's credential and has no business in another process at all.
    A `CLAUDE_CODE_*` variable the user set in Windows itself is configuration, not a
    marker, and is kept.
    """
    env = os.environ if env is None else env
    keep = _persistent_env_names() if persistent is None else {n.upper() for n in persistent}
    return sorted(
        name for name in env
        if (name.upper() in _MARKER_NAMES or name.upper().startswith("CLAUDE_CODE_"))
        and name.upper() not in keep
    )


def _persistent_env_names() -> set[str]:
    try:
        import winreg
    except ImportError:  # not Windows: nothing set "in Windows itself" to keep
        return set()
    names: set[str] = set()
    for root, sub in ((winreg.HKEY_CURRENT_USER, "Environment"),
                      (winreg.HKEY_LOCAL_MACHINE,
                       r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
        try:
            with winreg.OpenKey(root, sub) as key:
                index = 0
                while True:
                    try:
                        names.add(winreg.EnumValue(key, index)[0].upper())
                    except OSError:
                        break
                    index += 1
        except OSError:
            continue
    return names


def _ps_quote(value: Any) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def launcher_script(handoff: Path, cwd: str, permission_mode: str | None,
                    claude: str, drop: list[str] | None = None,
                    seat_args: list[str] | None = None,
                    name: str | None = None, remote_control: bool = False) -> str:
    args = ["--permission-mode", permission_mode] if permission_mode in PERMISSION_MODES else []
    # After the permission mode, because it is the same kind of thing -- what the user
    # chose for this session, carried into the next one -- and the seat is chosen for it.
    args += list(seat_args or [])
    if name:
        args += ["--name", name]
    if remote_control:
        # Always with a value: `--remote-control` takes an optional one, so bare it would
        # make claude read the prompt that follows as the Remote Control session's name.
        args += ["--remote-control", name or "ruti flow"]
    prompt = f"Continue the task from the ruti flow handoff in your context (file: {handoff})."
    # Removed here as well as from the spawn's environment: a window Windows Terminal
    # opens is not guaranteed to take the environment it was asked with.
    names = sorted({"CLAUDE_CODE_SESSION_ID", *(drop or [])})
    return "\n".join([
        f"Set-Location -LiteralPath {_ps_quote(cwd)}",
        f"$env:{HANDOFF_ENV} = {_ps_quote(handoff)}",
        *(f"Remove-Item Env:{name} -ErrorAction SilentlyContinue" for name in names),
        "& " + " ".join(_ps_quote(a) for a in [claude, *args, prompt]),
        # claude's own exit code, so the terminal can tell a finished session (window
        # closes) from a failed start (window stays, showing the code).
        "exit $LASTEXITCODE",
    ]) + "\n"


def launch(handoff: Path, cwd: str, permission_mode: str | None, *,
           spawn: Callable[..., Any] = subprocess.Popen,
           seat_args: list[str] | None = None,
           name: str | None = None, remote_control: bool = False) -> list[str]:
    """Open `claude` on the handoff in a new window; returns the argv it spawned."""
    script = handoff.with_suffix(".ps1")
    markers = session_markers()
    # With a BOM: Windows PowerShell 5.1 reads a BOM-less script as the ANSI code page,
    # and a Cyrillic directory name would arrive mangled.
    script.write_text(
        launcher_script(handoff, cwd, permission_mode, shutil.which("claude") or "claude",
                        drop=markers, seat_args=seat_args, name=name,
                        remote_control=remote_control),
        encoding="utf-8-sig", newline="\r\n",
    )
    shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    # No -NoExit: with it every finished continuation left a dead shell behind, one
    # window per hop. Windows Terminal closes a tab whose process exits 0 and keeps one
    # that failed, so a launch that went wrong still stays readable.
    shell_argv = [shell, "-NoLogo", "-ExecutionPolicy", "Bypass", "-File", str(script)]
    dropped = {name.upper() for name in [*markers, "CLAUDE_CODE_SESSION_ID"]}
    common: dict[str, Any] = {
        "env": {k: v for k, v in os.environ.items() if k.upper() not in dropped},
        "cwd": cwd if os.path.isdir(cwd) else None,
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL, "close_fds": True,
    }

    terminal = shutil.which("wt")
    if terminal:
        argv = [terminal, "-w", "new", "--title", "claude flow", *shell_argv]
        spawn(argv, **common)
        return argv

    # No Windows Terminal: a console of its own. Breaking away from the hook's job keeps
    # the window alive after the hook exits; a job that forbids it raises, so retry
    # without rather than not opening anything.
    new_console = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0)
    try:
        spawn(shell_argv, creationflags=new_console | breakaway, **common)
    except OSError:
        spawn(shell_argv, creationflags=new_console, **common)
    return shell_argv


def session_start(payload: dict[str, Any],
                  env: dict[str, str] | None = None) -> tuple[str, str] | None:
    """In the new session: take over the old one's modes and read its handoff.

    Only on `startup`. The variable lives as long as the process, and SessionStart fires
    again on /clear, compaction and resume -- none of which is a new hop.
    """
    env = os.environ if env is None else env
    session_id = payload.get("session_id")
    handoff = env.get(HANDOFF_ENV)
    if payload.get("source") == "resume" and session_id:
        # Resumed while marked handed off -- after a reboot, say -- with nothing carrying
        # the work on: without this the Stop hook ends every turn (flow_harness.on_resume).
        from . import flow_harness

        return flow_harness.on_resume(session_id, payload.get("cwd"))
    if payload.get("source") != "startup" or not session_id:
        return None
    if not handoff and payload.get("cwd"):
        # Started by `harness new`, which passes no environment: the Stop hook left the
        # handoff as a pending record for this folder (flow_harness).
        from . import flow_harness

        handoff = flow_harness.claim_pending(str(payload["cwd"]))
    if not handoff:
        return None
    path = Path(handoff)
    meta = read_json(path.with_suffix(".json"), default=None)
    if not path.is_file() or not isinstance(meta, dict):
        return None
    text = path.read_text(encoding="utf-8").strip()
    hop = int(meta.get("hop") or 1)

    saved = meta.get("modes")
    modes.apply(session_id, saved if isinstance(saved, dict) else {})
    modes.set_flow_state(session_id, {"hop": hop, "noticed": False, "handoff": None,
                                      "launched": False})
    origin = str(meta.get("from_session") or "?")[:8]
    return (
        f"ruti flow: continuing from session {origin} (hop {hop} of {MAX_HOPS})",
        f"ruti flow: this session continues a task handed off by a previous session (hop "
        f"{hop} of {MAX_HOPS}). The handoff follows -- treat it as your own notes, re-read "
        "the files it names before editing them, and carry on with the next step:\n\n"
        + text,
    )


def prompt_note(session_id: str | None) -> str:
    """The line the prompt hook adds while flow mode is on."""
    state = modes.flow_state(session_id)
    if state.get("handoff"):
        return (f"ruti flow: this session has handed off ({state['handoff']}) -- tools are "
                "refused here; `ruti mode flow off` releases it.")
    hop = int(state.get("hop") or 0)
    line = (f"ruti flow mode is ON (hop {hop} of {MAX_HOPS}): at {FLOW_AT:.0f}% context you "
            "will be asked to hand off with `ruti flow handoff`; a fresh session then "
            "continues in a new window.")
    used = context_watch.used(session_id)
    if used is not None:
        line += (f" Context now: {used:.0f}% used, as the status line measures it -- trust "
                 "this over your own token count; do not hand off before you are asked.")
    if used is None or used < FLOW_AT:
        # Seen live (haccp, 2026-10-17): at 44% the manager stopped taking work
        # "to leave room" and ended the turn to wait for the threshold -- which
        # never comes, because only work fills the context. The handoff is the
        # stop; below it the queue keeps running.
        line += (f" Until the {FLOW_AT:.0f}% ask, keep working: take the next task from "
                 "the queue rather than ending the turn to wait for it -- the context "
                 "only grows while you work, so stopping short of the line is idling, "
                 "not caution. A step cut off by the ask goes into the handoff.")
    return line
