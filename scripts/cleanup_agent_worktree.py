#!/usr/bin/env python3
"""Run after the agent exits, from the canonical checkout."""
import argparse
import subprocess
from pathlib import Path

def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

def cleanup(root, target, remote_ref):
    root, target = Path(root).resolve(), Path(target).resolve()
    if root == target or root in target.parents or target in root.parents:
        raise ValueError("Unsafe worktree location")
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        raise ValueError("Not canonical root")
    if git(target, "status", "--porcelain", "--untracked-files=all", "--ignored"):
        raise ValueError("Worktree contains local files or changes")
    head = git(target, "rev-parse", "HEAD")
    if not remote_ref.startswith("refs/remotes/"):
        raise ValueError("Require a remote tracking ref")
    git(root, "merge-base", "--is-ancestor", head, remote_ref)
    git(root, "worktree", "remove", str(target))
    git(root, "worktree", "prune")

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root")
    parser.add_argument("target")
    parser.add_argument("remote_ref")
    args = parser.parse_args()
    cleanup(args.root, args.target, args.remote_ref)
