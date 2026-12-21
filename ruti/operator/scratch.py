"""Sweep Codex workers' scratch folders (`~/codex-work/<task>`) once they go quiet.

Codex workers validate in a scratch folder of their own: a copy of the Flutter SDK
(2.3 GB), a pub cache and `flutter_tools.*` temp dirs -- up to 4 GB a task. Nothing ever
removed them; on 21.12 85 of them filled the WSL disk, C: ran out of space and WSL would
not start. They are not git repositories: the work itself lives in the worktree and the
pull request, so a scratch folder nobody has touched for ``MAX_AGE`` is dead weight.

A folder is removed only when *all* hold: it is a direct child of the scratch root, not
in ``KEEP``, its own mtime and the mtimes of its direct children are older than
``MAX_AGE``, and no running process has its working directory inside it.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

MAX_AGE = 2 * 86400
EVERY = 6 * 3600
KEEP = {"briefs"}


def root() -> Path:
    return Path(os.environ.get("RUTI_CODEX_SCRATCH") or Path.home() / "codex-work")


def process_cwds() -> list[str]:
    out = []
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if pid.isdigit():
            try:
                out.append(os.readlink(f"/proc/{pid}/cwd"))
            except OSError:
                continue
    return out


def _newest(path: Path) -> float:
    newest = path.stat().st_mtime
    try:
        for child in path.iterdir():
            try:
                newest = max(newest, child.lstat().st_mtime)
            except OSError:
                continue
    except OSError:
        pass
    return newest


def stale(base: Path | None = None, *, now: float | None = None, cwds: list[str] | None = None) -> list[Path]:
    base = root() if base is None else base
    now = time.time() if now is None else now
    cwds = process_cwds() if cwds is None else cwds
    if not base.is_dir():
        return []
    out = []
    for d in sorted(base.iterdir()):
        if d.name in KEEP or d.is_symlink() or not d.is_dir():
            continue
        norm = lambda p: str(p).replace("\\", "/").rstrip("/") + "/"  # noqa: E731
        if any(norm(c).startswith(norm(d)) for c in cwds):
            continue
        try:
            if now - _newest(d) > MAX_AGE:
                out.append(d)
        except OSError:
            continue
    return out


def sweep(base: Path | None = None, **kw) -> list[str]:
    """Remove stale scratch folders; returns the names removed."""
    removed = []
    for d in stale(base, **kw):
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            removed.append(d.name)
    return removed
