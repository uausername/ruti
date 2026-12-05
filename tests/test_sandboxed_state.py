import json
import os
import sys

import pytest

from ruti import config, ledger


def _line(event="route"):
    return json.dumps({"event": event, "at": 1.0})


@pytest.fixture
def paths(tmp_path, monkeypatch):
    state = tmp_path / "state"
    sandbox = tmp_path / "ruti-x" / "sandbox"
    for mod in (config, ledger):
        monkeypatch.setattr(mod, "SANDBOXED", False)
    monkeypatch.setattr(config, "STATE_ROOT", state)
    monkeypatch.setattr(config, "SANDBOX_ROOT", sandbox)
    monkeypatch.setattr(config, "LOG_DIR", sandbox / "logs")
    monkeypatch.setattr(config, "LOCK_DIR", sandbox / "locks")
    monkeypatch.setattr(ledger, "LEDGER", state / "ledger.jsonl")
    monkeypatch.setattr(ledger, "INBOX", sandbox / "ledger-inbox.jsonl")
    return state, sandbox


def test_record_sandboxed_goes_to_inbox(paths, monkeypatch):
    state, sandbox = paths
    monkeypatch.setattr(config, "SANDBOXED", True)
    monkeypatch.setattr(ledger, "SANDBOXED", True)
    ledger.record("route", recommended="free")
    assert not ledger.LEDGER.exists()
    entry = json.loads(ledger.INBOX.read_text(encoding="utf-8"))
    assert entry["sandboxed"] is True and entry["event"] == "route"
    assert [e["event"] for e in ledger.read_events()] == ["route"]
    assert not state.exists()


def test_ingest_moves_valid_lines_and_drops_junk(paths):
    state, sandbox = paths
    sandbox.mkdir(parents=True)
    if sys.platform != "win32":
        sandbox.chmod(0o700)
    ledger.INBOX.write_text("\n".join([_line("a"), "not json", '{"no":"event"}', "[1]",
                                       _line("b")]) + "\n", encoding="utf-8")
    assert ledger.ingest_inbox() == 2
    assert [e["event"] for e in ledger.read_events()] == ["a", "b"]
    assert not ledger.INBOX.exists()
    assert not ledger.INBOX.with_suffix(".jsonl.ingesting").exists()


def test_ingest_refuses_symlinked_inbox(paths, tmp_path):
    state, sandbox = paths
    sandbox.mkdir(parents=True)
    real = tmp_path / "real.jsonl"
    real.write_text(_line() + "\n", encoding="utf-8")
    try:
        os.symlink(real, ledger.INBOX)
    except OSError:
        pytest.skip("symlinks need privileges here")
    assert ledger.ingest_inbox() == 0
    assert not ledger.LEDGER.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_ingest_refuses_world_writable_parent(paths):
    state, sandbox = paths
    sandbox.mkdir(parents=True)
    sandbox.chmod(0o777)
    ledger.INBOX.write_text(_line() + "\n", encoding="utf-8")
    assert ledger.ingest_inbox() == 0
    assert not ledger.LEDGER.exists()


def test_ensure_dirs_sandboxed_never_creates_state_root(paths, monkeypatch):
    state, sandbox = paths
    monkeypatch.setattr(config, "SANDBOXED", True)
    config.ensure_dirs()
    assert not state.exists()
    assert (sandbox / "logs").is_dir() and (sandbox / "locks").is_dir()
