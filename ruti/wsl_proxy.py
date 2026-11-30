"""Windows side of a LiteLLM proxy that runs inside WSL as a systemd user unit.

On this machine the proxy on :4000 is the systemd user unit `ruti-wsl-proxy.service`
inside a WSL distro; Windows reaches it through wslrelay. Native Windows `ruti` has
no way to see that by itself, so this module asks the running distros whether the
unit is active and, if so, where their `$HOME` is -- enough to reach the proxy's own
state directory over the `\\wsl.localhost` share.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from .config import STATE_ROOT

UNIT = "ruti-wsl-proxy.service"
CACHE_FILE = STATE_ROOT / "wsl-proxy.json"
CACHE_TTL_S = 600.0


@dataclass(frozen=True)
class WslProxy:
    distro: str
    home: str

    @property
    def state_root(self) -> Path:
        raw = (
            "\\\\wsl.localhost" + "\\" + self.distro
            + self.home.replace("/", "\\")
            + "\\" + ".local" + "\\" + "state" + "\\" + "ruti"
        )
        return Path(raw)

    @property
    def usage_log(self) -> Path:
        return self.state_root / "usage.jsonl"

    def command(self, *argv: str) -> list[str]:
        return ["wsl.exe", "-d", self.distro, "-e", *argv]


def _decode(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        text = raw
    elif b"\x00" in raw:
        text = raw.decode("utf-16-le", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    return text.lstrip("\ufeff")


def running_distros(run=subprocess.run) -> list[str]:
    try:
        result = run(["wsl.exe", "-l", "--running", "-q"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [line for line in (part.strip() for part in _decode(result.stdout).splitlines()) if line]


def _probe(distro: str, run) -> WslProxy | None:
    script = "systemctl --user is-active " + UNIT + "; printf '%s\n' \"$HOME\""
    try:
        result = run(["wsl.exe", "-d", distro, "-e", "sh", "-c", script],
                     capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line for line in (part.strip() for part in _decode(result.stdout).splitlines()) if line]
    if len(lines) >= 2 and lines[0] == "active" and lines[-1].startswith("/"):
        return WslProxy(distro, lines[-1])
    return None


def detect(run=subprocess.run, now=time.time, use_cache: bool = True) -> WslProxy | None:
    if os.name != "nt":
        return None
    if os.environ.get("RUTI_WSL_PROXY") == "off":
        return None

    if use_cache:
        try:
            cached = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            if now() - float(cached["at"]) < CACHE_TTL_S:
                distro, home = cached.get("distro"), cached.get("home")
                return WslProxy(distro, home) if distro and home else None
        except (OSError, ValueError, KeyError, TypeError):
            pass

    found: WslProxy | None = None
    for distro in running_distros(run):
        found = _probe(distro, run)
        if found is not None:
            break

    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps({
            "at": now(),
            "distro": found.distro if found else None,
            "home": found.home if found else None,
        }), encoding="utf-8")
    except OSError:
        pass
    return found


def forget() -> None:
    try:
        CACHE_FILE.unlink(missing_ok=True)
    except OSError:
        pass
