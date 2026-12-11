import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "cleanup_agent_worktree.py"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(("git", "-C", str(root), *args), text=True).strip()


def run_cleanup(root: Path, target: Path, ref: str = "refs/remotes/origin/feature") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (sys.executable, str(SCRIPT), str(root), str(target), ref), capture_output=True, text=True
    )


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "canonical"
    root.mkdir()
    git(root, "init", "-q", "--initial-branch=main")
    git(root, "config", "user.name", "Cleanup test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "commit", "-q", "--allow-empty", "-m", "base")
    worktree = tmp_path / "agent-feature"
    git(root, "worktree", "add", "-q", "-b", "feature", str(worktree))
    git(worktree, "commit", "-q", "--allow-empty", "-m", "agent work")
    git(root, "update-ref", "refs/remotes/origin/feature", "feature")
    return root, worktree


def test_removes_clean_pushed_worktree(repo: tuple[Path, Path]) -> None:
    root, worktree = repo
    result = run_cleanup(root, worktree)
    assert result.returncode == 0, result.stderr
    assert not worktree.exists()
    assert git(root, "rev-parse", "feature")  # the branch itself is kept


def test_refuses_unpushed_commit(repo: tuple[Path, Path]) -> None:
    root, worktree = repo
    git(worktree, "commit", "-q", "--allow-empty", "-m", "not pushed")
    result = run_cleanup(root, worktree)
    assert result.returncode == 1
    assert "is not contained in refs/remotes/origin/feature" in result.stderr
    assert worktree.exists()


@pytest.mark.parametrize("filename", ["notes.txt", "__pycache__/x.pyc"])
def test_refuses_untracked_or_ignored_files(repo: tuple[Path, Path], filename: str) -> None:
    root, worktree = repo
    (worktree / ".gitignore").write_text("__pycache__/\n")
    git(worktree, "add", ".gitignore")
    git(worktree, "commit", "-q", "-m", "ignore")
    git(root, "update-ref", "refs/remotes/origin/feature", "feature")
    path = worktree / filename
    path.parent.mkdir(exist_ok=True)
    path.write_text("local")
    result = run_cleanup(root, worktree)
    assert result.returncode == 1
    assert "changes, untracked or ignored files" in result.stderr
    assert path.exists()


def test_refuses_local_branch_ref(repo: tuple[Path, Path]) -> None:
    root, worktree = repo
    result = run_cleanup(root, worktree, "refs/heads/feature")
    assert result.returncode == 1
    assert "remote-tracking ref" in result.stderr
    assert worktree.exists()


def test_refuses_canonical_checkout_and_nested_paths(repo: tuple[Path, Path]) -> None:
    root, _ = repo
    for target in (root, root / "nested"):
        result = run_cleanup(root, target)
        assert result.returncode == 1
        assert "outside the canonical checkout" in result.stderr
    assert root.exists()


def test_refuses_directory_that_is_not_a_linked_worktree(repo: tuple[Path, Path], tmp_path: Path) -> None:
    root, _ = repo
    other = tmp_path / "other-repo"
    other.mkdir()
    git(other, "init", "-q")
    result = run_cleanup(root, other)
    assert result.returncode == 1
    assert "is not a linked worktree" in result.stderr
    assert other.exists()


def test_refuses_when_root_is_not_checkout_root(repo: tuple[Path, Path]) -> None:
    root, worktree = repo
    (root / "sub").mkdir()
    result = run_cleanup(root / "sub", worktree)
    assert result.returncode == 1
    assert "is not the root of a Git checkout" in result.stderr
    assert worktree.exists()
