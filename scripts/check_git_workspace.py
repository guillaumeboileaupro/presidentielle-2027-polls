#!/usr/bin/env python3
"""Check repository placement and local Git references before agent work."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def git(directory: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ("git", "-C", str(directory), *args), capture_output=True, check=check
    )


def declared_submodules(root: Path) -> set[Path]:
    if not (root / ".gitmodules").is_file():
        return set()
    config = git(
        root, "config", "--null", "--file", ".gitmodules", "--get-regexp",
        r"^submodule\..*\.path$", check=False,
    )
    if config.returncode not in (0, 1):
        raise ValueError(os.fsdecode(config.stderr).strip())
    declared = {
        record.partition(b"\n")[2]
        for record in config.stdout.split(b"\0") if record
    }
    index = git(root, "ls-files", "--stage", "-z").stdout
    return {
        root / os.fsdecode(path)
        for record in index.split(b"\0")
        for metadata, _, path in [record.partition(b"\t")]
        if metadata.startswith(b"160000 ") and metadata.endswith(b" 0") and path in declared
    }


def nested_repositories(root: Path) -> list[Path]:
    def raise_walk_error(error: OSError) -> None:
        raise error

    submodules = declared_submodules(root)
    nested = []
    for directory, dirs, files in os.walk(root, onerror=raise_walk_error):
        path = Path(directory)
        if path != root and (
            ".git" in dirs or ".git" in files
            or ("HEAD" in files and "objects" in dirs and "refs" in dirs)
        ):
            nested.append(path.relative_to(root))
            dirs.clear()
            continue
        dirs[:] = [name for name in dirs if name != ".git" and path / name not in submodules]
    return sorted(nested)


def check_workspace(root: Path) -> None:
    script_root = Path(__file__).resolve().parents[1]
    git_root = Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").stdout.rstrip(b"\n")))
    if root != git_root or root != script_root:
        raise ValueError(f"Run this script from its checkout root ({script_root}).")

    parent = git(root.parent, "rev-parse", "--show-toplevel", check=False)
    if parent.returncode == 0:
        raise ValueError(f"Checkout is nested inside {os.fsdecode(parent.stdout).strip()}.")

    nested = nested_repositories(root)
    if nested:
        raise ValueError("Nested Git repositories: " + ", ".join(map(str, nested)))

    ahead, behind = map(int, git(
        root, "rev-list", "--left-right", "--count", "refs/heads/main...refs/remotes/origin/main"
    ).stdout.split())
    if ahead and behind:
        raise ValueError(f"main diverges from origin/main ({ahead} ahead, {behind} behind).")
    if ahead:
        raise ValueError(f"main is {ahead} commit(s) ahead of origin/main.")
    branch = git(root, "symbolic-ref", "--short", "HEAD").stdout.strip()
    upstream = git(root, "rev-parse", "--symbolic-full-name", "@{upstream}", check=False)
    if branch != b"main" and upstream.returncode == 0:
        tracking_ref = os.fsdecode(upstream.stdout.strip())
        ahead, behind = map(int, git(
            root, "rev-list", "--left-right", "--count", f"HEAD...{tracking_ref}"
        ).stdout.split())
        if ahead and behind and tracking_ref != "refs/remotes/origin/main":
            raise ValueError(f"Current branch diverges from {tracking_ref} ({ahead} ahead, {behind} behind).")


if __name__ == "__main__":
    try:
        check_workspace(Path.cwd())
    except subprocess.CalledProcessError as error:
        sys.exit(f"Git workspace check failed: {os.fsdecode(error.stderr).strip()}")
    except (OSError, ValueError) as error:
        sys.exit(f"Git workspace check failed: {error}")
    print("Git workspace check passed.")
