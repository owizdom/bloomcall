"""Run storage: private directories, atomic record and patch files (draft 1 sections 4.11, 4.12)."""
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any, List, Mapping

from .contracts import BloomError

_RUN_ID = re.compile(r"[0-9a-f]{32}")
RECORD_NAME = "run.json"
PATCH_NAME = "change.patch"


def _fail() -> BloomError:
    return BloomError("storage_failed")


def _sync_directory(path: str) -> None:
    """Flush a directory entry change where the platform allows it."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _private_mkdir(path: str) -> None:
    os.mkdir(path, 0o700)
    os.chmod(path, 0o700)


def _make_state_root(root: str) -> None:
    """Create the state root and any missing ancestors as 0700 directories."""
    missing = []  # type: List[str]
    probe = root
    while not os.path.lexists(probe):
        missing.append(probe)
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    for path in reversed(missing):
        try:
            _private_mkdir(path)
        except FileExistsError:
            pass


def _check_state_root(root: str) -> None:
    info = os.stat(root)
    if not stat.S_ISDIR(info.st_mode):
        raise _fail()
    if info.st_uid != os.geteuid():
        raise _fail()
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise _fail()


def create_run(state_root: Path, run_id: str) -> Path:
    """Create RUN_DIR (0700) under the state root; refuse reuse, symlinks and open roots."""
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id):
        raise _fail()
    root = os.fspath(state_root)
    run_dir = os.path.join(root, run_id)
    try:
        _make_state_root(root)
        _check_state_root(root)
        os.mkdir(run_dir, 0o700)  # raises FileExistsError for a directory, file or symlink
        os.chmod(run_dir, 0o700)
        _sync_directory(root)
    except BloomError:
        raise
    except OSError:
        raise _fail() from None
    return Path(run_dir)


def _atomic_write(run_dir: Path, name: str, data: bytes) -> None:
    directory = os.fspath(run_dir)
    tmp_path = None
    try:
        if os.path.islink(directory) or not os.path.isdir(directory):
            raise _fail()
        fd, tmp_path = tempfile.mkstemp(prefix="." + name + ".", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, os.path.join(directory, name))
        tmp_path = None
        _sync_directory(directory)
    except BloomError:
        raise
    except Exception:
        raise _fail() from None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def store_record(run_dir: Path, record: Mapping[str, Any]) -> None:
    """Write run.json: UTF-8, sorted keys, two-space indent, trailing newline."""
    try:
        text = json.dumps(dict(record), sort_keys=True, indent=2, allow_nan=False) + "\n"
        data = text.encode("utf-8")
    except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
        raise _fail() from None
    _atomic_write(run_dir, RECORD_NAME, data)


def store_patch(run_dir: Path, patch: bytes) -> None:
    """Write change.patch with the exact bytes."""
    if not isinstance(patch, (bytes, bytearray)):
        raise _fail()
    _atomic_write(run_dir, PATCH_NAME, bytes(patch))
