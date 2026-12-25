"""Shared harness for the track 1 (contract and CLI) tests.

bloomcall is imported lazily inside the fixtures so that, before the package
exists, every test fails with ModuleNotFoundError instead of a collection error.
"""
import importlib
import io
import json
from collections import namedtuple
from pathlib import Path

import pytest

D_KEY = "D_TEST_CREDENTIAL_123456789"
C_KEY = "C_TEST_CREDENTIAL_123456789"
RUN_ID = "0123456789abcdef0123456789abcdef"
BASE = "1" * 40

FIXTURES = Path(__file__).parent / "fixtures" / "cli"

SERVICE_FIELDS = [
    "inspect_repository",
    "create_workspace",
    "capture_candidate",
    "apply_candidate",
    "remove_workspace",
    "fetch_price",
    "start_bridge",
    "run_agent",
    "run_test",
    "claude_allowance",
    "create_run",
    "store_record",
    "store_patch",
    "monotonic",
    "utcnow",
    "new_run_id",
]

# Services the CLI layer itself may call on the way to cascade.execute.
CLI_MAY_CALL = {"inspect_repository", "create_run", "new_run_id", "monotonic", "utcnow"}

Result = namedtuple("Result", "code out err")


def make_record(**over):
    """A complete schema-version-1 record (spec 0009 / draft 1 section 4.13)."""
    attempt_d = {
        "model": "nvidia-nemotron-3.5-super",
        "status": "accepted",
        "started_at": "2026-11-10T12:00:01.000Z",
        "finished_at": "2026-11-10T12:00:11.000Z",
        "elapsed_ms": 10000,
        "agent_exit": 0,
        "agent_turns": 2,
        "agent_elapsed_ms": 8000,
        "changed_files": 1,
        "source_files": 1,
        "test": {"status": "passed", "exit_code": 0, "elapsed_ms": 1000},
        "known_microusd": 1200,
        "unknown_microusd": 0,
        "active_microusd": 0,
        "input_tokens": 1000,
        "output_tokens": 100,
        "calls": [],
    }
    attempt_c = {
        "model": "claude-opus-5-5",
        "status": "not_started",
        "started_at": None,
        "finished_at": None,
        "elapsed_ms": 0,
        "agent_exit": None,
        "agent_turns": None,
        "agent_elapsed_ms": 0,
        "changed_files": None,
        "source_files": None,
        "test": {"status": "not_run", "exit_code": None, "elapsed_ms": 0},
        "known_microusd": 0,
        "unknown_microusd": 0,
        "active_microusd": 0,
        "input_tokens": None,
        "output_tokens": None,
        "calls": [],
    }
    rec = {
        "schema_version": 1,
        "tool_version": "0.1.0",
        "run_id": RUN_ID,
        "started_at": "2026-11-10T12:00:00.000Z",
        "finished_at": "2026-11-10T12:00:12.000Z",
        "elapsed_ms": 12000,
        "state": "finished",
        "mode": "cascade",
        "base_commit": BASE,
        "task_sha256": "a" * 64,
        "test_sha256": "b" * 64,
        "apply_requested": False,
        "limits": {"turns": 60, "seconds": 1800, "budget_microusd": 3000000},
        "price": None,
        "darkbloom": attempt_d,
        "claude": attempt_c,
        "handoff_reason": None,
        "winner": "darkbloom",
        "patch": {
            "path": "change.patch",
            "sha256": "c" * 64,
            "bytes": 412,
            "applied": False,
        },
        "cost": {
            "known_microusd": 1200,
            "unknown_microusd": 0,
            "active_microusd": 0,
            "accounted_microusd": 1200,
        },
        "result": "resolved",
        "error": None,
        "exit_code": 0,
        "cleanup": "complete",
    }
    rec.update(over)
    return rec


class Harness:
    D = D_KEY
    C = C_KEY
    RUN_ID = RUN_ID
    BASE = BASE

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.cli = importlib.import_module("bloomcall.cli")
        self.contracts = importlib.import_module("bloomcall.contracts")
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.repo_root = tmp_path / "repo"
        self.repo_root.mkdir()
        self.runs_dir = tmp_path / "runs"
        self.runs_dir.mkdir()
        self.calls = []  # (service name, args, kwargs) for every service call
        self.executed = []  # one dict per cascade.execute call
        self.outcome = self.contracts.Outcome(0, make_record(), None)
        self.execute_raises = None
        self.inspect_raises = None
        self.services = self._build_services()
        monkeypatch.setattr(self.cli, "execute", self._fake_execute, raising=True)

    # -- services --------------------------------------------------------
    def _build_services(self):
        repo = self.contracts.Repository(root=self.repo_root, base=BASE)

        def inspect_repository(cwd):
            if self.inspect_raises is not None:
                raise self.inspect_raises
            return repo

        def create_run(state_root, run_id):
            d = self.runs_dir / run_id
            d.mkdir(exist_ok=True)
            return d

        impls = {
            "inspect_repository": inspect_repository,
            "create_run": create_run,
            "new_run_id": lambda: RUN_ID,
            "monotonic": lambda: 0.0,
            "utcnow": self._utcnow,
        }
        fields = {}
        for name in SERVICE_FIELDS:
            fields[name] = self._spy(name, impls.get(name))
        return self.contracts.Services(**fields)

    def _utcnow(self):
        import datetime

        return datetime.datetime(2026, 11, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)

    def _spy(self, name, impl):
        def spy(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if impl is None:
                raise AssertionError("unexpected service call: " + name)
            return impl(*args, **kwargs)

        spy.__name__ = name
        return spy

    def _fake_execute(self, request, repo, credentials, run_dir, services):
        self.executed.append(
            dict(
                request=request,
                repo=repo,
                credentials=credentials,
                run_dir=run_dir,
                services=services,
            )
        )
        if self.execute_raises is not None:
            raise self.execute_raises
        return self.outcome

    # -- invoking --------------------------------------------------------
    def env(self, **changes):
        env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "DARKBLOOM_API_KEY": D_KEY,
            "ANTHROPIC_API_KEY": C_KEY,
        }
        for k, v in changes.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
        return env

    def run(self, argv, env=None, cwd=None, services="default"):
        out, err = io.StringIO(), io.StringIO()
        if services == "default":
            services = self.services
        code = self.cli.main(
            list(argv),
            cwd=cwd if cwd is not None else self.repo_root,
            env=self.env() if env is None else env,
            stdout=out,
            stderr=err,
            services=services,
        )
        return Result(code, out.getvalue(), err.getvalue())

    def valid_argv(self, task="Fix empty input.", test="python3 -m unittest"):
        return ["--test", test, task]

    def called(self):
        return [c[0] for c in self.calls]

    def assert_nothing_happened(self):
        assert self.calls == [], "services were called: %r" % self.called()
        assert self.executed == [], "cascade.execute was called"


class LazyHarness:
    """Builds the real Harness on first use so a missing package is a test
    failure (inside the test body) rather than a fixture setup error."""

    def __init__(self, tmp_path, monkeypatch):
        object.__setattr__(self, "_args", (tmp_path, monkeypatch))
        object.__setattr__(self, "_real", None)

    def _get(self):
        if self._real is None:
            object.__setattr__(self, "_real", Harness(*self._args))
        return self._real

    def __getattr__(self, name):
        return getattr(self._get(), name)

    def __setattr__(self, name, value):
        setattr(self._get(), name, value)


@pytest.fixture
def h(tmp_path, monkeypatch):
    return LazyHarness(tmp_path, monkeypatch)


@pytest.fixture
def catalog():
    rows = json.loads((FIXTURES / "error_catalog.json").read_text(encoding="utf-8"))
    return {code: (exit_code, text) for code, exit_code, text in rows}


def error_line(code):
    rows = json.loads((FIXTURES / "error_catalog.json").read_text(encoding="utf-8"))
    for c, _exit, text in rows:
        if c == code:
            return "bloomcall: " + text + "\n"
    raise KeyError(code)


# ----------------------------------------------------------------------------- platforms
# Spec 0014 section 5: tests that execute sandbox-exec run only on macOS, tests that execute
# bwrap only on Linux. The other platform DESELECTS them (they are counted as deselected in the
# summary line); nothing is ever skipped or xfailed.

_PLATFORM_MARKERS = {"darwin": "macos_only", "linux": "linux_only"}


def pytest_configure(config):
    config.addinivalue_line("markers", "macos_only: executes sandbox-exec or needs macOS; deselected elsewhere")
    config.addinivalue_line("markers", "linux_only: executes bwrap or needs Linux; deselected elsewhere")


def pytest_collection_modifyitems(config, items):
    import sys

    mine = _PLATFORM_MARKERS.get("linux" if sys.platform.startswith("linux") else sys.platform)
    foreign = set(_PLATFORM_MARKERS.values()) - {mine}
    keep, drop = [], []
    for item in items:
        (drop if any(item.get_closest_marker(name) for name in foreign) else keep).append(item)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep
