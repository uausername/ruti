"""Bring the master and the Admin back after a crash (run from the waker's loop).

The waker only acts on a request somebody filed (`resume.json`). When Windows rebooted
for an update on 2026-12-09 at 21:29 UTC, WSL, tmux and every Claude session went with
it; nobody was there to file one, and the master stood still for ten hours after WSL came
back. This module files that request itself -- but only for a master that was alive when
the machine went down:

* every sweep a live master is noted with the kernel's boot id;
* a master missing **after the boot id changed** crashed with the machine: a resume
  request goes to the waker (its checkpoint, the model it ran on) and `needs_admin` says so;
* a master missing in the **same boot** was closed or crashed on its own -- a person or
  the pause protocol may have done that, so it is only reported, never restarted.

The Admin session (`~/harnesses/haccp-admin`) is watched the same way it is used: gone
for two sweeps -> started again by `harness new` with a note to restore its checks; silent
for an hour in a tmux pane -> a short scheduled-check message is pasted there. A file
`hold-master` / `hold-admin` in the operator state folder switches either off.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

GONE = ("closed", "stopped", "gone", "failed", "offline")
MAX_SIGHTING_AGE = 24 * 3600     # a master last seen longer ago than this is not resumed
RESUME_DELAY = 180               # let harnessd restore what it can before the waker acts
ADMIN_ABSENT_S = 600             # two sweeps
ADMIN_RESTART_EVERY = 2 * 3600
ADMIN_IDLE_S = 3600
ADMIN_TASK = ("[ruti operator] Сессия Администратора пропала ({why}) и запущена заново "
              "службой ruti. Прочитай CLAUDE.md и ADMIN_NOTES.md, восстанови плановые "
              "проверки (CronCreate живут только в сессии) и продолжай наблюдение за мастером.")
ADMIN_POKE = ("[ruti operator] Плановая проверка: Администратор молчит {minutes} мин. "
              "Проверь мастера (harness ps, окно), needs_admin.jsonl и очередь; если всё "
              "в порядке — коротко отметь это в ADMIN_NOTES.md.")


def boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def admin_folder() -> Path:
    return Path(os.environ.get("RUTI_ADMIN_FOLDER") or Path.home() / "harnesses" / "haccp-admin")


def project_dir(folder: str, home: Path | None = None) -> Path:
    """Claude Code's transcript folder for a working directory."""
    slug = "".join(c if c.isalnum() else "-" for c in folder.rstrip("/"))
    return (home or Path.home()) / ".claude" / "projects" / slug


def _latest_transcript(folder: str, home: Path | None = None) -> Path | None:
    try:
        files = list(project_dir(folder, home).glob("*.jsonl"))
    except OSError:
        return None
    return max(files, key=lambda p: p.stat().st_mtime, default=None)


def model_alias(folder: str, home: Path | None = None) -> str | None:
    """The model the folder's latest Claude session last answered with, as an alias."""
    path = _latest_transcript(folder, home)
    if path is None:
        return None
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, path.stat().st_size - 262144))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if '"model"' not in line:
            continue
        try:
            model = str(((json.loads(line).get("message") or {}).get("model")) or "")
        except ValueError:
            continue
        for alias in ("opus", "sonnet", "haiku", "fable"):
            if alias in model:
                return alias
    return None


def claude_cwds() -> list[str]:
    """Working directories of the running `claude` processes."""
    out = []
    for pid in os.listdir("/proc") if os.path.isdir("/proc") else []:
        if not pid.isdigit():
            continue
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if not cmd or not (cmd[0].endswith(b"claude") or (len(cmd) > 1 and cmd[1].endswith(b"/claude"))):
                continue
            out.append(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            continue
    return out


class Sentinel:
    def __init__(self, waker: Any, *, boot: Any = boot_id, cwds: Any = claude_cwds,
                 home: Path | None = None, admin: Path | None = None) -> None:
        self.w = waker
        self.boot = boot
        self.cwds = cwds
        self.home = home
        self.admin = admin

    # -- state -------------------------------------------------------------------
    @property
    def path(self) -> Path:
        return self.w._dir() / "sentinel.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def _held(self, role: str) -> bool:
        return (self.w._dir() / f"hold-{role}").exists()

    # -- one sweep -----------------------------------------------------------------
    def tick(self) -> None:
        state = self._load()
        rows = self.w.harnesses()
        if rows is not None:
            self.master(state, rows)
        self.admin_watch(state)
        self._save(state)

    def master(self, state: dict, rows: list[dict]) -> None:
        if self._held("master"):
            state.pop("master", None)
            return
        req = self.w.load() or {}
        folder = (req.get("folder") or "").rstrip("/")
        if not folder:
            return
        now, boot = self.w.now(), self.boot()
        # Alive means a `claude` process working in the folder: after a reboot Harness may
        # still list the dead session, in a state this module cannot know all names of.
        if any(c.rstrip("/") == folder for c in self.cwds()):
            row = next((r for r in rows if (r.get("folder") or "").rstrip("/") == folder
                        and "claude" in (r.get("agent") or "").lower()
                        and r.get("state") not in GONE), {})
            state["master"] = {"id": row.get("id") or (state.get("master") or {}).get("id"),
                               "boot": boot, "at": now, "folder": folder,
                               "model": model_alias(folder, self.home)
                               or (state.get("master") or {}).get("model")}
            return
        seen = state.pop("master", None)
        if not seen or req.get("status") == "pending":
            return  # nothing to bring back, or the waker already has a request
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(seen.get("at") or 0)))
        if seen.get("boot") == boot or not boot:
            self.w.log("needs_admin", reason=f"master is gone (last seen {when}, same boot): "
                       "closed or crashed by itself -- not restarted", folder=folder)
            return
        if now - float(seen.get("at") or 0) > MAX_SIGHTING_AGE:
            self.w.log("needs_admin", reason=f"master gone after a reboot, last seen {when}: "
                       "too long ago to resume by itself", folder=folder)
            return
        from .waker import request

        new = request(harness_id=seen.get("id") or "", folder=folder,
                      checkpoint=req.get("checkpoint") or "", after=now + RESUME_DELAY,
                      reason=f"машина перезагрузилась; мастер работал до {when}",
                      model=seen.get("model"), now=now)
        self.w.save(new)
        self.w.log("needs_admin", reason="the machine rebooted while the master was working; "
                   "a resume request was filed automatically", folder=folder,
                   last_seen=when, model=seen.get("model"), after=new["after"])

    def admin_watch(self, state: dict) -> None:
        folder = self.admin or admin_folder()
        if self._held("admin") or not folder.is_dir():
            return
        now = self.w.now()
        info = state.setdefault("admin", {})
        # An absence counted before a restart of WSL is not an absence now: 21.12 the mark
        # from before `wsl --shutdown` survived, the 10 minutes were already "up" at the
        # first sweep, and a second Administrator started while harnessd was still
        # restoring the first one.
        boot = self.boot()
        if info.get("boot") != boot:
            info.pop("absent_since", None)
            info["boot"] = boot
        key = str(folder).rstrip("/")
        if not any(c.rstrip("/") == key for c in self.cwds()):
            info.setdefault("absent_since", now)
            if now - info["absent_since"] < ADMIN_ABSENT_S:
                return
            if now - float(info.get("restarted_at") or 0) < ADMIN_RESTART_EVERY:
                return
            why = "нет процесса claude в " + key
            info["restarted_at"] = now
            argv = ["harness", "new", "claude", key, "--json", "--name", "Администратор",
                    "--mode", "auto", "--task", ADMIN_TASK.format(why=why)]
            try:
                out = json.loads(self.w.run(argv) or "{}")
            except Exception as exc:  # noqa: BLE001 -- the loop must keep running
                out = {"error": repr(exc)[:200]}
            ok = bool(out.get("ok"))
            self.w.log("needs_admin", reason="the Admin session was gone; " +
                       ("started again by the waker" if ok else "starting it failed"),
                       folder=key, output=None if ok else str(out)[:300])
            return
        info.pop("absent_since", None)
        transcript = _latest_transcript(key, self.home)
        if transcript is None:
            return
        idle = now - transcript.stat().st_mtime
        if idle < ADMIN_IDLE_S or now - float(info.get("poked_at") or 0) < ADMIN_IDLE_S:
            return
        info["poked_at"] = now
        pane = self.w.master_pane(key)
        if not pane:
            self.w.log("admin_idle", idle_min=int(idle // 60),
                       note="not in a tmux pane: nothing to paste into")
            return
        self.w.log("admin_poke", pane=pane, idle_min=int(idle // 60))
        self.w._paste(pane, ADMIN_POKE.format(minutes=int(idle // 60)))
