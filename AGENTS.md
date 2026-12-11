# Agent instructions

Read [AGENT.md](AGENT.md) for the repository's shared rules before changing code, data, analysis, or dashboard output.

Before working, run `./scripts/check_git_workspace.py` from the checkout root.
Stop on unexpected divergence. Never create a git worktree: use one branch and
pull request per task in the main checkout, and avoid force-pushes and direct
commits on `main`. See the Git workspace rules in [AGENT.md](AGENT.md).

For polling ingestion or normalization, use [.claude/skills/audit-poll-ingestion/SKILL.md](.claude/skills/audit-poll-ingestion/SKILL.md). For statistical adjustments and charts, use [.claude/skills/validate-poll-adjustments/SKILL.md](.claude/skills/validate-poll-adjustments/SKILL.md). For party, family, bloc, color, or label mappings, use [.claude/skills/canonical-party-vocabulary/SKILL.md](.claude/skills/canonical-party-vocabulary/SKILL.md).

Codex reads the same three workflows from `.agents/skills/` (`audit-poll-ingestion`, `validate-poll-adjustments`, `audit-poll-architecture`); keep them consistent with the Claude skills.

Keep this file as a short entry point. Update the shared rules in `AGENT.md` instead of duplicating them here.
