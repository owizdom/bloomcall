"""Repository preflight, per-attempt worktrees, candidate capture, apply and removal.

Spec 0009 sections 4.4, 4.5 and 4.7 and RULINGS 39 to 41. Every Git call runs with hooks and
core.fsmonitor disabled, with optional locks off, and never runs a worktree-wide prune. The
developer's index, HEAD, refs and object store are never written by inspect, capture or apply
(apply writes working files only); create and remove touch only this attempt's worktree
administration entry.
"""
import hashlib
import os
import posixpath
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Tuple

from .sandbox import release_forward
from .contracts import (BloomError, Candidate, Repository, Workspace, ensure_state_root,
                        exclusive_lock)

GIT_TIMEOUT = 300

_ENV_KEEP = ("PATH", "HOME", "XDG_CONFIG_HOME", "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
             "USER", "LOGNAME", "TMPDIR")

_SAFE_CONFIG = [
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.untrackedCache=false",
    "-c", "core.quotePath=false",
    "-c", "gc.auto=0",
    "-c", "maintenance.auto=false",
    "-c", "diff.external=",
    "-c", "diff.noprefix=false",
    "-c", "diff.mnemonicPrefix=false",
    "-c", "color.ui=false",
]

_NON_SOURCE_DIRS = frozenset(["test", "tests", "spec", "specs", "fixtures", "docs", "__pycache__"])
_NON_SOURCE_SUFFIXES = frozenset(
    ".csv .gif .ico .jpeg .jpg .json .lock .md .pdf .pkl .png "
    ".rst .svg .toml .txt .webp .xml .yaml .yml".split()
)
_ARMS = ("d", "c")

# Ruling 46 and 47: what create_workspace saw, keyed by the tree path: the exact bytes of the
# tree's .git entry and the worktree's administration directory.
_RECORDS = {}  # type: Dict[str, Tuple[bytes, Path]]


# ------------------------------------------------------------------ git plumbing


def _git_env(extra: Optional[Dict[str, str]] = None, isolated: bool = False) -> Dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env.setdefault("PATH", "/usr/bin:/bin")
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1" if isolated else "0"
    if isolated:
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    if extra:
        env.update(extra)
    return env


def _git(cwd, args: List[str], env: Optional[Dict[str, str]] = None,
         data: Optional[bytes] = None, isolated: bool = False) -> "subprocess.CompletedProcess":
    argv = ["git", "--no-pager"] + _SAFE_CONFIG + list(args)
    try:
        return subprocess.run(
            argv, cwd=str(cwd), env=_git_env(env, isolated), input=data,
            stdin=None if data is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=GIT_TIMEOUT,
        )
    except FileNotFoundError:
        if not Path(str(cwd)).is_dir():
            raise
        raise BloomError("git_missing") from None
    except subprocess.TimeoutExpired:
        raise BloomError("workspace_failed") from None


def _text(proc) -> str:
    return proc.stdout.decode("utf-8", "replace").strip()


def _git_dirs(root: Path, isolated: bool = False) -> Tuple[Path, Path]:
    """(absolute git dir, absolute common dir) for the repository at root."""
    proc = _git(root, ["rev-parse", "--absolute-git-dir"], isolated=isolated)
    if proc.returncode != 0:
        raise BloomError("workspace_failed")
    gitdir = Path(_text(proc))
    proc = _git(root, ["rev-parse", "--git-common-dir"], isolated=isolated)
    if proc.returncode != 0:
        raise BloomError("workspace_failed")
    common = Path(_text(proc))
    if not common.is_absolute():
        common = Path(os.path.normpath(str(root / common)))
    return gitdir, common


# ------------------------------------------------------------------ preflight


def _is_unsupported(root: Path, gitdir: Path) -> bool:
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD",
                   "rebase-merge", "rebase-apply"):
        if (gitdir / marker).exists():
            return True
    proc = _git(root, ["config", "--type=bool", "--get", "core.sparseCheckout"])
    if proc.returncode == 0 and _text(proc) == "true":
        return True
    proc = _git(root, ["ls-files", "--stage", "-z"])
    if proc.returncode != 0:
        raise BloomError("workspace_failed")
    for entry in proc.stdout.split(b"\0"):
        if entry.startswith(b"160000 "):
            return True
    proc = _git(root, ["ls-tree", "-r", "-z", "--name-only", "HEAD"])
    if proc.returncode != 0:
        raise BloomError("workspace_failed")
    for name in proc.stdout.split(b"\0"):
        if name == b".gitattributes" or name.endswith(b"/.gitattributes"):
            blob = _git(root, ["cat-file", "blob", "HEAD:" + name.decode("utf-8", "surrogateescape")])
            if blob.returncode == 0 and b"filter=lfs" in blob.stdout:
                return True
    info = gitdir / "info" / "attributes"
    try:
        if b"filter=lfs" in info.read_bytes():
            return True
    except OSError:
        pass
    return False


def _status_dirty(root: Path) -> bool:
    proc = _git(root, ["status", "--porcelain=v1", "-z", "--untracked-files=normal",
                       "--ignore-submodules=none"])
    if proc.returncode != 0:
        raise BloomError("workspace_failed")
    return bool(proc.stdout)


def inspect_repository(cwd: Path) -> Repository:
    cwd = Path(cwd)
    try:
        proc = _git(cwd, ["rev-parse", "--is-inside-work-tree", "--is-bare-repository"])
    except FileNotFoundError:
        raise BloomError("not_repository") from None
    if proc.returncode != 0:
        raise BloomError("not_repository")
    lines = _text(proc).splitlines()
    if len(lines) != 2:
        raise BloomError("workspace_failed")
    if lines[1] == "true" or lines[0] != "true":
        raise BloomError("unsupported_repository")
    proc = _git(cwd, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        raise BloomError("workspace_failed")
    root = Path(_text(proc))
    proc = _git(root, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])
    if proc.returncode != 0:
        raise BloomError("unsupported_repository")
    base = _text(proc)
    if len(base) != 40:
        raise BloomError("unsupported_repository")
    gitdir, _common = _git_dirs(root)
    if _is_unsupported(root, gitdir):
        raise BloomError("unsupported_repository")
    if _status_dirty(root):
        raise BloomError("dirty_repository")
    return Repository(root=root, base=base)


# ------------------------------------------------------------------ worktrees


def _private_mkdir(path: Path) -> None:
    path.mkdir(mode=0o700)
    os.chmod(str(path), 0o700)


def _repo_lock(repo: Repository):
    """Per-repository lock under the state root: serialises worktree add and remove (spec 0013)."""
    state = ensure_state_root()
    digest = hashlib.sha256(os.path.realpath(str(repo.root)).encode("utf-8")).hexdigest()
    return exclusive_lock(state, "locks", digest + ".lock")


def create_workspace(repo: Repository, run_dir: Path, arm: str) -> Workspace:
    if arm not in _ARMS:
        raise BloomError("workspace_failed")
    run_dir = Path(run_dir)
    base_dir = run_dir / arm
    ws = Workspace(root=base_dir / "tree", home=base_dir / "home",
                   config=base_dir / "config", tmp=base_dir / "tmp")
    try:
        _private_mkdir(base_dir)
        for p in (ws.home, ws.config, ws.tmp):
            _private_mkdir(p)
        with _repo_lock(repo):
            proc = _git(repo.root, ["worktree", "add", "-q", "--detach", str(ws.root), repo.base])
        if proc.returncode != 0 or not ws.root.is_dir():
            raise BloomError("workspace_failed")
        _record(ws)
    except BaseException as exc:
        try:
            remove_workspace(repo, ws)
        except Exception:
            pass
        if isinstance(exc, OSError):
            raise BloomError("workspace_failed") from None
        raise
    return ws


def _record(ws: Workspace) -> None:
    dot = Path(ws.root) / ".git"
    data = dot.read_bytes()
    text = data.decode("utf-8", "replace")
    if not text.startswith("gitdir:"):
        raise BloomError("workspace_failed")
    admin = Path(text.split(":", 1)[1].strip())
    _RECORDS[str(ws.root)] = (data, admin)


def _rmtree(path: Path) -> None:
    def onerror(func, p, _exc):
        try:
            os.chmod(os.path.dirname(p), 0o700)
            os.chmod(p, 0o700)
            func(p)
        except OSError:
            pass

    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(str(path), onerror=onerror)


def remove_workspace(repo: Repository, workspace: Workspace) -> None:
    release_forward(workspace)
    root = Path(workspace.root)
    recorded = _RECORDS.get(str(root))
    admin = recorded[1] if recorded else None
    try:
        with _repo_lock(repo):
            if recorded is None:
                _rmtree(root)
            elif root.exists() or admin is not None:
                proc = None
                if _tree_entry_intact(root, recorded[0]):
                    proc = _git(repo.root, ["worktree", "remove", "--force", str(root)])
                if proc is None or proc.returncode != 0:
                    _rmtree(root)
                    _drop_admin(repo, admin, root, trusted=True)
            for p in (workspace.home, workspace.config, workspace.tmp):
                _rmtree(Path(p))
            try:
                os.rmdir(str(root.parent))
            except OSError:
                pass
    except BloomError:
        raise BloomError("cleanup_failed") from None
    except OSError:
        raise BloomError("cleanup_failed") from None
    for p in (root, workspace.home, workspace.config, workspace.tmp):
        if os.path.lexists(str(p)):
            raise BloomError("cleanup_failed")
    if recorded is None:
        if _still_listed(repo, root):
            raise BloomError("cleanup_failed")
    elif admin is not None and os.path.lexists(str(admin)):
        raise BloomError("cleanup_failed")
    _RECORDS.pop(str(root), None)


def _still_listed(repo: Repository, root: Path) -> bool:
    proc = _git(repo.root, ["worktree", "list", "--porcelain", "-z"])
    if proc.returncode != 0:
        raise BloomError("cleanup_failed")
    target = os.path.realpath(str(root))
    candidates = {str(root), target, os.path.join(os.path.realpath(str(root.parent)), root.name)}
    for field in proc.stdout.split(b"\0"):
        if field.startswith(b"worktree "):
            listed = field[9:].decode("utf-8", "surrogateescape")
            if listed in candidates or os.path.realpath(listed) == target \
                    or os.path.join(os.path.realpath(os.path.dirname(listed)),
                                    os.path.basename(listed)) in candidates:
                return True
    return False


def _tree_entry_intact(root: Path, data: bytes) -> bool:
    dot = root / ".git"
    try:
        return (dot.is_file() and not dot.is_symlink() and dot.read_bytes() == data)
    except OSError:
        return False


def _drop_admin(repo: Repository, admin: Optional[Path], root: Path,
                trusted: bool = False) -> None:
    """Delete this attempt's own worktree administration entry, and nothing else.

    A trusted admin path is the one recorded at creation; it is deleted by path and the stale
    registration is then dropped by name, without reading anything the agent could have written.
    """
    if admin is None or not os.path.lexists(str(admin)):
        return
    _gitdir, common = _git_dirs(repo.root)
    try:
        inside = (admin.resolve().parent == (common / "worktrees").resolve())
        pointer = (admin / "gitdir").read_text().strip()
    except OSError:
        if trusted and admin.parent.resolve() == (common / "worktrees").resolve():
            _rmtree(admin)
        return
    if inside and (trusted or os.path.realpath(pointer) == os.path.realpath(str(root / ".git"))):
        _rmtree(admin)


# ------------------------------------------------------------------ candidate capture


def is_source(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if not parts:
        return False
    if any(part in _NON_SOURCE_DIRS for part in parts[:-1]):
        return False
    name = parts[-1]
    suffix = posixpath.splitext(name)[1].lower()
    if suffix in _NON_SOURCE_SUFFIXES:
        return False
    stem = posixpath.splitext(name)[0] if suffix else name
    if name.startswith("test_") or stem.endswith("_test"):
        return False
    return True


def _check_path(rel: str) -> None:
    if rel.startswith("/"):
        raise BloomError("candidate_invalid")
    parts = rel.split("/")
    if any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
        raise BloomError("candidate_invalid")


def capture_candidate(repo: Repository, workspace: Workspace) -> Candidate:
    root = Path(workspace.root)
    recorded = _RECORDS.get(str(root))
    if recorded is None or not _tree_entry_intact(root, recorded[0]):
        raise BloomError("candidate_invalid")
    _gitdir, common = _git_dirs(root, isolated=True)
    scratch = tempfile.mkdtemp(prefix="bloomcall-capture-")
    try:
        objects = os.path.join(scratch, "objects")
        os.mkdir(objects)
        env = {
            "GIT_INDEX_FILE": os.path.join(scratch, "index"),
            "GIT_OBJECT_DIRECTORY": objects,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(common / "objects"),
        }

        def run(args, data=None):
            proc = _git(root, args, env=env, data=data, isolated=True)
            if proc.returncode != 0:
                raise BloomError("workspace_failed")
            return proc

        run(["read-tree", repo.base])
        run(["add", "-A", "--", "."])
        raw = run(["diff", "--cached", "--raw", "-z", "--no-renames", "--no-ext-diff",
                   "--no-textconv", "--full-index", repo.base]).stdout
        paths = []  # type: List[str]
        sources = []  # type: List[str]
        fields = raw.split(b"\0")
        i = 0
        while i + 1 < len(fields) and fields[i]:
            meta = fields[i].decode("ascii", "replace").lstrip(":").split()
            name = fields[i + 1]
            i += 2
            if len(meta) < 5:
                raise BloomError("workspace_failed")
            old_mode, new_mode, old_sha, new_sha, status = meta[:5]
            try:
                rel = name.decode("utf-8")
            except UnicodeDecodeError:
                raise BloomError("candidate_invalid") from None
            _check_path(rel)
            if new_mode not in ("000000", "100644", "100755"):
                raise BloomError("candidate_invalid")
            if status[0] not in "AMD":
                raise BloomError("candidate_invalid")
            paths.append(rel)
            mode_only = status[0] == "M" and old_sha == new_sha
            if is_source(rel) and not mode_only:
                sources.append(rel)
        key = lambda s: s.encode("utf-8")
        patch = b""
        if paths:
            patch = run(["diff", "--cached", "--binary", "--full-index", "--no-renames",
                         "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
                         repo.base]).stdout
        return Candidate(patch=patch, paths=tuple(sorted(paths, key=key)),
                         source_paths=tuple(sorted(sources, key=key)))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


# ------------------------------------------------------------------ apply


def apply_candidate(repo: Repository, candidate: Candidate) -> None:
    root = Path(repo.root)
    proc = _git(root, ["rev-parse", "--verify", "-q", "HEAD^{commit}"])
    if proc.returncode != 0 or _text(proc) != repo.base:
        raise BloomError("checkout_changed")
    if _status_dirty(root):
        raise BloomError("checkout_changed")
    if not candidate.patch:
        return
    args = ["apply", "--binary", "--whitespace=nowarn"]
    if _git(root, args + ["--check"], data=candidate.patch).returncode != 0:
        raise BloomError("apply_failed")
    if _git(root, args, data=candidate.patch).returncode != 0:
        raise BloomError("apply_failed")


__all__ = ["inspect_repository", "create_workspace", "capture_candidate", "is_source",
           "apply_candidate", "remove_workspace"]
