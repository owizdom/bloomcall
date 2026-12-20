"""Track 4a tests: bloomcall.records (spec 0009, draft 1 sections 4.11 and 4.12).

Real files in tmp_path; no git, no subprocess, no network. bloomcall.records is imported lazily so a
missing module fails each test on its own.
"""
import importlib
import json
import os
import stat
from pathlib import Path

import pytest

RUN_ID = "0123456789abcdef0123456789abcdef"


def records():
    return importlib.import_module("bloomcall.records")


def storage_failed():
    return importlib.import_module("bloomcall.contracts").BloomError


def mode(path):
    return stat.S_IMODE(os.stat(str(path)).st_mode)


@pytest.fixture
def umask0():
    old = os.umask(0)
    try:
        yield
    finally:
        os.umask(old)


def sample():
    return {"schema_version": 1, "run_id": RUN_ID, "state": "finished", "z": [1, 2], "a": {"b": None, "a": True},
            "cost": {"known_microusd": 140}, "name": "plain"}


def expected_bytes(rec):
    return (json.dumps(rec, sort_keys=True, indent=2) + "\n").encode("utf-8")


def run_dir(tmp_path):
    return records().create_run(tmp_path / "state" / "runs", RUN_ID)


# ---------------------------------------------------------------- create_run


def test_create_run_returns_the_run_directory_under_the_state_root(tmp_path):
    root = tmp_path / "state" / "runs"
    out = records().create_run(root, RUN_ID)
    assert Path(out) == root / RUN_ID
    assert (root / RUN_ID).is_dir() and not (root / RUN_ID).is_symlink()


def test_create_run_makes_private_directories_whatever_the_umask(tmp_path, umask0):
    root = tmp_path / "state" / "runs"
    records().create_run(root, RUN_ID)
    assert mode(root / RUN_ID) == 0o700
    assert mode(root) == 0o700


def test_create_run_into_an_existing_private_state_root(tmp_path):
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    os.chmod(str(root), 0o700)
    records().create_run(root, RUN_ID)
    assert (root / RUN_ID).is_dir()


def test_create_run_refuses_a_preexisting_run_id_and_leaves_it_alone(tmp_path):
    root = tmp_path / "runs"
    first = records().create_run(root, RUN_ID)
    (Path(first) / "run.json").write_text("keep me")
    with pytest.raises(storage_failed()) as exc:
        records().create_run(root, RUN_ID)
    assert exc.value.code == "storage_failed"
    assert (Path(first) / "run.json").read_text() == "keep me"


def test_create_run_refuses_a_symlinked_run_directory(tmp_path):
    root = tmp_path / "runs"
    root.mkdir(mode=0o700)
    os.chmod(str(root), 0o700)
    target = tmp_path / "elsewhere"
    target.mkdir()
    os.symlink(str(target), str(root / RUN_ID))
    with pytest.raises(storage_failed()) as exc:
        records().create_run(root, RUN_ID)
    assert exc.value.code == "storage_failed"
    assert list(target.iterdir()) == []


def test_create_run_refuses_a_state_root_writable_by_others(tmp_path):
    root = tmp_path / "runs"
    root.mkdir()
    os.chmod(str(root), 0o777)
    with pytest.raises(storage_failed()) as exc:
        records().create_run(root, RUN_ID)
    assert exc.value.code == "storage_failed"
    assert not (root / RUN_ID).exists()


@pytest.mark.parametrize("bad", ["../escape", "0123", RUN_ID.upper(), RUN_ID + "0", "", "a/b" + "0" * 29])
def test_create_run_refuses_an_id_that_is_not_32_lowercase_hex(tmp_path, bad):
    root = tmp_path / "runs"
    with pytest.raises(storage_failed()) as exc:
        records().create_run(root, bad)
    assert exc.value.code == "storage_failed"
    assert not (tmp_path / "escape").exists()
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "runs") == []


# --------------------------------------------------------------- store_record


def test_store_record_writes_sorted_two_space_json_with_trailing_newline(tmp_path):
    d = run_dir(tmp_path)
    records().store_record(d, sample())
    data = (Path(d) / "run.json").read_bytes()
    assert data == expected_bytes(sample())
    assert data.endswith(b"}\n") and not data.endswith(b"\n\n")
    assert json.loads(data.decode("utf-8")) == sample()


def test_store_record_file_mode_is_0600_whatever_the_umask(tmp_path, umask0):
    d = run_dir(tmp_path)
    records().store_record(d, sample())
    assert mode(Path(d) / "run.json") == 0o600


def test_store_record_replaces_the_previous_record_and_leaves_no_temporary_file(tmp_path):
    d = run_dir(tmp_path)
    records().store_record(d, sample())
    newer = dict(sample(), state="claude")
    records().store_record(d, newer)
    assert (Path(d) / "run.json").read_bytes() == expected_bytes(newer)
    assert sorted(p.name for p in Path(d).iterdir()) == ["run.json"]
    assert mode(Path(d) / "run.json") == 0o600


def test_store_record_flushes_to_disk(tmp_path, monkeypatch):
    d = run_dir(tmp_path)
    calls = []
    real = os.fsync

    def spy(fd):
        calls.append(fd)
        return real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    records().store_record(d, sample())
    assert len(calls) >= 1


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_store_record_refuses_nonstandard_numbers_and_keeps_the_old_record(tmp_path, bad):
    d = run_dir(tmp_path)
    records().store_record(d, sample())
    with pytest.raises(storage_failed()) as exc:
        records().store_record(d, dict(sample(), bad=bad))
    assert exc.value.code == "storage_failed"
    assert (Path(d) / "run.json").read_bytes() == expected_bytes(sample())
    assert sorted(p.name for p in Path(d).iterdir()) == ["run.json"]


def test_store_record_refuses_a_value_json_cannot_hold(tmp_path):
    d = run_dir(tmp_path)
    with pytest.raises(storage_failed()) as exc:
        records().store_record(d, {"bad": {1, 2}})
    assert exc.value.code == "storage_failed"
    assert list(Path(d).iterdir()) == []


def test_store_record_into_a_missing_directory_is_storage_failed(tmp_path):
    with pytest.raises(storage_failed()) as exc:
        records().store_record(tmp_path / "nope", sample())
    assert exc.value.code == "storage_failed"
    assert not (tmp_path / "nope").exists()


def test_store_record_error_text_is_the_code(tmp_path):
    with pytest.raises(storage_failed()) as exc:
        records().store_record(tmp_path / "nope", sample())
    assert str(exc.value) == "storage_failed"


# ----------------------------------------------------------------- store_patch


BINARY = b"diff --git a/x b/x\n\x00\xff\xfe binary \r\n tail without newline"


def test_store_patch_writes_the_exact_bytes_as_change_patch(tmp_path):
    d = run_dir(tmp_path)
    records().store_patch(d, BINARY)
    assert (Path(d) / "change.patch").read_bytes() == BINARY


def test_store_patch_mode_is_0600_and_leaves_no_temporary_file(tmp_path, umask0):
    d = run_dir(tmp_path)
    records().store_patch(d, BINARY)
    assert mode(Path(d) / "change.patch") == 0o600
    assert sorted(p.name for p in Path(d).iterdir()) == ["change.patch"]


def test_store_patch_beside_the_record(tmp_path):
    d = run_dir(tmp_path)
    records().store_patch(d, BINARY)
    records().store_record(d, sample())
    assert sorted(p.name for p in Path(d).iterdir()) == ["change.patch", "run.json"]
    assert (Path(d) / "change.patch").read_bytes() == BINARY


def test_store_patch_flushes_to_disk(tmp_path, monkeypatch):
    d = run_dir(tmp_path)
    calls = []
    real = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append(fd), real(fd))[1])
    records().store_patch(d, BINARY)
    assert len(calls) >= 1


def test_store_patch_into_a_missing_directory_is_storage_failed(tmp_path):
    with pytest.raises(storage_failed()) as exc:
        records().store_patch(tmp_path / "nope", BINARY)
    assert exc.value.code == "storage_failed"
