"""Track 2, workspace: preflight, per-attempt worktrees, candidate capture, apply, removal.

Spec 0009 section 4, draft 1 sections 4.3 to 4.7, acceptance rows AT11, AT16 to AT20.
Every test imports bloomcall lazily so a missing package fails each test on its own.
Throwaway git repositories are built in tmp_path through tests/fixtures/git/gitrepo.py.
"""
import importlib
import importlib.util
import os
import re
import shutil
import unicodedata
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "git"
_spec = importlib.util.spec_from_file_location("bloomcall_test_gitrepo", str(FIXTURES / "gitrepo.py"))
G = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(G)


def bc(name):
    return importlib.import_module("bloomcall." + name)


def inspect(path):
    return bc("workspace").inspect_repository(Path(path))


@pytest.fixture
def repo(tmp_path):
    return G.make_repo(tmp_path / "repo")


@pytest.fixture
def run_dir(tmp_path):
    d = tmp_path / "run"
    d.mkdir()
    (d / "run.json").write_text("{}")
    return d


def repository(repo_path):
    return inspect(repo_path)


def make_ws(repo_path, run_dir, arm="d"):
    repo_obj = repository(repo_path)
    return repo_obj, bc("workspace").create_workspace(repo_obj, run_dir, arm)


def edit(ws, rel, text):
    p = ws.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


# ---------------------------------------------------------------- preflight: clean and nested


def test_clean_repository_resolves_root_and_full_base(repo):
    r = repository(repo)
    assert Path(r.root).resolve() == repo.resolve()
    assert re.fullmatch(r"[0-9a-f]{40}", r.base)
    assert r.base == G.head(repo)


def test_outside_any_repository_is_not_repository(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(bc("contracts").BloomError) as ei:
        inspect(plain)
    assert ei.value.code == "not_repository"
    assert list(plain.iterdir()) == []


def test_invocation_from_nested_directory_uses_repository_root(repo):
    nested = repo / "a" / "b"
    r = repository(nested)
    assert Path(r.root).resolve() == repo.resolve()
    assert r.base == G.head(repo)


def test_nested_invocation_gives_root_level_workspace_and_test_cwd(repo, run_dir):
    """AT19: the workspace and the test working directory correspond to the repository root."""
    nested = repo / "a" / "b"
    r = repository(nested)
    ws = bc("workspace").create_workspace(r, run_dir, "d")
    assert (ws.root / "Makefile").is_file()
    assert (ws.root / "src" / "parser.py").is_file()
    assert (ws.root / "a" / "b" / "keep.txt").is_file()
    assert G.out(ws.root, "rev-parse", "--show-toplevel") == str(ws.root.resolve())


def test_ignored_files_do_not_make_the_checkout_dirty(repo):
    (repo / "src" / "__pycache__").mkdir()
    (repo / "src" / "__pycache__" / "parser.cpython-39.pyc").write_bytes(b"\0")
    (repo / ".cache").mkdir()
    (repo / ".cache" / "state").write_text("x")
    r = repository(repo)
    assert r.base == G.head(repo)


def test_ignored_files_are_not_copied_into_the_worktree(repo, run_dir):
    (repo / ".cache").mkdir()
    (repo / ".cache" / "state").write_text("x")
    _r, ws = make_ws(repo, run_dir)
    assert not (ws.root / ".cache").exists()


# ---------------------------------------------------------------- preflight: dirty trees (AT17)


def _dirty_staged(repo):
    (repo / "src" / "parser.py").write_text("changed = 1\n")
    G.git(repo, "add", "src/parser.py")


def _dirty_staged_new(repo):
    (repo / "staged_new.py").write_text("x = 1\n")
    G.git(repo, "add", "staged_new.py")


def _dirty_unstaged(repo):
    (repo / "src" / "parser.py").write_text("changed = 1\n")


def _dirty_unstaged_delete(repo):
    (repo / "src" / "old.py").unlink()


def _dirty_untracked(repo):
    (repo / "scratch.py").write_text("x = 1\n")


def _dirty_untracked_nested(repo):
    (repo / "newdir" / "deeper").mkdir(parents=True)
    (repo / "newdir" / "deeper" / "x.py").write_text("x = 1\n")


@pytest.mark.parametrize(
    "make_dirty",
    [_dirty_staged, _dirty_staged_new, _dirty_unstaged, _dirty_unstaged_delete, _dirty_untracked, _dirty_untracked_nested],
    ids=["staged", "staged-new", "unstaged", "unstaged-delete", "untracked", "untracked-nested"],
)
def test_dirty_checkout_is_refused_without_mutation(repo, make_dirty):
    make_dirty(repo)
    G.git(repo, "status", "--porcelain")  # settle the index stat cache before the snapshot
    before_git, before_tree = G.gitdir_state(repo), G.tree_state(repo)
    with pytest.raises(bc("contracts").BloomError) as ei:
        inspect(repo)
    assert ei.value.code == "dirty_repository"
    assert str(ei.value) == "dirty_repository"
    assert G.gitdir_state(repo) == before_git
    assert G.tree_state(repo) == before_tree
    assert G.worktree_paths(repo) == [repo.resolve()]


def test_dirty_nested_invocation_is_still_refused(repo):
    _dirty_untracked(repo)
    with pytest.raises(bc("contracts").BloomError) as ei:
        inspect(repo / "a" / "b")
    assert ei.value.code == "dirty_repository"


# ---------------------------------------------------------------- preflight: unsupported (AT18)


@pytest.mark.parametrize(
    "kind",
    ["bare", "unborn", "sparse", "submodule", "lfs", "merge", "cherry-pick", "revert", "rebase"],
)
def test_unsupported_repository_is_refused_without_mutation(tmp_path, kind):
    path = G.make_unsupported(kind, tmp_path / ("u-" + kind))
    if kind == "bare":
        before = G.dir_state(path)
    else:
        before = (G.gitdir_state(path), G.tree_state(path))
    with pytest.raises(bc("contracts").BloomError) as ei:
        inspect(path)
    assert ei.value.code == "unsupported_repository"
    assert str(ei.value) == "unsupported_repository"
    if kind == "bare":
        assert G.dir_state(path) == before
    else:
        assert (G.gitdir_state(path), G.tree_state(path)) == before
        assert G.worktree_paths(path) == [path.resolve()]


def test_unsupported_refusal_comes_from_a_nested_directory_too(tmp_path):
    path = G.make_unsupported("sparse", tmp_path / "u")
    with pytest.raises(bc("contracts").BloomError) as ei:
        inspect(path / "src")
    assert ei.value.code == "unsupported_repository"


def test_preflight_runs_no_repository_configured_commands(repo, run_dir, tmp_path):
    """Git runs without hooks: a core.fsmonitor program and hooks in the repo must stay unrun."""
    marker = tmp_path / "ran"
    script = tmp_path / "hook.sh"
    script.write_text("#!/bin/sh\ntouch %s\n" % marker)
    script.chmod(0o755)
    G.git(repo, "config", "core.fsmonitor", str(script))
    for name in ("post-checkout", "reference-transaction", "post-commit"):
        hook = repo / ".git" / "hooks" / name
        hook.write_text("#!/bin/sh\ntouch %s\n" % marker)
        hook.chmod(0o755)
    # Controls: plain git does run them, so absence below is meaningful.
    G.git(repo, "status", "--porcelain")
    assert marker.exists(), "control: fsmonitor program should run under plain git"
    marker.unlink()
    G.git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "control-wt"))
    assert marker.exists(), "control: post-checkout hook should run under plain git"
    marker.unlink()
    G.git(repo, "worktree", "remove", "--force", str(tmp_path / "control-wt"))
    if marker.exists():
        marker.unlink()

    w = bc("workspace")
    r = w.inspect_repository(repo)
    ws = w.create_workspace(r, run_dir, "d")
    edit(ws, "src/parser.py", "x = 1\n")
    w.capture_candidate(r, ws)
    w.remove_workspace(r, ws)
    assert not marker.exists()


# ---------------------------------------------------------------- worktree creation (AT16)


def test_workspace_layout_and_detached_head_at_base(repo, run_dir):
    r, ws = make_ws(repo, run_dir, "d")
    assert ws.root == run_dir / "d" / "tree"
    assert ws.home == run_dir / "d" / "home"
    assert ws.config == run_dir / "d" / "config"
    assert ws.tmp == run_dir / "d" / "tmp"
    for p in (ws.root, ws.home, ws.config, ws.tmp):
        assert p.is_dir()
    assert G.out(ws.root, "rev-parse", "HEAD") == r.base
    assert G.git(ws.root, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0  # detached
    assert ws.root.resolve() in G.worktree_paths(repo)
    assert G.out(ws.root, "status", "--porcelain") == ""


def test_claude_workspace_is_a_different_path(repo, run_dir):
    r = repository(repo)
    w = bc("workspace")
    d = w.create_workspace(r, run_dir, "d")
    c = w.create_workspace(r, run_dir, "c")
    assert c.root == run_dir / "c" / "tree"
    assert len({d.root, d.home, d.config, d.tmp, c.root, c.home, c.config, c.tmp}) == 8
    assert G.out(c.root, "rev-parse", "HEAD") == r.base


@pytest.mark.parametrize("remove_first", [False, True], ids=["first-still-present", "first-removed"])
def test_second_attempt_never_sees_the_first_attempts_files(repo, run_dir, remove_first):
    r = repository(repo)
    w = bc("workspace")
    d = w.create_workspace(r, run_dir, "d")
    edit(d, "d-only.txt", "left behind\n")
    edit(d, "src/parser.py", "broken = True\n")
    edit(d, "README.md", "scribble\n")
    (d.root / "src" / "old.py").unlink()
    edit(d, ".cache/note", "ignored but present\n")
    edit(d, "src/__pycache__/x.pyc", "ignored\n")
    (d.tmp / "scratch").write_text("d tmp\n")
    if remove_first:
        w.remove_workspace(r, d)
    c = w.create_workspace(r, run_dir, "c")
    assert not (c.root / "d-only.txt").exists()
    assert not (c.root / ".cache").exists()
    assert not (c.root / "src" / "__pycache__").exists()
    assert (c.root / "src" / "parser.py").read_text() == G.FILES["src/parser.py"]
    assert (c.root / "src" / "old.py").exists()
    assert (c.root / "README.md").read_text() == G.FILES["README.md"]
    assert not (c.tmp / "scratch").exists()
    assert G.out(c.root, "status", "--porcelain") == ""
    assert G.out(c.root, "rev-parse", "HEAD") == r.base


def test_workspace_creation_leaves_the_users_checkout_unchanged(repo, run_dir):
    before = G.checkout_state(repo)
    r, ws = make_ws(repo, run_dir, "d")
    assert G.checkout_state(repo) == before
    assert G.out(repo, "branch", "--format=%(refname)") == "refs/heads/main"


# ---------------------------------------------------------------- candidate capture (AT20, AT11)


def _agent_changes(ws):
    edit(ws, "src/parser.py", "def parse(text):\n    return text.split(',')\n")
    (ws.root / "src" / "old.py").unlink()
    edit(ws, "src/new.py", "NEW = 1\n")
    edit(ws, "src/__pycache__/parser.cpython-39.pyc", "cache\n")
    edit(ws, ".cache/state", "cache\n")
    edit(ws, ".pytest_cache/v/x", "cache\n")


def test_capture_modified_deleted_new_and_ignored(repo, run_dir, tmp_path):
    r, ws = make_ws(repo, run_dir)
    _agent_changes(ws)
    cand = bc("workspace").capture_candidate(r, ws)
    expected = ("src/new.py", "src/old.py", "src/parser.py")
    assert cand.paths == expected
    assert cand.source_paths == expected
    assert isinstance(cand.patch, bytes)
    text = cand.patch.decode()
    for rel in expected:
        assert "diff --git a/%s b/%s" % (rel, rel) in text
    assert "pycache" not in text and ".cache" not in text and ".pytest_cache" not in text
    # Applying the patch to a clean copy of the base reproduces all three changes and nothing else.
    dest = G.apply_to_clean_copy(repo, r.base, cand.patch, tmp_path / "copy")
    assert (dest / "src" / "parser.py").read_text() == "def parse(text):\n    return text.split(',')\n"
    assert not (dest / "src" / "old.py").exists()
    assert (dest / "src" / "new.py").read_text() == "NEW = 1\n"
    assert not (dest / ".cache").exists() and not (dest / "src" / "__pycache__").exists()
    porcelain = G.git(dest, "status", "--porcelain").stdout.decode().splitlines()
    changed = sorted(line[3:] for line in porcelain)
    assert changed == list(expected)


def test_capture_never_stages_anything_and_leaves_the_checkout_alone(repo, run_dir):
    before = G.checkout_state(repo)
    r, ws = make_ws(repo, run_dir)
    _agent_changes(ws)
    bc("workspace").capture_candidate(r, ws)
    assert G.git(ws.root, "diff", "--cached", "--quiet").returncode == 0  # worktree index untouched
    assert G.out(ws.root, "diff", "--cached", "--name-only") == ""
    assert G.checkout_state(repo) == before
    # The new file is still untracked in the agent's worktree, not added to its index.
    assert "?? src/new.py" in G.out(ws.root, "status", "--porcelain")


def test_patch_is_full_index_binary_capable_without_renames(repo, run_dir, tmp_path):
    r, ws = make_ws(repo, run_dir)
    png = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff\xfe"
    (ws.root / "assets").mkdir()
    (ws.root / "assets" / "pic.png").write_bytes(png)
    (ws.root / "src" / "util2.py").write_text(G.FILES["src/util.py"])
    (ws.root / "src" / "util.py").unlink()
    cand = bc("workspace").capture_candidate(r, ws)
    text = cand.patch.decode("utf-8", "replace")
    assert "GIT binary patch" in text
    assert re.search(r"^index [0-9a-f]{40}\.\.[0-9a-f]{40}", text, re.M)
    assert "rename from" not in text and "similarity index" not in text
    assert "deleted file mode" in text and "new file mode" in text
    assert cand.paths == ("assets/pic.png", "src/util.py", "src/util2.py")
    assert cand.source_paths == ("src/util.py", "src/util2.py")
    dest = G.apply_to_clean_copy(repo, r.base, cand.patch, tmp_path / "copy")
    assert (dest / "assets" / "pic.png").read_bytes() == png


def test_paths_sort_by_utf8_bytes_and_unusual_names_survive(repo, run_dir, tmp_path):
    r, ws = make_ws(repo, run_dir)
    names = ["src/a.py", "src/B.py", "src/_z.py", "src/with space.py", unicodedata.normalize("NFC", "src/\u00fcn\u00ef.py")]
    for n in names:
        edit(ws, n, "X = 1\n")
    cand = bc("workspace").capture_candidate(r, ws)
    expected = tuple(sorted(names, key=lambda s: s.encode("utf-8")))
    assert tuple(unicodedata.normalize("NFC", p) for p in cand.paths) == expected
    assert tuple(unicodedata.normalize("NFC", p) for p in cand.source_paths) == expected
    dest = G.apply_to_clean_copy(repo, r.base, cand.patch, tmp_path / "copy")
    assert (dest / "src" / "with space.py").read_text() == "X = 1\n"


def test_docs_tests_and_config_only_changes_count_no_source(repo, run_dir):
    """AT11: README.md, tests/test_parser.py and config.toml change three paths and zero source files."""
    r, ws = make_ws(repo, run_dir)
    edit(ws, "README.md", "# changed\n")
    edit(ws, "tests/test_parser.py", "# changed\n")
    edit(ws, "config.toml", "[x]\n")
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.paths == ("README.md", "config.toml", "tests/test_parser.py")
    assert cand.source_paths == ()
    assert len(cand.patch) > 0


def test_deleting_or_adding_only_tests_and_docs_counts_no_source(repo, run_dir):
    r, ws = make_ws(repo, run_dir)
    (ws.root / "tests" / "test_parser.py").unlink()
    edit(ws, "tests/test_new.py", "x = 1\n")
    edit(ws, "docs/extra.md", "x\n")
    edit(ws, "tests/fixtures/data.json", "{}\n")
    cand = bc("workspace").capture_candidate(r, ws)
    assert len(cand.paths) == 4
    assert cand.source_paths == ()


def test_deleting_a_source_file_counts_as_source(repo, run_dir):
    r, ws = make_ws(repo, run_dir)
    (ws.root / "src" / "old.py").unlink()
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.paths == ("src/old.py",)
    assert cand.source_paths == ("src/old.py",)


def test_source_alongside_docs_keeps_the_complete_patch(repo, run_dir):
    r, ws = make_ws(repo, run_dir)
    edit(ws, "src/parser.py", "x = 2\n")
    edit(ws, "README.md", "more\n")
    edit(ws, "tests/test_parser.py", "# t\n")
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.paths == ("README.md", "src/parser.py", "tests/test_parser.py")
    assert cand.source_paths == ("src/parser.py",)


def test_mode_only_change_is_captured_but_is_not_source(repo, run_dir, tmp_path):
    r, ws = make_ws(repo, run_dir)
    (ws.root / "src" / "parser.py").chmod(0o755)
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.paths == ("src/parser.py",)
    assert cand.source_paths == ()
    assert "old mode 100644" in cand.patch.decode() and "new mode 100755" in cand.patch.decode()


def test_no_changes_gives_an_empty_candidate(repo, run_dir):
    r, ws = make_ws(repo, run_dir)
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.patch == b""
    assert cand.paths == () and cand.source_paths == ()


def test_commits_made_by_the_agent_still_appear_in_the_patch_from_base(repo, run_dir, tmp_path):
    r, ws = make_ws(repo, run_dir)
    edit(ws, "src/parser.py", "committed = 1\n")
    G.git(ws.root, "commit", "-q", "-am", "agent commit")
    edit(ws, "src/new.py", "NEW = 1\n")
    cand = bc("workspace").capture_candidate(r, ws)
    assert cand.paths == ("src/new.py", "src/parser.py")
    dest = G.apply_to_clean_copy(repo, r.base, cand.patch, tmp_path / "copy")
    assert (dest / "src" / "parser.py").read_text() == "committed = 1\n"


def test_candidate_adding_a_symlink_is_rejected(repo, run_dir):
    r, ws = make_ws(repo, run_dir)
    os.symlink("/etc/passwd", str(ws.root / "src" / "link.py"))
    with pytest.raises(bc("contracts").BloomError) as ei:
        bc("workspace").capture_candidate(r, ws)
    assert ei.value.code == "candidate_invalid"


def test_capture_snapshot_excludes_what_runs_later(repo, run_dir):
    """The patch is the snapshot before testing; later writes are not in an earlier candidate."""
    r, ws = make_ws(repo, run_dir)
    edit(ws, "src/parser.py", "x = 3\n")
    cand = bc("workspace").capture_candidate(r, ws)
    edit(ws, "src/test_artifact.out", "from the test run\n")
    assert b"test_artifact" not in cand.patch


# ---------------------------------------------------------------- is_source (section 4.7)


@pytest.mark.parametrize(
    "path",
    [
        "src/parser.py", "setup.py", "Makefile", "bin/run", "src/main.js", "lib/a/b/c.rs",
        "Tests/x.py", "Docs/a.py", "SPEC/x.py", "src/test.py", "src/tests.py", "contest_utils.py",
        "src/testing/x.py", "src/latest.py", "archive.tar.gz", "src/data.bin",
    ],
)
def test_is_source_true(path):
    assert bc("workspace").is_source(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "tests/test_parser.py", "test/foo.py", "spec/a.rb", "specs/a.rb", "fixtures/x.py", "docs/conf.py",
        "src/__pycache__/a.py", "pkg/tests/deep/x.py", "src/fixtures/gen.py",
        "README.md", "config.toml", "data.csv", "notes.txt", "poetry.lock", "package.json", "a/b/CONFIG.JSON",
        "logo.PNG", "x.svg", "x.pdf", "ci.yml", "ci.yaml", "x.rst", "x.xml", "x.gif", "x.ico", "x.jpg", "x.jpeg",
        "x.webp", "x.pkl",
        "test_foo.py", "src/test_foo.py", "src/foo_test.py", "src/foo_test.go", "src/foo_test",
    ],
)
def test_is_source_false(path):
    assert bc("workspace").is_source(path) is False


# ---------------------------------------------------------------- removal


def test_remove_workspace_unregisters_and_deletes_only_its_own_directories(repo, run_dir):
    r = repository(repo)
    w = bc("workspace")
    d = w.create_workspace(r, run_dir, "d")
    c = w.create_workspace(r, run_dir, "c")
    edit(d, "junk.txt", "x")
    edit(d, "src/parser.py", "dirty\n")
    edit(d, ".cache/x", "ignored")
    w.remove_workspace(r, d)
    for p in (d.root, d.home, d.config, d.tmp):
        assert not p.exists()
    assert d.root.resolve() not in G.worktree_paths(repo)
    assert c.root.resolve() in G.worktree_paths(repo)
    assert c.root.is_dir() and c.home.is_dir() and c.config.is_dir() and c.tmp.is_dir()
    assert (run_dir / "run.json").read_text() == "{}"
    assert run_dir.is_dir()
    w.remove_workspace(r, c)
    assert G.worktree_paths(repo) == [repo.resolve()]
    admin = repo / ".git" / "worktrees"
    assert not admin.exists() or list(admin.iterdir()) == []


def test_remove_workspace_never_prunes_other_worktrees(repo, run_dir, tmp_path):
    stale = tmp_path / "stale-wt"
    G.git(repo, "worktree", "add", "-q", "--detach", str(stale))
    live = tmp_path / "live-wt"
    G.git(repo, "worktree", "add", "-q", "--detach", str(live))
    shutil.rmtree(str(stale))  # now prunable, and `git worktree prune` would delete its admin entry
    r, ws = make_ws(repo, run_dir)
    bc("workspace").remove_workspace(r, ws)
    admin = sorted(p.name for p in (repo / ".git" / "worktrees").iterdir())
    assert "stale-wt" in admin and "live-wt" in admin
    assert live.is_dir()


def test_checkout_is_unchanged_after_a_full_attempt_lifecycle(repo, run_dir):
    before = G.checkout_state(repo)
    r = repository(repo)
    w = bc("workspace")
    for arm in ("d", "c"):
        ws = w.create_workspace(r, run_dir, arm)
        _agent_changes(ws)
        w.capture_candidate(r, ws)
        w.remove_workspace(r, ws)
    assert G.checkout_state(repo) == before
    assert G.worktree_paths(repo) == [repo.resolve()]


# ---------------------------------------------------------------- apply_candidate


def _candidate(repo, run_dir):
    r, ws = make_ws(repo, run_dir)
    _agent_changes(ws)
    cand = bc("workspace").capture_candidate(r, ws)
    bc("workspace").remove_workspace(r, ws)
    return r, cand


def test_apply_installs_the_patch_unstaged_and_leaves_head_and_index_alone(repo, run_dir):
    r, cand = _candidate(repo, run_dir)
    index_before = (repo / ".git" / "index").read_bytes()
    head_before = G.head(repo)
    bc("workspace").apply_candidate(r, cand)
    assert (repo / "src" / "parser.py").read_text() == "def parse(text):\n    return text.split(',')\n"
    assert not (repo / "src" / "old.py").exists()
    assert (repo / "src" / "new.py").read_text() == "NEW = 1\n"
    assert G.head(repo) == head_before
    assert G.out(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert G.out(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"


def test_apply_refuses_when_head_moved_and_changes_nothing(repo, run_dir):
    r, cand = _candidate(repo, run_dir)
    (repo / "README.md").write_text("# moved\n")
    G.git(repo, "commit", "-q", "-am", "someone committed")
    before = G.checkout_state(repo)
    with pytest.raises(bc("contracts").BloomError) as ei:
        bc("workspace").apply_candidate(r, cand)
    assert ei.value.code == "checkout_changed"
    assert G.checkout_state(repo) == before


def test_apply_refuses_when_the_checkout_became_dirty_and_keeps_the_users_edit(repo, run_dir):
    r, cand = _candidate(repo, run_dir)
    (repo / "README.md").write_text("my unsaved work\n")
    before = G.checkout_state(repo)
    with pytest.raises(bc("contracts").BloomError) as ei:
        bc("workspace").apply_candidate(r, cand)
    assert ei.value.code == "checkout_changed"
    assert G.checkout_state(repo) == before
    assert (repo / "README.md").read_text() == "my unsaved work\n"
