"""Tests for scripts/cleanup_agent_worktree.py (issue #12: no worktree left behind).

Each test builds a throw-away origin repository and a clone, then creates linked
worktrees with plain git, as an agent would.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup_agent_worktree.py"
IDENTITY = ("-c", "user.name=Cleanup test", "-c", "user.email=test@example.invalid")


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(("git", "-C", str(root), *IDENTITY, *args), text=True).strip()


def run(cwd: Path, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (sys.executable, str(SCRIPT), *args), cwd=cwd, input=stdin, capture_output=True, text=True
    )


def commit_file(root: Path, name: str, content: str, message: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git(root, "add", name)
    git(root, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", "--initial-branch=main", str(origin))
    root = tmp_path / "canonical"
    git(tmp_path, "clone", "-q", str(origin), str(root))
    git(root, "switch", "-q", "-c", "main")
    commit_file(root, ".gitignore", "__pycache__/\n*.xlsx\n", "base")
    git(root, "push", "-q", "-u", "origin", "main")
    return root


def add_worktree(root: Path, name: str) -> Path:
    path = root.parent / name
    git(root, "worktree", "add", "-q", "-b", name, str(path), "origin/main")
    return path


def worktree_paths(root: Path) -> list[Path]:
    listing = git(root, "worktree", "list", "--porcelain")
    return [Path(line.split(" ", 1)[1]) for line in listing.splitlines() if line.startswith("worktree ")]


def merge_into_main(root: Path, branch: str, how: str) -> None:
    """Integrate ``branch`` into origin/main the way GitHub would."""
    git(root, "switch", "-q", "main")
    if how == "merge":
        git(root, "merge", "-q", "--no-ff", "-m", f"Merge {branch}", branch)
    elif how == "squash":
        git(root, "merge", "-q", "--squash", branch)
        git(root, "commit", "-q", "-m", f"{branch} (squashed)")
    elif how == "rebase":
        commit_file(root, "unrelated.txt", "main moved\n", "chore: main moved meanwhile")
        for sha in git(root, "rev-list", "--reverse", f"main..{branch}").split():
            git(root, "cherry-pick", sha)
    git(root, "push", "-q", "origin", "main")


@pytest.fixture
def finished(repo: Path) -> Path:
    """A worktree with two commits, pushed, then merged into origin/main."""
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    commit_file(worktree, "b.txt", "b\n", "feat: b")
    git(worktree, "push", "-q", "-u", "origin", "feature")
    merge_into_main(repo, "feature", "merge")
    return worktree


# --- what is removed ---------------------------------------------------------------------


@pytest.mark.parametrize("how", ["merge", "squash", "rebase"])
def test_removes_a_clean_worktree_whatever_the_merge_method(repo: Path, how: str) -> None:
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    commit_file(worktree, "b.txt", "b\n", "feat: b")
    git(worktree, "push", "-q", "-u", "origin", "feature")
    merge_into_main(repo, "feature", how)

    result = run(repo, "prune")

    assert result.returncode == 0, result.stderr
    expected = {"merge": "merged into", "squash": "squash-merged into", "rebase": "rebase-merged into"}[how]
    assert "REMOVED" in result.stdout and expected in result.stdout
    assert not worktree.exists()
    assert worktree_paths(repo) == [repo]
    assert git(repo, "rev-parse", "feature")  # the branch and its commits are kept


def test_cache_files_do_not_block_removal(finished: Path) -> None:
    (finished / "__pycache__").mkdir()
    (finished / "__pycache__" / "x.pyc").write_bytes(b"cache")
    assert run(finished.parent / "canonical", "prune").returncode == 0
    assert not finished.exists()


def test_running_twice_is_harmless(finished: Path) -> None:
    root = finished.parent / "canonical"
    first, second = run(root, "prune"), run(root, "prune")
    assert first.returncode == second.returncode == 0
    assert "REMOVED" in first.stdout
    assert second.stdout.strip() == "No linked worktree."


def test_stale_entry_of_a_deleted_directory_is_pruned(finished: Path) -> None:
    root = finished.parent / "canonical"
    subprocess.run(("rm", "-rf", str(finished)), check=True)
    result = run(root, "prune")
    assert "REMOVED" in result.stdout and "stale entry" in result.stdout
    assert worktree_paths(root) == [root]


# --- what is kept ------------------------------------------------------------------------


def test_keeps_uncommitted_changes(finished: Path) -> None:
    (finished / "a.txt").write_text("edited\n")
    result = run(finished.parent / "canonical", "prune")
    assert "KEEP" in result.stdout and "changed or untracked" in result.stdout
    assert (finished / "a.txt").read_text() == "edited\n"


def test_keeps_untracked_files(finished: Path) -> None:
    (finished / "notes.txt").write_text("draft\n")
    result = run(finished.parent / "canonical", "prune")
    assert "changed or untracked" in result.stdout
    assert (finished / "notes.txt").exists()


def test_keeps_ignored_files_that_are_not_caches(finished: Path) -> None:
    (finished / "data.xlsx").write_text("local data\n")
    result = run(finished.parent / "canonical", "prune")
    assert "ignored file(s) that are not caches, e.g. data.xlsx" in result.stdout
    assert (finished / "data.xlsx").exists()


def test_keeps_commits_not_integrated(finished: Path) -> None:
    commit_file(finished, "c.txt", "c\n", "feat: c, never merged")
    result = run(finished.parent / "canonical", "prune")
    assert "commits not integrated into refs/remotes/origin/main" in result.stdout
    assert finished.exists()


def test_keeps_a_worktree_in_use_by_a_running_agent(finished: Path) -> None:
    agent = subprocess.Popen(("sleep", "30"), cwd=finished)
    try:
        result = run(finished.parent / "canonical", "prune")
    finally:
        agent.kill()
        agent.wait()
    assert f"in use by process {agent.pid} (sleep)" in result.stdout
    assert finished.exists()


def test_keeps_a_locked_worktree(finished: Path) -> None:
    root = finished.parent / "canonical"
    git(root, "worktree", "lock", str(finished))
    assert "locked" in run(root, "prune").stdout
    assert finished.exists()


def test_never_touches_the_main_checkout(finished: Path) -> None:
    root = finished.parent / "canonical"
    result = run(root, "remove", str(root))
    assert result.returncode == 1
    assert "main checkout" in result.stderr
    assert (root / ".git").exists()


def test_dry_run_and_list_change_nothing(finished: Path) -> None:
    root = finished.parent / "canonical"
    assert "WOULD REMOVE" in run(root, "prune", "--dry-run").stdout
    listing = run(root, "list").stdout
    assert "KEEP" in listing and "main checkout" in listing and "WOULD REMOVE" in listing
    assert finished.exists()


def _advance_main(repo: Path, name: str, content: str) -> None:
    git(repo, "switch", "-q", "main")
    commit_file(repo, name, content, f"main: {name}")
    git(repo, "push", "-q", "origin", "main")


def test_keeps_a_change_that_main_only_matches_up_to_whitespace(repo: Path) -> None:
    """git cherry / patch-id ignore whitespace: 'a b' on the branch is not 'ab' on main."""
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "m.py", 'MESSAGE = "a b"\n', "feat: spaced message")
    _advance_main(repo, "m.py", 'MESSAGE = "ab"\n')

    result = run(repo, "prune")

    assert result.returncode == 0, result.stderr
    assert "commits not integrated" in result.stdout
    assert worktree.exists()


def test_keeps_content_added_by_a_merge_commit(repo: Path) -> None:
    """Every ordinary commit is on main, but the merge commit itself adds a file."""
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    git(worktree, "switch", "-q", "-c", "side", "origin/main")
    commit_file(worktree, "b.txt", "b\n", "feat: b")
    git(worktree, "switch", "-q", "feature")
    git(worktree, "merge", "-q", "--no-ff", "--no-commit", "side")
    commit_file(worktree, "unmerged.txt", "only in the merge\n", "merge side with an extra file")
    git(repo, "switch", "-q", "main")
    for sha in (git(worktree, "rev-parse", "HEAD^1"), git(worktree, "rev-parse", "side")):
        git(repo, "cherry-pick", sha)
    git(repo, "push", "-q", "origin", "main")

    result = run(repo, "prune")

    assert "commits not integrated" in result.stdout
    assert worktree.exists()


def test_keeps_a_file_that_main_changed_again_after_the_squash(repo: Path) -> None:
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    git(worktree, "push", "-q", "-u", "origin", "feature")
    merge_into_main(repo, "feature", "squash")
    _advance_main(repo, "a.txt", "a, then edited on main\n")

    result = run(repo, "prune")

    assert "commits not integrated" in result.stdout
    assert worktree.exists()


def test_keeps_a_detached_head_integrated_by_content_only(repo: Path) -> None:
    """No branch holds a detached commit: removing its worktree would orphan it."""
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    sha = git(worktree, "rev-parse", "HEAD")
    git(worktree, "switch", "-q", "--detach")
    git(repo, "branch", "-q", "-D", "feature")
    merge_into_main(repo, sha, "squash")

    result = run(repo, "prune")

    assert "detached HEAD not in refs/remotes/origin/main history" in result.stdout
    assert worktree.exists()
    assert git(worktree, "rev-parse", "HEAD") == sha


def test_removes_a_detached_head_already_in_main_history(repo: Path) -> None:
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    git(worktree, "switch", "-q", "--detach")
    git(worktree, "push", "-q", "origin", "HEAD:main")

    result = run(repo, "prune")

    assert result.returncode == 0, result.stderr
    assert "REMOVED" in result.stdout and "[detached]: merged into" in result.stdout
    assert not worktree.exists()


# --- single removal, legacy form ---------------------------------------------------------


def test_remove_is_idempotent(finished: Path) -> None:
    root = finished.parent / "canonical"
    first = run(root, "remove", str(finished))
    second = run(root, "remove", str(finished))
    assert first.returncode == second.returncode == 0
    assert "already removed" in second.stdout


def test_legacy_form_still_works_and_checks_its_arguments(finished: Path) -> None:
    root = finished.parent / "canonical"
    assert run(root, str(root), str(finished), "refs/heads/main").returncode == 1
    assert run(root, str(root / "sub"), str(finished), "refs/remotes/origin/main").returncode == 1
    result = run(root, str(root), str(finished), "refs/remotes/origin/feature")
    assert result.returncode == 0, result.stderr
    assert not finished.exists()


def test_remove_refuses_a_directory_that_is_not_a_worktree(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    result = run(repo, "remove", str(other))
    assert result.returncode == 1
    assert "not a linked worktree" in result.stderr


# --- hooks -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add ../x",
        "git -C /repo worktree add -b feat ../x origin/main",
        "cd /repo && git worktree add ../x",
        "bash -lc 'git worktree add ../x'",
    ],
)
def test_hook_denies_worktree_creation(repo: Path, command: str) -> None:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    result = run(repo, "hook", stdin=json.dumps(payload))
    decision = json.loads(result.stdout)["hookSpecificOutput"]
    assert result.returncode == 0
    assert decision["permissionDecision"] == "deny"
    assert "main checkout" in decision["permissionDecisionReason"]


def test_hook_denies_claude_enter_worktree_tool(repo: Path) -> None:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "EnterWorktree", "tool_input": {}}
    assert json.loads(run(repo, "hook", stdin=json.dumps(payload)).stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("command", ["git worktree list", "git status", "echo 'git worktree add is forbidden'"])
def test_hook_allows_other_commands(repo: Path, command: str) -> None:
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    assert json.loads(run(repo, "hook", stdin=json.dumps(payload)).stdout) == {}


def test_stop_hook_cleans_up_reports_and_logs(finished: Path) -> None:
    root = finished.parent / "canonical"
    payload = {"hook_event_name": "Stop", "cwd": str(root), "session_id": "test"}
    result = run(root, "hook", "--fetch", stdin=json.dumps(payload))
    assert result.returncode == 0
    assert "REMOVED" in json.loads(result.stdout)["systemMessage"]
    assert not finished.exists()
    log = (root / ".git" / "agent-worktree-cleanup.log").read_text()
    assert "Stop: REMOVED" in log


def test_stop_hook_outside_git_is_silent(tmp_path: Path) -> None:
    payload = {"hook_event_name": "Stop", "cwd": str(tmp_path)}
    result = run(tmp_path, "hook", stdin=json.dumps(payload))
    assert result.returncode == 0 and json.loads(result.stdout) == {}


def test_install_hooks_is_idempotent_and_post_merge_cleans_after_pull(repo: Path) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / SCRIPT.name).write_bytes(SCRIPT.read_bytes())
    (repo / "scripts" / SCRIPT.name).chmod(0o755)
    first, second = run(repo, "install-hooks"), run(repo, "install-hooks")
    assert "INSTALLED" in first.stdout and "UNCHANGED" in second.stdout
    codex = json.loads((repo / ".codex" / "hooks.json").read_text())
    assert {"PreToolUse", "Stop"} <= set(codex["hooks"])
    assert os.access(repo / ".git" / "hooks" / "post-merge", os.X_OK)

    # An agent's branch is merged on the remote; the maintainer pulls main.
    worktree = add_worktree(repo, "feature")
    commit_file(worktree, "a.txt", "a\n", "feat: a")
    git(worktree, "push", "-q", "-u", "origin", "feature")
    remote_side = repo.parent / "remote-side"
    git(repo.parent, "clone", "-q", str(repo.parent / "origin.git"), str(remote_side))
    git(remote_side, "merge", "-q", "--no-ff", "-m", "Merge feature", "origin/feature")
    git(remote_side, "push", "-q", "origin", "main")
    assert worktree.exists()

    git(repo, "pull", "-q", "--no-rebase", "origin", "main")

    assert not worktree.exists()
    assert "post-merge: REMOVED" in (repo / ".git" / "agent-worktree-cleanup.log").read_text()


def test_install_hooks_keeps_an_unrelated_post_merge_hook(repo: Path) -> None:
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.write_text("#!/bin/sh\necho mine\n")
    result = run(repo, "install-hooks")
    assert "an unrelated hook already exists" in result.stdout
    assert hook.read_text() == "#!/bin/sh\necho mine\n"
