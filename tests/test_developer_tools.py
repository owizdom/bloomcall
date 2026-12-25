"""Rulings 62 and 64: sandboxed children get the real git, not the xcrun launcher, first on PATH.

On macOS /usr/bin/git and friends are xcrun launchers that cache their lookup in the user's temp
directory. The sandbox denies that write, so every call re-ran xcodebuild to find the tool, which
made git-heavy test suites hang (found in Experiment 3). The fix resolves the developer directory
once outside the sandbox and puts its usr/bin ahead of /usr/bin for the agent and the test command.
"""

import os
from pathlib import Path

import pytest


@pytest.fixture
def mods():
    from bloomcall import runner, sandbox
    return runner, sandbox


def make_ws(tmp_path):
    from bloomcall.contracts import Workspace
    for name in ("tree", "home", "config", "tmp"):
        (tmp_path / name).mkdir()
    return Workspace(root=tmp_path / "tree", home=tmp_path / "home", config=tmp_path / "config", tmp=tmp_path / "tmp")


@pytest.mark.macos_only
def test_developer_bin_is_usr_bin_under_the_selected_developer_directory(mods, tmp_path, monkeypatch):
    _runner, sandbox = mods
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    assert sandbox.developer_bin() == str(dev / "usr" / "bin")


@pytest.mark.parametrize("answer", [None, "", "relative/path", "/nonexistent/Developer"])
def test_developer_bin_is_none_when_there_is_no_usable_developer_directory(mods, monkeypatch, answer):
    _runner, sandbox = mods
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: answer)
    assert sandbox.developer_bin() is None


def test_developer_dir_survives_a_missing_or_failing_xcode_select(mods, monkeypatch):
    _runner, sandbox = mods

    def boom(*a, **k):
        raise OSError("no xcode-select here")

    monkeypatch.setattr(sandbox.subprocess, "run", boom)
    assert sandbox._developer_dir() is None


def _dev_with_git_and_python(tmp_path):
    dev = tmp_path / "Developer"
    bindir = dev / "usr" / "bin"
    bindir.mkdir(parents=True)
    for name in ("git", "python3"):
        (bindir / name).write_text("#!/bin/sh\n")
        (bindir / name).chmod(0o755)
    return dev, bindir


@pytest.mark.macos_only
def test_child_path_puts_only_git_first(mods, tmp_path, monkeypatch):
    """Ruling 64: the real git goes first through a one-entry directory, so the developer
    directory's python3 and other tools never shadow the user's own."""
    runner, sandbox = mods
    dev, bindir = _dev_with_git_and_python(tmp_path)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    ws = make_ws(tmp_path)
    env = runner._base_env(ws)
    first, *rest = env["PATH"].split(os.pathsep)
    assert rest == ["/usr/bin", "/bin"]
    assert sorted(os.listdir(first)) == ["git"]
    assert os.path.realpath(os.path.join(first, "git")) == os.path.realpath(str(bindir / "git"))
    assert str(bindir) not in env["PATH"].split(os.pathsep)


def test_the_users_python_still_comes_first(mods, tmp_path, monkeypatch):
    """Ruling 64: found when the developer directory's python3 replaced the user's."""
    import shutil
    runner, sandbox = mods
    dev, _bindir = _dev_with_git_and_python(tmp_path)
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "python3").write_text("#!/bin/sh\n")
    (mine / "python3").chmod(0o755)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    monkeypatch.setenv("PATH", os.pathsep.join([str(mine), "/usr/bin"]))
    env = runner._base_env(make_ws(tmp_path))
    assert shutil.which("python3", path=env["PATH"]) == str(mine / "python3")


def test_no_git_directory_when_the_developer_directory_has_no_git(mods, tmp_path, monkeypatch):
    runner, sandbox = mods
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert runner._base_env(make_ws(tmp_path))["PATH"] == "/usr/bin:/bin"


def test_child_path_is_unchanged_without_a_developer_directory(mods, tmp_path, monkeypatch):
    runner, sandbox = mods
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: None)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert runner._base_env(make_ws(tmp_path))["PATH"] == "/usr/bin:/bin"


@pytest.mark.macos_only
def test_the_sandbox_lets_children_read_the_developer_bin(mods, tmp_path, monkeypatch):
    _runner, sandbox = mods
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    dirs = sandbox._tool_dirs(os.path.realpath(str(tmp_path / "nohome")))
    assert os.path.realpath(str(dev / "usr" / "bin")) in dirs


def test_git_resolves_to_a_real_binary_not_the_launcher_on_this_mac(mods):
    """Live on this machine: with a developer directory selected, the first git on the child's
    PATH is not /usr/bin/git."""
    _runner, sandbox = mods
    devbin = sandbox.developer_bin()
    if devbin is None:
        assert not Path("/usr/bin/xcode-select").exists() or sandbox._developer_dir() is None
        return
    assert Path(devbin, "git").exists() or not Path("/usr/bin/git").exists()
    assert devbin != "/usr/bin"
