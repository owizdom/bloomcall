"""Helpers for building throwaway git repositories inside a test's tmp_path.

Loaded by path from tests/test_workspace.py and tests/test_runner.py. Standard library only.
"""
import hashlib
import json
import os
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = json.loads((HERE / "files.json").read_text())


def git_env(extra=None):
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent-home",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_ALLOW_PROTOCOL": "file",
    }
    if extra:
        env.update(extra)
    return env


def git(cwd, *args, check=True, input=None, env=None):
    proc = subprocess.run(
        ["git"] + list(args),
        cwd=str(cwd),
        env=git_env(env),
        input=input,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if check and proc.returncode != 0:
        raise AssertionError("git %s failed: %s" % (" ".join(args), proc.stderr.decode(errors="replace")))
    return proc


def out(cwd, *args, **kw):
    return git(cwd, *args, **kw).stdout.decode().strip()


def write_files(root, files):
    for rel, content in files.items():
        p = Path(root) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)


def make_repo(root, files=None, branch="main"):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    git(root, "init", "-q", "-b", branch)
    write_files(root, FILES if files is None else files)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "base")
    git(root, "status", "--porcelain")  # refresh the index stat cache once
    return root


def head(repo):
    return out(repo, "rev-parse", "HEAD")


def worktree_paths(repo):
    text = out(repo, "worktree", "list", "--porcelain")
    return [Path(line.split(" ", 1)[1]).resolve() for line in text.splitlines() if line.startswith("worktree ")]


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree_state(root):
    """Every file outside .git, as {relative path: sha256}, plus symlinks."""
    root = Path(root)
    state = {}
    for dirpath, dirnames, filenames in os.walk(str(root)):
        if ".git" in dirnames and Path(dirpath) == root:
            dirnames.remove(".git")
        for name in filenames:
            p = Path(dirpath) / name
            rel = str(p.relative_to(root))
            state[rel] = "link:" + os.readlink(str(p)) if p.is_symlink() else _digest(p)
    return state


def checkout_state(repo):
    """What 'the user's checkout is unchanged' means: files, index, HEAD, refs, status, stash."""
    repo = Path(repo)
    return {
        "head": out(repo, "rev-parse", "HEAD"),
        "refs": out(repo, "for-each-ref"),
        "index": _digest(repo / ".git" / "index"),
        "files": tree_state(repo),
        "status": out(repo, "status", "--porcelain=v1", "--ignored"),
        "stash": out(repo, "stash", "list"),
        "config": _digest(repo / ".git" / "config"),
    }


def gitdir_state(repo):
    """Content hash of every file inside .git, for 'no git mutation' during preflight."""
    gitdir = Path(repo) / ".git"
    state = {}
    for dirpath, _dirs, filenames in os.walk(str(gitdir)):
        for name in filenames:
            p = Path(dirpath) / name
            state[str(p.relative_to(gitdir))] = _digest(p)
    return state


def apply_to_clean_copy(repo, base, patch, dest):
    """Clone repo at base into dest and apply patch bytes there. Returns dest."""
    dest = Path(dest)
    git(dest.parent, "clone", "-q", "--no-hardlinks", str(repo), str(dest))
    git(dest, "checkout", "-q", base)
    git(dest, "apply", "--binary", input=patch)
    return dest


def dir_state(path):
    """Content hash of every file under path (used on a bare repository)."""
    state = {}
    for dirpath, _dirs, filenames in os.walk(str(path)):
        for name in filenames:
            p = Path(dirpath) / name
            state[str(p.relative_to(path))] = _digest(p)
    return state


def make_unsupported(kind, root):
    """Build a repository in one unsupported state whose working tree is otherwise clean."""
    root = Path(root)
    if kind == "bare":
        src = make_repo(root.parent / (root.name + "-src"))
        git(root.parent, "clone", "-q", "--bare", str(src), str(root))
        return root
    if kind == "unborn":
        root.mkdir(parents=True)
        git(root, "init", "-q", "-b", "main")
        return root
    repo = make_repo(root)
    if kind == "sparse":
        git(repo, "sparse-checkout", "init", "--cone")
        git(repo, "sparse-checkout", "set", "src")
    elif kind == "submodule":
        git(repo, "update-index", "--add", "--cacheinfo", "160000,%s,vendor/lib" % head(repo))
        (repo / ".gitmodules").write_text('[submodule "vendor/lib"]\n\tpath = vendor/lib\n\turl = ../lib\n')
        git(repo, "add", ".gitmodules")
        git(repo, "commit", "-q", "-m", "add submodule entry")
        (repo / "vendor" / "lib").mkdir(parents=True, exist_ok=True)
    elif kind == "lfs":
        (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
        (repo / "model.bin").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:%s\nsize 10\n" % ("0" * 64))
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "lfs")
    elif kind in ("merge", "cherry-pick", "revert"):
        marker = {"merge": "MERGE_HEAD", "cherry-pick": "CHERRY_PICK_HEAD", "revert": "REVERT_HEAD"}[kind]
        (repo / ".git" / marker).write_text(head(repo) + "\n")
    elif kind == "rebase":
        (repo / "src" / "util.py").write_text("def util():\n    return 2\n")
        git(repo, "commit", "-q", "-am", "second")
        (repo / "src" / "util.py").write_text("def util():\n    return 3\n")
        git(repo, "commit", "-q", "-am", "third")
        git(repo, "rebase", "-q", "-i", "HEAD~2", env={"GIT_SEQUENCE_EDITOR": "sed -i.bak 's/^pick/edit/'", "GIT_EDITOR": "true"})
    else:
        raise AssertionError(kind)
    git(repo, "status", "--porcelain")
    return repo
