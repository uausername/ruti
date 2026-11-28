"""Reading a Windows worktree from Linux, and saying when git could not read at all.

A worktree made on Windows leaves a `.git` file naming its real git dir as `C:/...`;
Linux git cannot resolve that path, so every measurement comes back empty and the run
is recorded `ok` with `files_changed == []` although the delegate really edited files.
`_windows_gitdir_env` translates the drive onto `/mnt/<drive>` so git can read it, and
`changes_measured` records the case where even that fails, so an empty list is not
mistaken for "nothing changed".
"""

from __future__ import annotations

import shutil

import pytest

from ruti import delegate


def test_translates_a_windows_gitdir_file(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate.sys, "platform", "linux")
    directory = tmp_path / "wt"
    directory.mkdir()
    (directory / ".git").write_text("gitdir: C:/x/.git/worktrees/wt\n", encoding="utf-8")
    mnt_root = str(tmp_path / "mnt")
    (tmp_path / "mnt" / "c" / "x" / ".git" / "worktrees" / "wt").mkdir(parents=True)

    env = delegate._windows_gitdir_env(directory, mnt_root=mnt_root)

    assert env == {
        "GIT_DIR": f"{mnt_root}/c/x/.git/worktrees/wt",
        "GIT_WORK_TREE": str(directory),
    }


def test_returns_none_off_linux(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate.sys, "platform", "win32")
    directory = tmp_path / "wt"
    directory.mkdir()
    (directory / ".git").write_text("gitdir: C:/x/.git/worktrees/wt\n", encoding="utf-8")
    assert delegate._windows_gitdir_env(directory) is None


def test_returns_none_when_git_is_a_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate.sys, "platform", "linux")
    directory = tmp_path / "wt"
    (directory / ".git").mkdir(parents=True)
    assert delegate._windows_gitdir_env(directory) is None


def test_returns_none_for_a_posix_gitdir(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate.sys, "platform", "linux")
    directory = tmp_path / "wt"
    directory.mkdir()
    (directory / ".git").write_text("gitdir: /home/x/.git/worktrees/wt\n", encoding="utf-8")
    assert delegate._windows_gitdir_env(directory) is None


def test_returns_none_when_the_translated_directory_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate.sys, "platform", "linux")
    directory = tmp_path / "wt"
    directory.mkdir()
    (directory / ".git").write_text("gitdir: C:/x/.git/worktrees/wt\n", encoding="utf-8")
    mnt_root = str(tmp_path / "mnt")
    # The target is never created, so the translation cannot be trusted.
    assert delegate._windows_gitdir_env(directory, mnt_root=mnt_root) is None


def test_translates_a_backslash_gitdir(tmp_path, monkeypatch):
    monkeypatch.setattr(delegate.sys, "platform", "linux")
    directory = tmp_path / "wt"
    directory.mkdir()
    (directory / ".git").write_text(
        "gitdir: D:\\repo\\.git\\worktrees\\wt\n", encoding="utf-8")
    mnt_root = str(tmp_path / "mnt")
    (tmp_path / "mnt" / "d" / "repo" / ".git" / "worktrees" / "wt").mkdir(parents=True)

    env = delegate._windows_gitdir_env(directory, mnt_root=mnt_root)

    assert env is not None
    assert env["GIT_DIR"] == f"{mnt_root}/d/repo/.git/worktrees/wt"
    assert env["GIT_WORK_TREE"] == str(directory)


def test_summary_flags_an_unmeasured_run():
    unmeasured = delegate.Outcome(model_requested="x", changes_measured=False).summary()
    assert unmeasured["changes_measured"] is False
    assert "not measured" in unmeasured["warning"]

    measured = delegate.Outcome(model_requested="x").summary()
    assert measured["changes_measured"] is True
    assert "warning" not in measured


def test_git_readable_is_false_outside_a_repository(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    assert delegate._git_readable(tmp_path) is False
