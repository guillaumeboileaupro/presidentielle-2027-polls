#!/usr/bin/env python3
"""Remove a finished agent worktree, only when nothing in it can be lost.

Run after the agent exits, from the canonical checkout:

    ./scripts/cleanup_agent_worktree.py <canonical root> <worktree> refs/remotes/origin/<branch>

The worktree is removed only if it is a linked worktree of the canonical
checkout, lies outside it, has no changes, untracked or ignored files, and its
HEAD is already contained in the given remote-tracking ref. The branch is kept.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path


def git(directory: Path, *args: str) -> str:
    return subprocess.check_output(
        ("git", "-C", str(directory), *args), text=True, stderr=subprocess.PIPE
    ).strip()


def linked_worktrees(root: Path) -> set[Path]:
    listing = git(root, "worktree", "list", "--porcelain")
    paths = {
        Path(line.removeprefix("worktree ")).resolve()
        for line in listing.splitlines()
        if line.startswith("worktree ")
    }
    return paths - {root}


def cleanup(root: Path | str, target: Path | str, remote_ref: str) -> None:
    root, target = Path(root).resolve(), Path(target).resolve()
    if root == target or root in target.parents or target in root.parents:
        raise ValueError("Unsafe worktree location: it must lie outside the canonical checkout.")
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError(f"{root} is not the root of a Git checkout.")
    if target not in linked_worktrees(root):
        raise ValueError(f"{target} is not a linked worktree of {root}.")
    if not remote_ref.startswith("refs/remotes/"):
        raise ValueError("A remote-tracking ref (refs/remotes/...) is required.")
    if git(target, "status", "--porcelain", "--untracked-files=all", "--ignored"):
        raise ValueError("Worktree contains changes, untracked or ignored files.")
    head = git(target, "rev-parse", "HEAD")
    is_pushed = subprocess.run(
        ("git", "-C", str(root), "merge-base", "--is-ancestor", head, remote_ref),
        capture_output=True,
        check=False,
    )
    if is_pushed.returncode != 0:
        raise ValueError(f"HEAD {head[:12]} is not contained in {remote_ref}.")
    git(root, "worktree", "remove", str(target))
    git(root, "worktree", "prune")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remove a finished, pushed and clean agent worktree.")
    parser.add_argument("root", help="canonical checkout root")
    parser.add_argument("target", help="linked worktree to remove")
    parser.add_argument("remote_ref", help="remote-tracking ref holding the pushed branch")
    args = parser.parse_args(argv)
    try:
        cleanup(args.root, args.target, args.remote_ref)
    except subprocess.CalledProcessError as error:
        print(f"Worktree cleanup refused: {(error.stderr or '').strip()}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"Worktree cleanup refused: {error}", file=sys.stderr)
        return 1
    print(f"Removed worktree {Path(args.target).resolve()}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
