"""Accept Claude Code's folder-trust screen ahead of time (`ruti operator trust`).

A Claude session started in a folder nobody has trusted stops on "Is this a project you
created or one you trust?" and does nothing until someone answers. The person running
this machine trusts every folder (2026-11-16), so agent folders are marked trusted in
``~/.claude.json`` before a session is started there.

Claude looks for trust from the folder upward, but only up to the folder's git root.
Every worktree is its own git root, so trusting ``/mnt/c/mycode/haccp`` does not cover
``.ruti/.../worktrees/codex-x``; each folder needs its own entry. ``sweep`` finds them:
the repositories under the roots, their ``.ruti/*/worktrees/*`` and ``~/harnesses/*``.

Under WSL the Windows configs (``/mnt/c/Users/*/.claude.json``, keys spelled ``C:/...``)
are updated too, for sessions started from Windows in the same folders.

Trust makes Claude apply the folder's own ``.claude/`` settings (hooks, pre-approved
tools) and ``.mcp.json`` without asking. In an agent worktree (``.ruti/*/worktrees/*``)
agents write those files, so such a folder is trusted only while its branch has not
touched ``.claude/`` or ``.mcp.json``: the files equal those at the point where the branch
left ``origin/main`` (``git merge-base``), with no uncommitted edits and no untracked or
ignored extras such as ``settings.local.json`` (Claude Code's own runtime files, like
``.claude/scheduled_tasks.lock``, do not count). Comparing with ``origin/main`` itself
flagged every branch that was merely older than main. One whose branch did change them
loses its trust: Claude then asks again, and the waker reports it in ``needs_admin``.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

import re
from typing import Callable

from .gc import Git, to_windows

DEFAULT_ROOTS = ("/mnt/c/mycode",)
CONFIG_PATHS = (".claude", ".mcp.json")
MAIN = "origin/main"
# Files Claude Code itself creates under .claude/; they are not the agent's edits.
RUNTIME_FILES = (".claude/scheduled_tasks.lock",)
_AGENT_WT = re.compile(r"/\.ruti/[^/]+/worktrees/[^/]+$")


def _is_runtime(line: str) -> bool:
    path = line[3:].strip().strip('"').replace("\\", "/")
    return path in RUNTIME_FILES or (path.startswith(".claude/") and path.endswith(".lock"))


def is_agent_worktree(folder: str) -> bool:
    return bool(_AGENT_WT.search(str(folder).replace("\\", "/").rstrip("/")))


# How long to wait before asking git again when its history walk says the branch
# changed the settings: a verdict that does not repeat was git's, not the branch's.
RECHECK_DELAY = 3.0


def settings_match_main(folder: str, git: Git | None = None,
                        sleep: Callable[[float], None] | None = None) -> tuple[bool | None, str]:
    """Whether the folder's Claude settings are main's, untouched by its branch.

    None means git could not answer (on 2026-11-23 WSL ran out of memory and git timed
    out on its vsock): that says nothing about the settings, so the caller must neither
    trust nor revoke -- revoking then left the master on the trust screen for an hour.

    The history half (merge-base, diff against it) is asked twice before it revokes:
    on 2026-12-08/09 it said "no merge-base" for the master's and ordinary Codex
    branches, and "changed Claude settings" for branches that had not touched them,
    each gone by the next sweep five minutes later with no git activity in between.
    "No merge-base" is never taken as an answer -- every agent worktree is cut from
    main -- and a "changed" that does not repeat is a failed check, not a verdict.
    """
    git = git or Git.auto(folder)
    good, why = _settings_match_main(folder, git)
    if good is False and why.startswith(_HISTORY):
        (sleep or __import__("time").sleep)(RECHECK_DELAY)
        again, why2 = _settings_match_main(folder, git)
        if again is not False:
            return None, f"history check did not repeat ({why}; then: {why2})"[:200]
    return good, why


_HISTORY = "the branch changed Claude settings"


def _settings_match_main(folder: str, git: Git) -> tuple[bool | None, str]:
    try:
        st = git(folder, "status", "--porcelain", "--ignored", "--", *CONFIG_PATHS)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git could not run: {exc!r}"[:160]
    if st.returncode:
        return None, "git status failed: " + (st.stderr or "").strip()[:120]
    lines = [l for l in st.stdout.splitlines() if l.strip() and not _is_runtime(l)]
    if lines:
        return False, "changed/untracked: " + " ".join(l[3:] for l in lines)[:200]
    try:
        mb = git(folder, "merge-base", "HEAD", MAIN)
        base = (mb.stdout or "").strip()
        if mb.returncode == 1 and not base:
            # Every agent worktree is cut from main: seen only as a passing git failure.
            return None, "no merge-base with " + MAIN + " (taken as a failed check)"
        if mb.returncode or not base:
            return None, "git merge-base failed: " + (mb.stderr or "").strip()[:120]
        d = git(folder, "diff", "--quiet", base, "--", *CONFIG_PATHS)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git could not run: {exc!r}"[:160]
    if d.returncode == 1:
        return False, "the branch changed Claude settings since it left " + MAIN
    if d.returncode:
        return None, "git diff failed: " + (d.stderr or "").strip()[:120]
    return True, "main's settings, untouched by the branch"


def vet(folders: list[str], check: Callable[[str], tuple[bool | None, str]] = settings_match_main,
        unknown: dict[str, str] | None = None) -> tuple[list[str], dict[str, str]]:
    """(folders to trust, {folder: why not}) -- only agent worktrees are checked.
    Folders git could not check go to `unknown` (if given) and are left as they are."""
    ok, bad = [], {}
    for f in folders:
        if is_agent_worktree(f):
            good, why = check(f)
            if good is None:
                if unknown is not None:
                    unknown[f] = why
                continue
            if not good:
                bad[f] = why
                continue
        ok.append(f)
    return ok, bad
# Claude Code's own defaults for a project entry.
ENTRY = {"allowedTools": [], "mcpContextUris": [], "mcpServers": {}, "enabledMcpjsonServers": [],
         "disabledMcpjsonServers": [], "hasTrustDialogAccepted": True,
         "hasClaudeMdExternalIncludesApproved": False, "hasClaudeMdExternalIncludesWarningShown": False}


def configs() -> list[tuple[Path, bool]]:
    """(config path, keys spelled the Windows way)."""
    if os.name == "nt":
        return [(Path.home() / ".claude.json", True)]
    out = [(Path.home() / ".claude.json", False)]
    out += [(p, True) for p in sorted(Path("/mnt/c/Users").glob("*/.claude.json"))]
    return out


def candidates(roots: tuple[str, ...] | list[str] = DEFAULT_ROOTS, home: Path | None = None) -> list[str]:
    found: list[Path] = []
    for root in map(Path, roots):
        if not root.is_dir():
            continue
        for repo in sorted(p for p in root.iterdir() if p.is_dir() and (p / ".git").exists()):
            found.append(repo)
            found += sorted(p for p in repo.glob(".ruti/*/worktrees/*") if p.is_dir())
    harnesses = (home or Path.home()) / "harnesses"
    if harnesses.is_dir():
        found += sorted(p for p in harnesses.iterdir() if p.is_dir())
    return [str(p).replace("\\", "/").rstrip("/") for p in found]


def _key(folder: str, windows: bool) -> str:
    s = str(folder).replace("\\", "/").rstrip("/")
    return to_windows(s) if windows else s


def trust(folders: list[str], config: Path, windows: bool = False,
          revoke: list[str] | tuple[str, ...] = ()) -> list[str]:
    """Mark folders trusted (and `revoke` ones untrusted) in one config; returns the keys
    that changed, revoked ones prefixed with "-". Atomic write."""
    try:
        data = json.loads(config.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    projects = data.setdefault("projects", {})
    added = []
    for folder in revoke:
        key = _key(folder, windows)
        if (projects.get(key) or {}).get("hasTrustDialogAccepted") is True:
            projects[key]["hasTrustDialogAccepted"] = False
            added.append("-" + key)
    for folder in folders:
        key = _key(folder, windows)
        if windows and not (len(key) > 1 and key[1] == ":"):
            continue  # a WSL-only path means nothing to Windows Claude
        entry = projects.get(key)
        if entry is None:
            projects[key] = dict(ENTRY)
        elif entry.get("hasTrustDialogAccepted") is not True:
            entry["hasTrustDialogAccepted"] = True
        else:
            continue
        added.append(key)
    if added:
        fd, tmp = tempfile.mkstemp(dir=config.parent, prefix=".claude.json.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp, config.stat().st_mode & 0o777)
            except OSError:
                pass
            os.replace(tmp, config)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    return added


def trust_everywhere(folders: list[str], cfgs: list[tuple[Path, bool]] | None = None,
                     check: Callable[[str], tuple[bool, str]] = settings_match_main) -> dict[str, list[str]]:
    """Trust the folders that pass `vet` and revoke the agent worktrees that do not.
    Refused folders are reported under the key "refused" as "<folder>: <why>"."""
    unknown: dict[str, str] = {}
    ok, bad = vet(folders, check, unknown)
    out: dict[str, list[str]] = {}
    if unknown:
        out["unchecked"] = [f"{f}: {why}" for f, why in unknown.items()]
    for config, windows in (cfgs if cfgs is not None else configs()):
        try:
            changed = trust(ok, config, windows, revoke=list(bad))
        except (OSError, ValueError) as exc:
            out[str(config)] = [f"error: {exc}"]
            continue
        if changed:
            out[str(config)] = changed
    if bad:
        out["refused"] = [f"{f}: {why}" for f, why in bad.items()]
    return out


def sweep(roots=DEFAULT_ROOTS, cfgs=None, check=settings_match_main) -> dict[str, list[str]]:
    return trust_everywhere(candidates(roots), cfgs, check)
