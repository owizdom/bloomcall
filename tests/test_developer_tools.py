"""Ruling 62: sandboxed children get the developer tools' real binaries first on PATH.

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


def test_child_path_starts_with_the_developer_bin(mods, tmp_path, monkeypatch):
    runner, sandbox = mods
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = runner._base_env(make_ws(tmp_path))
    assert env["PATH"].split(os.pathsep) == [str(dev / "usr" / "bin"), "/usr/bin", "/bin"]


def test_child_path_is_not_given_the_developer_bin_twice(mods, tmp_path, monkeypatch):
    runner, sandbox = mods
    dev = tmp_path / "Developer"
    (dev / "usr" / "bin").mkdir(parents=True)
    devbin = str(dev / "usr" / "bin")
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: str(dev))
    monkeypatch.setenv("PATH", os.pathsep.join(["/opt/tools", devbin, "/usr/bin"]))
    env = runner._base_env(make_ws(tmp_path))
    assert env["PATH"].split(os.pathsep) == [devbin, "/opt/tools", "/usr/bin"]


def test_child_path_is_unchanged_without_a_developer_directory(mods, tmp_path, monkeypatch):
    runner, sandbox = mods
    monkeypatch.setattr(sandbox, "_developer_dir", lambda: None)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    assert runner._base_env(make_ws(tmp_path))["PATH"] == "/usr/bin:/bin"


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
