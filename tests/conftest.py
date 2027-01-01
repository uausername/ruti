"""Keep every test away from the real state directory.

ruti's modules resolve their file paths at import time from %LOCALAPPDATA%\\ruti, which
on a working machine holds the live ledger, provider registry and usage log. A test
that appended a route event there would be counted in `ruti report` as real advice.
"""

from __future__ import annotations

import pytest

from ruti import (config, context_watch, delegate, flow, ledger, manager, modes,
                  openrouter, rankings, sessions, usage, wsl_proxy)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    # Most existing tests exercise Claude; do not inherit the invoking Codex host.
    for name in ("RUTI_HOST", "RUTI_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ledger, "LEDGER", tmp_path / "ledger.jsonl")
    # Run from inside the Codex sandbox, `config` decides at import that the state root is
    # read-only, and `record` then writes to an inbox in shared /tmp that the host moves
    # into the real ledger: on 08.12.2026 two suite runs put 108 test events there. Tests
    # behave as on the host wherever they run; those about the sandbox turn it on.
    sandbox = tmp_path / "sandbox"
    for module in (config, delegate, ledger):
        monkeypatch.setattr(module, "SANDBOXED", False)
    for module in (config, delegate):
        monkeypatch.setattr(module, "SANDBOX_ROOT", sandbox)
        monkeypatch.setattr(module, "WRITE_ROOT", tmp_path)
    monkeypatch.setattr(ledger, "INBOX", sandbox / "ledger-inbox.jsonl")
    # `current_session` falls back to the quota.json under this one.
    monkeypatch.setattr(ledger, "STATE_ROOT", tmp_path)
    monkeypatch.setattr(usage, "USAGE_LOG", tmp_path / "usage.jsonl")
    # Never ask the real WSL whether it runs the proxy: on a Windows machine where it
    # does, a test reaching doctor._fix_proxy_restart() would restart the live one.
    monkeypatch.setenv("RUTI_WSL_PROXY", "off")
    monkeypatch.setattr(wsl_proxy, "CACHE_FILE", tmp_path / "wsl-proxy.json")
    monkeypatch.setattr(delegate, "RUNNING_FILE", tmp_path / "running.json")
    monkeypatch.setattr(delegate, "LOG_DIR", tmp_path / "logs")
    (tmp_path / "logs").mkdir()

    # `doctor.cache()`/`cached()` re-import `STATE_ROOT` from `config` inside the
    # function on every call, so patching it here is enough for those two alone.
    monkeypatch.setattr(config, "STATE_ROOT", tmp_path)
    # Under WSL `quota.load` would also read the real Windows quota.json.
    from ruti import quota as _quota
    monkeypatch.setattr(_quota, "FOREIGN_QUOTA_FILES", [])
    # ensure_dirs/file_lock retain these independent import-time bindings.
    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(config, "LOCK_DIR", tmp_path / "locks")

    # `sessions.py` and `modes.py` are the opposite: each binds its own `SESSIONS_FILE`
    # name once at import time (`modes.py`'s own copy comes from `from .sessions
    # import SESSIONS_FILE`, a second binding the `config.STATE_ROOT` patch above does
    # not reach), so patching `config.STATE_ROOT` alone leaves both pointed at the real
    # machine's session state. Every test so far has dodged this by mocking
    # `modes.current` instead of calling `set_coding`/`set_council`/`set_jev` for real
    # -- worth closing outright rather than leaving as a trap for the next one that
    # doesn't.
    sessions_file = tmp_path / "sessions.json"
    monkeypatch.setattr(sessions, "SESSIONS_FILE", sessions_file)
    monkeypatch.setattr(modes, "SESSIONS_FILE", sessions_file)
    # Bound at import time like `SESSIONS_FILE`, and written by every `statusline.main()`.
    monkeypatch.setattr(context_watch, "CONTEXT_FILE", tmp_path / "context.json")
    # Without this a real `ruti defaults set wait=on` on the machine running the suite
    # would switch wait mode on inside every test that reads `modes.current()`.
    monkeypatch.setattr(modes, "DEFAULTS_FILE", tmp_path / "mode-defaults.json")
    # Handoffs and their launcher scripts; a test must never leave one where a real
    # session's Stop hook could pick it up.
    monkeypatch.setattr(flow, "FLOW_DIR", tmp_path / "flow")
    # Absent by default, so trust reads as "cannot tell" instead of whatever the real
    # ~/.claude.json on the machine running the suite happens to say.
    monkeypatch.setattr(flow, "CLAUDE_CONFIG", tmp_path / "claude.json")
    # Coding mode is on by default, so `router.rank` asks OpenRouter for the language
    # rankings. An empty URL makes `urlopen` refuse at once (ValueError, which the
    # module reads as "unreachable") -- no test waits on the network, and a test that
    # replaces `urlopen` itself still sees the query string it expects.
    monkeypatch.setattr(rankings, "RANKINGS_URL", "")
    monkeypatch.setattr(rankings, "RANKINGS_CACHE", tmp_path / "openrouter-rankings.json")
    monkeypatch.setattr(rankings, "HINTS_FILE", tmp_path / "rankings-hints.json")
    # Read by the prompt hook's rankings hint; the real one would make the hint depend
    # on whatever the machine running the suite last downloaded.
    monkeypatch.setattr(openrouter, "CATALOG_CACHE", tmp_path / "openrouter-catalog.json")
    # `prompt_context` looks for a session's transcript under Claude Code's config folder;
    # the real one holds this machine's live sessions.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))

    # Written by every `statusline.main()` and by the prompt hook's seat hint.
    monkeypatch.setattr(manager, "SEATS_FILE", tmp_path / "seats.json")
    return tmp_path


PARETO = {
    "provider": "openrouter", "alias": "pareto-code",
    "model": "openrouter/openrouter/pareto-code", "env_var": "RUTI_OPENROUTER_KEY_1",
    "supports_tools": True, "free": False, "coding": True, "context_window": 2_000_000,
    "enabled": True,
}
FREE_ROUTER = {
    "provider": "openrouter", "alias": "free", "model": "openrouter/openrouter/free",
    "env_var": "RUTI_OPENROUTER_KEY_1", "supports_tools": True, "free": True,
    "coding": False, "context_window": 200_000, "enabled": True,
}
INKLING = {
    "provider": "openrouter", "alias": "inkling-small",
    "model": "openrouter/thinkingmachines/inkling-small:free",
    "env_var": "RUTI_OPENROUTER_KEY_1", "supports_tools": True, "free": True,
    "coding": False, "context_window": 1_048_576, "enabled": True,
}
GEMINI = {
    "provider": "gemini", "alias": "gemini-flash-lite",
    "model": "gemini/gemini-2.5-flash-lite", "env_var": "RUTI_GEMINI_KEY_1",
    "supports_tools": True, "enabled": True,  # no price on record
}


@pytest.fixture
def registry(monkeypatch):
    from ruti import providers

    records = [dict(PARETO), dict(FREE_ROUTER), dict(INKLING), dict(GEMINI)]
    monkeypatch.setattr(providers, "load_registry",
                        lambda: {"version": 1, "providers": records})
    return records
