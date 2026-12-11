#!/usr/bin/env python3
"""Keep this repository free of git worktrees, without ever losing work.

Project rule: agents work on a branch in the main checkout and never create a
linked worktree. This script enforces it for Claude Code and Codex:

- ``hook`` on PreToolUse denies ``git worktree add`` (also inside ``sh -c``)
  and Claude Code's ``EnterWorktree`` tool;
- ``hook`` on Stop / SessionEnd, and the git post-merge hook, remove every
  linked worktree that can go without losing anything, and report the others.

Commands (run from any checkout of the repository):

    list     [--fetch]             show every worktree and what cleanup would do
    prune    [--fetch] [--dry-run] remove every finished worktree
    hook     [--fetch]             hook for Claude Code and Codex (reads the hook
                                   JSON on stdin): denies worktree creation on
                                   PreToolUse, cleans up on any other event
    remove   <worktree>            remove one worktree the agent declares finished
    install-hooks                  install the git post-merge hook and the
                                   local Codex hook file (.codex/hooks.json)

Legacy form, kept for existing instructions:

    cleanup_agent_worktree.py <canonical root> <worktree> <remote-tracking ref>

A worktree is removed only if every check passes; otherwise it is kept and the
reason is printed. Removal never uses --force:

- it is not the main checkout and is not locked (``git worktree lock``);
- no running process has its current directory inside it;
- it has no change, no untracked file, and no ignored file other than caches;
- its work is in the base branch (default ``origin/main``): regular merge, or
  rebase / squash merge where every path the branch changed has exactly the same
  content in the base (whitespace and merge commits included);
- a detached HEAD is removed only if its commit is in the base history, since no
  branch would keep its commits.

Running it again is harmless: what is already removed is simply not listed.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_BASE = "refs/remotes/origin/main"
CACHE_PARTS = {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "htmlcov"}
CACHE_FILES = {".coverage"}
CACHE_SUFFIXES = (".pyc", ".pyo")
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
GIT_OPTIONS_WITH_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
DENY_REASON = (
    "Worktrees are not used in this repository: work on a branch in the main checkout "
    "(git switch -c <type>/<topic>). See AGENT.md, Git workspace rules."
)
LOG_NAME = "agent-worktree-cleanup.log"
LOCK_NAME = "agent-worktree-cleanup.lock"
HOOK_MARKER = "Installed by scripts/cleanup_agent_worktree.py install-hooks"


class CleanupError(RuntimeError):
    pass


def git(directory: Path, *args: str, check: bool = True, stdin: str | None = None) -> str:
    result = subprocess.run(
        ("git", "-C", str(directory), *args),
        input=stdin,
        capture_output=True,
        text=True,
        env=dict(os.environ, LC_ALL="C"),
        check=False,
    )
    if check and result.returncode != 0:
        raise CleanupError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout if result.returncode == 0 else ""


def git_ok(directory: Path, *args: str) -> bool:
    return subprocess.run(
        ("git", "-C", str(directory), *args), capture_output=True, check=False
    ).returncode == 0


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str | None
    branch: str | None
    is_main: bool
    locked: bool
    prunable: bool


@dataclass(frozen=True)
class Verdict:
    worktree: Worktree
    action: str  # "keep", "remove" or "prune"
    reason: str


def list_worktrees(repo: Path) -> list[Worktree]:
    records = git(repo, "worktree", "list", "--porcelain").strip().split("\n\n")
    worktrees: list[Worktree] = []
    for index, record in enumerate(record for record in records if record.strip()):
        fields: dict[str, str] = {}
        for line in record.splitlines():
            key, _, value = line.partition(" ")
            fields[key] = value
        worktrees.append(
            Worktree(
                path=Path(fields["worktree"]),
                head=fields.get("HEAD"),
                branch=fields.get("branch", "").removeprefix("refs/heads/") or None,
                is_main=index == 0,
                locked="locked" in fields,
                prunable="prunable" in fields,
            )
        )
    return worktrees


def main_checkout(directory: Path) -> Path:
    return list_worktrees(directory)[0].path


def active_processes(path: Path) -> list[str]:
    """Return ``pid (command)`` for every process whose cwd is inside ``path``."""
    proc = Path("/proc")
    if not proc.is_dir():
        raise CleanupError("cannot list processes (no /proc); keeping worktrees")
    resolved = path.resolve()
    found: list[str] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cwd = Path(os.readlink(entry / "cwd"))
            command = (entry / "comm").read_text().strip()
        except OSError:
            continue
        if cwd == resolved or resolved in cwd.parents:
            found.append(f"{entry.name} ({command})")
    return sorted(found)


def is_cache(relative: str) -> bool:
    parts = Path(relative.rstrip("/")).parts
    return (
        any(part in CACHE_PARTS for part in parts)
        or (parts and parts[-1] in CACHE_FILES)
        or relative.endswith(CACHE_SUFFIXES)
    )


def local_files(path: Path) -> tuple[list[str], list[str]]:
    """Return (changed or untracked entries, ignored entries that are not caches)."""
    status = git(path, "status", "--porcelain", "--untracked-files=all", "--ignored")
    changed, ignored = [], []
    for line in status.splitlines():
        code, entry = line[:2], line[3:]
        if code == "!!":
            if not is_cache(entry):
                ignored.append(entry)
        else:
            changed.append(entry)
    return changed, ignored


def creates_worktree(command: str, depth: int = 0) -> bool:
    """Recognize ``git [options] worktree add`` in a shell command line."""
    if depth > 4:
        return False
    lexer = shlex.shlex(command.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return "worktree" in command and "add" in command
    for index, token in enumerate(tokens):
        name = os.path.basename(token)
        tail = tokens[index + 1 :]
        if name in SHELLS:
            for flag, script in zip(tail, tail[1:]):
                if not flag.startswith("-"):
                    break
                if "c" in flag.lstrip("-") and creates_worktree(script, depth + 1):
                    return True
        if name != "git":
            continue
        offset = 0
        while offset < len(tail) and tail[offset].startswith("-"):
            offset += 2 if tail[offset] in GIT_OPTIONS_WITH_VALUE else 1
        if tail[offset : offset + 2] == ["worktree", "add"]:
            return True
    return False


def pre_tool_use_decision(payload: dict[str, object]) -> dict[str, object]:
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(command, list):
        command = " ".join(shlex.quote(str(part)) for part in command)
    if tool == "EnterWorktree" or (isinstance(command, str) and creates_worktree(command)):
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": DENY_REASON,
            }
        }
    return {}


def changed_paths(repo: Path, left: str, right: str) -> set[str]:
    """Paths whose content or mode differs between two commits (renames split in two)."""
    output = git(repo, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", left, right)
    return {path for path in output.split("\0") if path}


def integration(repo: Path, head: str, base: str) -> str | None:
    """Say how ``head`` reached ``base``, or None if some of its work may be missing.

    Outside a plain merge, the work counts as integrated only if every path the
    branch changed since the fork point has exactly the same content (whitespace
    and mode included) in ``base``. This covers rebase and squash merges and the
    content a merge commit adds by itself; ``git cherry`` and ``patch-id`` ignore
    whitespace and merge commits, so they only name the method, never decide.
    A path that ``base`` changed again afterwards keeps the worktree: when in doubt, keep.
    """
    if not git_ok(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}"):
        raise CleanupError(f"base ref {base} does not exist")
    if git_ok(repo, "merge-base", "--is-ancestor", head, base):
        return "merged"
    fork_point = git(repo, "merge-base", head, base, check=False).strip()
    if not fork_point:
        return None
    branch_paths = changed_paths(repo, fork_point, head)
    if not branch_paths or branch_paths & changed_paths(repo, head, base):
        return None
    cherry = git(repo, "cherry", base, head).split()
    return "rebase-merged" if cherry and all(mark == "-" for mark in cherry[0::2]) else "squash-merged"


def assess(repo: Path, worktree: Worktree, base: str) -> Verdict:
    def keep(reason: str) -> Verdict:
        return Verdict(worktree, "keep", reason)

    if worktree.is_main:
        return keep("main checkout")
    if worktree.prunable or not worktree.path.exists():
        return Verdict(worktree, "prune", "directory already gone; stale entry")
    if worktree.locked:
        return keep("locked with git worktree lock")
    processes = active_processes(worktree.path)
    if processes:
        return keep("in use by process " + ", ".join(processes))
    changed, ignored = local_files(worktree.path)
    if changed:
        return keep(f"{len(changed)} changed or untracked file(s), e.g. {changed[0]}")
    if ignored:
        return keep(f"{len(ignored)} ignored file(s) that are not caches, e.g. {ignored[0]}")
    if worktree.head is None:
        return keep("no HEAD")
    how = integration(repo, worktree.head, base)
    if how is None:
        return keep(f"commits not integrated into {base}")
    if worktree.branch is None and how != "merged":
        # No branch holds these commits: removing the worktree would leave them unreachable.
        return keep(f"detached HEAD not in {base} history ({how} by content only)")
    return Verdict(worktree, "remove", f"{how} into {base}")


def fetch_base(repo: Path, base: str) -> str | None:
    """Update ``refs/remotes/<remote>/<branch>``; return a warning on failure."""
    parts = base.removeprefix("refs/remotes/").split("/", 1)
    if not base.startswith("refs/remotes/") or len(parts) != 2:
        return None
    try:
        subprocess.run(
            ("git", "-C", str(repo), "fetch", "--quiet", parts[0], parts[1]),
            capture_output=True, check=True, timeout=30,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        return f"fetch of {base} failed ({type(error).__name__}); using the local ref"
    return None


@contextlib.contextmanager
def cleanup_lock(repo: Path) -> Iterator[bool]:
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    with open(common / LOCK_NAME, "w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def log(repo: Path, message: str) -> None:
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with open(common / LOG_NAME, "a", encoding="utf-8") as handle:
        handle.write(f"{stamp} {message}\n")


def apply(repo: Path, verdicts: list[Verdict], *, dry_run: bool) -> list[str]:
    lines: list[str] = []
    for verdict in verdicts:
        worktree = verdict.worktree
        label = f"{worktree.path} [{worktree.branch or 'detached'}]"
        if verdict.action == "keep":
            lines.append(f"KEEP    {label}: {verdict.reason}")
            continue
        if dry_run:
            lines.append(f"WOULD {verdict.action.upper():6} {label}: {verdict.reason}")
            continue
        if verdict.action == "prune":
            git(repo, "worktree", "prune")
        elif not git_ok(repo, "worktree", "remove", str(worktree.path)):
            if worktree.path.exists():
                lines.append(f"KEEP    {label}: git worktree remove refused")
                continue
        lines.append(f"REMOVED {label}: {verdict.reason}")
    return lines


def run_prune(directory: Path, base: str, *, fetch: bool, dry_run: bool, event: str) -> list[str]:
    repo = main_checkout(directory)
    lines: list[str] = []
    if fetch and (warning := fetch_base(repo, base)):
        lines.append(f"WARNING {warning}")
    with cleanup_lock(repo) as acquired:
        if not acquired:
            return [*lines, "SKIPPED another cleanup is running"]
        verdicts = [assess(repo, worktree, base) for worktree in list_worktrees(repo)]
        lines += apply(repo, [v for v in verdicts if not v.worktree.is_main], dry_run=dry_run)
        if not dry_run:
            log(repo, f"{event}: " + ("; ".join(lines) or "no linked worktree"))
    return lines


def run_remove(directory: Path, target: Path, base: str) -> list[str]:
    repo = main_checkout(directory)
    target = target.resolve()
    if target == repo.resolve():
        raise CleanupError("refusing to remove the main checkout")
    registered = {worktree.path.resolve(): worktree for worktree in list_worktrees(repo)}
    if target not in registered:
        if target.exists():
            raise CleanupError(f"{target} is not a linked worktree of {repo}")
        return [f"NOTHING {target}: already removed"]
    with cleanup_lock(repo) as acquired:
        if not acquired:
            raise CleanupError("another cleanup is running; retry")
        verdict = assess(repo, registered[target], base)
        if verdict.action == "keep":
            raise CleanupError(f"keeping {target}: {verdict.reason}")
        lines = apply(repo, [verdict], dry_run=False)
        log(repo, "remove: " + "; ".join(lines))
    return lines


def run_hook(base: str, *, fetch: bool) -> dict[str, object]:
    """Hook entry point: exit 0 and answer in the Claude Code / Codex hook JSON."""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}
    if payload.get("hook_event_name") == "PreToolUse":
        return pre_tool_use_decision(payload)
    directory = Path(payload.get("cwd") or os.getcwd())
    event = str(payload.get("hook_event_name") or "hook")
    if not git_ok(directory, "rev-parse", "--git-dir"):
        return {}
    try:
        lines = run_prune(directory, base, fetch=fetch, dry_run=False, event=event)
    except (CleanupError, OSError) as error:
        return {"systemMessage": f"Worktree cleanup could not run: {error}"}
    if not lines:
        return {}
    return {"systemMessage": "Worktree cleanup:\n" + "\n".join(lines)}


POST_MERGE_HOOK = f"""#!/bin/sh
# {HOOK_MARKER} (issue #12).
# After a pull into this repository, remove the agent worktrees whose work is merged.
root="$(git rev-parse --show-toplevel)" || exit 0
script="$root/scripts/cleanup_agent_worktree.py"
[ -x "$script" ] || exit 0
"$script" prune --event post-merge || true
"""


def install_hooks(directory: Path) -> list[str]:
    repo = main_checkout(directory)
    lines: list[str] = []
    hooks_path = git(repo, "config", "--get", "core.hooksPath", check=False).strip()
    if hooks_path:
        lines.append(f"SKIPPED git post-merge hook: core.hooksPath is set to {hooks_path}")
    else:
        common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        hook = common / "hooks" / "post-merge"
        if hook.exists() and HOOK_MARKER not in hook.read_text(errors="replace"):
            lines.append(f"SKIPPED {hook}: an unrelated hook already exists")
        else:
            hook.parent.mkdir(exist_ok=True)
            hook.write_text(POST_MERGE_HOOK)
            hook.chmod(0o755)
            lines.append(f"INSTALLED {hook}")

    codex_file = repo / ".codex" / "hooks.json"
    command = f"{shlex.quote(str(repo / 'scripts' / 'cleanup_agent_worktree.py'))} hook --fetch"
    config = json.loads(codex_file.read_text()) if codex_file.exists() else {}
    hooks = config.setdefault("hooks", {})
    wanted = {
        "PreToolUse": {"matcher": "Bash", "hooks": [{"type": "command", "command": command, "timeout": 10}]},
        "Stop": {"hooks": [{"type": "command", "command": command, "timeout": 60}]},
    }
    changed = False
    for event, group in wanted.items():
        groups = hooks.setdefault(event, [])
        if not any(hook.get("command") == command for existing in groups for hook in existing.get("hooks", [])):
            groups.append(group)
            changed = True
    if changed:
        codex_file.parent.mkdir(exist_ok=True)
        codex_file.write_text(json.dumps(config, indent=2, ensure_ascii=False) + "\n")
        lines.append(f"INSTALLED {codex_file} (approve it in Codex before it runs)")
    else:
        lines.append(f"UNCHANGED {codex_file}")
    return lines


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inventory and remove finished agent worktrees.")
    parser.add_argument("--base", default=DEFAULT_BASE, help=f"integration ref (default {DEFAULT_BASE})")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "prune", "hook"):
        sub = commands.add_parser(name)
        sub.add_argument("--fetch", action="store_true", help="fetch the base ref first")
        if name == "prune":
            sub.add_argument("--dry-run", action="store_true")
            sub.add_argument("--event", default="prune", help="label written to the log")
    remove = commands.add_parser("remove")
    remove.add_argument("worktree", type=Path)
    commands.add_parser("install-hooks")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) == 3 and not argv[0].startswith("-") and argv[0] not in {"list", "prune", "hook", "remove"}:
        root, target, base = argv  # legacy form
        if not base.startswith("refs/remotes/"):
            print("Worktree cleanup refused: a remote-tracking ref (refs/remotes/...) is required.", file=sys.stderr)
            return 1
        if Path(git(Path(root), "rev-parse", "--show-toplevel", check=False).strip() or "/").resolve() != Path(root).resolve():
            print(f"Worktree cleanup refused: {Path(root).resolve()} is not the root of a Git checkout.", file=sys.stderr)
            return 1
        argv = ["--base", base, "remove", target]
        directory = Path(root)
    else:
        directory = Path.cwd()
    args = parse_args(argv)
    try:
        if args.command == "hook":
            print(json.dumps(run_hook(args.base, fetch=args.fetch)))
            return 0
        if args.command == "list":
            repo = main_checkout(directory)
            if args.fetch and (warning := fetch_base(repo, args.base)):
                print(f"WARNING {warning}")
            verdicts = [assess(repo, worktree, args.base) for worktree in list_worktrees(repo)]
            lines = apply(repo, verdicts, dry_run=True)
        elif args.command == "prune":
            lines = run_prune(directory, args.base, fetch=args.fetch, dry_run=args.dry_run, event=args.event)
        elif args.command == "remove":
            lines = run_remove(directory, args.worktree, args.base)
        else:
            lines = install_hooks(directory)
    except CleanupError as error:
        print(f"Worktree cleanup refused: {error}", file=sys.stderr)
        return 1
    print("\n".join(lines) if lines else "No linked worktree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
