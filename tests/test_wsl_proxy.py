"""Detecting the LiteLLM proxy that runs inside WSL, from native Windows."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from ruti import doctor, usage, wsl_proxy


def _completed(argv, returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)


def _running_fake():
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[:3] == ["wsl.exe", "-l", "--running"]:
            return _completed(argv, 0, "Debian\r\nUbuntu\r\n".encode("utf-16-le"))
        if argv[:2] == ["wsl.exe", "-d"]:
            distro = argv[2]
            if distro == "Debian":
                return _completed(argv, 3, b"inactive\n/home/a\n")
            if distro == "Ubuntu":
                return _completed(argv, 0, b"active\n/home/dima\n")
        raise AssertionError(f"unexpected command {argv}")

    return run, calls


def _never_run(argv, **kwargs):
    raise AssertionError("run must not be called")


def test_running_distros_decodes_utf16_and_lists_each_once():
    assert wsl_proxy.running_distros(run=_running_fake()[0]) == ["Debian", "Ubuntu"]


def test_running_distros_is_empty_on_a_nonzero_exit():
    def run(argv, **kwargs):
        return _completed(argv, 1)

    assert wsl_proxy.running_distros(run=run) == []


def test_running_distros_is_empty_when_wsl_is_missing():
    def run(argv, **kwargs):
        raise OSError("wsl.exe not found")

    assert wsl_proxy.running_distros(run=run) == []


def test_detect_is_none_off_windows(monkeypatch):
    monkeypatch.setattr(wsl_proxy.os, "name", "posix")
    assert wsl_proxy.detect(run=_never_run) is None


def test_detect_probes_running_distros_and_caches(monkeypatch, tmp_path):
    monkeypatch.setattr(wsl_proxy.os, "name", "nt")
    monkeypatch.delenv("RUTI_WSL_PROXY", raising=False)
    cache = tmp_path / "wsl-proxy.json"
    monkeypatch.setattr(wsl_proxy, "CACHE_FILE", cache)

    run, _ = _running_fake()
    found = wsl_proxy.detect(run=run, now=lambda: 1000.0)
    assert found == wsl_proxy.WslProxy("Ubuntu", "/home/dima")
    assert json.loads(cache.read_text(encoding="utf-8"))["distro"] == "Ubuntu"


def test_cache_is_used_within_ttl_and_refreshed_after(monkeypatch, tmp_path):
    monkeypatch.setattr(wsl_proxy.os, "name", "nt")
    monkeypatch.delenv("RUTI_WSL_PROXY", raising=False)
    cache = tmp_path / "wsl-proxy.json"
    monkeypatch.setattr(wsl_proxy, "CACHE_FILE", cache)

    run, calls = _running_fake()
    assert wsl_proxy.detect(run=run, now=lambda: 1000.0) == wsl_proxy.WslProxy("Ubuntu", "/home/dima")

    again = wsl_proxy.detect(run=_never_run, now=lambda: 1010.0)
    assert again == wsl_proxy.WslProxy("Ubuntu", "/home/dima")

    calls.clear()
    wsl_proxy.detect(run=run, now=lambda: 1000.0 + wsl_proxy.CACHE_TTL_S + 1)
    assert calls, "an expired cache must probe again"


def test_a_null_cache_returns_none_without_running(monkeypatch, tmp_path):
    monkeypatch.setattr(wsl_proxy.os, "name", "nt")
    monkeypatch.delenv("RUTI_WSL_PROXY", raising=False)
    cache = tmp_path / "wsl-proxy.json"
    cache.write_text(json.dumps({"at": 1000.0, "distro": None, "home": None}), encoding="utf-8")
    monkeypatch.setattr(wsl_proxy, "CACHE_FILE", cache)

    assert wsl_proxy.detect(run=_never_run, now=lambda: 1010.0) is None


def test_disabled_by_env(monkeypatch):
    monkeypatch.setattr(wsl_proxy.os, "name", "nt")
    monkeypatch.setenv("RUTI_WSL_PROXY", "off")
    assert wsl_proxy.detect(run=_never_run) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows UNC path")
def test_usage_log_is_the_unc_share_path():
    expected = str(Path(r"\\wsl.localhost\Debian\home\dima\.local\state\ruti\usage.jsonl"))
    assert str(wsl_proxy.WslProxy("Debian", "/home/dima").usage_log) == expected


def test_usage_log_path_follows_the_override_then_the_distro(monkeypatch):
    monkeypatch.setattr(usage.wsl_proxy, "detect", lambda: wsl_proxy.WslProxy("D", "/home/x"))
    # conftest already replaced USAGE_LOG with a tmp file: an override always wins.
    assert usage.log_path() == usage.USAGE_LOG

    monkeypatch.setattr(usage, "USAGE_LOG", usage._DEFAULT_USAGE_LOG)
    assert usage.log_path() == wsl_proxy.WslProxy("D", "/home/x").usage_log

    monkeypatch.setattr(usage.wsl_proxy, "detect", lambda: None)
    assert usage.log_path() == usage._DEFAULT_USAGE_LOG


def test_restart_systemd_prepends_the_wsl_prefix(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return _completed(argv, 0, "", "")

    monkeypatch.setattr(doctor, "_wait_for_liveliness", lambda *a, **k: True)
    result = doctor._fix_proxy_restart_systemd(run=run, prefix=["wsl.exe", "-d", "Debian", "-e"])
    assert result == f"restarted {doctor.WSL_PROXY_UNIT}"
    assert calls == [
        ["wsl.exe", "-d", "Debian", "-e", "systemctl", "--user", "is-enabled", doctor.WSL_PROXY_UNIT],
        ["wsl.exe", "-d", "Debian", "-e", "systemctl", "--user", "restart", doctor.WSL_PROXY_UNIT],
    ]
