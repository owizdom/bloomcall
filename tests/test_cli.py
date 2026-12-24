"""Track 1 tests: contracts and the CLI layer (spec 0009, draft 1 sections 4.1-4.4, 4.14)."""
import dataclasses
import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from tests.conftest import (
    BASE,
    C_KEY,
    CLI_MAY_CALL,
    D_KEY,
    FIXTURES,
    RUN_ID,
    SERVICE_FIELDS,
    error_line,
    make_record,
)

ROOT = Path(__file__).resolve().parent.parent
HELP = (FIXTURES / "help.txt").read_text(encoding="utf-8")
VERSION = (FIXTURES / "version.txt").read_text(encoding="utf-8")
CATALOG = json.loads((FIXTURES / "error_catalog.json").read_text(encoding="utf-8"))
NOTICE = "bloomcall: ANTHROPIC_API_KEY is missing; running Darkbloom only.\n"


def parse(h, argv):
    return h.cli.parse_args(argv)


def parse_error_code(h, argv):
    with pytest.raises(h.contracts.BloomError) as exc:
        h.cli.parse_args(argv)
    assert str(exc.value) == exc.value.code
    return exc.value.code


# ---------------------------------------------------------------- contracts


FIELDS = {
    "Limits": ["turns", "seconds", "budget_microusd"],
    "Request": ["task", "test", "apply", "limits", "mode"],
    "Credentials": ["darkbloom", "anthropic"],
    "Repository": ["root", "base"],
    "Workspace": ["root", "home", "config", "tmp"],
    "Price": [
        "model",
        "input_usd_per_token",
        "output_usd_per_token",
        "context_tokens",
        "max_output_tokens",
    ],
    "AgentResult": ["status", "exit_code", "turns", "elapsed_ms", "reported_microusd"],
    "TestResult": ["status", "exit_code", "elapsed_ms"],
    "Candidate": ["patch", "paths", "source_paths"],
    "Outcome": ["exit_code", "record", "error"],
    "Services": SERVICE_FIELDS,
}


@pytest.mark.parametrize("name", sorted(FIELDS))
def test_contract_dataclass_fields_and_frozen(h, name):
    cls = getattr(h.contracts, name)
    assert dataclasses.is_dataclass(cls)
    assert [f.name for f in dataclasses.fields(cls)] == FIELDS[name]
    assert cls.__dataclass_params__.frozen is True


def test_credentials_repr_never_contains_keys(h):
    cred = h.contracts.Credentials(darkbloom=D_KEY, anthropic=C_KEY)
    for text in (repr(cred), str(cred), "%s" % (cred,), "%r" % ([cred],)):
        assert D_KEY not in text
        assert C_KEY not in text
    assert cred.darkbloom == D_KEY and cred.anthropic == C_KEY


def test_credentials_allows_none(h):
    cred = h.contracts.Credentials(darkbloom=D_KEY, anthropic=None)
    assert cred.anthropic is None


def test_bloom_error_message_equals_code(h):
    err = h.contracts.BloomError("dirty_repository")
    assert isinstance(err, Exception)
    assert err.code == "dirty_repository"
    assert str(err) == "dirty_repository"


def test_services_holds_exactly_sixteen_callables(h):
    assert len(SERVICE_FIELDS) == 16
    for name in SERVICE_FIELDS:
        assert callable(getattr(h.services, name))
    with pytest.raises(dataclasses.FrozenInstanceError):
        h.services.run_agent = lambda: None


def test_cli_exposes_named_interfaces(h):
    for name in ("parse_args", "main", "entrypoint", "production_services", "execute"):
        assert callable(getattr(h.cli, name)), name


# ------------------------------------------------------------ help, version


def test_help_exact_text_exit_0_no_calls(h, tmp_path):
    outside = tmp_path / "not_a_repo"
    outside.mkdir()
    r = h.run(["--help"], env={}, cwd=outside)
    assert r.code == 0
    assert r.out == HELP
    assert r.err == ""
    h.assert_nothing_happened()


def test_help_ignores_bad_credentials(h):
    r = h.run(["--help"], env=h.env(DARKBLOOM_API_KEY="bad\nkey"))
    assert (r.code, r.out, r.err) == (0, HELP, "")


def test_version_exact_text_exit_0_no_calls(h):
    r = h.run(["--version"], env={})
    assert (r.code, r.out, r.err) == (0, VERSION, "")
    assert r.out == "bloomcall 0.1.0\n"
    h.assert_nothing_happened()


def test_help_and_version_never_build_production_services(h, monkeypatch):
    def boom():
        raise AssertionError("production_services called")

    monkeypatch.setattr(h.cli, "production_services", boom)
    for argv in (["--help"], ["--version"], ["--bogus"], ["--test", "c"]):
        r = h.run(argv, services=None)
        assert r.code in (0, 2)
    assert h.executed == []


def test_python_dash_m_version():
    proc = subprocess.run(
        [sys.executable, "-m", "bloomcall", "--version"],
        cwd=str(ROOT),
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0
    assert proc.stdout == "bloomcall 0.1.0\n"
    assert proc.stderr == ""


def test_python_dash_m_help():
    proc = subprocess.run(
        [sys.executable, "-m", "bloomcall", "--help"],
        cwd=str(ROOT),
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert (proc.returncode, proc.stdout) == (0, HELP)


def test_entrypoint_exits_with_main_return_value(h, monkeypatch):
    seen = {}

    def fake_main(argv, *, cwd, env, stdout, stderr, services=None):
        seen["argv"] = list(argv)
        seen["cwd"] = Path(cwd)
        seen["env_is_environ"] = env is os.environ or dict(env) == dict(os.environ)
        return 7

    monkeypatch.setattr(h.cli, "main", fake_main)
    monkeypatch.setattr(sys, "argv", ["bloomcall", "--x", "y"])
    with pytest.raises(SystemExit) as exc:
        h.cli.entrypoint()
    assert exc.value.code == 7
    assert seen["argv"] == ["--x", "y"]
    assert seen["cwd"] == Path.cwd()
    assert seen["env_is_environ"]


# ---------------------------------------------------------- parse_args: good


def test_defaults(h):
    req = parse(h, ["--test", "pytest", "Fix empty input."])
    assert req == h.contracts.Request(
        task="Fix empty input.",
        test="pytest",
        apply=False,
        limits=h.contracts.Limits(turns=60, seconds=1800, budget_microusd=3000000),
        mode="cascade",
    )


def test_all_options(h):
    req = parse(
        h,
        ["--apply", "--max-turns", "40", "--timeout", "900", "--budget", "1.50",
         "--test", "make test", "Do it"],
    )
    assert req.apply is True
    assert req.limits == h.contracts.Limits(40, 900, 1500000)
    assert (req.task, req.test, req.mode) == ("Do it", "make test", "cascade")


def test_options_may_follow_task(h):
    req = parse(h, ["Do it", "--test", "make test", "--apply"])
    assert (req.task, req.test, req.apply) == ("Do it", "make test", True)


def test_equals_form_for_value_options(h):
    req = parse(
        h, ["--test=make test", "--max-turns=5", "--timeout=7", "--budget=0.5", "Do it"]
    )
    assert req.test == "make test"
    assert req.limits == h.contracts.Limits(5, 7, 500000)


def test_equals_form_splits_on_first_equals_only(h):
    assert parse(h, ["--test=a=b", "t"]).test == "a=b"


def test_double_dash_allows_dash_task(h):
    req = parse(h, ["--test", "c", "--", "--apply is the task"])
    assert req.task == "--apply is the task"
    assert req.apply is False


def test_double_dash_makes_later_option_lookalike_a_task_not_an_option(h):
    # "--test" after "--" is the task text; the real --test comes before it.
    req = parse(h, ["--apply", "--test", "c", "--", "--test"])
    assert (req.task, req.test, req.apply) == ("--test", "c", True)


def test_surrounding_whitespace_is_kept(h):
    req = parse(h, ["--test", " pytest -q ", "  fix it \n"])
    assert req.task == "  fix it \n"
    assert req.test == " pytest -q "


def test_internal_newlines_and_unicode_kept(h):
    task = "line one\nline two \u00e9\u4e2d"
    assert parse(h, ["--test", "c", task]).task == task


# ----------------------------------------------- parse_args: byte limits (AT4)


def test_task_at_byte_limit_accepted(h):
    assert len(parse(h, ["--test", "c", "a" * 32768]).task) == 32768


def test_task_multibyte_at_byte_limit_accepted(h):
    task = "\u00e9" * 16384  # 32768 UTF-8 bytes
    assert len(task.encode("utf-8")) == 32768
    assert parse(h, ["--test", "c", task]).task == task


def test_task_over_byte_limit_rejected(h):
    assert parse_error_code(h, ["--test", "c", "a" * 32769]) == "invalid_task"


def test_task_over_limit_in_bytes_but_under_in_characters(h):
    task = "\u00e9" * 16385  # 16385 characters, 32770 bytes
    assert parse_error_code(h, ["--test", "c", task]) == "invalid_task"


@pytest.mark.parametrize("task", ["", " ", "   ", "\n", "\t \n"])
def test_blank_task_rejected(h, task):
    assert parse_error_code(h, ["--test", "c", task]) == "invalid_task"


def test_task_not_encodable_as_utf8_rejected(h):
    assert parse_error_code(h, ["--test", "c", "bad \udcff byte"]) == "invalid_task"


def test_command_at_byte_limit_accepted(h):
    assert len(parse(h, ["--test", "a" * 8192, "t"]).test) == 8192


def test_command_multibyte_at_byte_limit_accepted(h):
    cmd = "\u00e9" * 4096
    assert parse(h, ["--test", cmd, "t"]).test == cmd


def test_command_over_byte_limit_rejected(h):
    assert parse_error_code(h, ["--test", "a" * 8193, "t"]) == "invalid_test"


def test_command_over_limit_in_bytes_but_under_in_characters(h):
    assert parse_error_code(h, ["--test", "\u00e9" * 4097, "t"]) == "invalid_test"


@pytest.mark.parametrize("cmd", ["", " ", "\n\t "])
def test_blank_command_rejected(h, cmd):
    assert parse_error_code(h, ["--test", cmd, "t"]) == "invalid_test"


def test_blank_command_equals_form_rejected(h):
    assert parse_error_code(h, ["--test=", "t"]) == "invalid_test"


# ------------------------------------------------- parse_args: numbers (AT5)


@pytest.mark.parametrize("value,expected", [("1", 1), ("60", 60), ("5", 5), ("61", 61), ("120", 120), ("200", 200)])
def test_valid_turns(h, value, expected):
    assert parse(h, ["--test", "c", "--max-turns", value, "t"]).limits.turns == expected


@pytest.mark.parametrize(
    "value",
    ["0", "201", "1.5", "-1", "+1", "", " 1", "1e1", "0x10", "\uff11", "abc",
     "99999999999999999999"],
)
def test_invalid_turns(h, value):
    argv = ["--test", "c", "--max-turns=" + value, "t"]
    assert parse_error_code(h, argv) == "invalid_turns"


@pytest.mark.parametrize("value,expected", [("1", 1), ("1800", 1800), ("900", 900)])
def test_valid_timeout(h, value, expected):
    assert parse(h, ["--test", "c", "--timeout", value, "t"]).limits.seconds == expected


@pytest.mark.parametrize(
    "value", ["0", "1801", "1.5", "-1", "+1", "", "1e2", "\u0663", "99999999999999999999"]
)
def test_invalid_timeout(h, value):
    argv = ["--test", "c", "--timeout=" + value, "t"]
    assert parse_error_code(h, argv) == "invalid_timeout"


@pytest.mark.parametrize(
    "value,micro",
    [
        ("0.000001", 1),
        ("100", 100000000),
        ("100.000000", 100000000),
        ("3.00", 3000000),
        ("1.50", 1500000),
        ("0.5", 500000),
        ("2", 2000000),
        ("99.999999", 99999999),
    ],
)
def test_valid_budget(h, value, micro):
    limits = parse(h, ["--test", "c", "--budget", value, "t"]).limits
    assert limits.budget_microusd == micro
    assert isinstance(limits.budget_microusd, int)


@pytest.mark.parametrize(
    "value",
    ["0", "-1", "1e2", "0.0000001", "100.000001", "0.000000", "0.0", "+1", "NaN",
     "nan", "inf", "Infinity", "1,5", "", " 1", "1.", "1.2.3", "100.0000001",
     "\uff11"],
)
def test_invalid_budget(h, value):
    argv = ["--test", "c", "--budget=" + value, "t"]
    assert parse_error_code(h, argv) == "invalid_budget"


# ------------------------------------------ main: invalid arguments (AT3, AT4)


INVALID_ARGUMENT_CASES = {
    "missing_test": ["--apply", "task"],
    "missing_task": ["--test", "cmd"],
    "missing_task_equals": ["--test=cmd"],
    "no_arguments": [],
    "second_task": ["--test", "cmd", "one", "two"],
    "second_task_after_double_dash": ["--test", "c", "--", "a", "b"],
    "no_task_after_double_dash": ["--test", "c", "--"],
    "duplicate_apply": ["--apply", "--apply", "--test", "cmd", "t"],
    "duplicate_test": ["--test", "a", "--test", "b", "t"],
    "duplicate_turns_mixed_forms": ["--max-turns", "3", "--max-turns=4", "--test", "c", "t"],
    "duplicate_timeout_mixed_forms": ["--timeout=5", "--timeout", "6", "--test", "c", "t"],
    "duplicate_budget": ["--budget", "1", "--budget", "1", "--test", "c", "t"],
    "unknown_model": ["--model", "x", "--test", "cmd", "t"],
    "unknown_endpoint": ["--endpoint=http://x", "--test", "cmd", "t"],
    "abbreviated_apply": ["--app", "--test", "c", "t"],
    "abbreviated_turns": ["--max-turn", "3", "--test", "c", "t"],
    "abbreviated_test": ["--tes", "c", "t"],
    "single_dash_option": ["-x", "--test", "c", "t"],
    "dash_task_without_double_dash": ["--test", "c", "--fix-it"],
    "value_missing_at_end_test": ["t", "--test"],
    "value_missing_at_end_budget": ["--test", "c", "t", "--budget"],
    "value_missing_at_end_turns": ["--test", "c", "t", "--max-turns"],
    "apply_with_value": ["--apply=1", "--test", "c", "t"],
    "help_with_version": ["--help", "--version"],
    "help_with_task": ["--help", "--test", "c", "t"],
    "version_with_task": ["--version", "t"],
}


@pytest.mark.parametrize("name", sorted(INVALID_ARGUMENT_CASES))
def test_invalid_invocation_exact_message_no_paid_call_no_record(h, name):
    r = h.run(INVALID_ARGUMENT_CASES[name])
    assert r.code == 2
    assert r.err == error_line("invalid_arguments")
    assert r.out == ""
    h.assert_nothing_happened()


@pytest.mark.parametrize("name", ["missing_test", "missing_task", "unknown_model"])
def test_invalid_arguments_reported_before_credentials(h, name):
    r = h.run(INVALID_ARGUMENT_CASES[name], env={})
    assert r.code == 2
    assert r.err == error_line("invalid_arguments")
    h.assert_nothing_happened()


def test_argument_defect_order_is_first_defect(h):
    cases = [
        (["--bogus", "--test", " ", "\n", "--max-turns", "0"], "invalid_arguments"),
        (["--apply", " "], "invalid_arguments"),  # missing --test beats blank task
        (["--test", " ", " ", "--max-turns", "0"], "invalid_task"),
        (["--test", " ", "t", "--max-turns", "0", "--timeout", "0"], "invalid_test"),
        (["--test", "c", "t", "--max-turns", "0", "--timeout", "0"], "invalid_turns"),
        (["--test", "c", "t", "--timeout", "0", "--budget", "0"], "invalid_timeout"),
        (["--test", "c", "t", "--budget", "0"], "invalid_budget"),
    ]
    for argv, code in cases:
        h.calls.clear()
        r = h.run(argv)
        assert r.code == 2, argv
        assert r.err == error_line(code), argv
        h.assert_nothing_happened()


@pytest.mark.parametrize(
    "argv,code",
    [
        (["--test", "c", " "], "invalid_task"),
        (["--test", "c", "a" * 32769], "invalid_task"),
        (["--test", " ", "t"], "invalid_test"),
        (["--test", "a" * 8193, "t"], "invalid_test"),
        (["--test", "c", "--max-turns", "0", "t"], "invalid_turns"),
        (["--test", "c", "--max-turns", "201", "t"], "invalid_turns"),
        (["--test", "c", "--max-turns", "1.5", "t"], "invalid_turns"),
        (["--test", "c", "--timeout", "0", "t"], "invalid_timeout"),
        (["--test", "c", "--timeout", "1801", "t"], "invalid_timeout"),
        (["--test", "c", "--budget", "0", "t"], "invalid_budget"),
        (["--test", "c", "--budget", "-1", "t"], "invalid_budget"),
        (["--test", "c", "--budget", "1e2", "t"], "invalid_budget"),
        (["--test", "c", "--budget", "0.0000001", "t"], "invalid_budget"),
        (["--test", "c", "--budget", "100.000001", "t"], "invalid_budget"),
    ],
)
def test_validation_errors_through_main(h, argv, code):
    r = h.run(argv)
    assert r.code == 2
    assert r.err == error_line(code)
    assert r.out == ""
    h.assert_nothing_happened()


@pytest.mark.parametrize(
    "argv",
    [
        ["--test", "c", "a" * 32768],
        ["--test", "a" * 8192, "t"],
        ["--test", "c", "--max-turns", "1", "--timeout", "1", "--budget", "0.000001", "t"],
        ["--test", "c", "--max-turns", "60", "--timeout", "1800", "--budget", "100", "t"],
    ],
)
def test_inputs_at_limits_reach_execute(h, argv):
    r = h.run(argv)
    assert r.code == 0
    assert len(h.executed) == 1


# ---------------------------------------------------- main: valid invocation


def test_valid_run_wires_services_and_execute(h):
    argv = ["--apply", "--max-turns", "9", "--timeout", "11", "--budget", "2",
            "--test", "python3 -m unittest", "Fix empty input."]
    r = h.run(argv, env=h.env())
    assert r.code == 0
    assert len(h.executed) == 1
    ex = h.executed[0]
    assert ex["request"] == h.cli.parse_args(argv)
    assert ex["repo"] == h.contracts.Repository(root=h.repo_root, base=BASE)
    assert ex["credentials"] == h.contracts.Credentials(D_KEY, C_KEY)
    assert ex["services"] is h.services
    assert Path(ex["run_dir"]) == h.runs_dir / RUN_ID
    assert set(h.called()) <= CLI_MAY_CALL
    assert h.called().count("inspect_repository") == 1


def test_inspect_repository_gets_invoking_directory(h):
    sub = h.repo_root / "pkg" / "sub"
    sub.mkdir(parents=True)
    h.run(h.valid_argv(), cwd=sub)
    name, args, kwargs = [c for c in h.calls if c[0] == "inspect_repository"][0]
    assert Path(args[0] if args else kwargs["cwd"]) == sub


def test_preflight_runs_before_run_directory_and_execute(h):
    h.run(h.valid_argv())
    order = [n for n in h.called() if n in ("inspect_repository", "create_run")]
    assert order == ["inspect_repository", "create_run"]


def test_create_run_gets_state_root_and_service_run_id(h):
    h.run(h.valid_argv())
    name, args, kwargs = [c for c in h.calls if c[0] == "create_run"][0]
    bound = list(args) + [kwargs[k] for k in ("state_root", "run_id") if k in kwargs]
    assert Path(bound[0]) == h.home / ".local" / "state" / "bloomcall" / "runs"
    assert bound[1] == RUN_ID


def test_no_claude_only_mode_from_cli(h):
    h.run(h.valid_argv())
    assert h.executed[0]["request"].mode == "cascade"


# --------------------------------------------------------- keys (AT6, AT7)


def test_missing_darkbloom_key(h):
    r = h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY=None))
    assert r.code == 2
    assert r.err.endswith(error_line("missing_darkbloom_key"))
    assert r.out == ""
    h.assert_nothing_happened()


@pytest.mark.parametrize("value", ["", " ", "\t  "])
def test_empty_or_blank_darkbloom_key_is_missing(h, value):
    r = h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY=value))
    assert r.code == 2
    assert r.err.endswith(error_line("missing_darkbloom_key"))
    h.assert_nothing_happened()


@pytest.mark.parametrize(
    "value", ["KEY_SENTINEL_1\n", "KEY_SENTINEL_2\r\n", "KEY_\nSENTINEL_3", "KEY\rSENTINEL_4"]
)
def test_darkbloom_key_with_newline_is_invalid(h, value):
    r = h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY=value))
    assert r.code == 2
    assert r.err.endswith(error_line("invalid_key"))
    assert "SENTINEL" not in r.out + r.err
    h.assert_nothing_happened()


def test_anthropic_key_with_newline_is_invalid(h):
    r = h.run(h.valid_argv(), env=h.env(ANTHROPIC_API_KEY="C_SENT\nINEL"))
    assert r.code == 2
    assert r.err.endswith(error_line("invalid_key"))
    assert "SENT" not in r.out + r.err
    h.assert_nothing_happened()


def test_key_value_is_passed_unchanged(h):
    h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY=" d k ", ANTHROPIC_API_KEY=" c k "))
    cred = h.executed[0]["credentials"]
    assert (cred.darkbloom, cred.anthropic) == (" d k ", " c k ")


def test_non_ascii_key_passed_unchanged(h):
    h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY="abc\u00e9def"))
    assert h.executed[0]["credentials"].darkbloom == "abc\u00e9def"


def test_both_keys_means_cascade_and_no_notice(h):
    r = h.run(h.valid_argv())
    assert h.executed[0]["request"].mode == "cascade"
    assert h.executed[0]["credentials"].anthropic == C_KEY
    assert "ANTHROPIC_API_KEY is missing" not in r.err + r.out


@pytest.mark.parametrize("value", [None, "", "   "])
def test_missing_anthropic_key_one_notice_darkbloom_only(h, value):
    h.outcome = h.contracts.Outcome(1, make_record(result="unresolved", winner=None,
                                                    patch=None, exit_code=1), None)
    r = h.run(h.valid_argv(), env=h.env(ANTHROPIC_API_KEY=value))
    assert r.err.count(NOTICE) == 1
    assert "ANTHROPIC_API_KEY" not in r.out
    req = h.executed[0]["request"]
    cred = h.executed[0]["credentials"]
    assert req.mode == "darkbloom_only"
    assert cred.anthropic is None
    assert cred.darkbloom == D_KEY
    assert r.code == 1


def test_darkbloom_only_green_exits_zero(h):
    r = h.run(h.valid_argv(), env=h.env(ANTHROPIC_API_KEY=None))
    assert r.code == 0
    assert r.err.count(NOTICE) == 1


def test_notice_printed_once_for_one_invocation_only(h):
    h.run(h.valid_argv(), env=h.env(ANTHROPIC_API_KEY=None))
    r = h.run(h.valid_argv(), env=h.env(ANTHROPIC_API_KEY=None))
    assert r.err.count(NOTICE) == 1


# ------------------------------------------------ key file (draft 2 part A)


def write_key(tmp_path, content, name="key"):
    p = tmp_path / name
    p.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return p


def test_key_file_used_when_variable_absent(h, tmp_path):
    p = write_key(tmp_path, "FILE_KEY_VALUE\n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 0
    assert h.executed[0]["credentials"].darkbloom == "FILE_KEY_VALUE"


def test_key_file_without_terminal_newline(h, tmp_path):
    p = write_key(tmp_path, "FILE_KEY_VALUE")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    h.run(h.valid_argv(), env=env)
    assert h.executed[0]["credentials"].darkbloom == "FILE_KEY_VALUE"


def test_key_file_strips_only_one_terminal_newline(h, tmp_path):
    p = write_key(tmp_path, "FILE_KEY_VALUE\n\n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 2
    assert r.err.endswith(error_line("invalid_key"))
    h.assert_nothing_happened()


def test_key_file_keeps_inner_and_edge_spaces(h, tmp_path):
    p = write_key(tmp_path, " file key \n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    h.run(h.valid_argv(), env=env)
    assert h.executed[0]["credentials"].darkbloom == " file key "


def test_key_file_with_inner_newline_is_invalid(h, tmp_path):
    p = write_key(tmp_path, "AAA\nBBB\n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 2
    assert r.err.endswith(error_line("invalid_key"))
    assert "AAA" not in r.out + r.err and "BBB" not in r.out + r.err


def test_variable_wins_over_file(h, tmp_path):
    p = write_key(tmp_path, "FILE_KEY_VALUE\n")
    env = h.env(DARKBLOOM_API_KEY="ENV_KEY_VALUE", HEARTH_API_KEY_FILE=str(p))
    h.run(h.valid_argv(), env=env)
    assert h.executed[0]["credentials"].darkbloom == "ENV_KEY_VALUE"


def test_variable_wins_so_bad_file_is_never_read(h, tmp_path):
    env = h.env(DARKBLOOM_API_KEY="ENV_KEY_VALUE",
                HEARTH_API_KEY_FILE=str(tmp_path / "no_such_file"))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 0
    assert h.executed[0]["credentials"].darkbloom == "ENV_KEY_VALUE"


def test_missing_key_file_is_refused(h, tmp_path):
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(tmp_path / "nope"))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 2
    assert r.err.startswith("bloomcall: ")
    assert r.err.count("\n") == 1
    assert r.out == ""
    h.assert_nothing_happened()


def test_directory_as_key_file_is_refused(h, tmp_path):
    d = tmp_path / "a_directory"
    d.mkdir()
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(d))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 2
    assert r.err.startswith("bloomcall: ")
    h.assert_nothing_happened()


def test_non_utf8_key_file_is_refused(h, tmp_path):
    p = write_key(tmp_path, b"\xff\xfe\xfa\n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 2
    h.assert_nothing_happened()


@pytest.mark.parametrize("content", ["", "\n", "  \n"])
def test_empty_key_file_is_missing_key(h, tmp_path, content):
    p = write_key(tmp_path, content)
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    r = h.run(h.valid_argv(), env=env)
    assert r.code == 2
    assert r.err.endswith(error_line("missing_darkbloom_key"))
    h.assert_nothing_happened()


def test_key_file_applies_to_darkbloom_only(h, tmp_path):
    p = write_key(tmp_path, "FILE_KEY_VALUE\n")
    env = h.env(DARKBLOOM_API_KEY=None, ANTHROPIC_API_KEY=None,
                HEARTH_API_KEY_FILE=str(p))
    r = h.run(h.valid_argv(), env=env)
    assert h.executed[0]["credentials"].anthropic is None
    assert r.err.count(NOTICE) == 1


def test_key_file_value_never_printed(h, tmp_path):
    p = write_key(tmp_path, "FILE_SENTINEL_KEY\n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    h.execute_raises = RuntimeError("provider said FILE_SENTINEL_KEY")
    r = h.run(h.valid_argv(), env=env)
    assert "FILE_SENTINEL_KEY" not in r.out + r.err


# ---------------------------------------------- secret_detected (4.2)


def test_darkbloom_key_in_task_refused(h):
    r = h.run(["--test", "c", "use " + D_KEY + " now"])
    assert r.code == 2
    assert r.err == error_line("secret_detected")
    assert D_KEY not in r.out + r.err
    h.assert_nothing_happened()


def test_anthropic_key_in_command_refused(h):
    r = h.run(["--test", "curl -H " + C_KEY, "t"])
    assert r.code == 2
    assert r.err == error_line("secret_detected")
    assert C_KEY not in r.out + r.err
    h.assert_nothing_happened()


def test_file_key_in_task_refused(h, tmp_path):
    p = write_key(tmp_path, "FILE_SENTINEL_KEY\n")
    env = h.env(DARKBLOOM_API_KEY=None, HEARTH_API_KEY_FILE=str(p))
    r = h.run(["--test", "c", "x FILE_SENTINEL_KEY y"], env=env)
    assert r.code == 2
    assert r.err == error_line("secret_detected")
    h.assert_nothing_happened()


def test_credential_check_precedes_repository_check(h):
    h.inspect_raises = h.contracts.BloomError("dirty_repository")
    r = h.run(["--test", "c", D_KEY])
    assert r.err == error_line("secret_detected")
    assert h.called() == []


def test_missing_key_precedes_repository_check(h):
    h.inspect_raises = h.contracts.BloomError("dirty_repository")
    r = h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY=None))
    assert r.err.endswith(error_line("missing_darkbloom_key"))
    assert h.called() == []


# --------------------------------- exit codes and messages the CLI decides


@pytest.mark.parametrize("code,exit_code,text", [tuple(r) for r in CATALOG],
                         ids=[r[0] for r in CATALOG])
def test_bloom_error_from_preflight_maps_to_catalog(h, code, exit_code, text):
    h.inspect_raises = h.contracts.BloomError(code)
    r = h.run(h.valid_argv())
    assert r.code == exit_code
    assert "bloomcall: " + text + "\n" in r.err
    assert r.out == ""
    assert h.executed == []
    assert "create_run" not in h.called()


@pytest.mark.parametrize(
    "code",
    ["budget_exhausted", "checkout_changed", "apply_failed", "storage_failed",
     "sandbox_unavailable", "dirty_repository"],
)
def test_bloom_error_from_execute_maps_to_catalog(h, code):
    h.execute_raises = h.contracts.BloomError(code)
    exit_code = [r[1] for r in CATALOG if r[0] == code][0]
    r = h.run(h.valid_argv())
    assert r.code == exit_code
    assert error_line(code) in r.err


def test_unexpected_exception_is_internal_error_without_detail(h):
    h.execute_raises = RuntimeError("secret detail XYZZY with " + D_KEY)
    r = h.run(h.valid_argv())
    assert r.code == 3
    assert error_line("internal_error") in r.err
    assert "XYZZY" not in r.out + r.err
    assert "Traceback" not in r.out + r.err


def test_unexpected_exception_in_preflight_is_internal_error(h):
    h.inspect_raises = OSError("disk detail XYZZY")
    r = h.run(h.valid_argv())
    assert r.code == 3
    assert error_line("internal_error") in r.err
    assert "XYZZY" not in r.out + r.err


@pytest.mark.parametrize("exit_code", [0, 1, 3, 4, 5, 130, 143])
def test_main_returns_outcome_exit_code(h, exit_code):
    h.outcome = h.contracts.Outcome(exit_code, make_record(), None)
    assert h.run(h.valid_argv()).code == exit_code


def test_outcome_without_record_prints_error_and_no_record_path(h):
    h.outcome = h.contracts.Outcome(3, None, "storage_failed")
    r = h.run(h.valid_argv())
    assert r.code == 3
    assert error_line("storage_failed") in r.err
    assert "Record:" not in r.out + r.err
    assert "run.json" not in r.out + r.err


# -------------------------------------------------------- result lines


def lines(*xs):
    return "".join(x + "\n" for x in xs)


P = "~/.local/state/bloomcall/runs/" + RUN_ID


def test_result_lines_green_darkbloom(h):
    r = h.run(h.valid_argv())
    assert r.out == lines(
        "Darkbloom: accepted; cost $0.001200; unknown up to $0.000000",
        "Claude: not_started; cost $0.000000; unknown up to $0.000000",
        "Total: $0.001200; unknown up to $0.000000; budget $3.000000",
        "Result: resolved by Darkbloom",
        "Patch: " + P + "/change.patch",
        "Record: " + P + "/run.json",
    )


def handoff_record(**over):
    rec = make_record(winner="claude", handoff_reason="tests_failed")
    rec["darkbloom"].update(status="tests_failed", known_microusd=28000, unknown_microusd=0)
    rec["claude"].update(status="accepted", known_microusd=82000, unknown_microusd=5)
    rec["cost"] = {"known_microusd": 110000, "unknown_microusd": 5,
                   "active_microusd": 0, "accounted_microusd": 110005}
    rec.update(over)
    return rec


def test_result_lines_handoff_money_has_six_decimals(h):
    h.outcome = h.contracts.Outcome(0, handoff_record(result="resolved"), None)
    r = h.run(h.valid_argv())
    assert r.out == lines(
        "Darkbloom: tests_failed; cost $0.028000; unknown up to $0.000000",
        "Claude: accepted; cost $0.082000; unknown up to $0.000005",
        "Total: $0.110000; unknown up to $0.000005; budget $3.000000",
        "Result: resolved by Claude",
        "Patch: " + P + "/change.patch",
        "Record: " + P + "/run.json",
    )


@pytest.mark.parametrize(
    "result,winner,text",
    [
        ("resolved", "darkbloom", "resolved by Darkbloom"),
        ("resolved", "claude", "resolved by Claude"),
        ("unresolved", None, "unresolved"),
        ("budget_exhausted", None, "budget exhausted"),
        ("error", None, "error"),
        ("apply_failed", "darkbloom", "patch not applied"),
        ("cancelled", None, "cancelled"),
    ],
)
def test_result_line_text(h, result, winner, text):
    h.outcome = h.contracts.Outcome(0, make_record(result=result, winner=winner), None)
    r = h.run(h.valid_argv())
    assert r.out.splitlines()[3] == "Result: " + text


def test_no_patch_line_when_patch_is_null(h):
    rec = make_record(result="unresolved", winner=None, patch=None, exit_code=1)
    h.outcome = h.contracts.Outcome(1, rec, None)
    r = h.run(h.valid_argv())
    assert "Patch:" not in r.out
    assert r.out.splitlines()[-1] == "Record: " + P + "/run.json"
    assert len(r.out.splitlines()) == 5


def test_applied_line_between_patch_and_record(h):
    rec = make_record()
    rec["patch"]["applied"] = True
    h.outcome = h.contracts.Outcome(0, rec, None)
    r = h.run(h.valid_argv())
    assert r.out.splitlines()[-3:] == [
        "Patch: " + P + "/change.patch",
        "Applied: yes",
        "Record: " + P + "/run.json",
    ]


def test_not_applied_has_no_applied_line(h):
    assert "Applied:" not in h.run(h.valid_argv()).out


def test_result_lines_use_stdout_notices_use_stderr(h):
    r = h.run(h.valid_argv(), env=h.env(ANTHROPIC_API_KEY=None))
    assert "Result:" in r.out and "Result:" not in r.err
    assert "bloomcall:" in r.err and "bloomcall:" not in r.out


# ------------------------------------------------- no key in any output


@pytest.mark.parametrize(
    "setup",
    [
        "ok",
        "execute_raises_runtime",
        "execute_raises_bloom",
        "inspect_raises_runtime",
        "outcome_error",
        "darkbloom_only",
    ],
)
def test_no_key_value_in_stdout_or_stderr(h, setup):
    msg = "provider echoed %s and %s" % (D_KEY, C_KEY)
    env = h.env()
    if setup == "execute_raises_runtime":
        h.execute_raises = RuntimeError(msg)
    elif setup == "execute_raises_bloom":
        h.execute_raises = h.contracts.BloomError("accounting_error")
    elif setup == "inspect_raises_runtime":
        h.inspect_raises = RuntimeError(msg)
    elif setup == "outcome_error":
        h.outcome = h.contracts.Outcome(3, None, "storage_failed")
    elif setup == "darkbloom_only":
        env = h.env(ANTHROPIC_API_KEY=None)
    r = h.run(h.valid_argv(), env=env)
    assert D_KEY not in r.out + r.err
    assert C_KEY not in r.out + r.err


@pytest.mark.parametrize(
    "argv",
    [["--test", "c"], ["--help"], ["--version"], ["--test", "c", "--budget", "x", "t"]],
)
def test_no_key_value_in_output_for_other_paths(h, argv):
    r = h.run(argv)
    assert D_KEY not in r.out + r.err
    assert C_KEY not in r.out + r.err


def test_invalid_key_error_does_not_echo_key(h):
    r = h.run(h.valid_argv(), env=h.env(DARKBLOOM_API_KEY=D_KEY + "\n"))
    assert D_KEY not in r.out + r.err


def test_dollar_amounts_never_use_binary_float(h):
    # 0.1 + 0.2 style drift must not leak into the parsed budget.
    assert parse(h, ["--test", "c", "--budget", "0.3", "t"]).limits.budget_microusd == 300000
    assert parse(h, ["--test", "c", "--budget", "0.000003", "t"]).limits.budget_microusd == 3
    assert Decimal("0.57") * 1000000 == 570000
    assert parse(h, ["--test", "c", "--budget", "0.57", "t"]).limits.budget_microusd == 570000
    assert parse(h, ["--test", "c", "--budget", "1.1", "t"]).limits.budget_microusd == 1100000
