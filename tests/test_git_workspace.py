import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_git_workspace.py"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(("git", "-C", str(root), *args), text=True).strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "--initial-branch=main")
    git(tmp_path, "config", "user.name", "Workspace test")
    git(tmp_path, "config", "user.email", "test@example.invalid")
    git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp_path / "scripts").mkdir()
    shutil.copy2(SCRIPT, tmp_path / "scripts" / SCRIPT.name)
    (tmp_path / "folder").mkdir()
    return tmp_path


def run_guard(root: Path, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        (str(root / "scripts" / SCRIPT.name),), cwd=cwd or root, capture_output=True, text=True
    )


def test_accepts_checkout_root(checkout: Path) -> None:
    assert run_guard(checkout).returncode == 0


def test_rejects_subdirectory(checkout: Path) -> None:
    result = run_guard(checkout, checkout / "folder")
    assert result.returncode == 1
    assert "checkout root" in result.stderr


def test_rejects_nested_checkout(checkout: Path) -> None:
    git(checkout / "folder", "init", "-q")
    result = run_guard(checkout)
    assert result.returncode == 1
    assert "Nested Git repositories: folder" in result.stderr


def test_accepts_declared_submodule(checkout: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    submodule = tmp_path_factory.mktemp("submodule")
    git(submodule, "init", "-q")
    git(submodule, "-c", "user.name=Workspace test", "-c", "user.email=test@example.invalid",
        "commit", "-q", "--allow-empty", "-m", "submodule")
    git(checkout, "-c", "protocol.file.allow=always", "submodule",
        "add", "-q", str(submodule), "module")
    assert run_guard(checkout).returncode == 0


def test_rejects_diverged_main_from_feature_branch(checkout: Path) -> None:
    git(checkout, "switch", "-q", "-c", "remote-side")
    git(checkout, "commit", "-q", "--allow-empty", "-m", "remote change")
    git(checkout, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(checkout, "switch", "-q", "main")
    git(checkout, "commit", "-q", "--allow-empty", "-m", "local change")
    git(checkout, "switch", "-q", "-c", "feature")
    result = run_guard(checkout)
    assert result.returncode == 1
    assert "main diverges from origin/main (1 ahead, 1 behind)" in result.stderr
