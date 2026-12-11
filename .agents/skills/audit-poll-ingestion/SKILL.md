---
name: audit-poll-ingestion
description: Validate Wikipedia polling extraction and refresh reliability.
---

# audit-poll-ingestion

Read AGENT.md and relevant code and tests.

Use saved HTML fixtures for FR and EN; test merged cells, footnotes, missing values, changed headers and duplicate polls. Preserve revision IDs and source links. Check idempotence, atomic publication, cache freshness and failure recovery. Never silently substitute synthetic data.

Report evidence, commands, results and unresolved limitations. Do not change CI/CD.
