"""Running `opencode` on the manager's behalf and reporting back in a few lines.

This is where most of the subscription saving actually comes from, and it needs no
model to do it. `opencode` emits tens of thousands of tokens of tool traffic; if the
manager reads that directly it pays for all of it in context, and context length is
what drives the burn rate. A deterministic wrapper that watches the run and reports
"3 files changed, +84/-12, exit 0" costs nothing and tells the manager everything it
needs to decide what happens next.

It also guards the failure that motivated this whole project: a request for a local
model silently answered by a remote one. LiteLLM's fallback chain does that by design,
and from the outside it is indistinguishable from success -- except that the response
names the model that really answered. So we ask, before sending the work.

That check is about *which backend* took the request, and it says nothing about which
model did the work behind a router. The two are reported separately: `substituted`
for the first, `model_effective` for the second (see `usage.py`).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import delegate_config, proc, runs, sessions, worktrees
from . import usage as usage_mod
from .config import (LOG_DIR, PROXY_BASE, SANDBOX_ROOT, SANDBOXED, WRITE_ROOT, ensure_dirs,
                     read_json, write_json, proxy_headers)

DEFAULT_TIMEOUT = 900.0


def _sandbox_xdg(env: dict[str, str]) -> None:
    """Point opencode's data/state/cache dirs somewhere writable inside the sandbox."""
    for var, leaf in (("XDG_DATA_HOME", "data"), ("XDG_STATE_HOME", "state"),
                      ("XDG_CACHE_HOME", "cache")):
        current = env.get(var)
        if current and os.access(current, os.W_OK):
            continue
        target = SANDBOX_ROOT / "xdg" / leaf
        target.mkdir(parents=True, exist_ok=True)
        env[var] = str(target)

# Written while a delegate is running so the status line can say what is executing
# right now, rather than only what finished last.
RUNNING_FILE = WRITE_ROOT / "running.json"

# Directories a delegate fills as a side effect of running code, never as work. Listed
# by name rather than by path: they turn up nested as readily as at the top level.
GENERATED_DIRS = frozenset({
    "__pycache__", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    ".venv", "venv", "node_modules", ".next", "dist", "build", "target", ".gradle",
})


@dataclass
class Probe:
    """What the proxy said about a one-token request to an alias."""

    model: str | None = None
    group: str | None = None  # the model group that served it
    fallbacks: int | None = None  # LiteLLM's own count of fallbacks attempted


@dataclass
class Outcome:
    model_requested: str
    model_answering: str | None = None
    # The model that really did the work, from the proxy's usage log -- never the
    # alias. For a router alias this is where its pick finally becomes visible.
    model_effective: str = usage_mod.UNKNOWN
    router: bool = False
    usage: usage_mod.Usage | None = None
    exit_code: int | None = None
    duration_s: float = 0.0
    files_changed: list[str] = field(default_factory=list)
    # False means git could not read the directory, so files_changed/diff_stat are empty
    # because nothing could be measured, not because nothing changed.
    changes_measured: bool = True
    diff_stat: str = ""
    log_path: str = ""
    tail: str = ""
    error: str = ""
    substituted: bool = False
    load_error: str | None = None
    lines_written: int = 0
    broken_files: list[str] = field(default_factory=list)
    # Set at the start of every run, so the summary, the ledger event and `ruti verdict
    # --run` all name the same run even when it produced nothing. Short on purpose: it
    # is read aloud and typed back by hand.
    run_id: str = ""
    # Whether the run was killed by its own timeout. A timed-out run is not a failure --
    # the work may be on disk and the manager may use it -- but nothing can decide that
    # without looking, and `track` must not count it either way until someone does.
    timed_out: bool = False
    local_only: bool = False
    worktree: dict | None = None

    @property
    def ok(self) -> bool:
        return (self.exit_code == 0 and not self.error and not self.broken_files
                and not self.load_error)

    def summary(self) -> dict[str, Any]:
        summary = {
            "ok": self.ok,
            "run_id": self.run_id,
            "timed_out": self.timed_out,
            "local_only": self.local_only,
            **({"worktree": self.worktree} if self.worktree else {}),
            "model_requested": self.model_requested,
            "model_answering": self.model_answering,
            "model_effective": self.model_effective,
            "router": self.router,
            "substituted": self.substituted,
            "cost_usd": self.usage.cost_usd if self.usage else None,
            **({"usage": self.usage.summary()} if self.usage else {}),
            "exit_code": self.exit_code,
            "duration_s": round(self.duration_s, 1),
            "files_changed": self.files_changed,
            "changes_measured": self.changes_measured,
            "lines_written": self.lines_written,
            **({"broken_files": self.broken_files} if self.broken_files else {}),
            "diff_stat": self.diff_stat,
            "log": self.log_path,
            **({"error": self.error} if self.error else {}),
            **({"load_error": self.load_error} if self.load_error else {}),
            **({"tail": self.tail} if self.tail else {}),
            # Only a timed-out run needs a next step, and the step is the same every
            # time: the diff is on disk and only a human reading it can say whether the
            # work was used. Naming the run id here is what makes that one command
            # copyable rather than something to be reconstructed from the ledger.
            **({"next": (f"timed out -- review the diff, then record the result: "
                         f"ruti verdict ok|bad --run {self.run_id}")}
               if self.timed_out else {}),
        }
        if not self.changes_measured:
            notice = ("git could not read this directory, so changes were not measured -- "
                      "files_changed is empty for that reason, not because nothing changed; "
                      "inspect the directory by hand")
            previous = summary.get("warning")
            summary["warning"] = f"{previous}; {notice}" if previous else notice
        return summary


def who_answers(model: str, timeout: float = 30.0) -> str | None:
    """Ask the proxy which model actually replies for `model`."""
    return probe(model, timeout).model


def probe(model: str, timeout: float = 30.0) -> Probe:
    """Send `model` a one-token request and keep what the proxy says about the reply.

    A mismatch means LiteLLM's fallback is standing in for a backend that is down. The
    request still succeeds, so nothing downstream notices -- including the manager,
    which will happily keep routing "local, private" work to a remote provider. The
    proxy also states it outright in `x-litellm-attempted-fallbacks`, which is what
    lets a router naming its own pick be told apart from a fallback.
    """
    import urllib.error
    import urllib.request

    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ok"}],
        "max_tokens": 1,
    }).encode("utf-8")
    request = urllib.request.Request(
        f"{PROXY_BASE}/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json", **proxy_headers()},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
            headers = response.headers
    except (urllib.error.URLError, ValueError, TimeoutError, OSError):
        return Probe()
    try:
        fallbacks = int(headers.get("x-litellm-attempted-fallbacks"))
    except (TypeError, ValueError):
        fallbacks = None
    return Probe(
        model=body.get("model") if isinstance(body, dict) else None,
        group=headers.get("x-litellm-model-group") or None,
        fallbacks=fallbacks,
    )


def is_substitution(alias: str, answer: Probe, *, router: bool) -> bool:
    """Did a different backend take the request than the one `alias` names?

    Unchanged in meaning from the original name comparison: it is about LiteLLM's
    fallback standing in for a backend that is down. What it must not do is read a
    router's choice as that. A router answering under the name of the model it picked
    is doing its job -- only the proxy reporting a fallback, or a different group
    serving the request, counts as one.
    """
    if answer.fallbacks:
        return True
    if answer.group and answer.group != alias:
        return True
    if not answer.model or answer.model.split("/")[-1] == alias:
        return False
    return not router


def _router_alias(alias: str) -> bool:
    from . import openrouter, providers

    return any(
        openrouter.is_router_record(record)
        for record in providers.load_registry()["providers"]
        if record.get("alias") == alias
    )


def _running_alias() -> str | None:
    """The alias another delegation is running against right now, if any."""
    entries = runs.active(RUNNING_FILE)
    return entries[0]["model"].split("/")[-1] if entries else None


def running_for(alias: str, session_id: str | None = None) -> bool:
    return any(entry["model"].split("/")[-1] == alias
               and (session_id is None or entry.get("session") in (None, session_id))
               for entry in runs.active(RUNNING_FILE))


def _opencode_executable() -> str:
    """The real `opencode.exe`, not the npm `.cmd` shim that wraps it.

    Windows `CreateProcess` cannot launch a `.cmd`/`.bat` directly; Python's
    `subprocess` silently retries through `cmd.exe /c` when that happens, and cmd.exe's
    own reparsing of the command line is where a long task brief gets mangled -- an
    embedded newline truncates the argument outright, and a literal `%` triggers
    variable expansion. Found from a delegation that came back exit 0 with the model
    complaining its message was empty, while the exact same text written to the task
    log on disk was complete. The shim itself does nothing but forward every argument
    to this .exe a few directories down (`"%dp0%\\node_modules\\opencode-ai\\bin\\
    opencode.exe" %*`); calling it directly means cmd.exe never sees the argument.
    """
    import shutil

    shim = shutil.which("opencode")
    if not shim:
        return "opencode"  # let proc.resolve() fail with its own ToolNotFound message
    path = Path(shim)
    if path.suffix.lower() not in (".cmd", ".bat"):
        return shim
    candidate = path.parent / "node_modules" / "opencode-ai" / "bin" / "opencode.exe"
    return str(candidate) if candidate.is_file() else shim


def _windows_gitdir_env(directory: Path, mnt_root: str = "/mnt") -> dict[str, str] | None:
    """Env that lets Linux git read a worktree whose `.git` is a Windows path.

    A worktree made on Windows leaves a `.git` file naming the real git dir as
    `C:/...`, which Linux git cannot resolve ("fatal: not a git repository"), so every
    measurement silently comes back empty. Mapping the drive onto `<mnt_root>/<drive>`
    and pointing GIT_DIR at the translated path is enough to read it. Returns None
    whenever the directory is not one of these, so the caller runs git exactly as
    before.
    """
    if not sys.platform.startswith("linux"):
        return None
    git_file = directory / ".git"
    if not git_file.is_file():
        return None
    try:
        text = git_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    value = None
    for line in text.splitlines():
        if line.startswith("gitdir:"):
            value = line[len("gitdir:"):].strip()
            break
    if not value:
        return None
    match = re.match(r"^([A-Za-z]):[\\/](.*)$", value)
    if not match:
        return None
    drive, rest = match.group(1), match.group(2)
    translated = f"{mnt_root}/{drive.lower()}/{rest.replace(chr(92), '/')}"
    if not Path(translated).is_dir():
        return None
    return {"GIT_DIR": translated, "GIT_WORK_TREE": str(directory)}


def _git(args: list[str], cwd: Path) -> str:
    try:
        extra = _windows_gitdir_env(cwd)
        if extra is not None:
            result = proc.run(["git", *args], cwd=cwd, timeout=30.0,
                              env={**os.environ, **extra})
        else:
            result = proc.run(["git", *args], cwd=cwd, timeout=30.0)
        # rstrip only -- `git status --porcelain` uses a leading space as a real
        # status column (e.g. " M file.py"), and a plain .strip() eats it, which
        # then shifts every line[3:] slice in files_changed by one character.
        return result.stdout.rstrip() if result.ok else ""
    except (proc.ToolNotFound, proc.ToolTimeout):
        return ""


def _git_readable(directory: Path) -> bool:
    """Whether git can read this directory at all, so an empty result is not a guess."""
    return _git(["rev-parse", "--is-inside-work-tree"], directory) == "true"


def _file_snapshot(directory: Path) -> dict[str, str]:
    """Hash tracked and visible untracked files, including already-dirty paths."""
    listing = _git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], directory)
    snapshot = {}
    for name in listing.split("\0"):
        if not name:
            continue
        path = directory / name
        if _is_generated(path, directory):
            continue
        try:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
            snapshot[name] = digest.hexdigest()
        except OSError:
            continue
    return snapshot


def run(
    task: str,
    *,
    model: str,
    directory: Path,
    timeout: float = DEFAULT_TIMEOUT,
    check_substitution: bool = True,
    local_only: bool = False,
    isolated: bool = False,
) -> Outcome:
    """Run one delegated task and return a summary small enough to read."""
    ensure_dirs()
    alias = model.split("/")[-1]
    outcome = Outcome(model_requested=model, router=_router_alias(alias), local_only=local_only)
    # Before anything can fail: every run is named, so a verdict can be given for one
    # that died before it wrote a file as well as for one that wrote a lot of them.
    outcome.run_id = uuid.uuid4().hex[:12]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    log_path = LOG_DIR / f"delegate-{stamp}-{outcome.run_id}-{model.replace('/', '_')}.log"
    outcome.log_path = str(log_path)
    if local_only and not alias.startswith("local-"):
        outcome.error = "--local-only requires a local-* model; no task was sent"
        outcome.exit_code = -1
        _record(outcome, log_path)
        return outcome
    # `route` ranks a local model that is not resident as "would load in a few
    # seconds", so the load has to happen here: a request for an unloaded `local-*`
    # alias does not fail, the proxy's fallback quietly answers from a remote model.
    if alias.startswith("local-"):
        from . import lmstudio, planner
        from .router import OPENCODE_PROMPT_TOKENS, RESPONSE_HEADROOM

        try:
            planner.ensure_resident(alias, min_context=OPENCODE_PROMPT_TOKENS + RESPONSE_HEADROOM
                                    + len(task) // 3,
                                    ttl_seconds=lmstudio.DEFAULT_TTL_SECONDS)
        except Exception as exc:  # the substitution probe below still reports the outcome
            outcome.load_error = str(exc)
    local_context = None
    if local_only:
        try:
            if outcome.load_error:
                raise RuntimeError(outcome.load_error)
            resident = next((m for m in lmstudio.loaded_models() if m.identifier == alias), None)
            if resident is None:
                raise RuntimeError("requested model is not resident in LM Studio")
            local_context = getattr(resident, "loaded_context", None)
        except Exception as exc:
            outcome.error = f"local-only preflight failed: {exc}; no task was sent"
            outcome.exit_code = -1
            _record(outcome, log_path)
            return outcome
    try:
        child_model, child_env = delegate_config.environment(
            outcome.run_id, local_alias=alias if local_only else None, local_context=local_context)
        if isolated:
            config = json.loads(child_env["OPENCODE_CONFIG_CONTENT"])
            permissions = config.get("permission", {})
            if isinstance(permissions, str):
                permissions = {"*": permissions}
            config["permission"] = {**permissions, "external_directory": "deny"}
            agent = config.setdefault("agent", {}).setdefault("build", {})
            permissions = agent.get("permission", {})
            if isinstance(permissions, str):
                permissions = {"*": permissions}
            agent["permission"] = {**permissions, "external_directory": "deny"}
            child_env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config)
        if SANDBOXED:
            _sandbox_xdg(child_env)
    except (ValueError, TypeError, AttributeError) as exc:
        outcome.error = f"invalid child configuration: {exc}"
        outcome.exit_code = -1
        _record(outcome, log_path)
        return outcome

    if check_substitution and not local_only:
        answer = probe(alias)
        outcome.model_answering = answer.model
        outcome.substituted = is_substitution(alias, answer, router=outcome.router)

    workspace = None
    manifest = LOG_DIR / f"worktree-{outcome.run_id}.json"
    if isolated:
        try:
            workspace = worktrees.prepare(directory, WRITE_ROOT / "worktrees" / outcome.run_id)
            directory = workspace.directory
            outcome.worktree = workspace.summary()
            write_json(manifest, outcome.worktree)
            task = ("Your current working directory is the isolated checkout. Use relative file paths. "
                    "Uncommitted source changes are excluded. Do not guess absolute paths or access "
                    "sibling directories or other checkouts.\n\n" + task)
        except (RuntimeError, ValueError, OSError, proc.ToolTimeout) as exc:
            outcome.error = f"worktree preparation failed: {exc}"
            outcome.exit_code = -1
            _record(outcome, log_path)
            return outcome

    # Kept alongside the log so a surprising result can be traced back to the exact
    # brief that produced it. It is not passed with `-f`: that flag takes a list of
    # attachments and greedily swallows the message argument as another filename.
    task_file = LOG_DIR / f"task-{stamp}-{outcome.run_id}.md"
    task_file.write_text(task, encoding="utf-8")

    # Windows caps a command line at ~32k characters. The prompt is passed as one argv
    # element (no shell, so no quoting hazard), but an oversized brief would be
    # truncated into something that still looks like a valid instruction.
    if len(task) > 24_000:
        outcome.error = (
            f"the brief is {len(task)} characters, too long to pass safely on a Windows "
            "command line -- split it into smaller tasks"
        )
        outcome.exit_code = -1
        _record(outcome, log_path)
        return outcome

    head_before = _git(["rev-parse", "HEAD"], directory)
    outcome.changes_measured = _git_readable(directory)
    dirty_before = set(_git(["status", "--porcelain"], directory).splitlines())
    snapshot_before = _file_snapshot(directory)

    # Per-run headers and markers keep same-alias executions distinct.
    started = time.monotonic()
    started_wall = time.time()
    _mark_running(model, timeout, run_id=outcome.run_id)
    try:
        # `opencode run` has no timeout flag of its own, so the parent has to impose
        # one or a stuck delegate wedges the session indefinitely.
        command = [_opencode_executable(), "run", "--dir", str(directory),
                   "--model", child_model or model, "--auto"]
        if local_only:
            command.append("--pure")
        if isolated:
            command.extend(["--agent", "build"])
        result = proc.run(
            [*command, task],
            timeout=timeout,
            cwd=directory,
            env=child_env,
        )
        outcome.exit_code = result.returncode
        log_path.write_text(
            f"$ opencode run --model {model}\n\n=== stdout ===\n{result.stdout}\n"
            f"=== stderr ===\n{result.stderr}\n",
            encoding="utf-8",
        )
        if result.returncode != 0:
            outcome.tail = "\n".join(
                (result.stderr or result.stdout).strip().splitlines()[-20:]
            )
    except proc.ToolTimeout as exc:
        outcome.error = str(exc)
        outcome.exit_code = -1
        # Not a failure, on its own: the budget ran out, not necessarily the work. What
        # the child had already written is still on disk, and whether it is usable is a
        # question only reading the diff can answer -- so `ok` stays False and the run
        # is marked, rather than being scored as a broken model.
        outcome.timed_out = True
        # Whatever the child printed before it was killed -- often the only clue to
        # what it was stuck doing (indexing the repo, waiting on a prompt, ...). Write
        # it to the same log a normal run would have produced rather than leaving no
        # trace at all.
        if exc.stdout or exc.stderr:
            log_path.write_text(
                f"$ opencode run --model {model}\n\n=== KILLED: {exc} ===\n\n"
                f"=== stdout (partial) ===\n{exc.stdout}\n"
                f"=== stderr (partial) ===\n{exc.stderr}\n",
                encoding="utf-8",
            )
            outcome.tail = "\n".join(
                (exc.stderr or exc.stdout).strip().splitlines()[-20:]
            )
    except proc.ToolNotFound as exc:
        outcome.error = str(exc)
        outcome.exit_code = -1
    finally:
        outcome.duration_s = time.monotonic() - started
        finished_wall = time.time()
        _clear_running(run_id=outcome.run_id)

    if local_only:
        outcome.usage = usage_mod.Usage(alias=alias, note="direct LM Studio route; proxy usage "
                                       "does not measure this run; model identity and tokens unknown")
    else:
        outcome.usage = usage_mod.collect(alias, started_wall, finished_wall, run_id=outcome.run_id)
    outcome.model_effective = outcome.usage.model
    # The probe above sees one request before the run; the fallback usually takes over
    # mid-run, after the alias's first rate limit. The run's own log is the record of
    # what actually answered, so it decides too.
    if outcome.usage.fallback_requests:
        outcome.substituted = True
        outcome.usage.note = "; ".join(filter(None, [
            f"{outcome.usage.fallback_requests} of {outcome.usage.requests} request(s) "
            f"were answered by {', '.join(outcome.usage.fallback_groups)} instead of "
            f"{alias} (LiteLLM fallback)",
            outcome.usage.note,
        ]))
    dirty_after = set(_git(["status", "--porcelain"], directory).splitlines())
    outcome.files_changed = sorted(
        line[3:] for line in (dirty_after - dirty_before) if len(line) > 3
    )
    snapshot_after = _file_snapshot(directory)
    content_changes = {name for name in snapshot_before.keys() | snapshot_after.keys()
                       if snapshot_before.get(name) != snapshot_after.get(name)}
    outcome.files_changed = sorted(set(outcome.files_changed) | content_changes)
    head_after = _git(["rev-parse", "HEAD"], directory)
    if head_before and head_after and head_before != head_after:
        outcome.diff_stat = _git(["diff", "--stat", f"{head_before}..{head_after}"], directory)
    elif outcome.files_changed:
        # Scoped to the delegate's own paths. An unscoped `git diff --stat` reports
        # every modification in the working tree, so a caller who had uncommitted work
        # of their own would see it attributed to the delegate -- which is worse than
        # showing nothing, because it looks like the delegate edited files it was told
        # not to touch.
        outcome.diff_stat = _git(["diff", "--stat", "--", *outcome.files_changed], directory)

    outcome.broken_files = _unparsable_python(outcome.files_changed, directory)
    outcome.lines_written = _count_written_lines(outcome.files_changed, directory)
    if workspace is not None:
        try:
            outcome.worktree = worktrees.export(workspace, manifest.with_suffix(".patch"))
            write_json(manifest, outcome.worktree)
        except (RuntimeError, ValueError, OSError, proc.ToolTimeout) as exc:
            outcome.error = f"worktree patch export failed: {exc}; checkout preserved at {directory}"
    _record(outcome, log_path)
    return outcome


def _mark_running(model: str, timeout: float, *, run_id: str | None = None) -> None:
    """Announce that a delegate is executing. Never raises: this is only reporting.

    Carries an expiry rather than a pid. If this process is killed outright the marker
    is never cleared, and a status line that trusted it would claim a delegate is still
    running for the rest of the session. The run cannot outlive its own timeout, so
    anything past that is stale by definition.
    """
    try:
        ensure_dirs()
        if run_id is not None:
            runs.start(RUNNING_FILE, model, timeout, run_id, sessions.current_session_id())
            return
        write_json(RUNNING_FILE, {
            "model": model,
            "started_at": time.time(),
            "expires_at": time.time() + timeout,
        })
    except Exception:
        pass


def _clear_running(*, run_id: str | None = None) -> None:
    try:
        if run_id is not None:
            runs.finish(RUNNING_FILE, run_id)
            return
        RUNNING_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def _is_generated(path: Path, directory: Path) -> bool:
    """Whether any component of `path` is a directory tooling produces on its own."""
    try:
        parts = path.relative_to(directory).parts
    except ValueError:
        parts = path.parts
    return any(part in GENERATED_DIRS for part in parts)


def _iter_written_files(paths: list[str], directory: Path):
    """Every file under the delegate's changed paths, minus what tooling generated.

    A delegate that runs the tests it has just written leaves `__pycache__` behind, and
    git reports the directory as changed like any other. Those files are not work, and
    counting them inverts the measurement rather than merely blurring it: this
    project's own first end-to-end delegation recorded 923 lines written for two files
    containing 155, the difference being compiled bytecode read as though it were
    source.
    """
    for entry in paths:
        target = directory / entry.strip().strip('"')
        if _is_generated(target, directory):
            continue
        try:
            candidates = (
                [p for p in target.rglob("*") if p.is_file()] if target.is_dir() else [target]
            )
        except OSError:
            continue
        for path in candidates:
            if _is_generated(path, directory):
                continue
            yield path


def _unparsable_python(paths: list[str], directory: Path) -> list[str]:
    """Python files the delegate wrote that do not parse.

    A delegate can exit 0 having produced a file that cannot even be imported, and
    then nothing downstream notices: `opencode` reports success, the summary says OK,
    and the manager moves on. Found this way on a real project -- a test file whose
    string literal was left unterminated was reported as a clean run.

    Parsing is the cheapest possible check and needs no model, so it belongs here
    rather than in a verifier subagent. It says nothing about whether the code is
    *correct* -- only that it is not obviously broken, which is a different and much
    weaker claim, and the reason a verifier still has a job.
    """
    broken = []
    for path in _iter_written_files(paths, directory):
        if path.suffix != ".py":
            continue
        try:
            compile(path.read_text(encoding="utf-8", errors="replace"), str(path), "exec")
        except SyntaxError as exc:
            broken.append(f"{path.relative_to(directory)}:{exc.lineno}: {exc.msg}")
        except (OSError, ValueError):
            continue
    return broken


def _count_written_lines(paths: list[str], directory: Path) -> int:
    """Lines the delegate produced -- the work the manager did not have to emit itself.

    This is the honest measure of what delegation saves, and it is not the one the
    design originally assumed. `opencode`'s own output turned out to be terse: five
    files created produced barely half a kilobyte of stdout, so "containing the
    transcript" saves very little. What it genuinely avoids is the generated code
    passing through the manager's context on the way to disk, which for a tool-using
    model is the bulk of what it would have spent.

    Counted from the files themselves rather than from git, so an untracked new file
    counts and the caller's index is never touched.
    """
    total = 0
    for path in _iter_written_files(paths, directory):
        try:
            if path.stat().st_size >= 1_000_000:
                continue
            blob = path.read_bytes()
        except OSError:
            continue
        # A NUL byte is the cheapest reliable "this is not source" signal, and it
        # catches artefacts an extension list would not think to name. Decoding with
        # errors="ignore" is what made this necessary: it turns any binary file into a
        # plausible-looking line count instead of failing loudly enough to skip it.
        if b"\x00" in blob:
            continue
        total += len(blob.decode("utf-8", errors="ignore").splitlines())
    return total


def _record(outcome: Outcome, log_path: Path) -> None:
    """File what this run produced and what the manager was spared."""
    from . import ledger

    try:
        log_bytes = log_path.stat().st_size if log_path.exists() else 0
    except OSError:
        log_bytes = 0

    alias = outcome.model_requested.split("/")[-1]
    # A local run that a fallback answered was not local, and may have been billed.
    local = alias.startswith("local-") and not outcome.substituted
    spent = outcome.usage
    ledger.record(
        "delegation",
        model=outcome.model_requested,
        **({"worktree": outcome.worktree} if outcome.worktree else {}),
        # What `ruti verdict --run` is given, and what `track` matches a later verdict
        # against. Absent on ledger lines written before this field existed, which is why
        # `track` treats a run with no id as though it had never been reviewed.
        run_id=outcome.run_id,
        timed_out=outcome.timed_out,
        tier="local" if alias.startswith("local-") else "remote",
        ok=outcome.ok,
        substituted=outcome.substituted,
        model_effective=outcome.model_effective,
        router=outcome.router,
        # Who sends the bill, for the report's money column. A local run costs nothing
        # by construction; a remote one is costed only if the provider stated a price.
        provider="local" if local else _billing_provider(alias),
        requests=spent.requests if spent else 0,
        cost_usd=0.0 if local else (spent.cost_usd if spent else None),
        cost_complete=True if local else bool(spent and spent.cost_complete),
        models={
            row["model"]: {"requests": row["requests"], "cost_usd": row["cost_usd"]}
            for row in (spent.models if spent else [])
        },
        duration_s=round(outcome.duration_s, 1),
        files_changed=len(outcome.files_changed),
        # False when git could not read the directory, so the empty files_changed above
        # means "nothing could be measured", not "nothing changed".
        changes_measured=outcome.changes_measured,
        # The names, not just the count: without them the report can say how much a
        # delegate wrote but never which files, and nothing can tell whether a given
        # file came from a delegate or was typed in the session.
        files=list(outcome.files_changed),
        lines_written=outcome.lines_written,
        log_bytes=log_bytes,
        summary_bytes=len(json.dumps(outcome.summary())),
    )


def _billing_provider(alias: str) -> str | None:
    from . import providers

    for record in providers.load_registry()["providers"]:
        if record.get("alias") == alias:
            return record.get("provider")
    return None
